"""NF-2026-02896: a closed subject's reviewer cards are archived and not briefed.

A ``quality_review`` card whose subject is finished, archived or superseded has
nothing left to decide. Closing the subject archives its blocked and review
reviewers, the hygiene pass sweeps the ones orphaned earlier, and the open-card
brief lists none of them.
"""
from __future__ import annotations

import json
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import (  # noqa: E402
    core,
    manager_loop,
    process_launcher_accept_review,
    review_orchestrator,
    task_engine,
    task_store,
)

EVIDENCE = {"receipt_sha256": "a" * 64, "findings": []}


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    task_store.initialize_repository(tmp_path)
    return tmp_path


def _db(repo: Path):
    return closing(task_store._connect(task_store._require_ready(repo)[1]))


def _insert(repo: Path, task_id: str, status: str, worker_status: str, topic: str, **extra) -> str:
    now = datetime.now(timezone.utc).isoformat()
    card = {
        "task_id": task_id, "status": status, "worker_status": worker_status,
        "topic": topic, "runner": "r", **extra,
    }
    with _db(repo) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, "r", topic, status, worker_status, "high", "o", json.dumps(card), now, now),
        )
        conn.commit()
    return task_id


def _subject(repo: Path, task_id: str, status: str = "review", worker_status: str = "review") -> str:
    return _insert(repo, task_id, status, worker_status, "work")


def _reviewer(
    repo: Path, task_id: str, subject: str, status: str = "blocked",
    worker_status: str = "blocked", **extra,
) -> str:
    extra.setdefault("quality_review", {"target_task_id": subject})
    return _insert(repo, task_id, status, worker_status, "quality_review", **extra)


def _card(repo: Path, task_id: str) -> dict:
    card = task_store.get_task(repo, task_id)
    assert card is not None
    return card


def _is_archived(repo: Path, task_id: str) -> bool:
    return bool(str(_card(repo, task_id).get("archived_at") or "").strip())


def _events(repo: Path) -> int:
    with _db(repo) as conn:
        return conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]


def _close(repo: Path, subject: str, how: str) -> None:
    # "finished" and "superseded" are lifecycle columns; neither sets archived_at.
    columns = {"finished": ("finished", "done"), "superseded": ("superseded", "superseded")}
    if how in columns:
        with _db(repo) as conn:
            conn.execute(
                "UPDATE tasks SET status=?, worker_status=? WHERE task_id=?",
                (*columns[how], subject),
            )
            conn.commit()
        assert _card(repo, subject)["status"] == how
        return
    result = task_engine.archive_task(repo, subject, actor="system", reason="closed")
    assert result["ok"] is True


@pytest.mark.parametrize("how", ["finished", "archived", "superseded"])
def test_closing_the_subject_archives_its_blocked_and_review_reviewers(repo: Path, how: str) -> None:
    subject = _subject(repo, "SUBJECT")
    blocked = _reviewer(repo, "REV_BLOCKED", subject)
    in_review = _reviewer(repo, "REV_REVIEW", subject, "review", "review")
    other = _reviewer(repo, "REV_OTHER", _subject(repo, "OPEN_SUBJECT"))

    _close(repo, subject, how)
    reply = core.settle_callbacks_after_decision(subject, repo=repo)

    assert sorted(reply["orphan_reviewer_cards"]["archived"]) == [blocked, in_review]
    for task_id in (blocked, in_review):
        assert _is_archived(repo, task_id)
        assert subject in _card(repo, task_id)["archive_reason"]
    assert not _is_archived(repo, other)


@pytest.mark.parametrize(
    "status,worker_status", [("processing", "claimed"), ("pending", "unclaimed")]
)
def test_a_reviewer_that_may_still_run_is_never_archived(
    repo: Path, status: str, worker_status: str
) -> None:
    subject = _subject(repo, "SUBJECT", "finished", "done")
    reviewer = _reviewer(repo, "REV_LIVE", subject, status, worker_status)

    core.settle_callbacks_after_decision(subject, repo=repo)
    core._task_hygiene_pass(repo)

    assert not _is_archived(repo, reviewer)


def test_the_hygiene_pass_sweeps_existing_orphans_once(repo: Path) -> None:
    subject = _subject(repo, "SUBJECT", "finished", "done")
    by_binding = _reviewer(repo, "REV_BINDING", subject)
    by_field = _reviewer(
        repo, "REV_FIELD", subject, quality_review={}, review_target_task_id=subject
    )
    by_title = _reviewer(
        repo, "REV_TITLE", subject, quality_review={},
        title=f"Independent correctness review for {subject}",
    )

    first = core._task_hygiene_pass(repo)

    assert sorted(first["orphan_reviewer_cards"]["archived"]) == [by_binding, by_field, by_title]
    events = _events(repo)
    second = core._task_hygiene_pass(repo)
    assert "orphan_reviewer_cards" not in second
    assert _events(repo) == events


def test_an_open_or_unreadable_subject_leaves_its_reviewer(repo: Path, monkeypatch) -> None:
    closed = _subject(repo, "CLOSED", "finished", "done")
    unreadable = _subject(repo, "UNREADABLE", "finished", "done")
    reviewers = [
        _reviewer(repo, "REV_OPEN", _subject(repo, "OPEN")),
        _reviewer(repo, "REV_PENDING", _subject(repo, "REWORK", "pending", "unclaimed")),
        _reviewer(repo, "REV_MISSING", "NO_SUCH_CARD"),
        _reviewer(repo, "REV_UNREADABLE", unreadable),
        _reviewer(repo, "REV_UNBOUND", "", quality_review={}),
        # Two durable statements that disagree name no subject.
        _reviewer(repo, "REV_CONFLICT", closed, review_target_task_id="OPEN"),
    ]
    real_get_task = task_store.get_task

    def _get_task(root, task_id, **kwargs):
        if task_id == unreadable:
            raise task_store.TaskStoreError("unreadable")
        return real_get_task(root, task_id, **kwargs)

    monkeypatch.setattr(task_store, "get_task", _get_task)

    core._task_hygiene_pass(repo)
    brief = manager_loop._open_cards(repo)

    for task_id in reviewers:
        assert not _is_archived(repo, task_id)
        assert task_id in brief


def test_the_brief_lists_no_reviewer_of_a_closed_subject(repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(manager_loop, "MAX_BRIEF_CARDS", 1)
    subject = _subject(repo, "SUBJECT", "finished", "done")
    live = _reviewer(repo, "REV_LIVE_SUBJECT", _subject(repo, "OPEN"))
    # Newer than the live card, so it would otherwise take the only slot.
    orphan = _reviewer(repo, "REV_ORPHAN", subject)
    running = _reviewer(repo, "REV_RUNNING", subject, "processing", "claimed")

    brief = manager_loop._open_cards(repo)

    assert orphan not in brief
    assert running not in brief
    assert f"[blocked] {live} " in brief


def test_a_reviewer_relaunched_after_the_scan_is_not_archived(repo: Path, monkeypatch) -> None:
    subject = _subject(repo, "SUBJECT", "finished", "done")
    reviewer = _reviewer(repo, "REV_RELAUNCHED", subject)
    real_get_task = task_store.get_task

    def _get_task(root, task_id, **kwargs):
        card = real_get_task(root, task_id, **kwargs)
        # The scan listed the card as blocked; by the re-read it is running.
        if task_id == reviewer and card:
            card = {**card, "status": "processing", "worker_status": "claimed"}
        return card

    monkeypatch.setattr(task_store, "get_task", _get_task)

    outcome = review_orchestrator.archive_orphan_reviewer_cards(repo)

    assert outcome["archived"] == []
    monkeypatch.undo()
    assert not _is_archived(repo, reviewer)


def test_reviewer_evidence_stays_readable_after_the_archive(repo: Path) -> None:
    request_id = "SUBJECT_REQUEST"
    terminal = {
        "substatus": "accept",
        "evidence": {
            "quality_review": {
                "target_task_id": "SUBJECT", "target_request_id": request_id,
                "lens": "correctness",
            },
            "quality_review_receipt": EVIDENCE,
        },
    }
    # An accept records the reviewer request ids on the card it finishes.
    subject = _insert(
        repo, "SUBJECT", "finished", "done", "work",
        accept_review={"request_id": request_id, "reviewer_request_ids": ["REVIEWER_REQUEST"]},
    )
    reviewer = _reviewer(
        repo, "REV_EVIDENCE", subject, "review", "review",
        quality_review={}, terminal_review=terminal, request_id="REVIEWER_REQUEST",
    )

    core.settle_callbacks_after_decision(subject, repo=repo)

    assert _is_archived(repo, reviewer)
    rows = process_launcher_accept_review.bound_reviewer_rows(repo, subject, request_id)
    assert [(row["task_id"], row["receipt"]) for row in rows] == [(reviewer, EVIDENCE)]
