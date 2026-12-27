"""NF-2026-03280: validation-tree objects leave the canonical object store with the tree.

The combined validation tree's throwaway commit used to be written straight into the
canonical repository's shared object store and never removed, so a hosted project
collected thousands of unreachable objects and ``git gc`` stopped running by itself.
The objects are now written into a staging directory (GIT_OBJECT_DIRECTORY with the
canonical store as GIT_ALTERNATE_OBJECT_DIRECTORIES), adopted into the canonical store
so the tree's own git calls find the commit, recorded in a manifest beside the tree,
and deleted exactly when the tree is removed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import worker_workspace as ww
from aiworkhub import workspace_prepare as wsp

CARD = {
    "allowed_writes": ["f.txt", "new.txt"],
    "read_first": [],
    "immutable_inputs": [],
    "required_outputs": [],
}
CANDIDATE = ["f.txt", "new.txt"]
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="native git required")


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        ["git", *args], cwd=cwd, env=dict(os.environ), check=False,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    if check:
        assert completed.returncode == 0, (args, completed.stderr)
    return completed


def _count_objects(repo: Path) -> dict[str, str]:
    lines = _git(repo, "count-objects", "-v").stdout.splitlines()
    return dict(line.split(": ", 1) for line in lines)


def _repo(tmp_path: Path, monkeypatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / ".gitignore").write_bytes(b".aiworkhub/\n")
    (repo / "base.txt").write_bytes(b"base\n")
    (repo / "f.txt").write_bytes(b"old\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    return repo


def _candidate(repo: Path) -> ww.WorkerWorkspace:
    candidate = ww.create_workspace(repo, "candidate_nf03280", CARD, "validation")
    (candidate.path / "f.txt").write_bytes(b"candidate bytes nf03280\n")
    (candidate.path / "new.txt").write_bytes(b"brand new file nf03280\n")
    return candidate


@needs_git
def test_combined_tree_leaves_canonical_object_counts_unchanged(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _repo(tmp_path, monkeypatch)
    candidate = _candidate(repo)
    try:
        before = _count_objects(repo)
        combined, _record = ww.create_combined_validation_workspace(candidate, CARD, CANDIDATE)
        try:
            # The tree's own git calls still find the throwaway commit and its objects.
            head = _git(combined.path, "rev-parse", "HEAD").stdout.strip()
            assert head != combined.base_oid
            assert _git(combined.path, "cat-file", "-e", head, check=False).returncode == 0
            assert _git(combined.path, "log", "-1", "--format=%H").stdout.strip() == head
            assert _git(combined.path, "status", "--porcelain").returncode == 0
            assert _git(combined.path, "show", "HEAD:new.txt").stdout == "brand new file nf03280\n"
            assert ww.changed_paths(combined) == CANDIDATE
            # The new objects live in the shared store while the tree exists ...
            assert int(_count_objects(repo)["count"]) > int(before["count"])
            assert (combined.path.parent / wsp.VALIDATION_OBJECTS_MANIFEST).is_file()
        finally:
            ww.cleanup_workspace(combined.repo, combined.path, combined.home)
        # ... and are gone with it: the canonical counts are what they were.
        assert _count_objects(repo) == before
        assert not combined.path.parent.exists()
        assert _git(repo, "fsck", "--no-dangling").returncode == 0
    finally:
        ww.cleanup_workspace(candidate.repo, candidate.path, candidate.home)


@needs_git
def test_interrupted_removal_is_finished_by_the_next_cleanup(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _repo(tmp_path, monkeypatch)
    candidate = _candidate(repo)
    try:
        before = _count_objects(repo)
        combined, _record = ww.create_combined_validation_workspace(candidate, CARD, CANDIDATE)
        manifest = combined.path.parent / wsp.VALIDATION_OBJECTS_MANIFEST
        try:
            # What a removal interrupted half way leaves: some recorded objects are
            # already deleted, the manifest (always removed last) is still there.
            document = json.loads(manifest.read_text(encoding="utf-8"))
            entries = document["entries"]
            assert len(entries) >= 2
            for relative, _size, _mtime in entries[: len(entries) // 2]:
                target = Path(document["objects_dir"]) / relative
                # git writes object files read-only and the adopted one is a hard link
                # (the permission repair leaves a shared inode alone): on Windows a plain
                # unlink is refused, so delete the way the production removal does.
                try:
                    target.unlink()
                except PermissionError:
                    assert ww._windows_delete_ignoring_readonly(str(target))
            assert manifest.is_file()
            assert int(_count_objects(repo)["count"]) > int(before["count"])
        finally:
            ww.cleanup_workspace(combined.repo, combined.path, combined.home)
        assert _count_objects(repo) == before
        assert not combined.path.parent.exists()
    finally:
        ww.cleanup_workspace(candidate.repo, candidate.path, candidate.home)


@needs_git
def test_object_the_canonical_repository_wrote_meanwhile_is_kept(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _repo(tmp_path, monkeypatch)
    candidate = _candidate(repo)
    try:
        combined, _record = ww.create_combined_validation_workspace(candidate, CARD, CANDIDATE)
        try:
            blob = _git(combined.path, "rev-parse", "HEAD:new.txt").stdout.strip()
            time.sleep(0.05)
            # The accept commit writes the very same blob: git freshens, never rewrites it.
            (repo / "new.txt").write_bytes(b"brand new file nf03280\n")
            _git(repo, "add", "new.txt")
            _git(repo, "commit", "-q", "-m", "accepted")
        finally:
            ww.cleanup_workspace(combined.repo, combined.path, combined.home)
        assert _git(repo, "cat-file", "-e", blob, check=False).returncode == 0
        assert _git(repo, "show", "HEAD:new.txt").stdout == "brand new file nf03280\n"
        assert _git(repo, "fsck", "--no-dangling").returncode == 0
    finally:
        ww.cleanup_workspace(candidate.repo, candidate.path, candidate.home)


# --- Reproduction without native git -----------------------------------------------
# The tests above need native git (absent in the AppContainer lane, NF-2026-01044).
# This one fakes the git runner seam and still measures the contract in every lane.

BASE_OID = "b" * 40
NEW_OID = "c" * 40
STAGED = ("de", "f" * 38)


def _fake_tree(tmp_path: Path, monkeypatch, seen: list[dict[str, str]]) -> SimpleNamespace:
    canonical = tmp_path / "canonical" / "objects"
    canonical.mkdir(parents=True)
    root = tmp_path / "request" / "worktree"
    root.mkdir(parents=True)
    heads = [BASE_OID, NEW_OID]

    def run(argv, *, cwd, timeout=120, phase="workspace_git", input_text=None, text=True):
        stdout = ""
        if "commit" in argv:
            env = ww._git_environment()
            seen.append(env)
            staged = Path(env["GIT_OBJECT_DIRECTORY"]) / STAGED[0]
            staged.mkdir()
            (staged / STAGED[1]).write_bytes(b"new object bytes")
        return subprocess.CompletedProcess(list(argv), 0, stdout, "")

    monkeypatch.setattr(ww, "_run", run)
    monkeypatch.setattr(ww, "_isolated_worktree_base_oid", lambda _repo, _root: heads.pop(0))
    monkeypatch.setattr(wsp, "canonical_objects_dir", lambda _repo: canonical)
    return SimpleNamespace(repo=tmp_path / "repo", path=root, base_oid=BASE_OID)


def test_fake_runner_stages_adopts_and_removes_exactly_the_recorded_objects(
    tmp_path: Path, monkeypatch
) -> None:
    seen: list[dict[str, str]] = []
    tree = _fake_tree(tmp_path, monkeypatch, seen)
    canonical = tmp_path / "canonical" / "objects"
    unrelated = canonical / "ab" / ("c" * 38)
    unrelated.parent.mkdir()
    unrelated.write_bytes(b"someone else's object")

    assert wsp.commit_validation_tree(tree, ["f.txt"], prefix="combined_tree_") == NEW_OID

    # The commit step saw its own object directory with the canonical store as alternate.
    assert len(seen) == 1
    assert seen[0]["GIT_ALTERNATE_OBJECT_DIRECTORIES"] == str(canonical)
    assert Path(seen[0]["GIT_OBJECT_DIRECTORY"]).parent == tree.path.parent
    # ... and nothing else does: outside the commit the environment is scrubbed again.
    assert wsp.validation_git_env() == {}
    assert "GIT_OBJECT_DIRECTORY" not in ww._git_environment()
    # The new object reached the canonical store, recorded beside the tree.
    adopted = canonical / STAGED[0] / STAGED[1]
    assert adopted.read_bytes() == b"new object bytes"
    assert (tree.path.parent / wsp.VALIDATION_OBJECTS_MANIFEST).is_file()

    wsp.remove_validation_objects(tree.path.parent, error=ww.WorkspaceError)
    assert not adopted.exists()
    assert unrelated.read_bytes() == b"someone else's object"
    assert not (tree.path.parent / wsp.VALIDATION_OBJECTS_MANIFEST).exists()
    # Repeating the removal is a no-op.
    wsp.remove_validation_objects(tree.path.parent, error=ww.WorkspaceError)


def test_fake_runner_keeps_an_object_changed_since_it_was_recorded(
    tmp_path: Path, monkeypatch
) -> None:
    tree = _fake_tree(tmp_path, monkeypatch, [])
    wsp.commit_validation_tree(tree, ["f.txt"], prefix="combined_tree_")
    adopted = tmp_path / "canonical" / "objects" / STAGED[0] / STAGED[1]
    time.sleep(0.05)
    adopted.write_bytes(b"rewritten by another writer, different size")

    wsp.remove_validation_objects(tree.path.parent, error=ww.WorkspaceError)

    assert adopted.read_bytes() == b"rewritten by another writer, different size"


def test_an_object_freshened_between_check_and_delete_is_kept(tmp_path: Path, monkeypatch) -> None:
    """A commit of the same blob while the tree is removed: git only freshens the file."""
    tree = _fake_tree(tmp_path, monkeypatch, [])
    wsp.commit_validation_tree(tree, ["f.txt"], prefix="combined_tree_")
    adopted = tmp_path / "canonical" / "objects" / STAGED[0] / STAGED[1]

    def freshen_after_the_check(_mode: int) -> bool:
        os.utime(adopted)
        return True

    time.sleep(0.05)
    monkeypatch.setattr(wsp, "stat", SimpleNamespace(S_ISREG=freshen_after_the_check))
    wsp.remove_validation_objects(tree.path.parent, error=ww.WorkspaceError)

    assert adopted.read_bytes() == b"new object bytes"
    assert [path.name for path in adopted.parent.iterdir()] == [adopted.name]


def _staged_file(tmp_path: Path, relative: str) -> tuple[Path, Path]:
    staging, canonical = tmp_path / "staging", tmp_path / "canonical"
    (staging / relative).parent.mkdir(parents=True, exist_ok=True)
    (staging / relative).write_bytes(b"bytes")
    canonical.mkdir(exist_ok=True)
    return staging, canonical


def test_a_pack_stays_whole_when_git_freshens_only_its_pack_file(tmp_path: Path) -> None:
    names = [f"pack/pack-{'a' * 40}.{suffix}" for suffix in ("idx", "pack")]
    for name in names:
        staging, canonical = _staged_file(tmp_path, name)
    wsp._adopt_staged_objects(
        tmp_path, staging, canonical, prefix="", failure=ww.WorkspaceError
    )
    time.sleep(0.05)
    os.utime(canonical / names[1])

    wsp.remove_validation_objects(tmp_path, error=ww.WorkspaceError)

    assert all((canonical / name).is_file() for name in names)


def test_objects_are_copied_where_hard_links_are_not_possible(tmp_path: Path, monkeypatch) -> None:
    staging, canonical = _staged_file(tmp_path, "/".join(STAGED))
    monkeypatch.setattr(wsp.os, "link", lambda *_a, **_k: (_ for _ in ()).throw(OSError(18, "x")))
    time.sleep(0.05)
    wsp._adopt_staged_objects(
        tmp_path, staging, canonical, prefix="", failure=ww.WorkspaceError
    )
    adopted = canonical / STAGED[0] / STAGED[1]
    assert adopted.read_bytes() == b"bytes"

    wsp.remove_validation_objects(tmp_path, error=ww.WorkspaceError)
    assert adopted.read_bytes() == b"bytes"  # not provably ours any more: git gc collects it


def test_fake_runner_failed_commit_leaves_the_canonical_store_untouched(
    tmp_path: Path, monkeypatch
) -> None:
    tree = _fake_tree(tmp_path, monkeypatch, [])
    real_run = ww._run

    def failing(argv, **kwargs):
        done = real_run(argv, **kwargs)
        if "commit" in argv:
            return subprocess.CompletedProcess(list(argv), 1, "", "boom")
        return done

    monkeypatch.setattr(ww, "_run", failing)
    with pytest.raises(ww.WorkspaceError, match="validation_commit_failed:commit:rc=1:boom"):
        wsp.commit_validation_tree(tree, ["f.txt"], prefix="combined_tree_")
    assert list((tmp_path / "canonical" / "objects").iterdir()) == []
    assert not (tree.path.parent / wsp.VALIDATION_OBJECTS_MANIFEST).exists()
    assert wsp.validation_git_env() == {}


def test_malformed_manifest_refuses_instead_of_guessing(tmp_path: Path) -> None:
    (tmp_path / wsp.VALIDATION_OBJECTS_MANIFEST).write_text("{not json", encoding="utf-8")
    with pytest.raises(ww.WorkspaceError, match="validation_objects_manifest_invalid"):
        wsp.remove_validation_objects(tmp_path, error=ww.WorkspaceError)
    assert (tmp_path / wsp.VALIDATION_OBJECTS_MANIFEST).is_file()


def test_manifest_entry_outside_the_object_layout_is_refused(tmp_path: Path) -> None:
    escape = tmp_path / "keep.txt"
    escape.write_bytes(b"x")
    document = {
        "schema_id": "aiworkhub.validation_objects.v1", "objects_dir": str(tmp_path),
        "entries": [["../keep.txt", 1, 1]],
    }
    (tmp_path / wsp.VALIDATION_OBJECTS_MANIFEST).write_text(
        json.dumps(document), encoding="utf-8"
    )
    with pytest.raises(ww.WorkspaceError, match="validation_objects_manifest_invalid"):
        wsp.remove_validation_objects(tmp_path, error=ww.WorkspaceError)
    assert escape.is_file()


def test_fake_runner_index_sync_object_is_staged_and_removed_with_the_tree(
    tmp_path: Path, monkeypatch
) -> None:
    """``git add -N`` (the index sync before the commit) writes the empty blob too.

    It used to run outside the commit's object directory and leaked that one object
    into the canonical store for good (the host ``count-objects`` was +1 after removal).
    """
    tree = _fake_tree(tmp_path, monkeypatch, [])
    (tree.path / "f.txt").write_bytes(b"candidate\n")
    canonical = tmp_path / "canonical" / "objects"
    intent_to_add = ("e6", "9" * 38)
    seen: dict[str, str] = {}

    def run(argv, *, cwd, timeout=120, phase="workspace_git", input_text=None, text=True):
        if "-N" in argv or "commit" in argv:
            env = ww._git_environment()
            kind = "-N" if "-N" in argv else "commit"
            fanout, name = intent_to_add if kind == "-N" else STAGED
            staged = Path(env["GIT_OBJECT_DIRECTORY"]) / fanout
            staged.mkdir(exist_ok=True)
            (staged / name).write_bytes(b"obj")
            seen[kind] = env["GIT_OBJECT_DIRECTORY"]
        return subprocess.CompletedProcess(list(argv), 0, "", "")

    monkeypatch.setattr(ww, "_run", run)
    # The caller's window spans index sync and commit, exactly as the combined tree does.
    with wsp.ValidationObjectWindow(tree):
        ww.sync_candidate_index(tree, ["f.txt"], prefix="combined_tree_")
        assert wsp.commit_validation_tree(tree, ["f.txt"], prefix="combined_tree_") == NEW_OID

    assert seen["-N"] == seen["commit"]  # one staging directory for both
    assert wsp.validation_git_env() == {}
    assert (canonical / intent_to_add[0] / intent_to_add[1]).read_bytes() == b"obj"
    assert (canonical / STAGED[0] / STAGED[1]).read_bytes() == b"obj"

    wsp.remove_validation_objects(tree.path.parent, error=ww.WorkspaceError)
    assert not (canonical / intent_to_add[0] / intent_to_add[1]).exists()
    assert not (canonical / STAGED[0] / STAGED[1]).exists()
