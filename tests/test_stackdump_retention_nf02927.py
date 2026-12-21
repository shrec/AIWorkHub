"""NF-2026-02927: the retention janitor deletes aged, untracked ``*.stackdump``."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aiworkhub import task_store, terminal_log_retention

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")

_DUMP = "bash.exe.stackdump"
_LOGS_DAYS = 7


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _ledger_row(repo: Path, request_id: str, task_id: str, state: str) -> None:
    ledger = repo / terminal_log_retention.PROCESS_LOG_RELATIVE_PATH
    ledger.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "request_id": request_id,
        "task_id": task_id,
        "runner": "runner",
        "topic": "topic",
        "adapter_id": "codex_cli",
        "state": state,
    }
    if state == "exited":
        row["finished_at"] = "2026-01-01T00:00:00+00:00"
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    init = subprocess.run(["git", "init", "-q"], cwd=repo, capture_output=True, check=False)
    if init.returncode != 0:
        # A sandbox that forbids creating a repository: the git-tracking
        # probe is stubbed so every other rule is still exercised.
        monkeypatch.setattr(
            terminal_log_retention, "_enclosing_repo_dir", lambda root, _dir, _cache: root
        )
        monkeypatch.setattr(
            terminal_log_retention, "_tracked_stackdump_paths", lambda _dir: set()
        )
    assert task_store.initialize_repository(repo)["ok"]
    conn = sqlite3.connect(task_store.storage_readiness(repo).canonical_db)
    now = "2026-01-01T00:00:00+00:00"
    try:
        for task_id, status in (("TASK_DONE", "finished"), ("TASK_REVIEW", "review")):
            conn.execute(
                "INSERT INTO tasks(task_id,runner,topic,status,worker_status,card_json,"
                "created_at,updated_at,origin_thread_id) VALUES(?,?,?,?,?,?,?,?,?)",
                (task_id, "runner", "topic", status, status, "{}", now, now, "thread"),
            )
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(terminal_log_retention, "_logs_days", lambda _root: _LOGS_DAYS)
    monkeypatch.setattr(
        terminal_log_retention, "_request_worktree_root", lambda _root: repo.resolve() / "wt"
    )
    return repo


def _age_clock(monkeypatch: pytest.MonkeyPatch, *, days: float) -> None:
    moment = datetime.now(timezone.utc) + timedelta(days=days)
    monkeypatch.setattr(terminal_log_retention, "now_utc", lambda: moment)


def _dump(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / _DUMP
    path.write_text("Exception: STATUS_ACCESS_VIOLATION\n", encoding="utf-8")
    return path


def test_enforce_deletes_aged_untracked_stackdumps_and_reports_count(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    top = _dump(repo)
    nested = _dump(repo / ".aiworkhub" / "runtime" / "deep" / "dir")
    other = repo / "crash.STACKDUMP"
    other.write_text("x", encoding="utf-8")
    keep = repo / "notes.txt"
    keep.write_text("keep", encoding="utf-8")
    _age_clock(monkeypatch, days=_LOGS_DAYS + 30)

    result = terminal_log_retention.enforce(repo)

    assert result["status"] == "completed"
    assert result["stackdumps_deleted"] == 3
    assert result["stackdump_errors"] == []
    assert not top.exists() and not nested.exists() and not other.exists()
    assert keep.exists()


def test_stackdump_newer_than_the_bound_is_kept(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh = _dump(repo / "sub")
    _age_clock(monkeypatch, days=_LOGS_DAYS - 3)

    result = terminal_log_retention.enforce(repo)

    assert result["stackdumps_deleted"] == 0
    assert fresh.exists()


def test_stackdump_in_a_live_request_worktree_is_kept(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    processing, review, settled, unknown = ("1" * 32, "2" * 32, "3" * 32, "4" * 32)
    _ledger_row(repo, processing, "TASK_REVIEW", "running")
    _ledger_row(repo, review, "TASK_REVIEW", "exited")
    _ledger_row(repo, settled, "TASK_DONE", "exited")
    wt = repo / "wt"
    live_dumps = [
        _dump(wt / processing / "worktree" / "src"),
        _dump(wt / review / "home"),
        _dump(wt / unknown / "worktree"),
    ]
    settled_dump = _dump(wt / settled / "worktree")
    _age_clock(monkeypatch, days=_LOGS_DAYS + 30)

    result = terminal_log_retention.enforce(repo)

    assert result["stackdumps_deleted"] == 1
    assert all(path.exists() for path in live_dumps)
    assert not settled_dump.exists()


def test_tracked_stackdump_is_never_deleted(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not (repo / ".git").exists():
        pytest.skip("git repository cannot be created in this environment")
    tracked = _dump(repo / "fixtures")
    untracked = repo / "fixtures" / "other.stackdump"
    untracked.write_text("x", encoding="utf-8")
    _git(repo, "add", "-f", "--", "fixtures/" + _DUMP)
    _age_clock(monkeypatch, days=_LOGS_DAYS + 30)

    result = terminal_log_retention.enforce(repo)

    assert result["stackdumps_deleted"] == 1
    assert tracked.exists()
    assert not untracked.exists()


def test_stackdumps_are_kept_when_git_cannot_prove_they_are_untracked(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dump = _dump(repo)
    monkeypatch.setattr(terminal_log_retention, "_tracked_stackdump_paths", lambda _dir: None)
    _age_clock(monkeypatch, days=_LOGS_DAYS + 30)

    result = terminal_log_retention.enforce(repo)

    assert result["stackdumps_deleted"] == 0
    assert result["stackdump_errors"]
    assert dump.exists()


def test_symlinks_are_not_followed_or_deleted(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside_dump = _dump(outside)
    target_file = tmp_path / "target.txt"
    target_file.write_text("keep", encoding="utf-8")
    dir_link = repo / "linked_dir"
    file_link = repo / "link.stackdump"
    try:
        dir_link.symlink_to(outside, target_is_directory=True)
        file_link.symlink_to(target_file)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    _age_clock(monkeypatch, days=_LOGS_DAYS + 30)

    result = terminal_log_retention.enforce(repo)

    assert result["stackdumps_deleted"] == 0
    assert outside_dump.exists()
    assert target_file.exists()
    assert file_link.is_symlink()
