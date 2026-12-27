"""NF-2026-02631: the Git-timeout manifest fallback drops new tool-cache files.

``_manifest_changed_paths`` walks the tree without Git; a path absent from the
creation baseline inside a directory carrying a valid ``CACHEDIR.TAG`` is not
candidate delta, while baseline paths and verbatim ``allowed_writes`` paths
keep their delta and untagged or mis-signed caches still fail scope.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Iterator

import pytest

from aiworkhub import cachedir_tag, worker_workspace
from aiworkhub.worker_workspace import GitCommandTimeout, WorkerWorkspace

SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"
VALID_TAG = SIGNATURE + b"\n# This file is a cache directory tag created by ruff.\n"
CACHE_FILES = (".ruff_cache/0.8.0/1234567890", ".ruff_cache/.gitignore")
REAL_RUN = worker_workspace._run


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _init_repo(tmp_path: Path, extra: dict[str, bytes] | None = None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "tester")
    (repo / "a.txt").write_text("canon-a", encoding="utf-8")
    for relative, data in (extra or {}).items():
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_bytes(data)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


@pytest.fixture
def make_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Any]:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    created: list[WorkerWorkspace] = []

    def _make(allowed: list[str], extra: dict[str, bytes] | None = None) -> WorkerWorkspace:
        repo = _init_repo(tmp_path, extra)
        # The worktree is sparse: an extra committed file reaches tree_baseline
        # only when the card declares it, so name it in read_first.
        card = {"allowed_writes": allowed, "read_first": sorted(extra or {})}
        workspace = worker_workspace.create_workspace(repo, "req-nf02631", card, "test-adapter")
        created.append(workspace)
        return workspace

    yield _make
    for workspace in created:
        worker_workspace.cleanup_workspace(workspace.repo, workspace.path, workspace.home)


@pytest.fixture
def git_timeout(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Make every ``git diff`` probe time out so the manifest fallback runs."""

    real_run = worker_workspace._run
    timed_out: list[list[str]] = []

    def timeout_on_diff(argv: list[str], **kwargs: Any) -> Any:
        if argv[:3] == ["git", "diff", "--name-only"]:
            timed_out.append(list(argv))
            raise GitCommandTimeout(
                phase=str(kwargs.get("phase") or "workspace_scope"),
                argv=list(argv),
                cwd=Path("."),
                timeout=1.0,
                pid=0,
                tree_terminated=True,
            )
        return real_run(argv, **kwargs)

    monkeypatch.setattr(worker_workspace, "_run", timeout_on_diff)
    return timed_out


def _write(root: Path, relative: str, data: bytes) -> None:
    (root / relative).parent.mkdir(parents=True, exist_ok=True)
    (root / relative).write_bytes(data)


def _write_cache(root: Path, tag: bytes | None) -> None:
    for relative in CACHE_FILES:
        _write(root, relative, b"cache-bytes")
    if tag is not None:
        _write(root, ".ruff_cache/CACHEDIR.TAG", tag)


def test_signature_constant_matches_cache_directory_tagging_spec() -> None:
    assert cachedir_tag.CACHEDIR_TAG_SIGNATURE == SIGNATURE
    assert len(SIGNATURE) == 43


def test_tag_swapped_between_lstat_and_open_is_not_a_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    _write(cache, "CACHEDIR.TAG", VALID_TAG)
    other = tmp_path / "other.bin"
    other.write_bytes(VALID_TAG)
    assert cachedir_tag._holds_cachedir_tag(cache) is True

    other_stat = cachedir_tag.os.stat(other)
    monkeypatch.setattr(cachedir_tag.os, "fstat", lambda fd: other_stat)

    assert cachedir_tag._holds_cachedir_tag(cache) is False


def test_tagged_tool_cache_is_not_candidate_delta(
    make_workspace: Any, git_timeout: list[list[str]]
) -> None:
    workspace = make_workspace(["a.txt"])
    _write_cache(workspace.path, VALID_TAG)
    (workspace.path / "a.txt").write_text("candidate-a", encoding="utf-8")

    assert worker_workspace.enforce_scope(workspace, git_phase="review_acceptance") == ["a.txt"]
    assert worker_workspace.changed_paths(workspace, git_phase="worker_finalization") == ["a.txt"]
    assert git_timeout, "the manifest fallback was not exercised"


@pytest.mark.parametrize(
    "tag",
    [None, b"Signature: 00000000000000000000000000000000\n", SIGNATURE[:-1]],
    ids=["no_tag", "wrong_signature", "truncated_signature"],
)
def test_untagged_or_missigned_cache_still_fails_scope(
    make_workspace: Any, git_timeout: list[list[str]], tag: bytes | None
) -> None:
    workspace = make_workspace(["a.txt"])
    _write_cache(workspace.path, tag)
    (workspace.path / "a.txt").write_text("candidate-a", encoding="utf-8")

    with pytest.raises(worker_workspace.WorkspaceError, match="scope_violation:") as excinfo:
        worker_workspace.enforce_scope(workspace, git_phase="worker_finalization")
    expected = list(CACHE_FILES) + ([".ruff_cache/CACHEDIR.TAG"] if tag is not None else [])
    for relative in expected:
        assert relative in str(excinfo.value)
    assert git_timeout


def test_cache_tag_directory_is_not_a_tag(
    make_workspace: Any, git_timeout: list[list[str]]
) -> None:
    workspace = make_workspace(["a.txt"])
    _write_cache(workspace.path, None)
    _write(workspace.path, ".ruff_cache/CACHEDIR.TAG/inner", SIGNATURE)

    with pytest.raises(worker_workspace.WorkspaceError, match="scope_violation:") as excinfo:
        worker_workspace.enforce_scope(workspace, git_phase="worker_finalization")
    assert CACHE_FILES[0] in str(excinfo.value)


def test_baseline_path_under_tagged_dir_keeps_its_delta(
    make_workspace: Any, git_timeout: list[list[str]]
) -> None:
    workspace = make_workspace(["a.txt"], {"tagged/kept.txt": b"canon-kept"})
    _write(workspace.path, "tagged/CACHEDIR.TAG", VALID_TAG)
    _write(workspace.path, "tagged/new.bin", b"cache-bytes")
    (workspace.path / "tagged/kept.txt").write_bytes(b"edited-kept")

    assert worker_workspace.changed_paths(workspace) == ["tagged/kept.txt"]
    with pytest.raises(worker_workspace.WorkspaceError, match="scope_violation:tagged/kept.txt$"):
        worker_workspace.enforce_scope(workspace)
    assert git_timeout


def test_verbatim_allowed_write_under_tagged_dir_is_reported(
    make_workspace: Any, git_timeout: list[list[str]]
) -> None:
    workspace = make_workspace(["a.txt", ".ruff_cache/keep.json"])
    _write_cache(workspace.path, VALID_TAG)
    _write(workspace.path, ".ruff_cache/keep.json", b"{}")

    assert worker_workspace.enforce_scope(workspace) == [".ruff_cache/keep.json"]
    assert git_timeout


def test_root_level_tag_does_not_hide_new_root_files(
    make_workspace: Any, git_timeout: list[list[str]]
) -> None:
    workspace = make_workspace(["a.txt"])
    _write(workspace.path, "CACHEDIR.TAG", VALID_TAG)
    _write(workspace.path, "stray.txt", b"stray")

    with pytest.raises(worker_workspace.WorkspaceError, match="scope_violation:") as excinfo:
        worker_workspace.enforce_scope(workspace)
    assert "CACHEDIR.TAG" in str(excinfo.value)
    assert "stray.txt" in str(excinfo.value)


def test_in_tagged_cache_dir_memoizes_each_directory_once(tmp_path: Path) -> None:
    _write(tmp_path, ".mypy_cache/CACHEDIR.TAG", VALID_TAG)
    _write(tmp_path, "plain/file.txt", b"x")
    memo: dict[str, bool] = {}

    assert cachedir_tag.in_tagged_cache_dir(tmp_path, ".mypy_cache/3.12/a/b.json", memo)
    assert cachedir_tag.in_tagged_cache_dir(tmp_path, ".mypy_cache/CACHEDIR.TAG", memo)
    assert not cachedir_tag.in_tagged_cache_dir(tmp_path, "plain/file.txt", memo)
    assert not cachedir_tag.in_tagged_cache_dir(tmp_path, "root.txt", memo)
    assert memo == {".mypy_cache": True, "plain": False}


@pytest.mark.skipif(not hasattr(cachedir_tag.os, "mkfifo"), reason="FIFOs are POSIX-only")
def test_fifo_swapped_in_after_lstat_does_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    regular = tmp_path / "regular"
    regular.write_bytes(VALID_TAG)
    vetted = cachedir_tag.os.lstat(regular)
    cachedir_tag.os.mkfifo(tmp_path / "CACHEDIR.TAG")
    monkeypatch.setattr(cachedir_tag.os, "lstat", lambda path: vetted)

    assert cachedir_tag._holds_cachedir_tag(tmp_path) is False


def test_new_ignored_file_is_not_candidate_delta_but_a_tracked_one_is(
    make_workspace: Any, git_timeout: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fallback answers what the timed-out Git delta answers for build output."""
    log = "out/build/Testing/LastTest.log"
    workspace = make_workspace(["a.txt", "out/**"], {".gitignore": b"out/\n"})
    _write(workspace.path, log, b"ctest ran")
    _write(workspace.path, "out/forced.txt", b"kept")
    _git(workspace.path, "add", "-f", "--", "out/forced.txt")
    (workspace.path / "a.txt").write_text("candidate-a", encoding="utf-8")

    fallback = worker_workspace.enforce_scope(workspace, git_phase="worker_finalization")
    assert git_timeout
    timing_out = worker_workspace._run

    def ignore_probe_times_out(argv: list[str], **kwargs: Any) -> Any:
        if argv[:2] == ["git", "check-ignore"]:
            return timing_out(["git", "diff", "--name-only"], **kwargs)
        return timing_out(argv, **kwargs)

    monkeypatch.setattr(worker_workspace, "_run", ignore_probe_times_out)
    assert log in worker_workspace.changed_paths(workspace)  # unanswered: every path stays
    monkeypatch.setattr(worker_workspace, "_run", REAL_RUN)
    assert fallback == worker_workspace.changed_paths(workspace) == ["a.txt", "out/forced.txt"]
