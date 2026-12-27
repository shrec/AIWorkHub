"""A busy lock in the reconcile phase defers only that phase (NF-2026-03265).

Measured: ``run_scan`` called ``mgr.reconcile()`` without a handler, so an
``AdvisoryLockTimeout`` there dropped every later phase and the loop recorded a
failed scan. The timeout now defers the one phase, with the lock and its
holder named; the append lock and the request lock name themselves too.
"""

from __future__ import annotations

import hashlib
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, process_event_ledger, process_launcher  # noqa: E402
from aiworkhub import process_launcher_ext22  # noqa: E402
from aiworkhub import task_reconciler as tr  # noqa: E402
from aiworkhub.platform_io import AdvisoryLockTimeout, record_lock_holder  # noqa: E402

LATER_PHASES = [
    "review_recovery",
    "transient_retry_relaunch",
    "owed_relaunch_drain",
    "planned_return_drain",
    "operational_retry_relaunch",
    "orphan_claim_release",
    "sdlc_sync",
]


class _Mgr:
    def __init__(self, repo: Path, exc: BaseException | None) -> None:
        self.repo = repo
        self._exc = exc

    def reconcile(self, *, include_gc: bool = True) -> dict:
        if self._exc is not None:
            raise self._exc
        return {"finalized": 2, "watched": 1, "gc_cleaned": 0}


def _patch_phases(monkeypatch):
    def _wrap(value):
        return lambda *_a, **_k: value

    monkeypatch.setattr(core, "_prune_stale_callbacks", _wrap({"state": "ok"}))
    monkeypatch.setattr(core, "_schedule_task_hygiene", _wrap({"state": "ok"}))
    monkeypatch.setattr(tr, "_audit_review_chains", _wrap({"state": "ok"}))
    for name in (
        "_scan_review_ready_recovery",
        "_scan_wave_goal_bindings",
        "_scan_wave_completion",
        "_scan_transient_retry_relaunch",
        "_scan_owed_relaunches",
        "_scan_planned_returns",
        "_scan_operational_retry_relaunch",
        "_scan_orphan_claims",
    ):
        monkeypatch.setattr(tr, name, _wrap({}))
    monkeypatch.setattr(
        tr.repository_state,
        "inspect_repository",
        lambda _root: SimpleNamespace(manifest=SimpleNamespace(repo_id="repo_x")),
    )
    monkeypatch.setattr(tr.sdlc_sync, "sync_once", _wrap({"state": "ok"}))


def test_lock_timeout_defers_only_the_reconcile_phase(monkeypatch, tmp_path):
    _patch_phases(monkeypatch)
    lock = AdvisoryLockTimeout("posix_advisory_lock_timeout holder=7:x", errno=11)
    seen: list[str] = []
    result = tr.run_scan(_Mgr(tmp_path, lock), include_gc=True, on_phase=seen.append)
    assert result["ok"] is True
    assert 0 < len(result["reconcile_deferred"]) <= 300
    assert "holder=7:x" in result["reconcile_deferred"]
    assert (result["finalized"], result["watched"], result["gc_cleaned"]) == (0, 0, 0)
    for phase in LATER_PHASES:
        assert phase in seen


def test_deferral_text_is_bounded(monkeypatch, tmp_path):
    _patch_phases(monkeypatch)
    result = tr.run_scan(_Mgr(tmp_path, AdvisoryLockTimeout("x" * 5000)), include_gc=False)
    assert 0 < len(result["reconcile_deferred"]) <= 300


def test_successful_reconcile_carries_an_empty_deferral(monkeypatch, tmp_path):
    _patch_phases(monkeypatch)
    result = tr.run_scan(_Mgr(tmp_path, None), include_gc=False)
    assert result["reconcile_deferred"] == ""
    assert result["finalized"] == 2


def test_other_exceptions_still_fail_the_scan(monkeypatch, tmp_path):
    _patch_phases(monkeypatch)
    with pytest.raises(RuntimeError):
        tr.run_scan(_Mgr(tmp_path, RuntimeError("boom")), include_gc=False)


class _NoWaitEvent(threading.Event):
    def wait(self, timeout=None):  # noqa: D401
        return self.is_set()


def _service(tmp_path, monkeypatch):
    svc = tr.ReconcilerService.__new__(tr.ReconcilerService)
    svc.repo = tmp_path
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


def test_loop_status_tracks_the_deferral_streak(monkeypatch, tmp_path):
    svc = _service(tmp_path, monkeypatch)
    outcomes = iter(["busy one", "busy two", ""])

    def _scan(_mgr=None, *, repo=None, include_gc=True, on_phase=None):
        return {
            "ok": True,
            "scanned_at": "2026-12-27T00:00:00Z",
            "phase_durations_ms": {},
            "reconcile_deferred": next(outcomes),
        }

    monkeypatch.setattr(tr, "run_scan", _scan)
    expected = [("busy one", 1), ("busy two", 2), ("", 0)]
    for text, streak in expected:
        svc._owner_scan_loop(max_iterations=1)
        status = tr.read_status(tmp_path)
        assert status["last_error"] == ""
        assert status["reconcile_deferred"] == text
        assert status["reconcile_deferred_streak"] == streak
        completed = status["last_completed_scan"]
        assert completed["reconcile_deferred"] == text
        assert completed["reconcile_deferred_streak"] == streak


def test_append_lock_timeout_names_the_lock_and_the_holder(monkeypatch, tmp_path):
    path = tmp_path / "process.jsonl"
    lock_path = Path(f"{path}.append.lock")

    def _busy(_fd, *, blocking):
        raise AdvisoryLockTimeout("posix_advisory_lock_timeout", errno=11)

    monkeypatch.setattr(process_event_ledger, "lock_fd", _busy)
    with pytest.raises(AdvisoryLockTimeout) as unknown:
        with process_event_ledger._append_lock(path):
            pass
    assert "process_event_append_lock" in str(unknown.value)
    assert "process.jsonl.append.lock" in str(unknown.value)
    assert "holder=unknown" in str(unknown.value)
    assert unknown.value.errno == 11

    record_lock_holder(lock_path, caller_function="test_holder")
    with pytest.raises(AdvisoryLockTimeout) as known:
        with process_event_ledger._append_lock(path):
            pass
    assert "holder=unknown" not in str(known.value)
    assert "holder=" in str(known.value)


def test_uncontended_append_leaves_no_holder_file(tmp_path):
    path = tmp_path / "process.jsonl"
    process_event_ledger.append_event(path, {"request_id": "r1", "state": "running"})
    assert path.exists()
    assert not list(tmp_path.glob("*.holder.json"))


def test_request_lock_timeout_names_its_lock_and_the_holder(monkeypatch, tmp_path):
    fake = SimpleNamespace(process_dir=tmp_path)
    identity = hashlib.sha256(b"req-1").hexdigest()
    lock_path = tmp_path / ".request-locks" / f"{identity}.lock"

    def _busy(_fd, *, blocking):
        raise AdvisoryLockTimeout("windows_advisory_lock_timeout", errno=36)

    monkeypatch.setattr(process_launcher, "lock_fd", _busy)
    with pytest.raises(AdvisoryLockTimeout) as unknown:
        with process_launcher.ProcessManager._request_lock(fake, "req-1"):
            pass
    assert "process_request_lock" in str(unknown.value)
    assert f"{identity}.lock" in str(unknown.value)
    assert "holder=unknown" in str(unknown.value)
    assert unknown.value.errno == 36

    record_lock_holder(lock_path, caller_function="test_holder")
    with pytest.raises(AdvisoryLockTimeout) as known:
        with process_launcher.ProcessManager._request_lock(fake, "req-1"):
            pass
    assert "holder=unknown" not in str(known.value)


def test_request_lock_records_its_holder_only_while_held(tmp_path):
    fake = SimpleNamespace(process_dir=tmp_path)
    identity = hashlib.sha256(b"req-2").hexdigest()
    sidecar = tmp_path / ".request-locks" / f"{identity}.lock.holder.json"
    with process_launcher.ProcessManager._request_lock(fake, "req-2"):
        assert sidecar.exists()
    assert not sidecar.exists()


def test_helper_preserves_the_underlying_errno():
    exc = process_launcher_ext22.request_lock_timeout(
        AdvisoryLockTimeout("late", errno=11), "some/where.lock"
    )
    assert exc.errno == 11
    assert "where.lock" in str(exc)
