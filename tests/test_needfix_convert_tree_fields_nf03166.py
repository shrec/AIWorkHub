"""NF-2026-03166: a converted card keeps every plan field task_create accepts.

``validate_task_plan`` takes materialize/checkout/read_roots/deny_read through the
parsers task_create uses, and the convert commit path forwards every field the
validator accepts (host_commands/host_sweep/resource_class were signed into
``plan_digest`` but dropped before).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import core, needfix_store, task_store
from aiworkhub.host_validation_stage import card_host_fields
from aiworkhub.worker_materialize import card_checkout_fields, validate_card_checkout

_COMMANDS = [["python", "-m", "pytest", "tests/test_x.py", "-q"]]
_SWEEP = {"tests": ["tests/test_x.py::test_a"], "processes": 2}
_TREE_FIELDS = (
    "host_commands",
    "host_sweep",
    "resource_class",
    "materialize",
    "checkout",
    "read_roots",
    "deny_read",
)
_BASE_PLAN: dict[str, Any] = {
    "runner": "claude",
    "topic": "needfix",
    "allowed_writes": ["src/x.py"],
    "required_outputs": ["src/x.py"],
    "validation": ["git diff --check"],
}
_TREE_PLAN: dict[str, Any] = {
    "host_commands": _COMMANDS,
    "host_sweep": _SWEEP,
    "resource_class": "benchmark",
    "materialize": ["build/gen/**"],
    "checkout": "full",
    "read_roots": ["docs"],
    "deny_read": ["secrets/**"],
}
# Plan fields the preview consumes itself and never signs or forwards.
_PREVIEW_ONLY_FIELDS = {
    "apply_contract_advice": "merged into the plan by the preview before signing",
}


def _every_allowed_field_plan() -> dict[str, Any]:
    """One valid value for every field ``validate_task_plan`` accepts."""
    from aiworkhub import task_templates

    return {
        "acceptance": ["done"],
        "allowed_writes": ["src/x.py"],
        "required_outputs": ["src/x.py"],
        "forbidden": ["docs/**"],
        "validation": ["git diff --check"],
        "validation_roles": ["regression"],
        "read_first": ["src/x.py"],
        "immutable_inputs": ["tests/data.txt"],
        "depends_on": ["TASK_OTHER"],
        "title": "title",
        "objective": "objective",
        "runner": "claude",
        "topic": "needfix",
        "task_type": "code",
        "priority": task_templates.ALLOWED_PRIORITIES[0],
        "work_kind": "generic",
        "risk_tier": task_templates.ALLOWED_RISK_TIERS[0],
        "difficulty": task_templates.ALLOWED_DIFFICULTIES[0],
        "callback_required": True,
        "read_only": False,
        "blind": True,
        "max_live_tokens": 1000,
        **_TREE_PLAN,
    }


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    task_store.initialize_repository(root)
    needfix_store.initialize_repository(root)
    (root / "docs").mkdir()
    for name in ("src/x.py", "tests/data.txt"):  # declared card inputs must exist
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x\n", encoding="utf-8")
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(root.resolve()))
    monkeypatch.setenv("AIWORKHUB_REPO", str(root.resolve()))
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        core, "_verify_coordinator_capability", lambda *args, **kwargs: (True, "")
    )
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {
            "provider": "claude",
            "session_id": "01234567-89ab-4def-8123-456789abcdef",
            "route_state": "verified",
        },
    )
    monkeypatch.setattr(core, "_PROCESS_REPO_ROOT_OVERRIDE", root.resolve())
    return root


def _accepted(root: Path) -> dict[str, Any]:
    rec = needfix_store.add_needfix(root, title="t", description="d", status="accepted")
    return needfix_store.get_needfix(root, rec["id"])


def test_validate_accepts_tree_fields_as_task_create_parsers_do() -> None:
    validated = needfix_store.validate_task_plan(_TREE_PLAN)
    expected = card_checkout_fields(
        *validate_card_checkout(_TREE_PLAN["materialize"], _TREE_PLAN["checkout"])
    )
    assert validated["materialize"] == expected["materialize"]
    assert validated["checkout"] == expected["checkout"]
    assert validated["read_roots"] == ["docs"]
    assert validated["deny_read"] == ["secrets/**"]
    assert validated["host_commands"] == card_host_fields(_COMMANDS, _SWEEP)["host_commands"]


@pytest.mark.parametrize(
    ("plan", "parser_input"),
    [
        ({"materialize": "build/**"}, ("build/**", None)),
        ({"materialize": ["/abs/path"]}, (["/abs/path"], None)),
        ({"materialize": ["a/../b"]}, (["a/../b"], None)),
        ({"materialize": [".git/config"]}, ([".git/config"], None)),
        ({"checkout": "shallow"}, (None, "shallow")),
        ({"checkout": 3}, (None, 3)),
    ],
)
def test_validate_refuses_malformed_checkout_fields_naming_parser_reason(
    plan: dict[str, Any], parser_input: tuple[Any, Any]
) -> None:
    with pytest.raises(needfix_store.NeedFixValidationError) as excinfo:
        needfix_store.validate_task_plan(plan)
    with pytest.raises(ValueError) as parser:
        validate_card_checkout(*parser_input)
    assert str(parser.value)[:100] in str(excinfo.value)


@pytest.mark.parametrize("field", ["read_roots", "deny_read"])
@pytest.mark.parametrize("bad", ["docs", [1], [""], ["x"] * 129, ["y" * 1001], {"a": 1}])
def test_validate_refuses_malformed_read_surface_shape(field: str, bad: Any) -> None:
    with pytest.raises(needfix_store.NeedFixValidationError, match=field):
        needfix_store.validate_task_plan({field: bad})


def test_unknown_field_still_refused() -> None:
    with pytest.raises(needfix_store.NeedFixValidationError, match="unsupported fields"):
        needfix_store.validate_task_plan({"materialize": ["a/**"], "materialise": ["a"]})


def test_plan_without_tree_fields_yields_a_card_without_them(repo: Path) -> None:
    row = _accepted(repo)
    card = needfix_store.normalize_task_plan(row, dict(_BASE_PLAN))
    assert not set(_TREE_FIELDS) & set(card)
    with_fields = needfix_store.normalize_task_plan(row, {**_BASE_PLAN, **_TREE_PLAN})
    assert needfix_store.plan_digest(card) != needfix_store.plan_digest(with_fields)
    assert needfix_store.plan_digest(card) == needfix_store.plan_digest(
        needfix_store.normalize_task_plan(row, dict(_BASE_PLAN))
    )


def test_convert_stores_the_tree_fields_exactly_as_task_create(repo: Path) -> None:
    # read_roots is covered by the forwarding test below: create_task refuses a
    # root whose absolute path holds a forbidden component (a runtime tmp dir
    # under .aiworkhub), which is environment-dependent for a temporary repo.
    stored_fields = tuple(field for field in _TREE_FIELDS if field != "read_roots")
    rec = _accepted(repo)
    plan = {
        **_BASE_PLAN,
        **{key: value for key, value in _TREE_PLAN.items() if key != "read_roots"},
    }
    preview = core.needfix_preview_convert(rec["id"], task_plan=plan)
    for field in stored_fields:
        assert field in preview["task_plan"], field
    result = core.needfix_convert(rec["id"], plan_digest=preview["plan_digest"])
    assert result.get("converted_task_id") == f"needfix-{rec['id']}", result
    converted = task_store.get_task(repo, f"needfix-{rec['id']}")
    assert converted is not None

    created = core.create_task(
        task_id="TASK_NF03166_SIBLING",
        title="sibling",
        runner="claude",
        topic="needfix",
        objective="sibling",
        acceptance=["done"],
        allowed_writes=["src/x.py"],
        required_outputs=["src/x.py"],
        validation=["git diff --check"],
        host_commands=_COMMANDS,
        host_sweep=_SWEEP,
        resource_class="benchmark",
        materialize=_TREE_PLAN["materialize"],
        checkout="full",
        deny_read=_TREE_PLAN["deny_read"],
        custom_template_escape="audited_custom",
    )
    assert created.get("ok") is True, created
    sibling = task_store.get_task(repo, "TASK_NF03166_SIBLING")
    assert sibling is not None
    for field in stored_fields:
        assert sibling.get(field) is not None, field
        assert converted.get(field) == sibling.get(field), field


def test_every_plan_field_the_validator_accepts_is_forwarded_by_convert(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A field added to the plan validator without a forwarding line fails here."""
    allowed = set(needfix_store._TASK_PLAN_ALLOWED_FIELDS)
    plan = _every_allowed_field_plan()
    assert set(plan) == allowed, sorted(set(plan) ^ allowed)
    rec = _accepted(repo)
    preview = needfix_store.preview_convert(repo, rec["id"], plan)
    captured: dict[str, Any] = {}

    def fake_create_task(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True, "task_id": kwargs["task_id"]}

    monkeypatch.setattr(core, "create_task", fake_create_task)
    result = core.needfix_convert(
        rec["id"], task_plan=preview["task_plan"], plan_digest=preview["plan_digest"]
    )
    assert result["converted_task_id"] == f"needfix-{rec['id']}"
    required = allowed - set(_PREVIEW_ONLY_FIELDS)
    lost = sorted(field for field in required if field not in captured)
    assert not lost, f"convert drops accepted plan fields: {lost}"
    for field in _TREE_FIELDS:
        assert captured[field] == preview["task_plan"][field], field
    for field in _PREVIEW_ONLY_FIELDS:
        assert field not in allowed, f"{field} is signed; it must be forwarded, not exempt"
