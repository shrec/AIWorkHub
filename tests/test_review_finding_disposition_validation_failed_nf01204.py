"""NF-2026-01204: a validation_failed candidate's findings can be dispositioned.

A validation_failed candidate never seals a review packet, so its terminal
evidence carries ``request_identity`` and ``changed_path_hashes`` but no
``attempt_artifact_manifest``. ``dispose_review_finding`` binds a disposition
by request identity and candidate digest only, so such a candidate's findings
can be ``confirmed`` for a manager_correction accept. The NF-2026-01180
request_mismatch and terminal_evidence refusals are unchanged.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher  # noqa: E402
from aiworkhub import process_launcher_accept_review as accept_review  # noqa: E402
from aiworkhub import quality_evidence as qe  # noqa: E402
from aiworkhub import review_orchestrator  # noqa: E402

CHANGED = {"src/aiworkhub/example.py": "a" * 64}
FINDING_ID = "reviewer:correctness:finding-1"


def _receipt() -> dict:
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
            "lens": qe.LENS_CORRECTNESS,
            "provider": "reviewer-b",
            "read_only": True,
            "can_mutate_repo": False,
            "findings": [
                {
                    "id": "finding-1",
                    "severity": qe.SEVERITY_LOW,
                    "summary": "reviewer claims a defect",
                    "evidence": "fixture:claimed-defect",
                    "disposition": "defect",
                    "actionable": True,
                }
            ],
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


def _validation_failed_card(request_id: str = "target-request") -> dict:
    """The terminal evidence a validation_failed finalize writes: no packet."""
    return {
        "task_id": "TARGET",
        "status": "review",
        "terminal_substatus": "validation_failed",
        "terminal_review": {
            "substatus": "validation_failed",
            "evidence": {
                "request_identity": {
                    "task_id": "TARGET",
                    "request_id": request_id,
                    "claim_epoch": 3,
                },
                "changed_path_hashes": dict(CHANGED),
            },
        },
    }


def _store(repo: Path) -> review_orchestrator.ReviewOrchestrator:
    return review_orchestrator.ReviewOrchestrator(
        SimpleNamespace(repo=repo), db_path=repo / "review.sqlite3"
    )


def _dispose(monkeypatch, tmp_path: Path, card: dict) -> tuple[Path, dict]:
    repo = tmp_path.resolve()
    receipt = _receipt()
    monkeypatch.setattr(
        process_launcher.core,
        "manager_bootstrap",
        lambda: {
            "role": "manager",
            "repo": str(repo),
            "manager_route": {"provider": "codex", "thread_id": "thread-exact"},
        },
    )
    monkeypatch.setattr(process_launcher.core, "writes_allowed", lambda: True)
    monkeypatch.setattr(
        review_orchestrator, "canonical_review_db", lambda _m: repo / "review.sqlite3"
    )
    monkeypatch.setattr(process_launcher, "_parse_card", lambda _raw, _tid: card)
    monkeypatch.setattr(
        accept_review,
        "reviewer_evidence",
        lambda _self, _task, _request: [
            {"request_id": "review-req-1", "usable": True, "receipt": receipt}
        ],
    )
    manager = SimpleNamespace(repo=repo, _show_task=lambda _task_id: "{}")
    result = process_launcher.ProcessManager.dispose_review_finding(
        manager,
        task_id="TARGET",
        request_id="target-request",
        reviewer_request_id="review-req-1",
        finding_id=FINDING_ID,
        disposition="confirmed",
        counter_evidence="",
        reason="reviewer finding holds; repaired by manager_correction",
    )
    return repo, result


def test_validation_failed_candidate_without_packet_accepts_confirmed(
    monkeypatch, tmp_path: Path
) -> None:
    card = _validation_failed_card()
    # The precondition this fix exists for: the full identity (with the
    # packet digest) does not resolve, only the disposition's fields do.
    assert review_orchestrator.target_identity_from_card(card) == {}
    assert review_orchestrator.target_identity_unresolved(card) == ["packet_sha256"]

    repo, result = _dispose(monkeypatch, tmp_path, card)

    assert result["ok"] is True, result
    assert result["disposition"] == "confirmed"
    rows = _store(repo).review_finding_dispositions(
        task_id="TARGET", request_id="target-request"
    )
    assert len(rows) == 1
    assert rows[0]["finding_id"] == FINDING_ID
    assert rows[0]["disposition"] == "confirmed"
    assert rows[0]["candidate_sha256"] == review_orchestrator.candidate_digest(CHANGED)


def test_validation_failed_candidate_for_other_request_still_refuses(
    monkeypatch, tmp_path: Path
) -> None:
    repo, result = _dispose(
        monkeypatch, tmp_path, _validation_failed_card(request_id="other-request")
    )

    assert result["ok"] is False
    assert result["error"] == "review_finding_disposition_candidate_unavailable"
    assert result["detail"]["unresolved"] == ["request_mismatch"]
    assert result["detail"]["terminal_request_id"] == "other-request"
    assert result["detail"]["requested_request_id"] == "target-request"
    assert result["detail"]["task_substatus"] == "validation_failed"
    assert _store(repo).review_finding_dispositions(
        task_id="TARGET", request_id="target-request"
    ) == []


def test_card_without_terminal_evidence_still_refuses(
    monkeypatch, tmp_path: Path
) -> None:
    card = _validation_failed_card()
    del card["terminal_review"]["evidence"]

    repo, result = _dispose(monkeypatch, tmp_path, card)

    assert result["ok"] is False
    assert result["error"] == "review_finding_disposition_candidate_unavailable"
    assert result["detail"]["unresolved"] == ["terminal_evidence"]
    assert result["detail"]["terminal_request_id"] == ""
    assert _store(repo).review_finding_dispositions(
        task_id="TARGET", request_id="target-request"
    ) == []
