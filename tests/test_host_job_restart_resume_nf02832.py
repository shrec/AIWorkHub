"""NF-2026-02832: list host jobs and resume the ones a crash or power cut left behind."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent
for _entry in (_TESTS, _TESTS.parent / "src"):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import test_host_job_nf02500 as nf02500  # noqa: E402 - the owner of the job fixtures

from aiworkhub import host_job, platform_io  # noqa: E402

plain_repo = nf02500.plain_repo
db = nf02500.db
_run = nf02500._run
_start = nf02500._start
_counts = nf02500._counts


@pytest.fixture(scope="module")
def dead_pid() -> int:
    with subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL) as process:
        process.wait()
    return process.pid


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Record every child launch instead of performing it."""
    calls: list[Path] = []
    monkeypatch.setattr(host_job, "_spawn", lambda root, path: calls.append(path) or 4242)
    return calls


def _crash(reply: dict, repo: Path, dead_pid: int, *finished: str, **changes: object) -> Path:
    """Leave the record as a killed runner does: ``finished`` really ran, state running."""
    path = Path(reply["record_path"])
    record = host_job._load_path(path)
    # start_ticks 1 also proves the pid foreign should the OS have recycled it meanwhile.
    record.update(state=host_job.STATE_RUNNING, pid=dead_pid, pid_start_ticks=1)
    for name in finished:
        step = next(item for item in record["steps"] if item["name"] == name)
        host_job._execute(step, record, path, repo.resolve(), Path(reply["tree"]), "step")
    record.update(changes)
    host_job._write(path, record)
    return path


def _outcomes(repo: Path) -> list[dict]:
    reply = host_job.reconcile_after_restart(repo)
    assert reply["ok"] is True
    return reply["jobs"]


def test_lost_job_resumes_from_the_first_unfinished_step(
    plain_repo: Path, db: Path, dead_pid: int
) -> None:
    """End to end with the real detached child: a ran once before the crash, only b runs after."""
    reply = _start(plain_repo, db, [_run("a"), _run("b")])
    _crash(reply, plain_repo, dead_pid, "a")
    assert host_job.status(plain_repo, reply["job_id"])["state"] == host_job.STATE_LOST

    assert _outcomes(plain_repo) == [{"job_id": reply["job_id"], "outcome": "resumed", "step": "b"}]

    record = host_job.status(plain_repo, reply["job_id"], wait_seconds=90)
    assert record["state"] == host_job.STATE_COMPLETED, record
    assert [(row["name"], row["attempt"], row["rc"]) for row in record["rows"]] == [
        ("a", 1, 0), ("b", 2, 0),
    ]
    assert _counts(reply) == {"a": 1, "b": 1}
    assert _outcomes(plain_repo) == []  # a finished job is left alone


def test_decide_row_gives_the_next_step_and_the_callback_survives(
    plain_repo: Path, db: Path, dead_pid: int, spawned: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import callback_store

    seen: list[tuple] = []
    monkeypatch.setattr(
        callback_store, "enqueue_callback", lambda conn, *args, **kwargs: seen.append(args) or True
    )
    callback = {"task_id": "NF-2026-02832", "provider": "claude", "thread_id": "thread-1"}
    reply = _start(plain_repo, db, nf02500._toy_steps(), callback=callback)
    path = _crash(reply, plain_repo, dead_pid, "build", "measure", "decide")

    assert [(item["outcome"], item["step"]) for item in _outcomes(plain_repo)] == [("resumed", "rollback")]
    assert spawned == [path]
    record = host_job.run_job(path)
    assert record["state"] == host_job.STATE_COMPLETED
    assert _counts(reply) == {"build": 1, "measure": 1, "rollback": 1}
    assert seen == [("NF-2026-02832", "thread-1", "review_ready")]


def test_failed_step_is_unfinished_and_runs_again(
    plain_repo: Path, db: Path, dead_pid: int, spawned: list
) -> None:
    reply = _start(plain_repo, db, [_run("a"), _run("fail"), _run("c")])
    _crash(reply, plain_repo, dead_pid, "a", "fail")
    assert [(item["outcome"], item["step"]) for item in _outcomes(plain_repo)] == [("resumed", "fail")]
    assert len(spawned) == 1


def test_job_with_every_step_finished_is_completed_without_a_child(
    plain_repo: Path, db: Path, dead_pid: int, spawned: list
) -> None:
    reply = _start(plain_repo, db, [_run("a")])
    _crash(reply, plain_repo, dead_pid, "a")
    assert _outcomes(plain_repo) == [{"job_id": reply["job_id"], "outcome": "finished"}]
    assert host_job.status(plain_repo, reply["job_id"])["state"] == host_job.STATE_COMPLETED
    assert host_job.receipt_path(plain_repo, reply["job_id"]).is_file()
    assert spawned == [] and _counts(reply) == {"a": 1}


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"checkpoint_digest": "0" * 64}, "host_job_checkpoint_digest_mismatch"),
        ({"pinned_commit": "1" * 40}, "host_job_checkpoint_digest_mismatch"),
        ({"checkpoint_digest": None}, "host_job_checkpoint_digest_missing"),
        ({"tree": ""}, "host_job_tree_missing"),
        ({"tree_discarded_at": "then"}, "host_job_tree_missing"),
        ({"start_step": "b"}, "host_job_rows_do_not_match_steps"),
        ({"rows": [{"name": "a", "attempt": 1, "role": "step", "rc": 1},
                   {"name": "b", "attempt": 1, "role": "on_fail", "rc": 0}]},
         "host_job_on_fail_already_ran"),
    ],
)
def test_unverifiable_job_is_marked_and_never_spawned(
    plain_repo: Path, db: Path, dead_pid: int, spawned: list, changes: dict, reason: str
) -> None:
    reply = _start(plain_repo, db, [_run("a"), _run("b")])
    path = _crash(reply, plain_repo, dead_pid, "a", **changes)
    assert [(item["outcome"], item["reason"]) for item in _outcomes(plain_repo)] == [
        ("needs_manual_resume", reason)
    ]
    assert host_job._load_path(path)["needs_manual_resume"] == reason
    assert spawned == [] and _counts(reply) == {"a": 1}
    assert host_job.list_jobs(plain_repo)["jobs"][0]["needs_manual_resume"] == reason
    assert _outcomes(plain_repo) == []  # marked once, then left to the manager


def test_legacy_record_without_the_digest_key_is_marked_then_resumable_by_hand(
    plain_repo: Path, db: Path, dead_pid: int, spawned: list
) -> None:
    reply = _start(plain_repo, db, [_run("a"), _run("b")])
    path = _crash(reply, plain_repo, dead_pid, "a")
    record = host_job._load_path(path)
    del record["checkpoint_digest"]
    host_job._write(path, record)
    assert _outcomes(plain_repo)[0]["reason"] == "host_job_checkpoint_digest_missing"
    assert spawned == []
    host_job.start(plain_repo, resume_job_id=reply["job_id"], resume_from="b", spawn=False)
    assert "needs_manual_resume" not in host_job._load_path(path)


def test_recycled_runner_pid_is_lost_but_a_live_runner_or_step_is_left_alone(
    plain_repo: Path, db: Path, dead_pid: int, spawned: list
) -> None:
    own = host_job._start_ticks(os.getpid())
    assert own is not None
    reply = _start(plain_repo, db, [_run("a")])
    _crash(reply, plain_repo, dead_pid, pid=os.getpid(), pid_start_ticks=own)
    assert _outcomes(plain_repo) == []
    # The runner is dead, its step still runs: a second copy must not share the tree.
    path = _crash(reply, plain_repo, dead_pid,
                  current_step={"name": "a", "pid": os.getpid(), "start_ticks": own})
    assert [item["outcome"] for item in _outcomes(plain_repo)] == ["skipped"]
    assert "needs_manual_resume" not in host_job._load_path(path) and spawned == []
    # After a reboot another process owns the runner's pid: alive, but not the runner.
    _crash(reply, plain_repo, dead_pid, pid=os.getpid(), pid_start_ticks=own + 1, current_step=None)
    assert [item["outcome"] for item in _outcomes(plain_repo)] == ["resumed"]


def test_one_bad_record_does_not_stop_the_rest_and_a_second_server_yields(
    plain_repo: Path, db: Path, dead_pid: int, spawned: list
) -> None:
    good = _start(plain_repo, db, [_run("a")])
    _crash(good, plain_repo, dead_pid)
    bad = host_job.record_path(plain_repo, "f" * 32)
    bad.parent.mkdir()
    bad.write_text("{torn", encoding="utf-8")

    lock = platform_io.open_lock_file(bad.parent.parent / host_job.RECONCILE_LOCK_FILE)
    try:
        platform_io.lock_fd(lock, blocking=False)
        assert host_job.reconcile_after_restart(plain_repo)["coalesced"] is True
        assert spawned == []
        platform_io.unlock_fd(lock)
    finally:
        os.close(lock)
    assert {item["job_id"]: item["outcome"] for item in _outcomes(plain_repo)} == {
        good["job_id"]: "resumed", "f" * 32: "error",
    }
    row = next(item for item in host_job.list_jobs(plain_repo)["jobs"] if item["job_id"] == "f" * 32)
    assert row["error"] == "host_job_record_unreadable" and row["resumable"] is False


@pytest.mark.parametrize("legacy", [False, True], ids=["role_stored", "name_only"])
def test_crash_inside_on_fail_is_marked_not_resumed_over_a_half_rollback(
    plain_repo: Path, db: Path, dead_pid: int, spawned: list, monkeypatch: pytest.MonkeyPatch,
    legacy: bool,
) -> None:
    reply = _start(plain_repo, db, [_run("fail"), _run("rollback")], on_fail="rollback")
    path = Path(reply["record_path"])
    real_write, written = host_job._write, []

    def recording_write(target: Path, record: dict) -> None:
        if target == path:
            written.append(json.loads(json.dumps(record)))
        real_write(target, record)

    monkeypatch.setattr(host_job, "_write", recording_write)
    host_job.run_job(path)
    # The record exactly as the real runner left it on disk while on_fail was running.
    record = next(item for item in written if (item.get("current_step") or {}).get("name") == "rollback")
    assert record["current_step"]["role"] == "on_fail"
    assert [row["name"] for row in record["rows"]] == ["fail"]
    record.update(pid=dead_pid, pid_start_ticks=1)
    record["current_step"].update(pid=dead_pid, start_ticks=1)
    if legacy:
        del record["current_step"]["role"]
    real_write(path, record)

    assert _outcomes(plain_repo) == [{"job_id": reply["job_id"], "outcome": "needs_manual_resume",
                                      "reason": "host_job_on_fail_interrupted"}]
    assert host_job._load_path(path)["needs_manual_resume"] == "host_job_on_fail_interrupted"
    assert spawned == []


@pytest.mark.parametrize("winner", ["cancel", "manual_resume"])
def test_cancel_or_manual_resume_between_the_read_and_the_resume_wins(
    plain_repo: Path, db: Path, dead_pid: int, spawned: list, monkeypatch: pytest.MonkeyPatch,
    winner: str,
) -> None:
    reply = _start(plain_repo, db, [_run("a"), _run("b")])
    path = _crash(reply, plain_repo, dead_pid, "a")
    real_lock, raced = host_job._job_lock, []

    def lock_after_the_other_manager(root: Path, job_id: str):
        if not raced:  # the reconcile has read the record and is about to take the lock
            raced.append(winner)
            if winner == "cancel":
                host_job.cancel(plain_repo, job_id)
            else:
                host_job.start(plain_repo, resume_job_id=job_id, resume_from="a", spawn=False)
            raced.append(path.read_bytes())
        return real_lock(root, job_id)

    monkeypatch.setattr(host_job, "_job_lock", lock_after_the_other_manager)
    assert _outcomes(plain_repo) == []
    assert spawned == [] and raced[0] == winner
    assert path.read_bytes() == raced[1]  # the winner's record stands untouched


def test_cancel_resume_and_reconcile_share_one_job_lock(
    plain_repo: Path, db: Path, dead_pid: int, spawned: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = _start(plain_repo, db, [_run("a")])
    path = _crash(reply, plain_repo, dead_pid)
    before = path.read_bytes()
    monkeypatch.setattr(platform_io, "ADVISORY_LOCK_MAX_WAIT_SECONDS", 0.2)
    with host_job._job_lock(plain_repo.resolve(), reply["job_id"]):
        with pytest.raises(platform_io.AdvisoryLockTimeout):
            host_job.cancel(plain_repo, reply["job_id"])
        with pytest.raises(platform_io.AdvisoryLockTimeout):
            host_job.start(plain_repo, resume_job_id=reply["job_id"], resume_from="a")
        assert [item["outcome"] for item in _outcomes(plain_repo)] == ["error"]
    assert path.read_bytes() == before and spawned == []
    assert [item["outcome"] for item in _outcomes(plain_repo)] == ["resumed"]


def test_unknown_job_is_refused_without_creating_its_directory(plain_repo: Path) -> None:
    for call in (lambda: host_job.cancel(plain_repo, "e" * 32),
                 lambda: host_job.start(plain_repo, resume_job_id="e" * 32, resume_from="a")):
        with pytest.raises(host_job.HostJobError) as caught:
            call()
        assert caught.value.reason == "host_job_unknown"
    assert not host_job.job_dir(plain_repo, "e" * 32).exists()


def test_queued_job_whose_launch_never_happened_is_resumed_once_overdue(
    plain_repo: Path, db: Path, dead_pid: int, spawned: list
) -> None:
    old = "2020-01-01T00:00:00+00:00"
    reply = _start(plain_repo, db, [_run("a"), _run("b")])
    path = Path(reply["record_path"])
    assert not (path.parent / host_job.LAUNCHER_FILE).exists()
    assert _outcomes(plain_repo) == []  # fresh: its launch may still be under way

    record = host_job._load_path(path)
    for unproven in ({"queued_at": "garbage"}, {"queued_at": old, "resumed_at": host_job._utcnow_iso()}):
        host_job._write(path, {**record, **unproven})  # unreadable, or only just resumed by hand
        assert _outcomes(plain_repo) == []
    assert spawned == []

    host_job._write(path, {**record, "queued_at": old})
    assert host_job.list_jobs(plain_repo)["jobs"][0]["state"] == host_job.STATE_LOST
    assert _outcomes(plain_repo) == [{"job_id": reply["job_id"], "outcome": "resumed", "step": "a"}]
    assert spawned == [path]
    assert _outcomes(plain_repo) == [] and len(spawned) == 1  # the new attempt is fresh again


def test_a_record_that_cannot_be_statted_hides_only_itself(
    plain_repo: Path, db: Path, dead_pid: int, spawned: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    good, denied = (_start(plain_repo, db, [_run("a")]) for _ in range(2))
    _crash(good, plain_repo, dead_pid)
    real_stat = Path.stat

    def stat(self: Path, **kwargs: object):
        if self.name == host_job.RECORD_FILE and self.parent.name == denied["job_id"]:
            raise PermissionError("denied")
        return real_stat(self, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    assert [row["job_id"] for row in host_job.list_jobs(plain_repo)["jobs"]] == [good["job_id"]]
    assert [(item["job_id"], item["outcome"]) for item in _outcomes(plain_repo)] == [
        (good["job_id"], "resumed")
    ]


def test_an_unreadable_launcher_file_hides_no_job(
    plain_repo: Path, db: Path, dead_pid: int, spawned: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any OSError on launcher.json reads as no launcher; it never fails the whole listing."""
    good, odd = (_start(plain_repo, db, [_run("a")]) for _ in range(2))
    for reply in (good, odd):
        _crash(reply, plain_repo, dead_pid)
    real_load = host_job.recipe_runner._load_status

    def load(path: Path):
        if path.name == host_job.LAUNCHER_FILE and path.parent.name == odd["job_id"]:
            raise IsADirectoryError(str(path))  # an OSError that _load_status does not absorb
        return real_load(path)

    monkeypatch.setattr(host_job.recipe_runner, "_load_status", load)
    states = {row["job_id"]: row["state"] for row in host_job.list_jobs(plain_repo)["jobs"]}
    assert states == {good["job_id"]: host_job.STATE_LOST, odd["job_id"]: host_job.STATE_LOST}


def test_list_is_newest_first_bounded_and_read_only(
    plain_repo: Path, db: Path, dead_pid: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing is the existing status tool called without a job_id."""
    from aiworkhub import server

    monkeypatch.setattr(server.core, "repo_root", lambda: plain_repo)
    status_tool = server.aiworkhub_manager_host_job_status
    assert status_tool()["jobs"] == []
    assert not (plain_repo / ".aiworkhub").exists()

    callback = {"task_id": "NF-2026-02832", "provider": "claude", "thread_id": "thread-1"}
    replies = [_start(plain_repo, db, [_run("a"), _run("b")], callback=callback) for _ in range(3)]
    _crash(replies[0], plain_repo, dead_pid, "a")
    previous = 0.0
    for reply in reversed(replies):  # replies[0] ends up the most recently updated
        path = Path(reply["record_path"])
        record = host_job._load_path(path)
        deadline = time.monotonic() + 30
        while True:  # rewrite until the clock tick shows, whatever the mtime resolution
            host_job._write(path, record)
            if path.stat().st_mtime > previous:
                break
            assert time.monotonic() < deadline, "record mtime never advanced"
        previous = path.stat().st_mtime

    jobs = plain_repo.joinpath(*host_job.HOST_JOBS_REL)

    def snapshot() -> dict:
        return {path: (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else b"")
                for path in jobs.rglob("*")}

    before = snapshot()
    full = status_tool()
    cut = status_tool(job_id=" ", limit=2)
    assert snapshot() == before
    assert [row["job_id"] for row in full["jobs"]] == [reply["job_id"] for reply in replies]
    assert full["truncated"] is False
    assert cut["truncated"] is True and cut["jobs"] == full["jobs"][:2] and cut["total"] == 3
    lost, queued = full["jobs"][:2]
    assert (lost["state"], lost["step"], lost["resumable"]) == (host_job.STATE_LOST, "a", True)
    assert lost["owner_task_id"] == "NF-2026-02832" and lost["updated_at"] >= queued["updated_at"]
    assert lost["queued_at"] and lost["needs_manual_resume"] is None
    assert (queued["state"], queued["resumable"]) == (host_job.STATE_QUEUED, False)
    assert status_tool(limit=-1)["reason_code"] == "host_job_list_limit_invalid"
    one = status_tool(lost["job_id"])  # a job_id still reads that one record
    assert one["job_id"] == lost["job_id"] and "jobs" not in one


def test_server_reconcile_needs_writes_and_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from aiworkhub import server

    calls: list[Path] = []

    def boom(root: Path) -> dict:
        calls.append(root)
        raise RuntimeError("store gone")

    monkeypatch.setattr(host_job, "reconcile_after_restart", boom)
    monkeypatch.setattr(server.core, "writes_allowed", lambda: False)
    server._reconcile_host_jobs_safely(tmp_path)
    assert calls == []
    monkeypatch.setattr(server.core, "writes_allowed", lambda: True)
    server._reconcile_host_jobs_safely(tmp_path)
    assert calls == [tmp_path]
    assert "host job reconcile failed" in capsys.readouterr().err


def test_server_main_runs_the_reconcile_off_the_stdio_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import infra_blocked, server

    ran_on: list[threading.Thread] = []
    ran = threading.Event()

    def record_thread(root: Path) -> None:
        assert root == tmp_path
        ran_on.append(threading.current_thread())
        ran.set()

    def nothing(*_args: object, **_kwargs: object) -> None:
        return None

    for owner, name in (
        (server.platform_io, "start_serving_heap_policy"),
        (server, "_detach_inheritable_stdin"),
        (infra_blocked, "capture_serving_head"),
        (server.dependency_autolaunch, "register_launcher"),
        (server, "_ensure_hub_mail_listener_safely"),
        (server.task_store, "ensure_needfix_storage"),
        (server.roadmap_store, "initialize_repository"),
        (server.skill_registry_store, "initialize_repository"),
        (server.tool_recipes_store, "initialize_repository"),
        (server.core, "source_graph_ensure_started"),
        (server, "_enforce_terminal_retention_safely"),
        (server, "_start_task_reconciler_safely"),
        (server.task_reconciler, "stop_reconciler"),
    ):
        monkeypatch.setattr(owner, name, nothing)
    # main() sets both on shutdown; fresh events keep that out of the other tests.
    monkeypatch.setattr(server, "_STARTUP_SWEEP_CANCELLED", threading.Event())
    monkeypatch.setattr(server, "_FIRST_TOOLS_LIST_SERVED", threading.Event())
    monkeypatch.setattr(server.core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(server, "_reconcile_host_jobs_safely", record_thread)
    monkeypatch.setattr(server.mcp, "run", lambda: ran.wait(30))
    server.main()
    assert len(ran_on) == 1
    assert ran_on[0] is not threading.current_thread() and ran_on[0].daemon is True
