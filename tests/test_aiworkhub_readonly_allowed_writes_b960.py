"""Readonly/canary cards must explicitly declare read_only: true.

The verification must distinguish a MISSING allowed_writes key (genuine
under-specification) from an intentionally-empty read-only list. An empty
list is accepted only with ``read_only: true`` and no required outputs. No
sentinel value is required anywhere.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core  # noqa: E402
from aiworkhub import process_launcher as pl  # noqa: E402
from aiworkhub import review_summarizer  # noqa: E402


# --- launch-preflight scope validation -------------------------------------

def test_validate_scope_readonly_empty_allowed_writes_is_accepted(tmp_path):
    pl._validate_scope(
        tmp_path,
        {"read_only": True, "allowed_writes": [], "required_outputs": []},
    )


def test_validate_scope_empty_allowed_requires_explicit_readonly(tmp_path):
    with pytest.raises(pl.LaunchRejected) as exc:
        pl._validate_scope(tmp_path, {"allowed_writes": [], "required_outputs": []})
    assert "read_only_declaration_required" in str(exc.value)


def test_validate_scope_empty_allowed_with_required_outputs_is_rejected(tmp_path):
    with pytest.raises(pl.LaunchRejected) as exc:
        pl._validate_scope(
            tmp_path,
            {
                "read_only": True,
                "allowed_writes": [],
                "required_outputs": ["out/x.json"],
            },
        )
    assert "allowed_writes_empty" in str(exc.value)


def test_validate_scope_missing_key_is_a_distinct_error(tmp_path):
    with pytest.raises(pl.LaunchRejected) as exc:
        pl._validate_scope(tmp_path, {})  # no allowed_writes key at all
    assert "allowed_writes_missing" in str(exc.value)


def test_validate_scope_non_list_is_invalid(tmp_path):
    with pytest.raises(pl.LaunchRejected) as exc:
        pl._validate_scope(tmp_path, {"allowed_writes": "out/x"})
    assert "allowed_writes_invalid" in str(exc.value)


def test_validate_scope_populated_allowed_writes_is_accepted(tmp_path):
    pl._validate_scope(tmp_path, {"allowed_writes": ["out/result.txt"]})


# --- review-summarizer risk derivation -------------------------------------

def _codes(card) -> set[str]:
    return {r["code"] for r in review_summarizer._derive_risks(card)}


def test_derive_risks_readonly_empty_not_flagged():
    card = {
        "read_only": True,
        "allowed_writes": [],
        "validation": ["run"],
        "required_outputs": [],
    }
    assert "missing_allowed_writes" not in _codes(card)


def test_derive_risks_empty_without_explicit_readonly_is_flagged():
    card = {"allowed_writes": [], "validation": ["run"], "required_outputs": []}
    assert "missing_allowed_writes" in _codes(card)


def test_derive_risks_absent_allowed_writes_is_flagged():
    assert "missing_allowed_writes" in _codes({"validation": ["run"]})


def test_derive_risks_empty_with_required_outputs_is_flagged():
    card = {"allowed_writes": [], "validation": ["run"], "required_outputs": ["out/x"]}
    assert "missing_allowed_writes" in _codes(card)


def test_task_card_path_contract_allows_declared_input_also_forbidden():
    conflicts = core.task_card_path_conflicts({
        "read_first": ["data/source.jsonl"],
        "immutable_inputs": ["protocols/b1344.json"],
        "required_outputs": ["out/result.json"],
        "allowed_writes": ["out/result.json"],
        "forbidden": ["data/**", "protocols/b1344.json", "unrelated prose"],
        "validation": [],
        "objective": "classify rows",
    })
    assert conflicts == []


def test_task_card_path_contract_rejects_written_output_also_forbidden():
    conflicts = core.task_card_path_conflicts({
        "read_first": ["data/source.jsonl"],
        "immutable_inputs": ["protocols/b1344.json"],
        "required_outputs": ["data/out.json"],
        "allowed_writes": ["data/out.json"],
        "forbidden": ["data/**", "protocols/b1344.json", "unrelated prose"],
        "validation": [],
        "objective": "classify rows",
    })
    assert {row["field"] for row in conflicts} == {"allowed_writes", "required_outputs"}
    assert {row["path"] for row in conflicts} == {"data/out.json"}


def test_task_card_path_contract_detects_validation_reference_but_not_objective_prose():
    conflicts = core.task_card_path_conflicts({
        "forbidden": ["data/source.jsonl"],
        "objective": "Read data/source.jsonl and classify it",
        "validation": ["python verify.py data/source.jsonl"],
    })
    # Only the validation command is a path contract; objective prose naming
    # the path is no longer a violation (e9f128c0).
    assert conflicts == [
        {"field": "validation", "path": "data/source.jsonl", "forbidden": "data/source.jsonl"},
    ]
    prose_only = core.task_card_path_conflicts({
        "forbidden": ["data/source.jsonl"],
        "objective": "Read data/source.jsonl and classify it",
        "validation": [],
    })
    assert prose_only == []
