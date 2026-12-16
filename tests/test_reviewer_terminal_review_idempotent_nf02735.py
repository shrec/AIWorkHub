"""NF-2026-02735: a repeat finalization of one quality-reviewer request is idempotent.

Measured: reviewer request 50e6e618... wrote its terminal review, then a second
finalizer pass (supervisor racing ``finalize_retry_dispatch.
reconcile_pending_finalization``, then reconciler retries about once a minute)
re-wrote the same ``-> review/review_ready`` transition. ``task_fsm`` refused
``review -> review``, an ``illegal_transition_rejected`` event was written each
time and the request stranded in ``review_pending``. These tests drive the
real write path (``task_engine.mark_terminal_review`` -> ``task_store``) through
the launcher's transient-retry wrapper and request-state seam, twice.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher_ext6  # noqa: E402
from aiworkhub import review_transition_retry  # noqa: E402
from aiworkhub import task_engine  # noqa: E402
from aiworkhub import task_fsm  # noqa: E402
from aiworkhub import task_store  # noqa: E402

RUNNER = "quality_reviewer_nf02735"
TASK_ID = "TASK_QUALITY_REVIEWER_NF02735"
REQUEST_ID = "50e6e61801af44e5a89feaabd2d21492"


def _insert_processing_task(repo: Path) -> None:
    task_store.initialize_repository(repo)
    _readiness, db_path = task_store._require_ready(repo)
    now = "2026-12-16T00:00:00+00:00"
    card = {
        "task_id": TASK_ID,
        "runner": RUNNER,
        "topic": "quality_review",
        "allowed_writes": [],
        "launch_request_id": REQUEST_ID,
    }
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, claimed_by, claimed_at, started_at) "
            "VALUES (?, ?, 'quality_review', 'processing', 'claimed', '', '', ?, ?, ?, ?, ?, ?)",
            (TASK_ID, RUNNER, json.dumps(card), now, now, RUNNER, now, now),
        )
        conn.commit()
    finally:
        conn.close()


def _card_row(repo: Path) -> tuple[str, str, str]:
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT status, worker_status, card_json FROM tasks WHERE task_id=?", (TASK_ID,)
        ).fetchone()
    finally:
        conn.close()
    return str(row[0]), str(row[1]), str(row[2])


def _events(repo: Path, name: str) -> int:
    return sum(1 for e in task_store.get_task_events(repo, TASK_ID) if e["event"] == name)


def _finalize(repo: Path, request_id: str, substatus: str = "review_ready") -> tuple[str, str]:
    """One quality-review finalizer pass, shaped like ``_review_terminal_exact``."""

    evidence: dict[str, Any] = {
        "request_id": request_id,
        "adapter_id": "claude",
        "model": "claude-opus-5-5",
        "error": "",
        "quality_review": {"target_task_id": "TASK_TARGET_NF02735"},
        "changed_paths": [],
        "changed_path_hashes": {},
        "request_identity": {
            "request_id": request_id,
            "task_id": TASK_ID,
            "runner": RUNNER,
            "topic": "quality_review",
        },
        "manager_callback_deferred": {"reason": "system_quality_review_pending"},
    }
    result = review_transition_retry.retry_transient_transition(
        lambda: task_engine.mark_terminal_review(
            repo, TASK_ID, RUNNER, substatus, evidence=evidence
        )
    )
    return process_launcher_ext6.quality_review_request_state(result)


def test_second_finalization_of_same_request_is_idempotent_review_ready(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _insert_processing_task(repo)

    assert _finalize(repo, REQUEST_ID) == ("review_ready", "")
    status, worker_status, card_after_first = _card_row(repo)
    assert (status, worker_status) == ("review", "review")
    assert json.loads(card_after_first)["terminal_substatus"] == "review_ready"

    # Second pass (supervisor/reconciler race), then a reconciler retry.
    assert _finalize(repo, REQUEST_ID) == ("review_ready", "")
    assert _finalize(repo, REQUEST_ID) == ("review_ready", "")

    status, worker_status, card_after_repeat = _card_row(repo)
    assert (status, worker_status) == ("review", "review")
    assert card_after_repeat == card_after_first  # card bytes unchanged
    assert json.loads(card_after_repeat)["terminal_review"]["request_id"] == REQUEST_ID
    assert _events(repo, "terminal_review") == 1
    assert _events(repo, "illegal_transition_rejected") == 0


def test_different_request_id_on_reviewed_card_is_still_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _insert_processing_task(repo)
    assert _finalize(repo, REQUEST_ID) == ("review_ready", "")
    _status, _worker, card_before = _card_row(repo)

    state, failure = _finalize(repo, "ffffffffffffffffffffffffffffffff")

    assert state == "review_pending"
    assert failure == "review_transition_failed:illegal_transition:from=review:to=review"
    assert _card_row(repo)[2] == card_before
    assert _events(repo, "terminal_review") == 1
    assert _events(repo, "illegal_transition_rejected") == 1


def test_same_request_different_substatus_is_still_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _insert_processing_task(repo)
    assert _finalize(repo, REQUEST_ID) == ("review_ready", "")

    state, failure = _finalize(repo, REQUEST_ID, substatus="validation_failed")

    assert state == "review_pending"
    assert failure.endswith("illegal_transition:from=review:to=review")
    assert _events(repo, "illegal_transition_rejected") == 1


def test_repeat_without_request_id_is_never_idempotent(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _insert_processing_task(repo)
    assert task_store.mark_terminal_review(
        repo, TASK_ID, runner=RUNNER, substatus="review_ready"
    ) == (True, "review")

    ok, state = task_store.mark_terminal_review(
        repo, TASK_ID, runner=RUNNER, substatus="review_ready"
    )

    assert ok is False
    assert state == "illegal_transition:from=review:to=review"
    assert _events(repo, "illegal_transition_rejected") == 1


def test_idempotence_predicate_fails_closed_on_every_identity_mismatch() -> None:
    recorded = {
        "request_id": REQUEST_ID,
        "substatus": "review_ready",
        "runner": RUNNER,
        "claim_epoch": 3,
    }
    base: dict[str, Any] = {
        "substatus": "review_ready",
        "request_id": REQUEST_ID,
        "claim_epoch": 3,
        "runner": RUNNER,
    }
    assert task_fsm.is_idempotent_terminal_review_repeat("review", recorded, **base)
    for status in ("processing", "finished", "blocked", "archived", "pending"):
        assert not task_fsm.is_idempotent_terminal_review_repeat(status, recorded, **base)
    assert not task_fsm.is_idempotent_terminal_review_repeat("review", None, **base)
    for field, value in (
        ("request_id", ""),
        ("request_id", "other"),
        ("claim_epoch", 4),
        ("substatus", "exited"),
        ("substatus", "not_a_substatus"),
        ("runner", "someone_else"),
    ):
        changed = {**base, field: value}
        assert not task_fsm.is_idempotent_terminal_review_repeat("review", recorded, **changed)
    unstamped = {**recorded, "claim_epoch": None}
    assert not task_fsm.is_idempotent_terminal_review_repeat("review", unstamped, **base)
