"""NF-2026-02490: finding dispositions bind on a validation_failed candidate.

A validation_failed candidate never seals ``attempt_artifact_manifest``, so
``target_identity_from_card`` (which needs every identity field) resolves to
``{}``. The dispose tool already stored a row bound to the candidate digest
alone; the accept fold used to read the empty full identity, bind nothing, and
keep every disposed finding blocking. Both surfaces now share one reader.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import (  # noqa: E402
    completion_inbox,
    process_launcher,
    process_launcher_accept_review as par,
    quality_evidence as qe,
    review_orchestrator,
)

TASK_ID = "TARGET"
REQUEST_ID = "target-request"
REVIEWER_REQUEST_ID = "review-req-1"
TARGET = "src/pkg/mod.py"
ORIGINAL = "alpha\nbeta\ngamma\n"
PATCH = f"--- a/{TARGET}\n+++ b/{TARGET}\n@@ -1,3 +1,3 @@\n alpha\n-beta\n+BETA\n gamma\n"
CHANGED = {TARGET: hashlib.sha256(ORIGINAL.encode("utf-8")).hexdigest()}
CANDIDATE = review_orchestrator.candidate_digest(CHANGED)
HIGH_ID = f"reviewer:{qe.LENS_CORRECTNESS}:high-1"
LOW_ID = f"reviewer:{qe.LENS_CORRECTNESS}:low-1"
CITATION = "card:allowed_writes quote; src/pkg/mod.py:2 is the declared contract"

# validation_failed (no manifest) is the case under repair; review_ready (with
# the sealed manifest) is the reference it must now behave exactly like.
SHAPES = {
    "validation_failed": ("validation_failed", False),
    "review_ready": ("review_ready", True),
}


def _receipt() -> dict[str, Any]:
    findings = [
        {"id": "high-1", "severity": "high", "summary": "claimed defect",
         "evidence": "src/pkg/mod.py:1", "disposition": "defect", "actionable": True},
        {"id": "low-1", "severity": qe.SEVERITY_LOW, "summary": "claimed defect",
         "evidence": "src/pkg/mod.py:2", "disposition": "defect", "actionable": True},
    ]
    return {
        "schema_id": "aiworkhub.quality_review_receipt.v1",
        "packet_sha256": "b" * 64,
        "target": {"request_id": REQUEST_ID, "task_id": TASK_ID, "claim_epoch": 3},
        "reviewer": {
            "request_id": REVIEWER_REQUEST_ID,
            "task_id": "QUALITY_REVIEW_TARGET",
            "provider": "reviewer-b",
        },
        "report": {
            "lens": qe.LENS_CORRECTNESS,
            "provider": "reviewer-b",
            "read_only": True,
            "can_mutate_repo": False,
            "findings": findings,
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


def _card(tmp_path: Path, substatus: str, with_manifest: bool) -> dict[str, Any]:
    worktree = (tmp_path / "worktree").resolve()
    (worktree / "src" / "pkg").mkdir(parents=True, exist_ok=True)
    (worktree / TARGET).write_bytes(ORIGINAL.encode("utf-8"))
    evidence: dict[str, Any] = {
        "request_identity": {"task_id": TASK_ID, "request_id": REQUEST_ID, "claim_epoch": 3},
        "changed_paths": [TARGET],
        "changed_path_hashes": dict(CHANGED),
        "workspace": {
            "request_id": REQUEST_ID,
            "repo": str((tmp_path / "repo").resolve()),
            "path": str(worktree),
            "home": str(tmp_path / "home"),
            "allowed_writes": [TARGET],
            "parent_baseline": {},
        },
    }
    if with_manifest:
        evidence["attempt_artifact_manifest"] = {"manifest_sha256": "d" * 64}
    return {
        "task_id": TASK_ID,
        "risk_tier": "low",
        "allowed_writes": [TARGET],
        "terminal_review": {"substatus": substatus, "evidence": evidence},
    }


class _Manager:
    def __init__(self, repo: Path, card: dict[str, Any]) -> None:
        self.repo = repo
        self._card = card
        self.store = review_orchestrator.ReviewOrchestrator(
            self, db_path=repo / "review.sqlite3"
        )

    def _show_task(self, task_id: str) -> dict[str, Any]:
        return {"returncode": 0, "stdout": json.dumps(self._card)}

    def _context_write_intent_snapshot(self, request_id: str) -> dict[str, Any]:
        return {"ok": True, "counts": {"pending": 0}}

    def review_finding_dispositions(self, task_id: str, request_id: str) -> list[dict]:
        return self.store.review_finding_dispositions(
            task_id=task_id, request_id=request_id
        )


def _setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, shape: str) -> _Manager:
    substatus, with_manifest = SHAPES[shape]
    repo = (tmp_path / "repo").resolve()
    repo.mkdir(parents=True)
    card = _card(tmp_path, substatus, with_manifest)
    manager = _Manager(repo, card)
    receipt = _receipt()
    reviewers = [
        {
            "task_id": "QUALITY_REVIEW_TARGET",
            "lens": qe.LENS_CORRECTNESS,
            "request_id": REVIEWER_REQUEST_ID,
            "state": "review_ready",
            "usable": True,
            "running": False,
            "receipt": receipt,
        }
    ]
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
        par,
        "reviewer_evidence",
        lambda _self, _task, _request: [
            {"request_id": REVIEWER_REQUEST_ID, "usable": True, "receipt": receipt}
        ],
    )
    # The cheap preview half only: no in-flight accept, no queued reviewer
    # actions, no repository gates -- each is asserted by its own card.
    monkeypatch.setattr(par, "accept_in_flight", lambda *_a, **_k: None)
    monkeypatch.setattr(par, "accept_reviewer_rows", lambda *_a, **_k: (reviewers, []))
    monkeypatch.setattr(par, "queued_reviewer_actions", lambda *_a, **_k: [])
    monkeypatch.setattr(par, "_store_other_candidate_report_digests", lambda *_a, **_k: {})
    monkeypatch.setattr(par, "module_size_ratchet_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(par, "accept_gate_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(par, "_base_ci_advisory", lambda _repo: {"state": "stub"})
    monkeypatch.setattr(
        qe, "repository_requires_explicit_human_approval", lambda _r: False
    )
    for name in ("create_combined_validation_workspace", "promote", "enforce_scope"):
        monkeypatch.setattr(
            process_launcher,
            name,
            lambda *a, _n=name, **k: (_ for _ in ()).throw(AssertionError(_n + "_must_not_run")),
        )
    return manager


def _dispose(manager: _Manager, finding_id: str, disposition: str, evidence: str) -> dict:
    return process_launcher.ProcessManager.dispose_review_finding(
        manager,
        task_id=TASK_ID,
        request_id=REQUEST_ID,
        reviewer_request_id=REVIEWER_REQUEST_ID,
        finding_id=finding_id,
        disposition=disposition,
        counter_evidence=evidence,
        reason="manager measured the finding",
    )


def _refinements(preview: dict) -> list[str]:
    return [
        str(row.get("detail") or "")
        for row in preview["blockers"]
        if row.get("kind") == "refinement_required"
    ]


def _lift_outcome(monkeypatch, tmp_path: Path, shape: str) -> dict[str, Any]:
    manager = _setup(monkeypatch, tmp_path, shape)
    stored = _dispose(manager, HIGH_ID, "dismissed", CITATION)
    assert stored["ok"] is True, stored
    assert stored["candidate_sha256"] == CANDIDATE
    preview = par.accept_preview(manager, REQUEST_ID, TASK_ID)
    assert preview["ok"] is True and preview["evaluated"] is True
    return {"stored": stored, "preview": preview, "manager": manager}


# --------------------------------------------------------------------------
# the shared reader
# --------------------------------------------------------------------------
def test_reader_binds_candidate_without_manifest(tmp_path: Path) -> None:
    card = _card(tmp_path, "validation_failed", False)
    # The full identity is (correctly) unavailable without the packet digest ...
    assert review_orchestrator.target_identity_from_card(card) == {}
    assert par._target_candidate_sha256(card) == ""
    # ... but the candidate digest a disposition binds on resolves.
    assert review_orchestrator.disposition_candidate_sha256(
        card, TASK_ID, REQUEST_ID
    ) == CANDIDATE
    assert par._disposition_candidate_sha256(card, TASK_ID, REQUEST_ID) == CANDIDATE


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_reader_refuses_another_request_or_task(tmp_path: Path, shape: str) -> None:
    substatus, with_manifest = SHAPES[shape]
    card = _card(tmp_path, substatus, with_manifest)
    assert review_orchestrator.disposition_candidate_sha256(card, TASK_ID, "other") == ""
    assert review_orchestrator.disposition_candidate_sha256(card, "OTHER", REQUEST_ID) == ""
    del card["terminal_review"]["evidence"]["changed_path_hashes"]
    assert review_orchestrator.disposition_candidate_sha256(
        card, TASK_ID, REQUEST_ID
    ) == ""
    for unreadable in (None, {}, {"terminal_review": {"evidence": {}}}):
        assert review_orchestrator.disposition_candidate_sha256(
            unreadable, TASK_ID, REQUEST_ID
        ) == ""


# --------------------------------------------------------------------------
# accept_preview: dismissed HIGH with a contract citation lifts its blocker
# --------------------------------------------------------------------------
def test_dismissed_high_lifts_on_validation_failed_exactly_as_review_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outcomes = {}
    for shape in sorted(SHAPES):
        with monkeypatch.context() as patch:
            outcomes[shape] = _lift_outcome(patch, tmp_path / shape, shape)

    failed = outcomes["validation_failed"]
    assert failed["stored"]["manager_signed"] is True
    preview = failed["preview"]
    assert HIGH_ID not in _refinements(preview)
    assert LOW_ID in _refinements(preview)
    lifted = {
        row["finding_id"]: row["blocker_lifted"]
        for row in preview["finding_dispositions"]
    }
    assert lifted == {HIGH_ID: True}

    reference = outcomes["review_ready"]["preview"]
    assert _refinements(preview) == _refinements(reference)
    # Each store seals its own receipt (decided_at differs); everything the
    # fold derives from the disposition is identical.
    def _shape(rows: list[dict]) -> list[dict]:
        return [{k: v for k, v in row.items() if k != "receipt_sha256"} for row in rows]

    assert _shape(preview["finding_dispositions"]) == _shape(
        reference["finding_dispositions"]
    )


def test_review_packet_counts_the_bound_disposition(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outcome = _lift_outcome(monkeypatch, tmp_path, "validation_failed")
    receipt = _receipt()
    decision = completion_inbox.review_packet(
        REQUEST_ID,
        card=outcome["manager"]._card,
        task_id=TASK_ID,
        accept_preview=outcome["preview"],
        reviewer_reports=[
            {**receipt["report"], "reviewer_request_id": REVIEWER_REQUEST_ID}
        ],
    )["decision"]

    assert decision["already_disposed_finding_count"] == 1
    assert [c["arguments"]["finding_id"] for c in decision["dispose_calls"]] == [LOW_ID]


def test_disposition_for_a_different_candidate_still_does_not_bind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manager = _setup(monkeypatch, tmp_path, "validation_failed")
    stored = manager.store.dispose_review_finding(
        task_id=TASK_ID,
        request_id=REQUEST_ID,
        reviewer_request_id=REVIEWER_REQUEST_ID,
        finding_id=HIGH_ID,
        disposition="dismissed",
        counter_evidence=CITATION,
        reason="bound to other bytes",
        actor="codex:thread-exact",
        reviewer_receipt=_receipt(),
        candidate_sha256="f" * 64,
    )
    assert stored["ok"] is True and stored["candidate_sha256"] == "f" * 64

    preview = par.accept_preview(manager, REQUEST_ID, TASK_ID)

    assert HIGH_ID in _refinements(preview)
    assert "finding_dispositions" not in preview


# --------------------------------------------------------------------------
# accept_preview: confirmed + manager_correction is allowed
# --------------------------------------------------------------------------
@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_confirmed_disposition_allows_the_manager_correction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, shape: str
) -> None:
    manager = _setup(monkeypatch, tmp_path, shape)
    stored = _dispose(manager, LOW_ID, "confirmed", "")
    assert stored["ok"] is True, stored

    preview = par.accept_preview(
        manager,
        REQUEST_ID,
        TASK_ID,
        manager_correction={"patch": PATCH, "finding_ids": [LOW_ID], "reason": "fix beta"},
    )

    report = preview["manager_correction"]
    assert report["ok"] is True and report["error"] == "", report
    assert report["finding_ids"] == [LOW_ID]
    assert "manager_correction_invalid" not in [row["kind"] for row in preview["blockers"]]
    # The candidate bytes are untouched by a preview.
    worktree = Path(manager._card["terminal_review"]["evidence"]["workspace"]["path"])
    assert (worktree / TARGET).read_text(encoding="utf-8") == ORIGINAL


def test_dispose_refuses_a_candidate_it_could_not_bind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manager = _setup(monkeypatch, tmp_path, "validation_failed")
    del manager._card["terminal_review"]["evidence"]["changed_path_hashes"]

    refused = _dispose(manager, HIGH_ID, "dismissed", CITATION)

    assert refused["ok"] is False
    assert refused["error"] == "review_finding_disposition_candidate_unavailable"
    assert refused["detail"]["unresolved"] == ["candidate_sha256"]
    assert manager.review_finding_dispositions(TASK_ID, REQUEST_ID) == []
