"""Command heads and toolchain-root grant records for AppContainer launches.

:func:`command_heads` names what a launch argv actually runs: ``argv[0]`` plus
the command a launcher in front of it runs -- ``cmd.exe /c <head>`` and the
validation lane's ``python -c <trampoline> <head> ...`` (worker_workspace
``_APPCONTAINER_TEMP_TRAMPOLINE``).  :mod:`windows_appcontainer` refuses
bash/sh/wsl heads (NF-2026-01079) and flutter/dart heads (NF-2026-03067:
Dart's path canonicalisation is denied in any AppContainer, so such a row
belongs in the card's ``host_commands``) by these heads, before anything is
spawned.  No flutter/dart SDK grant or environment is planned any more.

:class:`ToolchainRoot` / :class:`ToolchainGrant` record the native C/C++
toolchain roots ``windows_appcontainer._native_toolchain_plan`` grants
read/execute (NF-2026-02670); a root that cannot be granted is refused by
:func:`windows_appcontainer.launch_appcontainer` with this module's
:func:`grant_failure_detail`, naming the root and the cause.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PureWindowsPath

try:
    from .windows_appcontainer import ContainerGrant, is_python_executable
except ImportError:  # direct-script entrypoint, like windows_appcontainer's own
    from windows_appcontainer import (  # type: ignore[no-redef]
        ContainerGrant,
        is_python_executable,
    )

# The command-head stems windows_appcontainer.flutter_dart_head refuses.
TOOLCHAIN_HEAD_STEMS = frozenset({"flutter", "dart"})
MAX_SHELL_SWITCH_SCAN = 3
_SHELL_RUN_SWITCHES = frozenset({"/c", "/k"})


@dataclass(frozen=True)
class ToolchainRoot:
    """One toolchain install root a command head resolved into."""

    kind: str  # "native_toolchain"
    root: str
    launcher: str

    def describe(self) -> str:
        return f"{self.kind} toolchain root {self.root!r} (launcher {self.launcher!r})"


@dataclass(frozen=True)
class ToolchainGrant:
    toolchain: ToolchainRoot
    grant: ContainerGrant


def _first_token(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith('""'):
        # cmd /s /c outer quotes: ""C:\x\flutter.bat" analyze" -> drop the outer one.
        stripped = stripped[1:]
    if stripped.startswith('"'):
        end = stripped.find('"', 1)
        return stripped[1:end] if end > 0 else stripped[1:]
    return stripped.split()[0] if stripped else ""


def command_heads(argv: Sequence[str]) -> list[str]:
    """``argv[0]`` and the command a ``cmd.exe /c`` or ``python -c`` launcher runs."""
    if not argv:
        return []
    first = str(argv[0])
    heads = [first]
    if PureWindowsPath(first).stem.casefold() == "cmd":
        for index in range(1, min(len(argv) - 1, 1 + MAX_SHELL_SWITCH_SCAN)):
            if str(argv[index]).casefold() in _SHELL_RUN_SWITCHES:
                heads.append(_first_token(str(argv[index + 1])))
                break
    elif is_python_executable(first) and len(argv) > 3 and argv[1] == "-c":
        # A trampoline may itself run cmd.exe /c <tool>: resolve that layer too.
        heads.extend(command_heads([str(arg) for arg in argv[3:]]))
    return [head for head in heads if head]


def grant_failure_detail(toolchain: ToolchainRoot, cause: object) -> str:
    """The refusal text for a toolchain root the container could not be granted."""
    return (
        f"toolchain_grant_failed: {toolchain.describe()} could not be granted "
        f"read_execute for the AppContainer: {cause}"
    )
