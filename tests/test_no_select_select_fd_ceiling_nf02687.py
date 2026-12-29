"""NF-2026-02687 guard: no ``select.select`` call anywhere in src/aiworkhub.

``select.select`` raises ValueError for fds >= FD_SETSIZE (1024); every
readiness wait must route through ``aiworkhub.fd_readiness.wait_readable``.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "aiworkhub"


def _violations(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    # NF-2026-03371: both forms name ``select`` in the text, so a module without it is not parsed.
    if "select" not in text:
        return []
    tree = ast.parse(text, filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "select"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "select"
        ):
            found.append(f"{path}:{node.lineno}: select.select(...)")
        elif isinstance(node, ast.ImportFrom) and node.module == "select":
            if any(alias.name == "select" for alias in node.names):
                found.append(f"{path}:{node.lineno}: from select import select")
    return found


def test_src_tree_is_present() -> None:
    assert SRC_ROOT.is_dir()
    assert (SRC_ROOT / "fd_readiness.py").is_file()


def test_no_select_select_call_in_src() -> None:
    offenders: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        offenders.extend(_violations(path))
    assert not offenders, (
        "select.select has an FD_SETSIZE (1024) ceiling; use "
        "aiworkhub.fd_readiness.wait_readable instead:\n" + "\n".join(offenders)
    )


def test_planted_select_call_is_found(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text("import select\nselect.select([], [], [], 0)\n", encoding="utf-8")
    assert _violations(planted) == [f"{planted}:2: select.select(...)"]
