"""NF-2026-02526: host validation rows enforce the stall window; stalled finalizations are reported.

* ``host_validation_stage.run_argv`` runs under ``validation_stall.StallWatchdog``:
  a silent, idle row is killed with its whole tree as ``stalled_after:<s>``;
  a row that keeps writing output lives until it finishes.
* ``finalize_retry_dispatch.finalization_stall_report`` reports a finalizing
  request whose progress stamp is past its stall window whatever the
  supervisor state; ``stale_recovery`` lists it and ``doctor`` flags it.
"""

from __future__ import annotations

import copy
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    doctor,
    finalize_retry_dispatch,
    host_validation_stage as hvs,
    manager_route_probe,
    process_launcher,
    repo_policy,
    stale_recovery,
    validation_stall,
)
from conftest import wall_clock_scale  # noqa: E402

WINDOW = 2
POLL = validation_stall.StallWatchdog(WINDOW).poll_seconds
# Interpreter start-up and tree termination are outside the watchdog's own
# window + 2 * poll bound; this slack absorbs them on a loaded host.
LAUNCH_SLACK_SECONDS = 4.0
GRACE = finalize_retry_dispatch.VALIDATION_DEADLINE_GRACE_SECONDS
SPEC = hvs.HostStageSpec(commands=(), sweep_tests=(), sweep_processes=1)


@pytest.fixture(autouse=True)
def _isolated_liveness(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(validation_stall, "_PROGRESS_EPOCHS", {})
    monkeypatch.setattr(validation_stall, "_BOUND_LIMITS", {})
    monkeypatch.delenv(validation_stall.STALL_SECONDS_ENV, raising=False)


def _python(code: str, *args: str) -> list[str]:
    return [sys.executable, "-I", "-S", "-c", code, *args]


def _repo_with_policy(tmp_path: Path, **validation: object) -> Path:
    root = tmp_path / "repo"
    path = repo_policy.policy_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    policy = copy.deepcopy(repo_policy.DEFAULT_POLICY)
    policy["validation"].update(validation)
    path.write_text(json.dumps(policy), encoding="utf-8")
    return root


def _wait_gone(pid: int, seconds: float = 15.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not manager_route_probe.pid_alive(pid):
            return True
        time.sleep(0.1)
    return not manager_route_probe.pid_alive(pid)


# --------------------------------------------------------------------------- #
# run_argv: the stall watchdog.
# --------------------------------------------------------------------------- #

@pytest.mark.wall_clock_bound
def test_silent_row_is_killed_at_the_stall_window(tmp_path: Path) -> None:
    argv = _python("import time; time.sleep(60)")
    started = time.monotonic()
    row = hvs.run_argv(argv, tmp_path, timeout_seconds=120, stall_seconds=WINDOW)
    elapsed = time.monotonic() - started

    assert row["stalled"] is True
    assert row["stall_reason"] == "stalled_after:2"
    assert row["timed_out"] is False
    assert row["returncode"] != 0
    assert "failed_tests" in row and "stdout_tail" in row and "stderr_tail" in row
    assert WINDOW <= row["duration_seconds"] <= WINDOW + 2 * POLL + LAUNCH_SLACK_SECONDS, row
    assert elapsed < 60 * wall_clock_scale()
    assert hvs.host_command_failed(SPEC, argv, row) is True
    summary = hvs._row_summary(row)
    assert summary["stalled"] is True and summary["stall_reason"] == "stalled_after:2"
    assert validation_stall.last_progress_epoch() is None


def test_writing_row_outlives_the_window_and_passes(tmp_path: Path) -> None:
    code = (
        "import time\n"
        "for i in range(16):\n"
        "    print('tick', i, flush=True)\n"
        "    time.sleep(0.25)\n"
    )
    argv = _python(code)
    published: list[float] = []
    done = threading.Event()

    def _sample() -> None:
        while not done.is_set():
            stamp = validation_stall.last_progress_epoch()
            if stamp is not None:
                published.append(stamp)
            time.sleep(0.05)

    sampler = threading.Thread(target=_sample, daemon=True)
    sampler.start()
    try:
        row = hvs.run_argv(argv, tmp_path, timeout_seconds=120, stall_seconds=WINDOW)
    finally:
        done.set()
        sampler.join(5)

    assert row["returncode"] == 0, row
    assert "stalled" not in row and "stall_reason" not in row
    assert row["timed_out"] is False
    assert row["duration_seconds"] > WINDOW  # it outlived one stall window
    assert row["stdout_tail"].count("tick") == 16
    assert hvs.host_command_failed(SPEC, argv, row) is False
    assert published, "progress was never published while the row ran"
    assert validation_stall.last_progress_epoch() is None  # withdrawn after run_argv returned


def test_a_stall_kills_the_whole_process_tree(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    code = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-I', '-S', '-c', 'import time; time.sleep(120)'])\n"
        "with open(sys.argv[1], 'w') as handle:\n"
        "    handle.write(str(child.pid))\n"
        "time.sleep(120)\n"
    )
    row = hvs.run_argv(
        _python(code, str(pid_file)), tmp_path, timeout_seconds=120, stall_seconds=WINDOW
    )
    assert row["stalled"] is True, row
    grandchild = int(pid_file.read_text(encoding="utf-8"))
    assert _wait_gone(grandchild), f"grandchild {grandchild} survived the stall kill"


def test_the_stall_kill_runs_on_the_thread_that_owns_the_output_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The watchdog thread only flags the stall; the owner kills and waits for the tree.

    Otherwise the owner closes and removes the stdout/stderr scratch files while
    a descendant still holds them (WinError 32 on the TemporaryDirectory cleanup).
    """
    owner = threading.get_ident()
    killers: list[int] = []
    real_terminate = hvs._terminate_tree

    def _recording(proc: object) -> None:
        killers.append(threading.get_ident())
        real_terminate(proc)  # type: ignore[arg-type]

    monkeypatch.setattr(hvs, "_terminate_tree", _recording)
    row = hvs.run_argv(
        _python("import time; time.sleep(60)"), tmp_path, timeout_seconds=120, stall_seconds=WINDOW
    )
    assert row["stalled"] is True, row
    assert killers and set(killers) == {owner}, killers


def test_a_scratch_dir_still_held_is_named_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[str] = []
    real_rmtree = hvs.shutil.rmtree

    def _held(path: object, *args: object, **kwargs: object) -> None:
        attempts.append(str(path))
        raise PermissionError(13, "held by another process", str(path))

    monkeypatch.setattr(hvs, "SCRATCH_CLEANUP_SECONDS", 0.3)
    monkeypatch.setattr(hvs.shutil, "rmtree", _held)
    row = hvs.run_argv(_python("print('ok')"), tmp_path, timeout_seconds=60, stall_seconds=WINDOW)
    monkeypatch.undo()

    assert row["returncode"] == 0 and "ok" in row["stdout_tail"], row
    assert row["scratch_cleanup_error"].startswith("PermissionError:"), row
    assert len(attempts) >= 2  # retried within the bound before naming it
    real_rmtree(attempts[0])  # this test's own leftover


def test_an_unusable_explicit_window_uses_the_default() -> None:
    assert hvs._stall_window(None) == validation_stall.STALL_SECONDS
    for bad in (0, -1, True, "2", float("nan"), validation_stall.LIMIT_CEILING_SECONDS + 1):
        assert hvs._stall_window(bad) == validation_stall.STALL_SECONDS  # type: ignore[arg-type]
    assert hvs._stall_window(3) == 3.0


def test_host_runner_binds_the_repository_window_and_clears_it(tmp_path: Path) -> None:
    root = _repo_with_policy(tmp_path, stall_seconds=WINDOW, max_row_seconds=60)
    runner = hvs.HostRunner(SimpleNamespace(repo=root), tmp_path / "scratch")
    row = runner._run_bound(_python("import time; time.sleep(60)"), tmp_path, dict(os.environ))
    assert row["stalled"] is True and row["stall_reason"] == "stalled_after:2", row
    assert "stall_limits_error" not in row
    assert validation_stall._BOUND_LIMITS == {}


def test_host_runner_with_an_unreadable_policy_keeps_the_default_window(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    path = repo_policy.policy_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    policy = copy.deepcopy(repo_policy.DEFAULT_POLICY)
    policy["validation"]["stall_seconds"] = 0
    path.write_text(json.dumps(policy), encoding="utf-8")
    runner = hvs.HostRunner(SimpleNamespace(repo=root), tmp_path / "scratch")
    row = runner._run_bound(_python("print('ok')"), tmp_path, dict(os.environ))
    assert row["returncode"] == 0 and "stalled" not in row
    assert row["stall_limits_error"]
    assert validation_stall._BOUND_LIMITS == {}


def test_row_failed_treats_a_stalled_row_as_failed() -> None:
    assert hvs._row_failed({"returncode": 0, "timed_out": False, "stalled": True}) is True
    assert hvs._row_failed({"returncode": 0, "timed_out": False}) is False


# --------------------------------------------------------------------------- #
# finalization_stall_report / stale_recovery / doctor.
# --------------------------------------------------------------------------- #

RID, TID, RUNNER = "nf02526-request", "nf02526-task", "codex_a"
NOW = 1_800_000_000.0


def _manager(tmp_path: Path) -> process_launcher.ProcessManager:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "process_log.jsonl",
        process_dir=tmp_path / "proc",
        isolation_enabled=False,
    )


def _finalizing(tmp_path: Path, **section_extra: object) -> tuple[process_launcher.ProcessManager, Path]:
    """A ``finalizing`` request whose supervisor is ``running`` and whose finalizer is this process."""
    mgr = _manager(tmp_path)
    status_path = tmp_path / "supervisor_status.json"
    process_launcher.write_json_0600(status_path, {
        "state": "running",
        "child_pid": os.getpid(),
        process_launcher.FINALIZER_STATUS_SECTION: {
            "pid": os.getpid(),
            "pid_start_ticks": 1,
            "heartbeat_at_epoch": NOW,
            "phase": process_launcher.FINALIZER_VALIDATING_PHASE,
            "total": 1,
            "elapsed_seconds": 10.0,
            **section_extra,
        },
    })
    mgr._append_event({
        "request_id": RID, "task_id": TID, "runner": RUNNER, "state": "running",
        "pid": os.getpid(), "pid_start_ticks": 1,
        "supervisor_status_path": str(status_path),
    })
    mgr._append_event({"request_id": RID, "task_id": TID, "runner": RUNNER, "state": "finalizing"})
    return mgr, status_path


def _report(tmp_path: Path, **section_extra: object) -> dict | None:
    mgr, _status = _finalizing(tmp_path, **section_extra)
    latest = finalize_retry_dispatch._pending_latest(mgr, RID)
    return finalize_retry_dispatch.finalization_stall_report(latest, now_epoch=NOW)


def test_stale_stamp_on_a_live_running_finalizer_is_reported(tmp_path: Path) -> None:
    stale = NOW - (600 + GRACE + 5)
    mgr, _status = _finalizing(tmp_path, progress_at_epoch=stale,
                               stall_seconds=600.0, max_row_seconds=14_400)
    latest = finalize_retry_dispatch._pending_latest(mgr, RID)
    # The dead-finalizer path cannot see it: the supervisor is still running.
    assert finalize_retry_dispatch.dead_finalizer_reason(latest, now_epoch=NOW) == ""
    report = finalize_retry_dispatch.finalization_stall_report(latest, now_epoch=NOW)
    assert report == {
        "request_id": RID,
        "task_id": TID,
        "phase": process_launcher.FINALIZER_VALIDATING_PHASE,
        "stall_seconds": 600.0,
        "progress_at_epoch": stale,
        "stalled_for_seconds": round(NOW - stale, 3),
    }


def test_fresh_stamp_is_not_reported(tmp_path: Path) -> None:
    assert _report(tmp_path, progress_at_epoch=NOW - (600 + GRACE - 5),
                   stall_seconds=600.0, max_row_seconds=14_400) is None


@pytest.mark.parametrize("extra", [
    {},  # no progress stamp: nothing to judge
    {"progress_at_epoch": NOW - 10_000, "stall_seconds": "600"},
    {"progress_at_epoch": NOW - 10_000, "stall_seconds": True},
    {"progress_at_epoch": NOW - 10_000, "stall_seconds": 0},
    {"progress_at_epoch": NOW - 10_000, "max_row_seconds": -1},
    {"progress_at_epoch": "old"},
    {"progress_at_epoch": NOW + 10_000},
])
def test_malformed_or_absent_limits_answer_none(tmp_path: Path, extra: dict) -> None:
    assert _report(tmp_path, **extra) is None


def test_malformed_latest_answers_none(tmp_path: Path) -> None:
    report = finalize_retry_dispatch.finalization_stall_report
    assert report({}, now_epoch=NOW) is None
    assert report({"state": "running"}, now_epoch=NOW) is None
    assert report({"state": "finalizing"}, now_epoch=NOW) is None
    missing = str(tmp_path / "absent.json")
    assert report({"state": "finalizing", "supervisor_status_path": missing}, now_epoch=NOW) is None
    assert report("not-a-mapping", now_epoch=NOW) is None  # type: ignore[arg-type]


def test_recovery_lists_the_stalled_finalization_without_writing(tmp_path: Path) -> None:
    stale = time.time() - (600 + GRACE + 60)
    mgr, status_path = _finalizing(tmp_path, progress_at_epoch=stale,
                                   stall_seconds=600.0, max_row_seconds=14_400)
    ledger = tmp_path / "process_log.jsonl"
    before = (ledger.read_bytes(), status_path.read_bytes())

    reply = stale_recovery.build_recovery_actions(inbox={}, launch_log={}, manager=mgr)

    assert (ledger.read_bytes(), status_path.read_bytes()) == before
    assert reply["readonly"] is True
    assert [row["request_id"] for row in reply["stalled_finalizations"]] == [RID]
    assert reply["stalled_finalizations"][0]["task_id"] == TID
    assert reply["counts"]["stalled_finalizations"] == 1
    assert "stalled_finalizations_error" not in reply

    verdict = doctor.stale_processing_result(reply)
    assert verdict["ok"] is False
    assert verdict["error"] == "stalled_finalization:1"


def test_recovery_with_a_fresh_finalization_stays_ok(tmp_path: Path) -> None:
    mgr, _status = _finalizing(tmp_path, progress_at_epoch=time.time() - 1,
                               stall_seconds=600.0, max_row_seconds=14_400)
    reply = stale_recovery.build_recovery_actions(inbox={}, launch_log={}, manager=mgr)
    assert reply["stalled_finalizations"] == []
    assert reply["counts"]["stalled_finalizations"] == 0
    assert doctor.stale_processing_result(reply) == {"ok": True, "stale_processing": 0}


def test_recovery_with_an_unreadable_ledger_fails_closed() -> None:
    class _Broken:
        def _latest_by_request(self) -> dict:
            raise OSError("ledger unreadable")

    reply = stale_recovery.build_recovery_actions(inbox={}, launch_log={}, manager=_Broken())
    assert reply["counts"]["stalled_finalizations"] is None
    assert reply["stalled_finalizations_error"].startswith("OSError:")
    verdict = doctor.stale_processing_result(reply)
    assert verdict["ok"] is False and verdict["error"] == "stalled_finalization_unreadable"


def test_an_injected_snapshot_reads_no_live_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden() -> None:
        raise AssertionError("live manager read for an injected snapshot")

    monkeypatch.setattr(stale_recovery, "_finalizing_manager", _forbidden)
    reply = stale_recovery.build_recovery_actions(inbox={}, launch_log={})
    assert reply["counts"]["stalled_finalizations"] == 0


def test_doctor_counts_both_kinds_and_stays_ok_for_zero() -> None:
    zero = {"counts": {"stale_processing": 0, "stalled_finalizations": 0}}
    assert doctor.stale_processing_result(zero) == {"ok": True, "stale_processing": 0}
    both = {"counts": {"stale_processing": 2, "stalled_finalizations": 3}}
    verdict = doctor.stale_processing_result(both)
    assert verdict["ok"] is False
    assert verdict["error"] == "stale_processing:2,stalled_finalization:3"
    for bad in (None, True, -1, "1"):
        reply = {"counts": {"stale_processing": 0, "stalled_finalizations": bad}}
        assert doctor.stale_processing_result(reply)["error"] == "stalled_finalization_unreadable"
