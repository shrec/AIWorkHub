"""NF-2026-02858: the last required lens wakes the manager on the TARGET card.

When the last required reviewer lens of a review_ready target reports, the
manager gets exactly one callback member for the target request, already
``review_complete`` and ``manager_ready``; the reviewer member that completed
the set names its target in ``reviewer_of``; the ``(waiting_reviewers)`` label
is gone; and a reviewable ``validation_failed`` candidate is launched its
missing lenses once.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    callback_store,
    core,
    manager_callback_wait,
    review_lifecycle,
    review_orchestrator,
    task_store,
)
from test_review_orchestrator import (  # noqa: E402
    _high_tier_gate,
    _live_reviewer_row,
    _Manager,
    _nf887_queue_card,
    _nf887_status,
    _patch_nf887,
    _stub_archive,
)
from test_task_store import (  # noqa: E402
    _REARM_ORIGIN,
    _insert_manager_ready_rearm_outbox,
    _manager_ready_rearm_episode,
    _manager_ready_rearm_rows,
    _seed_review_ready_episode,
)

TARGET = "TASK"
REQUEST = "req-a"


def _card(repo: Path) -> dict[str, Any]:
    return task_store.get_task(repo, TARGET) or {}


def _claim_target_member(db_path: Path) -> dict[str, Any]:
    """The target's member exactly as the wait loop builds it from a claim."""
    conn = callback_store.open_db(db_path)
    try:
        batch = callback_store.claim_pending_callback_batch(
            conn, lease_seconds=30, provider="codex", origin_thread_id=_REARM_ORIGIN
        )
    finally:
        conn.close()
    assert batch is not None
    members = [m for m in batch["members"] if m["task_id"] == TARGET]
    assert len(members) == 1
    member = members[0]
    return {
        "task_id": str(member["task_id"]),
        "state": str(member["transition"]),
        "event_id": str(member.get("event_id") or ""),
        "request_id": str(member.get("request_id") or ""),
    }


def _show_from_store(monkeypatch: pytest.MonkeyPatch, repo: Path) -> None:
    payload = {"returncode": 0, "stdout": json.dumps(_card(repo))}
    monkeypatch.setattr(core, "show_task", lambda _task_id: dict(payload))


def test_incomplete_lens_set_enqueues_no_review_complete_member(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    _readiness, db_path = task_store._require_ready(repo)
    # One lens is still running: the chain exists but holds no completed action.
    review_lifecycle.create_or_replay_chain(
        db_path,
        target_task_id=TARGET,
        target_request_id=REQUEST,
        claim_epoch="1",
        packet_sha256="a" * 64,
        candidate_sha256="b" * 64,
    )
    _seed_review_ready_episode(repo, TARGET, request_id=REQUEST, claim_epoch="1")

    with pytest.raises(task_store.TaskStoreError, match="manager_ready_receipt_missing"):
        task_store.publish_manager_ready(
            repo, task_id=TARGET, request_id=REQUEST, claim_epoch="1"
        )

    assert _manager_ready_rearm_rows(db_path) == []
    # The card still waits for its reviewers: the label keys on this marker.
    assert task_store.manager_ready_marker(_card(repo)) is None


def test_last_lens_enqueues_exactly_one_review_complete_target_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, db_path = _manager_ready_rearm_episode(tmp_path)
    assert task_store.manager_ready_marker(_card(repo)) is None  # waiting_reviewers

    assert task_store.publish_manager_ready(
        repo, task_id=TARGET, request_id=REQUEST, claim_epoch="1"
    ) == (True, "review", True)

    rows = [r for r in _manager_ready_rearm_rows(db_path) if r["task_id"] == TARGET]
    assert [(r["transition"], r["request_id"], r["state"]) for r in rows] == [
        ("review_ready", REQUEST, "pending")
    ]
    # The marker is written in the same transaction: the label is gone at once.
    assert task_store.manager_ready_marker(_card(repo)) is not None

    member = _claim_target_member(db_path)
    _show_from_store(monkeypatch, repo)
    assert manager_callback_wait._member_review_phase(member) == {
        "review_phase": "review_complete",
        "manager_ready": True,
    }

    # A replayed publish adds no second member.
    assert task_store.publish_manager_ready(
        repo, task_id=TARGET, request_id=REQUEST, claim_epoch="1"
    ) == (True, "review", False)
    assert len([r for r in _manager_ready_rearm_rows(db_path) if r["task_id"] == TARGET]) == 1


def test_rearmed_premature_row_is_bound_to_the_target_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delivered premature wake without a request id must still read complete."""
    repo, db_path = _manager_ready_rearm_episode(tmp_path)
    _insert_manager_ready_rearm_outbox(db_path, state="delivered")
    assert _manager_ready_rearm_rows(db_path)[0]["request_id"] in ("", None)

    assert task_store.publish_manager_ready(
        repo, task_id=TARGET, request_id=REQUEST, claim_epoch="1"
    ) == (True, "review", True)

    rows = _manager_ready_rearm_rows(db_path)
    assert [(r["request_id"], r["state"]) for r in rows] == [(REQUEST, "pending")]
    member = _claim_target_member(db_path)
    assert member["request_id"] == REQUEST
    _show_from_store(monkeypatch, repo)
    assert manager_callback_wait._member_review_phase(member) == {
        "review_phase": "review_complete",
        "manager_ready": True,
    }


def test_reviewer_member_carries_reviewer_of_its_target() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, card_json TEXT)")
        reviewer = manager_callback_wait._QUALITY_REVIEW_TASK_PREFIX + "X"
        bound = {"quality_review": {"target_task_id": TARGET, "target_request_id": REQUEST}}
        conn.execute("INSERT INTO tasks VALUES (?, ?)", (reviewer, json.dumps(bound)))
        conn.execute(
            "INSERT INTO tasks VALUES (?, ?)",
            (manager_callback_wait._QUALITY_REVIEW_TASK_PREFIX + "Y", "{}"),
        )
        fields = manager_callback_wait._reviewer_target_fields(conn, reviewer)
        unbound = manager_callback_wait._reviewer_target_fields(
            conn, manager_callback_wait._QUALITY_REVIEW_TASK_PREFIX + "Y"
        )
        other = manager_callback_wait._reviewer_target_fields(conn, "TASK-ORDINARY")
    finally:
        conn.close()
    assert fields["reviewer_of"] == {"task_id": TARGET, "request_id": REQUEST}
    assert (fields["target_task_id"], fields["target_request_id"]) == (TARGET, REQUEST)
    # Never a guess: an unbound reviewer names no target, an ordinary card no field.
    assert "reviewer_of" not in unbound
    assert other == {}


def _validation_failed_card(gate: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    status = _nf887_status(TARGET, REQUEST, gate)
    status["state"] = "validation_failed"
    card = status["task_card"]
    card.update(
        {"status": "review", "worker_status": "review", "terminal_substatus": "validation_failed"}
    )
    card["terminal_review"]["substatus"] = "validation_failed"
    evidence = card["terminal_review"]["evidence"]
    evidence.update(
        {
            "required_outputs": [],
            "worker_mcp_gate": {"gated": False},
            "rework_delta": {"sealed": True},
            "validation_auto_rework": {"decision": "manager"},
        }
    )
    queue = {**_nf887_queue_card(TARGET, REQUEST, gate), **{
        "worker_status": "review",
        "terminal_substatus": "validation_failed",
        "terminal_review": card["terminal_review"],
    }}
    return status, queue


def test_validation_failed_candidate_gets_missing_lenses_launched_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_archive(monkeypatch)
    gate = {**_high_tier_gate(), "passed": True}
    status, queue = _validation_failed_card(gate)
    assert review_orchestrator.reviewable_validation_failed(status["task_card"])
    rows: dict[str, dict] = {}
    _patch_nf887(monkeypatch, [queue], rows)
    manager = _Manager(tmp_path)
    manager.status_results[REQUEST] = status
    db = tmp_path / "nf2858-vf.sqlite"

    first = review_orchestrator.recover_review_ready_targets(manager, db_path=db)

    assert first["review_recovery_scanned"] == 1
    assert first["review_recovery_ensured"] == 1

    # The launched reviewers are live; the next pass buys nothing.
    for lens in ("correctness", "security"):
        row = _live_reviewer_row(TARGET, REQUEST, lens)
        rows[row["task_id"]] = row
    second = review_orchestrator.recover_review_ready_targets(manager, db_path=db)

    assert second["review_recovery_ensured"] == 0
    assert second["review_recovery_reasons"]["already_present"] == 1


def test_rearm_never_rebinds_a_row_bound_to_another_request(tmp_path: Path) -> None:
    repo, db_path = _manager_ready_rearm_episode(tmp_path)
    # Unbound row on the card's own route: it blocks the insert, forcing a re-arm.
    _insert_manager_ready_rearm_outbox(db_path, state="delivered")
    _insert_manager_ready_rearm_outbox(db_path, state="delivered", origin="other-origin")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE callback_outbox SET request_id='req-other' "
            "WHERE origin_thread_id='other-origin'"
        )
        conn.commit()
    finally:
        conn.close()

    assert task_store.publish_manager_ready(
        repo, task_id=TARGET, request_id=REQUEST, claim_epoch="1"
    ) == (True, "review", True)

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT origin_thread_id, request_id, state FROM callback_outbox "
            "WHERE task_id=?",
            (TARGET,),
        ).fetchall()
    finally:
        conn.close()
    assert sorted(rows) == sorted(
        [
            (_REARM_ORIGIN, REQUEST, "pending"),
            ("other-origin", "req-other", "delivered"),
        ]
    )
