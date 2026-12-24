"""NF-2026-02708: validation and base-commit trees keep canonical's git state.

A canonical-untracked, non-ignored file that is not part of the candidate delta
never becomes an index entry (nor a HEAD entry) of the combined validation tree
(the hub validation and finalizer trees share that builder) or of the base-commit
tree: ``git ls-files`` membership and the ``git show HEAD:<path>`` exit status
are the canonical ones.  Only the candidate's own added file is indexed
(intent-to-add in a prepared tree, NF-2026-02448).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

from aiworkhub import accept_neighbour_tests as ant
from aiworkhub import worker_workspace as ww

UNTRACKED = "notes/owner_scratch.txt"
ADDED = "added.txt"
CARD = {
    "allowed_writes": [ADDED],
    "read_first": [],
    "immutable_inputs": [],
    "required_outputs": [],
}


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )


def _ls_files(tree: Path) -> list[str]:
    raw = _git(tree, "ls-files", "-z").stdout.decode("utf-8")
    return sorted(item for item in raw.split("\x00") if item)


def _git_state(tree: Path) -> tuple[bool, int]:
    """(``git ls-files`` lists the untracked file, ``git show HEAD:<it>`` exit status)."""
    shown = _git(tree, "show", f"HEAD:{UNTRACKED}", check=False).returncode
    return UNTRACKED in _ls_files(tree), shown


def _status_lines(tree: Path) -> set[str]:
    raw = _git(tree, "status", "--porcelain", "--untracked-files=all").stdout.decode("utf-8")
    return {line for line in raw.splitlines() if line}


def _repo(tmp_path: Path, monkeypatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    # Owner data on canonical: untracked and not ignored.
    (repo / "notes").mkdir()
    (repo / UNTRACKED).write_text("owner data\n", encoding="utf-8")
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    return repo


def _cleanup(tree: ww.WorkerWorkspace) -> None:
    ww.cleanup_workspace(tree.repo, tree.path, tree.home)


def _candidate(repo: Path, request_id: str) -> ww.WorkerWorkspace:
    candidate = ww.create_workspace(repo, request_id, CARD, "validation")
    (candidate.path / ADDED).write_text("added\n", encoding="utf-8")
    return candidate


def test_canonical_baseline_state(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path, monkeypatch)
    assert _git_state(repo) == (False, 128)
    assert f"?? {UNTRACKED}" in _status_lines(repo)


def test_combined_tree_keeps_the_canonical_untracked_file_out_of_index_and_head(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _repo(tmp_path, monkeypatch)
    canonical = _git_state(repo)
    candidate = _candidate(repo, "candidate_request")
    try:
        combined, record = ww.create_combined_validation_workspace(candidate, CARD, [ADDED])
        try:
            state = _git_state(combined.path)
            listed = _ls_files(combined.path)
            on_disk = (combined.path / UNTRACKED).read_text(encoding="utf-8")
            status = _status_lines(combined.path)
            changed = ww.changed_paths(combined)
        finally:
            _cleanup(combined)
    finally:
        _cleanup(candidate)
    assert state == canonical
    # On disk exactly as canonical has it, and untracked there as on canonical.
    assert on_disk == "owner data\n"
    assert f"?? {UNTRACKED}" in status
    assert UNTRACKED in record["canonical_delta_paths"]
    # The candidate's own new file is the only path added to the tree's index.
    assert ADDED in listed
    assert set(listed) - set(_ls_files(repo)) == {ADDED}
    assert changed == [ADDED]


def test_base_commit_tree_keeps_canonical_git_state(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path, monkeypatch)
    canonical = _git_state(repo)
    anchor = SimpleNamespace(repo=repo, allowed_writes=())
    with ant.base_commit_workspace(anchor, CARD) as base:
        state = _git_state(Path(base.path))
        listed = _ls_files(Path(base.path))
    assert state == canonical
    assert listed == _ls_files(repo)


def test_prepared_tree_intent_to_adds_only_the_candidates_own_file(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _repo(tmp_path, monkeypatch)
    canonical = _git_state(repo)
    tree = _candidate(repo, "prepared_request")
    try:
        # The canonical-untracked file sits on disk, as an overlay would leave it.
        (tree.path / "notes").mkdir(exist_ok=True)
        (tree.path / UNTRACKED).write_bytes((repo / UNTRACKED).read_bytes())
        tree, _receipt = ww.prepare_validation_tree(tree, [ADDED], prefix="test_tree_")
        status = _status_lines(tree.path)
        state = _git_state(tree.path)
    finally:
        _cleanup(tree)
    assert f" A {ADDED}" in status  # intent-to-add: indexed, no content staged
    assert f"?? {UNTRACKED}" in status
    assert state == canonical
