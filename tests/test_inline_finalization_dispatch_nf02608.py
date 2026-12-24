"""NF-2026-02608: finalization never runs inline on the reconciler or status thread.

Measured (py-spy, 2026-12-11): ``_reconcile_persisted_requests`` ran
``_finalize_after_process_exit`` inline for a pending request and for a
PID-identity MISMATCH, and ``status`` did so for a MISMATCH. A finalize waits
for a host heavy slot and then validates, so the scan thread stalled 20+ min
and read-only ``task_status`` threads were pinned for hours.

Here ``_finalize_after_process_exit`` is a stub that blocks on an Event (a slot
wait). Each caller must return within a bound while the stub is still blocked,
a second caller must not start a second finalization, and a stub that settles
at once still hands its terminal event back (the fast path is unchanged).
The bound is the production ``SETTLE_GRACE_SECONDS`` plus slack; nothing here
patches the dispatcher's own waits.
"""

from __future__ import annotations

import sys
import threading
import time
import types
from pathlib import Path
from typing import Any, Callable

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import finalize_retry_dispatch, process_launcher  # noqa: E402

RID, TID, RUNNER = "b7e2c3d4e5f64a7e8c9d0e1f2a3b4c5d", "inline-finalize-card", "codex_a"
# The caller bound the card names (< 5 s); comfortably above SETTLE_GRACE_SECONDS.
CALLER_BOUND_SECONDS = 5.0
# Test-side bound on waits for a detached thread; never a product deadline.
_DRAIN_SECONDS = 30.0
TERMINAL_STATE = "review_ready"


def _manager(tmp_path: Path) -> process_launcher.ProcessManager:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "process_log.jsonl",
        process_dir=tmp_path / "proc",
        isolation_enabled=False,
    )


def _seed(mgr: process_launcher.ProcessManager, tmp_path: Path, state: str) -> None:
    mgr._append_event({
        "request_id": RID, "task_id": TID, "runner": RUNNER, "topic": "finalization",
        "state": "running", "pid": 4101, "pid_start_ticks": 11,
        "metadata_path": str(tmp_path / "metadata.json"),
    })
    if state != "running":
        mgr._append_event({"request_id": RID, "task_id": TID, "runner": RUNNER, "state": state})


class _BlockedFinalize:
    """A finalize stuck in a host-slot wait until ``release`` is set."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.entered = threading.Event()
        self.calls: list[str] = []
        self._calls_lock = threading.Lock()

    def __call__(self, request_id: str, supervisor_returncode: Any = None, *, lock_blocking: bool = True):
        with self._calls_lock:
            self.calls.append(request_id)
        self.entered.set()
        self.release.wait(_DRAIN_SECONDS)
        return {"request_id": request_id, "task_id": TID, "state": TERMINAL_STATE}


def _mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    verdict = types.SimpleNamespace(verdict=process_launcher.PidIdentityVerdict.MISMATCH)
    monkeypatch.setattr(process_launcher, "_pid_identity_evidence", lambda pid, ticks: verdict)


def _bounded(call: Callable[[], Any]) -> tuple[bool, Any, float]:
    """Run ``call`` on a helper thread: ``(returned_in_bound, result, seconds)``.

    The old inline code blocks inside the stub, so the join times out and the
    assertion fails instead of hanging the suite.
    """
    box: dict[str, Any] = {}

    def target() -> None:
        box["result"] = call()

    started = time.monotonic()
    thread = threading.Thread(target=target, name="nf02608-caller", daemon=True)
    thread.start()
    thread.join(CALLER_BOUND_SECONDS)
    return not thread.is_alive(), box.get("result"), time.monotonic() - started


@pytest.fixture()
def blocked(tmp_path, monkeypatch):
    mgr = _manager(tmp_path)
    stub = _BlockedFinalize()
    monkeypatch.setattr(mgr, "_finalize_after_process_exit", stub)
    try:
        yield mgr, stub
    finally:
        stub.release.set()
        deadline = time.monotonic() + _DRAIN_SECONDS
        while finalize_retry_dispatch.in_flight(RID) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not finalize_retry_dispatch.in_flight(RID), "a dispatched finalization outlived its test"


def test_a_test_process_never_watches_the_repository_under_test():
    """The conftest guard: the stand-in lacks every attribute a real scan reads."""
    canonical = types.SimpleNamespace(repo=Path(__file__).resolve().parents[1])
    assert process_launcher.ProcessManager._reconcile_persisted_requests(canonical) == {
        "watched": 0, "finalized": 0,
    }


def test_reconcile_of_a_pending_request_returns_while_the_finalize_is_blocked(blocked, tmp_path):
    mgr, stub = blocked
    _seed(mgr, tmp_path, "reconcile_pending")

    returned, result, _ = _bounded(mgr._reconcile_persisted_requests)

    assert returned, "the reconciler scan thread ran the finalization inline"
    assert stub.entered.is_set() and not stub.release.is_set()
    assert result == {"watched": 0, "finalized": 0}  # dispatched, not yet settled


def test_reconcile_of_a_mismatch_request_returns_while_the_finalize_is_blocked(
    blocked, tmp_path, monkeypatch
):
    mgr, stub = blocked
    _seed(mgr, tmp_path, "running")
    _mismatch(monkeypatch)

    returned, result, _ = _bounded(mgr._reconcile_persisted_requests)

    assert returned, "the reconciler scan thread ran the MISMATCH finalization inline"
    assert stub.entered.is_set() and not stub.release.is_set()
    assert result == {"watched": 0, "finalized": 0}


def test_status_of_a_mismatch_request_defers_instead_of_finalizing_inline(
    blocked, tmp_path, monkeypatch
):
    mgr, stub = blocked
    _seed(mgr, tmp_path, "running")
    _mismatch(monkeypatch)

    returned, status, _ = _bounded(lambda: mgr.status(RID))

    assert returned, "status (a read surface) ran the finalization inline"
    assert stub.entered.is_set() and not stub.release.is_set()
    assert status["state"] == "running"  # the current durable snapshot
    # Carried on the snapshot row, where ``request_lock_busy`` already lives.
    assert (
        status["latest_event"]["reconciliation_deferred"]
        == finalize_retry_dispatch.FINALIZATION_DISPATCHED
    )


def test_concurrent_callers_for_one_request_start_exactly_one_finalization(
    blocked, tmp_path, monkeypatch
):
    mgr, stub = blocked
    _seed(mgr, tmp_path, "running")
    _mismatch(monkeypatch)
    barrier = threading.Barrier(3)
    outcomes: list[Any] = []

    def caller(call: Callable[[], Any]) -> None:
        barrier.wait(CALLER_BOUND_SECONDS)
        outcomes.append(call())

    threads = [
        threading.Thread(target=caller, args=(lambda: mgr.status(RID),), daemon=True),
        threading.Thread(target=caller, args=(mgr._reconcile_persisted_requests,), daemon=True),
        threading.Thread(target=caller, args=(lambda: mgr.status(RID),), daemon=True),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(CALLER_BOUND_SECONDS + 1.0)

    assert not any(thread.is_alive() for thread in threads), "a caller waited on the finalization"
    assert stub.calls == [RID]
    # A repeated scan while the finalization is still blocked joins it too.
    returned, result, _ = _bounded(mgr._reconcile_persisted_requests)
    assert returned and result == {"watched": 0, "finalized": 0}
    assert stub.calls == [RID]
    assert finalize_retry_dispatch.in_flight(RID)

    stub.release.set()
    deadline = time.monotonic() + _DRAIN_SECONDS
    while finalize_retry_dispatch.in_flight(RID) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert stub.calls == [RID]  # the terminal event is produced exactly once


def _fast_finalize(mgr: process_launcher.ProcessManager) -> Callable[..., dict[str, Any]]:
    def finalize(request_id: str, supervisor_returncode: Any = None, *, lock_blocking: bool = True):
        return mgr._append_event({
            "request_id": request_id, "task_id": TID, "runner": RUNNER, "state": TERMINAL_STATE,
        })

    return finalize


def test_a_finalize_that_settles_at_once_still_answers_its_terminal_event(tmp_path, monkeypatch):
    assert TERMINAL_STATE in process_launcher.TERMINAL_PROCESS_STATES
    mgr = _manager(tmp_path)
    _seed(mgr, tmp_path, "reconcile_pending")
    monkeypatch.setattr(mgr, "_finalize_after_process_exit", _fast_finalize(mgr))

    returned, result, _ = _bounded(mgr._reconcile_persisted_requests)

    assert returned and result == {"watched": 0, "finalized": 1}
    assert not finalize_retry_dispatch.in_flight(RID)


def test_status_fast_path_answers_the_terminal_snapshot(tmp_path, monkeypatch):
    mgr = _manager(tmp_path)
    _seed(mgr, tmp_path, "running")
    _mismatch(monkeypatch)
    monkeypatch.setattr(mgr, "_finalize_after_process_exit", _fast_finalize(mgr))

    returned, status, _ = _bounded(lambda: mgr.status(RID))

    assert returned
    assert status["state"] == TERMINAL_STATE
    assert "reconciliation_deferred" not in status["latest_event"]
    assert not finalize_retry_dispatch.in_flight(RID)


def test_dispatch_helper_preserves_the_lock_busy_deferral(tmp_path, monkeypatch):
    mgr = _manager(tmp_path)
    _seed(mgr, tmp_path, "running")

    def busy(request_id: str, supervisor_returncode: Any = None, *, lock_blocking: bool = True):
        raise OSError("request lock held")

    monkeypatch.setattr(mgr, "_finalize_after_process_exit", busy)

    event, deferred = finalize_retry_dispatch.dispatch_after_exit_finalization(
        mgr, RID, TID, lock_blocking=False
    )

    assert event is None and deferred == "request_lock_busy"
    assert not finalize_retry_dispatch.in_flight(RID)


def test_a_dispatch_without_a_task_id_is_joined_by_a_caller_naming_the_task(blocked):
    # An after-exit event with no task_id dispatches under ""; a manager retry
    # naming the real task joins that live finalization instead of a refusal.
    mgr, stub = blocked
    returned, result, _ = _bounded(
        lambda: finalize_retry_dispatch.dispatch_after_exit_finalization(mgr, RID, "")
    )
    assert returned and result == (None, finalize_retry_dispatch.FINALIZATION_DISPATCHED)

    joined = finalize_retry_dispatch.dispatch(RID, TID, lambda: {"ok": True})

    assert joined["ok"] is True and joined["already_in_flight"] is True, joined
    assert stub.calls == [RID]
