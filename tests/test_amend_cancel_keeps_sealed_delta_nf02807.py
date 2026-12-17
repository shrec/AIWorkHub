"""NF-2026-02807: cancel_live_launch keeps a validation_failed candidate's sealed delta.

``task_amend_pending(cancel_live_launch=True)`` on a card whose launch request
ended with a retained, sealed candidate (non-empty ``changed_path_hashes``)
used to cancel the request and return the card to pending without pinning
``rework_predecessor``: the relaunch materialized a clean tree and the worker's
whole delta was lost. The pin now comes from the single descriptor owner
``task_store.retained_terminal_rework_predecessor`` in the same transaction; a
candidate that cannot be authenticated refuses by name before anything is
cancelled; a launch with no sealed delta behaves exactly as before.
"""

from __future__ import annotations

import hashlib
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
    core,
    manager_card_amend,
    process_launcher,
    task_store,
    task_store_compaction,
)

CHANGED = "src/widget.py"
TEST_FILE = "tests/test_widget.py"
VALIDATION = f"pytest -q {TEST_FILE}"
REQUEST_ID = "req-vf-7"
RUNNER = "claude-worker"
TOPIC = "coding"
STAMP = "2026-01-01T00:00:00+00:00"
CANONICAL = b"def widget():\n    return 1\n"
CANDIDATE = b"def widget():\n    return 2\n"
SEALED_REFUSAL = "task_amend_pending_refused:cancel_would_drop_sealed_delta"
CLAIMED = {
    "status": "processing",
    "worker_status": "claimed",
    "claimed_by": RUNNER,
    "started_at": STAMP,
    "launch_request_id": REQUEST_ID,
}


class _FakeManager:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def cancel(self, request_id: str, reason: str = "owner_cancelled") -> dict[str, Any]:
        self.calls.append((request_id, reason))
        return {"ok": True, "request_id": request_id, "state": "cancelled"}


@pytest.fixture
def manager_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = (tmp_path / "repo").resolve()
    (root / ".git").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src").mkdir()
    (root / TEST_FILE).write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (root / CHANGED).write_bytes(CANONICAL)
    task_store.initialize_repository(root)
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {"provider": "claude", "session_id": "SESSION-A", "route_state": "verified"},
    )
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *a, **k: None)
    monkeypatch.setattr(core, "_verify_coordinator_capability", lambda _runner: (True, "test_route"))
    return root


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> _FakeManager:
    fake = _FakeManager()
    monkeypatch.setattr(process_launcher, "default_manager", lambda: fake)
    return fake


@pytest.fixture
def owner_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Spy on the single descriptor owner; it still does all the work."""
    calls: list[str] = []
    owner = task_store.retained_terminal_rework_predecessor

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(str(kwargs.get("terminal_event") or ""))
        return owner(*args, **kwargs)

    monkeypatch.setattr(task_store, "retained_terminal_rework_predecessor", spy)
    return calls


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _terminal_review(root: Path, *, request_id: str = REQUEST_ID, sealed: bool = True,
                     worktree_bytes: bytes = CANDIDATE) -> dict[str, Any]:
    """A validation_failed terminal_review whose retained candidate authenticates."""
    worktree = root / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"
    hashes = {CHANGED: _sha(CANDIDATE)} if sealed else {}
    changed = [CHANGED] if sealed else []
    if sealed:
        (worktree / "src").mkdir(parents=True, exist_ok=True)
        (worktree / CHANGED).write_bytes(worktree_bytes)
    authority = {
        "schema_id": "aiworkhub.python_candidate_authority.v1",
        "sources": dict(hashes),
    }
    baseline = {CHANGED: f"file:{len(CANONICAL)}:{_sha(CANONICAL)}"}
    base_oid = "a" * 40
    writes = [CHANGED]
    workspace = {
        "repo": str(root),
        "path": str(worktree),
        "request_id": request_id,
        "allowed_writes": list(writes),
        "base_oid": base_oid,
        "parent_baseline": dict(baseline),
        "python_candidate_authority": dict(authority),
    }
    identity = {
        "request_id": request_id,
        "task_id": "T_VF",
        "runner": RUNNER,
        "topic": TOPIC,
        "repo": str(root),
        "claim_epoch": 1,
        "allowed_writes": list(writes),
        "base_oid": base_oid,
        "parent_baseline": dict(baseline),
    }
    return {
        "request_id": request_id,
        "claim_epoch": 1,
        "substatus": "validation_failed",
        "evidence": {
            "request_id": request_id,
            "request_identity": identity,
            "workspace": workspace,
            "changed_paths": changed,
            "changed_path_hashes": hashes,
            "python_candidate_authority": dict(authority),
        },
    }


def _insert_card(repo: Path, task_id: str, *, terminal_review: dict[str, Any] | None,
                 record_event: bool = True) -> None:
    _readiness, db_path = task_store._require_ready(repo)
    card: dict[str, Any] = {
        "task_id": task_id,
        "runner": RUNNER,
        "topic": TOPIC,
        "objective": "do the thing",
        "allowed_writes": [CHANGED],
        "read_first": [],
        "forbidden": [],
        "validation": [VALIDATION],
        "validation_roles": ["generic"],
        "work_kind": "generic",
        "claim_epoch": 1,
        "history": [{"event": "created"}, {"event": "claimed", "request_id": REQUEST_ID}],
        **CLAIMED,
    }
    if terminal_review is not None:
        card["terminal_review"] = terminal_review
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, archived_at, started_at, claimed_by) "
            "VALUES (?, ?, ?, ?, ?, '', '', ?, ?, ?, '', ?, ?)",
            (task_id, RUNNER, TOPIC, card["status"], card["worker_status"], json.dumps(card),
             STAMP, STAMP, STAMP, RUNNER),
        )
        if terminal_review is not None and record_event:
            payload = task_store_compaction.bound_event_payload("terminal_review", terminal_review)
            conn.execute(
                "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
                "VALUES (?, 'terminal_review', ?, ?, ?)",
                (task_id, RUNNER, json.dumps(payload, sort_keys=True), STAMP),
            )
        conn.commit()
    finally:
        conn.close()


def _row(repo: Path, task_id: str) -> dict[str, Any]:
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT status, worker_status, claimed_by, started_at, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    return dict(row)


def _events(repo: Path, task_id: str) -> list[str]:
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT event FROM task_events WHERE task_id=? ORDER BY event_id", (task_id,)
        ).fetchall()
    finally:
        conn.close()
    return [row[0] for row in rows]


# ------------------------------------------------------------- reproduction


def test_reproduction_cancel_pins_the_sealed_candidate_as_rework_predecessor(
    manager_repo: Path, manager: _FakeManager, owner_calls: list[str]
) -> None:
    review = _terminal_review(manager_repo)
    _insert_card(manager_repo, "T_VF", terminal_review=review)
    assert task_store.unlaunched_pending_refusal(
        _row(manager_repo, "T_VF"), json.loads(_row(manager_repo, "T_VF")["card_json"])
    ) in task_store.CANCEL_FOR_AMEND_REFUSALS

    result = manager_card_amend.amend_pending(
        "T_VF", allowed_writes=[TEST_FILE], cancel_live_launch=True
    )

    assert result["ok"] is True, result
    assert result["cancelled_request_id"] == REQUEST_ID
    assert manager.calls == [(REQUEST_ID, "manager_cancel_for_amend")]
    card = json.loads(_row(manager_repo, "T_VF")["card_json"])
    # Before NF-2026-02807 this key was absent and the relaunch started clean.
    predecessor = card["rework_predecessor"]
    assert predecessor["schema_id"] == "aiworkhub.rework_predecessor.v1"
    assert predecessor["request_id"] == REQUEST_ID
    assert predecessor["changed_path_hashes"] == review["evidence"]["changed_path_hashes"]
    assert predecessor["changed_path_hashes"] == {CHANGED: _sha(CANDIDATE)}
    assert predecessor["changed_paths"] == [CHANGED]
    assert predecessor["workspace"]["path"] == review["evidence"]["workspace"]["path"]
    # The pin went through the single owner (pre-cancel probe, then the lease).
    assert owner_calls == ["terminal_review", "terminal_review"]
    assert card["allowed_writes"] == [CHANGED, TEST_FILE]
    assert card[task_store.CANCELLED_LAUNCH_KEY]["request_id"] == REQUEST_ID
    cancel_entry = card["history"][-2]
    assert cancel_entry["event"] == task_store.CARD_LAUNCH_CANCELLED_FOR_AMEND_EVENT
    assert cancel_entry["rework_predecessor_request_id"] == REQUEST_ID
    assert task_store.unlaunched_pending_refusal(_row(manager_repo, "T_VF"), card) == ""


def test_store_pins_the_predecessor_in_the_cancel_transaction(
    manager_repo: Path, owner_calls: list[str]
) -> None:
    review = _terminal_review(manager_repo)
    _insert_card(manager_repo, "T_VF", terminal_review=review)

    ok, reason, detail = task_store.return_cancelled_launch_to_pending(
        manager_repo, "T_VF", actor="claude", request_id=REQUEST_ID,
        reason="manager_cancel_for_amend",
    )

    assert (ok, reason) == (True, "returned_to_pending")
    assert detail["rework_predecessor_request_id"] == REQUEST_ID
    card = json.loads(_row(manager_repo, "T_VF")["card_json"])
    assert card["rework_predecessor"]["changed_path_hashes"] == {CHANGED: _sha(CANDIDATE)}
    assert owner_calls == ["terminal_review"]


# --------------------------------------------------------------- fallback (b)


@pytest.mark.parametrize(
    ("worktree_bytes", "record_event", "cause"),
    [
        (b"tampered\n", True, "retained_terminal_candidate_hash_mismatch"),
        (CANDIDATE, False, "retained_terminal_candidate_event_missing"),
    ],
    ids=["hash_mismatch", "unattested_review"],
)
def test_unauthenticated_sealed_delta_refuses_before_cancelling(
    manager_repo: Path, manager: _FakeManager,
    worktree_bytes: bytes, record_event: bool, cause: str,
) -> None:
    review = _terminal_review(manager_repo, worktree_bytes=worktree_bytes)
    _insert_card(manager_repo, "T_VF", terminal_review=review, record_event=record_event)
    before = _row(manager_repo, "T_VF")
    events_before = _events(manager_repo, "T_VF")

    result = manager_card_amend.amend_pending(
        "T_VF", allowed_writes=[TEST_FILE], cancel_live_launch=True
    )

    assert result["ok"] is False
    assert result["error"] == SEALED_REFUSAL
    assert result["predecessor_refusal"] == cause
    assert "aiworkhub_task_recover_blocked_rework" in result["remedy"]
    assert "validation_amendment" in result["remedy"]
    assert "cancelled_request_id" not in result
    assert manager.calls == []
    assert _row(manager_repo, "T_VF") == before
    assert _events(manager_repo, "T_VF") == events_before


def test_store_refuses_an_unauthenticated_delta_under_the_lease(manager_repo: Path) -> None:
    review = _terminal_review(manager_repo, worktree_bytes=b"tampered\n")
    _insert_card(manager_repo, "T_VF", terminal_review=review)
    before = _row(manager_repo, "T_VF")

    ok, reason, detail = task_store.return_cancelled_launch_to_pending(
        manager_repo, "T_VF", actor="claude", request_id=REQUEST_ID,
        reason="manager_cancel_for_amend",
    )

    assert (ok, reason) == (False, task_store.CANCEL_WOULD_DROP_SEALED_DELTA)
    assert detail == {"predecessor_refusal": "retained_terminal_candidate_hash_mismatch"}
    assert _row(manager_repo, "T_VF") == before
    assert _events(manager_repo, "T_VF") == ["terminal_review"]


# --------------------------------------------------------------- regression


@pytest.mark.parametrize(
    "review_kind", ["none", "empty_delta", "other_request"],
)
def test_cancel_without_a_sealed_delta_keeps_todays_behaviour(
    manager_repo: Path, manager: _FakeManager, owner_calls: list[str], review_kind: str
) -> None:
    review = {
        "none": None,
        "empty_delta": _terminal_review(manager_repo, sealed=False),
        "other_request": _terminal_review(manager_repo, request_id="req-older-1"),
    }[review_kind]
    _insert_card(manager_repo, "T_VF", terminal_review=review)

    result = manager_card_amend.amend_pending(
        "T_VF", allowed_writes=[TEST_FILE], cancel_live_launch=True
    )

    assert result["ok"] is True, result
    assert result["cancelled_request_id"] == REQUEST_ID
    assert manager.calls == [(REQUEST_ID, "manager_cancel_for_amend")]
    card = json.loads(_row(manager_repo, "T_VF")["card_json"])
    assert "rework_predecessor" not in card
    assert "rework_predecessor_request_id" not in card["history"][-2]
    assert owner_calls == []
