"""NF-2026-01086: a clean reviewer's sealed measurement survives its own archive.

After the review chain auto-accepts and archives a clean reviewer, its
.request.json is gone.  The sighted/blind verdict sealed while the metadata
still existed must still answer for it, and only for its own request and
submission.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import reviewer_hub_inspection as rhi

REQUEST_ID = "R-1"
SUBMISSION_ID = "S-1"
SEAL_KEY = rhi.INSPECTION_SEAL_KEY


def _clean_events(metadata_path: Path, request_id: str = REQUEST_ID) -> list[dict[str, Any]]:
    """A zero-finding reviewer whose metadata path is recorded on its events."""

    return [
        {"request_id": request_id, "task_id": "T-1", "metadata_path": str(metadata_path)},
        {
            "request_id": request_id,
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


def test_sealed_sighted_verdict_survives_deleted_metadata(tmp_path: Path) -> None:
    # The archived reviewer's metadata file no longer exists.
    events = _clean_events(tmp_path / "R-1.request.json") + [_seal_event()]

    assert rhi.overlay_unreachable(events, REQUEST_ID) is False


def test_without_seal_deleted_metadata_stays_blind(tmp_path: Path) -> None:
    events = _clean_events(tmp_path / "R-1.request.json")

    assert rhi.overlay_unreachable(events, REQUEST_ID) is True


def test_seal_for_another_request_stays_blind(tmp_path: Path) -> None:
    events = _clean_events(tmp_path / "R-1.request.json") + [
        _seal_event(request_id="R-OTHER")
    ]

    assert rhi.overlay_unreachable(events, REQUEST_ID) is True


def test_seal_for_another_submission_stays_blind(tmp_path: Path) -> None:
    events = _clean_events(tmp_path / "R-1.request.json") + [
        _seal_event(submission_id="S-OTHER")
    ]

    assert rhi.overlay_unreachable(events, REQUEST_ID) is True


def test_live_reviewer_with_verifiable_ledger_ignores_seal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Metadata readable, ledger verifiable and sealed changed paths readable:
    # the seal is never consulted, so the live measurement runs and, with no
    # candidate read, the clean report is blind.  (NF-2026-01158: an
    # unverifiable ledger or unreadable changed paths consult the seal.)
    metadata_path = tmp_path / "R-1.request.json"
    metadata_path.write_text(
        json.dumps({"task_id": "T-1", "runner": "codex", "topic": "code"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(rhi, "_verification", lambda metadata, rid: {"ok": True, "reason": ""})
    monkeypatch.setattr(
        rhi, "_candidate_changed_path_hashes", lambda metadata, receipt: {"src/x.py": "0" * 64}
    )
    events = _clean_events(metadata_path) + [_seal_event(blind=False, reads=True)]

    assert rhi.overlay_unreachable(events, REQUEST_ID) is True


def test_record_inspection_seal_without_ledger_writes_nothing(tmp_path: Path) -> None:
    class _NoLedger:
        pass

    # No event API: nothing is written, and the reviewer stays blind later.
    rhi.record_inspection_seal(_NoLedger(), REQUEST_ID, "T-1")

    assert rhi.overlay_unreachable(_clean_events(tmp_path / "R-1.request.json"), REQUEST_ID) is True


def test_record_inspection_seal_round_trips_through_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metadata_path = tmp_path / "R-1.request.json"
    metadata_path.write_text(json.dumps({"task_id": "T-1"}), encoding="utf-8")
    events = _clean_events(metadata_path)

    class _Ledger:
        def _request_events(self, rid: str) -> list[dict[str, Any]]:
            return list(events) if rid == REQUEST_ID else []

        def _append_event(self, ev: dict[str, Any]) -> dict[str, Any]:
            events.append(dict(ev))
            return ev

    before = len(events)
    with monkeypatch.context() as m:
        # Force the sighted verdict while the metadata still exists.
        m.setattr(rhi, "_measure", lambda ev, rid, *, consult_seal: (False, True))
        rhi.record_inspection_seal(_Ledger(), REQUEST_ID, "T-1")

    sealed = [ev for ev in events[before:] if ev.get("event_type") == "reviewer_inspection_sealed"]
    assert len(sealed) == 1
    assert sealed[0]["task_id"] == "T-1"
    assert events[-1][SEAL_KEY] == {
        "request_id": REQUEST_ID,
        "submission_id": SUBMISSION_ID,
        "blind": False,
        "candidate_reads_measured": True,
    }

    # The archived reviewer's metadata is gone; the sealed verdict still answers.
    metadata_path.unlink()
    assert rhi.overlay_unreachable(events, REQUEST_ID) is False


def test_record_inspection_seal_append_failure_stays_blind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _clean_events(tmp_path / "R-1.request.json")

    class _FailingLedger:
        def _request_events(self, rid: str) -> list[dict[str, Any]]:
            return list(events) if rid == REQUEST_ID else []

        def _append_event(self, ev: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("ledger write fenced")

    with monkeypatch.context() as m:
        m.setattr(rhi, "_measure", lambda ev, rid, *, consult_seal: (False, True))
        rhi.record_inspection_seal(_FailingLedger(), REQUEST_ID, "T-1")

    assert not any(ev.get("event_type") == "reviewer_inspection_sealed" for ev in events)
    assert rhi.overlay_unreachable(events, REQUEST_ID) is True
