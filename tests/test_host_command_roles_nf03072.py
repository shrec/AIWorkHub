"""NF-2026-03072: a host-commands-only card carries validation roles.

On a Windows host a Flutter/Dart card keeps its checks in ``host_commands``
(``validation`` empty, ``validation_exemption=host_commands_only``). Its
``validation_roles`` align one-to-one with ``host_commands``
(``quality_evidence.behavioral_contract_rows``), so a bugfix card is created,
and the behavioral gate defers every role to the host stage through the
existing ``pending_host_measurement`` path; it is never passed by the deferral.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, host_validation_stage, quality_evidence, task_store  # noqa: E402
from aiworkhub.task_templates import (  # noqa: E402
    DART_FLUTTER_TEMPLATE_NAME,
    TaskTemplateError,
    classify_task_card,
    expand_template,
    template_provenance_payload,
)

HOST_PYTEST = [["python", "-m", "pytest", "-q", "tests/test_example.py"]]
FLUTTER_ARGV = [["flutter", "analyze"], ["flutter", "test"]]
DART_WRITES = ["lib/main.dart", "test/widget_test.dart"]
ESCAPE = "audited_custom_unclassified"
PENDING = quality_evidence.BEHAVIORAL_PENDING_HOST_MEASUREMENT


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    for relative in ("src/example.py", "tests/test_example.py"):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("VALUE = 1\n", encoding="utf-8")
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {
            "provider": "claude",
            "session_id": "5be44029-03da-4683-aae3-c68ecb07b1a4",
            "window_id": "claude_vscode_123",
        },
    )
    return root


def _create(task_id: str, **overrides):
    kwargs = {
        "task_id": task_id,
        "title": "Host-measured change",
        "runner": "claude_worker",
        "topic": "coding",
        "objective": "Change the module; the coordinator measures it on the host.",
        "acceptance": ["The host stage passes."],
        "allowed_writes": ["src/example.py"],
        "required_outputs": ["src/example.py"],
        "custom_template_escape": ESCAPE,
    }
    kwargs.update(overrides)
    return core.create_task(**kwargs)


def _card(result) -> dict:
    assert result["ok"] is True, result
    return json.loads(result["stdout"])


def _host_card(host_commands, roles, work_kind="bugfix") -> dict:
    return {
        "validation": [],
        "host_commands": host_commands,
        "validation_roles": roles,
        "work_kind": work_kind,
    }


def _row(returncode=0, stdout_tail="", **extra) -> dict:
    return {"returncode": returncode, "stdout_tail": stdout_tail, **extra}


def _refusal(card: dict, rows: list | None, state: str = "passed") -> str:
    gate = quality_evidence.evaluate_behavioral_gate(card, [])
    evidence = {"quality_gate": {"behavioral_gate": gate}}
    result = {"state": state, "host_commands": rows} if rows is not None else None
    return host_validation_stage.behavioral_host_refusal(card, evidence, result)


# --- 1. the rows a card's roles describe --------------------------------------


def test_rows_are_validation_or_the_joined_host_argv():
    rows = quality_evidence.behavioral_contract_rows
    assert rows({"validation": ["python -m pytest -q"], "host_commands": FLUTTER_ARGV}) == [
        "python -m pytest -q"
    ]
    assert rows({"validation": [], "host_commands": FLUTTER_ARGV}) == ["flutter analyze", "flutter test"]
    assert rows({"validation": [], "host_commands": [["C:\\sdk\\flutter.bat", "test"]]}) == [
        "'C:\\sdk\\flutter.bat' test"
    ]
    for absent in (None, [], "flutter test", [["flutter", 1]], [[]]):
        assert rows({"validation": [], "host_commands": absent}) == []
    with pytest.raises(ValueError, match="^behavioral_host_only_performance_unsupported$"):
        rows({"validation": [], "host_commands": FLUTTER_ARGV, "work_kind": "performance"})
    # A card with validation rows is never affected, whatever its work kind.
    assert rows({"validation": ["a", "b"], "host_commands": FLUTTER_ARGV, "work_kind": "performance"}) == [
        "a",
        "b",
    ]


# --- 2. create ----------------------------------------------------------------


@pytest.mark.parametrize("windows_host", [False, True])
def test_windows_bugfix_template_card_is_created_with_aligned_roles(repo, windows_host):
    card = expand_template(
        DART_FLUTTER_TEMPLATE_NAME, production_paths=DART_WRITES, work_kind="bugfix", windows_host=windows_host
    )
    sandbox = expand_template(
        DART_FLUTTER_TEMPLATE_NAME, production_paths=DART_WRITES, work_kind="bugfix", windows_host=False
    )
    # Both layouts carry the same roles for the same two rows.
    assert card["validation_roles"] == sandbox["validation_roles"] == ["reproduction", "regression"]
    provenance = template_provenance_payload(card, classification_reason="explicit_template")
    created = _card(
        _create(
            f"TASK_DART_BUGFIX_{int(windows_host)}",
            allowed_writes=card["allowed_writes"],
            required_outputs=card["required_outputs"],
            read_first=card["read_first"],
            validation=card["validation"],
            validation_roles=card["validation_roles"],
            work_kind="bugfix",
            task_type=card["task_type"],
            template_provenance=provenance,
            custom_template_escape=None,
            windows_host=windows_host,
            **({"host_commands": card["host_commands"]} if "host_commands" in card else {}),
        )
    )
    assert created["validation_roles"] == ["reproduction", "regression"]
    if windows_host:
        assert created["validation"] == []
        assert created["host_commands"] == FLUTTER_ARGV


def test_bugfix_host_only_card_without_roles_is_refused_as_before(repo):
    result = _create("TASK_HOST_BUGFIX_NOROLES", host_commands=HOST_PYTEST, work_kind="bugfix")
    assert result["ok"] is False
    assert result["stderr"].startswith("behavioral_validation_roles_missing:reproduction,regression")
    assert task_store.get_task(repo, "TASK_HOST_BUGFIX_NOROLES") is None


def test_bugfix_host_only_card_with_wrong_role_length_is_refused(repo):
    result = _create(
        "TASK_HOST_BUGFIX_LEN",
        host_commands=HOST_PYTEST,
        work_kind="bugfix",
        validation_roles=["reproduction", "regression"],
    )
    assert result["ok"] is False
    assert result["stderr"].startswith("validation_roles_length_mismatch:expected=1:supplied=2")


def test_bugfix_host_only_card_with_one_combined_role_is_created(repo):
    created = _card(
        _create(
            "TASK_HOST_BUGFIX_OK",
            host_commands=HOST_PYTEST,
            work_kind="bugfix",
            validation_roles=["reproduction+regression"],
        )
    )
    assert created["validation"] == []
    assert created["validation_roles"] == ["reproduction+regression"]


def test_performance_host_only_card_is_refused_by_name(repo):
    result = _create(
        "TASK_HOST_PERF",
        host_commands=[*HOST_PYTEST, ["python", "-m", "pytest", "tests/test_example.py"]],
        work_kind="performance",
        validation_roles=["baseline", "delta"],
    )
    assert result["ok"] is False
    assert result["stderr"].startswith("behavioral_host_only_performance_unsupported")


def test_generic_host_only_card_still_stores_no_roles(repo):
    created = _card(_create("TASK_HOST_GENERIC", host_commands=HOST_PYTEST))
    assert created["validation_roles"] == []
    assert created["work_kind"] == "generic"


# --- 3. the behavioral gate ---------------------------------------------------


def test_host_only_bugfix_gate_is_pending_host_measurement_never_passed():
    card = _host_card(FLUTTER_ARGV, ["reproduction", "regression"])
    gate = quality_evidence.evaluate_behavioral_gate(card, [])
    assert gate["passed"] is False
    assert gate["applicable"] is True
    assert quality_evidence.behavioral_gate_awaits_host(gate)
    assert gate["reason"] == quality_evidence.BEHAVIORAL_PENDING_REASON_PREFIX + "regression,reproduction"
    assert gate[PENDING] == ["regression", "reproduction"]
    assert [check[PENDING] for check in gate["checks"]] == [
        {"host_stage_command": "flutter analyze", "host_only": True},
        {"host_stage_command": "flutter test", "host_only": True},
    ]
    assert all(check["passed"] is False for check in gate["checks"])


def test_host_only_generic_gate_stays_not_applicable():
    for roles in ([], ["generic", "generic"]):
        gate = quality_evidence.evaluate_behavioral_gate(_host_card(FLUTTER_ARGV, roles, "generic"), [])
        assert gate["applicable"] is False
        assert gate["passed"] is None
        assert gate["reason"] == "generic_work_kind"
        assert gate["checks"] == []


def test_authority_without_host_commands_keeps_generic_empty_and_bugfix_failed():
    # The run metadata may carry validation, validation_roles and work_kind but
    # not host_commands: a generic Windows Dart card stays not applicable, and a
    # bugfix card fails closed (never pending, never passed).
    card = expand_template(DART_FLUTTER_TEMPLATE_NAME, production_paths=DART_WRITES, windows_host=True)
    authority = {key: card[key] for key in ("validation", "validation_roles", "work_kind")}
    gate = quality_evidence.evaluate_behavioral_gate(authority, [])
    assert gate["applicable"] is False
    assert gate["passed"] is None
    assert gate["checks"] == []
    bugfix = {"validation": [], "validation_roles": ["reproduction", "regression"], "work_kind": "bugfix"}
    gate = quality_evidence.evaluate_behavioral_gate(bugfix, [])
    assert gate["passed"] is False
    assert gate["reason"].startswith("validation_roles_length_mismatch:")
    assert not quality_evidence.behavioral_gate_awaits_host(gate)


def test_host_only_performance_gate_is_refused_by_name():
    gate = quality_evidence.evaluate_behavioral_gate(
        _host_card(FLUTTER_ARGV, ["baseline", "delta"], "performance"), []
    )
    assert gate["passed"] is False
    assert gate["reason"] == quality_evidence.BEHAVIORAL_HOST_ONLY_PERFORMANCE_REFUSAL
    assert not quality_evidence.behavioral_gate_awaits_host(gate)


def test_host_only_gate_with_sandbox_receipts_is_a_count_mismatch():
    gate = quality_evidence.evaluate_behavioral_gate(
        _host_card(FLUTTER_ARGV, ["reproduction", "regression"]), [{"command": "x", "returncode": 0}]
    )
    assert gate["passed"] is False
    assert gate["reason"] == "behavioral_validation_receipt_count_mismatch"


def test_cards_with_validation_rows_are_unchanged():
    card = {
        "validation": ["python -m pytest -q tests/test_a.py"],
        "host_commands": FLUTTER_ARGV,
        "validation_roles": ["reproduction+regression"],
        "work_kind": "bugfix",
    }
    receipt = {
        "command": "python -m pytest -q tests/test_a.py",
        "returncode": 0,
        "stdout_tail": "2 passed in 0.10s",
    }
    gate = quality_evidence.evaluate_behavioral_gate(card, [receipt])
    assert gate["passed"] is True
    assert PENDING not in gate["checks"][0]


# --- 4. accept: the host stage measures each role ------------------------------


def test_passed_host_stage_satisfies_every_role():
    card = _host_card(FLUTTER_ARGV, ["reproduction", "regression"])
    assert _refusal(card, [_row(), _row()]) == ""


def test_red_missing_or_timed_out_rows_name_the_role_and_cause():
    card = _host_card(FLUTTER_ARGV, ["reproduction", "regression"])
    prefix = host_validation_stage.BEHAVIORAL_HOST_REFUSAL_PREFIX + quality_evidence.BEHAVIORAL_HOST_FAILED_REASON_PREFIX
    assert _refusal(card, [_row(), _row(returncode=1)]) == prefix + "regression:host_red"
    assert _refusal(card, [_row()]) == prefix + "regression:host_row_missing"
    assert _refusal(card, [_row(timed_out=True), _row()]) == prefix + "reproduction:host_red"
    assert _refusal(card, [_row(stalled=True), _row()]) == prefix + "reproduction:host_red"
    # No passed stage supplies no rows: every role stays unmeasured.
    both_missing = prefix + "regression:host_row_missing,reproduction:host_row_missing"
    assert _refusal(card, [_row(), _row()], state="failed") == both_missing
    assert _refusal(card, None) == both_missing


def test_a_row_whose_argv_does_not_match_its_position_is_not_used():
    card = _host_card(FLUTTER_ARGV, ["reproduction", "regression"])
    gate = quality_evidence.evaluate_behavioral_gate(card, [])
    swapped = {**card, "host_commands": [["flutter", "test"], ["flutter", "analyze"]]}
    refusal = host_validation_stage.behavioral_host_refusal(
        swapped, {"quality_gate": {"behavioral_gate": gate}}, {"state": "passed", "host_commands": [_row(), _row()]}
    )
    assert refusal.endswith("regression:host_row_missing,reproduction:host_row_missing")


def test_pytest_host_row_needs_a_passed_test_non_pytest_needs_exit_zero():
    card = _host_card(HOST_PYTEST, ["reproduction+regression"])
    prefix = host_validation_stage.BEHAVIORAL_HOST_REFUSAL_PREFIX + quality_evidence.BEHAVIORAL_HOST_FAILED_REASON_PREFIX
    assert _refusal(card, [_row(stdout_tail="3 passed in 0.12s")]) == ""
    assert _refusal(card, [_row(stdout_tail="3 skipped in 0.12s")]) == (
        prefix + "reproduction+regression:host_no_tests_passed"
    )
    assert _refusal(card, [_row(stdout_tail="")]) == prefix + "reproduction+regression:host_no_summary"
    flutter = _host_card([["flutter", "test"]], ["reproduction+regression"])
    assert _refusal(flutter, [_row(stdout_tail="All tests passed!")]) == ""
    assert _refusal(flutter, [_row(returncode=1)]) == prefix + "reproduction+regression:host_red"


def test_env_skip_routed_checks_keep_host_no_summary():
    check = {
        "index": 0,
        "role": "regression",
        "command": "flutter test",
        PENDING: {"host_stage_command": "flutter test"},
    }
    verdict = quality_evidence._host_measurement(check, _row())
    assert verdict == {"satisfied": False, "reason": "host_no_summary", "returncode": 0}
    host_only = {**check, PENDING: {"host_stage_command": "flutter test", "host_only": True}}
    assert quality_evidence._host_measurement(host_only, _row())["satisfied"] is True


# --- 5. template layouts authenticate ------------------------------------------


def _persisted(card: dict) -> dict:
    return {
        key: card[key]
        for key in (
            "allowed_writes",
            "required_outputs",
            "validation",
            "validation_roles",
            "work_kind",
            "read_only",
            "read_first",
            "minimality_contract",
        )
    }


@pytest.mark.parametrize("work_kind", [None, "bugfix"])
def test_windows_layout_with_roles_authenticates(work_kind):
    card = expand_template(
        DART_FLUTTER_TEMPLATE_NAME, production_paths=DART_WRITES, work_kind=work_kind, windows_host=True
    )
    assert len(card["validation_roles"]) == 2
    provenance = template_provenance_payload(card, classification_reason="explicit_template")
    persisted = _persisted(card)
    assert classify_task_card(**persisted, template_provenance=provenance) == provenance
    classified = classify_task_card(**{k: v for k, v in persisted.items() if k != "minimality_contract"})
    assert classified["template_name"] == DART_FLUTTER_TEMPLATE_NAME


def test_windows_card_stored_before_this_change_with_empty_roles_authenticates():
    card = expand_template(DART_FLUTTER_TEMPLATE_NAME, production_paths=DART_WRITES, windows_host=True)
    assert set(card["validation_roles"]) == {"generic"}
    legacy = {**card, "validation_roles": []}
    provenance = template_provenance_payload(legacy, classification_reason="explicit_template")
    persisted = _persisted(legacy)
    assert classify_task_card(**persisted, template_provenance=provenance) == provenance
    classified = classify_task_card(**{k: v for k, v in persisted.items() if k != "minimality_contract"})
    assert classified["template_name"] == DART_FLUTTER_TEMPLATE_NAME
    # Only the empty legacy list is accepted; any other mismatch is not.
    forged = {**card, "validation_roles": ["generic"]}
    forged_provenance = template_provenance_payload(forged, classification_reason="explicit_template")
    with pytest.raises(TaskTemplateError):
        classify_task_card(**_persisted(forged), template_provenance=forged_provenance)
    # The legacy allowance never applies to the sandbox layout.
    sandbox = expand_template(DART_FLUTTER_TEMPLATE_NAME, production_paths=DART_WRITES, windows_host=False)
    stripped = {**sandbox, "validation_roles": []}
    stripped_provenance = template_provenance_payload(stripped, classification_reason="explicit_template")
    with pytest.raises(TaskTemplateError):
        classify_task_card(**_persisted(stripped), template_provenance=stripped_provenance)
