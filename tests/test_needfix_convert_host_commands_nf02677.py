"""NF-2026-02677: needfix conversion accepts host_commands / host_sweep.

The plan fields go through the same parser ``task_create`` uses
(``host_validation_stage.card_host_fields``), bind into ``plan_digest`` and
still leave the strict allow-list closed for every other field.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import needfix_store
from aiworkhub.host_validation_stage import card_host_fields

_COMMANDS = [["python", "-m", "pytest", "tests/test_x.py", "-q"]]
_SWEEP = {"tests": ["tests/test_x.py::test_a"], "processes": 2}
_BASE_PLAN: dict[str, Any] = {
    "runner": "claude",
    "topic": "needfix",
    "allowed_writes": ["src/x.py"],
    "required_outputs": ["src/x.py"],
}


@pytest.fixture
def init():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        needfix_store.initialize_repository(root)
        yield root


def _row(root: Path) -> dict[str, Any]:
    rec = needfix_store.add_needfix(root, title="t", description="d", status="accepted")
    return needfix_store.get_needfix(root, rec["id"])


def test_validate_accepts_host_fields_as_card_host_fields_does():
    plan = {**_BASE_PLAN, "host_commands": _COMMANDS, "host_sweep": _SWEEP}
    validated = needfix_store.validate_task_plan(plan)
    expected = card_host_fields(_COMMANDS, _SWEEP)
    assert validated["host_commands"] == expected["host_commands"]
    assert validated["host_sweep"] == expected["host_sweep"]


def test_validate_accepts_each_host_field_alone():
    only_commands = needfix_store.validate_task_plan({"host_commands": _COMMANDS})
    assert only_commands == card_host_fields(_COMMANDS, None)
    only_sweep = needfix_store.validate_task_plan({"host_sweep": _SWEEP})
    assert only_sweep == card_host_fields(None, _SWEEP)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("host_commands", "python -m pytest"),
        ("host_commands", [["python", "|", "cat"]]),
        ("host_commands", [[]]),
        ("host_commands", [["ok"], 7]),
        ("host_sweep", {"tests": [], "processes": 1}),
        ("host_sweep", {"tests": ["tests/test_x.py::test_a"], "processes": 0}),
        ("host_sweep", {"tests": ["tests/test_x.py::test_a"], "processes": 1, "extra": 1}),
        ("host_sweep", ["tests/test_x.py::test_a"]),
    ],
)
def test_validate_refuses_malformed_host_fields_naming_parser_reason(field: str, value: Any):
    with pytest.raises(needfix_store.NeedFixValidationError) as excinfo:
        needfix_store.validate_task_plan({field: value})
    with pytest.raises(ValueError) as parser:
        card_host_fields(
            value if field == "host_commands" else None,
            value if field == "host_sweep" else None,
        )
    assert str(parser.value)[:100] in str(excinfo.value)


def test_unknown_field_still_refused():
    with pytest.raises(needfix_store.NeedFixValidationError, match="unsupported fields"):
        needfix_store.validate_task_plan({"host_commands": _COMMANDS, "host_command": 1})
    with pytest.raises(needfix_store.NeedFixValidationError, match="unsupported fields"):
        needfix_store.validate_task_plan({"host_env_skip_paths": ["a"]})


def test_converted_card_carries_host_fields_identical_to_task_create(init: Path):
    row = _row(init)
    plan = {**_BASE_PLAN, "host_commands": _COMMANDS, "host_sweep": _SWEEP}
    card = needfix_store.normalize_task_plan(row, plan)
    expected = card_host_fields(_COMMANDS, _SWEEP)
    assert card["host_commands"] == expected["host_commands"]
    assert card["host_sweep"] == expected["host_sweep"]


def test_preview_round_trips_host_fields_and_digest(init: Path):
    rec = needfix_store.add_needfix(init, title="t", description="d", status="accepted")
    plan = {**_BASE_PLAN, "host_commands": _COMMANDS, "host_sweep": _SWEEP}
    preview = needfix_store.preview_convert(init, rec["id"], plan)
    assert preview["task_plan"]["host_commands"] == _COMMANDS
    assert preview["task_plan"]["host_sweep"] == _SWEEP
    replay = needfix_store.normalize_task_plan(
        needfix_store.get_needfix(init, rec["id"]), preview["task_plan"]
    )
    assert needfix_store.plan_digest(replay) == preview["plan_digest"]


def test_plan_digest_differs_when_only_host_commands_differs(init: Path):
    row = _row(init)
    first = needfix_store.normalize_task_plan(row, {**_BASE_PLAN, "host_commands": _COMMANDS})
    other = [["python", "-m", "pytest", "tests/test_y.py", "-q"]]
    second = needfix_store.normalize_task_plan(row, {**_BASE_PLAN, "host_commands": other})
    absent = needfix_store.normalize_task_plan(row, dict(_BASE_PLAN))
    digests = {
        needfix_store.plan_digest(first),
        needfix_store.plan_digest(second),
        needfix_store.plan_digest(absent),
    }
    assert len(digests) == 3
