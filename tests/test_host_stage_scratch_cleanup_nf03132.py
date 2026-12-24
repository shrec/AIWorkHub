"""NF-2026-03132: host validation scratch trees are really removed, and the
janitor collects the abandoned ones.

Ages are injected through the ``now`` argument and ``_scratch_newest_mtime``
rather than ``os.utime`` (the worker sandbox denies timestamp mutation).  The
read-only tests use real ``os.chmod``: that is the exact scenario under test,
so a sandbox that denies ``chmod`` leaves them to the canonical validation.
"""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

import pytest

from aiworkhub import (
    dependency_trees,
    host_validation_stage,
    runtime_temp,
    terminal_log_retention,
    worker_workspace,
)

_REQUEST = "req-live-1"


def _future(hours: float = 48.0) -> float:
    return time.time() + hours * 3600.0


def _temp(repo: Path) -> Path:
    path = repo / ".aiworkhub" / "temp"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _scratch(repo: Path, name: str) -> Path:
    path = _temp(repo) / name
    (path / "0" / "b").mkdir(parents=True)
    (path / "0" / "b" / "obj").write_text("12345")
    return path


def _mark_running(repo: Path, request_id: str, text: str | None = None) -> Path:
    directory = host_validation_stage.stage_dir(repo, request_id)
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / host_validation_stage.RUNNING_FILE
    marker.write_text(text if text is not None else json.dumps({"pid": os.getpid()}))
    return marker


def _gc(repo: Path, now: float | None = None) -> tuple[int, int, list[str]]:
    return terminal_log_retention._dead_owner_temp_gc(repo, now=_future() if now is None else now)


@pytest.fixture(autouse=True)
def _no_temp_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(runtime_temp.TEMP_ROOT_ENV, raising=False)


def _lock(directory: Path) -> Path:
    """A tree ``rmtree(ignore_errors=True)`` cannot remove; returns the file inside."""
    nested = directory / ".git" / "objects" / "ab"
    nested.mkdir(parents=True)
    leaf = nested / "cdef"
    leaf.write_text("object")
    if os.name == "nt":
        os.chmod(leaf, stat.S_IREAD)
    else:
        os.chmod(nested, 0o555)
    return leaf


def _unlock(directory: Path) -> None:
    for parent, dirnames, filenames in os.walk(directory):
        for name in (*dirnames, *filenames):
            try:
                os.chmod(Path(parent) / name, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            except OSError:
                pass


_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


@pytest.mark.skipif(_ROOT, reason="root ignores directory permissions")
def test_read_only_scratch_tree_is_removed(tmp_path: Path) -> None:
    tree = tmp_path / "scratch"
    _lock(tree)
    try:
        dependency_trees.rmtree_after_unlink(tree)
    finally:
        if tree.exists():
            _unlock(tree)
    assert not tree.exists()


@pytest.mark.skipif(_ROOT, reason="root ignores directory permissions")
def test_rmtree_after_unlink_never_raises_on_what_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "scratch"
    leaf = _lock(tree)
    monkeypatch.setattr(runtime_temp, "_make_writable", lambda target: None)
    try:
        dependency_trees.rmtree_after_unlink(tree)
        assert leaf.exists()
    finally:
        _unlock(tree)


def test_unremovable_dependency_link_keeps_the_tree_and_the_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "file.txt").write_text("keep")

    def refuse(_path: object) -> int:
        raise PermissionError("held")

    monkeypatch.setattr(dependency_trees, "unlink", refuse)
    dependency_trees.rmtree_after_unlink(tree)

    assert (tree / "file.txt").read_text() == "keep"


def test_janitor_removes_an_abandoned_scratch_root(tmp_path: Path) -> None:
    repo = tmp_path.resolve()
    old = _scratch(repo, "a1b2c")

    count, released, failures = _gc(repo)

    assert (count, released, failures) == (1, 5, [])
    assert not old.exists()


def test_janitor_keeps_the_scratch_root_of_a_running_request(tmp_path: Path) -> None:
    repo = tmp_path.resolve()
    name = host_validation_stage.neutral_scratch_root(repo, _REQUEST).name
    live = _scratch(repo, name)
    _mark_running(repo, _REQUEST)

    assert _gc(repo) == (0, 0, [])
    assert live.exists()


def test_janitor_keeps_a_scratch_root_younger_than_24_hours(tmp_path: Path) -> None:
    repo = tmp_path.resolve()
    young = _scratch(repo, "a1b2c")

    assert _gc(repo, now=time.time() + 23 * 3600.0) == (0, 0, [])
    assert young.exists()


@pytest.mark.parametrize("name", ["a1b2", "a1b2c3", "A1B2C", "a1-2c"])
def test_janitor_keeps_a_name_that_is_not_five_base36_characters(
    tmp_path: Path, name: str
) -> None:
    repo = tmp_path.resolve()
    other = _scratch(repo, name)

    assert _gc(repo) == (0, 0, [])
    assert other.exists()


@pytest.mark.parametrize("kind", ["junction", "symlink"])
def test_janitor_keeps_a_link_with_a_matching_name(tmp_path: Path, kind: str) -> None:
    repo = tmp_path.resolve()
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    (outside / "sub" / "data").write_text("keep")
    link = _temp(repo) / "a1b2c"
    if kind == "junction":
        if os.name != "nt":
            pytest.skip("junctions are a Windows-only reparse point")
        import _winapi

        _winapi.CreateJunction(str(outside), str(link))
    else:
        try:
            os.symlink(outside, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks are not available")

    assert _gc(repo) == (0, 0, [])
    assert (outside / "sub" / "data").read_text() == "keep"
    assert os.path.lexists(link)


def test_janitor_collects_nothing_when_the_state_root_cannot_be_listed(tmp_path: Path) -> None:
    repo = tmp_path.resolve()
    old = _scratch(repo, "a1b2c")
    state_root = host_validation_stage.stage_state_root(repo)
    state_root.parent.mkdir(parents=True)
    state_root.write_text("not a directory")

    assert _gc(repo) == (0, 0, [])
    assert old.exists()


def test_janitor_collects_nothing_when_a_marker_is_unreadable(tmp_path: Path) -> None:
    repo = tmp_path.resolve()
    old = _scratch(repo, "a1b2c")
    _mark_running(repo, "req-other", text="{ not json")

    assert _gc(repo) == (0, 0, [])
    assert old.exists()


def test_janitor_removes_at_most_forty_directories_oldest_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path.resolve()
    paths = [_scratch(repo, f"a{index:04d}") for index in range(41)]
    monkeypatch.setattr(
        host_validation_stage,
        "_scratch_newest_mtime",
        lambda path: 1000.0 + int(path.name[1:]),
    )

    count, _released, failures = _gc(repo)

    assert (count, failures) == (40, [])
    assert [path.exists() for path in paths] == [False] * 40 + [True]


def test_janitor_removal_failure_is_reported_and_does_not_stop_the_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path.resolve()
    failing = _scratch(repo, "a0001")
    other = _scratch(repo, "a0002")
    monkeypatch.setattr(
        host_validation_stage,
        "_scratch_newest_mtime",
        lambda path: 1000.0 + int(path.name[1:]),
    )

    def remove(path: Path) -> None:
        if path.name == failing.name:
            raise OSError("locked")
        for child in sorted(path.rglob("*"), reverse=True):
            if child.is_dir():
                child.rmdir()
            else:
                child.unlink()
        path.rmdir()

    monkeypatch.setattr(worker_workspace, "_rmtree_workspace_owned", remove)

    count, released, failures = _gc(repo)

    assert (count, released) == (1, 5)
    assert len(failures) == 1 and failing.name in failures[0]
    assert failing.exists() and not other.exists()
