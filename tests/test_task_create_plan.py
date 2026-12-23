"""aiworkhub_task_create_plan: one call creates a plan of cards against a real task store."""

from __future__ import annotations

import inspect
import sys
import threading
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    core,
    mcp_tool_metadata,
    needfix_store,
    server,
    task_decomposition,
    task_store,
    task_templates,
)
from test_server_task_template_create import _ready_repo  # noqa: E402

IDS = ("PLAN_A", "PLAN_B", "PLAN_C")


def _card(task_id: str, *, depends_on: list[str] | None = None, tail: str = "") -> dict:
    stem = task_id.lower()
    expanded = task_templates.expand_template(
        "implementation_with_tests",
        production_paths=[f"src/{stem}.py"],
        test_paths=[f"tests/test_{stem}.py"],
    )
    card = {
        "task_id": task_id,
        "title": f"Plan card {task_id}",
        "runner": "codex_worker_plan_create",
        "topic": "task_plan_mcp",
        "objective": f"{expanded['objective']}\n{tail}".strip(),
        "acceptance": ["classify generic python cards"],
        "allowed_writes": expanded["allowed_writes"],
        "required_outputs": expanded["required_outputs"],
        "validation": expanded["validation"],
        "validation_roles": expanded["validation_roles"],
        "read_first": expanded["read_first"],
        "work_kind": "generic",
    }
    if depends_on is not None:
        card["depends_on"] = depends_on
    return card


def _plan() -> list[dict]:
    """A, B (depends on A), C, given in the order B, C, A."""

    return [
        _card("PLAN_B", depends_on=["PLAN_A"]),
        _card("PLAN_C"),
        _card("PLAN_A"),
    ]


def _stored(repo: Path) -> list[str]:
    return [task_id for task_id in IDS if task_store.get_task(repo, task_id) is not None]


def _launch_recorder(monkeypatch, *, raises=()):
    calls: list[tuple[str, dict]] = []

    def fake(task_id: str, **kwargs):
        calls.append((task_id, kwargs))
        if task_id in raises:
            raise RuntimeError("launch backend down")
        return {"ok": True, "request_id": f"req-{task_id}"}

    monkeypatch.setattr(server, "aiworkhub_agent_launch_task", fake)
    return calls


def test_plan_creates_every_card_in_dependency_order(tmp_path, monkeypatch) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)

    reply = server.aiworkhub_task_create_plan(_plan())

    assert reply["ok"] is True
    assert reply["order"] == ["PLAN_A", "PLAN_B", "PLAN_C"]
    assert [entry["task_id"] for entry in reply["created"]] == reply["order"]
    assert reply["launched"] == [] and reply["waiting"] == []
    stored = {task_id: task_store.get_task(repo, task_id) for task_id in IDS}
    assert all(stored.values())
    assert stored["PLAN_B"]["depends_on"] == ["PLAN_A"]
    for task_id, card in stored.items():
        assert card["runner"] == "codex_worker_plan_create"
        assert card["topic"] == "task_plan_mcp"
        assert card["allowed_writes"][0] == f"src/{task_id.lower()}.py"


def test_plan_fields_are_the_task_create_parameters_except_echo_card() -> None:
    allowed, required = task_decomposition.plan_fields(server.aiworkhub_task_create)

    parameters = inspect.signature(server.aiworkhub_task_create).parameters
    assert set(allowed) == set(parameters) - {"echo_card"}
    assert {"task_id", "title", "runner", "topic", "objective", "acceptance"} <= set(required)
    assert "echo_card" not in required and "validate_only" not in allowed


def test_one_failing_card_creates_nothing_and_every_failure_is_named(tmp_path, monkeypatch) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    needfix_id = needfix_store.add_needfix(repo, title="Export drops rows", description="d")["id"]
    plan = _plan()
    plan[0]["acceptance"] = []
    plan[1] = _card("PLAN_C", tail=f"This also touches {needfix_id} in prose.")

    reply = server.aiworkhub_task_create_plan(plan)

    assert reply["ok"] is False and reply["error"] == "plan_refused"
    assert reply["created"] == []
    by_index = {item["index"]: item for item in reply["refusals"]}
    assert set(by_index) == {0, 1}
    assert by_index[0]["task_id"] == "PLAN_B" and by_index[0]["error"]
    assert by_index[1]["task_id"] == "PLAN_C"
    assert by_index[1]["error"] == "needfix_named_not_declared"
    assert _stored(repo) == []


def _unknown(plan):
    plan[0]["bogus"] = 1
    return plan, "plan_card_invalid:0:unknown_field:bogus"


def _missing(plan):
    del plan[1]["title"]
    return plan, "plan_card_invalid:1:missing_field:title"


def _duplicate(plan):
    plan.append(_card("PLAN_C"))
    return plan, "plan_duplicate_task_id:PLAN_C"


def _self_dependency(plan):
    plan[1]["depends_on"] = ["PLAN_C"]
    return plan, "plan_dependency_cycle:PLAN_C,PLAN_C"


def _cycle(plan):
    plan[2]["depends_on"] = ["PLAN_B"]
    return plan, "plan_dependency_cycle:PLAN_A,PLAN_B"


@pytest.mark.parametrize("break_plan", [_unknown, _missing, _duplicate, _self_dependency, _cycle])
def test_shape_refusals_carry_their_code_and_create_nothing(
    tmp_path, monkeypatch, break_plan
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    plan, error = break_plan(_plan())

    reply = server.aiworkhub_task_create_plan(plan)

    assert reply["ok"] is False and reply["error"] == "plan_refused"
    assert [item["error"] for item in reply["refusals"]] == [error]
    assert reply["created"] == []
    assert _stored(repo) == []


@pytest.mark.parametrize("cards", [[], [_card(f"PLAN_{n}") for n in range(33)]])
def test_plan_size_is_one_to_thirty_two_cards(tmp_path, monkeypatch, cards) -> None:
    _ready_repo(tmp_path, monkeypatch)

    reply = server.aiworkhub_task_create_plan(cards)

    assert reply["ok"] is False and reply["error"] == "plan_refused"
    assert reply["refusals"][0]["error"].startswith("plan_cards_invalid:expected_1_to_32")


def test_sending_the_same_plan_twice_succeeds_both_times(tmp_path, monkeypatch) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)

    first = server.aiworkhub_task_create_plan(_plan())
    second = server.aiworkhub_task_create_plan(_plan())

    assert first["ok"] is True and second["ok"] is True
    assert {entry["receipt_state"] for entry in first["created"]} == {"created"}
    assert [entry["receipt_state"] for entry in second["created"]] == ["existing_identical"] * 3
    assert second["order"] == first["order"]
    assert _stored(repo) == list(IDS)


def test_a_refused_create_stops_the_plan_and_the_corrected_plan_finishes_it(
    tmp_path, monkeypatch
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    plan = [_card("PLAN_A"), _card("PLAN_B", depends_on=["NO_SUCH_EXTERNAL_CARD"]), _card("PLAN_C")]

    stopped = server.aiworkhub_task_create_plan(plan)

    assert stopped["ok"] is False and stopped["error"] == "plan_create_stopped"
    assert stopped["created"] == ["PLAN_A"]
    assert stopped["failed"]["task_id"] == "PLAN_B" and stopped["failed"]["error"]
    assert stopped["not_created"] == ["PLAN_C"]
    assert "same plan again" in stopped["next_action"]
    assert _stored(repo) == ["PLAN_A"]

    plan[1] = _card("PLAN_B")
    finished = server.aiworkhub_task_create_plan(plan)

    assert finished["ok"] is True
    states = {entry["task_id"]: entry["receipt_state"] for entry in finished["created"]}
    assert states["PLAN_A"] == "existing_identical"
    assert states["PLAN_B"] != "existing_identical" and states["PLAN_C"] != "existing_identical"
    assert _stored(repo) == list(IDS)


def test_launch_starts_only_cards_without_a_sibling_dependency(tmp_path, monkeypatch) -> None:
    _ready_repo(tmp_path, monkeypatch)
    calls = _launch_recorder(monkeypatch)

    reply = server.aiworkhub_task_create_plan(_plan(), launch=True)

    assert reply["ok"] is True
    assert sorted(task_id for task_id, _kwargs in calls) == ["PLAN_A", "PLAN_C"]
    assert all(kwargs == {} for _task_id, kwargs in calls)
    assert reply["launched"] == [
        {"task_id": "PLAN_A", "ok": True, "request_id": "req-PLAN_A"},
        {"task_id": "PLAN_C", "ok": True, "request_id": "req-PLAN_C"},
    ]
    assert reply["waiting"] == ["PLAN_B"]


def test_a_launch_that_raises_is_reported_and_the_other_launches_still_happen(
    tmp_path, monkeypatch
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    calls = _launch_recorder(monkeypatch, raises=("PLAN_A",))

    reply = server.aiworkhub_task_create_plan(_plan(), launch=True, launch_adapter_id="adapter-x")

    assert reply["ok"] is True
    assert sorted(task_id for task_id, _kwargs in calls) == ["PLAN_A", "PLAN_C"]
    assert all(kwargs == {"adapter_id": "adapter-x"} for _task_id, kwargs in calls)
    failed, launched = reply["launched"]
    assert failed["task_id"] == "PLAN_A" and failed["ok"] is False
    assert "launch backend down" in failed["error"]
    assert launched["ok"] is True
    assert _stored(repo) == list(IDS)


def test_a_dispatching_launch_reply_is_not_reported_as_a_refusal(tmp_path, monkeypatch) -> None:
    _ready_repo(tmp_path, monkeypatch)

    def fake(task_id: str, **_kwargs):
        if task_id == "PLAN_A":
            return {
                "ok": None, "state": "dispatching", "request_id": f"req-{task_id}",
                "task_id": task_id, "next_action": "wait",
            }
        return {"ok": True, "request_id": f"req-{task_id}"}

    monkeypatch.setattr(server, "aiworkhub_agent_launch_task", fake)

    reply = server.aiworkhub_task_create_plan(_plan(), launch=True)

    assert reply["ok"] is True
    assert reply["launched"] == [
        {"task_id": "PLAN_A", "ok": None, "state": "dispatching", "request_id": "req-PLAN_A"},
        {"task_id": "PLAN_C", "ok": True, "request_id": "req-PLAN_C"},
    ]


def test_ready_launches_run_at_the_same_time(tmp_path, monkeypatch) -> None:
    _ready_repo(tmp_path, monkeypatch)
    barrier = threading.Barrier(2, timeout=10)

    def fake(task_id: str, **_kwargs):
        barrier.wait()  # breaks (and the launch fails) when the launches run one after another
        return {"ok": True, "request_id": f"req-{task_id}"}

    monkeypatch.setattr(server, "aiworkhub_agent_launch_task", fake)

    reply = server.aiworkhub_task_create_plan(_plan(), launch=True)

    assert reply["ok"] is True
    assert reply["launched"] == [
        {"task_id": "PLAN_A", "ok": True, "request_id": "req-PLAN_A"},
        {"task_id": "PLAN_C", "ok": True, "request_id": "req-PLAN_C"},
    ]


def test_launch_false_never_calls_the_launch_tool(tmp_path, monkeypatch) -> None:
    _ready_repo(tmp_path, monkeypatch)
    calls = _launch_recorder(monkeypatch)

    reply = server.aiworkhub_task_create_plan(_plan(), launch=False)

    assert reply["ok"] is True and calls == []


def test_launch_adapter_without_launch_is_refused_before_anything_is_created(
    tmp_path, monkeypatch
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    calls = _launch_recorder(monkeypatch)

    reply = server.aiworkhub_task_create_plan(_plan(), launch_adapter_id="adapter-x")

    assert reply["ok"] is False and reply["error"] == "launch_adapter_requires_launch"
    assert calls == [] and _stored(repo) == []


def test_validate_only_opens_no_task_store_connection_and_writes_nothing(
    tmp_path, monkeypatch
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)

    def refuse(*_args, **_kwargs):
        raise AssertionError("validate_only must not open the task store")

    monkeypatch.setattr(core, "_canonical_connect", refuse)  # create_task resolves it there

    reply = core.create_task(**_card("PLAN_A"), validate_only=True)

    assert reply == {
        "ok": True, "task_id": "PLAN_A", "created": False, "receipt_state": "validated",
    }
    assert task_store.get_task(repo, "PLAN_A") is None


def test_validate_only_still_runs_every_check(tmp_path, monkeypatch) -> None:
    _ready_repo(tmp_path, monkeypatch)

    reply = core.create_task(**{**_card("PLAN_A"), "acceptance": []}, validate_only=True)

    assert reply["ok"] is False


def test_validate_only_false_is_the_ordinary_create(tmp_path, monkeypatch) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)

    reply = server.aiworkhub_task_create(**_card("PLAN_A"))

    assert reply["ok"] is True and reply["created"] is True
    assert reply["receipt_state"] != "validated"
    assert task_store.get_task(repo, "PLAN_A") is not None


def test_the_preview_tool_is_replaced_by_the_plan_tool() -> None:
    old = "aiworkhub_manager_task_decomposition_preview"

    assert not hasattr(server, old)
    assert callable(server.aiworkhub_task_create_plan)
    assert old not in mcp_tool_metadata.MCP_TOOL_PROFILES
    assert mcp_tool_metadata.MCP_TOOL_PROFILES["aiworkhub_task_create_plan"] == (
        mcp_tool_metadata.MCP_TOOL_PROFILES["aiworkhub_task_create"]
    )
