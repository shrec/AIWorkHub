"""NF-2026-03168: three places where a chain of cards stopped until a manual action.

(1) an accepted-then-archived dependency (or successor) satisfies its dependents;
(2) a blocked rework whose candidate also changed a non-Python file recovers;
(3) ``hold_dependents=true`` lands an accept without starting its dependents.
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_job, core, process_launcher, server, task_store


def _load(name: str, filename: str) -> Any:
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


b905 = _load("_b905_nf03168_helpers", "test_aiworkhub_dependency_autolaunch_b905_v7.py")
rework = _load("_rework_nf03168_helpers", "test_blocked_rework_recovery.py")
autolaunch = b905.autolaunch


def _add_archived(
    repo: Path, task_id: str, *, landed: bool, successor: str = "", operation: str = "completed"
) -> None:
    """Insert an archived row as ``archive_task`` leaves it (``worker_status`` survives)."""
    archived_at = "2026-10-28T00:00:00+00:00"
    card: dict[str, Any] = {
        "task_id": task_id,
        "runner": f"runner_{task_id.lower()}",
        "topic": "task_mcp",
        "status": "archived",
        "worker_status": "done" if landed else "unclaimed",
        "depends_on": [],
        "archived_at": archived_at,
        "archive_operation": "superseded" if successor else operation,
    }
    if successor:
        card["superseded_by"] = successor
    conn = sqlite3.connect(repo / ".aiworkhub" / "tasking" / "task_queue.sqlite")
    conn.execute(
        "INSERT INTO tasks(task_id, runner, topic, status, worker_status, card_json, archived_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (task_id, card["runner"], "task_mcp", "archived", card["worker_status"], json.dumps(card), archived_at),
    )
    conn.commit()
    conn.close()


def _missing(outcome: dict[str, Any], task_id: str) -> list[dict[str, Any]]:
    return [
        r for r in outcome["delayed"]
        if r["task_id"] == task_id and r["reason"] == "missing_dependencies"
    ]


# --- (1) archived dependencies ------------------------------------------------


def test_accepted_then_archived_dependency_launches_the_child(tmp_path):
    repo = b905._init_repo(tmp_path)
    _add_archived(repo, "A", landed=True)
    b905._add(repo, "CHILD", deps=["A"])
    calls: list[str] = []
    outcome = autolaunch.reconcile_startup(repo, b905._canonical_claim_start(repo, calls))
    assert calls == ["CHILD"]
    assert _missing(outcome, "CHILD") == []
    assert outcome["superseded_resolved"] == [
        {
            "task_id": "CHILD",
            "dependencies": {"A": {"successor": "A", "chain": [], "archived_satisfied": True}},
        }
    ]


def test_superseded_by_an_accepted_then_archived_successor_launches_the_child(tmp_path):
    repo = b905._init_repo(tmp_path)
    _add_archived(repo, "A", landed=False, successor="A-r1")
    _add_archived(repo, "A-r1", landed=True)
    b905._add(repo, "CHILD", deps=["A"])
    calls: list[str] = []
    outcome = autolaunch.reconcile_startup(repo, b905._canonical_claim_start(repo, calls))
    assert calls == ["CHILD"]
    assert outcome["superseded_resolved"] == [
        {
            "task_id": "CHILD",
            "dependencies": {"A": {"successor": "A-r1", "chain": ["A"], "archived_satisfied": True}},
        }
    ]


def test_archived_without_an_accept_stays_missing(tmp_path):
    repo = b905._init_repo(tmp_path)
    _add_archived(repo, "NEVER", landed=False)
    _add_archived(repo, "SUP", landed=False, successor="SUP-r1")
    _add_archived(repo, "SUP-r1", landed=False)
    for dep in ("NEVER", "SUP"):
        b905._add(repo, f"CHILD_{dep}", deps=[dep])
    calls: list[str] = []
    outcome = autolaunch.reconcile_startup(repo, b905._canonical_claim_start(repo, calls))
    assert calls == []
    for dep in ("NEVER", "SUP"):
        assert _missing(outcome, f"CHILD_{dep}") == [
            {"task_id": f"CHILD_{dep}", "reason": "missing_dependencies", "dependencies": [dep]}
        ]
    assert outcome["superseded_resolved"] == []


# --- (2) mixed-file rework recovery -----------------------------------------


_PY = "src/aiworkhub/task_store.py"
_MD = "docs/retained_note.md"
_TASK = "BLOCKED_RETAINED_MIXED"


def _mixed_fixture(tmp_path: Path) -> tuple[Path, Path]:
    repo = rework._setup_repo(tmp_path)
    request_id = "a" * 32
    workspace = repo / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"
    candidates: dict[str, bytes] = {_PY: b"retained py\n", _MD: b"retained md\n"}
    baseline_tokens: dict[str, str] = {}
    hashes: dict[str, str] = {}
    for path, data in candidates.items():
        base = repo / path
        base.parent.mkdir(parents=True, exist_ok=True)
        base.write_bytes(b"baseline\n")
        baseline_tokens[path] = "file:664:" + hashlib.sha256(b"baseline\n").hexdigest()
        cand = workspace / path
        cand.parent.mkdir(parents=True, exist_ok=True)
        cand.write_bytes(data)
        hashes[path] = hashlib.sha256(data).hexdigest()
    # The .py-only authority of worker_workspace (_python_candidate_authority_rows),
    # not the one the terminal evidence writer produces (see nf03181 test).
    authority = {
        "schema_id": "aiworkhub.python_candidate_authority.v1",
        "sources": [{"path": _PY, "state": "modified", "bytes_sha256": hashes[_PY]}],
    }
    allowed = [_PY, _MD]
    workspace_metadata = {
        "request_id": request_id,
        "repo": str(repo),
        "path": str(workspace),
        "allowed_writes": list(allowed),
        "parent_baseline": dict(baseline_tokens),
        "base_oid": "b" * 40,
        "python_candidate_authority": authority,
    }
    evidence = {
        "required_outputs": [],
        "changed_paths": list(allowed),
        "changed_path_hashes": dict(hashes),
        "request_identity": {
            "request_id": request_id,
            "task_id": _TASK,
            "runner": "codex_worker_test",
            "topic": "aiworkhub_blocked_rework_recovery",
            "repo": str(repo),
            "claim_epoch": 1,
            "allowed_writes": list(allowed),
            "parent_baseline": dict(baseline_tokens),
            "base_oid": "b" * 40,
        },
        "workspace": workspace_metadata,
        "python_candidate_authority": authority,
    }
    rework._insert_processing_task(repo, _TASK, request_id=request_id, allowed_writes=list(allowed))
    assert task_store.mark_terminal_failure(
        repo, _TASK, runner="codex_worker_test", substatus="finalize_failed",
        evidence=evidence, request_id=request_id, claim_epoch=1,
    ) == (True, "blocked")
    return repo, workspace / _MD


def test_rework_with_a_python_and_a_markdown_file_recovers(tmp_path):
    repo, _md = _mixed_fixture(tmp_path)
    assert task_store.recover_blocked_rework(
        repo, _TASK, actor="coordinator", feedback_reason="NeedFix: replay mixed candidate",
    ) == (True, "recovered")
    card = rework._get_card(repo, _TASK)
    assert card["status"] == "pending"
    assert set(card["rework_predecessor"]["changed_path_hashes"]) == {_PY, _MD}


def test_rework_with_altered_markdown_bytes_is_refused(tmp_path):
    repo, md = _mixed_fixture(tmp_path)
    md.write_bytes(b"altered md\n")
    assert task_store.recover_blocked_rework(
        repo, _TASK, actor="coordinator", feedback_reason="NeedFix: replay mixed candidate",
    ) == (False, "retained_terminal_candidate_hash_mismatch")
    assert rework._get_card(repo, _TASK)["status"] == "blocked"


# --- (3) hold_dependents -------------------------------------------------------


def _held_tables(repo: Path) -> list[str]:
    conn = sqlite3.connect(repo / ".aiworkhub" / "tasking" / "task_queue.sqlite")
    try:
        try:
            return [
                r[0] for r in conn.execute("SELECT trigger_task_id FROM dependency_autolaunch_manager_holds")
            ]
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()


def test_a_held_accept_starts_no_dependent_until_released(tmp_path):
    repo = b905._init_repo(tmp_path)
    b905._add(repo, "A", status="finished", worker="done")
    b905._add(repo, "CHILD", deps=["A"])
    calls: list[str] = []
    launch = b905._canonical_claim_start(repo, calls)

    with autolaunch.AcceptHold(repo, "A", True) as hold:
        receipt = hold.receipt()
    assert receipt["dependents_held"] is True
    assert autolaunch.release_hold_call("A") in receipt["release_dependents_call"]
    assert _held_tables(repo) == ["A"]

    outcome = autolaunch.reconcile_after_accept(repo, "A", launch)
    assert outcome["launched"] == [] and calls == []
    (entry,) = [e for e in outcome["delayed"] if e["task_id"] == "CHILD"]
    assert entry["reason"] == "held_by_manager" and entry["trigger_task_id"] == "A"
    card = b905._state(repo, "CHILD")[2]
    note = card[autolaunch.DEPENDENT_NOT_STARTED_KEY]
    assert note["reason"] == "held_by_manager" and note["detail"]["trigger_task_id"] == "A"
    assert b905._state(repo, "CHILD")[:2] == ("pending", "unclaimed")

    # A periodic and a startup pass respect the hold too.
    for _ in range(2):
        again = autolaunch.reconcile_startup(repo, launch)
        assert again["launched"] == [] and calls == []
        assert any(e["reason"] == "held_by_manager" for e in again["delayed"])

    assert autolaunch.release_manager_hold(repo, "A") is True
    assert autolaunch.release_manager_hold(repo, "A") is False
    released = autolaunch.reconcile_startup(repo, launch)
    assert [r["task_id"] for r in released["launched"]] == ["CHILD"]
    assert calls == ["CHILD"]


def test_a_refused_held_accept_leaves_no_hold_row(tmp_path):
    repo = b905._init_repo(tmp_path)
    b905._add(repo, "A", status="finished", worker="done")
    with autolaunch.AcceptHold(repo, "A", True) as hold:
        assert _held_tables(repo) == ["A"]
        hold.settle({"ok": False, "error": "validation_failed"})
    assert _held_tables(repo) == []
    with pytest.raises(RuntimeError):
        with autolaunch.AcceptHold(repo, "A", True):
            raise RuntimeError("accept raised")
    assert _held_tables(repo) == []
    # A refused repeat never releases the hold an earlier accept left.
    with autolaunch.AcceptHold(repo, "A", True):
        pass
    with autolaunch.AcceptHold(repo, "A", True) as repeat:
        repeat.settle({"ok": False})
    assert _held_tables(repo) == ["A"]


def test_default_accept_holds_nothing_and_adds_nothing_to_the_receipt(tmp_path):
    repo = b905._init_repo(tmp_path)
    b905._add(repo, "A", status="finished", worker="done")
    b905._add(repo, "CHILD", deps=["A"])
    calls: list[str] = []
    with autolaunch.AcceptHold(repo, "A", False) as hold:
        assert hold.receipt() == {}
    assert _held_tables(repo) == []
    outcome = autolaunch.reconcile_after_accept(repo, "A", b905._canonical_claim_start(repo, calls))
    assert calls == ["CHILD"] and [r["task_id"] for r in outcome["launched"]] == ["CHILD"]


def test_the_tool_parameter_defaults_false_and_the_detached_job_carries_it(tmp_path, monkeypatch):
    tool = server.aiworkhub_agent_accept_review
    parameters = inspect.signature(tool).parameters
    assert parameters["hold_dependents"].default is False
    assert server._ACCEPT_REVIEW_DEFAULTS["hold_dependents"] is False
    seen: dict[str, Any] = {}
    monkeypatch.setattr(process_launcher, "default_manager", lambda: object())
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)

    def _detached(_root, _manager, call, *, run, in_flight):
        seen.update(call)
        return {"ok": True, "state": "validating"}

    monkeypatch.setattr(accept_job, "detached_accept", _detached)
    tool(request_id="a" * 32, task_id="T", detach=True, hold_dependents=True)
    assert seen["hold_dependents"] is True


def test_the_reconcile_tool_takes_release_hold_of():
    parameters = inspect.signature(server.aiworkhub_task_dependency_autolaunch_reconcile).parameters
    assert parameters["release_hold_of"].default == ""
