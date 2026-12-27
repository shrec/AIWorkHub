"""NF-2026-03274: a seed committed right after is not dirty canonical.

A worker seeded between another accept's file write and its commit holds
bytes the owner then committed.  A later commit touching the same file moves
canonical off the seeded bytes; the seeded bytes are still committed history,
so the candidate carries no uncommitted owner hunk and the ordinary drift
merge decides about the later commit.

(a) seeded bytes committed, then a non-overlapping commit: promoted, both kept;
(b) seeded bytes never committed: still refused;
(c) a failed git probe keeps the refusal;
(d) line-ending differences are handled as in the existing check.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import dirty_canonical_seed, worker_workspace  # noqa: E402
from aiworkhub.promotion_merge import promote_merged  # noqa: E402

F = "src/shared.txt"
CODE = dirty_canonical_seed.DIRTY_AT_SEED_CODE


def _content(**replaced: str) -> bytes:
    lines = [f"line-{index}\n" for index in range(1, 11)]
    for key, value in replaced.items():
        lines[int(key.removeprefix("line")) - 1] = value
    return "".join(lines).encode("utf-8")


BASE = _content()
SEEDED = _content(line2="owner-2\n")  # uncommitted when the worker is seeded
WORKER = _content(line2="owner-2\n", line9="worker-9\n")
LATER = _content(line2="owner-2\n", line5="later-5\n")  # a further commit
MERGED = _content(line2="owner-2\n", line5="later-5\n", line9="worker-9\n")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        shell=False,
    )


def _commit(repo: Path, data: bytes) -> None:
    (repo / F).write_bytes(data)
    assert _git(repo, "add", F).returncode == 0
    step = _git(repo, "commit", "-qm", "owner commit")
    assert step.returncode == 0, step.stderr


@pytest.fixture
def repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_git_cwd_or_skip: None
) -> Path:
    root = tmp_path / "parent"
    root.mkdir()
    for args in (
        ("init", "-q"),
        ("config", "user.email", "tests@example.invalid"),
        ("config", "user.name", "Task MCP Tests"),
        ("config", "core.autocrlf", "false"),
        ("config", "commit.gpgsign", "false"),
    ):
        assert _git(root, *args).returncode == 0
    (root / F).parent.mkdir(parents=True, exist_ok=True)
    _commit(root, BASE)
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    return root


def _seeded_workspace(
    repo: Path, request_id: str, seeded: bytes = SEEDED, worker: bytes = WORKER
) -> Any:
    (repo / F).write_bytes(seeded)  # uncommitted owner edit at seed time
    workspace = worker_workspace.create_workspace(
        repo, request_id, {"allowed_writes": [F]}, "validation"
    )
    assert workspace.dirty_at_seed == (F,)
    (workspace.path / F).write_bytes(worker)
    assert worker_workspace.enforce_scope(workspace) == [F]
    return workspace


def _assert_refused(workspace: Any, run: Any = None) -> None:
    with pytest.raises(worker_workspace.WorkspaceError) as raised:
        dirty_canonical_seed.refuse_dirty_at_seed(workspace, [F], run=run)
    assert str(raised.value).startswith(f"{CODE}:{F}:")


def test_seed_committed_then_later_commit_is_promoted_with_both_changes(
    repo: Path,
) -> None:
    workspace = _seeded_workspace(repo, "req-nf03274-a")
    try:
        _commit(repo, SEEDED)  # the owner commits exactly the seeded bytes ...
        _commit(repo, LATER)  # ... and a further commit touches the same file
        assert (repo / F).read_bytes() == LATER != SEEDED

        dirty_canonical_seed.refuse_dirty_at_seed(workspace, [F])
        assert promote_merged(workspace, [F]) == [F]
        assert (repo / F).read_bytes() == MERGED
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_seed_never_committed_is_still_refused(repo: Path) -> None:
    workspace = _seeded_workspace(repo, "req-nf03274-b")
    try:
        _assert_refused(workspace)  # canonical still holds the uncommitted seed
        # A later commit that never held the seeded bytes does not forgive it.
        _commit(repo, _content(line5="unrelated-5\n"))
        _assert_refused(workspace)
        # The ordinary drift merge (promote_merged) does not own this refusal.
        assert (repo / F).read_bytes() == _content(line5="unrelated-5\n")
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


class _Failed:
    returncode = 128
    stdout = b""
    stderr = b"fatal: probe"


@pytest.mark.parametrize("failing", ["log", "--batch", "all"])
def test_git_probe_failure_keeps_the_refusal(repo: Path, failing: str) -> None:
    workspace = _seeded_workspace(repo, "req-nf03274-c-" + failing.strip("-"))
    try:
        _commit(repo, SEEDED)
        _commit(repo, LATER)

        def run(argv: list[str], **kwargs: Any) -> Any:
            if failing == "all" or failing in argv:
                return _Failed()
            return worker_workspace._run(argv, **kwargs)

        _assert_refused(workspace, run=run)
        dirty_canonical_seed.refuse_dirty_at_seed(workspace, [F])  # real git: forgiven
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_unreadable_blob_reply_keeps_the_refusal(repo: Path) -> None:
    workspace = _seeded_workspace(repo, "req-nf03274-c-garbled")
    try:
        _commit(repo, SEEDED)
        _commit(repo, LATER)

        class _Garbled:
            returncode = 0
            stdout = b"not a blob header\n"
            stderr = b""

        def run(argv: list[str], **kwargs: Any) -> Any:
            if "--batch" in argv:
                return _Garbled()
            return worker_workspace._run(argv, **kwargs)

        _assert_refused(workspace, run=run)
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_missing_seed_hash_keeps_the_refusal(repo: Path) -> None:
    workspace = _seeded_workspace(repo, "req-nf03274-c-nohash")
    try:
        _commit(repo, SEEDED)
        _commit(repo, LATER)
        workspace.workspace_baseline.pop(F)
        _assert_refused(workspace)
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_seed_with_crlf_endings_matches_the_committed_lf_blob(repo: Path) -> None:
    crlf = SEEDED.replace(b"\n", b"\r\n")
    workspace = _seeded_workspace(repo, "req-nf03274-d", seeded=crlf)
    try:
        _assert_refused(workspace)  # nothing committed yet
        _commit(repo, SEEDED)  # the LF form of the seeded bytes
        _commit(repo, LATER)
        dirty_canonical_seed.refuse_dirty_at_seed(workspace, [F])
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_seed_committed_beyond_the_search_bound_is_refused(repo: Path) -> None:
    workspace = _seeded_workspace(repo, "req-nf03274-bound")
    try:
        _commit(repo, SEEDED)
        for index in range(dirty_canonical_seed._RECENT_COMMITS):
            _commit(repo, _content(line2="owner-2\n", line5=f"later-{index}\n"))
        _assert_refused(workspace)
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


# ---- git-free coverage: a scripted git answers the two probes ---------------
# The tests above need native git; these also run where it cannot (sandbox).


class _Reply:
    def __init__(self, returncode: int, stdout: bytes) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = b""


def _scripted_workspace(
    tmp_path: Path, seeded: bytes, current: bytes, candidate: bytes = WORKER
) -> Any:
    for name, data in (("canonical", current), ("worktree", candidate)):
        (tmp_path / name / F).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name / F).write_bytes(data)
    recorded = "file:644:" + hashlib.sha256(seeded).hexdigest()
    return SimpleNamespace(
        repo=tmp_path / "canonical",
        path=tmp_path / "worktree",
        dirty_at_seed=(F,),
        parent_baseline={F: recorded},
        workspace_baseline={F: recorded},
    )


def _scripted_git(
    history: list[bytes | None], calls: list[list[str]], *, log_rc: int = 0,
    oids: list[str] | None = None, header_size: int | None = None,
) -> Any:
    """``git log`` lists one commit per entry (``None``: the path was deleted)."""
    listed = oids or [f"{index + 1:040x}" for index in range(len(history))]

    def run(argv: list[str], **kwargs: Any) -> Any:
        calls.append(list(argv))
        if "log" in argv:
            return _Reply(log_rc, "".join(f"{oid}\n" for oid in listed).encode())
        if "--batch" in argv:
            out = b""
            for oid, data in zip(listed, history):
                if data is None:
                    out += f"{oid}:{F} missing\n".encode()
                else:
                    size = len(data) if header_size is None else header_size
                    out += f"{'a' * 40} blob {size}\n".encode() + data + b"\n"
            return _Reply(0, out)
        return _Reply(128, b"")

    return run


@pytest.mark.parametrize(
    ("history", "forgiven"),
    [
        ([LATER, SEEDED, BASE], True),
        ([LATER, None, SEEDED], True),  # a deleting commit has no blob: skipped
        ([LATER, BASE], False),  # the seeded bytes were never committed
        ([], False),
        ([SEEDED.replace(b"\n", b"\r\n")], True),  # CRLF blob, LF seed
    ],
)
def test_scripted_history_decides_the_forgiveness(
    tmp_path: Path, history: list[bytes | None], forgiven: bool
) -> None:
    workspace = _scripted_workspace(tmp_path, SEEDED, LATER)
    calls: list[list[str]] = []
    run = _scripted_git(history, calls)
    if forgiven:
        dirty_canonical_seed.refuse_dirty_at_seed(workspace, [F], run=run)
    else:
        _assert_refused(workspace, run=run)
    # Bounded: one log capped at the search bound, at most one blob batch.
    log = next(argv for argv in calls if "log" in argv)
    assert log[log.index("-n") + 1] == str(dirty_canonical_seed._RECENT_COMMITS)
    assert sum("--batch" in argv for argv in calls) <= 1


def test_scripted_crlf_seed_matches_an_lf_blob(tmp_path: Path) -> None:
    seeded = SEEDED.replace(b"\n", b"\r\n")
    workspace = _scripted_workspace(tmp_path, seeded, LATER)
    run = _scripted_git([LATER, SEEDED], [])
    dirty_canonical_seed.refuse_dirty_at_seed(workspace, [F], run=run)


@pytest.mark.parametrize(
    "script",
    [
        {"log_rc": 128},
        {"oids": ["not-a-commit"]},
        {"header_size": 10_000},  # blob shorter than its header says
    ],
)
def test_scripted_probe_problems_keep_the_refusal(
    tmp_path: Path, script: dict[str, Any]
) -> None:
    workspace = _scripted_workspace(tmp_path, SEEDED, LATER)
    run = _scripted_git([SEEDED], [], **script)
    _assert_refused(workspace, run=run)


def test_scripted_missing_or_unparsable_seed_hash_keeps_the_refusal(
    tmp_path: Path,
) -> None:
    workspace = _scripted_workspace(tmp_path, SEEDED, LATER)
    for recorded in (None, "symlink:target", "file:644:zz"):
        workspace.workspace_baseline = {} if recorded is None else {F: recorded}
        _assert_refused(workspace, run=_scripted_git([SEEDED], []))
