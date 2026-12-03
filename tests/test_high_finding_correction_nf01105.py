"""NF-2026-01105: a confirmed HIGH finding can be lifted by a validated correction.

Before this, ``dispose_review_finding`` refused ``confirmed`` for a HIGH
finding, so a manager who confirmed a HIGH defect and repaired it through
``manager_correction`` could only reject the card. Now:

* a HIGH finding may be disposed ``confirmed``; CRITICAL is still refused with
  the identical ``review_finding_disposition_blocking_severity`` error;
* a confirmed HIGH finding keeps blocking until a manager correction that
  ``validate_manager_correction`` admitted names it in the same accept;
* with that correction the blocker is lifted (``lifted_by`` manager_correction)
  and ``record_accept_system_dispositions`` records ``fixed_by_correction``;
* LOW/MEDIUM disposition behaviour is unchanged.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher_accept_review as accept_review  # noqa: E402
from aiworkhub import quality_evidence as qe  # noqa: E402
from aiworkhub import review_orchestrator  # noqa: E402

_BASE_SPEC = importlib.util.spec_from_file_location(
    "_nf01170_disposition_fixtures_nf01105",
    Path(__file__).with_name("test_review_finding_disposition_nf01170.py"),
)
assert _BASE_SPEC is not None and _BASE_SPEC.loader is not None
base = importlib.util.module_from_spec(_BASE_SPEC)
_BASE_SPEC.loader.exec_module(base)

FINDING_1 = base.FINDING_1
FINDING_2 = base.FINDING_2
ACCEPT_RECEIPT = "a" * 64
REVIEWER_REQUEST_ID = "review-req-1"
BLOCKING_SEVERITY_REFUSAL = {
    "ok": False,
    "error": "review_finding_disposition_blocking_severity",
}


def _confirm(driver, receipt: dict, finding_id: str = FINDING_1) -> dict:
    return base._dispose(
        driver,
        receipt,
        finding_id=finding_id,
        disposition="confirmed",
        counter_evidence="",
        reason="reviewer is right; the manager fixes it at accept",
    )


# --------------------------------------------------------------------------
# write-time: who may be confirmed
# --------------------------------------------------------------------------
def test_high_finding_may_be_confirmed(tmp_path: Path) -> None:
    driver = base._driver(tmp_path)
    receipt = base._receipt(base._finding("finding-1", qe.SEVERITY_HIGH))

    result = _confirm(driver, receipt)

    assert result["ok"] is True, result
    assert result["disposition"] == "confirmed"
    assert result["severity"] == qe.SEVERITY_HIGH
    assert result["finding_id"] == FINDING_1
    assert result["manager_signed"] is True
    stored = driver.review_finding_dispositions(
        task_id="TARGET", request_id="target-request"
    )
    assert [row["disposition"] for row in stored] == ["confirmed"]


@pytest.mark.parametrize("disposition", ["confirmed", "dismissed"])
def test_critical_finding_is_still_refused_with_the_same_error(
    tmp_path: Path, disposition: str
) -> None:
    driver = base._driver(tmp_path)
    receipt = base._receipt(base._finding("finding-1", qe.SEVERITY_CRITICAL))

    result = base._dispose(
        driver,
        receipt,
        disposition=disposition,
        counter_evidence="card: the contract mandates it" if disposition == "dismissed" else "",
    )

    assert result == BLOCKING_SEVERITY_REFUSAL
    assert driver.review_finding_dispositions(
        task_id="TARGET", request_id="target-request"
    ) == []


def test_high_dismissal_still_requires_a_contract_citation(tmp_path: Path) -> None:
    receipt = base._receipt(base._finding("finding-1", qe.SEVERITY_HIGH))

    assert base._dispose(base._driver(tmp_path), receipt) == {
        "ok": False,
        "error": "review_finding_disposition_contract_citation_required",
    }


@pytest.mark.parametrize("severity", [qe.SEVERITY_LOW, qe.SEVERITY_MEDIUM])
def test_low_and_medium_dispositions_are_unchanged(tmp_path: Path, severity: str) -> None:
    driver = base._driver(tmp_path)
    receipt = base._receipt(
        base._finding("finding-1", severity), base._finding("finding-2", severity)
    )

    confirmed = _confirm(driver, receipt)
    dismissed = base._dispose(driver, receipt, finding_id=FINDING_2)

    assert confirmed["ok"] is True and confirmed["disposition"] == "confirmed"
    assert dismissed["ok"] is True and dismissed["disposition"] == "dismissed"
    for result in (confirmed, dismissed):
        assert "manager_signed" not in result
        assert "contract_citations" not in result


# --------------------------------------------------------------------------
# accept-time: the blocker and its lift
# --------------------------------------------------------------------------
def _reviewer_row(*findings: dict) -> dict:
    return {
        "task_id": "QUALITY_REVIEW_TARGET",
        "request_id": REVIEWER_REQUEST_ID,
        "lens": qe.LENS_CORRECTNESS,
        "state": "accepted",
        "usable": True,
        "receipt": {"report": {"lens": qe.LENS_CORRECTNESS, "findings": list(findings)}},
    }


def _defect(finding_id: str, severity: str) -> dict:
    return {"id": finding_id, "severity": severity, "disposition": "defect"}


def _confirmed_row(finding_id: str) -> dict:
    return {
        "finding_id": finding_id,
        "reviewer_request_id": REVIEWER_REQUEST_ID,
        "disposition": "confirmed",
        "receipt_sha256": "f" * 64,
    }


def test_confirmed_high_without_a_correction_still_blocks() -> None:
    rows: list[dict] = []
    blockers = accept_review._refinement_blockers(
        [_reviewer_row(_defect("finding-1", qe.SEVERITY_HIGH))],
        finding_dispositions=[_confirmed_row(FINDING_1)],
        disposition_rows=rows,
    )

    assert [row["error"] for row in blockers] == [f"refinement_required:{FINDING_1}"]
    assert blockers[0]["blocking_severity"] is True
    assert blockers[0]["disposition"] == "confirmed"
    assert rows[0]["blocker_lifted"] is False
    assert "lifted_by" not in rows[0]


def test_correction_naming_an_unconfirmed_high_lifts_nothing() -> None:
    blockers = accept_review._refinement_blockers(
        [_reviewer_row(_defect("finding-1", qe.SEVERITY_HIGH))],
        finding_dispositions=[],
        disposition_rows=[],
        manager_correction={"finding_ids": [FINDING_1]},
    )

    assert [row["error"] for row in blockers] == [f"refinement_required:{FINDING_1}"]


def test_validated_correction_lifts_the_confirmed_high_but_never_a_critical() -> None:
    rows: list[dict] = []
    blockers = accept_review._refinement_blockers(
        [
            _reviewer_row(
                _defect("finding-1", qe.SEVERITY_HIGH),
                _defect("finding-2", qe.SEVERITY_CRITICAL),
            )
        ],
        finding_dispositions=[_confirmed_row(FINDING_1), _confirmed_row(FINDING_2)],
        disposition_rows=rows,
        manager_correction={"finding_ids": [FINDING_1, FINDING_2]},
    )

    assert [row["error"] for row in blockers] == [f"refinement_required:{FINDING_2}"]
    assert blockers[0]["blocking_severity"] is True
    by_id = {row["finding_id"]: row for row in rows}
    assert by_id[FINDING_1]["blocker_lifted"] is True
    assert by_id[FINDING_1]["lifted_by"] == "manager_correction"
    assert by_id[FINDING_2]["blocker_lifted"] is False
    assert "lifted_by" not in by_id[FINDING_2]


_CORRECTED_PATH = "src/widget.py"


def _validate_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, severity: str
) -> tuple[dict | None, dict, str]:
    """Run the REAL validator on one confirmed finding at ``severity``."""
    workspace = tmp_path / "workspace"
    target = workspace / _CORRECTED_PATH
    target.parent.mkdir(parents=True)
    target.write_bytes(b"value = 1\n")
    monkeypatch.setattr(
        accept_review, "_verified_manager_identity", lambda *_a, **_k: ("manager", "")
    )
    patch = (
        f"--- a/{_CORRECTED_PATH}\n"
        f"+++ b/{_CORRECTED_PATH}\n"
        "@@ -1,1 +1,1 @@\n"
        "-value = 1\n"
        "+value = 2\n"
    )
    return accept_review.validate_manager_correction(
        base.SimpleNamespace(repo=tmp_path),
        {"patch": patch, "finding_ids": [FINDING_1], "reason": "manager fix"},
        card={"allowed_writes": [_CORRECTED_PATH]},
        workspace=base.SimpleNamespace(path=workspace),
        changed=[_CORRECTED_PATH],
        reviewers=[_reviewer_row(_defect("finding-1", severity))],
        reviewer_request_ids=[REVIEWER_REQUEST_ID],
        finding_dispositions=[_confirmed_row(FINDING_1)],
        core=None,
        path_cls=Path,
    )


def test_validate_manager_correction_admits_a_confirmed_high(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, corrected, reason = _validate_correction(
        tmp_path, monkeypatch, qe.SEVERITY_HIGH
    )

    assert reason == ""
    assert record is not None
    assert record["finding_ids"] == [FINDING_1]
    assert corrected == {_CORRECTED_PATH: "value = 2\n"}


def test_validate_manager_correction_refuses_a_confirmed_critical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _validate_correction(tmp_path, monkeypatch, qe.SEVERITY_CRITICAL) == (
        None,
        {},
        f"finding_blocking_severity:{FINDING_1}",
    )


# --------------------------------------------------------------------------
# the real accept fold: fold_quality_verdict honours the validated correction
# --------------------------------------------------------------------------
_NO_REVIEW_PROFILE = {
    "effective_tier": "low",
    "required_reviewer_lenses": [],
    "combined_tree_required": False,
    "cross_provider_required": False,
    "explicit_human_approval_required": False,
}


def _fold_with_correction(severity: str) -> dict:
    report = {
        "lens": qe.LENS_CORRECTNESS,
        "provider": "claude",
        "read_only": True,
        "can_mutate_repo": False,
        "findings": [
            {
                **_defect("finding-1", severity),
                "summary": "confirmed defect",
                "evidence": "the reviewer showed it",
            }
        ],
    }
    return qe.fold_quality_verdict(
        [],
        risk_profile=_NO_REVIEW_PROFILE,
        reviewer_reports=[report],
        corrected_finding_ids=[FINDING_1],
    )


def test_fold_lifts_a_corrected_confirmed_high() -> None:
    verdict = _fold_with_correction(qe.SEVERITY_HIGH)

    assert FINDING_1 not in verdict["blocking_evidence"]
    assert verdict["blocking_evidence"] == []
    assert verdict["passed"] is True
    assert verdict["manager_corrected_findings"] == [
        {
            "finding_id": FINDING_1,
            "lens": qe.LENS_CORRECTNESS,
            "severity": qe.SEVERITY_HIGH,
            "classification": "manager_corrected_finding",
        }
    ]


def test_fold_never_lifts_a_corrected_critical() -> None:
    verdict = _fold_with_correction(qe.SEVERITY_CRITICAL)

    assert FINDING_1 in verdict["blocking_evidence"]
    assert verdict["passed"] is False
    assert "manager_corrected_findings" not in verdict


# --------------------------------------------------------------------------
# after the accept landed: fixed_by_correction
# --------------------------------------------------------------------------
def _record_after_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, receipt: dict, correction: dict | None
) -> dict:
    db = tmp_path / "review.sqlite3"
    monkeypatch.setattr(review_orchestrator, "canonical_review_db", lambda _m: db)
    return accept_review.record_accept_finding_dispositions(
        base.SimpleNamespace(repo=tmp_path),
        task_id="TARGET",
        request_id="target-request",
        card=base._target_card(),
        reviewer_ids=[REVIEWER_REQUEST_ID],
        reviewer_reports=[receipt["report"]],
        reviewer_tasks=[("QUALITY_REVIEW_TARGET", None, True)],
        receipt_sha256_by_reviewer={
            REVIEWER_REQUEST_ID: accept_review._receipt_sha256(receipt)
        },
        correction_record=correction,
        accepted_outcome_receipt={"receipt_id": "sha256:" + ACCEPT_RECEIPT},
    )


def test_corrected_confirmed_high_is_recorded_fixed_by_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = base._driver(tmp_path)
    receipt = base._receipt(base._finding("finding-1", qe.SEVERITY_HIGH))
    confirmed = _confirm(driver, receipt)
    assert confirmed["ok"] is True, confirmed

    result = _record_after_accept(
        tmp_path, monkeypatch, receipt, {"finding_ids": [FINDING_1]}
    )

    assert result["ok"] is True, result
    assert result["counts"] == {"accepted_nonblocking": 0, "fixed_by_correction": 1}
    stored = driver.review_finding_dispositions(
        task_id="TARGET", request_id="target-request"
    )
    assert len(stored) == 1
    row = stored[0]
    assert row["disposition"] == "fixed_by_correction"
    assert row["severity"] == qe.SEVERITY_HIGH
    assert row["actor"] == review_orchestrator.SYSTEM_ACCEPT_ACTOR
    assert row["prior_disposition"] == "confirmed"
    assert row["supersedes_receipt_sha256"] == confirmed["receipt_sha256"]
    assert row["accept_receipt_sha256"] == ACCEPT_RECEIPT


def test_confirmed_high_without_a_correction_is_never_marked_fixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = base._driver(tmp_path)
    receipt = base._receipt(base._finding("finding-1", qe.SEVERITY_HIGH))
    assert _confirm(driver, receipt)["ok"] is True

    result = _record_after_accept(tmp_path, monkeypatch, receipt, None)

    assert result["ok"] is True, result
    assert result["counts"] == {"accepted_nonblocking": 0, "fixed_by_correction": 0}
    assert result["already_recorded"] == 1
    stored = driver.review_finding_dispositions(
        task_id="TARGET", request_id="target-request"
    )
    assert [row["disposition"] for row in stored] == ["confirmed"]
