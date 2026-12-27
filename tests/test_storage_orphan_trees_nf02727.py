"""NF-2026-02727: orphaned and long-blocked worker trees are reclaimed whole.

A tree whose request record (metadata file) is gone was invisible to the
workspace GC, which finds a home only through that record; a blocked card's
failed candidate was kept forever. The janitor's ``orphan_trees`` step now
reclaims such a tree whole once no live process or reviewer owns it, its card
is closed or unknown (or, for a blocked candidate, its rework is carried by a
sealed delta) and it is past the age bound; every kept tree carries a named
reason. The storage status and the stranded-recovery report count them with
their bytes, and request records are never deleted while a tree exists.
Age is driven only through the injected ``now`` (utime is not used).
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import (
    storage_observability,
    storage_retention,
    task_store,
    terminal_log_retention,
    worktree_storage,
)
from aiworkhub.rework_delta_artifact import seal_rework_delta_artifact

try:  # the NF-2026-02725 fixtures are imported, never copied
    from tests import test_storage_stranded_pins_nf02725 as nf02725
except ImportError:  # pragma: no cover - rootdir-relative test imports
    import test_storage_stranded_pins_nf02725 as nf02725  # type: ignore[no-redef]

repo = nf02725.repo
_base, _seed_tree, _aged, _rid = nf02725._base, nf02725._seed_tree, nf02725._aged, nf02725._rid
_write_metadata, _wire = nf02725._write_metadata, nf02725._wire

_BLOCKED = "blocked_terminal_candidate_retained"


def _cards(
    monkeypatch: pytest.MonkeyPatch,
    *,
    protected: dict[str, str] | None = None,
    unfinished: set[str] | None = None,
    verified: bool = True,
) -> None:
    """Card lineage as ``_protected_attempt_ids`` reports it."""
    monkeypatch.setattr(
        storage_retention,
        "_protected_attempt_ids",
        lambda _root: (dict(protected or {}), verified, {}, set(), set(unfinished or ())),
    )


def _gone(tmp_path: Path, rid: str, **event: Any) -> dict[str, Any]:
    """A ledger row whose metadata file no longer exists."""
    return {"state": "finished", "task_id": f"T-{rid[-4:]}", "pid": 4242,
            "metadata_path": str(tmp_path / f"{rid}.gone.json"), **event}


def _sweep(repo: Path, now: float) -> dict[str, Any]:
    return storage_retention._janitor_orphan_trees(repo, _base(repo), now)


def _kept(result: dict[str, Any]) -> dict[str, str]:
    return {row["id"]: row["reason"] for row in result["kept"]}


def test_orphan_tree_is_reclaimed_whole_past_the_age_bound(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(101)
    request_dir = _seed_tree(repo, rid)
    _wire(monkeypatch, tmp_path, {rid: _gone(tmp_path, rid)})

    result = _sweep(repo, _aged(request_dir))

    assert result["ok"] is True, result
    assert not (request_dir / "worktree").exists()
    assert not (request_dir / "home").exists()
    assert [row["id"] for row in result["removed"]] == [rid]
    assert result["removed"][0]["reason"] == "orphan_reclaimable"
    assert result["bytes"] > 0
    assert result["kept"] == []


def test_tree_touched_between_scan_and_delete_is_a_named_keep(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(102)
    request_dir = _seed_tree(repo, rid)
    _wire(monkeypatch, tmp_path, {rid: _gone(tmp_path, rid)})
    now = _aged(request_dir)
    # Idle at the scan; touched just before the delete re-proves the age (janitor pool).
    monkeypatch.setattr(
        storage_retention, "_stranded_home_mtime",
        lambda _dir, _home: now if threading.current_thread().name.startswith(
            "aiworkhub-janitor") else now - 10**8,
    )

    result = _sweep(repo, now)

    assert result["ok"] is True, result
    assert result["removed"] == [] and result["errors"] == []
    assert _kept(result) == {rid: "touched_since_scan"}
    assert (request_dir / "home").is_dir()


def test_every_kept_orphan_carries_a_named_reason(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, open_card, young, reviewed, ready = (_rid(n) for n in range(111, 116))
    with_record, rowless = _rid(116), _rid(117)
    dirs = {rid: _seed_tree(repo, rid) for rid in
            (live, open_card, young, reviewed, ready, with_record, rowless)}
    latest = {
        live: _gone(tmp_path, live, state="running"),
        open_card: _gone(tmp_path, open_card, task_id="T-open"),
        young: _gone(tmp_path, young),
        reviewed: _gone(tmp_path, reviewed),
        ready: _gone(tmp_path, ready, state="review_ready"),
        # A retained terminal row with its record is the workspace GC's
        # (NF-2026-03278: an unretained one is reclaimed here).
        with_record: _gone(tmp_path, with_record, workspace_retained=True,
                           metadata_path=str(_write_metadata(tmp_path, repo, with_record))),
    }
    _wire(monkeypatch, tmp_path, latest, active={live}, reviewing={reviewed})
    _cards(monkeypatch, unfinished={"T-open"})
    aged = _aged(*dirs.values())
    # ``young`` was touched after every other tree: its idle age is under the bound.
    young_now = storage_retention._stranded_home_mtime(dirs[young], dirs[young] / "home")
    monkeypatch.setattr(
        storage_retention, "_stranded_home_mtime",
        lambda request_dir, home: aged if request_dir.name == young else young_now - 10**6,
    )

    result = _sweep(repo, aged)

    assert result["ok"] is True, result
    assert result["removed"] == []
    assert _kept(result) == {
        live: "process_alive",
        open_card: "unfinished_card_attempt",
        young: "under_age",
        reviewed: "reviewer_running",
        ready: "review_ready",
    }
    assert result["kept_by_reason"]["process_alive"] == 1
    # A tree whose record exists belongs to the workspace GC; one with no ledger
    # row to the unattributed step: neither is judged (or deleted) here.
    for request_dir in dirs.values():
        assert (request_dir / "home").is_dir()


def test_unverified_card_lineage_keeps_every_orphan(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(121)
    request_dir = _seed_tree(repo, rid)
    _wire(monkeypatch, tmp_path, {rid: _gone(tmp_path, rid)})
    _cards(monkeypatch, verified=False)

    result = _sweep(repo, _aged(request_dir))

    assert _kept(result) == {rid: "protection_unverified"}
    assert (request_dir / "worktree").is_dir()


def test_partial_scan_deletes_nothing(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(131)
    request_dir = _seed_tree(repo, rid)
    _wire(monkeypatch, tmp_path, {rid: _gone(tmp_path, rid)})
    monkeypatch.setattr(
        storage_retention, "_managed_request_dirs",
        lambda _base: ([(rid, request_dir, False)], True),
    )

    result = _sweep(repo, _aged(request_dir))

    assert result["scan_truncated"] is True
    assert _kept(result) == {rid: "scan_truncated"}
    assert (request_dir / "worktree").is_dir()


def test_no_process_log_reclaims_nothing_with_a_named_reason(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(141)
    request_dir = _seed_tree(repo, rid)
    _wire(monkeypatch, tmp_path, {rid: _gone(tmp_path, rid)})
    (tmp_path / "process.jsonl").unlink()

    result = _sweep(repo, _aged(request_dir))

    assert result["ok"] is True
    assert result["refused"] == "process_log_absent"
    assert (request_dir / "worktree").is_dir()


def _seal_delta(repo: Path, rid: str, task_id: str) -> str:
    """Seal a rework delta with the owner's sealer; return its digest."""
    sealed = seal_rework_delta_artifact(
        repo, task_id, rid, 1, [("src/changed.py", b"carried rework\n")],
        repo / ".aiworkhub" / "runtime" / "rework_deltas",
    )
    return sealed["digest"]


def test_blocked_candidate_is_reclaimable_only_with_a_sealed_referenced_delta(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    carried, uncarried = _rid(151), _rid(152)
    dirs = {rid: _seed_tree(repo, rid) for rid in (carried, uncarried)}
    latest = {
        rid: {"state": "blocked", "task_id": f"T-{rid[-3:]}", "pid": 9,
              "metadata_path": str(_write_metadata(tmp_path, repo, rid))}
        for rid in dirs
    }
    _wire(monkeypatch, tmp_path, latest)
    _cards(monkeypatch, protected={rid: _BLOCKED for rid in dirs},
           unfinished={event["task_id"] for event in latest.values()})
    digest = _seal_delta(repo, carried, latest[carried]["task_id"])
    monkeypatch.setattr(task_store, "referenced_rework_delta_digests", lambda _root: {digest})

    result = _sweep(repo, _aged(*dirs.values()))

    assert result["ok"] is True, result
    assert [row["id"] for row in result["removed"]] == [carried]
    assert result["removed"][0]["reason"] == "blocked_candidate_reclaimable"
    assert not (dirs[carried] / "worktree").exists()
    assert _kept(result) == {uncarried: "blocked_without_sealed_delta"}
    assert (dirs[uncarried] / "worktree").is_dir()


def test_unreferenced_or_tampered_delta_does_not_carry_a_blocked_tree(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(161)
    request_dir = _seed_tree(repo, rid)
    latest = {rid: {"state": "blocked", "task_id": "T-161", "pid": 9,
                    "metadata_path": str(_write_metadata(tmp_path, repo, rid))}}
    _wire(monkeypatch, tmp_path, latest)
    _cards(monkeypatch, protected={rid: _BLOCKED}, unfinished={"T-161"})
    digest = _seal_delta(repo, rid, "T-161")
    aged = _aged(request_dir)

    # Unreferenced: the delta prune may remove it, so it carries nothing.
    monkeypatch.setattr(task_store, "referenced_rework_delta_digests", lambda _root: set())
    assert _kept(_sweep(repo, aged)) == {rid: "blocked_without_sealed_delta"}

    # Referenced but tampered: the owner's verifier refuses it.
    artifact = repo / ".aiworkhub" / "runtime" / "rework_deltas" / f"{digest}.json"
    tampered = artifact.read_bytes().replace(b'"claim_epoch": 1', b'"claim_epoch": 2')
    assert tampered != artifact.read_bytes()
    artifact.write_bytes(tampered)
    monkeypatch.setattr(task_store, "referenced_rework_delta_digests", lambda _root: {digest})
    assert _kept(_sweep(repo, aged)) == {rid: "blocked_without_sealed_delta"}
    assert (request_dir / "worktree").is_dir()


def test_janitor_sweep_runs_the_orphan_step_on_its_own_root(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(171)
    request_dir = _seed_tree(repo, rid)
    _wire(monkeypatch, tmp_path, {rid: _gone(tmp_path, rid)})
    for name in ("_janitor_worktrees", "_janitor_logs", "_janitor_records",
                 "_janitor_task_store", "_janitor_base_pins", "_janitor_validation_trees"):
        monkeypatch.setattr(storage_retention, name, lambda root: {"ok": True})
    for name in ("_prune_decided_rework_deltas", "_janitor_unattributed",
                 "_janitor_registrations", "_janitor_scratch"):
        monkeypatch.setattr(storage_retention, name, lambda *_a: {"ok": True})
    for name in ("_clear_janitor_step_needfix", "_file_worktree_failure_needfix",
                 "_file_janitor_needfix"):
        monkeypatch.setattr(storage_retention, name, lambda *_a, **_k: None)

    # A direct call is given no root: nothing is walked.
    assert storage_retention._janitor_orphan_trees(repo)["refused"] == "managed_root_unscoped"

    result = storage_retention._run_repository_cleanup(
        repo, base=_base(repo), now=_aged(request_dir)
    )

    assert [row["id"] for row in result["orphan_trees"]["removed"]] == [rid]
    assert not request_dir.exists() or not any(request_dir.iterdir())


def test_status_and_recovery_count_orphan_trees_with_their_bytes(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reclaimable, kept = _rid(181), _rid(182)
    dirs = {rid: _seed_tree(repo, rid) for rid in (reclaimable, kept)}
    latest = {rid: _gone(tmp_path, rid) for rid in dirs}
    _wire(monkeypatch, tmp_path, latest, active={kept})

    report = storage_retention.orphan_tree_report(
        repo, base=_base(repo), sizes={reclaimable: 1000, kept: 300}, now=_aged(*dirs.values())
    )

    assert report["count"] == 2 and report["bytes"] == 1300
    assert report["reclaimable_count"] == 1 and report["reclaimable_bytes"] == 1000
    assert report["by_reason"] == {
        "orphan_reclaimable": {"count": 1, "bytes": 1000},
        "process_alive": {"count": 1, "bytes": 300},
    }
    # A tree the caller did not measure is measured, never counted as 0 B.
    measured = storage_retention.orphan_tree_report(repo, base=_base(repo), now=0.0)
    assert measured["bytes"] == sum(
        worktree_storage.directory_size_bytes(request_dir) for request_dir in dirs.values()
    )

    # The operator's stranded recovery lists them too (dry run, nothing moves).
    common = str((tmp_path / "repo-git").resolve())
    monkeypatch.setattr(worktree_storage, "_git_common_dir", lambda _cwd: common)
    monkeypatch.setattr(storage_retention, "_recorded_heads", lambda *_a: {})
    recovery = storage_retention.recover_stranded_worktrees(repo, base=_base(repo))
    assert recovery["orphan_trees"]["count"] == 2
    assert recovery["orphan_trees"]["bytes"] > 0
    assert all(request_dir.is_dir() for request_dir in dirs.values())


def test_dashboard_safe_reclaimable_includes_orphans_without_double_counting(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(191)
    request_dir = _seed_tree(repo, rid)
    overlay = request_dir / "home" / "candidate_source_graph_0123456789abcdef.sqlite"
    overlay.write_bytes(b"o" * 512)
    _wire(monkeypatch, tmp_path, {rid: _gone(tmp_path, rid)})
    monkeypatch.setattr(storage_retention, "JANITOR_MIN_AGE_SECONDS", -1)
    scan = {"worktrees": [{"id": rid, "size_bytes": 7000, "path": str(request_dir)}]}

    report, composition = storage_observability._orphan_and_composition(
        repo, scan, {"would_remove": []}
    )
    assert report["reclaimable_unplanned_bytes"] == 7000

    planned = {"would_remove": [{"id": rid, "class": worktree_storage.CLASS_REMOVABLE_SAFE}]}
    report, _ = storage_observability._orphan_and_composition(repo, scan, planned)
    assert report["reclaimable_unplanned_bytes"] == 0

    # Why a reviewer tree is larger: pins and the derived overlay, measured.
    (largest,) = composition["largest"]
    assert largest["base_pin_bytes"] == nf02725._PIN_BYTES + nf02725._WAL_BYTES
    assert largest["candidate_overlay_bytes"] == 512
    assert largest["home_other_bytes"] == 16
    assert "candidate_source_graph overlay" in composition["explanation"]
    # The derived copy is one the NF-2026-02725 pin reclaim drops.
    assert storage_retention._is_base_pin_artifact(overlay.name)


# -- request records are never deleted while a tree exists --------------------


def _record(repo: Path, rid: str) -> Path:
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    process_root.mkdir(parents=True, exist_ok=True)
    record = process_root / f"{rid}{terminal_log_retention._ALL_OWNED_SUFFIXES[0]}"
    record.write_text("{}", encoding="utf-8")
    return record


def _item(record: Path, rid: str) -> dict[str, Any]:
    info = record.stat()
    return {"request_id": rid, "files": [{
        "name": record.name, "size_bytes": info.st_size, "mtime_ns": info.st_mtime_ns,
    }]}


@pytest.mark.parametrize("part", ["worktree", "home"])
def test_direct_delete_keeps_records_while_tree_exists(repo: Path, part: str) -> None:
    rid = _rid(201)
    record = _record(repo, rid)
    (_base(repo) / rid / part).mkdir(parents=True)

    outcome = terminal_log_retention._delete_candidates(repo, [_item(record, rid)], workers=1)

    assert outcome["deleted"] == 0
    assert outcome["errors"] == [
        {"request_id": rid, "reason": terminal_log_retention.WORKSPACE_PRESENT_REASON}
    ]
    assert record.is_file()


def test_quarantine_keeps_records_while_tree_exists(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(202)
    record = _record(repo, rid)
    (_base(repo) / rid / "worktree").mkdir(parents=True)
    batches = tmp_path / "batches"
    batches.mkdir()
    monkeypatch.setattr(terminal_log_retention, "_candidate_payload",
                        lambda _root: {"preview_digest": "d", "candidates": [_item(record, rid)]})
    monkeypatch.setattr(terminal_log_retention, "_repo_id", lambda _root: "repo-test")
    monkeypatch.setattr(terminal_log_retention, "_quarantine_root", lambda _root: batches)
    monkeypatch.setattr(terminal_log_retention, "_atomic_json",
                        lambda path, value: Path(path).write_text(json.dumps(value)))
    monkeypatch.setattr(terminal_log_retention, "_append_audit", lambda *_a: None)

    result = terminal_log_retention.quarantine(repo, preview_digest="d", confirm=True)

    assert result["quarantined"] == 0 and result["no_op"] is True
    assert record.is_file()


def test_purge_keeps_quarantined_records_while_tree_exists(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(203)
    batch = tmp_path / "batch"
    (batch / rid).mkdir(parents=True)
    (batch / rid / "held.request.json").write_text("{}", encoding="utf-8")
    (_base(repo) / rid / "home").mkdir(parents=True)
    manifest = {"restore_deadline": "2000-01-01T00:00:00+00:00",
                "items": [{"request_id": rid, "state": "quarantined"}]}
    monkeypatch.setattr(terminal_log_retention, "_batch", lambda *_a: batch)
    monkeypatch.setattr(terminal_log_retention, "_manifest", lambda *_a: manifest)
    monkeypatch.setattr(terminal_log_retention, "_repo_id", lambda _root: "repo-test")

    result = terminal_log_retention._purge_batch(repo, "b", honour_deadline=False)

    assert result["purged"] is False
    assert result["held"] == f"{terminal_log_retention.WORKSPACE_PRESENT_REASON}:{rid}"
    assert (batch / rid / "held.request.json").is_file()
