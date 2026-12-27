"""NF-2026-03255: card status replies say only what is so.

No findings count before a review, no review_ready as the current substatus of a
finished card, no first_failure from an earlier attempt on a clean request.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import mcp_summary_folds, sdlc_outcome_metrics, server  # noqa: E402


def _reviewed(reports: Any) -> dict[str, Any]:
    """A card shaped like the stored one: reports under terminal_review.evidence.quality_gate."""

    return {
        "terminal_review": {
            "verdict": "approved",
            "evidence": {"quality_gate": {"quality_verdict": {"reviewer_reports": reports}}},
        }
    }


def _card(**extra: Any) -> dict[str, Any]:
    return {"task_id": "T-1", "title": "t", "status": "review", "runner": "r", "topic": "x", **extra}


def _envelope(card: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "returncode": 0, "command": ["show", "T-1"], "stdout": json.dumps(card), "stderr": ""}


def _show(monkeypatch, card: dict[str, Any], detail: str = "brief") -> tuple[dict[str, Any], dict[str, Any]]:
    monkeypatch.setattr(server.core, "show_task", lambda task_id, full=False: _envelope(card))
    reply = server.aiworkhub_task_show("T-1", detail=detail)
    return reply, json.loads(reply["stdout"])


def _status(monkeypatch, card: dict[str, Any], *, request_id: str = "req-1", state: str = "finished",
            event: dict[str, Any] | None = None, detail: str = "brief") -> dict[str, Any]:
    payload = {
        "ok": True,
        "request_id": request_id,
        "task_id": "T-1",
        "state": state,
        "task_card": card,  # the very object: a display fold that mutates it would show up
        "latest_event": event if event is not None else {"event": state},
    }

    class FakeManager:
        def status(self, rid: str) -> dict[str, Any]:
            return payload

    monkeypatch.setattr(server.process_launcher, "default_manager", lambda: FakeManager())
    return server.aiworkhub_agent_task_status(request_id, detail=detail)


# --- (1) findings count -----------------------------------------------------------------


@pytest.mark.parametrize("reports", [[], [None, "x"], None, "nope"])
def test_no_recorded_report_is_not_a_count(reports: Any) -> None:
    assert sdlc_outcome_metrics.review_findings_count(_reviewed(reports)) is None
    assert server._review_findings_count(_reviewed(reports)) is None
    assert sdlc_outcome_metrics.review_findings_count({}) is None


def test_recorded_reports_count_clean_zero_and_findings() -> None:
    assert sdlc_outcome_metrics.review_findings_count(_reviewed([{"findings": []}])) == 0
    two = _reviewed([{"findings": [{"a": 1}, {"b": 2}]}, {"findings": [{"c": 3}]}, {}])
    assert sdlc_outcome_metrics.review_findings_count(two) == 3


def test_server_and_metrics_share_one_implementation(monkeypatch) -> None:
    monkeypatch.setattr(sdlc_outcome_metrics, "review_findings_count", lambda card: 41)
    assert server._review_findings_count(_reviewed([])) == 41


def test_task_show_and_status_omit_count_until_a_report_exists(monkeypatch) -> None:
    for reports, expected in (([], None), ([{"findings": []}], 0), ([{"findings": [{"x": 1}]}] * 2, 2)):
        card = _card(**_reviewed(reports))
        shown, _ = _show(monkeypatch, card)
        status = _status(monkeypatch, card, state="review_ready")
        for reply in (shown, status):
            if expected is None:
                assert "review_findings_count" not in reply
            else:
                assert reply["review_findings_count"] == expected


def test_card_without_any_review_has_no_count(monkeypatch) -> None:
    shown, _ = _show(monkeypatch, _card())
    assert "review_findings_count" not in shown
    assert "review_findings_count" not in _status(monkeypatch, _card(), state="running")


# --- (2) finished card never shows review_ready as current ------------------------------


def _finished() -> dict[str, Any]:
    card = _card(status="finished", terminal_substatus="review_ready", **_reviewed([{"findings": []}]))
    card["terminal_review"]["substatus"] = "review_ready"
    return card


def test_finished_card_shows_finished_in_task_show_and_status(monkeypatch) -> None:
    for detail in ("brief", "summary"):
        _, shown = _show(monkeypatch, _finished(), detail)
        status_card = _status(monkeypatch, _finished(), detail=detail)["task_card"]
        for view in (shown, status_card):
            assert view.get("substatus", view.get("terminal_substatus")) == "finished"
            assert view.get("terminal_substatus", "finished") == "finished"
            assert view.get("terminal_review", {}).get("substatus", "finished") == "finished"
    _, summary = _show(monkeypatch, _finished(), "summary")
    assert summary[mcp_summary_folds.FINISHED_SUBSTATUS_BEFORE_KEY] == "review_ready"


def test_display_leaves_the_stored_card_byte_identical(monkeypatch) -> None:
    card = _finished()
    before = copy.deepcopy(card)
    identity = server._card_identity(before)
    reply = _status(monkeypatch, card)
    assert card == before
    assert reply["card_sha256"] == identity["card_sha256"]
    assert reply["card_bytes"] == identity["card_bytes"]
    shown, _ = _show(monkeypatch, card)
    assert card == before
    assert shown["card_sha256"] == identity["card_sha256"]
    assert mcp_summary_folds.finished_card_display(card) is not card
    assert card == before


def test_unfinished_review_ready_card_is_unchanged(monkeypatch) -> None:
    card = _card(status="review", terminal_substatus="review_ready")
    assert mcp_summary_folds.finished_card_display(card) is card
    _, shown = _show(monkeypatch, card)
    assert shown["substatus"] == "review_ready"
    assert mcp_summary_folds.FINISHED_SUBSTATUS_BEFORE_KEY not in shown
    # a finished card that never said review_ready is returned as is
    other = _card(status="finished", terminal_substatus="accepted")
    assert mcp_summary_folds.finished_card_display(other) is other


# --- (3) first_failure belongs to the described request ---------------------------------


def _earlier_failure(**extra: Any) -> dict[str, Any]:
    return {
        "substatus": "worker_failed",
        "reason": "boom",
        "evidence": {"exit_code": 3, "stdout_tail": "worker said no"},
        **extra,
    }


def test_running_request_hides_an_earlier_attempts_failure(monkeypatch) -> None:
    for state, event in (("running", {"event": "progress"}), ("finalizing", {"event": "finalizing"})):
        by_request = _card(claim_epoch=2, terminal_failure=_earlier_failure(request_id="req-0", claim_epoch=1))
        by_epoch = _card(claim_epoch=2, terminal_failure=_earlier_failure(claim_epoch=1))
        for card in (by_request, by_epoch):
            reply = _status(monkeypatch, card, request_id="req-2", state=state, event=event)
            assert "first_failure" not in reply


def test_a_request_that_failed_itself_still_shows_its_failure(monkeypatch) -> None:
    own = _card(claim_epoch=2, terminal_failure=_earlier_failure(request_id="req-2", claim_epoch=2))
    reply = _status(monkeypatch, own, request_id="req-2", state="finished")
    assert reply["first_failure"]["failure_class"] == "worker_failed"
    assert reply["first_failure"]["tail"] == "worker said no"

    same_epoch = _card(claim_epoch=2, terminal_failure=_earlier_failure(claim_epoch=2))
    assert "first_failure" in _status(monkeypatch, same_epoch, request_id="req-2")


def test_unknown_ownership_and_unnamed_request_keep_the_failure() -> None:
    forced = _card(claim_epoch=2, terminal_failure=_earlier_failure())
    assert mcp_summary_folds.first_failure_from_status({}, forced, request_id="req-2") is not None
    older = _card(claim_epoch=2, terminal_failure=_earlier_failure(request_id="req-0"))
    assert mcp_summary_folds.first_failure_from_status({}, older) is not None
    assert mcp_summary_folds.first_failure_from_status({}, older, request_id="req-2") is None


def test_blocker_reason_of_an_earlier_attempt_is_ignored_with_its_failure() -> None:
    card = _card(blocker_reason="old reason", terminal_failure=_earlier_failure(request_id="req-0"))
    assert mcp_summary_folds.first_failure_from_status({}, card, request_id="req-2") is None
    assert mcp_summary_folds.first_failure_from_status({}, card)["tail"] == "worker said no"


def test_this_requests_own_validation_failure_is_kept(monkeypatch) -> None:
    card = _card(claim_epoch=2, terminal_failure=_earlier_failure(request_id="req-0", claim_epoch=1))
    event = {"event": "finished", "validation": [{"command": "pytest -q", "returncode": 1, "stderr_tail": "bad"}]}
    reply = _status(monkeypatch, card, request_id="req-2", event=event)
    assert reply["first_failure"]["command"] == "pytest -q"
