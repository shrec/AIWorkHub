"""NF-2026-02505: task detail never blocks on a cold PRAGMA quick_check.

Measured: on a cold ``_QUICK_CHECK_CACHE`` (reader restart, reload, inode
change) the first ``dashboard.build_task_detail`` spent 6.9 of 7.26 s in
``task_store.get_task -> _require_ready -> _cached_quick_check -> quick_check``.
Read-only readers now start the background scan and proceed on the schema
probe; writers still wait for the real scan and refuse a non-ok verdict, and a
background non-ok verdict is reported by the next ``storage_readiness``.
"""

from __future__ import annotations

import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import dashboard, task_store  # noqa: E402

TASK_ID = "NF02505-T1"
_SCAN_SECONDS = 5.0
_BACKGROUND_HOLD_SECONDS = 30.0
_NOT_OK = "row 1 missing from index nf02505"


@pytest.fixture(autouse=True)
def _clean_cache(monkeypatch: pytest.MonkeyPatch):
    # NF-2026-03394: these tests model a cold process with no shared verdict;
    # the cross-process stamp is covered by test_quick_check_shared_stamp_nf03394.
    monkeypatch.setattr(task_store, "_quick_check_stamp_path", lambda path: None)
    task_store.reset_storage_readiness_cache()
    yield
    _join_refreshes()
    task_store.reset_storage_readiness_cache()


def _join_refreshes(timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        with task_store._QUICK_CHECK_LOCK:
            threads = list(task_store._QUICK_CHECK_REFRESHING.values())
        if not threads:
            return
        assert time.monotonic() < deadline, "background quick_check did not finish"
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
            assert not thread.is_alive(), "background quick_check did not finish"


def _ready_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    readiness = task_store.storage_readiness(repo)
    assert readiness.ready, readiness.reason
    db = Path(readiness.canonical_db)
    now = "2026-12-06T00:00:00+00:00"
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, topic, card_json, created_at, updated_at) "
            "VALUES (?, 'docs', ?, ?, ?)",
            (TASK_ID, '{"task_id": "%s", "objective": "nf02505"}' % TASK_ID, now, now),
        )
        conn.commit()
    finally:
        conn.close()
    # Cold cache, exactly as after a reader restart.
    task_store.reset_storage_readiness_cache()
    return repo, db


class _SlowScan:
    """``quick_check`` stand-in. On the request (main) thread a scan sleeps
    ``main_delay`` (``_SCAN_SECONDS`` by default); a background scan is held
    until the test releases it (bounded), so it cannot finish mid-assertion."""

    def __init__(self, answer: str = "ok", main_delay: float = _SCAN_SECONDS) -> None:
        self.answer = answer
        self.main_delay = main_delay
        self.release = threading.Event()
        self.calls: list[threading.Thread] = []
        self._lock = threading.Lock()

    def __call__(self, path: Path) -> str:
        with self._lock:
            self.calls.append(threading.current_thread())
        if threading.current_thread() is threading.main_thread():
            time.sleep(self.main_delay)
        else:
            self.release.wait(_BACKGROUND_HOLD_SECONDS)
        return self.answer


def _refreshing() -> list[threading.Thread]:
    with task_store._QUICK_CHECK_LOCK:
        return list(task_store._QUICK_CHECK_REFRESHING.values())


def _read_only_get_task(repo: Path) -> dict | None:
    with task_store.read_only_readiness():
        return task_store.get_task(repo, TASK_ID)


def test_cold_task_detail_returns_fast_and_schedules_background_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _db = _ready_repo(tmp_path)
    scan = _SlowScan()
    monkeypatch.setattr(task_store, "quick_check", scan)
    try:
        # First read on the cold identity: task_store.get_task, read-only scope.
        card = _read_only_get_task(repo)

        assert threading.main_thread() not in scan.calls, "the read path ran quick_check"
        assert card is not None and card["task_id"] == TASK_ID
        (background,) = _refreshing()
        assert background.name == "aiworkhub-quick-check-refresh"
        # Structural, not wall-clock (a loaded host made a 1 s bound flaky):
        # the scan is still held, so get_task returned without waiting on it.
        assert background.is_alive() and not scan.release.is_set()
        # The unverified verdict is never memoized, so a writer cannot reuse it.
        assert not task_store._READINESS_MEMO

        # The dashboard task detail on the same still-cold identity (scan in
        # flight): each task-store read it makes (readiness, card, events)
        # proceeds without the scan, and single-flight keeps one scan.
        provider = dashboard.DashboardProvider(repo_root=repo)
        # The machine-global process ledger is not part of this contract and
        # its read time depends on the host.
        monkeypatch.setattr(
            provider,
            "get_agent_processes",
            lambda: {"ok": True, "processes": [], "total_requests": 0},
        )
        detail = dashboard.build_task_detail(TASK_ID, provider=provider)

        assert threading.main_thread() not in scan.calls, "task detail ran quick_check"
        assert background.is_alive(), "task detail waited for the background scan"
        assert detail is not None and detail["task"]["task_id"] == TASK_ID
        assert _refreshing() == [background]
    finally:
        scan.release.set()
    _join_refreshes()
    with task_store._QUICK_CHECK_LOCK:
        verdicts = [verdict for _stored, verdict in task_store._QUICK_CHECK_CACHE.values()]
    assert verdicts == ["ok"], "the background ok verdict is cached"
    assert len(scan.calls) == 1


def test_writer_on_cold_cache_waits_for_quick_check_and_refuses_non_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, db = _ready_repo(tmp_path)
    scan = _SlowScan(answer=_NOT_OK, main_delay=0.3)
    monkeypatch.setattr(task_store, "quick_check", scan)
    try:
        # A read-only read leaves the identity cold with a background scan running.
        assert _read_only_get_task(repo) is not None
        assert threading.main_thread() not in scan.calls
        assert len(_refreshing()) == 1

        started = time.monotonic()
        with pytest.raises(task_store.StorageNotReadyError, match="quick_check_failed"):
            task_store.archive_task(repo, TASK_ID, reason="nf02505")
        elapsed = time.monotonic() - started
    finally:
        scan.release.set()

    assert threading.main_thread() in scan.calls, "the writer must run the real scan"
    assert elapsed >= scan.main_delay, "the writer must wait for quick_check"
    conn = sqlite3.connect(db)
    try:
        (archived_at,) = conn.execute(
            "SELECT COALESCE(archived_at, '') FROM tasks WHERE task_id=?", (TASK_ID,)
        ).fetchone()
    finally:
        conn.close()
    assert archived_at == "", "a refused writer must not touch the row"


def test_background_non_ok_after_fast_read_is_reported_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _db = _ready_repo(tmp_path)
    scan = _SlowScan(answer=_NOT_OK, main_delay=0.0)
    monkeypatch.setattr(task_store, "quick_check", scan)

    try:
        with task_store.read_only_readiness():
            fast = task_store.storage_readiness(repo)
        assert fast.ready, fast.reason
        assert threading.main_thread() not in scan.calls
        assert len(_refreshing()) == 1
    finally:
        scan.release.set()
    _join_refreshes()
    with task_store._QUICK_CHECK_LOCK:
        assert not task_store._QUICK_CHECK_CACHE, "a non-ok verdict is never cached as ok"
    assert not task_store._READINESS_MEMO

    readiness = task_store.storage_readiness(repo)
    assert not readiness.ready
    assert readiness.reason == f"quick_check_failed:{_NOT_OK}"

    # Read-only readers fail closed too once a scan of this identity failed.
    with task_store.read_only_readiness():
        readonly = task_store.storage_readiness(repo)
    assert not readonly.ready
    assert readonly.reason.startswith("quick_check_failed:")
    with pytest.raises(task_store.StorageNotReadyError, match="quick_check_failed"):
        _read_only_get_task(repo)
    assert not _refreshing(), "a known-bad identity is scanned synchronously"
