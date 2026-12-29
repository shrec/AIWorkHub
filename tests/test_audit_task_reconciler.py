"""Audit of src/aiworkhub/task_reconciler.py (AUDIT_TASK_RECONCILER_20261229).

Every ``xfail`` below is strict and names the exact exception it expects. It
asserts the CORRECT behaviour through a function production calls, and has a
plain passing control with the same setup and a neighbouring input that already
works. No test starts a provider process: managers are stubs and every scan
phase that would touch a database, git or a process is replaced.

Production callers used in the reasons:
  * ``server.py:12110`` calls ``task_reconciler.ensure_started(root)`` once at
    server start; nothing restarts a dead ``_loop`` thread afterwards.
  * ``reconciler_health`` is the reader every manager chat, dashboard and repo
    policy gate asks whether finished work is still being finalized.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import task_reconciler as tr  # noqa: E402


class _NoWaitEvent(threading.Event):
    def wait(self, timeout=None):  # noqa: D401
        return self.is_set()


def _service(repo: Path, monkeypatch) -> tr.ReconcilerService:
    """A service without a ProcessManager, built the way the existing suites do."""
    svc = tr.ReconcilerService.__new__(tr.ReconcilerService)
    svc.repo = repo
    svc.scan_interval_seconds = tr.MIN_SCAN_INTERVAL_SECONDS
    svc._manager = None
    svc._stop_event = _NoWaitEvent()
    svc._thread = None
    svc._state_lock = threading.Lock()
    svc._last_scan = {}
    svc._last_error = ""
    svc._pass_index = 0
    svc._authority_identity = {}
    svc._memory_reader = lambda: 100
    monkeypatch.setattr(svc, "_superseded_reason", lambda: "")
    return svc


# --------------------------------------------------------------------------
# 1. HIGH: an unencodable character in a scan error kills the loop thread.
# --------------------------------------------------------------------------


def _scan_failing_with(svc: tr.ReconcilerService, message: str):
    def _scan(*_a, **_k):
        svc._stop_event.set()  # one pass, then the loop ends cleanly
        raise RuntimeError(message)

    return _scan


@pytest.mark.xfail(
    strict=True,
    raises=UnicodeEncodeError,
    reason=(
        "AUDIT high src/aiworkhub/task_reconciler.py:414 write_status encodes "
        "json.dumps(ensure_ascii=False) and only catches OSError, so a scan error "
        "whose text holds a lone surrogate (an undecodable file name in an "
        "OSError message) makes the completed-scan write at 2323-2336 raise "
        "UnicodeEncodeError; _loop (2105-2155) catches only the two lock "
        "exceptions, the daemon thread started by server.py ensure_started "
        "dies, no record says so, and exited workers are never finished again"
    ),
)
def test_scan_error_with_a_lone_surrogate_must_not_kill_the_loop(tmp_path, monkeypatch):
    svc = _service(tmp_path, monkeypatch)
    monkeypatch.setattr(tr, "run_scan", _scan_failing_with(svc, "worktree \udcff unreadable"))
    svc._loop()
    record = tr.read_status(tmp_path)
    assert record["scan_in_progress"] is False
    assert "unreadable" in record["last_error"]


def test_scan_error_with_a_plain_non_ascii_character_is_recorded(tmp_path, monkeypatch):
    svc = _service(tmp_path, monkeypatch)
    monkeypatch.setattr(tr, "run_scan", _scan_failing_with(svc, "worktree \u00e9 unreadable"))
    svc._loop()
    record = tr.read_status(tmp_path)
    assert record["scan_in_progress"] is False
    assert "unreadable" in record["last_error"]


# --------------------------------------------------------------------------
# 2. MEDIUM: an OSError while creating the lock directory kills the loop.
# --------------------------------------------------------------------------


def _loop_for_three_waits(svc: tr.ReconcilerService, monkeypatch) -> None:
    waits: list[float] = []

    def _wait(seconds):
        waits.append(seconds)
        if len(waits) >= 3:
            svc._stop_event.set()
        return svc._stop_event.is_set()

    monkeypatch.setattr(svc._stop_event, "wait", _wait)
    svc._loop()


@pytest.mark.xfail(
    strict=True,
    raises=FileExistsError,
    reason=(
        "AUDIT medium src/aiworkhub/task_reconciler.py:265 single_instance_lock "
        "calls lock_path.parent.mkdir(exist_ok=True) outside any handler, so a "
        "locks path that is a file (or a read-only runtime directory) raises a "
        "raw OSError instead of ReconcilerLockUnsafe; _loop (2111-2150) does not "
        "catch it, the thread started once by server.py ensure_started dies "
        "silently and the repository has no reconciler until the server restarts"
    ),
)
def test_a_lock_directory_that_is_a_file_is_an_unsafe_authority_not_a_dead_loop(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    lock_dir = repo / tr.LOCK_REL_PATH.parent
    lock_dir.parent.mkdir(parents=True)
    lock_dir.write_text("not a directory", encoding="utf-8")
    svc = _service(repo, monkeypatch)
    _loop_for_three_waits(svc, monkeypatch)
    assert svc._authority_state == "acquisition_failed"
    assert "reconciler_lock_unsafe" in svc._last_acquisition_error


def test_a_lock_path_that_is_a_directory_is_an_unsafe_authority(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / tr.LOCK_REL_PATH).mkdir(parents=True)
    svc = _service(repo, monkeypatch)
    _loop_for_three_waits(svc, monkeypatch)
    assert svc._authority_state == "acquisition_failed"
    assert "reconciler_lock_unsafe" in svc._last_acquisition_error


# --------------------------------------------------------------------------
# 3. MEDIUM: the scan's review phase blocks behind the drain thread's pass.
# --------------------------------------------------------------------------


def _review_phase_returns_within(monkeypatch, *, lock_held: bool, seconds: float) -> bool:
    monkeypatch.setattr(tr, "_last_review_recovery_monotonic", 0.0)
    monkeypatch.setattr(tr.review_orchestrator, "canonical_review_db", lambda _m: None)
    manager = SimpleNamespace(repo=Path("."))
    acquired = threading.Event()
    release = threading.Event()

    def _holder() -> None:
        with tr._REVIEW_RECOVERY_LOCK:
            acquired.set()
            release.wait(30)

    holder = threading.Thread(target=_holder, daemon=True)
    done = threading.Event()
    scanner = threading.Thread(
        target=lambda: (tr._scan_review_ready_recovery(manager), done.set()), daemon=True
    )
    try:
        if lock_held:
            holder.start()
            assert acquired.wait(5)
        scanner.start()
        return done.wait(seconds)
    finally:
        release.set()
        if lock_held:
            holder.join(5)
        scanner.join(5)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/task_reconciler.py:992-996 the scan's "
        "review_recovery phase (called at 634) takes _REVIEW_RECOVERY_LOCK with "
        "a blocking with-statement while the review-drain thread (2157-2164) "
        "already runs the same pass, so one 143 s recovery holds back "
        "transient_retry_relaunch, orphan_claim_release, post_land_suite and "
        "sdlc_sync of every scan, and the pass then repeats right after"
    ),
)
def test_review_phase_does_not_wait_for_a_pass_already_in_flight(monkeypatch):
    assert _review_phase_returns_within(monkeypatch, lock_held=True, seconds=2.0), (
        "scan thread blocked behind the drain thread's recovery pass"
    )


def test_review_phase_returns_at_once_when_no_pass_is_in_flight(monkeypatch):
    assert _review_phase_returns_within(monkeypatch, lock_held=False, seconds=2.0)


# --------------------------------------------------------------------------
# 4. MEDIUM: the in-progress record erases the previous scan's error.
# --------------------------------------------------------------------------


def _health_seen_during_second_scan(tmp_path, monkeypatch, first_error: str) -> dict:
    """What ``reconciler_health`` answers to another process while scan 2 runs."""
    svc = _service(tmp_path, monkeypatch)
    seen: list[dict] = []

    def _first(*_a, **_k):
        if first_error:
            raise RuntimeError(first_error)
        return {"ok": True, "scanned_at": "t1"}

    def _second(*_a, **_k):
        seen.append(tr.reconciler_health(tmp_path))
        return {"ok": True, "scanned_at": "t2"}

    with tr.single_instance_lock(tmp_path / tr.LOCK_REL_PATH):
        monkeypatch.setattr(tr, "run_scan", _first)
        svc._owner_scan_loop(max_iterations=1)
        monkeypatch.setattr(tr, "run_scan", _second)
        svc._owner_scan_loop(max_iterations=1)
    (health,) = seen
    return health


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/task_reconciler.py:2251 the in-progress "
        "record is written with last_error '' (and no reconcile_deferred_streak) "
        "so for the whole next scan (181 s of every 211 s measured) "
        "reconciler_health (2458) in any other process reports ok:true although "
        "the previous scan failed; a loop failing every scan looks healthy to "
        "the manager that asks"
    ),
)
def test_in_progress_record_keeps_the_failure_of_the_previous_scan(tmp_path, monkeypatch):
    health = _health_seen_during_second_scan(tmp_path, monkeypatch, "registry locked")
    assert health["durable_last_scan"]["scan_in_progress"] is True
    assert health["ok"] is False
    assert "registry locked" in health["last_error"]


def test_in_progress_record_after_a_good_scan_is_healthy(tmp_path, monkeypatch):
    health = _health_seen_during_second_scan(tmp_path, monkeypatch, "")
    assert health["durable_last_scan"]["scan_in_progress"] is True
    assert health["durable_authority_live"] is True
    assert health["ok"] is True


# --------------------------------------------------------------------------
# 5. MEDIUM: in-process health is ok although the scan is hours old.
# --------------------------------------------------------------------------


def _health_with_registered_service(tmp_path, monkeypatch, scan_started_ago: float) -> dict:
    svc = _service(tmp_path, monkeypatch)
    park = threading.Event()
    thread = threading.Thread(target=park.wait, args=(60,), daemon=True)
    thread.start()
    svc._thread = thread
    svc._authority_state = "active_owner"
    monkeypatch.setitem(tr._SERVICES, str(tmp_path.resolve()), svc)
    try:
        with tr.single_instance_lock(tmp_path / tr.LOCK_REL_PATH):
            tr.write_status(tmp_path, {
                **tr._process_identity(),
                "authority_state": "active_owner",
                "acquisition_state": "held",
                "scan_in_progress": True,
                "scan_started_epoch": time.time() - scan_started_ago,
                "scan_finished_epoch": None,
                "scan_interval_seconds": 30.0,
                "last_error": "",
            })
            return tr.reconciler_health(tmp_path)
    finally:
        park.set()
        thread.join(5)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/task_reconciler.py:2513 reconciler_health "
        "returns {**service.health(), **durable}; health() derives ok only from "
        "thread liveness and last_error, so a scan hung in one phase for an hour "
        "(durable_scan_stale true) still answers ok:true to the manager gate, "
        "repo_policy and the dashboard, and nobody learns finalization stopped"
    ),
)
def test_registered_service_with_an_hour_old_scan_is_not_ok(tmp_path, monkeypatch):
    health = _health_with_registered_service(tmp_path, monkeypatch, scan_started_ago=3600.0)
    assert health["running"] is True
    assert health["durable_scan_stale"] is True
    assert health["ok"] is False


def test_registered_service_with_a_fresh_scan_is_ok(tmp_path, monkeypatch):
    health = _health_with_registered_service(tmp_path, monkeypatch, scan_started_ago=5.0)
    assert health["running"] is True
    assert health["durable_scan_stale"] is False
    assert health["durable_authority_live"] is True
    assert health["ok"] is True


# --------------------------------------------------------------------------
# 6. LOW, repeated work: finished deferral episodes are re-read every scan.
# --------------------------------------------------------------------------


def _deferral_store(tmp_path: Path, monkeypatch, closed: int) -> Path:
    db = tmp_path / "tasks.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE task_events (event_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "task_id TEXT, event TEXT, runner TEXT, payload_json TEXT, created_at TEXT)"
    )

    def _event(task_id: str, state: str) -> None:
        conn.execute(
            "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) "
            "VALUES (?,?,?,?,?)",
            (task_id, tr.OPERATIONAL_RETRY_EVENT, tr.OPERATIONAL_RETRY_ACTOR,
             json.dumps({"state": state, "retry_of": "req"}), "2026-12-29T00:00:00+00:00"),
        )

    for index in range(closed):
        _event(f"CLOSED_{index:02d}", "launch_deferred")
        _event(f"CLOSED_{index:02d}", "relaunched")  # the episode ended
    _event("OPEN_1", "launch_deferred")
    conn.commit()
    conn.close()
    monkeypatch.setattr(tr.task_store, "_require_ready", lambda _repo: (None, db))
    monkeypatch.setattr(tr.task_store, "_connect", lambda path, readonly=False: sqlite3.connect(path))
    return db


def _cards_read_by_one_resume_pass(tmp_path: Path, monkeypatch) -> list[str]:
    inspected: list[str] = []

    def _pending_unclaimed(_mgr, task_id: str) -> bool:
        inspected.append(task_id)
        return False

    monkeypatch.setattr(tr, "_pending_unclaimed", _pending_unclaimed)
    tr._resume_deferred_launches(SimpleNamespace(repo=tmp_path), capacity=4)
    return inspected


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/task_reconciler.py:1739-1746 _deferred_launch_task_ids "
        "lists every task that EVER had a launch_deferred event, including episodes "
        "that ended relaunched, so _resume_deferred_launches (1767-1776, called by "
        "operational_retry_relaunch every scan) reads up to 256 finished cards per "
        "idle scan for ever: 10 finished episodes cost 10 extra card reads, 0 needed"
    ),
)
def test_resume_pass_reads_only_cards_whose_episode_is_still_open(tmp_path, monkeypatch):
    _deferral_store(tmp_path, monkeypatch, closed=10)
    assert _cards_read_by_one_resume_pass(tmp_path, monkeypatch) == ["OPEN_1"]


def test_resume_pass_reads_the_card_of_an_open_episode(tmp_path, monkeypatch):
    _deferral_store(tmp_path, monkeypatch, closed=0)
    assert _cards_read_by_one_resume_pass(tmp_path, monkeypatch) == ["OPEN_1"]


# --------------------------------------------------------------------------
# Passing tests for the idle scan: what one pass reads and starts.
# --------------------------------------------------------------------------

_EXPECTED_PHASES = [
    "reconcile", "callback_prune", "task_hygiene", "review_chain_audit",
    "review_recovery", "wave_goal_bindings", "wave_completion",
    "transient_retry_relaunch", "owed_relaunch_drain", "planned_return_drain",
    "post_land_suite", "operational_retry_relaunch", "orphan_claim_release",
    "sdlc_sync",
]


def _stub_every_phase(monkeypatch, calls: dict[str, int]) -> None:
    def _counting(name: str, value):
        def _fn(*_a, **_k):
            calls[name] = calls.get(name, 0) + 1
            return value

        return _fn

    monkeypatch.setattr(tr.core, "_prune_stale_callbacks", _counting("callback_prune", {"state": "ok"}))
    monkeypatch.setattr(tr.core, "_schedule_task_hygiene", _counting("task_hygiene", {"state": "ok"}))
    monkeypatch.setattr(tr, "_audit_review_chains", _counting("review_chain_audit", {"state": "ok"}))
    for name in (
        "_scan_review_ready_recovery", "_scan_wave_goal_bindings", "_scan_wave_completion",
        "_scan_transient_retry_relaunch", "_scan_owed_relaunches", "_scan_planned_returns",
        "_scan_post_land_suite", "_scan_operational_retry_relaunch", "_scan_orphan_claims",
    ):
        monkeypatch.setattr(tr, name, _counting(name, {}))
    inspect = _counting("inspect_repository", SimpleNamespace(manifest=SimpleNamespace(repo_id="repo_x")))
    monkeypatch.setattr(tr.repository_state, "inspect_repository", inspect)
    monkeypatch.setattr(tr.sdlc_sync, "sync_once", _counting("sync_once", {"state": "ok"}))


def test_idle_scan_runs_each_phase_once_and_starts_no_worker(tmp_path, monkeypatch):
    calls: dict[str, int] = {}
    _stub_every_phase(monkeypatch, calls)

    def _reconcile(*, include_gc=True):
        calls["reconcile"] = calls.get("reconcile", 0) + 1
        return {"finalized": 0, "watched": 0, "gc_cleaned": 0}

    launched: list[str] = []
    manager = SimpleNamespace(
        repo=tmp_path,
        reconcile=_reconcile,
        launch=lambda **kw: launched.append("launch"),
        launch_quality_reviewer=lambda **kw: launched.append("reviewer"),
    )
    phases: list[str] = []
    result = tr.run_scan(manager, include_gc=True, on_phase=phases.append)
    assert phases == _EXPECTED_PHASES
    assert set(result["phase_durations_ms"]) == set(_EXPECTED_PHASES)
    assert launched == []
    assert all(count == 1 for count in calls.values())
    assert calls["inspect_repository"] == 1 and calls["sync_once"] == 1


def test_idle_scan_without_gc_skips_exactly_the_three_housekeeping_phases(tmp_path, monkeypatch):
    calls: dict[str, int] = {}
    _stub_every_phase(monkeypatch, calls)
    manager = SimpleNamespace(
        repo=tmp_path, reconcile=lambda *, include_gc=True: {"finalized": 0, "watched": 0},
    )
    phases: list[str] = []
    tr.run_scan(manager, include_gc=False, on_phase=phases.append)
    assert phases == [p for p in _EXPECTED_PHASES if p not in {
        "callback_prune", "task_hygiene", "review_chain_audit"}]


def test_idle_scan_rewrites_the_status_file_once_per_phase(tmp_path, monkeypatch):
    calls: dict[str, int] = {}
    _stub_every_phase(monkeypatch, calls)
    manager = SimpleNamespace(
        repo=tmp_path, reconcile=lambda *, include_gc=True: {"finalized": 0, "watched": 0},
    )
    svc = _service(tmp_path, monkeypatch)
    svc._manager = manager
    real_write = tr.write_status
    writes: list[str] = []

    def _spy(repo, payload):
        writes.append(str(payload.get("scan_phase") or ""))
        real_write(repo, payload)

    monkeypatch.setattr(tr, "write_status", _spy)
    svc._owner_scan_loop(max_iterations=1)
    phase_writes = [name for name in writes if name]
    assert phase_writes == _EXPECTED_PHASES
    # one announce, one write per phase, one completion record
    assert len(writes) == len(_EXPECTED_PHASES) + 2
    assert tr.read_status(tmp_path)["scan_in_progress"] is False
