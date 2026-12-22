"""NF-2026-03033: a launch-serialized card starts once its blocker stops writing.

``add_launch_serialization`` adds write-overlap blockers to a pending card's
``depends_on`` and records the ids it added (not ones the author already
declared) under ``serialized_behind``.  ``reconcile`` (and the transient-retry
scan) treat such an id as met once the blocker is neither processing nor
review -- blocked, cancelled, archived or missing -- and drop a released,
never-accepted blocker from the card before the launch so the acceptance-only
launch gate does not refuse it.  An authored dependency still needs success.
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

from aiworkhub import dependency_autolaunch, launch_dependency_gate, task_store  # noqa: E402

RUNNER = "codex_a"
TOPIC = "coding"
NOW = "2026-01-01T00:00:00+00:00"

# (status, worker_status) the task store writes for each end state.
BLOCKED = ("blocked", "blocked")
LAUNCH_FAILED = ("blocked", "launch_failed")
CANCELLED = ("cancelled", "cancelled")


def _db(repo: Path) -> Path:
    _readiness, db_path = task_store._require_ready(repo)
    return Path(db_path)


def _insert_card(repo, task_id, *, status="pending", worker_status="unclaimed",
                 allowed_writes=None, depends_on=None, **extra):
    card = {
        "task_id": task_id, "runner": RUNNER, "topic": TOPIC,
        "allowed_writes": allowed_writes or [], "depends_on": depends_on or [],
        "priority": "", "status": status, "worker_status": worker_status, **extra,
    }
    conn = sqlite3.connect(_db(repo))
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, archived_at) "
            "VALUES (?, ?, ?, ?, ?, '', '', ?, ?, ?, '')",
            (task_id, RUNNER, TOPIC, status, worker_status, json.dumps(card), NOW, NOW),
        )
        conn.commit()
    finally:
        conn.close()


def _launched(repo, task_id, paths, *, status="processing"):
    _insert_card(
        repo, task_id, status=status, worker_status="claimed",
        launch_request_id=f"request-{task_id}", allowed_writes=paths,
    )


def _card(repo, task_id) -> dict[str, Any]:
    conn = sqlite3.connect(_db(repo))
    try:
        row = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    finally:
        conn.close()
    return json.loads(row[0])


def _set_state(repo, task_id, status, worker_status):
    card = _card(repo, task_id)
    card.update(status=status, worker_status=worker_status)
    conn = sqlite3.connect(_db(repo))
    try:
        conn.execute(
            "UPDATE tasks SET status=?, worker_status=?, card_json=? WHERE task_id=?",
            (status, worker_status, json.dumps(card), task_id),
        )
        conn.commit()
    finally:
        conn.close()


def _archive(repo, task_id):
    conn = sqlite3.connect(_db(repo))
    try:
        conn.execute("UPDATE tasks SET archived_at=? WHERE task_id=?", (NOW, task_id))
        conn.commit()
    finally:
        conn.close()


def _events(repo, task_id, event) -> list[dict[str, Any]]:
    conn = sqlite3.connect(_db(repo))
    try:
        rows = conn.execute(
            "SELECT payload_json FROM task_events WHERE task_id=? AND event=?", (task_id, event)
        ).fetchall()
    finally:
        conn.close()
    return [json.loads(row[0]) for row in rows]


@pytest.fixture(autouse=True)
def repo(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    task_store.initialize_repository(root)
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(root))
    monkeypatch.delenv("AIWORKHUB_REPO", raising=False)
    return root


@pytest.fixture
def launched() -> list[str]:
    return []


@pytest.fixture
def fake_launch(launched):
    def launch(task_id: str, runner: str, topic: str, request_id: str) -> dict[str, Any]:
        launched.append(task_id)
        return {"ok": True, "process_started": True, "request_id": request_id}

    return launch


def _serialize(repo, *, depends_on=None, extra=None) -> None:
    _launched(repo, "owner", ["src/shared.py"])
    _insert_card(
        repo, "candidate", allowed_writes=["src/shared.py"], depends_on=depends_on,
        **(extra or {}),
    )
    outcome = dependency_autolaunch.add_launch_serialization(repo, "candidate", ["owner"])
    assert outcome["added"] == ["owner"]


def _end(repo, task_id, end_state) -> None:
    if end_state == "archived":
        _archive(repo, task_id)
    else:
        _set_state(repo, task_id, *end_state)


# -- the record ----------------------------------------------------------------


def test_serialization_records_only_the_ids_it_added(repo):
    _launched(repo, "authored", ["src/a.py"])
    _launched(repo, "owner", ["src/shared.py"])
    _launched(repo, "second", ["src/b.py"])
    _insert_card(repo, "candidate", allowed_writes=["src/shared.py"], depends_on=["authored"])

    dependency_autolaunch.add_launch_serialization(repo, "candidate", ["authored", "owner"])
    card = _card(repo, "candidate")
    assert card["depends_on"] == ["authored", "owner"]
    assert card["serialized_behind"] == ["owner"]

    # A later serialization keeps the earlier record instead of replacing it.
    dependency_autolaunch.add_launch_serialization(repo, "candidate", ["owner", "second"])
    card = _card(repo, "candidate")
    assert card["depends_on"] == ["authored", "owner", "second"]
    assert card["serialized_behind"] == ["owner", "second"]


# -- the release ---------------------------------------------------------------


@pytest.mark.parametrize(
    "end_state", [BLOCKED, LAUNCH_FAILED, CANCELLED, "archived"],
    ids=["blocked", "launch_failed", "cancelled", "archived"],
)
def test_serialized_card_starts_once_its_blocker_stops_writing(
    repo, fake_launch, launched, end_state
):
    _serialize(repo)
    _end(repo, "owner", end_state)

    outcome = dependency_autolaunch.reconcile(repo, trigger_task_id="", launch=fake_launch)

    assert launched == ["candidate"]
    assert [entry["task_id"] for entry in outcome["launched"]] == ["candidate"]
    assert outcome["blocked"] == []
    card = _card(repo, "candidate")
    # The released, never-accepted blocker is dropped so the launch gate,
    # which judges every depends_on id by acceptance, does not refuse it.
    assert card["depends_on"] == []
    assert card["serialized_behind"] == []
    assert launch_dependency_gate.first_unaccepted(card, lambda _id: {}, repo=repo) is None
    assert _events(repo, "candidate", "launch_serialization_released")[0]["released"] == ["owner"]


def test_release_keeps_authored_dependencies(repo, fake_launch, launched):
    _insert_card(repo, "accepted_dep", status="finished", worker_status="done")
    _serialize(repo, depends_on=["accepted_dep"])
    _set_state(repo, "owner", *CANCELLED)

    dependency_autolaunch.reconcile(repo, trigger_task_id="", launch=fake_launch)

    assert launched == ["candidate"]
    card = _card(repo, "candidate")
    assert card["depends_on"] == ["accepted_dep"]
    assert card["serialized_behind"] == []


def test_an_accepted_blocker_is_not_dropped(repo, fake_launch, launched):
    _serialize(repo)
    _set_state(repo, "owner", "finished", "done")

    dependency_autolaunch.reconcile(repo, trigger_task_id="owner", launch=fake_launch)

    assert launched == ["candidate"]
    assert _card(repo, "candidate")["depends_on"] == ["owner"]
    assert _events(repo, "candidate", "launch_serialization_released") == []


def test_a_denied_launch_after_release_stays_owned_by_reconcile(repo):
    _serialize(repo)
    _set_state(repo, "owner", *CANCELLED)
    calls: list[str] = []

    def denying_launch(task_id: str, runner: str, topic: str, request_id: str) -> dict[str, Any]:
        calls.append(task_id)
        return {"ok": False, "stderr": "serialization_verdict_unreadable:invalid_json"}

    first = dependency_autolaunch.reconcile(repo, trigger_task_id="", launch=denying_launch)
    assert calls == ["candidate"]
    assert [entry["reason"] for entry in first["delayed"]] == ["launch_not_claimed"]
    card = _card(repo, "candidate")
    assert card["depends_on"] == []
    assert card["serialization_released"] == ["owner"]

    # With depends_on now empty the card is still reconcile's: it waits under
    # its transient hold instead of dropping out of the scan for good.
    second = dependency_autolaunch.reconcile(repo, trigger_task_id="", launch=denying_launch)
    assert calls == ["candidate"]
    assert [(entry["task_id"], entry["reason"]) for entry in second["delayed"]] == [
        ("candidate", "transient_backoff_hold")
    ]


@pytest.mark.parametrize("status", ["processing", "review"])
def test_serialized_card_waits_while_its_blocker_writes(repo, fake_launch, launched, status):
    _serialize(repo)
    if status == "review":
        _set_state(repo, "owner", "review", "review")

    outcome = dependency_autolaunch.reconcile(repo, trigger_task_id="", launch=fake_launch)

    assert launched == []
    assert {"task_id": "candidate", "reason": "waiting_dependencies",
            "dependencies": ["owner"]} in outcome["delayed"]
    assert _card(repo, "candidate")["depends_on"] == ["owner"]


# -- authored dependencies -------------------------------------------------------


@pytest.mark.parametrize(
    ("end_state", "reason"),
    [(BLOCKED, "waiting"), (CANCELLED, "blocked"), ("archived", "missing")],
    ids=["blocked", "cancelled", "archived"],
)
def test_an_authored_dependency_still_requires_success(
    repo, fake_launch, launched, end_state, reason
):
    _launched(repo, "owner", ["src/shared.py"])
    _insert_card(repo, "candidate", allowed_writes=["src/shared.py"], depends_on=["owner"])
    _end(repo, "owner", end_state)

    outcome = dependency_autolaunch.reconcile(repo, trigger_task_id="", launch=fake_launch)

    assert launched == []
    assert outcome["launched"] == []
    if reason == "blocked":
        assert outcome["blocked"] == [{"task_id": "candidate", "blocked_by": ["owner"]}]
    else:
        expected = "waiting_dependencies" if reason == "waiting" else "missing_dependencies"
        assert [entry["reason"] for entry in outcome["delayed"]
                if entry["task_id"] == "candidate"] == [expected]
    assert _card(repo, "candidate")["depends_on"] == ["owner"]


def test_an_id_already_authored_keeps_success_semantics(repo, fake_launch, launched):
    _serialize(repo, depends_on=["owner"])
    assert _card(repo, "candidate").get("serialized_behind", []) == []
    _set_state(repo, "owner", *BLOCKED)

    dependency_autolaunch.reconcile(repo, trigger_task_id="", launch=fake_launch)

    assert launched == []


# -- the transient-retry scan -------------------------------------------------------


_RETRY = {"transient_retry": {"attempts": 1, "budget": 3},
          "retry_not_before": "2000-01-01T00:00:00+00:00"}


def test_transient_retry_scan_releases_a_stopped_serialization_blocker(
    repo, fake_launch, launched
):
    _serialize(repo, extra=_RETRY)
    _set_state(repo, "owner", *BLOCKED)

    outcome = dependency_autolaunch.reconcile_transient_due(repo, launch=fake_launch)

    assert launched == ["candidate"]
    assert [entry["task_id"] for entry in outcome["launched"]] == ["candidate"]
    assert _card(repo, "candidate")["depends_on"] == []


@pytest.mark.parametrize("serialized", [True, False], ids=["serialized", "authored"])
def test_transient_retry_scan_still_waits_for_a_writing_or_unaccepted_blocker(
    repo, fake_launch, launched, serialized
):
    if serialized:
        _serialize(repo, extra=_RETRY)
    else:
        _launched(repo, "owner", ["src/shared.py"])
        _insert_card(repo, "candidate", depends_on=["owner"], **_RETRY)
        _set_state(repo, "owner", *BLOCKED)

    outcome = dependency_autolaunch.reconcile_transient_due(repo, launch=fake_launch)

    assert launched == []
    [skipped] = [row for row in outcome["skipped"] if row["task_id"] == "candidate"]
    assert skipped == {"task_id": "candidate", "reason": "unmet_depends_on_owned_by_reconcile",
                       "dependencies": ["owner"]}
