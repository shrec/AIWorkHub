"""Canonical, repo-local AIWorkHub task store.

Self-contained SQLite task queue for the AIWorkHub dashboard. This module
never imports or executes ``AITools/taskdb.py`` or ``AITools/taskctl.py``:
every repository AIWorkHub attaches to gets its own canonical
``.aiworkhub/tasking/task_queue.sqlite``, independent of whether that
repository happens to have a host project's own AI tools installed. This is what makes
the dashboard safe to open against an arbitrary third-party repository
instead of silently reading whatever legacy queue happens to be reachable
from the bundled runtime's own install location.

Two responsibilities live here:

* ``storage_readiness`` -- verified registry/database authority readiness.
  Directory existence is never sufficient; manifest identity, storage
  registry repo_id, task_queue canonical_active authority, live cutover
  metadata, canonical DB existence, schema, and an SQLite quick_check must
  all pass.
* ``initialize_repository`` -- the one bounded, idempotent, fail-closed
  initialization action. Fresh repositories get canonical empty stores;
  older registries may migrate only their explicitly declared repo-local
  legacy SQLite sources. Legacy files are retained as rollback artifacts.
"""

from __future__ import annotations

import contextvars
import functools
import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
import traceback
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from .repository_state import (
    HUB_DIRNAME,
    ManifestInvalidError,
    ManifestMissingError,
    RepositoryState,
    RepositoryStateError,
    bootstrap_repository,
    inspect_repository,
)
from .storage_registry import (
    STORAGE_REGISTRY_REL,
    StorageRegistryError,
    StorageRegistryInvalidError,
    default_registry_payload,
    load_storage_registry,
    resolve_database_path,
)
from .provider_tool_guards import ProviderGuardError, apply_repository_guards
from .platform_io import atomic_replace, is_windows, process_is_alive
from .promotion_write import PromotionWriteError, run_promotion_write_retrying
from . import db_writer
from . import review_lifecycle, task_fsm
from . import tree_baseline_projection
from .sqlite_readonly import connect_readonly
from .route_identity import MANAGER_PROVIDERS


SCHEMA_ID = "aiworkhub.task_store.v1"

# NF-2026-01352: the one UTF-8 byte cap on rework feedback a manager hands a
# worker (reject_review reason, recover_blocked_rework feedback_reason).  Over
# it a caller is refused, never silently cut.  Every consumer keeps a capped
# text whole: quality_reviewer.MAX_MANAGER_AMENDMENT_CHARS and the learning
# correction excerpt are 8000 characters, and a character is at least a byte;
# the crash retry packet carries only the overlay digest, never the text.
MAX_REWORK_FEEDBACK_BYTES = 8_000

CANONICAL_STATUSES: tuple[str, ...] = (
    "pending",
    "processing",
    "review",
    "blocked",
    "superseded",
    "finished",
    "archived",
)

# Card fields below describe only the *current* execution episode.  A task
# rejected back to ``pending`` may retain them in card_json for review/audit
# display, but the next genuine claim must not inherit that stale terminal
# truth.  Immutable history remains in task_events (including the original
# terminal_review/reject_review rows).  This list deliberately excludes task
# identity, requirements, validation commands and other durable card fields.
CURRENT_EPISODE_CARD_FIELDS: tuple[str, ...] = (
    "terminal_review",
    "terminal_substatus",
    "terminal_outcome",
    "terminal_review_reason",
    "terminal_worker",
    "terminal_review_disposition",
    "deterministic_verification",
    "review_requested_by",
    "review_outcome",
    "review_reason",
    "validation_status",
    "validation_error",
    "validation_output",
    "blocker_reason",
    "launch_error",
    "launch_failed",
    "accepted_request_id",
    "accepted_by",
    "accepted_at",
    "accept_evidence",
    "transient_retry",
    "retry_not_before",
)

# ``card_json`` is the durable semantic task payload.  ``get_task`` also
# overlays authoritative SQL lifecycle columns for callers, but that decoded
# projection must never be written back verbatim: doing so embeds the previous
# raw ``card_json`` string inside the next ``card_json`` value and doubles the
# task receipt on every rework episode.
CARD_PERSISTENCE_ENVELOPE_FIELDS: frozenset[str] = frozenset({
    "card_json",
    "created_at",
    "updated_at",
    "claimed_at",
    "started_at",
    "completed_at",
    "archived_at",
})


def is_pristine_pending_card(card: Mapping[str, Any]) -> bool:
    """A never-claimed card, not a recovered or retained execution episode."""
    epoch = card.get("claim_epoch")
    history = card.get("history", [])
    return (
        card.get("status") == "pending"
        and card.get("worker_status") == "unclaimed"
        and isinstance(history, list)
        and all(isinstance(entry, dict) and entry.get("event") in {
            "created", "task_created", "reroute_launch_identity",
            # An add-only contract amendment of a never-launched card
            # (NF-2026-02241) launches nothing, so the card stays pristine.
            CARD_AMENDED_PENDING_EVENT,
        } for entry in history)
        and (epoch is None or (type(epoch) is int and epoch == 0))
        and not any(card.get(key) for key in (
            "claimed_by", "claimed_at", "started_at", "completed_at",
            "launch_request_id", "request_id", "terminal_retry", "terminal_failure",
            "terminal_substatus", "terminal_outcome", "rework_predecessor",
            "review_feedback", "rejection_disposition",
        ))
    )


def persistable_card_payload(card: Mapping[str, Any]) -> dict[str, Any]:
    """Return semantic card fields without the SQLite/read projection.

    This is intentionally shallow.  A historical top-level ``card_json``
    contains the complete recursive predecessor string, so dropping that one
    field removes the whole amplification chain while preserving legitimate
    structured review feedback.
    """

    return {
        str(key): value
        for key, value in card.items()
        if str(key) not in CARD_PERSISTENCE_ENVELOPE_FIELDS
    }


def begin_claim_episode(card: dict[str, Any]) -> dict[str, Any]:
    """Clear stale current-episode metadata and return bounded audit context.

    Callers invoke this only inside the same transaction that successfully
    changes an unclaimed/pending row to processing.  The returned summary may
    be embedded in the new ``claim_start`` event; it never replaces the full,
    append-only terminal events already persisted for the preceding episode.
    """

    prior = {
        key: card.get(key)
        for key in (
            "terminal_substatus",
            "validation_status",
            "validation_error",
            "blocker_reason",
            "launch_error",
        )
        if card.get(key) not in (None, "", [], {})
    }
    for key in CURRENT_EPISODE_CARD_FIELDS:
        card.pop(key, None)
    return prior

REQUIRED_TABLES: tuple[str, ...] = (
    "tasks",
    "task_events",
    "callback_outbox",
    "callback_batches",
    "review_chains",
    "review_action_outbox",
)

REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "tasks": (
        "task_id",
        "runner",
        "topic",
        "status",
        "worker_status",
        "card_json",
        "origin_thread_id",
    ),
    "callback_outbox": ("task_id", "origin_thread_id", "episode_id", "batch_id", "state"),
    "review_chains": (
        "chain_id",
        "target_task_id",
        "target_request_id",
        "claim_epoch",
        "packet_sha256",
        "candidate_sha256",
        "chain_identity_sha256",
    ),
    "review_action_outbox": (
        "chain_id",
        "action_index",
        "phase",
        "action_type",
        "descriptor_json",
        "descriptor_sha256",
        "receipt_commitment_sha256",
        "completed_at",
        "failure_reason",
        "state",
    ),
}

# The one owner of the callback ``(state)`` index DDL (NF-2026-02872):
# ``SCHEMA``, ``callback_store``'s ensure path and the readiness migration all
# use these; ``fresh_task_store``'s inline schema carries the same names.
CALLBACK_OUTBOX_STATE_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_task_store_callback_outbox_state ON callback_outbox(state)"
)
CALLBACK_BATCHES_STATE_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_task_store_callback_batches_state ON callback_batches(state)"
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  task_id TEXT PRIMARY KEY,
  runner TEXT NOT NULL DEFAULT '',
  topic TEXT NOT NULL DEFAULT '',
  mode TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  worker_status TEXT NOT NULL DEFAULT 'unclaimed',
  priority TEXT NOT NULL DEFAULT '',
  objective TEXT NOT NULL DEFAULT '',
  card_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  claimed_by TEXT,
  claimed_at TEXT,
  started_at TEXT,
  completed_at TEXT,
  origin_thread_id TEXT,
  archived_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_task_store_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_task_store_tasks_worker_status ON tasks(worker_status);

CREATE TABLE IF NOT EXISTS task_events (
  event_id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  event TEXT NOT NULL,
  runner TEXT NOT NULL DEFAULT '',
  payload_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS callback_outbox (
  outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  provider TEXT NOT NULL DEFAULT '',
  origin_thread_id TEXT NOT NULL DEFAULT '',
  episode_id TEXT NOT NULL DEFAULT '',
  event_id TEXT NOT NULL DEFAULT '',
  request_id TEXT NOT NULL DEFAULT '',
  batch_id TEXT NOT NULL DEFAULT '',
  transition TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  recovery_count INTEGER NOT NULL DEFAULT 0,
  lease_id TEXT NOT NULL DEFAULT '',
  lease_expires_at TEXT NOT NULL DEFAULT '',
  last_error TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS callback_batches (
  batch_id TEXT PRIMARY KEY,
  provider TEXT NOT NULL DEFAULT '',
  origin_thread_id TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  lease_id TEXT NOT NULL DEFAULT '',
  lease_expires_at TEXT NOT NULL DEFAULT '',
  member_count INTEGER NOT NULL DEFAULT 0,
  not_before_at TEXT NOT NULL DEFAULT '',
  hard_failure_count INTEGER NOT NULL DEFAULT 0,
  last_failure_kind TEXT NOT NULL DEFAULT '',
  last_error TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS task_retention_batches (
  batch_id TEXT PRIMARY KEY,
  task_count INTEGER NOT NULL DEFAULT 0,
  payload_json TEXT NOT NULL DEFAULT '{}',
  quarantined_at TEXT NOT NULL,
  restore_deadline TEXT NOT NULL,
  restored_at TEXT NOT NULL DEFAULT '',
  purged_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS task_retention_audit (
  audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id TEXT NOT NULL,
  event TEXT NOT NULL,
  task_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
""" + f"""
{CALLBACK_OUTBOX_STATE_INDEX_SQL};
{CALLBACK_BATCHES_STATE_INDEX_SQL};
"""

EVENT_INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_task_store_events_event_id
  ON task_events(event, event_id DESC);
CREATE INDEX IF NOT EXISTS idx_task_store_events_task_event_id
  ON task_events(task_id, event, event_id DESC);
"""


def ensure_event_indexes(conn: sqlite3.Connection) -> bool:
    """Install review-event indexes only when the host table has the new schema."""

    columns = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(task_events)").fetchall()
    }
    if not {"event_id", "task_id", "event"}.issubset(columns):
        return False
    before = {
        str(row[1]) for row in conn.execute("PRAGMA index_list(task_events)").fetchall()
    }
    conn.executescript(EVENT_INDEX_SCHEMA)
    after = {
        str(row[1]) for row in conn.execute("PRAGMA index_list(task_events)").fetchall()
    }
    return before != after

# ``tasks`` shipped with only ``sqlite_autoindex_tasks_1`` (the task_id primary
# key). ``callback_store.seed_missing_review_callbacks`` filters it on
# ``status IN ('review','blocked')`` on every dispatcher poll and had no index
# to use. Measured on the real 341MB canonical store (4,628 rows):
#   before  SCAN tasks / USE TEMP B-TREE FOR ORDER BY  -- median 8.9ms
#   after   SEARCH tasks USING INDEX ... (status=?)    -- median 3.5ms
# A composite ``(status, updated_at, task_id)`` was also measured and rejected:
# identical plan, identical 3.6ms, 5x the build cost, and it does NOT remove the
# temp B-tree because ``status IN (...)`` scans two disjoint ranges that cannot
# yield a single global ordering.
#
# ``idx_task_store_tasks_status_lower`` is a second, expression index on
# ``lower(status)``, added alongside the raw-column index above. It exists
# only so ``list_review_queue_cards`` can match ``status`` case-insensitively
# -- exactly like ``canonical_status`` does -- without abandoning an index for
# a table scan. The raw-column index is untouched and still serves
# ``callback_store``'s exact-literal predicate.
TASK_STATUS_INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_task_store_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_task_store_tasks_status_lower ON tasks(lower(status));
"""


def _ensure_column_index(
    conn: sqlite3.Connection,
    *,
    required_columns: tuple[str, ...],
    schema_sql: str,
    table: str = "tasks",
) -> bool:
    """One authoritative installer for column-guarded index DDL.

    Every ``ensure_*_index`` helper below is a call-site of this single
    implementation rather than an independent copy: functions with the same
    body and only names and a schema constant swapped is exactly the
    parallel-implementation shape
    ``declared_invariants.parallel_implementations_have_one_owner`` exists to
    catch, so the guard/before/after/apply logic lives here once.
    """

    columns = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if not set(required_columns).issubset(columns):
        return False
    before = {str(row[1]) for row in conn.execute(f"PRAGMA index_list({table})").fetchall()}
    conn.executescript(schema_sql)
    after = {str(row[1]) for row in conn.execute(f"PRAGMA index_list({table})").fetchall()}
    return before != after


def ensure_task_status_index(conn: sqlite3.Connection) -> bool:
    """Install the tasks.status indexes; True when this call created any.

    Runs through the same schema/migration path as ``ensure_event_indexes`` so
    existing canonical stores gain it on their next readiness upgrade. Never
    executed against a live database directly.
    """

    return _ensure_column_index(conn, required_columns=("status",), schema_sql=TASK_STATUS_INDEX_SCHEMA)


# ``list_review_queue_cards`` filters on ``lower(status)``/``lower(worker_status)``
# so its candidate predicate matches exactly like ``canonical_status`` does
# (case-insensitively), instead of silently dropping a mixed-case persisted
# alias before the Python cross-check ever sees it. Each side of its ``OR`` is
# still sargable because it is backed by an expression index
# (``idx_task_store_tasks_status_lower`` / ``idx_task_store_tasks_worker_status_lower``)
# below. Without this index the ``worker_status`` side forces SQLite to
# abandon the status index entirely and fall back to ``SCAN tasks`` for the
# whole predicate -- measured with ``EXPLAIN QUERY PLAN`` in
# ``test_list_review_queue_cards_uses_multi_index_or_query_plan``. With this
# index present, SQLite plans a ``MULTI-INDEX OR`` -- one indexed search per
# column, unioned by rowid -- instead of a table scan.
WORKER_STATUS_INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_task_store_tasks_worker_status ON tasks(worker_status);
CREATE INDEX IF NOT EXISTS idx_task_store_tasks_worker_status_lower ON tasks(lower(worker_status));
"""


def ensure_task_worker_status_index(conn: sqlite3.Connection) -> bool:
    """Install the tasks.worker_status indexes; True when this call created any.

    Same migration path as ``ensure_task_status_index``, so existing canonical
    stores gain it on their next readiness upgrade.
    """

    return _ensure_column_index(conn, required_columns=("worker_status",), schema_sql=WORKER_STATUS_INDEX_SCHEMA)


# NF-2026-02737: ``cost_ledger_marks`` and ``aggregate_change_mark`` run on
# every dashboard refresh and read ``MAX(updated_at)`` / ``MAX(archived_at)``
# of ``tasks``. With no index on either column each MAX was ``SCAN tasks`` --
# the whole table including every ``card_json`` -- per refresh on a 1 GB
# store. With these indexes each is a single min/max index seek.
#
# They are PARTIAL on ``col > ''`` on purpose: SQLite uses a partial index
# only for a query whose WHERE contains that exact term, so the mark queries
# (``WHERE updated_at > ''``) get the seek while every existing
# ``ORDER BY updated_at DESC LIMIT ?`` / ``archived_at = ''`` plan over
# ``tasks`` keeps the status indexes it was measured with. ``MAX`` over the
# non-empty values equals ``MAX`` over all values whenever any is non-empty,
# and the callers ``COALESCE`` the all-empty case back to ``''``.
TASK_CHANGE_MARK_INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_task_store_tasks_updated_at_mark
  ON tasks(updated_at) WHERE updated_at > '';
CREATE INDEX IF NOT EXISTS idx_task_store_tasks_archived_at_mark
  ON tasks(archived_at) WHERE archived_at > '';
"""


def ensure_task_change_mark_index(conn: sqlite3.Connection) -> bool:
    """Install the tasks change-mark indexes; True when this call created any.

    Same migration path as ``ensure_task_status_index``. ``archived_at`` is
    the newer of the two columns, so its presence implies ``updated_at``.
    """

    return _ensure_column_index(conn, required_columns=("archived_at",), schema_sql=TASK_CHANGE_MARK_INDEX_SCHEMA)


# NF-2026-02872: the per-task callback lookups (``callback_store``'s duplicate
# probe and ``callback_review_waiting``'s per-card read) planned ``SCAN
# callback_outbox``. Not in ``SCHEMA``: ``callback_store.init_db`` runs that
# before it adds ``provider``/``episode_id`` to a legacy outbox.
CALLBACK_OUTBOX_TASK_INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_task_store_callback_outbox_task
  ON callback_outbox(task_id, provider, origin_thread_id, episode_id);
"""


def ensure_callback_outbox_task_index(conn: sqlite3.Connection) -> bool:
    """Install the callback_outbox task lookup index; True when it was created."""

    return _ensure_column_index(
        conn,
        table="callback_outbox",
        required_columns=("task_id", "provider", "origin_thread_id", "episode_id"),
        schema_sql=CALLBACK_OUTBOX_TASK_INDEX_SCHEMA,
    )


# NF-2026-02872: earned autonomy filters tasks on two ``card_json`` fields. The
# index is PARTIAL on ``json_valid`` because ``json_extract`` raises on the
# malformed cards legacy stores can hold, which would abort the index build and
# every later write of such a row. The second (normally empty) index lets that
# reader still find, and refuse on, a malformed card.
TASK_CLASS_INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_task_store_tasks_runner_work_kind
  ON tasks(json_extract(card_json, '$.runner'), json_extract(card_json, '$.work_kind'))
  WHERE json_valid(card_json);
CREATE INDEX IF NOT EXISTS idx_task_store_tasks_card_invalid
  ON tasks(task_id) WHERE NOT json_valid(card_json);
"""


def ensure_task_class_index(conn: sqlite3.Connection) -> bool:
    """Install the tasks runner/work_kind indexes; True when any was created."""

    return _ensure_column_index(conn, required_columns=("card_json",), schema_sql=TASK_CLASS_INDEX_SCHEMA)


def ensure_callback_state_indexes(conn: sqlite3.Connection) -> bool:
    """Keep exactly one ``(state)`` index per callback table; True when changed.

    The kept index is created before the duplicate is dropped, so a store that
    only had the duplicate name is never left without one.
    """

    changed = False
    for table, keep_sql, duplicate in (
        ("callback_outbox", CALLBACK_OUTBOX_STATE_INDEX_SQL, "idx_callback_outbox_state"),
        ("callback_batches", CALLBACK_BATCHES_STATE_INDEX_SQL, "idx_callback_batches_state"),
    ):
        changed = _ensure_column_index(
            conn,
            table=table,
            required_columns=("state",),
            schema_sql=f"{keep_sql};\nDROP INDEX IF EXISTS {duplicate};",
        ) or changed
    return changed


# NF-2026-02885: ``list_tasks``' unfiltered ``ORDER BY updated_at DESC LIMIT ?``
# and ``exact_status_counts``' ``SELECT archived_at, status, worker_status`` both
# full-scanned ``tasks`` -- every ~85 KB ``card_json`` -- on each dashboard
# rebuild. ``_order`` lets the first walk an index backwards and stop at the
# limit; ``_status_counts`` covers the second, so it reads index pages only.
# Neither name contains ``_mark``: the NF-02737 partial mark indexes stay the
# only ones the ``col > ''`` mark queries seek (a partial index is estimated
# at half the rows, so it wins that tie), and ``_status_counts`` leads with
# ``archived_at`` so status-only/worker_status-only filters keep their indexes.
TASK_LISTING_INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_task_store_tasks_updated_at_order ON tasks(updated_at);
CREATE INDEX IF NOT EXISTS idx_task_store_tasks_status_counts
  ON tasks(archived_at, status, worker_status);
"""


def ensure_task_listing_indexes(conn: sqlite3.Connection) -> bool:
    """Install the list-order and status-count indexes; True when any was created."""

    return _ensure_column_index(
        conn,
        required_columns=("updated_at", "archived_at", "status", "worker_status"),
        schema_sql=TASK_LISTING_INDEX_SCHEMA,
    )


# The one owner of the additive canonical index set: fresh stores
# (``_atomic_init_schema`` and its template key), explicit upgrade and the
# open-time ensure below all run exactly this tuple, so they cannot diverge.
_ADDITIVE_INDEX_ENSURES: tuple[Callable[[sqlite3.Connection], bool], ...] = (
    ensure_event_indexes,
    ensure_task_status_index,
    ensure_task_worker_status_index,
    ensure_task_change_mark_index,
    ensure_callback_outbox_task_index,
    ensure_task_class_index,
    ensure_callback_state_indexes,
    ensure_task_listing_indexes,
)


def ensure_additive_indexes(conn: sqlite3.Connection) -> bool:
    """Run every idempotent, column-guarded canonical index ensure; True when any changed."""

    changed = False
    for ensure in _ADDITIVE_INDEX_ENSURES:
        changed = ensure(conn) or changed
    return changed


# NF-2026-02885: ``_upgrade_compatible_schema`` -- the only other installer for
# an existing store -- runs only from the explicit Initialize action, and
# ``_schema_probe`` checks tables/columns only, so a release adding only
# indexes left them dormant on every existing store. The first writable
# ``_connect`` of a database in a process now runs the set once; read-only
# opens never do. Keyed by resolved path and file identity (a replaced file
# is a new store), bounded LRU, set only after the DDL succeeded.
_ADDITIVE_INDEX_MEMO: OrderedDict[tuple[str, int, int], None] = OrderedDict()
_ADDITIVE_INDEX_MEMO_MAX_ENTRIES = 64
_ADDITIVE_INDEX_LOCK = threading.Lock()
# A lock held by another writer defers the ensure to a later open instead of
# stalling this caller for the full busy timeout.
_ADDITIVE_INDEX_BUSY_MS = 250
ADDITIVE_INDEX_STATS: dict[str, int] = {"hits": 0, "ensured": 0, "deferred": 0}


def _additive_index_key(path: Path) -> tuple[str, int, int] | None:
    try:
        info = path.stat()
        return (str(path.resolve()), int(info.st_dev), int(info.st_ino))
    except (OSError, RuntimeError, ValueError):
        return None


def _record_additive_indexes(path: Path) -> None:
    key = _additive_index_key(path)
    if key is None:
        return
    with _ADDITIVE_INDEX_LOCK:
        _ADDITIVE_INDEX_MEMO[key] = None
        _ADDITIVE_INDEX_MEMO.move_to_end(key)
        while len(_ADDITIVE_INDEX_MEMO) > _ADDITIVE_INDEX_MEMO_MAX_ENTRIES:
            _ADDITIVE_INDEX_MEMO.popitem(last=False)


def reset_additive_index_memo() -> None:
    """Forget which stores were ensured this process (tests, store replacement)."""

    with _ADDITIVE_INDEX_LOCK:
        _ADDITIVE_INDEX_MEMO.clear()
        for name in ADDITIVE_INDEX_STATS:
            ADDITIVE_INDEX_STATS[name] = 0


def _ensure_additive_indexes_once(conn: sqlite3.Connection, path: Path, *, restore_busy_ms: int) -> None:
    """Install missing canonical indexes on a fresh WRITABLE connection, once.

    Never raises ``sqlite3.OperationalError`` (busy/locked/read-only media):
    the open succeeds, nothing is memoized and a later writable open retries.
    A store without a ``tasks`` table (not yet built) is not memoized either.
    Inside ``read_only_readiness`` (the dashboard reader's scope) it never runs.
    """

    if _READ_ONLY_READINESS.get():
        return
    key = _additive_index_key(path)
    if key is None:
        return
    with _ADDITIVE_INDEX_LOCK:
        if key in _ADDITIVE_INDEX_MEMO:
            _ADDITIVE_INDEX_MEMO.move_to_end(key)
            ADDITIVE_INDEX_STATS["hits"] += 1
            return
    if conn.in_transaction:
        return
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone() is None:
            return
        conn.execute(f"PRAGMA busy_timeout={_ADDITIVE_INDEX_BUSY_MS}")
        try:
            ensure_additive_indexes(conn)
        finally:
            conn.execute(f"PRAGMA busy_timeout={max(0, int(restore_busy_ms))}")
    except sqlite3.OperationalError as exc:
        with _ADDITIVE_INDEX_LOCK:
            ADDITIVE_INDEX_STATS["deferred"] += 1
        logging.getLogger(__name__).warning(
            "task_store_additive_indexes_deferred:%s:%s", path, _sqlite_error_detail(exc)
        )
        return
    with _ADDITIVE_INDEX_LOCK:
        ADDITIVE_INDEX_STATS["ensured"] += 1
    _record_additive_indexes(path)


class TaskStoreError(RuntimeError):
    """Base class for canonical task-store failures. Always fail closed."""


class StorageNotReadyError(TaskStoreError):
    """Canonical storage is missing, corrupt, or authority-invalid."""


class InitializationRefusedError(TaskStoreError):
    """Initialization was refused (repo-id/path mismatch, invalid state)."""


class TaskQueueContended(TaskStoreError):
    """The canonical task queue could not be read within its bounded window
    because a writer holds it. Names the contended store instead of a bare
    ``database is locked`` that misdirects diagnosis to an innocent database."""


@dataclass(frozen=True, slots=True)
class StorageReadiness:
    ready: bool
    reason: str
    repo_id: str
    canonical_db: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "reason": self.reason,
            "repo_id": self.repo_id,
            "canonical_db": self.canonical_db,
        }


# ``PRAGMA journal_mode=WAL`` is a no-op read once a database is already in WAL,
# but the FIRST conversion of a DELETE-mode database is a write that takes an
# exclusive lock and does raise "database is locked" under a concurrent holder
# (measured: 301ms to failure against a held BEGIN EXCLUSIVE on a DELETE-mode
# file). ``callback_store.open_db`` already retries that exact statement on this
# exact file; this mirrors its constants rather than inventing a second policy.
_WAL_RETRY_COUNT = 5
_WAL_RETRY_BACKOFF_S = 0.05


def _set_journal_mode_wal(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")


def _open_leased_wal(
    path: Path,
    *,
    isolation_level: str | None,
    busy_timeout_ms: int,
    factory: type[sqlite3.Connection],
    wal_error: Callable[[sqlite3.OperationalError, bool], Exception] | None = None,
) -> sqlite3.Connection:
    """Lease, connect, busy_timeout and WAL: the one opener ``callback_store.open_db`` shares.

    The lease is NOT held while a lock retry sleeps: a locked WAL pragma closes
    that attempt's connection and gives the lease back, sleeps, then leases,
    connects and sets the pragmas again (a lease the calling thread already
    holds is re-entrant and stays). ``wal_error(exc, locked)`` lets a caller
    replace the error the WAL step raises; the retry count and backoff are shared.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(_WAL_RETRY_COUNT):
        stack = ExitStack()
        stack.enter_context(db_writer.write_lease(path))
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                str(path),
                timeout=5.0,
                isolation_level=isolation_level,
                factory=factory,
            )
            conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
            try:
                _set_journal_mode_wal(conn)
                conn._lease_stack = stack  # type: ignore[attr-defined]
                return conn
            except sqlite3.OperationalError as exc:
                locked = "locked" in str(exc).lower()
                if not locked or attempt == _WAL_RETRY_COUNT - 1:
                    if wal_error is not None:
                        raise wal_error(exc, locked) from None
                    raise
        except BaseException:
            _release_failed_open(conn, stack)
            raise
        _release_failed_open(conn, stack)
        time.sleep(_WAL_RETRY_BACKOFF_S * (attempt + 1))
    raise AssertionError("unreachable: the last WAL attempt returns or raises")


def _release_failed_open(conn: sqlite3.Connection | None, stack: ExitStack) -> None:
    """Close a failed attempt's connection, then give its lease back."""
    if conn is not None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 -- cleanup must not mask the cause
            pass
    stack.close()


def _connect(
    path: Path,
    *,
    readonly: bool = False,
    busy_timeout_ms: int = 5000,
    explicit_txn: bool = False,
    ensure_indexes: bool = True,
) -> sqlite3.Connection:
    """Open the canonical store; every write-capable open takes the lease.

    ``explicit_txn`` opts one connection out of sqlite3's legacy implicit
    transaction handling (``isolation_level=None``) so the caller states its own
    ``BEGIN IMMEDIATE``/``COMMIT``. It is deliberately opt-in rather than the
    module default: ``task_engine`` (7 sites) and ``learning_commit_store``
    (1 site) also open connections through this function and rely on the
    implicit transaction, and flipping the default would silently convert their
    multi-statement writes to autocommit and turn their ``rollback()`` calls
    into no-ops. ``commit()``/``rollback()`` still work normally on an
    ``explicit_txn`` connection once a transaction is open, because sqlite3
    issues them whenever ``sqlite3_get_autocommit()`` is false.

    NF-2026-00846: the ``db_writer`` lease is taken HERE -- before
    ``sqlite3.connect`` and before the first ``PRAGMA`` -- and not only in
    ``_write_connection``. Leasing one level up left every caller that opens a
    write-capable connection directly racing unserialized: the six
    ``task_engine`` claim/settlement paths a launch reaches
    (``record_launch_blocker``, ``mark_launch_failed``, ``mark_terminal_failure``,
    ``mark_review_workspace_missing``, ``accept_review``,
    ``disposition_reviewer_children``), plus ``learning_commit_store`` and
    ``process_launcher_accept_review``. Those are precisely the writers whose
    ``PRAGMA journal_mode=WAL`` -- itself a write on a not-yet-WAL database --
    and whose claim CAS surfaced raw ``database is locked`` before a provider
    was ever launched. This adds no second lock: it routes those opens through
    the one existing cross-process authority.

    ``db_writer._LeasedConnection`` ties release to ``conn.close()``, so the
    ``conn = _connect(...); try: ... finally: conn.close()`` shape every call
    site already uses holds the lease for exactly the life of the writer. The
    lease is re-entrant per (process, thread, path), so ``_write_connection``
    and ``task_engine.claim_start_exact`` -- which both already hold it -- are
    unaffected. Read-only opens stay ungated: WAL readers must stay concurrent.
    """
    bounded_busy = max(0, int(busy_timeout_ms))
    if readonly:
        conn = connect_readonly(path, timeout=5.0)
        conn.execute(f"PRAGMA busy_timeout={bounded_busy}")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.row_factory = sqlite3.Row
        return conn
    leased = _open_leased_wal(
        path,
        isolation_level=None if explicit_txn else "",
        busy_timeout_ms=bounded_busy,
        factory=db_writer._LeasedConnection,
    )
    try:
        leased.execute("PRAGMA synchronous=NORMAL")
        leased.execute("PRAGMA temp_store=MEMORY")
        leased.row_factory = sqlite3.Row
        if ensure_indexes:
            _ensure_additive_indexes_once(leased, path, restore_busy_ms=bounded_busy)
        return leased
    except BaseException:
        # ``close()`` gives the lease back through ``_lease_stack``.
        try:
            leased.close()
        except Exception:  # noqa: BLE001 -- cleanup must not mask the cause
            pass
        raise


def _begin_immediate(conn: sqlite3.Connection) -> None:
    """Open an explicit write transaction, idempotently.

    Safe on both an ``explicit_txn`` connection and a legacy one: if a
    transaction is already open this is a no-op instead of the
    "cannot start a transaction within a transaction" error.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


@contextmanager
def _write_connection(
    db_path: Path,
    *,
    timeout_s: float | None = None,
) -> "Iterator[sqlite3.Connection]":
    """One serialized canonical writer, ACROSS PROCESSES, for the whole block.

    The measured contention on ``task_queue.sqlite`` is cross-process -- 6,247
    distinct supervisor processes over history, up to 12 alive at once, each
    with its own ``pid_start_ticks`` -- so an in-process queue cannot make them
    take turns. ``db_writer.write_lease`` is an OS-level advisory file lock that
    every process on the host observes.

    Measured on a production-shaped write (12 processes, ~120ms hold, 23.5KB
    ``card_json``): without the lease 5/72 transactions died with
    ``database is locked`` at exactly 5008ms -- the full ``busy_timeout``, burnt
    by a waiter at the back of the writer queue. With the lease, 0/72 failed and
    total wall time was unchanged (8.9s vs 9.0s): the tail became bounded
    WAITING rather than failure. No single >5s lock holder is needed to produce
    the outage; twelve short holds are enough, which is why one was never found.

    The lease is taken strictly OUTSIDE and BEFORE the connection. ``_connect``
    issues ``PRAGMA journal_mode=WAL``, which on a not-yet-WAL database is
    itself a write that can fail on a lock, so connecting outside the lease
    would leave the first statement of the write path unserialized. Taking it
    outside also keeps it from ever being acquired inside an open transaction,
    which is the ordering that could deadlock.

    Since NF-2026-00846 ``_connect`` takes the same lease itself, so the
    acquisition below is re-entrant. It is kept because this is the only place
    a caller can bound the wait with ``timeout_s``: the outer acquisition is
    the one that actually waits, and the nested one returns immediately.
    """
    with db_writer.write_lease(db_path, timeout_s=timeout_s):
        conn = _connect(db_path, explicit_txn=True)
        try:
            yield conn
        finally:
            conn.close()


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    descriptor_open = True
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            descriptor_open = False
            json.dump(dict(payload), fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        try:
            run_promotion_write_retrying(path.name, "replace", os.replace, tmp_name, path)
        except PromotionWriteError as exc:
            # Callers catch the original OSError, not the retry helper's wrapper.
            if isinstance(exc.__cause__, OSError):
                raise exc.__cause__ from None
            raise
    finally:
        if descriptor_open:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def _task_queue_template_key() -> tuple[str, tuple[Any, ...]] | None:
    return _schema_template_key(
        "task_queue",
        (
            SCHEMA,
            review_lifecycle.SCHEMA,
            EVENT_INDEX_SCHEMA,
            TASK_STATUS_INDEX_SCHEMA,
            WORKER_STATUS_INDEX_SCHEMA,
            TASK_CHANGE_MARK_INDEX_SCHEMA,
            CALLBACK_OUTBOX_TASK_INDEX_SCHEMA,
            TASK_CLASS_INDEX_SCHEMA,
            TASK_LISTING_INDEX_SCHEMA,
        ),
        (
            sqlite3.connect,
            ensure_additive_indexes,
            *_ADDITIVE_INDEX_ENSURES,
            _ensure_column_index,
            quick_check,
            _schema_probe,
            _schema_ok,
            os.replace,
        ),
    )


def _atomic_init_schema(path: Path) -> None:
    """Create a fresh, schema-only canonical DB. Never touches an existing file.

    NF-2026-02610: the first DDL-built, verified file of a process becomes the
    template for its schema digest; later fresh stores are a byte copy of it.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    key = _task_queue_template_key()
    if key is not None and _copy_schema_template("task_queue", key, path):
        return
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.fresh.", suffix=".tmp", dir=str(path.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        conn = sqlite3.connect(str(tmp))
        try:
            conn.executescript(SCHEMA)
            conn.executescript(review_lifecycle.SCHEMA)
            ensure_additive_indexes(conn)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
        finally:
            conn.close()
        qc = quick_check(tmp)
        if qc != "ok" or not _schema_ok(tmp):
            raise TaskStoreError(f"fresh_schema_init_failed:quick_check={qc}")
        if key is not None:
            _capture_schema_template("task_queue", key, tmp)
        atomic_replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _sqlite_backup(source: Path, destination: Path) -> None:
    """Consistent SQLite backup; never byte-copy a possibly-live WAL DB."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_suffix(destination.suffix + ".migration.tmp")
    if tmp.exists():
        tmp.unlink()
    src = connect_readonly(source)
    dst = sqlite3.connect(str(tmp))
    try:
        src.backup(dst)
        if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise InitializationRefusedError(f"legacy_backup_quick_check_failed:{source.name}")
        dst.commit()
    finally:
        dst.close()
        src.close()
    atomic_replace(tmp, destination)


def _initialize_auxiliary_schema(db_id: str, path: Path) -> None:
    """Create or idempotently repair one auxiliary store's schema.

    A store that does not exist yet is created from the per-process template
    (NF-2026-02610); an existing one -- the repair path -- always runs the DDL.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() and _fresh_auxiliary_from_template(db_id, path):
        return
    _auxiliary_schema_ddl(db_id, path)


def _auxiliary_template_key(db_id: str) -> tuple[str, tuple[Any, ...]] | None:
    texts: tuple[Any, ...] = ()
    if db_id == "source_graph":
        from . import source_graph

        texts = (source_graph.SCHEMA,)
    elif db_id == "transcript":
        from . import context_graph

        texts = (context_graph.SCHEMA,)
    return _schema_template_key(f"auxiliary:{db_id}", (db_id, *texts), (sqlite3.connect, _auxiliary_schema_ddl))


def _fresh_auxiliary_from_template(db_id: str, path: Path) -> bool:
    """Copy (building once if needed) a fresh auxiliary store; False runs the DDL."""
    if not _SETUP_FAST_PATHS or _SCHEMA_TEMPLATE_COPY_FAILED:
        return False
    key = _auxiliary_template_key(db_id)
    if key is None:
        return False
    kind = f"auxiliary:{db_id}"
    if _copy_schema_template(kind, key, path):
        return True
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.fresh.", suffix=".tmp", dir=str(path.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        try:
            _auxiliary_schema_ddl(db_id, tmp)
            verified = quick_check(tmp) == "ok"
        except (sqlite3.Error, OSError):
            return False  # the DDL on the real path names the failure
        if not verified or not _capture_schema_template(kind, key, tmp):
            return False
    finally:
        for suffix in ("", "-wal", "-journal", "-shm"):
            try:
                os.unlink(tmp_name + suffix)
            except FileNotFoundError:
                pass
    return _copy_schema_template(kind, key, path)


def _auxiliary_schema_ddl(db_id: str, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        if db_id == "source_graph":
            from . import source_graph
            conn.executescript(source_graph.SCHEMA)
        elif db_id == "transcript":
            from . import context_graph

            conn.executescript(
                "CREATE TABLE IF NOT EXISTS documents(doc_id INTEGER PRIMARY KEY,source_id TEXT,timestamp TEXT,kind TEXT,content TEXT);"
                "CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(content);"
            )
            conn.executescript(context_graph.SCHEMA)
        elif db_id == "memory":
            conn.execute(
                "CREATE TABLE IF NOT EXISTS memories("
                "id INTEGER PRIMARY KEY,key TEXT,value TEXT,tags TEXT,scope TEXT)"
            )
            if conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name='memories_fts'"
            ).fetchone() is None:
                conn.execute(
                    "CREATE VIRTUAL TABLE memories_fts "
                    "USING fts5(key,value,tags,scope)"
                )
                conn.execute(
                    "INSERT INTO memories_fts(rowid,key,value,tags,scope) "
                    "SELECT id,key,value,tags,scope FROM memories"
                )
        elif db_id == "kb":
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS entries(id INTEGER PRIMARY KEY,key TEXT UNIQUE,title TEXT,body TEXT,category TEXT,tags TEXT,source_refs TEXT);"
                "CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(key,title,body,category,tags);"
                "CREATE TABLE IF NOT EXISTS links(from_key TEXT,to_key TEXT,relation TEXT);"
            )
        else:
            conn.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT)")
        conn.commit()
    finally:
        conn.close()


def _reconcile_auxiliary_databases(repo: RepositoryState, registry_path: Path) -> dict[str, Any]:
    """Migrate shadow AI-tool DBs once, then activate canonical authority."""
    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    rows = payload.get("databases") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise InitializationRefusedError("storage_registry_databases_invalid")
    migrated: list[str] = []
    initialized: list[str] = []
    activated: list[str] = []
    for entry in rows:
        if not isinstance(entry, dict) or entry.get("id") == "task_queue":
            continue
        db_id = str(entry.get("id") or "")
        rel = str(entry.get("canonical_durable_path") or "")
        if not db_id or not rel:
            raise InitializationRefusedError("auxiliary_database_entry_invalid")
        canonical = (repo.root / HUB_DIRNAME / rel).resolve()
        if not canonical.is_relative_to(repo.root):
            raise InitializationRefusedError(f"auxiliary_database_path_escape:{db_id}")
        if not canonical.exists():
            legacy_rel = str(entry.get("legacy_source") or "")
            legacy = (repo.root / legacy_rel).resolve() if legacy_rel else None
            if legacy is not None and legacy.is_relative_to(repo.root) and legacy.is_file():
                _sqlite_backup(legacy, canonical)
                migrated.append(db_id)
            else:
                _initialize_auxiliary_schema(db_id, canonical)
                initialized.append(db_id)
        elif db_id in {"session", "transcript", "memory", "kb"}:
            # Schema repair belongs to repository initialization, never to a
            # live manager/worker query. These DDL statements are idempotent
            # and keep serving paths strictly read-only while still upgrading
            # repositories created by older AIWorkHub versions.
            _initialize_auxiliary_schema(db_id, canonical)
        conn = connect_readonly(canonical)
        try:
            qc = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
        finally:
            conn.close()
        if qc != "ok":
            raise InitializationRefusedError(f"auxiliary_db_quick_check_failed:{db_id}:{qc}")
        authority = entry.setdefault("authority", {})
        changed = db_id in migrated or db_id in initialized
        # Repository-local AI tools are first-class canonical authorities.
        # Leaving these stores in shadow makes Source Graph, Session Manager,
        # AI Memory and KB unusable to both managers and workers.
        if not authority or authority.get("state") != "canonical_active":
            authority.update({
                "state": "canonical_active", "canonical_active": True,
                "legacy_active": False, "live_cutover": True,
            })
            activated.append(db_id)
            changed = True
        integrity = entry.setdefault("integrity", {})
        integrity["state"] = "canonical_quick_check_ok"
        # Hash a database only on its one-time migration/activation.  In
        # particular, do not re-read a multi-gigabyte Source Graph on every
        # idempotent Initialize AIWorkHub call.
        if changed or not integrity.get("canonical_sha256"):
            db_hash = sha256_file(canonical)
            integrity["canonical_sha256"] = db_hash
        else:
            db_hash = integrity["canonical_sha256"]
        # Keep matching rollback hashes for migrated stores.
        integrity["rollback_source_sha256"] = db_hash
        migration = entry.setdefault("migration", {})
        migration.update({
            "generation": max(1, int(migration.get("generation") or 0)),
            "cutover_performed": True,
            "rollback_performed": False,
            "legacy_deleted": False,
            "source_read_only": True,
            "rollback_source_hash": db_hash,
        })
    if migrated or initialized or activated:
        _atomic_write_json(registry_path, payload)
    return {"migrated": migrated, "initialized": initialized, "activated": activated}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def quick_check(path: Path) -> str:
    conn = _connect(path, readonly=True)
    try:
        row = conn.execute("PRAGMA quick_check").fetchone()
    finally:
        conn.close()
    return str(row[0] if row else "")


# ``storage_readiness`` runs on every one of the 33 ``_require_ready`` call
# sites, so every task operation pays for it. Measured on this repository's
# 222.9 MB canonical database, one readiness call is 61.6 ms and ``quick_check``
# alone is 59.1 ms of it -- 96%. The authority checks it guards (manifest
# identity, registry repo_id, canonical_active/live_cutover, database existence,
# schema) together cost 2.1 ms.
#
# So only the integrity scan is cached, never the authority. Every call still
# re-verifies who owns the database and whether it is the canonical one; what is
# not repeated is re-scanning 222 MB of pages that our own writes cannot corrupt.
# One roadmap snapshot made 94 readiness calls and spent 11.03 s of its 11.22 s
# wall time inside them (NF-2026-00560).
#
# The cache is keyed by database identity (path plus device/inode), so a cutover
# or a replaced file is a miss rather than a stale answer, and it is bounded in
# both entries and age. A NON-ok result is never cached: a corrupt database must
# be re-checked every time so a repair is noticed immediately, which keeps the
# gate fail-closed in the direction that matters.
#
# NF-2026-02065: stale-while-revalidate. At ~640 MB one scan is 5.25 s, and with
# a synchronous TTL refresh whichever request arrived first after expiry paid it
# (the dashboard poll, task_show, accept, launch ...). Now an ok verdict older
# than the TTL is still returned, and ONE background re-scan per database
# identity is started (single-flight via ``_QUICK_CHECK_REFRESHING``). Only an
# identity with no ok verdict yet -- the first check in this process, or a
# replaced/cut-over file -- scans synchronously. A background scan that is not
# ok (or raises) drops the cached verdict and the readiness memo, so the next
# request scans synchronously and fails closed. The re-scan period is still the
# TTL. ``_QUICK_CHECK_GENERATION`` stops a scan in flight across
# ``reset_storage_readiness_cache`` from storing its verdict.
_QUICK_CHECK_TTL_SECONDS = 300.0
_QUICK_CHECK_CACHE_MAX_ENTRIES = 32
_QUICK_CHECK_LOCK = threading.RLock()
_QUICK_CHECK_CACHE: "OrderedDict[tuple[str, int, int], tuple[float, str]]" = OrderedDict()
# NF-2026-02505: identities whose most recent scan was NOT ok (bounded like the
# cache). Read-only callers never wait on a cold identity -- except one of
# these, which they scan synchronously so a known-bad store is refused.
_QUICK_CHECK_FAILED: "OrderedDict[tuple[str, int, int], None]" = OrderedDict()
_QUICK_CHECK_REFRESHING: "dict[tuple[str, int, int], threading.Thread]" = {}
_QUICK_CHECK_GENERATION = 0


# NF-2026-02059: a POSITIVE readiness verdict is memoized per resolved
# repository root. Every task_store.get_task used to pay inspect_repository,
# load_storage_registry and a read-only _schema_ok connection, so per-row loops
# (needfix_store.reconcile_unlinked_needfix, review_orchestrator
# .recover_review_ready_targets) became N+1 connection opens. The memo is keyed
# by a stat fingerprint of every file the verdict read -- the manifest, the
# storage registry, the canonical database and its WAL -- as
# (st_mtime_ns, st_size, st_ino, st_dev). Each call re-stats them; any mismatch,
# missing file or stat error drops the memo and re-runs the full check, so a
# de-authorised or replaced store is still refused at once. A negative verdict
# is never memoized. Entries expire with the quick_check TTL so the periodic
# integrity re-scan of ``_cached_quick_check`` is unchanged, and the memo is
# bounded in entries. ``_READINESS_MEMO_GENERATION`` stops a check that was in
# flight across ``reset_storage_readiness_cache`` from storing a stale verdict.
# ``_READINESS_PATHS`` keeps the inputs the last ready check per root read, even
# after its memo entry expired or mismatched, so the next check can be bracketed
# by a fingerprint taken before it and one taken after it; only an unchanged
# bracket is memoized (same bound, same lock).
_READINESS_MEMO_MAX_ENTRIES = 32
_READINESS_MEMO_LOCK = threading.Lock()
_READINESS_MEMO: "OrderedDict[str, tuple[float, tuple[str, ...], tuple[Any, ...], StorageReadiness]]" = OrderedDict()
_READINESS_PATHS: "OrderedDict[str, tuple[str, ...]]" = OrderedDict()
_READINESS_MEMO_GENERATION = 0

# NF-2026-02610: py-spy on slot-holding pytest workers showed per-test setup,
# not test logic, dominating the main thread: the readiness walk (up to ~50%,
# because the memo only stored after two identical fingerprinted checks and
# nearly every test builds a fresh repository) and SQLite schema DDL per fresh
# database (~20%). Two fast paths, both fail closed to the original work:
#
# * ``initialize_repository`` names the readiness inputs it just wrote
#   (``_seed_readiness_inputs``) before its own readiness check, so that check
#   is bracketed by the same stat fingerprint as any other and memoized; the
#   caller's next open of the unchanged store is a memo hit. A changed,
#   missing or unstattable input is still a miss and a full check.
# * a fresh database is a byte copy of a per-process template built by the
#   DDL once per schema digest (``_copy_schema_template``); a digest, builder
#   or content-hash mismatch, or a failed copy, runs the DDL instead.
#
# ``_SETUP_FAST_PATHS`` exists only so a measurement test can run the pre-fix
# behaviour (both paths bypassed) against the same workload.
_SETUP_FAST_PATHS = True


def _record_readiness_inputs(key: str, inputs: tuple[str, ...]) -> None:
    """Remember the files a ready check of ``key`` reads. Caller holds the lock."""
    _READINESS_PATHS[key] = inputs
    _READINESS_PATHS.move_to_end(key)
    while len(_READINESS_PATHS) > _READINESS_MEMO_MAX_ENTRIES:
        _READINESS_PATHS.popitem(last=False)


def _seed_readiness_inputs(root: str | Path, inputs: tuple[str, ...]) -> None:
    """Name a root's readiness inputs before its first check (NF-2026-02610).

    Only the paths are recorded, never a verdict: the next check still runs in
    full and is memoized only if its before/after fingerprints of exactly these
    paths are equal and its own inputs are these paths.
    """
    if not _SETUP_FAST_PATHS:
        return
    key = _readiness_memo_key(root)
    if key is None:
        return
    with _READINESS_MEMO_LOCK:
        _record_readiness_inputs(key, inputs)


# Template databases, one per kind (``task_queue``, ``auxiliary:<id>``):
# (schema digest, builder callables, bytes, sha256 of bytes). The digest covers
# the DDL text and the SQLite library version; the builders are compared by
# identity so a monkeypatched DDL helper never serves or captures a template.
_SCHEMA_TEMPLATE_MAX_ENTRIES = 16
_SCHEMA_TEMPLATE_MAX_BYTES = 4 * 1024 * 1024
_SCHEMA_TEMPLATE_LOCK = threading.Lock()
_SCHEMA_TEMPLATES: "OrderedDict[str, tuple[str, tuple[Any, ...], bytes, str]]" = OrderedDict()
_SCHEMA_TEMPLATE_STATS: dict[str, int] = {"hits": 0, "misses": 0, "builds": 0, "fallbacks": 0}
# Set by the first copy that fails for any reason but an existing target.
_SCHEMA_TEMPLATE_COPY_FAILED = False


def schema_template_stats() -> dict[str, int]:
    """Hit/miss/build/fallback counts of the schema template cache."""
    with _SCHEMA_TEMPLATE_LOCK:
        return dict(_SCHEMA_TEMPLATE_STATS)


def reset_schema_templates() -> None:
    """Drop every schema template, zero the counters and re-enable copies."""
    global _SCHEMA_TEMPLATE_COPY_FAILED
    with _SCHEMA_TEMPLATE_LOCK:
        _SCHEMA_TEMPLATES.clear()
        _SCHEMA_TEMPLATE_COPY_FAILED = False
        for name in _SCHEMA_TEMPLATE_STATS:
            _SCHEMA_TEMPLATE_STATS[name] = 0


def _schema_template_key(
    kind: str, texts: Sequence[Any], builders: tuple[Any, ...]
) -> tuple[str, tuple[Any, ...]] | None:
    """(digest, builders) of the schema a template must match; None = unknown."""
    digest = hashlib.sha256()
    for part in (SCHEMA_ID, kind, sqlite3.sqlite_version, *texts):
        if not isinstance(part, str):
            return None
        encoded = part.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest(), builders


def _schema_template_count(name: str) -> None:
    with _SCHEMA_TEMPLATE_LOCK:
        _SCHEMA_TEMPLATE_STATS[name] += 1


def _capture_schema_template(kind: str, key: tuple[str, tuple[Any, ...]], built: Path) -> bool:
    """Keep the bytes of a verified, closed, DDL-built database as ``kind``'s template."""
    if not _SETUP_FAST_PATHS:
        return False
    for suffix in ("-wal", "-journal", "-shm"):
        if os.path.lexists(str(built) + suffix):
            return False  # not a self-contained file: never a template
    try:
        data = built.read_bytes()
    except OSError:
        return False
    if not data or len(data) > _SCHEMA_TEMPLATE_MAX_BYTES:
        return False
    entry = (key[0], key[1], data, hashlib.sha256(data).hexdigest())
    with _SCHEMA_TEMPLATE_LOCK:
        _SCHEMA_TEMPLATES[kind] = entry
        _SCHEMA_TEMPLATES.move_to_end(kind)
        while len(_SCHEMA_TEMPLATES) > _SCHEMA_TEMPLATE_MAX_ENTRIES:
            _SCHEMA_TEMPLATES.popitem(last=False)
        _SCHEMA_TEMPLATE_STATS["builds"] += 1
    return True


def _copy_schema_template(kind: str, key: tuple[str, tuple[Any, ...]], path: Path) -> bool:
    """Create ``path`` as a copy of ``kind``'s template; False means run the DDL."""
    global _SCHEMA_TEMPLATE_COPY_FAILED
    if not _SETUP_FAST_PATHS or _SCHEMA_TEMPLATE_COPY_FAILED:
        return False
    with _SCHEMA_TEMPLATE_LOCK:
        entry = _SCHEMA_TEMPLATES.get(kind)
    digest, builders = key
    if (
        entry is None
        or entry[0] != digest
        or len(entry[1]) != len(builders)
        or any(have is not want for have, want in zip(entry[1], builders))
    ):
        _schema_template_count("misses")
        return False
    data = entry[2]
    if hashlib.sha256(data).hexdigest() != entry[3]:
        with _SCHEMA_TEMPLATE_LOCK:
            if _SCHEMA_TEMPLATES.get(kind) is entry:
                del _SCHEMA_TEMPLATES[kind]
            _SCHEMA_TEMPLATE_STATS["fallbacks"] += 1
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = ""
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.template.", suffix=".tmp", dir=str(path.parent)
        )
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        # Hard link, not replace: publish without clobbering a store another
        # opener created meanwhile (FileExistsError falls back to the DDL).
        os.link(tmp_name, path)
    except FileExistsError:
        _schema_template_count("fallbacks")
        return False
    except OSError:
        # No hard links on this filesystem (or the write failed): every later
        # copy would pay a full write+fsync and fail the same way, so this
        # process stops building and serving templates and runs the DDL.
        _SCHEMA_TEMPLATE_COPY_FAILED = True
        _schema_template_count("fallbacks")
        return False
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            except OSError:
                pass
    _schema_template_count("hits")
    return True


def reset_storage_readiness_cache() -> None:
    """Drop the cached integrity results and the memoized readiness verdicts.

    Call after any operation that replaces or rebuilds the canonical database
    in place, and from tests that corrupt a database and expect the next
    readiness call to see it. A background re-scan still in flight is
    forgotten: it finishes, but its verdict is discarded.
    """

    global _READINESS_MEMO_GENERATION, _QUICK_CHECK_GENERATION
    with _QUICK_CHECK_LOCK:
        _QUICK_CHECK_CACHE.clear()
        _QUICK_CHECK_FAILED.clear()
        _QUICK_CHECK_REFRESHING.clear()
        _QUICK_CHECK_GENERATION += 1
    with _READINESS_MEMO_LOCK:
        _READINESS_MEMO.clear()
        _READINESS_PATHS.clear()
        _READINESS_MEMO_GENERATION += 1


def _store_quick_check_ok(key: tuple[str, int, int], stored_at: float) -> None:
    """Remember an ok verdict; the caller holds ``_QUICK_CHECK_LOCK``."""
    _QUICK_CHECK_FAILED.pop(key, None)
    _QUICK_CHECK_CACHE[key] = (stored_at, "ok")
    _QUICK_CHECK_CACHE.move_to_end(key)
    while len(_QUICK_CHECK_CACHE) > _QUICK_CHECK_CACHE_MAX_ENTRIES:
        _QUICK_CHECK_CACHE.popitem(last=False)


def _record_quick_check_failure(key: tuple[str, int, int]) -> None:
    """Remember that ``key``'s last scan was not ok; caller holds the lock.

    Only consulted by ``_cached_quick_check(wait=False)``: such an identity is
    scanned synchronously instead of being served on the schema probe.
    """
    _QUICK_CHECK_FAILED[key] = None
    _QUICK_CHECK_FAILED.move_to_end(key)
    while len(_QUICK_CHECK_FAILED) > _QUICK_CHECK_CACHE_MAX_ENTRIES:
        _QUICK_CHECK_FAILED.popitem(last=False)


# NF-2026-03394: the ok verdict is shared between processes through a small
# stamp under the repository's ``.aiworkhub/runtime``: the resolved database path,
# st_dev, st_ino and the wall-clock start of the scan. A process with no verdict
# in memory serves a matching stamp as a STALE ok verdict (the background re-scan
# starts exactly as for an expired in-memory verdict and replaces both). Fail
# closed: a missing, malformed, mismatched, future, older than 24 h or pre-boot
# stamp means the foreground scan of today; a scan that is not ok deletes the
# stamp; a non-ok verdict is never written or served. A failed write or delete
# is ignored (read-only sandboxed workers). ``quick_check`` called directly
# (explicit health/repair paths) never reads the stamp.
_QUICK_CHECK_STAMP_NAME = "task_db_quick_check_ok.json"
_QUICK_CHECK_STAMP_MAX_AGE_SECONDS = 24 * 3600.0


def _quick_check_stamp_path(path: Path) -> Path | None:
    """The stamp file of the repository owning database ``path`` (None: unknown)."""
    for parent in path.parents:
        if parent.name == ".aiworkhub":
            return parent / "runtime" / _QUICK_CHECK_STAMP_NAME
    return None


def _boot_wall_time() -> float:
    """Wall-clock time of the last boot (no stdlib boot-time API; Windows and Linux).

    A suspend makes the monotonic clock lag on Linux, which only moves this
    estimate later and so rejects more stamps: the safe direction.
    """
    return time.time() - time.monotonic()


def _quick_check_stamp_valid(path: Path, key: tuple[str, int, int]) -> bool:
    """True only for a readable, well-formed stamp of exactly this database identity."""
    stamp = _quick_check_stamp_path(path)
    if stamp is None:
        return False
    try:
        data = json.loads(stamp.read_text(encoding="utf-8"))
        recorded = (data["path"], data["st_dev"], data["st_ino"])
        scanned = data["scanned_at"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if not isinstance(data, dict) or data.get("verdict") != "ok":
        return False
    if recorded != key or isinstance(scanned, bool) or not isinstance(scanned, (int, float)):
        return False
    if any(isinstance(item, bool) for item in recorded):
        return False
    now = time.time()
    # NaN fails every comparison, so it is refused as well.
    return _boot_wall_time() < scanned <= now and now - scanned <= _QUICK_CHECK_STAMP_MAX_AGE_SECONDS


def _write_quick_check_stamp(path: Path, key: tuple[str, int, int], scanned_at: float) -> None:
    """Record an ok verdict for other processes; a failed write is ignored."""
    stamp = _quick_check_stamp_path(path)
    if stamp is None:
        return
    payload = {
        "verdict": "ok", "path": key[0], "st_dev": key[1], "st_ino": key[2], "scanned_at": scanned_at,
    }
    try:
        _atomic_write_json(stamp, payload)
    except Exception:  # noqa: BLE001 -- the stamp is an optimization, never a failure
        pass


def _delete_quick_check_stamp(path: Path) -> None:
    """Drop the stamp after a scan that was not ok; a failed delete is ignored."""
    stamp = _quick_check_stamp_path(path)
    if stamp is None:
        return
    try:
        stamp.unlink()
    except OSError:
        pass


def _refresh_quick_check(path: Path, key: tuple[str, int, int], generation: int, write_stamp: bool) -> None:
    """Background re-scan for one identity; never raises."""
    global _READINESS_MEMO_GENERATION
    started = time.monotonic()
    started_wall = time.time()
    try:
        result: str | None = quick_check(path)
    except Exception:  # noqa: BLE001 -- an unreadable database is a non-ok verdict
        result = None
    if result != "ok":
        _delete_quick_check_stamp(path)
    elif write_stamp and generation == _QUICK_CHECK_GENERATION:
        # Before this thread deregisters: a write that lands later would put an
        # ok stamp back over whatever a newer scan or a reset left there.
        _write_quick_check_stamp(path, key, started_wall)
    failed = False
    with _QUICK_CHECK_LOCK:
        if _QUICK_CHECK_REFRESHING.get(key) is threading.current_thread():
            del _QUICK_CHECK_REFRESHING[key]
        if generation != _QUICK_CHECK_GENERATION:
            return
        if result == "ok":
            _store_quick_check_ok(key, started)
        else:
            # Fail closed: the next request re-scans synchronously and sees it,
            # read-only callers included (``_QUICK_CHECK_FAILED``).
            _QUICK_CHECK_CACHE.pop(key, None)
            _record_quick_check_failure(key)
            failed = True
    if failed:
        with _READINESS_MEMO_LOCK:
            _READINESS_MEMO.clear()
            _READINESS_MEMO_GENERATION += 1


def _schedule_quick_check_refresh(path: Path, key: tuple[str, int, int], write_stamp: bool) -> bool:
    """Start the single background re-scan for ``key``; caller holds the lock.

    Returns False only when no thread could be started, so the caller scans
    synchronously instead of serving the stale verdict indefinitely.
    """
    if key in _QUICK_CHECK_REFRESHING:
        return True
    thread = threading.Thread(
        target=_refresh_quick_check,
        args=(path, key, _QUICK_CHECK_GENERATION, write_stamp),
        name="aiworkhub-quick-check-refresh",
        daemon=True,
    )
    _QUICK_CHECK_REFRESHING[key] = thread
    try:
        thread.start()
    except RuntimeError:
        del _QUICK_CHECK_REFRESHING[key]
        return False
    return True


def _cached_quick_check(path: Path, *, wait: bool = True) -> str | None:
    """``quick_check`` bounded by database identity, stale-while-revalidate.

    NF-2026-02505: ``wait=False`` (read-only callers) never blocks on an
    identity with no cached verdict: it starts the single background scan and
    returns None ("not verified yet"). It still scans synchronously when the
    last scan of this identity was not ok or no thread could be started, so a
    known-bad database is refused rather than served (fail closed).

    NF-2026-03394: an identity with no verdict in this process but a valid
    shared stamp is served as a stale ok verdict plus the background re-scan.
    A read-only caller (``wait=False``) never writes the stamp: a hook process
    often exits mid-write and left an empty temporary file behind.
    """

    try:
        info = path.stat()
    except OSError:
        return quick_check(path)
    key = (str(path), info.st_dev, info.st_ino)
    now = time.monotonic()
    # The stamp is read outside the lock (file IO); the checks below re-verify
    # under the lock that no verdict or failure appeared meanwhile.
    stamp_ok = (
        key not in _QUICK_CHECK_CACHE
        and key not in _QUICK_CHECK_FAILED
        and _quick_check_stamp_valid(path, key)
    )
    with _QUICK_CHECK_LOCK:
        cached = _QUICK_CHECK_CACHE.get(key)
        if cached is not None:
            _QUICK_CHECK_CACHE.move_to_end(key)
            if now - cached[0] <= _QUICK_CHECK_TTL_SECONDS or _schedule_quick_check_refresh(path, key, wait):
                return cached[1]
        elif key not in _QUICK_CHECK_FAILED:
            if stamp_ok:
                # Stored before the thread starts so its fresh verdict is not
                # overwritten by this stale one.
                _store_quick_check_ok(key, now - _QUICK_CHECK_TTL_SECONDS - 1.0)
                if _schedule_quick_check_refresh(path, key, wait):
                    return "ok"
                _QUICK_CHECK_CACHE.pop(key, None)
            if not wait and _schedule_quick_check_refresh(path, key, wait):
                return None
    scan_wall = time.time()
    try:
        result = quick_check(path)
    except Exception:
        _delete_quick_check_stamp(path)
        raise
    if result != "ok":
        _delete_quick_check_stamp(path)
        with _QUICK_CHECK_LOCK:
            _record_quick_check_failure(key)
        return result
    with _QUICK_CHECK_LOCK:
        _store_quick_check_ok(key, now)
    if wait:
        _write_quick_check_stamp(path, key, scan_wall)
    return result


_SCHEMA_OK = "ok"
_SCHEMA_INCOMPLETE = "incomplete"
_DB_UNAVAILABLE_PREFIX = "canonical_db_unavailable:"
_DB_UNAVAILABLE_DETAIL_MAX = 120


def _sqlite_error_detail(exc: BaseException) -> str:
    """Name a sqlite failure: ``SQLITE_*`` when known, else type + message, bounded."""
    name = getattr(exc, "sqlite_errorname", None)
    if isinstance(name, str) and name:
        detail = name
    else:
        detail = f"{type(exc).__name__}:{exc}"
    detail = " ".join(detail.split())
    return detail[:_DB_UNAVAILABLE_DETAIL_MAX]


_LOCK_RETRY_PAUSES = (0.05, 0.15, 0.3)  # three retries, 0.5 s of sleep in total
_LOCK_ERROR_CODES = frozenset({5, 6, 15})  # SQLITE_BUSY, SQLITE_LOCKED, SQLITE_PROTOCOL
_LOCK_ERROR_NAME_PREFIXES = ("SQLITE_BUSY", "SQLITE_LOCKED", "SQLITE_PROTOCOL")


def _is_lock_error(exc: BaseException) -> bool:
    """True only for the lock class (busy/locked/protocol and their extended codes)."""
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        return (code & 0xFF) in _LOCK_ERROR_CODES
    name = getattr(exc, "sqlite_errorname", None)
    if isinstance(name, str) and name:
        return name.startswith(_LOCK_ERROR_NAME_PREFIXES)
    return str(exc).strip().lower() in ("database is locked", "database table is locked")


def _schema_probe_once(path: Path) -> tuple[str, bool]:
    """One read of the schema: ``(verdict, lock_class_failure)``."""
    try:
        conn = _connect(path, readonly=True)
    except sqlite3.DatabaseError as exc:
        return _DB_UNAVAILABLE_PREFIX + _sqlite_error_detail(exc), _is_lock_error(exc)
    try:
        names = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if not all(table in names for table in REQUIRED_TABLES):
            return _SCHEMA_INCOMPLETE, False
        for table, required in REQUIRED_COLUMNS.items():
            columns = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if not set(required).issubset(columns):
                return _SCHEMA_INCOMPLETE, False
    except sqlite3.DatabaseError as exc:
        return _DB_UNAVAILABLE_PREFIX + _sqlite_error_detail(exc), _is_lock_error(exc)
    finally:
        conn.close()
    return _SCHEMA_OK, False


def _schema_probe(path: Path) -> str:
    """Return ``ok``, ``incomplete`` or ``canonical_db_unavailable:<detail>``.

    NF-2026-02131: "the DB opened and a required table/column is absent" and
    "the DB could not be opened/read" are different facts. Only the first is a
    schema verdict (``incomplete``); an I/O, lock or open failure is a storage
    error and must never be reported as an incomplete schema, because
    ``canonical_schema_incomplete`` offers an Initialize/upgrade action.

    NF-2026-03253: a lock-class error (busy/locked/protocol) is usually over in
    milliseconds, so only that class is retried, at most three more times with
    increasing pauses; every other error, and ``incomplete``, is reported at once.
    """
    verdict, locked = _schema_probe_once(path)
    for pause in _LOCK_RETRY_PAUSES:
        if not locked:
            break
        time.sleep(pause)
        verdict, locked = _schema_probe_once(path)
    return verdict


def _schema_ok(path: Path) -> bool:
    return _schema_probe(path) == _SCHEMA_OK


def _upgrade_compatible_schema(path: Path) -> bool:
    """Apply additive, data-preserving upgrades during explicit initialize."""
    # Opts out of the open-time index ensure so the ensure calls below see,
    # and report, the indexes this upgrade itself installs.
    conn = _connect(path, ensure_indexes=False)
    changed = False
    try:
        task_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "topic" not in task_columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN topic TEXT NOT NULL DEFAULT ''")
            changed = True
        if "origin_thread_id" not in task_columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN origin_thread_id TEXT")
            changed = True
        # Older writers could persist the canonical topic in card_json while
        # leaving the indexed column empty.  Reconcile those rows on every
        # explicit initialize/upgrade; otherwise exact worker launch rejects
        # a valid task with topic_mismatch.  json_extract raises "malformed
        # JSON" on a legacy row whose card_json is not valid JSON, so guard
        # the extraction with json_valid to keep one bad row from aborting init.
        updated = conn.execute(
            "UPDATE tasks SET topic=COALESCE(json_extract(card_json, '$.topic'), '') "
            "WHERE topic='' AND json_valid(card_json)=1 "
            "AND COALESCE(json_extract(card_json, '$.topic'), '')<>''"
        ).rowcount
        changed = bool(changed or updated)
        # v0.8.38 and earlier could serialize ``task_store.get_task``'s full
        # decoded row during reject-review.  That projection included the raw
        # previous card_json string, recursively inflating cards and worker
        # prompts into hundreds of thousands of tokens.  One json_remove is
        # sufficient because the entire older chain lives below this key.
        compacted = conn.execute(
            "UPDATE tasks SET card_json=json_remove(card_json, '$.card_json') "
            "WHERE json_valid(card_json)=1 "
            "AND json_type(card_json, '$.card_json') IS NOT NULL"
        ).rowcount
        changed = bool(changed or compacted)
        outbox_columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(callback_outbox)").fetchall()
        }
        for column in ("provider", "episode_id", "batch_id", "event_id", "request_id"):
            if column not in outbox_columns:
                conn.execute(
                    f"ALTER TABLE callback_outbox ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                )
                changed = True
        if "attempts" not in outbox_columns:
            conn.execute(
                "ALTER TABLE callback_outbox ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
            )
            changed = True
        batch_columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(callback_batches)").fetchall()
        }
        for column in ("provider", "not_before_at", "last_failure_kind", "last_error"):
            if column not in batch_columns:
                conn.execute(
                    f"ALTER TABLE callback_batches ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                )
                changed = True
        for column in ("attempts", "member_count", "hard_failure_count"):
            if column not in batch_columns:
                conn.execute(
                    f"ALTER TABLE callback_batches ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
                )
                changed = True
        changed = review_lifecycle.ensure_schema(conn) or changed
        changed = ensure_additive_indexes(conn) or changed
        conn.commit()
    finally:
        conn.close()
    _record_additive_indexes(path)
    return changed


def canonical_status(row: Mapping[str, Any]) -> str:
    """Compact lifecycle state, mirroring AITools/taskdb.py::canonical_status
    but implemented independently -- this module never imports that one.

    ``superseded`` is a durable reviewer lifecycle state: a reviewer has
    declared this task displaced by another canonical task.  It must be
    projected as its own public state rather than collapsed back onto
    ``pending`` so reviewer-child disposition truth survives.

    Precedence is intentionally unchanged for the existing public
    archived/finished/blocked/review/processing states; ``superseded``
    slots strictly between ``processing`` and the ``pending`` fallback so
    those five keep their established ordering.
    """
    if str(row.get("archived_at") or "").strip():
        return "archived"
    status = str(row.get("status") or "").strip().lower()
    worker_status = str(row.get("worker_status") or "").strip().lower()
    if status in {"finished", "completed", "stale_already_done"} or worker_status == "done":
        return "finished"
    if status.startswith("blocked") or worker_status.startswith(("blocked", "deferred")):
        return "blocked"
    if status in {"review", "ready_for_review", "codex_review", "awaiting_review"} or worker_status in {
        "review",
        "ready_for_review",
        "codex_review",
        "awaiting_review",
    }:
        return "review"
    if status in {"processing", "in_progress"} or worker_status in {"claimed", "in_progress"}:
        return "processing"
    if status == "superseded" or worker_status == "superseded":
        return "superseded"
    return "pending"


# NF-2026-02276: the lifecycle words a cancel or supersede leaves behind. A row
# carrying one is closed even while a stale ``worker_status`` (``claimed``)
# still makes ``canonical_status`` project it as ``processing``.
_DISPOSAL_CLOSED_STATUSES = frozenset({"superseded", "cancelled", "archived"})


def closed_by_disposal(row: Mapping[str, Any]) -> bool:
    """Whether a card was closed by archive, supersede or cancel.

    Advisory only (it decides what a launch reports as an active writer); it
    never authorizes a disposal, so ``archive_processing_forbidden`` keeps
    deciding from ``canonical_status`` alone.
    """
    if str(row.get("archived_at") or "").strip():
        return True
    if str(row.get("archive_operation") or "").strip():
        return True
    status = str(row.get("status") or "").strip().lower()
    worker_status = str(row.get("worker_status") or "").strip().lower()
    return bool({status, worker_status} & _DISPOSAL_CLOSED_STATUSES)


def task_closed_by_disposal(root: str | Path, task_id: str) -> bool:
    """:func:`closed_by_disposal` for one stored row; unreadable means not closed.

    Reads the raw lifecycle columns: a decoded card already carries the
    projected bucket in ``status``, which is exactly what hides the closure.
    """
    if not task_id:
        return False
    try:
        conn = _connect(_db_path_for(root, None), readonly=True)
        try:
            row = conn.execute(
                "SELECT status, worker_status, archived_at, card_json FROM tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
        finally:
            conn.close()
    except (TaskStoreError, sqlite3.Error, OSError):
        return False  # keep the risk listed: unknown is never "closed"
    if row is None:
        return False
    try:
        card = json.loads(str(row["card_json"] or "{}"))
    except json.JSONDecodeError:
        card = {}
    operation = card.get("archive_operation") if isinstance(card, dict) else ""
    return closed_by_disposal({
        "status": row["status"],
        "worker_status": row["worker_status"],
        "archived_at": row["archived_at"],
        "archive_operation": operation,
    })


def _readiness_memo_key(root: str | Path) -> str | None:
    """The resolved root a memo entry is keyed by, or None (never memoize)."""
    try:
        return str(Path(root).resolve())
    except (OSError, RuntimeError, ValueError):
        return None


def _readiness_fingerprint(paths: tuple[str, ...]) -> tuple[Any, ...] | None:
    """Stat fingerprint of every file a ready verdict read, or None.

    ``paths`` is (manifest, registry, canonical_db). The database's ``-wal``
    sidecar is fingerprinted too, because a schema change committed in WAL mode
    leaves the main file untouched until a checkpoint; an absent WAL is part of
    the fingerprint, any other stat error is a miss.
    """
    parts: list[Any] = []
    for path in paths:
        try:
            info = os.stat(path)
        except OSError:
            return None
        parts.append((info.st_mtime_ns, info.st_size, getattr(info, "st_ino", 0), getattr(info, "st_dev", 0)))
    try:
        wal = os.stat(paths[-1] + "-wal")
    except FileNotFoundError:
        parts.append(None)
    except OSError:
        return None
    else:
        parts.append((wal.st_mtime_ns, wal.st_size, getattr(wal, "st_ino", 0), getattr(wal, "st_dev", 0)))
    return tuple(parts)


def _readiness_memo_lookup(key: str) -> StorageReadiness | None:
    with _READINESS_MEMO_LOCK:
        entry = _READINESS_MEMO.get(key)
    if entry is None:
        return None
    stored_at, paths, fingerprint, verdict = entry
    if time.monotonic() - stored_at > _QUICK_CHECK_TTL_SECONDS or _readiness_fingerprint(paths) != fingerprint:
        with _READINESS_MEMO_LOCK:
            if _READINESS_MEMO.get(key) is entry:
                del _READINESS_MEMO[key]
        return None
    with _READINESS_MEMO_LOCK:
        if _READINESS_MEMO.get(key) is entry:
            _READINESS_MEMO.move_to_end(key)
    return verdict


# NF-2026-02505: set only inside ``read_only_readiness()``. It relaxes WAITING,
# never authority: manifest, registry, canonical/cutover and schema are still
# checked on every call; only a cold quick_check runs in the background.
_READ_ONLY_READINESS: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "aiworkhub_task_store_read_only_readiness", default=False
)


@contextmanager
def read_only_readiness() -> Iterator[None]:
    """Scope in which readiness checks serve a read-only caller.

    Inside it, a database identity with no quick_check verdict yet does not
    block: the single background scan is started, the schema probe answers,
    and that unverified verdict is never memoized, so a writer outside the
    scope still waits for the real scan. An identity whose last scan was not
    ok is still scanned synchronously (fail closed). Writers, the readiness
    and doctor surfaces never enter it. A scope rather than a keyword so the
    existing ``get_task``/``_require_ready``/``storage_readiness`` call
    signatures -- and every caller and test double of them -- are unchanged.
    """
    token = _READ_ONLY_READINESS.set(True)
    try:
        yield
    finally:
        _READ_ONLY_READINESS.reset(token)


def storage_readiness(root: str | Path, *, integrity_check: bool = True) -> StorageReadiness:
    """Verified registry/database authority readiness.

    Directory existence alone is never sufficient. Every one of the
    following must independently pass: manifest identity, storage registry
    repo_id, task_queue canonical_active authority, live cutover metadata,
    canonical DB existence, schema, and an SQLite quick_check.

    A ready verdict is memoized per resolved root and served only while the
    stat fingerprint of the manifest, registry and database is unchanged
    (NF-2026-02059); a not-ready verdict always re-runs the full check.
    Inside :func:`read_only_readiness` a cold quick_check does not block.
    """
    key = _readiness_memo_key(root)
    prior: tuple[str, ...] | None = None
    before: tuple[Any, ...] | None = None
    if key is not None:
        memoized = _readiness_memo_lookup(key)
        if memoized is not None:
            return memoized
    if not integrity_check:
        # NF-2026-02195: present and openable (schema probe) without quick_check;
        # a fully verified memo above may serve it, a lite verdict is never stored.
        return _storage_readiness_full(root, integrity_check=False)[0]
    if key is not None:
        with _READINESS_MEMO_LOCK:
            prior = _READINESS_PATHS.get(key)
        if prior is not None:
            before = _readiness_fingerprint(prior)
    with _READINESS_MEMO_LOCK:
        generation = _READINESS_MEMO_GENERATION
    started_at = time.monotonic()
    if _READ_ONLY_READINESS.get():
        readiness, inputs, repo_root = _storage_readiness_full(root, readonly=True)
    else:
        readiness, inputs, repo_root = _storage_readiness_full(root)
    if not readiness.ready or key is None or inputs is None or repo_root is None:
        return readiness
    try:
        if str(Path(repo_root).resolve()) != key:
            # The caller passed a path that resolved to some other root; keep
            # the memo to the exact root its fingerprint describes.
            return readiness
    except (OSError, RuntimeError, ValueError):
        return readiness
    # Bracket the check with two fingerprints over the same inputs: ``before``
    # is taken from the inputs the previous ready check for this root read,
    # ``after`` now. A file replaced while the check ran makes them differ, so
    # a verdict about bytes nobody verified is never stored. The first call for
    # a root has no ``before`` and therefore only records its inputs.
    after = _readiness_fingerprint(inputs)
    with _READINESS_MEMO_LOCK:
        if generation != _READINESS_MEMO_GENERATION:
            return readiness
        _record_readiness_inputs(key, inputs)
        if prior == inputs and before is not None and after is not None and after == before:
            _READINESS_MEMO[key] = (started_at, inputs, after, readiness)
            _READINESS_MEMO.move_to_end(key)
            while len(_READINESS_MEMO) > _READINESS_MEMO_MAX_ENTRIES:
                _READINESS_MEMO.popitem(last=False)
    return readiness


def _storage_readiness_full(
    root: str | Path,
    *,
    integrity_check: bool = True,
    readonly: bool = False,
) -> tuple[StorageReadiness, tuple[str, ...] | None, Path | None]:
    """The uncached readiness check, plus the files a ready verdict read."""
    try:
        repo = inspect_repository(root)
    except RepositoryStateError as exc:
        return StorageReadiness(False, f"manifest_invalid:{exc}", "", ""), None, None

    try:
        registry = load_storage_registry(repo.root, expected_repo_id=repo.manifest.repo_id)
    except StorageRegistryError as exc:
        return StorageReadiness(False, f"registry_invalid:{exc}", repo.manifest.repo_id, ""), None, None

    if registry.payload.get("repo_id") != repo.manifest.repo_id:
        return StorageReadiness(False, "registry_repo_id_mismatch", repo.manifest.repo_id, ""), None, None

    try:
        db = registry.databases["task_queue"]
    except KeyError:
        return StorageReadiness(False, "task_queue_record_missing", repo.manifest.repo_id, ""), None, None

    if not (db.canonical_active and not db.legacy_active and db.live_cutover):
        return (
            StorageReadiness(False, "task_queue_authority_not_canonical", repo.manifest.repo_id, ""),
            None,
            None,
        )

    try:
        canonical_db = resolve_database_path(registry, "task_queue")
    except StorageRegistryError as exc:
        return (
            StorageReadiness(False, f"database_path_invalid:{exc}", repo.manifest.repo_id, ""),
            None,
            None,
        )

    if not canonical_db.is_file():
        return (
            StorageReadiness(False, "canonical_db_missing", repo.manifest.repo_id, str(canonical_db)),
            None,
            None,
        )

    schema = _schema_probe(canonical_db)
    if schema.startswith(_DB_UNAVAILABLE_PREFIX):
        # Storage I/O/lock/open failure: not a schema fact, never cached (the
        # memo only stores ready verdicts), and never "schema_incomplete".
        return (
            StorageReadiness(False, schema, repo.manifest.repo_id, str(canonical_db)),
            None,
            None,
        )
    if schema != _SCHEMA_OK:
        return (
            StorageReadiness(False, "canonical_schema_incomplete", repo.manifest.repo_id, str(canonical_db)),
            None,
            None,
        )

    try:
        if not integrity_check:
            qc: str | None = "ok"
        elif readonly:
            qc = _cached_quick_check(canonical_db, wait=False)
        else:
            qc = _cached_quick_check(canonical_db)
    except sqlite3.DatabaseError:
        return (
            StorageReadiness(False, "canonical_db_corrupt", repo.manifest.repo_id, str(canonical_db)),
            None,
            None,
        )
    ready = StorageReadiness(True, "ready", repo.manifest.repo_id, str(canonical_db))
    if qc is None:
        # NF-2026-02505: read-only caller, no verified verdict yet; the scan
        # runs in the background. No inputs, so this verdict is never memoized.
        return ready, None, None
    if qc != "ok":
        return (
            StorageReadiness(False, f"quick_check_failed:{qc}", repo.manifest.repo_id, str(canonical_db)),
            None,
            None,
        )

    inputs = (str(repo.manifest_path), str(registry.registry_path), str(canonical_db))
    return ready, inputs, repo.root


def _require_ready(root: str | Path) -> tuple[StorageReadiness, Path]:
    readiness = storage_readiness(root)
    if not readiness.ready:
        raise StorageNotReadyError(readiness.reason)
    return readiness, Path(readiness.canonical_db)


def canonical_db_path(root: str | Path) -> Path:
    """Return the verified canonical task database path for repo-local services."""
    _readiness, path = _require_ready(root)
    return path


# Served by the covering ``idx_task_store_tasks_status_counts`` (NF-2026-02885).
EXACT_STATUS_COUNTS_SQL = "SELECT archived_at, status, worker_status FROM tasks"


def exact_status_counts(root: str | Path) -> dict[str, int]:
    """Exact per-canonical-status totals across the whole canonical queue.

    A pure SELECT over (archived_at, status, worker_status); never a
    per-row payload, never AITools/taskdb.py.
    """
    _readiness, db_path = _require_ready(root)
    counts = {status: 0 for status in CANONICAL_STATUSES}
    conn = _connect(db_path, readonly=True)
    try:
        rows = conn.execute(EXACT_STATUS_COUNTS_SQL).fetchall()
    finally:
        conn.close()
    for row in rows:
        counts[canonical_status(dict(row))] += 1
    return counts


_CANONICAL_STATUS_CASE_SQL = """
    CASE
      WHEN COALESCE(archived_at, '') <> '' THEN 'archived'
      WHEN lower(COALESCE(status, '')) IN ('finished', 'completed', 'stale_already_done')
        OR lower(COALESCE(worker_status, '')) = 'done' THEN 'finished'
      WHEN lower(COALESCE(status, '')) LIKE 'blocked%'
        OR lower(COALESCE(worker_status, '')) LIKE 'blocked%'
        OR lower(COALESCE(worker_status, '')) LIKE 'deferred%' THEN 'blocked'
      WHEN lower(COALESCE(status, '')) IN ('review', 'ready_for_review', 'codex_review', 'awaiting_review')
        OR lower(COALESCE(worker_status, '')) IN ('review', 'ready_for_review', 'codex_review', 'awaiting_review') THEN 'review'
      WHEN lower(COALESCE(status, '')) IN ('processing', 'in_progress')
        OR lower(COALESCE(worker_status, '')) IN ('claimed', 'in_progress') THEN 'processing'
      WHEN lower(COALESCE(status, '')) = 'superseded'
        OR lower(COALESCE(worker_status, '')) = 'superseded' THEN 'superseded'
      ELSE 'pending'
    END
"""


LIST_TASKS_SELECT_SQL = (
    "SELECT task_id, runner, "
    "COALESCE(NULLIF(topic, ''), json_extract(card_json, '$.topic'), '') AS topic, "
    "mode, status, worker_status, priority, objective, "
    "created_at, updated_at, claimed_by, claimed_at, started_at, completed_at, archived_at "
    "FROM tasks"
)
# Walks ``idx_task_store_tasks_updated_at_order`` backwards (NF-2026-02885).
LIST_TASKS_ORDER_SQL = " ORDER BY updated_at DESC LIMIT ?"


def list_tasks(root: str | Path, *, status: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
    """List canonical tasks, optionally filtered to one canonical status."""
    _readiness, db_path = _require_ready(root)
    bounded_limit = max(1, min(int(limit), 5000))
    query = LIST_TASKS_SELECT_SQL
    params: list[Any] = []
    if status and status != "all":
        query += f" WHERE +rowid IN (SELECT rowid FROM tasks WHERE ({_CANONICAL_STATUS_CASE_SQL}) = ?)"
        params.append(status)
    query += LIST_TASKS_ORDER_SQL
    params.append(bounded_limit)
    conn = _connect(db_path, readonly=True)
    try:
        rows = conn.execute(query, params).fetchall()
    finally:
        conn.close()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["status"] = canonical_status(item)
        result.append(item)
    return result


def _decode_task_card(row: sqlite3.Row | Mapping[str, Any], *, strict: bool = False) -> dict[str, Any]:
    """Decode one ``tasks`` row into its public card.

    ``strict`` callers get the JSON error, or a ``ValueError`` for a non-object
    ``card_json``, instead of the silently degraded column-only projection.
    """
    card = dict(row)
    raw_card_json = card.pop("card_json", "{}")
    try:
        card_json = json.loads(raw_card_json or "{}")
    except json.JSONDecodeError:
        if strict:
            raise
        card_json = {}
    if strict and not isinstance(card_json, dict):
        raise ValueError("card_json is not a JSON object")
    if isinstance(card_json, dict):
        # Repair the public/read projection immediately even before the next
        # explicit initialize runs the durable compaction migration.
        card_json.pop("card_json", None)
        card = {**card_json, **card}
        if not card.get("topic") and card_json.get("topic"):
            card["topic"] = card_json["topic"]
        if not card.get("origin_thread_id") and card_json.get("origin_thread_id"):
            card["origin_thread_id"] = card_json["origin_thread_id"]
    card["status"] = canonical_status(card)
    return card


_TASK_CARDS_NEWEST_FIRST_TEMPLATE = (
    "FROM (SELECT rowid AS rid, updated_at AS u FROM tasks{where} "
    "ORDER BY updated_at DESC LIMIT ?) s JOIN tasks t ON t.rowid = s.rid "
    "ORDER BY s.u DESC"
)

_TASK_CARDS_NEWEST_FIRST_SQL = _TASK_CARDS_NEWEST_FIRST_TEMPLATE.format(where="")

_LIST_TASK_CARDS_SQL = "SELECT t.* " + _TASK_CARDS_NEWEST_FIRST_SQL

# The topic ``list_tasks`` projects (column, else the card topic), guarded so a
# malformed card_json cannot fail the whole filtered snapshot.
_TASK_TOPIC_FILTER_SQL = (
    "COALESCE(NULLIF(topic, ''), "
    "CASE WHEN json_valid(card_json) THEN json_extract(card_json, '$.topic') END, '')"
)

_GET_TASKS_CHUNK = 500


def _db_path_for(root: str | Path, readiness: StorageReadiness | None) -> Path:
    """The canonical db path, verifying readiness only when the caller has none."""
    if readiness is None:
        return _require_ready(root)[1]
    if not readiness.ready:
        raise StorageNotReadyError(readiness.reason)
    return Path(readiness.canonical_db)


# NF-2026-02112: the read-time NeedFix active derivation (needfix_ingest ->
# needfix_store / task_plan) inspects only a handful of card fields, yet it read
# up to 5000 cards with ``SELECT t.*`` + ``_decode_task_card`` -- hundreds of MB
# of history/evidence JSON on a mature store, to show one page. This projection
# returns exactly the fields that derivation reads, with the precedence
# ``_decode_task_card`` applies (a column wins over the same card_json key) and
# the same canonical ``status``. Every other key is absent; each consumer reads
# through ``.get``, so an absent key and a JSON null answer identically.
ACTIVE_DERIVATION_PROJECTION = "needfix_active_derivation"

_ACTIVE_DERIVATION_COLUMNS: tuple[str, ...] = (
    "task_id", "status", "worker_status", "archived_at",
)

# card_json paths read by task_plan.card_status_evidence / successor_task_id /
# exact_artifact_target and needfix_store's superseded/explicit-reference reads.
# ``accept_evidence`` is only ever type-checked, so it is projected by type.
_ACTIVE_DERIVATION_CARD_PATHS: tuple[tuple[str, ...], ...] = (
    ("archive_operation",),
    ("archive_reason",),
    ("superseded_by",),
    ("accepted_request_id",),
    ("accepted_by",),
    ("accepted_at",),
    ("quality_review", "target_task_id"),
    ("quality_review", "target_status"),
    ("terminal_review", "evidence", "quality_review", "target_task_id"),
    ("terminal_review", "evidence", "quality_review", "target_status"),
    ("implementation", "target_task_id"),
    ("implementation", "target_status"),
    ("retry_target", "target_task_id"),
    ("retry_target", "task_id"),
    ("retry_target", "target_status"),
    ("retry_target", "kind"),
)


@functools.lru_cache(maxsize=1)
def _active_derivation_paths() -> tuple[tuple[str, ...], ...]:
    # The explicit NeedFix reference keys are owned by needfix_store; import the
    # owner lazily (no import-time cost or cycle) instead of restating them.
    from . import needfix_store

    return _ACTIVE_DERIVATION_CARD_PATHS + tuple(
        (key,) for key in needfix_store._EXPLICIT_NEEDFIX_REF_KEYS
    )


@functools.lru_cache(maxsize=1)
def _active_derivation_select_sql() -> str:
    paths = ", ".join("'$." + ".".join(path) + "'" for path in _active_derivation_paths())
    columns = ", ".join(f"t.{name} AS {name}" for name in _ACTIVE_DERIVATION_COLUMNS)
    return (
        f"SELECT {columns}, "
        f"CASE WHEN json_valid(t.card_json) THEN json_extract(t.card_json, {paths}) END "
        "AS card_facts, "
        "CASE WHEN json_valid(t.card_json) THEN json_type(t.card_json, '$.accept_evidence') END "
        "AS accept_evidence_type, "
        # Only a card_json SQLite cannot validate ships whole, so Python decodes
        # it exactly as _decode_task_card would (malformed -> {}).
        "CASE WHEN json_valid(t.card_json) THEN NULL ELSE t.card_json END "
        "AS unvalidated_card_json "
    )


def _card_path_value(card_json: Mapping[str, Any], path: tuple[str, ...]) -> Any:
    node: Any = card_json
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _decode_active_derivation_card(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    """Build the narrow derivation card for one projected ``tasks`` row."""
    paths = _active_derivation_paths()
    raw_facts = row["card_facts"]
    if raw_facts is not None:
        values = json.loads(raw_facts)
        accept_evidence_is_object = row["accept_evidence_type"] == "object"
    else:
        try:
            card_json = json.loads(row["unvalidated_card_json"] or "{}")
        except json.JSONDecodeError:
            card_json = {}
        if not isinstance(card_json, dict):
            card_json = {}
        values = [_card_path_value(card_json, path) for path in paths]
        accept_evidence_is_object = isinstance(card_json.get("accept_evidence"), Mapping)
    card: dict[str, Any] = {}
    for path, value in zip(paths, values, strict=True):
        node = card
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = value
    card["accept_evidence"] = {} if accept_evidence_is_object else None
    for name in _ACTIVE_DERIVATION_COLUMNS:
        card[name] = row[name]
    card["status"] = canonical_status(card)
    return card


# NF-2026-02114: the read-only summary surfaces -- ``core.task_plan_snapshot``,
# the dashboard snapshot's NeedFix/roadmap/Plan-DAG/workforce panels and the
# workforce rank -- read the ``tasks`` columns plus a few card_json keys, yet
# each decoded every card's whole card_json (history, evidence, review packets,
# launch receipts) for up to 5000 rows. This projection returns every column
# except card_json, plus only the card_json paths below, with the precedence
# ``_decode_task_card`` applies (a column wins over the same card_json key;
# ``topic``/``origin_thread_id`` fall back to card_json) and the same canonical
# ``status``.
#
# A value path carries the JSON value stored at that path (JSON null when the
# key is absent; every consumer reads through ``.get``). A shape path carries
# only whether the key holds an object (``{}``), for keys every reader merely
# type-checks. An intermediate object is rebuilt holding only its projected
# children and is absent when the card has no such key, so ``isinstance``
# checks on it answer as on the full card; a present non-object intermediate is
# projected as ``None`` (every reader of these containers requires a mapping).
TASK_SUMMARY_PROJECTION = "task_summary"

_TASK_SUMMARY_COLUMNS: tuple[str, ...] = (
    "task_id", "runner", "topic", "mode", "status", "worker_status", "priority",
    "objective", "created_at", "updated_at", "claimed_by", "claimed_at",
    "started_at", "completed_at", "origin_thread_id", "archived_at",
)

# Beyond the active-derivation paths (``_active_derivation_paths``: the NeedFix
# join and task_plan's terminal-artifact/supersession helpers):
_TASK_SUMMARY_VALUE_PATHS: tuple[tuple[str, ...], ...] = (
    # _decode_task_card's topic/origin_thread_id fallback.
    ("topic",),
    ("origin_thread_id",),
    # task_plan.build_snapshot: dependencies, write scope, pickup order and
    # operational blockers.
    ("depends_on",),
    ("allowed_writes",),
    ("claim_epoch",),
    ("rework_predecessor",),
    ("operational_blocker",),
    ("launch_request_id",),
    # workforce_catalog.build_catalog, core.classify_terminal_disposition,
    # workforce_catalog.retained_route_observations and
    # cost_ledger._task_family/_task_risk.
    ("terminal_substatus",),
    ("risk_tier",),
    ("project_context", "task_type"),
    ("deterministic_verification", "passed"),
    ("terminal_review", "substatus"),
    ("terminal_review", "evidence", "model"),
    ("terminal_review", "evidence", "adapter_id"),
    ("terminal_review", "evidence", "provider_error"),
    ("terminal_failure", "substatus"),
    ("terminal_failure", "evidence", "provider_error"),
)

# Only ever type-checked (task_plan.card_status_evidence).
_TASK_SUMMARY_SHAPE_PATHS: tuple[tuple[str, ...], ...] = (("accept_evidence",),)


@functools.lru_cache(maxsize=1)
def _task_summary_layout() -> tuple[tuple[tuple[str, ...], ...], tuple[tuple[str, ...], ...]]:
    """``(value_paths, typed_paths)`` of the summary projection.

    ``typed_paths`` are the intermediates and shape paths whose JSON type is
    read, ordered parent-first so the decoder can rebuild the nesting.
    """
    shape_paths = _TASK_SUMMARY_SHAPE_PATHS
    value_paths = tuple(
        path
        for path in dict.fromkeys(_TASK_SUMMARY_VALUE_PATHS + _active_derivation_paths())
        if path not in shape_paths
    )
    typed: dict[tuple[str, ...], None] = {}
    for path in value_paths + shape_paths:
        for depth in range(1, len(path)):
            typed.setdefault(path[:depth])
    for path in shape_paths:
        typed.setdefault(path)
    overlap = sorted(".".join(path) for path in value_paths if path in typed)
    if overlap:
        raise RuntimeError(f"task summary value path is also a container: {overlap}")
    return value_paths, tuple(sorted(typed, key=len))


def _json_path_literal(path: tuple[str, ...]) -> str:
    return "'$." + ".".join(path) + "'"


@functools.lru_cache(maxsize=1)
def _task_summary_select_sql() -> str:
    value_paths, typed_paths = _task_summary_layout()
    columns = ", ".join(f"t.{name} AS {name}" for name in _TASK_SUMMARY_COLUMNS)
    types = ", ".join(
        f"json_type(t.card_json, {_json_path_literal(path)})" for path in typed_paths
    )
    values = ", ".join(_json_path_literal(path) for path in value_paths)
    return (
        f"SELECT {columns}, "
        f"CASE WHEN json_valid(t.card_json) THEN json_array({types}) END AS card_types, "
        f"CASE WHEN json_valid(t.card_json) THEN json_extract(t.card_json, {values}) END "
        "AS card_values, "
        # Only a card_json SQLite cannot validate ships whole, so Python decodes
        # it exactly as _decode_task_card would (malformed -> {}).
        "CASE WHEN json_valid(t.card_json) THEN NULL ELSE t.card_json END "
        "AS unvalidated_card_json "
    )


def _card_path_type(card_json: Mapping[str, Any], path: tuple[str, ...]) -> str | None:
    """Python twin of SQLite ``json_type``: None when absent, else object/other."""
    node: Any = card_json
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return "object" if isinstance(node, dict) else "value"


def _decode_task_summary_card(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    """Build the summary card for one ``TASK_SUMMARY_PROJECTION`` row."""
    value_paths, typed_paths = _task_summary_layout()
    raw_types = row["card_types"]
    if raw_types is not None:
        types = json.loads(raw_types)
        values = json.loads(row["card_values"])
    else:
        try:
            card_json = json.loads(row["unvalidated_card_json"] or "{}")
        except json.JSONDecodeError:
            card_json = {}
        if not isinstance(card_json, dict):
            card_json = {}
        types = [_card_path_type(card_json, path) for path in typed_paths]
        values = [_card_path_value(card_json, path) for path in value_paths]
    projected: dict[str, Any] = {}
    containers: dict[tuple[str, ...], dict[str, Any]] = {(): projected}
    for path, kind in zip(typed_paths, types, strict=True):
        parent = containers.get(path[:-1])
        if parent is None or kind is None:
            continue
        if kind == "object":
            node: dict[str, Any] = {}
            parent[path[-1]] = node
            containers[path] = node
        else:
            parent[path[-1]] = None
    for path, value in zip(value_paths, values, strict=True):
        parent = containers.get(path[:-1])
        if parent is not None:
            parent[path[-1]] = value
    card = {**projected, **{name: row[name] for name in _TASK_SUMMARY_COLUMNS}}
    if not card.get("topic") and projected.get("topic"):
        card["topic"] = projected["topic"]
    if not card.get("origin_thread_id") and projected.get("origin_thread_id"):
        card["origin_thread_id"] = projected["origin_thread_id"]
    card["status"] = canonical_status(card)
    return card


# NF-2026-02118: the reconciler's escaped-defect attribution
# (``sdlc_attribution.load_accepted_catalog``) reads, per manager-accepted card,
# only the accepted request id and the sealed accepted-outcome receipt, yet it
# decoded every card whole (28 s, ~800 MB tracemalloc peak on the canonical
# store). This projection returns ``task_id`` plus only those two card_json
# values. ``accept_evidence`` is rebuilt holding only the receipt and is absent
# when the card carries no such object, so ``isinstance`` checks on it answer as
# on the full card; the receipt is JSON null when absent, as ``.get`` answers.
ACCEPTED_RECEIPT_PROJECTION = "accepted_receipt"

_ACCEPTED_RECEIPT_VALUE_PATHS: tuple[tuple[str, ...], ...] = (
    ("accepted_request_id",),
    ("accept_evidence", "accepted_outcome_receipt"),
)

_ACCEPTED_RECEIPT_SELECT_SQL = (
    "SELECT t.task_id AS task_id, "
    "CASE WHEN json_valid(t.card_json) THEN json_extract(t.card_json, "
    + ", ".join(_json_path_literal(path) for path in _ACCEPTED_RECEIPT_VALUE_PATHS)
    + ") END AS receipt_values, "
    "CASE WHEN json_valid(t.card_json) THEN json_type(t.card_json, '$.accept_evidence') END "
    "AS accept_evidence_type, "
    # Only a card_json SQLite cannot validate ships whole, so Python decodes it
    # exactly as _decode_task_card would (malformed -> {}).
    "CASE WHEN json_valid(t.card_json) THEN NULL ELSE t.card_json END "
    "AS unvalidated_card_json "
)


def _decode_accepted_receipt_card(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    """Build the narrow card for one ``ACCEPTED_RECEIPT_PROJECTION`` row."""
    raw_values = row["receipt_values"]
    if raw_values is not None:
        request_id, receipt = json.loads(raw_values)
        evidence_is_object = row["accept_evidence_type"] == "object"
    else:
        try:
            card_json = json.loads(row["unvalidated_card_json"] or "{}")
        except json.JSONDecodeError:
            card_json = {}
        if not isinstance(card_json, dict):
            card_json = {}
        request_id, receipt = (
            _card_path_value(card_json, path) for path in _ACCEPTED_RECEIPT_VALUE_PATHS
        )
        evidence_is_object = isinstance(card_json.get("accept_evidence"), dict)
    card: dict[str, Any] = {"task_id": row["task_id"], "accepted_request_id": request_id}
    if evidence_is_object:
        card["accept_evidence"] = {"accepted_outcome_receipt": receipt}
    return card


def _card_projection(
    projection: str | None,
) -> tuple[str, Callable[[Any], dict[str, Any]]] | None:
    """``(select_sql, decode)`` for a narrow card projection, None for full cards.

    An unknown projection fails closed rather than silently returning full cards.
    """
    if projection is None:
        return None
    if projection == ACTIVE_DERIVATION_PROJECTION:
        return _active_derivation_select_sql(), _decode_active_derivation_card
    if projection == TASK_SUMMARY_PROJECTION:
        return _task_summary_select_sql(), _decode_task_summary_card
    if projection == ACCEPTED_RECEIPT_PROJECTION:
        return _ACCEPTED_RECEIPT_SELECT_SQL, _decode_accepted_receipt_card
    raise ValueError(f"unknown task card projection: {projection!r}")


def list_task_cards(
    root: str | Path,
    *,
    limit: int = 500,
    status: str | None = None,
    topic: str | None = None,
    decode_errors: list[dict[str, Any]] | None = None,
    projection: str | None = None,
) -> list[dict[str, Any]]:
    """Return bounded canonical task cards with one readiness check/query.

    Dashboard aggregates previously performed ``list_tasks`` followed by one
    ``get_task`` connection and SQLite ``quick_check`` per row. On mature
    repositories that N+1 pattern made every dashboard refresh take tens of
    seconds. This batch reader preserves the identical canonical card decode
    while keeping the operation to one verified database snapshot.

    ``status`` (canonical, ``"all"`` means unfiltered) and ``topic`` narrow the
    snapshot with the predicates ``list_tasks``/``core.list_tasks`` apply,
    newest ``updated_at`` first, before ``limit``. When ``decode_errors`` is a
    list, a row whose card cannot be decoded is recorded there as
    ``{"task_id", "error_kind", "error_message"}`` instead of aborting the
    batch; every other row is still returned.

    ``projection=ACTIVE_DERIVATION_PROJECTION`` returns the same rows in the
    same order, each reduced to the fields the NeedFix active derivation reads
    (see ``_ACTIVE_DERIVATION_CARD_PATHS``) without reading or decoding the
    rest of ``card_json``. ``projection=TASK_SUMMARY_PROJECTION`` likewise
    returns every column plus only the card_json paths the read-only summary
    surfaces read (see ``_TASK_SUMMARY_VALUE_PATHS``), and
    ``projection=ACCEPTED_RECEIPT_PROJECTION`` only ``task_id`` plus the
    accepted request id and sealed receipt (see
    ``_ACCEPTED_RECEIPT_VALUE_PATHS``). A projection is not combinable with
    ``decode_errors``.
    """
    narrow = _card_projection(projection)
    if narrow is not None and decode_errors is not None:
        raise ValueError("decode_errors is not supported with a card projection")
    _readiness, db_path = _require_ready(root)
    bounded_limit = max(1, min(int(limit), 5000))
    filters: list[str] = []
    params: list[Any] = []
    if status and status != "all":
        filters.append(f"+rowid IN (SELECT rowid FROM tasks WHERE ({_CANONICAL_STATUS_CASE_SQL}) = ?)")
        params.append(status)
    if topic:
        filters.append(f"{_TASK_TOPIC_FILTER_SQL} = ?")
        params.append(topic)
    if narrow is not None:
        query = narrow[0] + _TASK_CARDS_NEWEST_FIRST_TEMPLATE.format(
            where=(" WHERE " + " AND ".join(filters)) if filters else ""
        )
    else:
        query = (
            "SELECT t.* "
            + _TASK_CARDS_NEWEST_FIRST_TEMPLATE.format(where=" WHERE " + " AND ".join(filters))
            if filters
            else _LIST_TASK_CARDS_SQL
        )
    params.append(bounded_limit)
    conn = _connect(db_path, readonly=True)
    try:
        rows = conn.execute(query, params).fetchall()
    finally:
        conn.close()
    if narrow is not None:
        decode = narrow[1]
        return [decode(row) for row in rows]
    if decode_errors is None:
        return [_decode_task_card(row) for row in rows]
    cards: list[dict[str, Any]] = []
    for row in rows:
        try:
            cards.append(_decode_task_card(row, strict=True))
        except Exception as exc:  # noqa: BLE001 -- one bad row never aborts the batch
            decode_errors.append({
                "task_id": str(row["task_id"] or ""),
                "error_kind": "json_parse_error" if isinstance(exc, json.JSONDecodeError) else "invalid_card",
                "error_message": f"{type(exc).__name__}: {exc}"[:200],
            })
    return cards


def list_task_ids_newest_first(root: str | Path, *, limit: int = 500) -> list[str]:
    """The task_ids :func:`list_task_cards` would return, in its order.

    The same bounded newest-``updated_at``-first snapshot query as an unfiltered
    ``list_task_cards(root, limit=limit)``, selecting only ``task_id``: no
    ``card_json`` is read, so a caller that only needs the order of a subset
    can fetch that subset's cards with :func:`get_tasks`.
    """
    _readiness, db_path = _require_ready(root)
    bounded_limit = max(1, min(int(limit), 5000))
    conn = _connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT t.task_id AS task_id " + _TASK_CARDS_NEWEST_FIRST_SQL, (bounded_limit,)
        ).fetchall()
    finally:
        conn.close()
    return [str(row["task_id"] or "") for row in rows]


_LIST_TASK_ROUTING_FACTS_SQL = (
    "SELECT t.task_id AS task_id, t.topic AS topic, "
    "CASE WHEN json_valid(t.card_json) THEN json_extract(t.card_json, "
    "'$.topic', '$.project_context.task_type', '$.risk_tier') END AS card_facts "
    + _TASK_CARDS_NEWEST_FIRST_SQL
)


def list_task_routing_facts(root: str | Path, *, limit: int = 500) -> list[dict[str, Any]]:
    """Return topic, task type and risk tier of the newest tasks without decoding their cards."""
    _readiness, db_path = _require_ready(root)
    bounded_limit = max(1, min(int(limit), 5000))
    conn = _connect(db_path, readonly=True)
    try:
        rows = conn.execute(_LIST_TASK_ROUTING_FACTS_SQL, (bounded_limit,)).fetchall()
    finally:
        conn.close()
    facts: list[dict[str, Any]] = []
    for row in rows:
        card_topic, task_type, risk_tier = (
            json.loads(row["card_facts"]) if row["card_facts"] else (None, None, None)
        )
        facts.append({
            "task_id": row["task_id"],
            "topic": row["topic"] or card_topic or "",
            "project_context": {"task_type": task_type},
            "risk_tier": risk_tier,
        })
    return facts


_REVIEW_STATUS_VALUES: tuple[str, ...] = ("review", "ready_for_review", "codex_review", "awaiting_review")

_REVIEW_QUEUE_SQL = (
    "SELECT task_id, runner, "
    "CASE WHEN NULLIF(topic, '') IS NOT NULL THEN topic "
    "WHEN json_valid(card_json) THEN json_extract(card_json, '$.topic') "
    "ELSE NULL END AS topic, "
    "status, worker_status, archived_at, updated_at, "
    "CASE WHEN json_valid(card_json) THEN json_extract(card_json, '$.terminal_substatus') "
    "ELSE NULL END AS terminal_substatus, "
    "CASE WHEN json_valid(card_json) THEN "
    "CASE json_type(card_json, '$.terminal_review') "
    "WHEN 'true' THEN 'true' WHEN 'false' THEN 'false' "
    "ELSE json_quote(json_extract(card_json, '$.terminal_review')) END "
    "ELSE NULL END AS terminal_review_json, "
    "CASE WHEN json_valid(card_json) "
    "AND json_type(card_json, '$.manager_ready_receipt') = 'object' "
    "THEN json_extract(card_json, '$.manager_ready_receipt') "
    "ELSE NULL END AS manager_ready_receipt_json, "
    "CASE WHEN json_valid(card_json) "
    "AND json_type(card_json, '$.claim_epoch') IN ('integer', 'text') "
    "THEN json_extract(card_json, '$.claim_epoch') "
    "ELSE NULL END AS claim_epoch "
    "FROM tasks WHERE (lower(status) IN ({placeholders}) OR lower(worker_status) IN ({placeholders})) "
    "AND trim(COALESCE(archived_at, ''), char(9)||char(10)||char(11)||char(12)||char(13)||char(32)) = '' "
    "AND lower(status) NOT IN ('finished', 'completed', 'stale_already_done') "
    "AND lower(worker_status) != 'done' "
    "AND lower(status) NOT LIKE 'blocked%' "
    "AND lower(worker_status) NOT LIKE 'blocked%' "
    "AND lower(worker_status) NOT LIKE 'deferred%' "
    "ORDER BY updated_at DESC LIMIT ?"
)


def list_infra_blocked_cards(root: str | Path, *, limit: int = 200) -> list[dict[str, Any]]:
    """Bounded ``finalize_failed`` cards carrying ``infra_blocked`` (NF-2026-02496).

    Projected in SQLite to the fields ``infra_blocked.retry_now_section``
    reads, newest first; ``status`` is the canonical status. A row whose
    record does not decode is skipped: it names nothing a retry could match.
    """

    _readiness, db_path = _require_ready(root)
    bounded = max(1, min(int(limit), 1000))
    conn = _connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT task_id, runner, status, worker_status, claimed_by, archived_at, "
            "completed_at, updated_at, "
            "json_extract(card_json, '$.launch_request_id') AS launch_request_id, "
            "json_extract(card_json, '$.terminal_substatus') AS terminal_substatus, "
            "json_extract(card_json, '$.infra_blocked') AS infra_blocked_json "
            "FROM tasks WHERE lower(worker_status) = 'finalize_failed' "
            "AND json_extract(card_json, '$.infra_blocked') IS NOT NULL "
            "ORDER BY updated_at DESC LIMIT ?",
            (bounded,),
        ).fetchall()
    finally:
        conn.close()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        try:
            blocked = json.loads(item.pop("infra_blocked_json") or "null")
        except (TypeError, ValueError):
            continue
        if not isinstance(blocked, dict):
            continue
        item["infra_blocked"] = blocked
        item["status"] = canonical_status(item)
        result.append(item)
    return result


def list_review_queue_cards(root: str | Path, *, limit: int = 500) -> list[dict[str, Any]]:
    """Return bounded canonical review-status cards, filtered and projected in SQLite.

    The candidate predicate matches ``lower(status)``/``lower(worker_status)``
    against the review alias literals -- exactly the case-insensitive
    comparison ``canonical_status`` makes -- so a mixed-case persisted alias
    (e.g. ``status='Review'``) is not silently dropped before the Python
    cross-check below ever sees it. Both sides of the ``OR`` stay sargable
    because they are backed by expression indexes
    (``idx_task_store_tasks_status_lower`` / ``idx_task_store_tasks_worker_status_lower``),
    so SQLite still plans a ``MULTI-INDEX OR`` instead of a table scan
    (verified with ``EXPLAIN QUERY PLAN`` against ``_REVIEW_QUEUE_SQL`` itself
    by ``test_list_review_queue_cards_production_query_uses_indexed_plan``).
    Only rows whose column already carries a review-alias literal are read,
    so ``card_json`` for unrelated terminal/non-review rows is never touched.

    ``archived_at`` is compared with
    ``trim(COALESCE(archived_at, ''), <ascii whitespace>) = ''`` rather than a
    bare ``= ''`` so it stays whitespace-equivalent to ``canonical_status``'s
    ``str(row.get("archived_at") or "").strip()``: a genuine SQL ``NULL``
    (a legacy row predating this store's ``NOT NULL DEFAULT ''`` column
    constraint) and a whitespace-only value (e.g. ``' '``) both read as
    active, exactly like the Python side treats ``None``/whitespace-only
    strings as not archived, instead of the bare ``COALESCE`` form silently
    treating a whitespace-only value as archived.

    That candidate predicate alone is a superset of ``canonical_status``'s
    ``review`` branch -- e.g. a row with ``status='review'`` but
    ``worker_status='done'`` matches it even though its canonical status is
    ``finished`` -- so the query additionally excludes, in SQL and equally
    case-insensitively, every higher-precedence branch ``canonical_status``
    checks before ``review`` (archived, the finished set, the
    blocked/deferred prefixes). With those exclusions applied the remaining
    rows are exactly the ``review`` rows, so ``ORDER BY updated_at DESC`` and
    ``LIMIT`` run in SQL too, without a higher-precedence false positive ever
    crowding a genuine review row out of the bounded response.
    ``canonical_status`` is still recomputed in Python below as a fail-closed
    cross-check of the same row data, never as the mechanism that enforces
    the bound.

    ``topic`` falls back to ``card_json.topic`` when the column is empty,
    matching the legacy ``core.review_queue``/``_decode_task_card`` display
    fallback -- otherwise a task whose display label only ever lived in
    ``card_json`` would regress to an empty/wrong label. The fallback is
    guarded by ``json_valid`` for the same fail-closed reason as
    ``terminal_substatus``/``terminal_review`` below.

    Only ``topic``, ``terminal_substatus``, ``terminal_review``,
    ``manager_ready_receipt`` and ``claim_epoch`` -- the ``card_json`` fields
    ``core.review_queue`` and ``manager_ready_marker`` read (NF-2026-02358:
    without the last two every marker check failed) -- are projected out via
    ``json_extract``, guarded by ``json_valid`` so one malformed selected
    row's ``card_json`` degrades to null extras instead of raising and
    failing the whole query. ``terminal_review`` additionally goes through
    ``json_type``/``json_quote`` so a JSON scalar (number, boolean or string)
    is re-encoded into valid JSON text before it ever reaches
    ``json.loads`` -- plain ``json_extract`` returns JSON scalars as native
    SQLite INTEGER/REAL/TEXT, and passing an int/float straight to
    ``json.loads`` raises ``TypeError`` instead of degrading gracefully.
    """
    _readiness, db_path = _require_ready(root)
    bounded_limit = max(1, min(int(limit), 5000))
    placeholders = ",".join("?" for _ in _REVIEW_STATUS_VALUES)
    query = _REVIEW_QUEUE_SQL.format(placeholders=placeholders)
    conn = _connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            query,
            (*_REVIEW_STATUS_VALUES, *_REVIEW_STATUS_VALUES, bounded_limit),
        ).fetchall()
    finally:
        conn.close()
    cards: list[dict[str, Any]] = []
    for row in rows:
        card = dict(row)
        card["terminal_review"] = _decode_projected_json(card.pop("terminal_review_json", None))
        # ``manager_ready_marker`` reads these two (NF-2026-02358).
        card["manager_ready_receipt"] = _decode_projected_json(
            card.pop("manager_ready_receipt_json", None)
        )
        card["status"] = canonical_status(card)
        if card["status"] != "review":
            continue
        cards.append(card)
    return cards


def _decode_projected_json(raw: Any) -> Any:
    """Decode one ``json_extract`` projection; anything undecodable reads as None."""
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None


# Terminal event names that carry a provider route outcome in their evidence.
# ``terminal_review`` is included because a route SUCCESS is what closes a
# failure circuit; reading failures alone would leave a circuit open forever
# after the route recovered.
ROUTE_OBSERVATION_EVENTS: tuple[str, ...] = (
    "terminal_review",
    "terminal_failure",
    "launch_failed",
)


def route_terminal_observations(
    root: str | Path,
    *,
    adapter_id: str,
    model: str,
    since_iso: str,
    limit_per_event: int = 200,
    provider_prefix: str = "",
) -> list[dict[str, Any]]:
    """Return retained terminal observations for one exact provider route.

    The process ledger this repository keeps under
    ``.aiworkhub/runtime/process_logs`` is pruned on a short horizon (19 rows
    were retained when NF-2026-00655 was measured, against 31 retained
    ``terminal_failure`` events for one dead route alone), so a circuit
    computed from it alone reads a route that failed 31 times in a row as
    never observed.  The canonical event log is retained for 90 days and
    records ``evidence.adapter_id``/``evidence.model`` on every terminal
    transition, so it is the durable answer to "what did this exact route do
    recently".

    Rows are shaped exactly like the process-ledger rows ``_route_circuit``
    already consumes (``state``/``error``/``provider_error``/``finished_at``)
    so one circuit implementation serves both evidence sources.  The query is
    bounded per event name by the existing ``(event, event_id DESC)`` index
    and then filtered to ``since_iso``; nothing scans the whole log.
    """
    _readiness, db_path = _require_ready(root)
    wanted_adapter = str(adapter_id or "").strip()
    wanted_model = str(model or "").strip()
    wanted_prefix = str(provider_prefix or "").strip().casefold()
    if not wanted_adapter or not (wanted_model or wanted_prefix):
        return []
    bounded = max(1, min(int(limit_per_event), 1000))
    window_start = str(since_iso or "")
    rows: list[dict[str, Any]] = []
    conn = _connect(db_path, readonly=True)
    try:
        for event in ROUTE_OBSERVATION_EVENTS:
            for record in conn.execute(
                "SELECT task_id, runner, payload_json, created_at FROM task_events "
                "WHERE event=? ORDER BY event_id DESC LIMIT ?",
                (event, bounded),
            ).fetchall():
                created_at = str(record["created_at"] or "")
                if window_start and created_at < window_start:
                    # Rows arrive newest-first, so the first row older than the
                    # window ends this event name's useful range.
                    break
                try:
                    payload = json.loads(record["payload_json"] or "{}")
                except (TypeError, ValueError):
                    continue
                if not isinstance(payload, dict):
                    continue
                evidence = payload.get("evidence")
                if not isinstance(evidence, dict):
                    continue
                if str(evidence.get("adapter_id") or "").strip() != wanted_adapter:
                    continue
                observed_model = str(evidence.get("model") or "").strip()
                if wanted_prefix:
                    if observed_model.split("/", 1)[0].strip().casefold() != wanted_prefix:
                        continue
                elif observed_model != wanted_model:
                    continue
                verification = payload.get("deterministic_verification")
                substatus = ""
                if isinstance(verification, dict):
                    substatus = str(verification.get("substatus") or "").strip()
                if not substatus:
                    substatus = (
                        "launch_failed" if event == "launch_failed" else "worker_failed"
                    )
                observation = {
                    "task_id": str(record["task_id"] or ""),
                    "runner": str(record["runner"] or ""),
                    "adapter_id": wanted_adapter,
                    "model": observed_model,
                    "state": substatus,
                    "error": str(evidence.get("error") or ""),
                    "finished_at": created_at,
                }
                provider_error = evidence.get("provider_error")
                if isinstance(provider_error, dict):
                    observation["provider_error"] = provider_error
                rows.append(observation)
    finally:
        conn.close()
    return rows


def get_task(
    root: str | Path,
    task_id: str,
    *,
    readiness: StorageReadiness | None = None,
    projection: str | None = None,
) -> dict[str, Any] | None:
    """Canonical detail for exactly one bounded task_id, or None if unknown.

    A caller that already verified ``readiness`` for ``root`` passes it to skip
    the per-call ``storage_readiness`` check; a not-ready value still raises.
    ``projection`` has the meaning :func:`list_task_cards` documents.
    """
    narrow = _card_projection(projection)
    db_path = _db_path_for(root, readiness)
    conn = _connect(db_path, readonly=True)
    try:
        if narrow is not None:
            row = conn.execute(
                narrow[0] + "FROM tasks t WHERE t.task_id=?",
                (task_id,),
            ).fetchone()
        else:
            row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    if narrow is not None:
        return narrow[1](row)
    return _decode_task_card(row)


def get_tasks(
    root: str | Path,
    task_ids: Iterable[str],
    *,
    readiness: StorageReadiness | None = None,
    projection: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Canonical cards for many task_ids over one connection; unknown ids absent.

    ``projection`` has the meaning :func:`list_task_cards` documents.
    """
    narrow = _card_projection(projection)
    ordered = list(dict.fromkeys(task_ids))
    if not ordered:
        return {}
    db_path = _db_path_for(root, readiness)
    select = narrow[0] + "FROM tasks t" if narrow is not None else "SELECT * FROM tasks t"
    decode = narrow[1] if narrow is not None else _decode_task_card
    found: dict[str, dict[str, Any]] = {}
    conn = _connect(db_path, readonly=True)
    try:
        for start in range(0, len(ordered), _GET_TASKS_CHUNK):
            chunk = ordered[start : start + _GET_TASKS_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            rows = conn.execute(
                f"{select} WHERE t.task_id IN ({placeholders})", chunk
            ).fetchall()
            for row in rows:
                card = decode(row)
                found[str(row["task_id"])] = card
    finally:
        conn.close()
    return found


def is_task_queue_lock_error(exc: BaseException) -> bool:
    """True when ``exc`` is a SQLite busy/locked error from the task queue."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return "database is locked" in text or "database is busy" in text


def task_queue_contention_reason(root: str | Path, exc: BaseException) -> str:
    """Name the exact contended task-queue store for a bounded read failure."""
    store = "task_queue.sqlite"
    try:
        _readiness, db_path = _require_ready(root)
        store = Path(db_path).name
    except Exception:  # noqa: BLE001 -- naming must never mask the contention
        pass
    return f"task_queue_contended:{store}:{exc}"[:500]


def read_target_card(
    root: str | Path,
    task_id: str,
    *,
    contention_timeout_ms: int = 2000,
) -> dict[str, Any] | None:
    """Read exactly one launch-target card, naming task-queue contention.

    The launch path must tell "the target card is genuinely invalid" apart
    from "a finalizer writer storm on task_queue.sqlite starved this read". A
    bare ``sqlite3.OperationalError: database is locked`` read as the former
    while it was really the latter, sending an operator hunting the Source
    Graph index for two hours. Bound the read and, when it loses to a live
    writer, raise :class:`TaskQueueContended` naming the exact contended store
    rather than widening the timeout to hide the storm.
    """
    _readiness, db_path = _require_ready(root)
    try:
        conn = _connect(db_path, readonly=True, busy_timeout_ms=contention_timeout_ms)
    except sqlite3.OperationalError as exc:
        if is_task_queue_lock_error(exc):
            raise TaskQueueContended(task_queue_contention_reason(root, exc)) from exc
        raise
    try:
        row = conn.execute(
            "SELECT * FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if is_task_queue_lock_error(exc):
            raise TaskQueueContended(task_queue_contention_reason(root, exc)) from exc
        raise
    finally:
        conn.close()
    if row is None:
        return None
    return _decode_task_card(row)


def callback_bridge_health(root: str | Path) -> dict[str, Any]:
    """Redacted-safe callback bridge health: bound/unbound task counts and
    per-state outbox counts. Never exposes a full origin_thread_id."""
    _readiness, db_path = _require_ready(root)
    conn = _connect(db_path, readonly=True)
    try:
        counts = {state: 0 for state in ("pending", "inflight", "delivered", "dead_letter", "superseded")}
        for row in conn.execute("SELECT state, COUNT(*) AS n FROM callback_outbox GROUP BY state"):
            counts[str(row["state"])] = int(row["n"])
        batch_counts = {
            state: 0
            for state in ("pending", "inflight", "delivered", "dead_letter", "superseded")
        }
        for row in conn.execute("SELECT state, COUNT(*) AS n FROM callback_batches GROUP BY state"):
            batch_counts[str(row["state"])] = int(row["n"])
        inflight_batch_member_count = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM callback_outbox "
                "WHERE batch_id IN (SELECT batch_id FROM callback_batches WHERE state='inflight')"
            ).fetchone()["n"]
        )
        total_tasks = int(conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"])
        bound_task_count = int(
            conn.execute(
                "SELECT COUNT(DISTINCT task_id) AS n FROM callback_outbox WHERE origin_thread_id != ''"
            ).fetchone()["n"]
        )
        attempt_row = conn.execute(
            "SELECT COALESCE(SUM(attempts), 0) AS attempts_total, "
            "COALESCE(SUM(CASE WHEN attempts > 1 THEN attempts - 1 ELSE 0 END), 0) AS retry_count, "
            "COALESCE(MAX(attempts), 0) AS max_attempts FROM callback_outbox"
        ).fetchone()
        last_delivered = conn.execute(
            "SELECT task_id, transition, updated_at FROM callback_outbox "
            "WHERE state='delivered' ORDER BY updated_at DESC, outbox_id DESC LIMIT 1"
        ).fetchone()
        last_dead_letter = conn.execute(
            "SELECT task_id, transition, updated_at, last_error FROM callback_outbox "
            "WHERE state='dead_letter' ORDER BY updated_at DESC, outbox_id DESC LIMIT 1"
        ).fetchone()
        latest_terminal = conn.execute(
            "SELECT state, updated_at, last_error FROM callback_outbox "
            "WHERE state IN ('delivered','dead_letter') "
            "ORDER BY updated_at DESC, outbox_id DESC LIMIT 1"
        ).fetchone()
        oldest_pending = conn.execute(
            "SELECT MIN(created_at) AS created_at FROM callback_outbox "
            "WHERE state IN ('pending', 'inflight')"
        ).fetchone()
        batch_attempt_row = conn.execute(
            "SELECT COALESCE(SUM(attempts), 0) AS attempts_total, "
            "COALESCE(SUM(CASE WHEN attempts > 1 THEN attempts - 1 ELSE 0 END), 0) AS retry_count, "
            "COALESCE(MAX(attempts), 0) AS max_attempts FROM callback_batches"
        ).fetchone()
        last_dead_batch = conn.execute(
            "SELECT member_count, updated_at, last_error FROM callback_batches "
            "WHERE state='dead_letter' ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
        # RM-2026-00040: same predicate the claim-path reclaim uses, evaluated
        # read-only on this connection (no write, no new connection).
        from . import callback_store

        stranded_inflight_count = len(
            callback_store.stranded_inflight_batches(
                conn,
                now=callback_store.utc_now(),
                grace_seconds=callback_store.STRANDED_INFLIGHT_GRACE_SECONDS,
            )
        )
    finally:
        conn.close()
    backlog_count = counts["pending"] + counts["inflight"]
    latest_terminal_state = str(latest_terminal["state"] if latest_terminal else "")
    current_delivery_error = (
        str(latest_terminal["last_error"] or "")[:500]
        if latest_terminal is not None and latest_terminal_state == "dead_letter"
        else ""
    )
    return {
        "ok": True,
        "total": sum(counts.values()),
        "by_state": counts,
        "backlog_count": backlog_count,
        "attempts_total": int(attempt_row["attempts_total"]),
        "retry_count": int(attempt_row["retry_count"]),
        "max_attempts": int(attempt_row["max_attempts"]),
        "oldest_pending_at": str(oldest_pending["created_at"] or ""),
        "last_delivered_task_id": str(last_delivered["task_id"] if last_delivered else ""),
        "last_delivered_transition": str(last_delivered["transition"] if last_delivered else ""),
        "last_delivered_at": str(last_delivered["updated_at"] if last_delivered else ""),
        "last_dead_letter_task_id": str(last_dead_letter["task_id"] if last_dead_letter else ""),
        "last_dead_letter_transition": str(last_dead_letter["transition"] if last_dead_letter else ""),
        "last_dead_letter_at": str(last_dead_letter["updated_at"] if last_dead_letter else ""),
        "last_dead_letter_error": str(last_dead_letter["last_error"] if last_dead_letter else "")[:500],
        # ``last_dead_letter_*`` is immutable history, not current health.
        # A later successful delivery proves recovery and must prevent the
        # dashboard from rendering an old failure as a live outage.
        "current_delivery_status": (
            "degraded" if latest_terminal_state == "dead_letter" else
            "healthy" if latest_terminal_state == "delivered" else
            "unknown"
        ),
        "current_delivery_error": current_delivery_error,
        "latest_terminal_at": str(latest_terminal["updated_at"] if latest_terminal else ""),
        "recovered_after_last_dead_letter": bool(
            last_dead_letter is not None and latest_terminal_state == "delivered"
        ),
        "batches": {
            "total": sum(batch_counts.values()),
            "by_state": batch_counts,
            "inflight_batch_member_count": inflight_batch_member_count,
            "attempts_total": int(batch_attempt_row["attempts_total"]),
            "retry_count": int(batch_attempt_row["retry_count"]),
            "max_attempts": int(batch_attempt_row["max_attempts"]),
            "last_dead_letter_batch_member_count": int(last_dead_batch["member_count"] if last_dead_batch else 0),
            "last_dead_letter_batch_at": str(last_dead_batch["updated_at"] if last_dead_batch else ""),
            "last_dead_letter_batch_error": str(last_dead_batch["last_error"] if last_dead_batch else "")[:500],
            "stranded_inflight_count": stranded_inflight_count,
        },
        "bound_task_count": bound_task_count,
        "unbound_task_count": max(0, total_tasks - bound_task_count),
    }


def database_identity(root: str | Path) -> dict[str, Any]:
    """Return bounded, non-secret identity for the bound canonical queue."""
    readiness, db_path = _require_ready(root)
    repo = inspect_repository(root, expected_repo_id=readiness.repo_id)
    conn = _connect(db_path, readonly=True)
    try:
        row = conn.execute("PRAGMA user_version").fetchone()
        user_version = int(row[0] if row else 0)
        schema_rows = conn.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name"
        ).fetchall()
        schema_sql = "\n".join(str(item[0]) for item in schema_rows if item[0])
    finally:
        conn.close()
    material = "\n".join((str(repo.root), str(db_path.resolve()), str(user_version), schema_sql))
    return {
        "repository_root": str(repo.root),
        "repo_id": repo.manifest.repo_id,
        "db_path": str(db_path.resolve()),
        "db_schema_user_version": user_version,
        "db_identity_fingerprint": hashlib.sha256(material.encode("utf-8")).hexdigest()[:32],
    }


# Terminal ``status`` column values that are legally consistent with a set
# ``archived_at``.  A row carrying ``archived_at`` while its raw ``status`` is
# anything else is the "impossible" half-applied-archive state that this
# module now refuses to create and can explicitly repair.
_ARCHIVE_TERMINAL_STATUSES: frozenset[str] = frozenset({"archived", "superseded", "finished"})

# The two values ``archive_task`` actually WRITES into the ``status`` column.
# Strictly narrower than ``_ARCHIVE_TERMINAL_STATUSES``, which also admits
# ``finished`` -- the ordinary end state of a card that was never archived.
# The inverse scan (status archive-written while ``archived_at`` is empty) must
# key on this set: keyed on the wider one it would flag every finished card in
# the repository as drift.
_ARCHIVE_WRITTEN_STATUSES: frozenset[str] = frozenset({"archived", "superseded"})


def _launch_reservation_held(
    row: Mapping[str, Any], card: Mapping[str, Any]
) -> bool:
    """True while a launch reservation is committed but has not yet started.

    A quality-reviewer launch reserves an attempt -- minting a
    ``launch_request_id`` that is attached to the card -- before any process is
    spawned.  For the minutes between that reservation and the moment the
    reviewer actually starts, the row exists and the launch is committed and
    preparing, yet no process is alive and ``started_at`` is still NULL.
    Disposing of the row in that window destroys a reviewer that is about to
    run -- the measured defect this guards.

    The signal is the RESERVATION, never ``started_at`` alone.  ``started_at``
    is written at CLAIM time, not at reservation time, so a reserved,
    preparing reviewer has ``started_at`` NULL for minutes while it is about to
    run; a guard that read that NULL as "blocked before start" would dispose of
    exactly that reviewer.  A launch is disposable only when nothing has been
    committed on its behalf, so a reservation counts as *held* only when BOTH a
    reservation id is present AND the launch has not started, and only while the
    row is still in a live pre-terminal state (``pending``/``processing``).
    Once the reservation is released -- the attempt is terminalized out of those
    states, or its id is cleared -- or the launch has actually started, nothing
    is *merely reserved* here and the ordinary disposal rules apply.

    No pid is consulted.  The tasks table has no ``pid`` column, so a live
    process is never inferred from a stored pid; a started launch is read from
    ``started_at`` and canonical status, and a reserved-not-started launch from
    its reservation id.
    """

    reservation_id = str(card.get("launch_request_id") or "").strip()
    if not reservation_id:
        return False
    if str(row.get("started_at") or "").strip():
        return False
    return canonical_status(dict(row)) in {"pending", "processing"}


def archive_task(
    root: str | Path,
    task_id: str,
    *,
    actor: str = "dashboard",
    reason: str = "",
    allow_processing: bool = False,
    operation: str = "archived",
    superseded_by: str = "",
    card_updates: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Archive one task in the bound canonical queue without deleting audit history.

    The archive is a single atomic transition.  ``archived_at`` and the
    terminal ``status`` column are written together in one UPDATE, guarded by
    a preimage ``WHERE`` clause, inside one transaction.  A row can therefore
    never be left with ``archived_at`` set while ``status`` is still a
    non-terminal value: either the whole transition commits or the row is
    untouched.  After commit the row is re-read and the reported outcome
    reflects what is actually stored, so a write that did not persist reports
    failure rather than the value it merely intended to write.

    Disposal is refused for a live launch, but no pid is ever read to decide
    that: the tasks table has no ``pid`` column, so "is something running?" is
    answered from canonical status, a held launch reservation
    (:func:`_launch_reservation_held`) and ``started_at`` -- never from a
    stored process id.  A held reservation is a commitment and is refused even
    before the row reaches ``processing``; a launch that committed nothing (no
    reservation held and never started) is disposable, and the ``reason`` is
    recorded on the card and in the audit event.
    """
    _readiness, db_path = _require_ready(root)
    terminal_status = "superseded" if operation == "superseded" else "archived"
    # Serialized on the same lease as the terminal transitions. Reachable from
    # four separate process classes -- the CLI (``core``), the dashboard MCP
    # server, ``task_engine`` and ``task_retention`` -- so its contention is
    # cross-process, not merely cross-thread. ``_begin_immediate`` puts the
    # disposal guards (reservation held, canonical processing) in the SAME
    # transaction as the preimage-guarded UPDATE that acts on them; the guards
    # themselves are untouched, and the ``WHERE`` clause remains the authority.
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT status, worker_status, archived_at, card_json, started_at "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_not_found"
        if str(row["archived_at"] or "").strip():
            return True, "already_archived"
        if not allow_processing:
            try:
                guard_card = json.loads(str(row["card_json"] or "{}"))
            except json.JSONDecodeError:
                guard_card = {}
            if not isinstance(guard_card, dict):
                guard_card = {}
            # A held launch reservation is a commitment, so a reviewer that is
            # reserved and preparing -- but has not started -- must not be
            # disposed of even before its row reaches ``processing``.  This is
            # keyed on the RESERVATION, never on ``started_at`` alone: see
            # ``_launch_reservation_held`` for why ``started_at`` NULL cannot
            # stand in for "nothing committed".
            if _launch_reservation_held(dict(row), guard_card):
                return False, "archive_processing_forbidden"
            # A genuinely running worker (canonical ``processing``, i.e. a live
            # started/claimed process) is likewise refused.  No pid is read to
            # decide this -- the tasks table has no pid column -- so liveness is
            # taken from canonical status, never a stored pid.
            if canonical_status(dict(row)) == "processing":
                return False, "archive_processing_forbidden"
        source_status = str(row["status"] or "")
        # Captured alongside ``status`` because the archive event carries both
        # as the restore preimage.  ``archive_task`` never writes
        # ``worker_status`` itself -- recording it anyway means a restore does
        # not have to depend on that remaining true.
        source_worker_status = str(row["worker_status"] or "")
        now = datetime.now(timezone.utc).isoformat()
        try:
            card = json.loads(str(row["card_json"] or "{}"))
        except json.JSONDecodeError:
            card = {}
        if not isinstance(card, dict):
            card = {}
        card["archived_at"] = now
        card["status"] = terminal_status
        card["archive_operation"] = operation
        card["archive_reason"] = reason[:200]
        card.update(card_updates or {})
        if operation == "superseded" and str(superseded_by or "").strip():
            card["superseded_by"] = str(superseded_by).strip()
        try:
            cur = conn.execute(
                "UPDATE tasks SET archived_at=?, status=?, updated_at=?, card_json=? "
                "WHERE task_id=? AND COALESCE(archived_at, '')='' AND status=?",
                (
                    now,
                    terminal_status,
                    now,
                    json.dumps(card, ensure_ascii=False, sort_keys=True),
                    task_id,
                    source_status,
                ),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False, "archive_write_conflict"
            conn.execute(
                "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    task_id,
                    operation,
                    actor,
                    json.dumps(
                        {
                            "reason": reason[:200],
                            # The pre-archive lifecycle columns, written in the
                            # SAME transaction as the archive that overwrites
                            # them, so the preimage can never disagree with the
                            # row it describes.  ``restore_task`` reads this
                            # back to reverse the archive exactly instead of
                            # guessing a prior state it was never told.
                            "preimage": {
                                "status": source_status,
                                "worker_status": source_worker_status,
                            },
                            **(
                                {"superseded_by": str(superseded_by).strip()}
                                if operation == "superseded"
                                and str(superseded_by or "").strip()
                                else {}
                            ),
                        },
                        sort_keys=True,
                    ),
                    now,
                ),
            )
            conn.commit()
        except Exception as exc:  # noqa: BLE001 -- a partial archive must never persist
            conn.rollback()
            return False, f"archive_write_failed:{type(exc).__name__}"
        stored = conn.execute(
            "SELECT archived_at, status FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if (
            stored is None
            or not str(stored["archived_at"] or "").strip()
            or str(stored["status"] or "").strip().lower() not in _ARCHIVE_TERMINAL_STATUSES
        ):
            return False, "archive_not_persisted"
        return True, operation


def attach_rework_delta(
    root: str | Path,
    task_id: str,
    *,
    predecessor_request_id: str,
    claim_epoch: int,
    descriptor: Mapping[str, Any],
) -> tuple[bool, str]:
    """Pin one sealed rework delta onto the card's exact rework predecessor.

    The janitor seals a pinned predecessor's worktree before releasing it; the
    delta is the recovery input from then on. Like :func:`archive_task` this is
    one preimage-guarded UPDATE: the ``card_json`` read is the ``WHERE`` clause,
    so a card that changed between read and write reports ``card_changed``
    instead of overwriting the newer card. An already-present delta is never
    replaced.
    """
    _readiness, db_path = _require_ready(root)
    request_id = str(predecessor_request_id or "").strip()
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT card_json FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        if row is None:
            return False, "task_missing"
        preimage = str(row["card_json"] or "{}")
        try:
            card = json.loads(preimage)
        except json.JSONDecodeError:
            card = {}
        predecessor = card.get("rework_predecessor") if isinstance(card, dict) else None
        # A capped-continuation successor's predecessor stays bound to the old id.
        from .capped_continuation import consumable_predecessor_task_id

        owner = (
            consumable_predecessor_task_id(card, task_id)
            if isinstance(card, dict)
            else task_id
        )
        if (
            not isinstance(predecessor, dict)
            or not request_id
            or str(predecessor.get("request_id") or "").strip() != request_id
            or type(claim_epoch) is not int
            or predecessor.get("claim_epoch") != claim_epoch
            or str(predecessor.get("task_id") or task_id) != owner
            or not isinstance(descriptor, Mapping)
            or descriptor.get("request_id") != request_id
            or descriptor.get("task_id") != owner
            or descriptor.get("claim_epoch") != claim_epoch
        ):
            return False, "rework_predecessor_mismatch"
        if (
            predecessor.get("rework_delta") is not None
            or predecessor.get("delta_artifact") is not None
        ):
            return False, "rework_delta_present"
        sealed = dict(descriptor)
        pinned = dict(predecessor)
        pinned["task_id"] = owner
        pinned["rework_delta"] = sealed
        pinned["delta_artifact"] = {
            "path": sealed.get("artifact_path"),
            "digest": sealed.get("artifact_sha256"),
        }
        card["rework_predecessor"] = pinned
        now = datetime.now(timezone.utc).isoformat()
        try:
            cur = conn.execute(
                "UPDATE tasks SET card_json=?, updated_at=? WHERE task_id=? AND card_json=?",
                (
                    json.dumps(card, ensure_ascii=False, sort_keys=True),
                    now,
                    task_id,
                    preimage,
                ),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False, "card_changed"
            conn.execute(
                "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    task_id,
                    "rework_delta_sealed",
                    "janitor",
                    json.dumps(
                        {
                            "request_id": request_id,
                            "claim_epoch": claim_epoch,
                            "artifact_sha256": sealed.get("artifact_sha256"),
                        },
                        sort_keys=True,
                    ),
                    now,
                ),
            )
            conn.commit()
        except Exception:  # noqa: BLE001 -- a partial attach must never persist
            conn.rollback()
            raise
    return True, "attached"


def inherit_capped_rework(
    root: str | Path,
    task_id: str,
    *,
    rework_predecessor: Mapping[str, Any],
    review_feedback: Mapping[str, Any],
    actor: str,
) -> tuple[bool, str]:
    """Pin a capped card's rework predecessor and feedback onto its successor.

    One preimage-guarded UPDATE like :func:`attach_rework_delta`: the write
    lands only while the successor is still pending, unclaimed, at claim epoch
    0 and without a rework predecessor, so a successor that was launched or
    already inherited is never overwritten.  The same write records the
    manager-only continuation marker that lets the successor consume the
    predecessor bound to the capped card's id (NF-2026-01908).
    """
    from .capped_continuation import MARKER_KEY, continuation_marker

    _readiness, db_path = _require_ready(root)
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT status, worker_status, archived_at, claimed_by, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_missing"
        preimage = str(row["card_json"] or "{}")
        try:
            card = json.loads(preimage)
        except json.JSONDecodeError:
            card = {}
        if not isinstance(card, dict):
            card = {}
        if (
            canonical_status(dict(row)) != "pending"
            or str(row["archived_at"] or "").strip()
            or str(row["claimed_by"] or "").strip()
            or card.get("claim_epoch") not in (None, 0)
            or card.get("rework_predecessor") is not None
            or card.get(MARKER_KEY) is not None
        ):
            return False, "successor_not_pristine"
        card["rework_predecessor"] = dict(rework_predecessor)
        card["review_feedback"] = dict(review_feedback)
        card[MARKER_KEY] = continuation_marker(rework_predecessor)
        now = datetime.now(timezone.utc).isoformat()
        try:
            cur = conn.execute(
                "UPDATE tasks SET card_json=?, updated_at=? WHERE task_id=? AND card_json=?",
                (
                    json.dumps(card, ensure_ascii=False, sort_keys=True),
                    now,
                    task_id,
                    preimage,
                ),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False, "card_changed"
            conn.execute(
                "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    task_id,
                    "capped_rework_inherited",
                    actor,
                    json.dumps(
                        {
                            "predecessor_request_id": rework_predecessor.get("request_id"),
                            "predecessor_task_id": rework_predecessor.get("task_id"),
                        },
                        sort_keys=True,
                    ),
                    now,
                ),
            )
            conn.commit()
        except Exception:  # noqa: BLE001 -- a partial inheritance must never persist
            conn.rollback()
            raise
    return True, "inherited"


_REWORK_DELTA_DIGEST_KEYS = frozenset({"artifact_sha256", "digest"})
_REWORK_DELTA_UNREFERENCING_STATUSES = frozenset({"finished", "archived", "superseded"})

# Card-table scans stream their cursor and filter in SQL so the server never
# holds every card's JSON text (hundreds of KB each) and its dict at once.
CANONICAL_STATUS_SQL_FUNCTION = "aiw_canonical_status"


def _canonical_status_sql(status: Any, worker_status: Any, archived_at: Any) -> str:
    return canonical_status(
        {"status": status, "worker_status": worker_status, "archived_at": archived_at}
    )


def register_canonical_status_sql(conn: sqlite3.Connection) -> None:
    """Expose :func:`canonical_status` to SQL as ``aiw_canonical_status(status,
    worker_status, archived_at)`` so a scan drops rows before their card_json
    is ever materialised in Python -- the same predicate, never a SQL copy."""
    conn.create_function(
        CANONICAL_STATUS_SQL_FUNCTION, 3, _canonical_status_sql, deterministic=True
    )


def card_json_object_proven_sql(conn: sqlite3.Connection) -> str:
    """SQL expression that is 1 only when SQLite proves ``card_json`` is
    strict RFC-8259 JSON whose top level is an object: text ``json.loads`` is
    certain to decode to a dict. 0 means "not proven", never "malformed" --
    callers still parse such rows exactly as before. Without the JSON functions
    nothing is ever proven. NUL is refused apart: SQLite's JSON parser stops
    there and Python's does not. (A printable-ASCII GLOB here was nine tenths of
    a scan's time and sent every non-ASCII card to Python.)"""
    try:
        conn.execute("SELECT json_valid('{}'), json_type('{}')").fetchone()
    except sqlite3.Error:
        return "0"
    return (
        "(CASE WHEN typeof(card_json) <> 'text' THEN 0"
        " WHEN instr(card_json, char(0)) > 0 THEN 0"
        " WHEN json_valid(card_json) = 0 THEN 0"
        " WHEN json_type(card_json) = 'object' THEN 1 ELSE 0 END)"
    )


def card_json_unrelated_sql(conn: sqlite3.Connection) -> str:
    """SQL expression (one ``?`` bound to a request-id literal) that is 1 only
    for a row proven to be a JSON object whose raw text never contains that
    literal, so no field of it can equal the id. Callers restrict the literal
    to characters ``json.dumps`` never escapes."""
    return (
        "(CASE WHEN instr(card_json, ?) > 0 THEN 0 ELSE "
        f"{card_json_object_proven_sql(conn)} END)"
    )


def referenced_rework_delta_digests(root: str | Path) -> set[str]:
    """Every sealed-delta digest a still-undecided task can still recover from."""
    _readiness, db_path = _require_ready(root)
    conn = _connect(db_path, readonly=True)
    digests: set[str] = set()
    try:
        register_canonical_status_sql(conn)
        unreferencing = tuple(sorted(_REWORK_DELTA_UNREFERENCING_STATUSES))
        rows = conn.execute(
            f"SELECT card_json FROM tasks WHERE {CANONICAL_STATUS_SQL_FUNCTION}"
            "(status, worker_status, archived_at) NOT IN "
            f"({', '.join('?' for _ in unreferencing)})",
            unreferencing,
        )
        for row in rows:
            try:
                stack: list[Any] = [json.loads(str(row["card_json"] or "{}"))]
            except json.JSONDecodeError:
                continue
            while stack:
                node = stack.pop()
                if isinstance(node, dict):
                    for key, value in node.items():
                        if (
                            key in _REWORK_DELTA_DIGEST_KEYS
                            and isinstance(value, str)
                            and len(value) == 64
                            and all(ch in "0123456789abcdef" for ch in value)
                        ):
                            digests.add(value)
                        elif isinstance(value, (dict, list)):
                            stack.append(value)
                elif isinstance(node, list):
                    stack.extend(node)
    finally:
        conn.close()
    return digests


def reconcile_dead_processing_claim(
    root: str | Path,
    task_id: str,
    *,
    request_id: str,
    claim_epoch: int,
    terminal_evidence: Mapping[str, Any],
    actor: str,
) -> tuple[bool, str]:
    """Atomically terminalize one exact dead processing claim."""
    if not request_id or not _is_bool_safe_int(claim_epoch):
        return False, "reconcile_identity_invalid"
    _readiness, db_path = _require_ready(root)
    # Serialized on the same lease as the terminal transitions. The
    # reconciler is its own long-lived process racing live supervisors for
    # the same row, which is the cross-process shape the lease exists for.
    # The DEFERRED ``BEGIN`` below is kept exactly as it was: the lease
    # excludes other LEASED writers, while ``task_engine``'s unleased sites
    # can still invalidate this snapshot, so the BUSY/LOCKED verification
    # path stays reachable and stays the write authority.
    with _write_connection(db_path) as conn:
        try:
            # Establish a read snapshot without reserving the writer slot. The
            # card_json predicate then remains the write authority: a competing
            # authenticated update either makes the CAS miss or makes this stale
            # WAL snapshot fail with SQLITE_BUSY/SQLITE_LOCKED.
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT status, worker_status, card_json FROM tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if row is None:
                return False, "task_not_found"
            raw_card_json = row["card_json"]
            try:
                card = json.loads(str(raw_card_json or "{}"))
            except json.JSONDecodeError:
                return False, "card_json_invalid"
            if not isinstance(card, dict):
                return False, "card_json_invalid"
            prior = card.get("dead_process_reconciliation")
            if isinstance(prior, Mapping):
                if (str(prior.get("request_id") or "") == request_id
                        and prior.get("claim_epoch") == claim_epoch):
                    return True, "already_reconciled"
                return False, "reconcile_identity_mismatch"
            if canonical_status(dict(row)) != "processing" or str(row["worker_status"] or "") != "claimed":
                return False, "task_not_processing_claimed"
            # A claim whose launch failed in preflight never got an id attached
            # (NF-2026-01192); the claim epoch below is then the whole identity
            # check.  A DIFFERENT non-empty attached id is still a contradiction.
            attached_request_id = str(card.get("launch_request_id") or "")
            if attached_request_id and attached_request_id != request_id:
                return False, "request_id_mismatch"
            if card.get("claim_epoch") != claim_epoch:
                return False, "claim_epoch_mismatch"
            now = datetime.now(timezone.utc).isoformat()
            evidence = dict(terminal_evidence)
            terminal_error = evidence.get("error")
            reason = (
                terminal_error[:500]
                if isinstance(terminal_error, str) and terminal_error
                else str(evidence.get("state") or "terminal_blocked")[:500]
            )
            card["dead_process_reconciliation"] = {
                "request_id": request_id, "claim_epoch": claim_epoch,
                "reason": reason,
                "evidence": evidence, "reconciled_at": now,
            }
            card["terminal_substatus"] = "dead_process_reconciled"
            card["blocker_reason"] = card["dead_process_reconciliation"]["reason"]
            card["status"] = "blocked"
            card["worker_status"] = "blocked"
            card["claimed_by"] = ""
            card.pop("launch_request_id", None)
            try:
                cur = conn.execute(
                    "UPDATE tasks SET status='blocked', worker_status='blocked', claimed_by=NULL, "
                    "claimed_at=NULL, completed_at=?, updated_at=?, card_json=? "
                    "WHERE task_id=? AND status=? AND worker_status='claimed' AND card_json=?",
                    (
                        now, now, json.dumps(card, ensure_ascii=False, sort_keys=True),
                        task_id, str(row["status"]), raw_card_json,
                    ),
                )
            except sqlite3.OperationalError as exc:
                error_code = getattr(exc, "sqlite_errorcode", None)
                if (
                    isinstance(error_code, int)
                    and error_code & 0xFF in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
                ):
                    conn.rollback()
                    # BUSY/LOCKED can be caused by any writer invalidating this
                    # deferred transaction's WAL snapshot.  It proves a CAS
                    # conflict only when a fresh snapshot shows that this exact
                    # target's authenticated preimage drifted.
                    verify = _connect(db_path, readonly=True)
                    try:
                        current = verify.execute(
                            "SELECT status, worker_status, card_json "
                            "FROM tasks WHERE task_id=?",
                            (task_id,),
                        ).fetchone()
                    finally:
                        verify.close()
                    if (
                        current is None
                        or str(current["status"]) != str(row["status"])
                        or str(current["worker_status"]) != str(row["worker_status"])
                        or current["card_json"] != raw_card_json
                    ):
                        return False, "reconcile_write_conflict"
                raise
            if cur.rowcount != 1:
                conn.rollback()
                return False, "reconcile_write_conflict"
            conn.execute(
                "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) VALUES(?,?,?,?,?)",
                (task_id, "dead_process_reconciled", actor,
                 json.dumps(card["dead_process_reconciliation"], sort_keys=True), now),
            )
            conn.commit()
            return True, "reconciled"
        except Exception as exc:  # noqa: BLE001
            conn.rollback()
            return False, f"reconcile_write_failed:{type(exc).__name__}"


_ARCHIVE_AUDIT_EVENTS: frozenset[str] = frozenset({"archived", "superseded"})

# Buckets a *naive* reader assigns from the raw ``status``/``worker_status``
# columns while ignoring ``archived_at``.  ``canonical_status`` short-circuits
# to ``archived`` the instant ``archived_at`` is set, so it can never expose a
# row whose raw ``status`` column still says ``review``/``pending``/
# ``processing``.  Any consumer that keys off the raw column -- the pre-NF-276
# collision guard did, and so does hand-written operator SQL -- still counts
# that stale value as live work.  These sets reproduce exactly that naive view
# so the reconciliation report can measure the phantom holders a repair removes.
_NAIVE_ACTIVE_BUCKETS: frozenset[str] = frozenset({"pending", "processing", "review"})
_NON_TERMINAL_CANONICAL: frozenset[str] = frozenset(
    {"pending", "processing", "review", "blocked"}
)

DEFAULT_RECONCILIATION_WATCH_FILES: tuple[str, ...] = (
    "src/aiworkhub/core.py",
    "src/aiworkhub/server.py",
    "src/aiworkhub/worker_workspace.py",
)


def _row_card(raw_card_json: Any) -> dict[str, Any]:
    """Decode one row's ``card_json`` to a dict, tolerating corruption."""
    try:
        card = json.loads(str(raw_card_json or "{}"))
    except json.JSONDecodeError:
        return {}
    return card if isinstance(card, dict) else {}


def _raw_status_bucket(status: Any, worker_status: Any) -> str:
    """Lifecycle bucket from the raw columns, deliberately ignoring
    ``archived_at`` (unlike :func:`canonical_status`).

    A literal ``archived`` in the ``status`` column still maps to ``archived``
    here, so a row this module has reconciled drops out of the naive-active
    view; only the *unreconciled* half-archived rows -- whose column still
    reads ``review``/``pending``/``processing`` -- are counted as live.
    """
    st = str(status or "").strip().lower()
    ws = str(worker_status or "").strip().lower()
    if st in {"finished", "completed", "stale_already_done"} or ws == "done":
        return "finished"
    if st in {"archived", "superseded"} or ws == "superseded":
        return "archived" if st == "archived" else "superseded"
    if st.startswith("blocked") or ws.startswith(("blocked", "deferred")):
        return "blocked"
    if st in {"review", "ready_for_review", "codex_review", "awaiting_review"} or ws in {
        "review",
        "ready_for_review",
        "codex_review",
        "awaiting_review",
    }:
        return "review"
    if st in {"processing", "in_progress"} or ws in {"claimed", "in_progress"}:
        return "processing"
    return "pending"


def _normalize_write_path(path: Any) -> str:
    value = str(path or "").replace("\\", "/")
    return re.sub(r"^(?:\./|/)+", "", value)


def _write_path_touches(candidate: str, watched: str) -> bool:
    """True when an ``allowed_writes`` entry ``candidate`` covers ``watched``.

    Deterministic and repo-local, mirroring the collision guard: exact match or
    a directory prefix on either side.  Globs fail closed (not expanded here).
    """
    if not candidate or not watched:
        return False
    if candidate == watched:
        return True
    if any(ch in candidate for ch in "*?[]"):
        return False
    if candidate.endswith("/") and watched.startswith(candidate):
        return True
    if watched.endswith("/") and candidate.startswith(watched):
        return True
    return False


def _rework_pinned_predecessor_request_ids(conn: sqlite3.Connection) -> set[str]:
    """``request_id`` values that a still-active card pins as its rework
    predecessor.

    A rework episode carries ``card["rework_predecessor"]`` with the pinned
    predecessor's ``request_id`` and worktree.  While that active card exists
    its predecessor's worktree is owned and must never be reconciled or
    otherwise touched, even though the predecessor's own row is archived.
    """
    pinned: set[str] = set()
    register_canonical_status_sql(conn)
    # Streamed and prefiltered in SQL: only active rows' card_json ever reaches
    # Python, one row at a time (never every card at once).
    rows = conn.execute(
        f"SELECT card_json FROM tasks WHERE {CANONICAL_STATUS_SQL_FUNCTION}"
        "(status, worker_status, archived_at) IN (?, ?, ?, ?)",
        ("pending", "processing", "review", "blocked"),
    )
    for row in rows:
        card = _row_card(row["card_json"])
        predecessor = card.get("rework_predecessor")
        if isinstance(predecessor, dict):
            request_id = str(predecessor.get("request_id") or "").strip()
            if request_id:
                pinned.add(request_id)
    return pinned


def find_archive_inconsistencies(root: str | Path) -> list[dict[str, Any]]:
    """Detect rows where the two archive signals -- the ``archived_at`` stamp and
    the raw ``status`` column -- disagree.  Pure read; never mutates.

    Both directions are scanned, and every item carries a ``kind``:

    * ``half_archived`` -- ``archived_at`` is set while ``status`` is still
      non-terminal.  The archive half-applied.
    * ``half_restored`` -- ``status`` still holds an archive-written value
      (``archived``/``superseded``) while ``archived_at`` is empty.  The archive
      was half-UNDONE.  This direction was previously unscanned, which is why a
      ``restore_task`` that reversed only ``archived_at`` produced a class of
      row no repair tool could see: :func:`canonical_status` reads ``archived``
      from ``archived_at`` alone, so with that cleared the row projects as
      healthy everywhere while raw-column claim predicates match zero rows.

    ``half_restored`` is deliberately keyed on ``_ARCHIVE_WRITTEN_STATUSES`` and
    not on ``_ARCHIVE_TERMINAL_STATUSES``: the latter also contains ``finished``,
    which is the ordinary end state of a card that was never archived at all.
    Scanning for it would flag every completed card in the repository.

    Each item also carries ``has_archive_event`` -- whether the audit trail holds
    an ``archived``/``superseded`` event for the row.  That flag is the
    affirmative proof the archive actually happened: ``archive_task`` writes
    ``archived_at``, the terminal ``status`` and the archive event in one
    transaction, so a genuinely half-archived row always still bears the event.
    A row carrying ``archived_at`` with *no* such event was set by some path
    other than an archive and must be excluded from repair.  The flag does the
    same work on the inverse side, where it separates a genuinely half-restored
    archive from the ``reviewer_child_superseded`` disposal path, which writes
    ``status='superseded'`` with no ``archived_at`` and no archive event by
    design and is not drift at all.
    """
    _readiness, db_path = _require_ready(root)
    conn = _connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT task_id, status, worker_status, archived_at FROM tasks"
        ).fetchall()
        events = {
            str(event_row["task_id"])
            for event_row in conn.execute(
                "SELECT DISTINCT task_id FROM task_events "
                "WHERE event IN ('archived', 'superseded')"
            ).fetchall()
        }
    finally:
        conn.close()
    inconsistent: list[dict[str, Any]] = []
    for row in rows:
        archived_at = str(row["archived_at"] or "").strip()
        status = str(row["status"] or "").strip().lower()
        if archived_at:
            if status in _ARCHIVE_TERMINAL_STATUSES:
                continue
            kind = "half_archived"
        elif status in _ARCHIVE_WRITTEN_STATUSES:
            kind = "half_restored"
        else:
            continue
        task_id = str(row["task_id"])
        inconsistent.append(
            {
                "task_id": task_id,
                "kind": kind,
                "status": str(row["status"] or ""),
                "worker_status": str(row["worker_status"] or ""),
                "archived_at": str(row["archived_at"] or ""),
                "has_archive_event": task_id in events,
            }
        )
    return inconsistent


def archive_inconsistency_report(
    root: str | Path,
    *,
    watch_files: Sequence[str] = DEFAULT_RECONCILIATION_WATCH_FILES,
) -> dict[str, Any]:
    """Read-only operator report reconciling the two lifecycle signals.

    Lists every row whose ``archived_at`` is set while its raw ``status`` column
    is still non-terminal, with a count and per-status breakdown, so this class
    of drift can never again stay invisible until someone opens SQLite by hand.
    It also measures the three numbers a repair is meant to move -- reported the
    same way before and after so the effect is auditable:

    * ``genuinely_open_count`` -- rows with an empty ``archived_at`` and a
      non-terminal canonical status.  A correct repair leaves these untouched,
      so the number must not change.
    * ``collision_holders`` -- per watched file, how many naive-active cards
      (raw column view) claim overlapping ``allowed_writes``.  The phantom
      half-archived holders vanish once reconciled.
    * ``pinned_worktree_bytes`` -- ``card_json`` bytes of half-archived rows a
      naive-active reader would still treat as pinning a worktree.

    Pure ``SELECT``; never mutates.
    """
    _readiness, db_path = _require_ready(root)
    watched = [_normalize_write_path(name) for name in watch_files]
    conn = _connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT task_id, status, worker_status, archived_at, card_json, "
            "LENGTH(card_json) AS card_bytes FROM tasks"
        ).fetchall()
    finally:
        conn.close()
    disagree: list[dict[str, str]] = []
    by_status: dict[str, int] = {}
    genuinely_open = 0
    holders: dict[str, int] = {name: 0 for name in watched}
    pinned_worktree_bytes = 0
    for row in rows:
        archived = str(row["archived_at"] or "").strip()
        status_value = str(row["status"] or "")
        raw_bucket = _raw_status_bucket(status_value, row["worker_status"])
        naive_active = raw_bucket in _NAIVE_ACTIVE_BUCKETS
        half_archived = bool(archived) and status_value.strip().lower() not in _ARCHIVE_TERMINAL_STATUSES
        if half_archived:
            disagree.append(
                {
                    "task_id": str(row["task_id"]),
                    "status": status_value,
                    "worker_status": str(row["worker_status"] or ""),
                    "archived_at": archived,
                }
            )
            label = status_value or "(empty)"
            by_status[label] = by_status.get(label, 0) + 1
            if naive_active:
                pinned_worktree_bytes += int(row["card_bytes"] or 0)
        elif not archived and canonical_status(dict(row)) in _NON_TERMINAL_CANONICAL:
            genuinely_open += 1
        if naive_active and holders:
            writes = _row_card(row["card_json"]).get("allowed_writes") or []
            if isinstance(writes, list):
                normalized = {_normalize_write_path(path) for path in writes}
                for name in watched:
                    if any(_write_path_touches(path, name) for path in normalized):
                        holders[name] += 1
    return {
        "schema_id": "aiworkhub.archive_inconsistency_report.v1",
        "repo": str(root),
        "count": len(disagree),
        "half_archived_count": len(disagree),
        "by_status": by_status,
        "rows": disagree,
        "genuinely_open_count": genuinely_open,
        "collision_holders": holders,
        "pinned_worktree_bytes": pinned_worktree_bytes,
    }


def repair_archive_inconsistencies(
    root: str | Path,
    *,
    actor: str = "coordinator",
    dry_run: bool = False,
    is_task_live: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Explicit, logged, idempotent repair for rows left in the impossible
    ``archived_at``-set / non-terminal-``status`` state by the pre-NF-276
    two-write archive.

    Never run implicitly on import or initialization; a caller invokes it
    deliberately.  A row is reconciled only when the archive provably happened
    -- the audit trail carries an ``archived``/``superseded`` event.  Three
    classes are excluded and named rather than touched:

    * ``excluded_no_archive_event`` -- ``archived_at`` set with no archive event
      in the trail, so it was written by some non-archive path; never assumed
      archived.
    * ``excluded_live`` -- a live process is working on the row (``is_task_live``
      is the caller-supplied verified-liveness probe; the operator command wires
      the real process/mux liveness check).
    * ``excluded_rework_pinned`` -- another active card pins this row's worktree
      as its rework predecessor.

    All reconciliations run in one transaction.  Each row's terminal ``status``
    is written under a preimage ``WHERE`` guard on ``(archived_at set, prior
    status)``, so a row a concurrent writer changed underneath matches zero rows
    and is skipped (``skipped_conflict``) rather than overwritten.  After commit
    every repaired row is re-read: one that no longer reads terminal-and-archived
    is reported (``reverted``) instead of trusted.  Every repaired row gets an
    ``archive_inconsistency_repaired`` event carrying ``task_id``, old status,
    new status, ``archived_at`` and the justifying evidence.  Running a second
    time finds nothing left to reconcile and is a no-op.  ``dry_run`` classifies
    without writing.
    """
    live = is_task_live if callable(is_task_live) else (lambda _task_id: False)
    metrics_before = archive_inconsistency_report(root)
    # Only the half-archived class is repairable here; the inverse class is
    # split out so the repair's guarded UPDATE (which requires a set
    # ``archived_at``) is never handed a row it must skip as a conflict.
    scanned = find_archive_inconsistencies(root)
    detected = [item for item in scanned if item["kind"] == "half_archived"]
    half_restored = [item for item in scanned if item["kind"] == "half_restored"]

    _readiness, db_path = _require_ready(root)
    # Serialized on the same lease as the terminal transitions. This is the
    # longest-holding writer in the module -- one transaction spanning an
    # UPDATE and an event INSERT per reconciled row -- so under contention it
    # is the holder most able to push other waiters past their busy_timeout,
    # and the one that most needs other writers to take turns behind it rather
    # than race it. The lease is taken here; the transaction opens later, at
    # the first write.
    with _write_connection(db_path) as conn:
        pinned_request_ids = _rework_pinned_predecessor_request_ids(conn)
        reconcilable: list[dict[str, Any]] = []
        excluded_no_archive_event: list[str] = []
        excluded_live: list[str] = []
        excluded_rework_pinned: list[str] = []
        for item in detected:
            task_id = item["task_id"]
            if not item.get("has_archive_event"):
                excluded_no_archive_event.append(task_id)
                continue
            if live(task_id):
                excluded_live.append(task_id)
                continue
            row = conn.execute(
                "SELECT card_json FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            card = _row_card(row["card_json"]) if row is not None else {}
            request_id = str(card.get("request_id") or "").strip()
            if request_id and request_id in pinned_request_ids:
                excluded_rework_pinned.append(task_id)
                continue
            operation = str(card.get("archive_operation") or "").strip().lower()
            target = "superseded" if operation == "superseded" else "archived"
            reconcilable.append({**item, "target_status": target})

        base = {
            "detected": detected,
            "count": len(detected),
            "reconcilable": [item["task_id"] for item in reconcilable],
            "excluded_no_archive_event": excluded_no_archive_event,
            "excluded_live": excluded_live,
            "excluded_rework_pinned": excluded_rework_pinned,
            # The inverse class: observed and named, never repaired here.  A
            # half-restored row's correct ``status`` is a question about the
            # archive that was undone, which ``restore_task`` answers from the
            # recorded preimage; this repair only knows how to finish an
            # archive, so guessing here would be inventing a lifecycle state.
            "observed_half_restored": [item["task_id"] for item in half_restored],
            "metrics_before": metrics_before,
        }
        if dry_run or not reconcilable:
            conn.rollback()
            return {
                **base,
                "repaired": [],
                "verified": [],
                "reverted": [],
                "skipped_conflict": [],
                "dry_run": bool(dry_run),
                "metrics_after": metrics_before,
            }

        repaired: list[str] = []
        skipped_conflict: list[str] = []
        # Opened HERE, not at the top of the block: the classification above is
        # read-only and the ``dry_run``/nothing-to-do exits must not have held a
        # write transaction. From this point the whole repair is one
        # transaction, which is the contract this function states.
        _begin_immediate(conn)
        for item in reconcilable:
            task_id = item["task_id"]
            now = datetime.now(timezone.utc).isoformat()
            cur = conn.execute(
                "UPDATE tasks SET status=?, updated_at=? "
                "WHERE task_id=? AND COALESCE(archived_at, '') <> '' AND status=?",
                (item["target_status"], now, task_id, item["status"]),
            )
            if cur.rowcount != 1:
                skipped_conflict.append(task_id)
                continue
            conn.execute(
                "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
                "VALUES (?, 'archive_inconsistency_repaired', ?, ?, ?)",
                (
                    task_id,
                    actor,
                    json.dumps(
                        {
                            "task_id": task_id,
                            "from_status": item["status"],
                            "to_status": item["target_status"],
                            "archived_at": item["archived_at"],
                            "evidence": "archive_audit_event_present",
                        },
                        sort_keys=True,
                    ),
                    now,
                ),
            )
            repaired.append(task_id)
        conn.commit()

        verified: list[str] = []
        reverted: list[str] = []
        for task_id in repaired:
            stored = conn.execute(
                "SELECT status, archived_at FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if (
                stored is not None
                and str(stored["archived_at"] or "").strip()
                and str(stored["status"] or "").strip().lower() in _ARCHIVE_TERMINAL_STATUSES
            ):
                verified.append(task_id)
            else:
                reverted.append(task_id)

    metrics_after = archive_inconsistency_report(root)
    return {
        **base,
        "repaired": repaired,
        "verified": verified,
        "reverted": reverted,
        "skipped_conflict": skipped_conflict,
        "dry_run": False,
        "metrics_after": metrics_after,
    }


# The single boundary that guarantees every card written to a blocked or
# terminal state carries a NAMED cause. A blocked card with no reason starts
# recovery blind (measured: 20 of 52 blocked cards carried none -- 38% of
# failures), so the blocked-writers below route their reason through here
# instead of each remembering to. When a caller genuinely cannot determine the
# cause the card still records a name that says exactly that and identifies the
# writing path -- never an empty string and never a placeholder that reads as a
# real diagnosis while informing no one.
_UNDETERMINED_BLOCKER_PREFIX = "cause_undetermined"


def blocker_reason_or_named_gap(reason: Any, *, path: str, fallback: str = "") -> str:
    """Return a bounded, non-empty blocker reason for a blocked/terminal card.

    ``reason`` wins when it carries text; otherwise ``fallback`` (a caller's
    own known cause, e.g. a terminal substatus) is used. When neither is
    present the reason becomes ``cause_undetermined:<path>`` so an operator can
    tell an established diagnosis from a path that could not establish one.
    """

    text = str(reason or "").strip()
    if text:
        return text[:500]
    fallback_text = str(fallback or "").strip()
    if fallback_text:
        return fallback_text[:500]
    return f"{_UNDETERMINED_BLOCKER_PREFIX}:{path}"[:500]


def force_terminalize(
    root: str | Path,
    task_id: str,
    *,
    reason: str,
    actor: str = "manager",
    substatus: str = "force_terminalized",
) -> tuple[bool, str]:
    """The one supported manual exit: force a stuck request to a terminal
    state with a recorded reason.

    A control plane with no manual exit is one bad row away from total
    paralysis.  This moves any non-terminal request to a terminal ``blocked``
    state, records ``reason`` on the card and in an audit event, and is
    idempotent: a request that is already terminal is left untouched and
    reported as ``already_terminal`` rather than transitioned again.  A
    finalizer whose retries are exhausted must call this instead of retrying:
    exhausted means terminal, not another attempt.
    """
    _readiness, db_path = _require_ready(root)
    # Serialized on the same lease as the terminal transitions it stands in
    # for. This is the manual exit a finalizer takes when its retries are
    # exhausted -- i.e. exactly when the store is contended -- so it must not
    # be the one write that still races. ``_begin_immediate`` keeps the
    # already-terminal idempotence check and the preimage CAS that enforces it
    # inside one transaction.
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT status, worker_status, archived_at, card_json FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_not_found"
        current = canonical_status(dict(row))
        if current in {"archived", "finished", "superseded", "blocked"}:
            return True, "already_terminal"
        source_status = str(row["status"] or "")
        source_worker = str(row["worker_status"] or "")
        now = datetime.now(timezone.utc).isoformat()
        reason = blocker_reason_or_named_gap(reason, path="force_terminalize")
        try:
            card = json.loads(str(row["card_json"] or "{}"))
        except json.JSONDecodeError:
            card = {}
        if not isinstance(card, dict):
            card = {}
        card["status"] = "blocked"
        card["worker_status"] = "blocked"
        card["blocker_reason"] = reason[:200]
        card["terminal_failure"] = {
            "substatus": substatus,
            "reason": reason[:200],
            "actor": actor,
            "forced_at": now,
            "from_status": current,
        }
        try:
            cur = conn.execute(
                "UPDATE tasks SET status='blocked', worker_status='blocked', "
                "completed_at=?, updated_at=?, card_json=? "
                "WHERE task_id=? AND status=? AND worker_status=? "
                "AND COALESCE(archived_at, '')=''",
                (
                    now,
                    now,
                    json.dumps(card, ensure_ascii=False, sort_keys=True),
                    task_id,
                    source_status,
                    source_worker,
                ),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False, "force_terminalize_conflict"
            conn.execute(
                "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
                "VALUES (?, 'force_terminalized', ?, ?, ?)",
                (
                    task_id,
                    actor,
                    json.dumps(
                        {"reason": reason[:200], "substatus": substatus, "from_status": current},
                        sort_keys=True,
                    ),
                    now,
                ),
            )
            conn.commit()
        except Exception as exc:  # noqa: BLE001 -- a forced exit must never half-apply
            conn.rollback()
            return False, f"force_terminalize_failed:{type(exc).__name__}"
        stored = conn.execute(
            "SELECT status FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if stored is None or canonical_status({"status": str(stored["status"] or "")}) != "blocked":
            return False, "force_terminalize_not_persisted"
        return True, "blocked"


# The canonical callback-delivery classes an atomic terminal enqueue may write.
# Owned by ``task_fsm``; imported here rather than restated (NF-2026-00339).
_ATOMIC_CALLBACK_TRANSITIONS: frozenset[str] = task_fsm.TERMINAL_CALLBACK_CLASSES


def _enqueue_terminal_callback_row(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    provider: str,
    origin_thread_id: str,
    transition: str,
    episode_id: str,
    request_id: str,
    now: str,
) -> bool:
    """Insert one callback row without committing the caller's transaction.

    This is the *in-transaction* callback authority, and it is deliberately
    scoped to exactly that: the atomic terminal-**review** transaction, which
    persists the card, its event and its callback row or none of them.  The
    post-transition callback owed after a recorded terminal **failure** cannot
    share this path -- it runs against a transaction that has already committed
    -- and belongs to ``enqueue_terminal_callback``.  Naming both scopes here
    keeps "single authority" a true statement about each one rather than a
    claim one of them quietly contradicts.
    """

    from . import callback_store

    normalized_provider = str(provider or "").strip().lower()
    normalized_origin = str(origin_thread_id or "").strip()
    if normalized_provider and normalized_provider not in MANAGER_PROVIDERS:
        return False
    if not normalized_origin or transition not in _ATOMIC_CALLBACK_TRANSITIONS:
        return False
    # The one routing rule enqueue_callback shares: an mls- origin, or a card a
    # Manager Chat session launched, is filed as manager_chat on that session,
    # so no lane manager can claim or rebind the row first.
    normalized_provider, normalized_origin = callback_store.manager_chat_callback_route(
        conn, task_id, normalized_provider, normalized_origin
    )
    cur = conn.execute(
        """
        INSERT INTO callback_outbox(
          task_id, provider, origin_thread_id, transition, episode_id, event_id,
          request_id, state, created_at, updated_at
        )
        SELECT ?, ?, ?, ?, ?, '', ?, 'pending', ?, ?
         WHERE NOT EXISTS (
           SELECT 1 FROM callback_outbox
            WHERE task_id=? AND provider=? AND origin_thread_id=? AND episode_id=?
         )
        """,
        (
            task_id,
            normalized_provider,
            normalized_origin,
            transition,
            episode_id,
            request_id,
            now,
            now,
            task_id,
            normalized_provider,
            normalized_origin,
            episode_id,
        ),
    )
    if cur.rowcount != 1:
        return False
    conn.execute(
        "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
        "VALUES (?, 'callback_enqueued', '', ?, ?)",
        (
            task_id,
            json.dumps(
                {
                    "transition": transition,
                    "episode_id": episode_id,
                    "provider": normalized_provider,
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            now,
        ),
    )
    return True


def _deterministic_verification_for_evidence(
    substatus: str,
    evidence_payload: Mapping[str, Any],
    *,
    claim_epoch: int,
    card: Mapping[str, Any] | None,
) -> Any:
    """Evaluate deterministic verification from one terminal evidence payload.

    ``evidence_payload["required_outputs"]`` is the mandatory-changed-output
    validation result (see ``task_templates.expand_template``'s
    ``mandatory_changed_outputs`` and ``process_launcher.validate_required_outputs``),
    never the full authorized production/test write scope -- an
    authorized-but-untouched path must never appear here.
    """
    # NF-2026-01392: the card's declared validation contract bounds a pass, so
    # required-output records alone never read as a measured pass.
    declared = (card or {}).get("validation")
    return task_fsm.deterministic_verification(
        substatus,
        evidence_payload.get("validation"),
        evidence_payload.get("required_outputs"),
        claim_epoch=claim_epoch,
        declared_validation_count=len(declared) if isinstance(declared, list) else 0,
    )


def _load_terminal_review_dependencies() -> None:
    """Import the terminal-review helper module BEFORE the write lease is taken.

    NF-2026-02609: the first call in a fresh process imported it inside the
    lease, so under host saturation the module load was part of the write hold
    that every queued sibling waited on. Idempotent: a loaded module is a
    ``sys.modules`` lookup.
    """

    from . import task_store_compaction  # noqa: F401 -- cycle-safe local import


def _mark_terminal_review_transaction(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    runner: str,
    substatus: str,
    evidence: Mapping[str, Any] | None,
    callback_transition: str = "",
    callback_provider: str = "",
    callback_request_id: str = "",
) -> tuple[bool, str, bool]:
    # Imported before the write transaction (local import: cycle-safe), so a
    # first-call module load never runs under the write lock.
    from . import task_store_compaction

    try:
        # Explicit write transaction. The legacy sqlite3 default would open an
        # implicit DEFERRED transaction at the first DML instead, leaving the
        # boundary of this multi-statement write (card UPDATE + task_events
        # INSERT + callback outbox row) implicit and dependent on driver
        # behaviour. BEGIN IMMEDIATE states it, and is safe here only because
        # the caller already holds the cross-process write lease: taken alone
        # it would widen the write-lock hold to cover the card json.loads /
        # hashing / json.dumps below and make contention worse, not better
        # (measured: 12 processes x ~120ms hold, 5/72 -> 0/72 failures come
        # from the lease, not from this statement).
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT runner, status, worker_status, archived_at, claimed_by, card_json, "
            "origin_thread_id "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_not_found", False
        if str(row["runner"] or "") != runner:
            return False, "runner_mismatch", False
        now = datetime.now(timezone.utc).isoformat()
        current_status = canonical_status(dict(row))
        if current_status == "review":
            # NF-2026-02735: a second finalizer pass for the same request
            # (supervisor vs. reconcile_pending_finalization) repeats the write
            # the card already holds. Succeed without touching the card, the
            # event log or the callback outbox; any other review write falls
            # through to the unchanged illegal-transition refusal below.
            try:
                held = json.loads(str(row["card_json"] or "{}"))
            except json.JSONDecodeError:
                held = {}
            held = held if isinstance(held, dict) else {}
            try:
                held_epoch = max(0, int(held.get("claim_epoch") or 0))
            except (TypeError, ValueError):
                held_epoch = -1
            if task_fsm.is_idempotent_terminal_review_repeat(
                current_status,
                held.get("terminal_review"),
                substatus=substatus,
                request_id=str((evidence or {}).get("request_id") or ""),
                claim_epoch=held_epoch,
                runner=runner,
            ):
                conn.rollback()
                return True, "review", False
        legal, fsm_reason = task_fsm.check_terminal_review_transition(current_status, substatus)
        if not legal:
            conn.execute(
                "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
                "VALUES (?, 'illegal_transition_rejected', ?, ?, ?)",
                (
                    task_id,
                    runner,
                    json.dumps(
                        {
                            "attempted_substatus": substatus[:120],
                            "current_status": current_status,
                            "reason": fsm_reason,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    now,
                ),
            )
            conn.commit()
            return False, fsm_reason, False
        try:
            card = json.loads(str(row["card_json"] or "{}"))
        except json.JSONDecodeError:
            card = {}
        if not isinstance(card, dict):
            card = {}
        evidence_payload = dict(evidence or {})
        try:
            claim_epoch = max(0, int(card.get("claim_epoch") or 0))
        except (TypeError, ValueError):
            claim_epoch = 0
        deterministic_verification = _deterministic_verification_for_evidence(
            substatus, evidence_payload, claim_epoch=claim_epoch, card=card
        )
        terminal = {
            "substatus": substatus[:120],
            "evidence": evidence_payload,
            "deterministic_verification": deterministic_verification,
            # NF-2026-00621: what the recorded evidence actually supports about
            # this claim, hoisted to the top level so the mechanical/genuine
            # split is one indexed field away instead of a nested dig through
            # every payload. "contradicted" means the declared validations ran
            # and none failed; "unmeasured" means nothing was measured at all.
            # The substatus itself is deliberately NOT rewritten: it is
            # load-bearing for rework recovery (the live-claim set and the
            # retained-predecessor match both key on "validation_failed"), so
            # correcting the verdict must not silently drop a card out of the
            # recoverable population.
            "evidence_support": str(
                deterministic_verification.get("evidence_support")
                or task_fsm.EVIDENCE_SUPPORT_NOT_APPLICABLE
            ),
            "recorded_at": now,
            "runner": runner,
            "claim_epoch": claim_epoch,
            # NF-2026-00548: the identical-relaunch guard compares the card as
            # it stood at a failed terminal review (validation_failed is the
            # measured empty-relaunch class) against the card at the next
            # launch; the guard ignores non-failure substatuses.
            "request_id": str(
                evidence_payload.get("request_id")
                or card.get("launch_request_id")
                or ""
            ),
            "adapter_id": str(evidence_payload.get("adapter_id") or ""),
            "error_hash": bounded_error_hash(evidence_payload.get("error")),
            "card_content_sha256": card_content_identity(card),
            "review_feedback_identity": review_feedback_identity(card),
        }
        card["terminal_review"] = terminal
        card["terminal_substatus"] = terminal["substatus"]
        card["deterministic_verification"] = deterministic_verification
        card["review_requested_by"] = runner
        conn.execute(
            "UPDATE tasks SET status='review', worker_status='review', claimed_by=?, "
            "completed_at=COALESCE(NULLIF(completed_at, ''), ?), updated_at=?, card_json=? "
            "WHERE task_id=?",
            (runner, now, now, json.dumps(card, ensure_ascii=False, sort_keys=True), task_id),
        )
        # NF-2026-02106: the event row duplicates the card, so its bulky
        # evidence blocks are stored as identities; the card keeps them full.
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'terminal_review', ?, ?, ?)",
            (
                task_id,
                runner,
                json.dumps(
                    task_store_compaction.bound_event_payload("terminal_review", terminal),
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now,
            ),
        )
        callback_enqueued = _enqueue_terminal_callback_row(
            conn,
            task_id=task_id,
            provider=callback_provider,
            origin_thread_id=str(
                row["origin_thread_id"] or card.get("origin_thread_id") or ""
            ),
            transition=callback_transition,
            episode_id=str(claim_epoch),
            request_id=callback_request_id,
            now=now,
        )
        conn.commit()
        return True, "review", callback_enqueued
    except Exception:
        conn.rollback()
        raise


def mark_terminal_review(
    root: str | Path,
    task_id: str,
    *,
    runner: str,
    substatus: str,
    evidence: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Route a terminal outcome to review without a callback route."""

    _readiness, db_path = _require_ready(root)
    _load_terminal_review_dependencies()
    with _write_connection(db_path) as conn:
        ok, state, _callback_enqueued = _mark_terminal_review_transaction(
            conn,
            task_id,
            runner=runner,
            substatus=substatus,
            evidence=evidence,
        )
        return ok, state


def mark_terminal_review_with_callback(
    root: str | Path,
    task_id: str,
    *,
    runner: str,
    substatus: str,
    evidence: Mapping[str, Any] | None = None,
    callback_transition: str,
    callback_provider: str,
    callback_request_id: str = "",
) -> tuple[bool, str, bool]:
    """Atomically persist terminal review state, event and callback outbox row.

    This is the measured hot spot of the canonical lock class: 452 of the 549
    recorded runtime lock events (82%) are ``review_transition_failed:database
    is locked`` raised out of this call and surfaced by
    ``task_engine.mark_terminal_review`` to ``process_launcher``.  The write is
    serialized on ``db_writer.write_lease`` so competing supervisor PROCESSES
    take turns instead of racing SQLite's busy timeout; see
    ``_write_connection`` for why the lease is taken before the connection.
    """

    _readiness, db_path = _require_ready(root)
    _load_terminal_review_dependencies()
    with _write_connection(db_path) as conn:
        return _mark_terminal_review_transaction(
            conn,
            task_id,
            runner=runner,
            substatus=substatus,
            evidence=evidence,
            callback_transition=callback_transition,
            callback_provider=callback_provider,
            callback_request_id=callback_request_id,
        )


def manager_ready_marker(card: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return a strictly bound manager-ready marker from one task card."""

    receipt = card.get("manager_ready_receipt")
    aggregate = receipt.get("manager_ready") if isinstance(receipt, Mapping) else None
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    request_identity = (
        evidence.get("request_identity") if isinstance(evidence, Mapping) else None
    )
    if not isinstance(aggregate, Mapping) or not isinstance(request_identity, Mapping):
        return None
    try:
        claim_epoch = str(int(card.get("claim_epoch") or 0))
    except (TypeError, ValueError):
        return None
    if (
        aggregate.get("schema_id") != review_lifecycle.MANAGER_READY_SCHEMA_ID
        or aggregate.get("target_task_id") != card.get("task_id")
        or aggregate.get("target_request_id")
        != request_identity.get("request_id")
        or str(aggregate.get("claim_epoch")) != claim_epoch
        or not isinstance(aggregate.get("reviews"), list)
    ):
        return None
    return dict(receipt)


def _prior_receipt_episode(receipt: object) -> tuple[str, str] | None:
    """Return the ``(request_id, claim_epoch)`` a stored receipt is bound to."""

    aggregate = receipt.get("manager_ready") if isinstance(receipt, Mapping) else None
    if not isinstance(aggregate, Mapping):
        return None
    request_id = str(aggregate.get("target_request_id") or "")
    claim_epoch = str(aggregate.get("claim_epoch") or "")
    if not request_id or not claim_epoch:
        return None
    return request_id, claim_epoch


def _receipt_canonical_json(receipt: object) -> str | None:
    """Return the canonical serialization used for receipt equality checks."""

    try:
        return json.dumps(
            receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
    except (TypeError, ValueError):
        return None


def _stored_receipt_is_authenticated(
    db_path: str | Path,
    task_id: str,
    receipt: object,
    prior_episode: tuple[str, str],
) -> bool:
    """True only when a stored receipt re-authenticates through review_lifecycle.

    A card-stored marker is not trusted on its own: comparing the card's stored
    SHA against the same card-stored payload is circular.  Re-reading the exact
    old episode through ``review_lifecycle`` re-verifies every chain row and
    action digest, so the stored bytes must equal that independently
    authenticated manager-ready receipt before a stale marker may be replaced.
    """

    prior_request_id, prior_claim_epoch = prior_episode
    try:
        authenticated = review_lifecycle.manager_ready_receipt_for_target(
            db_path,
            target_task_id=task_id,
            target_request_id=prior_request_id,
            claim_epoch=prior_claim_epoch,
        )
    except review_lifecycle.ReviewLifecycleError:
        return False
    if authenticated is None:
        return False
    return _receipt_canonical_json(receipt) == _receipt_canonical_json(authenticated)


def _authenticated_prior_receipt_json(
    db_path: Path,
    task_id: str,
    receipt: Mapping[str, Any],
    current_episode: tuple[str, str],
) -> str | None:
    """Canonical bytes of the card's stored receipt when it may be replaced.

    Runs on a read-only connection, outside the write lease.  ``None`` means no
    stored receipt is replaceable: absent, already current, malformed, bound to
    the current episode, or not authenticated.  The caller treats any distinct
    receipt it then finds inside its transaction as a conflict.
    """

    conn = _connect(db_path, readonly=True)
    try:
        row = conn.execute(
            "SELECT card_json FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    try:
        card = json.loads(str(row["card_json"] or "{}"))
    except json.JSONDecodeError:
        return None
    existing = card.get("manager_ready_receipt") if isinstance(card, dict) else None
    if existing == receipt:
        return None
    prior_episode = _prior_receipt_episode(existing)
    if (
        prior_episode is None
        or prior_episode == current_episode
        or not _stored_receipt_is_authenticated(
            db_path, task_id, existing, prior_episode
        )
    ):
        return None
    return _receipt_canonical_json(existing)


def _stamp_manager_ready_at(
    card: dict[str, Any], *, request_id: str, claim_epoch: str | int, now: str
) -> bool:
    """Write ``manager_ready_at`` once per (request, claim) episode; False when already set.

    The single writer of the stamp (NF-2026-01127): the review aggregate's first
    observation stamps it whatever lane settles the chain, and a later manager wake
    of the same episode keeps that instant. A new episode replaces a stale stamp.
    """

    episode = {"request_id": str(request_id), "claim_epoch": str(claim_epoch)}
    if card.get("manager_ready_at") and card.get("manager_ready_episode") == episode:
        return False
    card["manager_ready_at"] = now
    card["manager_ready_episode"] = episode
    return True


def record_manager_ready_at(
    root: str | Path,
    *,
    task_id: str,
    request_id: str,
    claim_epoch: str | int,
) -> tuple[bool, str]:
    """Stamp the instant a completed review aggregate makes the target manager-ready.

    Called for every completed chain before any lane decides it, so the auto-accept
    lane, a manager accept, a continue_capped successor and a retry_terminal card all
    carry the stamp (NF-2026-01127). Only the card fields change: no event, no
    callback. The card must still be bound to ``request_id``/``claim_epoch``, as the
    review-ready target or as the accepted request; a stale chain is refused by name.
    """

    _readiness, db_path = _require_ready(root)
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT card_json FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        if row is None:
            conn.rollback()
            return False, "task_not_found"
        try:
            card = json.loads(str(row["card_json"] or "{}"))
        except json.JSONDecodeError:
            card = None
        if not isinstance(card, dict):
            conn.rollback()
            return False, "card_malformed"
        terminal = card.get("terminal_review")
        evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
        identity = evidence.get("request_identity") if isinstance(evidence, Mapping) else None
        bound = {
            str(card.get("accepted_request_id") or ""),
            str(identity.get("request_id") or "") if isinstance(identity, Mapping) else "",
        }
        if (
            not request_id
            or str(request_id) not in bound
            or str(card.get("claim_epoch") or "") != str(claim_epoch)
        ):
            conn.rollback()
            return False, "manager_ready_target_identity_mismatch"
        now = datetime.now(timezone.utc).isoformat()
        if not _stamp_manager_ready_at(
            card, request_id=request_id, claim_epoch=claim_epoch, now=now
        ):
            conn.rollback()
            return True, "already_recorded"
        conn.execute(
            "UPDATE tasks SET card_json=? WHERE task_id=?",
            (json.dumps(card, ensure_ascii=False, sort_keys=True), task_id),
        )
        conn.commit()
        return True, "recorded"


def publish_manager_ready(
    root: str | Path,
    *,
    task_id: str,
    request_id: str,
    claim_epoch: str | int,
) -> tuple[bool, str, bool]:
    """Persist the authenticated review aggregate and enqueue its sole callback.

    The review action is completed before this function is called.  Re-reading
    it through ``review_lifecycle`` authenticates the whole chain, so neither a
    caller payload nor an uncommitted orchestrator effect can mint manager-ready
    state.  Card marker, event, and callback row commit in one transaction.
    A stored receipt bound to an older request/claim episode is stale rework
    history: once the checks below bind the card to the current episode, that
    stale receipt is replaced inside this same transaction, while a distinct
    receipt bound to the current episode remains a fail-closed conflict.

    Every ``review_lifecycle`` read happens before the write lease is taken
    (NF-2026-02849).  The transaction only re-checks that the stored receipt is
    still byte-identical to the one authenticated; one that changed in between
    is a conflict, never re-authenticated under the lease.
    """

    _readiness, db_path = _require_ready(root)
    receipt = review_lifecycle.manager_ready_receipt_for_target(
        db_path,
        target_task_id=task_id,
        target_request_id=request_id,
        claim_epoch=claim_epoch,
    )
    if receipt is None:
        raise TaskStoreError("manager_ready_receipt_missing")
    aggregate = receipt["manager_ready"]
    receipt_sha256 = hashlib.sha256(
        json.dumps(
            receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")
    ).hexdigest()
    prior_receipt_json = _authenticated_prior_receipt_json(
        db_path, task_id, receipt, (request_id, str(claim_epoch))
    )
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT status, worker_status, card_json, origin_thread_id "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            conn.rollback()
            return False, "task_not_found", False
        try:
            card = json.loads(str(row["card_json"] or "{}"))
        except json.JSONDecodeError:
            card = {}
        if not isinstance(card, dict):
            card = {}
        existing = card.get("manager_ready_receipt")
        if existing == receipt:
            conn.rollback()
            return True, canonical_status(dict(row)), False
        terminal = card.get("terminal_review")
        evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
        request_identity = (
            evidence.get("request_identity") if isinstance(evidence, Mapping) else None
        )
        if (
            canonical_status(dict(row)) != "review"
            or str(card.get("terminal_substatus") or "") != "review_ready"
            or not isinstance(request_identity, Mapping)
            or str(request_identity.get("request_id") or "") != request_id
            or str(card.get("claim_epoch") or "") != str(claim_epoch)
        ):
            conn.rollback()
            return False, "manager_ready_target_identity_mismatch", False
        if existing not in (None, {}) and (
            prior_receipt_json is None
            or _receipt_canonical_json(existing) != prior_receipt_json
        ):
            conn.rollback()
            return False, "manager_ready_receipt_conflict", False
        now = datetime.now(timezone.utc).isoformat()
        card["manager_ready_receipt"] = receipt
        card["manager_ready_receipt_sha256"] = receipt_sha256
        _stamp_manager_ready_at(card, request_id=request_id, claim_epoch=claim_epoch, now=now)
        conn.execute(
            "UPDATE tasks SET updated_at=?, card_json=? WHERE task_id=?",
            (now, json.dumps(card, ensure_ascii=False, sort_keys=True), task_id),
        )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'manager_ready', 'system', ?, ?)",
            (
                task_id,
                json.dumps(
                    {
                        "request_id": request_id,
                        "claim_epoch": str(claim_epoch),
                        "chain_id": aggregate["chain_id"],
                        "receipt_sha256": receipt_sha256,
                        "lenses": aggregate["lenses"],
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now,
            ),
        )
        callback_enqueued = _enqueue_terminal_callback_row(
            conn,
            task_id=task_id,
            provider=str(card.get("coordinator_provider") or ""),
            origin_thread_id=str(
                row["origin_thread_id"] or card.get("origin_thread_id") or ""
            ),
            transition="review_ready",
            episode_id=str(claim_epoch),
            request_id=request_id,
            now=now,
        )
        if not callback_enqueued:
            # A premature review_ready row of this episode (seeded before the
            # deferral existed, or after its grace window) already delivered
            # and blocks the insert above. Re-arm the delivered rows so the
            # manager-ready wake is still announced (NF-2026-01220). The row
            # is bound to the target request the aggregate was authenticated
            # for (NF-2026-02858): a premature row may carry no request id, and
            # the member would then never read as review_complete.
            rearmed = conn.execute(
                "UPDATE callback_outbox SET state='pending', batch_id='', lease_id='', "
                "lease_expires_at='', attempts=0, last_error='', request_id=?, "
                "updated_at=? "
                "WHERE task_id=? AND episode_id=? AND transition='review_ready' "
                "AND state='delivered' AND COALESCE(request_id,'') IN ('', ?)",
                (request_id, now, task_id, str(claim_epoch), request_id),
            ).rowcount
            if rearmed:
                conn.execute(
                    "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
                    "VALUES (?, 'callback_rearmed', 'system', ?, ?)",
                    (
                        task_id,
                        json.dumps(
                            {
                                "transition": "review_ready",
                                "episode_id": str(claim_epoch),
                                "rows": rearmed,
                            },
                            sort_keys=True,
                        ),
                        now,
                    ),
                )
                callback_enqueued = True
        conn.commit()
        return True, "review", callback_enqueued


def mark_review_workspace_missing(
    root: str | Path,
    task_id: str,
    *,
    runner: str,
    request_id: str,
    reason: str,
) -> tuple[bool, str]:
    """Invalidate one exact review whose retained workspace is unavailable.

    Review evidence remains in the immutable task-event history, while the
    actionable card moves out of ``review`` and releases its claim.  The
    compare-and-swap identity checks prevent a stale reconciler from blocking
    a newer review episode.
    """

    _readiness, db_path = _require_ready(root)
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT runner, status, worker_status, claimed_by, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_not_found"
        if str(row["runner"] or "") != runner:
            return False, "runner_mismatch"
        if canonical_status(dict(row)) != "review" or str(row["worker_status"] or "") != "review":
            return False, f"not_review:current={canonical_status(dict(row))}"
        raw_card_json = str(row["card_json"] or "{}")
        try:
            card = json.loads(raw_card_json)
        except json.JSONDecodeError:
            return False, "review_card_invalid"
        if not isinstance(card, dict):
            return False, "review_card_invalid"
        terminal = card.get("terminal_review")
        evidence = terminal.get("evidence") if isinstance(terminal, dict) else None
        identity = evidence.get("request_identity") if isinstance(evidence, dict) else None
        if not isinstance(identity, dict) or str(identity.get("request_id") or "") != request_id:
            return False, "review_request_identity_mismatch"

        now = datetime.now(timezone.utc).isoformat()
        bounded_reason = blocker_reason_or_named_gap(
            reason, path="mark_review_workspace_missing",
            fallback="retained_workspace_unavailable",
        )
        card.update(
            status="blocked",
            worker_status="finalize_failed",
            terminal_substatus="finalize_failed",
            blocker_reason=bounded_reason,
            workspace_retention_failure={
                "request_id": request_id[:120],
                "reason": bounded_reason,
                "detected_at": now,
            },
        )
        cur = conn.execute(
            "UPDATE tasks SET status='blocked', worker_status='finalize_failed', "
            "claimed_by=NULL, completed_at=COALESCE(NULLIF(completed_at, ''), ?), "
            "updated_at=?, card_json=? "
            "WHERE task_id=? AND status='review' AND worker_status='review' "
            "AND runner=? AND card_json=?",
            (
                now,
                now,
                json.dumps(persistable_card_payload(card), ensure_ascii=False, sort_keys=True),
                task_id,
                runner,
                raw_card_json,
            ),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False, "review_workspace_transition_conflict"
        event = {
            "request_id": request_id[:120],
            "reason": bounded_reason,
            "transition": "review->blocked",
            "worker_status": "finalize_failed",
            "recorded_at": now,
        }
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'review_workspace_missing', ?, ?, ?)",
            (
                task_id,
                runner,
                json.dumps(event, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        conn.commit()
        return True, "blocked"


def mark_launch_failed(
    root: str | Path,
    task_id: str,
    *,
    runner: str,
    reason: str = "",
    request_id: str = "",
) -> tuple[bool, str]:
    """Record a failed launch without fabricating worker review evidence.

    A launch failure is an operational blocker, not a completed worker result.
    The transition therefore ends at ``blocked/launch_failed`` and is guarded
    by the exact launch request attached to the claim.  The compare-and-swap
    update prevents a losing concurrent launcher from blocking the request
    that actually acquired the card.
    """
    _readiness, db_path = _require_ready(root)
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT runner, status, worker_status, claimed_by, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_not_found"
        if str(row["runner"] or "") != runner:
            return False, "runner_mismatch"
        if canonical_status(dict(row)) != "processing":
            return False, f"not_processing:current={canonical_status(dict(row))}"
        if str(row["worker_status"] or "") != "claimed":
            return False, f"not_claimed:current={row['worker_status']}"
        if str(row["claimed_by"] or "") != runner:
            return False, "claim_owner_mismatch"
        raw_card_json = str(row["card_json"] or "{}")
        try:
            card = json.loads(raw_card_json)
        except json.JSONDecodeError:
            card = {}
        if not isinstance(card, dict):
            card = {}
        attached_request_id = str(card.get("launch_request_id") or "")
        if request_id:
            if attached_request_id and attached_request_id != request_id:
                return False, "launch_request_mismatch"
        elif attached_request_id:
            return False, "launch_request_id_required"

        now = datetime.now(timezone.utc).isoformat()
        bounded_reason = blocker_reason_or_named_gap(reason, path="mark_launch_failed")
        card.update(
            status="blocked",
            worker_status="launch_failed",
            terminal_substatus="launch_failed",
            launch_failed=True,
            launch_error=bounded_reason,
            blocker_reason=bounded_reason,
            blocked_at=now,
            blocked_by=runner,
        )
        if request_id and not attached_request_id:
            # NF-2026-01192.  A launch rejected in preflight dies BEFORE the
            # claim carries its request id, so this compare-and-swap is the last
            # point at which the dead episode can still be linked to the request
            # that died.  Without the linkage the blocked card is unrecoverable:
            # retry-terminal and the dead-claim reconciler both authenticate a
            # recovery against exactly this field.
            card["launch_request_id"] = request_id
        cur = conn.execute(
            "UPDATE tasks SET status='blocked', worker_status='launch_failed', "
            "completed_at=?, updated_at=?, card_json=? "
            "WHERE task_id=? AND status='processing' AND worker_status='claimed' "
            "AND claimed_by=? AND card_json=?",
            (
                now,
                now,
                json.dumps(card, ensure_ascii=False, sort_keys=True),
                task_id,
                runner,
                raw_card_json,
            ),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False, "launch_failure_transition_conflict"
        event = {
            "reason": bounded_reason,
            "request_id": request_id[:120],
            "transition": "processing->blocked",
            "worker_status": "launch_failed",
            "recorded_at": now,
            "runner": runner,
        }
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'launch_failed', ?, ?, ?)",
            (
                task_id,
                runner,
                json.dumps(event, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        conn.commit()
        return True, "blocked"


# R4/NF-2026-00646.  A transient provider failure must not consume a card.
#
# THE BUDGET IS THE WHOLE SAFETY ARGUMENT.  ``terminal_failure_classification``
# only ever names ``transient`` from a provider-asserted status or an already
# named recoverable refusal kind, but no evidence rule is perfect and the cost
# of being wrong here is a card re-run against a failure that will not clear.
# Three attempts bounds that cost absolutely: after the third the caller falls
# back to the ordinary terminal path and the card is blocked exactly as it is
# today, carrying its measured attempt history.
TRANSIENT_RETRY_BUDGET = 3

# Doubling, from thirty seconds.  A provider reporting 429/503 recovers on the
# order of seconds to minutes; the ceiling matters more than the curve, and the
# budget already caps the total wait at four minutes.
TRANSIENT_RETRY_BASE_SECONDS = 30


def transient_retry_not_before(attempts: int, *, now: datetime | None = None) -> str:
    """ISO instant before which a transiently-failed card must not be re-claimed."""
    exponent = max(0, min(int(attempts), TRANSIENT_RETRY_BUDGET))
    delay = TRANSIENT_RETRY_BASE_SECONDS * (2 ** exponent)
    base = now or datetime.now(timezone.utc)
    return (base + timedelta(seconds=delay)).isoformat()


# NF-2026-02499.  A RECOVERABLE provider refusal (a weekly usage limit, a
# session limit, a 429 that reports its window) is not a failed attempt: the
# provider has said when it will serve again.  Measured: four cards spent the
# three-attempt budget inside ~7 minutes against a limit that reset ~16.5 h
# later, then sat blocked until a manager requeued each one by hand.  A quota
# wait therefore parks the card until the reported reset (plus a small,
# deterministic per-card jitter so the parked cards do not all relaunch in the
# same second), spends none of the count budget, and is bounded by TIME.
#
# THE ONE BOUNDING RULE: a run of consecutive quota waits on one card may not
# resume later than ``QUOTA_WAIT_MAX_TOTAL_SECONDS`` (8 days: a weekly limit
# plus a day of slack) after the first of them parked it.  A wait that would
# cross that line is refused with ``quota_wait_window_exhausted`` and the
# caller's ordinary terminal path blocks the card exactly as before.  With no
# reported window the backoff doubles from 60 s to an hourly ceiling, so the
# same 8-day line bounds that case too.
QUOTA_WAIT_KIND = "quota_wait"
QUOTA_WAIT_JITTER_MAX_SECONDS = 120
QUOTA_WAIT_BACKOFF_BASE_SECONDS = 60
QUOTA_WAIT_BACKOFF_CAP_SECONDS = 3600
QUOTA_WAIT_MAX_TOTAL_SECONDS = 8 * 24 * 3600
# NF-2026-02996: a single 429 parked the claude_cli lane until a reset days
# ahead although the CLI still worked.  A reported window is therefore never
# trusted on the first refusal: the park is capped at QUOTA_FIRST_PARK_MAX_S and
# the card's own relaunch is the probe.  Each further quota refusal while that
# window is still ahead doubles the cap (``probe_level``) up to the reported
# reset; a successful launch on the lane releases its parked cards at once
# (``release_quota_lane``).  No-window backoff is unchanged.
QUOTA_FIRST_PARK_MAX_S = 15 * 60
QUOTA_PROBE_LEVEL_MAX = 16
# A quota wait spends no count budget, so its predecessor carry is derived as
# if inside any budget; the card's own ``transient_retry_attempts`` is untouched.
QUOTA_WAIT_CARRY_BUDGET = 1 << 30
# Cards one provider parks with NO reported window belong to one quota event
# while each arrives within this long of the previous one.  Cards parked on the
# same reported reset window belong to one event until that window passes.
QUOTA_EVENT_COALESCE_SECONDS = 300
QUOTA_EVENT_MAX_TASK_IDS = 200
QUOTA_EVENT_RETAINED_ROWS = 500
PROVIDER_QUOTA_GAUGE_SCHEMA_ID = "aiworkhub.provider_quota_gauge.v1"
QUOTA_GAUGE_MAX_PROVIDERS = 50
QUOTA_GAUGE_MAX_PARKED_ROWS = 2000
MAX_QUOTA_PROVIDER_CHARS = 80

# One row per quota EVENT (provider + reset window), not per card: the first
# card parked on a window inserts it with ``callback_state='pending'`` -- the
# single manager notice for the event -- and every later card parked on the
# same window only appends its task id, never re-arming the notice.  The
# terminal callback outbox is not used: it is keyed per task and accepts
# terminal transitions only, and an auto-resuming card owes the manager nothing
# until it reaches review or fails.  ``callback_store`` delivers the notice:
# its watch peek reports a pending event and the manager callback wait claims
# it, flipping ``pending`` -> ``delivered`` in one transaction (exactly once).
PROVIDER_QUOTA_EVENTS_TABLE = "provider_quota_events"
QUOTA_EVENT_CALLBACK_PENDING = "pending"
QUOTA_EVENT_CALLBACK_DELIVERED = "delivered"
_PROVIDER_QUOTA_EVENTS_DDL: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS provider_quota_events ("
    " event_id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " provider TEXT NOT NULL,"
    " window_key TEXT NOT NULL,"
    " refusal_kind TEXT NOT NULL,"
    " reset_at TEXT NOT NULL,"
    " opened_at TEXT NOT NULL,"
    " last_refusal_at TEXT NOT NULL,"
    " closes_at TEXT NOT NULL,"
    " task_ids_json TEXT NOT NULL,"
    " parked_total INTEGER NOT NULL,"
    " callback_state TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_provider_quota_events_window"
    " ON provider_quota_events(provider, window_key, closes_at)",
)


def quota_wait_refusal_kind(refusal_kind: object) -> str:
    """The refusal kind when a quota wait applies to it, else ``""``.

    The recoverable set is owned by ``runtime_adapters`` and imported, never
    restated.  A non-recoverable refusal (credential_rejected,
    balance_exhausted) or an absent kind keeps the count-budgeted path.
    """
    kind = str(refusal_kind or "").strip().lower()
    if not kind:
        return ""
    from . import runtime_adapters

    return kind if kind in runtime_adapters._RECOVERABLE_REFUSALS else ""


def quota_wait_backoff_seconds(no_window_waits: int) -> int:
    """60, 120, 240 ... capped at 3600 s for the n-th consecutive no-window wait."""
    exponent = max(0, min(int(no_window_waits), 16))
    return min(
        QUOTA_WAIT_BACKOFF_BASE_SECONDS * (2 ** exponent),
        QUOTA_WAIT_BACKOFF_CAP_SECONDS,
    )


def _utc_instant(value: object) -> datetime | None:
    """An aware UTC instant from an ISO string (``Z`` accepted), or ``None``."""
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        if text[-1:] in {"Z", "z"}:
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _bounded_retry_after(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        seconds = int(value)
    except (OverflowError, ValueError):
        return None
    if seconds < 0 or seconds > QUOTA_WAIT_MAX_TOTAL_SECONDS:
        return None
    return seconds


def _quota_wait_jitter_seconds(task_id: str, window: datetime) -> int:
    """Deterministic 0..QUOTA_WAIT_JITTER_MAX_SECONDS spread per card and window."""
    digest = hashlib.sha256(
        f"{task_id}|{window.isoformat()}".encode("utf-8")
    ).hexdigest()
    return int(digest[:8], 16) % (QUOTA_WAIT_JITTER_MAX_SECONDS + 1)


def _quota_wait_plan(
    card: Mapping[str, Any],
    *,
    task_id: str,
    refusal_kind: str,
    reset_at: object,
    retry_after_seconds: object,
    provider: str,
    now: datetime,
) -> dict[str, Any] | None:
    """When a quota-refused card resumes, or ``None`` past the time bound."""
    prior_raw = card.get("transient_retry")
    prior: Mapping[str, Any] = (
        prior_raw
        if isinstance(prior_raw, Mapping) and prior_raw.get("kind") == QUOTA_WAIT_KIND
        else {}
    )
    started = _utc_instant(prior.get("quota_wait_started_at")) or now
    if started > now:
        started = now
    try:
        no_window_waits = max(0, int(prior.get("no_window_waits") or 0))
    except (TypeError, ValueError):
        no_window_waits = 0
    try:
        quota_waits = max(0, int(prior.get("quota_waits") or 0))
    except (TypeError, ValueError):
        quota_waits = 0
    reported_reset = _utc_instant(reset_at)
    retry_after = _bounded_retry_after(retry_after_seconds)
    # A reported window that is already over (a stale or mis-parsed reset, or
    # retry-after 0) says nothing about when the provider serves again; taking
    # it at face value would relaunch every few seconds for eight days, so it
    # falls back to the bounded no-window backoff instead.
    window: datetime | None
    if reported_reset is not None and reported_reset > now:
        window, window_source = reported_reset, "reset_at"
    elif retry_after is not None and retry_after > 0:
        window, window_source = now + timedelta(seconds=retry_after), "retry_after"
    else:
        window, window_source = None, "backoff"
    probe_level = 0
    park_capped = False
    if window is not None:
        window = window.replace(microsecond=0)
        jitter = _quota_wait_jitter_seconds(task_id, window)
        # NF-2026-02996: the first refusal parks at most QUOTA_FIRST_PARK_MAX_S;
        # a further one while the prior reported window is still ahead doubles
        # that, never past the reported window itself.
        prior_window = _utc_instant(prior.get("reset_at"))
        if prior.get("window_source") in {"reset_at", "retry_after"} and (
            prior_window is not None and prior_window > now
        ):
            try:
                probe_level = max(0, int(prior.get("probe_level") or 0)) + 1
            except (TypeError, ValueError):
                probe_level = 1
            probe_level = min(probe_level, QUOTA_PROBE_LEVEL_MAX)
        probe_until = now + timedelta(seconds=QUOTA_FIRST_PARK_MAX_S * (2 ** probe_level))
        park_capped = probe_until < window
        resume = min(window, probe_until.replace(microsecond=0)) + timedelta(seconds=jitter)
        if window_source == "reset_at":
            # Only a reported reset names one shared instant: key by its minute.
            window_key = "reset:" + window.replace(second=0).isoformat()
            closes_at = window
        else:
            # A retry-after is relative to each refusal, so cards refused a
            # minute apart name different instants for the same limit.  It
            # coalesces like the no-window path: joined while the refusal falls
            # before the open event's closes_at or within
            # QUOTA_EVENT_COALESCE_SECONDS of its last refusal (each join
            # extends closes_at, see ``_record_provider_quota_event``).
            window_key = "retry_after"
            closes_at = max(window, now + timedelta(seconds=QUOTA_EVENT_COALESCE_SECONDS))
        next_no_window = 0
    else:
        jitter = 0
        resume = now + timedelta(seconds=quota_wait_backoff_seconds(no_window_waits))
        window_key = "backoff"
        closes_at = now + timedelta(seconds=QUOTA_EVENT_COALESCE_SECONDS)
        next_no_window = no_window_waits + 1
    if (resume - started).total_seconds() > QUOTA_WAIT_MAX_TOTAL_SECONDS:
        return None
    bounded_provider = _quota_lane_key(provider) or "unknown"
    return {
        "resume_at": resume.isoformat(),
        "provider": bounded_provider,
        "refusal_kind": refusal_kind,
        "window_key": window_key,
        "closes_at": closes_at.isoformat(timespec="seconds"),
        "record": {
            "resume_at": resume.isoformat(),
            "provider": bounded_provider,
            "refusal_kind": refusal_kind,
            "reset_at": window.isoformat() if window is not None else "",
            "reset_reported": window is not None,
            "window_source": window_source,
            "jitter_seconds": jitter,
            "no_window_waits": next_no_window,
            "quota_waits": quota_waits + 1,
            "quota_wait_started_at": started.isoformat(),
            "max_total_seconds": QUOTA_WAIT_MAX_TOTAL_SECONDS,
            "probe_level": probe_level,
            "park_capped": park_capped,
            "first_park_max_seconds": QUOTA_FIRST_PARK_MAX_S,
        },
    }


def _quota_lane_key(provider: object) -> str:
    """The bounded, normalised provider lane a quota park is keyed on."""
    return str(provider or "").strip().lower()[:MAX_QUOTA_PROVIDER_CHARS]


def release_quota_lane(
    root: str | Path, provider: object, *, now: object = None
) -> list[str]:
    """NF-2026-02996: a successful launch on ``provider`` ends that lane's park.

    Every pending/unclaimed card still parked by a quota wait on the same lane
    becomes due at ``now``: only ``retry_not_before`` (the one field the backoff
    gate reads) moves, so the quota record, its ``probe_level`` and the reroute
    receipt stay intact.  Compare-and-swap per card, bounded by
    ``QUOTA_GAUGE_MAX_PARKED_ROWS``.  An empty or ``unknown`` lane names no
    lane and releases nothing.  Returns the released task ids.
    """
    lane = _quota_lane_key(provider)
    if not lane or lane == "unknown":
        return []
    now_dt = _utc_instant(now) or datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    _readiness, db_path = _require_ready(root)
    released: list[str] = []
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        rows = conn.execute(
            "SELECT task_id, card_json FROM tasks "
            "WHERE status='pending' AND worker_status='unclaimed' "
            "AND instr(card_json, ?) > 0 ORDER BY task_id LIMIT ?",
            (QUOTA_WAIT_KIND, QUOTA_GAUGE_MAX_PARKED_ROWS),
        ).fetchall()
        for row in rows:
            raw = str(row["card_json"] or "{}")
            try:
                card = json.loads(raw)
            except json.JSONDecodeError:
                continue
            transient = card.get("transient_retry") if isinstance(card, dict) else None
            if (
                not isinstance(transient, Mapping)
                or transient.get("kind") != QUOTA_WAIT_KIND
                or _quota_lane_key(transient.get("provider")) != lane
            ):
                continue
            deadline = _utc_instant(card.get("retry_not_before"))
            if deadline is None or deadline <= now_dt:
                continue
            card["retry_not_before"] = now_iso
            card["quota_lane_released_at"] = now_iso
            cur = conn.execute(
                "UPDATE tasks SET updated_at=?, card_json=? WHERE task_id=? "
                "AND status='pending' AND worker_status='unclaimed' AND card_json=?",
                (
                    now_iso,
                    json.dumps(card, ensure_ascii=False, sort_keys=True),
                    str(row["task_id"]),
                    raw,
                ),
            )
            if cur.rowcount == 1:
                released.append(str(row["task_id"]))
        conn.commit()
    return released


QUOTA_WAIT_REROUTE_SCHEMA_ID = "aiworkhub.quota_wait_reroute.v1"


def quota_wait_reroute_receipt(root: str | Path, task_id: str) -> dict[str, Any] | None:
    """The live quota wait parking ``task_id`` on its CURRENT runner, or ``None``.

    NF-2026-02789.  A card parked by a recoverable provider refusal carries no
    terminal retry, so ``core.reroute_launch_identity`` had no authority to
    move it and the only way out was a new task id.  This receipt is that
    authority and, like the identical-outcome refusal, it is derived from
    durable state rather than taken from the card: the stored card must be
    pending/unclaimed with a ``QUOTA_WAIT_KIND`` record whose refusal is still
    recoverable (``quota_wait_refusal_kind``), and the newest
    ``transient_retry`` row in ``task_events`` must be the quota wait that
    wrote it -- same request, quota event, provider and resume instant --
    recorded against the runner the card holds now.  It stops being true the
    moment the runner changes or the card is claimed again.  Anything
    unreadable yields ``None``: no receipt, no authority.
    """
    task_id = str(task_id or "").strip()
    if not task_id:
        return None
    try:
        _readiness, db_path = _require_ready(root)
        conn = _connect(db_path, readonly=True)
        try:
            row = conn.execute(
                "SELECT runner, status, worker_status, claimed_by, card_json "
                "FROM tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            event = conn.execute(
                "SELECT runner, payload_json, created_at FROM task_events "
                "WHERE task_id=? AND event='transient_retry' "
                "ORDER BY event_id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None or event is None:
            return None
        card = json.loads(str(row["card_json"] or "{}"))
        payload = json.loads(str(event["payload_json"] or "{}"))
    except (TaskStoreError, sqlite3.Error, OSError, ValueError, TypeError):
        return None
    if not isinstance(card, dict) or not isinstance(payload, dict):
        return None
    runner = str(row["runner"] or "")
    transient = card.get("transient_retry")
    if (
        not runner
        or canonical_status(dict(row)) != "pending"
        or str(row["worker_status"] or "") != "unclaimed"
        or row["claimed_by"]
        or not isinstance(transient, Mapping)
        or transient.get("kind") != QUOTA_WAIT_KIND
        or payload.get("kind") != QUOTA_WAIT_KIND
        or str(event["runner"] or "") != runner
    ):
        return None
    refusal_kind = quota_wait_refusal_kind(transient.get("refusal_kind"))
    quota_event_id = transient.get("quota_event_id")
    if (
        not refusal_kind
        or type(quota_event_id) is not int
        or payload.get("quota_event_id") != quota_event_id
        or payload.get("refusal_kind") != transient.get("refusal_kind")
        or payload.get("request_id") != transient.get("request_id")
        or payload.get("provider") != transient.get("provider")
        or payload.get("resume_at") != transient.get("resume_at")
    ):
        return None
    return {
        "schema_id": QUOTA_WAIT_REROUTE_SCHEMA_ID,
        "authority": QUOTA_WAIT_KIND,
        "task_id": task_id,
        "runner": runner,
        "provider": str(transient.get("provider") or ""),
        "refusal_kind": refusal_kind,
        "request_id": str(transient.get("request_id") or ""),
        "quota_event_id": quota_event_id,
        "resume_at": str(transient.get("resume_at") or ""),
        "reset_at": str(transient.get("reset_at") or ""),
        "parked_at": str(event["created_at"] or ""),
    }


def _record_provider_quota_event(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    plan: Mapping[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """Open, or join, the one quota event for this provider and reset window.

    Runs inside the caller's write transaction, so a lost compare-and-swap on
    the card rolls the event row back with it.
    """
    for statement in _PROVIDER_QUOTA_EVENTS_DDL:
        conn.execute(statement)
    stamp = now.isoformat(timespec="seconds")
    row = conn.execute(
        "SELECT event_id, task_ids_json, closes_at FROM provider_quota_events "
        "WHERE provider=? AND window_key=? AND closes_at > ? "
        "ORDER BY event_id DESC LIMIT 1",
        (plan["provider"], plan["window_key"], stamp),
    ).fetchone()
    if row is None:
        cur = conn.execute(
            "INSERT INTO provider_quota_events(provider, window_key, refusal_kind, "
            "reset_at, opened_at, last_refusal_at, closes_at, task_ids_json, "
            "parked_total, callback_state) VALUES (?,?,?,?,?,?,?,?,1,?)",
            (
                plan["provider"],
                plan["window_key"],
                plan["refusal_kind"],
                plan["record"]["reset_at"],
                stamp,
                stamp,
                plan["closes_at"],
                json.dumps([task_id], ensure_ascii=False),
                QUOTA_EVENT_CALLBACK_PENDING,
            ),
        )
        event_id = int(cur.lastrowid or 0)
        conn.execute(
            "DELETE FROM provider_quota_events WHERE event_id <= ?",
            (event_id - QUOTA_EVENT_RETAINED_ROWS,),
        )
        return {"event_id": event_id, "coalesced": False}
    try:
        task_ids = json.loads(str(row["task_ids_json"] or "[]"))
    except json.JSONDecodeError:
        task_ids = []
    if not isinstance(task_ids, list):
        task_ids = []
    added = task_id not in task_ids
    if added and len(task_ids) < QUOTA_EVENT_MAX_TASK_IDS:
        task_ids.append(task_id)
    conn.execute(
        "UPDATE provider_quota_events SET last_refusal_at=?, closes_at=?, "
        "refusal_kind=?, task_ids_json=?, parked_total=parked_total+? "
        "WHERE event_id=?",
        (
            stamp,
            max(str(row["closes_at"]), str(plan["closes_at"])),
            plan["refusal_kind"],
            json.dumps(task_ids, ensure_ascii=False),
            1 if added else 0,
            int(row["event_id"]),
        ),
    )
    return {"event_id": int(row["event_id"]), "coalesced": True}


def _quota_rows(
    conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]
) -> list[sqlite3.Row]:
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return []
        raise


def provider_quota_gauge(db_path: str | Path) -> dict[str, Any]:
    """Per provider: last quota refusal, its kind, reset_at and parked card count.

    Read-only.  The parked count is derived live from pending/unclaimed cards
    carrying ``transient_retry.kind == quota_wait``, so a relaunched card drops
    out by itself; the refusal fields come from the newest quota event.
    """
    path = Path(db_path)
    event_rows: list[sqlite3.Row] = []
    parked_rows: list[sqlite3.Row] = []
    if path.exists():
        conn = _connect(path, readonly=True)
        try:
            event_rows = _quota_rows(
                conn,
                "SELECT event_id, provider, refusal_kind, reset_at, last_refusal_at, "
                "parked_total FROM provider_quota_events "
                "ORDER BY last_refusal_at DESC, event_id DESC LIMIT ?",
                (QUOTA_EVENT_RETAINED_ROWS,),
            )
            parked_rows = _quota_rows(
                conn,
                "SELECT task_id, card_json FROM tasks "
                "WHERE status='pending' AND worker_status='unclaimed' "
                "AND instr(card_json, ?) > 0 ORDER BY task_id LIMIT ?",
                (QUOTA_WAIT_KIND, QUOTA_GAUGE_MAX_PARKED_ROWS + 1),
            )
        finally:
            conn.close()
    providers: dict[str, dict[str, Any]] = {}
    for row in event_rows:
        name = str(row["provider"])
        if name in providers or len(providers) >= QUOTA_GAUGE_MAX_PROVIDERS:
            continue
        providers[name] = {
            "provider": name,
            "last_refusal_at": str(row["last_refusal_at"]),
            "refusal_kind": str(row["refusal_kind"]),
            "reset_at": str(row["reset_at"]),
            "last_event_id": int(row["event_id"]),
            "event_parked_total": int(row["parked_total"]),
            "parked_count": 0,
            "next_resume_at": "",
        }
    parked_total = 0
    for row in parked_rows[:QUOTA_GAUGE_MAX_PARKED_ROWS]:
        try:
            card = json.loads(str(row["card_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        transient = card.get("transient_retry") if isinstance(card, dict) else None
        if not isinstance(transient, Mapping) or transient.get("kind") != QUOTA_WAIT_KIND:
            continue
        name = str(transient.get("provider") or "unknown")
        entry = providers.get(name)
        if entry is None:
            if len(providers) >= QUOTA_GAUGE_MAX_PROVIDERS:
                continue
            entry = providers[name] = {
                "provider": name,
                "last_refusal_at": str(transient.get("recorded_at") or ""),
                "refusal_kind": str(transient.get("refusal_kind") or ""),
                "reset_at": str(transient.get("reset_at") or ""),
                "last_event_id": None,
                "event_parked_total": 0,
                "parked_count": 0,
                "next_resume_at": "",
            }
        entry["parked_count"] += 1
        parked_total += 1
        resume = str(transient.get("resume_at") or "")
        if resume and (not entry["next_resume_at"] or resume < entry["next_resume_at"]):
            entry["next_resume_at"] = resume
    return {
        "schema_id": PROVIDER_QUOTA_GAUGE_SCHEMA_ID,
        "ok": True,
        "providers": [providers[name] for name in sorted(providers)],
        "parked_total": parked_total,
        "truncated": len(parked_rows) > QUOTA_GAUGE_MAX_PARKED_ROWS,
    }


def mark_transient_retry(
    root: str | Path,
    task_id: str,
    *,
    runner: str,
    reason: str,
    request_id: str = "",
    budget: int = TRANSIENT_RETRY_BUDGET,
    refusal_kind: str = "",
    reset_at: str = "",
    retry_after_seconds: int | None = None,
    provider: str = "",
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Return a card whose attempt died on a TRANSIENT provider failure to ``pending``.

    This is the one transition in this module that does not end at ``blocked``.
    A provider at capacity, a 429, a 503, or a route this account cannot use
    says nothing about the card, so terminalising it throws away work that the
    next attempt would have completed -- measured as 16 of 147 blocked cards
    over 30 days on this repository, every one a card that did nothing wrong.

    Guarded exactly like ``mark_launch_failed``: the same exact-claim,
    runner-identity and launch-request checks and the same compare-and-swap on
    the card the caller read, so a losing concurrent finalizer can never
    re-queue a card that another launch now owns.

    Refuses with ``transient_retry_budget_exhausted`` once the card has spent
    its budget, so the caller falls through to the ordinary terminal path
    instead of looping.  ``reason`` must already be a bounded, sanitised
    diagnostic; this function never sees provider text.

    NF-2026-02499: when ``refusal_kind`` names a RECOVERABLE provider refusal
    (``runtime_adapters._RECOVERABLE_REFUSALS``: session_limit, quota_exhausted,
    rate_limited) the requeue is a QUOTA WAIT instead: ``retry_not_before`` is
    the reported ``reset_at`` (or now + ``retry_after_seconds``) plus a
    deterministic jitter of at most ``QUOTA_WAIT_JITTER_MAX_SECONDS``, or, with
    no reported window, an exponential backoff from 60 s capped at 3600 s.  It
    spends none of the count budget and is bounded by time instead (refused
    with ``quota_wait_window_exhausted``, see ``QUOTA_WAIT_MAX_TOTAL_SECONDS``),
    and it is recorded once per quota event in ``provider_quota_events``.
    """
    quota_kind = quota_wait_refusal_kind(refusal_kind)
    _readiness, db_path = _require_ready(root)
    # NF-2026-01662: the requeued attempt resumes from its own retained,
    # in-scope, hash-verified changes instead of HEAD.  Derived before the
    # lease because it reads git and seals bytes; bound under it below.  A
    # quota wait spends no count budget, so its carry is never refused for one.
    carried_predecessor, predecessor_carry = _transient_retry_rework_carry(
        root,
        db_path,
        task_id,
        request_id=request_id,
        budget=QUOTA_WAIT_CARRY_BUDGET if quota_kind else budget,
    )
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT runner, status, worker_status, claimed_by, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_not_found"
        if str(row["runner"] or "") != runner:
            return False, "runner_mismatch"
        if canonical_status(dict(row)) != "processing":
            return False, f"not_processing:current={canonical_status(dict(row))}"
        if str(row["worker_status"] or "") != "claimed":
            return False, f"not_claimed:current={row['worker_status']}"
        if str(row["claimed_by"] or "") != runner:
            return False, "claim_owner_mismatch"
        raw_card_json = str(row["card_json"] or "{}")
        try:
            card = json.loads(raw_card_json)
        except json.JSONDecodeError:
            card = {}
        if not isinstance(card, dict):
            card = {}
        attached_request_id = str(card.get("launch_request_id") or "")
        if request_id:
            if attached_request_id != request_id:
                return False, "launch_request_mismatch"
        elif attached_request_id:
            return False, "launch_request_id_required"

        try:
            attempts = max(0, int(card.get("transient_retry_attempts") or 0))
        except (TypeError, ValueError):
            attempts = 0
        # NF-2026-02499: a quota wait spends no count budget -- it is bounded
        # by time in ``_quota_wait_plan`` instead.
        if quota_kind == "" and attempts >= max(0, int(budget)):
            return False, "transient_retry_budget_exhausted"

        now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_iso = now_dt.isoformat()
        bounded_reason = blocker_reason_or_named_gap(
            reason, path="mark_transient_retry"
        )
        if carried_predecessor is not None and (
            carried_predecessor.get("claim_epoch") != card.get("claim_epoch")
            or carried_predecessor.get("request_id") != request_id
        ):
            carried_predecessor = None
            predecessor_carry = {"predecessor_carry": "attempt_claim_changed"}
        quota_plan: dict[str, Any] | None = None
        if quota_kind:
            quota_plan = _quota_wait_plan(
                card,
                task_id=task_id,
                refusal_kind=quota_kind,
                reset_at=reset_at,
                retry_after_seconds=retry_after_seconds,
                provider=provider,
                now=now_dt,
            )
            if quota_plan is None:
                # Past the time bound: the caller's ordinary terminal path runs.
                return False, "quota_wait_window_exhausted"
        if carried_predecessor is not None:
            card["rework_predecessor"] = carried_predecessor
        if quota_plan is None:
            attempts += 1
            transient_record: dict[str, Any] = {
                "schema_id": "aiworkhub.transient_retry.v1",
                "attempts": attempts,
                "budget": int(budget),
                "reason": bounded_reason,
                "request_id": request_id[:120],
                "recorded_at": now_iso,
                **predecessor_carry,
            }
            retry_not_before = transient_retry_not_before(attempts, now=now_dt)
        else:
            # ``attempts``/``budget`` keep the shape the transient-retry
            # reconciler selects on (1 <= attempts <= budget), exactly as
            # ``mark_admission_deferred`` does; the card's own count,
            # ``transient_retry_attempts``, is left untouched.
            selection_attempts = max(1, attempts)
            quota_event = _record_provider_quota_event(
                conn, task_id=task_id, plan=quota_plan, now=now_dt
            )
            transient_record = {
                "schema_id": "aiworkhub.transient_retry.v1",
                "kind": QUOTA_WAIT_KIND,
                "attempts": selection_attempts,
                "budget": max(int(budget), selection_attempts),
                "count_attempts": attempts,
                "reason": bounded_reason,
                "request_id": request_id[:120],
                "recorded_at": now_iso,
                "quota_event_id": quota_event["event_id"],
                **quota_plan["record"],
                **predecessor_carry,
            }
            retry_not_before = quota_plan["resume_at"]
        card.update(
            status="pending",
            worker_status="unclaimed",
            claimed_by=None,
            transient_retry_attempts=attempts,
            transient_retry=transient_record,
            retry_not_before=retry_not_before,
        )
        # A transient outcome is not a blocked outcome.  A blocker stamp left by
        # an earlier episode would otherwise outlive the card's return to
        # pending and make a live card read as parked.
        for stale in (
            "blocker_reason", "blocked_at", "blocked_by",
            "terminal_substatus", "terminal_failure",
        ):
            card.pop(stale, None)
        cur = conn.execute(
            "UPDATE tasks SET status='pending', worker_status='unclaimed', "
            "claimed_by=NULL, updated_at=?, card_json=? "
            "WHERE task_id=? AND status='processing' AND worker_status='claimed' "
            "AND claimed_by=? AND card_json=?",
            (
                now_iso,
                json.dumps(card, ensure_ascii=False, sort_keys=True),
                task_id,
                runner,
                raw_card_json,
            ),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False, "transient_retry_transition_conflict"
        event_payload: dict[str, Any] = {
            "reason": bounded_reason,
            "attempts": attempts,
            "budget": int(budget),
            "request_id": request_id[:120],
            "transition": "processing->pending",
            "recorded_at": now_iso,
            "runner": runner,
            **predecessor_carry,
        }
        if quota_plan is not None:
            event_payload.update(
                kind=QUOTA_WAIT_KIND,
                resume_at=quota_plan["resume_at"],
                provider=quota_plan["provider"],
                refusal_kind=quota_plan["refusal_kind"],
                reset_at=quota_plan["record"]["reset_at"],
                quota_event_id=transient_record["quota_event_id"],
            )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'transient_retry', ?, ?, ?)",
            (
                task_id,
                runner,
                json.dumps(event_payload, ensure_ascii=False, sort_keys=True),
                now_iso,
            ),
        )
        conn.commit()
        return True, "pending"


def mark_admission_deferred(
    root: str | Path,
    task_id: str,
    *,
    runner: str,
    reason: str,
    retry_after_seconds: int,
    request_id: str = "",
) -> tuple[bool, str]:
    """Stamp a pending/unclaimed card so the transient-retry reconciler relaunches it.

    A launch refused for host memory or the concurrency cap never claimed the
    card, so ``mark_transient_retry`` (processing+claimed only) cannot apply.
    This writes the same ``transient_retry`` shape and ``retry_not_before`` the
    reconciler reads, but spends no retry budget: a capacity wait is not a
    failed attempt, and the wait ends when capacity frees, not after N tries.
    """
    _readiness, db_path = _require_ready(root)
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT runner, status, worker_status, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_not_found"
        if str(row["runner"] or "") != runner:
            return False, "runner_mismatch"
        if canonical_status(dict(row)) != "pending":
            return False, f"not_pending:current={canonical_status(dict(row))}"
        if str(row["worker_status"] or "") != "unclaimed":
            return False, f"not_unclaimed:current={row['worker_status']}"
        raw_card_json = str(row["card_json"] or "{}")
        try:
            card = json.loads(raw_card_json)
        except json.JSONDecodeError:
            return False, "card_unreadable"
        if not isinstance(card, dict):
            return False, "card_unreadable"
        try:
            attempts = max(1, int(card.get("transient_retry_attempts") or 0))
        except (TypeError, ValueError):
            attempts = 1
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        bounded_reason = blocker_reason_or_named_gap(
            reason, path="mark_admission_deferred"
        )
        card.update(
            transient_retry={
                "schema_id": "aiworkhub.transient_retry.v1",
                "kind": "admission_deferred",
                "attempts": attempts,
                "budget": max(TRANSIENT_RETRY_BUDGET, attempts),
                "reason": bounded_reason,
                "request_id": str(request_id or ""),
                "recorded_at": now,
            },
            retry_not_before=(
                now_dt + timedelta(seconds=max(1, int(retry_after_seconds)))
            ).isoformat(),
        )
        cur = conn.execute(
            "UPDATE tasks SET updated_at=?, card_json=? "
            "WHERE task_id=? AND status='pending' AND worker_status='unclaimed' "
            "AND runner=? AND card_json=?",
            (
                now,
                json.dumps(card, ensure_ascii=False, sort_keys=True),
                task_id,
                runner,
                raw_card_json,
            ),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False, "admission_deferral_conflict"
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'admission_deferred', ?, ?, ?)",
            (
                task_id,
                runner,
                json.dumps(
                    {
                        "reason": bounded_reason,
                        "retry_after_seconds": max(1, int(retry_after_seconds)),
                        "recorded_at": now,
                        "runner": runner,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now,
            ),
        )
        conn.commit()
        return True, "pending"


def admission_deferred_queue(root: str | Path) -> list[dict[str, str]]:
    """Pending/unclaimed admission-deferred cards in relaunch order.

    Ordered by ``retry_not_before`` (the transient-retry reconciler's due time),
    ties by ``task_id``; each entry is ``{"task_id", "retry_not_before"}``.
    """
    _readiness, db_path = _require_ready(root)
    conn = _connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT task_id, "
            "COALESCE(json_extract(card_json, '$.retry_not_before'), '') AS due "
            "FROM tasks WHERE status='pending' AND worker_status='unclaimed' "
            "AND json_valid(card_json) "
            "AND json_extract(card_json, '$.transient_retry.kind')='admission_deferred' "
            "ORDER BY due, task_id"
        ).fetchall()
    finally:
        conn.close()
    return [
        {"task_id": str(row["task_id"]), "retry_not_before": str(row["due"])}
        for row in rows
    ]


# Post-launch failure substatuses this function accepts, routed to the
# canonical ``blocked`` bucket. Owned by ``task_fsm``; imported here rather than
# restated (NF-2026-00339).
MARK_TERMINAL_FAILURE_SUBSTATUSES: frozenset[str] = task_fsm.MARK_TERMINAL_FAILURE_SUBSTATUSES


def is_bool_safe_int(value: object) -> bool:
    """True only for a plain ``int`` -- ``bool`` is explicitly rejected.

    ``True`` is an ``int`` subclass, so a truthy flag that reaches a claim
    epoch would otherwise masquerade as episode 1 and bind a terminal
    transition or its callback to the wrong claim.

    Public because the launcher validates the very epochs it is about to hand
    to this module and must not keep a second copy of the rule: two predicates
    that drift apart would let one of them admit a ``bool`` the other rejects,
    and the disagreement would only ever show up as a terminal transition
    bound to the wrong episode.
    """
    return isinstance(value, int) and not isinstance(value, bool)


# The module-internal spelling every call site below already uses.  Aliased
# rather than redefined so there is exactly one implementation of the rule.
_is_bool_safe_int = is_bool_safe_int


# --- NF-2026-00548: launch/failure identity helpers -----------------------
#
# The identical-relaunch guard in ``process_launcher`` compares the card the
# way it stood WHEN a terminal failure was recorded against the card as it
# stands at the next launch.  The recorder and the guard must therefore share
# one identity implementation, and since ``process_launcher`` imports this
# module (never the reverse), the single home is here.
TASK_CONTRACT_KEYS = (
    # ``evidence`` (NF-2026-02241) is the manager's bounded supporting text and
    # follows the objective it supports into the worker's contract and digest.
    "task_id", "runner", "topic", "mode", "objective", "evidence", "read_first",
    "run_before_writing", "allowed_writes", "acceptance", "validation",
    "forbidden", "review_feedback", "recovery_feedback", "commit_contract",
    "project_context", "required_outputs", "allow_empty_required_outputs",
    "allow_unchanged_required_outputs", "external_readonly_sources",
    "read_only", "read_roots", "deny_read", "materialize", "checkout",
)
# ``review_feedback`` carries the rework reason and is authenticated on its own
# axis (``review_feedback_identity``). ``recovery_feedback`` carries the
# manager's blocked-recovery instruction and needs no axis of its own: the
# relaunch guard already releases a recovered card by
# ``recovered_from_blocked_at``. Both stay out of the content digest so it is
# stable across a rework or recovery round.
CARD_CONTENT_IDENTITY_KEYS = tuple(
    key for key in TASK_CONTRACT_KEYS if key not in ("review_feedback", "recovery_feedback")
)
TERMINAL_ERROR_HASH_HEX_CHARS = 16


def strip_persistence_envelopes(value: Any, *, depth: int = 0) -> Any:
    """Drop nested ``card_json`` persistence envelopes from contract values."""

    if depth > 16:
        raise ValueError("task_contract_too_deep")
    if isinstance(value, dict):
        return {
            str(key): strip_persistence_envelopes(item, depth=depth + 1)
            for key, item in value.items()
            if str(key) != "card_json"
        }
    if isinstance(value, list):
        return [strip_persistence_envelopes(item, depth=depth + 1) for item in value]
    return value


def bounded_error_hash(error_text: Any) -> str:
    """Return the bounded, whitespace-stable identity of a terminal error."""

    normalized = " ".join(str(error_text or "").split())
    if not normalized:
        return ""
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return digest[:TERMINAL_ERROR_HASH_HEX_CHARS]


def card_content_identity(card: Mapping[str, Any] | None) -> str:
    """Digest exactly the contract bytes a worker would be handed.

    Empty values are treated as absent: the recorder hashes the parsed
    ``card_json`` while the launch guard hashes the rendered card, and the
    renderer injects empty strings for row columns (``mode``) the stored card
    never carried.  Absent-versus-empty must not read as a content change.
    """

    contract: dict[str, Any] = {}
    for key in CARD_CONTENT_IDENTITY_KEYS:
        if card is None or key not in card:
            continue
        value = card[key]
        if value is None or value == "" or value == [] or value == {}:
            continue
        contract[key] = value
    canonical = json.dumps(
        strip_persistence_envelopes(contract),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _review_feedback_reason(item: Any) -> str:
    """The rework instruction identity carried by one ``review_feedback`` entry.

    Four sources, most authoritative first.  The first two are what the current
    writer actually emits: ``core.reject_review`` stores a
    ``aiworkhub.rework_feedback_delta.v1`` object holding ``instruction`` and a
    ``reason_identity`` digest of the full pre-truncation reason bytes.  Reading
    only the legacy ``reason``/``code`` keys -- which that writer never emits --
    made this axis a constant for every card the system produces, collapsing the
    two-axis relaunch guard onto ``card_content_identity`` alone.

    ``reason_identity.sha256`` outranks ``instruction`` because ``instruction``
    is the *bounded* reason: two rework instructions that agree for the first
    ``_MAX_REWORK_FEEDBACK_BYTES`` bytes and diverge after would share an
    ``instruction`` but not a digest.  ``reason``/``code`` are retained so rows
    written before that schema still authenticate on the value they do carry.
    """
    if not isinstance(item, dict):
        return str(item)
    identity = item.get("reason_identity")
    if isinstance(identity, dict):
        digest = str(identity.get("sha256") or "").strip()
        if digest:
            # Namespaced so a stored digest can never collide with a literal
            # reason string that happens to look like one.
            return f"sha256:{digest}"
    for key in ("instruction", "reason", "code"):
        if key in item:
            value = item[key]
            if value is not None:
                return str(value)
    return ""


def _review_feedback_reasons(card: Mapping[str, Any] | None) -> list[str]:
    raw = None if card is None else card.get("review_feedback")
    if raw is None:
        items: list[Any] = []
    elif isinstance(raw, list):
        items = list(raw)
    else:
        items = [raw]
    return [_review_feedback_reason(item) for item in items]


def review_feedback_identity(card: Mapping[str, Any] | None) -> str:
    """Digest the pinned rework-reason identity carried by ``card``."""

    canonical = json.dumps(
        _review_feedback_reasons(card),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _terminal_failure_record(
    card: Mapping[str, Any],
    substatus: str,
    evidence_payload: Mapping[str, Any],
    *,
    runner: str,
    card_claim_epoch: int,
    attached_request_id: str,
    now: str,
) -> tuple[dict[str, Any], Any]:
    """The one ``terminal_failure`` record shape and its verification.

    Shared by ``mark_terminal_failure`` and
    ``record_launch_failed_attempt_delta`` (NF-2026-01152) so the record the
    retry carry authenticates has exactly one definition.
    """
    deterministic_verification = _deterministic_verification_for_evidence(
        substatus, evidence_payload, claim_epoch=card_claim_epoch, card=card
    )
    terminal = {
        "substatus": substatus,
        "evidence": evidence_payload,
        "deterministic_verification": deterministic_verification,
        "recorded_at": now,
        "runner": runner,
        "claim_epoch": card_claim_epoch,
        # NF-2026-00548: the identical-relaunch guard compares the card as
        # it stood at this failure against the card at the next launch.
        # Without these stamps the guard is fail-open forever.
        "request_id": str(
            evidence_payload.get("request_id") or attached_request_id or ""
        ),
        "adapter_id": str(evidence_payload.get("adapter_id") or ""),
        "error_hash": bounded_error_hash(evidence_payload.get("error")),
        "card_content_sha256": card_content_identity(card),
        "review_feedback_identity": review_feedback_identity(card),
    }
    return terminal, deterministic_verification


def mark_terminal_failure(
    root: str | Path,
    task_id: str,
    *,
    runner: str,
    substatus: str,
    evidence: Mapping[str, Any] | None = None,
    request_id: str = "",
    claim_epoch: int | None = None,
) -> tuple[bool, str]:
    """Record a post-launch failure outside the actionable review queue.

    A timed-out/cancelled/crashed worker produced no reviewable candidate by
    definition.  Preserve its exact evidence and declared gate denominator,
    emit a truthful terminal substatus, and end in the canonical ``blocked``
    bucket instead of fabricating ``status=review``.

    ``claim_epoch`` binds the transition to one exact claim.  A caller that
    resumes a durable terminal intent after a crash observed the card at one
    specific epoch; by the time it runs again the card may have been released
    and re-claimed, and terminalizing *that* claim would kill live work on the
    strength of dead evidence.  Declaring the observed epoch makes the mismatch
    fail closed (``claim_epoch_mismatch``) against the very row this call is
    about to update, instead of against a card read somewhere else.
    """
    allowed = MARK_TERMINAL_FAILURE_SUBSTATUSES
    substatus = str(substatus or "").strip()
    if substatus not in allowed:
        return False, f"unsupported_terminal_failure:{substatus}"
    if claim_epoch is not None and not _is_bool_safe_int(claim_epoch):
        return False, "expected_claim_epoch_invalid"
    # NF-2026-02496: an operational finalization block carries a matchable
    # signature; anything else (a code/validation verdict) carries none.
    # Classified from the caller's evidence BEFORE the writer lock is taken;
    # ``request_id`` is the attached one whenever the transition succeeds.
    from . import infra_blocked

    infra = infra_blocked.record(substatus, evidence, request_id=request_id)
    _readiness, db_path = _require_ready(root)
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT runner, status, worker_status, claimed_by, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_not_found"
        if str(row["runner"] or "") != runner:
            return False, "runner_mismatch"
        if canonical_status(dict(row)) != "processing":
            return False, f"not_processing:current={canonical_status(dict(row))}"
        if str(row["claimed_by"] or "") != runner:
            return False, "claim_owner_mismatch"
        raw_card_json = str(row["card_json"] or "{}")
        try:
            card = json.loads(raw_card_json)
        except json.JSONDecodeError:
            card = {}
        if not isinstance(card, dict):
            card = {}
        attached_request_id = str(card.get("launch_request_id") or "")
        if request_id:
            if attached_request_id != request_id:
                return False, "launch_request_mismatch"
        elif attached_request_id:
            return False, "launch_request_id_required"

        evidence_payload = dict(evidence or {})
        try:
            card_claim_epoch = max(0, int(card.get("claim_epoch") or 0))
        except (TypeError, ValueError):
            card_claim_epoch = 0
        if claim_epoch is not None and claim_epoch != card_claim_epoch:
            return False, (
                f"claim_epoch_mismatch:expected={claim_epoch}"
                f":current={card_claim_epoch}"
            )
        now = datetime.now(timezone.utc).isoformat()
        terminal, deterministic_verification = _terminal_failure_record(
            card,
            substatus,
            evidence_payload,
            runner=runner,
            card_claim_epoch=card_claim_epoch,
            attached_request_id=attached_request_id,
            now=now,
        )
        card.update(
            status="blocked",
            worker_status=substatus,
            terminal_substatus=substatus,
            terminal_failure=terminal,
            deterministic_verification=deterministic_verification,
            blocker_reason=blocker_reason_or_named_gap(
                evidence_payload.get("error"),
                path="mark_terminal_failure",
                fallback=substatus,
            ),
            blocked_at=now,
            blocked_by=runner,
        )
        if infra is not None:
            card["infra_blocked"] = {
                **infra,
                "request_id": attached_request_id[:120],
                "measured_at": now,
            }
        else:
            card.pop("infra_blocked", None)
        cur = conn.execute(
            "UPDATE tasks SET status='blocked', worker_status=?, completed_at=?, "
            "updated_at=?, card_json=? WHERE task_id=? AND status='processing' "
            "AND claimed_by=? AND card_json=?",
            (
                substatus,
                now,
                now,
                json.dumps(card, ensure_ascii=False, sort_keys=True),
                task_id,
                runner,
                raw_card_json,
            ),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False, "terminal_failure_transition_conflict"
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'terminal_failure', ?, ?, ?)",
            (task_id, runner, json.dumps(terminal, ensure_ascii=False, sort_keys=True), now),
        )
        conn.commit()
        return True, "blocked"


def record_launch_failed_attempt_delta(
    root: str | Path,
    task_id: str,
    *,
    runner: str,
    request_id: str,
    evidence: Mapping[str, Any] | None = None,
    reason: str = "",
) -> tuple[bool, str]:
    """Bind a provider-launched ``launch_failed`` attempt's measured delta.

    NF-2026-01152: ``mark_launch_failed`` records no ``terminal_failure``, so
    an attempt whose credential expired after the provider had edited its
    retained worktree retried with ``predecessor_carry="no_changes"``.  The
    measured evidence becomes this blocked episode's ``terminal_failure``
    record and event -- built by the same ``_terminal_failure_record``
    ``mark_terminal_failure`` uses -- which ``terminal_retry_rework_carry``
    then authenticates unchanged.  ``reason`` names an unmeasured delta
    instead: only the receipt is written and the retry behaves as before.
    Compare-and-swap on the exact blocked episode; never moves the card.
    """
    request_id = str(request_id or "").strip()
    reason = str(reason or "").strip()[:300]
    payload = dict(evidence or {})
    changed = payload.get("changed_paths")
    if not request_id:
        return False, "launch_request_id_required"
    if not reason and (not isinstance(changed, list) or not changed):
        return False, "no_changes"
    _readiness, db_path = _require_ready(root)
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT runner, status, worker_status, card_json FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_not_found"
        if str(row["runner"] or "") != runner:
            return False, "runner_mismatch"
        current = (str(row["status"] or ""), str(row["worker_status"] or ""))
        if current != ("blocked", "launch_failed"):
            return False, f"not_launch_failed:current={current[0]}/{current[1]}"
        raw_card_json = str(row["card_json"] or "{}")
        try:
            card = json.loads(raw_card_json)
        except json.JSONDecodeError:
            card = None
        if not isinstance(card, dict):
            return False, "card_unreadable"
        if str(card.get("launch_request_id") or "") != request_id:
            return False, "launch_request_mismatch"
        # Idempotent per launch episode, not per card: a record left by an
        # older request_id is overwritten by this episode's measurement.
        prior = card.get("launch_failed_attempt_delta")
        if isinstance(prior, dict) and str(prior.get("request_id") or "") == request_id:
            return False, "attempt_delta_already_recorded"
        prior_terminal = card.get("terminal_failure")
        if (
            isinstance(prior_terminal, dict)
            and str(prior_terminal.get("request_id") or "") == request_id
        ):
            return False, "attempt_delta_already_recorded"
        now = datetime.now(timezone.utc).isoformat()
        receipt: dict[str, Any] = {
            "schema_id": "aiworkhub.launch_failed_attempt_delta.v1",
            "request_id": request_id,
            "recorded_at": now,
            "state": reason or "recorded",
        }
        terminal: dict[str, Any] | None = None
        if not reason:
            payload["request_id"] = request_id
            try:
                card_claim_epoch = max(0, int(card.get("claim_epoch") or 0))
            except (TypeError, ValueError):
                card_claim_epoch = 0
            terminal, _verification = _terminal_failure_record(
                card,
                "launch_failed",
                payload,
                runner=runner,
                card_claim_epoch=card_claim_epoch,
                attached_request_id=request_id,
                now=now,
            )
            card["terminal_failure"] = terminal
            receipt["changed_paths"] = sorted(
                {str(path)[:300] for path in changed}
            )[:_RETRY_CARRY_RECEIPT_MAX_PATHS]
        card["launch_failed_attempt_delta"] = receipt
        cur = conn.execute(
            "UPDATE tasks SET updated_at=?, card_json=? WHERE task_id=? "
            "AND status='blocked' AND worker_status='launch_failed' AND card_json=?",
            (
                now,
                json.dumps(card, ensure_ascii=False, sort_keys=True),
                task_id,
                raw_card_json,
            ),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False, "attempt_delta_transition_conflict"
        if terminal is not None:
            conn.execute(
                "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
                "VALUES (?, 'terminal_failure', ?, ?, ?)",
                (
                    task_id,
                    runner,
                    json.dumps(terminal, ensure_ascii=False, sort_keys=True),
                    now,
                ),
            )
        conn.commit()
        return True, str(receipt["state"])


# ``mark_terminal_failure`` states proving no later attempt could ever move
# that exact claim.  A caller holding a durable terminal intent needs to tell
# "retry on the next pass" from "retire this intent"; restating the strings at
# the call site would let the two vocabularies drift apart silently and either
# strand a processing card or retry a verdict forever.
TERMINAL_FAILURE_FINAL_STATES: frozenset[str] = frozenset({
    "task_not_found",
    "runner_mismatch",
    "claim_owner_mismatch",
    "launch_request_mismatch",
    "launch_request_id_required",
    "expected_claim_epoch_invalid",
})

# The refusals that can ALSO mean "this exact transition already landed": the
# card left ``processing`` because a previous attempt moved it, or it was
# recovered and re-claimed since, so a later episode owns the row and the retry
# is refused for naming the older claim.  Named once so the recovery path below
# and the final-state vocabulary cannot drift.
TERMINAL_FAILURE_NOT_PROCESSING_PREFIX = "not_processing:"
TERMINAL_FAILURE_CLAIM_EPOCH_MISMATCH_PREFIX = "claim_epoch_mismatch:"

# Final states that carry the observed value after a colon.
TERMINAL_FAILURE_FINAL_STATE_PREFIXES: tuple[str, ...] = (
    TERMINAL_FAILURE_NOT_PROCESSING_PREFIX,
    TERMINAL_FAILURE_CLAIM_EPOCH_MISMATCH_PREFIX,
    "unsupported_terminal_failure:",
)

# Refusals a recover/re-claim can produce against a card whose terminal failure
# this caller ALREADY committed.  The window is the same one every time: the
# transition is durable, the callback it owes is not, and by the time the
# settler runs again the row has moved on -- to a later episode
# (``claim_epoch_mismatch``), to another owner (``claim_owner_mismatch``,
# ``runner_mismatch``) or to a new launch (``launch_request_mismatch``,
# ``launch_request_id_required``).  Reading any of them as "nothing landed"
# retires an owed manager wake for a transition that really happened, so each
# one is answered from the card's OWN recorded terminal failure instead.
# Everything outside this set is a pre-store or not-found guard that proves no
# attempt of this caller's ever reached the card, and is answered for free.
TERMINAL_FAILURE_RECLAIM_REFUSAL_STATES: frozenset[str] = frozenset({
    "runner_mismatch",
    "claim_owner_mismatch",
    "launch_request_mismatch",
    "launch_request_id_required",
})
TERMINAL_FAILURE_RECLAIM_REFUSAL_PREFIXES: tuple[str, ...] = (
    TERMINAL_FAILURE_NOT_PROCESSING_PREFIX,
    TERMINAL_FAILURE_CLAIM_EPOCH_MISMATCH_PREFIX,
)


def terminal_failure_refusal_may_hide_landing(state: str) -> bool:
    """True when ``state`` alone cannot prove the transition never landed.

    A refusal names why THIS attempt was rejected now; it says nothing about
    whether an earlier attempt by the same caller already committed the card.
    Only the card's own recorded terminal failure settles that, so these
    refusals earn a card read and every other one is answered without it.
    """

    state = str(state or "")
    if state in TERMINAL_FAILURE_RECLAIM_REFUSAL_STATES:
        return True
    return state.startswith(TERMINAL_FAILURE_RECLAIM_REFUSAL_PREFIXES)


def terminal_failure_state_is_final(state: str) -> bool:
    """True when ``state`` proves no later pass could move that exact claim.

    Anything else -- notably ``terminal_failure_transition_conflict`` -- is a
    transient CAS loss that a retry can still win, so the caller must keep its
    intent rather than dropping the transition.
    """

    state = str(state or "")
    if state in TERMINAL_FAILURE_FINAL_STATES:
        return True
    return state.startswith(TERMINAL_FAILURE_FINAL_STATE_PREFIXES)


def terminal_failure_already_applied(
    root: str | Path,
    task_id: str,
    state: str,
    *,
    runner: str,
    substatus: str,
    request_id: str,
    claim_epoch: int,
) -> bool:
    """True only when the card already records THIS exact terminal failure.

    A caller that died -- or lost its disk -- between a successful
    ``mark_terminal_failure`` and the one callback it still owes comes back to
    a card it no longer owns, so its retry is refused and the refusal is final.
    Which refusal it gets depends only on how far the card moved on in the
    meantime: still blocked by that very transition (``not_processing:``), or
    recovered and re-claimed into a later episode, another owner or a new
    launch request.  Treating ANY of them as "nothing to do" drops the callback
    for a transition that really did happen, so all of them are decided by the
    card's own recorded evidence (see
    ``terminal_failure_refusal_may_hide_landing``).  Refusals outside that set
    prove no attempt ever reached the card and are answered ``False`` without
    reading it at all.

    The match is exact -- runner, substatus, the bound episode and the request
    the recorded evidence names -- so a card blocked by some other authority,
    or a LATER episode's own terminal failure, is never mistaken for this
    caller's work.  That exactness is what makes reading the re-claim refusals
    safe: the answer comes from the episode the record names, never from the
    episode the card currently carries.

    Store failures are deliberately NOT contained here.  The caller holds a
    durable intent, and an unreadable or locked store must leave that intent in
    place for the next pass rather than resolve to "no callback owed".
    """

    if not terminal_failure_refusal_may_hide_landing(state):
        return False
    if not _is_bool_safe_int(claim_epoch):
        return False
    card = get_task(root, task_id) or {}
    recorded = card.get("terminal_failure")
    if not isinstance(recorded, Mapping):
        return False
    evidence = recorded.get("evidence")
    if not isinstance(evidence, Mapping):
        evidence = {}
    recorded_epoch = recorded.get("claim_epoch")
    return (
        str(recorded.get("runner") or "") == str(runner)
        and str(recorded.get("substatus") or "") == str(substatus)
        and _is_bool_safe_int(recorded_epoch)
        and recorded_epoch == claim_epoch
        and str(evidence.get("request_id") or "") == str(request_id)
    )


def _terminal_callback_episode(
    card: Mapping[str, Any],
    *,
    substatus: str,
    request_id: str,
    claim_epoch: int | None,
) -> int | None:
    """The episode a terminal callback may settle, or ``None`` to fail closed.

    A settler that crashed between its terminal transition and the callback it
    owes can come back to a card that has since been recovered and re-claimed.
    Gating the callback on the card's CURRENT epoch strands that intent for
    good: the transition is recorded, so the retry is refused as already
    applied, and the enqueue is refused because the epoch drifted -- no pass
    could ever settle it again.

    So the card's own recorded terminal failure is the second authority.  It is
    accepted only when it names EXACTLY this caller's episode, substatus and
    request, which is what keeps a foreign settler -- or the current claim --
    from spoofing an episode it never transitioned.  Omitting ``claim_epoch``
    still binds to the card's current epoch, because that is what a caller
    holding the claim it just terminalized already observed.
    """

    try:
        card_claim_epoch = max(0, int(card.get("claim_epoch") or 0))
    except (TypeError, ValueError):
        card_claim_epoch = 0
    if claim_epoch is None or claim_epoch == card_claim_epoch:
        return card_claim_epoch
    recorded = card.get("terminal_failure")
    if not isinstance(recorded, Mapping):
        return None
    recorded_epoch = recorded.get("claim_epoch")
    if not _is_bool_safe_int(recorded_epoch) or recorded_epoch != claim_epoch:
        return None
    if str(recorded.get("substatus") or "") != str(substatus):
        return None
    evidence = recorded.get("evidence")
    if not isinstance(evidence, Mapping):
        return None
    if str(evidence.get("request_id") or "") != str(request_id):
        return None
    return int(claim_epoch)


def enqueue_terminal_callback(
    root: str | Path,
    task_id: str,
    *,
    substatus: str,
    request_id: str = "",
    claim_epoch: int | None = None,
) -> bool:
    """Enqueue the one manager callback owed for a recorded terminal failure.

    This is the single authority for the *post-transition* enqueue: a caller
    that has already committed a card to a terminal failure substatus owes
    exactly one callback, and every private copy of the callback-database
    access is one more place to forget the episode binding.  Callers therefore
    hand over the substatus and the episode and let the store resolve the
    transition, the origin thread and the provider.  The atomic terminal-review
    path is the other, deliberately separate writer: it has a live transaction
    to join, so it writes its row through ``_enqueue_terminal_callback_row``
    instead of reaching this function.

    ``claim_epoch`` names the episode the caller actually transitioned rather
    than whatever epoch the card happens to carry by the time the callback is
    built.  A crash-recovered intent must declare it: the card may have been
    released and re-claimed since, and the mismatch then fails closed instead
    of signalling the manager about someone else's episode.  Omitting it binds
    the callback to the card's current epoch, which is what a caller holding
    the claim it just terminalized already observed.

    ``enqueue_callback`` is itself idempotent per (task, transition, episode),
    so a retried settlement of the same intent never emits a second callback.
    An unreadable, not-yet-initialised or locked store is contained here and
    reported as "not enqueued", because a callback that could not be written is
    never worth displacing the terminal transition that was.

    ``False`` therefore covers two different worlds and cannot tell them
    apart: the row could not be written *yet*, and the row this caller owes is
    *already there* -- ``callback_store.enqueue_callback`` dedups on (task,
    provider, route, transition, episode) and reports that no-op the same way
    as a refusal.  A caller holding a durable intent must not read either as
    "nothing more is owed", and must separate them with
    ``terminal_callback_already_durable`` before it retires that intent;
    otherwise the already-durable world retries forever.

    A THIRD world hides behind the same ``False``: an identity the enqueue
    refuses structurally -- an unbound origin thread, a provider it will not
    route -- can never produce a row, so neither retrying nor the durable
    proof can ever resolve it.  ``terminal_callback_identity_unroutable``
    names that world so a settler can retire its intent against a truthful
    disposition instead of retrying forever.
    """

    from . import callback_store

    if claim_epoch is not None and not _is_bool_safe_int(claim_epoch):
        return False
    try:
        card = get_task(root, task_id) or {}
        episode = _terminal_callback_episode(
            card,
            substatus=substatus,
            request_id=request_id,
            claim_epoch=claim_epoch,
        )
        if episode is None:
            return False
        _readiness, db_path = _require_ready(root)
        # Serialized on the same lease as the terminal transition this callback
        # is owed for. Deliberately WITHOUT ``_begin_immediate``:
        # ``callback_store.enqueue_callback`` owns the transaction on the
        # connection it is handed -- it commits and rolls back itself, and
        # ``append_event`` runs after that commit -- so an outer transaction
        # here would give one connection two transaction owners. Under the
        # ``explicit_txn`` connection its INSERT and that event stay two
        # single-statement transactions, exactly the grouping they already had.
        with _write_connection(db_path) as conn:
            callback_store.init_db(conn)
            origin_thread_id = (
                callback_store.read_origin_thread(conn, task_id)
                or str(card.get("origin_thread_id") or "").strip()
            )
            enqueued = callback_store.enqueue_callback(
                conn,
                task_id,
                origin_thread_id,
                callback_store.resolve_callback_transition(substatus),
                provider=str(card.get("coordinator_provider") or "").strip().lower(),
                episode_id=str(episode),
                request_id=request_id,
            )
            conn.commit()
            return bool(enqueued)
    except (TaskStoreError, sqlite3.Error, db_writer.WriteLeaseTimeout):
        # ``WriteLeaseTimeout`` is contained with the SQLite errors on purpose:
        # it is the lease's typed spelling of exactly this world -- the row
        # could not be written YET -- and letting it escape would turn a
        # contained contention report into an exception out of a function whose
        # whole contract is that a callback which could not be written never
        # displaces the terminal transition that was.
        # ``sqlite3.OperationalError("database is locked")`` is the ordinary
        # shape of a contended store and is no more evidence about the claim
        # than an unreadable one; both are reported as "not written yet".
        return False


# Outbox states that prove a callback really is durably enqueued work on their
# own.  ``dead_letter`` is not one of them, because two very different rows
# wear that state; see ``TERMINAL_CALLBACK_NEVER_DELIVERABLE_ERROR_PREFIX``.
TERMINAL_CALLBACK_DURABLE_STATES = ("pending", "inflight", "delivered", "superseded")

# The exact ``last_error`` prefix ``callback_store.enqueue_callback`` stamps on
# the dead letter it writes INSTEAD of enqueuing a malformed row.  That row was
# never deliverable work, so retiring a terminal intent against it would drop
# the manager wake in silence.  A dead letter WITHOUT this prefix is the other
# row entirely: one that really was enqueued, became deliverable work, and only
# later exhausted delivery.  It still occupies the store's dedup key forever,
# so no later pass can enqueue it again -- reading it as "not written yet"
# strands the intent, and the processing claim behind it, for good.
TERMINAL_CALLBACK_NEVER_DELIVERABLE_ERROR_PREFIX = "malformed_callback_outbox_row:"


def terminal_callback_already_durable(
    root: str | Path,
    task_id: str,
    *,
    substatus: str,
    request_id: str = "",
    claim_epoch: int | None = None,
) -> bool:
    """True only when THIS exact terminal callback is already in the outbox.

    This is the other half of ``enqueue_terminal_callback``'s ``False``.  A
    settler that died between a successful enqueue and retiring its durable
    intent meets the already-durable world on every later pass: the
    transition is recorded, so the retry is refused as already applied, and
    the enqueue is refused as a duplicate.  Reading both as "not written yet"
    strands that intent -- and the processing claim behind it -- forever, so
    the two worlds are separated by an authenticated existence proof rather
    than by a guess about which refusal was meant.

    The proof is the store's own dedup authority, not a stricter copy of it.
    ``callback_store.enqueue_callback`` refuses on exactly
    ``(task, provider, origin thread, transition, episode)`` and is blind to
    both ``state`` and ``request_id``, so this query matches that tuple and
    nothing more.  Proving a NARROWER identity than the enqueue refuses on is
    what turns a permanent refusal into an endless retry: a row another
    request wrote in this same episode occupies the key for good, and no pass
    could ever produce the row a request-scoped proof demanded.  The identity
    binding is not weakened by that -- task, provider, route, transition and
    episode all still have to match, and ``_terminal_callback_episode`` is
    what binds the episode to this caller's exact substatus, request and
    claim epoch before the query is ever built.

    ``state`` is likewise read the way the dedup key reads it.  A row that was
    enqueued and later dead-lettered by delivery is durable proof, because it
    holds the key permanently; only the dead letter the enqueue writes in
    place of a malformed row is not, and that one names itself in
    ``last_error``.  Anything unknown or mismatched answers ``False`` and the
    caller keeps its intent.

    Store failures are deliberately NOT contained here, for the same reason
    ``terminal_failure_already_applied`` does not contain them: the caller
    holds a durable intent, and an unreadable or locked store must leave that
    intent in place for the next pass rather than resolve to "already sent".
    """

    from . import callback_store

    if claim_epoch is not None and not _is_bool_safe_int(claim_epoch):
        return False
    card = get_task(root, task_id) or {}
    episode = _terminal_callback_episode(
        card,
        substatus=substatus,
        request_id=request_id,
        claim_epoch=claim_epoch,
    )
    if episode is None:
        return False
    _readiness, db_path = _require_ready(root)
    conn = _connect(db_path)
    try:
        callback_store.init_db(conn)
        origin_thread_id = str(
            callback_store.read_origin_thread(conn, task_id)
            or card.get("origin_thread_id")
            or ""
        ).strip()
        if not origin_thread_id:
            # The enqueue refuses an unroutable identity outright, so no row
            # it wrote can ever be proven from one.  Fail closed.
            return False
        placeholders = ", ".join("?" for _ in TERMINAL_CALLBACK_DURABLE_STATES)
        never_deliverable = TERMINAL_CALLBACK_NEVER_DELIVERABLE_ERROR_PREFIX
        row = conn.execute(
            "SELECT 1 FROM callback_outbox"
            "  WHERE task_id=? AND provider=? AND origin_thread_id=?"
            "    AND transition=? AND episode_id=?"
            f"    AND (state IN ({placeholders})"
            "      OR (state='dead_letter'"
            "          AND substr(COALESCE(last_error, ''), 1, ?) <> ?))"
            "  LIMIT 1",
            (
                str(task_id),
                str(card.get("coordinator_provider") or "").strip().lower(),
                origin_thread_id,
                callback_store.resolve_callback_transition(substatus),
                str(episode),
                *TERMINAL_CALLBACK_DURABLE_STATES,
                len(never_deliverable),
                never_deliverable,
            ),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


# The provider vocabulary ``callback_store.enqueue_callback`` will route.  A
# card outside it can never produce an outbox row, so a settler holding a
# durable intent has to be able to see that from here rather than reading a
# permanent structural refusal as "the store is busy, try again".  Derived from
# the one registry (RM-2026-00082), so a manager_chat card is routable too.
TERMINAL_CALLBACK_ROUTABLE_PROVIDERS: tuple[str, ...] = tuple(sorted(MANAGER_PROVIDERS | {""}))


def terminal_callback_identity_unroutable(
    root: str | Path,
    task_id: str,
    *,
    substatus: str,
) -> str:
    """Name why this card's callback identity can NEVER be enqueued, or ''.

    ``enqueue_terminal_callback`` answers ``False`` for a store that is merely
    unavailable, for a row that is already there, and for an identity the
    enqueue rejects on sight.  The first two are separated by
    ``terminal_callback_already_durable``; this separates the third.  Without
    it a terminal failure that committed against an unroutable card leaves a
    world where neither the enqueue nor the durable proof can ever succeed,
    and the settler retries the same refusal forever while the intent -- and
    the claim behind it -- never retires.

    The answer is a short fixed reason from this function's own vocabulary,
    never card content, so an operator-visible diagnostic built from it stays
    bounded.  ``''`` means "nothing structural stops the enqueue", which keeps
    every other refusal on the retry path where it belongs.

    Store failures are deliberately NOT contained here, for the same reason
    the two functions above do not contain them: an unreadable or locked store
    proves nothing about the identity and must leave the intent in place.
    """

    from . import callback_store

    card = get_task(root, task_id) or {}
    _readiness, db_path = _require_ready(root)
    conn = _connect(db_path)
    try:
        callback_store.init_db(conn)
        origin_thread_id = str(
            callback_store.read_origin_thread(conn, task_id)
            or card.get("origin_thread_id")
            or ""
        ).strip()
    finally:
        conn.close()
    if not origin_thread_id:
        return "origin_thread_unbound"
    provider = str(card.get("coordinator_provider") or "").strip().lower()
    if provider not in TERMINAL_CALLBACK_ROUTABLE_PROVIDERS:
        return "provider_unroutable"
    transition = callback_store.resolve_callback_transition(substatus)
    if transition not in callback_store.CALLBACK_ELIGIBLE_TRANSITIONS:
        return "transition_ineligible"
    return ""


# Terminal substatuses that represent hard dependency/policy/scope blockers
# and must never be silently recovered into pending.  These require external
# resolution (dependency completed, scope redefined, policy changed) before
# any rework transaction is legal.
_HARD_BLOCKER_SUBSTATUSES: frozenset[str] = frozenset(
    {
        "dependency_blocked",
        "scope_rejected",
        "blocked",
    }
)

# Terminal substatuses that are eligible for rework recovery when retained
# predecessor evidence and residual feedback are present.
_REWORK_ELIGIBLE_SUBSTATUSES: frozenset[str] = frozenset(
    {
        "validation_failed",
        "worker_failed",
        "launch_failed",
        "timed_out",
        "token_budget_exceeded",
        "output_budget_exceeded",
        "cancelled",
        "liveness_lost",
        "finalize_failed",
        "process_lost",
        "stale",
        "required_output_unchanged",
        "exited",
        "review_ready",
        "promotion_conflict",
    }
)

_NO_CANDIDATE_RECOVERY_SUBSTATUSES: frozenset[str] = frozenset(
    {
        "worker_failed",
        "launch_failed",
        "timed_out",
        "liveness_lost",
        "process_lost",
    }
)


def _workspace_has_link_component(repo: Path, workspace: Path) -> bool:
    """True when any component from ``repo`` down to ``workspace`` is a link.

    A symlink or junction can make the verified worktree record describe a
    directory other than the one recovery reasons about, so either refuses.
    """
    try:
        relative = workspace.relative_to(repo)
    except ValueError:
        return True
    current = repo
    for part in relative.parts:
        current = current / part
        try:
            if current.is_symlink():
                return True
            is_junction = getattr(current, "is_junction", None)
            if is_junction is not None:
                if is_junction():
                    return True
            elif is_windows() and current.exists():
                # Python < 3.12: a junction is a reparse point that is not a
                # symlink (FILE_ATTRIBUTE_REPARSE_POINT == 0x400).
                attributes = getattr(os.lstat(current), "st_file_attributes", 0)
                if attributes & 0x400:
                    return True
        except OSError:
            return True
    return False


def _request_worktree_path(repo: Path, request_id: str) -> Path:
    """The canonical isolated worktree path of one launch request."""
    return repo / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"


def _is_present_request_worktree_metadata(
    root: str | Path, terminal_review: dict[str, Any], metadata: Any
) -> bool:
    """True when ``metadata`` names this request's own, still present worktree.

    Such metadata carries no candidate of its own; anything else (another
    request, another path, a candidate authority, an absent worktree) stays
    with the hash-pinned path exactly as before NF-2026-01160.
    """
    if (
        not isinstance(metadata, dict)
        or metadata.get("python_candidate_authority") not in (None, {})
    ):
        return False
    request_id = str(terminal_review.get("request_id") or "").strip()
    if (
        len(request_id) != 32
        or any(ch not in "0123456789abcdef" for ch in request_id)
        or metadata.get("request_id") != request_id
        or not isinstance(metadata.get("path"), str)
        or not metadata.get("path")
    ):
        return False
    try:
        workspace = _request_worktree_path(Path(root).resolve(strict=True), request_id)
        if not workspace.exists() and not workspace.is_symlink():
            return False
        return Path(metadata["path"]).resolve() == workspace.resolve()
    except (OSError, RuntimeError, ValueError):
        return False


def _worktree_stat_fingerprint(workspace: Path) -> str:
    """sha256 over every entry's lstat (path, mode, size, mtime_ns) in a worktree.

    It lets the writer lease re-prove content without spawning git. The admin
    index is deliberately excluded: ``git diff``'s quiet index refresh may
    rewrite it on a stat-dirty tree whose content is unchanged.
    """

    def _raise(error: OSError) -> None:
        raise error

    root_stat = os.lstat(workspace)
    rows: list[tuple[str, int, int, int]] = [
        (".", root_stat.st_mode, root_stat.st_size, root_stat.st_mtime_ns)
    ]
    # Sequential on purpose: the sparse request tree is small and this walk is
    # also held under the writer lease, where no worker pool belongs.
    for dirpath, dirnames, filenames in os.walk(
        workspace, followlinks=False, onerror=_raise
    ):
        base = Path(dirpath)
        for name in (*dirnames, *filenames):
            entry = base / name
            stat = os.lstat(entry)
            rows.append(
                (
                    entry.relative_to(workspace).as_posix(),
                    stat.st_mode,
                    stat.st_size,
                    stat.st_mtime_ns,
                )
            )
    rows.sort()
    return hashlib.sha256(
        json.dumps(rows, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _untouched_no_candidate_worktree_proof(
    repo: Path, workspace: Path, workspace_metadata: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Prove a present request worktree carries no content change (NF-01160).

    The trust anchor is the worktree's verified administrative record in
    ``repo``'s own common directory, and the content proof is promotion's own
    collector (``changed_paths``), so provisioning-seeded paths are judged by
    the recorded ``workspace_baseline``. ``git status --porcelain`` is
    deliberately not used: provisioning live-seeds ``.gitignore``, so real
    worktrees are stat-dirty while content-identical. An unseeded ignored
    ``.gitignore`` would hide itself and its siblings from the collector, so
    one refuses. Any doubt returns ``None``.
    """
    from . import worker_workspace as _ww

    if not isinstance(workspace_metadata, dict):
        return None
    if _workspace_has_link_component(repo, workspace):
        return None
    phase = "nf01160_untouched_proof"
    try:
        admin_dir = _ww._verified_worktree_admin_dir(repo, workspace)
        head = _ww._isolated_worktree_base_oid(repo, workspace)
        ws = _ww.WorkerWorkspace.from_metadata(dict(workspace_metadata))
        if (
            Path(ws.path).resolve() != workspace
            or Path(ws.repo).resolve() != repo
            or ws.base_oid != head
        ):
            return None
        git_prefix = [
            "git",
            "--git-dir",
            str(admin_dir),
            "--work-tree",
            str(workspace),
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=" + os.devnull,
        ]
        fingerprint = _worktree_stat_fingerprint(workspace)
        if _ww.changed_paths(ws, git_phase=phase, git_timeout=60) != []:
            return None
        ignored = _ww._run(
            [*git_prefix, "ls-files", "--others", "--ignored", "--exclude-standard", "-z"],
            cwd=admin_dir,
            timeout=60,
            phase=phase,
        )
        if ignored.returncode != 0:
            return None
        for relative in ignored.stdout.split("\x00"):
            if (
                relative
                and relative.rsplit("/", 1)[-1] == ".gitignore"
                and ws.workspace_baseline.get(relative)
                != _ww._hash_path(workspace / relative)
            ):
                return None
        ancestry = _ww._run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=" + os.devnull,
                "merge-base",
                "--is-ancestor",
                head,
                "HEAD",
            ],
            cwd=repo,
            timeout=60,
            phase=phase,
        )
        if ancestry.returncode != 0:
            return None
        if _worktree_stat_fingerprint(workspace) != fingerprint:
            return None
    except (
        _ww.WorkspaceError,
        _ww.GitCommandTimeout,
        OSError,
        ValueError,
        KeyError,
        TypeError,
    ):
        return None
    return {
        "schema_id": "aiworkhub.untouched_no_candidate_worktree_proof.v1",
        "repo": str(repo),
        "workspace": str(workspace),
        "admin_dir": str(admin_dir),
        "head_oid": head,
        "tree_fingerprint": fingerprint,
    }


def _untouched_proof_still_holds(
    repo: Path, workspace: Path, proof: dict[str, Any] | None
) -> bool:
    """Re-check a pre-lease proof under the writer lease without spawning git."""
    from . import worker_workspace as _ww

    if (
        not isinstance(proof, dict)
        or proof.get("repo") != str(repo)
        or proof.get("workspace") != str(workspace)
        or not isinstance(proof.get("head_oid"), str)
        or not isinstance(proof.get("tree_fingerprint"), str)
    ):
        return False
    if _workspace_has_link_component(repo, workspace):
        return False
    try:
        head = _ww._isolated_worktree_base_oid(repo, workspace)
        fingerprint = _worktree_stat_fingerprint(workspace)
    except (_ww.WorkspaceError, OSError, ValueError):
        return False
    return head == proof["head_oid"] and fingerprint == proof["tree_fingerprint"]


def _pre_lease_untouched_no_candidate_proof(
    root: str | Path, db_path: Path, task_id: str
) -> dict[str, Any] | None:
    """Run the untouched-worktree proof before the lease, only when it applies.

    Applies only to a no-candidate terminal failure whose worktree is present;
    every other card (and an absent worktree) runs no git at all.
    """
    try:
        conn = _connect(db_path, readonly=True)
        try:
            row = conn.execute(
                "SELECT card_json FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
        finally:
            conn.close()
        card = json.loads(str(row["card_json"] or "{}")) if row is not None else None
    except (sqlite3.Error, OSError, json.JSONDecodeError):
        return None
    if not isinstance(card, dict):
        return None
    failure = card.get("terminal_failure")
    if not isinstance(failure, dict):
        return None
    evidence = failure.get("evidence")
    if (
        str(failure.get("substatus") or "").strip()
        not in _NO_CANDIDATE_RECOVERY_SUBSTATUSES
        or not isinstance(evidence, dict)
        or evidence.get("changed_paths") not in (None, [])
        or evidence.get("changed_path_hashes") not in (None, {})
    ):
        return None
    request_id = str(failure.get("request_id") or "").strip()
    if len(request_id) != 32 or any(ch not in "0123456789abcdef" for ch in request_id):
        return None
    try:
        repo = Path(root).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    workspace = _request_worktree_path(repo, request_id)
    if not workspace.exists() and not workspace.is_symlink():
        return None
    workspace_metadata = evidence.get("workspace")
    return _untouched_no_candidate_worktree_proof(
        repo,
        workspace,
        workspace_metadata if isinstance(workspace_metadata, dict) else None,
    )


def _clean_root_no_candidate_failure_authority(
    root: str | Path,
    task_id: str,
    *,
    card: dict[str, Any],
    terminal_review: dict[str, Any],
    terminal_runner: str,
    untouched_proof: dict[str, Any] | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Authenticate one terminal provider failure that produced no candidate.

    This is deliberately narrower than retained-candidate recovery: it applies
    only when the terminal event is the card's exact event, no candidate
    metadata or bytes exist, and the request worktree is absent -- or present
    but proven untouched by ``untouched_proof`` (NF-2026-01160), re-checked
    here under the writer lease.
    """

    recorded_failure = card.get("terminal_failure")
    if recorded_failure != terminal_review:
        return False, "retained_terminal_candidate_event_mismatch", {}

    claim_epoch = terminal_review.get("claim_epoch")
    if (
        type(claim_epoch) is not int
        or claim_epoch < 1
        or type(card.get("claim_epoch")) is not int
        or card.get("claim_epoch") != claim_epoch
    ):
        return False, "retained_terminal_candidate_claim_epoch_invalid", {}

    evidence = terminal_review.get("evidence")
    if not isinstance(evidence, dict):
        return False, "clean_root_no_candidate_evidence_invalid", {}

    # Any candidate-bearing evidence belongs to the existing hash-pinned path.
    # Returning not_applicable lets that path validate it without weakening it.
    # NF-2026-01160: workspace metadata naming this request's own, still
    # present worktree is not a candidate (the hash-pinned path refuses empty
    # changed_paths); it is what the untouched-worktree proof judges.
    if (
        evidence.get("changed_paths") not in (None, [])
        or evidence.get("changed_path_hashes") not in (None, {})
        or evidence.get("python_candidate_authority") not in (None, {})
        or (
            evidence.get("workspace") not in (None, {})
            and not _is_present_request_worktree_metadata(
                root, terminal_review, evidence.get("workspace")
            )
        )
    ):
        return False, "clean_root_no_candidate_not_applicable", {}

    request_id = str(terminal_review.get("request_id") or "").strip()
    terminal_substatus = str(terminal_review.get("substatus") or "").strip()
    required_outputs = evidence.get("required_outputs")
    if (
        len(request_id) != 32
        or any(ch not in "0123456789abcdef" for ch in request_id)
        or evidence.get("request_id") != request_id
        or card.get("launch_request_id") != request_id
        or card.get("task_id") != task_id
        or not isinstance(card.get("allowed_writes"), list)
        or not card.get("allowed_writes")
        or str(card.get("runner") or "") != str(terminal_review.get("runner") or "")
        or str(terminal_review.get("runner") or "") != terminal_runner
        or terminal_substatus not in _NO_CANDIDATE_RECOVERY_SUBSTATUSES
        or str(card.get("terminal_substatus") or "") != terminal_substatus
        or not isinstance(required_outputs, list)
        or any(
            not isinstance(item, dict)
            or item.get("missing") is not True
            or item.get("sha256") not in (None, "")
            or item.get("bytes") is not None
            for item in required_outputs
        )
    ):
        return False, "clean_root_no_candidate_identity_invalid", {}

    request_identity = evidence.get("request_identity")
    if request_identity not in (None, {}):
        if (
            not isinstance(request_identity, dict)
            or request_identity.get("request_id") != request_id
            or request_identity.get("task_id") != task_id
        ):
            return False, "clean_root_no_candidate_identity_invalid", {}

    for pid_key in (
        "pid",
        "provider_pid",
        "supervisor_pid",
        "stall_supervisor_pid",
    ):
        raw_pid = evidence.get(pid_key)
        if type(raw_pid) is not int or raw_pid <= 0:
            continue
        # NF-2026-00031: never os.kill(pid, 0). On Windows it is
        # GenerateConsoleCtrlEvent(CTRL_C_EVENT, pid): WinError 87 for an exited
        # pid, and with no console it falls through to TerminateProcess(pid, 0).
        if process_is_alive(raw_pid):
            return False, "retained_terminal_candidate_process_live", {}

    try:
        expected_repo = Path(root).resolve(strict=True)
        expected_workspace = _request_worktree_path(expected_repo, request_id)
    except (OSError, RuntimeError, ValueError):
        return False, "clean_root_no_candidate_repo_invalid", {}
    request_repo = (
        request_identity.get("repo")
        if isinstance(request_identity, dict)
        else None
    )
    if (
        evidence.get("repo") not in (None, "", str(expected_repo))
        or request_repo not in (None, "", str(expected_repo))
    ):
        return False, "clean_root_no_candidate_identity_invalid", {}
    authority: dict[str, Any] = {
        "schema_id": "aiworkhub.clean_root_no_candidate_authority.v1",
        "predecessor_request_id": request_id,
        "predecessor_claim_epoch": claim_epoch,
        "changed_path_hashes": {},
        "missing_workspace": str(expected_workspace),
        "repo": str(expected_repo),
        "terminal_substatus": terminal_substatus,
        "recovery_mode": "clean_root_no_candidate_terminal_failure",
    }
    if expected_workspace.exists() or expected_workspace.is_symlink():
        # NF-2026-01160: a launch that exited before doing any work leaves its
        # worktree behind. It is admitted only with a pre-lease content proof
        # whose anchor (link-free path, same verified HEAD, same stat
        # fingerprint) still holds now; a worktree with any change never
        # carries such a proof.
        if not _untouched_proof_still_holds(
            expected_repo, expected_workspace, untouched_proof
        ):
            return False, "clean_root_no_candidate_workspace_still_available", {}
        assert untouched_proof is not None
        # The v1 key set is kept: the worktree is present, so nothing is missing.
        authority["missing_workspace"] = None
        authority["untouched_workspace"] = str(expected_workspace)
        authority["untouched_worktree_proof"] = dict(untouched_proof)

    return True, "authenticated", authority


def _no_candidate_rework_predecessor(
    task_id: str, card: Mapping[str, Any], authority: Mapping[str, Any]
) -> dict[str, Any]:
    """Descriptor of a predecessor that produced no candidate (empty hashes).

    The single owner shared by the explicit clean-root escape and the clean
    root derived from a no-candidate predecessor (NF-2026-02704).
    """

    return {
        "schema_id": "aiworkhub.rework_predecessor.v1",
        "request_id": authority["predecessor_request_id"],
        "task_id": task_id,
        "repo": authority["repo"],
        "claim_epoch": authority["predecessor_claim_epoch"],
        "allowed_writes": list(card.get("allowed_writes") or ()),
        "changed_paths": [],
        "changed_path_hashes": {},
    }


# Mirrors HOST_LANE_RETRYABLE_STATES in process_launcher_validation.py (not
# imported directly: task_store is a lower layer and must not depend on the
# launcher's validation-gate module).
_HOST_LANE_RETRYABLE_SUBSTATUSES = frozenset({"validation_failed", "finalize_failed"})


def retry_finalize_failed(
    root: str | Path,
    task_id: str,
    *,
    runner: str,
    request_id: str,
    actor: str = "codex",
    host_lane: bool = False,
    supervisor_lost: bool = False,
) -> tuple[bool, str]:
    """Re-enter processing for the same retained finalization attempt only.

    This is deliberately narrower than rework recovery: it never increments
    the claim epoch, creates a new provider attempt, or changes task identity.
    The exact blocked request is restored solely so the trusted coordinator
    can re-run deterministic finalization against its retained workspace.
    Besides ``finalize_failed``, only the explicitly operational
    ``validation_exec_scratch_unavailable`` validation failure is eligible;
    ordinary product/test failures remain terminal and require rework.
    ``scope_rejected`` is eligible too: the re-run repeats the scope check on
    the same retained workspace, so it passes only when the delta is now in
    scope and otherwise ends ``scope_rejected`` again (NF-2026-01345).
    When ``host_lane`` is true, ``validation_failed`` and ``finalize_failed``
    are additionally eligible outright, matching the launcher's host-lane
    retry gate (NF-2026-01486).
    ``supervisor_lost`` (NF-2026-03384) additionally admits ``process_lost`` and
    ``worker_failed``; only the launcher sets it, after proving the worker's exit
    was never observed because its supervisor is gone.
    """
    _readiness, db_path = _require_ready(root)
    # Serialized on the same lease as the terminal transitions it reverses: it
    # is the coordinator's re-entry into an episode a supervisor process just
    # terminalized, so the two write the same row from different processes.
    # ``_begin_immediate`` keeps the whole eligibility check -- runner, status,
    # request id, terminal record and evidence -- inside the transaction whose
    # ``card_json`` CAS enforces it.
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT runner, status, worker_status, claimed_by, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_not_found"
        if str(row["runner"] or "") != runner:
            return False, "runner_mismatch"
        current_status = canonical_status(dict(row))
        if current_status not in {"blocked", "review"}:
            return False, f"not_finalize_failed_terminal:current={current_status}"
        raw_card_json = str(row["card_json"] or "{}")
        try:
            card = json.loads(raw_card_json)
        except json.JSONDecodeError:
            return False, "card_json_invalid"
        if not isinstance(card, dict):
            return False, "card_json_not_dict"
        if str(card.get("launch_request_id") or "") != request_id:
            return False, "launch_request_mismatch"
        terminal_record = (
            card.get("terminal_failure") or card.get("terminal_review")
            if current_status == "blocked"
            else card.get("terminal_review")
        )
        if not isinstance(terminal_record, dict):
            return False, "finalize_failed_terminal_record_missing"
        terminal_substatus = str(terminal_record.get("substatus") or "")
        evidence = terminal_record.get("evidence")
        if not isinstance(evidence, dict):
            return False, "terminal_failure_evidence_missing"
        evidence_error = str(evidence.get("error") or "")
        retryable_validation_failure = (
            terminal_substatus == "validation_failed"
            and (
                evidence_error.startswith("validation_exec_scratch_unavailable:")
                or evidence_error.startswith(
                    "validation_failed:validation_exec_scratch_unavailable:"
                )
            )
        )
        if (
            terminal_substatus not in {"finalize_failed", "scope_rejected"}
            and not retryable_validation_failure
            and not (
                host_lane and terminal_substatus in _HOST_LANE_RETRYABLE_SUBSTATUSES
            )
            and not (
                supervisor_lost and terminal_substatus in {"process_lost", "worker_failed"}
            )
        ):
            return False, "terminal_substatus_not_retryable_finalization_failure"
        evidence_request_id = str(
            evidence.get("request_id")
            or (evidence.get("request_identity") or {}).get("request_id")
            or ""
        )
        if evidence_request_id and evidence_request_id != request_id:
            return False, "terminal_failure_request_mismatch"

        now = datetime.now(timezone.utc).isoformat()
        card["status"] = "processing"
        card["worker_status"] = "claimed"
        card["claimed_by"] = runner
        card["finalization_retry"] = {
            "request_id": request_id,
            "actor": actor,
            "authorized_at": now,
            "provider_relaunch": False,
            "source_substatus": terminal_substatus,
        }
        card.pop("blocker_reason", None)
        source_worker_status = str(row["worker_status"] or "")
        cur = conn.execute(
            "UPDATE tasks SET status='processing', worker_status='claimed', "
            "claimed_by=?, completed_at=NULL, updated_at=?, card_json=? "
            "WHERE task_id=? AND status=? AND worker_status=? AND card_json=?",
            (
                runner,
                now,
                json.dumps(card, ensure_ascii=False, sort_keys=True),
                task_id,
                str(row["status"] or ""),
                source_worker_status,
                raw_card_json,
            ),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False, "finalization_retry_transition_conflict"
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'finalization_retry_started', ?, ?, ?)",
            (
                task_id,
                actor,
                json.dumps(
                    {
                        "request_id": request_id,
                        "provider_relaunch": False,
                    },
                    sort_keys=True,
                ),
                now,
            ),
        )
        conn.commit()
        return True, "processing"


# Closed vocabulary of the retained terminal candidate identity checks, in
# evaluation order: recover_blocked_rework refuses with
# "retained_terminal_candidate_identity_invalid:<name>" for the first failure.
RETAINED_TERMINAL_IDENTITY_CHECKS = (
    "evidence",
    "no_candidate",
    "request_identity",
    "workspace",
    "changed_paths",
    "changed_path_hashes",
    "changed_path_hashes_paths",
    "allowed_writes",
    "allowed_writes_empty",
    "authority",
    "authority_workspace",
    "authority_schema",
    "authority_hashes",
    "evidence_request_id",
    "terminal_request_id",
    "launch_request_id",
    "task_id",
    "runner",
    "terminal_runner",
    "topic",
    "repo",
    "claim_epoch_type",
    "claim_epoch",
    "identity_allowed_writes",
    "base_oid",
    "parent_baseline",
    "workspace_request_id",
    "workspace_allowed_writes",
    "request_id",
)

# NF-2026-02704: the one refusal a no-candidate predecessor produces, and the
# marker a clean root derived from it carries on its authorization record.
NO_CANDIDATE_IDENTITY_REFUSAL = (
    f"retained_terminal_candidate_identity_invalid:{RETAINED_TERMINAL_IDENTITY_CHECKS[1]}"
)
CLEAN_ROOT_DERIVED_NO_CANDIDATE = "derived:no_candidate"


def _terminal_failure_supersedes_predecessor(
    terminal_failure: dict[str, object],
    retained_predecessor: dict[str, object],
) -> bool:
    """True only when ``terminal_failure`` is provably from a strictly later
    claim epoch than ``retained_predecessor``.

    A later timed_out/cancelled run seals a new rework delta under a newer
    claim epoch than the predecessor retained from the earlier episode; that
    newer delta must replace the stale predecessor instead of being shadowed
    by it (NF-2026-00515).  A predecessor without a trustworthy claim epoch
    (for example a reviewer-pinned workspace) is never superseded by failure
    history.  A later failure with no candidate (for example a cancel before
    any output) never supersedes a sealed predecessor (NF-2026-01516).  The
    same rule decides when a later terminal_review does (NF-2026-01519).
    """
    predecessor_epoch = retained_predecessor.get("claim_epoch")
    failure_epoch = terminal_failure.get("claim_epoch")
    evidence = terminal_failure.get("evidence")
    has_candidate_evidence = isinstance(evidence, dict) and (
        bool(evidence.get("changed_paths"))
        or bool(evidence.get("changed_path_hashes"))
        or bool(evidence.get("python_candidate_authority"))
    )
    return (
        has_candidate_evidence
        and type(failure_epoch) is int
        and failure_epoch > 0
        and type(predecessor_epoch) is int
        and predecessor_epoch > 0
        and failure_epoch > predecessor_epoch
    )


# NF-2026-02843: the newest terminal_review cannot be parsed, so whether it
# supersedes the retained predecessor is unknown.
REPLAY_SUPERSEDING_REVIEW_UNREADABLE_REASON = (
    "validation_replay_superseding_review_unreadable"
)


def _replay_superseding_review(
    conn: sqlite3.Connection, task_id: str, predecessor: object
) -> tuple[sqlite3.Row, dict[str, Any]] | None:
    """The newest terminal_review when it supersedes a replay's ``predecessor``.

    NF-2026-02843: the one selection rule behind the request a validation-only
    replay binds, shared by the store and core's predecessor-gate check.
    Raises ``TaskStoreError`` when that review is unreadable: it may be the
    superseding one, so the stale predecessor must not be bound instead.
    """
    if not isinstance(predecessor, dict):
        return None
    row = conn.execute(
        "SELECT runner, payload_json, created_at FROM task_events "
        "WHERE task_id=? AND event='terminal_review' ORDER BY rowid DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    review = _readable_terminal_review(row["payload_json"])
    if not _terminal_failure_supersedes_predecessor(review, predecessor):
        return None
    return row, review


def _readable_terminal_review(payload: object) -> dict[str, Any]:
    """A terminal_review payload as a dict, or the named unreadable refusal."""
    try:
        review = json.loads(str(payload or ""))
    except json.JSONDecodeError as exc:
        raise TaskStoreError(REPLAY_SUPERSEDING_REVIEW_UNREADABLE_REASON) from exc
    if not isinstance(review, dict):
        raise TaskStoreError(REPLAY_SUPERSEDING_REVIEW_UNREADABLE_REASON)
    return review


def _replay_preparation_refusal(db_path: Path, task_id: str, fallback: str) -> str:
    """Name a validation-only replay's pre-lease refusal by its root cause.

    NF-2026-02843: the shared preparation also parses the newest
    terminal_review, so an unreadable one used to surface as a collapsed
    artifact error; it is the review the replay may have to bind.
    """
    try:
        conn = _connect(db_path, readonly=True)
        try:
            row = conn.execute(
                "SELECT payload_json FROM task_events WHERE task_id=? "
                "AND event='terminal_review' ORDER BY rowid DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return fallback
    if row is None:
        return fallback
    try:
        _readable_terminal_review(row["payload_json"])
    except TaskStoreError as exc:
        return str(exc)
    return fallback


def validation_replay_bound_request_id(
    root: str | Path, task_id: str, card: Mapping[str, Any]
) -> str:
    """The request id a validation-only replay of ``card`` will bind, or ``""``.

    Read-only: the superseding review's request when there is one, otherwise
    the retained predecessor's.  The store re-evaluates it under its lease.
    """
    predecessor = card.get("rework_predecessor")
    if not isinstance(predecessor, dict):
        return ""
    _readiness, db_path = _require_ready(root)
    try:
        conn = _connect(db_path, readonly=True)
        try:
            superseding = _replay_superseding_review(conn, task_id, predecessor)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise TaskStoreError(f"validation_replay_binding_unreadable:{exc}") from exc
    bound = predecessor if superseding is None else superseding[1]
    return str(bound.get("request_id") or "").strip()


def _attested_terminal_block(
    card: Mapping[str, Any], terminal_event: str, terminal_review: dict[str, Any]
) -> dict[str, Any] | None:
    """The card's full terminal block when it attests ``terminal_review``.

    NF-2026-02106: a terminal_review event row stores its bulky evidence blocks
    as identities of the card's full blocks, so the attestation is the card
    block bounded the same way.  None when the card does not attest the event.
    """
    card_terminal = card.get(terminal_event)
    if card_terminal == terminal_review:
        return terminal_review
    from . import task_store_compaction  # local import: cycle-safe

    if (
        terminal_event == "terminal_review"
        and isinstance(card_terminal, dict)
        and task_store_compaction.bound_event_payload("terminal_review", card_terminal)
        == terminal_review
    ):
        return dict(card_terminal)
    return None


def _os_failure_names_its_operation(function: Callable[..., Any]) -> Callable[..., Any]:
    """Re-raise an escaping ``OSError`` as a ``TaskStoreError`` naming what failed.

    NF-2026-00031: recovery once answered only ``[WinError 87] The parameter is
    incorrect``, which names none of its many filesystem and process calls.
    The innermost frame in this package names the operation, the error's own
    ``filename`` the path; the original stays chained as ``__cause__``.
    """

    @functools.wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return function(*args, **kwargs)
        except OSError as exc:
            package = Path(__file__).parent
            frame = [
                entry
                for entry in traceback.extract_tb(exc.__traceback__)
                if Path(entry.filename).parent == package
            ][-1]
            raise TaskStoreError(
                f"{function.__name__}_os_error:"
                f"operation={frame.name}:{frame.lineno}:{(frame.line or '').strip()};"
                f"path={exc.filename!r};error={exc}"
            ) from exc

    return wrapped


def _collected_terminal_rework_delta(
    repo: Path,
    task_id: str,
    request_id: str,
    claim_epoch: int,
    descriptor: object,
    changed_hashes: dict[str, Any],
    allowed_writes: list[str],
) -> tuple[dict[str, Any] | None, str]:
    """Authenticate the sealed delta standing in for a collected candidate.

    NF-2026-00594: once retention removes a timed-out candidate's worktree,
    the content-addressed delta sealed at termination is its only copy.  The
    descriptor must bind this exact repo, task, request and claim epoch to an
    intact, non-symlinked artifact directly beneath the runtime's
    ``rework_deltas`` directory, and the packet must hold exactly the
    terminal's hash-pinned changed paths.  The verifier is the one the
    successor materializes through, so recovery never accepts bytes the
    successor would refuse; any mismatch fails closed before the card moves.
    """
    from . import worker_workspace

    if not isinstance(descriptor, dict):
        return None, "retained_terminal_candidate_delta_invalid"
    fields = {
        "rework_delta": dict(descriptor),
        "delta_artifact": {
            "path": descriptor.get("artifact_path"),
            "digest": descriptor.get("artifact_sha256"),
        },
    }
    try:
        artifact_dir = worker_workspace.configured_runtime_root(repo) / "rework_deltas"
        verified = (
            type(descriptor.get("claim_epoch")) is int
            and not artifact_dir.is_symlink()
            and Path(str(descriptor.get("artifact_path") or "")).parent == artifact_dir
            and worker_workspace.has_verified_rework_delta(
                {
                    "request_id": request_id,
                    "task_id": task_id,
                    "claim_epoch": claim_epoch,
                    **fields,
                },
                authority_repo=repo,
            )
        )
    except (OSError, ValueError, worker_workspace.WorkspaceError):
        verified = False
    if not verified:
        return None, "retained_terminal_candidate_delta_unverified"
    try:
        worker_workspace.verify_rework_delta_artifact(
            fields["delta_artifact"],
            repo,
            request_id,
            task_id,
            claim_epoch,
            changed_hashes,
            tuple(allowed_writes),
        )
    except (OSError, ValueError, worker_workspace.WorkspaceError):
        return None, "retained_terminal_candidate_delta_mismatch"
    return fields, ""


def _replay_configured_root_has_symlink_component(
    expected_repo: Path,
    configured_root: Path,
    request_id: str,
) -> bool:
    """True when the configured worktree root or a component under it is a symlink.

    Checks walk that root, not the historical repo-local worktrees chain.
    An in-repo root still checks each component from the repository down to
    the root, so a symlink on that path fails closed.
    """
    components: list[Path] = []
    try:
        relative = configured_root.relative_to(expected_repo)
    except ValueError:
        relative = None
    if relative is not None:
        cursor = expected_repo
        for part in relative.parts:
            cursor = cursor / part
            components.append(cursor)
    else:
        components.append(configured_root)
    cursor = configured_root
    for part in (request_id, "worktree"):
        cursor = cursor / part
        components.append(cursor)
    for component in components:
        try:
            if component.is_symlink():
                return True
        except OSError:
            return True
    return False


def _validation_only_replay_configured_workspace_rejected(
    expected_repo: Path,
    request_id: str,
    resolved_workspace: Path,
) -> bool:
    """True unless the predecessor is exactly the configured isolated worktree.

    configured_worktree_root is the only accepted root.  On Windows that root
    is the repository-namespaced temp directory, so the historical
    repo/.aiworkhub/runtime/worktrees/<request_id>/worktree path is not valid
    there.  A workspace outside the configured root fails closed.
    """
    from . import worker_workspace

    if (
        not request_id
        or request_id in {".", ".."}
        or "/" in request_id
        or "\\" in request_id
    ):
        return True
    try:
        configured_root = worker_workspace.configured_worktree_root(expected_repo)
        expected_workspace = configured_root / request_id / "worktree"
        if expected_workspace.relative_to(configured_root).parts != (
            request_id,
            "worktree",
        ):
            return True
        expected_resolved = expected_workspace.resolve(strict=False)
    except (OSError, RuntimeError, ValueError, worker_workspace.WorkspaceError):
        return True
    if (
        resolved_workspace != expected_workspace
        and resolved_workspace != expected_resolved
    ):
        return True
    try:
        observed = resolved_workspace.relative_to(configured_root)
    except ValueError:
        return True
    if observed.parts != (request_id, "worktree"):
        return True
    return _replay_configured_root_has_symlink_component(
        expected_repo, configured_root, request_id
    )


def apply_validation_amendment(card: dict[str, Any], commands: list[str]) -> list[str]:
    """Append new validation commands (deduped) and a matching role in place."""
    if not commands:
        return []
    validation = card.get("validation")
    validation_list = list(validation) if isinstance(validation, list) else []
    seen = set(validation_list)
    roles = card.get("validation_roles")
    roles_is_list = isinstance(roles, list)
    roles_list = list(roles) if roles_is_list else []
    applied: list[str] = []
    for command in commands:
        if command in seen:
            continue
        seen.add(command)
        validation_list.append(command)
        if roles_is_list:
            roles_list.append("generic")
        applied.append(command)
    from . import task_templates
    if len(validation_list) > task_templates.MAX_PATHS_PER_FIELD:
        raise ValueError("validation_amendment_exceeds_limit")
    if applied:
        card["validation"] = validation_list
        if roles_is_list:
            card["validation_roles"] = roles_list
    return applied


VALIDATION_AMENDMENT_MODES: tuple[str, ...] = ("append", "replace", "remove")


def apply_validation_amendment_mode(
    card: dict[str, Any],
    commands: list[str],
    *,
    mode: str = "append",
    roles: list[str] | None = None,
) -> list[str]:
    """Apply a validation amendment in ``mode`` (NF-2026-01984).

    ``append`` is exactly :func:`apply_validation_amendment`.  ``replace``
    makes ``commands`` the card's whole validation list, with ``roles``
    aligned one-to-one (required when the card carries ``validation_roles``);
    ``remove`` drops each exact existing command and the role at its index.
    Both re-run ``quality_evidence.normalize_behavioral_contract`` -- the
    work_kind role gate task_create uses -- on the result, assign no card key
    before every check passed, and append a ``validation_amendments`` history
    entry (mode, before, after, at).  Returns the installed (replace) or
    removed (remove) commands; every refusal raises ValueError naming its cause.
    """
    if mode not in VALIDATION_AMENDMENT_MODES:
        raise ValueError("validation_amendment_mode_invalid")
    if mode == "append":
        if roles:
            raise ValueError("validation_amendment_roles_invalid")
        return apply_validation_amendment(card, commands)
    from . import quality_evidence, task_templates

    validation = card.get("validation")
    before = list(validation) if isinstance(validation, list) else []
    existing_roles = card.get("validation_roles")
    roles_is_list = isinstance(existing_roles, list)
    new_roles: list[str] | None
    if mode == "replace":
        if len(set(commands)) != len(commands):
            raise ValueError("validation_amendment_duplicate_command")
        if roles is None:
            if roles_is_list:
                raise ValueError("validation_amendment_roles_invalid")
            new_roles = None
        else:
            new_roles = list(roles)
            if len(new_roles) != len(commands):
                raise ValueError("validation_amendment_roles_invalid")
            # The same role parser task_create uses, so every (possibly
            # combined) role create accepts for the work_kind is accepted here.
            for role in new_roles:
                try:
                    quality_evidence.validation_role_parts(role)
                except ValueError:
                    raise ValueError("validation_amendment_roles_invalid") from None
        after = list(commands)
        changed = list(commands)
    else:  # remove
        if roles is not None:
            raise ValueError("validation_amendment_roles_invalid")
        targets = list(dict.fromkeys(commands))
        if any(command not in before for command in targets):
            raise ValueError("validation_amendment_remove_unknown")
        drop = set(targets)
        keep = [index for index, command in enumerate(before) if command not in drop]
        after = [before[index] for index in keep]
        new_roles = (
            [existing_roles[index] for index in keep if index < len(existing_roles)]
            if roles_is_list
            else None
        )
        changed = targets
    if not after:
        raise ValueError("validation_amendment_empty_result")
    if len(after) > task_templates.MAX_PATHS_PER_FIELD:
        raise ValueError("validation_amendment_exceeds_limit")
    _kind, normalized_roles = quality_evidence.normalize_behavioral_contract(
        card.get("work_kind"), after, new_roles
    )
    history = card.get("validation_amendments")
    history_list = list(history) if isinstance(history, list) else []
    history_list.append({
        "mode": mode,
        "before": before,
        "after": list(after),
        "at": datetime.now(timezone.utc).isoformat(),
    })
    card["validation"] = after
    if new_roles is not None:
        card["validation_roles"] = normalized_roles
    card["validation_amendments"] = history_list
    return changed


def apply_allowed_writes_amendment(
    card: dict[str, Any],
    paths: list[str],
    *,
    actor: str,
    request_id: str,
) -> list[str]:
    """Add-only, deduped append to allowed_writes; records actor and request_id."""
    if not paths:
        return []
    allowed = card.get("allowed_writes")
    writes_list = list(allowed) if isinstance(allowed, list) else []
    seen = {_normalize_write_path(entry) for entry in writes_list}
    applied: list[str] = []
    for raw in paths:
        path = str(raw or "").strip()
        key = _normalize_write_path(path)
        if not key or key in seen:
            continue
        seen.add(key)
        writes_list.append(path)
        applied.append(path)
    from . import task_templates
    if len(writes_list) > task_templates.MAX_PATHS_PER_FIELD:
        raise ValueError("allowed_writes_amendment_exceeds_limit")
    _commit_path_amendment(
        card, "allowed_writes", writes_list, applied, actor=actor, request_id=request_id
    )
    return applied


def apply_read_first_amendment(
    card: dict[str, Any],
    paths: list[str],
    *,
    actor: str,
    request_id: str,
) -> list[str]:
    """Add-only append to read_first, deduped by exact string; records actor and request_id."""
    if not paths:
        return []
    existing = card.get("read_first")
    read_first_list = list(existing) if isinstance(existing, list) else []
    seen = set(read_first_list)
    applied: list[str] = []
    for raw in paths:
        path = str(raw or "").strip()
        if not path or path in seen:
            continue
        seen.add(path)
        read_first_list.append(path)
        applied.append(path)
    from . import task_templates
    if len(read_first_list) > task_templates.MAX_PATHS_PER_FIELD:
        raise ValueError("read_first_amendment_exceeds_limit")
    _commit_path_amendment(
        card, "read_first", read_first_list, applied, actor=actor, request_id=request_id
    )
    return applied


def apply_read_first_removal(card: dict[str, Any], entries: list[str]) -> list[str]:
    """Remove exactly ``entries`` (exact string) from read_first (NF-2026-02999).

    Raises ``ValueError("read_first_remove_not_on_card:<entry>")`` for an entry
    the card does not carry, before anything is changed, so a refused call
    leaves the card untouched. Returns the removed entries, deduplicated, in
    the order given.
    """
    if not entries:
        return []
    existing = card.get("read_first")
    current = list(existing) if isinstance(existing, list) else []
    targets = list(dict.fromkeys(str(raw or "").strip() for raw in entries))
    for entry in targets:
        if entry not in current:
            raise ValueError(f"read_first_remove_not_on_card:{entry[:240]}")
    drop = set(targets)
    card["read_first"] = [entry for entry in current if entry not in drop]
    return targets


def _append_amendment_history(
    card: dict[str, Any],
    field: str,
    entry: dict[str, Any],
    *,
    actor: str,
    request_id: str,
) -> None:
    """Append ``entry`` + actor/request_id/at to the card's ``<field>_amendments`` history."""
    history_key = f"{field}_amendments"
    history = card.get(history_key)
    history_list = list(history) if isinstance(history, list) else []
    history_list.append({
        **entry,
        "actor": actor,
        "request_id": request_id,
        "at": datetime.now(timezone.utc).isoformat(),
    })
    card[history_key] = history_list


def _commit_path_amendment(
    card: dict[str, Any],
    field: str,
    merged: list[str],
    applied: list[str],
    *,
    actor: str,
    request_id: str,
) -> None:
    """Store ``merged`` under ``field`` and append a ``<field>_amendments`` history entry."""
    if not applied:
        return
    _append_amendment_history(
        card, field, {"paths": list(applied)}, actor=actor, request_id=request_id
    )
    card[field] = merged


def apply_immutable_inputs_amendment(
    card: dict[str, Any],
    paths: list[str],
    *,
    actor: str,
    request_id: str,
) -> list[str]:
    """NF-2026-02528: REPLACE immutable_inputs with ``paths`` (deduped, order kept).

    A rename must drop the old path, so the amendment is the new full list.
    The history entry keeps ``previous`` beside ``new``; an unchanged list
    writes nothing and returns ``[]``.
    """
    new_list: list[str] = []
    for raw in paths or []:
        path = str(raw or "").strip()
        if path and path not in new_list:
            new_list.append(path)
    if not new_list:
        return []
    from . import task_templates
    if len(new_list) > task_templates.MAX_PATHS_PER_FIELD:
        raise ValueError("immutable_inputs_amendment_exceeds_limit")
    existing = card.get("immutable_inputs")
    previous = [str(item) for item in existing] if isinstance(existing, list) else []
    if new_list == previous:
        return []
    _append_amendment_history(
        card,
        "immutable_inputs",
        {"previous": previous, "new": list(new_list)},
        actor=actor,
        request_id=request_id,
    )
    card["immutable_inputs"] = new_list
    return list(new_list)


def merged_host_commands(
    existing: Any, amendment: list[list[str]]
) -> tuple[list[list[str]], list[list[str]]]:
    """``(merged, applied)``: ``amendment`` appended to ``existing`` deduped by exact argv.

    The merged list goes back through the host-spec parser (shell operators,
    ``MAX_HOST_COMMANDS``, argv limits); its ``ValueError`` carries the reason.
    """
    from .host_validation_stage import card_host_fields

    merged = [list(argv) for argv in existing] if isinstance(existing, list) else []
    seen = {tuple(argv) for argv in merged}
    applied: list[list[str]] = []
    for argv in amendment:
        key = tuple(argv)
        if key in seen:
            continue
        seen.add(key)
        merged.append(list(argv))
        applied.append(list(argv))
    if applied:
        merged = card_host_fields(merged, None)["host_commands"]
    return merged, applied


def apply_host_commands_amendment(
    card: dict[str, Any],
    commands: list[list[str]],
    *,
    actor: str,
    request_id: str,
) -> list[list[str]]:
    """NF-2026-02528: additive deduped append to host_commands; host_sweep untouched."""
    if not commands:
        return []
    existing = card.get("host_commands")
    previous = [list(argv) for argv in existing] if isinstance(existing, list) else []
    merged, applied = merged_host_commands(existing, commands)
    if not applied:
        return []
    _append_amendment_history(
        card,
        "host_commands",
        {"previous": previous, "commands": applied},
        actor=actor,
        request_id=request_id,
    )
    card["host_commands"] = merged
    return applied


# NF-2026-02241: the card-history event of an add-only amendment of a card no
# request was ever launched for, and the event of an allowed_writes amendment an
# accept-time manager correction carried.
CARD_AMENDED_PENDING_EVENT = "card_amended_pending"
ALLOWED_WRITES_AMENDED_ON_ACCEPT_EVENT = "allowed_writes_amended_on_accept"
# NF-2026-02311: a manager cancelled a claimed/live launch so the card can be
# amended. The card records ``cancelled_launch = {request_id, reason,
# cancelled_at}``; ``_live_launch_request`` reads it as terminal evidence.
CANCELLED_LAUNCH_KEY = "cancelled_launch"
CARD_LAUNCH_CANCELLED_FOR_AMEND_EVENT = "card_launch_cancelled_for_amend"
# The ``unlaunched_pending_refusal`` codes a cancel-for-amend may clear; every
# other refusal (``card_archived`` first) stands even with the cancel flag.
CANCEL_FOR_AMEND_REFUSALS = frozenset(
    {"card_claimed", "card_already_launched", "card_not_pending:processing"}
)


def _live_launch_request(card: Mapping[str, Any]) -> bool:
    """True when the card's ``launch_request_id`` is not recorded as terminal.

    Read regardless of ``started_at``: a relaunch keeps the earlier launch's
    ``started_at``. A request is terminal only on the card's own evidence -- the
    reject (``rejection_disposition``), supersede (``rework_predecessor``) or
    manager cancel-for-amend (``cancelled_launch``, NF-2026-02311) that named
    it; no evidence means live (fail closed).
    """
    request_id = str(card.get("launch_request_id") or "").strip()
    if not request_id:
        return False
    for key in ("rejection_disposition", "rework_predecessor", CANCELLED_LAUNCH_KEY):
        record = card.get(key)
        if isinstance(record, Mapping) and str(record.get("request_id") or "").strip() == request_id:
            return False
    return True


def unlaunched_pending_refusal(row: Mapping[str, Any], card: Mapping[str, Any]) -> str:
    """Why this row is not an amendable pending card, else ``""``.

    Typed and ordered from the strongest fact: archived, then claimed (a worker
    holds it), then any non-pending lifecycle, then a pending card a launch is
    still live for (NF-2026-02283: ``_live_launch_request``, the current state,
    never launch history -- a card back to pending and unclaimed after a reject
    or supersede, its every request terminal, is amendable).
    """
    if str(row.get("archived_at") or "").strip():
        return "card_archived"
    worker_status = str(row.get("worker_status") or "").strip().lower()
    if str(row.get("claimed_by") or "").strip() or worker_status in {"claimed", "in_progress"}:
        return "card_claimed"
    state = canonical_status(dict(row))
    if state != "pending" or str(row.get("status") or "").strip().lower() != "pending":
        return f"card_not_pending:{state}"
    if _live_launch_request(card):
        return "card_already_launched"
    return ""


def _load_card_for_update(
    conn: sqlite3.Connection, task_id: str
) -> tuple[sqlite3.Row | None, str, dict[str, Any] | None, str]:
    """``(row, preimage, card, refusal)`` for one task inside an open transaction."""
    row = conn.execute(
        "SELECT status, worker_status, claimed_by, started_at, archived_at, card_json "
        "FROM tasks WHERE task_id=?",
        (task_id,),
    ).fetchone()
    if row is None:
        return None, "", None, "task_not_found"
    preimage = str(row["card_json"] or "{}")
    try:
        card = json.loads(preimage)
    except json.JSONDecodeError:
        return row, preimage, None, "card_json_invalid"
    if not isinstance(card, dict):
        return row, preimage, None, "card_json_not_dict"
    return row, preimage, card, ""


def _commit_card_update(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    preimage: str,
    card: dict[str, Any],
    event: str,
    actor: str,
    payload: Mapping[str, Any],
    now: str,
) -> bool:
    """Compare-and-swap ``card_json`` over its preimage and record ``event``."""
    cur = conn.execute(
        "UPDATE tasks SET card_json=?, updated_at=? WHERE task_id=? AND card_json=?",
        (json.dumps(card, ensure_ascii=False, sort_keys=True), now, task_id, preimage),
    )
    if cur.rowcount != 1:
        conn.rollback()
        return False
    conn.execute(
        "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (task_id, event, actor, json.dumps(dict(payload), sort_keys=True), now),
    )
    conn.commit()
    return True


CANCEL_WOULD_DROP_SEALED_DELTA = "cancel_would_drop_sealed_delta"


def _cancelled_launch_predecessor(
    conn: sqlite3.Connection,
    root: str | Path,
    task_id: str,
    card: Mapping[str, Any],
    request_id: str,
    committed_drift_proof: Mapping[tuple[str, str], str],
) -> tuple[dict[str, Any] | None, str]:
    """The predecessor a cancel-for-amend pins for ``request_id`` (NF-2026-02807).

    ``(None, "")`` when the card's ``terminal_review`` is not this request's or
    carries no ``changed_path_hashes``: nothing is sealed, nothing is kept.
    Otherwise the newest ``terminal_review`` event must attest the card's
    record (as ``recover_blocked_rework`` requires) and names the runner, and
    the descriptor comes only from ``retained_terminal_rework_predecessor``;
    ``(None, reason)`` names the first check that failed. Spawns nothing.
    """
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    hashes = evidence.get("changed_path_hashes") if isinstance(evidence, Mapping) else None
    if (
        not isinstance(terminal, Mapping)
        or str(terminal.get("request_id") or "").strip() != request_id
        or not isinstance(hashes, Mapping)
        or not hashes
    ):
        return None, ""
    from . import task_store_compaction  # local import: cycle-safe

    try:
        row = conn.execute(
            "SELECT runner, payload_json FROM task_events "
            "WHERE task_id=? AND event='terminal_review' ORDER BY rowid DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if row is None:
            return None, "retained_terminal_candidate_event_missing"
        payload = json.loads(str(row["payload_json"] or "{}"))
        if payload != dict(terminal) and payload != task_store_compaction.bound_event_payload(
            "terminal_review", dict(terminal)
        ):
            return None, "retained_terminal_candidate_event_mismatch"
        predecessor, reason = retained_terminal_rework_predecessor(
            root,
            task_id,
            card,
            terminal_event="terminal_review",
            terminal_review=dict(terminal),
            terminal_runner=str(row["runner"] or ""),
            committed_drift_proof=committed_drift_proof,
        )
    except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        return None, f"predecessor_pin_failed:{type(exc).__name__}"
    if predecessor is None:
        return None, reason or "retained_terminal_candidate_invalid"
    return predecessor, ""


def cancel_for_amend_sealed_delta_refusal(
    root: str | Path, task_id: str, request_id: str
) -> str:
    """Read-only, before any cancel: why cancelling would drop a sealed delta, else ``""``.

    ``manager_card_amend`` asks this before it cancels ``request_id``, so a
    retained candidate with a non-empty delta whose predecessor descriptor
    cannot be authenticated refuses with nothing cancelled (NF-2026-02807);
    ``return_cancelled_launch_to_pending`` re-decides it under its lease.
    """
    wanted = str(request_id or "").strip()
    _readiness, db_path = _require_ready(root)
    drift_proof = _pre_lease_committed_drift_proof(root, db_path, task_id, status=None)
    conn = _connect(db_path, readonly=True)
    try:
        row = conn.execute(
            "SELECT card_json FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        try:
            card = json.loads(str(row["card_json"] or "{}")) if row is not None else None
        except ValueError:
            card = None
        if not isinstance(card, dict):
            # The lease below refuses an unreadable card by name.
            return ""
        _predecessor, reason = _cancelled_launch_predecessor(
            conn, root, task_id, card, wanted, drift_proof
        )
    finally:
        conn.close()
    return reason


def return_cancelled_launch_to_pending(
    root: str | Path,
    task_id: str,
    *,
    actor: str,
    request_id: str,
    reason: str,
) -> tuple[bool, str, dict[str, Any]]:
    """Return a card whose launch the manager cancelled to pending (NF-2026-02311).

    The caller has already cancelled ``request_id`` and seen a terminal
    process state. Inside one immediate transaction with a ``card_json``
    compare-and-swap, this re-decides eligibility -- the card's refusal must
    still be one of ``CANCEL_FOR_AMEND_REFUSALS`` and its ``launch_request_id``
    must still be ``request_id`` -- then sets status pending, worker_status
    unclaimed, clears the claim, and records ``cancelled_launch = {request_id,
    reason, cancelled_at}`` so ``_live_launch_request`` reads that request as
    terminal. Returns ``(ok, reason, detail)``; ``reason`` is
    ``returned_to_pending`` on success, otherwise the named refusal
    (``launch_request_changed`` when the card now names another request).

    NF-2026-02807: when the card's ``terminal_review`` belongs to
    ``request_id`` and carries a retained candidate (non-empty
    ``changed_path_hashes``), the same transaction pins
    ``card["rework_predecessor"]`` built by ``retained_terminal_rework_predecessor``,
    so the relaunch seeds that sealed delta instead of a clean tree; detail,
    history and event name ``rework_predecessor_request_id``. A candidate whose
    descriptor cannot be authenticated refuses with
    ``CANCEL_WOULD_DROP_SEALED_DELTA`` (detail ``predecessor_refusal``) and
    writes nothing. No sealed delta keeps the behaviour above exactly.
    """
    wanted = str(request_id or "").strip()
    if not wanted:
        return False, "cancel_no_launch_request", {}
    _readiness, db_path = _require_ready(root)
    # Any git proof runs before the lease; under it nothing is spawned.
    drift_proof = _pre_lease_committed_drift_proof(root, db_path, task_id, status=None)
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row, preimage, card, refusal = _load_card_for_update(conn, task_id)
        if refusal or row is None or card is None:
            return False, refusal or "task_not_found", {}
        refusal = unlaunched_pending_refusal(dict(row), card)
        if refusal not in CANCEL_FOR_AMEND_REFUSALS:
            return False, refusal or "card_not_launched", {}
        if str(card.get("launch_request_id") or "").strip() != wanted:
            return False, "launch_request_changed", {}
        predecessor, pin_refusal = _cancelled_launch_predecessor(
            conn, root, task_id, card, wanted, drift_proof
        )
        if pin_refusal:
            conn.rollback()
            return False, CANCEL_WOULD_DROP_SEALED_DELTA, {"predecessor_refusal": pin_refusal}
        pinned: dict[str, Any] = {}
        if predecessor is not None:
            card["rework_predecessor"] = predecessor
            pinned["rework_predecessor_request_id"] = wanted
        now = datetime.now(timezone.utc).isoformat()
        record = {"request_id": wanted, "reason": str(reason or "")[:300], "cancelled_at": now}
        card[CANCELLED_LAUNCH_KEY] = record
        card["status"] = "pending"
        card["worker_status"] = "unclaimed"
        card.pop("claimed_by", None)
        history = card.get("history")
        history_list = list(history) if isinstance(history, list) else []
        history_list.append(
            {"event": CARD_LAUNCH_CANCELLED_FOR_AMEND_EVENT, "actor": actor, "at": now,
             "request_id": wanted, "refusal_cleared": refusal, **pinned}
        )
        card["history"] = history_list
        cur = conn.execute(
            "UPDATE tasks SET status='pending', worker_status='unclaimed', claimed_by=NULL, "
            "claimed_at=NULL, card_json=?, updated_at=? WHERE task_id=? AND card_json=?",
            (json.dumps(card, ensure_ascii=False, sort_keys=True), now, task_id, preimage),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False, "card_changed", {}
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (task_id, CARD_LAUNCH_CANCELLED_FOR_AMEND_EVENT, actor,
             json.dumps({**record, "refusal_cleared": refusal, **pinned}, sort_keys=True), now),
        )
        conn.commit()
        return True, "returned_to_pending", {CANCELLED_LAUNCH_KEY: dict(record), **pinned}


def amend_pending_card(
    root: str | Path,
    task_id: str,
    *,
    actor: str,
    allowed_writes: list[str] | None = None,
    read_first: list[str] | None = None,
    validation: list[str] | None = None,
    validation_roles: list[str] | None = None,
    runner: str | None = None,
    checkout: str | None = None,
    materialize: list[str] | None = None,
    read_first_remove: list[str] | None = None,
    deny_read: list[str] | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Amend one pending card with no live launch in place (NF-2026-02241/02283).

    ``allowed_writes`` and ``read_first`` are add-only through the same
    ``apply_*_amendment`` functions reject_review uses; ``validation`` (when
    given) REPLACES the list through ``apply_validation_amendment_mode`` --
    including its work_kind role gate -- with ``validation_roles`` aligned.
    ``runner`` (NF-2026-02252, when given) replaces the card's runner and the
    row's ``runner`` column; the caller folds and route-checks it first.
    ``checkout`` / ``materialize`` (NF-2026-02553, when given) replace the
    card's values; the caller validates them with ``validate_card_checkout``.
    ``deny_read`` (NF-2026-00998, when given) replaces the card's deny globs
    (``[]`` drops the key); the caller validates it with ``validate_read_surface``.
    Before/after values land in the reply, the history entry and the event.
    The eligibility check (``unlaunched_pending_refusal``) and the write run in
    one immediate transaction whose ``card_json`` compare-and-swap enforces
    it, so a launch that claims the card first makes this refuse instead of
    widening a running contract. Callers validate path and command shape
    first; this only decides eligibility and applies. Returns
    ``(ok, reason, detail)``; ``reason`` is ``amended`` on success.
    """
    _readiness, db_path = _require_ready(root)
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row, preimage, card, refusal = _load_card_for_update(conn, task_id)
        if refusal or row is None or card is None:
            return False, refusal or "task_not_found", {}
        refusal = unlaunched_pending_refusal(dict(row), card)
        if refusal:
            return False, refusal, {}
        try:
            writes_applied = apply_allowed_writes_amendment(
                card, list(allowed_writes or []), actor=actor, request_id=""
            )
            # NF-2026-02999: exact-entry removal, decided on the card this
            # transaction read, so an entry another amend already removed refuses.
            read_first_removed = apply_read_first_removal(card, list(read_first_remove or []))
            read_first_applied = apply_read_first_amendment(
                card, list(read_first or []), actor=actor, request_id=""
            )
            validation_installed = (
                apply_validation_amendment_mode(
                    card, list(validation), mode="replace", roles=validation_roles
                )
                if validation
                else []
            )
        except ValueError as exc:
            return False, str(exc), {}
        new_runner = str(runner or "").strip()
        runner_before = str(card.get("runner") or dict(row).get("runner") or "").strip()
        runner_changed = bool(new_runner) and new_runner != runner_before
        if runner_changed:
            card["runner"] = new_runner
        # NF-2026-02553: checkout replaces the stated value (an absent key is
        # the repo default, so absent -> "sparse" is a change); materialize
        # replaces the list and [] drops the key, as card_checkout_fields would.
        checkout_detail: dict[str, Any] = {}
        checkout_changed = materialize_changed = False
        if checkout is not None:
            checkout_before = card.get("checkout")
            checkout_changed = checkout != checkout_before
            if checkout_changed:
                card["checkout"] = checkout
            checkout_detail.update(checkout_before=checkout_before, checkout_after=checkout)
        if materialize is not None:
            materialize_before = list(card.get("materialize") or [])
            materialize_changed = list(materialize) != materialize_before
            if materialize_changed:
                if materialize:
                    card["materialize"] = list(materialize)
                else:
                    card.pop("materialize", None)
            checkout_detail.update(
                materialize_before=materialize_before, materialize_after=list(materialize)
            )
        # NF-2026-00998: deny_read replaces the list and [] drops the key, as
        # read_surface_fields would; the caller ran validate_read_surface.
        deny_read_changed = False
        if deny_read is not None:
            deny_read_before = list(card.get("deny_read") or [])
            deny_read_changed = list(deny_read) != deny_read_before
            if deny_read_changed:
                if deny_read:
                    card["deny_read"] = list(deny_read)
                else:
                    card.pop("deny_read", None)
            checkout_detail.update(
                deny_read_before=deny_read_before, deny_read_after=list(deny_read)
            )
        fields = [
            name
            for name, applied in (
                ("allowed_writes", writes_applied),
                ("read_first", read_first_applied or read_first_removed),
                ("validation", validation_installed),
                ("runner", runner_changed),
                ("checkout", checkout_changed),
                ("materialize", materialize_changed),
                ("deny_read", deny_read_changed),
            )
            if applied
        ]
        detail: dict[str, Any] = {
            "fields": fields,
            "allowed_writes_added": writes_applied,
            "read_first_added": read_first_applied,
            "read_first_removed": read_first_removed,
            "validation": list(card.get("validation") or []),
        }
        runner_detail: dict[str, Any] = (
            {"runner_before": runner_before, "runner_after": str(card.get("runner") or "")}
            if new_runner
            else {}
        )
        detail.update(runner_detail)
        detail.update(checkout_detail)
        if not fields:
            return True, "unchanged", detail
        now = datetime.now(timezone.utc).isoformat()
        history = card.get("history")
        history_list = list(history) if isinstance(history, list) else []
        history_list.append(
            {"event": CARD_AMENDED_PENDING_EVENT, "actor": actor, "at": now, "fields": fields,
             **(runner_detail if runner_changed else {}), **checkout_detail}
        )
        card["history"] = history_list
        if runner_changed:
            # Same transaction as the card_json compare-and-swap below: a lost
            # CAS rolls this back with it.
            conn.execute("UPDATE tasks SET runner=? WHERE task_id=?", (new_runner, task_id))
        if not _commit_card_update(
            conn, task_id, preimage=preimage, card=card, event=CARD_AMENDED_PENDING_EVENT,
            actor=actor, payload={"fields": fields, "allowed_writes_added": writes_applied,
                                  "read_first_added": read_first_applied,
                                  "read_first_removed": read_first_removed,
                                  **(runner_detail if runner_changed else {}),
                                  **checkout_detail}, now=now,
        ):
            return False, "card_changed", {}
        detail["card_content_sha256"] = card_content_identity(card)
        return True, "amended", detail


def record_allowed_writes_amendment(
    root: str | Path,
    task_id: str,
    paths: list[str],
    *,
    actor: str,
    request_id: str,
) -> tuple[bool, str, list[str]]:
    """Add ``paths`` to the card's allowed_writes after an accept (NF-2026-02241).

    The accept-time manager correction already touched and promoted these
    paths; this records the widened scope on the card, add-only and bound to
    ``request_id``, under the same ``card_json`` compare-and-swap. It never
    changes lifecycle state. Returns ``(ok, reason, applied)``.
    """
    _readiness, db_path = _require_ready(root)
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        _row, preimage, card, refusal = _load_card_for_update(conn, task_id)
        if refusal or card is None:
            return False, refusal or "task_not_found", []
        try:
            applied = apply_allowed_writes_amendment(
                card, list(paths), actor=actor, request_id=request_id
            )
        except ValueError as exc:
            return False, str(exc), []
        if not applied:
            return True, "unchanged", []
        now = datetime.now(timezone.utc).isoformat()
        if not _commit_card_update(
            conn, task_id, preimage=preimage, card=card,
            event=ALLOWED_WRITES_AMENDED_ON_ACCEPT_EVENT, actor=actor,
            payload={"paths": applied, "request_id": request_id}, now=now,
        ):
            return False, "card_changed", []
        return True, "amended", applied


def _candidate_path_in_scope(path: object, allowed_writes: Sequence[object]) -> bool:
    # Membership is the worker/finalize scope gate's own matcher
    # (worker_workspace._matches: exact or segment-wise glob) so a retained
    # path the launch/finalize gate admitted under a glob entry is not refused
    # here.  An exact or directory ("src/") entry still covers the path via
    # _write_path_touches, which stays fail-closed on globs for the collision
    # guard.  A shape-valid path never ends in "/".
    if not (
        isinstance(path, str)
        and path
        and not path.startswith("/")
        and "\\" not in path
        # A drive-relative "C:x" escapes the workspace on Windows and "a:b"
        # names an NTFS alternate data stream; both match a glob such as "*.py".
        and ":" not in path
        and not any(part in {"", ".", ".."} for part in path.split("/"))
    ):
        return False
    from . import worker_workspace as _ww

    for entry in allowed_writes:
        if not isinstance(entry, str):
            continue
        if _write_path_touches(entry, path):
            return True
        try:
            if _ww._matches(path, [entry]):
                return True
        except _ww.WorkspaceError:
            continue
    return False


def _replay_path_has_symlink_parent(
    resolved_workspace: Path, parts: Sequence[str]
) -> bool:
    """True when any parent directory of ``parts`` under the workspace is a symlink."""
    return any(
        resolved_workspace.joinpath(*parts[:index]).is_symlink()
        for index in range(1, len(parts))
    )


# NF-2026-00943: a retained candidate is hashed under the DB writer lease, so
# its read is bounded; anything larger is refused, never partially trusted.
REPLAY_CANDIDATE_MAX_BYTES = 256 * 1024 * 1024
_REPLAY_CANDIDATE_CHUNK_BYTES = 1024 * 1024
# NF-2026-02515: a ``read_failed`` refusal names its OS error, and a Windows
# sharing/lock violation (ERROR_SHARING_VIOLATION 32, ERROR_LOCK_VIOLATION 33:
# an antivirus scanner, indexer or a still-open handle) is retried with a short
# backoff before refusing.  The backoff sum stays far below one second because
# the read runs under the DB writer lease.  Access denied is not transient and
# is refused at once.
REPLAY_CANDIDATE_READ_FAILED = "read_failed"
REPLAY_CANDIDATE_READ_FAILED_REFUSAL = (
    f"validation_only_replay_candidate_invalid:{REPLAY_CANDIDATE_READ_FAILED}"
)
_REPLAY_CANDIDATE_SHARING_WINERRORS = frozenset({32, 33})
_REPLAY_CANDIDATE_ACCESS_DENIED_WINERROR = 5
_REPLAY_CANDIDATE_RETRY_BACKOFF_SECONDS = (0.05, 0.1)


def _replay_candidate_os_error_detail(exc: OSError) -> str:
    """``<OSErrorClass>:errno=<n>[:winerror=<n>]`` for one candidate read error."""
    detail = f"{type(exc).__name__}:errno={exc.errno}"
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        detail += f":winerror={winerror}"
    return detail


def _replay_candidate_sharing_violation(exc: OSError) -> bool:
    """True for a transient Windows sharing/lock violation on the candidate."""
    return getattr(exc, "winerror", None) in _REPLAY_CANDIDATE_SHARING_WINERRORS


def _replay_candidate_read_refusal(exc: OSError) -> str:
    """The typed ``read_failed`` refusal naming the OS error ``exc``.

    A Windows sharing violation also carries errno EACCES, so it is never
    classified as ``access_denied``; its ``winerror`` names it instead.
    """
    import errno as errno_module

    detail = _replay_candidate_os_error_detail(exc)
    if not _replay_candidate_sharing_violation(exc) and (
        getattr(exc, "winerror", None) == _REPLAY_CANDIDATE_ACCESS_DENIED_WINERROR
        or exc.errno == errno_module.EACCES
    ):
        return f"{REPLAY_CANDIDATE_READ_FAILED}:access_denied:{detail}"
    return f"{REPLAY_CANDIDATE_READ_FAILED}:{detail}"


def _replay_candidate_sha256(
    candidate: Path, *, max_bytes: int = REPLAY_CANDIDATE_MAX_BYTES
) -> tuple[str | None, str]:
    """Hash a retained replay candidate through ONE no-follow open.

    Returns ``(sha256_hex, "")`` or ``(None, reason)`` where ``reason`` is
    ``read_failed:[access_denied:]<OSErrorClass>:errno=<n>[:winerror=<n>]``,
    ``not_regular_file`` (link, non-regular, multi-linked or swapped between
    the lstat and the open) or ``bytes_invalid`` (larger than ``max_bytes``).
    The opened descriptor -- not the pathname -- is what gets checked and
    streamed, so a swap after the check cannot redirect the read.

    NF-2026-02515: a Windows sharing/lock violation is retried a bounded
    number of times; every attempt re-runs the lstat, the no-follow open and
    the full descriptor identity checks.  Any other or persistent error
    refuses.
    """

    attempt = 0
    while True:
        try:
            return _replay_candidate_sha256_once(candidate, max_bytes=max_bytes)
        except OSError as exc:
            if attempt >= len(
                _REPLAY_CANDIDATE_RETRY_BACKOFF_SECONDS
            ) or not _replay_candidate_sharing_violation(exc):
                return None, _replay_candidate_read_refusal(exc)
            time.sleep(_REPLAY_CANDIDATE_RETRY_BACKOFF_SECONDS[attempt])
            attempt += 1


def _replay_candidate_sha256_once(
    candidate: Path, *, max_bytes: int
) -> tuple[str | None, str]:
    """One attempt of :func:`_replay_candidate_sha256`; OS errors propagate."""

    import stat as stat_module

    before = os.lstat(candidate)
    if not stat_module.S_ISREG(before.st_mode):
        return None, "not_regular_file"
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(candidate, flags)
    try:
        opened = os.fstat(fd)
        if (
            not stat_module.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
        ):
            return None, "not_regular_file"
        if opened.st_size > max_bytes:
            return None, "bytes_invalid"
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(fd, _REPLAY_CANDIDATE_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, "bytes_invalid"
            digest.update(chunk)
        return digest.hexdigest(), ""
    finally:
        os.close(fd)


def _replay_sealed_absent_refusal(
    resolved_workspace: Path, candidate: Path, shown: str
) -> str | None:
    """Refusal for a path sealed as deleted (None hash); None while it stays absent.

    ``Path.is_symlink`` misses NTFS directory junctions, so the candidate's
    parent is resolved and must stay inside the workspace before the
    unresolved path is probed, mirroring the containment the hashed branch
    applies to the resolved candidate.
    """
    prefix = "validation_only_replay_candidate_invalid:"
    try:
        parent_resolved = candidate.parent.resolve(strict=False)
    except OSError:
        return f"{prefix}unreadable:{shown}"
    if not parent_resolved.is_relative_to(resolved_workspace):
        return f"{prefix}parent_outside_workspace:{shown}"
    try:
        candidate.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return f"{prefix}unreadable:{shown}"
    return f"{prefix}present_expected_absent:{shown}"


def _replay_candidate_tree_refusal(
    resolved_workspace: Path, hashes: Mapping[Any, Any]
) -> str | None:
    """Why ``resolved_workspace`` does not hold exactly ``hashes``; None when it does.

    NF-2026-02380: same rules as the sealed-lineage loop in
    ``recover_blocked_rework``; every refusal names the failing rule and path.
    """
    for raw_path, expected_hash in hashes.items():
        shown = str(raw_path)[:300]
        if (
            not isinstance(raw_path, str)
            or not raw_path
            or raw_path.startswith("/")
            or "\\" in raw_path
            or any(part in {"", ".", ".."} for part in raw_path.split("/"))
        ):
            return f"validation_only_replay_manifest_invalid:key_shape:{shown}"
        if expected_hash is not None and (
            not isinstance(expected_hash, str)
            or len(expected_hash) != 64
            or any(ch not in "0123456789abcdef" for ch in expected_hash)
        ):
            return f"validation_only_replay_manifest_invalid:hash_shape:{shown}"
        prefix = "validation_only_replay_candidate_invalid:"
        path_parts = raw_path.split("/")
        if _replay_path_has_symlink_parent(resolved_workspace, path_parts):
            return f"{prefix}symlink_parent:{shown}"
        candidate = resolved_workspace.joinpath(*path_parts)
        if expected_hash is None:
            absent_refusal = _replay_sealed_absent_refusal(
                resolved_workspace, candidate, shown
            )
            if absent_refusal is not None:
                return absent_refusal
            continue
        try:
            candidate_stat = candidate.lstat()
            resolved_candidate = candidate.resolve(strict=True)
        except FileNotFoundError:
            return f"{prefix}absent_expected_present:{shown}"
        except OSError:
            return f"{prefix}unreadable:{shown}"
        if (
            candidate.is_symlink()
            or not candidate.is_file()
            or candidate_stat.st_nlink != 1
            or not resolved_candidate.is_relative_to(resolved_workspace)
        ):
            return f"{prefix}not_regular_file:{shown}"
        candidate_digest, digest_refusal = _replay_candidate_sha256(candidate)
        if candidate_digest is None:
            return f"{prefix}{digest_refusal}:{shown}"
        if candidate_digest != expected_hash:
            return f"validation_only_replay_hash_mismatch:hash_mismatch:{shown}"
    return None


# NF-2026-02843: the replayed candidate's live worktree is gone and its newest
# quarantined copy is absent or does not hold exactly the sealed bytes.
REPLAY_CANDIDATE_BYTES_UNVERIFIED_REASON = (
    "validation_only_replay_candidate_bytes_unverified"
)


def _newest_quarantined_replay_copy(
    repo: Path, request_id: str
) -> tuple[Path, Path] | None:
    """``(quarantine_root, newest copy)`` of ``request_id``; None when none exists.

    NF-2026-02843: ``quarantine_review_workspace`` keeps copies at
    ``<request_id>[.n]/worktree``.  Retention may free a lower name while a
    higher one remains, so the newest copy is the last one written, with the
    suffix breaking ties.  A missing quarantine root holds no copy; any other
    unreadable state raises ``OSError`` so callers fail closed.
    """
    from . import process_launcher

    if re.fullmatch(r"[0-9a-f]{32}", request_id) is None:
        return None
    name_shape = re.compile(rf"{request_id}(?:\.([1-9][0-9]*))?")
    quarantine_root = Path(
        os.path.abspath(
            process_launcher.review_workspace_quarantine_root(
                process_launcher._process_log_path(repo)
            )
        )
    )
    newest: tuple[int, int, Path] | None = None
    try:
        entries = os.scandir(quarantine_root)
    except FileNotFoundError:
        return None
    with entries:
        for entry in entries:
            match = name_shape.fullmatch(entry.name)
            if match is None:
                continue
            copy_path = Path(entry.path)
            ranked = (copy_path.lstat().st_mtime_ns, int(match[1] or 0), copy_path)
            if newest is None or ranked > newest:
                newest = ranked
    return None if newest is None else (quarantine_root, newest[2])


def _quarantined_replay_candidate(
    repo: Path, request_id: str, hashes: Mapping[Any, Any]
) -> Path | None:
    """The newest quarantined worktree of ``request_id``, if it holds ``hashes``.

    NF-2026-02843: only the newest copy is checked: an older one is never
    substituted, and a copy reached through a link is refused.
    """
    try:
        newest = _newest_quarantined_replay_copy(repo, request_id)
        if newest is None:
            return None
        quarantine_root, copy_path = newest
        worktree = copy_path / "worktree"
        if (
            _workspace_has_link_component(quarantine_root.parent, worktree)
            or not worktree.is_dir()
        ):
            return None
        resolved = worktree.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved if _replay_candidate_tree_refusal(resolved, hashes) is None else None


def _replay_quarantine_copy_absent(repo: Path, request_id: str) -> bool:
    """Whether provably no quarantined copy of ``request_id`` exists.

    NF-2026-02879: an unreadable quarantine is unknown, never absent (False).
    """
    try:
        return _newest_quarantined_replay_copy(repo, request_id) is None
    except (OSError, RuntimeError, ValueError):
        return False


def _recorded_baseline_hash(recorded_baseline: object) -> str | None:
    """sha256 of a ``file:<size>:<sha256>`` parent_baseline token; None when recorded absent."""
    if recorded_baseline is None:
        return None
    if isinstance(recorded_baseline, str):
        parts = recorded_baseline.split(":", 2)
        if (
            len(parts) == 3
            and parts[0] == "file"
            and parts[1].isdigit()
            and len(parts[2]) == 64
        ):
            return parts[2]
    raise ValueError("retained_terminal_candidate_baseline_invalid")


def _canonical_baseline_hash(repo: Path, path: str) -> str | None:
    """sha256 of the canonical repo file at ``path``; None when absent or a symlink."""
    candidate = repo.joinpath(*path.split("/"))
    if candidate.is_file() and not candidate.is_symlink():
        return hashlib.sha256(candidate.read_bytes()).hexdigest()
    return None


def _committed_drift_proven(
    proof: Mapping[tuple[str, str], str],
    base_oid: object,
    path: str,
    baseline_hash: str | None,
) -> bool:
    """True only when the baseline measured now is the canonical hash git proved."""
    return (
        isinstance(base_oid, str)
        and baseline_hash is not None
        and proof.get((base_oid, path)) == baseline_hash
    )


def _committed_drift_git(repo: Path, *args: str, text: bool = True) -> Any:
    """One bounded git probe of the committed-drift proof; never run it under the write lease."""
    from . import worker_workspace as _ww

    return _ww._run(
        [
            "git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=" + os.devnull,
            "--literal-pathspecs",
            *args,
        ],
        cwd=repo,
        timeout=60,
        phase="nf01558_committed_drift",
        text=text,
    )


def _head_holds_committed_drift(
    repo: Path, base_oid: str, path: str, canonical_hash: str
) -> bool:
    """``path`` changed between ``base_oid`` and HEAD, and HEAD's filtered bytes are canonical."""
    diff = _committed_drift_git(repo, "diff", "--quiet", base_oid, "HEAD", "--", path)
    if diff.returncode != 1:
        return False
    blob = _committed_drift_git(repo, "cat-file", "--filters", f"HEAD:{path}", text=False)
    return (
        blob.returncode == 0
        and hashlib.sha256(blob.stdout).hexdigest() == canonical_hash
    )


# NF-2026-03250: a file a candidate CREATED under a glob of its seeded
# allowed_writes is never in ``parent_baseline``.  The one rule: such a path
# counts as recorded absent (the map's own ``None``) only when git proved,
# before the write lease, that ``base_oid`` holds nothing at it.  The proof
# rides the committed-drift mapping under a key no real base_oid can equal.
_ABSENT_AT_BASE = "absent_at_base"
_ABSENT_AT_BASE_KEY_PREFIX = "absent_at_base:"


def _absent_at_base_key(base_oid: str, path: str) -> tuple[str, str]:
    return (_ABSENT_AT_BASE_KEY_PREFIX + base_oid, path)


def _is_new_glob_path(path: str, parent_baseline: Mapping[str, Any], seeded: object) -> bool:
    """``path`` is missing from the baseline map yet inside the seeded allowed_writes."""
    return (
        path not in parent_baseline
        and isinstance(seeded, list)
        and _candidate_path_in_scope(path, seeded)
    )


def _absent_at_base_oid(repo: Path, base_oid: str, path: str) -> bool:
    """Git proved ``base_oid`` holds nothing at ``path``; an unreadable base is False."""
    from . import worker_workspace as _ww

    try:
        listing = _committed_drift_git(
            repo, "ls-tree", "-z", "--name-only", f"{base_oid}^{{commit}}", "--", path
        )
    except (_ww.WorkspaceError, _ww.GitCommandTimeout, OSError, ValueError):
        return False
    return listing.returncode == 0 and not listing.stdout


def _new_glob_path_absent_at_base(
    proof: Mapping[tuple[str, str], str],
    base_oid: str,
    path: str,
    parent_baseline: Mapping[str, Any],
    seeded: object,
) -> bool:
    """A missing baseline entry that is a proven new file under a seeded glob."""
    return (
        _is_new_glob_path(path, parent_baseline, seeded)
        and proof.get(_absent_at_base_key(base_oid, path)) == _ABSENT_AT_BASE
    )


def _pre_lease_committed_drift_proof(
    root: str | Path, db_path: Path, task_id: str, *, status: str | None = "blocked"
) -> dict[tuple[str, str], str]:
    """Prove NF-2026-01558 committed base drift with git, before the write lease.

    Maps ``(base_oid, path)`` to the canonical sha256 of each retained-candidate
    path of a ``status`` task (any task when ``None``: the cancel-for-amend pin of
    a launched card, NF-2026-02807) that differs from its recorded ``parent_baseline``
    only through committed history: ``base_oid`` is an ancestor of HEAD (asked
    once per base), the path changed since, and HEAD holds the canonical bytes.
    The lease compares its re-measured hash to this and refuses an absent path.
    """
    try:
        conn = _connect(db_path, readonly=True)
        try:
            row = conn.execute(
                "SELECT status, worker_status, card_json FROM tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None or (status is not None and canonical_status(dict(row)) != status):
            return {}
        card = json.loads(str(row["card_json"] or "{}"))
    except (sqlite3.Error, OSError, RuntimeError, ValueError):
        return {}
    if not isinstance(card, dict):
        return {}
    return _committed_drift_proof(
        root,
        card.get("allowed_writes"),
        (card.get("terminal_failure"), card.get("terminal_review")),
    )


def _committed_drift_proof(
    root: str | Path, allowed_writes: object, terminal_records: Sequence[object]
) -> dict[tuple[str, str], str]:
    """``_pre_lease_committed_drift_proof`` over records the caller holds.

    A transient retry's card carries no terminal record yet, so its carry must
    prove the record it derived, never the (empty) one on the card.
    """
    from . import worker_workspace as _ww

    proof: dict[tuple[str, str], str] = {}
    if not isinstance(allowed_writes, list):
        return proof
    descends_from: dict[str, bool] = {}
    try:
        repo = Path(root).resolve(strict=True)
        for event in terminal_records:
            evidence = event.get("evidence") if isinstance(event, dict) else None
            workspace = evidence.get("workspace") if isinstance(evidence, dict) else None
            changed_paths = evidence.get("changed_paths") if isinstance(evidence, dict) else None
            if not isinstance(workspace, dict) or not isinstance(changed_paths, list):
                continue
            base_oid = workspace.get("base_oid")
            parent_baseline = tree_baseline_projection.resolved_baseline_map(workspace, "parent_baseline")
            if (
                not isinstance(parent_baseline, dict)
                or not isinstance(base_oid, str)
                or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base_oid) is None
            ):
                continue
            for path in dict.fromkeys(
                p for p in changed_paths if _candidate_path_in_scope(p, allowed_writes)
            ):
                # NF-2026-03250: a file the candidate created under a seeded glob.
                if _is_new_glob_path(
                    path, parent_baseline, workspace.get("allowed_writes")
                ) and _absent_at_base_oid(repo, base_oid, path):
                    proof[_absent_at_base_key(base_oid, path)] = _ABSENT_AT_BASE
                try:
                    recorded_hash = _recorded_baseline_hash(parent_baseline.get(path))
                    canonical_hash = _canonical_baseline_hash(repo, path)
                except (OSError, ValueError):
                    continue
                if canonical_hash is None or canonical_hash == recorded_hash:
                    continue
                if base_oid not in descends_from:
                    ancestry = _committed_drift_git(
                        repo, "merge-base", "--is-ancestor", base_oid, "HEAD"
                    )
                    descends_from[base_oid] = ancestry.returncode == 0
                if descends_from[base_oid] and _head_holds_committed_drift(
                    repo, base_oid, path, canonical_hash
                ):
                    proof[(base_oid, path)] = canonical_hash
    except (
        _ww.WorkspaceError,
        _ww.GitCommandTimeout,
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
    ):
        pass
    return proof


# NF-2026-01655: yielded by ``_collected_replay_predecessor_rebuild`` when a
# rebuild failed, or a hub-built one survives its cleanup at the recorded path.
_REPLAY_REBUILD_REFUSED = object()


def _replay_rebuild_marker(recorded: str) -> Path:
    """Where a replay rebuild of the worktree recorded at ``recorded`` is noted.

    Beside the request directory, never inside it: ``create_workspace`` needs
    that directory absent and ``cleanup_workspace`` removes all of it, so a
    cleanup that fails part-way can never take the marker with it.
    """
    return Path(f"{Path(recorded).parent}.aiworkhub-replay-rebuild")


def _replay_rebuild_authority(
    repo: Path, task_id: str, predecessor: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    """The exact values that authorize rebuilding a collected replay predecessor.

    NF-2026-01655: ``(snapshot, None)`` only when ``rework_delta`` passes
    ``validated_rework_delta`` -- the check reject_review pins it with -- and
    ``delta_artifact`` projects that descriptor; otherwise ``(None, reason)``.
    It only reads and hashes the artifact and spawns nothing, so the writer
    lease evaluates it again on the locked card.
    """
    from . import worker_workspace as _ww

    request_id = str(predecessor.get("request_id") or "").strip()
    claim_epoch = predecessor.get("claim_epoch")
    descriptor, refusal = _ww.validated_rework_delta(
        predecessor.get("rework_delta"),
        authority_repo=repo,
        task_id=task_id,
        expected_request_id=request_id,
        expected_claim_epoch=claim_epoch if type(claim_epoch) is int else None,
    )
    if descriptor is None:
        return None, refusal or "rework_delta_absent"
    if predecessor.get("delta_artifact") != {
        "path": descriptor["artifact_path"],
        "digest": descriptor["artifact_sha256"],
    }:
        return None, "delta_artifact_mismatch"
    workspace = predecessor.get("workspace")
    return {
        "request_id": request_id,
        "workspace_path": (
            str(workspace.get("path") or "") if isinstance(workspace, dict) else ""
        ),
        "rework_delta": predecessor.get("rework_delta"),
        "delta_artifact": predecessor.get("delta_artifact"),
        "descriptor": descriptor,
    }, None


def _replay_rebuild_holds(
    state: object, root: str | Path, task_id: str, predecessor: Mapping[str, Any]
) -> bool:
    """Whether the locked replay predecessor is still what a rebuild came from.

    NF-2026-01655: ``None`` -- nothing was rebuilt -- leaves the existing
    checks as the only authority; a refused rebuild never holds; a snapshot
    holds only while the locked card names the identical predecessor,
    workspace path and pinned delta and its artifact authenticates to the
    identical descriptor.  Anything else means the bytes on disk are not the
    ones the lease would be authorizing.
    """
    if state is None:
        return True
    if state is _REPLAY_REBUILD_REFUSED:
        return False
    try:
        current, _refusal = _replay_rebuild_authority(
            Path(root).resolve(strict=True), task_id, predecessor
        )
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        return False
    return current is not None and current == state


def _release_replay_rebuild(
    task_id: str, repo: Path, worktree: Path, marker: Path
) -> None:
    """Remove a replay rebuild; its marker stays while any of it survives.

    NF-2026-01655: a cleanup that raised or left bytes behind keeps the marker
    and says so, and the next replay of ``task_id`` removes the leftover
    before anything else and refuses while it persists.
    """
    from . import worker_workspace as _ww

    home = worktree.parent / "home"
    failure = ""
    try:
        _ww.cleanup_workspace(repo, worktree, home)
    except (OSError, RuntimeError) as exc:
        failure = str(exc) or type(exc).__name__
    leftover = next((path for path in (worktree, home) if os.path.lexists(path)), None)
    if leftover is not None:
        logging.getLogger(__name__).warning(
            "validation-only replay rebuild for %s left %s behind (%s); keeping %s",
            task_id,
            leftover,
            failure or "cleanup_incomplete",
            marker,
        )
        return
    try:
        marker.unlink(missing_ok=True)
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "validation-only replay rebuild marker %s for %s not removed: %s",
            marker,
            task_id,
            exc,
        )


@contextmanager
def _collected_replay_predecessor_rebuild(
    root: str | Path, db_path: Path, task_id: str, *, enabled: bool
) -> Iterator[object]:
    """Rebuild a retention-collected replay predecessor around the lease.

    NF-2026-01655: a validation-only replay authenticates its predecessor's
    bytes on disk, but retention collects that worktree once its rework delta
    is sealed (``workspace_gc_reason=sealed_rework_delta``).  When the recorded
    worktree is absent and ``_replay_rebuild_authority`` authenticates the
    predecessor's ``rework_delta``, the worktree is rebuilt from exactly that
    delta on entry, before the writer lease since provisioning spawns git, and
    the gate then runs every existing check unchanged on the rebuilt bytes.
    The rebuild is evidence only -- the replay launch materializes the same
    sealed delta into its own worktree -- so it is removed again on exit,
    after the lease.

    Yields the decision the lease enforces through ``_replay_rebuild_holds``:
    ``None`` when nothing was rebuilt, so the existing checks and refusal codes
    stand alone; the snapshot that authorized the rebuild, which the locked
    card must still match; or ``_REPLAY_REBUILD_REFUSED`` when the rebuild
    failed or a hub-built leftover survives at the recorded path.  A rebuild
    is attempted only while the predecessor's whole request directory is
    absent, so the ``_replay_rebuild_marker`` written before it covers the
    hub's own bytes alone; it outlives every rebuild whose removal is not
    confirmed, and the next replay removes that leftover first: a hub-built
    leftover is never trusted as a retained predecessor.
    """
    from . import worker_workspace as _ww

    state: object = None
    rebuild: tuple[Path, Path, Path] | None = None
    if enabled:
        try:
            conn = _connect(db_path, readonly=True)
            try:
                row = conn.execute(
                    "SELECT status, worker_status, card_json FROM tasks WHERE task_id=?",
                    (task_id,),
                ).fetchone()
            finally:
                conn.close()
            card = json.loads(str(row["card_json"] or "{}")) if row is not None else {}
            predecessor = card.get("rework_predecessor") if isinstance(card, dict) else None
            workspace = (
                predecessor.get("workspace") if isinstance(predecessor, dict) else None
            )
            recorded = (
                str(workspace.get("path") or "") if isinstance(workspace, dict) else ""
            )
            marker = _replay_rebuild_marker(recorded) if recorded else None
            if (
                row is not None
                and isinstance(predecessor, dict)
                and canonical_status(dict(row)) in {"blocked", "pending"}
                and marker is not None
                and (not os.path.lexists(recorded) or os.path.lexists(marker))
            ):
                repo = Path(root).resolve(strict=True)
                if os.path.lexists(marker):
                    _release_replay_rebuild(task_id, repo, Path(recorded), marker)
                    if os.path.lexists(recorded):
                        state = _REPLAY_REBUILD_REFUSED
                if state is None:
                    snapshot, refusal = _replay_rebuild_authority(
                        repo, task_id, predecessor
                    )
                    if snapshot is not None and os.path.lexists(Path(recorded).parent):
                        # ``create_workspace`` needs the request directory
                        # absent, and a release never touches bytes the hub
                        # did not rebuild itself.
                        snapshot, refusal = None, "request_directory_present"
                    if snapshot is None:
                        logging.getLogger(__name__).warning(
                            "validation-only replay predecessor of %s not rebuilt: %s",
                            task_id,
                            refusal,
                        )
                    else:
                        marker.write_text(f"{task_id}\n", encoding="utf-8")
                        rebuild = (repo, Path(recorded), marker)
                        _ww.rebuild_collected_rework_predecessor(repo, card)
                        state = snapshot
        except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
            logging.getLogger(__name__).warning(
                "validation-only replay predecessor of %s not rebuilt: %s",
                task_id,
                str(exc) or type(exc).__name__,
            )
            if rebuild is not None:
                state = _REPLAY_REBUILD_REFUSED
    try:
        yield state
    finally:
        if rebuild is not None:
            _release_replay_rebuild(task_id, *rebuild)


def retained_terminal_rework_predecessor(
    root: str | Path,
    task_id: str,
    card: Mapping[str, Any],
    *,
    terminal_event: str,
    terminal_review: Mapping[str, Any],
    terminal_runner: str,
    committed_drift_proof: Mapping[tuple[str, str], str],
    refuse_sealed_delta: bool = False,
    workspace_override: Path | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Authenticate one terminal attempt's retained candidate as a predecessor.

    The single owner of the ``aiworkhub.rework_predecessor.v1`` descriptor a
    successor materializes from a retained terminal candidate, shared by
    ``recover_blocked_rework`` and both retry paths (``core.retry_terminal_task``
    and ``mark_transient_retry``, NF-2026-01662) and the cancel-for-amend pin
    (``return_cancelled_launch_to_pending``, NF-2026-02807).  ``terminal_review`` is the
    attempt's terminal record, already bound to the card by the caller, and
    ``terminal_runner`` the runner that recorded it.  Returns the descriptor,
    or ``(None, reason)`` naming the first check that failed; the card is never
    mutated here.  ``refuse_sealed_delta`` refuses a collected candidate whose
    sealed bytes authenticate, which a clean-root recovery would discard.
    ``workspace_override`` is the directory the candidate bytes are read from
    when the recorded worktree is gone (NF-2026-02843); the descriptor keeps
    the recorded path.
    """
    terminal_claim_epoch = terminal_review.get("claim_epoch")
    if (
        type(terminal_claim_epoch) is not int
        or terminal_claim_epoch < 1
        or type(card.get("claim_epoch")) is not int
        or terminal_claim_epoch != card.get("claim_epoch")
    ):
        return None, "retained_terminal_candidate_claim_epoch_invalid"
    evidence = terminal_review.get("evidence")
    for pid_key in ("pid", "provider_pid", "supervisor_pid", "stall_supervisor_pid"):
        raw_pid = evidence.get(pid_key) if isinstance(evidence, dict) else None
        if type(raw_pid) is int and raw_pid > 0 and process_is_alive(raw_pid):
            return None, "retained_terminal_candidate_process_live"
    identity = evidence.get("request_identity") if isinstance(evidence, dict) else None
    workspace = evidence.get("workspace") if isinstance(evidence, dict) else None
    changed_paths = evidence.get("changed_paths") if isinstance(evidence, dict) else None
    changed_hashes = evidence.get("changed_path_hashes") if isinstance(evidence, dict) else None
    authority = evidence.get("python_candidate_authority") if isinstance(evidence, dict) else None
    workspace_authority = workspace.get("python_candidate_authority") if isinstance(workspace, dict) else None
    # NF-2026-03181: rows come from the terminal writer (every changed path) or
    # worker_workspace (.py only); a None digest is a deletion whatever its
    # label; None marks a malformed authority, {} a well-formed empty one.
    authority_hashes: dict[str, str | None] | None = None
    authority_sources = (
        authority.get("sources") if isinstance(authority, dict) else None
    )
    if isinstance(authority_sources, dict) and all(
        isinstance(path, str) and isinstance(digest, str)
        for path, digest in authority_sources.items()
    ):
        authority_hashes = dict(authority_sources)
    elif isinstance(authority_sources, list):
        authority_hashes = {}
        for source in authority_sources:
            if not isinstance(source, dict):
                authority_hashes = None
                break
            path = source.get("path")
            state = source.get("state")
            digest = source.get("bytes_sha256")
            if (
                not isinstance(path, str)
                or not path
                or path in authority_hashes
                or state not in {"added", "modified", "deleted"}
                or not (digest is None or (isinstance(digest, str) and state != "deleted"))
            ):
                authority_hashes = None
                break
            authority_hashes[path] = digest
    request_id = (
        str(identity.get("request_id") or "").strip()
        if isinstance(identity, dict)
        else ""
    )
    allowed_writes = card.get("allowed_writes")
    # Lazy, in order: each check may dereference what an earlier one
    # proved to be a dict, so a malformed card is refused, never raised.
    identity_checks = (
        lambda: not isinstance(evidence, dict),
        lambda: not changed_paths,
        lambda: not isinstance(identity, dict),
        lambda: not isinstance(workspace, dict),
        lambda: not isinstance(changed_paths, list),
        lambda: not isinstance(changed_hashes, dict),
        lambda: set(changed_hashes) != set(changed_paths),
        lambda: not isinstance(allowed_writes, list),
        lambda: not allowed_writes,
        lambda: not isinstance(authority, dict),
        lambda: authority != workspace_authority,
        lambda: authority.get("schema_id") != "aiworkhub.python_candidate_authority.v1",
        lambda: authority_hashes is None
        or any(changed_hashes.get(p, "") != h for p, h in authority_hashes.items())
        or any(str(p).endswith(".py") and p not in authority_hashes for p in changed_hashes),
        lambda: evidence.get("request_id") not in {None, "", request_id},
        lambda: terminal_review.get("request_id") != request_id,
        lambda: card.get("launch_request_id") != request_id,
        lambda: identity.get("task_id") != task_id,
        lambda: identity.get("runner") != card.get("runner"),
        lambda: terminal_runner != card.get("runner"),
        lambda: identity.get("topic") != card.get("topic"),
        lambda: identity.get("repo") != workspace.get("repo"),
        lambda: type(identity.get("claim_epoch")) is not int,
        lambda: identity.get("claim_epoch") != terminal_claim_epoch,
        lambda: identity.get("allowed_writes") != workspace.get("allowed_writes"),
        lambda: identity.get("base_oid") != workspace.get("base_oid"),
        lambda: identity.get("parent_baseline") != workspace.get("parent_baseline"),
        lambda: workspace.get("request_id") != request_id,
        lambda: not set(workspace.get("allowed_writes") or ()) <= set(allowed_writes),
        lambda: not request_id,
    )
    for check_name, check_failed in zip(
        RETAINED_TERMINAL_IDENTITY_CHECKS, identity_checks, strict=True
    ):
        if check_failed():
            return None, f"retained_terminal_candidate_identity_invalid:{check_name}"
    if any(
        not _candidate_path_in_scope(path, allowed_writes)
        for path in changed_paths
    ):
        return None, "retained_terminal_candidate_scope_invalid"
    parent_baseline = tree_baseline_projection.resolved_baseline_map(workspace, "parent_baseline")
    base_oid = workspace.get("base_oid")
    if (
        not isinstance(parent_baseline, dict)
        or not isinstance(base_oid, str)
        or not base_oid
        or any(
            path not in parent_baseline
            and not _new_glob_path_absent_at_base(
                committed_drift_proof,
                base_oid,
                path,
                parent_baseline,
                workspace.get("allowed_writes"),
            )
            for path in changed_paths
        )
    ):
        return None, "retained_terminal_candidate_baseline_invalid"
    try:
        authority_repo = Path(str(workspace.get("repo") or "")).resolve(strict=True)
        expected_repo = Path(root).resolve(strict=True)
        workspace_path = Path(str(workspace.get("path") or ""))
        # NF-2026-00594: retention may collect the exact worktree of a
        # timed-out candidate once its bytes are sealed.  Only a truly
        # absent worktree lets the claimed delta, authenticated below,
        # stand in for it; a present, dangling or foreign path keeps
        # every retained-worktree check.  NF-2026-01519: a superseding
        # review's worktree that a failed accept emptied of every
        # candidate path is collected too; one surviving path, or a
        # symlink or junction on any component above one, is not.
        collected = workspace_override is None and evidence.get("rework_delta") is not None and (
            not os.path.lexists(workspace_path)
            or (
                terminal_event == "terminal_review"
                and workspace_path.is_dir()
                and not any(
                    os.path.lexists(candidate)
                    or _workspace_has_link_component(expected_repo, candidate)
                    for candidate in (
                        workspace_path.joinpath(*path.split("/"))
                        for path in changed_paths
                    )
                )
            )
        )
        resolved_workspace = (
            workspace_path
            if collected
            else (workspace_override or workspace_path).resolve(strict=True)
        )
    except (OSError, RuntimeError, ValueError):
        return None, "retained_terminal_candidate_workspace_invalid"
    # An override supplies bytes only: the recorded path is still the one pinned.
    if not _pinned_runtime_worktree(
        authority_repo,
        expected_repo,
        workspace_path,
        resolved_workspace if workspace_override is None else workspace_path,
        request_id,
        collected=collected or workspace_override is not None,
    ):
        return None, "retained_terminal_candidate_workspace_invalid"
    sealed_delta: dict[str, Any] | None = None
    retained_delta: dict[str, Any] | None = None
    if collected:
        sealed_delta, delta_error = _collected_terminal_rework_delta(
            expected_repo,
            task_id,
            request_id,
            terminal_claim_epoch,
            evidence["rework_delta"],
            changed_hashes,
            allowed_writes,
        )
        if sealed_delta is None:
            return None, delta_error
        if refuse_sealed_delta:
            # The candidate is not missing: its authenticated bytes are
            # sealed, and a clean root would silently discard them.
            return None, "clean_root_rework_sealed_delta_available"
    elif evidence.get("rework_delta") is not None:
        # NF-2026-01530: a retained worktree keeps every byte check
        # below, but the successor's strict required-output gate can
        # only credit inherited paths through a pinned sealed delta.
        # An authenticated one rides along; an unverifiable one is
        # left off exactly as before.
        retained_delta, _delta_error = _collected_terminal_rework_delta(
            expected_repo,
            task_id,
            request_id,
            terminal_claim_epoch,
            evidence["rework_delta"],
            changed_hashes,
            allowed_writes,
        )
    for path in changed_paths:
        # An authenticated delta already bound every sealed path to its
        # exact hash; only a retained worktree is read here.
        if sealed_delta is None and changed_hashes.get(path) is None:
            # NF-2026-01024: a None hash passed authority_hashes only as an
            # authority-authenticated deletion, so the retained worktree must
            # hold nothing at that path and no link above it.
            deleted_candidate = resolved_workspace.joinpath(*path.split("/"))
            if _workspace_has_link_component(
                resolved_workspace, deleted_candidate.parent
            ) or os.path.lexists(deleted_candidate):
                return None, "retained_terminal_candidate_bytes_invalid"
        elif sealed_delta is None:
            # NF-2026-00943: the retained worktree is worker-writable and this
            # runs under the writer lease, so the candidate is never reopened
            # by path: ONE no-follow open, checked on the descriptor (regular,
            # one link, same inode as the lstat) and streamed under a cap.
            # A link, FIFO, hard link or oversized file is refused unread.
            candidate = resolved_workspace.joinpath(*path.split("/"))
            expected_hash = changed_hashes.get(path)
            try:
                resolved_parent = candidate.parent.resolve(strict=True)
            except (OSError, RuntimeError):
                return None, "retained_terminal_candidate_bytes_invalid"
            if (
                expected_hash is None
                or not resolved_parent.is_relative_to(resolved_workspace)
                or _workspace_has_link_component(resolved_workspace, candidate.parent)
            ):
                return None, "retained_terminal_candidate_bytes_invalid"
            candidate_hash, _refusal = _replay_candidate_sha256(
                candidate, max_bytes=REPLAY_CANDIDATE_MAX_BYTES
            )
            if candidate_hash is None:
                return None, "retained_terminal_candidate_bytes_invalid"
            if (
                not isinstance(expected_hash, str)
                or len(expected_hash) != 64
                or candidate_hash != expected_hash
            ):
                return None, "retained_terminal_candidate_hash_mismatch"
        try:
            baseline_hash = _canonical_baseline_hash(expected_repo, path)
        except OSError:
            return None, "retained_terminal_candidate_baseline_invalid"
        try:
            recorded_baseline_hash = _recorded_baseline_hash(
                parent_baseline.get(path)
            )
        except ValueError:
            return None, "retained_terminal_candidate_baseline_invalid"
        # NF-2026-01558: only committed canonical base drift is waived
        # because the materializer three-way rebases committed history
        # only and owns conflict refusal (rework_base_drift).
        # NF-2026-01559: git proved it before the lease; only the hash is compared.
        if recorded_baseline_hash != baseline_hash and not _committed_drift_proven(
            committed_drift_proof, base_oid, path, baseline_hash
        ):
            return None, "retained_terminal_candidate_baseline_mismatch"
    # NF-2026-02293: the contract this terminal attempt was reviewed against,
    # taken from the predecessor card before any amendment, by its one owner.
    from .review_orchestrator import contract_identity_digest

    return {
        "schema_id": "aiworkhub.rework_predecessor.v1",
        "request_id": request_id,
        "task_id": task_id,
        "repo": str(expected_repo),
        "claim_epoch": terminal_claim_epoch,
        "contract_identity_sha256": contract_identity_digest(card),
        "allowed_writes": list(allowed_writes),
        "changed_paths": list(changed_paths),
        "changed_path_hashes": dict(changed_hashes),
        "workspace": dict(workspace),
        # The successor materializes from this exact descriptor
        # whether the worktree was collected or retained.
        **(sealed_delta or retained_delta or {}),
    }, ""


def _pinned_runtime_worktree(
    authority_repo: Path,
    expected_repo: Path,
    workspace_path: Path,
    resolved_workspace: Path,
    request_id: str,
    *,
    collected: bool,
) -> bool:
    """Whether ``workspace_path`` is ``request_id``'s own runtime worktree.

    The pin a retained candidate passes before any of its bytes is trusted:
    the workspace names this repository, and its worktree sits, through no
    link, at the repository-owned default for that exact request.
    ``collected`` waives only that the directory still exists.
    """
    runtime_parts = (".aiworkhub", "runtime", "worktrees", request_id, "worktree")
    return not (
        authority_repo != expected_repo
        or not workspace_path.is_absolute()
        or workspace_path.is_symlink()
        or not (collected or resolved_workspace.is_dir())
        or tuple(resolved_workspace.parts[-5:]) != runtime_parts
        or resolved_workspace
        != expected_repo / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"
        or any(
            (expected_repo.joinpath(*runtime_parts[:index])).is_symlink()
            for index in range(1, len(runtime_parts) + 1)
        )
    )


# A carry receipt names paths; bound it like every other receipt field.
_RETRY_CARRY_RECEIPT_MAX_PATHS = 64


def _in_scope_terminal_record(
    record: Mapping[str, Any], keep: Sequence[str]
) -> dict[str, Any]:
    """``record`` narrowed to the ``keep`` paths: hashes and both authorities.

    A sealed delta stays attached; it binds the full set it was sealed from,
    so it authenticates only when nothing was dropped, and an unverifiable one
    is left off by ``retained_terminal_rework_predecessor`` as for any retained
    worktree.
    """
    kept = set(keep)

    def narrowed(authority: object) -> object:
        if not isinstance(authority, dict):
            return authority
        sources = authority.get("sources")
        if isinstance(sources, dict):
            sources = {path: digest for path, digest in sources.items() if path in kept}
        elif isinstance(sources, list):
            sources = [
                source for source in sources
                if not isinstance(source, dict) or source.get("path") in kept
            ]
        return {**authority, "sources": sources}

    evidence = dict(record["evidence"])
    evidence["changed_paths"] = list(keep)
    hashes = evidence.get("changed_path_hashes")
    if isinstance(hashes, dict):
        evidence["changed_path_hashes"] = {
            path: digest for path, digest in hashes.items() if path in kept
        }
    if "python_candidate_authority" in evidence:
        evidence["python_candidate_authority"] = narrowed(
            evidence["python_candidate_authority"]
        )
    workspace = evidence.get("workspace")
    if isinstance(workspace, dict) and "python_candidate_authority" in workspace:
        evidence["workspace"] = {
            **workspace,
            "python_candidate_authority": narrowed(
                workspace["python_candidate_authority"]
            ),
        }
    return {**record, "evidence": evidence}


def _attempt_rework_carry(
    root: str | Path,
    task_id: str,
    card: Mapping[str, Any],
    terminal_record: Mapping[str, Any],
    terminal_runner: str,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Pin a failed attempt's in-scope, hash-verified changes for its retry.

    NF-2026-01662: a retry relaunched from HEAD while the attempt's changed
    files sat in its retained worktree.  Only paths inside the card's
    ``allowed_writes`` are carried, through the same authentication
    ``recover_blocked_rework`` applies; an out-of-scope path is recorded in the
    receipt and never carried.  Returns the descriptor, or ``None`` when
    nothing is carried, plus the ``predecessor_carry`` receipt naming why.
    """
    evidence = terminal_record.get("evidence")
    changed = evidence.get("changed_paths") if isinstance(evidence, dict) else None
    if not isinstance(changed, list) or not changed:
        return None, {"predecessor_carry": "no_changes"}
    allowed_writes = card.get("allowed_writes")
    allowed = allowed_writes if isinstance(allowed_writes, list) else []
    carried = [path for path in changed if _candidate_path_in_scope(path, allowed)]
    out_of_scope = sorted(
        {str(path)[:300] for path in changed if path not in carried}
    )[:_RETRY_CARRY_RECEIPT_MAX_PATHS]
    receipt: dict[str, Any] = {"predecessor_carry": "carried"}
    if out_of_scope:
        receipt["out_of_scope_paths"] = out_of_scope
    if not carried:
        receipt["predecessor_carry"] = "no_in_scope_changes"
        return None, receipt
    if len(carried) != len(changed):
        terminal_record = _in_scope_terminal_record(terminal_record, carried)
    try:
        predecessor, refusal = retained_terminal_rework_predecessor(
            root,
            task_id,
            card,
            terminal_event="terminal_failure",
            terminal_review=terminal_record,
            terminal_runner=terminal_runner,
            committed_drift_proof=_committed_drift_proof(
                root, allowed_writes, (terminal_record,)
            ),
        )
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        predecessor, refusal = None, f"predecessor_carry_failed:{type(exc).__name__}"
    if predecessor is None:
        receipt["predecessor_carry"] = refusal
        return None, receipt
    receipt["carried_paths"] = sorted(predecessor["changed_paths"])[
        :_RETRY_CARRY_RECEIPT_MAX_PATHS
    ]
    return predecessor, receipt


def terminal_retry_rework_carry(
    root: str | Path, task_id: str, card: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """The predecessor ``core.retry_terminal_task`` pins for a blocked attempt.

    The card's ``terminal_failure`` is an attestation: it must equal the
    newest ``terminal_failure`` event, exactly as ``recover_blocked_rework``
    requires before it reads a retained candidate.  Read-only; a failure is
    the receipt's named reason, never an exception -- except a failed
    attempt's base-drift conflict record that cannot be read (NF-2026-02723),
    which raises ``TaskStoreError("rework_base_drift_conflicts_unreadable:<Exc>")``
    so the retry refuses instead of launching without those conflicts.
    """
    terminal = card.get("terminal_failure")
    evidence = terminal.get("evidence") if isinstance(terminal, dict) else None
    if not isinstance(evidence, dict) or not evidence.get("changed_paths"):
        return None, {"predecessor_carry": "no_changes"}
    try:
        _readiness, db_path = _require_ready(root)
        conn = _connect(db_path, readonly=True)
        try:
            row = conn.execute(
                "SELECT runner, payload_json FROM task_events "
                "WHERE task_id=? AND event='terminal_failure' "
                "ORDER BY rowid DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None, {"predecessor_carry": "terminal_failure_event_missing"}
        payload = json.loads(str(row["payload_json"] or "{}"))
    except (TaskStoreError, sqlite3.Error, OSError, RuntimeError, ValueError):
        return None, {"predecessor_carry": "terminal_failure_event_unreadable"}
    if payload != terminal:
        return None, {
            "predecessor_carry": "retained_terminal_candidate_event_mismatch"
        }
    predecessor, receipt = _attempt_rework_carry(
        root, task_id, card, payload, str(row["runner"] or "")
    )
    if predecessor is not None:
        # NF-2026-02723: the failed attempt resolved its conflicted paths to
        # canonical bytes, so they are not among its changed paths; the
        # durable conflict record of that attempt rides on the descriptor.
        conflicts, source = _carried_base_drift_conflicts(
            db_path, task_id, str(predecessor.get("request_id") or ""), card
        )
        if source.startswith("unreadable:"):
            # Fail closed: launching without the conflicts would silently drop
            # the predecessor's edits on those paths, so the retry refuses
            # before core.retry_terminal_task writes anything.
            raise TaskStoreError(
                "rework_base_drift_conflicts_unreadable:" + source[len("unreadable:"):]
            )
        if source != "none":  # an attempt without conflicts keeps its receipt as before
            receipt["base_drift_conflicts_carry"] = source
        if conflicts:
            predecessor = {**predecessor, "base_drift_conflicts": conflicts}
            receipt["base_drift_conflict_paths"] = sorted(
                str(item["path"])[:300] for item in conflicts
            )[:_RETRY_CARRY_RECEIPT_MAX_PATHS]
    return predecessor, receipt


REWORK_BASE_DRIFT_CONFLICTS_EVENT = "rework_base_drift_conflicts"
REWORK_BASE_DRIFT_CONFLICTS_SCHEMA_ID = "aiworkhub.rework_base_drift_conflicts.v1"


def _carried_base_drift_conflicts(
    db_path: Path, task_id: str, request_id: str, card: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], str]:
    """The conflicts a terminal retry carries, and where they came from.

    The newest ``rework_base_drift_conflicts`` event of the failed attempt
    (``request_id``) wins; without one, conflicts an earlier carry put on the
    card's own predecessor are kept, so a chain of retries never drops them.
    An unreadable or malformed record is named, never treated as "none".
    """
    from .rework_overlay_packet import (
        REWORK_CONFLICT_STORE_BYTES,
        bound_rework_conflict_records,
    )

    try:
        conn = _connect(db_path, readonly=True)
        try:
            rows = conn.execute(
                "SELECT payload_json FROM task_events WHERE task_id=? AND event=? "
                "ORDER BY rowid DESC LIMIT 64",
                (task_id, REWORK_BASE_DRIFT_CONFLICTS_EVENT),
            ).fetchall()
        finally:
            conn.close()
        for row in rows:
            payload = json.loads(str(row["payload_json"] or "{}"))
            if isinstance(payload, dict) and payload.get("request_id") == request_id:
                records = bound_rework_conflict_records(
                    payload.get("conflicts"), REWORK_CONFLICT_STORE_BYTES
                )
                return records, "attempt_event"
        prior = card.get("rework_predecessor")
        carried = prior.get("base_drift_conflicts") if isinstance(prior, Mapping) else None
        if carried:
            return (
                bound_rework_conflict_records(carried, REWORK_CONFLICT_STORE_BYTES),
                "prior_predecessor",
            )
    except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError) as exc:
        return [], f"unreadable:{type(exc).__name__}"
    return [], "none"


def record_rework_base_drift_conflicts(
    root: str | Path,
    task_id: str,
    request_id: str,
    runner: str,
    conflicts: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Persist one launch's base-drift conflict records in ``task_events``.

    NF-2026-02723: the HOME notice dies with the attempt's worktree, so the
    records (bounded by ``REWORK_CONFLICT_STORE_BYTES``) are appended as one
    short transaction keyed by (task_id, request_id) for
    ``terminal_retry_rework_carry``.  Returns ``(ok, named reason)``.
    """
    from .rework_overlay_packet import (
        REWORK_CONFLICT_STORE_BYTES,
        bound_rework_conflict_records,
    )

    if not task_id or not request_id:
        return False, "rework_base_drift_conflicts_identity_missing"
    try:
        records = bound_rework_conflict_records(conflicts, REWORK_CONFLICT_STORE_BYTES)
    except ValueError as exc:
        return False, str(exc)[:300]
    if not records:
        return False, "rework_base_drift_conflicts_empty"
    now = datetime.now(timezone.utc).isoformat()
    payload = json.dumps(
        {
            "schema_id": REWORK_BASE_DRIFT_CONFLICTS_SCHEMA_ID,
            "task_id": task_id,
            "request_id": request_id,
            "conflicts": records,
            "recorded_at": now,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    try:
        _readiness, db_path = _require_ready(root)
        conn = _connect(db_path)
        try:
            conn.execute(
                "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (task_id, REWORK_BASE_DRIFT_CONFLICTS_EVENT, str(runner)[:120], payload, now),
            )
            conn.commit()
        finally:
            conn.close()
    except (TaskStoreError, sqlite3.Error, OSError, RuntimeError) as exc:
        return False, f"rework_base_drift_conflicts_write_failed:{type(exc).__name__}"
    return True, "recorded"


def review_ready_changed_path_hashes(
    root: str | Path, task_id: str, request_id: str
) -> dict[str, str | None] | None:
    """The bytes ``task_id``'s ``review_ready`` ledger row recorded for ``request_id``.

    NF-2026-01952: a legacy ``rejection_disposition`` carries no
    ``changed_path_hashes``, so the bytes the manager rejected are read back
    from the immutable ``terminal_review`` event that put that request in
    review.  Read-only; ``None`` whenever the row is absent, unreadable or
    names no non-empty map of string digests -- unknown is never a match.
    """
    if not task_id or not request_id:
        return None
    try:
        _readiness, db_path = _require_ready(root)
        conn = _connect(db_path, readonly=True)
        try:
            row = conn.execute(
                "SELECT payload_json FROM task_events "
                "WHERE task_id=? AND event='terminal_review' "
                "AND json_extract(payload_json, '$.request_id')=? "
                "AND json_extract(payload_json, '$.substatus')='review_ready' "
                "ORDER BY rowid DESC LIMIT 1",
                (task_id, request_id),
            ).fetchone()
        finally:
            conn.close()
        payload = json.loads(str(row["payload_json"])) if row is not None else None
    except (TaskStoreError, sqlite3.Error, OSError, RuntimeError, ValueError):
        return None
    evidence = payload.get("evidence") if isinstance(payload, dict) else None
    hashes = evidence.get("changed_path_hashes") if isinstance(evidence, dict) else None
    if not isinstance(hashes, dict) or not hashes or not all(
        # None seals a deleted path; "" is unknown and never matches.
        isinstance(path, str) and (digest is None or isinstance(digest, str) and digest)
        for path, digest in hashes.items()
    ):
        return None
    return dict(hashes)


def _transient_retry_rework_carry(
    root: str | Path,
    db_path: Path,
    task_id: str,
    *,
    request_id: str,
    budget: int,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """The predecessor ``mark_transient_retry`` pins for the attempt it requeues.

    A transient attempt records no terminal evidence, so the evidence the
    terminal path would have recorded is derived here, before the writer
    lease: the launch's own metadata (located through the process event
    ledger), the attempt's changed paths, and one capture of its retained
    worktree by the launcher's own evidence builder.  The result then passes
    the same authentication as a blocked attempt's.  Never raises.
    """
    from . import (
        process_event_ledger,
        process_launcher,
        process_launcher_evidence,
        task_retention,
        worker_workspace,
    )

    if not request_id:
        return None, {"predecessor_carry": "no_request_identity"}
    try:
        conn = _connect(db_path, readonly=True)
        try:
            row = conn.execute(
                "SELECT runner, card_json FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
        finally:
            conn.close()
        card = json.loads(str(row["card_json"] or "{}")) if row is not None else None
        if not isinstance(card, dict) or card.get("launch_request_id") != request_id:
            return None, {"predecessor_carry": "attempt_identity_mismatch"}
        if int(card.get("transient_retry_attempts") or 0) >= max(0, int(budget)):
            # The store refuses this retry; the terminal path records the delta.
            return None, {"predecessor_carry": "transient_retry_budget_exhausted"}
        events = process_event_ledger.events_for_requests(
            task_retention._process_event_log_path(root), [request_id]
        ).get(request_id, [])
        metadata_path = next(
            (
                str(event["metadata_path"])
                for event in reversed(events)
                if event.get("metadata_path")
            ),
            "",
        )
        if metadata_path:
            # Only the launcher's own metadata file for this request names the
            # attempt's workspace; a ledger row pointing anywhere else is not
            # read (the construction crash_retry_packet uses).
            launch_metadata = Path(
                os.environ.get(
                    process_launcher.PROCESS_DIR_ENV,
                    str(Path(root) / process_launcher.PROCESS_DIR_DEFAULT_REL),
                )
            ) / f"{request_id}.request.json"
            try:
                authenticated = (
                    not launch_metadata.is_symlink()
                    and Path(metadata_path).resolve(strict=True)
                    == launch_metadata.resolve(strict=True)
                )
            except (OSError, RuntimeError):
                authenticated = False
            if not authenticated:
                return None, {
                    "predecessor_carry": "attempt_launch_metadata_unauthenticated"
                }
        metadata = (
            # Read the verified launcher file itself, never the ledger-named
            # path again: a link could be retargeted between check and use.
            task_retention._read_request_metadata(launch_metadata)
            if metadata_path
            else None
        )
        if (
            metadata is None
            or metadata.get("task_id") != task_id
            or not isinstance(metadata.get("workspace"), dict)
        ):
            return None, {"predecessor_carry": "attempt_launch_metadata_unavailable"}
        workspace = worker_workspace.WorkerWorkspace.from_metadata(
            dict(metadata["workspace"])
        )
        if workspace.request_id != request_id:
            return None, {"predecessor_carry": "attempt_launch_metadata_unavailable"}
        # Nothing in the workspace is read until it is proven to be this
        # request's own runtime worktree of this repository.
        workspace_path = Path(str(metadata["workspace"].get("path") or ""))
        try:
            pinned = _pinned_runtime_worktree(
                Path(str(metadata["workspace"].get("repo") or "")).resolve(strict=True),
                Path(root).resolve(strict=True),
                workspace_path,
                workspace_path.resolve(strict=True),
                request_id,
                collected=False,
            )
        except (OSError, RuntimeError):
            pinned = False
        if not pinned:
            return None, {"predecessor_carry": "attempt_workspace_unpinned"}
        changed = worker_workspace.changed_paths(workspace)
        allowed_writes = card.get("allowed_writes")
        in_scope = [
            path
            for path in changed
            if isinstance(allowed_writes, list)
            and _candidate_path_in_scope(path, allowed_writes)
        ]
        # Only in-scope bytes are captured and sealed; the rest is recorded.
        evidence = (
            process_launcher_evidence.retained_candidate_seal_evidence(
                workspace, dict(metadata), request_id, in_scope, "processing"
            )
            if in_scope
            else {}
        )
    except (
        sqlite3.Error,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        KeyError,
        worker_workspace.WorkspaceError,
        worker_workspace.GitCommandTimeout,
    ) as exc:
        return None, {
            "predecessor_carry": f"attempt_changes_unreadable:{type(exc).__name__}"
        }
    record = {
        "request_id": request_id,
        "claim_epoch": card.get("claim_epoch"),
        "evidence": {**evidence, "request_id": request_id, "changed_paths": changed},
    }
    return _attempt_rework_carry(
        root, task_id, card, record, str(row["runner"] or "")
    )


def _infra_reject_replay_refusal(
    card: Mapping[str, Any], status: str, *, auto_mechanical: bool = False
) -> str | None:
    """Why this card may not take the reject handler's automatic replay, or None.

    NF-2026-02189: read under the recovery lease.  The card's own rejection is
    the authority, so a pending card reaches the replay only straight after an
    infrastructure reject that pinned this exact predecessor, and a predecessor
    is never synthesized from a terminal event on this path.

    NF-2026-03028: ``auto_mechanical`` (``_auto_mechanical_rejection``, proven
    under the same lease) also admits the pending card the review
    orchestrator's automatic mechanical return leaves; every other check holds.
    """
    from .accept_failure_cause import INFRA_REJECT_REPLAY_CATEGORIES
    from .validation_replay_policy import base_drift_replay_refusal

    if status not in {"blocked", "pending"}:
        return f"not_blocked:current={status}"
    rejection = card.get("rejection_disposition")
    # NF-2026-01156: an explicit validation_only reject replays whatever its
    # terminal category; anything but a literal True keeps the refusal.
    if (
        not isinstance(rejection, dict)
        or rejection.get("to") != status
        or (
            rejection.get("failure_category") not in INFRA_REJECT_REPLAY_CATEGORIES
            and rejection.get("validation_only") is not True
            and not auto_mechanical
        )
    ):
        return "infra_reject_replay_rejection_not_infrastructure"
    if (
        rejection.get("rejected_validation_only_replay") is True
        and base_drift_replay_refusal(rejection) is not None
    ):
        return "infra_reject_replay_already_replayed"
    predecessor = card.get("rework_predecessor")
    request_id = (
        str(predecessor.get("request_id") or "").strip()
        if isinstance(predecessor, dict)
        else ""
    )
    hashes = predecessor.get("changed_path_hashes") if isinstance(predecessor, dict) else None
    if not request_id or not isinstance(hashes, dict) or not hashes:
        return "validation_only_replay_missing_evidence"
    if str(rejection.get("request_id") or "").strip() != request_id:
        return "infra_reject_replay_predecessor_mismatch"
    return None


def _infra_replay_cap(
    conn: sqlite3.Connection,
    task_id: str,
    card: Mapping[str, Any],
    *,
    capped: bool = False,
) -> tuple[dict[str, Any] | None, bool]:
    """``(replay_key, already_replayed)`` for the reject handler's replay.

    NF-2026-02253: a validation_environment reject replayed the same candidate
    on every reject, and each replay hit the same sandbox launch error.  Read
    under the recovery lease: the key binds the pinned predecessor and the
    newest terminal failure, and an earlier ``blocked_rework_recovery`` that
    replayed the same candidate for the same failure signature refuses the
    replay.  A history row that cannot be read counts as that earlier replay.
    Other categories are not capped and get no key, unless ``capped``
    (NF-2026-03028: an automatic mechanical return's replay) puts them under
    the same once-per-(candidate, failure signature) cap.
    """
    from . import validation_replay_policy as policy

    rejection = card.get("rejection_disposition")
    category = (
        str(rejection.get("failure_category") or "") if isinstance(rejection, dict) else ""
    )
    if category not in policy.CAPPED_CATEGORIES and not capped:
        return None, False
    terminal_row = conn.execute(
        "SELECT payload_json FROM task_events WHERE task_id=? "
        "AND event IN ('terminal_review', 'terminal_failure') "
        "ORDER BY rowid DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    try:
        terminal = json.loads(str(terminal_row[0] or "{}")) if terminal_row else None
    except json.JSONDecodeError:
        terminal = None
    predecessor = card.get("rework_predecessor")
    key = policy.replay_key(
        task_id,
        predecessor if isinstance(predecessor, dict) else None,
        terminal if isinstance(terminal, dict) else None,
        category,
    )
    for (payload_json,) in conn.execute(
        "SELECT payload_json FROM task_events WHERE task_id=? "
        "AND event='blocked_rework_recovery' ORDER BY rowid DESC LIMIT ?",
        (task_id, policy.MAX_HISTORY_EVENTS),
    ).fetchall():
        try:
            payload = json.loads(str(payload_json or "{}"))
        except json.JSONDecodeError:
            return key, True
        if not isinstance(payload, dict):
            return key, True
        if payload.get("infra_reject_replay") is True and policy.same_failure(
            payload.get("automatic_replay_key"), key
        ):
            return key, True
    return key, False


def _auto_mechanical_rejection(
    conn: sqlite3.Connection, task_id: str, card: Mapping[str, Any]
) -> bool:
    """True when the card's pending rejection is the automatic mechanical return.

    NF-2026-03028: the review orchestrator returns a measured red candidate to
    ``pending`` with ``mechanical_failure_reason`` as the reject reason, and
    pins neither an infrastructure category nor ``validation_only``.  The proof
    is structured and system-written: the newest retained ``terminal_review``
    row of the rejected request must still measure that failure, and the
    rejection's pinned ``reason_identity`` must be that exact reason's
    identity.  Manager prose cannot pass it; an unreadable row refuses.
    """
    from .review_orchestrator import mechanical_failure_reason
    from .validation_replay_policy import MAX_HISTORY_EVENTS

    rejection = card.get("rejection_disposition")
    if not isinstance(rejection, Mapping) or rejection.get("to") != "pending":
        return False
    request_id = str(rejection.get("request_id") or "").strip()
    identity = rejection.get("reason_identity")
    if not request_id or not isinstance(identity, Mapping):
        return False
    for (payload_json,) in conn.execute(
        "SELECT payload_json FROM task_events WHERE task_id=? "
        "AND event='terminal_review' ORDER BY rowid DESC LIMIT ?",
        (task_id, MAX_HISTORY_EVENTS),
    ).fetchall():
        try:
            terminal = json.loads(str(payload_json or "{}"))
        except json.JSONDecodeError:
            return False
        if not isinstance(terminal, dict):
            return False
        if str(terminal.get("request_id") or "").strip() != request_id:
            continue
        reason = mechanical_failure_reason(
            {"terminal_review": terminal}, str(terminal.get("claim_epoch") or "")
        ).encode("utf-8")
        return (
            bool(reason)
            and identity.get("bytes") == len(reason)
            and identity.get("sha256") == hashlib.sha256(reason).hexdigest()
        )
    return False


def auto_mechanical_rejection_pending(
    root: str | Path, task_id: str, card: Mapping[str, Any]
) -> bool:
    """Read-only ``_auto_mechanical_rejection`` for the manager's replay route.

    NF-2026-03028: only routes the request; the recovery lease decides again.
    A store that cannot be read answers False, so the ordinary path refuses.
    """
    try:
        _readiness, db_path = _require_ready(root)
        conn = _connect(db_path, readonly=True)
    except (TaskStoreError, sqlite3.Error, OSError):
        return False
    try:
        return _auto_mechanical_rejection(conn, task_id, card)
    except sqlite3.Error:
        return False
    finally:
        conn.close()


# NF-2026-02597: a replay-of-a-replay whose identity-matching terminal row is
# ``finalize_failed`` refuses with ``<reason>:<request_id>``; the remedy is
# ``aiworkhub_agent_retry_finalization`` on that request, not another replay.
REPLAY_PREDECESSOR_FINALIZE_FAILED_REASON = (
    "validation_only_replay_predecessor_finalize_failed"
)


def replay_finalize_failed_next_action(state: object) -> dict[str, Any]:
    """Return the ``next_action`` entry for a finalize_failed refusal, else {}.

    retry_finalization re-enters finalization for the named replay request
    without relaunching the provider; any other refusal state adds nothing.
    """
    prefix = f"{REPLAY_PREDECESSOR_FINALIZE_FAILED_REASON}:"
    text = str(state)
    if not text.startswith(prefix):
        return {}
    return {
        "next_action": {
            "tool": "aiworkhub_agent_retry_finalization",
            "request_id": text[len(prefix):],
        }
    }


@_os_failure_names_its_operation
def recover_blocked_rework(
    root: str | Path,
    task_id: str,
    *,
    actor: str = "coordinator",
    feedback_reason: str = "",
    validation_only_replay: bool = False,
    clean_root_if_predecessor_missing: bool = False,
    validation_amendment: list[str] | None = None,
    applied_out: list[str] | None = None,
    scope_rejection_resolved: bool = False,
    allowed_writes_amendment: list[str] | None = None,
    allowed_writes_applied_out: list[str] | None = None,
    validation_amendment_mode: str = "append",
    validation_roles_amendment: list[str] | None = None,
    infra_reject_replay: bool = False,
    infra_reject_preimage_out: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Recover the same blocked task ID for rework when retained predecessor
    evidence and actionable residual feedback are present.

    ``validation_only_replay`` explicitly authorizes a validation-only
    replay recovery.  When True this fails closed unless the retained
    ``rework_predecessor`` carries a non-empty ``request_id`` and
    ``changed_path_hashes``; on success the exact provenance and the newly
    computed claim epoch are persisted on the recovered card as
    ``validation_only_replay_authorization``, scoped to this one episode.
    Default False preserves ordinary worker execution; a retained terminal
    failure may supply the same authenticated predecessor without granting
    validation-only execution.

    Fails closed on:
      - dependency, policy, or scope blockers (must be resolved first); only
        an explicit ``scope_rejection_resolved`` lifts ``scope_rejected``
      - blocked tasks without retained terminal predecessor evidence
      - blocked tasks without residual feedback
      - an explicit ``feedback_reason`` over ``MAX_REWORK_FEEDBACK_BYTES``
        (``feedback_reason_too_large:<bytes>><cap>``); a stored reject_review
        residual is bounded to the same cap instead
      - tasks with a live claim or in-process episode
      - non-blocked tasks
      - explicit validation_only_replay authorization lacking retained
        predecessor request_id or changed_path_hashes
      - ``scope_rejection_resolved`` when the terminal substatus is not
        ``scope_rejected`` (``scope_rejection_resolution_not_applicable:*``),
        without a non-empty ``feedback_reason`` in this call
        (``scope_rejection_resolution_requires_feedback``; a stored
        reject_review reason does not count), with ``validation_only_replay``
        (``scope_rejection_resolution_incompatible_with_validation_replay``),
        or without a recorded rejected request identity

    ``scope_rejection_resolved`` (NF-2026-01169) is the verified manager's
    audited resolution of a ``scope_rejected`` card on the same task ID; a card
    retention later blocked as ``finalize_failed`` for that same rejected
    request stays admissible (NF-2026-01350).  The recovery is always clean-root, whether or not the rejected worktree still
    exists: that worktree holds out-of-scope writes and unsealed in-scope
    bytes, so ``rework_predecessor`` is removed and nothing is materialized.
    ``clean_root_recovery_authorization`` records recovery_mode
    ``clean_root_scope_rejection_resolved``, the rejected request ID, the
    bounded scope-violation text and the SHA-256 of the feedback.  No worktree
    is deleted or modified; ``clean_root_if_predecessor_missing`` is neither
    required nor harmful.

    ``clean_root_if_predecessor_missing`` is an explicit coordinator escape
    hatch for an ordinary rework episode whose hash-pinned predecessor
    workspace has either been removed by retention or is an exact retained
    overlay that Source Graph rejected as syntactically unparsable.  The latter
    requires a system-recorded launch blocker plus an exact path and SHA-256
    match.  It preserves predecessor identity and hashes as audit evidence,
    removes only the stale materialization authority, and records a clean-root
    authorization.  It is incompatible with validation-only replay, which
    requires the original bytes.

    A timed-out candidate whose worktree retention collected is not missing
    when the delta sealed at termination authenticates (NF-2026-00594):
    ordinary recovery pins that exact delta for the successor to materialize,
    and the clean-root escape fails closed rather than discard its bytes.

    Nor is a validation-only replay predecessor whose worktree retention
    collected after sealing its ``rework_delta`` (NF-2026-01655): when that
    descriptor authenticates, the worktree is rebuilt from it at the
    predecessor's ``base_oid`` before the lease, the lease re-authenticates
    the same delta on the locked card, every replay check then runs unchanged
    on the rebuilt bytes, and the rebuild is removed afterwards.  An absent,
    invalid, tampered or since-changed delta, a rebuilt path whose hash
    differs, or an earlier rebuild that could not be removed keeps
    ``validation_only_replay_workspace_invalid``.

    Idempotent: returns ``(True, "already_recovered")`` when a prior recovery
    already re-queued the same task, without duplicating audit history.  A
    pending recovered task may still receive the explicit clean-root
    authorization once when its predecessor is demonstrably missing.

    ``validation_amendment`` appends its new (deduped) commands to the card's
    ``validation`` -- and a matching ``generic`` role where
    ``validation_roles`` exists -- inside this same transaction, so the next
    attempt's terminal validation runs them.  ``applied_out`` receives exactly
    the commands a committed branch persisted: an idempotent
    ``already_recovered`` return commits nothing and therefore reports nothing,
    so a receipt can never name a command the stored card lacks.  The
    amendment is validated before any branch is chosen, so an amendment that
    would exceed MAX_PATHS_PER_FIELD is refused with
    ``invalid_validation_amendment:validation_amendment_exceeds_limit`` even
    when the task is already recovered; an idempotent success never silently
    drops a caller's amendment.

    ``validation_amendment_mode`` (NF-2026-01984) = append (default, the
    behaviour above) | replace | remove, with ``validation_roles_amendment``
    for replace; see ``apply_validation_amendment_mode``.  ``applied_out`` then
    receives the installed (replace) or removed (remove) commands.

    ``allowed_writes_amendment`` (NF-2026-01701) widens ``allowed_writes``
    add-only through ``apply_allowed_writes_amendment`` -- the same history
    entry reject_review records, bound to the card's ``launch_request_id`` --
    inside this same transaction, and ``allowed_writes_applied_out`` follows
    the ``applied_out`` rule.  It is refused with ``validation_only_replay``
    (``allowed_writes_amendment_conflicts_with_validation_only_replay``)
    before anything is read, because a replay keeps the exact sealed scope.

    ``infra_reject_replay`` (NF-2026-02189) is the reject handler's automatic
    replay, and it requires ``validation_only_replay``.  It also admits the
    pending card a default reject leaves, but only through
    ``_infra_reject_replay_refusal``: the card's own rejection must be an
    infrastructure one for this exact status and must pin the retained
    predecessor, which needs a non-empty ``request_id`` and
    ``changed_path_hashes``.  ``infra_reject_preimage_out`` receives the row
    this lease read, for ``undo_infra_reject_replay``.
    """
    if infra_reject_replay and not validation_only_replay:
        return False, "infra_reject_replay_requires_validation_only_replay"
    if allowed_writes_amendment and validation_only_replay:
        return False, "allowed_writes_amendment_conflicts_with_validation_only_replay"
    # NF-2026-01352: an explicit feedback over the cap is refused before any
    # read or write; the stored recovery_feedback used to be cut at 2000 chars.
    explicit_feedback_bytes = len(str(feedback_reason or "").strip().encode("utf-8"))
    if explicit_feedback_bytes > MAX_REWORK_FEEDBACK_BYTES:
        return False, (
            f"feedback_reason_too_large:{explicit_feedback_bytes}>"
            f"{MAX_REWORK_FEEDBACK_BYTES}"
        )
    _readiness, db_path = _require_ready(root)
    from .successful_rework_recovery import (
        SuccessfulReworkRecoveryError,
        prepare_blocked_recovery,
    )

    # Native callers have already passed the manager/write gate. Retained
    # filesystem verification and sealing must finish before the writer lease.
    # A scope-rejection resolution never reads or seals predecessor bytes.
    try:
        successful_preparation = (
            None if clean_root_if_predecessor_missing or scope_rejection_resolved else
            prepare_blocked_recovery(Path(root), db_path, task_id, feedback_reason)
        )
    except (SuccessfulReworkRecoveryError, OSError, ValueError) as exc:
        # NF-2026-02799: the specific refusal, never the collapsed code.
        refusal = (
            str(exc) or "successful_rework_artifacts_invalid"
            if isinstance(exc, SuccessfulReworkRecoveryError)
            else "successful_rework_artifacts_invalid"
        )
        if validation_only_replay:
            refusal = _replay_preparation_refusal(db_path, task_id, refusal)
        return False, refusal
    # NF-2026-01160: the untouched-worktree proof spawns git, so it runs here,
    # before the lease; under the lease nothing is spawned: its HEAD anchor is
    # re-read and its worktree stat fingerprint recomputed and compared.
    # NF-2026-02704: the same proof also serves a derived clean root, so it no
    # longer waits for the explicit flag; it still runs no git unless the card
    # is a no-candidate terminal failure with a present worktree.
    untouched_proof = (
        _pre_lease_untouched_no_candidate_proof(root, db_path, task_id)
        if not validation_only_replay and not scope_rejection_resolved
        else None
    )
    # NF-2026-01559: the committed-drift git proof also runs before the lease.
    committed_drift_proof = (
        {}
        if scope_rejection_resolved
        else _pre_lease_committed_drift_proof(root, db_path, task_id)
    )
    # NF-2026-01655: a replay predecessor whose worktree retention collected
    # after sealing its rework delta is rebuilt from that delta on entry --
    # before the lease, since provisioning spawns git -- and removed after it.
    # The lease re-authenticates that delta on the locked card before the
    # rebuilt bytes may count (``_replay_rebuild_holds``).
    replay_rebuild = _collected_replay_predecessor_rebuild(
        root,
        db_path,
        task_id,
        enabled=(
            validation_only_replay
            and not clean_root_if_predecessor_missing
            and not scope_rejection_resolved
        ),
    )
    # Serialized on the same lease as the terminal transitions. Its four
    # ``conn.commit()`` calls are MUTUALLY EXCLUSIVE branch exits, not four
    # sequential transactions -- every one is immediately followed by a
    # ``return`` -- so a single ``_begin_immediate`` here reproduces each
    # branch's one-transaction semantics exactly. The only filesystem work
    # done under it is path resolution and ``exists()`` stats, plus (replay
    # only, NF-2026-03078) the bounded predecessor-gate read of the process
    # ledger projection and request packet; nothing spawns a subprocess, so
    # the hold stays on the order of the SQLite work.
    with replay_rebuild as rebuild_state, _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT task_id, runner, topic, status, worker_status, claimed_by, "
            "claimed_at, card_json FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_not_found"

        if successful_preparation and dict(row) != successful_preparation["row"]:
            return False, "successful_rework_episode_changed"
        current_canonical = canonical_status(dict(row))

        try:
            card = json.loads(str(row["card_json"] or "{}"))
        except json.JSONDecodeError:
            return False, "card_json_invalid"
        if not isinstance(card, dict):
            return False, "card_json_not_dict"

        infra_reject_pending = False
        infra_replay_key: dict[str, Any] | None = None
        if infra_reject_replay:
            # NF-2026-03028: an automatic mechanical return, proven here.
            auto_mechanical = _auto_mechanical_rejection(conn, task_id, card)
            infra_refusal = _infra_reject_replay_refusal(
                card, current_canonical, auto_mechanical=auto_mechanical
            )
            if infra_refusal is not None:
                return False, infra_refusal
            # NF-2026-02253: one automatic replay per failure signature.
            infra_replay_key, repeated = _infra_replay_cap(
                conn, task_id, card, capped=auto_mechanical
            )
            if repeated:
                from .validation_replay_policy import REPEATED_REFUSAL

                return False, REPEATED_REFUSAL
            infra_reject_pending = current_canonical == "pending"
            if infra_reject_preimage_out is not None:
                infra_reject_preimage_out.update(dict(conn.execute(
                    "SELECT status, worker_status, claimed_by, claimed_at, started_at, "
                    "completed_at, card_json FROM tasks WHERE task_id=?",
                    (task_id,),
                ).fetchone()))

        # The amendment mutates the in-memory ``card`` here, so every branch
        # that serializes ``card`` persists it -- but the idempotent branches
        # below return True *before* any ``conn.commit()`` and persist nothing.
        # Reporting from here would name commands the stored card does not
        # carry, so ``applied_out`` is filled only by ``report_applied_amendment``
        # on a branch that has actually committed (NF-2026-01151).
        pending_amendment: list[str] = []
        if validation_amendment:
            try:
                pending_amendment = apply_validation_amendment_mode(
                    card,
                    validation_amendment,
                    mode=validation_amendment_mode,
                    roles=validation_roles_amendment,
                )
            except ValueError as exc:
                return False, f"invalid_validation_amendment:{exc}"
        pending_allowed_writes: list[str] = []
        if allowed_writes_amendment:
            try:
                pending_allowed_writes = apply_allowed_writes_amendment(
                    card,
                    allowed_writes_amendment,
                    actor=actor,
                    request_id=str(card.get("launch_request_id") or ""),
                )
            except ValueError as exc:
                return False, f"invalid_allowed_writes_amendment:{exc}"

        def report_applied_amendment() -> None:
            if applied_out is not None and pending_amendment:
                applied_out.extend(pending_amendment)
            if allowed_writes_applied_out is not None and pending_allowed_writes:
                allowed_writes_applied_out.extend(pending_allowed_writes)

        if str(card.get("topic") or row["topic"] or "") == "quality_review":
            return False, "quality_review_recovery_requires_bound_relaunch"

        if scope_rejection_resolved:
            if validation_only_replay:
                return False, (
                    "scope_rejection_resolution_incompatible_with_validation_replay"
                )
            # The manager's resolution must arrive with this call; a stored
            # reject_review residual is not a scope-rejection resolution.
            if not str(feedback_reason or "").strip():
                return False, "scope_rejection_resolution_requires_feedback"

        if clean_root_if_predecessor_missing and validation_only_replay:
            return False, "clean_root_incompatible_with_validation_only_replay"

        clean_root_terminal_failure_evidence: dict[str, Any] | None = None
        # NF-2026-02704: set when a no-candidate predecessor derived the clean
        # root itself; never set from the explicit flag.
        clean_root_derived = False

        def clean_root_predecessor_authority() -> tuple[bool, str, dict[str, Any]]:
            if clean_root_terminal_failure_evidence is not None:
                return True, "no_candidate", dict(
                    clean_root_terminal_failure_evidence
                )
            predecessor = card.get("rework_predecessor")
            if not isinstance(predecessor, dict):
                return False, "clean_root_rework_predecessor_invalid", {}
            request_id = str(predecessor.get("request_id") or "").strip()
            hashes = predecessor.get("changed_path_hashes")
            workspace = predecessor.get("workspace")
            if (
                len(request_id) != 32
                or any(ch not in "0123456789abcdef" for ch in request_id)
                or not isinstance(hashes, dict)
                or not hashes
            ):
                return False, "clean_root_rework_predecessor_invalid", {}
            for raw_path, expected_hash in hashes.items():
                if not isinstance(raw_path, str):
                    return False, "clean_root_rework_predecessor_invalid", {}
                path_parts = raw_path.split("/")
                if (
                    not raw_path
                    or raw_path.startswith("/")
                    or "\\" in raw_path
                    or any(part in {"", ".", ".."} for part in path_parts)
                ):
                    return False, "clean_root_rework_predecessor_invalid", {}
                if expected_hash is not None and (
                    not isinstance(expected_hash, str)
                    or len(expected_hash) != 64
                    or any(
                        ch not in "0123456789abcdef" for ch in expected_hash
                    )
                ):
                    return False, "clean_root_rework_predecessor_invalid", {}
            if not isinstance(workspace, dict):
                return False, "clean_root_rework_workspace_invalid", {}
            if str(workspace.get("request_id") or "").strip() != request_id:
                return False, "clean_root_rework_identity_mismatch", {}
            try:
                authority_repo = Path(str(workspace.get("repo") or "")).resolve()
                expected_repo = Path(root).resolve()
                source_workspace = Path(str(workspace.get("path") or ""))
            except (OSError, RuntimeError, ValueError):
                return False, "clean_root_rework_workspace_invalid", {}
            if authority_repo != expected_repo or not source_workspace.is_absolute():
                return False, "clean_root_rework_identity_mismatch", {}
            if source_workspace.is_symlink():
                return False, "clean_root_rework_workspace_invalid", {}
            if not source_workspace.exists():
                return True, "missing", {
                    "predecessor_request_id": request_id,
                    "changed_path_hashes": dict(hashes),
                    "missing_workspace": str(source_workspace),
                    "recovery_mode": "clean_root_missing_predecessor",
                }

            # A failed Source Graph overlay extraction can leave an exact,
            # hash-pinned predecessor physically present but unusable.  The
            # ordinary recovery path would replay that same broken tree
            # forever, while the old clean-root escape hatch rejected it only
            # because it still existed.  Permit the explicit coordinator
            # escape only for the narrow, system-recorded parse failure and
            # only after proving the offending bytes still match the sealed
            # predecessor identity.
            blocker = card.get("operational_blocker")
            blocker_reason = (
                str(blocker.get("reason") or "")
                if isinstance(blocker, dict)
                and str(blocker.get("kind") or "") == "launch_blocked"
                else ""
            )
            marker = "rework_overlay_extract_failed:"
            if marker not in blocker_reason:
                return False, "clean_root_rework_workspace_still_available", {}
            failure_identity = blocker_reason.split(marker, 1)[1]
            try:
                failed_path, extraction_status = failure_identity.rsplit(":", 1)
            except ValueError:
                return False, "clean_root_rework_unusable_identity_invalid", {}
            if extraction_status != "parse_error_fail_closed" or failed_path not in hashes:
                return False, "clean_root_rework_unusable_identity_invalid", {}
            try:
                expected_workspace_path = (
                    expected_repo
                    / ".aiworkhub"
                    / "runtime"
                    / "worktrees"
                    / request_id
                    / "worktree"
                )
                expected_workspace = expected_workspace_path.resolve(strict=True)
                resolved_workspace = source_workspace.resolve(strict=True)
                candidate = source_workspace.joinpath(*failed_path.split("/"))
                resolved_candidate = candidate.resolve(strict=True)
            except (OSError, RuntimeError, ValueError):
                return False, "clean_root_rework_unusable_bytes_invalid", {}
            if (
                source_workspace != expected_workspace_path
                or resolved_workspace != expected_workspace
                or any(
                    path.is_symlink()
                    for path in (
                        expected_repo / ".aiworkhub",
                        expected_repo / ".aiworkhub" / "runtime",
                        expected_repo / ".aiworkhub" / "runtime" / "worktrees",
                        expected_workspace_path.parent,
                        expected_workspace_path,
                    )
                )
                or candidate.is_symlink()
                or not resolved_candidate.is_file()
                or not resolved_candidate.is_relative_to(resolved_workspace)
            ):
                return False, "clean_root_rework_unusable_bytes_invalid", {}
            expected_hash = hashes.get(failed_path)
            if sha256_file(resolved_candidate) != expected_hash:
                return False, "clean_root_rework_candidate_hash_mismatch", {}
            return True, "unusable", {
                "predecessor_request_id": request_id,
                "changed_path_hashes": dict(hashes),
                "unusable_workspace": str(source_workspace),
                "unusable_path": failed_path,
                "unusable_reason": blocker_reason,
                "recovery_mode": "clean_root_unusable_predecessor",
            }

        already = conn.execute(
            "SELECT 1 FROM task_events "
            "WHERE task_id=? AND event='blocked_rework_recovery' LIMIT 1",
            (task_id,),
        ).fetchone()
        pending_clean_root_blocker = (
            current_canonical == "pending"
            and clean_root_if_predecessor_missing
            and isinstance(card.get("operational_blocker"), dict)
            and str(card["operational_blocker"].get("kind") or "")
            == "launch_blocked"
        )
        # NF-2026-02189: an earlier recovery's event does not make this reject's
        # first replay idempotent; it goes through the full retained-bytes checks.
        if (already is not None or pending_clean_root_blocker) and not infra_reject_pending:
            if current_canonical == "pending" and scope_rejection_resolved:
                # A replay of the scope-rejection resolution is idempotent; it
                # never consumes or rebinds another recovery's authorization.
                scope_authorization = card.get("clean_root_recovery_authorization")
                if (
                    already is not None
                    and isinstance(scope_authorization, dict)
                    and scope_authorization.get("recovery_mode")
                    == "clean_root_scope_rejection_resolved"
                    and scope_authorization.get("task_id") == task_id
                    and scope_authorization.get("claim_epoch")
                    == card.get("claim_epoch")
                    and scope_authorization.get("one_episode_binding") is True
                ):
                    return True, "already_recovered"
                return False, "scope_rejection_resolution_not_applicable:pending"
            if current_canonical == "pending":
                clean_root_authorization = card.get(
                    "clean_root_recovery_authorization"
                )
                if (
                    already is not None
                    and clean_root_if_predecessor_missing
                    and isinstance(clean_root_authorization, dict)
                    and clean_root_authorization.get("task_id") == task_id
                    and clean_root_authorization.get("claim_epoch")
                    == card.get("claim_epoch")
                    and clean_root_authorization.get("one_episode_binding")
                    is True
                ):
                    return True, "already_recovered"
                if validation_only_replay:
                    predecessor = card.get("rework_predecessor")
                    if not isinstance(predecessor, dict):
                        return False, "validation_only_replay_missing_evidence"
                    predecessor_request_id = str(
                        predecessor.get("request_id") or ""
                    ).strip()
                    predecessor_changed_path_hashes = predecessor.get(
                        "changed_path_hashes"
                    )
                    claim_epoch = card.get("claim_epoch")
                    if (
                        not predecessor_request_id
                        or not isinstance(predecessor_changed_path_hashes, dict)
                        or not predecessor_changed_path_hashes
                    ):
                        return False, "validation_only_replay_missing_evidence"
                    if type(claim_epoch) is not int or claim_epoch < 1:
                        return False, "validation_only_replay_claim_epoch_invalid"

                    current_authorization = card.get(
                        "validation_only_replay_authorization"
                    )
                    sealed_lineage = card.get("validation_only_replay_lineage")
                    if not isinstance(sealed_lineage, dict):
                        return False, "validation_only_replay_lineage_invalid"
                    predecessor_workspace = predecessor.get("workspace")
                    if not isinstance(predecessor_workspace, dict):
                        return False, "validation_only_replay_workspace_invalid"
                    if not _replay_rebuild_holds(
                        rebuild_state, root, task_id, predecessor
                    ):
                        return False, "validation_only_replay_workspace_invalid"
                    if isinstance(predecessor_workspace, dict):
                        carried_hashes = sealed_lineage.get(
                            "changed_path_hashes"
                        )
                        allowed_writes = card.get("allowed_writes")
                        predecessor_task_id = str(
                            predecessor.get("task_id") or ""
                        ).strip()
                        predecessor_claim_epoch = predecessor.get("claim_epoch")
                        lineage_request_id = str(
                            sealed_lineage.get("predecessor_request_id") or ""
                        ).strip()
                        lineage_claim_epoch = sealed_lineage.get(
                            "predecessor_claim_epoch"
                        )
                        lineage_event_rows = conn.execute(
                            "SELECT payload_json FROM task_events WHERE task_id=? "
                            "AND event IN ('blocked_rework_recovery', "
                            "'blocked_rework_validation_replay_reauthorized') "
                            "ORDER BY event_id DESC",
                            (task_id,),
                        ).fetchall()
                        lineage_authenticated = False
                        for lineage_event_row in lineage_event_rows:
                            try:
                                lineage_event = json.loads(
                                    str(lineage_event_row["payload_json"] or "{}")
                                )
                            except json.JSONDecodeError:
                                continue
                            if (
                                isinstance(lineage_event, dict)
                                and lineage_event.get(
                                    "validation_only_replay_lineage"
                                )
                                == sealed_lineage
                            ):
                                lineage_authenticated = True
                                break
                        try:
                            expected_repo = Path(root).resolve(strict=True)
                            authority_repo = Path(
                                str(predecessor_workspace.get("repo") or "")
                            ).resolve(strict=True)
                            workspace_path = Path(
                                str(predecessor_workspace.get("path") or "")
                            )
                            resolved_workspace = workspace_path.resolve(strict=True)
                        except (OSError, RuntimeError, ValueError):
                            return False, "validation_only_replay_workspace_invalid"
                        if (
                            sealed_lineage.get("schema_id")
                            != "aiworkhub.validation_only_replay_lineage.v1"
                            or sealed_lineage.get("task_id") != task_id
                            or sealed_lineage.get("repo") != str(expected_repo)
                            or not lineage_request_id
                            or type(lineage_claim_epoch) is not int
                            or lineage_claim_epoch < 1
                            or not lineage_authenticated
                            or predecessor_task_id != task_id
                            or type(predecessor_claim_epoch) is not int
                            or predecessor_claim_epoch != claim_epoch
                            or str(
                                predecessor_workspace.get("request_id") or ""
                            ).strip()
                            != predecessor_request_id
                            or authority_repo != expected_repo
                            or not isinstance(allowed_writes, list)
                            or not allowed_writes
                            or set(
                                predecessor.get("allowed_writes") or allowed_writes
                            )
                            != set(allowed_writes)
                            or set(
                                predecessor_workspace.get("allowed_writes") or ()
                            )
                            != set(allowed_writes)
                            or not isinstance(carried_hashes, dict)
                            or not carried_hashes
                            or not workspace_path.is_absolute()
                            or workspace_path.is_symlink()
                            or not resolved_workspace.is_dir()
                            or _validation_only_replay_configured_workspace_rejected(
                                expected_repo,
                                predecessor_request_id,
                                resolved_workspace,
                            )
                        ):
                            return False, "validation_only_replay_predecessor_invalid"
                        lineage_hashes = {
                            **carried_hashes,
                            **predecessor_changed_path_hashes,
                        }
                        # NF-2026-02380: every refusal names the failing rule
                        # and path.  A None hash is a path sealed as deleted
                        # (process_launcher_acceptance.changed_path_hashes);
                        # it must still be absent.  Candidate rules read as
                        # <observed>_expected_<sealed>.
                        for raw_path, expected_hash in lineage_hashes.items():
                            shown = str(raw_path)[:300]
                            if (
                                not isinstance(raw_path, str)
                                or not raw_path
                                or raw_path.startswith("/")
                                or "\\" in raw_path
                                or any(
                                    part in {"", ".", ".."}
                                    for part in raw_path.split("/")
                                )
                            ):
                                return (
                                    False,
                                    "validation_only_replay_manifest_invalid:"
                                    f"key_shape:{shown}",
                                )
                            if not _candidate_path_in_scope(raw_path, allowed_writes):
                                return (
                                    False,
                                    "validation_only_replay_manifest_invalid:"
                                    f"not_in_allowed_writes:{shown}",
                                )
                            if expected_hash is not None and (
                                not isinstance(expected_hash, str)
                                or len(expected_hash) != 64
                                or any(
                                    ch not in "0123456789abcdef"
                                    for ch in expected_hash
                                )
                            ):
                                return (
                                    False,
                                    "validation_only_replay_manifest_invalid:"
                                    f"hash_shape:{shown}",
                                )
                            path_parts = raw_path.split("/")
                            if _replay_path_has_symlink_parent(
                                resolved_workspace, path_parts
                            ):
                                return (
                                    False,
                                    "validation_only_replay_candidate_invalid:"
                                    f"symlink_parent:{shown}",
                                )
                            candidate = resolved_workspace.joinpath(*path_parts)
                            if expected_hash is None:
                                absent_refusal = _replay_sealed_absent_refusal(
                                    resolved_workspace, candidate, shown
                                )
                                if absent_refusal is not None:
                                    return False, absent_refusal
                                continue
                            try:
                                candidate_stat = candidate.lstat()
                                resolved_candidate = candidate.resolve(strict=True)
                            except FileNotFoundError:
                                return (
                                    False,
                                    "validation_only_replay_candidate_invalid:"
                                    f"absent_expected_present:{shown}",
                                )
                            except OSError:
                                return (
                                    False,
                                    "validation_only_replay_candidate_invalid:"
                                    f"unreadable:{shown}",
                                )
                            if (
                                candidate.is_symlink()
                                or not candidate.is_file()
                                or candidate_stat.st_nlink != 1
                                or not resolved_candidate.is_relative_to(
                                    resolved_workspace
                                )
                            ):
                                return (
                                    False,
                                    "validation_only_replay_candidate_invalid:"
                                    f"not_regular_file:{shown}",
                                )
                            # NF-2026-00943: one no-follow open, single-link
                            # regular-file proof and a capped streamed hash.
                            candidate_digest, digest_refusal = (
                                _replay_candidate_sha256(candidate)
                            )
                            if candidate_digest is None:
                                return (
                                    False,
                                    "validation_only_replay_candidate_invalid:"
                                    f"{digest_refusal}:{shown}",
                                )
                            if candidate_digest != expected_hash:
                                return (
                                    False,
                                    "validation_only_replay_hash_mismatch:"
                                    f"hash_mismatch:{shown}",
                                )
                        predecessor_changed_path_hashes = lineage_hashes
                        predecessor["changed_path_hashes"] = dict(lineage_hashes)
                        predecessor["changed_paths"] = list(lineage_hashes)
                        # NF-2026-02293: the contract the replayed bytes were
                        # reviewed against, by the one owner of that rule.
                        from .review_orchestrator import contract_identity_digest

                        card["validation_only_replay_lineage"] = {
                            "schema_id": "aiworkhub.validation_only_replay_lineage.v1",
                            "task_id": task_id,
                            "repo": str(expected_repo),
                            "predecessor_request_id": predecessor_request_id,
                            "predecessor_claim_epoch": claim_epoch,
                            "changed_path_hashes": dict(lineage_hashes),
                            "contract_identity_sha256": contract_identity_digest(card),
                        }

                    # A task can complete a validation-only replay, be rejected
                    # back to pending with a newly pinned predecessor, and then
                    # need another provider-free validation episode.  The first
                    # recovery event is append-only history; it must not make
                    # the stale one-episode authorization look idempotent.  Bind
                    # a fresh authorization to the *current* predecessor and
                    # claim epoch instead of reusing the earlier episode.
                    now = datetime.now(timezone.utc).isoformat()
                    authorization = {
                        "task_id": task_id,
                        "actor": actor,
                        "predecessor_request_id": predecessor_request_id,
                        "changed_path_hashes": dict(
                            predecessor_changed_path_hashes
                        ),
                        "authorized_at": now,
                        "next_claim_epoch": claim_epoch,
                        "one_episode_binding": True,
                    }
                    if isinstance(current_authorization, dict) and all(
                        current_authorization.get(key) == authorization[key]
                        for key in (
                            "task_id",
                            "predecessor_request_id",
                            "changed_path_hashes",
                            "next_claim_epoch",
                            "one_episode_binding",
                        )
                    ):
                        return True, "already_recovered"
                    card["validation_only_replay_authorization"] = authorization
                    card.pop("operational_blocker", None)
                    cur = conn.execute(
                        "UPDATE tasks SET updated_at=?, card_json=? "
                        "WHERE task_id=? AND status='pending'",
                        (
                            now,
                            json.dumps(
                                card, ensure_ascii=False, sort_keys=True
                            ),
                            task_id,
                        ),
                    )
                    if cur.rowcount != 1:
                        conn.rollback()
                        return False, "validation_only_replay_rebind_conflict"
                    conn.execute(
                        "INSERT INTO task_events(task_id, event, runner, "
                        "payload_json, created_at) VALUES "
                        "(?, 'blocked_rework_validation_replay_reauthorized', "
                        "?, ?, ?)",
                        (
                            task_id,
                            actor[:120],
                            json.dumps(
                                {
                                    **authorization,
                                    "actor": actor[:120],
                                    "recorded_at": now,
                                    "validation_only_replay_lineage": card.get(
                                        "validation_only_replay_lineage"
                                    ),
                                },
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                            now,
                        ),
                    )
                    conn.commit()
                    report_applied_amendment()
                    return True, "recovered_validation_only_replay"
                if not clean_root_if_predecessor_missing:
                    stale_authorization = card.get(
                        "validation_only_replay_authorization"
                    )
                    if not isinstance(stale_authorization, dict):
                        return True, "already_recovered"
                    now = datetime.now(timezone.utc).isoformat()
                    card.pop("validation_only_replay_authorization", None)
                    card.pop("operational_blocker", None)
                    cur = conn.execute(
                        "UPDATE tasks SET updated_at=?, card_json=? "
                        "WHERE task_id=? AND status='pending'",
                        (
                            now,
                            json.dumps(
                                card, ensure_ascii=False, sort_keys=True
                            ),
                            task_id,
                        ),
                    )
                    if cur.rowcount != 1:
                        conn.rollback()
                        return False, "ordinary_rework_authorization_consume_conflict"
                    conn.execute(
                        "INSERT INTO task_events(task_id, event, runner, "
                        "payload_json, created_at) VALUES "
                        "(?, 'blocked_rework_validation_replay_authorization_consumed', "
                        "?, ?, ?)",
                        (
                            task_id,
                            actor[:120],
                            json.dumps(
                                {
                                    "actor": actor[:120],
                                    "claim_epoch": card.get("claim_epoch"),
                                    "consumed_authorization": stale_authorization,
                                    "recorded_at": now,
                                },
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                            now,
                        ),
                    )
                    conn.commit()
                    report_applied_amendment()
                    return True, "consumed_stale_validation_only_replay_authorization"
                allowed, reason, clean_root_evidence = clean_root_predecessor_authority()
                if not allowed:
                    return False, reason
                now = datetime.now(timezone.utc).isoformat()
                card.pop("rework_predecessor", None)
                card.pop("operational_blocker", None)
                card["clean_root_recovery_authorization"] = {
                    **clean_root_evidence,
                    "task_id": task_id,
                    "actor": actor,
                    "authorized_at": now,
                    "claim_epoch": card.get("claim_epoch"),
                    "one_episode_binding": True,
                }
                card["recovery_mode"] = str(clean_root_evidence["recovery_mode"])
                conn.execute(
                    "UPDATE tasks SET updated_at=?, card_json=? WHERE task_id=?",
                    (now, json.dumps(card, ensure_ascii=False, sort_keys=True), task_id),
                )
                conn.execute(
                    "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
                    "VALUES (?, 'blocked_rework_clean_root_authorized', ?, ?, ?)",
                    (
                        task_id,
                        actor[:120],
                        json.dumps(
                            {
                                **clean_root_evidence,
                                "claim_epoch": card.get("claim_epoch"),
                                "actor": actor[:120],
                                "recorded_at": now,
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                        now,
                    ),
                )
                conn.commit()
                report_applied_amendment()
                return True, "recovered_clean_root"

        if current_canonical != "blocked" and not infra_reject_pending:
            return False, f"not_blocked:current={current_canonical}"

        worker_status = str(row["worker_status"] or "").strip()
        claimed_by = str(row["claimed_by"] or "").strip()
        if worker_status in {"claimed", "in_progress"} or (
            claimed_by and worker_status not in {
                "launch_failed", "timed_out", "token_budget_exceeded",
                "output_budget_exceeded", "worker_failed", "finalize_failed",
                "cancelled", "liveness_lost", "process_lost", "stale",
                "validation_failed", "required_output_unchanged",
                "exited", "review_ready", "review", "promotion_conflict",
                "scope_rejected", "dependency_blocked", "blocked",
            }
        ):
            return False, "live_claim_detected"

        if successful_preparation:
            card["rework_predecessor"] = successful_preparation["predecessor"]
        retained_predecessor = card.get("rework_predecessor")
        if not isinstance(retained_predecessor, dict):
            retained_predecessor = {}
        # NF-2026-02843: a replay binds the newest review_ready candidate, not
        # the predecessor an earlier failure pinned.  It is rebuilt before the
        # reviewer-transport checks below, which must authenticate that
        # candidate; one that cannot be rebuilt refuses the replay.
        superseding_row: sqlite3.Row | None = None
        quarantined_candidate: Path | None = None
        if validation_only_replay and not successful_preparation:
            try:
                superseding = _replay_superseding_review(
                    conn, task_id, retained_predecessor
                )
            except TaskStoreError as exc:
                return False, str(exc)
            if superseding is not None:
                superseding_row, superseding_review = superseding
                attested_review = _attested_terminal_block(
                    card, "terminal_review", superseding_review
                )
                if attested_review is None:
                    return False, "retained_terminal_candidate_event_mismatch"
                # A review whose worktree is gone is rebuilt from its exact
                # quarantined copy; malformed evidence is left to the rebuild,
                # which names the failing check.
                review_evidence = attested_review.get("evidence")
                if not isinstance(review_evidence, dict):
                    review_evidence = {}
                review_workspace = review_evidence.get("workspace")
                review_hashes = review_evidence.get("changed_path_hashes")
                if (
                    isinstance(review_workspace, dict)
                    and isinstance(review_hashes, dict)
                    and review_hashes
                    and not os.path.lexists(
                        Path(str(review_workspace.get("path") or ""))
                    )
                ):
                    quarantined_candidate = _quarantined_replay_candidate(
                        Path(root).resolve(strict=True),
                        str(attested_review.get("request_id") or ""),
                        review_hashes,
                    )
                    if quarantined_candidate is None:
                        return False, REPLAY_CANDIDATE_BYTES_UNVERIFIED_REASON
                replay_predecessor, refusal = retained_terminal_rework_predecessor(
                    root,
                    task_id,
                    card,
                    terminal_event="terminal_review",
                    terminal_review=attested_review,
                    terminal_runner=str(superseding_row["runner"] or ""),
                    committed_drift_proof=committed_drift_proof,
                    workspace_override=quarantined_candidate,
                )
                if replay_predecessor is None:
                    return False, refusal
                retained_predecessor = replay_predecessor
                card["rework_predecessor"] = retained_predecessor
        has_reviewer_transport = isinstance(
            retained_predecessor.get("workspace"), dict
        )

        # Retained reviewer transport is authoritative when present.  Search
        # reviewer evidence first; a reviewer-pinned validation replay may use
        # terminal_failure only when no exactly matching review exists.
        terminal_event = (
            "terminal_failure"
            if validation_only_replay and not has_reviewer_transport
            else "terminal_review"
        )
        terminal_rows = conn.execute(
            "SELECT runner, payload_json, created_at FROM task_events "
            "WHERE task_id=? AND event=? ORDER BY rowid DESC",
            (task_id, terminal_event),
        ).fetchall()
        terminal_row = (
            successful_preparation["terminal_row"] if successful_preparation
            else terminal_rows[0] if terminal_rows else None
        )

        # A first failed finalization has no reviewer transport yet. Normal
        # rework may reuse its exact retained candidate, but must not replace
        # any review evidence or pinned predecessor with failure history.
        # A later terminal failure (a re-run that timed out after an earlier
        # pinned predecessor) supersedes that stale predecessor, including when
        # the predecessor still carries a reviewer workspace. Bind the newest
        # failure and re-derive the predecessor from its sealed delta instead
        # of inheriting the earlier one (NF-2026-00515, NF-2026-00930).
        # validation_only_replay keeps the reviewer workspace; this pass must
        # not rewrite that authorization.
        newest_terminal_failure = conn.execute(
            "SELECT runner, payload_json, created_at FROM task_events "
            "WHERE task_id=? AND event='terminal_failure' ORDER BY rowid DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        newest_failure_payload: dict[str, object] = {}
        if newest_terminal_failure is not None:
            try:
                parsed_failure = json.loads(
                    str(newest_terminal_failure["payload_json"] or "{}")
                )
                if isinstance(parsed_failure, dict):
                    newest_failure_payload = parsed_failure
            except json.JSONDecodeError:
                newest_failure_payload = {}
        failure_epoch = newest_failure_payload.get("claim_epoch")
        review_epoch = None
        if terminal_row is not None:
            try:
                parsed_review = json.loads(str(terminal_row["payload_json"] or "{}"))
                if isinstance(parsed_review, dict):
                    review_epoch = parsed_review.get("claim_epoch")
            except json.JSONDecodeError:
                review_epoch = None
        failure_is_later_than_review = terminal_row is None or (
            type(review_epoch) is int
            and type(failure_epoch) is int
            and failure_epoch > review_epoch
        )
        if newest_terminal_failure is not None and failure_is_later_than_review and (
            (
                terminal_row is None
                and not retained_predecessor
            )
            or (
                not validation_only_replay
                and _terminal_failure_supersedes_predecessor(
                    newest_failure_payload, retained_predecessor
                )
            )
        ):
            terminal_event = "terminal_failure"
            terminal_row = newest_terminal_failure
        elif (
            terminal_row is None
            and retained_predecessor.get("request_id")
            and not validation_only_replay
        ):
            # NF-2026-01516: a predecessor synthesized from an earlier
            # terminal_failure binds that failure, not a later no-candidate one.
            for failure_row in conn.execute(
                "SELECT runner, payload_json, created_at FROM task_events "
                "WHERE task_id=? AND event='terminal_failure' ORDER BY rowid DESC",
                (task_id,),
            ).fetchall():
                try:
                    failure_payload = json.loads(str(failure_row["payload_json"] or "{}"))
                except json.JSONDecodeError:
                    continue
                if isinstance(failure_payload, dict) and failure_payload.get(
                    "request_id"
                ) == retained_predecessor.get("request_id"):
                    terminal_event = "terminal_failure"
                    terminal_row = failure_row
                    break

        if scope_rejection_resolved:
            # NF-2026-01169: an explicit scope-rejection resolution binds the
            # newest terminal event of either kind and never inherits or
            # synthesizes a predecessor: a non-terminal_failure event name
            # keeps the candidate-synthesis and no-candidate paths below out.
            retained_predecessor = {}
            terminal_event = "scope_rejection_resolution"
            terminal_row = conn.execute(
                "SELECT runner, payload_json, created_at FROM task_events "
                "WHERE task_id=? AND event IN ('terminal_review', 'terminal_failure') "
                "ORDER BY rowid DESC LIMIT 1",
                (task_id,),
            ).fetchone()

        if validation_only_replay and has_reviewer_transport and not successful_preparation:
            predecessor_request_id = str(
                retained_predecessor.get("request_id") or ""
            ).strip()
            predecessor_task_id = str(
                retained_predecessor.get("task_id") or task_id
            ).strip()
            predecessor_hashes = retained_predecessor.get("changed_path_hashes")
            predecessor_workspace = retained_predecessor.get("workspace")
            if (
                not predecessor_request_id
                or predecessor_task_id != task_id
                or not isinstance(predecessor_hashes, dict)
                or not predecessor_hashes
                or not isinstance(predecessor_workspace, dict)
            ):
                return False, "validation_only_replay_predecessor_invalid"
            if str(predecessor_workspace.get("request_id") or "").strip() != predecessor_request_id:
                return False, "validation_only_replay_predecessor_identity_mismatch"
            # NF-2026-02843: the pre-lease rebuild describes the superseded
            # predecessor, so it says nothing about a superseding candidate,
            # whose own bytes are hashed below.
            if superseding_row is None and not _replay_rebuild_holds(
                rebuild_state, root, task_id, retained_predecessor
            ):
                return False, "validation_only_replay_workspace_invalid"
            try:
                expected_repo = Path(root).resolve(strict=True)
                authority_repo = Path(
                    str(predecessor_workspace.get("repo") or "")
                ).resolve(strict=True)
                workspace_path = Path(str(predecessor_workspace.get("path") or ""))
                if (
                    authority_repo != expected_repo
                    or not workspace_path.is_absolute()
                    or workspace_path.is_symlink()
                ):
                    return False, "validation_only_replay_workspace_invalid"
                # NF-2026-02843: the crash that quarantined a worktree may have
                # taken a superseding candidate's or the retained predecessor's.
                if quarantined_candidate is None and not os.path.lexists(workspace_path):
                    quarantined_candidate = _quarantined_replay_candidate(
                        expected_repo, predecessor_request_id, predecessor_hashes
                    )
                    # NF-2026-02879: only a copy that exists yet does not verify
                    # answers here.  With no copy at all (retention collected
                    # the worktree), the strict resolve below refuses through
                    # the nf01655 sealed-delta gate with workspace_invalid.
                    if quarantined_candidate is None and not (
                        _replay_quarantine_copy_absent(
                            expected_repo, predecessor_request_id
                        )
                    ):
                        return False, REPLAY_CANDIDATE_BYTES_UNVERIFIED_REASON
                # Identity is always the recorded location; a quarantined copy
                # only supplies the bytes.
                recorded_workspace = workspace_path.resolve(
                    strict=quarantined_candidate is None
                )
                resolved_workspace = quarantined_candidate or recorded_workspace
            except (OSError, RuntimeError, ValueError):
                return False, "validation_only_replay_workspace_invalid"
            if (
                not resolved_workspace.is_dir()
                or _validation_only_replay_configured_workspace_rejected(
                    expected_repo,
                    predecessor_request_id,
                    recorded_workspace,
                )
            ):
                return False, "validation_only_replay_workspace_invalid"
            if quarantined_candidate is None:
                tree_refusal = _replay_candidate_tree_refusal(
                    resolved_workspace, predecessor_hashes
                )
                if tree_refusal is not None:
                    return False, tree_refusal

            terminal_row = None
            for candidate_row in terminal_rows:
                try:
                    candidate_event = json.loads(
                        str(candidate_row["payload_json"] or "{}")
                    )
                except json.JSONDecodeError:
                    continue
                if not isinstance(candidate_event, dict):
                    continue
                candidate_evidence = candidate_event.get("evidence")
                if not isinstance(candidate_evidence, dict):
                    continue
                candidate_identity = candidate_evidence.get("request_identity")
                candidate_workspace = candidate_evidence.get("workspace")
                if not isinstance(candidate_identity, dict):
                    candidate_identity = {}
                if not isinstance(candidate_workspace, dict):
                    candidate_workspace = {}
                event_request_id = str(
                    candidate_event.get("request_id")
                    or candidate_evidence.get("request_id")
                    or candidate_identity.get("request_id")
                    or candidate_workspace.get("request_id")
                    or ""
                ).strip()
                event_task_id = str(
                    candidate_event.get("task_id")
                    or candidate_identity.get("task_id")
                    or ""
                ).strip()
                event_repo = str(
                    candidate_identity.get("repo")
                    or candidate_workspace.get("repo")
                    or ""
                ).strip()
                if (
                    event_request_id == predecessor_request_id
                    and event_task_id == task_id
                    and event_repo == str(expected_repo)
                    and candidate_evidence.get("changed_path_hashes")
                    == predecessor_hashes
                ):
                    terminal_row = candidate_row
                    break
            if terminal_row is None:
                failure_rows = conn.execute(
                    "SELECT runner, payload_json, created_at FROM task_events "
                    "WHERE task_id=? AND event='terminal_failure' ORDER BY rowid DESC",
                    (task_id,),
                ).fetchall()
                predecessor_claim_epoch = retained_predecessor.get("claim_epoch")
                current_claim_epoch = card.get("claim_epoch")
                finalize_failed_request_id: str | None = None
                for candidate_row in failure_rows:
                    try:
                        candidate_event = json.loads(
                            str(candidate_row["payload_json"] or "{}")
                        )
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(candidate_event, dict):
                        continue
                    candidate_evidence = candidate_event.get("evidence")
                    if not isinstance(candidate_evidence, dict):
                        continue
                    candidate_identity = candidate_evidence.get("request_identity")
                    candidate_workspace = candidate_evidence.get("workspace")
                    if not isinstance(candidate_identity, dict):
                        continue
                    if not isinstance(candidate_workspace, dict):
                        continue

                    request_ids_match = (
                        candidate_identity.get("request_id")
                        == predecessor_request_id
                        and candidate_workspace.get("request_id")
                        == predecessor_request_id
                        and all(
                            "request_id" not in source
                            or source.get("request_id") == predecessor_request_id
                            for source in (candidate_event, candidate_evidence)
                        )
                    )
                    task_ids_match = (
                        candidate_identity.get("task_id") == task_id
                        and all(
                            "task_id" not in source or source.get("task_id") == task_id
                            for source in (
                                candidate_event,
                                candidate_evidence,
                                candidate_workspace,
                            )
                        )
                    )
                    event_substatus = str(
                        candidate_event.get("substatus") or ""
                    ).strip()
                    top_level_claim_epoch = candidate_event.get("claim_epoch")
                    identity_claim_epoch = candidate_identity.get("claim_epoch")
                    mandatory_claim_epochs_match = (
                        type(top_level_claim_epoch) is int
                        and top_level_claim_epoch > 0
                        and type(identity_claim_epoch) is int
                        and identity_claim_epoch > 0
                        and top_level_claim_epoch == identity_claim_epoch
                    )
                    optional_claim_epochs_match = all(
                        "claim_epoch" not in source
                        or (
                            type(source.get("claim_epoch")) is int
                            and source.get("claim_epoch") == top_level_claim_epoch
                        )
                        for source in (candidate_evidence, candidate_workspace)
                    )
                    predecessor_epoch_matches = (
                        predecessor_claim_epoch is None
                        or (
                            type(predecessor_claim_epoch) is int
                            and predecessor_claim_epoch == top_level_claim_epoch
                        )
                    )
                    identity_matches = (
                        request_ids_match
                        and task_ids_match
                        and candidate_identity.get("repo") == str(expected_repo)
                        and candidate_workspace.get("repo") == str(expected_repo)
                        and candidate_workspace.get("path")
                        == str(recorded_workspace)
                        and candidate_evidence.get("changed_path_hashes")
                        == predecessor_hashes
                        and type(current_claim_epoch) is int
                        and current_claim_epoch > 0
                        and mandatory_claim_epochs_match
                        and optional_claim_epochs_match
                        and top_level_claim_epoch == current_claim_epoch
                        and predecessor_epoch_matches
                    )
                    if identity_matches and event_substatus == "validation_failed":
                        terminal_row = candidate_row
                        break
                    if (
                        identity_matches
                        and event_substatus == "finalize_failed"
                        and finalize_failed_request_id is None
                    ):
                        # An infra-class replay failure: not admissible as a
                        # predecessor (option a is out of scope), but named so
                        # the refusal can point at retry_finalization.
                        finalize_failed_request_id = str(predecessor_request_id)
                if terminal_row is None:
                    if finalize_failed_request_id is not None:
                        return False, (
                            f"{REPLAY_PREDECESSOR_FINALIZE_FAILED_REASON}:"
                            f"{finalize_failed_request_id}"
                        )
                    return False, "validation_only_replay_terminal_review_mismatch"
        if terminal_row is None:
            return False, "no_retained_predecessor_evidence"

        try:
            terminal_review = json.loads(str(terminal_row["payload_json"] or "{}"))
        except json.JSONDecodeError:
            return False, "retained_predecessor_evidence_invalid"
        if not isinstance(terminal_review, dict) or not terminal_review:
            return False, "retained_predecessor_evidence_invalid"

        # A provider/transport failure can terminate before the worker emits
        # any candidate bytes.  The clean-root escape is explicit and admits
        # only the exact repo-local terminal event with an absent worktree.
        if (
            terminal_event == "terminal_failure"
            and not retained_predecessor
            and clean_root_if_predecessor_missing
        ):
            (
                no_candidate_allowed,
                no_candidate_reason,
                no_candidate_evidence,
            ) = _clean_root_no_candidate_failure_authority(
                root,
                task_id,
                card=card,
                terminal_review=terminal_review,
                terminal_runner=str(terminal_row["runner"] or ""),
                untouched_proof=untouched_proof,
            )
            if no_candidate_allowed:
                clean_root_terminal_failure_evidence = no_candidate_evidence
                retained_predecessor = _no_candidate_rework_predecessor(
                    task_id, card, no_candidate_evidence
                )
                card["rework_predecessor"] = retained_predecessor
            elif no_candidate_reason != "clean_root_no_candidate_not_applicable":
                return False, no_candidate_reason

        # A terminal failure can leave a perfectly usable candidate without
        # ever reaching reject_review (notably worker quota refusals and
        # finalizer failures with required_outputs=[]).  For an explicit
        # manager recovery, authenticate the newest terminal event
        # and synthesize the predecessor from its mechanically collected
        # evidence. Replay authorization remains a separate explicit grant.
        # NF-2026-01519: a terminal_review from a strictly later claim epoch
        # (a review_ready candidate whose accept failed) supersedes the pinned
        # predecessor through this same path; failing it refuses recovery.
        if (terminal_event == "terminal_failure" and not retained_predecessor) or (
            terminal_event in {"terminal_failure", "terminal_review"}
            and not validation_only_replay
            and _terminal_failure_supersedes_predecessor(
                terminal_review, retained_predecessor
            )
        ):
            attested_terminal = _attested_terminal_block(
                card, terminal_event, terminal_review
            )
            if attested_terminal is None:
                return False, "retained_terminal_candidate_event_mismatch"
            # Downstream derivation reads the card's full, attested block.
            terminal_review = attested_terminal
            superseding_predecessor, refusal = retained_terminal_rework_predecessor(
                root,
                task_id,
                card,
                terminal_event=terminal_event,
                terminal_review=terminal_review,
                terminal_runner=str(terminal_row["runner"] or ""),
                committed_drift_proof=committed_drift_proof,
                refuse_sealed_delta=clean_root_if_predecessor_missing,
            )
            if (
                superseding_predecessor is None
                and refusal == NO_CANDIDATE_IDENTITY_REFUSAL
                and terminal_event == "terminal_failure"
                and not retained_predecessor
                and not clean_root_if_predecessor_missing
                and not scope_rejection_resolved
            ):
                # NF-2026-02704: the predecessor produced no candidate at all.
                # Only the exact no-candidate authority (no changed paths, no
                # hashes, no authority, absent or untouched worktree) derives a
                # clean root; anything else keeps today's refusal.
                if validation_only_replay:
                    return False, "clean_root_incompatible_with_validation_only_replay"
                (
                    derived_allowed,
                    _derived_reason,
                    derived_evidence,
                ) = _clean_root_no_candidate_failure_authority(
                    root,
                    task_id,
                    card=card,
                    terminal_review=terminal_review,
                    terminal_runner=str(terminal_row["runner"] or ""),
                    untouched_proof=untouched_proof,
                )
                if not derived_allowed:
                    return False, refusal
                clean_root_derived = True
                clean_root_terminal_failure_evidence = derived_evidence
                retained_predecessor = _no_candidate_rework_predecessor(
                    task_id, card, derived_evidence
                )
                card["rework_predecessor"] = retained_predecessor
            else:
                if superseding_predecessor is None:
                    return False, refusal
                retained_predecessor = superseding_predecessor
                card["rework_predecessor"] = retained_predecessor

        predecessor_request_id = str(
            retained_predecessor.get("request_id") or ""
        ).strip()
        predecessor_changed_path_hashes = retained_predecessor.get(
            "changed_path_hashes"
        )
        if validation_only_replay:
            if (
                not predecessor_request_id
                or not isinstance(predecessor_changed_path_hashes, dict)
                or not predecessor_changed_path_hashes
            ):
                return False, "validation_only_replay_missing_evidence"
            # NF-2026-03078: never mint a grant the launch-side worker MCP gate
            # predicate refuses; the card stays blocked and unchanged (rollback).
            from .process_launcher_ext20 import predecessor_gate_refusal

            gate_refusal = predecessor_gate_refusal(
                root, card, task_id, predecessor_request_id,
                predecessor_changed_path_hashes,
            )
            if gate_refusal:
                return False, gate_refusal

        terminal_substatus = str(
            terminal_review.get("substatus") or ""
        ).strip()

        scope_resolution_evidence: dict[str, Any] | None = None
        if scope_rejection_resolved:
            # Only the explicit manager resolution lifts scope_rejected, and it
            # lifts nothing else: dependency_blocked/blocked stay hard blockers.
            # The card's live server-written state must agree with the newest
            # terminal event, as for clean_root_no_candidate.
            if terminal_substatus != "scope_rejected":
                return False, (
                    f"scope_rejection_resolution_not_applicable:{terminal_substatus}"
                )
            card_substatus = str(card.get("terminal_substatus") or "")
            # NF-2026-01350: a scope_rejected card waits in review, and when
            # retention finds its worktree gone mark_review_workspace_missing
            # blocks it as finalize_failed WITHOUT a terminal event, so the
            # hard-blocker gate still reads scope_rejected.  That later state is
            # the same rejection only when its retention record names the card's
            # launch request, which the identity gate below binds to the
            # rejected request.
            retention_failure = card.get("workspace_retention_failure")
            reclaimed_same_request = (
                card_substatus == "finalize_failed"
                and isinstance(retention_failure, dict)
                and bool(card.get("launch_request_id"))
                and retention_failure.get("request_id")
                == card.get("launch_request_id")
            )
            if card_substatus != "scope_rejected" and not reclaimed_same_request:
                return False, (
                    f"scope_rejection_resolution_not_applicable:{card_substatus}"
                )
            scope_evidence = terminal_review.get("evidence")
            if not isinstance(scope_evidence, dict):
                scope_evidence = {}
            scope_identity = scope_evidence.get("request_identity")
            if not isinstance(scope_identity, dict):
                scope_identity = {}
            identity_sources = [
                str(terminal_review.get("request_id") or "").strip(),
                str(scope_evidence.get("request_id") or "").strip(),
                str(scope_identity.get("request_id") or "").strip(),
            ]
            rejected_request_id = next(
                (source for source in identity_sources if source), ""
            )
            if not rejected_request_id:
                return False, "scope_rejection_resolution_request_identity_missing"
            # The evidence was written by the episode that violated scope: it
            # is an attestation verified against the card, never a source.
            scope_identity_task = str(scope_identity.get("task_id") or "")
            if (
                len(rejected_request_id) != 32
                or any(ch not in "0123456789abcdef" for ch in rejected_request_id)
                or card.get("launch_request_id") != rejected_request_id
                or any(
                    source and source != rejected_request_id
                    for source in identity_sources
                )
                or (scope_identity_task and scope_identity_task != task_id)
            ):
                return False, "scope_rejection_resolution_request_identity_invalid"
            scope_violation = str(
                scope_evidence.get("error")
                or terminal_review.get("error")
                or card.get("blocker_reason")
                or ""
            ).strip()[:2000]
            scope_resolution_evidence = {
                "recovery_mode": "clean_root_scope_rejection_resolved",
                "rejected_request_id": rejected_request_id,
                "predecessor_request_id": rejected_request_id,
                "scope_violation": scope_violation,
                "feedback_sha256": hashlib.sha256(
                    str(feedback_reason or "").strip().encode("utf-8")
                ).hexdigest(),
            }
        elif terminal_substatus in _HARD_BLOCKER_SUBSTATUSES:
            return False, f"hard_blocker:{terminal_substatus}"
        elif (
            terminal_substatus
            and terminal_substatus not in _REWORK_ELIGIBLE_SUBSTATUSES
        ):
            return False, f"unrecognized_terminal_substatus:{terminal_substatus}"

        bounded_feedback = str(feedback_reason or "").strip()
        if not bounded_feedback:
            residual = card.get("reject_review")
            if isinstance(residual, dict):
                # NF-2026-01352: a stored residual is bounded, never refused.
                bounded_feedback = (
                    str(residual.get("reason") or "").strip().encode("utf-8")
                    [:MAX_REWORK_FEEDBACK_BYTES].decode("utf-8", errors="ignore")
                )
        if (
            not bounded_feedback
            and validation_only_replay
            and predecessor_request_id
            and isinstance(predecessor_changed_path_hashes, dict)
            and predecessor_changed_path_hashes
        ):
            # NF-2026-02254: a replay reruns the declared validation on the
            # retained candidate's unchanged bytes, so the retained predecessor
            # is the instruction; no reviewer residual is needed for it.
            from .validation_replay_policy import replay_feedback

            bounded_feedback = replay_feedback(predecessor_request_id)
        if not bounded_feedback:
            return False, "no_residual_feedback"

        now = datetime.now(timezone.utc).isoformat()

        try:
            claim_epoch = max(0, int(card.get("claim_epoch") or 0)) + 1
        except (TypeError, ValueError):
            claim_epoch = 1

        predecessor_evidence = {
            "terminal_substatus": terminal_substatus,
            "terminal_runner": str(
                terminal_review.get("runner") or terminal_row["runner"] or ""
            ),
            "terminal_recorded_at": str(
                terminal_review.get("recorded_at") or terminal_row["created_at"] or ""
            ),
            "terminal_claim_epoch": (
                terminal_review.get("claim_epoch")
                if terminal_review.get("claim_epoch") is not None
                else card.get("claim_epoch")
            ),
            "changed_path_hashes": (
                retained_predecessor.get("changed_path_hashes")
                if "changed_path_hashes" in retained_predecessor
                else (
                    terminal_review.get("evidence", {}).get(
                        "changed_path_hashes"
                    )
                    if isinstance(terminal_review.get("evidence"), dict)
                    else None
                )
            ),
            "request_id": str(retained_predecessor.get("request_id") or ""),
            # NF-2026-02843: recorded only when a quarantined copy proved the bytes.
            **(
                {"candidate_bytes_source": str(quarantined_candidate)}
                if quarantined_candidate is not None
                else {}
            ),
        }

        # NF-2026-01196: a recovery that KEEPS the manager-rejected candidate
        # still advances the claim epoch, and the canonical reroute had no way
        # to tell that advance from a tampered one -- so it refused the whole
        # field sequence with reroute_manager_rejection_identity_mismatch.
        # Seal the three facts the authorization needs, in this transaction, and
        # republish them in the recovery event below so the reroute reads
        # canonical history rather than the card: the rejection that is still
        # current for the sealed predecessor, the epoch this transaction
        # produced (and the blocked one it came from), and that predecessor's
        # exact request id and changed paths.  Any field that does not line up
        # seals nothing, and the reroute keeps refusing.
        rebind_rejection = card.get("rejection_disposition")
        rebind_hashes = retained_predecessor.get("changed_path_hashes")
        rebind_pinned_at = (
            str(rebind_rejection.get("pinned_at") or "").strip()
            if isinstance(rebind_rejection, dict)
            else ""
        )
        rebind_request_id = (
            str(rebind_rejection.get("request_id") or "").strip()
            if isinstance(rebind_rejection, dict)
            else ""
        )
        predecessor_request_id = str(
            retained_predecessor.get("request_id") or ""
        ).strip()

        # NF-2026-01405: process_launcher_evidence.rework_no_delta_refusal has
        # to tell a predecessor that was rejected WITHOUT ever passing
        # validation -- where re-running its exact bytes IS the recovery --
        # from one that reached review on passing bytes.  Publish that terminal
        # onto the predecessor record this recovery republishes.  Additive and
        # optional: a record without the field keeps today's refusal.
        #
        # NF-2026-01169: the episode's terminal event is an attestation, never
        # the source.  The card's own server-written state decides -- its
        # ``terminal_substatus`` must name the same terminal and its
        # ``launch_request_id`` the same request the predecessor record pins,
        # and no identity published in the event may contradict that request.
        # An inherited predecessor from an earlier episode therefore keeps
        # whatever it already carried.
        terminal_evidence = terminal_review.get("evidence")
        contradicting_request_ids = {
            str(source.get("request_id") or "").strip()
            for source in (
                terminal_review,
                terminal_evidence,
                terminal_evidence.get("request_identity")
                if isinstance(terminal_evidence, dict)
                else None,
            )
            if isinstance(source, dict)
        } - {"", predecessor_request_id}
        if (
            isinstance(card.get("rework_predecessor"), dict)
            and bool(terminal_substatus)
            and bool(predecessor_request_id)
            and str(card.get("terminal_substatus") or "") == terminal_substatus
            and card.get("launch_request_id") == predecessor_request_id
            and not contradicting_request_ids
        ):
            card["rework_predecessor"]["terminal_substatus"] = terminal_substatus
        rejection_rebind: dict[str, Any] | None = None
        if (
            isinstance(rebind_rejection, dict)
            and rebind_rejection.get("schema_id")
            == "aiworkhub.rejection_disposition.v1"
            and bool(rebind_request_id)
            and rebind_request_id == predecessor_request_id
            and bool(rebind_pinned_at)
            and rebind_pinned_at
            == str(retained_predecessor.get("pinned_at") or "").strip()
            and type(retained_predecessor.get("claim_epoch")) is int
            and isinstance(rebind_hashes, dict)
            and rebind_hashes
        ):
            rejection_rebind = {
                "schema_id": "aiworkhub.blocked_recovery_rejection_rebind.v1",
                "task_id": task_id,
                "actor": actor[:120],
                "rejection_request_id": rebind_request_id,
                "rejection_pinned_at": rebind_pinned_at,
                "predecessor_request_id": predecessor_request_id,
                "predecessor_claim_epoch": retained_predecessor["claim_epoch"],
                "changed_path_hashes": dict(rebind_hashes),
                "recovered_from_claim_epoch": claim_epoch - 1,
                "recovered_claim_epoch": claim_epoch,
                "recorded_at": now,
            }

        prior_episode_summary = begin_claim_episode(card)
        # Recovery starts a new, unclaimed episode. The previous request ID is
        # append-only history in task_events/recovery_predecessor, not a live
        # reservation; retaining it makes archive/retention mistake this
        # pending card for a reviewer that is still preparing.
        card.pop("launch_request_id", None)

        card["claim_epoch"] = claim_epoch
        card["recovery_epoch"] = claim_epoch
        card["recovered_from_blocked_at"] = now
        card["recovered_by"] = actor
        card["recovery_predecessor"] = predecessor_evidence
        card["recovery_feedback"] = bounded_feedback

        if validation_only_replay:
            # NF-2026-02293: the contract the replayed bytes were reviewed
            # against, by the one owner of that rule.
            from .review_orchestrator import contract_identity_digest

            card["validation_only_replay_lineage"] = {
                "schema_id": "aiworkhub.validation_only_replay_lineage.v1",
                "task_id": task_id,
                "repo": str(Path(root).resolve()),
                "predecessor_request_id": predecessor_request_id,
                "predecessor_claim_epoch": claim_epoch,
                "changed_path_hashes": dict(predecessor_changed_path_hashes),
                "contract_identity_sha256": contract_identity_digest(card),
            }
            card["validation_only_replay_authorization"] = {
                "task_id": task_id,
                "actor": actor,
                "predecessor_request_id": predecessor_request_id,
                "changed_path_hashes": predecessor_changed_path_hashes,
                "authorized_at": now,
                "next_claim_epoch": claim_epoch,
                "one_episode_binding": True,
            }
        else:
            card.pop("validation_only_replay_authorization", None)

        if scope_resolution_evidence is not None:
            # NF-2026-01169: the scope-rejected worktree holds out-of-scope
            # writes and unsealed in-scope bytes, so nothing of it is ever a
            # materialization source.  Its identity stays audit-only here and
            # in the recovery event; the worktree itself is left untouched.
            card.pop("rework_predecessor", None)
            card["clean_root_recovery_authorization"] = {
                **scope_resolution_evidence,
                "task_id": task_id,
                "actor": actor,
                "authorized_at": now,
                "claim_epoch": claim_epoch,
                "one_episode_binding": True,
            }
            card["recovery_mode"] = str(scope_resolution_evidence["recovery_mode"])
        elif clean_root_if_predecessor_missing or clean_root_derived:
            allowed, reason, clean_root_evidence = clean_root_predecessor_authority()
            if not allowed:
                return False, reason
            card.pop("rework_predecessor", None)
            card["clean_root_recovery_authorization"] = {
                **clean_root_evidence,
                "task_id": task_id,
                "actor": actor,
                "authorized_at": now,
                "claim_epoch": claim_epoch,
                "one_episode_binding": True,
                # NF-2026-02704: recorded only when the clean root was derived
                # from a no-candidate predecessor, not explicitly requested.
                **(
                    {"clean_root_derivation": CLEAN_ROOT_DERIVED_NO_CANDIDATE}
                    if clean_root_derived
                    else {}
                ),
            }
            card["recovery_mode"] = str(clean_root_evidence["recovery_mode"])
        else:
            card.pop("clean_root_recovery_authorization", None)
            card.pop("recovery_mode", None)

        # A clean-root or scope-rejection recovery discarded the sealed
        # predecessor above, so a rebind naming bytes this card no longer pins
        # must never be published on either the card or the recovery event.
        if rejection_rebind is not None and isinstance(
            card.get("rework_predecessor"), dict
        ):
            card["blocked_recovery_rejection_rebind"] = rejection_rebind
        else:
            rejection_rebind = None
            card.pop("blocked_recovery_rejection_rebind", None)

        conn.execute(
            "UPDATE tasks SET status='pending', worker_status='unclaimed', "
            "claimed_by=NULL, claimed_at=NULL, started_at=NULL, "
            "completed_at=NULL, updated_at=?, card_json=? "
            "WHERE task_id=?",
            (
                now,
                json.dumps(card, ensure_ascii=False, sort_keys=True),
                task_id,
            ),
        )

        recovery_payload = {
            "transition": f"{current_canonical}->pending",
            "terminal_substatus": terminal_substatus,
            "predecessor": predecessor_evidence,
            "feedback": bounded_feedback,
            "prior_episode": prior_episode_summary,
            "claim_epoch": claim_epoch,
            "recorded_at": now,
            "actor": actor[:120],
            "validation_only_replay": bool(validation_only_replay),
        }
        if infra_reject_replay:
            recovery_payload["infra_reject_replay"] = True
            if infra_replay_key is not None:
                # NF-2026-02253: what the next infrastructure reject is capped by.
                recovery_payload["automatic_replay_key"] = infra_replay_key
        if rejection_rebind is not None:
            recovery_payload["rejection_rebind"] = rejection_rebind
        if validation_only_replay:
            recovery_payload["validation_only_replay_lineage"] = card[
                "validation_only_replay_lineage"
            ]
        if scope_resolution_evidence is not None:
            recovery_payload["clean_root_recovery_authorization"] = card[
                "clean_root_recovery_authorization"
            ]
        if successful_preparation:
            recovery_payload["successful_rework_delta"] = (
                successful_preparation["predecessor"]["rework_delta"]
            )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'blocked_rework_recovery', ?, ?, ?)",
            (
                task_id,
                actor[:120],
                json.dumps(recovery_payload, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        if infra_reject_preimage_out is not None:
            infra_reject_preimage_out["recovered_claim_epoch"] = claim_epoch
            replay_grant = card.get("validation_only_replay_authorization")
            if isinstance(replay_grant, dict):
                # NF-2026-02870: the grant this recovery issued, kept beside
                # the preimage so an undo can still prove the episode after a
                # launch consumed the live grant.
                infra_reject_preimage_out[INFRA_REPLAY_GRANT_PREIMAGE_KEY] = dict(
                    replay_grant
                )
        conn.commit()
        report_applied_amendment()
        return True, "recovered"


INFRA_REPLAY_GRANT_PREIMAGE_KEY = "validation_only_replay_grant_issued"


def undo_infra_reject_replay(
    root: str | Path,
    task_id: str,
    *,
    preimage: Mapping[str, Any],
    actor: str = "coordinator",
) -> tuple[bool, str]:
    """Restore the row an infrastructure reject left when its replay could not start.

    NF-2026-02189: ``preimage`` is what ``recover_blocked_rework`` captured under
    its lease for ``infra_reject_replay``.  The row is restored only while it is
    still that recovery's episode: unclaimed at the recovered epoch, or blocked
    ``launch_failed`` by the replay's own claim one epoch later.  Anything else
    means another actor moved the card on, and it is left alone.
    """
    recovered_epoch = preimage.get("recovered_claim_epoch")
    restored_status = preimage.get("status")
    restored_worker_status = preimage.get("worker_status")
    restored_card_json = preimage.get("card_json")
    if (
        type(recovered_epoch) is not int
        or not isinstance(restored_status, str)
        or not isinstance(restored_worker_status, str)
        or not isinstance(restored_card_json, str)
    ):
        return False, "infra_reject_undo_preimage_invalid"
    _readiness, db_path = _require_ready(root)
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT status, worker_status, claimed_by, card_json FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_not_found"
        try:
            card = json.loads(str(row["card_json"] or "{}"))
        except json.JSONDecodeError:
            return False, "card_json_invalid"
        live_grant = (
            card.get("validation_only_replay_authorization") if isinstance(card, dict) else None
        )
        live_grant = live_grant if isinstance(live_grant, dict) else {}
        # NF-2026-02870: a launch may legitimately consume the live grant (the
        # NF-02623 base-conflict drop), so the episode is proven by the grant
        # this recovery issued, kept in the preimage, as well as the live one.
        issued_grant = preimage.get(INFRA_REPLAY_GRANT_PREIMAGE_KEY)
        issued_grant = issued_grant if isinstance(issued_grant, dict) else {}
        issued_ok = (
            issued_grant.get("one_episode_binding") is True
            and issued_grant.get("task_id") == task_id
            and issued_grant.get("next_claim_epoch") == recovered_epoch
        )
        if live_grant.get("one_episode_binding") is not True and not issued_ok:
            return False, "infra_reject_undo_grant_missing"
        grant = live_grant
        current_canonical = canonical_status(dict(row))
        worker_status = str(row["worker_status"] or "")
        still_unclaimed = (
            current_canonical == "pending"
            and worker_status == "unclaimed"
            and not str(row["claimed_by"] or "")
            and card.get("claim_epoch") == recovered_epoch
        )
        replay_launch_failed = (
            worker_status == "launch_failed"
            and card.get("claim_epoch") == recovered_epoch + 1
            and bool(grant.get("request_id"))
            and grant.get("request_id") == card.get("launch_request_id")
        )
        if not (still_unclaimed or replay_launch_failed):
            return False, f"infra_reject_undo_state_changed:{current_canonical}/{worker_status}"
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            "UPDATE tasks SET status=?, worker_status=?, claimed_by=?, claimed_at=?, "
            "started_at=?, completed_at=?, updated_at=?, card_json=? WHERE task_id=?",
            (
                restored_status,
                restored_worker_status,
                preimage.get("claimed_by"),
                preimage.get("claimed_at"),
                preimage.get("started_at"),
                preimage.get("completed_at"),
                now,
                restored_card_json,
                task_id,
            ),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False, "infra_reject_undo_conflict"
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'infra_reject_replay_undone', ?, ?, ?)",
            (
                task_id,
                actor[:120],
                json.dumps(
                    {
                        "actor": actor[:120],
                        "recovered_claim_epoch": recovered_epoch,
                        "restored_status": restored_status,
                        "recorded_at": now,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now,
            ),
        )
        conn.commit()
        return True, "restored"


def _latest_archive_preimage(conn: Any, task_id: str) -> dict[str, str] | None:
    """The pre-archive lifecycle columns recorded by the newest archive event.

    Only the single most recent ``archived``/``superseded`` event is consulted.
    A row archived, restored and archived again must be undone with the newest
    archive's preimage; falling back to an older event would restore a state
    two transitions stale, so an archive event without a preimage returns
    ``None`` rather than reaching further back.
    """
    row = conn.execute(
        "SELECT payload_json FROM task_events "
        "WHERE task_id=? AND event IN ('archived', 'superseded') "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(str(row["payload_json"] or "{}"))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    preimage = payload.get("preimage")
    if not isinstance(preimage, dict):
        return None
    if "status" not in preimage:
        return None
    return {
        "status": str(preimage.get("status") or ""),
        "worker_status": str(preimage.get("worker_status") or ""),
    }


def restore_task(
    root: str | Path,
    task_id: str,
    *,
    actor: str = "dashboard",
    reason: str = "",
) -> tuple[bool, str]:
    """Restore one archived task in the bound canonical queue.

    The exact inverse of :func:`archive_task`, applied the same way: the whole
    reversal -- ``archived_at``, the raw ``status`` column, ``worker_status``
    and ``card_json`` -- moves in ONE preimage-guarded UPDATE inside one
    transaction, and the row is re-read after commit so the reported outcome is
    what is actually stored rather than what this function meant to write.

    Reversing ``archived_at`` alone is not a restore.  ``archive_task``
    overwrites the ``status`` column too, so undoing half of it leaves the
    impossible ``status='archived'`` / ``archived_at=''`` row:
    :func:`canonical_status` returns ``archived`` only from ``archived_at``, so
    with that cleared the row projects as healthy on every surface while the
    raw-column claim predicates match zero rows.  The card then reads fine and
    can never be claimed again.

    The prior ``status`` is recovered, never guessed, and the emitted
    ``restored`` event always names which of two sources was used:

    * ``recorded_preimage`` -- the archive event carries the pre-archive
      ``status``/``worker_status`` written in the archiving transaction.  The
      exact prior values are put back.
    * ``derived_canonical`` -- the row was archived before that preimage was
      persisted, so its prior ``status`` was never recorded anywhere and this
      function will not invent one.  ``worker_status`` needs no source:
      ``archive_task`` never writes that column, so the stored value still IS
      the pre-archive one.  The raw ``status`` is then set to this module's own
      projection of the un-archived row (:func:`canonical_status`) -- the value
      every surface already reports for it -- so the column agrees with the
      projection instead of contradicting it.  That is weaker than a recorded
      preimage and is labelled as such, but it is the truthful reading of the
      evidence the row actually carries, and it is strictly better than leaving
      the row in a state the schema says is impossible.
    """
    _readiness, db_path = _require_ready(root)
    # Serialized on the same lease as ``archive_task``, whose exact inverse this
    # is: both are reachable from the CLI, the dashboard MCP server, the task
    # engine and retention -- four separate process classes -- so they contend
    # across processes, not merely across threads. ``_begin_immediate`` puts the
    # preimage SELECT, the ``_latest_archive_preimage`` lookup and the guarded
    # UPDATE in one transaction, so the preimage this restore reverses cannot
    # have been rewritten between reading it and using it.
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT status, worker_status, archived_at, card_json FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_not_found"
        source_archived_at = str(row["archived_at"] or "")
        if not source_archived_at.strip():
            return True, "not_archived"
        source_status = str(row["status"] or "")
        source_worker_status = str(row["worker_status"] or "")
        now = datetime.now(timezone.utc).isoformat()
        try:
            card = json.loads(str(row["card_json"] or "{}"))
        except json.JSONDecodeError:
            card = {}
        if not isinstance(card, dict):
            card = {}
        preimage = _latest_archive_preimage(conn, task_id)
        if preimage is None:
            preimage_source = "derived_canonical"
            restored_worker_status = source_worker_status
            # The archive-written ``status`` is deliberately dropped rather than
            # fed back in: it is the value being undone, and projecting from it
            # would carry the archive forward into its own reversal.
            restored_status = canonical_status(
                {
                    "archived_at": "",
                    "status": "",
                    "worker_status": source_worker_status,
                }
            )
        else:
            preimage_source = "recorded_preimage"
            restored_status = preimage["status"]
            restored_worker_status = preimage["worker_status"]
        card.pop("archived_at", None)
        card["status"] = restored_status
        try:
            cur = conn.execute(
                "UPDATE tasks SET archived_at='', status=?, worker_status=?, "
                "updated_at=?, card_json=? "
                "WHERE task_id=? AND COALESCE(archived_at, '')=? AND status=? "
                "AND COALESCE(worker_status, '')=?",
                (
                    restored_status,
                    restored_worker_status,
                    now,
                    json.dumps(card, ensure_ascii=False, sort_keys=True),
                    task_id,
                    source_archived_at,
                    source_status,
                    source_worker_status,
                ),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False, "restore_write_conflict"
            conn.execute(
                "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
                "VALUES (?, 'restored', ?, ?, ?)",
                (
                    task_id,
                    actor,
                    json.dumps(
                        {
                            "reason": reason[:200],
                            "preimage_source": preimage_source,
                            "prior_status": source_status,
                            "prior_worker_status": source_worker_status,
                            "restored_status": restored_status,
                            "restored_worker_status": restored_worker_status,
                        },
                        sort_keys=True,
                    ),
                    now,
                ),
            )
            conn.commit()
        except Exception as exc:  # noqa: BLE001 -- a partial restore must never persist
            conn.rollback()
            return False, f"restore_write_failed:{type(exc).__name__}"
        stored = conn.execute(
            "SELECT archived_at, status, worker_status FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if (
            stored is None
            or str(stored["archived_at"] or "").strip()
            or str(stored["status"] or "") != restored_status
            or str(stored["worker_status"] or "") != restored_worker_status
        ):
            return False, "restore_not_persisted"
        return True, "restored"


def get_task_events(root: str | Path, task_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
    """Return bounded audit events for one task from the canonical queue."""
    _readiness, db_path = _require_ready(root)
    conn = _connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT event, runner, payload_json AS payload, created_at FROM task_events "
            "WHERE task_id=? ORDER BY event_id DESC LIMIT ?",
            (task_id, max(1, min(int(limit), 500))),
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def list_usage_events(root: str | Path, *, limit: int = 10_000) -> list[dict[str, Any]]:
    """Return bounded, structured canonical usage events for one repository.

    Unlike the legacy pipe-text report this preserves request-time model and
    provider identity so workforce telemetry can attribute tokens without
    guessing from runner names.
    """
    _readiness, db_path = _require_ready(root)
    conn = _connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT task_id, runner, payload_json, created_at FROM task_events "
            "WHERE event='usage_record' ORDER BY event_id DESC LIMIT ?",
            (max(1, min(int(limit), 50_000)),),
        ).fetchall()
    finally:
        conn.close()
    return [_decode_usage_event_row(row) for row in rows]


def _decode_usage_event_row(row: sqlite3.Row) -> dict[str, Any]:
    """One ``usage_record`` row as the structured entry usage readers return."""
    try:
        payload = json.loads(str(row["payload_json"] or "{}"))
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return {
        **payload,
        "task_id": str(row["task_id"] or ""),
        "runner": str(payload.get("runner") or row["runner"] or ""),
        "created_at": str(row["created_at"] or ""),
    }


def list_usage_event_window(
    root: str | Path,
    *,
    after_event_id: int = 0,
    through_event_id: int,
    limit: int = 10_000,
) -> list[tuple[int, dict[str, Any]]]:
    """``(event_id, entry)`` usage events in ``(after, through]``, newest first.

    The same entries :func:`list_usage_events` returns, bounded on both sides
    by event id so an incremental reader can fold exactly the events appended
    since its last high-water mark without re-reading (or double counting) the
    rest. ``limit`` is clamped like :func:`list_usage_events`.
    """
    _readiness, db_path = _require_ready(root)
    conn = _connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT event_id, task_id, runner, payload_json, created_at FROM task_events "
            "WHERE event='usage_record' AND event_id > ? AND event_id <= ? "
            "ORDER BY event_id DESC LIMIT ?",
            (
                int(after_event_id),
                int(through_event_id),
                max(1, min(int(limit), 50_000)),
            ),
        ).fetchall()
    finally:
        conn.close()
    return [(int(row["event_id"]), _decode_usage_event_row(row)) for row in rows]


_TASKS_ROW_COUNT_SQL = "(SELECT COUNT(*) FROM tasks)"
# A scalar subquery holding ONLY ``MAX(col)`` is what lets SQLite's min/max
# optimisation seek ``idx_task_store_tasks_updated_at`` / ``_archived_at``;
# ``SELECT COUNT(*), MAX(a), MAX(b) FROM tasks`` (the previous shape) is a
# full ``SCAN tasks`` whatever the indexes (NF-2026-02737).
_TASKS_MAX_UPDATED_SQL = (
    "COALESCE((SELECT MAX(updated_at) FROM tasks WHERE updated_at > ''), '')"
)
_TASKS_MAX_ARCHIVED_SQL = (
    "COALESCE((SELECT MAX(archived_at) FROM tasks WHERE archived_at > ''), '')"
)
COST_LEDGER_TASKS_MARK_SQL = (
    f"SELECT {_TASKS_ROW_COUNT_SQL}, {_TASKS_MAX_UPDATED_SQL}, {_TASKS_MAX_ARCHIVED_SQL}"
)
COST_LEDGER_USAGE_MARK_SQL = (
    "SELECT COALESCE(MAX(event_id), 0), COUNT(*) FROM task_events "
    "WHERE event='usage_record'"
)
# Bounded reverse rowid walk: it stops at the first non-usage row from the tail.
COST_LEDGER_OTHER_MARK_SQL = (
    "SELECT event_id FROM task_events WHERE event != 'usage_record' "
    "ORDER BY event_id DESC LIMIT 1"
)
# Newest ``task_events`` row of any kind: a rowid max (``event_id`` is the
# AUTOINCREMENT key), one seek. Moves on every append and never on a write to
# another table (NF-2026-02886 snapshot memo key).
TASK_EVENTS_HIGH_WATER_SQL = "SELECT COALESCE(MAX(event_id), 0) FROM task_events"
# Bound on how many event kinds one aggregate mark may name.
MAX_AGGREGATE_MARK_EVENTS = 32


def aggregate_change_mark_sql(event_count: int) -> str:
    """The single statement behind ``aggregate_change_mark``.

    One ``(SELECT MAX(event_id) FROM task_events WHERE event = ?)`` per event
    kind -- each a min/max seek on ``idx_task_store_events_event_id`` (a
    shared ``event IN (...)`` would range-scan instead) -- plus the ``tasks``
    row count over the smallest covering index and ``MAX(updated_at)`` as one
    seek on ``idx_task_store_tasks_updated_at``.
    """
    count = int(event_count)
    if count < 1 or count > MAX_AGGREGATE_MARK_EVENTS:
        raise ValueError(
            f"aggregate_change_mark_events_out_of_bounds:{count}:"
            f"1..{MAX_AGGREGATE_MARK_EVENTS}"
        )
    per_event = ", ".join(
        "(SELECT MAX(event_id) FROM task_events WHERE event = ?)" for _ in range(count)
    )
    return f"SELECT {per_event}, {_TASKS_ROW_COUNT_SQL}, {_TASKS_MAX_UPDATED_SQL}"


def aggregate_change_mark(root: str | Path, events: Sequence[str]) -> tuple[Any, ...]:
    """Logical change mark of the rows an aggregate reads (NF-2026-02737).

    It moves only when a ``task_events`` row of one of ``events`` is appended
    (``event_id`` is AUTOINCREMENT, never reused) or a ``tasks`` row is
    inserted, deleted or updated (row count, newest ``updated_at``). Writes to
    other event kinds or other tables, and WAL growth or checkpoints, leave it
    unchanged -- unlike a file stamp of the database or its ``-wal``. One
    statement, so every term comes from the same read snapshot.
    """
    names = tuple(dict.fromkeys(str(event) for event in events))
    sql = aggregate_change_mark_sql(len(names))
    _readiness, db_path = _require_ready(root)
    conn = _connect(db_path, readonly=True)
    try:
        row = conn.execute(sql, names).fetchone()
    finally:
        conn.close()
    per_event = tuple(
        (name, int(value) if value is not None else 0)
        for name, value in zip(names, tuple(row)[: len(names)])
    )
    return (
        str(db_path),
        per_event,
        int(row[len(names)] or 0),
        str(row[len(names) + 1] or ""),
    )


def cost_ledger_marks(root: str | Path) -> dict[str, Any]:
    """Cheap change marks for a memoized cost ledger, from one connection.

    ``usage_high_water`` / ``usage_count`` describe the append-only
    ``usage_record`` stream. ``store_fingerprint`` covers everything else a
    ledger joins against: the newest non-usage event (terminal causes, manager
    decisions, claims) and the task table's row count and newest update. A
    ledger may fold new usage events while the fingerprint is unchanged, and
    must rebuild when it changes. Index-backed: no payload is decoded.
    """
    _readiness, db_path = _require_ready(root)
    conn = _connect(db_path, readonly=True)
    try:
        usage = conn.execute(COST_LEDGER_USAGE_MARK_SQL).fetchone()
        other = conn.execute(COST_LEDGER_OTHER_MARK_SQL).fetchone()
        tasks = conn.execute(COST_LEDGER_TASKS_MARK_SQL).fetchone()
    finally:
        conn.close()
    return {
        "usage_high_water": int(usage[0] or 0),
        "usage_count": int(usage[1] or 0),
        "store_fingerprint": (
            str(db_path),
            int(other[0]) if other is not None else 0,
            int(tasks[0] or 0),
            str(tasks[1] or ""),
            str(tasks[2] or ""),
        ),
    }


def append_usage_capture_event(
    root: str | Path,
    task_id: str,
    runner: str,
    payload: dict[str, Any],
) -> tuple[bool, str]:
    """Append one idempotent internal provider-usage capture receipt.

    This is deliberately narrower than the public manager write surface.  It
    exists for terminal-log reconciliation after a process exited but before
    its provider usage reached the canonical task event ledger.  Exact task,
    runner and ``task_mcp_request:<request_id>`` identity are mandatory.
    """

    _readiness, db_path = _require_ready(root)
    request_note = str(payload.get("note") or "")
    if not request_note.startswith("task_mcp_request:") or len(request_note) != 49:
        return False, "usage_capture_request_identity_invalid"
    if str(payload.get("source") or "") not in {
        "task_mcp_launcher",
        "terminal_log_backfill",
    }:
        return False, "usage_capture_source_invalid"
    # Serialized on the same lease as the live usage writer it reconciles
    # against: terminal-log backfill runs from a maintenance process while
    # supervisors are still writing, so the two reach this table concurrently
    # from different processes. ``_begin_immediate`` also puts the
    # already-recorded probe and the INSERT it guards in ONE transaction --
    # under the driver's implicit handling the transaction opened only at the
    # INSERT, leaving the idempotence check outside the write it protects.
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        task = conn.execute(
            "SELECT runner FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        if task is None:
            return False, "task_not_found"
        if str(task["runner"] or "") != runner:
            return False, "runner_mismatch"
        existing = conn.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND event='usage_record' "
            "AND json_extract(payload_json, '$.note')=? LIMIT 1",
            (task_id, request_note),
        ).fetchone()
        if existing is not None:
            return True, "already_recorded"
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) "
            "VALUES (?, 'usage_record', ?, ?, ?)",
            (
                task_id,
                runner,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        conn.commit()
        return True, "recorded"


def _bool_safe_positive_int(value: Any) -> bool:
    return type(value) is int and value >= 1


def accepted_this_attempt(
    card: Mapping[str, Any], *, request_id: str, claim_epoch: Any
) -> bool:
    """Whether ``card`` carries the acceptance seal of exactly this attempt.

    The card's ``accepted_request_id`` and the stored accepted-outcome receipt
    must both name this request and this claim epoch (NF-2026-01706). Archived
    or not yet: automatic review accepts first and archives moments later. A
    superseded card and every other attempt answer ``False``.
    """

    if not request_id or not _bool_safe_positive_int(claim_epoch):
        return False
    if str(card.get("archive_operation") or "").strip().lower() == "superseded":
        return False
    if str(card.get("accepted_request_id") or "") != request_id:
        return False
    accept_evidence = card.get("accept_evidence")
    receipt = (
        accept_evidence.get("accepted_outcome_receipt")
        if isinstance(accept_evidence, Mapping)
        else None
    )
    if not isinstance(receipt, Mapping):
        return False
    return (
        str(receipt.get("request_id") or "") == request_id
        and _bool_safe_positive_int(receipt.get("claim_epoch"))
        and receipt.get("claim_epoch") == claim_epoch
        and _bool_safe_positive_int(card.get("claim_epoch"))
        and card.get("claim_epoch") == claim_epoch
    )


def archived_after_accepting(
    card: Mapping[str, Any], *, request_id: str, claim_epoch: Any
) -> bool:
    """Whether ``card`` was archived after accepting exactly this attempt.

    Automatic review accepts a read-only reviewer and archives it moments
    later (NF-2026-01625); such an archive closes an accepted attempt rather
    than disposing of one, but only with this attempt's seal and receipt.
    """

    return canonical_status(card) == "archived" and accepted_this_attempt(
        card, request_id=request_id, claim_epoch=claim_epoch
    )


def append_live_usage_event(
    root: str | Path,
    task_id: str,
    runner: str,
    *,
    request_id: str,
    claimed_by: str,
    claim_epoch: int,
    payload: Mapping[str, Any],
) -> tuple[bool, str]:
    """Append one live provider-usage event under exact claim authority."""

    if not task_id or not runner:
        return False, "usage_live_task_identity_invalid"
    if not request_id:
        return False, "usage_live_request_id_invalid"
    if not claimed_by:
        return False, "usage_live_claimed_by_invalid"
    if not _bool_safe_positive_int(claim_epoch):
        return False, "usage_live_claim_epoch_invalid"
    if not isinstance(payload, Mapping):
        return False, "usage_live_payload_invalid"

    source = "task_mcp_launcher"
    note = f"task_mcp_request:{request_id}"
    if "source" in payload and str(payload.get("source") or "") != source:
        return False, "usage_live_source_spoof"
    if "note" in payload and str(payload.get("note") or "") != note:
        return False, "usage_live_note_spoof"
    if "request_id" in payload and str(payload.get("request_id") or "") != request_id:
        return False, "usage_live_request_spoof"

    _readiness, db_path = _require_ready(root)
    # The highest-frequency canonical writer: one row per provider turn, from
    # the same supervisor process population that produced the measured lock
    # class (``process_launcher`` records usage in-line with the launch it
    # supervises). It also holds the writer slot across every identity check
    # and the ``json_extract`` idempotence probe below, so it is the next
    # aggregate ``busy_timeout`` exhaustion waiting to happen. Serialized on
    # the same lease as the terminal transitions; see ``_write_connection``.
    with _write_connection(db_path) as conn:
        _begin_immediate(conn)
        # archived_at is part of the lifecycle: canonical_status reads it FIRST
        # and it was never selected, so an archived card could not be
        # recognised as archived here at all. The check that excluded closed
        # records was unreachable for the main closed state.
        row = conn.execute(
            "SELECT runner, status, worker_status, claimed_by, archived_at, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            conn.rollback()
            return False, "task_not_found"
        if str(row["runner"] or "") != runner:
            conn.rollback()
            return False, "runner_mismatch"
        if str(row["claimed_by"] or "") != claimed_by:
            conn.rollback()
            return False, "claimed_by_mismatch"
        status = canonical_status(dict(row))
        # Spend is a fact about an attempt that already ran. Requiring the card
        # to still be `processing` meant the review transition -- which the
        # finalizer performs moments before recording usage -- discarded the
        # cost of every worker that SUCCEEDED, so the ledger accumulated
        # failures only and every by-model and by-provider dimension read
        # "unknown". Identity is what prevents forgery here: launch_request_id
        # and claim_epoch below name this exact attempt, a re-claim increments
        # the epoch, and the note uniqueness check makes the write idempotent.
        # NF-2026-01625: automatic review archives a reviewer moments after
        # accepting it, so an archived card still owes the spend of the one
        # attempt it accepted -- and of no other.
        if status not in task_fsm.CLAIM_ATTEMPT_ACCOUNTABLE_STATUSES and not (
            status == "archived"
            and archived_after_accepting(
                _row_card(row["card_json"]),
                request_id=request_id,
                claim_epoch=claim_epoch,
            )
        ):
            conn.rollback()
            return False, f"lifecycle_mismatch:{status}"
        try:
            card = json.loads(str(row["card_json"] or "{}"))
        except json.JSONDecodeError:
            conn.rollback()
            return False, "card_json_invalid"
        if not isinstance(card, dict):
            conn.rollback()
            return False, "card_json_not_dict"
        if str(card.get("task_id") or task_id) != task_id:
            conn.rollback()
            return False, "task_identity_mismatch"
        if str(card.get("runner") or runner) != runner:
            conn.rollback()
            return False, "runner_identity_mismatch"
        if str(card.get("claimed_by") or claimed_by) != claimed_by:
            conn.rollback()
            return False, "claimed_by_identity_mismatch"
        if str(card.get("launch_request_id") or "") != request_id:
            conn.rollback()
            return False, "request_id_mismatch"
        if card.get("claim_epoch") != claim_epoch:
            conn.rollback()
            return False, "claim_epoch_mismatch"

        existing = conn.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND event='usage_record' "
            "AND json_extract(payload_json, '$.note')=? LIMIT 1",
            (task_id, note),
        ).fetchone()
        if existing is not None:
            conn.rollback()
            return True, "already_recorded"

        event_payload = {
            **dict(payload),
            "source": source,
            "note": note,
            "request_id": request_id,
            "runner": runner,
            "claimed_by": claimed_by,
            "claim_epoch": claim_epoch,
        }
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) "
            "VALUES (?, 'usage_record', ?, ?, ?)",
            (
                task_id,
                runner,
                json.dumps(event_payload, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        conn.commit()
        return True, "recorded"


def manager_decision_counts(root: str | Path) -> dict[str, Any]:
    """Return exact review decisions plus bounded review-to-decision latency."""

    _readiness, db_path = _require_ready(root)
    conn = _connect(db_path, readonly=True)
    try:
        row = conn.execute(
            "SELECT "
            "SUM(CASE WHEN event='accept_review' THEN 1 ELSE 0 END) accepted, "
            "SUM(CASE WHEN event='reject_review' THEN 1 "
            "  WHEN event IN ('archived','superseded') "
            "   AND json_extract(payload_json, '$.reason') LIKE 'reject_review:%' "
            "  THEN 1 ELSE 0 END) rejected "
            "FROM task_events "
            "WHERE event IN ('accept_review','reject_review','archived','superseded')"
        ).fetchone()
        accepted = int(row["accepted"] or 0)
        rejected = int(row["rejected"] or 0)
        latency_rows = conn.execute(
            "WITH decisions AS MATERIALIZED ("
            " SELECT event_id,task_id,event,"
            "  CASE WHEN event IN ('archived','superseded') THEN payload_json END "
            "   AS payload_json,created_at "
            " FROM task_events "
            " WHERE event IN ('accept_review','reject_review','archived','superseded') "
            " ORDER BY event_id DESC LIMIT 5000"
            "), review_ids AS ("
            " SELECT d.event_id decision_id, MAX(r.event_id) review_id "
            " FROM decisions d LEFT JOIN task_events r "
            " ON r.task_id=d.task_id AND r.event='terminal_review' "
            " AND r.event_id<d.event_id GROUP BY d.event_id"
            ") "
            "SELECT d.event,d.payload_json,d.created_at decision_at,r.created_at review_at "
            "FROM decisions d JOIN review_ids x ON x.decision_id=d.event_id "
            "LEFT JOIN task_events r ON r.event_id=x.review_id "
            "ORDER BY d.event_id DESC"
        ).fetchall()
        latency: dict[str, list[float]] = {"accepted": [], "rejected": []}
        for item in latency_rows:
            event = str(item["event"] or "")
            if event in {"archived", "superseded"}:
                try:
                    payload = json.loads(str(item["payload_json"] or "{}"))
                except json.JSONDecodeError:
                    continue
                if not str(payload.get("reason") or "").startswith("reject_review:"):
                    continue
                kind = "rejected"
            else:
                kind = "accepted" if event == "accept_review" else "rejected"
            try:
                decision_at = datetime.fromisoformat(str(item["decision_at"]).replace("Z", "+00:00"))
                review_at = datetime.fromisoformat(str(item["review_at"]).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                continue
            seconds = max(0.0, (decision_at - review_at).total_seconds())
            latency[kind].append(seconds)

        def latency_summary(values: list[float]) -> dict[str, Any]:
            ordered = sorted(values)
            if not ordered:
                return {"count": 0, "p50_seconds": None, "p95_seconds": None}
            percentile = lambda fraction: ordered[min(len(ordered) - 1, int((len(ordered) - 1) * fraction))]
            return {
                "count": len(ordered),
                "p50_seconds": round(percentile(0.50), 3),
                "p95_seconds": round(percentile(0.95), 3),
            }

        return {
            "accepted": accepted,
            "rejected": rejected,
            "total": accepted + rejected,
            "accepted_latency": latency_summary(latency["accepted"]),
            "rejected_latency": latency_summary(latency["rejected"]),
            "latency_sample_limit": 5000,
        }
    finally:
        conn.close()


def latest_manager_decisions(root: str | Path, *, limit: int = 50_000) -> dict[str, dict[str, str]]:
    """Return the latest explicit manager review decision for each task.

    Archived/superseded rows count as rejection only when their durable reason
    is a ``reject_review:`` disposition. Other lifecycle archival is not a
    quality judgment and is intentionally excluded.
    """

    _readiness, db_path = _require_ready(root)
    conn = _connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT task_id, event, "
            # The prefix test runs in SQL so only an integer reaches Python: an
            # unpaired surrogate escape in a reason does not decode as UTF-8 text.
            "CASE WHEN event IN ('archived','superseded') AND json_valid(payload_json) "
            "THEN substr(json_extract(payload_json, '$.reason'), 1, 14) = 'reject_review:' "
            "END AS is_reject_reason, created_at FROM task_events "
            "WHERE event IN ('accept_review','reject_review','archived','superseded') "
            "ORDER BY event_id DESC LIMIT ?",
            (max(1, min(int(limit), 50_000)),),
        ).fetchall()
    finally:
        conn.close()
    decisions: dict[str, dict[str, str]] = {}
    for row in rows:
        task_id = str(row["task_id"] or "")
        if not task_id or task_id in decisions:
            continue
        event = str(row["event"] or "")
        if event == "accept_review":
            decision = "accepted"
        elif event == "reject_review":
            decision = "rejected"
        else:
            if not row["is_reject_reason"]:
                continue
            decision = "rejected"
        decisions[task_id] = {
            "decision": decision,
            "event": event,
            "created_at": str(row["created_at"] or ""),
        }
    return decisions


def _activate_canonical_authority(registry_path: Path, canonical_db: Path) -> dict[str, Any]:
    """Promote task_queue authority to canonical_active for a freshly
    initialized (never-legacy-imported) repository."""
    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    record = None
    for item in payload.get("databases") or []:
        if isinstance(item, dict) and item.get("id") == "task_queue":
            record = item
            break
    if record is None:
        raise InitializationRefusedError("task_queue_record_missing_in_registry")

    db_hash = sha256_file(canonical_db)
    authority = record.setdefault("authority", {})
    migration = record.setdefault("migration", {})
    integrity = record.setdefault("integrity", {})
    generation = int(migration.get("generation") or 0) + 1
    authority.update(
        {
            "state": "canonical_active",
            "canonical_active": True,
            "legacy_active": False,
            "live_cutover": True,
        }
    )
    migration.update(
        {
            "generation": generation,
            "source_read_only": True,
            "rollback_source_hash": db_hash,
            "cutover_performed": True,
            "legacy_deleted": False,
            "rollback_performed": False,
        }
    )
    integrity.update(
        {
            "state": "fresh_repository_initialized",
            "rollback_source_sha256": db_hash,
        }
    )
    _atomic_write_json(registry_path, payload)
    return record


def initialize_repository(
    root: str | Path,
    *,
    expected_repo_id: str | None = None,
) -> dict[str, Any]:
    """The one bounded, idempotent, fail-closed initialization action.

    Creates or validates the manifest, registry and canonical task queue.
    A fresh repository receives empty compatible auxiliary stores.  An older
    AIWorkHub registry that explicitly names a repository-relative read-only
    ``legacy_source`` is migrated once with SQLite's online backup API and
    switched to canonical authority; legacy files are never deleted.
    """
    normalized_expected = str(expected_repo_id or "").strip() or None

    try:
        repo: RepositoryState = inspect_repository(root)
        if normalized_expected is not None and repo.manifest.repo_id != normalized_expected:
            raise InitializationRefusedError("repo_id_path_mismatch")
    except ManifestMissingError:
        repo = bootstrap_repository(root, repo_id=normalized_expected)
    except ManifestInvalidError as exc:
        raise InitializationRefusedError(f"manifest_invalid:{exc}") from exc

    registry_path = repo.root / STORAGE_REGISTRY_REL
    if not registry_path.exists():
        _atomic_write_json(registry_path, default_registry_payload(repo.manifest.repo_id))

    try:
        registry = load_storage_registry(repo.root, expected_repo_id=repo.manifest.repo_id)
    except StorageRegistryError as exc:
        raise InitializationRefusedError(f"storage_registry_invalid:{exc}") from exc

    canonical_db = resolve_database_path(registry, "task_queue")
    created_db = False
    if not canonical_db.is_file():
        _atomic_init_schema(canonical_db)
        created_db = True
    else:
        upgraded_schema = _upgrade_compatible_schema(canonical_db)
        if not _schema_ok(canonical_db):
            raise InitializationRefusedError("canonical_db_present_but_schema_incomplete")
        qc = quick_check(canonical_db)
        if qc != "ok":
            raise InitializationRefusedError(f"canonical_db_quick_check_failed:{qc}")

    db = registry.databases["task_queue"]
    activated = False
    if not (db.canonical_active and not db.legacy_active and db.live_cutover):
        _activate_canonical_authority(registry_path, canonical_db)
        activated = True

    auxiliary = _reconcile_auxiliary_databases(repo, registry_path)

    try:
        provider_guards = apply_repository_guards(repo.root)
    except ProviderGuardError as exc:
        raise InitializationRefusedError(f"provider_guard_install_failed:{exc}") from exc

    # NeedFix is an additive repo-local auxiliary store. Fresh initialization
    # must create it in the same bounded operation so the dashboard's first
    # read never reports a false missing-table error.
    needfix_storage = ensure_needfix_storage(repo.root)

    # NF-2026-02873: a fresh repository receives the universal recipes and its
    # own tools/ library here, best-effort. include_conditional=False never runs
    # the toolchain probe; the bootstrap-scheduled seed adds the conditional
    # entries. Measured on an empty tmp repository (Windows, warm import, one
    # batched connection): +35..83 ms per init across two runs (min 324-337 ms
    # vs 241-301 ms unseeded); seed_repository alone 38-45 ms -- see
    # test_init_seed_cost_is_small, which reports the numbers as a warning.
    try:
        from . import manager_recipe_tools  # lazy: manager_recipe_tools imports core

        recipe_seed: dict[str, Any] = manager_recipe_tools.seed_repository(
            repo.root, include_conditional=False
        )
    except Exception as exc:  # noqa: BLE001 - seeding never fails or gates init
        recipe_seed = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:240]}

    # NF-2026-02610: this process just wrote every readiness input, so name
    # them before the check below; it is then bracketed and memoized, and the
    # caller's next open of the unchanged store skips the full readiness walk.
    _seed_readiness_inputs(
        repo.root,
        (str(repo.manifest_path), str(registry.registry_path), str(canonical_db)),
    )
    readiness = storage_readiness(repo.root)
    return {
        "ok": readiness.ready,
        "repo_id": repo.manifest.repo_id,
        "repo_name": repo.manifest.repo_name,
        "created_manifest": normalized_expected is None and created_db,
        "created_canonical_db": created_db,
        "upgraded_canonical_schema": bool(locals().get("upgraded_schema", False)),
        "activated_canonical_authority": activated,
        "legacy_imported": bool(auxiliary["migrated"]),
        "legacy_deleted": False,
        "auxiliary_storage": auxiliary,
        "needfix_storage": needfix_storage,
        "recipe_seed": recipe_seed,
        "provider_guards": provider_guards,
        "storage": readiness.as_dict(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


__all__ = [
    "CANONICAL_STATUSES",
    "CURRENT_EPISODE_CARD_FIELDS",
    "InitializationRefusedError",
    "REQUIRED_TABLES",
    "SCHEMA",
    "SCHEMA_ID",
    "StorageNotReadyError",
    "StorageReadiness",
    "storage_readiness",
    "TaskStoreError",
    "archive_task",
    "append_live_usage_event",
    "begin_claim_episode",
    "callback_bridge_health",
    "canonical_db_path",
    "canonical_status",
    "database_identity",
    "exact_status_counts",
    "get_task_events",
    "get_task",
    "initialize_repository",
    "list_tasks",
    "manager_decision_counts",
    "mark_launch_failed",
    "mark_terminal_review",
    "quick_check",
    "recover_blocked_rework",
    "restore_task",
    "sha256_file",
    "ensure_needfix_storage",
]


def ensure_needfix_storage(repo_root) -> dict[str, object]:
    """Narrow, additive: idempotently ensure the repo-scoped NeedFix store
    exists alongside canonical task storage. Never mutates task tables and
    preserves any existing task-store authority/state."""
    from . import needfix_store

    return needfix_store.initialize_repository(repo_root)
