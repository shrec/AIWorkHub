"""Repository-scoped, preview-first retained-worktree quarantine lifecycle.

The dashboard never deletes a worktree directly. A read-only preview identifies
policy-aged worktrees owned by the current repository that no live task
attempt still holds: either clean and fully pushed, or a superseded rework
attempt whose local commits were deliberately never pushed (see
:func:`plan_worktree_reclaim`). An explicit user confirmation may atomically
move those exact entries into a same-volume quarantine. Restore is supported
during the bounded undo window; purge is a separate explicit action after
that deadline.

Automatic cleanup is separate: :func:`schedule_repository_cleanup` runs the
janitor (:func:`_run_repository_cleanup`), which deletes decided and ownerless
artifacts directly and quarantines nothing. Quarantine stays the manual tool.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from functools import partial
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from . import parallelism, repo_policy, task_store, worktree_storage
from .platform_io import AdvisoryLockTimeout, atomic_replace, lock_fd, unlock_fd
from .tool_guard_hook import SCRATCH_DIR
from .worker_workspace import (
    REWORK_DELTA_BLOB_DIRNAME,
    WorkspaceError,
    cleanup_workspace,
    configured_runtime_root,
    configured_worktree_root,
    has_verified_rework_delta,
    rework_delta_blob_refs,
)


SCHEMA_ID = "aiworkhub.storage_retention.v1"
MANIFEST_NAME = "manifest.json"
QUARANTINE_DIRNAME = ".aiworkhub-quarantine"
AUDIT_RELATIVE_PATH = Path(".aiworkhub/runtime/storage/retention.audit.jsonl")
LEGACY_LOG_RELATIVE_PATH = Path("logs")
CANONICAL_RUNTIME_RELATIVE_PATH = Path(".aiworkhub/runtime")
UNDO_DAYS = 7
_AUTO_HYGIENE_GUARD = threading.Lock()
_AUTO_HYGIENE_RUNNING: set[str] = set()
# Repositories that received a cleanup hint while their sweep was running; the
# running thread sweeps once more instead of dropping the hint.
_AUTO_HYGIENE_RERUN: set[str] = set()
_AUTO_HYGIENE_LAST: dict[str, dict[str, Any]] = {}
_AUTO_HYGIENE_TIMERS: dict[str, threading.Timer] = {}
_AUTO_HYGIENE_MAX_WAKE_SECONDS = 24 * 60 * 60
# Set on the thread running a janitor sweep, so a retention hint raised by one
# of its own steps cannot schedule another sweep.
_JANITOR_ACTIVE = threading.local()
# A card still uses the tree: cleanup refuses before touching anything. The one
# marker text for the worktrees step and both tree steps (NF-2026-03220).
LIVE_CANDIDATE_RETAINED_MARKER = "workspace_cleanup_live_candidate_retained:"
# Nothing without an owning task record is deleted younger than this: a launch
# creates its tree (or seals its delta) before the record that owns it lands.
JANITOR_MIN_AGE_SECONDS = 24 * 60 * 60
MAX_MANIFEST_BYTES = 512 * 1024
# When unattributed/foreign worktree bytes reach this share of the observed
# footprint, the preview flags it prominently (byte figure + count) so a short
# reclaim-candidate list can never read as "this repository is nearly clean"
# while gigabytes sit outside every reclamation path (see _unattributed_alert).
MATERIAL_UNATTRIBUTED_SHARE = 0.10
# Wall-clock ceiling for the read-only preview's on-disk measurement. The
# dashboard snapshot is already bounded because it measures in a background
# thread and serves a cached result; the preview acquires the identical bound
# (see :func:`preview`) so a per-file walk over hundreds of worktrees can never
# run to the caller's request timeout. Past this deadline the preview returns a
# result explicitly labelled incomplete rather than blocking.
PREVIEW_DEADLINE_SECONDS = 90.0
# Upper bound on any accepted wall-clock deadline. A preview measurement can
# never sanely need more than a day, and -- more importantly -- a finiteness
# check alone is not enough: an absurd-but-finite value such as ``1e300`` passes
# ``math.isfinite`` yet overflows the C timeout ``threading.Event.wait`` derives
# from it (seconds -> int64 nanoseconds), so the wait raises ``OverflowError``
# instead of honouring a bound. Anything above this ceiling is rejected, not
# clamped, for the same reason ``inf``/NaN are: a bound a caller can push past
# what the wait can represent is not a bound.
MAX_DEADLINE_SECONDS = 86_400.0
# Canonical lifecycle states in which a card can never launch again, so any
# ``rework_predecessor`` it once referenced is genuinely superseded and stays
# reclaimable. Every other state (pending/processing/review/blocked) keeps its
# predecessor attempt protected. Keyed on lifecycle only -- never mtime/age.
_FINISHED_STATUSES = frozenset({"finished", "archived", "superseded"})
_TERMINAL_NEEDFIX_STATUSES = frozenset({"rejected", "duplicate", "resolved", "archived"})
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
# A worktree HEAD recorded in a manifest is either a raw object name (sha1 or
# sha256) or a symbolic ref. Reconstructing a pruned registration writes this
# verbatim into the admin ``HEAD`` file, so it is validated before it is trusted.
_HEAD_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64}|ref: refs/[^\s]+)$")


class StorageRetentionError(RuntimeError):
    pass


def _repo_id(repo_root: Path) -> str:
    readiness = task_store.storage_readiness(repo_root)
    if not readiness.ready or not readiness.repo_id:
        raise StorageRetentionError(f"repository_storage_not_ready:{readiness.reason}")
    return readiness.repo_id


def _policy(repo_root: Path) -> tuple[int, int]:
    try:
        retention = repo_policy.load_policy(repo_root)["retention"]
        return int(retention["terminal_runs_days"]), int(retention["worktree_max_bytes"])
    except (KeyError, TypeError, ValueError, repo_policy.RepoPolicyError):
        defaults = repo_policy.DEFAULT_POLICY["retention"]
        return int(defaults["terminal_runs_days"]), int(defaults["worktree_max_bytes"])


def _terminal_needfix_task_ids(repo_root: Path) -> tuple[set[str], bool]:
    """Return converted tasks whose owning NeedFix is explicitly terminal.

    NeedFix's own lifecycle is the outer authority: archived/resolved/rejected/
    duplicate records are closed even if an old converted task row was left
    blocked.  Such stale rows must not pin a predecessor forever.  The read is
    bounded to one indexed status query and fails closed; an absent NeedFix
    database simply means there are no NeedFix-owned exemptions.
    """
    db_path = repo_root / ".aiworkhub" / "tasking" / "needfix.sqlite"
    if not db_path.is_file():
        return set(), True
    try:
        ro_uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(ro_uri, uri=True, timeout=5.0)
        try:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout=5000")
            placeholders = ",".join("?" for _ in _TERMINAL_NEEDFIX_STATUSES)
            rows = conn.execute(
                f"SELECT converted_task_id FROM needfix "
                f"WHERE status IN ({placeholders}) AND converted_task_id IS NOT NULL",
                tuple(sorted(_TERMINAL_NEEDFIX_STATUSES)),
            ).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return set(), False
    return {str(row[0]).strip() for row in rows if str(row[0] or "").strip()}, True


def _blocked_terminal_candidate_request_ids(
    card_json: Mapping[str, Any],
) -> frozenset[str]:
    """Every request id a ``blocked`` card's own terminal failure still implicates.

    ``task_store.mark_terminal_failure`` parks a post-launch failure (e.g.
    ``finalize_failed``) in the canonical ``blocked`` bucket WITHOUT clearing
    ``launch_request_id`` -- the worktree that failed is the one both that
    field and the recorded ``terminal_failure``/``terminal_review`` still name.
    A card blocked for any OTHER reason (a manager ``reject_review(...,
    to="blocked")`` park, for instance) carries no such record, so this
    returns an empty set and earns the card no new protection: only a genuine
    operational terminal failure -- a substatus in
    ``task_store.MARK_TERMINAL_FAILURE_SUBSTATUSES`` -- names a still-needed
    candidate, never a blanket rule for every blocked card or every past
    attempt it ever made.

    When the card's own ``launch_request_id`` and the recorded
    ``terminal_failure``/``terminal_review`` envelopes DISAGREE the retained
    identity is ambiguous: the evidence cannot say which worktree actually
    holds the failed finalize attempt. Collapsing them (the prior behaviour --
    one ``recorded_request_id`` chosen from ``terminal_failure`` else
    ``terminal_review``, then unioned only with the launch id) silently dropped
    the third envelope's distinct id, converting that ambiguity into reclaim
    permission for the worktree it named -- a fail-open bug. Every nonempty id
    is instead collected INDEPENDENTLY from all three envelopes
    (``terminal_failure``, ``terminal_review`` AND ``launch_request_id``), so
    protection fails CLOSED across a three-way disagreement: a mismatched or
    malformed terminal identity can never manufacture reclaim permission for a
    worktree that might still hold the only copy of that finalize attempt. A
    record carrying no usable request id at all names no worktree, so it
    protects nothing (there is nothing to reclaim either).
    """
    terminal_review = card_json.get("terminal_review")
    terminal_failure = card_json.get("terminal_failure")
    substatus = str(
        card_json.get("terminal_substatus")
        or (terminal_review.get("substatus") if isinstance(terminal_review, dict) else "")
        or (terminal_failure.get("substatus") if isinstance(terminal_failure, dict) else "")
        or ""
    )
    if substatus not in task_store.MARK_TERMINAL_FAILURE_SUBSTATUSES:
        return frozenset()
    implicated: list[str] = []
    for envelope in (terminal_failure, terminal_review):
        if isinstance(envelope, dict):
            implicated.append(str(envelope.get("request_id") or "").strip())
    implicated.append(str(card_json.get("launch_request_id") or "").strip())
    return frozenset(rid for rid in implicated if rid)


def _is_unfinished_card_attempt(
    worktree: Mapping[str, Any], unfinished_cards: frozenset[str] | set[str]
) -> bool:
    """True when the request ledger ties ``worktree`` to a card still open.

    A relaunch moves the card's ``launch_request_id`` on, so an older attempt is
    named by no card field; only its ledger owner links it back. That attempt's
    worktree lives until the card is finished, archived, superseded or closed by
    a terminal NeedFix. The one predicate shared by the planner, the partial
    preview sink and the quarantine commit-time recheck, so they cannot disagree.
    """
    return (
        worktree.get("ownership_source") == "request_ledger"
        and str(worktree.get("owner_task_id") or "") in unfinished_cards
    )


def _protected_attempt_ids(
    repo_root: Path,
) -> tuple[dict[str, str], bool, dict[str, list[str]], set[str], set[str]]:
    """Worktree ids a live attempt or in-flight rework lineage still holds.

    A worktree is protected -- and therefore never a quarantine candidate --
    while any of these hold, keyed strictly on the canonical card lifecycle
    (never on file mtime, age, or recency):

    * ``live_worker`` -- it is the *current* claimed attempt of a card that is
      actively ``processing`` or ``review`` (the newest attempt under
      evaluation), recorded by the claim path in ``card_json`` as
      ``launch_request_id``.
    * ``blocked_terminal_candidate_retained`` -- a card that is ``blocked`` by
      its own genuine operational terminal failure (a substatus in
      ``task_store.MARK_TERMINAL_FAILURE_SUBSTATUSES``, e.g. ``finalize_failed``)
      still names this exact request id via ``terminal_failure``/
      ``terminal_review`` and ``launch_request_id`` alike (see
      :func:`_blocked_terminal_candidate_request_ids`). ``mark_terminal_failure``
      never clears ``launch_request_id`` when it parks the card, so the
      worktree that failed is the only copy of that finalize attempt's
      evidence; a card merely parked ``blocked`` by a manager review
      (``reject_review(..., to="blocked")``) carries no such record and earns
      no protection here. When the recorded terminal id and
      ``launch_request_id`` disagree the identity is ambiguous, so BOTH are
      retained (fail closed) rather than granting reclaim permission on either.
    * ``rework_predecessor_retained`` -- it is referenced as the
      ``rework_predecessor`` of a card that has NOT yet reached a finished
      lifecycle state. A card rejected back to ``pending`` (or otherwise still
      ``processing``/``review``/``blocked``) can relaunch, and the launcher
      overlays this predecessor's changed files into the successor attempt
      (see ``worker_workspace._materialize_rework_predecessor``); reclaiming it
      would strand the card with ``rework_predecessor_workspace_missing`` and
      silently destroy work no successor has replaced. Protection ends only
      once the referencing card itself reaches a finished state
      (``finished``/``archived``/``superseded``) -- i.e. once a successor has
      genuinely been sealed -- so genuinely superseded lineage stays
      reclaimable and an over-cap repository can still force reclamation.

    ``accepted_request_id`` is populated only once a review is ACCEPTED and the
    card has already flipped to ``finished``, so a card genuinely
    ``processing``/``review`` always has it empty -- keying protection on it
    left every live attempt unprotected.

    Liveness is resolved with one unbounded read of the canonical ``tasks``
    table's lifecycle columns, not through ``task_store.list_tasks``: that
    reader's SQL ``LIMIT`` is capped at 5000 rows no matter what value is
    passed, so on a repository whose live-task count exceeds it, rows would
    silently fall outside the window and lose protection -- and any other
    fixed row cap would carry the identical defect under a different number.
    Reading every row's (status, worker_status, archived_at, card_json) is a
    single query whose bound is the exact size of the ``tasks`` table, which
    can never itself exclude a live card.

    Returns ``(protected, verified, pinned_by, terminal_tasks, unfinished_cards)``.
    ``protected`` maps each protected request id to its reason. ``pinned_by``
    maps each ``rework_predecessor_retained`` worktree id to the sorted list of
    card ids still pinning it, so the preview can report how much storage is held
    by in-flight rework lineage AND which cards hold it -- an operator can then
    see a bounded, named standoff (see :func:`plan_worktree_reclaim`) rather than
    a silent one. ``unfinished_cards`` is the id of every card that is neither
    finished/archived/superseded nor closed by a terminal NeedFix: a worker that
    dies leaves its card pending or blocked, so the attempts the request ledger
    ties to such a card keep their worktrees (see
    :func:`_is_unfinished_card_attempt`). ``verified`` is False when task lineage
    could not be read at all, so the caller fails closed rather than guessing
    that an unreadable attempt is safe to reclaim.
    """
    protected: dict[str, str] = {}
    pinned_by: dict[str, list[str]] = {}
    terminal_tasks: set[str] = set()
    unfinished_cards: set[str] = set()
    terminal_needfix_tasks, needfix_lineage_verified = _terminal_needfix_task_ids(repo_root)
    try:
        db_path = task_store.canonical_db_path(repo_root)
        # Path().resolve().as_uri() percent-encodes '#' as %23; the raw
        # f"file:{db_path}?mode=ro" form lets a '#' in the path start a URI
        # fragment, silently dropping ?mode=ro so SQLite opens the connection
        # read-write and create-if-missing at a truncated path.
        conn = task_store.connect_readonly(db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            task_store.register_canonical_status_sql(conn)
            finished = tuple(sorted(_FINISHED_STATUSES))
            # Still ONE unbounded read of every row (no LIMIT), but streamed:
            # the cursor is iterated, so only one card's text and dict are alive
            # at a time. A finished row reads nothing from its card beyond "is
            # it a JSON object"; when SQLite proves that, its card_json never
            # reaches Python at all.
            rows = conn.execute(
                "SELECT task_id, status, worker_status, archived_at, dict_proven, "
                "CASE WHEN dict_proven THEN NULL ELSE card_json END AS card_json "
                "FROM (SELECT task_id, status, worker_status, archived_at, card_json, "
                f"CASE WHEN {task_store.CANONICAL_STATUS_SQL_FUNCTION}"
                "(status, worker_status, archived_at) IN "
                f"({', '.join('?' for _ in finished)}) THEN "
                f"{task_store.card_json_object_proven_sql(conn)} ELSE 0 END "
                "AS dict_proven FROM tasks)",
                finished,
            )
            for row in rows:
                status = task_store.canonical_status(dict(row))
                card_id = str(row["task_id"] or "").strip()
                closed_by_needfix = (
                    needfix_lineage_verified and card_id in terminal_needfix_tasks
                )
                card_unfinished = status not in _FINISHED_STATUSES and not closed_by_needfix
                # Before the card_json parse: a corrupt record must not drop an open card.
                if card_id and card_unfinished:
                    unfinished_cards.add(card_id)
                if row["dict_proven"]:
                    # A proven JSON object is all a finished row ever reads.
                    if card_id and status in _FINISHED_STATUSES:
                        terminal_tasks.add(card_id)
                    continue
                try:
                    card_json = json.loads(row["card_json"] or "{}")
                except json.JSONDecodeError:
                    card_json = {}
                if not isinstance(card_json, dict):
                    continue
                if card_id and status in _FINISHED_STATUSES:
                    terminal_tasks.add(card_id)
                if status in ("processing", "review"):
                    request_id = str(card_json.get("launch_request_id") or "").strip()
                    if request_id and not closed_by_needfix:
                        protected[request_id] = "live_worker"
                if status == "blocked" and not closed_by_needfix:
                    for blocked_request_id in _blocked_terminal_candidate_request_ids(card_json):
                        protected.setdefault(
                            blocked_request_id, "blocked_terminal_candidate_retained"
                        )
                if card_unfinished:
                    predecessor = card_json.get("rework_predecessor")
                    if isinstance(predecessor, dict):
                        predecessor_id = str(predecessor.get("request_id") or "").strip()
                        if predecessor_id and not has_verified_rework_delta(
                            predecessor, authority_repo=repo_root
                        ):
                            protected.setdefault(predecessor_id, "rework_predecessor_retained")
                            if card_id:
                                holders = pinned_by.setdefault(predecessor_id, [])
                                if card_id not in holders:
                                    holders.append(card_id)
        finally:
            conn.close()
    except (task_store.TaskStoreError, sqlite3.Error, OSError):
        return {}, False, {}, set(), set()
    for holders in pinned_by.values():
        holders.sort()
    return protected, True, pinned_by, terminal_tasks, unfinished_cards


# NF-2026-02455: the janitor re-ran the full card-lineage scan above on every
# sweep -- 19% of an idle MCP server's CPU as a leaf. Only the janitor
# (:func:`_janitor_liveness`) reads through this memo; the preview, the
# quarantine commit-time recheck and restore keep calling the scan directly.
# An entry is reused only while (a) the task store's change mark -- the newest
# non-usage ``task_events`` row (claims, terminal outcomes, reviews) and the
# ``tasks`` row count and newest update -- and the NeedFix lineage file stamps
# are unchanged, and (b) it is younger than the TTL, which bounds what no mark
# can see (a ``tasks`` UPDATE that leaves ``updated_at`` alone, the rework-delta
# blobs ``has_verified_rework_delta`` reads; a blob vanishing is the only
# fail-open direction, so the TTL stays short). ``usage_record`` appends are
# deliberately outside the mark: the scan reads no event, and workers append
# usage continuously. The mark is read BEFORE the scan, so a write racing the
# scan leaves a mark the next sweep no longer matches. Unverified lineage and
# an unreadable mark are never cached (fail closed).
LINEAGE_MEMO_TTL_SECONDS = 60.0
_LINEAGE_MEMO_MAX_REPOS = 8
_LINEAGE_MEMO_LOCK = threading.Lock()
_LINEAGE_MEMO: dict[str, dict[str, Any]] = {}
LINEAGE_MEMO_STATS: dict[str, int] = {
    "hits": 0, "misses": 0, "mark_unavailable": 0, "unverified": 0,
}


def _lineage_clock() -> float:
    return time.monotonic()


def _file_stamp(path: Path) -> tuple[int, int] | None:
    """``(mtime_ns, size)``; ``None`` when absent. Any other error propagates."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return (info.st_mtime_ns, info.st_size)


def _lineage_change_mark(repo_root: Path) -> tuple[Any, ...]:
    """Everything the card-lineage scan reads that a cheap mark can see."""
    marks = task_store.cost_ledger_marks(repo_root)
    needfix_db = repo_root / ".aiworkhub" / "tasking" / "needfix.sqlite"
    return (
        str(repo_root),
        tuple(marks["store_fingerprint"]),
        _file_stamp(needfix_db),
        _file_stamp(needfix_db.with_name(needfix_db.name + "-wal")),
    )


def _copy_lineage(
    result: tuple[dict[str, str], bool, dict[str, list[str]], set[str], set[str]],
) -> tuple[dict[str, str], bool, dict[str, list[str]], set[str], set[str]]:
    """An independent copy: callers own (and may mutate) what they receive."""
    protected, verified, pinned_by, terminal_tasks, unfinished_cards = result
    return (
        dict(protected),
        verified,
        {key: list(holders) for key, holders in pinned_by.items()},
        set(terminal_tasks),
        set(unfinished_cards),
    )


def _janitor_protected_attempt_ids(
    repo_root: Path,
) -> tuple[dict[str, str], bool, dict[str, list[str]], set[str], set[str]]:
    """:func:`_protected_attempt_ids`, reused while the task store is unchanged."""
    key = str(repo_root)
    try:
        mark = _lineage_change_mark(repo_root)
    except (task_store.TaskStoreError, sqlite3.Error, OSError, KeyError, TypeError, ValueError):
        with _LINEAGE_MEMO_LOCK:
            LINEAGE_MEMO_STATS["mark_unavailable"] += 1
        return _protected_attempt_ids(repo_root)
    now = _lineage_clock()
    # The scan itself is part of the key: a replaced scanner (a reload, a test
    # double) is never answered with the previous one's result.
    scan = _protected_attempt_ids
    with _LINEAGE_MEMO_LOCK:
        entry = _LINEAGE_MEMO.get(key)
        if (
            entry is not None
            and entry["scan"] is scan
            and entry["mark"] == mark
            and 0.0 <= now - entry["at"] < LINEAGE_MEMO_TTL_SECONDS
        ):
            LINEAGE_MEMO_STATS["hits"] += 1
            return _copy_lineage(entry["result"])
        LINEAGE_MEMO_STATS["misses"] += 1
    result = scan(repo_root)
    with _LINEAGE_MEMO_LOCK:
        _LINEAGE_MEMO.pop(key, None)
        if not result[1]:
            LINEAGE_MEMO_STATS["unverified"] += 1
            return result
        while len(_LINEAGE_MEMO) >= _LINEAGE_MEMO_MAX_REPOS:
            _LINEAGE_MEMO.pop(next(iter(_LINEAGE_MEMO)))
        _LINEAGE_MEMO[key] = {
            "scan": scan, "mark": mark, "at": now, "result": _copy_lineage(result),
        }
    return result


_COMBINED_VALIDATION_PREFIXES = ("union2_", "union_")
# NF-2026-02954: the base trees a stage builds beside a union. Neither name
# carries its source attempt: ``nbase_`` + 16 hex
# (``accept_neighbour_tests.base_commit_workspace``), ``hostbase_`` + 32 hex
# (``host_validation_stage`` ``build_base``).
_BASE_VALIDATION_ID_RE = re.compile(r"^(?:nbase_[0-9a-f]{16}|hostbase_[0-9a-f]{32})$")


def _is_combined_validation_id(worktree_id: str) -> bool:
    """True for any combined-validation union name, live or not (by prefix)."""
    return worktree_id.startswith(_COMBINED_VALIDATION_PREFIXES)


def _is_validation_tree_id(worktree_id: str) -> bool:
    """True for every tree the validation_trees janitor step owns (NF-2026-02954)."""
    return _is_combined_validation_id(worktree_id) or bool(
        _BASE_VALIDATION_ID_RE.fullmatch(worktree_id)
    )


def _is_lower_hex(text: str) -> bool:
    return all(char in "0123456789abcdef" for char in text)


def _combined_validation_key(worktree_id: str) -> tuple[str, str] | None:
    """How a union name binds its source: ``("digest", d)``/``("prefix", p)``; None if malformed.

    The current union name binds a digest of the FULL source ID. The legacy
    name carried only its first 70 characters; that conservative fallback is
    kept while old MCP processes may still create in-flight unions.
    """
    if worktree_id.startswith("union2_"):
        source_digest, separator, nonce = worktree_id[7:].rpartition("_")
        if (
            separator
            and len(source_digest) == 32
            and _is_lower_hex(source_digest)
            and len(nonce) == 16
            and _is_lower_hex(nonce)
        ):
            return ("digest", source_digest)
        return None
    if worktree_id.startswith("union_"):
        source_prefix, separator, nonce = worktree_id[6:].rpartition("_")
        if separator and len(nonce) == 16 and _is_lower_hex(nonce):
            return ("prefix", source_prefix)
    return None


def _combined_source_keys(source_id: str) -> tuple[tuple[str, str], tuple[str, str]]:
    """Every :func:`_combined_validation_key` a union built for ``source_id`` can carry."""
    return (
        ("digest", hashlib.sha256(source_id.encode("utf-8")).hexdigest()[:32]),
        ("prefix", source_id[:70]),
    )


def _is_live_combined_validation(
    worktree_id: str, protected_ids: Mapping[str, str]
) -> bool:
    key = _combined_validation_key(worktree_id)
    return key is not None and any(
        reason == "live_worker" and key in _combined_source_keys(source_id)
        for source_id, reason in protected_ids.items()
    )


def plan_worktree_reclaim(
    repo_root: Path | str,
    scan: Mapping[str, Any],
    *,
    min_age_days: int,
    max_bytes: int,
    current_bytes: int,
    now: float | None = None,
    lineage: tuple[Any, ...] | None = None,
) -> dict[str, Any]:
    """Lineage-aware split of a worktree scan into reclaim vs. keep.

    Mirrors :func:`worktree_storage.plan_cleanup`'s shape, but a worktree is
    eligible once no live task attempt still holds it -- not merely once it is
    git-clean and fully pushed. A superseded rework attempt commonly carries
    local commits that were deliberately never pushed (the rework replaced
    them), which made the pure git-state check protect it forever regardless
    of rejection count. Orphaned worktrees (broken Git metadata) remain
    excluded unless an exact request-ledger owner is independently terminal;
    unknown, foreign and nonterminal ownership stays fail-closed.

    When ``current_bytes`` exceeds ``max_bytes``, the oldest eligible-but-
    under-age superseded worktrees are pulled forward (oldest modified first)
    until the projection clears the cap or the pool is exhausted, so a policy
    breach is never reported as nothing to reclaim.

    A request-ledger-owned worktree whose card is not finished, archived or
    superseded (and not closed by a terminal NeedFix) is kept as
    ``unfinished_card_attempt`` whatever its age: a worker that dies leaves its
    card pending or blocked, and every attempt of that card -- older attempts of
    a relaunched card included -- must survive until the card is closed. It is
    never reclaimable, so the over-cap pass cannot pull it forward either.

    ``now`` is an explicit as-of Unix timestamp used to compute each
    worktree's age from its ``modified_at_epoch``. It defaults to the real
    current time; callers (tests included) may inject a synthetic value so
    age can be exercised deterministically without mutating filesystem
    mtimes.

    ``lineage`` is a :func:`_protected_attempt_ids` result the caller already
    read (NF-2026-03131: the read-only storage status scans card lineage once
    per measurement). This function deletes nothing; a destructive caller
    never passes it and keeps its own fresh scan.
    """
    root = Path(repo_root).resolve()
    protected_ids, lineage_verified, pinned_by, terminal_tasks, unfinished_cards = (
        _protected_attempt_ids(root) if lineage is None else _copy_lineage(lineage)
    )
    terminal_needfix_tasks, needfix_lineage_verified = _terminal_needfix_task_ids(root)
    minimum_age_seconds = max(0, min(int(min_age_days), 3650)) * 86400
    validated_now = _resolve_now(now)
    effective_now = time.time() if validated_now is None else validated_now

    would_keep: list[dict[str, Any]] = []
    reclaimable: list[dict[str, Any]] = []
    # Why each kept worktree is being retained, so the preview can distinguish a
    # live worker from a retained rework predecessor without reading the code.
    protection_reasons: dict[str, str] = {}
    for wt in scan.get("worktrees") or []:
        wt_id = str(wt.get("id") or "")
        # The request ledger names only the source attempt; the union is an
        # ephemeral child that must survive until that attempt leaves review.
        if _is_live_combined_validation(wt_id, protected_ids):
            would_keep.append(wt)
            protection_reasons[wt_id] = "live_combined_validation"
            continue
        terminal_needfix_orphan = (
            needfix_lineage_verified
            and wt.get("ownership_source") == "request_ledger"
            and str(wt.get("owner_task_id") or "") in terminal_needfix_tasks
        )
        terminal_task_orphan = (
            lineage_verified
            and wt.get("ownership_source") == "request_ledger"
            and str(wt.get("owner_task_id") or "") in terminal_tasks
        )
        if (
            wt.get("class") == worktree_storage.CLASS_ORPHANED
            and not terminal_needfix_orphan
            and not terminal_task_orphan
        ):
            would_keep.append(wt)
            protection_reasons[wt_id] = "orphaned"
            continue
        if wt_id in protected_ids:
            would_keep.append(wt)
            protection_reasons[wt_id] = protected_ids[wt_id]
            continue
        # Kept before the reclaimable list, so neither age nor the over-cap pass
        # can ever reach an attempt of a card that is still open.
        if _is_unfinished_card_attempt(wt, unfinished_cards):
            would_keep.append(wt)
            protection_reasons[wt_id] = "unfinished_card_attempt"
            continue
        if (
            wt.get("class") == worktree_storage.CLASS_REMOVABLE_SAFE
            or lineage_verified
            or terminal_needfix_orphan
            or terminal_task_orphan
        ):
            if terminal_needfix_orphan:
                wt = dict(wt, reclaim_authority="terminal_needfix_request_ledger")
            elif terminal_task_orphan:
                wt = dict(wt, reclaim_authority="terminal_task_request_ledger")
            reclaimable.append(wt)
        else:
            # Dirty/unpushed and card lineage could not be verified: fail closed.
            would_keep.append(wt)
            protection_reasons[wt_id] = "lineage_unverified"

    would_remove = [
        wt for wt in reclaimable
        if (effective_now - float(wt.get("modified_at_epoch") or 0.0)) >= minimum_age_seconds
    ]
    under_age = [wt for wt in reclaimable if wt not in would_remove]
    would_keep.extend(under_age)
    for wt in under_age:
        protection_reasons.setdefault(str(wt.get("id") or ""), "under_age")

    if current_bytes > max_bytes:
        projected = current_bytes - sum(int(wt.get("size_bytes") or 0) for wt in would_remove)
        for wt in sorted(under_age, key=lambda item: float(item.get("modified_at_epoch") or 0.0)):
            if projected <= max_bytes:
                break
            would_remove.append(wt)
            would_keep.remove(wt)
            protection_reasons.pop(str(wt.get("id") or ""), None)
            projected -= int(wt.get("size_bytes") or 0)

    # Rework-predecessor lineage is pinned while its card is not finished, and
    # the over-cap forcing path above deliberately cannot evict it -- reclaiming
    # an in-flight predecessor is the exact data loss this planner exists to
    # prevent. That protection has no upper bound, so a card abandoned in
    # ``pending`` pins its predecessor's bytes indefinitely. Rather than let that
    # be a silent standoff between two correct rules, surface it: report the
    # pinned bytes and the exact cards holding them as their own preview line. If
    # ``pinned_predecessor_bytes`` alone exceeds the cap, the correct escalation
    # is human, not a planner override -- resolve or finish the naming cards (so
    # their pin lifts and the lineage becomes reclaimable normally), never quietly
    # evict a predecessor a live card still needs.
    #
    # Membership is keyed on ``pinned_by`` -- every worktree a non-finished card
    # references as its ``rework_predecessor`` -- NOT on the single displayed
    # ``protection_reason``. A worktree can be pinned for two reasons at once: if
    # it is ALSO the live worker of another card its reason reads ``live_worker``,
    # yet it is still a pinned predecessor holding storage a live card needs.
    # Keying on the reason string dropped exactly that overlap from the bytes an
    # operator reads, under-reporting the case most likely to matter; count it
    # under both instead.
    pinned_predecessors: list[dict[str, Any]] = []
    for wt in would_keep:
        wt_id = str(wt.get("id") or "")
        if wt_id not in pinned_by:
            continue
        pinned_predecessors.append({
            "id": wt_id,
            "size_bytes": int(wt.get("size_bytes") or 0),
            "pinned_by": list(pinned_by.get(wt_id, [])),
        })
    pinned_predecessors.sort(key=lambda item: item["id"])
    pinned_predecessor_bytes = sum(item["size_bytes"] for item in pinned_predecessors)

    return {
        "base": scan.get("base"),
        "would_remove": would_remove,
        "would_keep": would_keep,
        "reclaim_bytes": sum(int(wt.get("size_bytes") or 0) for wt in would_remove),
        "kept_bytes": sum(int(wt.get("size_bytes") or 0) for wt in would_keep),
        "lineage_verified": lineage_verified,
        "protection_reasons": protection_reasons,
        "pinned_predecessors": pinned_predecessors,
        "pinned_predecessor_bytes": pinned_predecessor_bytes,
    }


# How many of the largest kept trees the storage status names (NF-2026-02725).
KEPT_TREE_REPORT_LIMIT = 10


def summarize_kept_bytes(
    plan: Mapping[str, Any], *, limit: int = KEPT_TREE_REPORT_LIMIT
) -> dict[str, Any]:
    """Explain a plan's kept bytes: totals per protection reason, largest trees.

    Reads only :func:`plan_worktree_reclaim`'s own ``would_keep`` and
    ``protection_reasons``, so "safe reclaimable 0 B" is shown next to the
    exact reasons holding the bytes. A kept tree with no recorded reason is
    counted as ``protected`` (the preview's own label), never dropped.
    """
    reasons = plan.get("protection_reasons") or {}
    by_reason: dict[str, dict[str, int]] = {}
    rows: list[dict[str, Any]] = []
    for wt in plan.get("would_keep") or []:
        wt_id = str(wt.get("id") or "")
        reason = str(reasons.get(wt_id) or "protected")
        size = int(wt.get("size_bytes") or 0)
        bucket = by_reason.setdefault(reason, {"count": 0, "bytes": 0})
        bucket["count"] += 1
        bucket["bytes"] += size
        rows.append({"id": wt_id, "reason": reason, "size_bytes": size})
    rows.sort(key=lambda row: (-row["size_bytes"], row["id"]))
    bounded = max(0, min(int(limit), 100))
    return {
        "kept_by_reason": dict(sorted(by_reason.items())),
        "largest_kept": rows[:bounded],
    }


def _quarantine_root(repo_root: Path, base: Path) -> Path:
    return base / QUARANTINE_DIRNAME / _repo_id(repo_root)


def _ensure_quarantine_root(repo_root: Path, base: Path) -> Path:
    parent = base / QUARANTINE_DIRNAME
    parent.mkdir(mode=0o700, exist_ok=True)
    root = _quarantine_root(repo_root, base)
    root.mkdir(mode=0o700, exist_ok=True)
    for candidate in (parent, root):
        info = candidate.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise StorageRetentionError("retention_quarantine_root_invalid")
    if root.resolve().parent != parent.resolve() or parent.resolve().parent != base:
        raise StorageRetentionError("retention_quarantine_root_escape")
    return root


def _read_quarantine_root(repo_root: Path, base: Path) -> Path | None:
    root = _quarantine_root(repo_root, base)
    try:
        info = root.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StorageRetentionError("retention_quarantine_root_invalid") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise StorageRetentionError("retention_quarantine_root_invalid")
    if root.resolve().parent.parent != base:
        raise StorageRetentionError("retention_quarantine_root_escape")
    return root


def _verified_batch(repo_root: Path, base: Path, batch_id: str) -> Path:
    if not _ID_RE.fullmatch(batch_id):
        raise StorageRetentionError("retention_batch_id_invalid")
    qroot = _ensure_quarantine_root(repo_root, base)
    batch = qroot / batch_id
    try:
        info = batch.lstat()
    except OSError as exc:
        raise StorageRetentionError("retention_batch_not_found") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise StorageRetentionError("retention_batch_invalid")
    if batch.resolve().parent != qroot.resolve():
        raise StorageRetentionError("retention_batch_escape")
    return batch


def repo_storage_footprint(
    repo_root: Path | str, *, base: Path | None = None, progress: Any | None = None
) -> dict[str, Any]:
    """Single, shared definition of on-disk footprint bytes for every
    ``worktree_max_bytes`` cap comparison across this subsystem's surfaces
    (the retention preview and the dashboard telemetry), so they can never
    silently disagree about what "current bytes" means.

    Repo-scoped worktree bytes alone under-report usage on a repository whose
    legacy ``logs/`` tree or ``.aiworkhub/runtime`` canonical data are large;
    ``observed_total_bytes`` -- global worktree bytes plus both of those -- is
    the authoritative figure for cap comparisons.

    The repo-scoped scan and the global aggregate come from ONE pass over the
    worktree tree (``scan_worktrees`` returns ``global_summary`` alongside the
    repo-scoped ``summary``): the previous two separate full walks each re-ran
    per-worktree git state over every entry, which -- together with the runtime
    subtotal re-walking the worktree bytes a third time -- is why the measurement
    could not finish. The runtime subtotal now prunes the worktree base (it lives
    under ``.aiworkhub/runtime``) so those bytes are walked and counted once.
    ``progress`` is threaded to the scan so a deadline-limited preview can report
    the candidates it did establish.
    """
    root = Path(repo_root).resolve()
    worktree_base = (base or configured_worktree_root(root)).resolve()
    legacy_log_root = root / LEGACY_LOG_RELATIVE_PATH
    canonical_runtime_root = root / CANONICAL_RUNTIME_RELATIVE_PATH
    components = (
        (
            "scan",
            lambda: worktree_storage.scan_worktrees(
                worktree_base, with_sizes=True, repo_root=root, progress=progress
            ),
        ),
        (
            "legacy_log_bytes",
            lambda: (
                worktree_storage.directory_size_bytes(legacy_log_root)
                if legacy_log_root.is_dir() and not legacy_log_root.is_symlink()
                else 0
            ),
        ),
        (
            "canonical_runtime_bytes",
            lambda: (
                worktree_storage.directory_size_bytes(
                    canonical_runtime_root, exclude=[worktree_base]
                )
                if canonical_runtime_root.is_dir()
                and not canonical_runtime_root.is_symlink()
                else 0
            ),
        ),
    )
    worker_count, _selection = parallelism.compute_worker_count(
        candidate_count=len(components), reserve=1, ceiling=len(components)
    )
    values: dict[str, Any] = {}
    if worker_count == 1:
        for name, component in components:
            values[name] = component()
    else:
        executor = ThreadPoolExecutor(
            max_workers=worker_count, thread_name_prefix="aiworkhub-retention-component"
        )
        futures = {executor.submit(component): name for name, component in components}
        try:
            for future in as_completed(futures):
                name = futures[future]
                try:
                    values[name] = future.result()
                except BaseException as exc:
                    _publish_component_failure(exc)
                    raise
        finally:
            # Futures cannot safely be cancelled once their filesystem walk has
            # started. Keep the composite worker alive (and its single-flight key
            # fenced) until every such sibling has terminated.
            executor.shutdown(wait=True, cancel_futures=True)
    scan = values["scan"]
    global_summary = scan.get("global_summary") or scan.get("summary") or {}
    repository_worktree_bytes = int(scan.get("summary", {}).get("total_bytes") or 0)
    global_worktree_bytes = int(global_summary.get("total_bytes") or 0)
    repository_worktree_count = int(scan.get("summary", {}).get("count") or 0)
    global_worktree_count = int(global_summary.get("count") or 0)
    legacy_log_bytes = int(values["legacy_log_bytes"])
    canonical_runtime_bytes = int(values["canonical_runtime_bytes"])
    observed_total_bytes = global_worktree_bytes + legacy_log_bytes + canonical_runtime_bytes
    return {
        "base": worktree_base,
        "scan": scan,
        "observed_total_bytes": observed_total_bytes,
        "canonical_runtime_bytes": canonical_runtime_bytes,
        "legacy_log_bytes": legacy_log_bytes,
        "global_worktree_bytes": global_worktree_bytes,
        "repository_worktree_bytes": repository_worktree_bytes,
        "unattributed_or_foreign_worktree_bytes": max(
            0, global_worktree_bytes - repository_worktree_bytes
        ),
        "repository_worktree_count": repository_worktree_count,
        "global_worktree_count": global_worktree_count,
        "unattributed_or_foreign_worktree_count": max(
            0, global_worktree_count - repository_worktree_count
        ),
        "legacy_log_status": (
            "present_unmanaged" if legacy_log_bytes else "absent_or_empty"
        ),
    }


def _unattributed_alert(footprint: Mapping[str, Any]) -> dict[str, Any]:
    """Prominent flag when unattributed/foreign worktrees are a material share.

    A short reclaim-candidate list next to a large unattributed footprint reads
    as "nearly clean" while gigabytes sit outside every reclamation path. When
    that unattributed share crosses :data:`MATERIAL_UNATTRIBUTED_SHARE` of the
    observed footprint, the preview says so up front -- with the byte figure and
    the count -- and names the explicit recovery action, so the false impression
    cannot survive a glance at the candidate count alone.
    """
    observed = int(footprint.get("observed_total_bytes") or 0)
    unattributed_bytes = int(footprint.get("unattributed_or_foreign_worktree_bytes") or 0)
    count = int(footprint.get("unattributed_or_foreign_worktree_count") or 0)
    share = (unattributed_bytes / observed) if observed > 0 else 0.0
    material = unattributed_bytes > 0 and count > 0 and share >= MATERIAL_UNATTRIBUTED_SHARE
    message = ""
    if material:
        message = (
            f"{count} worktree(s) totalling "
            f"{worktree_storage._human_bytes(unattributed_bytes)} are unattributed or "
            "foreign and are NOT covered by the reclaim candidates below; run "
            "recover_stranded_worktrees() to re-register or reclaim them."
        )
    return {
        "material": material,
        "bytes": unattributed_bytes,
        "count": count,
        "share": round(share, 4),
        "threshold_share": MATERIAL_UNATTRIBUTED_SHARE,
        "recovery_action": "storage_retention.recover_stranded_worktrees",
        "message": message,
    }


def _preview_payload(
    repo_root: Path,
    base: Path,
    *,
    now: float | None = None,
    progress: "_PreviewProgress | None" = None,
) -> dict[str, Any]:
    policy_days, max_bytes = _policy(repo_root)
    if progress is not None:
        # Seed the partial-progress sink so it can classify each worktree the walk
        # measures as a definite reclaim candidate on the fly -- repository-scoped,
        # aged past policy, unprotected, and either removable-safe or on verified
        # lineage. Ownership is proved from the canonical task lifecycle
        # (_protected_attempt_ids) and the git common dir, never from a name or an
        # age alone. If the deadline is hit mid-walk the preview surfaces exactly
        # these instead of an empty list that reads as a clean repository.
        protected_ids, lineage_verified, _pinned_by, _terminal_tasks, unfinished_cards = (
            _protected_attempt_ids(repo_root)
        )
        progress.configure(
            repo_common_dir=worktree_storage._git_common_dir(repo_root),
            protected_ids=protected_ids,
            lineage_verified=lineage_verified,
            min_age_days=policy_days,
            now=now,
            unfinished_card_ids=unfinished_cards,
        )
    footprint = repo_storage_footprint(repo_root, base=base, progress=progress)
    scan = footprint["scan"]
    registrations = worktree_storage.scan_worktree_registrations(repo_root, base)
    observed_total_bytes = footprint["observed_total_bytes"]
    repository_worktree_bytes = footprint["repository_worktree_bytes"]
    plan = plan_worktree_reclaim(
        repo_root,
        scan,
        min_age_days=policy_days,
        max_bytes=max_bytes,
        current_bytes=observed_total_bytes,
        now=now,
    )
    candidates = [
        {
            "id": str(item.get("id") or ""),
            "head": str(item.get("head") or ""),
            "size_bytes": int(item.get("size_bytes") or 0),
            "modified_at_epoch": int(float(item.get("modified_at_epoch") or 0.0)),
            "ownership_source": str(item.get("ownership_source") or ""),
            "owner_task_id": str(item.get("owner_task_id") or ""),
            "reclaim_authority": str(item.get("reclaim_authority") or ""),
        }
        for item in plan.get("would_remove") or []
    ]
    candidates.sort(key=lambda item: item["id"])
    protection_reasons = plan.get("protection_reasons") or {}
    protected = sorted(
        (
            {
                "id": str(wt.get("id") or ""),
                "reason": protection_reasons.get(str(wt.get("id") or ""), "protected"),
            }
            for wt in plan.get("would_keep") or []
        ),
        key=lambda item: item["id"],
    )
    digest_input = {
        "schema_id": SCHEMA_ID,
        "repo_id": _repo_id(repo_root),
        "policy_days": policy_days,
        "max_bytes": max_bytes,
        "candidates": candidates,
        "registration_preview_digest": str(registrations.get("preview_digest") or ""),
    }
    digest = hashlib.sha256(
        json.dumps(digest_input, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "ok": True,
        "schema_id": SCHEMA_ID,
        "dry_run": True,
        "complete": True,
        "repository_scoped": True,
        "policy_days": policy_days,
        "max_bytes": max_bytes,
        "current_bytes": observed_total_bytes,
        "worktree_current_bytes": repository_worktree_bytes,
        "footprint": {
            key: value for key, value in footprint.items() if key not in ("base", "scan")
        },
        "projected_bytes": max(
            0,
            observed_total_bytes
            - sum(item["size_bytes"] for item in candidates),
        ),
        "candidate_count": len(candidates),
        "candidate_bytes": sum(item["size_bytes"] for item in candidates),
        "protected_count": len(plan.get("would_keep") or []),
        "protected": protected,
        # In-flight rework lineage held off-limits, reported as its own line so an
        # operator can see how much storage is pinned and by exactly which cards
        # (never evicted by the over-cap path; see plan_worktree_reclaim).
        "pinned_predecessor_bytes": int(plan.get("pinned_predecessor_bytes") or 0),
        "pinned_predecessors": plan.get("pinned_predecessors") or [],
        "preview_digest": digest,
        "candidates": candidates,
        "registration_health": registrations,
        # Report-only fields (deliberately outside ``digest_input`` so the
        # quarantine digest reconfirmation is unaffected): make a material
        # unattributed/foreign footprint impossible to miss beside the candidates.
        "unattributed_or_foreign_worktree_bytes": int(
            footprint.get("unattributed_or_foreign_worktree_bytes") or 0
        ),
        "unattributed_or_foreign_worktree_count": int(
            footprint.get("unattributed_or_foreign_worktree_count") or 0
        ),
        "unattributed_alert": _unattributed_alert(footprint),
        "base": base,
    }


def _public_preview(value: Mapping[str, Any]) -> dict[str, Any]:
    return {key: item for key, item in value.items() if key != "base"}


# Single-flight coordinator for the expensive footprint walk. EVERY entry
# point that runs the measurement (``preview`` and ``quarantine``) goes through
# here, so no call path can run the walk without a finite deadline and repeated
# timed-out previews can never stack N concurrent filesystem walks -- each
# holding its own SQLite connection -- and drive unbounded disk I/O. At most one
# measurement runs per (repository, base, as-of) key: a second caller ATTACHES
# to the running walk instead of starting another, which bounds the work itself
# rather than only the caller's wait. The per-file walk lives in
# ``worktree_storage`` and is measured off the request thread exactly as the
# already-bounded ``storage_observability`` snapshot does.
_measure_lock = threading.Lock()
_measurements: dict[Any, "_Measurement"] = {}
_measurement_local = threading.local()


class _Measurement:
    __slots__ = ("done", "ready", "value", "error", "succeeded", "progress")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.ready = threading.Event()
        self.value: Any = None
        self.error: Exception | None = None
        # Set True ONLY when ``fn()`` returns a value. Completion (``done``) plus
        # a falsy ``error`` is NOT proof of success: a control-flow BaseException
        # propagates out of the worker leaving ``error`` None, and the finally
        # still sets ``done``. Keying success on this explicit flag -- never on
        # ``error is None`` -- makes a failed measurement impossible to represent
        # as a ``(value, True)`` success by any path (see _measure_within_deadline).
        self.succeeded = False
        # The partial-progress sink of THIS single-flight walk. The starter binds
        # its ``_PreviewProgress`` here; every caller (the starter and any that
        # ATTACH to the same running walk) reads the sink back off the measurement,
        # so a second operator released at the deadline sees the SAME partial
        # evidence the shared walk established -- never its own empty sink handed
        # straight to ``_incomplete_preview`` as a false "clean" candidates=[].
        self.progress: "_PreviewProgress | None" = None


def _ready_event(measurement: Any) -> Any:
    """Native readiness when available; legacy measurements alias completion."""
    return getattr(measurement, "ready", measurement.done)


def _set_ready_once(measurement: Any) -> None:
    ready = _ready_event(measurement)
    if ready is not measurement.done and not ready.is_set():
        ready.set()


def _publish_component_failure(exc: BaseException) -> None:
    measurement = getattr(_measurement_local, "measurement", None)
    if measurement is None:
        return
    if isinstance(exc, Exception):
        measurement.error = exc
    _set_ready_once(measurement)


class _PreviewProgress:
    """Thread-safe partial-progress sink for the off-thread footprint walk.

    The measurement runs on a daemon thread (see :func:`_measure_within_deadline`).
    If the wall-clock deadline is hit while that walk is still running, ``preview``
    reads a SNAPSHOT of the reclaim candidates the walk has ALREADY fully
    established -- each worktree whose size and git state are both measured and
    which is provably eligible: repository-scoped, aged past policy, not protected,
    not an attempt of a still-open card, and either removable-safe or on verified
    lineage. Reporting those, explicitly
    marked partial with the worktrees not yet covered, is what stops a
    deadline-limited preview from reading as a clean repository (the same class of
    lie as a build that indexed nothing reporting success).

    A definite candidate here is the non-forcing subset of
    :func:`plan_worktree_reclaim`: the over-cap forcing pass (pulling under-age
    worktrees when the cap is breached) only ever ADDS candidates, so omitting it
    keeps the partial set a strict subset of the complete one -- never a superset
    that could name something the full plan would have protected. Protection is
    keyed on the canonical task lifecycle and the git common dir handed to
    :meth:`configure`, never on a directory name or an mtime.
    """

    __slots__ = (
        "_lock", "_configured", "_repo_common_dir", "_protected_ids",
        "_unfinished_card_ids", "_lineage_verified", "_min_age_seconds", "_now",
        "_all_ids", "_covered", "_candidates",
    )

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._configured = False
        self._repo_common_dir = ""
        self._protected_ids: dict[str, str] = {}
        self._unfinished_card_ids: frozenset[str] = frozenset()
        self._lineage_verified = False
        self._min_age_seconds = 0
        self._now: float | None = None
        self._all_ids: list[str] = []
        self._covered: set[str] = set()
        self._candidates: dict[str, dict[str, Any]] = {}

    def configure(
        self,
        *,
        repo_common_dir: str,
        protected_ids: Mapping[str, str] | Any,
        lineage_verified: bool,
        min_age_days: int,
        now: float | None,
        unfinished_card_ids: frozenset[str] | set[str] = frozenset(),
    ) -> None:
        with self._lock:
            self._repo_common_dir = repo_common_dir or ""
            self._protected_ids = dict(protected_ids or {})
            self._unfinished_card_ids = frozenset(unfinished_card_ids)
            self._lineage_verified = bool(lineage_verified)
            self._min_age_seconds = max(0, min(int(min_age_days), 3650)) * 86400
            self._now = time.time() if now is None else float(now)
            self._configured = True

    def begin(self, ids: Any) -> None:
        with self._lock:
            self._all_ids = [str(item) for item in (ids or [])]

    def observe(self, worktree: Mapping[str, Any]) -> None:
        with self._lock:
            wt_id = str(worktree.get("id") or "")
            if wt_id:
                self._covered.add(wt_id)
            if not self._configured or not wt_id:
                return
            # Repository scope only: a foreign or orphaned worktree is never a
            # candidate here, exactly as the complete plan excludes it. When the
            # repository's git common dir could not be resolved (``_git_common_dir``
            # returns "" on any ``git rev-parse`` failure -- a broken/inaccessible
            # ``.git`` or missing git), ownership can be proved for NO worktree.
            # ``scan_worktrees`` keeps its repo-scoped list empty in that exact
            # case (``in_repo = bool(repo_common_dir) and ...``); the partial sink
            # must fail closed the same way, or it would admit every foreign
            # worktree the walk observed and read as a SUPERSET of an empty
            # complete plan. Prove scope by the common dir, never by name or age.
            if not self._repo_common_dir or worktree.get("parent_git_dir") != self._repo_common_dir:
                return
            if worktree.get("class") == worktree_storage.CLASS_ORPHANED:
                return
            if wt_id in self._protected_ids or _is_live_combined_validation(
                wt_id, self._protected_ids
            ):
                return
            if _is_unfinished_card_attempt(worktree, self._unfinished_card_ids):
                return
            eligible_class = worktree.get("class") == worktree_storage.CLASS_REMOVABLE_SAFE
            if not (eligible_class or self._lineage_verified):
                return
            age = (self._now or 0.0) - float(worktree.get("modified_at_epoch") or 0.0)
            if age < self._min_age_seconds:
                return
            self._candidates[wt_id] = {
                "id": wt_id,
                "head": str(worktree.get("head") or ""),
                "size_bytes": int(worktree.get("size_bytes") or 0),
                "modified_at_epoch": int(float(worktree.get("modified_at_epoch") or 0.0)),
            }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            candidates = sorted(self._candidates.values(), key=lambda item: item["id"])
            covered = set(self._covered)
            not_covered = [wt_id for wt_id in self._all_ids if wt_id not in covered]
            return {
                "candidates": candidates,
                "covered_count": len(covered),
                "total_count": len(self._all_ids),
                "not_covered": sorted(not_covered),
            }


def _require_finite(
    value: Any,
    error_code: str,
    *,
    minimum: float | None = None,
    minimum_exclusive: bool = False,
    maximum: float | None = None,
) -> float:
    """The single gate every externally-supplied numeric input to this module
    passes through -- the preview/quarantine ``deadline_seconds`` and the as-of
    ``now`` alike -- so no rejection path can leak a raw ``ValueError`` or
    ``OverflowError`` and no bad value can silently degenerate a bound or the
    single-flight dedup key.

    ``value`` is rejected with ``StorageRetentionError(error_code)`` when it is:

    * non-numeric or otherwise unconvertible -- ``float()`` raises ``TypeError``
      or ``ValueError``, or ``OverflowError`` for an integer too large to
      represent as a float;
    * NaN or infinite -- a NaN in particular compares unequal to itself, so a
      NaN ``now`` would hand every caller a distinct ``_measure_key`` and defeat
      the single-flight dedup, letting concurrent previews each start their own
      footprint walk (the exact availability failure this module prevents);
    * outside its permitted range -- below ``minimum`` (or equal to it when
      ``minimum_exclusive``), or above ``maximum`` -- because a bound a caller
      can push past what the wait's C timeout can represent is not a bound.
    """
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise StorageRetentionError(error_code) from None
    if not math.isfinite(number):
        raise StorageRetentionError(error_code)
    if minimum is not None and (
        number < minimum or (minimum_exclusive and number == minimum)
    ):
        raise StorageRetentionError(error_code)
    if maximum is not None and number > maximum:
        raise StorageRetentionError(error_code)
    return number


def _resolve_deadline(deadline_seconds: float | None) -> float:
    """Return the validated wall-clock bound, which no argument can switch off.

    ``None`` selects :data:`PREVIEW_DEADLINE_SECONDS`. Any explicit value goes
    through :func:`_require_finite`, so it must be finite, strictly positive,
    and no greater than :data:`MAX_DEADLINE_SECONDS`: ``float('inf')`` would make
    ``threading.Event.wait`` block forever; NaN or a non-positive value
    degenerates the bound; and an absurd-but-finite value like ``1e300`` passes
    ``math.isfinite`` yet overflows the wait's C timeout and raises
    ``OverflowError`` -- each silently defeating the documented ceiling. A bound
    an argument can disable (or crash the wait with) is not a bound, so those
    are rejected rather than clamped.
    """
    if deadline_seconds is None:
        return PREVIEW_DEADLINE_SECONDS
    return _require_finite(
        deadline_seconds,
        "retention_deadline_invalid",
        minimum=0.0,
        minimum_exclusive=True,
        maximum=MAX_DEADLINE_SECONDS,
    )


def _resolve_now(now: float | None) -> float | None:
    """Validate a caller-supplied as-of ``now`` through the same gate as the
    deadline. ``None`` means "measure against the live clock" and passes through
    untouched; any explicit value must be finite and numeric. NaN is rejected
    here rather than deeper in :func:`_measure_key`, where it would compare
    unequal to itself and give every caller a distinct single-flight key.
    """
    if now is None:
        return None
    return _require_finite(now, "retention_now_invalid")


def _measure_worker(key: Any, measurement: "_Measurement", fn: Any) -> None:
    _measurement_local.measurement = measurement
    try:
        measurement.value = fn()
        # Reached only on a genuine return: this is the ONE place success is
        # recorded, so no failure path can leave the measurement looking complete
        # and successful at once.
        measurement.succeeded = True
    except Exception as exc:  # noqa: BLE001 -- re-raised on the caller below
        # Ordinary errors are captured for precise re-raise. SystemExit,
        # KeyboardInterrupt and GeneratorExit derive from BaseException, not
        # Exception, so they propagate out of this worker thread instead of being
        # stored -- but ``succeeded`` stays False, so the caller still surfaces a
        # measurement-failed error rather than a ``(None, True)`` partial success.
        measurement.error = exc
    finally:
        # Set the completion event BEFORE evicting the single-flight key. Popping
        # first would leave a window in which the entry is gone but ``done`` is
        # not yet set; a concurrent caller arriving there would find no entry,
        # miss this just-finished result, and launch a duplicate filesystem walk
        # -- the exact availability failure this single-flight exists to prevent,
        # arriving through a race. With ``done`` set first, any caller that still
        # sees the entry attaches to the finished measurement instead.
        measurement.done.set()
        _set_ready_once(measurement)
        with _measure_lock:
            if _measurements.get(key) is measurement:
                _measurements.pop(key, None)
        _measurement_local.measurement = None


def _measure_within_deadline(
    key: Any, fn: Any, deadline_seconds: float, *, progress: "_PreviewProgress | None" = None
) -> tuple[Any, bool]:
    """Run ``fn`` under a shared single-flight walk; return ``(value, True)`` if
    it finishes within ``deadline_seconds``, else ``(<shared partial>, False)``.

    Concurrent or repeated callers for the same ``key`` attach to ONE running
    daemon walk instead of each starting their own, so a stalled measurement can
    never be amplified into stacked threads and stacked disk I/O. The caller is
    released at the deadline even while the walk is still running (matching the
    bounded snapshot path).

    ``progress`` is the STARTER's sink -- the one bound into ``fn``'s closure and
    populated by the running walk. It is recorded on the shared ``_Measurement``,
    so a caller that ATTACHES to an existing walk reads that SAME sink back
    (``measurement.progress``) rather than its own empty one: on a deadline miss
    every caller receives a snapshot of the evidence the shared walk actually
    established, not a false ``candidates=[]``. The incomplete result is returned
    ONLY once the walk is confirmed still in flight -- an honest "still measuring"
    partial, not a failure. If the walk has already raised by the time the caller
    is released, that exception is re-raised here rather than being silently
    discarded and presented as an incomplete ``ok: True`` success. A walk that
    finished without producing a value (``succeeded`` False -- e.g. a control-flow
    BaseException tore the worker down, leaving ``error`` None) is likewise raised
    as a measurement failure, never returned as ``(None, True)``.
    """
    with _measure_lock:
        measurement = _measurements.get(key)
        start = measurement is None
        if start:
            measurement = _Measurement()
            if progress is not None:
                # Bind the starter's sink to the single-flight measurement so every
                # attaching caller reads it back instead of its own empty sink.
                measurement.progress = progress
            _measurements[key] = measurement

    # The sink of the ONE walk this caller is bound to: the starter's, for an
    # attaching caller too. Read off the shared measurement, never the caller's own.
    shared_progress = measurement.progress

    if start:
        threading.Thread(
            target=_measure_worker,
            args=(key, measurement, fn),
            daemon=True,
            name="aiworkhub-retention-preview",
        ).start()

    ready = _ready_event(measurement)
    finished = ready.wait(deadline_seconds)
    if not finished and not ready.is_set():
        # Genuinely still walking: an honest incomplete result, never a failure
        # dressed as one -- no error has occurred yet at this point. Hand back the
        # SHARED walk's partial evidence so the attaching caller sees exactly what
        # the caller that started the walk sees.
        return (shared_progress.snapshot() if shared_progress is not None else None), False
    # Finished within the deadline, or completed in the instant between the wait
    # timing out and this check. Either way surface a real error so a genuine
    # failure is never reported as a partial success.
    if measurement.error is not None:
        raise measurement.error
    if not measurement.succeeded:
        # Completed (``done`` set) but produced no value: a control-flow
        # BaseException propagated out of the worker, leaving ``error`` None. That
        # is a FAILED measurement, not a slow one -- raise rather than hand back a
        # ``(None, True)`` success that would crash preview with an AttributeError.
        raise StorageRetentionError("retention_measurement_failed")
    return measurement.value, True


def _measure_key(root: Path, base: Path, now: float | None) -> tuple[str, str, float | None]:
    """The single-flight identity of one footprint measurement. ``now`` is part
    of the key so a synthetic as-of injected by one caller can never be served
    to another caller measuring the live clock."""
    return (str(root), str(base), None if now is None else float(now))


def _incomplete_preview(
    repo_root: Path,
    deadline_seconds: float,
    unmeasured: list[str],
    *,
    partial: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """A bounded fail-safe when the on-disk measurement cannot finish in time.

    A partial scan must never be published as a *completed* footprint: reporting
    a smaller total than reality would invite an operator to quarantine on
    incomplete evidence. Every aggregate byte field and the actionable preview
    digest are therefore withheld (``None``/empty) and the result is explicitly
    labelled ``complete=False``.

    But an incomplete measurement must ALSO never read as a clean repository. When
    the walk established some reclaim candidates before the deadline (``partial``
    carries them and the ids ``not_covered``), those exact candidates are
    surfaced, ``partial`` is set True, and ``not_covered`` names the worktrees the
    walk did not reach -- so a deadline-hit preview shows real work to do with an
    honest boundary, never an empty list. When nothing was established the result
    is byte-for-byte the fully-withheld shape (empty candidates, ``partial``
    False), so a genuinely stalled walk still cannot masquerade as clean.

    The response keeps the SAME keys the complete payload always emits (plus
    ``partial``/``not_covered``), so a caller parses one schema whether or not the
    deadline was hit. The cheap policy fields carry their real values; every field
    that depends on the unfinished aggregate is present but explicitly
    ``None``/empty and named in ``unmeasured``.
    """
    policy_days, max_bytes = _policy(repo_root)
    # Every response field whose value depends on the unfinished walk is both
    # withheld (None/empty) below AND named here, so the docstring's promise --
    # a partial scan names exactly what it could not measure -- holds literally
    # rather than for only two of the fields.
    withheld_fields = {
        "current_bytes",
        "worktree_current_bytes",
        "footprint",
        "projected_bytes",
        "candidate_count",
        "candidate_bytes",
        "protected_count",
        "candidates",
        "protected",
        "pinned_predecessor_bytes",
        "pinned_predecessors",
        "registration_health",
        "unattributed_or_foreign_worktree_bytes",
        "unattributed_or_foreign_worktree_count",
        "unattributed_alert",
        "preview_digest",
    }
    established = list((partial or {}).get("candidates") or [])
    not_covered = list((partial or {}).get("not_covered") or [])
    result = {
        # ``ok`` tracks ``complete`` so a consumer keying on ``ok`` alone can never
        # read a partial measurement as a whole one: a completed footprint is
        # ``ok=True/complete=True``; an unfinished one is ``ok=False/complete=False``
        # (distinguished from a hard error by ``incomplete=True``).
        "ok": False,
        "schema_id": SCHEMA_ID,
        "dry_run": True,
        "complete": False,
        "incomplete": True,
        "repository_scoped": True,
        "incomplete_reason": "measurement_deadline_exceeded",
        "unmeasured": sorted(set(unmeasured) | withheld_fields),
        "deadline_seconds": deadline_seconds,
        "policy_days": policy_days,
        "max_bytes": max_bytes,
        "current_bytes": None,
        "worktree_current_bytes": None,
        "footprint": None,
        "projected_bytes": None,
        "candidate_count": None,
        "candidate_bytes": None,
        "protected_count": None,
        "candidates": [],
        "protected": [],
        # Pinned-predecessor accounting depends on the same unfinished walk (the
        # worktree sizes), so it is withheld here rather than reported as zero --
        # a partial scan must never publish a smaller pinned figure as complete.
        "pinned_predecessor_bytes": None,
        "pinned_predecessors": [],
        "registration_health": None,
        "unattributed_or_foreign_worktree_bytes": None,
        "unattributed_or_foreign_worktree_count": None,
        "unattributed_alert": None,
        "preview_digest": "",
        # Whether the walk established any reclaim candidates before the deadline,
        # and which worktrees it did not reach. Always present so the schema does
        # not change shape; ``partial`` is False (and ``not_covered`` whatever was
        # enumerated) when nothing was established.
        "partial": False,
        "not_covered": sorted(not_covered),
    }
    if established:
        # Surface the candidates the walk already fully established. They are a
        # strict subset of the complete plan's candidates, so they can be acted on
        # exactly like a complete result -- while the aggregate byte totals stay
        # withheld (unknown until the walk finishes) and ``not_covered`` bounds
        # what is missing. The candidate fields are no longer wholly unmeasured, so
        # they are dropped from ``unmeasured``.
        result["partial"] = True
        result["candidates"] = established
        result["candidate_count"] = len(established)
        result["candidate_bytes"] = sum(int(item.get("size_bytes") or 0) for item in established)
        result["unmeasured"] = sorted(
            (set(unmeasured) | withheld_fields)
            - {"candidates", "candidate_count", "candidate_bytes"}
        )
    return result


def preview(
    repo_root: Path | str,
    *,
    base: Path | None = None,
    now: float | None = None,
    deadline_seconds: float | None = None,
) -> dict[str, Any]:
    """Bounded, read-only repository-scoped reclaim preview.

    The full footprint measurement runs under a wall-clock deadline
    (:data:`PREVIEW_DEADLINE_SECONDS` unless overridden) so this never blocks a
    caller to its own request timeout the way the unbounded path did on a
    Windows repository with hundreds of worktrees. If the deadline is exceeded
    the result is labelled incomplete (see :func:`_incomplete_preview`) rather
    than reporting a truncated -- and therefore smaller -- footprint.
    """
    root = Path(repo_root).resolve()
    worktree_base = (base or configured_worktree_root(root)).resolve()
    now = _resolve_now(now)
    deadline = _resolve_deadline(deadline_seconds)
    progress = _PreviewProgress()
    # Pass the sink to the single-flight coordinator so it is recorded on the ONE
    # measurement. A caller that STARTS the walk populates this exact sink; a
    # caller that ATTACHES gets the starter's sink back from the coordinator, so
    # both see the same partial evidence on a deadline miss.
    payload, complete = _measure_within_deadline(
        _measure_key(root, worktree_base, now),
        lambda: _preview_payload(root, worktree_base, now=now, progress=progress),
        deadline,
        progress=progress,
    )
    if not complete:
        # ``payload`` is the snapshot of the SHARED walk's sink (the starter's),
        # so the candidates the walk established before the deadline are returned
        # -- explicitly partial and naming what was not covered -- rather than an
        # empty "clean" list, for the attaching caller exactly as for the starter.
        return _incomplete_preview(
            root,
            deadline,
            ["worktree_footprint_scan", "reclaim_candidates"],
            partial=payload,
        )
    return _public_preview(payload)


def _atomic_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(value, sort_keys=True, indent=2) + "\n").encode("utf-8")
    if len(payload) > MAX_MANIFEST_BYTES:
        raise StorageRetentionError("retention_manifest_too_large")
    fd, name = tempfile.mkstemp(prefix=".retention-", suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        os.chmod(temp, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(temp, path)
        os.chmod(path, 0o600)
    finally:
        temp.unlink(missing_ok=True)


def _append_audit(repo_root: Path, event: Mapping[str, Any]) -> None:
    path = repo_root / AUDIT_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(dict(event), sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _load_manifest(path: Path, repo_id: str) -> dict[str, Any]:
    try:
        info = path.lstat()
    except OSError as exc:
        raise StorageRetentionError("retention_batch_not_found") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MANIFEST_BYTES:
        raise StorageRetentionError("retention_manifest_invalid")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StorageRetentionError("retention_manifest_invalid") from exc
    if (
        not isinstance(value, dict)
        or value.get("schema_id") != SCHEMA_ID
        or value.get("repo_id") != repo_id
        or not _ID_RE.fullmatch(str(value.get("batch_id") or ""))
        or not isinstance(value.get("items"), list)
    ):
        raise StorageRetentionError("retention_manifest_identity_mismatch")
    return value


def _retention_auth_key(repo_root: Path) -> bytes:
    """Return the private, repository-local key used to authenticate deadlines."""
    path = repo_root / ".aiworkhub/runtime/storage/retention.auth.key"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        key = secrets.token_bytes(32)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return path.read_bytes()
        with os.fdopen(fd, "wb") as handle:
            handle.write(key)
            handle.flush()
            os.fsync(handle.fileno())
        return key


def _manifest_authentication(repo_root: Path, manifest: Mapping[str, Any]) -> str:
    fields = {
        "schema_id": manifest.get("schema_id"),
        "repo_id": manifest.get("repo_id"),
        "batch_id": manifest.get("batch_id"),
        "created_at": manifest.get("created_at"),
        "restore_deadline": manifest.get("restore_deadline"),
        "preview_digest": manifest.get("preview_digest"),
    }
    # Signed only when present, so legacy manifests without it still verify,
    # while stripping or editing a stamped source breaks the signature.
    if "source" in manifest:
        fields["source"] = manifest.get("source")
    payload = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(_retention_auth_key(repo_root), payload, hashlib.sha256).hexdigest()


def _authenticated_manifest(repo_root: Path, manifest: Mapping[str, Any]) -> bool:
    supplied = str(manifest.get("deadline_authentication") or "")
    return bool(supplied) and hmac.compare_digest(
        supplied, _manifest_authentication(repo_root, manifest)
    )


# The states a worktree quarantine item ends in when nothing was moved into the
# batch for it: its on-disk identity, git state or card lifecycle changed between
# the digest snapshot and the move, so no worktree directory sits under the
# batch. A batch whose every item is one of these -- and which physically holds
# no files -- has nothing to restore. This mirrors the terminal-log retention
# empty-batch definition so both quarantine subsystems agree on "holds nothing
# to restore".
_EMPTY_BATCH_ITEM_STATES = frozenset({
    "skipped_invalid_id",
    "skipped_identity_changed",
    "skipped_missing",
    "skipped_git_state_changed",
    "skipped_card_unfinished",
})


def _batch_is_empty(manifest: Mapping[str, Any]) -> bool:
    """True when the record shows nothing was ever moved into the batch.

    Every item must be in a pre-move skipped state -- never ``quarantined``
    (whose worktree sits in the batch) nor ``restored``/``restore_conflict``
    (which an operator may still rely on). An item in any other state keeps the
    batch's full undo window.
    """
    for item in manifest.get("items") or []:
        if not isinstance(item, dict):
            return False
        if str(item.get("state") or "") not in _EMPTY_BATCH_ITEM_STATES:
            return False
    return True


def _batch_dir_has_payload(batch_path: Path) -> bool:
    """True when the batch physically holds any non-manifest regular file.

    Read from disk, never trusted from the manifest item states: a batch whose
    record reads empty can still hold bytes (a record-versus-disk disagreement),
    and such a batch must never be reaped on a stale "empty" record. Symlinks are
    never followed or counted.
    """
    for directory, dirnames, filenames in os.walk(batch_path, followlinks=False):
        parent = Path(directory)
        dirnames[:] = [name for name in dirnames if not (parent / name).is_symlink()]
        for name in filenames:
            if name == MANIFEST_NAME and parent == batch_path:
                continue
            try:
                info = (parent / name).lstat()
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                continue
            return True
    return False


def _batch_reapable_empty(manifest: Mapping[str, Any], batch_path: Path) -> bool:
    """A batch is early-reapable only when its record AND its disk are both empty.

    Requiring the directory to be physically empty too makes a record-versus-disk
    disagreement impossible to act on destructively: a batch that still holds
    files keeps its full deadline regardless of what its item states say.
    """
    return _batch_is_empty(manifest) and not _batch_dir_has_payload(batch_path)


def quarantine(
    repo_root: Path | str,
    *,
    preview_digest: str,
    confirm: bool,
    base: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    if not confirm:
        raise StorageRetentionError("explicit_confirmation_required")
    root = Path(repo_root).resolve()
    worktree_base = (base or configured_worktree_root(root)).resolve()
    now = _resolve_now(now)
    # The quarantine action re-runs the SAME footprint measurement to reconfirm
    # the digest, so it acquires the IDENTICAL wall-clock bound and single-flight
    # walk as ``preview`` -- otherwise the dashboard's quarantine button would
    # still hang on the exact slow worktree walk this bound exists to cap. If the
    # measurement cannot finish in time we refuse rather than block: a write must
    # never proceed on an unverified footprint.
    current, complete = _measure_within_deadline(
        _measure_key(root, worktree_base, now),
        lambda: _preview_payload(root, worktree_base, now=now),
        _resolve_deadline(None),
    )
    if not complete:
        raise StorageRetentionError("retention_measurement_incomplete")
    if preview_digest != current["preview_digest"]:
        raise StorageRetentionError("retention_preview_stale")
    if not current["candidates"]:
        return {"ok": True, "quarantined": 0, "bytes": 0, "batch_id": "", "no_op": True}

    now = datetime.now(timezone.utc)
    batch_id = f"q{now.strftime('%Y%m%dT%H%M%S')}-{preview_digest[:12]}"
    qroot = _ensure_quarantine_root(root, worktree_base)
    batch = qroot / batch_id
    batch.mkdir(parents=True, exist_ok=False, mode=0o700)
    manifest = {
        "schema_id": SCHEMA_ID,
        "repo_id": _repo_id(root),
        "batch_id": batch_id,
        "created_at": now.isoformat(),
        "restore_deadline": (now + timedelta(days=UNDO_DAYS)).isoformat(),
        "preview_digest": preview_digest,
        # The janitor never quarantines, so every new batch is a person's; the
        # signed source keeps its undo deadline in force (_purge_retention_batches).
        "source": "manual",
        "status": "quarantining",
        "items": [dict(item, state="planned") for item in current["candidates"]],
    }
    manifest["deadline_authentication"] = _manifest_authentication(root, manifest)
    manifest_path = batch / MANIFEST_NAME
    _atomic_json(manifest_path, manifest)
    moved = 0
    moved_bytes = 0
    repo_common_dir = worktree_storage._git_common_dir(root)
    authorities = {
        str(item.get("reclaim_authority") or "") for item in manifest["items"]
    }
    terminal_needfix_tasks, needfix_verified = (
        _terminal_needfix_task_ids(root)
        if "terminal_needfix_request_ledger" in authorities
        else (set(), False)
    )
    if any(
        item.get("ownership_source") == "request_ledger"
        or _is_combined_validation_id(str(item.get("id") or ""))
        for item in manifest["items"]
    ):
        fresh_protected, task_lineage_verified, _pinned, terminal_tasks, unfinished_cards = (
            _protected_attempt_ids(root)
        )
    else:
        fresh_protected = {}
        task_lineage_verified, terminal_tasks, unfinished_cards = False, set(), set()
    for item in manifest["items"]:
        item_id = item["id"]
        if not _ID_RE.fullmatch(item_id):
            item["state"] = "skipped_invalid_id"
            _atomic_json(manifest_path, manifest)
            continue
        source = (worktree_base / item_id).resolve()
        destination = batch / item_id
        if source.parent != worktree_base or source.is_symlink() or destination.exists():
            item["state"] = "skipped_identity_changed"
            _atomic_json(manifest_path, manifest)
            continue
        # The digest proves the immediately preceding scan; lstat facts are
        # checked again directly before the same-volume atomic move.
        try:
            source_info = source.lstat()
        except OSError:
            item["state"] = "skipped_missing"
            _atomic_json(manifest_path, manifest)
            continue
        if not stat.S_ISDIR(source_info.st_mode) or int(source_info.st_mtime) != item["modified_at_epoch"]:
            item["state"] = "skipped_identity_changed"
            _atomic_json(manifest_path, manifest)
            continue
        # The card may have been relaunched or reopened since the digest snapshot:
        # the move asks the same predicate the preview used, against fresh lineage.
        if _is_unfinished_card_attempt(item, unfinished_cards):
            item["state"] = "skipped_card_unfinished"
            _atomic_json(manifest_path, manifest)
            continue
        # A combined-validation union is owned by ANOTHER process (the
        # acceptance validator) and is named by no ledger row of its own. Its
        # source attempt may have re-entered review since the digest snapshot,
        # so the move re-asks the live-union predicate against fresh lineage;
        # when lineage cannot be read, a union is never moved (fail closed).
        if _is_combined_validation_id(item_id) and (
            not task_lineage_verified
            or item_id in fresh_protected
            or _is_live_combined_validation(item_id, fresh_protected)
        ):
            item["state"] = "skipped_live_combined_validation"
            _atomic_json(manifest_path, manifest)
            continue
        # A candidate need not be CLASS_REMOVABLE_SAFE: plan_worktree_reclaim()
        # also admits superseded-lineage worktrees carrying unpushed local
        # commits that were deliberately never going to be pushed. Broken Git
        # metadata is admitted only by explicit terminal task/NeedFix + exact
        # request-ledger authority established by the preview and rechecked here.
        git_state = worktree_storage._worktree_git_state(source / "worktree")
        terminal_needfix_orphan = (
            item.get("reclaim_authority") == "terminal_needfix_request_ledger"
            and item.get("ownership_source") == "request_ledger"
            and worktree_storage._request_ledger_owner_task_id(root, worktree_base, source)
            == item.get("owner_task_id")
        )
        if terminal_needfix_orphan:
            terminal_needfix_orphan = (
                needfix_verified
                and item.get("owner_task_id") in terminal_needfix_tasks
            )
        terminal_task_orphan = (
            item.get("reclaim_authority") == "terminal_task_request_ledger"
            and item.get("ownership_source") == "request_ledger"
            and worktree_storage._request_ledger_owner_task_id(
                root, worktree_base, source
            )
            == item.get("owner_task_id")
        )
        if terminal_task_orphan:
            terminal_task_orphan = (
                task_lineage_verified
                and item.get("owner_task_id") in terminal_tasks
            )
        if (
            (
                not terminal_needfix_orphan
                and not terminal_task_orphan
                and (
                    worktree_storage._classify(git_state)
                    == worktree_storage.CLASS_ORPHANED
                    or git_state.get("head") != item["head"]
                    or git_state.get("parent_git_dir") != repo_common_dir
                )
            )
            or not repo_common_dir
        ):
            item["state"] = "skipped_git_state_changed"
            _atomic_json(manifest_path, manifest)
            continue
        atomic_replace(source, destination)
        item["state"] = "quarantined"
        moved += 1
        moved_bytes += int(item["size_bytes"])
        _atomic_json(manifest_path, manifest)
    manifest["status"] = "quarantined" if moved else "empty"
    manifest["quarantined_count"] = moved
    manifest["quarantined_bytes"] = moved_bytes
    _atomic_json(manifest_path, manifest)
    if _batch_reapable_empty(manifest, batch):
        # Every candidate's identity changed between the digest snapshot and the
        # move (typically a concurrent sweep quarantined them first), so this pass
        # moved nothing. An empty batch holds nothing to restore, yet its seven-day
        # undo window would keep it on the storage panel forever, shape-identical to
        # a real batch -- the exact accumulation the terminal-log side already
        # closes. Reap it now, but only when the directory is also physically empty
        # so a batch that unexpectedly holds files is never rmtree'd here on a stale
        # "empty" record.
        shutil.rmtree(batch, ignore_errors=True)
        _append_audit(root, {
            "schema_id": "aiworkhub.storage_retention_audit.v1",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "action": "quarantine_empty_reaped",
            "batch_id": batch_id,
            "count": 0,
            "bytes": 0,
        })
        return {"ok": True, "batch_id": "", "quarantined": 0, "bytes": 0, "no_op": True}
    _append_audit(root, {
        "schema_id": "aiworkhub.storage_retention_audit.v1",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": "quarantine_completed",
        "batch_id": batch_id,
        "count": moved,
        "bytes": moved_bytes,
    })
    return {"ok": True, "batch_id": batch_id, "quarantined": moved, "bytes": moved_bytes, "no_op": False}


def prune_stale_registrations(
    repo_root: Path | str,
    *,
    preview_digest: str,
    confirm: bool,
    base: Path | None = None,
) -> dict[str, Any]:
    """Prune only exact stale AIWorkHub registrations after fresh consent.

    ``git worktree prune`` operates at repository scope. The operation therefore
    refuses to run when *any* stale registration is outside AIWorkHub's exact
    configured worktree layout, so a foreign developer worktree is never
    silently affected.
    """

    if not confirm:
        raise StorageRetentionError("explicit_confirmation_required")
    root = Path(repo_root).resolve()
    worktree_base = (base or configured_worktree_root(root)).resolve()
    current = worktree_storage.scan_worktree_registrations(root, worktree_base)
    if not current.get("ok"):
        raise StorageRetentionError(str(current.get("error") or "registration_preview_failed"))
    if preview_digest != current.get("preview_digest"):
        raise StorageRetentionError("registration_preview_stale")
    if int(current.get("foreign_stale_count") or 0) > 0:
        raise StorageRetentionError("foreign_stale_registration_present")
    if int(current.get("candidate_overflow_count") or 0) > 0:
        raise StorageRetentionError("registration_candidate_limit_exceeded")
    candidates = [
        str(item.get("id") or "")
        for item in current.get("stale_candidates") or []
        if isinstance(item, dict)
    ]
    if not candidates:
        return {"ok": True, "pruned": 0, "ids": [], "no_op": True}

    rc, _output = worktree_storage._git(root, "worktree", "prune", "--expire", "now", "--verbose")
    if rc != 0:
        raise StorageRetentionError("worktree_registration_prune_failed")
    after = worktree_storage.scan_worktree_registrations(root, worktree_base)
    if not after.get("ok"):
        raise StorageRetentionError(str(after.get("error") or "registration_rescan_failed"))
    remaining = {
        str(item.get("id") or "")
        for item in after.get("stale_candidates") or []
        if isinstance(item, dict)
    }
    pruned_ids = sorted(set(candidates) - remaining)
    if remaining.intersection(candidates):
        raise StorageRetentionError("worktree_registration_prune_incomplete")
    _append_audit(root, {
        "schema_id": "aiworkhub.storage_retention_audit.v1",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": "stale_registration_prune_completed",
        "count": len(pruned_ids),
        "ids": pruned_ids,
    })
    return {"ok": True, "pruned": len(pruned_ids), "ids": pruned_ids, "no_op": False}


def _iter_batch_rows(
    root: Path, worktree_base: Path, repo_id: str
) -> Iterator[dict[str, Any]]:
    """Stream every valid batch row without accumulating repository history."""
    qroot = _read_quarantine_root(root, worktree_base)
    if qroot is not None:
        for entry in sorted(qroot.iterdir(), reverse=True):
            if not entry.is_dir() or not _ID_RE.fullmatch(entry.name):
                continue
            try:
                value = _load_manifest(entry / MANIFEST_NAME, repo_id)
            except StorageRetentionError:
                continue
            states = [str(item.get("state") or "") for item in value["items"] if isinstance(item, dict)]
            quarantined_bytes = sum(
                int(item.get("size_bytes") or 0)
                for item in value["items"]
                if isinstance(item, dict) and item.get("state") == "quarantined"
            )
            deadline = str(value.get("restore_deadline") or "")
            try:
                expired = datetime.now(timezone.utc) >= datetime.fromisoformat(deadline)
            except ValueError:
                expired = False
            # A batch is reapable now if its undo window has expired OR it is empty
            # in BOTH its record and on disk -- exactly what ``purge`` accepts. An
            # empty batch is surfaced purge_eligible even inside a live window so it
            # never sits on the storage panel forever protecting nothing.
            reapable_empty = _batch_reapable_empty(value, entry)
            yield {
                "batch_id": value["batch_id"],
                "created_at": str(value.get("created_at") or ""),
                "restore_deadline": deadline,
                "status": str(value.get("status") or "unknown"),
                "quarantined_count": states.count("quarantined"),
                "restored_count": states.count("restored"),
                "bytes": quarantined_bytes,
                "purge_eligible": expired or reapable_empty,
                # Exactly the batches ``purge_empty_batches`` collects: empty in
                # BOTH record and on disk. Distinct from ``purge_eligible``, which
                # also covers expired-but-still-full batches that collector never
                # takes.
                "reapable_empty": reapable_empty,
            }


def list_batches(repo_root: Path | str, *, base: Path | None = None) -> dict[str, Any]:
    root = Path(repo_root).resolve()
    worktree_base = (base or configured_worktree_root(root)).resolve()
    rows = list(islice(_iter_batch_rows(root, worktree_base, _repo_id(root)), 100))
    return {"ok": True, "batches": rows, "count": len(rows)}


def _worktree_admin_dir(checkout: Path) -> Path | None:
    """The ``.git/worktrees/<name>`` administrative dir a checkout points at.

    A linked worktree's ``worktree/.git`` is a FILE whose ``gitdir:`` line names
    the admin entry that registers it. Returns that path (resolved against the
    checkout for the relative-path layout), or ``None`` when the checkout has no
    readable ``.git`` pointer (e.g. it is a plain directory, not a linked
    worktree).
    """
    try:
        text = (checkout / ".git").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("gitdir:"):
            target = stripped[len("gitdir:"):].strip()
            if not target:
                return None
            candidate = Path(target)
            if not candidate.is_absolute():
                candidate = (checkout / candidate).resolve()
            return candidate
    return None


def _admin_under_repo(admin: Path, repo_common_dir: str) -> bool:
    """True only when ``admin`` is this repository's own ``.git/worktrees/<name>``.

    Proof of ownership before any re-registration: the admin entry must sit
    directly under the exact git common dir resolved for this repository, so a
    foreign or unprovable claim is never fabricated into a registration.
    """
    if not repo_common_dir or admin.parent.name != "worktrees":
        return False
    git_dir = admin.parent.parent
    try:
        resolved = os.path.normcase(str(git_dir.resolve()))
    except OSError:
        resolved = os.path.normcase(str(git_dir))
    return resolved == repo_common_dir


def _reconstruct_registration(
    admin: Path, checkout: Path, head: str, repo_common_dir: str
) -> None:
    """Recreate a pruned ``.git/worktrees/<name>`` entry for a restored checkout.

    Only ever recreates an entry this repository provably owns (``admin`` under
    this repo's git dir) with a validated HEAD; anything unprovable raises so the
    caller records a loud failure rather than inventing a registration.
    """
    if not _admin_under_repo(admin, repo_common_dir):
        raise StorageRetentionError("retention_restore_foreign_registration")
    head = str(head or "").strip()
    if not _HEAD_RE.fullmatch(head):
        raise StorageRetentionError("retention_restore_head_unknown")
    admin.mkdir(parents=True, exist_ok=True)
    (admin / "commondir").write_text("../..\n", encoding="utf-8")
    (admin / "gitdir").write_text(str(checkout / ".git") + "\n", encoding="utf-8")
    (admin / "HEAD").write_text(head + "\n", encoding="utf-8")


def _reinstate_registration(
    root: Path,
    worktree_base: Path,
    item: Mapping[str, Any],
    repo_common_dir: str,
    *,
    head: str | None = None,
) -> None:
    """Reconnect one restored worktree to this repository's git registration.

    When the admin entry merely dangled (the checkout was moved and moved back
    but never pruned) ``git worktree repair`` reconnects it. When it was pruned
    away entirely, the entry is first reconstructed from the recorded HEAD, then
    repaired to canonicalise the two-way link. The caller verifies attribution
    afterwards, so a checkout that cannot be reconnected is never mistaken for a
    reinstated one.
    """
    checkout = worktree_base / str(item.get("id") or "") / "worktree"
    admin = _worktree_admin_dir(checkout)
    if admin is not None and not admin.exists():
        recovered_head = head if head is not None else str(item.get("head") or "")
        _reconstruct_registration(admin, checkout, recovered_head, repo_common_dir)
    worktree_storage._git(root, "worktree", "repair", str(checkout))


def restore(
    repo_root: Path | str,
    *,
    batch_id: str,
    confirm: bool,
    base: Path | None = None,
) -> dict[str, Any]:
    if not confirm:
        raise StorageRetentionError("explicit_confirmation_required")
    root = Path(repo_root).resolve()
    worktree_base = (base or configured_worktree_root(root)).resolve()
    batch = _verified_batch(root, worktree_base, batch_id)
    manifest_path = batch / MANIFEST_NAME
    manifest = _load_manifest(manifest_path, _repo_id(root))
    repo_common_dir = worktree_storage._git_common_dir(root)
    restored = 0
    reinstated: list[str] = []
    restored_orphaned: list[str] = []
    registration_lost: list[str] = []
    workspace_absent: list[str] = []
    authorities = {
        str(item.get("reclaim_authority") or "")
        for item in manifest["items"]
        if isinstance(item, dict)
    }
    terminal_needfix_tasks, needfix_verified = (
        _terminal_needfix_task_ids(root)
        if "terminal_needfix_request_ledger" in authorities
        else (set(), False)
    )
    if "terminal_task_request_ledger" in authorities:
        _protected, task_lineage_verified, _pinned, terminal_tasks, _unfinished = (
            _protected_attempt_ids(root)
        )
    else:
        task_lineage_verified, terminal_tasks = False, set()
    for item in manifest["items"]:
        if not isinstance(item, dict) or item.get("state") != "quarantined":
            continue
        item_id = str(item.get("id") or "")
        if not _ID_RE.fullmatch(item_id):
            continue
        source = batch / item_id
        destination = worktree_base / item_id
        if not source.is_dir() or source.is_symlink() or destination.exists():
            item["state"] = "restore_conflict"
            _atomic_json(manifest_path, manifest)
            continue
        atomic_replace(source, destination)
        restored += 1
        checkout = destination / "worktree"
        if not checkout.is_dir() or checkout.is_symlink():
            # NF-2026-00162: the retained workspace itself is gone (swept), not
            # merely dis-registered. Reinstating the registration would fail its
            # git-identity check and surface as ``restored_registration_lost`` /
            # ``retention_restore_registration_failed`` -- a hash/identity drift
            # that sends the operator hunting for tampering instead of for a swept
            # directory. Name the absence directly and skip the registration path,
            # whose comparison assumes the checkout is present.
            item["state"] = "restored_workspace_absent"
            workspace_absent.append(item_id)
            _atomic_json(manifest_path, manifest)
            continue
        # Moving the checkout back is only half the round trip: the git worktree
        # registration the quarantine move orphaned must be reinstated too, or the
        # restored directory is attributed to nobody and every reclamation path
        # loses sight of it permanently. Reinstate best-effort, then VERIFY the
        # attribution below so one un-reinstatable entry can never silently ride
        # out as a success.
        try:
            _reinstate_registration(root, worktree_base, item, repo_common_dir)
        except StorageRetentionError:
            pass
        if repo_common_dir and worktree_storage._git_common_dir(checkout) == repo_common_dir:
            item["state"] = "restored"
            reinstated.append(item_id)
        elif item.get("reclaim_authority") in {
            "terminal_needfix_request_ledger",
            "terminal_task_request_ledger",
        }:
            owner_task_id = worktree_storage._request_ledger_owner_task_id(
                root, worktree_base, destination
            )
            owner_terminal = False
            if item.get("reclaim_authority") == "terminal_needfix_request_ledger":
                owner_terminal = (
                    needfix_verified and owner_task_id in terminal_needfix_tasks
                )
            else:
                owner_terminal = (
                    task_lineage_verified and owner_task_id in terminal_tasks
                )
            if owner_terminal and owner_task_id == item.get("owner_task_id"):
                # This checkout was already orphaned before quarantine. Restoring
                # its files to that exact, ledger-owned state is a truthful full
                # rollback; no Git registration existed that could be reinstated.
                item["state"] = "restored_orphaned"
                restored_orphaned.append(item_id)
            else:
                item["state"] = "restored_registration_lost"
                registration_lost.append(item_id)
        else:
            # Files are back, but the registration could not be reinstated: record
            # a loud, non-ok outcome instead of reporting the worktree restored
            # when it is in fact stranded.
            item["state"] = "restored_registration_lost"
            registration_lost.append(item_id)
        _atomic_json(manifest_path, manifest)
    manifest["status"] = "restored" if restored else manifest.get("status", "quarantined")
    manifest["restored_count"] = len(reinstated) + len(restored_orphaned)
    manifest["restored_orphaned"] = sorted(restored_orphaned)
    manifest["registration_lost"] = sorted(registration_lost)
    manifest["workspace_absent"] = sorted(workspace_absent)
    _atomic_json(manifest_path, manifest)
    _append_audit(root, {
        "schema_id": "aiworkhub.storage_retention_audit.v1",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": "restore_completed",
        "batch_id": batch_id,
        "count": restored,
        "reinstated": len(reinstated),
        "restored_orphaned": sorted(restored_orphaned),
        "registration_lost": sorted(registration_lost),
        "workspace_absent": sorted(workspace_absent),
    })
    if workspace_absent:
        # Named ahead of any registration failure: a swept retained workspace is a
        # distinct condition from a registration/identity drift, and reporting it
        # as the latter is exactly the misdirection NF-2026-00162 removes.
        raise StorageRetentionError(
            "retention_restore_workspace_absent:" + ",".join(sorted(workspace_absent))
        )
    if registration_lost:
        # A restore that returns the files but not their registration is worse
        # than a failed restore: it looks like success while permanently
        # stranding storage. Fail loudly instead.
        raise StorageRetentionError(
            "retention_restore_registration_failed:" + ",".join(sorted(registration_lost))
        )
    return {
        "ok": True,
        "batch_id": batch_id,
        "restored": restored,
        "reinstated": len(reinstated),
        "restored_orphaned": len(restored_orphaned),
    }


def _purge_batch(
    root: Path,
    *,
    batch_id: str,
    batch: Path,
    manifest: Mapping[str, Any],
    current: datetime,
    ignore_deadline: bool = False,
) -> dict[str, Any]:
    # ``ignore_deadline`` is the janitor's path for batches the retention sweep
    # made: they carry no undo promise, so their deadline is not consulted.
    if not ignore_deadline:
        try:
            deadline = datetime.fromisoformat(str(manifest.get("restore_deadline") or ""))
        except ValueError as exc:
            raise StorageRetentionError("retention_deadline_invalid") from exc
        # The undo window protects every batch that still holds a worktree a
        # restore could return. A batch empty in BOTH its record and on disk
        # holds nothing to restore, so it is reapable before its deadline; a
        # batch whose record reads empty while its directory still holds bytes
        # keeps its full window.
        if current < deadline and not _batch_reapable_empty(manifest, batch):
            raise StorageRetentionError("retention_undo_window_active")
    from .dependency_trees import unlink as unlink_dependency_trees

    # NF-2026-03088: a quarantined worktree's dependency links go first, never followed.
    unlink_dependency_trees(batch)
    shutil.rmtree(batch)
    # The worktree registrations deliberately remain intact during the undo
    # window so restore is lossless. Only after permanent purge do we prune
    # missing registrations from this exact repository.
    worktree_storage._git(root, "worktree", "prune")
    _append_audit(root, {
        "schema_id": "aiworkhub.storage_retention_audit.v1",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": "purge_completed",
        "batch_id": batch_id,
        "bytes": int(manifest.get("quarantined_bytes") or 0),
    })
    return {"ok": True, "batch_id": batch_id, "purged": True, "bytes": int(manifest.get("quarantined_bytes") or 0)}


def purge(
    repo_root: Path | str,
    *,
    batch_id: str,
    confirm: bool,
    base: Path | None = None,
) -> dict[str, Any]:
    if not confirm:
        raise StorageRetentionError("explicit_confirmation_required")
    root = Path(repo_root).resolve()
    worktree_base = (base or configured_worktree_root(root)).resolve()
    batch = _verified_batch(root, worktree_base, batch_id)
    manifest = _load_manifest(batch / MANIFEST_NAME, _repo_id(root))
    if "deadline_authentication" in manifest and not _authenticated_manifest(root, manifest):
        raise StorageRetentionError("retention_deadline_authentication_invalid")
    return _purge_batch(
        root,
        batch_id=batch_id,
        batch=batch,
        manifest=manifest,
        current=datetime.now(timezone.utc),
    )


def purge_empty_batches(
    repo_root: Path | str, *, confirm: bool, base: Path | None = None
) -> dict[str, Any]:
    """Operator-invoked collector for empty worktree quarantine batches.

    ``quarantine`` now reaps an empty batch at the moment it opens one, so new
    empty batches never accumulate at the source. This is the consumer for any
    that already exist (created before that self-reap, or by an older build): one
    named, operator-reachable trigger that removes every batch empty in BOTH its
    record and on disk, and only those. A batch holding any file -- including a
    record-empty batch that still physically holds bytes -- is never touched here;
    it keeps its full undo window and is handled by the ordinary restore/purge
    path. Mirrors ``terminal_log_retention.purge_empty_batches``.
    """
    if not confirm:
        raise StorageRetentionError("explicit_confirmation_required")
    root = Path(repo_root).resolve()
    worktree_base = (base or configured_worktree_root(root)).resolve()
    qroot = _read_quarantine_root(root, worktree_base)
    if qroot is None:
        return {"ok": True, "purged": 0, "batch_ids": [], "bytes": 0}
    repo_id = _repo_id(root)
    purged: list[str] = []
    for entry in sorted(qroot.iterdir()):
        if not entry.is_dir() or entry.is_symlink() or not _ID_RE.fullmatch(entry.name):
            continue
        try:
            manifest = _load_manifest(entry / MANIFEST_NAME, repo_id)
        except StorageRetentionError:
            continue
        if _batch_reapable_empty(manifest, entry):
            shutil.rmtree(entry, ignore_errors=True)
            purged.append(entry.name)
    if purged:
        _append_audit(root, {
            "schema_id": "aiworkhub.storage_retention_audit.v1",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "action": "empty_batches_collected",
            "count": len(purged),
            "batch_ids": sorted(purged),
            "bytes": 0,
        })
    return {"ok": True, "purged": len(purged), "batch_ids": sorted(purged), "bytes": 0}


def _recorded_heads(root: Path, worktree_base: Path) -> dict[str, str]:
    """Map worktree id -> recorded HEAD from this repository's batch manifests.

    A worktree whose admin entry (and its HEAD) was pruned can still be proven to
    belong here when a quarantine batch this repository wrote recorded that exact
    id and head. Read-only: consults only manifests this repo's identity opens.
    """
    heads: dict[str, str] = {}
    try:
        qroot = _read_quarantine_root(root, worktree_base)
        repo_id = _repo_id(root)
    except StorageRetentionError:
        return heads
    if qroot is None:
        return heads
    for entry in sorted(qroot.iterdir()):
        if not entry.is_dir() or not _ID_RE.fullmatch(entry.name):
            continue
        try:
            manifest = _load_manifest(entry / MANIFEST_NAME, repo_id)
        except StorageRetentionError:
            continue
        for item in manifest.get("items") or []:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "")
            head = str(item.get("head") or "").strip()
            if item_id and _HEAD_RE.fullmatch(head):
                heads.setdefault(item_id, head)
    return heads


def recover_stranded_worktrees(
    repo_root: Path | str,
    *,
    confirm: bool = False,
    reason: str = "",
    base: Path | None = None,
) -> dict[str, Any]:
    """Explicit, operator-invoked recovery for already-stranded worktrees.

    A worktree stranded by a past lossy restore is on disk, counted in the
    footprint, yet attributed to nobody -- outside every reclamation path. This
    is the inverse of :func:`prune_stale_registrations` (which drops stale
    registrations): it reinstates the registration for stranded worktrees this
    repository provably owns, and reports the remainder as orphaned-but-
    reclaimable with their count and bytes so an operator can act.

    It is invoked ONLY by an explicit operator call (e.g. the dashboard's
    "recover stranded storage" action). It NEVER runs on import, on a read, or as
    a side effect of any preview/snapshot/restore path -- ``invoked_from`` in the
    result records exactly that. ``confirm=False`` (the default) is a read-only
    report of what it would do; ``confirm=True`` requires a non-empty ``reason``,
    performs the re-registration, and records the reason in the audit log.
    """
    root = Path(repo_root).resolve()
    worktree_base = (base or configured_worktree_root(root)).resolve()
    repo_common_dir = worktree_storage._git_common_dir(root)
    if not repo_common_dir:
        raise StorageRetentionError("retention_repo_git_dir_unresolved")
    recorded_heads = _recorded_heads(root, worktree_base)
    reattachable: list[dict[str, Any]] = []
    orphaned: list[dict[str, Any]] = []
    if worktree_base.is_dir():
        for entry in sorted(worktree_base.iterdir()):
            if (
                not entry.is_dir()
                or entry.name.startswith(".")
                or not _ID_RE.fullmatch(entry.name)
            ):
                continue
            checkout = entry / "worktree"
            if not checkout.is_dir():
                continue
            if worktree_storage._git_common_dir(checkout) == repo_common_dir:
                continue  # healthy: still attributed to this repository
            size = worktree_storage.directory_size_bytes(entry)
            admin = _worktree_admin_dir(checkout)
            admin_ours = admin is not None and _admin_under_repo(admin, repo_common_dir)
            head = recorded_heads.get(entry.name, "")
            # Provably ours when the admin entry it names is under this repo's git
            # dir AND is either still present (repair reconnects it) or its HEAD
            # was recorded by one of our own batches (reconstruct then repair).
            provable = bool(admin_ours) and (admin.exists() or bool(_HEAD_RE.fullmatch(head)))
            if provable:
                reattachable.append({"id": entry.name, "size_bytes": size})
            else:
                orphaned.append({
                    "id": entry.name,
                    "size_bytes": size,
                    "reason": "head_unrecoverable" if admin_ours else "unprovable_foreign_repo",
                })
    reattachable.sort(key=lambda item: item["id"])
    orphaned.sort(key=lambda item: item["id"])
    report: dict[str, Any] = {
        "ok": True,
        "schema_id": SCHEMA_ID,
        "dry_run": not confirm,
        "invoked_from": (
            "storage_retention.recover_stranded_worktrees "
            "(explicit operator action; never on import or as a read side effect)"
        ),
        "reason": str(reason or ""),
        "reattachable": reattachable,
        "reattachable_count": len(reattachable),
        "reattachable_bytes": sum(int(item["size_bytes"]) for item in reattachable),
        "orphaned_reclaimable": orphaned,
        "orphaned_reclaimable_count": len(orphaned),
        "orphaned_reclaimable_bytes": sum(int(item["size_bytes"]) for item in orphaned),
        # NF-2026-02727: trees whose request record is gone (and blocked
        # candidates carried by a sealed delta), judged exactly as the
        # janitor's orphan_trees step judges them; the sweep reclaims them.
        "orphan_trees": _orphan_tree_report_or_error(root, worktree_base),
    }
    if not confirm:
        return report
    if not str(reason or "").strip():
        raise StorageRetentionError("retention_recover_reason_required")
    reattached: list[str] = []
    failed: list[str] = []
    for item in reattachable:
        item_id = item["id"]
        try:
            _reinstate_registration(
                root,
                worktree_base,
                {"id": item_id, "head": recorded_heads.get(item_id, "")},
                repo_common_dir,
                head=recorded_heads.get(item_id, ""),
            )
        except StorageRetentionError:
            pass
        checkout = worktree_base / item_id / "worktree"
        if worktree_storage._git_common_dir(checkout) == repo_common_dir:
            reattached.append(item_id)
        else:
            failed.append(item_id)
    _append_audit(root, {
        "schema_id": "aiworkhub.storage_retention_audit.v1",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": "stranded_recovery_completed",
        "reason": str(reason or ""),
        "reattached": sorted(reattached),
        "reattach_failed": sorted(failed),
        "orphaned_reclaimable_count": len(orphaned),
        "orphaned_reclaimable_bytes": report["orphaned_reclaimable_bytes"],
    })
    report["reattached"] = sorted(reattached)
    report["reattached_count"] = len(reattached)
    report["reattach_failed"] = sorted(failed)
    report["ok"] = not failed
    return report


def run_repository_cleanup(
    repo_root: Path | str, *, base: Path | None = None
) -> dict[str, Any]:
    """Run one repository janitor sweep using the wall clock."""
    return _run_repository_cleanup(
        repo_root,
        base=base,
        now=datetime.now(timezone.utc).timestamp(),
    )


def _janitor_worker_count() -> int:
    """Threads for per-item janitor deletion: every core but one, never zero."""
    return max(1, (os.cpu_count() or 2) - 1)


def _janitor_mtime(path: Path) -> float:
    """Newest lstat mtime of ``path`` and its direct children; links are never followed."""
    newest = path.lstat().st_mtime
    if path.is_dir() and not path.is_symlink():
        with contextlib.suppress(OSError):
            for child in path.iterdir():
                with contextlib.suppress(OSError):
                    newest = max(newest, child.lstat().st_mtime)
    return newest


def _scratch_tree_mtime(path: Path) -> tuple[float, bool]:
    """Newest mtime of the whole tree under ``path``, and whether it was walked fully.

    ``_janitor_mtime`` sees only the folder and its direct children; this adds
    the newest regular file below them (:func:`_walk_files_bounded`). The bool is
    ``False`` when the walk was cut at ``_BASE_PIN_SCAN_MAX_ENTRIES`` or an entry
    could not be read: an incomplete walk proves nothing about age.
    """
    newest = _janitor_mtime(path)
    if not path.is_dir():
        return newest, True
    state: dict[str, Any] = {"errors": [], "scan_truncated": False}
    for entry in _walk_files_bounded(path, state):
        try:
            newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
        except OSError as exc:
            state["errors"].append(f"stat_failed:{entry.name}:{_errno_code(exc)}")
    return newest, not state["scan_truncated"] and not state["errors"]


def _janitor_parallel(
    items: list[Path], action: Callable[[Path], Any]
) -> list[tuple[Path, str]]:
    """Apply ``action`` to every item on the janitor pool, each in isolation.

    Deletion is I/O-bound and ``rmtree``/``unlink`` release the GIL. Failures
    come back in input order, so the result equals a sequential pass.
    """

    def attempt(item: Path) -> str:
        try:
            action(item)
        except Exception as exc:
            return f"{item.name}: {type(exc).__name__}: {exc}"[:300]
        return ""

    if not items:
        return []
    workers = max(1, min(_janitor_worker_count(), len(items)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="aiworkhub-janitor") as pool:
        outcomes = list(pool.map(attempt, items))
    return [(item, error) for item, error in zip(items, outcomes) if error]


def _janitor_worktrees(root: Path, base: Path | None = None) -> dict[str, Any]:
    """GC finalized workspaces, then name why every remaining tree is kept.

    NF-2026-02725: :func:`plan_worktree_reclaim` and this executor must not
    silently diverge. Every request directory still under ``base`` after the
    sweep carries a recorded reason (the GC's own skip reason, else one derived
    from the request's latest process event, else ``not_in_process_log``), so a
    tree the planner lists as ``would_remove`` is either gone or explained.
    ``base`` ``None`` means the root of the running janitor sweep
    (:func:`_janitor_sweep_scope`); outside a sweep there is no accounting and
    the historical result is returned unchanged.
    """
    from . import process_launcher  # local import: cycle-safe

    if base is None:
        base = _janitor_sweep_scope()[0]
    # ONE full projection read per sweep (NF-2026-02116): the short-lived
    # manager's construction reconcile and its GC sweep share the read while
    # the ledger generation is unchanged; any append forces a fresh read.
    with process_launcher.shared_request_projection():
        manager = process_launcher.ProcessManager(repo=root)
        result = manager._gc_finalized_workspaces()
        if base is None:
            return result
        # The GC keeps its historical zero-argument signature (overrides and
        # stubs stay valid); its keep reasons ride on the manager, and a GC
        # that records none degrades every kept tree to the derived reason.
        reasons = dict(getattr(manager, "_last_gc_keep_reasons", None) or {})
        latest = manager._latest_by_request() if manager.process_log_path.exists() else {}
    result["kept"] = _account_kept_trees(
        Path(base), reasons, latest, process_launcher.GC_CANDIDATE_PROCESS_STATES
    )
    return result


def _janitor_sweep_scope() -> tuple[Path | None, float | None]:
    """``(worktree_base, now)`` of the janitor sweep running on this thread.

    Set only by :func:`_run_repository_cleanup` for the duration of its steps,
    so a step called directly (tests, tools) never walks a root it was not
    explicitly given, and step stubs keep their one-argument signature.
    """
    scope = getattr(_JANITOR_ACTIVE, "sweep", None)
    if not isinstance(scope, tuple) or len(scope) != 2:
        return None, None
    return scope


def _managed_request_dirs(base: Path) -> tuple[list[tuple[str, Path, bool]], bool]:
    """Sorted ``(request_id, dir, unsafe)`` of the request directories under ``base``.

    Bounded by ``_BASE_PIN_SCAN_MAX_ENTRIES`` (the second value reports a cut).
    Dot-named entries (the quarantine) and names that are no request id are not
    request directories; a symlinked or junction entry is listed as ``unsafe``
    and never followed.
    """
    rows: list[tuple[str, Path, bool]] = []
    truncated = False
    try:
        iterator = os.scandir(base)
    except FileNotFoundError:
        return rows, False
    with iterator:
        for entry in iterator:
            if len(rows) >= _BASE_PIN_SCAN_MAX_ENTRIES:
                truncated = True
                break
            if entry.name.startswith(".") or not _ID_RE.fullmatch(entry.name):
                continue
            try:
                linked = entry.is_symlink() or bool(
                    getattr(entry, "is_junction", lambda: False)()
                )
                if not linked and not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                linked = True
            rows.append((entry.name, Path(entry.path), linked))
    rows.sort(key=lambda row: row[0])
    return rows, truncated


def _gc_keep_reason(event: Any, gc_states: frozenset[str] | set[str]) -> str:
    """Why the GC sweep did not visit a request: derived from its latest event."""
    if not isinstance(event, Mapping):
        return "not_in_process_log"
    state = str(event.get("state") or "")
    if state not in gc_states:
        return f"process_not_terminal:{state or 'unknown'}"[:80]
    if event.get("workspace_quarantined"):
        return "workspace_quarantined"
    if not event.get("workspace_retained"):
        return "workspace_not_retained"
    # Liveness was never probed here: only the GC's own probe may say process_alive.
    return "keep_reason_unrecorded"


def _reason_key(reason: str) -> str:
    """Count key of a skip reason: drop free-text tails (exception text, paths)."""
    if reason.startswith("process_not_terminal:"):
        return reason[:80]
    return reason.split(":", 1)[0][:80] or "unnamed"


def _account_kept_trees(
    base: Path,
    gc_reasons: Mapping[str, str],
    latest: Mapping[str, Any],
    gc_states: frozenset[str] | set[str],
) -> dict[str, Any]:
    """Per-tree and per-reason account of the trees still under ``base``."""
    rows, truncated = _managed_request_dirs(base)
    counts: dict[str, int] = {}
    trees: list[dict[str, str]] = []
    for request_id, _path, unsafe in rows:
        reason = gc_reasons.get(request_id) or "not_gc_candidate"
        if unsafe:
            reason = "unsafe_workspace_shape"
        elif reason == "not_gc_candidate":
            reason = _gc_keep_reason(latest.get(request_id), gc_states)
        key = _reason_key(reason)
        counts[key] = counts.get(key, 0) + 1
        if len(trees) < _BASE_PIN_SKIP_REPORT_LIMIT:
            trees.append({"id": request_id, "reason": reason[:200]})
    return {
        "count": len(rows),
        "by_reason": dict(sorted(counts.items())),
        "trees": trees,
        "trees_truncated": len(rows) > len(trees),
        "scan_truncated": truncated,
    }


def _prune_decided_rework_deltas(root: Path, now: float) -> dict[str, Any]:
    """Delete sealed rework deltas that no undecided task references.

    Covers ``<digest>.json`` artifacts and the ``.rework-delta-*.tmp`` files an
    interrupted seal leaves behind. Both must be 24 hours old: a seal whose card
    update has not landed yet is not referenced so far.

    Sidecar blobs (``blobs/<sha256>``, NF-2026-01739) are pruned afterwards,
    only when no delta JSON still kept on disk references them AND they are
    24 hours old; an unreadable kept JSON keeps every blob.
    """
    directory = configured_runtime_root(root) / "rework_deltas"
    result: dict[str, Any] = {"scanned": 0, "removed": 0, "bytes_freed": 0, "errors": []}
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return result
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise StorageRetentionError("rework_delta_root_invalid")
    referenced = task_store.referenced_rework_delta_digests(root)
    targets: list[Path] = []
    sizes: dict[Path, int] = {}
    for entry in sorted(directory.iterdir()):
        temp = entry.name.startswith(".rework-delta-") and entry.name.endswith(".tmp")
        if not temp and entry.suffix != ".json":
            continue
        try:
            entry_info = entry.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(entry_info.st_mode):
            continue
        result["scanned"] += 1
        if not temp and entry.stem in referenced:
            continue
        try:
            if now - _janitor_mtime(entry) < JANITOR_MIN_AGE_SECONDS:
                continue
        except OSError:
            continue
        targets.append(entry)
        sizes[entry] = int(entry_info.st_size)
    failures = _janitor_parallel(targets, lambda path: path.unlink())
    blob_targets = _rework_blob_prune_targets(directory, now, result, sizes)
    refreshed: set[Path] = set()

    def unlink_blob(path: Path) -> None:
        # Re-check the age right before the unlink: a seal that reused this
        # blob refreshes its mtime BEFORE publishing the delta naming it, so a
        # refresh after the scan above means a delta may already reference it.
        if now - _janitor_mtime(path) < JANITOR_MIN_AGE_SECONDS:
            refreshed.add(path)
            return
        path.unlink()

    if blob_targets:
        failures += _janitor_parallel(blob_targets, unlink_blob)
    kept = {path for path, _error in failures} | refreshed
    removed = [path for path in (*targets, *blob_targets) if path not in kept]
    result["removed"] = len(removed)
    result["bytes_freed"] = sum(sizes[path] for path in removed)
    result["errors"] += [error for _path, error in failures]
    result["ok"] = not result["errors"]
    return result


def _rework_blob_prune_targets(
    directory: Path, now: float, result: dict[str, Any], sizes: dict[Path, int],
) -> list[Path]:
    """Aged sidecar blobs no delta JSON left in ``directory`` references."""
    blob_dir = directory / REWORK_DELTA_BLOB_DIRNAME
    try:
        info = blob_dir.lstat()
    except FileNotFoundError:
        return []
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise StorageRetentionError("rework_delta_blob_root_invalid")
    kept: set[str] = set()
    for artifact in sorted(directory.glob("*.json")):
        try:
            artifact_info = artifact.lstat()
            if not stat.S_ISREG(artifact_info.st_mode):
                continue
            if artifact_info.st_size > 64 * 1024 * 1024:
                raise ValueError("rework_delta_artifact_too_large")
            kept.update(rework_delta_blob_refs(artifact.read_bytes()))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, WorkspaceError) as exc:
            # Fail closed: a kept delta we cannot read may name any blob.
            result["errors"].append(f"rework_delta_blob_refs_unreadable:{artifact.name}:{exc}"[:300])
            return []
    targets: list[Path] = []
    for entry in sorted(blob_dir.iterdir()):
        temp = entry.name.startswith(".rework-blob-") and entry.name.endswith(".tmp")
        if not temp and not re.fullmatch(r"[0-9a-f]{64}", entry.name):
            continue
        try:
            entry_info = entry.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(entry_info.st_mode):
            continue
        result["scanned"] += 1
        if not temp and entry.name in kept:
            continue
        try:
            if now - _janitor_mtime(entry) < JANITOR_MIN_AGE_SECONDS:
                continue
        except OSError:
            continue
        targets.append(entry)
        sizes[entry] = int(entry_info.st_size)
    return targets


def _janitor_logs(root: Path) -> dict[str, Any]:
    from . import terminal_log_retention  # local import: cycle-safe

    return terminal_log_retention.enforce(root)


def _ledger_latest_by_request(root: Path) -> dict[str, dict[str, Any]]:
    from . import process_launcher  # local import: cycle-safe

    return process_launcher.ProcessManager(repo=root)._latest_by_request()


def _remove_unattributed_worktrees(
    root: Path, worktree_base: Path, now: float
) -> dict[str, Any]:
    """Delete worktree-root directories that no request still owns.

    A directory is released when the request ledger has no row for it, or its
    latest row is terminal and no longer retains the workspace (step 1 decides
    retained ones). It must also be 24 hours old: a launch creates its tree
    before it records its request. Dot-directories, including the quarantine
    root, and anything that resolves outside the root are never touched.
    """
    from . import process_launcher  # local import: cycle-safe

    result: dict[str, Any] = {"scanned": 0, "removed": [], "kept": 0, "errors": []}
    try:
        base_info = worktree_base.lstat()
    except FileNotFoundError:
        return result
    if stat.S_ISLNK(base_info.st_mode) or not stat.S_ISDIR(base_info.st_mode):
        raise StorageRetentionError("worktree_root_invalid")
    latest = _ledger_latest_by_request(root)
    targets: list[Path] = []
    for entry in sorted(worktree_base.iterdir()):
        if entry.name.startswith(".") or not _ID_RE.fullmatch(entry.name):
            continue
        if _is_validation_tree_id(entry.name):
            continue  # owned by the validation_trees step (NF-2026-02954)
        try:
            info = entry.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            continue
        try:
            if entry.resolve().parent != worktree_base:  # junction or reparse point
                continue
        except OSError:
            continue
        result["scanned"] += 1
        row = latest.get(entry.name)
        released = row is None or (
            str(row.get("state") or "") in process_launcher.TERMINAL_PROCESS_STATES
            and row.get("workspace_retained") is False
        )
        try:
            young = released and now - _janitor_mtime(entry) < JANITOR_MIN_AGE_SECONDS
        except OSError:
            continue
        if not released or young:
            result["kept"] += 1
            continue
        targets.append(entry)
    if targets:
        # The card lineage is read only when a tree is otherwise deletable, so an
        # idle sweep never pays for it. A tree a card still names (a pending card's
        # unsealed rework predecessor included) is kept. Unverified lineage in a
        # repository with a project manifest keeps every target: unknown is never
        # deletable. Without a manifest there is no task store to name a card.
        from .repository_state import PROJECT_MANIFEST_REL  # local import: cycle-safe

        protected, verified, _pinned, _terminal, _unfinished = (
            _janitor_protected_attempt_ids(root)
        )
        if not verified and (root / PROJECT_MANIFEST_REL).is_file():
            result["kept"] += len(targets)
            targets = []
        else:
            result["kept"] += sum(1 for entry in targets if entry.name in protected)
            targets = [entry for entry in targets if entry.name not in protected]
    held: set[Path] = set()
    held_lock = threading.Lock()

    def _delete(entry: Path) -> None:
        try:
            cleanup_workspace(root, entry / "worktree", entry / "home")
        except WorkspaceError as exc:
            if str(exc).startswith(LIVE_CANDIDATE_RETAINED_MARKER):
                # NF-2026-03220: a card took the tree after the plan; cleanup refused
                # before touching anything. A named keep, not a failure.
                with held_lock:
                    held.add(entry)
                return
            raise

    failures = _janitor_parallel(targets, _delete)
    failed = {path for path, _error in failures}
    result["kept"] += len(held)
    removed = [entry for entry in targets if entry not in failed and entry not in held]
    result["removed"] = [entry.name for entry in removed]
    result["errors"] = [error for _path, error in failures]
    return result


def _purge_retention_batches(
    root: Path, worktree_base: Path, now: float
) -> dict[str, Any]:
    """Purge sweep-made quarantine batches now; every other batch keeps its deadline.

    Only an authenticated manifest is trusted. Only a signed ``"source":
    "sweep"`` marks a batch the automatic sweep wrote; such a batch is purged
    whatever its deadline. A legacy manifest without ``source`` and a
    ``quarantine()`` batch signed ``"source": "manual"`` keep their undo
    window. A manifest whose source was stripped or edited fails
    authentication and is skipped, not purged.
    """
    result: dict[str, Any] = {
        "purged": 0, "bytes_freed": 0, "kept": 0, "skipped": 0, "next_deadline": None,
    }
    current = datetime.fromtimestamp(now, timezone.utc)
    repo_id = _repo_id(root)
    next_deadline: tuple[datetime, str] | None = None
    for row in _iter_batch_rows(root, worktree_base, repo_id):
        batch_id = str(row.get("batch_id") or "")
        try:
            batch = _verified_batch(root, worktree_base, batch_id)
            manifest = _load_manifest(batch / MANIFEST_NAME, repo_id)
        except StorageRetentionError:
            result["skipped"] += 1
            continue
        if not _authenticated_manifest(root, manifest):
            result["skipped"] += 1
            continue
        sweep_made = manifest.get("source") == "sweep"
        if not sweep_made:
            deadline = str(manifest.get("restore_deadline") or "")
            try:
                parsed = datetime.fromisoformat(deadline)
                window_open = current < parsed
            except (TypeError, ValueError):
                result["skipped"] += 1
                continue
            if window_open and not _batch_reapable_empty(manifest, batch):
                result["kept"] += 1
                if next_deadline is None or parsed < next_deadline[0]:
                    next_deadline = (parsed, deadline)
                continue
        try:
            purged = _purge_batch(
                root,
                batch_id=batch_id,
                batch=batch,
                manifest=manifest,
                current=current,
                ignore_deadline=sweep_made,
            )
        except StorageRetentionError:
            result["skipped"] += 1
            continue
        result["purged"] += 1
        result["bytes_freed"] += int(purged.get("bytes") or 0)
    result["next_deadline"] = next_deadline[1] if next_deadline else None
    return result


DELETING_MIN_AGE_SECONDS = 600  # NF-2026-03290: a live deletion thread keeps its dir younger


def _remove_stale_deleting(worktree_base: Path, now: float) -> dict[str, Any]:
    """Delete ``<worktree_base>/.deleting`` entries older than 10 minutes.

    Leftovers of a process that ended before its background thread finished.
    Symlinks and junctions are skipped (never followed); younger entries are
    kept because the thread of a running process may still be deleting them.
    """
    from . import worker_workspace  # local import: cycle-safe
    from .workspace_cleanup_retry import DELETING_DIR_NAME

    result: dict[str, Any] = {"scanned": 0, "removed": [], "kept": 0, "errors": []}
    holding = worktree_base / DELETING_DIR_NAME
    try:
        info = holding.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return result
        resolved = holding.resolve()
        entries = sorted(holding.iterdir())
    except OSError:
        return result
    targets: list[Path] = []
    for entry in entries:
        try:
            entry_info = entry.lstat()
            if stat.S_ISLNK(entry_info.st_mode) or not stat.S_ISDIR(entry_info.st_mode):
                continue
            if entry.resolve().parent != resolved:  # junction or reparse point
                continue
            result["scanned"] += 1
            young = now - _janitor_mtime(entry) < DELETING_MIN_AGE_SECONDS
        except OSError:
            continue
        if young:
            result["kept"] += 1
            continue
        targets.append(entry)
    failures = _janitor_parallel(targets, worker_workspace._rmtree_workspace_owned)
    failed = {path for path, _error in failures}
    result["removed"] = [entry.name for entry in targets if entry not in failed]
    result["errors"] = [error for _path, error in failures]
    if not failures:
        try:
            holding.rmdir()  # only succeeds once it is empty
        except OSError:
            pass
    return result


def _janitor_unattributed(
    root: Path, worktree_base: Path, now: float
) -> dict[str, Any]:
    # The worktree root must be a strict descendant of the repository: the
    # repository itself holds ID-shaped source dirs, and a root outside it may
    # be shared with work that is not this repository's to judge.
    if worktree_base == root:
        return {"skipped": "worktree_root_is_repository"}
    if root not in worktree_base.parents:
        return {"skipped": "shared_worktree_root"}
    parts: dict[str, Any] = {}
    failed_parts: list[str] = []
    for part, run in (
        ("worktrees", lambda: _remove_unattributed_worktrees(root, worktree_base, now)),
        ("deleting", lambda: _remove_stale_deleting(worktree_base, now)),
        ("batches", lambda: _purge_retention_batches(root, worktree_base, now)),
    ):
        # Each part runs on its own: an unreadable input (a locked ledger) fails
        # only the part that reads it, and the other two still run.
        try:
            parts[part] = run()
        except Exception as exc:  # noqa: BLE001 - recorded per part, never silent
            message = f"{type(exc).__name__}: {str(exc)[:200]}"
            parts[part] = {"error": message}
            failed_parts.append(f"{part}: {message}")
    worktrees, deleting, batches = parts["worktrees"], parts["deleting"], parts["batches"]
    batches_ok = batches.get("ok") is not False
    worktree_errors = list(worktrees.get("errors") or []) + list(deleting.get("errors") or [])
    errors = failed_parts + worktree_errors
    return {
        "ok": not errors and batches_ok,
        "worktrees": worktrees,
        "deleting": deleting,
        "batches": batches,
        "errors": errors,
    }


def _janitor_registrations(root: Path, worktree_base: Path) -> dict[str, Any]:
    scan = worktree_storage.scan_worktree_registrations(root, worktree_base)
    if not scan.get("ok"):
        raise StorageRetentionError(str(scan.get("error") or "registration_preview_failed"))
    if not scan.get("safe_to_prune"):
        return {"ok": True, "pruned": 0, "safe_to_prune": False}
    return prune_stale_registrations(
        root,
        preview_digest=str(scan.get("preview_digest") or ""),
        confirm=True,
        base=worktree_base,
    )


def _janitor_records(root: Path) -> dict[str, Any]:
    from . import task_retention  # local import: cycle-safe

    return task_retention.run_records_janitor(root)


TASK_STORE_COMPACTION_PASS_NAME = "task-store-compaction"


def _janitor_task_store(root: Path) -> dict[str, Any]:
    """Phase A compaction of old finished cards, run by the sweep (NF-2026-02106).

    Non-dry-run, in ``task_store_compaction``'s own bounded batches
    (``DEFAULT_BATCH_SIZE`` cards, each batch one short write lease). Every
    folded block is never folded again, so a repeated sweep changes no bytes.
    A repository without a ready canonical store has no card to compact: that
    is a named skip, not a pass. Any other refusal raises into
    ``_janitor_step``, which records it in the sweep result and files the
    ``janitor:task_store:<ExcClass>`` NeedFix; it never leaves the sweep.

    The pass runs at most once in 24 hours per repository (NF-2026-03283), using
    ``terminal_log_retention``'s daily-pass stamp. Only a report that is ok with
    ``write_conflicts == 0`` writes the stamp: a not-ready store, a failed
    report, an exception or a conflicted card leaves the pass due, so the next
    sweep retries it. The command line and direct calls of
    ``task_store_compaction`` are never throttled.
    """
    from . import (  # local import: cycle-safe
        task_store,
        task_store_compaction,
        terminal_log_retention,
    )

    if not terminal_log_retention.daily_pass_due(root, TASK_STORE_COMPACTION_PASS_NAME):
        return {"ok": True, "skipped": "ran_within_24h"}
    try:
        report = task_store_compaction.compact_finished_cards(
            root,
            dry_run=False,
            batch_size=task_store_compaction.DEFAULT_BATCH_SIZE,
        )
    except task_store.StorageNotReadyError as exc:
        return {"ok": True, "skipped": "storage_not_ready", "reason": str(exc)[:200]}
    if report.get("ok") is not True:
        vacuum = report.get("vacuum")
        detail = (vacuum.get("error") if isinstance(vacuum, dict) else None) or report.get("error")
        raise task_store_compaction.CompactionError(str(detail or "compaction_not_ok")[:300])
    conflicts = report.get("write_conflicts")
    if conflicts == 0 and not isinstance(conflicts, bool):
        terminal_log_retention.mark_daily_pass(root, TASK_STORE_COMPACTION_PASS_NAME)
    return report


# One NeedFix identity per janitor signal, shared by the side that files it and
# the side that resolves it once the signal clears. With an empty ``signal``
# the title is the prefix every title of that step shares.
_JANITOR_TITLE = "janitor:{step}:{signal}"
_JANITOR_STEP_FAILED = "Automatic cleanup step '{step}' failed."
_JANITOR_DELETE_FAILED = "Automatic cleanup step '{step}' could not delete some items."
_JANITOR_WORKTREES_KEPT = "Automatic cleanup kept worktrees it could not release ({kind})."


def _file_janitor_needfix(
    root: Path,
    result: dict[str, Any],
    *,
    title: str,
    description: str,
    evidence: Mapping[str, Any],
) -> None:
    """File one NeedFix; a fixed title and description make a repeat deduplicate."""
    from . import needfix_store  # local import: cycle-safe

    try:
        row = needfix_store.add_needfix(
            root, title=title, description=description, evidence=dict(evidence)
        )
    except Exception as exc:
        result.setdefault("needfix_errors", []).append(
            f"{title}: {type(exc).__name__}: {exc}"[:300]
        )
        return
    needfix_id = str(row.get("id") or "")
    if needfix_id and needfix_id not in result["needfix"]:
        result["needfix"].append(needfix_id)


def _clear_janitor_needfix(
    root: Path,
    result: dict[str, Any],
    *,
    description: str,
    evidence: Mapping[str, Any],
    title: str = "",
    title_prefix: str = "",
) -> None:
    """Resolve what a cleared janitor signal filed; a failure is recorded, never raised."""
    from . import needfix_store  # local import: cycle-safe

    try:
        cleared = needfix_store.resolve_cleared_signal(
            root,
            title=title,
            title_prefix=title_prefix,
            description=description,
            evidence=dict(evidence),
        )
    except Exception as exc:
        result.setdefault("needfix_errors", []).append(
            f"{title or title_prefix + '*'}: {type(exc).__name__}: {exc}"[:300]
        )
        return
    for needfix_id in cleared:
        resolved = result.setdefault("needfix_resolved", [])
        if needfix_id not in resolved:
            resolved.append(needfix_id)


def _clear_janitor_step_needfix(root: Path, name: str, result: dict[str, Any]) -> None:
    """A step that ended ok resolves what its raised or partial runs filed."""
    evidence = {"step": name}
    _clear_janitor_needfix(
        root,
        result,
        title_prefix=_JANITOR_TITLE.format(step=name, signal=""),
        description=_JANITOR_STEP_FAILED.format(step=name),
        evidence=evidence,
    )
    _clear_janitor_needfix(
        root,
        result,
        title=_JANITOR_TITLE.format(step=name, signal="delete_failed"),
        description=_JANITOR_DELETE_FAILED.format(step=name),
        evidence=evidence,
    )


def _janitor_step(
    root: Path, name: str, fn: Callable[[], Any], result: dict[str, Any]
) -> bool:
    """Run one step; a failure is recorded and filed, never propagated.

    Returns whether the step completed without raising.
    """
    try:
        result[name] = fn()
    except AdvisoryLockTimeout as exc:
        # ponytail: a lock held forever shows only as repeated skips; add a consecutive-skip counter if measured.
        result[name] = {"ok": True, "skipped": "lock_busy", "detail": str(exc)[:300]}
        return False
    except Exception as exc:
        if "manifest_invalid:manifest_missing" in str(exc):
            # Never initialized (a plain checkout, NF-2026-03304): nothing of
            # ours to clean, and a NeedFix would dirty its tracked database.
            result[name] = {"ok": True, "skipped": "repository_not_initialized"}
            return False
        error_class = type(exc).__name__
        result[name] = {"ok": False, "error": f"{error_class}: {exc}"[:500]}
        _file_janitor_needfix(
            root,
            result,
            title=_JANITOR_TITLE.format(step=name, signal=error_class),
            description=_JANITOR_STEP_FAILED.format(step=name),
            evidence=result[name],
        )
        return False
    return True


def _file_worktree_failure_needfix(
    root: Path, result: dict[str, Any], *, completed: bool
) -> None:
    """A worktree the GC could not release is kept, so it must be visible.

    A sweep that completed also resolves the NeedFix of each kind it no longer
    reports (the GC omits ``failures`` when there are none). A sweep that raised
    proves nothing, and neither does a report at the GC's cap, which may have
    cut off a kind that is still failing.
    """
    worktrees = result.get("worktrees")
    failures = (
        worktrees.get("failures", []) if completed and isinstance(worktrees, dict) else None
    )
    if not isinstance(failures, list):
        return
    from . import process_launcher  # local import: cycle-safe

    capped = len(failures) >= process_launcher._GC_FAILURE_REPORT_LIMIT
    # A live candidate still holds its workspace: the intended hold, not a failure.
    failures = [
        item
        for item in failures
        if not (
            isinstance(item, Mapping)
            and LIVE_CANDIDATE_RETAINED_MARKER in str(item.get("reason") or "")
        )
    ]
    known = ("rework_seal_failed:", "cleanup_failed:")
    unclassified = [
        dict(item) if isinstance(item, Mapping) else {"value": str(item)[:200]}
        for item in failures
        if not (
            isinstance(item, Mapping) and str(item.get("reason") or "").startswith(known)
        )
    ]
    for kind in ("rework_seal_failed", "cleanup_failed", "unclassified"):
        matching = unclassified if kind == "unclassified" else [
            dict(item)
            for item in failures
            if isinstance(item, Mapping) and str(item.get("reason") or "").startswith(f"{kind}:")
        ]
        title = _JANITOR_TITLE.format(step="worktrees", signal=kind)
        description = _JANITOR_WORKTREES_KEPT.format(kind=kind)
        if matching:
            _file_janitor_needfix(
                root,
                result,
                title=title,
                description=description,
                evidence={"failures": matching[:50]},
            )
        elif not capped:
            _clear_janitor_needfix(
                root,
                result,
                title=title,
                description=description,
                evidence={"kind": kind, "failures_reported": len(failures)},
            )


# Immediate children of these containers are disposable scratch output that
# no other janitor step ever looks at (NF-2026-01449).
_SCRATCH_CONTAINER_RELATIVE_PATHS = (
    Path(".aiworkhub/temp/test"),
    Path(".aiworkhub/temp/validation"),
    CANONICAL_RUNTIME_RELATIVE_PATH / "node-test-scratch",
    CANONICAL_RUNTIME_RELATIVE_PATH / "worktrees" / "awh-helper",  # NF-2026-01576
)
# One-off dirs directly under .aiworkhub/runtime that are disposable as a
# whole, matched by name.  Deliberately excludes ``tmp*``: a long-lived
# process may still own an mkdtemp dir there.
_SCRATCH_RUNTIME_NAME_PATTERNS = (
    "breakglass-*",
    "nf[0-9]*-*",
    "release[0-9]*-build*",
    "snapshot-diag-*",
    "manager-verification",
    "hostval",
)
_SCRATCH_MAX_AGE_SECONDS = 48 * 60 * 60
# NF-2026-02029: a provably dead manager seat's .scratch/<session_id> grace.
# NF-2026-02089: 72h (covers a next-day session), overridable from the repo
# policy's ``retention.scratch_dead_seat_grace_hours``.
_SCRATCH_DEAD_SEAT_GRACE_SECONDS = 72 * 3600
# Re-creatable build output inside an opencode-compat-* workspace
# (``bun install --frozen-lockfile``; NF-2026-01614) and its build artifacts.
_COMPAT_RUNTIME_NAME_PATTERN = "opencode-compat-*"
_COMPAT_ARTIFACT_NAME_PATTERN = "artifact-*"
_COMPAT_CACHE_RELATIVE_PATHS = (
    Path("tools") / "bun-cache",
    Path("source") / "node_modules",
)


def _registered_executable_relatives(runtime_dir: Path) -> list[str] | None:
    """Every registered ``executable_relative``, or None when that is unknowable.

    The live registration must exist and register something; each
    ``executable_registration*.backup.json`` must parse.  Anything else is
    None so the caller removes no artifact (fail closed).
    """
    from .runtime_executable_registry import REGISTRY_FILENAME

    try:
        backups = sorted(runtime_dir.glob(f"{Path(REGISTRY_FILENAME).stem}*.backup.json"))
    except OSError:
        return None
    relatives: list[str] = []
    for index, path in enumerate([runtime_dir / REGISTRY_FILENAME, *backups]):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            entries = [
                entry["executable_relative"] for entry in document["registrations"].values()
            ]
        except (OSError, UnicodeError, ValueError, KeyError, TypeError, AttributeError):
            return None
        if not all(isinstance(entry, str) and entry for entry in entries):
            return None
        if index == 0 and not entries:
            return None
        relatives.extend(entries)
    return relatives


def _artifact_holds_registered_executable(
    artifact: Path, bases: list[Path], relatives: list[str]
) -> bool:
    prefix = os.path.normcase(os.path.abspath(artifact))
    for base in bases:
        for relative in relatives:
            target = os.path.normcase(os.path.abspath(os.path.join(base, relative)))
            if target == prefix or target.startswith(prefix + os.sep):
                return True
    return False


def _compat_workspace_candidates(
    runtime_dir: Path, expected_runtime_dir: Path
) -> list[tuple[Path, Path]]:
    """Aged-eligible removal candidates inside direct ``opencode-compat-*`` children.

    Yields ``tools/bun-cache``, ``source/node_modules`` and unregistered
    ``artifact-*`` dirs; the compat dir itself, its manifest and the rest of
    ``source/`` are never candidates.  Age, link and owner checks stay with the
    caller's shared selection.
    """
    import fnmatch

    candidates: list[tuple[Path, Path]] = []
    relatives: list[str] | None = None
    relatives_loaded = False
    try:
        compat_dirs = list(runtime_dir.iterdir())
    except OSError:
        return candidates
    for compat in compat_dirs:
        if not fnmatch.fnmatch(compat.name, _COMPAT_RUNTIME_NAME_PATTERN):
            continue
        try:
            if compat.is_symlink() or compat.is_junction() or not compat.is_dir():
                continue
            resolved_compat = compat.resolve(strict=False)
            if resolved_compat.parent != expected_runtime_dir:
                continue
            for relative in _COMPAT_CACHE_RELATIVE_PATHS:
                if (compat / relative).is_dir():
                    candidates.append(
                        (compat / relative, resolved_compat / relative.parent)
                    )
            artifacts = [
                child
                for child in compat.iterdir()
                if fnmatch.fnmatch(child.name, _COMPAT_ARTIFACT_NAME_PATTERN)
                and child.is_dir()
            ]
        except OSError:
            continue
        if artifacts and not relatives_loaded:
            relatives = _registered_executable_relatives(runtime_dir)
            relatives_loaded = True
        if relatives is None:
            continue
        bases = [runtime_dir.parent.parent, runtime_dir, compat]
        candidates.extend(
            (artifact, resolved_compat)
            for artifact in artifacts
            if not _artifact_holds_registered_executable(artifact, bases, relatives)
        )
    return candidates


# NF-2026-02089: what still points at a dead seat's scratch keeps it alive.
_SCRATCH_REPORT_LIMIT = 50
_SCRATCH_REFERENCE_FILE_MAX_BYTES = 4 * 1024 * 1024
_SCRATCH_REFERENCE_MAX_FILES = 2000
_SCRATCH_REFERENCE_MAX_TABLES = 64
_SCRATCH_GRACE_POLICY_KEY = "scratch_dead_seat_grace_hours"
_SCRATCH_GRACE_MAX_HOURS = 24 * 365
# Session Manager records a handoff or checkpoint as one ``documents`` row of
# its transcript store; the manager loop keeps its own handoff files and
# ``mls-*.json`` session records under ``.aiworkhub/runtime/manager_loop``.
_SCRATCH_REFERENCE_DOCUMENT_KINDS = ("handoff", "checkpoint")
_SCRATCH_SESSION_RECORD_GLOB = "mls-*.json"


def _scratch_dead_seat_grace_seconds(root: Path) -> float:
    """The dead-seat grace: 72h unless ``retention.scratch_dead_seat_grace_hours`` says otherwise.

    Read straight from the policy file because ``repo_policy.validate_policy``
    rebuilds ``retention`` from known keys only.  A missing, unreadable or
    out-of-range value yields the default, never a shorter grace.
    """
    try:
        path = repo_policy.policy_path(root)
        if path.is_symlink() or path.stat().st_size > repo_policy.MAX_POLICY_BYTES:
            return float(_SCRATCH_DEAD_SEAT_GRACE_SECONDS)
        hours = json.loads(path.read_text(encoding="utf-8"))["retention"][
            _SCRATCH_GRACE_POLICY_KEY
        ]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return float(_SCRATCH_DEAD_SEAT_GRACE_SECONDS)
    if isinstance(hours, bool) or not isinstance(hours, int):
        return float(_SCRATCH_DEAD_SEAT_GRACE_SECONDS)
    if not 1 <= hours <= _SCRATCH_GRACE_MAX_HOURS:
        return float(_SCRATCH_DEAD_SEAT_GRACE_SECONDS)
    return float(hours * 3600)


def _scratch_seat_ids(candidate: Path, manifest: Mapping[str, Any]) -> list[str]:
    """The ids a record may use for this seat: its stamped session id, then its dir name."""
    ids: list[str] = []
    stamped = manifest.get("session_id")
    for value in (stamped if isinstance(stamped, str) else "", candidate.name):
        if value and value not in ids:
            ids.append(value)
    return ids


def _quote_sql_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _scratch_database_references(db_path: Path, label: str, needles: list[str]) -> list[str]:
    """``label:table`` for every table of one SQLite store holding any needle in any column."""
    ro_uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(ro_uri, uri=True, timeout=5.0)
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout=5000")
        tables = [
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' "
                "AND COALESCE(sql, '') NOT LIKE 'CREATE VIRTUAL%' ORDER BY name LIMIT ?",
                (_SCRATCH_REFERENCE_MAX_TABLES + 1,),
            )
        ]
        if len(tables) > _SCRATCH_REFERENCE_MAX_TABLES:
            raise sqlite3.DatabaseError("too_many_tables")
        hits: list[str] = []
        for table in tables:
            quoted_table = _quote_sql_identifier(table)
            columns = [
                str(row[1]) for row in conn.execute(f"PRAGMA table_info({quoted_table})")
            ]
            if not columns:
                continue
            predicate = " OR ".join(
                f"instr(CAST({_quote_sql_identifier(column)} AS TEXT), ?) > 0"
                for column in columns
            )
            for needle in needles:
                row = conn.execute(
                    f"SELECT 1 FROM {quoted_table} WHERE {predicate} LIMIT 1",
                    (needle,) * len(columns),
                ).fetchone()
                if row is not None:
                    hits.append(f"{label}:{table}")
                    break
        return hits
    finally:
        conn.close()


def _scratch_session_document_references(
    db_path: Path, label: str, needles: list[str]
) -> list[str]:
    """``label:documents`` when a handoff/checkpoint document names a needle.

    Session Manager writes every ``handoff`` and ``checkpoint`` as one
    ``documents`` row (``kind``, ``content``); no other table or kind of the
    store is evidence of where a seat's tools live.  A store without a
    ``documents`` table holds no such record (no reference); a ``documents``
    table that lacks ``kind``/``content`` cannot be judged and fails closed.
    """
    from . import sqlite_readonly  # local import: cycle-safe

    conn = sqlite_readonly.connect_readonly(db_path, timeout=5.0)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        columns = {str(row[1]) for row in conn.execute('PRAGMA table_info("documents")')}
        if not columns:
            return []
        if not {"kind", "content"} <= columns:
            raise sqlite3.DatabaseError("documents_schema_unsupported")
        kinds = _SCRATCH_REFERENCE_DOCUMENT_KINDS
        kind_marks = ",".join("?" for _ in kinds)
        for needle in needles:
            row = conn.execute(
                f"SELECT 1 FROM documents WHERE kind IN ({kind_marks}) "
                "AND instr(CAST(content AS TEXT), ?) > 0 LIMIT 1",
                (*kinds, needle),
            ).fetchone()
            if row is not None:
                return [f"{label}:documents"]
        return []
    finally:
        conn.close()


def _scratch_file_references(directory: Path, label: str, needles: list[str]) -> list[str]:
    """``label:<file>`` for every handoff file naming a needle (fail closed)."""
    entries = sorted(directory.iterdir())
    if len(entries) > _SCRATCH_REFERENCE_MAX_FILES:
        raise OSError("too_many_files")
    hits: list[str] = []
    for entry in entries:
        if entry.is_symlink() or not entry.is_file():
            continue
        if entry.stat().st_size > _SCRATCH_REFERENCE_FILE_MAX_BYTES:
            raise OSError("file_too_large")
        text = entry.read_bytes().decode("utf-8", errors="replace")
        if any(needle in text or needle in entry.name for needle in needles):
            hits.append(f"{label}:{entry.name}")
    return hits


def _scratch_session_record_references(
    directory: Path, label: str, needles: list[str]
) -> list[str]:
    """``label:<file>`` for every NOT-closed ``mls-*.json`` record naming a needle.

    A closed session's record persists for history; it is not a live handoff,
    so it does not keep a seat's scratch.  A record that cannot be parsed
    raises ``ValueError`` and the caller keeps the seat (fail closed).
    """
    entries = sorted(directory.glob(_SCRATCH_SESSION_RECORD_GLOB))
    if len(entries) > _SCRATCH_REFERENCE_MAX_FILES:
        raise OSError("too_many_files")
    hits: list[str] = []
    for entry in entries:
        if entry.is_symlink() or not entry.is_file():
            continue
        if entry.stat().st_size > _SCRATCH_REFERENCE_FILE_MAX_BYTES:
            raise OSError("file_too_large")
        text = entry.read_bytes().decode("utf-8", errors="replace")
        record = json.loads(text)
        if not isinstance(record, dict):
            raise ValueError("session_record_not_an_object")
        if record.get("status") == "closed":
            continue
        if any(needle in text or needle in entry.name for needle in needles):
            hits.append(f"{label}:{entry.name}")
    return hits


# (label, directory under manager_loop, scanner).  Handoff files always count;
# a session record counts only while its status is not "closed".
_SCRATCH_REFERENCE_FILE_DIRS = (
    ("handoff", "handoffs", _scratch_file_references),
    ("session_record", "sessions", _scratch_session_record_references),
)
# (label, path under .aiworkhub, scanner).  Session Manager's store is read
# only for handoff/checkpoint documents; memory and KB are scanned whole.
_SCRATCH_REFERENCE_DATABASES = (
    ("session", Path("sessions") / "sessions.sqlite", _scratch_session_document_references),
    (
        "transcript",
        Path("sessions") / "transcript_graph.sqlite",
        _scratch_session_document_references,
    ),
    ("memory", Path("memory") / "memory.sqlite", _scratch_database_references),
    ("kb", Path("kb") / "knowledge.sqlite", _scratch_database_references),
)


def _scratch_seat_references(root: Path, seat_ids: list[str]) -> list[str]:
    """What still names this seat's session id or scratch path; empty means unreferenced.

    Reads the manager loop's handoff files and its not-closed session records,
    the Session Manager's handoff/checkpoint documents, and the AI Memory and
    KB stores.  A store that exists but cannot be read completely contributes a
    ``reference_scan_unavailable`` entry, so the seat is kept rather than
    judged unreferenced on partial evidence.
    """
    needles = [seat_id for seat_id in seat_ids if seat_id]
    if not needles:
        return ["reference_scan_unavailable:no_session_id"]
    found: list[str] = []
    loop_dir = root / CANONICAL_RUNTIME_RELATIVE_PATH / "manager_loop"
    for label, dirname, scan_directory in _SCRATCH_REFERENCE_FILE_DIRS:
        directory = loop_dir / dirname
        try:
            if not directory.is_dir():
                continue
            found.extend(scan_directory(directory, label, needles))
        except (OSError, ValueError, RecursionError):  # deeply nested JSON
            found.append(f"reference_scan_unavailable:{label}")
    hub_dir = root / ".aiworkhub"
    for label, relative, scan_database in _SCRATCH_REFERENCE_DATABASES:
        db_path = hub_dir / relative
        try:
            if not db_path.is_file():
                continue
            found.extend(scan_database(db_path, label, needles))
        except (sqlite3.Error, OSError, ValueError):
            found.append(f"reference_scan_unavailable:{label}")
    return found


def _janitor_scratch(root: Path, now: float) -> dict[str, Any]:
    """Delete aged disposable scratch output the other six steps never see.

    Three containers are swept child-by-child, and so are the session dirs
    of the repo-local ``.scratch`` root; a fixed set of one-off
    ``runtime/`` dirs is removed whole, matched by name.  A candidate is
    skipped when younger than 48h, a symlink/junction, outside its expected
    parent (``.aiworkhub`` or ``.scratch``) once resolved, or still held by a live
    runtime_temp owner; a ``.scratch/<session_id>`` dir stamped by a manager
    seat whose owner is provably dead is reclaimed once the dead-seat grace
    (72h, ``retention.scratch_dead_seat_grace_hours`` in the repo policy) has
    passed since its last write -- and only while no Session Manager handoff or
    session record, AI Memory row or KB row still names its session id or path
    (NF-2026-02029, NF-2026-02089).  A directory goes through the single shared
    workspace-removal helper and any other entry is unlinked; both repair a
    read-only leftover instead of leaving it behind.  A candidate that fails
    the pre-deletion re-check is kept and not counted as removed.  The result
    lists every removal (``removals``: path, session id, age, reason) and every
    dead seat kept because it is still referenced (``kept_referenced``).  A
    candidate is judged by its whole-tree age (:func:`_scratch_tree_mtime`) only
    once its shallow age says it is old enough; a whole-tree walk that is cut or
    unreadable keeps it and lists it under ``kept_unverified`` (path, reason).
    Compat rebuildable output keeps its shallow age, since it can exceed the bound.
    """
    import fnmatch

    from . import runtime_temp, worker_workspace  # local import: cycle-safe

    aiworkhub_dir = (root / ".aiworkhub").resolve(strict=False)
    candidates: list[tuple[Path, Path]] = []
    for relative in _SCRATCH_CONTAINER_RELATIVE_PATHS:
        container = root / relative
        expected_container = aiworkhub_dir / relative.relative_to(".aiworkhub")
        if container.is_symlink() or container.is_junction() or not container.is_dir():
            continue
        if container.resolve(strict=False) != expected_container:
            continue
        with contextlib.suppress(OSError):
            candidates.extend((entry, expected_container) for entry in container.iterdir())

    # Repo-local seat scratch (NF-2026-01928): each ``.scratch/<session_id>``
    # dir is one candidate; loose files directly under ``.scratch`` are kept.
    scratch_dir = root / SCRATCH_DIR
    expected_scratch_dir = root.resolve(strict=False) / SCRATCH_DIR
    if (
        not scratch_dir.is_symlink()
        and not scratch_dir.is_junction()
        and scratch_dir.is_dir()
        and scratch_dir.resolve(strict=False) == expected_scratch_dir
    ):
        with contextlib.suppress(OSError):
            candidates.extend(
                (entry, expected_scratch_dir)
                for entry in scratch_dir.iterdir()
                if entry.is_dir() and not entry.is_symlink()
            )

    # Compat rebuildable output: judged by its shallow age only (see below).
    compat_paths: set[Path] = set()
    runtime_dir = root / CANONICAL_RUNTIME_RELATIVE_PATH
    expected_runtime_dir = aiworkhub_dir / "runtime"
    if (
        not runtime_dir.is_symlink()
        and not runtime_dir.is_junction()
        and runtime_dir.is_dir()
        and runtime_dir.resolve(strict=False) == expected_runtime_dir
    ):
        with contextlib.suppress(OSError):
            for entry in runtime_dir.iterdir():
                if any(
                    fnmatch.fnmatch(entry.name, pattern)
                    for pattern in _SCRATCH_RUNTIME_NAME_PATTERNS
                ):
                    candidates.append((entry, expected_runtime_dir))
        compat = _compat_workspace_candidates(runtime_dir, expected_runtime_dir)
        compat_paths.update(path for path, _parent in compat)
        candidates.extend(compat)

    selected: list[tuple[Path, Path]] = []
    # candidate -> (session_id, age_seconds, reason) for the sweep report.
    removal_info: dict[Path, tuple[str | None, int, str]] = {}
    kept_referenced: list[dict[str, Any]] = []
    kept_unverified: list[dict[str, Any]] = []
    # Compat rebuildable output (``compat_paths``) keeps its shallow age only.
    dead_seat_grace = _scratch_dead_seat_grace_seconds(root)

    def _deep_old_enough(candidate: Path, limit: float) -> bool:
        """Whole-tree age check, run only for a candidate the shallow age judged old.

        An incomplete walk proves nothing, so the candidate is kept and listed under
        ``kept_unverified``; a tree that cannot be stat'ed is kept too.
        """
        if candidate in compat_paths:
            return True
        try:
            tree_mtime, complete = _scratch_tree_mtime(candidate)
        except OSError:
            return False
        if not complete:
            kept_unverified.append({"path": str(candidate), "reason": "tree_walk_incomplete"})
            return False
        return now - tree_mtime > limit
    for candidate, expected_parent in candidates:
        if candidate.is_symlink() or candidate.is_junction():
            continue
        try:
            if candidate.resolve(strict=False).parent != expected_parent:
                continue
        except OSError:
            continue
        try:
            age = now - _janitor_mtime(candidate)
        except OSError:
            # Gone since iterdir (a concurrent sweep or test run removed it).
            continue
        manifest = runtime_temp.read_owner_manifest(candidate)
        if (
            expected_parent == expected_scratch_dir
            and manifest is not None
            and manifest.get("kind") == runtime_temp.SEAT_MANIFEST_KIND
            and runtime_temp.owner_alive(manifest) is False
        ):
            # NF-2026-02029: an ended manager seat's scratch is reclaimed early,
            # NF-2026-02089: but only once nothing durable still points at it.
            if age > dead_seat_grace and _deep_old_enough(candidate, dead_seat_grace):
                seat_ids = _scratch_seat_ids(candidate, manifest)
                references = _scratch_seat_references(root, seat_ids)
                if references:
                    kept_referenced.append(
                        {
                            "path": str(candidate),
                            "session_id": seat_ids[0],
                            "age_seconds": int(age),
                            "references": references[:_SCRATCH_REPORT_LIMIT],
                        }
                    )
                    continue
                selected.append((candidate, expected_parent))
                removal_info[candidate] = (
                    seat_ids[0],
                    int(age),
                    f"dead_seat_unreferenced_past_{int(dead_seat_grace)}s_grace",
                )
            continue
        if age <= _SCRATCH_MAX_AGE_SECONDS:
            continue
        if manifest is not None and runtime_temp.request_alive(root, manifest):
            continue
        if not _deep_old_enough(candidate, _SCRATCH_MAX_AGE_SECONDS):
            continue
        selected.append((candidate, expected_parent))
        # Opencode caches, artifacts and plain scratch dirs are not sessions.
        removal_info[candidate] = (
            None,
            int(age),
            f"aged_past_{_SCRATCH_MAX_AGE_SECONDS}s",
        )

    expected_parent_by_candidate = dict(selected)
    skipped: list[Path] = []

    def _remove_verified_scratch_candidate(candidate: Path) -> None:
        expected_parent = expected_parent_by_candidate[candidate]
        try:
            verified = (
                not candidate.is_symlink()
                and not candidate.is_junction()
                and candidate.resolve(strict=False).parent == expected_parent
            )
        except OSError:
            verified = False
        if not verified:
            skipped.append(candidate)  # list.append is atomic across pool threads
            return
        if candidate.is_dir():
            worker_workspace._rmtree_workspace_owned(candidate)
            return
        try:
            candidate.unlink(missing_ok=True)
        except PermissionError:
            worker_workspace._repair_removal_permissions(str(candidate))
            candidate.unlink(missing_ok=True)

    failures = _janitor_parallel(
        [candidate for candidate, _ in selected], _remove_verified_scratch_candidate
    )
    errors = [error for _path, error in failures]
    not_removed = {str(path) for path, _error in failures} | {str(path) for path in skipped}
    # NF-2026-02089: every removal is reported with what it was and why.
    removals = [
        {
            "path": str(candidate),
            "session_id": removal_info[candidate][0],
            "age_seconds": removal_info[candidate][1],
            "reason": removal_info[candidate][2],
        }
        for candidate, _ in selected
        if str(candidate) not in not_removed
    ][:_SCRATCH_REPORT_LIMIT]
    return {
        "ok": not errors,
        "removed": len(selected) - len(failures) - len(skipped),
        "bytes": 0,
        "errors": errors,
        "removals": removals,
        "kept_referenced": kept_referenced[:_SCRATCH_REPORT_LIMIT],
        "kept_unverified": kept_unverified[:_SCRATCH_REPORT_LIMIT],
    }


# NF-2026-02726: a review-workspace quarantine entry is reclaimed once it is
# older than this (the scratch janitor's existing disposable-output age; no new
# knob) AND its owning card is closed.  Open or unknown cards keep their entry.
_REVIEW_QUARANTINE_MAX_AGE_SECONDS = _SCRATCH_MAX_AGE_SECONDS
_TASK_STATUS_QUERY_CHUNK = 500


def _quarantine_card_statuses(repo_root: Path, task_ids: set[str]) -> dict[str, str] | None:
    """Canonical lifecycle of each named card, or ``None`` when unreadable.

    One read-only, bounded query per chunk of ids; a card absent from the
    result is unknown.  ``None`` (unreadable store) makes the caller keep every
    entry: an unreadable lifecycle is never treated as closed.

    Status is read from ``status`` and ``archived_at`` only, exactly as
    task_store_compaction._protected_lineage calls canonical_status: a
    ``worker_status`` of 'done' must not make a card in review count as finished.
    """
    if not task_ids:
        return {}
    statuses: dict[str, str] = {}
    ids = sorted(task_ids)
    try:
        conn = task_store.connect_readonly(task_store.canonical_db_path(repo_root), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            for start in range(0, len(ids), _TASK_STATUS_QUERY_CHUNK):
                chunk = ids[start : start + _TASK_STATUS_QUERY_CHUNK]
                rows = conn.execute(
                    "SELECT task_id, status, archived_at FROM tasks "
                    f"WHERE task_id IN ({', '.join('?' for _ in chunk)})",
                    chunk,
                )
                for row in rows:
                    statuses[str(row["task_id"])] = task_store.canonical_status(
                        {"status": row["status"], "archived_at": row["archived_at"]}
                    )
        finally:
            conn.close()
    except (task_store.TaskStoreError, sqlite3.Error, OSError):
        return None
    return statuses


def _janitor_review_quarantine(root: Path, now: float) -> dict[str, Any]:
    """Expire aged review-workspace quarantine entries of closed cards.

    ``process_launcher.quarantine_review_workspace`` never unlinks what it
    moves, so this step is the root's only reclaimer (NF-2026-02726).  An entry
    ``<request_id>[.<n>]`` is removed only when it is a real directory directly
    under the root (no symlink/junction, re-checked just before removal), older
    than ``_REVIEW_QUARANTINE_MAX_AGE_SECONDS``, owned by a provable card (see
    ``process_launcher_ext5.quarantined_owner_task_ids``) and that card's
    canonical lifecycle is finished (accepted), archived or superseded.  Before
    each removal one manifest line (request_id, task_id, bytes, removed_at) is
    fsynced to the ledger beside the root; a ledger failure keeps the entry.
    Every kept entry is counted under a named reason in ``skipped``.
    """
    from . import process_launcher_ext5 as review_quarantine  # local import: cycle-safe
    from . import worker_workspace
    from .storage_observability import _tree_size

    result: dict[str, Any] = {
        "ok": True,
        "removed": 0,
        "bytes": 0,
        "errors": [],
        "removals": [],
        "skipped": {},
    }
    quarantine_root = review_quarantine.repo_quarantine_root(root)
    if (
        quarantine_root.is_symlink()
        or quarantine_root.is_junction()
        or not quarantine_root.is_dir()
    ):
        return result
    skipped: dict[str, int] = result["skipped"]
    errors: list[str] = result["errors"]

    def _skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    expected_parent = quarantine_root.resolve(strict=False)

    def _directly_under_root(entry: Path) -> bool:
        try:
            return (
                not entry.is_symlink()
                and not entry.is_junction()
                and entry.is_dir()
                and entry.resolve(strict=False).parent == expected_parent
            )
        except OSError:
            return False

    try:
        entries = sorted(quarantine_root.iterdir())
    except OSError as exc:
        errors.append(f"{quarantine_root.name}: {type(exc).__name__}: {exc}"[:300])
        result["ok"] = False
        return result
    candidates: list[tuple[Path, str, float]] = []
    for entry in entries:
        request_id = review_quarantine.entry_request_id(entry.name)
        if request_id is None or not _directly_under_root(entry):
            _skip("not_quarantine_entry")
            continue
        try:
            age = now - _janitor_mtime(entry)
        except OSError:
            _skip("vanished")
            continue
        if age <= _REVIEW_QUARANTINE_MAX_AGE_SECONDS:
            _skip("younger_than_max_age")
            continue
        candidates.append((entry, request_id, age))
    if not candidates:
        return result

    owners, audit_truncated = review_quarantine.quarantined_owner_task_ids(
        root, [entry.name for entry, _rid, _age in candidates]
    )
    if audit_truncated:
        result["audit_scan_truncated"] = True
    statuses = _quarantine_card_statuses(root, set(owners.values()))
    for entry, request_id, age in candidates:
        task_id = owners.get(entry.name, "")
        if not task_id:
            _skip("card_unknown")
            continue
        if statuses is None:
            _skip("task_store_unreadable")
            continue
        status = statuses.get(task_id)
        if status is None:
            _skip("card_unknown")
            continue
        if status not in _FINISHED_STATUSES:
            _skip("card_open")
            continue
        if not _directly_under_root(entry):
            _skip("not_quarantine_entry")
            continue
        entry_bytes, _files = _tree_size(entry)
        record = {
            "action": "expire",
            "request_id": request_id,
            "task_id": task_id,
            "card_status": status,
            "entry": entry.name,
            "bytes": entry_bytes,
            "age_seconds": int(age),
            "removed_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        }
        try:
            review_quarantine.append_ledger_record(quarantine_root, record)
        except OSError as exc:
            _skip("ledger_write_failed")
            errors.append(f"{entry.name}: ledger {type(exc).__name__}: {exc}"[:300])
            continue
        try:
            worker_workspace._rmtree_workspace_owned(entry)
        except (OSError, WorkspaceError) as exc:
            errors.append(f"{entry.name}: {type(exc).__name__}: {exc}"[:300])
            with contextlib.suppress(OSError):
                review_quarantine.append_ledger_record(
                    quarantine_root, {**record, "action": "expire_failed"}
                )
            continue
        result["removed"] += 1
        result["bytes"] += entry_bytes
        if len(result["removals"]) < _SCRATCH_REPORT_LIMIT:
            result["removals"].append(record)
    result["ok"] = not errors
    return result


# The reviewer's candidate Source Graph overlay. Its single writer is
# ``worker_ai_tools_mcp`` (``candidate_source_graph_<packet_sha256[:16]>.sqlite``
# beside the review packet); this pattern only RECOGNISES that name for reclaim.
_CANDIDATE_OVERLAY_NAME = re.compile(r"candidate_source_graph_[0-9a-f]{16}\.sqlite")
_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
# Bounds on one runtime home's walk and on the per-entry skip report.
_BASE_PIN_SCAN_MAX_ENTRIES = 50_000
_BASE_PIN_SKIP_REPORT_LIMIT = 200


def _record_keep(
    result: dict[str, Any], row: dict[str, Any], key: str, *, prefix: str = "skipped"
) -> None:
    """Count one kept item under ``key``; list ``row`` until the report limit.

    ``prefix`` names the result's ``<prefix>`` list, ``<prefix>_by_reason``
    counts and ``<prefix>_truncated`` flag.
    """
    counts = result[f"{prefix}_by_reason"]
    counts[key] = counts.get(key, 0) + 1
    if len(result[prefix]) < _BASE_PIN_SKIP_REPORT_LIMIT:
        result[prefix].append(row)
    else:
        result[f"{prefix}_truncated"] = True


def _record_pin_skip(result: dict[str, Any], request_id: str, reason: str) -> None:
    """Count one skipped request by reason; list it until the report limit."""
    _record_keep(result, {"request_id": request_id, "reason": reason}, reason)


def _pin_artifact_kind(name: str) -> str:
    """``base_pin`` / ``candidate_overlay`` (sidecars included), else ``""``."""
    from .source_graph_partition import _BASE_PIN_NAME  # local import: cycle-safe

    for suffix in _SQLITE_SIDECAR_SUFFIXES:
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    if _BASE_PIN_NAME.fullmatch(name):
        return "base_pin"
    return "candidate_overlay" if _CANDIDATE_OVERLAY_NAME.fullmatch(name) else ""


def _is_base_pin_artifact(name: str) -> bool:
    """A base pin or candidate overlay, or one of its SQLite sidecars."""
    return bool(_pin_artifact_kind(name))


def _errno_code(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, type(exc).__name__)


def _walk_files_bounded(top: Path, state: dict[str, Any]) -> Iterator[os.DirEntry[str]]:
    """Every regular file under ``top``; links and junctions are never followed.

    Bounded by ``_BASE_PIN_SCAN_MAX_ENTRIES`` entries: a cut sets
    ``state["scan_truncated"]``. An unreadable directory appends
    ``scan_failed:<name>:<errno>`` and an unreadable entry
    ``stat_failed:<name>:<errno>`` to ``state["errors"]``; neither is skipped
    silently. Shared by the pin reclaim and the tree-composition measure.
    """
    seen = 0
    stack = [top]
    while stack:
        directory = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except FileNotFoundError:
            continue
        except OSError as exc:
            state["errors"].append(f"scan_failed:{directory.name}:{_errno_code(exc)}")
            continue
        for entry in entries:
            seen += 1
            if seen > _BASE_PIN_SCAN_MAX_ENTRIES:
                state["scan_truncated"] = True
                return
            try:
                if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except FileNotFoundError:
                continue
            except OSError as exc:
                state["errors"].append(f"stat_failed:{entry.name}:{_errno_code(exc)}")
                continue
            yield entry


def _reclaim_home_base_pins(home: Path) -> dict[str, Any]:
    """Delete every base pin / candidate overlay under one runtime home.

    Never follows a symlink or junction; the walk is bounded by
    ``_BASE_PIN_SCAN_MAX_ENTRIES`` and reports ``scan_truncated`` when cut.
    A file that cannot be deleted (e.g. still open on Windows) is an error
    entry, never a silent skip.
    """
    removed = 0
    reclaimed = 0
    state: dict[str, Any] = {"errors": [], "scan_truncated": False}
    for entry in _walk_files_bounded(home, state):
        if not _is_base_pin_artifact(entry.name):
            continue
        try:
            # os.lstat, not DirEntry.stat: on Windows the latter reports
            # st_nlink 0. A hard-linked pin frees no disk when unlinked.
            pin_stat = os.lstat(entry.path)
            size = int(pin_stat.st_size) if pin_stat.st_nlink <= 1 else 0
            os.unlink(entry.path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            state["errors"].append(f"delete_failed:{entry.name}:{_errno_code(exc)}")
            continue
        removed += 1
        reclaimed += size
    return {
        "removed": removed,
        "bytes": reclaimed,
        "errors": state["errors"],
        "scan_truncated": state["scan_truncated"],
    }


# Why a reviewer tree is ~2x a worker tree (NF-2026-02727), shown beside the
# measured composition of the largest trees.
TREE_COMPOSITION_EXPLANATION = (
    "A worker tree is its checkout plus a runtime home holding one Source Graph "
    "base pin. A reviewer tree adds a candidate_source_graph overlay -- a derived "
    "copy of the canonical graph with the candidate's changes -- and its base pin is "
    "a full copy wherever a hard link is impossible, so it runs about twice the "
    "size. Pins and overlays are recoverable caches: the base_pins janitor step "
    "drops them once nothing reads them, and the orphan_trees step reclaims a "
    "dead tree whole. hardlinked_bytes share storage with another file and free "
    "nothing on their own."
)
_COMPOSITION_KEYS = (
    "checkout_bytes", "base_pin_bytes", "candidate_overlay_bytes",
    "home_other_bytes", "hardlinked_bytes",
)


def tree_composition(request_dir: Path) -> dict[str, Any]:
    """Bytes of one managed tree by kind: checkout, pins, overlays, other home files.

    Read-only, through the same bounded walk and pin recognizer as the pin
    reclaim; a file with more than one link counts as ``hardlinked_bytes``.
    """
    totals = dict.fromkeys(_COMPOSITION_KEYS, 0)
    state: dict[str, Any] = {"errors": [], "scan_truncated": False}
    for part, top in (("checkout", request_dir / "worktree"), ("home", request_dir / "home")):
        for entry in _walk_files_bounded(top, state):
            try:
                info = os.lstat(entry.path)
            except OSError as exc:
                state["errors"].append(f"stat_failed:{entry.name}:{_errno_code(exc)}")
                continue
            if info.st_nlink > 1:
                key = "hardlinked_bytes"
            elif part == "checkout":
                key = "checkout_bytes"
            else:
                key = f"{_pin_artifact_kind(entry.name) or 'home_other'}_bytes"
            totals[key] += int(info.st_size)
    return {
        **totals,
        "errors": state["errors"][:_BASE_PIN_SKIP_REPORT_LIMIT],
        "scan_truncated": state["scan_truncated"],
    }


def _reclaim_terminal_base_pins(
    latest: Mapping[str, Mapping[str, Any]],
    *,
    terminal_states: frozenset[str] | set[str],
    active: set[str],
    protected: Mapping[str, str],
    verified: bool,
    process_dead: Callable[[Mapping[str, Any]], bool],
    reviewers_running: Callable[[str, str], bool],
    home_of: Callable[[str, Mapping[str, Any]], Path | str | None],
) -> dict[str, Any]:
    """Reclaim Source Graph pins/overlays of terminal requests (NF-2026-01931).

    A request's runtime home loses its ``.sg-base-pin.*.sqlite`` and
    ``candidate_source_graph_*.sqlite`` files (with sidecars) only when every
    existing decision agrees nothing reads them any more, checked in order and
    each skip named:

    * ``protection_unverified`` -- :func:`_protected_attempt_ids` could not
      read task lineage, so nothing is reclaimed (fail closed);
    * ``review_ready`` -- the manager candidate overlay and reviewer prewarm
      read it;
    * ``process_alive`` -- the launcher's liveness rule (``active``) or the
      pid/start-tick proof (``process_dead``) does not show it dead;
    * ``process_not_terminal:<state>`` -- not a GC-candidate process state;
    * a :func:`_protected_attempt_ids` reason (``live_worker``,
      ``rework_predecessor_retained``). ``blocked_terminal_candidate_retained``
      does not skip: it keeps a blocked candidate's worktree, and a pin is a
      recoverable cache of the canonical database;
    * ``reviewer_running`` / ``reviewer_state_unknown`` -- a reviewer child
      sealed to this request is still live, or its liveness is unreadable;
    * ``home_of`` refusals (``metadata_invalid``, ``workspace_identity_mismatch``,
      ``unsafe_workspace_shape``...). A home that no longer exists needs no
      reclaim and is only counted as ``home_absent``.
    """
    result: dict[str, Any] = {
        "ok": True,
        "scanned": 0,
        "reclaimed_requests": 0,
        "removed": 0,
        "bytes": 0,
        "home_absent": 0,
        "skipped": [],
        "skipped_by_reason": {},
        "skipped_truncated": False,
        "errors": [],
    }
    if not verified:
        result["refused"] = "protection_unverified"

    skip = partial(_record_pin_skip, result)

    for request_id in sorted(latest):
        event = latest[request_id]
        if not isinstance(event, Mapping):
            continue
        result["scanned"] += 1
        state = str(event.get("state") or "")
        if not verified:
            skip(request_id, "protection_unverified")
            continue
        if state == "review_ready":
            skip(request_id, "review_ready")
            continue
        if request_id in active:
            skip(request_id, "process_alive")
            continue
        if state not in terminal_states:
            skip(request_id, f"process_not_terminal:{state or 'unknown'}"[:80])
            continue
        protected_reason = protected.get(request_id)
        # A blocked candidate keeps its worktree, not its pin: the pin is a
        # recoverable cache of the canonical database.
        if protected_reason and protected_reason != "blocked_terminal_candidate_retained":
            skip(request_id, protected_reason)
            continue
        try:
            running = reviewers_running(str(event.get("task_id") or ""), request_id)
        except Exception:  # noqa: BLE001 -- unknown liveness is never "not running"
            skip(request_id, "reviewer_state_unknown")
            continue
        if running:
            skip(request_id, "reviewer_running")
            continue
        try:
            dead = bool(process_dead(event))
        except Exception:  # noqa: BLE001 -- an unprovable death keeps the files
            dead = False
        if not dead:
            skip(request_id, "process_alive")
            continue
        try:
            home = home_of(request_id, event)
        except OSError:  # an unreadable home keeps its files; the sweep goes on
            skip(request_id, "home_unreadable")
            continue
        if home is None:
            result["home_absent"] += 1
            continue
        if isinstance(home, str):
            skip(request_id, home)
            continue
        outcome = _reclaim_home_base_pins(home)
        if outcome["removed"]:
            result["reclaimed_requests"] += 1
        result["removed"] += outcome["removed"]
        result["bytes"] += outcome["bytes"]
        if outcome["scan_truncated"]:
            result["errors"].append(f"scan_truncated:{request_id}")
        result["errors"].extend(
            f"{request_id}:{error}" for error in outcome["errors"]
        )
    result["errors"] = result["errors"][:_BASE_PIN_SKIP_REPORT_LIMIT]
    result["ok"] = not result["errors"]
    return result


def _stranded_home_mtime(request_dir: Path, home: Path) -> float:
    """Newest mtime of a request dir, its home and pin runtime dir, and their files.

    Directory mtimes miss writes to existing files (a pin or its -wal/-shm
    sidecar), so the regular files directly inside ``home`` and
    ``home/task_mcp_worker_runtime`` count too: one non-recursive scan each,
    an unreadable entry is ignored, an unreadable directory propagates.
    Both scans together read at most ``_BASE_PIN_SCAN_MAX_ENTRIES`` entries;
    past that an ``OSError`` propagates, because a partial scan can never
    prove the home idle (the caller keeps it as ``home_unreadable``).
    """
    newest = _janitor_mtime(request_dir)
    scanned = 0
    for path in (home, home / "task_mcp_worker_runtime"):
        try:
            newest = max(newest, path.lstat().st_mtime)
            entries = os.scandir(path)
        except FileNotFoundError:
            continue
        with entries:
            for entry in entries:
                scanned += 1
                if scanned > _BASE_PIN_SCAN_MAX_ENTRIES:
                    raise OSError(f"home_scan_truncated:{path}")
                try:
                    if entry.is_file(follow_symlinks=False):
                        newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
                except OSError:
                    continue
    return newest


_GITFILE_READ_LIMIT = 4096


def _owned_by_repo(worktree_gitfile: Path, common_dir: str) -> bool:
    """True when a linked worktree's ``.git`` file points into ``common_dir``.

    Both sides are resolved and ``normcase``d (git prints ``D:/...`` on
    Windows). A ``.git`` file larger than ``_GITFILE_READ_LIMIT`` bytes is
    never read whole and is not proof of ownership.
    """
    if not common_dir:
        return False
    try:
        if worktree_gitfile.is_symlink() or not worktree_gitfile.is_file():
            return False
        with open(worktree_gitfile, "rb") as fh:
            raw = fh.read(_GITFILE_READ_LIMIT + 1)
    except OSError:
        return False
    if len(raw) > _GITFILE_READ_LIMIT:
        return False
    text = raw.decode("utf-8", errors="replace")
    first = text.splitlines()[0].strip() if text.strip() else ""
    if not first.startswith("gitdir:"):
        return False
    target = Path(first[len("gitdir:"):].strip())
    if not target.is_absolute():
        target = worktree_gitfile.parent / target
    try:
        resolved = os.path.normcase(str(target.resolve()))
        owner = os.path.normcase(str(Path(common_dir).resolve()))
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved.startswith(owner.rstrip("\\/") + os.sep)


def _stranded_keep_reason(
    root: Path,
    request_id: str,
    request_dir: Path,
    event: Any,
    ctx: Mapping[str, Any],
    *,
    terminal_states: frozenset[str] | set[str],
    common_dir: list[str],
) -> str:
    """The first keep guard holding a stranded tree, or ``""`` (NF-2026-02725/02727).

    Shared, in this order, by the stranded pin pass and the orphan-tree pass:
    ``unsafe_workspace_shape`` (``assert_gc_safe_workspace_shape``),
    ``process_alive`` (``ctx["active"]``), a protection reason other than
    ``blocked_terminal_candidate_retained`` (``ctx["protected"]``),
    ``review_ready``, ``process_not_terminal:<state>``, ``owner_unverified``
    for a request absent from the log (``common_dir`` caches this repo's git
    dir across one sweep), then ``reviewer_state_unknown`` /
    ``reviewer_running`` (``ctx["reviewers_running"]``).
    """
    from . import process_launcher  # local import: cycle-safe

    try:
        process_launcher.assert_gc_safe_workspace_shape(
            request_id, request_dir / "worktree", request_dir / "home", repo=root
        )
    except (KeyError, TypeError, ValueError, WorkspaceError):
        return "unsafe_workspace_shape"
    state = str(event.get("state") or "") if isinstance(event, Mapping) else ""
    if request_id in ctx["active"]:
        return "process_alive"
    protected_reason = ctx["protected"].get(request_id)
    if protected_reason and protected_reason != _BLOCKED_CANDIDATE_REASON:
        return str(protected_reason)
    if state == "review_ready":
        return "review_ready"
    if state and state not in terminal_states:
        return f"process_not_terminal:{state}"[:80]
    if not isinstance(event, Mapping):
        if not common_dir:
            common_dir.append(worktree_storage._git_common_dir(root))
        if not _owned_by_repo(request_dir / "worktree" / ".git", common_dir[0]):
            return "owner_unverified"
    task_id = str(event.get("task_id") or "") if isinstance(event, Mapping) else ""
    try:
        running = ctx["reviewers_running"](task_id, request_id)
    except Exception:  # noqa: BLE001 -- unknown liveness is never "not running"
        return "reviewer_state_unknown"
    return "reviewer_running" if running else ""


def _reclaim_stranded_base_pins(
    root: Path,
    base: Path,
    *,
    latest: Mapping[str, Mapping[str, Any]],
    terminal_states: frozenset[str] | set[str],
    active: set[str],
    protected: Mapping[str, str],
    verified: bool,
    process_dead: Callable[[Mapping[str, Any]], bool],
    reviewers_running: Callable[[str, str], bool],
    now: float,
) -> dict[str, Any]:
    """Reclaim pins of request homes the process log cannot reach (NF-2026-02725).

    The log-driven pass locates a home only through the request record, so a
    pruned record, a deleted metadata file, an event with no state or an
    unprovable pid strands a ~1 GB pin forever. This pass walks ``base``
    (the managed worktrees root) instead and derives each home from the
    directory layout (``<base>/<request_id>/home``), proven by
    ``assert_gc_safe_workspace_shape``. A pin is a recoverable cache, so it goes
    once nothing can read it; every keep guard of the log pass still applies:
    ``process_alive`` (launcher liveness), a protection reason (except
    ``blocked_terminal_candidate_retained``), ``review_ready``, a known
    non-terminal state, ``reviewer_running``/``reviewer_state_unknown``. A
    request absent from this repository's log must also be owned by it
    (``owner_unverified``). Past those, the pin goes when the pid is proven dead
    on a terminal state, or when the home is unmodified for
    ``JANITOR_MIN_AGE_SECONDS`` (else ``stranded_under_age``).
    """
    result: dict[str, Any] = {
        "ok": True,
        "scanned": 0,
        "reclaimed_requests": 0,
        "removed": 0,
        "bytes": 0,
        "skipped": [],
        "skipped_by_reason": {},
        "skipped_truncated": False,
        "errors": [],
        "scan_truncated": False,
    }
    if not verified:
        result["refused"] = "protection_unverified"
        return result

    skip = partial(_record_pin_skip, result)

    rows, result["scan_truncated"] = _managed_request_dirs(base)
    common_dir: list[str] = []
    for request_id, request_dir, unsafe in rows:
        result["scanned"] += 1
        home = request_dir / "home"
        try:
            if unsafe or home.is_symlink() or bool(
                getattr(home, "is_junction", lambda: False)()
            ):
                skip(request_id, "unsafe_workspace_shape")
                continue
            if not home.is_dir():
                continue
        except OSError:
            skip(request_id, "home_unreadable")
            continue
        event = latest.get(request_id)
        reason = _stranded_keep_reason(
            root, request_id, request_dir, event,
            {"active": active, "protected": protected, "reviewers_running": reviewers_running},
            terminal_states=terminal_states, common_dir=common_dir,
        )
        if reason:
            skip(request_id, reason)
            continue
        state = str(event.get("state") or "") if isinstance(event, Mapping) else ""
        dead = False
        if isinstance(event, Mapping) and state in terminal_states:
            try:
                dead = bool(process_dead(event))
            except Exception:  # noqa: BLE001 -- an unprovable death is not proof
                dead = False
        if not dead:
            try:
                stale = now - _stranded_home_mtime(request_dir, home) >= JANITOR_MIN_AGE_SECONDS
            except OSError:
                skip(request_id, "home_unreadable")
                continue
            if not stale:
                skip(request_id, "stranded_under_age")
                continue
        outcome = _reclaim_home_base_pins(home)
        if outcome["removed"]:
            result["reclaimed_requests"] += 1
        result["removed"] += outcome["removed"]
        result["bytes"] += outcome["bytes"]
        if outcome["scan_truncated"]:
            result["errors"].append(f"scan_truncated:{request_id}")
        result["errors"].extend(f"{request_id}:{error}" for error in outcome["errors"])
    result["errors"] = result["errors"][:_BASE_PIN_SKIP_REPORT_LIMIT]
    result["ok"] = not result["errors"]
    return result


def _janitor_base_pins(
    root: Path, worktree_base: Path | None = None, now: float | None = None
) -> dict[str, Any]:
    """Janitor step: reclaim pins/overlays of terminal, unread requests.

    Every decision is the launcher's or this module's existing one: the GC's
    candidate process states, ``_active_request_ids`` and
    ``_process_proven_dead`` for liveness, ``_live_lens_reviewers`` for
    reviewer children, :func:`_protected_attempt_ids` for card protection and
    ``assert_gc_safe_workspace_shape`` for the home it walks. Given a managed
    worktree root (``worktree_base``, else the running janitor sweep's root,
    :func:`_janitor_sweep_scope`) it also walks that root for stranded homes
    (:func:`_reclaim_stranded_base_pins`, reported under ``stranded``); a
    direct call with no root walks nothing beyond the process log. A missing
    process log still runs the stranded pass when a root is known (the request
    projection is then empty), but never the candidate-overlay sweep below: a
    request with no events counts as finished there.
    """
    from . import process_launcher  # local import: cycle-safe

    manager = process_launcher.ProcessManager(repo=root)
    log_present = manager.process_log_path.exists()
    if not log_present and worktree_base is None and _janitor_sweep_scope()[0] is None:
        return _reclaim_terminal_base_pins(
            {}, terminal_states=frozenset(), active=set(), protected={},
            verified=True, process_dead=lambda _e: False,
            reviewers_running=lambda _t, _r: True, home_of=lambda _r, _e: None,
        )
    ctx = _janitor_liveness(root, manager)
    latest, active = ctx["latest"], ctx["active"]
    protected, verified = ctx["protected"], ctx["verified"]
    process_dead, reviewers_running = ctx["process_dead"], ctx["reviewers_running"]

    def home_of(request_id: str, event: Mapping[str, Any]) -> Path | str | None:
        metadata_raw = event.get("metadata_path")
        # The request record lives apart from the home: its absence proves
        # nothing about the home, so it is a named skip, never home_absent.
        if not metadata_raw:
            return "metadata_missing"
        metadata_path = Path(str(metadata_raw))
        if not metadata_path.is_file():
            return "metadata_missing"
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            workspace_meta = metadata["workspace"]
            repo = Path(str(workspace_meta["repo"]))
            path = Path(str(workspace_meta["path"]))
            home = Path(str(workspace_meta["home"]))
            meta_request_id = str(workspace_meta["request_id"])
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            return "metadata_invalid"
        if meta_request_id != request_id or repo.resolve() != root:
            return "workspace_identity_mismatch"
        if home.is_symlink():
            return "unsafe_workspace_shape"
        if not home.is_dir():
            return None
        try:
            process_launcher.assert_gc_safe_workspace_shape(
                meta_request_id, path, home, repo=repo
            )
        except (KeyError, TypeError, ValueError, WorkspaceError):
            return "unsafe_workspace_shape"
        return home

    result = _reclaim_terminal_base_pins(
        latest,
        terminal_states=process_launcher.GC_CANDIDATE_PROCESS_STATES,
        active=active,
        protected=protected,
        verified=verified,
        process_dead=process_dead,
        reviewers_running=reviewers_running,
        home_of=home_of,
    )
    scope_base, scope_now = _janitor_sweep_scope()
    if worktree_base is None:
        worktree_base = scope_base
    if now is None:
        now = scope_now
    if worktree_base is not None:
        stranded = _reclaim_stranded_base_pins(
            root,
            Path(worktree_base),
            latest=latest,
            terminal_states=process_launcher.GC_CANDIDATE_PROCESS_STATES,
            active=active,
            protected=protected,
            verified=verified,
            process_dead=process_dead,
            reviewers_running=reviewers_running,
            now=time.time() if now is None else float(now),
        )
        result["stranded"] = stranded
        for key in ("reclaimed_requests", "removed", "bytes"):
            result[key] = int(result.get(key) or 0) + int(stranded[key])
        if stranded["errors"]:
            errors = list(result.get("errors") or []) + list(stranded["errors"])
            result["errors"] = errors[:_BASE_PIN_SKIP_REPORT_LIMIT]
            result["ok"] = False
    # Only past the process-log check: a request with no events counts as
    # finished, so sweeping without a log would delete every overlay.
    if not log_present:
        return result
    try:
        from . import manager_ai_tools  # local import: cycle-safe

        result["candidate_overlays_removed"] = manager_ai_tools._sweep_candidate_overlays(
            root / manager_ai_tools._CANDIDATE_OVERLAY_DIR, "", manager=manager
        )
    except Exception as exc:  # noqa: BLE001 -- the pin result must survive
        result["candidate_overlays_removed"] = 0
        result["candidate_overlay_sweep_error"] = type(exc).__name__
    return result


def _janitor_liveness(
    root: Path, manager: Any, *, lineage: tuple[Any, ...] | None = None
) -> dict[str, Any]:
    """The liveness and card inputs every pin/tree janitor decision shares.

    One projection read (``latest``), the launcher's liveness rule
    (``active``), one card-lineage read (:func:`_protected_attempt_ids`:
    ``protected``, ``verified``, ``unfinished``), the pid/start-tick death
    proof (``process_dead``) and the sealed-reviewer probe
    (``reviewers_running``). The sealed-attempt index is built on the first
    reviewer question (a sweep with no candidate never reads the ledger); a
    failed build is not cached, so the next request re-asks and fails closed.
    """
    from . import process_launcher  # local import: cycle-safe

    latest = manager._latest_by_request()
    active = manager._active_request_ids(latest)
    # ``lineage``: a scan the read-only storage report already took
    # (NF-2026-03131). The delete paths never pass one: a stale protection
    # list must never authorise a deletion.
    protected, verified, _pinned, _terminal, unfinished = (
        _janitor_protected_attempt_ids(root) if lineage is None else _copy_lineage(lineage)
    )

    def process_dead(event: Mapping[str, Any]) -> bool:
        return bool(process_launcher._process_proven_dead(
            int(event.get("pid") or 0), event.get("pid_start_ticks")
        ))

    reviewer_index: list[Any] = []

    def reviewers_running(task_id: str, request_id: str) -> bool:
        if not reviewer_index:
            reviewer_index.append(process_launcher._sealed_attempts_index(
                latest, manager.process_log_path
            ))
        return bool(manager._live_lens_reviewers(
            latest, task_id, request_id, index=reviewer_index[0]
        ))

    return {
        "latest": latest,
        "active": active,
        "protected": protected,
        "verified": verified,
        "unfinished": unfinished,
        "process_dead": process_dead,
        "reviewers_running": reviewers_running,
    }


# The protection reason of a blocked card's failed candidate (see
# :func:`_protected_attempt_ids`). It keeps a tree only until its rework is
# carried by a sealed delta (NF-2026-02727); a pin is never kept for it.
_BLOCKED_CANDIDATE_REASON = "blocked_terminal_candidate_retained"
# Owned by ``rework_delta_artifact.has_verified_rework_delta``; restated only to
# rebuild a descriptor from a sealed artifact's header, and asserted by
# tests/test_storage_orphan_trees_nf02727.py through that verifier.
_REWORK_DELTA_DESCRIPTOR_SCHEMA = "aiworkhub.rework_delta_descriptor.v1"
# A sealed artifact is ``json.dumps(..., indent=2)`` with its identity keys
# before ``files``, so they sit in the first few hundred bytes.
_REWORK_DELTA_HEADER_BYTES = 4096
_REWORK_DELTA_HEADER_FIELD = re.compile(
    rb'^  "(task_id|request_id|claim_epoch)": ("(?:[^"\\]|\\.)*"|\d+),?\r?$', re.M
)
_REWORK_DELTA_ROWS_PER_REQUEST = 8


def _sealed_rework_delta_index(root: Path) -> tuple[dict[str, list[dict[str, Any]]], str]:
    """Referenced sealed rework deltas by request id, read from artifact headers.

    One pass over ``<runtime>/rework_deltas`` bounded by
    ``_BASE_PIN_SCAN_MAX_ENTRIES`` entries. Only ``<sha256>.json`` artifacts a
    still-undecided task references are indexed, so the delta prune
    (:func:`_prune_decided_rework_deltas`) cannot remove one this index
    trusts. The second value names why the index is incomplete
    (``rework_delta_index_truncated`` / ``rework_delta_index_unreadable``);
    an incomplete index proves no delta.
    """
    index: dict[str, list[dict[str, Any]]] = {}
    directory = configured_runtime_root(root) / "rework_deltas"
    try:
        iterator = os.scandir(directory)
    except FileNotFoundError:
        return index, ""
    except OSError:
        return index, "rework_delta_index_unreadable"
    with iterator:
        try:
            referenced = task_store.referenced_rework_delta_digests(root)
        except Exception:  # noqa: BLE001 -- unreadable references prove nothing
            return index, "rework_delta_index_unreadable"
        seen = 0
        for entry in iterator:
            seen += 1
            if seen > _BASE_PIN_SCAN_MAX_ENTRIES:
                return {}, "rework_delta_index_truncated"
            digest = entry.name[: -len(".json")]
            if not entry.name.endswith(".json") or digest not in referenced:
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                with open(entry.path, "rb") as handle:
                    head = handle.read(_REWORK_DELTA_HEADER_BYTES)
            except OSError:
                continue
            fields: dict[str, Any] = {}
            try:
                for match in _REWORK_DELTA_HEADER_FIELD.finditer(head):
                    fields.setdefault(match.group(1).decode("ascii"), json.loads(match.group(2)))
            except ValueError:
                continue
            request_id = fields.get("request_id")
            if not isinstance(request_id, str):
                continue
            rows = index.setdefault(request_id, [])
            if len(rows) < _REWORK_DELTA_ROWS_PER_REQUEST:
                rows.append({**fields, "path": entry.path, "digest": digest})
    return index, ""


def _sealed_delta_keep_reason(
    root: Path, index: tuple[dict[str, list[dict[str, Any]]], str], request_id: str
) -> str:
    """``""`` when a referenced delta sealed for ``request_id`` verifies, else why not.

    Verification is the owner's (``has_verified_rework_delta``): the artifact's
    digest, identity, location and every sidecar blob are re-proved.
    """
    rows, incomplete = index
    if incomplete:
        return incomplete
    authority = str(root.resolve(strict=False))
    for row in rows.get(request_id, []):
        identity = {
            "task_id": row.get("task_id"),
            "request_id": request_id,
            "claim_epoch": row.get("claim_epoch"),
        }
        predecessor = {
            **identity,
            "rework_delta": {
                "schema_id": _REWORK_DELTA_DESCRIPTOR_SCHEMA,
                "sealed": True,
                "authority_repo": authority,
                **identity,
                "artifact_path": row["path"],
                "artifact_sha256": row["digest"],
            },
            "delta_artifact": {"path": row["path"], "digest": row["digest"]},
        }
        if has_verified_rework_delta(predecessor, authority_repo=root):
            return ""
    return "blocked_without_sealed_delta"


def _request_record_present(event: Mapping[str, Any]) -> bool:
    """True while the request's metadata file exists (unreadable is not absent).

    Absent exactly when the workspace GC would call it ``metadata_missing``
    (no path, or nothing / no regular file there).
    """
    raw = event.get("metadata_path")
    if not raw:
        return False
    try:
        info = os.lstat(str(raw))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return stat.S_ISREG(info.st_mode)


# NF-2026-03278: a reviewer attempt shares its target's ``task_id`` but is not a
# worker attempt of the card, so it never orders (or supersedes) one.
_REVIEWER_ATTEMPT_FIELD = "quality_review_attempt"


def _attempt_stamp(event: Mapping[str, Any]) -> str:
    """The ledger ``timestamp`` that orders worker attempts, or ``""`` when absent."""
    stamp = event.get("timestamp")
    return stamp if isinstance(stamp, str) else ""


def _newest_worker_attempts(
    latest: Mapping[str, Any], open_cards: Any
) -> dict[str, tuple[str, str] | None]:
    """Newest ``(timestamp, request_id)`` worker attempt of each open card.

    A card with any worker attempt that carries no timestamp maps to ``None``:
    the order is unprovable, so no attempt of that card is called superseded.
    """
    newest: dict[str, tuple[str, str] | None] = {}
    unordered: set[str] = set()
    for request_id, event in latest.items():
        if not isinstance(event, Mapping) or event.get(_REVIEWER_ATTEMPT_FIELD):
            continue
        task_id = str(event.get("task_id") or "")
        if task_id not in open_cards:
            continue
        stamp = _attempt_stamp(event)
        if not stamp:
            unordered.add(task_id)
            continue
        key = (stamp, str(request_id))
        current = newest.get(task_id)
        if current is None or key > current:
            newest[task_id] = key
    for task_id in unordered:
        newest[task_id] = None
    return newest


def _superseded_attempt(
    request_id: str, event: Mapping[str, Any], newest: Mapping[str, tuple[str, str] | None]
) -> bool:
    """True when a strictly newer worker attempt of the same open card exists."""
    stamp = _attempt_stamp(event)
    top = newest.get(str(event.get("task_id") or ""))
    if top is None or not stamp or event.get(_REVIEWER_ATTEMPT_FIELD):
        return False
    return (stamp, request_id) < top


def _orphan_tree_rows(
    root: Path, base: Path, ctx: Mapping[str, Any], now: float
) -> tuple[list[dict[str, Any]], bool]:
    """Classify the trees the workspace GC cannot reach whole (NF-2026-02727/03278).

    A tree is in scope when its request has a ledger row whose metadata file
    is gone (``orphan``: the GC finds the home only through that file), when
    its card is blocked on it (``blocked_candidate``), when its request state
    is a post-decision final one (``accepted``: the GC never takes it and the
    one cleanup at accept may have been refused by a hold since gone), when a
    terminal row is not ``workspace_retained`` (``terminal_unretained``: the GC
    skips it), or when a newer worker attempt of the same open card exists
    (``superseded_attempt``). A tree with no ledger row belongs to the
    unattributed step and is not listed here. Each row is
    ``{"id", "kind", "reason", "reclaimable"}``; a kept row's reason is the
    first guard that holds it: the shared stranded guards
    (:func:`_stranded_keep_reason`), then ``blocked_without_sealed_delta`` /
    a delta-index reason, ``unfinished_card_attempt`` (the card is open and
    this is its newest attempt; closed or unknown cards pass), ``home_unreadable``
    and ``under_age`` (``JANITOR_MIN_AGE_SECONDS``; an accepted tree waits for
    no age), then ``live_candidate_retained`` when a card still holds the
    request (:func:`workspace_cleanup_retry.live_candidate_hold`, the same
    answer ``cleanup_workspace`` gives). The second value reports a cut scan.
    """
    from . import process_launcher, workspace_cleanup_retry  # local import: cycle-safe

    rows, truncated = _managed_request_dirs(base)
    terminal_states = (
        frozenset(process_launcher.GC_CANDIDATE_PROCESS_STATES) | _POST_DECISION_FINAL_STATES
    )
    newest = _newest_worker_attempts(ctx["latest"], ctx["unfinished"])
    deltas: list[tuple[dict[str, list[dict[str, Any]]], str]] = []
    trees: list[dict[str, Any]] = []
    for request_id, request_dir, unsafe in rows:
        event = ctx["latest"].get(request_id)
        if not isinstance(event, Mapping):
            continue
        state = str(event.get("state") or "")
        blocked = ctx["protected"].get(request_id) == _BLOCKED_CANDIDATE_REASON
        accepted = state in _POST_DECISION_FINAL_STATES
        record = _request_record_present(event)
        superseded = False
        unretained = False
        if not blocked and record:
            # The GC owns a retained terminal row with its record; anything it
            # skips (accepted, not retained) or never takes (superseded) is ours.
            if state not in terminal_states or event.get("workspace_quarantined"):
                continue
            superseded = _superseded_attempt(request_id, event, newest)
            unretained = not accepted and not event.get("workspace_retained")
            if not (accepted or unretained or superseded):
                continue
        else:
            superseded = not blocked and state in terminal_states and _superseded_attempt(
                request_id, event, newest
            )
        if blocked:
            kind = "blocked_candidate"
        elif accepted:
            kind = "accepted"
        elif superseded:
            kind = "superseded_attempt"
        elif record:
            kind = "terminal_unretained"
        else:
            kind = "orphan"
        if not ctx["verified"]:
            reason = "protection_unverified"
        elif unsafe:
            reason = "unsafe_workspace_shape"
        else:
            reason = _stranded_keep_reason(
                root, request_id, request_dir, event, ctx,
                terminal_states=terminal_states, common_dir=[],
            )
        if not reason and blocked:
            if not deltas:
                deltas.append(_sealed_rework_delta_index(root))
            reason = _sealed_delta_keep_reason(root, deltas[0], request_id)
        elif (
            not reason
            and not accepted
            and not superseded
            and str(event.get("task_id") or "") in ctx["unfinished"]
        ):
            reason = "unfinished_card_attempt"
        if not reason and not accepted:
            try:
                idle = now - _stranded_home_mtime(request_dir, request_dir / "home")
            except OSError:
                idle, reason = 0.0, "home_unreadable"
            if not reason and idle < JANITOR_MIN_AGE_SECONDS:
                reason = "under_age"
        if not reason:
            # Last, and only for a tree about to be planned: the same hold
            # ``cleanup_workspace`` re-asks, so the dry run lists what is removed.
            hold = workspace_cleanup_retry.live_candidate_hold(root, request_id)
            if hold:
                reason = f"live_candidate_retained:{hold}"[:200]
        trees.append({
            "id": request_id,
            "kind": kind,
            "reason": reason or f"{kind}_reclaimable",
            "reclaimable": not reason,
        })
    return trees, truncated


def _orphan_tree_plan(
    root: Path,
    base: Path,
    now: float,
    *,
    classify: Callable[..., tuple[list[dict[str, Any]], bool]] | None = None,
    lineage: tuple[Any, ...] | None = None,
) -> dict[str, Any]:
    """``classify`` (default :func:`_orphan_tree_rows`) with its context, or why it has none.

    ``lineage`` reaches :func:`_janitor_liveness` only from the read-only
    report; the janitor steps that delete never pass it.
    """
    from . import process_launcher  # local import: cycle-safe

    manager = process_launcher.ProcessManager(repo=root)
    if not manager.process_log_path.exists():
        # Without a ledger nothing proves a tree dead; nothing is in scope.
        return {"trees": [], "scan_truncated": False, "refused": "process_log_absent"}
    rows = classify or _orphan_tree_rows
    extra: dict[str, Any] = {} if lineage is None else {"lineage": lineage}
    trees, truncated = rows(root, base, _janitor_liveness(root, manager, **extra), now)
    if truncated:
        # A partial scan never deletes: every reclaimable row is kept, named.
        for row in trees:
            if row["reclaimable"]:
                row.update(reclaimable=False, reason="scan_truncated")
    return {"trees": trees, "scan_truncated": truncated}


def _record_kept_tree(result: dict[str, Any], row: Mapping[str, Any]) -> None:
    """Count one kept tree by reason key; list it until the report limit."""
    _record_keep(
        result,
        {field: row[field] for field in ("id", "kind", "reason")},
        _reason_key(str(row["reason"])),
        prefix="kept",
    )


def _janitor_tree_scope(
    worktree_base: Path | None, now: float | None
) -> tuple[Path | None, float]:
    """The managed root and clock a whole-tree step uses: given, else the sweep's."""
    scope_base, scope_now = _janitor_sweep_scope()
    base = worktree_base if worktree_base is not None else scope_base
    clock = float(now if now is not None else (scope_now if scope_now is not None else time.time()))
    return (Path(base) if base is not None else None), clock


def _tree_step_result() -> dict[str, Any]:
    return {
        "ok": True,
        "scanned": 0,
        "removed": [],
        "removed_count": 0,
        "bytes": 0,
        "kept": [],
        "kept_by_reason": {},
        "kept_truncated": False,
        "scan_truncated": False,
        "errors": [],
    }


def _reclaim_planned_trees(
    root: Path,
    base: Path,
    plan: Mapping[str, Any],
    result: dict[str, Any],
    *,
    still_idle: Callable[[Path, Mapping[str, Any]], bool],
    label: str,
) -> dict[str, Any]:
    """Remove every reclaimable planned tree whole; record each kept one by reason.

    Each tree is removed by ``cleanup_workspace`` (its worktree, exact git
    registration and home) on the janitor pool, after its shape and
    ``still_idle`` are re-proved; a tree no longer idle is the named keep
    ``touched_since_scan``, not a step failure. ``result`` is the receipt:
    removed ids with their bytes, ``removed_count`` and ``bytes``.
    """
    if plan.get("refused"):
        result["refused"] = plan["refused"]
    result["scan_truncated"] = plan["scan_truncated"]
    result["scanned"] = len(plan["trees"])
    targets: list[Path] = []
    for row in plan["trees"]:
        if row["reclaimable"]:
            targets.append(base / row["id"])
        else:
            _record_kept_tree(result, row)
    sizes: dict[Path, int] = {}
    touched: set[Path] = set()
    held: set[Path] = set()
    rows = {base / row["id"]: row for row in plan["trees"]}

    def reclaim(request_dir: Path) -> None:
        from . import process_launcher  # local import: cycle-safe

        worktree, home = request_dir / "worktree", request_dir / "home"
        # Re-proved immediately before the delete: shape, then idleness.
        process_launcher.assert_gc_safe_workspace_shape(
            request_dir.name, worktree, home, repo=root
        )
        if not still_idle(request_dir, rows[request_dir]):
            touched.add(request_dir)  # a benign race: a named keep, not a step failure
            return
        size = worktree_storage.directory_size_bytes(request_dir)
        try:
            residue = cleanup_workspace(root, worktree, home)
        except WorkspaceError as exc:
            if str(exc).startswith(LIVE_CANDIDATE_RETAINED_MARKER):
                # NF-2026-03220: a card took the tree after the plan; cleanup
                # refused before touching anything. A named keep, not a failure.
                held.add(request_dir)
                return
            raise
        if residue:
            raise StorageRetentionError(f"{label}_cleanup_residue:{residue}"[:200])
        with contextlib.suppress(OSError):
            request_dir.rmdir()
        sizes[request_dir] = size

    # No reclaimable tree: nothing to dispatch, so the pool is never entered.
    failures = _janitor_parallel(targets, reclaim) if targets else []
    failed = {path for path, _error in failures} | touched | held
    for path in targets:
        if path in touched:
            _record_kept_tree(result, {**rows[path], "reason": "touched_since_scan"})
        elif path in held:
            _record_kept_tree(result, {**rows[path], "reason": "live_candidate_retained"})
    removed = [path for path in targets if path not in failed]
    result["removed"] = [
        {"id": path.name, "reason": rows[path]["reason"], "bytes": sizes.get(path, 0)}
        for path in removed
    ][:_BASE_PIN_SKIP_REPORT_LIMIT]
    result["removed_count"] = len(removed)
    result["bytes"] = sum(sizes.get(path, 0) for path in removed)
    result["errors"] = [error for _path, error in failures][:_BASE_PIN_SKIP_REPORT_LIMIT]
    result["ok"] = not failures
    if removed:
        _append_audit(root, {
            "schema_id": "aiworkhub.storage_retention_audit.v1",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "action": f"{label}s_reclaimed",
            "removed": [path.name for path in removed][:_BASE_PIN_SKIP_REPORT_LIMIT],
            "bytes": result["bytes"],
        })
    return result


def _janitor_orphan_trees(
    root: Path, worktree_base: Path | None = None, now: float | None = None
) -> dict[str, Any]:
    """Janitor step: reclaim orphan and delta-carried blocked trees whole.

    Classified by :func:`_orphan_tree_plan`, removed by
    :func:`_reclaim_planned_trees` once its idle age is re-proved. Every kept
    tree is listed with its named reason. Given no managed root
    (``worktree_base``, else the running sweep's, :func:`_janitor_sweep_scope`)
    it walks nothing.
    """
    base, clock = _janitor_tree_scope(worktree_base, now)
    result = _tree_step_result()
    if base is None:
        result["refused"] = "managed_root_unscoped"
        return result
    plan = _orphan_tree_plan(root, base, clock)
    return _reclaim_planned_trees(
        root, base, plan, result,
        # An accepted tree waits for no age (NF-2026-03278); its liveness and
        # hold were proved by the plan and are re-asked by ``cleanup_workspace``.
        still_idle=lambda request_dir, row: row.get("kind") == "accepted" or (
            clock - _stranded_home_mtime(request_dir, request_dir / "home")
            >= JANITOR_MIN_AGE_SECONDS
        ),
        label="orphan_tree",
    )


# -- NF-2026-02954: ephemeral validation trees --------------------------------


def _validation_tree_grace_seconds() -> float:
    """Idle age before an ownerless ``nbase_``/``hostbase_`` tree is reclaimed.

    Neither name carries its source attempt and a killed process skips the
    ``finally`` that removes it, so idleness is the only proof left. The grace
    is never shorter than the longest bounded stage that can hold such a tree:
    the host stage's resource wait plus every host command at its timeout, the
    full-tree checkout, and the janitor's own ownerless-artifact floor.
    """
    from . import host_validation_stage as host_stage  # local import: cycle-safe
    from . import worker_workspace  # local import: cycle-safe

    host_stage_bound = (
        host_stage.DEFAULT_RESOURCE_WAIT_SECONDS
        + host_stage.MAX_HOST_COMMANDS * host_stage.DEFAULT_COMMAND_TIMEOUT_SECONDS
        + host_stage.MARKER_WRITE_GRACE_SECONDS
    )
    checkout_bound = float(worker_workspace.WORKTREE_CREATE_TIMEOUT_SECONDS)
    return float(max(JANITOR_MIN_AGE_SECONDS, host_stage_bound, checkout_bound))


def _review_candidate_tree_ids(
    root: Path, latest: Mapping[str, Any]
) -> tuple[set[str], bool]:
    """Tree ids each review_ready request's host-stage ``tree.json`` records.

    The second value is False when any such record is unreadable: that
    candidate tree may be any validation tree, so the caller keeps them all.
    """
    from . import host_validation_stage as host_stage  # local import: cycle-safe

    ids: set[str] = set()
    for request_id, event in latest.items():
        if not isinstance(event, Mapping) or event.get("state") != "review_ready":
            continue
        try:
            state = host_stage._read_json(
                host_stage.stage_dir(root, str(request_id)) / host_stage.TREE_FILE
            )
        except host_stage.HostStageError as exc:
            if str(exc) == "host_stage_request_id_invalid":
                continue  # the stage refuses this id: it can have recorded no tree
            return ids, False
        except OSError:
            return ids, False
        if state is None:
            continue
        if not isinstance(state, Mapping) or state.get("state") == "unreadable":
            return ids, False
        record = state.get("record")
        where = record.get("workspace") if isinstance(record, Mapping) else None
        for path in (state.get("path"), where.get("path") if isinstance(where, Mapping) else None):
            if isinstance(path, str) and path:
                ids.add(Path(path).parent.name)
    return ids, True


def _host_stage_marker_reason(root: Path, request_id: str) -> str:
    """``""`` when no host stage runs for ``request_id``, else why the tree is kept."""
    from . import host_validation_stage as host_stage  # local import: cycle-safe

    try:
        marker = host_stage.stage_dir(root, request_id) / host_stage.RUNNING_FILE
    except host_stage.HostStageError:
        return ""  # the stage refuses this id, so no stage can run for it
    try:
        os.lstat(marker)
    except FileNotFoundError:
        return ""
    except OSError:
        return "host_stage_state_unknown"
    return "host_stage_running"


# Post-decision final process-ledger states (NF-2026-02977). A review decision
# appends a row AFTER the launcher's terminal one, so such a source's latest
# state is outside ``process_launcher.TERMINAL_PROCESS_STATES`` and used to keep
# its union tree forever. Verified against the writers: every accept path of
# ``process_launcher_accept_review`` appends ``"state": "accepted"`` through
# ``ProcessManager._retention_event``; ``core.reject_review`` appends no
# process-ledger row (the attempt keeps its launcher state). Any other state,
# e.g. ``processing``/``claimed``/``dispatching``, still keeps the tree.
_POST_DECISION_FINAL_STATES = frozenset({"accepted"})


def _combined_tree_keep_reason(
    root: Path,
    owners: list[str],
    ctx: Mapping[str, Any],
    terminal_states: frozenset[str] | set[str],
) -> str:
    """Why a union tree whose name binds ``owners`` is kept, or ``""``.

    Released only when every matching source attempt is terminal or in a
    post-decision final state (:data:`_POST_DECISION_FINAL_STATES`), not
    review_ready, not live, and no host stage or reviewer still runs for it;
    a source the ledger does not know keeps the tree (unknown ownership).
    """
    if not owners:
        return "source_unknown"
    for source in owners:
        if source in ctx["active"]:
            return "source_process_alive"
        if ctx["protected"].get(source) == "live_worker":
            return "live_combined_validation"
        event = ctx["latest"].get(source)
        if not isinstance(event, Mapping):
            return "source_unknown"
        state = str(event.get("state") or "")
        if state == "review_ready":
            return "source_review_ready"
        if state not in terminal_states and state not in _POST_DECISION_FINAL_STATES:
            return f"source_not_terminal:{state or 'unknown'}"[:80]
        marker = _host_stage_marker_reason(root, source)
        if marker:
            return marker
        try:
            running = ctx["reviewers_running"](str(event.get("task_id") or ""), source)
        except Exception:  # noqa: BLE001 -- unknown liveness is never "not running"
            return "reviewer_state_unknown"
        if running:
            return "reviewer_running"
    return ""


def _base_tree_keep_reason(
    root: Path,
    request_dir: Path,
    now: float,
    grace: float,
    *,
    shared_root: bool,
    common_dir: list[str],
) -> str:
    """Why an ownerless ``nbase_``/``hostbase_`` tree is kept, or ``""``."""
    if shared_root:
        # A root shared with other repositories: only this repository's trees.
        if not common_dir:
            common_dir.append(worktree_storage._git_common_dir(root))
        if not _owned_by_repo(request_dir / "worktree" / ".git", common_dir[0]):
            return "owner_unverified"
    try:
        idle = now - _stranded_home_mtime(request_dir, request_dir / "home")
    except OSError:
        return "home_unreadable"
    return "under_grace" if idle < grace else ""


# A union no ledger source vouches for is judged by the ownerless idle grace.
_OWNERLESS_COMBINED_REASONS = frozenset({"source_unparseable", "source_unknown"})


def _combined_sources_by_key(ctx: Mapping[str, Any]) -> dict[tuple[str, str], list[str]]:
    """Every ledger or card-lineage source id under each union-name key it can bind."""
    sources: dict[tuple[str, str], list[str]] = {}
    for source_id in sorted({str(key) for key in (*ctx["latest"], *ctx["protected"])}):
        for key in _combined_source_keys(source_id):
            sources.setdefault(key, []).append(source_id)
    return sources


def _validation_tree_rows(
    root: Path, base: Path, ctx: Mapping[str, Any], now: float
) -> tuple[list[dict[str, Any]], bool]:
    """Classify the validation trees under ``base`` (NF-2026-02954).

    ``union2_``/``union_`` trees are released as soon as their source attempt
    is not live (:func:`_combined_tree_keep_reason`), whatever their age;
    ``nbase_``/``hostbase_`` trees carry no source, so they wait
    :func:`_validation_tree_grace_seconds` of idleness. Either is kept while it
    is the recorded host candidate tree of a review_ready request, and every
    tree is kept when card lineage or such a record is unreadable.
    """
    from . import process_launcher  # local import: cycle-safe

    rows, truncated = _managed_request_dirs(base)
    terminal_states = process_launcher.TERMINAL_PROCESS_STATES
    grace = _validation_tree_grace_seconds()
    shared_root = base == root or root not in base.parents
    review_trees, review_readable = _review_candidate_tree_ids(root, ctx["latest"])
    sources = _combined_sources_by_key(ctx)
    common_dir: list[str] = []
    trees: list[dict[str, Any]] = []
    for tree_id, request_dir, unsafe in rows:
        combined = _is_combined_validation_id(tree_id)
        if not combined and not _BASE_VALIDATION_ID_RE.fullmatch(tree_id):
            continue
        key = _combined_validation_key(tree_id) if combined else None
        owners = list(sources.get(key, [])) if key is not None else []
        ownerless_grace = False
        if not ctx["verified"]:
            reason = "protection_unverified"
        elif unsafe:
            reason = "unsafe_workspace_shape"
        elif not review_readable:
            reason = "review_candidate_unreadable"
        elif tree_id in review_trees:
            reason = "review_candidate_tree"
        elif combined:
            reason = (
                "source_unparseable" if key is None
                else _combined_tree_keep_reason(root, owners, ctx, terminal_states)
            )
            if reason in _OWNERLESS_COMBINED_REASONS:
                # No ledger source can vouch for this union (NF-2026-02955):
                # judge it like an ownerless base tree, by owner and idle grace.
                ownerless_grace = True
                reason = _base_tree_keep_reason(
                    root, request_dir, now, grace, shared_root=shared_root, common_dir=common_dir
                )
        else:
            reason = _base_tree_keep_reason(
                root, request_dir, now, grace, shared_root=shared_root, common_dir=common_dir
            )
        if not reason:
            try:
                process_launcher.assert_gc_safe_workspace_shape(
                    tree_id, request_dir / "worktree", request_dir / "home", repo=root
                )
            except (KeyError, TypeError, ValueError, WorkspaceError):
                reason = "unsafe_workspace_shape"
        trees.append({
            "id": tree_id,
            "kind": "combined_validation" if combined else "base_validation",
            "reason": reason or "validation_tree_reclaimable",
            "reclaimable": not reason,
            "sources": owners,
            "ownerless_grace": ownerless_grace,
        })
    return trees, truncated


def _combined_tree_still_released(
    root: Path, tree_id: str, ctx: Mapping[str, Any] | None, *, ownerless: bool
) -> bool:
    """Whether a planned union is still released on the fresh liveness ``ctx``.

    NF-2026-03034: the plan's keep reasons come from the :func:`_janitor_liveness`
    snapshot taken before the directories were listed, so a source that went
    live since (``finalize_failed`` -> ``finalizing``) could lose the tree it
    just built. Immediately before the delete :func:`_combined_tree_keep_reason`
    is re-run against a fresh snapshot. A union no ledger source vouched for
    (``ownerless``) stays released only while still none does. No snapshot
    (absent ledger) or unverified card lineage keeps the tree.
    """
    from . import process_launcher  # local import: cycle-safe

    if ctx is None or not ctx["verified"]:
        return False
    key = _combined_validation_key(tree_id)
    if key is None:
        return ownerless  # unparseable at plan time too: judged by idle grace alone
    owners = list(_combined_sources_by_key(ctx).get(key, []))
    reason = _combined_tree_keep_reason(
        root, owners, ctx, process_launcher.TERMINAL_PROCESS_STATES
    )
    return not reason or (ownerless and reason in _OWNERLESS_COMBINED_REASONS)


def _janitor_validation_trees(
    root: Path, worktree_base: Path | None = None, now: float | None = None
) -> dict[str, Any]:
    """Janitor step: reclaim validation trees no live owner holds (NF-2026-02954).

    Classified by :func:`_validation_tree_rows` and removed by
    :func:`_reclaim_planned_trees`; immediately before each delete a union
    tree re-proves no host stage runs for its source and, on a fresh liveness
    snapshot, that no source went live since the plan
    (:func:`_combined_tree_still_released`, NF-2026-03034); a base tree
    re-proves its idle grace. The receipt reports ``removed_count`` and
    ``bytes``. Given no managed root it walks nothing.
    """
    from . import process_launcher  # local import: cycle-safe

    base, clock = _janitor_tree_scope(worktree_base, now)
    result = _tree_step_result()
    if base is None:
        result["refused"] = "managed_root_unscoped"
        return result
    plan = _orphan_tree_plan(root, base, clock, classify=_validation_tree_rows)
    grace = _validation_tree_grace_seconds()
    # One manager per sweep (its construction reconciles the ledger); each
    # delete takes its own fresh snapshot, serialized across the janitor pool.
    managers: list[Any] = []
    snapshot_lock = threading.Lock()

    def fresh_liveness() -> dict[str, Any] | None:
        with snapshot_lock:
            if not managers:
                managers.append(process_launcher.ProcessManager(repo=root))
            if not managers[0].process_log_path.exists():
                return None  # without a ledger nothing proves a source idle
            return _janitor_liveness(root, managers[0])

    def still_idle(request_dir: Path, row: Mapping[str, Any]) -> bool:
        if row["kind"] == "base_validation" or row.get("ownerless_grace"):
            try:
                idle = clock - _stranded_home_mtime(request_dir, request_dir / "home")
            except OSError:
                return False  # unreadable idleness is never "idle"
            if idle < grace:
                return False
            if row["kind"] == "base_validation":
                return True
        if any(_host_stage_marker_reason(root, source) for source in row["sources"]):
            return False
        # NF-2026-03034: every other keep reason came from the plan-time
        # snapshot; a source may have gone live since, so re-prove it now.
        return _combined_tree_still_released(
            root, str(row["id"]), fresh_liveness(),
            ownerless=bool(row.get("ownerless_grace")),
        )

    return _reclaim_planned_trees(
        root, base, plan, result, still_idle=still_idle, label="validation_tree"
    )


def _janitor_orphan_and_validation_trees(root: Path) -> dict[str, Any]:
    """The sweep's ``orphan_trees`` step: orphan trees, then validation trees.

    The sweep receipt's step list is a pinned contract, so the NF-2026-02954
    validation-tree receipt (``removed_count``, ``bytes``, kept reasons) is
    nested as ``validation_trees`` inside this step's receipt instead of adding
    a step. Both reclaims always run; a validation-tree failure, including a
    raised one (named ``validation_trees_failed:<ExcClass>``), marks the step
    partial with its errors prefixed ``validation_trees:`` and never discards
    the orphan receipt.
    """
    result = dict(_janitor_orphan_trees(root))
    try:
        trees = _janitor_validation_trees(root)
    except Exception as exc:  # noqa: BLE001 -- keep the orphan receipt, name the cause
        error = f"validation_trees_failed:{type(exc).__name__}"
        trees = {**_tree_step_result(), "ok": False, "error": error, "errors": [error]}
    result["validation_trees"] = trees
    if trees.get("ok") is False:
        result["ok"] = False
        result["errors"] = [
            *list(result.get("errors") or []),
            *(f"validation_trees:{message}" for message in trees.get("errors") or []),
        ][:_BASE_PIN_SKIP_REPORT_LIMIT]
    return result


def orphan_tree_report(
    repo_root: Path | str,
    *,
    base: Path | None = None,
    sizes: Mapping[str, int] | None = None,
    planned_ids: frozenset[str] | set[str] = frozenset(),
    now: float | None = None,
    lineage: tuple[Any, ...] | None = None,
) -> dict[str, Any]:
    """Read-only count, bytes and reasons of the trees :func:`_janitor_orphan_trees` judges.

    The same classifier as the janitor step, so the storage status and the
    stranded-recovery report can never disagree with what the sweep reclaims.
    ``sizes`` (request id -> bytes, e.g. the footprint scan's) avoids
    re-walking a tree already measured; a tree missing from it is measured.
    ``reclaimable_unplanned_bytes`` leaves out trees in ``planned_ids`` (ones
    another reclaim total already counts), over every row, not only listed ones.
    ``lineage`` is a card-lineage scan the caller already took (see
    :func:`plan_worktree_reclaim`); None reads it here.
    """
    root = Path(repo_root).resolve()
    worktree_base = (base or configured_worktree_root(root)).resolve()
    clock = time.time() if now is None else float(now)
    extra: dict[str, Any] = {} if lineage is None else {"lineage": lineage}
    plan = _orphan_tree_plan(root, worktree_base, clock, **extra)
    report: dict[str, Any] = {
        "count": 0,
        "bytes": 0,
        "reclaimable_count": 0,
        "reclaimable_bytes": 0,
        "reclaimable_unplanned_bytes": 0,
        "by_reason": {},
        "trees": [],
        "trees_truncated": False,
        "scan_truncated": plan["scan_truncated"],
    }
    if plan.get("refused"):
        report["refused"] = plan["refused"]
    known = sizes or {}
    for row in plan["trees"]:
        size = known.get(row["id"])
        if size is None:
            size = worktree_storage.directory_size_bytes(worktree_base / row["id"])
        size = int(size or 0)
        report["count"] += 1
        report["bytes"] += size
        if row["reclaimable"]:
            report["reclaimable_count"] += 1
            report["reclaimable_bytes"] += size
            if row["id"] not in planned_ids:
                report["reclaimable_unplanned_bytes"] += size
        key = _reason_key(str(row["reason"]))
        bucket = report["by_reason"].setdefault(key, {"count": 0, "bytes": 0})
        bucket["count"] += 1
        bucket["bytes"] += size
        if len(report["trees"]) < _BASE_PIN_SKIP_REPORT_LIMIT:
            report["trees"].append({**row, "size_bytes": size})
        else:
            report["trees_truncated"] = True
    report["by_reason"] = dict(sorted(report["by_reason"].items()))
    return report


def _orphan_tree_report_or_error(
    root: Path,
    base: Path | None,
    *,
    sizes: Mapping[str, int] | None = None,
    planned_ids: frozenset[str] | set[str] = frozenset(),
    lineage: tuple[Any, ...] | None = None,
) -> dict[str, Any]:
    """:func:`orphan_tree_report` for a status/recovery report, or its named failure.

    A failed classification reports nothing reclaimable (unknown is never
    reclaimable) and names its cause; it never breaks the enclosing report.
    """
    try:
        # ``lineage`` is forwarded only when given: the default call is unchanged.
        extra: dict[str, Any] = {} if lineage is None else {"lineage": lineage}
        return orphan_tree_report(
            root, base=base, sizes=sizes, planned_ids=planned_ids, **extra
        )
    except Exception as exc:  # noqa: BLE001 -- the enclosing report must survive
        return {
            "error": f"orphan_tree_report_failed:{type(exc).__name__}",
            "count": 0,
            "bytes": 0,
            "reclaimable_count": 0,
            "reclaimable_bytes": 0,
            "reclaimable_unplanned_bytes": 0,
        }


def _run_repository_cleanup(
    repo_root: Path | str, *, base: Path | None = None, now: float
) -> dict[str, Any]:
    """One janitor sweep over this repository; ``now`` is not a public input.

    The steps (``task_store`` is the bounded phase A card compaction,
    NF-2026-02106) run in order and each is isolated: a step that raises is
    recorded as ``{"ok": False, "error"}`` and filed as one NeedFix titled
    ``janitor:<step>:<ExcClass>``, and the remaining steps still run. A step
    that ends ok resolves the ``janitor:<step>:*`` NeedFix its earlier failures
    filed; like ``needfix_errors``, ``needfix_resolved`` appears only once it
    has an id. Deletion is direct; the janitor quarantines nothing. While it
    runs, ``_JANITOR_ACTIVE`` stops retention hints raised inside a step from
    scheduling another sweep.
    """
    root = Path(repo_root).resolve()
    worktree_base = (base or configured_worktree_root(root)).resolve()
    result: dict[str, Any] = {"ok": True, "needfix": [], "next_deadline": None}
    steps: tuple[tuple[str, Callable[[], Any]], ...] = (
        ("worktrees", lambda: _janitor_worktrees(root)),
        ("base_pins", lambda: _janitor_base_pins(root)),
        # NF-2026-02727: whole trees whose request record is gone, and blocked
        # candidates whose rework is carried by a sealed delta; then (NF-2026-02954)
        # union2_/union_/nbase_/hostbase_ validation trees no live owner holds,
        # reported as ``orphan_trees["validation_trees"]``. Before
        # ``unattributed``, which leaves validation trees to this step.
        ("orphan_trees", lambda: _janitor_orphan_and_validation_trees(root)),
        ("rework_deltas", lambda: _prune_decided_rework_deltas(root, now)),
        ("logs", lambda: _janitor_logs(root)),
        ("unattributed", lambda: _janitor_unattributed(root, worktree_base, now)),
        ("registrations", lambda: _janitor_registrations(root, worktree_base)),
        ("records", lambda: _janitor_records(root)),
        # After records: cards the records janitor removed are not compacted.
        ("task_store", lambda: _janitor_task_store(root)),
        ("scratch", lambda: _janitor_scratch(root, now)),
        # NF-2026-02726: aged quarantine entries of closed cards, ledgered first.
        ("review_quarantine", lambda: _janitor_review_quarantine(root, now)),
    )
    was_active = getattr(_JANITOR_ACTIVE, "active", False)
    was_sweep = getattr(_JANITOR_ACTIVE, "sweep", None)
    _JANITOR_ACTIVE.active = True
    # The managed root and clock of THIS sweep, read by the worktree and
    # base-pin steps (NF-2026-02725) without widening their stubbable
    # one-argument signatures; cleared in ``finally``.
    _JANITOR_ACTIVE.sweep = (worktree_base, now)
    try:
        for name, step in steps:
            completed = _janitor_step(root, name, step, result)
            outcome = result.get(name)
            partial = isinstance(outcome, dict) and outcome.get("ok") is False
            if name == "worktrees":
                _file_worktree_failure_needfix(root, result, completed=completed)
            elif partial and "error" not in outcome:  # a raised step already filed
                _file_janitor_needfix(
                    root,
                    result,
                    title=_JANITOR_TITLE.format(step=name, signal="delete_failed"),
                    description=_JANITOR_DELETE_FAILED.format(step=name),
                    evidence={"errors": list(outcome.get("errors") or [])[:5]},
                )
            if completed and isinstance(outcome, dict) and not partial:
                _clear_janitor_step_needfix(root, name, result)
    finally:
        _JANITOR_ACTIVE.active = was_active
        _JANITOR_ACTIVE.sweep = was_sweep
    result["ok"] = not any(
        isinstance(result.get(name), dict) and result[name].get("ok") is False
        for name, _step in steps
    )
    unattributed = result.get("unattributed")
    batches = unattributed.get("batches") if isinstance(unattributed, dict) else None
    if isinstance(batches, dict):
        result["next_deadline"] = batches.get("next_deadline")
    return result


def repository_cleanup_status(repo_root: Path | str) -> dict[str, Any]:
    """Return a bounded snapshot of the repository cleanup lane."""
    owner = str(Path(repo_root).resolve())
    with _AUTO_HYGIENE_GUARD:
        last = dict(_AUTO_HYGIENE_LAST.get(owner) or {})
        return {
            "running": owner in _AUTO_HYGIENE_RUNNING,
            "next_deadline": last.get("next_deadline"),
            "last_run": last,
        }


def _schedule_deadline_wakeup(
    root: Path, *, base: Path | None, deadline: str
) -> None:
    owner = str(root)
    try:
        due = datetime.fromisoformat(deadline)
        delay = max(0.01, (due - datetime.now(timezone.utc)).total_seconds())
    except ValueError:
        return
    delay = min(delay, float(_AUTO_HYGIENE_MAX_WAKE_SECONDS))

    def wake() -> None:
        with _AUTO_HYGIENE_GUARD:
            _AUTO_HYGIENE_TIMERS.pop(owner, None)
        schedule_repository_cleanup(root, base=base)

    timer = threading.Timer(delay, wake)
    timer.daemon = True
    with _AUTO_HYGIENE_GUARD:
        previous = _AUTO_HYGIENE_TIMERS.get(owner)
        if previous is not None:
            previous.cancel()
        _AUTO_HYGIENE_TIMERS[owner] = timer
    timer.start()


def schedule_repository_cleanup(repo_root: Path | str, *, base: Path | None = None) -> bool:
    """Coalesce cleanup hints and return immediately; the daemon owns scanning.

    Returns ``False`` without scheduling anything when called from inside a
    janitor step: a retention event the janitor itself raises must never start
    another sweep. A hint that arrives while a sweep is running also returns
    ``False``, but it is recorded, and the running thread sweeps exactly once
    more before it exits, so the hint is never lost.
    """
    if getattr(_JANITOR_ACTIVE, "active", False):
        return False
    root = Path(repo_root).resolve()
    # Resolve environment-derived configuration before the asynchronous handoff.
    # Otherwise a later request/test can change AIWORKHUB_WORKTREE_ROOT while this
    # thread is running and make cleanup inspect a different repository's tree.
    worktree_base = (base or configured_worktree_root(root)).resolve()
    owner = str(root)
    with _AUTO_HYGIENE_GUARD:
        if owner in _AUTO_HYGIENE_RUNNING:
            _AUTO_HYGIENE_RERUN.add(owner)
            return False
        timer = _AUTO_HYGIENE_TIMERS.pop(owner, None)
        if timer is not None:
            timer.cancel()
        _AUTO_HYGIENE_RUNNING.add(owner)

    def sweep() -> None:
        lock_fd_value: int | None = None
        try:
            lock_path = root / ".aiworkhub/runtime/storage/retention.cleanup.sqlite"
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                lock_fd_value = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                lock_fd(lock_fd_value, blocking=False)
            except OSError:
                with _AUTO_HYGIENE_GUARD:
                    _AUTO_HYGIENE_LAST[owner] = {
                        "ok": True,
                        "coalesced": True,
                        "reason": "repository_cleanup_owner_active",
                    }
                return
            else:
                result = run_repository_cleanup(root, base=worktree_base)
                with _AUTO_HYGIENE_GUARD:
                    _AUTO_HYGIENE_LAST[owner] = result
        except BaseException as exc:  # keep daemon failures out of stderr
            with _AUTO_HYGIENE_GUARD:
                _AUTO_HYGIENE_LAST[owner] = {
                    "ok": False, "error": str(exc)[:300]
                }
        finally:
            if lock_fd_value is not None:
                with contextlib.suppress(OSError):
                    unlock_fd(lock_fd_value)
                os.close(lock_fd_value)

    def run() -> None:
        deadline: Any = None
        released = False
        try:
            while True:
                sweep()
                # Checking the rerun flag and leaving the running set happen
                # under one guard, so a hint can never land between them.
                with _AUTO_HYGIENE_GUARD:
                    if owner in _AUTO_HYGIENE_RERUN:
                        _AUTO_HYGIENE_RERUN.discard(owner)
                        continue
                    _AUTO_HYGIENE_RUNNING.discard(owner)
                    released = True
                    deadline = _AUTO_HYGIENE_LAST.get(owner, {}).get("next_deadline")
                    break
        finally:
            if not released:
                # Abnormal exit only: after a normal release a newer sweep
                # may already own the running marker.
                with _AUTO_HYGIENE_GUARD:
                    _AUTO_HYGIENE_RUNNING.discard(owner)
                    _AUTO_HYGIENE_RERUN.discard(owner)
        if isinstance(deadline, str) and deadline:
            _schedule_deadline_wakeup(root, base=worktree_base, deadline=deadline)

    try:
        threading.Thread(target=run, name="aiworkhub-storage-retention", daemon=True).start()
    except BaseException:
        # A thread that never started must not leave the marker behind.
        with _AUTO_HYGIENE_GUARD:
            _AUTO_HYGIENE_RUNNING.discard(owner)
            _AUTO_HYGIENE_RERUN.discard(owner)
        raise
    return True


__all__ = [
    "AUDIT_RELATIVE_PATH",
    "QUARANTINE_DIRNAME",
    "SCHEMA_ID",
    "StorageRetentionError",
    "list_batches",
    "plan_worktree_reclaim",
    "preview",
    "prune_stale_registrations",
    "purge",
    "purge_empty_batches",
    "quarantine",
    "recover_stranded_worktrees",
    "repository_cleanup_status",
    "restore",
    "run_repository_cleanup",
    "schedule_repository_cleanup",
]
