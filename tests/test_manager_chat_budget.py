"""NF-2026-03154: measuring what manager chat turns, sessions and days cost.

Nothing here refuses, stops or rotates by money; the tests pin the per-turn cost
of each provider, the session and day ledgers, and the chat settings file.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import manager_chat_budget as budget
from aiworkhub import manager_loop as ml
from aiworkhub import manager_loop_backends as mlb
from aiworkhub import manager_loop_service as svc
from test_manager_loop import _COMPACTED, Harness


# ---------------------------------------------------------------- backends


def _claude_result(total: Any) -> dict[str, Any]:
    return {
        "type": "result",
        "usage": {"input_tokens": 3, "output_tokens": 2},
        "total_cost_usd": total,
    }


def _claude_cost(total: Any, before: float = 0.0) -> tuple[Any, mlb.TurnContext]:
    context = mlb.TurnContext(cost_before=before)
    (end,) = mlb.translate("claude_cli", _claude_result(total), context)
    return end["payload"]["usage"]["cost_usd"], context


def test_claude_cost_is_the_difference_of_the_cumulative_total() -> None:
    first, context = _claude_cost(0.20)
    assert first == pytest.approx(0.20) and context.cost_total == 0.20
    second, context = _claude_cost(0.35, before=0.20)
    assert second == pytest.approx(0.15) and context.cost_total == 0.35
    third, _ = _claude_cost(0.05, before=0.35)  # a total below the last one is a new conversation
    assert third == 0.05


@pytest.mark.parametrize("total", [0, 0.0, None, "0.3", True, float("nan"), float("inf"), -1.0])
def test_an_unreported_or_invalid_claude_total_is_not_a_cost(total: Any) -> None:
    cost, context = _claude_cost(total, before=0.2)
    assert cost is None and context.cost_total is None


def test_a_provisional_zero_result_does_not_change_the_difference() -> None:
    context = mlb.TurnContext(cost_before=0.20)
    mlb.translate("claude_cli", _claude_result(0), context)  # provisional, all zero
    (end,) = mlb.translate("claude_cli", _claude_result(0.35), context)
    assert end["payload"]["usage"]["cost_usd"] == pytest.approx(0.15)
    assert context.cost_before == 0.20


def _backend_with_total(total: float) -> mlb.CliManagerBackend:
    backend = object.__new__(mlb.CliManagerBackend)  # only the cost state is under test
    backend._cost_total = total
    return backend


def test_the_turn_costs_sum_to_the_last_total_and_a_new_backend_starts_at_zero() -> None:
    backend = _backend_with_total(0.0)
    charged = 0.0
    for total, ends_cleanly in ((0.20, True), (0.35, False), (0.50, True)):
        context = mlb.TurnContext(cost_before=backend._cost_total)
        (end,) = mlb.translate("claude_cli", _claude_result(total), context)
        if ends_cleanly:  # an error turn leaves its cost to the next difference
            backend._commit_cost(context)
            charged += end["payload"]["usage"]["cost_usd"]
    assert charged == pytest.approx(0.50)
    assert backend._cost_total == 0.50
    assert _backend_with_total(0.0)._cost_total == 0.0


def _opencode_steps(costs: list[Any]) -> list[dict[str, Any]]:
    context = mlb.TurnContext()
    for cost in costs:
        part = {"type": "step-finish", "tokens": {"input": 5, "output": 1, "cache": {"read": 0, "write": 0}}}
        if cost is not None:
            part["cost"] = cost
        mlb.translate("opencode_cli", {"type": "step_finish", "part": part}, context)
    return mlb.flush("opencode_cli", context)


def test_opencode_cost_is_the_sum_of_its_step_costs() -> None:
    (end,) = _opencode_steps([0.016392, 0.004686, 0.004604])
    assert end["payload"]["usage"]["cost_usd"] == 0.016392 + 0.004686 + 0.004604
    assert end["payload"]["usage"]["cost_usd"] == 0.025682


@pytest.mark.parametrize("costs", [[None, None], [True], ["0.1"], [float("nan")]])
def test_opencode_without_a_numeric_step_cost_has_none(costs: list[Any]) -> None:
    (end,) = _opencode_steps(costs)
    assert end["payload"]["usage"]["cost_usd"] is None


def test_codex_has_no_cost() -> None:
    event = {"type": "turn.completed", "usage": {"input_tokens": 9, "output_tokens": 1}}
    (end,) = mlb.translate("codex_cli", event, mlb.TurnContext())
    assert end["payload"]["usage"]["cost_usd"] is None


# ---------------------------------------------------------------- settings


def _write_settings(root: Path, payload: Any, raw: bool = False) -> None:
    path = root.joinpath(*budget.SETTING_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload if raw else json.dumps(payload), encoding="utf-8")


NO_SETTINGS = {"session_limit_usd": None, "day_limit_usd": None, "rotate_at_tokens": None}


def test_settings_default_to_none_without_a_file(tmp_path: Path) -> None:
    assert budget.read_settings(tmp_path) == NO_SETTINGS
    assert budget.read_settings(None) == NO_SETTINGS


def test_valid_settings_are_read_and_one_invalid_key_keeps_the_others(tmp_path: Path) -> None:
    _write_settings(tmp_path, {
        "schema_id": budget.SETTING_SCHEMA_ID,
        "session_limit_usd": 5.5, "day_limit_usd": 0.5, "rotate_at_tokens": 50000,
    })
    assert budget.read_settings(tmp_path) == {
        "session_limit_usd": 5.5, "day_limit_usd": None, "rotate_at_tokens": 50000,
    }


@pytest.mark.parametrize("value", [0, 20000, 1_000_000])
def test_rotate_at_tokens_accepts_zero_and_the_documented_range(tmp_path: Path, value: int) -> None:
    _write_settings(tmp_path, {"schema_id": budget.SETTING_SCHEMA_ID, "rotate_at_tokens": value})
    assert budget.read_settings(tmp_path)["rotate_at_tokens"] == value


@pytest.mark.parametrize("value", [1, 19999, 1_000_001, -5, 50000.5, True, "50000", None])
def test_rotate_at_tokens_rejects_everything_else(tmp_path: Path, value: Any) -> None:
    _write_settings(tmp_path, {"schema_id": budget.SETTING_SCHEMA_ID, "rotate_at_tokens": value})
    assert budget.read_settings(tmp_path)["rotate_at_tokens"] is None


@pytest.mark.parametrize("value", [1, 100000, 2.5])
def test_limits_accept_the_documented_range(tmp_path: Path, value: float) -> None:
    _write_settings(tmp_path, {"schema_id": budget.SETTING_SCHEMA_ID, "day_limit_usd": value})
    assert budget.read_settings(tmp_path)["day_limit_usd"] == value


@pytest.mark.parametrize("value", [0, 0.99, 100001, -1, True, "5", None])
def test_limits_reject_everything_else(tmp_path: Path, value: Any) -> None:
    _write_settings(tmp_path, {"schema_id": budget.SETTING_SCHEMA_ID, "session_limit_usd": value})
    assert budget.read_settings(tmp_path)["session_limit_usd"] is None


@pytest.mark.parametrize(
    "raw",
    ["{not json", "[]", '{"schema_id": "other", "day_limit_usd": 5}', '{"day_limit_usd": 5}', "\xff"],
)
def test_a_corrupt_or_foreign_settings_file_reads_as_none(tmp_path: Path, raw: str) -> None:
    _write_settings(tmp_path, raw, raw=True)
    assert budget.read_settings(tmp_path) == NO_SETTINGS


def test_an_oversized_settings_file_reads_as_none(tmp_path: Path) -> None:
    _write_settings(tmp_path, {
        "schema_id": budget.SETTING_SCHEMA_ID, "day_limit_usd": 5, "pad": "x" * budget.SETTING_MAX_BYTES,
    })
    assert budget.read_settings(tmp_path) == NO_SETTINGS


# ---------------------------------------------------------------- spend + status


def test_spend_adds_per_day_and_keeps_the_newest_400(tmp_path: Path) -> None:
    budget.add_spend(tmp_path, "2026-12-24", 0.25, 1)
    budget.add_spend(tmp_path, "2026-12-24", 0.5, 0)
    assert budget.read_spend(tmp_path) == {"2026-12-24": {"usd": 0.75, "unpriced_turns": 1}}
    for ordinal in range(450):  # 450 distinct days, all older than the first one
        budget.add_spend(tmp_path, (date(2000, 1, 1) + timedelta(days=ordinal)).isoformat(), 1.0, 0)
    days = budget.read_spend(tmp_path)
    assert len(days) <= budget.SPEND_KEEP_DAYS
    assert "2026-12-24" in days  # the newest day survives the cut


def test_a_corrupt_spend_file_starts_empty_and_is_replaced(tmp_path: Path) -> None:
    (tmp_path / budget.SPEND_FILENAME).write_text("{broken", encoding="utf-8")
    assert budget.read_spend(tmp_path) == {}
    budget.add_spend(tmp_path, "2026-12-25", 1.5, 0)
    assert budget.read_spend(tmp_path) == {"2026-12-25": {"usd": 1.5, "unpriced_turns": 0}}


def test_bad_days_in_the_spend_file_are_dropped(tmp_path: Path) -> None:
    (tmp_path / budget.SPEND_FILENAME).write_text(json.dumps({"days": {
        "2026-12-25": {"usd": 2.0, "unpriced_turns": 1},
        "yesterday": {"usd": 1.0, "unpriced_turns": 0},
        "2026-12-24": {"usd": -1.0, "unpriced_turns": 0},
        "2026-12-23": {"usd": 1.0, "unpriced_turns": True},
    }}), encoding="utf-8")
    assert budget.read_spend(tmp_path) == {"2026-12-25": {"usd": 2.0, "unpriced_turns": 1}}


def test_budget_status_has_exactly_the_listed_keys_and_sums_the_month(tmp_path: Path) -> None:
    budget.add_spend(tmp_path, "2026-12-01", 1.0, 0)
    budget.add_spend(tmp_path, "2026-12-25", 2.0, 3)
    budget.add_spend(tmp_path, "2026-11-30", 9.0, 0)
    status = budget.budget_status(
        session_usd=0.5, session_unpriced_turns=2, last_turn_usd=0.1, store_root=tmp_path,
        settings={}, rotate_at_tokens=50000, today="2026-12-25",
    )
    assert tuple(status) == budget.BUDGET_KEYS and len(status) == 11
    assert status["day"] == "2026-12-25"
    assert (status["day_usd"], status["day_unpriced_turns"], status["month_usd"]) == (2.0, 3, 3.0)
    assert status["rotate_at_tokens"] == 50000 and status["state"] == "ok"


@pytest.mark.parametrize(
    ("used", "state"), [(0.0, "ok"), (79.0, "ok"), (80.0, "warn"), (99.99, "warn"), (100.0, "reached"), (150.0, "reached")]
)
def test_state_follows_the_session_limit(used: float, state: str) -> None:
    status = budget.budget_status(session_usd=used, settings={"session_limit_usd": 100})
    assert status["state"] == state


def test_state_follows_the_day_limit_and_the_worse_one_wins(tmp_path: Path) -> None:
    budget.add_spend(tmp_path, "2026-12-25", 8.0, 0)
    status = budget.budget_status(store_root=tmp_path, settings={"day_limit_usd": 10}, today="2026-12-25")
    assert status["state"] == "warn"
    both = budget.budget_status(
        session_usd=10, store_root=tmp_path, today="2026-12-25",
        settings={"day_limit_usd": 10, "session_limit_usd": 10},
    )
    assert both["state"] == "reached"


def test_the_eighty_percent_edge_is_exact_for_awkward_limits() -> None:
    assert budget.budget_status(session_usd=2.4, settings={"session_limit_usd": 3})["state"] == "warn"


def test_the_service_budget_falls_back_when_the_orchestrator_fails() -> None:
    fallback = svc._budget_status(object(), None)
    assert tuple(fallback) == budget.BUDGET_KEYS and fallback["state"] == "ok"


# ---------------------------------------------------------------- orchestrator


def _turn(cost: Any = "absent", **usage: Any) -> list[dict[str, Any]]:
    fields: dict[str, Any] = {"input": 3, "output": 1, **usage}
    if cost != "absent":
        fields["cost_usd"] = cost
    return [
        {"type": "assistant_text", "payload": {"text": "done"}},
        {"type": "turn_end", "payload": {"usage": fields}},
    ]


@pytest.fixture
def harness_factory(tmp_path: Path):
    made: list[Harness] = []

    def build(**options: Any) -> Harness:
        made.append(Harness(tmp_path, **options))
        return made[-1]

    yield build
    for harness in made:
        harness.orch.close()


def _day_spend(harness: Harness) -> dict[str, dict[str, Any]]:
    return budget.read_spend(harness.store.root)


def test_turns_are_charged_to_the_session_and_the_day(harness_factory) -> None:
    harness = harness_factory(spend_day=lambda: "2026-12-25")
    harness.orch.start("fake", "model-a")
    harness.backends[0].script.extend([_turn(0.20), _turn(0.15)])
    harness.orch.send("one")
    harness.orch.send("two")

    session = harness.orch.session
    assert session is not None
    assert session.cost_usd == pytest.approx(0.35) and session.unpriced_turns == 0
    assert session.last_turn_usd == 0.15
    assert _day_spend(harness)["2026-12-25"]["usd"] == pytest.approx(0.35)
    saved = harness.store.sessions()[0]  # the record survives a restart of the service
    assert (saved.cost_usd, saved.unpriced_turns, saved.last_turn_usd) == (
        session.cost_usd, 0, 0.15,
    )


def test_an_unpriced_turn_counts_and_a_turn_without_usage_counts_nothing(harness_factory) -> None:
    harness = harness_factory(spend_day=lambda: "2026-12-25")
    harness.orch.start("fake", "model-a")
    harness.backends[0].script.extend([
        _turn(0.25),
        _turn(None),  # codex: usage but no cost
        [{"type": "assistant_text", "payload": {"text": "x"}}, {"type": "turn_end", "payload": {}}],
    ])
    for text in ("a", "b", "c"):
        harness.orch.send(text)

    session = harness.orch.session
    assert session is not None
    assert (session.cost_usd, session.unpriced_turns, session.last_turn_usd) == (0.25, 1, None)
    assert _day_spend(harness)["2026-12-25"] == {"usd": 0.25, "unpriced_turns": 1}
    status = harness.orch.budget(session)
    assert status["session_usd"] == 0.25 and status["session_unpriced_turns"] == 1


def test_a_turn_after_local_midnight_goes_to_the_new_date(harness_factory) -> None:
    today = ["2026-12-24"]
    harness = harness_factory(spend_day=lambda: today[0])
    harness.orch.start("fake", "model-a")
    harness.backends[0].script.extend([_turn(1.0), _turn(2.0)])
    harness.orch.send("before midnight")
    today[0] = "2026-12-25"
    harness.orch.send("after midnight")

    assert _day_spend(harness) == {
        "2026-12-24": {"usd": 1.0, "unpriced_turns": 0},
        "2026-12-25": {"usd": 2.0, "unpriced_turns": 0},
    }
    assert harness.orch.budget(harness.orch.session)["day_usd"] == 2.0


def test_spend_survives_pruning_and_is_not_a_session_record(harness_factory) -> None:
    harness = harness_factory(spend_day=lambda: "2026-12-25")
    harness.orch.start("fake", "model-a")
    harness.backends[0].script.append(_turn(0.5))
    harness.orch.send("one")
    assert (harness.store.root / budget.SPEND_FILENAME).is_file()

    harness.store.keep_closed = 1
    assert harness.store.prune() == []
    assert [item.session_id for item in harness.store.sessions()] == [harness.orch.session.session_id]
    harness.store.delete_session(harness.orch.session.session_id)
    assert _day_spend(harness)["2026-12-25"]["usd"] == 0.5


def test_a_rotation_charges_the_handoff_to_the_closed_session(harness_factory) -> None:
    harness = harness_factory(spend_day=lambda: "2026-12-25")
    harness.orch.start("fake", "model-a")
    harness.backends[0].script.append([_COMPACTED, *_turn(0.10)])
    harness.backends[0].script.append([
        {"type": "assistant_text", "payload": {"text": "HANDOFF"}},
        {"type": "turn_end", "payload": {"usage": {"input": 1, "cost_usd": 0.05}}},
    ])
    rotation = harness.orch.send("hello")["rotation"]

    assert rotation["session"].cost_usd == pytest.approx(0.15)
    assert rotation["successor"].cost_usd == 0.0 and rotation["successor"].unpriced_turns == 0
    assert _day_spend(harness)["2026-12-25"]["usd"] == pytest.approx(0.15)


def test_a_failing_spend_write_is_an_error_event_and_never_fails_the_turn(harness_factory) -> None:
    harness = harness_factory(spend_day=lambda: "2026-12-25")
    harness.orch.start("fake", "model-a")
    (harness.store.root / budget.SPEND_FILENAME).mkdir(parents=True)  # a directory cannot be replaced by a file
    harness.backends[0].script.append(_turn(0.5))
    result = harness.orch.send("one")

    assert result["reply"] == "done" and result["turn"] == 1
    assert any(
        event["type"] == "error" and event["payload"]["source"] == "spend_write"
        for event in result["events"]
    )
    assert harness.orch.session.cost_usd == 0.5  # the session record still carries the cost


def test_an_old_session_record_loads_with_the_defaults(harness_factory) -> None:
    harness = harness_factory()
    payload = harness.orch.start("fake", "model-a").to_json()
    for key in ("cost_usd", "unpriced_turns", "last_turn_usd"):
        del payload[key]
    loaded = ml.ManagerSession.from_json(payload)
    assert (loaded.cost_usd, loaded.unpriced_turns, loaded.last_turn_usd) == (0.0, 0, None)


def test_budget_without_a_session_is_zero_and_none(harness_factory) -> None:
    status = harness_factory(spend_day=lambda: "2026-12-25").orch.budget(None)
    assert tuple(status) == budget.BUDGET_KEYS
    assert (status["session_usd"], status["session_unpriced_turns"], status["last_turn_usd"]) == (0.0, 0, None)
    assert status["state"] == "ok" and status["session_limit_usd"] is None


@pytest.mark.parametrize(
    ("setting", "expected"),
    [({"rotate_at_tokens": 50000}, 50000), ({"rotate_at_tokens": 0}, 0)]
    + [({"rotate_at_tokens": bad}, 100000) for bad in (None, 5, True, "x", 2_000_000)]
    + [({}, 100000)],
)
def test_the_settings_rotate_at_tokens_wins_only_when_valid(harness_factory, setting, expected) -> None:
    harness = harness_factory(rotate_at_tokens=100000, settings_reader=lambda: setting)
    assert harness.orch.effective_rotate_at_tokens() == expected
    assert harness.orch.budget(None)["rotate_at_tokens"] == expected


def test_a_failing_settings_reader_keeps_the_constructor_value(harness_factory) -> None:
    def broken() -> dict[str, Any]:
        raise OSError("unreadable")

    harness = harness_factory(rotate_at_tokens=100000, settings_reader=broken)
    assert harness.orch.effective_rotate_at_tokens() == 100000
    assert harness.orch.budget(None)["state"] == "ok"


def test_the_ceiling_changes_on_the_next_turn_without_a_restart(harness_factory) -> None:
    setting: dict[str, Any] = {}
    harness = harness_factory(rotate_at_tokens=100000, settings_reader=lambda: setting)
    harness.orch.start("fake", "model-a")
    window = {"context_window": 1_000_000}
    harness.backends[0].script.extend([
        _turn(None, context_fill=0.05, **window),  # baseline 50000 tokens
        _turn(None, context_fill=0.15, **window),  # +100000: the default ceiling would rotate here
        _turn(None, context_fill=0.20, **window),
    ])
    harness.orch.send("one")
    setting["rotate_at_tokens"] = 0  # off
    assert harness.orch.send("two")["rotation"] is None
    setting.clear()  # not set: the constructor value is back
    result = harness.orch.send("three")
    assert result["rotation"] is not None and result["rotation_basis"] == "absolute_token_ceiling"


def test_the_ceiling_can_be_lowered_by_the_settings_file(harness_factory) -> None:
    harness = harness_factory(rotate_at_tokens=100000, settings_reader=lambda: {"rotate_at_tokens": 20000})
    harness.orch.start("fake", "model-a")
    window = {"context_window": 1_000_000}
    harness.backends[0].script.extend([_turn(None, context_fill=0.05, **window), _turn(None, context_fill=0.08, **window)])
    assert harness.orch.send("one")["rotation"] is None
    assert harness.orch.send("two")["rotation"] is not None
