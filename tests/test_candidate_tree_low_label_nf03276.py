"""NF-2026-03276: the candidate tree view names a Low-label program's way out.

The label reader and the platform check are replaced, so every system runs this.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import host_validation_stage as hvs
from aiworkhub import source_graph_diff as sgd

REQUEST = "req_nf03276_0001"
LOW = 0x1000
MEDIUM = 0x2000


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A plain directory standing in for the retained worktree (no git: it runs everywhere)."""
    root = (tmp_path / "repo").resolve()
    worktree = root / "worktree"
    worktree.mkdir(parents=True)
    (worktree / "tool.exe").write_bytes(b"MZ")
    (worktree / "notes.txt").write_text("n\n", encoding="utf-8")
    monkeypatch.setattr(
        sgd, "registered_worktree", lambda *_a, **_k: (root, worktree, "headoid")
    )
    return root




def _page(*rows: tuple[str, str]) -> dict[str, Any]:
    files = [{"status": status, "path": path, "old_path": path} for status, path in rows]
    return {
        "files": files, "inventory_total": {"files": len(files)}, "hunks": [],
        "truncated": False, "next_cursor": None, "base_oid": "x", "fingerprint": "f",
    }


@pytest.fixture()
def system(monkeypatch: pytest.MonkeyPatch):
    """Windows on, label reader replaced; returns the list of paths it was asked about."""
    asked: list[str] = []
    state = {"rid": LOW}

    def reader(path: str) -> int | None:
        asked.append(path)
        return state["rid"]

    monkeypatch.setattr(hvs, "_is_windows", lambda: True)
    monkeypatch.setattr(hvs, "_read_integrity_rid", reader)
    monkeypatch.setattr(
        sgd, "diff_registered_worktree",
        lambda *_a, **_k: _page(("added", "tool.exe"), ("added", "notes.txt")),
    )
    asked_state = {"asked": asked, "state": state}
    return asked_state


def test_labelled_program_adds_the_note(repo: Path, system) -> None:
    view = hvs.manager_candidate_tree_view(repo, REQUEST)
    assert view["ok"] is True
    assert view["host_run_note"] == hvs.HOST_RUN_NOTE
    assert "copy the program to a new file under .scratch" in view["host_run_note"]
    assert len(system["asked"]) == 1  # the label is read once


def test_no_program_leaves_the_view_unchanged(repo: Path, system, monkeypatch) -> None:
    monkeypatch.setattr(
        sgd, "diff_registered_worktree", lambda *_a, **_k: _page(("added", "notes.txt"))
    )
    view = hvs.manager_candidate_tree_view(repo, REQUEST)
    assert "host_run_note" not in view
    assert system["asked"] == []


def test_modified_program_is_not_a_new_file(repo: Path, system, monkeypatch) -> None:
    monkeypatch.setattr(
        sgd, "diff_registered_worktree", lambda *_a, **_k: _page(("modified", "tool.exe"))
    )
    assert "host_run_note" not in hvs.manager_candidate_tree_view(repo, REQUEST)
    assert system["asked"] == []


def test_program_without_low_label_is_silent(repo: Path, system) -> None:
    system["state"]["rid"] = MEDIUM
    assert "host_run_note" not in hvs.manager_candidate_tree_view(repo, REQUEST)


def test_unreadable_label_says_nothing(repo: Path, system) -> None:
    system["state"]["rid"] = None
    assert "host_run_note" not in hvs.manager_candidate_tree_view(repo, REQUEST)


def test_other_systems_never_add_the_key(repo: Path, system, monkeypatch) -> None:
    monkeypatch.setattr(hvs, "_is_windows", lambda: False)
    assert "host_run_note" not in hvs.manager_candidate_tree_view(repo, REQUEST)
    assert system["asked"] == []


def test_missing_program_file_is_skipped(repo: Path, system, monkeypatch) -> None:
    monkeypatch.setattr(
        sgd, "diff_registered_worktree", lambda *_a, **_k: _page(("added", "gone.exe"))
    )
    assert "host_run_note" not in hvs.manager_candidate_tree_view(repo, REQUEST)
    assert system["asked"] == []


def test_scan_is_bounded(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(hvs, "_is_windows", lambda: True)
    asked: list[str] = []
    monkeypatch.setattr(hvs, "_read_integrity_rid", lambda p: asked.append(p) or LOW)
    # Past the cap nothing is looked at, and none of the missing files is read.
    rows = [{"status": "added", "path": f"p{i}.exe"} for i in range(hvs._PROGRAM_SCAN_CAP + 5)]
    assert hvs._tree_holds_low_label_program(tmp_path, rows) is False
    assert asked == []
    # A program beyond the cap is not reached.
    (tmp_path / "late.exe").write_bytes(b"MZ")
    rows.append({"status": "added", "path": "late.exe"})
    assert hvs._tree_holds_low_label_program(tmp_path, rows) is False
    assert asked == []


def test_host_stage_tree_reply_is_unchanged(repo: Path, system) -> None:
    import json

    stage = hvs.stage_dir(repo, REQUEST)
    stage.mkdir(parents=True, exist_ok=True)
    (stage / hvs.TREE_FILE).write_text(
        json.dumps({"state": "ready", "path": str(repo), "updated_at": "t"}), encoding="utf-8"
    )
    view = hvs.manager_candidate_tree_view(repo, REQUEST)
    assert view == hvs.candidate_tree(repo, REQUEST)
    assert "host_run_note" not in view
