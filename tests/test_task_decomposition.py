"""The pure plan contract: card keys, creation order, cycles and the run."""

from __future__ import annotations

import pytest

from aiworkhub import task_decomposition as td


def _tool(task_id, title, *, priority="normal", depends_on=None, echo_card=False):
    return None


ALLOWED, REQUIRED = td.plan_fields(_tool)


def _card(task_id, depends_on=None):
    card = {"task_id": task_id, "title": f"title {task_id}"}
    if depends_on is not None:
        card["depends_on"] = depends_on
    return card


def test_plan_fields_come_from_the_signature_without_echo_card():
    assert ALLOWED == ("task_id", "title", "priority", "depends_on")
    assert REQUIRED == ("task_id", "title")


def test_approval_action_class_registry_is_exact_and_stable():
    assert td.APPROVAL_ACTION_CLASSES == (
        "architecture_broad_refactor",
        "dependency_toolchain_change",
        "destructive_storage",
        "security_sensitive_change",
        "release_promotion",
        "low_confidence_large_decomposition",
    )


def test_order_puts_a_card_after_its_siblings_and_keeps_the_given_order_otherwise():
    cards = [_card("B", ["A"]), _card("C"), _card("A")]

    refusals, order = td.check_plan(cards, ALLOWED, REQUIRED)

    assert refusals == []
    assert order == ["A", "B", "C"]


def test_external_dependencies_are_not_edges_of_the_plan():
    cards = [_card("B", ["outside"]), _card("A")]

    assert td.sibling_dependencies(cards) == {"B": [], "A": []}
    assert td.plan_order(cards) == ["B", "A"]


@pytest.mark.parametrize(
    ("cards", "error"),
    [
        ([{"task_id": "A", "title": "t", "bogus": 1}], "plan_card_invalid:0:unknown_field:bogus"),
        ([{"task_id": "A"}], "plan_card_invalid:0:missing_field:title"),
        ([_card("A"), _card("A")], "plan_duplicate_task_id:A"),
        ([_card("A", ["A"])], "plan_dependency_cycle:A,A"),
        ([_card("A", ["B"]), _card("B", ["A"])], "plan_dependency_cycle:A,B"),
        (
            [_card("A", ["C"]), _card("B", ["A"]), _card("C", ["B"]), _card("D", ["A"])],
            "plan_dependency_cycle:A,B,C",
        ),
        (["not a card"], "plan_card_invalid:0:not_an_object"),
    ],
)
def test_check_plan_refuses_with_the_stated_code(cards, error):
    refusals, order = td.check_plan(cards, ALLOWED, REQUIRED)

    assert order == []
    assert [item["error"] for item in refusals] == [error]


@pytest.mark.parametrize("cards", [[], None, "x", [_card(str(n)) for n in range(33)]])
def test_check_plan_bounds_the_card_count(cards):
    refusals, order = td.check_plan(cards, ALLOWED, REQUIRED)

    assert order == []
    assert refusals[0]["error"].startswith("plan_cards_invalid:expected_1_to_32")


def _runner(failing=(), launch_reply=None):
    calls = {"validate": [], "create": [], "launch": []}

    def validate(card):
        calls["validate"].append(card["task_id"])
        return {"ok": card["task_id"] not in failing, "stderr": "bad card"}

    def create(card):
        calls["create"].append(card["task_id"])
        if card["task_id"] == "stop":
            return {"ok": False, "stderr": "task_already_exists:stop"}
        return {
            "ok": True,
            "receipt_state": "created",
            "scope_warnings": ["w"] if card["task_id"] == "A" else [],
        }

    def launch(task_id):
        calls["launch"].append(task_id)
        if task_id == "boom":
            raise RuntimeError("down")
        return launch_reply or {"ok": True, "request_id": f"req-{task_id}"}

    return calls, validate, create, launch


def test_run_plan_checks_every_card_and_creates_nothing_when_one_fails():
    calls, validate, create, _launch = _runner(failing={"A", "C"})
    cards = [_card("A"), _card("B"), _card("C")]

    reply = td.run_plan(
        cards, allowed=ALLOWED, required=REQUIRED, validate=validate, create=create
    )

    assert reply["ok"] is False and reply["error"] == "plan_refused"
    assert reply["created"] == []
    assert [(r["index"], r["task_id"], r["error"]) for r in reply["refusals"]] == [
        (0, "A", "bad card"),
        (2, "C", "bad card"),
    ]
    assert calls["validate"] == ["A", "B", "C"] and calls["create"] == []


def test_run_plan_stops_at_a_refused_create_and_names_the_rest():
    calls, validate, create, _launch = _runner()
    cards = [_card("A"), _card("stop"), _card("C")]

    reply = td.run_plan(
        cards, allowed=ALLOWED, required=REQUIRED, validate=validate, create=create
    )

    assert reply["ok"] is False and reply["error"] == "plan_create_stopped"
    assert reply["created"] == ["A"]
    assert reply["failed"] == {"task_id": "stop", "error": "task_already_exists:stop"}
    assert reply["not_created"] == ["C"]
    assert "send the same plan again" in reply["next_action"]
    assert calls["create"] == ["A", "stop"]


def test_run_plan_reply_is_small_and_launches_only_cards_without_sibling_dependencies():
    calls, validate, create, launch = _runner()
    cards = [_card("B", ["A"]), _card("A"), _card("boom")]

    reply = td.run_plan(
        cards, allowed=ALLOWED, required=REQUIRED, validate=validate, create=create,
        launch=launch,
    )

    assert reply["ok"] is True
    assert reply["order"] == ["A", "B", "boom"]
    assert reply["created"][0] == {
        "task_id": "A", "receipt_state": "created", "warnings": {"scope_warnings": ["w"]},
    }
    assert reply["created"][1]["warnings"] == {}
    assert calls["launch"] == ["A", "boom"]
    assert reply["launched"][0] == {"task_id": "A", "ok": True, "request_id": "req-A"}
    assert reply["launched"][1]["ok"] is False
    assert "RuntimeError" in reply["launched"][1]["error"]
    assert reply["waiting"] == ["B"]


def test_run_plan_without_launch_never_launches():
    calls, validate, create, _launch = _runner()

    reply = td.run_plan(
        [_card("A")], allowed=ALLOWED, required=REQUIRED, validate=validate, create=create
    )

    assert reply["launched"] == [] and reply["waiting"] == [] and calls["launch"] == []


def test_a_refused_launch_is_reported_for_its_card():
    _calls, validate, create, launch = _runner(
        launch_reply={"ok": False, "error": "launch_gate_closed"}
    )

    reply = td.run_plan(
        [_card("A")], allowed=ALLOWED, required=REQUIRED, validate=validate, create=create,
        launch=launch,
    )

    assert reply["ok"] is True
    assert reply["launched"] == [{"task_id": "A", "ok": False, "error": "launch_gate_closed"}]
