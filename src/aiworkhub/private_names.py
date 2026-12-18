"""Private-name guard for the tracked context stores (NF-2026-02512).

Hosted projects are never named in a tracked artifact, and the release cut commits the
tracked stores under ``.aiworkhub/`` (needfix, roadmap, memory, KB, skills, tool
recipes) as they are. This module is the one owner of that rule:

* ``load`` reads the local deny list ``.aiworkhub/local/private_names.json`` (git-ignored
  by ``.aiworkhub/*``), shaped ``{"names": [{"name": ..., "alias": ...}]}`` with
  ``alias`` defaulting to ``DEFAULT_ALIAS``. An absent or empty list is ``None`` and every
  guard is a no-op; a malformed list raises ``private_names_invalid:<detail>`` and never
  echoes the file's content. The parsed list is cached by (mtime, size), bounded.
* ``refusal`` / ``connection_refusal`` are the write guard every store writer calls
  before it writes a row: ``private_name_in_tracked_store:<table>.<column>`` or None.
* ``scan`` is the release preflight's check of every TEXT column of the tracked stores.
* ``scan_diff`` (``python -m aiworkhub.private_names scan --since REF``, NF-2026-02823) is
  its check of what ``REF..HEAD`` adds: the added lines of tracked text files, the paths
  of added files and every commit message in the range, reported by path or commit sha
  and line number. Pre-existing lines are never flagged, so legacy text does not block.
* ``scrub`` (``python -m aiworkhub.private_names scrub [--dry-run]``) replaces every
  listed name with its alias, rebuilds the FTS mirrors instead of editing their shadow
  tables, and reports per ``table.column`` counts only.

Matching is case-insensitive on word boundaries. Nothing here logs, prints or returns a
listed name: refusals and reports name tables, columns and counts only.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import sqlite3
import subprocess
import sys
import threading
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Iterator, Mapping, Sequence

from . import sqlite_readonly

SCHEMA_ID = "aiworkhub.private_names.v1"
LIST_PARTS: tuple[str, ...] = (".aiworkhub", "local", "private_names.json")
LIST_RELATIVE = "/".join(LIST_PARTS)
STORE_ROOT_DIR = ".aiworkhub"
TRACKED_STORE_PATHSPEC = STORE_ROOT_DIR
STORE_SUFFIX = ".sqlite"
DEFAULT_ALIAS = "hosted project"

REFUSAL_PREFIX = "private_name_in_tracked_store"
INVALID_PREFIX = "private_names_invalid"
UNCHECKED_PREFIX = "private_names_unchecked"
TRACKED_UNAVAILABLE_PREFIX = "tracked_stores_unavailable"
STORE_UNREADABLE_PREFIX = "tracked_store_unreadable"
# The scrub's replacement broke a schema constraint; the store itself is readable.
STORE_CONSTRAINT_PREFIX = "tracked_store_constraint_violated"
# A store path that is absolute, climbs with '..', or resolves outside the repository.
STORE_PATH_REFUSED_PREFIX = "tracked_store_path_refused"

MAX_LIST_BYTES = 256 * 1024
MAX_NAMES = 1000
MAX_NAME_CHARS = 200
MAX_ALIAS_CHARS = 200
# How many nested items one guarded value may hold before the guard refuses it unchecked.
MAX_WALK_ITEMS = 200_000
MAX_CACHE_ENTRIES = 16
GIT_TIMEOUT_SECONDS = 60.0
SQLITE_TIMEOUT_SECONDS = 10.0

# The release diff scan (NF-2026-02823): what a release adds to tracked files and commit
# messages. Each hit kind has its own refusal prefix; none of them carries a name.
ADDED_LINE_PREFIX = "private_name_in_added_line"
ADDED_PATH_PREFIX = "private_name_in_added_path"
COMMIT_MESSAGE_PREFIX = "private_name_in_commit_message"
DIFF_UNAVAILABLE_PREFIX = "tracked_diff_unavailable"
# The diff scan step could not run at all (no base ref to diff from).
DIFF_UNCHECKED_PREFIX = "private_names_diff_unchecked"
# How many diff hits one failure line lists; the rest are counted only.
MAX_LISTED_HITS = 50
DIFF_DST_PREFIX = "b/"
_DIFF_HIT_PREFIXES = {
    "line": ADDED_LINE_PREFIX,
    "path": ADDED_PATH_PREFIX,
    "commit": COMMIT_MESSAGE_PREFIX,
}
# Paths printed raw (only quotes, backslashes and control characters C-quoted), and no
# user diff configuration (prefixes, relative paths, merged hunks) changing what the patch
# says.
_DIFF_CONFIG = (
    "-c", "core.quotePath=false", "-c", "diff.noprefix=false", "-c", "diff.relative=false",
    "-c", "diff.interHunkContext=0",
)
# git's own buffer_is_binary rule: a NUL byte in this many leading bytes means binary.
GIT_BINARY_SNIFF_BYTES = 8000
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_C_ESCAPES = {"a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r"}

# An alias is substituted inside JSON text columns by plain replacement, which stays
# valid JSON only when the alias needs no escaping there.
_JSON_SPECIAL = re.compile(r'["\\\x00-\x1f\x7f]')
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# Shadow tables of fts3/4/5: the FTS rebuild rewrites them, nothing edits them directly.
_FTS_SHADOW_SUFFIXES = frozenset(
    {"_data", "_idx", "_content", "_docsize", "_config", "_segments", "_segdir", "_stat"}
)
_TEXT_AFFINITY = re.compile(r"CHAR|CLOB|TEXT", re.IGNORECASE)


class PrivateNamesError(ValueError):
    """A deny list that cannot be used, or tracked stores that cannot be read."""


def _invalid(detail: str) -> PrivateNamesError:
    return PrivateNamesError(f"{INVALID_PREFIX}:{detail}")


@dataclass(frozen=True)
class DenyList:
    """The compiled list: one case-insensitive, word-bounded alternation of every name."""

    pattern: re.Pattern[str]
    # (alternative, its own compiled pattern, alias), longest alternative first.
    alternatives: tuple[tuple[str, re.Pattern[str], str], ...]
    count: int

    def search(self, text: str) -> bool:
        return self.pattern.search(text) is not None

    def replace(self, text: str) -> tuple[str, int]:
        """``text`` with every listed name replaced by its alias, and how many were."""

        return self.pattern.subn(self._alias_for, text)

    def _alias_for(self, match: re.Match[str]) -> str:
        found = match.group(0)
        for _alternative, exact, alias in self.alternatives:
            if exact.fullmatch(found):
                return alias
        return DEFAULT_ALIAS


def _compile(entries: Sequence[tuple[str, str]]) -> DenyList:
    aliases: dict[str, str] = {}
    for name, alias in entries:
        # A non-ASCII name is stored \u-escaped inside json.dumps output, so its escaped
        # spelling is a second alternative of the same name.
        for alternative in (name, json.dumps(name)[1:-1]):
            aliases.setdefault(alternative, alias)
    ordered = sorted(aliases, key=lambda text: (-len(text), text))
    body = "|".join(re.escape(text) for text in ordered)
    pattern = re.compile(rf"(?<!\w)(?:{body})(?!\w)", re.IGNORECASE)
    alternatives = tuple(
        (text, re.compile(re.escape(text), re.IGNORECASE), aliases[text]) for text in ordered
    )
    return DenyList(pattern=pattern, alternatives=alternatives, count=len(entries))


def _parse(raw: bytes) -> DenyList | None:
    """The compiled list, None when it lists nothing; refuses anything malformed.

    Every refusal names the defect by position only, never by the text it found.
    """

    if not raw.strip():
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise _invalid("not_utf8") from None
    except json.JSONDecodeError as exc:
        raise _invalid(f"json_syntax:line_{exc.lineno}:column_{exc.colno}") from None
    if not isinstance(data, dict):
        raise _invalid("top_level_not_an_object")
    if set(data) - {"names"}:
        raise _invalid("unknown_top_level_keys")
    names = data.get("names")
    if names is None:
        raise _invalid("names_missing")
    if not isinstance(names, list):
        raise _invalid("names_not_a_list")
    if len(names) > MAX_NAMES:
        raise _invalid(f"too_many_names:limit_{MAX_NAMES}")
    if not names:
        return None
    entries: list[tuple[str, str]] = []
    for index, item in enumerate(names):
        where = f"names[{index}]"
        if not isinstance(item, dict) or set(item) - {"name", "alias"}:
            raise _invalid(f"{where}:not_a_name_alias_object")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise _invalid(f"{where}:name_missing")
        name = name.strip()
        if len(name) > MAX_NAME_CHARS:
            raise _invalid(f"{where}:name_too_long:limit_{MAX_NAME_CHARS}")
        if _CONTROL.search(name):
            raise _invalid(f"{where}:name_control_character")
        alias = item.get("alias", DEFAULT_ALIAS)
        if not isinstance(alias, str) or not alias.strip():
            raise _invalid(f"{where}:alias_not_a_non_empty_string")
        alias = alias.strip()
        if len(alias) > MAX_ALIAS_CHARS:
            raise _invalid(f"{where}:alias_too_long:limit_{MAX_ALIAS_CHARS}")
        if _JSON_SPECIAL.search(alias):
            raise _invalid(f"{where}:alias_json_special_character")
        entries.append((name, alias))
    deny = _compile(entries)
    for index, (_name, alias) in enumerate(entries):
        # An alias that is itself a listed name would make the scrub never converge.
        if deny.search(alias):
            raise _invalid(f"names[{index}]:alias_matches_a_listed_name")
    return deny


# -- loading, cached by (mtime, size) -------------------------------------------------

_CACHE: OrderedDict[str, tuple[tuple[int, int], DenyList | None]] = OrderedDict()
_CACHE_LOCK = threading.Lock()
_LOAD_COUNTS = {"hits": 0, "misses": 0}


def list_path(root: str | Path) -> Path:
    return Path(root).joinpath(*LIST_PARTS)


def load(root: str | Path) -> DenyList | None:
    """The deny list of the repository at ``root``; None when absent or empty.

    Read once per (mtime, size) of the file; a malformed or unreadable list raises
    ``PrivateNamesError`` every time (an error is never cached) and creates nothing.
    """

    path = list_path(root)
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _invalid(f"unreadable:{type(exc).__name__}") from None
    if not path.is_file():
        raise _invalid("not_a_regular_file")
    stamp = (int(stat.st_mtime_ns), int(stat.st_size))
    key = str(path.absolute())
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None and cached[0] == stamp:
            _CACHE.move_to_end(key)
            _LOAD_COUNTS["hits"] += 1
            return cached[1]
        _LOAD_COUNTS["misses"] += 1
    if stat.st_size > MAX_LIST_BYTES:
        raise _invalid(f"too_large:limit_{MAX_LIST_BYTES}_bytes")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise _invalid(f"unreadable:{type(exc).__name__}") from None
    deny = _parse(raw)
    with _CACHE_LOCK:
        _CACHE[key] = (stamp, deny)
        _CACHE.move_to_end(key)
        while len(_CACHE) > MAX_CACHE_ENTRIES:
            _CACHE.popitem(last=False)
    return deny


def cache_info() -> dict[str, int]:
    """The list cache's measured hits, misses and entries."""

    with _CACHE_LOCK:
        return {**_LOAD_COUNTS, "entries": len(_CACHE), "limit": MAX_CACHE_ENTRIES}


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()
        _LOAD_COUNTS.update(hits=0, misses=0)


# -- the write guard ---------------------------------------------------------------------


def refusal_text(table: str, column: str) -> str:
    return f"{REFUSAL_PREFIX}:{table}.{column}"


def _strings(value: Any) -> Iterator[str]:
    """Every string a guarded value holds, mapping keys included, checked before any
    ``json.dumps`` could escape it; bounded by ``MAX_WALK_ITEMS``."""

    stack: list[Any] = [value]
    seen = 0
    while stack:
        item = stack.pop()
        seen += 1
        if seen > MAX_WALK_ITEMS:
            raise OverflowError(MAX_WALK_ITEMS)
        if item is None or isinstance(item, (bool, int, float)):
            continue
        if isinstance(item, str):
            yield item
        elif isinstance(item, Mapping):
            for key, nested in item.items():
                stack.append(key)
                stack.append(nested)
        elif isinstance(item, (list, tuple, set, frozenset)):
            stack.extend(item)
        else:
            yield str(item)


def _deny_refusal(deny: DenyList, table: str, values: Mapping[str, Any]) -> str | None:
    for column, value in values.items():
        try:
            if any(deny.search(text) for text in _strings(value)):
                return refusal_text(table, column)
        except OverflowError:
            return f"{UNCHECKED_PREFIX}:{table}.{column}:items_limit_{MAX_WALK_ITEMS}"
    return None


def refusal(root: str | Path | None, table: str, values: Mapping[str, Any]) -> str | None:
    """Why ``values`` (column -> value, before serialization) may not be written to
    ``table`` of a tracked store of ``root``; None when they may.

    No list: None. A malformed list: its ``private_names_invalid:<detail>``. A value
    naming a listed name: ``private_name_in_tracked_store:<table>.<column>``.
    """

    if root is None:
        return None
    try:
        deny = load(root)
    except PrivateNamesError as exc:
        return str(exc)
    if deny is None:
        return None
    return _deny_refusal(deny, table, values)


def root_of_store(path: str | Path) -> Path | None:
    """The repository a store file belongs to: the parent of its nearest ``.aiworkhub``."""

    for parent in Path(path).parents:
        if parent.name == STORE_ROOT_DIR:
            return parent.parent
    return None


def store_root(con: sqlite3.Connection) -> Path | None:
    """The repository of the database ``con`` has open as main; None in memory."""

    for row in con.execute("PRAGMA database_list").fetchall():
        if row[1] == "main":
            return root_of_store(row[2]) if row[2] else None
    return None


def connection_refusal(
    con: sqlite3.Connection, table: str, values: Mapping[str, Any]
) -> str | None:
    """``refusal`` for a writer that holds only its connection."""

    return refusal(store_root(con), table, values)


# -- the tracked stores -----------------------------------------------------------------


def parse_tracked_stores(listing: str) -> list[str]:
    """The ``.aiworkhub/**/*.sqlite`` paths of a ``git ls-files -z`` listing, sorted."""

    paths = {part.strip() for part in listing.replace("\n", "\0").split("\0")}
    return sorted(
        path
        for path in paths
        if path.startswith(f"{STORE_ROOT_DIR}/") and path.endswith(STORE_SUFFIX)
    )


def _git_run(
    root: str | Path, args: Sequence[str], prefix: str
) -> subprocess.CompletedProcess[bytes]:
    """``git -C root <args>`` as argv, bounded by ``GIT_TIMEOUT_SECONDS``, stdout as bytes.

    The one git runner of this module: a git that cannot be started or does not finish
    refuses as ``<prefix>:<cause>``; the exit code is the caller's to judge.
    """

    argv = ["git", "-C", str(root), *args]
    try:
        return subprocess.run(
            argv,
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PrivateNamesError(f"{prefix}:{type(exc).__name__}") from None


def tracked_stores(root: str | Path) -> list[str]:
    """The git-tracked stores of ``root``; refuses when git cannot list them."""

    done = _git_run(
        root, ["ls-files", "-z", "--", TRACKED_STORE_PATHSPEC], TRACKED_UNAVAILABLE_PREFIX
    )
    if done.returncode != 0:
        raise PrivateNamesError(f"{TRACKED_UNAVAILABLE_PREFIX}:git_exit_{done.returncode}")
    return parse_tracked_stores(done.stdout.decode("utf-8", "replace"))


@dataclass(frozen=True)
class _Table:
    name: str
    columns: tuple[str, ...]
    fts: bool
    # An FTS index whose text lives elsewhere (content=<table>) or nowhere (content='').
    external: bool
    contentless: bool


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tables(con: sqlite3.Connection) -> list[_Table]:
    """Every user table but the FTS shadow tables and non-FTS virtual tables, by name."""

    rows = [
        (str(name), str(sql or ""))
        for name, sql in con.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
    ]
    virtual = {
        name: "".join(sql.lower().split())
        for name, sql in rows
        if sql.lstrip().upper().startswith("CREATE VIRTUAL TABLE")
    }
    tables: list[_Table] = []
    for name, _sql in rows:
        if name.startswith("sqlite_"):
            continue
        if any(name.startswith(owner) and name[len(owner):] in _FTS_SHADOW_SUFFIXES for owner in virtual):
            continue
        compact = virtual.get(name)
        if compact is not None and "usingfts" not in compact:
            continue
        columns = tuple(
            str(column[1])
            for column in con.execute(f"PRAGMA table_info({_quote(name)})").fetchall()
            if compact is not None or not column[2] or _TEXT_AFFINITY.search(str(column[2]))
        )
        contentless = compact is not None and ("content=''" in compact or 'content=""' in compact)
        tables.append(
            _Table(
                name=name,
                columns=columns,
                fts=compact is not None,
                external=compact is not None and "content=" in compact and not contentless,
                contentless=contentless,
            )
        )
    return tables


def _register(con: sqlite3.Connection, deny: DenyList) -> None:
    def matches(value: Any) -> int:
        return int(isinstance(value, str) and deny.search(value))

    def replaced(value: Any) -> Any:
        return deny.replace(value)[0] if isinstance(value, str) else value

    con.create_function("pn_match", 1, matches, deterministic=True)
    con.create_function("pn_replace", 1, replaced, deterministic=True)


def _counts(con: sqlite3.Connection, table: _Table) -> dict[str, int]:
    found: dict[str, int] = {}
    for column in table.columns:
        rows = con.execute(
            f"SELECT COUNT(*) FROM {_quote(table.name)} WHERE pn_match({_quote(column)})"
        ).fetchone()[0]
        if rows:
            found[column] = int(rows)
    return found


def _store_path(root: str | Path, relative: str) -> Path:
    """The store file ``relative`` names, confined to the repository at ``root``.

    The scan reads and the scrub rewrites this file, so a path from a git listing or a
    caller is refused unless it is relative, has no ``..`` segment, and still lies
    under the resolved repository root once every symlink on the way is resolved.
    """

    text = str(relative)
    if not text or PurePosixPath(text).anchor or PureWindowsPath(text).anchor:
        raise PrivateNamesError(f"{STORE_PATH_REFUSED_PREFIX}:{relative}:absolute_path")
    if ".." in re.split(r"[\\/]", text):
        raise PrivateNamesError(f"{STORE_PATH_REFUSED_PREFIX}:{relative}:parent_segment")
    try:
        base = Path(root).resolve()
        path = (base / text).resolve()
    except (OSError, RuntimeError) as exc:
        raise PrivateNamesError(
            f"{STORE_PATH_REFUSED_PREFIX}:{relative}:unresolvable:{type(exc).__name__}"
        ) from None
    if path == base or not path.is_relative_to(base):
        raise PrivateNamesError(f"{STORE_PATH_REFUSED_PREFIX}:{relative}:outside_repository")
    if not path.is_file():
        raise PrivateNamesError(f"{STORE_UNREADABLE_PREFIX}:{relative}:missing")
    return path


# -- the release preflight's scan ------------------------------------------------------


def scan(root: str | Path, stores: Sequence[str], deny: DenyList) -> list[dict[str, Any]]:
    """Every (store, table, column) of ``stores`` holding a listed name, with its row count.

    Read-only. The base tables and the FTS indexes that hold their own copy of the text
    are scanned; shadow tables are not. A store that cannot be read refuses the scan.
    """

    hits: list[dict[str, Any]] = []
    for relative in stores:
        path = _store_path(root, relative)
        try:
            with contextlib.closing(
                sqlite_readonly.connect_readonly(path, timeout=SQLITE_TIMEOUT_SECONDS)
            ) as con:
                _register(con, deny)
                for table in _tables(con):
                    if table.external or table.contentless:
                        continue
                    for column, rows in _counts(con, table).items():
                        hits.append(
                            {"db": relative, "table": table.name, "column": column, "rows": rows}
                        )
        except sqlite3.Error as exc:
            raise PrivateNamesError(
                f"{STORE_UNREADABLE_PREFIX}:{relative}:{type(exc).__name__}"
            ) from None
    return hits


def scan_failure(hits: Sequence[Mapping[str, Any]]) -> str:
    """One line naming each hit by store, table, column and row count, never by name."""

    return "; ".join(
        f"{REFUSAL_PREFIX}:{hit['db']}:{hit['table']}.{hit['column']}:rows={hit['rows']}"
        for hit in hits
    )


# -- the release diff scan (NF-2026-02823) ---------------------------------------------------


def _shown_path(path: str, deny: DenyList) -> str:
    """``path`` as a report may show it: a path that itself names a listed name is shown
    with the name replaced by its alias, so no report ever echoes one."""

    return deny.replace(path)[0]


def _unquote_path(text: str) -> str:
    """A path as ``git diff`` prints it, C-quoted when it holds a quote, a backslash or a
    control character (``core.quotePath=false`` keeps every other byte as it is)."""

    if not (len(text) >= 2 and text.startswith('"') and text.endswith('"')):
        return text
    body = text[1:-1]
    out = bytearray()
    index = 0
    while index < len(body):
        char = body[index]
        if char != "\\" or index + 1 >= len(body):
            out.extend(char.encode("utf-8", "surrogateescape"))
            index += 1
            continue
        octal = body[index + 1 : index + 4]
        if len(octal) == 3 and all(digit in "01234567" for digit in octal):
            out.append(int(octal, 8) & 0xFF)
            index += 4
            continue
        escaped = body[index + 1]
        out.extend(_C_ESCAPES.get(escaped, escaped).encode("utf-8", "surrogateescape"))
        index += 2
    return out.decode("utf-8", "replace")


def _patch_path(text: str) -> str:
    path = _unquote_path(text.rstrip("\t"))
    return path[len(DIFF_DST_PREFIX):] if path.startswith(DIFF_DST_PREFIX) else path


def parse_added_lines(patch: str) -> Iterator[tuple[str, int, str]]:
    """(path, new-side line number, text) of every added line of a ``git diff -U0`` patch.

    Header lines count only before a file's first hunk: inside a hunk every content line
    carries its ``+``/``-`` marker, so an added line that reads ``++ x`` is content, not a
    ``+++`` header. Binary files have no hunks and yield nothing. An old last line without
    a newline that git prints again as added, because lines now follow it, is counted but
    not yielded: its text is not new. A hunk header that does not parse refuses the scan
    instead of guessing line numbers.
    """

    path = ""
    in_header = False
    line_no = 0
    # The last "-" line, while the next line may still be its no-newline marker.
    removed: str | None = None
    # The old last line that had no newline, until its one re-emitted "+" line is seen.
    unterminated: str | None = None
    for raw in patch.split("\n"):
        if raw.startswith("diff --git "):
            path, in_header, line_no = "", True, 0
            removed = unterminated = None
            continue
        if raw.startswith("@@"):
            match = _HUNK_HEADER.match(raw)
            if match is None:
                raise PrivateNamesError(f"{DIFF_UNAVAILABLE_PREFIX}:unparsable_hunk_header")
            in_header, line_no = False, int(match.group(1))
            removed = unterminated = None
            continue
        if in_header:
            if raw.startswith("+++ "):
                path = _patch_path(raw[4:])
            continue
        if raw.startswith("\\") and removed is not None:
            unterminated = removed
        removed = raw[1:] if raw.startswith("-") else None
        if raw.startswith("+"):
            if raw[1:] == unterminated:
                unterminated = None
            else:
                yield path, line_no, raw[1:]
            line_no += 1
        elif raw.startswith(" "):
            line_no += 1


def parse_commit_messages(log: str) -> Iterator[tuple[str, str]]:
    """(sha, full message) of every record of ``git log -z --format=%H%n%B``."""

    for record in log.split("\0"):
        record = record.lstrip("\n")
        if not record:
            continue
        sha, _sep, message = record.partition("\n")
        if _SHA.fullmatch(sha) is None:
            raise PrivateNamesError(f"{DIFF_UNAVAILABLE_PREFIX}:unparsable_commit_record")
        yield sha, message


def _resolve_since(root: str | Path, since_ref: str) -> str:
    """The commit ``since_ref`` names; refuses an option-like, empty or unknown ref."""

    ref = str(since_ref or "").strip()
    if not ref or ref.startswith("-") or _CONTROL.search(ref):
        raise PrivateNamesError(f"{DIFF_UNAVAILABLE_PREFIX}:ref_refused")
    done = _git_run(
        root, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], DIFF_UNAVAILABLE_PREFIX
    )
    sha = done.stdout.decode("utf-8", "replace").strip()
    if done.returncode != 0 or _SHA.fullmatch(sha) is None:
        raise PrivateNamesError(f"{DIFF_UNAVAILABLE_PREFIX}:ref_unresolved")
    return sha


def _git_text(root: str | Path, args: Sequence[str]) -> str:
    done = _git_run(root, args, DIFF_UNAVAILABLE_PREFIX)
    if done.returncode != 0:
        raise PrivateNamesError(f"{DIFF_UNAVAILABLE_PREFIX}:git_exit_{done.returncode}")
    return done.stdout.decode("utf-8", "replace")


def _patch_args(span: str, *pathspecs: str, as_text: bool = False) -> list[str]:
    """The one ``git diff -U0`` argv whose patch ``parse_added_lines`` reads."""

    return [
        *_DIFF_CONFIG,
        "diff",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "-M",
        "-U0",
        *(["--text"] if as_text else []),
        "--src-prefix=a/",
        f"--dst-prefix={DIFF_DST_PREFIX}",
        span,
        "--",
        *pathspecs,
    ]


def parse_binary_numstat(listing: str) -> list[tuple[str, str]]:
    """(old path, new path) of every file a ``git diff --numstat -z`` listing calls binary
    (both counts ``-``), by new path; the two are equal unless the file was renamed.

    A rename record leaves its path empty and carries old and new as the next two fields.
    A record that does not parse refuses the scan instead of leaving a file unscanned.
    """

    found: list[tuple[str, str]] = []
    fields = iter(listing.split("\0"))
    for field in fields:
        if not field:
            continue
        added, _tab, rest = field.partition("\t")
        deleted, tab, path = rest.partition("\t")
        binary = added == deleted == "-"
        old = path
        if tab and not path:
            old, path = next(fields, ""), next(fields, "")
        if not old or not path or not (binary or (added.isdigit() and deleted.isdigit())):
            raise PrivateNamesError(f"{DIFF_UNAVAILABLE_PREFIX}:unparsable_numstat_record")
        if binary:
            found.append((old, path))
    return sorted(found, key=lambda pair: pair[1])


def _undiffed_text_files(root: str | Path, span: str) -> list[tuple[str, str]]:
    """The (old, new) paths git diffs as binary although their HEAD content is text.

    ``-diff``, ``binary`` or a binary diff driver in the attributes hides a text file's
    added lines behind a "Binary files differ" marker. The content decides here, by git's
    own rule: no NUL byte in the first ``GIT_BINARY_SNIFF_BYTES``.
    """

    listing = _git_text(
        root,
        [
            *_DIFF_CONFIG, "diff", "--numstat", "-z", "--no-ext-diff", "--no-textconv",
            "-M", "--diff-filter=ACMRT", span, "--",
        ],
    )
    found: list[tuple[str, str]] = []
    for old, new in parse_binary_numstat(listing):
        blob = _git_run(root, ["cat-file", "blob", f"HEAD:{new}"], DIFF_UNAVAILABLE_PREFIX)
        if blob.returncode != 0:
            raise PrivateNamesError(f"{DIFF_UNAVAILABLE_PREFIX}:git_exit_{blob.returncode}")
        if b"\0" not in blob.stdout[:GIT_BINARY_SNIFF_BYTES]:
            found.append((old, new))
    return found


def scan_diff(root: str | Path, since_ref: str, deny: DenyList) -> dict[str, Any]:
    """What ``since_ref..HEAD`` adds that names a listed name, by place, never by name.

    Incremental: only the added lines of ``git diff -U0`` over tracked text files (rename
    detection keeps a moved file's old lines old), the paths of files it adds, renames or
    copies, and the full message of every commit in the range. Binary files are skipped by
    content, not by attribute: a text file marked ``-diff`` or ``binary`` in
    ``.gitattributes`` is diffed again as text. A line that existed at ``since_ref`` is
    never flagged, nor is an old last line git prints again only because it gained its
    newline. Hits carry a path or a commit sha and a line number, never the matched text;
    a listed name in a path or in the echoed ref is replaced by its alias. A ref that does
    not resolve, or git that cannot answer, refuses.
    """

    base = _resolve_since(root, since_ref)
    span = f"{base}..HEAD"
    hits: list[dict[str, Any]] = []
    added = _git_text(
        root,
        [*_DIFF_CONFIG, "diff", "--name-only", "-z", "-M", "--diff-filter=ACR", span, "--"],
    )
    for path in sorted({part for part in added.split("\0") if part}):
        if deny.search(path):
            hits.append({"kind": "path", "where": _shown_path(path, deny), "line": 0})
    patches = [_git_text(root, _patch_args(span))]
    for old, new in _undiffed_text_files(root, span):
        # Both sides of a rename: limited to the new path alone, git would show the whole
        # file as added and its old lines would be flagged.
        pathspecs = [f":(top,literal){path}" for path in dict.fromkeys((old, new))]
        patches.append(_git_text(root, _patch_args(span, *pathspecs, as_text=True)))
    added_lines = 0
    for patch in patches:
        for path, line_no, text in parse_added_lines(patch):
            added_lines += 1
            if deny.search(text):
                hits.append({"kind": "line", "where": _shown_path(path, deny), "line": line_no})
    log = _git_text(
        root,
        [
            "-c", "log.showSignature=false", "-c", "i18n.logOutputEncoding=UTF-8",
            "log", "--no-color", "-z", "--format=%H%n%B", span, "--",
        ],
    )
    commits = 0
    for sha, message in parse_commit_messages(log):
        commits += 1
        for line_no, text in enumerate(message.split("\n"), start=1):
            if deny.search(text):
                hits.append({"kind": "commit", "where": sha, "line": line_no})
    return {
        "schema_id": SCHEMA_ID,
        "since": _shown_path(str(since_ref), deny),
        "base": base,
        "commits": commits,
        "added_lines": added_lines,
        "hits": hits,
    }


def diff_scan_failure(hits: Sequence[Mapping[str, Any]]) -> str:
    """One line naming each diff hit by path:line or sha:line and the hit count, never by
    name; at most ``MAX_LISTED_HITS`` are listed, the rest only counted."""

    listed = []
    for hit in hits[:MAX_LISTED_HITS]:
        prefix = _DIFF_HIT_PREFIXES[str(hit["kind"])]
        place = f"{prefix}:{hit['where']}"
        listed.append(place if hit["kind"] == "path" else f"{place}:{hit['line']}")
    if len(hits) > MAX_LISTED_HITS:
        listed.append(f"and_{len(hits) - MAX_LISTED_HITS}_more")
    listed.append(f"hits={len(hits)}")
    return "; ".join(listed)


# -- the scrub -----------------------------------------------------------------------------


def _in_transaction(con: sqlite3.Connection, work: Callable[[], None]) -> None:
    con.execute("BEGIN IMMEDIATE")
    try:
        work()
        con.execute("COMMIT")
    except BaseException:
        with contextlib.suppress(sqlite3.Error):
            con.execute("ROLLBACK")
        raise


def _rebuild_fts(con: sqlite3.Connection, table: _Table, names: set[str]) -> bool:
    """Rebuild one FTS index from its base table; False when it holds no text to rebuild.

    The memory and KB indexes go through context_writes, their one definition.
    """

    from . import context_writes

    if table.name == "memories_fts" and "memories" in names:
        context_writes._drop_memories_fts_triggers(con)
        con.execute("DROP TABLE IF EXISTS memories_fts")
        context_writes._create_memories_fts(con)
        return True
    if table.name == "entries_fts" and "entries" in names:
        context_writes._rebuild_kb_fts(con, context_writes._kb_fts_needs_rebuild(con) or [])
        return True
    if table.contentless:
        return False
    quoted = _quote(table.name)
    if table.external:
        con.execute(f"INSERT INTO {quoted}({quoted}) VALUES('rebuild')")
        return True
    for column in table.columns:
        con.execute(
            f"UPDATE {quoted} SET {_quote(column)} = pn_replace({_quote(column)}) "
            f"WHERE pn_match({_quote(column)})"
        )
    return True


def _token_text(text: str) -> str:
    """``text`` as the default FTS tokenizer (unicode61) sees it, space-delimited:
    diacritics and case folded, every run of non-alphanumerics one separator."""

    decomposed = unicodedata.normalize("NFKD", text)
    folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()
    return " " + " ".join(re.findall(r"[^\W_]+", folded)) + " "


def _fts_stale(con: sqlite3.Connection, table: _Table, deny: DenyList) -> bool:
    """Whether an FTS index itself still holds a listed name, whatever this run changed.

    An index with its own copy of the text is read like any table. An external-content
    index is asked through MATCH, which answers from the index, not from the base
    table: after an earlier run rewrote the base rows and stopped before the rebuild,
    the base reads clean while the index still finds the name. A MATCH hit is stale
    only when the row's current text no longer holds those tokens; text the scrub
    leaves alone because it is no word-bounded hit (``name_tool``, a folded
    diacritic) still tokenizes to the name, so a rebuild would change nothing and the
    scrub stays idempotent. An index that cannot be asked is reported stale (rebuilt),
    never assumed clean.
    """

    if table.contentless:
        return False
    if not table.external:
        return bool(_counts(con, table))
    quoted = _quote(table.name)
    columns = ", ".join(_quote(column) for column in table.columns)
    if not columns:
        return False
    for alternative, _exact, _alias in deny.alternatives:
        wanted = _token_text(alternative)
        if not wanted.strip():
            continue
        phrase = '"' + alternative.replace('"', '""') + '"'
        try:
            cursor = con.execute(f"SELECT {columns} FROM {quoted} WHERE {quoted} MATCH ?", (phrase,))
            for row in cursor:
                if not any(
                    isinstance(value, str) and wanted in _token_text(value) for value in row
                ):
                    return True
        except sqlite3.OperationalError:
            return True
    return False


def _scrub_store(
    path: Path, relative: str, deny: DenyList, dry_run: bool
) -> tuple[dict[str, int], list[str]]:
    # The one owner of the read-write store connection shape (WAL, busy timeout,
    # autocommit); imported here because roadmap_store imports this module.
    from .roadmap_store import connect_store_db

    changes: dict[str, int] = {}
    rebuilt: list[str] = []
    # The table.column (or FTS table) being written, so a constraint refusal names it.
    at = {"where": ""}
    try:
        con = connect_store_db(path)
    except sqlite3.Error as exc:
        raise PrivateNamesError(f"{STORE_UNREADABLE_PREFIX}:{relative}:{type(exc).__name__}") from None
    try:
        con.execute(f"PRAGMA busy_timeout={int(SQLITE_TIMEOUT_SECONDS * 1000)}")
        _register(con, deny)
        tables = _tables(con)
        names = {table.name for table in tables}
        for table in tables:
            if table.fts or not table.columns:
                continue
            if dry_run:
                for column, rows in _counts(con, table).items():
                    changes[f"{relative}:{table.name}.{column}"] = rows
                continue

            def rewrite(table: _Table = table) -> None:
                for column in table.columns:
                    at["where"] = f"{table.name}.{column}"
                    done = con.execute(
                        f"UPDATE {_quote(table.name)} SET {_quote(column)} = "
                        f"pn_replace({_quote(column)}) WHERE pn_match({_quote(column)})"
                    )
                    if done.rowcount and done.rowcount > 0:
                        changes[f"{relative}:{table.name}.{column}"] = int(done.rowcount)

            # One short write transaction per table.
            _in_transaction(con, rewrite)
        # Every FTS index is judged on its own state, not on whether this run changed a
        # row: a rerun after a partial failure still rebuilds an index left stale.
        stale = [
            table
            for table in tables
            if table.fts and not table.contentless and (changes or _fts_stale(con, table, deny))
        ]
        if dry_run:
            rebuilt = [f"{relative}:{table.name}" for table in stale]
            return changes, rebuilt
        for table in stale:

            def rebuild(table: _Table = table) -> None:
                at["where"] = table.name
                if _rebuild_fts(con, table, names):
                    rebuilt.append(f"{relative}:{table.name}")

            _in_transaction(con, rebuild)
        if changes or rebuilt:
            # Freed pages still hold the replaced text until the file is rewritten.
            at["where"] = ""
            con.execute("VACUUM")
            with contextlib.suppress(sqlite3.Error):
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return changes, rebuilt
    except sqlite3.IntegrityError as exc:
        # A replacement the schema refuses (a UNIQUE/CHECK/FOREIGN KEY constraint): the
        # store is readable, the table's transaction was rolled back, and the reason
        # names the table.column, never the constraint message (it may quote values).
        where = at["where"] or "-"
        if changes:
            # Tables committed before the refusal still hold the replaced text in
            # freed pages; the refusal is raised either way.
            with contextlib.suppress(sqlite3.Error):
                con.execute("VACUUM")
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        raise PrivateNamesError(
            f"{STORE_CONSTRAINT_PREFIX}:{relative}:{where}:{type(exc).__name__}"
        ) from None
    except sqlite3.Error as exc:
        raise PrivateNamesError(f"{STORE_UNREADABLE_PREFIX}:{relative}:{type(exc).__name__}") from None
    finally:
        con.close()


def scrub(
    root: str | Path, *, dry_run: bool = False, stores: Sequence[str] | None = None
) -> dict[str, Any]:
    """Replace every listed name with its alias in every TEXT column of the tracked stores.

    ``stores`` defaults to the git-tracked ``.aiworkhub/**/*.sqlite``. Idempotent: a
    second run reports no change. The report names store:table.column and counts only.
    """

    deny = load(root)
    report: dict[str, Any] = {
        "schema_id": SCHEMA_ID,
        "dry_run": bool(dry_run),
        "changes": {},
        "total": 0,
        "fts_rebuilt": [],
        "stores": [],
    }
    if deny is None:
        return {**report, "state": "no_list"}
    targets = tracked_stores(root) if stores is None else list(stores)
    changes: dict[str, int] = {}
    rebuilt: list[str] = []
    for relative in targets:
        found, fts = _scrub_store(_store_path(root, relative), relative, deny, bool(dry_run))
        changes.update(found)
        rebuilt.extend(fts)
    return {
        **report,
        "state": "dry_run" if dry_run else "scrubbed",
        "changes": dict(sorted(changes.items())),
        "total": sum(changes.values()),
        "fts_rebuilt": rebuilt,
        "stores": targets,
    }


# -- command line --------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aiworkhub.private_names",
        description="Private-name guard for the tracked .aiworkhub stores (counts only).",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    scrub_parser = commands.add_parser("scrub", help="replace listed names with their aliases")
    scrub_parser.add_argument("--dry-run", action="store_true", help="count, change nothing")
    scrub_parser.add_argument("--repo", default=".", help="repository root (default: .)")
    scan_parser = commands.add_parser(
        "scan",
        help="report which columns hold a listed name, or with --since which added "
        "lines and commit messages do",
    )
    scan_parser.add_argument("--repo", default=".", help="repository root (default: .)")
    scan_parser.add_argument(
        "--since",
        default=None,
        help="scan only what REF..HEAD adds to tracked files and its commit messages",
    )
    args = parser.parse_args(argv)
    root = Path(args.repo).resolve()
    try:
        if args.command == "scrub":
            report = scrub(root, dry_run=args.dry_run)
            code = 0
        else:
            deny = load(root)
            if deny is None:
                report, code = {"schema_id": SCHEMA_ID, "state": "no_list", "hits": []}, 0
            elif args.since is not None:
                found = scan_diff(root, args.since, deny)
                report = {
                    "schema_id": SCHEMA_ID,
                    "state": "hit" if found["hits"] else "clean",
                    "since": found["since"],
                    "base": found["base"],
                    "commits": found["commits"],
                    "added_lines": found["added_lines"],
                    "hit_count": len(found["hits"]),
                    "hits": [diff_scan_failure([hit]) for hit in found["hits"]],
                }
                code = 1 if found["hits"] else 0
            else:
                hits = scan(root, tracked_stores(root), deny)
                report = {
                    "schema_id": SCHEMA_ID,
                    "state": "hit" if hits else "clean",
                    "hits": [scan_failure([hit]) for hit in hits],
                }
                code = 1 if hits else 0
    except PrivateNamesError as exc:
        print(json.dumps({"schema_id": SCHEMA_ID, "ok": False, "error": str(exc)}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    sys.exit(main())
