"""NF-2026-02711: a launch reserves its request id durably and returns it in time.

``aiworkhub_agent_launch_task`` replied only after ``ProcessManager.launch`` had
preflighted, collected project context, minted the request id and provisioned
the worktree; a slow launch outlived the client's call and the only copy of the
id was lost.  The server now reserves the id (a ``dispatching`` launch-log row)
before any slow work and, past ``_RELAUNCH_REPLY_BOUND_SECONDS``, replies
``dispatching`` WITH that id.  These tests run a real ``ProcessManager`` over a
tmp ledger; only the provisioning launch itself is replaced where a provider
would start.
"""
from __future__ import annotations

import contextvars
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import (  # noqa: E402
    launch_request_reservation,
    mcp_stateless,
    process_launcher,
    process_launcher_ext8,
    server,
    task_store,
)

TASK_ID = "NF2711_T"
OTHER_TASK_ID = "NF2711_U"
RUNNER = "claude_coding"
TOPIC = "coding"
ADAPTER = "claude_cli"
SMALL_BOUND_SECONDS = 0.2
# Only a safety net so a broken test cannot hang the run; never the expectation.
SAFETY_SECONDS = 30.0
DEAD_PID = 4_000_001


@pytest.fixture
def manager(tmp_path, monkeypatch) -> process_launcher.ProcessManager:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    ledger_dir = root / "process_ledger"
    ledger_dir.mkdir()
    real = process_launcher.ProcessManager(
        repo=root,
        process_log_path=ledger_dir / "processes.jsonl",
        process_dir=ledger_dir / "requests",
    )
    monkeypatch.setattr(process_launcher, "default_manager", lambda: real)
    return real


def _rows(manager: process_launcher.ProcessManager) -> int:
    path = manager.process_log_path
    return len(path.read_text(encoding="utf-8").splitlines()) if path.exists() else 0


def _latest(manager: process_launcher.ProcessManager, request_id: str) -> dict[str, Any]:
    status = manager.status(request_id)
    assert status["ok"] is True, status
    return status["latest_event"]


def _reserve(manager: process_launcher.ProcessManager, task_id: str = TASK_ID) -> str:
    request_id = manager.reserve_launch_request(
        task_id=task_id, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER
    )
    assert launch_request_reservation.valid_request_id(request_id)
    return request_id


class _BlockingLaunch:
    """Stands in for ``_launch_task_internal``: blocks, then records under the id."""

    def __init__(self, manager: process_launcher.ProcessManager, *, block: bool) -> None:
        self.manager = manager
        self.calls: list[dict[str, Any]] = []
        self.release = threading.Event()
        self.started = threading.Event()
        self.finished = threading.Event()
        self.lock_free_elsewhere: bool | None = None
        self.raises: Exception | None = None
        if not block:
            self.release.set()

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        self.started.set()
        try:
            self.lock_free_elsewhere = _launch_lock_free_from_another_thread()
            assert self.release.wait(SAFETY_SECONDS)
            if self.raises is not None:
                raise self.raises
            # The real launcher's own refusal row, under the reserved id.
            return self.manager._blocked(
                kwargs["task_id"], RUNNER, TOPIC, ADAPTER, "launch_gate_closed",
                request_id=kwargs["request_id"],
            )
        finally:
            self.finished.set()


def _launch_lock_free_from_another_thread() -> bool:
    seen: list[bool] = []

    def probe() -> None:
        acquired = server._TASK_LAUNCH_LOCK.acquire(blocking=False)
        if acquired:
            server._TASK_LAUNCH_LOCK.release()
        seen.append(acquired)

    helper = threading.Thread(target=probe, name="nf02711-lock-probe", daemon=True)
    helper.start()
    helper.join(SAFETY_SECONDS)
    return seen == [True]


def _launch_task(task_id: str = TASK_ID) -> Any:
    return server.aiworkhub_agent_launch_task(
        task_id=task_id, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER
    )


def test_a_launch_outliving_the_bound_replies_dispatching_with_the_reserved_id(
    manager, monkeypatch
):
    launcher = _BlockingLaunch(manager, block=True)
    monkeypatch.setattr(server, "_launch_task_internal", launcher)
    monkeypatch.setattr(server, "_RELAUNCH_REPLY_BOUND_SECONDS", SMALL_BOUND_SECONDS)

    try:
        reply = _launch_task()
        assert not launcher.finished.is_set()
        request_id = reply["request_id"]
        assert reply == {
            "ok": None,
            "state": "dispatching",
            "request_id": request_id,
            "task_id": TASK_ID,
            "next_action": f"aiworkhub_agent_task_status(request_id={request_id})",
        }
        assert launch_request_reservation.valid_request_id(request_id)
        assert launcher.calls[0]["request_id"] == request_id
        # Resolvable at once: no not_found while the launch still runs.
        assert server.aiworkhub_agent_task_status(request_id=request_id)["state"] == (
            "dispatching"
        )
        poll = server._task_poll_status(request_id)
        assert poll["state"] == "dispatching"
        assert mcp_stateless.task_status_for(poll) == "working"
        # NF-2026-02861: a running launch does not hold the launch lock.
        assert launcher.lock_free_elsewhere is True
        assert _launch_lock_free_from_another_thread()
    finally:
        launcher.release.set()
        assert launcher.finished.wait(SAFETY_SECONDS)

    deadline = time.monotonic() + SAFETY_SECONDS
    while _latest(manager, request_id)["state"] == "dispatching":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    # The same id now shows the launch's real outcome.
    latest = _latest(manager, request_id)
    assert latest["state"] == "blocked"
    assert latest["blocked_reason"] == "launch_gate_closed"
    assert len(launcher.calls) == 1


def test_the_tasks_extension_wraps_a_dispatching_reply_as_a_working_task(manager):
    request_id = _reserve(manager)
    created = mcp_stateless._created_task(
        server._launch_dispatching_reply(TASK_ID, request_id)
    )
    assert created is not None
    assert created["taskId"] == request_id
    assert created["status"] == "working"
    assert created["statusMessage"] == "dispatching"
    assert mcp_stateless.task_status_for(server._task_poll_status(request_id)) == "working"


def test_a_launch_within_the_bound_replies_as_before_under_the_reserved_id(
    manager, monkeypatch
):
    seen: list[dict[str, Any]] = []

    def launch(**kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs)
        manager._append_event({
            "request_id": kwargs["request_id"], "task_id": kwargs["task_id"],
            "runner": RUNNER, "topic": TOPIC, "adapter_id": ADAPTER, "state": "running",
        })
        return {"ok": True, "request_id": kwargs["request_id"], "state": "running"}

    monkeypatch.setattr(server, "_launch_task_internal", launch)

    reply = _launch_task()

    request_id = seen[0]["request_id"]
    assert reply == {"ok": True, "request_id": request_id, "state": "running"}
    assert seen == [{
        "task_id": TASK_ID, "runner": RUNNER, "topic": TOPIC, "adapter_id": ADAPTER,
        "model": None, "owner_prompt": "", "timeout_seconds": 7200,
        "parallel_overlap": False, "request_id": request_id,
    }]
    # The launch recorded its own row, so nothing settled the reservation over it.
    assert _latest(manager, request_id)["state"] == "running"


def test_a_raising_launch_reraises_and_never_leaves_the_id_dispatching(
    manager, monkeypatch
):
    launcher = _BlockingLaunch(manager, block=False)
    launcher.raises = RuntimeError("provider exploded")
    monkeypatch.setattr(server, "_launch_task_internal", launcher)

    with pytest.raises(RuntimeError, match="provider exploded"):
        _launch_task()

    latest = _latest(manager, launcher.calls[0]["request_id"])
    assert latest["state"] == "blocked"
    assert latest["blocked_reason"] == "dispatch_raised:RuntimeError"


def test_a_refusal_without_a_row_of_its_own_is_mirrored_onto_the_reserved_id(
    manager, monkeypatch
):
    def refuse(**_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": False, "request_id": "f" * 32, "state": "admission_queued",
            "blocked_reason": "concurrency_limit_reached",
        }

    monkeypatch.setattr(server, "_launch_task_internal", refuse)

    reply = _launch_task()

    assert reply["request_id"] == "f" * 32
    (reserved,) = [
        rid for rid, event in manager._latest_by_request().items() if rid != "f" * 32
    ]
    latest = _latest(manager, reserved)
    assert latest["state"] == "admission_queued"
    assert latest["blocked_reason"] == "concurrency_limit_reached"
    assert latest["successor_request_id"] == "f" * 32


def test_a_pinned_launch_records_its_refusal_under_the_reserved_id(manager, monkeypatch):
    monkeypatch.delenv("AIWORKHUB_ALLOW_LAUNCH", raising=False)
    monkeypatch.delenv("AIWORKHUB_ALLOW_WRITES", raising=False)
    monkeypatch.setattr(manager, "_launch_merge_risks", lambda _task_id: [])
    request_id = _reserve(manager)

    result = manager.launch(
        task_id=TASK_ID, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER,
        request_id=request_id,
    )

    assert result["ok"] is False
    assert result["request_id"] == request_id
    assert result["blocked_reason"].startswith("dual_gate_closed")
    assert _latest(manager, request_id)["state"] == "blocked"
    # The pin is scoped to the attempt.
    assert launch_request_reservation.pinned_request_id() is None


@pytest.mark.parametrize("bad", ["", "abc", "A" * 32, "g" * 32, "0" * 33, 123])
def test_an_invalid_request_id_is_refused_before_any_write(manager, bad):
    before = _rows(manager)

    result = manager.launch(task_id=TASK_ID, request_id=bad)

    assert result["ok"] is False
    assert result["state"] == "refused"
    assert result["blocked_reason"].startswith("request_id_invalid")
    assert _rows(manager) == before


def test_dispatching_is_not_active_and_never_a_duplicate_of_its_own_launch(manager):
    _reserve(manager)

    assert launch_request_reservation.DISPATCH_RESERVATION_STATE not in (
        process_launcher.ACTIVE_PROCESS_STATES
    )
    assert manager._active_count() == 0
    manager._assert_no_duplicate_task(TASK_ID)  # does not raise


def test_reconciliation_settles_dead_and_expired_reservations_only(manager, monkeypatch):
    real_evidence = process_launcher._pid_identity_evidence

    def evidence(pid: int, ticks: Any) -> Any:
        if pid == DEAD_PID:
            return SimpleNamespace(verdict=process_launcher.PidIdentityVerdict.MISMATCH)
        return real_evidence(pid, ticks)

    monkeypatch.setattr(process_launcher, "_pid_identity_evidence", evidence)
    fresh = _reserve(manager)
    # An expired lease settles only a row whose owner is not proven alive.
    expired = _reserve(manager, OTHER_TASK_ID)
    manager._append_event({
        **_latest(manager, expired), "owner_pid": None, "owner_pid_start_ticks": None,
        "reservation_expires_at_epoch": time.time() - 1.0,
    })
    dead = _reserve(manager, "NF2711_V")
    manager._append_event({
        **_latest(manager, dead), "owner_pid": DEAD_PID, "owner_pid_start_ticks": "1",
    })
    # NF-2026-02861: this live process owns it and its launch is still in flight
    # here, so it may wait past the lease.
    waiting = _reserve(manager, "NF2711_W")
    manager._append_event({
        **_latest(manager, waiting), "reservation_expires_at_epoch": time.time() - 1.0,
    })

    with process_launcher_ext8.reservation_in_flight(waiting):
        manager._reconcile_expired_starting_reservations()

    assert _latest(manager, fresh)["state"] == "dispatching"
    assert _latest(manager, waiting)["state"] == "dispatching"
    for request_id, cause in ((expired, "reservation_expired"), (dead, "owner_dead")):
        latest = _latest(manager, request_id)
        assert latest["state"] == "blocked"
        assert latest["blocked_reason"] == "dispatch_abandoned"
        assert latest["abandon_cause"] == cause

    # A settled id is never resurrected by its late launch.
    before = _rows(manager)
    late = manager.launch(task_id=OTHER_TASK_ID, request_id=expired)
    assert late["ok"] is False
    assert late["blocked_reason"] == f"dispatch_abandoned:{expired}"
    assert _rows(manager) == before


def test_a_second_cards_launch_runs_while_the_first_is_still_launching(
    manager, monkeypatch
):
    first = _BlockingLaunch(manager, block=True)
    second = _BlockingLaunch(manager, block=False)

    def launch(**kwargs: Any) -> dict[str, Any]:
        return (first if kwargs["task_id"] == TASK_ID else second)(**kwargs)

    monkeypatch.setattr(server, "_launch_task_internal", launch)
    monkeypatch.setattr(server, "_RELAUNCH_REPLY_BOUND_SECONDS", SMALL_BOUND_SECONDS)

    try:
        assert _launch_task(TASK_ID)["state"] == "dispatching"
        assert first.started.wait(SAFETY_SECONDS)
        other = _launch_task(OTHER_TASK_ID)
        # NF-2026-02861: the second card's launch does not wait for the first.
        assert second.finished.wait(SAFETY_SECONDS)
        assert not first.finished.is_set()
    finally:
        first.release.set()
    assert first.finished.wait(SAFETY_SECONDS)
    assert second.calls[0]["request_id"] == other["request_id"]


def _refuse_with_own_id(manager: process_launcher.ProcessManager, own_id: str) -> Any:
    """Stands in for the isolated lane's preflight refusal: ``_blocked`` under its own id."""

    def refuse(**kwargs: Any) -> dict[str, Any]:
        return manager._blocked(
            kwargs["task_id"], RUNNER, TOPIC, ADAPTER, "topic_mismatch:other",
            request_id=own_id,
        )

    return refuse


def test_a_preflight_refusal_minting_its_own_id_lands_on_the_reserved_id(
    manager, monkeypatch
):
    minted = "e" * 32  # no ledger row: the launcher minted it for this refusal
    for lane in ("_launch_isolated", "_launch_direct_for_tests"):
        monkeypatch.setattr(manager, lane, _refuse_with_own_id(manager, minted))
    monkeypatch.setattr(manager, "_launch_merge_risks", lambda _task_id: [])
    request_id = _reserve(manager)

    result = manager.launch(
        task_id=TASK_ID, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER,
        request_id=request_id,
    )

    assert result["request_id"] == request_id
    assert _latest(manager, request_id)["blocked_reason"] == "topic_mismatch:other"
    assert manager.status(minted)["state"] == "not_found"


def test_a_claimed_cards_prior_id_with_rows_is_kept_and_named(manager, monkeypatch):
    prior = "d" * 32
    manager._append_event({
        "request_id": prior, "task_id": TASK_ID, "runner": RUNNER, "topic": TOPIC,
        "adapter_id": ADAPTER, "state": "launch_failed",
    })
    for lane in ("_launch_isolated", "_launch_direct_for_tests"):
        monkeypatch.setattr(manager, lane, _refuse_with_own_id(manager, prior))
    monkeypatch.setattr(manager, "_launch_merge_risks", lambda _task_id: [])
    request_id = _reserve(manager)

    result = manager.launch(
        task_id=TASK_ID, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER,
        request_id=request_id,
    )

    assert result["request_id"] == prior
    latest = _latest(manager, request_id)
    assert latest["state"] == "blocked"
    assert latest["successor_request_id"] == prior


def test_the_validation_replay_retry_runs_under_a_fresh_id_the_reservation_names(
    manager, monkeypatch
):
    launches: list[dict[str, Any]] = []
    replies = iter([
        {"ok": False, "state": "blocked",
         "blocked_reason": "validation_only_replay_predecessor_mismatch"},
        {"ok": True, "request_id": "c" * 32, "state": "running"},
    ])

    def launch(**kwargs: Any) -> dict[str, Any]:
        launches.append(kwargs)
        return next(replies)

    monkeypatch.setattr(manager, "launch", launch)
    monkeypatch.setattr(
        server.core, "recover_blocked_rework", lambda _task_id, **_kwargs: {"ok": True}
    )
    request_id = _reserve(manager)
    manager._blocked(
        TASK_ID, RUNNER, TOPIC, ADAPTER, "validation_only_replay_predecessor_mismatch",
        request_id=request_id,
    )

    result = server._launch_task_internal(task_id=TASK_ID, request_id=request_id)

    assert result["request_id"] == "c" * 32
    assert launches[0]["request_id"] == request_id
    assert "request_id" not in launches[1]
    latest = _latest(manager, request_id)
    assert latest["successor_request_id"] == "c" * 32
    # A pointer, not a failure (security/correctness review of NF-2026-02711).
    assert latest["state"] == launch_request_reservation.DISPATCH_ATTACHED_STATE


# --- Rework: reviewer findings on the reserved-id design ----------------------


def _recording_lane(manager: process_launcher.ProcessManager, calls: list[Any]) -> None:
    def lane(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"ok": True, "request_id": kwargs.get("task_id"), "state": "running"}

    for name in ("_launch_isolated", "_launch_direct_for_tests"):
        setattr(manager, name, lane)
    manager._launch_merge_risks = lambda _task_id: []  # type: ignore[method-assign]


def test_another_tasks_reserved_id_is_refused_before_any_write(manager):
    calls: list[Any] = []
    _recording_lane(manager, calls)
    foreign = _reserve(manager, TASK_ID)
    never_reserved = "a" * 32
    before = _rows(manager)

    for request_id in (foreign, never_reserved):
        result = manager.launch(
            task_id=OTHER_TASK_ID, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER,
            request_id=request_id,
        )
        assert result["ok"] is False
        assert result["state"] == "refused"
        assert result["blocked_reason"] == f"request_id_not_reserved:{request_id}"
        assert result["request_id"] is None

    assert calls == []
    assert _rows(manager) == before
    assert {event.get("task_id") for event in manager._request_events(foreign)} == {TASK_ID}
    assert manager.status(never_reserved)["state"] == "not_found"


def test_a_refusal_never_persists_raw_stderr_or_multiline_error(manager, monkeypatch):
    token = "sk-FAKE-nf02711-token-0123456789"

    def refuse(**_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": False, "state": "blocked",
            "stderr": f"Traceback (most recent call last):\n  secret={token}\n",
        }

    monkeypatch.setattr(server, "_launch_task_internal", refuse)

    _launch_task()

    (reserved,) = manager._latest_by_request()
    latest = _latest(manager, reserved)
    assert latest["state"] == "blocked"
    assert latest["blocked_reason"] == "launch_refused"
    assert token not in manager.process_log_path.read_text(encoding="utf-8")
    # An ``error`` is reduced to its first line, capped.
    assert launch_request_reservation.refusal_reason(
        {"error": f"first line\n{token}", "stderr": token}
    ) == "first line"
    assert launch_request_reservation.refusal_reason({"error": "e" * 500}) == "e" * 200
    assert launch_request_reservation.refusal_reason({"error": "\n" + token}) == "launch_refused"


def test_a_reservation_abandoned_during_preflight_is_never_resurrected(manager):
    request_id = _reserve(manager)
    reserved: list[bool] = []

    def preflight_then_reserve(_manager: Any, **kwargs: Any) -> dict[str, Any]:
        # Another reconciler (outside this attempt's pin) settles the expired
        # lease while this launch is still in preflight.  The row names no
        # owner: a proven-live one is never settled (NF-2026-02861).
        manager._append_event({
            **_latest(manager, request_id), "owner_pid": None, "owner_pid_start_ticks": None,
            "reservation_expires_at_epoch": time.time() - 1.0,
        })
        settled = contextvars.Context().run(
            launch_request_reservation.settle_abandoned_dispatches,
            manager, manager._latest_by_request(),
        )
        assert settled == 1
        with manager._launch_reservation({
            "request_id": request_id, "task_id": kwargs["task_id"], "runner": RUNNER,
            "topic": TOPIC, "adapter_id": ADAPTER, "model": None,
            "provider_launched": False,
        }):
            reserved.append(True)
        return {"ok": True, "request_id": request_id, "state": "running"}

    with pytest.raises(process_launcher.LaunchRejected) as refused:
        launch_request_reservation.launch_pinned(
            manager, request_id, preflight_then_reserve, {"task_id": TASK_ID}
        )

    assert str(refused.value) == f"dispatch_abandoned:{request_id}"
    assert reserved == []
    states = [event.get("state") for event in manager._request_events(request_id)]
    assert "starting" not in states and "running" not in states
    assert _latest(manager, request_id)["state"] == "blocked"
    assert _latest(manager, request_id)["blocked_reason"] == "dispatch_abandoned"


def test_a_launch_attached_to_another_request_leaves_a_pointer_not_a_failure(
    manager, monkeypatch
):
    successor = "c" * 32

    def attach(**kwargs: Any) -> dict[str, Any]:
        manager._append_event({
            "request_id": successor, "task_id": kwargs["task_id"], "runner": RUNNER,
            "topic": TOPIC, "adapter_id": ADAPTER, "state": "running",
        })
        return {"ok": True, "already_attached": True, "request_id": successor}

    monkeypatch.setattr(server, "_launch_task_internal", attach)

    reply = _launch_task()

    assert reply["request_id"] == successor
    (reserved,) = [rid for rid in manager._latest_by_request() if rid != successor]
    latest = _latest(manager, reserved)
    assert latest["state"] == "dispatch_attached"
    assert latest["successor_request_id"] == successor
    assert not latest.get("blocked_reason")
    # The manager's own poll of the reserved id (default brief detail) names it.
    brief = server.aiworkhub_agent_task_status(request_id=reserved)
    assert brief["state"] == "dispatch_attached"
    assert successor in json.dumps(brief)
    # Task-level resolution reads the card's launch, which is the successor.
    monkeypatch.setattr(
        server.task_store, "get_task",
        lambda _root, task_id: {"task_id": task_id, "launch_request_id": successor},
    )
    status = server.aiworkhub_agent_task_status(task_id=TASK_ID)
    assert status["request_id"] == successor
    assert status["request_id_source"] == "card_latest_launch"


def test_a_manager_that_fails_to_load_refuses_named_after_a_committed_reject(
    monkeypatch,
):
    """Review finding: ``default_manager()`` raising must not escape the reply."""

    def broken() -> Any:
        raise OSError("ledger unreadable")

    monkeypatch.setattr(process_launcher, "default_manager", broken)
    launched: list[Any] = []

    refused = {
        "ok": False,
        "task_id": TASK_ID,
        "state": "refused",
        "error": "launch_reservation_failed:OSError",
    }
    assert server._bounded_launch(TASK_ID, launched.append) == refused
    # The reject relaunch reports the refusal instead of raising past its reject.
    assert server._bounded_relaunch_after_reject(TASK_ID, adapter_id=ADAPTER) == refused
    assert launched == []
