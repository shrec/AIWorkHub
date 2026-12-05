"""NF-2026-02486: a validation row lives while its liveness evidence advances.

Owner rule: output bytes or process-tree CPU keep a row alive up to the large
``max_row_seconds`` backstop; only a stalled row dies at the stall window.  The
reconciler decides "hung" from the watchdog's progress stamp, never from the
clock or a fresh heartbeat alone.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    finalize_retry_dispatch,
    process_launcher,
    repo_policy,
    validation_stall,
)
from aiworkhub.worker_workspace import MAX_VALIDATION_SECONDS  # noqa: E402

OLD_ROW_CAP_SECONDS = 1_800
GRACE = finalize_retry_dispatch.VALIDATION_DEADLINE_GRACE_SECONDS
HAS_CPU_PROBE = validation_stall.process_tree_cpu_seconds(os.getpid()) is not None


@pytest.fixture(autouse=True)
def _isolated_liveness(monkeypatch: pytest.MonkeyPatch) -> None:
    """A private liveness registry per test, and children at the runner's priority.

    The priority patch mirrors test_validation_stall_nf02269: these windows are
    shorter than the OS starvation boost, so a below-normal CPU burner could
    look idle beside busy siblings.
    """

    monkeypatch.setattr(validation_stall, "_PROGRESS_EPOCHS", {})
    monkeypatch.setattr(validation_stall, "_BOUND_LIMITS", {})
    monkeypatch.delenv(validation_stall.STALL_SECONDS_ENV, raising=False)
    monkeypatch.setattr(validation_stall, "background_creationflags", lambda: 0)
    monkeypatch.setattr(validation_stall, "lower_background_priority", lambda pid: None)


def _repo_with_policy(tmp_path: Path, **validation: object) -> Path:
    root = tmp_path / "repo"
    path = repo_policy.policy_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    policy = copy.deepcopy(repo_policy.DEFAULT_POLICY)
    policy["validation"].update(validation)
    path.write_text(json.dumps(policy), encoding="utf-8")
    return root


def _python(code: str) -> list[str]:
    # -I -S: these children need only the stdlib, so skip site/.pth processing
    # and keep interpreter startup short on a loaded host.
    return [sys.executable, "-I", "-S", "-c", code]


def _run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return validation_stall.run_watched(
        argv, text=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, timeout=timeout, check=False, shell=False,
    )


# --------------------------------------------------------------------------- #
# Policy: validation.stall_seconds / validation.max_row_seconds, fail closed.
# --------------------------------------------------------------------------- #

def test_policy_defaults_are_the_stall_window_and_the_default_backstop() -> None:
    section = repo_policy.validate_policy(copy.deepcopy(repo_policy.DEFAULT_POLICY))["validation"]
    assert section["stall_seconds"] == 600 == int(validation_stall.STALL_SECONDS)
    assert section["max_row_seconds"] == 14_400 == MAX_VALIDATION_SECONDS
    assert type(section["stall_seconds"]) is int and type(section["max_row_seconds"]) is int


def test_policy_accepts_a_valid_override(tmp_path: Path) -> None:
    root = _repo_with_policy(tmp_path, stall_seconds=30, max_row_seconds=86_400)
    section = repo_policy.load_policy(root)["validation"]
    assert section["stall_seconds"] == 30
    assert section["max_row_seconds"] == 86_400
    assert section["required_check_ids"] == []


@pytest.mark.parametrize("key", ["stall_seconds", "max_row_seconds"])
@pytest.mark.parametrize("bad", [0, -1, 86_401, "600", True, 1.5, None])
def test_policy_refuses_a_malformed_limit(key: str, bad: object) -> None:
    policy = copy.deepcopy(repo_policy.DEFAULT_POLICY)
    policy["validation"][key] = bad
    with pytest.raises(repo_policy.RepoPolicyError, match=f"^{key}_out_of_range$"):
        repo_policy.validate_policy(policy)


def test_resolve_limits_reads_policy_and_the_env_still_wins_for_stall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert validation_stall.resolve_limits(tmp_path / "absent") == (
        validation_stall.STALL_SECONDS, MAX_VALIDATION_SECONDS,
    )
    root = _repo_with_policy(tmp_path, stall_seconds=45, max_row_seconds=7_200)
    assert validation_stall.resolve_limits(root) == (45.0, 7_200)
    monkeypatch.setenv(validation_stall.STALL_SECONDS_ENV, "2.5")
    assert validation_stall.resolve_limits(root) == (2.5, 7_200)
    monkeypatch.setenv(validation_stall.STALL_SECONDS_ENV, "junk")  # not positive: policy
    assert validation_stall.resolve_limits(root) == (45.0, 7_200)
    monkeypatch.setenv(validation_stall.STALL_SECONDS_ENV, "86401")  # above the ceiling
    with pytest.raises(ValueError, match="above_ceiling"):
        validation_stall.resolve_limits(root)


def test_resolve_limits_fails_closed_on_a_malformed_policy(tmp_path: Path) -> None:
    root = _repo_with_policy(tmp_path, max_row_seconds="14400")
    with pytest.raises(repo_policy.RepoPolicyError, match="max_row_seconds_out_of_range"):
        validation_stall.resolve_limits(root)
    with pytest.raises(repo_policy.RepoPolicyError):
        validation_stall.bind_row_limits(root, None)
    assert validation_stall._BOUND_LIMITS == {}  # nothing bound on a refusal


# --------------------------------------------------------------------------- #
# The row clamp: max_row_seconds, never the old 1800 s constant.
# --------------------------------------------------------------------------- #

def test_row_backstop_is_max_row_seconds_not_the_old_cap(tmp_path: Path) -> None:
    default_bound, fields = validation_stall.bind_row_limits(tmp_path / "absent", None)
    validation_stall.clear_row_limits()
    assert default_bound == MAX_VALIDATION_SECONDS > OLD_ROW_CAP_SECONDS
    assert fields == {"stall_seconds": validation_stall.STALL_SECONDS,
                      "max_row_seconds": MAX_VALIDATION_SECONDS}

    root = _repo_with_policy(tmp_path, stall_seconds=30, max_row_seconds=20_000)
    try:
        assert validation_stall.bind_row_limits(root, None)[0] == 20_000
        assert validation_stall.bind_row_limits(root, 10**6)[0] == 20_000
        assert validation_stall.bind_row_limits(root, 5)[0] == 5  # an explicit lower cap
        assert validation_stall.bind_row_limits(root, 0)[0] == 1
        assert validation_stall.StallWatchdog().window == 30.0  # this thread's binding
        seen: list[float] = []
        other = threading.Thread(target=lambda: seen.append(validation_stall.stall_seconds()))
        other.start()
        other.join()
        assert seen == [validation_stall.STALL_SECONDS]  # bound per validating thread
    finally:
        validation_stall.clear_row_limits()
    assert validation_stall.StallWatchdog().window == validation_stall.STALL_SECONDS
    assert validation_stall._BOUND_LIMITS == {}


# --------------------------------------------------------------------------- #
# Real children under small policy limits.
# --------------------------------------------------------------------------- #

def test_row_that_keeps_printing_past_stall_and_the_old_cap_is_not_killed(tmp_path: Path) -> None:
    # An 8 s window: interpreter startup inside the Windows AppContainer on a
    # loaded host was measured blocking past a 4 s window before the first
    # tick, with no output or visible CPU (canonical run, NF-2026-02486 r1).
    stall = 8
    old_cap = 9.0  # the 1800 s cap, scaled down: the row must outlive it
    root = _repo_with_policy(tmp_path, stall_seconds=stall, max_row_seconds=60)
    code = (
        "import time\n"
        "for i in range(50):\n"
        "    print('tick', i, flush=True)\n"
        "    time.sleep(0.2)\n"
    )
    stamps: list[float] = []
    stop = threading.Event()

    def _sample() -> None:  # the heartbeat's view: another thread reads the stamp
        while not stop.wait(0.1):
            stamp = validation_stall.last_progress_epoch()
            if stamp is not None:
                stamps.append(stamp)

    sampler = threading.Thread(target=_sample, daemon=True)
    try:
        bounded, _fields = validation_stall.bind_row_limits(root, None)
        assert bounded == 60 > old_cap
        sampler.start()
        started = time.monotonic()
        result = _run(_python(code), bounded)
        elapsed = time.monotonic() - started
    finally:
        stop.set()
        sampler.join(5)
        validation_stall.clear_row_limits()
    assert result.returncode == 0
    assert result.stdout.count("tick") == 50
    assert elapsed > old_cap > stall  # outlived the stall window and the old cap, never killed
    assert stamps and stamps == sorted(stamps) and stamps[-1] > stamps[0]
    assert validation_stall.last_progress_epoch() is None  # withdrawn when the row ended


def test_silent_idle_row_dies_at_the_stall_window_as_hung(tmp_path: Path) -> None:
    root = _repo_with_policy(tmp_path, stall_seconds=4, max_row_seconds=30)
    command = "python -c sleep"
    try:
        bounded, fields = validation_stall.bind_row_limits(root, None)
        started = time.monotonic()
        with pytest.raises(validation_stall.ValidationStalled) as caught:
            _run(_python("import time; print('waiting', flush=True); time.sleep(60)"), bounded)
        elapsed = time.monotonic() - started
    finally:
        validation_stall.clear_row_limits()
    assert elapsed < 25, elapsed
    assert caught.value.stall_seconds == 4.0
    record: dict[str, object] = {"command": command, "timed_out": True, **fields,
                                 "stdout_tail": "waiting", "stderr_tail": ""}
    validation_stall.annotate_stalled(record, caught.value, command)
    assert record["failure_reason"] == "validation_hung:python -c sleep:4"
    assert record["stalled"] is True and "backstop" not in record
    assert record["max_row_seconds"] == 30
    detail = validation_stall.timeout_reason_detail(record, bounded)
    assert detail.startswith("validation_hung:python -c sleep:4:stdout=waiting")


@pytest.mark.skipif(not HAS_CPU_PROBE, reason="no dependency-free CPU probe: output bytes alone decide")
def test_busy_row_with_no_output_dies_at_the_backstop(tmp_path: Path) -> None:
    root = _repo_with_policy(tmp_path, stall_seconds=4, max_row_seconds=7)
    command = "python -c spin"
    code = (
        "import time\n"
        "end = time.monotonic() + 60\n"
        "n = 0\n"
        "while time.monotonic() < end:\n"
        "    n += 1\n"
    )
    try:
        bounded, fields = validation_stall.bind_row_limits(root, None)
        assert bounded == 7
        started = time.monotonic()
        with pytest.raises(validation_stall.ValidationBackstop) as caught:
            _run(_python(code), bounded)
        elapsed = time.monotonic() - started
    finally:
        validation_stall.clear_row_limits()
    assert not isinstance(caught.value, validation_stall.ValidationStalled)
    assert isinstance(caught.value, subprocess.TimeoutExpired)
    assert 6.5 <= elapsed < 30, elapsed
    record: dict[str, object] = {"command": command, "timed_out": True, **fields}
    validation_stall.annotate_stalled(record, caught.value, command)
    assert record["failure_reason"] == "validation_backstop:python -c spin:7"
    assert record["backstop"] is True and "stalled" not in record
    assert validation_stall.timeout_reason_detail(record, bounded).startswith(
        "validation_backstop:python -c spin:7:"
    )


def test_a_plain_timeout_keeps_the_validation_timeout_reason() -> None:
    record: dict[str, object] = {"command": "slow", "timed_out": True}
    validation_stall.annotate_stalled(record, subprocess.TimeoutExpired(["slow"], 5), "slow")
    assert "failure_reason" not in record
    assert validation_stall.timeout_reason_detail(record, 5) == "validation_timeout:slow:timeout_seconds=5"
    assert validation_stall.backstop_reason("pytest -q", 14_400) == "validation_backstop:pytest -q:14400"


# --------------------------------------------------------------------------- #
# The in-process progress registry.
# --------------------------------------------------------------------------- #

def test_watchdog_publishes_its_last_progress_epoch_and_withdraws_it() -> None:
    now, wall = [0.0], [1_000.0]
    dog = validation_stall.StallWatchdog(
        100, cpu_probe=lambda: None, clock=lambda: now[0], wall_clock=lambda: wall[0]
    )
    assert validation_stall.last_progress_epoch() is None
    dog.note_output(1)
    assert dog.check() is False
    assert validation_stall.last_progress_epoch() is None  # unmonitored: nothing published
    with dog.monitor(lambda: None):
        assert dog.check() is False
        assert validation_stall.last_progress_epoch() is None  # nothing advanced yet
        dog.note_output(4)
        now[0], wall[0] = 5.0, 1_005.0
        assert dog.check() is False
        assert validation_stall.last_progress_epoch() == 1_005.0
        now[0], wall[0] = 50.0, 1_050.0
        assert dog.check() is False  # no advance: the stamp stays at the last progress
        assert validation_stall.last_progress_epoch() == 1_005.0
    assert validation_stall.last_progress_epoch() is None  # cleared when the watchdog exits
    assert validation_stall._PROGRESS_EPOCHS == {}
    dog.note_output(2)
    now[0] = 60.0
    dog.check()  # a late sample after exit never re-publishes
    assert validation_stall.last_progress_epoch() is None


def test_liveness_fields_omit_what_is_not_known() -> None:
    assert validation_stall.liveness_fields() == {}
    validation_stall._BOUND_LIMITS[threading.get_ident()] = (600.0, 14_400)
    assert validation_stall.liveness_fields() == {"stall_seconds": 600.0, "max_row_seconds": 14_400}
    validation_stall._PROGRESS_EPOCHS[1] = 1_234.5
    validation_stall._PROGRESS_EPOCHS[2] = 1_200.0
    assert validation_stall.liveness_fields() == {
        "progress_at_epoch": 1_234.5, "stall_seconds": 600.0, "max_row_seconds": 14_400,
    }


def test_heartbeat_carries_the_progress_stamp_only_while_validating(tmp_path: Path) -> None:
    status_path = tmp_path / "supervisor_status.json"
    process_launcher.write_json_0600(status_path, {"state": "exited", "exit_code": 0})
    heartbeat = process_launcher._FinalizerHeartbeat("rid-nf02486")
    heartbeat._path = status_path
    heartbeat._identity = {"pid": 4103, "pid_start_ticks": 13}

    def section() -> dict:
        return process_launcher.read_supervisor_status(status_path)[
            process_launcher.FINALIZER_STATUS_SECTION
        ]

    heartbeat.note(process_launcher.FINALIZER_VALIDATING_PHASE, 2)
    assert {"progress_at_epoch", "stall_seconds", "max_row_seconds"}.isdisjoint(section())
    validation_stall._BOUND_LIMITS[threading.get_ident()] = (600.0, 14_400)
    validation_stall._PROGRESS_EPOCHS[7] = 1_700_000_000.0
    heartbeat.beat()
    written = section()
    assert written["progress_at_epoch"] == 1_700_000_000.0
    assert written["stall_seconds"] == 600.0 and written["max_row_seconds"] == 14_400
    assert process_launcher._bounded_finalization_progress(written)["total"] == 2
    heartbeat.note("reviewing", 0)  # not validating: no stamp
    assert {"progress_at_epoch", "stall_seconds", "max_row_seconds"}.isdisjoint(section())
    heartbeat.stop()


# --------------------------------------------------------------------------- #
# The reconciler: hung from progress, not the clock.
# --------------------------------------------------------------------------- #

SUPERVISOR = (4101, 11)
CHILD = (4102, 12)
FINALIZER = (4103, 13)
RID, TID, RUNNER = "nf02486-request", "nf02486-task", "codex_a"
NOW = 1_800_000_000.0


def _manager(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "process_log.jsonl",
        process_dir=tmp_path / "proc",
        isolation_enabled=False,
    )


def _only_finalizer_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        process_launcher, "_pid_matches", lambda pid, ticks: (pid, ticks) == FINALIZER
    )


def _section(*, beat: float = NOW, elapsed: float = 10.0, total: int = 2, **extra: object) -> dict:
    return {
        "pid": FINALIZER[0],
        "pid_start_ticks": FINALIZER[1],
        "heartbeat_at_epoch": beat,
        "phase": process_launcher.FINALIZER_VALIDATING_PHASE,
        "total": total,
        "elapsed_seconds": elapsed,
        **extra,
    }


def _reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, section: dict) -> str:
    mgr = _manager(tmp_path)
    status_path = tmp_path / "supervisor_status.json"
    process_launcher.write_json_0600(status_path, {
        "state": "exited",
        "exit_code": 0,
        "child_pid": CHILD[0],
        "child_pid_start_ticks": CHILD[1],
        process_launcher.FINALIZER_STATUS_SECTION: section,
    })
    mgr._append_event({
        "request_id": RID, "task_id": TID, "runner": RUNNER, "state": "running",
        "pid": SUPERVISOR[0], "pid_start_ticks": SUPERVISOR[1],
        "supervisor_status_path": str(status_path),
    })
    mgr._append_event({"request_id": RID, "task_id": TID, "runner": RUNNER, "state": "finalizing"})
    _only_finalizer_alive(monkeypatch)
    latest = finalize_retry_dispatch._pending_latest(mgr, RID)
    return finalize_retry_dispatch.dead_finalizer_reason(latest, now_epoch=NOW)


def test_fresh_progress_stamp_keeps_a_phase_older_than_the_old_cap_alive(tmp_path, monkeypatch):
    elapsed = 2 * OLD_ROW_CAP_SECONDS + GRACE + 5  # hung under the old 1800 s formula
    section = _section(elapsed=float(elapsed), progress_at_epoch=NOW - 10,
                       stall_seconds=600.0, max_row_seconds=14_400)
    assert _reason(tmp_path, monkeypatch, section) == ""


def test_stale_progress_stamp_with_a_fresh_heartbeat_is_hung(tmp_path, monkeypatch):
    section = _section(beat=NOW, elapsed=1_000.0, progress_at_epoch=NOW - (600 + GRACE + 5),
                       stall_seconds=600.0, max_row_seconds=14_400)
    assert _reason(tmp_path, monkeypatch, section) == finalize_retry_dispatch.VALIDATION_HUNG_REASON


def test_stamp_just_inside_the_stall_window_is_not_hung(tmp_path, monkeypatch):
    section = _section(elapsed=1_000.0, progress_at_epoch=NOW - (600 + GRACE - 5),
                       stall_seconds=600.0, max_row_seconds=14_400)
    assert _reason(tmp_path, monkeypatch, section) == ""


def test_a_fresh_stamp_never_outlives_the_backstop(tmp_path, monkeypatch):
    elapsed = 2 * 100 + GRACE + 5
    section = _section(elapsed=float(elapsed), progress_at_epoch=NOW - 1,
                       stall_seconds=600.0, max_row_seconds=100)
    assert _reason(tmp_path, monkeypatch, section) == finalize_retry_dispatch.VALIDATION_HUNG_REASON


@pytest.mark.parametrize(("elapsed_over", "expected"), [
    (5, finalize_retry_dispatch.VALIDATION_HUNG_REASON), (-5, ""),
])
def test_no_stamp_uses_the_old_formula_with_the_resolved_backstop(
    tmp_path, monkeypatch, elapsed_over, expected
):
    elapsed = 2 * 100 + GRACE + elapsed_over
    section = _section(elapsed=float(elapsed), stall_seconds=600.0, max_row_seconds=100)
    assert _reason(tmp_path, monkeypatch, section) == expected


@pytest.mark.parametrize(("elapsed_over", "expected"), [
    (5, finalize_retry_dispatch.VALIDATION_HUNG_REASON), (-5, ""),
])
def test_no_stamp_and_no_limits_fall_back_to_the_default_backstop(
    tmp_path, monkeypatch, elapsed_over, expected
):
    elapsed = 2 * MAX_VALIDATION_SECONDS + GRACE + elapsed_over
    assert _reason(tmp_path, monkeypatch, _section(elapsed=float(elapsed))) == expected


@pytest.mark.parametrize("extra", [
    {"progress_at_epoch": "1"},
    {"progress_at_epoch": True},
    {"progress_at_epoch": -1.0},
    {"progress_at_epoch": NOW + 10_000},  # a stamp from the future
    {"progress_at_epoch": NOW - 10_000, "stall_seconds": "600"},
    {"progress_at_epoch": NOW - 10_000, "stall_seconds": 0},
    {"progress_at_epoch": NOW - 10_000, "stall_seconds": True},
    {"progress_at_epoch": NOW - 10_000, "max_row_seconds": 86_401},
    {"progress_at_epoch": NOW - 10_000, "max_row_seconds": None},
])
def test_malformed_liveness_values_answer_nothing(tmp_path, monkeypatch, extra):
    elapsed = 2 * MAX_VALIDATION_SECONDS + GRACE + 5  # hung under every well-formed reading
    assert _reason(tmp_path, monkeypatch, _section(elapsed=float(elapsed), **extra)) == ""
