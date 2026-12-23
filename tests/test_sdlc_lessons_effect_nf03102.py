"""Accepted outcomes split by the lessons state each launch recorded (NF-2026-03102).

The running event carries ``prompt_budget.lessons.state`` beside ``advisor_status``; it rides
on the same projected row. A task is keyed by the states of all its launches, a task launched
before the state was recorded is ``unknown`` (never ``none`` or ``held_out``), and the
delivered / held_out comparison is MEASURED only with 20 accepted tasks in both groups.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from aiworkhub import sdlc_outcome_metrics
from test_sdlc_outcome_metrics import _REPO, _decided


def _aggregate(
    events: list[dict[str, Any]],
    order: list[str],
    advisor_rows: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    attempts = (
        None
        if advisor_rows is None
        else sdlc_outcome_metrics.AttemptEvidence(available=True, advisor_rows=tuple(advisor_rows))
    )
    return sdlc_outcome_metrics.aggregate(
        events,
        [],
        repository_id=_REPO,
        cohort=sdlc_outcome_metrics.DecidedTaskCohort(tuple(order), frozenset(order)),
        attempts=attempts,
        task_cards={},
    )["by_lessons"]


def _launch_row(request_id: str, state: str | None, task_id: str | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {"request_id": request_id, "advisor_status": "advisor_off"}
    if state is not None:
        row["lessons_state"] = state
    if task_id is not None:
        row["task_id"] = task_id
    return row


def _counts(section: dict[str, Any]) -> dict[str, int]:
    return {name: part["accepted"] for name, part in section["partitions"].items()}


def test_partitions_follow_task_precedence_and_never_invent_a_control() -> None:
    events: list[dict[str, Any]] = []
    order: list[str] = []
    rows: list[dict[str, Any]] = []
    for task_id, rejections in (
        ("DELIV", 1), ("HELD", 0), ("NONE", 0), ("UNAV", 0), ("OLD", 0), ("MIX", 0), ("BYREQ", 0),
    ):
        request_id = _decided(events, task_id, rejections=rejections)
        order.append(task_id)
        if task_id == "DELIV":
            # First launch delivered, the rework relaunch (its own request id) recorded none.
            rows += [
                _launch_row(request_id, "delivered", "DELIV"),
                _launch_row("R-DELIV-rework", "none", "DELIV"),
            ]
        elif task_id == "HELD":
            rows += [_launch_row(request_id, "held_out", "HELD"),
                     _launch_row("R-HELD-rework", "unavailable", "HELD")]
        elif task_id == "NONE":
            rows += [_launch_row(request_id, "none", "NONE"),
                     _launch_row("R-NONE-rework", "unavailable", "NONE")]
        elif task_id == "UNAV":
            rows.append(_launch_row(request_id, "unavailable", "UNAV"))
        elif task_id == "MIX":
            rows += [_launch_row("R-MIX-a", "held_out", "MIX"),
                     _launch_row("R-MIX-b", "delivered", "MIX")]
        elif task_id == "BYREQ":
            # No task id on the row: the accepted request's own state is used.
            rows.append(_launch_row(request_id, "held_out"))
        else:
            # A launch before the state existed, plus a row of an invalid state.
            rows += [_launch_row(request_id, None), _launch_row("R-OLD-x", "bogus", "OLD")]
    section = _aggregate(events, order, rows)

    assert list(section["partitions"]) == list(sdlc_outcome_metrics.LESSONS_PARTITIONS)
    assert list(section["partitions"]) == [
        "delivered", "held_out", "none", "unavailable", "unknown",
    ]
    assert _counts(section) == {
        "delivered": 2, "held_out": 2, "none": 1, "unavailable": 1, "unknown": 1,
    }
    assert section["denominator"] == sum(_counts(section).values()) == 7
    # DELIV counts once, as delivered, and as reject_or_rework despite its 'none' relaunch.
    delivered = section["partitions"]["delivered"]
    assert (delivered["reject_or_rework"]["numerator"], delivered["accepted"]) == (1, 2)
    assert section["partitions"]["unknown"]["reject_or_rework"]["numerator"] == 0
    assert delivered["cost_state"] == "UNKNOWN"
    assert section["partitions"]["none"]["review_rounds_per_accepted_task"]["numerator"] == 1
    assert section["evidence"] == "read" and section["truncated"] is False
    assert section["schema_id"] == sdlc_outcome_metrics.LESSONS_SCHEMA_ID
    boundary = section["claim_boundary"]
    assert "'none' is not a control group" in boundary and "Only held_out" in boundary


def test_without_any_lessons_evidence_every_task_is_unknown() -> None:
    events: list[dict[str, Any]] = []
    order = []
    for task_id in ("A", "B"):
        _decided(events, task_id)
        order.append(task_id)
    for rows in (None, [], [_launch_row("R-A", None)]):
        section = _aggregate(events, order, rows)
        assert _counts(section) == {
            "delivered": 0, "held_out": 0, "none": 0, "unavailable": 0, "unknown": 2,
        }
        assert section["partitions"]["none"]["cost_state"] == "UNMEASURED"
        assert section["comparison"]["state"] == "INSUFFICIENT"
    assert _aggregate(events, order, None)["evidence"] == "UNKNOWN"


def _comparison_population(
    delivered: int, held_out: int
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    events: list[dict[str, Any]] = []
    order: list[str] = []
    rows: list[dict[str, Any]] = []
    for state, total in (("delivered", delivered), ("held_out", held_out)):
        for number in range(total):
            task_id = f"{state}-{number}"
            reworked = state == "held_out" and number % 2 == 0
            request_id = _decided(events, task_id, rejections=1 if reworked else 0)
            order.append(task_id)
            rows.append(_launch_row(request_id, state, task_id))
    return events, order, rows


def test_comparison_is_insufficient_below_twenty_accepted_per_group() -> None:
    for delivered, held_out in ((19, 20), (20, 19), (0, 0)):
        comparison = _aggregate(*_comparison_population(delivered, held_out))["comparison"]
        assert comparison["state"] == "INSUFFICIENT"
        assert comparison["delivered"]["accepted"] == delivered
        assert comparison["held_out"]["accepted"] == held_out
        assert comparison["first_pass_share_difference"] is None
        assert comparison["delivered"]["first_pass_share"] is None
        assert comparison["minimum_accepted_per_group"] == 20


def test_comparison_is_measured_with_both_shares_and_the_difference() -> None:
    comparison = _aggregate(*_comparison_population(20, 20))["comparison"]

    assert comparison["state"] == "MEASURED"
    assert comparison["delivered"] == {"accepted": 20, "first_pass": 20, "first_pass_share": 1.0}
    assert comparison["held_out"] == {"accepted": 20, "first_pass": 10, "first_pass_share": 0.5}
    assert comparison["first_pass_share_difference"] == 0.5


def test_lessons_state_is_read_from_the_running_event_only() -> None:
    state_of = sdlc_outcome_metrics.lessons_state_of
    recorded = {"prompt_budget": {"lessons": {"state": "held_out", "ids": [], "bytes": 0}}}
    assert state_of(recorded) == "held_out"
    for absent in (
        {}, {"prompt_budget": None}, {"prompt_budget": {}}, {"prompt_budget": {"lessons": []}},
        {"prompt_budget": {"lessons": {"state": "maybe"}}},
        {"prompt_budget": {"lessons": {"state": 3}}},
    ):
        assert state_of(absent) is None, absent


def _projected(event: dict[str, Any]) -> list[dict[str, Any]]:
    advisor: list[dict[str, Any]] = []
    sdlc_outcome_metrics._collect_ledger_row(
        json.dumps(event).encode(), None, None, advisor, None
    )
    return advisor


def test_the_advisor_row_carries_lessons_and_stays_unchanged_without_them() -> None:
    running = {
        "request_id": "R-1", "task_id": "T-1", "state": "running", "advisor_status": "advisor_off",
        "prompt_budget": {"lessons": {"state": "delivered", "ids": ["L1"], "bytes": 9}},
    }
    assert _projected(running) == [{
        "request_id": "R-1", "advisor_status": "advisor_off", "lessons_state": "delivered",
        "task_id": "T-1",
    }]
    legacy = {"request_id": "R-2", "task_id": "T-2", "advisor_status": "advisor_off"}
    assert _projected(legacy) == [{"request_id": "R-2", "advisor_status": "advisor_off"}]


def test_a_segment_cached_before_the_lessons_state_is_not_served(tmp_path: Path) -> None:
    cache = tmp_path / "segments.json"
    entry = {
        "size": 1, "mtime_ns": 1, "ino": 1, "row_limit": 1, "committed": 1,
        "committed_oversized": 0, "oversized": 0, "discarded_tail": False,
        "rows": [], "review_ready": [], "advisor": [{"request_id": "R", "advisor_status": None}],
        "launch": [],
    }
    version = sdlc_outcome_metrics._SEGMENT_CACHE_VERSION
    assert version >= 7
    for written, expected in ((version - 1, {}), (version, {"seg": entry})):
        cache.write_text(
            json.dumps({"version": written, "segments": {"seg": entry}}), encoding="utf-8"
        )
        assert sdlc_outcome_metrics._load_segment_cache(cache) == expected
