"""NF-2026-02884: a quality_review reviewer parked by a provider quota refusal
(``transient_retry.kind == quota_wait``) is relaunched by the reconciler once
``retry_not_before`` (the resume instant) has passed: exactly once per parked
attempt, through the bound reviewer launcher, never before resume.

The measured skip was the orchestrator-owned refusal: a reviewer the review
orchestrator launched was skipped as ``quality_review_owned_by_review_orchestrator``
although the orchestrator's same-route retry never covers a quota_wait park.
A production quota_wait park always carries the failed request id
(``process_launcher`` passes the finalizing request to ``mark_transient_retry``),
and every reviewer launch seals ``quality_review_attempt`` at reservation, so
the relaunch binds through that seal like every other reviewer relaunch.
"""

from __future__ import annotations

import importlib
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

autolaunch = importlib.import_module("aiworkhub.dependency_autolaunch")
review_orchestrator = importlib.import_module("aiworkhub.review_orchestrator")
task_reconciler = importlib.import_module("aiworkhub.task_reconciler")
task_store = importlib.import_module("aiworkhub.task_store")
process_event_ledger = importlib.import_module("aiworkhub.process_event_ledger")

RUNNER = "runner_reviewer"
ADAPTER = "claude_cli"
MODEL = "claude-opus-5-5"
FAILED_REQUEST_ID = "REQ-FAILED-1"
RESET_AT = "2026-12-07T16:00:00Z"
REFUSED_AT = datetime(2026, 12, 7, 0, 30, tzinfo=timezone.utc)
TARGET_BINDING = {
    "target_request_id": "REQ-TARGET",
    "target_task_id": "T-TARGET",
    "lens": "correctness",
    "target_claim_epoch": "3",
}


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    return repo


def _db(root: Path) -> Path:
    return task_store.storage_readiness(root).canonical_db


def _insert_reviewer(root: Path, task_id: str) -> None:
    """A claimed quality_review reviewer card, as a real reviewer launch leaves it."""
    stamp = "2026-12-01T00:00:00+00:00"
    card = {
        "task_id": task_id,
        "runner": RUNNER,
        "topic": "quality_review",
        "status": "processing",
        "worker_status": "claimed",
        "claimed_by": RUNNER,
        "origin_thread_id": f"thread_{task_id.lower()}",
        "coordinator_provider": "codex",
        # The launch stamps the running request; a park names it as the failed one.
        "launch_request_id": FAILED_REQUEST_ID,
    }
    conn = sqlite3.connect(_db(root))
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, runner, topic, status, worker_status, "
            "claimed_by, card_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, RUNNER, "quality_review", "processing", "claimed", RUNNER,
             json.dumps(card, sort_keys=True), stamp, stamp),
        )
        conn.commit()
    finally:
        conn.close()


def _card(root: Path, task_id: str) -> dict:
    conn = sqlite3.connect(_db(root))
    try:
        row = conn.execute(
            "SELECT status, worker_status, card_json FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
    finally:
        conn.close()
    card = json.loads(row[2])
    card["_status"], card["_worker_status"] = row[0], row[1]
    return card


def _reclaim(root: Path, task_id: str, runner: str) -> None:
    """The relaunch claim: the parked reviewer is running again, card otherwise untouched."""
    conn = sqlite3.connect(_db(root))
    try:
        card = json.loads(
            conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()[0]
        )
        card.update(status="processing", worker_status="claimed", claimed_by=runner)
        conn.execute(
            "UPDATE tasks SET status='processing', worker_status='claimed', claimed_by=?, "
            "card_json=? WHERE task_id=?",
            (runner, json.dumps(card, sort_keys=True), task_id),
        )
        conn.commit()
    finally:
        conn.close()


def _park(root: Path, task_id: str, *, request_id: str) -> None:
    """A provider quota refusal that parks the reviewer as quota_wait until RESET_AT."""
    parked, _detail = task_store.mark_transient_retry(
        root,
        task_id,
        runner=RUNNER,
        reason="provider_429_usage_limit_reached",
        request_id=request_id,
        refusal_kind="quota_exhausted",
        reset_at=RESET_AT,
        provider="claude",
        now=REFUSED_AT,
    )
    assert parked, _detail
    transient = _card(root, task_id)["transient_retry"]
    assert transient["kind"] == "quota_wait"
    assert transient["request_id"] == request_id


@pytest.mark.parametrize("owned", [True, False], ids=["orchestrator_launched", "hand_launched"])
def test_quota_wait_reviewer_relaunches_once_after_resume(tmp_path, monkeypatch, owned):
    root = _init_repo(tmp_path)
    _insert_reviewer(root, "R1")
    _park(root, "R1", request_id=FAILED_REQUEST_ID)
    resume = datetime.fromisoformat(_card(root, "R1")["retry_not_before"])

    monkeypatch.setattr(review_orchestrator, "orchestrator_owns_reviewer_task",
                        lambda db, task_id: owned)
    clock = {"now": resume - timedelta(seconds=1)}
    monkeypatch.setattr(autolaunch, "_now", lambda: clock["now"].isoformat())

    reviewer_calls: list[tuple[str, str, str]] = []
    generic_calls: list[str] = []

    def reviewer_launch(task_id, runner, topic, request_id):
        reviewer_calls.append((task_id, runner, topic))
        _reclaim(root, task_id, runner)
        return {"ok": True}

    def launch(task_id, runner, topic, request_id):
        generic_calls.append(task_id)
        return {"ok": False, "stderr": "generic_launch_must_not_relaunch_a_reviewer"}

    early = autolaunch.reconcile_transient_due(
        root, launch=launch, reviewer_launch=reviewer_launch)
    assert reviewer_calls == []
    assert early["launched"] == []
    assert _card(root, "R1")["_status"] == "pending"

    clock["now"] = resume + timedelta(seconds=1)
    due = autolaunch.reconcile_transient_due(
        root, launch=launch, reviewer_launch=reviewer_launch)
    assert reviewer_calls == [("R1", RUNNER, "quality_review")]
    assert [row["task_id"] for row in due["launched"]] == ["R1"]
    assert generic_calls == []

    again = autolaunch.reconcile_transient_due(
        root, launch=launch, reviewer_launch=reviewer_launch)
    assert reviewer_calls == [("R1", RUNNER, "quality_review")]
    assert again["launched"] == []


class _Mgr:
    """The ProcessManager surface ``_scan_transient_retry_relaunch`` drives."""

    def __init__(self, repo: Path, process_log_path: Path) -> None:
        self.repo = repo
        self.process_log_path = process_log_path
        self.reviewer_calls: list[dict] = []
        self.generic_calls: list[str] = []

    def status(self, request_id: str) -> dict:
        if request_id != FAILED_REQUEST_ID:
            return {"ok": False, "state": "unknown_request"}
        return {
            "ok": True,
            "request_id": request_id,
            "runner": RUNNER,
            "adapter_id": ADAPTER,
            "model": MODEL,
            "latest_event": {"state": "failed", "timeout_seconds": 5400},
        }

    def launch(self, *, task_id: str, runner: str, topic: str, **_kwargs) -> dict:
        self.generic_calls.append(task_id)
        return {"ok": False, "blocked_reason": "generic_launch_must_not_relaunch_a_reviewer"}

    def launch_quality_reviewer(self, **kwargs) -> dict:
        self.reviewer_calls.append(dict(kwargs))
        _reclaim(Path(self.repo), str(kwargs["reviewer_task_id"]), str(kwargs["runner"]))
        return {"ok": True}


def test_reconciler_scan_relaunches_an_orchestrator_owned_quota_wait_reviewer_through_its_seal(
    tmp_path, monkeypatch
):
    """End to end through the production reviewer path: the scan reads the
    failed attempt's sealed ``quality_review_attempt`` and its ProcessManager
    record, and relaunches the parked reviewer exactly once after resume."""
    root = _init_repo(tmp_path)
    _insert_reviewer(root, "R2")
    log_path = tmp_path / "process_events.jsonl"
    process_event_ledger.append_event(
        log_path,
        {
            "request_id": FAILED_REQUEST_ID,
            "task_id": "R2",
            "runner": RUNNER,
            "state": "reserved",
            "timestamp": "2026-12-07T00:00:00+00:00",
            "quality_review_attempt": dict(TARGET_BINDING),
        },
    )
    _park(root, "R2", request_id=FAILED_REQUEST_ID)
    resume = datetime.fromisoformat(_card(root, "R2")["retry_not_before"])

    monkeypatch.setattr(review_orchestrator, "orchestrator_owns_reviewer_task",
                        lambda db, task_id: True)
    monkeypatch.setattr(autolaunch, "network_reachable", lambda: True)
    clock = {"now": resume - timedelta(seconds=1)}
    monkeypatch.setattr(autolaunch, "_now", lambda: clock["now"].isoformat())
    mgr = _Mgr(root, log_path)

    early = task_reconciler._scan_transient_retry_relaunch(mgr)
    assert mgr.reviewer_calls == []
    assert early["launched"] == []
    assert [row["reason"] for row in early["delayed"] if row["task_id"] == "R2"] == [
        "transient_retry_not_due"
    ]

    clock["now"] = resume + timedelta(seconds=1)
    due = task_reconciler._scan_transient_retry_relaunch(mgr)
    assert [row["task_id"] for row in due["launched"]] == ["R2"]
    assert mgr.generic_calls == []
    [call] = mgr.reviewer_calls
    assert call["reviewer_task_id"] == "R2"
    assert call["target_request_id"] == TARGET_BINDING["target_request_id"]
    assert call["target_task_id"] == TARGET_BINDING["target_task_id"]
    assert call["lens"] == TARGET_BINDING["lens"]
    assert call["target_claim_epoch"] == TARGET_BINDING["target_claim_epoch"]
    assert call["runner"] == RUNNER
    assert call["adapter_id"] == ADAPTER
    assert call["model"] == MODEL
    assert call["refuse_live_lens"] is True
    assert call["timeout_seconds"] == 5400

    again = task_reconciler._scan_transient_retry_relaunch(mgr)
    assert len(mgr.reviewer_calls) == 1
    assert again["launched"] == []
