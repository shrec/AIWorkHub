"""NF-2026-03188: a Manager Chat limit never stops the chat; the session rotates and its successor goes on.

One rotation predicate (``_context_basis``) is asked after a turn and, through the backend's
``context_tokens()``, after every event of a running owner turn; the first crossing injects ONE
``rotation_request`` where the backend takes live input.  The harness and the scripted backend are
``test_manager_loop``'s; an int step of a script is the context of the model call that follows.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from aiworkhub import manager_chat_budget as budget
from aiworkhub import manager_loop as ml
from test_manager_loop import _COMPACTED, FakeBackend, Harness

DAY = "2026-12-25"
_END: dict[str, Any] = {"type": "turn_end", "payload": {}}


def _text(text: str) -> dict[str, Any]:
    return {"type": "assistant_text", "payload": {"text": text}}


def _work() -> dict[str, Any]:
    return {"type": "command", "payload": {"command": "ls", "output": ""}}


def _end(tokens: int, window: int = 1_000_000) -> dict[str, Any]:
    return {"type": "turn_end", "payload": {"usage": {"context_window": window, "context_fill": tokens / window}}}


def _handoff(text: str) -> list[Any]:
    return [_text(text), _END]


def _compacting(*, work: bool = True) -> list[Any]:
    """A turn the provider compacted in (so it rotates), with or without tool work."""
    return [_COMPACTED, *([_work()] if work else []), _text("done"), _END]


class Metered(FakeBackend):
    """Reports the context of its current model call, and takes no live input."""

    def __init__(self, backend_id: str, model: str) -> None:
        super().__init__(backend_id, model)
        self.current: int | None = None

    def context_tokens(self) -> int | None:
        return self.current

    def _echoes(self) -> list[dict[str, Any]]:
        return []

    def _stream(self, message: str, step: Any) -> Iterator[dict[str, Any]]:
        self.entered.set()
        if step is None:
            step = [_text(f"ack: {message}"), _END]
        for event in step:
            if isinstance(event, int):
                self.current = event
                continue
            if isinstance(event, Exception):
                raise event
            yield event
            yield from self._echoes()


class Live(Metered):
    """A metered backend that takes live input: an injected line is echoed after the next event."""

    def __init__(self, backend_id: str, model: str) -> None:
        super().__init__(backend_id, model)
        self.injected: list[tuple[str, str]] = []
        self._pending: list[dict[str, Any]] = []

    def inject(self, uid: str, text: str, event: dict[str, Any]) -> bool:
        self.injected.append((uid, text))
        self._pending.append(event)
        return True

    def _echoes(self) -> list[dict[str, Any]]:
        pending, self._pending = self._pending, []
        return pending


class Rig(Harness):
    """A harness whose n-th backend is a ``kind`` that starts with ``plans[n]`` (its steps, in order)."""

    def __init__(self, root: Path, kind: type[Metered], plans: list[list[Any]], **options: Any) -> None:
        self.kind = kind
        self.plans = [list(plan) for plan in plans]
        super().__init__(root, **options)

    def factory(self, backend_id: str, model: str) -> Any:
        made = self.kind(backend_id, model)
        self.backends.append(made)
        if self.plans:
            made.script.extend(self.plans.pop(0))
        return made


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Callable[..., Rig]]:
    made: list[Rig] = []

    def build(kind: type[Metered], plans: list[list[Any]] | None = None, **options: Any) -> Rig:
        made.append(Rig(tmp_path, kind, plans or [], **options))
        made[-1].orch.start("fake", "model-a")
        return made[-1]

    yield build
    for harness in made:
        harness.orch.close()


def _types(harness: Harness, session_id: str) -> list[str]:
    return [event["type"] for event in harness.store.events(session_id)]


# ------------------------------------------------------------- the one predicate


@pytest.mark.parametrize(
    ("args", "basis"),
    [
        ((None, 0, 1_000_000, None, None), None),
        ((750_000, 0, 1_000_000, None, None), "provider_context_fill"),
        ((80_000, 0, 1_000_000, 100_000, 1_000_000), "provider_compaction_bound"),
        ((80_000, 0, 500_000, 100_000, 1_000_000), None),  # a bound seen under another window says nothing
        ((150_000, 40_000, None, None, None), "absolute_token_ceiling"),
        ((130_000, 40_000, None, None, None), None),
        ((150_000, None, None, None, None), None),  # no baseline yet: nothing to measure growth from
    ],
)
def test_one_predicate_decides_the_basis(rig, args: tuple[Any, ...], basis: str | None) -> None:
    assert rig(Metered).orch._context_basis(*args) == basis


# ------------------------------------------------------------- mid-turn rotation


def test_a_mid_turn_ceiling_crossing_injects_exactly_one_rotation_request(rig) -> None:
    harness = rig(
        Live,
        [[[500, _text("a"), 800, _text("b"), 1600, _text("c"), 1700, _text("d"), 1800, _text("e"), _end(1800)]]],
        rotate_at_tokens=1000,
    )

    result = harness.orch.send("work")

    first = result["rotation"]["session"]
    events = harness.store.events(first.session_id)
    requests = [event for event in events if event["type"] == "rotation_request"]
    assert [event["payload"] for event in requests] == [{"basis": "absolute_token_ceiling", "tokens": 1600}]
    assert [event["type"] for event in events].count("user_message") == 1
    live = harness.backends[0]
    assert len(live.injected) == 1 and live.injected[0][1].startswith("Context limit reached (absolute_token_ceiling)")
    assert harness.graph_events[0]["user_text"] == "work"  # the request is never part of what was asked
    assert result["rotation_basis"] == "absolute_token_ceiling"
    assert result["rotation"]["continue"]["ok"] is True


def test_a_backend_without_live_input_injects_nothing_and_the_after_turn_rotation_applies(rig) -> None:
    harness = rig(Metered, [[[500, _text("a"), 1600, _text("b"), _end(1600)]]], rotate_at_tokens=1000)

    result = harness.orch.send("work")

    assert result["rotation_basis"] == "absolute_token_ceiling" and result["rotation"] is not None
    assert "rotation_request" not in _types(harness, result["rotation"]["session"].session_id)


def test_a_first_turn_that_starts_at_40k_and_reaches_the_ceiling_rotates(rig) -> None:
    # the baseline is the first model call's context, not the context at the end of the turn
    harness = rig(Metered, [[[40_000, _text("a"), 90_000, _text("b"), 145_000, _text("c"), _end(145_000)]]])

    result = harness.orch.send("work")

    assert result["rotation_basis"] == "absolute_token_ceiling"
    assert result["rotation"] is not None
    assert result["rotation"]["session"].context_baseline_tokens == 40_000


def test_a_provider_that_reports_no_call_context_keeps_the_after_turn_decision(rig) -> None:
    harness = rig(Metered, [[[_text("a"), _end(145_000)]]])  # Metered.current stays None

    result = harness.orch.send("work")

    assert result["rotation"] is None and result["context_tokens"] == 145_000
    assert harness.orch.session.context_baseline_tokens == 145_000


# ------------------------------------------------------------- the continue chain


def test_two_rotations_in_a_row_both_continue(rig) -> None:
    harness = rig(
        Metered,
        [
            [_compacting(), _handoff("H1")],
            [_compacting(), _handoff("H2")],
            [[_work(), _text("ok"), _END]],
        ],
    )

    harness.orch.send("hello")

    assert len(harness.backends) == 3
    for index in (1, 2):
        assert harness.backends[index].messages[0].startswith("Continue after rotation for provider_compaction")
    assert "H1" in harness.backends[1].messages[0] and "H2" in harness.backends[2].messages[0]
    assert harness.orch.session is not None and harness.orch.session.turn_count == 1


def test_a_continue_turn_without_tool_work_ends_the_chain(rig) -> None:
    harness = rig(Metered, [[_compacting(), _handoff("H1")], [_compacting(work=False), _handoff("H2")], []])

    harness.orch.send("hello")

    assert len(harness.backends) == 3
    assert harness.backends[2].messages == []


def test_the_owners_stop_ends_the_chain_at_once(rig) -> None:
    holder: list[Harness] = []

    def stopped_handoff() -> Iterator[dict[str, Any]]:
        holder[0].orch.interrupt()  # the owner presses Stop while the second handoff is written
        yield _text("H2")
        yield _END

    harness = rig(Metered, [[_compacting(), _handoff("H1")], [_compacting(), stopped_handoff()], []])
    holder.append(harness)

    harness.orch.send("hello")

    assert len(harness.backends) == 3
    assert harness.backends[2].messages == []
    assert harness.orch.send("again")["ok"] is True  # the chat is still usable


def test_an_event_capped_turn_rotates_as_turn_event_limit_and_the_successor_continues(rig, monkeypatch) -> None:
    monkeypatch.setattr(ml, "MAX_TURN_EVENTS", 2)
    harness = rig(Metered, [[[_text(str(index)) for index in range(5)]]])

    result = harness.orch.send("hello")

    rotation = result["rotation"]
    assert result["ok"] is True and result["errors"] == []
    assert result["rotation_basis"] == "turn_event_limit" and rotation["reason"] == "turn_event_limit"
    closes = [e for e in harness.store.events(rotation["session"].session_id) if e["type"] == "session_close"]
    assert [event["payload"]["reason"] for event in closes] == ["turn_event_limit"]
    assert rotation["continue"]["ok"] is True
    assert harness.backends[1].messages[0].startswith("Continue after rotation for turn_event_limit")


# ------------------------------------------------------------- money never stops a turn


def test_with_the_day_limit_reached_a_user_turn_and_a_wake_run_and_the_status_reports_it(rig) -> None:
    harness = rig(Metered, settings_reader=lambda: {"day_limit_usd": 1}, spend_day=lambda: DAY)
    budget.add_spend(harness.store.root, DAY, 5.0, 0)

    sent = harness.orch.send("hello")
    woke = harness.orch.wake({"task_id": "CARD-1", "state": "done"})

    assert sent["ok"] is True and sent["rotation"] is None
    assert woke["ok"] is True and harness.backends[0].messages[-1] == "callback: CARD-1 -> done"
    status = harness.orch.budget(harness.orch.session)
    assert (status["state"], status["day_limit_usd"], status["day_usd"]) == ("reached", 1, 5.0)
