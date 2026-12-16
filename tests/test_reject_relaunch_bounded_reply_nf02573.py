"""NF-2026-02573: ``reject_review(relaunch=true)`` replies within a bound.

A hosted manager measured the one-call relaunch blocking ~30 minutes to an MCP
timeout: the relaunch ran on the request thread inside the lifecycle lock the
reject's decorator holds.  The reject now commits under that lock, the lock is
released, and the relaunch runs in a daemon thread whose reply is bounded; a
launch still running past the bound is reported as ``dispatching`` and finishes
in the background.  These tests run the real ``server.aiworkhub_task_reject_review``
and ``core.reject_review`` over the NF-2026-02167 tmp repo fixture and replace
only ``server._launch_task_internal``.
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

import test_reject_review_relaunch_nf02167 as nf02167  # noqa: E402

from aiworkhub import server, task_store  # noqa: E402

# The one tmp repo fixture NF-2026-02167 owns (single definition, not a copy).
repo = nf02167.repo

TASK_ID = nf02167.TASK_ID
REASON = nf02167.REASON
SMALL_BOUND_SECONDS = 0.2
# Only a safety net so a broken test cannot hang the run; never the expectation.
SAFETY_SECONDS = 30.0
# How long the blocking launcher holds out unless released; far past any bound.
LAUNCH_BLOCK_SECONDS = 600.0
def _dispatching(request_id: str | None) -> dict[str, Any]:
    """NF-2026-02711: the dispatching reply carries the reserved request id."""

    return {
        "ok": None,
        "state": "dispatching",
        "request_id": request_id,
        "task_id": TASK_ID,
        "next_action": f"aiworkhub_agent_task_status(request_id={request_id})",
    }


def _lifecycle_lock_free_from_another_thread() -> bool:
    """Whether a thread that is neither the request nor the launcher can take the lock.

    The lock is re-entrant, so probing from a thread that may own it proves
    nothing; a fresh helper thread sees it exactly as a concurrent MCP call would.
    """

    seen: list[bool] = []

    def probe() -> None:
        acquired = server._TASK_LIFECYCLE_WRITE_LOCK.acquire(blocking=False)
        if acquired:
            server._TASK_LIFECYCLE_WRITE_LOCK.release()
        seen.append(acquired)

    helper = threading.Thread(target=probe, name="nf02573-lock-probe", daemon=True)
    helper.start()
    helper.join(SAFETY_SECONDS)
    return seen == [True]


class _Launcher:
    """Records each launch, probes the lifecycle lock, and blocks until released."""

    def __init__(self, *, block: bool) -> None:
        self.calls: list[dict[str, Any]] = []
        # NF-2026-02711: the reserved request id each call carried, kept apart.
        self.request_ids: list[str | None] = []
        self.release = threading.Event()
        self.finished = threading.Event()
        self.lifecycle_lock_free: bool | None = None
        self.started_at: float | None = None
        if not block:
            self.release.set()

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.started_at = time.monotonic()
        self.request_ids.append(kwargs.pop("request_id", None))
        self.calls.append(kwargs)
        try:
            self.lifecycle_lock_free = _lifecycle_lock_free_from_another_thread()
            self.release.wait(LAUNCH_BLOCK_SECONDS)
            return {"ok": True, "request_id": "REQ_LAUNCHED"}
        finally:
            self.finished.set()


def test_a_launch_outliving_the_bound_replies_dispatching_and_launches_once(
    repo, monkeypatch
):
    launcher = _Launcher(block=True)
    monkeypatch.setattr(server, "_launch_task_internal", launcher)
    monkeypatch.setattr(server, "_RELAUNCH_REPLY_BOUND_SECONDS", SMALL_BOUND_SECONDS)

    try:
        reply = server.aiworkhub_task_reject_review(
            task_id=TASK_ID, reason=REASON, relaunch=True,
            no_new_lesson_reason=nf02167.NO_LESSON,
        )
        replied_at = time.monotonic()

        # The reply came back while the launch was still running, within the
        # bound of the launch starting (the reject itself is not what is bounded).
        assert not launcher.finished.is_set()
        assert launcher.started_at is not None
        assert replied_at - launcher.started_at < SMALL_BOUND_SECONDS + SAFETY_SECONDS
        assert reply["ok"] is True, reply
        # NF-2026-02711: the dispatching reply names the retry's reserved id.
        assert len(launcher.request_ids) == 1
        assert reply["relaunch"] == _dispatching(launcher.request_ids[0])
        assert server.aiworkhub_agent_task_status(
            request_id=launcher.request_ids[0]
        )["state"] == "dispatching"
        assert server._PENDING_RELAUNCH_KEY not in reply
        # The reject is committed before the launch has finished.
        assert task_store.get_task(repo, TASK_ID)["status"] == "pending"
        assert len(nf02167._reject_events(repo)) == 1
        assert launcher.calls == [{"task_id": TASK_ID, "adapter_id": None}]
    finally:
        launcher.release.set()
        assert launcher.finished.wait(SAFETY_SECONDS)

    # The background launch finished on its own and was never repeated.
    assert launcher.calls == [{"task_id": TASK_ID, "adapter_id": None}]
    assert launcher.lifecycle_lock_free is True
    assert len(nf02167._reject_events(repo)) == 1


def test_a_launch_within_the_bound_is_reported_as_before_without_the_lifecycle_lock(
    repo, monkeypatch
):
    launcher = _Launcher(block=False)
    monkeypatch.setattr(server, "_launch_task_internal", launcher)

    reply = server.aiworkhub_task_reject_review(
        task_id=TASK_ID, reason=REASON, relaunch=True,
    )

    assert reply["ok"] is True, reply
    assert reply["relaunch"] == {"ok": True, "request_id": "REQ_LAUNCHED"}
    assert server._PENDING_RELAUNCH_KEY not in reply
    assert launcher.calls == [{"task_id": TASK_ID, "adapter_id": None}]
    # Root cause: the launch no longer runs inside the reject's lifecycle lock.
    assert launcher.lifecycle_lock_free is True


def test_without_relaunch_nothing_is_dispatched(repo, monkeypatch):
    launcher = _Launcher(block=False)
    monkeypatch.setattr(server, "_launch_task_internal", launcher)

    reply = server.aiworkhub_task_reject_review(task_id=TASK_ID, reason=REASON)

    assert reply["ok"] is True, reply
    assert "relaunch" not in reply
    assert server._PENDING_RELAUNCH_KEY not in reply
    assert launcher.calls == []


@pytest.mark.parametrize("bound", [SMALL_BOUND_SECONDS])
def test_the_bound_is_a_module_constant(bound):
    assert isinstance(server._RELAUNCH_REPLY_BOUND_SECONDS, float)
    assert server._RELAUNCH_REPLY_BOUND_SECONDS > bound
