"""NF-2026-01177: a stateless trailing ledger row never hides a finished reviewer.

Field case: a correctness reviewer request exited 0 with ``review_ready`` and
a verified ``quality_review_receipt`` (findings_count 1). Later, accept_preview
reported its lens as ``state ""``, ``usable False`` and blocked on
``required_reviewer_missing:correctness``; review_packet showed no findings.

Cause: ``_latest_by_request`` REPLACES the row per request with the newest
event, so a trailing row that carries no ``state`` (progress/audit/janitor
bookkeeping) became the attempt's state ``""``. That is neither usable nor a
late-finalize row, so the NF-2026-01680 walk-back never ran.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    manager_card_amend,
    process_launcher_accept_review as accept_review,
    quality_evidence,
    task_store,
)

TASK, REQ, REVIEWER_TASK, RID = "T-1", "R-1", "QR-CORRECTNESS", "rq-correctness"
PACKET = "d" * 64
FINDING = {
    "finding_id": "F-1",
    "severity": "major",
    "title": "off-by-one in the decided fold",
}


def _reviewer_card() -> dict:
    report = {"lens": "correctness", "findings": [FINDING], "findings_count": 1}
    return {
        "task_id": REVIEWER_TASK,
        "topic": "quality_review",
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {
                "quality_review": {
                    "lens": "correctness",
                    "packet_sha256": PACKET,
                    "target_task_id": TASK,
                    "target_request_id": REQ,
                },
                "quality_review_receipt": {
                    "packet_sha256": PACKET,
                    "reviewer": {"request_id": RID},
                    "report": report,
                },
            },
        },
    }


def _store(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    readiness = task_store.storage_readiness(repo)
    card = _reviewer_card()
    conn = sqlite3.connect(readiness.canonical_db)
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, runner, topic, mode, status, "
            "worker_status, priority, objective, card_json, created_at, "
            "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                card["task_id"], "reviewer", "quality_review", "auto", "review",
                "done", 5, "review", json.dumps(card),
                "2026-09-08T00:00:00+00:00", "2026-09-08T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return repo


class _LedgerManager:
    """The two ledger reads ``reviewer_evidence`` uses; no live reviewers."""

    def __init__(self, repo: Path, ledgers: dict[str, list[dict]]) -> None:
        self.repo = repo
        self._ledgers = ledgers

    def _latest_by_request(self) -> dict[str, dict]:
        # The production projection replaces the row per request.
        return {rid: dict(events[-1]) for rid, events in self._ledgers.items()}

    def _request_events(self, request_id: str) -> list[dict]:
        return [dict(event) for event in self._ledgers.get(request_id, [])]


def _row(state: str = "", finished_at: str = "", **extra) -> dict:
    row = {"task_id": REVIEWER_TASK, "finished_at": finished_at, **extra}
    if state:
        row["state"] = state
    return row


def _stateless(**extra) -> dict:
    # A trailing bookkeeping row: the request's task id, no ``state`` at all.
    return {"task_id": REVIEWER_TASK, "event": "heartbeat", **extra}


_REVIEW_READY = _row("review_ready", "2026-09-08T01:00:00+00:00")
_TAILS = {
    "stateless": _stateless(),
    "finalize_failed": _row("finalize_failed", "2026-09-08T03:00:00+00:00"),
}


def _fold(rows: list[dict]) -> dict:
    return accept_review.fold_accept_blockers(
        reviewers=rows,
        reviewer_request_ids=None,
        risk_profile={"required_reviewer_lenses": ["correctness"]},
        terminal_substatus="review_ready",
    )


def _lens_states(monkeypatch, manager) -> list[dict]:
    monkeypatch.setattr(
        quality_evidence,
        "resolve_risk_profile",
        lambda *_a, **_k: {"required_reviewer_lenses": ["correctness"]},
    )
    card = {
        "task_id": TASK,
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {"request_identity": {"request_id": REQ}, "changed_paths": []},
        },
    }
    return manager_card_amend.required_reviewer_lens_states(card, manager=manager)


# --------------------------------------------------------------------------- #
# Reproduction: the finished reviewer stays usable behind its trailing row.
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("tail", sorted(_TAILS))
def test_review_ready_reviewer_with_trailing_row_stays_usable(
    tmp_path, monkeypatch, tail
):
    repo = _store(tmp_path)
    manager = _LedgerManager(repo, {
        RID: [_row("running"), _REVIEW_READY, _TAILS[tail]],
    })

    rows = accept_review.reviewer_evidence(manager, TASK, REQ)

    assert [(r["request_id"], r["state"], r["usable"]) for r in rows] == [
        (RID, "review_ready", True),
    ]
    assert rows[0]["state_unknown"] is False
    assert accept_review.bound_reviewer_request_ids(manager, TASK, REQ) == [RID]

    # accept_preview's fold: the lens is present, never "missing".
    folded = _fold(rows)
    kinds = {blocker["kind"] for blocker in folded["blockers"]}
    assert "required_reviewer_missing" not in kinds
    assert "reviewer_state_unknown" not in kinds
    assert "quality_reviewer_not_review_ready" not in kinds
    assert folded["reviewer_request_ids"] == [RID]
    [per_lens] = folded["per_lens"]
    assert (per_lens["request_id"], per_lens["state"], per_lens["usable"]) == (
        RID, "review_ready", True,
    )
    assert per_lens["has_verified_report"] is True

    # review_packet's reviewer reports: the sealed receipt's finding surfaces.
    reports = accept_review.preview_reviewer_reports(manager, TASK, REQ, [RID])
    assert [r["reviewer_request_id"] for r in reports] == [RID]
    assert reports[0]["findings"] == [FINDING]

    # task_show.required_reviewer_lenses agrees with reviewer_evidence.
    assert _lens_states(monkeypatch, manager) == [{
        "lens": "correctness",
        "state": "verified",
        "reviewer_request_id": RID,
        "has_verified_report": True,
    }]


def test_several_stateless_rows_after_late_finalize_still_walk_back(tmp_path):
    repo = _store(tmp_path)
    manager = _LedgerManager(repo, {
        RID: [
            _row("running"), _REVIEW_READY,
            _stateless(), _row("finalize_abandoned"), _stateless(), _stateless(),
        ],
    })

    rows = accept_review.reviewer_evidence(manager, TASK, REQ)

    assert [(r["state"], r["usable"]) for r in rows] == [("review_ready", True)]


# --------------------------------------------------------------------------- #
# Fail closed: no stateful row is unknown with a cause, never "".
# --------------------------------------------------------------------------- #

def test_request_with_no_stateful_row_reports_state_unknown(tmp_path, monkeypatch):
    repo = _store(tmp_path)
    manager = _LedgerManager(repo, {RID: [_stateless(), _stateless()]})

    rows = accept_review.reviewer_evidence(manager, TASK, REQ)

    assert len(rows) == 1
    row = rows[0]
    assert row["request_id"] == RID
    assert row["state"] == accept_review.REVIEWER_STATE_UNKNOWN == "state_unknown"
    assert row["state"] != ""
    assert row["usable"] is False
    assert row["state_unknown"] is True
    assert row["state_unknown_cause"] == accept_review.REVIEWER_NO_STATEFUL_ROW_CAUSE

    kinds = [blocker["kind"] for blocker in _fold(rows)["blockers"]]
    assert "reviewer_state_unknown" in kinds
    assert "required_reviewer_missing" not in kinds
    assert accept_review.preview_reviewer_reports(manager, TASK, REQ, [RID]) == []

    [lens_state] = _lens_states(monkeypatch, manager)
    assert lens_state["state"] == "state_unknown"
    assert lens_state["has_verified_report"] is False


def test_unreadable_ledger_behind_a_stateless_row_names_its_cause(tmp_path):
    repo = _store(tmp_path)

    class _Unreadable(_LedgerManager):
        def _request_events(self, request_id: str) -> list[dict]:
            raise OSError("ledger_unreadable")

    manager = _Unreadable(repo, {RID: [_REVIEW_READY, _stateless()]})

    rows = accept_review.reviewer_evidence(manager, TASK, REQ)

    assert [(r["state"], r["usable"], r["state_unknown"]) for r in rows] == [
        ("state_unknown", False, True),
    ]
    assert rows[0]["state_unknown_cause"] == "ledger_unreadable:OSError"


# --------------------------------------------------------------------------- #
# Regression: an explicit later cancel/failure still voids the success.
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("void", ["cancelled", "failed"])
def test_cancel_or_failure_before_stateless_tail_still_voids_success(
    tmp_path, monkeypatch, void
):
    repo = _store(tmp_path)
    manager = _LedgerManager(repo, {
        RID: [
            _REVIEW_READY,
            _row(void, "2026-09-08T01:30:00+00:00"),
            _stateless(),
        ],
    })

    rows = accept_review.reviewer_evidence(manager, TASK, REQ)

    assert [(r["request_id"], r["state"], r["usable"]) for r in rows] == [
        (RID, void, False),
    ]
    assert rows[0]["state_unknown"] is False
    assert accept_review.preview_reviewer_reports(manager, TASK, REQ, [RID]) == []
    [lens_state] = _lens_states(monkeypatch, manager)
    assert lens_state["state"] == "not_review_ready"


@pytest.mark.parametrize(
    ("states", "expected"),
    [
        (["running", "review_ready", ""], "review_ready"),
        (["running", "accepted", "", "finalize_failed", ""], "accepted"),
        (["review_ready", "cancelled", ""], "cancelled"),
        (["review_ready", "cancelled", "finalize_abandoned", ""], "finalize_abandoned"),
        (["running", ""], "running"),
        (["", ""], ""),
    ],
)
def test_decided_event_skips_stateless_rows(states, expected):
    events = [{"state": state} if state else {"event": "progress"} for state in states]
    decided = accept_review._reviewer_decided_event(events)
    assert str(decided.get("state") or "") == expected


def test_live_unbound_reviewer_with_stateless_tail_stays_running(
    tmp_path, monkeypatch
):
    # A running reviewer whose card carries no binding yet is listed from its
    # ledger event alone (NF-2026-01058); its stateless audit/heartbeat tail
    # must be walked too, so it reads "running", never "state_unknown".
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    live_rid, live_task = "rq-live", "QR-LIVE"

    class _Live(_LedgerManager):
        def _live_lens_reviewers(self, latest, parent_task_id, parent_request_id):
            return [(live_rid, {
                "task_id": live_task,
                "quality_review_attempt": {"lens": "correctness"},
            })]

    manager = _Live(repo, {
        live_rid: [
            {"task_id": live_task, "state": "running"},
            {"task_id": live_task, "event": "heartbeat"},
        ],
    })

    rows = accept_review.reviewer_evidence(manager, TASK, REQ)

    assert [(r["task_id"], r["state"], r["running"], r["state_unknown"]) for r in rows] == [
        (live_task, "running", True, False),
    ]
    blockers = _fold(rows)["blockers"]
    kinds = [blocker["kind"] for blocker in blockers]
    assert "reviewer_state_unknown" not in kinds
    [missing] = [b for b in blockers if b["kind"] == "required_reviewer_missing"]
    assert missing["reviewer_running"] is True
    [lens_state] = _lens_states(monkeypatch, manager)
    assert lens_state["state"] == "running"
