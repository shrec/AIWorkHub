"""NF-2026-01138: a blocking code_quality finding is liftable like correctness/security."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher_accept_review as accept_review  # noqa: E402
from aiworkhub import quality_evidence as qe  # noqa: E402
from aiworkhub import review_orchestrator  # noqa: E402

CHANGED = {"src/aiworkhub/example.py": "a" * 64}
CANDIDATE = review_orchestrator.candidate_digest(CHANGED)
CQ_1 = f"reviewer:{qe.LENS_CODE_QUALITY}:finding-1"
CITATION = "base staleness: src/aiworkhub/example.py:12-20 is the contract"


def _finding(severity: str) -> dict[str, str]:
    return {
        "id": "finding-1",
        "severity": severity,
        "summary": "reviewer claims the change was reverted",
        "evidence": "fixture:claimed-defect",
    }


def _report(severity: str) -> dict:
    return {
        "lens": qe.LENS_CODE_QUALITY,
        "provider": "reviewer-b",
        "read_only": True,
        "can_mutate_repo": False,
        "findings": [_finding(severity)],
    }


def _receipt(severity: str) -> dict:
    return {
        "schema_id": "aiworkhub.quality_review_receipt.v1",
        "packet_sha256": "b" * 64,
        "target": {"request_id": "target-request", "task_id": "TARGET", "claim_epoch": 3},
        "reviewer": {
            "request_id": "review-req-1",
            "task_id": "QUALITY_REVIEW_TARGET",
            "provider": "reviewer-b",
        },
        "report": {
            **_report(severity),
            "findings": [{**_finding(severity), "disposition": "defect", "actionable": True}],
        },
        "authority": {
            "process_identity_verified": True,
            "audit_verified": True,
            "terminal_state": "review_ready",
        },
        "submission_id": "c" * 64,
        "physical_submission_count": 1,
        "logical_submission_count": 1,
    }


def _fold(severity: str, **kwargs) -> dict:
    return qe.fold_quality_verdict(
        [{"check_id": "tests", "kind": "test", "status": qe.STATUS_PASSED}],
        risk_profile=qe.resolve_risk_profile(qe.RISK_MEDIUM),
        reviewer_reports=[_report(severity)],
        combined_tree_checks=[
            {"check_id": "combined", "kind": "test", "status": qe.STATUS_PASSED}
        ],
        worker_provider="worker-a",
        **kwargs,
    )


def _dispose(tmp_path: Path, severity: str, **overrides) -> dict:
    driver = review_orchestrator.ReviewOrchestrator(
        SimpleNamespace(repo=tmp_path), db_path=tmp_path / "review.sqlite3"
    )
    args = {
        "task_id": "TARGET",
        "request_id": "target-request",
        "reviewer_request_id": "review-req-1",
        "finding_id": CQ_1,
        "disposition": "dismissed",
        "counter_evidence": CITATION,
        "reason": "code landed after the candidate's base",
        "actor": "codex:thread-exact",
        "reviewer_receipt": _receipt(severity),
        "candidate_sha256": CANDIDATE,
    }
    args.update(overrides)
    return driver.dispose_review_finding(**args)


def _preview(severity: str, rows: list[dict], **kwargs) -> dict:
    reviewers = [
        {
            "task_id": "QUALITY_REVIEW_TARGET",
            "lens": qe.LENS_CODE_QUALITY,
            "request_id": "review-req-1",
            "state": "review_ready",
            "usable": True,
            "receipt": _receipt(severity),
        }
    ]
    return accept_review.fold_accept_blockers(
        reviewers=reviewers,
        reviewer_request_ids=None,
        risk_profile=qe.resolve_risk_profile(qe.RISK_MEDIUM),
        terminal_substatus="review_ready",
        finding_dispositions=rows,
        **kwargs,
    )


def _row(disposition: str = "dismissed") -> dict:
    return {
        "finding_id": CQ_1,
        "reviewer_request_id": "review-req-1",
        "disposition": disposition,
        "receipt_sha256": "e" * 64,
    }


def _dismissal_row() -> dict:
    return {"finding_id": CQ_1, "disposition": "dismissed", "receipt_sha256": "e" * 64}


def _refinement_details(fold: dict) -> list[str]:
    return [row["detail"] for row in fold["blockers"] if row["kind"] == "refinement_required"]


def test_predicate_is_the_lens_and_blocking_severity_rule() -> None:
    for lens in (qe.LENS_CORRECTNESS, qe.LENS_SECURITY):
        assert qe.finding_blocker_liftable(lens, qe.SEVERITY_LOW) is True
    assert qe.finding_blocker_liftable(qe.LENS_CODE_QUALITY, qe.SEVERITY_HIGH) is True
    assert qe.finding_blocker_liftable(qe.LENS_CODE_QUALITY, qe.SEVERITY_LOW) is False
    assert qe.finding_blocker_liftable("not-a-lens", qe.SEVERITY_HIGH) is False


# (1) dispose
def test_code_quality_high_dismissal_with_citation_is_manager_signed(tmp_path: Path) -> None:
    stored = _dispose(tmp_path, qe.SEVERITY_HIGH)

    assert stored["ok"] is True
    assert stored["finding_id"] == CQ_1
    assert stored["lens"] == qe.LENS_CODE_QUALITY
    assert stored["severity"] == qe.SEVERITY_HIGH
    assert stored["manager_signed"] is True
    assert stored["contract_citations"] == ["src/aiworkhub/example.py:12-20"]


def test_code_quality_high_dismissal_without_citation_is_refused(tmp_path: Path) -> None:
    assert _dispose(tmp_path, qe.SEVERITY_HIGH, counter_evidence="it is base staleness") == {
        "ok": False,
        "error": "review_finding_disposition_contract_citation_required",
    }


def test_code_quality_critical_and_low_dismissals_stay_refused(tmp_path: Path) -> None:
    assert _dispose(tmp_path, qe.SEVERITY_CRITICAL) == {
        "ok": False,
        "error": "review_finding_disposition_blocking_severity",
    }
    assert _dispose(tmp_path, qe.SEVERITY_LOW, counter_evidence="measured: fine") == {
        "ok": False,
        "error": "review_finding_disposition_not_a_blocker",
    }


# (2) fold with the dismissal
def test_fold_lifts_code_quality_high_with_dismissal_and_records_it() -> None:
    undisposed = _fold(qe.SEVERITY_HIGH)
    assert CQ_1 in undisposed["blocking_evidence"]

    verdict = _fold(qe.SEVERITY_HIGH, finding_dispositions=[_dismissal_row()])

    assert CQ_1 not in verdict["blocking_evidence"]
    assert verdict["manager_dismissed_findings"] == [
        {
            "finding_id": CQ_1,
            "lens": qe.LENS_CODE_QUALITY,
            "severity": qe.SEVERITY_HIGH,
            "disposition": "dismissed",
            "classification": "manager_dismissed_contract_counter_evidence",
            "receipt_sha256": "e" * 64,
            "manager_signed": True,
        }
    ]


# (3) manager correction
def test_fold_lifts_corrected_code_quality_high_as_manager_corrected() -> None:
    verdict = _fold(qe.SEVERITY_HIGH, corrected_finding_ids=[CQ_1])

    assert CQ_1 not in verdict["blocking_evidence"]
    assert verdict["manager_corrected_findings"] == [
        {
            "finding_id": CQ_1,
            "lens": qe.LENS_CODE_QUALITY,
            "severity": qe.SEVERITY_HIGH,
            "classification": "manager_corrected_finding",
        }
    ]


# (4) CRITICAL never
def test_fold_never_lifts_code_quality_critical() -> None:
    for kwargs in (
        {"finding_dispositions": [_dismissal_row()]},
        {"corrected_finding_ids": [CQ_1]},
    ):
        verdict = _fold(qe.SEVERITY_CRITICAL, **kwargs)
        assert CQ_1 in verdict["blocking_evidence"]
        assert verdict["passed"] is False
        assert "manager_dismissed_findings" not in verdict
        assert "manager_corrected_findings" not in verdict


def test_fold_code_quality_low_is_still_not_a_refinement_blocker() -> None:
    verdict = _fold(qe.SEVERITY_LOW, finding_dispositions=[_dismissal_row()])

    assert CQ_1 not in verdict["blocking_evidence"]
    assert f"refinement_required:{CQ_1}" not in verdict["blocking_evidence"]
    assert "manager_dismissed_findings" not in verdict


# (5) accept preview
def test_accept_preview_lifts_code_quality_high_dismissal() -> None:
    assert _refinement_details(_preview(qe.SEVERITY_HIGH, [])) == [CQ_1]

    fold = _preview(qe.SEVERITY_HIGH, [_row()])

    assert CQ_1 not in _refinement_details(fold)
    assert fold["finding_dispositions"] == [
        {
            "finding_id": CQ_1,
            "reviewer_request_id": "review-req-1",
            "lens": qe.LENS_CODE_QUALITY,
            "severity": qe.SEVERITY_HIGH,
            "disposition": "dismissed",
            "receipt_sha256": "e" * 64,
            "blocker_lifted": True,
            "lifted_by": "manager_contract_dismissal",
        }
    ]


def test_accept_preview_keeps_code_quality_critical_blocking() -> None:
    fold = _preview(qe.SEVERITY_CRITICAL, [_row()])

    assert _refinement_details(fold) == [CQ_1]
    assert fold["finding_dispositions"][0]["blocker_lifted"] is False
