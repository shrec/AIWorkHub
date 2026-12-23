"""NF-2026-03058: a manager-launched reviewer's completion wakes the manager at once.

Reviewer cards always finish with their manager wake deferred
(``system_quality_review_pending``) because a system review chain later
publishes manager_ready on the TARGET. The hold predicate looked the chain up
by the reviewer's own task id, never found one, and so kept every reviewer
wake for DEFERRED_REVIEW_WAKE_GRACE -- including a reviewer the manager
launched by hand after the target was already announced, which no chain will
ever announce. Such a reviewer is now released at once; a reviewer whose target
still has a live review chain is held exactly as before.
"""

from __future__ import annotations

import json
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import callback_store, core, review_lifecycle, task_store  # noqa: E402

SESSION = "SESSION-NF03058"
PROVIDER = "claude"
TARGET = "T-TARGET-NF03058"
REVIEWER = "QUALITY_REVIEW_T-TARGET-NF03058-manual"
TARGET_REQUEST = f"req-{TARGET}"
YOUNG = timedelta(minutes=1)


@contextmanager
def _db(*, readonly: bool = False):
    conn = core._canonical_connect(readonly=readonly)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(core, "CALLBACK_WAIT_WATCH_POLL_SECONDS", 0.05)
    monkeypatch.delenv(core.CALLBACK_WAIT_HOST_TIMEOUT_MS_ENV, raising=False)
    monkeypatch.delenv(core.CALLBACK_WAIT_MAX_SECONDS_ENV, raising=False)
    monkeypatch.setattr(
        core, "_claude_manager_identity",
        lambda: {"provider": PROVIDER, "session_id": SESSION},
    )
    with _db() as conn:
        callback_store.init_db(conn)
        callback_store._ensure_tasks_origin_thread_column(conn)
        review_lifecycle.ensure_schema(conn)
        conn.commit()
    return root


def _insert(task_id: str, card: dict, *, status: str) -> None:
    now = callback_store.utc_now()
    with _db() as conn:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, origin_thread_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, "r", "t", status, status, "high", "",
             json.dumps(card, sort_keys=True), now, now, SESSION),
        )
        conn.commit()


def _insert_target(*, receipt: bool = False) -> None:
    """A review_ready target whose current review request is TARGET_REQUEST."""
    card = {
        "schema_id": "aiworkhub.machine_task_card.v1",
        "task_id": TARGET, "status": "review", "worker_status": "review",
        "runner": "r", "topic": "t", "origin_thread_id": SESSION,
        "coordinator_provider": PROVIDER, "terminal_substatus": "review_ready",
        "claim_epoch": 1, "launch_request_id": TARGET_REQUEST,
        "terminal_review": {
            "substatus": "review_ready",
            "recorded_at": (datetime.now(timezone.utc) - YOUNG).isoformat(),
            "evidence": {
                "request_id": TARGET_REQUEST,
                "request_identity": {"request_id": TARGET_REQUEST},
                "manager_callback_deferred": {"reason": "system_quality_review_pending"},
            },
        },
    }
    if receipt:
        card["manager_ready_receipt"] = {"manager_ready": {"target_task_id": TARGET}}
    _insert(TARGET, card, status="review")


def _insert_reviewer(
    task_id: str = REVIEWER, *, target_task_id: str = TARGET, age: timedelta = YOUNG,
    status: str = "review", substatus: str = "review_ready",
) -> None:
    """A finished reviewer card bound to (target_task_id, TARGET_REQUEST) whose
    wake was deferred, as process_launcher._review_terminal_exact writes it."""
    request_id = f"req-{task_id}"
    card = {
        "schema_id": "aiworkhub.machine_task_card.v1",
        "task_id": task_id, "status": status, "worker_status": status,
        "runner": "r", "topic": "t", "origin_thread_id": SESSION,
        "coordinator_provider": PROVIDER, "terminal_substatus": substatus,
        "claim_epoch": 1, "launch_request_id": request_id,
        "terminal_review": {
            "substatus": substatus,
            "recorded_at": (datetime.now(timezone.utc) - age).isoformat(),
            "evidence": {
                "request_id": request_id,
                "manager_callback_deferred": {"reason": "system_quality_review_pending"},
                "quality_review": {
                    "target_task_id": target_task_id,
                    "target_request_id": TARGET_REQUEST,
                },
            },
        },
    }
    _insert(task_id, card, status=status)


def _insert_target_chain(action_states: list[str]) -> None:
    now = callback_store.utc_now()
    with _db() as conn:
        chain_id = conn.execute(
            "INSERT INTO review_chains(target_task_id, target_request_id, claim_epoch, "
            "packet_sha256, candidate_sha256, chain_identity_json, chain_identity_sha256, "
            "created_at) VALUES(?,?,?,?,?,?,?,?)",
            (TARGET, TARGET_REQUEST, "1", "p" * 64, "c" * 64, "{}", uuid.uuid4().hex, now),
        ).lastrowid
        for index, state in enumerate(action_states):
            conn.execute(
                "INSERT INTO review_action_outbox(chain_id, action_index, phase, action_type, "
                "target_task_id, target_request_id, claim_epoch, descriptor_json, "
                "descriptor_sha256, state, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (chain_id, index, "review", f"action_{index}", TARGET, TARGET_REQUEST, "1",
                 "{}", "d" * 64, state, now, now),
            )
        conn.commit()


def _insert_target_outbox(state: str) -> None:
    now = callback_store.utc_now()
    with _db() as conn:
        conn.execute(
            "INSERT INTO callback_outbox(task_id, provider, origin_thread_id, transition, "
            "episode_id, state, created_at, updated_at, batch_id, recovery_count) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (TARGET, PROVIDER, SESSION, "review_ready", "1", state, now, now, "b-old", 0),
        )
        conn.commit()


def _held(task_id: str = REVIEWER) -> bool:
    with _db(readonly=True) as conn:
        card = json.loads(
            conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()[0]
        )
        return callback_store._deferred_review_wake_held(conn, task_id, card)


def _seed() -> None:
    with _db() as conn:
        callback_store.seed_missing_review_callbacks(
            conn, provider=PROVIDER, origin_thread_id=SESSION
        )


def _outbox(task_id: str = REVIEWER) -> list[str]:
    with _db() as conn:
        return [
            str(row[0]) for row in conn.execute(
                "SELECT state FROM callback_outbox WHERE task_id=? ORDER BY outbox_id", (task_id,)
            ).fetchall()
        ]


def _peek_ids() -> list[str]:
    with _db(readonly=True) as conn:
        peeked = callback_store.peek_claimable_callback(
            conn, provider=PROVIDER, origin_thread_id=SESSION
        )
    return [] if peeked is None else [m["task_id"] for m in peeked["members"]]


def _waiting_reason(task_id: str = REVIEWER) -> str | None:
    listed = core._callback_review_waiting(PROVIDER, SESSION)["review_waiting"]
    reasons = [row["reason"] for row in listed if row["task_id"] == task_id]
    return reasons[0] if reasons else None


# --- acceptance: an already-announced target's reviewer wakes at once ---------

@pytest.mark.parametrize(
    "announce",
    [
        pytest.param(lambda: _insert_target(receipt=True), id="manager_ready_receipt"),
        pytest.param(
            lambda: (_insert_target(), _insert_target_outbox("delivered")), id="wake_delivered"
        ),
        pytest.param(
            lambda: (_insert_target(), _insert_target_outbox("inflight")), id="wake_inflight"
        ),
        pytest.param(
            lambda: (_insert_target(receipt=True), _insert_target_chain(["completed", "completed"])),
            id="receipt_and_finished_chain",
        ),
    ],
)
def test_manual_reviewer_of_an_announced_target_is_not_held(repo, announce):
    announce()
    _insert_reviewer()

    assert _held() is False
    assert REVIEWER in _peek_ids()
    reply = core.claude_callback_wait(timeout_seconds=1)
    assert reply["status"] == "callback_ready"
    assert REVIEWER in [member["task_id"] for member in reply["members"]]
    assert _outbox() == ["inflight"]


def test_released_target_wake_releases_its_reviewer(repo):
    _insert_target()
    with _db() as conn:
        callback_store.append_event(
            conn, TARGET, "review_wake_released", "",
            payload={"episode_id": "1", "reason": "test"},
        )
        conn.commit()
    _insert_reviewer()
    assert _held() is False


# --- a live system review chain still holds the reviewer exactly as before ----

@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize("live_state", ["pending", "leased"])
def test_reviewer_of_a_target_with_a_live_chain_is_still_held(repo, live_state, receipt):
    _insert_target(receipt=receipt)
    _insert_target_chain(["completed", live_state])
    _insert_reviewer()

    assert _held() is True
    _seed()
    assert _outbox() == []
    assert REVIEWER not in _peek_ids()
    assert _waiting_reason() == "deferred_review_chain"


def test_unannounced_target_without_a_chain_keeps_the_grace(repo):
    _insert_target()
    _insert_target_outbox("pending")  # queued but not yet delivered: not announced
    _insert_reviewer()
    assert _held() is True

    _insert_reviewer(
        "QUALITY_REVIEW_T-TARGET-NF03058-old",
        age=callback_store.DEFERRED_REVIEW_WAKE_GRACE + timedelta(minutes=5),
    )
    assert _held("QUALITY_REVIEW_T-TARGET-NF03058-old") is False


@pytest.mark.parametrize(
    "target_task_id", ["T-MISSING-NF03058", REVIEWER], ids=["missing_target", "self_bound"]
)
def test_unreadable_binding_keeps_the_existing_hold(repo, target_task_id):
    _insert_reviewer(target_task_id=target_task_id)
    assert _held() is True


# --- review_waiting names the true reason -------------------------------------

def test_review_waiting_does_not_call_a_released_reviewer_deferred(repo):
    _insert_target(receipt=True)
    _insert_reviewer()

    # Listing only (no seed has run): the reviewer is not held any more.
    assert _waiting_reason() == "no_callback_row"


def test_failed_reviewer_is_delivered_at_once(repo):
    _insert_target()
    _insert_target_chain(["completed", "pending"])
    _insert_reviewer(status="blocked", substatus="worker_failed")

    _seed()
    assert _outbox() == ["pending"]
    assert REVIEWER in _peek_ids()
