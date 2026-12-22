"""NF-2026-03024: a required output the candidate deleted on purpose is a
measured, present result, not a missing one.

The host records a deletion as ``{"bytes": 0, "deleted": True, "path": ...,
"sha256": None}``. ``task_fsm`` used to count every record without a sha256 as
missing, so an all-green candidate that deleted a required file was
auto-rejected by ``review_orchestrator``. Every other shape stays fail-closed.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import review_orchestrator, task_fsm  # noqa: E402

_PASSING_VALIDATION = {"returncode": 0}
_PRESENT_OUTPUT = {"path": "src/x.py", "sha256": "a" * 64, "bytes": 12}
_DELETION = {"bytes": 0, "deleted": True, "path": "src/aiworkhub/context_cache.py", "sha256": None}


def _missing_count(records):
    verdict = task_fsm.evidence_verdict([_PASSING_VALIDATION], records)
    return verdict["missing_required_output_count"]


def test_host_deletion_record_is_not_missing_and_does_not_fail_the_verdict():
    verdict = task_fsm.evidence_verdict([_PASSING_VALIDATION], [dict(_DELETION)])
    assert verdict["missing_required_output_count"] == 0
    assert verdict["required_output_count"] == 1
    assert verdict["passed"] is True


def test_deletion_alongside_present_output_is_all_green():
    verdict = task_fsm.evidence_verdict(
        [_PASSING_VALIDATION], [dict(_PRESENT_OUTPUT), dict(_DELETION)]
    )
    assert verdict["missing_required_output_count"] == 0
    assert verdict["passed"] is True


@pytest.mark.parametrize(
    "record",
    [
        {"bytes": 0, "deleted": True, "sha256": None},
        {"bytes": 0, "deleted": True, "path": "", "sha256": None},
        {"bytes": 0, "deleted": True, "path": None, "sha256": None},
        {"bytes": 0, "deleted": True, "path": 7, "sha256": None},
        {"bytes": 0, "deleted": 1, "path": "src/x.py", "sha256": None},
        {"bytes": 0, "deleted": "true", "path": "src/x.py", "sha256": None},
        {"bytes": 0, "deleted": "yes", "path": "src/x.py", "sha256": None},
        {"bytes": 0, "deleted": False, "path": "src/x.py", "sha256": None},
        {"bytes": 0, "path": "src/x.py", "sha256": None},
        {"bytes": 0, "deleted": None, "path": "src/x.py", "sha256": None},
        {"bytes": 0, "deleted": True, "path": "src/x.py", "sha256": ""},
        "src/x.py",
        None,
        ["src/x.py"],
    ],
)
def test_every_other_shape_keeps_failing_closed(record):
    assert _missing_count([record]) == 1
    verdict = task_fsm.evidence_verdict([_PASSING_VALIDATION], [record])
    assert verdict["passed"] is False


def _card(records, claim_epoch=3):
    verdict = task_fsm.deterministic_verification(
        "validation_failed",
        [_PASSING_VALIDATION],
        records,
        claim_epoch=claim_epoch,
    )
    return {"terminal_review": {"deterministic_verification": verdict}}


def test_mechanical_failure_reason_is_empty_for_a_deletion_only_candidate():
    card = _card([dict(_DELETION)])
    assert review_orchestrator.mechanical_failure_reason(card, "3") == ""


def test_mechanical_failure_reason_still_fires_for_a_missing_output():
    card = _card([{"path": "src/x.py", "sha256": None, "bytes": 0}])
    reason = review_orchestrator.mechanical_failure_reason(card, "3")
    assert reason.startswith("mechanically_failing_candidate:")
    assert "missing_required_output_count=1" in reason
