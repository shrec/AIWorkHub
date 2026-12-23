"""NF-2026-02675: the tool guard refuses kill-by-name-pattern shell commands.

A seat that runs ``pkill``, ``killall``, ``taskkill /IM`` or ``Stop-Process
-Name`` can take down processes it did not start. The guard denies each form
(rule R9) with a hint to stop only its own process by pid or task id, and still
allows the by-pid forms and a mere mention of these words in an argument.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(_SRC))

from aiworkhub import tool_guard_hook  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_SOURCE = _SRC / "aiworkhub" / "tool_guard_hook.py"
HOOK_COPY = REPO_ROOT / ".claude" / "hooks" / "aiworkhub_tool_guard.py"

REFUSED = [
    ("Bash", "pkill node"),
    ("Bash", "pkill -f aiworkhub"),
    ("Bash", "killall -9 python"),
    ("Bash", "sudo pkill -f worker"),
    ("Bash", "timeout 5 pkill node"),
    ("Bash", "echo done && pkill node"),
    ("Bash", "sleep 1; killall node"),
    ("Bash", "echo node | pkill -f foo"),
    ("Bash", "bash -c 'pkill node'"),
    ("Bash", "taskkill /F /IM node.exe"),
    ("Bash", "taskkill -IM node.exe"),
    ("Bash", "taskkill //IM node.exe //F"),
    ("Bash", "TASKKILL /im node.exe"),
    ("Bash", 'taskkill /FI "IMAGENAME eq node.exe"'),
    ("Bash", "cmd /c taskkill /IM node.exe"),
    ("Bash", 'powershell -Command "Stop-Process -Name node"'),
    ("PowerShell", "Stop-Process -Name node"),
    ("PowerShell", "Stop-Process -Name node -Force"),
    ("PowerShell", "stop-process -name:node"),
    ("PowerShell", "spps -n node"),
    ("PowerShell", "kill -Name node"),
    ("PowerShell", "Get-Process -Name node | Stop-Process"),
    ("PowerShell", "Get-Process node | Stop-Process -Force"),
    ("PowerShell", "gps node | Select-Object -First 1 | Stop-Process"),
    ("PowerShell", "echo go; Get-Process -Name node | spps"),
    ("PowerShell", "taskkill /F /IM node.exe"),
    ("Bash", 'taskkill /F /FI "PID ne 0"'),
    ("PowerShell", "Stop-Process -InputObject (Get-Process -Name node)"),
    ("PowerShell", "spps -InputObject (gps node) -Force"),
]

ALLOWED = [
    ("Bash", "kill 1234"),
    ("Bash", "kill -9 1234"),
    ("Bash", "echo pkill node"),
    ("Bash", "echo taskkill /IM node.exe"),
    ("Bash", 'git commit -m "never pkill node"'),
    ("Bash", "taskkill /PID 1234 /F"),
    ("Bash", "taskkill /F /PID 1234"),
    ("Bash", 'taskkill /FI "PID eq 1234"'),
    ("PowerShell", "Stop-Process -Id 1234"),
    ("PowerShell", "Stop-Process -Id 1234 -Force"),
    ("PowerShell", "spps 1234"),
    ("PowerShell", "kill 1234"),
    ("PowerShell", "Get-Process -Id 1234 | Stop-Process"),
    ("PowerShell", "Get-Process -Name node"),
    ("PowerShell", "Get-Process node | Select-Object Id"),
    ("PowerShell", "Get-Process -Name node; Stop-Process -Id 1234"),
    ("PowerShell", "Write-Output 'Stop-Process -Name node'"),
    ("PowerShell", "taskkill /PID 1234 /F"),
    ("PowerShell", "Get-Process -Id 1234 -ErrorAction SilentlyContinue | Stop-Process"),
    ("PowerShell", "Stop-Process -Id 1234 -EA SilentlyContinue"),
    ("PowerShell", "Stop-Process -InputObject (Get-Process -Id 1234)"),
]


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    (tmp_path / ".aiworkhub").mkdir()
    return tmp_path


@pytest.mark.parametrize(("tool", "command"), REFUSED)
def test_pattern_kill_is_denied_with_the_by_pid_alternative(
    root: Path, tool: str, command: str
) -> None:
    verdict = tool_guard_hook.decide(tool, {"command": command}, root)

    assert verdict is not None, command
    rule, reason = verdict
    assert rule == "R9"
    assert "pid" in reason and "task id" in reason
    assert "Stop-Process -Id" in reason and "taskkill /PID" in reason
    assert len(reason) <= tool_guard_hook.REASON_MAX_CHARS


@pytest.mark.parametrize(("tool", "command"), ALLOWED)
def test_by_pid_and_mentions_still_pass(root: Path, tool: str, command: str) -> None:
    assert tool_guard_hook.decide(tool, {"command": command}, root) is None, command


def test_denial_names_the_matched_form(root: Path) -> None:
    verdict = tool_guard_hook.decide("Bash", {"command": "pkill node"}, root)

    assert verdict is not None and "(pkill)" in verdict[1]


def test_pattern_kill_is_not_relaxed_without_the_mcp_tools() -> None:
    # R9 is not a "use the MCP tool instead" redirect, so it denies regardless.
    assert "R9" not in tool_guard_hook._MCP_REDIRECT_RULES


def test_hook_copy_is_byte_identical() -> None:
    assert HOOK_COPY.read_bytes() == HOOK_SOURCE.read_bytes()
