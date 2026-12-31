"""Package-local canonical callback outbox/batch store.

Self-contained port of the callback outbox/batch primitives ``CallbackBridge``
needs (originally ``AITools/taskdb.py``) into the standalone ``aiworkhub``
package. This module never imports ``AITools/taskdb.py`` or any other
repository-root-relative module: a packaged VSIX runtime with no ``AITools``
directory anywhere on ``sys.path`` still has full callback delivery.

The durable outbox/batch tables live in the SAME canonical, repo-local
``.aiworkhub/tasking/task_queue.sqlite`` that ``task_store.py`` resolves
through the storage registry (``resolve_db_path`` below) -- never a second,
fallback database. Existing ``callback_outbox``/``callback_batches`` rows and
schema (created by a pre-existing ``task_store.SCHEMA`` or a legacy
``AITools/taskdb.py`` install sharing the same file) are upgraded additively
by :func:`init_db`; a pending row is never deleted or rewritten by that
upgrade.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

from . import db_writer
from . import task_fsm
from . import task_store
from . import tool_guard_hook
from .route_identity import MANAGER_PROVIDERS

SCHEMA_ID = "aiworkhub.callback_store.v1"

# Bounded batch size: coalesces all currently-eligible pending rows for one
# origin_thread_id into a single Codex/Claude turn (see B402 -- eight
# near-simultaneous review_ready events previously produced up to eight
# separate turns/dead letters).
DEFAULT_CALLBACK_BATCH_MAX_MEMBERS = 25

CALLBACK_ELIGIBLE_TRANSITIONS: frozenset[str] = task_fsm.TERMINAL_CALLBACK_CLASSES

# NF-2026-02739: the episode namespace of a decision-outcome wake -- the outcome
# of a decision that finished after the manager's tool call returned (a detached
# accept job). Such a row announces a decision already made, not the card's
# current review state, so it stays deliverable while its task row exists,
# whatever the card's status or claim epoch now is (``_outbox_member_deliverable``).
DECISION_OUTCOME_EPISODE_PREFIX = "decision_outcome:"


def decision_outcome_episode(job_id: str, run_token: str) -> str:
    """The episode of one decision-outcome wake: one per job run, never deduplicated."""
    return f"{DECISION_OUTCOME_EPISODE_PREFIX}{job_id}:{run_token}"

# Codex and Claude keep their own outbox rows. Manager Chat is a second
# destination, not a replacement, until that mux is removed.
MANAGER_CHAT_PROVIDER = "manager_chat"
_CALLBACK_PROVIDERS = MANAGER_PROVIDERS | {""}
# NF-2026-00240: OpenCode manages through the callback mailbox only
# (manager_mailbox verifies its route). route_identity's registry, which the
# coordinator route key validates, does not carry it, so the store extends that
# one registry here instead of restating it. Every callback-row provider check
# (enqueue, seed, peek, lanes, adoption) reads these two sets.
OPENCODE_PROVIDER = "opencode"
CALLBACK_MANAGER_PROVIDERS: frozenset[str] = MANAGER_PROVIDERS | {OPENCODE_PROVIDER}
_CALLBACK_ROW_PROVIDERS = CALLBACK_MANAGER_PROVIDERS | {""}
# The providers that own their own outbox lane. Manager Chat mirrors them, so
# it is never a source to mirror from or to adopt away (NF-2026-00843).
_LANE_PROVIDERS: tuple[str, ...] = tuple(sorted(CALLBACK_MANAGER_PROVIDERS - {MANAGER_CHAT_PROVIDER}))
_LANE_PROVIDER_PLACEHOLDERS = ", ".join("?" for _ in _LANE_PROVIDERS)
_MANAGER_CHAT_SESSION_RE = re.compile(r"^mls-[0-9a-f]{32}$", re.I)

# A Manager Chat conversation is the seat only while it is in use: an active
# record nobody has touched for this long is a leftover, not the manager (a
# one-turn console test stayed the seat for two days on 0.12.1). A stamp counts
# as activity when now - LEASE <= stamp <= now + CLOCK_SKEW. The skew tolerates
# a writer whose clock runs a little ahead; a stamp further ahead than that is a
# wrong clock, and with no upper bound it would hold the seat until real time
# caught up with it.
MANAGER_CHAT_SEAT_LEASE = timedelta(hours=12)
MANAGER_CHAT_SEAT_CLOCK_SKEW = timedelta(minutes=5)
# How long the seed, the claim and the peek hold back a review card whose manager
# wake was deferred to a quality-review chain that does not exist yet
# (NF-2026-01220). Past this the manager is woken anyway, so a chain that is
# never created cannot strand the card.
DEFERRED_REVIEW_WAKE_GRACE = timedelta(minutes=30)
# NF-2026-02820: a live chain holds the wake past the grace, until it finishes or
# dies. This ceiling is the last resort for a chain stuck in pending/leased.
DEFERRED_REVIEW_LIVE_CHAIN_CEILING = timedelta(hours=4)
_MANAGER_CHAT_ACTIVITY_FIELDS = ("last_turn_at", "updated_at", "created_at")
# ``manager_loop.SessionStore.append_event`` logs each event as one ASCII-escaped JSON line
# and keeps it at or below ``manager_loop.MAX_EVENT_LINE_BYTES`` (this tail minus one):
# escaping can grow a field up to 6x, so a line that would pass the cap has every field bound
# halved until it fits (NF-2026-01233). A tail of this size therefore always holds the newest
# line whole. That writer is not in this module, so
# ``test_manager_chat_event_tail_holds_the_longest_line_the_writer_can_log`` pins the bound.
_MANAGER_CHAT_EVENT_TAIL_BYTES = 512 * 1024

CALLBACK_OUTBOX_STATES: tuple[str, ...] = (
    "pending", "inflight", "delivered", "dead_letter", "superseded",
)
CALLBACK_BATCH_STATES: tuple[str, ...] = CALLBACK_OUTBOX_STATES


class CallbackStoreError(RuntimeError):
    """Bounded, non-sensitive callback store failure details. Fail closed."""

    __slots__ = ("_category", "_reason")

    _category: str
    _reason: str

    def __init__(self, category: str, reason: str) -> None:
        safe_category = _sanitize_error_category(category)
        safe_reason = _sanitize_error_reason(reason)
        super().__init__(f"{safe_category}: {safe_reason}")
        self._category = safe_category
        self._reason = safe_reason

    def __setattr__(self, name: str, value: object) -> None:
        if name in {"_category", "_reason"} and hasattr(self, name):
            raise AttributeError(f"{name[1:]} is immutable")
        super().__setattr__(name, value)

    @property
    def category(self) -> str:
        """The bounded failure class; immutable after construction."""
        return self._category

    @property
    def reason(self) -> str:
        """The bounded public reason; immutable after construction."""
        return self._reason


class CallbackStoreNotReadyError(CallbackStoreError):
    """The canonical repository-local task queue is not initialized/ready."""

    def __init__(self, reason: str) -> None:
        super().__init__(_NOT_READY_CATEGORY, reason)


_SAFE_ERROR_TOKEN = re.compile(r"[a-z][a-z0-9_]{0,79}")
_ERROR_CATEGORY_FALLBACK = "callback_store_error"
_READINESS_REASON_FALLBACK = "storage_readiness_unavailable"
_WAL_CATEGORY = "callback_store_wal_setup"
_WAL_LOCK_EXHAUSTED_REASON = "wal_lock_retry_exhausted"
_WAL_OPERATION_FAILED_REASON = "wal_operation_failed"
_NOT_READY_CATEGORY = "callback_store_not_ready"


def _sanitize_error_category(value: object) -> str:
    candidate = str(value).strip().lower()
    if _SAFE_ERROR_TOKEN.fullmatch(candidate):
        return candidate
    return _ERROR_CATEGORY_FALLBACK


def _sanitize_error_reason(value: object) -> str:
    """Keep only canonical identifiers; never publish SQLite/path/payload text."""
    candidate = str(value).strip().lower()
    if _SAFE_ERROR_TOKEN.fullmatch(candidate):
        return candidate
    return _READINESS_REASON_FALLBACK


def _close_db_quietly(conn: sqlite3.Connection | None) -> None:
    if conn is not None:
        try:
            conn.close()
        except Exception:
            # Cleanup must never replace the bounded primary error selected by
            # open_db. In particular, mocked/drained sqlite connections can
            # fail during close with sensitive driver details.
            pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def resolve_db_path(repo: str | Path) -> Path:
    """Resolve the SAME canonical ``.aiworkhub/tasking/task_queue.sqlite``
    ``task_store.py`` uses, through the storage registry. Raises
    :class:`CallbackStoreNotReadyError` (never a silent fallback/second
    database) if the repository is not initialized/ready."""
    readiness = task_store.storage_readiness(repo)
    if not readiness.ready:
        raise CallbackStoreNotReadyError(readiness.reason)
    return Path(readiness.canonical_db)


def _wal_setup_error(exc: sqlite3.OperationalError, locked: bool) -> CallbackStoreError:
    """The bounded error ``open_db`` raises for a failed WAL pragma (never driver text)."""
    return CallbackStoreError(
        _WAL_CATEGORY, _WAL_LOCK_EXHAUSTED_REASON if locked else _WAL_OPERATION_FAILED_REASON
    )


def open_db(path: Path) -> sqlite3.Connection:
    # The shared opener leases, connects and sets WAL; a locked pragma retries
    # WITHOUT holding the lease through the backoff sleep.
    conn: sqlite3.Connection | None = None
    try:
        try:
            conn = task_store._open_leased_wal(
                path,
                isolation_level="",
                busy_timeout_ms=5000,
                factory=db_writer._LeasedConnection,
                wal_error=_wal_setup_error,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.OperationalError:
            raise CallbackStoreError(_WAL_CATEGORY, _WAL_OPERATION_FAILED_REASON) from None
        return conn
    except Exception:
        _close_db_quietly(conn)
        raise


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row["name"] == column for row in rows)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    """Read-only presence check; never creates anything."""
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (table,)
        ).fetchone()
        is not None
    )

# The columns ``_ensure_callback_outbox_table`` adds to an older database. One
# definition: the migration and ``callback_poll_write_reason`` (the read-only
# "is the schema already current" check, NF-2026-03368) both read this tuple.
_CALLBACK_OUTBOX_MIGRATED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("provider", "TEXT NOT NULL DEFAULT ''"),
    ("episode_id", "TEXT NOT NULL DEFAULT '0'"),
    ("event_id", "TEXT NOT NULL DEFAULT ''"),
    ("request_id", "TEXT NOT NULL DEFAULT ''"),
    ("batch_id", "TEXT NOT NULL DEFAULT ''"),
    ("attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("recovery_count", "INTEGER NOT NULL DEFAULT 0"),
    ("last_error", "TEXT NOT NULL DEFAULT ''"),
    ("lease_id", "TEXT NOT NULL DEFAULT ''"),
    ("lease_expires_at", "TEXT NOT NULL DEFAULT ''"),
)


def _ensure_callback_outbox_table(conn: sqlite3.Connection) -> None:
    """Idempotent, fail-closed migration: create/upgrade callback_outbox.

    Dedup scope is per CLAIM/REVIEW EPISODE, not per task lifetime, using
    (task_id, transition, origin_thread_id, episode_id, request_id). Legacy
    databases may also carry the equivalent table-level UNIQUE constraint;
    fresh databases enforce the same identity in ``enqueue_callback``'s
    atomic INSERT...SELECT predicate."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS callback_outbox (
          outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
          task_id TEXT NOT NULL,
          provider TEXT NOT NULL DEFAULT '',
          origin_thread_id TEXT NOT NULL DEFAULT '',
          transition TEXT NOT NULL DEFAULT '',
          episode_id TEXT NOT NULL DEFAULT '0',
          event_id TEXT NOT NULL DEFAULT '',
          request_id TEXT NOT NULL DEFAULT '',
          state TEXT NOT NULL DEFAULT 'pending',
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          attempts INTEGER NOT NULL DEFAULT 0,
          recovery_count INTEGER NOT NULL DEFAULT 0,
          last_error TEXT NOT NULL DEFAULT '',
          lease_id TEXT NOT NULL DEFAULT '',
          lease_expires_at TEXT NOT NULL DEFAULT '',
          batch_id TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.commit()
    for column, ddl in _CALLBACK_OUTBOX_MIGRATED_COLUMNS:
        if not _column_exists(conn, "callback_outbox", column):
            try:
                conn.execute(f"ALTER TABLE callback_outbox ADD COLUMN {column} {ddl}")
            except sqlite3.OperationalError as exc:
                # Two extension/dispatcher clients may initialize the same
                # repo immediately after reload. Both can observe a missing
                # column before one wins ALTER TABLE. The loser's duplicate
                # is success only after the column is independently visible;
                # every other schema/database error remains fail-closed.
                if "duplicate column name" not in str(exc).lower() or not _column_exists(
                    conn, "callback_outbox", column
                ):
                    raise
    conn.commit()
    conn.execute(task_store.CALLBACK_OUTBOX_STATE_INDEX_SQL)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_callback_outbox_batch_id ON callback_outbox(batch_id)")
    conn.commit()


# The columns ``_ensure_callback_batches_table`` adds to an older database
# (shared with ``callback_poll_write_reason``, like the outbox tuple above).
_CALLBACK_BATCHES_MIGRATED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("provider", "TEXT NOT NULL DEFAULT ''"),
    ("attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("last_error", "TEXT NOT NULL DEFAULT ''"),
    ("lease_id", "TEXT NOT NULL DEFAULT ''"),
    ("lease_expires_at", "TEXT NOT NULL DEFAULT ''"),
    ("member_count", "INTEGER NOT NULL DEFAULT 0"),
    ("not_before_at", "TEXT NOT NULL DEFAULT ''"),
    ("hard_failure_count", "INTEGER NOT NULL DEFAULT 0"),
    ("last_failure_kind", "TEXT NOT NULL DEFAULT ''"),
    # NF-2026-01201: the lease ``_reclaim_expired_batches`` cleared, kept
    # so a late ack can be told apart from a foreign/superseded one.
    ("expired_lease_id", "TEXT NOT NULL DEFAULT ''"),
    # NF-2026-02703: why a decision settled this delivered batch (empty
    # for an ordinary ack), so a late explicit ack is ``already_settled``.
    ("settled_reason", "TEXT NOT NULL DEFAULT ''"),
)


def _ensure_callback_batches_table(conn: sqlite3.Connection) -> None:
    """Idempotent migration: create/upgrade callback_batches.

    One row per coalesced delivery batch: durable batch identity/lease/
    attempts live here so N member outbox rows transition together (bulk
    UPDATE by batch_id) instead of per-row lease bookkeeping."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS callback_batches (
          batch_id TEXT PRIMARY KEY,
          provider TEXT NOT NULL DEFAULT '',
          origin_thread_id TEXT NOT NULL DEFAULT '',
          state TEXT NOT NULL DEFAULT 'pending',
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          attempts INTEGER NOT NULL DEFAULT 0,
          last_error TEXT NOT NULL DEFAULT '',
          lease_id TEXT NOT NULL DEFAULT '',
          lease_expires_at TEXT NOT NULL DEFAULT '',
          member_count INTEGER NOT NULL DEFAULT 0,
          not_before_at TEXT NOT NULL DEFAULT '',
          hard_failure_count INTEGER NOT NULL DEFAULT 0,
          last_failure_kind TEXT NOT NULL DEFAULT '',
          expired_lease_id TEXT NOT NULL DEFAULT '',
          settled_reason TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.commit()
    for column, ddl in _CALLBACK_BATCHES_MIGRATED_COLUMNS:
        if not _column_exists(conn, "callback_batches", column):
            try:
                conn.execute(f"ALTER TABLE callback_batches ADD COLUMN {column} {ddl}")
            except sqlite3.OperationalError as exc:
                # Reload/activation can initialize the same repository from
                # the extension child and dispatcher thread concurrently.
                # Both may observe the pre-migration schema before one wins
                # ALTER TABLE.  The loser's duplicate-column error is a
                # successful convergence only when the column is now really
                # visible; every other database error remains fail-closed.
                if "duplicate column name" not in str(exc).lower() or not _column_exists(
                    conn, "callback_batches", column
                ):
                    raise
    conn.commit()
    conn.execute(task_store.CALLBACK_BATCHES_STATE_INDEX_SQL)
    conn.commit()


def _ensure_tasks_origin_thread_column(conn: sqlite3.Connection) -> None:
    if _column_exists(conn, "tasks", "origin_thread_id"):
        return
    try:
        conn.execute("ALTER TABLE tasks ADD COLUMN origin_thread_id TEXT NOT NULL DEFAULT ''")
    except sqlite3.OperationalError:
        # Another repository-bound dispatcher may have completed the same
        # additive migration after our PRAGMA check.  Treat only that exact
        # converged schema as success; every other migration error remains
        # fail-closed.
        if not _column_exists(conn, "tasks", "origin_thread_id"):
            raise
    conn.commit()


# ponytail: liveness is "the seat waited within this window"; an idle but live
# manager seat that stops waiting longer than this has its review backlog
# adopted by whichever same-provider seat waits next. Upgrade path: an explicit
# seat heartbeat/close signal instead of wait-loop stamps.
ROUTE_LIVE_WINDOW = timedelta(minutes=15)


def _ensure_callback_route_seen_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS callback_route_seen (
          provider TEXT NOT NULL,
          origin_thread_id TEXT NOT NULL,
          last_seen_at TEXT NOT NULL,
          PRIMARY KEY (provider, origin_thread_id)
        )
        """
    )
    conn.commit()


def _record_route_origin_seen(conn: sqlite3.Connection, provider: str, origin_thread_id: str) -> None:
    """Upsert the last-seen stamp of one verified (provider, origin) route."""
    _ensure_callback_route_seen_table(conn)
    now = utc_now()
    conn.execute(
        "INSERT INTO callback_route_seen(provider, origin_thread_id, last_seen_at) VALUES (?, ?, ?) "
        "ON CONFLICT(provider, origin_thread_id) DO UPDATE SET last_seen_at=excluded.last_seen_at",
        (provider, origin_thread_id, now),
    )
    conn.commit()


def _route_origin_last_seen(
    conn: sqlite3.Connection, provider: str, origin_thread_id: str, *, readonly: bool = False,
) -> datetime | None:
    """The one read of a (provider, origin) route's last-seen stamp.

    None when the route was never stamped or the stamp is unparseable. With
    ``readonly`` a missing stamp table is read as no stamp and never created
    (NF-2026-01903)."""
    if readonly:
        if not _table_exists(conn, "callback_route_seen"):
            return None
    else:
        _ensure_callback_route_seen_table(conn)
    row = conn.execute(
        "SELECT last_seen_at FROM callback_route_seen WHERE provider=? AND origin_thread_id=?",
        (provider, origin_thread_id),
    ).fetchone()
    return _parse_instant(row[0]) if row is not None else None


def route_origin_last_seen_age_seconds(
    conn: sqlite3.Connection, provider: str, origin_thread_id: str,
) -> float | None:
    """Seconds since ``origin_thread_id`` last waited; None when never seen.

    Read-only. Shares :func:`_route_origin_last_seen` with the liveness test,
    so the age a blocked wait reports is the age that test judged."""
    seen_at = _route_origin_last_seen(
        conn, str(provider or "").strip().lower(), str(origin_thread_id or "").strip(), readonly=True,
    )
    if seen_at is None:
        return None
    return round(max(0.0, (datetime.now(timezone.utc) - seen_at).total_seconds()), 1)


def _route_origin_seen_recently(
    conn: sqlite3.Connection,
    provider: str,
    origin_thread_id: str,
    cache: dict[str, bool],
    *,
    readonly: bool = False,
) -> bool:
    """True when ``origin_thread_id`` waited within ROUTE_LIVE_WINDOW.

    Absent or unparseable stamps are not liveness evidence: the origin counts
    as gone and its backlog may be adopted (reload recovery). ``readonly``
    never creates the stamp table (NF-2026-01903): a missing table reads as
    no stamp."""
    if origin_thread_id in cache:
        return cache[origin_thread_id]
    seen_at = _route_origin_last_seen(conn, provider, origin_thread_id, readonly=readonly)
    live = seen_at is not None and datetime.now(timezone.utc) - seen_at < ROUTE_LIVE_WINDOW
    cache[origin_thread_id] = live
    return live


def _seed_callback_request_identity(card: dict[str, Any]) -> tuple[str, str]:
    """(request_id, event_id) recoverable from a card, '' when unknown.

    The card's launch_request_id wins; otherwise the request id recorded in
    its terminal evidence. Seeding never depends on these: members also match
    by task id."""
    terminal_review = card.get("terminal_review")
    terminal_review = terminal_review if isinstance(terminal_review, dict) else {}
    evidence = terminal_review.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    request_id = ""
    for candidate in (
        card.get("launch_request_id"),
        evidence.get("request_id"),
        terminal_review.get("request_id"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            request_id = candidate.strip()
            break
    event_id = ""
    for candidate in (evidence.get("event_id"), terminal_review.get("event_id")):
        if isinstance(candidate, str) and candidate.strip():
            event_id = candidate.strip()
            break
    return request_id, event_id


def init_db(conn: sqlite3.Connection) -> None:
    """Ensure every table/column this module needs exists, additively.
    Never drops or rewrites an existing row -- see module docstring."""
    conn.executescript(task_store.SCHEMA)
    conn.commit()
    _ensure_tasks_origin_thread_column(conn)
    _ensure_callback_outbox_table(conn)
    _ensure_callback_batches_table(conn)


def append_event(
    conn: sqlite3.Connection, task_id: str, event: str, runner: str, payload: dict | None = None,
) -> None:
    conn.execute(
        "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
        (task_id, event, runner, json.dumps(payload or {}, ensure_ascii=False, sort_keys=True), utc_now()),
    )
    conn.commit()


def task_count(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()
    return int(row["n"])


def origin_thread_bound_count(conn: sqlite3.Connection, *, migrate: bool = True) -> int:
    if migrate:
        _ensure_tasks_origin_thread_column(conn)
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM tasks WHERE origin_thread_id IS NOT NULL AND origin_thread_id != ''"
    ).fetchone()
    return int(row["n"])


def read_origin_thread(conn: sqlite3.Connection, task_id: str) -> str | None:
    _ensure_tasks_origin_thread_column(conn)
    row = conn.execute("SELECT origin_thread_id FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        return None
    return row["origin_thread_id"] or None


def bind_task_origin(conn: sqlite3.Connection, task_id: str, origin_thread_id: str) -> bool:
    """NF-2026-03254: file one task on the verified manager that launched it.

    A launch or relaunch by a verified manager makes that manager the task's
    callback owner, so the next terminal callback goes to whoever launched
    last. Writes the ``tasks.origin_thread_id`` column and the card's
    ``origin_thread_id`` together, on the caller's transaction (no commit
    here). Idempotent: True only when something changed; a blank origin or an
    unknown task changes nothing. Review/release transitions never call this:
    they keep the persisted origin immutable.
    """
    origin = str(origin_thread_id or "").strip()
    if not origin:
        return False
    _ensure_tasks_origin_thread_column(conn)
    row = conn.execute(
        "SELECT origin_thread_id, card_json FROM tasks WHERE task_id=?", (task_id,)
    ).fetchone()
    if row is None:
        return False
    try:
        card = json.loads(row["card_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        card = {}
    if not isinstance(card, dict):
        card = {}
    if str(row["origin_thread_id"] or "") == origin and str(card.get("origin_thread_id") or "") == origin:
        return False
    card["origin_thread_id"] = origin
    conn.execute(
        "UPDATE tasks SET origin_thread_id=?, card_json=? WHERE task_id=?",
        (origin, json.dumps(card, ensure_ascii=False, sort_keys=True), task_id),
    )
    return True


def current_claim_episode(conn: sqlite3.Connection, task_id: str) -> str:
    """The task's current claim/review episode id (``card.claim_epoch``).
    Legacy cards without the field are episode '0'."""
    row = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        return "0"
    try:
        card = json.loads(row["card_json"])
    except (TypeError, json.JSONDecodeError):
        return "0"
    return str(card.get("claim_epoch") or 0)


def _callback_outbox_row_defect(
    task_id: str, transition: str, event_id: str, request_id: str,
) -> str:
    """Named structural defect for an outbox row, or '' when well-formed.

    A malformed row is dead-lettered rather than enqueued so it stays visible
    for audited recovery instead of being silently written as pending work a
    delivery worker can never route (a blank task id) or trust."""
    if not str(task_id or "").strip():
        return "task_id_blank"
    for label, value in (
        ("task_id", task_id),
        ("transition", transition),
        ("event_id", event_id),
        ("request_id", request_id),
    ):
        if "\x00" in str(value or ""):
            return f"{label}_control_character"
    if len(str(task_id)) > 512:
        return "task_id_too_long"
    return ""


def _dead_letter_malformed_outbox_row(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    provider: str,
    origin_thread_id: str,
    transition: str,
    episode_id: str,
    event_id: str,
    request_id: str,
    error: str,
) -> None:
    """Record a malformed outbox row as dead_letter instead of enqueuing it."""
    now = utc_now()
    try:
        conn.execute(
            """
            INSERT INTO callback_outbox(
              task_id, provider, origin_thread_id, transition, episode_id, event_id,
              request_id, state, created_at, updated_at, last_error
            ) VALUES(?, ?, ?, ?, ?, ?, ?, 'dead_letter', ?, ?, ?)
            """,
            (
                task_id, provider, origin_thread_id, transition, episode_id,
                event_id, request_id, now, now, str(error)[:500],
            ),
        )
        conn.commit()
    except sqlite3.Error:
        # This function owns the transaction it started on the caller's
        # shared connection. If the dead-letter insert fails, never return
        # or raise with that connection still holding an aborted or open
        # write transaction -- the next writer would inherit it. This is the
        # identical invariant ``enqueue_callback`` states for its own insert.
        conn.rollback()
        raise


def _row_value(row: Any, key: str, index: int) -> str:
    if row is None:
        return ""
    if isinstance(row, sqlite3.Row):
        return str(row[key] or "")
    try:
        return str(row[key] or "")
    except (KeyError, TypeError, IndexError):
        return str(row[index] or "")


def _main_database_file(conn: sqlite3.Connection) -> str:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return ""
    for row in rows:
        name = _row_value(row, "name", 1)
        file = _row_value(row, "file", 2)
        if name == "main" and file:
            return file
    return ""


def _parse_instant(value: Any) -> datetime | None:
    """``value`` as an aware UTC datetime, or ``None`` when it is not an ISO-8601 string."""

    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _manager_chat_last_event_at(
    state_dir: Path | None, session_id: str, *, not_after: datetime
) -> datetime | None:
    """When the newest event in one Manager Chat session's log happened, else ``None``.

    The session record only carries ``created_at``, but every turn appends to
    ``events/<id>.jsonl``, so that log's last ``at`` is the last real activity.
    Only the last ``_MANAGER_CHAT_EVENT_TAIL_BYTES`` are read; the writer's line
    bound (see that constant) keeps the newest line whole inside them. A line
    that is not a timestamped event is skipped, and so is one stamped after
    ``not_after``: an event from the future is a wrong clock, not activity, and
    must not stand in for the real last one. A tail with no such line, a log
    whose last line outgrew the tail included, yields ``None``: no activity, so
    no seat.
    """

    if state_dir is None or not _MANAGER_CHAT_SESSION_RE.fullmatch(session_id):
        return None
    log = state_dir / "events" / f"{session_id}.jsonl"
    try:
        size = log.stat().st_size
        with log.open("rb") as handle:
            handle.seek(max(0, size - _MANAGER_CHAT_EVENT_TAIL_BYTES))
            tail = handle.read()
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        moment = _parse_instant(event.get("at")) if isinstance(event, dict) else None
        if moment is not None and moment <= not_after:
            return moment
    return None


def manager_chat_record_bound(record: Any) -> bool:
    """Whether one Manager Chat session record is active and pinned to a backend and model.

    The lease-free half of :func:`manager_chat_record_holds_seat`: a passive or
    closed conversation owns no route to answer on. A bound record that idled
    past the seat lease no longer holds the seat, but it still answers the
    callbacks of the cards it launched (the wake consumer in
    ``manager_loop_service``).
    """

    if not isinstance(record, dict):
        return False
    if str(record.get("status") or "") != "active":
        return False
    backend_id = str(record.get("backend_id") or "").strip()
    model = str(record.get("model") or "").strip()
    return bool(backend_id and model)


def manager_chat_record_holds_seat(
    record: Any, *, state_dir: Path | None = None, now: datetime | None = None
) -> bool:
    """Whether one Manager Chat session record is the manager seat right now.

    The one rule every reader shares: the callback origin here, the seat
    ``core`` reports, and the wake consumer in ``manager_loop_service``. A
    record holds the seat only when it is bound (:func:`manager_chat_record_bound`:
    ``active``, pinned to a backend and model -- a passive conversation has
    neither and owns no route to answer on), and used recently: one of ``last_turn_at``, ``updated_at`` or ``created_at``
    satisfies ``now - MANAGER_CHAT_SEAT_LEASE <= stamp <= now +
    MANAGER_CHAT_SEAT_CLOCK_SKEW``. When none does, the newest event in its log
    under ``state_dir`` (the ``manager_loop`` runtime directory) inside that same
    bound still counts. A stamp older than the lease is a leftover and one
    ahead of the skew is a wrong clock; neither keeps the seat, so a record
    with no such stamp and no such event is not the seat.
    """

    if not manager_chat_record_bound(record):
        return False
    current = now or datetime.now(timezone.utc)
    earliest = current - MANAGER_CHAT_SEAT_LEASE
    latest = current + MANAGER_CHAT_SEAT_CLOCK_SKEW
    stamps = (_parse_instant(record.get(field)) for field in _MANAGER_CHAT_ACTIVITY_FIELDS)
    if any(stamp is not None and earliest <= stamp <= latest for stamp in stamps):
        return True
    logged = _manager_chat_last_event_at(
        state_dir, str(record.get("session_id") or ""), not_after=latest
    )
    return logged is not None and logged >= earliest


def _active_manager_chat_session_from_conn(conn: sqlite3.Connection) -> str:
    """The selected Manager Chat session for this connection's repo, when it holds the seat.

    A closed, passive or long-idle record is not the seat
    (:func:`manager_chat_record_holds_seat`). Derived from the database file,
    never from an ambient repo env, so a test database cannot inherit the
    owner's live session.
    """

    db_file = _main_database_file(conn)
    if not db_file:
        return ""
    path = Path(db_file)
    if path.parent.name != "tasking" or path.parent.parent.name != ".aiworkhub":
        return ""
    selected_path = path.parent.parent / "runtime" / "manager_loop" / "selected.json"
    try:
        payload = json.loads(selected_path.read_text(encoding="utf-8"))
        session_id = str(payload.get("session_id") or "").strip() if isinstance(payload, dict) else ""
        if not _MANAGER_CHAT_SESSION_RE.fullmatch(session_id):
            return ""
        record = json.loads((selected_path.parent / "sessions" / f"{session_id}.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return ""
    if not isinstance(record, dict):
        return ""
    if str(record.get("session_id") or "") != session_id:
        return ""
    if not manager_chat_record_holds_seat(record, state_dir=selected_path.parent):
        return ""
    return session_id


def _is_uuid_origin(value: str) -> bool:
    """Whether ``value`` is a Codex/Claude thread UUID rather than an ``mls-`` session."""

    try:
        uuid.UUID(value)
    except (TypeError, ValueError, AttributeError):
        return False
    return True


def _card_manager_chat_owner(card: Any, row_origin: Any = "") -> str:
    """The Manager Chat session that launched one card, else ''.

    A card whose origin (its own, then the task row's) is a Codex/Claude UUID
    belongs to that creating session: no stamp moves it to Manager Chat.
    Otherwise its stamped ``manager_chat_session_id`` wins over an ``mls-`` or
    empty origin; else an ``mls-`` origin. Window ids and episode ids are not
    sessions.
    """

    if not isinstance(card, dict):
        card = {}
    origin = str(card.get("origin_thread_id") or row_origin or "").strip()
    if origin and _is_uuid_origin(origin):
        return ""
    stamped = str(card.get("manager_chat_session_id") or "").strip()
    if _MANAGER_CHAT_SESSION_RE.fullmatch(stamped):
        return stamped
    if _MANAGER_CHAT_SESSION_RE.fullmatch(origin):
        return origin
    return ""


def _manager_chat_owner_session(conn: sqlite3.Connection, task_id: str) -> str:
    """The Manager Chat session that launched ``task_id`` (:func:`_card_manager_chat_owner`), else ''."""

    try:
        row = conn.execute(
            "SELECT card_json, origin_thread_id FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
    except sqlite3.Error:
        return ""
    if row is None:
        return ""
    raw = _row_value(row, "card_json", 0)
    try:
        card = json.loads(raw) if raw else {}
    except (TypeError, json.JSONDecodeError):
        card = {}
    return _card_manager_chat_owner(card, _row_value(row, "origin_thread_id", 1))


def _callback_manager_chat_session(conn: sqlite3.Connection, task_id: str) -> str:
    """Where this task's Manager Chat copy should land.

    The session that launched the card wins (:func:`_manager_chat_owner_session`).
    Otherwise the selected session, when it still holds the seat.
    """

    return _manager_chat_owner_session(conn, task_id) or _active_manager_chat_session_from_conn(conn)


def manager_chat_callback_route(
    conn: sqlite3.Connection, task_id: str, provider: str, origin_thread_id: str
) -> tuple[str, str]:
    """The ``(provider, origin_thread_id)`` one terminal callback row is filed under.

    The single routing rule ``enqueue_callback`` and
    ``task_store.publish_manager_ready`` share. An ``mls-`` origin is a Manager
    Chat session, never a Codex/Claude thread, so it is filed as
    ``manager_chat``. A card a Manager Chat session launched (its stamped or
    ``mls-`` origin session, the owner half of
    :func:`_callback_manager_chat_session`) is filed on that session, so no lane
    manager can claim or rebind it first. Anything else keeps the caller's route.
    """

    route_provider = str(provider or "").strip().lower()
    route_origin = str(origin_thread_id or "").strip()
    # The launching session wins even over a different mls- origin (a rework
    # another session launched): the seed and the claim look for the row there.
    owner = _manager_chat_owner_session(conn, task_id)
    if owner:
        return MANAGER_CHAT_PROVIDER, owner
    if _MANAGER_CHAT_SESSION_RE.fullmatch(route_origin):
        return MANAGER_CHAT_PROVIDER, route_origin
    return route_provider, route_origin


def _mirror_candidate_rows(conn: sqlite3.Connection, session_id: str) -> list[Any]:
    """Pending lane rows of the cards ``session_id`` launched (the mirror's input).

    The one selection ``mirror_pending_to_manager_chat`` moves and
    ``callback_poll_write_reason`` only counts (NF-2026-03368). Read-only; a
    database error is raised, never read as "nothing to mirror"."""
    rows = conn.execute(
        "SELECT outbox_id, task_id, transition, episode_id, event_id, request_id "
        f"FROM callback_outbox WHERE state='pending' AND provider IN ({_LANE_PROVIDER_PLACEHOLDERS})",
        _LANE_PROVIDERS,
    ).fetchall()
    return [
        row for row in rows
        if _manager_chat_owner_session(conn, _row_value(row, "task_id", 1)) == session_id
    ]


def mirror_pending_to_manager_chat(conn: sqlite3.Connection, session_id: str) -> int:
    """Move still-pending Codex/Claude/Copilot rows of this session's own cards onto it.

    Only a card the session launched (:func:`_manager_chat_owner_session`) is
    mirrored. Once its Manager Chat copy exists the original lane row is
    settled (``superseded``, with its single recovery spent so no seed
    resurrects it), so exactly one consumer handles the callback. Returns how
    many copies were newly enqueued.
    """

    session_id = str(session_id or "").strip()
    if not _MANAGER_CHAT_SESSION_RE.fullmatch(session_id):
        return 0
    _ensure_callback_outbox_table(conn)
    try:
        rows = _mirror_candidate_rows(conn, session_id)
    except sqlite3.Error:
        return 0
    copied = 0
    for row in rows:
        task_id = _row_value(row, "task_id", 1)
        transition = _row_value(row, "transition", 2)
        episode_id = _row_value(row, "episode_id", 3)
        if enqueue_callback(
            conn,
            task_id,
            session_id,
            transition,
            provider=MANAGER_CHAT_PROVIDER,
            episode_id=episode_id,
            event_id=_row_value(row, "event_id", 4),
            request_id=_row_value(row, "request_id", 5),
        ):
            copied += 1
        _settle_mirrored_lane_row(conn, row[0], task_id, session_id, transition, episode_id)
    return copied


def _settle_mirrored_lane_row(
    conn: sqlite3.Connection,
    outbox_id: Any,
    task_id: str,
    session_id: str,
    transition: str,
    episode_id: str,
) -> bool:
    """Supersede one lane row whose Manager Chat copy exists; False when there is no copy."""

    try:
        copy = conn.execute(
            "SELECT 1 FROM callback_outbox WHERE task_id=? AND provider=? AND origin_thread_id=? "
            "AND transition=? AND episode_id=? LIMIT 1",
            (task_id, MANAGER_CHAT_PROVIDER, session_id, transition, episode_id),
        ).fetchone()
        if copy is None:
            return False
        settled = conn.execute(
            "UPDATE callback_outbox SET state='superseded', last_error='mirrored_to_manager_chat', "
            "recovery_count=MAX(recovery_count, 1), updated_at=? "
            "WHERE outbox_id=? AND state='pending'",
            (utc_now(), outbox_id),
        ).rowcount
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        return False
    if settled:
        append_event(
            conn,
            task_id,
            "callback_superseded",
            "",
            {"transition": transition, "reason": "mirrored_to_manager_chat", "session_id": session_id},
        )
    return bool(settled)


def enqueue_callback(
    conn: sqlite3.Connection,
    task_id: str,
    origin_thread_id: str,
    transition: str,
    *,
    provider: str = "",
    episode_id: str | None = None,
    event_id: str = "",
    request_id: str = "",
) -> bool:
    """Enqueue one durable outbox entry, exactly once per route, transition,
    and episode. Two DIFFERENT eligible transitions for the same task/route
    within a single claim episode (e.g. review_ready, then blocked when the
    reconciler damages the review workspace without bumping claim_epoch) are
    each their own wake and must each enqueue -- the dedup keys on transition
    too, never only (task, provider, route, episode)."""
    if transition not in CALLBACK_ELIGIBLE_TRANSITIONS:
        return False
    validated_thread = str(origin_thread_id or "").strip()
    validated_provider = str(provider or "").strip().lower()
    if validated_provider not in _CALLBACK_ROW_PROVIDERS and not _MANAGER_CHAT_SESSION_RE.fullmatch(validated_thread):
        return False
    if not validated_thread:
        return False
    # An mls- id is a Manager Chat session, never a Codex/Claude thread, and a
    # card a Manager Chat session launched is filed on that session: the one
    # routing rule publish_manager_ready shares (manager_chat_callback_route).
    validated_provider, validated_thread = manager_chat_callback_route(
        conn, str(task_id or ""), validated_provider, validated_thread
    )
    if validated_provider not in _CALLBACK_ROW_PROVIDERS:
        return False
    _ensure_callback_outbox_table(conn)
    # Validate the outbox schema before enqueue; a malformed row is
    # dead-lettered for audited recovery, never written as pending work.
    defect = _callback_outbox_row_defect(task_id, transition, event_id, request_id)
    if defect:
        _dead_letter_malformed_outbox_row(
            conn,
            task_id=str(task_id or ""),
            provider=validated_provider,
            origin_thread_id=validated_thread,
            transition=transition,
            episode_id=str(episode_id if episode_id is not None else "0"),
            event_id=event_id,
            request_id=request_id,
            error="malformed_callback_outbox_row:" + defect,
        )
        return False
    resolved_episode = episode_id if episode_id is not None else current_claim_episode(conn, task_id)
    now = utc_now()
    try:
        cur = conn.execute(
            """
            INSERT INTO callback_outbox(
              task_id, provider, origin_thread_id, transition, episode_id, event_id,
              request_id, state, created_at, updated_at
            )
            SELECT ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?
             WHERE NOT EXISTS (
               SELECT 1 FROM callback_outbox
                WHERE task_id=? AND provider=? AND origin_thread_id=?
                  AND transition=? AND episode_id=?
             )
            """,
            (
                task_id, validated_provider, validated_thread, transition,
                resolved_episode, event_id, request_id, now, now,
                task_id, validated_provider, validated_thread, transition, resolved_episode,
            ),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        return False
    except sqlite3.Error:
        # The caller owns the connection, but this function owns the
        # transaction it started. Never return/raise with that shared
        # connection still holding an aborted or open write transaction.
        conn.rollback()
        raise
    append_event(conn, task_id, "callback_enqueued", "", {"transition": transition, "episode_id": resolved_episode, "provider": validated_provider})
    # No Manager Chat copy of a lane row: a card a chat launched was filed on
    # it above, and one no chat launched stays with its lane manager alone, so
    # exactly one consumer handles each callback.
    return True


def _task_still_in_matching_terminal_state(
    conn: sqlite3.Connection, task_id: str, transition: str, episode_id: str,
) -> bool:
    """Is ``task_id`` STILL in the eligible review terminal state that
    produced ``transition``, right now? A task that was reject-review'd or
    reclaimed after this entry was enqueued no longer matches, and the
    caller must supersede rather than deliver a stale wake."""
    row = conn.execute("SELECT card_json, status, worker_status, archived_at FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        return False
    try:
        card = json.loads(row["card_json"]) if row["card_json"] else {}
    except (TypeError, json.JSONDecodeError):
        card = {}
    if not isinstance(card, dict):
        card = {}
    # ``card_json`` is the immutable task-card snapshot while the dedicated
    # lifecycle columns are the live canonical state.  Native task-engine
    # transitions update those columns directly, so a stale card-level
    # ``status``/``worker_status`` must never override the live row and make a
    # genuine review callback look superseded.
    merged = {**card, **dict(row)}
    current_status = task_store.canonical_status(merged)
    current_episode = str(card.get("claim_epoch") or 0)
    if current_episode != str(episode_id):
        return False
    # B921: ``task_store.mark_terminal_review`` writes the authoritative
    # substatus to ``card["terminal_substatus"]`` -- there has never been a
    # ``card["terminal_outcome"]`` field written anywhere in this codebase,
    # so reading that name here always fell through to the generic
    # ``current_status`` bucket ("review"), which coincidentally always
    # normalizes to "review_ready". That silently matched only a
    # (formerly always-hardcoded) "review_ready" transition; once the
    # enqueue side derives the REAL transition from the substatus, this
    # recheck must derive its expectation the exact same way or every
    # non-review_ready callback would mismatch here and be superseded
    # (silently dropped) instead of delivered.
    terminal_substatus = str(card.get("terminal_substatus") or "").strip()
    if terminal_substatus:
        # An explicit substatus is the authoritative signal for exactly
        # which transition the task is currently in.
        if resolve_callback_transition(terminal_substatus) != transition:
            return False
    elif resolve_callback_transition(current_status) != transition and current_status != "blocked":
        # No substatus recorded (e.g. a worker-crash path that only ever
        # set the coarse status/worker_status columns): a "blocked"
        # status alone is ambiguous between the literal "blocked"
        # transition and every other terminal-failure transition that
        # also lands the task in "blocked" -- defer to the status-based
        # checks below instead of rejecting on this coarse mismatch.
        return False
    if transition == "blocked":
        return current_status in ("review", "blocked")
    if current_status == "blocked":
        return transition in {
            "launch_failed",
            "worker_failed",
            "timed_out",
            "token_budget_exceeded",
            "output_budget_exceeded",
            "cancelled",
        }
    return current_status == "review"


# Input-spelling aliases the callback layer accepts on top of the canonical
# substatus->class map ``task_fsm`` owns: coarse status-column values and legacy
# spellings that are NOT themselves terminal substatuses (so they do not belong
# in the owner vocabulary), but that a raw status/substatus string can arrive
# as. ``review``/``ready_for_review``/``codex_review``/``awaiting_review`` are
# review-status spellings; ``deferred`` is a blocked-status spelling; ``canceled``
# is the single-L spelling of ``cancelled``.
_CALLBACK_STATUS_ALIASES: dict[str, str] = {
    "review": "review_ready",
    "ready_for_review": "review_ready",
    "codex_review": "review_ready",
    "awaiting_review": "review_ready",
    "deferred": "blocked",
    "canceled": "cancelled",
}

# The substatus->callback-class truth is owned by ``task_fsm``
# (``TERMINAL_SUBSTATUS_TO_CALLBACK_CLASS``); this site imports it and layers
# only the input-spelling aliases above. Because every real terminal substatus
# (including ``exited``, ``finalize_abandoned`` and every blocked-class outcome)
# is now mapped by the owner, a blocked-class outcome can never silently fall
# through to a ``review_ready`` fallback here (B921 / NF-2026-00340).
_CALLBACK_TRANSITION_MAP: dict[str, str] = {
    **task_fsm.TERMINAL_SUBSTATUS_TO_CALLBACK_CLASS,
    **_CALLBACK_STATUS_ALIASES,
}


def _normalize_callback_transition(raw_state: str | None) -> str | None:
    if not raw_state:
        return None
    key = str(raw_state).strip().lower()
    if not key:
        return None
    if key.startswith("blocked"):
        return "blocked"
    return _CALLBACK_TRANSITION_MAP.get(key)


def normalize_callback_transition(raw_state: str | None) -> str | None:
    """Public wrapper: map an authoritative terminal status/substatus string
    (e.g. ``card["terminal_substatus"]``) to its canonical callback
    transition, or ``None`` if unrecognized. The sole source of truth for
    this mapping (``_CALLBACK_TRANSITION_MAP``) so every enqueue/supersede
    call site derives the SAME transition from the SAME authoritative
    substatus -- never a caller-hardcoded literal that can drift from it
    (B917: a hardcoded ``"review_ready"`` enqueue produced a compact callback
    reading ``review_ready`` for a task whose retained ``terminal_review``
    event and ``terminal_substatus`` were ``validation_failed``)."""
    return _normalize_callback_transition(raw_state)


def resolve_callback_transition(raw_state: str | None) -> str:
    """``normalize_callback_transition`` with a fail-CLOSED fallback: an
    unrecognized substatus resolves to the ``"blocked"`` callback class, NEVER
    to ``"review_ready"`` (NF-2026-00340 / B921).

    Delivering ``review_ready`` for an outcome this layer does not recognize is
    the worst available shape -- it tells a manager unreviewed/failed work is
    ready to inspect. An unknown substatus is therefore surfaced as ``blocked``
    (a real failure class a manager must look at) and signals that the terminal
    vocabulary owned by ``task_fsm`` is incomplete for this value. Known success
    outcomes (``exited``/``review_ready``) resolve to ``review_ready`` EXPLICITLY
    via ``task_fsm.TERMINAL_SUBSTATUS_TO_CALLBACK_CLASS``, not via this fallback.

    This is still the single source of truth BOTH the enqueue side
    (``task_engine.mark_terminal_review``) and the delivery-eligibility recheck
    (``_task_still_in_matching_terminal_state``) call, so they can never diverge
    again the way B921 found them diverged."""
    return _normalize_callback_transition(raw_state) or "blocked"


# --- Batched delivery ---------------------------------------------------
#
# A batch coalesces every currently-eligible pending outbox row for ONE
# origin_thread_id into a single leased delivery, so one transport turn
# covers the whole current terminal backlog for that thread instead of one
# turn per task.

def _expired_batch_ids(conn: sqlite3.Connection, now_iso: str) -> list[str]:
    return [
        row["batch_id"]
        for row in conn.execute(
            "SELECT batch_id FROM callback_batches "
            "WHERE state='inflight' AND lease_expires_at != '' AND lease_expires_at < ?",
            (now_iso,),
        ).fetchall()
    ]


# RM-2026-00040: an inflight batch whose lease_expires_at is empty or not a
# parseable timestamp is invisible to ``_expired_batch_ids`` (it needs a
# comparable lease), so its members would stay inflight forever and the manager
# would never be woken.  A claim is stamped with a lease in the same write that
# makes it inflight, so a lease-less inflight batch is only ever a torn/legacy
# write; it is reclaimed once its last update is older than this grace so a
# batch that is merely mid-claim is never reverted.
STRANDED_INFLIGHT_GRACE_SECONDS = 1800


def stranded_inflight_batches(
    conn: sqlite3.Connection,
    *,
    now: datetime | str,
    grace_seconds: float,
) -> list[dict[str, Any]]:
    """Read-only: inflight batches that can no longer be reclaimed by lease expiry.

    ``reason`` is ``lease_empty``, ``lease_unparseable`` or
    ``lease_expired_past_grace`` (a parseable lease older than ``now`` minus
    ``grace_seconds``).  ``age_seconds`` is measured from ``updated_at`` (else
    ``created_at``); an unreadable age is reported as 0 so it is never
    reclaimed on a guess.  Never writes."""
    now_dt = now if isinstance(now, datetime) else _parse_instant(now)
    if now_dt is None:
        raise ValueError("stranded_inflight_batches requires a parseable now")
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    stranded: list[dict[str, Any]] = []
    for row in conn.execute(
        "SELECT batch_id, provider, member_count, created_at, updated_at, lease_expires_at "
        "FROM callback_batches WHERE state='inflight' ORDER BY created_at, batch_id"
    ).fetchall():
        lease = str(row["lease_expires_at"] or "").strip()
        if not lease:
            reason = "lease_empty"
        else:
            lease_at = _parse_instant(lease)
            if lease_at is None:
                reason = "lease_unparseable"
            elif (now_dt - lease_at).total_seconds() > float(grace_seconds):
                reason = "lease_expired_past_grace"
            else:
                continue
        updated_at = str(row["updated_at"] or "") or str(row["created_at"] or "")
        stamped = _parse_instant(updated_at)
        age = max(0.0, (now_dt - stamped).total_seconds()) if stamped is not None else 0.0
        stranded.append({
            "batch_id": str(row["batch_id"]),
            "provider": str(row["provider"] or ""),
            "member_count": int(row["member_count"] or 0),
            "updated_at": updated_at,
            "age_seconds": age,
            "reason": reason,
        })
    return stranded


def _reclaim_expired_batches(conn: sqlite3.Connection, now_iso: str) -> None:
    """Revert any inflight batch (and its still-inflight member rows) whose
    lease expired back to pending -- a crashed bridge's claim is recoverable
    with the SAME durable batch identity/membership.  Lease-less (empty or
    unparseable) inflight batches idle past ``STRANDED_INFLIGHT_GRACE_SECONDS``
    are reclaimed the same way (RM-2026-00040)."""
    batch_ids = _expired_batch_ids(conn, now_iso)
    for stranded in stranded_inflight_batches(
        conn, now=now_iso, grace_seconds=STRANDED_INFLIGHT_GRACE_SECONDS,
    ):
        if (
            stranded["reason"] in ("lease_empty", "lease_unparseable")
            and stranded["age_seconds"] > STRANDED_INFLIGHT_GRACE_SECONDS
            and stranded["batch_id"] not in batch_ids
        ):
            batch_ids.append(stranded["batch_id"])
    for batch_id in batch_ids:
        # NF-2026-01201: keep the cleared lease in ``expired_lease_id`` so a
        # late ack from the expired owner can be told apart from a foreign
        # one.  A lease-less stranded batch never overwrites a kept lease.
        conn.execute(
            "UPDATE callback_batches SET state='pending', "
            "expired_lease_id=CASE WHEN lease_id<>'' THEN lease_id ELSE expired_lease_id END, "
            "lease_id='', lease_expires_at='', not_before_at='' WHERE batch_id=?",
            (batch_id,),
        )
        conn.execute(
            "UPDATE callback_outbox SET state='pending' WHERE batch_id=? AND state='inflight'",
            (batch_id,),
        )


def recover_incompatible_long_inflight_batches(
    conn: sqlite3.Connection,
    *,
    provider: str,
    max_lease_span_seconds: float,
) -> int:
    """Atomically recover inflight batches created by an incompatible,
    longer-lived transport generation.

    The VS Code callback owner moved from a separate App Server subprocess
    (35-minute lease) to the bounded local sideband mux (90-second lease).
    After an abrupt extension reload the old owner no longer exists, but its
    durable lease can otherwise block the new transport for over half an
    hour.  Only batches whose persisted claim-time-to-expiry span exceeds the
    current transport's declared maximum are recovered; current-generation
    inflight work is never touched.
    """
    _ensure_callback_outbox_table(conn)
    _ensure_callback_batches_table(conn)
    normalized_provider = str(provider or "").strip().lower()
    if not normalized_provider or max_lease_span_seconds <= 0:
        return 0

    recovered = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            "SELECT batch_id,updated_at,lease_expires_at FROM callback_batches "
            "WHERE state='inflight' AND provider=? AND lease_expires_at<>''",
            (normalized_provider,),
        ).fetchall()
        now = utc_now()
        for row in rows:
            try:
                claimed_at = datetime.fromisoformat(str(row["updated_at"]).replace("Z", "+00:00"))
                expires_at = datetime.fromisoformat(str(row["lease_expires_at"]).replace("Z", "+00:00"))
                lease_span = (expires_at - claimed_at).total_seconds()
            except (TypeError, ValueError):
                continue
            if lease_span <= float(max_lease_span_seconds):
                continue
            batch_id = str(row["batch_id"])
            conn.execute(
                "UPDATE callback_outbox SET state='pending', updated_at=?, "
                "last_error='legacy_long_lease_recovered_for_sideband' "
                "WHERE batch_id=? AND state='inflight'",
                (now, batch_id),
            )
            conn.execute(
                "UPDATE callback_batches SET state='pending', lease_id='', "
                "lease_expires_at='', not_before_at='', updated_at=?, "
                "last_error='legacy_long_lease_recovered_for_sideband', "
                "last_failure_kind='transport_upgrade_recovery' "
                "WHERE batch_id=? AND state='inflight'",
                (now, batch_id),
            )
            recovered += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return recovered


# NF-2026-02503: the ack reason of a reviewer callback whose target candidate is dead.
STALE_REVIEWER_REASON = "stale_reviewer"


def _stale_reviewer_member(conn: sqlite3.Connection, member: sqlite3.Row) -> bool:
    """Is ``member`` a quality-reviewer callback whose target is provably dead?

    A reviewer card is bound to ``(target_task_id, target_request_id)``
    (``quality_review.reviewer_card_binding``, the single owner).  The callback
    is stale when the target card is no longer in review, or when it names a
    current review request other than the bound one
    (``quality_review.assess_reviewer_target_identity``).  Anything unreadable,
    unbound or unknown is NOT stale: such a callback is still delivered."""
    from .quality_review import assess_reviewer_target_identity, reviewer_card_binding  # lazy

    def _card_of(row: Any) -> dict[str, Any]:
        try:
            card = json.loads(row["card_json"] or "{}")
        except (TypeError, ValueError):
            return {}
        return card if isinstance(card, dict) else {}

    try:
        own = conn.execute(
            "SELECT card_json FROM tasks WHERE task_id=?", (member["task_id"],)
        ).fetchone()
        if own is None:
            return False
        binding = reviewer_card_binding(_card_of(own))
        target_task_id = str(binding.get("target_task_id") or "").strip()
        if not target_task_id or target_task_id == member["task_id"]:
            return False
        target = conn.execute(
            "SELECT card_json, status, worker_status, archived_at FROM tasks WHERE task_id=?",
            (target_task_id,),
        ).fetchone()
    except sqlite3.Error:
        return False
    if target is None:
        return False
    target_card = _card_of(target)
    if task_store.canonical_status({**target_card, **dict(target)}) != "review":
        return True
    return bool(
        assess_reviewer_target_identity(
            target_card=target_card, target_request_id=str(binding.get("target_request_id") or ""),
        )
    )


def _is_decision_outcome_member(member: Any) -> bool:
    """NF-2026-03412: the one test for "this member is a decision-outcome wake".

    Such a row announces a decision already made, so no rule that drops the wake
    of a decided card may drop it. A member without an ``episode_id`` (a Row
    that did not select it, a dict that does not carry it) is not one."""
    try:
        episode = member["episode_id"]
    except (KeyError, IndexError):
        return False
    return str(episode or "").startswith(DECISION_OUTCOME_EPISODE_PREFIX)


def _outbox_member_deliverable(conn: sqlite3.Connection, member: sqlite3.Row) -> bool:
    """The one delivery-eligibility predicate for an outbox member
    (NF-2026-02261): is its task STILL in the terminal state/episode the row
    announces?  The claim supersedes every member that fails it
    (``_supersede_stale_batch_members``) and ``peek_claimable_callback``
    reports only members that pass it, so the watcher's pending scan and the
    claim can never disagree about a stale member -- e.g. a cancelled request
    whose card was retried and relaunched.

    NF-2026-02503: a reviewer callback bound to a superseded worker request (or
    to a card no longer in review) fails it too (``stale_reviewer``).

    NF-2026-02739: a decision-outcome wake (``DECISION_OUTCOME_EPISODE_PREFIX``)
    passes while its task row exists: the decision it announces is final."""
    if _is_decision_outcome_member(member):
        return conn.execute(
            "SELECT 1 FROM tasks WHERE task_id=?", (member["task_id"],)
        ).fetchone() is not None
    return _task_still_in_matching_terminal_state(
        conn, member["task_id"], member["transition"], member["episode_id"],
    ) and not _stale_reviewer_member(conn, member)


def _outbox_member_held(conn: sqlite3.Connection, member: sqlite3.Row) -> bool:
    """Must this queued ``review_ready`` member wait for its review chain?

    NF-2026-02820: the claim and the peek leave such a member queued (no lease,
    no ack owed) until publish_manager_ready writes the receipt, the chain dies
    or the hold expires -- ``_deferred_review_wake_held``, the predicate the
    seed uses. A member that is no longer deliverable is not held: the claim
    supersedes it as before. An unreadable card is not held. Read-only."""
    if str(member["transition"] or "") != "review_ready" or _is_decision_outcome_member(member):
        return False
    try:
        row = conn.execute(
            "SELECT card_json FROM tasks WHERE task_id=?", (member["task_id"],)
        ).fetchone()
    except sqlite3.Error:  # e.g. a callback-only DB without ``tasks``
        return False
    try:
        card = json.loads(row["card_json"] or "{}") if row is not None else {}
    except (TypeError, json.JSONDecodeError):
        return False
    return (
        isinstance(card, dict)
        and _deferred_review_wake_held(conn, member["task_id"], card)
        and _outbox_member_deliverable(conn, member)
    )


def _open_batch_members(conn: sqlite3.Connection, batch_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT outbox_id, task_id, transition, episode_id FROM callback_outbox "
        "WHERE batch_id=? AND state IN ('pending', 'inflight')",
        (batch_id,),
    ).fetchall()


def _detach_held_batch_members(conn: sqlite3.Connection, batch_id: str) -> int:
    """Return the held members of a batch about to be claimed to the unassigned
    queue, so the batch is delivered without them (NF-2026-02820). Runs inside
    the claim's write transaction; returns the number detached."""
    held = [row for row in _open_batch_members(conn, batch_id) if _outbox_member_held(conn, row)]
    for row in held:
        conn.execute(
            "UPDATE callback_outbox SET state='pending', batch_id='', updated_at=? WHERE outbox_id=?",
            (utc_now(), row["outbox_id"]),
        )
    if held:
        conn.execute(
            "UPDATE callback_batches SET member_count=MAX(0, member_count-?) WHERE batch_id=?",
            (len(held), batch_id),
        )
    return len(held)


def _supersede_stale_batch_members(conn: sqlite3.Connection, batch_id: str) -> int:
    """Mark any member of ``batch_id`` that fails ``_outbox_member_deliverable``
    as superseded. Returns the count of members still eligible after pruning."""
    members = conn.execute(
        "SELECT outbox_id, task_id, transition, episode_id FROM callback_outbox "
        "WHERE batch_id=? AND state IN ('pending', 'inflight')",
        (batch_id,),
    ).fetchall()
    remaining = 0
    for member in members:
        if _outbox_member_deliverable(conn, member):
            remaining += 1
            continue
        # Own card still matches => only the reviewer binding failed the predicate.
        own_state_matches = _task_still_in_matching_terminal_state(
            conn, member["task_id"], member["transition"], member["episode_id"],
        )
        conn.execute(
            """
            UPDATE callback_outbox
            SET state='superseded',
                last_error=?,
                updated_at=?
            WHERE outbox_id=?
            """,
            (
                STALE_REVIEWER_REASON
                if own_state_matches
                else "task_no_longer_in_matching_terminal_state_or_episode",
                utc_now(),
                member["outbox_id"],
            ),
        )
        append_event(
            conn, member["task_id"], "callback_superseded", "",
            {"transition": member["transition"], "batch_id": batch_id},
        )
    return remaining


def stale_outbox_member_reason(conn: sqlite3.Connection, member: Any) -> str:
    """Why ``member`` must not be delivered now, or ``''`` when it still may be.

    NF-2026-02406: a claimed wake can wait in the consumer's queue for minutes
    (turn lock, hourly cap, failure backoff) while its card moves on, so the
    claim-time check is not enough. This is the same predicate the claim uses
    (:func:`_outbox_member_deliverable`), with the card's live status named in
    the reason so the ack records why the wake was dropped.
    """
    if _outbox_member_deliverable(conn, member):
        return ""
    if _task_still_in_matching_terminal_state(
        conn, member["task_id"], member["transition"], member["episode_id"],
    ):
        # The member's own card still matches: only the reviewer binding failed.
        return STALE_REVIEWER_REASON
    row = conn.execute(
        "SELECT card_json, status, worker_status, archived_at FROM tasks WHERE task_id=?",
        (member["task_id"],),
    ).fetchone()
    if row is None:
        return "task_missing"
    return f"task_no_longer_in_matching_terminal_state:{task_store.canonical_status(dict(row))}"


def supersede_stale_outbox_member(conn: sqlite3.Connection, outbox_id: Any) -> str:
    """Ack one undelivered member as stale; return the reason, or ``''`` if it is deliverable.

    Only a ``pending``/``inflight`` row is ever written. A missing or already settled
    row is left as it is and reported as not owed (``outbox_row_missing`` /
    ``outbox_already_<state>``), so a queued copy of it is never dispatched.
    """
    _ensure_callback_outbox_table(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        member = conn.execute(
            "SELECT outbox_id, task_id, transition, episode_id, state FROM callback_outbox "
            "WHERE outbox_id=?",
            (outbox_id,),
        ).fetchone()
        if member is None:
            # Retention purged the row with its task: no wake is owed.
            reason = "outbox_row_missing"
        elif member["state"] not in ("pending", "inflight"):
            # Settled elsewhere (another lease acked it, or a claim superseded
            # it): delivering it now would be the duplicate wake.
            reason = f"outbox_already_{member['state']}"
        else:
            reason = stale_outbox_member_reason(conn, member)
            if reason:
                conn.execute(
                    "UPDATE callback_outbox SET state='superseded', last_error=?, updated_at=? "
                    "WHERE outbox_id=?",
                    (reason, utc_now(), outbox_id),
                )
                append_event(
                    conn, member["task_id"], "callback_superseded", "",
                    {"transition": member["transition"], "reason": reason},
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return reason


def _acknowledge_inside_transaction(
    conn: sqlite3.Connection,
    *,
    batch_id: str,
    lease_id: object,
    provider: str,
    origin_thread_id: str,
    now_iso: str,
    idempotent_on_delivered: bool = False,
) -> dict[str, Any]:
    """The one acknowledgement predicate, applied inside a caller-owned write
    transaction (no commit/rollback here).

    The checks are exactly those of :func:`acknowledge_callback_batch`: the
    batch must still be this caller's inflight claim (state, lease, provider
    and originating thread all match).  A mismatch mutates nothing and names
    its reason so a piggybacked ack can be reported truthfully alongside the
    claim it rode on.

    ``idempotent_on_delivered`` is for the claim loop's re-apply only: a
    batch this exact lease already delivered (durable through a
    mid-transaction commit) reports acknowledged instead of refused.  The
    explicit ack keeps refusing a second ack of the same batch.
    """
    batch_id = str(batch_id or "").strip()
    if not batch_id:
        return {"acknowledged": False, "batch_id": batch_id, "reason": "batch_id_required"}
    if not isinstance(lease_id, str) or not lease_id.strip():
        return {"acknowledged": False, "batch_id": batch_id, "reason": "lease_id_required"}
    lease_id = lease_id.strip()
    row = conn.execute(
        "SELECT state, lease_id, expired_lease_id, provider, origin_thread_id, settled_reason "
        "FROM callback_batches WHERE batch_id=?",
        (batch_id,),
    ).fetchone()
    if row is None:
        return {"acknowledged": False, "batch_id": batch_id, "reason": "batch_not_found"}
    same_route = (
        str(row["provider"] or "").lower() == str(provider or "").lower()
        and row["origin_thread_id"] == origin_thread_id
    )
    # NF-2026-02703: a decision already settled this lease's batch; the
    # explicit ack is idempotent and changes nothing.
    if (
        row["state"] == "delivered"
        and row["settled_reason"]
        and row["lease_id"] == lease_id
        and same_route
    ):
        return {"acknowledged": True, "batch_id": batch_id, "reason": "already_settled"}
    if (
        idempotent_on_delivered
        and row["state"] == "delivered"
        and row["lease_id"] == lease_id
        and same_route
    ):
        return {"acknowledged": True, "batch_id": batch_id, "reason": "already_delivered"}
    # NF-2026-01201: a review can outlive the claim lease, so another claim's
    # ``_reclaim_expired_batches`` may revert this batch to pending before the
    # manager acks it.  The reclaim kept the lease it cleared in
    # ``expired_lease_id``; the same route returning with exactly that lease
    # on the still-unclaimed batch proves receipt, so it is delivered instead
    # of being redelivered for a card that was already handled.
    if (
        row["state"] == "pending"
        and not row["lease_id"]
        and row["expired_lease_id"] == lease_id
        and same_route
    ):
        late = conn.execute(
            """
            UPDATE callback_batches
            SET state='delivered', lease_id=?, updated_at=?
            WHERE batch_id=? AND state='pending' AND lease_id='' AND expired_lease_id=?
            """,
            (lease_id, now_iso, batch_id, lease_id),
        )
        if late.rowcount != 1:
            return {"acknowledged": False, "batch_id": batch_id, "reason": "batch_changed_under_ack"}
        conn.execute(
            "UPDATE callback_outbox SET state='delivered', updated_at=? WHERE batch_id=? AND state='pending'",
            (now_iso, batch_id),
        )
        return {"acknowledged": True, "batch_id": batch_id, "reason": "late_ack_after_lease_expiry"}
    if row["state"] != "inflight":
        return {
            "acknowledged": False, "batch_id": batch_id,
            "reason": f"batch_not_inflight:{row['state']}",
        }
    if row["lease_id"] != lease_id:
        # The batch was reclaimed and claimed again under a successor lease:
        # the old lease is told apart from a foreign one and refused without
        # mutation, so the successor still owns the delivery.
        if row["expired_lease_id"] == lease_id and same_route:
            return {"acknowledged": False, "batch_id": batch_id, "reason": "lease_superseded"}
        return {"acknowledged": False, "batch_id": batch_id, "reason": "lease_mismatch"}
    if str(row["provider"] or "").lower() != str(provider or "").lower():
        return {"acknowledged": False, "batch_id": batch_id, "reason": "provider_mismatch"}
    if row["origin_thread_id"] != origin_thread_id:
        return {"acknowledged": False, "batch_id": batch_id, "reason": "origin_thread_mismatch"}
    updated = conn.execute(
        """
        UPDATE callback_batches
        SET state='delivered', updated_at=?
        WHERE batch_id=? AND lease_id=? AND state='inflight'
        """,
        (now_iso, batch_id, lease_id),
    )
    if updated.rowcount != 1:
        return {"acknowledged": False, "batch_id": batch_id, "reason": "batch_changed_under_ack"}
    conn.execute(
        "UPDATE callback_outbox SET state='delivered', updated_at=? WHERE batch_id=? AND state='inflight'",
        (now_iso, batch_id),
    )
    return {"acknowledged": True, "batch_id": batch_id, "reason": ""}


def claim_pending_callback_batch(
    conn: sqlite3.Connection,
    lease_seconds: int = 120,
    max_members: int = DEFAULT_CALLBACK_BATCH_MAX_MEMBERS,
    provider: str = "",
    origin_thread_id: str = "",
) -> dict | None:
    """Atomically claim one delivery batch, or None if nothing is claimable.

    Prefers resuming an existing 'pending' batch over forming a new one --
    FIFO by creation order. A new batch coalesces every currently-
    unassigned pending row for the same origin_thread_id (bounded to
    ``max_members``). Never two inflight batches for the same thread.
    Non-blocking scheduled retry: a 'pending' batch whose ``not_before_at``
    is still in the future is skipped, never blocking other threads.

    ``origin_thread_id``, when non-empty, scopes claiming to exactly that
    route's own batches -- a caller that knows its own verified route's
    bound session/thread identity never claims (and is never handed) a
    different route's callback, even when both share the same provider.
    Default '' preserves the existing provider-wide claim behavior."""
    _batch, _ack = _claim_pending_callback_batch(
        conn,
        lease_seconds=lease_seconds,
        max_members=max_members,
        provider=provider,
        origin_thread_id=origin_thread_id,
        acknowledge=None,
    )
    return _batch


def acknowledge_then_claim(
    conn: sqlite3.Connection,
    *,
    ack_batch_id: str,
    ack_lease_id: object,
    provider: str,
    origin_thread_id: str,
    lease_seconds: int = 120,
    max_members: int = DEFAULT_CALLBACK_BATCH_MAX_MEMBERS,
) -> tuple[dict[str, Any], dict | None]:
    """Acknowledge the previous batch and claim the next one in ONE write
    transaction (the piggybacked ack of the MCP long-poll path).

    The acknowledgement runs first, under the same checks as
    :func:`acknowledge_callback_batch`, inside the same ``BEGIN IMMEDIATE``
    that then reclaims expired leases and claims the next batch for this
    exact route -- so the previous batch is delivered and the next one leased
    atomically, and a rejected ack never blocks the claim.  Acknowledgement
    still only happens because the same verified session came back with the
    lease it was handed; nothing is acknowledged at delivery time.

    Returns ``(ack_result, batch_or_None)``."""
    provider = str(provider or "").strip().lower()
    origin_thread_id = str(origin_thread_id or "").strip()
    if not provider or not origin_thread_id:
        raise ValueError("provider and origin_thread_id are required")
    batch, ack = _claim_pending_callback_batch(
        conn,
        lease_seconds=lease_seconds,
        max_members=max_members,
        provider=provider,
        origin_thread_id=origin_thread_id,
        acknowledge=(str(ack_batch_id or ""), ack_lease_id),
    )
    assert ack is not None  # an acknowledge tuple always yields a result
    return ack, batch


def _pick_claim_target(
    conn: sqlite3.Connection,
    *,
    provider: str,
    origin_thread_id: str,
    now_iso: str,
    max_members: int,
    expired_batch_ids: frozenset[str] = frozenset(),
    excluded_batch_ids: frozenset[str] = frozenset(),
    excluded_outbox_ids: frozenset[Any] = frozenset(),
) -> tuple[str, str, list[Any]] | None:
    """Read-only selection shared by the claim and ``peek_claimable_callback``.

    Returns ``(batch_id, thread_id, outbox_ids)``: a due pending batch is
    ``(batch_id, thread_id, [])``; otherwise ``("", thread_id, ids)`` names the
    unassigned outbox rows a new batch would coalesce.  ``expired_batch_ids``
    are inflight batches whose lease expired and that the caller has not
    reverted yet (peek) -- they are treated as pending and not-inflight.
    ``excluded_batch_ids``/``excluded_outbox_ids`` are treated as already gone:
    targets peek found with no deliverable member (NF-2026-02261, the claim
    would supersede them) and targets held for a live review chain, which both
    the claim and peek pass over (``_pick_unheld_claim_target``)."""
    provider_where = " AND provider=?" if provider else ""
    thread_where = " AND origin_thread_id=?" if origin_thread_id else ""
    scope_params = tuple(p for p in (provider, origin_thread_id) if p)
    inflight_threads: set[str] = set()
    pending_batches = []
    for row in conn.execute(
        "SELECT * FROM callback_batches WHERE state IN ('pending', 'inflight')" + provider_where + thread_where +
        " ORDER BY created_at ASC, batch_id ASC",
        scope_params,
    ).fetchall():
        if row["batch_id"] in excluded_batch_ids:
            continue
        if row["state"] == "inflight" and row["batch_id"] not in expired_batch_ids:
            inflight_threads.add(row["origin_thread_id"])
        else:
            pending_batches.append(row)
    for row in pending_batches:
        if row["origin_thread_id"] in inflight_threads:
            continue
        not_before = "" if row["state"] == "inflight" else (row["not_before_at"] or "")
        if not_before and not_before > now_iso:
            continue
        return row["batch_id"], row["origin_thread_id"], []
    reserved_threads = inflight_threads | {row["origin_thread_id"] for row in pending_batches}
    thread_id = None
    for row in conn.execute(
        "SELECT outbox_id, origin_thread_id FROM callback_outbox "
        "WHERE state='pending' AND batch_id='' " + provider_where + thread_where +
        " ORDER BY created_at ASC, outbox_id ASC",
        scope_params,
    ).fetchall():
        if row["outbox_id"] in excluded_outbox_ids:
            continue
        if row["origin_thread_id"] not in reserved_threads:
            thread_id = row["origin_thread_id"]
            break
    if thread_id is None:
        return None
    limit = max(1, int(max_members))
    # Over-fetch by the excluded count so ``limit`` survivors remain whenever
    # they exist; bounded by limit + len(excluded_outbox_ids).
    fetch_limit = limit + len(excluded_outbox_ids)
    candidates = conn.execute(
        "SELECT outbox_id FROM callback_outbox "
        "WHERE state='pending' AND batch_id='' AND origin_thread_id=? " + provider_where +
        " ORDER BY created_at ASC, outbox_id ASC LIMIT ?",
        (thread_id, provider, fetch_limit) if provider else (thread_id, fetch_limit),
    ).fetchall()
    candidates = [
        candidate
        for candidate in candidates
        if candidate["outbox_id"] not in excluded_outbox_ids
    ][:limit]
    return "", thread_id, [candidate["outbox_id"] for candidate in candidates]


def _pick_unheld_claim_target(
    conn: sqlite3.Connection,
    *,
    provider: str,
    origin_thread_id: str,
    now_iso: str,
    max_members: int,
    expired_batch_ids: frozenset[str] = frozenset(),
    excluded_batch_ids: frozenset[str] = frozenset(),
    excluded_outbox_ids: frozenset[Any] = frozenset(),
) -> tuple[str, str, list[Any]] | None:
    """``_pick_claim_target`` minus the members held for a review chain
    (``_outbox_member_held``, NF-2026-02820). Read-only; the claim and the peek
    both pick through it.

    Unassigned held rows are never coalesced, so polling a held card creates
    no batch. A pending batch whose every member is held is passed over as it
    stands (its lease history, and so a late ack, stays valid) and blocks
    nothing queued behind it; a mixed one is returned and the claim detaches
    its held members. Each pass excludes at least one row or batch, so it ends."""
    while True:
        target = _pick_claim_target(
            conn,
            provider=provider,
            origin_thread_id=origin_thread_id,
            now_iso=now_iso,
            max_members=max_members,
            expired_batch_ids=expired_batch_ids,
            excluded_batch_ids=excluded_batch_ids,
            excluded_outbox_ids=excluded_outbox_ids,
        )
        if target is None:
            return None
        batch_id, _thread_id, outbox_ids = target
        if batch_id:
            members = _open_batch_members(conn, batch_id)
            if not members or not all(_outbox_member_held(conn, row) for row in members):
                return target
            excluded_batch_ids |= {batch_id}
            continue
        if not outbox_ids:
            return target
        held = {
            row["outbox_id"]
            for row in conn.execute(
                "SELECT outbox_id, task_id, transition, episode_id FROM callback_outbox "
                "WHERE outbox_id IN (%s)" % ",".join("?" * len(outbox_ids)),
                tuple(outbox_ids),
            ).fetchall()
            if _outbox_member_held(conn, row)
        }
        if not held:
            return target
        excluded_outbox_ids |= held


# NF-2026-01112: the only transitions a callback watch may treat as stale once
# the manager has decided the card.  Every failure/blocked transition is
# outside this set and therefore always wakes the watch.
DECIDED_SKIPPABLE_TRANSITIONS = frozenset({"review_ready", "worker_done"})
# Raw ``tasks.status`` values meaning the manager already decided the card
# (accepted cards are stored as ``finished``); a non-empty ``archived_at`` is
# the other decided signal.  ``worker_status`` done is NOT a decision: it only
# says the worker finished, and the manager may still be reviewing the card.
DECIDED_TASK_STATUSES = frozenset({"done", "finished", "archived"})


def _outbox_member_decided(conn: sqlite3.Connection, member: sqlite3.Row) -> bool:
    """True only when ``member`` is a review_ready/worker_done callback of a
    task whose raw ``status`` is done/finished/archived or whose
    ``archived_at`` is set (NF-2026-01112).  ``worker_status`` never counts.
    A missing tasks table or task row is unknown, and unknown is never stale,
    so the member still wakes the watch.  Read-only.

    NF-2026-03412: a decision-outcome wake (``DECISION_OUTCOME_EPISODE_PREFIX``)
    is never decided: it announces the decision, so the watch must wake on it."""
    if _is_decision_outcome_member(member):
        return False
    if str(member["transition"] or "").strip().lower() not in DECIDED_SKIPPABLE_TRANSITIONS:
        return False
    if not _table_exists(conn, "tasks"):
        return False
    row = conn.execute(
        "SELECT status, archived_at FROM tasks WHERE task_id=?",
        (member["task_id"],),
    ).fetchone()
    if row is None:
        return False
    return (
        str(row[0] or "").strip().lower() in DECIDED_TASK_STATUSES
        or bool(str(row[1] or "").strip())
    )


def peek_batch_decided(conn: sqlite3.Connection, batch: dict | None) -> bool:
    """True only when a ``peek_claimable_callback`` reply is an outbox batch
    whose every member is ``_outbox_member_decided`` (NF-2026-01112).

    ``manager_callback_watch`` peeks first without ``skip_decided`` and uses
    this to decide whether to re-peek with ``skip_decided=True``.  A seed
    reply, an empty or malformed batch, and any member whose transition is not
    review_ready/worker_done are never decided, so they still wake the watch.
    The transition is checked before any read.  Read-only."""
    if not isinstance(batch, dict) or batch.get("seed_pending"):
        return False
    members = batch.get("members")
    if not isinstance(members, list) or not members:
        return False
    for member in members:
        if not isinstance(member, dict):
            return False
        row = {
            "task_id": member.get("task_id"),
            "transition": member.get("state"),
            "episode_id": member.get("episode_id"),
        }
        if not _outbox_member_decided(conn, row):  # type: ignore[arg-type]
            return False
    return True


def peek_claimable_callback(
    conn: sqlite3.Connection,
    *,
    provider: str,
    origin_thread_id: str,
    max_members: int = DEFAULT_CALLBACK_BATCH_MAX_MEMBERS,
    include_seed: bool = True,
    skip_decided: bool = False,
) -> dict | None:
    """Return the batch ``claim_pending_callback_batch`` would claim right now
    for this exact route, without writing anything (no lease, ack or UPDATE).

    NF-2026-02261: the claim supersedes every member that fails
    ``_outbox_member_deliverable`` and, when none is left, retires that batch
    and moves on to the next target.  Peek applies the same predicate to the
    same target: it reports only the members the claim would deliver, and a
    target with none is skipped exactly as the claim skips it.  A stale member
    -- e.g. a cancelled request superseded by a relaunch on the same card -- is
    therefore never reported as pending.  The supersede itself still happens
    only inside a real claim.

    NF-2026-02109: with no claimable outbox row, a review/terminal task that
    the claim's seed reconciliation would wake on this route is reported too
    (``batch_id`` '' and ``seed_pending`` True), through the same
    ``_seed_review_decision`` predicate. The seeding itself still happens only
    inside the claim; this path stays read-only (NF-2026-01903).

    NF-2026-01112: ``skip_decided`` (passed only by
    ``manager_callback_watch``) also passes over a target whose every
    deliverable member is ``_outbox_member_decided`` -- a review_ready /
    worker_done callback of a card already done or archived -- and keeps
    looking, so an actionable batch queued behind it still wakes the watch.
    Nothing is dropped: the skipped batch stays queued for callback_wait."""
    provider = str(provider or "").strip().lower()
    origin_thread_id = str(origin_thread_id or "").strip()
    if not provider or not origin_thread_id:
        raise ValueError("provider and origin_thread_id are required")
    present = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('callback_outbox', 'callback_batches')"
        ).fetchall()
    }
    if present != {"callback_outbox", "callback_batches"}:
        return _quota_wake(conn)
    now_iso = utc_now()
    expired_batch_ids = frozenset(_expired_batch_ids(conn, now_iso))
    skipped_batch_ids: set[str] = set()
    skipped_outbox_ids: set[Any] = set()
    while True:
        target = _pick_unheld_claim_target(
            conn,
            provider=provider,
            origin_thread_id=origin_thread_id,
            now_iso=now_iso,
            max_members=max_members,
            expired_batch_ids=expired_batch_ids,
            excluded_batch_ids=frozenset(skipped_batch_ids),
            excluded_outbox_ids=frozenset(skipped_outbox_ids),
        )
        if target is None:
            # NF-2026-02499: with nothing claimable a pending quota event
            # still wakes the watch (after the seed, which outranks it).
            if not include_seed:
                return _quota_wake(conn)
            seed_members = _peek_seed_eligible_members(
                conn,
                provider=provider,
                origin_thread_id=origin_thread_id,
                max_members=max_members,
            )
            if not seed_members:
                return _quota_wake(conn)
            return {"batch_id": "", "members": seed_members, "seed_pending": True}
        batch_id, _thread_id, outbox_ids = target
        if batch_id:
            rows = conn.execute(
                "SELECT * FROM callback_outbox WHERE batch_id=? AND state IN ('pending', 'inflight') "
                "ORDER BY created_at ASC, outbox_id ASC",
                (batch_id,),
            ).fetchall()
        elif outbox_ids:
            rows = conn.execute(
                "SELECT * FROM callback_outbox WHERE outbox_id IN (%s) "
                "ORDER BY created_at ASC, outbox_id ASC" % ",".join("?" * len(outbox_ids)),
                tuple(outbox_ids),
            ).fetchall()
        else:
            # The rows vanished between two reads (a concurrent claim); there
            # is nothing to exclude, so stop and let the next poll re-read.
            return None
        rows = [
            row
            for row in rows
            if _outbox_member_deliverable(conn, row) and not _outbox_member_held(conn, row)
        ]
        if rows and not (
            skip_decided and all(_outbox_member_decided(conn, row) for row in rows)
        ):
            break
        # The claim would supersede this whole target and move on; so does
        # peek.  A watch (skip_decided) also moves past an already-decided
        # target, read-only: the claim still delivers it.  Each pass excludes
        # at least one row or batch, so it ends.
        if batch_id:
            skipped_batch_ids.add(batch_id)
        else:
            skipped_outbox_ids.update(outbox_ids)
    return {
        "batch_id": batch_id,
        # NF-2026-03412: only a decision-outcome member names its episode, so
        # peek_batch_decided can tell it from an ordinary review wake; every
        # other member keeps the three-key shape its readers already compare.
        "members": [
            {
                "task_id": str(row["task_id"]),
                "request_id": str(row["request_id"]),
                "state": str(row["transition"]),
                **(
                    {"episode_id": str(row["episode_id"])}
                    if _is_decision_outcome_member(row)
                    else {}
                ),
            }
            for row in rows
        ],
    }


# NF-2026-02499: one manager notice per provider quota EVENT (provider + reset
# window + the parked card ids), never one per card.  ``task_store`` owns the
# ``provider_quota_events`` table and its callback_state vocabulary; this module
# only delivers it.  The watch peek reports a pending event so the watch wakes
# on it with an empty outbox; ``callback_wait_with_quota_events`` hands pending
# events to a verified manager wait reply as ``quota_events``, flipping each
# 'pending' -> 'delivered' inside one write transaction, so delivery is exactly
# once.  A later card parked on the same window only appends its task id to the
# row (``task_store._record_provider_quota_event``) and never re-arms it.  The
# events are hub-wide: their ``provider`` is the refusing model route family,
# not the manager mailbox provider, so they are never filtered by route.
QUOTA_EVENT_CLAIM_LIMIT = 50
# A wait entered while a quota event is already pending returns promptly with
# it instead of blocking for the caller's whole timeout.
QUOTA_EVENT_WAKE_TIMEOUT_SECONDS = 1


def _pending_quota_event_rows(conn: sqlite3.Connection, *, limit: int) -> list[Any]:
    """Oldest-first pending quota events, bounded; an absent table is none."""
    try:
        return conn.execute(
            "SELECT event_id, provider, refusal_kind, reset_at, opened_at, "
            "last_refusal_at, task_ids_json, parked_total FROM "
            + task_store.PROVIDER_QUOTA_EVENTS_TABLE
            + " WHERE callback_state=? ORDER BY event_id ASC LIMIT ?",
            (task_store.QUOTA_EVENT_CALLBACK_PENDING, max(1, int(limit))),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return []
        raise


def peek_pending_quota_event_ids(
    conn: sqlite3.Connection, *, limit: int = QUOTA_EVENT_CLAIM_LIMIT
) -> list[int]:
    """Ids of the quota events a claim would deliver right now.  Read-only."""
    return [int(row[0]) for row in _pending_quota_event_rows(conn, limit=limit)]


def _quota_wake(conn: sqlite3.Connection) -> dict | None:
    """The watch-peek reply for pending quota events with nothing else queued.

    Carries only the stable event ids (no timestamps), so a ``--follow`` watch
    identifies it by content and emits it once; empty ``members`` is never
    ``peek_batch_decided``, so it always wakes the watch."""
    event_ids = peek_pending_quota_event_ids(conn)
    if not event_ids:
        return None
    return {"batch_id": "", "members": [], "quota_events_pending": event_ids}


def _quota_event_entry(row: Any) -> dict[str, Any]:
    try:
        task_ids = json.loads(str(row[6] or "[]"))
    except json.JSONDecodeError:
        task_ids = []
    if not isinstance(task_ids, list):
        task_ids = []
    return {
        "event_id": int(row[0]),
        "provider": str(row[1]),
        "refusal_kind": str(row[2]),
        "reset_at": str(row[3]),
        "opened_at": str(row[4]),
        "last_refusal_at": str(row[5]),
        "task_ids": [str(task_id) for task_id in task_ids],
        "parked_total": int(row[7]),
    }


def claim_pending_quota_events(
    conn: sqlite3.Connection, *, limit: int = QUOTA_EVENT_CLAIM_LIMIT
) -> list[dict[str, Any]]:
    """Deliver pending quota events exactly once: read and flip each to
    'delivered' in one write transaction.  Takes no write lock when nothing is
    pending; a concurrent claimer that flipped a row first keeps it."""
    if not peek_pending_quota_event_ids(conn, limit=1):
        return []
    claimed: list[dict[str, Any]] = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        for row in _pending_quota_event_rows(conn, limit=limit):
            updated = conn.execute(
                "UPDATE "
                + task_store.PROVIDER_QUOTA_EVENTS_TABLE
                + " SET callback_state=? WHERE event_id=? AND callback_state=?",
                (
                    task_store.QUOTA_EVENT_CALLBACK_DELIVERED,
                    int(row[0]),
                    task_store.QUOTA_EVENT_CALLBACK_PENDING,
                ),
            )
            if updated.rowcount == 1:
                claimed.append(_quota_event_entry(row))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return claimed


def callback_wait_with_quota_events(
    wait: Callable[[int, str, str], dict[str, Any]],
    connect: Callable[[], sqlite3.Connection],
    timeout_seconds: int,
    ack_batch_id: str = "",
    ack_lease_id: str = "",
) -> dict[str, Any]:
    """Run one manager callback wait and attach pending quota events to it.

    ``wait`` is the verified route's own wait (it owns identity, ack and the
    outbox claim).  Events are claimed only after it returns ``ok: True``, so a
    refused or failed wait leaves them pending for the next one.  A pending
    event shortens the wait to ``QUOTA_EVENT_WAKE_TIMEOUT_SECONDS`` so the
    manager woken for it is answered at once; the reply's status is untouched.

    The notice never fails the wait it rides on: a store that cannot be read
    is treated as no pending event, and a claim that fails rolls back (the
    events stay pending) and is named in ``quota_events_unavailable`` when a
    pending event was seen.
    """
    pending = False
    try:
        conn = connect()
        try:
            pending = bool(peek_pending_quota_event_ids(conn, limit=1))
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 -- the notice is advisory; the wait still runs
        pending = False
    reply = wait(
        QUOTA_EVENT_WAKE_TIMEOUT_SECONDS if pending else timeout_seconds,
        ack_batch_id,
        ack_lease_id,
    )
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        return reply
    try:
        conn = connect()
        try:
            events = claim_pending_quota_events(conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 -- rolled back; delivered by a later wait
        if pending:
            return {**reply, "quota_events_unavailable": type(exc).__name__}
        return reply
    if not events:
        return reply
    return {**reply, "quota_events": events}


# NF-2026-02453: the bounded final message of a provider_no_effect:blocked_with_finding
# run rides the card's terminal_review evidence; the claimed member carries it so the
# manager reads the finding without a log tail.
WORKER_FINAL_TEXT_MAX_BYTES = 4096


def _member_with_worker_final_text(conn: sqlite3.Connection, member: dict[str, Any]) -> dict[str, Any]:
    """``member`` plus ``worker_final_text`` when its card carries one; read-only, fail-open to ``member``."""
    try:
        row = conn.execute(
            "SELECT card_json FROM tasks WHERE task_id=?", (member.get("task_id"),)
        ).fetchone()
        card = json.loads(row[0] or "{}") if row is not None else {}
    except (sqlite3.Error, TypeError, ValueError):
        return member
    terminal_review = card.get("terminal_review") if isinstance(card, dict) else None
    evidence = terminal_review.get("evidence") if isinstance(terminal_review, dict) else None
    text = evidence.get("worker_final_text") if isinstance(evidence, dict) else None
    if isinstance(text, str) and text.strip():
        tail = text.encode("utf-8", "replace")[-WORKER_FINAL_TEXT_MAX_BYTES:]
        return {**member, "worker_final_text": tail.decode("utf-8", "ignore")}
    return member


def _claim_pending_callback_batch(
    conn: sqlite3.Connection,
    *,
    lease_seconds: int,
    max_members: int,
    provider: str,
    origin_thread_id: str,
    acknowledge: tuple[str, object] | None,
) -> tuple[dict | None, dict[str, Any] | None]:
    """Shared claim loop; ``acknowledge`` rides inside the first committed
    write transaction (re-applied only if that transaction rolled back)."""
    _ensure_callback_outbox_table(conn)
    _ensure_callback_batches_table(conn)
    provider = str(provider or "").strip().lower()
    origin_thread_id = str(origin_thread_id or "").strip()
    ack_pending = acknowledge is not None
    ack_attempts = 0
    ack_result: dict[str, Any] | None = None
    while True:
        conn.execute("BEGIN IMMEDIATE")
        try:
            now_iso = utc_now()
            if ack_pending and acknowledge is not None:
                # Ack BEFORE reclaiming expired leases: this is the same order
                # an explicit ``claude_callback_ack`` followed by a wait runs
                # in, so a lease that is still inflight is honoured exactly as
                # the standalone ack would honour it.  A re-apply after a
                # rollback may find the batch already delivered (the stale-
                # member supersede commits mid-transaction); that is the same
                # lease's own durable ack, not a refusal.
                ack_result = _acknowledge_inside_transaction(
                    conn,
                    batch_id=acknowledge[0],
                    lease_id=acknowledge[1],
                    provider=provider,
                    origin_thread_id=origin_thread_id,
                    now_iso=now_iso,
                    idempotent_on_delivered=ack_attempts > 0,
                )
                ack_attempts += 1
            # NF-2026-02703: an expired lease whose members are ALL decided is
            # settled here, not reclaimed and redelivered; any undecided member
            # keeps the redelivery exactly as before.
            _settle_expired_decided_batches(
                conn, now_iso, provider=provider, origin_thread_id=origin_thread_id,
            )
            _reclaim_expired_batches(conn, now_iso)

            target = _pick_unheld_claim_target(
                conn,
                provider=provider,
                origin_thread_id=origin_thread_id,
                now_iso=now_iso,
                max_members=max_members,
            )
            if target is None:
                conn.commit()
                return None, ack_result
            batch_id, thread_id, new_outbox_ids = target
            if not batch_id:
                batch_id = uuid.uuid4().hex
                for outbox_id in new_outbox_ids:
                    conn.execute(
                        "UPDATE callback_outbox SET batch_id=? WHERE outbox_id=?",
                        (batch_id, outbox_id),
                    )
                conn.execute(
                    """
                    INSERT INTO callback_batches(
                      batch_id, provider, origin_thread_id, state, created_at, updated_at, member_count
                    ) VALUES (?, ?, ?, 'pending', ?, ?, ?)
                    """,
                    (batch_id, provider, thread_id, now_iso, now_iso, len(new_outbox_ids)),
                )

            _detach_held_batch_members(conn, batch_id)
            remaining = _supersede_stale_batch_members(conn, batch_id)
            if remaining == 0:
                conn.execute(
                    "UPDATE callback_batches SET state='superseded', updated_at=? WHERE batch_id=?",
                    (utc_now(), batch_id),
                )
                conn.commit()
                ack_pending = False
                continue

            lease_id = uuid.uuid4().hex
            lease_expires_epoch = datetime.now(timezone.utc).timestamp() + max(1, lease_seconds)
            lease_expires_iso = datetime.fromtimestamp(
                lease_expires_epoch, tz=timezone.utc
            ).isoformat()
            updated = conn.execute(
                """
                UPDATE callback_batches
                SET state='inflight', lease_id=?, lease_expires_at=?,
                    attempts=attempts+1, updated_at=?, not_before_at=''
                WHERE batch_id=? AND state='pending'
                """,
                (lease_id, lease_expires_iso, utc_now(), batch_id),
            )
            if updated.rowcount != 1:
                # Rolled back: the ack rode on this transaction and is not
                # durable, so it is re-applied on the next iteration.
                conn.rollback()
                continue
            conn.execute(
                "UPDATE callback_outbox SET state='inflight', updated_at=? "
                "WHERE batch_id=? AND state='pending'",
                (utc_now(), batch_id),
            )
            batch_row = conn.execute(
                "SELECT * FROM callback_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
            member_rows = conn.execute(
                "SELECT * FROM callback_outbox WHERE batch_id=? AND state='inflight' "
                "ORDER BY created_at ASC, outbox_id ASC",
                (batch_id,),
            ).fetchall()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return {
            "batch_id": batch_id,
            "origin_thread_id": batch_row["origin_thread_id"],
            "lease_id": lease_id,
            "lease_expires_at": lease_expires_iso,
            "attempts": int(batch_row["attempts"]),
            "members": [_member_with_worker_final_text(conn, dict(m)) for m in member_rows],
        }, ack_result


def has_deliverable_callback(
    conn: sqlite3.Connection, *, provider: str, origin_thread_id: str,
) -> bool:
    """Non-mutating peek: is there a pending, currently-due callback for
    this exact verified route right now?

    Never claims, leases, or mutates anything -- a caller deciding whether
    a prompt delivery attempt is worthwhile (e.g. a push-delivery channel
    surfacing a wake to a verified Claude manager) can check this without
    consuming a claim cycle or racing the real ``claim_pending_callback_batch``
    caller for the lease."""
    _ensure_callback_outbox_table(conn)
    _ensure_callback_batches_table(conn)
    provider = str(provider or "").strip().lower()
    origin_thread_id = str(origin_thread_id or "").strip()
    if not provider or not origin_thread_id:
        return False
    now_iso = utc_now()
    row = conn.execute(
        """
        SELECT o.outbox_id FROM callback_outbox o
        LEFT JOIN callback_batches b ON b.batch_id = o.batch_id AND o.batch_id != ''
        WHERE o.state='pending' AND o.provider=? AND o.origin_thread_id=?
          AND (b.batch_id IS NULL OR (b.state='pending' AND (b.not_before_at='' OR b.not_before_at<=?)))
        LIMIT 1
        """,
        (provider, origin_thread_id, now_iso),
    ).fetchone()
    return row is not None


def _require_lease_id(lease_id: object) -> str:
    """Validate a caller-provided lease token before any mutating finalizer.

    Fail closed: ``lease_id`` must be a non-empty ``str`` -- never ``None``,
    a boolean, an int, or any other silently-coercible identity -- and is
    returned stripped. Missing/invalid tokens raise ``ValueError`` before any
    batch or outbox row is read or written; the current database row's lease
    is never consulted to substitute a missing token.
    """
    if not isinstance(lease_id, str):
        raise ValueError("lease_id is required and must be a non-empty string")
    stripped = lease_id.strip()
    if not stripped:
        raise ValueError("lease_id is required and must be a non-empty string")
    return stripped


def mark_batch_delivered(conn: sqlite3.Connection, batch_id: str, lease_id: str) -> bool:
    """Mark every still-inflight member of a delivered batch delivered,
    together, only after the matching turn/completed.

    Requires the exact caller-provided lease: the batch must still be the
    caller's inflight claim. A stale or mismatched lease fails closed --
    nothing is mutated and ``False`` is returned.
    """
    lease_id = _require_lease_id(lease_id)
    _ensure_callback_batches_table(conn)
    now = utc_now()
    updated = conn.execute(
        """
        UPDATE callback_batches
        SET state='delivered', updated_at=?
        WHERE batch_id=? AND lease_id=? AND state='inflight'
        """,
        (now, batch_id, lease_id),
    )
    if updated.rowcount != 1:
        conn.rollback()
        return False
    conn.execute(
        "UPDATE callback_outbox SET state='delivered', updated_at=? WHERE batch_id=? AND state='inflight'",
        (now, batch_id),
    )
    conn.commit()
    return True


def acknowledge_callback_batch_result(
    conn: sqlite3.Connection,
    batch_id: str,
    lease_id: str,
    *,
    provider: str,
    origin_thread_id: str,
    idempotent_on_delivered: bool = False,
) -> dict[str, Any]:
    """Acknowledge one exact leased batch and report why (NF-2026-02556).

    Same predicate as :func:`acknowledge_callback_batch`
    (:func:`_acknowledge_inside_transaction`), but the refusal/acceptance
    reason is returned.  With ``idempotent_on_delivered`` the same lease on
    the same provider/origin route that already delivered the batch (auto-acked
    by reference from a same-session accept/reject, or by the piggyback ack on
    the next wait) is acknowledged with reason ``already_delivered``; a
    delivered batch under a different lease or route is refused naming
    ``lease_mismatch`` / ``provider_mismatch`` / ``origin_thread_mismatch``
    instead of the generic ``batch_not_inflight:delivered``.  An unknown batch
    still refuses with ``batch_not_found``.
    """
    _ensure_callback_batches_table(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = _acknowledge_inside_transaction(
            conn,
            batch_id=batch_id,
            lease_id=lease_id,
            provider=provider,
            origin_thread_id=origin_thread_id,
            now_iso=utc_now(),
            idempotent_on_delivered=idempotent_on_delivered,
        )
        if (
            idempotent_on_delivered
            and not result["acknowledged"]
            and result["reason"] == "batch_not_inflight:delivered"
        ):
            row = conn.execute(
                "SELECT lease_id, provider, origin_thread_id "
                "FROM callback_batches WHERE batch_id=?",
                (result["batch_id"],),
            ).fetchone()
            if row is not None:
                if row["lease_id"] != str(lease_id).strip():
                    result["reason"] = "lease_mismatch"
                elif str(row["provider"] or "").lower() != str(provider or "").lower():
                    result["reason"] = "provider_mismatch"
                elif row["origin_thread_id"] != origin_thread_id:
                    result["reason"] = "origin_thread_mismatch"
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return result


def acknowledge_callback_batch(
    conn: sqlite3.Connection,
    batch_id: str,
    lease_id: str,
    *,
    provider: str,
    origin_thread_id: str,
) -> bool:
    """Acknowledge one exact leased batch after a manager received it.

    The lease, provider and originating thread must all match.  This keeps
    the MCP long-poll path two-phase: a dropped tool response is reclaimed
    after lease expiry instead of being falsely recorded as delivered.

    The predicate is :func:`_acknowledge_inside_transaction`, shared with the
    piggybacked ack of :func:`acknowledge_then_claim`, so the two ack paths
    can never drift.  A second ack of an already-delivered batch stays
    ``False`` here; :func:`acknowledge_callback_batch_result` is the
    idempotent, reason-returning variant.
    """
    result = acknowledge_callback_batch_result(
        conn,
        batch_id,
        lease_id,
        provider=provider,
        origin_thread_id=origin_thread_id,
    )
    return bool(result["acknowledged"])


def acknowledge_batch_by_reference(
    conn: sqlite3.Connection,
    *,
    provider: str,
    origin_thread_id: str,
    task_id: str = "",
    request_id: str = "",
) -> dict[str, Any]:
    """Acknowledge this route's inflight batch because the same verified
    session acted on one of its members.

    A manager that calls accept_review / reject_review /
    quality_reviewer_launch / agent_collect_result / task_show with a
    member's ``task_id`` or ``request_id`` has provably received the wake
    that named it, which is exactly the fact the explicit ack proves.  The
    batch is marked delivered with its OWN stored lease -- scoped to the
    exact ``provider`` + ``origin_thread_id`` and to a member that is still
    inflight in that batch.  Any other batch stays inflight and is reclaimed
    on lease expiry, as before.  Never raises on a missing reference: it
    reports ``acknowledged=False`` with a reason.
    """
    provider = str(provider or "").strip().lower()
    origin_thread_id = str(origin_thread_id or "").strip()
    task_id = str(task_id or "").strip()
    request_id = str(request_id or "").strip()
    if not provider or not origin_thread_id:
        return {"acknowledged": False, "batch_id": "", "reason": "route_identity_required"}
    if not task_id and not request_id:
        return {"acknowledged": False, "batch_id": "", "reason": "reference_required"}
    _ensure_callback_outbox_table(conn)
    _ensure_callback_batches_table(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        batches = conn.execute(
            "SELECT batch_id, lease_id FROM callback_batches "
            "WHERE state='inflight' AND provider=? AND origin_thread_id=? "
            "ORDER BY updated_at ASC, batch_id ASC",
            (provider, origin_thread_id),
        ).fetchall()
        for batch in batches:
            member = conn.execute(
                "SELECT task_id, request_id FROM callback_outbox "
                "WHERE batch_id=? AND state='inflight' AND ("
                "  (?<>'' AND task_id=?) OR (?<>'' AND request_id=?)"
                ") LIMIT 1",
                (batch["batch_id"], task_id, task_id, request_id, request_id),
            ).fetchone()
            if member is None:
                continue
            matched_by = (
                "task_id" if task_id and member["task_id"] == task_id else "request_id"
            )
            result = _acknowledge_inside_transaction(
                conn,
                batch_id=str(batch["batch_id"]),
                lease_id=str(batch["lease_id"] or ""),
                provider=provider,
                origin_thread_id=origin_thread_id,
                now_iso=utc_now(),
            )
            conn.commit()
            return {**result, "matched_by": matched_by, "task_id": str(member["task_id"] or "")}
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"acknowledged": False, "batch_id": "", "reason": "no_inflight_member_reference"}


def _rebind_candidate_rows(
    conn: sqlite3.Connection, provider: str, origin_thread_id: str, skip_live_origins: bool,
) -> list[sqlite3.Row]:
    """Pending rows of ``provider`` filed on an origin other than the target.

    With ``skip_live_origins`` the rows of an origin seen within
    ROUTE_LIVE_WINDOW are left out: that seat is still waiting, so its wakes
    are not this route's to take. Liveness is read through
    :func:`_route_origin_seen_recently`, never a second predicate; the stamp
    table must exist already (the caller ensures it before any transaction).
    """
    rows = conn.execute(
        "SELECT outbox_id, batch_id, task_id, transition, episode_id, request_id, origin_thread_id "
        "FROM callback_outbox "
        "WHERE provider=? AND state='pending' AND origin_thread_id<>?",
        (provider, origin_thread_id),
    ).fetchall()
    if not skip_live_origins:
        return rows
    live_cache: dict[str, bool] = {}
    return [
        row for row in rows
        if not _route_origin_seen_recently(
            conn, provider, str(row["origin_thread_id"] or ""), live_cache, readonly=True,
        )
    ]


def rebind_pending_callbacks(
    conn: sqlite3.Connection,
    *,
    provider: str,
    origin_thread_id: str,
    skip_live_origins: bool = False,
) -> int:
    """Move only durable, unconsumed callbacks to a verified manager route.

    This is the reload/session-rollover path.  Inflight deliveries are never
    stolen.  Existing pending batches are superseded and their members become
    unbatched so the new manager can claim them immediately.

    NF-2026-03254: a waiting manager passes ``skip_live_origins=True`` so it
    adopts only the rows of a same-provider origin that was NOT seen within
    ROUTE_LIVE_WINDOW (a closed or replaced seat); a seat still waiting keeps
    its wakes, and another provider's rows are never selected. The waiting
    seat stamps its own liveness before it calls this, so of two managers
    waiting at once the first takes a dead origin's rows (one write
    transaction) and the second then sees them on a live origin. With nothing
    to take it returns 0 without opening a write transaction.
    """
    _ensure_callback_outbox_table(conn)
    _ensure_callback_batches_table(conn)
    provider = str(provider or "").strip().lower()
    origin_thread_id = str(origin_thread_id or "").strip()
    if not provider or not origin_thread_id:
        raise ValueError("provider and origin_thread_id are required")
    if skip_live_origins:
        # The stamp-table DDL commits, so it runs before BEGIN IMMEDIATE; the
        # cheap pre-read keeps a wait loop from taking the write lock per poll.
        _ensure_callback_route_seen_table(conn)
        if not _rebind_candidate_rows(conn, provider, origin_thread_id, True):
            return 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        candidates = _rebind_candidate_rows(conn, provider, origin_thread_id, skip_live_origins)
        rows = []
        now = utc_now()
        for row in candidates:
            # NF-2026-03412: the one delivery predicate, so a decision-outcome row
            # is moved with the rest and a stale reviewer row is pruned as the claim does.
            if _outbox_member_deliverable(conn, row):
                rows.append(row)
                continue
            conn.execute(
                "UPDATE callback_outbox SET state='superseded', "
                "last_error='task_no_longer_in_matching_terminal_state_or_episode', "
                "updated_at=? WHERE outbox_id=? AND state='pending'",
                (now, row["outbox_id"]),
            )
            append_event(
                conn,
                row["task_id"],
                "callback_superseded",
                "",
                {
                    "transition": row["transition"],
                    "reason": "stale_pending_pruned_before_route_rebind",
                },
            )
        batch_ids = {str(row["batch_id"] or "") for row in rows if row["batch_id"]}
        for batch_id in batch_ids:
            conn.execute(
                "UPDATE callback_batches SET state='superseded', lease_id='', "
                "lease_expires_at='', updated_at=? WHERE batch_id=? AND state='pending'",
                (now, batch_id),
            )
        # NF-2026-01064: move one row at a time. A legacy database may still
        # carry the table-level UNIQUE(task_id, transition, origin_thread_id,
        # episode_id, request_id); one bulk UPDATE then aborted the whole
        # rebind (and the dispatcher start behind it) as soon as a single
        # candidate collided with a row the target route already holds.
        moved = 0
        for row in rows:
            if _route_holds_live_twin(conn, provider, origin_thread_id, row):
                _supersede_as_route_duplicate(conn, row, now)
                continue
            try:
                cursor = conn.execute(
                    "UPDATE callback_outbox SET origin_thread_id=?, batch_id='', "
                    "lease_id='', lease_expires_at='', last_error='', updated_at=? "
                    "WHERE outbox_id=? AND state='pending'",
                    (origin_thread_id, now, row["outbox_id"]),
                )
            except sqlite3.IntegrityError:
                # Only the legacy UNIQUE can refuse this move (e.g. a
                # superseded twin already on the route): the statement alone
                # is aborted, the transaction stays open.
                _supersede_as_route_duplicate(conn, row, now)
                continue
            moved += max(int(cursor.rowcount or 0), 0)
        _supersede_route_duplicates(conn, provider, origin_thread_id, now)
        conn.commit()
        return moved
    except Exception:
        conn.rollback()
        raise


ROUTE_DUPLICATE_REASON = "duplicate_of_live_callback_on_route"


def _route_holds_live_twin(
    conn: sqlite3.Connection, provider: str, origin_thread_id: str, row: sqlite3.Row,
) -> bool:
    """Does the target route already hold a live row with ``row``'s identity?

    Identity is (task_id, transition, episode_id, request_id) -- the legacy
    UNIQUE minus the origin being rewritten. A superseded twin is not live, so
    on a fresh schema the candidate still moves; on a legacy schema the UNIQUE
    refuses that move and the caller supersedes on IntegrityError instead.
    """
    return conn.execute(
        "SELECT 1 FROM callback_outbox WHERE provider=? AND origin_thread_id=? "
        "AND task_id=? AND transition=? AND episode_id=? AND request_id=? "
        "AND state IN ('pending','inflight','delivered') AND outbox_id<>? LIMIT 1",
        (
            provider, origin_thread_id, row["task_id"], row["transition"],
            row["episode_id"], row["request_id"], row["outbox_id"],
        ),
    ).fetchone() is not None


def _supersede_as_route_duplicate(conn: sqlite3.Connection, row: sqlite3.Row, now: str) -> None:
    """Supersede one pending row as a duplicate of a callback its route holds."""
    conn.execute(
        "UPDATE callback_outbox SET state='superseded', last_error=?, updated_at=? "
        "WHERE outbox_id=? AND state='pending'",
        (ROUTE_DUPLICATE_REASON, now, row["outbox_id"]),
    )
    append_event(
        conn, row["task_id"], "callback_superseded", "",
        {"transition": row["transition"], "reason": ROUTE_DUPLICATE_REASON},
    )


def _supersede_route_duplicates(
    conn: sqlite3.Connection, provider: str, origin_thread_id: str, now: str,
) -> int:
    """NF-2026-00843: one route holds one wake per (task, transition, episode).

    A rebind moves rows from many origins onto one, so the route can end up
    holding the same wake twice, or a pending copy of one it already leased or
    delivered. Keep the inflight/delivered row, else the oldest pending one, and
    supersede the other pending copies; a pending batch left empty is superseded.
    """
    dupes = conn.execute(
        "SELECT o.outbox_id, o.batch_id, o.task_id, o.transition FROM callback_outbox o "
        "WHERE o.provider=? AND o.origin_thread_id=? AND o.state='pending' AND EXISTS ("
        " SELECT 1 FROM callback_outbox d WHERE d.provider=o.provider"
        " AND d.origin_thread_id=o.origin_thread_id AND d.task_id=o.task_id"
        " AND d.transition=o.transition AND d.episode_id=o.episode_id"
        " AND (d.state IN ('inflight','delivered')"
        "      OR (d.state='pending' AND d.outbox_id<o.outbox_id)))",
        (provider, origin_thread_id),
    ).fetchall()
    batches: set[str] = set()
    for row in dupes:
        _supersede_as_route_duplicate(conn, row, now)
        if row["batch_id"]:
            batches.add(str(row["batch_id"]))
    _supersede_emptied_batches(conn, batches, now)
    return len(dupes)


# Adoption moves wakes between the providers' own lanes. The Manager Chat
# seat mirrors every lane already, so it neither adopts nor is adopted from;
# a card whose coordinator_provider is manager_chat still has its lane rows
# adopted like any other card.
_ADOPTABLE_PROVIDERS = _LANE_PROVIDERS


def adopt_pending_callbacks(
    conn: sqlite3.Connection,
    *,
    provider: str,
    origin_thread_id: str,
) -> dict[str, int]:
    """NF-2026-00843: hand other providers' pending wakes to the verified manager.

    :func:`rebind_pending_callbacks` moves rows only within one provider, so a
    wake enqueued for a previous Codex manager was invisible to a new Claude
    manager (and back). For every PENDING row of another provider whose task is
    still in that terminal episode, this files one row on the adopting route
    with the same task/transition/episode/event/request identity, then retires
    the original as ``superseded`` (``adopted_by_<provider>``) with its recovery
    budget spent, so neither its own dispatcher nor a verified-route seed can
    revive it. The original row and a ``callback_adopted`` event keep the
    originating route as provenance. Inflight, delivered and dead-letter rows
    are never touched. When the adopting route already holds that wake live,
    the original is retired as a duplicate; when its copy was retired, nothing
    moves. One transaction; events are written after the commit.
    """
    _ensure_callback_outbox_table(conn)
    _ensure_callback_batches_table(conn)
    provider = str(provider or "").strip().lower()
    origin_thread_id = str(origin_thread_id or "").strip()
    if provider not in _ADOPTABLE_PROVIDERS or not origin_thread_id:
        raise ValueError("a codex/claude/copilot provider and origin_thread_id are required")
    others = tuple(p for p in _ADOPTABLE_PROVIDERS if p != provider)
    adopted = duplicates = 0
    events: list[tuple[str, dict[str, str]]] = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        candidates = conn.execute(
            "SELECT outbox_id, batch_id, task_id, provider, origin_thread_id, transition, "
            "episode_id, event_id, request_id FROM callback_outbox "
            f"WHERE state='pending' AND provider IN ({', '.join('?' for _ in others)}) "
            "ORDER BY created_at ASC, outbox_id ASC",
            others,
        ).fetchall()
        now = utc_now()
        batches: set[str] = set()
        for row in candidates:
            key = (row["task_id"], row["transition"], row["episode_id"])
            if not _outbox_member_deliverable(conn, row):
                continue  # stale: prune/claim supersede it, adoption never revives it
            mine = conn.execute(
                "SELECT state FROM callback_outbox WHERE task_id=? AND provider=? "
                "AND origin_thread_id=? AND transition=? AND episode_id=? "
                "ORDER BY outbox_id DESC LIMIT 1",
                (key[0], provider, origin_thread_id, key[1], key[2]),
            ).fetchone()
            if mine is not None and mine["state"] not in ("pending", "inflight", "delivered"):
                continue
            if mine is None:
                try:
                    conn.execute(
                        "INSERT INTO callback_outbox(task_id, provider, origin_thread_id, transition, "
                        "episode_id, event_id, request_id, state, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                        (key[0], provider, origin_thread_id, key[1], key[2],
                         row["event_id"], row["request_id"], now, now),
                    )
                except sqlite3.IntegrityError:
                    continue  # a legacy UNIQUE row owns this identity; leave the original
                outcome = "adopted"
                adopted += 1
            else:
                outcome = "duplicate"
                duplicates += 1
            conn.execute(
                "UPDATE callback_outbox SET state='superseded', last_error=?, "
                "recovery_count=recovery_count+1, updated_at=? WHERE outbox_id=? AND state='pending'",
                (f"adopted_by_{provider}" if outcome == "adopted" else ROUTE_DUPLICATE_REASON,
                 now, row["outbox_id"]),
            )
            if row["batch_id"]:
                batches.add(str(row["batch_id"]))
            events.append((str(key[0]), {
                "transition": str(key[1]),
                "episode_id": str(key[2]),
                "outcome": outcome,
                "from_provider": str(row["provider"]),
                "from_origin_thread_id": str(row["origin_thread_id"]),
                "to_provider": provider,
            }))
        _supersede_emptied_batches(conn, batches, now)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    for task_id, payload in events:
        append_event(conn, task_id, "callback_adopted", "", payload)
    return {"scanned": len(candidates), "adopted": adopted, "duplicates_superseded": duplicates}


STALE_PENDING_PRUNE_REASON = "stale_pending_pruned"


def pending_callback_providers(conn: sqlite3.Connection) -> list[str]:
    """Every provider family with undelivered work, sorted, never empty strings.

    The Manager Chat wake consumer owns callbacks from every family (a seat
    on any backend must see worker terminals launched under any other), so
    it iterates this list instead of assuming one provider.
    """
    _ensure_callback_outbox_table(conn)
    _ensure_callback_batches_table(conn)
    families: set[str] = set()
    for row in conn.execute(
        "SELECT DISTINCT provider FROM callback_outbox WHERE state='pending'"
    ).fetchall():
        name = str(row["provider"] or "").strip().lower()
        if name:
            families.add(name)
    for row in conn.execute(
        "SELECT DISTINCT provider FROM callback_batches WHERE state='pending'"
    ).fetchall():
        name = str(row["provider"] or "").strip().lower()
        if name:
            families.add(name)
    return sorted(families)


def prune_stale_pending_callbacks(
    conn: sqlite3.Connection,
    *,
    provider: str = "",
) -> dict[str, int]:
    """Supersede pending outbox rows whose task no longer matches the
    terminal state/episode that produced them -- keyed on task state, not
    on a route.

    This is the prune loop :func:`rebind_pending_callbacks` runs before a
    route rebind, lifted out so it can run on its own cadence: a pending
    wake for a task that was since accepted, rejected, superseded or archived
    fences task hygiene (``callback_live``) for as long as nobody happens to
    call the rebind path.  Measured 2026-09-08: 84 pending Claude rows, age
    p50 124 h, every one bound to a task that had already left its terminal
    state.  Exactly the same rule decides here as in the rebind and in the
    claim-time recheck: :func:`_task_still_in_matching_terminal_state`.  A
    pending wake for a task still in review stays pending.

    ``callback_superseded`` is recorded per pruned row, as the rebind does.
    A pending batch left with no live member is superseded as well so it
    can never be claimed empty.
    """
    _ensure_callback_outbox_table(conn)
    _ensure_callback_batches_table(conn)
    provider = str(provider or "").strip().lower()
    provider_where = " AND provider=?" if provider else ""
    params: tuple[str, ...] = (provider,) if provider else ()
    conn.execute("BEGIN IMMEDIATE")
    try:
        candidates = conn.execute(
            "SELECT outbox_id, batch_id, task_id, transition, episode_id, request_id "
            "FROM callback_outbox WHERE state='pending'" + provider_where +
            " ORDER BY created_at ASC, outbox_id ASC",
            params,
        ).fetchall()
        pruned = 0
        touched_batches: set[str] = set()
        now = utc_now()
        for row in candidates:
            if _outbox_member_deliverable(conn, row):
                continue
            conn.execute(
                "UPDATE callback_outbox SET state='superseded', "
                "last_error='task_no_longer_in_matching_terminal_state_or_episode', "
                "updated_at=? WHERE outbox_id=? AND state='pending'",
                (now, row["outbox_id"]),
            )
            # ``append_event`` commits (as it does inside the rebind loop);
            # each pruned row is therefore durable on its own.
            append_event(
                conn,
                row["task_id"],
                "callback_superseded",
                "",
                {"transition": row["transition"], "reason": STALE_PENDING_PRUNE_REASON},
            )
            pruned += 1
            if row["batch_id"]:
                touched_batches.add(str(row["batch_id"]))
        batches_superseded = _supersede_emptied_batches(conn, touched_batches, now)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {
        "scanned": len(candidates),
        "pruned": pruned,
        "batches_superseded": batches_superseded,
    }


# NF-2026-01962: a polling (manager_inbox) route drains its pending backlog
# only when the manager asks.  A pending row that nobody claimed within this
# bound is abandoned work, not a wake still owed: the sweep below moves it out
# of 'pending', and dispatcher_health flags a manager inbox only once its
# oldest pending row is older than this.  One definition for both.
CALLBACK_BACKLOG_MAX_AGE_SECONDS = 7 * 24 * 3600
EXPIRED_BACKLOG_REASON = "expired_backlog"
CALLBACK_BACKLOG_EXPIRED_EVENT = "callback_backlog_expired"
# NF-2026-02415: the live wake a polling Claude manager is missing.  Surfaced
# by dispatcher_health as `remediation` beside manager_inbox_no_live_delivery.
_WATCH_COMMAND = tool_guard_hook.manager_watch_command(None, None, provider=None, timeout=None)
MANAGER_INBOX_REMEDIATION = (
    "Start the background watcher once per session, under the host's line monitor "
    "(in Claude Code, the Monitor tool streams each stdout line): "
    f"`{_WATCH_COMMAND}`. "
    "It stays alive and prints one `callback_pending` line per pending batch "
    "without claiming it; on each line call aiworkhub_claude_callback_wait, then "
    "immediately aiworkhub_claude_callback_ack, with no restart (wake -> callback_wait "
    "-> ack loop). Hosts without a line monitor run it without --follow; that "
    "one-shot form exits on each callback and is restarted after the ack."
)


# Public name for the store's one ISO-8601 parser (health reads backlog age).
parse_utc_timestamp = _parse_instant


def _live_lease_batch_ids(
    conn: sqlite3.Connection, provider: str, current: datetime,
) -> set[str]:
    """Inflight batches of ``provider`` whose delivery lease is still live.

    A lease is live unless its ``lease_expires_at`` is provably in the past:
    an empty or unreadable stamp fails closed (treated as live), so the sweep
    never expires work a transport may still be delivering and the backlog
    never hides it.
    """
    live: set[str] = set()
    for row in conn.execute(
        "SELECT batch_id, lease_expires_at FROM callback_batches "
        "WHERE state='inflight' AND provider=?",
        (provider,),
    ).fetchall():
        expires = _parse_instant(row["lease_expires_at"])
        if expires is None or expires >= current:
            live.add(str(row["batch_id"]))
    return live


def manager_inbox_backlog(
    conn: sqlite3.Connection,
    *,
    provider: str,
    origin_thread_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Pending backlog of ONE manager route (``provider`` + origin thread).

    ``backlog_count`` counts ``state='pending'`` rows of that route that are
    not members of a live-lease inflight batch; ``oldest_pending_at`` is the
    oldest such ``created_at`` (``''`` when empty).  This is the backlog
    ``dispatcher_health`` judges for a verified manager inbox.  Read-only.
    """
    provider = str(provider or "").strip()
    origin = str(origin_thread_id or "").strip()
    if not provider or not origin:
        raise ValueError("manager_inbox_backlog requires provider and origin_thread_id")
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    live = _live_lease_batch_ids(conn, provider, current)
    count = 0
    oldest = ""
    oldest_at: datetime | None = None
    unreadable = ""
    for row in conn.execute(
        "SELECT batch_id, created_at FROM callback_outbox "
        "WHERE state='pending' AND provider=? AND origin_thread_id=?",
        (provider, origin),
    ).fetchall():
        if row["batch_id"] and str(row["batch_id"]) in live:
            continue
        count += 1
        raw = str(row["created_at"] or "")
        created = _parse_instant(raw)
        if created is None:
            # Fail closed: surface the unreadable stamp so health cannot
            # mistake it for a fresh backlog.
            unreadable = unreadable or raw or "unreadable"
        elif oldest_at is None or created < oldest_at:
            oldest_at, oldest = created, raw
    return {"backlog_count": count, "oldest_pending_at": unreadable or oldest}


def expire_stale_pending_backlog(
    conn: sqlite3.Connection,
    *,
    provider: str,
    max_age_seconds: int = CALLBACK_BACKLOG_MAX_AGE_SECONDS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Supersede ``provider``'s pending callbacks older than ``max_age_seconds``.

    Scoped to the calling manager's provider (every origin thread of it, so a
    dead or other-session backlog of that provider drains); another
    provider's rows are never touched.  Only ``state='pending'`` rows whose
    ``created_at`` is provably older than the bound move (to ``superseded``
    with ``last_error='expired_backlog'``); a row with an unreadable stamp, a
    younger row, a member of an inflight batch whose lease is still live, and
    every inflight/delivered/dead-letter row stay untouched.  A pending member
    of an inflight batch whose lease has EXPIRED is stale and is swept.  A
    batch left with no live member is superseded so it can never be claimed
    empty.  Exactly one ``callback_backlog_expired`` audit event per sweep
    records the count, the age bound, and the provider/origin of every
    superseded row; a sweep that expires nothing writes no event.  A write
    path -- never call it from a health read.
    """
    provider = str(provider or "").strip()
    if not provider:
        raise ValueError("expire_stale_pending_backlog requires the caller's provider")
    bound = int(max_age_seconds)
    if bound <= 0:
        raise ValueError("max_age_seconds must be positive")
    _ensure_callback_outbox_table(conn)
    _ensure_callback_batches_table(conn)
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = current - timedelta(seconds=bound)
    conn.execute("BEGIN IMMEDIATE")
    try:
        live = _live_lease_batch_ids(conn, provider, current)
        candidates = conn.execute(
            "SELECT outbox_id, task_id, provider, origin_thread_id, batch_id, created_at "
            "FROM callback_outbox WHERE state='pending' AND provider=? "
            "ORDER BY created_at ASC, outbox_id ASC",
            (provider,),
        ).fetchall()
        stamp = utc_now()
        superseded: list[dict[str, Any]] = []
        touched_batches: set[str] = set()
        for row in candidates:
            if row["batch_id"] and str(row["batch_id"]) in live:
                continue
            created = _parse_instant(row["created_at"])
            if created is None or created >= cutoff:
                continue
            updated = conn.execute(
                "UPDATE callback_outbox SET state='superseded', last_error=?, updated_at=? "
                "WHERE outbox_id=? AND state='pending' AND provider=?",
                (EXPIRED_BACKLOG_REASON, stamp, row["outbox_id"], provider),
            )
            if updated.rowcount == 1:
                superseded.append({
                    "outbox_id": int(row["outbox_id"]),
                    "task_id": str(row["task_id"] or ""),
                    "provider": str(row["provider"] or ""),
                    "origin_thread_id": str(row["origin_thread_id"] or ""),
                })
                if row["batch_id"]:
                    touched_batches.add(str(row["batch_id"]))
        # Touched batches are pending ones or inflight ones whose lease has
        # expired (live-lease members were skipped above).
        batches_superseded = _supersede_emptied_batches(
            conn, touched_batches, stamp, states=("pending", "inflight"),
        )
        expired = len(superseded)
        if expired:
            # ``append_event`` commits the whole sweep with its audit record.
            append_event(
                conn,
                "",
                CALLBACK_BACKLOG_EXPIRED_EVENT,
                "",
                {
                    "count": expired,
                    "provider": provider,
                    "max_age_seconds": bound,
                    "cutoff": cutoff.isoformat(),
                    "reason": EXPIRED_BACKLOG_REASON,
                    "batches_superseded": batches_superseded,
                    "superseded": superseded,
                },
            )
        else:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {
        "expired": expired,
        "batches_superseded": batches_superseded,
        "max_age_seconds": bound,
        "provider": provider,
    }


DECIDED_TASK_SUPERSEDE_REASON = "task_decided"
_DECIDED_TASK_STATUSES = ("finished", "archived", "superseded")


def _supersede_emptied_batches(
    conn: sqlite3.Connection,
    batch_ids: set[str],
    now: str,
    *,
    states: tuple[str, ...] = ("pending",),
) -> int:
    """Supersede each batch in ``batch_ids`` that has no pending/inflight
    member left and is still in one of ``states``; returns how many were."""
    placeholders = ",".join("?" for _ in states)
    batches_superseded = 0
    for batch_id in sorted(batch_ids):
        live = conn.execute(
            "SELECT 1 FROM callback_outbox WHERE batch_id=? "
            "AND state IN ('pending','inflight') LIMIT 1",
            (batch_id,),
        ).fetchone()
        if live is not None:
            continue
        emptied = conn.execute(
            "UPDATE callback_batches SET state='superseded', lease_id='', "
            "lease_expires_at='', updated_at=? WHERE batch_id=? "
            f"AND state IN ({placeholders})",
            (now, batch_id, *states),
        )
        batches_superseded += int(emptied.rowcount == 1)
    return batches_superseded


def supersede_decided_task_callbacks(conn: sqlite3.Connection) -> dict[str, int]:
    """Supersede pending and dead-letter outbox rows whose task is decided.

    A task that is finished, archived or superseded -- or no longer exists --
    can never be woken usefully again, yet its undelivered row fences task
    hygiene (``callback_live``) forever.  Unlike
    :func:`prune_stale_pending_callbacks` this also retires ``dead_letter``
    rows, and it keys on the task's decided status alone.  Inflight rows and
    rows of undecided (review, blocked, running ...) tasks are never touched.
    A pending accept-outcome wake announces the decision itself, so its task
    is always decided: it stays for ``CALLBACK_BACKLOG_MAX_AGE_SECONDS``.
    ``callback_superseded`` is recorded per row; a batch left with no live
    member is superseded as well.
    """
    _ensure_callback_outbox_table(conn)
    _ensure_callback_batches_table(conn)
    status_marks = ",".join("?" for _ in _DECIDED_TASK_STATUSES)
    outcome_cutoff = (
        datetime.now(timezone.utc) - timedelta(seconds=CALLBACK_BACKLOG_MAX_AGE_SECONDS)
    ).isoformat()
    conn.execute("BEGIN IMMEDIATE")
    try:
        candidates = conn.execute(
            "SELECT o.outbox_id, o.batch_id, o.task_id, o.transition, o.state "
            "FROM callback_outbox o LEFT JOIN tasks t ON t.task_id = o.task_id "
            "WHERE o.state IN ('pending','dead_letter') "
            f"AND (t.task_id IS NULL OR t.status IN ({status_marks})) "
            "AND NOT (o.state='pending' AND substr(o.episode_id, 1, ?)=? "
            "AND o.created_at >= ?) "
            "ORDER BY o.created_at ASC, o.outbox_id ASC",
            (
                *_DECIDED_TASK_STATUSES,
                len(DECISION_OUTCOME_EPISODE_PREFIX),
                DECISION_OUTCOME_EPISODE_PREFIX,
                outcome_cutoff,
            ),
        ).fetchall()
        superseded = 0
        touched_batches: set[str] = set()
        now = utc_now()
        for row in candidates:
            updated = conn.execute(
                "UPDATE callback_outbox SET state='superseded', last_error=?, "
                "lease_id='', lease_expires_at='', updated_at=? "
                "WHERE outbox_id=? AND state IN ('pending','dead_letter')",
                (DECIDED_TASK_SUPERSEDE_REASON, now, row["outbox_id"]),
            )
            if updated.rowcount != 1:
                continue
            append_event(
                conn,
                row["task_id"],
                "callback_superseded",
                "",
                {
                    "transition": row["transition"],
                    "reason": DECIDED_TASK_SUPERSEDE_REASON,
                    "prior_state": row["state"],
                },
            )
            superseded += 1
            if row["batch_id"]:
                touched_batches.add(str(row["batch_id"]))
        batches_superseded = _supersede_emptied_batches(
            conn, touched_batches, now, states=("pending", "dead_letter"),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {
        "scanned": len(candidates),
        "superseded": superseded,
        "batches_superseded": batches_superseded,
    }


# NF-2026-02703: a decision on a card settles the leased batch that carried
# its wake, so the manager never has to ack it by hand.
SETTLED_BY_DECISION_REASON = "settled_by_decision"


def _outbox_member_settled_by_decision(
    conn: sqlite3.Connection, member: sqlite3.Row, *, decided_task_id: str = "",
) -> bool:
    """One predicate for "this inflight member needs no further wake".

    Composes :func:`_outbox_member_decided` (done/finished/archived or
    ``archived_at``) with the ``superseded`` status of ``_DECIDED_TASK_STATUSES``.
    ``decided_task_id`` names the card whose decision write just committed
    (accept, reject_review, archive, supersede): its review wake is decided
    even when the card went back to ``pending``.  Unknown is never decided.
    """
    if _is_decision_outcome_member(member):
        return False  # NF-2026-03412: an outcome wake is never settled by a decision
    if _outbox_member_decided(conn, member):
        return True
    if str(member["transition"] or "").strip().lower() not in DECIDED_SKIPPABLE_TRANSITIONS:
        return False
    if decided_task_id and str(member["task_id"] or "") == decided_task_id:
        return True
    if not _table_exists(conn, "tasks"):
        return False
    row = conn.execute(
        "SELECT status FROM tasks WHERE task_id=?", (member["task_id"],)
    ).fetchone()
    return row is not None and str(row[0] or "").strip().lower() in _DECIDED_TASK_STATUSES


def _settle_batch_inside_transaction(
    conn: sqlite3.Connection, batch_id: str, now_iso: str, *, decided_task_id: str = "",
) -> bool:
    """Acknowledge one inflight batch whose every inflight member is decided.

    Runs inside a caller-owned write transaction.  The batch keeps its lease
    id (so a later explicit ack is recognised as ``already_settled``) and is
    marked ``delivered`` with ``settled_reason``.  A batch with any undecided
    member -- or no inflight member at all -- is left untouched.
    """
    members = conn.execute(
        "SELECT outbox_id, task_id, request_id, transition, episode_id FROM callback_outbox "
        "WHERE batch_id=? AND state='inflight' ORDER BY created_at ASC, outbox_id ASC",
        (batch_id,),
    ).fetchall()
    if not members:
        return False
    if not all(
        _outbox_member_settled_by_decision(conn, m, decided_task_id=decided_task_id)
        for m in members
    ):
        return False
    updated = conn.execute(
        "UPDATE callback_batches SET state='delivered', settled_reason=?, updated_at=? "
        "WHERE batch_id=? AND state='inflight'",
        (SETTLED_BY_DECISION_REASON, now_iso, batch_id),
    )
    if updated.rowcount != 1:
        return False
    conn.execute(
        "UPDATE callback_outbox SET state='delivered', updated_at=? "
        "WHERE batch_id=? AND state='inflight'",
        (now_iso, batch_id),
    )
    # ``append_event`` commits; the settle must stay inside the caller's one
    # transaction, so the audit rows are written with the same INSERT and no
    # commit.  A store without a ``task_events`` table (a callback-only
    # database) has no audit trail to extend; the settle itself still stands.
    if not _table_exists(conn, "task_events"):
        return True
    for member in members:
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                member["task_id"],
                "callback_settled",
                "",
                json.dumps(
                    {
                        "batch_id": batch_id,
                        "outbox_id": member["outbox_id"],
                        "request_id": member["request_id"],
                        "transition": member["transition"],
                        "reason": SETTLED_BY_DECISION_REASON,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now_iso,
            ),
        )
    return True


def settle_decided_leased_batches(
    conn: sqlite3.Connection, *, task_id: str, decided_now: bool = True,
) -> list[str]:
    """Acknowledge every inflight batch containing ``task_id`` whose members
    are all decided; return the settled batch ids (empty when none).

    ``decided_now`` is the caller's statement that a decision write for
    ``task_id`` just committed, so that card's own review wake counts as
    decided.  Batches without ``task_id``, and batches with an undecided
    member, are never touched.  One ``BEGIN IMMEDIATE`` covers the pass.
    """
    task_id = str(task_id or "").strip()
    if not task_id:
        return []
    _ensure_callback_outbox_table(conn)
    _ensure_callback_batches_table(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        now_iso = utc_now()
        batch_ids = [
            str(row["batch_id"])
            for row in conn.execute(
                "SELECT DISTINCT o.batch_id FROM callback_outbox o "
                "JOIN callback_batches b ON b.batch_id = o.batch_id "
                "WHERE o.task_id=? AND o.state='inflight' AND b.state='inflight' "
                "ORDER BY o.batch_id ASC",
                (task_id,),
            ).fetchall()
        ]
        settled = [
            batch_id
            for batch_id in batch_ids
            if _settle_batch_inside_transaction(
                conn, batch_id, now_iso, decided_task_id=task_id if decided_now else "",
            )
        ]
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return settled


def _settle_expired_decided_batches(
    conn: sqlite3.Connection, now_iso: str, *, provider: str, origin_thread_id: str,
) -> list[str]:
    """Claim-path twin of :func:`settle_decided_leased_batches`: this route's
    expired-lease batches whose members are all decided are settled instead of
    being reclaimed and redelivered.  Runs inside the claim transaction."""
    settled: list[str] = []
    for batch_id in _expired_batch_ids(conn, now_iso):
        route = conn.execute(
            "SELECT provider, origin_thread_id FROM callback_batches WHERE batch_id=?",
            (batch_id,),
        ).fetchone()
        if (
            route is None
            or str(route["provider"] or "").lower() != provider
            or route["origin_thread_id"] != origin_thread_id
        ):
            continue
        if _settle_batch_inside_transaction(conn, batch_id, now_iso):
            settled.append(batch_id)
    return settled


# NF-2026-02109: review_action_outbox states after which an action can never
# run again. A chain with an action outside this set (pending/leased, or an
# unknown state) is live: it holds the deferred manager wake, bounded by
# DEFERRED_REVIEW_LIVE_CHAIN_CEILING.
_REVIEW_CHAIN_TERMINAL_ACTION_STATES = frozenset({"completed", "failed", "retired"})


class _SeedDecision(NamedTuple):
    """What ``seed_missing_review_callbacks`` would do for one task row."""

    task_id: str
    transition: str
    episode_id: str
    callback_origin: str
    request_id: str
    event_id: str
    # The dead-letter/superseded outbox row the seed re-arms instead of
    # inserting a new one; None means a fresh enqueue.
    recover_row: Any


def _card_review_request_ids(card: dict) -> list[str]:
    """Every request id a card records for its current review, sorted."""
    terminal_review = card.get("terminal_review")
    terminal_review = terminal_review if isinstance(terminal_review, dict) else {}
    evidence = terminal_review.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    return sorted(
        {
            candidate.strip()
            for candidate in (
                card.get("launch_request_id"),
                card.get("request_id"),
                evidence.get("request_id"),
                terminal_review.get("request_id"),
            )
            if isinstance(candidate, str) and candidate.strip()
        }
    )


def _review_chain_state(conn: sqlite3.Connection, task_id: str, request_ids: list[str]) -> str:
    """Target ``task_id``'s newest review chain for ``request_ids``: ``dead``,
    ``live`` or ``missing`` (see ``_deferred_review_chain_state``). Read-only."""
    if not request_ids:
        return "missing"
    if not (_table_exists(conn, "review_chains") and _table_exists(conn, "review_action_outbox")):
        return "missing"
    chain = conn.execute(
        "SELECT chain_id FROM review_chains WHERE target_task_id=? AND target_request_id IN (%s) "
        "ORDER BY chain_id DESC LIMIT 1" % ",".join("?" * len(request_ids)),
        (task_id, *request_ids),
    ).fetchone()
    if chain is None:
        return "missing"
    states = {
        str(state_row[0] or "")
        for state_row in conn.execute(
            "SELECT DISTINCT state FROM review_action_outbox WHERE chain_id=?", (chain[0],)
        ).fetchall()
    }
    if not states:
        return "missing"
    if not states <= _REVIEW_CHAIN_TERMINAL_ACTION_STATES:
        return "live"
    # The auto-accept lane claims its attempt once every reviewer action is
    # terminal and publishes the outcome only when that attempt ends.
    from .auto_accept_lane import attempt_may_run  # lazy: only for a finished chain

    return "live" if attempt_may_run(conn, chain[0], utc_now()) else "dead"


def _deferred_review_chain_state(conn: sqlite3.Connection, task_id: str, card: dict) -> str:
    """The target's newest review chain: ``dead``, ``live`` or ``missing``.

    ``dead`` only when the chain exists, has at least one action, and every
    action is terminal (NF-2026-02109); ``live`` when any action is not.
    The chain is matched on target_task_id + any request id the card records.
    No request id, no review_lifecycle tables, no chain row or a chain with no
    actions yet is ``missing``, NOT evidence of death: the chain may still be
    created, so the caller keeps the grace. Read-only."""
    return _review_chain_state(conn, task_id, _card_review_request_ids(card))


def _reviewer_target_announced(conn: sqlite3.Connection, task_id: str, card: dict) -> bool:
    """Was this reviewer card's target already announced, with no live review
    chain left that will announce it again? (NF-2026-03058)

    A reviewer card always finishes with its wake deferred, because a system
    review chain later publishes manager_ready on the TARGET; the reviewer's
    own task id never keys a chain. A reviewer the manager launched after the
    target was announced has no such chain, so its wake is not held when the
    target's chain for the bound request is not live and the target already
    carries a manager_ready_receipt, had its wake claimed or delivered
    (callback row inflight/delivered for its current episode), or had its
    deferred wake explicitly released. An unbound, self-bound, missing or
    unreadable target is False: the existing hold decides. Read-only."""
    from .quality_review import reviewer_card_binding  # lazy, as _stale_reviewer_member

    binding = reviewer_card_binding(card)
    target_task_id = str(binding.get("target_task_id") or "").strip()
    if not target_task_id or target_task_id == task_id or not _table_exists(conn, "tasks"):
        return False
    try:
        row = conn.execute(
            "SELECT card_json FROM tasks WHERE task_id=?", (target_task_id,)
        ).fetchone()
        target_card = json.loads(row[0] or "{}") if row is not None else None
    except (sqlite3.Error, TypeError, json.JSONDecodeError):
        return False
    if not isinstance(target_card, dict):
        return False
    bound_request_id = str(binding.get("target_request_id") or "").strip()
    request_ids = sorted(
        set(_card_review_request_ids(target_card)) | ({bound_request_id} - {""})
    )
    # A live chain will still publish manager_ready: hold exactly as before.
    if _review_chain_state(conn, target_task_id, request_ids) == "live":
        return False
    episode_id = str(target_card.get("claim_epoch") or 0)
    if target_card.get("manager_ready_receipt") or _review_wake_released(
        conn, target_task_id, episode_id
    ):
        return True
    if not _table_exists(conn, "callback_outbox"):
        return False
    return (
        conn.execute(
            "SELECT 1 FROM callback_outbox WHERE task_id=? AND episode_id=? "
            "AND state IN ('inflight', 'delivered') LIMIT 1",
            (target_task_id, episode_id),
        ).fetchone()
        is not None
    )


def _review_wake_released(conn: sqlite3.Connection, task_id: str, episode_id: str) -> bool:
    """Was this claim episode's deferred wake explicitly released
    (``release_deferred_review_wake``)? Read-only (NF-2026-02820)."""
    if not _table_exists(conn, "task_events"):
        return False
    for row in conn.execute(
        "SELECT payload_json FROM task_events WHERE task_id=? AND event='review_wake_released'",
        (task_id,),
    ).fetchall():
        try:
            payload = json.loads(row[0] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and str(payload.get("episode_id") or "") == episode_id:
            return True
    return False


def _deferred_review_wake_held(conn: sqlite3.Connection, task_id: str, card: dict) -> bool:
    """Is this review card's manager wake still deliberately deferred?

    The one hold predicate, shared by the seed, the claim and the peek
    (NF-2026-02820). A wake deferred to the quality-review chain must not be
    announced before publish_manager_ready writes the receipt (NF-2026-01220).

    - dead chain: released at once, it will never publish manager_ready
      (NF-2026-02109);
    - live chain: held until it finishes, bounded by
      DEFERRED_REVIEW_LIVE_CHAIN_CEILING so a chain stuck in pending/leased
      cannot strand the card;
    - missing chain (not created, or without actions yet): held only for
      DEFERRED_REVIEW_WAKE_GRACE.

    A missing/unparseable recorded_at, or an explicit
    ``release_deferred_review_wake`` for this episode, is never held; nor is a
    reviewer card whose target was already announced with no live chain left
    to announce it again (NF-2026-03058, ``_reviewer_target_announced``)."""
    terminal_review = card.get("terminal_review")
    terminal_evidence = (
        terminal_review.get("evidence") if isinstance(terminal_review, dict) else None
    )
    if not (
        isinstance(terminal_evidence, dict)
        and isinstance(terminal_evidence.get("manager_callback_deferred"), dict)
        and not card.get("manager_ready_receipt")
    ):
        return False
    if _reviewer_target_announced(conn, task_id, card):
        return False
    deferred_at = _parse_instant(terminal_review.get("recorded_at"))
    chain_state = _deferred_review_chain_state(conn, task_id, card)
    # A live chain holds past the grace, but is itself bounded by the ceiling.
    hold_for = (
        DEFERRED_REVIEW_LIVE_CHAIN_CEILING
        if chain_state == "live"
        else DEFERRED_REVIEW_WAKE_GRACE
    )
    return (
        chain_state != "dead"
        and deferred_at is not None
        and datetime.now(timezone.utc) - deferred_at < hold_for
        and not _review_wake_released(conn, task_id, str(card.get("claim_epoch") or 0))
    )


def _seed_candidate_rows(conn: sqlite3.Connection) -> list:
    """Task rows the seed reconciliation considers. Read-only: a tasks table
    without the origin column (not yet migrated) reads it as ''."""
    if not _table_exists(conn, "tasks"):
        return []
    origin_column = (
        "origin_thread_id"
        if _column_exists(conn, "tasks", "origin_thread_id")
        else "'' AS origin_thread_id"
    )
    return conn.execute(
        f"""
        SELECT task_id, status, card_json, {origin_column}
          FROM tasks
         WHERE status IN ('review', 'blocked')
           AND (archived_at IS NULL OR archived_at='')
         ORDER BY updated_at ASC, task_id ASC
        """
    ).fetchall()


def _seed_review_decision(
    conn: sqlite3.Connection,
    row: Any,
    *,
    provider: str,
    route_origin: str,
    live_cache: dict[str, bool],
    readonly: bool = False,
) -> _SeedDecision | None:
    """The single seed-eligibility predicate (NF-2026-02109).

    Shared by ``seed_missing_review_callbacks`` (which then performs the
    decision) and ``peek_claimable_callback`` (which only reports it). It
    never writes; ``readonly`` additionally forbids the table-creating
    liveness lookup so a read-only watcher connection works (NF-2026-01903).
    None means the seed skips this row."""
    task_id = str(row["task_id"] or "")
    # NF-2026-02503: a reviewer whose target is provably dead is never seeded
    # or recovered -- otherwise the claim's stale_reviewer supersede (state
    # superseded, recovery_count 0) is resurrected by the next seed and the
    # watch's seed peek wakes the manager for the dead candidate. Same single
    # predicate the outbox peek and claim use; it only SELECTs (readonly-safe).
    if _stale_reviewer_member(conn, row):
        return None
    try:
        card = json.loads(row["card_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        card = {}
    if not isinstance(card, dict):
        card = {}
    owner_session = _card_manager_chat_owner(card, row["origin_thread_id"])
    if provider == MANAGER_CHAT_PROVIDER:
        # Manager Chat seeds only the cards a chat session launched, whatever
        # backend family coordinated them, and only for that session.
        if not owner_session or (route_origin and owner_session != route_origin):
            return None
    else:
        row_provider = str(card.get("coordinator_provider") or provider).strip().lower()
        if row_provider != provider:
            return None
    episode_id = str(card.get("claim_epoch") or 0)
    current_status = str(row["status"] or "").strip()
    raw_terminal = str(card.get("terminal_substatus") or "").strip()
    # Reconciliation starts from an already-canonical review row. Preserve
    # known compact terminal states, but recover an unfamiliar persisted
    # substatus as review_ready so a future/legacy spelling cannot strand
    # the review. Direct enqueue_callback callers remain fail-closed.
    if current_status == "blocked":
        transition = normalize_callback_transition(raw_terminal)
        if transition not in CALLBACK_ELIGIBLE_TRANSITIONS:
            return None
    else:
        # A canonical review row is, by definition, ready for review: its
        # substatus is a success spelling (review_ready/exited). An
        # unfamiliar future/legacy SUCCESS spelling still recovers as
        # review_ready here so it cannot strand the review. This is the only
        # place a review-status row defaults to review_ready -- and it does
        # so explicitly for a known-review row, NOT via
        # resolve_callback_transition, which is now fail-closed (unknown ->
        # blocked) so a failure substatus can never be delivered as
        # review_ready anywhere (NF-2026-00340).
        transition = normalize_callback_transition(raw_terminal) or "review_ready"
        # A young deferral is held only while its review chain can still
        # announce manager_ready; a dead chain releases it at once
        # (NF-2026-01220, NF-2026-02109; see _deferred_review_wake_held).
        if _deferred_review_wake_held(conn, task_id, card):
            return None
    persisted_origin = str(row["origin_thread_id"] or card.get("origin_thread_id") or "").strip()
    # NF-2026-02015: carry the card's launch request id so the owning seat
    # can match the member by request id, not only by task id.
    seed_request_id, seed_event_id = _seed_callback_request_identity(card)
    # NF-2026-02015: a launched card (it carries a request id) belongs to
    # its persisted origin seat. The waiting seat's verified route adopts it
    # only when that owner was not seen within ROUTE_LIVE_WINDOW (reload
    # recovery); a live owner keeps the wake in its own lane. A card with no
    # launch identity keeps the legacy any-verified-route retarget: no seat
    # holds a request to match it against.
    if owner_session:
        # A card a Manager Chat session launched is filed on that session
        # (manager_chat_callback_route), so the seed looks for it there.
        callback_origin = owner_session
    elif (
        route_origin
        and seed_request_id
        and persisted_origin
        and persisted_origin != route_origin
        and _route_origin_seen_recently(
            conn, provider, persisted_origin, live_cache, readonly=readonly
        )
    ):
        callback_origin = persisted_origin
    else:
        callback_origin = route_origin or persisted_origin
    if not callback_origin:
        return None
    if provider == MANAGER_CHAT_PROVIDER:
        # A lane manager already holds or delivered this wake: the chat must
        # not handle the same callback a second time.
        handled = conn.execute(
            "SELECT 1 FROM callback_outbox WHERE task_id=? AND transition=? AND episode_id=? "
            "AND state IN ('inflight', 'delivered') LIMIT 1",
            (task_id, transition, episode_id),
        ).fetchone()
        if handled is not None:
            return None

    def _decision(recover_row: Any = None) -> _SeedDecision:
        return _SeedDecision(
            task_id=task_id,
            transition=transition,
            episode_id=episode_id,
            callback_origin=callback_origin,
            request_id=seed_request_id,
            event_id=seed_event_id,
            recover_row=recover_row,
        )

    # NF-2026-00843: look for the row under the provider enqueue_callback
    # stores it as. An mls- origin is filed as manager_chat, so a lookup by
    # the caller's provider never found it and every dispatcher pass
    # enqueued the wake again (275 copies of one blocked wake, measured).
    lookup_provider = (
        MANAGER_CHAT_PROVIDER if _MANAGER_CHAT_SESSION_RE.fullmatch(callback_origin) else provider
    )
    # The dedup lookup keys on ``transition`` too: a task that already
    # has a review_ready row but is now (same episode) blocked has NO
    # wake for its CURRENT transition, and a transition-blind lookup
    # would wrongly treat the review_ready row as "already handled" and
    # skip the gap -- the exact way the direct enqueue predicate did.
    if route_origin:
        existing = conn.execute(
            "SELECT outbox_id,batch_id,state,recovery_count FROM callback_outbox WHERE task_id=? AND provider=? "
            "AND origin_thread_id=? AND transition=? AND episode_id=? LIMIT 1",
            (task_id, lookup_provider, callback_origin, transition, episode_id),
        ).fetchone()
    else:
        existing = conn.execute(
            "SELECT outbox_id,batch_id,state,recovery_count FROM callback_outbox WHERE task_id=? AND provider=? "
            "AND transition=? AND episode_id=? LIMIT 1",
            (task_id, lookup_provider, transition, episode_id),
        ).fetchone()
    if existing is not None:
        if (
            route_origin
            and str(existing["state"] or "") in {"dead_letter", "superseded"}
            and int(existing["recovery_count"] or 0) == 0
            and _task_still_in_matching_terminal_state(
                conn, task_id, transition, episode_id
            )
        ):
            return _decision(existing)
        return None
    if route_origin:
        # NF-2026-01548: an episode+transition already delivered to ANY
        # manager origin is never seeded again for a new verified route.
        delivered_elsewhere = conn.execute(
            "SELECT 1 FROM callback_outbox WHERE task_id=? AND provider IN (?, ?) "
            "AND transition=? AND episode_id=? AND state='delivered' LIMIT 1",
            (task_id, lookup_provider, provider, transition, episode_id),
        ).fetchone()
        if delivered_elsewhere is not None:
            return None
    # No wake exists for the transition the task is in right now. On a
    # verified route, prefer recovering a dead-letter/superseded row this
    # task stranded under a DIFFERENT transition in the SAME episode and
    # re-pointing that single recoverable row at the current transition,
    # over leaving it stranded and never producing the owed wake. (A
    # review_ready row superseded when the same card was moved to blocked
    # in-episode is exactly this case.)
    if route_origin:
        stranded = conn.execute(
            "SELECT outbox_id,batch_id,state,recovery_count FROM callback_outbox "
            "WHERE task_id=? AND provider=? AND origin_thread_id=? AND episode_id=? "
            "AND state IN ('dead_letter','superseded') AND recovery_count=0 LIMIT 1",
            (task_id, lookup_provider, callback_origin, episode_id),
        ).fetchone()
        if stranded is not None and _task_still_in_matching_terminal_state(
            conn, task_id, transition, episode_id
        ):
            return _decision(stranded)
    return _decision()


def _recover_seeded_terminal_row(conn: sqlite3.Connection, decision: _SeedDecision) -> None:
    # Recovery re-points the row at the transition the task is in
    # RIGHT NOW (``transition``), never leaving the old one. A row
    # recovered with a stale transition is superseded again by the
    # very next claim (its transition no longer matches the task's
    # live terminal state) and, its single recovery budget already
    # burned here, could then never be recovered again -- the wake
    # would be lost forever on an otherwise stable manager route.
    existing_row = decision.recover_row
    batch_id = str(existing_row["batch_id"] or "")
    now = utc_now()
    prior_state = str(existing_row["state"] or "")
    if batch_id:
        conn.execute(
            "UPDATE callback_batches SET state='superseded', updated_at=? "
            "WHERE batch_id=? AND state IN ('dead_letter','superseded')",
            (now, batch_id),
        )
    conn.execute(
        "UPDATE callback_outbox SET state='pending', batch_id='', "
        "lease_id='', lease_expires_at='', attempts=0, "
        "transition=?, last_error=?, "
        "recovery_count=recovery_count+1, updated_at=? "
        "WHERE outbox_id=? AND state=? AND recovery_count=0",
        (
            decision.transition,
            f"verified_route_{prior_state}_recovery",
            now,
            existing_row["outbox_id"],
            prior_state,
        ),
    )
    conn.commit()
    append_event(
        conn,
        decision.task_id,
        "callback_terminal_recovered_on_verified_route",
        "",
        {
            "transition": decision.transition,
            "episode_id": decision.episode_id,
            "prior_state": prior_state,
        },
    )


def seed_missing_review_callbacks(
    conn: sqlite3.Connection,
    *,
    provider: str,
    origin_thread_id: str | None = None,
) -> int:
    """Backfill durable callbacks for current review/terminal-failure tasks.

    Normal terminal transitions enqueue callbacks immediately.  A reload,
    stale runtime, or earlier route bug can leave a task already in the
    canonical review bucket without a pending/inflight/delivered outbox row.
    When a verified manager route is available again, seed only those missing
    rows so the dispatcher/manager-inbox can replay the review wake.

    Safety boundaries:
    - Never fabricates a callback provider: only rows owned by ``provider`` are
      considered.
    - Never invents a thread from nothing: either the caller supplies the
      verified current route ``origin_thread_id`` or the task already carries a
      persisted origin.
    - With no explicit verified route, never duplicates or resurrects a task
      that already has any callback row for the same provider/claim episode.
      An explicit verified route remains route-scoped so reload retargeting can
      seed the new origin exactly once, but a task+transition+episode already
      delivered to any manager origin is never re-seeded to a new origin.
    - A verified route may recover one matching dead-letter row or one row
      incorrectly superseded by an older eligibility bug, but only while the
      task is still in that exact terminal episode. ``recovery_count`` prevents
      an endlessly failing transport from being resurrected on every poll.

    Which rows qualify is decided by ``_seed_review_decision`` alone, the
    predicate ``peek_claimable_callback`` shares (NF-2026-02109).
    """
    _ensure_tasks_origin_thread_column(conn)
    _ensure_callback_outbox_table(conn)
    provider = str(provider or "").strip().lower()
    route_origin = str(origin_thread_id or "").strip()
    if provider not in CALLBACK_MANAGER_PROVIDERS:
        return 0
    live_cache: dict[str, bool] = {}
    if route_origin:
        # Each waiting seat calls this on every wait loop, so its own stamp is
        # refreshed continuously and is the liveness evidence other seats read.
        _record_route_origin_seen(conn, provider, route_origin)
    seeded = 0
    for row in _seed_candidate_rows(conn):
        decision = _seed_review_decision(
            conn, row, provider=provider, route_origin=route_origin, live_cache=live_cache,
        )
        if decision is None:
            continue
        if decision.recover_row is not None:
            _recover_seeded_terminal_row(conn, decision)
            seeded += 1
            continue
        if enqueue_callback(
            conn,
            decision.task_id,
            decision.callback_origin,
            decision.transition,
            provider=provider,
            episode_id=decision.episode_id,
            event_id=decision.event_id,
            request_id=decision.request_id,
        ):
            seeded += 1
    return seeded


def _peek_seed_eligible_members(
    conn: sqlite3.Connection,
    *,
    provider: str,
    origin_thread_id: str,
    max_members: int,
) -> list[dict[str, str]]:
    """Members the next claim's seed would create for exactly this route.

    Read-only (NF-2026-01903): the same ``_seed_review_decision`` the seed
    loop uses, evaluated without creating, migrating or stamping anything."""
    if provider not in CALLBACK_MANAGER_PROVIDERS:
        return []
    live_cache: dict[str, bool] = {}
    members: list[dict[str, str]] = []
    for row in _seed_candidate_rows(conn):
        decision = _seed_review_decision(
            conn,
            row,
            provider=provider,
            route_origin=origin_thread_id,
            live_cache=live_cache,
            readonly=True,
        )
        if decision is None or decision.callback_origin != origin_thread_id:
            continue
        members.append(
            {
                "task_id": decision.task_id,
                "request_id": decision.request_id,
                "state": decision.transition,
            }
        )
        if len(members) >= max(1, int(max_members)):
            break
    return members


# NF-2026-03368: an idle poll must not take the task database write lease. A
# poll that stamps the seat's liveness refreshes the stamp once it is older than
# this fraction of ROUTE_LIVE_WINDOW. Other seats read the stamp as this seat's
# liveness (NF-2026-03254), so it stays well inside the window (3 min 45 s of 15).
ROUTE_SEEN_REFRESH_FRACTION = 0.25


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """The column names of ``table`` (empty when it does not exist). Read-only."""
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _callback_schema_gap(
    conn: sqlite3.Connection, *, needs_stamp_table: bool, needs_tasks_origin: bool,
) -> str:
    """Why the write path still has tables or columns to create, '' when none.

    Looks at exactly what ``_ensure_callback_outbox_table``,
    ``_ensure_callback_batches_table``, ``_ensure_callback_route_seen_table``
    and ``_ensure_tasks_origin_thread_column`` would add. Never creates one."""
    for table, migrated in (
        ("callback_outbox", _CALLBACK_OUTBOX_MIGRATED_COLUMNS),
        ("callback_batches", _CALLBACK_BATCHES_MIGRATED_COLUMNS),
    ):
        have = _table_columns(conn, table)
        if not have:
            return "tables_missing"
        if any(column not in have for column, _ddl in migrated):
            return "columns_missing"
    if needs_stamp_table and not _table_exists(conn, "callback_route_seen"):
        return "tables_missing"
    if needs_tasks_origin and "origin_thread_id" not in _table_columns(conn, "tasks"):
        return "columns_missing"
    return ""


def _poll_write_reason(
    conn: sqlite3.Connection,
    *,
    provider: str,
    origin_thread_id: str,
    mirror: bool,
    rebind: bool,
    skip_live_origins: bool,
    stamps: bool,
    include_seed: bool,
) -> str:
    provider = str(provider or "").strip().lower()
    origin_thread_id = str(origin_thread_id or "").strip()
    if not provider or not origin_thread_id:
        return "invalid_route"
    stamping = stamps and provider in CALLBACK_MANAGER_PROVIDERS
    gap = _callback_schema_gap(
        conn,
        needs_stamp_table=stamping or (rebind and skip_live_origins),
        needs_tasks_origin=include_seed,
    )
    if gap:
        return gap
    if stamping:
        seen_at = _route_origin_last_seen(conn, provider, origin_thread_id, readonly=True)
        if seen_at is None:
            return "stamp_missing"
        age = datetime.now(timezone.utc) - seen_at
        if age < timedelta(0) or age >= ROUTE_LIVE_WINDOW * ROUTE_SEEN_REFRESH_FRACTION:
            return "stamp_stale"
    if mirror and _MANAGER_CHAT_SESSION_RE.fullmatch(origin_thread_id):
        if _mirror_candidate_rows(conn, origin_thread_id):
            return "lane_row_to_mirror"
    if rebind and _rebind_candidate_rows(conn, provider, origin_thread_id, skip_live_origins):
        return "row_to_rebind"
    batch = peek_claimable_callback(
        conn, provider=provider, origin_thread_id=origin_thread_id, include_seed=include_seed,
    )
    # A pending quota event comes back with no members: the claim never takes
    # it (callback_wait_with_quota_events does), so it is not a reason to write.
    if batch and batch.get("members"):
        return "seed_eligible" if batch.get("seed_pending") else "claimable"
    return ""


def callback_poll_write_reason(
    connect: Callable[[], sqlite3.Connection],
    *,
    provider: str,
    origin_thread_id: str,
    mirror: bool = False,
    rebind: bool = False,
    skip_live_origins: bool = False,
    stamps: bool = False,
    include_seed: bool = False,
) -> str:
    """Why a poll must take the write lease and run the full claim; '' = it may stay read-only.

    NF-2026-03368. The one read-only decision ``manager_loop_wake`` and
    ``manager_callback_wait`` ask before their write connection. The flags say
    which steps the caller's write path runs, so only those can count as work:
    ``mirror`` (Manager Chat lane rows), ``rebind``/``skip_live_origins``,
    ``stamps`` (the seed refreshes this seat's liveness stamp) and
    ``include_seed`` (the seed runs). It is built from the predicates those
    steps use (``_mirror_candidate_rows``, ``_rebind_candidate_rows``,
    ``_route_origin_last_seen``, ``peek_claimable_callback``), never copies.

    ``connect`` opens a read-only connection; the decision never writes,
    creates or migrates anything. Any failure (the open, a read) fails open as
    ``read_failed``: today's full claim runs and a wake is never skipped."""
    try:
        conn = connect()
    except Exception:  # noqa: BLE001 -- fail open: the write path decides
        return "read_failed"
    try:
        return _poll_write_reason(
            conn,
            provider=provider,
            origin_thread_id=origin_thread_id,
            mirror=mirror,
            rebind=rebind,
            skip_live_origins=skip_live_origins,
            stamps=stamps,
            include_seed=include_seed,
        )
    except Exception:  # noqa: BLE001 -- fail open: a failed read never skips a wake
        return "read_failed"
    finally:
        _close_db_quietly(conn)


def release_deferred_review_wake(
    conn: sqlite3.Connection, task_id: str, *, reason: str,
) -> bool:
    """NF-2026-01095: wake a review card's manager when its review chain cannot start.

    A worker's ``review_ready`` wake is deferred while the system quality
    review runs (``manager_callback_deferred``) and the chain announces it
    later. A chain that cannot even create its reviewer card announces
    nothing, so the card sat review_ready with no manager wake. This enqueues
    exactly the wake the deferral held back -- the card's own review_ready
    callback to its recorded origin/provider for the current claim episode,
    deduplicated like every enqueue -- and records why. False when the card
    is not in that review state, has no origin, or already has that wake.
    """
    _ensure_tasks_origin_thread_column(conn)
    row = conn.execute(
        "SELECT card_json, origin_thread_id FROM tasks WHERE task_id=?", (task_id,)
    ).fetchone()
    if row is None:
        return False
    try:
        card = json.loads(row["card_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        card = {}
    if not isinstance(card, dict):
        card = {}
    episode_id = str(card.get("claim_epoch") or 0)
    if not _task_still_in_matching_terminal_state(conn, task_id, "review_ready", episode_id):
        return False
    released = enqueue_callback(
        conn,
        task_id,
        str(row["origin_thread_id"] or card.get("origin_thread_id") or "").strip(),
        "review_ready",
        provider=str(card.get("coordinator_provider") or "").strip().lower(),
        episode_id=episode_id,
    )
    # NF-2026-02820: the wake may already be queued and held for its review
    # chain. The enqueue is then a no-op, but the release must still be recorded
    # (once per episode): that event is what unholds the queued row.
    if released or not _review_wake_released(conn, task_id, episode_id):
        append_event(
            conn, task_id, "review_wake_released", "",
            {"episode_id": episode_id, "reason": str(reason or "")[:500]},
        )
    return released


def _iso_plus_seconds(now_iso: str, delay_seconds: float) -> str:
    if delay_seconds <= 0:
        return ""
    return (datetime.fromisoformat(now_iso) + timedelta(seconds=delay_seconds)).isoformat()


def defer_batch_busy(
    conn: sqlite3.Connection,
    batch_id: str,
    error: str,
    lease_id: str,
    *,
    delay_seconds: float = 0.0,
) -> bool:
    """Return an inflight batch (and every member) to pending after a
    BUSY/active-thread deferral. Non-blocking: schedules the next eligible
    claim time via ``not_before_at``. Never increments
    ``hard_failure_count`` and never dead-letters.

    Requires the exact caller-provided lease. A stale or mismatched lease
    fails closed (``False``) without mutating the batch or its members.
    """
    lease_id = _require_lease_id(lease_id)
    _ensure_callback_batches_table(conn)
    now = utc_now()
    not_before = _iso_plus_seconds(now, delay_seconds)
    bounded_error = str(error)[:500]
    updated = conn.execute(
        """
        UPDATE callback_batches
        SET state='pending', lease_id='', lease_expires_at='', last_error=?,
            updated_at=?, not_before_at=?, last_failure_kind='busy'
        WHERE batch_id=? AND lease_id=? AND state='inflight'
        """,
        (bounded_error, now, not_before, batch_id, lease_id),
    )
    if updated.rowcount != 1:
        conn.rollback()
        return False
    conn.execute(
        "UPDATE callback_outbox SET state='pending', updated_at=? WHERE batch_id=? AND state='inflight'",
        (now, batch_id),
    )
    conn.commit()
    return True


def fail_batch_transient(
    conn: sqlite3.Connection,
    batch_id: str,
    error: str,
    lease_id: str,
    *,
    max_retries: int,
    delay_seconds: float = 0.0,
) -> str:
    """Handle one GENUINE (non-busy) delivery failure for a batch. Bumps
    ``hard_failure_count`` and either reschedules the batch non-blockingly
    or dead-letters it once the budget is exhausted.

    Requires the exact caller-provided lease. Returns ``"requeued"``,
    ``"dead_letter"``, or ``"lease_rejected"`` (fail closed: no mutation).
    """
    lease_id = _require_lease_id(lease_id)
    _ensure_callback_batches_table(conn)
    row = conn.execute(
        "SELECT hard_failure_count FROM callback_batches "
        "WHERE batch_id=? AND lease_id=? AND state='inflight'",
        (batch_id, lease_id),
    ).fetchone()
    if row is None:
        return "lease_rejected"
    new_count = int(row["hard_failure_count"]) + 1
    now = utc_now()
    bounded_error = str(error)[:500]
    if new_count >= max(1, int(max_retries)):
        updated = conn.execute(
            """
            UPDATE callback_batches
            SET state='dead_letter', last_error=?, updated_at=?,
                hard_failure_count=?, last_failure_kind='transient_error'
            WHERE batch_id=? AND lease_id=? AND state='inflight'
            """,
            (bounded_error, now, new_count, batch_id, lease_id),
        )
        if updated.rowcount != 1:
            conn.rollback()
            return "lease_rejected"
        conn.execute(
            "UPDATE callback_outbox SET state='dead_letter', last_error=?, updated_at=? "
            "WHERE batch_id=? AND state='inflight'",
            (bounded_error, now, batch_id),
        )
        conn.commit()
        return "dead_letter"
    not_before = _iso_plus_seconds(now, delay_seconds)
    updated = conn.execute(
        """
        UPDATE callback_batches
        SET state='pending', lease_id='', lease_expires_at='', last_error=?,
            updated_at=?, hard_failure_count=?, not_before_at=?,
            last_failure_kind='transient_error'
        WHERE batch_id=? AND lease_id=? AND state='inflight'
        """,
        (bounded_error, now, new_count, not_before, batch_id, lease_id),
    )
    if updated.rowcount != 1:
        conn.rollback()
        return "lease_rejected"
    conn.execute(
        "UPDATE callback_outbox SET state='pending', updated_at=? WHERE batch_id=? AND state='inflight'",
        (now, batch_id),
    )
    conn.commit()
    return "requeued"


def mark_batch_dead_letter(
    conn: sqlite3.Connection,
    batch_id: str,
    error: str,
    lease_id: str,
) -> bool:
    """Dead-letter every still-inflight member of a batch together.

    Requires the exact caller-provided lease. A stale or mismatched lease
    fails closed (``False``) without mutating the batch or its members.
    """
    lease_id = _require_lease_id(lease_id)
    _ensure_callback_batches_table(conn)
    now = utc_now()
    bounded_error = str(error)[:500]
    updated = conn.execute(
        """
        UPDATE callback_batches
        SET state='dead_letter', last_error=?, updated_at=?
        WHERE batch_id=? AND lease_id=? AND state='inflight'
        """,
        (bounded_error, now, batch_id, lease_id),
    )
    if updated.rowcount != 1:
        conn.rollback()
        return False
    conn.execute(
        "UPDATE callback_outbox SET state='dead_letter', last_error=?, updated_at=? "
        "WHERE batch_id=? AND state='inflight'",
        (bounded_error, now, batch_id),
    )
    conn.commit()
    return True


def recover_dead_letter_row(conn: sqlite3.Connection, outbox_id: int) -> tuple[bool, str]:
    """Coordinator-only audited recovery for one dead-lettered outbox row.
    Requeues it (fresh batch on the next claim) only if the task is STILL
    in the matching eligible terminal state/episode; otherwise supersedes
    it. Returns (ok, action)."""
    _ensure_callback_outbox_table(conn)
    row = conn.execute("SELECT * FROM callback_outbox WHERE outbox_id=?", (outbox_id,)).fetchone()
    if row is None:
        return False, "not_found"
    if row["state"] != "dead_letter":
        return False, "not_dead_letter"
    now = utc_now()
    if _outbox_member_deliverable(conn, row):
        conn.execute(
            """
            UPDATE callback_outbox
            SET state='pending', batch_id='', attempts=0, lease_id='',
                lease_expires_at='', last_error='', updated_at=?
            WHERE outbox_id=?
            """,
            (now, outbox_id),
        )
        conn.commit()
        append_event(
            conn, row["task_id"], "callback_dead_letter_recovered", "",
            {"transition": row["transition"], "outbox_id": outbox_id},
        )
        return True, "requeued"
    conn.execute(
        """
        UPDATE callback_outbox
        SET state='superseded', last_error='task_no_longer_in_matching_terminal_state_or_episode',
            updated_at=?
        WHERE outbox_id=?
        """,
        (now, outbox_id),
    )
    conn.commit()
    append_event(
        conn, row["task_id"], "callback_dead_letter_superseded", "",
        {"transition": row["transition"], "outbox_id": outbox_id},
    )
    return True, "superseded"


def callback_batch_stats(conn: sqlite3.Connection, *, readonly: bool = False) -> dict:
    """Redacted-safe batch-level health: per-state batch counts, current
    inflight batch size, oldest pending batch age, and a bounded non-secret
    last error -- never a full origin_thread_id or callback payload text.
    ``readonly`` skips the schema migration so a read-only connection works."""
    if not readonly:
        _ensure_callback_batches_table(conn)
    counts = {state: 0 for state in CALLBACK_BATCH_STATES}
    for row in conn.execute("SELECT state, COUNT(*) AS n FROM callback_batches GROUP BY state"):
        if row["state"] in counts:
            counts[row["state"]] = int(row["n"])
    oldest_pending = conn.execute(
        "SELECT created_at FROM callback_batches WHERE state='pending' ORDER BY created_at ASC LIMIT 1"
    ).fetchone()
    oldest_pending_age_seconds = 0.0
    if oldest_pending is not None:
        try:
            created = datetime.fromisoformat(oldest_pending["created_at"])
            oldest_pending_age_seconds = max(0.0, (datetime.now(timezone.utc) - created).total_seconds())
        except (TypeError, ValueError):
            oldest_pending_age_seconds = 0.0
    inflight_batch = conn.execute(
        "SELECT member_count FROM callback_batches WHERE state='inflight' ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()
    last_dead_letter = conn.execute(
        "SELECT batch_id, origin_thread_id, member_count, updated_at, last_error "
        "FROM callback_batches WHERE state='dead_letter' ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()
    waiting_for_thread_idle = conn.execute(
        "SELECT COUNT(*) AS n FROM callback_batches WHERE state='pending' AND last_failure_kind='busy'"
    ).fetchone()
    pending_genuine_failure = conn.execute(
        "SELECT COUNT(*) AS n FROM callback_batches WHERE state='pending' AND last_failure_kind='transient_error'"
    ).fetchone()
    return {
        "total": sum(counts.values()),
        "by_state": counts,
        "inflight_batch_member_count": int(inflight_batch["member_count"]) if inflight_batch else 0,
        "oldest_pending_batch_age_seconds": oldest_pending_age_seconds,
        "waiting_for_thread_idle_batch_count": int(waiting_for_thread_idle["n"]),
        "pending_genuine_failure_batch_count": int(pending_genuine_failure["n"]),
        "last_dead_letter_batch_member_count": int(last_dead_letter["member_count"]) if last_dead_letter else 0,
        "last_dead_letter_batch_at": last_dead_letter["updated_at"] if last_dead_letter else "",
        "last_dead_letter_batch_error": (last_dead_letter["last_error"] or "")[:300] if last_dead_letter else "",
    }


def callback_outbox_stats(conn: sqlite3.Connection, *, readonly: bool = False) -> dict:
    """Redacted-safe outbox health: bound/unbound task counts, per-state
    outbox counts, last delivery, and last dead-letter -- never a full
    origin_thread_id, only a short trailing suffix elsewhere. ``readonly``
    skips the schema migrations so a read-only connection works."""
    if not readonly:
        _ensure_callback_outbox_table(conn)
        _ensure_tasks_origin_thread_column(conn)
    counts = {state: 0 for state in CALLBACK_OUTBOX_STATES}
    for row in conn.execute("SELECT state, COUNT(*) AS n FROM callback_outbox GROUP BY state"):
        if row["state"] in counts:
            counts[row["state"]] = int(row["n"])
    last_delivered = conn.execute(
        "SELECT task_id, transition, updated_at FROM callback_outbox "
        "WHERE state='delivered' ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()
    last_dead_letter = conn.execute(
        "SELECT task_id, transition, updated_at, last_error FROM callback_outbox "
        "WHERE state='dead_letter' ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()
    bound_task_count = origin_thread_bound_count(conn, migrate=not readonly)
    total_task_count = task_count(conn)
    # NF-2026-00843: backlog truth per provider -- how many pending rows, how
    # old, how many are only repeat copies of a wake already on that route.
    now = datetime.now(timezone.utc)
    hour_ago = (now - timedelta(hours=1)).isoformat()
    day_ago = (now - timedelta(days=1)).isoformat()
    pending_by_provider = {
        str(row["provider"] or ""): {
            "count": int(row["n"]),
            "oldest_created_at": str(row["oldest"] or ""),
            "younger_than_1h": int(row["h1"] or 0),
            "older_than_24h": int(row["d1"] or 0),
            "duplicate_rows": int(row["n"]) - int(row["keys"]),
        }
        for row in conn.execute(
            "SELECT provider, COUNT(*) AS n, MIN(created_at) AS oldest, "
            "SUM(created_at >= ?) AS h1, SUM(created_at < ?) AS d1, "
            "COUNT(DISTINCT task_id || char(31) || origin_thread_id || char(31) || "
            "transition || char(31) || episode_id) AS keys "
            "FROM callback_outbox WHERE state='pending' GROUP BY provider",
            (hour_ago, day_ago),
        )
    }
    return {
        "total": sum(counts.values()),
        "by_state": counts,
        "pending_by_provider": pending_by_provider,
        "threads_bound": bound_task_count,
        "bound_task_count": bound_task_count,
        "unbound_task_count": max(0, total_task_count - bound_task_count),
        "last_delivered_task_id": last_delivered["task_id"] if last_delivered else "",
        "last_delivered_transition": last_delivered["transition"] if last_delivered else "",
        "last_delivered_at": last_delivered["updated_at"] if last_delivered else "",
        "last_dead_letter_task_id": last_dead_letter["task_id"] if last_dead_letter else "",
        "last_dead_letter_transition": last_dead_letter["transition"] if last_dead_letter else "",
        "last_dead_letter_at": last_dead_letter["updated_at"] if last_dead_letter else "",
        "last_dead_letter_error": (last_dead_letter["last_error"] or "")[:300] if last_dead_letter else "",
        "batches": callback_batch_stats(conn, readonly=readonly),
    }


# NF-2026-01064: last callback reconcile (rebind/seed) failure per repo root,
# written by core.dispatcher_ensure_started and read by core.dispatcher_health
# so the two can never disagree. Bounded: one entry per repository this
# process ensured; a clean reconcile clears it.
_CALLBACK_RECONCILE_ERRORS: dict[str, str] = {}
_CALLBACK_RECONCILE_ERRORS_LOCK = threading.Lock()
_CALLBACK_RECONCILE_MESSAGE_MAX = 160
_RECONCILE_ABSOLUTE_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]|(?<![\w.])[\\/])[^'\"]*")


def callback_reconcile_error_text(exc: BaseException) -> str:
    """``<ExceptionType>:<short message>`` with absolute paths redacted."""
    message = " ".join(str(exc).split())
    message = _RECONCILE_ABSOLUTE_PATH_RE.sub("<path>", message)[:_CALLBACK_RECONCILE_MESSAGE_MAX]
    return f"{type(exc).__name__}:{message}"


def callback_reconcile_problem(reconcile_error: str) -> str:
    return f"callback_reconcile_failed:{reconcile_error.split(':', 1)[0]}"


def record_callback_reconcile_error(root: Path, reconcile_error: str) -> None:
    with _CALLBACK_RECONCILE_ERRORS_LOCK:
        if reconcile_error:
            _CALLBACK_RECONCILE_ERRORS[str(root)] = reconcile_error
        else:
            _CALLBACK_RECONCILE_ERRORS.pop(str(root), None)


def last_callback_reconcile_error(root: Path) -> str:
    with _CALLBACK_RECONCILE_ERRORS_LOCK:
        return _CALLBACK_RECONCILE_ERRORS.get(str(root), "")


# NF-2026-03409: the longest a reconcile waits for the write lease. The caller
# comes back every ~35 s and does the work then, so a long wait only piles up
# calls behind a busy writer.
RECONCILE_LEASE_TIMEOUT_S = 5.0


def reconcile_dispatcher_callbacks(
    connect: Callable[..., sqlite3.Connection],
    root: Path,
    *,
    provider: str,
    origin_thread_id: str,
    expire_backlog: bool = False,
) -> tuple[int, int, int, str]:
    """Expire, rebind and seed pending callbacks.

    Returns ``(rebound, seeded, expired, reconcile_error)``.

    ``connect(readonly=True)`` opens the read-only connection the idle decision
    uses; ``connect(lease_timeout_s=...)`` opens the write connection. When
    ``callback_poll_write_reason`` finds nothing to do, no write lease is taken
    (NF-2026-03409). A ``sqlite3.Error`` or ``db_writer.WriteLeaseError`` is
    reported as ``reconcile_error`` and recorded for ``dispatcher_health``
    instead of raised, so the caller still starts its dispatcher
    (NF-2026-01064). ``expire_backlog`` runs the NF-2026-01962 expiry of this
    provider's stale pending rows before the rebind.
    """
    rebound = seeded = expired = 0
    reconcile_error = ""
    try:
        reason = callback_poll_write_reason(
            lambda: connect(readonly=True),
            provider=provider,
            origin_thread_id=origin_thread_id,
            rebind=bool(origin_thread_id),
            skip_live_origins=False,
            stamps=True,
            include_seed=True,
        )
        if reason:
            conn = connect(lease_timeout_s=RECONCILE_LEASE_TIMEOUT_S)
            try:
                if expire_backlog:
                    expired = expire_stale_pending_backlog(conn, provider=provider)["expired"]
                if origin_thread_id:
                    rebound = rebind_pending_callbacks(conn, provider=provider, origin_thread_id=origin_thread_id)
                seeded = seed_missing_review_callbacks(
                    conn, provider=provider, origin_thread_id=origin_thread_id or None
                )
            finally:
                conn.close()
    except (sqlite3.Error, db_writer.WriteLeaseError) as exc:
        reconcile_error = callback_reconcile_error_text(exc)
    record_callback_reconcile_error(root, reconcile_error)
    return rebound, seeded, expired, reconcile_error


def callback_reconcile_report(health: dict[str, Any], reconcile_error: str) -> dict[str, Any]:
    """Ensure-result fields naming a failed reconcile; empty when it succeeded."""
    if not reconcile_error:
        return {}
    return {
        "reconcile_error": reconcile_error,
        "problems": [*(health.get("problems") or []), callback_reconcile_problem(reconcile_error)],
    }


__all__ = [
    "SCHEMA_ID",
    "DEFAULT_CALLBACK_BATCH_MAX_MEMBERS",
    "CALLBACK_ELIGIBLE_TRANSITIONS",
    "CALLBACK_OUTBOX_STATES",
    "CALLBACK_BATCH_STATES",
    "CallbackStoreError",
    "CallbackStoreNotReadyError",
    "utc_now",
    "resolve_db_path",
    "open_db",
    "init_db",
    "append_event",
    "task_count",
    "origin_thread_bound_count",
    "read_origin_thread",
    "current_claim_episode",
    "enqueue_callback",
    "claim_pending_callback_batch",
    "has_deliverable_callback",
    "recover_incompatible_long_inflight_batches",
    "mark_batch_delivered",
    "defer_batch_busy",
    "fail_batch_transient",
    "mark_batch_dead_letter",
    "recover_dead_letter_row",
    "callback_batch_stats",
    "callback_outbox_stats",
]
