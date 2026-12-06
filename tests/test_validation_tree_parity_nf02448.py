"""NF-2026-02448: validation trees are the tree the accept commit produces.

Every ``create_workspace`` caller that runs validations finishes its tree with
``worker_workspace.prepare_validation_tree``: the git index is synced to the
candidate (``git add -N`` for added paths, ``git rm --cached`` for deleted
ones) and the repo ``workspace_prepare`` hook runs exactly once.  So in the
combined tree ``git ls-files`` equals the accept commit's file list, and in the
suite-vs-base baseline tree -- which represents the pinned base commit, not the
accept commit -- it equals that base commit's list; both carry the hook's
ignored asset.  A failing hook is the typed ``workspace_prepare_failed``
refusal with the exit code in its receipt, and ``changed_paths`` is unchanged.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from aiworkhub import process_launcher_validation as plv
from aiworkhub import worker_workspace as ww
from aiworkhub import workspace_prepare

CANDIDATE = ["added.txt", "new.txt", "old.txt"]  # old.txt -> new.txt, plus added.txt
CARD = {
    "allowed_writes": list(CANDIDATE),
    "read_first": [],
    "immutable_inputs": [],
    "required_outputs": [],
}
ASSET = Path("models") / "weights.bin"
HOOK_SCRIPT = """\
import pathlib, sys
root, mode = pathlib.Path(sys.argv[1]), sys.argv[2]
if mode == "fail":
    print("boom: asset restore refused")
    sys.exit(3)
(root / "models").mkdir(exist_ok=True)
(root / "models" / "weights.bin").write_bytes(b"asset")
"""


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=cwd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    return completed.stdout.decode("utf-8")


def _ls_files(tree: Path) -> list[str]:
    return sorted(item for item in _git(tree, "ls-files", "-z").split("\x00") if item)


def _ls_tree(repo: Path, ref: str) -> list[str]:
    raw = _git(repo, "ls-tree", "-r", "-z", "--name-only", ref)
    return sorted(item for item in raw.split("\x00") if item)


def _repo(tmp_path: Path, monkeypatch, mode: str | None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    (repo / "old.txt").write_text("moved content\n", encoding="utf-8")
    (repo / ".gitignore").write_text("models/\n", encoding="utf-8")
    if mode is not None:
        script = tmp_path / "hook" / "prepare.py"
        script.parent.mkdir()
        script.write_text(HOOK_SCRIPT, encoding="utf-8")
        config = repo.joinpath(*workspace_prepare.CONFIG_RELATIVE_PATH)
        config.parent.mkdir(parents=True)
        argv = [sys.executable, str(script), "{worktree}", mode]
        config.write_text(json.dumps({"workspace_prepare": argv}), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    return repo


def _candidate(repo: Path) -> ww.WorkerWorkspace:
    """A worker tree that renames old.txt to new.txt and adds added.txt."""
    candidate = ww.create_workspace(repo, "candidate_request", CARD, "validation")
    moved = (candidate.path / "old.txt").read_bytes()
    (candidate.path / "old.txt").unlink()
    (candidate.path / "new.txt").write_bytes(moved)
    (candidate.path / "added.txt").write_text("added\n", encoding="utf-8")
    return candidate


def _accept_commit_files(repo: Path, candidate: ww.WorkerWorkspace) -> list[str]:
    """Commit the candidate on the canonical branch exactly as accept does."""
    for relative in ("added.txt", "new.txt"):
        (repo / relative).write_bytes((candidate.path / relative).read_bytes())
    _git(repo, "rm", "-q", "--", "old.txt")
    _git(repo, "add", "--", "added.txt", "new.txt")
    _git(repo, "commit", "-m", "accept")
    return _ls_tree(repo, "HEAD")


def _cleanup(tree: ww.WorkerWorkspace) -> None:
    ww.cleanup_workspace(tree.repo, tree.path, tree.home)


@pytest.mark.parametrize("mode", ["ok", None])
def test_combined_tree_index_equals_the_accept_commit(tmp_path, monkeypatch, mode):
    repo = _repo(tmp_path, monkeypatch, mode)
    candidate = _candidate(repo)
    try:
        combined, record = ww.create_combined_validation_workspace(candidate, CARD, CANDIDATE)
        try:
            listed = _ls_files(combined.path)
            # changed_paths / the recorded delta are exactly what they were.
            assert ww.changed_paths(combined) == CANDIDATE
            assert record["observed_candidate_paths"] == CANDIDATE
            asset_present = (combined.path / ASSET).is_file()
            receipt = record["workspace_prepare"]
        finally:
            _cleanup(combined)
        assert listed == _accept_commit_files(repo, candidate)
        assert "old.txt" not in listed and {"new.txt", "added.txt"} <= set(listed)
        if mode == "ok":
            assert asset_present
            assert receipt["status"] == "succeeded"
            assert receipt["baseline_paths"] == []  # the asset is ignored, never delta
        else:
            assert not asset_present
            assert receipt == {
                "schema_id": workspace_prepare.RECEIPT_SCHEMA_ID,
                "status": "not_configured",
            }
    finally:
        _cleanup(candidate)


def test_index_sync_leaves_changed_paths_byte_identical(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch, None)
    candidate = _candidate(repo)
    try:
        before = ww.changed_paths(candidate)
        assert before == CANDIDATE
        has_manifest = candidate.tree_baseline is not None
        manifest_before = (
            ww._manifest_changed_paths(candidate, git_phase="test") if has_manifest else None
        )
        assert "old.txt" in _ls_files(candidate.path)
        synced = ww.sync_candidate_index(candidate, before, prefix="test_tree_")
        assert synced == {"added": ["added.txt", "new.txt"], "deleted": ["old.txt"]}
        assert ww.changed_paths(candidate) == before
        if has_manifest:  # the workspace-manifest fallback is index-independent too
            assert ww._manifest_changed_paths(candidate, git_phase="test") == manifest_before
        listed = _ls_files(candidate.path)
        assert "old.txt" not in listed and {"new.txt", "added.txt"} <= set(listed)
        # A second sync finds nothing left to do and changes nothing.
        assert ww.sync_candidate_index(candidate, before, prefix="test_tree_") == {
            "added": [],
            "deleted": [],
        }
        assert ww.changed_paths(candidate) == before
    finally:
        _cleanup(candidate)


def test_index_sync_without_candidate_paths_spawns_nothing(tmp_path, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("no git child for an empty candidate")

    monkeypatch.setattr(ww, "_run", forbidden)
    tree = ww.WorkerWorkspace.__new__(ww.WorkerWorkspace)
    assert ww.sync_candidate_index(tree, (), prefix="test_tree_") == {
        "added": [],
        "deleted": [],
    }


class _Captured(Exception):
    pass


def _compare_baseline(repo: Path, candidate: ww.WorkerWorkspace, monkeypatch, seen: dict):
    monkeypatch.setattr(plv, "_is_suite_vs_base_row", lambda _row: True)

    def run_validations(tree, commands, **_kwargs):
        seen["path"] = Path(tree.path)
        seen["listed"] = _ls_files(Path(tree.path))
        seen["asset"] = (Path(tree.path) / ASSET).is_file()
        seen["changed"] = ww.changed_paths(tree)
        raise _Captured(commands)

    return plv.compare_schema_mypy_baseline(
        candidate,
        CARD,
        {"adapter_id": "validation"},
        [{"returncode": 1, "declared_command": "python -m pytest -q tests"}],
        create_workspace=ww.create_workspace,
        cleanup_workspace=ww.cleanup_workspace,
        run_validations=run_validations,
        route_resolver=lambda _metadata: {},
    )


def test_baseline_tree_runs_the_hook_and_lists_the_base_commit(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch, "ok")
    candidate = _candidate(repo)
    seen: dict = {}
    try:
        with pytest.raises(_Captured):
            _compare_baseline(repo, candidate, monkeypatch, seen)
        assert seen["listed"] == _ls_tree(repo, candidate.base_oid)
        assert seen["asset"] is True
        assert seen["changed"] == []  # the ignored asset is never a delta
        assert not seen["path"].exists()  # the baseline tree is still removed
    finally:
        _cleanup(candidate)


def test_failing_hook_is_typed_workspace_prepare_failed_with_rc(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch, "fail")
    candidate = _candidate(repo)
    seen: dict = {}
    try:
        with pytest.raises(ww.WorkspaceError) as caught:
            _compare_baseline(repo, candidate, monkeypatch, seen)
        message = str(caught.value)
        assert message.startswith("baseline_tree_workspace_prepare_failed:exit=3:")
        assert "boom: asset restore refused" in message
        cause = caught.value.__cause__
        assert isinstance(cause, workspace_prepare.WorkspacePrepareError)
        assert cause.reason == "failed"
        assert cause.receipt is not None and cause.receipt["returncode"] == 3
        assert seen == {}  # no validation ran on an unprepared tree

        with pytest.raises(ww.WorkspaceError) as combined_caught:
            ww.create_combined_validation_workspace(candidate, CARD, CANDIDATE)
        assert str(combined_caught.value).startswith(
            "combined_tree_workspace_prepare_failed:exit=3:"
        )
        combined_cause = combined_caught.value.__cause__
        assert isinstance(combined_cause, workspace_prepare.WorkspacePrepareError)
        assert combined_cause.receipt is not None
        assert combined_cause.receipt["returncode"] == 3
    finally:
        _cleanup(candidate)


def test_prepare_worker_tree_chains_failing_hook_into_given_failure(
    tmp_path: Path, monkeypatch
) -> None:
    class Rejected(Exception):
        pass

    error = workspace_prepare.WorkspacePrepareError(
        "failed", "exit=3:boom", receipt={"returncode": 3}
    )
    calls: list[tuple[object, object, object]] = []

    def refuse(repo, worktree, *, state_dir):
        calls.append((repo, worktree, state_dir))
        raise error

    monkeypatch.setattr(workspace_prepare, "prepare_once", refuse)
    tree = type("Tree", (), {"repo": tmp_path / "repo", "path": tmp_path / "tree"})()
    with pytest.raises(Rejected) as caught:
        ww.prepare_worker_tree(tree, tmp_path / "state", Rejected)
    assert str(caught.value) == "workspace_prepare_failed:exit=3:boom"
    assert caught.value.__cause__ is error
    assert calls == [(tmp_path / "repo", tmp_path / "tree", tmp_path / "state")]
