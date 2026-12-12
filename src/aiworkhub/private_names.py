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


def tracked_stores(root: str | Path) -> list[str]:
    """The git-tracked stores of ``root``; refuses when git cannot list them."""

    argv = ["git", "-C", str(root), "ls-files", "-z", "--", TRACKED_STORE_PATHSPEC]
    try:
        done = subprocess.run(
            argv,
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PrivateNamesError(f"{TRACKED_UNAVAILABLE_PREFIX}:{type(exc).__name__}") from None
    if done.returncode != 0:
        raise PrivateNamesError(f"{TRACKED_UNAVAILABLE_PREFIX}:git_exit_{done.returncode}")
    return parse_tracked_stores(done.stdout)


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
    scan_parser = commands.add_parser("scan", help="report which columns hold a listed name")
    scan_parser.add_argument("--repo", default=".", help="repository root (default: .)")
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
