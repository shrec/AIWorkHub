"""NF-2026-02928: the host job runner starts below normal priority.

Popen is stubbed, so no real process at a changed priority is needed; each platform
branch is selected by stubbing the validation_stall platform probe, and the existing
validation_stall helpers are the only priority code exercised.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import host_job, platform_io, validation_stall

WINDOWS_LAUNCH = {"creationflags": 0x08000000 | 0x00000200}
POSIX_LAUNCH = {"start_new_session": True}
FAKE_PID = 424242


class _FakePopen:
    calls: list[dict[str, Any]] = []

    def __init__(self, argv: Any, **kwargs: Any) -> None:
        self.pid = FAKE_PID
        type(self).calls.append(dict(kwargs))


@pytest.fixture
def spawn_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path, list[int]]:
    _FakePopen.calls = []
    monkeypatch.setattr(host_job.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(host_job, "_start_ticks", lambda pid: 1)
    lowered: list[int] = []
    monkeypatch.setattr(validation_stall, "lower_background_priority", lowered.append)
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    return tmp_path, job_dir / "record.json", lowered


def _platform(monkeypatch: pytest.MonkeyPatch, *, windows: bool) -> None:
    monkeypatch.setattr(validation_stall, "platform_io", SimpleNamespace(is_windows=lambda: windows))
    launch = WINDOWS_LAUNCH if windows else POSIX_LAUNCH
    monkeypatch.setattr(platform_io, "background_process_launch_kwargs", lambda *a, **k: dict(launch))


def test_windows_creationflags_add_below_normal_to_existing_flags(
    monkeypatch: pytest.MonkeyPatch, spawn_env: tuple[Path, Path, list[int]]
) -> None:
    root, path, lowered = spawn_env
    _platform(monkeypatch, windows=True)

    assert host_job._spawn(root, path) == FAKE_PID

    flags = _FakePopen.calls[0]["creationflags"]
    assert flags & validation_stall.BELOW_NORMAL_PRIORITY_CLASS
    assert flags & WINDOWS_LAUNCH["creationflags"] == WINDOWS_LAUNCH["creationflags"]
    assert "start_new_session" not in _FakePopen.calls[0]
    # The Windows class is set at creation; the POSIX helper is called too (a no-op there).
    assert lowered == [FAKE_PID]


def test_posix_lowers_priority_of_spawned_pid_without_creationflags(
    monkeypatch: pytest.MonkeyPatch, spawn_env: tuple[Path, Path, list[int]]
) -> None:
    root, path, lowered = spawn_env
    _platform(monkeypatch, windows=False)

    assert host_job._spawn(root, path) == FAKE_PID

    assert "creationflags" not in _FakePopen.calls[0]
    assert _FakePopen.calls[0]["start_new_session"] is True
    assert lowered == [FAKE_PID]


def test_posix_priority_failure_never_fails_the_job_start(
    monkeypatch: pytest.MonkeyPatch, spawn_env: tuple[Path, Path, list[int]]
) -> None:
    root, path, _ = spawn_env
    _platform(monkeypatch, windows=False)

    def _boom(pid: int) -> None:
        raise OSError("no permission")

    monkeypatch.setattr(validation_stall, "lower_background_priority", _boom)

    assert host_job._spawn(root, path) == FAKE_PID
    assert path.with_name(host_job.LAUNCHER_FILE).is_file()


def test_platform_launch_kwargs_helper_stays_priority_free() -> None:
    if platform_io.is_windows():  # the Windows branch needs subprocess.STARTUPINFO
        windows = platform_io.background_process_launch_kwargs("nt")
        assert not int(windows.get("creationflags") or 0) & validation_stall.BELOW_NORMAL_PRIORITY_CLASS
    assert "creationflags" not in platform_io.background_process_launch_kwargs("posix")
