"""NF-2026-02620: routed env-skip role rows are measured by the host stage.

Measured 2026-12-11: a bugfix card whose reproduction/regression pytest rows
passed 0 tests -- every test env-skipped in the AppContainer lane and already
routed to the host stage (``env_skip_candidate_authored`` +
``host_stage_command``) -- ended ``validation_failed`` with
``behavioral_gate_failed:behavioral_evidence_unmeasured:<roles>``, so the host
stage never measured them.  These tests drive the real gate, the real lane
audit that shapes the receipts, the review-ready enforcement and the
accept-time host-stage fold.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import host_validation_stage as hvs
from aiworkhub import process_launcher_validation, quality_evidence, validation_skip_audit
from aiworkhub.worker_workspace import WorkspaceError

_REPRO = "python -m pytest -p no:cacheprovider -q tests/test_repro_nf.py"
_REGRESS = "python -m pytest -p no:cacheprovider -q tests/test_regress_nf.py"
_ENV_REASON = "native git cwd probe requires host (not available in the lane)"
_CHANGED = ("src/pkg/module.py", "tests/test_repro_nf.py", "tests/test_regress_nf.py")
_AUTHORITY: dict[str, Any] = {
    "work_kind": "bugfix",
    "validation": [_REPRO, _REGRESS],
    "validation_roles": ["reproduction", "regression"],
}


def _lane_row(command: str, role: str, output: str, *, skipped: int) -> dict[str, Any]:
    """One lane row, audited by the lane's own env-skip entry point."""
    row = {
        "command": command,
        "declared_command": command,
        "behavioral_role": role,
        "returncode": 0,
        "timed_out": False,
        "stdout_head": output,
        "stdout_tail": output,
        "stdout_truncated": False,
        "pytest_outcomes": {"skipped": skipped},
    }
    return validation_skip_audit.apply_env_skip_audit(
        row, output, changed_paths=lambda: list(_CHANGED)
    )


def _env_skipped_output(path: str, count: int) -> str:
    return f"SKIPPED [{count}] {path}:12: {_ENV_REASON}\n===== {count} skipped in 0.20s =====\n"


def _measured_rows() -> list[dict[str, Any]]:
    return [
        _lane_row(
            _REPRO, "reproduction", _env_skipped_output("tests/test_repro_nf.py", 3), skipped=3
        ),
        _lane_row(
            _REGRESS, "regression", _env_skipped_output("tests/test_regress_nf.py", 5), skipped=5
        ),
    ]


# ------------------------------------------------------------- review_ready


def test_measured_receipts_carry_the_routing_evidence() -> None:
    for row in _measured_rows():
        assert row["returncode"] == 0
        assert row[validation_skip_audit.ENV_SKIP_CANDIDATE_CHANGED]
        assert row[validation_skip_audit.ENV_SKIP_CANDIDATE_AUTHORED]
        assert row["env_skipped_tests"]
        assert row[validation_skip_audit.HOST_STAGE_COMMAND] == row["declared_command"]


def test_routed_env_skip_rows_are_pending_host_measurement_not_unmeasured() -> None:
    gate = quality_evidence.evaluate_behavioral_gate(_AUTHORITY, _measured_rows())

    # Before NF-2026-02620: "behavioral_evidence_unmeasured:regression,reproduction".
    assert gate["passed"] is False
    assert gate["reason"] == (
        "behavioral_evidence_pending_host_measurement:regression,reproduction"
    )
    assert gate["pending_host_measurement"] == ["regression", "reproduction"]
    for check in gate["checks"]:
        assert "unmeasured" not in check
        assert check["passed"] is False
        assert check["pending_host_measurement"]["host_stage_command"] == check["command"]
        assert check["pytest_tally"]["passed"] == 0
    assert quality_evidence.behavioral_gate_awaits_host(gate) is True


def test_review_ready_enforcement_records_the_deferral_instead_of_raising() -> None:
    quality_gate: dict[str, Any] = {}

    gate = process_launcher_validation.enforce_behavioral_gate(
        _AUTHORITY, _measured_rows(), quality_gate
    )

    assert quality_gate["behavioral_gate"] is gate
    assert gate["passed"] is False
    assert gate["pending_host_measurement"] == ["regression", "reproduction"]


def _with_repro(row: dict[str, Any]) -> list[dict[str, Any]]:
    return [row, _measured_rows()[1]]


def _forged_unreadable(row: dict[str, Any]) -> dict[str, Any]:
    return {
        **row,
        "env_skipped_tests": [
            {"location": "", "count": 3, "reason": validation_skip_audit.SKIP_REASONS_UNREADABLE}
        ],
    }


def _without_host_command(row: dict[str, Any]) -> dict[str, Any]:
    forged = dict(row)
    forged.pop(validation_skip_audit.HOST_STAGE_COMMAND)
    return forged


@pytest.mark.parametrize(
    "variant",
    [
        pytest.param(
            lambda: _lane_row(
                _REPRO,
                "reproduction",
                "SKIPPED [1] tests/test_other_nf.py:30: needs os.name posix\n"
                "===== 1 skipped in 0.20s =====\n",
                skipped=1,
            ),
            id="only_non_environment_skips",
        ),
        pytest.param(lambda: _forged_unreadable(_measured_rows()[0]), id="unreadable_reasons"),
        pytest.param(lambda: _without_host_command(_measured_rows()[0]), id="no_host_command"),
        pytest.param(
            lambda: {**_measured_rows()[0], validation_skip_audit.HOST_STAGE_COMMAND: _REGRESS},
            id="foreign_host_command",
        ),
        pytest.param(
            lambda: {
                **_measured_rows()[0],
                "env_skipped_tests": [
                    {"location": "tests/test_repro_nf.py:12", "count": 3, "reason": "flaky"}
                ],
            },
            id="non_environment_reason",
        ),
    ],
)
def test_rows_not_fully_explained_by_routed_env_skips_stay_unmeasured(variant) -> None:
    gate = quality_evidence.evaluate_behavioral_gate(_AUTHORITY, _with_repro(variant()))

    assert gate["passed"] is False
    assert gate["reason"] == "behavioral_evidence_unmeasured:reproduction"
    assert gate["checks"][0]["unmeasured"] == "no_tests_passed"
    assert "pending_host_measurement" not in gate["checks"][0]
    with pytest.raises(
        WorkspaceError, match="behavioral_gate_failed:behavioral_evidence_unmeasured"
    ):
        process_launcher_validation.enforce_behavioral_gate(
            _AUTHORITY, _with_repro(variant()), {}
        )


def test_lane_withheld_unreadable_row_still_fails_as_today() -> None:
    withheld = _lane_row(_REPRO, "reproduction", "===== 3 skipped in 0.20s =====\n", skipped=3)
    assert withheld["returncode"] is None  # withheld, never routed

    gate = quality_evidence.evaluate_behavioral_gate(_AUTHORITY, _with_repro(withheld))

    assert gate["reason"] == "behavioral_evidence_failed:reproduction"
    assert not quality_evidence.behavioral_gate_awaits_host(gate)
    with pytest.raises(WorkspaceError, match="behavioral_gate_failed"):
        process_launcher_validation.enforce_behavioral_gate(
            _AUTHORITY, _with_repro(withheld), {}
        )


def test_failed_role_beside_a_pending_role_still_fails_review_ready() -> None:
    red = {
        "command": _REGRESS,
        "declared_command": _REGRESS,
        "behavioral_role": "regression",
        "returncode": 1,
        "timed_out": False,
        "stdout_tail": "===== 1 failed, 4 passed in 0.50s =====\n",
    }
    rows = [_measured_rows()[0], red]

    gate = quality_evidence.evaluate_behavioral_gate(_AUTHORITY, rows)

    assert gate["reason"] == "behavioral_evidence_failed:regression"
    with pytest.raises(WorkspaceError, match="behavioral_evidence_failed:regression"):
        process_launcher_validation.enforce_behavioral_gate(_AUTHORITY, rows, {})


# ------------------------------------------------------------ host fold


def _routed(rows: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    gate = quality_evidence.evaluate_behavioral_gate(_AUTHORITY, rows)
    evidence = {"validations": rows, "quality_gate": {"behavioral_gate": gate}}
    card = hvs.card_with_env_skip_host_commands(
        {"validation": list(_AUTHORITY["validation"])}, rows, evidence=evidence
    )
    return card, evidence, gate


def _host_result(
    card: dict[str, Any], outputs: list[str], *, returncodes: dict[int, int] | None = None
) -> dict[str, Any]:
    spec = hvs.parse_host_spec(card)
    assert spec is not None
    host_rows = [
        {
            "argv": [*argv, "-rs"],
            "returncode": (returncodes or {}).get(index, 0),
            "timed_out": False,
            "stdout_tail": output,
            "stderr_tail": "",
        }
        for index, (argv, output) in enumerate(zip(spec.commands, outputs))
    ]
    return {"state": "passed", "request_id": "req", "host_commands": host_rows}


def test_the_routed_rows_reach_the_host_stage_as_host_commands() -> None:
    card, _evidence, _gate = _routed(_measured_rows())
    spec = hvs.parse_host_spec(card)

    assert spec is not None and len(spec.commands) == 2


def test_host_measured_green_with_passed_tests_satisfies_every_role() -> None:
    card, evidence, gate = _routed(_measured_rows())
    result = _host_result(
        card, ["===== 3 passed in 0.40s =====\n", "===== 5 passed in 0.50s =====\n"]
    )

    assert hvs.behavioral_host_refusal(card, evidence, result) == ""
    folded = quality_evidence.fold_host_behavioral_measurement(
        gate, dict(enumerate(result["host_commands"]))
    )
    assert folded["passed"] is True
    assert folded["reason"] == ""
    assert folded["pending_host_measurement"] == []
    assert all(check["passed"] for check in folded["checks"])
    assert folded["checks"][0]["host_measurement"]["pytest_tally"]["passed"] == 3


def test_host_measured_zero_passed_fails_the_role_with_the_measured_reason() -> None:
    card, evidence, _gate = _routed(_measured_rows())
    result = _host_result(
        card,
        ["===== 3 skipped in 0.40s =====\n", "===== 5 passed in 0.50s =====\n"],
    )

    refusal = hvs.behavioral_host_refusal(card, evidence, result)

    assert refusal == (
        "behavioral_gate_failed:behavioral_evidence_host_failed:"
        "reproduction:host_no_tests_passed"
    )


def test_host_measured_red_fails_the_role() -> None:
    card, evidence, _gate = _routed(_measured_rows())
    result = _host_result(
        card,
        ["===== 3 passed in 0.40s =====\n", "===== 1 failed, 4 passed in 0.50s =====\n"],
        returncodes={1: 1},
    )

    refusal = hvs.behavioral_host_refusal(card, evidence, result)

    assert refusal.startswith("behavioral_gate_failed:behavioral_evidence_host_failed:")
    assert "regression:host_red" in refusal


@pytest.mark.parametrize(
    ("outputs", "expected"),
    [
        (["===== 3 passed in 0.40s =====\n"], "regression:host_row_missing"),
        (["===== 3 passed in 0.40s =====\n", "no summary here\n"], "regression:host_no_summary"),
    ],
)
def test_unmeasured_host_rows_keep_accept_refused(outputs: list[str], expected: str) -> None:
    card, evidence, _gate = _routed(_measured_rows())
    result = _host_result(card, outputs)

    refusal = hvs.behavioral_host_refusal(card, evidence, result)

    assert refusal.startswith("behavioral_gate_failed:")
    assert expected in refusal


def test_a_host_result_that_did_not_pass_never_satisfies_a_pending_role() -> None:
    card, evidence, _gate = _routed(_measured_rows())
    result = _host_result(
        card, ["===== 3 passed in 0.40s =====\n", "===== 5 passed in 0.50s =====\n"]
    )
    result["state"] = "failed"

    assert hvs.behavioral_host_refusal(card, evidence, result).startswith(
        "behavioral_gate_failed:"
    )
    assert hvs.behavioral_host_refusal(card, evidence, None).startswith(
        "behavioral_gate_failed:"
    )


def test_accept_refuses_a_pending_role_that_was_never_routed(tmp_path) -> None:
    gate = quality_evidence.evaluate_behavioral_gate(_AUTHORITY, _measured_rows())
    evidence = {"validations": [], "quality_gate": {"behavioral_gate": gate}}

    refusal = hvs.accept_step(
        tmp_path,
        {"validation": list(_AUTHORITY["validation"])},
        "req",
        "task",
        SimpleNamespace(path=None),
        evidence,
    )

    assert refusal.startswith("behavioral_gate_failed:behavioral_evidence_host_failed:")
    assert "host_row_missing" in refusal


def test_fold_is_a_no_op_without_pending_roles(tmp_path) -> None:
    rows = [
        {**_measured_rows()[0], "stdout_tail": "===== 2 passed in 0.10s =====\n",
         "stdout_head": "===== 2 passed in 0.10s =====\n"},
        {**_measured_rows()[1], "stdout_tail": "===== 2 passed in 0.10s =====\n",
         "stdout_head": "===== 2 passed in 0.10s =====\n"},
    ]
    gate = quality_evidence.evaluate_behavioral_gate(_AUTHORITY, rows)
    assert gate["passed"] is True
    evidence = {"validations": [], "quality_gate": {"behavioral_gate": gate}}

    assert hvs.behavioral_host_refusal({"validation": []}, evidence, None) == ""
    assert (
        hvs.accept_step(
            tmp_path,
            {"validation": list(_AUTHORITY["validation"])},
            "req",
            "task",
            SimpleNamespace(path=None),
            evidence,
        )
        == ""
    )


# --------------------------------------- NF-2026-03056: platform skip beside env-skips


def _platform_skip_rows() -> list[dict[str, Any]]:
    """Reproduction row: 2 routed env-skips plus 1 platform skip, 0 passed."""
    repro = _lane_row(
        _REPRO,
        "reproduction",
        "SKIPPED [2] tests/test_repro_nf.py:12: " + _ENV_REASON + "\n"
        "SKIPPED [1] tests/test_repro_nf.py:30: needs os.name posix\n"
        "===== 3 skipped in 0.20s =====\n",
        skipped=3,
    )
    return [repro, _measured_rows()[1]]


def test_platform_skip_beside_routed_env_skips_waits_for_the_host() -> None:
    rows = _platform_skip_rows()
    assert rows[0][validation_skip_audit.HOST_STAGE_COMMAND] == _REPRO

    gate = quality_evidence.evaluate_behavioral_gate(_AUTHORITY, rows)

    assert gate["reason"] == (
        "behavioral_evidence_pending_host_measurement:regression,reproduction"
    )
    assert "unmeasured" not in gate["checks"][0]
    assert gate["checks"][0]["pending_host_measurement"]["host_stage_command"] == _REPRO
    assert quality_evidence.behavioral_gate_awaits_host(gate) is True


def test_host_stage_refuses_a_platform_skip_row_that_passes_nothing_there() -> None:
    card, evidence, _gate = _routed(_platform_skip_rows())
    result = _host_result(
        card,
        ["===== 3 skipped in 0.40s =====\n", "===== 5 passed in 0.50s =====\n"],
    )

    assert hvs.behavioral_host_refusal(card, evidence, result) == (
        "behavioral_gate_failed:behavioral_evidence_host_failed:"
        "reproduction:host_no_tests_passed"
    )


def test_host_stage_accepts_a_platform_skip_row_that_passes_a_test_there() -> None:
    card, evidence, _gate = _routed(_platform_skip_rows())
    result = _host_result(
        card,
        ["===== 2 passed, 1 skipped in 0.40s =====\n", "===== 5 passed in 0.50s =====\n"],
    )

    assert hvs.behavioral_host_refusal(card, evidence, result) == ""


def _predicate(row: dict[str, Any], **tally: int) -> bool:
    return validation_skip_audit.routed_env_skip_explains(
        row, {"passed": 0, "skipped": 0, **tally}
    )


def test_routed_env_skip_explains_allows_extra_skips_but_not_fewer() -> None:
    row = _measured_rows()[0]  # one routed entry, count 3

    assert _predicate(row, skipped=3) is True
    assert _predicate(row, skipped=4) is True  # a platform skip beside the env-skips
    assert _predicate(row, skipped=2) is False  # entries claim more than pytest skipped


@pytest.mark.parametrize("outcome", ["passed", "failed", "error", "xfailed"])
def test_routed_env_skip_explains_still_refuses_any_other_outcome(outcome: str) -> None:
    assert _predicate(_measured_rows()[0], skipped=4, **{outcome: 1}) is False


def test_routed_env_skip_explains_refuses_a_capped_entry_list() -> None:
    row = _measured_rows()[0]
    entry = dict(row["env_skipped_tests"][0], count=1)
    capped = {
        **row,
        "env_skipped_tests": [dict(entry) for _ in range(validation_skip_audit.MAX_REPORTED_SKIPS)],
    }

    assert _predicate(capped, skipped=500) is False


def test_routed_env_skip_explains_refuses_an_unreadable_entry_beside_a_platform_skip() -> None:
    row = _forged_unreadable(_measured_rows()[0])

    assert _predicate(row, skipped=10) is False
