"""NF-2026-02869: the validation auto-return reject is a hub-owned write.

The finalizer runs without ``AIWORKHUB_ALLOW_WRITES``; its planned mechanical
reject must still commit (the hub passes its own authority explicitly, never
through ``os.environ``). An auto-return that did not relaunch is the manager's:
the review refusal stops saying ``validation_auto_rework_scheduled`` and the
``reject_failed`` wake is not superseded as a twin of the deferred review wake.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    callback_store,
    core,
    review_orchestrator,
    task_engine,
    task_store,
    validation_auto_rework as auto,
)

_TASK = "TASK_NF02869"
_RUNNER = "claude_worker_nf02869"
_THREAD = "thread-nf02869"
_REQ = "req-nf02869-1"
_CMD = "python -m pytest -q tests/test_x.py"
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli", "model": "claude-opus-5-5"}
_FINALIZED = {"state": "validation_failed", "task_id": _TASK, "request_id": _REQ, "runner": "claude", "topic": "t"}
_BLOCKED = "write command blocked; set AIWORKHUB_ALLOW_WRITES=1 and pass allow_write=True"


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
    """A real canonical store, bound as the process repo, with the env gate closed."""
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
    # The base-commit triage would run the command on a checkout; unrunnable
    # keeps the auto-return on its reject path.
    monkeypatch.setattr(
        auto, "_base_triage",
        lambda repo_, card_, record: (auto._unrunnable_triage("nf02869_test"), {"failing": []}),
    )
    return repo


def _finalize_planned(repo: Path) -> dict[str, Any]:
    """The finalizer's own write: a validation_failed review with a planned auto-return."""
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
    return evidence


class _Manager:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.launches: list[dict[str, Any]] = []

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        self.launches.append(kwargs)
        return {"ok": True, "request_id": "req-nf02869-next"}


def _refuse_like_the_closed_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pre-fix outcome: core refuses the reject exactly as the env gate did."""
    monkeypatch.setattr(
        core, "reject_review",
        lambda *args, **kwargs: {"ok": False, "returncode": 126, "stderr": _BLOCKED},
    )


# --- 1. the auto-return reject is a hub-owned write ---------------------------


def _pin_without_a_retained_worktree(monkeypatch: pytest.MonkeyPatch) -> None:
    """The predecessor binder needs a retained candidate worktree and a sealed
    rework delta, which this store-level test has none of; the pin itself (a
    moved terminal review is stale) is kept, everything else is the real core."""

    def resolve(card: Any, *, task_id: str, authority_repo: Path, predecessor_request_id: str | None) -> tuple:
        evidence = (card.get("terminal_review") or {}).get("evidence") or {}
        if predecessor_request_id != evidence.get("request_id"):
            return None, f"predecessor_request_id_stale:{predecessor_request_id}"
        return None, None

    monkeypatch.setattr(core, "_resolve_reject_review_predecessor", resolve)


def test_finalize_without_the_env_still_returns_the_card_to_pending(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_without_a_retained_worktree(monkeypatch)
    _finalize_planned(store)
    assert task_store.get_task(store, _TASK)["worker_status"] == "review"
    manager = _Manager(store)
    # NF-2026-02990: this finalizer process keeps its launch gates closed too.
    monkeypatch.delenv("AIWORKHUB_ALLOW_LAUNCH", raising=False)

    receipt = auto.after_finalize(manager, _FINALIZED)

    assert receipt is not None and receipt["state"] == auto.STATE_RELAUNCH_OWED, (
        receipt.get("error") if receipt else None
    )
    returned = task_store.get_task(store, _TASK)
    assert task_store.canonical_status(returned) == "pending", (returned.get("status"), returned.get("worker_status"))
    # a gate-closed process never attempts the launch; it records it as owed
    assert manager.launches == []
    assert auto.owed_relaunch_path(store, _TASK).exists()
    # the authority was passed, the process environment never opened
    assert "AIWORKHUB_ALLOW_WRITES" not in os.environ
    audit = [json.loads(line) for line in (store.parent / "audit.jsonl").read_text("utf-8").splitlines()]
    assert any(
        (entry.get("tool_name"), entry.get("action"), entry.get("blocked_reason"))
        == ("reject-review", "hub_owned_write", f"holder={auto.ACTOR}")
        for entry in audit
    )


def test_without_the_hub_authority_the_same_reject_is_still_refused(store: Path) -> None:
    _finalize_planned(store)
    result = core.reject_review(_TASK, "r", to="pending", predecessor_request_id=_REQ)
    assert result["ok"] is False and str(result.get("stderr") or "").startswith("write command blocked")
    assert task_store.get_task(store, _TASK)["worker_status"] == "review"


def test_the_gate_opens_only_for_a_minted_hub_authority(store: Path) -> None:
    closed = core._canonical_write_gate("reject-review")
    assert closed is not None and str(closed["stderr"]).startswith("write command blocked")
    for forged in (True, "aiworkhub_validation_auto_rework", {"holder": auto.ACTOR}):
        refused = core._canonical_write_gate("reject-review", hub_authority=forged)  # type: ignore[arg-type]
        assert refused is not None and refused["ok"] is False
        assert refused["stderr"] == "hub_write_authority_invalid"
    minted = core.hub_write_authority(auto.ACTOR)
    assert core._canonical_write_gate(
        "reject-review", runner=core.CODEX_RUNNER, topic="t", coordinator_capability=True, hub_authority=minted,
    ) is None
    with pytest.raises(TypeError):
        core.HubWriteAuthority(auto.ACTOR, object())
    with pytest.raises(ValueError):
        core.hub_write_authority("  ")


# --- 2. a failed auto-return is the manager's ---------------------------------


def _green_card(request_id: str = _REQ) -> dict[str, Any]:
    """A validation_failed candidate every other gate passes, planned as an auto-return."""
    evidence = {
        "request_id": request_id,
        "request_identity": {"request_id": request_id, "task_id": _TASK, "claim_epoch": "1"},
        "changed_paths": ["src/x.py"],
        "changed_path_hashes": {"src/x.py": "f" * 64},
        "rework_delta": {"schema_id": "aiworkhub.rework_delta_descriptor.v1", "sealed": True,
                         "artifact_sha256": "d" * 64},
        "required_outputs": [{"pattern": "src/x.py", "path": "src/x.py", "bytes": 12, "sha256": "e" * 64}],
        "validation": [{"command": _CMD, "returncode": 1}],
        "worker_mcp_gate": {"gated": True, "satisfied": True},
        "quality_gate": {"passed": True, "applicable": True, "blocking_checks": []},
        "validation_auto_rework": {"decision": auto.DECISION_AUTO_RETURN},
        "source_graph_partition_readiness": {"target": True},
    }
    return {
        "task_id": _TASK, "topic": "t", "runner": "claude", "status": "review", "worker_status": "review",
        "terminal_substatus": "validation_failed", "claim_epoch": "1", "required_outputs": ["src/x.py"],
        "terminal_review": {"substatus": "validation_failed", "request_id": request_id, "evidence": evidence},
        "evidence": {"source_graph_partition_readiness": {"target": True}},
    }


def test_refusal_reads_the_executed_auto_return_state(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_orchestrator, "_sealed_hashes", lambda card: {"src/x.py": "f" * 64})
    card = _green_card()
    # planned, nothing executed yet: still the auto-return's
    assert review_orchestrator.validation_failed_review_refusal(card, repo=store) == (
        "validation_auto_rework_scheduled")
    # a receipt for ANOTHER request changes nothing
    auto._record_event(store, _TASK, {"schema_id": auto.SCHEMA_ID, "request_id": "req-other", "state": "reject_failed"})
    assert review_orchestrator.validation_failed_review_refusal(card, repo=store) == (
        "validation_auto_rework_scheduled")
    # this request's reject failed: manager-owned, reviewable (accept/reject allowed)
    auto._record_event(store, _TASK, {"schema_id": auto.SCHEMA_ID, "request_id": _REQ, "state": "reject_failed"})
    assert review_orchestrator.validation_failed_review_refusal(card, repo=store) == ""
    assert review_orchestrator.reviewable_validation_failed(card, repo=store) is True
    fields = review_orchestrator.validation_failed_review_fields(card, repo=store)
    assert fields == {"reviewable_validation_failed": True, "validation_failed_review_refusal": "",
                      "validation_auto_rework_state": "reject_failed"}
    # the process repo is the default binding (the server packet passes none)
    assert review_orchestrator.validation_failed_review_refusal(card) == ""


@pytest.mark.parametrize("state", ["environment_blocked", "failed", auto.AUTO_SCOPE_AMEND_FAILED])
def test_any_non_relaunched_receipt_hands_the_card_over(
    store: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    monkeypatch.setattr(review_orchestrator, "_sealed_hashes", lambda card: {"src/x.py": "f" * 64})
    auto._record_event(store, _TASK, {"schema_id": auto.SCHEMA_ID, "request_id": _REQ, "state": state})
    assert review_orchestrator.validation_failed_review_refusal(_green_card(), repo=store) == ""


def test_a_relaunched_receipt_or_an_unreadable_store_stays_scheduled(
    store: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(review_orchestrator, "_sealed_hashes", lambda card: {"src/x.py": "f" * 64})
    auto._record_event(store, _TASK, {"schema_id": auto.SCHEMA_ID, "request_id": _REQ, "state": "relaunched"})
    assert review_orchestrator.validation_failed_review_refusal(_green_card(), repo=store) == (
        "validation_auto_rework_scheduled")
    assert review_orchestrator.validation_failed_review_refusal(_green_card(), repo=tmp_path / "absent") == (
        "validation_auto_rework_scheduled")


def test_a_crashed_auto_return_records_its_receipt(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _finalize_planned(store)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("provider secret text")

    monkeypatch.setattr(auto, "_base_triage", boom)
    receipt = auto.after_finalize(_Manager(store), _FINALIZED)
    assert receipt is not None and receipt["state"] == "failed"
    assert auto.executed_auto_return_state(store, _TASK, _REQ) == "failed"
    rows = _sql(store, "SELECT payload_json FROM task_events WHERE task_id=? AND event=?", (_TASK, auto.EVENT))
    assert "provider secret" not in rows[-1][0]


# --- 3. the reject_failed wake reaches the manager ----------------------------


def _outbox(repo: Path) -> list[tuple]:
    return [tuple(row) for row in _sql(
        repo, "SELECT outbox_id, transition, episode_id, request_id, state FROM callback_outbox"
        " WHERE task_id=? ORDER BY outbox_id", (_TASK,))]


def test_reject_failed_wake_is_not_a_twin_of_the_deferred_review_wake(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _finalize_planned(store)
    # the deferred validation_failed review wake (the grace wake), live on the route
    conn = task_store._connect(task_store.canonical_db_path(store))
    try:
        callback_store.init_db(conn)
        assert callback_store.enqueue_callback(
            conn, _TASK, _THREAD, "validation_failed", provider="claude", request_id=_REQ) is True
    finally:
        conn.close()
    _refuse_like_the_closed_gate(monkeypatch)

    receipt = auto.after_finalize(_Manager(store), _FINALIZED)

    assert receipt is not None and (receipt["state"], receipt["manager_woken"]) == ("reject_failed", True)
    assert receipt["error"].startswith("write command blocked")
    first, wake = _outbox(store)
    assert first[1:] == ("validation_failed", "1", _REQ, "pending")
    assert wake[1] == "validation_failed" and wake[3] == _REQ and wake[4] == "pending"
    assert wake[2] == callback_store.decision_outcome_episode(auto.EVENT, _REQ)
    # the route-duplicate pass keeps it: a distinct identity, not a twin
    conn = task_store._connect(task_store.canonical_db_path(store))
    try:
        callback_store._supersede_route_duplicates(conn, "claude", _THREAD, datetime.now(timezone.utc).isoformat())
        conn.commit()
        row = conn.execute("SELECT * FROM callback_outbox WHERE outbox_id=?", (wake[0],)).fetchone()
        assert callback_store._outbox_member_deliverable(conn, row) is True
    finally:
        conn.close()
    assert [entry[4] for entry in _outbox(store)] == ["pending", "pending"]
    # a second run for the same request never enqueues another wake
    assert auto._wake_manager(store, _TASK, _REQ) is False
    # and the card is the manager's: the packet fields name the executed state
    card = task_store.get_task(store, _TASK)
    assert card["worker_status"] == "review"
    fields = review_orchestrator.validation_failed_review_fields(card, repo=store)
    assert fields["validation_auto_rework_state"] == "reject_failed"
    assert fields["validation_failed_review_refusal"] != "validation_auto_rework_scheduled"
