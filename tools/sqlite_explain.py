#!/usr/bin/env python3
# aiworkhub-tool id: sqlite_explain
# aiworkhub-tool purpose: Show the SQLite query plan of one read-only SELECT, flag full table scans and time one execution (max 1000 rows fetched).
# aiworkhub-tool usage: python tools/sqlite_explain.py state.db "SELECT * FROM tasks WHERE status = 'open'"
# aiworkhub-tool param: db:path
# aiworkhub-tool param: sql:str
"""Read-only SQLite EXPLAIN QUERY PLAN plus one timed execution; prints one JSON object.

The statement rule is the one tools/sqlite_peek.py applies (regex, authorizer,
``mode=ro`` URI); tests/test_project_tools_sqlite_audit.py asserts both copies
stay identical, because each tool stays a standalone stdlib script whose recipe
digest pins only its own bytes.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any

MAX_ROWS = 1000
MAX_VM_STEPS = 500_000_000
_PROGRESS_INTERVAL = 10_000
_READ_ONLY_RE = re.compile(r"^\s*(select|with)\b", re.IGNORECASE)
# SQLITE_SELECT, SQLITE_READ, SQLITE_FUNCTION, SQLITE_RECURSIVE; literals because
# the named constants only exist from Python 3.11.
_ALLOWED_ACTIONS = {21, 20, 31, 33}
_USES_INDEX_RE = re.compile(r"\bUSING (?:COVERING )?INDEX\b")


class _Guard:
    """Authorizer and VM-step budget for one connection; records why it stopped."""

    def __init__(self) -> None:
        self.denied: list[int] = []
        self.steps = 0
        self.exhausted = False

    def authorize(self, action: int, *_args: Any) -> int:
        if action in _ALLOWED_ACTIONS:
            return 0
        self.denied.append(action)
        return 1

    def progress(self) -> int:
        self.steps += _PROGRESS_INTERVAL
        if self.steps > MAX_VM_STEPS:
            self.exhausted = True
            return 1
        return 0


def _connect(db: Path, guard: _Guard) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        conn.set_authorizer(guard.authorize)
        conn.set_progress_handler(guard.progress, _PROGRESS_INTERVAL)
    except BaseException:
        conn.close()
        raise
    return conn


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _fail(code: str, detail: str, returncode: int) -> int:
    _emit({"error": code, "detail": detail})
    return returncode


def full_scans(details: list[str]) -> list[str]:
    return [
        detail
        for detail in details
        if detail.startswith("SCAN ") and _USES_INDEX_RE.search(detail) is None
    ]


def main(argv: list[str]) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    if len(argv) != 2:
        return _fail("usage", "usage: sqlite_explain.py DB SQL", 2)
    sql = argv[1].strip().rstrip(";").strip()
    if _READ_ONLY_RE.match(sql) is None:
        return _fail("refused", "only one SELECT or WITH statement is allowed", 2)
    db = Path(argv[0])
    if not db.is_file():
        return _fail("unreadable", f"no such database {argv[0]}", 1)
    guard = _Guard()
    try:
        with closing(_connect(db, guard)) as conn:
            plan = [
                {"id": row[0], "parent": row[1], "detail": row[3]}
                for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()
            ]
            started = time.perf_counter()
            fetched = len(conn.execute(sql).fetchmany(MAX_ROWS + 1))
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
    except (sqlite3.Error, sqlite3.Warning, ValueError) as exc:
        # Python <= 3.11 raises sqlite3.Warning (not an Error) for a second statement,
        # 3.12+ a ProgrammingError naming "one statement"; any other error (e.g. a
        # bindings mismatch) is not a refusal and falls through to sqlite_error.
        if (
            guard.denied
            or isinstance(exc, sqlite3.Warning)
            or (isinstance(exc, sqlite3.ProgrammingError) and "one statement" in str(exc))
        ):
            return _fail("refused", f"only one read-only SELECT or WITH statement is allowed: {exc}", 2)
        if guard.exhausted:
            return _fail("step_limit", f"query exceeded {MAX_VM_STEPS} virtual machine steps", 1)
        return _fail("sqlite_error", str(exc), 1)
    payload = {
        "sql": sql,
        "plan": plan,
        "full_scan": full_scans([row["detail"] for row in plan]),
        "elapsed_ms": elapsed_ms,
        "rows_fetched": min(fetched, MAX_ROWS),
        "rows_truncated": fetched > MAX_ROWS,
    }
    _emit(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
