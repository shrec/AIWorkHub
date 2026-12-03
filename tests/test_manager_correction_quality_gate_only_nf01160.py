"""NF-2026-01160: a quality-gate-only validation_failed candidate is correctable.

Measured 2026-12-03 on needfix-NF-2026-00980: the candidate was
``validation_failed`` with every declared validation row green and only the
completion quality gate red. ``accept_preview`` validated a manager correction
carrying ``manager_measured`` (ok true) and still reported
``terminal_substatus_not_review_ready:validation_failed``, because the fold
admitted validation_failed only for the ``validation_failed`` origin, and that
origin was set only when a failed ``validation:<index>`` row was named -- which
a gate-only failure does not have.

These tests pair the REAL ``accept_preview`` and the REAL ``accept_review`` on
the same candidate (the NF-2026-01436 / NF-2026-01845 harness, imported, not
copied): both admit a measured correction of a gate-only candidate, both refuse
a correction carrying no measured evidence, and a candidate with a failed
declared row still requires that row named.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_accept_with_manager_correction_nf01436 as _nf01436  # noqa: E402
import test_manager_correction_validation_failed_nf01845 as _nf01845  # noqa: E402

from aiworkhub import (  # noqa: E402
    process_launcher,
    process_launcher_accept_review as par,
    task_store,
)

TARGET = _nf01436.TARGET
TASK_ID = _nf01436.TASK_ID
REQUEST_ID = _nf01436.REQUEST_ID
CORRECTED = _nf01436.CORRECTED

SUBSTATUS_BLOCKER = "terminal_substatus_not_review_ready"
REASON = "the manager's gate run measured the duplicated test def"
MEASURED = {
    "command": "npm --prefix vscode-extension test",
    "failing_output": "FAILED extension-regression: duplicate test def\n",
}
EVIDENCE_PATH = ".scratch/nf01160/gate.log"
EVIDENCE_BYTES = b"extension-regression: FAILED duplicate def\n"
EVIDENCE_DIGEST = hashlib.sha256(EVIDENCE_BYTES).hexdigest()
MANAGER_ID = f"manager:{EVIDENCE_PATH}@{EVIDENCE_DIGEST}"


def _all_green_rows() -> list[dict]:
    return [
        {"command": "python -m pytest -q tests/test_widget.py", "returncode": 0},
        {"command": "python -m ruff check src", "returncode": 0},
    ]


def _red_gate(evidence: dict) -> dict:
    gate = dict(evidence.get("quality_gate") or {})
    gate.update(
        {
            "schema_id": "aiworkhub.completion_quality_gate.v1",
            "passed": False,
            "blocking_checks": ["extension-regression"],
        }
    )
    return gate


def _gate_only_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, gate: bool = True
):
    """The NF-2026-01845 validation_failed card, every declared row green.

    ``gate=True`` seals a red completion quality gate (the measured case);
    ``gate=False`` drops the gate evidence, so nothing measured the red.
    """
    manager = _nf01845._validation_failed_env(tmp_path, monkeypatch)
    evidence = manager.cards[TASK_ID]["terminal_review"]["evidence"]
    evidence["validation"] = _all_green_rows()
    if gate:
        evidence["quality_gate"] = _red_gate(evidence)
    else:
        evidence.pop("quality_gate", None)
    _nf01845._persist_target_card(manager)
    path = manager.repo / EVIDENCE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(EVIDENCE_BYTES)
    return manager


def _measured_correction(**overrides) -> dict:
    payload = {
        "patch": _nf01436._patch(),
        "finding_ids": [],
        "manager_measured": dict(MEASURED),
        "reason": REASON,
    }
    payload.update(overrides)
    return {key: value for key, value in payload.items() if value is not None}


def _preview(manager, correction: dict) -> dict:
    return par.accept_preview(
        manager, REQUEST_ID, TASK_ID, manager_correction=correction
    )


def _kinds(preview: dict) -> list[str]:
    return [str(blocker.get("kind") or "") for blocker in preview["blockers"]]


def test_measured_fields_are_the_owner_vocabulary() -> None:
    assert set(MEASURED) == set(par.MANAGER_MEASURED_FIELDS)


@pytest.mark.parametrize("form", ["manager_measured", "manager_evidence"])
def test_preview_and_accept_both_admit_a_gate_only_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    manager = _gate_only_env(tmp_path, monkeypatch)
    assert par.quality_gate_only_failure(manager.cards[TASK_ID]["terminal_review"])
    correction = (
        _measured_correction()
        if form == "manager_measured"
        else _measured_correction(finding_ids=[MANAGER_ID], manager_measured=None)
    )

    preview = _preview(manager, correction)

    assert preview["ok"] is True, preview.get("error")
    assert preview["terminal_substatus"] == "validation_failed"
    assert preview["manager_correction"]["ok"] is True, preview["manager_correction"]
    assert preview["manager_correction"]["correction_origin"] == "validation_failed"
    assert SUBSTATUS_BLOCKER not in _kinds(preview), preview["blockers"]

    result = _nf01845._accept(manager, manager_correction=correction)

    assert result["ok"] is True, result.get("error")
    assert result["promoted_paths"] == [TARGET]
    assert (manager.repo / TARGET).read_text(encoding="utf-8") == CORRECTED
    receipt_correction = result["accepted_outcome_receipt"]["manager_correction"]
    assert receipt_correction["correction_origin"] == "validation_failed"
    # The task_engine guard admitted the validation_failed card: it finished.
    card = task_store.get_task(manager.repo, TASK_ID)
    assert card["status"] == "finished"


def test_correction_without_measured_evidence_is_refused_at_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _gate_only_env(tmp_path, monkeypatch)
    correction = _measured_correction(manager_measured=None)

    preview = _preview(manager, correction)

    assert preview["manager_correction"]["ok"] is False
    assert preview["manager_correction"]["reason"] == "finding_ids_empty"
    assert SUBSTATUS_BLOCKER in _kinds(preview)
    assert preview["blocked"] is True

    result = _nf01845._accept(manager, manager_correction=correction)

    assert result["ok"] is False
    assert result["error"] == "manager_correction_invalid:finding_ids_empty"
    _nf01845._assert_nothing_landed(manager)


def test_failed_declared_row_still_requires_the_row_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The NF-2026-01845 card: row 0 failed. A measured correction that names no
    # ``validation:<index>`` row is valid but does not admit the substatus.
    manager = _nf01845._validation_failed_env(tmp_path, monkeypatch)
    evidence = manager.cards[TASK_ID]["terminal_review"]["evidence"]
    evidence["quality_gate"] = _red_gate(evidence)
    _nf01845._persist_target_card(manager)
    assert not par.quality_gate_only_failure(manager.cards[TASK_ID]["terminal_review"])
    correction = _measured_correction()

    preview = _preview(manager, correction)

    assert preview["manager_correction"]["ok"] is True
    assert "correction_origin" not in preview["manager_correction"]
    assert SUBSTATUS_BLOCKER in _kinds(preview)

    result = _nf01845._accept(manager, manager_correction=correction)

    assert result["ok"] is False
    assert result["error"].startswith(SUBSTATUS_BLOCKER), result["error"]
    _nf01845._assert_nothing_landed(manager)


def test_gate_evidence_absent_is_not_a_gate_only_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _gate_only_env(tmp_path, monkeypatch, gate=False)
    assert not par.quality_gate_only_failure(manager.cards[TASK_ID]["terminal_review"])
    correction = _measured_correction()

    preview = _preview(manager, correction)

    assert SUBSTATUS_BLOCKER in _kinds(preview)

    result = _nf01845._accept(manager, manager_correction=correction)

    assert result["ok"] is False
    assert result["error"].startswith(SUBSTATUS_BLOCKER), result["error"]
    _nf01845._assert_nothing_landed(manager)


@pytest.mark.parametrize(
    ("rows", "gate", "expected"),
    [
        ([{"returncode": 0}], {"passed": False}, True),
        ([{"returncode": 0}], {"passed": True}, False),
        ([{"returncode": 0}], {"passed": None}, False),
        ([{"returncode": 0}], None, False),
        ([], {"passed": False}, False),
        ([{"returncode": None}], {"passed": False}, False),
        ([{"returncode": False}], {"passed": False}, False),
        ([{"returncode": 0, "timed_out": True}], {"passed": False}, False),
        ([{"returncode": 1}], {"passed": False}, False),
        (["not-a-row"], {"passed": False}, False),
    ],
)
def test_quality_gate_only_failure_is_fail_closed(
    rows: list, gate: dict | None, expected: bool
) -> None:
    evidence: dict = {"validation": rows}
    if gate is not None:
        evidence["quality_gate"] = gate
    terminal = {"substatus": "validation_failed", "evidence": evidence}
    assert par.quality_gate_only_failure(terminal) is expected
    assert par.quality_gate_only_failure({**terminal, "substatus": "review_ready"}) is False
    assert par.quality_gate_only_failure(None) is False


def test_correction_that_leaves_the_gate_red_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The corrected bytes still run the accept-time mechanical gate; a gate
    # that stays red refuses the accept and nothing lands.
    manager = _gate_only_env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        process_launcher,
        "quality_evidence",
        _nf01436._fake_quality_evidence(
            passed=False, blocking_checks=["extension-regression"]
        ),
    )

    result = _nf01845._accept(manager, manager_correction=_measured_correction())

    assert result["ok"] is False, result
    _nf01845._assert_nothing_landed(manager)


def test_one_admission_predicate_for_preview_and_accept() -> None:
    admitted = {"correction_origin": "validation_failed"}
    assert par.validation_failed_correction_admitted("validation_failed", admitted)
    assert not par.validation_failed_correction_admitted("validation_failed", None)
    assert not par.validation_failed_correction_admitted(
        "validation_failed", {"correction_origin": "manager_gate_evidence"}
    )
    assert not par.validation_failed_correction_admitted("worker_failed", admitted)
    fold = par.fold_accept_blockers(
        reviewers=[],
        reviewer_request_ids=None,
        risk_profile={"required_reviewer_lenses": []},
        terminal_substatus="validation_failed",
        manager_correction=admitted,
    )
    assert SUBSTATUS_BLOCKER not in [b["kind"] for b in fold["blockers"]]
