"""NF-2026-01117: the inspection seal is written from the card's receipt.

Production order: the reviewer reaches review_ready with NO process event
carrying its ``quality_review_receipt`` (the card holds it), the chain seals,
then ``accept_review`` appends the ``accepted`` event -- the first one with the
receipt -- and removes the workspace.  NF-2026-01086's tests put the receipt on
the events before sealing, so they passed while production wrote 0 seals over
105 reviewer accepts and every clean archived reviewer measured blind.
"""

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import reviewer_hub_inspection as rhi

REQUEST_ID = "R-1"
SUBMISSION_ID = "S-1"
RECEIPT = {"submission_id": SUBMISSION_ID, "report": {"findings": []}}


def _pre_accept_events(metadata_path: Path) -> list[dict[str, Any]]:
    """review_ready as production records it: metadata path, no receipt."""

    return [
        {"request_id": REQUEST_ID, "task_id": "T-1", "metadata_path": str(metadata_path)},
        {"request_id": REQUEST_ID, "state": "review_ready"},
    ]


class _Ledger:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.events = events

    def _request_events(self, rid: str) -> list[dict[str, Any]]:
        return list(self.events) if rid == REQUEST_ID else []

    def _append_event(self, ev: dict[str, Any]) -> dict[str, Any]:
        self.events.append(dict(ev))
        return ev


def _sighted_when_receipt_visible(ev: list[Any], rid: str, *, consult_seal: bool) -> tuple[bool, bool]:
    # The measurement only judges a report it can see.
    receipt = rhi._sealed_receipt(ev)
    assert receipt is not None and receipt["submission_id"] == SUBMISSION_ID
    return False, True


def _accept_and_archive(events: list[dict[str, Any]], metadata_path: Path) -> None:
    events.append({"request_id": REQUEST_ID, "state": "accepted", "quality_review_receipt": RECEIPT})
    metadata_path.unlink()


@pytest.fixture()
def metadata_path(tmp_path: Path) -> Path:
    path = tmp_path / "R-1.request.json"
    path.write_text(json.dumps({"task_id": "T-1"}), encoding="utf-8")
    return path


def test_seal_from_card_receipt_survives_accept_and_archive(
    metadata_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _pre_accept_events(metadata_path)
    ledger = _Ledger(events)
    monkeypatch.setattr(rhi, "_measure", _sighted_when_receipt_visible)

    assert rhi.record_inspection_seal(ledger, REQUEST_ID, "T-1", RECEIPT) is True
    monkeypatch.undo()

    sealed = [ev for ev in events if ev.get("event_type") == "reviewer_inspection_sealed"]
    assert [ev[rhi.INSPECTION_SEAL_KEY]["submission_id"] for ev in sealed] == [SUBMISSION_ID]
    _accept_and_archive(events, metadata_path)
    assert rhi.overlay_unreachable(events, REQUEST_ID) is False


def test_without_card_receipt_no_seal_and_archived_reviewer_is_blind(
    metadata_path: Path,
) -> None:
    # The pre-fix call: nothing to bind, nothing sealed, blind after archive.
    events = _pre_accept_events(metadata_path)

    assert rhi.record_inspection_seal(_Ledger(events), REQUEST_ID, "T-1") is False
    _accept_and_archive(events, metadata_path)
    assert rhi.overlay_unreachable(events, REQUEST_ID) is True


def test_receipt_already_on_events_wins(metadata_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events = _pre_accept_events(metadata_path) + [
        {"request_id": REQUEST_ID, "quality_review_receipt": RECEIPT}
    ]
    monkeypatch.setattr(rhi, "_measure", _sighted_when_receipt_visible)
    other = {"submission_id": "S-OTHER", "report": {"findings": []}}

    seal = rhi.inspection_seal(events, REQUEST_ID, other)

    assert seal is not None and seal["submission_id"] == SUBMISSION_ID


def test_review_orchestrator_passes_the_receipt_when_sealing() -> None:
    source = Path(__file__).resolve().parents[1] / "src" / "aiworkhub" / "review_orchestrator.py"
    calls = [
        node
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "record_inspection_seal"
    ]

    assert calls, "the review chain no longer seals reviewers"
    for call in calls:
        assert len(call.args) == 4 or any(kw.arg == "receipt" for kw in call.keywords)
