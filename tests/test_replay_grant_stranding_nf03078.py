"""NF-2026-03078: a validation-only replay grant the launch gate always refuses.

Measured live on 2026-12-23: ``recover_blocked_rework(validation_only_replay=True)``
granted a replay of a ``worker_failed`` predecessor, which has no worker MCP
gate.  Every launch then refused the grant with
``validation_only_replay_predecessor_inherited_worker_mcp_gate_mismatch`` and
the pending card was stranded.  Now the grant side asks the launch-side
predicate first and refuses, and a card already carrying such a grant drops it
(audited) and runs the ordinary provider rework in the same launch.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import (
    process_event_ledger,
    process_launcher,
    process_launcher_ext20,
    promotion_merge,
    task_store,
)
from aiworkhub.process_launcher_launch_isolated import launch_isolated

_RUNNER = "codex"
_TOPIC = "nf03078"
_GRANT = {"task_id": "NF03078", "request_id": "e" * 32, "one_episode_binding": True}


def _insert_task(
    root: Path, task_id: str, card: dict[str, Any], *, status: str, worker_status: str
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    _readiness, db_path = task_store._require_ready(root)
    conn = task_store._connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, status, worker_status, claimed_by, "
            "claimed_at, card_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?)",
            (task_id, _RUNNER, status, worker_status, json.dumps(card, sort_keys=True), now, now),
        )
        conn.commit()
    finally:
        conn.close()


def _card(root: Path, task_id: str) -> dict[str, Any]:
    return task_store.get_task(root, task_id)


def _row(root: Path, task_id: str) -> dict[str, Any]:
    _readiness, db_path = task_store._require_ready(root)
    conn = task_store._connect(db_path)
    try:
        return dict(
            conn.execute(
                "SELECT status, worker_status FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
        )
    finally:
        conn.close()


def _events(root: Path, task_id: str, event: str) -> list[dict[str, Any]]:
    _readiness, db_path = task_store._require_ready(root)
    conn = task_store._connect(db_path)
    try:
        rows = conn.execute(
            "SELECT payload_json FROM task_events WHERE task_id=? AND event=? "
            "ORDER BY event_id",
            (task_id, event),
        ).fetchall()
    finally:
        conn.close()
    return [json.loads(row[0]) for row in rows]

_PREDECESSOR = "f" * 32
_HASHES = {"src/example.py": "deadbeef"}
_GATE_MISMATCH = "validation_only_replay_predecessor_inherited_worker_mcp_gate_mismatch"
_PROVIDER_RECEIPT = {"ok": True, "state": "running", "provider_launched": True}
_SATISFIED_GATE = {
    "gated": True,
    "satisfied": True,
    "task_type": "code",
    "required_tools": ["aiworkhub_worker_source_graph_query"],
    "verification": {"ok": True},
    "reason": "",
}


# --- grant side ---------------------------------------------------------------


@pytest.fixture
def ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The process ledger and request dir both ends read, isolated per test."""
    path = tmp_path / "process_logs" / "process_events.jsonl"
    path.parent.mkdir(parents=True)
    monkeypatch.setenv(process_launcher.PROCESS_LOG_ENV, str(path))
    monkeypatch.setenv(process_launcher.PROCESS_DIR_ENV, str(tmp_path / "processes"))
    return path


def _blocked_code_card(root: Path, task_id: str) -> None:
    """A blocked code card whose retained predecessor is ``_PREDECESSOR``."""
    now = datetime.now(timezone.utc).isoformat()
    card = {
        "topic": "nf03078",
        "claim_epoch": 1,
        "project_context": {"task_type": "code"},
        "rework_predecessor": {
            "workspace": "/tmp/nf03078-workspace",
            "request_id": _PREDECESSOR,
            "changed_path_hashes": dict(_HASHES),
        },
        "reject_review": {"reason": "rerun the retained candidate"},
    }
    terminal = {
        "substatus": "validation_failed",
        "runner": "codex",
        "recorded_at": now,
        "claim_epoch": 1,
        "evidence": {"changed_path_hashes": dict(_HASHES)},
    }
    _readiness, db_path = task_store._require_ready(root)
    conn = task_store._connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, status, worker_status, claimed_by, "
            "claimed_at, card_json, created_at, updated_at) "
            "VALUES (?, 'codex', 'blocked', 'blocked', NULL, NULL, ?, ?, ?)",
            (task_id, json.dumps(card, sort_keys=True), now, now),
        )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'terminal_failure', 'codex', ?, ?)",
            (task_id, json.dumps(terminal, sort_keys=True), now),
        )
        conn.commit()
    finally:
        conn.close()


def _snapshot(root: Path, task_id: str) -> tuple[Any, ...]:
    _readiness, db_path = task_store._require_ready(root)
    conn = task_store._connect(db_path)
    try:
        row = conn.execute(
            "SELECT status, worker_status, card_json, updated_at FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        events = conn.execute(
            "SELECT event, payload_json FROM task_events WHERE task_id=? ORDER BY event_id",
            (task_id,),
        ).fetchall()
    finally:
        conn.close()
    return tuple(row), tuple(tuple(event) for event in events)


def _terminal(ledger_path: Path, task_id: str, state: str, **extra: Any) -> None:
    assert state in process_launcher.TERMINAL_PROCESS_STATES
    process_event_ledger.append_event(
        ledger_path,
        {"request_id": _PREDECESSOR, "task_id": task_id, "state": state, **extra},
    )


def test_reproduction_worker_failed_predecessor_is_refused_and_left_blocked(
    tmp_path: Path, ledger: Path
) -> None:
    task_store.initialize_repository(tmp_path)
    task_id = "NF03078_WORKER_FAILED"
    _blocked_code_card(tmp_path, task_id)
    _terminal(ledger, task_id, "worker_failed")  # no worker_mcp_gate on the row
    before = _snapshot(tmp_path, task_id)

    ok, reason = task_store.recover_blocked_rework(
        tmp_path,
        task_id,
        feedback_reason="rerun the retained candidate",
        validation_only_replay=True,
    )

    assert ok is False
    assert reason == (
        f"{process_launcher_ext20.GRANT_REFUSAL}:{_GATE_MISMATCH};"
        f"next_action={process_launcher_ext20.NEXT_ACTION}"
    )
    assert reason.endswith("next_action=recover_without_validation_only_replay")
    # Status, history and card (no grant) are byte-for-byte unchanged.
    assert _snapshot(tmp_path, task_id) == before
    card = json.loads(before[0][2])
    assert card["rework_predecessor"]["request_id"] == _PREDECESSOR
    assert "validation_only_replay_authorization" not in card
    assert before[0][0] == "blocked"


def test_validation_failed_predecessor_with_a_gate_is_still_granted(
    tmp_path: Path, ledger: Path
) -> None:
    task_store.initialize_repository(tmp_path)
    task_id = "NF03078_GATED"
    _blocked_code_card(tmp_path, task_id)
    _terminal(ledger, task_id, "validation_failed", worker_mcp_gate=dict(_SATISFIED_GATE))

    assert task_store.recover_blocked_rework(
        tmp_path,
        task_id,
        feedback_reason="rerun the retained candidate",
        validation_only_replay=True,
    ) == (True, "recovered")

    card = task_store.get_task(tmp_path, task_id)
    grant = card["validation_only_replay_authorization"]
    assert grant["predecessor_request_id"] == _PREDECESSOR
    assert grant["changed_path_hashes"] == _HASHES
    assert grant["next_claim_epoch"] == card["claim_epoch"] == 2


def test_an_unsatisfied_gate_is_not_relaxed_at_grant_time(
    tmp_path: Path, ledger: Path
) -> None:
    task_store.initialize_repository(tmp_path)
    task_id = "NF03078_UNSATISFIED"
    _blocked_code_card(tmp_path, task_id)
    gate = {**_SATISFIED_GATE, "satisfied": False, "reason": "missing_live_call"}
    _terminal(ledger, task_id, "validation_failed", worker_mcp_gate=gate)
    before = _snapshot(tmp_path, task_id)

    ok, reason = task_store.recover_blocked_rework(
        tmp_path, task_id, feedback_reason="x", validation_only_replay=True
    )

    assert ok is False
    assert reason.startswith(
        f"{process_launcher_ext20.GRANT_REFUSAL}:"
        "validation_only_replay_predecessor_worker_mcp_gate_unsatisfied:missing_live_call"
    )
    assert _snapshot(tmp_path, task_id) == before


def test_the_shared_check_is_the_launch_predicate_verdict(
    tmp_path: Path, ledger: Path
) -> None:
    task_store.initialize_repository(tmp_path)
    task_id = "NF03078_PROBE"
    _terminal(ledger, task_id, "worker_failed")

    # A non-code card is ungated at launch, so the grant side admits it too.
    assert process_launcher_ext20.predecessor_gate_refusal(
        tmp_path, {"project_context": {"task_type": "docs"}}, task_id, _PREDECESSOR, _HASHES
    ) == ""
    # A code card whose predecessor has no gate is refused with the launch reason.
    assert process_launcher_ext20.predecessor_gate_refusal(
        tmp_path, {"project_context": {"task_type": "code"}}, task_id, _PREDECESSOR, _HASHES
    ) == (
        f"{process_launcher_ext20.GRANT_REFUSAL}:{_GATE_MISMATCH};"
        f"next_action={process_launcher_ext20.NEXT_ACTION}"
    )
    # No terminal event at all is the launcher's first refusal, not a pass.
    assert process_launcher_ext20.predecessor_gate_refusal(
        tmp_path, {"project_context": {"task_type": "code"}}, task_id, "a" * 32, _HASHES
    ).startswith(
        f"{process_launcher_ext20.GRANT_REFUSAL}:"
        "validation_only_replay_predecessor_terminal_event_missing"
    )


# --- launch side --------------------------------------------------------------


@pytest.fixture
def coord(tmp_path: Path) -> Path:
    task_store.initialize_repository(tmp_path)
    return tmp_path


@pytest.fixture
def launch_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same launch seams the NF-2026-02623 fallback suite opens."""
    monkeypatch.setattr(process_launcher, "launch_gates_open", lambda: True)
    monkeypatch.setattr(process_launcher, "_validate_adapter_identity", lambda *_a: None)
    monkeypatch.setattr(
        process_launcher,
        "_validation_only_replay_authorization",
        lambda card, _task_id: card.get("validation_only_replay_authorization"),
    )


def _pending_with_grant(root: Path, task_id: str, *, status: str = "pending") -> None:
    """A recovered card carrying a replay grant and its retained predecessor."""
    card = {
        "topic": _TOPIC,
        "claim_epoch": 2,
        "project_context": {"task_type": "code"},
        "rework_predecessor": {
            "request_id": _PREDECESSOR,
            "changed_path_hashes": dict(_HASHES),
        },
        "validation_only_replay_authorization": dict(_GRANT),
    }
    worker_status = "unclaimed" if status == "pending" else status
    _insert_task(root, task_id, card, status=status, worker_status=worker_status)


def _manager(root: Path, replay: Any, provider: Any) -> SimpleNamespace:
    return SimpleNamespace(
        repo=root,
        _preflight_card=lambda task_id, *_a, **_k: _card(root, task_id),
        _with_dependency_inputs=lambda card: card,
        _launch_validation_only_replay=replay,
        _launch_isolated=provider,
        _blocked=lambda _t, _r, _p, _a, reason, **_k: {
            "ok": False,
            "state": "blocked",
            "blocked_reason": reason,
        },
    )


def _launch(manager: SimpleNamespace, task_id: str) -> dict[str, Any]:
    return launch_isolated(
        manager,
        task_id=task_id,
        runner=_RUNNER,
        topic=_TOPIC,
        adapter_id="claude_cli",
        model=None,
        owner_prompt="",
        timeout_seconds=600,
    )


def _gate_refusing_replay(**_kwargs: Any) -> dict[str, Any]:
    raise process_launcher.LaunchRejected(_GATE_MISMATCH)


def test_reproduction_a_stranded_grant_launches_a_provider_rework_first_call(
    coord: Path, launch_seams: None
) -> None:
    task_id = "NF03078_STRANDED"
    _pending_with_grant(coord, task_id)
    predecessor = _card(coord, task_id)["rework_predecessor"]
    provider_calls: list[dict[str, Any]] = []

    def provider(**kwargs: Any) -> dict[str, Any]:
        card = _card(coord, task_id)
        assert "validation_only_replay_authorization" not in card
        # The retained predecessor delta is still offered to the worker.
        assert card["rework_predecessor"] == predecessor
        provider_calls.append(kwargs)
        return dict(_PROVIDER_RECEIPT)

    receipt = _launch(_manager(coord, _gate_refusing_replay, provider), task_id)

    assert len(provider_calls) == 1
    assert receipt["provider_launched"] is True
    assert receipt["replay_fallback"] == "provider_rework"
    assert receipt["replay_predecessor_gate_refusal"] == _GATE_MISMATCH
    assert receipt["replay_grant_dropped"] == f"replay_predecessor_gate_unusable:{_GATE_MISMATCH}"
    assert "replay_base_conflict_paths" not in receipt
    assert _row(coord, task_id)["status"] == "pending"
    (audit,) = _events(coord, task_id, "replay_predecessor_gate_unusable")
    assert audit["reason"] == f"replay_predecessor_gate_unusable:{_GATE_MISMATCH}"
    assert audit["consumed_authorization"] == _GRANT
    assert _events(coord, task_id, "replay_base_conflict") == []


def test_the_base_conflict_drop_keeps_its_audit_shape(coord: Path) -> None:
    task_id = "NF03078_BASE_CONFLICT"
    _pending_with_grant(coord, task_id)

    assert promotion_merge.drop_replay_grant_for_base_conflict(
        coord, task_id, ["b.py", "a.py"], actor=_RUNNER
    ) == (True, "replay_base_conflict:a.py,b.py")
    (audit,) = _events(coord, task_id, "replay_base_conflict")
    assert audit["consumed_authorization"] == _GRANT
    assert promotion_merge.drop_replay_grant_for_base_conflict(
        coord, task_id, ["a.py"], actor=_RUNNER
    ) == (False, "replay_base_conflict_grant_absent")


def test_the_gate_drop_works_through_the_installed_provider_free_guard(
    coord: Path, launch_seams: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import server

    # Restore the unguarded helper after this test, whatever it installs.
    monkeypatch.setattr(
        promotion_merge,
        "drop_replay_grant_for_base_conflict",
        promotion_merge.drop_replay_grant_for_base_conflict,
    )
    server._install_provider_free_base_conflict_guard()
    task_id = "NF03078_GUARDED"
    _pending_with_grant(coord, task_id)

    receipt = _launch(
        _manager(coord, _gate_refusing_replay, lambda **_k: dict(_PROVIDER_RECEIPT)),
        task_id,
    )

    assert receipt["replay_fallback"] == "provider_rework"
    assert "validation_only_replay_authorization" not in _card(coord, task_id)


def test_a_provider_free_replay_launch_keeps_the_grant_and_starts_no_provider(
    coord: Path, launch_seams: None
) -> None:
    from aiworkhub import server

    task_id = "NF03078_PROVIDER_FREE"
    _pending_with_grant(coord, task_id)
    manager = _manager(
        coord,
        _gate_refusing_replay,
        lambda **_k: pytest.fail("a provider-free replay launch must not start a provider"),
    )
    token = server._PROVIDER_FREE_REPLAY_ONLY.set(True)
    try:
        receipt = _launch(manager, task_id)
    finally:
        server._PROVIDER_FREE_REPLAY_ONLY.reset(token)

    assert receipt["state"] == "blocked"
    assert receipt["blocked_reason"] == (
        f"{process_launcher_ext20.PROVIDER_FREE_REFUSAL}:{_GATE_MISMATCH}"
    )
    assert _card(coord, task_id)["validation_only_replay_authorization"] == _GRANT
    assert _events(coord, task_id, "replay_predecessor_gate_unusable") == []


def test_a_gate_drop_the_store_refuses_fails_closed_without_a_provider(
    coord: Path, launch_seams: None
) -> None:
    task_id = "NF03078_NOT_PENDING"
    _pending_with_grant(coord, task_id, status="blocked")
    manager = _manager(
        coord,
        _gate_refusing_replay,
        lambda **_k: pytest.fail("no provider launch after a refused grant drop"),
    )

    receipt = _launch(manager, task_id)

    assert receipt["state"] == "blocked"
    assert receipt["blocked_reason"] == "replay_predecessor_gate_unusable_card_not_pending"
    assert _card(coord, task_id)["validation_only_replay_authorization"] == _GRANT


def test_a_non_gate_launch_refusal_keeps_the_grant(
    coord: Path, launch_seams: None
) -> None:
    task_id = "NF03078_OTHER_REFUSAL"
    _pending_with_grant(coord, task_id)

    def other_refusal(**_kwargs: Any) -> dict[str, Any]:
        raise process_launcher.LaunchRejected("validation_only_replay_committed_grant_mismatch")

    manager = _manager(
        coord,
        other_refusal,
        lambda **_k: pytest.fail("a non-gate refusal must not fall back to a provider"),
    )
    # The refusal is re-raised unchanged into the launch's own failure handling,
    # which needs the real ProcessManager registry this stub does not carry; the
    # AttributeError it raises is chained to exactly that refusal.
    with pytest.raises(AttributeError, match="_registry_lock") as info:
        _launch(manager, task_id)
    refusal = info.value.__context__
    assert isinstance(refusal, process_launcher.LaunchRejected)
    assert str(refusal) == "validation_only_replay_committed_grant_mismatch"

    assert _card(coord, task_id)["validation_only_replay_authorization"] == _GRANT
    assert _events(coord, task_id, "replay_predecessor_gate_unusable") == []


def test_the_gate_refusal_vocabulary_is_the_predicates_own() -> None:
    assert process_launcher_ext20.is_predecessor_gate_refusal(_GATE_MISMATCH)
    assert process_launcher_ext20.is_predecessor_gate_refusal(
        process_launcher.LaunchRejected("validation_only_replay_predecessor_worker_mcp_gate_missing")
    )
    assert not process_launcher_ext20.is_predecessor_gate_refusal(
        "validation_only_replay_committed_grant_mismatch"
    )
