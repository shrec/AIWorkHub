"""NF-2026-02769: an allowed_writes glob seeds only tracked canonical files.

An ``allowed_writes`` entry is a write capability, not an input.  A card whose
allowed_writes is ``out/**`` used to copy the canonical untracked/gitignored
build tree (``out/build/CMakeCache.txt`` holding the canonical absolute path)
into the worker worktree, so the worker's configure reused a foreign cache.
``_declared_workspace_seed_closure`` now keeps, for GLOB allowed_writes, only
files git tracks -- unless another declared input names the file.  Exact
allowed_writes paths and an undeterminable git state keep the old behaviour.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import worker_workspace  # noqa: E402
from aiworkhub.worker_workspace_validation_authority import (  # noqa: E402
    _declared_workspace_seed_closure,
)

TRACKED = {
    "src/app.py": "VALUE = 1\n",
    "out/keep.txt": "keep\n",
    ".gitignore": ".aiworkhub/runtime/\nout/build/\n",
}
CACHE = "out/build/CMakeCache.txt"
CACHE_TEXT = "CMAKE_CACHEFILE_DIR:INTERNAL=/canonical/out/build\n"
SCRATCH = "out/scratch.txt"
SCRATCH_TEXT = "untracked scratch\n"
KEEP = "out/keep.txt"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _write_tree(root: Path) -> None:
    for relative, text in TRACKED.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")


def _write_untracked(root: Path) -> None:
    (root / CACHE).parent.mkdir(parents=True, exist_ok=True)
    (root / CACHE).write_text(CACHE_TEXT, encoding="utf-8", newline="\n")
    (root / SCRATCH).write_text(SCRATCH_TEXT, encoding="utf-8", newline="\n")


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "tester")
    _write_tree(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    # Written AFTER the commit: canonical files git does not track.
    _write_untracked(repo)
    status = _git(repo, "status", "--porcelain", "--untracked-files=all")
    assert SCRATCH in status
    assert CACHE not in status  # gitignored
    assert _git(repo, "ls-files").split() == sorted(TRACKED)
    return repo


def _card(allowed: list[str], **extra) -> dict:
    return {
        "allowed_writes": allowed,
        "required_outputs": [],
        "read_first": [],
        "immutable_inputs": [],
        **extra,
    }


def _closure(repo: Path, card: dict) -> tuple[list[str], tuple[str, ...], list[str]]:
    return _declared_workspace_seed_closure(
        repo, card, tuple(card["allowed_writes"])
    )


def test_allowed_writes_glob_seeds_tracked_files_but_not_gitignored_build_output(
    tmp_path,
):
    repo = _repo(tmp_path)
    live, support, seeded = _closure(repo, _card(["out/**"]))
    assert KEEP in seeded
    assert KEEP in live
    for rows in (live, support, seeded):
        assert CACHE not in rows
        assert SCRATCH not in rows


def test_a_build_tree_past_the_seed_limit_does_not_refuse_the_card(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    for number in range(8):
        (repo / f"out/build/{number}.o").write_text("object\n", encoding="utf-8")
    monkeypatch.setattr(worker_workspace, "MAX_SEED_FILES", 4)
    _live, _support, seeded = _closure(repo, _card(["out/**"]))
    assert KEEP in seeded
    assert not [row for row in seeded if row.startswith("out/build/")]


def test_non_terminal_allowed_writes_glob_also_filters_untracked_files(tmp_path):
    repo = _repo(tmp_path)
    _live, _support, seeded = _closure(repo, _card(["out/*.txt"]))
    assert KEEP in seeded
    assert SCRATCH not in seeded


def test_cache_named_by_read_first_is_still_seeded(tmp_path):
    repo = _repo(tmp_path)
    live, _support, seeded = _closure(repo, _card(["out/**"], read_first=[CACHE]))
    assert CACHE in seeded
    assert CACHE in live
    assert KEEP in seeded
    assert SCRATCH not in seeded


def test_cache_named_by_immutable_inputs_is_still_seeded(tmp_path):
    repo = _repo(tmp_path)
    _live, _support, seeded = _closure(
        repo, _card(["out/**"], immutable_inputs=[CACHE])
    )
    assert CACHE in seeded
    assert SCRATCH not in seeded


def test_cache_under_a_materialize_glob_is_still_seeded(tmp_path):
    repo = _repo(tmp_path)
    _live, _support, seeded = _closure(
        repo, _card(["out/**"], materialize=["out/build/**"])
    )
    assert CACHE in seeded
    assert SCRATCH not in seeded


def test_exact_allowed_writes_paths_seed_exactly_as_before(tmp_path):
    repo = _repo(tmp_path)
    _live, _support, seeded = _closure(repo, _card([SCRATCH, CACHE]))
    assert SCRATCH in seeded
    assert CACHE in seeded


def test_untracked_state_unknown_keeps_the_live_glob_expansion(
    tmp_path, monkeypatch
):
    # No repository at all: git cannot say what is tracked, so the glob
    # still expands from the live tree exactly as before.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    # Even when tmp_path sits inside another repository, git must not
    # discover it: a missing GIT_DIR makes ls-files fail deterministically.
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "no-such-git-dir"))
    root = tmp_path / "plain"
    root.mkdir()
    _write_tree(root)
    _write_untracked(root)
    _live, _support, seeded = _closure(root, _card(["out/**"]))
    assert KEEP in seeded
    assert CACHE in seeded
    assert SCRATCH in seeded


@pytest.fixture
def workspaces():
    created: list = []
    yield created
    for workspace in created:
        worker_workspace.cleanup_workspace(workspace.repo, workspace.path, workspace.home)


def test_worker_worktree_gets_tracked_files_but_not_the_foreign_cache(
    tmp_path, workspaces
):
    repo = _repo(tmp_path)
    workspace = worker_workspace.create_workspace(
        repo, "req-nf02769-glob", _card(["out/**"]), "validation"
    )
    workspaces.append(workspace)
    assert (workspace.path / KEEP).read_bytes().decode("utf-8") == TRACKED[KEEP]
    assert not (workspace.path / CACHE).exists()
    assert not (workspace.path / SCRATCH).exists()
