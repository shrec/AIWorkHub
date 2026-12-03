"""NF-2026-01142: a validation_only reject re-runs validation on the retained candidate and must not consume a rework lap."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, launch_replay_guard, task_store  # noqa: E402
from aiworkhub.learning_commit import FailureCategory  # noqa: E402

_NOW = "2026-12-02T00:00:00+00:00"
_RUNNER = "claude_task_mcp_runtime_wiring"
_ADAPTER = "claude_cli"
_TOPIC = "task_mcp"
_MANAGER = "nf01142-manager"
_CAPPED = "reject_depth_cap_reached:2:2:decompose_or_supersede_required"
_CONTRACT = {
    "objective": "objective",
    "acceptance": ["validation-only rejects do not count"],
    "allowed_writes": ["src/existing.py"],
    "validation": ["pytest -q tests/existing.py"],
    "required_outputs": ["src/existing.py"],
}


def _db(root: Path) -> str:
    readiness = task_store.storage_readiness(root)
    assert readiness.ready, readiness.reason
    return readiness.canonical_db


def _insert_task(root: Path, task_id: str) -> None:
    card = {"origin_thread_id": "nf01142-thread", **_CONTRACT}
    conn = sqlite3.connect(_db(root))
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, runner, topic, mode, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, claimed_by, origin_thread_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, _RUNNER, _TOPIC, "solo", "pending", "unclaimed", "normal", "objective",
             json.dumps(card), _NOW, _NOW, None, "nf01142-thread"),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_review_request_id(root: Path, task_id: str, request_id: str) -> None:
    conn = sqlite3.connect(_db(root))
    try:
        row = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        card = json.loads(row[0])
        terminal = card.get("terminal_review")
        terminal = terminal if isinstance(terminal, dict) else {}
        evidence = terminal.get("evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        evidence["request_identity"] = {"request_id": request_id, "task_id": task_id}
        terminal["evidence"] = evidence
        card["terminal_review"] = terminal
        conn.execute("UPDATE tasks SET card_json=? WHERE task_id=?", (json.dumps(card), task_id))
        conn.commit()
    finally:
        conn.close()


def _to_review(root: Path, task_id: str, request_id: str) -> None:
    assert core.claim_start_exact(task_id, _RUNNER, _TOPIC)["ok"] is True
    assert core.mark_review(task_id, runner=_RUNNER, topic=_TOPIC)["ok"] is True
    _seed_review_request_id(root, task_id, request_id)


def _launch_card(task_id: str) -> dict:
    return json.loads(core.show_task(task_id)["stdout"])


def _refusal(root: Path, task_id: str) -> str:
    return launch_replay_guard.identical_relaunch_refusal(
        _launch_card(task_id), runner=_RUNNER, adapter_id=_ADAPTER, repo=root
    )


def _reject_rows(root: Path, task_id: str) -> list[dict]:
    conn = sqlite3.connect(_db(root))
    try:
        rows = conn.execute(
            "SELECT payload_json FROM task_events WHERE task_id=? AND event='reject_review' "
            "ORDER BY event_id",
            (task_id,),
        ).fetchall()
    finally:
        conn.close()
    return [json.loads(row[0]) for row in rows]


@pytest.fixture
def repo(monkeypatch, tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    monkeypatch.setattr(core, "_verified_manager_actor", lambda: _MANAGER)
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *a, **kw: None)
    return root


@pytest.fixture
def category(monkeypatch) -> dict:
    chosen = {"value": FailureCategory.CANDIDATE_CODE}
    monkeypatch.setattr(core, "classify_terminal_disposition", lambda _card: chosen["value"])
    return chosen


def _reject(task_id: str, **kwargs) -> dict:
    result = core.reject_review(task_id, "still wrong", topic=_TOPIC, **kwargs)
    assert result["ok"] is True, result
    return result


def test_validation_only_candidate_row_is_not_counted():
    identity = "contract-nf01142"
    row = {
        "to": "pending",
        "failure_category": "candidate_code",
        "failure_category_source": "terminal_evidence",
        "contract_identity": identity,
        "request_id": "9" * 32,
    }
    assert launch_replay_guard.counted_candidate_code_rejects([row], identity) == ["9" * 32]
    validation_only = {**row, "validation_only": True}
    assert launch_replay_guard.counted_candidate_code_rejects([validation_only], identity) == []


def test_validation_only_rejects_do_not_consume_the_cap(repo, category):
    task_id = "NF01142_VALIDATION_ONLY"
    _insert_task(repo, task_id)
    for request_id in ("a" * 32, "b" * 32):
        _to_review(repo, task_id, request_id)
        result = _reject(task_id, validation_only=True)
        assert "rejection_depth" not in result

    rows = _reject_rows(repo, task_id)
    assert [row.get("validation_only") for row in rows] == [True, True]
    assert _refusal(repo, task_id) == ""

    _to_review(repo, task_id, "c" * 32)
    real = _reject(task_id)
    assert "rejection_depth" not in real
    assert _refusal(repo, task_id) == ""

    _to_review(repo, task_id, "d" * 32)
    capped = _reject(task_id)
    assert capped["rejection_depth"]["rejected_request_ids"] == ["c" * 32, "d" * 32]
    assert _refusal(repo, task_id) == _CAPPED
