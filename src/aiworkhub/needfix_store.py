"""Durable, repo-scoped NeedFix intake registry.

This module is additive and self-contained: it never mutates or weakens
existing task lifecycle, blocked-rework, predecessor-selection, validation
or manager gate behavior in ``task_store.py`` / ``core.py`` / ``server.py``.
NeedFix is deliberately a *separate* state space from canonical task state.

Storage: one bounded SQLite database per repository at
``<repo_root>/.aiworkhub/tasking/needfix.sqlite`` (mirrors the canonical
task store's repo-local isolation pattern). A worker may only ever place a
NeedFix into ``captured`` (unverified proposal) state; only an explicit
manager-side call may ``add`` with elevated authority fields or invoke
``convert``. The two authority paths are functionally distinct:

* ``capture_proposal`` -- worker/unverified entry point. Always lands in
  status ``captured`` regardless of caller-supplied status.
* ``add_needfix`` -- manager mutation entry point. May set richer initial
  fields but still defaults to ``captured`` unless explicitly elevated by
  a caller that has independently established manager authority.

Full lifecycle:
  captured -> triaged -> accepted|duplicate|rejected|deferred
  accepted -> task_planned -> task_created -> resolved
  [archived] available at any non-transient state; restore back to
  captured/triaged/accepted via explicit manager action.

Conversion (``convert_needfix``) is explicit only: nothing here ever
implicitly creates or launches a task. It first atomically claims exactly
one NeedFix row (``accepted`` or ``task_planned`` -> ``converting``) using a
conditional ``UPDATE ... WHERE status = ?`` so concurrent callers cannot
both win the claim (fail-closed on 0 rows updated). ``captured`` and
``triaged`` are *not* claimable -- the captured/unverified guard ensures
only manager-affirmed NeedFixes can convert. It then invokes the
caller-supplied ``create_task_fn`` (bound to the existing authoritative
task store's ``create_task``) to create one schema-valid canonical task.
On success the NeedFix transitions to ``task_created`` with the resulting
``converted_task_id`` recorded, atomically and durably. On failure the
claim is compensated back to its pre-claim status so the NeedFix is never
stranded as ``task_created`` without a real task. A retried conversion for
a NeedFix already in ``task_created`` is idempotent: it does not attempt a
second task creation and simply returns the previously recorded
``converted_task_id`` (lost-ack-safe reconciliation).

Duplicate-parent cycle guard: ``mark_duplicate`` validates that the
proposed ``duplicate_parent_id`` does not itself point (directly or
transitively) to the current NeedFix, preventing infinite cycles.

IDs are stable, repo-local NF-YYYY-NNNNN format (e.g. NF-2026-00001).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from . import private_names, shared_store_guard, task_plan

SCHEMA_ID = "aiworkhub.needfix_store.v4"
CAUSED_BY_SCHEMA_ID = "aiworkhub.accepted_outcome_identity.v1"
ACCEPTED_OUTCOME_RECEIPT_SCHEMA_ID = "aiworkhub.accepted_outcome_receipt.v1"
ACCEPTED_OUTCOME_RECEIPT_FIELDS = frozenset({
    "schema_id", "receipt_id", "task_id", "request_id", "claim_epoch",
    "base_oid", "promoted_paths", "changed_path_hashes",
    "attempt_artifact_manifest_id", "repository_revision",
})
# The OPTIONAL receipt fields task_engine.accept_review may seal beside the
# required set: ``manager_correction`` (NF-2026-01436), ``promotion_merge``
# (NF-2026-01518) and ``hand_promotion`` (NF-2026-02524). The one definition
# every receipt reader admits (NF-2026-03082); deep shape stays with task_engine.
ACCEPTED_OUTCOME_RECEIPT_OPTIONAL_FIELDS = frozenset({
    "manager_correction", "promotion_merge", "hand_promotion",
})


def accepted_outcome_receipt_keys_admitted(receipt: Mapping[str, Any]) -> bool:
    """``required <= keys <= required | optional``, each present optional a mapping."""

    keys = set(receipt)
    return (
        ACCEPTED_OUTCOME_RECEIPT_FIELDS <= keys
        and keys <= ACCEPTED_OUTCOME_RECEIPT_FIELDS | ACCEPTED_OUTCOME_RECEIPT_OPTIONAL_FIELDS
        and all(
            isinstance(receipt[name], Mapping)
            for name in ACCEPTED_OUTCOME_RECEIPT_OPTIONAL_FIELDS & keys
        )
    )
_PREFIXED_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

HUB_DIRNAME = ".aiworkhub"
NEEDFIX_DB_REL = (HUB_DIRNAME, "tasking", "needfix.sqlite")

# Bounded payload guards -- no unbounded payloads, no artificial token cap
# beyond a generous, documented ceiling that protects the durable store
# from pathological input rather than throttling legitimate work.
MAX_DESCRIPTION_BYTES = 200_000
MAX_EVIDENCE_BYTES = 500_000
MAX_RECOVERY_REASON_BYTES = 4_096
MAX_LIST_LIMIT = 500
DEFAULT_LIST_LIMIT = 100

STATUSES: tuple[str, ...] = (
    "captured",      # unverified worker proposal, entry state
    "triaged",       # initial manager review completed
    "accepted",      # confirmed valid, ready for task planning
    "duplicate",     # marked as duplicate of another needfix
    "rejected",      # explicitly rejected with reason
    "deferred",      # postponed for later consideration
    "task_planned",  # task creation planned/queued
    "task_created",  # converted; converted_task_id recorded
    "resolved",      # underlying issue resolved
    "archived",      # soft-deleted, audited, restorable
)

CLAIMABLE_STATUSES: tuple[str, ...] = ("accepted", "task_planned")
LEGACY_NULL_CLAIM_ID = "legacy-null-claim"
MAX_LEGACY_CLAIM_PROVENANCE_EVENTS = 64

TERMINAL_STATUSES: tuple[str, ...] = ("duplicate", "rejected", "resolved")

VALID_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "captured": ("triaged", "duplicate", "rejected", "archived"),
    "triaged": ("accepted", "duplicate", "rejected", "deferred", "archived"),
    "accepted": ("task_planned", "duplicate", "rejected", "deferred", "archived"),
    "duplicate": ("archived",),
    "rejected": ("archived",),
    "deferred": ("triaged", "accepted", "rejected", "archived"),
    "task_planned": ("task_created", "accepted", "archived"),
    "task_created": ("resolved", "archived"),
    "resolved": ("archived",),
    "archived": (),  # restore handles archive specially
}

SEVERITIES: tuple[str, ...] = ("critical", "high", "medium", "low", "info")

KINDS: tuple[str, ...] = (
    "bug",
    "feature",
    "improvement",
    "idea",
    "technical_debt",
    "optimization",
    "benchmark_gap",
    "documentation_drift",
    "security_risk",
    "investigation",
    "roadmap_candidate",
    # Preserve the foundation's original public values for compatibility.
    "refactor",
    "security",
    "docs",
    "other",
)

# Synonyms a manager types for a kind that is not in ``KINDS``. Measured over
# 27 manager sessions: 11 of 14 needfix_add refusals were ``invalid kind`` on
# exactly these words, and the vocabulary was only ever revealed in the error
# text. The MCP wrappers map them before the store validates and report the
# mapping as ``kind_normalized`` so the call succeeds and the substitution is
# visible, never silent. The store itself stays strict: ``KINDS`` is the only
# vocabulary it accepts.
KIND_SYNONYMS: dict[str, str] = {
    "gap": "improvement",
    "defect": "bug",
    "performance": "optimization",
    "design": "refactor",
    "dead_code": "technical_debt",
    "test_coverage": "improvement",
}


def normalize_kind(kind: Any) -> tuple[str, dict[str, str] | None]:
    """Return ``(canonical_kind, mapping)`` for a caller-supplied kind.

    ``mapping`` is ``{"from": <typed>, "to": <canonical>}`` when a synonym
    was substituted and ``None`` when the value was passed through unchanged
    (a valid kind, or an unknown one that the store will refuse by name).
    """

    text = str(kind or "").strip()
    lowered = text.lower()
    if lowered in KINDS:
        return lowered, None
    canonical = KIND_SYNONYMS.get(lowered)
    if canonical is None:
        return text, None
    return canonical, {"from": text, "to": canonical}


def merge_patch(target: Any, patch: Mapping[str, Any]) -> dict[str, Any]:
    """Apply a JSON merge patch (RFC 7396) to ``target`` and return the result.

    Keys in ``patch`` are merged into ``target``; a ``None`` value deletes the
    key; nested objects merge recursively; any other value replaces. The
    inputs are never mutated.
    """

    result: dict[str, Any] = dict(target) if isinstance(target, Mapping) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        elif isinstance(value, Mapping) and isinstance(result.get(key), Mapping):
            result[key] = merge_patch(result[key], value)
        elif isinstance(value, Mapping):
            result[key] = merge_patch({}, value)
        else:
            result[key] = value
    return result


NF_ID_RE = re.compile(r'^NF-\d{4}-\d{5}$')
MAX_ID_SEQUENCE = 99999

# Durable lineage authority event: every verified reopen of a superseded task
# link is recorded once; its exact count drives reopen_generation derivation.
REOPEN_EVENT = "superseded_task_link_reopened"

# Audit event for a NeedFix link moved from a superseded task onto the
# successor the coordinator declared with ``supersede --by``.
SUPERSEDED_REBIND_EVENT = "superseded_task_rebound"

# ---------------------------------------------------------------------------
# Derived ACTIVE state (read-time, never persisted).
#
# The NeedFix active view is DERIVED at read time from the linked task card's
# current canonical status. Nothing here synchronises card status into the
# NeedFix store: there is deliberately no background daemon, queue or repair
# step, so the two stores cannot drift apart. A card cancelled at 3am puts its
# NeedFix back on the active list on the very next read -- self-healing by
# construction.
# ---------------------------------------------------------------------------

# --- Inner layer: the linked task CARD's canonical status buckets -----------
# Canonical card statuses whose task still owns the problem -> hidden (owned).
OWNED_CARD_STATUSES: frozenset[str] = frozenset(
    ("pending", "processing", "review")
)

# Canonical card statuses that stopped with no worker holding the problem ->
# stays on the active list (stalled) while the card remains linkable.
STALLED_CARD_STATUSES: frozenset[str] = frozenset(("blocked",))

# Canonical card statuses whose fix has landed -> hidden, recorded as fixed.
CLOSED_CARD_STATUSES: frozenset[str] = frozenset(
    ("finished", "archived", "accepted", "closed", "done")
)

# Canonical card statuses whose owning task died -> ACTIVE AGAIN unless a
# successor landed the fix.
REOPEN_CARD_STATUSES: frozenset[str] = frozenset(
    ("superseded", "cancelled", "canceled")
)

# Card statuses a manager may link an existing NeedFix to after the fact.
# Archived tasks are terminal inventory and cannot receive a fresh link.
LINKABLE_CARD_STATUSES: frozenset[str] = (
    OWNED_CARD_STATUSES | STALLED_CARD_STATUSES | CLOSED_CARD_STATUSES
) - {"archived"}

# Positive manager evidence that an absent linked card is a foreign import,
# not a dangling reference -- the ONLY thing that may additionally hide a
# NeedFix whose card no longer exists. An absent card without this exact tag
# always stays ACTIVE (see ``ACTIVE_STATE_DEFINITION`` and
# ``derive_active_state``).
FOREIGN_ORIGIN_CARD_TAG = "foreign_origin_card"

# --- Outer layer: the NeedFix's OWN lifecycle status decides first ----------
# A NeedFix that is itself terminal is a decided non-problem (rejected /
# duplicate) or an already-recorded closure (resolved / archived). It is never
# active, regardless of any linked card, and the card lookup NEVER runs for it.
NEEDFIX_TERMINAL_STATUSES: frozenset[str] = frozenset(
    ("rejected", "duplicate", "resolved", "archived")
)

# Every remaining status the table can hold -- including the transient
# ``converting`` -- defers to the card status buckets above. Enumerated
# explicitly so that a status nobody thought about is NOT silently treated as
# ACTIVE: an unrecognised NeedFix status fails closed off the active list.
NEEDFIX_CARD_DERIVED_STATUSES: frozenset[str] = frozenset(
    (
        "captured",
        "triaged",
        "accepted",
        "deferred",
        "task_planned",
        "task_created",
        "converting",
    )
)

# Derived states a row may resolve to at read time.
ACTIVE_STATES: tuple[str, ...] = (
    "active", "owned", "stalled", "closed", "reopened", "unknown",
    "foreign_card_unverified",
)


def _fmt_statuses(statuses: frozenset[str]) -> str:
    return ", ".join(sorted(statuses))


# ACTIVE_STATE_DEFINITION is DERIVED from the status buckets (not restated), so
# the human-readable contract cannot drift from the behaviour it describes.
ACTIVE_STATE_DEFINITION = (
    "A NeedFix is ACTIVE only when its OWN status is not terminal (terminal: "
    f"{_fmt_statuses(NEEDFIX_TERMINAL_STATUSES)}) and its linked task card is "
    "empty, names a card that no longer exists, or names a card whose "
    "canonical status leaves the problem live. It is OWNED (hidden from the "
    f"active list) while the card status is one of {_fmt_statuses(OWNED_CARD_STATUSES)}. "
    "It is STALLED (on the active list, no worker owns it) while the card "
    f"status is one of {_fmt_statuses(STALLED_CARD_STATUSES)}. "
    "It is CLOSED (hidden, recorded as fixed) while the card status is one of "
    f"{_fmt_statuses(CLOSED_CARD_STATUSES)}, or was superseded/cancelled with a "
    "successor that landed; an archived card or successor counts as closed "
    "only with accepted evidence or, for the card itself, a landed successor. "
    "It is ACTIVE AGAIN (reopened) while the card status "
    f"is one of {_fmt_statuses(REOPEN_CARD_STATUSES)} without a landed successor, "
    "or the card was archived with neither accepted evidence nor a landed successor. "
    "It is foreign_card_unverified (hidden) only when the linked card is absent "
    f"AND the record is tagged {FOREIGN_ORIGIN_CARD_TAG!r} -- positive manager "
    "evidence the link is a foreign import; an untagged absent card always "
    "stays ACTIVE."
)

# --- Work-state projection (read-time, never persisted) ----------------------
# A finer operator reading of the SAME derivation: each row's derived state
# (above) plus, for a derived-active row, its own status projects onto exactly
# one work state, so the single active count splits into undecided,
# decided-but-unstarted, stuck and reopened work, and what is in work or
# finished becomes visible at all. ``derive_work_state`` implements it.
WORK_STATES: tuple[str, ...] = (
    "untriaged", "decided_no_card", "in_work", "stalled", "reopened", "deferred",
    "closed",
)

# The work states a derived-ACTIVE row projects onto. Every other work state is
# off the active list, so over any candidate set these sum to the active count.
ACTIVE_WORK_STATES: frozenset[str] = frozenset(
    ("untriaged", "decided_no_card", "stalled", "reopened", "deferred")
)

# Derived states whose work state does not depend on the row's own status.
# ``active`` is split by own status in ``derive_work_state``. ``unknown`` and
# ``foreign_card_unverified`` are off the active list by derivation, so they
# project off it too (``closed``) and are never counted as live work.
_WORK_STATE_BY_DERIVED_STATE: dict[str, str] = {
    "owned": "in_work",
    "stalled": "stalled",
    "reopened": "reopened",
    "closed": "closed",
    "unknown": "closed",
    "foreign_card_unverified": "closed",
}

WORK_STATE_DEFINITION = (
    "work_state projects the derived ACTIVE state onto exactly one of "
    f"{', '.join(WORK_STATES)}. A derived-active row is deferred when its own "
    "status is deferred, untriaged when its own status is captured, and "
    "decided_no_card otherwise (triaged, accepted, task_planned, task_created "
    "or converting with no live card carrying the fix: unlinked, a linked card "
    "that no longer exists, or a card status nobody recognises). owned -> "
    f"in_work (card status {_fmt_statuses(OWNED_CARD_STATUSES)}); stalled -> "
    f"stalled (card status {_fmt_statuses(STALLED_CARD_STATUSES)}); reopened -> "
    "reopened; closed (own status terminal or fixed by a card) -> closed, and "
    "the off-list unknown and foreign_card_unverified states also project to "
    "closed so they are never counted as live work. The active work states "
    f"({_fmt_statuses(ACTIVE_WORK_STATES)}) always sum to the active count."
)

# Longest id/title ``query`` a listing accepts; longer input is refused.
MAX_QUERY_CHARS = 200

# The underived reason every explicit status/kind/severity filter reports: such
# a filter is a raw field browse, never the derived active set.
RAW_FILTER_UNDERIVED_REASON = "explicit_status_kind_severity_filter_returns_raw_rows"


class NeedFixError(Exception):
    """Base error for NeedFix registry operations."""


class NeedFixNotFoundError(NeedFixError):
    pass


class NeedFixConflictError(NeedFixError):
    """Raised when a concurrency guard or lifecycle guard fails closed."""


class NeedFixValidationError(NeedFixError):
    pass


def accepted_outcome_receipt_is_well_formed(
    receipt: Any, *, task_id: str, request_id: str
) -> bool:
    """Validate the exact receipt schema persisted by task_engine.accept_review."""

    if (
        not isinstance(receipt, Mapping)
        or not accepted_outcome_receipt_keys_admitted(receipt)
        or receipt.get("schema_id") != ACCEPTED_OUTCOME_RECEIPT_SCHEMA_ID
        or receipt.get("task_id") != task_id
        or receipt.get("request_id") != request_id
        or not isinstance(receipt.get("claim_epoch"), int)
        or isinstance(receipt.get("claim_epoch"), bool)
        or not isinstance(receipt.get("base_oid"), str)
        or not receipt.get("base_oid")
    ):
        return False
    paths = receipt.get("promoted_paths")
    hashes = receipt.get("changed_path_hashes")
    if (
        not isinstance(paths, list)
        or any(not isinstance(path, str) for path in paths)
        or paths != sorted(set(paths))
        or not isinstance(hashes, Mapping)
        or set(hashes) != set(paths)
        or any(
            value is not None
            and (not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value))
            for value in hashes.values()
        )
    ):
        return False
    digest_shape_valid = bool(
        isinstance(receipt.get("receipt_id"), str)
        and _PREFIXED_SHA256_RE.fullmatch(receipt["receipt_id"])
        and isinstance(receipt.get("attempt_artifact_manifest_id"), str)
        and re.fullmatch(r"[0-9a-f]{64}", receipt["attempt_artifact_manifest_id"])
        and isinstance(receipt.get("repository_revision"), str)
        and _PREFIXED_SHA256_RE.fullmatch(receipt["repository_revision"])
    )
    if not digest_shape_valid:
        return False
    revision = "sha256:" + hashlib.sha256(json.dumps(
        {"base_oid": receipt["base_oid"], "changed_path_hashes": dict(hashes)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()).hexdigest()
    unsigned = dict(receipt)
    receipt_id = unsigned.pop("receipt_id")
    expected_receipt_id = "sha256:" + hashlib.sha256(json.dumps(
        unsigned,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()).hexdigest()
    return receipt["repository_revision"] == revision and receipt_id == expected_receipt_id


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db_path(repo_root: str | Path) -> Path:
    root = Path(repo_root)
    return root.joinpath(*NEEDFIX_DB_REL)


def _icontains(haystack: Any, needle: Any) -> int:
    """1 when ``needle`` (already casefolded) occurs in ``haystack``, casefolded.

    The single id/title match rule: registered as the SQL function
    ``nf_icontains`` for ``_needfix_filter`` and called directly by
    ``_record_matches``, so the SQL and in-memory filters cannot disagree.
    """
    return int(str(needle or "") in str(haystack or "").casefold())


def _normalized_query(query: str | None) -> str:
    """The casefolded, stripped id/title query; refused over ``MAX_QUERY_CHARS``."""
    text = str(query or "").strip()
    if len(text) > MAX_QUERY_CHARS:
        raise NeedFixValidationError(
            f"query is {len(text)} characters; the limit is {MAX_QUERY_CHARS}"
        )
    return text.casefold()


def _record_matches(record: Mapping[str, Any], needle: str) -> bool:
    return any(_icontains(record.get(key), needle) for key in ("id", "title"))


def _connect(repo_root: str | Path) -> sqlite3.Connection:
    path = _db_path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    conn.create_function("nf_icontains", 2, _icontains, deterministic=True)
    return conn


def _generate_nf_id(conn: sqlite3.Connection, repo_root: str | Path | None = None) -> str:
    """Generate a stable NF-YYYY-NNNNN ID scoped to this repository.

    Sequence resets per year and is repo-isolated via the single database. With
    ``repo_root`` the id is also above shared_store_guard.needfix_id_floor (read once
    here: the retained sentinels' highest NF number), so a store that went backwards
    never hands out an id the repository already released; existing ids are untouched.
    """
    year = datetime.now(timezone.utc).strftime("%Y")
    row = conn.execute(
        "SELECT id FROM needfix WHERE id LIKE ? ORDER BY id DESC LIMIT 1",
        (f"NF-{year}-%",),
    ).fetchone()
    if row is not None:
        last_num = int(row["id"].split("-")[-1])
        next_num = last_num + 1
    else:
        next_num = 1
    if repo_root is not None:
        next_num = max(next_num, shared_store_guard.needfix_id_floor(repo_root, year) + 1)
    if next_num > MAX_ID_SEQUENCE:
        raise NeedFixError(f"NF ID sequence exhausted for year {year}")
    return f"NF-{year}-{next_num:05d}"


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS needfix (
    id TEXT PRIMARY KEY,
    dedupe_key TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'other',
    severity TEXT NOT NULL DEFAULT 'medium',
    tags_json TEXT NOT NULL DEFAULT '[]',
    scope TEXT,
    scope_files_json TEXT DEFAULT '[]',
    scope_symbols_json TEXT DEFAULT '[]',
    provenance_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    readiness_score INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    duplicate_parent_id TEXT,
    converted_task_id TEXT,
    conversion_claim_id TEXT,
    caused_by_json TEXT,
    reopen_generation INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    task_planned_at TEXT,
    resolved_at TEXT,
    archived_at TEXT,
    UNIQUE(dedupe_key, status) ON CONFLICT IGNORE
);

CREATE INDEX IF NOT EXISTS idx_needfix_dedupe ON needfix(dedupe_key);
CREATE INDEX IF NOT EXISTS idx_needfix_status ON needfix(status);
CREATE INDEX IF NOT EXISTS idx_needfix_kind ON needfix(kind);
CREATE INDEX IF NOT EXISTS idx_needfix_severity ON needfix(severity);
CREATE INDEX IF NOT EXISTS idx_needfix_duplicate_parent ON needfix(duplicate_parent_id);

CREATE TABLE IF NOT EXISTS needfix_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    needfix_id TEXT NOT NULL,
    event TEXT NOT NULL,
    detail_json TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_needfix_events_id ON needfix_events(needfix_id);

CREATE TABLE IF NOT EXISTS needfix_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """Return True when ``column`` is present in the live ``table`` schema."""
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row["name"] == column for row in rows)


REOPEN_EVENT_LEGACY_ALIAS = "archived_task_link_reopened"
# A task_created link whose task this host once held but no longer has (the
# records janitor retired it) is reopened under its own event name.
REOPEN_EVENT_MISSING_TASK = "missing_task_link_reopened"
# A signal filed again after its NeedFix was resolved reopens that same row
# (see ``_reopen_recurred``) instead of being swallowed as a dedupe hit.
REOPEN_EVENT_RECURRED = "recurred_after_resolve"
REOPEN_EVENT_ORPHAN_RETURN = "orphaned_conversion_returned_to_accepted"
# One compatible durable reopen vocabulary shared by the reopen writers and
# the authoritative read validator: the canonical superseded reopen event
# plus its authenticated legacy ordinary-archive alias, the missing-task
# reopen, the recurrence reopen, and an orphan-returned conversion. Each
# name counts as exactly one durable reopen for generation authority, so
# authenticated legacy ``archived_task_link_reopened`` rows stay readable
# without any direct database edit, and a recurred or orphan-returned row
# converts to a fresh ``-rN`` task_id instead of the archived card's.
REOPEN_EVENT_ALIASES: tuple[str, ...] = (
    REOPEN_EVENT, REOPEN_EVENT_LEGACY_ALIAS, REOPEN_EVENT_MISSING_TASK,
    REOPEN_EVENT_RECURRED, REOPEN_EVENT_ORPHAN_RETURN,
)
_REOPEN_EVENT_MARKS = ", ".join("?" for _ in REOPEN_EVENT_ALIASES)


def _durable_reopen_count(conn: sqlite3.Connection, needfix_id: str) -> int:
    """Exact durable lineage authority: recorded reopen event count."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM needfix_events "
        f"WHERE needfix_id = ? AND event IN ({_REOPEN_EVENT_MARKS})",
        (needfix_id, *REOPEN_EVENT_ALIASES),
    ).fetchone()
    return int(row["n"])


def _backfill_legacy_reopen_generation(conn: sqlite3.Connection) -> None:
    """Derive ``reopen_generation`` for legacy rows from durable reopen events.

    Rows still carrying the migration default of 0 and with at least one
    durable reopen event are rewritten to that exact count. A nonzero stored
    generation is not recounted: the only allowed delta is the newly counted
    orphan-return events, and only when adding that count makes the stored
    value equal the durable total. Any other divergence is left untouched.
    """
    conn.execute(
        "UPDATE needfix SET reopen_generation = ("
        "    SELECT COUNT(*) FROM needfix_events e "
        f"    WHERE e.needfix_id = needfix.id AND e.event IN ({_REOPEN_EVENT_MARKS})"
        ") WHERE reopen_generation = 0 AND ("
        "    SELECT COUNT(*) FROM needfix_events e "
        f"    WHERE e.needfix_id = needfix.id AND e.event IN ({_REOPEN_EVENT_MARKS})"
        ") > 0",
        (*REOPEN_EVENT_ALIASES, *REOPEN_EVENT_ALIASES),
    )
    conn.execute(
        "UPDATE needfix SET reopen_generation = reopen_generation + ("
        "    SELECT COUNT(*) FROM needfix_events e "
        "    WHERE e.needfix_id = needfix.id AND e.event = ?"
        ") WHERE reopen_generation > 0 AND ("
        "    SELECT COUNT(*) FROM needfix_events e "
        "    WHERE e.needfix_id = needfix.id AND e.event = ?"
        ") > 0 AND reopen_generation + ("
        "    SELECT COUNT(*) FROM needfix_events e "
        "    WHERE e.needfix_id = needfix.id AND e.event = ?"
        ") = ("
        "    SELECT COUNT(*) FROM needfix_events e "
        f"    WHERE e.needfix_id = needfix.id AND e.event IN ({_REOPEN_EVENT_MARKS})"
        ")",
        (
            REOPEN_EVENT_ORPHAN_RETURN,
            REOPEN_EVENT_ORPHAN_RETURN,
            REOPEN_EVENT_ORPHAN_RETURN,
            *REOPEN_EVENT_ALIASES,
        ),
    )


def _migrate_needfix_schema(conn: sqlite3.Connection) -> None:
    """Additive fail-closed migration adding the ``reopen_generation`` column.

    Reads the live schema via PRAGMA, ALTERs only when the column is absent,
    re-reads PRAGMA after the ALTER to confirm it landed, treats only a real
    concurrent winner (the column appears after a duplicate-column error) as
    benign, and re-raises any unrelated ``OperationalError``.
    """
    for column, declaration in (
        ("reopen_generation", "INTEGER NOT NULL DEFAULT 0"),
        ("conversion_claim_id", "TEXT"),
        ("caused_by_json", "TEXT"),
        ("attribution_json", "TEXT"),
        # NF-2026-02496: the infra_blocked signature class this fix clears.
        ("fixes_signature", "TEXT"),
    ):
        if _column_exists(conn, "needfix", column):
            continue
        try:
            conn.execute(f"ALTER TABLE needfix ADD COLUMN {column} {declaration}")
        except sqlite3.OperationalError:
            if not _column_exists(conn, "needfix", column):
                raise
        if not _column_exists(conn, "needfix", column):
            raise NeedFixError(
                f"needfix schema migration failed: {column} column missing after ALTER"
            )
    _backfill_legacy_reopen_generation(conn)
    # Give an unambiguous legacy in-flight claim an exact durable event identity.
    # Ambiguous/missing provenance remains NULL and recovery therefore fails closed.
    conn.execute(
        "UPDATE needfix SET conversion_claim_id = ("
        " SELECT 'legacy-event-' || e.seq FROM needfix_events e"
        " WHERE e.needfix_id = needfix.id"
        " AND e.event IN ('conversion_claimed', 'existing_task_link_claimed')"
        " AND NOT EXISTS (SELECT 1 FROM needfix_events later"
        "   WHERE later.needfix_id = e.needfix_id AND later.seq > e.seq"
        "   AND later.event IN ('conversion_compensated', 'conversion_committed',"
        "     'conversion_claim_recovered'))"
        ") WHERE status = 'converting' AND conversion_claim_id IS NULL"
        " AND 1 = (SELECT COUNT(*) FROM needfix_events candidate"
        "   WHERE candidate.needfix_id = needfix.id"
        "   AND candidate.event IN ('conversion_claimed', 'existing_task_link_claimed')"
        "   AND NOT EXISTS (SELECT 1 FROM needfix_events later"
        "     WHERE later.needfix_id = candidate.needfix_id"
        "     AND later.seq > candidate.seq"
        "     AND later.event IN ('conversion_compensated', 'conversion_committed',"
        "       'conversion_claim_recovered')))"
    )


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the base schema and run the additive reopen_generation migration."""
    conn.executescript(_SCHEMA_SQL)
    _migrate_needfix_schema(conn)


def _ensure_meta_table(conn: sqlite3.Connection) -> None:
    """Create ``needfix_meta`` lazily: a DB initialized before the table
    existed only gains it through ``_ensure_schema`` on the next insert."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS needfix_meta "
        "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )


def _get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    _ensure_meta_table(conn)
    row = conn.execute(
        "SELECT value FROM needfix_meta WHERE key = ?", (key,)
    ).fetchone()
    return row["value"] if row is not None else None


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    _ensure_meta_table(conn)
    conn.execute(
        "INSERT INTO needfix_meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _validate_reopen_generation_value(stored: Any, needfix_id: str) -> int:
    """Fail closed unless the stored generation is a non-negative integer."""
    if isinstance(stored, bool) or not isinstance(stored, int) or stored < 0:
        raise NeedFixError(
            f"needfix {needfix_id} has invalid reopen_generation {stored!r} "
            "(must be a non-negative integer)"
        )
    return stored


def _orphan_return_event_count(conn: sqlite3.Connection, needfix_id: str) -> int:
    """Count orphan-return events newly admitted to the reopen vocabulary."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM needfix_events "
        "WHERE needfix_id = ? AND event = ?",
        (needfix_id, REOPEN_EVENT_ORPHAN_RETURN),
    ).fetchone()
    return int(row["n"])


def _authoritative_reopen_generation(conn: sqlite3.Connection, needfix_id: str) -> int:
    """Return the authoritative reopen generation, failing closed on divergence.

    A legacy stored value of 0 derives solely from the exact durable reopen
    event count. A nonzero stored value must equal that count, or differ from
    it by exactly the newly counted orphan-return events. Any other divergence
    fails closed before any claim or mutation.
    """
    row = conn.execute(
        "SELECT reopen_generation FROM needfix WHERE id = ?", (needfix_id,)
    ).fetchone()
    if row is None:
        raise NeedFixNotFoundError(needfix_id)
    stored = _validate_reopen_generation_value(row["reopen_generation"], needfix_id)
    events = _durable_reopen_count(conn, needfix_id)
    if stored == 0:
        return events
    if stored == events:
        return stored
    orphan_returns = _orphan_return_event_count(conn, needfix_id)
    if orphan_returns and stored + orphan_returns == events:
        return events
    raise NeedFixConflictError(
        f"needfix {needfix_id} reopen_generation {stored} diverges from "
        f"{events} durable {REOPEN_EVENT} events"
    )


def successor_task_id(needfix_id: str, generation: int) -> str:
    """Deterministic, collision-free conversion task_id for one generation.

    Generation 0 preserves the canonical ``needfix-{NF-ID}``; each verified
    reopen appends a monotonic ``-rN`` suffix so an archived predecessor
    task_id is never reused.
    """
    generation = _validate_reopen_generation_value(generation, needfix_id)
    if generation == 0:
        return f"needfix-{needfix_id}"
    return f"needfix-{needfix_id}-r{generation}"


# Upper bound on successor ids convert_needfix probes past existing terminal cards.
_MAX_SUCCESSOR_ID_PROBES = 64


def _is_terminal_id_collision(result: Any, card: Mapping[str, Any], minted_id: str) -> bool:
    """True when create_task refused the store-minted id an existing terminal card holds.

    NF-2026-01727: a builder-supplied custom id is never re-minted.
    """
    return (
        isinstance(result, Mapping)
        and result.get("ok") is False
        and result.get("receipt_state") == "existing_terminal"
        and result.get("task_id") == card.get("task_id")
        and card.get("task_id") == minted_id
    )


def initialize_repository(repo_root: str | Path) -> dict[str, Any]:
    """Idempotently ensure the NeedFix store exists for ``repo_root``.

    Safe to call against a fresh repository or an already-initialized one;
    preserves any existing rows/authority. Never touches canonical task
    store files.
    """

    conn = _connect(repo_root)
    try:
        _ensure_schema(conn)
        row = conn.execute("SELECT COUNT(*) AS n FROM needfix").fetchone()
        return {
            "schema_id": SCHEMA_ID,
            "initialized": True,
            "db_path": str(_db_path(repo_root)),
            "existing_count": int(row["n"]),
        }
    finally:
        conn.close()


def _dedupe_key(title: str, description: str, scope: str | None) -> str:
    payload = json.dumps(
        {"title": title.strip(), "description": description.strip(), "scope": scope or ""},
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _validate_payload(
    title: str,
    description: str,
    evidence: Any,
    kind: str = "other",
    severity: str = "medium",
    tags: Sequence[str] | None = None,
    scope_files: Sequence[str] | None = None,
    scope_symbols: Sequence[str] | None = None,
    readiness_score: int = 0,
) -> None:
    if not title or not isinstance(title, str):
        raise NeedFixValidationError("title is required")
    if not description or not isinstance(description, str):
        raise NeedFixValidationError("description is required")
    if len(description.encode("utf-8")) > MAX_DESCRIPTION_BYTES:
        raise NeedFixValidationError("description exceeds bounded size")
    evidence_bytes = len(json.dumps(evidence or {}).encode("utf-8"))
    if evidence_bytes > MAX_EVIDENCE_BYTES:
        raise NeedFixValidationError("evidence payload exceeds bounded size")
    if kind not in KINDS:
        raise NeedFixValidationError(f"invalid kind: {kind!r}; valid: {KINDS}")
    if severity not in SEVERITIES:
        raise NeedFixValidationError(f"invalid severity: {severity!r}; valid: {SEVERITIES}")
    if readiness_score < 0 or readiness_score > 100:
        raise NeedFixValidationError("readiness_score must be 0-100")


def validate_caused_by(
    caused_by: Mapping[str, Any],
    *,
    repository_id: str,
    verify_accepted_outcome: Callable[[Mapping[str, Any]], Mapping[str, Any] | None],
) -> dict[str, Any]:
    """Validate one exact accepted-outcome identity, failing closed.

    The verifier is the canonical task/review authority. Its answer must repeat
    every identity field and explicitly name an accepted outcome; a truthy
    boolean or a task/title similarity is intentionally insufficient.
    """

    if not isinstance(caused_by, Mapping):
        raise NeedFixValidationError("caused_by must be an object")
    fields = (
        "schema_id", "repository_id", "task_id", "request_id",
        "accepted_outcome_receipt",
    )
    extra = set(caused_by) - set(fields)
    if extra:
        raise NeedFixValidationError(f"caused_by has unsupported fields: {sorted(extra)}")
    identity: dict[str, Any] = {
        field: str(caused_by.get(field) or "").strip()
        for field in fields[:-1]
    }
    receipt = caused_by.get("accepted_outcome_receipt")
    identity["accepted_outcome_receipt"] = dict(receipt) if isinstance(receipt, Mapping) else None
    if identity["schema_id"] != CAUSED_BY_SCHEMA_ID:
        raise NeedFixValidationError("caused_by has an invalid schema_id")
    if not all(identity[field] for field in fields):
        raise NeedFixValidationError("caused_by identity fields are required")
    if identity["repository_id"] != str(repository_id or "").strip():
        raise NeedFixValidationError("caused_by repository_id does not match this repository")
    if not accepted_outcome_receipt_is_well_formed(
        identity["accepted_outcome_receipt"],
        task_id=identity["task_id"],
        request_id=identity["request_id"],
    ):
        raise NeedFixValidationError("caused_by accepted_outcome_receipt is malformed")
    try:
        verified = verify_accepted_outcome(identity)
    except Exception as exc:
        raise NeedFixValidationError("caused_by accepted outcome is unverifiable") from exc
    if not isinstance(verified, Mapping) or verified.get("outcome") != "accepted":
        raise NeedFixValidationError("caused_by does not identify an accepted outcome")
    for field in fields:
        if verified.get(field) != identity[field]:
            raise NeedFixValidationError(f"caused_by verified {field} does not match")
    return identity


ATTRIBUTION_SCHEMA_ID = "aiworkhub.needfix_attribution.v1"
ATTRIBUTION_STATES = frozenset({"non_card_change"})
ATTRIBUTION_METHODS = frozenset({"szz_blame_v1"})


def validate_attribution_json(attribution: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one verified-negative attribution disposition, failing closed."""

    if not isinstance(attribution, Mapping):
        raise NeedFixValidationError("attribution_json must be an object")
    fields = ("schema_id", "state", "method", "fix_commit", "introducing_commits", "evidence")
    extra = set(attribution) - set(fields)
    if extra:
        raise NeedFixValidationError(f"attribution_json has unsupported fields: {sorted(extra)}")
    if attribution.get("schema_id") != ATTRIBUTION_SCHEMA_ID:
        raise NeedFixValidationError("attribution_json has an invalid schema_id")
    state = attribution.get("state")
    if state not in ATTRIBUTION_STATES:
        raise NeedFixValidationError(f"attribution_json has an invalid state: {state!r}")
    method = attribution.get("method")
    if method not in ATTRIBUTION_METHODS:
        raise NeedFixValidationError(f"attribution_json has an invalid method: {method!r}")
    fix_commit = attribution.get("fix_commit")
    if not isinstance(fix_commit, str) or not re.fullmatch(r"[0-9a-f]{40}", fix_commit):
        raise NeedFixValidationError("attribution_json fix_commit must be a 40-hex commit sha")
    introducing = attribution.get("introducing_commits")
    if (
        not isinstance(introducing, list)
        or not introducing
        or any(not isinstance(c, str) or not re.fullmatch(r"[0-9a-f]{40}", c) for c in introducing)
    ):
        raise NeedFixValidationError(
            "attribution_json introducing_commits must be a non-empty list of commit shas"
        )
    evidence = attribution.get("evidence")
    if not isinstance(evidence, Mapping):
        raise NeedFixValidationError("attribution_json evidence must be an object")
    return {
        "schema_id": ATTRIBUTION_SCHEMA_ID,
        "state": attribution["state"],
        "method": attribution["method"],
        "fix_commit": fix_commit,
        "introducing_commits": list(introducing),
        "evidence": dict(evidence),
    }


def _refuse_private_names(refusal: str | None) -> None:
    """Refuse a write naming a hosted project in the tracked store (NF-2026-02512).

    ``private_names`` owns the rule and its message, which names table and column only.
    """
    if refusal is not None:
        raise NeedFixValidationError(refusal)


def _record_event(
    conn: sqlite3.Connection,
    needfix_id: str,
    event: str,
    detail: Mapping[str, Any] | None = None,
) -> int:
    _refuse_private_names(
        private_names.connection_refusal(conn, "needfix_events", {"detail_json": detail})
    )
    cursor = conn.execute(
        "INSERT INTO needfix_events (needfix_id, event, detail_json, created_at) VALUES (?, ?, ?, ?)",
        (needfix_id, event, json.dumps(detail or {}), _utcnow_iso()),
    )
    if cursor.lastrowid is None:
        raise NeedFixError("needfix event insert returned no durable identity")
    return int(cursor.lastrowid)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "dedupe_key": row["dedupe_key"],
        "title": row["title"],
        "description": row["description"],
        "kind": row["kind"],
        "severity": row["severity"],
        "tags": json.loads(row["tags_json"]),
        "scope": row["scope"],
        "scope_files": json.loads(row["scope_files_json"]),
        "scope_symbols": json.loads(row["scope_symbols_json"]),
        "provenance": json.loads(row["provenance_json"]),
        "evidence": json.loads(row["evidence_json"]),
        "evidence_refs": json.loads(row["evidence_refs_json"]),
        "readiness_score": row["readiness_score"],
        "status": row["status"],
        "duplicate_parent_id": row["duplicate_parent_id"],
        "converted_task_id": row["converted_task_id"],
        "conversion_claim_id": row["conversion_claim_id"],
        "caused_by": (
            json.loads(row["caused_by_json"])
            if "caused_by_json" in row.keys() and row["caused_by_json"]
            else None
        ),
        "attribution_json": (
            json.loads(row["attribution_json"])
            if "attribution_json" in row.keys() and row["attribution_json"]
            else None
        ),
        "fixes_signature": (
            str(row["fixes_signature"] or "")
            if "fixes_signature" in row.keys()
            else ""
        ),
        "reopen_generation": row["reopen_generation"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "task_planned_at": row["task_planned_at"],
        "resolved_at": row["resolved_at"],
        "archived_at": row["archived_at"],
    }


def _safe_get_task(
    get_task_fn: Callable[[str], Mapping[str, Any] | None], task_id: str
) -> Mapping[str, Any] | None:
    try:
        return get_task_fn(task_id)
    except Exception:
        # A dangling or transient lookup failure must never strand a live
        # problem; callers treat None as "no longer exists" -> ACTIVE.
        return None


def _row_tags(needfix_row: Mapping[str, Any]) -> list[Any]:
    """Read a NeedFix row's tags, tolerating any non-list shape as untagged.

    ``needfix_row["tags"]`` is normally already the JSON-decoded list
    ``_row_to_dict`` produces, but this also runs against hand-built rows in
    tests and other callers, so a raw JSON string is parsed the same way
    other tag reads do, and anything malformed or absent is untagged rather
    than raising.
    """
    raw = needfix_row.get("tags")
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _has_foreign_origin_tag(needfix_row: Mapping[str, Any]) -> bool:
    return FOREIGN_ORIGIN_CARD_TAG in _row_tags(needfix_row)


def _lookup_linked_task(
    get_task_fn: Callable[[str], Mapping[str, Any] | None], task_id: str
) -> tuple[Mapping[str, Any] | None, bool]:
    """Look up a linked card, also reporting whether the lookup itself raised.

    A clean ``None`` (the store confirms no such id) and a raising lookup (a
    transient failure telling us nothing) both mean "no card object", but
    only the confirmed-absent case may combine with
    ``FOREIGN_ORIGIN_CARD_TAG`` to hide the record: a merely failing lookup
    must always fail safe to ACTIVE, tagged or not.
    """
    try:
        return get_task_fn(task_id), False
    except Exception:
        return None, True


def _superseded_by(task: Mapping[str, Any] | None) -> str:
    if not isinstance(task, Mapping):
        return ""
    return str(task.get("superseded_by") or "").strip()


def _card_accepted(card: Mapping[str, Any] | None) -> bool:
    return task_plan.card_status_evidence(card) == "accepted"


def _successor_landed(
    get_task_fn: Callable[[str], Mapping[str, Any] | None],
    canonical_status_fn: Callable[[Mapping[str, Any]], str],
    successor_id: str,
) -> bool:
    if not successor_id:
        return False
    successor = _safe_get_task(get_task_fn, successor_id)
    if successor is None:
        return False
    try:
        status = canonical_status_fn(successor)
    except Exception:
        return False
    if status not in CLOSED_CARD_STATUSES:
        return False
    return status != "archived" or _card_accepted(successor)


def _derive_active_state_and_card(
    needfix_row: Mapping[str, Any],
    get_task_fn: Callable[[str], Mapping[str, Any] | None],
    canonical_status_fn: Callable[[Mapping[str, Any]], str],
    card_out: dict[str, Any],
) -> dict[str, Any]:
    """:func:`derive_active_state`, also filling ``card_out`` with the live card.

    ``card_out`` receives ``id`` and canonical ``status`` (None when the status
    read failed) only when the linked card was looked up and exists, so callers
    expose the card without a second lookup. The returned derivation is
    exactly ``derive_active_state``'s.
    """
    needfix_status = str(needfix_row.get("status") or "").strip()

    # OUTER layer: a terminal NeedFix is a decided non-problem -- never active,
    # regardless of any card, and we do NOT look the card up.
    if needfix_status in NEEDFIX_TERMINAL_STATUSES:
        return {
            "state": "closed",
            "active": False,
            "reason": f"needfix own status {needfix_status!r} is terminal",
        }
    # A non-empty status that is neither terminal nor explicitly card-derived
    # must fail closed OFF the active list -- a status nobody thought about is
    # never silently treated as ACTIVE.
    if needfix_status and needfix_status not in NEEDFIX_CARD_DERIVED_STATUSES:
        return {
            "state": "unknown",
            "active": False,
            "reason": (
                f"needfix own status {needfix_status!r} is not a recognised "
                "lifecycle status; failing closed off the active list"
            ),
        }

    # INNER layer: for a non-terminal record the linked card's status decides.
    converted_task_id = str(needfix_row.get("converted_task_id") or "").strip()
    if not converted_task_id:
        return {"state": "active", "active": True, "reason": None}

    task, lookup_raised = _lookup_linked_task(get_task_fn, converted_task_id)
    if task is None:
        if not lookup_raised and _has_foreign_origin_tag(needfix_row):
            return {
                "state": "foreign_card_unverified",
                "active": False,
                "reason": (
                    f"linked task {converted_task_id!r} is absent and this "
                    f"record is tagged {FOREIGN_ORIGIN_CARD_TAG!r}; only a "
                    "manager can verify a foreign-origin card"
                ),
            }
        return {
            "state": "active",
            "active": True,
            "reason": f"linked task {converted_task_id!r} no longer exists",
        }

    try:
        card_status = canonical_status_fn(task)
    except Exception:
        card_status = ""
    card_out["id"] = converted_task_id
    card_out["status"] = card_status or None

    if card_status in STALLED_CARD_STATUSES:
        return {
            "state": "stalled",
            "active": True,
            "reason": f"task {converted_task_id!r} is blocked; no worker owns this problem",
        }
    if card_status in OWNED_CARD_STATUSES:
        return {
            "state": "owned",
            "active": False,
            "reason": f"owned by {card_status} task {converted_task_id!r}",
        }
    # ``archived`` is reported first for every archived card whatever it ended
    # as, so on its own it proves nothing: only accepted evidence or a landed
    # successor makes it a fix.
    if card_status == "archived" and not _card_accepted(task):
        successor_id = _superseded_by(task)
        if _successor_landed(get_task_fn, canonical_status_fn, successor_id):
            return {
                "state": "closed",
                "active": False,
                "reason": (
                    f"task {converted_task_id!r} was archived; successor "
                    f"{successor_id!r} landed the fix"
                ),
            }
        return {
            "state": "reopened",
            "active": True,
            "reason": (
                f"task {converted_task_id!r} was archived without being "
                "accepted; the problem is live again"
            ),
        }
    if card_status in CLOSED_CARD_STATUSES:
        return {
            "state": "closed",
            "active": False,
            "reason": f"fixed by {card_status} task {converted_task_id!r}",
        }
    if card_status in REOPEN_CARD_STATUSES:
        successor_id = _superseded_by(task)
        if _successor_landed(get_task_fn, canonical_status_fn, successor_id):
            return {
                "state": "closed",
                "active": False,
                "reason": (
                    f"task {converted_task_id!r} was {card_status}; successor "
                    f"{successor_id!r} landed the fix"
                ),
            }
        return {
            "state": "reopened",
            "active": True,
            "reason": (
                f"task {converted_task_id!r} was {card_status} without a "
                "landed successor; the problem is live again"
            ),
        }
    return {
        "state": "active",
        "active": True,
        "reason": (
            f"task {converted_task_id!r} has unrecognised canonical status "
            f"{card_status!r}; failing safe to active"
        ),
    }


def derive_active_state(
    needfix_row: Mapping[str, Any],
    get_task_fn: Callable[[str], Mapping[str, Any] | None],
    canonical_status_fn: Callable[[Mapping[str, Any]], str],
) -> dict[str, Any]:
    """Derive a NeedFix's ACTIVE state at read time from its linked task card.

    Returns ``{"state": str, "active": bool, "reason": str | None}`` where
    ``state`` is one of ``active``, ``owned``, ``stalled``, ``closed``,
    ``reopened``, ``unknown`` or ``foreign_card_unverified``. See
    ``ACTIVE_STATE_DEFINITION``
    for the exact rule.

    The derivation has two layers, and the NeedFix's OWN status is the OUTER
    one: a record that is itself terminal (rejected/duplicate/resolved/
    archived) is never active, whatever any linked card says, and the card
    lookup does not run for it. Only for a record that is not itself terminal do
    the linked card's status buckets decide.
    """
    return _derive_active_state_and_card(needfix_row, get_task_fn, canonical_status_fn, {})


def derive_work_state(needfix_row: Mapping[str, Any], derived: Mapping[str, Any]) -> str:
    """Project one row's derived ACTIVE state onto exactly one work state.

    Pure: reads only ``derived["state"]`` (a :func:`derive_active_state`
    result) and, for a derived-active row, the row's own ``status``; it never
    looks a card up. ``WORK_STATE_DEFINITION`` states the rule. A derived
    state it does not know raises ``NeedFixValidationError`` rather than
    being guessed into a work state.
    """
    state = str(derived.get("state") or "")
    if state == "active":
        own_status = str(needfix_row.get("status") or "").strip()
        if own_status == "deferred":
            return "deferred"
        return "untriaged" if own_status == "captured" else "decided_no_card"
    work_state = _WORK_STATE_BY_DERIVED_STATE.get(state)
    if work_state is None:
        raise NeedFixValidationError(
            f"derived state {state!r} has no work state; known: {list(ACTIVE_STATES)!r}"
        )
    return work_state


def _apply_derived(record: dict[str, Any], derived: Mapping[str, Any]) -> dict[str, Any]:
    record["derived_state"] = derived["state"]
    record["active"] = derived["active"]
    record["active_reason"] = derived["reason"]
    if "work_state" in derived:
        record["work_state"] = derived["work_state"]
        record["linked_card_id"] = derived["linked_card_id"]
        record["linked_card_status"] = derived["linked_card_status"]
    return record


def _derive_projection(
    record: Mapping[str, Any],
    get_task_fn: Callable[[str], Mapping[str, Any] | None],
    canonical_status_fn: Callable[[Mapping[str, Any]], str],
) -> dict[str, Any]:
    """``derive_active_state`` plus its work state and live linked card.

    All from the ONE derivation: the card id/status are the ones that
    derivation already looked up, so this adds no lookup. ``linked_card_*``
    is None when no card was looked up (terminal own status, unlinked) or the
    linked card no longer exists.
    """
    card: dict[str, Any] = {}
    derived = _derive_active_state_and_card(record, get_task_fn, canonical_status_fn, card)
    derived["work_state"] = derive_work_state(record, derived)
    derived["linked_card_id"] = card.get("id")
    derived["linked_card_status"] = card.get("status")
    derived["needfix_status"] = record.get("status")
    return derived


def _decorate_derived(
    record: dict[str, Any],
    get_task_fn: Callable[[str], Mapping[str, Any] | None],
    canonical_status_fn: Callable[[Mapping[str, Any]], str],
) -> dict[str, Any]:
    return _apply_derived(
        record, _derive_projection(record, get_task_fn, canonical_status_fn)
    )


# NF-2026-02112: the only NeedFix columns ``derive_active_state`` reads (its own
# ``status``, the linked ``converted_task_id`` and the foreign-origin ``tags``).
# The active scan reads just these; description/evidence bodies (up to 500 KB
# each) are read only for the rows of the returned page.
_ACTIVE_DERIVATION_COLUMNS_SQL = "id, status, converted_task_id, tags_json"


def _active_derivation_record(row: sqlite3.Row) -> dict[str, Any]:
    """The narrow record ``derive_active_state`` reads, decoded as ``_row_to_dict``."""
    return {
        "id": row["id"],
        "status": row["status"],
        "converted_task_id": row["converted_task_id"],
        "tags": json.loads(row["tags_json"]),
    }


@contextmanager
def _read_snapshot(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """One read transaction, so the active scan and its page rows agree."""
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")


def _active_derivations(
    conn: sqlite3.Connection,
    where: str,
    params: Sequence[Any],
    get_task_fn: Callable[[str], Mapping[str, Any] | None],
    canonical_status_fn: Callable[[Mapping[str, Any]], str],
    *,
    order_sql: str = "",
    stop_after: int | None = None,
    active_only: bool = True,
    work_state: str | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """``(id, projection)`` of each kept row, in ``order_sql`` order.

    One pass over the narrow derivation columns. A row is kept when it is
    ACTIVE (any row with ``active_only=False``) and, given ``work_state``,
    projects onto exactly that work state; ``stop_after`` ends the scan once
    that many rows are kept. The projection is ``_derive_projection``'s.
    """
    kept: list[tuple[str, dict[str, Any]]] = []
    cursor = conn.execute(
        f"SELECT {_ACTIVE_DERIVATION_COLUMNS_SQL} FROM needfix {where}{order_sql}",
        params,
    )
    for row in cursor:
        if stop_after is not None and len(kept) >= stop_after:
            break
        record = _active_derivation_record(row)
        derived = _derive_projection(record, get_task_fn, canonical_status_fn)
        if active_only and not derived["active"]:
            continue
        if work_state is not None and derived["work_state"] != work_state:
            continue
        kept.append((record["id"], derived))
    return kept


def _decorated_page(
    conn: sqlite3.Connection, page: Sequence[tuple[str, Mapping[str, Any]]]
) -> list[dict[str, Any]]:
    """Full rows for exactly ``page`` (at most ``MAX_LIST_LIMIT`` ids), in order."""
    if not page:
        return []
    ids = [needfix_id for needfix_id, _derived in page]
    placeholders = ", ".join("?" for _ in ids)
    full = {
        row["id"]: row
        for row in conn.execute(
            f"SELECT * FROM needfix WHERE id IN ({placeholders})", ids
        )
    }
    items: list[dict[str, Any]] = []
    for needfix_id, derived in page:
        row = full.get(needfix_id)
        if row is None:
            raise NeedFixError(
                f"needfix {needfix_id} vanished inside one read snapshot"
            )
        items.append(_apply_derived(_row_to_dict(row), derived))
    return items


def _check_duplicate_cycle(
    conn: sqlite3.Connection, needfix_id: str, proposed_parent_id: str
) -> None:
    """Fail closed if ``proposed_parent_id`` (transitively) points to ``needfix_id``."""
    if proposed_parent_id == needfix_id:
        raise NeedFixValidationError("cannot mark a needfix as a duplicate of itself")
    visited: set[str] = set()
    current = proposed_parent_id
    while current:
        if current in visited:
            raise NeedFixValidationError(
                f"duplicate-parent cycle detected involving {current}"
            )
        if current == needfix_id:
            raise NeedFixValidationError(
                f"duplicate-parent cycle: {proposed_parent_id} transitively points to {needfix_id}"
            )
        visited.add(current)
        row = conn.execute(
            "SELECT duplicate_parent_id FROM needfix WHERE id = ?", (current,)
        ).fetchone()
        current = row["duplicate_parent_id"] if (row and row["duplicate_parent_id"]) else ""


#: Statuses from which :func:`resolve_verified_needfix` may resolve directly.
RESOLVE_VERIFIED_FROM_STATUSES: tuple[str, ...] = (
    "captured",
    "triaged",
    "accepted",
    "task_planned",
    "deferred",
)

#: The two supported routes to ``resolved`` for a fix that has no task.
#: Appended to every refused transition to ``resolved`` (NF-2026-01964): the
#: bare allowed_next_transitions list never mentioned them, so managers who
#: fixed a NeedFix with a plain commit archived it instead of resolving it.
RESOLVE_ROUTES_HINT = (
    "resolve_routes: action=resolve_verified (current_status captured, "
    "triaged, accepted, task_planned or deferred, readiness_score=100, non-empty evidence and evidence_refs "
    "set via needfix_update; every 'commit:<sha>' ref must be an ancestor of "
    "HEAD) or a git commit trailer 'Resolves: NF-YYYY-NNNNN' on a "
    "HEAD-reachable commit"
)

_COMMIT_REF_RE = re.compile(r"^commit:([0-9a-fA-F]{7,64})$")
_GIT_ANCESTOR_TIMEOUT_SECONDS = 30


def _validate_transition(current_status: str, target_status: str) -> None:
    """Lifecycle guard: fail closed on invalid transitions.

    Raises with a bounded, canonical payload: the rejected target value,
    the current status, the exact allowed next transitions from the
    current status, and the full canonical status list -- so every
    invalid-transition surface (store/dashboard/server) shares one source
    of truth instead of drifting duplicate messages. A refused move to
    ``resolved`` additionally names :data:`RESOLVE_ROUTES_HINT` after those
    fields, which stay byte-compatible at the front of the message.
    """
    if current_status == target_status:
        return  # idempotent no-op
    allowed = VALID_TRANSITIONS.get(current_status, ())
    if target_status not in allowed:
        message = (
            f"invalid transition: rejected={target_status!r} "
            f"current_status={current_status!r} "
            f"allowed_next_transitions={list(allowed)!r} "
            f"allowed_statuses={list(STATUSES)!r}"
        )
        if target_status == "resolved":
            message = f"{message} {RESOLVE_ROUTES_HINT}"
        raise NeedFixConflictError(message)


def _unreachable_commit_refs(repo_root: str | Path, evidence_refs: Sequence[str]) -> list[str]:
    """Return every ``commit:<hex sha>`` ref sha that is not an ancestor of HEAD.

    Runs ``git merge-base --is-ancestor <sha> HEAD`` with argv (no shell) and
    ``repo_root`` as cwd. Fails closed: an unknown sha, a non-ancestor, a git
    error, a missing git binary or a timeout all count as unreachable.
    """
    root = str(Path(repo_root))
    unreachable: list[str] = []
    for ref in evidence_refs:
        match = _COMMIT_REF_RE.match(str(ref).strip())
        if match is None:
            continue
        sha = match.group(1)
        # One owner of the ancestry probe: commit_reachable_from_head.
        if not commit_reachable_from_head(root, sha):
            unreachable.append(sha)
    return unreachable


# ``commit:<sha>`` is the manager-verified ref (``_COMMIT_REF_RE``);
# ``git:<sha>`` is what ``resolve_from_commit_trailer`` appends.
_GIT_REF_RE = re.compile(r"^git:([0-9a-fA-F]{7,64})$")
MAX_FIX_COMMITS = 16


def fix_commit_shas(evidence_refs: Sequence[Any]) -> list[str]:
    """Every fix commit sha a NeedFix names (``commit:``/``git:`` refs), bounded."""

    shas: list[str] = []
    for ref in list(evidence_refs or [])[:500]:
        text = str(ref).strip()
        match = _COMMIT_REF_RE.match(text) or _GIT_REF_RE.match(text)
        if match is not None and match.group(1) not in shas:
            shas.append(match.group(1))
        if len(shas) >= MAX_FIX_COMMITS:
            break
    return shas


def commit_reachable_from_head(repo_root: str | Path, sha: str, *, tip: str = "HEAD") -> bool:
    """True only on a POSITIVE proof that ``sha`` is an ancestor of ``tip`` (HEAD).

    ``sha`` must be a hex sha (``_COMMIT_REF_RE``; anything else -- ``HEAD``,
    a ref name, an option-shaped string -- is never handed to git), and
    ``git merge-base --is-ancestor <sha> <tip>`` must exit 0.  Exit 1 (not an
    ancestor), any other exit (unknown sha, not a repository), a missing git
    binary, a timeout or any other error is False: an absent proof is never
    "contained".  ``tip`` is ``HEAD`` or another hex sha (NF-2026-02496: the
    commit a running process serves); anything else is False.
    """

    text = str(sha or "").strip()
    match = _COMMIT_REF_RE.match(f"commit:{text}")
    if match is None:
        return False
    tip_text = str(tip or "").strip()
    tip_match = None if tip_text == "HEAD" else _COMMIT_REF_RE.match(f"commit:{tip_text}")
    if tip_text != "HEAD" and tip_match is None:
        return False
    tip_ref = "HEAD" if tip_match is None else f"{tip_match.group(1)}^{{commit}}"
    root = str(Path(repo_root))
    try:
        result = subprocess.run(
            ["git", "-C", root, "merge-base", "--is-ancestor", f"{match.group(1)}^{{commit}}", tip_ref],
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_GIT_ANCESTOR_TIMEOUT_SECONDS,
            check=False,
        )
    except Exception:  # noqa: BLE001 -- no proof, so not reachable
        return False
    return result.returncode == 0


def list_fix_signature_rows(repo_root: str | Path, *, limit: int = 200) -> list[dict[str, Any]]:
    """Resolved NeedFix rows naming a ``fixes_signature`` (NF-2026-02496), newest first.

    A store that predates the column has none, which is an empty list, not an
    error: no NeedFix can have named a signature there.
    """

    bounded = max(1, min(int(limit), 1000))
    conn = _connect(repo_root)
    try:
        if not _column_exists(conn, "needfix", "fixes_signature"):
            return []
        rows = conn.execute(
            "SELECT * FROM needfix WHERE status = 'resolved' "
            "AND fixes_signature IS NOT NULL AND fixes_signature != '' "
            "ORDER BY resolved_at DESC LIMIT ?",
            (bounded,),
        ).fetchall()
        return [_row_to_dict(row) for row in rows]
    finally:
        conn.close()


def _insert(
    repo_root: str | Path,
    *,
    title: str,
    description: str,
    scope: str | None,
    provenance: Mapping[str, Any],
    evidence: Mapping[str, Any] | None,
    status: str,
    kind: str = "other",
    severity: str = "medium",
    tags: Sequence[str] | None = None,
    scope_files: Sequence[str] | None = None,
    scope_symbols: Sequence[str] | None = None,
    evidence_refs: Sequence[str] | None = None,
    readiness_score: int = 0,
    caused_by: Mapping[str, Any] | None = None,
    repository_id: str = "",
    verify_accepted_outcome: Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
    reopen_resolved: bool = False,
) -> dict[str, Any]:
    _validate_payload(
        title,
        description,
        evidence,
        kind=kind,
        severity=severity,
        tags=tags,
        scope_files=scope_files,
        scope_symbols=scope_symbols,
        readiness_score=readiness_score,
    )
    verified_cause: dict[str, Any] | None = None
    if caused_by is not None:
        if verify_accepted_outcome is None:
            raise NeedFixValidationError("caused_by requires canonical accepted-outcome verification")
        verified_cause = validate_caused_by(
            caused_by,
            repository_id=repository_id,
            verify_accepted_outcome=verify_accepted_outcome,
        )
    # Refused before the store is opened: a refused capture writes no row and no event.
    _refuse_private_names(private_names.refusal(repo_root, "needfix", {
        "title": title,
        "description": description,
        "scope": scope,
        "tags_json": list(tags or []),
        "scope_files_json": list(scope_files or []),
        "scope_symbols_json": list(scope_symbols or []),
        "provenance_json": dict(provenance or {}),
        "evidence_json": dict(evidence or {}),
        "evidence_refs_json": list(evidence_refs or []),
    }))
    dedupe_key = _dedupe_key(title, description, scope)
    conn = _connect(repo_root)
    try:
        _ensure_schema(conn)
        # The dedupe read and the one write it decides commit together, so two
        # callers filing one key at once cannot both miss the match and insert.
        conn.execute("BEGIN IMMEDIATE")
        try:
            # UNIQUE(dedupe_key, status) keeps one row per status, so a key can
            # still hold a few: a live row wins over a closed twin, and a
            # resolved row is chosen only when it is the key's sole match.
            matches = conn.execute(
                "SELECT * FROM needfix WHERE dedupe_key = ? AND status != 'archived' "
                "ORDER BY created_at, id",
                (dedupe_key,),
            ).fetchall()
            existing = min(
                matches,
                key=lambda match: (
                    match["status"] in NEEDFIX_TERMINAL_STATUSES, match["status"] == "resolved"
                ),
                default=None,
            )
            if existing is not None:
                existing_cause = (
                    json.loads(existing["caused_by_json"])
                    if existing["caused_by_json"] else None
                )
                if verified_cause is not None and existing_cause != verified_cause:
                    raise NeedFixConflictError(
                        "dedupe match has a different caused_by identity; "
                        "refusing to rewrite causality"
                    )
                needfix_id = existing["id"]
                if reopen_resolved and existing["status"] == "resolved":
                    _reopen_recurred(conn, existing, evidence)
                else:
                    _record_event(conn, needfix_id, "dedupe_hit", {"dedupe_key": dedupe_key})
            else:
                needfix_id = _generate_nf_id(conn, repo_root)
                now = _utcnow_iso()
                cur = conn.execute(
                    """INSERT INTO needfix
                    (id, dedupe_key, title, description, kind, severity,
                     tags_json, scope, scope_files_json, scope_symbols_json,
                     provenance_json, evidence_json, evidence_refs_json,
                     readiness_score, status, duplicate_parent_id,
                     converted_task_id, caused_by_json, created_at, updated_at,
                     task_planned_at, resolved_at, archived_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, NULL, NULL, NULL)""",
                    (
                        needfix_id,
                        dedupe_key,
                        title,
                        description,
                        kind,
                        severity,
                        json.dumps(list(tags or [])),
                        scope,
                        json.dumps(list(scope_files or [])),
                        json.dumps(list(scope_symbols or [])),
                        json.dumps(dict(provenance or {})),
                        json.dumps(dict(evidence or {})),
                        json.dumps(list(evidence_refs or [])),
                        readiness_score,
                        status,
                        json.dumps(verified_cause, sort_keys=True) if verified_cause else None,
                        now,
                        now,
                    ),
                )
                if cur.rowcount != 1:
                    raise NeedFixConflictError(
                        f"needfix insert was ignored: UNIQUE(dedupe_key, status) already "
                        f"holds a {status!r} row for dedupe key {dedupe_key}"
                    )
                _record_event(conn, needfix_id, "created", {"status": status})
            row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return _row_to_dict(row)
    finally:
        conn.close()


def _reopen_recurred(
    conn: sqlite3.Connection, row: sqlite3.Row, evidence: Mapping[str, Any] | None
) -> None:
    """Reopen the resolved row a recurring signal deduplicates onto, in place.

    Runs inside the caller's write transaction. The same row -- never a second
    one for the key -- returns to ``captured`` with ``resolved_at`` cleared and
    the recurrence's evidence. Like :func:`reopen_superseded_task_link` it
    clears the old task link (kept in the event; a finished card would
    otherwise derive the live row CLOSED) and advances ``reopen_generation``:
    ``recurred_after_resolve`` is a durable reopen, so the next conversion mints
    ``needfix-{NF-ID}-rN`` rather than the task id that resolved it. A direct
    writer like :func:`resolve_from_commit_trailer`, not a new
    ``VALID_TRANSITIONS`` edge.
    """
    needfix_id = row["id"]
    generation = _authoritative_reopen_generation(conn, needfix_id) + 1
    cur = conn.execute(
        "UPDATE needfix SET status = 'captured', resolved_at = NULL, converted_task_id = NULL, "
        "task_planned_at = NULL, evidence_json = ?, reopen_generation = ?, updated_at = ? "
        "WHERE id = ? AND status = 'resolved'",
        (json.dumps(dict(evidence or {})), generation, _utcnow_iso(), needfix_id),
    )
    if cur.rowcount != 1:
        raise NeedFixConflictError(
            f"needfix {needfix_id} could not reopen: UNIQUE(dedupe_key, status) already "
            "holds a captured row for its dedupe key"
        )
    _record_event(conn, needfix_id, REOPEN_EVENT_RECURRED, {
        "dedupe_key": row["dedupe_key"],
        "prior_status": "resolved",
        "prior_resolved_at": row["resolved_at"],
        "prior_converted_task_id": row["converted_task_id"],
        "reopen_generation": generation,
    })


def capture_proposal(
    repo_root: str | Path,
    *,
    title: str,
    description: str,
    scope: str | None = None,
    provenance: Mapping[str, Any] | None = None,
    evidence: Mapping[str, Any] | None = None,
    kind: str = "other",
    severity: str = "medium",
    tags: Sequence[str] | None = None,
    scope_files: Sequence[str] | None = None,
    scope_symbols: Sequence[str] | None = None,
    evidence_refs: Sequence[str] | None = None,
    readiness_score: int = 0,
    caused_by: Mapping[str, Any] | None = None,
    repository_id: str = "",
    verify_accepted_outcome: Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Worker/unverified entry point. Always lands as ``captured``.

    Workers never have manager mutation authority here: status is fixed
    regardless of any caller-supplied value. Provenance is stamped
    unverified. Conversion is blocked until a manager explicitly promotes
    the NeedFix past ``captured``/``triaged`` to ``accepted``.
    """

    prov = dict(provenance or {})
    prov.setdefault("origin", "worker_proposal")
    prov["verified"] = False
    return _insert(
        repo_root,
        title=title,
        description=description,
        scope=scope,
        provenance=prov,
        evidence=evidence,
        status="captured",
        kind=kind,
        severity=severity,
        tags=tags,
        scope_files=scope_files,
        scope_symbols=scope_symbols,
        evidence_refs=evidence_refs,
        readiness_score=readiness_score,
        caused_by=caused_by,
        repository_id=repository_id,
        verify_accepted_outcome=verify_accepted_outcome,
    )


def add_needfix(
    repo_root: str | Path,
    *,
    title: str,
    description: str,
    scope: str | None = None,
    provenance: Mapping[str, Any] | None = None,
    evidence: Mapping[str, Any] | None = None,
    status: str = "captured",
    kind: str = "other",
    severity: str = "medium",
    tags: Sequence[str] | None = None,
    scope_files: Sequence[str] | None = None,
    scope_symbols: Sequence[str] | None = None,
    evidence_refs: Sequence[str] | None = None,
    readiness_score: int = 0,
    caused_by: Mapping[str, Any] | None = None,
    repository_id: str = "",
    verify_accepted_outcome: Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Manager mutation entry point with explicit, distinct authority.

    Unlike ``capture_proposal`` this may set an initial status beyond
    ``captured`` because it represents an already manager-mediated call,
    not raw unverified worker input. Provenance is stamped as manager_add.

    A repeat of an open, rejected, duplicate or deferred NeedFix is a
    ``dedupe_hit`` on that row. A repeat whose only non-archived match is
    ``resolved`` is a recurrence: that same row is reopened to ``captured``
    with this call's evidence and a ``recurred_after_resolve`` event, so a
    signal that comes back after its fix is never silently swallowed.
    """

    if status not in STATUSES:
        raise NeedFixValidationError(
            f"invalid status: {status!r}; allowed_statuses={sorted(STATUSES)}"
        )
    prov = dict(provenance or {})
    prov.setdefault("origin", "manager_add")
    prov["verified"] = True
    return _insert(
        repo_root,
        title=title,
        description=description,
        scope=scope,
        provenance=prov,
        evidence=evidence,
        status=status,
        kind=kind,
        severity=severity,
        tags=tags,
        scope_files=scope_files,
        scope_symbols=scope_symbols,
        evidence_refs=evidence_refs,
        readiness_score=readiness_score,
        caused_by=caused_by,
        repository_id=repository_id,
        verify_accepted_outcome=verify_accepted_outcome,
        reopen_resolved=True,
    )


# ---------------------------------------------------------------------------
# Read-only NeedFix drafting from the evidence that already justifies one.
#
# Measured 2026-09-08: of 204 manual filings, 76 had an accept/reject/status/
# collect result within the previous 15 calls, 43 carried a 32-hex request id,
# and 355 of 540 typed identifiers (66%) appeared verbatim in the previous 15
# tool results; 453 of 557 stored rows carry a hand-typed evidence dict at p50
# 549 B. Meanwhile 589 accepted-shape reviewer findings and 1,623 failed-gate
# payloads became a NeedFix only if a manager retyped them, and reviewer cards
# are archived (1,796 so far), taking every unconverted finding with them.
#
# Everything below is MECHANICAL -- title, kind, severity, scope, evidence,
# refs and provenance are all copied or mapped from what the gate already
# recorded. The DESCRIPTION is deliberately left empty: it is the manager's
# judgement about what to do, and inventing one here would launder a guess as
# evidence. A draft is not a row; nothing is written until the manager calls
# ``add_needfix`` (verified) or ``capture_proposal`` (captured/unverified).
# ---------------------------------------------------------------------------

NEEDFIX_DRAFT_SCHEMA_ID = "aiworkhub.needfix_draft.v1"

# Reviewer finding category -> NeedFix kind. The left column is exactly
# ``quality_reviewer.FINDING_CATEGORIES``; anything outside it falls back to
# ``bug`` rather than being dropped, so an added reviewer category can never
# silently lose its findings.
DRAFT_CATEGORY_KINDS: dict[str, str] = {
    "general": "bug",
    "duplicate_existing_symbol": "technical_debt",
    "handrolled_standard_or_platform_capability": "technical_debt",
    "unnecessary_abstraction": "refactor",
    "excess_scope": "refactor",
}

# Quality-gate check kind -> NeedFix kind, same fallback rule.
DRAFT_CHECK_KINDS: dict[str, str] = {
    "lint": "technical_debt",
    "format": "technical_debt",
    "style": "technical_debt",
    "typecheck": "bug",
    "test": "bug",
    "behavioral": "bug",
    "security": "security_risk",
    "coverage": "improvement",
    "docs": "documentation_drift",
}

_DRAFT_LOCATION_RE = re.compile(r"([\w./\\-]+\.[A-Za-z0-9_]+):(\d+)")
_DRAFT_MAX_CANDIDATES = 40
_DRAFT_TEXT = 300


def _draft_text(value: Any, limit: int = _DRAFT_TEXT) -> str:
    return str(value or "").strip()[:limit]


def _draft_severity(value: Any, default: str = "medium") -> str:
    severity = str(value or "").strip().lower()
    return severity if severity in SEVERITIES else default


def _draft_location(finding: Mapping[str, Any]) -> tuple[str, str]:
    """First ``path:line`` in a finding's own evidence prose, or ``("", "")``.

    Reviewer findings carry their location inside ``evidence`` rather than in
    structured fields -- the same convention ``completion_inbox`` dedupes on --
    so this reads it from there instead of inventing one.
    """
    for key in ("path", "file"):
        path = _draft_text(finding.get(key))
        if path:
            line = finding.get("line")
            return path, str(line) if isinstance(line, int) else _draft_text(line, 12)
    match = _DRAFT_LOCATION_RE.search(str(finding.get("evidence") or ""))
    return (match.group(1), match.group(2)) if match else ("", "")


def _draft_evidence_refs(evidence: Mapping[str, Any], request_id: str) -> list[str]:
    """The attempt-artifact manifest reference plus the request id.

    ``process_launcher._attempt_evidence_reference`` writes the manifest
    reference as a repo-relative ``file:`` path and falls back to the
    request-scoped bundle path; this reads the recorded one and reuses the same
    fallback, so a draft never points at a manifest that was never written.
    """
    manifest = evidence.get("attempt_artifact_manifest")
    reference = ""
    if isinstance(manifest, Mapping):
        reference = _draft_text(manifest.get("reference"), 500)
        if not reference:
            path = _draft_text(manifest.get("manifest_path"), 500)
            if path:
                reference = "file:" + path
    if not reference:
        reference = f"file:attempt-artifacts/{request_id}/manifest.json"
    return [reference, str(request_id)]


def _draft_failing_validation(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """The first failing validation row, as declared command + returncode."""
    rows = evidence.get("validation")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        returncode = row.get("returncode")
        if isinstance(returncode, int) and returncode != 0:
            return {
                "declared_command": _draft_text(
                    row.get("declared_command") or row.get("command"), 500
                ),
                "returncode": returncode,
            }
    return {"declared_command": "", "returncode": None}


def draft_from_review_evidence(
    card: Mapping[str, Any],
    *,
    request_id: str,
    finding_id: str = "",
    check_id: str = "",
) -> dict[str, Any]:
    """Draft every NeedFix this card's own review evidence already justifies.

    READ-ONLY and total: it opens no database, writes nothing, and never
    raises. ``finding_id`` / ``check_id`` narrow the draft to exactly one
    reviewer finding or one failing quality-gate check; with neither, every
    blocking/failed check and every ``defect``-disposition finding is drafted.

    Each candidate is filing-ready except for ``description``, which stays
    empty because it is the manager's judgement, not a fact on the card. File
    one with :func:`add_needfix` (verified) or :func:`capture_proposal`
    (captured/unverified) after writing that description.
    """

    result: dict[str, Any] = {
        "schema_id": NEEDFIX_DRAFT_SCHEMA_ID,
        "ok": True,
        "readonly": True,
        "request_id": str(request_id),
        "task_id": "",
        "candidates": [],
        "description_owner": "manager",
        "description_note": (
            "description is intentionally empty: it is the manager's judgement "
            "about what to do, and this drafter never invents one"
        ),
        "file_with": ["needfix_add", "capture_proposal"],
    }
    if not isinstance(card, Mapping):
        return {**result, "ok": False, "error": "card_unreadable"}
    terminal = card.get("terminal_review")
    terminal = terminal if isinstance(terminal, Mapping) else {}
    evidence = terminal.get("evidence")
    evidence = evidence if isinstance(evidence, Mapping) else {}
    gate = evidence.get("quality_gate")
    gate = gate if isinstance(gate, Mapping) else {}
    identity = evidence.get("request_identity")
    identity = identity if isinstance(identity, Mapping) else {}
    task_id = _draft_text(
        identity.get("task_id") or card.get("task_id"), 300
    )
    result["task_id"] = task_id

    changed_paths = [
        _draft_text(value, 300)
        for value in (evidence.get("changed_paths") or [])
        if _draft_text(value, 300)
    ][:200]
    refs = _draft_evidence_refs(evidence, str(request_id))
    failing_validation = _draft_failing_validation(evidence)
    base_evidence: dict[str, Any] = {
        "request_id": str(request_id),
        "task_id": task_id,
        "error": _draft_text(evidence.get("error"), 500),
        "returncode": failing_validation["returncode"],
        "declared_command": failing_validation["declared_command"],
    }
    provenance = {
        "origin": "server_draft",
        "request_id": str(request_id),
        "verified": False,
    }

    blocking = {
        _draft_text(value, 200)
        for value in (gate.get("blocking_checks") or [])
        if isinstance(value, str)
    }
    candidates: list[dict[str, Any]] = []

    wanted_check = _draft_text(check_id, 200)
    wanted_finding = _draft_text(finding_id, 200)
    for row in gate.get("checks") or []:
        if not isinstance(row, Mapping):
            continue
        row_id = _draft_text(row.get("check_id"), 200)
        status = _draft_text(row.get("status"), 40).lower()
        if wanted_check:
            if row_id != wanted_check:
                continue
        elif wanted_finding or status not in {"failed", "error", "blocked"}:
            continue
        candidates.append({
            "source": "quality_gate_check",
            "check_id": row_id,
            "title": f"quality gate check failed: {row_id}"[:300],
            "kind": DRAFT_CHECK_KINDS.get(
                _draft_text(row.get("kind"), 60).lower(), "bug"
            ),
            "severity": "high" if row_id in blocking else "medium",
            "scope_files": list(changed_paths),
            "scope_symbols": [],
            "description": "",
            "evidence": {
                **base_evidence,
                "check_id": row_id,
                "check_kind": _draft_text(row.get("kind"), 60),
                "check_status": status,
                "check_command": _draft_text(row.get("command"), 500),
                "check_summary": _draft_text(row.get("summary"), 500),
                "check_error": _draft_text(row.get("error"), 500),
                "blocking": row_id in blocking,
            },
            "evidence_refs": list(refs),
            "provenance": dict(provenance),
        })

    verdict = gate.get("quality_verdict")
    verdict = verdict if isinstance(verdict, Mapping) else {}
    reports = verdict.get("reviewer_reports")
    for report in reports if isinstance(reports, list) else []:
        if not isinstance(report, Mapping):
            continue
        lens = _draft_text(report.get("lens"), 40)
        for finding in report.get("findings") or []:
            if not isinstance(finding, Mapping):
                continue
            row_id = _draft_text(finding.get("id"), 200)
            if wanted_finding:
                if row_id != wanted_finding:
                    continue
            elif wanted_check or _draft_text(finding.get("disposition"), 40) != "defect":
                continue
            path, line = _draft_location(finding)
            category = _draft_text(finding.get("category"), 60) or "general"
            candidates.append({
                "source": "reviewer_finding",
                "finding_id": row_id,
                "lens": lens,
                "title": _draft_text(finding.get("summary"))
                or f"reviewer finding {lens}:{row_id}"[:300],
                "kind": DRAFT_CATEGORY_KINDS.get(category, "bug"),
                "severity": _draft_severity(finding.get("severity")),
                "scope_files": [path] if path else list(changed_paths),
                "scope_symbols": [],
                "description": "",
                "evidence": {
                    **base_evidence,
                    "lens": lens,
                    "finding_id": row_id,
                    "category": category,
                    "disposition": _draft_text(finding.get("disposition"), 40),
                    "path": path,
                    "line": line,
                    "check_id": row_id,
                    "summary": _draft_text(finding.get("summary"), 500),
                    "finding_evidence": _draft_text(finding.get("evidence"), 2000),
                },
                "evidence_refs": list(refs),
                "provenance": dict(provenance),
            })

    result["candidates"] = candidates[:_DRAFT_MAX_CANDIDATES]
    result["candidate_count"] = len(result["candidates"])
    result["truncated"] = len(candidates) > _DRAFT_MAX_CANDIDATES
    if (wanted_check or wanted_finding) and not result["candidates"]:
        result["ok"] = False
        result["error"] = (
            "check_id_not_on_card" if wanted_check else "finding_id_not_on_card"
        )
    return result


_FOLD_FIRST_N = 8


def _fold_scope_files(files: list[Any]) -> dict[str, Any]:
    try:
        ordered = sorted(files)
    except TypeError:
        ordered = sorted(files, key=str)
    canonical = json.dumps(
        ordered, sort_keys=True, separators=(",", ":"), default=str
    )
    return {
        "count": len(files),
        "sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "first_n": ordered[:_FOLD_FIRST_N],
    }


def fold_draft_for_receipt(draft: Any) -> Any:
    """Return ``draft`` with each candidate's ``scope_files`` folded.

    Pure and total: never raises, never mutates ``draft``. A list becomes
    ``{count, sha256, first_n}`` (the same canonical form as
    ``core._evidence_identity``, over the sorted list) and the draft gains
    ``scope_files_folded``. A non-Mapping draft, a draft whose ``candidates``
    is not a list, a non-Mapping candidate, or a ``scope_files`` that is not a
    list passes through unchanged. ``draft_from_review_evidence`` itself keeps
    returning the full lists.
    """

    try:
        if not isinstance(draft, Mapping):
            return draft
        candidates = draft.get("candidates")
        if not isinstance(candidates, list):
            return draft
        folded: list[Any] = []
        for candidate in candidates:
            files = (
                candidate.get("scope_files")
                if isinstance(candidate, Mapping)
                else None
            )
            if isinstance(files, list):
                folded.append({**candidate, "scope_files": _fold_scope_files(files)})
            else:
                folded.append(candidate)
        return {**draft, "candidates": folded, "scope_files_folded": True}
    except Exception:  # noqa: BLE001 - receipt shaping must never raise
        return draft


def get_needfix(repo_root: str | Path, needfix_id: str) -> dict[str, Any]:
    conn = _connect(repo_root)
    try:
        row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        if row is None:
            raise NeedFixNotFoundError(needfix_id)
        result = _row_to_dict(row)
        result["reopen_generation"] = _authoritative_reopen_generation(conn, needfix_id)
        return result
    finally:
        conn.close()


def _list_window(limit: int, order_by: str, order_dir: str) -> tuple[int, str, str]:
    """The bounded page size and the allow-listed ordering every listing uses."""
    bounded_limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    if order_by not in ("created_at", "updated_at"):
        order_by = "created_at"
    if order_dir.upper() not in ("ASC", "DESC"):
        order_dir = "DESC"
    return bounded_limit, order_by, order_dir


def _needfix_filter(
    *,
    status: str | None = None,
    kind: str | None = None,
    severity: str | None = None,
    include_archived: bool = False,
    query: str = "",
) -> tuple[str, list[Any]]:
    """The WHERE clause list/count share; ``include_archived`` only without ``status``.

    A non-empty ``query`` adds the case-insensitive id/title substring match
    (``_icontains``), so it narrows the candidate rows before any paging.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    elif not include_archived:
        clauses.append("status != 'archived'")
    if kind is not None:
        clauses.append("kind = ?")
        params.append(kind)
    if severity is not None:
        clauses.append("severity = ?")
        params.append(severity)
    needle = _normalized_query(query)
    if needle:
        clauses.append("(nf_icontains(id, ?) OR nf_icontains(title, ?))")
        params.extend((needle, needle))
    return (f"WHERE {' AND '.join(clauses)}" if clauses else ""), params


def _check_work_state(work_state: str) -> None:
    if work_state not in WORK_STATES:
        raise NeedFixValidationError(
            f"invalid work_state {work_state!r}; allowed: {list(WORK_STATES)!r}"
        )


def _check_derive_args(
    get_task_fn: Callable[[str], Mapping[str, Any] | None] | None,
    canonical_status_fn: Callable[[Mapping[str, Any]], str] | None,
    active_only: bool,
    work_state: str | None,
) -> bool:
    """Validate the derivation arguments list/count share; True when deriving."""
    if (get_task_fn is None) != (canonical_status_fn is None):
        raise NeedFixValidationError(
            "get_task_fn and canonical_status_fn must be supplied together"
        )
    derive = get_task_fn is not None
    if active_only and not derive:
        raise NeedFixValidationError(
            "active_only requires both get_task_fn and canonical_status_fn"
        )
    if work_state is not None:
        _check_work_state(work_state)
        if not derive:
            raise NeedFixValidationError(
                "work_state requires both get_task_fn and canonical_status_fn"
            )
    return derive


def list_needfix(
    repo_root: str | Path,
    *,
    status: str | None = None,
    kind: str | None = None,
    severity: str | None = None,
    include_archived: bool = False,
    limit: int = DEFAULT_LIST_LIMIT,
    offset: int = 0,
    order_by: str = "created_at",
    order_dir: str = "DESC",
    get_task_fn: Callable[[str], Mapping[str, Any] | None] | None = None,
    canonical_status_fn: Callable[[Mapping[str, Any]], str] | None = None,
    active_only: bool = False,
    work_state: str | None = None,
    query: str = "",
) -> list[dict[str, Any]]:
    """Bounded list with filters and pagination.

    Filters: status, kind, severity, include_archived, query (case-insensitive
    id/title substring; empty means no filter).
    Pagination: limit (1-500), offset (>= 0).
    Ordering: created_at or updated_at, ASC or DESC.

    Derived ACTIVE state (read-time, never persisted): when both
    ``get_task_fn`` and ``canonical_status_fn`` are supplied every record is
    annotated with ``derived_state``, ``active``, ``active_reason``,
    ``work_state`` and its live linked card (``linked_card_id``,
    ``linked_card_status``) computed from the linked task card's current
    canonical status. With ``active_only=True`` only ACTIVE records are
    returned; with ``work_state`` only records projecting onto that work
    state. Both filters apply before ``limit``/``offset``. The definitions
    are ``ACTIVE_STATE_DEFINITION`` and ``WORK_STATE_DEFINITION``.
    """
    bounded_limit, order_by, order_dir = _list_window(limit, order_by, order_dir)
    derive = _check_derive_args(get_task_fn, canonical_status_fn, active_only, work_state)
    conn = _connect(repo_root)
    try:
        where, params = _needfix_filter(
            status=status,
            kind=kind,
            severity=severity,
            include_archived=include_archived,
            query=query,
        )
        if derive:
            if active_only or work_state is not None:
                # Neither filter can run in SQL (both are derived), so stream
                # the narrow derivation columns, stopping as soon as the page
                # is full. This bounds the work to finding ``offset + limit``
                # matching records, and full rows are read only for the
                # returned page (NF-2026-02112).
                start = max(0, int(offset))
                needed = start + bounded_limit
                with _read_snapshot(conn):
                    kept = _active_derivations(
                        conn,
                        where,
                        params,
                        get_task_fn,
                        canonical_status_fn,
                        order_sql=f" ORDER BY {order_by} {order_dir}",
                        stop_after=needed,
                        active_only=active_only,
                        work_state=work_state,
                    )
                    return _decorated_page(conn, kept[start:needed])
            # Pure annotation: paginate in SQL first, then decorate only the
            # requested page, so the page size bounds the lookups too.
            rows = conn.execute(
                f"SELECT * FROM needfix {where} ORDER BY {order_by} {order_dir} "
                f"LIMIT ? OFFSET ?",
                (*params, bounded_limit, max(0, int(offset))),
            ).fetchall()
            return [
                _decorate_derived(_row_to_dict(r), get_task_fn, canonical_status_fn)
                for r in rows
            ]
        rows = conn.execute(
            f"SELECT * FROM needfix {where} ORDER BY {order_by} {order_dir} LIMIT ? OFFSET ?",
            (*params, bounded_limit, max(0, int(offset))),
        ).fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def _apply_transition(
    conn: sqlite3.Connection,
    needfix_id: str,
    target_status: str,
    event: str,
    detail: dict[str, Any] | None = None,
    extra_sets: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically apply a guarded status transition."""
    row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
    if row is None:
        raise NeedFixNotFoundError(needfix_id)
    current = row["status"]
    _validate_transition(current, target_status)
    sets = ["status = ?", "updated_at = ?"]
    params: list[Any] = [target_status, _utcnow_iso()]
    if extra_sets:
        for col, val in extra_sets.items():
            sets.append(f"{col} = ?")
            params.append(val)
    params.append(needfix_id)
    conn.execute(f"UPDATE needfix SET {', '.join(sets)} WHERE id = ?", params)
    event_id = _record_event(conn, needfix_id, event, dict(detail or {}, prior_status=current))
    updated = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
    result = _row_to_dict(updated)
    # The durable identity of this exact step, so a caller can answer with a
    # delta receipt (before/after status, event id) instead of re-reading the
    # row or echoing it. Not a column; never persisted back.
    result["transition"] = {
        "event": event,
        "event_id": event_id,
        "status_before": current,
        "status_after": target_status,
    }
    return result


def triage_needfix(
    repo_root: str | Path,
    needfix_id: str,
    *,
    readiness_score: int | None = None,
    triage_note: str | None = None,
) -> dict[str, Any]:
    """Manager action: promote from captured -> triaged."""
    conn = _connect(repo_root)
    try:
        extra: dict[str, Any] = {}
        if readiness_score is not None:
            extra["readiness_score"] = readiness_score
        return _apply_transition(
            conn, needfix_id, "triaged", "triaged",
            detail={"triage_note": triage_note, "readiness_score": readiness_score} if (triage_note or readiness_score is not None) else None,
            extra_sets=extra if extra else None,
        )
    finally:
        conn.close()


def accept_needfix(
    repo_root: str | Path,
    needfix_id: str,
    *,
    readiness_score: int | None = None,
) -> dict[str, Any]:
    """Manager action: accept a needfix as valid (triaged|deferred -> accepted)."""
    conn = _connect(repo_root)
    try:
        extra: dict[str, Any] = {}
        if readiness_score is not None:
            extra["readiness_score"] = readiness_score
        return _apply_transition(
            conn, needfix_id, "accepted", "accepted",
            extra_sets=extra if extra else None,
        )
    finally:
        conn.close()


def _report_exchange_status(repo_root: str | Path, needfix_id: str, status: str) -> None:
    """Tell the exchange hub ``status`` for the problem this NeedFix was made from.

    A NeedFix names its exchange problem in ``provenance`` (``exchange_client.
    EXCHANGE_PROBLEM_KEY``); one without it reports nothing. Best effort and never
    raises: the transition already committed, and the failure is named in sync_status.json
    by ``exchange_client.report_status``. Call it only with no connection open.
    """
    try:
        from . import exchange_client

        conn = _connect(repo_root)
        try:
            row = conn.execute(
                "SELECT provenance_json FROM needfix WHERE id = ?", (needfix_id,)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return
        problem_id = exchange_client.exchange_problem_id_of(json.loads(row["provenance_json"]))
        if problem_id is not None:
            exchange_client.report_status(repo_root, problem_id, status)
    except Exception:
        return


def reject_needfix(
    repo_root: str | Path,
    needfix_id: str,
    *,
    reason: str,
) -> dict[str, Any]:
    """Manager action: reject a needfix with mandatory reason.

    A NeedFix made from an exchange inbox row also reports ``rejected`` for that problem,
    best effort, after the transition committed.
    """
    if not reason.strip():
        raise NeedFixValidationError("reason is required for rejection")
    conn = _connect(repo_root)
    try:
        result = _apply_transition(
            conn, needfix_id, "rejected", "rejected",
            detail={"reason": reason},
        )
    finally:
        conn.close()
    _report_exchange_status(repo_root, needfix_id, "rejected")
    return result


def _close_task_created_with_card(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    target_status: str,
    event: str,
    detail: dict[str, Any],
    extra_sets: dict[str, Any],
    retire_card_fn: Callable[[str, str], Mapping[str, Any]],
    reason: str,
) -> dict[str, Any]:
    """Close a ``task_created`` NeedFix and retire its unlaunched card as one step.

    NF-2026-02600. The NeedFix and the task queue live in two databases, so the
    order is the atomicity story: every NeedFix gate has already passed, the
    NeedFix write lock is held (``BEGIN IMMEDIATE``), the card is retired by
    ``retire_card_fn`` (which raises ``NeedFixConflictError`` for a launched,
    claimed or processing card, leaving nothing written), and only then does the
    NeedFix row change and commit.  A refusal rolls the NeedFix back untouched.
    """
    needfix_id = str(row["id"])
    task_id = str(row["converted_task_id"] or "").strip()
    terminal = sorted(NEEDFIX_TERMINAL_STATUSES)
    marks = ", ".join("?" for _ in terminal)
    conn.execute("BEGIN IMMEDIATE")
    try:
        fresh = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        if (
            fresh is None
            or fresh["status"] != "task_created"
            or str(fresh["converted_task_id"] or "").strip() != task_id
            or fresh["updated_at"] != row["updated_at"]
        ):
            raise NeedFixConflictError(
                f"needfix_close_unlaunched_card_row_changed:{needfix_id}"
            )
        others = conn.execute(
            "SELECT id FROM needfix WHERE converted_task_id = ? AND id != ? "
            f"AND status NOT IN ({marks}) ORDER BY id",
            (task_id, needfix_id, *terminal),
        ).fetchall()
        if others:
            raise NeedFixConflictError(
                f"needfix_close_unlaunched_card_shared:{task_id}:{others[0]['id']}"
            )
        retired = {
            "task_id": task_id,
            **{str(k)[:64]: str(v)[:200] for k, v in dict(retire_card_fn(task_id, reason)).items()},
        }
        sets = ["status = ?", "updated_at = ?", *(f"{col} = ?" for col in extra_sets)]
        cur = conn.execute(
            f"UPDATE needfix SET {', '.join(sets)} "
            "WHERE id = ? AND status = 'task_created' AND converted_task_id = ?",
            (target_status, _utcnow_iso(), *extra_sets.values(), needfix_id, task_id),
        )
        if cur.rowcount != 1:
            raise NeedFixConflictError(
                f"needfix_close_unlaunched_card_lost_race:{needfix_id}"
            )
        event_id = _record_event(
            conn,
            needfix_id,
            event,
            dict(detail, prior_status="task_created", retired_card=retired),
        )
        updated = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    result = _row_to_dict(updated)
    result["transition"] = {
        "event": event,
        "event_id": event_id,
        "status_before": "task_created",
        "status_after": target_status,
        "retired_card": retired,
    }
    return result


def mark_duplicate(
    repo_root: str | Path,
    needfix_id: str,
    duplicate_parent_id: str,
    *,
    reason: str | None = None,
    retire_card_fn: Callable[[str, str], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Manager action: mark as duplicate of another needfix with cycle guard.

    The duplicate-parent cycle guard traverses the duplicate_parent_id chain
    from ``duplicate_parent_id`` to ensure it does not point (directly or
    transitively) back to ``needfix_id``, failing closed on any cycle.

    A ``task_created`` row is refused unless ``retire_card_fn`` is supplied and
    the row names its card; then the unlaunched card is retired and the row is
    closed in one call (:func:`_close_task_created_with_card`).
    """
    conn = _connect(repo_root)
    try:
        parent = conn.execute(
            "SELECT id FROM needfix WHERE id = ? AND status != 'archived'",
            (duplicate_parent_id,),
        ).fetchone()
        if parent is None:
            raise NeedFixNotFoundError(
                f"duplicate parent {duplicate_parent_id} not found or archived"
            )
        _check_duplicate_cycle(conn, needfix_id, duplicate_parent_id)
        row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        if (
            row is not None
            and row["status"] == "task_created"
            and retire_card_fn is not None
            and str(row["converted_task_id"] or "").strip()
        ):
            return _close_task_created_with_card(
                conn,
                row,
                target_status="duplicate",
                event="marked_duplicate",
                detail={"duplicate_parent_id": duplicate_parent_id, "reason": reason},
                extra_sets={"duplicate_parent_id": duplicate_parent_id},
                retire_card_fn=retire_card_fn,
                reason=str(reason or f"duplicate of {duplicate_parent_id}"),
            )
        return _apply_transition(
            conn, needfix_id, "duplicate", "marked_duplicate",
            detail={"duplicate_parent_id": duplicate_parent_id, "reason": reason},
            extra_sets={"duplicate_parent_id": duplicate_parent_id},
        )
    finally:
        conn.close()


def defer_needfix(
    repo_root: str | Path,
    needfix_id: str,
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    """Manager action: defer a needfix for later consideration."""
    conn = _connect(repo_root)
    try:
        return _apply_transition(
            conn, needfix_id, "deferred", "deferred",
            detail={"reason": reason},
        )
    finally:
        conn.close()


def mark_task_planned(
    repo_root: str | Path,
    needfix_id: str,
) -> dict[str, Any]:
    """Manager action: mark as task planned (accepted -> task_planned)."""
    conn = _connect(repo_root)
    try:
        return _apply_transition(
            conn, needfix_id, "task_planned", "task_planned",
            extra_sets={"task_planned_at": _utcnow_iso()},
        )
    finally:
        conn.close()


def resolve_needfix(
    repo_root: str | Path,
    needfix_id: str,
    *,
    resolution_note: str | None = None,
) -> dict[str, Any]:
    """Manager action: mark as resolved (task_created -> resolved)."""
    conn = _connect(repo_root)
    try:
        return _apply_transition(
            conn, needfix_id, "resolved", "resolved",
            detail={"resolution_note": resolution_note},
            extra_sets={"resolved_at": _utcnow_iso()},
        )
    finally:
        conn.close()


def close_for_accepted_task(
    repo_root: str | Path,
    task_id: str,
    *,
    accepted_request_id: str,
) -> dict[str, Any]:
    """Durably resolve the one NeedFix linked to an accepted canonical task.

    The task id is the fail-closed join key.  The durable closure identity is
    bound to the task and its canonical accepting request, so retries and lost
    acknowledgements return the same result without another audit event.
    Who caused the defect is decided elsewhere, by
    ``sdlc_attribution.attribute_needfix``.
    """
    linked_task_id = str(task_id or "").strip()
    request_id = str(accepted_request_id or "").strip()
    if not linked_task_id or not request_id:
        raise NeedFixValidationError("task_id and accepted_request_id are required")
    closure_id = hashlib.sha256(
        (
            f"needfix-accepted-task-closure\0{linked_task_id}"
            f"\0{request_id}"
        ).encode("utf-8")
    ).hexdigest()

    conn = _connect(repo_root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT * FROM needfix WHERE converted_task_id = ? ORDER BY id",
            (linked_task_id,),
        ).fetchall()
        if not rows:
            conn.commit()
            return {
                "state": "not_linked",
                "task_id": linked_task_id,
                "closure_id": closure_id,
                "needfix_id": None,
            }
        if len(rows) != 1:
            conn.rollback()
            raise NeedFixConflictError(
                f"task {linked_task_id!r} is linked to multiple NeedFix records"
            )
        row = rows[0]
        needfix_id = str(row["id"])
        if row["status"] == "resolved":
            conn.commit()
            return {
                "state": "already_closed",
                "task_id": linked_task_id,
                "closure_id": closure_id,
                "needfix_id": needfix_id,
            }
        if row["status"] != "task_created":
            conn.rollback()
            raise NeedFixConflictError(
                f"linked NeedFix {needfix_id} is not task_created "
                f"(current status is {row['status']!r})"
            )
        now = _utcnow_iso()
        conn.execute(
            "UPDATE needfix SET status = 'resolved', resolved_at = ?, updated_at = ? "
            "WHERE id = ? AND status = 'task_created' AND converted_task_id = ?",
            (now, now, needfix_id, linked_task_id),
        )
        _record_event(
            conn,
            needfix_id,
            "accepted_task_closed",
            {
                "closure_id": closure_id,
                "converted_task_id": linked_task_id,
                "accepted_request_id": request_id,
            },
        )
        conn.commit()
        return {
            "state": "closed",
            "task_id": linked_task_id,
            "closure_id": closure_id,
            "needfix_id": needfix_id,
        }
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def resolve_verified_needfix(
    repo_root: str | Path,
    needfix_id: str,
    *,
    resolution_note: str,
    retire_card_fn: Callable[[str, str], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve a NeedFix from manager-verified evidence.

    current_status must be one of RESOLVE_VERIFIED_FROM_STATUSES (captured,
    triaged, accepted, task_planned, deferred); a row with a live linked card
    is refused and is closed by its card.

    This is deliberately separate from :func:`resolve_needfix`: ordinary
    task-backed closure must still follow ``task_created -> resolved``.  The
    direct path exists for fixes that the manager independently verified on
    canonical HEAD without fabricating a task solely to satisfy lifecycle
    ceremony; ``task_planned`` qualifies because no task was created yet, and
    the event records the real ``prior_status``.  Every ``commit:<hex sha>``
    evidence ref must name an ancestor of the repository HEAD, otherwise the
    call is refused with ``needfix_resolve_commit_not_reachable:<sha>``.
    It fails closed unless triage is complete and the row already
    carries bounded durable evidence and evidence references.
    """
    note = str(resolution_note or "").strip()
    if not note:
        raise NeedFixValidationError(
            "resolution_note is required for manager-verified resolution: "
            "pass it as the `reason` parameter of aiworkhub_needfix_transition"
        )
    if len(note.encode("utf-8")) > 4000:
        raise NeedFixValidationError("resolution_note exceeds bounded size")

    conn = _connect(repo_root)
    try:
        row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        if row is None:
            raise NeedFixNotFoundError(needfix_id)
        if row["status"] == "resolved":
            # Idempotent replay. This path writes nothing, so it carries no
            # event id; saying so explicitly is the point -- a receipt that
            # reported ``status_before: null`` would be indistinguishable from
            # a transition whose identity the caller failed to record.
            already = _row_to_dict(row)
            already["transition"] = {
                "event": "manager_verified_resolved",
                "event_id": None,
                "status_before": "resolved",
                "status_after": "resolved",
                "noop": True,
            }
            return already
        prior_status = row["status"]
        # NF-2026-02600: a task_created row closes in one call only when the
        # caller injected the card retirer and the row names its card; every
        # other task_created row keeps the fail-closed refusal below.
        card_close = (
            prior_status == "task_created"
            and retire_card_fn is not None
            and bool(str(row["converted_task_id"] or "").strip())
        )
        if prior_status not in RESOLVE_VERIFIED_FROM_STATUSES and not card_close:
            raise NeedFixConflictError(
                "manager-verified resolution requires current_status in "
                f"{list(RESOLVE_VERIFIED_FROM_STATUSES)!r}; "
                f"current_status={prior_status!r}; {RESOLVE_ROUTES_HINT}"
            )
        if int(row["readiness_score"] or 0) != 100:
            raise NeedFixConflictError(
                "manager-verified resolution requires readiness_score=100; "
                f"{RESOLVE_ROUTES_HINT}"
            )
        evidence = json.loads(row["evidence_json"] or "{}")
        evidence_refs = json.loads(row["evidence_refs_json"] or "[]")
        if not isinstance(evidence, dict) or not evidence:
            raise NeedFixConflictError(
                "manager-verified resolution requires non-empty durable evidence; "
                f"{RESOLVE_ROUTES_HINT}"
            )
        if (
            not isinstance(evidence_refs, list)
            or not evidence_refs
            or any(not isinstance(ref, str) or not ref.strip() for ref in evidence_refs)
        ):
            raise NeedFixConflictError(
                "manager-verified resolution requires non-empty durable evidence_refs; "
                f"{RESOLVE_ROUTES_HINT}"
            )
        unreachable = _unreachable_commit_refs(repo_root, evidence_refs)
        if unreachable:
            raise NeedFixConflictError(
                f"needfix_resolve_commit_not_reachable:{unreachable[0]}"
            )

        now = _utcnow_iso()
        if card_close:
            return _close_task_created_with_card(
                conn,
                row,
                target_status="resolved",
                event="manager_verified_resolved",
                detail={
                    "resolution_note": note,
                    "readiness_score": 100,
                    "evidence_ref_count": len(evidence_refs),
                },
                extra_sets={"resolved_at": now},
                retire_card_fn=retire_card_fn,
                reason=note,
            )
        cur = conn.execute(
            "UPDATE needfix SET status = 'resolved', updated_at = ?, resolved_at = ? "
            "WHERE id = ? AND status = ?",
            (now, now, needfix_id, prior_status),
        )
        if cur.rowcount != 1:
            raise NeedFixConflictError(
                "manager-verified resolution lost an atomic status race"
            )
        event_id = _record_event(
            conn,
            needfix_id,
            "manager_verified_resolved",
            {
                "prior_status": prior_status,
                "resolution_note": note,
                "readiness_score": 100,
                "evidence_ref_count": len(evidence_refs),
            },
        )
        updated = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        result = _row_to_dict(updated)
        # This transition is written by hand rather than through
        # ``_apply_transition`` (it enforces its own evidence preconditions),
        # so it has to attach the same durable step identity -- without it the
        # dashboard delta receipt reports this one action of eight with a null
        # status_before and an empty event list.
        result["transition"] = {
            "event": "manager_verified_resolved",
            "event_id": event_id,
            "status_before": prior_status,
            "status_after": "resolved",
        }
        return result
    finally:
        conn.close()


def resolve_from_commit_trailer(
    repo_root: str | Path, needfix_id: str, commit_sha: str
) -> dict[str, Any] | None:
    """Resolve a non-terminal, non-converting NeedFix from a verified commit trailer.

    A second, independently-gated direct writer straight to ``resolved`` --
    exactly like :func:`resolve_verified_needfix` and the ``integrated_commit``
    path in :func:`_commit_conversion` -- not a new edge in the guarded state
    machine (``VALID_TRANSITIONS`` is unchanged). Silently returns ``None`` for
    an unknown id, a terminal record, a ``converting`` claim in flight, or a
    lost race, so a bounded git-log scan can call this once per commit trailer
    without special-casing rows it must leave alone.
    """
    sha = str(commit_sha or "").strip()
    if not sha:
        return None
    conn = _connect(repo_root)
    try:
        # One transaction, like _commit_conversion: the evidence read, the
        # status write and the event commit together or not at all.
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
            if row is None:
                conn.rollback()
                return None
            current_status = row["status"]
            if current_status in NEEDFIX_TERMINAL_STATUSES or current_status == "converting":
                conn.rollback()
                return None
            evidence_refs = json.loads(row["evidence_refs_json"] or "[]")
            ref = f"git:{sha}"
            if ref not in evidence_refs:
                evidence_refs.append(ref)
            now = _utcnow_iso()
            cur = conn.execute(
                "UPDATE needfix SET status = 'resolved', updated_at = ?, resolved_at = ?, "
                "evidence_refs_json = ? WHERE id = ? AND status = ?",
                (now, now, json.dumps(evidence_refs), needfix_id, current_status),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return None
            _record_event(conn, needfix_id, "commit_trailer_resolved", {
                "prior_status": current_status, "commit": sha,
            })
            updated = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return _row_to_dict(updated)
    finally:
        conn.close()


_TRAILER_NOT_APPLIED_EVENTS = {
    "predates_row": "trailer_predates_row",
    "time_unverified": "trailer_time_unverified",
}


def trailer_time_verdict(created_at: object, committed_ts: object) -> str:
    """Classify a trailer commit's committer time against the row's creation.

    Returns ``"ok"`` only when the commit is at or after the row's
    ``created_at``; ``"predates_row"`` when it is older (a trailer from before
    the store reset, resolving a different row that held the same id); and
    ``"time_unverified"`` when either time is unusable. ``committed_ts`` is
    git's ``%ct`` (whole epoch seconds), so ``created_at`` is floored to whole
    seconds first: a commit made in the same second as the row is not misread
    as older. Fail closed: only ``"ok"`` may resolve a row.
    """
    if isinstance(committed_ts, bool) or not isinstance(committed_ts, int):
        return "time_unverified"
    try:
        created = datetime.fromisoformat(str(created_at))
        if created.tzinfo is None:
            return "time_unverified"
        created_floor = int(created.timestamp() // 1)
    except (TypeError, ValueError, OverflowError, OSError):
        return "time_unverified"
    return "ok" if committed_ts >= created_floor else "predates_row"


def record_trailer_not_applied(
    repo_root: str | Path,
    needfix_id: str,
    commit_sha: str,
    committed_ts: int | None,
    reason: str,
) -> bool:
    """Record why a ``Resolves:`` trailer did not close a NeedFix row.

    ``reason`` is ``predates_row`` (the commit is older than the row, so it
    belongs to a different row that reused the id before the store reset;
    event ``trailer_predates_row``) or ``time_unverified`` (event
    ``trailer_time_unverified``). The row itself is never changed. Idempotent
    per (event, commit); a missing, terminal or ``converting`` row records
    nothing. Returns ``True`` when an event was written.
    """
    event = _TRAILER_NOT_APPLIED_EVENTS.get(reason)
    if event is None:
        raise NeedFixError(f"unknown trailer not-applied reason: {reason!r}")
    sha = str(commit_sha or "").strip()
    if not sha:
        return False
    conn = _connect(repo_root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
            if row is None:
                conn.rollback()
                return False
            if row["status"] in NEEDFIX_TERMINAL_STATUSES or row["status"] == "converting":
                conn.rollback()
                return False
            for prior in conn.execute(
                "SELECT detail_json FROM needfix_events WHERE needfix_id = ? AND event = ?",
                (needfix_id, event),
            ).fetchall():
                try:
                    prior_detail = json.loads(prior["detail_json"] or "{}")
                except ValueError:
                    continue
                if isinstance(prior_detail, dict) and prior_detail.get("commit") == sha:
                    conn.rollback()
                    return False
            _record_event(conn, needfix_id, event, {
                "commit": sha,
                "committed_at_epoch": committed_ts if isinstance(committed_ts, int) else None,
                "row_created_at": row["created_at"],
            })
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return True
    finally:
        conn.close()


SIGNAL_CLEARED_EVENT = "signal_cleared"
# What a cleared detector signal may resolve: every card-derived status except
# the in-flight ``converting`` claim, so a terminal row, a claim and a status
# nobody thought about are all left exactly as they are.
_SIGNAL_CLEARABLE_STATUSES: tuple[str, ...] = tuple(
    sorted(NEEDFIX_CARD_DERIVED_STATUSES - {"converting"})
)


def _cleared_signal_rows(
    conn: sqlite3.Connection,
    *,
    title: str,
    title_prefix: str,
    description: str,
    scope: str | None,
) -> list[sqlite3.Row]:
    """Clearable rows filed for one signal, lowest id first.

    A row whose dedupe key already holds a ``resolved`` twin is never selected:
    ``UNIQUE(dedupe_key, status) ON CONFLICT IGNORE`` would drop its resolve
    without an error, so it stays open instead of being reported resolved.
    """
    marks = ", ".join("?" for _ in _SIGNAL_CLEARABLE_STATUSES)
    clearable = (
        f"n.status IN ({marks}) AND NOT EXISTS (SELECT 1 FROM needfix twin "
        "WHERE twin.dedupe_key = n.dedupe_key AND twin.status = 'resolved')"
    )
    if title:
        return conn.execute(
            "SELECT n.id, n.status, n.dedupe_key FROM needfix n "
            f"WHERE n.dedupe_key = ? AND {clearable} ORDER BY n.id",
            (_dedupe_key(title, description, scope), *_SIGNAL_CLEARABLE_STATUSES),
        ).fetchall()
    rows = conn.execute(
        "SELECT n.id, n.status, n.dedupe_key, n.title FROM needfix n "
        "WHERE n.description = ? AND COALESCE(n.scope, '') = ? "
        f"AND {clearable} ORDER BY n.id",
        (description, scope or "", *_SIGNAL_CLEARABLE_STATUSES),
    ).fetchall()
    return [row for row in rows if str(row["title"]).startswith(title_prefix)]


def resolve_cleared_signal(
    repo_root: str | Path,
    *,
    description: str,
    title: str = "",
    title_prefix: str = "",
    scope: str | None = None,
    evidence: Mapping[str, Any] | None = None,
) -> list[str]:
    """Resolve the open NeedFix a detector filed for a signal that has cleared.

    The inverse of the detector's ``add_needfix``. ``title`` matches the exact
    ``_dedupe_key(title, description, scope)`` the signal is filed under;
    ``title_prefix`` matches a family filed as one title per exception class,
    by exact title prefix plus the same fixed ``description`` and ``scope``.
    Each matching row in a clearable status goes straight to ``resolved`` with
    ``resolved_at`` set and one ``signal_cleared`` event carrying
    ``prior_status`` and ``evidence``, all in one ``BEGIN IMMEDIATE``
    transaction. A second, independently-gated direct writer shaped like
    :func:`resolve_from_commit_trailer`, not a new edge in the guarded state
    machine (``VALID_TRANSITIONS`` is unchanged).

    Idempotent: no match -- including no store at all -- writes nothing and
    takes no write lock. Of two open rows sharing one dedupe key only the first
    can resolve and the other stays open; a resolve that still does not land
    raises rather than being reported. Returns the resolved ids in id order.
    """
    if bool(title) == bool(title_prefix):
        raise NeedFixValidationError("exactly one of title or title_prefix is required")
    if not description:
        raise NeedFixValidationError("description is required")
    detail = dict(evidence or {})
    if len(json.dumps(detail).encode("utf-8")) > MAX_EVIDENCE_BYTES:
        raise NeedFixValidationError("evidence payload exceeds bounded size")
    if not _db_path(repo_root).is_file():
        return []
    signal = {
        "title": title, "title_prefix": title_prefix,
        "description": description, "scope": scope,
    }
    conn = _connect(repo_root)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'needfix'"
        ).fetchone()
        # Read before locking: a healthy signal, the common case, matches nothing.
        if has_table is None or not _cleared_signal_rows(conn, **signal):
            return []
        conn.execute("BEGIN IMMEDIATE")
        try:
            resolved: list[str] = []
            resolved_keys: set[str] = set()
            now = _utcnow_iso()
            for row in _cleared_signal_rows(conn, **signal):
                if row["dedupe_key"] in resolved_keys:
                    continue
                cur = conn.execute(
                    "UPDATE needfix SET status = 'resolved', updated_at = ?, resolved_at = ? "
                    "WHERE id = ? AND status = ?",
                    (now, now, row["id"], row["status"]),
                )
                if cur.rowcount != 1:
                    raise NeedFixConflictError(
                        f"needfix {row['id']} resolve from {row['status']!r} did not land; "
                        "refusing to report it resolved"
                    )
                _record_event(conn, row["id"], SIGNAL_CLEARED_EVENT, {
                    "prior_status": row["status"], "evidence": detail,
                })
                resolved_keys.add(row["dedupe_key"])
                resolved.append(row["id"])
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return resolved
    finally:
        conn.close()


_ORPHAN_RECONCILE_ELIGIBLE_STATUSES: tuple[str, ...] = ("task_created", "task_planned")

# Card statuses whose closure the store cannot attribute to a verified
# acceptance flow -- ``close_for_accepted_task`` only ever fires for canonical
# status "accepted". Deliberately narrower than ``CLOSED_CARD_STATUSES``: a
# directly-created merge/multi-finding card permanently (and correctly) hides
# its referenced NeedFix records while canonical status "finished", by design
# (see the explicit-reference link route in ``reconcile_unlinked_needfix``),
# so only "archived" -- a closure no accept or merge-card flow ever produces
# -- is reconciled here.
_CLOSED_WITHOUT_ACCEPTANCE_CARD_STATUSES: frozenset[str] = frozenset(("archived",))


def _card_accepted_outcome_evidence(
    repo_root: str | Path, task_id: str
) -> str | None:
    """Return a bounded evidence ref when ``task_id`` has a verifiable
    accepted outcome recorded independently of the live ``tasks`` row -- an
    ``accept_review`` receipt in its durable task events, or an ``accepted``
    learning-commit judgement -- else ``None``. Fails closed: any read error
    here is treated as no evidence, never as a positive signal.
    """
    try:
        from aiworkhub import task_store  # lazy: avoid a hard import cycle

        events = task_store.get_task_events(repo_root, task_id)
    except Exception:
        events = []
    for event in events or ():
        if not isinstance(event, Mapping):
            continue
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            payload = event.get("detail")
        if not isinstance(payload, Mapping):
            raw = event.get("payload_json")
            if isinstance(raw, str):
                try:
                    payload = json.loads(raw)
                except (TypeError, ValueError):
                    payload = None
        if not isinstance(payload, Mapping):
            continue
        request_id = str(payload.get("request_id") or "")
        if accepted_outcome_receipt_is_well_formed(
            payload, task_id=task_id, request_id=request_id
        ):
            return f"accepted_receipt:{task_id}:{request_id}"

    try:
        from aiworkhub import learning_commit_store

        outcomes = learning_commit_store.read_card_outcomes(repo_root)
    except Exception:
        outcomes = {}
    entry = outcomes.get(task_id) if isinstance(outcomes, Mapping) else None
    if isinstance(entry, Mapping) and str(entry.get("outcome") or "") == "accepted":
        request_id = str(entry.get("request_id") or "")
        suffix = f":{request_id}" if request_id else ""
        return f"learning_commit:{task_id}{suffix}"
    return None


def _resolve_orphaned_conversion(
    repo_root: str | Path,
    needfix_id: str,
    *,
    prior_status: str,
    reason: str,
    evidence_ref: str,
) -> dict[str, Any] | None:
    """Resolve a task_created/task_planned NeedFix on verifiable evidence that
    its (vanished) linked card's fix already landed. A second,
    independently-gated direct writer straight to ``resolved`` -- same shape
    as :func:`resolve_from_commit_trailer` -- not a new edge in the guarded
    state machine (``VALID_TRANSITIONS`` is unchanged).
    """
    conn = _connect(repo_root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM needfix WHERE id = ?", (needfix_id,)
            ).fetchone()
            if row is None or row["status"] != prior_status:
                conn.rollback()
                return None
            evidence_refs = json.loads(row["evidence_refs_json"] or "[]")
            if evidence_ref not in evidence_refs:
                evidence_refs.append(evidence_ref)
            now = _utcnow_iso()
            cur = conn.execute(
                "UPDATE needfix SET status = 'resolved', updated_at = ?, "
                "resolved_at = ?, evidence_refs_json = ? "
                "WHERE id = ? AND status = ?",
                (now, now, json.dumps(evidence_refs), needfix_id, prior_status),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return None
            _record_event(conn, needfix_id, "orphaned_conversion_resolved", {
                "prior_status": prior_status,
                "reason": reason,
                "evidence_ref": evidence_ref,
            })
            updated = conn.execute(
                "SELECT * FROM needfix WHERE id = ?", (needfix_id,)
            ).fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return _row_to_dict(updated)
    finally:
        conn.close()


def _return_orphaned_conversion_to_accepted(
    repo_root: str | Path,
    needfix_id: str,
    *,
    prior_status: str,
    reason: str,
) -> dict[str, Any] | None:
    """Return a task_created/task_planned NeedFix to accepted when its linked
    card cannot verify the fix landed -- its card is gone, or archived without
    ever running the accepted-task closure. Clears ``converted_task_id`` so
    the stale link cannot immediately re-derive CLOSED on the very next read;
    a fresh ``convert_needfix`` may claim it again. Same independently-gated
    direct-writer shape as :func:`resolve_from_commit_trailer` -- not a new
    ``VALID_TRANSITIONS`` edge.
    """
    conn = _connect(repo_root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM needfix WHERE id = ?", (needfix_id,)
            ).fetchone()
            if row is None or row["status"] != prior_status:
                conn.rollback()
                return None
            now = _utcnow_iso()
            stored_generation = _validate_reopen_generation_value(
                row["reopen_generation"], needfix_id
            )
            new_generation = _authoritative_reopen_generation(conn, needfix_id) + 1
            cur = conn.execute(
                "UPDATE needfix SET status = 'accepted', updated_at = ?, "
                "converted_task_id = NULL, reopen_generation = ? "
                "WHERE id = ? AND status = ? AND reopen_generation = ?",
                (now, new_generation, needfix_id, prior_status, stored_generation),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return None
            _record_event(
                conn, needfix_id, REOPEN_EVENT_ORPHAN_RETURN,
                {"prior_status": prior_status, "reason": reason},
            )
            updated = conn.execute(
                "SELECT * FROM needfix WHERE id = ?", (needfix_id,)
            ).fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return _row_to_dict(updated)
    finally:
        conn.close()


def reconcile_orphaned_conversions(
    repo_root: str | Path,
    *,
    get_task_fn: Callable[[str], Mapping[str, Any] | None],
    canonical_status_fn: Callable[[Mapping[str, Any]], str],
) -> dict[str, Any]:
    """Reconcile task_created/task_planned NeedFix rows a linked card can no
    longer carry forward: a ``converted_task_id`` naming a card that no
    longer exists, or one whose card was archived without ever running the
    accepted-task closure. Resolved on verifiable evidence the fix landed
    anyway (an ``accept_review`` receipt or an accepted learning-commit
    judgement for that task id); otherwise returned to ``accepted`` so a
    manager can decide -- never left stranded in ``task_created`` forever.

    Idempotent and best-effort, same shape as :func:`reconcile_unlinked_needfix`:
    a per-record failure (a card lookup that raises, a lost race) leaves that
    record exactly as it was, to retry on the next read.
    """
    conn = _connect(repo_root)
    try:
        placeholders = ", ".join("?" for _ in _ORPHAN_RECONCILE_ELIGIBLE_STATUSES)
        # Only the columns this reconcile reads (NF-2026-02112); it runs on
        # every derived read, so whole rows with their bodies are never loaded.
        rows = conn.execute(
            "SELECT id, status, converted_task_id "
            f"FROM needfix WHERE status IN ({placeholders}) "
            "AND converted_task_id IS NOT NULL AND converted_task_id != '' "
            "ORDER BY created_at ASC",
            _ORPHAN_RECONCILE_ELIGIBLE_STATUSES,
        ).fetchall()
        records = [dict(r) for r in rows]
    finally:
        conn.close()

    resolved: list[dict[str, Any]] = []
    returned_to_accepted: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for record in records:
        nfid = str(record.get("id") or "").strip()
        converted_task_id = str(record.get("converted_task_id") or "").strip()
        prior_status = str(record.get("status") or "").strip()
        if (
            not nfid
            or not converted_task_id
            or prior_status not in _ORPHAN_RECONCILE_ELIGIBLE_STATUSES
        ):
            continue
        try:
            card = get_task_fn(converted_task_id)
        except Exception as exc:
            skipped.append({
                "needfix_id": nfid,
                "reason": f"get_task_failed:{type(exc).__name__}",
            })
            continue

        if card is None:
            evidence_ref = _card_accepted_outcome_evidence(repo_root, converted_task_id)
            if evidence_ref:
                updated = _resolve_orphaned_conversion(
                    repo_root, nfid, prior_status=prior_status,
                    reason="linked_card_missing", evidence_ref=evidence_ref,
                )
                if updated is not None:
                    resolved.append({
                        "needfix_id": nfid, "reason": "linked_card_missing",
                        "evidence_ref": evidence_ref,
                    })
                    continue
            updated = _return_orphaned_conversion_to_accepted(
                repo_root, nfid, prior_status=prior_status,
                reason="linked_card_missing",
            )
            if updated is not None:
                returned_to_accepted.append({
                    "needfix_id": nfid, "reason": "linked_card_missing",
                })
            continue

        try:
            card_status = canonical_status_fn(card)
        except Exception:
            skipped.append({"needfix_id": nfid, "reason": "canonical_status_failed"})
            continue
        if card_status in _CLOSED_WITHOUT_ACCEPTANCE_CARD_STATUSES:
            evidence_ref = _card_accepted_outcome_evidence(repo_root, converted_task_id)
            if evidence_ref:
                updated = _resolve_orphaned_conversion(
                    repo_root, nfid, prior_status=prior_status,
                    reason="linked_card_archived_accepted", evidence_ref=evidence_ref,
                )
                if updated is not None:
                    resolved.append({
                        "needfix_id": nfid, "reason": "linked_card_archived_accepted",
                        "evidence_ref": evidence_ref,
                    })
                    continue
            updated = _return_orphaned_conversion_to_accepted(
                repo_root, nfid, prior_status=prior_status,
                reason="linked_card_closed_unaccepted",
            )
            if updated is not None:
                returned_to_accepted.append({
                    "needfix_id": nfid, "reason": "linked_card_closed_unaccepted",
                })

    return {
        "total_candidates": len(records),
        "resolved": resolved,
        "resolved_count": len(resolved),
        "returned_to_accepted": returned_to_accepted,
        "returned_to_accepted_count": len(returned_to_accepted),
        "skipped": skipped,
        "skipped_count": len(skipped),
    }

def update_needfix(
    repo_root: str | Path,
    needfix_id: str,
    *,
    title: str | None = None,
    description: str | None = None,
    scope: str | None = None,
    kind: str | None = None,
    severity: str | None = None,
    tags: Sequence[str] | None = None,
    scope_files: Sequence[str] | None = None,
    scope_symbols: Sequence[str] | None = None,
    evidence: Mapping[str, Any] | None = None,
    evidence_refs: Sequence[str] | None = None,
    readiness_score: int | None = None,
    evidence_patch: Mapping[str, Any] | None = None,
    evidence_refs_add: Sequence[str] | None = None,
    evidence_refs_remove: Sequence[str] | None = None,
    tags_add: Sequence[str] | None = None,
    tags_remove: Sequence[str] | None = None,
    scope_files_add: Sequence[str] | None = None,
    scope_symbols_add: Sequence[str] | None = None,
    expected_updated_at: str | None = None,
    caused_by: Mapping[str, Any] | None = None,
    attribution_json: Mapping[str, Any] | None = None,
    repository_id: str = "",
    verify_accepted_outcome: Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
    fixes_signature: str | None = None,
) -> dict[str, Any]:
    """Update mutable fields. Blocked for transient/terminal statuses.

    ``None`` keeps a field; a whole value replaces it. That convention stopped
    at the object boundary: adding one measurement key to ``evidence`` meant
    re-sending the whole dict, and forgetting the copy destroyed every prior
    measurement (it happened; the auto-memory note records it). The ``*_patch``
    / ``*_add`` / ``*_remove`` parameters merge server-side against the row
    read inside this same connection; ``evidence`` stays an explicit full
    replace and is refused together with ``evidence_patch`` so a caller can
    never mean both. ``expected_updated_at`` is optimistic concurrency: when
    supplied it must equal the stored ``updated_at`` or the update is refused.

    ``caused_by`` is write-once causality, validated by ``validate_caused_by``
    against the canonical ``verify_accepted_outcome`` authority exactly as
    ``_insert`` does. Setting it on a row that carries none succeeds; re-sending
    the same identity is a no-op that does not even appear in
    ``fields_changed``; a *different* identity is refused with
    ``NeedFixConflictError``. Who caused a defect is evidence, and evidence that
    a later caller can quietly overwrite is not evidence. ``attribution_json``
    is a second write-once column with the same no-op/conflict semantics, for
    the verified-negative disposition ``validate_attribution_json`` produces.

    The returned row carries an ``update_receipt`` (``fields_changed``,
    ``event_id``, ``evidence_keys_after``) so the MCP wrapper can answer with
    a delta instead of echoing the row; the ``updated`` audit event records
    the same ``fields_changed`` plus the evidence sha256 before and after.
    """
    if evidence is not None and evidence_patch is not None:
        raise NeedFixValidationError(
            "evidence (full replace) and evidence_patch (merge) are mutually exclusive"
        )
    verified_cause: dict[str, Any] | None = None
    if caused_by is not None:
        if verify_accepted_outcome is None:
            raise NeedFixValidationError(
                "caused_by requires canonical accepted-outcome verification"
            )
        verified_cause = validate_caused_by(
            caused_by,
            repository_id=repository_id,
            verify_accepted_outcome=verify_accepted_outcome,
        )
    verified_attribution: dict[str, Any] | None = None
    if attribution_json is not None:
        verified_attribution = validate_attribution_json(attribution_json)
    verified_fixes_signature: str | None = None
    if fixes_signature is not None:
        from . import infra_blocked

        try:
            verified_fixes_signature = infra_blocked.validate_fixes_signature(fixes_signature)
        except ValueError as exc:
            raise NeedFixValidationError(str(exc)) from exc
    conn = _connect(repo_root)
    try:
        if (
            verified_cause is not None
            or verified_attribution is not None
            or verified_fixes_signature is not None
        ):
            # The same guarantee ``_insert`` gives before it writes a cause: the
            # column the schema migration adds has to actually exist first.
            _ensure_schema(conn)
        row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        if row is None:
            raise NeedFixNotFoundError(needfix_id)
        if row["status"] in ("converting",):
            raise NeedFixConflictError(
                f"cannot update needfix {needfix_id} in transient status {row['status']!r}"
            )
        if expected_updated_at is not None and str(expected_updated_at) != str(row["updated_at"]):
            raise NeedFixConflictError(
                f"needfix_update_stale: expected_updated_at={expected_updated_at!r} "
                f"current_updated_at={row['updated_at']!r}"
            )
        stored_cause = (
            json.loads(row["caused_by_json"])
            if "caused_by_json" in row.keys() and row["caused_by_json"]
            else None
        )
        cause_changed = verified_cause is not None and stored_cause != verified_cause
        if cause_changed and stored_cause is not None:
            raise NeedFixConflictError(
                f"needfix {needfix_id} already records a different caused_by identity; "
                "refusing to rewrite causality"
            )
        stored_attribution = (
            json.loads(row["attribution_json"])
            if "attribution_json" in row.keys() and row["attribution_json"]
            else None
        )
        attribution_changed = (
            verified_attribution is not None and stored_attribution != verified_attribution
        )
        if attribution_changed and stored_attribution is not None:
            raise NeedFixConflictError(
                f"needfix {needfix_id} already records a different attribution_json disposition; "
                "refusing to rewrite attribution"
            )
        stored_fixes_signature = (
            str(row["fixes_signature"] or "") if "fixes_signature" in row.keys() else ""
        )
        fixes_signature_changed = (
            verified_fixes_signature is not None
            and verified_fixes_signature != stored_fixes_signature
        )
        if kind is not None and kind not in KINDS:
            raise NeedFixValidationError(f"invalid kind: {kind!r}; valid: {KINDS}")
        if severity is not None and severity not in SEVERITIES:
            raise NeedFixValidationError(f"invalid severity: {severity!r}; valid: {SEVERITIES}")
        if readiness_score is not None and (readiness_score < 0 or readiness_score > 100):
            raise NeedFixValidationError("readiness_score must be 0-100")

        def _list_edit(
            current_json: str,
            replace: Sequence[str] | None,
            add: Sequence[str] | None,
            remove: Sequence[str] | None,
        ) -> list[str]:
            items = list(replace) if replace is not None else list(json.loads(current_json or "[]"))
            for value in list(add or []):
                if value not in items:
                    items.append(value)
            if remove:
                drop = set(remove)
                items = [value for value in items if value not in drop]
            return items

        old_evidence = json.loads(row["evidence_json"] or "{}")
        if evidence is not None:
            new_evidence_obj: dict[str, Any] = dict(evidence)
        elif evidence_patch is not None:
            new_evidence_obj = merge_patch(old_evidence, evidence_patch)
        else:
            new_evidence_obj = old_evidence
        if len(json.dumps(new_evidence_obj).encode("utf-8")) > MAX_EVIDENCE_BYTES:
            raise NeedFixValidationError("evidence payload exceeds bounded size")

        new_values: dict[str, Any] = {
            "title": title if title is not None else row["title"],
            "description": description if description is not None else row["description"],
            "kind": kind if kind is not None else row["kind"],
            "severity": severity if severity is not None else row["severity"],
            "tags_json": json.dumps(_list_edit(row["tags_json"], tags, tags_add, tags_remove)),
            "scope": scope if scope is not None else row["scope"],
            "scope_files_json": json.dumps(
                _list_edit(row["scope_files_json"], scope_files, scope_files_add, None)
            ),
            "scope_symbols_json": json.dumps(
                _list_edit(row["scope_symbols_json"], scope_symbols, scope_symbols_add, None)
            ),
            "evidence_json": json.dumps(new_evidence_obj),
            "evidence_refs_json": json.dumps(
                _list_edit(
                    row["evidence_refs_json"], evidence_refs, evidence_refs_add, evidence_refs_remove
                )
            ),
            "readiness_score": readiness_score if readiness_score is not None else row["readiness_score"],
        }
        # Compare the stored representation, not the caller's arguments: a
        # value re-sent unchanged is not a change, and a patch that only
        # re-states existing keys is not one either.
        public_name = {
            "tags_json": "tags",
            "scope_files_json": "scope_files",
            "scope_symbols_json": "scope_symbols",
            "evidence_json": "evidence",
            "evidence_refs_json": "evidence_refs",
        }
        def _stored_changed(column: str, value: Any) -> bool:
            if not column.endswith("_json"):
                return value != row[column]
            empty = "{}" if column == "evidence_json" else "[]"
            new = json.loads(value) if isinstance(value, str) else value
            return new != json.loads(row[column] or empty)

        def _judged(value: Any) -> Any:
            # A str is judged as written. Anything else (a list or dict a caller passed
            # where text or a *_json column was expected) is judged on its own strings
            # AND on its serialized JSON text, the form such a column would store.
            if isinstance(value, str):
                return value
            return (value, json.dumps(value, default=str))

        fields_changed = [
            public_name.get(column, column)
            for column, value in new_values.items()
            if _stored_changed(column, value)
        ]
        # Refused before the row is written (NF-2026-02512). Only the columns this call
        # changes are judged, so an unrelated update of a not-yet-scrubbed row still lands.
        _refuse_private_names(private_names.refusal(repo_root, "needfix", {
            column: _judged(value)
            for column, value in new_values.items()
            if value is not None and _stored_changed(column, value)
        }))
        if cause_changed:
            fields_changed.append("caused_by")
        if attribution_changed:
            fields_changed.append("attribution_json")
        if fixes_signature_changed:
            fields_changed.append("fixes_signature")

        def _sha(text: str) -> str:
            return hashlib.sha256(text.encode("utf-8")).hexdigest()

        conn.execute(
            """UPDATE needfix SET title = ?, description = ?, kind = ?, severity = ?,
            tags_json = ?, scope = ?, scope_files_json = ?, scope_symbols_json = ?,
            evidence_json = ?, evidence_refs_json = ?, readiness_score = ?,
            updated_at = ? WHERE id = ?""",
            (
                new_values["title"], new_values["description"], new_values["kind"],
                new_values["severity"], new_values["tags_json"], new_values["scope"],
                new_values["scope_files_json"], new_values["scope_symbols_json"],
                new_values["evidence_json"], new_values["evidence_refs_json"],
                new_values["readiness_score"], _utcnow_iso(), needfix_id,
            ),
        )
        if cause_changed:
            conn.execute(
                "UPDATE needfix SET caused_by_json = ? WHERE id = ?",
                (json.dumps(verified_cause, sort_keys=True), needfix_id),
            )
        if attribution_changed:
            conn.execute(
                "UPDATE needfix SET attribution_json = ? WHERE id = ?",
                (json.dumps(verified_attribution, sort_keys=True), needfix_id),
            )
        if fixes_signature_changed:
            conn.execute(
                "UPDATE needfix SET fixes_signature = ? WHERE id = ?",
                (verified_fixes_signature or None, needfix_id),
            )
        event_id = _record_event(
            conn,
            needfix_id,
            "updated",
            {
                "fields_updated": bool(fields_changed),
                "fields_changed": fields_changed,
                "evidence_sha256_before": _sha(json.dumps(old_evidence, sort_keys=True)),
                "evidence_sha256_after": _sha(json.dumps(new_evidence_obj, sort_keys=True)),
                "evidence_mode": (
                    "replace" if evidence is not None
                    else "merge_patch" if evidence_patch is not None
                    else "unchanged"
                ),
                "expected_updated_at": expected_updated_at,
            },
        )
        updated = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        result = _row_to_dict(updated)
        result["update_receipt"] = {
            "fields_changed": fields_changed,
            "event_id": event_id,
            "evidence_keys_after": sorted(str(key) for key in new_evidence_obj),
            "updated_at": result["updated_at"],
        }
        return result
    finally:
        conn.close()

def archive_needfix(
    repo_root: str | Path, needfix_id: str, *, reason: str | None = None
) -> dict[str, Any]:
    conn = _connect(repo_root)
    try:
        row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        if row is None:
            raise NeedFixNotFoundError(needfix_id)
        if row["status"] == "converting":
            raise NeedFixConflictError(f"cannot archive needfix {needfix_id} while converting")
        if row["status"] == "archived":
            return _row_to_dict(row)
        prior = row["status"]
        conn.execute(
            "UPDATE needfix SET status = 'archived', archived_at = ?, updated_at = ? WHERE id = ?",
            (_utcnow_iso(), _utcnow_iso(), needfix_id),
        )
        _record_event(conn, needfix_id, "archived", {"reason": reason, "prior_status": prior})
        updated = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        return _row_to_dict(updated)
    finally:
        conn.close()


def restore_needfix(
    repo_root: str | Path,
    needfix_id: str,
    *,
    target_status: str = "captured",
) -> dict[str, Any]:
    """Restore an archived NeedFix to an active non-terminal status."""
    if target_status not in ("captured", "triaged", "accepted", "deferred"):
        raise NeedFixValidationError(
            f"restore target_status must be captured|triaged|accepted|deferred, got {target_status!r}"
        )
    conn = _connect(repo_root)
    try:
        row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        if row is None:
            raise NeedFixNotFoundError(needfix_id)
        if row["status"] != "archived":
            raise NeedFixConflictError(f"needfix {needfix_id} is not archived (currently {row['status']!r})")
        conn.execute(
            "UPDATE needfix SET status = ?, archived_at = NULL, updated_at = ? WHERE id = ?",
            (target_status, _utcnow_iso(), needfix_id),
        )
        _record_event(conn, needfix_id, "restored", {"target_status": target_status})
        updated = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        return _row_to_dict(updated)
    finally:
        conn.close()


def purge_needfix(
    repo_root: str | Path, needfix_id: str, *, audit_reason: str
) -> dict[str, Any]:
    """Hard delete -- only ever audited and only for already-archived rows."""

    if not audit_reason:
        raise NeedFixValidationError("audit_reason is required for purge")
    conn = _connect(repo_root)
    try:
        row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        if row is None:
            raise NeedFixNotFoundError(needfix_id)
        if row["status"] != "archived":
            raise NeedFixConflictError("only archived needfix rows may be purged")
        snapshot = _row_to_dict(row)
        _record_event(conn, needfix_id, "purged", {"audit_reason": audit_reason, "snapshot": snapshot})
        conn.execute("DELETE FROM needfix WHERE id = ?", (needfix_id,))
        return {"id": needfix_id, "purged": True, "audit_snapshot": snapshot}
    finally:
        conn.close()


def count_needfix(
    repo_root: str | Path,
    *,
    status: str | None = None,
    kind: str | None = None,
    severity: str | None = None,
    include_archived: bool = False,
    get_task_fn: Callable[[str], Mapping[str, Any] | None] | None = None,
    canonical_status_fn: Callable[[Mapping[str, Any]], str] | None = None,
    active_only: bool = False,
    work_state: str | None = None,
    query: str = "",
) -> int:
    """Count records; agrees with ``list_needfix`` on the ACTIVE definition.

    Without derivation this counts raw store rows exactly as before. With both
    ``get_task_fn`` and ``canonical_status_fn`` plus ``active_only=True`` it
    counts only records whose derived state is ACTIVE -- the same set that
    ``list_needfix(..., active_only=True)`` returns. ``include_archived``
    mirrors ``list_needfix``'s own filter exactly (honoured only when no
    explicit ``status`` is given), so the count and the list scan the same
    candidate set under every filter the listing honours. See
    ``ACTIVE_STATE_DEFINITION``. ``work_state`` and ``query`` narrow the set
    exactly as they narrow ``list_needfix``.
    """
    derive = _check_derive_args(get_task_fn, canonical_status_fn, active_only, work_state)
    conn = _connect(repo_root)
    try:
        where, params = _needfix_filter(
            status=status,
            kind=kind,
            severity=severity,
            include_archived=include_archived,
            query=query,
        )
        if derive and (active_only or work_state is not None):
            # Narrow derivation columns only (NF-2026-02112): the count never
            # needs a description/evidence body.
            return len(
                _active_derivations(
                    conn,
                    where,
                    params,
                    get_task_fn,
                    canonical_status_fn,
                    active_only=active_only,
                    work_state=work_state,
                )
            )
        row = conn.execute(f"SELECT COUNT(*) AS n FROM needfix {where}", params).fetchone()
        return int(row["n"])
    finally:
        conn.close()


def _count_rows(conn: sqlite3.Connection, where: str, params: Sequence[Any]) -> int:
    row = conn.execute(f"SELECT COUNT(*) AS n FROM needfix {where}", params).fetchone()
    return int(row["n"])


def _raw_total_rows(repo_root: str | Path) -> int:
    """Total rows in the store, including archived -- the pre-fix table size."""
    conn = _connect(repo_root)
    try:
        return _count_rows(conn, "", ())
    finally:
        conn.close()


def list_active_needfix(
    repo_root: str | Path,
    *,
    get_task_fn: Callable[[str], Mapping[str, Any] | None],
    canonical_status_fn: Callable[[Mapping[str, Any]], str],
    include_archived: bool = False,
    limit: int = DEFAULT_LIST_LIMIT,
    offset: int = 0,
    order_by: str = "created_at",
    order_dir: str = "DESC",
    work_state: str | None = None,
    query: str = "",
) -> dict[str, Any]:
    """Read-time ACTIVE view derived from each linked card's current status.

    Returns a report object whose ``definition`` states the active rule,
    whose ``items`` are the requested bounded page of active records, and
    whose ``count`` is the full active total computed independently of
    pagination (equal to ``count_active_needfix`` at every store size). There
    is no background synchronisation, daemon or repair step: state is
    re-derived on every read and self-heals when a card status changes.

    The active set is derived ONCE per call (NF-2026-02112): one ordered pass
    over the narrow derivation columns yields both the full ``count`` and the
    page, and full rows are read only for the page's ids -- so the memory a
    read holds is bounded by the page, not by every row's bodies. The pass
    honours exactly the filter ``list_needfix``/``count_needfix`` apply,
    ``include_archived`` included, inside one read snapshot.

    Every item carries ``work_state`` and its live linked card
    (``linked_card_id``/``linked_card_status``). ``work_state`` and ``query``
    (case-insensitive id/title substring) narrow the set BEFORE paging, so
    ``count`` is the full filtered total; both default to no filter.
    """
    bounded_limit, order_by, order_dir = _list_window(limit, order_by, order_dir)
    if work_state is not None:
        _check_work_state(work_state)
    start = max(0, int(offset))
    where, params = _needfix_filter(include_archived=include_archived, query=query)
    conn = _connect(repo_root)
    try:
        with _read_snapshot(conn):
            active = _active_derivations(
                conn,
                where,
                params,
                get_task_fn,
                canonical_status_fn,
                order_sql=f" ORDER BY {order_by} {order_dir}",
                work_state=work_state,
            )
            items = _decorated_page(conn, active[start:start + bounded_limit])
            raw_total = _count_rows(conn, "", ())
            before = _count_rows(conn, *_needfix_filter())
    finally:
        conn.close()
    active_count = len(active)
    return {
        "definition": ACTIVE_STATE_DEFINITION,
        "derivation": "read_time_from_linked_card",
        "no_synchronisation": True,
        "raw_total": raw_total,
        "before": before,
        "after": active_count,
        "count": active_count,
        "items": items,
    }


def count_active_needfix(
    repo_root: str | Path,
    *,
    get_task_fn: Callable[[str], Mapping[str, Any] | None],
    canonical_status_fn: Callable[[Mapping[str, Any]], str],
) -> dict[str, Any]:
    """Count of ACTIVE records, stated with the same definition as the list.

    ``count_needfix`` and ``list_needfix`` agree on this exact definition. The
    count here is the full total, computed independently of pagination, and
    equals ``list_active_needfix(...)["count"]`` at every store size.
    """
    active_count = count_needfix(
        repo_root,
        get_task_fn=get_task_fn,
        canonical_status_fn=canonical_status_fn,
        active_only=True,
    )
    return {
        "definition": ACTIVE_STATE_DEFINITION,
        "derivation": "read_time_from_linked_card",
        "no_synchronisation": True,
        "raw_total": _raw_total_rows(repo_root),
        "before": count_needfix(repo_root),
        "after": active_count,
        "count": active_count,
    }


def work_state_breakdown(
    repo_root: str | Path,
    *,
    get_task_fn: Callable[[str], Mapping[str, Any] | None],
    canonical_status_fn: Callable[[Mapping[str, Any]], str],
    status: str | None = None,
    kind: str | None = None,
    severity: str | None = None,
    include_archived: bool = False,
) -> dict[str, Any]:
    """Break one candidate set down by work state and own status in ONE pass.

    The candidate rows are exactly those ``count_needfix`` scans under the same
    filters. ``by_work_state`` (every work state, zeros included) and
    ``by_status`` each partition them, so both sum to ``total``;
    ``active_count`` is the ACTIVE rows among them and always equals the sum
    of ``by_work_state`` over ``ACTIVE_WORK_STATES``. It is the same narrow
    derivation pass the active count runs: no per-row query and no card lookup
    beyond the one ``derive_active_state`` already makes.
    """
    where, params = _needfix_filter(
        status=status, kind=kind, severity=severity, include_archived=include_archived
    )
    conn = _connect(repo_root)
    try:
        rows = _active_derivations(
            conn, where, params, get_task_fn, canonical_status_fn, active_only=False
        )
    finally:
        conn.close()
    by_work_state = dict.fromkeys(WORK_STATES, 0)
    by_status: dict[str, int] = {}
    for _needfix_id, derived in rows:
        by_work_state[derived["work_state"]] += 1
        own_status = str(derived["needfix_status"] or "")
        by_status[own_status] = by_status.get(own_status, 0) + 1
    return {
        "active_count": sum(by_work_state[state] for state in ACTIVE_WORK_STATES),
        "total": len(rows),
        "by_work_state": by_work_state,
        "by_status": dict(sorted(by_status.items())),
        "work_state_definition": WORK_STATE_DEFINITION,
    }


def _status_counts(repo_root: str | Path, where: str, params: Sequence[Any]) -> dict[str, int]:
    conn = _connect(repo_root)
    try:
        rows = conn.execute(
            f"SELECT status, COUNT(*) AS n FROM needfix {where} GROUP BY status ORDER BY status",
            params,
        ).fetchall()
    finally:
        conn.close()
    return {str(row["status"] or ""): int(row["n"]) for row in rows}


def _operator_hooks(
    repo: Path, include_archived: bool
) -> tuple[dict[str, Any] | None, str | None]:
    """The canonical task-store hooks the operator doors derive with.

    Resolved, and the read-time reconciliation run, by the very function
    ``needfix_ingest.list_active``/``count_active`` use, so a query-filtered
    list or a breakdown sees the same candidate set as the plain list/count.
    Imported lazily: ``needfix_ingest`` imports this module.
    """
    from . import needfix_ingest

    return needfix_ingest._derive_active_surface(repo, include_archived=include_archived)


def operator_list_active(
    repo_root: str | Path,
    *,
    query: str,
    include_archived: bool = False,
    limit: int = DEFAULT_LIST_LIMIT,
    offset: int = 0,
    order_by: str = "created_at",
    order_dir: str = "DESC",
) -> dict[str, Any]:
    """``needfix_list(query=...)``'s derived door: the active listing narrowed by ``query``.

    Same hooks, reconciliation and report keys as ``needfix_ingest.list_active``;
    ``query`` (case-insensitive id/title substring) applies BEFORE paging, so
    ``count`` is the full filtered active total. With no ready task store the
    report is ``derived=False`` with the raw query-filtered rows, never passed
    off as an authoritative active set.
    """
    repo = Path(repo_root).resolve()
    hooks, underived_reason = _operator_hooks(repo, include_archived)
    window = {
        "include_archived": include_archived,
        "limit": limit,
        "offset": offset,
        "order_by": order_by,
        "order_dir": order_dir,
        "query": query,
    }
    if hooks is None:
        return {
            "derived": False,
            "underived_reason": underived_reason,
            "definition": ACTIVE_STATE_DEFINITION,
            "count": None,
            "items": list_needfix(repo, **window),
            "terminal_artifacts_excluded": [],
            "terminal_artifacts_excluded_count": 0,
        }
    report = list_active_needfix(
        repo,
        get_task_fn=hooks["get_task_fn"],
        canonical_status_fn=hooks["canonical_status_fn"],
        **window,
    )
    report["derived"] = True
    report["underived_reason"] = None
    report["terminal_artifacts_excluded"] = hooks["excluded"]
    report["terminal_artifacts_excluded_count"] = len(hooks["excluded_ids"])
    return report


def operator_count_breakdown(
    repo_root: str | Path,
    *,
    status: str | None = None,
    kind: str | None = None,
    severity: str | None = None,
) -> dict[str, Any]:
    """``needfix_count(breakdown=true)``: ``{count, by_work_state, by_status}``.

    ``count`` is the number plain ``needfix_count`` returns for the same
    arguments: the derived active count without filters, the raw row count
    with an explicit status/kind/severity filter. ``by_work_state`` and
    ``by_status`` partition that same candidate set (every non-archived row,
    or the filtered rows); without filters the ``ACTIVE_WORK_STATES`` entries
    sum to ``count``. With no ready task store ``by_work_state`` is None and
    ``underived_reason`` names why.
    """
    repo = Path(repo_root).resolve()
    explicit = status is not None or kind is not None or severity is not None
    hooks, underived_reason = _operator_hooks(repo, False)
    if hooks is None:
        by_status = _status_counts(
            repo, *_needfix_filter(status=status, kind=kind, severity=severity)
        )
        return {
            "count": sum(by_status.values()),
            "by_work_state": None,
            "by_status": by_status,
            "derived": False,
            "underived_reason": RAW_FILTER_UNDERIVED_REASON if explicit else underived_reason,
        }
    report = work_state_breakdown(
        repo,
        get_task_fn=hooks["get_task_fn"],
        canonical_status_fn=hooks["canonical_status_fn"],
        status=status,
        kind=kind,
        severity=severity,
    )
    return {
        "count": report["total"] if explicit else report["active_count"],
        "by_work_state": report["by_work_state"],
        "by_status": report["by_status"],
        "derived": not explicit,
        "underived_reason": RAW_FILTER_UNDERIVED_REASON if explicit else None,
    }


def query_paged(
    fetch_page: Callable[[int, int], Sequence[Mapping[str, Any]]],
    *,
    query: str,
    limit: int,
    offset: int,
    max_limit: int = MAX_LIST_LIMIT,
) -> Any:
    """Apply the id/title ``query`` BEFORE ``limit``/``offset`` over a SQL-paging store.

    ``fetch_page(limit, offset)`` is the store's own bounded page read. With an
    empty query this returns exactly ``fetch_page(limit, offset)``. Otherwise it
    walks the store in ``max_limit`` pages from offset 0, keeps the rows
    matching ``query`` (the same case-insensitive substring rule as
    ``list_needfix``), and stops once ``offset + limit`` matches are found or
    the store is exhausted, so paging is over the filtered set.
    """
    needle = _normalized_query(query)
    if not needle:
        return fetch_page(limit, offset)
    bounded_limit = max(1, min(int(limit), max_limit))
    start = max(0, int(offset))
    matched: list[Mapping[str, Any]] = []
    scanned = 0
    while len(matched) < start + bounded_limit:
        page = fetch_page(max_limit, scanned)
        if not page:
            break
        scanned += len(page)
        matched.extend(row for row in page if _record_matches(row, needle))
    return matched[start:start + bounded_limit]


def list_events(
    repo_root: str | Path, needfix_id: str, *, limit: int = DEFAULT_LIST_LIMIT
) -> list[dict[str, Any]]:
    bounded_limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    conn = _connect(repo_root)
    try:
        rows = conn.execute(
            "SELECT * FROM needfix_events WHERE needfix_id = ? ORDER BY seq DESC LIMIT ?",
            (needfix_id, bounded_limit),
        ).fetchall()
        return [
            {
                "seq": r["seq"],
                "needfix_id": r["needfix_id"],
                "event": r["event"],
                "detail": json.loads(r["detail_json"] or "{}"),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
    finally:
        conn.close()


def _signed_task_plan(card: Mapping[str, Any]) -> dict[str, Any]:
    """Project an executable conversion card onto fields convert accepts.

    ``task_id`` is system-minted and is not a signed plan field, so it must
    not be inside the reusable ``task_plan``. Convert regenerates it before
    hashing the executable card; that digest stays stable for the same plan
    body.
    """
    return {
        key: value
        for key, value in card.items()
        if key in _TASK_PLAN_ALLOWED_FIELDS
    }


# The manager MCP tool that triages/accepts a NeedFix; conversion refusals and
# preview next_action name it. The dashboard webview keeps its own tool name.
TRANSITION_TOOL = "needfix_transition"
_TRANSITION_TOOL = TRANSITION_TOOL


def _conversion_refusal_reason(needfix_id: str, status: str) -> str:
    """Single source of the conversion refusal text shared by preview and convert."""
    rule = f"needfix {needfix_id} is {status!r} -- only status 'accepted' (or 'task_planned') converts"
    if status == "captured":
        return (
            f"{rule}; call {_TRANSITION_TOOL} action=triage first, "
            f"then {_TRANSITION_TOOL} action=accept"
        )
    if status == "triaged":
        return f"{rule}; call {_TRANSITION_TOOL} action=accept"
    return rule


def preview_convert(
    repo_root: str | Path, needfix_id: str, task_plan: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Read-only preview of what conversion would do. Never mutates state.

    Returns a commit-compatible ``task_plan`` containing exactly the fields
    ``validate_task_plan`` accepts, plus the deterministic ``plan_digest`` of
    the executable card conversion will submit. A caller passes that pair to
    convert with no rewrite. ``task_id`` is returned beside the plan when
    minted; convert regenerates it before the digest check.
    """

    row = get_needfix(repo_root, needfix_id)
    if row["status"] == "task_created":
        return {
            "needfix_id": needfix_id,
            "already_converted": True,
            "converted_task_id": row["converted_task_id"],
        }
    if row["status"] == "resolved":
        return {
            "needfix_id": needfix_id,
            "already_converted": True,
            "converted_task_id": row["converted_task_id"],
            "resolved": True,
        }
    promotable = _verified_manager_add_promotable(row)
    claimable = row["status"] in CLAIMABLE_STATUSES or promotable
    card, derived_fields = normalize_task_plan_with_derived(row, task_plan)
    input_refusal = _card_input_refusal_reason(repo_root, card)
    signed = _signed_task_plan(card)
    preview: dict[str, Any] = {
        "needfix_id": needfix_id,
        "already_converted": False,
        "claimable": claimable,
        "convertible": claimable and input_refusal is None,
        "current_status": row["status"],
        "auto_promote": row["status"] in ("captured", "triaged")
        and not promotable
        and _plan_supplies_scope(task_plan),
        "unverified": row["status"] in ("captured",) and not promotable,
        "triaged": row["status"] == "triaged" and not promotable,
        "task_plan": signed,
        "plan_digest": plan_digest(card),
        "derived_fields": derived_fields,
    }
    if not claimable:
        status_refusal = _conversion_refusal_reason(needfix_id, row["status"])
        preview["refusal_reason"] = (
            f"{status_refusal}; {input_refusal}"
            if input_refusal is not None
            else status_refusal
        )
        if row["status"] in ("captured", "triaged"):
            preview["next_action"] = {
                "tool": _TRANSITION_TOOL,
                "action": "triage" if row["status"] == "captured" else "accept",
            }
    elif input_refusal is not None:
        preview["refusal_reason"] = input_refusal
    minted_task_id = card.get("task_id")
    if isinstance(minted_task_id, str) and minted_task_id.strip():
        preview["task_id"] = minted_task_id
    return preview


def _card_input_refusal_reason(
    repo_root: str | Path, card: Mapping[str, Any]
) -> str | None:
    """Return the first refusal task creation or launch would raise, or None."""
    from . import quality_evidence, task_scope_contract, worker_workspace

    repo = Path(repo_root).resolve()
    try:
        allowed = tuple(
            worker_workspace._relative_repo_path(value)
            for value in (card.get("allowed_writes") or [])
        )
        worker_workspace._exact_required_card_inputs(repo, card, allowed)
        for command in card.get("validation") or []:
            if isinstance(command, str):
                worker_workspace._parse_validation_command_detailed(command)
    except worker_workspace.WorkspaceError as exc:
        return str(exc)
    # NF-2026-02403: refuse an invalid work_kind or validation_roles before auto-promotion, not at core task creation.
    try:
        quality_evidence.normalize_behavioral_contract(
            card.get("work_kind"),
            # NF-2026-03072: a host-commands-only card's roles align with host_commands.
            quality_evidence.behavioral_contract_rows(card),
            card.get("validation_roles"),
        )
    except ValueError as exc:
        return (
            f"{exc}: allowed work_kind values {', '.join(quality_evidence.WORK_KINDS)}; "
            f"allowed validation_roles {', '.join(quality_evidence.VALIDATION_ROLES)}"
        )
    if str(card.get("topic") or "").strip() == "quality_review":
        return (
            "reserved_topic:quality_review: this topic belongs to reviewer cards "
            "launched by aiworkhub_quality_reviewer_launch, not NeedFix cards"
        )
    route_refusal = _runner_route_refusal(repo, card.get("runner"))
    if route_refusal is not None:
        return route_refusal
    return task_scope_contract.creation_scope_reason(repo, dict(card))


def _runner_route_refusal(repo: Path, runner: Any) -> str | None:
    """Refuse a card runner that launch would refuse, naming the routes it means.

    Launch (``process_launcher.validate_workforce_identity``) refuses a runner
    that is absent from the canonical workforce table and the catalog when
    ``core.create_time_runner_route_warnings`` flags it, and refuses every
    ``claude_*`` runner absent from the table (it pins a model on that family).
    The table and the catalog are the only registered identities; an unreadable
    catalog falls back to the table alone and never invents a refusal.
    """
    from . import core, process_launcher, workforce_catalog
    from .runner_topic_policy import canonical_runner_id

    identity = str(runner or "").strip()
    if not identity or identity == core.CODEX_RUNNER:
        return None
    table_runners = {route for route, _adapter in process_launcher._CANONICAL_WORKFORCE}
    try:
        catalog_runners = set(workforce_catalog.catalog_launch_identities(repo))
    except Exception:  # noqa: BLE001 - an unreadable catalog is table-only, never a refusal
        catalog_runners = set()
    if identity in table_runners or identity in catalog_runners:
        return None
    launch_refuses = bool(core.create_time_runner_route_warnings(identity)) or (
        identity.startswith("claude_") and identity != "claude"
    )
    if not launch_refuses:
        return None
    registered = table_runners | catalog_runners
    candidates = {
        route for route in registered if route.startswith((f"{identity}-", f"{identity}_"))
    }
    folded = canonical_runner_id(identity, sorted(registered))
    if folded is not None:
        candidates.add(folded)
    names = ",".join(sorted(candidates)) or "none"
    return f"runner_route_absent:runner={identity}:candidates={names}"


def default_task_card(needfix_snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Build the scope-derived base for an explicit task-conversion plan.

    Used only when the caller does not supply an explicit
    ``task_card_builder``. Scope (``allowed_writes``/``read_first``) comes
    solely from the NeedFix's own recorded ``scope_files`` -- never
    invented. A NeedFix with no recorded scope files converts to a
    read-only investigation base instead of an unscoped writable card.
    ``required_outputs`` is never inferred from scope files because scope may
    include unchanged evidence/supporting context. Consequently a writable
    conversion is complete only after the manager supplies an explicit
    ``required_outputs`` subset plus the workforce-selected ``runner`` and
    ``topic`` through ``task_plan``. Never sets ``max_live_tokens`` (uncapped
    unless the owner explicitly requests a cap).
    """
    needfix_id = needfix_snapshot["id"]
    scope_files = [
        str(item) for item in (needfix_snapshot.get("scope_files") or []) if str(item).strip()
    ]
    generation = needfix_snapshot.get("reopen_generation", 0)
    card: dict[str, Any] = {
        "task_id": successor_task_id(needfix_id, generation),
        "title": needfix_snapshot["title"],
        "objective": needfix_snapshot["description"],
        "acceptance": [f"Resolve NeedFix {needfix_id}: {needfix_snapshot['title']}"],
        "task_type": "code",
    }
    if scope_files:
        card["read_only"] = False
        card["allowed_writes"] = scope_files
        card["read_first"] = scope_files
        card["validation"] = ["git diff --check"]
    else:
        card["read_only"] = True
    return card


_TASK_PLAN_LIST_FIELDS: tuple[str, ...] = (
    "acceptance",
    "allowed_writes",
    "required_outputs",
    "forbidden",
    "validation",
    "validation_roles",
    "read_first",
    "immutable_inputs",
    "depends_on",
)
_TASK_PLAN_STR_FIELDS: tuple[str, ...] = (
    "title",
    "objective",
    "runner",
    "topic",
    "task_type",
    "priority",
    "work_kind",
    "risk_tier",
    "difficulty",
)
# NF-2026-03051: ``blind`` writes project_context.blind on the converted card.
_TASK_PLAN_BOOL_FIELDS: tuple[str, ...] = ("callback_required", "read_only", "blind")
_TASK_PLAN_INT_FIELDS: tuple[str, ...] = ("max_live_tokens",)
# NF-2026-02677: parsed by host_validation_stage.card_host_fields, not by the
# generic list/str checks, so they are the only non-generic allowed fields.
_TASK_PLAN_HOST_FIELDS: tuple[str, ...] = ("host_commands", "host_sweep")
# NF-2026-03041: parsed by host_heavy_slots.resource_class_fields, never by the
# generic str check, which would accept any string.
_TASK_PLAN_RESOURCE_CLASS_FIELD = "resource_class"
# NF-2026-03166: worker-tree fields task_create already accepts. materialize and
# checkout go through worker_materialize.validate_card_checkout; read_roots and
# deny_read are shape-checked here and re-validated against the repository root
# by create_task.
_TASK_PLAN_CHECKOUT_FIELDS: tuple[str, ...] = ("materialize", "checkout")
_TASK_PLAN_READ_SURFACE_FIELDS: tuple[str, ...] = ("read_roots", "deny_read")
_TASK_PLAN_ALLOWED_FIELDS: frozenset[str] = frozenset(
    _TASK_PLAN_LIST_FIELDS
    + _TASK_PLAN_STR_FIELDS
    + _TASK_PLAN_BOOL_FIELDS
    + _TASK_PLAN_INT_FIELDS
    + _TASK_PLAN_HOST_FIELDS
    + (_TASK_PLAN_RESOURCE_CLASS_FIELD,)
    + _TASK_PLAN_CHECKOUT_FIELDS
    + _TASK_PLAN_READ_SURFACE_FIELDS
)
_TASK_PLAN_ITEM_MAX_CHARS = 1000
_TASK_PLAN_TEXT_MAX_CHARS = 4000


def _require_plan_text(value: Any, name: str, limit: int) -> None:
    """Refuse a bad plan string naming its size, so one resend fixes it."""
    if not isinstance(value, str) or not value.strip():
        raise NeedFixValidationError(f"{name} must be a non-empty string")
    if len(value) > limit:
        raise NeedFixValidationError(
            f"{name} is {len(value)} characters; the limit is {limit}"
        )


def validate_task_plan(task_plan: Mapping[str, Any] | None) -> dict[str, Any]:
    """Strictly validate a caller-supplied JSON-compatible conversion plan.

    Fails closed on any unsupported field or wrong-typed value -- this is
    the only path by which a manager-authored plan can influence the
    executable card, so ambiguity here must never be guessed. ``task_id``
    is never an accepted field: it always stays ``needfix-{needfix_id}`` so
    retries and durable ``converted_task_id`` linkage stay stable.
    """
    if task_plan is None:
        return {}
    if not isinstance(task_plan, Mapping):
        raise NeedFixValidationError("task_plan must be a JSON object")
    unknown = set(task_plan.keys()) - _TASK_PLAN_ALLOWED_FIELDS
    if unknown:
        raise NeedFixValidationError(f"task_plan has unsupported fields: {sorted(unknown)}")
    validated: dict[str, Any] = {}
    for field in _TASK_PLAN_LIST_FIELDS:
        if field not in task_plan:
            continue
        value = task_plan[field]
        if not isinstance(value, list) or len(value) > 128:
            raise NeedFixValidationError(f"task_plan.{field} must be a bounded list of strings")
        items: list[str] = []
        for index, item in enumerate(value):
            _require_plan_text(item, f"task_plan.{field}[{index}]", _TASK_PLAN_ITEM_MAX_CHARS)
            items.append(item)
        validated[field] = items
    for field in _TASK_PLAN_STR_FIELDS:
        if field not in task_plan:
            continue
        value = task_plan[field]
        _require_plan_text(value, f"task_plan.{field}", _TASK_PLAN_TEXT_MAX_CHARS)
        validated[field] = value
    from . import task_templates

    _allowed_by_field = {
        "priority": task_templates.ALLOWED_PRIORITIES,
        "risk_tier": task_templates.ALLOWED_RISK_TIERS,
        "difficulty": task_templates.ALLOWED_DIFFICULTIES,
    }
    for field, allowed in _allowed_by_field.items():
        if field in validated and validated[field] not in allowed:
            raise NeedFixValidationError(
                f"task_plan.{field} {validated[field]!r} invalid; allowed: {list(allowed)}"
            )
    for field in _TASK_PLAN_BOOL_FIELDS:
        if field not in task_plan:
            continue
        value = task_plan[field]
        if not isinstance(value, bool):
            raise NeedFixValidationError(f"task_plan.{field} must be a boolean")
        validated[field] = value
    for field in _TASK_PLAN_INT_FIELDS:
        if field not in task_plan:
            continue
        value = task_plan[field]
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100_000_000:
            raise NeedFixValidationError(
                f"task_plan.{field} must be an int between 1 and 100000000"
            )
        validated[field] = value
    if any(field in task_plan for field in _TASK_PLAN_HOST_FIELDS):
        # NF-2026-02677: the SAME parser task_create uses, so a converted card
        # carries exactly the host_commands/host_sweep task_create would store.
        from .host_validation_stage import card_host_fields

        try:
            validated.update(
                card_host_fields(task_plan.get("host_commands"), task_plan.get("host_sweep"))
            )
        except ValueError as exc:
            raise NeedFixValidationError(
                f"task_plan host_commands/host_sweep invalid: {str(exc)[:240]}"
            ) from exc
    if _TASK_PLAN_RESOURCE_CLASS_FIELD in task_plan:
        # NF-2026-03041: the SAME vocabulary task_create uses ('benchmark' only).
        from .host_heavy_slots import resource_class_fields

        try:
            validated.update(resource_class_fields(task_plan[_TASK_PLAN_RESOURCE_CLASS_FIELD]))
        except ValueError as exc:
            raise NeedFixValidationError(
                f"task_plan.resource_class invalid: {str(exc)[:240]}"
            ) from exc
    if any(field in task_plan for field in _TASK_PLAN_CHECKOUT_FIELDS):
        # NF-2026-03166: the SAME parser task_create uses, so a converted card
        # carries exactly the materialize/checkout task_create would store.
        from .worker_materialize import card_checkout_fields, validate_card_checkout

        try:
            validated.update(
                card_checkout_fields(
                    *validate_card_checkout(task_plan.get("materialize"), task_plan.get("checkout"))
                )
            )
        except ValueError as exc:
            raise NeedFixValidationError(
                f"task_plan materialize/checkout invalid: {str(exc)[:240]}"
            ) from exc
    for field in _TASK_PLAN_READ_SURFACE_FIELDS:
        # Shape only: there is no repository root here, and create_task
        # re-validates both against the root (core_task_create read_surface).
        if field not in task_plan:
            continue
        value = task_plan[field]
        if not isinstance(value, list) or len(value) > 128:
            raise NeedFixValidationError(f"task_plan.{field} must be a bounded list of strings")
        for index, item in enumerate(value):
            _require_plan_text(item, f"task_plan.{field}[{index}]", _TASK_PLAN_ITEM_MAX_CHARS)
        validated[field] = list(value)
    return validated


# NF-2026-01920: the fillable shape errors that made 20-23% of
# needfix_preview_convert calls fail and be retried. Only these are
# coerced; every other unsupported field or wrong type still fails closed in
# ``validate_task_plan``.
TASK_PLAN_STRAY_KEYS = ("action", "task_id")
TASK_PLAN_STR_TO_LIST_FIELDS = ("acceptance",)
TASK_PLAN_FIELD_SYNONYMS = {
    "validation_commands": "validation",
    "acceptance_criteria": "acceptance",
}
TASK_PLAN_VALUE_SYNONYMS = {
    "priority": {
        "medium": "normal",
        "P0": "critical",
        "p0": "critical",
        "P1": "high",
        "p1": "high",
        "P2": "normal",
        "p2": "normal",
        "P3": "low",
        "p3": "low",
    },
    "difficulty": {
        "low": "bounded",
        "easy": "bounded",
        "small": "bounded",
        "medium": "standard",
        "normal": "standard",
        "moderate": "standard",
        "high": "complex",
        "hard": "complex",
        "large": "complex",
    },
    "work_kind": {"feature": "generic"},
}


def coerce_task_plan_shape(
    task_plan: Mapping[str, Any] | None,
) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    """Coerce a plan's known fillable shape errors before strict validation.

    Returns ``(plan, normalizations)``: ``acceptance`` given as one non-empty
    string becomes a one-item list, a known value synonym (priority
    ``medium``) its vocabulary word, and the stray keys ``action``/``task_id``
    (``task_id`` is never caller-controlled) are dropped with a warning. Each
    change is listed as ``{field, normalization[, warning]}`` in a fixed order
    so the same input always yields the same plan and the same list. A
    non-mapping plan is returned untouched for ``validate_task_plan`` to refuse.
    """
    if not isinstance(task_plan, Mapping):
        return task_plan, []
    plan = dict(task_plan)
    normalizations: list[dict[str, str]] = []
    for alias, field in TASK_PLAN_FIELD_SYNONYMS.items():
        # Rename only when the real field is absent; when both are present the
        # alias stays and validate_task_plan refuses it as an unknown field.
        if alias in plan and field not in plan:
            plan[field] = plan.pop(alias)
            normalizations.append({"field": alias, "normalization": f"renamed_to:{field}"})
    for field in TASK_PLAN_STR_TO_LIST_FIELDS:
        value = plan.get(field)
        if isinstance(value, str) and value.strip():
            plan[field] = [value]
            normalizations.append({"field": field, "normalization": "str_to_list"})
    for field, synonyms in TASK_PLAN_VALUE_SYNONYMS.items():
        value = plan.get(field)
        if isinstance(value, str) and value in synonyms:
            plan[field] = synonyms[value]
            normalizations.append({"field": field, "normalization": f"{value}->{synonyms[value]}"})
    for key in TASK_PLAN_STRAY_KEYS:
        if key in plan:
            del plan[key]
            normalizations.append({
                "field": key,
                "normalization": "dropped_stray_key",
                "warning": f"task_plan.{key} is not a plan field and was ignored",
            })
    return plan, normalizations


_DERIVED_TOPIC_MAX_CHARS = 48
_DERIVED_TOPIC_FALLBACK = "needfix"


def _topic_slug(text: Any) -> str:
    """Lowercase ``text``, collapse non-``[a-z0-9]`` runs to ``_``, bound and trim."""
    slug = re.sub(r"[^a-z0-9]+", "_", str(text or "").lower())
    return slug[:_DERIVED_TOPIC_MAX_CHARS].strip("_")


def _derived_topic(needfix_snapshot: Mapping[str, Any]) -> str:
    """Default launch topic: slug of the NeedFix scope, else of the title.

    The scope is free text, so it is slugified to always satisfy the topic
    grammar; an explicit ``task_plan.topic`` never reaches this function.
    """
    return (
        _topic_slug(needfix_snapshot.get("scope"))
        or _topic_slug(needfix_snapshot.get("title"))
        or _DERIVED_TOPIC_FALLBACK
    )


def _derived_required_outputs(allowed_writes: Sequence[str]) -> list[str]:
    """Default required outputs: allowed writes outside ``tests/``.

    When every allowed write is a test, all of them are required.
    """
    entries = [str(item) for item in allowed_writes if str(item).strip()]
    non_tests = [
        item
        for item in entries
        if not item.replace("\\", "/").lstrip("./").startswith("tests/")
    ]
    return non_tests or entries


def _derived_validation_roles(work_kind: Any, validation: Sequence[Any]) -> list[str]:
    """Default roles: one per validation row, bugfix rows cover both roles."""
    from . import quality_evidence

    if str(work_kind or "").strip().lower() == quality_evidence.WORK_KIND_BUGFIX:
        role = quality_evidence.VALIDATION_ROLE_SEPARATOR.join(
            (
                quality_evidence.VALIDATION_ROLE_REPRODUCTION,
                quality_evidence.VALIDATION_ROLE_REGRESSION,
            )
        )
    else:
        role = quality_evidence.VALIDATION_ROLE_REGRESSION
    return [role for _ in validation]


_OBJECTIVE_CONTINUES_LINE = "The contract continues in the acceptance items below."
# Same per-item bound validate_task_plan applies to every plan list entry.
_SPLIT_ITEM_MAX = 1000
_SPLIT_ITEMS_MAX = 128
_SENTENCE_END_PATTERN = r"[.!?](?=\s)"


def _cut_text(text: str, limit: int) -> tuple[str, str]:
    """Cut ``text`` into (leading part <= limit, rest) at the best boundary.

    Preference: paragraph break, line break, sentence end, space, else a hard
    cut at ``limit``. Only whitespace at the cut point is dropped.
    """
    if len(text) <= limit:
        return text, ""
    window = text[: limit + 1]
    cut = window.rfind("\n\n")
    if cut <= 0:
        cut = window.rfind("\n")
    if cut <= 0:
        import re

        ends = [
            m.end() for m in re.finditer(_SENTENCE_END_PATTERN, window) if m.end() <= limit
        ]
        cut = ends[-1] if ends else -1
    if cut <= 0:
        cut = window.rfind(" ")
    if cut <= 0:
        cut = limit
    head = text[:cut].rstrip()
    if not head:
        head = text[:limit]
        cut = limit
    return head, text[cut:].lstrip()


def _split_long_objective(description: str) -> tuple[str, list[str]]:
    """Split an over-long description into (objective, acceptance overflow items).

    Returns ``(description, [])`` unchanged when it fits the objective limit.
    """
    from . import task_templates

    limit = task_templates.MAX_OBJECTIVE_LENGTH
    if len(description) <= limit:
        return description, []
    suffix = "\n\n" + _OBJECTIVE_CONTINUES_LINE
    head, rest = _cut_text(description.strip(), limit - len(suffix))
    items: list[str] = []
    while rest:
        item, rest = _cut_text(rest, _SPLIT_ITEM_MAX)
        items.append(item)
    if len(items) > _SPLIT_ITEMS_MAX:
        raise NeedFixValidationError(
            f"needfix description needs {len(items)} acceptance items to split; "
            f"limit is {_SPLIT_ITEMS_MAX}; shorten it or pass an explicit objective"
        )
    return head + suffix, items


def normalize_task_plan_with_derived(
    needfix_snapshot: Mapping[str, Any], task_plan: Mapping[str, Any] | None = None
) -> tuple[dict[str, Any], list[str]]:
    """Build the normalized conversion card and name the fields derived for it.

    ``topic``, ``required_outputs`` and ``validation_roles`` are derived only
    when the plan omits them; an explicit value always wins unchanged and
    keeps every existing refusal. ``runner`` is never derived.
    """
    validated = validate_task_plan(task_plan)
    derived: list[str] = []
    # Report contradictory authority before missing routing fields so callers
    # get the most fundamental contract error first.
    if validated.get("read_only") is True and (
        validated.get("allowed_writes") or validated.get("required_outputs")
    ):
        raise NeedFixValidationError(
            "task_plan cannot combine read_only=True with a non-empty "
            "allowed_writes/required_outputs -- contradictory read/write intent"
        )
    if "runner" not in validated:
        raise NeedFixValidationError(
            "needfix conversion requires an explicit workforce launch contract; "
            "missing task_plan fields: ['runner']"
        )
    card = default_task_card(needfix_snapshot)
    for field, value in validated.items():
        card[field] = value
    if "objective" not in validated:
        split_objective, overflow = _split_long_objective(str(card.get("objective") or ""))
        if overflow:
            card["objective"] = split_objective
            card["acceptance"] = [*card.get("acceptance", []), *overflow]
            derived.append("objective_split")
    if "topic" not in validated:
        card["topic"] = _derived_topic(needfix_snapshot)
        derived.append("topic")
    if needfix_snapshot.get("kind") == "bug":
        card.setdefault("skill_task_family", "bugfix")

    # When the default card is read-only but the caller supplies
    # write-bearing fields without explicitly overriding read_only,
    # treat the write fields as an implicit read_only=False so the
    # returned card is never contradictory.
    user_set_read_only = "read_only" in validated
    if not user_set_read_only and card.get("read_only") and (
        card.get("allowed_writes") or card.get("required_outputs")
    ):
        card["read_only"] = False

    # If the caller explicitly set read_only=True, strip any write
    # fields that may have leaked from the default or the override
    # (the override case is already rejected above).
    if card.get("read_only") is True:
        card.pop("allowed_writes", None)
        card.pop("required_outputs", None)
        card.pop("validation", None)
        return card, derived
    if "required_outputs" not in validated and not card.get("required_outputs"):
        outputs = _derived_required_outputs(card.get("allowed_writes") or [])
        if outputs:
            card["required_outputs"] = outputs
            derived.append("required_outputs")
    if not card.get("required_outputs"):
        raise NeedFixValidationError(
            "writable needfix conversion requires explicit non-empty "
            "task_plan.required_outputs"
        )
    if "validation_roles" not in validated and card.get("validation"):
        card["validation_roles"] = _derived_validation_roles(
            card.get("work_kind"), card["validation"]
        )
        derived.append("validation_roles")
    return card, derived


def normalize_task_plan(
    needfix_snapshot: Mapping[str, Any], task_plan: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Build the exact normalized, executable conversion card for one NeedFix.

    ``task_plan`` (validated via ``validate_task_plan``) overrides the
    scope-derived defaults from ``default_task_card`` field by field; any
    field it omits keeps its scope-derived default. ``topic``,
    ``required_outputs`` and ``validation_roles`` that it omits are derived
    (see ``normalize_task_plan_with_derived``); ``runner`` is mandatory.
    ``task_id`` is never caller-controlled (always ``needfix-{needfix_id}``)
    and ``max_live_tokens`` is never inferred -- only a caller-supplied plan
    may set an explicit cap (uncapped otherwise).
    """
    return normalize_task_plan_with_derived(needfix_snapshot, task_plan)[0]

def plan_digest(card: Mapping[str, Any]) -> str:
    """Deterministic digest binding a preview to its exact confirmed card."""
    canonical = json.dumps(card, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Typed helpers for convert_needfix -- each handles one concern so the public
# conversion path is auditable and materially less branch-heavy without
# changing its fail-closed or idempotent behaviour.
# ---------------------------------------------------------------------------


def _check_already_converted(
    row: sqlite3.Row, needfix_id: str
) -> dict[str, Any] | None:
    """Idempotent short-circuit: return existing result or None if not yet converted."""
    if row["status"] == "task_created":
        return {
            "needfix_id": needfix_id,
            "converted_task_id": row["converted_task_id"],
            "already_converted": True,
        }
    if row["status"] == "resolved":
        return {
            "needfix_id": needfix_id,
            "converted_task_id": row["converted_task_id"],
            "already_converted": True,
            "resolved": True,
        }
    return None


_CONVERT_FROM_VERIFIED_MANAGER_ADD = "convert_from_verified_manager_add"


def _verified_manager_add_promotable(item: Mapping[str, Any]) -> bool:
    """True when a captured/triaged item may convert in one call.

    Only a manager-added item (provenance.origin == "manager_add") that is
    verified, and carries non-empty evidence and
    scope_files. Every other captured or triaged item keeps the existing gate.
    """
    if item.get("status") not in ("captured", "triaged"):
        return False
    provenance = item.get("provenance") or {}
    return (
        provenance.get("origin") == "manager_add"
        and provenance.get("verified") is True
        and bool(item.get("evidence"))
        and bool(item.get("scope_files"))
    )


_AUTO_PROMOTED_BY_CONVERT = "auto_promoted_by_convert"


def _plan_supplies_scope(task_plan: Mapping[str, Any] | None) -> bool:
    """True when the caller's own task_plan names non-empty allowed_writes."""
    if not isinstance(task_plan, Mapping):
        return False
    return bool(validate_task_plan(task_plan).get("allowed_writes"))


def _scoped_promotable(item: Mapping[str, Any], task_plan: Mapping[str, Any] | None) -> bool:
    """True when a captured or triaged item's own task_plan supplies its scope.

    The plan's allowed_writes is the scope, so evidence and scope_files are not
    required. Every other status keeps refusing exactly as before.
    """
    return item.get("status") in ("captured", "triaged") and _plan_supplies_scope(task_plan)


def promote_for_scoped_convert(
    repo_root: str | Path, needfix_id: str, task_plan: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Promote one captured or triaged NeedFix whose task_plan supplies its scope.

    Records the same triaged/accepted transitions as the manual path, with
    reason ``auto_promoted_by_convert``, in one short transaction. Nothing is
    written unless the row is captured or triaged and the plan names non-empty
    allowed_writes; any other row fails closed with NeedFixConflictError.
    """
    if not _plan_supplies_scope(task_plan):
        raise NeedFixValidationError(
            "auto-promotion needs a task_plan with non-empty allowed_writes"
        )
    conn = _connect(repo_root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        if row is None:
            raise NeedFixNotFoundError(needfix_id)
        item = _row_to_dict(row)
        if not _scoped_promotable(item, task_plan):
            raise NeedFixConflictError(_conversion_refusal_reason(needfix_id, item["status"]))
        detail: dict[str, Any] = {"reason": _AUTO_PROMOTED_BY_CONVERT}
        manager_identity = str((item.get("provenance") or {}).get("manager_identity") or "").strip()
        if manager_identity:
            detail["manager_identity"] = manager_identity
        if item["status"] == "captured":
            _apply_transition(conn, needfix_id, "triaged", "triaged", detail=detail)
        _apply_transition(conn, needfix_id, "accepted", "accepted", detail=detail)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "needfix_id": needfix_id,
        "status": "accepted",
        "prior_status": item["status"],
        "auto_promoted": True,
    }


def _validate_and_claim(
    conn: sqlite3.Connection, needfix_id: str, row: sqlite3.Row
) -> tuple[str, str, str, dict[str, Any]]:
    """Status guard + atomic claim.

    A verified manager_add captured or triaged item is promoted to accepted
    first. The implied triaged and accepted events, with the manager identity
    and reason ``convert_from_verified_manager_add``, commit in the same
    savepoint as the claim, so a refused or rolled-back claim leaves no
    promotion behind. Any other captured or triaged item raises
    NeedFixConflictError exactly as before.
    Returns ``(prior_status, claim_updated_at, conversion_claim_id, snapshot)``.
    """
    if row["status"] in ("captured", "triaged") and not _verified_manager_add_promotable(
        _row_to_dict(row)
    ):
        raise NeedFixConflictError(_conversion_refusal_reason(needfix_id, row["status"]))

    prior_status: str = row["status"]
    generation = _authoritative_reopen_generation(conn, needfix_id)
    claim_updated_at = _utcnow_iso()
    conversion_claim_id = uuid.uuid4().hex
    conn.execute("SAVEPOINT conversion_claim")
    try:
        if prior_status in ("captured", "triaged"):
            # Re-read inside the savepoint: the promotion must judge the row
            # it writes, not the snapshot read before the claim.
            fresh = _row_to_dict(
                conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
            )
            if not _verified_manager_add_promotable(fresh):
                raise NeedFixConflictError(_conversion_refusal_reason(needfix_id, fresh["status"]))
            detail = {
                "reason": _CONVERT_FROM_VERIFIED_MANAGER_ADD,
                "origin": "manager_add",
            }
            manager_identity = str((fresh.get("provenance") or {}).get("manager_identity") or "").strip()
            if manager_identity:
                detail["manager_identity"] = manager_identity
            if fresh["status"] == "captured":
                _apply_transition(conn, needfix_id, "triaged", "triaged", detail=detail)
            _apply_transition(conn, needfix_id, "accepted", "accepted", detail=detail)
            prior_status = "accepted"
        cur = conn.execute(
            "UPDATE needfix SET status = 'converting', updated_at = ?, conversion_claim_id = ? "
            "WHERE id = ? AND status IN ('accepted', 'task_planned')",
            (claim_updated_at, conversion_claim_id, needfix_id),
        )
        if cur.rowcount != 1:
            raise NeedFixConflictError(
                f"needfix {needfix_id} could not be claimed for conversion "
                f"(current status is {prior_status!r}, must be accepted or task_planned)"
            )
        _record_event(conn, needfix_id, "conversion_claimed", {
            "prior_status": prior_status, "conversion_claim_id": conversion_claim_id,
        })
    except Exception:
        conn.execute("ROLLBACK TO conversion_claim")
        conn.execute("RELEASE conversion_claim")
        raise
    conn.execute("RELEASE conversion_claim")
    needfix_snapshot = _row_to_dict(
        conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
    )
    needfix_snapshot["reopen_generation"] = generation
    return prior_status, claim_updated_at, conversion_claim_id, needfix_snapshot


def _resolve_conversion_card(
    needfix_snapshot: dict[str, Any],
    task_card_builder: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the executable conversion card from the snapshot."""
    if task_card_builder is not None:
        return dict(task_card_builder(needfix_snapshot))
    return default_task_card(needfix_snapshot)


def _normalize_create_task_receipt(result: Any, needfix_id: str) -> str:
    """Validate the canonical create_task_fn receipt and extract ``task_id``.

    Raises NeedFixError on malformed (non-Mapping), ambiguous (ok=True
    without a valid task_id), ok=False failure receipts, or receipts
    missing the boolean ``ok`` field entirely.  Returns the verified
    non-empty task_id string on success.
    """
    if not isinstance(result, Mapping):
        raise NeedFixError(
            "create_task_fn returned a malformed receipt "
            f"(expected a mapping, got {type(result).__name__})"
        )
    ok = result.get("ok")
    if ok is True:
        task_id = result.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise NeedFixError(
                "create_task_fn returned ok=True without a valid task_id "
                "-- ambiguous receipt"
            )
        return task_id
    if ok is False:
        reason = str(result.get("stderr") or result.get("error") or "unknown_error")[:500]
        raise NeedFixError(f"create_task_fn reported task creation failure: {reason}")
    raise NeedFixError(
        "create_task_fn returned a malformed receipt "
        "(missing boolean 'ok' field)"
    )


def _compensate_conversion_claim(
    repo_root: str | Path, needfix_id: str, prior_status: str,
    claim_updated_at: str, conversion_claim_id: str,
) -> None:
    """Restore the NeedFix to its pre-claim status after a failed conversion."""
    conn = _connect(repo_root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE needfix SET status = ?, updated_at = ?, conversion_claim_id = NULL "
            "WHERE id = ? AND status = 'converting' AND updated_at = ? "
            "AND conversion_claim_id = ?",
            (prior_status, _utcnow_iso(), needfix_id, claim_updated_at, conversion_claim_id),
        )
        if cur.rowcount == 1:
            _record_event(
                conn,
                needfix_id,
                "conversion_compensated",
                {"restored_status": prior_status, "claim_updated_at": claim_updated_at,
                 "conversion_claim_id": conversion_claim_id},
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def recover_interrupted_conversion_claim(
    repo_root: str | Path,
    needfix_id: str,
    *,
    expected_updated_at: str,
    expected_conversion_claim_id: str,
    reason: str,
    minimum_age_seconds: int = 300,
) -> dict[str, Any]:
    """Recover one stale conversion claim using durable provenance and CAS.

    The caller must identify the exact observed claim with ``updated_at``.
    Fresh claims, changed rows, absent/ambiguous claim provenance, and recorded
    prior states outside ``CLAIMABLE_STATUSES`` all fail closed.
    """
    expected_updated_at = str(expected_updated_at or "").strip()
    expected_conversion_claim_id = str(expected_conversion_claim_id or "").strip()
    reason = str(reason or "").strip()
    actor = "manager"
    if not expected_updated_at:
        raise NeedFixValidationError("expected_updated_at is required")
    if not expected_conversion_claim_id:
        raise NeedFixValidationError("expected_conversion_claim_id is required")
    if not reason:
        raise NeedFixValidationError("recovery reason is required")
    if len(reason.encode("utf-8")) > MAX_RECOVERY_REASON_BYTES:
        raise NeedFixValidationError("recovery reason exceeds 4096 bytes")
    if (
        isinstance(minimum_age_seconds, bool)
        or not isinstance(minimum_age_seconds, int)
        or minimum_age_seconds < 60
    ):
        raise NeedFixValidationError(
            "minimum_age_seconds must be a finite integer of at least 60"
        )

    conn = _connect(repo_root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status, updated_at, conversion_claim_id FROM needfix WHERE id = ?", (needfix_id,)
        ).fetchone()
        if row is None:
            raise NeedFixNotFoundError(needfix_id)

        latest_event = conn.execute(
            "SELECT seq, event, detail_json FROM needfix_events WHERE needfix_id = ? "
            "ORDER BY seq DESC LIMIT 1",
            (needfix_id,),
        ).fetchone()
        if latest_event is not None and latest_event["event"] == "conversion_claim_recovered":
            detail = json.loads(latest_event["detail_json"] or "{}")
            postimage = detail.get("postimage") or {}
            if (
                detail.get("claim_updated_at") == expected_updated_at
                and detail.get("conversion_claim_id") == expected_conversion_claim_id
                and detail.get("reason") == reason
                and detail.get("actor") == actor
                and postimage.get("event_seq") == int(latest_event["seq"])
                and postimage.get("status") == row["status"]
                and postimage.get("updated_at") == row["updated_at"]
                and postimage.get("conversion_claim_id")
                == row["conversion_claim_id"]
            ):
                conn.commit()
                return {
                    "needfix_id": needfix_id,
                    "status": row["status"],
                    "recovered": False,
                    "idempotent": True,
                    "claim_identity": detail.get("claim_identity"),
                }

        if row["status"] != "converting":
            raise NeedFixConflictError(
                f"needfix {needfix_id} is not an interrupted converting claim"
            )
        if row["updated_at"] != expected_updated_at:
            raise NeedFixConflictError(
                f"needfix {needfix_id} claim identity changed (updated_at CAS mismatch)"
            )
        legacy = row["conversion_claim_id"] is None
        if legacy:
            claim_id_matches = expected_conversion_claim_id == LEGACY_NULL_CLAIM_ID
        else:
            claim_id_matches = row["conversion_claim_id"] == expected_conversion_claim_id
        if not claim_id_matches:
            raise NeedFixConflictError(
                f"needfix {needfix_id} claim identity changed (claim id CAS mismatch)"
            )
        try:
            claimed_at = datetime.fromisoformat(expected_updated_at)
            if claimed_at.tzinfo is None:
                raise ValueError("timezone required")
        except (TypeError, ValueError) as exc:
            raise NeedFixConflictError("claim updated_at is not an aware timestamp") from exc
        age = (datetime.now(timezone.utc) - claimed_at.astimezone(timezone.utc)).total_seconds()
        if age < minimum_age_seconds:
            raise NeedFixConflictError(
                f"needfix {needfix_id} conversion claim is still in flight"
            )

        lifecycle_rows = conn.execute(
            "SELECT seq, event, detail_json FROM needfix_events WHERE needfix_id = ? "
            "AND event IN ('conversion_claimed', 'existing_task_link_claimed', "
            "'conversion_compensated', 'conversion_committed', "
            "'conversion_claim_recovered') ORDER BY seq DESC LIMIT ?",
            (needfix_id, MAX_LEGACY_CLAIM_PROVENANCE_EVENTS if legacy else 1),
        ).fetchall()
        lifecycle = None
        claim_detail: dict[str, Any] = {}
        prior_status = None
        if legacy:
            # A NULL-claim converting row was stranded by a compensation that
            # restored 'converting'; the newest claim recording a claimable
            # prior status (before any commit/recovery boundary) is the truth.
            for candidate_event in lifecycle_rows:
                if candidate_event["event"] in (
                    "conversion_committed", "conversion_claim_recovered"
                ):
                    break
                if candidate_event["event"] not in (
                    "conversion_claimed", "existing_task_link_claimed"
                ):
                    continue
                candidate_detail = json.loads(candidate_event["detail_json"] or "{}")
                if candidate_detail.get("prior_status") in CLAIMABLE_STATUSES:
                    lifecycle = candidate_event
                    claim_detail = {
                        **candidate_detail,
                        "conversion_claim_id": LEGACY_NULL_CLAIM_ID,
                    }
                    prior_status = candidate_detail["prior_status"]
                    break
            if lifecycle is None:
                raise NeedFixConflictError(
                    "missing legacy conversion claim provenance with a claimable prior status"
                )
        else:
            lifecycle = lifecycle_rows[0] if lifecycle_rows else None
            if lifecycle is None or lifecycle["event"] not in (
                "conversion_claimed", "existing_task_link_claimed"
            ):
                raise NeedFixConflictError("missing or ambiguous conversion claim provenance")
            claim_detail = json.loads(lifecycle["detail_json"] or "{}")
            prior_status = claim_detail.get("prior_status")
            if prior_status not in CLAIMABLE_STATUSES:
                raise NeedFixConflictError("conversion claim records an invalid prior status")
        durable_claim_id = claim_detail.get("conversion_claim_id") or f"legacy-event-{lifecycle['seq']}"
        if durable_claim_id != expected_conversion_claim_id:
            raise NeedFixConflictError("conversion claim identity does not match durable provenance")
        claim_identity = {
            "event": lifecycle["event"],
            "event_seq": int(lifecycle["seq"]),
            "updated_at": expected_updated_at,
            "existing_task_id": claim_detail.get("existing_task_id"),
            "conversion_claim_id": expected_conversion_claim_id,
        }
        if legacy:
            claim_identity["legacy"] = True
        recovered_at = _utcnow_iso()
        claim_predicate = "conversion_claim_id IS NULL" if legacy else "conversion_claim_id = ?"
        update_params: tuple[Any, ...] = (prior_status, recovered_at, needfix_id, expected_updated_at)
        if not legacy:
            update_params += (expected_conversion_claim_id,)
        cur = conn.execute(
            "UPDATE needfix SET status = ?, updated_at = ?, conversion_claim_id = NULL "
            "WHERE id = ? AND status = 'converting' AND updated_at = ? "
            f"AND {claim_predicate}",
            update_params,
        )
        if cur.rowcount != 1:
            raise NeedFixConflictError("conversion claim changed during recovery")
        recovery_detail = {
            "prior_status": prior_status,
            "reason": reason,
            "actor": actor,
            "claim_updated_at": expected_updated_at,
            "conversion_claim_id": expected_conversion_claim_id,
            "claim_identity": claim_identity,
            "postimage": {
                "status": prior_status,
                "updated_at": recovered_at,
                "conversion_claim_id": None,
            },
        }
        if legacy:
            recovery_detail["legacy"] = True
        recovery_event_seq = _record_event(
            conn,
            needfix_id,
            "conversion_claim_recovered",
            recovery_detail,
        )
        recovery_detail["postimage"]["event_seq"] = recovery_event_seq
        updated = conn.execute(
            "UPDATE needfix_events SET detail_json = ? WHERE seq = ? "
            "AND needfix_id = ? AND event = 'conversion_claim_recovered'",
            (json.dumps(recovery_detail), recovery_event_seq, needfix_id),
        )
        if updated.rowcount != 1:
            raise NeedFixError("recovery event identity changed before postimage binding")
        conn.commit()
        return {
            "needfix_id": needfix_id,
            "status": prior_status,
            "recovered": True,
            "idempotent": False,
            "claim_identity": claim_identity,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _commit_conversion(
    repo_root: str | Path, needfix_id: str, task_id: str, claim_updated_at: str,
    conversion_claim_id: str, *, integrated_commit: str = "",
) -> dict[str, Any]:
    """Atomically record ``task_created`` + ``converted_task_id``.

    A verified ``integrated_commit`` makes the NeedFix end ``resolved`` in
    this same transaction instead of stopping at ``task_created``: the
    manager already proved the fix landed by hand, and reporting an
    intermediate ``task_created`` is exactly what let ``derive_active_state``
    reopen a superseded card whose fix was already integrated. Without
    ``integrated_commit`` this is the original, unchanged behaviour.
    """
    integrated_commit = str(integrated_commit or "").strip()
    conn = _connect(repo_root)
    try:
        # _connect uses autocommit so the claim CAS and its durable provenance
        # must be enclosed explicitly. Otherwise an event-write failure leaves
        # task_created committed without conversion_committed evidence.
        conn.execute("BEGIN IMMEDIATE")
        if integrated_commit:
            row = conn.execute(
                "SELECT evidence_refs_json FROM needfix WHERE id = ?", (needfix_id,)
            ).fetchone()
            evidence_refs = json.loads(row["evidence_refs_json"] or "[]")
            ref = f"git:{integrated_commit}"
            if ref not in evidence_refs:
                evidence_refs.append(ref)
            now = _utcnow_iso()
            cur = conn.execute(
                "UPDATE needfix SET status = 'resolved', converted_task_id = ?, "
                "updated_at = ?, resolved_at = ?, conversion_claim_id = NULL, "
                "evidence_refs_json = ? WHERE id = ? "
                "AND status = 'converting' AND updated_at = ? AND conversion_claim_id = ?",
                (
                    task_id, now, now, json.dumps(evidence_refs), needfix_id,
                    claim_updated_at, conversion_claim_id,
                ),
            )
            if cur.rowcount != 1:
                raise NeedFixConflictError(
                    f"needfix {needfix_id} conversion claim changed before commit"
                )
            _record_event(conn, needfix_id, "integrated_commit_resolved", {
                "converted_task_id": task_id, "integrated_commit": integrated_commit,
            })
        else:
            cur = conn.execute(
                "UPDATE needfix SET status = 'task_created', converted_task_id = ?, "
                "updated_at = ?, conversion_claim_id = NULL WHERE id = ? "
                "AND status = 'converting' AND updated_at = ? AND conversion_claim_id = ?",
                (task_id, _utcnow_iso(), needfix_id, claim_updated_at, conversion_claim_id),
            )
            if cur.rowcount != 1:
                raise NeedFixConflictError(
                    f"needfix {needfix_id} conversion claim changed before commit"
                )
            _record_event(conn, needfix_id, "conversion_committed", {
                "converted_task_id": task_id, "conversion_claim_id": conversion_claim_id,
            })
        conn.commit()
        result: dict[str, Any] = {
            "needfix_id": needfix_id,
            "converted_task_id": task_id,
            "already_converted": False,
        }
        if integrated_commit:
            # Same receipt shape as an identical retry, which short-circuits
            # on status == "resolved" and reports resolved=True.
            result["resolved"] = True
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Public conversion entry point -- thin orchestrator over the typed helpers.
# ---------------------------------------------------------------------------


def convert_needfix(
    repo_root: str | Path,
    needfix_id: str,
    create_task_fn: Callable[[dict[str, Any]], Mapping[str, Any]],
    *,
    task_card_builder: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Explicit, schema-valid, atomic, idempotent, concurrency-safe convert.

    ``create_task_fn`` must be the existing authoritative task-store/core
    ``create_task`` callable (or an adapter around it); this module never
    creates tasks itself.

    Guards:
    - captured/unverified cannot convert (must be accepted or task_planned)
    - Idempotent short-circuit: if already ``task_created`` return existing
      ``converted_task_id`` without re-creating a task (lost-ack-safe).
    - Atomic claim via conditional UPDATE from a claimable status to
      ``converting``; 0 rows updated means another caller already won the
      race or the row is not claimable -- fails closed.
    - On any task-creation failure the claim is compensated back to its
      original status so the NeedFix is never stranded as ``task_created``
      without a real task.
    - On success, atomically record ``task_created`` + ``converted_task_id``.
    """

    # -- Phase 1: load row, check idempotent short-circuit ---------------
    conn = _connect(repo_root)
    try:
        row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        if row is None:
            raise NeedFixNotFoundError(needfix_id)

        already = _check_already_converted(row, needfix_id)
        if already is not None:
            return already

        # -- Phase 2: validate status and atomically claim --------------
        prior_status, claim_updated_at, conversion_claim_id, needfix_snapshot = _validate_and_claim(
            conn, needfix_id, row
        )
    finally:
        conn.close()

    # -- Phase 3: build card, invoke create_task_fn, normalize receipt --
    try:
        card = _resolve_conversion_card(needfix_snapshot, task_card_builder)
        input_refusal = _card_input_refusal_reason(repo_root, card)
        if input_refusal is not None:
            raise NeedFixValidationError(input_refusal)
        generation = int(needfix_snapshot.get("reopen_generation") or 0)
        for _probe in range(_MAX_SUCCESSOR_ID_PROBES):
            result = create_task_fn(card)
            if not _is_terminal_id_collision(
                result, card, successor_task_id(needfix_id, generation)
            ):
                break
            generation += 1
            card["task_id"] = successor_task_id(needfix_id, generation)
        task_id = _normalize_create_task_receipt(result, needfix_id)
    except Exception:
        _compensate_conversion_claim(
            repo_root, needfix_id, prior_status, claim_updated_at, conversion_claim_id
        )
        raise

    # -- Phase 4: commit the successful conversion ----------------------
    committed = _commit_conversion(
        repo_root, needfix_id, task_id, claim_updated_at, conversion_claim_id
    )
    # After the commit and with every connection closed: a network call never holds a
    # write transaction open.
    _report_exchange_status(repo_root, needfix_id, "converted")
    return committed


_FULL_COMMIT_OID_RE = re.compile(r"^[0-9a-f]{40}$")


def _append_superseded_hint(message: str, task_status: str) -> str:
    """Add a one-line hint to an archived-and-refused link error.

    Only an ``archived`` status can ever be rescued by the verified-commit
    relaxation below, so every other refusal reason is returned unchanged.
    """
    if task_status != "archived":
        return message
    return (
        f"{message}; a superseded card can be linked by supplying "
        "integrated_commit verified as a commit reachable from HEAD"
    )


def _verified_commit_oid(
    integrated_commit: str, verify_commit_fn: Callable[[str], str | None] | None,
) -> str | None:
    """Return the full oid ``verify_commit_fn`` confirms, else ``None``."""
    if not integrated_commit or verify_commit_fn is None:
        return None
    verified_oid = verify_commit_fn(integrated_commit)
    if verified_oid and _FULL_COMMIT_OID_RE.match(verified_oid):
        return verified_oid
    return None


def _link_verdict(
    task: Mapping[str, Any],
    task_status: str,
    *,
    integrated_commit: str,
    verify_commit_fn: Callable[[str], str | None] | None,
) -> tuple[bool, str | None]:
    """Decide whether ``task`` may receive a fresh NeedFix link.

    Linkable exactly as ``LINKABLE_CARD_STATUSES`` says, OR the task is an
    ``archived`` card whose ``archive_operation`` is ``superseded`` (the same
    field ``reopen_superseded_task_link`` reads) and the caller proves the
    fix already landed by supplying a commit ``verify_commit_fn`` confirms is
    a real, HEAD-reachable oid. Every other archived case (ordinary archive,
    no verifier, an unverifiable commit) stays refused. A linkable status
    with a supplied ``integrated_commit`` must also verify it: the verified
    oid is returned so the link ends ``resolved``, and an unverifiable commit
    refuses instead of being silently dropped. Used identically at
    the initial check and the last-point re-check, so a verifier that flips
    to ``None`` between them refuses at the re-check too.
    """
    if task_status in LINKABLE_CARD_STATUSES:
        if not integrated_commit:
            return True, None
        verified_oid = _verified_commit_oid(integrated_commit, verify_commit_fn)
        return (True, verified_oid) if verified_oid else (False, None)
    if (
        task_status == "archived"
        and str(task.get("archive_operation") or "") == "superseded"
    ):
        verified_oid = _verified_commit_oid(integrated_commit, verify_commit_fn)
        if verified_oid:
            return True, verified_oid
    return False, None


def link_existing_task(
    repo_root: str | Path,
    needfix_id: str,
    existing_task_id: str,
    get_task_fn: Callable[[str], Mapping[str, Any] | None],
    canonical_status_fn: Callable[[Mapping[str, Any]], str],
    *,
    integrated_commit: str = "",
    verify_commit_fn: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Explicit, manager-only, atomic, idempotent link to an already-existing task.

    ``get_task_fn`` and ``canonical_status_fn`` must be the existing
    authoritative task-store ``get_task`` / ``canonical_status`` callables
    (or adapters around them) bound to this repository; this module never
    reads or mutates the task store itself.

    Guards mirror ``convert_needfix``:
    - captured/unverified cannot link (must be accepted or task_planned)
    - Idempotent short-circuit: an identical retry (same ``needfix_id`` and
      ``existing_task_id``) on an already ``task_created``/``resolved``
      NeedFix returns the existing link without reclaiming (lost-ack-safe).
      A retry with a *different* ``existing_task_id`` fails closed as a
      conflict instead of silently repointing the link.
    - Atomic claim via conditional UPDATE from a claimable status to
      ``converting``; 0 rows updated means another caller already won the
      race or the row is not claimable -- fails closed.
    - The candidate task identity is verified only after the claim, against
      a stable snapshot: missing/foreign/fabricated ids (``get_task_fn``
      returns ``None``) and ids whose canonical status is not linkable
      (``canonical_status_fn`` result not in ``LINKABLE_CARD_STATUSES``)
      both fail closed. This makes after-the-fact linking possible for tasks
      created outside ``convert_needfix`` (e.g. via ``task_create`` directly).
    - A card whose canonical status is ``archived`` with
      ``archive_operation == "superseded"`` is linkable too, but only when
      ``integrated_commit`` is supplied and ``verify_commit_fn`` proves it a
      commit reachable from HEAD; the verified oid is then recorded on the
      claim event and returned. Every other archived case still fails closed.
    - On any verification failure the claim is compensated back to its
      original status so the NeedFix is never stranded as ``task_created``
      without a real linked task.
    - On success, atomically records ``task_created`` + ``converted_task_id``
      plus audited provenance of the link.
    - ``integrated_commit`` is never silently dropped. A first link to a
      ``LINKABLE_CARD_STATUSES`` card with a commit ``verify_commit_fn``
      confirms ends ``resolved`` in the same call; an unverifiable commit
      refuses the link. An identical retry on a ``task_created`` NeedFix that
      supplies a verified commit resolves it in one transaction (event
      ``integrated_commit_resolved``, ``git:<oid>`` evidence, receipt with
      ``resolved=True``); an unverifiable commit raises
      ``NeedFixValidationError`` and leaves the row unchanged.
    """

    existing_task_id = str(existing_task_id or "").strip()
    if not existing_task_id:
        raise NeedFixValidationError("existing_task_id is required")
    integrated_commit = str(integrated_commit or "").strip()

    conn = _connect(repo_root)
    try:
        row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        if row is None:
            raise NeedFixNotFoundError(needfix_id)

        if row["status"] == "task_created":
            if row["converted_task_id"] != existing_task_id:
                raise NeedFixConflictError(
                    f"needfix {needfix_id} is already linked to "
                    f"{row['converted_task_id']!r}, not {existing_task_id!r}"
                )
            if not integrated_commit:
                return {
                    "needfix_id": needfix_id,
                    "converted_task_id": row["converted_task_id"],
                    "already_converted": True,
                }
            oid = _verified_commit_oid(integrated_commit, verify_commit_fn)
            if not oid:
                raise NeedFixValidationError(
                    f"integrated_commit {integrated_commit!r} was not verified as a "
                    f"reachable commit; needfix {needfix_id} stays task_created"
                )
            conn.execute("BEGIN IMMEDIATE")
            try:
                current = conn.execute(
                    "SELECT evidence_refs_json FROM needfix WHERE id = ?", (needfix_id,)
                ).fetchone()
                evidence_refs = json.loads(current["evidence_refs_json"] or "[]")
                if f"git:{oid}" not in evidence_refs:
                    evidence_refs.append(f"git:{oid}")
                now = _utcnow_iso()
                cur = conn.execute(
                    "UPDATE needfix SET status = 'resolved', resolved_at = ?, updated_at = ?, "
                    "evidence_refs_json = ? WHERE id = ? AND status = 'task_created' "
                    "AND converted_task_id = ?",
                    (now, now, json.dumps(evidence_refs), needfix_id, existing_task_id),
                )
                if cur.rowcount != 1:
                    raise NeedFixConflictError(
                        f"needfix {needfix_id} changed before the link retry could resolve it"
                    )
                _record_event(conn, needfix_id, "integrated_commit_resolved", {
                    "converted_task_id": existing_task_id, "integrated_commit": oid,
                    "via": "link_retry",
                })
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return {
                "needfix_id": needfix_id,
                "converted_task_id": existing_task_id,
                "already_converted": True,
                "resolved": True,
                "integrated_commit": oid,
            }

        if row["status"] == "resolved":
            if row["converted_task_id"] == existing_task_id:
                return {
                    "needfix_id": needfix_id,
                    "converted_task_id": row["converted_task_id"],
                    "already_converted": True,
                    "resolved": True,
                }
            raise NeedFixConflictError(
                f"needfix {needfix_id} is already resolved and linked to "
                f"{row['converted_task_id']!r}, not {existing_task_id!r}"
            )

        # Only a new link needs external validation. An identical durable-link
        # retry above remains successful even if the task was later archived
        # or is temporarily unavailable after the original response was lost.
        task = get_task_fn(existing_task_id)
        if task is None:
            raise NeedFixValidationError(
                f"existing task {existing_task_id!r} not found in this repository"
            )
        task_status = canonical_status_fn(task)
        linkable, claim_oid = _link_verdict(
            task, task_status,
            integrated_commit=integrated_commit, verify_commit_fn=verify_commit_fn,
        )
        if not linkable:
            if task_status in LINKABLE_CARD_STATUSES:
                raise NeedFixConflictError(
                    f"existing task {existing_task_id!r} is linkable but integrated_commit "
                    f"{integrated_commit!r} was not verified as a reachable commit"
                )
            linkable_statuses = ", ".join(sorted(LINKABLE_CARD_STATUSES))
            raise NeedFixConflictError(
                _append_superseded_hint(
                    f"existing task {existing_task_id!r} is not linkable "
                    f"(canonical status is {task_status!r}; linkable statuses are {linkable_statuses})",
                    task_status,
                )
            )

        if row["status"] in ("captured", "triaged"):
            raise NeedFixConflictError(
                f"needfix {needfix_id} is {row['status']!r} -- "
                f"captured/unverified NeedFixes cannot be linked. "
                f"A manager must first accept this NeedFix."
            )

        prior_status = row["status"]
        claim_updated_at = _utcnow_iso()
        conversion_claim_id = uuid.uuid4().hex
        conn.execute("SAVEPOINT existing_task_link_claim")
        try:
            cur = conn.execute(
                "UPDATE needfix SET status = 'converting', updated_at = ?, conversion_claim_id = ? "
                "WHERE id = ? AND status IN ('accepted', 'task_planned')",
                (claim_updated_at, conversion_claim_id, needfix_id),
            )
            if cur.rowcount != 1:
                raise NeedFixConflictError(
                    f"needfix {needfix_id} could not be claimed for linking "
                    f"(current status is {prior_status!r}, must be accepted or task_planned)"
                )
            claim_event_payload = {
                "prior_status": prior_status, "existing_task_id": existing_task_id,
                "conversion_claim_id": conversion_claim_id,
            }
            if claim_oid:
                claim_event_payload["integrated_commit"] = claim_oid
            _record_event(
                conn, needfix_id, "existing_task_link_claimed", claim_event_payload,
            )
        except Exception:
            conn.execute("ROLLBACK TO existing_task_link_claim")
            conn.execute("RELEASE existing_task_link_claim")
            raise
        conn.execute("RELEASE existing_task_link_claim")
    finally:
        conn.close()


    # The task store is separate, so the initial check cannot lock its row across
    # our NeedFix claim. Re-read authoritatively at the last possible point and
    # compensate this exact claim if the candidate became unlinkable meanwhile.
    try:
        current_task = get_task_fn(existing_task_id)
        if current_task is None:
            raise NeedFixValidationError(
                f"existing task {existing_task_id!r} disappeared before link commit"
            )
        current_status = canonical_status_fn(current_task)
        current_linkable, recheck_oid = _link_verdict(
            current_task, current_status,
            integrated_commit=integrated_commit, verify_commit_fn=verify_commit_fn,
        )
        if not current_linkable:
            raise NeedFixConflictError(
                _append_superseded_hint(
                    f"existing task {existing_task_id!r} became un-linkable before commit "
                    f"(canonical status is {current_status!r})",
                    current_status,
                )
            )
        result = _commit_conversion(
            repo_root, needfix_id, existing_task_id, claim_updated_at, conversion_claim_id,
            integrated_commit=recheck_oid or "",
        )
        if recheck_oid:
            result["integrated_commit"] = recheck_oid
        return result
    except Exception:
        _compensate_conversion_claim(
            repo_root, needfix_id, prior_status, claim_updated_at, conversion_claim_id
        )
        raise


def reopen_superseded_task_link(
    repo_root: str | Path,
    needfix_id: str,
    *,
    get_task_fn: Callable[[str], Mapping[str, Any] | None],
    canonical_status_fn: Callable[[Mapping[str, Any]], str],
    reason: str,
    actor: str = "manager",
    missing_task_has_local_history_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Return a stale ``task_created`` NeedFix to ``accepted``.

    This deliberately narrow manager reconciliation path is valid only when
    the exact linked task still exists in the same canonical task store, is
    archived without acceptance, and records either an ordinary archive or a
    superseding archive. Active, reviewable, failed-but-recoverable, missing,
    foreign, and accepted finished tasks all fail closed. The stale link is
    cleared atomically and retained in the audit event instead of being silently
    repointed. Each verified reopen increments ``reopen_generation`` (derived
    from the exact durable reopen event count), which drives a deterministic
    ``-rN`` successor task_id.
    """
    note = str(reason or "").strip()
    if not note:
        raise NeedFixValidationError("reconciliation reason is required")
    if len(note.encode("utf-8")) > 4_096:
        raise NeedFixValidationError("reconciliation reason exceeds 4096 bytes")
    audit_actor = str(actor or "").strip()
    if not audit_actor:
        raise NeedFixValidationError("reconciliation actor is required")
    if len(audit_actor.encode("utf-8")) > 256:
        raise NeedFixValidationError("reconciliation actor exceeds 256 bytes")

    conn = _connect(repo_root)
    try:
        row = conn.execute("SELECT * FROM needfix WHERE id = ?", (needfix_id,)).fetchone()
        if row is None:
            raise NeedFixNotFoundError(needfix_id)
        if row["status"] != "task_created":
            raise NeedFixConflictError(
                f"needfix {needfix_id} must be task_created for stale-link reconciliation "
                f"(current status is {row['status']!r})"
            )
        linked_task_id = str(row["converted_task_id"] or "").strip()
        if not linked_task_id:
            raise NeedFixConflictError(
                f"needfix {needfix_id} has no converted task link to reconcile"
            )

        task = get_task_fn(linked_task_id)
        if task is None:
            # Only a task this host once held may be reopened as missing; a
            # link to a task that simply lives on another host stays put.
            if missing_task_has_local_history_fn is None or not (
                missing_task_has_local_history_fn(linked_task_id)
            ):
                raise NeedFixValidationError(
                    f"linked task {linked_task_id!r} not found in this repository"
                )
            task_status = "missing"
            archive_operation = ""
        else:
            canonical_task_id = str(task.get("id") or task.get("task_id") or "").strip()
            if canonical_task_id and canonical_task_id != linked_task_id:
                raise NeedFixConflictError(
                    f"canonical task identity {canonical_task_id!r} does not match "
                    f"linked task {linked_task_id!r}"
                )
            task_status = canonical_status_fn(task)
            archive_operation = str(task.get("archive_operation") or "").strip()
            accepted_at = str(task.get("accepted_at") or "").strip()
            supported_archive = archive_operation in {"archived", "superseded"}
            eligible = not accepted_at and (
                task_status == "superseded"
                or (task_status == "archived" and supported_archive)
            )
            if not eligible:
                raise NeedFixConflictError(
                    f"linked task {linked_task_id!r} is not an eligible archived task "
                    f"(canonical status={task_status!r}, archive_operation="
                    f"{archive_operation!r}, accepted_at={accepted_at!r})"
                )

        conn.execute("BEGIN IMMEDIATE")
        now = _utcnow_iso()
        current_generation = _authoritative_reopen_generation(conn, needfix_id)
        if row["reopen_generation"] != current_generation:
            raise NeedFixConflictError(
                f"needfix {needfix_id} reopen generation is not authoritative"
            )
        new_generation = current_generation + 1
        cur = conn.execute(
            "UPDATE needfix SET status = 'accepted', converted_task_id = NULL, "
            "task_planned_at = NULL, reopen_generation = ?, updated_at = ? "
            "WHERE id = ? AND status = 'task_created' AND converted_task_id = ? "
            "AND reopen_generation = ?",
            (new_generation, now, needfix_id, linked_task_id, current_generation),
        )
        if cur.rowcount != 1:
            raise NeedFixConflictError(
                f"needfix {needfix_id} changed during stale-link reconciliation"
            )
        if task is None:
            event_name = REOPEN_EVENT_MISSING_TASK
        elif archive_operation == "superseded" or task_status == "superseded":
            event_name = REOPEN_EVENT
        else:
            event_name = REOPEN_EVENT_LEGACY_ALIAS
        _record_event(
            conn,
            needfix_id,
            event_name,
            {
                "prior_status": "task_created",
                "prior_converted_task_id": linked_task_id,
                "task_status": task_status,
                "archive_operation": archive_operation,
                "reopen_generation": new_generation,
                "actor": audit_actor,
                "reason": note,
            },
        )
        updated = conn.execute(
            "SELECT * FROM needfix WHERE id = ?", (needfix_id,)
        ).fetchone()
        conn.commit()
        return _row_to_dict(updated)
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def _has_superseded_rebind_event(
    conn: sqlite3.Connection, needfix_id: str, from_task_id: str, to_task_id: str
) -> bool:
    """True when ``needfix_id`` already records the exact from -> to rebind."""
    for event_row in conn.execute(
        "SELECT detail_json FROM needfix_events WHERE needfix_id = ? AND event = ?",
        (needfix_id, SUPERSEDED_REBIND_EVENT),
    ).fetchall():
        try:
            detail = json.loads(event_row["detail_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if (
            isinstance(detail, dict)
            and detail.get("from_task_id") == from_task_id
            and detail.get("to_task_id") == to_task_id
        ):
            return True
    return False


# SQLite's historical host-parameter ceiling is 999; stay well under it per query.
_OPEN_NEEDFIX_LOOKUP_CHUNK = 500


def open_needfix_ids_by_task(
    repo_root: str | Path, task_ids: Sequence[str]
) -> dict[str, str]:
    """Map each task id an open (non-terminal) NeedFix still holds to that NF id.

    The join is the exact ``converted_task_id``; a NeedFix whose status is in
    :data:`NEEDFIX_TERMINAL_STATUSES` never holds its card. Read-only. A missing
    store means no NeedFix can be linked, so the result is ``{}`` and no store
    is created as a side effect. When several open NeedFixes point at one card
    the lowest id is reported (deterministic).
    """
    wanted = sorted({str(t or "").strip() for t in task_ids} - {""})
    if not wanted or not _db_path(repo_root).is_file():
        return {}
    terminal = sorted(NEEDFIX_TERMINAL_STATUSES)
    status_marks = ", ".join("?" for _ in terminal)
    held: dict[str, str] = {}
    conn = _connect(repo_root)
    try:
        for start in range(0, len(wanted), _OPEN_NEEDFIX_LOOKUP_CHUNK):
            chunk = wanted[start:start + _OPEN_NEEDFIX_LOOKUP_CHUNK]
            id_marks = ", ".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT id, converted_task_id FROM needfix "
                f"WHERE converted_task_id IN ({id_marks}) AND status NOT IN ({status_marks}) "
                "ORDER BY id",
                (*chunk, *terminal),
            ).fetchall()
            for row in rows:
                held.setdefault(str(row[1]), str(row[0]))
    finally:
        conn.close()
    return held


def rebind_superseded_task_link(
    repo_root: str | Path,
    from_task_id: str,
    to_task_id: str,
    *,
    actor: str,
    reason: str = "",
    get_task_fn: Callable[[str], Mapping[str, Any] | None] | None = None,
    canonical_status_fn: Callable[[Mapping[str, Any]], str] | None = None,
) -> dict[str, Any]:
    """Move the NeedFix linked to a superseded task onto its declared successor.

    Called only after the coordinator archived ``from_task_id`` as superseded
    by the authenticated ``to_task_id``. The join is the exact
    ``converted_task_id``; nothing is inferred from titles, ids or prose.
    A successor that already carries a different NeedFix is refused so one
    NeedFix keeps one lineage. A repeated call for the same pair is
    idempotent. When the successor card is already accepted (canonical
    ``finished`` with an ``accepted_request_id``), the NeedFix is resolved in
    the same call through :func:`close_for_accepted_task`.
    """
    old_id = str(from_task_id or "").strip()
    new_id = str(to_task_id or "").strip()
    if not old_id or not new_id:
        raise NeedFixValidationError("from_task_id and to_task_id are required")
    if old_id == new_id:
        raise NeedFixValidationError("from_task_id and to_task_id must differ")
    audit_actor = str(actor or "").strip()
    if not audit_actor:
        raise NeedFixValidationError("rebind actor is required")
    if len(audit_actor.encode("utf-8")) > 256:
        raise NeedFixValidationError("rebind actor exceeds 256 bytes")
    note = str(reason or "").strip()
    if len(note.encode("utf-8")) > MAX_RECOVERY_REASON_BYTES:
        raise NeedFixValidationError(
            f"rebind reason exceeds {MAX_RECOVERY_REASON_BYTES} bytes"
        )
    result: dict[str, Any] = {
        "ok": True,
        "state": "not_linked",
        "from_task_id": old_id,
        "to_task_id": new_id,
        "needfix_id": None,
    }
    # No store means no NeedFix can be linked; never create one as a side effect.
    if not _db_path(repo_root).is_file():
        return result

    terminal = sorted(NEEDFIX_TERMINAL_STATUSES)
    marks = ", ".join("?" for _ in terminal)
    conn = _connect(repo_root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        successor_rows = conn.execute(
            "SELECT * FROM needfix WHERE converted_task_id = ? ORDER BY id", (new_id,)
        ).fetchall()
        linked_rows = conn.execute(
            f"SELECT * FROM needfix WHERE converted_task_id = ? AND status NOT IN ({marks}) "
            "ORDER BY id",
            (old_id, *terminal),
        ).fetchall()
        if not linked_rows:
            rebound = [
                row for row in successor_rows
                if _has_superseded_rebind_event(conn, str(row["id"]), old_id, new_id)
            ]
            conn.commit()
            if len(successor_rows) == 1 and rebound:
                result.update(state="idempotent", needfix_id=str(rebound[0]["id"]))
            else:
                return result
        elif successor_rows:
            conn.rollback()
            result.update(
                ok=False,
                state="refused",
                needfix_id=str(linked_rows[0]["id"]),
                reason="successor_already_linked_to_needfix:"
                + ",".join(str(row["id"]) for row in successor_rows),
            )
            return result
        elif len(linked_rows) != 1:
            conn.rollback()
            result.update(
                ok=False,
                state="refused",
                reason="superseded_task_linked_to_multiple_needfix:"
                + ",".join(str(row["id"]) for row in linked_rows),
            )
            return result
        else:
            row = linked_rows[0]
            needfix_id = str(row["id"])
            cur = conn.execute(
                "UPDATE needfix SET converted_task_id = ?, updated_at = ? "
                "WHERE id = ? AND converted_task_id = ? AND status = ?",
                (new_id, _utcnow_iso(), needfix_id, old_id, row["status"]),
            )
            if cur.rowcount != 1:
                raise NeedFixConflictError(
                    f"needfix {needfix_id} changed during superseded-task rebind"
                )
            _record_event(
                conn,
                needfix_id,
                SUPERSEDED_REBIND_EVENT,
                {
                    "from_task_id": old_id,
                    "to_task_id": new_id,
                    "actor": audit_actor,
                    "reason": note,
                },
            )
            conn.commit()
            result.update(state="rebound", needfix_id=needfix_id)
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()

    if get_task_fn is None or canonical_status_fn is None:
        return result
    card = get_task_fn(new_id)
    accepted_request_id = str((card or {}).get("accepted_request_id") or "").strip()
    if card is None or canonical_status_fn(card) != "finished" or not accepted_request_id:
        return result
    # The rebind is already durable; a closure refusal is reported, not raised,
    # so the caller still sees which NeedFix moved.
    try:
        result["closure"] = close_for_accepted_task(
            repo_root, new_id, accepted_request_id=accepted_request_id
        )
    except NeedFixError as exc:
        result["closure"] = {
            "state": "error",
            "task_id": new_id,
            "error": f"{type(exc).__name__}: {exc}"[:500],
        }
    return result


def _parse_utc_instant(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp to an aware instant, else ``None``.

    A naive value is read as UTC (``_utcnow_iso`` always writes an offset).
    """
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _card_foreign_to_needfix_life(
    card: Mapping[str, Any], needfix_id: str, needfix_created_at: Any
) -> bool:
    """True when ``card`` provably did not come from this NeedFix's current life.

    NF-2026-01032: after a shared-DB id remap the deterministic
    ``needfix-{NF-ID}`` id can already belong to an unrelated card accepted
    long before this NeedFix existed. Such a card is foreign when it was
    accepted (``accepted_at``) before the NeedFix's ``created_at`` -- a card
    decided before the defect was even recorded cannot have fixed it -- or
    when its dedicated NeedFix reference fields name other NeedFixes but not
    this one. Only that positive evidence refuses: ``created_at`` is never
    consulted (fixtures and narrow derivation cards do not carry a faithful
    one), and a card without a parseable ``accepted_at`` is judged on its
    references alone, exactly as before.
    """
    refs = _card_explicit_needfix_refs(card)
    if refs and needfix_id not in refs:
        return True
    needfix_at = _parse_utc_instant(needfix_created_at)
    accepted_at = _parse_utc_instant(card.get("accepted_at"))
    return needfix_at is not None and accepted_at is not None and accepted_at < needfix_at


def janitor_bookkeeping(
    repo_root: str | Path,
    *,
    get_task_fn: Callable[[str], Mapping[str, Any] | None],
    canonical_status_fn: Callable[[Mapping[str, Any]], str],
    task_has_local_history_fn: Callable[[str], bool],
) -> dict[str, int]:
    """Retire or reopen ``task_created`` NeedFix rows whose task is decided.

    An accepted task (``finished``, or ``archived`` with ``accepted_at``)
    retires its NeedFix through :func:`archive_needfix`.  A dead local link
    -- superseded or archived without acceptance, or a task this host once
    held but no longer has -- is reopened through
    :func:`reopen_superseded_task_link`.  A link to a task this host never
    held belongs to another host and is skipped untouched.
    """
    conn = _connect(repo_root)
    try:
        rows = conn.execute(
            "SELECT id, converted_task_id, created_at, ("
            " SELECT e.event FROM needfix_events e WHERE e.needfix_id = needfix.id"
            " AND e.event IN ('conversion_claimed', 'existing_task_link_claimed')"
            " ORDER BY e.seq DESC LIMIT 1"
            ") AS link_claim_event FROM needfix "
            "WHERE status = 'task_created' "
            "AND COALESCE(converted_task_id, '') <> '' ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    summary = {"scanned": len(rows), "archived": 0, "reopened": 0, "skipped": 0}
    for row in rows:
        needfix_id = str(row["id"])
        task_id = str(row["converted_task_id"]).strip()
        task = get_task_fn(task_id)
        if task is None:
            if not task_has_local_history_fn(task_id):
                summary["skipped"] += 1
                continue
        else:
            if row["link_claim_event"] == "existing_task_link_claimed" and (
                _card_foreign_to_needfix_life(task, needfix_id, row["created_at"])
            ):
                # NF-2026-01032: a link that ADOPTED a pre-existing card accepted
                # before this NeedFix existed (a reused id) cannot have fixed it,
                # so that acceptance never retires it. A card convert created for
                # this NeedFix (``conversion_claimed``) is this life's by
                # construction: the task store refuses a terminal id at create.
                summary["skipped"] += 1
                continue
            status = canonical_status_fn(task)
            accepted_at = str(task.get("accepted_at") or "").strip()
            if status == "finished" or (status == "archived" and accepted_at):
                archive_needfix(repo_root, needfix_id, reason="janitor:task_accepted")
                summary["archived"] += 1
                continue
            if accepted_at or status not in {"archived", "superseded"}:
                continue
        try:
            reopen_superseded_task_link(
                repo_root,
                needfix_id,
                get_task_fn=get_task_fn,
                canonical_status_fn=canonical_status_fn,
                reason="janitor:dead_task_link",
                actor="janitor",
                missing_task_has_local_history_fn=task_has_local_history_fn,
            )
        except (NeedFixConflictError, NeedFixValidationError, NeedFixNotFoundError):
            continue
        summary["reopened"] += 1
    return summary


# The only NeedFix own-statuses ``link_existing_task`` will claim from. Gating on
# these before any card lookup keeps reconciliation cheap on the hot read path
# (captured/unverified, terminal and already-linked records are skipped without
# a task-store round trip) and mirrors the store's own claim guard exactly.
_LINK_ELIGIBLE_NEEDFIX_STATUSES: frozenset[str] = frozenset(
    ("accepted", "task_planned")
)

_EXPLICIT_NEEDFIX_REF_KEYS: tuple[str, ...] = (
    "needfix_id",
    "needfix_ids",
    "source_needfix_id",
    "source_needfix_ids",
    "needfix",
)


def _card_explicit_needfix_refs(card: Mapping[str, Any]) -> set[str]:
    """NeedFix ids a card names in a DEDICATED reference field.

    Reads only the explicit reference keys a manager fills in on purpose (see
    ``_EXPLICIT_NEEDFIX_REF_KEYS``). A match on ``title``, ``objective`` or a
    file/timestamp coincidence is deliberately NOT evidence here, so a stray
    substring can never establish a link.
    """
    refs: set[str] = set()
    for key in _EXPLICIT_NEEDFIX_REF_KEYS:
        value = card.get(key)
        if isinstance(value, str):
            token = value.strip()
            if token:
                refs.add(token)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                if isinstance(item, str) and item.strip():
                    refs.add(item.strip())
    return refs


def _deterministic_task_id_for(record: Mapping[str, Any]) -> str | None:
    """The collision-free ``needfix-{NF-ID}`` (``-rN``) id for a record.

    This is the only id ``convert_needfix`` ever mints, so a card carrying it
    is proof the store can verify. Returns ``None`` for a record without a
    usable id.
    """
    nfid = str(record.get("id") or "").strip()
    if not nfid:
        return None
    generation = record.get("reopen_generation")
    if not isinstance(generation, int) or generation < 0:
        generation = 0
    return successor_task_id(nfid, generation)


def task_link_candidate_ids(repo_root: str | Path) -> list[str]:
    """Every task id a read-time NeedFix join may look up, from ONE query.

    The ``converted_task_id`` of each record whose own status still lets its
    card decide, and the deterministic ``needfix-{NF-ID}`` id of each unlinked
    one, so a caller can bulk-load the joined cards once instead of issuing one
    point lookup per row. A superset is harmless and a missing id is not an
    error: every id is still verified by the caller's own ``get_task_fn``.
    Terminal records are skipped because the derivation never looks their card
    up. Order is first-seen and duplicates are dropped, so the result is
    deterministic for one store state.
    """
    conn = _connect(repo_root)
    try:
        rows = conn.execute(
            "SELECT id, status, converted_task_id, reopen_generation FROM needfix"
            " ORDER BY created_at ASC, id ASC"
        ).fetchall()
    finally:
        conn.close()
    ids: dict[str, None] = {}
    for row in rows:
        if str(row["status"] or "").strip() in NEEDFIX_TERMINAL_STATUSES:
            continue
        linked = str(row["converted_task_id"] or "").strip()
        if linked:
            ids[linked] = None
            continue
        deterministic_id = _deterministic_task_id_for(
            {"id": row["id"], "reopen_generation": row["reopen_generation"]}
        )
        if deterministic_id:
            ids[deterministic_id] = None
    return list(ids)


def reconcile_unlinked_needfix(
    repo_root: str | Path,
    *,
    get_task_fn: Callable[[str], Mapping[str, Any] | None],
    canonical_status_fn: Callable[[Mapping[str, Any]], str],
    list_task_cards_fn: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
    include_archived: bool = False,
) -> dict[str, Any]:
    """Bind unlinked NeedFix records to their fixing card, from the SYSTEM.

    A NeedFix loses its open status only through a linked card whose status
    derives it closed. ``convert_needfix`` links atomically, but a card created
    directly -- because its scope spans several findings, or because it merges
    two records -- leaves the NeedFix unlinked forever, so the open count never
    falls. This closes that gap without any manager step: every unlinked,
    acceptable record is bound to its card here, idempotently, so a record whose
    card exists becomes linked and a record whose card is finished then
    disappears from the active view on its own.

    A link is established ONLY on evidence the store can verify:

    * the deterministic ``needfix-{NF-ID}`` (``-rN`` after N reopens) task id,
      confirmed to exist via ``get_task_fn``; or
    * an explicit NeedFix reference the card itself carries in a dedicated field
      (:func:`_card_explicit_needfix_refs`) resolving to exactly one live card.

    A similar title, an overlapping file scope or a close timestamp NEVER
    establish a link: a wrong link silently closes a live defect, which is worse
    than leaving it open. The write reuses :func:`link_existing_task`, so its
    guards hold -- captured/unverified records and non-linkable cards fail closed
    and are reported as residue, never forced.

    Idempotent: an already-linked record is skipped, so a second run links
    nothing. The deterministic path needs no card scan; ``list_task_cards_fn`` is
    consulted only for the explicit-reference path and may be omitted on the hot
    read path. Returns before/after linked counts and a verifiable reason for
    every record left unlinked, so a number that cannot be reconciled is
    reported rather than forced.
    """
    conn = _connect(repo_root)
    try:
        clause = "" if include_archived else " WHERE status != 'archived'"
        # Only the columns this reconcile reads (NF-2026-02112): it runs on
        # every derived read, so whole rows with their bodies are never loaded.
        rows = conn.execute(
            "SELECT id, status, converted_task_id, reopen_generation, created_at "
            f"FROM needfix{clause} ORDER BY created_at ASC"
        ).fetchall()
        records = [dict(r) for r in rows]
    finally:
        conn.close()

    # Index explicit references at most once, and ONLY when a record actually
    # reaches the explicit-reference fallback below (its deterministic id did
    # not resolve). The deterministic path needs no card scan, so a fully-linked
    # read -- and every read whose unlinked records all bind deterministically --
    # lists no cards at all. Bounded: one ``list_task_cards_fn`` call per
    # reconcile, never one per record; the caller caps how many cards it returns.
    # A canonical task_store card names its id in ``task_id``; a test fake may use
    # ``id`` -- accept either so the same store code serves both.
    _explicit_ref_index: dict[str, set[str]] | None = None

    def _explicit_card_refs(target_nfid: str) -> set[str]:
        nonlocal _explicit_ref_index
        if _explicit_ref_index is None:
            index: dict[str, set[str]] = {}
            cards = (list_task_cards_fn() or ()) if list_task_cards_fn is not None else ()
            for card in cards:
                if not isinstance(card, Mapping):
                    continue
                card_id = str(card.get("task_id") or card.get("id") or "").strip()
                if not card_id:
                    continue
                for ref_nfid in _card_explicit_needfix_refs(card):
                    index.setdefault(ref_nfid, set()).add(card_id)
            _explicit_ref_index = index
        return _explicit_ref_index.get(target_nfid, set())

    before_linked = 0
    newly_linked: list[dict[str, Any]] = []
    residue: list[dict[str, Any]] = []
    for record in records:
        nfid = str(record.get("id") or "").strip()
        if not nfid:
            continue
        if str(record.get("converted_task_id") or "").strip():
            before_linked += 1
            continue  # already linked -- idempotent no-op

        own_status = str(record.get("status") or "").strip()
        if own_status not in _LINK_ELIGIBLE_NEEDFIX_STATUSES:
            # Captured/unverified, deferred, transient and terminal records are
            # not claimable; skip the card lookup entirely and report the reason.
            residue.append(
                {
                    "needfix_id": nfid,
                    "reason": (
                        f"record status {own_status!r} is not yet linkable "
                        "(a manager must accept it first)"
                    ),
                }
            )
            continue

        candidate: str | None = None
        evidence: str | None = None
        deterministic_id = _deterministic_task_id_for(record)
        deterministic_card = (
            _safe_get_task(get_task_fn, deterministic_id) if deterministic_id else None
        )
        if deterministic_card is not None and _card_foreign_to_needfix_life(
            deterministic_card, nfid, record.get("created_at")
        ):
            # NF-2026-01032: an unrelated, older card already holds the reused
            # id; never adopt it -- convert mints the next successor id instead.
            deterministic_card = None
        if deterministic_card is not None:
            candidate, evidence = deterministic_id, "deterministic_id"
        else:
            live_refs = sorted(
                cid
                for cid in _explicit_card_refs(nfid)
                if _safe_get_task(get_task_fn, cid) is not None
            )
            if len(live_refs) == 1:
                candidate, evidence = live_refs[0], "explicit_reference"
            elif len(live_refs) > 1:
                residue.append(
                    {
                        "needfix_id": nfid,
                        "reason": (
                            f"ambiguous: {len(live_refs)} live cards carry an "
                            "explicit reference; refusing to guess"
                        ),
                    }
                )
                continue

        if candidate is None:
            residue.append(
                {
                    "needfix_id": nfid,
                    "reason": (
                        "no card carries the deterministic needfix id or an "
                        "explicit needfix reference"
                    ),
                }
            )
            continue

        try:
            link_existing_task(
                repo_root, nfid, candidate, get_task_fn, canonical_status_fn
            )
        except NeedFixError as exc:
            residue.append(
                {
                    "needfix_id": nfid,
                    "reason": f"card {candidate!r} found but not linkable: {exc}",
                }
            )
            continue
        newly_linked.append(
            {
                "needfix_id": nfid,
                "converted_task_id": candidate,
                "evidence": evidence,
            }
        )

    return {
        "definition": (
            "Unlinked NeedFix records are bound to a card only on evidence the "
            "store can verify: the deterministic needfix-{NF-ID} task id or an "
            "explicit needfix reference the card carries. Title, file-scope and "
            "timestamp similarity never establish a link. Idempotent and "
            "read-path safe."
        ),
        "auto_links": True,
        "total_records": len(records),
        "before_linked": before_linked,
        "after_linked": before_linked + len(newly_linked),
        "newly_linked": newly_linked,
        "newly_linked_count": len(newly_linked),
        "unlinked_remaining": residue,
        "unlinked_remaining_count": len(residue),
    }
