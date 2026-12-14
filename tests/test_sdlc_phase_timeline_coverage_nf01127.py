"""NF-2026-01127: phase timing on every card, whatever lane decided it.

* A reviewer card (``QUALITY_REVIEW_*``) has no validation, finalization remainder,
  reviewers or manager wait: those phases are ``not_applicable``, never unknown gaps.
* ``manager_ready_at`` is stamped when the review aggregate is first seen, before any
  lane settles the chain, so a card driven through the auto-accept lane and one driven
  through a manager accept both report every phase.
* A historic card without the stamp may fall back to its last reviewer receipt only
  with an explicit label, and never as a zero wait.
"""

from __future__ import annotations

import copy
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import (
    auto_accept_lane,
    review_orchestrator,
    sdlc_phase_timeline,
    task_store,
)

TARGET = "TARGET"
REQUEST = "target-request"
EPOCH = "1"
_FALLBACK = sdlc_phase_timeline.MANAGER_READY_FALLBACK


def _iso(moment: datetime) -> str:
    return moment.isoformat()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Reviewer cards: not_applicable, not unknown
# ---------------------------------------------------------------------------


def _reviewer_record(base: datetime) -> dict[str, Any]:
    return {
        "created_at": _iso(base), "claimed_at": _iso(base + timedelta(seconds=5)),
        "started_at": _iso(base + timedelta(seconds=5)), "card_failure": None,
        "review_ready_at": _iso(base + timedelta(seconds=200)),
        "worker_done_at": _iso(base + timedelta(seconds=180)),
        "accept_started_at": _iso(base + timedelta(seconds=210)),
        "accepted_at": _iso(base + timedelta(seconds=212)),
    }


def test_the_orchestrator_minted_reviewer_id_is_the_one_recognised():
    minted = review_orchestrator.ReviewOrchestrator._reviewer_task_id(
        {"target": "T"}, "correctness"
    )
    assert minted.startswith(sdlc_phase_timeline.REVIEWER_TASK_ID_PREFIX)
    assert sdlc_phase_timeline.is_reviewer_task(minted)
    assert not sdlc_phase_timeline.is_reviewer_task("needfix-NF-2026-01163-r1")
    assert not sdlc_phase_timeline.is_reviewer_task(None)


def test_a_reviewer_card_reports_not_applicable_not_unknown():
    reviewer = review_orchestrator.ReviewOrchestrator._reviewer_task_id({"t": 1}, "security")
    record = _reviewer_record(datetime(2026, 12, 1, tzinfo=timezone.utc))
    derived = sdlc_phase_timeline.derive_card_phases(record, task_id=reviewer)
    assert derived["not_applicable"] == list(
        sdlc_phase_timeline.REVIEWER_NOT_APPLICABLE_PHASES
    )
    assert derived["causes"] == {}
    assert (derived["phases"]["queue"], derived["phases"]["worker"]) == (5.0, 175.0)
    assert derived["phases"]["accept"] == 2.0

    evidence = sdlc_phase_timeline.PhaseEvidence({reviewer: record}, available=True)
    summary = sdlc_phase_timeline.summarize(evidence, [reviewer])
    for name in sdlc_phase_timeline.REVIEWER_NOT_APPLICABLE_PHASES:
        stats = summary["phases"][name]
        assert (stats["unknown"], stats["not_applicable"], stats["known"]) == (0, 1, 0)
        assert stats["unknown_causes"] == {}
    assert summary["unknowns"] == {"cards_with_unknown_phase": 0, "phase_values_unknown": 0}
    assert summary["not_applicable"] == {
        "cards_with_not_applicable_phase": 1, "phase_values_not_applicable": 4,
    }
    card = summary["slowest_cards"][0]
    assert card["phases"]["manager_wait"] == sdlc_phase_timeline.NOT_APPLICABLE
    assert card["validation_parts"]["declared"] == sdlc_phase_timeline.NOT_APPLICABLE


def test_a_worker_card_with_the_same_gaps_still_counts_them_as_unknown():
    record = _reviewer_record(datetime(2026, 12, 1, tzinfo=timezone.utc))
    summary = sdlc_phase_timeline.summarize(
        sdlc_phase_timeline.PhaseEvidence({"needfix-W": record}, available=True), ["needfix-W"]
    )
    assert summary["phases"]["validation"]["unknown"] == 1
    assert summary["phases"]["manager_wait"]["unknown_causes"] == {
        "manager_ready_at_missing": 1
    }
    assert summary["not_applicable"]["phase_values_not_applicable"] == 0


def test_an_unreadable_store_keeps_reviewer_phases_not_applicable():
    reviewer = sdlc_phase_timeline.REVIEWER_TASK_ID_PREFIX + "A" * 24
    summary = sdlc_phase_timeline.summarize(
        sdlc_phase_timeline.PhaseEvidence(failure="store_error"), [reviewer]
    )
    assert summary["phases"]["manager_wait"]["not_applicable"] == 1
    assert summary["phases"]["manager_wait"]["unknown"] == 0
    assert summary["phases"]["queue"]["unknown_causes"] == {"store_error": 1}


# ---------------------------------------------------------------------------
# The labelled historic fallback
# ---------------------------------------------------------------------------


def _worker_record(base: datetime, **extra: Any) -> dict[str, Any]:
    record = {
        "created_at": _iso(base), "claimed_at": _iso(base + timedelta(seconds=10)),
        "started_at": _iso(base + timedelta(seconds=10)), "card_failure": None,
        "worker_done_at": _iso(base + timedelta(seconds=110)),
        "review_ready_at": _iso(base + timedelta(seconds=200)),
        "validations": [{"command": "pytest -q", "duration_seconds": 50}],
        "snapshot_schema": "aiworkhub.full_validation_snapshot.v1",
        "neighbour_present": False,
        "provisioning_ms": 2_000,
        "reviewer_receipts": [{"recorded_at": _iso(base + timedelta(seconds=300))}],
        "accept_started_at": _iso(base + timedelta(seconds=400)),
        "accepted_at": _iso(base + timedelta(seconds=405)),
    }
    record.update(extra)
    return record


def test_a_historic_card_without_the_stamp_falls_back_with_a_label():
    base = datetime(2026, 12, 1, tzinfo=timezone.utc)
    derived = sdlc_phase_timeline.derive_card_phases(_worker_record(base))
    assert derived["phases"]["manager_wait"] == 100.0
    assert derived["sources"] == {"manager_wait": _FALLBACK}
    summary = sdlc_phase_timeline.summarize(
        sdlc_phase_timeline.PhaseEvidence({"W": _worker_record(base)}, available=True), ["W"]
    )
    assert summary["phases"]["manager_wait"]["known_sources"] == {_FALLBACK: 1}
    assert summary["slowest_cards"][0]["phase_sources"] == {"manager_wait": _FALLBACK}


def test_the_fallback_never_reports_a_zero_wait():
    base = datetime(2026, 12, 1, tzinfo=timezone.utc)
    same = _iso(base + timedelta(seconds=400))
    record = _worker_record(base, reviewer_receipts=[{"recorded_at": same}])
    derived = sdlc_phase_timeline.derive_card_phases(record)
    assert derived["phases"]["manager_wait"] is None
    assert derived["causes"]["manager_wait"] == "manager_ready_at_missing"
    assert derived["sources"] == {}


def test_a_stamped_card_never_uses_the_fallback():
    base = datetime(2026, 12, 1, tzinfo=timezone.utc)
    record = _worker_record(base, manager_ready_at=_iso(base + timedelta(seconds=320)))
    derived = sdlc_phase_timeline.derive_card_phases(record)
    assert derived["phases"]["manager_wait"] == 80.0
    assert derived["sources"] == {}


# ---------------------------------------------------------------------------
# The stamp, driven through the real orchestrator projection on both lanes
# ---------------------------------------------------------------------------


def _clean_packet() -> dict[str, Any]:
    return {
        "ok": True,
        "risk": {"effective_tier": "low", "required_reviewer_lenses": ["correctness"]},
        "gates": {
            "quality_gate_passed": True,
            "worker_mcp_gate": {
                "present": True, "gated": True, "satisfied": True,
                "receipt_conformance_blocking": False,
            },
            "destructive_diff_checks": [{"check_id": "deleted_tests", "status": "passed"}],
        },
        "review": {
            "lenses": [{
                "lens": "correctness", "usable": True, "required": True, "selected": True,
                "finding_count": 0, "observation_count": 0,
            }],
            "findings": [],
            "observations": [],
            "refine_required": False,
        },
        "accept_preview": {"evaluated": True, "blocked": False, "blockers": []},
        "truncation": {"dropped_sections": []},
        "diff": {"changed_path_count": 1},
        # build_review_packet always sets this (NF-2026-02682); absent is unknown.
        auto_accept_lane.PACKET_AUTO_SCOPE_TESTS: [],
    }


class _Manager:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.events: list[dict[str, Any]] = []

    def _append_event(self, event):
        self.events.append(dict(event))


def _target_card(base: datetime) -> dict[str, Any]:
    return {
        "task_id": TARGET,
        "claim_epoch": EPOCH,
        "terminal_substatus": "review_ready",
        "terminal_review": {
            "substatus": "review_ready",
            "recorded_at": _iso(base + timedelta(seconds=900)),
            "evidence": {
                "finished_at": _iso(base + timedelta(seconds=600)),
                "request_identity": {"request_id": REQUEST},
                "validations": [{"command": "pytest -q", "duration_seconds": 100}],
                "quality_gate": {"full_validation_snapshot": {
                    "schema_id": "aiworkhub.full_validation_snapshot.v1",
                }},
                "provisioning_timings_ms": {"total": 5_000},
            },
        },
        "reviewer_receipts": [{"recorded_at": _iso(base + timedelta(seconds=1200))}],
    }


class _Store:
    """A real initialized store holding one review-ready target and one completed chain."""

    def __init__(self, tmp_path: Path, monkeypatch, *, enabled: bool, accepted_at=None):
        task_store.initialize_repository(tmp_path)
        _readiness, self.db_path = task_store._require_ready(tmp_path)
        path = auto_accept_lane.config_path(tmp_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"enabled": enabled}), encoding="utf-8")
        self.repo = tmp_path
        self.base = _now() - timedelta(hours=1)
        card = _target_card(self.base)
        status = "review"
        if accepted_at is not None:
            status = "finished"
            self._accepted(card, accepted_at)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO tasks (task_id, card_json, status, worker_status, created_at, "
                "updated_at, claimed_at, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    TARGET, json.dumps(card), status,
                    "done" if status == "finished" else "review",
                    _iso(self.base), _iso(self.base),
                    _iso(self.base + timedelta(seconds=60)),
                    _iso(self.base + timedelta(seconds=60)),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        receipt = {"manager_ready": {
            "chain_id": 11, "target_task_id": TARGET, "target_request_id": REQUEST,
            "claim_epoch": EPOCH, "lenses": ["correctness"],
        }}
        self.receipts = [receipt]
        monkeypatch.setattr(
            review_orchestrator.review_lifecycle, "completed_manager_ready_receipts",
            lambda _db: self.receipts,
        )
        # The real publish_manager_ready runs; only the chain authentication is stood in.
        monkeypatch.setattr(
            task_store.review_lifecycle, "manager_ready_receipt_for_target",
            lambda *_a, **_k: copy.deepcopy(receipt),
        )
        self.manager = _Manager(tmp_path)
        self.runner = auto_accept_lane.AutoAcceptRunner(
            packet_fn=lambda *_a, **_k: _clean_packet(), accept_fn=self._lane_accept
        )

    @staticmethod
    def _accepted(card: dict[str, Any], started: datetime) -> None:
        card["accepted_request_id"] = REQUEST
        card["accepted_at"] = _iso(started + timedelta(seconds=3))
        card["accept_evidence"] = {"started_at": _iso(started)}

    def accept(self) -> None:
        """What accept_review persists: the decision instant, the accepted request."""

        conn = sqlite3.connect(self.db_path)
        try:
            card = json.loads(conn.execute(
                "SELECT card_json FROM tasks WHERE task_id=?", (TARGET,)
            ).fetchone()[0])
            self._accepted(card, _now())
            conn.execute(
                "UPDATE tasks SET status='finished', worker_status='done', card_json=? "
                "WHERE task_id=?",
                (json.dumps(card), TARGET),
            )
            conn.commit()
        finally:
            conn.close()

    def _lane_accept(self, *_args, **_kwargs) -> dict[str, Any]:
        self.accept()
        return {
            "ok": True,
            "commit": {"state": "committed", "sha": "c" * 40},
            "promoted_path_count": 1,
            "learning_disposition": {"disposition": "no_new_lesson", "reason": "mechanical"},
        }

    def project(self) -> int:
        return review_orchestrator.ReviewOrchestrator(
            self.manager, db_path=self.db_path, auto_accept_runner=self.runner
        )._publish_completed_manager_ready()

    def card(self) -> dict[str, Any]:
        conn = sqlite3.connect(self.db_path)
        try:
            return json.loads(conn.execute(
                "SELECT card_json FROM tasks WHERE task_id=?", (TARGET,)
            ).fetchone()[0])
        finally:
            conn.close()

    def timeline(self) -> dict[str, Any]:
        conn = sqlite3.connect(self.db_path)
        try:
            evidence = sdlc_phase_timeline.read_phase_evidence(conn, [TARGET], chunk=4)
        finally:
            conn.close()
        return sdlc_phase_timeline.summarize(evidence, [TARGET])


@pytest.fixture
def stores():
    created: list[_Store] = []
    yield created
    for store in created:
        store.runner.shutdown()


def _assert_every_phase_measured(timeline: dict[str, Any]) -> None:
    for name, stats in timeline["phases"].items():
        assert (name, stats["known"], stats["unknown"]) == (name, 1, 0), stats
        assert stats["known_sources"] == {}, name
        assert stats["not_applicable"] == 0
    assert timeline["unknowns"] == {"cards_with_unknown_phase": 0, "phase_values_unknown": 0}


def test_the_auto_accept_lane_records_manager_ready_and_reports_every_phase(
    tmp_path, monkeypatch, stores
):
    store = _Store(tmp_path, monkeypatch, enabled=True)
    stores.append(store)
    # The first pass stamps the aggregate and only starts the lane's attempt.
    assert store.project() == 0
    stamped = store.card()
    assert stamped["manager_ready_episode"] == {"request_id": REQUEST, "claim_epoch": EPOCH}
    assert store.runner.wait(timeout=30)
    assert store.project() == 1
    card = store.card()
    assert card["accepted_request_id"] == REQUEST
    # The lane never reaches publish_manager_ready, yet the stamp survives unchanged.
    assert "manager_ready_receipt" not in card
    assert card["manager_ready_at"] == stamped["manager_ready_at"]
    _assert_every_phase_measured(store.timeline())


def test_a_manager_accept_records_manager_ready_and_reports_every_phase(
    tmp_path, monkeypatch, stores
):
    store = _Store(tmp_path, monkeypatch, enabled=False)
    stores.append(store)
    assert store.project() == 1
    card = store.card()
    assert card["manager_ready_receipt"]["manager_ready"]["chain_id"] == 11
    assert card["manager_ready_episode"] == {"request_id": REQUEST, "claim_epoch": EPOCH}
    stamped = card["manager_ready_at"]
    # A replayed pass neither re-stamps nor republishes.
    assert store.project() == 0
    assert store.card()["manager_ready_at"] == stamped
    store.accept()
    _assert_every_phase_measured(store.timeline())


def test_an_accept_before_the_aggregate_is_stamped_and_named(tmp_path, monkeypatch, stores):
    store = _Store(
        tmp_path, monkeypatch, enabled=False,
        accepted_at=_now() - timedelta(minutes=5),
    )
    stores.append(store)
    # publish_manager_ready refuses the finished card and quarantines the chain ...
    assert store.project() == 0
    card = store.card()
    assert "manager_ready_receipt" not in card
    # ... but the accepted request still carries its aggregate instant.
    assert card["manager_ready_episode"] == {"request_id": REQUEST, "claim_epoch": EPOCH}
    timeline = store.timeline()
    assert timeline["phases"]["manager_wait"]["unknown_causes"] == {
        "accepted_before_manager_ready": 1
    }


def test_a_stale_chain_never_stamps_the_card(tmp_path, monkeypatch, stores):
    store = _Store(tmp_path, monkeypatch, enabled=False)
    stores.append(store)
    assert task_store.record_manager_ready_at(
        tmp_path, task_id=TARGET, request_id="older-request", claim_epoch=EPOCH
    ) == (False, "manager_ready_target_identity_mismatch")
    assert task_store.record_manager_ready_at(
        tmp_path, task_id="ABSENT", request_id=REQUEST, claim_epoch=EPOCH
    ) == (False, "task_not_found")
    assert "manager_ready_at" not in store.card()
    assert task_store.record_manager_ready_at(
        tmp_path, task_id=TARGET, request_id=REQUEST, claim_epoch=EPOCH
    ) == (True, "recorded")
    assert task_store.record_manager_ready_at(
        tmp_path, task_id=TARGET, request_id=REQUEST, claim_epoch=EPOCH
    ) == (True, "already_recorded")
