"""NF-2026-01112: reviewer callbacks name their target; the watch skips decided cards.

Gap 1 -- a ``QUALITY_REVIEW_*`` callback item in the ``callback_ready`` reply
carries ``target_task_id``/``target_request_id`` read from the reviewer card's
own binding (``None`` when unreadable, never a guess); other items are
unchanged.

Gap 2 -- ``peek_claimable_callback(skip_decided=True)`` (the watch's call)
passes over a batch whose every member is a review_ready/worker_done callback
of a card already done or archived, so an actionable batch behind it still
wakes the watch.  Nothing is claimed, acked or deleted: callback_wait still
delivers the stale batch.  Failure and blocked transitions are never skipped.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import (  # noqa: E402
    callback_store,
    core,
    manager_callback_wait,
    manager_callback_watch,
    task_store,
)

SESSION = "claude-session-A"


# --- Gap 2: the watch's skip of already-decided cards --------------------


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "task_queue.sqlite"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(callback_store, "resolve_db_path", lambda repo: path)
    # Keep every row past the existing deliverable filter, so these tests
    # exercise the decided-card skip itself (the measured stale wake).
    monkeypatch.setattr(callback_store, "_task_still_in_matching_terminal_state", lambda *a, **k: True)
    # The seed reconciliation is not under test and reads a full tasks schema.
    monkeypatch.setattr(callback_store, "_peek_seed_eligible_members", lambda *a, **k: [])
    conn = callback_store.open_db(path)
    try:
        callback_store._ensure_callback_outbox_table(conn)
        callback_store._ensure_callback_batches_table(conn)
        conn.execute(
            "CREATE TABLE tasks (task_id TEXT PRIMARY KEY, status TEXT, worker_status TEXT, "
            "archived_at TEXT, card_json TEXT)"
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _task(path, task_id, status, *, worker_status="", archived_at=None):
    conn = callback_store.open_db(path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, status, worker_status, archived_at, card_json) "
            "VALUES (?, ?, ?, ?, '{}')",
            (task_id, status, worker_status, archived_at),
        )
        conn.commit()
    finally:
        conn.close()


def _enqueue(path, task_id, transition="review_ready", created="2026-01-01T00:00:00+00:00"):
    conn = callback_store.open_db(path)
    try:
        conn.execute(
            "INSERT INTO callback_outbox(task_id, provider, origin_thread_id, transition, "
            "request_id, state, created_at, updated_at) VALUES (?, 'claude', ?, ?, ?, "
            "'pending', ?, ?)",
            (task_id, SESSION, transition, f"req-{task_id}", created, created),
        )
        conn.commit()
    finally:
        conn.close()


def _stale_pending_batch(path, task_id):
    """A pending batch (expired lease) holding only ``task_id``'s callback."""

    _enqueue(path, task_id)
    conn = callback_store.open_db(path)
    try:
        batch = callback_store.claim_pending_callback_batch(
            conn, lease_seconds=1, provider="claude", origin_thread_id=SESSION
        )
        conn.execute(
            "UPDATE callback_batches SET lease_expires_at='2000-01-01T00:00:00+00:00' WHERE batch_id=?",
            (batch["batch_id"],),
        )
        conn.commit()
        return batch["batch_id"]
    finally:
        conn.close()


def _snapshot(conn):
    return (
        [tuple(r) for r in conn.execute("SELECT * FROM callback_outbox ORDER BY outbox_id")],
        [tuple(r) for r in conn.execute("SELECT * FROM callback_batches ORDER BY batch_id")],
    )


def _peek(conn, **kwargs):
    return callback_store.peek_claimable_callback(
        conn, provider="claude", origin_thread_id=SESSION, include_seed=False, **kwargs
    )


def _watch(timeout="0.3"):
    return manager_callback_watch.main(
        ["--repo", ".", "--provider", "claude", "--origin-thread-id", SESSION,
         "--timeout", timeout, "--poll-interval", "0.05"]
    )


def test_watch_wakes_on_actionable_batch_queued_behind_a_stale_one(db_path, capsys):
    _task(db_path, "T-DONE", "done", worker_status="done")
    _task(db_path, "T-LIVE", "review", worker_status="review")
    stale_batch = _stale_pending_batch(db_path, "T-DONE")
    _enqueue(db_path, "T-LIVE", created="2026-01-01T00:00:05+00:00")
    conn = callback_store.open_db(db_path)
    try:
        before = _snapshot(conn)
        # Default peek (every caller but the watch) is unchanged.
        assert _peek(conn)["batch_id"] == stale_batch
        skipped = _peek(conn, skip_decided=True)
        assert skipped["batch_id"] != stale_batch
        assert [m["task_id"] for m in skipped["members"]] == ["T-LIVE"]
        assert _snapshot(conn) == before
    finally:
        conn.close()

    assert _watch(timeout="3") == manager_callback_watch.EXIT_PENDING
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["status"] == "callback_pending"
    assert [m["task_id"] for m in payload["members"]] == ["T-LIVE"]

    conn = callback_store.open_db(db_path)
    try:
        # The watch dropped, acked and deleted nothing.  NF-2026-02703: the claim
        # (callback_wait's delivery path) now settles the expired-lease batch
        # whose only member is decided instead of redelivering it, and hands out
        # the actionable batch.
        assert _snapshot(conn) == before
        claimed = callback_store.claim_pending_callback_batch(
            conn, provider="claude", origin_thread_id=SESSION
        )
        assert claimed["batch_id"] != stale_batch
        assert [m["task_id"] for m in claimed["members"]] == ["T-LIVE"]
        settled = conn.execute(
            "SELECT state, settled_reason FROM callback_batches WHERE batch_id=?",
            (stale_batch,),
        ).fetchone()
        assert (settled["state"], settled["settled_reason"]) == (
            "delivered",
            callback_store.SETTLED_BY_DECISION_REASON,
        )
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("status", "archived_at"),
    [("done", None), ("archived", None), ("review", "2026-01-02T00:00:00+00:00")],
)
def test_watch_does_not_wake_on_only_a_stale_batch(db_path, capsys, status, archived_at):
    _task(db_path, "T-DONE", status, archived_at=archived_at)
    _enqueue(db_path, "T-DONE")
    conn = callback_store.open_db(db_path)
    try:
        assert _peek(conn, skip_decided=True) is None
        assert _peek(conn)["members"][0]["task_id"] == "T-DONE"
    finally:
        conn.close()
    assert _watch() == manager_callback_watch.EXIT_TIMEOUT
    assert json.loads(capsys.readouterr().out.strip()) == {"status": "timeout"}
    conn = callback_store.open_db(db_path)
    try:
        assert conn.execute("SELECT state FROM callback_outbox").fetchall()[0][0] == "pending"
    finally:
        conn.close()


@pytest.mark.parametrize("transition", ["worker_failed", "blocked"])
def test_failed_or_blocked_callback_of_archived_card_is_never_skipped(db_path, capsys, transition):
    _task(db_path, "T-FAIL", "archived", archived_at="2026-01-02T00:00:00+00:00")
    _enqueue(db_path, "T-FAIL", transition=transition)
    conn = callback_store.open_db(db_path)
    try:
        peeked = _peek(conn, skip_decided=True)
        assert peeked["members"] == [
            {"task_id": "T-FAIL", "request_id": "req-T-FAIL", "state": transition}
        ]
    finally:
        conn.close()
    assert _watch(timeout="3") == manager_callback_watch.EXIT_PENDING
    assert json.loads(capsys.readouterr().out.strip())["status"] == "callback_pending"


def test_batch_with_one_live_member_still_wakes(db_path):
    _task(db_path, "T-DONE", "done")
    _task(db_path, "T-LIVE", "review")
    _enqueue(db_path, "T-DONE")
    _enqueue(db_path, "T-LIVE", created="2026-01-01T00:00:01+00:00")
    conn = callback_store.open_db(db_path)
    try:
        peeked = _peek(conn, skip_decided=True)
        assert [m["task_id"] for m in peeked["members"]] == ["T-DONE", "T-LIVE"]
    finally:
        conn.close()


def test_unknown_task_row_is_not_stale(db_path):
    # No tasks row: unknown is never treated as decided.
    _enqueue(db_path, "T-UNKNOWN")
    conn = callback_store.open_db(db_path)
    try:
        assert _peek(conn, skip_decided=True)["members"][0]["task_id"] == "T-UNKNOWN"
    finally:
        conn.close()


def test_worker_done_of_undecided_card_is_not_decided(db_path):
    # worker_status done only means the worker finished; the manager has not
    # decided a card whose raw status is still review (measured live shape).
    _task(db_path, "T-REVIEW", "review", worker_status="done", archived_at="")
    _enqueue(db_path, "T-REVIEW")
    conn = callback_store.open_db(db_path)
    try:
        default = _peek(conn)
        assert [m["task_id"] for m in default["members"]] == ["T-REVIEW"]
        assert callback_store.peek_batch_decided(conn, default) is False
        skipped = _peek(conn, skip_decided=True)
        assert skipped is not None
        assert skipped["batch_id"] == default["batch_id"]
        assert [m["task_id"] for m in skipped["members"]] == ["T-REVIEW"]
    finally:
        conn.close()


# --- Gap 1: reviewer callbacks name their target --------------------------


def _fields_conn(cards: dict[str, str]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, card_json TEXT)")
    conn.executemany("INSERT INTO tasks VALUES (?, ?)", list(cards.items()))
    return conn


def test_reviewer_target_fields_read_the_binding_and_never_guess():
    conn = _fields_conn(
        {
            "QUALITY_REVIEW_ROOT": json.dumps(
                {"quality_review": {"target_task_id": "T-A", "target_request_id": "R-A"}}
            ),
            "QUALITY_REVIEW_TERMINAL": json.dumps(
                {
                    "quality_review": {"target_task_id": "T-OLD", "target_request_id": "R-OLD"},
                    "terminal_review": {
                        "evidence": {
                            "quality_review": {"target_task_id": "T-B", "target_request_id": "R-B"}
                        }
                    },
                }
            ),
            "QUALITY_REVIEW_NO_REQUEST": json.dumps({"quality_review": {"target_task_id": "T-C"}}),
            "QUALITY_REVIEW_UNBOUND": json.dumps({"quality_review": {"target_request_id": "R-X"}}),
            "QUALITY_REVIEW_BAD_JSON": "{not json",
            "T-PLAIN": json.dumps({"quality_review": {"target_task_id": "T-A"}}),
        }
    )
    try:
        fields = manager_callback_wait._reviewer_target_fields
        assert fields(conn, "QUALITY_REVIEW_ROOT") == {
            "target_task_id": "T-A",
            "target_request_id": "R-A",
            "reviewer_of": {"task_id": "T-A", "request_id": "R-A"},
        }
        assert fields(conn, "QUALITY_REVIEW_TERMINAL") == {
            "target_task_id": "T-B",
            "target_request_id": "R-B",
            "reviewer_of": {"task_id": "T-B", "request_id": "R-B"},
        }
        assert fields(conn, "QUALITY_REVIEW_NO_REQUEST") == {
            "target_task_id": "T-C",
            "target_request_id": None,
            "reviewer_of": {"task_id": "T-C", "request_id": None},
        }
        unknown = {"target_task_id": None, "target_request_id": None}
        assert fields(conn, "QUALITY_REVIEW_UNBOUND") == unknown
        assert fields(conn, "QUALITY_REVIEW_BAD_JSON") == unknown
        assert fields(conn, "QUALITY_REVIEW_MISSING") == unknown
        assert fields(conn, "T-PLAIN") == {}
    finally:
        conn.close()


def _insert_card(conn, card: dict, status: str, worker_status: str) -> None:
    now = callback_store.utc_now()
    conn.execute(
        "INSERT INTO tasks(task_id,runner,status,worker_status,objective,card_json,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (card["task_id"], card["runner"], status, worker_status, "nf01112",
         json.dumps(card), now, now),
    )


def test_callback_wait_reviewer_items_carry_their_target(tmp_path, monkeypatch):
    root = tmp_path / "repo_nf01112"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    identity = {
        "provider": "claude",
        "session_id": "0c6a4b1e-1112-4112-8112-111211121112",
        "window_id": "claude_vscode_1112",
    }
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: identity)
    base = {"origin_thread_id": identity["session_id"], "claim_epoch": 0}
    failed_reviewer = {
        **base,
        "runner": "claude_quality_review",
        "topic": "quality_review",
        "status": "blocked",
        "worker_status": "blocked",
        "terminal_substatus": "worker_failed",
    }
    bound = {
        **failed_reviewer,
        "task_id": "QUALITY_REVIEW_BOUND_1112",
        "quality_review": {"target_task_id": "T-TARGET-1112", "target_request_id": "R-TARGET-1112"},
    }
    unbound = {**failed_reviewer, "task_id": "QUALITY_REVIEW_UNBOUND_1112"}
    plain = {
        **base,
        "task_id": "T-PLAIN-1112",
        "runner": "claude_coding",
        "topic": "coding",
        "status": "review",
        "worker_status": "review",
    }
    conn = callback_store.open_db(Path(task_store.storage_readiness(root).canonical_db))
    try:
        _insert_card(conn, bound, "blocked", "blocked")
        _insert_card(conn, unbound, "blocked", "blocked")
        _insert_card(conn, plain, "review", "review")
        conn.commit()
        callback_store.enqueue_callback(conn, bound["task_id"], "R-REV-1", "worker_failed", provider="claude")
        callback_store.enqueue_callback(conn, unbound["task_id"], "R-REV-2", "worker_failed", provider="claude")
        callback_store.enqueue_callback(conn, plain["task_id"], "R-PLAIN", "review_ready", provider="claude")
    finally:
        conn.close()
    assert core.dispatcher_ensure_started()["status"] == "manager_inbox"

    received = core.claude_callback_wait(timeout_seconds=1)
    assert received["status"] == "callback_ready"
    members = {member["task_id"]: member for member in received["members"]}
    assert set(members) == {bound["task_id"], unbound["task_id"], plain["task_id"]}
    assert members[bound["task_id"]]["target_task_id"] == "T-TARGET-1112"
    assert members[bound["task_id"]]["target_request_id"] == "R-TARGET-1112"
    assert members[unbound["task_id"]]["target_task_id"] is None
    assert members[unbound["task_id"]]["target_request_id"] is None
    assert "target_task_id" not in members[plain["task_id"]]
    assert "target_request_id" not in members[plain["task_id"]]
    ack = core.claude_callback_ack(received["batch_id"], received["lease_id"])
    assert ack["status"] == "delivered"
