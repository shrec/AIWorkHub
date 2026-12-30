"""Audit of ``ManagerOrchestrator`` (manager_loop.py:1162-2610): turns, rotation, Stop and the repository lock.

Each ``xfail(strict=True)`` test asserts the CORRECT behaviour through a function a production
caller uses and names the exact exception it fails with; the control test beside it runs the same
setup on a neighbouring input that already works.  A setup that is itself wrong raises
``RuntimeError`` (``_require``), never ``AssertionError``, so a broken setup cannot pass as an xfail.
The last tests pin branches no other test covers.  Fake backends and ``tmp_path`` stores only.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any, Iterator

import pytest

from aiworkhub import manager_loop as ml
from test_manager_chat_limit_rotation import _END, Metered, Rig, _compacting, _handoff, _text
from test_manager_loop import _COMPACTED, Harness, Ticker, _passive_record, make  # noqa: F401


def _require(condition: bool, what: str) -> None:
    """A setup precondition; a RuntimeError, so an xfail on AssertionError never hides a bad setup."""
    if not condition:
        raise RuntimeError(f"test setup broken: {what}")


@contextlib.contextmanager
def _running(root: Path, plans: list[list[Any]]) -> Iterator[Rig]:
    harness = Rig(root, Metered, plans)
    harness.orch.start("fake", "model-a")
    try:
        yield harness
    finally:
        harness.orch.close()


def _stopped_handoff(holder: list[Harness], text: str) -> Iterator[dict[str, Any]]:
    """A handoff stream during which the owner presses Stop (``manager_loop_service.stop``)."""
    holder[0].orch.interrupt()
    yield _text(text)
    yield _END


# ------------------------------------------------ 1. the owner's Stop during the first handoff


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/manager_loop.py:2455 a Stop pressed while the FIRST rotation's handoff is "
        "written is forgotten: _rotate runs _continue_successor unconditionally and the continue turn's "
        "_exchange (:2306-2312) resets _stop_requested, so the successor makes a model call after the owner "
        "stopped; only the nested link checks it (_chain_link :2494). Caller: manager_loop_service.stop "
        "(:1425) -> interrupt() during manager_loop_service.send -> ManagerOrchestrator.send"
    ),
)
def test_a_stop_during_the_first_handoff_starts_no_continue_turn(tmp_path: Path) -> None:
    holder: list[Harness] = []
    with _running(tmp_path, [[_compacting(), _stopped_handoff(holder, "H1")], []]) as harness:
        holder.append(harness)

        result = harness.orch.send("hello")

        _require(result["rotation"] is not None and len(harness.backends) == 2, "the turn must rotate once")
        assert harness.backends[1].messages == []


def test_control_a_stop_during_the_second_handoff_starts_no_further_continue_turn(tmp_path: Path) -> None:
    holder: list[Harness] = []
    plans = [[_compacting(), _handoff("H1")], [_compacting(), _stopped_handoff(holder, "H2")], []]
    with _running(tmp_path, plans) as harness:
        holder.append(harness)

        harness.orch.send("hello")

        assert len(harness.backends) == 3
        assert harness.backends[1].messages[0].startswith("Continue after rotation for provider_compaction")
        assert harness.backends[2].messages == []


# ------------------------------------------------ 2. two holders: attach and begin_new beside a live seat


def _live_seat_and_a_picked_record(make: Any) -> tuple[Harness, ml.ManagerSession, Harness, ml.ManagerSession]:
    ticker = Ticker()
    seat = make(prefix="a", ticker=ticker)
    live = seat.orch.start("fake", "model-a")  # the seat's own server holds the repository lock
    dashboard = make(prefix="b", ticker=ticker)  # the dashboard server is a second orchestrator
    picked = _passive_record("picked-passive-01", ticker())
    dashboard.store.save(picked)
    return seat, live, dashboard, picked


def _status(harness: Harness, session_id: str) -> str:
    return {item.session_id: item.status for item in harness.store.sessions()}[session_id]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT high src/aiworkhub/manager_loop.py:1769-1771 attach never takes the session lock: "
        "_activate_selected (:1939-1945) closes every other active record, so a dashboard attach retires "
        "the LIVE session another process still drives (its next turns append to a closed record). "
        "Caller: manager_loop_service.py:1271 (the owner's conversation pick)"
    ),
)
def test_attach_leaves_a_session_another_process_holds_live(make) -> None:
    seat, live, dashboard, picked = _live_seat_and_a_picked_record(make)

    with contextlib.suppress(ml.ManagerLoopError):  # a named refusal is the correct outcome
        dashboard.orch.attach(picked.session_id)

    assert _status(dashboard, live.session_id) == "active"


def test_control_attach_retires_the_record_a_dead_owner_left_active(make) -> None:
    seat, live, dashboard, picked = _live_seat_and_a_picked_record(make)
    seat.orch.close()  # the seat's process is gone: its lock is released, its record stays active

    attached = dashboard.orch.attach(picked.session_id)

    assert attached.session_id == picked.session_id and attached.status == "active"
    assert _status(dashboard, live.session_id) == "closed"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT high src/aiworkhub/manager_loop.py:1788-1796 begin_new retires every active record BEFORE "
        "_ensure takes the session lock (:2088): beside a live seat it closes the seat's session and only "
        "then refuses with manager_session_already_active. Caller: manager_loop_service.begin_new (:1284) "
        "from server.py"
    ),
)
def test_begin_new_leaves_a_session_another_process_holds_live(make) -> None:
    seat, live, dashboard, _picked = _live_seat_and_a_picked_record(make)

    with contextlib.suppress(ml.ManagerLoopError):
        dashboard.orch.begin_new()

    assert _status(dashboard, live.session_id) == "active"


def test_control_begin_new_retires_the_record_a_dead_owner_left_active(make) -> None:
    seat, live, dashboard, _picked = _live_seat_and_a_picked_record(make)
    seat.orch.close()

    fresh = dashboard.orch.begin_new()

    assert fresh.passive and _status(dashboard, live.session_id) == "closed"


# ------------------------------------------------ 3. a turn that failed after its exchange keeps its number


def _fail_the_next_append_of(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    real = ml.SessionStore.append_event
    left = [1]

    def append(store: Any, session_id: str, event: Any) -> dict[str, Any]:
        if event.get("type") == kind and left[0]:
            left[0] -= 1
            raise OSError("disk full")
        return real(store, session_id, event)

    monkeypatch.setattr(ml.SessionStore, "append_event", append)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/manager_loop.py:2183-2232 only :2142-2160 consumes the turn number on a raise; "
        "a log or store write that fails after the exchange (the context-graph error event :2184, the save "
        ":2232) leaves turn_count unchanged, so the owner's next send reuses the number and the log holds two "
        "turns numbered alike (NF-2026-02318 says such a turn still used its number). Caller: "
        "manager_loop_service turn runner -> ManagerOrchestrator.send"
    ),
)
def test_a_write_failing_after_the_exchange_still_consumes_the_turn_number(make, monkeypatch) -> None:
    harness = make()
    harness.orch.start("fake", "model-a")
    harness.graph_result = {"ok": False, "error": "graph_down"}
    _fail_the_next_append_of(monkeypatch, "error")  # the loop records the failed graph write as an error
    with pytest.raises(OSError):
        harness.orch.send("hello")
    harness.graph_result = None

    again = harness.orch.send("again")

    assert again["turn"] == 2


def test_control_a_write_failing_before_the_exchange_consumes_the_turn_number(make, monkeypatch) -> None:
    harness = make()
    harness.orch.start("fake", "model-a")
    harness.graph_result = {"ok": False, "error": "graph_down"}
    _fail_the_next_append_of(monkeypatch, "user_message")
    with pytest.raises(OSError):
        harness.orch.send("hello")
    harness.graph_result = None

    again = harness.orch.send("again")

    assert again["turn"] == 2


# ------------------------------------------------ 4. a rebound backend is a new provider conversation


# brief_bytes bounds every brief, so a rebound brief (own turns included) stays far below the threshold
_WIDE = {"brief_bytes": 1024, "context_window_bytes": 20_000, "rotate_fraction": 0.5}


def _nearly_full_then_restarted(make: Any) -> Harness:
    """A pinned session one turn short of its byte threshold whose process then restarted (restore_latest)."""
    first = make(**_WIDE)
    start = first.orch.start("fake", "model-a")
    room = first.orch.rotate_at_bytes - start.context_estimate_bytes
    turn_one = first.orch.send("x" * ((room - 220) // 2))
    saved = first.orch.session
    _require(turn_one["rotation"] is None, "turn one must not rotate")
    _require(
        saved is not None and first.orch.rotate_at_bytes - 400 < saved.context_estimate_bytes < first.orch.rotate_at_bytes,
        "turn one must end just under the threshold",
    )
    first.orch.close()
    again = make(prefix="b", **_WIDE)
    _require(again.orch.restore_latest() is not None, "the pinned session must restore")
    return again


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/manager_loop.py:1858-1868 _bind_existing starts a NEW provider conversation "
        "from the brief (and resets the baseline :1870) but keeps the old context_estimate_bytes when the route "
        "is unchanged (only a route change resets it, NF-2026-02318): after a restart the first small turn "
        "crosses the byte threshold and pays a needless handoff whenever the turn reports no context_fill "
        "(manager_loop_backends._usage :171 gives None for a provider without a window; _turn :2256-2258 then "
        "decides on bytes). Caller: manager_loop_service turn runner -> send -> _rebind_for_send (:1522)"
    ),
)
def test_a_same_route_rebind_starts_the_byte_estimate_from_the_new_brief(make) -> None:
    again = _nearly_full_then_restarted(make)

    result = again.orch.send("y" * 300)

    _require(len(again.backends[0].briefs) == 1, "the rebind must start the backend once, from a brief")
    assert result["rotation"] is None


def test_control_a_route_change_rebind_starts_the_byte_estimate_from_the_new_brief(make) -> None:
    again = _nearly_full_then_restarted(make)
    again.orch.continue_on_route("fake", "model-b")

    result = again.orch.send("y" * 300)

    _require(len(again.backends[0].briefs) == 1, "the rebind must start the backend once, from a brief")
    assert result["rotation"] is None


# ------------------------------------------------ 5. branches no other test covers


class _SuccessorRefusingHarness(Harness):
    """The first backend starts; every later one raises, the way a provider that went down does."""

    def factory(self, backend_id: str, model: str) -> Any:
        if self.backends:
            raise RuntimeError("provider down")
        return super().factory(backend_id, model)


def test_a_rotation_whose_successor_cannot_open_still_closes_and_releases_the_lock(tmp_path: Path) -> None:
    harness = _SuccessorRefusingHarness(tmp_path)
    harness.orch.start("fake", "model-a")
    harness.backends[0].script.extend([
        [_COMPACTED, _text("done"), _END],
        [_text("HANDOFF-TEXT"), _END],
    ])
    try:
        result = harness.orch.send("hello")

        rotation = result["rotation"]
        assert rotation["successor"] is None and "provider down" in rotation["successor_error"]
        assert rotation["session"].status == "closed" and harness.orch.session is None
        assert "HANDOFF-TEXT" in harness.store.read_handoff(rotation["session"].session_id)
        closes = [e for e in harness.store.events(rotation["session"].session_id) if e["type"] == "session_close"]
        assert len(closes) == 1
        other = Harness(tmp_path, prefix="b")
        try:
            assert other.orch.start("fake", "model-b").previous_session_id == rotation["session"].session_id
        finally:
            other.orch.close()
    finally:
        harness.orch.close()


def test_a_mechanical_handoff_keeps_the_owners_last_message_and_the_last_reply(make) -> None:
    harness = make()
    session = harness.orch.start("fake", "model-a")
    harness.orch.send("first request")
    harness.orch.send("the owner's last message")

    text = harness.orch._mechanical_handoff(session, "operator_request", "no model")

    assert "handled: first request" in text and "handled: the owner's last message" in text
    assert "last reply: ack: the owner's last message" in text
