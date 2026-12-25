"""NF-2026-01003: declared RAM/cores/GPU admission, memory-bound workers, SIGKILL is infra."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

from aiworkhub import host_job, parallelism, platform_io, validation_runner
from aiworkhub import host_validation_stage as hvs
from aiworkhub import hub_resource_queue as hrq

CPU = hrq.CPU_HEAVY
GIB = hrq.GIB
TEN_GIB = hrq.HostBudget(ram_bytes=10 * GIB, gpu_count=2, ram_capacity_bytes=64 * GIB)
NEED = {"ram_gb": 6, "cores": 2, "gpu": 0}


def _alive(_pid: int) -> bool:
    return True


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    return tmp_path / "runtime" / "task_queue.sqlite"


def _take(db: Path, entry: int, budget: hrq.HostBudget | None = TEN_GIB) -> bool:
    return hrq.try_take(db, entry, is_alive=_alive, budget=budget)


def _need(ram_gb: float, gpu: int = 0) -> dict:
    return {"ram_gb": ram_gb, "cores": 1, "gpu": gpu}


# --- admission -----------------------------------------------------------------------


def _overlap(db: Path, ram_gb: float, meet_seconds: float) -> tuple[list[str], int]:
    """Two threads holding ``ram_gb`` each; who finished and the most that held at once."""
    # The runtime DB exists before anyone queues, as in production: ``db_writer`` keys its
    # re-entrant lease on the resolved path, which can change while the file is being created.
    hrq.release(db, hrq.enqueue(db, CPU, "seed"))
    lock, order = threading.Lock(), []
    active = peak = 0
    both = threading.Barrier(2)

    def hold(name: str) -> None:
        nonlocal active, peak
        with hrq.held(
            db, CPU, name, max_wait_seconds=20, poll_seconds=0.01, is_alive=_alive,
            resources=_need(ram_gb), observe=lambda: TEN_GIB,
        ):
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                both.wait(meet_seconds)  # only passes while the two hold together
            except threading.BrokenBarrierError:
                pass
            with lock:
                active -= 1
                order.append(name)

    threads = [threading.Thread(target=hold, args=(name,), daemon=True) for name in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    return sorted(order), peak


def test_holders_over_the_ram_budget_run_one_after_the_other(db):
    assert _overlap(db, 6, 0.3) == (["a", "b"], 1)


def test_holders_within_the_ram_budget_co_run(db):
    # Returns as soon as both hold; the long bound elapses only when admission is broken.
    assert _overlap(db, 5, 15) == (["a", "b"], 2)


def test_a_blocked_declared_waiter_is_admitted_once_the_holder_releases(db):
    first = hrq.enqueue(db, CPU, "a", resources=_need(6))
    second = hrq.enqueue(db, CPU, "b", resources=_need(6))
    assert _take(db, first) and not _take(db, second)
    hrq.release(db, first)
    assert _take(db, second)


def test_a_small_waiter_never_overtakes_the_blocked_head(db):
    holder = hrq.enqueue(db, CPU, "holder", resources=_need(6))
    head = hrq.enqueue(db, CPU, "head", resources=_need(6))
    small = hrq.enqueue(db, CPU, "small", resources=_need(1))
    assert _take(db, holder)
    assert not _take(db, head) and not _take(db, small)
    hrq.release(db, holder)
    assert _take(db, head) and _take(db, small)


def test_a_lone_declared_head_over_the_observed_free_ram_waits(db):
    entry = hrq.enqueue(db, CPU, "a", resources=_need(11))
    assert not _take(db, entry)
    assert _take(db, entry, hrq.HostBudget(ram_bytes=11 * GIB))


def test_gpus_are_never_overcommitted(db):
    entries = [hrq.enqueue(db, CPU, name, resources=_need(1, gpu=1)) for name in "abc"]
    assert _take(db, entries[0]) and _take(db, entries[1])
    assert not _take(db, entries[2])


def test_unmeasured_ram_admits_a_declared_holder_only_alone(db):
    first = hrq.enqueue(db, CPU, "a", resources=_need(1))
    second = hrq.enqueue(db, CPU, "b", resources=_need(1))
    assert _take(db, first, None) and not _take(db, second, None)


@pytest.mark.parametrize(("holder", "waiter"), [(None, None), (None, NEED), (NEED, None)])
def test_an_undeclared_entry_stays_exclusive(db, holder, waiter):
    roomy = hrq.HostBudget(ram_bytes=1000 * GIB)
    first = hrq.enqueue(db, CPU, "a", resources=holder)
    second = hrq.enqueue(db, CPU, "b", resources=waiter)
    assert _take(db, first, roomy) and not _take(db, second, roomy)
    hrq.release(db, first)
    assert _take(db, second, roomy)


def test_an_undeclared_acquire_never_samples_the_host(db):
    def observe():
        raise AssertionError("sampled")

    lease = hrq.acquire(db, CPU, "a", max_wait_seconds=1, is_alive=_alive, observe=observe)
    assert "resources" not in lease.as_record()
    assert "resources" not in hrq.status(db)["resources"][0]["holder"]


def test_the_status_lists_co_holders_with_their_declaration(db):
    for name in "ab":
        assert _take(db, hrq.enqueue(db, CPU, name, resources=_need(2)))
    view = hrq.status(db)["resources"][0]
    assert view["holder"]["owner"] == "a" and view["holder"]["resources"] == _need(2)
    assert [item["owner"] for item in view["co_holders"]] == ["b"]


@pytest.mark.parametrize(
    ("need", "code"),
    [
        (_need(65), "resource_request_exceeds_host:ram_gb"),
        (_need(1, gpu=3), "resource_request_exceeds_host:gpu:3>2"),
        ({"cores": 2}, "resource_request_invalid:ram_gb"),
        ({"ram_gb": True}, "resource_request_invalid:ram_gb"),
        ({"ram_gb": float("nan")}, "resource_request_invalid:ram_gb"),
        ({"ram_gb": 1, "cores": 0}, "resource_request_invalid:cores"),
        ({"ram_gb": 1, "gpu": -1}, "resource_request_invalid:gpu"),
        ({"ram_gb": 1, "ram": 2}, "resource_request_invalid:unknown_key:ram"),
        ("6GB", "resource_request_invalid:not_an_object"),
    ],
)
def test_a_bad_or_impossible_declaration_is_refused_before_it_queues(db, need, code):
    with pytest.raises(hrq.ResourceQueueError, match=code):
        hrq.acquire(db, CPU, "a", max_wait_seconds=1, resources=need, observe=lambda: TEN_GIB)
    assert hrq.status(db)["resources"][0]["waiters"] == []


@pytest.mark.parametrize(
    ("need", "key"),
    [
        ({"ram_gb": 1, "cores": 10**400}, "cores"),
        ({"ram_gb": 1, "cores": 10**5000}, "cores"),  # too long for repr itself
        ({"ram_gb": 1, "gpu": 10**400}, "gpu"),
        ({"ram_gb": 1e308}, "ram_gb"),
        ({"ram_gb": 10**400}, "ram_gb"),
        ({"ram_gb": hrq.MAX_REQUEST_RAM_GB + 0.5}, "ram_gb"),
        ({"ram_gb": 1, "cores": hrq.MAX_REQUEST_CORES + 1}, "cores"),
        ({"ram_gb": 1, "gpu": hrq.MAX_REQUEST_GPU + 1}, "gpu"),
    ],
)
def test_an_oversized_declaration_is_refused_by_name_never_overflows(need, key):
    with pytest.raises(hrq.ResourceQueueError, match=f"^resource_request_invalid:{key}:"):
        hrq.resource_request(need)


def test_the_declaration_upper_bounds_are_inclusive():
    top = {"ram_gb": hrq.MAX_REQUEST_RAM_GB, "cores": hrq.MAX_REQUEST_CORES,
           "gpu": hrq.MAX_REQUEST_GPU}
    assert hrq.resource_request(top).as_record() == top


def test_a_gpu_request_is_refused_when_gpus_cannot_be_counted(db, monkeypatch):
    monkeypatch.setattr(hrq, "nvidia_smi_path", lambda: None)
    monkeypatch.setattr(platform_io, "total_memory_bytes", lambda *_a: 64 * GIB)
    with pytest.raises(hrq.ResourceQueueError, match="resource_request_unobservable:gpu"):
        hrq.acquire(db, CPU, "a", max_wait_seconds=1, resources=_need(1, gpu=1))


SMI = "nvidia-smi.exe" if os.name == "nt" else "nvidia-smi"


def _never_run(*_args, **_kwargs):
    raise AssertionError("the GPU probe ran a program")


def test_the_gpu_probe_never_runs_a_cwd_or_pathext_lookalike(tmp_path, monkeypatch):
    cwd, empty = tmp_path / "repo", tmp_path / "bin"
    cwd.mkdir()
    empty.mkdir()
    for name in ("nvidia-smi.bat", "nvidia-smi.cmd", "nvidia-smi.exe", "nvidia-smi"):
        (cwd / name).write_text("", encoding="utf-8")
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setattr(hrq.subprocess, "run", _never_run)
    assert hrq.nvidia_smi_path() is None
    assert hrq.observed_gpu_count() is None


def test_the_gpu_probe_skips_relative_and_in_tree_path_entries(tmp_path, monkeypatch):
    cwd = tmp_path / "repo"
    (cwd / "bin").mkdir(parents=True)
    (cwd / SMI).write_text("", encoding="utf-8")
    (cwd / "bin" / SMI).write_text("", encoding="utf-8")
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(os, "access", lambda *_a, **_kw: True)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "bin", str(cwd / "bin")]))
    monkeypatch.setattr(hrq.subprocess, "run", _never_run)
    assert hrq.nvidia_smi_path() is None
    assert hrq.observed_gpu_count() is None


def test_the_gpu_probe_runs_only_the_absolute_path_executable(tmp_path, monkeypatch):
    import subprocess

    cwd, tools = tmp_path / "repo", tmp_path / "tools"
    cwd.mkdir()
    tools.mkdir()
    (tools / SMI).write_text("", encoding="utf-8")
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(hrq, "_SOURCE_ROOT", cwd)  # tmp_path may sit inside the checkout
    monkeypatch.setattr(os, "access", lambda *_a, **_kw: True)
    monkeypatch.setenv("PATH", str(tools))
    seen: list[str] = []

    def fake_run(argv, **_kwargs):
        seen.append(argv[0])
        return subprocess.CompletedProcess(argv, 0, stdout=b"0\n1\n")

    monkeypatch.setattr(hrq.subprocess, "run", fake_run)
    assert hrq.observed_gpu_count() == 2
    assert seen == [str((tools / SMI).resolve())]


def test_the_default_observer_keeps_the_reserve(monkeypatch):
    monkeypatch.setattr(platform_io, "available_memory_bytes", lambda *_a: 8 * GIB)
    monkeypatch.setattr(platform_io, "total_memory_bytes", lambda *_a: 16 * GIB)
    budget = hrq.host_observer(hrq.resource_request(NEED))()
    assert (budget.ram_bytes, budget.ram_capacity_bytes) == (6 * GIB, 12 * GIB)


def test_a_table_from_an_older_runtime_is_read_and_upgraded(db):
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    for statement in hrq._TABLE_STATEMENTS:
        conn.execute(statement)
    conn.execute(
        "INSERT INTO hub_resource_queue (resource, owner, state, pid, enqueued_at, acquired_at)"
        " VALUES (?, 'old', 'holding', 1, 1.0, 1.0)",
        (CPU,),
    )
    conn.commit()
    conn.close()
    assert hrq.status(db)["resources"][0]["holder"]["owner"] == "old"
    entry = hrq.enqueue(db, CPU, "new", resources=_need(1))
    assert not _take(db, entry)  # the old holder declared nothing, so it is exclusive


# --- SIGKILL classification ------------------------------------------------------------


def test_only_a_sigkill_the_hub_did_not_send_is_resource_exhausted(monkeypatch):
    monkeypatch.setattr(hrq, "children_peak_rss_bytes", lambda: 123)
    assert hrq.sigkill_classification(-9) == {
        "failure_class": "resource_exhausted",
        "peak_rss_bytes": 123,
        "peak_rss_basis": hrq.PEAK_RSS_BASIS,
    }
    assert hrq.sigkill_classification(-9, hub_killed=True) == {}
    assert [hrq.sigkill_classification(code) for code in (0, 1, 9, -15, None, True)] == [{}] * 6
    monkeypatch.setattr(hrq, "children_peak_rss_bytes", lambda: None)
    assert hrq.sigkill_classification(-9) == {"failure_class": "resource_exhausted"}


# --- host job --------------------------------------------------------------------------


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "p"
    root.mkdir()

    def fake_tree(repo_root: Path, job_id: str, _oid: str) -> Path:
        path, home = host_job._tree_paths(repo_root, job_id)
        path.mkdir(parents=True)
        home.mkdir()
        return path

    monkeypatch.setattr(host_job, "resolve_commit", lambda _root, _commit: "0" * 40)
    monkeypatch.setattr(host_job, "_create_tree", fake_tree)
    monkeypatch.setattr(host_job, "_changed_files", lambda _tree: [])
    return root


def _step(code: str = "pass", name: str = "go", **extra) -> dict:
    return {"name": name, "kind": "run", "argv": [sys.executable, "-c", code], **extra}


def _start(repo: Path, db: Path, steps: list[dict], **kwargs) -> dict:
    return host_job.start(
        repo, steps, db_path=db, spawn=False, resource_wait_seconds=10, **kwargs
    )


def _record(reply: dict) -> dict:
    return json.loads(Path(reply["record_path"]).read_text(encoding="utf-8"))


def test_a_job_declaration_reaches_the_queue_and_the_lease(repo, db):
    reply = _start(repo, db, [_step()], resources={"ram_gb": 0.01, "cores": 2})
    assert _record(reply)["resources"] == {"ram_gb": 0.01, "cores": 2, "gpu": 0}
    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_COMPLETED, record
    assert record["lease"]["resources"] == {"ram_gb": 0.01, "cores": 2, "gpu": 0}


def test_run_steps_declare_the_job_by_their_largest_need(repo, db):
    steps = [_step(resources=_need(4)), _step(name="b", resources={"ram_gb": 2, "cores": 8})]
    assert _record(_start(repo, db, steps))["resources"] == {"ram_gb": 4.0, "cores": 8, "gpu": 0}
    with pytest.raises(host_job.HostJobError, match="host_job_resources_undeclared_step:b"):
        _start(repo, db, [_step(resources=_need(4)), _step(name="b")])


def test_an_undeclared_job_records_no_resources(repo, db):
    reply = _start(repo, db, [_step()])
    assert "resources" not in _record(reply)
    assert "resources" not in host_job.run_job(reply["record_path"])["lease"]


def test_a_bad_job_declaration_is_refused_by_name(repo, db):
    reply = host_job.start_reply(repo, steps=[_step()], db_path=db, resources={"ram_gb": 0})
    assert reply["ok"] is False and reply["reason_code"] == "host_job_resources_invalid"


def _assert_killed(repo: Path, reply: dict, record: dict) -> None:
    assert record["state"] == host_job.STATE_FAILED and record["failed_step"] == "go"
    assert record["failure_reason"] == "resource_exhausted"
    assert record["rows"][0]["failure_class"] == "resource_exhausted"
    receipt = json.loads(host_job.receipt_path(repo, reply["job_id"]).read_text(encoding="utf-8"))
    assert receipt["failure_reason"] == "resource_exhausted"
    assert receipt["steps"][0]["failure_class"] == "resource_exhausted"


def test_a_killed_job_step_is_infra_in_record_receipt_and_callback(repo, db, monkeypatch):
    from aiworkhub import callback_store

    sent: list[str] = []
    monkeypatch.setattr(
        callback_store, "enqueue_callback", lambda *args, **_kw: sent.append(args[3]) or True
    )
    monkeypatch.setattr(host_job, "_run_step", lambda *_a, **_kw: {"rc": -9})
    monkeypatch.setattr(hrq, "children_peak_rss_bytes", lambda: 77)
    callback = {"task_id": "T", "provider": "claude", "thread_id": "thread-1"}
    reply = _start(repo, db, [_step()], callback=callback)
    record = host_job.run_job(reply["record_path"])
    _assert_killed(repo, reply, record)
    assert record["rows"][0]["peak_rss_bytes"] == 77
    assert sent == ["blocked"]  # never ``validation_failed``
    brief = host_job.brief_record(record)
    assert brief["failure_reason"] == "resource_exhausted"
    assert brief["rows"][0]["peak_rss_bytes"] == 77


@pytest.mark.skipif(os.name == "nt", reason="SIGKILL is POSIX only")
def test_a_really_sigkilled_step_is_classified_with_its_peak_rss(repo, db):
    reply = _start(repo, db, [_step("import os; os.kill(os.getpid(), 9)")])
    record = host_job.run_job(reply["record_path"])
    _assert_killed(repo, reply, record)
    assert record["rows"][0]["peak_rss_bytes"] > 0


# --- host validation stage ---------------------------------------------------------------


@pytest.fixture()
def host(monkeypatch: pytest.MonkeyPatch):
    """Sets the observed free RAM in xdist-worker budgets; 16 cores give a core bound of 12."""
    worker = validation_runner.XDIST_WORKER_MEMORY_BUDGET_BYTES
    monkeypatch.delenv(validation_runner.XDIST_WORKER_MEMORY_ENV, raising=False)
    monkeypatch.setattr(parallelism, "get_cpu_capacity", lambda: 16)

    def set_free(workers: int | None) -> None:
        free = None if workers is None else workers * worker
        monkeypatch.setattr(platform_io, "available_memory_bytes", lambda *_a: free)
        monkeypatch.setattr(platform_io, "total_memory_bytes", lambda *_a: free)

    set_free(16)
    return set_free


@pytest.mark.parametrize(
    ("free_workers", "bound"), [(64, 12), (16, 12), (8, 6), (4, 3), (1, 1), (None, 12)]
)
def test_the_worker_bound_follows_free_memory_and_cores(host, free_workers, bound):
    host(free_workers)
    assert hvs.stage_worker_bound() == bound


def _spec(commands=(), tests=(), processes=0) -> hvs.HostStageSpec:
    return hvs.HostStageSpec(tuple(commands), tuple(tests), processes)


def test_the_stage_declares_what_it_will_use_and_fits_its_own_budget(host):
    workers, declared = hvs.stage_resources(_spec(commands=[("git", "status")]))
    assert workers == 1  # NF-2026-03167: git is one process, whatever the host allows
    assert declared == {"ram_gb": 1.5, "cores": 1, "gpu": 0}
    request = hrq.resource_request(declared)
    assert hrq._fits(request, [], hrq.host_observer(request)())
    workers, declared = hvs.stage_resources(AUTO_COMMAND)
    assert workers == 9  # 16 budgets, the 25% reserve taken twice
    assert declared == {"ram_gb": 9 * 1.5, "cores": 9, "gpu": 0}
    request = hrq.resource_request(declared)
    assert hrq._fits(request, [], hrq.host_observer(request)())
    assert hvs.stage_resources(_spec(tests=["tests/a.py"], processes=8))[0] == 1


def _run_stage(tmp_path: Path, db: Path, spec: hvs.HostStageSpec, runner) -> dict:
    tree = tmp_path / "tree"
    (tree / "tests").mkdir(parents=True)
    (tree / "tests" / "a.py").write_text("", encoding="utf-8")
    candidate = tmp_path / "candidate"
    candidate.mkdir()

    def build() -> hvs.TreeHandle:
        return hvs.TreeHandle(path=tree, record={}, changed=lambda: [], cleanup=lambda: None)

    return hvs.run_host_stage(
        repo_root=tmp_path, request_id="req_01003", task_id="T", spec=spec,
        tree_ops=hvs.TreeOps(build_candidate=build, build_base=build), base_oid="b" * 40,
        candidate_root=candidate, allowed_writes=(), db_path=db, runner=runner,
        resource_wait_seconds=10, resource_kwargs={"is_alive": _alive, "poll_seconds": 0.01},
    )


def _row(code: int, output: str = "") -> dict:
    return {"returncode": code, "timed_out": False, "stdout_tail": output, "stderr_tail": ""}


SWEEP = _spec(tests=["tests/a.py"], processes=1)
COMMAND = _spec(commands=[("git", "status")])
AUTO_COMMAND = _spec(commands=[("python", "-m", "pytest", "-n", "auto", "tests/a.py")])


@pytest.mark.parametrize("spec", [COMMAND, SWEEP], ids=["command", "sweep"])
def test_a_killed_validation_step_is_a_transient_error_not_a_failure(
    tmp_path, db, host, monkeypatch, spec
):
    monkeypatch.setattr(hrq, "children_peak_rss_bytes", lambda: 55)
    result = _run_stage(tmp_path, db, spec, lambda argv, cwd: _row(-9))
    assert result["state"] == "error"  # re-run by the next accept; ``failed`` would be final
    assert result["error"] == "resource_exhausted:sigkill:peak_rss_bytes=55"
    assert result["failure_class"] == "resource_exhausted" and result["peak_rss_bytes"] == 55
    assert result["resource"]["resources"]["gpu"] == 0


def test_a_killed_base_shard_never_fails_the_candidate(tmp_path, db, host):
    red = "F\nFAILED tests/a.py::test_x - assert 0\n1 failed in 0.01s\n"
    replies = iter([_row(1, red), _row(-9)])
    result = _run_stage(tmp_path, db, SWEEP, lambda argv, cwd: next(replies))
    assert result["state"] == "error" and result["failure_class"] == "resource_exhausted"


@pytest.mark.parametrize("extra", [{"timed_out": True}, {"stalled": True}])
def test_a_row_the_stage_killed_itself_stays_a_failure(tmp_path, db, host, extra):
    result = _run_stage(tmp_path, db, COMMAND, lambda argv, cwd: {**_row(-9), **extra})
    assert result["state"] == "failed" and "failure_class" not in result


def test_the_lane_auto_width_is_lowered_never_raised(tmp_path, monkeypatch):
    key, seen = validation_runner.XDIST_AUTO_NUM_WORKERS_ENV, []
    monkeypatch.setattr(hvs, "validation_command", lambda *_a, **_kw: (["x"], {key: "4"}))
    runner = hvs.HostRunner(None, tmp_path)
    monkeypatch.setattr(runner, "_run_bound", lambda _b, _c, env: seen.append(env[key]) or {})
    for workers in (2, 9):
        hvs._xdist_capped(runner, workers)(["x"], tmp_path)
    assert seen == ["2", "4"]


def test_a_one_worker_stage_never_declares_more_than_the_host_capacity(
    tmp_path, db, host, monkeypatch
):
    host(1)  # free == installed == one default worker budget
    monkeypatch.setattr(validation_runner, "xdist_worker_memory_budget_bytes", lambda: 64 * GIB)
    capacity_gb = hrq.ram_budget_bytes(platform_io.total_memory_bytes()) / GIB
    workers, declared = hvs.stage_resources(AUTO_COMMAND)
    assert workers == 1 and declared["ram_gb"] <= capacity_gb
    lease = hrq.acquire(db, CPU, "stage", max_wait_seconds=1, is_alive=_alive, resources=declared)
    hrq.release(db, lease.entry_id)
    result = _run_stage(tmp_path, db, COMMAND, lambda argv, cwd: _row(0))
    assert result["resource"]["resources"] == declared
    host(None)  # unknown memory keeps the uncapped declaration
    declared = hvs.stage_resources(AUTO_COMMAND)[1]
    assert declared["ram_gb"] == hvs.stage_worker_bound(spare=True) * 64


def test_a_one_worker_stage_fits_when_free_ram_is_below_installed_ram(host, monkeypatch):
    host(1)  # free RAM is one worker budget; installed RAM is far larger
    monkeypatch.setattr(platform_io, "total_memory_bytes", lambda *_a: 64 * GIB)
    workers, declared = hvs.stage_resources(AUTO_COMMAND)
    request = hrq.resource_request(declared)
    assert workers == 1 and hrq._fits(request, [], hrq.host_observer(request)())


def test_the_manager_tool_forwards_resources(tmp_path, monkeypatch):
    from aiworkhub import server

    seen: list[object] = []
    monkeypatch.setattr(server.core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        host_job, "start_reply", lambda _root, **kwargs: seen.append(kwargs["resources"]) or {}
    )
    server.aiworkhub_manager_host_job_start(steps=[])
    server.aiworkhub_manager_host_job_start(steps=[], resources=NEED)
    assert seen == [None, NEED]
    assert "resources:" in (server.aiworkhub_manager_host_job_start.__doc__ or "")


def test_a_resume_keeps_the_recorded_resources_and_refuses_another(repo, db):
    reply = _start(repo, db, [_step()], resources=_need(1))
    assert host_job.run_job(reply["record_path"])["state"] == host_job.STATE_COMPLETED
    resume = {"resume_job_id": reply["job_id"], "resume_from": "go", "spawn": False}
    with pytest.raises(host_job.HostJobError, match="host_job_resume_resources_conflict"):
        host_job.start(repo, resources=_need(2), **resume)
    again = host_job.start(repo, resources=_need(1), **resume)
    assert _record(again)["resources"] == {"ram_gb": 1.0, "cores": 1, "gpu": 0}
