"""NF-2026-00338: a rework worker receives the reviewer findings that blocked its predecessor."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    capped_continuation,
    core,
    launch_replay_guard,
    process_launcher,
    process_launcher_accept_review as accept_review,
    quality_evidence as qe,
    review_orchestrator,
    rework_delta_artifact,
    rework_feedback_findings,
    task_store,
)
from aiworkhub.learning_commit import FailureCategory  # noqa: E402

_NOW = "2026-12-23T00:00:00+00:00"
_RUNNER = "claude_task_mcp_runtime_wiring"
_TOPIC = "task_mcp"
_MANAGER = "nf00338-manager"
_DIGEST = "cd" * 32
_REVIEWER_REQUEST = "review-req-1"
_CONTRACT = {
    "objective": "objective",
    "acceptance": ["the rework sees the findings"],
    "allowed_writes": ["src/existing.py"],
    "validation": ["pytest -q tests/existing.py"],
    "required_outputs": ["src/existing.py"],
}
_LEGACY_FEEDBACK_KEYS = {
    "schema_id", "instruction", "reason_identity", "predecessor_request_id",
    "predecessor_changed_paths", "residual_identities",
    "predecessor_workspace_reused", "rework_delta_reuse_error",
}


def _db(root: Path) -> str:
    readiness = task_store.storage_readiness(root)
    assert readiness.ready, readiness.reason
    return readiness.canonical_db


def _insert_task(root: Path, task_id: str, *, topic: str = _TOPIC, extra_card: dict | None = None) -> None:
    card = {"origin_thread_id": "nf00338-thread", **_CONTRACT, **(extra_card or {})}
    conn = sqlite3.connect(_db(root))
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, runner, topic, mode, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, claimed_by, origin_thread_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, _RUNNER, topic, "solo", "pending", "unclaimed", "normal", "objective",
             json.dumps(card), _NOW, _NOW, None, "nf00338-thread"),
        )
        conn.commit()
    finally:
        conn.close()


def _rewrite_card(root: Path, task_id: str, **fields) -> None:
    conn = sqlite3.connect(_db(root))
    try:
        row = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        card = json.loads(row[0])
        card.update(fields)
        conn.execute("UPDATE tasks SET card_json=? WHERE task_id=?", (json.dumps(card), task_id))
        conn.commit()
    finally:
        conn.close()


def _card(root: Path, task_id: str) -> dict:
    card = task_store.get_task(root, task_id)
    assert card is not None, task_id
    return card


def _to_review(root: Path, task_id: str, request_id: str) -> None:
    assert core.claim_start_exact(task_id, _RUNNER, _TOPIC)["ok"] is True
    assert core.mark_review(task_id, runner=_RUNNER, topic=_TOPIC)["ok"] is True
    conn = sqlite3.connect(_db(root))
    try:
        row = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    finally:
        conn.close()
    card = json.loads(row[0])
    terminal = card.get("terminal_review")
    terminal = terminal if isinstance(terminal, dict) else {}
    evidence = terminal.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    evidence["request_identity"] = {"request_id": request_id, "task_id": task_id}
    terminal["evidence"] = evidence
    _rewrite_card(root, task_id, terminal_review=terminal)


def _finding(finding_id: str, *, severity: str = qe.SEVERITY_LOW, summary: str = "", line: int = 7) -> dict:
    return {
        "id": finding_id,
        "severity": severity,
        "disposition": "defect",
        "actionable": True,
        "category": "general",
        "summary": summary or f"defect {finding_id}",
        "evidence": f"src/existing.py:{line}",
        "evidence_reference": {
            "kind": "source", "path": "src/existing.py", "line_start": line, "line_end": line,
        },
    }


def _receipt(task_id: str, request_id: str, findings: list[dict]) -> dict:
    return {
        "schema_id": "aiworkhub.quality_review_receipt.v1",
        "packet_sha256": "b" * 64,
        "target": {"request_id": request_id, "task_id": task_id, "claim_epoch": 1},
        "reviewer": {"request_id": _REVIEWER_REQUEST, "task_id": f"QR_{task_id}", "provider": "reviewer-b"},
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


def _bind_reviewer(root: Path, task_id: str, request_id: str, findings: list[dict]) -> dict:
    receipt = _receipt(task_id, request_id, findings)
    _insert_task(
        root, f"QR_{task_id}", topic="quality_review",
        extra_card={
            "terminal_review": {
                "substatus": "review_ready",
                "evidence": {
                    "quality_review": {
                        "target_task_id": task_id,
                        "target_request_id": request_id,
                        "lens": qe.LENS_CORRECTNESS,
                        "packet_sha256": "b" * 64,
                    },
                    "quality_review_receipt": receipt,
                },
            },
        },
    )
    return receipt


def _dismiss(root: Path, task_id: str, request_id: str, receipt: dict, finding_id: str) -> None:
    manager = SimpleNamespace(repo=root)
    stored = review_orchestrator.ReviewOrchestrator(
        manager, db_path=review_orchestrator.canonical_review_db(manager)
    ).dispose_review_finding(
        task_id=task_id,
        request_id=request_id,
        reviewer_request_id=_REVIEWER_REQUEST,
        finding_id=finding_id,
        disposition="dismissed",
        counter_evidence="measured: the flagged branch is unreachable",
        reason="reviewer false positive",
        actor="codex:thread-exact",
        reviewer_receipt=receipt,
        candidate_sha256=review_orchestrator.candidate_digest({"src/existing.py": "a" * 64}),
    )
    assert stored["ok"] is True, stored


@pytest.fixture
def repo(monkeypatch, tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    monkeypatch.setattr(core, "_verified_manager_actor", lambda: _MANAGER)
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *a, **kw: None)
    monkeypatch.setattr(
        core, "classify_terminal_disposition", lambda _card: FailureCategory.CANDIDATE_CODE
    )
    return root


def _rejected(root: Path, task_id: str, request_id: str, findings: list[dict] | None) -> dict:
    _insert_task(root, task_id)
    _to_review(root, task_id, request_id)
    receipt = _bind_reviewer(root, task_id, request_id, findings) if findings is not None else None
    return {"receipt": receipt}


def test_reject_carries_non_dismissed_findings_and_omits_the_dismissed_one(repo):
    task_id, request_id = "NF338_REJECT", "a" * 32
    bound = _rejected(
        repo, task_id, request_id,
        [
            _finding("finding-1", line=3),
            _finding("finding-2", summary="loop bound is off by one", line=11),
            # A non-defect observation never blocks acceptance, so it is not handed on.
            {**_finding("note-1"), "disposition": qe.FINDING_DISPOSITION_OBSERVATION},
        ],
    )
    _dismiss(repo, task_id, request_id, bound["receipt"], f"reviewer:{qe.LENS_CORRECTNESS}:finding-1")

    assert core.reject_review(task_id, "fix the reviewer findings", topic=_TOPIC)["ok"] is True

    feedback = _card(repo, task_id)["review_feedback"]
    assert feedback["predecessor_request_id"] == request_id
    assert feedback["findings"] == [
        {
            "id": f"reviewer:{qe.LENS_CORRECTNESS}:finding-2",
            "lens": qe.LENS_CORRECTNESS,
            "severity": qe.SEVERITY_LOW,
            "file": "src/existing.py",
            "line": 11,
            "summary": "loop bound is off by one",
        }
    ]
    assert "findings_truncated" not in feedback
    assert "findings_unavailable" not in feedback


def test_the_rework_worker_prompt_contract_carries_the_findings(repo):
    task_id, request_id = "NF338_PROMPT", "a" * 32
    _rejected(repo, task_id, request_id, [_finding("finding-9", severity=qe.SEVERITY_HIGH)])
    assert core.reject_review(task_id, "fix it", topic=_TOPIC)["ok"] is True
    card = _card(repo, task_id)

    prompt = process_launcher.build_worker_prompt(
        task_id=task_id, runner=_RUNNER, topic=_TOPIC, card=card,
    )
    start = prompt.index("TASK_CONTRACT_JSON:\n") + len("TASK_CONTRACT_JSON:\n")
    contract = json.loads(prompt[start:prompt.index("\nEND_TASK_CONTRACT_JSON")])
    assert contract["review_feedback"]["findings"] == card["review_feedback"]["findings"]
    assert contract["review_feedback"]["findings"][0]["id"] == f"reviewer:{qe.LENS_CORRECTNESS}:finding-9"


def test_a_card_with_no_findings_keeps_the_existing_feedback_shape(repo):
    task_id = "NF338_CLEAN"
    _rejected(repo, task_id, "a" * 32, None)

    assert core.reject_review(task_id, "fix it", topic=_TOPIC)["ok"] is True

    feedback = _card(repo, task_id)["review_feedback"]
    assert set(feedback) == _LEGACY_FEEDBACK_KEYS
    assert not set(feedback) & set(rework_feedback_findings.FINDINGS_FEEDBACK_KEYS)


def test_a_reviewer_with_an_empty_findings_list_adds_no_key(repo):
    task_id = "NF338_EMPTY"
    _rejected(repo, task_id, "a" * 32, [])

    assert core.reject_review(task_id, "fix it", topic=_TOPIC)["ok"] is True

    assert set(_card(repo, task_id)["review_feedback"]) == _LEGACY_FEEDBACK_KEYS


def test_the_list_is_capped_most_severe_first_and_summaries_are_bounded(repo):
    task_id = "NF338_CAP"
    findings = [_finding(f"low-{index:02d}", summary="é" * 2000) for index in range(19)]
    findings.append(_finding("crit-00", severity=qe.SEVERITY_CRITICAL))
    _rejected(repo, task_id, "a" * 32, findings)

    assert core.reject_review(task_id, "fix it", topic=_TOPIC)["ok"] is True

    feedback = _card(repo, task_id)["review_feedback"]
    kept = feedback["findings"]
    assert len(kept) == rework_feedback_findings.MAX_FINDINGS
    assert feedback["findings_truncated"] == len(findings) - len(kept)
    assert kept[0]["severity"] == qe.SEVERITY_CRITICAL
    assert all(
        len(entry["summary"].encode("utf-8")) <= rework_feedback_findings.MAX_SUMMARY_BYTES
        for entry in kept
    )
    total = len(json.dumps(kept, ensure_ascii=False).encode("utf-8"))
    assert total <= rework_feedback_findings.MAX_FINDINGS_TOTAL_BYTES


def test_a_failed_findings_read_never_blocks_the_reject(repo, monkeypatch):
    task_id = "NF338_UNREADABLE"
    _rejected(repo, task_id, "a" * 32, [_finding("finding-1")])

    def unreadable(*_args, **_kwargs):
        raise RuntimeError("C:\\host\\secret path")

    monkeypatch.setattr(accept_review, "bound_reviewer_rows", unreadable)

    assert core.reject_review(task_id, "fix it", topic=_TOPIC)["ok"] is True

    feedback = _card(repo, task_id)["review_feedback"]
    assert feedback["findings_unavailable"] == "read_failed:RuntimeError"
    assert "findings" not in feedback


def test_the_capped_continuation_successor_carries_the_same_findings(repo, monkeypatch):
    monkeypatch.setattr(
        rework_delta_artifact,
        "has_verified_rework_delta",
        lambda predecessor, *, authority_repo: isinstance(predecessor, dict)
        and isinstance(predecessor.get("rework_delta"), dict),
    )
    monkeypatch.setattr(
        core, "_rebind_superseded_needfix", lambda task_id, by, **kw: {"ok": True}
    )

    def fake_create_task(task_id, **payload):
        stored = {key: value for key, value in payload.items() if value not in ("", None)}
        _insert_task(repo, task_id, extra_card={**stored, "task_id": task_id})
        return {"ok": True, "stdout": "", "stderr": ""}

    monkeypatch.setattr(core, "create_task", fake_create_task)
    task_id, last_request = "NF338_CONT", "b" * 32
    _insert_task(repo, task_id)
    _to_review(repo, task_id, "a" * 32)
    assert core.reject_review(task_id, "still wrong", topic=_TOPIC)["ok"] is True
    _to_review(repo, task_id, last_request)
    _bind_reviewer(repo, task_id, last_request, [_finding("finding-3", severity=qe.SEVERITY_MEDIUM)])
    assert core.reject_review(task_id, "still wrong", topic=_TOPIC)["ok"] is True
    _rewrite_card(repo, task_id, rework_predecessor={
        "request_id": last_request,
        "task_id": task_id,
        "claim_epoch": 2,
        "changed_path_hashes": {"src/existing.py": "1" * 64},
        "delta_artifact": {"path": f"/runtime/rework_deltas/{_DIGEST}.json", "digest": _DIGEST},
        "rework_delta": {
            "schema_id": "aiworkhub.rework_delta_descriptor.v1",
            "sealed": True,
            "task_id": task_id,
            "request_id": last_request,
            "claim_epoch": 2,
            "artifact_path": f"/runtime/rework_deltas/{_DIGEST}.json",
            "artifact_sha256": _DIGEST,
        },
    })
    capped = _card(repo, task_id)
    assert launch_replay_guard.reject_depth_refusal(capped, repo=repo)
    assert capped["review_feedback"]["findings"][0]["id"] == f"reviewer:{qe.LENS_CORRECTNESS}:finding-3"

    result = core.continue_capped_task(task_id, reason="decompose by module")

    assert result["ok"] is True
    successor = _card(repo, result["continuation"]["successor_task_id"])
    assert successor["review_feedback"]["findings"] == capped["review_feedback"]["findings"]


def test_successor_feedback_without_findings_keeps_its_shape():
    feedback = capped_continuation._feedback({"request_id": "r"}, "reason", findings={})
    assert set(feedback) == {
        "schema_id", "instruction", "predecessor_request_id",
        "predecessor_changed_paths", "residual_identities",
    }


def test_carried_findings_only_for_the_same_request():
    feedback = {"predecessor_request_id": "r1", "findings": [{"id": "x"}], "findings_truncated": 2}
    assert rework_feedback_findings.carried_findings(feedback, "r1") == {
        "findings": [{"id": "x"}], "findings_truncated": 2,
    }
    assert rework_feedback_findings.carried_findings(feedback, "r2") is None
    assert rework_feedback_findings.carried_findings({"predecessor_request_id": "r1"}, "r1") == {}
    assert rework_feedback_findings.carried_findings(None, "r1") is None


def test_no_predecessor_request_reads_nothing(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("must not read")

    monkeypatch.setattr(accept_review, "bound_reviewer_rows", forbidden)
    assert rework_feedback_findings.rework_findings_feedback(Path("."), "T", "") == {}
