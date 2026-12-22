"""NF-2026-02944: the validation auto-return defers to an in-flight manager accept.

A manager that started an accept (with its correction) for the same
(request_id, task_id) owns the card: the automatic return must neither reject
it to pending nor relaunch a worker. Without such a job the reject and the
relaunch are unchanged.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    accept_job,
    core,
    process_launcher,
    task_engine,
    task_store,
    validation_auto_rework as auto,
)

_TASK = "TASK_NF02944"
_RUNNER = "claude_worker_nf02944"
_THREAD = "thread-nf02944"
_REQ = "req-nf02944-1"
_CMD = "python -m pytest -q tests/test_x.py"
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli", "model": "claude-opus-5-5"}
_FINALIZED = {"state": "validation_failed", "task_id": _TASK, "request_id": _REQ, "runner": "claude", "topic": "t"}


def _sql(repo: Path, statement: str, params: tuple = ()) -> list:
    conn = task_store._connect(task_store.canonical_db_path(repo))
    try:
        rows = conn.execute(statement, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real canonical store with a planned validation_failed review."""
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    now = datetime.now(timezone.utc).isoformat()
    card = {"task_id": _TASK, "callback_required": True, "coordinator_provider": "claude", "claim_epoch": 1,
            "allowed_writes": ["src/x.py", "tests/test_x.py"], "required_outputs": ["src/x.py"],
            "validation": [_CMD], "validation_roles": ["reproduction"]}
    _sql(repo,
         "INSERT INTO tasks(task_id, runner, topic, status, worker_status, card_json,"
         " created_at, updated_at, claimed_by, origin_thread_id)"
         " VALUES (?, ?, 't', 'processing', 'processing', ?, ?, ?, ?, ?)",
         (_TASK, _RUNNER, json.dumps(card), now, now, _RUNNER, _THREAD))
    monkeypatch.delenv("AIWORKHUB_REPO_ROOT", raising=False)
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo))
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    monkeypatch.setenv("AIWORKHUB_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.delenv("AIWORKHUB_ALLOW_WRITES", raising=False)
    # NF-2026-02990: these relaunches run in a process with open launch gates;
    # patched, never set in os.environ, so the reject still runs without ALLOW_WRITES.
    monkeypatch.setattr(process_launcher, "launch_gates_open", lambda: True)
    # Base triage would run the command on a checkout; unrunnable keeps the
    # auto-return on its reject path.
    monkeypatch.setattr(
        auto, "_base_triage",
        lambda repo_, card_, record: (auto._unrunnable_triage("nf02944_test"), {"failing": []}),
    )

    def resolve(card_: Any, *, task_id: str, authority_repo: Path, predecessor_request_id: str | None) -> tuple:
        evidence = (card_.get("terminal_review") or {}).get("evidence") or {}
        if predecessor_request_id != evidence.get("request_id"):
            return None, f"predecessor_request_id_stale:{predecessor_request_id}"
        return None, None

    # The store-level card has no retained worktree or sealed rework delta; the
    # request pin itself is kept.
    monkeypatch.setattr(core, "_resolve_reject_review_predecessor", resolve)
    tail = "FAILED tests/test_x.py::test_a - AssertionError: assert 1 == 2\n1 failed in 1.0s\n"
    evidence: dict[str, Any] = {
        "request_id": _REQ,
        "request_identity": {"request_id": _REQ, "task_id": _TASK},
        "validation": [{"declared_command": _CMD, "command": _CMD, "returncode": 1,
                        "stdout_tail": tail, "stderr_tail": ""}],
    }
    evidence.update(auto.plan(repo, _METADATA, "validation_failed", "validation_failed:x", evidence))
    assert evidence["validation_auto_rework"]["decision"] == auto.DECISION_AUTO_RETURN
    marked = task_engine.mark_terminal_review(repo, _TASK, _RUNNER, "validation_failed", evidence=evidence)
    assert marked["ok"] is True, marked
    return repo


class _Manager:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.launches: list[dict[str, Any]] = []

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        self.launches.append(kwargs)
        return {"ok": True, "request_id": "req-nf02944-next"}


def _start_accept_job(repo: Path, request_id: str = _REQ, task_id: str = _TASK) -> Path:
    """An accept job directory with a job record and no result: in flight."""
    directory = accept_job.job_dir(repo, request_id, task_id)
    directory.mkdir(parents=True)
    record = {"task_id": task_id, "request_id": request_id}
    (directory / accept_job.JOB_FILE).write_text(json.dumps(record), encoding="utf-8")
    assert accept_job.job_in_flight(directory) is True
    return directory


def test_in_flight_accept_job_defers_the_reject_and_the_relaunch(store: Path) -> None:
    _start_accept_job(store)
    manager = _Manager(store)

    receipt = auto.after_finalize(manager, _FINALIZED)

    assert receipt is not None and receipt["state"] == "deferred_manager_accept_in_flight", receipt
    assert receipt["state"] == auto.DEFERRED_MANAGER_ACCEPT_IN_FLIGHT
    assert manager.launches == []
    card = task_store.get_task(store, _TASK)
    assert (card["worker_status"], card["terminal_substatus"]) == ("review", "validation_failed")
    assert task_store.canonical_status(card) != "pending"
    # durable, like the other states
    assert auto.executed_auto_return_state(store, _TASK, _REQ) == "deferred_manager_accept_in_flight"
    rows = _sql(store, "SELECT payload_json FROM task_events WHERE task_id=? AND event=?", (_TASK, auto.EVENT))
    assert json.loads(rows[-1][0])["state"] == "deferred_manager_accept_in_flight"


def test_a_finished_accept_job_does_not_defer(store: Path) -> None:
    directory = _start_accept_job(store)
    (directory / "result.json").write_text("{}", encoding="utf-8")
    assert accept_job.job_in_flight(directory) is False
    manager = _Manager(store)

    receipt = auto.after_finalize(manager, _FINALIZED)

    assert receipt is not None and receipt["state"] == "relaunched", receipt
    assert len(manager.launches) == 1


def test_an_accept_job_of_another_card_does_not_defer(store: Path) -> None:
    # NF-2026-02634: a live accept job of the same task under any request id
    # refuses the reject (accept_in_progress), so "does not defer" is shown with
    # a live job of another card whose record names its own task.
    _start_accept_job(store, "req-nf02944-other", "TASK_NF02944_OTHER")
    manager = _Manager(store)

    receipt = auto.after_finalize(manager, _FINALIZED)

    assert receipt is not None and receipt["state"] == "relaunched", receipt
    assert len(manager.launches) == 1


def test_without_an_accept_job_the_card_is_rejected_and_relaunched(store: Path) -> None:
    assert not accept_job.job_dir(store, _REQ, _TASK).exists()
    manager = _Manager(store)

    receipt = auto.after_finalize(manager, _FINALIZED)

    assert receipt is not None and receipt["state"] == "relaunched", receipt.get("error") if receipt else None
    assert task_store.canonical_status(task_store.get_task(store, _TASK)) == "pending"
    assert len(manager.launches) == 1
