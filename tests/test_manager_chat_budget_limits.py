"""NF-2026-03188: the money limits of Manager Chat rotate the session and never stop a turn.

The session limit hands the work over; the day limit is only reported.  Whatever the
spend, a user turn, a wake and a handoff all run.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import manager_chat_budget as budget
from aiworkhub import manager_loop as ml
from aiworkhub import manager_loop_service as svc
from aiworkhub import manager_loop_wake as wake
from test_manager_loop import Harness
from test_manager_loop_backends import FakeCli, backend, drain

DAY = "2026-12-25"


# ------------------------------------------------------------------ the helpers


def _status(**fields: Any) -> dict[str, Any]:
    return {
        "session_usd": 0.0, "session_limit_usd": None, "day_usd": 0.0, "day_limit_usd": None, **fields,
    }


def test_the_session_is_reached_at_or_over_a_limit_that_is_set() -> None:
    assert not budget.session_reached(_status(session_usd=99))
    assert budget.session_reached(_status(session_limit_usd=1, session_usd=1.02))
    assert not budget.session_reached(_status(session_limit_usd=1, session_usd=0.99))
    assert not hasattr(budget, "day_reached")


# ------------------------------------------------------------------- backends

STOP = {
    "type": "result", "subtype": "error_max_budget_usd", "is_error": True,
    "errors": ["Reached maximum budget ($1.00)"],
    "usage": {"input_tokens": 3, "output_tokens": 2}, "total_cost_usd": 1.02,
}


@pytest.mark.parametrize("subtype", ["error_max_budget_usd", "error_during_execution", "error_max_turns"])
def test_a_provider_error_subtype_is_a_provider_error_and_never_a_stop(tmp_path: Path, subtype: str) -> None:
    result = {**STOP, "subtype": subtype, "errors": ["boom"]}
    events = drain(backend(FakeCli(tmp_path, [[result]], exit_code=1)).send("work"))
    assert events and events[-1]["type"] == "error"
    assert not any(event["payload"].get("stopped") for event in events if event["type"] == "turn_end")


def test_no_turn_is_given_a_money_cap(tmp_path: Path) -> None:
    fake = FakeCli(tmp_path, [[{"type": "result", "usage": {}}]])
    drain(backend(fake).send("one"))
    assert not any("budget" in part for part in fake.argv_calls[0])


# ---------------------------------------------------------------- orchestrator


def _cost(value: float) -> list[dict[str, Any]]:
    return [
        {"type": "assistant_text", "payload": {"text": "done"}},
        {"type": "turn_end", "payload": {"usage": {"input": 3, "output": 1, "cost_usd": value}}},
    ]


def _handoff() -> list[dict[str, Any]]:
    return [
        {"type": "assistant_text", "payload": {"text": "HANDOFF"}},
        {"type": "turn_end", "payload": {}},
    ]


class _Scripted(Harness):
    """A harness whose n-th backend starts with ``scripts[n]`` (a successor needs one before it exists)."""

    def __init__(self, root: Path, scripts: dict[int, list[Any]], **options: Any) -> None:
        self.scripts = scripts
        super().__init__(root, spend_day=lambda: DAY, **options)

    def factory(self, backend_id: str, model: str) -> Any:
        made = super().factory(backend_id, model)
        made.script.extend(self.scripts.get(len(self.backends) - 1, []))
        return made


@pytest.fixture
def limits(tmp_path: Path):
    """A harness factory sharing one mutable settings dict, so a test can raise a limit mid-run."""
    settings: dict[str, Any] = {}
    made: list[Harness] = []

    def build(scripts: dict[int, list[Any]] | None = None, **values: Any) -> Harness:
        settings.update(values)
        made.append(_Scripted(tmp_path, scripts or {}, settings_reader=lambda: dict(settings)))
        return made[-1]

    build.settings = settings  # type: ignore[attr-defined]
    yield build
    for harness in made:
        harness.orch.close()


def _closing_reasons(harness: Harness, session: Any) -> list[str]:
    return [
        event["payload"]["reason"] for event in harness.store.events(session.session_id)
        if event["type"] == "session_close"
    ]


def test_without_a_limit_nothing_is_rotated(limits) -> None:
    harness = limits({0: [_cost(500.0)]})
    harness.orch.start("fake", "model-a")
    result = harness.orch.send("work")
    assert result["ok"] and result["rotation"] is None


def test_a_session_limit_hands_over_and_the_successor_gets_its_continue_turn(limits) -> None:
    harness = limits({0: [_cost(1.02), _handoff()]}, session_limit_usd=1)
    harness.orch.start("fake", "model-a")
    result = harness.orch.send("work")

    rotation = result["rotation"]
    assert result["rotation_basis"] == "session_budget"
    assert _closing_reasons(harness, rotation["session"]) == ["session_budget"]
    assert rotation["mechanical"] is False and rotation["continue"]["ok"] is True
    assert harness.backends[1].messages[0].startswith("Continue after rotation for session_budget")


def test_a_continue_turn_over_the_limit_opens_its_successor(limits) -> None:
    harness = limits({0: [_cost(1.02), _handoff()], 1: [_cost(1.02), _handoff()]}, session_limit_usd=1)
    harness.orch.start("fake", "model-a")
    rotation = harness.orch.send("work")["rotation"]

    nested = rotation["continue"]["rotation"]
    assert _closing_reasons(harness, nested["session"]) == ["session_budget"]
    assert nested["successor"] is not None and len(harness.backends) == 3


def test_a_reached_day_limit_still_runs_the_user_turn_and_is_reported(limits) -> None:
    harness = limits(day_limit_usd=1, session_limit_usd=1)
    harness.orch.start("fake", "model-a")
    budget.add_spend(harness.store.root, DAY, 1.0, 0)
    session = harness.orch.session

    result = harness.orch.send("hello")
    assert result["ok"] and result["reply"] == "ack: hello"
    assert harness.backends[0].messages == ["hello"]
    assert [e for e in harness.store.events(session.session_id) if e["type"] == "user_message"]
    status = harness.orch.budget(session)
    assert status["day_limit_usd"] == 1 and status["day_usd"] >= status["day_limit_usd"]


def test_a_rotate_under_a_reached_day_limit_asks_the_model_for_its_handoff(limits) -> None:
    harness = limits({0: [_handoff()]}, day_limit_usd=1)
    harness.orch.start("fake", "model-a")
    budget.add_spend(harness.store.root, DAY, 1.5, 0)
    rotation = harness.orch.rotate("operator_request")

    assert rotation["mechanical"] is False
    assert harness.backends[0].messages
    assert "HANDOFF" in rotation["handoff"]


def test_the_session_limit_still_rotates_when_the_day_limit_is_reached(limits) -> None:
    harness = limits({0: [_cost(1.02), _handoff()]}, session_limit_usd=1, day_limit_usd=1)
    harness.orch.start("fake", "model-a")
    result = harness.orch.send("work")
    assert result["ok"] and result["rotation_basis"] == "session_budget"
    assert harness.orch.send("again")["ok"] is True


# ------------------------------------------------------------- wake and service


def test_a_day_limit_text_is_a_generic_failure_to_the_wake_and_the_service() -> None:
    assert wake.classify_failure(["ManagerLoopError: manager_day_budget_reached"]) is None
    assert wake.classify_failure(["rate limit"]) == wake.PARKED_PROVIDER_LIMIT
    assert not hasattr(wake, "PARKED_BUDGET")
    assert svc._provider_failure({"ok": False, "errors": ["usage limit"]}) == "provider_limit"
    assert svc._provider_failure({"ok": False, "errors": ["boom"]}) is None


def test_a_queued_message_that_fails_is_recorded_with_its_text() -> None:
    recorded: list[dict[str, Any]] = []
    entry = SimpleNamespace(orchestrator=SimpleNamespace(session=None, record_error=recorded.append))

    def failed(_orchestrator: Any) -> dict[str, Any]:
        raise ml.ManagerLoopError("boom")

    delivered, errors = svc._run_turn(entry, failed, record_last_turn=False, queued_text="owner words")
    assert delivered is False and errors == ["ManagerLoopError: boom"]
    assert recorded == [{"source": "send_queue", "error": "ManagerLoopError: boom", "text": "owner words"}]
