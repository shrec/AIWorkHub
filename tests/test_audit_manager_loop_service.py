"""Audit of the Manager Chat service and its wake consumer: proven defects as strict xfail tests.

Every ``xfail`` below is strict, names the exact exception it expects and asserts the CORRECT
behaviour through a function production calls; the test beside it is a plain passing control
with the same setup and a neighbouring input that already works. Production code is unchanged
by this file. No test starts a provider process: the fake backend of
``test_manager_loop_service`` stands in for it.

Run: python -m pytest -q -rxX tests/test_audit_manager_loop_service.py
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import manager_loop as ml  # noqa: E402
from aiworkhub import manager_loop_service  # noqa: E402
from aiworkhub import manager_loop_wake  # noqa: E402

from test_manager_loop_service import _install_fakes  # noqa: E402


def _store(tmp_path: Path) -> Any:
    return manager_loop_service._entry_for(tmp_path).orchestrator.store


def _logged_texts(tmp_path: Path) -> list[Any]:
    """The ``text`` of every event of every saved session: what the transcript can show."""

    store = _store(tmp_path)
    return [
        (event.get("payload") or {}).get("text")
        for item in store.sessions()
        for event in store.events(item.session_id)
    ]


# --- 1. a queued owner message after a rotation, whose route no longer authorizes -------------


def _rotate_with_a_message_queued_behind_it(
    monkeypatch: Any, tmp_path: Path, follow_authorizer: Any
) -> list[Any]:
    backends = _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    backend = backends[0]
    backend.gate = threading.Event()
    assert manager_loop_service.rotate(tmp_path, "handing off")["ok"] is True
    assert backend.entered.wait(timeout=5)
    queued = manager_loop_service.send(tmp_path, "B-after-rotate", client_id="b1")
    assert queued["ok"] is True and queued["queued"] is True
    monkeypatch.setattr(manager_loop_service, "authorize_selected_route", follow_authorizer)
    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    return backends


def test_control_a_message_queued_behind_a_rotation_runs_on_the_successor_when_its_route_still_authorizes(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _rotate_with_a_message_queued_behind_it(
        monkeypatch, tmp_path, lambda repo, backend_id, model: (backend_id, model)
    )

    assert backends[-1].messages == ["B-after-rotate"]
    assert "B-after-rotate" in _logged_texts(tmp_path)
    assert manager_loop_service.close(tmp_path) == {"ok": True}


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium manager_loop_service.py:521-526,565 a send queued behind a rotation follows the "
        "ended session's route; when that route no longer authorizes, _queued_send_action raises while "
        "orchestrator.session is None, and ManagerOrchestrator.record_error (manager_loop.py:1521-1530) "
        "logs nothing without a session, so the owner's words are in no event of any session although "
        "the comment at _run_turn promises the transcript says so; the panel polling events() sees a "
        "chat that stands still. Caller: server.aiworkhub_manager_loop_send -> send -> _dispatch_turn"
    ),
)
def test_a_message_queued_behind_a_rotation_whose_route_no_longer_authorizes_is_logged_as_an_error(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _rotate_with_a_message_queued_behind_it(
        monkeypatch, tmp_path, lambda repo, backend_id, model: None
    )
    try:
        assert len(backends) == 1  # the message never reached a model, as intended ...
        assert "B-after-rotate" in _logged_texts(tmp_path)  # ... but the transcript must say so
    finally:
        manager_loop_service.close(tmp_path)


# --- 2. status() with one unreadable session record ---------------------------------------------


def _write_foreign_record(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(
        ml.ManagerSession(
            session_id="saved-session-03",
            repo_id="repo:somewhere-else",
            backend_id="",
            model="",
            status="closed",
            created_at="2026-09-26T00:00:00+00:00",
            closed_at="2026-09-26T00:01:00+00:00",
        )
    )


def test_control_status_answers_when_a_session_record_belongs_to_another_repository(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    assert manager_loop_service.ensure(tmp_path)["ok"] is True
    _write_foreign_record(tmp_path)

    result = manager_loop_service.status(tmp_path)

    assert result["ok"] is True and result["sessions"] == []
    assert manager_loop_service.close(tmp_path) == {"ok": True}


@pytest.mark.xfail(
    strict=True,
    raises=json.JSONDecodeError,
    reason=(
        "AUDIT medium manager_loop_service.py:1016-1019,1154 _session_catalog catches only "
        "ManagerLoopError, but SessionStore.sessions (manager_loop.py:610-619) json-decodes every "
        "record, so one torn or hand-edited record makes status() raise across the MCP boundary the "
        "module docstring says nothing crosses, on every poll, until the file is removed: the panel "
        "never learns the running state. Caller: server.aiworkhub_manager_loop_status -> status"
    ),
)
def test_status_answers_when_a_session_record_is_not_json(monkeypatch: Any, tmp_path: Path) -> None:
    _install_fakes(monkeypatch)
    assert manager_loop_service.ensure(tmp_path)["ok"] is True
    torn = _store(tmp_path).root / "sessions" / ("mls-" + "ab" * 16 + ".json")
    torn.write_text("{ torn", encoding="utf-8")

    result = manager_loop_service.status(tmp_path)

    assert result["ok"] is True
    assert manager_loop_service.close(tmp_path) == {"ok": True}


# --- 3. the wake consumer polls the callback store while a turn is in flight -----------------------


def _claims_while_a_wake_turn_runs(members: int, window_seconds: float = 0.5) -> int:
    """Claim calls in ``window_seconds`` after the first member's turn started and never finishes."""

    claims: list[int] = []
    batches: list[dict[str, Any]] = [
        {
            "batch_id": "B1",
            "lease_id": "L1",
            "members": [
                {"outbox_id": f"ob-{index}", "task_id": f"T-{index}", "state": "review_ready"}
                for index in range(members)
            ],
        }
    ]
    started = threading.Event()

    def claim() -> dict[str, Any] | None:
        claims.append(1)
        return batches.pop(0) if batches else None

    def dispatch(member: Any, done: Any) -> bool:
        started.set()
        return True  # the turn runs for minutes; done() is not called inside the window

    consumer = manager_loop_wake.WakeConsumer(
        claim=claim,
        ack=lambda batch_id, lease_id: True,
        dispatch=dispatch,
        idle_poll_seconds=30.0,
        retry_poll_seconds=0.02,
    )
    consumer.start()
    try:
        assert started.wait(timeout=5)
        before = len(claims)
        time.sleep(window_seconds)
        return len(claims) - before
    finally:
        consumer.stop(timeout=5)


def test_control_a_consumer_with_one_member_in_flight_waits_the_idle_poll_between_claims() -> None:
    assert _claims_while_a_wake_turn_runs(members=1) <= 2


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium manager_loop_wake.py:297-303 _next_wait_seconds returns the 0.2 s retry poll "
        "whenever the queue is non-empty, also while a member is in flight and nothing can start "
        "(_drain_queue breaks on _in_flight), so a batch of two or more members makes the consumer "
        "run the full claim (connect, mirror, seed, rebind, claim) five times a second for the whole "
        "wake turn instead of once a second. Caller: manager_loop_service._ensure_wake_started"
    ),
)
def test_a_consumer_with_a_member_in_flight_and_another_queued_does_not_poll_at_the_retry_rate() -> None:
    assert _claims_while_a_wake_turn_runs(members=2) <= 2


# --- 4. close() that fails ---------------------------------------------------------------------------


def _start_then_fail_the_backend_close(monkeypatch: Any, tmp_path: Path, fail: bool) -> tuple[Any, Any, dict[str, Any]]:
    backends = _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    entry = manager_loop_service._entry_for(tmp_path)
    consumer = entry.wake
    assert consumer is not None and consumer.status()["running"] is True

    def refuse() -> None:
        raise OSError("process already gone")

    if fail:
        monkeypatch.setattr(backends[0], "close", refuse)
    return entry, consumer, manager_loop_service.close(tmp_path)


def test_control_close_retires_the_wake_consumer(monkeypatch: Any, tmp_path: Path) -> None:
    entry, consumer, result = _start_then_fail_the_backend_close(monkeypatch, tmp_path, fail=False)

    assert result == {"ok": True}
    assert entry.orchestrator.session is None
    assert entry.wake is None and consumer.status()["running"] is False


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low manager_loop_service.py:1295-1303 close() returns early when the backend's close "
        "raises, but ManagerOrchestrator.close (manager_loop.py:1587-1593) has already dropped the "
        "session, so _stop_wake never runs and a consumer thread with no session keeps polling until "
        "some later call re-arms it. Caller: server shutdown tool -> manager_loop_service.close"
    ),
)
def test_a_close_whose_backend_fails_still_retires_the_wake_consumer(monkeypatch: Any, tmp_path: Path) -> None:
    entry, consumer, result = _start_then_fail_the_backend_close(monkeypatch, tmp_path, fail=True)
    try:
        assert result["ok"] is False
        assert entry.orchestrator.session is None
        assert entry.wake is None and consumer.status()["running"] is False
    finally:
        manager_loop_service._stop_wake(entry)


# --- 5. a blank owner message is accepted, then fails on the turn thread ---------------------------------


def _send_when_bound(monkeypatch: Any, tmp_path: Path, text: str) -> tuple[dict[str, Any], dict[str, Any]]:
    _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    result = manager_loop_service.send(tmp_path, text)
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    last_turn = manager_loop_service.status(tmp_path)["last_turn"]
    assert manager_loop_service.close(tmp_path) == {"ok": True}
    return result, last_turn


def test_control_a_real_message_is_accepted_and_runs(monkeypatch: Any, tmp_path: Path) -> None:
    result, last_turn = _send_when_bound(monkeypatch, tmp_path, "hello")

    assert result["ok"] is True and result["state"] == "running"
    assert last_turn["ok"] is True


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low manager_loop_service.py:948-981 send() refuses blank text only when images are "
        "attached (960-962); a blank message to a bound session is answered ok/running although "
        "ManagerOrchestrator.send raises 'the message is empty' on the turn thread, so the owner is "
        "told it runs and nobody will run it. Caller: server.aiworkhub_manager_loop_send(text='')"
    ),
)
def test_a_blank_message_is_refused_at_once_not_accepted_as_running(monkeypatch: Any, tmp_path: Path) -> None:
    result, last_turn = _send_when_bound(monkeypatch, tmp_path, "   ")

    assert last_turn["ok"] is False  # what the turn thread did with it
    assert result["ok"] is False


# --- 6. repeated work of one status call and one events call --------------------------------------------------


def _count_status_reads(monkeypatch: Any, tmp_path: Path, context_graph_on: bool, polls: int) -> dict[str, int]:
    _install_fakes(monkeypatch)
    assert manager_loop_service.ensure(tmp_path)["ok"] is True
    store = _store(tmp_path)
    counts = {"sessions": 0, "feature_enabled": 0, "thread_counts": 0, "budget": 0}
    real_sessions = store.sessions

    def sessions() -> Any:
        counts["sessions"] += 1
        return real_sessions()

    def enabled(repo: Any, feature: str) -> bool:
        counts["feature_enabled"] += 1
        return context_graph_on

    def thread_counts(repo: Any, ids: Any, *, event_type: str) -> dict[str, int]:
        counts["thread_counts"] += 1
        return {}

    real_budget = manager_loop_service.chat_budget.budget_status

    def budget_status(**kwargs: Any) -> Any:
        counts["budget"] += 1
        return real_budget(**kwargs)

    monkeypatch.setattr(store, "sessions", sessions)
    monkeypatch.setattr(manager_loop_service.feature_settings, "enabled", enabled)
    monkeypatch.setattr(manager_loop_service.context_graph, "thread_event_counts", thread_counts)
    monkeypatch.setattr(manager_loop_service.chat_budget, "budget_status", budget_status)
    for _ in range(polls):
        assert manager_loop_service.status(tmp_path)["ok"] is True
    assert manager_loop_service.close(tmp_path) == {"ok": True}
    return counts


def test_control_status_with_the_context_graph_off_reads_the_session_records_once(
    monkeypatch: Any, tmp_path: Path
) -> None:
    counts = _count_status_reads(monkeypatch, tmp_path, context_graph_on=False, polls=1)

    assert counts == {"sessions": 1, "feature_enabled": 1, "thread_counts": 0, "budget": 1}


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low manager_loop_service.py:1103,1154 one status() globs and json-parses every session "
        "record twice: _session_catalog and _context_graph_health each call store.sessions(); the "
        "panel polls status every 1.5-10 s per open repository. Caller: server.aiworkhub_manager_loop_status"
    ),
)
def test_status_with_the_context_graph_on_reads_the_session_records_once(
    monkeypatch: Any, tmp_path: Path
) -> None:
    counts = _count_status_reads(monkeypatch, tmp_path, context_graph_on=True, polls=1)

    assert counts["sessions"] == 1


def test_two_idle_status_polls_repeat_the_settings_the_database_and_the_budget_reads(
    monkeypatch: Any, tmp_path: Path
) -> None:
    # Measured, not judged: nothing changed between the polls and each one re-reads all three.
    counts = _count_status_reads(monkeypatch, tmp_path, context_graph_on=True, polls=2)

    assert counts["feature_enabled"] == 2 and counts["thread_counts"] == 2 and counts["budget"] == 2


def test_one_events_call_reads_the_log_tail_twice(monkeypatch: Any, tmp_path: Path) -> None:
    # events() = SessionStore.events (one tail read) + seq_range (_last_seq, a second tail read, then
    # the log's first line) + has_session (stat) when the log is empty; counted, update if it is merged.
    _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    assert manager_loop_service.send(tmp_path, "hello")["ok"] is True
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    session_id = manager_loop_service.status(tmp_path)["session"]["session_id"]
    tail_reads: list[int] = []
    real_tail = ml._tail_records

    def counting_tail(path: Path, enough: Any) -> Any:
        tail_reads.append(1)
        return real_tail(path, enough)

    monkeypatch.setattr(ml, "_tail_records", counting_tail)

    result = manager_loop_service.events(tmp_path, session_id)

    assert result["ok"] is True and result["events"]
    assert len(tail_reads) == 2
    assert manager_loop_service.close(tmp_path) == {"ok": True}
