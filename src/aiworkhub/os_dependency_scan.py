"""Per-file OS-dependency counting shared by the boundary ratchet and exit_preflight.

``scripts/check_os_dependency_boundary.py`` (the accept-time ratchet) and
``exit_preflight_lint.os_boundary_findings`` (the worker-side rehearsal) must
count a file identically, so the one definition lives here (NF-2026-02689).
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections import Counter

PATTERNS: dict[str, re.Pattern[str]] = {
    "os_name_eq": re.compile(r"os\.name\s*=="),
    "os_name_ne": re.compile(r"os\.name\s*!="),
    "sys_platform": re.compile(r"sys\.platform"),
    "creationflags": re.compile(r"\bcreationflags\b"),
    "os_killpg": re.compile(r"os\.killpg\b"),
    "def_chmod_fd": re.compile(r"(?m)^\s*def\s+chmod_fd\b"),
    "def_atomic": re.compile(r"(?m)^\s*def\s+_atomic\w*\b"),
    "sqlite_connect": re.compile(r"sqlite3\.connect\s*\("),
}

AST_IMPORT_MODULES = ("fcntl", "msvcrt")
AST_IMPORT_IDENTITIES = tuple(f"import_{module}" for module in AST_IMPORT_MODULES)


def _code_only(source: str, relative: str) -> str:
    """Blank comments and string literals, preserving every offset.

    These patterns are regexes over source text, so a docstring that DESCRIBES
    an OS dependency was counted as one. Measured across src/aiworkhub: 12
    phantom matches in 10 baseline entries, including development_rules.py --
    the file that declares the rule -- recorded as violating it, and this
    script's own vocabulary counted wherever it was quoted.

    A boundary that cannot tell a description of a thing from the thing is not
    measuring the boundary. Offsets are preserved rather than the text deleted
    so line and column numbers stay usable for anything that reports them.
    """

    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError) as exc:
        # Fail closed exactly as the AST scanner does: an unreadable file is
        # never silently scanned raw, which would restore the phantom counts.
        raise ValueError(f"invalid Python syntax in scan input: {relative}: {exc}") from None
    grid = [list(line) for line in source.split("\n")]
    for token in tokens:
        if token.type not in (tokenize.COMMENT, tokenize.STRING):
            continue
        (start_row, start_col), (end_row, end_col) = token.start, token.end
        for row in range(start_row - 1, end_row):
            if row >= len(grid):
                break
            line = grid[row]
            first = start_col if row == start_row - 1 else 0
            last = end_col if row == end_row - 1 else len(line)
            for column in range(first, min(last, len(line))):
                line[column] = " "
    return "\n".join("".join(row) for row in grid)


def _ast_import_counts(source: str, relative: str) -> Counter[str]:
    try:
        tree = ast.parse(source, filename=relative)
    except SyntaxError as exc:
        raise ValueError(
            f"invalid Python syntax in scan input: {relative}:{exc.lineno}:{exc.offset}"
        ) from None
    counts: Counter[str] = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level = alias.name.partition(".")[0]
                if top_level in AST_IMPORT_MODULES:
                    counts[f"import_{top_level}"] += 1
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            top_level = node.module.partition(".")[0]
            if top_level in AST_IMPORT_MODULES:
                counts[f"import_{top_level}"] += 1
    return counts


def file_counts(source: str, relative: str) -> Counter[str]:
    """Identity -> count for one file, exactly as the repository scan counts it.

    AST imports plus regex counts over code only; zero counts are omitted.
    Raises ``ValueError`` on source that does not parse or tokenize.
    """

    counts: Counter[str] = Counter(_ast_import_counts(source, relative))
    code = _code_only(source, relative)
    for identity, regex in PATTERNS.items():
        count = len(regex.findall(code))
        if count:
            counts[identity] = count
    return counts
