"""NF-2026-02596: auto-accept refusals by reason and manager wait during another accept.

The lane already records why it declined a candidate (``auto_accept_declined``); the metric
only counts it. ``auto_accept_lane`` is untouched, so reviewer findings and high risk are
still declined by the lane itself.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import auto_accept_lane, sdlc_outcome_metrics, sdlc_phase_timeline  # noqa: E402


def _patch_acceptance(monkeypatch) -> None:
    # Whether an acceptance receipt verifies is not what these tests measure.
    monkeypatch.setattr(
        sdlc_outcome_metrics,
        "_first_verified_acceptance",
        lambda history, _repo: sdlc_outcome_metrics._Acceptance(
            0, "r", 1, f"key-{history[0]['task_id']}", 1.0, 0
        ),
    )


def _events(declined_payload=None, *, declined: bool = True) -> list[dict]:
    events = [
        {"event_id": "e1", "task_id": "A", "event": "accept_review"},
        {"event_id": "e2", "task_id": "A", "event": "auto_accepted"},
        {"event_id": "e3", "task_id": "B", "event": "accept_review"},
        {"event_id": "e5", "task_id": "C", "event": "accept_review"},
        {"event_id": "e6", "task_id": "QUALITY_REVIEW_X", "event": "accept_review"},
    ]
    if declined:
        events.insert(
            3,
            {
                "event_id": "e4",
                "task_id": "B",
                "event": auto_accept_lane.EVENT_DECLINED,
                "payload": declined_payload
                if declined_payload is not None
                else {
                    "state": "declined",
                    "reasons": [
                        "reviewer_defect_findings:2",
                        "risk_tier_not_low_or_medium:high",
                    ],
                },
            },
        )
    return events


def test_refusals_are_counted_by_reason_prefix(monkeypatch) -> None:
    _patch_acceptance(monkeypatch)
    result = sdlc_outcome_metrics.aggregate(_events(), [], repository_id="repo-one")
    assert result["auto_accept_refusals"] == {
        "candidates": 3,
        "refused": 2,
        "by_reason": {
            "no_lane_attempt": 1,
            "reviewer_defect_findings": 1,
            "risk_tier_not_low_or_medium": 1,
        },
        "by_detail": {
            "reviewer_defect_findings:2": 1,
            "risk_tier_not_low_or_medium:high": 1,
        },
        "event": auto_accept_lane.EVENT_DECLINED,
    }
    assert result["auto_accept_refusals"]["candidates"] == result["auto_accepted"]["lane_denominator"]
    assert result["auto_accepted"] == {
        "numerator": 1,
        "denominator": 3,
        "lane_denominator": 3,
        "event": auto_accept_lane.EVENT_AUTO_ACCEPTED,
    }


def test_declined_event_without_readable_reasons_is_counted_unrecorded(monkeypatch) -> None:
    _patch_acceptance(monkeypatch)
    for payload in ({"state": "declined", "reasons": []}, {"state": "declined"}, "{not json"):
        result = sdlc_outcome_metrics.aggregate(
            _events(payload), [], repository_id="repo-one"
        )
        assert result["auto_accept_refusals"]["by_reason"] == {
            "no_lane_attempt": 1,
            "reasons_unrecorded": 1,
        }


def test_newest_declined_event_wins_and_a_reason_counts_once_per_candidate(monkeypatch) -> None:
    _patch_acceptance(monkeypatch)
    events = _events()
    events.insert(
        4,
        {
            "event_id": "e4b",
            "task_id": "B",
            "event": auto_accept_lane.EVENT_DECLINED,
            "payload_json": '{"reasons": ["accept_refused:a", "accept_refused:b"]}',
        },
    )
    refusals = sdlc_outcome_metrics.aggregate(events, [], repository_id="repo-one")[
        "auto_accept_refusals"
    ]
    assert refusals["by_reason"] == {"accept_refused": 1, "no_lane_attempt": 1}
    assert refusals["refused"] == 2


def _record(ready, started, accepted) -> dict:
    return {
        "created_at": None, "claimed_at": None, "started_at": None, "card_failure": None,
        "manager_ready_at": ready, "accept_started_at": started, "accepted_at": accepted,
    }


def _wait(evidence, ids) -> dict:
    return sdlc_phase_timeline.summarize(evidence, ids)["manager_wait_during_accept"]


def test_manager_wait_overlapping_another_accept_is_counted() -> None:
    evidence = sdlc_phase_timeline.PhaseEvidence(
        {
            "T1": _record("2026-10-01T09:00:00Z", "2026-10-01T10:00:00Z", "2026-10-01T10:02:00Z"),
            "T2": _record("2026-10-01T09:59:00Z", "2026-10-01T10:01:00Z", "2026-10-01T10:03:00Z"),
        },
        available=True,
    )
    assert _wait(evidence, ["T1", "T2"]) == {
        "available": True,
        "cards_known": 2,
        "cards_unknown": 0,
        "cards_waiting_during_accept": 1,
        "overlap_seconds_total": 60.0,
        "median_overlap_seconds": 30.0,
    }


def test_overlapping_accepts_are_merged_not_summed() -> None:
    evidence = sdlc_phase_timeline.PhaseEvidence(
        {
            "W": _record("2026-10-01T10:00:00Z", "2026-10-01T10:10:00Z", "2026-10-01T10:11:00Z"),
            "X": _record("2026-10-01T09:00:00Z", "2026-10-01T10:01:00Z", "2026-10-01T10:05:00Z"),
            "Y": _record("2026-10-01T09:00:00Z", "2026-10-01T10:03:00Z", "2026-10-01T10:07:00Z"),
        },
        available=True,
    )
    # X and Y accepts cover 10:01-10:07 together (360s), not 240 + 240.
    summary = _wait(evidence, ["W", "X", "Y"])
    # W waits 10:00-10:10 and sees that merged 360s; X waits 09:00-10:01 and sees no other
    # accept; Y waits 09:00-10:03 and sees X's 10:01-10:03 (120s).
    assert summary["cards_known"] == 3
    assert summary["cards_waiting_during_accept"] == 2
    assert summary["overlap_seconds_total"] == 360.0 + 0.0 + 120.0


def test_unusable_stamps_are_unknown_never_zero() -> None:
    evidence = sdlc_phase_timeline.PhaseEvidence(
        {
            "T1": _record("2026-10-01T09:00:00Z", "2026-10-01T10:00:00Z", "2026-10-01T10:02:00Z"),
            "MISSING": _record(None, "2026-10-01T10:00:00Z", "2026-10-01T10:02:00Z"),
            "BAD": _record("not-a-time", "2026-10-01T10:00:00Z", "2026-10-01T10:02:00Z"),
            "NEG": _record("2026-10-01T11:00:00Z", "2026-10-01T10:00:00Z", "2026-10-01T10:02:00Z"),
            "QUALITY_REVIEW_X": _record(None, "2026-10-01T10:00:00Z", "2026-10-01T10:01:00Z"),
        },
        available=True,
    )
    summary = _wait(evidence, ["T1", "MISSING", "BAD", "NEG", "QUALITY_REVIEW_X", "GONE"])
    # T1 is the only readable wait; the reviewer card is not counted either way.
    assert summary["cards_known"] == 1
    assert summary["cards_unknown"] == 4
    assert summary["cards_waiting_during_accept"] == 0
    assert summary["overlap_seconds_total"] == 0.0


def test_unavailable_evidence_is_typed_unknown() -> None:
    evidence = sdlc_phase_timeline.PhaseEvidence(failure="store_error")
    assert _wait(evidence, ["T1", "T2", "QUALITY_REVIEW_X"]) == {
        "available": False,
        "cards_known": 0,
        "cards_unknown": 2,
        "cards_waiting_during_accept": 0,
        "overlap_seconds_total": None,
        "median_overlap_seconds": None,
    }
    assert _wait(None, ["T1"])["cards_unknown"] == 1
