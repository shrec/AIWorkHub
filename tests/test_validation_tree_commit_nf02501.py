"""NF-2026-02501: hub-owned validation trees commit the candidate overlay.

A candidate test that asserts committed state (``git show HEAD:F`` equals the
disk bytes of ``F`` and ``git status --porcelain -- F`` is empty) is red on every
correct candidate while the hub validation tree leaves the overlay uncommitted.
The combined tree -- which accept revalidation, the accept gate and the host
validation stage all build -- now makes one throwaway commit on its detached
HEAD.  Scope checks keep diffing against the recorded base oid, the canonical
repository (HEAD, refs, working tree) is untouched and the worker's own
workspace is never committed.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import host_validation_stage as hvs
from aiworkhub import worker_workspace as ww
from aiworkhub import workspace_prepare as wsp

CARD = {
    "allowed_writes": ["f.txt", "check_committed.py", "gone.txt"],
    "read_first": [],
    "immutable_inputs": [],
    "required_outputs": [],
}
CANDIDATE = ["check_committed.py", "f.txt", "gone.txt"]
F = "f.txt"
F_BYTES = b"candidate bytes\n"
# The candidate's own validation test: committed state of F equals disk state.
CHECK_SCRIPT = b"""\
import os, subprocess, sys
from pathlib import Path
root, rel = Path(sys.argv[1]), sys.argv[2]
env = dict(os.environ)
shown = subprocess.run(["git", "show", "HEAD:" + rel], cwd=root, env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
status = subprocess.run(["git", "status", "--porcelain", "--", rel], cwd=root, env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
ok = (shown.returncode == 0 and shown.stdout == (root / rel).read_bytes()
      and status.returncode == 0 and status.stdout == b"")
sys.exit(0 if ok else 1)
"""


def _env() -> dict[str, str]:
    # Inherit the environment exactly as the sibling combined-tree tests do; the
    # sandbox's own GIT_* settings are what let git resolve the cwd there.
    return dict(os.environ)


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        ["git", *args], cwd=cwd, env=_env(), check=False,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    if check:
        assert completed.returncode == 0, (args, completed.stderr)
    return completed


def _repo(tmp_path: Path, monkeypatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    _git(repo, "config", "core.autocrlf", "false")
    # As in the real repo: host-stage receipts under .aiworkhub/ are not delta.
    (repo / ".gitignore").write_bytes(b".aiworkhub/\n")
    (repo / "base.txt").write_bytes(b"base\n")
    (repo / F).write_bytes(b"old\n")
    (repo / "gone.txt").write_bytes(b"to be deleted\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    return repo


def _candidate(repo: Path) -> ww.WorkerWorkspace:
    candidate = ww.create_workspace(repo, "candidate_nf02501", CARD, "validation")
    (candidate.path / F).write_bytes(F_BYTES)
    (candidate.path / "check_committed.py").write_bytes(CHECK_SCRIPT)
    (candidate.path / "gone.txt").unlink()
    return candidate


def _check(tree: Path) -> int:
    return subprocess.run(
        [sys.executable, str(tree / "check_committed.py"), str(tree), F],
        cwd=tree, env=_env(), check=False,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ).returncode


def _canonical_snapshot(repo: Path) -> dict[str, object]:
    return {
        "head": _git(repo, "rev-parse", "HEAD").stdout,
        "symbolic": _git(repo, "symbolic-ref", "HEAD").stdout,
        "refs": _git(repo, "for-each-ref", "--format=%(refname) %(objectname)").stdout,
        "status": _git(repo, "status", "--porcelain", "--untracked-files=all").stdout,
        "files": {
            name: (repo / name).read_bytes()
            for name in ("base.txt", F, "gone.txt")
        },
    }


def _assert_committed_overlay(tree: ww.WorkerWorkspace | Path, base_oid: str) -> None:
    path = Path(tree if isinstance(tree, Path) else tree.path)
    # One throwaway commit on a detached HEAD whose parent is the recorded base.
    assert _git(path, "symbolic-ref", "-q", "HEAD", check=False).returncode != 0
    head = _git(path, "rev-parse", "HEAD").stdout.strip()
    assert head != base_oid
    assert _git(path, "rev-parse", "HEAD^").stdout.strip() == base_oid
    assert _git(path, "rev-list", "--count", f"{base_oid}..HEAD").stdout.strip() == "1"
    # Committed state equals disk state for every overlaid path.
    assert _git(path, "show", f"HEAD:{F}").stdout.encode("utf-8") == F_BYTES
    assert _git(path, "status", "--porcelain", "--", F, "gone.txt", "base.txt").stdout == ""
    assert _git(path, "ls-tree", "HEAD", "--", "gone.txt").stdout == ""
    assert _git(path, "show", "HEAD:base.txt").stdout == "concurrent canonical\n"
    # The candidate's own committed-state test is green in the hub tree.
    assert _check(path) == 0


def test_combined_tree_commits_the_overlay_and_keeps_scope_on_base_oid(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _repo(tmp_path, monkeypatch)
    candidate = _candidate(repo)
    try:
        (repo / "base.txt").write_bytes(b"concurrent canonical\n")
        candidate_head = _git(candidate.path, "rev-parse", "HEAD").stdout.strip()
        assert candidate_head == candidate.base_oid
        # Red before the change: the same check fails on an uncommitted overlay.
        assert _check(candidate.path) == 1
        canonical_before = _canonical_snapshot(repo)

        combined, record = ww.create_combined_validation_workspace(candidate, CARD, CANDIDATE)
        try:
            assert combined.base_oid == candidate.base_oid
            _assert_committed_overlay(combined, combined.base_oid)
            # Scope still diffs against the recorded base oid, not the new HEAD.
            assert ww.changed_paths(combined) == CANDIDATE
            assert record["observed_candidate_paths"] == CANDIDATE
            assert record["canonical_delta_paths"] == ["base.txt"]
            assert _canonical_snapshot(repo) == canonical_before
        finally:
            ww.cleanup_workspace(combined.repo, combined.path, combined.home)

        # The canonical repository is byte-identical before/after validation.
        assert _canonical_snapshot(repo) == canonical_before
        # The worker's own workspace is never committed in.
        assert _git(candidate.path, "rev-parse", "HEAD").stdout.strip() == candidate_head
        assert _git(candidate.path, "status", "--porcelain", "--", F).stdout.strip() != ""
        assert ww.changed_paths(candidate) == CANDIDATE
        assert _check(candidate.path) == 1
    finally:
        ww.cleanup_workspace(candidate.repo, candidate.path, candidate.home)


def test_host_stage_candidate_tree_is_committed_and_base_tree_is_not(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _repo(tmp_path, monkeypatch)
    candidate = _candidate(repo)
    monkeypatch.setattr(hvs, "host_runner", lambda _tree, _root: (lambda *_a: {}))
    try:
        (repo / "base.txt").write_bytes(b"concurrent canonical\n")
        canonical_before = _canonical_snapshot(repo)
        ops = hvs.workspace_tree_ops(
            candidate, CARD, CANDIDATE, state_dir=hvs.stage_dir(repo, "req_nf02501")
        )
        handle = ops.build_candidate()
        try:
            _assert_committed_overlay(handle.path, candidate.base_oid)
            assert handle.changed() == CANDIDATE
        finally:
            handle.cleanup()
        base = ops.build_base()
        try:
            # The pinned-base tree is never committed: HEAD stays the base oid.
            assert _git(base.path, "rev-parse", "HEAD").stdout.strip() == candidate.base_oid
        finally:
            base.cleanup()
        assert _canonical_snapshot(repo) == canonical_before
        assert _git(candidate.path, "rev-parse", "HEAD").stdout.strip() == candidate.base_oid
    finally:
        ww.cleanup_workspace(candidate.repo, candidate.path, candidate.home)


# --- Reproduction without native git ----------------------------------------
# The two tests above need native git, which the AppContainer validation lane
# lacks (NF-2026-01044).  These drive ``commit_validation_tree`` through a
# recording fake of the module's own git runner and HEAD reader, so the commit
# contract is measured in every lane.

BASE_OID = "b" * 40
NEW_OID = "c" * 40
ADD_ALL = [
    # -f: the hub's overlay list outranks ignore rules (NF-2026-02605).
    "git", "--literal-pathspecs", "add", "-A", "-f",
    "--pathspec-from-file=-", "--pathspec-file-nul",
]
COMMIT_CONFIG = [
    "-c", "user.name=aiworkhub", "-c", "user.email=aiworkhub@localhost",
    "-c", "commit.gpgsign=false", "-c", "gc.auto=0",
    # Every hook off, not only the two --no-verify skips.
    "-c", f"core.hooksPath={os.devnull}",
]
BRANCH_MOVERS = {"checkout", "switch", "branch", "update-ref", "reset", "push", "symbolic-ref"}


class _FakeGit:
    """Recording stand-in for ``ww._run`` and ``ww._isolated_worktree_base_oid``."""

    def __init__(self, heads: list[str], *, commit_rc: int = 0) -> None:
        self.heads = list(heads)
        self.commit_rc = commit_rc
        self.head_reads: list[tuple[Path, Path]] = []
        self.calls: list[tuple[list[str], Path, str | None]] = []

    def head(self, repo: Path, root: Path) -> str:
        self.head_reads.append((Path(repo), Path(root)))
        assert self.heads, "unexpected HEAD read"
        return self.heads.pop(0)

    def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        timeout: float = 120,
        phase: str = "workspace_git",
        input_text: str | None = None,
        text: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), Path(cwd), input_text))
        returncode, stdout = 0, ""
        if "ls-files" in argv:
            # The base index: F and the overlaid deletion are tracked.
            stdout = f"H {F}\x00H gone.txt\x00H base.txt\x00"
        elif "commit" in argv:
            returncode = self.commit_rc
        return subprocess.CompletedProcess(
            list(argv), returncode, stdout, "boom" if returncode else ""
        )

    def argvs(self) -> list[list[str]]:
        return [argv for argv, _cwd, _input in self.calls]

    def input_for(self, argv_prefix: list[str]) -> list[str | None]:
        return [
            given for argv, _cwd, given in self.calls
            if argv[: len(argv_prefix)] == argv_prefix
        ]


def _fake_tree(tmp_path: Path, monkeypatch, fake: _FakeGit) -> SimpleNamespace:
    root = tmp_path / "tree"
    root.mkdir()
    (root / F).write_bytes(F_BYTES)
    (root / "check_committed.py").write_bytes(CHECK_SCRIPT)
    # gone.txt is the overlaid deletion: absent on disk, still in the index.
    monkeypatch.setattr(ww, "_run", fake.run)
    monkeypatch.setattr(ww, "_isolated_worktree_base_oid", fake.head)
    # NF-2026-03280: no real repository here, so name the canonical store directly.
    monkeypatch.setattr(wsp, "canonical_objects_dir", lambda _repo: tmp_path / "objects")
    return SimpleNamespace(repo=tmp_path / "repo", path=root, base_oid=BASE_OID)


def test_commit_refuses_when_head_is_not_the_recorded_base(
    tmp_path: Path, monkeypatch
) -> None:
    moved = "d" * 40
    fake = _FakeGit([moved])
    tree = _fake_tree(tmp_path, monkeypatch, fake)
    with pytest.raises(
        ww.WorkspaceError,
        match=f"combined_tree_validation_commit_refused:head_not_base:{moved}",
    ):
        wsp.commit_validation_tree(tree, CANDIDATE, prefix="combined_tree_")
    assert fake.head_reads == [(tree.repo, tree.path)]
    # Refused before any git step: nothing staged, nothing committed.
    assert fake.calls == []


def test_commit_stages_exactly_the_present_overlay_then_commits_once(
    tmp_path: Path, monkeypatch
) -> None:
    fake = _FakeGit([BASE_OID, NEW_OID])
    tree = _fake_tree(tmp_path, monkeypatch, fake)
    # Duplicates and order collapse to one sorted path set.
    overlaid = ["gone.txt", F, "check_committed.py", F]
    assert wsp.commit_validation_tree(tree, overlaid, prefix="combined_tree_") == NEW_OID
    # HEAD read before (== base) and after (moved) the commit, in the tree only.
    assert fake.head_reads == [(tree.repo, tree.path)] * 2
    assert fake.calls and all(cwd == tree.path for _argv, cwd, _input in fake.calls)
    argvs = fake.argvs()
    # Index parity first: the new path is intent-to-add, the deletion leaves the index.
    assert fake.input_for(["git", "--literal-pathspecs", "add", "-N"]) == ["check_committed.py\x00"]
    assert fake.input_for(["git", "--literal-pathspecs", "rm", "--cached"]) == ["gone.txt\x00"]
    # Exactly the overlaid paths still present on disk are staged, once.
    stage = [index for index, argv in enumerate(argvs) if argv == ADD_ALL]
    assert len(stage) == 1
    assert fake.calls[stage[0]][2] == f"check_committed.py\x00{F}\x00"
    # Then one commit, last, carrying the throwaway identity and safety config.
    commits = [index for index, argv in enumerate(argvs) if "commit" in argv]
    assert commits == [len(argvs) - 1]
    assert stage[0] < commits[0]
    commit = argvs[commits[0]]
    at = commit.index("commit")
    assert commit[0] == "git"
    assert commit[1:at] == COMMIT_CONFIG
    assert commit[at + 1:] == [
        "--no-verify", "--allow-empty", "-q", "-m", wsp.VALIDATION_TREE_COMMIT_MESSAGE,
    ]
    # No step ever moves a branch or the symbolic HEAD.
    assert not any(BRANCH_MOVERS & set(argv) for argv in argvs)


def test_commit_fails_closed_when_head_does_not_move(tmp_path: Path, monkeypatch) -> None:
    fake = _FakeGit([BASE_OID, BASE_OID])
    tree = _fake_tree(tmp_path, monkeypatch, fake)
    with pytest.raises(
        ww.WorkspaceError,
        match=f"combined_tree_validation_commit_failed:head_unmoved:{BASE_OID}",
    ):
        wsp.commit_validation_tree(tree, CANDIDATE, prefix="combined_tree_")
    assert sum("commit" in argv for argv in fake.argvs()) == 1
    assert fake.heads == []


def test_commit_git_failure_is_named_and_head_not_reread(tmp_path: Path, monkeypatch) -> None:
    fake = _FakeGit([BASE_OID], commit_rc=1)
    tree = _fake_tree(tmp_path, monkeypatch, fake)
    with pytest.raises(
        ww.WorkspaceError, match="combined_tree_validation_commit_failed:commit:rc=1:boom"
    ):
        wsp.commit_validation_tree(tree, CANDIDATE, prefix="combined_tree_")
    assert len(fake.head_reads) == 1


# --- NF-2026-02605: the overlay list outranks ignore rules ---------------------
# A candidate .gitignore that newly ignores a directory holding canonical
# untracked files must not fail the throwaway commit: the hub, not git ignore
# rules, decides what the validation tree holds.  Real git, no fakes.


def test_commit_stages_overlaid_paths_a_candidate_gitignore_ignores(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / ".gitignore").write_bytes(b".aiworkhub/\n")
    (repo / "base.txt").write_bytes(b"base\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    base_oid = _git(repo, "rev-parse", "HEAD").stdout.strip()
    tree_path = root / "tree"
    _git(repo, "worktree", "add", "-q", "--detach", str(tree_path), base_oid)
    try:
        # Canonical untracked owner data under a directory, overlaid as delta ...
        (tree_path / "owner_data").mkdir()
        (tree_path / "owner_data" / "state.json").write_bytes(b"{}\n")
        # ... and the candidate's .gitignore that newly ignores that directory.
        (tree_path / ".gitignore").write_bytes(b".aiworkhub/\nowner_data/\n")
        assert _git(
            tree_path, "check-ignore", "-q", "owner_data/state.json", check=False
        ).returncode == 0
        tree = SimpleNamespace(repo=repo, path=tree_path, base_oid=base_oid)

        committed = wsp.commit_validation_tree(
            tree, [".gitignore", "owner_data/state.json"], prefix="combined_tree_"
        )

        assert committed != base_oid
        assert _git(tree_path, "rev-parse", "HEAD").stdout.strip() == committed
        assert _git(tree_path, "rev-parse", "HEAD^").stdout.strip() == base_oid
        listed = _git(tree_path, "ls-tree", "-r", "--name-only", committed).stdout.split()
        assert "owner_data/state.json" in listed
        assert _git(tree_path, "show", f"{committed}:.gitignore").stdout == (
            ".aiworkhub/\nowner_data/\n"
        )
        # The canonical checkout is never committed: its HEAD stays the base.
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() == base_oid
    finally:
        _git(repo, "worktree", "remove", "--force", str(tree_path), check=False)
