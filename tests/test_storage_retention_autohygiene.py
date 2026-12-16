from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from aiworkhub import (
    process_launcher,
    storage_retention,
    task_store,
    terminal_log_retention,
)


def test_terminal_hints_coalesce_without_running_scan_inline(monkeypatch, tmp_path: Path) -> None:
    entered = threading.Event()
    release = threading.Event()

    def cleanup(repo_root: Path, *, base=None, now=None):
        entered.set()
        release.wait(2)
        return {"ok": True, "scanned": 0}

    monkeypatch.setattr(storage_retention, "run_repository_cleanup", cleanup)
    assert storage_retention.schedule_repository_cleanup(tmp_path) is True
    assert entered.wait(1)
    assert storage_retention.schedule_repository_cleanup(tmp_path) is False
    release.set()
    for _ in range(500):
        if not storage_retention.repository_cleanup_status(tmp_path)["running"]:
            break
        threading.Event().wait(0.01)
    assert not storage_retention.repository_cleanup_status(tmp_path)["running"]


def test_cleanup_single_flight_uses_platform_lock_not_sqlite(
    monkeypatch, tmp_path: Path
) -> None:
    # The platform lock is modelled by a non-reentrant lock the test can hold
    # explicitly, standing in for another process that owns the cleanup lane.
    platform_lock = threading.Lock()
    owner_fds: list[int] = []
    lock_calls: list[tuple[int, bool]] = []
    unlock_calls: list[int] = []
    cleanup_lock_held: list[bool] = []
    sweeps: list[threading.Thread] = []

    def fake_lock_fd(fd: int, *, blocking: bool) -> None:
        lock_calls.append((fd, blocking))
        if not platform_lock.acquire(blocking=blocking):
            raise OSError("platform cleanup lock held by another owner")
        owner_fds.append(fd)

    def fake_unlock_fd(fd: int) -> None:
        unlock_calls.append(fd)
        if fd in owner_fds:
            owner_fds.remove(fd)
            platform_lock.release()

    def fake_cleanup(repo_root, *, base=None):
        cleanup_lock_held.append(platform_lock.locked() and bool(owner_fds))
        return {"ok": True}

    class _RecordingThreading:
        """Delegate to ``threading`` but record the sweep thread to join it."""

        def __getattr__(self, name: str):
            return getattr(threading, name)

        @staticmethod
        def Thread(*args, **kwargs) -> threading.Thread:
            thread = threading.Thread(*args, **kwargs)
            sweeps.append(thread)
            return thread

    monkeypatch.setattr(
        storage_retention.sqlite3,
        "connect",
        lambda *_args, **_kwargs: pytest.fail("cleanup lock must not open SQLite"),
    )
    monkeypatch.setattr(storage_retention, "lock_fd", fake_lock_fd)
    monkeypatch.setattr(storage_retention, "unlock_fd", fake_unlock_fd)
    monkeypatch.setattr(storage_retention, "run_repository_cleanup", fake_cleanup)
    monkeypatch.setattr(storage_retention, "threading", _RecordingThreading())

    # A second holder owns the platform lock: the sweep must coalesce on it
    # without running cleanup, and never fall back to a SQLite lock.
    assert platform_lock.acquire(blocking=False)
    try:
        assert storage_retention.schedule_repository_cleanup(tmp_path) is True
        assert len(sweeps) == 1
        sweeps[0].join()
    finally:
        platform_lock.release()

    status = storage_retention.repository_cleanup_status(tmp_path)
    assert status["running"] is False
    assert status["last_run"] == {
        "ok": True,
        "coalesced": True,
        "reason": "repository_cleanup_owner_active",
    }
    assert cleanup_lock_held == []
    assert len(lock_calls) == 1 and lock_calls[0][1] is False

    # Once the holder releases, the next sweep takes the platform lock
    # non-blockingly, runs cleanup under it and releases exactly that fd.
    assert storage_retention.schedule_repository_cleanup(tmp_path) is True
    assert len(sweeps) == 2
    sweeps[1].join()

    status = storage_retention.repository_cleanup_status(tmp_path)
    assert status["running"] is False
    assert status["last_run"] == {"ok": True}
    assert cleanup_lock_held == [True]
    assert len(lock_calls) == 2 and lock_calls[1][1] is False
    assert unlock_calls == [lock_calls[0][0], lock_calls[1][0]]
    assert owner_fds == []
    assert not platform_lock.locked()


def test_manifest_authentication_detects_deadline_tampering(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(storage_retention, "_repo_id", lambda _root: "repo-test")
    manifest = {
        "schema_id": storage_retention.SCHEMA_ID,
        "repo_id": "repo-test",
        "batch_id": "q20260905T203912-49829298592d",
        "created_at": "2026-09-05T20:39:12+00:00",
        "restore_deadline": "2026-09-12T20:39:12+00:00",
        "preview_digest": "49829298592d",
    }
    manifest["deadline_authentication"] = storage_retention._manifest_authentication(
        tmp_path, manifest
    )
    assert storage_retention._authenticated_manifest(tmp_path, manifest)
    manifest["restore_deadline"] = "2026-09-04T20:39:12+00:00"
    assert not storage_retention._authenticated_manifest(tmp_path, manifest)


def test_public_purge_rejects_tampered_authenticated_deadline(
    monkeypatch, tmp_path: Path
) -> None:
    batch_id = "q20260905T203912-49829298592d"
    batch = tmp_path / batch_id
    batch.mkdir()
    evidence = batch / "evidence"
    evidence.write_text("restorable", encoding="utf-8")
    monkeypatch.setattr(storage_retention, "_repo_id", lambda _root: "repo-test")
    manifest = {
        "schema_id": storage_retention.SCHEMA_ID,
        "repo_id": "repo-test",
        "batch_id": batch_id,
        "created_at": "2026-09-05T20:39:12+00:00",
        "restore_deadline": "2099-09-12T20:39:12+00:00",
        "preview_digest": "49829298592d",
        "items": [{"quarantine_path": "evidence"}],
    }
    manifest["deadline_authentication"] = storage_retention._manifest_authentication(
        tmp_path, manifest
    )
    manifest["restore_deadline"] = "2020-09-04T20:39:12+00:00"
    monkeypatch.setattr(storage_retention, "_verified_batch", lambda *args: batch)
    monkeypatch.setattr(storage_retention, "_load_manifest", lambda *args: manifest)

    with pytest.raises(
        storage_retention.StorageRetentionError,
        match="retention_deadline_authentication_invalid",
    ):
        storage_retention.purge(tmp_path, batch_id=batch_id, confirm=True, base=tmp_path)

    assert evidence.read_text(encoding="utf-8") == "restorable"


def _only_batch_lane(monkeypatch, *, keep_logs: bool = False) -> None:
    """Stub every janitor step except the quarantine-batch half of step 4."""
    monkeypatch.setattr(storage_retention, "_janitor_worktrees", lambda root: {"gc_scanned": 0})
    monkeypatch.setattr(
        storage_retention, "_prune_decided_rework_deltas", lambda root, now: {"removed": 0}
    )
    if not keep_logs:
        monkeypatch.setattr(storage_retention, "_janitor_logs", lambda root: {"ok": True})
    monkeypatch.setattr(
        storage_retention,
        "_remove_unattributed_worktrees",
        lambda root, base, now: {"scanned": 0, "removed": []},
    )
    monkeypatch.setattr(
        storage_retention, "_janitor_registrations", lambda root, base: {"pruned": 0}
    )
    monkeypatch.setattr(storage_retention, "_janitor_records", lambda root: {"tasks": {}})


def test_cleanup_result_reports_every_janitor_step(monkeypatch, tmp_path: Path) -> None:
    _only_batch_lane(monkeypatch)
    monkeypatch.setattr(storage_retention, "_iter_batch_rows", lambda *args: iter(()))
    monkeypatch.setattr(storage_retention, "_repo_id", lambda root: "repo-test")
    result = storage_retention.run_repository_cleanup(tmp_path, base=tmp_path)
    assert list(result) == [
        "ok",
        "needfix",
        "next_deadline",
        "worktrees",
        "base_pins",
        "orphan_trees",
        "rework_deltas",
        "logs",
        "unattributed",
        "registrations",
        "records",
        "task_store",
        "scratch",
        "review_quarantine",
    ]
    assert result["ok"] is True
    assert result["needfix"] == []


def test_repository_cleanup_runs_terminal_log_retention_in_same_lane(
    monkeypatch, tmp_path: Path
) -> None:
    _only_batch_lane(monkeypatch, keep_logs=True)
    monkeypatch.setattr(storage_retention, "_iter_batch_rows", lambda *args: iter(()))
    monkeypatch.setattr(storage_retention, "_repo_id", lambda root: "repo-test")
    calls: list[Path] = []
    monkeypatch.setattr(
        terminal_log_retention,
        "enforce",
        lambda root: calls.append(Path(root)) or {"ok": True, "logs_capped": 2},
    )

    result = storage_retention._run_repository_cleanup(tmp_path, base=tmp_path, now=1.0)

    assert calls == [tmp_path.resolve()]
    assert result["logs"] == {"ok": True, "logs_capped": 2}


def test_janitor_never_quarantines(monkeypatch, tmp_path: Path) -> None:
    # Deletion is direct: the retention preview no longer feeds quarantine().
    _only_batch_lane(monkeypatch)
    touched: list[str] = []
    monkeypatch.setattr(
        storage_retention, "preview", lambda *args, **kwargs: touched.append("preview")
    )
    monkeypatch.setattr(
        storage_retention, "quarantine", lambda *args, **kwargs: touched.append("quarantine")
    )
    monkeypatch.setattr(storage_retention, "_iter_batch_rows", lambda *args: iter(()))
    monkeypatch.setattr(storage_retention, "_repo_id", lambda root: "repo-test")
    result = storage_retention._run_repository_cleanup(tmp_path, base=tmp_path, now=1.0)
    assert touched == []
    assert "quarantined" not in result


def test_auto_purge_requires_authentication_and_uses_injected_now(
    monkeypatch, tmp_path: Path
) -> None:
    deadline = "2026-09-05T20:39:12+00:00"
    now = datetime(2026, 9, 6, tzinfo=timezone.utc).timestamp()
    _only_batch_lane(monkeypatch)
    monkeypatch.setattr(
        storage_retention,
        "_iter_batch_rows",
        lambda *args: iter(
            [{"batch_id": "q20260905T203912-49829298592d", "restore_deadline": deadline}]
        ),
    )
    base = tmp_path / "worktrees"
    base.mkdir()
    monkeypatch.setattr(storage_retention, "configured_worktree_root", lambda root: base)
    monkeypatch.setattr(storage_retention, "_verified_batch", lambda *args: tmp_path)
    monkeypatch.setattr(storage_retention, "_repo_id", lambda root: "repo-test")
    manifest = {"restore_deadline": deadline, "source": "sweep"}
    monkeypatch.setattr(storage_retention, "_load_manifest", lambda *args: manifest)
    purged: list[tuple[datetime, bool]] = []
    monkeypatch.setattr(
        storage_retention,
        "_purge_batch",
        lambda *args, **kwargs: (
            purged.append((kwargs["current"], kwargs["ignore_deadline"])) or {"bytes": 7}
        ),
    )

    monkeypatch.setattr(storage_retention, "_authenticated_manifest", lambda *args: False)
    rejected = storage_retention._run_repository_cleanup(tmp_path, now=now)
    assert rejected["unattributed"]["batches"]["purged"] == 0
    assert rejected["unattributed"]["batches"]["skipped"] == 1
    assert purged == []

    monkeypatch.setattr(storage_retention, "_authenticated_manifest", lambda *args: True)
    result = storage_retention._run_repository_cleanup(tmp_path, now=now)
    assert result["unattributed"]["batches"]["purged"] == 1
    assert result["unattributed"]["batches"]["bytes_freed"] == 7
    # A "sweep"-sourced manifest was written by the retention sweep: no undo window.
    assert purged == [(datetime.fromtimestamp(now, timezone.utc), True)]


def test_public_purge_rejects_caller_controlled_clock(tmp_path: Path) -> None:
    batch = tmp_path / "q20260905T203912-49829298592d"
    batch.mkdir()
    evidence = batch / "evidence"
    evidence.write_text("restorable", encoding="utf-8")
    with pytest.raises(TypeError, match="unexpected keyword argument 'now'"):
        storage_retention.purge(
            tmp_path,
            batch_id="q20260905T203912-49829298592d",
            confirm=True,
            now=datetime(2999, 1, 1, tzinfo=timezone.utc).timestamp(),
        )
    assert evidence.read_text(encoding="utf-8") == "restorable"


def test_public_cleanup_rejects_caller_controlled_clock(tmp_path: Path) -> None:
    batch = tmp_path / "q20260905T203912-49829298592d"
    batch.mkdir()
    evidence = batch / "evidence"
    evidence.write_text("restorable", encoding="utf-8")
    with pytest.raises(TypeError, match="unexpected keyword argument 'now'"):
        storage_retention.run_repository_cleanup(
            tmp_path,
            now=datetime(2999, 1, 1, tzinfo=timezone.utc).timestamp(),
        )
    assert evidence.read_text(encoding="utf-8") == "restorable"


def test_cleanup_streams_batches_beyond_public_preview_cap(
    monkeypatch, tmp_path: Path
) -> None:
    expired_id = "q20200101T000000-aaaaaaaaaaaa"
    future_deadline = "2099-01-01T00:00:00+00:00"
    expired_deadline = "2020-01-02T00:00:00+00:00"
    batch_ids = [expired_id] + [
        f"q20981231T23{index // 60:02d}{index % 60:02d}-{index:012x}"
        for index in range(101)
    ]
    quarantine = tmp_path / "quarantine"
    quarantine.mkdir()
    for batch_id in batch_ids:
        (quarantine / batch_id).mkdir()

    _only_batch_lane(monkeypatch)
    monkeypatch.setattr(
        storage_retention, "_read_quarantine_root", lambda *args: quarantine
    )
    monkeypatch.setattr(storage_retention, "_repo_id", lambda root: "repo-test")

    def load_manifest(path: Path, repo_id: str):
        batch_id = path.parent.name
        manifest = {
            "batch_id": batch_id,
            "created_at": "2020-01-01T00:00:00+00:00",
            "restore_deadline": (
                expired_deadline if batch_id == expired_id else future_deadline
            ),
            "status": "quarantined",
            "items": [{"id": "held", "state": "quarantined"}],
        }
        if batch_id != expired_id:
            # A person's batch keeps its undo window; only its deadline purges it.
            manifest["source"] = "manual"
        return manifest

    monkeypatch.setattr(storage_retention, "_load_manifest", load_manifest)
    monkeypatch.setattr(storage_retention, "_authenticated_manifest", lambda *args: True)
    monkeypatch.setattr(
        storage_retention,
        "_verified_batch",
        lambda root, base, batch_id: quarantine / batch_id,
    )
    purged: list[str] = []
    monkeypatch.setattr(
        storage_retention,
        "_purge_batch",
        lambda *args, **kwargs: purged.append(kwargs["batch_id"]) or {"bytes": 9},
    )

    base = tmp_path / "worktrees"
    base.mkdir()
    public = storage_retention.list_batches(tmp_path, base=base)
    assert public["count"] == 100
    assert expired_id not in {row["batch_id"] for row in public["batches"]}

    now = datetime(2026, 9, 6, tzinfo=timezone.utc).timestamp()
    result = storage_retention._run_repository_cleanup(
        tmp_path, base=base, now=now
    )
    batches = result["unattributed"]["batches"]
    assert purged == [expired_id]
    assert batches["purged"] == 1
    assert batches["kept"] == 101
    assert batches["bytes_freed"] == 9
    assert result["next_deadline"] == future_deadline


def test_cleanup_reschedules_next_deadline_and_exposes_status(
    monkeypatch, tmp_path: Path
) -> None:
    deadline = "2099-01-01T00:00:00+00:00"
    scheduled: list[str] = []
    monkeypatch.setattr(
        storage_retention,
        "run_repository_cleanup",
        lambda *args, **kwargs: {"ok": True, "next_deadline": deadline},
    )
    monkeypatch.setattr(
        storage_retention,
        "_schedule_deadline_wakeup",
        lambda root, *, base, deadline: scheduled.append(deadline),
    )
    assert storage_retention.schedule_repository_cleanup(tmp_path)
    for _ in range(100):
        if scheduled:
            break
        threading.Event().wait(0.01)
    assert scheduled == [deadline]
    status = storage_retention.repository_cleanup_status(tmp_path)
    assert status["running"] is False
    assert status["next_deadline"] == deadline
    assert status["last_run"]["ok"] is True


def test_process_wide_manager_startup_schedules_one_recovery_sweep(
    monkeypatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo))
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(repo))
    scheduled: list[Path] = []
    monkeypatch.setattr(
        storage_retention,
        "schedule_repository_cleanup",
        lambda repo: scheduled.append(repo) or True,
    )
    monkeypatch.setattr(
        process_launcher.ProcessManager,
        "_reconcile_pending_needfix_closures",
        lambda self: None,
    )
    monkeypatch.setattr(process_launcher, "_DEFAULT_MANAGER", None)

    process_launcher.default_manager()
    process_launcher.default_manager()

    assert scheduled == [repo.resolve()]


def test_manual_purge_remains_compatible_with_legacy_manifest(
    monkeypatch, tmp_path: Path
) -> None:
    batch = tmp_path / "q20200101T000000-aaaaaaaaaaaa"
    batch.mkdir()
    manifest = {
        "restore_deadline": "2020-01-02T00:00:00+00:00",
        "quarantined_bytes": 11,
    }
    monkeypatch.setattr(storage_retention, "configured_worktree_root", lambda root: tmp_path)
    monkeypatch.setattr(storage_retention, "_verified_batch", lambda *args: batch)
    monkeypatch.setattr(storage_retention, "_repo_id", lambda root: "repo-test")
    monkeypatch.setattr(storage_retention, "_load_manifest", lambda *args: manifest)
    monkeypatch.setattr(storage_retention, "_append_audit", lambda *args: None)
    monkeypatch.setattr(storage_retention.worktree_storage, "_git", lambda *args: None)
    result = storage_retention.purge(
        tmp_path, batch_id=batch.name, confirm=True
    )
    assert result["bytes"] == 11
    assert not batch.exists()
