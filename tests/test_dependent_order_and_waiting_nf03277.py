"""NF-2026-03277: the oldest waiting dependent launches first; waiting is not a failure.

``reconcile`` used to walk the waiting cards by ``task_id``, so a younger card
with an earlier name took the files a landed blocker freed and an old card
starved.  It now walks them by creation time (``task_id`` breaks a tie).  A
launch answered ``serialized_behind`` is the card waiting behind other cards:
no denial hold row, an older hold is cleared, and the entry is reported
``waiting_dependencies`` with the blocker ids.  A real transient denial still
records its attempts and backoff.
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

RUNNER = "codex_a"
TOPIC = "coding"
OLD = "2026-01-01T00:00:00+00:00"
YOUNG = "2026-01-02T00:00:00+00:00"
LOCKED = "sqlite3.OperationalError: database is locked"


def _db(repo: Path) -> Path:
    _readiness, db_path = task_store._require_ready(repo)
    return Path(db_path)


def _insert_card(repo, task_id, *, created_at=OLD, status="pending",
                 worker_status="unclaimed", depends_on=None, **extra):
    card = {
        "task_id": task_id, "runner": RUNNER, "topic": TOPIC, "allowed_writes": [],
        "depends_on": depends_on or [], "priority": "", "status": status,
        "worker_status": worker_status, **extra,
    }
    conn = sqlite3.connect(_db(repo))
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, archived_at) "
            "VALUES (?, ?, ?, ?, ?, '', '', ?, ?, ?, '')",
            (task_id, RUNNER, TOPIC, status, worker_status, json.dumps(card), created_at, created_at),
        )
        conn.commit()
    finally:
        conn.close()


def _holds(repo) -> list[sqlite3.Row]:
    conn = sqlite3.connect(_db(repo))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM dependency_autolaunch_holds").fetchall()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def repo(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    task_store.initialize_repository(root)
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(root))
    monkeypatch.delenv("AIWORKHUB_REPO", raising=False)
    return root


def _answering(answer: dict[str, Any], launched: list[str]):
    def launch(task_id: str, runner: str, topic: str, request_id: str) -> dict[str, Any]:
        launched.append(task_id)
        return dict(answer)

    return launch


def test_oldest_waiting_card_launches_first_even_when_its_id_sorts_last(repo):
    _insert_card(repo, "blocker", status="finished", worker_status="done")
    # The younger card sorts first by name; the older one must still win.
    _insert_card(repo, "aa_young", created_at=YOUNG, depends_on=["blocker"])
    _insert_card(repo, "zz_old", created_at=OLD, depends_on=["blocker"])
    launched: list[str] = []

    outcome = dependency_autolaunch.reconcile(
        repo, trigger_task_id="blocker",
        launch=_answering({"ok": True, "process_started": True}, launched), capacity=1,
    )

    assert launched == ["zz_old"]
    assert [entry["task_id"] for entry in outcome["launched"]] == ["zz_old"]
    assert [(e["task_id"], e["reason"]) for e in outcome["delayed"]] == [("aa_young", "capacity")]


def test_equal_creation_time_falls_back_to_task_id(repo):
    _insert_card(repo, "blocker", status="finished", worker_status="done")
    _insert_card(repo, "b_card", depends_on=["blocker"])
    _insert_card(repo, "a_card", depends_on=["blocker"])
    launched: list[str] = []

    dependency_autolaunch.reconcile(
        repo, trigger_task_id="blocker",
        launch=_answering({"ok": True, "process_started": True}, launched), capacity=2,
    )

    assert launched == ["a_card", "b_card"]


def test_serialized_behind_answer_is_waiting_and_leaves_no_hold(repo):
    _insert_card(repo, "blocker", status="finished", worker_status="done")
    _insert_card(repo, "candidate", depends_on=["blocker"])
    launched: list[str] = []
    answer = {
        "ok": False,
        "blocked_reason": "serialized_behind:owner",
        "serialized_behind": ["owner"],
    }

    outcome = dependency_autolaunch.reconcile(
        repo, trigger_task_id="blocker", launch=_answering(answer, launched)
    )

    assert launched == ["candidate"]
    assert outcome["delayed"] == [
        {"task_id": "candidate", "reason": "waiting_dependencies", "dependencies": ["owner"]}
    ]
    assert _holds(repo) == []


def test_serialized_behind_answer_clears_an_older_hold(repo):
    _insert_card(repo, "blocker", status="finished", worker_status="done")
    _insert_card(repo, "candidate", depends_on=["blocker"])
    launched: list[str] = []
    transient = {"ok": False, "stderr": LOCKED}
    dependency_autolaunch.reconcile(
        repo, trigger_task_id="blocker", launch=_answering(transient, launched)
    )
    assert len(_holds(repo)) == 1
    # Let the backoff lapse so the next pass launches again.
    conn = sqlite3.connect(_db(repo))
    try:
        conn.execute("UPDATE dependency_autolaunch_holds SET next_attempt_at=?", (OLD,))
        conn.commit()
    finally:
        conn.close()

    answer = {"ok": False, "blocked_reason": "serialized_behind:owner", "serialized_behind": ["owner"]}
    outcome = dependency_autolaunch.reconcile(
        repo, trigger_task_id="blocker", launch=_answering(answer, launched)
    )

    assert launched == ["candidate", "candidate"]
    assert [e["reason"] for e in outcome["delayed"]] == ["waiting_dependencies"]
    assert _holds(repo) == []


def test_a_transient_denial_still_records_attempts_and_backoff(repo):
    _insert_card(repo, "blocker", status="finished", worker_status="done")
    _insert_card(repo, "candidate", depends_on=["blocker"])

    outcome = dependency_autolaunch.reconcile(
        repo, trigger_task_id="blocker", launch=_answering({"ok": False, "stderr": LOCKED}, [])
    )

    (entry,) = outcome["delayed"]
    assert entry["reason"] == "launch_not_claimed"
    assert entry["attempts"] == 1
    assert entry["denial_kind"] == "transient"
    assert entry["next_attempt_at"]
    (hold,) = _holds(repo)
    assert hold["attempts"] == 1
    assert hold["next_attempt_at"] == entry["next_attempt_at"]
