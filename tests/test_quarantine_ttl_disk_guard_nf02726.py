"""NF-2026-02726: review-workspace quarantine expiry and the low-disk launch refusal.

A hosted Linux host held 21 quarantined review workspaces (24 GB) that nothing
ever removed; the disk filled and an accept failed with SQLITE_IOERR_SHMSIZE.
The janitor now expires an aged entry once its owning card is closed (ledgered
first), and the launch preflight refuses ``disk_space_low`` on a nearly full
worktree volume.  Age is driven through the janitor's ``now`` argument, never
by backdating mtimes (utime is denied in the worker sandbox).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import launch_preflight, storage_observability, storage_retention
from aiworkhub import process_launcher as pl
from aiworkhub import process_launcher_ext5 as review_quarantine

DAY = 24 * 60 * 60
GIB = 1024**3


def _rid(n: int) -> str:
    return f"{n:032x}"


def _quarantine(
    repo: Path, request_id: str, task_id: str | None, *, audit: bool = True
) -> Path:
    """Quarantine a real workspace exactly as the launcher does, plus its audit row."""
    source = repo / "src_ws" / request_id
    (source / "worktree").mkdir(parents=True)
    (source / "home").mkdir(parents=True)
    # Bytes, not text: Windows text mode would turn "\n" into "\r\n".
    (source / "worktree" / "answer.py").write_bytes(b"VERIFIED = 999\n")
    (source / "home" / "note.txt").write_bytes(b"home bytes\n")
    process_log = repo / pl.PROCESS_LOG_DEFAULT_REL
    dest = pl.quarantine_review_workspace(
        process_log,
        request_id=request_id,
        path=source / "worktree",
        home=source / "home",
    )
    if audit and task_id is not None:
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


def _statuses(mapping: dict[str, str]):
    calls: list[set[str]] = []

    def fake(repo_root: Path, task_ids: set[str]) -> dict[str, str]:
        calls.append(set(task_ids))
        return {tid: mapping[tid] for tid in task_ids if tid in mapping}

    fake.calls = calls  # type: ignore[attr-defined]
    return fake


def _ledger_rows(repo: Path) -> list[dict[str, Any]]:
    path = review_quarantine.quarantine_ledger_path(review_quarantine.repo_quarantine_root(repo))
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


# --- (a) quarantine expiry -----------------------------------------------------


def test_closed_and_old_entry_is_removed_and_ledgered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = _quarantine(tmp_path, _rid(1), "T-closed")
    monkeypatch.setattr(
        storage_retention, "_quarantine_card_statuses", _statuses({"T-closed": "finished"})
    )
    result = storage_retention._janitor_review_quarantine(tmp_path, time.time() + 3 * DAY)

    assert not dest.exists()
    assert result["ok"] is True, result
    assert result["removed"] == 1
    assert result["bytes"] > 0
    rows = _ledger_rows(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["request_id"] == _rid(1)
    assert row["task_id"] == "T-closed"
    assert row["bytes"] == result["bytes"]
    assert row["removed_at"]
    assert row["schema_id"] == review_quarantine.QUARANTINE_LEDGER_SCHEMA_ID
    # The ledger lives beside the root, so it survives the entry's removal.
    ledger = review_quarantine.quarantine_ledger_path(review_quarantine.repo_quarantine_root(tmp_path))
    assert ledger.parent == review_quarantine.repo_quarantine_root(tmp_path).parent


@pytest.mark.parametrize("status", ["archived", "superseded"])
def test_archived_and_superseded_cards_are_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    dest = _quarantine(tmp_path, _rid(2), "T-done")
    monkeypatch.setattr(
        storage_retention, "_quarantine_card_statuses", _statuses({"T-done": status})
    )
    result = storage_retention._janitor_review_quarantine(tmp_path, time.time() + 3 * DAY)
    assert not dest.exists()
    assert result["removed"] == 1


@pytest.mark.parametrize("status", ["pending", "processing", "review", "blocked"])
def test_open_card_entry_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    dest = _quarantine(tmp_path, _rid(3), "T-open")
    monkeypatch.setattr(
        storage_retention, "_quarantine_card_statuses", _statuses({"T-open": status})
    )
    result = storage_retention._janitor_review_quarantine(tmp_path, time.time() + 30 * DAY)
    assert dest.exists()
    assert result["removed"] == 0
    assert result["skipped"] == {"card_open": 1}
    assert _ledger_rows(tmp_path) == []


def test_young_entry_is_kept_even_for_a_closed_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = _quarantine(tmp_path, _rid(4), "T-closed")
    fake = _statuses({"T-closed": "finished"})
    monkeypatch.setattr(storage_retention, "_quarantine_card_statuses", fake)
    result = storage_retention._janitor_review_quarantine(tmp_path, time.time() + 60.0)
    assert dest.exists()
    assert result["removed"] == 0
    assert result["skipped"] == {"younger_than_max_age": 1}
    assert fake.calls == []  # nothing aged: the task store is never read


def test_unknown_card_entry_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # No audit row and no request envelope: the owner cannot be proven.
    unowned = _quarantine(tmp_path, _rid(5), None, audit=False)
    # An owner the task store does not know is unknown too.
    vanished = _quarantine(tmp_path, _rid(6), "T-gone")
    monkeypatch.setattr(storage_retention, "_quarantine_card_statuses", _statuses({}))
    result = storage_retention._janitor_review_quarantine(tmp_path, time.time() + 30 * DAY)
    assert unowned.exists() and vanished.exists()
    assert result["removed"] == 0
    assert result["skipped"] == {"card_unknown": 2}


def test_unreadable_task_store_keeps_every_entry(tmp_path: Path) -> None:
    dest = _quarantine(tmp_path, _rid(7), "T-closed")
    # Real status reader against a repository with no task database.
    result = storage_retention._janitor_review_quarantine(tmp_path, time.time() + 30 * DAY)
    assert dest.exists()
    assert result["removed"] == 0
    assert result["skipped"] == {"task_store_unreadable": 1}


def test_owner_falls_back_to_the_request_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(8)
    dest = _quarantine(tmp_path, rid, None, audit=False)
    envelope = tmp_path / pl.PROCESS_DIR_DEFAULT_REL / f"{rid}.request.json"
    envelope.parent.mkdir(parents=True, exist_ok=True)
    envelope.write_text(
        json.dumps({
            "schema_id": review_quarantine.REQUEST_ENVELOPE_SCHEMA_ID,
            "request_id": rid,
            "task_id": "T-env",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        storage_retention, "_quarantine_card_statuses", _statuses({"T-env": "finished"})
    )
    result = storage_retention._janitor_review_quarantine(tmp_path, time.time() + 3 * DAY)
    assert not dest.exists()
    assert [row["task_id"] for row in _ledger_rows(tmp_path)] == ["T-env"]


def test_collision_suffix_entries_and_foreign_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(9)
    first = _quarantine(tmp_path, rid, "T-closed")
    (tmp_path / "src_ws" / rid).rename(tmp_path / "src_ws" / "used")
    second = _quarantine(tmp_path, rid, "T-closed")
    assert second.name == f"{rid}.1"
    foreign = review_quarantine.repo_quarantine_root(tmp_path) / "not-a-request"
    foreign.mkdir()
    monkeypatch.setattr(
        storage_retention, "_quarantine_card_statuses", _statuses({"T-closed": "finished"})
    )
    result = storage_retention._janitor_review_quarantine(tmp_path, time.time() + 3 * DAY)
    assert not first.exists() and not second.exists()
    assert foreign.exists()
    assert result["removed"] == 2
    assert result["skipped"] == {"not_quarantine_entry": 1}


def test_absent_root_is_a_clean_noop(tmp_path: Path) -> None:
    result = storage_retention._janitor_review_quarantine(tmp_path, time.time())
    assert result == {
        "ok": True, "removed": 0, "bytes": 0, "errors": [], "removals": [], "skipped": {},
    }


def test_step_is_registered_after_the_existing_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    for name in (
        "_janitor_worktrees", "_janitor_base_pins", "_prune_decided_rework_deltas",
        "_janitor_logs", "_janitor_unattributed", "_janitor_registrations",
        "_janitor_records", "_janitor_task_store", "_janitor_scratch",
        "_janitor_review_quarantine",
    ):
        monkeypatch.setattr(
            storage_retention, name, lambda *_a, _n=name: order.append(_n) or {"ok": True}
        )
    monkeypatch.setattr(storage_retention, "_clear_janitor_step_needfix", lambda *_a, **_k: None)
    monkeypatch.setattr(storage_retention, "_file_worktree_failure_needfix", lambda *_a, **_k: None)
    result = storage_retention._run_repository_cleanup(tmp_path, base=tmp_path, now=0.0)
    assert order[-2:] == ["_janitor_scratch", "_janitor_review_quarantine"]
    assert result["review_quarantine"] == {"ok": True}


def test_a_raising_step_is_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "_janitor_worktrees", "_janitor_base_pins", "_prune_decided_rework_deltas",
        "_janitor_logs", "_janitor_unattributed", "_janitor_registrations",
        "_janitor_records", "_janitor_task_store", "_janitor_scratch",
    ):
        monkeypatch.setattr(storage_retention, name, lambda *_a: {"ok": True})

    def boom(*_a: Any) -> dict[str, Any]:
        raise OSError("disk gone")

    filed: list[dict[str, Any]] = []
    monkeypatch.setattr(storage_retention, "_janitor_review_quarantine", boom)
    monkeypatch.setattr(storage_retention, "_clear_janitor_step_needfix", lambda *_a, **_k: None)
    monkeypatch.setattr(storage_retention, "_file_worktree_failure_needfix", lambda *_a, **_k: None)
    monkeypatch.setattr(
        storage_retention, "_file_janitor_needfix", lambda *_a, **k: filed.append(k)
    )
    result = storage_retention._run_repository_cleanup(tmp_path, base=tmp_path, now=0.0)
    assert result["review_quarantine"]["ok"] is False
    assert result["scratch"] == {"ok": True}
    assert result["ok"] is False


# --- (c) storage status ---------------------------------------------------------


def test_storage_status_reports_the_quarantine_root_size(tmp_path: Path) -> None:
    root = review_quarantine.repo_quarantine_root(tmp_path)
    assert storage_observability._review_workspace_quarantine_size(tmp_path) == (root, 0, 0, 0)
    _quarantine(tmp_path, _rid(10), "T-x")
    _quarantine(tmp_path, _rid(11), "T-y")
    measured_root, size, files, entries = storage_observability._review_workspace_quarantine_size(
        tmp_path
    )
    assert measured_root == root
    assert entries == 2
    assert files == 4
    assert size == 2 * (len(b"VERIFIED = 999\n") + len(b"home bytes\n"))
    assert "review_workspace_quarantine_bytes" in storage_observability.PERSISTED_PAYLOAD_KEYS
    assert "review_workspace_quarantine_entries" in storage_observability.PERSISTED_PAYLOAD_KEYS

    # The component walk prunes the separately measured root and adds it back:
    # totals are identical to a plain walk, and the quarantine is walked once.
    base = tmp_path / "no-worktrees"
    plain = storage_observability._measure_components(tmp_path, base)
    walked: list[str] = []
    real_tree_size = storage_observability._tree_size

    def spy(path: Path, *, exclude: tuple[Path, ...] = ()) -> tuple[int, int]:
        walked.append(str(path))
        assert root in exclude
        return real_tree_size(path, exclude=exclude)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_observability, "_tree_size", spy)
        split = storage_observability._measure_components(
            tmp_path, base, measured={root: (size, files)}
        )
    assert split == plain
    assert str(root) not in walked


# --- (b) disk_space_low launch refusal ------------------------------------------


def _usage(total: int, free: int) -> Any:
    return lambda _path: SimpleNamespace(total=total, used=total - free, free=free)


@pytest.mark.parametrize(
    ("total", "free", "refused"),
    [
        (40 * GIB, 4 * GIB, True),  # absolute 5 GiB floor dominates
        (40 * GIB, 6 * GIB, False),
        (1024 * GIB, 20 * GIB, True),  # 5% of 1 TiB (51.2 GiB) dominates
        (1024 * GIB, 60 * GIB, False),
    ],
)
def test_disk_space_low_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, total: int, free: int, refused: bool
) -> None:
    monkeypatch.setattr(launch_preflight.shutil, "disk_usage", _usage(total, free))
    reason = launch_preflight.launch_refusal(tmp_path, {})
    if refused:
        assert reason is not None
        code, detail = reason.split(":", 1)
        assert code == launch_preflight.DISK_SPACE_LOW == "disk_space_low"
        floor = max(5 * GIB, -(-total * 5 // 100))
        assert detail == f"free_bytes={free},floor_bytes={floor}"
    else:
        assert reason is None


def test_disk_usage_oserror_does_not_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_path: Any) -> Any:
        raise OSError("statvfs failed")

    monkeypatch.setattr(launch_preflight.shutil, "disk_usage", broken)
    assert launch_preflight.launch_refusal(tmp_path, {}) is None


def test_disk_refusal_follows_the_existing_refusal_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Rejected(RuntimeError):
        pass

    monkeypatch.setattr(launch_preflight.shutil, "disk_usage", _usage(40 * GIB, 1 * GIB))
    with pytest.raises(Rejected, match=r"^disk_space_low:"):
        launch_preflight.refuse_unwinnable_launch(tmp_path, {}, Rejected)
