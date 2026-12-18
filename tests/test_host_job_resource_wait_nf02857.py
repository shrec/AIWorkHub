"""NF-2026-02857: the resource wait limit counts time without queue progress, not total wait."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import host_job, host_validation_stage  # noqa: E402
from aiworkhub import hub_resource_queue as hrq  # noqa: E402

CPU = hrq.CPU_HEAVY
LIMIT = 10.0
DEAD_PID = 2_000_000_001
MAX_SLEEPS = 200


def _always_alive(_pid: int) -> bool:
    return True


class FakeTime:
    """A clock only ``sleep`` advances; ``on_sleep(n)`` scripts the rest of the queue."""

    def __init__(self, step: float, on_sleep=lambda _count: None) -> None:
        self.now = 0.0
        self.step = step
        self.on_sleep = on_sleep
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        assert len(self.sleeps) <= MAX_SLEEPS, "acquire never finished"
        self.now += self.step
        self.on_sleep(len(self.sleeps))


def _acquire(db: Path, fake: FakeTime, limit: float, is_alive=_always_alive) -> hrq.ResourceLease:
    return hrq.acquire(
        db, CPU, "waiter", max_wait_seconds=limit, clock=fake.clock, sleep=fake.sleep,
        is_alive=is_alive,
    )


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "hub.db"


def _holder(db: Path, *, pid: int | None = None) -> int:
    entry = hrq.enqueue(db, CPU, "holder", pid=pid)
    assert hrq.try_take(db, entry, is_alive=_always_alive)
    return entry


# --- the shared wait loop ------------------------------------------------------------


def test_a_deep_waiter_outlives_the_limit_while_the_queue_progresses(db: Path) -> None:
    entries = [_holder(db), *(hrq.enqueue(db, CPU, f"ahead-{n}") for n in range(3))]

    def advance(count: int) -> None:
        if count % 2 == 0:  # every holder keeps the resource for 8 s, below the limit
            hrq.release(db, entries.pop(0))
            if entries:
                assert hrq.try_take(db, entries[0], is_alive=_always_alive)

    lease = _acquire(db, FakeTime(4.0, advance), LIMIT)
    assert entries == []
    assert lease.waited_seconds == 32.0 > 3 * LIMIT


def test_a_holder_that_never_releases_still_times_out(db: Path) -> None:
    holder = _holder(db)
    fake = FakeTime(1.0)
    with pytest.raises(hrq.ResourceWaitTimeout, match="resource_wait_timeout:cpu_heavy:10s"):
        _acquire(db, fake, LIMIT)
    assert fake.now == LIMIT
    view = hrq.status(db)["resources"][0]
    assert view["holder"]["entry_id"] == holder and view["waiters"] == []


def test_moving_up_behind_the_same_holder_restarts_the_clock(db: Path) -> None:
    _holder(db)
    ahead = hrq.enqueue(db, CPU, "ahead")
    fake = FakeTime(1.0, lambda count: count == 8 and hrq.release(db, ahead))
    with pytest.raises(hrq.ResourceWaitTimeout):
        _acquire(db, fake, LIMIT)
    assert fake.now == 8 + LIMIT


def test_being_overtaken_by_a_higher_priority_waiter_is_not_progress(db: Path) -> None:
    _holder(db)
    fake = FakeTime(1.0, lambda count: count == 5 and hrq.enqueue(db, CPU, "urgent", priority=5))
    with pytest.raises(hrq.ResourceWaitTimeout):
        _acquire(db, fake, LIMIT)
    assert fake.now == LIMIT


def test_zero_means_no_deadline_and_never_busy_spins(db: Path) -> None:
    holder = _holder(db)
    fake = FakeTime(1e6, lambda count: count == 20 and hrq.release(db, holder))
    lease = _acquire(db, fake, 0)
    assert lease.waited_seconds == 2e7
    assert set(fake.sleeps) == {hrq.POLL_SECONDS}


def test_zero_still_reaps_a_dead_holder(db: Path) -> None:
    _holder(db, pid=DEAD_PID)
    fake = FakeTime(1.0)
    lease = _acquire(db, fake, 0, is_alive=lambda pid: pid != DEAD_PID)
    assert fake.sleeps == []
    assert hrq.status(db)["resources"][0]["holder"]["entry_id"] == lease.entry_id


# --- the host job (git touch points replaced, nothing else) ----------------------------


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "p"
    root.mkdir()

    def fake_tree(repo_root: Path, job_id: str, _oid: str) -> Path:
        path, home = host_job._tree_paths(repo_root, job_id)
        path.mkdir(parents=True)
        home.mkdir()
        (path / "job.py").write_text("import sys\nsys.exit(int(sys.argv[1]))\n", encoding="utf-8")
        return path

    monkeypatch.setattr(host_job, "resolve_commit", lambda repo_root, commit: "0" * 40)
    monkeypatch.setattr(host_job, "_create_tree", fake_tree)
    monkeypatch.setattr(host_job, "_changed_files", lambda tree: [])
    return root


def _start(repo: Path, db: Path, *, rc: int = 0, **kwargs) -> dict:
    steps = [{"name": "go", "kind": "run", "argv": [sys.executable, "job.py", str(rc)]}]
    return host_job.start(repo, steps, db_path=db, spawn=False, **kwargs)


def _record(reply: dict) -> dict:
    return json.loads(Path(reply["record_path"]).read_text(encoding="utf-8"))


def test_a_wait_expiry_is_named_in_record_callback_and_receipt_and_cleared_by_resume(
    repo: Path, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import callback_store

    monkeypatch.setattr(callback_store, "enqueue_callback", lambda *_args, **_kwargs: True)
    holder = _holder(db, pid=os.getpid())
    callback = {"task_id": "NF-2026-02857", "provider": "claude", "thread_id": "thread-1"}
    reply = _start(repo, db, resource_wait_seconds=0.2, callback=callback)
    record = host_job.run_job(reply["record_path"])

    assert record["state"] == host_job.STATE_FAILED and record["rows"] == []
    assert record["failure_reason"] == "resource_wait_timeout"
    assert record["error"] == "ResourceWaitTimeout:resource_wait_timeout:cpu_heavy:0.2s"
    assert record["callback_result"]["state"] == "emitted"
    assert record["callback_result"]["failure_reason"] == "resource_wait_timeout"
    assert _record(reply)["failure_reason"] == "resource_wait_timeout"
    receipt = json.loads(host_job.receipt_path(repo, reply["job_id"]).read_text(encoding="utf-8"))
    assert receipt["failure_reason"] == "resource_wait_timeout"

    hrq.release(db, holder)
    resumed = host_job.start(
        repo, resume_job_id=reply["job_id"], resume_from="go", resource_wait_seconds=99, spawn=False
    )
    assert _record(resumed)["resource_wait_seconds"] == 99.0
    record = host_job.run_job(resumed["record_path"])
    assert record["state"] == host_job.STATE_COMPLETED
    assert "failure_reason" not in record and "failure_reason" not in record["callback_result"]


def test_resume_refuses_a_bad_wait_untouched_and_keeps_the_recorded_one_when_omitted(
    repo: Path, db: Path
) -> None:
    reply = _start(repo, db, rc=3, resource_wait_seconds=30)
    host_job.run_job(reply["record_path"])
    before = _record(reply)
    assert before["state"] == host_job.STATE_FAILED and before["attempt"] == 1

    resume = {"resume_job_id": reply["job_id"], "resume_from": "go", "spawn": False}
    with pytest.raises(host_job.HostJobError) as caught:
        host_job.start(repo, resource_wait_seconds=-1, **resume)
    assert caught.value.reason == "host_job_resource_wait_invalid"
    assert _record(reply) == before

    after = _record(host_job.start(repo, **resume))
    assert after["resource_wait_seconds"] == 30.0 and after["attempt"] == 2


@pytest.mark.parametrize("wait", [0, 45])
def test_the_restart_auto_resume_reuses_the_recorded_wait(
    repo: Path, db: Path, monkeypatch: pytest.MonkeyPatch, wait: float
) -> None:
    spawned: list[Path] = []
    monkeypatch.setattr(host_job, "_spawn", lambda _root, path: spawned.append(path) or 4242)
    reply = _start(repo, db, resource_wait_seconds=wait)
    path = Path(reply["record_path"])
    # What a killed runner leaves behind; start_ticks 1 proves a recycled pid foreign.
    lost = {**_record(reply), "state": host_job.STATE_RUNNING, "pid": DEAD_PID, "pid_start_ticks": 1}
    host_job._write(path, lost)

    assert host_job.reconcile_after_restart(repo)["jobs"] == [
        {"job_id": reply["job_id"], "outcome": "resumed", "step": "go"}
    ]
    after = _record(reply)
    assert spawned == [path] and after["attempt"] == 2
    assert after["resource_wait_seconds"] == wait


def test_a_failing_step_carries_no_failure_reason(repo: Path, db: Path) -> None:
    reply = _start(repo, db, rc=3, resource_wait_seconds=30)
    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_FAILED and record["failed_step"] == "go"
    assert "failure_reason" not in record and "failure_reason" not in record["callback_result"]
    receipt = json.loads(host_job.receipt_path(repo, reply["job_id"]).read_text(encoding="utf-8"))
    assert "failure_reason" not in receipt


def test_zero_is_recorded_and_reaches_the_queue_as_no_deadline(
    repo: Path, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits: list[float] = []
    real = hrq.held

    def spy(*args, **kwargs):
        limits.append(kwargs["max_wait_seconds"])
        return real(*args, **kwargs)

    monkeypatch.setattr(hrq, "held", spy)
    reply = _start(repo, db, resource_wait_seconds=0)
    assert _record(reply)["resource_wait_seconds"] == 0
    assert host_job.run_job(reply["record_path"])["state"] == host_job.STATE_COMPLETED
    assert limits == [0]


def test_the_default_wait_is_unchanged(repo: Path, db: Path) -> None:
    recorded = _record(_start(repo, db))["resource_wait_seconds"]
    assert recorded == host_validation_stage.DEFAULT_RESOURCE_WAIT_SECONDS


@pytest.mark.parametrize("bad", [-1, float("nan"), "soon", True])
def test_a_bad_wait_is_refused_by_name(repo: Path, db: Path, bad: object) -> None:
    with pytest.raises(host_job.HostJobError) as caught:
        _start(repo, db, resource_wait_seconds=bad)
    assert caught.value.reason == "host_job_resource_wait_invalid"


def test_the_manager_tool_forwards_resource_wait_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import server

    seen: list[object] = []
    monkeypatch.setattr(server.core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        host_job, "start_reply",
        lambda _root, **kwargs: seen.append(kwargs["resource_wait_seconds"]) or {"ok": True},
    )
    server.aiworkhub_manager_host_job_start(steps=[])
    server.aiworkhub_manager_host_job_start(steps=[], resource_wait_seconds=0)
    assert seen == [None, 0]
    assert "resource_wait_seconds:" in (server.aiworkhub_manager_host_job_start.__doc__ or "")
