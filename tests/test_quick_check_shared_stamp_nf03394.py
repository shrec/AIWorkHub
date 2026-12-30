"""NF-2026-03394: processes share the ok verdict of the task database scan.

Measured: the first task call of every new process ran PRAGMA quick_check over
the whole 1.13 GB database (1.4-2.7 s warm, 26-29 s cold with several
processes reading a busy disk), because the verdict lived only in process
memory. A small stamp under ``.aiworkhub/runtime`` now lets a new process
serve a recent ok verdict at once and re-scan in the background; every other
case (missing, malformed, mismatched, future, stale, pre-boot) scans in the
foreground exactly as before, and a scan that is not ok deletes the stamp.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import task_store  # noqa: E402

_HOLD_SECONDS = 30.0


@pytest.fixture(autouse=True)
def _clean_cache():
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


class _Scan:
    """``quick_check`` stand-in: records the calling thread; a background scan
    is held until released (bounded) so it cannot finish mid-assertion."""

    def __init__(self, answer: str = "ok") -> None:
        self.answer = answer
        self.release = threading.Event()
        self.calls: list[threading.Thread] = []

    def __call__(self, path: Path) -> str:
        self.calls.append(threading.current_thread())
        if threading.current_thread() is not threading.main_thread():
            self.release.wait(_HOLD_SECONDS)
        return self.answer

    @property
    def foreground(self) -> bool:
        return threading.main_thread() in self.calls


def _stamp_path(repo: Path) -> Path:
    return repo / ".aiworkhub" / "runtime" / task_store._QUICK_CHECK_STAMP_NAME


def _ready_repo_with_stamp(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    task_store.reset_storage_readiness_cache()
    readiness = task_store.storage_readiness(repo)
    assert readiness.ready, readiness.reason
    _join_refreshes()
    stamp = _stamp_path(repo)
    assert stamp.is_file(), "an ok scan must leave a stamp"
    # A cold process: no verdict in memory, the stamp is the only evidence.
    task_store.reset_storage_readiness_cache()
    return repo, stamp


def _edit_stamp(stamp: Path, **changes: Any) -> None:
    data = json.loads(stamp.read_text(encoding="utf-8"))
    data.update(changes)
    stamp.write_text(json.dumps(data), encoding="utf-8")


def test_stamp_has_identity_and_time(tmp_path: Path) -> None:
    repo, stamp = _ready_repo_with_stamp(tmp_path)
    data = json.loads(stamp.read_text(encoding="utf-8"))
    db = Path(task_store.storage_readiness(repo).canonical_db)
    info = db.stat()
    assert data["path"] == str(db)
    assert (data["st_dev"], data["st_ino"]) == (info.st_dev, info.st_ino)
    assert time.time() - 300 < data["scanned_at"] <= time.time()


def test_valid_stamp_serves_ok_without_foreground_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _stamp = _ready_repo_with_stamp(tmp_path)
    scan = _Scan()
    monkeypatch.setattr(task_store, "quick_check", scan)
    try:
        readiness = task_store.storage_readiness(repo)

        assert readiness.ready, readiness.reason
        assert not scan.foreground, "the first call ran quick_check in the foreground"
        with task_store._QUICK_CHECK_LOCK:
            (background,) = task_store._QUICK_CHECK_REFRESHING.values()
        assert background.name == "aiworkhub-quick-check-refresh"
        assert background.is_alive() and not scan.release.is_set()
        # A second call while the re-scan is in flight is single-flight too.
        assert task_store.storage_readiness(repo).ready
        assert not scan.foreground
    finally:
        scan.release.set()
    _join_refreshes()
    assert len(scan.calls) == 1 and scan.calls[0] is not threading.main_thread()


@pytest.mark.parametrize(
    "case",
    ["other_inode", "other_device", "other_path", "future", "older_than_24h", "pre_boot", "nan", "bool_time",
     "not_ok", "malformed", "not_object", "missing"],
)
def test_unusable_stamp_leads_to_foreground_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    repo, stamp = _ready_repo_with_stamp(tmp_path)
    data = json.loads(stamp.read_text(encoding="utf-8"))
    if case == "other_inode":
        _edit_stamp(stamp, st_ino=data["st_ino"] + 1)
    elif case == "other_device":
        _edit_stamp(stamp, st_dev=data["st_dev"] + 1)
    elif case == "other_path":
        _edit_stamp(stamp, path=data["path"] + ".other")
    elif case == "future":
        _edit_stamp(stamp, scanned_at=time.time() + 3600)
    elif case == "older_than_24h":
        _edit_stamp(stamp, scanned_at=time.time() - 24 * 3600 - 60)
    elif case == "pre_boot":
        _edit_stamp(stamp, scanned_at=task_store._boot_wall_time() - 5)
    elif case == "nan":
        stamp.write_text(json.dumps({**data, "scanned_at": float("nan")}), encoding="utf-8")
    elif case == "bool_time":
        _edit_stamp(stamp, scanned_at=True)
    elif case == "not_ok":
        _edit_stamp(stamp, verdict="corrupt")
    elif case == "malformed":
        stamp.write_text("{not json", encoding="utf-8")
    elif case == "not_object":
        stamp.write_text("[1, 2]", encoding="utf-8")
    else:
        stamp.unlink()
    scan = _Scan()
    monkeypatch.setattr(task_store, "quick_check", scan)
    try:
        readiness = task_store.storage_readiness(repo)
    finally:
        scan.release.set()

    assert readiness.ready, readiness.reason
    assert scan.foreground, f"{case}: the stamp was served instead of scanning"
    _join_refreshes()
    # The foreground scan was ok, so the stamp is rewritten and now usable.
    assert task_store._quick_check_stamp_valid(
        Path(readiness.canonical_db),
        (readiness.canonical_db, *_identity(Path(readiness.canonical_db))),
    )


def _identity(db: Path) -> tuple[int, int]:
    info = db.stat()
    return info.st_dev, info.st_ino


def test_background_scan_that_is_not_ok_deletes_stamp_and_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, stamp = _ready_repo_with_stamp(tmp_path)
    scan = _Scan(answer="*** in database main ***\nPage 7: never used")
    monkeypatch.setattr(task_store, "quick_check", scan)
    try:
        assert task_store.storage_readiness(repo).ready  # served from the stamp
        assert not scan.foreground
    finally:
        scan.release.set()
    _join_refreshes()

    assert not stamp.exists(), "a non-ok scan must delete the stamp"
    later = task_store.storage_readiness(repo)
    assert not later.ready and later.reason.startswith("quick_check_failed:")
    assert not stamp.exists(), "a non-ok verdict is never written to the stamp"


def test_refresh_stays_registered_until_its_stamp_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, stamp = _ready_repo_with_stamp(tmp_path)
    real, writing, go = task_store._atomic_write_json, threading.Event(), threading.Event()

    def slow(path: Path, payload: Any) -> None:
        if path == stamp:
            writing.set()
            go.wait(_HOLD_SECONDS)
        real(path, payload)

    monkeypatch.setattr(task_store, "_atomic_write_json", slow)
    try:
        assert task_store.storage_readiness(repo).ready  # served from the stamp
        assert writing.wait(_HOLD_SECONDS), "the background re-scan wrote no stamp"
        with task_store._QUICK_CHECK_LOCK:
            registered = list(task_store._QUICK_CHECK_REFRESHING.values())
    finally:
        go.set()
    assert registered, "the ok stamp was still being written after the re-scan had deregistered"


@pytest.mark.parametrize("case", ["served_from_stamp", "no_stamp"])
def test_read_only_caller_never_writes_the_stamp(tmp_path: Path, case: str) -> None:
    repo, stamp = _ready_repo_with_stamp(tmp_path)
    if case == "no_stamp":
        stamp.unlink()

    def files() -> dict[str, tuple[int, bytes]]:
        return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in stamp.parent.iterdir() if p.is_file()}

    before = files()
    with task_store.read_only_readiness():
        assert task_store.storage_readiness(repo).ready
    _join_refreshes()

    assert files() == before


def test_foreground_scan_that_is_not_ok_deletes_stamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, stamp = _ready_repo_with_stamp(tmp_path)
    _edit_stamp(stamp, scanned_at=time.time() + 3600)  # unusable: scan now
    scan = _Scan(answer="row 1 missing from index")
    monkeypatch.setattr(task_store, "quick_check", scan)

    readiness = task_store.storage_readiness(repo)

    assert scan.foreground
    assert not readiness.ready and readiness.reason.startswith("quick_check_failed:")
    assert not stamp.exists()


def test_raising_scan_deletes_stamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, stamp = _ready_repo_with_stamp(tmp_path)
    _edit_stamp(stamp, st_ino=-1)

    def boom(path: Path) -> str:
        raise task_store.sqlite3.DatabaseError("file is not a database")

    monkeypatch.setattr(task_store, "quick_check", boom)

    assert not task_store.storage_readiness(repo).ready
    assert not stamp.exists()


def test_explicit_fresh_scan_ignores_the_stamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, stamp = _ready_repo_with_stamp(tmp_path)
    db = Path(task_store.storage_readiness(repo).canonical_db)
    _join_refreshes()
    scan = _Scan(answer="row 9 missing")
    monkeypatch.setattr(task_store, "quick_check", scan)
    task_store.reset_storage_readiness_cache()

    # quick_check itself (health and repair callers) is always a real scan.
    assert task_store.quick_check(db) == "row 9 missing"
    assert scan.foreground
    assert stamp.exists(), "a direct scan neither reads nor rewrites the stamp"


def test_failed_stamp_write_never_fails_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, stamp = _ready_repo_with_stamp(tmp_path)
    stamp.unlink()

    def refuse(path: Path, payload: Any) -> None:
        raise PermissionError("read-only sandbox")

    monkeypatch.setattr(task_store, "_atomic_write_json", refuse)

    readiness = task_store.storage_readiness(repo)

    assert readiness.ready, readiness.reason
    assert not stamp.exists()


def test_failed_stamp_delete_never_fails_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, stamp = _ready_repo_with_stamp(tmp_path)
    _edit_stamp(stamp, scanned_at=time.time() + 3600)
    monkeypatch.setattr(task_store, "quick_check", lambda path: "row 1 missing")
    real_unlink = Path.unlink

    def deny(self: Path, *args: Any, **kwargs: Any) -> None:
        if self.name == task_store._QUICK_CHECK_STAMP_NAME:
            raise PermissionError("read-only sandbox")
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny)

    readiness = task_store.storage_readiness(repo)

    assert not readiness.ready and readiness.reason.startswith("quick_check_failed:")


def test_database_outside_an_aiworkhub_tree_has_no_stamp(tmp_path: Path) -> None:
    # tmp_path itself may live under an .aiworkhub tree; the anchor never does.
    db = Path(tmp_path.anchor) / "no_such_dir" / "state.db"
    assert task_store._quick_check_stamp_path(db) is None
    # No stamp location: nothing is served, nothing raises.
    assert not task_store._quick_check_stamp_valid(db, (str(db), 1, 2))
    task_store._write_quick_check_stamp(db, (str(db), 1, 2), time.time())
    task_store._delete_quick_check_stamp(db)
