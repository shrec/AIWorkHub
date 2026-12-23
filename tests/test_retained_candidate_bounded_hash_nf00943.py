"""NF-2026-00943: the retained terminal candidate is hashed through ONE
bounded no-follow open, never reopened by path with ``read_bytes``.

The retained worktree is worker-writable and the hash runs under the
task-store writer lease, so a swap to a symlink, FIFO, hard link or huge file
must be refused with ``retained_terminal_candidate_bytes_invalid`` without
blocking or reading the whole file.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

from aiworkhub import task_store

_TASK_ID = "BLOCKED_RETAINED_EMPTY_OUTPUTS"
_REQUEST_ID = "a" * 32
_CANDIDATE_TAIL = ("src", "aiworkhub", "task_store.py")


def _recovery_fixtures() -> ModuleType:
    """The owner of the retained-terminal fixture, loaded by exact path."""
    name = "_nf00943_blocked_rework_recovery_fixtures"
    loaded = sys.modules.get(name)
    if loaded is not None:
        return loaded
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).with_name("test_blocked_rework_recovery.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _fixture(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    return _recovery_fixtures()._retained_terminal_failure_fixture(tmp_path)


def _recover(repo: Path) -> tuple[bool, str]:
    return task_store.recover_blocked_rework(
        repo,
        _TASK_ID,
        actor="coordinator",
        feedback_reason="NeedFix: replay retained candidate",
    )


def _is_candidate(path: object) -> bool:
    text = os.fspath(path)  # type: ignore[arg-type]
    return _REQUEST_ID in text and Path(text).parts[-3:] == _CANDIDATE_TAIL


def _assert_still_blocked(repo: Path) -> None:
    card = _recovery_fixtures()._get_card(repo, _TASK_ID)
    assert card["status"] == "blocked"
    assert "rework_predecessor" not in card


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("symlink privilege not held")
        raise
    except NotImplementedError:
        pytest.skip("symlinks unsupported on this platform")


@pytest.fixture
def candidate_io(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Records every os.open and Path.read_bytes of the retained candidate."""
    calls: dict[str, list[str]] = {"os_open": [], "read_bytes": []}
    real_open = os.open
    real_read_bytes = Path.read_bytes

    def counting_open(path, flags, *args, **kwargs):  # type: ignore[no-untyped-def]
        if _is_candidate(path):
            calls["os_open"].append(os.fspath(path))
        return real_open(path, flags, *args, **kwargs)

    def counting_read_bytes(self: Path) -> bytes:
        if _is_candidate(self):
            calls["read_bytes"].append(str(self))
        return real_read_bytes(self)

    monkeypatch.setattr(os, "open", counting_open)
    monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)
    return calls


def test_matching_candidate_is_opened_once_and_never_read_by_path(
    tmp_path: Path, candidate_io: dict[str, list[str]],
) -> None:
    repo, _candidate, hashes = _fixture(tmp_path)
    candidate_io["os_open"].clear()
    candidate_io["read_bytes"].clear()

    assert _recover(repo) == (True, "recovered")

    assert candidate_io["read_bytes"] == []
    assert len(candidate_io["os_open"]) == 1
    card = _recovery_fixtures()._get_card(repo, _TASK_ID)
    assert card["rework_predecessor"]["changed_path_hashes"] == hashes


def test_content_mismatch_still_refuses_with_hash_mismatch(
    tmp_path: Path, candidate_io: dict[str, list[str]],
) -> None:
    repo, candidate, _hashes = _fixture(tmp_path)
    candidate.write_bytes(b"tampered retained candidate\n")
    candidate_io["read_bytes"].clear()

    assert _recover(repo) == (False, "retained_terminal_candidate_hash_mismatch")
    assert candidate_io["read_bytes"] == []
    _assert_still_blocked(repo)


def test_over_cap_candidate_is_refused_unread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    candidate_io: dict[str, list[str]],
) -> None:
    repo, candidate, _hashes = _fixture(tmp_path)
    # The bytes still match the authenticated hash: only the cap refuses.
    assert candidate.stat().st_size > 4
    monkeypatch.setattr(task_store, "REPLAY_CANDIDATE_MAX_BYTES", 4)
    candidate_io["read_bytes"].clear()

    assert _recover(repo) == (False, "retained_terminal_candidate_bytes_invalid")
    assert candidate_io["read_bytes"] == []
    _assert_still_blocked(repo)


def test_hard_linked_candidate_is_refused(tmp_path: Path) -> None:
    repo, candidate, _hashes = _fixture(tmp_path)
    if not hasattr(os, "link"):
        pytest.skip("hard links unsupported on this platform")
    try:
        os.link(candidate, tmp_path / "hard-link-alias")
    except OSError as exc:
        pytest.skip(f"hard link unsupported on this filesystem: {exc}")

    assert _recover(repo) == (False, "retained_terminal_candidate_bytes_invalid")
    _assert_still_blocked(repo)


def test_symlinked_candidate_is_refused(tmp_path: Path) -> None:
    repo, candidate, _hashes = _fixture(tmp_path)
    outside = tmp_path / "outside-candidate"
    outside.write_bytes(candidate.read_bytes())
    candidate.unlink()
    _symlink_or_skip(candidate, outside)

    assert _recover(repo) == (False, "retained_terminal_candidate_bytes_invalid")
    _assert_still_blocked(repo)


def test_symlink_swapped_in_after_the_check_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A swap between the lstat and the open cannot redirect the read."""
    repo, candidate, _hashes = _fixture(tmp_path)
    outside = tmp_path / "outside-candidate"
    outside.write_bytes(candidate.read_bytes())
    probe = tmp_path / "symlink-probe"
    _symlink_or_skip(probe, outside)
    probe.unlink()
    real_open = os.open
    swapped: list[str] = []

    def swapping_open(path, flags, *args, **kwargs):  # type: ignore[no-untyped-def]
        if _is_candidate(path) and not swapped:
            swapped.append(os.fspath(path))
            target = Path(os.fspath(path))
            target.unlink()
            target.symlink_to(outside)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swapping_open)

    assert _recover(repo) == (False, "retained_terminal_candidate_bytes_invalid")
    assert len(swapped) == 1
    _assert_still_blocked(repo)


def test_file_replaced_after_the_check_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Privilege-free swap: same bytes, new inode, between lstat and open.

    The descriptor identity check (not the path) decides, so the replaced
    file is refused even though its bytes still match the sealed hash.
    """
    repo, candidate, _hashes = _fixture(tmp_path)
    real_open = os.open
    swapped: list[str] = []

    def replacing_open(path, flags, *args, **kwargs):  # type: ignore[no-untyped-def]
        if _is_candidate(path) and not swapped:
            swapped.append(os.fspath(path))
            target = Path(os.fspath(path))
            # Created before the replace so both inodes coexist and the
            # filesystem cannot hand the old inode number back.
            replacement = target.with_name("task_store.py.swap")
            replacement.write_bytes(target.read_bytes())
            os.replace(replacement, target)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", replacing_open)

    assert _recover(repo) == (False, "retained_terminal_candidate_bytes_invalid")
    assert len(swapped) == 1
    _assert_still_blocked(repo)


def _fifo_capable() -> bool:
    return callable(getattr(os, "mkfifo", None))


@pytest.mark.skipif(not _fifo_capable(), reason="os.mkfifo unavailable (POSIX only)")
def test_fifo_candidate_is_refused_without_blocking(tmp_path: Path) -> None:
    repo, candidate, _hashes = _fixture(tmp_path)
    candidate.unlink()
    mkfifo: Callable[[Path], None] = os.mkfifo  # type: ignore[attr-defined]
    mkfifo(candidate)

    assert _recover(repo) == (False, "retained_terminal_candidate_bytes_invalid")
    _assert_still_blocked(repo)
