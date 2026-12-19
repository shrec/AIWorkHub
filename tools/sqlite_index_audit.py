#!/usr/bin/env python3
# aiworkhub-tool id: sqlite_index_audit
# aiworkhub-tool purpose: Audit SQLite indexes read-only: tables with row counts, indexes per table, duplicate and prefix-redundant indexes, sqlite_stat1 presence.
# aiworkhub-tool usage: python tools/sqlite_index_audit.py state.db
# aiworkhub-tool param: db:path
"""Read-only SQLite index audit; prints one JSON object.

Indexes with an expression key column (no column name) are listed but never
compared. A duplicate group is one table plus an identical column list, partial
indexes included; a prefix-redundant index needs a non-partial covering index.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

MAX_TABLES = 1000

# One key column as SQLite orders and compares it: name, DESC flag, collation.
_KeyColumn = tuple[Any, int, str]


def _connect(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _fail(code: str, detail: str, returncode: int) -> int:
    _emit({"error": code, "detail": detail})
    return returncode


def _key(conn: sqlite3.Connection, index: str) -> tuple[_KeyColumn, ...]:
    rows = conn.execute(
        'SELECT name, "desc", coll FROM pragma_index_xinfo(?) WHERE key = 1 ORDER BY seqno',
        (index,),
    ).fetchall()
    return tuple((name, int(desc), str(coll).upper()) for name, desc, coll in rows)


def _indexes(conn: sqlite3.Connection, table: str) -> list[tuple[dict[str, Any], tuple[_KeyColumn, ...]]]:
    rows = conn.execute(
        'SELECT name, "unique", origin, partial FROM pragma_index_list(?) ORDER BY name',
        (table,),
    ).fetchall()
    entries = []
    for name, unique, origin, partial in rows:
        key = _key(conn, name)
        entry = {
            "name": name,
            "columns": [column[0] for column in key],
            "unique": bool(unique),
            "partial": bool(partial),
            "origin": origin,
        }
        entries.append((entry, key))
    return entries


def _named(key: tuple[_KeyColumn, ...]) -> bool:
    return bool(key) and all(column[0] is not None for column in key)


def _duplicates(table: str, entries: list[tuple[dict[str, Any], tuple[_KeyColumn, ...]]]) -> list[dict[str, Any]]:
    # Group by the full key (name, DESC flag, collation): t(x) and t(x DESC) differ.
    groups: dict[tuple[_KeyColumn, ...], list[str]] = {}
    for entry, key in entries:
        if _named(key):
            groups.setdefault(key, []).append(entry["name"])
    return [
        {"table": table, "columns": [column[0] for column in key], "indexes": names}
        for key, names in groups.items()
        if len(names) > 1
    ]


def _prefix_redundant(
    table: str, entries: list[tuple[dict[str, Any], tuple[_KeyColumn, ...]]]
) -> list[dict[str, Any]]:
    # Compare full key columns (name, DESC flag, collation), not bare names.
    comparable = [(entry, key) for entry, key in entries if _named(key)]
    found = []
    for entry, key in comparable:
        # A unique or primary-key index enforces a constraint, so it is never redundant.
        if entry["unique"] or entry["origin"] in ("u", "pk"):
            continue
        covered_by = [
            other["name"]
            for other, other_key in comparable
            if not other["partial"]
            and len(other_key) > len(key)
            and other_key[: len(key)] == key
        ]
        if covered_by:
            found.append(
                {"table": table, "index": entry["name"], "columns": entry["columns"], "covered_by": covered_by}
            )
    return found


def audit(conn: sqlite3.Connection) -> dict[str, Any]:
    names = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT GLOB 'sqlite_*' ORDER BY name LIMIT ?",
            (MAX_TABLES + 1,),
        )
    ]
    truncated = len(names) > MAX_TABLES
    tables: list[dict[str, Any]] = []
    indexes: dict[str, list[dict[str, Any]]] = {}
    duplicate_groups: list[dict[str, Any]] = []
    prefix_redundant: list[dict[str, Any]] = []
    for name in names[:MAX_TABLES]:
        quoted = name.replace('"', '""')
        table_entry: dict[str, Any] = {"name": name}
        try:
            table_entry["rows"] = conn.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()[0]
        except sqlite3.Error as exc:
            # e.g. a virtual table whose module is not loaded: report it, keep auditing.
            table_entry["rows"] = None
            table_entry["error"] = str(exc)
        tables.append(table_entry)
        entries = _indexes(conn, name)
        indexes[name] = [entry for entry, _ in entries]
        duplicate_groups.extend(_duplicates(name, entries))
        prefix_redundant.extend(_prefix_redundant(name, entries))
    has_stat1 = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_stat1'"
        ).fetchone()
        is not None
    )
    return {
        "tables": tables,
        "tables_truncated": truncated,
        "indexes": indexes,
        "duplicate_groups": duplicate_groups,
        "prefix_redundant": prefix_redundant,
        "has_stat1": has_stat1,
    }


def main(argv: list[str]) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    if len(argv) != 1:
        return _fail("usage", "usage: sqlite_index_audit.py DB", 2)
    db = Path(argv[0])
    if not db.is_file():
        return _fail("unreadable", f"no such database {argv[0]}", 1)
    try:
        with closing(_connect(db)) as conn:
            report = audit(conn)
    except (sqlite3.Error, ValueError) as exc:
        return _fail("sqlite_error", str(exc), 1)
    _emit(report)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
