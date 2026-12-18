"""NF-2026-02817: conversion derives topic, required_outputs and validation_roles.

When the plan omits them, ``normalize_task_plan`` derives the three from the
NeedFix and the plan's own allowed_writes/validation; ``runner`` stays
mandatory and an explicit value always wins unchanged.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import needfix_store, quality_evidence

RUNNER = "deepseek_v4-pro"


def _snapshot(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "NF-2026-09999",
        "title": "Fix the Widget: it breaks!",
        "description": "D",
        "scope": None,
        "scope_files": [],
        "kind": "improvement",
        "reopen_generation": 0,
    }
    row.update(overrides)
    return row


def _plan(**overrides: Any) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "runner": RUNNER,
        "allowed_writes": ["src/aiworkhub/foo.py", "tests/test_foo.py"],
        "validation": ["python -m pytest -n 0 tests/test_foo.py"],
    }
    plan.update(overrides)
    return plan


def _normalize(snapshot: dict[str, Any], plan: dict[str, Any]):
    return needfix_store.normalize_task_plan_with_derived(snapshot, plan)


def test_mcp_plan_normalizer_leaves_an_omitted_topic_to_the_store(monkeypatch):
    """The MCP path must not pre-fill topic, or the scope/title derivation never fires."""
    from aiworkhub import server

    monkeypatch.setattr(
        server, "_needfix_rank_launch_contract", lambda needfix_id, plan: {"runner": RUNNER}
    )
    plan = _plan()
    plan.pop("runner")
    normalized, _, filled_from = server._normalize_needfix_task_plan("NF-2026-09999", plan)
    assert "topic" not in normalized
    assert filled_from == {"runner": "workforce_rank:top1"}
    card, derived = _normalize(_snapshot(scope="widget_scope"), normalized)
    assert card["topic"] == "widget_scope"
    assert "topic" in derived


class TestTopicDefault:
    def test_scope_wins_when_non_empty(self):
        card, derived = _normalize(_snapshot(scope="needfix_scope_topic"), _plan())
        assert card["topic"] == "needfix_scope_topic"
        assert "topic" in derived

    def test_title_slug_when_scope_empty(self):
        card, derived = _normalize(_snapshot(scope="  "), _plan())
        assert card["topic"] == "fix_the_widget_it_breaks"
        assert "topic" in derived

    def test_title_slug_is_capped_at_48_characters(self):
        title = "Very long title " * 10
        card, _ = _normalize(_snapshot(title=title), _plan())
        assert 0 < len(card["topic"]) <= 48
        assert set(card["topic"]) <= set("abcdefghijklmnopqrstuvwxyz0123456789_")
        assert card["topic"] == card["topic"].strip("_")

    def test_unsluggable_title_still_yields_a_topic(self):
        card, _ = _normalize(_snapshot(title="!!!"), _plan())
        assert card["topic"].strip()

    def test_explicit_topic_is_kept_unchanged(self):
        card, derived = _normalize(_snapshot(scope="s"), _plan(topic="My Explicit-Topic"))
        assert card["topic"] == "My Explicit-Topic"
        assert "topic" not in derived


class TestRequiredOutputsDefault:
    def test_non_test_allowed_writes_are_required(self):
        card, derived = _normalize(_snapshot(), _plan())
        assert card["required_outputs"] == ["src/aiworkhub/foo.py"]
        assert "required_outputs" in derived

    def test_all_allowed_writes_when_every_entry_is_a_test(self):
        writes = ["tests/test_a.py", "tests/test_b.py"]
        card, derived = _normalize(_snapshot(), _plan(allowed_writes=writes))
        assert card["required_outputs"] == writes
        assert "required_outputs" in derived

    def test_scope_files_default_to_allowed_writes(self):
        snapshot = _snapshot(scope_files=["src/aiworkhub/a.py", "tests/test_a.py"])
        card, _ = _normalize(snapshot, {"runner": RUNNER})
        assert card["required_outputs"] == ["src/aiworkhub/a.py"]

    def test_explicit_required_outputs_are_kept_byte_for_byte(self):
        explicit = ["tests/test_foo.py", "src/aiworkhub/foo.py"]
        card, derived = _normalize(_snapshot(), _plan(required_outputs=explicit))
        assert card["required_outputs"] == explicit
        assert "required_outputs" not in derived

    def test_explicit_empty_required_outputs_still_refused(self):
        with pytest.raises(needfix_store.NeedFixValidationError, match="required_outputs"):
            _normalize(_snapshot(), _plan(required_outputs=[]))

    def test_writable_card_without_allowed_writes_still_refused(self):
        with pytest.raises(needfix_store.NeedFixValidationError, match="required_outputs"):
            _normalize(_snapshot(), {"runner": RUNNER, "read_only": False})

    def test_read_only_with_writes_still_refused(self):
        with pytest.raises(needfix_store.NeedFixValidationError, match="contradictory"):
            _normalize(_snapshot(), _plan(read_only=True))

    def test_read_only_card_derives_no_outputs_or_roles(self):
        card, derived = _normalize(_snapshot(), {"runner": RUNNER, "read_only": True})
        assert not card.get("required_outputs")
        assert not card.get("validation_roles")
        assert derived == ["topic"]


class TestValidationRolesDefault:
    def test_regression_per_validation_row(self):
        plan = _plan(validation=["python -m pytest a", "python -m pytest b"])
        card, derived = _normalize(_snapshot(), plan)
        assert card["validation_roles"] == ["regression", "regression"]
        assert "validation_roles" in derived

    def test_bugfix_rows_are_reproduction_and_regression(self):
        plan = _plan(
            work_kind="bugfix",
            validation=["python -m pytest a", "python -m pytest b"],
        )
        card, _ = _normalize(_snapshot(), plan)
        assert card["validation_roles"] == ["reproduction+regression"] * 2

    def test_derived_bugfix_roles_satisfy_the_behavioral_contract(self):
        card, _ = _normalize(_snapshot(), _plan(work_kind="bugfix"))
        kind, roles = quality_evidence.normalize_behavioral_contract(
            card["work_kind"], card["validation"], card["validation_roles"]
        )
        assert kind == "bugfix"
        assert len(roles) == len(card["validation"])

    def test_explicit_roles_are_kept_unchanged(self):
        plan = _plan(work_kind="bugfix", validation_roles=["reproduction+regression"])
        card, derived = _normalize(_snapshot(), plan)
        assert card["validation_roles"] == ["reproduction+regression"]
        assert "validation_roles" not in derived

    def test_explicit_wrong_length_roles_still_refused(self):
        plan = _plan(validation_roles=["regression", "regression"])
        card, derived = _normalize(_snapshot(), plan)
        assert "validation_roles" not in derived
        with pytest.raises(ValueError, match="validation_roles_length_mismatch"):
            quality_evidence.normalize_behavioral_contract(
                card.get("work_kind"), card["validation"], card["validation_roles"]
            )


class TestRunnerAndDeterminism:
    def test_runner_stays_mandatory(self):
        plan = _plan()
        del plan["runner"]
        with pytest.raises(needfix_store.NeedFixValidationError, match="launch contract"):
            _normalize(_snapshot(), plan)

    def test_all_three_derived_in_order(self):
        _, derived = _normalize(_snapshot(), _plan())
        assert derived == ["topic", "required_outputs", "validation_roles"]

    def test_fully_explicit_plan_derives_nothing(self):
        plan = _plan(
            topic="t",
            required_outputs=["src/aiworkhub/foo.py"],
            validation_roles=["regression"],
        )
        _, derived = _normalize(_snapshot(), plan)
        assert derived == []

    def test_plan_digest_is_deterministic_and_stable_for_resent_plan(self):
        snapshot = _snapshot(scope="scope_topic")
        first, _ = _normalize(snapshot, _plan())
        second, _ = _normalize(snapshot, _plan())
        assert needfix_store.plan_digest(first) == needfix_store.plan_digest(second)
        resent = needfix_store._signed_task_plan(first)
        resent_card = needfix_store.normalize_task_plan(snapshot, resent)
        assert needfix_store.plan_digest(resent_card) == needfix_store.plan_digest(first)

    def test_normalize_task_plan_returns_the_same_card(self):
        snapshot = _snapshot()
        card, _ = _normalize(snapshot, _plan())
        assert needfix_store.normalize_task_plan(snapshot, _plan()) == card


class TestPreviewDerivedFields:
    @pytest.fixture()
    def accepted(self, tmp_path: Path):
        assert needfix_store.initialize_repository(tmp_path)["initialized"] is True
        row = needfix_store.capture_proposal(
            tmp_path, title="Widget breaks", description="D", scope="widget_scope"
        )
        needfix_store.triage_needfix(tmp_path, row["id"])
        needfix_store.accept_needfix(tmp_path, row["id"])
        return tmp_path, row["id"]

    def test_preview_lists_derived_fields(self, accepted):
        root, needfix_id = accepted
        preview = needfix_store.preview_convert(root, needfix_id, _plan())
        assert preview["derived_fields"] == ["topic", "required_outputs", "validation_roles"]
        plan = preview["task_plan"]
        assert plan["topic"] == "widget_scope"
        assert plan["required_outputs"] == ["src/aiworkhub/foo.py"]
        assert plan["validation_roles"] == ["regression"]

    def test_preview_digest_is_deterministic(self, accepted):
        root, needfix_id = accepted
        first = needfix_store.preview_convert(root, needfix_id, _plan())
        second = needfix_store.preview_convert(root, needfix_id, _plan())
        assert first["plan_digest"] == second["plan_digest"]
        # The returned plan, resent verbatim, binds to the same digest.
        resent = needfix_store.preview_convert(root, needfix_id, first["task_plan"])
        assert resent["plan_digest"] == first["plan_digest"]
        assert resent["derived_fields"] == []

    def test_preview_explicit_values_are_not_reported_as_derived(self, accepted):
        root, needfix_id = accepted
        plan = _plan(
            topic="explicit_topic",
            required_outputs=["tests/test_foo.py"],
            validation_roles=["regression"],
        )
        preview = needfix_store.preview_convert(root, needfix_id, plan)
        assert preview["derived_fields"] == []
        assert preview["task_plan"]["topic"] == "explicit_topic"
        assert preview["task_plan"]["required_outputs"] == ["tests/test_foo.py"]

    def test_preview_without_runner_is_still_refused(self, accepted):
        root, needfix_id = accepted
        plan = _plan()
        del plan["runner"]
        with pytest.raises(needfix_store.NeedFixValidationError, match="launch contract"):
            needfix_store.preview_convert(root, needfix_id, plan)
