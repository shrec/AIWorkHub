"""NF-2026-03286: a card that already waited once is not parked again behind a younger card.

``add_launch_serialization`` parks a pending card behind every open overlapping
writer.  A card that was parked before (``serialized_behind`` or
``serialization_released`` on its card) skips blockers created strictly after
it and names them as ``younger_skipped``; a first launch, older blockers and an
equal, missing or unreadable ``created_at`` keep parking.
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

from aiworkhub import dependency_autolaunch, task_store  # noqa: E402

OLD = "2026-01-01T00:00:00+00:00"
MID = "2026-01-02T00:00:00+00:00"
NEW = "2026-01-03T00:00:00+00:00"


def _db(repo: Path) -> Path:
    _readiness, db_path = task_store._require_ready(repo)
    return Path(db_path)


def _insert(repo, task_id, created_at, *, status="pending", worker_status="unclaimed", **extra):
    card = {
        "task_id": task_id, "runner": "codex_a", "topic": "coding",
        "allowed_writes": [], "depends_on": [], "priority": "",
        "status": status, "worker_status": worker_status, **extra,
    }
    conn = sqlite3.connect(_db(repo))
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, archived_at) "
            "VALUES (?, ?, 'coding', ?, ?, '', '', ?, ?, ?, '')",
            (task_id, "codex_a", status, worker_status, json.dumps(card), created_at, created_at),
        )
        conn.commit()
    finally:
        conn.close()


def _writer(repo, task_id, created_at):
    _insert(repo, task_id, created_at, status="processing", worker_status="claimed")


def _card(repo, task_id) -> dict[str, Any]:
    conn = sqlite3.connect(_db(repo))
    try:
        row = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    finally:
        conn.close()
    return json.loads(row[0])


def _events(repo, task_id) -> list[dict[str, Any]]:
    conn = sqlite3.connect(_db(repo))
    try:
        rows = conn.execute(
            "SELECT payload_json FROM task_events WHERE task_id=? AND event=?",
            (task_id, dependency_autolaunch.LAUNCH_SERIALIZED_EVENT),
        ).fetchall()
    finally:
        conn.close()
    return [json.loads(row[0]) for row in rows]


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    task_store.initialize_repository(root)
    return root


def test_parked_before_card_is_not_parked_behind_younger_writer(repo):
    _insert(repo, "card", MID, serialized_behind=["gone"])
    _writer(repo, "younger", NEW)
    out = dependency_autolaunch.add_launch_serialization(repo, "card", ["younger"])
    assert out["ok"] is True
    assert out["added"] == [] and out["cyclic"] == []
    assert out["younger_skipped"] == ["younger"]
    assert _card(repo, "card")["depends_on"] == []
    events = _events(repo, "card")
    assert len(events) == 1 and events[0]["younger_skipped"] == ["younger"]


def test_released_marker_also_counts_as_parked_before(repo):
    _insert(repo, "card", MID, serialization_released=["gone"])
    _writer(repo, "younger", NEW)
    out = dependency_autolaunch.add_launch_serialization(repo, "card", ["younger"])
    assert out["added"] == [] and out["younger_skipped"] == ["younger"]


def test_parked_before_card_still_parks_behind_older_writer(repo):
    _insert(repo, "card", MID, serialized_behind=["gone"])
    _writer(repo, "older", OLD)
    _writer(repo, "younger", NEW)
    out = dependency_autolaunch.add_launch_serialization(repo, "card", ["older", "younger"])
    assert out["added"] == ["older"]
    assert out["younger_skipped"] == ["younger"]
    card = _card(repo, "card")
    assert card["depends_on"] == ["older"]
    assert "older" in card["serialized_behind"]
    assert not any(event.get("younger_skipped") for event in _events(repo, "card")[1:])


def test_never_parked_card_parks_behind_younger_writer(repo):
    _insert(repo, "card", MID)
    _writer(repo, "younger", NEW)
    out = dependency_autolaunch.add_launch_serialization(repo, "card", ["younger"])
    assert out["added"] == ["younger"]
    assert out["younger_skipped"] == []
    assert _card(repo, "card")["depends_on"] == ["younger"]


@pytest.mark.parametrize(
    ("card_created", "blocker_created"),
    [("", NEW), (MID, ""), ("", ""), (MID, "not-a-date"), ("not-a-date", NEW), (MID, MID)],
)
def test_missing_unreadable_or_equal_created_at_still_parks(repo, card_created, blocker_created):
    _insert(repo, "card", card_created, serialized_behind=["gone"])
    _writer(repo, "blocker", blocker_created)
    out = dependency_autolaunch.add_launch_serialization(repo, "card", ["blocker"])
    assert out["added"] == ["blocker"]
    assert out["younger_skipped"] == []
