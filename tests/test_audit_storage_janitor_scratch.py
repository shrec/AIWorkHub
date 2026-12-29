"""AUDIT: the janitor's scratch, review-quarantine and base-pin steps.

Each ``xfail(strict=True)`` test asserts the CORRECT behaviour of a function the
production sweep (``storage_retention._run_repository_cleanup``) calls; the plain
test beside it uses the same setup with a neighbouring input that already works.

Ages come from the injected ``now`` and from rewriting an existing file in place
until its mtime is newer than the directories around it; ``utime`` is never
called (it is denied in the sandbox). Every database and tree lives under
``tmp_path``; no provider process is started.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

import pytest

from aiworkhub import process_launcher, runtime_temp, storage_retention, terminal_log_retention
from aiworkhub import process_launcher as pl
from aiworkhub import process_launcher_ext5 as review_quarantine
from aiworkhub import worktree_storage
from aiworkhub.worker_workspace import RUNTIME_ROOT_ENV, WORKTREE_ROOT_ENV

_SRC = "src/aiworkhub/storage_retention.py"
_DAY = 24 * 60 * 60
_PIN = ".sg-base-pin.64769.1234.1048576.1700000000000000000.sqlite"
_TERMINAL = frozenset({"finished", "rejected", "blocked", "finalize_failed", "review_ready"})


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # The sandbox may export real repository paths; a sweep must see only tmp_path.
    for name in (WORKTREE_ROOT_ENV, RUNTIME_ROOT_ENV, "AIWORKHUB_PROCESS_DIR"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = (tmp_path / "repo").resolve()
    (root / ".aiworkhub").mkdir(parents=True)
    return root


# --- shared helpers -------------------------------------------------------------


def _rewrite_until_newer(path: Path, baseline: float) -> float:
    """Rewrite an EXISTING file in place until its mtime exceeds ``baseline``."""
    for _ in range(100):
        path.write_bytes(b"edit\n")
        mtime = path.stat().st_mtime
        if mtime > baseline:
            return mtime
        time.sleep(0.05)
    raise RuntimeError("filesystem mtime granularity too coarse for this test")


def _split_age(top: Path, writer: Path, limit: float) -> float:
    """A ``now`` at which ``top`` and its direct children are older than ``limit``
    seconds while the in-place rewrite of ``writer`` is younger than ``limit``."""
    dirs = [top, *(p for p in top.rglob("*") if p.is_dir())]
    before = [os.lstat(p).st_mtime for p in dirs]
    baseline = storage_retention._janitor_mtime(top)
    written = _rewrite_until_newer(writer, baseline)
    if [os.lstat(p).st_mtime for p in dirs] != before:
        raise RuntimeError("a directory mtime moved: the rewrite was not in place")
    return baseline + limit + (written - baseline) / 2


def _tree(top: Path, *, nested: bool) -> Path:
    """A work tree; returns the file that a user keeps editing in place."""
    writer = top / "src" / "mod.py" if nested else top / "mod.py"
    writer.parent.mkdir(parents=True, exist_ok=True)
    writer.write_bytes(b"v1\n")
    return writer


def _set_owner_dead(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_temp, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(runtime_temp, "process_start_ticks", lambda pid: None)


# --- 1. scratch: a write below the first level is invisible to the age ----------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/storage_retention.py:3788 (age from _janitor_mtime, "
        "src/aiworkhub/storage_retention.py:2605-2613 sees the dir and its direct children only): "
        "a break-glass/nf*/release*-build dir under .aiworkhub/runtime that a manager keeps "
        "editing in place two levels down looks 48h idle and is deleted whole with its "
        "uncommitted work; production caller: _janitor_scratch, step 'scratch' of "
        "_run_repository_cleanup"
    ),
)
def test_runtime_scratch_dir_edited_two_levels_down_is_not_idle(repo: Path) -> None:
    top = repo / ".aiworkhub" / "runtime" / "breakglass-fix1"
    writer = _tree(top, nested=True)
    now = _split_age(top, writer, storage_retention._SCRATCH_MAX_AGE_SECONDS)

    storage_retention._janitor_scratch(repo, now)

    assert top.is_dir()


def test_runtime_scratch_dir_edited_in_a_direct_child_is_not_idle(repo: Path) -> None:
    top = repo / ".aiworkhub" / "runtime" / "breakglass-fix1"
    writer = _tree(top, nested=False)
    now = _split_age(top, writer, storage_retention._SCRATCH_MAX_AGE_SECONDS)

    result = storage_retention._janitor_scratch(repo, now)

    assert result["removed"] == 0
    assert top.is_dir()


# --- 2. scratch: the dead-seat grace has the same blind spot --------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/storage_retention.py:3801 (dead-seat grace measured with "
        "_janitor_mtime, src/aiworkhub/storage_retention.py:2605): a .scratch/<session_id> whose "
        "stamp pid died (the stamp names the MCP server process, written once per process by "
        "core._stamp_seat_scratch_once) but whose seat still edits a file two levels down is "
        "reclaimed after 72h of shallow idleness, with the seat's work; production caller: "
        "_janitor_scratch, step 'scratch' of _run_repository_cleanup"
    ),
)
def test_dead_stamped_seat_edited_two_levels_down_keeps_its_scratch(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if runtime_temp.write_seat_stamp(repo, "seat-a") is None:
        raise RuntimeError("seat stamp refused")
    seat = repo / ".scratch" / "seat-a"
    writer = _tree(seat, nested=True)
    _set_owner_dead(monkeypatch)
    now = _split_age(seat, writer, storage_retention._SCRATCH_DEAD_SEAT_GRACE_SECONDS)

    storage_retention._janitor_scratch(repo, now)

    assert seat.is_dir()


def test_dead_stamped_seat_edited_in_a_direct_child_keeps_its_scratch(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if runtime_temp.write_seat_stamp(repo, "seat-a") is None:
        raise RuntimeError("seat stamp refused")
    seat = repo / ".scratch" / "seat-a"
    writer = _tree(seat, nested=False)
    _set_owner_dead(monkeypatch)
    now = _split_age(seat, writer, storage_retention._SCRATCH_DEAD_SEAT_GRACE_SECONDS)

    result = storage_retention._janitor_scratch(repo, now)

    assert result["removed"] == 0
    assert seat.is_dir()


def test_live_stamped_seat_is_kept_however_old(repo: Path) -> None:
    # Riskiest branch no test names: the real owner_alive (this very process).
    if runtime_temp.write_seat_stamp(repo, "seat-live") is None:
        raise RuntimeError("seat stamp refused")
    seat = repo / ".scratch" / "seat-live"
    (seat / "notes.txt").write_bytes(b"x")

    result = storage_retention._janitor_scratch(repo, time.time() + 30 * _DAY)

    assert result["removed"] == 0
    assert seat.is_dir()


# --- 3. review quarantine: a card still in review is not a closed card ----------


def _rid(number: int) -> str:
    return f"{number:032x}"


def _card_db(path: Path, rows: Iterable[tuple[str, str, str, str]]) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE tasks (task_id TEXT PRIMARY KEY, status TEXT, "
            "worker_status TEXT, archived_at TEXT)"
        )
        conn.executemany("INSERT INTO tasks VALUES (?, ?, ?, ?)", list(rows))
        conn.commit()
    finally:
        conn.close()
    return path


def _quarantine(root: Path, request_id: str, task_id: str) -> Path:
    """Quarantine a workspace exactly as the launcher does, plus its audit row."""
    source = root / "src_ws" / request_id
    (source / "worktree").mkdir(parents=True)
    (source / "home").mkdir(parents=True)
    (source / "worktree" / "answer.py").write_bytes(b"VERIFIED = 999\n")
    process_log = root / pl.PROCESS_LOG_DEFAULT_REL
    dest = pl.quarantine_review_workspace(
        process_log, request_id=request_id, path=source / "worktree", home=source / "home"
    )
    pl.record_review_workspace_retention_audit(
        process_log,
        request_id=request_id,
        task_id=task_id,
        card_status="review",
        reason="review_workspace_hash_mismatch",
        action="quarantine",
        moved_to=str(dest),
    )
    return dest


def _point_store_at(monkeypatch: pytest.MonkeyPatch, db: Path) -> None:
    # Only the readiness lookup is replaced; the status query and the
    # lifecycle projection under audit run for real.
    monkeypatch.setattr(storage_retention.task_store, "canonical_db_path", lambda _root: db)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT high src/aiworkhub/storage_retention.py:3914 (task_store.canonical_status "
        "returns 'finished' for worker_status='done' before it reads status='review', "
        "src/aiworkhub/task_store.py:1730; task_store_compaction.py:432-449 documents and "
        "avoids exactly this): the integrity-failed review workspace of a card still awaiting "
        "the manager's review is expired after 48h, so the bytes the manager must diff against "
        "the sealed hashes are gone; production caller: _janitor_review_quarantine, step "
        "'review_quarantine' of _run_repository_cleanup"
    ),
)
def test_quarantine_of_a_card_in_review_with_finished_worker_is_kept(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = _quarantine(repo, _rid(1), "T-review")
    _point_store_at(
        monkeypatch, _card_db(tmp_path / "tasks.sqlite", [("T-review", "review", "done", "")])
    )

    storage_retention._janitor_review_quarantine(repo, time.time() + 3 * _DAY)

    assert dest.is_dir()


def test_quarantine_of_a_card_in_review_with_running_worker_is_kept(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = _quarantine(repo, _rid(1), "T-review")
    _point_store_at(
        monkeypatch,
        _card_db(tmp_path / "tasks.sqlite", [("T-review", "review", "in_progress", "")]),
    )

    result = storage_retention._janitor_review_quarantine(repo, time.time() + 3 * _DAY)

    assert dest.is_dir()
    assert result["removed"] == 0
    assert result["skipped"] == {"card_open": 1}


def test_quarantine_of_an_accepted_card_is_expired_through_the_real_projection(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = _quarantine(repo, _rid(2), "T-done")
    _point_store_at(
        monkeypatch, _card_db(tmp_path / "tasks.sqlite", [("T-done", "finished", "done", "")])
    )

    result = storage_retention._janitor_review_quarantine(repo, time.time() + 3 * _DAY)

    assert result["removed"] == 1
    assert not dest.exists()


def test_quarantine_is_kept_when_the_task_store_cannot_be_read(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = _quarantine(repo, _rid(3), "T-any")
    _point_store_at(monkeypatch, tmp_path / "absent.sqlite")

    result = storage_retention._janitor_review_quarantine(repo, time.time() + 3 * _DAY)

    assert dest.is_dir()
    assert result["removed"] == 0
    assert result["skipped"] == {"task_store_unreadable": 1}


def test_quarantine_entry_that_is_a_link_is_never_followed(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"precious")
    root = review_quarantine.repo_quarantine_root(repo)
    root.mkdir(parents=True)
    try:
        (root / _rid(4)).symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this host")
    _point_store_at(
        monkeypatch, _card_db(tmp_path / "tasks.sqlite", [("T-x", "finished", "done", "")])
    )

    result = storage_retention._janitor_review_quarantine(repo, time.time() + 3 * _DAY)

    assert (outside / "keep.txt").is_file()
    assert result["removed"] == 0
    assert result["skipped"] == {"not_quarantine_entry": 1}


# --- 4. base pins: the stranded pass needs a process log to exist ---------------


def _base(root: Path) -> Path:
    return root / ".aiworkhub" / "runtime" / "worktrees"


def _seed_tree(root: Path, request_id: str, common: Path) -> Path:
    request_dir = _base(root) / request_id
    runtime = request_dir / "home" / "task_mcp_worker_runtime"
    runtime.mkdir(parents=True)
    (request_dir / "worktree").mkdir()
    (runtime / _PIN).write_bytes(b"p" * 4096)
    (request_dir / "worktree" / ".git").write_text(
        f"gitdir: {common / 'worktrees' / request_id}\n", encoding="utf-8"
    )
    return request_dir


def _pins(request_dir: Path) -> list[str]:
    return sorted(
        p.name
        for p in (request_dir / "home").rglob("*")
        if storage_retention._is_base_pin_artifact(p.name)
    )


def _wire_log(
    monkeypatch: pytest.MonkeyPatch,
    log: Path,
    latest: Mapping[str, Mapping[str, Any]],
    common: Path,
) -> None:
    class FakeManager:
        def __init__(self, repo: Path) -> None:
            self.process_log_path = log

        def _latest_by_request(self) -> Mapping[str, Mapping[str, Any]]:
            return latest

        def _active_request_ids(self, _latest: Any) -> set[str]:
            return set()

        def _live_lens_reviewers(self, *_args: Any, **_kwargs: Any) -> list[Any]:
            return []

    monkeypatch.setattr(process_launcher, "ProcessManager", FakeManager)
    monkeypatch.setattr(process_launcher, "_process_proven_dead", lambda _pid, _ticks: True)
    monkeypatch.setattr(process_launcher, "GC_CANDIDATE_PROCESS_STATES", _TERMINAL)
    monkeypatch.setattr(
        storage_retention, "_protected_attempt_ids", lambda _root: ({}, True, {}, set(), set())
    )
    monkeypatch.setattr(
        worktree_storage, "_git_common_dir", lambda _cwd: os.path.normcase(str(common))
    )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/storage_retention.py:4589 (early return when the process "
        "log file is absent skips _reclaim_stranded_base_pins, :4647-4660): a repository whose "
        "log was removed keeps the ~1 GB Source Graph pin of every worker tree this repository "
        "owns for ever, the very strand NF-2026-02725 set out to release; production caller: "
        "_janitor_base_pins, step 'base_pins' of _run_repository_cleanup"
    ),
)
def test_stranded_pin_is_reclaimed_when_the_process_log_is_absent(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    common = (tmp_path / "repo-git").resolve()
    request_dir = _seed_tree(repo, _rid(5), common)
    _wire_log(monkeypatch, tmp_path / "absent-process.jsonl", {}, common)
    aged = (
        storage_retention._stranded_home_mtime(request_dir, request_dir / "home")
        + storage_retention.JANITOR_MIN_AGE_SECONDS
        + 1
    )

    storage_retention._janitor_base_pins(repo, _base(repo), aged)

    assert _pins(request_dir) == []


def test_stranded_pin_is_reclaimed_when_the_process_log_is_empty(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    common = (tmp_path / "repo-git").resolve()
    request_dir = _seed_tree(repo, _rid(5), common)
    log = tmp_path / "process.jsonl"
    log.write_text("", encoding="utf-8")
    _wire_log(monkeypatch, log, {}, common)
    aged = (
        storage_retention._stranded_home_mtime(request_dir, request_dir / "home")
        + storage_retention.JANITOR_MIN_AGE_SECONDS
        + 1
    )

    result = storage_retention._janitor_base_pins(repo, _base(repo), aged)

    assert result["ok"] is True, result
    assert _pins(request_dir) == []


def test_stranded_pin_of_a_foreign_tree_is_kept_without_a_process_log(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    common = (tmp_path / "repo-git").resolve()
    request_dir = _seed_tree(repo, _rid(6), tmp_path / "other-repo-git")
    log = tmp_path / "process.jsonl"
    log.write_text("", encoding="utf-8")
    _wire_log(monkeypatch, log, {}, common)
    aged = (
        storage_retention._stranded_home_mtime(request_dir, request_dir / "home")
        + storage_retention.JANITOR_MIN_AGE_SECONDS
        + 1
    )

    storage_retention._janitor_base_pins(repo, _base(repo), aged)

    assert len(_pins(request_dir)) == 1


# --- 5. clocks: the daily compaction stamp --------------------------------------


def test_compaction_stamp_dated_in_the_future_leaves_the_pass_due(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = storage_retention.TASK_STORE_COMPACTION_PASS_NAME
    terminal_log_retention.mark_daily_pass(repo, name)
    assert terminal_log_retention.daily_pass_due(repo, name) is False

    # The clock jumps back a day: the stamp now lies in the future.
    real_now = terminal_log_retention.now_utc
    monkeypatch.setattr(
        terminal_log_retention,
        "now_utc",
        lambda: real_now() - terminal_log_retention.DAILY_PASS_INTERVAL,
    )

    assert terminal_log_retention.daily_pass_due(repo, name) is True
