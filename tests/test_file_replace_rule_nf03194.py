"""A file is replaced through ``platform_io.atomic_replace`` (NF-2026-03194).

On Windows ``os.replace`` fails while another process has the target open, so
one reader at the wrong moment failed a whole index refresh.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src" / "aiworkhub"

#: Modules that call ``os.replace`` themselves, and why the retry is wrong there.
EXCEPTIONS = {
    "app_server_mux.py": "the POSIX branch; Windows renames through a directory handle",
    "claude_login_projection.py": "relative to directory descriptors, POSIX only",
    "mcp_call_meter.py": "a log another server holds is rotated by the next call",
    "platform_io.py": "the retry itself",
    "runtime_generation.py": "copied and run as a single file, without the package",
    "source_graph_generation_spare.py": "a held spare falls back to a full copy at once",
    "tool_guard_hook.py": "standalone: imports nothing from the package",
    "windows_build_env.py": "a running program cannot be replaced; the copy in place is used",
    "worker_workspace.py": "probes whether the host can replace a file at all",
    "workspace_cleanup_retry.py": "a held worktree is deleted in place instead",
}


def _replaces(text: str) -> list[int]:
    """Lines of ``os.replace(...)`` and ``path.replace(target)`` calls."""
    if not re.search(r"\bos\.replace\(|\b(?:te?mp\w*|partial|staged|staging|scratch)\.replace\(", text):
        return []
    lines = []
    for node in ast.walk(ast.parse(text)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr != "replace" or not isinstance(node.func.value, ast.Name):
            continue
        # ``str.replace`` always takes two arguments, ``Path.replace`` one.
        if node.func.value.id == "os" or (len(node.args) == 1 and not node.keywords):
            lines.append(node.lineno)
    return lines


def test_only_the_listed_modules_replace_a_file_without_the_retry() -> None:
    found = {
        path.name: lines
        for path in sorted(SOURCE.rglob("*.py"))
        if (lines := _replaces(path.read_text(encoding="utf-8")))
    }

    assert {name: found[name] for name in found if name not in EXCEPTIONS} == {}
    assert sorted(EXCEPTIONS.keys() - found.keys()) == []


def test_both_spellings_are_seen_and_a_string_replace_is_not() -> None:
    text = "import os\nos.replace(a, b)\ntmp.replace(target)\ntmp.replace('a', 'b')\n"

    assert _replaces(text) == [2, 3]
