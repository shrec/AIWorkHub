"""NF-2026-01079: bash/sh/wsl command heads are refused in the validation lane.

The Windows AppContainer validation lane keeps the host PATH
(``agent_shell=False``), so ``bash`` resolves to the WSL launcher
(System32\\bash.exe, which cannot reach WSL from a container) or to Git Bash,
which cannot start there (0xC0000142, NF-2026-01043).  Such a command used to
run and fail as if the candidate were wrong; it is now refused by name before
any Win32 call, and task creation warns about it.  Pure argv logic plus the
existing mocked Win32 boundary, so these tests run on every platform.
"""

from __future__ import annotations

import pytest

from aiworkhub.task_templates import validation_command_head_warnings
from aiworkhub.windows_appcontainer import (
    SANDBOX_SHELL_HINT,
    AppContainerError,
    AppContainerReason,
    AppContainerRequest,
    launch_appcontainer,
    sandbox_unavailable_shell_head,
)
from test_windows_appcontainer import FakeWin32Api

_PYTHON = "C:\\Python312\\python.exe"
# worker_workspace._APPCONTAINER_TEMP_TRAMPOLINE: the validation lane's shape.
_TRAMPOLINE = "import subprocess,sys;c=subprocess.call(sys.argv[1:]);sys.exit(c-(c>>31<<32))"


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["bash", "scripts/check.sh"], "bash"),
        (["bash.exe", "-lc", "x"], "bash.exe"),
        (["BASH.EXE"], "BASH.EXE"),
        (["C:\\Windows\\System32\\bash.exe", "-c", "x"], "C:\\Windows\\System32\\bash.exe"),
        (["C:/Program Files/Git/bin/bash.exe", "x"], "C:/Program Files/Git/bin/bash.exe"),
        (["sh", "-c", "x"], "sh"),
        (["wsl.exe", "ls"], "wsl.exe"),
        (["cmd", "/c", "bash", "-lc", "x"], "bash"),
        (["cmd", "/c", "bash -lc x"], "bash"),
        (["C:\\Windows\\System32\\cmd.exe", "/d", "/s", "/c", "bash -lc x"], "bash"),
        ([_PYTHON, "-c", _TRAMPOLINE, "bash", "scripts/check.sh"], "bash"),
        ([_PYTHON, "-c", _TRAMPOLINE, "cmd.exe", "/c", "wsl ls"], "wsl"),
    ],
)
def test_shell_heads_are_named(argv, expected):
    assert sandbox_unavailable_shell_head(argv) == expected


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "diff", "--check"],
        ["python", "-m", "pytest"],
        ["pwsh", "-c", "x"],
        ["powershell.exe", "-c", "x"],
        ["node", "x.js"],
        ["C:\\tools\\bashful.exe"],
        ["cmd", "/c", "git status"],
        [_PYTHON, "-c", _TRAMPOLINE, "git", "diff"],
        [],
    ],
)
def test_other_heads_are_not_named(argv):
    assert sandbox_unavailable_shell_head(argv) is None


def _request(argv, *, agent_shell):
    return AppContainerRequest(
        argv=argv,
        repo_id="repo_57de971f",
        worker_kind="claude_cli",
        stdout_handle=101,
        stderr_handle=102,
        agent_shell=agent_shell,
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["C:\\Windows\\System32\\bash.exe", "scripts/check.sh"],
        [_PYTHON, "-c", _TRAMPOLINE, "bash", "scripts/check.sh"],
    ],
)
def test_validation_lane_refuses_a_shell_head_before_any_win32_call(argv):
    api = FakeWin32Api()
    with pytest.raises(AppContainerError) as caught:
        launch_appcontainer(_request(argv, agent_shell=False), api=api)
    error = caught.value
    assert error.reason is AppContainerReason.SANDBOX_SHELL_UNAVAILABLE
    assert error.reason.value == "sandbox_shell_unavailable"
    assert "bash" in str(error)
    assert SANDBOX_SHELL_HINT in str(error)
    assert api.events == []


def test_agent_lane_is_not_refused_by_the_shell_head_check():
    argv = ["C:\\Windows\\System32\\bash.exe", "scripts/check.sh"]
    api = FakeWin32Api()
    try:
        launch = launch_appcontainer(_request(argv, agent_shell=True), api=api)
    except AppContainerError as exc:
        assert exc.reason is not AppContainerReason.SANDBOX_SHELL_UNAVAILABLE
    else:
        launch.close()
    assert api.events


def test_task_creation_warns_about_a_shell_head():
    assert "windows_sandbox_shell_unavailable:bash" in validation_command_head_warnings(
        "bash scripts/check.sh"
    )
    assert "windows_sandbox_shell_unavailable:wsl" in validation_command_head_warnings(
        "cmd /c wsl ls"
    )
    for warning in validation_command_head_warnings("git diff --check"):
        assert not warning.startswith("windows_sandbox_shell_unavailable:")
