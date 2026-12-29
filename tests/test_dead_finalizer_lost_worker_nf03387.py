"""NF-2026-03387: a dead finalizer on a lost worker settles as a lost worker.

A machine restart killed the worker mid-run and the finalizer that started on
it. ``retry_finalization`` refuses such a request with
``finalization_retry_worker_not_successful`` (no successful exit was ever
recorded) and ``finalize_failed:finalizer_dead`` was written without the
attempt's edits, so the next attempt started from nothing. The request is now
settled by ``restart_recovery.mark_lost``: ``process_lost``, the measured
delta, one manager callback. ``restart_recovery._recover_worker`` also asks the
manager to re-finalize a marked worker before it pays for a relaunch.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_retry_carries_attempt_delta import (  # noqa: E402
    IN_SCOPE,
    REQUEST_ID,
    RUNNER,
    TASK_ID,
    TOPIC,
    _card,
    _cleanup,
    _insert_processing,
    _process_dir,
    _record_launch,
    _requires_anchored_reads,
    _write_card,
    repo,  # noqa: F401 -- the fixture the tests below build on
)
from test_terminal_retry_reconciliation import (  # noqa: E402
    coordinator_repo,  # noqa: F401 -- the fixture ``repo`` builds on
)

from aiworkhub import (  # noqa: E402
    core,
    finalize_retry_dispatch,
    process_launcher,
    restart_recovery,
    task_reconciler,
    worker_workspace,
)

ALLOWED = ["out/**"]
EXTRA = "out/extra.txt"
LIVE_PID = os.getpid()
REFUSAL = finalize_retry_dispatch.RETRY_WORKER_NOT_SUCCESSFUL


def _finalizer_section() -> dict[str, Any]:
    return {
        "pid": LIVE_PID,
        "pid_start_ticks": 3,
        "heartbeat_at_epoch": time.time(),
        "phase": process_launcher.FINALIZER_VALIDATING_PHASE,
        "total": 2,
        "elapsed_seconds": 2007.0,
    }


def _launcher_stamped() -> dict[str, Any]:
    """What the launcher writes over a supervisor record that still claimed running."""
    return {
        "state": "worker_failed",
        "finalized_by": "launcher",
        "error": "supervisor_incomplete:state=running",
        "child_pid": LIVE_PID,
        "child_pid_start_ticks": 2,
        "heartbeat_at_epoch": time.time() - 2000,
        process_launcher.FINALIZER_STATUS_SECTION: _finalizer_section(),
    }


def _exited(code: int) -> dict[str, Any]:
    return {**_launcher_stamped(), "state": "exited", "exit_code": code, "finalized_by": None}


def _seed(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    supervisor: dict[str, Any] | None = None,
    topic: str = TOPIC,
) -> tuple[Any, Any]:
    """A processing card with two edited files whose supervisor, child and finalizer are gone."""
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    monkeypatch.setattr(process_launcher, "_pid_matches", lambda _pid, _ticks: False)
    _insert_processing(repo)
    _write_card(repo, {**_card(repo), "allowed_writes": ALLOWED})
    workspace = worker_workspace.create_workspace(
        repo, REQUEST_ID, {"allowed_writes": ALLOWED}, "validation"
    )
    (workspace.path / IN_SCOPE).write_bytes(b"attempt line\n")
    (workspace.path / EXTRA).write_bytes(b"second file\n")
    mgr = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=repo.parent / "process-events.jsonl",
        process_dir=_process_dir(repo),
        isolation_enabled=False,
    )
    _record_launch(repo, workspace)
    status_path = repo.parent / "supervisor_status.json"
    process_launcher.write_json_0600(status_path, supervisor or _launcher_stamped())
    mgr._append_event({
        "request_id": REQUEST_ID, "task_id": TASK_ID, "runner": RUNNER, "topic": topic,
        "state": "running", "pid": LIVE_PID, "pid_start_ticks": 1,
        "supervisor_status_path": str(status_path),
    })
    mgr._append_event({
        "request_id": REQUEST_ID, "task_id": TASK_ID, "runner": RUNNER, "state": "finalizing",
    })
    return mgr, workspace


def _states(mgr: Any) -> list[str]:
    return [str(event.get("state")) for event in mgr._request_events(REQUEST_ID)]


def _refuse_retry(monkeypatch: pytest.MonkeyPatch, mgr: Any, error: str) -> list[tuple]:
    calls: list[tuple] = []
    monkeypatch.setattr(
        mgr, "retry_finalization",
        lambda *args: calls.append(args) or {"ok": False, "error": error},
    )
    return calls


def _spy_mark_lost(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    real = restart_recovery.mark_lost

    def spy(*args: Any, **kwargs: Any) -> str:
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(restart_recovery, "mark_lost", spy)
    return calls


def _spy_callbacks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    real = restart_recovery._enqueue_lost_callback

    def spy(root: Path, task_id: str, request_id: str) -> None:
        calls.append((task_id, request_id))
        real(root, task_id, request_id)

    monkeypatch.setattr(restart_recovery, "_enqueue_lost_callback", spy)
    return calls


def _fake_terminal(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    terminal: list[str] = []

    def fake(repo, task_id, runner, substatus, *, evidence=None, request_id=""):
        terminal.append(substatus)
        return {"ok": True, "callback_enqueued": True}

    monkeypatch.setattr(process_launcher.task_engine, "mark_terminal_failure", fake)
    return terminal


def _release(repo: Path, workspace: Any) -> None:
    """Archive the card, then drop its worktree.

    ``cleanup_workspace`` keeps the tree of any card that is not terminal; most of
    these cases leave the card ``processing`` or requeued by design, so the card
    is archived first (an archived row is terminal to the hold check).
    """
    from aiworkhub import task_store  # local import: only the teardown needs it

    conn = sqlite3.connect(task_store.storage_readiness(repo).canonical_db)
    try:
        conn.execute(
            "UPDATE tasks SET archived_at = ? WHERE task_id = ?",
            ("2026-10-26T00:00:00+00:00", TASK_ID),
        )
        conn.commit()
    finally:
        conn.close()
    _cleanup(repo, workspace)


@_requires_anchored_reads
def test_dead_finalizer_on_a_lost_worker_ends_as_process_lost_and_keeps_the_edits(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, workspace = _seed(repo, monkeypatch)
    try:
        _refuse_retry(monkeypatch, mgr, REFUSAL)
        callbacks = _spy_callbacks(monkeypatch)

        result = finalize_retry_dispatch.end_if_finalizer_dead(mgr, REQUEST_ID)

        assert result is not None
        assert result["state"] == "worker_failed"
        assert "finalize_failed" not in _states(mgr)
        card = _card(repo)
        assert (card["status"], card["worker_status"]) == ("blocked", "process_lost")
        evidence = card["terminal_failure"]["evidence"]
        assert evidence["attempt_delta"] == "measured"
        assert set(evidence["changed_paths"]) == {IN_SCOPE, EXTRA}
        assert callbacks == [(TASK_ID, REQUEST_ID)]

        # The recorded pids are this test process's own (alive); a real restart
        # leaves them dead, which is what the retained-candidate carry checks.
        from aiworkhub import task_store  # local import: only this check needs it

        monkeypatch.setattr(task_store, "process_is_alive", lambda _pid: False)
        assert core.retry_terminal_task(TASK_ID, REQUEST_ID, "process_lost", "restart")["ok"]
        retried = _card(repo)
        assert retried["terminal_retry"]["predecessor_carry"] == "carried"
        assert set(retried["rework_predecessor"]["changed_paths"]) == {IN_SCOPE, EXTRA}
    finally:
        _release(repo, workspace)


def test_a_finalizer_dead_worker_that_exited_zero_is_still_re_finalized(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, workspace = _seed(repo, monkeypatch, supervisor=_exited(0))
    try:
        retries: list[tuple] = []
        monkeypatch.setattr(mgr, "retry_finalization", lambda *a: retries.append(a) or {"ok": True})
        settles = _spy_mark_lost(monkeypatch)

        result = finalize_retry_dispatch.end_if_finalizer_dead(mgr, REQUEST_ID)

        assert retries == [(REQUEST_ID, TASK_ID)]
        assert result["finalization_end_reason"] == finalize_retry_dispatch.FINALIZER_DEAD_REASON
        assert settles == []
        assert _card(repo)["status"] == "processing"
    finally:
        _release(repo, workspace)


@pytest.mark.parametrize(
    ("error", "supervisor"),
    [
        ("finalization_retry_workspace_missing", None),
        ("write_gate_closed", None),
        # The worker exited: it is not lost, whatever the retry said.
        (REFUSAL, _exited(1)),
        (REFUSAL, _exited(0)),
    ],
    ids=["other_refusal", "gate_refusal", "exited_nonzero", "exited_zero"],
)
def test_every_other_refusal_still_ends_as_finalizer_dead(
    repo: Path, monkeypatch: pytest.MonkeyPatch, error: str, supervisor: dict[str, Any] | None
) -> None:
    mgr, workspace = _seed(repo, monkeypatch, supervisor=supervisor)
    try:
        _fake_terminal(monkeypatch)
        _refuse_retry(monkeypatch, mgr, error)

        result = finalize_retry_dispatch.end_if_finalizer_dead(mgr, REQUEST_ID)

        assert result["state"] == "finalize_failed"
        assert result["finalization_end_reason"] == finalize_retry_dispatch.FINALIZER_DEAD_REASON
        assert _states(mgr)[-1] == "finalize_failed"
        assert result["finalization_retry_refused"] == error
        assert _card(repo)["worker_status"] != "process_lost"
    finally:
        _release(repo, workspace)


@pytest.mark.parametrize("failure", ["refused", "raises"])
def test_a_refused_settle_falls_back_to_the_finalizer_dead_end(
    repo: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    mgr, workspace = _seed(repo, monkeypatch)
    try:
        _fake_terminal(monkeypatch)
        _refuse_retry(monkeypatch, mgr, REFUSAL)

        def settle(*_args: Any, **_kwargs: Any) -> str:
            if failure == "raises":
                raise RuntimeError("store unavailable")
            return "request_lock_busy:BlockingIOError"

        monkeypatch.setattr(restart_recovery, "mark_lost", settle)

        result = finalize_retry_dispatch.end_if_finalizer_dead(mgr, REQUEST_ID)

        assert result["state"] == "finalize_failed"
        assert result["finalization_end_reason"] == finalize_retry_dispatch.FINALIZER_DEAD_REASON
        assert result["finalization_retry_refused"] == REFUSAL
        assert result["lost_worker_settle_refused"]
        assert _states(mgr)[-1] == "finalize_failed"
    finally:
        _release(repo, workspace)


def test_a_quality_reviewer_request_keeps_the_finalizer_dead_end(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, workspace = _seed(repo, monkeypatch, topic=restart_recovery._REVIEWER_TOPIC)
    try:
        _fake_terminal(monkeypatch)
        _refuse_retry(monkeypatch, mgr, REFUSAL)
        settles = _spy_mark_lost(monkeypatch)

        result = finalize_retry_dispatch.end_if_finalizer_dead(mgr, REQUEST_ID)

        assert result["state"] == "finalize_failed"
        assert settles == []
    finally:
        _release(repo, workspace)


def test_only_a_launcher_stamped_incomplete_record_counts_as_lost() -> None:
    stamped = _launcher_stamped()
    stamped.pop(process_launcher.FINALIZER_STATUS_SECTION)
    assert restart_recovery._launcher_stamped_incomplete(stamped) is True
    assert not restart_recovery._launcher_stamped_incomplete(_exited(0))
    assert not restart_recovery._launcher_stamped_incomplete({**stamped, "exit_code": 1})
    assert not restart_recovery._launcher_stamped_incomplete({**stamped, "finalized_by": "supervisor"})
    assert not restart_recovery._launcher_stamped_incomplete({**stamped, "error": "timed_out"})
    assert not restart_recovery._launcher_stamped_incomplete({**stamped, "state": "exited"})


# --- restart_recovery._recover_worker -----------------------------------------


class _Manager:
    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.finalizations: list[tuple[str, str]] = []

    def retry_finalization(self, request_id: str, task_id: str) -> Any:
        self.finalizations.append((request_id, task_id))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def _recover(monkeypatch: pytest.MonkeyPatch, manager: Any) -> tuple[dict[str, Any], list[tuple]]:
    retried: list[tuple] = []
    builds: list[int] = []
    monkeypatch.setattr(restart_recovery, "_retry_refusal", lambda *_a: "")
    monkeypatch.setattr(
        core, "retry_terminal_task",
        lambda *args, **_kwargs: retried.append(args) or {"ok": True},
    )
    monkeypatch.setattr(
        task_reconciler, "_operational_launch",
        lambda _launcher, task_id, *_a: {"ok": True, "request_id": task_id + "-relaunch"},
    )

    def build() -> Any:
        builds.append(1)
        return manager

    row = {
        "request_id": "1" * 32, "task_id": "LOST", "runner": "r", "topic": "t",
        "already_marked": True,
    }
    outcome = restart_recovery._recover_worker(SimpleNamespace(repo=Path(".")), build, row)
    assert len(builds) == 1  # one manager, used for the re-finalization and the launch
    return outcome, retried


@pytest.mark.parametrize("answer", [{"ok": True}, {"ok": False, "already_in_flight": True}])
def test_a_manager_that_admits_the_re_finalization_spares_the_relaunch(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]
) -> None:
    manager = _Manager(answer)

    outcome, retried = _recover(monkeypatch, manager)

    assert outcome["state"] == "refinalized"
    assert manager.finalizations == [("1" * 32, "LOST")]
    assert retried == []


@pytest.mark.parametrize(
    "answer",
    [{"ok": False, "error": REFUSAL}, RuntimeError("manager broke"), None],
    ids=["refused", "raises", "no_answer"],
)
def test_a_manager_that_refuses_the_re_finalization_gets_todays_relaunch(
    monkeypatch: pytest.MonkeyPatch, answer: Any
) -> None:
    manager = _Manager(answer)

    outcome, retried = _recover(monkeypatch, manager)

    assert outcome["state"] == "relaunched"
    assert manager.finalizations == [("1" * 32, "LOST")]
    assert len(retried) == 1


def test_a_manager_without_retry_finalization_gets_todays_relaunch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outcome, retried = _recover(monkeypatch, object())

    assert outcome["state"] == "relaunched"
    assert len(retried) == 1
