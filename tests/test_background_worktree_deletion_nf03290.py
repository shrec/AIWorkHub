"""NF-2026-03290: a finished worktree is renamed aside and deleted in the background."""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import storage_retention, workspace_cleanup_retry as retry
from aiworkhub import worker_workspace
from aiworkhub.worker_workspace import WorkspaceError

SRC = Path(__file__).resolve().parents[1] / "src" / "aiworkhub"


def _tree(base: Path, name: str = "req1") -> tuple[Path, Path, Path]:
    root = base / name
    (root / "worktree" / "sub").mkdir(parents=True)
    (root / "home").mkdir()
    (root / "worktree" / "sub" / "file.txt").write_text("x", encoding="utf-8")
    return root, root / "worktree", root / "home"


def _remove(target: Path) -> None:
    import shutil

    shutil.rmtree(target)


def _call(repo: Path, path: Path, home: Path, **kwargs: Any) -> Any:
    return retry.remove_request_workspace(
        repo, path, home, admin_dir=kwargs.pop("admin_dir", lambda: None),
        remove=kwargs.pop("remove", _remove), error=WorkspaceError, **kwargs,
    )


def test_background_moves_aside_and_deletes_on_thread(tmp_path: Path) -> None:
    root, path, home = _tree(tmp_path / "wt")
    admin = tmp_path / "admin"
    admin.mkdir()
    gate = threading.Event()
    seen: list[Path] = []

    def slow_remove(target: Path) -> None:
        if target == admin:
            _remove(target)
            return
        seen.append(target)
        assert gate.wait(10)
        _remove(target)

    residue = _call(
        tmp_path, path, home, remove=slow_remove, admin_dir=lambda: admin,
        background=True, prepare_removal=lambda tree: None,
    )
    assert residue is None
    assert not root.exists() and not admin.exists()  # path and registration gone at return
    holding = root.parent / ".deleting"
    moved = [entry for entry in holding.iterdir()]
    assert len(moved) == 1 and moved[0].name.startswith("req1-")
    assert (moved[0] / "worktree" / "sub" / "file.txt").is_file()  # files still there
    gate.set()
    assert retry.wait_for_background_deletions(10)
    assert not holding.exists()  # removed once empty
    assert seen and seen[0].parent == holding


def test_default_stays_synchronous(tmp_path: Path) -> None:
    root, path, home = _tree(tmp_path / "wt")
    assert _call(tmp_path, path, home) is None
    assert not root.exists() and not (root.parent / ".deleting").exists()


def test_background_without_prepare_is_synchronous(tmp_path: Path) -> None:
    root, path, home = _tree(tmp_path / "wt")
    assert _call(tmp_path, path, home, background=True) is None
    assert not root.exists() and not (root.parent / ".deleting").exists()


def test_rename_failure_falls_back_to_synchronous_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, path, home = _tree(tmp_path / "wt")

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise PermissionError("held")

    monkeypatch.setattr(retry.os, "replace", refuse)
    calls: list[Path] = []

    def remove(target: Path) -> None:
        calls.append(target)
        _remove(target)

    assert _call(
        tmp_path, path, home, remove=remove, background=True,
        prepare_removal=lambda tree: None,
    ) is None
    assert calls == [root] and not root.exists()


def test_rename_failure_keeps_the_residue_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, path, home = _tree(tmp_path / "wt")
    monkeypatch.setattr(
        retry.os, "replace", lambda *a, **k: (_ for _ in ()).throw(PermissionError("held"))
    )
    monkeypatch.setattr(retry, "_sleep", lambda _s: None)

    def locked(target: Path) -> None:
        error = PermissionError(13, "locked", str(target / "file.txt"))
        error.winerror = 32  # type: ignore[attr-defined]
        raise error

    residue = _call(
        tmp_path, path, home, remove=locked, background=True,
        prepare_removal=lambda tree: None,
    )
    assert residue is not None and residue["stage"] == "workspace_tree"
    assert root.exists()


def test_dependency_unlink_refusal_refuses_before_anything_moves(tmp_path: Path) -> None:
    root, path, home = _tree(tmp_path / "wt")

    def refuse(_tree: Path) -> None:
        raise WorkspaceError("dependency_tree_unlink_failed:node_modules:OSError")

    with pytest.raises(WorkspaceError, match="dependency_tree_unlink_failed"):
        _call(tmp_path, path, home, background=True, prepare_removal=refuse)
    assert (path / "sub" / "file.txt").is_file()
    assert not (root.parent / ".deleting").exists()


def test_live_candidate_hold_refuses_before_anything_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, path, home = _tree(tmp_path / "wt")
    monkeypatch.setattr(retry, "live_candidate_hold", lambda _repo, _rid: "non_terminal_candidate:x")
    prepared: list[Path] = []
    with pytest.raises(WorkspaceError, match="workspace_cleanup_live_candidate_retained"):
        _call(tmp_path, path, home, background=True, prepare_removal=prepared.append)
    assert prepared == [] and (path / "sub").is_dir()
    assert not (root.parent / ".deleting").exists()


def test_failed_background_deletion_is_recorded_and_never_raises(tmp_path: Path) -> None:
    root, path, home = _tree(tmp_path / "wt")

    def broken(target: Path) -> None:
        raise RuntimeError("boom")

    before = len(retry.recent_residues())
    assert _call(
        tmp_path, path, home, remove=broken, background=True,
        prepare_removal=lambda tree: None,
    ) is None
    assert retry.wait_for_background_deletions(10)
    residues = retry.recent_residues()
    assert len(residues) >= 1 or before >= retry.RESIDUE_HISTORY_LIMIT
    assert residues[-1]["stage"] == "workspace_tree_background"
    assert residues[-1]["exception_type"] == "RuntimeError"
    assert (root.parent / ".deleting").is_dir()  # the leftover stays for the janitor


def test_cleanup_workspace_background_keyword(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    root, path, home = _tree(tmp_path / "wt")
    worker_workspace.cleanup_workspace(repo, path, home, background=True)
    assert not root.exists()
    assert retry.wait_for_background_deletions(10)
    assert not (root.parent / ".deleting").exists()
    root2, path2, home2 = _tree(tmp_path / "wt", "req2")
    worker_workspace.cleanup_workspace(repo, path2, home2)  # default: synchronous
    assert not root2.exists() and not (root2.parent / ".deleting").exists()


def test_janitor_deletes_old_deleting_entries_and_keeps_young(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "wt"
    holding = base / ".deleting"
    old, _p, _h = _tree(holding, "old-aaaa1111")
    young, _p2, _h2 = _tree(holding, "young-bbbb2222")
    ages = {"old-aaaa1111": 601.0, "young-bbbb2222": 599.0}  # seconds before ``now``
    now = 10_000.0
    monkeypatch.setattr(storage_retention, "_janitor_mtime", lambda entry: now - ages[entry.name])
    result = storage_retention._remove_stale_deleting(base, now)
    assert result["removed"] == ["old-aaaa1111"] and result["kept"] == 1
    assert not old.exists() and young.exists()
    assert result["errors"] == []


def test_janitor_skips_links_in_deleting(tmp_path: Path) -> None:
    base = tmp_path / "wt"
    holding = base / ".deleting"
    holding.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("k", encoding="utf-8")
    try:
        os.symlink(outside, holding / "link-cccc3333", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    result = storage_retention._remove_stale_deleting(base, 4_000_000_000)
    assert result["removed"] == [] and result["scanned"] == 0
    assert (outside / "keep.txt").is_file()


def test_janitor_unattributed_reports_deleting_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    base = root / ".aiworkhub" / "runtime" / "worktrees"
    _tree(base / ".deleting", "gone-dddd4444")
    monkeypatch.setattr(storage_retention, "_purge_retention_batches", lambda *_a: {})
    monkeypatch.setattr(storage_retention, "_ledger_latest_by_request", lambda _root: {})
    result = storage_retention._janitor_unattributed(root, base, 4_000_000_000)
    assert result["deleting"]["removed"] == ["gone-dddd4444"]
    assert result["ok"] is True
    assert not (base / ".deleting" / "gone-dddd4444").exists()


def _hold_db(tmp_path: Path, rows: list[tuple[str, str, str, dict[str, Any]]]) -> Path:
    db = tmp_path / "tasks.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE tasks (task_id TEXT, status TEXT, worker_status TEXT, "
        "archived_at TEXT, card_json TEXT)"
    )
    for task_id, status, archived_at, card in rows:
        conn.execute(
            "INSERT INTO tasks VALUES (?, ?, '', ?, ?)",
            (task_id, status, archived_at, json.dumps(card)),
        )
    conn.commit()
    conn.close()
    return db


def _patch_store(monkeypatch: pytest.MonkeyPatch, db: Path, statements: list[str]) -> None:
    from aiworkhub import task_store

    monkeypatch.setattr(
        task_store, "storage_readiness",
        lambda _repo: SimpleNamespace(ready=True, canonical_db=str(db), reason=""),
    )

    def connect(path: Any, timeout: float = 5.0) -> sqlite3.Connection:
        conn = sqlite3.connect(path)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(task_store, "connect_readonly", connect)


def test_live_candidate_hold_skips_archived_rows_in_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub.repository_state import PROJECT_MANIFEST_REL

    repo = tmp_path / "repo"
    manifest = repo / PROJECT_MANIFEST_REL
    manifest.parent.mkdir(parents=True)
    manifest.write_text("{}", encoding="utf-8")
    card = {"request_id": "req-hold"}
    statements: list[str] = []
    db = _hold_db(
        tmp_path,
        [("T-ARCH", "processing", "2026-01-01T00:00:00Z", card)],
    )
    _patch_store(monkeypatch, db, statements)
    assert retry.live_candidate_hold(repo, "req-hold") == ""
    select = next(text for text in statements if "FROM tasks" in text)
    assert "trim(coalesce(archived_at, '')) = ''" in select
    live = tmp_path / "live"
    live.mkdir()
    db2 = _hold_db(live, [("T-LIVE", "processing", "", card)])
    _patch_store(monkeypatch, db2, [])
    assert retry.live_candidate_hold(repo, "req-hold").startswith("non_terminal_candidate:")


def test_live_candidate_hold_error_still_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import task_store
    from aiworkhub.repository_state import PROJECT_MANIFEST_REL

    repo = tmp_path / "repo"
    manifest = repo / PROJECT_MANIFEST_REL
    manifest.parent.mkdir(parents=True)
    manifest.write_text("{}", encoding="utf-8")

    def broken(_repo: Path) -> Any:
        raise OSError("unreadable")

    monkeypatch.setattr(task_store, "storage_readiness", broken)
    assert retry.live_candidate_hold(repo, "req-x") == "candidate_hold_unverified:OSError"


def _background_calls(path: str) -> int:
    tree = ast.parse((SRC / path).read_text(encoding="utf-8"))
    count = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name != "cleanup_workspace":
            continue
        for keyword in node.keywords:
            if keyword.arg == "background" and getattr(keyword.value, "value", None) is True:
                count += 1
    return count


@pytest.mark.parametrize(
    ("module", "expected"),
    [
        ("process_launcher_accept_review.py", 3),
        ("process_launcher_validation.py", 2),
        ("validation_base_triage.py", 2),
    ],
)
def test_hot_call_sites_pass_background(module: str, expected: int) -> None:
    assert _background_calls(module) == expected


def test_accept_phases_attribute_the_cleanup_time() -> None:
    text = (SRC / "process_launcher_accept_review.py").read_text(encoding="utf-8")
    assert 'accept_phase("combined_tree_cleanup")' in text
    assert text.count('accept_phase("workspace_cleanup")') >= 2
