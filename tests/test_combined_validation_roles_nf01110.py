"""NF-2026-01110: one command may declare a combined role such as
``reproduction+regression`` and so satisfy every required role it names."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from aiworkhub import core, process_launcher, quality_evidence
from aiworkhub.recipes import preflight_card_winnability

COMMAND = "python -m pytest -q tests/test_bug.py"
COMBINED = "reproduction+regression"


def _receipt(command: str, role: str, *, returncode: int = 0) -> dict[str, object]:
    return {
        "command": command,
        "declared_command": command,
        "behavioral_role": role,
        "returncode": returncode,
        "timed_out": False,
    }


def test_validation_role_parts_splits_combined_and_keeps_single_roles():
    parts = quality_evidence.validation_role_parts
    assert parts(COMBINED) == ("reproduction", "regression")
    assert parts(" Reproduction + Regression ") == ("reproduction", "regression")
    assert parts("regression") == ("regression",)
    assert parts("generic") == ("generic",)
    for role in quality_evidence.VALIDATION_ROLES:
        assert parts(role) == (role,)


@pytest.mark.parametrize(
    "role",
    [
        "reproduction+bogus",
        "bogus",
        "reproduction+",
        "+regression",
        "",
        "regression+regression",
        "generic+regression",
    ],
)
def test_validation_role_parts_refuses_unknown_parts(role):
    with pytest.raises(ValueError, match="^invalid_validation_role$"):
        quality_evidence.validation_role_parts(role)


def test_card_creation_contract_accepts_one_combined_command():
    kind, roles = quality_evidence.normalize_behavioral_contract(
        "bugfix", [COMMAND], [" Reproduction+Regression "]
    )
    assert kind == "bugfix"
    assert roles == [COMBINED]


def test_card_creation_contract_refuses_combined_unknown_part():
    with pytest.raises(ValueError, match="^invalid_validation_role$"):
        quality_evidence.normalize_behavioral_contract(
            "bugfix", [COMMAND], ["reproduction+bogus"]
        )


def test_combined_role_still_reports_genuinely_missing_role():
    with pytest.raises(
        ValueError, match="behavioral_validation_roles_missing:regression"
    ):
        quality_evidence.normalize_behavioral_contract(
            "bugfix", [COMMAND], ["reproduction+parity"]
        )


def test_behavioral_gate_passes_from_one_combined_receipt():
    gate = quality_evidence.evaluate_behavioral_gate(
        {"work_kind": "bugfix", "validation": [COMMAND], "validation_roles": [COMBINED]},
        [_receipt(COMMAND, COMBINED)],
    )
    assert gate["applicable"] is True
    assert gate["passed"] is True, gate
    assert gate["required_roles"] == ["reproduction", "regression"]
    assert gate["observed_roles"] == ["regression", "reproduction"]


def test_behavioral_gate_fails_closed_on_failed_or_drifted_combined_receipt():
    authority = {
        "work_kind": "bugfix",
        "validation": [COMMAND],
        "validation_roles": [COMBINED],
    }
    failed = quality_evidence.evaluate_behavioral_gate(
        authority, [_receipt(COMMAND, COMBINED, returncode=1)]
    )
    assert failed["passed"] is False
    assert failed["reason"] == f"behavioral_evidence_failed:{COMBINED}"

    drifted = quality_evidence.evaluate_behavioral_gate(
        authority, [_receipt(COMMAND, "reproduction")]
    )
    assert drifted["passed"] is False

    unknown = quality_evidence.evaluate_behavioral_gate(
        authority, [_receipt(COMMAND, "reproduction+bogus")]
    )
    assert unknown["passed"] is False


def test_performance_baseline_and_delta_cannot_share_one_receipt():
    metric = (
        'AIWORKHUB_METRIC: {"metric":"latency","unit":"ms","value":100,'
        '"direction":"lower","max_regression_percent":5}'
    )
    receipt = _receipt("bench", "baseline+delta")
    receipt.update(
        {"stdout_head": metric, "stdout_tail": metric, "stdout_truncated": False}
    )
    gate = quality_evidence.evaluate_behavioral_gate(
        {
            "work_kind": "performance",
            "validation": ["bench"],
            "validation_roles": ["baseline+delta"],
        },
        [receipt],
    )
    assert gate["passed"] is False
    assert gate["reason"] == "performance_metric_role_duplicate"


def test_declared_validation_runner_attaches_combined_role(monkeypatch, tmp_path):
    monkeypatch.setattr(process_launcher, "_validation_route_kwargs", lambda _m: {})
    monkeypatch.setattr(
        process_launcher,
        "run_validations",
        lambda _workspace, commands, **_kwargs: [
            {"command": command, "declared_command": command, "returncode": 0}
            for command in commands
        ],
    )
    authority = {
        "work_kind": "bugfix",
        "validation": [COMMAND],
        "validation_roles": [COMBINED],
    }
    results = process_launcher._run_declared_validations(
        SimpleNamespace(path=tmp_path, home=tmp_path),
        authority,
        {"adapter_id": "vscode_lm"},
    )
    assert [row["behavioral_role"] for row in results] == [COMBINED]
    gate = quality_evidence.evaluate_behavioral_gate(authority, results)
    assert gate["passed"] is True, gate


def test_preflight_winnability_accepts_combined_role():
    contract = preflight_card_winnability.role_contract(
        {"work_kind": "bugfix", "validation_roles": [COMBINED]}, [COMMAND]
    )
    assert contract["error"] is None
    assert contract["required"] == ["reproduction", "regression"]
    assert contract["missing"] == []


def test_preflight_winnability_refuses_combined_unknown_part():
    contract = preflight_card_winnability.role_contract(
        {"work_kind": "bugfix", "validation_roles": ["reproduction+bogus"]},
        [COMMAND],
    )
    assert contract["error"] == "invalid_validation_role"
    assert contract["missing"] == ["reproduction", "regression"]


def test_preflight_winnability_single_roles_unchanged():
    contract = preflight_card_winnability.role_contract(
        {"work_kind": "bugfix", "validation_roles": ["reproduction"]}, [COMMAND]
    )
    assert contract["missing"] == ["regression"]
    assert contract["error"] == (
        "behavioral_validation_roles_missing:regression"
        ":hint=one_command_may_declare=reproduction+regression"
    )


def test_needfix_preview_requirement_accepts_combined_role():
    requirement = core._validation_roles_requirement(
        {"work_kind": "bugfix", "validation": [COMMAND], "validation_roles": [COMBINED]}
    )
    assert requirement["satisfied"] is True
    assert requirement["missing_roles"] == []
    assert requirement["resolved_roles"] == [COMBINED]


def test_needfix_preview_requirement_refuses_combined_unknown_part():
    requirement = core._validation_roles_requirement(
        {
            "work_kind": "bugfix",
            "validation": [COMMAND],
            "validation_roles": ["reproduction+bogus"],
        }
    )
    assert requirement["satisfied"] is False
    assert requirement["refusal"] == "invalid_validation_role"
    assert requirement["missing_roles"] == ["reproduction", "regression"]
