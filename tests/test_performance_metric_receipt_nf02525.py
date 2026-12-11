"""NF-2026-02525 slice 1: the performance receipt is named, not guessed.

A performance card used to end ``behavioral_gate_failed:performance_metric_
receipt_invalid`` with nothing telling the worker or the manager which
receipt the gate wants. The schema now lives once in ``quality_evidence``;
every refusal names the role, the count or field at fault and that schema,
and a work_kind=performance worker prompt carries the same schema after
TASK_CONTRACT_JSON, never inside the task-independent stable prefix.
The gate's pass/fail decisions are unchanged.
"""

from __future__ import annotations

import json

import pytest

from aiworkhub import process_launcher_research_prompt as plrp
from aiworkhub import process_launcher_validation as plv
from aiworkhub import quality_evidence as qe
from aiworkhub import runtime_adapters

SCHEMA = qe.PERFORMANCE_METRIC_RECEIPT_SCHEMA
PREFIX = qe._PERFORMANCE_METRIC_PREFIX
CAP = 300  # enforce_behavioral_gate's reason window

AUTHORITY = {
    "work_kind": "performance",
    "validation": ["python bench.py --baseline", "python bench.py --candidate"],
    "validation_roles": ["baseline", "delta"],
}
BASELINE_OK = {"metric": "latency", "unit": "ms", "value": 100}
DELTA_OK = {
    "metric": "latency",
    "unit": "ms",
    "value": 104,
    "direction": "lower",
    "max_regression_percent": 5,
}


def _line(payload: object) -> str:
    return PREFIX + " " + json.dumps(payload)


def _receipt(command: str, role: str, stdout: str) -> dict[str, object]:
    return {
        "command": command,
        "declared_command": command,
        "behavioral_role": role,
        "returncode": 0,
        "timed_out": False,
        "stdout_head": stdout,
        "stdout_tail": stdout,
        "stdout_truncated": False,
    }


def _gate(baseline_stdout: str, delta_stdout: str) -> dict[str, object]:
    baseline_command, delta_command = AUTHORITY["validation"]
    return qe.evaluate_behavioral_gate(
        AUTHORITY,
        [
            _receipt(baseline_command, "baseline", baseline_stdout),
            _receipt(delta_command, "delta", delta_stdout),
        ],
    )


def test_schema_is_one_public_constant_built_from_the_parser_limits() -> None:
    assert isinstance(SCHEMA, str)
    assert SCHEMA.startswith("1 stdout line " + PREFIX + " {")
    for token in (
        '"metric":str<=128B',
        '"unit":str<=64B',
        '"value":finite>=0',
        '"direction":"lower"|"higher"(delta)',
        '"max_regression_percent":0-100(delta,opt)',
        "per baseline/delta command",
        "<=2048B",
        "pytest -s",
    ):
        assert token in SCHEMA
    assert qe._PERFORMANCE_METRIC_MAX_PAYLOAD_BYTES == 2048
    assert qe._PERFORMANCE_METRIC_MAX_NAME_BYTES == 128
    assert qe._PERFORMANCE_METRIC_MAX_UNIT_BYTES == 64


def test_green_pair_still_passes_unchanged() -> None:
    gate = _gate(_line(BASELINE_OK), _line(DELTA_OK))
    assert gate["passed"] is True
    assert gate["reason"] == ""
    assert gate["measurements"]["threshold"] == 105.0


@pytest.mark.parametrize(
    ("baseline_stdout", "delta_stdout", "expected"),
    [
        # the measured incident: parity tests pass but print no metric line
        (
            "68 passed, 3 skipped",
            _line(DELTA_OK),
            "performance_metric_receipt_invalid:role=baseline:found=0:expected=",
        ),
        (
            _line(BASELINE_OK),
            _line(DELTA_OK) + "\n" + _line(DELTA_OK),
            "performance_metric_receipt_invalid:role=delta:found=2:expected=",
        ),
        (
            _line(BASELINE_OK),
            PREFIX + " " + json.dumps({**DELTA_OK, "pad": "x" * 2100}),
            "performance_metric_receipt_invalid:role=delta:found=1:payload_bytes=",
        ),
        (
            PREFIX + " {not json",
            _line(DELTA_OK),
            "performance_metric_json_invalid:role=baseline:expected=",
        ),
        (
            PREFIX + " [1, 2]",
            _line(DELTA_OK),
            "performance_metric_object_required:role=baseline:expected=",
        ),
        (
            _line({**BASELINE_OK, "metric": ""}),
            _line(DELTA_OK),
            "performance_metric_name_invalid:role=baseline:field=metric:expected=",
        ),
        (
            _line(BASELINE_OK),
            _line({**DELTA_OK, "unit": "u" * 65}),
            "performance_metric_unit_invalid:role=delta:field=unit:expected=",
        ),
        (
            _line({**BASELINE_OK, "value": "fast"}),
            _line(DELTA_OK),
            "performance_metric_value_invalid:role=baseline:field=value:expected=",
        ),
        (
            _line(BASELINE_OK),
            _line({**DELTA_OK, "value": -1}),
            "performance_metric_value_invalid:role=delta:field=value:expected=",
        ),
        (
            _line(BASELINE_OK),
            _line({**DELTA_OK, "unit": "s"}),
            "performance_metric_identity_mismatch:role=delta:field=unit:expected=",
        ),
        (
            _line(BASELINE_OK),
            _line({k: v for k, v in DELTA_OK.items() if k != "direction"}),
            "performance_metric_direction_invalid:role=delta:field=direction:expected=",
        ),
        (
            _line(BASELINE_OK),
            _line({**DELTA_OK, "max_regression_percent": 101}),
            "performance_metric_tolerance_invalid:role=delta:"
            "field=max_regression_percent:expected=",
        ),
    ],
)
def test_refusal_names_role_count_or_field_and_the_schema(
    baseline_stdout: str, delta_stdout: str, expected: str
) -> None:
    gate = _gate(baseline_stdout, delta_stdout)
    reason = str(gate["reason"])

    assert gate["applicable"] is True
    assert gate["passed"] is False
    assert reason.startswith(expected)
    assert reason.endswith(":expected=" + SCHEMA)
    # The leading token is the pre-existing reason, so prefix matches hold.
    assert reason.split(":", 1)[0] == expected.split(":", 1)[0]
    # The whole refusal, schema included, fits the enforce window.
    assert len(reason) <= CAP


@pytest.mark.parametrize(
    ("baseline_stdout", "delta_stdout"),
    [
        ("68 passed, 3 skipped", "111 passed"),
        (_line(BASELINE_OK), _line({**DELTA_OK, "max_regression_percent": True})),
        (_line(BASELINE_OK), PREFIX + " " + json.dumps({**DELTA_OK, "pad": "x" * 9000})),
    ],
)
def test_enforce_keeps_reason_role_and_schema_inside_the_window(
    baseline_stdout: str, delta_stdout: str
) -> None:
    baseline_command, delta_command = AUTHORITY["validation"]
    receipts = [
        _receipt(baseline_command, "baseline", baseline_stdout),
        _receipt(delta_command, "delta", delta_stdout),
    ]
    quality_gate: dict[str, object] = {}
    with pytest.raises(plv.WorkspaceError) as exc:
        plv.enforce_behavioral_gate(AUTHORITY, receipts, quality_gate)
    message = str(exc.value)
    reason = str(quality_gate["behavioral_gate"]["reason"])

    assert message.endswith("behavioral_gate_failed:" + reason)
    assert ":role=" in message
    assert message.endswith(SCHEMA)


def test_existing_bare_reasons_are_unchanged() -> None:
    regression = _gate(
        _line(BASELINE_OK),
        _line({**DELTA_OK, "value": 120}),
    )
    assert regression["passed"] is False
    assert regression["reason"] == "performance_regression_exceeds_threshold"
    assert regression["measurements"]["candidate"] == 120.0

    baseline_command, delta_command = AUTHORITY["validation"]
    truncated = qe.evaluate_behavioral_gate(
        AUTHORITY,
        [
            {**_receipt(baseline_command, "baseline", _line(BASELINE_OK)), "stdout_truncated": True},
            _receipt(delta_command, "delta", _line(DELTA_OK)),
        ],
    )
    assert truncated["reason"] == "performance_metric_stdout_truncated"


def _card(work_kind: str) -> dict[str, object]:
    return {
        "objective": "speed up the parser",
        "allowed_writes": ["src/parser.c"],
        "validation": list(AUTHORITY["validation"]),
        "validation_roles": list(AUTHORITY["validation_roles"]),
        "work_kind": work_kind,
    }


def _prompt(card: dict[str, object], adapter_id: str | None) -> str:
    return plrp.build_worker_prompt(
        task_id="T1",
        runner="claude_worker",
        topic="coding",
        card=card,
        adapter_id=adapter_id,
    )


@pytest.mark.parametrize("adapter_id", [None, "claude_cli"])
def test_performance_prompt_carries_the_schema_after_the_contract(
    adapter_id: str | None,
) -> None:
    performance = _prompt(_card("performance"), adapter_id)
    bugfix = _prompt(_card("bugfix"), adapter_id)

    marker = "\nEND_TASK_CONTRACT_JSON"
    assert SCHEMA in performance
    assert "PERFORMANCE_METRIC_RECEIPT" in performance
    assert performance.index(SCHEMA) > performance.index(marker)
    assert SCHEMA not in bugfix
    assert "PERFORMANCE_METRIC_RECEIPT" not in bugfix

    # The task-independent stable prefix is byte-identical for both cards.
    perf_prefix = runtime_adapters.render_adapter_worker_runtime_policy(
        adapter_id, card=_card("performance")
    )
    bugfix_prefix = runtime_adapters.render_adapter_worker_runtime_policy(
        adapter_id, card=_card("bugfix")
    )
    assert perf_prefix == bugfix_prefix
    assert SCHEMA not in perf_prefix
    assert performance.startswith(perf_prefix + "\n\nTASK_CONTRACT_JSON:\n")
    assert bugfix.startswith(bugfix_prefix + "\n\nTASK_CONTRACT_JSON:\n")
    head = performance.index("\n\nTASK_CONTRACT_JSON:\n")
    assert performance[:head] == bugfix[: bugfix.index("\n\nTASK_CONTRACT_JSON:\n")]


def test_receipt_block_follows_the_gate_work_kind_spelling() -> None:
    render = qe.render_performance_metric_receipt_block
    assert render(None) == ""
    assert render("") == ""
    assert render("generic") == ""
    assert render("bugfix") == ""
    # The gate's own normalizer reads " Performance " as performance, so the
    # prompt does too: one spelling rule, owned by quality_evidence.
    assert qe._work_kind_token(" Performance ") == qe.WORK_KIND_PERFORMANCE
    block = render(" Performance ")
    assert block.startswith("\n\nPERFORMANCE_METRIC_RECEIPT")
    assert block.endswith(SCHEMA)
    assert _prompt({}, None).count("PERFORMANCE_METRIC_RECEIPT") == 0
    assert plrp.build_worker_prompt(
        task_id="T1", runner="claude_worker", topic="coding", card=None
    ).count("PERFORMANCE_METRIC_RECEIPT") == 0
