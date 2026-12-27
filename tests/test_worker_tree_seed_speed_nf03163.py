"""NF-2026-03163: worker and accept trees are prepared fast with identical results.

Files Git already placed are not copied again, declared inputs are hashed on a
pool, git-ignored build output matched only by an allowed glob is neither
walked nor hashed, and a transient dirty-probe failure is retried once.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import dirty_canonical_seed, promotion_merge, worker_workspace  # noqa: E402
from aiworkhub import worker_workspace_seed_copy as seed_copy  # noqa: E402

PLAIN = "src/plain.py"
DIRTY = "src/dirty.py"
CRLF = "src/crlf.txt"
EXEC = "tools/run.sh"
NEW = "out/new.txt"
KEEP_REPORT = "build/report.txt"
EXACT = "build/exact.bin"
OBJECT = "build/obj/o1.o"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=repo, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, check=False, shell=False,
    )


def _write(root: Path, relative: str, data: bytes) -> None:
    (root / relative).parent.mkdir(parents=True, exist_ok=True)
    (root / relative).write_bytes(data)


def _init(root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root.mkdir()
    for args in (
        ("init", "-q"),
        ("config", "user.email", "tests@example.invalid"),
        ("config", "user.name", "Task MCP Tests"),
        ("config", "core.autocrlf", "false"),
        ("config", "commit.gpgsign", "false"),
    ):
        assert _git(root, *args).returncode == 0
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))


def _commit(root: Path) -> None:
    assert _git(root, "add", "-A").returncode == 0
    assert _git(root, "commit", "-qm", "fixture").returncode == 0


@pytest.fixture
def mixed_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_git_cwd_or_skip: None) -> Path:
    root = tmp_path / "parent"
    _init(root, monkeypatch, tmp_path)
    _write(root, PLAIN, b"plain\n")
    _write(root, DIRTY, b"dirty-v1\n")
    _write(root, CRLF, b"line one\nline two\n")
    _write(root, EXEC, b"#!/bin/sh\n")
    _write(root, "read/input.txt", b"input\n")
    _commit(root)
    if os.name != "nt":
        assert _git(root, "update-index", "--chmod=+x", EXEC).returncode == 0
        assert _git(root, "commit", "-qm", "mode").returncode == 0
    _write(root, DIRTY, b"dirty-v2\n")  # tracked, uncommitted
    _write(root, CRLF, b"line one\r\nline two\r\n")  # CRLF against an LF blob
    _write(root, NEW, b"untracked\n")  # untracked, allowed
    return root


def _mixed_card() -> dict[str, Any]:
    return {
        "allowed_writes": ["src/**", "out/**", EXEC],
        "read_first": ["read/input.txt", NEW],  # an untracked allowed file is seeded by name
        "validation": ["cmake --build build"],
    }


def _record_copies(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    copied: list[str] = []
    real = worker_workspace._copy_one

    def spy(source: Path, destination: Path) -> None:
        copied.append(Path(destination).name)
        real(source, destination)

    monkeypatch.setattr(worker_workspace, "_copy_one", spy)
    return copied


def test_baselines_equal_the_plain_per_file_values(
    mixed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = _mixed_card()
    allowed = tuple(card["allowed_writes"])
    copied = _record_copies(monkeypatch)
    workspace = worker_workspace.create_workspace(mixed_repo, "req-nf03163-parity", card, "validation")
    try:
        plain_parent = {
            relative: worker_workspace._hash_path(mixed_repo / relative)
            for relative in worker_workspace._expand_declared(mixed_repo, allowed)
        }
        assert workspace.parent_baseline == plain_parent
        assert list(workspace.parent_baseline) == sorted(plain_parent)
        plain_tree = {
            relative: worker_workspace._hash_path(path)
            for relative, path in worker_workspace._worktree_manifest_paths(workspace.path)
        }
        # Later sealing may add files; every recorded entry must equal the plain digest.
        assert set(workspace.tree_baseline) <= set(plain_tree)
        assert workspace.tree_baseline == {k: plain_tree[k] for k in workspace.tree_baseline}
        assert {PLAIN, DIRTY, CRLF, NEW} <= set(workspace.tree_baseline)
        assert set(worker_workspace._expand_declared(workspace.path, allowed)) <= set(
            workspace.workspace_baseline
        )
        for relative, digest in workspace.workspace_baseline.items():
            assert digest == worker_workspace._hash_path(workspace.path / relative), relative
        assert workspace.dirty_at_seed == (NEW, DIRTY)
        assert "base_blobs" in workspace.provisioning_timings_ms
        # Only what differs from the Git checkout is copied.
        assert Path(PLAIN).name not in copied
        assert {Path(DIRTY).name, Path(CRLF).name, Path(NEW).name} <= set(copied)
        assert (workspace.path / CRLF).read_bytes() == b"line one\r\nline two\r\n"
    finally:
        worker_workspace.cleanup_workspace(mixed_repo, workspace.path, workspace.home)


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable mode")
def test_executable_mode_is_kept_by_the_seed(
    mixed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = _mixed_card()
    workspace = worker_workspace.create_workspace(mixed_repo, "req-nf03163-mode", card, "validation")
    try:
        live = (mixed_repo / EXEC).stat().st_mode & 0o777
        assert (workspace.path / EXEC).stat().st_mode & 0o777 == live
        assert workspace.workspace_baseline[EXEC] == worker_workspace._hash_path(mixed_repo / EXEC)
    finally:
        worker_workspace.cleanup_workspace(mixed_repo, workspace.path, workspace.home)


def test_only_files_that_differ_reach_copy_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, path = tmp_path / "repo", tmp_path / "wt"
    names = ("same", "bytes", "mode", "gone")
    for name in names:
        _write(repo, name, b"abcd")
        _write(path, name, b"abcd")
    _write(path, "bytes", b"abce")  # same size, different bytes
    os.remove(path / "gone")
    different_mode = os.name != "nt"
    if different_mode:
        try:
            os.chmod(repo / "mode", 0o755)
        except OSError:
            different_mode = False
    seen: list[str] = []
    lock = threading.Lock()

    def fake_copy(source: Path, destination: Path) -> None:
        with lock:
            seen.append(Path(destination).name)
        Path(destination).write_bytes(b"abcd")  # a real copy leaves the destination behind

    monkeypatch.setattr(worker_workspace, "_copy_one", fake_copy)
    copied = seed_copy.copy_seeds(repo, path, list(names[:3]), ["gone"])
    assert "same" not in seen
    expected = {"bytes", "gone"} | ({"mode"} if different_mode else set())
    assert set(seen) == expected
    assert set(copied) == expected
    assert copied[-1] == "gone"


@pytest.fixture
def clean_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_git_cwd_or_skip: None) -> tuple[Path, Path]:
    """A repository, a fresh checkout of its HEAD, and the bytes that then changed only in the repository."""
    repo, path = tmp_path / "parent", tmp_path / "wt"
    _init(repo, monkeypatch, tmp_path)
    for name in ("plain", "dirty", "staged", "hidden", "crlf", "deep/plain"):
        _write(repo, name, b"abcd\n")
    _commit(repo)
    assert _git(repo, "worktree", "add", "-q", "--detach", str(path)).returncode == 0
    assert _git(repo, "update-index", "--assume-unchanged", "hidden").returncode == 0
    for name in ("dirty", "staged", "hidden"):
        _write(repo, name, b"abce\n")  # same size, different bytes
    assert _git(repo, "add", "staged").returncode == 0
    _write(repo, "crlf", b"abcd\r\n")
    _write(repo, "untracked", b"abcd\n")
    monkeypatch.setattr(seed_copy, "GIT_PROOF_MIN_FILES", 1)
    return repo, path


_SEEDS = ["plain", "dirty", "staged", "hidden", "crlf", "untracked", "deep/plain"]
_CHANGED = ["dirty", "staged", "hidden", "crlf", "untracked"]


def test_git_proves_the_unchanged_files_of_a_large_seed(
    clean_tree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, path = clean_tree
    compared: list[str] = []
    real = seed_copy._already_placed
    monkeypatch.setattr(
        seed_copy, "_already_placed",
        lambda source, destination: compared.append(source.name) or real(source, destination),
    )
    assert seed_copy.copy_seeds(repo, path, _SEEDS, ["plain", "deep/plain"]) == _CHANGED
    assert sorted(compared) == sorted(_CHANGED)  # the clean ones were never opened
    for name in _SEEDS:
        assert (path / name).read_bytes() == (repo / name).read_bytes(), name


def test_a_clean_path_whose_checkout_wrote_other_line_endings_is_copied(
    clean_tree: tuple[Path, Path]
) -> None:
    repo, path = clean_tree
    assert _git(repo, "config", "core.autocrlf", "true").returncode == 0
    assert _git(repo, "add", "--renormalize", "crlf").returncode == 0
    assert "crlf" in seed_copy._clean_in_canonical(repo, path, worker_workspace._run)
    assert "crlf" in seed_copy.copy_seeds(repo, path, _SEEDS, [])
    assert (path / "crlf").read_bytes() == b"abcd\r\n"


@pytest.mark.parametrize("failing", ["rev-parse", "ls-files", "diff"])
def test_without_a_git_proof_every_file_is_compared(
    clean_tree: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    repo, path = clean_tree
    real = worker_workspace._run

    def run(argv: list[str], **kwargs: Any) -> Any:
        if failing in argv:
            return SimpleNamespace(returncode=128, stdout=b"", stderr=b"")
        return real(argv, **kwargs)

    monkeypatch.setattr(worker_workspace, "_run", run)
    assert seed_copy._clean_in_canonical(repo, path, worker_workspace._run) == frozenset()
    assert seed_copy.copy_seeds(repo, path, _SEEDS, []) == _CHANGED


def test_a_symlink_destination_is_never_taken_as_placed(tmp_path: Path) -> None:
    repo, path = tmp_path / "repo", tmp_path / "wt"
    _write(repo, "link", b"abcd")
    _write(path, "elsewhere", b"abcd")
    try:
        os.symlink(path / "elsewhere", path / "link")
    except OSError:
        pytest.skip("symlink creation is unavailable")
    # Equal bytes behind a symlink still need the copy step (which refuses it).
    assert not seed_copy._already_placed(repo / "link", path / "link")
    # The destination guard of the live loop is kept and refuses it before any copy.
    with pytest.raises(worker_workspace.WorkspaceError, match="symlink_path_component_forbidden"):
        seed_copy.copy_seeds(repo, path, ["link"], [])


def test_support_destination_must_exist_after_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, path = tmp_path / "repo", tmp_path / "wt"
    _write(repo, "support.py", b"x")
    path.mkdir()
    monkeypatch.setattr(worker_workspace, "_copy_one", lambda source, destination: None)
    with pytest.raises(worker_workspace.WorkspaceError, match="validation_worker_support_missing:support.py"):
        seed_copy.copy_seeds(repo, path, [], ["support.py"])
    with pytest.raises(worker_workspace.WorkspaceError, match="validation_worker_support_missing:absent.py"):
        seed_copy.copy_seeds(repo, path, [], ["absent.py"])


def test_a_pool_task_error_surfaces_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, path = tmp_path / "repo", tmp_path / "wt"
    _write(repo, "a.txt", b"a")
    path.mkdir()

    def boom(source: Path, destination: Path) -> None:
        raise worker_workspace.WorkspaceError("symlink_seed_forbidden:probe")

    monkeypatch.setattr(worker_workspace, "_copy_one", boom)
    with pytest.raises(worker_workspace.WorkspaceError, match="symlink_seed_forbidden:probe"):
        seed_copy.copy_seeds(repo, path, ["a.txt"], [])


@pytest.fixture
def ignored_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_git_cwd_or_skip: None) -> Path:
    root = tmp_path / "parent"
    _init(root, monkeypatch, tmp_path)
    _write(root, ".gitignore", b"build/\n")
    _write(root, "src/a.py", b"a = 1\n")
    _commit(root)
    for relative in (OBJECT, "build/obj/o2.o", KEEP_REPORT, EXACT):
        _write(root, relative, relative.encode())
    return root


def _ignored_card() -> dict[str, Any]:
    return {
        "allowed_writes": ["src/**", "build/**", EXACT],
        "required_outputs": [KEEP_REPORT],
        "read_first": ["src/a.py"],
    }


def _record_hashes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    hashed: list[str] = []
    real = worker_workspace._hash_path

    def spy(path: Path) -> Any:
        hashed.append(Path(path).as_posix())
        return real(path)

    monkeypatch.setattr(worker_workspace, "_hash_path", spy)
    return hashed


def test_ignored_build_output_under_a_glob_is_not_hashed(
    ignored_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hashed = _record_hashes(monkeypatch)
    blob_inputs: list[list[str]] = []
    real_blobs = promotion_merge.record_base_blobs

    def spy_blobs(root: Path, baseline: dict[str, str | None]) -> dict[str, str]:
        blob_inputs.append(sorted(baseline))
        return real_blobs(root, baseline)

    monkeypatch.setattr(promotion_merge, "record_base_blobs", spy_blobs)
    workspace = worker_workspace.create_workspace(
        ignored_repo, "req-nf03163-ignored", _ignored_card(), "validation"
    )
    try:
        assert not any(OBJECT in value for value in hashed)
        assert OBJECT not in workspace.parent_baseline
        assert "build/obj/o2.o" not in workspace.parent_baseline
        assert workspace.parent_baseline[KEEP_REPORT] == worker_workspace._hash_path(ignored_repo / KEEP_REPORT)
        assert workspace.parent_baseline[EXACT] == worker_workspace._hash_path(ignored_repo / EXACT)
        assert workspace.parent_baseline["src/a.py"] is not None
        assert blob_inputs and not any(row.startswith("build/obj/") for row in blob_inputs[-1])
        assert "src/a.py" in workspace.parent_baseline_blob
        assert "base_blobs" in workspace.provisioning_timings_ms
    finally:
        worker_workspace.cleanup_workspace(ignored_repo, workspace.path, workspace.home)


def test_kept_ignored_paths_are_judged_as_before(
    ignored_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = worker_workspace.create_workspace(
        ignored_repo, "req-nf03163-judged", _ignored_card(), "validation"
    )
    try:
        for relative in (KEEP_REPORT, EXACT):
            _write(workspace.path, relative, b"worker output " + relative.encode())
            assert worker_workspace.promotion_preflight(workspace, [relative])[0] == [relative]
        _write(ignored_repo, KEEP_REPORT, b"canonical moved on")
        with pytest.raises(worker_workspace.WorkspaceError, match=f"parent_changed_since_launch:{KEEP_REPORT}"):
            worker_workspace.promotion_preflight(workspace, [KEEP_REPORT])
        _write(ignored_repo, EXACT, b"canonical moved on")
        with pytest.raises(worker_workspace.WorkspaceError, match=f"parent_changed_since_launch:{EXACT}"):
            worker_workspace.promotion_preflight(workspace, [EXACT])
    finally:
        worker_workspace.cleanup_workspace(ignored_repo, workspace.path, workspace.home)


def test_failed_ignored_listing_keeps_the_full_expansion(
    ignored_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_run = worker_workspace._run

    def run(argv: list[str], *args: Any, **kwargs: Any) -> Any:
        if "--ignored" in argv:
            return SimpleNamespace(returncode=128, stdout=b"", stderr=b"fatal: listing")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(worker_workspace, "_run", run)
    workspace = worker_workspace.create_workspace(
        ignored_repo, "req-nf03163-fallback", _ignored_card(), "validation"
    )
    try:
        assert workspace.parent_baseline[OBJECT] == worker_workspace._hash_path(ignored_repo / OBJECT)
        assert "build/obj/o2.o" in workspace.parent_baseline
    finally:
        worker_workspace.cleanup_workspace(ignored_repo, workspace.path, workspace.home)


def test_listing_exception_and_exact_entries_are_not_pruned(
    ignored_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(argv: list[str], **kwargs: Any) -> Any:
        raise OSError("git unavailable")

    assert seed_copy.ignored_skip(ignored_repo, broken, [], []) is None
    skip = seed_copy.ignored_skip(ignored_repo, worker_workspace._run, ["build/obj/o2.o"], [KEEP_REPORT])
    assert skip is not None
    assert skip(OBJECT, False) is True
    assert skip("build/obj", True) is False  # holds a seeded path: walked, filtered per file
    assert skip("build/obj/o2.o", False) is False
    assert skip(KEEP_REPORT, False) is False
    assert skip("src/a.py", False) is False
    only_listed = seed_copy.ignored_skip(ignored_repo, worker_workspace._run, [], [])
    assert only_listed is not None and only_listed("build", True) is True
    # An exact allowed entry is never filtered, even inside an ignored directory.
    rows = worker_workspace._expand_declared(ignored_repo, ["build/**", EXACT], skip=only_listed)
    assert rows == [EXACT]


def test_rehash_changed_only_hashes_what_it_must(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("kept", "changed", "absent", "added"):
        _write(tmp_path, name, name.encode())
    previous = {"kept": "file:644:old-kept", "changed": "file:644:old", "absent": None}
    hashed = _record_hashes(monkeypatch)
    result = seed_copy.rehash_changed(
        tmp_path, previous, ["absent", "added", "changed", "kept"], ["changed"]
    )
    assert sorted(Path(value).name for value in hashed) == ["absent", "added", "changed"]
    assert result["kept"] == "file:644:old-kept"
    for name in ("absent", "added", "changed"):
        assert result[name] == worker_workspace._hash_path(tmp_path / name)


def test_dirty_probe_failing_once_is_retried(tmp_path: Path) -> None:
    calls: list[int] = []

    class _Failed:
        returncode = 128
        stdout = b""
        stderr = b"fatal: index.lock"

    class _Ok:
        returncode = 0
        stdout = b""
        stderr = b""

    def run(argv: list[str], **kwargs: Any) -> Any:
        calls.append(1)
        return _Failed() if len(calls) == 1 else _Ok()

    assert dirty_canonical_seed.dirty_seeded_paths(tmp_path, ["src/a.py"], run) == ()
    assert len(calls) >= 2


def test_dirty_probe_failing_twice_names_its_return_code(tmp_path: Path) -> None:
    calls: list[int] = []

    class _Failed:
        returncode = 128
        stdout = b""
        stderr = b"fatal: probe"

    def run(argv: list[str], **kwargs: Any) -> Any:
        calls.append(1)
        return _Failed()

    with pytest.raises(
        worker_workspace.WorkspaceError, match="dirty_canonical_seed_probe_failed:returncode=128:fatal: probe"
    ):
        dirty_canonical_seed.dirty_seeded_paths(tmp_path, ["src/a.py"], run)
    assert len(calls) == 2
