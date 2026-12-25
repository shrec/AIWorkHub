"""NF-2026-03155: the session and day money limits of Manager Chat are enforced.

No limit set = no change of behaviour; a session limit hands over, a day limit stops,
and one Claude turn is capped by ``--max-budget-usd``.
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
from test_manager_loop_wake import _FakeClock, _parking_consumer

DAY = "2026-12-25"
BUDGET_TEXT = "ManagerLoopError: manager_day_budget_reached"


# ------------------------------------------------------------- the turn budget


def _status(**fields: Any) -> dict[str, Any]:
    return {
        "session_usd": 0.0, "session_limit_usd": None, "day_usd": 0.0, "day_limit_usd": None, **fields,
    }


@pytest.mark.parametrize(
    ("fields", "handoff", "expected"),
    [
        ({}, False, None),
        ({"day_limit_usd": 10, "day_usd": 9, "session_limit_usd": 5, "session_usd": 1}, False, 1.0),
        ({"session_limit_usd": 5, "session_usd": 4.9}, False, 1.0),  # never below 20 % of the limit
        ({"session_limit_usd": 5, "session_usd": 1}, False, 4.0),
        ({"session_limit_usd": 5, "session_usd": 1}, True, None),  # the handoff ignores the session
        ({"day_limit_usd": 10, "day_usd": 9.5, "session_limit_usd": 5}, True, 0.5),
        ({"day_limit_usd": 10, "day_usd": 12}, False, 0.0),
    ],
)
def test_the_turn_budget_is_the_smaller_of_the_day_and_the_session_allowance(
    fields: dict[str, Any], handoff: bool, expected: float | None
) -> None:
    got = budget.turn_budget_usd(_status(**fields), handoff=handoff)
    if expected is None:
        assert got is None
    else:
        assert got == pytest.approx(expected)


def test_reached_means_at_or_over_a_limit_that_is_set() -> None:
    assert not budget.day_reached(_status(day_usd=99)) and not budget.session_reached(_status(session_usd=99))
    assert budget.day_reached(_status(day_limit_usd=1, day_usd=1))
    assert not budget.day_reached(_status(day_limit_usd=1, day_usd=0.99))
    assert budget.session_reached(_status(session_limit_usd=1, session_usd=1.02))


# ------------------------------------------------------------------- backends


STOP = {
    "type": "result", "subtype": "error_max_budget_usd", "is_error": True,
    "errors": ["Reached maximum budget ($1.00)"],
    "usage": {"input_tokens": 3, "output_tokens": 2}, "total_cost_usd": 1.02,
}


def test_the_flag_is_claude_only_two_decimals_at_least_a_cent_and_for_one_turn(tmp_path: Path) -> None:
    fake = FakeCli(tmp_path, [[{"type": "result", "usage": {}}]])
    cli = backend(fake)
    cli.turn_budget_usd = 1.0
    drain(cli.send("one"))
    cli.turn_budget_usd = 0.004
    drain(cli.send("two"))
    drain(cli.send("three"))
    assert fake.argv_calls[0][-2:] == ["--max-budget-usd", "1.00"]
    assert fake.argv_calls[1][-2:] == ["--max-budget-usd", "0.01"]
    assert "--max-budget-usd" not in fake.argv_calls[2]
    for other in ("codex_cli", "opencode_cli"):
        fake = FakeCli(tmp_path, [[]])
        cli = backend(fake, backend_id=other)
        cli.turn_budget_usd = 1.0
        drain(cli.send("x"))
        assert "--max-budget-usd" not in fake.argv_calls[0]


def test_a_budget_stop_with_exit_code_1_is_one_delivered_turn_end(tmp_path: Path) -> None:
    fake = FakeCli(tmp_path, [[STOP]], exit_code=1)
    cli = backend(fake)
    events = drain(cli.send("work"))
    assert [event["type"] for event in events] == ["turn_end"]
    payload = events[0]["payload"]
    assert payload["stopped"] == "budget"
    assert payload["usage"]["cost_usd"] == pytest.approx(1.02) and payload["usage"]["output"] == 2
    assert cli._cost_total == 1.02  # the next turn's difference starts from it


@pytest.mark.parametrize("subtype", ["error_during_execution", "error_max_turns"])
def test_every_other_error_subtype_is_still_a_provider_error(tmp_path: Path, subtype: str) -> None:
    result = {**STOP, "subtype": subtype, "errors": ["boom"]}
    events = drain(backend(FakeCli(tmp_path, [[result]], exit_code=1)).send("work"))
    assert events and events[-1]["type"] == "error"
    assert not any(event["payload"].get("stopped") for event in events if event["type"] == "turn_end")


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


def test_without_a_limit_nothing_is_capped_refused_or_rotated(limits) -> None:
    harness = limits({0: [_cost(500.0)]})
    harness.orch.start("fake", "model-a")
    result = harness.orch.send("work")
    assert result["ok"] and result["rotation"] is None
    assert harness.backends[0].turn_budget_usd is None


def test_a_session_limit_hands_over_and_the_successor_gets_its_one_continue_turn(limits) -> None:
    harness = limits({0: [_cost(1.02), _handoff()]}, session_limit_usd=1)
    harness.orch.start("fake", "model-a")
    result = harness.orch.send("work")

    rotation = result["rotation"]
    assert result["rotation_basis"] == "session_budget"
    assert _closing_reasons(harness, rotation["session"]) == ["session_budget"]
    assert rotation["mechanical"] is False and rotation["continue"]["ok"] is True
    assert harness.backends[1].messages[0].startswith("Continue after rotation for session_budget")
    assert harness.backends[0].turn_budget_usd is None  # the handoff exchange answers to the day only


def test_a_continue_turn_over_the_limit_opens_its_successor_without_another_continue(limits) -> None:
    harness = limits({0: [_cost(1.02), _handoff()], 1: [_cost(1.02), _handoff()]}, session_limit_usd=1)
    harness.orch.start("fake", "model-a")
    rotation = harness.orch.send("work")["rotation"]

    nested = rotation["continue"]["rotation"]
    assert _closing_reasons(harness, nested["session"]) == ["session_budget"]
    assert nested["continue"] == {"ok": False, "skipped": "nested_rotation"}
    assert nested["successor"] is not None and len(harness.backends) == 3


def test_a_turn_gets_the_budget_of_its_remainder(limits) -> None:
    harness = limits({0: [_cost(4.0)]}, session_limit_usd=5, day_limit_usd=100)
    harness.orch.start("fake", "model-a")
    harness.orch.send("one")
    assert harness.backends[0].turn_budget_usd == pytest.approx(5.0)
    harness.orch.send("two")
    assert harness.backends[0].turn_budget_usd == pytest.approx(1.0)


def test_a_reached_day_limit_refuses_before_recording_or_sending(limits) -> None:
    harness = limits(day_limit_usd=1, session_limit_usd=1)
    harness.orch.start("fake", "model-a")
    budget.add_spend(harness.store.root, DAY, 1.0, 0)
    session = harness.orch.session

    with pytest.raises(ml.ManagerLoopError, match="manager_day_budget_reached"):
        harness.orch.send("hello", images=("a.png",))
    assert harness.backends[0].messages == [] and harness.backends[0].images == ()
    assert not [e for e in harness.store.events(session.session_id) if e["type"] == "user_message"]
    assert harness.orch.session.turn_count == 0
    assert harness.orch.day_budget_reached() is True


def test_a_rotate_under_a_reached_day_limit_is_mechanical_without_a_model_call(limits) -> None:
    harness = limits({0: [_handoff()]}, day_limit_usd=1)
    harness.orch.start("fake", "model-a")
    budget.add_spend(harness.store.root, DAY, 1.5, 0)
    rotation = harness.orch.rotate("operator_request")

    assert rotation["mechanical"] is True
    assert harness.backends[0].messages == []
    assert "day_budget" in rotation["handoff"]


def test_a_day_limit_reached_by_the_turn_does_not_rotate_for_the_session(limits) -> None:
    harness = limits({0: [_cost(1.02)]}, session_limit_usd=1, day_limit_usd=1)
    harness.orch.start("fake", "model-a")
    result = harness.orch.send("work")
    assert result["ok"] and result["rotation"] is None
    with pytest.raises(ml.ManagerLoopError, match="manager_day_budget_reached"):
        harness.orch.send("again")


def test_a_raised_day_limit_works_on_the_next_send_without_a_restart(limits) -> None:
    harness = limits(day_limit_usd=1)
    harness.orch.start("fake", "model-a")
    budget.add_spend(harness.store.root, DAY, 1.0, 0)
    with pytest.raises(ml.ManagerLoopError):
        harness.orch.send("blocked")
    limits.settings["day_limit_usd"] = 50
    assert harness.orch.send("now")["reply"] == "ack: now"


# ------------------------------------------------------------- wake and service


def test_a_budget_park_waits_300_seconds_keeps_the_wake_and_never_counts_as_failed() -> None:
    assert wake.classify_failure([BUDGET_TEXT, "rate limit"]) == wake.PARKED_BUDGET  # checked first
    clock = _FakeClock(0.0)
    consumer, dispatch, ack_calls = _parking_consumer(["A"], clock)
    consumer.start()
    try:
        assert dispatch.wait_calls(1)
        dispatch.dones[0](False, [BUDGET_TEXT])
        status = consumer.status()
        assert (status["parked_reason"], status["failed_turns"], status["queued"]) == ("budget", 0, 1)
        assert status["retry_in_seconds"] == 300.0 and ack_calls == []

        clock.value += 300.0  # the next local day, or a raised limit, is found by the retry
        assert dispatch.wait_calls(2)
        dispatch.dones[1](False, [BUDGET_TEXT])
        assert consumer.status()["failed_turns"] == 0 and consumer.resume() is True
        assert dispatch.wait_calls(3)
        dispatch.dones[2](True)
        assert ack_calls == [("b1", "l1")]
        assert consumer.status()["parked_reason"] is None
    finally:
        consumer.stop()


def test_the_budget_is_not_a_provider_failure() -> None:
    assert svc._provider_failure({"ok": False, "errors": [BUDGET_TEXT]}) is None
    assert svc._provider_failure({"ok": False, "errors": ["usage limit"]}) == "provider_limit"


def test_a_direct_send_is_answered_at_once_before_images_or_dispatch(monkeypatch: Any) -> None:
    reached = SimpleNamespace(orchestrator=SimpleNamespace(day_budget_reached=lambda: True))
    monkeypatch.setattr(svc, "_entry_or_error", lambda repo: (reached, None))

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a refused send reached storage or dispatch")

    monkeypatch.setattr(svc, "_store_images", forbidden)
    monkeypatch.setattr(svc, "_dispatch_turn", forbidden)
    answer = svc.send("repo", "hi", images=[{"name": "a.png", "data": "AAAA"}])
    assert answer == {"ok": False, "error": "manager_day_budget_reached"}


def test_a_queued_message_refused_by_the_day_limit_is_recorded_with_its_text() -> None:
    recorded: list[dict[str, Any]] = []
    entry = SimpleNamespace(orchestrator=SimpleNamespace(session=None, record_error=recorded.append))

    def refused(_orchestrator: Any) -> dict[str, Any]:
        raise ml.ManagerLoopError("manager_day_budget_reached")

    delivered, errors = svc._run_turn(entry, refused, record_last_turn=False, queued_text="owner words")
    assert delivered is False and errors == [BUDGET_TEXT]
    assert recorded == [{"source": "send_queue", "error": BUDGET_TEXT, "text": "owner words"}]


def test_the_wake_marker_is_the_one_refusal_text_the_orchestrator_raises() -> None:
    assert wake._BUDGET_MARKER is budget.DAY_BUDGET_ERROR
