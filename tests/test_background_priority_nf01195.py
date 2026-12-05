"""NF-2026-01195: CPU-heavy background children start below normal priority.

Release host_tests, worker validation (run_watched) and AppContainer / restricted-token
sandboxed children ran at NORMAL priority and starved the interactive MCP server and the
dashboard reader. Each now starts at BELOW_NORMAL_PRIORITY_CLASS on Windows and with
raised niceness on POSIX (best effort, after spawn, never via preexec_fn). Every test
monkeypatches the platform and the Popen seam, so none starts a real process and all of
them run on any OS.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import validation_stall as vs
from aiworkhub import windows_appcontainer as wac
from aiworkhub import windows_restricted_token as wrt

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release_cut.py"
MODULE_NAME = "aiworkhub_release_cut_nf01195"


@pytest.fixture
def release_cut() -> Any:
    """scripts/release_cut.py, loaded on first use so only its own tests depend on it."""

    loaded = sys.modules.get(MODULE_NAME)
    if loaded is not None:
        return loaded
    spec = importlib.util.spec_from_file_location(MODULE_NAME, SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Its dataclasses resolve their string annotations through sys.modules.
    sys.modules[MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(MODULE_NAME, None)
        raise
    return module

BELOW_NORMAL = 0x00004000
CREATE_NEW_PROCESS_GROUP = 0x00000200
CHILD_PID = 4242


class _Spawned(Exception):
    """Raised by a fake seam once it has seen what it needs: no process runs."""


def _platform(monkeypatch: pytest.MonkeyPatch, *, windows: bool) -> None:
    monkeypatch.setattr(vs.platform_io, "is_windows", lambda: windows)


def _fake_priority(monkeypatch: pytest.MonkeyPatch, *, niceness: int) -> list[tuple[int, int, int]]:
    calls: list[tuple[int, int, int]] = []
    monkeypatch.setattr(vs.os, "PRIO_PROCESS", 0, raising=False)
    monkeypatch.setattr(vs.os, "getpriority", lambda which, pid: niceness, raising=False)
    monkeypatch.setattr(
        vs.os,
        "setpriority",
        lambda which, pid, value: calls.append((which, pid, value)),
        raising=False,
    )
    return calls


class _FakePopen:
    """A context-manager Popen double that records its arguments and spawns nothing."""

    seen: list[dict[str, Any]] = []

    def __init__(self, argv: Any, **kwargs: Any) -> None:
        self.pid = CHILD_PID
        type(self).seen.append(dict(kwargs))

    def __enter__(self) -> _FakePopen:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def test_shared_constant_has_one_owner():
    assert vs.BELOW_NORMAL_PRIORITY_CLASS == BELOW_NORMAL
    assert wac.BELOW_NORMAL_PRIORITY_CLASS is vs.BELOW_NORMAL_PRIORITY_CLASS
    assert wrt.BELOW_NORMAL_PRIORITY_CLASS is vs.BELOW_NORMAL_PRIORITY_CLASS


def test_background_creationflags_per_platform(monkeypatch):
    _platform(monkeypatch, windows=True)
    assert vs.background_creationflags() == BELOW_NORMAL
    _platform(monkeypatch, windows=False)
    assert vs.background_creationflags() == 0


@pytest.mark.parametrize("windows", [True, False], ids=["windows", "posix"])
def test_run_watched_starts_child_below_normal(monkeypatch, windows):
    captured: dict[str, Any] = {}

    def fake_run_popen(argv, popen_kwargs, timeout, encoding, errors):
        captured.update(popen_kwargs)
        return subprocess.CompletedProcess(argv, 0, "", "")

    _platform(monkeypatch, windows=windows)
    monkeypatch.setattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", CREATE_NEW_PROCESS_GROUP, raising=False
    )
    monkeypatch.setattr(vs, "_run_popen", fake_run_popen)

    result = vs.run_watched(["python", "-c", "pass"], timeout=5)

    assert result.returncode == 0
    assert "preexec_fn" not in captured
    if windows:
        flags = captured["creationflags"]
        assert flags & BELOW_NORMAL
        # The process group is kept exactly as before.
        assert flags & CREATE_NEW_PROCESS_GROUP
        assert "start_new_session" not in captured
    else:
        assert captured["start_new_session"] is True
        assert "creationflags" not in captured


def test_run_popen_lowers_the_child_after_spawn(monkeypatch):
    seen: list[int] = []

    def fake_lower(pid):
        seen.append(pid)
        raise _Spawned

    _FakePopen.seen = []
    monkeypatch.setattr(vs.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(vs, "lower_background_priority", fake_lower)

    with pytest.raises(_Spawned):
        vs._run_popen(["python"], {}, 5.0, "utf-8", "replace")

    assert seen == [CHILD_PID]


def test_posix_niceness_raised_for_the_child_pid(monkeypatch):
    _platform(monkeypatch, windows=False)
    calls = _fake_priority(monkeypatch, niceness=2)

    vs.lower_background_priority(CHILD_PID)

    assert calls == [(0, CHILD_PID, 2 + vs.BACKGROUND_NICE_INCREMENT)]


def test_posix_niceness_capped_at_maximum(monkeypatch):
    _platform(monkeypatch, windows=False)
    calls = _fake_priority(monkeypatch, niceness=15)

    vs.lower_background_priority(CHILD_PID)

    assert calls == [(0, CHILD_PID, 19)]


def test_posix_niceness_swallows_oserror(monkeypatch):
    _platform(monkeypatch, windows=False)
    _fake_priority(monkeypatch, niceness=0)

    def denied(which, pid, value):
        raise PermissionError("not permitted")

    monkeypatch.setattr(vs.os, "setpriority", denied, raising=False)

    vs.lower_background_priority(CHILD_PID)  # best effort: never raises


def test_niceness_never_touches_this_process_or_windows(monkeypatch):
    _platform(monkeypatch, windows=False)
    calls = _fake_priority(monkeypatch, niceness=0)

    vs.lower_background_priority(0)
    vs.lower_background_priority(vs.os.getpid())
    vs.lower_background_priority(None)
    assert calls == []

    _platform(monkeypatch, windows=True)
    vs.lower_background_priority(CHILD_PID)
    assert calls == []


def _run_release_watched(release_cut: Any, tmp_path: Path) -> None:
    release_cut._run_watched(
        ["python", "-m", "pytest"],
        cwd=tmp_path,
        env=None,
        timeout=5.0,
        wsl=False,
        basetemp="b",
    )


def test_release_cut_run_watched_windows_flag(monkeypatch, tmp_path, release_cut):
    def fake_popen(argv, **kwargs):
        _FakePopen.seen.append(dict(kwargs))
        raise _Spawned

    _FakePopen.seen = []
    _platform(monkeypatch, windows=True)
    monkeypatch.setattr(release_cut.subprocess, "Popen", fake_popen)

    with pytest.raises(_Spawned):
        _run_release_watched(release_cut, tmp_path)

    (kwargs,) = _FakePopen.seen
    assert kwargs["creationflags"] & BELOW_NORMAL
    assert kwargs["start_new_session"] is True
    assert "preexec_fn" not in kwargs


def test_release_cut_run_watched_posix_niceness(monkeypatch, tmp_path, release_cut):
    seen: list[int] = []

    def fake_lower(pid):
        seen.append(pid)
        raise _Spawned

    _FakePopen.seen = []
    _platform(monkeypatch, windows=False)
    monkeypatch.setattr(release_cut.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(vs, "lower_background_priority", fake_lower)

    with pytest.raises(_Spawned):
        _run_release_watched(release_cut, tmp_path)

    (kwargs,) = _FakePopen.seen
    assert kwargs["creationflags"] == 0
    assert kwargs["start_new_session"] is True
    assert "preexec_fn" not in kwargs
    assert seen == [CHILD_PID]


@pytest.mark.parametrize("create_no_window", [True, False])
def test_sandbox_creation_flags_include_below_normal(create_no_window):
    # NF-2026-02464: only the validation lane (agent_shell=False) is below normal.
    validation = SimpleNamespace(
        create_no_window=create_no_window, environment=None, agent_shell=False
    )
    agent = SimpleNamespace(
        create_no_window=create_no_window, environment=None, agent_shell=True
    )

    assert wac._creation_flags(validation) & BELOW_NORMAL
    assert not wac._creation_flags(agent) & BELOW_NORMAL
    assert wrt._creation_flags(validation) & BELOW_NORMAL
