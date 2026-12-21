"""NF-2026-02870: a refused automatic replay names its cause, is undone, and
never leaves a provider worker behind.

Observed: ``task_reject_review(failure_category=validation_environment)`` replied
``launch_refused:;restore_refused:...infra_reject_undo_grant_missing`` and the
request ran as a full provider worker.  One event explains all three symptoms:
``launch`` took a provider route (the NF-02623 base-conflict fall-through drops
the grant and reruns the task on a provider), returned an ``ok`` receipt with no
``blocked_reason``/``stderr`` (empty cause), and the live grant was gone when the
undo looked for it.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import core, process_launcher, promotion_merge, server, task_store

TASK_ID = "needfix-NF-2026-02870"
REQUEST = "a" * 32
EPOCH = 4
_GRANT = {
    "task_id": TASK_ID,
    "one_episode_binding": True,
    "next_claim_epoch": EPOCH,
    "predecessor_request_id": "b" * 32,
}
_PROVIDER_RECEIPT = {"ok": True, "request_id": REQUEST, "provider_launched": True}


class _Manager:
    def __init__(self, receipt: dict[str, Any]) -> None:
        self.receipt = receipt
        self.launch_calls: list[dict[str, Any]] = []
        self.provider_free_only_during_launch: list[bool] = []

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        self.launch_calls.append(kwargs)
        self.provider_free_only_during_launch.append(server._PROVIDER_FREE_REPLAY_ONLY.get())
        return dict(self.receipt)


@pytest.fixture
def replay_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """``_automatic_validation_replay`` past a committed recovery, launch faked."""
    env: dict[str, Any] = {"undo_calls": [], "grant": dict(_GRANT)}

    def recover(task_id: str, **kwargs: Any) -> dict[str, Any]:
        kwargs["infra_reject_preimage_out"]["recovered_claim_epoch"] = EPOCH
        return {"ok": True}

    def undo(task_id: str, *, preimage: Any) -> dict[str, Any]:
        env["undo_calls"].append(dict(preimage))
        return {"ok": True}

    monkeypatch.setattr(core, "recover_blocked_rework", recover)
    monkeypatch.setattr(core, "scrub_coordinator_capability_from_environment", lambda: None)
    monkeypatch.setattr(core, "_live_card", lambda task_id: ({"task_id": task_id}, None))
    monkeypatch.setattr(
        process_launcher,
        "validation_only_replay_authorization",
        lambda card, task_id: env["grant"],
    )
    monkeypatch.setattr(server, "_undo_infra_reject_replay", undo)
    return env


def _replay() -> dict[str, Any]:
    return server._automatic_validation_replay(TASK_ID, "validation_environment", {})


# --- the cause is never empty --------------------------------------------------


@pytest.mark.parametrize(
    ("receipt", "expected"),
    [
        pytest.param(_PROVIDER_RECEIPT, "provider_launched:" + REQUEST, id="provider_receipt"),
        pytest.param(
            {
                **_PROVIDER_RECEIPT,
                "replay_fallback": "provider_rework",
                "replay_base_conflict_paths": ["src/a.py"],
            },
            "provider_fallback_launched:" + REQUEST + ":src/a.py",
            id="base_conflict_fallback",
        ),
        pytest.param({"ok": True, "provider_launched": False}, "request_id_missing", id="no_id"),
        pytest.param({"ok": False, "blocked_reason": "dual_gate_closed"}, "dual_gate_closed", id="blocked"),
        pytest.param({"ok": False, "stderr": "boom"}, "boom", id="stderr"),
        pytest.param({"ok": False, "state": "refused"}, "state:refused", id="state"),
        pytest.param({}, server._REPLAY_LAUNCH_NO_CAUSE + ":ok=None", id="empty_receipt"),
    ],
)
def test_refusal_cause_is_named(receipt: dict[str, Any], expected: str) -> None:
    assert server._replay_launch_refusal_cause(receipt) == expected


def test_provider_receipt_is_a_refusal_with_a_cause_and_an_undo(
    replay_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _Manager(_PROVIDER_RECEIPT)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
    result = _replay()
    assert result["succeeded"] is False
    assert result["reason"] == f"launch_refused:provider_launched:{REQUEST}"
    assert len(replay_env["undo_calls"]) == 1


def test_started_replay_is_the_only_success(
    replay_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _Manager({"ok": True, "request_id": REQUEST, "provider_launched": False})
    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
    result = _replay()
    assert result["succeeded"] is True
    assert result["request_id"] == REQUEST
    assert replay_env["undo_calls"] == []


# --- no provider route ---------------------------------------------------------


def test_missing_grant_refuses_before_any_launch(
    replay_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    replay_env["grant"] = None
    manager = _Manager(_PROVIDER_RECEIPT)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
    result = _replay()
    assert manager.launch_calls == []
    assert result["succeeded"] is False
    assert result["reason"] == "launch_refused:replay_grant_absent"
    assert len(replay_env["undo_calls"]) == 1


def test_unreadable_card_is_left_to_the_launch_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core, "_live_card", lambda task_id: (None, {"ok": False}))
    assert server._replay_grant_refusal(TASK_ID) is None


def test_launch_runs_with_the_provider_fall_through_disabled(
    replay_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _Manager({"ok": True, "request_id": REQUEST, "provider_launched": False})
    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
    _replay()
    assert manager.launch_calls == [{"task_id": TASK_ID}]  # identity derived by launch itself
    assert manager.provider_free_only_during_launch == [True]
    assert server._PROVIDER_FREE_REPLAY_ONLY.get() is False


def test_base_conflict_grant_drop_is_refused_only_inside_a_replay_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, ...]] = []

    def original(repo: Any, task_id: str, paths: Any, *, actor: str) -> tuple[bool, str]:
        calls.append((task_id, tuple(paths), actor))
        return True, "dropped"

    monkeypatch.setattr(promotion_merge, "drop_replay_grant_for_base_conflict", original)
    server._install_provider_free_base_conflict_guard()
    server._install_provider_free_base_conflict_guard()  # installed once
    guarded = promotion_merge.drop_replay_grant_for_base_conflict
    assert guarded.__wrapped__ is original

    # An ordinary launch keeps the NF-02623 provider rework.
    assert guarded(Path("."), TASK_ID, ["b.py"], actor="x") == (True, "dropped")
    assert len(calls) == 1

    def drop_inside_replay(**_kwargs: Any) -> dict[str, Any]:
        refused = guarded(Path("."), TASK_ID, ["b.py", "a.py"], actor="x")
        return {"ok": False, "blocked_reason": refused[1]}

    class Manager:
        def launch(self, **kwargs: Any) -> dict[str, Any]:
            return drop_inside_replay(**kwargs)

    monkeypatch.setattr(process_launcher, "default_manager", Manager)
    receipt = server._provider_free_replay_launch(TASK_ID)
    assert receipt["blocked_reason"] == "replay_base_conflict_provider_free_only:a.py,b.py"
    assert len(calls) == 1  # the grant was not dropped, so no provider can follow


# --- the undo survives a consumed live grant -----------------------------------


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE tasks (task_id TEXT, status TEXT, worker_status TEXT, claimed_by TEXT, "
        "claimed_at TEXT, started_at TEXT, completed_at TEXT, updated_at TEXT, card_json TEXT)"
    )
    conn.execute(
        "CREATE TABLE task_events (task_id TEXT, event TEXT, runner TEXT, "
        "payload_json TEXT, created_at TEXT)"
    )

    @contextlib.contextmanager
    def write_connection(_db_path: Any) -> Any:
        yield conn

    monkeypatch.setattr(task_store, "_require_ready", lambda root: (None, Path("unused.db")))
    monkeypatch.setattr(task_store, "_write_connection", write_connection)
    monkeypatch.setattr(task_store, "_begin_immediate", lambda _conn: None)
    return conn


def _put_card(conn: sqlite3.Connection, card: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO tasks VALUES (?, 'pending', 'unclaimed', NULL, NULL, NULL, NULL, 'then', ?)",
        (TASK_ID, json.dumps(card)),
    )


def _preimage(**overrides: Any) -> dict[str, Any]:
    review_card = {"claim_epoch": EPOCH - 1, "status": "review"}
    return {
        "recovered_claim_epoch": EPOCH,
        "status": "review",
        "worker_status": "review_ready",
        "card_json": json.dumps(review_card),
        "claimed_by": None,
        "claimed_at": None,
        "started_at": None,
        "completed_at": None,
        task_store.INFRA_REPLAY_GRANT_PREIMAGE_KEY: dict(_GRANT),
        **overrides,
    }


def test_undo_restores_review_when_the_base_conflict_dropped_the_live_grant(
    store: sqlite3.Connection,
) -> None:
    _put_card(store, {"claim_epoch": EPOCH})  # grant already dropped by the launcher
    ok, state = task_store.undo_infra_reject_replay(
        Path("."), TASK_ID, preimage=_preimage(), actor="manager"
    )
    assert (ok, state) == (True, "restored")
    row = store.execute("SELECT status, worker_status, card_json FROM tasks").fetchone()
    assert (row["status"], row["worker_status"]) == ("review", "review_ready")
    assert json.loads(row["card_json"])["claim_epoch"] == EPOCH - 1


def test_undo_with_the_live_grant_still_works(store: sqlite3.Connection) -> None:
    _put_card(store, {"claim_epoch": EPOCH, "validation_only_replay_authorization": dict(_GRANT)})
    preimage = _preimage()
    del preimage[task_store.INFRA_REPLAY_GRANT_PREIMAGE_KEY]
    assert task_store.undo_infra_reject_replay(Path("."), TASK_ID, preimage=preimage)[0] is True


@pytest.mark.parametrize(
    "grant",
    [
        pytest.param(None, id="no_issued_grant"),
        pytest.param({**_GRANT, "next_claim_epoch": EPOCH + 1}, id="other_episode"),
        pytest.param({**_GRANT, "task_id": "other"}, id="other_task"),
        pytest.param({**_GRANT, "one_episode_binding": False}, id="unbound"),
    ],
)
def test_undo_without_any_proof_of_the_episode_is_refused(
    store: sqlite3.Connection, grant: dict[str, Any] | None
) -> None:
    _put_card(store, {"claim_epoch": EPOCH})
    preimage = _preimage()
    if grant is None:
        del preimage[task_store.INFRA_REPLAY_GRANT_PREIMAGE_KEY]
    else:
        preimage[task_store.INFRA_REPLAY_GRANT_PREIMAGE_KEY] = grant
    ok, state = task_store.undo_infra_reject_replay(Path("."), TASK_ID, preimage=preimage)
    assert (ok, state) == (False, "infra_reject_undo_grant_missing")
    assert store.execute("SELECT status FROM tasks").fetchone()["status"] == "pending"


def test_undo_leaves_a_card_another_actor_moved_on(store: sqlite3.Connection) -> None:
    _put_card(store, {"claim_epoch": EPOCH + 1})
    ok, state = task_store.undo_infra_reject_replay(Path("."), TASK_ID, preimage=_preimage())
    assert ok is False
    assert state.startswith("infra_reject_undo_state_changed")
