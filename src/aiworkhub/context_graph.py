"""Append-only conversation ledger and deterministic operational graph.

The ledger and its rebuildable projection share the canonical repository
``transcript`` database.  The ledger is the source of truth; graph nodes and
edges are derived state and may always be rebuilt without model inference.
No caller supplies a database path or repository identity.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from . import capture_adapters, feature_settings, storage_registry
from .sqlite_readonly import connect_readonly


SCHEMA_ID = "aiworkhub.context_graph.v1"
MAX_CONTENT_BYTES = 64 * 1024
MAX_METADATA_BYTES = 16 * 1024
MAX_SOURCE_REF_BYTES = 2048
MAX_RESULTS = 50
MAX_RANGE_SIDE = 50
# One search, range or related reply, serialized as JSON, cursor included.
REPLY_MAX_BYTES = 32 * 1024
EXCERPT_CHARS = 400
MAX_FILTER_VALUES = 50
# Holds MAX_RESULTS 19-digit ids in base64, the longest cursor a reply can carry.
_CURSOR_MAX_BYTES = 2048
_WORD_RE = re.compile(r"[^\W_]+")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")
_IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{7,191}$")
ROLES = frozenset({"user", "assistant", "tool", "system", "manager", "worker"})
# A provider's generated session-continuation summary; kept out of default search.
COMPACTION_SUMMARY_EVENT_TYPE = "compaction_summary"
# NF-2026-02899: Claude Code opens its own summarization session (a ``claude -p``
# child, not a conversation with the manager) with this fixed first user text.
CLAUDE_SUMMARIZATION_PROMPT_PREFIX = (
    "Below is a conversation log from a Claude Code coding session. Create"
)


def is_claude_summarization_prompt(text: Any) -> bool:
    """True when ``text`` (stripped, as capture stores it) opens with the summarization prompt.

    The one judgement for capture and for the stored-row removal; exact and case-sensitive.
    """
    return isinstance(text, str) and text.startswith(CLAUDE_SUMMARIZATION_PROMPT_PREFIX)

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation_events(
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_uid TEXT UNIQUE NOT NULL,
    repo_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    task_id TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL,
    role TEXT NOT NULL,
    event_type TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    source_ref TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    content_sha256 TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversation_events_thread
ON conversation_events(thread_id,event_id);
CREATE INDEX IF NOT EXISTS idx_conversation_events_task
ON conversation_events(task_id,event_id);
CREATE INDEX IF NOT EXISTS idx_conversation_events_time
ON conversation_events(occurred_at,event_id);
CREATE INDEX IF NOT EXISTS idx_conversation_events_source_ref
ON conversation_events(source_ref,event_id);
CREATE VIRTUAL TABLE IF NOT EXISTS conversation_events_fts
USING fts5(event_uid UNINDEXED,content,source_ref);

CREATE TABLE IF NOT EXISTS context_nodes(
    node_id TEXT PRIMARY KEY,
    node_type TEXT NOT NULL,
    label TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'active',
    source_event_id INTEGER NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_context_nodes_type ON context_nodes(node_type);

CREATE TABLE IF NOT EXISTS context_edges(
    edge_id TEXT PRIMARY KEY,
    src_node_id TEXT NOT NULL,
    relation TEXT NOT NULL,
    dst_node_id TEXT NOT NULL,
    source_event_id INTEGER NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_context_edges_src ON context_edges(src_node_id,relation);
CREATE INDEX IF NOT EXISTS idx_context_edges_dst ON context_edges(dst_node_id,relation);
CREATE INDEX IF NOT EXISTS idx_context_edges_event ON context_edges(source_event_id);
CREATE INDEX IF NOT EXISTS idx_context_nodes_event ON context_nodes(source_event_id);

CREATE TABLE IF NOT EXISTS context_projection_meta(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS context_query_telemetry(
    operation TEXT PRIMARY KEY,
    call_count INTEGER NOT NULL,
    hit_count INTEGER NOT NULL,
    returned_bytes INTEGER NOT NULL,
    last_called_at TEXT NOT NULL,
    followed_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS context_last_search_refs(
    kind TEXT NOT NULL,
    ref TEXT NOT NULL,
    PRIMARY KEY(kind,ref)
);
"""
_SCHEMA_SHA256 = hashlib.sha256(SCHEMA.encode("utf-8")).hexdigest()
# NF-2026-03008: the first event of one provider's source_ref, an idx_conversation_events_source_ref
# lookup (never a table scan), so a copied message is matched once per write.
SOURCE_REF_FIRST_EVENT_SQL = (
    "SELECT event_id,event_uid,occurred_at,content_sha256 FROM conversation_events "
    "WHERE source_ref=? AND provider=? ORDER BY event_id LIMIT 1"
)


class ContextGraphError(RuntimeError):
    """Invalid input, unavailable authority or storage failure."""


def _bounded(value: Any, field: str, maximum: int, *, required: bool = True) -> str:
    if not isinstance(value, str):
        raise ContextGraphError(f"invalid_{field}")
    text = value.strip()
    if (required and not text) or "\x00" in text or len(text.encode("utf-8")) > maximum:
        raise ContextGraphError(f"invalid_{field}")
    return text


def _token(value: Any, field: str, *, required: bool = True) -> str:
    text = _bounded(value, field, 256, required=required)
    if text and not _TOKEN_RE.fullmatch(text):
        raise ContextGraphError(f"invalid_{field}")
    return text


def is_valid_token(value: Any) -> bool:
    """Return True when ``value`` satisfies :func:`append_event`'s token rule.

    A caller that batches many records can pre-filter each identifier with this
    predicate, so a single record whose id violates the strict token charset is
    skipped rather than raising :class:`ContextGraphError` mid-batch and
    discarding every good record captured alongside it.
    """
    try:
        _token(value, "token")
    except ContextGraphError:
        return False
    return True


# NF-2026-02822: providers a test or stub names itself; the canonical ledger takes no row from them.
TEST_PROVIDERS = frozenset({"fake", "test", "mock", "stub"})
TEST_PROVIDER_PREFIXES = ("fake_", "test_")


def is_test_provider(provider: Any) -> bool:
    """True when ``provider`` names a fake, test, mock or stub writer (case-insensitive)."""
    name = str(provider or "").strip().lower()
    return name in TEST_PROVIDERS or name.startswith(TEST_PROVIDER_PREFIXES)


def _metadata(value: Mapping[str, Any] | None) -> str:
    if value is None:
        return "{}"
    if not isinstance(value, Mapping):
        raise ContextGraphError("invalid_metadata")
    try:
        encoded = json.dumps(dict(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ContextGraphError("invalid_metadata") from exc
    if len(encoded.encode("utf-8")) > MAX_METADATA_BYTES:
        raise ContextGraphError("metadata_too_large")
    return encoded


SQLITE_MESSAGE_MAX_CHARS = 200
_READONLY_REFUSAL = "attempt to write a readonly database"
_PROBE_SQL = "SELECT 1 FROM sqlite_master LIMIT 1"


def storage_failure(prefix: str, exc: sqlite3.Error) -> ContextGraphError:
    """``<prefix>:<Class>:<sqlite message>``, the message one line of at most 200 chars."""
    message = " ".join(str(exc).split())[:SQLITE_MESSAGE_MAX_CHARS]
    return ContextGraphError(f"{prefix}:{type(exc).__name__}:{message}")


def _open_writable(
    path: Path, *, must_exist: bool = False, timeout: float = 5
) -> sqlite3.Connection:
    """The module's one read-write open; ``must_exist`` uses ``mode=rw`` so nothing is created."""
    target = f"{path.resolve().as_uri()}?mode=rw" if must_exist else str(path)
    return sqlite3.connect(target, uri=must_exist, timeout=timeout)


def _busy_ms(seconds: float) -> int:
    """SQLite's busy wait in milliseconds; a spent budget is 0, never negative."""
    return max(0, int(seconds * 1000))


def _recover_hot_journal(path: Path, timeout: float = 5.0) -> None:
    """Let SQLite roll back a hot ``-journal`` left by a writer that died mid-transaction.

    A ``mode=ro`` reader cannot do it and fails ``attempt to write a readonly database``.
    One short ``mode=rw`` open (never create) whose first read rolls the journal back; a
    journal a live writer still holds is not hot, so this read just reads. ``timeout`` is the
    most the open may wait, so the caller's shared deadline still holds (NF-2026-03392).
    """
    con = _open_writable(path, must_exist=True, timeout=timeout)
    try:
        con.execute(f"PRAGMA busy_timeout={_busy_ms(timeout)}")
        con.execute(_PROBE_SQL).fetchone()
    finally:
        con.close()


# One read-only open waits at most this long in total: connect, probe and one recovery share it.
READER_OPEN_DEADLINE_SECONDS = 5.0
# A reader's later queries keep the busy window they have always had.
READER_BUSY_SECONDS = 5.0
# A locked open re-probes on this cadence until the deadline. SQLite's busy wait sums the sleeps
# it requests, not the wall clock, and a Windows sleep overshoots, so it can outlive the deadline.
READER_LOCK_POLL_SECONDS = 0.05
_LOCKED_REFUSAL = "database is locked"


def _probe_reader(con: sqlite3.Connection, budget: float) -> sqlite3.Error | None:
    """Run the probe with ``budget`` seconds as its busy wait; return its error, never raise it."""
    con.execute(f"PRAGMA busy_timeout={_busy_ms(budget)}")
    try:
        con.execute(_PROBE_SQL).fetchone()
    except sqlite3.Error as exc:
        return exc
    return None


def _probe_until_deadline(
    con: sqlite3.Connection, left: Callable[[], float]
) -> sqlite3.Error | None:
    """Probe with no busy wait; re-probe a held lock on the wall clock while ``left()`` remains."""
    while True:
        error = _probe_reader(con, 0.0)
        if error is None or _LOCKED_REFUSAL not in str(error).lower():
            return error
        remaining = left()
        if remaining <= 0.0:
            return error
        time.sleep(min(READER_LOCK_POLL_SECONDS, remaining))


def _open_reader(path: Path) -> sqlite3.Connection:
    """A read-only connection, opened and probed within one shared deadline (NF-2026-03392).

    A live writer's ``-journal`` is not hot: it is read through and never recovered. Only the
    read-only refusal of a hot rollback journal triggers recovery: once, then one retry. Any
    other probe error, including a lock that outlives the deadline, stays on the connection
    with no time left to wait, so the caller's first query raises it under its own prefix.
    """
    deadline = time.monotonic() + READER_OPEN_DEADLINE_SECONDS

    def left() -> float:
        return max(0.0, deadline - time.monotonic())

    try:
        con = connect_readonly(path, timeout=0.0)
        error = _probe_until_deadline(con, left)
        if error is not None and _READONLY_REFUSAL in str(error).lower():
            con.close()
            _recover_hot_journal(path, left())
            con = connect_readonly(path, timeout=0.0)
            error = _probe_until_deadline(con, left)
    except sqlite3.Error as exc:
        raise storage_failure("context_graph_hot_journal_recovery_failed", exc) from exc
    if error is None:
        con.execute(f"PRAGMA busy_timeout={_busy_ms(READER_BUSY_SECONDS)}")
    else:
        con.execute(f"PRAGMA busy_timeout={_busy_ms(left())}")
    return con


def _connect(repo: Path | str, *, read_only: bool = False) -> tuple[sqlite3.Connection, str]:
    root = Path(repo).resolve()
    registry = storage_registry.load_storage_registry(root)
    path = storage_registry.resolve_database_path(registry, "transcript")
    if not path.is_file() or path.is_symlink():
        raise ContextGraphError("canonical_transcript_unavailable")
    if read_only:
        con = _open_reader(path)
    else:
        con = _open_writable(path)
        con.execute("PRAGMA busy_timeout=5000")
    con.row_factory = sqlite3.Row
    return con, registry.repo.manifest.repo_id


def _prepare_schema(con: sqlite3.Connection) -> None:
    """Run :data:`SCHEMA` on a writer connection only when the database does not already hold it.

    The database records the digest of the schema it was given, written after the DDL, so one
    read settles it: a missing, replaced or older database is created or migrated, and an
    append to a current one executes no DDL.
    """
    try:
        row = con.execute(
            "SELECT value FROM context_projection_meta WHERE key='schema_sha256'"
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise
        row = None
    if row is not None and str(row[0]) == _SCHEMA_SHA256:
        return
    con.executescript(SCHEMA)
    con.executemany(
        "INSERT OR REPLACE INTO context_projection_meta(key,value) VALUES(?,?)",
        (("schema_id", SCHEMA_ID), ("schema_sha256", _SCHEMA_SHA256)),
    )
    con.commit()


def ensure_schema(repo: Path | str) -> dict[str, Any]:
    con, repo_id = _connect(repo)
    try:
        _prepare_schema(con)
    finally:
        con.close()
    return {"ok": True, "schema_id": SCHEMA_ID, "repo_id": repo_id, "ready": True}


def status(repo: Path | str) -> dict[str, Any]:
    """Return a bounded read-only runtime summary for Settings/dashboard UI."""
    if not feature_settings.enabled(repo, "context_graph"):
        return feature_settings.disabled_result("context_graph")
    con, repo_id = _connect(repo, read_only=True)
    try:
        tables = {
            str(row["name"])
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                "('conversation_events','context_nodes','context_edges','context_projection_meta',"
                "'context_query_telemetry')"
            ).fetchall()
        }
        if "conversation_events" not in tables:
            return {
                "ok": False,
                "ready": False,
                "error": "context_graph_schema_missing",
                "repo_id": repo_id,
            }
        counts = {
            name: int(con.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0])
            for name in ("conversation_events", "context_nodes", "context_edges")
        }
        row = con.execute(
            "SELECT value FROM context_projection_meta WHERE key='last_event_id'"
        ).fetchone()
        telemetry_rows: list[sqlite3.Row] = []
        if "context_query_telemetry" in tables:
            # A table written before followed_count existed reads as zero follows;
            # this connection is read-only, so the column is never added here.
            has_followed = any(
                str(column[1]) == "followed_count"
                for column in con.execute("PRAGMA table_info(context_query_telemetry)")
            )
            telemetry_rows = con.execute(
                "SELECT operation,call_count,hit_count,returned_bytes,last_called_at,"
                + ("followed_count" if has_followed else "0 AS followed_count")
                + " FROM context_query_telemetry ORDER BY operation"
            ).fetchall()
        by_operation = {
            str(item["operation"]): {
                "calls": int(item["call_count"]),
                "hits": int(item["hit_count"]),
                "bytes": int(item["returned_bytes"]),
                "followed": int(item["followed_count"]),
                "last_called_at": str(item["last_called_at"]),
            }
            for item in telemetry_rows
        }
        return {
            "ok": True,
            "ready": True,
            "schema_id": SCHEMA_ID,
            "repo_id": repo_id,
            "capture_scope": capture_adapters.CAPTURE_SCOPE,
            "capture_adapters": capture_adapters.status_map(),
            "events": counts["conversation_events"],
            "nodes": counts["context_nodes"],
            "edges": counts["context_edges"],
            "last_event_id": int(row["value"]) if row is not None else 0,
            "query_telemetry": {
                "calls": sum(item["calls"] for item in by_operation.values()),
                "hits": sum(item["hits"] for item in by_operation.values()),
                "bytes": sum(item["bytes"] for item in by_operation.values()),
                "followed": sum(item["followed"] for item in by_operation.values()),
                "by_operation": by_operation,
            },
        }
    except sqlite3.Error as exc:
        raise storage_failure("context_graph_status_failed", exc) from exc
    finally:
        con.close()


def _ensure_telemetry_tables(con: sqlite3.Connection) -> None:
    """Create the telemetry tables and add ``followed_count`` to a table that predates it."""
    con.execute(
        "CREATE TABLE IF NOT EXISTS context_query_telemetry("
        "operation TEXT PRIMARY KEY,call_count INTEGER NOT NULL,"
        "hit_count INTEGER NOT NULL,returned_bytes INTEGER NOT NULL,"
        "last_called_at TEXT NOT NULL,followed_count INTEGER NOT NULL DEFAULT 0)"
    )
    columns = {str(row[1]) for row in con.execute("PRAGMA table_info(context_query_telemetry)")}
    if "followed_count" not in columns:
        try:
            con.execute(
                "ALTER TABLE context_query_telemetry "
                "ADD COLUMN followed_count INTEGER NOT NULL DEFAULT 0"
            )
        except sqlite3.OperationalError as exc:
            # A concurrent client may win the ALTER; that is success only once the column shows.
            if "duplicate column name" not in str(exc).lower():
                raise
    con.execute(
        "CREATE TABLE IF NOT EXISTS context_last_search_refs("
        "kind TEXT NOT NULL,ref TEXT NOT NULL,PRIMARY KEY(kind,ref))"
    )


def _search_refs(result: Mapping[str, Any]) -> list[tuple[str, str]]:
    """The event ids and node ids a search returned, at most ``MAX_RESULTS`` events."""
    refs: list[tuple[str, str]] = []
    rows = result.get("results")
    for item in (rows if isinstance(rows, list) else [])[:MAX_RESULTS]:
        if not isinstance(item, Mapping):
            continue
        if item.get("event_id") is not None:
            refs.append(("event", str(item["event_id"])))
        if item.get("event_uid"):
            refs.append(("node", f"event:{item['event_uid']}"))
    return refs


def record_query_telemetry(
    repo: Path | str, *, operation: str, result: Mapping[str, Any], continued: bool = False
) -> bool:
    """Best-effort durable accounting for manager Context Graph reads.

    A ``search`` also replaces the set of event and node ids it returned, which
    :func:`record_followup` matches a later range or related call against. A
    ``continued`` one, read from a cursor, adds its ids to the pages before it.
    """
    if operation not in {"search", "range", "related"}:
        raise ContextGraphError("invalid_context_graph_telemetry_operation")
    hits = max(0, int(result.get("count") or 0))
    returned_bytes = json_bytes(result)
    try:
        con, _repo_id = _connect(repo)
        try:
            _ensure_telemetry_tables(con)
            con.execute(
                "INSERT INTO context_query_telemetry("
                "operation,call_count,hit_count,returned_bytes,last_called_at"
                ") VALUES(?,1,?,?,?) ON CONFLICT(operation) DO UPDATE SET "
                "call_count=call_count+1,hit_count=hit_count+excluded.hit_count,"
                "returned_bytes=returned_bytes+excluded.returned_bytes,"
                "last_called_at=excluded.last_called_at",
                (operation, hits, returned_bytes, datetime.now(timezone.utc).isoformat()),
            )
            if operation == "search":
                if not continued:
                    con.execute("DELETE FROM context_last_search_refs")
                con.executemany(
                    "INSERT OR IGNORE INTO context_last_search_refs(kind,ref) VALUES(?,?)",
                    _search_refs(result),
                )
            con.commit()
        finally:
            con.close()
    except (OSError, sqlite3.Error):
        return False
    return True


def record_followup(
    repo: Path | str, *, event_id: int | None = None, node_id: str | None = None
) -> bool:
    """Count one follow-up of the last search when ``event_id`` or ``node_id`` was returned by it.

    Best-effort like :func:`record_query_telemetry`: never raises, and a request
    for an id the last search did not return counts nothing.
    """
    if event_id is not None:
        kind, ref = "event", str(event_id)
    elif node_id is not None:
        kind, ref = "node", str(node_id)
    else:
        return False
    try:
        con, _repo_id = _connect(repo)
        try:
            _ensure_telemetry_tables(con)
            cur = con.execute(
                "UPDATE context_query_telemetry SET followed_count=followed_count+1 "
                "WHERE operation='search' AND EXISTS("
                "SELECT 1 FROM context_last_search_refs WHERE kind=? AND ref=?)",
                (kind, ref),
            )
            con.commit()
            return cur.rowcount == 1
        finally:
            con.close()
    except (OSError, sqlite3.Error, ContextGraphError):
        return False


def _node(con: sqlite3.Connection, node_id: str, node_type: str, label: str,
          event_id: int, timestamp: str, metadata: str = "{}") -> None:
    # NF-2026-02892: a node keeps the first event that named it, so an incremental
    # projection and a rebuild in event order agree whichever event projects last.
    con.execute(
        "INSERT INTO context_nodes(node_id,node_type,label,state,source_event_id,metadata_json,updated_at) "
        "VALUES(?,?,?,'active',?,?,?) ON CONFLICT(node_id) DO UPDATE SET "
        "label=excluded.label,state='active',"
        "source_event_id=min(context_nodes.source_event_id,excluded.source_event_id),"
        "metadata_json=excluded.metadata_json,updated_at=excluded.updated_at",
        (node_id, node_type, label[:500], event_id, metadata, timestamp),
    )


def _edge(con: sqlite3.Connection, src: str, relation: str, dst: str,
          event_id: int, timestamp: str) -> None:
    edge_id = hashlib.sha256(f"{src}\0{relation}\0{dst}\0{event_id}".encode()).hexdigest()
    con.execute(
        "INSERT OR IGNORE INTO context_edges(edge_id,src_node_id,relation,dst_node_id,"
        "source_event_id,metadata_json,created_at) VALUES(?,?,?,?,?,'{}',?)",
        (edge_id, src, relation, dst, event_id, timestamp),
    )


def _reconcile_nodes_of_event(con: sqlite3.Connection, event_id: int, keep_node_id: str) -> None:
    """Re-derive the nodes ``event_id`` first named, once its edges were removed or re-added.

    Every ``_node`` call in ``_project_row`` comes with an edge of the same event touching that
    node, so a node no edge touches any more is gone, and one still touched belongs to the
    earliest event whose edge touches it -- what ``rebuild_projection`` would store.  Delete
    before update, so no row is ever set to NULL.  ``keep_node_id`` is the caller's own event
    node, which it keeps (amend) or deletes itself (redaction).
    """
    con.execute(
        "DELETE FROM context_nodes WHERE source_event_id=? AND node_id<>? AND NOT EXISTS ("
        "SELECT 1 FROM context_edges e WHERE e.src_node_id=context_nodes.node_id "
        "OR e.dst_node_id=context_nodes.node_id)",
        (event_id, keep_node_id),
    )
    con.execute(
        "UPDATE context_nodes SET source_event_id=(SELECT min(e.source_event_id) "
        "FROM context_edges e WHERE e.src_node_id=context_nodes.node_id "
        "OR e.dst_node_id=context_nodes.node_id) WHERE source_event_id=? AND node_id<>?",
        (event_id, keep_node_id),
    )


# NF-2026-02892: ids that captured text names, each linked from its event by one MENTIONS
# edge. A commit counts only after the word commit or sha (``commit/<sha>`` in a URL too), so
# a bare hex word or a version number never is one; an id glued to more word characters or a
# hyphen is no id. Roadmap ids are minted with five digits (roadmap_store), older ones three.
MAX_MENTIONS_PER_EVENT = 16
_MENTION_RE = re.compile(
    r"(?<![\w-])(?:(?P<task>needfix-NF-\d{4}-\d{5})|(?P<needfix>NF-\d{4}-\d{5})"
    r"|(?P<roadmap>RM-\d{4}-\d{3,5}))(?![\w-])"
    r"|(?i:\bcommit(?:\s+(?:id|sha|hash))?|\bsha)\b\s*[:=#/]?\s*`?"
    r"(?P<commit>[0-9A-Fa-f]{7,40})(?![\w-])"
)
_COMMIT_DIGIT_RE = re.compile(r"[0-9]")
_COMMIT_LETTER_RE = re.compile(r"[a-f]")


def _mentioned_ids(content: str) -> list[tuple[str, str, str]]:
    """``(node_id, node_type, label)`` of each distinct id ``content`` names, first named first.

    The node type is the group that matched: ``task``, ``needfix``, ``roadmap`` or ``commit``.
    A commit needs a digit and a letter, so ``commit 1234567`` or ``commit defaced`` is none.
    """
    found: dict[str, tuple[str, str, str]] = {}
    for match in _MENTION_RE.finditer(content):
        node_type = str(match.lastgroup)
        value = match.group(node_type)
        if node_type == "commit":
            value = value.lower()
            if not (_COMMIT_DIGIT_RE.search(value) and _COMMIT_LETTER_RE.search(value)):
                continue
        node_id = f"{node_type}:{value}"
        found.setdefault(node_id, (node_id, node_type, value))
    return list(found.values())


def _project_row(con: sqlite3.Connection, row: sqlite3.Row) -> None:
    event_id = int(row["event_id"])
    event_node = f"event:{row['event_uid']}"
    timestamp = str(row["occurred_at"])
    _node(con, event_node, "event", str(row["content"])[:500] or str(row["event_type"]),
          event_id, timestamp, str(row["metadata_json"]))
    identities = (
        (f"repo:{row['repo_id']}", "repository", str(row["repo_id"]), "IN_REPOSITORY"),
        (f"thread:{row['thread_id']}", "thread", str(row["thread_id"]), "IN_THREAD"),
        (f"session:{row['session_id']}", "session", str(row["session_id"]), "IN_SESSION"),
        (f"actor:{row['provider']}:{row['role']}", "actor", f"{row['provider']}:{row['role']}", "PRODUCED_BY"),
    )
    for node_id, node_type, label, relation in identities:
        _node(con, node_id, node_type, label, event_id, timestamp)
        _edge(con, event_node, relation, node_id, event_id, timestamp)
    mentions = _mentioned_ids(str(row["content"]))
    task_id = str(row["task_id"] or "")
    if not task_id:
        # An event without a task of its own is FOR the one task its text names, never a guess
        # among several.
        named_tasks = [label for _node_id, node_type, label in mentions if node_type == "task"]
        if len(named_tasks) == 1:
            task_id = named_tasks[0]
    if task_id:
        task_node = f"task:{task_id}"
        _node(con, task_node, "task", task_id, event_id, timestamp)
        _edge(con, event_node, "FOR_TASK", task_node, event_id, timestamp)
    for node_id, node_type, label in mentions[:MAX_MENTIONS_PER_EVENT]:
        _node(con, node_id, node_type, label, event_id, timestamp)
        _edge(con, event_node, "MENTIONS", node_id, event_id, timestamp)
    if row["event_type"] == "learning_commit":
        try:
            learning_metadata = json.loads(str(row["metadata_json"] or "{}"))
        except (TypeError, json.JSONDecodeError):
            learning_metadata = {}
        learning_edges = learning_metadata.get("learning_edges")
        if isinstance(learning_edges, list):
            for edge in learning_edges[:16]:
                if not isinstance(edge, dict):
                    continue
                source = str(edge.get("source") or "").strip()
                target = str(edge.get("target") or "").strip()
                relation = str(edge.get("relation") or "").strip()
                if not source or not target or not relation or source == target:
                    continue
                source_node = "learning:" + hashlib.sha256(
                    source.encode("utf-8")
                ).hexdigest()[:32]
                target_node = "learning:" + hashlib.sha256(
                    target.encode("utf-8")
                ).hexdigest()[:32]
                node_metadata = _metadata({"learning_commit": True})
                _node(
                    con, source_node, "learning_concept", source,
                    event_id, timestamp, node_metadata,
                )
                _node(
                    con, target_node, "learning_concept", target,
                    event_id, timestamp, node_metadata,
                )
                _edge(con, event_node, "ASSERTS_RELATION", source_node, event_id, timestamp)
                _edge(con, source_node, relation, target_node, event_id, timestamp)
    previous = con.execute(
        "SELECT event_uid FROM conversation_events WHERE thread_id=? AND event_id<? "
        "ORDER BY event_id DESC LIMIT 1",
        (row["thread_id"], event_id),
    ).fetchone()
    if previous is not None:
        _edge(con, f"event:{previous['event_uid']}", "PRECEDES", event_node, event_id, timestamp)


@dataclass(frozen=True)
class _PreparedEvent:
    """One validated, hashed ledger event; built without a database (NF-2026-03393)."""

    thread_id: str
    session_id: str
    provider: str
    role: str
    event_type: str
    task_id: str
    content: str
    source_ref: str
    idempotency_key: str
    metadata_json: str
    occurred_at: str
    ingested_at: str
    content_sha: str
    dedupe_by_source_ref: bool


def _prepare_event(
    *,
    thread_id: str,
    session_id: str,
    provider: str,
    role: str,
    event_type: str,
    content: str,
    source_ref: str,
    idempotency_key: str,
    task_id: str = "",
    metadata: Mapping[str, Any] | None = None,
    occurred_at: str = "",
    dedupe_by_source_ref: bool = False,
) -> _PreparedEvent:
    """Validate and hash one event; raises ``ContextGraphError``, never touches the database."""
    thread_id = _token(thread_id, "thread_id")
    session_id = _token(session_id, "session_id")
    provider = _token(provider, "provider")
    role = _token(role, "role")
    if role not in ROLES:
        raise ContextGraphError("invalid_role")
    event_type = _token(event_type, "event_type")
    task_id = _token(task_id, "task_id", required=False)
    content = _bounded(content, "content", MAX_CONTENT_BYTES, required=False)
    source_ref = _bounded(source_ref, "source_ref", MAX_SOURCE_REF_BYTES)
    if not _IDEMPOTENCY_RE.fullmatch(idempotency_key):
        raise ContextGraphError("invalid_idempotency_key")
    metadata_json = _metadata(metadata)
    occurred_at = occurred_at.strip() or datetime.now(timezone.utc).isoformat()
    occurred_at = _bounded(occurred_at, "occurred_at", 80)
    return _PreparedEvent(
        thread_id=thread_id,
        session_id=session_id,
        provider=provider,
        role=role,
        event_type=event_type,
        task_id=task_id,
        content=content,
        source_ref=source_ref,
        idempotency_key=idempotency_key,
        metadata_json=metadata_json,
        occurred_at=occurred_at,
        ingested_at=datetime.now(timezone.utc).isoformat(),
        content_sha=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        dedupe_by_source_ref=dedupe_by_source_ref,
    )


def _insert_prepared_event(
    con: sqlite3.Connection, repo_id: str, event: _PreparedEvent
) -> dict[str, Any]:
    """Store one prepared event inside the caller's open write transaction.

    Returns the result ``append_event`` reports; the caller commits, or rolls back when the
    result is idempotent and nothing was written.  An earlier event of the same transaction
    is visible here, so idempotency, ``dedupe_by_source_ref`` and PRECEDES edges hold inside
    one batch exactly as across single appends.
    """
    event_uid = hashlib.sha256(f"{repo_id}\0{event.idempotency_key}".encode()).hexdigest()
    existing = con.execute(
        "SELECT event_id,event_uid,occurred_at,content_sha256 FROM conversation_events WHERE event_uid=?",
        (event_uid,),
    ).fetchone()
    if existing is None and event.dedupe_by_source_ref:
        existing = con.execute(
            SOURCE_REF_FIRST_EVENT_SQL, (event.source_ref, event.provider)
        ).fetchone()
    if existing is not None:
        # NF-2026-02532: a known key never overwrites its row, but a retry carrying other
        # content is named, so the caller does not mistake the old row for its own write.
        existing_sha = str(existing["content_sha256"])
        return {
            "ok": True,
            "idempotent": True,
            "content_conflict": existing_sha != event.content_sha,
            "existing_content_sha256": existing_sha,
            "event_id": int(existing["event_id"]),
            "event_uid": str(existing["event_uid"]),
            "occurred_at": str(existing["occurred_at"]),
        }
    cur = con.execute(
        "INSERT INTO conversation_events(event_uid,repo_id,thread_id,session_id,task_id,provider,"
        "role,event_type,content,metadata_json,source_ref,occurred_at,ingested_at,content_sha256) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (event_uid, repo_id, event.thread_id, event.session_id, event.task_id, event.provider,
         event.role, event.event_type, event.content, event.metadata_json, event.source_ref,
         event.occurred_at, event.ingested_at, event.content_sha),
    )
    if cur.lastrowid is None:
        raise ContextGraphError("context_graph_event_id_missing")
    event_id = int(cur.lastrowid)
    con.execute(
        "INSERT INTO conversation_events_fts(rowid,event_uid,content,source_ref) VALUES(?,?,?,?)",
        (event_id, event_uid, event.content, event.source_ref),
    )
    row = con.execute("SELECT * FROM conversation_events WHERE event_id=?", (event_id,)).fetchone()
    assert row is not None
    _project_row(con, row)
    con.execute(
        "INSERT OR REPLACE INTO context_projection_meta(key,value) VALUES('last_event_id',?)",
        (str(event_id),),
    )
    return {
        "ok": True,
        "idempotent": False,
        "schema_id": SCHEMA_ID,
        "event_id": event_id,
        "event_uid": event_uid,
        "occurred_at": event.occurred_at,
        "content_sha256": event.content_sha,
    }


def append_event(
    repo: Path | str,
    *,
    thread_id: str,
    session_id: str,
    provider: str,
    role: str,
    event_type: str,
    content: str,
    source_ref: str,
    idempotency_key: str,
    task_id: str = "",
    metadata: Mapping[str, Any] | None = None,
    occurred_at: str = "",
    dedupe_by_source_ref: bool = False,
) -> dict[str, Any]:
    """Append one ledger event once per ``idempotency_key``.

    ``dedupe_by_source_ref`` (NF-2026-03008) also treats an existing event of the same
    provider and ``source_ref`` as this write, checked in the same write transaction: a
    message a provider copies into another session is stored once, under its first thread.
    """
    if not feature_settings.enabled(repo, "context_graph"):
        return feature_settings.disabled_result("context_graph")
    event = _prepare_event(
        thread_id=thread_id,
        session_id=session_id,
        provider=provider,
        role=role,
        event_type=event_type,
        content=content,
        source_ref=source_ref,
        idempotency_key=idempotency_key,
        task_id=task_id,
        metadata=metadata,
        occurred_at=occurred_at,
        dedupe_by_source_ref=dedupe_by_source_ref,
    )
    con, repo_id = _connect(repo)
    try:
        _prepare_schema(con)
        con.execute("BEGIN IMMEDIATE")
        result = _insert_prepared_event(con, repo_id, event)
        if result["idempotent"]:
            con.rollback()
        else:
            con.commit()
        return result
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def append_events(
    repo: Path | str, events: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Append ``events`` over ONE connection in ONE write transaction (NF-2026-03393).

    Each item holds the keyword arguments of :func:`append_event`; the reply holds one result
    per item, in order, each equal to what ``append_event`` returns for it.  Every event is
    validated and hashed before ``BEGIN IMMEDIATE``, so the write lock is held for the inserts
    only.  An event that fails validation, or whose insert raises ``ContextGraphError``, gets
    ``{"ok": False, "idempotent": False, "error": <code>}`` as its result and loses none of
    its neighbours (its own SAVEPOINT).  Any other failure, the commit included, rolls the
    whole batch back and raises: nothing is reported before the commit succeeded.
    """
    if not feature_settings.enabled(repo, "context_graph"):
        return [feature_settings.disabled_result("context_graph") for _ in events]
    results: list[dict[str, Any]] = [{} for _ in events]
    prepared: list[tuple[int, _PreparedEvent]] = []
    for index, fields in enumerate(events):
        try:
            prepared.append((index, _prepare_event(**fields)))
        except ContextGraphError as exc:
            results[index] = {"ok": False, "idempotent": False, "error": str(exc)}
    if not prepared:
        return results
    con, repo_id = _connect(repo)
    try:
        _prepare_schema(con)
        con.execute("BEGIN IMMEDIATE")
        wrote = False
        for index, event in prepared:
            con.execute("SAVEPOINT append_one")
            try:
                result = _insert_prepared_event(con, repo_id, event)
            except ContextGraphError as exc:
                con.execute("ROLLBACK TO append_one")
                con.execute("RELEASE append_one")
                results[index] = {"ok": False, "idempotent": False, "error": str(exc)}
                continue
            con.execute("RELEASE append_one")
            results[index] = result
            wrote = wrote or not result["idempotent"]
        if wrote:
            con.commit()
        else:
            con.rollback()
        return results
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def append_session_document_in_transaction(
    con: sqlite3.Connection,
    *,
    repo_id: str,
    thread_id: str,
    session_id: str,
    provider: str,
    role: str,
    action: str,
    topic: str,
    content: str,
    document_id: int,
    task_id: str = "",
    occurred_at: str,
) -> dict[str, Any]:
    """Project one canonical Session document in its existing transaction."""
    source_ref = f"session_document:{document_id}"
    idempotency_key = f"session-document-{repo_id}-{document_id}"
    event_uid = hashlib.sha256(f"{repo_id}\0{idempotency_key}".encode()).hexdigest()
    existing = con.execute(
        "SELECT event_id,event_uid FROM conversation_events WHERE event_uid=?", (event_uid,)
    ).fetchone()
    if existing is not None:
        return {"ok": True, "idempotent": True, "event_id": int(existing["event_id"])}
    metadata_json = _metadata({"topic": topic, "document_id": document_id})
    content_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    cur = con.execute(
        "INSERT INTO conversation_events(event_uid,repo_id,thread_id,session_id,task_id,provider,"
        "role,event_type,content,metadata_json,source_ref,occurred_at,ingested_at,content_sha256) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (event_uid, repo_id, thread_id, session_id, task_id, provider, role,
         f"session_{action}", content, metadata_json, source_ref, occurred_at,
         datetime.now(timezone.utc).isoformat(), content_sha),
    )
    if cur.lastrowid is None:
        raise ContextGraphError("context_graph_event_id_missing")
    event_id = int(cur.lastrowid)
    con.execute(
        "INSERT INTO conversation_events_fts(rowid,event_uid,content,source_ref) VALUES(?,?,?,?)",
        (event_id, event_uid, content, source_ref),
    )
    row = con.execute("SELECT * FROM conversation_events WHERE event_id=?", (event_id,)).fetchone()
    assert row is not None
    _project_row(con, row)
    con.execute(
        "INSERT OR REPLACE INTO context_projection_meta(key,value) VALUES('last_event_id',?)",
        (str(event_id),),
    )
    return {"ok": True, "idempotent": False, "event_id": event_id, "event_uid": event_uid}


def rewrite_session_document_in_transaction(
    con: sqlite3.Connection,
    *,
    repo_id: str,
    document_id: int,
    content: str,
    occurred_at: str,
) -> dict[str, Any]:
    """Rewrite the conversation event mirrored from one Session document.

    The session-document projection keys its event by ``source_ref``, so an
    amend finds the exact event by that key and replaces its content (plus the
    FTS row and the projection rows derived from it) inside the caller's
    transaction.  Returns a typed refusal-shaped dict when no mirrored event
    exists (the projection was disabled when the document was written); the
    caller decides whether that is fatal.
    """
    source_ref = f"session_document:{document_id}"
    row = con.execute(
        "SELECT event_id FROM conversation_events WHERE source_ref=?", (source_ref,)
    ).fetchone()
    if row is None:
        return {"ok": False, "mirrored": False, "source_ref": source_ref}
    event_id = int(row["event_id"])
    content_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    con.execute(
        "UPDATE conversation_events SET content=?,occurred_at=?,content_sha256=? WHERE event_id=?",
        (content, occurred_at, content_sha, event_id),
    )
    con.execute("DELETE FROM conversation_events_fts WHERE rowid=?", (event_id,))
    event_uid = con.execute(
        "SELECT event_uid FROM conversation_events WHERE event_id=?", (event_id,)
    ).fetchone()["event_uid"]
    con.execute(
        "INSERT INTO conversation_events_fts(rowid,event_uid,content,source_ref) VALUES(?,?,?,?)",
        (event_id, str(event_uid), content, source_ref),
    )
    updated = con.execute("SELECT * FROM conversation_events WHERE event_id=?", (event_id,)).fetchone()
    assert updated is not None
    # The amended text may no longer name an id: its edges are derived again from scratch, and
    # a node it alone named goes while one a later event names moves to that event.
    con.execute("DELETE FROM context_edges WHERE source_event_id=?", (event_id,))
    _project_row(con, updated)
    _reconcile_nodes_of_event(con, event_id, f"event:{event_uid}")
    return {"ok": True, "mirrored": True, "event_id": event_id}


def remove_session_document_in_transaction(
    con: sqlite3.Connection,
    *,
    document_id: int,
) -> dict[str, Any]:
    """Delete the conversation event mirrored from one redacted Session document.

    A redaction removes the mirrored event, its FTS row and every projection
    row derived from it, inside the caller's transaction.  The mutation audit
    trail (``context_mutations``, owned by ``context_writes``) still records
    THAT a redaction happened -- never the redacted content.
    """
    source_ref = f"session_document:{document_id}"
    row = con.execute(
        "SELECT event_id FROM conversation_events WHERE source_ref=?", (source_ref,)
    ).fetchone()
    if row is None:
        return {"ok": False, "mirrored": False, "source_ref": source_ref}
    event_id = int(row["event_id"])
    _remove_event_in_transaction(con, event_id)
    return {"ok": True, "mirrored": True, "event_id": event_id}


def _remove_event_in_transaction(con: sqlite3.Connection, event_id: int) -> bool:
    """Delete one ledger event, its FTS row and every projection row derived from it.

    Leaves the projection as :func:`rebuild_projection` would store it without that event,
    inside the caller's transaction.  False when no event has ``event_id``.
    """
    event = con.execute(
        "SELECT event_uid,thread_id FROM conversation_events WHERE event_id=?", (event_id,)
    ).fetchone()
    if event is None:
        return False
    event_node = f"event:{event['event_uid']}"
    thread_id = str(event["thread_id"])
    con.execute("DELETE FROM conversation_events_fts WHERE rowid=?", (event_id,))
    # Its own edges go, and so does the PRECEDES edge its successor drew from its event node.
    con.execute(
        "DELETE FROM context_edges WHERE source_event_id=? OR src_node_id=? OR dst_node_id=?",
        (event_id, event_node, event_node),
    )
    con.execute("DELETE FROM conversation_events WHERE event_id=?", (event_id,))
    # The successor in its thread now follows the event before it, as a rebuild would link it.
    successor = con.execute(
        "SELECT event_id,event_uid,occurred_at FROM conversation_events "
        "WHERE thread_id=? AND event_id>? ORDER BY event_id LIMIT 1",
        (thread_id, event_id),
    ).fetchone()
    if successor is not None:
        previous = con.execute(
            "SELECT event_uid FROM conversation_events WHERE thread_id=? AND event_id<? "
            "ORDER BY event_id DESC LIMIT 1",
            (thread_id, int(successor["event_id"])),
        ).fetchone()
        if previous is not None:
            _edge(con, f"event:{previous['event_uid']}", "PRECEDES", f"event:{successor['event_uid']}",
                  int(successor["event_id"]), str(successor["occurred_at"]))
    _reconcile_nodes_of_event(con, event_id, event_node)
    con.execute("DELETE FROM context_nodes WHERE node_id=?", (event_node,))
    return True


# NF-2026-02899: a one-time removal of stored rows that are no conversation with the
# manager -- Claude Code's own summarization sessions and rows tests wrote with the
# provider "fake".  The marker row records the counts; once it exists nothing is removed.
PURGE_META_KEY = "non_conversation_purge_nf02899"
PURGED_TEST_PROVIDER = "fake"
CLAUDE_PROVIDER = "claude"
# Events removed per short write transaction, so the one writer is never held long.
PURGE_BATCH_EVENTS = 256


def _summarization_threads(con: sqlite3.Connection) -> list[str]:
    """Claude threads whose first stored user message is the summarization prompt.

    SQL only fetches each thread's first user message head; the verdict is
    :func:`is_claude_summarization_prompt`, the one capture applies.
    """
    rows = con.execute(
        "SELECT e.thread_id, substr(e.content,1,?) AS head FROM conversation_events e "
        "WHERE e.provider=? AND e.role='user' "
        "AND e.event_id=(SELECT MIN(f.event_id) FROM conversation_events f "
        "WHERE f.thread_id=e.thread_id AND f.provider=e.provider AND f.role='user') "
        "ORDER BY e.thread_id",
        (len(CLAUDE_SUMMARIZATION_PROMPT_PREFIX), CLAUDE_PROVIDER),
    ).fetchall()
    return [
        str(row["thread_id"]) for row in rows if is_claude_summarization_prompt(str(row["head"]))
    ]


def _purge_events(con: sqlite3.Connection, where: str, params: tuple[Any, ...]) -> int:
    """Remove every event matching ``where`` (a fixed internal clause), newest first.

    Newest first keeps a summarization thread's first user message until its last
    batch, so an interrupted run still finds the thread on the next one.
    """
    removed = 0
    while True:
        con.execute("BEGIN IMMEDIATE")
        ids = [
            int(row["event_id"])
            for row in con.execute(
                f"SELECT event_id FROM conversation_events WHERE {where} "
                "ORDER BY event_id DESC LIMIT ?",
                (*params, PURGE_BATCH_EVENTS),
            ).fetchall()
        ]
        for event_id in ids:
            _remove_event_in_transaction(con, event_id)
        con.commit()
        removed += len(ids)
        if len(ids) < PURGE_BATCH_EVENTS:
            return removed


def purge_non_conversation_events(repo: Path | str) -> dict[str, Any]:
    """Run the NF-2026-02899 removal once; return what this call removed and the record.

    ``state`` is ``purged`` (this call ran it) or ``already_done`` (the marker exists,
    nothing was read or removed).  A normal event is never matched: only Claude threads
    whose first user message is the summarization prompt and provider ``fake`` rows.
    """
    if not feature_settings.enabled(repo, "context_graph"):
        return feature_settings.disabled_result("context_graph")
    con, _repo_id = _connect(repo)
    try:
        _prepare_schema(con)
        done = con.execute(
            "SELECT value FROM context_projection_meta WHERE key=?", (PURGE_META_KEY,)
        ).fetchone()
        if done is not None:
            try:
                recorded = json.loads(str(done["value"]))
            except (TypeError, ValueError):
                recorded = {}
            return {"ok": True, "state": "already_done", "removed_events": 0, "recorded": recorded}
        threads = _summarization_threads(con)
        counts = {"summarization_sessions": len(threads), "summarization_events": 0, "fake_events": 0}
        for thread in threads:
            counts["summarization_events"] += _purge_events(
                con, "provider=? AND thread_id=?", (CLAUDE_PROVIDER, thread)
            )
        counts["fake_events"] = _purge_events(con, "provider=?", (PURGED_TEST_PROVIDER,))
        record = {**counts, "completed_at": datetime.now(timezone.utc).isoformat()}
        con.execute(
            "INSERT OR REPLACE INTO context_projection_meta(key,value) VALUES(?,?)",
            (PURGE_META_KEY, json.dumps(record, sort_keys=True)),
        )
        con.commit()
        removed = counts["summarization_events"] + counts["fake_events"]
        return {"ok": True, "state": "purged", "removed_events": removed, "recorded": record}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# NF-2026-03008: Claude copies a resumed/forked session's history into the new session
# file under the same message uuid, so captures before the fix stored one copy per session.
# The repair keeps the lowest event_id of each ``claude_transcript:<uuid>`` and removes the
# rest; a high-water mark makes each run examine only events stored since the last one.
FORK_DUPLICATE_META_KEY = "claude_fork_duplicates_checked_nf03008"
CLAUDE_TRANSCRIPT_REF_PREFIX = "claude_transcript:"
_CLAUDE_TRANSCRIPT_REF_END = CLAUDE_TRANSCRIPT_REF_PREFIX[:-1] + chr(
    ord(CLAUDE_TRANSCRIPT_REF_PREFIX[-1]) + 1
)
# Unary ``+`` keeps the outer scan on the rowid range past the mark; only the correlated
# MIN uses idx_conversation_events_source_ref.
_FORK_DUPLICATE_WHERE = (
    "event_id>? AND provider=? AND +source_ref>=? AND +source_ref<? AND event_id>("
    "SELECT MIN(f.event_id) FROM conversation_events f WHERE "
    "f.source_ref=conversation_events.source_ref AND f.provider=conversation_events.provider)"
)
_STALE_SEARCH_REFS_SQL = (
    "DELETE FROM context_last_search_refs WHERE (kind='event' AND NOT EXISTS("
    "SELECT 1 FROM conversation_events e WHERE e.event_id=CAST(context_last_search_refs.ref AS INTEGER))) "
    "OR (kind='node' AND NOT EXISTS("
    "SELECT 1 FROM context_nodes n WHERE n.node_id=context_last_search_refs.ref))"
)


def remove_claude_fork_duplicates(repo: Path | str) -> dict[str, Any]:
    """Remove every later copy of a stored Claude message; the lowest ``event_id`` stays.

    Idempotent: a second run finds no copy, removes nothing and writes nothing.  Each copy
    goes with its FTS row, edges and nodes (:func:`_remove_event_in_transaction`), in short
    batches, and a last-search ref to a removed event goes too.  An unreadable mark counts
    as none, so the whole ledger is examined rather than a copy missed.
    """
    if not feature_settings.enabled(repo, "context_graph"):
        return feature_settings.disabled_result("context_graph")
    con, _repo_id = _connect(repo)
    try:
        _prepare_schema(con)
        mark = con.execute(
            "SELECT value FROM context_projection_meta WHERE key=?", (FORK_DUPLICATE_META_KEY,)
        ).fetchone()
        mark_text = str(mark["value"]) if mark is not None else ""
        checked = int(mark_text) if mark_text.isdigit() else 0
        top = int(con.execute("SELECT COALESCE(MAX(event_id),0) FROM conversation_events").fetchone()[0])
        if top <= checked:
            return {"ok": True, "removed_events": 0, "checked_through_event_id": checked}
        params = (checked, CLAUDE_PROVIDER, CLAUDE_TRANSCRIPT_REF_PREFIX, _CLAUDE_TRANSCRIPT_REF_END)
        # NF-2026-03393: a read settles whether any copy exists, so a clean ledger costs one
        # write transaction (the mark) instead of two; _purge_events always opens one.
        has_copy = con.execute(
            f"SELECT 1 FROM conversation_events WHERE {_FORK_DUPLICATE_WHERE} LIMIT 1", params
        ).fetchone()
        removed = _purge_events(con, _FORK_DUPLICATE_WHERE, params) if has_copy else 0
        con.execute("BEGIN IMMEDIATE")
        if removed:
            con.execute(_STALE_SEARCH_REFS_SQL)
        con.execute(
            "INSERT OR REPLACE INTO context_projection_meta(key,value) VALUES(?,?)",
            (FORK_DUPLICATE_META_KEY, str(top)),
        )
        con.commit()
        return {"ok": True, "removed_events": removed, "checked_through_event_id": top}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def rebuild_projection(repo: Path | str) -> dict[str, Any]:
    if not feature_settings.enabled(repo, "context_graph"):
        return feature_settings.disabled_result("context_graph")
    con, _repo_id = _connect(repo)
    try:
        _prepare_schema(con)
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM context_edges")
        con.execute("DELETE FROM context_nodes")
        rows = con.execute("SELECT * FROM conversation_events ORDER BY event_id").fetchall()
        for row in rows:
            _project_row(con, row)
        last_id = int(rows[-1]["event_id"]) if rows else 0
        con.execute(
            "INSERT OR REPLACE INTO context_projection_meta(key,value) VALUES('last_event_id',?)",
            (str(last_id),),
        )
        con.commit()
        return {"ok": True, "events_projected": len(rows), "last_event_id": last_id}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def json_bytes(value: Any) -> int:
    """UTF-8 size of ``value`` serialized as JSON, the unit every reply cap counts in."""
    return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))


class ReplyBudget:
    """Bytes left for the rows of one JSON reply after its envelope is counted."""

    def __init__(self, envelope: Mapping[str, Any], max_bytes: int) -> None:
        self.left = max_bytes - json_bytes(envelope)

    def take(self, row: Mapping[str, Any]) -> bool:
        """Count ``row`` (and its separator) when it still fits; False leaves the budget as it was."""
        cost = json_bytes(row) + 2
        if cost > self.left:
            return False
        self.left -= cost
        return True


def _filter_values(values: Sequence[str] | None, field: str) -> list[str]:
    """The distinct sorted values of one filter; a value that cannot be a token is named."""
    if values is None:
        return []
    if not isinstance(values, (list, tuple, set, frozenset)) or len(values) > MAX_FILTER_VALUES:
        raise ContextGraphError(f"invalid_{field}")
    for value in values:
        if not isinstance(value, str) or not _TOKEN_RE.fullmatch(value):
            raise ContextGraphError(f"unknown_{field}:{str(value)[:80]}")
    return sorted(set(values))


def _event_filter(
    con: sqlite3.Connection, *, roles: Sequence[str] | None, event_types: Sequence[str] | None,
    exclude_event_types: Sequence[str] | None, since: str, thread_id: str,
) -> tuple[str, list[Any]]:
    """The shared event filters as `` AND ...`` SQL over alias ``e``, with its parameters.

    A role outside :data:`ROLES`, an event type or thread the ledger never recorded, and a
    ``since`` that is no ISO 8601 time are refused by name instead of matching nothing.
    """
    sql, params = "", []
    wanted_roles = _filter_values(roles, "roles")
    for role in wanted_roles:
        if role not in ROLES:
            raise ContextGraphError(f"unknown_roles:{role}")
    if wanted_roles:
        sql += f" AND e.role IN ({','.join('?' * len(wanted_roles))})"
        params += wanted_roles
    for field, values, operator in (
        ("event_types", event_types, "IN"),
        ("exclude_event_types", exclude_event_types, "NOT IN"),
    ):
        names = _filter_values(values, field)
        for name in names:
            if con.execute(
                "SELECT 1 FROM conversation_events WHERE event_type=? LIMIT 1", (name,)
            ).fetchone() is None:
                raise ContextGraphError(f"unknown_{field}:{name}")
        if names:
            sql += f" AND e.event_type {operator} ({','.join('?' * len(names))})"
            params += names
    if since:
        try:
            moment = datetime.fromisoformat(since.strip().replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            bound = moment.astimezone(timezone.utc).isoformat()
        except (AttributeError, OverflowError, ValueError):
            raise ContextGraphError(f"invalid_since:{str(since)[:80]}") from None
        # Recorded times carry any UTC offset, so instants are compared, never their text.
        # julianday holds milliseconds: a finer difference is not seen.
        sql += " AND julianday(e.occurred_at) >= julianday(?)"
        params.append(bound)
    if thread_id:
        if not isinstance(thread_id, str) or con.execute(
            "SELECT 1 FROM conversation_events WHERE thread_id=? LIMIT 1", (thread_id,)
        ).fetchone() is None:
            raise ContextGraphError(f"unknown_thread_id:{str(thread_id)[:80]}")
        sql += " AND e.thread_id=?"
        params.append(thread_id)
    return sql, params


def _cursor_binding(operation: str, subject: list[Any], where: str, params: list[Any]) -> str:
    """Digest of the request a cursor continues, so it cannot resume a different one."""
    request = json.dumps([operation, subject, where, params], ensure_ascii=False)
    return hashlib.sha256(request.encode("utf-8")).hexdigest()[:12]


def _encode_cursor(binding: str, full: bool, offset: int, position: list[Any]) -> str:
    payload = json.dumps([binding, full, offset, position], separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("ascii")).decode("ascii").rstrip("=")


def _is_row_id(value: Any) -> bool:
    return type(value) is int and 0 <= value < 2**63


def _decode_cursor(cursor: str, binding: str) -> tuple[bool, int, list[Any]]:
    """``(full, body offset of the first row, position)``; the operation checks its own position."""
    try:
        if not isinstance(cursor, str) or len(cursor) > _CURSOR_MAX_BYTES:
            raise ValueError("cursor")
        payload = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        bound, full, offset, position = json.loads(payload)
        if type(full) is not bool or not _is_row_id(offset) or not isinstance(position, list):
            raise ValueError("cursor")
    except (RecursionError, TypeError, ValueError):
        raise ContextGraphError("invalid_cursor") from None
    if bound != binding:
        raise ContextGraphError("cursor_request_mismatch:repeat the query and filters it came from")
    return full, offset, position


def _search_terms(query: str) -> list[str]:
    """The words an FTS query ANDs together; a run without a letter or digit is no term."""
    return [term for term in re.findall(r"[\w.-]+", query) if _WORD_RE.search(term)][:12]


def _fold_marks(text: str) -> str:
    """``text`` without diacritics, as the FTS tokenizer reads it; every character keeps its index."""
    return "".join(unicodedata.normalize("NFD", char)[0] for char in text)


def _match_span(content: str, query: str) -> tuple[int, int]:
    """Where ``query`` matched ``content``; ``(0, 0)`` when only the source_ref did.

    Whole words first, as FTS matches them: the literal query, else its longest term when
    every term is there. Otherwise the row came from the substring search.
    """
    def words_at(pattern: str, text: str) -> re.Match[str] | None:
        return re.search(rf"(?<![^\W_]){pattern}(?![^\W_])", text, re.IGNORECASE)

    literal = re.escape(query)
    match = words_at(literal, content)
    if match is not None:
        return match.span()
    terms = sorted(_search_terms(query), key=len, reverse=True)
    partial: re.Match[str] | None = None
    for fold in (str, _fold_marks):
        text = fold(content)
        found = [
            words_at(r"[\W_]+".join(re.escape(word) for word in _WORD_RE.findall(fold(term))), text)
            for term in terms
        ]
        first = next((item for item in found if item is not None), None)
        if first is not None and all(found):
            return first.span()
        partial = partial or first
    match = re.search(literal, content, re.IGNORECASE) or partial
    return match.span() if match is not None else (0, 0)


def _excerpt(content: str, query: str = "") -> str:
    """At most ``EXCERPT_CHARS`` of ``content``, centred on the match; ``…`` marks a cut side."""
    if len(content) <= EXCERPT_CHARS:
        return content
    first, last = _match_span(content, query) if query else (0, 0)
    start = first - max(0, (EXCERPT_CHARS - (last - first)) // 2)
    start = max(0, min(start, len(content) - EXCERPT_CHARS))
    end = start + EXCERPT_CHARS
    return f"{'…' if start else ''}{content[start:end]}{'…' if end < len(content) else ''}"


def _event_result(row: sqlite3.Row, query: str = "") -> dict[str, Any]:
    """One event's identity, size and excerpt; never its body."""
    content = str(row["content"])
    return {
        "event_id": int(row["event_id"]),
        "event_uid": str(row["event_uid"]),
        "thread_id": str(row["thread_id"]),
        "session_id": str(row["session_id"]),
        "task_id": str(row["task_id"]),
        "provider": str(row["provider"]),
        "role": str(row["role"]),
        "event_type": str(row["event_type"]),
        "source_ref": str(row["source_ref"]),
        "occurred_at": str(row["occurred_at"]),
        "content_sha256": str(row["content_sha256"]),
        "content_bytes": len(content.encode("utf-8")),
        "excerpt": _excerpt(content, query),
    }


def _load_event(
    con: sqlite3.Connection, event_id: int, query: str = ""
) -> tuple[dict[str, Any], str] | None:
    row = con.execute("SELECT * FROM conversation_events WHERE event_id=?", (event_id,)).fetchone()
    return None if row is None else (_event_result(row, query), str(row["content"]))


def _fitting_chars(text: str, max_bytes: int) -> int:
    """How many leading characters of ``text`` take at most ``max_bytes`` inside a JSON string."""
    low, high = 0, max(0, min(len(text), max_bytes))
    while low < high:
        middle = (low + high + 1) // 2
        if json_bytes(text[:middle]) - 2 <= max_bytes:
            low = middle
        else:
            high = middle - 1
    return low


def _fill_reply(
    reply: dict[str, Any],
    field: str,
    keys: Sequence[Any],
    load: Callable[[Any], tuple[dict[str, Any], str] | None],
    cursor_at: Callable[[int, int], str],
    *,
    full: bool = False,
    offset: int = 0,
    max_bytes: int,
) -> dict[str, Any]:
    """Add the rows of ``keys`` to ``reply`` in order until ``max_bytes`` of JSON is reached.

    ``load`` gives a row and its body, or None for an event deleted since the window was
    taken. ``cursor_at(index, offset)`` resumes at ``keys[index]``. A body too big for a
    reply of its own is returned in consecutive slices: ``content_complete`` is False and
    ``next_cursor`` continues the same event at the next character.
    """
    rows: list[dict[str, Any]] = []
    budget = ReplyBudget(
        {**reply, "count": len(keys), "truncated": False, "next_cursor": "", field: []},
        max_bytes - _CURSOR_MAX_BYTES,
    )
    next_cursor = ""
    for index, key in enumerate(keys):
        loaded = load(key)
        if loaded is None:
            offset = 0
            continue
        row, content = loaded
        body = content[offset:]
        if full:
            row["content"] = body
            if offset:
                row["content_offset"] = offset
        if budget.take(row):
            rows.append(row)
            offset = 0
            continue
        if not rows:
            part = 0
            if full:
                row.update(content="", content_offset=offset, content_complete=False)
                part = _fitting_chars(body, budget.left - json_bytes(row) - 2)
            if part < 1:
                raise ContextGraphError("context_graph_row_exceeds_reply_cap")
            row["content"] = body[:part]
            rows.append(row)
            offset += part
        next_cursor = cursor_at(index, offset)
        break
    return {
        **reply, "count": len(rows), "truncated": bool(next_cursor),
        "next_cursor": next_cursor, field: rows,
    }


def search(
    repo: Path | str, query: str, *, limit: int = 12,
    roles: Sequence[str] | None = None, event_types: Sequence[str] | None = None,
    exclude_event_types: Sequence[str] | None = None, since: str = "", thread_id: str = "",
    cursor: str = "", full: bool = False, max_bytes: int = REPLY_MAX_BYTES,
) -> dict[str, Any]:
    """The ``limit`` best matching events as excerpts; ``full`` adds each whole body.

    ``limit`` bounds the whole result. The byte cap only splits it: the cursor carries the
    ids still to return, because a bm25 rank moves whenever another event is appended.
    """
    if not feature_settings.enabled(repo, "context_graph"):
        return feature_settings.disabled_result("context_graph")
    query = _bounded(query, "query", 2048)
    try:
        limit = max(1, min(int(limit), MAX_RESULTS))
    except (TypeError, ValueError):
        raise ContextGraphError("invalid_limit") from None
    full = bool(full)
    con, _repo_id = _connect(repo, read_only=True)
    try:
        where, params = _event_filter(
            con, roles=roles, event_types=event_types,
            exclude_event_types=exclude_event_types, since=since, thread_id=thread_id,
        )
        if COMPACTION_SUMMARY_EVENT_TYPE not in _filter_values(event_types, "event_types"):
            # Long, keyword-dense and not an owner message: ranked search leaves it out
            # unless asked for by type; get_range still reaches it by id.
            where += " AND e.event_type != ?"
            params = [*params, COMPACTION_SUMMARY_EVENT_TYPE]
        binding = _cursor_binding("search", [query], where, params)
        offset = 0
        if cursor:
            full, offset, position = _decode_cursor(cursor, binding)
            if not 2 <= len(position) <= MAX_RESULTS + 1 or not all(map(_is_row_id, position)):
                raise ContextGraphError("invalid_cursor")
            fallback, ids = bool(position[0]), position[1:]
        else:
            fallback, ids = _matching_ids(con, query, where, params, limit)
        return _fill_reply(
            {"ok": True, "schema_id": SCHEMA_ID, "query": query, "fallback": fallback},
            "results", ids, lambda event_id: _load_event(con, event_id, query),
            lambda index, at: _encode_cursor(binding, full, at, [int(fallback), *ids[index:]]),
            full=full, offset=offset, max_bytes=max_bytes,
        )
    except sqlite3.Error as exc:
        raise storage_failure("context_graph_search_failed", exc) from exc
    finally:
        con.close()


def _matching_ids(
    con: sqlite3.Connection, query: str, where: str, params: list[Any], limit: int
) -> tuple[bool, list[int]]:
    """``(fallback, event ids)``: the ranked FTS matches, else the newest literal substring matches."""
    rows: list[sqlite3.Row] = []
    terms = _search_terms(query)
    if terms:
        try:
            rows = con.execute(
                "SELECT e.event_id FROM conversation_events_fts f "
                "JOIN conversation_events e ON e.event_id=f.rowid "
                f"WHERE conversation_events_fts MATCH ?{where} "
                "ORDER BY bm25(conversation_events_fts),e.event_id DESC LIMIT ?",
                (" AND ".join(f'"{term}"' for term in terms), *params, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
    fallback = not rows
    if fallback:
        literal = re.sub(r"([\\%_])", r"\\\1", query)
        rows = con.execute(
            "SELECT e.event_id FROM conversation_events e "
            f"WHERE (e.content LIKE ? ESCAPE '\\' OR e.source_ref LIKE ? ESCAPE '\\'){where} "
            "ORDER BY e.event_id DESC LIMIT ?",
            (f"%{literal}%", f"%{literal}%", *params, limit),
        ).fetchall()
    return fallback, [int(row["event_id"]) for row in rows]


def get_range(
    repo: Path | str, *, thread_id: str, around_event_id: int,
    before: int = 5, after: int = 5,
    roles: Sequence[str] | None = None, event_types: Sequence[str] | None = None,
    exclude_event_types: Sequence[str] | None = None, since: str = "",
    cursor: str = "", full: bool = False, max_bytes: int = REPLY_MAX_BYTES,
) -> dict[str, Any]:
    """Events of one thread around a center, oldest first, as excerpts.

    ``before`` and ``after`` count events that pass the filters, and the center is filtered
    like any other row. ``full``, or a range of the center alone, adds the whole bodies.
    """
    if not feature_settings.enabled(repo, "context_graph"):
        return feature_settings.disabled_result("context_graph")
    thread_id = _token(thread_id, "thread_id")
    if isinstance(around_event_id, bool) or not isinstance(around_event_id, int) or around_event_id < 1:
        raise ContextGraphError("invalid_around_event_id")
    before = max(0, min(int(before), MAX_RANGE_SIDE))
    after = max(0, min(int(after), MAX_RANGE_SIDE))
    full = bool(full) or before == after == 0
    con, _repo_id = _connect(repo, read_only=True)
    try:
        if con.execute(
            "SELECT 1 FROM conversation_events WHERE event_id=? AND thread_id=?",
            (around_event_id, thread_id),
        ).fetchone() is None:
            return {"ok": False, "error": "event_not_found", "events": []}
        where, params = _event_filter(
            con, roles=roles, event_types=event_types,
            exclude_event_types=exclude_event_types, since=since, thread_id=thread_id,
        )
        binding = _cursor_binding("range", [thread_id, around_event_id], where, params)

        def ids_where(condition: str, values: tuple[int, ...], order: str, limit: int) -> list[int]:
            return [int(row["event_id"]) for row in con.execute(
                f"SELECT e.event_id FROM conversation_events e WHERE {condition}{where} "
                f"ORDER BY e.event_id {order} LIMIT ?", (*values, *params, limit),
            )]

        offset = 0
        if cursor:
            full, offset, position = _decode_cursor(cursor, binding)
            if len(position) != 2 or not all(map(_is_row_id, position)):
                raise ContextGraphError("invalid_cursor")
            ids = ids_where(
                "e.event_id BETWEEN ? AND ?", (position[0], position[1]), "ASC", 2 * MAX_RANGE_SIDE + 1
            )
        else:
            ids = [
                *ids_where("e.event_id<?", (around_event_id,), "DESC", before)[::-1],
                *ids_where("e.event_id=?", (around_event_id,), "ASC", 1),
                *ids_where("e.event_id>?", (around_event_id,), "ASC", after),
            ]
        return _fill_reply(
            {"ok": True, "thread_id": thread_id, "center_event_id": around_event_id},
            "events", ids, lambda event_id: _load_event(con, event_id),
            # The window's last id stays in the cursor, so a later page never grows past it.
            lambda index, at: _encode_cursor(binding, full, at, [ids[index], ids[-1]]),
            full=full, offset=offset, max_bytes=max_bytes,
        )
    except sqlite3.Error as exc:
        raise storage_failure("context_graph_range_failed", exc) from exc
    finally:
        con.close()


MAX_COUNT_THREADS = 50


def thread_event_counts(
    repo: Path | str, thread_ids: list[str], *, event_type: str
) -> dict[str, int]:
    """Rows of ``event_type`` per thread, from ONE read-only ``GROUP BY`` over at most 50 threads.

    NF-2026-02532: a thread with no row is absent from the result; a missing ledger table
    is an empty one. Every other storage failure raises :class:`ContextGraphError`.
    """
    if len(thread_ids) > MAX_COUNT_THREADS:
        raise ContextGraphError("too_many_threads")
    threads = [_token(thread_id, "thread_id") for thread_id in thread_ids]
    event_type = _token(event_type, "event_type")
    if not threads:
        return {}
    con, _repo_id = _connect(repo, read_only=True)
    try:
        table = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_events'"
        ).fetchone()
        if table is None:
            return {}
        marks = ",".join("?" for _ in threads)
        rows = con.execute(
            "SELECT thread_id, COUNT(*) AS rows_found FROM conversation_events "
            f"WHERE event_type=? AND thread_id IN ({marks}) GROUP BY thread_id",
            (event_type, *threads),
        ).fetchall()
        return {str(row["thread_id"]): int(row["rows_found"]) for row in rows}
    except sqlite3.Error as exc:
        raise storage_failure("context_graph_counts_failed", exc) from exc
    finally:
        con.close()


def related(
    repo: Path | str, *, node_id: str, limit: int = 20,
    roles: Sequence[str] | None = None, event_types: Sequence[str] | None = None,
    exclude_event_types: Sequence[str] | None = None, since: str = "", thread_id: str = "",
    cursor: str = "", max_bytes: int = REPLY_MAX_BYTES,
) -> dict[str, Any]:
    """Relations of one node, newest source event first, each with that event's identity and excerpt.

    The filters select on the source event. Its whole body is read with :func:`get_range`.
    """
    if not feature_settings.enabled(repo, "context_graph"):
        return feature_settings.disabled_result("context_graph")
    node_id = _bounded(node_id, "node_id", 512)
    limit = max(1, min(int(limit), MAX_RESULTS))
    con, _repo_id = _connect(repo, read_only=True)
    try:
        where, params = _event_filter(
            con, roles=roles, event_types=event_types,
            exclude_event_types=exclude_event_types, since=since, thread_id=thread_id,
        )
        binding = _cursor_binding("related", [node_id], where, params)
        resume, resume_params = "", []
        if cursor:
            _full, _offset, position = _decode_cursor(cursor, binding)
            if (
                len(position) != 3 or not _is_row_id(position[0])
                or not isinstance(position[1], str) or not _is_row_id(position[2])
            ):
                raise ContextGraphError("invalid_cursor")
            # One event asserts several edges, so the edge id breaks the tie.
            resume = " AND (g.source_event_id,g.edge_id) <= (?,?)"
            resume_params = position[:2]
            limit = max(1, min(position[2], MAX_RESULTS))
        edges = con.execute(
            "SELECT g.edge_id,g.src_node_id,g.relation,g.dst_node_id,g.source_event_id,"
            "s.node_type AS src_type,s.label AS src_label,d.node_type AS dst_type,d.label AS dst_label,"
            "g.source_event_id AS event_id,e.thread_id,e.role,e.event_type,e.occurred_at,"
            "COALESCE(length(CAST(e.content AS BLOB)),0) AS content_bytes,"
            "COALESCE(substr(e.content,1,?),'') AS excerpt "
            "FROM context_edges g LEFT JOIN context_nodes s ON s.node_id=g.src_node_id "
            "LEFT JOIN context_nodes d ON d.node_id=g.dst_node_id "
            "LEFT JOIN conversation_events e ON e.event_id=g.source_event_id "
            f"WHERE (g.src_node_id=? OR g.dst_node_id=?){where}{resume} "
            "ORDER BY g.source_event_id DESC,g.edge_id DESC LIMIT ?",
            (EXCERPT_CHARS + 1, node_id, node_id, *params, *resume_params, limit),
        ).fetchall()

        def load(edge: sqlite3.Row) -> tuple[dict[str, Any], str]:
            row = dict(edge)
            del row["edge_id"]
            row["excerpt"] = _excerpt(str(row["excerpt"]))
            return row, ""

        return _fill_reply(
            {"ok": True, "node_id": node_id}, "relations", edges, load,
            lambda index, offset: _encode_cursor(
                binding, False, offset,
                [edges[index]["source_event_id"], edges[index]["edge_id"], len(edges) - index],
            ),
            max_bytes=max_bytes,
        )
    except sqlite3.Error as exc:
        raise storage_failure("context_graph_related_failed", exc) from exc
    finally:
        con.close()


__all__ = [
    "ContextGraphError", "REPLY_MAX_BYTES", "ReplyBudget", "SCHEMA", "SCHEMA_ID", "append_event",
    "append_events",
    "append_session_document_in_transaction", "ensure_schema", "get_range",
    "is_test_provider", "is_valid_token", "json_bytes", "rebuild_projection", "record_followup",
    "related", "remove_claude_fork_duplicates", "search", "status", "thread_event_counts",
]
