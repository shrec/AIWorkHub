"""NF-2026-03023: a drift left by a settled retry re-enters finalization once.

``finalize_retry_dispatch.settle_admitted`` calls ``_finalize_isolated_request``
directly, so a ``RECEIPT_DRIFT_CODES`` failure it produced stayed
``finalize_failed`` until a manual ``retry_finalization``. These tests drive the
real dispatch path (``dispatch`` -> ``settle_admitted``) with a scripted manager.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest

from aiworkhub import finalize_retry_dispatch as frd
from aiworkhub import toolchain_authority as ta

REQUEST_ID = "42ab011578b84a48874047280370e28b"
TASK_ID = "needfix-NF-2026-03023"
DRIFT_ERROR = (
    f"{ta.RECEIPT_REFRESH_REQUIRED_PREFIX}:validation_toolchain_authority_receipt_path_mismatch"
)
TAMPER_ERROR = "validation_toolchain_authority_receipt_tampered"
WAIT_SECONDS = 10.0


class _ScriptedManager:
    """Just enough ProcessManager: scripted finalize outcomes, real dispatch."""

    def __init__(self, outcomes: list[str]) -> None:
        self.outcomes = list(outcomes)
        self.finalize_calls = 0
        self.events: list[dict[str, Any]] = [
            {"request_id": REQUEST_ID, "task_id": TASK_ID, "state": "finalize_failed", "error": DRIFT_ERROR}
        ]
        self.lock = threading.Lock()

    def _request_events(self, request_id: str) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.events)

    def _finalize_isolated_request(self, request_id: str, returncode: int, **_: Any) -> dict[str, Any]:
        with self.lock:
            self.finalize_calls += 1
            error = self.outcomes.pop(0)
            event = {
                "request_id": request_id,
                "task_id": TASK_ID,
                "state": "review_ready" if not error else "finalize_failed",
                "error": error,
            }
            self.events.append(event)
        return event

    def retry_finalization(
        self, request_id: str, task_id: str, *, validation_lane: str = "", auto_receipt_refresh: bool = False
    ) -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            events = self._request_events(request_id)
            refusal = auto_receipt_refresh and ta.auto_refresh_refusal(events[-1], events)
            if refusal:
                return {"ok": False, "request_id": request_id, "task_id": task_id, "error": refusal}
            row: dict[str, Any] = {"request_id": request_id, "task_id": task_id, "state": "finalizing"}
            if auto_receipt_refresh:
                row[ta.RECEIPT_REFRESH_EVENT_KEY] = {"drift_code": "x", "automatic": True}
            with self.lock:
                self.events.append(row)
            frd.mark_admitted(request_id, 1)
            return frd.settle_admitted(self, request_id, task_id)

        return frd.dispatch(request_id, task_id, _run)

    def auto_rows(self) -> int:
        return ta.automatic_receipt_refreshes(self._request_events(REQUEST_ID))


def _wait_for(predicate: Any) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting for the retry chain"
        time.sleep(0.01)


def _quiesce() -> None:
    # The chained retry is dispatched just after the first one frees its slot,
    # so settle twice with a short pause between to cover that gap.
    for _ in range(2):
        assert frd.wait_idle(WAIT_SECONDS)
        time.sleep(0.1)
    assert frd.wait_idle(WAIT_SECONDS)


def test_drift_code_is_the_measured_one() -> None:
    assert ta.finalization_receipt_drift_code({"state": "finalize_failed", "error": DRIFT_ERROR})
    assert not ta.finalization_receipt_drift_code({"state": "finalize_failed", "error": TAMPER_ERROR})


def test_settled_retry_drift_reenters_finalization_once() -> None:
    manager = _ScriptedManager([DRIFT_ERROR, ""])
    manager.retry_finalization(REQUEST_ID, TASK_ID)  # a result or a receipt, depending on the grace
    _wait_for(lambda: manager.finalize_calls >= 2)
    _quiesce()
    assert manager.finalize_calls == 2
    assert manager.auto_rows() == 1
    assert manager.events[-1]["state"] == "review_ready"


def test_second_drift_is_left_finalize_failed_at_the_limit() -> None:
    manager = _ScriptedManager([DRIFT_ERROR, DRIFT_ERROR, ""])
    manager.retry_finalization(REQUEST_ID, TASK_ID)
    _wait_for(lambda: manager.finalize_calls >= 2)
    _quiesce()
    assert manager.finalize_calls == 2  # the third scripted outcome is never consumed
    assert manager.auto_rows() == 1
    assert manager.events[-1]["state"] == "finalize_failed"
    assert manager.events[-1]["error"] == DRIFT_ERROR


@pytest.mark.parametrize("error", [TAMPER_ERROR, "validator_exploded"])
def test_non_drift_failure_is_never_refreshed(error: str) -> None:
    manager = _ScriptedManager([error, ""])
    manager.retry_finalization(REQUEST_ID, TASK_ID)
    _quiesce()
    assert manager.finalize_calls == 1
    assert manager.auto_rows() == 0
    assert manager.events[-1]["error"] == error


def test_undispatched_settle_refreshes_without_deadlocking() -> None:
    manager = _ScriptedManager([DRIFT_ERROR, ""])
    manager.events.append({"request_id": REQUEST_ID, "task_id": TASK_ID, "state": "finalizing"})
    result = frd.settle_admitted(manager, REQUEST_ID, TASK_ID)
    assert result["state"] == "finalize_failed"
    _wait_for(lambda: manager.finalize_calls >= 2)
    _quiesce()
    assert manager.finalize_calls == 2
    assert manager.events[-1]["state"] == "review_ready"
