"""NF-2026-03331: the exec probe names its real failure and retries a passing one."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from aiworkhub import exec_probe, validation_runner, worker_workspace


class _Ws:
    request_id = "nf03331"
    home = Path("unauthenticated")  # read on Windows when no scratch root is set in the environment


def _roots(monkeypatch: pytest.MonkeyPatch, *roots: Path) -> None:
    monkeypatch.setattr(worker_workspace, "_exec_scratch_candidate_roots", lambda: roots)
    monkeypatch.setattr(worker_workspace, "_probe_metadata_capable_dir", lambda _d: True)


def test_probe_passes_in_a_normal_directory(tmp_path: Path) -> None:
    assert exec_probe.probe_exec_dir(tmp_path, 30) == ""
    assert list(tmp_path.iterdir()) == []


def test_not_a_directory_and_symlink_are_named(tmp_path: Path) -> None:
    plain = tmp_path / "file"
    plain.write_bytes(b"x")
    assert exec_probe.probe_exec_dir(plain, 1) == "not_a_directory"
    assert exec_probe.probe_exec_dir(tmp_path / "missing", 1) == "not_a_directory"
    link = tmp_path / "link"
    try:
        link.symlink_to(tmp_path, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not creatable here")
    assert exec_probe.probe_exec_dir(link, 1) == "symlink"


def test_timeout_is_named_and_leaves_no_probe_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _slow(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(exec_probe.subprocess, "run", _slow)
    assert exec_probe.probe_exec_dir(tmp_path, 5) == "timeout:5s"
    assert list(tmp_path.iterdir()) == []


def test_spawn_failure_and_exit_code_are_named(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _denied(argv, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(exec_probe.subprocess, "run", _denied)
    assert exec_probe.probe_exec_dir(tmp_path, 5) == "spawn_failed:13"
    monkeypatch.setattr(
        exec_probe.subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 3),
    )
    assert exec_probe.probe_exec_dir(tmp_path, 5) == "exit_code:3"
    assert list(tmp_path.iterdir()) == []


def test_create_failure_is_named(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def _full(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(exec_probe.os, "open", _full)
    assert exec_probe.probe_exec_dir(tmp_path, 5) == "create_failed:28"


def test_unlink_permission_error_is_not_a_probe_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _held(self, missing_ok=False):
        raise PermissionError(13, "held by a scanner")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "unlink", _held)
        assert exec_probe.probe_exec_dir(tmp_path, 30) == ""
    for leftover in tmp_path.iterdir():
        leftover.unlink()


def test_first_failure_that_passes_the_second_try_gives_a_scratch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _roots(monkeypatch, root)
    seen: list[float] = []
    monkeypatch.setattr(
        exec_probe,
        "probe_exec_dir",
        lambda d, t: seen.append(t) or ("timeout:5s" if t == 5 else ""),
    )
    scratch = worker_workspace.provision_validation_exec_scratch(_Ws())
    try:
        assert scratch.is_dir() and scratch.parent == root.resolve()
        assert seen == [5, 30]
    finally:
        worker_workspace.cleanup_validation_exec_scratch(scratch)


def test_both_failures_name_the_cause_and_leave_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _roots(monkeypatch, root)
    monkeypatch.setattr(exec_probe, "probe_exec_dir", lambda _d, t: f"timeout:{t:g}s")
    with pytest.raises(worker_workspace.WorkspaceError) as exc:
        worker_workspace.provision_validation_exec_scratch(_Ws())
    assert f"{root}:noexec:timeout:30s" in str(exc.value)
    assert list(root.iterdir()) == []
    assert exec_probe._causes == {}


def test_real_probe_failure_without_stubs_names_a_cause(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _roots(monkeypatch, root)

    def _denied(argv, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(exec_probe.subprocess, "run", _denied)
    with pytest.raises(worker_workspace.WorkspaceError) as exc:
        worker_workspace.provision_validation_exec_scratch(_Ws())
    assert f"{root}:noexec:spawn_failed:13" in str(exc.value)
    assert list(root.iterdir()) == []


@pytest.mark.parametrize(
    "cause",
    ["spawn_failed:13", "spawn_failed:5 permission denied", "create_failed:1", "timeout:30s"],
)
def test_noexec_row_is_never_a_refused_chmod(cause: str) -> None:
    detail = f"validation_exec_scratch_unavailable:/r:noexec:{cause}"
    assert validation_runner.exec_scratch_denied_restriction(detail) is None
    mixed = f"{detail};/s:no_metadata"
    assert validation_runner.exec_scratch_denied_restriction(mixed) is None


def test_exec_probe_keeps_payload_and_binary_flag() -> None:
    assert exec_probe.EXEC_PROBE_SCRIPT == b"#!/bin/sh\nexit 0\n"
    assert worker_workspace._EXEC_PROBE_SCRIPT is exec_probe.EXEC_PROBE_SCRIPT
    assert os.name  # module imports cleanly on every platform
