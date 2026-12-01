"""NF-2026-01078: a partial ``inspected_files`` list is refused at submit.

A reviewer whose non-empty ``inspected_files`` leaves some sealed changed paths
out used to be accepted at submit and then folded as ``reviewer_could_not_inspect``
at accept, costing a whole relaunch.  The submit now refuses it with
``quality_review_inspected_files_missing:<sorted,comma-joined paths>`` while the
reviewer is still running, and that refusal of a CLEAN report does not count as a
rejected finding intent, so the corrected clean resubmit is accepted.  Empty and
full lists behave exactly as before.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub import worker_ai_tools_mcp as mcp

TOOL = "quality_review_submit"
A, B, C = "src/a.py", "src/b.py", "src/c.py"
HASHES = {A: "a" * 64, B: "b" * 64, C: "c" * 64}
PACKET = {
    "candidate": {
        "changed_paths": [{"path": path, "sha256": digest} for path, digest in HASHES.items()]
    }
}


def _rows(*paths: str) -> list[dict[str, str]]:
    return [{"path": path, "sha256": HASHES[path]} for path in paths]


# --- the submit-time rule -----------------------------------------------------


def test_partial_list_is_refused_naming_the_missing_paths() -> None:
    rows, reason = mcp._inspected_file_rows(PACKET, _rows(A))
    assert rows == []
    assert reason == f"quality_review_inspected_files_missing:{B},{C}"
    assert reason.startswith(mcp.QUALITY_REVIEW_INSPECTED_FILES_MISSING_PREFIX)


def test_full_list_is_accepted_sorted() -> None:
    rows, reason = mcp._inspected_file_rows(PACKET, _rows(C, A, B))
    assert reason == ""
    assert rows == _rows(A, B, C)


@pytest.mark.parametrize("inspected", [None, []])
def test_empty_or_absent_list_is_unchanged(inspected: object) -> None:
    assert mcp._inspected_file_rows(PACKET, inspected) == ([], "")


def test_row_faults_are_still_reported_before_coverage() -> None:
    bad = [{"path": "src/other.py", "sha256": "d" * 64}]
    assert mcp._inspected_file_rows(PACKET, bad) == (
        [],
        "quality_review_inspected_files_0_not_a_changed_path",
    )
    mismatched = [{"path": A, "sha256": "d" * 64}]
    assert mcp._inspected_file_rows(PACKET, mismatched) == (
        [],
        "quality_review_inspected_files_0_sha256_mismatch",
    )


# --- the refusal is correctable: no deadlock on the clean resubmit ------------


@pytest.fixture
def ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> mcp.WorkerToolContext:
    # The sandbox may deny fchmod; the ledger's mode is not what is tested here.
    monkeypatch.setattr(mcp, "chmod_fd", lambda fd, mode: None)
    key = tmp_path / "audit.key"
    key.write_bytes(b"k" * 32)
    return mcp.WorkerToolContext(
        task_id="QUALITY_REVIEW_nf01078",
        runner="claude",
        topic="aiworkhub",
        request_id=f"req-{tmp_path.name}",
        repo=tmp_path,
        authority_repo=tmp_path,
        source_graph_targets=(),
        session_topic="aiworkhub",
        audit_ledger_path=tmp_path / "audit.jsonl",
        audit_hmac_key_path=key,
    )


def _refuse(ctx: mcp.WorkerToolContext, ledger_reason: str, findings: list) -> dict:
    return mcp._charge_failed_submit_attempt(
        ctx,
        TOOL,
        mcp._record_rejected_finding_intent(
            ctx,
            TOOL,
            ledger_reason,
            packet_sha256="p" * 64,
            lens="correctness",
            raw_findings=findings,
        ),
    )


def test_clean_report_refused_for_partial_list_can_resubmit_clean(
    ctx: mcp.WorkerToolContext,
) -> None:
    refused = _refuse(ctx, mcp.QUALITY_REVIEW_INSPECTED_FILES_MISSING_CLEAN_TOKEN, [])
    assert refused["ok"] is False
    assert refused["rejected_intent_authenticated"] is True
    assert refused["corrections_remaining"] == 1
    assert refused["terminal"] is False

    verification = mcp.verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )
    assert verification["clean_inspected_files_missing_count_by_tool"] == {TOOL: 1}
    # The corrected clean report is NOT an empty report after a rejected intent.
    assert mcp._prior_rejected_finding_intent(ctx, TOOL) == (False, "")


def test_findings_report_refused_for_partial_list_still_counts(
    ctx: mcp.WorkerToolContext,
) -> None:
    # A report that carried findings cannot later be swapped for a clean one.
    _refuse(
        ctx,
        mcp.QUALITY_REVIEW_INSPECTED_FILES_MISSING_PREFIX.rstrip(":"),
        [{"title": "x"}],
    )
    assert mcp._prior_rejected_finding_intent(ctx, TOOL) == (True, "")


def test_other_rejections_still_count(ctx: mcp.WorkerToolContext) -> None:
    _refuse(ctx, "quality_review_inspected_files_0_sha256_mismatch", [])
    assert mcp._prior_rejected_finding_intent(ctx, TOOL) == (True, "")


def test_clean_partial_then_other_rejection_counts(ctx: mcp.WorkerToolContext) -> None:
    _refuse(ctx, mcp.QUALITY_REVIEW_INSPECTED_FILES_MISSING_CLEAN_TOKEN, [])
    _refuse(ctx, "reviewer_report_invalid", [{"title": "x"}])
    assert mcp._prior_rejected_finding_intent(ctx, TOOL) == (True, "")


def test_ledger_token_survives_the_violation_bound() -> None:
    # The ledger truncates violations at 160 chars; the token plus the intent
    # digest suffix must fit so the verifier can still recognise the row.
    suffix = "|rejected_intent_sha256=" + "0" * 64
    assert len(mcp.QUALITY_REVIEW_INSPECTED_FILES_MISSING_CLEAN_TOKEN + suffix) <= 160
