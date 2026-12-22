"""NF-2026-02990: an auto-rework relaunch from a gate-closed process is owed, not failed.

after_finalize runs inside whichever ProcessManager noticed the worker exit.
When that process has closed launch gates the relaunch is recorded as an owed
marker (no launch call, no ``launch_failed`` wake); a reconciler whose own
gates are open drains it through the same ``manager.launch`` path. Every
launch here is a fake: no real worker is started.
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
    core,
    process_launcher,
    task_engine,
    task_reconciler,
    task_store,
    validation_auto_rework as auto,
)

_TASK = "TASK_NF02990"
_RUNNER = "claude_worker_nf02990"
_REQ = "req-nf02990-1"
_CMD = "python -m pytest -q tests/test_x.py"
_ADAPTER = "claude_cli"
_MODEL = "claude-opus-5-5"
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": _ADAPTER, "model": _MODEL}
_FINALIZED = {"state": "validation_failed", "task_id": _TASK, "request_id": _REQ, "runner": "claude", "topic": "t"}
_GATE_ENVS = (process_launcher.ALLOW_LAUNCH_ENV, process_launcher.ALLOW_WRITES_ENV)
_EXPECTED_LAUNCH = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": _ADAPTER, "model": _MODEL}


def _sql(repo: Path, statement: str, params: tuple = ()) -> list:
    conn = task_store._connect(task_store.canonical_db_path(repo))
    try:
        rows = conn.execute(statement, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


class _Gates:
    """The process's launch gates as a test seam; os.environ is never written."""

    def __init__(self) -> None:
        self.open = False

    def __call__(self) -> bool:
        return self.open


@pytest.fixture
def gates(monkeypatch: pytest.MonkeyPatch) -> _Gates:
    for name in _GATE_ENVS:
        monkeypatch.delenv(name, raising=False)
    seam = _Gates()
    monkeypatch.setattr(process_launcher, "launch_gates_open", seam)
    return seam


@pytest.fixture
def wakes(monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    calls: list[tuple] = []

    def enqueue(repo: Path, task_id: str, card: Any, transition: str, request_id: str) -> bool:
        calls.append((task_id, transition, request_id))
        return True

    monkeypatch.setattr(auto, "_enqueue_wake", enqueue)
    return calls


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gates: _Gates) -> Path:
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
         (_TASK, _RUNNER, json.dumps(card), now, now, _RUNNER, "thread-nf02990"))
    monkeypatch.delenv("AIWORKHUB_REPO_ROOT", raising=False)
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo))
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    monkeypatch.setenv("AIWORKHUB_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(
        auto, "_base_triage",
        lambda repo_, card_, record: (auto._unrunnable_triage("nf02990_test"), {"failing": []}),
    )
    monkeypatch.setattr(auto, "_manager_accept_in_flight", lambda repo_, request_id, task_id: False)

    def resolve(card_: Any, *, task_id: str, authority_repo: Path, predecessor_request_id: str | None) -> tuple:
        evidence = (card_.get("terminal_review") or {}).get("evidence") or {}
        if predecessor_request_id != evidence.get("request_id"):
            return None, f"predecessor_request_id_stale:{predecessor_request_id}"
        return None, None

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
    def __init__(self, repo: Path, result: dict[str, Any] | None = None) -> None:
        self.repo = repo
        self.result = result if result is not None else {"ok": True, "request_id": "req-nf02990-next"}
        self.launches: list[dict[str, Any]] = []

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        self.launches.append(kwargs)
        return dict(self.result)


def _marker(repo: Path) -> Path:
    return auto.owed_relaunch_path(repo, _TASK)


def _owe(store: Path, gates: _Gates) -> dict[str, Any]:
    gates.open = False
    manager = _Manager(store)
    receipt = auto.after_finalize(manager, _FINALIZED)
    assert receipt is not None and receipt["state"] == auto.STATE_RELAUNCH_OWED, receipt
    assert manager.launches == []
    return receipt


def _assert_env_untouched() -> None:
    for name in _GATE_ENVS:
        assert name not in os.environ


def test_closed_gates_write_an_owed_marker_without_launch_or_wake(
    store: Path, gates: _Gates, wakes: list[tuple], monkeypatch: pytest.MonkeyPatch
) -> None:
    relaunch_failed_wakes: list[tuple] = []
    monkeypatch.setattr(auto, "_wake_relaunch_failed", lambda *args: relaunch_failed_wakes.append(args) or True)

    receipt = _owe(store, gates)

    assert relaunch_failed_wakes == []
    assert wakes == []
    assert "manager_woken" not in receipt
    assert receipt["launch_gate"] == {"pid": os.getpid(), "launch_gates_open": False}
    assert receipt["relaunch"]["owed"] is True and receipt["relaunch"]["ok"] is False
    owed = json.loads(_marker(store).read_text(encoding="utf-8"))
    assert owed == {
        "schema_id": auto.OWED_RELAUNCH_SCHEMA_ID, "request_id": _REQ, "owner_prompt": "", **_EXPECTED_LAUNCH,
    }
    assert task_store.canonical_status(task_store.get_task(store, _TASK)) == "pending"
    assert auto.executed_auto_return_state(store, _TASK, _REQ) == auto.STATE_RELAUNCH_OWED
    _assert_env_untouched()


def test_owed_marker_write_is_atomic_and_idempotent(tmp_path: Path) -> None:
    owed = {"schema_id": auto.OWED_RELAUNCH_SCHEMA_ID, "request_id": _REQ, "owner_prompt": "", **_EXPECTED_LAUNCH}
    first = auto._write_owed_marker(tmp_path, owed)
    data = first.read_bytes()
    second = auto._write_owed_marker(tmp_path, owed)

    assert first == second and second.read_bytes() == data
    assert sorted(p.name for p in first.parent.iterdir()) == [first.name]


def test_open_gates_launch_directly_as_before(store: Path, gates: _Gates, wakes: list[tuple]) -> None:
    gates.open = True
    manager = _Manager(store)

    receipt = auto.after_finalize(manager, _FINALIZED)

    assert receipt is not None and receipt["state"] == "relaunched", receipt
    assert manager.launches == [_EXPECTED_LAUNCH]
    assert receipt["relaunch"]["request_id"] == "req-nf02990-next"
    assert receipt["launch_gate"] == {"pid": os.getpid(), "launch_gates_open": True}
    assert not _marker(store).exists()
    assert wakes == []
    _assert_env_untouched()


def test_open_gate_refused_launch_still_wakes_the_manager(
    store: Path, gates: _Gates, wakes: list[tuple]
) -> None:
    gates.open = True
    manager = _Manager(store, {"ok": False, "error": "admission_refused"})

    receipt = auto.after_finalize(manager, _FINALIZED)

    assert receipt is not None and receipt["state"] == "relaunch_failed", receipt
    # Today's refused-launch path is unchanged: the launch_failed wake is attempted.
    assert "manager_woken" in receipt
    assert manager.launches == [_EXPECTED_LAUNCH]
    assert {w[1] for w in wakes} <= {"launch_failed"}
    assert not _marker(store).exists()


def test_drain_launches_the_owed_card_once_and_deletes_the_marker(
    store: Path, gates: _Gates, wakes: list[tuple]
) -> None:
    _owe(store, gates)
    gates.open = True
    manager = _Manager(store)

    result = task_reconciler._scan_owed_relaunches(manager)

    assert result["state"] == "ok", result
    assert result["outcomes"] == [{"marker": _marker(store).name, "state": "relaunched", "reason": ""}]
    assert manager.launches == [_EXPECTED_LAUNCH]
    assert not _marker(store).exists()
    assert auto.executed_auto_return_state(store, _TASK, _REQ) == "relaunched"
    again = task_reconciler._scan_owed_relaunches(manager)
    assert again["state"] == "skipped" and again["reason"] == "no_work", again
    assert len(manager.launches) == 1
    assert wakes == []
    _assert_env_untouched()


@pytest.mark.parametrize(
    ("moved", "reason"),
    [
        (lambda card: {**card, "worker_status": "processing", "status": "processing"}, "card_not_pending"),
        (lambda card: None, "card_absent"),
    ],
)
def test_drain_drops_a_marker_whose_card_moved_on_without_launch(
    store: Path, gates: _Gates, monkeypatch: pytest.MonkeyPatch, moved: Any, reason: str
) -> None:
    _owe(store, gates)
    real_get = task_store.get_task
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: moved(real_get(repo, task_id)))
    gates.open = True
    manager = _Manager(store)

    result = task_reconciler._scan_owed_relaunches(manager)

    assert result["outcomes"] == [{"marker": _marker(store).name, "state": "dropped", "reason": reason}]
    assert manager.launches == []
    assert not _marker(store).exists()


def test_drain_drops_a_marker_whose_rejection_is_no_longer_latest(store: Path, gates: _Gates) -> None:
    _owe(store, gates)
    auto._record_event(store, _TASK, {"schema_id": auto.SCHEMA_ID, "request_id": "req-nf02990-later",
                                      "state": "rejected_to_pending"})
    gates.open = True
    manager = _Manager(store)

    result = task_reconciler._scan_owed_relaunches(manager)

    assert result["outcomes"][0]["state"] == "dropped"
    assert result["outcomes"][0]["reason"] == "rejection_not_latest"
    assert manager.launches == []


def test_drain_keeps_the_marker_when_the_launch_is_refused(store: Path, gates: _Gates) -> None:
    _owe(store, gates)
    gates.open = True
    manager = _Manager(store, {"ok": False, "blocked_reason": "workforce_cap_reached"})

    result = task_reconciler._scan_owed_relaunches(manager)

    outcome = result["outcomes"][0]
    assert outcome["state"] == "kept", result
    assert outcome["reason"] == "launch_refused:workforce_cap_reached"
    assert manager.launches == [_EXPECTED_LAUNCH]
    assert _marker(store).exists()


def test_drain_is_a_no_op_when_the_reconciler_gates_are_closed(store: Path, gates: _Gates) -> None:
    _owe(store, gates)
    manager = _Manager(store)

    result = task_reconciler._scan_owed_relaunches(manager)

    assert result["state"] == "skipped" and result["reason"] == "launch_gates_closed", result
    assert result["markers"] == [_marker(store).name]
    assert manager.launches == []
    assert _marker(store).exists()


def test_drain_keeps_an_unreadable_marker_and_never_launches_it(tmp_path: Path, gates: _Gates) -> None:
    root = tmp_path / auto.OWED_RELAUNCH_ROOT
    root.mkdir(parents=True)
    (root / "garbage.json").write_text("{not json", encoding="utf-8")
    (root / "forged.json").write_text(json.dumps({"schema_id": auto.OWED_RELAUNCH_SCHEMA_ID, "request_id": _REQ,
                                                  "owner_prompt": "", **_EXPECTED_LAUNCH}), encoding="utf-8")
    gates.open = True
    manager = _Manager(tmp_path)

    result = task_reconciler._scan_owed_relaunches(manager)

    states = {o["marker"]: (o["state"], o["reason"].split(":")[0]) for o in result["outcomes"]}
    assert states == {"forged.json": ("kept", "marker_invalid"), "garbage.json": ("kept", "marker_unreadable")}
    assert manager.launches == []
    assert sorted(p.name for p in root.iterdir()) == ["forged.json", "garbage.json"]


def test_gates_are_never_defaulted_open(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _GATE_ENVS:
        monkeypatch.delenv(name, raising=False)

    assert process_launcher.launch_gates_open() is False
    assert auto._launch_gates_open() is False
    monkeypatch.setenv(process_launcher.ALLOW_LAUNCH_ENV, "1")
    assert auto._launch_gates_open() is False


def test_the_drain_phase_runs_inside_run_scan(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sentinel = {"state": "skipped", "reason": "launch_gates_closed"}
    monkeypatch.setattr(task_reconciler, "_scan_owed_relaunches", lambda mgr: sentinel)
    # Every other phase is stubbed, so this scan touches no store and launches nothing.
    for name in ("_scan_review_ready_recovery", "_scan_transient_retry_relaunch",
                 "_scan_operational_retry_relaunch", "_scan_orphan_claims"):
        monkeypatch.setattr(task_reconciler, name, lambda mgr: {"state": "stubbed"})
    for name in ("_scan_wave_goal_bindings", "_scan_wave_completion"):
        monkeypatch.setattr(task_reconciler, name, lambda repo: {"state": "stubbed"})

    def _no_repository(_root: Path) -> Any:
        raise RuntimeError("nf02990_test")

    monkeypatch.setattr(task_reconciler.repository_state, "inspect_repository", _no_repository)

    class _ReconcileOnly(_Manager):
        def reconcile(self, include_gc: bool = True) -> dict[str, Any]:
            return {}

    phases: list[str] = []
    result = task_reconciler.run_scan(_ReconcileOnly(tmp_path), include_gc=False, on_phase=phases.append)

    assert result["owed_relaunch_drain"] is sentinel
    assert "owed_relaunch_drain" in phases
