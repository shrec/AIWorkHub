"""NF-2026-02503: a reviewer callback bound to a superseded request is stale_reviewer.

Observed: a candidate was superseded (rework/relaunch; a newer worker request R2
went to review) while the quality reviewer launched for the OLD request R1 was
still running.  Its callback was printed by ``manager_callback_watch`` as
``callback_pending``, waking the manager to review a dead candidate.

One predicate (``callback_store._outbox_member_deliverable``) is shared by the
watch's peek and the claim behind ``callback_wait``: a reviewer callback whose
bound worker request is no longer the card's current review request, or whose
card is no longer in review, fails it and is acked ``stale_reviewer``.  A
callback for a still-current request is never dropped.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from aiworkhub import callback_store, manager_callback_watch

SESSION = "claude-session-nf02503"
TARGET = "needfix-NF-2026-02500"
REVIEWER = "QUALITY_REVIEW_needfix-NF-2026-02500"
OLD_REQUEST = "r1" * 16
NEW_REQUEST = "r2" * 16
CREATED = "2026-11-14T00:00:00+00:00"


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "tasking" / "task_queue.sqlite"
    conn = callback_store.open_db(path)
    try:
        callback_store.init_db(conn)
    finally:
        conn.close()
    monkeypatch.setattr(callback_store, "resolve_db_path", lambda _repo: path)
    # The seed path is NOT stubbed: a stale reviewer must stay asleep on it too.
    return path


def _insert_task(path, task_id, card_extra, *, status="review", substatus="review_ready"):
    now = datetime.now(timezone.utc).isoformat()
    card = {
        "schema_id": "aiworkhub.machine_task_card.v1",
        "task_id": task_id,
        "status": status,
        "worker_status": status,
        "runner": "r",
        "topic": "t",
        "origin_thread_id": SESSION,
        "coordinator_provider": "claude",
        "terminal_substatus": substatus,
        "claim_epoch": 1,
        **card_extra,
    }
    conn = callback_store.open_db(path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, origin_thread_id, archived_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_id, "r", "t", status, status, "high", "",
                json.dumps(card, sort_keys=True), now, now, SESSION, "",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _target(path, *, current_request=NEW_REQUEST, status="review"):
    extra = {}
    if current_request:
        extra["terminal_review"] = {"evidence": {"request_identity": {"request_id": current_request}}}
    _insert_task(path, TARGET, extra, status=status)
    # The TARGET's own review wake was already delivered to this seat, so the real
    # (unstubbed) seed has nothing owed for it; only the reviewer is under test.
    conn = callback_store.open_db(path)
    try:
        conn.execute(
            "INSERT INTO callback_outbox(task_id, provider, origin_thread_id, transition, "
            "episode_id, request_id, state, created_at, updated_at) "
            "VALUES (?, 'claude', ?, 'review_ready', '1', 'req-target', 'delivered', ?, ?)",
            (TARGET, SESSION, CREATED, CREATED),
        )
        conn.commit()
    finally:
        conn.close()


def _reviewer(path, *, bound_request, reviewer_id=REVIEWER, target_task_id=TARGET):
    binding = {"target_task_id": target_task_id}
    if bound_request:
        binding["target_request_id"] = bound_request
    _insert_task(path, reviewer_id, {"quality_review": binding})
    conn = callback_store.open_db(path)
    try:
        cursor = conn.execute(
            "INSERT INTO callback_outbox(task_id, provider, origin_thread_id, transition, "
            "episode_id, request_id, state, created_at, updated_at) "
            "VALUES (?, 'claude', ?, 'review_ready', '1', ?, 'pending', ?, ?)",
            (reviewer_id, SESSION, f"req-{reviewer_id}", CREATED, CREATED),
        )
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


def _peek(conn, **kwargs):
    return callback_store.peek_claimable_callback(
        conn, provider="claude", origin_thread_id=SESSION, include_seed=False, **kwargs
    )


def _claim(conn, **kwargs):
    return callback_store.claim_pending_callback_batch(
        conn, provider="claude", origin_thread_id=SESSION, **kwargs
    )


def _outbox(conn, outbox_id):
    return conn.execute(
        "SELECT state, last_error FROM callback_outbox WHERE outbox_id=?", (outbox_id,)
    ).fetchone()


def _watch(tmp_path, timeout="0.3"):
    return manager_callback_watch.main(
        [
            "--repo", str(tmp_path),
            "--provider", "claude",
            "--origin-thread-id", SESSION,
            "--timeout", timeout,
            "--poll-interval", "0.05",
        ]
    )


def test_reviewer_bound_to_superseded_request_never_wakes_the_watch(db_path, tmp_path, capsys):
    _target(db_path, current_request=NEW_REQUEST)
    outbox_id = _reviewer(db_path, bound_request=OLD_REQUEST)
    conn = callback_store.open_db(db_path)
    try:
        row = conn.execute("SELECT * FROM callback_outbox WHERE outbox_id=?", (outbox_id,)).fetchone()
        assert callback_store._outbox_member_deliverable(conn, row) is False
        assert callback_store.stale_outbox_member_reason(conn, row) == "stale_reviewer"
        assert _peek(conn) is None
        assert _peek(conn, skip_decided=True) is None
        assert _outbox(conn, outbox_id)["state"] == "pending"  # peek wrote nothing
    finally:
        conn.close()

    assert _watch(tmp_path) == manager_callback_watch.EXIT_TIMEOUT
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {"status": "timeout"}


def test_claim_acks_the_stale_reviewer_with_its_reason(db_path):
    _target(db_path, current_request=NEW_REQUEST)
    outbox_id = _reviewer(db_path, bound_request=OLD_REQUEST)
    conn = callback_store.open_db(db_path)
    try:
        assert _claim(conn) is None
        settled = _outbox(conn, outbox_id)
        assert (settled["state"], settled["last_error"]) == ("superseded", "stale_reviewer")
        assert _peek(conn) is None
        assert _claim(conn) is None
    finally:
        conn.close()


def test_superseded_stale_reviewer_is_never_resurrected_by_the_seed(db_path, tmp_path, capsys):
    """Regression: the claim's stale_reviewer supersede (recovery_count 0) must not be
    recovered by the seed, nor reported by the watch's seed peek."""
    _target(db_path, current_request=NEW_REQUEST)
    outbox_id = _reviewer(db_path, bound_request=OLD_REQUEST)
    conn = callback_store.open_db(db_path)
    try:
        assert _claim(conn) is None
        settled = conn.execute(
            "SELECT state, last_error, recovery_count FROM callback_outbox WHERE outbox_id=?",
            (outbox_id,),
        ).fetchone()
        assert (settled["state"], settled["last_error"], settled["recovery_count"]) == (
            "superseded", "stale_reviewer", 0,
        )
        # a) a second scan (seed peek included) reports no member for the reviewer.
        seed_members = callback_store._peek_seed_eligible_members(
            conn, provider="claude", origin_thread_id=SESSION, max_members=10
        )
        assert REVIEWER not in [m["task_id"] for m in seed_members]
        assert callback_store.peek_claimable_callback(
            conn, provider="claude", origin_thread_id=SESSION
        ) is None
        # b) the seed itself creates and recovers nothing for it.
        assert callback_store.seed_missing_review_callbacks(
            conn, provider="claude", origin_thread_id=SESSION
        ) == 0
        conn.commit()
        rows = conn.execute(
            "SELECT state, last_error, recovery_count FROM callback_outbox WHERE task_id=?",
            (REVIEWER,),
        ).fetchall()
        assert [(r["state"], r["last_error"], r["recovery_count"]) for r in rows] == [
            ("superseded", "stale_reviewer", 0)
        ]
        assert _claim(conn) is None
    finally:
        conn.close()

    assert _watch(tmp_path) == manager_callback_watch.EXIT_TIMEOUT
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {"status": "timeout"}


def test_reviewer_bound_to_current_request_is_still_seeded(db_path):
    """The guard is not a blanket reviewer exclusion: a current reviewer is still seeded."""
    _target(db_path, current_request=NEW_REQUEST)
    outbox_id = _reviewer(db_path, bound_request=NEW_REQUEST)
    conn = callback_store.open_db(db_path)
    try:
        conn.execute("DELETE FROM callback_outbox WHERE outbox_id=?", (outbox_id,))
        conn.commit()
        assert [
            m["task_id"]
            for m in callback_store._peek_seed_eligible_members(
                conn, provider="claude", origin_thread_id=SESSION, max_members=10
            )
        ] == [REVIEWER]
        assert callback_store.seed_missing_review_callbacks(
            conn, provider="claude", origin_thread_id=SESSION
        ) == 1
        conn.commit()
        claimed = _claim(conn)
        assert [m["task_id"] for m in claimed["members"]] == [REVIEWER]
    finally:
        conn.close()


def test_reviewer_bound_to_current_request_is_surfaced_as_today(db_path, tmp_path, capsys):
    _target(db_path, current_request=NEW_REQUEST)
    outbox_id = _reviewer(db_path, bound_request=NEW_REQUEST)
    conn = callback_store.open_db(db_path)
    try:
        row = conn.execute("SELECT * FROM callback_outbox WHERE outbox_id=?", (outbox_id,)).fetchone()
        assert callback_store._outbox_member_deliverable(conn, row) is True
        assert callback_store.stale_outbox_member_reason(conn, row) == ""
        assert _peek(conn) == {
            "batch_id": "",
            "members": [
                {"task_id": REVIEWER, "request_id": f"req-{REVIEWER}", "state": "review_ready"}
            ],
        }
    finally:
        conn.close()

    assert _watch(tmp_path, timeout="3") == manager_callback_watch.EXIT_PENDING
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "callback_pending"
    assert [m["task_id"] for m in payload["members"]] == [REVIEWER]

    conn = callback_store.open_db(db_path)
    try:
        claimed = _claim(conn)
        assert [m["outbox_id"] for m in claimed["members"]] == [outbox_id]
        assert _outbox(conn, outbox_id)["state"] == "inflight"
    finally:
        conn.close()


@pytest.mark.parametrize("status", ["done", "processing", "blocked"])
def test_reviewer_of_a_card_no_longer_in_review_is_stale(db_path, status):
    _target(db_path, current_request=NEW_REQUEST, status=status)
    outbox_id = _reviewer(db_path, bound_request=NEW_REQUEST)
    conn = callback_store.open_db(db_path)
    try:
        assert _peek(conn) is None
        assert _claim(conn) is None
        assert _outbox(conn, outbox_id)["last_error"] == "stale_reviewer"
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("current_request", "bound_request", "target_present"),
    [
        ("", OLD_REQUEST, True),  # target card names no current request: nothing proven
        (NEW_REQUEST, "", True),  # reviewer names no bound request: nothing proven
        (NEW_REQUEST, OLD_REQUEST, False),  # target card unreadable/missing: nothing proven
    ],
)
def test_unknown_identity_is_never_called_stale(db_path, current_request, bound_request, target_present):
    if target_present:
        _target(db_path, current_request=current_request)
    outbox_id = _reviewer(db_path, bound_request=bound_request)
    conn = callback_store.open_db(db_path)
    try:
        assert [m["task_id"] for m in _peek(conn)["members"]] == [REVIEWER]
        claimed = _claim(conn)
        assert [m["outbox_id"] for m in claimed["members"]] == [outbox_id]
    finally:
        conn.close()


def test_stale_reviewer_does_not_hide_a_live_callback_behind_it(db_path):
    _target(db_path, current_request=NEW_REQUEST)
    stale_id = _reviewer(db_path, bound_request=OLD_REQUEST)
    _insert_task(db_path, "T-LIVE", {})
    conn = callback_store.open_db(db_path)
    try:
        conn.execute(
            "INSERT INTO callback_outbox(task_id, provider, origin_thread_id, transition, "
            "episode_id, request_id, state, created_at, updated_at) "
            "VALUES ('T-LIVE', 'claude', ?, 'review_ready', '1', 'req-live', 'pending', ?, ?)",
            (SESSION, "2026-11-14T00:00:05+00:00", "2026-11-14T00:00:05+00:00"),
        )
        conn.commit()
        assert [m["request_id"] for m in _peek(conn)["members"]] == ["req-live"]
        claimed = _claim(conn)
        assert [m["request_id"] for m in claimed["members"]] == ["req-live"]
        assert _outbox(conn, stale_id)["last_error"] == "stale_reviewer"
    finally:
        conn.close()
