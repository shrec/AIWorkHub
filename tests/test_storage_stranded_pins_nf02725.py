"""NF-2026-02725: stranded worker trees and Source Graph base pins are reclaimed.

A request home whose record was pruned, whose metadata file is gone, whose
latest event has no state or whose pid cannot be proven dead kept its ~1 GB
``.sg-base-pin.*.sqlite`` forever, because the pin janitor located homes only
through the process log. The janitor now also walks the managed worktrees root;
every keep guard (live worker, review_ready, reviewer running) still applies,
and every tree the planner would remove is removed or carries a recorded reason.
Age is driven only through the injected ``now`` (utime is not used).
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import pytest

from aiworkhub import process_launcher, storage_retention, worktree_storage
from aiworkhub.worker_workspace import RUNTIME_ROOT_ENV, WORKTREE_ROOT_ENV

_PIN = ".sg-base-pin.64769.1234.1048576.1700000000000000000.sqlite"
_PIN_BYTES = 4096
_WAL_BYTES = 64
_TERMINAL = frozenset({"finished", "rejected", "blocked", "finalize_failed", "review_ready"})


def _rid(number: int) -> str:
    return f"{number:032x}"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # The repository-owned default root is the managed root under test.
    monkeypatch.delenv(WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.delenv(RUNTIME_ROOT_ENV, raising=False)
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    return root


def _base(repo: Path) -> Path:
    return repo / ".aiworkhub" / "runtime" / "worktrees"


def _seed_tree(repo: Path, rid: str, *, pin: bool = True) -> Path:
    request_dir = _base(repo) / rid
    runtime = request_dir / "home" / "task_mcp_worker_runtime"
    runtime.mkdir(parents=True)
    (request_dir / "worktree").mkdir()
    if pin:
        (runtime / _PIN).write_bytes(b"p" * _PIN_BYTES)
        (runtime / (_PIN + "-wal")).write_bytes(b"w" * _WAL_BYTES)
    (runtime / "keep.sqlite").write_bytes(b"k" * 16)
    return request_dir


def _pins(request_dir: Path) -> list[str]:
    return sorted(
        p.name for p in (request_dir / "home").rglob("*")
        if storage_retention._is_base_pin_artifact(p.name)
    )


def _mtime(request_dir: Path) -> float:
    return storage_retention._stranded_home_mtime(request_dir, request_dir / "home")


def _aged(*request_dirs: Path) -> float:
    newest = max(_mtime(request_dir) for request_dir in request_dirs)
    return newest + storage_retention.JANITOR_MIN_AGE_SECONDS + 1


def _write_metadata(tmp_path: Path, repo: Path, rid: str) -> Path:
    import json

    request_dir = _base(repo) / rid
    meta = tmp_path / f"{rid}.meta.json"
    meta.write_text(json.dumps({"workspace": {
        "repo": str(repo), "path": str(request_dir / "worktree"),
        "home": str(request_dir / "home"), "request_id": rid,
    }}), encoding="utf-8")
    return meta


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    latest: Mapping[str, Mapping[str, Any]],
    *,
    active: Iterable[str] = (),
    protected: Mapping[str, str] | None = None,
    dead: Callable[[int], bool] = lambda _pid: True,
    reviewing: Iterable[str] = (),
) -> None:
    log = tmp_path / "process.jsonl"
    log.write_text("", encoding="utf-8")
    active_ids = set(active)
    reviewing_ids = set(reviewing)

    class FakeManager:
        def __init__(self, repo: Path) -> None:
            self.process_log_path = log

        def _latest_by_request(self) -> Mapping[str, Mapping[str, Any]]:
            return latest

        def _active_request_ids(self, _latest: Any) -> set[str]:
            return set(active_ids)

        def _live_lens_reviewers(
            self, _latest: Any, _task: str, rid: str, **_kwargs: Any
        ) -> list[Any]:
            return [rid] if rid in reviewing_ids else []

    monkeypatch.setattr(process_launcher, "ProcessManager", FakeManager)
    monkeypatch.setattr(
        process_launcher, "_process_proven_dead", lambda pid, _ticks: dead(int(pid))
    )
    monkeypatch.setattr(process_launcher, "GC_CANDIDATE_PROCESS_STATES", _TERMINAL)
    monkeypatch.setattr(
        storage_retention,
        "_protected_attempt_ids",
        lambda _root: (dict(protected or {}), True, {}, set(), set()),
    )


def _stranded_reasons(result: Mapping[str, Any]) -> dict[str, str]:
    return {row["request_id"]: row["reason"] for row in result["stranded"]["skipped"]}


def test_metadata_deleted_and_stateless_tree_loses_pin_past_age_bound(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(1)
    request_dir = _seed_tree(repo, rid)
    missing_meta = tmp_path / f"{rid}.meta.json"  # the record's metadata file is gone
    latest = {rid: {"task_id": "T-1", "pid": 4242, "metadata_path": str(missing_meta)}}
    _wire(monkeypatch, tmp_path, latest)

    result = storage_retention._janitor_base_pins(repo, _base(repo), _aged(request_dir))

    assert result["ok"] is True, result
    assert _pins(request_dir) == []
    assert (request_dir / "home" / "task_mcp_worker_runtime" / "keep.sqlite").is_file()
    assert result["stranded"]["reclaimed_requests"] == 1
    assert result["bytes"] == _PIN_BYTES + _WAL_BYTES
    # The log-driven pass still names why it could not act.
    assert result["skipped_by_reason"] == {"process_not_terminal:unknown": 1}


def test_same_stateless_tree_younger_than_age_bound_keeps_pin(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(2)
    request_dir = _seed_tree(repo, rid)
    latest = {rid: {"task_id": "T-2", "pid": 4242,
                    "metadata_path": str(tmp_path / "gone.json")}}
    _wire(monkeypatch, tmp_path, latest)

    result = storage_retention._janitor_base_pins(repo, _base(repo), _mtime(request_dir))

    assert result["ok"] is True, result
    assert len(_pins(request_dir)) == 2
    assert result["bytes"] == 0
    assert _stranded_reasons(result) == {rid: "stranded_under_age"}


def test_record_missing_and_unprovable_pid_trees_lose_pins_past_age_bound(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone, unprovable, foreign = _rid(3), _rid(4), _rid(5)
    dirs = {rid: _seed_tree(repo, rid) for rid in (gone, unprovable, foreign)}
    # ``gone`` left the process log but its linked worktree points into this
    # repository's git dir; ``foreign`` has no provable owner.
    common = (tmp_path / "repo-git").resolve()
    (dirs[gone] / "worktree" / ".git").write_text(
        f"gitdir: {common / 'worktrees' / gone}\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        worktree_storage, "_git_common_dir", lambda _cwd: os.path.normcase(str(common))
    )
    latest = {unprovable: {
        "state": "finalize_failed", "task_id": "T-4", "pid": 77,
        "metadata_path": str(_write_metadata(tmp_path, repo, unprovable)),
    }}
    _wire(monkeypatch, tmp_path, latest, dead=lambda pid: pid != 77)

    result = storage_retention._janitor_base_pins(repo, _base(repo), _aged(*dirs.values()))

    assert result["ok"] is True, result
    assert _pins(dirs[gone]) == []
    assert _pins(dirs[unprovable]) == []
    assert len(_pins(dirs[foreign])) == 2
    assert result["stranded"]["reclaimed_requests"] == 2
    assert result["skipped_by_reason"] == {"process_alive": 1}
    assert _stranded_reasons(result) == {foreign: "owner_unverified"}


def test_live_worker_review_ready_and_reviewer_running_keep_pins(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ready, reviewed = _rid(6), _rid(7), _rid(8)
    dirs = {rid: _seed_tree(repo, rid) for rid in (live, ready, reviewed)}
    latest = {
        live: {"state": "running", "task_id": "T-6", "pid": 6},
        ready: {"state": "review_ready", "task_id": "T-7", "pid": 7},
        reviewed: {"state": "finished", "task_id": "T-8", "pid": 8},
    }
    _wire(
        monkeypatch, tmp_path, latest,
        active={live}, protected={live: "live_worker"}, reviewing={reviewed},
    )

    # Old enough that only the keep guards can hold the pins.
    result = storage_retention._janitor_base_pins(repo, _base(repo), _aged(*dirs.values()))

    assert result["ok"] is True, result
    assert result["bytes"] == 0 and result["removed"] == 0
    for request_dir in dirs.values():
        assert len(_pins(request_dir)) == 2
    assert _stranded_reasons(result) == {
        live: "process_alive", ready: "review_ready", reviewed: "reviewer_running",
    }


def test_hardlinked_pin_is_unlinked_and_counts_zero_reclaimed_bytes(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(9)
    request_dir = _seed_tree(repo, rid, pin=False)
    canonical = tmp_path / "canonical.sqlite"
    canonical.write_bytes(b"c" * _PIN_BYTES)
    pin = request_dir / "home" / "task_mcp_worker_runtime" / _PIN
    try:
        os.link(canonical, pin)
    except (OSError, NotImplementedError) as exc:  # capability probe, not a stub
        pytest.skip(f"hard links unsupported here: {type(exc).__name__}")
    assert os.lstat(pin).st_nlink == 2
    # Terminal and proven dead, metadata gone: reclaimed without any age.
    latest = {rid: {"state": "finished", "task_id": "T-9", "pid": 9}}
    _wire(monkeypatch, tmp_path, latest)

    result = storage_retention._janitor_base_pins(repo, _base(repo), _mtime(request_dir))

    assert result["ok"] is True, result
    assert not pin.exists()
    assert result["stranded"]["removed"] == 1
    assert result["stranded"]["bytes"] == 0
    assert result["bytes"] == 0
    assert canonical.read_bytes() == b"c" * _PIN_BYTES
    assert os.lstat(canonical).st_nlink == 1


def test_every_planned_removal_is_removed_or_carries_a_recorded_reason(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _base(repo)
    ids = ("gone0", "skipped0", "orphan0")
    for wt_id in ids:
        (base / wt_id / "worktree").mkdir(parents=True)
    scan = {"base": str(base), "worktrees": [
        {
            "id": wt_id, "class": worktree_storage.CLASS_REMOVABLE_SAFE,
            "size_bytes": 100 * (index + 1), "modified_at_epoch": 0.0,
            "ownership_source": "", "owner_task_id": "",
        }
        for index, wt_id in enumerate(ids)
    ]}
    monkeypatch.setattr(
        storage_retention, "_protected_attempt_ids",
        lambda _root: ({}, True, {}, set(), set()),
    )
    monkeypatch.setattr(
        storage_retention, "_terminal_needfix_task_ids", lambda _root: (set(), True)
    )
    plan = storage_retention.plan_worktree_reclaim(
        repo, scan, min_age_days=1, max_bytes=10**12, current_bytes=0, now=1.0e9,
    )
    planned = {str(wt["id"]) for wt in plan["would_remove"]}
    assert planned == set(ids)

    log = tmp_path / "process.jsonl"
    log.write_text("", encoding="utf-8")
    latest = {
        "gone0": {"state": "finished", "workspace_retained": True},
        "skipped0": {"state": "finished", "workspace_retained": True},
    }

    class FakeManager:
        def __init__(self, repo: Path) -> None:
            self.process_log_path = log

        def _gc_finalized_workspaces(self) -> dict[str, Any]:
            shutil.rmtree(base / "gone0")
            self._last_gc_keep_reasons = {
                "skipped0": "task_lookup_failed:card store offline",
            }
            return {"gc_scanned": 2, "gc_cleaned": 1, "gc_skipped": 1}

        def _latest_by_request(self) -> Mapping[str, Mapping[str, Any]]:
            return latest

    monkeypatch.setattr(process_launcher, "ProcessManager", FakeManager)

    result = storage_retention._janitor_worktrees(repo, base)

    kept = result["kept"]
    recorded = {row["id"]: row["reason"] for row in kept["trees"]}
    for wt_id in planned:
        assert not (base / wt_id).exists() or wt_id in recorded, wt_id
    assert recorded == {
        "orphan0": "not_in_process_log",
        "skipped0": "task_lookup_failed:card store offline",
    }
    assert kept["by_reason"] == {"not_in_process_log": 1, "task_lookup_failed": 1}
    assert result["gc_cleaned"] == 1


def test_zero_argument_gc_override_records_no_reasons_and_still_accounts(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The historical ``_gc_finalized_workspaces(self)`` signature (overrides,
    # stubs, monkeypatches) must keep working: the janitor never passes a
    # keyword, and a GC that records no keep reasons degrades to the derived one.
    base = _base(repo)
    for wt_id in ("logged0", "orphan0", "retained0"):
        (base / wt_id / "worktree").mkdir(parents=True)
    log = tmp_path / "process.jsonl"
    log.write_text("", encoding="utf-8")
    monkeypatch.setattr(process_launcher, "GC_CANDIDATE_PROCESS_STATES", _TERMINAL)
    latest = {
        "logged0": {"state": "running", "task_id": "T-L"},
        "retained0": {"state": "finished", "task_id": "T-R", "workspace_retained": True},
    }
    calls: list[str] = []

    class LegacyManager:
        def __init__(self, repo: Path) -> None:
            self.process_log_path = log

        def _gc_finalized_workspaces(self) -> dict[str, Any]:
            calls.append("gc")
            return {"gc_scanned": 0, "gc_cleaned": 0, "gc_skipped": 0}

        def _latest_by_request(self) -> Mapping[str, Mapping[str, Any]]:
            return latest

    monkeypatch.setattr(process_launcher, "ProcessManager", LegacyManager)

    result = storage_retention._janitor_worktrees(repo, base)

    assert calls == ["gc"]
    assert {k: result[k] for k in ("gc_scanned", "gc_cleaned", "gc_skipped")} == {
        "gc_scanned": 0, "gc_cleaned": 0, "gc_skipped": 0,
    }
    recorded = {row["id"]: row["reason"] for row in result["kept"]["trees"]}
    assert recorded == {
        "orphan0": "not_in_process_log",
        "logged0": storage_retention._gc_keep_reason(
            latest["logged0"], process_launcher.GC_CANDIDATE_PROCESS_STATES
        ),
        # Retained terminal tree, but the GC recorded nothing: liveness was
        # never probed, so the reason must not claim process_alive.
        "retained0": "keep_reason_unrecorded",
    }
    assert result["kept"]["count"] == 3


def test_storage_status_names_kept_bytes_per_reason_and_largest_trees() -> None:
    plan = {
        "would_keep": [
            {"id": "a", "size_bytes": 5},
            {"id": "b", "size_bytes": 50},
            {"id": "c", "size_bytes": 7},
        ],
        "protection_reasons": {"a": "live_worker", "b": "under_age"},
    }

    summary = storage_retention.summarize_kept_bytes(plan, limit=2)

    assert summary["kept_by_reason"] == {
        "live_worker": {"count": 1, "bytes": 5},
        "protected": {"count": 1, "bytes": 7},
        "under_age": {"count": 1, "bytes": 50},
    }
    assert [row["id"] for row in summary["largest_kept"]] == ["b", "c"]


def test_janitor_sweep_walks_its_root_but_a_direct_call_walks_none(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(10)
    request_dir = _seed_tree(repo, rid)
    latest = {rid: {"task_id": "T-10", "pid": 4242,
                    "metadata_path": str(tmp_path / "gone.json")}}
    _wire(monkeypatch, tmp_path, latest)
    aged = _aged(request_dir)

    # A direct call is given no root: the stranded home is not walked.
    direct = storage_retention._janitor_base_pins(repo)
    assert "stranded" not in direct
    assert len(_pins(request_dir)) == 2

    for name in ("_janitor_worktrees", "_janitor_logs", "_janitor_records",
                 "_janitor_task_store"):
        monkeypatch.setattr(storage_retention, name, lambda root: {"ok": True})
    monkeypatch.setattr(storage_retention, "_prune_decided_rework_deltas",
                        lambda *_a: {"ok": True})
    monkeypatch.setattr(storage_retention, "_janitor_unattributed", lambda *_a: {"ok": True})
    monkeypatch.setattr(storage_retention, "_janitor_registrations", lambda *_a: {"ok": True})
    monkeypatch.setattr(storage_retention, "_janitor_scratch", lambda *_a: {"ok": True})
    # NF-2026-02727's whole-tree step is exercised in its own test file.
    monkeypatch.setattr(storage_retention, "_janitor_orphan_trees", lambda *_a: {"ok": True})
    monkeypatch.setattr(storage_retention, "_clear_janitor_step_needfix",
                        lambda *_a, **_k: None)
    monkeypatch.setattr(storage_retention, "_file_worktree_failure_needfix",
                        lambda *_a, **_k: None)
    monkeypatch.setattr(storage_retention, "_file_janitor_needfix", lambda *_a, **_k: None)

    result = storage_retention._run_repository_cleanup(repo, base=_base(repo), now=aged)

    assert result["base_pins"]["stranded"]["reclaimed_requests"] == 1, result["base_pins"]
    assert _pins(request_dir) == []
    # The sweep scope does not outlive the sweep.
    assert storage_retention._janitor_sweep_scope() == (None, None)


def test_owner_check_normalizes_git_common_dir_separators_and_case(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(11)
    request_dir = _seed_tree(repo, rid)
    common = (tmp_path / "repo-git").resolve()
    (request_dir / "worktree" / ".git").write_text(
        f"gitdir: {common / 'worktrees' / rid}\n", encoding="utf-8"
    )
    # git prints forward slashes (``D:/...``) on Windows; letter case only
    # differs where the platform's paths are case-insensitive.
    printed = str(common).replace(os.sep, "/")
    if os.path.normcase("A") == "a":
        printed = printed.swapcase()
    monkeypatch.setattr(worktree_storage, "_git_common_dir", lambda _cwd: printed)
    _wire(monkeypatch, tmp_path, {})

    result = storage_retention._janitor_base_pins(repo, _base(repo), _aged(request_dir))

    assert result["ok"] is True, result
    assert _pins(request_dir) == []
    assert result["stranded"]["reclaimed_requests"] == 1
    assert _stranded_reasons(result) == {}


def test_oversized_git_file_is_not_proof_of_ownership(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(12)
    request_dir = _seed_tree(repo, rid)
    common = (tmp_path / "repo-git").resolve()
    line = f"gitdir: {common / 'worktrees' / rid}\n".encode("utf-8")
    (request_dir / "worktree" / ".git").write_bytes(line + b"#" * (5000 - len(line)))
    assert (request_dir / "worktree" / ".git").stat().st_size == 5000
    monkeypatch.setattr(
        worktree_storage, "_git_common_dir", lambda _cwd: os.path.normcase(str(common))
    )
    _wire(monkeypatch, tmp_path, {})

    result = storage_retention._janitor_base_pins(repo, _base(repo), _aged(request_dir))

    assert result["ok"] is True, result
    assert len(_pins(request_dir)) == 2
    assert result["bytes"] == 0
    assert _stranded_reasons(result) == {rid: "owner_unverified"}


def test_write_to_existing_wal_sidecar_keeps_pin_under_age(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    rid = _rid(13)
    request_dir = _seed_tree(repo, rid)
    latest = {rid: {"task_id": "T-13", "pid": 4242,
                    "metadata_path": str(tmp_path / "gone.json")}}
    _wire(monkeypatch, tmp_path, latest)
    baseline = _mtime(request_dir)
    wal = request_dir / "home" / "task_mcp_worker_runtime" / (_PIN + "-wal")
    dirs = (request_dir, request_dir / "home", wal.parent)
    dir_mtimes = [os.lstat(path).st_mtime for path in dirs]
    # Rewrite only the existing sidecar (no directory entry changes) until
    # the filesystem's mtime granularity records it as newer than everything.
    for _ in range(60):
        wal.write_bytes(b"x" * _WAL_BYTES)
        if wal.stat().st_mtime > baseline:
            break
        time.sleep(0.05)
    wal_mtime = wal.stat().st_mtime
    assert wal_mtime > baseline
    assert [os.lstat(path).st_mtime for path in dirs] == dir_mtimes
    # Every directory is past the age bound; the sidecar write is not.
    now = baseline + storage_retention.JANITOR_MIN_AGE_SECONDS + (wal_mtime - baseline) / 2

    result = storage_retention._janitor_base_pins(repo, _base(repo), now)

    assert result["ok"] is True, result
    assert len(_pins(request_dir)) == 2
    assert result["bytes"] == 0
    assert _stranded_reasons(result) == {rid: "stranded_under_age"}


def test_stranded_home_scan_is_bounded_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_dir = tmp_path / "req"
    runtime = request_dir / "home" / "task_mcp_worker_runtime"
    runtime.mkdir(parents=True)
    for index in range(3):
        (runtime / f"f{index}").write_bytes(b"x")
    monkeypatch.setattr(storage_retention, "_BASE_PIN_SCAN_MAX_ENTRIES", 4)
    # home holds 1 entry (the runtime dir) and runtime 3 files: 4 fit the cap.
    storage_retention._stranded_home_mtime(request_dir, request_dir / "home")
    (runtime / "f3").write_bytes(b"x")
    with pytest.raises(OSError, match="home_scan_truncated"):
        storage_retention._stranded_home_mtime(request_dir, request_dir / "home")
