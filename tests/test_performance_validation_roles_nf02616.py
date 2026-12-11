"""NF-2026-02616: one validation-role rule for create, convert/preview, amend.

A performance card must declare one baseline command and one distinct delta
command; a combined ``baseline+delta`` command is refused up front with
``performance_validation_roles_combined`` instead of after the whole worker run
(the finalize ``performance_metric_role_duplicate`` check is unchanged). The
amend replace path accepts every role task_create accepts for the work_kind.
"""

from __future__ import annotations

import pytest

from aiworkhub import core, quality_evidence, task_store

BASELINE = "python -m pytest -q -s tests/test_bench.py::test_baseline"
DELTA = "python -m pytest -q -s tests/test_bench.py::test_delta"
BUGFIX = "python -m pytest -q tests/test_bug.py"
COMBINED_REFUSAL = "performance_validation_roles_combined"


def test_combined_baseline_delta_refused_at_create_contract():
    with pytest.raises(ValueError, match=COMBINED_REFUSAL) as raised:
        quality_evidence.normalize_behavioral_contract(
            "performance", [BASELINE], ["baseline+delta"]
        )
    message = str(raised.value)
    assert message.startswith(COMBINED_REFUSAL)
    assert "declare_two_commands=baseline,delta" in message
    assert "AIWORKHUB_METRIC" in message
    assert "-s" in message


def test_combined_role_refused_even_beside_other_commands():
    with pytest.raises(ValueError, match=COMBINED_REFUSAL):
        quality_evidence.normalize_behavioral_contract(
            "performance",
            [BASELINE, DELTA],
            ["baseline+delta", "delta"],
        )


def test_two_distinct_baseline_and_delta_commands_are_admitted():
    kind, roles = quality_evidence.normalize_behavioral_contract(
        "performance", [BASELINE, DELTA], ["baseline", " Delta "]
    )
    assert kind == "performance"
    assert roles == ["baseline", "delta"]


def test_two_baseline_commands_and_no_delta_are_refused():
    with pytest.raises(ValueError, match="behavioral_validation_roles_missing:delta"):
        quality_evidence.normalize_behavioral_contract(
            "performance", [BASELINE, DELTA], ["baseline", "baseline"]
        )
    with pytest.raises(ValueError, match=COMBINED_REFUSAL):
        quality_evidence.normalize_behavioral_contract(
            "performance",
            [BASELINE, DELTA, BUGFIX],
            ["baseline", "delta", "baseline"],
        )


def test_performance_missing_role_hint_no_longer_suggests_combining():
    with pytest.raises(ValueError) as raised:
        quality_evidence.normalize_behavioral_contract(
            "performance", [BASELINE], ["baseline"]
        )
    message = str(raised.value)
    assert message.startswith("behavioral_validation_roles_missing:delta")
    assert "baseline+delta" not in message
    assert "declare_two_commands=baseline,delta" in message


def test_non_performance_combined_hint_is_unchanged():
    with pytest.raises(ValueError) as raised:
        quality_evidence.normalize_behavioral_contract(
            "bugfix", [BUGFIX], ["reproduction"]
        )
    assert str(raised.value) == (
        "behavioral_validation_roles_missing:regression"
        ":hint=one_command_may_declare=reproduction+regression"
    )


def test_preview_requirement_refuses_combined_performance_plan():
    requirement = core._validation_roles_requirement(
        {
            "work_kind": "performance",
            "validation": [BASELINE],
            "validation_roles": ["baseline+delta"],
        }
    )
    assert requirement["satisfied"] is False
    assert requirement["refusal"].startswith(COMBINED_REFUSAL)

    split = core._validation_roles_requirement(
        {
            "work_kind": "performance",
            "validation": [BASELINE, DELTA],
            "validation_roles": ["baseline", "delta"],
        }
    )
    assert split["satisfied"] is True
    assert split["resolved_roles"] == ["baseline", "delta"]


def test_finalize_gate_keeps_its_own_duplicate_check():
    metric = (
        'AIWORKHUB_METRIC: {"metric":"latency","unit":"ms","value":100,'
        '"direction":"lower","max_regression_percent":5}'
    )
    gate = quality_evidence.evaluate_behavioral_gate(
        {
            "work_kind": "performance",
            "validation": ["bench"],
            "validation_roles": ["baseline+delta"],
        },
        [
            {
                "command": "bench",
                "declared_command": "bench",
                "behavioral_role": "baseline+delta",
                "returncode": 0,
                "timed_out": False,
                "stdout_head": metric,
                "stdout_tail": metric,
                "stdout_truncated": False,
            }
        ],
    )
    assert gate["passed"] is False
    assert gate["reason"] == "performance_metric_role_duplicate"


def test_amend_replace_accepts_combined_role_on_bugfix_card():
    card = {
        "work_kind": "bugfix",
        "validation": ["python -m pytest -q tests/old.py"],
        "validation_roles": ["generic"],
    }
    changed = task_store.apply_validation_amendment_mode(
        card, [BUGFIX], mode="replace", roles=["reproduction+regression"]
    )
    assert changed == [BUGFIX]
    assert card["validation"] == [BUGFIX]
    assert card["validation_roles"] == ["reproduction+regression"]


def test_amend_replace_accepts_baseline_delta_pair_on_performance_card():
    card = {
        "work_kind": "performance",
        "validation": ["python bench_old.py"],
        "validation_roles": ["generic"],
    }
    task_store.apply_validation_amendment_mode(
        card, [BASELINE, DELTA], mode="replace", roles=["baseline", "delta"]
    )
    assert card["validation"] == [BASELINE, DELTA]
    assert card["validation_roles"] == ["baseline", "delta"]


def test_amend_replace_refuses_combined_performance_exactly_as_create():
    card = {
        "work_kind": "performance",
        "validation": ["python bench_old.py"],
        "validation_roles": ["generic"],
    }
    before = dict(card)
    with pytest.raises(ValueError, match=COMBINED_REFUSAL):
        task_store.apply_validation_amendment_mode(
            card, [BASELINE], mode="replace", roles=["baseline+delta"]
        )
    assert card == before


@pytest.mark.parametrize(
    "roles", [["bogus"], ["reproduction+bogus"], ["regression+regression"], [""]]
)
def test_amend_replace_still_refuses_unknown_roles(roles):
    card = {
        "work_kind": "bugfix",
        "validation": ["python -m pytest -q tests/old.py"],
        "validation_roles": ["generic"],
    }
    with pytest.raises(ValueError, match="^validation_amendment_roles_invalid$"):
        task_store.apply_validation_amendment_mode(
            card, [BUGFIX], mode="replace", roles=roles
        )


def test_declared_validation_run_keeps_legacy_combined_performance_card():
    # A performance card persisted before the create-time rule still runs its
    # declared validation; the rule guards create, convert and amend only.
    from types import SimpleNamespace

    from aiworkhub import process_launcher_validation

    rows = process_launcher_validation.run_declared_validations(
        SimpleNamespace(request_id="r", path="w", repo="r"),
        {
            "work_kind": "performance",
            "validation": [BASELINE],
            "validation_roles": ["baseline+delta"],
        },
        {},
        run_validations=lambda _ws, commands, **_route: [
            {"command": command, "returncode": 0} for command in commands
        ],
        route_resolver=lambda _metadata: {},
        baseline_comparer=lambda *_args: [],
    )
    assert [row["behavioral_role"] for row in rows] == ["baseline+delta"]
