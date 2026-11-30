"""NF-2026-01061: a reviewer receipt carrying ``inspected_files`` seals.

The submit tool adds ``report.inspected_files`` only when the reviewer supplies
it; the finalization schema must admit that optional key and still refuse any
other unknown report key.
"""

from __future__ import annotations

import copy

import pytest

from aiworkhub import quality_evidence, quality_reviewer
from aiworkhub.quality_review_receipt import _enforce_quality_review_receipt_schema
from aiworkhub.worker_workspace import WorkspaceError

_SHA = "a" * 64


def _receipt(**report_extra: object) -> dict:
    return {
        "schema_id": quality_reviewer.RECEIPT_SCHEMA_ID,
        "packet_sha256": _SHA,
        "submission_id": "b" * 64,
        "physical_submission_count": 1,
        "logical_submission_count": 1,
        "target": {"request_id": "r", "task_id": "t", "claim_epoch": 1},
        "reviewer": {"request_id": "rr", "task_id": "rt", "provider": "claude_cli"},
        "report": {
            "lens": "correctness",
            "provider": "claude_cli",
            "read_only": True,
            "can_mutate_repo": False,
            "findings": [],
            **report_extra,
        },
        "authority": {
            "process_identity_verified": True,
            "audit_verified": True,
            "terminal_state": "review_ready",
        },
    }


def test_receipt_without_inspected_files_seals() -> None:
    receipt = _receipt()
    assert _enforce_quality_review_receipt_schema(copy.deepcopy(receipt), "claude_cli") == receipt


def test_receipt_with_inspected_files_seals() -> None:
    rows = [{"path": "src/x.py", "sha256": _SHA}]
    receipt = _receipt(**{quality_evidence.REVIEWER_INSPECTED_FILES_KEY: rows})
    sealed = _enforce_quality_review_receipt_schema(receipt, "claude_cli")
    assert sealed["report"][quality_evidence.REVIEWER_INSPECTED_FILES_KEY] == rows


def test_receipt_with_unknown_report_key_is_refused() -> None:
    with pytest.raises(WorkspaceError, match="quality_review_report_keys_invalid"):
        _enforce_quality_review_receipt_schema(_receipt(extra=1), "claude_cli")


def test_receipt_missing_required_report_key_is_refused() -> None:
    receipt = _receipt()
    del receipt["report"]["findings"]
    with pytest.raises(WorkspaceError, match="quality_review_report_keys_invalid"):
        _enforce_quality_review_receipt_schema(receipt, "claude_cli")
