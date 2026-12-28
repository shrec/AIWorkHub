from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from pathlib import Path

import pytest


_R4_KEY = b"r4-audit-ledger-key"


def _r4_signed_line(
    entry: dict[str, object], *, key: bytes = _R4_KEY, tamper: bool = False
) -> str:
    body = dict(entry)
    digest = "0" * 64 if tamper else worker_tools._hmac_entry(body, key)
    return json.dumps(
        {**body, "hmac_sha256": digest}, ensure_ascii=False, sort_keys=True
    ) + "\n"


def _r4_ledger(tmp_path: Path, lines: list[str]) -> tuple[Path, Path]:
    key_path = tmp_path / "r4_audit_hmac.key"
    key_path.write_bytes(_R4_KEY)
    ledger = tmp_path / "r4_audit_ledger.jsonl"
    ledger.write_text("".join(lines), encoding="utf-8")
    return ledger, key_path


def _r4_entry(
    payload: dict[str, object] | None = None, **extra: object
) -> dict[str, object]:
    entry: dict[str, object] = {
        "schema_id": worker_tools.AUDIT_ENTRY_SCHEMA_ID,
        "task_id": "TARGET_TASK_1",
        "runner": "glm-5.3",
        "topic": "review_reliability",
        "request_id": "target-request-1",
        "tool": "quality_review_submit",
        "ok": True,
        "cache_hit": False,
        "hit_count": 1,
        "bytes_returned": 256,
        "violation": "",
        "authority_source": "rework_overlay",
        "authority_state": "request_scoped_worktree",
        "authority_repo": "/home/owner/AIWorkHub",
    }
    if payload is not None:
        entry["payload"] = dict(payload)
    entry.update(extra)
    return entry


def _r4_verify(ledger: Path, key_path: Path) -> dict[str, object]:
    return worker_tools.verify_audit_ledger(
        ledger,
        key_path,
        task_id="TARGET_TASK_1",
        runner="glm-5.3",
        topic="review_reliability",
    )


def _r4_finding(payload: object) -> object:
    if isinstance(payload, dict):
        return payload.get("finding", payload)
    return payload


def test_finding_input_normalizer_json_object_string_normalizes_once(
    tmp_path: Path,
) -> None:
    string_finding = {
        "id": "string-finding",
        "severity": "high",
        "summary": "gate",
        "evidence": "src/aiworkhub/core.py:7",
        "path": "src/aiworkhub/core.py",
        "line_start": 7,
        "line_end": 7,
        "symbol": "src/aiworkhub/core.py.target",
        "confidence": "high",
        "evidence_level": "reproduced",
        "required_validation": "run the focused regression",
    }
    object_finding = {**string_finding, "id": "object-finding"}
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)
    result = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[json.dumps(string_finding, sort_keys=True), object_finding],
    )
    assert result["ok"] is True, result
    report = worker_tools.verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )
    findings = report["verified_payloads"][0]["report"]["findings"]
    assert len(findings) == 2
    assert [item["summary"] for item in findings] == ["gate", "gate"]


def test_finding_json_string_failures_have_distinct_deterministic_reasons(
    tmp_path: Path,
) -> None:
    cases = (
        ("{not-json", "finding_json_object_string_syntax_invalid"),
        ("42", "finding_json_object_string_not_object"),
        (
            json.dumps(json.dumps({"severity": "high"})),
            "finding_json_object_string_not_object",
        ),
        (
            json.dumps([{"severity": "high"}]),
            "finding_json_object_string_not_object",
        ),
        (
            json.dumps({"severity": "high", "summary": "x", "path": ["nested"]}),
            "finding_json_object_nested_field:path",
        ),
    )
    seen: set[str] = set()
    for index, (bad, reason) in enumerate(cases):
        case = tmp_path / str(index)
        case.mkdir()
        packet = _packet()
        packet_path = case / "review_packet.json"
        packet_path.write_text(json.dumps(packet), encoding="utf-8")
        ctx = _worker_context(case, packet_path)
        result = worker_tools.quality_review_submit(
            ctx,
            packet_sha256=str(packet["packet_sha256"]),
            lens="correctness",
            findings=[bad],
        )
        assert result["ok"] is False
        assert result["reason"] == reason
        seen.add(reason)
        if reason == "finding_json_object_nested_field:path":
            assert result["field"] == "path"
            assert "schema" not in result
            assert "example" not in result
        report = worker_tools.verify_audit_ledger(
            ctx.audit_ledger_path,
            ctx.audit_hmac_key_path,
            task_id=ctx.task_id,
            runner=ctx.runner,
            topic=ctx.topic,
            request_id=ctx.request_id,
        )
        assert report["verified_payloads"] == []
    assert seen == {
        "finding_json_object_string_syntax_invalid",
        "finding_json_object_string_not_object",
        "finding_json_object_nested_field:path",
    }


def test_nested_evidence_json_string_normalizes_without_correction(
    tmp_path: Path,
) -> None:
    nested = dict(_in_scope_finding("nested-evidence"))
    nested["evidence"] = {
        "path": "src/aiworkhub/core.py",
        "line_start": 7,
        "line_end": 7,
    }
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)
    accepted = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[json.dumps(nested)],
    )
    assert accepted["ok"] is True, accepted
    assert accepted["durable"] is True
    payloads = _verified_payloads(ctx)
    assert len(payloads) == 1
    finding = payloads[0]["report"]["findings"][0]
    assert finding["id"] == "nested-evidence"
    assert finding["evidence"] == "src/aiworkhub/core.py:7"
    assert finding["evidence_reference"] == {
        "kind": "source",
        "path": "src/aiworkhub/core.py",
        "line_start": 7,
        "line_end": 7,
    }


def test_invalid_nested_field_two_failures_refuse_a_third_attempt(
    tmp_path: Path,
) -> None:
    nested = json.dumps(
        {
            "severity": "high",
            "summary": "gate",
            "evidence": "src/aiworkhub/core.py:7",
            "path": ["src/aiworkhub/core.py"],
        }
    )
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)
    first = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[nested],
    )
    assert first["reason"] == "finding_json_object_nested_field:path"
    assert first["attempt"] == 1
    assert first["terminal"] is False
    second = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[nested],
    )
    assert second["reason"] == "finding_json_object_nested_field:path"
    assert second["terminal"] is True
    third = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[_in_scope_finding("too-late")],
    )
    assert third["ok"] is False
    assert third["reason"] == "quality_review_correction_retry_exhausted"
    assert third["terminal"] is True
    assert _verified_payloads(ctx) == []


def test_forged_or_wrong_identity_rejections_never_satisfy_nonempty_finding_gate(
    tmp_path: Path,
) -> None:
    finding = json.dumps(
        {"severity": "high", "summary": "forged", "evidence": "exact line"}
    )
    ledger, key_path = _r4_ledger(
        tmp_path,
        [
            _r4_signed_line(
                _r4_entry(payload={"finding": finding, "intent": "reject"}),
                tamper=True,
            ),
            _r4_signed_line(
                _r4_entry(payload={"finding": finding}, task_id="OTHER_TASK_1")
            ),
        ],
    )
    report = _r4_verify(ledger, key_path)
    assert report["entries_tampered"] == 1
    assert report["entries_verified"] == 0
    assert report["verified_payloads"] == []


def test_rejected_nonempty_intent_then_valid_leaves_one_verified_payload(
    tmp_path: Path,
) -> None:
    finding = {
        "id": "late-finding",
        "severity": "medium",
        "summary": "late",
        "evidence": "src/aiworkhub/core.py:7",
        "path": "src/aiworkhub/core.py",
        "line_start": 7,
        "line_end": 7,
        "symbol": "src/aiworkhub/core.py.target",
        "confidence": "high",
        "evidence_level": "reproduced",
        "required_validation": "run the focused regression",
    }
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)
    rejected = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=["{not-json"],
    )
    assert rejected["ok"] is False
    accepted = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[dict(finding)],
    )
    assert accepted["ok"] is True, accepted
    report = worker_tools.verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )
    payloads = report["verified_payloads"]
    assert len(payloads) == 1
    assert payloads[0]["report"]["findings"][0]["summary"] == "late"


def test_rejected_nonempty_intent_then_empty_finding_fails_closed(
    tmp_path: Path,
) -> None:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)
    rejected = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=["{not-json"],
    )
    assert rejected["ok"] is False
    empty = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[],
    )
    assert empty == {
        "ok": False,
        "tool": "quality_review_submit",
        "reason": "quality_review_empty_after_rejected_intent",
        "rejected_intent_authenticated": True,
        "rejected_intent_sha256": empty["rejected_intent_sha256"],
        "attempt": 2,
        "corrections_remaining": 0,
        "terminal": True,
    }
    report = worker_tools.verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )
    assert report["verified_payloads"] == []


def test_invalid_hmac_forged_counts_every_line_regardless_of_payload_shape(
    tmp_path: Path,
) -> None:
    shapes = [
        {"finding": {"severity": "high", "summary": "s", "evidence": "e"}},
        {"finding": json.dumps({"severity": "high", "summary": "s"})},
        {"finding": "{not-json"},
        {"finding": "42"},
        {"finding": json.dumps(json.dumps({"severity": "high"}))},
        {},
    ]
    ledger, key_path = _r4_ledger(
        tmp_path,
        [
            *[
                _r4_signed_line(_r4_entry(payload=dict(shape)), tamper=True)
                for shape in shapes
            ],
            _r4_signed_line(
                _r4_entry(
                    payload={
                        "finding": json.dumps(
                            {"severity": "low", "summary": "s", "evidence": "e"}
                        )
                    }
                )
            ),
        ],
    )
    report = _r4_verify(ledger, key_path)
    assert report["entries_tampered"] == len(shapes)
    assert len(report["verified_payloads"]) == 1

from aiworkhub import quality_reviewer as qr
from aiworkhub import process_launcher
from aiworkhub import worker_ai_tools_mcp as worker_tools
from aiworkhub import worker_workspace
from aiworkhub.evidence_levels import EvidenceLevel
from aiworkhub.scoped_audit import (
    ChangedPath,
    KnownUnknown,
    ReviewLens,
    ScopedAuditPacket,
    TargetSymbol,
    ValidationExpectation,
)


def _scoped_audits() -> dict[str, ScopedAuditPacket]:
    return {
        lens: ScopedAuditPacket(
            packet_id=f"scope-{lens}",
            task_id="TARGET_TASK_1",
            created_at="2026-08-10T00:00:00Z",
            target_symbols=(
                TargetSymbol("src/aiworkhub/core.py.target", "function"),
            ),
            changed_paths=(
                ChangedPath("src/aiworkhub/core.py", "modified", 1, 10),
            ),
            forbidden_changes=(),
            invariants=("acceptance contract only",),
            impact_evidence=(),
            test_evidence=(),
            contract_evidence=(),
            prior_lessons=(),
            review_lens=ReviewLens(
                lens,
                f"Apply the {lens} lens.",
                EvidenceLevel.STATIC_EVIDENCE,
            ),
            unknowns=(
                KnownUnknown(
                    "impact-unresolved",
                    "What consumers exist?",
                    "No graph fixture is required for this contract test.",
                ),
            ),
            validation_expectations=(
                ValidationExpectation(
                    "expect-pytest",
                    "unit",
                    "python3 -m pytest -q",
                    "return code 0",
                ),
            ),
        )
        for lens in ("correctness", "security", "code_quality")
    }


def _packet() -> dict[str, object]:
    return qr.build_review_packet(
        request_id="target-request-1",
        task_id="TARGET_TASK_1",
        claim_epoch=3,
        worker_provider="deepseek_v4pro",
        changed_path_hashes={"src/aiworkhub/core.py": "a" * 64},
        acceptance=["acceptance contract only"],
        required_outputs=["src/aiworkhub/core.py"],
        validation=[["python", "-m", "pytest", "-q"]],
        terminal_validation=[
            {
                "declared_command": "python -m pytest -q",
                "executed_argv": ["python3", "-m", "pytest", "-q"],
                "returncode": 0,
                "stdout_truncated": False,
                "stderr_truncated": False,
            }
        ],
        mechanical_checks=[
            {
                "check_id": "pytest",
                "kind": "test",
                "status": "passed",
                "provenance": "exact validation",
                "summary": "worker-provided prose must not survive normalization",
            }
        ],
        scoped_audits=_scoped_audits(),
    )


def test_read_only_research_reviewer_allows_no_repository_outputs() -> None:
    process_launcher._validate_required_outputs_contract(
            {
                "topic": "quality_review",
                "read_only": True,
                "allowed_writes": [],
            "required_outputs": [],
            "project_context": {"task_type": "research"},
        }
    )


def test_no_write_code_inspection_allows_no_repository_outputs() -> None:
    process_launcher._validate_required_outputs_contract(
            {
                "read_only": True,
                "allowed_writes": [],
            "required_outputs": [],
            "project_context": {"task_type": "code"},
        }
    )


def test_empty_outputs_still_fail_closed_when_write_scope_exists() -> None:
    with pytest.raises(process_launcher.LaunchRejected, match="required_outputs_invalid"):
        process_launcher._validate_required_outputs_contract(
            {
                "allowed_writes": ["src/example.py"],
                "required_outputs": [],
                "project_context": {"task_type": "code"},
            }
        )


def _receipt(packet: dict[str, object]) -> dict[str, object]:
    return {
        "schema_id": qr.RECEIPT_SCHEMA_ID,
        "packet_sha256": packet["packet_sha256"],
        "target": {
            "request_id": "target-request-1",
            "task_id": "TARGET_TASK_1",
            "claim_epoch": 3,
        },
        "reviewer": {
            "request_id": "review-request-1",
            "task_id": "REVIEW_TASK_1",
            "provider": "claude_sonnet5",
        },
        "report": {
            "lens": "correctness",
            "read_only": True,
            "can_mutate_repo": False,
            "findings": [],
        },
    }


def _verify(receipt: dict[str, object], packet: dict[str, object]) -> dict[str, object]:
    return qr.verify_reviewer_receipt(
        receipt,
        packet=packet,
        expected_reviewer_request_id="review-request-1",
        expected_reviewer_task_id="REVIEW_TASK_1",
        observed_provider="claude_sonnet5",
        observed_terminal_state="review_ready",
        audit_verified=True,
    )


def _sealed_reviewer_receipt() -> dict[str, object]:
    packet = _packet()
    signed_receipt = _receipt(packet)
    verified = _verify(signed_receipt, packet)
    sealed = copy.deepcopy(verified)
    # The coordinator seals the verified receipt with the adapter provider it
    # observed in its own process registry plus the authenticated submission
    # bookkeeping appended by _verified_quality_review_receipt.
    sealed["report"]["provider"] = "claude_sonnet5"
    sealed["submission_id"] = hashlib.sha256(
        json.dumps(
            signed_receipt,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    sealed["physical_submission_count"] = 1
    sealed["logical_submission_count"] = 1
    return sealed


def _reviewer_workspace_metadata() -> dict[str, object]:
    # A POSIX-absolute literal like "/var/..." is only drive-RELATIVE on
    # Windows (no drive letter) -- WorkerWorkspace.from_metadata() calls
    # Path(...).resolve(), which fills in the current drive, so the round
    # trip through as_metadata()/from_metadata() below is not idempotent for
    # it there. Anchoring to this host's own real root/drive keeps the path
    # genuinely absolute on every platform.
    anchor = Path(Path(__file__).resolve().anchor)
    return worker_workspace.WorkerWorkspace(
        request_id="review-request-1",
        repo=anchor / "var" / "aiworkhub" / "review-repo",
        path=anchor / "var" / "aiworkhub" / "review-repo" / "workspace",
        home=anchor / "var" / "aiworkhub" / "review-home",
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    ).as_metadata()


def _accepted_reviewer_state() -> tuple[dict[str, object], dict[str, object]]:
    sealed = _sealed_reviewer_receipt()
    latest = {
        "request_id": "review-request-1",
        "task_id": "REVIEW_TASK_1",
        "runner": "claude_sonnet5",
        "topic": "quality_review",
        "adapter_id": "claude_sonnet5",
        "state": "accepted",
        "accepted": True,
        "promoted_paths": [],
        "workspace_retained": False,
        "cleanup_error": "",
        "quality_review_receipt": sealed,
        "reviewer_finalization": [],
        "acceptance_lock_scope": "request",
        "finished_at": "2026-08-10T00:00:00Z",
    }
    card = {
        "task_id": "REVIEW_TASK_1",
        "topic": "quality_review",
        "status": "finished",
        "worker_status": "done",
        "accepted_request_id": "review-request-1",
        "allowed_writes": [],
        "required_outputs": [],
        "terminal_review": {
            "evidence": {
                "quality_review_receipt": copy.deepcopy(sealed),
                "workspace": _reviewer_workspace_metadata(),
                "request_identity": {
                    "request_id": "review-request-1",
                    "task_id": "REVIEW_TASK_1",
                    "runner": "claude_sonnet5",
                    "topic": "quality_review",
                },
                "changed_paths": [],
                "changed_path_hashes": {},
                "quality_review": {
                    "target_claim_epoch": sealed["target"]["claim_epoch"],
                    "adapter_id": "claude_sonnet5",
                },
            },
        },
        "accept_evidence": {
            "quality_review_receipt": copy.deepcopy(sealed),
            "promoted_paths": [],
            "changed_paths": [],
            "changed_path_hashes": {},
        },
    }
    return latest, card


def test_target_acceptance_reuses_canonically_accepted_reviewer_receipt() -> None:
    latest, card = _accepted_reviewer_state()

    verified = process_launcher._verified_accepted_quality_review_receipt(
        latest,
        card,
        "review-request-1",
        "target-request-1",
        "TARGET_TASK_1",
    )

    assert verified == latest["quality_review_receipt"]
    assert verified is not latest["quality_review_receipt"]

    sealed = latest["quality_review_receipt"]
    assert sealed["report"]["provider"] == "claude_sonnet5"
    assert sealed["report"]["findings"] == []
    assert sealed["physical_submission_count"] == 1
    assert sealed["logical_submission_count"] == 1
    submission_id = sealed["submission_id"]
    assert isinstance(submission_id, str)
    assert len(submission_id) == 64
    assert submission_id == submission_id.lower()
    assert sealed["target"]["claim_epoch"] == 3
    assert latest["adapter_id"] == "claude_sonnet5"

    workspace_metadata = card["terminal_review"]["evidence"]["workspace"]
    assert workspace_metadata["allowed_writes"] == []
    assert workspace_metadata["parent_baseline"] == {}
    assert workspace_metadata["workspace_baseline"] == {}
    reconstructed = worker_workspace.WorkerWorkspace.from_metadata(
        dict(workspace_metadata)
    )
    assert reconstructed.as_metadata() == workspace_metadata


def test_target_acceptance_reuses_archived_accepted_reviewer_receipt() -> None:
    latest, card = _accepted_reviewer_state()
    card["archived_at"] = "2026-08-10T00:01:00Z"

    verified = process_launcher._verified_accepted_quality_review_receipt(
        latest,
        card,
        "review-request-1",
        "target-request-1",
        "TARGET_TASK_1",
    )

    assert verified == latest["quality_review_receipt"]


def test_accepted_reviewer_receipt_must_match_all_durable_copies() -> None:
    latest, card = _accepted_reviewer_state()
    card["accept_evidence"]["quality_review_receipt"]["report"]["findings"] = [
        {"id": "tampered"}
    ]

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="quality_reviewer_accepted_receipt_mismatch",
    ):
        process_launcher._verified_accepted_quality_review_receipt(
            latest,
            card,
            "review-request-1",
            "target-request-1",
            "TARGET_TASK_1",
        )


def test_packet_is_deterministic_and_anti_anchored() -> None:
    first = _packet()
    second = _packet()
    assert first == second
    serialized = repr(first)
    assert "worker-provided prose" not in serialized
    assert "result" not in first
    assert "verdict" not in first
    assert "rationale" not in first
    assert first["terminal_validation"] == [
        {
            "declared_command": "python -m pytest -q",
            "executed_argv": ["python3", "-m", "pytest", "-q"],
            "returncode": 0,
            "duration_seconds": None,
            "stdout_tail": "",
            "stdout_truncated": False,
            "stderr_tail": "",
            "stderr_truncated": False,
        }
    ]


def test_receipt_is_bound_to_process_observed_identity() -> None:
    packet = _packet()
    verified = _verify(_receipt(packet), packet)
    assert verified["authority"] == {
        "process_identity_verified": True,
        "audit_verified": True,
        "terminal_state": "review_ready",
    }


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        (lambda row: row["reviewer"].update(provider="forged_provider"), "reviewer_provider_spoofed"),
        (lambda row: row["target"].update(claim_epoch=4), "reviewer_target_claim_epoch_mismatch"),
        (lambda row: row.update(packet_sha256="b" * 64), "reviewer_packet_digest_mismatch"),
    ],
)
def test_receipt_identity_and_digest_mismatches_fail_closed(mutation, error: str) -> None:
    packet = _packet()
    receipt = copy.deepcopy(_receipt(packet))
    mutation(receipt)
    with pytest.raises(qr.ReviewerEvidenceError, match=error):
        _verify(receipt, packet)


def test_tampered_packet_fails_before_receipt_is_trusted() -> None:
    packet = _packet()
    packet["contract"]["acceptance"] = ["changed after digest"]
    with pytest.raises(qr.ReviewerEvidenceError, match="review_packet_digest_invalid"):
        _verify(_receipt(packet), packet)


def test_unverified_audit_and_nonterminal_process_fail_closed() -> None:
    packet = _packet()
    receipt = _receipt(packet)
    with pytest.raises(qr.ReviewerEvidenceError, match="reviewer_audit_unverified"):
        qr.verify_reviewer_receipt(
            receipt,
            packet=packet,
            expected_reviewer_request_id="review-request-1",
            expected_reviewer_task_id="REVIEW_TASK_1",
            observed_provider="claude_sonnet5",
            observed_terminal_state="review_ready",
            audit_verified=False,
        )
    with pytest.raises(qr.ReviewerEvidenceError, match="reviewer_terminal_state_invalid"):
        qr.verify_reviewer_receipt(
            receipt,
            packet=packet,
            expected_reviewer_request_id="review-request-1",
            expected_reviewer_task_id="REVIEW_TASK_1",
            observed_provider="claude_sonnet5",
            observed_terminal_state="validation_failed",
            audit_verified=True,
        )


def _worker_context(tmp_path: Path, packet_path: Path | None) -> worker_tools.WorkerToolContext:
    ledger = tmp_path / "audit.jsonl"
    ledger.write_text("", encoding="utf-8")
    key = tmp_path / "audit.key"
    key.write_bytes(b"k" * 32)
    return worker_tools.WorkerToolContext(
        task_id="REVIEW_TASK_1",
        runner="claude_sonnet5",
        topic="quality_review",
        request_id="a" * 32,
        repo=tmp_path,
        authority_repo=tmp_path,
        source_graph_targets=(),
        session_topic="quality_review",
        audit_ledger_path=ledger,
        audit_hmac_key_path=key,
        quality_review_packet_path=packet_path,
    )


def test_worker_submission_is_packet_bound_and_hmac_audited(tmp_path: Path) -> None:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)
    result = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[],
    )
    assert result["ok"] is True
    audit = worker_tools.verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )
    assert audit["ok"] is True
    assert audit["call_count_by_tool"] == {"quality_review_submit": 1}
    assert len(audit["verified_payloads"]) == 1
    authenticated_entry = json.loads(
        ctx.audit_ledger_path.read_text(encoding="utf-8").splitlines()[0]
    )
    assert authenticated_entry["authority_source"] == "runtime"
    payload = audit["verified_payloads"][0]
    assert payload["target"] == {
        "request_id": "target-request-1",
        "task_id": "TARGET_TASK_1",
        "claim_epoch": 3,
    }
    assert payload["reviewer"] == {
        "request_id": "a" * 32,
        "task_id": "REVIEW_TASK_1",
    }

    workspace = worker_workspace.WorkerWorkspace(
        request_id=ctx.request_id,
        repo=tmp_path,
        path=tmp_path,
        home=tmp_path,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    verified = process_launcher._verified_quality_review_receipt(
        {
            "task_id": ctx.task_id,
            "runner": ctx.runner,
            "topic": ctx.topic,
            "adapter_id": "claude_cli",
            "worker_mcp": {
                "audit_ledger_path": str(ctx.audit_ledger_path),
                "audit_hmac_key_path": str(ctx.audit_hmac_key_path),
            },
            "quality_review": {
                "packet_path": str(packet_path),
                "lens": "correctness",
            },
        },
        workspace,
        ctx.request_id,
    )
    assert verified["reviewer"]["provider"] == "claude_cli"
    assert verified["report"]["provider"] == "claude_cli"


def test_worker_submission_preserves_bounded_nonactionable_disposition(
    tmp_path: Path,
) -> None:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)

    result = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[{
            "id": "packet-limit",
            "severity": "low",
            "disposition": "process_limit",
            "summary": "The packet omitted a requested excerpt",
            "evidence": "review packet source_evidence entry is truncated",
        }],
    )

    assert result["ok"] is True
    audit = worker_tools.verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )
    finding = audit["verified_payloads"][0]["report"]["findings"][0]
    assert finding["disposition"] == "process_limit"
    assert finding["actionable"] is False


def test_worker_submission_normalizes_exact_evidence_and_caps_model_level(
    tmp_path: Path,
) -> None:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)

    result = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[{
            "id": "bounded-defect",
            "severity": "high",
            "summary": "Changed branch violates the invariant",
            "evidence": "src/aiworkhub/core.py:7",
            "path": "src/aiworkhub/core.py",
            "line_start": 7,
            "line_end": 7,
            "symbol": "src/aiworkhub/core.py.target",
            "confidence": "high",
            "evidence_level": "reproduced",
            "required_validation": "run the focused branch regression",
        }],
    )

    assert result["ok"] is True
    audit = worker_tools.verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )
    finding = audit["verified_payloads"][0]["report"]["findings"][0]
    assert finding["evidence_reference"] == {
        "kind": "source",
        "path": "src/aiworkhub/core.py",
        "line_start": 7,
        "line_end": 7,
    }
    assert finding["evidence_level"] == "static_evidence"
    assert finding["confidence"] == "high"
    assert finding["claim"] == "Changed branch violates the invariant"
    assert finding["required_validation"] == "run the focused branch regression"


def test_worker_submission_rejects_finding_missing_required_text(
    tmp_path: Path,
) -> None:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)

    result = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[{
            "id": "no-text",
            "severity": "low",
            "summary": "summary present but evidence blank",
            "evidence": "   ",
        }],
    )
    assert result["ok"] is False
    assert result["reason"] == "review_finding_0_text_missing"


def test_worker_submission_rejects_finding_missing_summary_key(
    tmp_path: Path,
) -> None:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)

    result = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[{
            "severity": "low",
            "evidence": "src/aiworkhub/core.py:1",
        }],
    )
    assert result["ok"] is False
    assert result["reason"] == "review_finding_0_summary_missing"


def test_worker_submission_rejects_finding_missing_evidence_key(
    tmp_path: Path,
) -> None:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)

    result = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[{
            "severity": "low",
            "summary": "summary present but evidence key omitted",
        }],
    )
    assert result["ok"] is False
    assert result["reason"] == "review_finding_0_evidence_missing"


def test_worker_submission_rejects_undocumented_finding_alias(
    tmp_path: Path,
) -> None:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)

    result = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[{
            "severity": "low",
            "summary": "aliased finding",
            "evidence": "src/aiworkhub/core.py:1",
            "type": "defect",
        }],
    )
    assert result["ok"] is False
    assert result["reason"] == "review_finding_0_unknown_key:type"


def test_canonical_nonempty_finding_submits_and_finalizes_once(
    tmp_path: Path,
) -> None:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)

    result = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[{
            "id": "canonical-defect",
            "severity": "high",
            "disposition": "defect",
            "summary": "Changed branch violates the invariant",
            "evidence": "src/aiworkhub/core.py:7",
            "path": "src/aiworkhub/core.py",
            "line_start": 7,
            "line_end": 7,
            "symbol": "src/aiworkhub/core.py.target",
            "confidence": "high",
            "claim": "Changed branch violates the invariant",
            "reproduction": "",
            "required_validation": "run the focused branch regression",
        }],
    )
    assert result["ok"] is True
    assert result["finding_count"] == 1

    audit = worker_tools.verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )
    finding = audit["verified_payloads"][0]["report"]["findings"][0]
    assert qr.QUALITY_REVIEW_FINDING_REQUIRED_KEYS <= set(finding)
    assert set(finding) <= qr.QUALITY_REVIEW_FINDING_KEYS
    assert finding["severity"] == "high"
    assert finding["disposition"] == "defect"
    assert finding["actionable"] is True

    workspace = worker_workspace.WorkerWorkspace(
        request_id=ctx.request_id,
        repo=tmp_path,
        path=tmp_path,
        home=tmp_path,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    verified = process_launcher._verified_quality_review_receipt(
        {
            "task_id": ctx.task_id,
            "runner": ctx.runner,
            "topic": ctx.topic,
            "adapter_id": "claude_cli",
            "worker_mcp": {
                "audit_ledger_path": str(ctx.audit_ledger_path),
                "audit_hmac_key_path": str(ctx.audit_hmac_key_path),
            },
            "quality_review": {
                "packet_path": str(packet_path),
                "lens": "correctness",
            },
        },
        workspace,
        ctx.request_id,
    )
    assert verified["report"]["findings"][0]["id"] == "canonical-defect"
    assert verified["physical_submission_count"] == 1
    assert verified["logical_submission_count"] == 1


def test_canonical_finding_schema_is_single_source_and_documented() -> None:
    assert qr.QUALITY_REVIEW_FINDING_REQUIRED_KEYS <= qr.QUALITY_REVIEW_FINDING_KEYS
    for key in ("id", "severity", "disposition", "summary", "evidence"):
        assert key in qr.QUALITY_REVIEW_FINDING_INPUT_KEYS
        assert key in qr.QUALITY_REVIEW_FINDING_KEYS
    # The input vocabulary and its required keys are derived from the one typed
    # model so the prompt, MCP schema and normalizer share a single source.
    assert qr.QUALITY_REVIEW_FINDING_INPUT_REQUIRED_KEYS == {
        "severity", "summary", "evidence",
    }
    assert qr.QUALITY_REVIEW_FINDING_INPUT_KEYS == frozenset(
        qr.QualityReviewFinding.__annotations__
    )
    assert qr.QUALITY_REVIEW_FINDING_INPUT_REQUIRED_KEYS == frozenset(
        qr.QualityReviewFinding.__required_keys__
    )
    prompt = qr.build_review_prompt(_packet(), lens="correctness")
    for token in ("severity", "summary", "evidence", "disposition", "id"):
        assert token in prompt
    assert qr.QUALITY_REVIEW_FINDING_SCHEMA_DOC
    assert qr.QUALITY_REVIEW_SUBMIT_TOOL_DESCRIPTION
    assert qr.QUALITY_REVIEW_FINDING_SCHEMA_DOC in qr.QUALITY_REVIEW_SUBMIT_TOOL_DESCRIPTION
    assert qr.QUALITY_REVIEW_FINDING_SCHEMA_DOC in prompt


def test_worker_submission_rejects_ungrounded_or_out_of_scope_defect(
    tmp_path: Path,
) -> None:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)

    missing = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="security",
        findings=[{
            "id": "ungrounded",
            "severity": "high",
            "summary": "Unverified claim",
            "evidence": "the code looks unsafe",
        }],
    )
    assert missing["ok"] is False
    assert missing["reason"] == "review_finding_0_exact_evidence_required"

    outside = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="security",
        findings=[{
            "id": "outside",
            "severity": "medium",
            "summary": "Outside scope",
            "evidence": "other.py:1",
            "path": "other.py",
            "line_start": 1,
            "line_end": 1,
        }],
    )
    assert outside["ok"] is False
    assert outside["reason"] == "review_finding_0_path_out_of_scope"


def test_identical_quality_review_retries_are_one_logical_receipt(
    tmp_path: Path,
) -> None:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)
    first = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[],
    )
    second = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[],
    )
    assert first["ok"] is True
    assert first["durable"] is True
    assert first["deduplicated"] is False
    assert second["ok"] is True
    assert second["durable"] is True
    assert second["deduplicated"] is True
    assert second["submission_id"] == first["submission_id"]

    audit = worker_tools.verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )
    assert audit["call_count_by_tool"] == {"quality_review_submit": 1}

    workspace = worker_workspace.WorkerWorkspace(
        request_id=ctx.request_id,
        repo=tmp_path,
        path=tmp_path,
        home=tmp_path,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    verified = process_launcher._verified_quality_review_receipt(
        {
            "task_id": ctx.task_id,
            "runner": ctx.runner,
            "topic": ctx.topic,
            "adapter_id": "claude_cli",
            "worker_mcp": {
                "audit_ledger_path": str(ctx.audit_ledger_path),
                "audit_hmac_key_path": str(ctx.audit_hmac_key_path),
            },
            "quality_review": {
                "packet_path": str(packet_path),
                "lens": "correctness",
            },
        },
        workspace,
        ctx.request_id,
    )
    assert verified["report"]["findings"] == []
    assert verified["submission_id"] == first["submission_id"]
    assert verified["physical_submission_count"] == 1
    assert verified["logical_submission_count"] == 1


def test_quality_review_submit_never_acknowledges_failed_audit_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)

    def fail_append(_path: Path, _line: str) -> None:
        raise PermissionError("simulated denied audit append")

    monkeypatch.setattr(worker_tools, "_append_line_0600", fail_append)
    result = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[],
    )

    assert result["ok"] is False
    assert result["durable"] is False
    assert result["reason"] == "quality_review_submission_not_durable"
    assert len(result["submission_id"]) == 64


def test_missing_quality_review_submission_cannot_finalize_review_ready(
    tmp_path: Path,
) -> None:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)
    workspace = worker_workspace.WorkerWorkspace(
        request_id=ctx.request_id,
        repo=tmp_path,
        path=tmp_path,
        home=tmp_path,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="review_protocol:provider_events_unavailable",
    ):
        process_launcher._verified_quality_review_receipt(
            {
                "task_id": ctx.task_id,
                "runner": ctx.runner,
                "topic": ctx.topic,
                "adapter_id": "claude_cli",
                "worker_mcp": {
                    "audit_ledger_path": str(ctx.audit_ledger_path),
                    "audit_hmac_key_path": str(ctx.audit_hmac_key_path),
                },
                "quality_review": {
                    "packet_path": str(packet_path),
                    "lens": "correctness",
                },
            },
            workspace,
            ctx.request_id,
        )


def test_conflicting_quality_review_retries_fail_closed(tmp_path: Path) -> None:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ctx = _worker_context(tmp_path, packet_path)
    assert worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[],
    )["ok"] is True
    conflict = worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=[{
            "id": "conflicting-retry",
            "severity": "low",
            "summary": "conflicting retry",
            "evidence": "src/aiworkhub/core.py:1",
        }],
    )
    assert conflict["ok"] is False
    assert conflict["reason"] == "quality_review_submission_conflict"

    workspace = worker_workspace.WorkerWorkspace(
        request_id=ctx.request_id,
        repo=tmp_path,
        path=tmp_path,
        home=tmp_path,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    verified = process_launcher._verified_quality_review_receipt(
        {
            "task_id": ctx.task_id,
            "runner": ctx.runner,
            "topic": ctx.topic,
            "adapter_id": "claude_cli",
            "worker_mcp": {
                "audit_ledger_path": str(ctx.audit_ledger_path),
                "audit_hmac_key_path": str(ctx.audit_hmac_key_path),
            },
            "quality_review": {
                "packet_path": str(packet_path),
                "lens": "correctness",
            },
        },
        workspace,
        ctx.request_id,
    )
    assert verified["physical_submission_count"] == 1
    assert verified["logical_submission_count"] == 1


def test_ordinary_worker_cannot_submit_unbound_review(tmp_path: Path) -> None:
    ctx = _worker_context(tmp_path, None)
    result = worker_tools.quality_review_submit(
        ctx,
        packet_sha256="a" * 64,
        lens="correctness",
        findings=[],
    )
    assert result == {
        "ok": False,
        "tool": "quality_review_submit",
        "reason": "quality_review_packet_not_bound",
    }


def test_review_workspace_materializes_candidate_but_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "AIWorkHub Test"], cwd=repo, check=True
    )
    source_file = repo / "source.py"
    source_file.write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "source.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=repo, check=True)
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))

    source = worker_workspace.create_workspace(
        repo,
        "a" * 32,
        {"allowed_writes": ["source.py"], "required_outputs": []},
        "validation",
    )
    (source.path / "source.py").write_text("value = 2\n", encoding="utf-8")

    def _reject_metadata_copy(*_args, **_kwargs):
        raise AssertionError("review overlay must not use metadata-preserving copy2")

    # The review overlay must materialize byte-identical content without
    # requesting copystat/utime metadata preservation (denied by the Landlock
    # validation boundary), so copy2 must never be called here.
    monkeypatch.setattr(worker_workspace.shutil, "copy2", _reject_metadata_copy)
    review = None
    try:
        review, evidence = worker_workspace.create_quality_review_workspace(
            source,
            "b" * 32,
            ["source.py"],
            "validation",
        )
        assert review.allowed_writes == ()
        assert (review.path / "source.py").read_text(encoding="utf-8") == "value = 2\n"
        assert worker_workspace.enforce_scope(review) == []
        assert evidence["candidate_paths"] == ["source.py"]
        (review.path / "source.py").write_text("reviewer edit\n", encoding="utf-8")
        with pytest.raises(worker_workspace.WorkspaceError, match="scope_violation"):
            worker_workspace.enforce_scope(review)
    finally:
        if review is not None:
            worker_workspace.cleanup_workspace(repo, review.path, review.home)
        worker_workspace.cleanup_workspace(repo, source.path, source.home)


def test_review_workspace_keeps_already_canonical_candidate_observable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _quality_review_repo(tmp_path, monkeypatch)
    source_file = repo / "source.py"
    source_file.write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "source.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=repo, check=True)

    source = worker_workspace.create_workspace(
        repo,
        "1" * 32,
        {"allowed_writes": ["source.py"], "required_outputs": []},
        "validation",
    )
    review = None
    try:
        (source.path / "source.py").write_text("value = 2\n", encoding="utf-8")
        source_file.write_text("value = 2\n", encoding="utf-8")

        review, evidence = worker_workspace.create_quality_review_workspace(
            source,
            "2" * 32,
            ["source.py"],
            "validation",
        )

        assert evidence["candidate_paths"] == ["source.py"]
        assert evidence["canonical_delta_paths"] == ["source.py"]
        assert (review.path / "source.py").read_text(encoding="utf-8") == "value = 2\n"
        assert review.allowed_writes == ()
        assert worker_workspace.enforce_scope(review) == []
    finally:
        if review is not None:
            worker_workspace.cleanup_workspace(repo, review.path, review.home)
        worker_workspace.cleanup_workspace(repo, source.path, source.home)


def test_nf3177_candidate_already_on_main_is_named_even_when_cleanup_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A candidate whose bytes are committed on main leaves a reviewer no delta.

    The refusal names that and the next step, and the live-candidate hold that
    refuses the cleanup of the half-built review tree never replaces it.
    """
    repo = _quality_review_repo(tmp_path, monkeypatch)
    source_file = repo / "source.py"
    source_file.write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "source.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=repo, check=True)
    source = worker_workspace.create_workspace(
        repo,
        "5" * 32,
        {"allowed_writes": ["source.py"], "required_outputs": []},
        "validation",
    )
    (source.path / "source.py").write_text("value = 2\n", encoding="utf-8")
    source_file.write_text("value = 2\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-qam", "landed by hand"], cwd=repo, check=True)

    real_cleanup = worker_workspace.cleanup_workspace
    held: list[tuple[Path, Path, Path]] = []

    def refuse(repo_path: Path, path: Path, home: Path, **_kwargs: object) -> None:
        held.append((repo_path, path, home))
        raise worker_workspace.WorkspaceError(
            "workspace_cleanup_live_candidate_retained:non_terminal_candidate:processing"
        )

    monkeypatch.setattr(worker_workspace, "cleanup_workspace", refuse)
    try:
        with pytest.raises(worker_workspace.WorkspaceError) as caught:
            worker_workspace.create_quality_review_workspace(
                source, "6" * 32, ["source.py"], "validation"
            )
        assert len(held) == 1
        assert str(caught.value) == (
            "quality_review_candidate_already_in_canonical:"
            "accept_with_hand_promotion_or_archive_the_card:source.py"
        )
    finally:
        for tree in held:
            real_cleanup(*tree)
        real_cleanup(repo, source.path, source.home)


def _quality_review_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "AIWorkHub Test"], cwd=repo, check=True
    )
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    return repo


def test_nf1358_review_workspace_skips_live_hub_runtime_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NF-2026-01358: the canonical repo's unignored hub runtime files are held
    by concurrent holders; Windows failed the reviewer's copy of a locked byte
    with a bare ``[Errno 13] Permission denied``. They are never review content,
    while ordinary untracked files (``uv.lock``, hub config) still are."""
    import sqlite3

    from aiworkhub import platform_io

    repo = _quality_review_repo(tmp_path, monkeypatch)
    (repo / ".gitignore").write_text("*.sqlite\n", encoding="utf-8")
    (repo / "source.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", "source.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=repo, check=True)
    hub = repo / ".aiworkhub"
    (hub / "source_graph").mkdir(parents=True)
    (hub / "models.json").write_text("{}\n", encoding="utf-8")
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    source = worker_workspace.create_workspace(
        repo,
        "3" * 32,
        {"allowed_writes": ["source.py"], "required_outputs": []},
        "validation",
    )
    (source.path / "source.py").write_text("value = 2\n", encoding="utf-8")
    db = sqlite3.connect(hub / "task_queue.sqlite", isolation_level=None)
    review = None
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE t (x)")
        # An open write transaction holds the -shm write lock, as a concurrent
        # reviewer's task-queue write does; index.lock is a Source Graph lease.
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO t VALUES (1)")
        with (hub / "source_graph" / "index.lock").open("a+b") as handle:
            platform_io.lock_fd(handle.fileno(), blocking=False)
            # NF-2026-02267: an untracked canonical file is review content only
            # when the review names it, so these two are explicit inputs.
            review, evidence = worker_workspace.create_quality_review_workspace(
                source,
                "4" * 32,
                ["source.py"],
                "validation",
                [".aiworkhub/models.json", "uv.lock"],
            )

        assert evidence["canonical_delta_paths"] == [".aiworkhub/models.json", "uv.lock"]
        assert evidence["canonical_untracked_skipped"] == 0
        assert (review.path / "uv.lock").read_text(encoding="utf-8") == "version = 1\n"
        assert not (review.path / ".aiworkhub" / "source_graph").exists()
    finally:
        db.close()
        if review is not None:
            worker_workspace.cleanup_workspace(repo, review.path, review.home)
        worker_workspace.cleanup_workspace(repo, source.path, source.home)


def test_nf469_review_workspace_materializes_explicit_target_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _quality_review_repo(tmp_path, monkeypatch)
    (repo / "README.md").write_text("contract\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "SOURCE_GRAPH.md").write_text("source graph\n", encoding="utf-8")
    (repo / "source.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md", "docs/SOURCE_GRAPH.md", "source.py"],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=repo, check=True)

    source = worker_workspace.create_workspace(
        repo,
        "c" * 32,
        {"allowed_writes": ["source.py"], "required_outputs": []},
        "validation",
    )
    review = None
    try:
        (source.path / "source.py").write_text("value = 2\n", encoding="utf-8")
        review, evidence = worker_workspace.create_quality_review_workspace(
            source,
            "d" * 32,
            ["source.py"],
            "validation",
            ["README.md", "docs/SOURCE_GRAPH.md"],
        )

        assert review.allowed_writes == ()
        assert (review.path / "source.py").read_text(encoding="utf-8") == "value = 2\n"
        assert (review.path / "README.md").read_text(encoding="utf-8") == "contract\n"
        assert (
            review.path / "docs" / "SOURCE_GRAPH.md"
        ).read_text(encoding="utf-8") == "source graph\n"
        assert evidence["read_only_input_paths"] == [
            "README.md",
            "docs/SOURCE_GRAPH.md",
        ]
        assert evidence["read_only_input_hashes"] == {
            "README.md": worker_workspace._hash_path(review.path / "README.md"),
            "docs/SOURCE_GRAPH.md": worker_workspace._hash_path(
                review.path / "docs" / "SOURCE_GRAPH.md"
            ),
        }
        assert worker_workspace.enforce_scope(review) == []
    finally:
        if review is not None:
            worker_workspace.cleanup_workspace(repo, review.path, review.home)
        worker_workspace.cleanup_workspace(repo, source.path, source.home)


def _in_scope_finding(finding_id: str) -> dict[str, object]:
    return {
        "id": finding_id,
        "severity": "medium",
        "summary": "Changed branch violates the invariant",
        "evidence": "src/aiworkhub/core.py:7",
        "path": "src/aiworkhub/core.py",
        "line_start": 7,
        "line_end": 7,
        "symbol": "src/aiworkhub/core.py.target",
        "confidence": "high",
        "evidence_level": "reproduced",
        "required_validation": "run the focused regression",
    }


def _out_of_scope_finding() -> dict[str, object]:
    return {
        "id": "outside",
        "severity": "medium",
        "summary": "Outside scope",
        "evidence": "other.py:1",
        "path": "other.py",
        "line_start": 1,
        "line_end": 1,
    }


def _ungrounded_finding() -> dict[str, object]:
    return {
        "id": "ungrounded",
        "severity": "high",
        "summary": "Unverified claim",
        "evidence": "the code looks unsafe",
    }


def _submit_context(
    tmp_path: Path,
) -> tuple[worker_tools.WorkerToolContext, dict[str, object]]:
    packet = _packet()
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    return _worker_context(tmp_path, packet_path), packet


def _submit(
    ctx: worker_tools.WorkerToolContext,
    packet: dict[str, object],
    findings: list[object],
    *,
    lens: str = "correctness",
) -> dict[str, object]:
    return worker_tools.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens=lens,
        findings=findings,
    )


def _verified_payloads(ctx: worker_tools.WorkerToolContext) -> list[dict[str, object]]:
    return worker_tools.verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )["verified_payloads"]


def test_invalid_first_report_returns_exact_error_and_keeps_one_correction(
    tmp_path: Path,
) -> None:
    # M6: a whole review run used to be discarded at finalize with
    # review_protocol:structured_report_invalid.  The reviewer must instead see
    # the validator's exact machine-readable error while it can still act on it.
    ctx, packet = _submit_context(tmp_path)

    first = _submit(ctx, packet, [_out_of_scope_finding()])
    assert first["ok"] is False
    assert first["reason"] == "review_finding_0_path_out_of_scope"
    assert first["attempt"] == 1
    assert first["corrections_remaining"] == 1
    assert first["terminal"] is False

    corrected = _submit(ctx, packet, [_in_scope_finding("corrected")])
    assert corrected["ok"] is True, corrected
    payloads = _verified_payloads(ctx)
    assert len(payloads) == 1
    assert payloads[0]["report"]["findings"][0]["id"] == "corrected"


def test_invalid_then_different_invalid_returns_the_exact_second_error(
    tmp_path: Path,
) -> None:
    ctx, packet = _submit_context(tmp_path)

    first = _submit(ctx, packet, [_ungrounded_finding()], lens="security")
    assert first["reason"] == "review_finding_0_exact_evidence_required"
    assert first["terminal"] is False

    second = _submit(ctx, packet, [_out_of_scope_finding()], lens="security")
    # The correction retry is validated on its own merits: the reviewer gets
    # the second attempt's error, never a replay of the first attempt's.
    assert second["reason"] == "review_finding_0_path_out_of_scope"
    assert second["reason"] != first["reason"]
    assert second["attempt"] == 2
    assert second["corrections_remaining"] == 0
    assert second["terminal"] is True

    third = _submit(ctx, packet, [_in_scope_finding("too-late")], lens="security")
    assert third == {
        "ok": False,
        "tool": "quality_review_submit",
        "reason": "quality_review_correction_retry_exhausted",
        "attempt": 2,
        "corrections_remaining": 0,
        "terminal": True,
    }
    assert _verified_payloads(ctx) == []


def test_audit_unavailable_submission_fails_closed_after_the_durability_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, packet = _submit_context(tmp_path)

    def fail_append(_path: Path, _line: str) -> None:
        raise PermissionError("simulated denied audit append")

    monkeypatch.setattr(worker_tools, "_append_line_0600", fail_append)

    # A ledger fault is not the reviewer's doing: it spends no correction and
    # is bounded by the durability bound instead.
    first = _submit(ctx, packet, [_in_scope_finding("unauthenticated")])
    assert first["ok"] is False
    assert first["reason"] == "quality_review_submission_not_durable"
    assert first["durable"] is False
    assert first["durability_branch"] == "audit_append_failed"
    assert first["attempt"] == 0
    assert first["corrections_remaining"] == 2
    assert first["terminal"] is False
    assert first["retry_requires_identical_receipt"] is True

    second = _submit(ctx, packet, [_in_scope_finding("unauthenticated")])
    assert second["reason"] == "quality_review_submission_not_durable"
    assert second["durability_branch"] == "audit_append_failed"
    assert second["attempt"] == 0
    assert second["corrections_remaining"] == 0
    assert second["terminal"] is True
    assert "retry_requires_identical_receipt" not in second

    third = _submit(ctx, packet, [_in_scope_finding("unauthenticated")])
    assert third["reason"] == "quality_review_correction_retry_exhausted"
    assert third["durability_branch"] == "audit_append_failed"
    assert third["corrections_remaining"] == 0
    assert third["terminal"] is True
    assert _verified_payloads(ctx) == []


def test_audit_tampered_submission_is_never_acknowledged(tmp_path: Path) -> None:
    ctx, packet = _submit_context(tmp_path)
    forged = {
        "schema_id": worker_tools.AUDIT_ENTRY_SCHEMA_ID,
        "task_id": ctx.task_id,
        "runner": ctx.runner,
        "topic": ctx.topic,
        "request_id": ctx.request_id,
        "tool": "quality_review_submit",
        "ok": True,
        "cache_hit": False,
        "hit_count": 1,
        "bytes_returned": 0,
        "violation": "",
        "authority_source": "runtime",
        "authority_state": "process_bound",
        "authority_repo": str(ctx.authority_repo),
        "payload": {"report": {"findings": [_in_scope_finding("forged")]}},
        "hmac_sha256": "0" * 64,
    }
    ctx.audit_ledger_path.write_text(
        json.dumps(forged, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    first = _submit(ctx, packet, [_in_scope_finding("real")])
    assert first["ok"] is False
    assert first["reason"] == "quality_review_submission_not_durable"
    assert first["durable"] is False
    assert "status" not in first
    assert first["terminal"] is False

    audit = worker_tools.verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )
    assert audit["entries_tampered"] == 1
    assert not any(
        _r4_finding(payload) == "forged"
        for payload in audit["verified_payloads"]
    )

    second = _submit(ctx, packet, [_in_scope_finding("real")])
    assert second["reason"] == "quality_review_submission_not_durable"
    assert second["terminal"] is True

    third = _submit(ctx, packet, [_in_scope_finding("real")])
    assert third["reason"] == "quality_review_correction_retry_exhausted"
    assert third["terminal"] is True


def _arm_read_back_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the first ledger read that follows a receipt landing with ok=true."""
    real_append = worker_tools._append_line_0600
    real_verify = worker_tools.verify_audit_ledger
    landed: list[bool] = []

    def append_then_arm(path: Path, line: str) -> None:
        real_append(path, line)
        if '"ok": true' in line:
            landed.append(True)

    def faulty_read_back(ledger: Path, key: Path, **identity: str) -> dict[str, object]:
        report = real_verify(ledger, key, **identity)
        if landed:
            landed.clear()
            return {**report, "ok": False, "reason": "audit_ledger_unreadable"}
        return report

    monkeypatch.setattr(worker_tools, "_append_line_0600", append_then_arm)
    monkeypatch.setattr(worker_tools, "verify_audit_ledger", faulty_read_back)


def _fault_audit_append_failed(
    ctx: worker_tools.WorkerToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_append(_path: Path, _line: str) -> None:
        raise PermissionError("simulated denied audit append")

    monkeypatch.setattr(worker_tools, "_append_line_0600", fail_append)


def _fault_ledger_verify_not_ok(
    ctx: worker_tools.WorkerToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    _arm_read_back_fault(monkeypatch)


def _fault_ledger_tampered(
    ctx: worker_tools.WorkerToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx.audit_ledger_path.write_text(
        _r4_signed_line(_r4_entry(), tamper=True), encoding="utf-8"
    )


def _fault_payload_not_persisted(
    ctx: worker_tools.WorkerToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The append reports success but nothing lands in the ledger.
    monkeypatch.setattr(worker_tools, "_append_line_0600", lambda _path, _line: None)


_NOT_DURABLE_FAULTS = {
    "audit_append_failed": _fault_audit_append_failed,
    "ledger_verify_not_ok": _fault_ledger_verify_not_ok,
    "ledger_tampered": _fault_ledger_tampered,
    "payload_not_persisted": _fault_payload_not_persisted,
}


@pytest.mark.parametrize("branch", list(_NOT_DURABLE_FAULTS))
def test_not_durable_branch_spends_no_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, branch: str,
) -> None:
    ctx, packet = _submit_context(tmp_path)
    _NOT_DURABLE_FAULTS[branch](ctx, monkeypatch)

    # One correction is already spent on a reviewer-caused rejection, so equal
    # to the values before the call is more than the untouched defaults.
    rejected = _submit(ctx, packet, [_out_of_scope_finding()])
    assert rejected["reason"] == "review_finding_0_path_out_of_scope"
    assert (rejected["attempt"], rejected["corrections_remaining"]) == (1, 1)

    result = _submit(ctx, packet, [_in_scope_finding("persist")])
    assert result["ok"] is False
    assert result["durable"] is False
    assert result["reason"] == "quality_review_submission_not_durable"
    assert result["durability_branch"] == branch
    assert result["attempt"] == rejected["attempt"]
    assert result["corrections_remaining"] == rejected["corrections_remaining"]
    assert result["terminal"] is False
    assert result["retry_requires_identical_receipt"] is True
    assert worker_tools._spent_submit_attempts(ctx, "quality_review_submit") == 1


def _padded_findings(count: int, pad: int) -> list[object]:
    findings = []
    for index in range(count):
        finding = _in_scope_finding(f"big{index}")
        finding["summary"] = "x" * pad
        findings.append(finding)
    return findings


def test_reviewer_report_above_the_tool_output_cap_lands_in_the_ledger(
    tmp_path: Path,
) -> None:
    ctx, packet = _submit_context(tmp_path)
    result = _submit(ctx, packet, _padded_findings(9, 1900))
    assert result["ok"] is True, result
    assert result["durable"] is True
    payloads = _verified_payloads(ctx)
    assert len(payloads) == 1
    size = len(
        json.dumps(
            payloads[0], ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
    )
    assert worker_tools.MAX_TOOL_OUTPUT_BYTES < size
    assert size < worker_tools.QUALITY_REVIEW_RECEIPT_MAX_BYTES


def test_reviewer_report_above_the_receipt_cap_asks_for_a_shorter_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, packet = _submit_context(tmp_path)
    # Field normalisation bounds a report, so lower the cap to the old limit
    # to make the 9-finding receipt (above 16384 bytes) exceed it.
    monkeypatch.setattr(
        worker_tools,
        "QUALITY_REVIEW_RECEIPT_MAX_BYTES",
        worker_tools.MAX_TOOL_OUTPUT_BYTES,
    )
    too_big = _submit(ctx, packet, _padded_findings(9, 1900))
    assert too_big["ok"] is False
    assert too_big["reason"] == "quality_review_report_too_large"
    assert "retry_requires_identical_receipt" not in too_big
    assert too_big["attempt"] == 1
    assert too_big["corrections_remaining"] == 1
    assert _verified_payloads(ctx) == []

    shorter = _submit(ctx, packet, [_in_scope_finding("short")])
    assert shorter["ok"] is True, shorter
    assert len(_verified_payloads(ctx)) == 1


def test_default_append_audit_payload_limit_is_unchanged(tmp_path: Path) -> None:
    ctx, _packet_unused = _submit_context(tmp_path)
    oversized = {"blob": "x" * (worker_tools.MAX_TOOL_OUTPUT_BYTES + 1)}
    kwargs = dict(
        tool="t", ok=True, cache_hit=False, hit_count=0, bytes_returned=0
    )
    assert worker_tools._append_audit(ctx, payload=oversized, **kwargs) is False
    assert (
        worker_tools._append_audit(
            ctx,
            payload=oversized,
            max_payload_bytes=worker_tools.QUALITY_REVIEW_RECEIPT_MAX_BYTES,
            **kwargs,
        )
        is True
    )
    assert worker_tools.MAX_TOOL_OUTPUT_BYTES == 16384


def test_durability_bound_ends_the_run_without_further_appends(
    tmp_path: Path,
) -> None:
    ctx, packet = _submit_context(tmp_path)
    # A forged line makes every append land yet never be durable.
    ctx.audit_ledger_path.write_text(
        _r4_signed_line(_r4_entry(), tamper=True), encoding="utf-8"
    )

    charged = _submit(ctx, packet, [_out_of_scope_finding()])
    assert (charged["attempt"], charged["corrections_remaining"]) == (1, 1)

    first = _submit(ctx, packet, [_in_scope_finding("real")])
    assert first["durability_branch"] == "ledger_tampered"
    assert (first["attempt"], first["corrections_remaining"]) == (1, 1)
    assert first["terminal"] is False

    # The second persistence failure is terminal, and a terminal result never
    # reports a correction left -- although one was never spent.
    second = _submit(ctx, packet, [_in_scope_finding("real")])
    assert second["reason"] == "quality_review_submission_not_durable"
    assert (second["attempt"], second["corrections_remaining"]) == (1, 0)
    assert second["terminal"] is True

    landed = ctx.audit_ledger_path.read_text(encoding="utf-8")
    for _ in range(2):
        later = _submit(ctx, packet, [_in_scope_finding("real")])
        assert later["reason"] == "quality_review_correction_retry_exhausted"
        assert later["corrections_remaining"] == 0
        assert later["terminal"] is True
        assert later["durability_branch"] == "ledger_tampered"
    assert ctx.audit_ledger_path.read_text(encoding="utf-8") == landed


def _fault_ledger_unreadable(
    ctx: worker_tools.WorkerToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx.audit_ledger_path.unlink()


_EMPTY_REPORT_LEDGER_FAULTS = {
    "ledger_verify_not_ok": _fault_ledger_unreadable,
    "ledger_tampered": _fault_ledger_tampered,
}


@pytest.mark.parametrize("branch", list(_EMPTY_REPORT_LEDGER_FAULTS))
def test_empty_report_on_an_unverifiable_ledger_spends_no_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, branch: str,
) -> None:
    ctx, packet = _submit_context(tmp_path)
    # One correction is already spent on a reviewer-caused rejection, so equal
    # to the values before the call is more than the untouched defaults.
    rejected = _submit(ctx, packet, [_out_of_scope_finding()])
    assert (rejected["attempt"], rejected["corrections_remaining"]) == (1, 1)

    # A ledger that cannot be verified cannot show whether a rejected intent
    # came first: the empty report is refused all the same, but the fault is
    # the supervisor's, so it is a persistence failure and not a correction.
    _EMPTY_REPORT_LEDGER_FAULTS[branch](ctx, monkeypatch)
    empty = _submit(ctx, packet, [])
    assert empty["ok"] is False
    assert empty["reason"] == "quality_review_submission_not_durable"
    assert empty["durable"] is False
    assert empty["durability_branch"] == branch
    assert len(empty["submission_id"]) == 64
    assert (empty["attempt"], empty["corrections_remaining"]) == (1, 1)
    assert empty["terminal"] is False
    assert empty["retry_requires_identical_receipt"] is True
    assert "rejected_intent_sha256" not in empty
    assert worker_tools._spent_submit_attempts(ctx, "quality_review_submit") == 1
    assert _verified_payloads(ctx) == []


def test_empty_report_durability_failures_end_the_run_without_appends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, packet = _submit_context(tmp_path)
    _fault_ledger_tampered(ctx, monkeypatch)
    landed = ctx.audit_ledger_path.read_text(encoding="utf-8")

    first = _submit(ctx, packet, [])
    assert first["reason"] == "quality_review_submission_not_durable"
    assert first["durability_branch"] == "ledger_tampered"
    assert (first["attempt"], first["corrections_remaining"]) == (0, 2)
    assert first["terminal"] is False
    assert first["retry_requires_identical_receipt"] is True

    # The second persistence failure is terminal, and a terminal result never
    # reports a correction left -- although none was ever spent.
    second = _submit(ctx, packet, [])
    assert second["reason"] == "quality_review_submission_not_durable"
    assert second["durability_branch"] == "ledger_tampered"
    assert (second["attempt"], second["corrections_remaining"]) == (0, 0)
    assert second["terminal"] is True
    assert "retry_requires_identical_receipt" not in second

    for _ in range(2):
        later = _submit(ctx, packet, [])
        assert later["reason"] == "quality_review_correction_retry_exhausted"
        assert later["corrections_remaining"] == 0
        assert later["terminal"] is True
        assert later["durability_branch"] == "ledger_tampered"
    # Every refusal came before anything was appended: no receipt, no charge.
    assert ctx.audit_ledger_path.read_text(encoding="utf-8") == landed


def test_empty_and_nonempty_persistence_failures_share_one_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, packet = _submit_context(tmp_path)
    _fault_ledger_tampered(ctx, monkeypatch)

    empty = _submit(ctx, packet, [])
    assert empty["durability_branch"] == "ledger_tampered"
    assert empty["terminal"] is False

    nonempty = _submit(ctx, packet, [_in_scope_finding("real")])
    assert nonempty["reason"] == "quality_review_submission_not_durable"
    assert nonempty["durability_branch"] == "ledger_tampered"
    assert (nonempty["attempt"], nonempty["corrections_remaining"]) == (0, 0)
    assert nonempty["terminal"] is True


def test_empty_report_after_a_verified_rejected_intent_is_still_charged(
    tmp_path: Path,
) -> None:
    ctx, packet = _submit_context(tmp_path)
    rejected = _submit(ctx, packet, [_out_of_scope_finding()])
    assert (rejected["attempt"], rejected["corrections_remaining"]) == (1, 1)

    # The ledger verifies and shows the rejected intent: that is the reviewer's
    # doing, so the empty report spends the last correction, as before.
    empty = _submit(ctx, packet, [])
    assert empty["reason"] == "quality_review_empty_after_rejected_intent"
    assert empty["rejected_intent_authenticated"] is True
    assert (empty["attempt"], empty["corrections_remaining"]) == (2, 0)
    assert empty["terminal"] is True
    assert "durability_branch" not in empty
    assert worker_tools._durability_failures(ctx, "quality_review_submit") == []
    assert _verified_payloads(ctx) == []


def test_not_durable_retry_must_resubmit_the_identical_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, packet = _submit_context(tmp_path)
    _arm_read_back_fault(monkeypatch)

    first = _submit(ctx, packet, [_in_scope_finding("landed")])
    assert first["reason"] == "quality_review_submission_not_durable"
    assert first["terminal"] is False
    assert first["retry_requires_identical_receipt"] is True

    # The receipt may have landed, so a changed report conflicts with it: it is
    # refused and charged like any other reviewer-caused rejection.
    changed = _submit(ctx, packet, [_in_scope_finding("changed")])
    assert changed["ok"] is False
    assert changed["reason"] == "quality_review_submission_conflict"
    assert (changed["attempt"], changed["corrections_remaining"]) == (1, 1)
    assert changed["terminal"] is False

    identical = _submit(ctx, packet, [_in_scope_finding("landed")])
    assert identical["ok"] is True
    assert identical["deduplicated"] is True


def test_read_back_fault_leaves_the_spent_count_unchanged_across_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, packet = _submit_context(tmp_path)
    _arm_read_back_fault(monkeypatch)

    first = _submit(ctx, packet, [_in_scope_finding("landed")])
    assert first["reason"] == "quality_review_submission_not_durable"
    assert first["durability_branch"] == "ledger_verify_not_ok"
    assert (first["attempt"], first["corrections_remaining"]) == (0, 2)

    # The receipt landed with ok=true behind the failed read-back: a call, but
    # never a failed one, so it is not a spent correction.
    audit = worker_tools.verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )
    assert len(audit["verified_payloads"]) == 1
    assert audit["call_count_by_tool"] == {"quality_review_submit": 1}
    assert audit["failed_call_count_by_tool"] == {}
    spent = worker_tools._spent_submit_attempts(ctx, "quality_review_submit")
    assert spent == 0

    # A server restart empties every in-process tally; the ledger-derived
    # count does not move, and the identical report converges on the receipt.
    monkeypatch.setattr(worker_tools, "_QUALITY_REVIEW_ATTEMPTS", {})
    monkeypatch.setattr(worker_tools, "_QUALITY_REVIEW_DURABILITY_FAILURES", {})
    assert worker_tools._spent_submit_attempts(ctx, "quality_review_submit") == spent
    again = _submit(ctx, packet, [_in_scope_finding("landed")])
    assert again["ok"] is True
    assert again["durable"] is True
    assert again["deduplicated"] is True


def test_packet_mismatch_still_spends_the_correction_budget(tmp_path: Path) -> None:
    ctx, packet = _submit_context(tmp_path)
    for _ in range(2):
        mismatch = worker_tools.quality_review_submit(
            ctx, packet_sha256="0" * 64, lens="correctness", findings=[]
        )
        assert mismatch["reason"] == "quality_review_packet_digest_mismatch"

    exhausted = _submit(ctx, packet, [_in_scope_finding("late")])
    assert exhausted["reason"] == "quality_review_correction_retry_exhausted"
    assert exhausted["attempt"] == 2
    assert exhausted["terminal"] is True


def test_quality_review_read_only_input_paths_are_strict_path_declarations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _quality_review_repo(tmp_path, monkeypatch)
    (repo / "README.md").write_text("readme\n", encoding="utf-8")
    (repo / "Makefile").write_text("all:\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "path with spaces.md").write_text("spaces\n", encoding="utf-8")
    (repo / "docs" / "contract.md").write_text("contract\n", encoding="utf-8")
    subprocess.run(
        [
            "git",
            "add",
            "README.md",
            "Makefile",
            "docs/path with spaces.md",
            "docs/contract.md",
        ],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=repo, check=True)

    assert worker_workspace.quality_review_read_only_input_paths(
        repo, read_first=["README.md"], immutable_input_paths=["Makefile"]
    ) == ["Makefile", "README.md"]
    assert worker_workspace.quality_review_read_only_input_paths(
        repo,
        read_first=[str(repo / "docs" / "path with spaces.md")],
        immutable_input_paths=[],
    ) == ["docs/path with spaces.md"]
    assert worker_workspace.quality_review_read_only_input_paths(
        repo, read_first=["docs/*.md"], immutable_input_paths=[]
    ) == ["docs/contract.md", "docs/path with spaces.md"]
    assert worker_workspace.quality_review_read_only_input_paths(
        repo, read_first=["missing.md"], immutable_input_paths=[]
    ) == []

    for invalid in (
        "/absolute",
        "../outside",
    ):
        with pytest.raises(worker_workspace.WorkspaceError):
            worker_workspace.quality_review_read_only_input_paths(
                repo, read_first=[invalid], immutable_input_paths=[]
            )

    symlink = repo / "link.md"
    try:
        symlink.symlink_to("README.md")
    except (OSError, NotImplementedError):
        return
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="symlink_path_component_forbidden",
    ):
        worker_workspace.quality_review_read_only_input_paths(
            repo, read_first=["link.md"], immutable_input_paths=[]
        )


def test_rm33_new_production_and_test_candidates_prepare_read_only_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _quality_review_repo(tmp_path, monkeypatch)
    (repo / "README.md").write_text("canonical input\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=repo, check=True)
    candidates = ["src/new_feature.py", "tests/test_new_feature.py"]
    source = worker_workspace.create_workspace(
        repo,
        "e" * 32,
        {"allowed_writes": candidates, "required_outputs": []},
        "validation",
    )
    review = None
    try:
        for relative, body in zip(candidates, ("VALUE = 33\n", "def test_value(): pass\n")):
            path = source.path / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        canonical_inputs = worker_workspace.quality_review_read_only_input_paths(
            repo,
            read_first=["README.md", *candidates],
            candidate_changed_paths=candidates,
        )
        assert canonical_inputs == ["README.md"]
        review, evidence = worker_workspace.create_quality_review_workspace(
            source, "f" * 32, candidates, "validation", canonical_inputs
        )
        assert review.allowed_writes == ()
        assert evidence["candidate_paths"] == candidates
        assert evidence["read_only_input_paths"] == ["README.md"]
        assert (review.path / "README.md").read_text(encoding="utf-8") == "canonical input\n"
        assert (review.path / candidates[0]).read_text(encoding="utf-8") == "VALUE = 33\n"
        assert (review.path / candidates[1]).read_text(encoding="utf-8") == "def test_value(): pass\n"
        assert worker_workspace.enforce_scope(review) == []
    finally:
        if review is not None:
            worker_workspace.cleanup_workspace(repo, review.path, review.home)
        worker_workspace.cleanup_workspace(repo, source.path, source.home)


def test_candidate_authority_does_not_excuse_invalid_canonical_declarations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_symlink
) -> None:
    repo = _quality_review_repo(tmp_path, monkeypatch)
    outside = tmp_path / "outside.md"
    outside.write_text("outside\n", encoding="utf-8")
    (repo / "README.md").write_text("readme\n", encoding="utf-8")
    link = repo / "link.md"
    make_symlink("README.md", link)
    assert worker_workspace.quality_review_read_only_input_paths(
        repo, read_first=["missing.md"], candidate_changed_paths=["src/new_feature.py"]
    ) == []

    for declaration in ("../outside.md", str(outside), "link.md"):
        with pytest.raises(worker_workspace.WorkspaceError):
            worker_workspace.quality_review_read_only_input_paths(
                repo,
                read_first=[declaration],
                candidate_changed_paths=["src/new_feature.py"],
            )
