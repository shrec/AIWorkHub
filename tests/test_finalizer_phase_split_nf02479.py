"""NF-2026-02479: finalization ``materializing`` is split from ``validating``.

Field case: a declared ``git diff --check`` (~0 s by hand) sat in
``phase=validating`` for 20-56 minutes and tripped ``validation_hung``,
because the heartbeat noted ``validating`` before the combined validation
tree was built, so the per-command deadline paid for the materialization.

Contract under test:

* while the combined tree is built the heartbeat phase is ``materializing``
  and is judged by the materializer's progress stamps, never by the
  per-command wall-clock deadline;
* a materializer whose progress stops past its window is ended with the
  distinct ``finalize_failed:materialization_stalled``;
* ``validating`` starts when the commands start, and a command that outlives
  the (shortened) deadline is still ``validation_failed:validation_hung``;
* the full-snapshot evidence records integer ``materialize_ms`` and
  ``commands_ms``.
"""

from __future__ import annotations

import contextlib
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    accept_neighbour_tests,
    core,
    finalize_retry_dispatch,
    process_launcher,
    validation_stall,
    worker_workspace,
)
from aiworkhub import process_launcher_validation as launcher_validation  # noqa: E402

SUPERVISOR = (5101, 21)
CHILD = (5102, 22)
FINALIZER = (5103, 23)
RID, TID, RUNNER = "3f0c2a9e7b5d4e0f8a1b2c3d4e5f6a7b", "phase-split-card", "claude_a"
# The shortened per-command deadline: every slow phase below outlives it.
# NF-2026-02558: margins sized for a loaded AppContainer neighbour lane, where
# the gap between entering ``validating`` and the first command read exceeded
# a 0.5 s deadline; SLOW stays twice the deadline so every "past it" holds.
SHORT_MAX_SECONDS = 1.5
SLOW_SECONDS = 3.0
STALL_WINDOW_SECONDS = 0.4
BEAT_INTERVAL_SECONDS = 0.05

MATERIALIZING = finalize_retry_dispatch.FINALIZER_MATERIALIZING_PHASE
VALIDATING = process_launcher.FINALIZER_VALIDATING_PHASE


class _StopMaterializing(Exception):
    """Ends a deliberately stuck fake materializer once it was judged."""


# --------------------------------------------------------------------------- #
# Fixtures and helpers.
# --------------------------------------------------------------------------- #

@pytest.fixture(autouse=True)
def _writes_allowed(monkeypatch):
    """NF-2026-02417: a write-gated process never decides a dead finalizer."""
    monkeypatch.setattr(core, "writes_allowed", lambda: True)


@pytest.fixture()
def short_limits(monkeypatch):
    """Shorten the per-command deadline so a ~1 s phase is past it.

    No stall watchdog runs in these tests, so a progress stamp left behind by
    another test in the same process must not leak into the verdict.
    """
    monkeypatch.setattr(worker_workspace, "MAX_VALIDATION_SECONDS", SHORT_MAX_SECONDS)
    monkeypatch.setattr(finalize_retry_dispatch, "VALIDATION_DEADLINE_GRACE_SECONDS", 0.0)
    monkeypatch.setattr(validation_stall, "last_progress_epoch", lambda: None)


@pytest.fixture()
def terminal_calls(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake(repo, task_id, runner, substatus, *, evidence=None, request_id=""):
        calls.append((substatus, dict(evidence or {})))
        return {"ok": True, "callback_enqueued": True}

    monkeypatch.setattr(process_launcher.task_engine, "mark_terminal_failure", fake)
    return calls


def _manager(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "process_log.jsonl",
        process_dir=tmp_path / "proc",
        isolation_enabled=False,
    )


def _alive(monkeypatch, *identities):
    live = set(identities)
    monkeypatch.setattr(
        process_launcher, "_pid_matches", lambda pid, ticks: (pid, ticks) in live
    )


def _seed(mgr, tmp_path: Path, *, finalizer=None) -> Path:
    """A ``finalizing`` row whose worker supervisor and child exited normally."""
    status_path = tmp_path / "supervisor_status.json"
    record = {
        "state": "exited",
        "exit_code": 0,
        "child_pid": CHILD[0],
        "child_pid_start_ticks": CHILD[1],
        "heartbeat_at_epoch": time.time() - 2000,
    }
    if finalizer is not None:
        record[process_launcher.FINALIZER_STATUS_SECTION] = finalizer
    process_launcher.write_json_0600(status_path, record)
    mgr._append_event({
        "request_id": RID,
        "task_id": TID,
        "runner": RUNNER,
        "topic": "finalization",
        "state": "running",
        "pid": SUPERVISOR[0],
        "pid_start_ticks": SUPERVISOR[1],
        "supervisor_status_path": str(status_path),
    })
    mgr._append_event({"request_id": RID, "task_id": TID, "runner": RUNNER, "state": "finalizing"})
    return status_path


@contextlib.contextmanager
def _wired_heartbeat(status_path: Path):
    """The real finalizer heartbeat, publishing into ``status_path`` as FINALIZER.

    Its background thread is not started: the fakes below beat explicitly, so
    every verdict reads exactly the section the heartbeat last published.
    """
    with process_launcher._FinalizerHeartbeat(RID) as heartbeat:
        heartbeat._path = status_path
        heartbeat._identity = {"pid": FINALIZER[0], "pid_start_ticks": FINALIZER[1]}
        yield heartbeat


def _section(status_path: Path) -> dict:
    record = process_launcher.read_supervisor_status(status_path)
    return dict(record[process_launcher.FINALIZER_STATUS_SECTION])


def _verdict(mgr) -> str:
    return finalize_retry_dispatch.dead_finalizer_reason(
        finalize_retry_dispatch._pending_latest(mgr, RID)
    )


def _snapshot(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        base_oid="snapshot-base-oid",
        repo=tmp_path / "repo",
        path=tmp_path / "snapshot",
        home=tmp_path / "snapshot-home",
    )


def _ok_rows(commands) -> list[dict]:
    return [
        {"command": command, "returncode": 0, "stdout": "", "stderr": "", "duration_seconds": 0.0}
        for command in commands
    ]


def _run_full_snapshot(tmp_path: Path, monkeypatch, *, create_snapshot, run_validations):
    # No Git here: the reuse identity is absent (always run) and no neighbour
    # tests are selected, so the only work is the fake materializer + commands.
    monkeypatch.setattr(launcher_validation, "combined_tree_identity", lambda *_a, **_k: None)
    monkeypatch.setattr(
        accept_neighbour_tests, "run_finalization_neighbours", lambda *_a, **_k: None
    )
    workspace = SimpleNamespace(
        request_id=RID,
        repo=tmp_path / "repo",
        base_oid="worker-base-oid",
        path=tmp_path / "worktree",
        home=tmp_path / "home",
    )
    return launcher_validation.run_full_snapshot_validations(
        workspace,
        {"validation": ["git diff --check"]},
        {},
        ["src/changed.py"],
        create_snapshot=create_snapshot,
        cleanup_workspace=lambda *_a, **_k: None,
        run_validations=run_validations,
        route_resolver=lambda _meta: {},
        baseline_comparer=lambda *_a, **_k: pytest.fail("no failing row to compare"),
    )


def _spin(seconds: float, heartbeat, *, progress: bool) -> None:
    """Keep the heartbeat beating for ``seconds``; stamp progress when asked."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        time.sleep(BEAT_INTERVAL_SECONDS)
        if progress:
            finalize_retry_dispatch.note_materialization_progress()
        heartbeat.beat()


# --------------------------------------------------------------------------- #
# (1) A slow but progressing materializer is never validation_hung.
# --------------------------------------------------------------------------- #

def test_slow_materialization_is_materializing_and_never_validation_hung(
    tmp_path, monkeypatch, short_limits
):
    mgr = _manager(tmp_path)
    status_path = _seed(mgr, tmp_path)
    _alive(monkeypatch, FINALIZER)
    seen: dict = {}

    def slow_snapshot(workspace, authority, candidate):
        seen["phase_at_start"] = heartbeat._phase
        _spin(SLOW_SECONDS, heartbeat, progress=True)
        seen["materializing_section"] = _section(status_path)
        seen["materializing_verdict"] = _verdict(mgr)
        return _snapshot(tmp_path), "combined-tree-oid"

    def commands(workspace, declared, **route):
        seen["runner_phase"] = heartbeat._phase
        seen["validating_section"] = _section(status_path)
        return _ok_rows(declared)

    with _wired_heartbeat(status_path) as heartbeat:
        validations, record = _run_full_snapshot(
            tmp_path, monkeypatch, create_snapshot=slow_snapshot, run_validations=commands
        )

    # The combined-tree build is billed to ``materializing``...
    assert seen["phase_at_start"] == MATERIALIZING
    section = seen["materializing_section"]
    assert section["phase"] == MATERIALIZING
    assert section["elapsed_seconds"] > SHORT_MAX_SECONDS  # past the command deadline
    assert type(section["materialize_progress_at_epoch"]) is float
    assert section["materialize_stall_seconds"] == finalize_retry_dispatch.materialization_stall_seconds()
    # ...so the per-command deadline never fences it.
    assert seen["materializing_verdict"] == ""

    # ``validating`` starts only when the commands start, with a fresh clock.
    assert seen["runner_phase"] == VALIDATING
    assert seen["validating_section"]["phase"] == VALIDATING
    assert seen["validating_section"]["total"] == 1
    assert seen["validating_section"]["elapsed_seconds"] < SHORT_MAX_SECONDS
    assert "materialize_progress_at_epoch" not in seen["validating_section"]

    # The same section mislabelled ``validating`` would have been fenced: the
    # timing above is genuinely past the shortened deadline.
    forged = {
        key: value for key, value in section.items()
        if not key.startswith("materialize_")
    }
    forged["phase"] = VALIDATING
    assert process_launcher.write_finalizer_heartbeat(status_path, forged)
    assert _verdict(mgr) == finalize_retry_dispatch.VALIDATION_HUNG_REASON

    assert [row["command"] for row in validations] == ["git diff --check"]
    assert record["validations_all_passed"] is True


def test_full_snapshot_evidence_records_integer_materialize_and_commands_ms(
    tmp_path, monkeypatch
):
    def slow_snapshot(workspace, authority, candidate):
        time.sleep(0.2)
        return _snapshot(tmp_path), "combined-tree-oid"

    def commands(workspace, declared, **route):
        time.sleep(0.1)
        return _ok_rows(declared)

    _validations, record = _run_full_snapshot(
        tmp_path, monkeypatch, create_snapshot=slow_snapshot, run_validations=commands
    )

    assert type(record["materialize_ms"]) is int
    assert type(record["commands_ms"]) is int
    assert record["materialize_ms"] >= 150
    assert record["commands_ms"] >= 50
    assert record["schema_id"] == "aiworkhub.full_validation_snapshot.v1"


# --------------------------------------------------------------------------- #
# (2) A materializer that stops progressing is stalled, not validation_hung.
# --------------------------------------------------------------------------- #

def test_materializer_without_progress_is_materialization_stalled(
    tmp_path, monkeypatch, short_limits
):
    monkeypatch.setattr(
        finalize_retry_dispatch, "materialization_stall_seconds", lambda: STALL_WINDOW_SECONDS
    )
    monkeypatch.setattr(finalize_retry_dispatch, "MATERIALIZATION_STALL_GRACE_SECONDS", 0.0)
    mgr = _manager(tmp_path)
    status_path = _seed(mgr, tmp_path)
    _alive(monkeypatch, FINALIZER)
    seen: dict = {}

    def stuck_snapshot(workspace, authority, candidate):
        finalize_retry_dispatch.note_materialization_progress()
        heartbeat.beat()
        seen["progressing_verdict"] = _verdict(mgr)
        # The heartbeat keeps beating (the process is alive) but no file or
        # Git step completes: progress stops.
        _spin(STALL_WINDOW_SECONDS + 0.6, heartbeat, progress=False)
        seen["section"] = _section(status_path)
        seen["stalled_verdict"] = _verdict(mgr)
        raise _StopMaterializing()

    def commands(*_a, **_k):
        pytest.fail("a stuck materializer never reaches its commands")

    with _wired_heartbeat(status_path) as heartbeat:
        with pytest.raises(_StopMaterializing):
            _run_full_snapshot(
                tmp_path, monkeypatch, create_snapshot=stuck_snapshot, run_validations=commands
            )

    assert seen["progressing_verdict"] == ""
    section = seen["section"]
    assert section["phase"] == MATERIALIZING
    # A fresh heartbeat does not rescue a materializer whose progress stopped.
    assert time.time() - section["heartbeat_at_epoch"] < 5.0
    assert seen["stalled_verdict"] == finalize_retry_dispatch.MATERIALIZATION_STALLED_REASON
    assert seen["stalled_verdict"] == "finalize_failed:materialization_stalled"
    assert seen["stalled_verdict"] != finalize_retry_dispatch.VALIDATION_HUNG_REASON


def _materializing_section(*, progress_age: float | None, elapsed: float) -> dict:
    now = time.time()
    section = {
        "pid": FINALIZER[0],
        "pid_start_ticks": FINALIZER[1],
        "heartbeat_at_epoch": now,
        "phase": MATERIALIZING,
        "total": 1,
        "elapsed_seconds": elapsed,
        "materialize_stall_seconds": 60.0,
    }
    if progress_age is not None:
        section["materialize_progress_at_epoch"] = now - progress_age
    return section


def test_reconcile_ends_a_stalled_materializer_with_its_distinct_reason(
    tmp_path, monkeypatch, terminal_calls
):
    mgr = _manager(tmp_path)
    stale = 60.0 + finalize_retry_dispatch.MATERIALIZATION_STALL_GRACE_SECONDS + 5
    _seed(mgr, tmp_path, finalizer=_materializing_section(progress_age=stale, elapsed=stale))
    _alive(monkeypatch, FINALIZER)
    monkeypatch.setattr(mgr, "_finalize_after_process_exit", lambda *_a, **_k: None)

    with mgr._request_lock(RID):  # the stalled finalizer still owns the lock
        mgr._reconcile_persisted_requests()

    latest = mgr._latest_by_request()[RID]
    assert latest["state"] == "finalize_failed"
    assert latest["finalization_end_reason"] == "finalize_failed:materialization_stalled"
    assert terminal_calls[0][1]["error"] == "finalize_failed:materialization_stalled"


def test_reconcile_leaves_a_long_but_progressing_materializer_alone(
    tmp_path, monkeypatch, terminal_calls
):
    mgr = _manager(tmp_path)
    # Hours of materialization, far past any per-command deadline, but the
    # last progress stamp is fresh: no wall clock ends it.
    elapsed = 10 * worker_workspace.MAX_VALIDATION_SECONDS
    _seed(mgr, tmp_path, finalizer=_materializing_section(progress_age=1.0, elapsed=float(elapsed)))
    _alive(monkeypatch, FINALIZER)
    seen: list[str] = []
    monkeypatch.setattr(
        mgr, "_finalize_after_process_exit", lambda request_id, *a, **k: seen.append(request_id)
    )

    assert _verdict(mgr) == ""
    mgr._reconcile_persisted_requests()

    assert seen == [RID]
    assert mgr._latest_by_request()[RID]["state"] == "finalizing"
    assert terminal_calls == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.pop("materialize_progress_at_epoch"),
        lambda s: s.pop("materialize_stall_seconds"),
        lambda s: s.__setitem__("materialize_progress_at_epoch", "stale"),
        lambda s: s.__setitem__("materialize_stall_seconds", 0),
        lambda s: s.__setitem__("materialize_progress_at_epoch", time.time() + 10_000),
    ],
    ids=["no-stamp", "no-window", "non-numeric-stamp", "zero-window", "future-stamp"],
)
def test_materializing_without_positive_stall_evidence_is_never_ended(
    tmp_path, monkeypatch, mutate
):
    mgr = _manager(tmp_path)
    section = _materializing_section(progress_age=10_000.0, elapsed=10_000.0)
    mutate(section)
    _seed(mgr, tmp_path, finalizer=section)
    _alive(monkeypatch, FINALIZER)

    assert _verdict(mgr) == ""


# --------------------------------------------------------------------------- #
# (3) A command past the shortened deadline is still validation_hung.
# --------------------------------------------------------------------------- #

def test_command_past_the_shortened_deadline_is_still_validation_hung(
    tmp_path, monkeypatch, short_limits
):
    mgr = _manager(tmp_path)
    status_path = _seed(mgr, tmp_path)
    _alive(monkeypatch, FINALIZER)
    seen: dict = {}

    def slow_snapshot(workspace, authority, candidate):
        _spin(SLOW_SECONDS, heartbeat, progress=True)
        return _snapshot(tmp_path), "combined-tree-oid"

    def hung_command(workspace, declared, **route):
        heartbeat.beat()
        # The materialization above already outlived the deadline; it is not
        # billed to the command, whose clock starts now.
        seen["at_command_start"] = _verdict(mgr)
        _spin(SLOW_SECONDS, heartbeat, progress=False)
        seen["section"] = _section(status_path)
        seen["past_deadline"] = _verdict(mgr)
        return _ok_rows(declared)

    with _wired_heartbeat(status_path) as heartbeat:
        _run_full_snapshot(
            tmp_path, monkeypatch, create_snapshot=slow_snapshot, run_validations=hung_command
        )

    assert seen["at_command_start"] == ""
    assert seen["section"]["phase"] == VALIDATING
    assert seen["section"]["elapsed_seconds"] > SHORT_MAX_SECONDS
    assert seen["past_deadline"] == finalize_retry_dispatch.VALIDATION_HUNG_REASON
