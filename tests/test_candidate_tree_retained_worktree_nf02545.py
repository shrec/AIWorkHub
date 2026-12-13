"""NF-2026-02545: manager_candidate_tree falls back to the retained worktree."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from aiworkhub import host_validation_stage as hvs
from aiworkhub import source_graph_diff as sgd

REQUEST = "req_nf02545_0001"


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        [
            "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args,
        ],
        cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
    )
    return completed.stdout


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    _git(root, "init", "-q")
    _write(root / ".gitignore", "__pycache__/\n.aiworkhub/\n")
    _write(root / "src/pkg/mod.py", "def f():\n    return 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _retain_worktree(root: Path) -> Path:
    path = root / ".aiworkhub" / "runtime" / "worktrees" / REQUEST / "worktree"
    path.parent.mkdir(parents=True)
    _git(root, "worktree", "add", "-q", "--detach", str(path), "HEAD")
    _write(path / "src/pkg/mod.py", "def f():\n    return 2\n")
    _write(path / "src/pkg/new.py", "def g():\n    return 'added'\n")
    return path


def _snapshot(path: Path) -> list[str]:
    return sorted(
        item.relative_to(path).as_posix() for item in path.rglob("*") if ".git" not in item.parts
    )


def test_retained_worktree_view_without_host_stage_tree(repo: Path) -> None:
    worktree = _retain_worktree(repo)
    before = _snapshot(worktree)

    view = hvs.manager_candidate_tree_view(repo, REQUEST, terminal_substatus="worker_failed")

    assert view["ok"] is True
    assert view["source"] == "retained_worktree"
    assert view["ready"] is False
    assert Path(view["path"]) == worktree.resolve()
    assert view["base_oid"] == _git(repo, "rev-parse", "HEAD").strip()
    assert set(view["changed_paths"]) == {"src/pkg/mod.py", "src/pkg/new.py"}
    assert view["hunks"] and {hunk["path"] for hunk in view["hunks"]} == set(view["changed_paths"])
    assert view["truncated"] is False and view["next_cursor"] is None
    assert view == {**view, **{"request_id": REQUEST}}
    # Read-only: no file created in the worktree.
    assert _snapshot(worktree) == before


def test_retained_worktree_view_is_bounded_with_cursor(repo: Path, monkeypatch) -> None:
    _retain_worktree(repo)
    real = sgd.diff_registered_worktree

    def small(repo_arg, request_id, **kwargs):
        return real(repo_arg, request_id, byte_budget=600, **kwargs)

    monkeypatch.setattr(sgd, "diff_registered_worktree", small)
    view = hvs.manager_candidate_tree_view(repo, REQUEST)
    assert view["ok"] is True
    assert view["truncated"] is True
    assert view["next_cursor"]


def test_nothing_retained_fails_closed_with_substatus(repo: Path) -> None:
    plain = hvs.manager_candidate_tree_view(repo, REQUEST)
    assert plain["ok"] is False
    assert plain["error"] == "candidate_tree_not_retained"
    known = hvs.manager_candidate_tree_view(repo, REQUEST, terminal_substatus="launch_failed")
    assert known["error"] == "candidate_tree_not_retained:launch_failed"
    # The host-stage reader keeps its own contract.
    assert hvs.candidate_tree(repo, REQUEST)["error"] == "candidate_tree_not_found"


def test_host_stage_tree_reply_is_unchanged(repo: Path) -> None:
    _retain_worktree(repo)
    stage = hvs.stage_dir(repo, REQUEST)
    stage.mkdir(parents=True, exist_ok=True)
    (stage / hvs.TREE_FILE).write_text(
        json.dumps({"state": "ready", "path": str(repo), "updated_at": "t"}), encoding="utf-8"
    )
    view = hvs.manager_candidate_tree_view(repo, REQUEST, terminal_substatus="worker_failed")
    assert view == hvs.candidate_tree(repo, REQUEST)
    assert view["ready"] is True and "changed_paths" not in view


def test_diff_refusal_is_named(repo: Path, monkeypatch) -> None:
    _retain_worktree(repo)

    def refuse(*_args, **_kwargs):
        raise sgd.SourceGraphDiffError("base_oid_mismatch")

    monkeypatch.setattr(sgd, "diff_registered_worktree", refuse)
    view = hvs.manager_candidate_tree_view(repo, REQUEST)
    assert view["ok"] is False
    assert view["error"] == "candidate_tree_diff_refused:base_oid_mismatch"


def test_invalid_request_id_keeps_host_stage_refusal(repo: Path) -> None:
    assert (
        hvs.manager_candidate_tree_view(repo, "../x")["error"]
        == hvs.candidate_tree(repo, "../x")["error"]
    )
