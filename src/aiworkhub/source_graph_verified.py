"""No-op refresh reuse and verified-generation receipts (NF-2026-03213).

An idle repository used to stage, copy and publish its whole Source Graph
generation on every refresh even when the refresh found nothing to write.
This module holds the pieces that let ``build_index`` skip that:

* ``open_build_connection`` opens the LIVE generation read-only when it may
  be reused, and otherwise enters the staged candidate exactly as before.
* ``LiveGeneration.reuse_or_switch`` decides, after the read phase, whether
  the merge has anything to write; only then is the candidate entered.
* ``record_verified`` / ``read_verified`` keep one small JSON receipt beside
  the database that says "a scan that started at ``verified_at`` found this
  generation current". The database file itself is never touched, so its
  inode, size, mtime and bytes stay what partition pins recorded.

It never imports ``source_graph`` (that module imports this one): the caller
passes its ``connect``, its ``BUILD_REVISION`` and its ``SCHEMA``.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import secrets
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Callable, ContextManager

from . import platform_io
from . import source_graph_xlang as sgxlang
from .sqlite_readonly import connect_readonly

SCHEMA_ID = "aiworkhub.source_graph.verified.v1"
# The receipt is four short strings; anything larger is not ours.
MAX_RECORD_BYTES = 4096
_LIVE_META_KEYS = ("last_build", "index_quality", "single_file_generation_metadata")
_TABLE_DDL = re.compile(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", re.S)
_OTHER_DDL = re.compile(r"CREATE (?:VIRTUAL TABLE|INDEX) IF NOT EXISTS (\w+)")
_COLUMN_WORD = re.compile(r"\w+")
_TABLE_CONSTRAINTS = frozenset({"UNIQUE", "PRIMARY", "FOREIGN", "CHECK", "CONSTRAINT"})

ConnectFn = Callable[..., sqlite3.Connection]


def verified_path(db_path: Path) -> Path:
    """``.<db name>.verified.json`` beside the database (never a staging name)."""

    db_path = Path(db_path)
    return db_path.with_name(f".{db_path.name}.verified.json")


def record_verified(db_path: Path, report: Any, *, verified_at: str) -> dict[str, str]:
    """Atomically replace the receipt for ``report``'s live generation.

    Called under the repository writer lease, so there is one writer; the
    temporary file is renamed over the receipt and never left behind.
    """

    record = {
        "schema_id": SCHEMA_ID,
        "finished_at": str(report.finished_at),
        "build_revision": str(report.build_revision),
        "verified_at": str(verified_at),
    }
    target = verified_path(db_path)
    temporary = target.with_name(
        f"{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    )
    try:
        temporary.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
        platform_io.atomic_replace(temporary, target)
    finally:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
    return record


def covers(recorded: object, own: str) -> bool:
    """True for ``own`` and for a later revision of its series (``x.v8`` covers ``x.v7``).

    One repository can be open in two runtimes, e.g. in a window not reloaded
    since an upgrade. The older one reads the newer index and re-extracts only
    what changed; were it to rebuild all of it, each runtime would undo the
    other's index at every refresh.
    """

    series, _, number = own.rpartition(".v")
    name, _, later = str(recorded).rpartition(".v")
    return recorded == own or (
        name == series and later.isdecimal() and number.isdecimal() and int(later) >= int(number)
    )


def earlier(recorded: object, own: str) -> bool:
    """True for an earlier revision of ``own``'s series (``x.v6`` for ``x.v8``)."""

    return recorded != own and covers(own, str(recorded))


def readable(db_path: Path, recorded: object, own: str, schema: str) -> bool:
    """Whether a runtime of revision ``own`` can answer from what ``recorded`` wrote.

    An earlier index of its series answers until it is rebuilt when it has the
    whole ``schema``: its rows are true, only what later revisions added is absent.
    """

    if not earlier(recorded, own):
        return covers(recorded, own)
    try:
        with contextlib.closing(connect_readonly(db_path)) as conn:
            return _schema_current(conn, schema)
    except (OSError, sqlite3.Error):
        return False


def continued_revision(conn: sqlite3.Connection, own: str) -> str:
    """The revision an incremental build keeps in its receipts: a later live one, else ``own``.

    The rows it re-extracts still say ``own``, so the later runtime redoes them.
    """

    row = conn.execute("SELECT value FROM meta WHERE key='last_build'").fetchone()
    recorded = (_json_dict(row[0]) or {}).get("build_revision") if row else None
    return str(recorded) if covers(recorded, own) else own


def _json_dict(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, (str, bytes)):
        return None
    try:
        parsed = json.loads(value)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def read_verified(db_path: Path, last_build: Any) -> dict[str, str] | None:
    """The receipt when it vouches for ``last_build`` (a dict or its JSON).

    Missing, unreadable, oversized, foreign or another generation's receipt
    is simply no receipt: this never raises.
    """

    live = _json_dict(last_build)
    if live is None or live.get("status") == "failed":
        return None
    finished_at = live.get("finished_at")
    if not isinstance(finished_at, str) or not finished_at:
        return None
    try:
        with open(verified_path(db_path), "rb") as handle:
            raw = handle.read(MAX_RECORD_BYTES + 1)
        if len(raw) > MAX_RECORD_BYTES:
            return None
        record = _json_dict(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    if (
        record is None
        or record.get("schema_id") != SCHEMA_ID
        or record.get("finished_at") != finished_at
        or record.get("build_revision") != live.get("build_revision")
        or not isinstance(record.get("verified_at"), str)
        or not record.get("verified_at")
    ):
        return None
    return {
        "finished_at": finished_at,
        "build_revision": str(record["build_revision"]),
        "verified_at": str(record["verified_at"]),
    }


@functools.lru_cache(maxsize=4)
def _schema_requirements(schema: str) -> tuple[frozenset[str], tuple[tuple[str, frozenset[str]], ...]]:
    """Object names and per-table columns the writer's ``SCHEMA`` declares."""

    names = set(_OTHER_DDL.findall(schema))
    tables: list[tuple[str, frozenset[str]]] = []
    for match in _TABLE_DDL.finditer(schema):
        columns: set[str] = set()
        for line in match.group(2).splitlines():
            text = line.strip().lstrip(",").strip()
            word = _COLUMN_WORD.match(text) if not text.startswith("--") else None
            if word is not None and word.group(0).upper() not in _TABLE_CONSTRAINTS:
                columns.add(word.group(0))
        names.add(match.group(1))
        tables.append((match.group(1), frozenset(columns)))
    return frozenset(names), tuple(tables)


def _schema_current(conn: sqlite3.Connection, schema: str) -> bool:
    """Whether a writable open would migrate nothing (no table/column/index added)."""

    names, tables = _schema_requirements(schema)
    present = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master")}
    if not names <= present:
        return False
    for table, columns in tables:
        # ``table`` is a \w+ identifier taken from the module's own SCHEMA.
        found = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
        if not columns <= found:
            return False
    return True


def _live_identity(
    conn: sqlite3.Connection, db_path: Path, build_revision: str, schema: str,
) -> tuple[str, dict[str, Any]] | None:
    """``(finished_at, index_quality)`` of a live generation that may be reused."""

    try:
        if Path(f"{db_path}-journal").stat().st_size > 0:
            return None  # a hot rollback journal: only a writer may recover it
    except FileNotFoundError:
        pass
    except OSError:
        return None
    mode = conn.execute("PRAGMA journal_mode").fetchone()
    if mode is None or str(mode[0]).lower() != "delete":
        return None  # a legacy WAL generation still owes its writer migration
    placeholders = ",".join("?" for _ in _LIVE_META_KEYS)
    rows = {
        str(row[0]): row[1]
        for row in conn.execute(
            f"SELECT key, value FROM meta WHERE key IN ({placeholders})", _LIVE_META_KEYS,
        )
    }
    if "single_file_generation_metadata" in rows:
        return None
    last_build = _json_dict(rows.get("last_build"))
    quality = _json_dict(rows.get("index_quality"))
    if last_build is None or quality is None:
        return None
    finished_at = last_build.get("finished_at")
    skipped = last_build.get("files_skipped")
    if (
        not covers(last_build.get("build_revision"), build_revision)
        or last_build.get("status") == "failed"
        or type(skipped) is not int
        or skipped != 0
        or not isinstance(finished_at, str)
        or not finished_at
        or quality.get("finished_at") != finished_at
    ):
        return None
    if not _schema_current(conn, schema):
        return None
    return finished_at, quality


def _plan_writes(plan: dict[str, Any]) -> bool:
    """Whether ``persist_git_metrics`` would write anything for ``plan``."""

    return bool(
        plan.get("delete_history") or plan.get("rows") or plan.get("attempt")
        or (plan.get("action") == "write" and plan.get("head"))
    )


@dataclass(frozen=True)
class LiveGeneration:
    """A reusable live generation read during this build's read phase."""

    db_path: Path
    finished_at: str
    index_quality: dict[str, Any]
    enter_candidate: Callable[[], Path]

    def reuse_or_switch(
        self,
        conn: sqlite3.Connection,
        connect: ConnectFn,
        pending: Any,
        git_metrics_plan: dict[str, Any],
        rules: tuple[sgxlang.CrossLanguageRule, ...],
    ) -> tuple[sqlite3.Connection, Path, bool]:
        """Keep the live generation when the merge has nothing to write.

        Otherwise close the read connection, enter the candidate (a copy of
        the very generation just read, since the writer lease is held) and
        return a writable connection to it, so detection never runs twice.
        """

        try:
            rules_pending = sgxlang.rule_pass_needed(conn, rules)
        except sqlite3.Error:
            rules_pending = True
        if not pending and not _plan_writes(git_metrics_plan) and not rules_pending:
            return conn, self.db_path, True
        conn.close()
        path = self.enter_candidate()
        return connect(path), path, False


def open_build_connection(
    connect: ConnectFn,
    db_path: Path,
    enter_candidate: Callable[[], Path] | None,
    build_revision: str,
    schema: str,
    probe: Callable[[], object] | None = None,
) -> tuple[sqlite3.Connection, Path, LiveGeneration | None]:
    """Open the build's read connection: the live generation when reusable.

    With no ``enter_candidate`` (explicit db_path, full or first build) this
    is today's writable open. Otherwise the live generation is opened
    read-only and returned with a ``LiveGeneration`` when every reuse
    condition holds and ``probe`` (the publication probe, read-only) passes
    on it -- a damaged live generation is never vouched for, it takes
    today's candidate path where the publication probe repairs it. Any
    doubt closes it and enters the candidate instead.
    """

    if enter_candidate is None:
        return connect(db_path), db_path, None
    try:
        conn = connect(db_path, read_only=True)
    except Exception:  # noqa: BLE001 -- any doubt falls back to today's candidate
        conn = None
    if conn is not None:
        try:
            identity = _live_identity(conn, db_path, build_revision, schema)
        except sqlite3.Error:
            identity = None
        if identity is not None and probe is not None:
            try:
                probe()
            except Exception:  # noqa: BLE001 -- a failed probe is repaired by the candidate path
                identity = None
        if identity is not None:
            live = LiveGeneration(db_path, identity[0], identity[1], enter_candidate)
            return conn, db_path, live
        conn.close()
    path = enter_candidate()
    return connect(path), path, None


class DeferredCandidate:
    """A staged-candidate context that is entered only when needed.

    ``defer`` False enters it at once (today's order); otherwise ``enter``
    enters it on first call and later calls return the same path. Whatever
    was entered is exited, in order, when this context exits.
    """

    def __init__(self, factory: Callable[[], ContextManager[Path]], *, defer: bool) -> None:
        self._factory = factory
        self._defer = defer
        self._stack = contextlib.ExitStack()
        self.path: Path | None = None

    def __enter__(self) -> DeferredCandidate:
        self._stack.__enter__()
        if not self._defer:
            try:
                self.enter()
            except BaseException:
                self._stack.close()
                raise
        return self

    def enter(self) -> Path:
        if self.path is None:
            self.path = self._stack.enter_context(self._factory())
        return self.path

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        return bool(self._stack.__exit__(exc_type, exc, traceback))
