"""NF-2026-02790: a host job's completion callback is never deduped against its bound card's own callback."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import callback_store, host_job, task_store  # noqa: E402

TASK_ID = "NF-2026-02790"
THREAD = "thread-1"


def _git(cwd: Path, *args: str) -> None:
    from aiworkhub import worker_workspace

    done = subprocess.run(
        [
            "git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false",
            "-c", "core.autocrlf=false", *args,
        ],
        cwd=str(cwd),
        env=worker_workspace._git_environment(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, (args, done.returncode, done.stderr[-2000:])


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "core.autocrlf", "false")
    (root / ".gitignore").write_text(".aiworkhub/\n", encoding="utf-8")
    (root / "job.py").write_text("print('ok')\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")
    return root


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "hub.db"


def _seed_finished_card_with_own_callback(db: Path) -> None:
    """Card X in review (finished) that already emitted its own review_ready callback."""
    now = callback_store.utc_now()
    card = {
        "schema_id": "aiworkhub.machine_task_card.v1",
        "task_id": TASK_ID,
        "status": "review",
        "worker_status": "review",
        "runner": "r",
        "topic": "t",
        "objective": "finished card",
        "origin_thread_id": THREAD,
        "claim_epoch": 0,
    }
    task_store._atomic_init_schema(db)
    conn = task_store._connect(db)
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, runner, topic, status, worker_status, priority, objective, "
            "card_json, created_at, updated_at, origin_thread_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (TASK_ID, "r", "t", "review", "review", "high", "finished card",
             json.dumps(card, sort_keys=True), now, now, THREAD),
        )
        conn.commit()
        # The card's own callback for the very transition the job will announce.
        assert callback_store.enqueue_callback(conn, TASK_ID, THREAD, "review_ready", provider="claude")
    finally:
        conn.close()


def _rows(db: Path) -> list[dict]:
    conn = task_store._connect(db)
    try:
        return [dict(r) for r in conn.execute(
            "SELECT outbox_id, request_id, episode_id, transition, state FROM callback_outbox "
            "WHERE task_id=? ORDER BY outbox_id", (TASK_ID,)
        ).fetchall()]
    finally:
        conn.close()


def test_job_callback_is_emitted_when_bound_card_already_finished_and_is_idempotent(
    repo: Path, db: Path
) -> None:
    _seed_finished_card_with_own_callback(db)
    assert len(_rows(db)) == 1  # the card's own row only

    callback = {"task_id": TASK_ID, "provider": "claude", "thread_id": THREAD}
    reply = host_job.start(
        repo, [{"name": "go", "kind": "run", "argv": [sys.executable, "job.py"]}],
        db_path=db, resource_wait_seconds=30, spawn=False, callback=callback,
    )
    assert reply["ok"] is True
    record = host_job.run_job(reply["record_path"])

    assert record["state"] == host_job.STATE_COMPLETED
    assert record["callback_result"]["state"] == "emitted", record["callback_result"]
    job_rows = [r for r in _rows(db) if r["request_id"] == reply["job_id"]]
    assert len(job_rows) == 1 and job_rows[0]["transition"] == "review_ready"
    assert len(_rows(db)) == 2  # the card's own row is untouched

    # The wake is deliverable even though the card sits in a different claim episode namespace.
    conn = task_store._connect(db)
    try:
        member = conn.execute(
            "SELECT outbox_id, task_id, transition, episode_id FROM callback_outbox WHERE request_id=?",
            (reply["job_id"],),
        ).fetchone()
        assert callback_store._outbox_member_deliverable(conn, member)
    finally:
        conn.close()

    # A genuine replay of the same job attempt is refused as a duplicate and enqueues nothing.
    again = host_job._emit_callback(record)
    assert again["state"] == "refused" and again["reason"] == "callback_store_refused_or_duplicate"
    assert len([r for r in _rows(db) if r["request_id"] == reply["job_id"]]) == 1
    assert len(_rows(db)) == 2
