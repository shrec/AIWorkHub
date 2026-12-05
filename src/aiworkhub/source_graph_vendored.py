"""Vendored-path classification for ranked Source Graph lookups (NF-2026-02482).

A path is *vendored* when the repository says so: the root ``.gitattributes``
marks it ``linguist-vendored``, it lies under a submodule path from the root
``.gitmodules``, or one of its directories is a conventional vendoring name
(:data:`aiworkhub.source_graph.VENDORED_DIR_NAMES`, the single owner of that
vocabulary).  Classification only ever *ranks*: a vendored hit sorts after a
first-party hit of equal score and is never removed.

The classifier is built once per repository root and cached (bounded LRU,
revalidated by the stat of the two attribute files), so a query pays for it
once and each candidate row costs one memoised lookup.  Only the root
``.gitattributes``/``.gitmodules`` are read; an unreadable one contributes no
rules, which can only leave a path ranked as first-party -- it never hides one.
"""

from __future__ import annotations

import re
import sqlite3
import threading
from collections import OrderedDict
from pathlib import Path

from . import source_graph as sg

VENDORED_ATTRIBUTE = "linguist-vendored"
VENDORED_SQL_FUNCTION = "aiworkhub_vendored"
# bm25 points a vendored hit gives up (see ``bm25_penalty_sql``).
VENDORED_BM25_PENALTY = 1.0
_ATTRIBUTES_FILE = ".gitattributes"
_MODULES_FILE = ".gitmodules"
_MAX_CACHE_ENTRIES = 16
_MEMO_LIMIT = 65536
_SUBMODULE_PATH = re.compile(r"^\s*path\s*=\s*(.+?)\s*$")


def _normalize(path: str) -> str:
    rel = str(path).replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel.strip("/")


def _glob_to_regex(pattern: str) -> re.Pattern[str] | None:
    """Compile a gitattributes pattern to a regex over a repo-relative path.

    A pattern containing ``/`` is anchored at the root, otherwise it matches at
    any depth; a match on a directory covers everything beneath it.
    """

    anchored = pattern.startswith("/")
    pattern = pattern.lstrip("/")
    pattern = pattern.rstrip("/")
    if not pattern:
        return None
    anchored = anchored or "/" in pattern
    out: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
            continue
        if pattern.startswith("**", index):
            out.append(".*")
            index += 2
            continue
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(char))
        index += 1
    prefix = "" if anchored else "(?:.*/)?"
    return re.compile(f"^{prefix}{''.join(out)}(?:/.*)?$")


def _attribute_verdict(attributes: list[str]) -> bool | None:
    """``True``/``False`` when the attribute list sets/unsets linguist-vendored."""

    verdict: bool | None = None
    for token in attributes:
        if token == VENDORED_ATTRIBUTE or token == f"{VENDORED_ATTRIBUTE}=true":
            verdict = True
        elif token in (f"-{VENDORED_ATTRIBUTE}", f"!{VENDORED_ATTRIBUTE}",
                       f"{VENDORED_ATTRIBUTE}=false"):
            verdict = False
    return verdict


def parse_attribute_rules(text: str) -> list[tuple[re.Pattern[str], bool]]:
    """Ordered ``(pattern, vendored)`` rules for the lines that touch the attribute."""

    rules: list[tuple[re.Pattern[str], bool]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        pattern, *attributes = line.split()
        verdict = _attribute_verdict(attributes)
        compiled = _glob_to_regex(pattern) if verdict is not None else None
        if compiled is not None and verdict is not None:
            rules.append((compiled, verdict))
    return rules


def parse_submodule_paths(text: str) -> tuple[str, ...]:
    """Submodule worktree paths declared by a ``.gitmodules`` file."""

    paths = []
    for line in text.splitlines():
        match = _SUBMODULE_PATH.match(line)
        if match is not None and _normalize(match.group(1)):
            paths.append(_normalize(match.group(1)))
    return tuple(paths)


class VendoredPaths:
    """Immutable classifier; :meth:`is_vendored` memoises per path."""

    __slots__ = ("_rules", "_submodules", "_memo")

    def __init__(
        self,
        rules: list[tuple[re.Pattern[str], bool]] | None = None,
        submodules: tuple[str, ...] = (),
    ) -> None:
        self._rules = tuple(rules or ())
        self._submodules = submodules
        self._memo: dict[str, bool] = {}

    def is_vendored(self, relative_path: str) -> bool:
        rel = _normalize(relative_path)
        cached = self._memo.get(rel)
        if cached is None:
            cached = self._classify(rel)
            if len(self._memo) < _MEMO_LIMIT:
                self._memo[rel] = cached
        return cached

    def _classify(self, rel: str) -> bool:
        verdict: bool | None = None
        for pattern, flag in self._rules:  # last matching rule wins, as in git
            if pattern.match(rel):
                verdict = flag
        if verdict is not None:
            return verdict
        if any(rel == sub or rel.startswith(f"{sub}/") for sub in self._submodules):
            return True
        return sg._is_vendored_path(rel)


_CACHE: OrderedDict[str, tuple[tuple[tuple[int, int] | None, ...], VendoredPaths]] = (
    OrderedDict()
)
_CACHE_LOCK = threading.Lock()


def _stamp(root: Path) -> tuple[tuple[int, int] | None, ...]:
    stamp: list[tuple[int, int] | None] = []
    for name in (_ATTRIBUTES_FILE, _MODULES_FILE):
        try:
            info = (root / name).stat()
        except OSError:
            stamp.append(None)
        else:
            stamp.append((info.st_mtime_ns, info.st_size))
    return tuple(stamp)


def _read(root: Path, name: str) -> str:
    try:
        return (root / name).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def vendored_paths(repo_root: Path | str) -> VendoredPaths:
    """The classifier for ``repo_root``, cached until an attribute file changes."""

    root = Path(repo_root)
    key = str(root.resolve())
    stamp = _stamp(root)
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is not None and entry[0] == stamp:
            _CACHE.move_to_end(key)
            return entry[1]
    built = VendoredPaths(
        parse_attribute_rules(_read(root, _ATTRIBUTES_FILE)),
        parse_submodule_paths(_read(root, _MODULES_FILE)),
    )
    with _CACHE_LOCK:
        _CACHE[key] = (stamp, built)
        _CACHE.move_to_end(key)
        while len(_CACHE) > _MAX_CACHE_ENTRIES:
            _CACHE.popitem(last=False)
    return built


def register(conn: sqlite3.Connection, paths: VendoredPaths) -> None:
    """Expose ``paths`` to SQL as ``aiworkhub_vendored(file_path)`` on ``conn``."""

    conn.create_function(
        VENDORED_SQL_FUNCTION, 1,
        lambda path: 1 if path and paths.is_vendored(str(path)) else 0,
        deterministic=True,
    )


def order_sql(column: str) -> str:
    """ORDER BY term placing vendored rows after first-party rows of equal rank."""

    return f"CASE WHEN {VENDORED_SQL_FUNCTION}({column}) THEN 1 ELSE 0 END, "


def bm25_penalty_sql(column: str) -> str:
    """``+ <penalty>`` term added to a (negative, lower-is-better) bm25 score.

    Equal-quality matches in different files still differ by a fraction of a
    point (document length follows path length), so an exact-equality tie-break
    would almost never fire; the penalty is the bm25 gap treated as a tie.
    Ranking tiers (exact name, kind) sort before bm25 and are unaffected.
    """

    return (
        f" + CASE WHEN {VENDORED_SQL_FUNCTION}({column}) "
        f"THEN {VENDORED_BM25_PENALTY!r} ELSE 0.0 END"
    )
