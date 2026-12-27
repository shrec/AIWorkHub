"""NF-2026-03233: a planned automatic return survives the death of its finalizer.

``plan`` writes a marker naming the finalizing process; ``after_finalize``
removes its own request's marker on every outcome; the reconciler carries a
dead owner's return out through the unchanged ``after_finalize``. Every launch
here is a fake and every owner's death is a seam on the identity verdict.
"""

from __future__ import annotations

import copy
import json
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    core,
    process_identity,
    process_launcher,
    task_engine,
    task_reconciler,
    task_store,
    validation_auto_rework as auto,
)

_TASK = "TASK_NF03233"
_OTHER_TASK = "TASK_NF03233_B"
_RUNNER = "claude_worker_nf03233"
_REQ = "req-nf03233-1"
_CMD = "python -m pytest -q tests/test_x.py"
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli",
             "model": "claude-opus-5-5"}
_EXPECTED_LAUNCH = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli",
                    "model": "claude-opus-5-5"}
_DEAD_PID = 2_000_000_011
_REAL_EVIDENCE = process_identity._pid_identity_evidence


def _sql(repo: Path, statement: str, params: tuple = ()) -> list:
    conn = task_store._connect(task_store.canonical_db_path(repo))
    try:
        rows = conn.execute(statement, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


class _Gates:
    def __init__(self) -> None:
        self.open = True

    def __call__(self) -> bool:
        return self.open


class _Manager:
    def __init__(self, repo: Path, result: dict[str, Any] | None = None) -> None:
        self.repo = repo
        self.result = result if result is not None else {"ok": True, "request_id": "req-nf03233-next"}
        self.launches: list[dict[str, Any]] = []

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        self.launches.append(kwargs)
        return dict(self.result)


@pytest.fixture(autouse=True)
def _fresh_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task_reconciler, "_PLANNED_RETURN_THREAD", None)


@pytest.fixture
def gates(monkeypatch: pytest.MonkeyPatch) -> _Gates:
    for name in (process_launcher.ALLOW_LAUNCH_ENV, process_launcher.ALLOW_WRITES_ENV):
        monkeypatch.delenv(name, raising=False)
    seam = _Gates()
    monkeypatch.setattr(process_launcher, "launch_gates_open", seam)
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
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
def triage_runs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    runs: list[str] = []

    def triage(repo_: Any, card_: Any, record: Any) -> tuple:
        runs.append("triage")
        return auto._unrunnable_triage("nf03233_test"), {"failing": []}

    monkeypatch.setattr(auto, "_base_triage", triage)
    return runs


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gates: _Gates, triage_runs: list[str]) -> Path:
    """A real canonical store holding one processing card, not yet planned."""
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    monkeypatch.delenv("AIWORKHUB_REPO_ROOT", raising=False)
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo))
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    monkeypatch.setenv("AIWORKHUB_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(auto, "_manager_accept_in_flight", lambda repo_, request_id, task_id: False)

    def resolve(card_: Any, *, task_id: str, authority_repo: Path, predecessor_request_id: str | None) -> tuple:
        evidence = (card_.get("terminal_review") or {}).get("evidence") or {}
        if predecessor_request_id != evidence.get("request_id"):
            return None, f"predecessor_request_id_stale:{predecessor_request_id}"
        return None, None

    monkeypatch.setattr(core, "_resolve_reject_review_predecessor", resolve)

    def fake_evidence(pid: Any, ticks: Any) -> process_identity.PidIdentityEvidence:
        if pid == _DEAD_PID:
            return process_identity.PidIdentityEvidence(
                verdict=process_identity.PidIdentityVerdict.MISMATCH, pid=pid, expected_start_ticks=1,
                observed_start_ticks=None, attempts=1, operation="test",
            )
        return _REAL_EVIDENCE(pid, ticks)

    monkeypatch.setattr(process_identity, "_pid_identity_evidence", fake_evidence)
    _insert_card(repo, _TASK)
    return repo


def _insert_card(repo: Path, task_id: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    card = {"task_id": task_id, "callback_required": True, "coordinator_provider": "claude", "claim_epoch": 1,
            "allowed_writes": ["src/x.py", "tests/test_x.py"], "required_outputs": ["src/x.py"],
            "validation": [_CMD], "validation_roles": ["reproduction"]}
    _sql(repo,
         "INSERT INTO tasks(task_id, runner, topic, status, worker_status, card_json,"
         " created_at, updated_at, claimed_by, origin_thread_id)"
         " VALUES (?, ?, 't', 'processing', 'processing', ?, ?, ?, ?, ?)",
         (task_id, _RUNNER, json.dumps(card), now, now, _RUNNER, f"thread-{task_id}"))


def _plan_evidence(repo: Path, task_id: str = _TASK, request_id: str = _REQ) -> dict[str, Any]:
    tail = "FAILED tests/test_x.py::test_a - AssertionError: assert 1 == 2\n1 failed in 1.0s\n"
    evidence: dict[str, Any] = {
        "request_id": request_id,
        "request_identity": {"request_id": request_id, "task_id": task_id},
        "validation": [{"declared_command": _CMD, "command": _CMD, "returncode": 1,
                        "stdout_tail": tail, "stderr_tail": ""}],
    }
    evidence.update(auto.plan(repo, {**_METADATA, "task_id": task_id}, "validation_failed",
                              "validation_failed:x", evidence))
    return evidence


def _seed(repo: Path, task_id: str = _TASK, request_id: str = _REQ) -> None:
    """Plan and write the terminal review of ``request_id`` (the finalizer's two steps)."""
    evidence = _plan_evidence(repo, task_id, request_id)
    assert evidence["validation_auto_rework"]["decision"] == auto.DECISION_AUTO_RETURN
    marked = task_engine.mark_terminal_review(repo, task_id, _RUNNER, "validation_failed", evidence=evidence)
    assert marked["ok"] is True, marked


@pytest.fixture
def planned(store: Path) -> Path:
    _seed(store)
    return store


def _event(task_id: str = _TASK, request_id: str = _REQ) -> dict[str, str]:
    return {"state": "validation_failed", "task_id": task_id, "request_id": request_id,
            "runner": "claude", "topic": "t"}


def _marker(repo: Path, task_id: str = _TASK) -> Path:
    return auto.planned_return_path(repo, task_id)


def _read(repo: Path, task_id: str = _TASK) -> dict[str, Any]:
    return json.loads(_marker(repo, task_id).read_text(encoding="utf-8"))


def _rewrite(repo: Path, task_id: str = _TASK, **changes: Any) -> None:
    data = {**_read(repo, task_id), **changes}
    _marker(repo, task_id).write_text(json.dumps(data), encoding="utf-8")


def _kill_owner(repo: Path, task_id: str = _TASK, **changes: Any) -> None:
    _rewrite(repo, task_id, owner_pid=_DEAD_PID, owner_pid_start_ticks=1, **changes)


def _join() -> None:
    thread = task_reconciler._PLANNED_RETURN_THREAD
    if thread is not None:
        thread.join(30)
        assert not thread.is_alive()


def test_plan_writes_one_marker_naming_this_process(planned: Path) -> None:
    pid = os.getpid()
    assert _read(planned) == {
        "schema_id": auto.PLANNED_RETURN_SCHEMA_ID, "task_id": _TASK, "request_id": _REQ,
        "runner": "claude", "topic": "t", "owner_pid": pid,
        "owner_pid_start_ticks": process_identity._pid_start_ticks(pid), "attempts": 0,
    }
    assert _marker(planned).parent == planned / auto.PLANNED_RETURN_ROOT
    assert auto.PLANNED_RETURN_ROOT.name == "planned_returns"
    assert sorted(p.name for p in _marker(planned).parent.iterdir()) == [_marker(planned).name]


def test_an_unwritable_marker_never_changes_the_plan(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    normal = _plan_evidence(store)
    _marker(store).unlink()

    def refuse(*args: Any, **kwargs: Any) -> Path:
        raise OSError("read-only")

    monkeypatch.setattr(auto, "_write_marker_atomic", refuse)
    degraded = _plan_evidence(store)

    assert set(degraded) == set(normal)
    assert degraded["validation_auto_rework"]["decision"] == normal["validation_auto_rework"]["decision"]
    assert degraded["manager_callback_deferred"] == normal["manager_callback_deferred"]
    assert not _marker(store).exists()


def test_a_non_executed_decision_writes_no_marker(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auto, "_decide", lambda *a, **k: auto._manager_record("held", 0))

    evidence = _plan_evidence(store)

    assert evidence["validation_auto_rework"]["decision"] == auto.DECISION_MANAGER
    assert not (store / auto.PLANNED_RETURN_ROOT).exists()


def test_dead_finalizer_is_carried_out_once_by_one_reconciler_pass(
    planned: Path, gates: _Gates, wakes: list[tuple], triage_runs: list[str]
) -> None:
    _kill_owner(planned)
    manager = _Manager(planned)

    first = task_reconciler._scan_planned_returns(manager)
    _join()

    assert first["state"] == "ok", first
    assert first["outcomes"] == [{"marker": _marker(planned).name, "state": "started", "reason": ""}]
    assert manager.launches == [_EXPECTED_LAUNCH]
    assert triage_runs == ["triage"]
    assert auto.executed_auto_return_state(planned, _TASK, _REQ) == "relaunched"
    assert not _marker(planned).exists()
    second = task_reconciler._scan_planned_returns(manager)
    assert second["state"] == "skipped" and second["reason"] == "no_work", second
    assert len(manager.launches) == 1 and triage_runs == ["triage"]
    assert wakes == []


@pytest.mark.parametrize("ticks", [None, ""])
def test_unknown_owner_is_never_run(planned: Path, ticks: Any) -> None:
    _rewrite(planned, owner_pid_start_ticks=ticks)
    manager = _Manager(planned)

    result = auto.drain_planned_return(manager, _marker(planned).name)

    assert result == {"state": "kept", "reason": "owner_unknown"}
    assert manager.launches == [] and _marker(planned).exists()


def test_alive_owner_is_never_run(planned: Path) -> None:
    manager = _Manager(planned)

    result = auto.drain_planned_return(manager, _marker(planned).name)

    assert result == {"state": "kept", "reason": "owner_alive"}
    assert manager.launches == [] and _marker(planned).exists()


def test_invalid_and_unreadable_markers_are_kept_and_reported(planned: Path) -> None:
    root = planned / auto.PLANNED_RETURN_ROOT
    (root / "garbage.json").write_text("{not json", encoding="utf-8")
    (root / "forged.json").write_text(json.dumps({**_read(planned), "request_id": ""}), encoding="utf-8")
    manager = _Manager(planned)

    garbage = auto.drain_planned_return(manager, "garbage.json")
    forged = auto.drain_planned_return(manager, "forged.json")

    assert garbage["state"] == "kept" and garbage["reason"].startswith("marker_unreadable")
    assert forged == {"state": "kept", "reason": "marker_invalid"}
    assert manager.launches == [] and (root / "garbage.json").exists() and (root / "forged.json").exists()


@pytest.mark.parametrize("outcome", ["relaunched", "refused", "owed", "rejected", "env_blocked", "skipped", "raised"])
def test_a_normal_after_finalize_leaves_no_marker(
    planned: Path, gates: _Gates, wakes: list[tuple], monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    manager = _Manager(planned)
    if outcome == "refused":
        manager.result = {"ok": False, "error": "admission_refused"}
    elif outcome == "owed":
        gates.open = False
    elif outcome in {"rejected", "env_blocked", "skipped"}:
        state = {"rejected": "rejected_to_pending", "env_blocked": "environment_blocked",
                 "skipped": "skipped_card_moved"}[outcome]
        monkeypatch.setattr(auto, "_execute", lambda m, e: {"state": state})
    elif outcome == "raised":
        def boom(m: Any, e: Any) -> Any:
            raise RuntimeError("boom")

        monkeypatch.setattr(auto, "_execute", boom)
    assert _marker(planned).exists()

    receipt = auto.after_finalize(manager, _event())

    assert receipt is not None
    assert not _marker(planned).exists(), receipt


def test_a_request_without_a_current_plan_also_settles_its_marker(planned: Path) -> None:
    other = _Manager(planned)

    assert auto.after_finalize(other, _event(request_id="req-unplanned")) is None
    assert _marker(planned).exists()
    _rewrite(planned, request_id="req-unplanned")
    assert auto.after_finalize(other, _event(request_id="req-unplanned")) is None
    assert not _marker(planned).exists()


def test_after_finalize_never_removes_the_marker_of_another_request(planned: Path) -> None:
    manager = _Manager(planned)
    before = _marker(planned).read_bytes()

    auto.after_finalize(manager, _event(request_id="req-nf03233-older"))

    assert _marker(planned).read_bytes() == before
    assert manager.launches == []


def _moved_on(card: Any) -> Any:
    return {**card, "worker_status": "processing", "status": "processing"}


def _newer_request(card: Any) -> Any:
    moved = copy.deepcopy(card)
    moved["terminal_review"]["evidence"]["request_id"] = "req-nf03233-newer"
    return moved


@pytest.mark.parametrize(
    ("change", "reason"),
    [(_moved_on, "card_moved"), (_newer_request, "no_current_plan"), (lambda card: None, "card_absent")],
)
def test_a_marker_whose_card_moved_on_is_dropped_without_a_return(
    planned: Path, monkeypatch: pytest.MonkeyPatch, change: Any, reason: str
) -> None:
    real_get = task_store.get_task
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: change(real_get(repo, task_id)))
    ran: list[Any] = []
    monkeypatch.setattr(auto, "after_finalize", lambda m, e: ran.append(e))
    _kill_owner(planned)
    manager = _Manager(planned)

    result = auto.drain_planned_return(manager, _marker(planned).name)

    assert result == {"state": "dropped", "reason": reason}
    assert ran == [] and manager.launches == [] and not _marker(planned).exists()


def test_a_marker_with_a_recorded_receipt_is_dropped_without_a_return(
    planned: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    auto._record_event(planned, _TASK, {"schema_id": auto.SCHEMA_ID, "request_id": _REQ, "state": "relaunched"})
    ran: list[Any] = []
    monkeypatch.setattr(auto, "after_finalize", lambda m, e: ran.append(e))
    _kill_owner(planned)

    result = auto.drain_planned_return(_Manager(planned), _marker(planned).name)

    assert result == {"state": "dropped", "reason": "receipt_recorded"}
    assert ran == [] and not _marker(planned).exists()


def test_three_dead_owners_in_a_row_end_with_one_failed_receipt_and_one_wake(
    planned: Path, wakes: list[tuple], monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[dict[str, str]] = []
    monkeypatch.setattr(auto, "after_finalize", lambda m, e: ran.append(dict(e)))  # dies: no settle
    manager = _Manager(planned)

    for attempt in (1, 2, 3):
        _kill_owner(planned)
        result = auto.drain_planned_return(manager, _marker(planned).name)
        assert result == {"state": "ran", "reason": ""}
        taken = _read(planned)
        assert taken["attempts"] == attempt and taken["owner_pid"] == os.getpid()
    assert ran == [_event()] * 3 and wakes == []

    _kill_owner(planned)
    final = auto.drain_planned_return(manager, _marker(planned).name)

    assert final == {"state": "failed", "reason": "attempts_exhausted"}
    assert len(ran) == 3
    assert wakes == [(_TASK, "validation_failed", _REQ)]
    assert auto.executed_auto_return_state(planned, _TASK, _REQ) == "failed"
    assert not _marker(planned).exists()


def test_a_second_planned_return_waits_while_base_triage_still_runs(
    planned: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _insert_card(planned, _OTHER_TASK)
    _seed(planned, _OTHER_TASK, "req-nf03233-b")
    entered, release = threading.Event(), threading.Event()
    ran: list[str] = []

    def slow_after_finalize(manager: Any, event: Any) -> None:
        ran.append(event["task_id"])
        entered.set()
        assert release.wait(30)  # the long base triage
        auto._settle_planned_return(Path(manager.repo), event["task_id"], event["request_id"])

    monkeypatch.setattr(auto, "after_finalize", slow_after_finalize)
    _kill_owner(planned)
    _kill_owner(planned, _OTHER_TASK)
    manager = _Manager(planned)

    first = task_reconciler._scan_planned_returns(manager)

    assert entered.wait(30)  # the pass returned although the run is still inside triage
    assert sorted(o["state"] for o in first["outcomes"]) == ["kept", "started"]
    assert {o["reason"] for o in first["outcomes"]} == {"", "drain_in_flight"}
    assert len(ran) == 1
    release.set()
    _join()
    entered.clear()
    task_reconciler._scan_planned_returns(manager)
    assert entered.wait(30)
    _join()

    assert sorted(ran) == sorted([_TASK, _OTHER_TASK])
    assert not list((planned / auto.PLANNED_RETURN_ROOT).glob("*.json"))


def test_a_pass_without_the_directory_reads_no_store_and_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("store read")

    monkeypatch.setattr(task_store, "get_task", forbidden)
    monkeypatch.setattr(task_store, "_connect", forbidden)

    result = task_reconciler._scan_planned_returns(_Manager(tmp_path))

    assert result["state"] == "skipped" and result["reason"] == "no_work", result
    assert sorted(p.name for p in tmp_path.iterdir()) == []


def test_the_shared_marker_helpers_serve_both_marker_kinds(tmp_path: Path) -> None:
    owed = {"schema_id": auto.OWED_RELAUNCH_SCHEMA_ID, "task_id": _TASK, "request_id": _REQ}
    auto._write_owed_marker(tmp_path, owed)
    auto._write_marker_atomic(auto.planned_return_path(tmp_path, _TASK), {"task_id": _TASK}, ".planned-")

    assert auto.owed_relaunch_candidates(tmp_path, limit=5)["markers"] == [auto.owed_relaunch_path(tmp_path, _TASK).name]
    assert auto.planned_return_candidates(tmp_path, limit=5)["markers"] == [auto.planned_return_path(tmp_path, _TASK).name]
    assert auto.PLANNED_RETURN_ROOT.parent == auto.OWED_RELAUNCH_ROOT.parent
