"""NF-2026-01205: a validation_roles refusal names the one combined role that
satisfies the contract, so a one-command bugfix is told how to declare it."""

from __future__ import annotations

import pytest

from aiworkhub import quality_evidence

COMMAND = "python -m pytest -q tests/test_bug.py"
OTHER_COMMAND = "git diff --check"
HINT = ":hint=one_command_may_declare=reproduction+regression"


def test_single_command_bugfix_missing_role_refusal_names_combined_role():
    with pytest.raises(ValueError) as excinfo:
        quality_evidence.normalize_behavioral_contract(
            "bugfix", [COMMAND], ["reproduction"]
        )
    assert str(excinfo.value) == (
        "behavioral_validation_roles_missing:regression" + HINT
    )
    assert "reproduction+regression" in str(excinfo.value)


def test_length_mismatch_refusal_names_combined_role_and_keeps_stem():
    with pytest.raises(ValueError) as excinfo:
        quality_evidence.normalize_behavioral_contract(
            "bugfix", [COMMAND, OTHER_COMMAND], ["regression"]
        )
    assert str(excinfo.value) == (
        "validation_roles_length_mismatch:expected=2:supplied=1:"
        "required=reproduction,regression" + HINT
    )


def test_one_command_bugfix_accepts_combined_role():
    kind, roles = quality_evidence.normalize_behavioral_contract(
        "bugfix", [COMMAND], ["reproduction+regression"]
    )
    assert kind == "bugfix"
    assert roles == ["reproduction+regression"]


def test_single_required_role_refusal_gets_no_hint():
    with pytest.raises(ValueError) as excinfo:
        quality_evidence.normalize_behavioral_contract(
            "refactor", [COMMAND, OTHER_COMMAND], ["parity"]
        )
    assert str(excinfo.value) == (
        "validation_roles_length_mismatch:expected=2:supplied=1:required=parity"
    )
    assert ":hint=" not in str(excinfo.value)
