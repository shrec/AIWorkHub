"""NF-2026-01158: a clean reviewer's seal outlives its audit key, not only its metadata.

When a reviewer finishes, its audit HMAC key is deleted while its request
metadata lingers for a while.  In that window ``_measure`` used to skip the
valid seal (consulted only when the metadata was unreadable), the live
``verify_audit_ledger`` answered ``audit_key_unreadable``, no candidate read
could be measured, and a clean empty-findings report measured blind --
``could_not_inspect`` in accept_preview until the metadata was archived.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import reviewer_hub_inspection as rhi

REQUEST_ID = "R-1"
SUBMISSION_ID = "S-1"
SEAL_KEY = rhi.INSPECTION_SEAL_KEY
CHANGED = {"src/aiworkhub/changed.py": "0" * 64}


def _metadata_with_deleted_key(tmp_path: Path) -> Path:
    """Readable metadata whose ledger exists but whose audit key is gone."""

    ledger_path = tmp_path / "R-1.audit.jsonl"
    ledger_path.write_text("", encoding="utf-8")
    metadata_path = tmp_path / "R-1.request.json"
    metadata_path.write_text(
        json.dumps(
            {
                "task_id": "T-1",
                "runner": "codex",
                "topic": "code",
                "request_id": REQUEST_ID,
                "worker_mcp": {
                    "audit_ledger_path": str(ledger_path),
                    "audit_hmac_key_path": str(tmp_path / "R-1.audit.key"),
                },
            }
        ),
        encoding="utf-8",
    )
    return metadata_path


def _clean_events(metadata_path: Path) -> list[dict[str, Any]]:
    return [
        {"request_id": REQUEST_ID, "task_id": "T-1", "metadata_path": str(metadata_path)},
        {
            "request_id": REQUEST_ID,
            "quality_review_receipt": {
                "submission_id": SUBMISSION_ID,
                "report": {"findings": []},
            },
        },
    ]


def _seal_event(
    request_id: str = REQUEST_ID,
    submission_id: str = SUBMISSION_ID,
    blind: bool = False,
    reads: bool = True,
) -> dict[str, Any]:
    return {
        "request_id": request_id,
        "event_type": "reviewer_inspection_sealed",
        SEAL_KEY: {
            "request_id": request_id,
            "submission_id": submission_id,
            "blind": blind,
            "candidate_reads_measured": reads,
        },
    }


@pytest.fixture()
def key_deleted_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    # The sealed changed paths stay readable, so ONLY the deleted key can be
    # what makes the seal answer.
    monkeypatch.setattr(rhi, "_candidate_changed_path_hashes", lambda metadata, receipt: dict(CHANGED))
    events = _clean_events(_metadata_with_deleted_key(tmp_path))
    metadata = rhi._read_metadata(events)
    assert metadata is not None
    verification = rhi._verification(metadata, REQUEST_ID)
    assert verification is not None and verification["reason"] == "audit_key_unreadable"
    return events


def test_metadata_present_key_deleted_sealed_verdict_wins(
    key_deleted_events: list[dict[str, Any]],
) -> None:
    events = key_deleted_events + [_seal_event(blind=False, reads=True)]

    assert rhi._measure(events, REQUEST_ID, consult_seal=True) == (False, True)
    assert rhi.overlay_unreachable(events, REQUEST_ID) is False


def test_metadata_present_key_deleted_without_seal_stays_blind(
    key_deleted_events: list[dict[str, Any]],
) -> None:
    assert rhi._measure(key_deleted_events, REQUEST_ID, consult_seal=True) == (True, False)
    assert rhi.overlay_unreachable(key_deleted_events, REQUEST_ID) is True


@pytest.mark.parametrize(
    "seal",
    [_seal_event(request_id="R-OTHER"), _seal_event(submission_id="S-OTHER")],
    ids=["other_request", "other_receipt"],
)
def test_seal_for_another_request_or_receipt_is_ignored(
    key_deleted_events: list[dict[str, Any]], seal: dict[str, Any]
) -> None:
    events = key_deleted_events + [seal]

    assert rhi.overlay_unreachable(events, REQUEST_ID) is True


def test_sealing_never_consults_a_seal(key_deleted_events: list[dict[str, Any]]) -> None:
    # inspection_seal measures with consult_seal=False: an old seal is no input.
    events = key_deleted_events + [_seal_event(blind=False, reads=True)]

    assert rhi._measure(events, REQUEST_ID, consult_seal=False) == (True, False)


def test_unreadable_ledger_reason_consults_seal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rhi, "_candidate_changed_path_hashes", lambda metadata, receipt: dict(CHANGED))
    monkeypatch.setattr(
        rhi, "_verification", lambda metadata, rid: {"ok": False, "reason": "audit_ledger_unreadable"}
    )
    events = _clean_events(_metadata_with_deleted_key(tmp_path))

    assert rhi.overlay_unreachable(events, REQUEST_ID) is True
    assert rhi.overlay_unreachable(events + [_seal_event()], REQUEST_ID) is False


def test_empty_changed_path_hashes_consult_seal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A verifiable ledger, but the sealed packet's changed paths are unreadable.
    monkeypatch.setattr(rhi, "_candidate_changed_path_hashes", lambda metadata, receipt: {})
    monkeypatch.setattr(rhi, "_verification", lambda metadata, rid: {"ok": True, "reason": ""})
    events = _clean_events(_metadata_with_deleted_key(tmp_path))

    assert rhi.overlay_unreachable(events, REQUEST_ID) is True
    assert rhi.overlay_unreachable(events + [_seal_event()], REQUEST_ID) is False


def test_verifiable_overlay_unreachable_outranks_seal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # NF-2026-02308: a verifiable ledger that measured refused overlay calls
    # and zero candidate reads is blind before any seal is consulted.
    monkeypatch.setattr(rhi, "_candidate_changed_path_hashes", lambda metadata, receipt: {})
    monkeypatch.setattr(
        rhi,
        "_verification",
        lambda metadata, rid: {
            "ok": True,
            "reason": "",
            "candidate_overlay_unavailable_calls": 2,
            "candidate_overlay_read_successes": 0,
        },
    )
    events = _clean_events(_metadata_with_deleted_key(tmp_path)) + [_seal_event()]

    assert rhi._measure(events, REQUEST_ID, consult_seal=True) == (True, False)
