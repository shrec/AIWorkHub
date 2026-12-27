"""NF-2026-02589: the gate tree is built from ONE canonical commit.

The sparse toolchain fill used to list the LIVE canonical index and copy bytes
from the LIVE canonical working tree, so a canonical commit that changed an
existing file and added a new file depending on it tore the gate tree: the new
file was filled while the existing one kept its old version. The fill now reads
every byte from one resolved snapshot in the git object store and restarts when
that ref moves; the combined-tree materialization restarts when canonical HEAD
moves under it.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from aiworkhub import gate_tree_commit, quality_evidence, worker_workspace
from aiworkhub.worker_workspace import (
    WorkspaceError,
    cleanup_workspace,
    create_combined_validation_workspace,
    create_workspace,
)

CONFIG = ".aiworkhub/quality.json"
API = "src/pkg/api.py"
USE_API = "src/pkg/use_api.py"
CHECK_ID = "use-api-matches-api"

# Passes iff use_api.py exists exactly when api.py is the API = 2 version: a
# torn tree (C2's new file next to C1's api.py) fails it.
_CONSISTENT_TREE = (
    "from pathlib import Path; "
    f"api = Path({API!r}).read_text(); "
    f"used = Path({USE_API!r}).exists(); "
    "raise SystemExit(0 if used == ('API = 2' in api) else 1)"
)

_GIT = shutil.which("git")
requires_git = pytest.mark.skipif(_GIT is None, reason="git executable unavailable")


def _env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items()
            if not key.upper().startswith("GIT_")}


def _git(root: Path, *args: str) -> str:
    completed = subprocess.run(
        [str(_GIT), "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false",
         "-C", str(root), *args],
        check=True, capture_output=True, stdin=subprocess.DEVNULL,
        timeout=60, env=_env(),
    )
    return completed.stdout.decode("utf-8", errors="replace").strip()


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _declare(root: Path) -> None:
    _write(root, CONFIG, json.dumps({"checks": [
        {"id": CHECK_ID, "kind": "test",
         "command": [sys.executable, "-c", _CONSISTENT_TREE]},
    ]}))


def _init_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "AIWorkHub Test")
    _git(root, "config", "core.autocrlf", "false")


def _commit_all(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _tree_blob(root: Path, commit: str, relative: str) -> str:
    return _git(root, "ls-tree", commit, "--", relative).split()[2]


def _disk_blob(root: Path, path: Path) -> str:
    return _git(root, "hash-object", "--no-filters", str(path))


def _snapshot(root: Path) -> dict[str, str]:
    """Every file (sha256) and directory under ``root``; pycache is ignored."""

    seen: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        parts = path.relative_to(root).parts
        if "__pycache__" in parts:
            continue
        seen["/".join(parts)] = (
            hashlib.sha256(path.read_bytes()).hexdigest()
            if path.is_file() else "<dir>"
        )
    return seen


def _c1_with_both_files(canonical: Path) -> str:
    _init_repo(canonical)
    _declare(canonical)
    _write(canonical, "src/pkg/__init__.py", "")
    _write(canonical, API, "API = 1\n")
    _write(canonical, USE_API, "USES = 1\n")
    return _commit_all(canonical, "C1")


def _commit_c2_both_changed(canonical: Path) -> str:
    _write(canonical, API, "API = 2\n")
    _write(canonical, USE_API, "USES = 2\n")
    return _commit_all(canonical, "C2")


def _committing_copy(
    monkeypatch: pytest.MonkeyPatch, commit: object, *, every_call: bool,
) -> list[int]:
    """Wrap ``_copy_sparse_input`` so canonical commits between the fill's reads."""

    real_copy = quality_evidence._copy_sparse_input
    lock = threading.Lock()
    calls: list[int] = []

    def _copy_then_commit(blob: object, root: Path, relative: str) -> str:
        outcome = real_copy(blob, root, relative)
        with lock:
            calls.append(1)
            if every_call or len(calls) == 1:
                commit()  # type: ignore[operator]
        return outcome

    monkeypatch.setattr(quality_evidence, "_copy_sparse_input", _copy_then_commit)
    return calls


@requires_git
@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_gate_tree_never_receives_a_newer_commits_dependent_file(tmp_path: Path) -> None:
    """New test 1: a C1 validation worktree gets nothing from canonical C2."""

    canonical = tmp_path / "canonical"
    _init_repo(canonical)
    _declare(canonical)
    _write(canonical, "src/pkg/__init__.py", "")
    _write(canonical, API, "API = 1\n")
    c1 = _commit_all(canonical, "C1")
    validation = tmp_path / "validation"
    _git(canonical, "worktree", "add", "--detach", str(validation), c1)
    _write(canonical, API, "API = 2\n")
    _write(canonical, USE_API, "from pkg.api import API\nassert API == 2\n")
    _commit_all(canonical, "C2")

    gate = quality_evidence.run_completion_quality_gate(
        validation,
        changed_paths=[CONFIG],
        combined_tree_scope=True,
        policy_root=None,
        baseline_root=canonical,
    )

    row = next(item for item in gate["checks"] if item["check_id"] == CHECK_ID)
    assert row["status"] == "passed", row["summary"]
    assert gate["passed"] is True, gate["blocking_checks"]
    assert not (validation / USE_API).exists()
    assert (validation / API).read_text(encoding="utf-8") == "API = 1\n"


@requires_git
@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_worktree_fill_reads_one_commit_while_canonical_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """New test 2: both filled files come from one commit, never one of each."""

    canonical = tmp_path / "canonical"
    c1 = _c1_with_both_files(canonical)
    validation = tmp_path / "validation"
    _git(canonical, "worktree", "add", "--detach", str(validation), c1)
    (validation / API).unlink()
    (validation / USE_API).unlink()
    c2_holder: list[str] = []
    _committing_copy(
        monkeypatch,
        lambda: c2_holder.append(_commit_c2_both_changed(canonical)),
        every_call=False,
    )

    result = quality_evidence._fill_sparse_toolchain_inputs(
        validation, canonical, [CONFIG],
    )
    try:
        assert result.error == ""
        assert set(result.filled) == {API, USE_API}
        assert c2_holder, "canonical never committed C2 between the reads"
        c2 = c2_holder[0]
        filled = {
            relative: _disk_blob(canonical, validation / relative)
            for relative in (API, USE_API)
        }
        from_c1 = {relative: _tree_blob(canonical, c1, relative) for relative in filled}
        from_c2 = {relative: _tree_blob(canonical, c2, relative) for relative in filled}
        assert from_c1 != from_c2
        assert filled in (from_c1, from_c2)
        # The validation tree's own HEAD is the snapshot; C2 never moves it.
        assert filled == from_c1
        assert result.snapshot == f"validation_head:{c1}"
    finally:
        quality_evidence._remove_sparse_fill(validation, result)


@requires_git
@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_plain_dir_fill_restarts_from_the_new_toolchain_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A moved toolchain HEAD discards the fill and refills from the new HEAD."""

    canonical = tmp_path / "canonical"
    c1 = _c1_with_both_files(canonical)
    union = tmp_path / "union"
    _declare(union)
    c2_holder: list[str] = []
    calls = _committing_copy(
        monkeypatch,
        lambda: c2_holder.append(_commit_c2_both_changed(canonical)),
        every_call=False,
    )

    result = quality_evidence._fill_sparse_toolchain_inputs(union, canonical, [CONFIG])
    try:
        assert result.error == ""
        c2 = c2_holder[0]
        assert result.snapshot == f"toolchain_head:{c2}"
        # The first attempt's copies were redone: one fill per snapshot.
        assert len(calls) == 2 * len(result.filled)
        for relative in (API, USE_API):
            assert _disk_blob(canonical, union / relative) == _tree_blob(
                canonical, c2, relative
            ), relative
        assert _tree_blob(canonical, c1, API) != _tree_blob(canonical, c2, API)
    finally:
        quality_evidence._remove_sparse_fill(union, result)


@requires_git
@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_head_moving_on_every_attempt_fails_closed_without_residue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """New test 3: three moved snapshots -> failed builtin row, tree untouched."""

    canonical = tmp_path / "canonical"
    _c1_with_both_files(canonical)
    union = tmp_path / "union"
    _declare(union)
    before = _snapshot(union)
    _committing_copy(
        monkeypatch,
        lambda: _git(canonical, "commit", "-q", "--allow-empty", "-m", "moved"),
        every_call=True,
    )

    results = quality_evidence.run_declared_checks(
        union, changed_paths=[CONFIG], toolchain_root=canonical,
    )

    assert [item.check_id for item in results] == ["builtin:sparse_fill_snapshot"]
    assert results[0].status == "failed"
    assert results[0].error == "sparse_fill_head_moved:attempts=3"
    assert results[0].error == quality_evidence.SPARSE_FILL_HEAD_MOVED_ERROR
    assert _snapshot(union) == before

    gate = quality_evidence.run_completion_quality_gate(
        union,
        changed_paths=[CONFIG],
        combined_tree_scope=True,
        policy_root=None,
        baseline_root=canonical,
    )
    assert gate["passed"] is False
    assert _snapshot(union) == before


def _combined_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, dict, object]:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo, "base.txt", "base\n")
    _commit_all(repo, "C1")
    worktree_root = tmp_path / "worktrees"
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(worktree_root))
    card = {
        "allowed_writes": ["feature.txt"],
        "read_first": [],
        "immutable_inputs": [],
        "required_outputs": [],
    }
    candidate = create_workspace(repo, "candidate_request", card, "validation")
    (candidate.path / "feature.txt").write_text("new\n", encoding="utf-8")
    return repo, worktree_root, card, candidate


def _commit_c2_files(repo: Path) -> str:
    _write(repo, "c2_api.txt", "API = 2\n")
    _write(repo, "c2_use_api.txt", "uses API = 2\n")
    return _commit_all(repo, "C2")


def _commit_torn_on_overlay(
    monkeypatch: pytest.MonkeyPatch, repo: Path, commits: list[int], *, every_call: bool,
) -> None:
    """Tear each attempt: it copied one uncommitted file, and a commit adds that one and another."""

    real_overlay = worker_workspace._overlay_regular_path
    _write(repo, "c2_api.txt", "API = 2\n")  # untracked canonical delta, read live

    def _overlay_then_commit(source: Path, target: Path, relative: str) -> None:
        real_overlay(source, target, relative)
        if relative == "feature.txt" or (commits and not every_call):
            return
        commits.append(1)
        _write(repo, f"c2_use_api{len(commits)}.txt", "uses API = 2\n")
        _commit_all(repo, f"moved {len(commits)}")
        if every_call:
            _write(repo, "c2_api.txt", f"API = {len(commits) + 2}\n")

    monkeypatch.setattr(worker_workspace, "_overlay_regular_path", _overlay_then_commit)


@requires_git
def test_combined_tree_restarts_from_the_moved_canonical_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """New test 4a: a commit that tears the materialization rebuilds the union at C2."""

    repo, _root, card, candidate = _combined_fixture(tmp_path, monkeypatch)
    builds = _count_union_builds(monkeypatch)
    _commit_torn_on_overlay(monkeypatch, repo, [], every_call=False)
    try:
        combined, evidence = create_combined_validation_workspace(
            candidate, card, ["feature.txt"],
        )
        try:
            assert len(builds) == 2
            assert combined.base_oid == _git(repo, "rev-parse", "HEAD")
            assert (combined.path / "c2_api.txt").read_text(encoding="utf-8") == (
                "API = 2\n"
            )
            assert (combined.path / "c2_use_api1.txt").read_text(encoding="utf-8") == (
                "uses API = 2\n"
            )
            assert (combined.path / "feature.txt").read_text(encoding="utf-8") == "new\n"
            assert evidence["candidate_paths"] == ["feature.txt"]
        finally:
            cleanup_workspace(combined.repo, combined.path, combined.home)
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)


@requires_git
@pytest.mark.parametrize("overlaid", [False, True])
def test_combined_tree_is_kept_when_the_moved_head_did_not_tear_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overlaid: bool,
) -> None:
    """Another accept's commit costs no rebuild: the tree is all C1, or all C2 when it copied C2's files."""

    repo, _root, card, candidate = _combined_fixture(tmp_path, monkeypatch)
    c1 = _git(repo, "rev-parse", "HEAD")
    builds = _count_union_builds(monkeypatch)
    real_overlay = worker_workspace._overlay_regular_path
    if overlaid:  # promoted, not yet committed: the build reads both files live
        _write(repo, "c2_api.txt", "API = 2\n")
        _write(repo, "c2_use_api.txt", "uses API = 2\n")

    def _overlay_then_commit(source: Path, target: Path, relative: str) -> None:
        real_overlay(source, target, relative)
        if relative == "feature.txt":  # the last file of the build
            _commit_c2_files(repo)

    monkeypatch.setattr(worker_workspace, "_overlay_regular_path", _overlay_then_commit)
    try:
        combined, _evidence = create_combined_validation_workspace(candidate, card, ["feature.txt"])
        try:
            assert _git(repo, "rev-parse", "HEAD") != c1
            assert len(builds) == 1
            assert combined.base_oid == c1
            for name in ("c2_api.txt", "c2_use_api.txt"):
                assert (combined.path / name).exists() is overlaid
        finally:
            cleanup_workspace(combined.repo, combined.path, combined.home)
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)


@requires_git
def test_a_failing_git_probe_never_proves_an_untorn_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo, "base.txt", "base\n")
    c1 = _commit_all(repo, "C1")
    c2 = _commit_c2_files(repo)
    assert gate_tree_commit.holds_one_commit(repo, repo, c1, c2)
    assert not gate_tree_commit.holds_one_commit(repo, repo, c1, "0" * 40)
    real = worker_workspace._run
    for failing in ("hash-object", "ls-files", "ls-tree"):
        monkeypatch.setattr(
            worker_workspace, "_run",
            lambda argv, _step=failing, **kw: (
                subprocess.CompletedProcess(argv, 128, "", "") if _step in argv else real(argv, **kw)
            ),
        )
        assert not gate_tree_commit.holds_one_commit(repo, repo, c1, c2), failing


@requires_git
def test_combined_tree_gives_up_when_head_moves_on_every_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """New test 4b: three torn attempts raise and leave no union worktree."""

    repo, worktree_root, card, candidate = _combined_fixture(tmp_path, monkeypatch)
    commits: list[int] = []
    _commit_torn_on_overlay(monkeypatch, repo, commits, every_call=True)
    try:
        with pytest.raises(WorkspaceError, match="combined_tree_head_moved:attempts=3"):
            create_combined_validation_workspace(candidate, card, ["feature.txt"])
        # Every one of the three attempts saw canonical HEAD move under it.
        assert len(commits) >= 3
        leftovers = [
            path for path in worktree_root.glob("union2_*")
            if (path / "worktree").exists() or (path / "home").exists()
        ]
        assert leftovers == []
        registered = _git(repo, "worktree", "list", "--porcelain")
        assert "union2_" not in registered
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)


_SHARED = "shared.txt"
_SHARED_BASE = "".join(f"{name}\n" for name in "abcdefg")


def _shared_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, dict, object]:
    """A candidate that edits line ``a`` of a file tracked in canonical."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo, _SHARED, _SHARED_BASE)
    _commit_all(repo, "C1")
    worktree_root = tmp_path / "worktrees"
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(worktree_root))
    card = {
        "allowed_writes": [_SHARED],
        "read_first": [],
        "immutable_inputs": [],
        "required_outputs": [],
    }
    candidate = create_workspace(repo, "candidate_request", card, "validation")
    (candidate.path / _SHARED).write_bytes(
        _SHARED_BASE.replace("a\n", "a-candidate\n", 1).encode("utf-8")
    )
    return repo, worktree_root, card, candidate


def _count_union_builds(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every combined-tree attempt (one ``union2_`` workspace each)."""

    real_create = worker_workspace.create_workspace
    builds: list[str] = []

    def _counting(repo, request_id, *args, **kwargs):  # type: ignore[no-untyped-def]
        if str(request_id).startswith("union2_"):
            builds.append(str(request_id))
        return real_create(repo, request_id, *args, **kwargs)

    monkeypatch.setattr(worker_workspace, "create_workspace", _counting)
    return builds


def _union_leftovers(worktree_root: Path) -> list[Path]:
    return [
        path for path in worktree_root.glob("union2_*")
        if (path / "worktree").exists() or (path / "home").exists()
    ]


@requires_git
def test_combined_tree_restarts_when_a_candidate_file_changes_in_canonical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NF-2026-03212: another accept rewrote a candidate path mid-build."""

    repo, worktree_root, card, candidate = _shared_fixture(tmp_path, monkeypatch)
    builds = _count_union_builds(monkeypatch)
    real_overlay = worker_workspace._overlay_regular_path
    edited_by_other_accept = _SHARED_BASE.replace("g\n", "g-other\n", 1)
    fired: list[int] = []

    def _overlay_then_rewrite(source: Path, target: Path, relative: str) -> None:
        real_overlay(source, target, relative)
        if not fired:
            fired.append(1)
            _write(repo, _SHARED, edited_by_other_accept)  # HEAD stays put

    monkeypatch.setattr(worker_workspace, "_overlay_regular_path", _overlay_then_rewrite)
    try:
        combined, _evidence = create_combined_validation_workspace(
            candidate, card, [_SHARED],
        )
        try:
            assert fired
            assert len(builds) == 2  # the first attempt was discarded
            assert len(_union_leftovers(worktree_root)) == 1  # only the returned tree
            merged = (combined.path / _SHARED).read_text(encoding="utf-8")
            assert merged == edited_by_other_accept.replace("a\n", "a-candidate\n", 1)
        finally:
            cleanup_workspace(combined.repo, combined.path, combined.home)
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)


@requires_git
def test_combined_tree_ignores_a_canonical_file_outside_the_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NF-2026-03212: a non-candidate canonical change causes no restart."""

    repo, _root, card, candidate = _combined_fixture(tmp_path, monkeypatch)
    builds = _count_union_builds(monkeypatch)
    real_overlay = worker_workspace._overlay_regular_path
    fired: list[int] = []

    def _overlay_then_touch_other(source: Path, target: Path, relative: str) -> None:
        real_overlay(source, target, relative)
        fired.append(1)
        _write(repo, "base.txt", f"base changed {len(fired)}\n")

    monkeypatch.setattr(worker_workspace, "_overlay_regular_path", _overlay_then_touch_other)
    try:
        combined, _evidence = create_combined_validation_workspace(
            candidate, card, ["feature.txt"],
        )
        try:
            assert fired
            assert len(builds) == 1
        finally:
            cleanup_workspace(combined.repo, combined.path, combined.home)
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)


@requires_git
def test_combined_tree_gives_up_when_a_candidate_file_changes_on_every_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NF-2026-03212: three rewritten attempts raise and leave no union worktree."""

    repo, worktree_root, card, candidate = _shared_fixture(tmp_path, monkeypatch)
    builds = _count_union_builds(monkeypatch)
    real_overlay = worker_workspace._overlay_regular_path
    rewrites: list[int] = []

    def _overlay_then_rewrite(source: Path, target: Path, relative: str) -> None:
        real_overlay(source, target, relative)
        rewrites.append(1)
        _write(repo, _SHARED, _SHARED_BASE.replace("g\n", f"g-{len(rewrites)}\n", 1))

    monkeypatch.setattr(worker_workspace, "_overlay_regular_path", _overlay_then_rewrite)
    try:
        with pytest.raises(WorkspaceError, match="combined_tree_head_moved:attempts=3"):
            create_combined_validation_workspace(candidate, card, [_SHARED])
        assert len(builds) == 3
        assert _union_leftovers(worktree_root) == []
        assert "union2_" not in _git(repo, "worktree", "list", "--porcelain")
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)


@requires_git
def test_combined_tree_new_candidate_file_causes_no_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NF-2026-03212: a candidate path absent from canonical is stable."""

    _repo, _root, card, candidate = _combined_fixture(tmp_path, monkeypatch)
    builds = _count_union_builds(monkeypatch)
    try:
        combined, evidence = create_combined_validation_workspace(
            candidate, card, ["feature.txt"],
        )
        try:
            assert len(builds) == 1
            assert evidence["candidate_paths"] == ["feature.txt"]
        finally:
            cleanup_workspace(combined.repo, combined.path, combined.home)
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)


@requires_git
@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_blob_read_failure_fails_closed_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A snapshot blob that cannot be read stops the fill: no check may run."""

    canonical = tmp_path / "canonical"
    c1 = _c1_with_both_files(canonical)
    validation = tmp_path / "validation"
    _git(canonical, "worktree", "add", "--detach", str(validation), c1)
    (validation / API).unlink()
    before = _snapshot(validation)
    monkeypatch.setattr(
        quality_evidence, "_checkout_sparse_blobs",
        lambda *_a, **_k: ({}, "git_checkout_index_failed:returncode=128"),
    )

    with pytest.raises(OSError, match="sparse_fill_blob_read_failed:git_checkout_index_failed"):
        quality_evidence._fill_sparse_toolchain_inputs(validation, canonical, [CONFIG])
    assert _snapshot(validation) == before


@requires_git
@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_unresolvable_snapshot_after_fill_names_the_real_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-resolve failure undoes the fill and names its cause, not a HEAD move."""

    canonical = tmp_path / "canonical"
    c1 = _c1_with_both_files(canonical)
    validation = tmp_path / "validation"
    _git(canonical, "worktree", "add", "--detach", str(validation), c1)
    (validation / API).unlink()
    before = _snapshot(validation)
    real_resolve = quality_evidence._resolve_sparse_snapshot
    calls: list[bool] = []

    def _resolve(validation_root: Path, toolchain_root: Path, *, with_entries: bool):
        calls.append(with_entries)
        if not with_entries:
            return None, "sparse_snapshot_unavailable:probe"
        return real_resolve(validation_root, toolchain_root, with_entries=with_entries)

    monkeypatch.setattr(quality_evidence, "_resolve_sparse_snapshot", _resolve)

    result = quality_evidence._fill_sparse_toolchain_inputs(validation, canonical, [CONFIG])

    assert result.error == "sparse_snapshot_unavailable:probe"
    assert result.error != quality_evidence.SPARSE_FILL_HEAD_MOVED_ERROR
    assert result.filled == ()
    assert calls == [True, False]
    assert _snapshot(validation) == before
