"""Audit of the janitor steps that delete trees and rework records unasked.

Each defect test asserts the CORRECT behaviour of a function the
sweep (``storage_retention._run_repository_cleanup``) calls and is paired with a
passing control test built on the same setup with a neighbouring input that
already works. Ages are injected through ``_janitor_mtime`` and ``now`` (utime is
not used). Everything lives under ``tmp_path``; no provider process starts.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import (
    process_launcher,
    storage_retention,
    task_store,
    worker_workspace,
    workspace_cleanup_retry,
)

try:  # fixtures of earlier audits are imported, never copied
    from tests import test_card_scan_memory_nf02351 as card_scan
    from tests import test_storage_stranded_pins_nf02725 as nf02725
except ImportError:  # pragma: no cover - rootdir-relative test imports
    import test_card_scan_memory_nf02351 as card_scan  # type: ignore[no-redef]
    import test_storage_stranded_pins_nf02725 as nf02725  # type: ignore[no-redef]

_HOUR = 3600.0
_NOW = 2_000_000_000.0
_RID = "a1" * 16
_TERMINAL = sorted(process_launcher.TERMINAL_PROCESS_STATES)[0]


@pytest.fixture
def managed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A repository with a task store, its managed root, an empty ledger, 25 h old trees."""
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    repo = card_scan._repo(tmp_path).resolve()
    base = repo / ".aiworkhub" / "runtime" / "worktrees"
    base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage_retention, "_janitor_mtime", lambda path: _NOW - 25 * _HOUR)
    monkeypatch.setattr(storage_retention, "_ledger_latest_by_request", lambda root: {})
    monkeypatch.setattr(
        storage_retention, "_purge_retention_batches", lambda root, base, now: {"purged": 0}
    )
    monkeypatch.setattr(storage_retention, "_LINEAGE_MEMO", {})
    return repo, base


def _tree(base: Path, rid: str) -> Path:
    request_dir = base / rid
    (request_dir / "worktree").mkdir(parents=True)
    (request_dir / "home").mkdir()
    (request_dir / "worktree" / "work.txt").write_text("unreplaced work", encoding="utf-8")
    return request_dir


def _card(repo: Path, task_id: str, status: str, worker: str, card: dict[str, Any]) -> None:
    card_scan._insert(repo, [(task_id, "code", status, worker, "", json.dumps(card))])


def _pin_unsealed_predecessor(repo: Path, rid: str) -> None:
    """A card rejected back to pending: its rework overlay reads the retained tree."""
    _card(repo, "T-1", "pending", "unclaimed", {"rework_predecessor": {"request_id": rid}})


# -- 1. lost work: a pinned rework predecessor in the unattributed step ----------------


def test_control_lineage_scan_pins_an_unsealed_rework_predecessor(
    managed: tuple[Path, Path],
) -> None:
    repo, _base = managed
    _pin_unsealed_predecessor(repo, _RID)

    protected, verified, pinned_by, _terminal, unfinished = (
        storage_retention._protected_attempt_ids(repo)
    )

    assert verified is True
    assert protected[_RID] == "rework_predecessor_retained"
    assert pinned_by[_RID] == ["T-1"] and "T-1" in unfinished
    # The hold ``cleanup_workspace`` re-asks ignores a rework_predecessor mention
    # (``_names_live_candidate``), so it is no second line of defence for this tree.
    assert workspace_cleanup_retry.live_candidate_hold(repo, _RID) == ""


def test_control_unattributed_keeps_the_pinned_tree_while_its_ledger_row_retains_it(
    managed: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = managed
    request_dir = _tree(base, _RID)
    _pin_unsealed_predecessor(repo, _RID)
    ledger = {_RID: {"state": _TERMINAL, "workspace_retained": True}}
    monkeypatch.setattr(storage_retention, "_ledger_latest_by_request", lambda root: ledger)

    result = storage_retention._janitor_unattributed(repo, base, _NOW)

    assert result["ok"] is True, result
    assert result["worktrees"]["kept"] == 1
    assert (request_dir / "worktree" / "work.txt").is_file()


def test_unattributed_sweep_keeps_a_tree_a_pending_card_pins_as_rework_predecessor(
    managed: tuple[Path, Path],
) -> None:
    repo, base = managed
    request_dir = _tree(base, _RID)
    _pin_unsealed_predecessor(repo, _RID)  # ledger is empty: no row for the request

    storage_retention._janitor_unattributed(repo, base, _NOW)

    assert (request_dir / "worktree" / "work.txt").is_file()


# -- 3. a hold reported as a failure ------------------------------------------------------


def test_control_unattributed_removes_an_unheld_old_tree_and_reports_ok(
    managed: tuple[Path, Path],
) -> None:
    repo, base = managed
    request_dir = _tree(base, _RID)

    result = storage_retention._janitor_unattributed(repo, base, _NOW)

    assert result["ok"] is True, result
    assert result["worktrees"]["removed"] == [_RID]
    assert not request_dir.exists()


def test_unattributed_sweep_treats_a_live_card_hold_as_a_keep_not_an_error(
    managed: tuple[Path, Path],
) -> None:
    repo, base = managed
    request_dir = _tree(base, _RID)
    _card(repo, "T-2", "processing", "claimed", {"launch_request_id": _RID})

    result = storage_retention._janitor_unattributed(repo, base, _NOW)

    assert (request_dir / "worktree" / "work.txt").is_file()  # the hold itself works
    assert result["ok"] is True, result["errors"]


# -- 3. one unreadable input stops independent sub-steps ----------------------------------


def _stale_deleting_entry(base: Path) -> Path:
    entry = base / workspace_cleanup_retry.DELETING_DIR_NAME / "gone-tree"
    entry.mkdir(parents=True)
    (entry / "leftover.bin").write_bytes(b"x" * 8)
    return entry


def test_control_unattributed_reclaims_a_stale_deleting_entry(
    managed: tuple[Path, Path],
) -> None:
    repo, base = managed
    entry = _stale_deleting_entry(base)

    result = storage_retention._janitor_unattributed(repo, base, _NOW)

    assert result["ok"] is True, result
    assert result["deleting"]["removed"] == ["gone-tree"]
    assert not entry.exists()


def test_unreadable_ledger_does_not_stop_the_deleting_and_batch_sub_steps(
    managed: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = managed
    entry = _stale_deleting_entry(base)

    def locked(_root: Path) -> dict[str, Any]:
        raise PermissionError("process ledger is locked")

    monkeypatch.setattr(storage_retention, "_ledger_latest_by_request", locked)

    storage_retention._janitor_unattributed(repo, base, _NOW)

    assert not entry.exists()


# -- riskiest branches no existing test covers (passing) ----------------------------------


def test_legacy_union_name_binds_the_first_70_characters_of_its_source() -> None:
    source = "s" * 90
    name = f"union_{source[:70]}_1234567890abcdef"

    assert storage_retention._combined_validation_key(name) == ("prefix", source[:70])
    assert storage_retention._is_live_combined_validation(name, {source: "live_worker"})
    assert not storage_retention._is_live_combined_validation(name, {"t" * 90: "live_worker"})
    assert not storage_retention._is_live_combined_validation(
        name, {source: "rework_predecessor_retained"}
    )
    digest_name = f"union2_{hashlib.sha256(source.encode()).hexdigest()[:32]}_1234567890abcdef"
    assert storage_retention._is_live_combined_validation(digest_name, {source: "live_worker"})
    assert storage_retention._combined_validation_key("union2_short_1234567890abcdef") is None


def test_delta_prune_refuses_and_keeps_every_delta_when_the_task_store_is_not_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    repo = (tmp_path / "bare").resolve()
    repo.mkdir()
    directory = worker_workspace.configured_runtime_root(repo) / "rework_deltas"
    directory.mkdir(parents=True)
    delta = directory / f"{'a' * 64}.json"
    delta.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(storage_retention, "_janitor_mtime", lambda path: _NOW - 30 * _HOUR)

    with pytest.raises(task_store.TaskStoreError):
        storage_retention._prune_decided_rework_deltas(repo, _NOW)

    assert delta.is_file()


def test_lineage_memo_reuses_verified_lineage_but_never_caches_unverified_lineage(
    managed: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _base = managed
    verified = {"flag": True}
    calls: list[Path] = []

    def scan(root: Path) -> tuple[Any, ...]:
        calls.append(root)
        return ({}, verified["flag"], {}, set(), set())

    monkeypatch.setattr(storage_retention, "_protected_attempt_ids", scan)

    storage_retention._janitor_protected_attempt_ids(repo)
    storage_retention._janitor_protected_attempt_ids(repo)
    assert len(calls) == 1  # unchanged store: the second sweep step reuses the scan

    verified["flag"] = False
    storage_retention._LINEAGE_MEMO.clear()
    storage_retention._janitor_protected_attempt_ids(repo)
    storage_retention._janitor_protected_attempt_ids(repo)
    assert len(calls) == 3  # unverified lineage is re-asked every time (fail closed)


def test_validation_step_takes_one_fresh_liveness_snapshot_per_reclaimed_union(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counted cost: 1 plan snapshot + 1 fresh snapshot per union tree it deletes."""
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    base = nf02725._base(repo)
    sources = [nf02725._rid(40 + number) for number in range(3)]
    unions = [
        nf02725._seed_tree(
            repo,
            f"union2_{hashlib.sha256(source.encode()).hexdigest()[:32]}_1234567890abcdef",
            pin=False,
        )
        for source in sources
    ]
    nf02725._wire(
        monkeypatch, tmp_path,
        {source: {"state": "exited", "task_id": "T-9", "pid": 1} for source in sources},
    )
    snapshots: list[int] = []
    real = storage_retention._janitor_liveness

    def counting(*args: Any, **kwargs: Any) -> dict[str, Any]:
        snapshots.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(storage_retention, "_janitor_liveness", counting)
    now = max(nf02725._mtime(union) for union in unions) + 1

    result = storage_retention._janitor_validation_trees(repo, base, now)

    assert result["removed_count"] == len(unions), result
    assert len(snapshots) <= len(unions) + 1


def test_unverified_lineage_in_a_repository_with_a_manifest_keeps_an_old_tree(
    managed: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub.repository_state import PROJECT_MANIFEST_REL

    repo, base = managed
    assert (repo / PROJECT_MANIFEST_REL).is_file()
    request_dir = _tree(base, _RID)  # ledger is empty: no row for the request
    monkeypatch.setattr(
        storage_retention, "_protected_attempt_ids", lambda root: ({}, False, {}, set(), set())
    )
    deleted: list[Path] = []
    monkeypatch.setattr(
        storage_retention, "cleanup_workspace", lambda root, path, home: deleted.append(path)
    )

    result = storage_retention._janitor_unattributed(repo, base, _NOW)

    assert result["ok"] is True, result
    assert result["worktrees"]["kept"] == 1
    assert result["worktrees"]["removed"] == []
    assert deleted == []
    assert (request_dir / "worktree" / "work.txt").is_file()


def test_a_hold_raised_at_delete_time_is_counted_as_kept_not_an_error(
    managed: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = managed
    request_dir = _tree(base, _RID)

    def held(root: Path, path: Path, home: Path) -> None:
        raise worker_workspace.WorkspaceError(
            storage_retention.LIVE_CANDIDATE_RETAINED_MARKER + "held"
        )

    monkeypatch.setattr(storage_retention, "cleanup_workspace", held)

    result = storage_retention._janitor_unattributed(repo, base, _NOW)

    assert result["ok"] is True, result
    assert result["worktrees"]["kept"] == 1
    assert result["worktrees"]["removed"] == []
    assert result["errors"] == []
    assert (request_dir / "worktree" / "work.txt").is_file()


def test_an_ordinary_delete_error_is_still_reported_and_fails_the_step(
    managed: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = managed
    request_dir = _tree(base, _RID)

    def broken(root: Path, path: Path, home: Path) -> None:
        raise OSError("disk on fire")

    monkeypatch.setattr(storage_retention, "cleanup_workspace", broken)

    result = storage_retention._janitor_unattributed(repo, base, _NOW)

    assert result["ok"] is False, result
    assert result["worktrees"]["removed"] == []
    assert result["worktrees"]["kept"] == 0
    assert len(result["errors"]) == 1 and "disk on fire" in result["errors"][0], result
    assert (request_dir / "worktree" / "work.txt").is_file()


def test_a_sweep_with_no_deletable_tree_does_not_read_the_card_lineage(
    managed: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = managed

    def unexpected(root: Path) -> None:
        raise RuntimeError("card lineage read")

    monkeypatch.setattr(storage_retention, "_janitor_protected_attempt_ids", unexpected)

    result = storage_retention._janitor_unattributed(repo, base, _NOW)

    assert result["ok"] is True, result
    assert result["worktrees"]["removed"] == []
