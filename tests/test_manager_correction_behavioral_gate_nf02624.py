"""NF-2026-02624: a behavioral-gate-only validation_failed candidate is correctable.

``enforce_behavioral_gate`` records a failed behavioral gate in
``quality_gate["behavioral_gate"]`` and raises ``behavioral_gate_failed``
WITHOUT flipping ``quality_gate.passed``. A candidate whose every declared
validation row is green and whose only red is that gate therefore had no
``validation:<index>`` row to name and was not a ``quality_gate.passed is
False`` case either, so a manager correction could not repair it.

These tests drive the real :func:`quality_gate_only_failure` predicate and the
real ``accept_review`` through the NF-2026-01436 / NF-2026-01845 harness
(imported, not copied):

* every row green + an applicable, unpassed behavioral gate that does not await
  the host is admitted, and a measured correction carries ``validation_failed``;
* a gate awaiting the host, or any red / unrun / timed-out row, is not;
* accept re-runs the behavioral gate on the corrected validations, so a
  correction that does not fix the gate still refuses and nothing lands.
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
    quality_evidence,
    task_store,
)
from aiworkhub.worker_workspace import WorkspaceError  # noqa: E402

TARGET = _nf01436.TARGET
TASK_ID = _nf01436.TASK_ID
CORRECTED = _nf01436.CORRECTED

SUBSTATUS_BLOCKER = "terminal_substatus_not_review_ready"
REASON = "the manager's gate run measured the missing behavioral measurement"
MEASURED = {
    "command": "npm --prefix vscode-extension test",
    "failing_output": "FAILED behavioral role: no measurement\n",
}
EVIDENCE_PATH = ".scratch/nf02624/gate.log"
EVIDENCE_BYTES = b"behavioral gate: role not measured\n"
EVIDENCE_DIGEST = hashlib.sha256(EVIDENCE_BYTES).hexdigest()
MANAGER_ID = f"manager:{EVIDENCE_PATH}@{EVIDENCE_DIGEST}"


def _green_rows() -> list[dict]:
    return [
        {"command": "python -m pytest -q tests/test_widget.py", "returncode": 0},
        {"command": "python -m ruff check src", "returncode": 0},
    ]


def _red_behavioral_gate() -> dict:
    return {"applicable": True, "passed": False, "reason": "role_not_measured:unit"}


def _awaiting_host_gate() -> dict:
    return {
        "applicable": True,
        "passed": False,
        "reason": quality_evidence.BEHAVIORAL_PENDING_REASON_PREFIX + "unit",
        quality_evidence.BEHAVIORAL_PENDING_HOST_MEASUREMENT: ["unit"],
    }


def _review(rows, behavioral, *, gate_passed: bool = True) -> dict:
    gate: dict = {"passed": gate_passed}
    if behavioral is not None:
        gate["behavioral_gate"] = behavioral
    return {
        "substatus": "validation_failed",
        "evidence": {"validation": rows, "quality_gate": gate},
    }


# --- the predicate ----------------------------------------------------------
def test_reproduction_green_rows_with_red_behavioral_gate_is_admitted() -> None:
    review = _review(_green_rows(), _red_behavioral_gate())

    assert par.quality_gate_only_failure(review) is True


def _row(returncode, **extra) -> dict:
    return {"command": "x", "returncode": returncode, **extra}


@pytest.mark.parametrize(
    "review",
    [
        pytest.param(_review(_green_rows(), _awaiting_host_gate()), id="awaits_host"),
        pytest.param(
            _review(_green_rows(), {"applicable": False, "passed": False}),
            id="not_applicable",
        ),
        pytest.param(
            _review(_green_rows(), {"applicable": True, "passed": True}),
            id="gate_passed",
        ),
        pytest.param(_review(_green_rows(), None), id="no_behavioral_gate"),
        pytest.param(_review(_green_rows(), "red"), id="behavioral_gate_not_a_mapping"),
        pytest.param(
            _review([_row(0), _row(1)], _red_behavioral_gate()), id="red_row"
        ),
        pytest.param(
            _review([_row(0), _row(None)], _red_behavioral_gate()), id="unrun_row"
        ),
        pytest.param(
            _review([_row(0), _row(0, timed_out=True)], _red_behavioral_gate()),
            id="timed_out_row",
        ),
        pytest.param(_review([], _red_behavioral_gate()), id="no_rows"),
    ],
)
def test_behavioral_branch_does_not_admit_other_shapes(review: dict) -> None:
    assert par.quality_gate_only_failure(review) is False


def test_behavioral_branch_needs_the_validation_failed_substatus() -> None:
    review = _review(_green_rows(), _red_behavioral_gate())
    review["substatus"] = "review_ready"

    assert par.quality_gate_only_failure(review) is False


def test_quality_gate_passed_false_still_admits_without_a_behavioral_gate() -> None:
    review = _review(_green_rows(), None, gate_passed=False)

    assert par.quality_gate_only_failure(review) is True


# --- accept -----------------------------------------------------------------
def _behavioral_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    rows: list[dict] | None = None,
    behavioral: dict | None = None,
):
    """The NF-2026-01845 validation_failed card, rows green, only the gate red."""
    manager = _nf01845._validation_failed_env(tmp_path, monkeypatch)
    evidence = manager.cards[TASK_ID]["terminal_review"]["evidence"]
    evidence["validation"] = rows if rows is not None else _green_rows()
    gate = dict(evidence.get("quality_gate") or {})
    gate["passed"] = True
    gate["behavioral_gate"] = (
        behavioral if behavioral is not None else _red_behavioral_gate()
    )
    evidence["quality_gate"] = gate
    _nf01845._persist_target_card(manager)
    path = manager.repo / EVIDENCE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(EVIDENCE_BYTES)
    return manager


def _measured_correction() -> dict:
    return {
        "patch": _nf01436._patch(),
        "finding_ids": [],
        "manager_measured": dict(MEASURED),
        "reason": REASON,
    }


def _evidence_correction() -> dict:
    return {
        "patch": _nf01436._patch(),
        "finding_ids": [MANAGER_ID],
        "reason": REASON,
    }


@pytest.mark.parametrize(
    "correction",
    [
        pytest.param(_measured_correction, id="manager_measured"),
        pytest.param(_evidence_correction, id="manager_evidence"),
    ],
)
def test_reproduction_manager_correction_lands_a_behavioral_gate_only_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, correction
) -> None:
    manager = _behavioral_env(tmp_path, monkeypatch)

    result = _nf01845._accept(manager, manager_correction=correction())

    assert result["ok"] is True, result.get("error")
    assert result["promoted_paths"] == [TARGET]
    assert (manager.repo / TARGET).read_text(encoding="utf-8") == CORRECTED
    recorded = result["accepted_outcome_receipt"]["manager_correction"]
    assert recorded["correction_origin"] == "validation_failed"
    assert task_store.get_task(manager.repo, TASK_ID)["status"] == "finished"


def test_correction_that_does_not_fix_the_behavioral_gate_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _behavioral_env(tmp_path, monkeypatch)

    def _still_red(card, validations, quality_gate):
        raise WorkspaceError("behavioral_gate_failed:role_not_measured:unit")

    monkeypatch.setattr(process_launcher, "_enforce_behavioral_gate", _still_red)

    result = _nf01845._accept(manager, manager_correction=_measured_correction())

    assert result["ok"] is False
    assert "behavioral_gate_failed" in str(result.get("error"))
    _nf01845._assert_nothing_landed(manager)


def test_candidate_awaiting_the_host_is_not_admitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _behavioral_env(tmp_path, monkeypatch, behavioral=_awaiting_host_gate())

    result = _nf01845._accept(manager, manager_correction=_measured_correction())

    assert result["ok"] is False
    # The host fold refuses a still-pending role before the substatus fold is
    # reached; either way the candidate is not admitted and nothing lands.
    assert str(result["error"]).startswith(
        (SUBSTATUS_BLOCKER, "behavioral_gate_failed:behavioral_evidence_host_failed")
    )
    _nf01845._assert_nothing_landed(manager)


def test_failed_declared_row_still_needs_to_be_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _behavioral_env(
        tmp_path,
        monkeypatch,
        rows=[_row(1), _row(0)],
    )

    unnamed = _nf01845._accept(manager, manager_correction=_measured_correction())

    assert unnamed["ok"] is False
    assert str(unnamed["error"]).startswith(SUBSTATUS_BLOCKER)
    _nf01845._assert_nothing_landed(manager)
