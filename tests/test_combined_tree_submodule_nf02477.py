"""NF-2026-02477: a dirty submodule never enters the combined-tree canonical delta."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from aiworkhub.worker_workspace import (
    WorkspaceError,
    _canonical_worktree_delta_split,
    _copy_one,
    cleanup_workspace,
    create_combined_validation_workspace,
    create_workspace,
)

_IDENTITY = ("-c", "user.email=test@example.com", "-c", "user.name=AIWorkHub Test")


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *_IDENTITY, *args],
        cwd=repo,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert completed.returncode == 0, (args, completed.stderr)
    return completed.stdout


def _superproject_with_dirty_submodule(tmp_path: Path) -> Path:
    origin = tmp_path / "sub_origin"
    origin.mkdir()
    _git(origin, "init")
    (origin / "lib.txt").write_text("lib v1\n", encoding="utf-8")
    _git(origin, "add", "lib.txt")
    _git(origin, "commit", "-m", "sub base")

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    (repo / "shared.txt").write_text("old\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    _git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        origin.as_posix(),
        "vendor/sub",
    )
    _git(repo, "commit", "-m", "add submodule")

    # Dirty the submodule: a new commit (HEAD != gitlink) and an untracked file.
    submodule = repo / "vendor" / "sub"
    (submodule / "lib.txt").write_text("lib v2\n", encoding="utf-8")
    _git(submodule, "add", "lib.txt")
    _git(submodule, "commit", "-m", "sub moved")
    (submodule / "scratch.txt").write_text("untracked in sub\n", encoding="utf-8")
    status = _git(repo, "status", "--porcelain")
    assert "vendor/sub" in status
    return repo


def test_canonical_delta_excludes_dirty_submodule(tmp_path: Path) -> None:
    repo = _superproject_with_dirty_submodule(tmp_path)
    (repo / "base.txt").write_text("concurrent canonical\n", encoding="utf-8")
    (repo / "loose.txt").write_text("untracked top level\n", encoding="utf-8")

    tracked, untracked = _canonical_worktree_delta_split(repo)

    assert tracked == ["base.txt"]
    assert untracked == ["loose.txt"]
    for row in (*tracked, *untracked):
        assert row != "vendor/sub"
        assert not row.startswith("vendor/sub/")


def test_combined_tree_seeds_despite_dirty_submodule(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _superproject_with_dirty_submodule(tmp_path)
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    card = {
        "allowed_writes": ["shared.txt", "feature.txt"],
        "read_first": [],
        "immutable_inputs": [],
        "required_outputs": [],
    }
    candidate = create_workspace(repo, "candidate_submodule_request", card, "validation")
    try:
        (candidate.path / "shared.txt").write_text("candidate\n", encoding="utf-8")
        (candidate.path / "feature.txt").write_text("new\n", encoding="utf-8")
        (repo / "base.txt").write_text("concurrent canonical\n", encoding="utf-8")
        (repo / "loose.txt").write_text("untracked top level\n", encoding="utf-8")

        combined, evidence = create_combined_validation_workspace(
            candidate,
            card,
            ["shared.txt", "feature.txt"],
        )
        try:
            assert evidence["canonical_delta_paths"] == ["base.txt", "loose.txt"]
            assert (combined.path / "base.txt").read_text(encoding="utf-8") == (
                "concurrent canonical\n"
            )
            assert (combined.path / "loose.txt").read_text(encoding="utf-8") == (
                "untracked top level\n"
            )
            assert (combined.path / "shared.txt").read_text(encoding="utf-8") == (
                "candidate\n"
            )
            assert not (combined.path / "vendor" / "sub" / "scratch.txt").exists()
        finally:
            cleanup_workspace(combined.repo, combined.path, combined.home)
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)


def test_copy_one_still_refuses_non_regular_source(tmp_path: Path) -> None:
    source = tmp_path / "a_directory"
    source.mkdir()
    with pytest.raises(WorkspaceError, match="non_regular_seed_forbidden"):
        _copy_one(source, tmp_path / "out" / "a_directory")
    assert not (tmp_path / "out" / "a_directory").exists()
