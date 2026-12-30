"""Canonical read-only builders for the AIWorkHub dashboard.

The native VS Code Webview (see ``vscode-extension/extension.js``) talks to
this package over the repository-local Task MCP stdio session via
``dashboard_mcp_app`` -- there is no HTTP listener in this module. This file
owns only the pure, repository-bound snapshot/detail builders that
``dashboard_mcp_app`` (and any other in-process consumer) calls directly.
"""

from __future__ import annotations

import contextvars
import copy
import json
import math
import os
import re
import sqlite3
import time
from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from threading import Lock, local as _thread_local
from typing import Any, Callable, Mapping

from aiworkhub import (
    completion_inbox,
    context_graph,
    core,
    cost_ledger,
    dashboard_kpis,
    deepseek_credentials,
    history_series,
    needfix_ingest,
    needfix_store,
    process_launcher,
    repo_policy,
    source_graph_daemon,
    sqlite_readonly,
    storage_observability,
    task_plan,
    task_store,
    workforce_catalog,
)


DEFAULT_TASK_LIMIT = 500
DEFAULT_PROCESS_LIMIT = 200
DEFAULT_SNAPSHOT_PROCESS_LIMIT = 50
DEFAULT_KPI_HISTORY_PROCESS_LIMIT = 1000
TASK_CARD_SNAPSHOT_LIMIT = DEFAULT_TASK_LIMIT
MAX_PROCESS_LOG_BYTES = 4 * 1024 * 1024
MAX_KPI_HISTORY_LOG_BYTES = 16 * 1024 * 1024
# Informational observability boundary, not an inactivity or policy verdict.
# A worker may legitimately spend this long testing or reasoning between two
# authenticated Source Graph calls, so the dashboard always exposes the
# denominator and the interpretation label alongside the alert count.
SOURCE_GRAPH_LONG_CALL_GAP_SECONDS = 15 * 60
NEEDFIX_SNAPSHOT_LIMIT = 200
ROADMAP_SNAPSHOT_LIMIT = 200
ACTIVE_STATUSES = ("pending", "processing", "review")
# The full canonical-status taxonomy (AITools.taskdb.canonical_status), used
# for exact whole-queue totals -- independent of any bounded row limit.
ALL_CANONICAL_STATUSES = ("pending", "processing", "review", "blocked", "superseded", "finished", "archived")
_CODING_FOUNDATION_KEYS = (
    "development_rules",
    "skills",
    "tool_recipes",
    "semantic_edit_coverage",
)

# Reviewer children are launched by the quality-review machinery to review a
# work card; they are machine lifecycle, not delivered work. ``cost_ledger``
# already treats this topic as the reviewer role
# ("quality_review_topic_is_reviewer_otherwise_worker") and ``dashboard_kpis``
# already excludes it from actionable review_ready; ``work_card_outcomes``
# applies the same rule to the accept/reject series.
WORK_CARD_EXCLUDED_TOPICS = ("quality_review",)
WORK_CARD_OUTCOMES_SCHEMA_ID = "aiworkhub.dashboard.work_card_outcomes.v1"
# Bound the ledger scan so one dashboard refresh can never materialize an
# unbounded decision history.
WORK_CARD_DECISION_EVENT_LIMIT = 200_000

# A card's topic lives in the ``tasks`` row, falling back to the stored card
# JSON -- the same expression ``task_store.list_tasks`` uses.
_TASK_TOPIC_SQL = "COALESCE(NULLIF(t.topic, ''), json_extract(t.card_json, '$.topic'), '')"
# A missing ``tasks`` row means the population cannot be established. It is
# reported as ``unknown_topic``, never folded into the work-card series.
_DECISION_POPULATION_SQL = f"""
    CASE
        WHEN t.task_id IS NULL THEN 'unknown_topic'
        WHEN {_TASK_TOPIC_SQL} = ? THEN 'reviewer_child'
        ELSE 'work_card'
    END
"""
# Only these rows are review decisions. An archived/superseded row counts as a
# rejection solely when its durable reason is a ``reject_review:`` disposition
# -- identical to ``task_store.latest_manager_decisions``.
#
# NF-2026-02065: the newest ``LIMIT ?`` qualifying rows, one index range per
# event value. The former single ``WHERE event IN (...) OR (...)`` predicate let
# the planner, once ``sqlite_stat1`` exists, satisfy ``ORDER BY event_id DESC``
# by walking the whole table in rowid order -- ``SCAN task_events`` -- which was
# 7.89 s of a 17.6 s dashboard snapshot on the ~640 MB canonical store. Each
# branch below is an equality on ``event``, so it is a SEARCH of
# ``idx_task_store_events_event_id (event, event_id DESC)`` that already yields
# event_id order, and the compound is a MERGE (UNION ALL). The four predicates
# are disjoint and together equal the old one, so the selected rows -- and the
# counts -- are unchanged.
_DECISION_EVENTS_CTE_SQL = """
decision_events AS (
    SELECT task_id, event_id, event FROM (
        SELECT task_id, event_id, event FROM task_events
        WHERE event = 'accept_review'
        UNION ALL
        SELECT task_id, event_id, event FROM task_events
        WHERE event = 'reject_review'
        UNION ALL
        SELECT task_id, event_id, event FROM task_events
        WHERE event = 'archived'
          AND json_extract(payload_json, '$.reason') LIKE 'reject_review:%'
        UNION ALL
        SELECT task_id, event_id, event FROM task_events
        WHERE event = 'superseded'
          AND json_extract(payload_json, '$.reason') LIKE 'reject_review:%'
    )
    ORDER BY event_id DESC
    LIMIT ?
)"""
# One vote per DISTINCT card: its most recent qualifying decision.
#
# NF-2026-02140: the population CASE reads t.card_json (through _TASK_TOPIC_SQL).
# Grouping on it directly made SQLite copy every referenced column of each
# decision row, card_json included (avg 72 KB, max 2.9 MB), into the GROUP BY
# sorter. The MATERIALIZED `classified` CTE evaluates the population once per
# row, so the aggregate sorts only (population, event). Measured on the live
# ~647 MB store: 2.05 s -> 0.06 s, identical rows. The event statement below
# (5.14 s -> 0.06 s) uses the same shape.
_WORK_CARD_DECISION_CARD_SQL = f"""
WITH {_DECISION_EVENTS_CTE_SQL},
latest_decision AS (
    SELECT d.task_id, d.event
    FROM decision_events d
    JOIN (
        SELECT task_id, MAX(event_id) AS event_id
        FROM decision_events GROUP BY task_id
    ) newest ON newest.task_id = d.task_id AND newest.event_id = d.event_id
),
classified AS MATERIALIZED (
    SELECT {_DECISION_POPULATION_SQL} AS population, l.event AS event
    FROM latest_decision l
    LEFT JOIN tasks t ON t.task_id = l.task_id
)
SELECT
    population,
    SUM(CASE WHEN event = 'accept_review' THEN 1 ELSE 0 END) AS accepted,
    SUM(CASE WHEN event <> 'accept_review' THEN 1 ELSE 0 END) AS rejected
FROM classified
GROUP BY population
"""
# The same population under the OLD per-event rule, so the payload can state
# its own inflation factor instead of asking a reader to assume one. Grouped
# through the same MATERIALIZED `classified` CTE as the card statement above
# (NF-2026-02140: 5.14 s -> 0.06 s on the live store, identical rows).
_WORK_CARD_DECISION_EVENT_SQL = f"""
WITH {_DECISION_EVENTS_CTE_SQL},
classified AS MATERIALIZED (
    SELECT {_DECISION_POPULATION_SQL} AS population, e.event AS event
    FROM decision_events e
    LEFT JOIN tasks t ON t.task_id = e.task_id
)
SELECT
    population,
    SUM(CASE WHEN event = 'accept_review' THEN 1 ELSE 0 END) AS accepted,
    SUM(CASE WHEN event <> 'accept_review' THEN 1 ELSE 0 END) AS rejected
FROM classified
GROUP BY population
"""
_DIGEST_PREFIX_LEN = 12
_PROJECTION_LIST_LIMIT = 8
_PROJECTION_TEXT_LIMIT = 80
# Repo-relative, forward-slash: the provider reads it and the projection names
# it, so both say the same path from one definition.
_DEVELOPMENT_RULES_MANIFEST_RELPATH = ".aiworkhub/config/development_rules.json"
# NF-2026-01399, extended by NF-2026-01424. An owner-facing per-record window
# needs one row per stored record, which the eight-item panel bound deliberately
# does not give it. These three bound the ``records`` list of EVERY such window
# -- the Skills window and the Tool Recipes window share them rather than each
# naming its own 200 -- and every other projected list keeps
# ``_PROJECTION_LIST_LIMIT``. They are disclosure bounds, not silent caps: over
# ``_SKILL_RECORD_ROW_LIMIT`` the projection sets ``records_truncated`` and
# refuses to publish the page it read as the population.
# The Development Rules window is a third such window: its ``rules`` list is
# bounded by ``_SKILL_RECORD_ROW_LIMIT`` too, not by the panel bound.
_SKILL_RECORD_ROW_LIMIT = 200
_SKILL_ROW_TEXT_LIMIT = 240
_SKILL_ROW_EVIDENCE_LIMIT = 10
_PROJECTION_SCHEMA_IDS = {
    "development_rules": "aiworkhub.dashboard.development_rules.v1",
    "skills": "aiworkhub.dashboard.skills.v1",
    "tool_recipes": "aiworkhub.dashboard.tool_recipes.v1",
    "semantic_edit_coverage": "aiworkhub.dashboard.semantic_edit_coverage.v1",
}
_RICH_PROJECTION_KEYS = frozenset(
    {
        "violations",
        "selections",
        "invocations",
        "outcomes",
        "receipts",
        "items",
        "evidence",
    }
)

_LIST_LINE_RE = re.compile(
    r"^\s*\[(?P<status>[^\]]+)\]\s*"
    r"\[(?P<topic>[^\]]+)\]\s*"
    r"\[(?P<runner>[^\]]+)\]\s*(?P<task_id>\S+)"
    r"(?:\s+model=(?P<model>\S+))?"
    r"(?:\s+outcome=(?P<outcome>\S+))?\s*$"
)
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")
_PORTABLE_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HOST_PATH_IN_TEXT_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z]:[\\/]|/)[^\s\"'`<>]+"
)
_CREDENTIAL_FIELD_REDACTION_MARKER = "<redacted>"
_CREDENTIAL_FIELD_STEMS = (
    "access_key",
    "access_token",
    "api_key",
    "auth_token",
    "authorization",
    "aws_secret_access_key",
    "bearer",
    "bearer_token",
    "client_secret",
    "credential",
    "credentials",
    "id_token",
    "passwd",
    "password",
    "private_key",
    "refresh_token",
    "secret",
    "secret_access_key",
    "secret_key",
    "token",
)
_CREDENTIAL_FIELD_EXACT_NAMES = frozenset(
    {stem for stem in _CREDENTIAL_FIELD_STEMS}
    | {stem.replace("_", "") for stem in _CREDENTIAL_FIELD_STEMS}
)
_CREDENTIAL_FIELD_NAME_SUFFIXES = tuple(
    f"_{stem}" for stem in _CREDENTIAL_FIELD_STEMS
)
_CREDENTIAL_ASSIGNMENT_NAMES = tuple(
    "[_-]?".join(re.escape(part) for part in stem.split("_"))
    for stem in sorted(_CREDENTIAL_FIELD_STEMS, key=len, reverse=True)
)
_CREDENTIAL_FIELD_NAME_SPLIT_RE = re.compile(
    r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])"
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(" + "|".join(_CREDENTIAL_ASSIGNMENT_NAMES) + r")"
    r"\s*([:=])\s*([^\s,;]+)"
)
_BEARER_TOKEN_RE = re.compile(
    r"(?i)\b(authorization)\s*(:)\s*(bearer)\s+([^\s,;\"'`<>]+)"
)


def _normalize_credential_field_name(name: str) -> str:
    split = _CREDENTIAL_FIELD_NAME_SPLIT_RE.sub("_", name.strip())
    return re.sub(r"[\s\-]+", "_", split).lower()


def _is_credential_field_name(name: str) -> bool:
    if not isinstance(name, str):
        return False
    normalized = _normalize_credential_field_name(name)
    if not normalized:
        return False
    compact = normalized.replace("_", "")
    if (
        normalized in _CREDENTIAL_FIELD_EXACT_NAMES
        or compact in _CREDENTIAL_FIELD_EXACT_NAMES
    ):
        return True
    return any(
        normalized.endswith(suffix) for suffix in _CREDENTIAL_FIELD_NAME_SUFFIXES
    )


def _snapshot_read_worker_limit() -> int:
    """Leave two observed cores for the interactive MCP/control plane."""
    return max(1, (os.cpu_count() or 1) - 2)


# One process-wide read pool. A per-snapshot executor created and joined
# ``worker_count`` threads on every refresh (~5,148 thread creations/hour for
# one idle panel, NF-2026-00633); idle pool threads cost nothing.
_SNAPSHOT_READ_POOL: ThreadPoolExecutor | None = None
_SNAPSHOT_READ_POOL_LOCK = Lock()
_SNAPSHOT_READ_THREAD = _thread_local()


def _mark_snapshot_read_thread() -> None:
    _SNAPSHOT_READ_THREAD.in_pool = True


def _snapshot_read_pool() -> ThreadPoolExecutor:
    """Return the shared dashboard read pool, creating it once, thread-safely."""
    global _SNAPSHOT_READ_POOL
    pool = _SNAPSHOT_READ_POOL
    if pool is not None:
        return pool
    with _SNAPSHOT_READ_POOL_LOCK:
        if _SNAPSHOT_READ_POOL is None:
            _SNAPSHOT_READ_POOL = ThreadPoolExecutor(
                max_workers=_snapshot_read_worker_limit(),
                thread_name_prefix="aiworkhub-dashboard-read",
                initializer=_mark_snapshot_read_thread,
            )
        return _SNAPSHOT_READ_POOL


def _parallel_snapshot_reads(
    operations: Mapping[str, tuple[str, Callable[[], Any], Any]],
    errors: list[dict[str, str]],
    timings: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Run independent dashboard reads concurrently with stable error order.

    These operations are read-only and mostly SQLite/filesystem IO, which
    releases the GIL.  On the canonical repository the full read set measured
    6.06 s sequentially and 2.86 s concurrently.  Leave two observed cores for
    the interactive MCP/control plane; a one-core host stays sequential.

    ``timings`` (NF-2026-02965), when given, receives each read's own wall
    time in milliseconds, in declaration order, so the dominant read is
    measurable; the returned values and error order are unchanged.
    """
    if not operations:
        return {}

    worker_count = min(len(operations), _snapshot_read_worker_limit())

    def run_one(
        spec: tuple[str, Callable[[], Any], Any],
    ) -> tuple[Any, list[dict[str, str]], float]:
        source, operation, default = spec
        local_errors: list[dict[str, str]] = []
        started = time.perf_counter()
        value = _safe_read(source, operation, local_errors, default)
        return value, local_errors, (time.perf_counter() - started) * 1000.0

    # A read set started from inside a pool thread runs inline: waiting on the
    # bounded shared pool from one of its own workers could deadlock it.
    if worker_count == 1 or getattr(_SNAPSHOT_READ_THREAD, "in_pool", False):
        completed = {key: run_one(spec) for key, spec in operations.items()}
    else:
        executor = _snapshot_read_pool()
        # Each read runs in a fresh copy of the caller's context so pool
        # threads inherit the active repo_root_scope memo (NF-2026-02775);
        # a Context cannot be entered by two threads, hence one copy per read.
        futures = {
            key: executor.submit(contextvars.copy_context().run, run_one, spec)
            for key, spec in operations.items()
        }
        # Consume in declaration order so the snapshot and its error list
        # remain deterministic regardless of thread completion order.
        completed = {key: futures[key].result() for key in operations}

    results: dict[str, Any] = {}
    for key in operations:
        value, local_errors, elapsed_ms = completed[key]
        results[key] = value
        errors.extend(local_errors)
        if timings is not None:
            timings[key] = round(elapsed_ms, 3)
    return results


SNAPSHOT_META_FIELD = "snapshot_meta"
SNAPSHOT_META_SCHEMA = "aiworkhub.dashboard.snapshot_meta.v1"


class _SnapshotPhaseClock:
    """Per-phase wall time of one ``build_snapshot`` call (NF-2026-02965).

    ``lap(name)`` records the time since the previous lap under ``name``;
    ``meta()`` returns the bounded ``snapshot_meta`` section. The section is
    part of the built snapshot, so a memoized reuse returns the exact timings
    of the build it reuses and never re-measures.
    """

    __slots__ = ("_started", "_mark", "phases")

    def __init__(self) -> None:
        self._started = self._mark = time.perf_counter()
        self.phases: dict[str, float] = {}

    def lap(self, phase: str) -> None:
        now = time.perf_counter()
        self.phases[phase] = round((now - self._mark) * 1000.0, 3)
        self._mark = now

    def meta(self, build_path: str, reads: Mapping[str, float] | None = None) -> dict[str, Any]:
        phases = dict(self.phases)
        meta: dict[str, Any] = {
            "schema_id": SNAPSHOT_META_SCHEMA,
            "build_path": build_path,
            "total_ms": round((time.perf_counter() - self._started) * 1000.0, 3),
            "phase_timings_ms": phases,
            # Ties resolve to the earliest phase: max() keeps the first maximum.
            "dominant_phase": max(phases, key=phases.__getitem__) if phases else "",
        }
        if reads:
            meta["read_timings_ms"] = dict(reads)
            meta["dominant_read"] = max(reads, key=reads.__getitem__)
        return meta


def _with_snapshot_meta(snapshot: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    snapshot[SNAPSHOT_META_FIELD] = meta
    return snapshot


def _redact_credentials(text: str) -> str:
    """Strip Bearer tokens and secret assignments from portable text."""
    text = _BEARER_TOKEN_RE.sub(r"\1\2 <redacted>", text)
    text = _SECRET_ASSIGNMENT_RE.sub(r"\1\2<redacted>", text)
    return text


_PROCESS_RUN_FIELDS = {
    "request_id",
    "task_id",
    "runner",
    "topic",
    "adapter_id",
    "model",
    "state",
    "pid",
    "pid_start_ticks",
    "started_at",
    "finished_at",
    "timestamp",
    "exit_code",
    "blocked_reason",
    "error",
    "reason",
    "timeout_seconds",
    "workspace_isolated",
    "sandbox_backend",
    "usage_recorded",
    "usage_error",
}


def _portable_text(value: Any, limit: int) -> str:
    """Return bounded review text without host paths or obvious secrets.

    Evidence bundles are intended to move between machines.  They therefore
    retain useful summaries and commands, but never preserve host-local
    absolute paths or credential assignments copied from provider output.
    """
    text = _PORTABLE_CONTROL_RE.sub("", str(value or ""))
    text = _redact_credentials(text)
    text = _HOST_PATH_IN_TEXT_RE.sub("<host-path>", text)
    return text[: max(0, int(limit))]


def _canonical_quality_review_summary(
    terminal_evidence: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Project authenticated reviewer findings instead of model prose."""

    receipt = terminal_evidence.get("quality_review_receipt")
    if not isinstance(receipt, Mapping):
        return None
    authority = receipt.get("authority")
    report = receipt.get("report")
    if (
        receipt.get("schema_id") != "aiworkhub.quality_reviewer_receipt.v1"
        or not isinstance(authority, Mapping)
        or authority.get("process_identity_verified") is not True
        or authority.get("audit_verified") is not True
        or authority.get("terminal_state") != "review_ready"
        or not isinstance(report, Mapping)
    ):
        return None
    lens = str(report.get("lens") or "").strip()
    findings = report.get("findings")
    if lens not in {"correctness", "security", "code_quality"} or not isinstance(
        findings, list
    ):
        return None
    severity_counts = {
        severity: sum(
            1
            for finding in findings
            if isinstance(finding, Mapping)
            and str(finding.get("severity") or "") == severity
        )
        for severity in ("critical", "high", "medium", "low")
    }
    recognized_count = sum(severity_counts.values())
    if recognized_count != len(findings):
        return None
    severity_text = ", ".join(
        f"{severity}: {count}"
        for severity, count in severity_counts.items()
        if count
    )
    finding_word = "finding" if recognized_count == 1 else "findings"
    text = f"Verified {lens.replace('_', ' ')} review: {recognized_count} {finding_word}"
    if severity_text:
        text += f" ({severity_text})"
    text += "."
    refinement_required = bool(recognized_count and lens in {"correctness", "security"})
    blocking_finding_count = severity_counts["critical"] + severity_counts["high"]
    if refinement_required:
        text += " Refinement required."
    elif blocking_finding_count:
        text += " Blocking findings recorded."
    else:
        text += " No blocking findings recorded."
    return {
        "source": "verified_quality_review_receipt",
        "text": text,
        "lens": lens,
        "finding_count": recognized_count,
        "severity_counts": severity_counts,
        "refinement_required": refinement_required,
        "blocking_finding_count": blocking_finding_count,
    }


def _portable_path(value: Any, limit: int = 500) -> str:
    text = _PORTABLE_CONTROL_RE.sub("", str(value or "")).strip()
    text = _redact_credentials(text)
    if text.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", text):
        name = re.split(r"[\\/]", text.rstrip("/\\"))[-1]
        text = f"<host-path>/{name}" if name else "<host-path>"
    return text[: max(0, int(limit))]


def _bounded_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (OverflowError, TypeError, ValueError):
        return 0


def _bounded_nonnegative_float(value: Any) -> float | None:
    """Parse one finite non-negative telemetry value without raising."""
    try:
        parsed = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0:
        return None
    return parsed


def _read_bound_metadata(
    source: str,
    *,
    configured_limit: int,
    returned_count: int,
    scanned_count: int | str | None = None,
    authoritative_count: int | str | None = None,
    cache_stats: Mapping[str, Any] | None = None,
    truncated: bool = False,
) -> dict[str, Any]:
    scanned: int | str = scanned_count if scanned_count is not None else returned_count
    authoritative: int | str = (
        authoritative_count if authoritative_count is not None else scanned
    )
    is_truncated = bool(truncated)
    if isinstance(authoritative, int):
        is_truncated = is_truncated or returned_count < authoritative
    elif isinstance(scanned, int):
        is_truncated = is_truncated or returned_count < scanned
    return {
        "source": source,
        "configured_limit": max(0, int(configured_limit)),
        "scanned_count": scanned,
        "returned_count": max(0, int(returned_count)),
        "authoritative_count": authoritative,
        "truncated": is_truncated,
        "cache": {
            "hit": _bounded_int((cache_stats or {}).get("hit")),
            "miss": _bounded_int((cache_stats or {}).get("miss")),
        },
    }


_EFFORT_TEXT_LIMIT = 64


def _effort_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return " ".join(value.split())[:_EFFORT_TEXT_LIMIT] or None


def _compact_reasoning_effort(event: Mapping[str, Any]) -> dict[str, str]:
    """Bounded effort scalars from a launch receipt; absent or malformed yields none."""
    receipt = event.get("reasoning_effort")
    if not isinstance(receipt, Mapping) or not isinstance(receipt.get("applied"), bool):
        return {}
    effort = _effort_text(receipt.get("applied_key")) if receipt["applied"] else "default"
    if effort is None:
        return {}
    compact = {"effort": effort}
    for source, key in (("profile", "effort_profile"), ("status", "effort_status")):
        text = _effort_text(receipt.get(source))
        if text is not None:
            compact[key] = text
    return compact


def _compact_ai_infra(event: Mapping[str, Any]) -> dict[str, Any]:
    context = event.get("project_context")
    delivery = event.get("project_context_delivery")
    ack = event.get("project_context_acknowledgement")
    gate = event.get("worker_mcp_gate")
    prompt_budget = event.get("prompt_budget")
    provider_denials = event.get("provider_tool_denials")
    read_efficiency = event.get("read_efficiency")
    semantic_edit = event.get("semantic_edit")
    semantic_edit_coverage = event.get("semantic_edit_coverage")
    usage = event.get("usage")
    if (
        not isinstance(context, Mapping)
        and not isinstance(delivery, Mapping)
        and not isinstance(ack, Mapping)
        and not isinstance(gate, Mapping)
        and not isinstance(prompt_budget, Mapping)
        and not isinstance(provider_denials, Mapping)
        and not isinstance(read_efficiency, Mapping)
        and not isinstance(semantic_edit, Mapping)
        and not isinstance(semantic_edit_coverage, Mapping)
        and not isinstance(usage, Mapping)
    ):
        return {}
    usage_cost = (
        _bounded_nonnegative_float(usage.get("cost_usd"))
        if isinstance(usage, Mapping)
        else None
    )

    by_name: dict[str, dict[str, Any]] = {}
    if isinstance(context, Mapping):
        for section in context.get("sections") or []:
            if not isinstance(section, Mapping):
                continue
            name = str(section.get("name") or "")[:64]
            if not name:
                continue
            by_name[name] = {
                "requested": bool(section.get("requested")),
                "executed": bool(section.get("executed")),
                "hit_count": int(section.get("hit_count") or 0),
                "bytes": int(section.get("bytes") or 0),
                "sha256": str(section.get("sha256") or "")[:80],
                "truncated": bool(section.get("truncated")),
                "degraded_reason": str(section.get("degraded_reason") or "")[:180],
            }
    estimate = {}
    if isinstance(context, Mapping):
        raw_estimate = context.get("estimated_raw_context_vs_bundle_bytes")
        if isinstance(raw_estimate, Mapping):
            pre_optimization_bytes = raw_estimate.get(
                "pre_optimization_section_bytes"
            )
            if pre_optimization_bytes is None:
                pre_optimization_bytes = raw_estimate.get("raw_context_bytes")
            optimized_section_bytes = raw_estimate.get("optimized_section_bytes")
            if optimized_section_bytes is None:
                optimized_section_bytes = raw_estimate.get("optimized_context_bytes")
            optimized_section_bytes_observed = optimized_section_bytes is not None
            estimate = {
                "label": str(raw_estimate.get("label") or "")[:80],
                "population_definition": str(
                    raw_estimate.get("population_definition") or (
                        "tool_section_payload_before_optional_suppression_not_"
                        "raw_repository_files_or_counterfactual_reads"
                    )
                )[:180],
                "pre_optimization_section_bytes": int(
                    pre_optimization_bytes or 0
                ),
                "optimized_section_bytes": int(optimized_section_bytes or 0),
                "optimized_section_bytes_observed": (
                    optimized_section_bytes_observed
                ),
                # Compatibility alias for historical dashboard consumers.
                "raw_context_bytes": int(pre_optimization_bytes or 0),
                "bundle_bytes": int(raw_estimate.get("bundle_bytes") or 0),
                "optimization_delta_bytes": int(
                    raw_estimate.get("optimization_delta_bytes") or 0
                ),
                "envelope_delta_bytes": int(
                    raw_estimate.get("envelope_delta_bytes") or 0
                ),
                "delta_bytes": int(raw_estimate.get("delta_bytes") or 0),
                "raw_file_counterfactual_available": bool(
                    raw_estimate.get("raw_file_counterfactual_available")
                ),
                "token_savings_available": False,
            }

    tool_use: dict[str, Any] = {}
    if isinstance(gate, Mapping):
        verification = gate.get("verification")
        if not isinstance(verification, Mapping):
            verification = {}
        calls = verification.get("call_count_by_tool")
        successful = verification.get("successful_call_count_by_tool")
        # NF-2026-03396: ``successful_call_count_by_tool`` is the gates' evidence
        # counter (canonical/semantic-edit authority only), not call outcomes.
        # The real failures are carried separately; a verification that predates
        # the field has NO failure number (None), which is not zero failures.
        failed = verification.get("failed_call_count_by_tool")
        bytes_by_tool = verification.get("bounded_bytes_by_tool")
        cache_by_tool = verification.get("cache_hits_by_tool")
        satisfaction = gate.get("satisfaction_by_tool")
        def bounded_counter(value: Any) -> dict[str, int]:
            if not isinstance(value, Mapping):
                return {}
            return {
                str(name)[:64]: max(0, int(count or 0))
                for name, count in list(value.items())[:32]
            }
        tool_use = {
            "gated": bool(gate.get("gated")),
            "satisfied": bool(gate.get("satisfied", True)),
            "reason": str(gate.get("reason") or "")[:240],
            "source_graph_satisfaction": str(
                satisfaction.get("source_graph") if isinstance(satisfaction, Mapping) else ""
            )[:80],
            "source_graph_calls": int(calls.get("source_graph") or 0)
            if isinstance(calls, Mapping) else 0,
            "source_graph_successful_calls": int(successful.get("source_graph") or 0)
            if isinstance(successful, Mapping) else 0,
            "source_graph_fresh_calls": int(
                verification.get("fresh_source_graph_calls") or 0
            ),
            "source_graph_live_calls": int(verification.get("live_source_graph_calls") or 0),
            "source_graph_hit_count": int(verification.get("source_graph_hit_count") or 0),
            "source_graph_zero_hit_calls": int(
                verification.get("source_graph_zero_hit_calls") or 0
            ),
            "source_graph_failed_calls": int(
                verification.get("source_graph_failed_calls") or 0
            ),
            "source_graph_bytes": int(bytes_by_tool.get("source_graph") or 0)
            if isinstance(bytes_by_tool, Mapping) else 0,
            "source_graph_cache_hits": int(cache_by_tool.get("source_graph") or 0)
            if isinstance(cache_by_tool, Mapping) else 0,
            "source_graph_mode_counts": dict(
                verification.get("source_graph_mode_counts") or {}
            ),
            "source_graph_mode_sequence": list(
                verification.get("source_graph_mode_sequence") or []
            )[:64],
            "source_graph_stage_counts": bounded_counter(
                verification.get("source_graph_stage_counts")
            ),
            "source_graph_stage_sequence": [
                str(value)[:32]
                for value in (verification.get("source_graph_stage_sequence") or [])[:64]
            ],
            "source_graph_mode_stage_counts": {
                str(stage)[:32]: bounded_counter(counts)
                for stage, counts in list(
                    (verification.get("source_graph_mode_stage_counts") or {}).items()
                )[:8]
                if isinstance(counts, Mapping)
            },
            "source_graph_stage_attributed_calls": int(
                verification.get("source_graph_stage_attributed_calls") or 0
            ),
            "source_graph_latency": {
                "count": int((verification.get("source_graph_latency") or {}).get("count") or 0),
                "total_ms": float((verification.get("source_graph_latency") or {}).get("total_ms") or 0.0),
                "samples_ms": [
                    round(float(value), 3)
                    for value in (
                        (verification.get("source_graph_latency") or {}).get("samples_ms") or []
                    )[:64]
                    if isinstance(value, (int, float)) and 0 <= float(value) <= 3_600_000
                ],
                "samples_truncated": bool(
                    (verification.get("source_graph_latency") or {}).get("samples_truncated")
                ),
            },
            "source_graph_call_gaps": {
                "count": int((verification.get("source_graph_call_gaps") or {}).get("count") or 0),
                "total_seconds": float(
                    (verification.get("source_graph_call_gaps") or {}).get("total_seconds") or 0.0
                ),
                "samples_seconds": [
                    round(float(value), 3)
                    for value in (
                        (verification.get("source_graph_call_gaps") or {}).get("samples_seconds") or []
                    )[:64]
                    if isinstance(value, (int, float)) and 0 <= float(value) <= 31_536_000
                ],
                "samples_truncated": bool(
                    (verification.get("source_graph_call_gaps") or {}).get("samples_truncated")
                ),
            },
            "source_graph_evidence_rows": bounded_counter(
                verification.get("source_graph_evidence_rows")
            ),
            "source_graph_index_revision_counts": bounded_counter(
                verification.get("source_graph_index_revision_counts")
            ),
            "source_graph_index_sequence": [
                {
                    "revision": str(value.get("revision") or "")[:96],
                    "finished_at": str(value.get("finished_at") or "")[:64],
                }
                for value in (verification.get("source_graph_index_sequence") or [])[:64]
                if isinstance(value, Mapping)
            ],
            "call_count_by_tool": bounded_counter(calls),
            "successful_call_count_by_tool": bounded_counter(successful),
            "failed_call_count_by_tool": (
                bounded_counter(failed) if isinstance(failed, Mapping) else None
            ),
            "bounded_bytes_by_tool": bounded_counter(bytes_by_tool),
            "cache_hits_by_tool": bounded_counter(cache_by_tool),
            "policy_violations": int(verification.get("policy_violations") or 0),
            "entries_verified": int(verification.get("entries_verified") or 0),
            "entries_tampered": int(verification.get("entries_tampered") or 0),
            "receipt_conformance": {
                "status": str(
                    (verification.get("receipt_conformance") or {}).get("status") or ""
                )[:32],
                "blocking": bool(
                    (verification.get("receipt_conformance") or {}).get("blocking")
                ),
                "blocker_count": len(
                    (verification.get("receipt_conformance") or {}).get("blockers") or []
                ),
            },
            "tool_discipline": {
                "status": str(
                    (verification.get("tool_discipline") or {}).get("status") or ""
                )[:32],
                "observation_only": True,
                "score": (verification.get("tool_discipline") or {}).get("score"),
                "repeated_query_calls": int(
                    (verification.get("tool_discipline") or {}).get("repeated_query_calls") or 0
                ),
                "deps_after_trace": bool(
                    (verification.get("tool_discipline") or {}).get("deps_after_trace")
                ),
            },
            "compact_replay": {
                "receipt_count": int(
                    (verification.get("compact_replay") or {}).get("receipt_count") or 0
                ),
                "bytes_avoided": int(
                    (verification.get("compact_replay") or {}).get("bytes_avoided") or 0
                ),
                "provider_tokens_saved": None,
                "provider_token_savings_measured": False,
            },
        }

    return {
        "source_graph": by_name.get("source_graph", {}),
        "session_current_state": by_name.get("session_current_state", {}),
        "ai_memory": by_name.get("ai_memory", {}),
        "kb": by_name.get("kb", {}),
        "injected": bool(isinstance(delivery, Mapping) and delivery.get("injected")),
        "acknowledged": bool(isinstance(ack, Mapping) and ack.get("acknowledged")),
        "delivery": {
            "bundle_sha256": str(delivery.get("bundle_sha256") or "")[:80]
            if isinstance(delivery, Mapping) else "",
            "prompt_sha256": str(delivery.get("prompt_sha256") or "")[:80]
            if isinstance(delivery, Mapping) else "",
            "bundle_bytes": int(delivery.get("bundle_bytes") or 0)
            if isinstance(delivery, Mapping) else 0,
        },
        "acknowledgement": {
            "bundle_sha256": str(ack.get("bundle_sha256") or "")[:80]
            if isinstance(ack, Mapping) else "",
            "prompt_sha256": str(ack.get("prompt_sha256") or "")[:80]
            if isinstance(ack, Mapping) else "",
            "reason": str(ack.get("reason") or "")[:160] if isinstance(ack, Mapping) else "",
        },
        "estimate": estimate,
        "prompt_budget": {
            "schema_id": str(prompt_budget.get("schema_id") or "")[:96],
            "mode": str(prompt_budget.get("mode") or "")[:32],
            "total_bytes": _bounded_int(prompt_budget.get("total_bytes")),
            "max_bytes": _bounded_int(prompt_budget.get("max_bytes")),
            "remaining_bytes": _bounded_int(prompt_budget.get("remaining_bytes")),
            "utilization_percent": float(prompt_budget.get("utilization_percent") or 0.0),
            "delta_rework": bool(prompt_budget.get("delta_rework")),
            "byte_labels_are_token_truth": False,
            "sections": {
                str(name)[:64]: _bounded_int(value)
                for name, value in list(
                    (prompt_budget.get("sections") or {}).items()
                )[:16]
            } if isinstance(prompt_budget.get("sections"), Mapping) else {},
        } if isinstance(prompt_budget, Mapping) else {},
        "provider_tool_denials": {
            "evidence_observed": bool(provider_denials.get("evidence_observed")),
            "permission_denials_total": int(
                provider_denials.get("permission_denials_total") or 0
            ),
            "raw_discovery_denials": int(
                provider_denials.get("raw_discovery_denials") or 0
            ),
            "raw_discovery_labels": [
                str(value)[:32]
                for value in (provider_denials.get("raw_discovery_labels") or [])[:16]
            ],
        } if isinstance(provider_denials, Mapping) else {},
        "read_efficiency": {
            "schema_id": str(read_efficiency.get("schema_id") or "")[:96],
            "evidence_observed": bool(read_efficiency.get("evidence_observed")),
            "provider_records_scanned": _bounded_int(
                read_efficiency.get("provider_records_scanned")
            ),
            "recognized_read_events": _bounded_int(
                read_efficiency.get("recognized_read_events")
            ),
            "recognized_source_graph_events": _bounded_int(
                read_efficiency.get("recognized_source_graph_events")
            ),
            **{
                key: _bounded_int(read_efficiency.get(key))
                for key in (
                    "total_reads", "known_repetitions", "unknown_repetitions",
                    "exact_rereads", "overlap_rereads", "bounded_reads",
                    "unbounded_reads", "explicit_source_graph_associations",
                    "derived_temporal_associations", "read_bytes_observed",
                    "total_read_bytes", "bounded_read_bytes",
                    "unbounded_read_bytes", "exact_reread_bytes",
                    "overlap_reread_bytes", "unknown_repetition_bytes",
                )
            },
            "measurement_label": str(
                read_efficiency.get("measurement_label") or ""
            )[:120],
        } if isinstance(read_efficiency, Mapping) else {},
        "semantic_edit": {
            "schema_id": str(semantic_edit.get("schema_id") or "")[:96],
            "observed": bool(semantic_edit.get("observed")),
            **{
                key: _bounded_int(semantic_edit.get(key))
                for key in (
                    "file_count", "range_count", "file_bytes",
                    "old_region_bytes", "replacement_bytes",
                    "model_reemitted_old_bytes",
                )
            },
            # This receipt is structural byte evidence only. It cannot prove
            # provider-token or monetary savings without a paired baseline.
            "token_savings_claimed": False,
        } if isinstance(semantic_edit, Mapping) else {},
        # Per-attempt semantic-edit coverage: the denominator (paths the
        # attempt changed) against the numerator (paths an authenticated apply
        # receipt can be joined to).  Path TEXT is deliberately not projected;
        # only the counts and the byte ratio are.  ``measured`` false with a
        # named ``unmeasured_reason`` is an absence of evidence and must never
        # be rendered as 0% coverage.  Measurement only: no gate reads it.
        "semantic_edit_coverage": {
            "schema_id": str(semantic_edit_coverage.get("schema_id") or "")[:96],
            "measured": bool(semantic_edit_coverage.get("measured")),
            "unmeasured_reason": str(
                semantic_edit_coverage.get("unmeasured_reason") or ""
            )[:120],
            **{
                key: _bounded_int(semantic_edit_coverage.get(key))
                for key in (
                    "changed_paths_count", "eligible_paths_count",
                    "paths_with_apply", "paths_raw_only_count",
                    "paths_new_file", "paths_deleted",
                    "declared_exception_count", "derived_exception_count",
                    "undeclared_raw_only_count", "apply_receipts_total",
                    "apply_receipts_joined", "apply_receipts_unjoinable",
                    "bytes_changed", "bytes_via_apply",
                )
            },
            "coverage_ratio": _bounded_nonnegative_float(
                semantic_edit_coverage.get("coverage_ratio")
            ),
            "adapter_semantic_edit_granted": (
                semantic_edit_coverage.get("adapter_semantic_edit_granted")
                if isinstance(
                    semantic_edit_coverage.get("adapter_semantic_edit_granted"), bool
                )
                else None
            ),
            # A ratio of bytes of changed files. Not tokens, not money.
            "token_savings_claimed": False,
            "measurement_only": True,
        } if isinstance(semantic_edit_coverage, Mapping) else {},
        "usage": {
            "input_tokens": _bounded_int(usage.get("input_tokens")),
            "output_tokens": _bounded_int(usage.get("output_tokens")),
            "visible_output_tokens": _bounded_int(
                usage.get("visible_output_tokens")
            ),
            "reasoning_output_tokens": _bounded_int(
                usage.get("reasoning_output_tokens")
            ),
            "cached_input_tokens": _bounded_int(usage.get("cached_input_tokens")),
            "cache_creation_input_tokens": _bounded_int(
                usage.get("cache_creation_input_tokens")
            ),
            "cache_write_input_tokens": _bounded_int(
                usage.get("cache_write_input_tokens")
            ),
            "observed_model": str(usage.get("observed_model") or "")[:256],
            "model_observed": bool(usage.get("model_observed")),
            "usage_observed": bool(usage.get("usage_observed")),
            "cache_metrics_observed": bool(usage.get("cache_metrics_observed")),
            "cost_usd": usage_cost if usage_cost is not None else 0.0,
            "cost_observed": bool(usage.get("cost_observed"))
            and usage_cost is not None,
        } if isinstance(usage, Mapping) else {},
        "tool_use": tool_use,
    }


def _merge_ai_infra(
    previous: Mapping[str, Any] | None,
    current: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Merge bounded process evidence without erasing prior event sections.

    A terminal usage event usually carries usage/acknowledgement but not the
    launch event's project-context sections.  Replacing the whole compact
    mapping made the latest row lose exactly the context evidence needed for
    truthful economics.  Empty current sections therefore never erase an
    earlier non-empty section from the same request.
    """

    merged = dict(previous or {})
    for key, value in (current or {}).items():
        if isinstance(value, Mapping) and not value:
            continue
        merged[key] = value
    return merged


def _source_graph_telemetry(process_report: Mapping[str, Any]) -> dict[str, Any]:
    """Aggregate authenticated worker Source Graph evidence by latest task run.

    One task is counted once even when it was retried.  ``live`` means a fresh,
    non-empty, non-cached worker call verified by the HMAC ledger.  An injected
    receipt is intentionally reported separately: it proves context delivery,
    not continued Source Graph use during execution.
    """
    latest_by_task: dict[str, Mapping[str, Any]] = {}
    for row in process_report.get("processes") or []:
        if not isinstance(row, Mapping):
            continue
        task_id = str(row.get("task_id") or "").strip()
        if task_id and task_id not in latest_by_task:
            latest_by_task[task_id] = row

    totals: dict[str, Any] = {
        "schema_id": "aiworkhub.source_graph.telemetry.v1",
        "observed_tasks": len(latest_by_task),
        "gated_tasks": 0,
        "satisfied_tasks": 0,
        "source_graph_any_tasks": 0,
        "source_graph_fresh_tasks": 0,
        "source_graph_live_tasks": 0,
        "source_graph_injected_only_tasks": 0,
        "source_graph_stale_or_cached_tasks": 0,
        "source_graph_missing_tasks": 0,
        "source_graph_calls": 0,
        "source_graph_fresh_calls": 0,
        "source_graph_live_calls": 0,
        "source_graph_hit_count": 0,
        "source_graph_zero_hit_calls": 0,
        "source_graph_failed_calls": 0,
        "source_graph_bytes": 0,
        "source_graph_cache_hits": 0,
        "source_graph_mode_counts": {},
        "source_graph_mode_sequence": [],
        "source_graph_mode_attributed_calls": 0,
        "source_graph_mode_eligible_calls": 0,
        "source_graph_mode_legacy_calls": 0,
        "source_graph_mode_unattributed_calls": 0,
        "source_graph_distinct_modes": 0,
        "source_graph_mode_attribution_rate": 0.0,
        "source_graph_stage_counts": {},
        "source_graph_stage_sequence": [],
        "source_graph_mode_stage_counts": {},
        "source_graph_stage_attributed_calls": 0,
        "source_graph_stage_eligible_calls": 0,
        "source_graph_stage_legacy_calls": 0,
        "source_graph_stage_unattributed_calls": 0,
        "source_graph_stage_attribution_rate": 0.0,
        "source_graph_latency": {
            "count": 0, "total_ms": 0.0, "min_ms": None, "max_ms": None,
            "p50_ms": None, "p95_ms": None, "samples_truncated": False,
        },
        "source_graph_call_gaps": {
            "count": 0, "total_seconds": 0.0, "min_seconds": None,
            "max_seconds": None, "p50_seconds": None, "p95_seconds": None,
            "long_gap_threshold_seconds": SOURCE_GRAPH_LONG_CALL_GAP_SECONDS,
            "long_gap_count": 0, "long_gap_rate": None,
            "alert_state": "not_available",
            "interpretation": "observed_inter_call_gap_not_model_inactivity",
            "samples_truncated": False,
        },
        "source_graph_evidence_rows": {
            "entity_rows": 0, "edge_rows": 0, "file_rows": 0,
        },
        "source_graph_index_revision_counts": {},
        "source_graph_index_sequence": [],
        "tool_call_counts": {},
        "tool_success_counts": {},
        # Real call failures per tool, summed over runs whose verification
        # carries the field; calls of runs without it are counted apart so the
        # page never presents an unmeasured run as having zero failures.
        "tool_failure_counts": {},
        "tool_failure_unmeasured_calls": {},
        "tool_bytes": {},
        "tool_cache_hits": {},
        "policy_violation_tasks": 0,
        "policy_violations": 0,
        "provider_permission_denials": 0,
        "raw_discovery_denials": 0,
        "raw_discovery_denial_tasks": 0,
        "provider_denial_evidence_tasks": 0,
        "tampered_ledger_tasks": 0,
        "receipt_conformance_failures": 0,
        "tool_discipline_observed_tasks": 0,
        "tool_discipline_score_sum": 0.0,
        "tool_discipline_score_average": None,
        "repeated_source_graph_queries": 0,
        "deps_after_trace_tasks": 0,
        "compact_replay_receipts": 0,
        "compact_replay_bytes_avoided": 0,
        "blocked_reason_counts": {},
        "measurement_label": "authenticated_calls_and_returned_bytes_only_no_token_or_cost_claim",
        "live_rate": 0.0,
        "fresh_rate": 0.0,
        "any_rate": 0.0,
        "gate_satisfaction_rate": 0.0,
        "by_adapter": {},
    }

    def bucket_for(adapter: str) -> dict[str, Any]:
        buckets = totals["by_adapter"]
        if adapter not in buckets:
            buckets[adapter] = {
                "gated_tasks": 0,
                "live_tasks": 0,
                "injected_only_tasks": 0,
                "missing_or_stale_tasks": 0,
                "source_graph_calls": 0,
                "source_graph_fresh_calls": 0,
                "source_graph_hit_count": 0,
                "source_graph_zero_hit_calls": 0,
                "source_graph_failed_calls": 0,
                "source_graph_mode_counts": {},
                "source_graph_stage_counts": {},
                "source_graph_mode_attributed_calls": 0,
                "source_graph_mode_unattributed_calls": 0,
                "policy_violations": 0,
                "provider_permission_denials": 0,
                "raw_discovery_denials": 0,
                "tool_call_counts": {},
                "tool_success_counts": {},
            }
        return buckets[adapter]

    for row in latest_by_task.values():
        infra = row.get("ai_infra_context")
        tool_use = infra.get("tool_use") if isinstance(infra, Mapping) else None
        if not isinstance(tool_use, Mapping) or not tool_use.get("gated"):
            continue
        totals["gated_tasks"] += 1
        adapter = str(row.get("adapter_id") or "unknown")[:120]
        bucket = bucket_for(adapter)
        bucket["gated_tasks"] += 1
        provider_denials = infra.get("provider_tool_denials")
        if isinstance(provider_denials, Mapping):
            permission_denials = int(
                provider_denials.get("permission_denials_total") or 0
            )
            raw_denials = int(provider_denials.get("raw_discovery_denials") or 0)
            totals["provider_permission_denials"] += permission_denials
            totals["raw_discovery_denials"] += raw_denials
            bucket["provider_permission_denials"] += permission_denials
            bucket["raw_discovery_denials"] += raw_denials
            if provider_denials.get("evidence_observed"):
                totals["provider_denial_evidence_tasks"] += 1
            if raw_denials:
                totals["raw_discovery_denial_tasks"] += 1
        if tool_use.get("satisfied"):
            totals["satisfied_tasks"] += 1

        calls = int(tool_use.get("source_graph_calls") or 0)
        fresh_calls = int(tool_use.get("source_graph_fresh_calls") or 0)
        live_calls = int(tool_use.get("source_graph_live_calls") or 0)
        hit_count = int(tool_use.get("source_graph_hit_count") or 0)
        zero_hits = int(tool_use.get("source_graph_zero_hit_calls") or 0)
        failed_calls = int(tool_use.get("source_graph_failed_calls") or 0)
        source_bytes = int(tool_use.get("source_graph_bytes") or 0)
        cache_hits = int(tool_use.get("source_graph_cache_hits") or 0)
        violations = int(tool_use.get("policy_violations") or 0)
        satisfaction = str(tool_use.get("source_graph_satisfaction") or "")
        totals["source_graph_calls"] += calls
        totals["source_graph_fresh_calls"] += fresh_calls
        if fresh_calls > 0:
            totals["source_graph_fresh_tasks"] += 1
        totals["source_graph_live_calls"] += live_calls
        totals["source_graph_hit_count"] += hit_count
        totals["source_graph_zero_hit_calls"] += zero_hits
        totals["source_graph_failed_calls"] += failed_calls
        totals["source_graph_bytes"] += source_bytes
        totals["source_graph_cache_hits"] += cache_hits
        totals["policy_violations"] += violations
        bucket["source_graph_calls"] += calls
        bucket["source_graph_fresh_calls"] += fresh_calls
        bucket["source_graph_hit_count"] += hit_count
        bucket["source_graph_zero_hit_calls"] += zero_hits
        bucket["source_graph_failed_calls"] += failed_calls
        bucket["policy_violations"] += violations
        for source_key, total_key in (
            ("call_count_by_tool", "tool_call_counts"),
            ("successful_call_count_by_tool", "tool_success_counts"),
            ("bounded_bytes_by_tool", "tool_bytes"),
            ("cache_hits_by_tool", "tool_cache_hits"),
        ):
            values = tool_use.get(source_key)
            if not isinstance(values, Mapping):
                continue
            destination = totals[total_key]
            adapter_destination = bucket.get(total_key)
            for tool_name, value in values.items():
                safe_name = str(tool_name)[:64]
                destination[safe_name] = (
                    int(destination.get(safe_name) or 0) + max(0, int(value or 0))
                )
                if isinstance(adapter_destination, dict):
                    adapter_destination[safe_name] = (
                        int(adapter_destination.get(safe_name) or 0)
                        + max(0, int(value or 0))
                    )
        failed_values = tool_use.get("failed_call_count_by_tool")
        call_values = tool_use.get("call_count_by_tool")
        if isinstance(call_values, Mapping):
            if isinstance(failed_values, Mapping):
                failure_destination = totals["tool_failure_counts"]
                source_values = failed_values
            else:
                failure_destination = totals["tool_failure_unmeasured_calls"]
                source_values = call_values
            for tool_name, value in source_values.items():
                safe_name = str(tool_name)[:64]
                failure_destination[safe_name] = (
                    int(failure_destination.get(safe_name) or 0)
                    + max(0, int(value or 0))
                )
        mode_counts = tool_use.get("source_graph_mode_counts")
        if isinstance(mode_counts, Mapping):
            totals["source_graph_mode_eligible_calls"] += calls
            for mode, count in mode_counts.items():
                safe_mode = str(mode)[:40]
                safe_count = max(0, int(count or 0))
                totals["source_graph_mode_counts"][safe_mode] = (
                    int(totals["source_graph_mode_counts"].get(safe_mode) or 0)
                    + safe_count
                )
                bucket_modes = bucket["source_graph_mode_counts"]
                bucket_modes[safe_mode] = (
                    int(bucket_modes.get(safe_mode) or 0) + safe_count
                )
        sequence = tool_use.get("source_graph_mode_sequence")
        if isinstance(sequence, list):
            for mode in sequence:
                if len(totals["source_graph_mode_sequence"]) >= 128:
                    break
                totals["source_graph_mode_sequence"].append(str(mode)[:40])
        stage_counts = tool_use.get("source_graph_stage_counts")
        if isinstance(stage_counts, Mapping):
            totals["source_graph_stage_eligible_calls"] += calls
            for stage, count in stage_counts.items():
                safe_stage = str(stage)[:32]
                safe_count = max(0, int(count or 0))
                totals["source_graph_stage_counts"][safe_stage] = (
                    int(totals["source_graph_stage_counts"].get(safe_stage) or 0)
                    + safe_count
                )
                bucket_stages = bucket["source_graph_stage_counts"]
                bucket_stages[safe_stage] = int(bucket_stages.get(safe_stage) or 0) + safe_count
        stage_sequence = tool_use.get("source_graph_stage_sequence")
        if isinstance(stage_sequence, list):
            for stage in stage_sequence:
                if len(totals["source_graph_stage_sequence"]) >= 128:
                    break
                totals["source_graph_stage_sequence"].append(str(stage)[:32])
        mode_stage_counts = tool_use.get("source_graph_mode_stage_counts")
        if isinstance(mode_stage_counts, Mapping):
            for stage, modes in mode_stage_counts.items():
                if not isinstance(modes, Mapping):
                    continue
                destination = totals["source_graph_mode_stage_counts"].setdefault(
                    str(stage)[:32], {}
                )
                for mode, count in modes.items():
                    safe_mode = str(mode)[:40]
                    destination[safe_mode] = (
                        int(destination.get(safe_mode) or 0) + max(0, int(count or 0))
                    )
        latency = tool_use.get("source_graph_latency")
        if isinstance(latency, Mapping):
            samples = latency.get("samples_ms")
            if isinstance(samples, list):
                aggregate_samples = totals["source_graph_latency"].setdefault("samples_ms", [])
                for value in samples:
                    if len(aggregate_samples) >= 512:
                        totals["source_graph_latency"]["samples_truncated"] = True
                        break
                    if isinstance(value, (int, float)) and 0 <= float(value) <= 3_600_000:
                        aggregate_samples.append(round(float(value), 3))
            if latency.get("samples_truncated"):
                totals["source_graph_latency"]["samples_truncated"] = True
        call_gaps = tool_use.get("source_graph_call_gaps")
        if isinstance(call_gaps, Mapping):
            samples = call_gaps.get("samples_seconds")
            if isinstance(samples, list):
                aggregate_gaps = totals["source_graph_call_gaps"].setdefault(
                    "samples_seconds", []
                )
                for value in samples:
                    if len(aggregate_gaps) >= 512:
                        totals["source_graph_call_gaps"]["samples_truncated"] = True
                        break
                    if isinstance(value, (int, float)) and 0 <= float(value) <= 31_536_000:
                        aggregate_gaps.append(round(float(value), 3))
            if call_gaps.get("samples_truncated"):
                totals["source_graph_call_gaps"]["samples_truncated"] = True
        evidence_rows = tool_use.get("source_graph_evidence_rows")
        if isinstance(evidence_rows, Mapping):
            for key in ("entity_rows", "edge_rows", "file_rows"):
                totals["source_graph_evidence_rows"][key] += max(
                    0, int(evidence_rows.get(key) or 0)
                )
        revision_counts = tool_use.get("source_graph_index_revision_counts")
        if isinstance(revision_counts, Mapping):
            for revision, count in revision_counts.items():
                safe_revision = str(revision)[:96]
                totals["source_graph_index_revision_counts"][safe_revision] = (
                    int(totals["source_graph_index_revision_counts"].get(safe_revision) or 0)
                    + max(0, int(count or 0))
                )
        index_sequence = tool_use.get("source_graph_index_sequence")
        if isinstance(index_sequence, list):
            for identity in index_sequence:
                if len(totals["source_graph_index_sequence"]) >= 128:
                    break
                if not isinstance(identity, Mapping):
                    continue
                totals["source_graph_index_sequence"].append({
                    "revision": str(identity.get("revision") or "")[:96],
                    "finished_at": str(identity.get("finished_at") or "")[:64],
                })
        if violations:
            totals["policy_violation_tasks"] += 1
        if int(tool_use.get("entries_tampered") or 0):
            totals["tampered_ledger_tasks"] += 1
        conformance = tool_use.get("receipt_conformance")
        if isinstance(conformance, Mapping) and conformance.get("blocking"):
            totals["receipt_conformance_failures"] += 1
        discipline = tool_use.get("tool_discipline")
        if isinstance(discipline, Mapping) and discipline.get("status") == "observed":
            score = discipline.get("score")
            if isinstance(score, (int, float)):
                totals["tool_discipline_observed_tasks"] += 1
                totals["tool_discipline_score_sum"] += float(score)
            totals["repeated_source_graph_queries"] += max(
                0, int(discipline.get("repeated_query_calls") or 0)
            )
            if discipline.get("deps_after_trace"):
                totals["deps_after_trace_tasks"] += 1
        replay = tool_use.get("compact_replay")
        if isinstance(replay, Mapping):
            totals["compact_replay_receipts"] += max(
                0, int(replay.get("receipt_count") or 0)
            )
            totals["compact_replay_bytes_avoided"] += max(
                0, int(replay.get("bytes_avoided") or 0)
            )
        if not tool_use.get("satisfied"):
            reason = str(tool_use.get("reason") or "unspecified")[:240]
            reason_counts = totals["blocked_reason_counts"]
            reason_counts[reason] = int(reason_counts.get(reason) or 0) + 1

        if live_calls > 0:
            totals["source_graph_any_tasks"] += 1
            totals["source_graph_live_tasks"] += 1
            bucket["live_tasks"] += 1
        elif satisfaction == "injected_receipt":
            totals["source_graph_any_tasks"] += 1
            totals["source_graph_injected_only_tasks"] += 1
            bucket["injected_only_tasks"] += 1
        elif satisfaction == "stale_or_cached" or calls > 0:
            totals["source_graph_any_tasks"] += 1
            totals["source_graph_stale_or_cached_tasks"] += 1
            bucket["missing_or_stale_tasks"] += 1
        else:
            totals["source_graph_missing_tasks"] += 1
            bucket["missing_or_stale_tasks"] += 1

    denominator = totals["gated_tasks"]
    if totals["tool_discipline_observed_tasks"]:
        totals["tool_discipline_score_average"] = round(
            totals["tool_discipline_score_sum"]
            / totals["tool_discipline_observed_tasks"],
            2,
        )
    attributed_calls = sum(
        max(0, int(count or 0))
        for count in totals["source_graph_mode_counts"].values()
    )
    totals["source_graph_mode_attributed_calls"] = attributed_calls
    totals["source_graph_mode_unattributed_calls"] = max(
        0, totals["source_graph_mode_eligible_calls"] - attributed_calls
    )
    totals["source_graph_mode_legacy_calls"] = max(
        0, totals["source_graph_calls"] - totals["source_graph_mode_eligible_calls"]
    )
    stage_attributed = sum(
        max(0, int(count or 0))
        for stage, count in totals["source_graph_stage_counts"].items()
        if stage != "unspecified"
    )
    totals["source_graph_stage_attributed_calls"] = stage_attributed
    totals["source_graph_stage_unattributed_calls"] = max(
        0, totals["source_graph_stage_eligible_calls"] - stage_attributed
    )
    totals["source_graph_stage_legacy_calls"] = max(
        0, totals["source_graph_calls"] - totals["source_graph_stage_eligible_calls"]
    )
    if totals["source_graph_stage_eligible_calls"]:
        totals["source_graph_stage_attribution_rate"] = round(
            100.0 * stage_attributed / totals["source_graph_stage_eligible_calls"], 1
        )
    latency_samples = sorted(totals["source_graph_latency"].pop("samples_ms", []))
    if latency_samples:
        def latency_percentile(fraction: float) -> float:
            index = min(
                len(latency_samples) - 1,
                max(0, int(round((len(latency_samples) - 1) * fraction))),
            )
            return latency_samples[index]

        totals["source_graph_latency"].update({
            "count": len(latency_samples),
            "total_ms": round(sum(latency_samples), 3),
            "min_ms": latency_samples[0],
            "max_ms": latency_samples[-1],
            "p50_ms": latency_percentile(0.50),
            "p95_ms": latency_percentile(0.95),
        })
    gap_samples = sorted(totals["source_graph_call_gaps"].pop("samples_seconds", []))
    if gap_samples:
        def gap_percentile(fraction: float) -> float:
            index = min(
                len(gap_samples) - 1,
                max(0, int(round((len(gap_samples) - 1) * fraction))),
            )
            return gap_samples[index]

        totals["source_graph_call_gaps"].update({
            "count": len(gap_samples),
            "total_seconds": round(sum(gap_samples), 3),
            "min_seconds": gap_samples[0],
            "max_seconds": gap_samples[-1],
            "p50_seconds": gap_percentile(0.50),
            "p95_seconds": gap_percentile(0.95),
            "long_gap_count": sum(
                1
                for value in gap_samples
                if value >= SOURCE_GRAPH_LONG_CALL_GAP_SECONDS
            ),
        })
        long_gap_count = totals["source_graph_call_gaps"]["long_gap_count"]
        totals["source_graph_call_gaps"]["long_gap_rate"] = round(
            100.0 * long_gap_count / len(gap_samples), 1
        )
        totals["source_graph_call_gaps"]["alert_state"] = (
            "observed" if long_gap_count else "clear"
        )
    totals["source_graph_distinct_modes"] = sum(
        1 for count in totals["source_graph_mode_counts"].values() if int(count or 0) > 0
    )
    if totals["source_graph_mode_eligible_calls"]:
        totals["source_graph_mode_attribution_rate"] = round(
            100.0 * attributed_calls / totals["source_graph_mode_eligible_calls"], 1
        )
    for bucket in totals["by_adapter"].values():
        bucket_attributed = sum(
            max(0, int(count or 0))
            for count in bucket["source_graph_mode_counts"].values()
        )
        bucket["source_graph_mode_attributed_calls"] = bucket_attributed
        bucket["source_graph_mode_unattributed_calls"] = max(
            0, bucket["source_graph_calls"] - bucket_attributed
        )
    if denominator:
        totals["live_rate"] = round(100.0 * totals["source_graph_live_tasks"] / denominator, 1)
        totals["fresh_rate"] = round(
            100.0 * totals["source_graph_fresh_tasks"] / denominator, 1
        )
        totals["any_rate"] = round(100.0 * totals["source_graph_any_tasks"] / denominator, 1)
        totals["gate_satisfaction_rate"] = round(100.0 * totals["satisfied_tasks"] / denominator, 1)
    return totals


def _read_efficiency_telemetry(process_report: Mapping[str, Any]) -> dict[str, Any]:
    """Aggregate path-free provider read evidence by latest task run."""

    latest_by_task: dict[str, Mapping[str, Any]] = {}
    for row in process_report.get("processes") or []:
        if not isinstance(row, Mapping):
            continue
        task_id = str(row.get("task_id") or "").strip()
        if task_id and task_id not in latest_by_task:
            latest_by_task[task_id] = row

    count_fields = (
        "provider_records_scanned", "recognized_read_events",
        "recognized_source_graph_events", "total_reads", "known_repetitions",
        "unknown_repetitions", "exact_rereads", "overlap_rereads",
        "bounded_reads", "unbounded_reads", "explicit_source_graph_associations",
        "derived_temporal_associations", "read_bytes_observed",
        "total_read_bytes", "bounded_read_bytes", "unbounded_read_bytes",
        "exact_reread_bytes", "overlap_reread_bytes",
        "unknown_repetition_bytes",
    )
    totals: dict[str, Any] = {
        "schema_id": "aiworkhub.read_efficiency.telemetry.v2",
        "observed_tasks": len(latest_by_task),
        "evidence_observed_tasks": 0,
        "evidence_unobserved_tasks": 0,
        "legacy_evidence_tasks": 0,
        **{field: 0 for field in count_fields},
        "bounded_read_rate": None,
        "exact_reread_rate": None,
        "read_byte_coverage_rate": None,
        "measurement_label": (
            "observed_provider_events_and_bytes_only_no_token_or_cost_claim"
        ),
        "by_adapter": {},
    }

    for row in latest_by_task.values():
        infra = row.get("ai_infra_context")
        evidence = infra.get("read_efficiency") if isinstance(infra, Mapping) else None
        adapter = str(row.get("adapter_id") or "unknown")[:120]
        bucket = totals["by_adapter"].setdefault(
            adapter,
            {
                "tasks": 0,
                "evidence_observed_tasks": 0,
                "legacy_evidence_tasks": 0,
                **{field: 0 for field in count_fields},
            },
        )
        bucket["tasks"] += 1
        if not isinstance(evidence, Mapping) or not evidence.get("evidence_observed"):
            totals["evidence_unobserved_tasks"] += 1
            continue
        if str(evidence.get("schema_id") or "") != "aiworkhub.provider_read_efficiency.v2":
            # v1 Codex summaries counted both item.started and item.completed
            # for one command. Preserve their existence as legacy evidence,
            # but never mix their suspect counts into current KPIs.
            totals["legacy_evidence_tasks"] += 1
            bucket["legacy_evidence_tasks"] += 1
            continue
        totals["evidence_observed_tasks"] += 1
        bucket["evidence_observed_tasks"] += 1
        for field in count_fields:
            value = max(0, _bounded_int(evidence.get(field)))
            totals[field] += value
            bucket[field] += value

    if totals["total_reads"]:
        totals["bounded_read_rate"] = round(
            100.0 * totals["bounded_reads"] / totals["total_reads"], 1
        )
        totals["exact_reread_rate"] = round(
            100.0 * totals["exact_rereads"] / totals["total_reads"], 1
        )
        totals["read_byte_coverage_rate"] = round(
            100.0 * totals["read_bytes_observed"] / totals["total_reads"], 1
        )
    return totals


def _project_context_telemetry(process_report: Mapping[str, Any]) -> dict[str, Any]:
    """Aggregate latest-per-task Session, Memory and KB context evidence."""
    latest_by_task: dict[str, Mapping[str, Any]] = {}
    for row in process_report.get("processes") or []:
        if not isinstance(row, Mapping):
            continue
        task_id = str(row.get("task_id") or "").strip()
        if task_id and task_id not in latest_by_task:
            latest_by_task[task_id] = row

    components = {
        name: {
            "requested_tasks": 0,
            "executed_tasks": 0,
            "hit_count": 0,
            "bytes": 0,
            "degraded_tasks": 0,
        }
        for name in ("session_current_state", "ai_memory", "kb")
    }
    for row in latest_by_task.values():
        infra = row.get("ai_infra_context")
        if not isinstance(infra, Mapping):
            continue
        for name, totals in components.items():
            section = infra.get(name)
            if not isinstance(section, Mapping) or not section:
                continue
            if section.get("requested"):
                totals["requested_tasks"] += 1
            if section.get("executed"):
                totals["executed_tasks"] += 1
            totals["hit_count"] += int(section.get("hit_count") or 0)
            totals["bytes"] += int(section.get("bytes") or 0)
            if section.get("degraded_reason"):
                totals["degraded_tasks"] += 1
    return {
        "schema_id": "aiworkhub.project_context.telemetry.v1",
        "observed_tasks": len(latest_by_task),
        **components,
    }


_PROTOCOL_ALERT_RELATIVE_PARTS = (".aiworkhub", "runtime", "mcp_protocol_alerts.json")


def _protocol_alert_telemetry(repo_root: Path | None) -> dict[str, Any]:
    """Truthful, bounded projection of the durable MCP protocol-alert record.

    Only method/boundary/reason/timestamp metadata is ever read back here --
    the durable record never stores raw params, credentials, prompts or
    tokens, so nothing sensitive can leak through this telemetry.
    """

    empty = {
        "schema_id": "aiworkhub.mcp_control_plane.protocol_alert_telemetry.v1",
        "alert_count": 0,
        "latest_method": None,
        "latest_boundary": None,
        "latest_reason": None,
        "latest_timestamp": None,
    }
    if repo_root is None:
        return empty
    path = Path(repo_root).joinpath(*_PROTOCOL_ALERT_RELATIVE_PARTS)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return empty
    if not isinstance(payload, Mapping):
        return empty
    latest = payload.get("latest")
    latest = latest if isinstance(latest, Mapping) else {}
    return {
        "schema_id": "aiworkhub.mcp_control_plane.protocol_alert_telemetry.v1",
        "alert_count": int(payload.get("count") or 0),
        "latest_method": latest.get("method"),
        "latest_boundary": latest.get("boundary"),
        "latest_reason": latest.get("reason"),
        "latest_timestamp": latest.get("timestamp"),
    }


class DashboardReadError(RuntimeError):
    """A bounded failure from an existing read-only provider."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _bounded_text(value: Any, limit: int = 300) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit] or "unknown read failure"


def _taskctl_stdout(result: Any, source: str) -> str:
    if not isinstance(result, Mapping):
        raise DashboardReadError(f"{source} returned an invalid result")

    returncode = result.get("returncode")
    if returncode not in (0, None):
        detail = _bounded_text(result.get("stderr") or result.get("stdout"))
        raise DashboardReadError(f"{source} failed: {detail}")
    if result.get("ok") is False and returncode is None:
        detail = _bounded_text(result.get("stderr") or result.get("error"))
        raise DashboardReadError(f"{source} failed: {detail}")
    return str(result.get("stdout") or "")


def parse_task_list(stdout: str, requested_status: str) -> list[dict[str, Any]]:
    """Parse taskctl's compact list format into JSON-ready task rows."""
    rows: list[dict[str, Any]] = []
    for line in (stdout or "").splitlines():
        match = _LIST_LINE_RE.match(line)
        if not match:
            continue
        row = match.groupdict()
        row["status"] = (row.get("status") or requested_status).strip().lower()
        row["topic"] = (row.get("topic") or "unknown").strip()
        row["runner"] = (row.get("runner") or "unassigned").strip()
        row["task_id"] = row["task_id"].strip()
        # Which concrete model is (or was) executing this task -- "" when
        # unknown (e.g. a legacy card with no recommended_model and no
        # reported usage yet).
        row["model"] = (row.get("model") or "").strip()
        # Coordinator-review-first terminal outcome (e.g. validation_failed/
        # timed_out/blocked) when the row carries one -- "" for every
        # pre-existing row shape (success review, no outcome suffix).
        row["outcome"] = (row.get("outcome") or "").strip()
        rows.append(row)
    return rows


def _extract_json_object(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    for index, character in enumerate(text or ""):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _process_liveness_fields(row: Mapping[str, Any], status_path_raw: str) -> dict[str, Any]:
    """Bounded, read-only liveness derivation for one compact process row.

    Reads the owner-only supervisor heartbeat artifact (fails closed to
    ``{}`` on any symlink/permission/ownership/malformed-JSON problem via
    ``process_launcher.read_supervisor_status``) and derives the honest
    alive/quiet/unresponsive/lost state plus model/runtime/heartbeat-age
    fields -- never the raw status file path itself, and never unbounded
    log content.
    """
    supervisor_status = process_launcher.read_supervisor_status(Path(status_path_raw))
    if not supervisor_status:
        return {}
    try:
        pid = int(row.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    ticks = row.get("pid_start_ticks")
    supervisor_alive = bool(pid and process_launcher._pid_matches(pid, ticks))
    child_pid = int(supervisor_status.get("child_pid") or 0)
    child_ticks = supervisor_status.get("child_pid_start_ticks")
    child_alive = bool(child_pid and process_launcher._pid_matches(child_pid, child_ticks))
    liveness = process_launcher.derive_liveness_state(
        now_epoch=time.time(),
        supervisor_alive=supervisor_alive,
        heartbeat_at_epoch=supervisor_status.get("heartbeat_at_epoch"),
        last_output_change_epoch=supervisor_status.get("last_output_change_epoch"),
    )
    started_epoch = supervisor_status.get("started_at_epoch")
    runtime_seconds = (
        max(0.0, time.time() - float(started_epoch))
        if isinstance(started_epoch, (int, float))
        else None
    )
    last_activity_epoch = supervisor_status.get("last_output_change_epoch") or supervisor_status.get(
        "heartbeat_at_epoch"
    )
    last_activity_at = None
    if isinstance(last_activity_epoch, (int, float)):
        last_activity_at = datetime.fromtimestamp(float(last_activity_epoch), tz=timezone.utc).isoformat()

    result: dict[str, Any] = {
        "liveness_state": liveness["liveness_state"],
        "heartbeat_age_seconds": liveness["heartbeat_age_seconds"],
        "activity_age_seconds": liveness["activity_age_seconds"],
        "supervisor_alive": supervisor_alive,
        "child_alive": child_alive,
        "runtime_seconds": runtime_seconds,
        "heartbeat_seq": supervisor_status.get("heartbeat_seq"),
        "last_activity_at": last_activity_at,
    }
    return {key: value for key, value in result.items() if value is not None}


def _finalizing_liveness_fields(row: Mapping[str, Any], status_path_raw: str) -> dict[str, Any]:
    """Finalizer-owned liveness for a FINALIZATION_PENDING row; ``{}`` unless that finalizer is provably alive."""
    finalizing = process_launcher.finalizer_liveness(
        row, process_launcher.read_supervisor_status(Path(status_path_raw))
    )
    if not finalizing:
        return {}
    fields = {
        "liveness_state": finalizing["liveness_state"],
        "heartbeat_age_seconds": finalizing["heartbeat_age_seconds"],
    }
    progress = process_launcher.format_finalization_progress(finalizing.get("finalization_progress"))
    if progress:
        fields["validation_progress"] = progress
    return fields


def _merge_process_liveness_into_tasks(
    task_groups: Mapping[str, list[dict[str, Any]]],
    process_report: Mapping[str, Any],
) -> None:
    """Enrich task rows with bounded, read-only liveness facts from the
    isolated launcher's process log so the dashboard's Activity column
    shows a real timestamp instead of "Unknown" for a live worker, and so
    model/runtime/heartbeat/supervisor-child-alive/derived liveness state
    are visible on the owning task row -- never a write, never inferred
    from bare process existence alone."""
    rows_by_id = {
        row["task_id"]: row
        for rows in task_groups.values()
        for row in rows
        if row.get("task_id")
    }
    # The process report is newest-first and may contain several retry
    # request IDs for one task.  Only the newest attempt is canonical for the
    # task row.  Letting older rows overwrite it made a live/successful retry
    # appear as its predecessor's ``launch_failed``/``finalize_failed``.
    seen_task_ids: set[str] = set()
    for process_row in process_report.get("processes") or []:
        if not isinstance(process_row, Mapping):
            continue
        task_id = str(process_row.get("task_id") or "")
        if not task_id or task_id in seen_task_ids:
            continue
        seen_task_ids.add(task_id)
        target = rows_by_id.get(task_id)
        if target is None:
            continue
        if not target.get("last_activity_at") and process_row.get("last_activity_at"):
            target["last_activity_at"] = process_row["last_activity_at"]
        if not target.get("model") and process_row.get("model"):
            target["model"] = process_row["model"]
        for key in (
            "liveness_state",
            "heartbeat_age_seconds",
            "activity_age_seconds",
            "supervisor_alive",
            "child_alive",
            "runtime_seconds",
            "validation_progress",
            "effort",
            "effort_profile",
            "effort_status",
        ):
            value = process_row.get(key)
            if value is not None:
                target[key] = value
        if process_row.get("ai_infra_context"):
            target["ai_infra_context"] = process_row["ai_infra_context"]
        terminal = _provider_terminal_status(process_row)
        if terminal:
            target["provider_terminal"] = terminal


def _provider_terminal_status(process_row: Mapping[str, Any]) -> dict[str, Any]:
    """Project a bounded provider root cause onto the owning task row.

    Terminal failures already exist in the authenticated process ledger, but
    previously the task UI exposed only a generic substatus. This classifier
    keeps the original bounded message, adds a stable category, and never
    treats an active/healthy run as an error.
    """

    state = str(process_row.get("state") or "")[:80]
    if state in process_launcher.ACTIVE_PROCESS_STATES or state in {"review_ready", "exited"}:
        return {}
    raw_reason = (
        process_row.get("blocked_reason")
        or process_row.get("error")
        or process_row.get("reason")
        or ""
    )
    message = _portable_text(raw_reason, 500).strip()
    if not state and not message:
        return {}
    lowered = f"{state} {message}".lower()
    if any(marker in lowered for marker in (
        "authentication_failed", "unauthorized", "oauth", "token expired", "401",
    )):
        category = "provider_authentication_failed"
        retryable = True
    elif any(marker in lowered for marker in (
        "consent", "model_not_visible", "model unavailable", "unknown model",
    )):
        category = "provider_model_unavailable"
        retryable = True
    elif any(marker in lowered for marker in ("timed_out", "timeout", "deadline")):
        category = "provider_timeout"
        retryable = True
    elif any(marker in lowered for marker in ("enoent", "not found", "executable")):
        category = "provider_executable_unavailable"
        retryable = False
    elif state == "launch_failed":
        category = "provider_launch_failed"
        retryable = True
    else:
        category = "worker_terminal_failure"
        retryable = state not in {"scope_rejected", "cancelled"}
    if state == "validation_failed":
        recommended_action = "reject_review_to_residual_rework"
    elif category == "provider_authentication_failed":
        recommended_action = "repair_provider_authentication_then_retry"
    elif retryable:
        recommended_action = "retry_worker_launch"
    else:
        recommended_action = "inspect_terminal_evidence"
    return {
        "state": state,
        "category": category,
        "message": message,
        "retryable": retryable,
        "recommended_action": recommended_action,
        "adapter_id": str(process_row.get("adapter_id") or "")[:120],
        "model": str(process_row.get("model") or "")[:160],
    }


def read_process_runs(
    *,
    process_log_path: Path | None = None,
    limit: int = DEFAULT_PROCESS_LIMIT,
    max_bytes: int = MAX_PROCESS_LOG_BYTES,
) -> dict[str, Any]:
    """Read recent launcher events without reconciling or mutating process state."""
    safe_limit = max(1, min(int(limit), 1000))
    safe_max_bytes = max(1024, min(int(max_bytes), 16 * 1024 * 1024))
    path = process_log_path or Path(
        os.environ.get(
            process_launcher.PROCESS_LOG_ENV,
            str(core.repo_root() / process_launcher.PROCESS_LOG_DEFAULT_REL),
        )
    )
    base_report = {
        "ok": True,
        "readonly": True,
        "source": "process_event_log",
        "launch_implemented": process_launcher.LAUNCH_IMPLEMENTED,
        "launch_enabled": process_launcher.launch_gates_open(),
        "active_observed": 0,
        "total_requests": 0,
        "truncated": False,
        "invalid_records": 0,
        "processes": [],
    }
    if not path.is_file():
        return base_report

    size = path.stat().st_size
    start = max(0, size - safe_max_bytes)
    with path.open("rb") as handle:
        if start:
            handle.seek(start - 1)
            if handle.read(1) != b"\n":
                handle.readline()
        payload = handle.read(safe_max_bytes)

    latest: dict[str, dict[str, Any]] = {}
    request_ids_seen: set[str] = set()
    selected_request_ids: set[str] = set()
    # Bounded server-side-only path used to read the supervisor heartbeat
    # file for liveness derivation -- never included in the compact row
    # returned to the browser (matches the existing policy of never exposing
    # stdout_path/stderr_path either).
    status_paths: dict[str, str] = {}
    invalid_records = 0
    for raw_line in reversed(payload.splitlines()):
        try:
            event = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            invalid_records += 1
            continue
        if not isinstance(event, Mapping):
            invalid_records += 1
            continue
        request_id = str(event.get("request_id") or "").strip()[:256]
        if not request_id:
            invalid_records += 1
            continue
        request_ids_seen.add(request_id)
        if request_id not in selected_request_ids:
            if len(selected_request_ids) >= safe_limit:
                continue
            selected_request_ids.add(request_id)
        compact: dict[str, Any] = {}
        for key in _PROCESS_RUN_FIELDS:
            value = event.get(key)
            if value is None:
                continue
            if isinstance(value, str):
                compact[key] = value[:500]
            elif isinstance(value, (bool, int, float)):
                compact[key] = value
        compact.update(_compact_reasoning_effort(event))
        existing = latest.get(request_id) or {}
        ai_infra = _compact_ai_infra(event)
        merged_ai_infra = None
        if ai_infra:
            merged_ai_infra = _merge_ai_infra(
                ai_infra,
                existing.get("ai_infra_context"),
            )
        row = {**compact, **existing, "request_id": request_id}
        if merged_ai_infra is not None:
            row["ai_infra_context"] = merged_ai_infra
        latest[request_id] = row
        raw_status_path = event.get("supervisor_status_path")
        if (
            isinstance(raw_status_path, str)
            and raw_status_path
            and request_id not in status_paths
        ):
            status_paths[request_id] = raw_status_path[:1024]

    rows = sorted(
        latest.values(),
        key=lambda row: str(row.get("timestamp") or row.get("finished_at") or row.get("started_at") or ""),
        reverse=True,
    )
    active_observed = 0
    for row in rows:
        status_path_raw = status_paths.get(str(row.get("request_id") or ""))
        if row.get("state") in process_launcher.FINALIZATION_PENDING_STATES:
            # The supervisor exited by design; only the finalizer's own
            # heartbeat can show this request is still being worked on.
            if status_path_raw:
                row.update(_finalizing_liveness_fields(row, status_path_raw))
            continue
        # Liveness describes an active process lease.  A clean terminal row
        # (for example ``review_ready``) is expected to have no live PID or
        # heartbeat owner; deriving liveness for it mislabeled successful
        # completion as ``lost`` in the dashboard/workforce telemetry.
        if row.get("state") not in process_launcher.ACTIVE_PROCESS_STATES:
            continue
        if status_path_raw:
            liveness_fields = _process_liveness_fields(row, status_path_raw)
            if liveness_fields:
                row.update(liveness_fields)
        try:
            pid = int(row.get("pid") or 0)
            alive = bool(pid and process_launcher._pid_matches(pid, row.get("pid_start_ticks")))
        except (TypeError, ValueError, OSError):
            alive = False
        row["process_alive"] = alive
        if alive:
            active_observed += 1
        else:
            row["observed_state"] = "not_running"

    byte_window_truncated = bool(start)
    return {
        **base_report,
        "active_observed": active_observed,
        "total_requests": len(request_ids_seen),
        "scanned_count": len(request_ids_seen),
        "returned_count": len(rows),
        "limit": safe_limit,
        "truncated": byte_window_truncated,
        "read_bounds": _read_bound_metadata(
            "process_event_log",
            configured_limit=safe_limit,
            returned_count=len(rows),
            scanned_count=len(request_ids_seen),
            authoritative_count="unknown" if byte_window_truncated else len(request_ids_seen),
            truncated=byte_window_truncated,
        ),
        "invalid_records": invalid_records,
        "processes": rows,
    }


def exact_status_counts(repo_root: Path | str | None = None) -> dict[str, int]:
    """Exact per-canonical-status totals across the whole canonical queue.

    Reads only the narrow ``(archived_at, status, worker_status)`` columns
    from the AIWorkHub-owned canonical SQLite task table -- never
    ``card_json``, and never a row/list payload -- so a bucket (e.g.
    ``finished``) holding many thousands of cards is still counted exactly
    instead of being capped at ``DEFAULT_TASK_LIMIT``. Uses
    ``task_store.canonical_status`` -- the same precedence dashboard.js
    renders -- and never imports ``AITools/taskdb.py`` or
    ``AITools/taskctl.py``: this repository's own dev-ops queue is not the
    data source for an arbitrary attached repository. A pure ``SELECT``:
    never inserts, updates, or deletes. Raises
    ``task_store.StorageNotReadyError`` when canonical storage is not yet
    verified-ready; callers must check readiness first and never fall back.
    """
    counts = task_store.exact_status_counts(repo_root or _default_repo_root())
    return {status: int(counts.get(status, 0)) for status in ALL_CANONICAL_STATUSES}


def _default_repo_root() -> Path:
    """Resolve the active repository root the same way the MCP child was
    spawned or switched, never a fixed path relative to this package's own
    install location.

    ``core.repo_root`` is the process-wide repository authority.  In a
    repo-neutral manager child it also honors the atomic in-process switch
    override.  Resolving independently from cwd here made dashboard snapshots
    keep reading the repository from which the process originally started
    after the manager had switched to another repository.
    """
    return core.repo_root()


# NF-2026-03145: the last result of each decision-count method, one entry per
# method (so at most two entries, each a small dict), keyed by the change mark
# read BEFORE computing. A repository switch changes the mark's db path, so two
# repositories never see each other's counts. Only a successful computation is
# stored, and a caller always gets a deep copy.
_DECISION_MEMO_EVENTS = ("accept_review", "reject_review", "archived", "superseded")
_DECISION_MEMO_LOCK = Lock()
_DECISION_MEMO: dict[str, tuple[Any, Any]] = {}


def _decision_change_mark(repo_root: Path | str | None) -> tuple[Any, ...] | None:
    """The mark of the decision rows, or ``None`` when it cannot be read."""
    try:
        return task_store.aggregate_change_mark(repo_root, _DECISION_MEMO_EVENTS)
    except (task_store.TaskStoreError, sqlite3.Error, OSError, ValueError):
        return None


def _decision_memo_value(name: str, key: Any, compute: Callable[[], Any]) -> Any:
    """Serve ``name``'s memoized value for ``key`` or compute and store it."""
    with _DECISION_MEMO_LOCK:
        entry = _DECISION_MEMO.get(name)
        if entry is not None and entry[0] == key:
            return copy.deepcopy(entry[1])
    value = compute()  # outside the lock: it is a database read
    with _DECISION_MEMO_LOCK:
        _DECISION_MEMO[name] = (key, value)
    return copy.deepcopy(value)


class DashboardProvider:
    """Adapter over the canonical AIWorkHub task_store plus the package's
    existing read-only process/cost/collision providers."""

    def __init__(
        self,
        *,
        repo_root: Path | str | None = None,
        task_limit: int = DEFAULT_TASK_LIMIT,
        stale_processing_hours: float = completion_inbox.DEFAULT_STALE_PROCESSING_HOURS,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else _default_repo_root()
        self.task_limit = max(1, min(int(task_limit), completion_inbox.MAX_LIMIT))
        self.stale_processing_hours = max(0.0, float(stale_processing_hours))
        # One explicit read scope serves exactly one dashboard snapshot.
        # Several independent parallel readers need the same full cards/ledger;
        # single-flight them here instead of decoding the canonical queue and
        # running its SQLite readiness checks once per consumer.  This cache is
        # the scope clears it on exit, so a later refresh always gets fresh
        # canonical data even when its caller reuses this provider instance.
        self._snapshot_scope_lock = Lock()
        self._snapshot_cache_lock = Lock()
        self._snapshot_cache: dict[str, Future[Any]] = {}
        self._snapshot_cache_stats: dict[str, int] = {"hit": 0, "miss": 0}
        self._snapshot_cache_active = False

    @contextmanager
    def snapshot_read_scope(self):
        """Share heavy inputs only within one completed dashboard read set."""
        # A provider is normally request-local. If a custom caller reuses one
        # concurrently, serialize only that provider's snapshots rather than
        # leaking one refresh's canonical projection into another.
        with self._snapshot_scope_lock:
            with self._snapshot_cache_lock:
                self._snapshot_cache.clear()
                self._snapshot_cache_active = True
            try:
                yield
            finally:
                with self._snapshot_cache_lock:
                    self._snapshot_cache_active = False
                    self._snapshot_cache.clear()

    def snapshot_cache_stats(self) -> dict[str, int]:
        with self._snapshot_cache_lock:
            return dict(self._snapshot_cache_stats)

    def _snapshot_once(self, key: str, loader: Callable[[], Any]) -> Any:
        with self._snapshot_cache_lock:
            cache_active = self._snapshot_cache_active
            if cache_active:
                future = self._snapshot_cache.get(key)
                owner = future is None
                if future is None:
                    future = Future()
                    self._snapshot_cache[key] = future
                    self._snapshot_cache_stats["miss"] += 1
                else:
                    self._snapshot_cache_stats["hit"] += 1
            else:
                future = None
                owner = False
        if not cache_active:
            return loader()
        assert future is not None
        if owner:
            try:
                future.set_result(loader())
            except BaseException as exc:
                future.set_exception(exc)
        return future.result()

    def _task_cards(self) -> tuple[dict[str, Any], ...]:
        # Summary projection, never the decoded card_json: the NeedFix,
        # roadmap, Plan-DAG and workforce panels this snapshot feeds read only
        # the columns and paths task_store.TASK_SUMMARY_PROJECTION carries
        # (NF-2026-02114). A panel needing a whole card fetches that row only.
        return self._snapshot_once(
            "task_cards",
            lambda: tuple(
                task_store.list_task_cards(
                    self.repo_root,
                    limit=TASK_CARD_SNAPSHOT_LIMIT,
                    projection=task_store.TASK_SUMMARY_PROJECTION,
                )
            ),
        )

    def _cost_ledger(self, *, include_tasks: bool) -> dict[str, Any]:
        return self._snapshot_once(
            f"cost_ledger:{include_tasks}",
            lambda: self._shared_cost_ledger(include_tasks=include_tasks),
        )

    def _shared_cost_ledger(self, *, include_tasks: bool) -> dict[str, Any]:
        # The dashboard only reads the ledger, so it explicitly opts in to the
        # memoized one with read-only nested sections instead of a per-call
        # deepcopy (NF-2026-02274).  Top-level keys stay a private plain dict;
        # every other caller keeps the default independent mutable copy.
        # persist=True: a fresh reader process with unchanged inputs serves
        # the fingerprint-keyed persisted ledger instead of a full rebuild
        # (NF-2026-02346).
        return cost_ledger.build_cost_ledger(
            repo_root=self.repo_root,
            include_tasks=include_tasks,
            shared_read_only=True,
            persist=True,
        )

    def get_storage_readiness(self) -> task_store.StorageReadiness:
        """Verified registry/database authority readiness for the active
        repository -- never directory existence alone. Every dashboard read
        path below must check this before touching the canonical DB.
        The PRAGMA quick_check integrity scan belongs to the MCP server or
        doctor, not the dashboard read path, so this uses the lite mode."""
        return task_store.storage_readiness(self.repo_root, integrity_check=False)

    def _task_rows(self, status: str) -> tuple[dict[str, Any], ...]:
        # Narrow canonical row columns, never a decoded card. The task
        # collections, completion inbox and collision report all need the
        # same active rows: one table scan per status per read set instead of
        # one per consumer (NF-2026-00633).
        return self._snapshot_once(
            f"task_rows:{status}",
            lambda: tuple(
                task_store.list_tasks(self.repo_root, status=status, limit=self.task_limit)
            ),
        )

    def list_tasks(self, status: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self._task_rows(status)]

    # NF-2026-02505: task detail is read-only, so a cold quick_check verdict
    # is scanned in the background instead of blocking the request.
    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with task_store.read_only_readiness():
            return task_store.get_task(self.repo_root, task_id)

    def get_task_events(self, task_id: str) -> list[dict[str, Any]]:
        with task_store.read_only_readiness():
            return task_store.get_task_events(self.repo_root, task_id)

    def get_completion_inbox(self) -> dict[str, Any]:
        review_rows = self.list_tasks("review")
        processing_rows = self.list_tasks("processing")
        stale_rows: list[dict[str, Any]] = []
        stale_after = self.stale_processing_hours * 3600.0
        now = time.time()
        for row in processing_rows:
            raw = str(row.get("updated_at") or row.get("started_at") or "").replace("Z", "+00:00")
            try:
                age = now - datetime.fromisoformat(raw).timestamp()
            except (TypeError, ValueError):
                continue
            if age >= stale_after:
                stale_rows.append(row)
        return {
            "review_queue": review_rows,
            "stale_processing": stale_rows,
            "runner_mismatch_warnings": [],
            "latest_validation_facts": [],
            "read_errors": [],
        }

    def get_cost_ledger(self) -> dict[str, Any]:
        # Reuse the canonical union ledger exposed through Task MCP. Task
        # cards alone omit retry/terminal usage and can produce a false-zero
        # dashboard while measured launch records exist.
        with self._snapshot_cache_lock:
            include_tasks = not self._snapshot_cache_active
        result = dict(self._cost_ledger(include_tasks=include_tasks))
        result["tasks"] = []
        result["schema_id"] = "aiworkhub.dashboard.canonical_cost_ledger.v1"
        result["read_bounds"] = _read_bound_metadata(
            "cost_ledger.tasks",
            configured_limit=0,
            returned_count=0,
            scanned_count=0,
            authoritative_count="aggregate_only",
            cache_stats=self.snapshot_cache_stats(),
        )
        return result

    def get_collision_report(self) -> dict[str, Any]:
        active: list[dict[str, Any]] = []
        for status in ACTIVE_STATUSES:
            active.extend(self._task_rows(status))
        owners_by_path: dict[str, list[str]] = defaultdict(list)
        # Only active cards reserve write scope. Decode exactly those cards in
        # one batch instead of indexing the full-history card window, whose
        # archived/superseded rows are never rendered here (NF-2026-00633).
        cards_by_id = task_store.get_tasks(
            self.repo_root,
            [str(row.get("task_id") or "") for row in active if row.get("task_id")],
        )
        for row in active:
            task_id = str(row.get("task_id") or "")
            card = cards_by_id.get(task_id) or {}
            for path in card.get("allowed_writes") or []:
                normalized = str(path).strip()
                if normalized and task_id not in owners_by_path[normalized]:
                    owners_by_path[normalized].append(task_id)
        collisions = [
            {"path": path, "task_ids": owners}
            for path, owners in sorted(owners_by_path.items())
            if len(owners) > 1
        ]
        return {
            "collision_free": not collisions,
            "active_cards": len(active),
            "collision_count": len(collisions),
            "file_collisions": collisions,
        }

    def get_agent_processes(self) -> dict[str, Any]:
        return read_process_runs(limit=DEFAULT_SNAPSHOT_PROCESS_LIMIT)

    def get_kpi_processes(self) -> dict[str, Any]:
        """Larger bounded history used only for aggregate KPI projections.

        Raw rows are never returned as a second browser payload; the snapshot
        exposes only the bounded aggregates and their truncation metadata.
        """
        return read_process_runs(
            limit=DEFAULT_KPI_HISTORY_PROCESS_LIMIT,
            max_bytes=MAX_KPI_HISTORY_LOG_BYTES,
        )

    def get_exact_status_counts(self) -> dict[str, int]:
        """Exact per-status totals across the whole canonical queue (see
        ``exact_status_counts``) -- independent of ``task_limit``, never a
        per-row payload."""
        return exact_status_counts(self.repo_root)

    def get_manager_decision_counts(self) -> dict[str, int]:
        """Exact explicit accept/reject totals from canonical task events.

        Counts decision EVENTS across every topic, including reviewer
        children. Kept exactly as-is because ``outcome_counts`` and the KPI
        headline are defined on it; see ``get_work_card_decision_counts`` for
        the per-distinct-work-card series.
        """
        mark = _decision_change_mark(self.repo_root)
        if mark is None:
            return task_store.manager_decision_counts(self.repo_root)
        # No tasks row is read and a joined terminal_review row is always older
        # than its decision, so (db path, per-event high-water marks) is the key.
        return _decision_memo_value(
            "manager",
            mark[:2],
            partial(task_store.manager_decision_counts, self.repo_root),
        )

    def get_work_card_decision_counts(self) -> dict[str, Any]:
        """Latest review decision per DISTINCT card, split by population.

        Returns one bounded aggregate row set -- never task rows -- so a
        dashboard refresh stays small. Three populations are reported
        separately and never summed into one work-card figure:

        * ``work_cards``       -- delivered work (topic not in
          ``WORK_CARD_EXCLUDED_TOPICS``)
        * ``reviewer_children`` -- ``topic='quality_review'``, the reviewer
          lifecycle
        * ``unknown_topic_cards`` -- a decision whose ``tasks`` row is gone,
          so its population cannot be established; never silently counted as
          work.

        ``work_card_events`` repeats the work-card population under the OLD
        per-event rule so the payload carries the inflation factor itself.

        Decision semantics match ``task_store.latest_manager_decisions``: an
        ``archived``/``superseded`` row counts as a rejection only when its
        durable reason is a ``reject_review:`` disposition; other lifecycle
        archival is not a quality judgment.
        """
        readiness = task_store.storage_readiness(self.repo_root)
        if not getattr(readiness, "ready", False):
            return {
                "measured": False,
                "reason": str(getattr(readiness, "reason", "storage_not_ready")),
            }
        # The population is read from ``tasks``, so the whole mark is the key.
        mark = _decision_change_mark(self.repo_root)
        if mark is None:
            return self._compute_work_card_decision_counts()
        return _decision_memo_value(
            "work_card", mark, self._compute_work_card_decision_counts
        )

    def _compute_work_card_decision_counts(self) -> dict[str, Any]:
        """Run the two aggregate statements of ``get_work_card_decision_counts``."""
        conn = sqlite_readonly.connect_readonly(
            task_store.canonical_db_path(self.repo_root)
        )
        try:
            conn.row_factory = None
            card_rows = conn.execute(
                _WORK_CARD_DECISION_CARD_SQL,
                (WORK_CARD_DECISION_EVENT_LIMIT, WORK_CARD_EXCLUDED_TOPICS[0]),
            ).fetchall()
            event_rows = conn.execute(
                _WORK_CARD_DECISION_EVENT_SQL,
                (WORK_CARD_DECISION_EVENT_LIMIT, WORK_CARD_EXCLUDED_TOPICS[0]),
            ).fetchall()
        finally:
            conn.close()
        populations = {
            "work_card": "work_cards",
            "reviewer_child": "reviewer_children",
            "unknown_topic": "unknown_topic_cards",
        }
        result: dict[str, Any] = {
            "measured": True,
            "decision_event_limit": WORK_CARD_DECISION_EVENT_LIMIT,
            "work_cards": {"accepted": 0, "rejected": 0},
            "reviewer_children": {"accepted": 0, "rejected": 0},
            "unknown_topic_cards": {"accepted": 0, "rejected": 0},
            "work_card_events": {"accepted": 0, "rejected": 0},
        }
        for population, accepted, rejected in card_rows:
            key = populations.get(str(population))
            if key is not None:
                result[key] = {
                    "accepted": int(accepted or 0),
                    "rejected": int(rejected or 0),
                }
        for population, accepted, rejected in event_rows:
            if str(population) == "work_card":
                result["work_card_events"] = {
                    "accepted": int(accepted or 0),
                    "rejected": int(rejected or 0),
                }
        return result

    def get_history_series(self) -> dict[str, Any]:
        """Bounded canonical-store history for a charts page.

        ``kpi_analytics`` is computed over the live process report, so its own
        window reports 37 observed runs and ``truncated: true`` while the
        canonical store holds 6,232 terminal outcomes over 43 days. This read
        goes to the store instead, keyed on the logical change mark of the
        rows it aggregates (NF-2026-02737) -- never the DB/WAL file stamps,
        which every worker write moves -- and recomputes at most once per
        ``DASHBOARD_MIN_RECOMPUTE_SECONDS`` while those rows keep changing.
        """
        return history_series.build_history_series(
            self.repo_root,
            persist=True,
            min_recompute_seconds=history_series.DASHBOARD_MIN_RECOMPUTE_SECONDS,
        )

    def get_needfix_snapshot(self) -> dict[str, Any]:
        """NeedFix view derived from this dashboard snapshot's task cards."""
        task_cards = self._task_cards()
        return _build_needfix_snapshot(
            self.repo_root,
            task_cards_snapshot=task_cards,
            task_cards_snapshot_complete=(
                len(task_cards) < TASK_CARD_SNAPSHOT_LIMIT
            ),
        )

    def get_roadmap_snapshot(self) -> dict[str, Any]:
        """Roadmap view joined to this dashboard snapshot's task cards."""
        task_cards = self._task_cards()
        return _build_roadmap_snapshot(
            task_cards_snapshot=task_cards,
            task_cards_snapshot_complete=(
                len(task_cards) < TASK_CARD_SNAPSHOT_LIMIT
            ),
        )

    def get_adapter_readiness(self) -> dict[str, Any]:
        """Read-only worker-adapter readiness (never exposes any secret)."""
        # The preflight's scope: in the fenced reader an unfinished Claude auth
        # probe reads ``probing`` here too (NF-2026-02338).
        scope = getattr(repo_policy, "nonblocking_provider_probes", None)
        with scope() if callable(scope) else nullcontext():
            return deepseek_credentials.adapter_readiness(repo=self.repo_root)

    def get_environment_preflight(self) -> dict[str, Any]:
        """Unified repository, policy, Source Graph and provider readiness."""
        return self._snapshot_once("environment_preflight", self._nonblocking_preflight)

    def _nonblocking_preflight(self) -> dict[str, Any]:
        # Provider probes (``opencode models``) and the finalization probe are
        # served from their background-refreshed caches; a never-probed one
        # reads ``probing`` and never blocks the snapshot (NF-2026-02274).
        scope = getattr(repo_policy, "nonblocking_provider_probes", None)
        with scope() if callable(scope) else nullcontext():
            return repo_policy.build_preflight(self.repo_root)

    def get_workforce_catalog(self) -> dict[str, Any]:
        """Configured workforce joined to bounded canonical process evidence."""
        process_report = read_process_runs(limit=DEFAULT_PROCESS_LIMIT)
        ledger = self._cost_ledger(include_tasks=False)
        return workforce_catalog.build_catalog(
            self.repo_root,
            cards=list(self._task_cards()),
            process_rows=process_report.get("processes") or [],
            usage_rows=list(ledger.get("tasks") or [])[:DEFAULT_PROCESS_LIMIT],
            preflight=self.get_environment_preflight(),
            cost_per_accepted_outcome=ledger.get("cost_per_accepted_outcome") or {},
        )

    def get_callback_bridge_health(self) -> dict[str, Any]:
        """Read-only, redacted-safe callback bridge health: bound/unbound
        task counts and per-state outbox counts, sourced from the canonical
        AIWorkHub task_store -- never ``AITools/taskdb.py``. Never exposes a
        full origin_thread_id."""
        return task_store.callback_bridge_health(self.repo_root)

    def get_task_plan(self) -> dict[str, Any]:
        """Read-only Plan-DAG projection from the summary-projected cards."""
        cards = list(self._task_cards())
        return {
            "ok": True,
            "schema_id": "aiworkhub.task_plan_snapshot.v1",
            **task_plan.build_snapshot(cards),
        }

    def get_development_rules_projection_input(self) -> Any | None:
        api = _load_development_rules_api()
        if api is None:
            raise RuntimeError("development_rules_unavailable")
        path = self.repo_root / _DEVELOPMENT_RULES_MANIFEST_RELPATH
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return None
        # Repository configuration is expected to stay tiny.  Bound the read
        # before parsing so a corrupt or replaced file cannot make a dashboard
        # refresh materialize an arbitrary amount of data.
        if len(data) > 2 * 1024 * 1024:
            raise RuntimeError("development_rules_manifest_too_large")
        return {"manifest": api.parse_manifest_bytes(data)}

    def development_rules_manifest_absent(self) -> bool:
        """Whether an empty rules input means "there is no manifest file".

        ``get_development_rules_projection_input`` returns None for exactly
        that and the projection layer sees only the None, which a test or
        another provider returns for other reasons. Asked only after a None, so
        the dashboard can say "No manifest" for a repository that has none
        without claiming it of a provider that never said so.
        """

        return not (self.repo_root / _DEVELOPMENT_RULES_MANIFEST_RELPATH).exists()

    def get_skills_projection_input(self) -> Any | None:
        api = _load_skill_registry_api()
        if api is None:
            raise RuntimeError("skill_registry_unavailable")
        store = _load_skill_registry_store()
        if store is None:
            return api.SkillRegistry()
        # Load the durable store, but never let an absent, empty or unreadable
        # skills database fail a dashboard refresh: degrade to an empty registry
        # so a repository with no skills renders a clean, empty panel.
        try:
            registry = store.load_registry(self.repo_root)
        except Exception:  # noqa: BLE001 - a bad store must never break the dashboard
            return api.SkillRegistry()
        payload: dict[str, Any] = {"registry": registry}
        coverage = getattr(store, "skill_coverage", None)
        if callable(coverage):
            # The eight rendered rows are not the measured registry population.
            try:
                measured = coverage(self.repo_root)
            except Exception as exc:  # noqa: BLE001 - unavailable is never measured zero
                measured = {
                    "measured": False,
                    "unavailable_reason": f"skill_coverage_failed:{type(exc).__name__}",
                }
            object.__setattr__(registry, "_dashboard_skill_coverage", measured)
        # Preserve an absent database or selection-receipt table as unavailable
        # evidence. The store's bounded reader intentionally returns [] for both
        # absence and a measured empty table, so inspect only the durable store's
        # own path/schema before asking it for the bounded receipt page.
        db_path_fn = getattr(store, "_db_path", None)
        connect_readonly = getattr(store, "connect_readonly", None)
        durable_receipt_table = False
        if callable(db_path_fn) and callable(connect_readonly):
            try:
                db_path = db_path_fn(self.repo_root)
                if not db_path.exists():
                    return registry
                conn = connect_readonly(db_path)
                try:
                    receipt_table = conn.execute(
                        "SELECT 1 FROM sqlite_master "
                        "WHERE type = 'table' AND name = 'skill_selection_receipts'"
                    ).fetchone()
                finally:
                    conn.close()
                if receipt_table is None:
                    return registry
                durable_receipt_table = True
            except Exception:  # noqa: BLE001 - unavailable evidence stays unavailable
                return registry
        # Each durable row records the packet a card/request received. It is one
        # shared selection/injection measurement, not two independent outcomes.
        try:
            receipts = store.list_selections(
                self.repo_root, limit=_PROJECTION_LIST_LIMIT
            )
        except Exception:  # noqa: BLE001 - a bad receipt row must not break a refresh
            return registry
        if durable_receipt_table and not receipts:
            object.__setattr__(registry, "_dashboard_durable_selection_injection", [])
            object.__setattr__(
                registry, "_dashboard_durable_selection_injection_denominator", 0
            )
            return registry
        payload["selection_injection_receipts"] = receipts
        payload["selection_injection_denominator"] = (
            len(receipts) if len(receipts) < _PROJECTION_LIST_LIMIT else "unknown"
        )
        return payload

    def get_skill_ownership_rows(self) -> dict[str, Any] | None:
        """FULL-ownership-only per-record read behind the Skills window.

        NF-2026-01399. The Skills panel could say only "0 injectable · 2
        accepted · 2 actors", which answers none of the questions an owner
        asks: which skills exist, what each one does, why it is not reaching
        workers, and how often and when each was actually injected. Every
        number below is read from the skills store's OWN bounded readers --
        the same ``list_records``/``list_selections``/``injection_counts`` that
        ``manager_skill_tools.usage`` calls -- so the window and the manager
        report cannot give two answers to one question. Read-only: nothing here
        writes, activates or retires anything.

        ``list_records`` carries the STORED lifecycle. ``load_registry`` serves
        the EFFECTIVE one, because it adopts an ``active`` record whose own
        evidence no longer meets the activation rule in force as ``proposed``.
        Both are reported, and the demotion is asked of the store's own
        ``activation_supported`` predicate rather than restated here.

        The summary snapshot never calls this (see ``_skill_ownership_rows``),
        so the dashboard's refresh hot path pays nothing for it.
        """
        store = _load_skill_registry_store()
        if store is None:
            return None
        try:
            # One row past the bound is read for the sole purpose of learning
            # whether there IS more, which is what ``truncated`` discloses.
            stored = store.list_records(
                self.repo_root, limit=_SKILL_RECORD_ROW_LIMIT + 1
            )
            receipts = store.list_selections(self.repo_root)
            injected = store.injection_counts(self.repo_root)
        except (store.SkillStoreError, sqlite3.Error, OSError):
            # Only the store's OWN failure modes degrade the window. A
            # ``TypeError``/``AttributeError`` here means one of these three
            # reader signatures no longer matches this call site, and a blanket
            # ``except`` would report that broken reader as a repository with no
            # skills. It propagates to ``_skill_ownership_rows``, which
            # discloses the cause instead of swallowing it.
            return None
        usage: dict[str, dict[str, Any]] = {}
        injected_cards: set[str] = set()
        for receipt in receipts:
            if not isinstance(receipt, Mapping):
                continue
            # ``created_at`` is this store's own UTC ISO-8601 stamp, so the
            # lexicographic maximum IS the chronological one; no parse needed.
            created = str(receipt.get("created_at") or "")
            task_id = str(receipt.get("task_id") or "")
            listed = [
                row for row in receipt.get("skills") or () if isinstance(row, Mapping)
            ]
            injected_count = _bounded_int(receipt.get("injected_count"))
            if injected_count > 0 and task_id:
                # Card-level, and honest at that level: this card received SOME
                # skill, which is exactly what "cards that received a skill"
                # counts.
                injected_cards.add(task_id)
            # Per skill is a different question. ``injected_count`` says HOW
            # MANY of the listed skills the packet carried, never WHICH, so it
            # can be credited to a NAMED skill only when the whole receipt was
            # injected. A partially injected receipt advances nobody's
            # ``injection_count`` or ``last_injected_at`` rather than inventing
            # a use for a skill the worker may never have seen.
            whole_receipt_injected = injected_count >= len(listed) > 0
            for row in listed:
                key = f"{row.get('identity')}@{row.get('version')}"
                entry = usage.setdefault(
                    key,
                    {
                        "selection_count": 0,
                        "last_selected_at": "",
                        "injection_count": 0,
                        "last_injected_at": "",
                    },
                )
                entry["selection_count"] += 1
                if created > entry["last_selected_at"]:
                    entry["last_selected_at"] = created
                if whole_receipt_injected:
                    entry["injection_count"] += 1
                    if created > entry["last_injected_at"]:
                        entry["last_injected_at"] = created
        rows: list[dict[str, Any]] = []
        for record in stored[:_SKILL_RECORD_ROW_LIMIT]:
            key = f"{record.identity}@{record.version}"
            counts = injected.get(key) or {}
            measured = usage.get(key) or {}
            lifecycle = record.lifecycle_state.value
            rows.append(
                {
                    "record": record,
                    "stored_lifecycle": lifecycle,
                    # The demotion targets ACTIVE and nothing else.
                    # ``activation_supported`` is an EVIDENCE predicate, and a
                    # retired or proposed record fails it for reasons that say
                    # nothing about what selection would serve; asking it of
                    # every lifecycle reported a retired record as proposed.
                    "effective_lifecycle": (
                        lifecycle
                        if lifecycle != "active" or store.activation_supported(record)
                        else "proposed"
                    ),
                    "injected_cards": _bounded_int(counts.get("injected_cards")),
                    "injection_count": _bounded_int(measured.get("injection_count")),
                    "last_injected_at": str(measured.get("last_injected_at") or ""),
                    "selection_count": _bounded_int(measured.get("selection_count")),
                    "last_selected_at": str(measured.get("last_selected_at") or ""),
                }
            )
        return {
            "rows": rows,
            "truncated": len(stored) > _SKILL_RECORD_ROW_LIMIT,
            "injected_card_count": len(injected_cards),
        }

    def get_tool_recipes_projection_input(self) -> Any | None:
        api = _load_tool_recipes_api()
        if api is None:
            raise RuntimeError("tool_recipes_unavailable")
        store = _load_tool_recipes_store()
        if store is None:
            return {"registry": api.RecipeRegistry(())}
        # Load the durable store, but never let an absent, empty or unreadable
        # recipe database fail a dashboard refresh: degrade to an empty registry
        # so a repository with no registered recipes renders a clean, empty
        # panel.  The panel may still read ``no_sample`` -- but that is now a
        # measured fact about the store, not this method handing the projection
        # an empty list and the projection reporting that the list is empty.
        try:
            registry = store.load_registry(self.repo_root)
        except Exception:  # noqa: BLE001 - a bad store must never break the dashboard
            return {"registry": api.RecipeRegistry(())}
        # The registry alone could never flip the invocation/cache/context
        # sections: the projection reads them from a ``receipts`` key that this
        # method never produced, so "no evidence" was structural rather than
        # measured.  The receipts are carried here alongside the registry --
        # bounded by the store's own read, with the EXACT total counted
        # separately so a bounded list can never be mistaken for the total.
        payload: dict[str, Any] = {"registry": registry}
        try:
            receipts = store.list_receipts(
                self.repo_root, limit=_PROJECTION_LIST_LIMIT
            )
            receipt_total = store.receipt_count(self.repo_root)
        except Exception:  # noqa: BLE001 - a bad receipt row must not break a refresh
            return payload
        # Absent means "no evidence exists", which is what ``no_sample`` says.
        # An empty list would instead claim a measured zero on a store that may
        # simply predate the receipt table, so the key is omitted entirely.
        if receipts:
            payload["receipts"] = receipts
            payload["receipt_count"] = receipt_total
            # Cache eligibility is a property of the RECIPE, but the projection
            # can only look it up in a registry bounded for DISPLAY. A receipt
            # naming the 12th registered recipe would then be unanswerable for
            # a reason that has nothing to do with the evidence, so the exact
            # manifests these receipts name are carried alongside them.
            payload["receipt_recipes"] = self._recipes_for_receipts(
                registry, receipts
            )
        # Usage is carried whether or not receipts exist, and that asymmetry is
        # the point. ``receipts`` answers "did anything run"; usage answers
        # "which of the registered recipes did, and how many DISTINCT verified
        # actors used each". A populated registry with no receipts is not an
        # absent measurement -- it is the measured fact that every registered
        # recipe is unused, which the panel must be able to say out loud.
        try:
            usage = store.usage_by_recipe(
                self.repo_root, limit=store.MAX_USAGE_LIMIT
            )
            totals = dict(store.actor_totals(self.repo_root))
            # The used/unused split is computed HERE, where both collections are
            # unbounded, and not in the projection, which only ever sees a
            # registry capped for display. A usage row can also name a manifest
            # that is no longer stored -- a receipt outlives the version it
            # records -- so membership is tested rather than inferred from the
            # two lengths: five used recipes plus one whose manifest is gone is
            # five used, not six, and the projection cannot know that.
            registered = {(recipe.id, recipe.version) for recipe in registry}
            used = {
                (row["recipe_id"], row["version"])
                for row in usage
                if isinstance(row, Mapping)
            }
            totals["registered_count"] = len(registered)
            totals["used_count"] = len(used & registered)
            totals["unregistered_used_count"] = len(used - registered)
            payload["usage"] = usage
            payload["usage_totals"] = totals
        except Exception:  # noqa: BLE001 - a bad usage read must not break a refresh
            payload.pop("usage", None)
            payload.pop("usage_totals", None)
        return payload

    @staticmethod
    def _recipes_for_receipts(registry: Any, receipts: list[Any]) -> list[Any]:
        """Return the distinct manifests ``receipts`` name, skipping any unknown."""
        resolved: list[Any] = []
        seen: set[tuple[str, str]] = set()
        for receipt in receipts:
            if not isinstance(receipt, Mapping):
                continue
            recipe_id = receipt.get("recipe_id")
            version = receipt.get("recipe_version")
            if not isinstance(recipe_id, str) or not recipe_id:
                continue
            key = (recipe_id, version if isinstance(version, str) else "")
            if key in seen:
                continue
            seen.add(key)
            try:
                resolved.append(registry.get(recipe_id, key[1] or None))
            except Exception:  # noqa: BLE001 - a receipt may outlive its manifest
                continue
        return resolved


def _normalize_task_rows(
    value: Any,
    status: str,
    *,
    limit: int = DEFAULT_TASK_LIMIT,
) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise DashboardReadError(f"task list ({status}) returned a non-list")
    rows: list[dict[str, Any]] = []
    safe_limit = max(0, min(int(limit), DEFAULT_TASK_LIMIT))
    iterator = iter(value)
    while len(rows) < safe_limit:
        try:
            raw = next(iterator)
        except StopIteration:
            break
        if not isinstance(raw, Mapping):
            continue
        task_id = str(raw.get("task_id") or "").strip()
        if not task_id:
            continue
        row = dict(raw)
        row["task_id"] = task_id
        row["status"] = str(raw.get("status") or status).strip().lower()
        row["topic"] = str(raw.get("topic") or "unknown").strip()
        row["runner"] = str(raw.get("runner") or "unassigned").strip()
        # Carry archived_at so the dashboard can mark archived rows
        archived_at = str(raw.get("archived_at") or "").strip()
        if archived_at:
            row["archived_at"] = archived_at
        rows.append(row)
    return rows


def _safe_read(
    source: str,
    operation: Callable[[], Any],
    errors: list[dict[str, str]],
    fallback: Any,
) -> Any:
    try:
        return operation()
    except Exception as exc:  # noqa: BLE001 - each provider must degrade independently
        errors.append({
            "source": source,
            "kind": type(exc).__name__,
            "message": _bounded_text(exc),
        })
        return fallback


def _merge_inbox_facts(
    task_groups: dict[str, list[dict[str, Any]]],
    inbox: Mapping[str, Any],
) -> None:
    rows_by_id = {
        row["task_id"]: row
        for rows in task_groups.values()
        for row in rows
        if row.get("task_id")
    }

    enrichments: list[Any] = []
    enrichments.extend(inbox.get("latest_validation_facts") or [])
    enrichments.extend(inbox.get("review_queue") or [])
    for fact in enrichments:
        if not isinstance(fact, Mapping):
            continue
        target = rows_by_id.get(str(fact.get("task_id") or ""))
        if target is None:
            continue
        for key, value in fact.items():
            if key not in {"task_id", "lifecycle_state"} and value not in (None, ""):
                target[key] = value


def _build_dimension_summary(
    task_groups: Mapping[str, list[dict[str, Any]]],
    dimension: str,
    stale_ids: set[str],
) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "name": "",
            "total": 0,
            "pending": 0,
            "processing": 0,
            "review": 0,
            "blocked": 0,
            "stale": 0,
        }
    )
    for status in ACTIVE_STATUSES:
        for task in task_groups.get(status, []):
            name = str(task.get(dimension) or "unknown").strip() or "unknown"
            bucket = buckets[name]
            bucket["name"] = name
            bucket["total"] += 1
            bucket[status] += 1
            if task.get("task_id") in stale_ids:
                bucket["stale"] += 1
    return sorted(buckets.values(), key=lambda item: (-item["total"], item["name"].lower()))


def _cost_totals(ledger: Mapping[str, Any] | None) -> dict[str, Any]:
    totals = {
        "available": bool(ledger),
        "records": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
        "cost_known_records": 0,
        "cost_unknown_records": 0,
        "tokens_with_unknown_cost": 0,
        "usage_observed_records": 0,
        "usage_unknown_records": 0,
    }
    if not ledger:
        return totals
    by_runner = (ledger.get("aggregates") or {}).get("by_runner") or {}
    if not isinstance(by_runner, Mapping):
        return totals
    for bucket in by_runner.values():
        if not isinstance(bucket, Mapping):
            continue
        totals["records"] += _bounded_int(bucket.get("records"))
        totals["input_tokens"] += _bounded_int(bucket.get("input_tokens"))
        totals["output_tokens"] += _bounded_int(bucket.get("output_tokens"))
        totals["total_tokens"] += _bounded_int(bucket.get("total_tokens"))
        cost = _bounded_nonnegative_float(bucket.get("cost_usd"))
        if cost is not None:
            totals["cost_usd"] += cost
        totals["cost_known_records"] += _bounded_int(
            bucket.get("cost_known_records")
        )
        totals["cost_unknown_records"] += _bounded_int(
            bucket.get("cost_unknown_records")
        )
        totals["tokens_with_unknown_cost"] += _bounded_int(
            bucket.get("tokens_with_unknown_cost")
        )
        totals["usage_observed_records"] += _bounded_int(
            bucket.get("usage_observed_records")
        )
        totals["usage_unknown_records"] += _bounded_int(
            bucket.get("usage_unknown_records")
        )
    totals["cost_usd"] = round(totals["cost_usd"], 6)
    totals["cost_complete"] = totals["cost_unknown_records"] == 0
    totals["usage_complete"] = (
        totals["records"] > 0
        and totals["usage_unknown_records"] == 0
        and totals["usage_observed_records"] == totals["records"]
    )
    return totals


def _projection_string(value: Any, limit: int = _PROJECTION_TEXT_LIMIT) -> str | None:
    if not isinstance(value, str):
        return None
    source = value.strip()
    body = source
    lowered = source.lower()
    if lowered.startswith("sha256:"):
        body = source[7:]
    elif lowered.startswith("0x"):
        body = source[2:]
    if body is not source and len(body) >= 32 and all(
        ch in "0123456789abcdefABCDEF" for ch in body
    ):
        compact = "".join(ch for ch in source if ch.isalnum())
        return compact[:_DIGEST_PREFIX_LEN] if compact else None
    text = _portable_text(value, max(int(limit), _DIGEST_PREFIX_LEN))
    stripped = text.strip()
    if len(stripped) >= 32 and all(ch in "0123456789abcdefABCDEF" for ch in stripped):
        return stripped[:_DIGEST_PREFIX_LEN]
    bounded = text[: max(0, int(limit))]
    return bounded or None


def _projection_count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _projection_denominator(value: Any) -> int | str:
    if value is None or value == "unknown":
        return "unknown"
    count = _projection_count(value)
    return "unknown" if count is None else count


def _digest_prefix(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    compact = "".join(ch for ch in value if ch.isalnum())
    if not compact:
        return None
    return compact[:_DIGEST_PREFIX_LEN]


def _is_digest_identity_field_name(name: str) -> bool:
    if not isinstance(name, str):
        return False
    normalized = _normalize_credential_field_name(name)
    if not normalized:
        return False
    compact = normalized.replace("_", "")
    if normalized in {"digest", "sha256", "recipe_digest"} or compact in {
        "digest",
        "sha256",
        "recipedigest",
    }:
        return True
    return normalized.endswith("_digest") or normalized.endswith("_sha256")


def _projection_shell(kind: str, state: str, ownership: str) -> dict[str, Any]:
    return {
        "schema_id": _PROJECTION_SCHEMA_IDS[kind],
        "state": state,
        "ownership": ownership,
        "availability": state,
    }


def _is_invocation_receipt(value: Any) -> bool:
    return (
        type(value).__name__ == "InvocationReceipt"
        and hasattr(value, "recipe_id")
        and hasattr(value, "recipe_version")
        and hasattr(value, "digest")
    )


def _invocation_receipt_mapping(value: Any) -> dict[str, Any]:
    item: dict[str, Any] = {}
    recipe_id = _projection_string(getattr(value, "recipe_id", None), 40)
    if recipe_id is not None:
        item["recipe_id"] = recipe_id
    version = _projection_string(getattr(value, "recipe_version", None), 40)
    if version is not None:
        item["recipe_version"] = version
    prefix = _digest_prefix(getattr(value, "digest", None))
    if prefix is not None:
        item["digest_prefix"] = prefix
    return item


def _bounded_projection_items(
    value: Any,
) -> tuple[list[dict[str, Any]], bool, int | str] | None:
    if not isinstance(value, list):
        return None
    raw_input_count = len(value)
    truncated = raw_input_count > _PROJECTION_LIST_LIMIT
    items: list[dict[str, Any]] = []
    validated = True
    inspected = 0
    iterator = iter(value)
    while inspected < _PROJECTION_LIST_LIMIT:
        try:
            raw = next(iterator)
        except StopIteration:
            break
        inspected += 1
        if _is_invocation_receipt(raw):
            raw = _invocation_receipt_mapping(raw)
        if not isinstance(raw, Mapping):
            validated = False
            continue
        item: dict[str, Any] = {}
        for key, field in raw.items():
            if not isinstance(key, str):
                continue
            name = _projection_string(key, 40)
            if name is None:
                continue
            if name == "cache_eligible" or key == "cache_eligible":
                continue
            if _is_credential_field_name(key) or _is_credential_field_name(name):
                item[name] = _CREDENTIAL_FIELD_REDACTION_MARKER
                continue
            if isinstance(field, bool):
                item[name] = field
            elif isinstance(field, int) and not isinstance(field, bool):
                if field >= 0:
                    item[name] = field
            elif isinstance(field, str):
                if _is_digest_identity_field_name(key) or _is_digest_identity_field_name(
                    name
                ):
                    text = _digest_prefix(field)
                else:
                    text = _projection_string(field)
                if text is not None:
                    item[name] = text
        if item:
            items.append(item)
        else:
            validated = False
    total_count: int | str = len(items) if validated and not truncated else "unknown"
    return items, truncated, total_count


def _bounded_count_fields(
    items: list[dict[str, Any]], total_count: int | str
) -> dict[str, Any]:
    fields: dict[str, Any] = {"returned_count": len(items)}
    if isinstance(total_count, int):
        counted = _projection_count(total_count)
        fields["count"] = counted if counted is not None else "unknown"
    else:
        fields["count"] = "unknown"
    return fields


# The package a trusted ``__len__`` must be defined in. Derived from this
# module's own name so it survives a rename or a vendoring, never a literal.
_PROJECTION_OWN_PACKAGE = __name__.partition(".")[0]


def _declared_length(value: Any) -> int | None:
    """Return a length cheap enough to ask for, or None.

    Two questions, and only both together make a length usable here. This one
    is cost: calling ``__len__`` runs the object's code, and a projection that
    must stay bounded cannot run a caller's arbitrary code to find out how big
    something is -- a ``__len__`` may issue a query, walk a directory, or drain
    the very iterator we are about to read. So this trusts exactly two kinds:
    the builtin ``list``/``tuple`` implementations, and a ``__len__`` this
    package defines, which we can read -- ``RecipeRegistry`` and
    ``SkillRegistry`` both return ``len`` of an already materialised tuple.

    The second question -- is the length TRUE -- is not asked here, because a
    cheap length can still be wrong. ``_bounded_primary_collection`` answers it
    by checking the number against the items its own bounded read saw.
    """

    type_len = getattr(type(value), "__len__", None)
    if type_len is None:
        return None
    owner = getattr(type_len, "__module__", "") or ""
    if not (
        type_len is list.__len__
        or type_len is tuple.__len__
        or owner.partition(".")[0] == _PROJECTION_OWN_PACKAGE
    ):
        return None
    try:
        length = len(value)
    except Exception:
        return None
    if isinstance(length, bool) or not isinstance(length, int) or length < 0:
        return None
    return length


def _bounded_primary_collection(
    value: Any,
) -> tuple[list[Any], bool, int | str] | None:
    """Return at most ``_PROJECTION_LIST_LIMIT`` items, and how many there are.

    The limit bounds the ITEMS read, not the count reported. It used to bound
    both: above the limit the count was always ``"unknown"`` -- even for a plain
    list, whose length had already been measured on the line above and was then
    discarded, and for a registry, whose authoritative ``__len__`` was never
    consulted because it is neither a list nor a tuple. The operator was told
    "there are recipes" and "I cannot tell you how many" about a store that
    could answer exactly and for free (NF-2026-00668).

    A declared length is used only when the bounded read agrees with it: the
    read saw exactly that many when the number fits under the limit, or filled
    the limit when it does not. A length that disagrees with the items it claims
    to describe is not a measurement, so the read's own count wins and an
    over-limit read with no trusted length stays ``"unknown"``. Nothing here
    reads past the bound: an object with no trusted length costs one extra
    ``next()`` to learn whether more exists, and an object with one costs none.
    """

    if value is None:
        return [], False, 0
    if isinstance(value, (str, bytes, bytearray, Mapping)):
        return None
    try:
        iterator = iter(value)
    except TypeError:
        return None
    declared = _declared_length(value)
    items: list[Any] = []
    while len(items) < _PROJECTION_LIST_LIMIT:
        try:
            items.append(next(iterator))
        except StopIteration:
            break
    observed = len(items)
    if declared is not None:
        # A trusted length already says whether there is more, so this path
        # never reads past the bound -- not even the one extra element the
        # probe below needs. It is used only if it agrees with what the read
        # just saw: either it fits under the limit and the read saw exactly
        # that many, or it exceeds the limit and the read filled the limit. A
        # number that contradicts the items it describes is discarded.
        if declared > _PROJECTION_LIST_LIMIT and observed == _PROJECTION_LIST_LIMIT:
            return items, True, declared
        if declared == observed:
            return items, False, declared
    truncated = False
    if observed == _PROJECTION_LIST_LIMIT:
        try:
            next(iterator)
        except StopIteration:
            truncated = False
        else:
            truncated = True
    total_count: int | str = "unknown" if truncated else observed
    return items, truncated, total_count


def _primary_count_fields(
    returned: int, total_count: int | str, truncated: bool
) -> dict[str, Any]:
    fields: dict[str, Any] = {"returned_count": returned, "truncated": truncated}
    if isinstance(total_count, int):
        counted = _projection_count(total_count)
        fields["count"] = counted if counted is not None else "unknown"
    else:
        fields["count"] = "unknown"
    return fields


def _cheap_projection(full: Mapping[str, Any]) -> dict[str, Any]:
    cheap: dict[str, Any] = {}
    for key, value in full.items():
        if key in _RICH_PROJECTION_KEYS:
            continue
        if isinstance(value, Mapping):
            nested = {
                nested_key: nested_value
                for nested_key, nested_value in value.items()
                if nested_key not in _RICH_PROJECTION_KEYS
            }
            cheap[key] = nested
        else:
            cheap[key] = value
    cheap["ownership"] = "summary"
    return cheap


_TOP_LEVEL_EVIDENCE_GOVERNING_KEYS = frozenset(
    {
        "state",
        "availability",
        "violation_evidence_state",
        "violation_count",
    }
)
_PRIMARY_COLLECTION_KEYS = frozenset(
    {"returned_count", "count", "registry_count", "lifecycle"}
)
_NESTED_EVIDENCE_GOVERNING_KEYS = frozenset(
    {"state", "count", "denominator", "returned_count"}
)
_RECEIPT_GOVERNED_SECTION_KEYS = frozenset({"cache", "context"})


def _mapping_has_rich_evidence(value: Any) -> bool:
    if not isinstance(value, Mapping):
        return False
    for key, field in value.items():
        if key in _RICH_PROJECTION_KEYS and isinstance(field, list) and field:
            return True
        if isinstance(field, Mapping) and _mapping_has_rich_evidence(field):
            return True
    return False


def _should_preserve_governing(key: str, section: Any) -> bool:
    if key not in _TOP_LEVEL_EVIDENCE_GOVERNING_KEYS and key not in _NESTED_EVIDENCE_GOVERNING_KEYS:
        return False
    return _mapping_has_rich_evidence(section)


_PLACEHOLDER_PROJECTION_STATES = frozenset(
    {"unavailable", "invalid", "not_wired", "no_sample", "unknown"}
)


def _nested_section_state(section: Any) -> str | None:
    if not isinstance(section, Mapping):
        return None
    state = section.get("state")
    return state if isinstance(state, str) else None


def _should_preserve_nested_section(
    prior: Any,
    current: Any,
    parent: Mapping[str, Any],
) -> bool:
    current_state = _nested_section_state(current)
    if current_state not in _PLACEHOLDER_PROJECTION_STATES:
        return False
    prior_state = _nested_section_state(prior)
    if prior_state == "measured":
        return True
    return prior_state == "unknown" and _mapping_has_rich_evidence(parent)


def _exact_empty_receipt_replacement(current: Any) -> bool:
    return isinstance(current, Mapping) and current.get("receipts") == []


def _should_preserve_receipt_governed_section(
    key: str,
    prior: Any,
    parent: Mapping[str, Any],
    current_parent: Mapping[str, Any],
) -> bool:
    if key not in _RECEIPT_GOVERNED_SECTION_KEYS:
        return False
    if _exact_empty_receipt_replacement(current_parent):
        return False
    if not _mapping_has_rich_evidence(parent):
        return False
    return _nested_section_state(prior) in {"measured", "unknown"}


def _merge_coding_foundation_projection(
    previous: Any,
    current: Any,
) -> dict[str, Any]:
    if not isinstance(current, Mapping) or not current:
        return dict(previous) if isinstance(previous, Mapping) else {}
    if (
        isinstance(previous, Mapping)
        and previous.get("ownership") == "full"
        and current.get("ownership") == "summary"
    ):
        if (
            _nested_section_state(previous) == "measured"
            and _nested_section_state(current) in _PLACEHOLDER_PROJECTION_STATES
        ):
            retained = dict(previous)
            retained["ownership"] = "full"
            return retained
        replace_empty_receipts = _exact_empty_receipt_replacement(current)
        merged = dict(previous)
        if replace_empty_receipts:
            merged.pop("receipts", None)
            merged.pop("receipts_truncated", None)
        for key, value in current.items():
            if key in _RICH_PROJECTION_KEYS:
                continue
            if key in _PRIMARY_COLLECTION_KEYS:
                merged[key] = value
                continue
            if (
                not replace_empty_receipts
                and key in _TOP_LEVEL_EVIDENCE_GOVERNING_KEYS
                and _should_preserve_governing(key, merged)
            ):
                continue
            if isinstance(value, Mapping):
                prior = merged.get(key)
                if isinstance(prior, Mapping):
                    if replace_empty_receipts and key in {
                        "invocation",
                        *_RECEIPT_GOVERNED_SECTION_KEYS,
                    }:
                        merged[key] = dict(value)
                        continue
                    if (
                        not replace_empty_receipts
                        and _should_preserve_receipt_governed_section(
                            key, prior, merged, current
                        )
                    ):
                        continue
                    if _should_preserve_nested_section(prior, value, merged):
                        continue
                    if _nested_section_state(value) in _PLACEHOLDER_PROJECTION_STATES:
                        merged[key] = dict(value)
                        continue
                    if not _mapping_has_rich_evidence(prior):
                        merged[key] = dict(value)
                        continue
                    nested = dict(prior)
                    for nested_key, nested_value in value.items():
                        if nested_key in _RICH_PROJECTION_KEYS:
                            continue
                        if isinstance(nested_value, Mapping) and not nested_value:
                            continue
                        if (
                            not replace_empty_receipts
                            and nested_key in _NESTED_EVIDENCE_GOVERNING_KEYS
                            and _should_preserve_governing(nested_key, prior)
                        ):
                            continue
                        nested[nested_key] = nested_value
                    merged[key] = nested
                    continue
                if not value:
                    continue
            merged[key] = value
        merged["ownership"] = "full"
        return merged
    return dict(current)


def _retain_coding_foundation_evidence(
    snapshot: dict[str, Any],
    previous: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(previous, Mapping):
        return snapshot
    for key in _CODING_FOUNDATION_KEYS:
        current = snapshot.get(key)
        prior = previous.get(key)
        if _is_storage_not_ready_projection(current) and isinstance(prior, Mapping):
            retained = dict(prior)
            retained["state"] = "unavailable"
            retained["availability"] = "unavailable"
            retained["reason"] = "storage_not_ready"
            snapshot[key] = retained
            continue
        snapshot[key] = _merge_coding_foundation_projection(prior, current)
    return snapshot


def _coding_foundation_snapshot_fields(
    foundation: Any, *, ownership: str
) -> dict[str, Any]:
    mapping = foundation if isinstance(foundation, Mapping) else {}
    fields: dict[str, Any] = {}
    for key in _CODING_FOUNDATION_KEYS:
        current = mapping.get(key)
        if isinstance(current, Mapping):
            fields[key] = dict(current)
            continue
        fields[key] = _projection_shell(key, "unknown", ownership)
    return fields


def _storage_not_ready_projection(kind: str, ownership: str = "full") -> dict[str, Any]:
    projected = _projection_shell(kind, "unavailable", ownership)
    projected["reason"] = "storage_not_ready"
    return projected


def _is_storage_not_ready_projection(value: Any) -> bool:
    return (
        isinstance(value, Mapping)
        and value.get("state") == "unavailable"
        and value.get("reason") == "storage_not_ready"
    )


def _provider_projection_input(provider: Any, attr: str) -> tuple[str, Any]:
    getter = getattr(provider, attr, None)
    if getter is None:
        return "not_wired", None
    if not callable(getter):
        return "invalid", None
    try:
        payload = getter()
    except Exception:
        return "unavailable", None
    if payload is None:
        return "no_sample", None
    return "present", payload


def _load_development_rules_api() -> Any | None:
    try:
        from aiworkhub import development_rules as module
    except ImportError:
        return None
    return module


def _load_skill_registry_api() -> Any | None:
    try:
        from aiworkhub import skill_registry as module
    except ImportError:
        return None
    return module


def _load_skill_registry_store() -> Any | None:
    try:
        from aiworkhub import skill_registry_store as module
    except ImportError:
        return None
    return module


def _load_skill_miner() -> Any | None:
    try:
        from aiworkhub import skill_miner as module
    except ImportError:
        return None
    return module


def _load_tool_recipes_api() -> Any | None:
    try:
        from aiworkhub import tool_recipes as module
    except ImportError:
        return None
    return module


def _load_tool_recipes_store() -> Any | None:
    try:
        from aiworkhub import tool_recipes_store as module
    except ImportError:
        return None
    return module


def _manifest_absent_projection(ownership: str) -> dict[str, Any]:
    """The shell state ``no_sample``, naming WHY there is no sample.

    A repository with no ``development_rules.json`` has measured nothing, and
    "No sample / No evidence" says that without saying that the owner can fix
    it. ``reason`` and ``manifest_path`` ride on the shell for both ownerships:
    the summary is the first paint, and first paint is where the card has to say
    "No manifest".
    """

    projected = _projection_shell("development_rules", "no_sample", ownership)
    projected["reason"] = "manifest_absent"
    projected["manifest_path"] = _DEVELOPMENT_RULES_MANIFEST_RELPATH
    return projected


def _development_rule_values(values: Any) -> str | None:
    """One bounded text for a tuple of identifiers/enums, or None when empty."""

    parts: list[str] = []
    for value in tuple(values or ())[:_PROJECTION_LIST_LIMIT]:
        text = getattr(value, "value", value)
        if isinstance(text, str) and text:
            parts.append(text)
    return _projection_string(", ".join(parts), 2 * _PROJECTION_TEXT_LIMIT)


def _development_rule_row(rule: Any, resolved_ids: Any) -> dict[str, Any] | None:
    """Flatten one declared rule to scalars.

    ``_bounded_projection_items`` keeps only str/int/bool fields, so the
    applicability tuples are joined into text HERE rather than silently
    dropped there. ``title`` is the rule's ``topic`` -- the manifest has no
    separate title. ``severity`` exists only on the two payloads that declare
    one; a rule without it is described by its ``kind`` and never given a
    default severity it did not state.
    """

    rule_id = _projection_string(getattr(rule, "id", None), 64)
    if rule_id is None:
        return None
    row: dict[str, Any] = {"id": rule_id}
    title = _projection_string(getattr(rule, "topic", None), _PROJECTION_TEXT_LIMIT)
    if title is not None:
        row["title"] = title
    kind = _projection_string(getattr(getattr(rule, "kind", None), "value", None), 40)
    if kind is not None:
        row["kind"] = kind
    payload = getattr(rule, "payload", None)
    severity = _projection_string(
        getattr(getattr(payload, "severity", None), "value", None), 16
    )
    if severity is not None:
        row["severity"] = severity
    applicability = getattr(rule, "applicability", None)
    for key, attr in (
        ("languages", "languages"),
        ("tasks", "tasks"),
        ("risks", "risk_levels"),
    ):
        text = _development_rule_values(getattr(applicability, attr, ()))
        if text is not None:
            row[key] = text
    for key, attr in (("allow_count", "allow"), ("forbid_count", "forbid")):
        count = _projection_count(len(getattr(rule, attr, ()) or ()))
        if count is not None:
            row[key] = count
    if resolved_ids is not None:
        row["applicable"] = rule_id in resolved_ids
    return row


def _development_rule_paths(rule: Any) -> str | None:
    """A rule's path selectors as one bounded text, or None when it has none.

    Kept apart from ``_development_rule_row`` because the bounded-items pass
    rewrites a ``/...`` run to a host-path placeholder; see
    ``_development_rules_full_fields`` for where it is attached.
    """

    selectors = getattr(getattr(rule, "applicability", None), "paths", ()) or ()
    parts = [
        selector
        for selector in tuple(selectors)[:_PROJECTION_LIST_LIMIT]
        if isinstance(selector, str) and selector
    ]
    text = ", ".join(parts)[: 2 * _PROJECTION_TEXT_LIMIT]
    return text or None


def _development_rule_boundary(name: str, boundary: Any) -> dict[str, Any] | None:
    if boundary is None:
        return None
    check: dict[str, Any] = {"id": name}
    scan_root = _projection_string(getattr(boundary, "scan_root", None), 120)
    if scan_root is not None:
        check["scan_root"] = scan_root
    for key, value in (
        ("pattern_count", len(getattr(boundary, "patterns", ()) or ())),
        ("current_total", getattr(boundary, "current_total", None)),
        ("reference_total", getattr(boundary, "reference_total", None)),
    ):
        count = _projection_count(value)
        if count is not None:
            check[key] = count
    return check


def _development_rules_full_fields(
    manifest: Any, resolved_ids: Any
) -> dict[str, Any]:
    """Per-rule rows and manifest facts: a FULL-ownership field and nothing else."""

    rules = tuple(getattr(manifest, "rules", ()) or ())
    total = len(rules)
    rows: list[dict[str, Any]] = []
    for rule in rules[:_SKILL_RECORD_ROW_LIMIT]:
        row = _development_rule_row(rule, resolved_ids)
        if row is None:
            continue
        # Each row is already scalar-bounded by _development_rule_row; the path
        # selector is a manifest-validated repo-relative glob attached here.
        paths = _development_rule_paths(rule)
        if paths is not None:
            row["paths"] = paths
        rows.append(row)
    fields: dict[str, Any] = {
        "rules": rows,
        # The total is the manifest's own count, not the length of the bounded
        # read: a list cut at the bound must not restate the bound as the total.
        "rules_total": total,
        "rules_truncated": total > len(rows),
        "manifest_path": _DEVELOPMENT_RULES_MANIFEST_RELPATH,
    }
    languages = [
        text
        for text in (
            _projection_string(value, 40)
            for value in tuple(getattr(manifest, "languages", ()) or ())[
                :_SKILL_RECORD_ROW_LIMIT
            ]
        )
        if text is not None
    ]
    fields["languages"] = languages
    fields["languages_total"] = len(getattr(manifest, "languages", ()) or ())
    checks = [
        check
        for check in (
            _development_rule_boundary(
                "os_dependency_boundary",
                getattr(manifest, "os_dependency_boundary", None),
            ),
            _development_rule_boundary(
                "single_definition_boundary",
                getattr(manifest, "single_definition_boundary", None),
            ),
        )
        if check is not None
    ]
    fields["quality_checks"] = checks
    return fields


def _project_development_rules(
    payload: Any,
    *,
    ownership: str,
    input_state: str,
    manifest_absent: bool = False,
) -> dict[str, Any]:
    if input_state != "present":
        # ``manifest_absent`` is the provider's own statement that the empty
        # input means "no manifest file", not merely "nothing to show"; a
        # provider that does not say so keeps the plain, unexplained shell.
        if input_state == "no_sample" and manifest_absent:
            return _manifest_absent_projection(ownership)
        return _projection_shell("development_rules", input_state, ownership)
    api = _load_development_rules_api()
    if api is None:
        return _projection_shell("development_rules", "unavailable", ownership)
    manifest_raw: Any = payload
    resolve_raw: Any = None
    has_violations = False
    violations_raw: Any = None
    if isinstance(payload, Mapping):
        if "manifest" in payload:
            manifest_raw = payload.get("manifest")
        resolve_raw = payload.get("resolve")
        has_violations = "violations" in payload
        violations_raw = payload.get("violations")
    if manifest_raw is None:
        return _projection_shell("development_rules", "no_sample", ownership)
    try:
        if hasattr(manifest_raw, "schema_version") and hasattr(manifest_raw, "rules"):
            manifest = manifest_raw
        else:
            manifest = api.parse_manifest(manifest_raw)
        digest = api.canonical_digest(manifest)
    except Exception:
        return _projection_shell("development_rules", "invalid", ownership)
    projected: dict[str, Any] = _projection_shell(
        "development_rules", "measured", ownership
    )
    projected["availability"] = "available"
    version = _projection_string(getattr(manifest, "schema_version", None), 32)
    if version is not None:
        projected["version"] = version
    prefix = _digest_prefix(digest)
    if prefix is not None:
        projected["digest_prefix"] = prefix
    declared = _projection_count(len(getattr(manifest, "rules", ())))
    if declared is not None:
        projected["declared_rule_count"] = declared
    resolve_kwargs: dict[str, Any] = {}
    if isinstance(resolve_raw, Mapping):
        for key in ("language", "path", "task", "risk"):
            value = resolve_raw.get(key)
            if isinstance(value, str) and value:
                resolve_kwargs[key] = value
    resolved_ids: frozenset[str] | None = None
    try:
        resolved = api.resolve(manifest, **resolve_kwargs)
        resolved_count = _projection_count(len(getattr(resolved, "rules", ())))
        if resolved_count is not None:
            projected["resolved_rule_count"] = resolved_count
        resolved_ids = frozenset(
            rule.id for rule in getattr(resolved, "rules", ())
        )
    except Exception:
        # A resolve that failed leaves ``applicable`` unstated on every row: an
        # unresolved set is not "nothing applies".
        resolved_ids = None
    if not has_violations:
        projected["violation_evidence_state"] = "no_sample"
    elif violations_raw is None or violations_raw == "unknown":
        projected["violation_evidence_state"] = "unknown"
    else:
        bounded = _bounded_projection_items(violations_raw)
        if bounded is None:
            projected["violation_evidence_state"] = "invalid"
        else:
            items, truncated, total_count = bounded
            projected["violation_evidence_state"] = "measured"
            counts = _bounded_count_fields(items, total_count)
            projected["returned_count"] = counts["returned_count"]
            projected["violation_count"] = counts["count"]
            if ownership == "full":
                projected["violations"] = items
                projected["violations_truncated"] = truncated
    if ownership == "full":
        projected.update(_development_rules_full_fields(manifest, resolved_ids))
    if ownership == "summary":
        return _cheap_projection(projected)
    return projected


def _skill_records(
    api: Any, payload: Any
) -> tuple[list[Any], bool, int | str] | None:
    if type(payload).__name__ == "SkillRegistry":
        raw_records: Any = payload
    elif hasattr(payload, "records") and callable(payload.records):
        records = payload.records()
        if not isinstance(records, list):
            return None
        raw_records = records
    elif isinstance(payload, list):
        raw_records = payload
    elif isinstance(payload, Mapping):
        raw_records = payload.get("records", payload.get("registry"))
        if raw_records is None:
            return [], False, 0
    else:
        return None
    bounded = _bounded_primary_collection(raw_records)
    if bounded is None:
        return None
    raw_items, truncated, total_count = bounded
    parsed: list[Any] = []
    for item in raw_items:
        if hasattr(item, "lifecycle_state") and hasattr(item, "identity"):
            parsed.append(item)
            continue
        if not isinstance(item, Mapping):
            return None
        parsed.append(api.SkillRecord.from_mapping(item))
    if truncated:
        # ``total_count`` is the registry's own count when the registry could be
        # asked and agreed with the read, and "unknown" otherwise. Restating
        # "unknown" here threw away the answer in the first case.
        return parsed, True, total_count
    return parsed, False, len(parsed)


def _evidence_section(
    payload: Mapping[str, Any] | None,
    key: str,
    denominator_key: str,
    *,
    ownership: str,
) -> dict[str, Any]:
    if payload is None or key not in payload:
        return {"state": "no_sample"}
    raw = payload.get(key)
    if raw is None or raw == "unknown":
        section: dict[str, Any] = {"state": "unknown", "denominator": "unknown"}
        if denominator_key in payload:
            section["denominator"] = _projection_denominator(payload.get(denominator_key))
        return section
    bounded = _bounded_projection_items(raw)
    if bounded is None:
        return {"state": "invalid"}
    items, truncated, total_count = bounded
    section = {"state": "measured", **_bounded_count_fields(items, total_count)}
    if denominator_key in payload:
        section["denominator"] = _projection_denominator(payload.get(denominator_key))
    else:
        section["denominator"] = "unknown"
    if ownership == "full":
        section["items"] = items
        section["truncated"] = truncated
    return section


def _skill_injectability(api: Any, record: Any) -> tuple[bool, str]:
    miner = _load_skill_miner()
    if miner is not None:
        return miner.injectability(record)
    lifecycle = getattr(getattr(record, "lifecycle_state", None), "value", "")
    if lifecycle == "retired":
        return False, "lifecycle_state_is_retired"
    if api.blocking_negative_evidence(record):
        return False, "unresolved_negative_evidence"
    actors = api.independent_accepted_evidence_count(record)
    if actors < 2:
        return False, "activation_evidence_below_two_distinct_actors"
    if lifecycle != "active":
        return False, "lifecycle_state_is_proposed_not_active"
    return True, ""


def _project_skill_adoption(api: Any, records: list[Any], *, truncated: bool) -> dict[str, Any]:
    if truncated:
        return {
            "injectable_count": "unknown",
            "accepted_evidence_count": "unknown",
            "distinct_actor_count": "unknown",
            "active_non_injectable_reason": "unknown",
            "active_non_injectable_reasons": [],
            "active_non_injectable_reasons_truncated": True,
        }
    injectable = 0
    accepted = 0
    actors: set[str] = set()
    active_reasons: list[str] = []
    for record in records:
        ok, reason = _skill_injectability(api, record)
        if ok:
            injectable += 1
        else:
            lifecycle = getattr(getattr(record, "lifecycle_state", None), "value", None)
            if lifecycle == "active" and reason:
                active_reasons.append(reason)
        accepted += api.independent_accepted_evidence_count(record)
        actors.update(api.independent_accepted_actor_ids(record))
    unique = sorted(set(active_reasons))
    bounded_reasons = unique[:_PROJECTION_LIST_LIMIT]
    return {
        "injectable_count": injectable,
        "accepted_evidence_count": accepted,
        "distinct_actor_count": len(actors),
        "active_non_injectable_reason": bounded_reasons[0] if len(unique) == 1 else "",
        "active_non_injectable_reasons": bounded_reasons,
        "active_non_injectable_reasons_truncated": len(unique) > len(bounded_reasons),
    }


_SKILL_ROW_SUMMARY_FIELDS = ("summary", "description")


def _skill_row_strings(values: Any, limit: int) -> list[str]:
    """Bounded, portable text for one row's list field.

    Both the item count and each item's length are bounded, and every string
    goes through ``_projection_string`` -- the same redaction and portability
    pass every other projected string takes. The row is owner-facing prose, so
    it is still only as trustworthy as that pass makes it.
    """

    items: list[str] = []
    for value in tuple(values or ())[:_PROJECTION_LIST_LIMIT]:
        text = _projection_string(value, limit)
        if text is not None:
            items.append(text)
    return items


def _skill_row_summary(record: Any) -> Any:
    """The record's own one-line description, if its schema carries one.

    ``SkillRecord`` has no such field today, so this reads whichever name the
    record actually exposes rather than inventing a sentence. A record with
    neither a procedure step nor a description reports nothing, and the window
    says so instead of printing a plausible-looking guess.
    """

    for field in _SKILL_ROW_SUMMARY_FIELDS:
        value = getattr(record, field, None)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _skill_row_vocabulary(record: Any) -> dict[str, Any]:
    """The declared selection vocabulary one record matches cards on."""

    return {
        "task_family": _projection_string(getattr(record, "task_family", None)) or "",
        "stage": _projection_string(getattr(record, "stage", None)) or "",
        "path_or_symbol": (
            _projection_string(getattr(record, "path_or_symbol", None)) or ""
        ),
        "risk": (
            _projection_string(getattr(getattr(record, "risk", None), "value", None), 16)
            or ""
        ),
        "triggers": _skill_row_strings(getattr(record, "triggers", ()), _PROJECTION_TEXT_LIMIT),
        "applicability": _skill_row_strings(
            getattr(record, "applicability", ()), _PROJECTION_TEXT_LIMIT
        ),
    }


def _skill_row_evidence(
    api: Any, record: Any
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """One record's evidence history: the last entries, and the full counts.

    ``evidence_by_outcome`` names every outcome in the vocabulary, zeros
    included, exactly as ``manager_skill_tools.usage`` reports it -- an absent
    key and a measured zero are different facts and the window must not have
    to guess which it is looking at.
    """

    stored = tuple(getattr(record, "evidence", ()) or ())
    counts = {outcome.value: 0 for outcome in api.EvidenceOutcome}
    for item in stored:
        outcome = getattr(getattr(item, "outcome", None), "value", None)
        if outcome in counts:
            counts[outcome] += 1
    items: list[dict[str, Any]] = []
    for item in stored[-_SKILL_ROW_EVIDENCE_LIMIT:]:
        row: dict[str, Any] = {
            "outcome": (
                _projection_string(
                    getattr(getattr(item, "outcome", None), "value", None), 16
                )
                or ""
            ),
            "actor_id": _projection_string(getattr(item, "actor_id", None)) or "",
            "source": _projection_string(getattr(item, "source", None)) or "",
            "note": (
                _projection_string(getattr(item, "note", None), _SKILL_ROW_TEXT_LIMIT)
                or ""
            ),
            "resolved": bool(getattr(item, "resolved", False)),
        }
        # Evidence entries carry no recorded-at column today. One is reported
        # only when the stored entry actually has it, never defaulted, because
        # a blank timestamp reads as "no record" and an invented one does not.
        stamp = _projection_string(getattr(item, "timestamp", None), 32)
        if stamp is not None:
            row["timestamp"] = stamp
        items.append(row)
    return items, counts


def _project_skill_row(api: Any, entry: Any) -> dict[str, Any] | None:
    """Project ONE stored record into the owner-facing Skills-window row.

    ``stored_lifecycle`` is what the row says; ``effective_lifecycle`` is what
    selection actually serves, because the store adopts an ``active`` record
    whose own evidence no longer meets the two-independent-actor rule as
    ``proposed``. Reporting only one of them is how a record can read as active
    while no worker could ever receive it.
    """

    if not isinstance(entry, Mapping):
        return None
    record = entry.get("record")
    identity = _projection_string(getattr(record, "identity", None))
    version = _projection_string(getattr(record, "version", None), 32)
    if identity is None or version is None:
        return None
    injectable, reason = _skill_injectability(api, record)
    steps = _skill_row_strings(
        getattr(record, "procedure_steps", ()), _SKILL_ROW_TEXT_LIMIT
    )
    history, by_outcome = _skill_row_evidence(api, record)
    # Bounded like every other row list, and by the same helper: the window
    # prints the LENGTH of this list as the actor count, so reading it unbounded
    # would state a count the rendered list cannot account for.
    actors = _skill_row_strings(
        api.independent_accepted_actor_ids(record), _PROJECTION_TEXT_LIMIT
    )
    what_it_does = steps[0] if steps else ""
    if not what_it_does:
        what_it_does = (
            _projection_string(_skill_row_summary(record), _SKILL_ROW_TEXT_LIMIT) or ""
        )
    return {
        "identity": identity,
        "version": version,
        # The miner writes every proposal it derives from card evidence under a
        # "mined." identity prefix, so this is read off the identity rather
        # than stored twice and allowed to disagree with it.
        "mined": identity.startswith("mined."),
        "stored_lifecycle": _projection_string(entry.get("stored_lifecycle"), 16) or "",
        "effective_lifecycle": (
            _projection_string(entry.get("effective_lifecycle"), 16) or ""
        ),
        "what_it_does": what_it_does,
        "procedure_steps": steps,
        "avoid_rules": _skill_row_strings(
            getattr(record, "avoid_rules", ()), _SKILL_ROW_TEXT_LIMIT
        ),
        "vocabulary": _skill_row_vocabulary(record),
        "injectable": bool(injectable),
        "injectable_reason": _projection_string(reason, 96) or "",
        "accepted_actor_ids": actors,
        "evidence_by_outcome": by_outcome,
        "evidence": history,
        "injection_count": _projection_count(entry.get("injection_count")) or 0,
        "injected_cards": _projection_count(entry.get("injected_cards")) or 0,
        "selection_count": _projection_count(entry.get("selection_count")) or 0,
        "last_selected_at": _projection_string(entry.get("last_selected_at"), 32) or "",
        "last_injected_at": _projection_string(entry.get("last_injected_at"), 32) or "",
    }


def _project_skill_rows(api: Any, material: Any) -> dict[str, Any] | None:
    """One projected row per stored record, bounded and disclosed.

    ``records`` is the only projected list bound by
    ``_SKILL_RECORD_ROW_LIMIT``; every other list in this projection keeps
    ``_PROJECTION_LIST_LIMIT``. Above the bound ``records_truncated`` says so
    and ``records_total`` stays ``"unknown"`` rather than publishing the page
    as the population.

    An entry this projection cannot read is SKIPPED, not fatal: one unreadable
    record is one missing row, never a missing window. The published rows are
    then no longer the whole page, so a skip is disclosed through the same two
    fields a truncation is rather than letting a short list read as a complete
    one.

    Returns ``None`` -- never an empty list -- when there is no material to
    read, so the window falls back to the aggregate line instead of reporting an
    unread store as a repository with no skills. A store that could not be read
    AT ALL is disclosed as ``records_state`` instead, because an unreadable
    store and an unread one are different facts.
    """

    if not isinstance(material, Mapping):
        return None
    raw_rows = material.get("rows")
    if not isinstance(raw_rows, list):
        reason = _projection_string(material.get("degraded_reason"), 180)
        if reason is not None:
            return {"records_state": "unreadable", "records_degraded_reason": reason}
        return None
    truncated = bool(material.get("truncated"))
    rows: list[dict[str, Any]] = []
    skipped = 0
    for entry in raw_rows[:_SKILL_RECORD_ROW_LIMIT]:
        row = _project_skill_row(api, entry)
        if row is None:
            skipped += 1
            continue
        rows.append(row)
    if skipped:
        # The rows below are no longer the whole page, so every number derived
        # from them is a lower bound and is published as one.
        truncated = True
    injected_cards = _projection_count(material.get("injected_card_count"))
    return {
        "records": rows,
        "records_total": "unknown" if truncated else len(rows),
        "records_truncated": truncated,
        "records_injected_card_count": (
            "unknown" if injected_cards is None else injected_cards
        ),
    }


def _project_skills(
    payload: Any,
    *,
    ownership: str,
    input_state: str,
    ownership_rows: Any = None,
) -> dict[str, Any]:
    if input_state != "present":
        return _projection_shell("skills", input_state, ownership)
    api = _load_skill_registry_api()
    if api is None:
        return _projection_shell("skills", "unavailable", ownership)
    try:
        parsed = _skill_records(api, payload)
    except Exception:
        return _projection_shell("skills", "invalid", ownership)
    if parsed is None:
        return _projection_shell("skills", "invalid", ownership)
    records, truncated, total_count = parsed
    mapping = payload if isinstance(payload, Mapping) else None
    selection_injection: dict[str, Any] | None = None
    selection: dict[str, Any] | None = None
    invocation: dict[str, Any] | None = None
    outcome: dict[str, Any] | None = None
    durable_receipts = getattr(payload, "_dashboard_durable_selection_injection", None)
    if mapping is not None:
        if "selection_injection_receipts" in mapping:
            selection_injection = _evidence_section(
                mapping,
                "selection_injection_receipts",
                "selection_injection_denominator",
                ownership=ownership,
            )
        selection = _evidence_section(
            mapping, "selections", "selection_denominator", ownership=ownership
        )
        invocation = _evidence_section(
            mapping, "invocations", "invocation_denominator", ownership=ownership
        )
        outcome = _evidence_section(
            mapping, "outcomes", "outcome_denominator", ownership=ownership
        )
    elif isinstance(durable_receipts, list):
        selection_injection = _evidence_section(
            {
                "selection_injection_receipts": durable_receipts,
                "selection_injection_denominator": getattr(
                    payload,
                    "_dashboard_durable_selection_injection_denominator",
                    len(durable_receipts),
                ),
            },
            "selection_injection_receipts",
            "selection_injection_denominator",
            ownership=ownership,
        )
    nested_measured = any(
        section is not None and section.get("state") == "measured"
        for section in (selection_injection, selection, invocation, outcome)
    )
    evidence = {
        "selection": selection if selection is not None else {"state": "no_sample"},
        "invocation": invocation if invocation is not None else {"state": "no_sample"},
        "outcome": outcome if outcome is not None else {"state": "no_sample"},
        "selection_injection": (
            selection_injection
            if selection_injection is not None
            else {"state": "unknown", "denominator": "unknown"}
        ),
    }
    # NF-2026-01399. The per-record rows are a FULL-ownership field and nothing
    # else: ``ownership_rows`` is only ever read for the full snapshot, so the
    # summary projection every refresh builds is byte-identical in keys and
    # aggregate values to what it was before this list existed.
    row_fields = (
        _project_skill_rows(api, ownership_rows) if ownership == "full" else None
    )
    if not records and not nested_measured:
        projected = _projection_shell("skills", "no_sample", ownership)
        projected.update(evidence)
        if row_fields is not None:
            projected.update(row_fields)
        if ownership == "summary":
            return _cheap_projection(projected)
        return projected
    projected = _projection_shell("skills", "measured", ownership)
    projected["availability"] = "available"
    projected.update(_primary_count_fields(len(records), total_count, truncated))
    if records and not truncated and total_count != "unknown":
        lifecycle = {"proposed": 0, "active": 0, "retired": 0}
        for record in records:
            state = getattr(getattr(record, "lifecycle_state", None), "value", None)
            if state in lifecycle:
                lifecycle[state] += 1
        projected["lifecycle"] = lifecycle
    projected.update(
        _project_skill_adoption(
            api, records, truncated=truncated or total_count == "unknown"
        )
    )
    registry = mapping.get("registry") if mapping is not None else payload
    coverage = getattr(registry, "_dashboard_skill_coverage", None)
    if isinstance(coverage, Mapping) and coverage.get("measured") is True:
        totals = coverage.get("skills")
        if isinstance(totals, Mapping) and totals.get("truncated") is False:
            for field, source in (
                ("injectable_count", "injectable"),
                ("accepted_evidence_count", "accepted_evidence_count"),
                ("distinct_actor_count", "distinct_actor_count"),
            ):
                value = totals.get(source)
                if type(value) is int and value >= 0:
                    projected[field] = value
    projected.update(evidence)
    if row_fields is not None:
        projected.update(row_fields)
    if ownership == "summary":
        return _cheap_projection(projected)
    return projected


def _recipe_registry(
    api: Any, payload: Any
) -> tuple[Any, bool, int | str] | None:
    if type(payload).__name__ == "RecipeRegistry":
        raw: Any = payload
    elif isinstance(payload, Mapping):
        raw = payload.get("registry", payload.get("recipes"))
        if raw is None:
            return api.RecipeRegistry(()), False, 0
    elif isinstance(payload, list):
        raw = payload
    else:
        return None
    if type(raw).__name__ != "RecipeRegistry" and not isinstance(raw, list):
        return None
    bounded = _bounded_primary_collection(raw)
    if bounded is None:
        return None
    items, truncated, total_count = bounded
    registry = api.RecipeRegistry(items)
    if truncated:
        # The bounded registry holds 8 recipes; the store holds ``total_count``
        # of them and said so. The panel reports both -- returned_count 8 and
        # count 15 -- rather than "available, quantity unknown".
        return registry, True, total_count
    return registry, False, len(registry)


def _unknown_section() -> dict[str, Any]:
    return {"state": "unknown", "denominator": "unknown"}


def _cache_decision_eligible(api: Any, registry: Any, raw: Any) -> bool | None:
    recipe_id: Any = None
    version: Any = None
    if _is_invocation_receipt(raw):
        recipe_id = getattr(raw, "recipe_id", None)
        version = getattr(raw, "recipe_version", None)
    elif isinstance(raw, Mapping):
        recipe_id = raw.get("recipe_id")
        version = raw.get("recipe_version", raw.get("version"))
    else:
        return None
    if not isinstance(recipe_id, str):
        return None
    recipe_version = version if isinstance(version, str) else None
    try:
        recipe = registry.get(recipe_id, recipe_version)
        decision = api.cache_eligibility(recipe)
    except Exception:
        return None
    eligible = getattr(decision, "eligible", None)
    return eligible if isinstance(eligible, bool) else None


def _measured_cache_decisions(
    api: Any,
    registry: Any,
    receipts_raw: Any,
    *,
    item_count: int,
    total_count: int | str,
    truncated: bool,
) -> list[bool] | None:
    if total_count == "unknown" or truncated:
        return None
    if total_count == 0 and item_count == 0:
        return []
    if not isinstance(receipts_raw, list):
        return None
    decisions: list[bool] = []
    inspected = 0
    for raw in receipts_raw:
        if inspected >= _PROJECTION_LIST_LIMIT:
            break
        inspected += 1
        eligible = _cache_decision_eligible(api, registry, raw)
        if eligible is None:
            return None
        decisions.append(eligible)
    if len(decisions) != item_count:
        return None
    return decisions


def _cache_decision_registry(api: Any, mapping: Any, fallback: Any) -> Any:
    """Return the registry cache decisions resolve against.

    ``fallback`` is the panel's registry, bounded to ``_PROJECTION_LIST_LIMIT``
    items for display. Cache eligibility is a property of the recipe, so a
    provider that carries the exact manifests its receipts name lets that
    display bound stop deciding whether the question is answerable at all. A
    provider that carries none is unchanged.
    """
    if not isinstance(mapping, Mapping):
        return fallback
    named = mapping.get("receipt_recipes")
    if not isinstance(named, list) or not named:
        return fallback
    try:
        return api.RecipeRegistry(named)
    except Exception:  # noqa: BLE001 - an unusable hint must not lose the fallback
        return fallback


def _project_recipe_usage(mapping: Any, *, ownership: str) -> dict[str, Any]:
    """Report whether the registered recipes are USED, not merely present.

    "Tool Recipes / 22 recipes / Measured" reported registry POPULATION. The
    word ``Measured`` was true of rows and silent about use: on this repository
    it stood over 22 registered recipes of which 7 had ever run, every one of
    those runs made by a verification agent exercising the plumbing, and not
    one of them attributable to anybody.

    So this section reports the split the count cannot: how many registered
    recipes have ever run, how many never have, and how many DISTINCT verified
    actors are behind the runs. ``unused_count`` is a first-class measurement
    here, not an omission -- a recipe nobody uses is the actionable state, and
    hiding it behind a green word is the defect the ``no_sample`` fix just
    removed from the sections above.

    ``unknown`` when the provider carried no usage (an older provider, or a
    store whose aggregation failed): a section that cannot measure says so
    rather than reporting a zero it did not read.
    """
    if not isinstance(mapping, Mapping):
        return _unknown_section()
    rows = mapping.get("usage")
    if not isinstance(rows, list):
        return _unknown_section()
    totals = mapping.get("usage_totals")
    if not isinstance(totals, Mapping):
        return _unknown_section()
    # The used/unused split is the provider's measurement, not this function's.
    # ``registry_count`` here is a count of manifests bounded for DISPLAY, and
    # a usage row can name a manifest no longer stored, so deriving the split
    # from the two lengths would over-count. The provider holds both
    # collections unbounded and tests membership; a provider that did not
    # supply the split leaves this section unknown rather than guessing it.
    declared_registered = _projection_count(totals.get("registered_count"))
    used = _projection_count(totals.get("used_count"))
    if declared_registered is None or used is None or used > declared_registered:
        return _unknown_section()
    section: dict[str, Any] = {
        "state": "measured",
        "registered_count": declared_registered,
        "used_count": used,
        "unused_count": declared_registered - used,
        "run_count": _projection_denominator(totals.get("runs")),
        "distinct_actor_count": _projection_denominator(totals.get("distinct_actors")),
        "attributed_run_count": _projection_denominator(totals.get("attributed_runs")),
        "unattributed_run_count": _projection_denominator(
            totals.get("unattributed_runs")
        ),
    }
    unregistered = _projection_count(totals.get("unregistered_used_count"))
    if unregistered:
        section["unregistered_used_count"] = unregistered
    if ownership == "full":
        section["items"] = rows[:_PROJECTION_LIST_LIMIT]
        section["truncated"] = len(rows) > _PROJECTION_LIST_LIMIT
    return section


def _conditional_recipe_ids() -> frozenset[str] | None:
    """The recipe ids ``manager_recipe_tools`` seeds per project, read-only.

    That module owns the conditional seed list, so the ids are READ off it
    rather than restated here and allowed to drift. A module this process
    cannot import leaves the origin ``"unknown"`` instead of reporting a
    conditional recipe as canonical: an unread list is not evidence of absence.
    """

    try:
        from aiworkhub import manager_recipe_tools
    except ImportError:
        return None
    seeded = getattr(manager_recipe_tools, "CONDITIONAL_RECIPES", None)
    if not isinstance(seeded, tuple):
        return None
    return frozenset(
        recipe.id for recipe in seeded if isinstance(getattr(recipe, "id", None), str)
    )


def _recipe_origin(recipe_id: str, conditional: frozenset[str] | None) -> str:
    """How one recipe reached the registry: mined, conditional or canonical.

    ``mined`` is read off the id prefix the miner writes, the same way a Skills
    row reads its own, so the two cannot be stored twice and disagree.
    """

    if recipe_id.startswith("mined."):
        return "mined"
    if conditional is None:
        return "unknown"
    return "conditional" if recipe_id in conditional else "canonical"


def _recipe_sequence(registry: Any) -> list[Any] | None:
    """The provider's manifests as a list, in the order the store returned them.

    ``list_recipes`` orders by ``(recipe_id, version)``, so this order is stable
    across refreshes. Deliberately NOT the registry ``_project_tool_recipes``
    bounds to eight items for the panel: a window listing the first eight of
    twenty-nine recipes would be a new way to hide the same thing.
    """

    if type(registry).__name__ == "RecipeRegistry":
        return list(registry)
    return list(registry) if isinstance(registry, list) else None


def _recipe_enum_text(value: Any) -> str:
    """One recipe enum field as owner-facing text, bounded like every other."""

    return _projection_string(getattr(value, "value", value), 32) or ""


def _recipe_exit_distribution(value: Any) -> dict[str, int]:
    """Bounded exit histogram for one manifest, in a deterministic cell order.

    ``completed:0`` and ``completed:1`` are different outcomes -- "the tool ran
    and said no" is evidence a recipe exists to produce -- so the labels the
    store composed are kept verbatim. Only the NUMBER of cells is bounded, and
    they are taken sorted so the bound falls in the same place every refresh
    rather than on whichever cells happened to be enumerated first.
    """

    if not isinstance(value, Mapping):
        return {}
    cells: dict[str, int] = {}
    for label, runs in sorted(value.items(), key=lambda cell: str(cell[0])):
        if len(cells) >= _PROJECTION_LIST_LIMIT:
            break
        text = _projection_string(label, 48)
        counted = _projection_count(runs)
        if text is not None and counted is not None:
            cells[text] = counted
    return cells


def _recipe_usage_fields(usage: Any) -> dict[str, Any] | None:
    """One ``usage_by_recipe`` row, or a measured zero when there is no row.

    ``usage_by_recipe`` emits a row only for a manifest with at least one
    receipt, by design: it reads the receipts table and knows nothing about what
    is registered. A registered recipe with no row has therefore run zero
    times, and the caller holding BOTH collections is the only one entitled to
    say so -- which is what ``never_used`` is.

    ``distinct_actors`` is carried as the store's own receipt-level COUNT. The
    store exposes no per-recipe actor LIST and the per-recipe counts cannot be
    summed into a repository total, so nothing is listed, summed or invented
    here. A row whose counts cannot be read yields ``None`` so the caller skips
    it and discloses the skip, rather than reading an unreadable count as zero.
    """

    if usage is None:
        return {
            "status": "never_used",
            "runs": 0,
            "distinct_actors": 0,
            "attributed_runs": 0,
            "unattributed_runs": 0,
            "first_run_at": "",
            "last_run_at": "",
            "exit_distribution": {},
        }
    if not isinstance(usage, Mapping):
        return None
    runs = _projection_count(usage.get("runs"))
    actors = _projection_count(usage.get("distinct_actors"))
    attributed = _projection_count(usage.get("attributed_runs"))
    unattributed = _projection_count(usage.get("unattributed_runs"))
    if runs is None or actors is None or attributed is None or unattributed is None:
        return None
    return {
        "status": "used",
        "runs": runs,
        "distinct_actors": actors,
        "attributed_runs": attributed,
        "unattributed_runs": unattributed,
        # Bounded with slack, deliberately. The store stamps
        # ``datetime.now(timezone.utc).isoformat()``, which is exactly 32
        # characters with microseconds and a UTC offset, so a 32-character
        # bound is correct only by coincidence: anything appended to that
        # format would silently truncate one moment into a different moment.
        "first_run_at": _projection_string(usage.get("first_run"), 40) or "",
        "last_run_at": _projection_string(usage.get("last_run"), 40) or "",
        "exit_distribution": _recipe_exit_distribution(usage.get("exit_distribution")),
    }


def _project_recipe_row(
    key: tuple[str, str],
    recipe: Any,
    usage: Any,
    conditional: frozenset[str] | None,
) -> dict[str, Any] | None:
    """Project ONE manifest identity joined with its run evidence.

    ``recipe`` is ``None`` for a usage row whose manifest the registry no longer
    holds -- a receipt outlives the version it records. Such a row is published
    with its contract fields EMPTY and the status ``unregistered`` rather than
    dropped: dropping it would silently remove runs the owner can already see
    in the aggregate line, and inventing a purpose for a manifest that is gone
    would be this projection describing something it cannot read.
    """

    identity = _projection_string(key[0], _SKILL_ROW_TEXT_LIMIT)
    version = _projection_string(key[1], 32)
    fields = _recipe_usage_fields(usage)
    if identity is None or version is None or fields is None:
        return None
    if recipe is None:
        fields["status"] = "unregistered"
    purpose = _projection_string(getattr(recipe, "purpose", None), _SKILL_ROW_TEXT_LIMIT)
    return {
        "id": identity,
        "version": version,
        "origin": _recipe_origin(key[0], conditional),
        "purpose": purpose or "",
        "task_kind": _recipe_enum_text(getattr(recipe, "task_kind", None)),
        "risk_class": _recipe_enum_text(getattr(recipe, "risk_class", None)),
        "platforms": _skill_row_strings(getattr(recipe, "platforms", ()), 32),
        **fields,
    }


def _project_recipe_rows(mapping: Any) -> dict[str, Any] | None:
    """One projected row per registered recipe, joined with its usage row.

    NF-2026-01424. The panel could say "29 recipes · 14 used · 132 runs" and
    nothing about WHICH recipe does what, how often each ran, by whom or when.
    These rows answer that, one per registered ``(recipe_id, version)`` in
    registry order, each joined with the usage row carrying the same identity.

    ``records`` is bounded by ``_SKILL_RECORD_ROW_LIMIT`` and discloses the
    bound exactly as the Skills window does: above it ``records_truncated`` is
    true and ``records_total`` stays ``"unknown"`` rather than publishing the
    page it read as the population. An entry this projection cannot read is
    SKIPPED and disclosed through those same two fields -- one unreadable row is
    one missing row, never a missing window.

    Returns ``None`` -- never an empty list -- when there is no registry, so the
    window falls back to the aggregate line instead of reporting an unread store
    as a repository with no recipes. A registry carried WITHOUT usage returns
    ``None`` for the same reason: the registry alone cannot say what ran, and
    zero-count rows built off an unread receipts table would report every
    registered recipe as never used. The aggregate line already says
    ``UNKNOWN usage`` for exactly that case.

    That usage guard is checked FIRST, before the registry is sequenced at all,
    because the no-usage path must also cost nothing. The summary panel bounds
    its own inspection to ``_PROJECTION_LIST_LIMIT`` items, and materialising
    the registry here only to discard it would read every element of a lazy
    provider for a window this payload cannot populate.
    """

    if not isinstance(mapping, Mapping):
        return None
    measured = mapping.get("usage")
    if not isinstance(measured, list):
        return None
    recipes = _recipe_sequence(mapping.get("registry", mapping.get("recipes")))
    if recipes is None:
        return None
    unreadable = 0
    usage_by_key: dict[tuple[str, str], Any] = {}
    for entry in measured:
        if isinstance(entry, Mapping):
            used_id = entry.get("recipe_id")
            used_version = entry.get("version")
            if isinstance(used_id, str) and isinstance(used_version, str):
                usage_by_key[(used_id, used_version)] = entry
                continue
        # A usage entry without a readable ``(recipe_id, version)`` can neither
        # be joined to a manifest nor published on its own, so it is skipped --
        # and COUNTED, because dropping measured runs without disclosing it is
        # the same silence the aggregate line already imposed.
        unreadable += 1
    # Registration is a property of the WHOLE registry, never of the page of
    # rows published below: a usage row naming a recipe registered beyond the
    # bound is bounded out, not relabelled ``unregistered``. Only a key absent
    # from the entire registry has actually lost its manifest.
    registered_keys: set[tuple[str, str]] = set()
    for registered in recipes:
        known_id = getattr(registered, "id", None)
        known_version = getattr(registered, "version", None)
        if isinstance(known_id, str) and isinstance(known_version, str):
            registered_keys.add((known_id, known_version))
    conditional = _conditional_recipe_ids()
    records: list[dict[str, Any]] = []
    truncated = len(recipes) > _SKILL_RECORD_ROW_LIMIT
    for recipe in recipes[:_SKILL_RECORD_ROW_LIMIT]:
        recipe_id = getattr(recipe, "id", None)
        version = getattr(recipe, "version", None)
        if not isinstance(recipe_id, str) or not isinstance(version, str):
            unreadable += 1
            continue
        key = (recipe_id, version)
        row = _project_recipe_row(key, recipe, usage_by_key.get(key), conditional)
        if row is None:
            unreadable += 1
            continue
        records.append(row)
    for orphan, entry in usage_by_key.items():
        if orphan in registered_keys:
            continue
        if len(records) >= _SKILL_RECORD_ROW_LIMIT:
            truncated = True
            break
        row = _project_recipe_row(orphan, None, entry, conditional)
        if row is None:
            unreadable += 1
            continue
        records.append(row)
    if unreadable:
        # The published rows are no longer everything this read covered, so
        # every number derived from them is a lower bound and is published as
        # one rather than letting a short list read as a complete one.
        truncated = True
    return {
        "records": records,
        "records_total": "unknown" if truncated else len(records),
        "records_truncated": truncated,
    }


def _project_tool_recipes(
    payload: Any,
    *,
    ownership: str,
    input_state: str,
) -> dict[str, Any]:
    if input_state != "present":
        return _projection_shell("tool_recipes", input_state, ownership)
    api = _load_tool_recipes_api()
    if api is None:
        return _projection_shell("tool_recipes", "unavailable", ownership)
    try:
        parsed = _recipe_registry(api, payload)
    except Exception:
        return _projection_shell("tool_recipes", "invalid", ownership)
    if parsed is None:
        return _projection_shell("tool_recipes", "invalid", ownership)
    registry, truncated, total_count = parsed
    registry_count = (
        _projection_count(total_count) if isinstance(total_count, int) else None
    )
    try:
        discovered = api.discover(registry)
        discovery_count = None if truncated else _projection_count(len(discovered))
    except Exception:
        discovery_count = None
    mapping = payload if isinstance(payload, Mapping) else None
    has_receipts = isinstance(mapping, Mapping) and "receipts" in mapping
    projected = _projection_shell("tool_recipes", "measured", ownership)
    projected["availability"] = "available"
    projected.update(_primary_count_fields(len(registry), total_count, truncated))
    if registry_count is not None:
        projected["registry_count"] = registry_count
    if discovery_count is not None:
        projected["discovery_count"] = discovery_count
    if not has_receipts:
        projected["invocation"] = {"state": "no_sample"}
        projected["cache"] = {"state": "no_sample"}
        projected["context"] = {"state": "no_sample"}
    else:
        receipts_raw = mapping.get("receipts") if mapping is not None else None
        if receipts_raw is None or receipts_raw == "unknown":
            projected["invocation"] = _unknown_section()
            projected["cache"] = _unknown_section()
            projected["context"] = _unknown_section()
        else:
            bounded = _bounded_projection_items(receipts_raw)
            if bounded is None:
                projected["invocation"] = {"state": "invalid"}
                projected["cache"] = {"state": "invalid"}
                projected["context"] = {"state": "invalid"}
            else:
                items, receipts_truncated, receipts_total = bounded
                # The store counts its own receipts exactly and says so; a list
                # already bounded at ``_PROJECTION_LIST_LIMIT`` cannot, and
                # reporting its length as the total would restate the bound as
                # a measurement. The declared total is used only when it agrees
                # with the bounded read -- a number smaller than what was just
                # read describes nothing (NF-2026-00668, for receipts).
                declared_receipts = (
                    _projection_count(mapping.get("receipt_count"))
                    if mapping is not None
                    else None
                )
                if declared_receipts is not None and declared_receipts >= len(items):
                    receipts_total = declared_receipts
                    receipts_truncated = declared_receipts > len(items)
                else:
                    declared_receipts = None
                projected["invocation"] = {
                    "state": "measured",
                    **_bounded_count_fields(items, receipts_total),
                }
                exact_empty = (
                    receipts_total == 0 and not items and not receipts_truncated
                )
                if exact_empty:
                    projected["cache"] = {
                        "state": "measured",
                        "eligible_count": 0,
                        "ineligible_count": 0,
                    }
                    projected["context"] = {"state": "measured", "receipt_count": 0}
                else:
                    # Resolve cache eligibility against the manifests the
                    # receipts actually name when the provider supplied them:
                    # ``registry`` is bounded for display, so a receipt for the
                    # 12th recipe would otherwise be unanswerable for a reason
                    # that has nothing to do with the evidence.
                    decisions = _measured_cache_decisions(
                        api,
                        _cache_decision_registry(api, mapping, registry),
                        receipts_raw,
                        item_count=len(items),
                        total_count=receipts_total,
                        truncated=receipts_truncated,
                    )
                    if decisions is None:
                        projected["cache"] = _unknown_section()
                    else:
                        projected["cache"] = {
                            "state": "measured",
                            "eligible_count": sum(1 for flag in decisions if flag),
                            "ineligible_count": sum(
                                1 for flag in decisions if not flag
                            ),
                        }
                        for item, flag in zip(items, decisions):
                            item["cache_eligible"] = flag
                    # ``context`` is the evidence denominator: how many runs
                    # the panel is speaking for. With the store's exact count
                    # in hand that is measured, not unknown; without it the
                    # bounded list cannot answer and says so.
                    projected["context"] = (
                        {"state": "measured", "receipt_count": declared_receipts}
                        if declared_receipts is not None
                        else _unknown_section()
                    )
                if ownership == "full":
                    projected["invocation"]["items"] = items
                    projected["invocation"]["truncated"] = receipts_truncated
                    projected["receipts"] = items
                    projected["receipts_truncated"] = receipts_truncated
    projected["usage"] = _project_recipe_usage(mapping, ownership=ownership)
    # NF-2026-01424. The per-recipe rows are a FULL-ownership field and nothing
    # else, exactly as the Skills window's are (NF-2026-01399). The summary
    # projection every refresh builds therefore stays byte-identical in keys and
    # aggregate values to what it was before this list existed: ``ownership``
    # gates the read, so ``_cheap_projection`` is never handed a key to strip.
    row_fields = _project_recipe_rows(mapping) if ownership == "full" else None
    if registry_count == 0 and not has_receipts:
        empty = _projection_shell("tool_recipes", "no_sample", ownership)
        empty["invocation"] = {"state": "no_sample"}
        empty["cache"] = {"state": "no_sample"}
        empty["context"] = {"state": "no_sample"}
        empty["usage"] = projected["usage"]
        if row_fields is not None:
            empty.update(row_fields)
        if ownership == "summary":
            return _cheap_projection(empty)
        return empty
    if row_fields is not None:
        projected.update(row_fields)
    if ownership == "summary":
        return _cheap_projection(projected)
    return projected


def _semantic_edit_coverage_projection(
    kpi: Any, *, ownership: str
) -> dict[str, Any]:
    if not isinstance(kpi, Mapping) or not kpi:
        projected = _projection_shell("semantic_edit_coverage", "unknown", ownership)
        projected["token_savings_available"] = False
        projected["cost_savings_available"] = False
        if ownership == "summary":
            return _cheap_projection(projected)
        return projected
    bounded = _projection_count(kpi.get("bounded_runs"))
    measured = _projection_count(kpi.get("measured_runs"))
    if bounded == 0:
        state = "no_sample"
    elif measured == 0:
        state = "unmeasured"
    else:
        state = "measured"
    projected = _projection_shell("semantic_edit_coverage", state, ownership)
    skip = {"schema_id", "state", "ownership", "availability"}
    for key, value in kpi.items():
        if key in skip or key in _RICH_PROJECTION_KEYS:
            continue
        if key == "adapters" and ownership != "full":
            continue
        projected[key] = value
    projected["token_savings_available"] = False
    projected["cost_savings_available"] = False
    if ownership == "summary":
        return _cheap_projection(projected)
    return projected


def _skill_ownership_rows(provider: Any) -> Any:
    """Read the per-record Skills-window material, for FULL ownership only.

    NF-2026-01399. Deliberately NOT folded into
    ``_provider_projection_input``: that reader is what every summary refresh
    calls for all three foundation panels, and the whole point of this hook is
    that a summary snapshot never pays for a per-record selection/injection
    read it will not render. A provider WITHOUT the hook yields ``None`` and the
    window then shows the aggregate line it showed before -- a previously
    correct answer rather than a measured zero invented from an unread store.

    A provider that RAISES is a different fact and is reported as one. The
    producer narrows its own store reads to the store's declared error types, so
    anything arriving here is a programming-level mismatch -- a reader signature
    that moved, an attribute that is gone -- and answering it with a bare
    ``None`` would present a broken reader as a repository with nothing to show.
    The cause is carried out as ``degraded_reason`` for the projection to
    disclose; the refresh itself still does not fail.
    """

    getter = getattr(provider, "get_skill_ownership_rows", None)
    if not callable(getter):
        return None
    try:
        return getter()
    except Exception as exc:  # noqa: BLE001 - the window degrades; the refresh does not fail
        return {"degraded_reason": f"{type(exc).__name__}: {exc}"}


def _coding_foundation_projections(
    provider: Any,
    *,
    ownership: str,
    semantic_edit_kpi: Any = None,
) -> dict[str, dict[str, Any]]:
    rules_state, rules_payload = _provider_projection_input(
        provider, "get_development_rules_projection_input"
    )
    skills_state, skills_payload = _provider_projection_input(
        provider, "get_skills_projection_input"
    )
    skills_rows = (
        _skill_ownership_rows(provider)
        if ownership == "full" and skills_state == "present"
        else None
    )
    recipes_state, recipes_payload = _provider_projection_input(
        provider, "get_tool_recipes_projection_input"
    )
    rules_absent = False
    if rules_state == "no_sample":
        absent_probe = getattr(provider, "development_rules_manifest_absent", None)
        if callable(absent_probe):
            try:
                rules_absent = absent_probe() is True
            except Exception:  # noqa: BLE001 - an unanswered probe leaves plain no_sample
                rules_absent = False
    return {
        "development_rules": _project_development_rules(
            rules_payload,
            ownership=ownership,
            input_state=rules_state,
            manifest_absent=rules_absent,
        ),
        "skills": _project_skills(
            skills_payload,
            ownership=ownership,
            input_state=skills_state,
            ownership_rows=skills_rows,
        ),
        "tool_recipes": _project_tool_recipes(
            recipes_payload, ownership=ownership, input_state=recipes_state
        ),
        "semantic_edit_coverage": _semantic_edit_coverage_projection(
            semantic_edit_kpi, ownership=ownership
        ),
    }


# ---------------------------------------------------------------------------
# Work-card outcome accounting
#
# ``outcome_counts.accepted``/``rejected`` come from
# ``task_store.manager_decision_counts``, which counts decision EVENTS across
# EVERY topic.  Two distortions follow from that, and both were measured on
# the canonical store:
#
#   1. Reviewer-child tasks (``topic='quality_review'``) are machine
#      lifecycle, not delivered work, yet their accept_review rows land in the
#      same numerator.  529 of the 870 recorded accepts -- 60.8% -- are
#      reviewer children.  When those children stopped being closed with
#      accept_review, the published acceptance figure fell off a cliff while
#      real delivery was unchanged.
#   2. One card rejected N times contributes N data points.  On the canonical
#      store 2,621 work-card reject events came from 805 distinct rejected
#      cards -- a 3.3x multiplier on the denominator of a "quality" rate.
#
# ``work_card_outcomes`` is the corrected series: one vote per distinct card,
# reviewer children reported separately rather than mixed in.  It never
# renames or renumbers ``outcome_counts``; it names that field's distortion
# so a reader cannot mistake one for the other.
# ---------------------------------------------------------------------------


def _decision_series(
    accepted: Any,
    rejected: Any,
    *,
    counting_unit: str,
) -> dict[str, Any]:
    """One decision series with its denominator and rate stated explicitly.

    ``acceptance_rate`` is ``None`` -- never ``0.0`` -- when nothing was
    decided, and ``acceptance_rate_available`` says which of the two it is.
    A zero rate and an absent rate are different facts.
    """
    accepted_count = _bounded_int(accepted)
    rejected_count = _bounded_int(rejected)
    decided = accepted_count + rejected_count
    return {
        "accepted": accepted_count,
        "rejected": rejected_count,
        "decided": decided,
        "counting_unit": counting_unit,
        "acceptance_rate": (
            round(100.0 * accepted_count / decided, 2) if decided else None
        ),
        "acceptance_rate_available": decided > 0,
    }


def _work_card_outcomes_unmeasured(
    reason: str,
    *,
    event_counted_outcomes: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Unmeasured work-card outcomes: unknown, explicitly not zero.

    Every count is ``None`` rather than ``0`` so an unavailable provider, a
    failed read or unready storage can never render as "no work was
    ``absent_metrics_are_unknown_not_zero`` contract.  The distorted fields
    are still named with their current values, so a reader can see what the
    dashboard is showing even when the corrected series is unavailable.
    """
    return {
        "schema_id": WORK_CARD_OUTCOMES_SCHEMA_ID,
        "measured": False,
        "reason": str(reason or "unknown"),
        "absent_metrics_are_unknown_not_zero": True,
        "excluded_topics": list(WORK_CARD_EXCLUDED_TOPICS),
        "work_cards": {
            "accepted": None,
            "rejected": None,
            "decided": None,
            "counting_unit": "distinct_card_latest_decision",
            "acceptance_rate": None,
            "acceptance_rate_available": False,
        },
        "reviewer_children": {
            "accepted": None,
            "rejected": None,
            "decided": None,
            "counting_unit": "distinct_card_latest_decision",
            "acceptance_rate": None,
            "acceptance_rate_available": False,
        },
        "unknown_topic_cards": {
            "accepted": None,
            "rejected": None,
            "decided": None,
            "counting_unit": "distinct_card_latest_decision",
            "acceptance_rate": None,
            "acceptance_rate_available": False,
        },
        "work_card_events": {
            "accepted": None,
            "rejected": None,
            "decided": None,
            "counting_unit": "decision_event",
            "acceptance_rate": None,
            "acceptance_rate_available": False,
        },
        "event_to_card_multiplier": None,
        "population_note": (
            "work_cards excludes reviewer-child tasks with topic in "
            f"{list(WORK_CARD_EXCLUDED_TOPICS)}; they are reported as their "
            "own reviewer_children series and are never folded into the "
            "work-card numerator or denominator"
        ),
        "related_field_distortions": _work_card_related_field_distortions(
            event_counted_outcomes
        ),
    }


def _work_card_related_field_distortions(
    event_counted_outcomes: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Name, in the payload, which shipped fields are the distorted ones.

    The correction is additive: ``outcome_counts`` and
    ``kpi_analytics.headline.manager_acceptance_rate`` keep their existing
    definitions so no consumer silently changes meaning.  Their definitions
    are stated here instead, next to the corrected numbers, so a reader
    comparing the two cannot mistake one for the other.
    """
    return {
        "outcome_counts.accepted": {
            "counting_unit": "decision_event",
            "population": "all_topics_including_reviewer_children",
            "value": (
                _bounded_int(event_counted_outcomes.get("accepted"))
                if isinstance(event_counted_outcomes, Mapping)
                else None
            ),
            "corrected_by": "work_card_outcomes.work_cards.accepted",
        },
        "outcome_counts.rejected": {
            "counting_unit": "decision_event",
            "population": "all_topics_including_reviewer_children",
            "value": (
                _bounded_int(event_counted_outcomes.get("rejected"))
                if isinstance(event_counted_outcomes, Mapping)
                else None
            ),
            "corrected_by": "work_card_outcomes.work_cards.rejected",
        },
        "kpi_analytics.headline.manager_acceptance_rate": {
            "counting_unit": "decision_event",
            "population": "all_topics_including_reviewer_children",
            "corrected_by": "work_card_outcomes.work_cards.acceptance_rate",
        },
    }


def _work_card_outcome_projection(
    raw: Mapping[str, Any] | None,
    *,
    event_counted_outcomes: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize one provider reading into the work-card outcome payload."""
    if not isinstance(raw, Mapping):
        return _work_card_outcomes_unmeasured(
            "provider_unavailable",
            event_counted_outcomes=event_counted_outcomes,
        )
    if not raw.get("measured", True):
        return _work_card_outcomes_unmeasured(
            str(raw.get("reason") or "provider_reported_unmeasured"),
            event_counted_outcomes=event_counted_outcomes,
        )

    def series(key: str, counting_unit: str) -> dict[str, Any]:
        bucket = raw.get(key)
        bucket = bucket if isinstance(bucket, Mapping) else {}
        return _decision_series(
            bucket.get("accepted"),
            bucket.get("rejected"),
            counting_unit=counting_unit,
        )

    work_cards = series("work_cards", "distinct_card_latest_decision")
    reviewer_children = series("reviewer_children", "distinct_card_latest_decision")
    unknown_topic = series("unknown_topic_cards", "distinct_card_latest_decision")
    work_card_events = series("work_card_events", "decision_event")
    decided_cards = work_cards["decided"]
    decided_events = work_card_events["decided"]
    return {
        "schema_id": WORK_CARD_OUTCOMES_SCHEMA_ID,
        "measured": True,
        "absent_metrics_are_unknown_not_zero": True,
        "excluded_topics": list(WORK_CARD_EXCLUDED_TOPICS),
        "decision_event_limit": _bounded_int(
            raw.get("decision_event_limit") or WORK_CARD_DECISION_EVENT_LIMIT
        ),
        "work_cards": work_cards,
        "reviewer_children": reviewer_children,
        "unknown_topic_cards": unknown_topic,
        "work_card_events": work_card_events,
        # How much the old per-event denominator inflated the per-card one.
        "event_to_card_multiplier": (
            round(decided_events / decided_cards, 2) if decided_cards else None
        ),
        "population_note": (
            "work_cards excludes reviewer-child tasks with topic in "
            f"{list(WORK_CARD_EXCLUDED_TOPICS)}; they are reported as their "
            "own reviewer_children series and are never folded into the "
            "work-card numerator or denominator"
        ),
        "related_field_distortions": _work_card_related_field_distortions(
            event_counted_outcomes
        ),
    }


def _build_summary_snapshot(
    data_provider: Any,
    *,
    storage_state: Mapping[str, Any],
    storage_usage: Mapping[str, Any],
) -> dict[str, Any]:
    """Build only the fields retained by the manager summary projection.

    The old summary path built the entire Webview payload first (workforce,
    cost history, KPI process history, task plan, NeedFix and Roadmap) and then
    discarded those sections. On the live repository that made a 10 KB summary
    wait 5.87 seconds. This narrow builder keeps exact count/warning semantics
    while leaving the full Webview path unchanged.
    """
    errors: list[dict[str, str]] = []
    task_groups: dict[str, list[dict[str, Any]]] = {}
    for status in ACTIVE_STATUSES:
        value = _safe_read(
            f"tasks.{status}",
            partial(data_provider.list_tasks, status),
            errors,
            [],
        )
        task_groups[status] = _safe_read(
            f"tasks.{status}.normalize",
            partial(
                _normalize_task_rows,
                value,
                status,
                limit=getattr(data_provider, "task_limit", DEFAULT_TASK_LIMIT),
            ),
            errors,
            [],
        )

    inbox = _safe_read(
        "completion_inbox", data_provider.get_completion_inbox, errors, {}
    )
    if not isinstance(inbox, Mapping):
        errors.append({
            "source": "completion_inbox",
            "kind": "DashboardReadError",
            "message": "completion inbox returned a non-object",
        })
        inbox = {}
    collision_report = _safe_read(
        "collision_guard", data_provider.get_collision_report, errors, {}
    )
    if not isinstance(collision_report, Mapping):
        errors.append({
            "source": "collision_guard",
            "kind": "DashboardReadError",
            "message": "collision guard returned a non-object",
        })
        collision_report = {}
    manager_decision_totals = _safe_read(
        "manager_decision_counts",
        getattr(data_provider, "get_manager_decision_counts", lambda: {}),
        errors,
        {},
    )
    if not isinstance(manager_decision_totals, Mapping):
        errors.append({
            "source": "manager_decision_counts",
            "kind": "DashboardReadError",
            "message": "manager decision counts provider returned a non-object",
        })
        manager_decision_totals = {}
    # Per-distinct-card decisions, split by population. ``None`` (missing
    # provider method, or a read failure) means unmeasured, not zero.
    work_card_decision_totals = _safe_read(
        "work_card_decision_counts",
        getattr(data_provider, "get_work_card_decision_counts", lambda: None),
        errors,
        None,
    )

    stale_tasks = [
        dict(item)
        for item in inbox.get("stale_processing", [])
        if isinstance(item, Mapping)
    ]
    exact_reader = getattr(data_provider, "get_exact_status_counts", None)
    exact_counts: Mapping[str, Any] | None = None
    if exact_reader is not None:
        for attempt in range(2):
            try:
                exact_counts = exact_reader()
                break
            except Exception as exc:  # noqa: BLE001 -- same bounded retry as full view
                if attempt == 1:
                    errors.append({
                        "source": "exact_status_counts",
                        "kind": type(exc).__name__,
                        "message": _bounded_text(exc),
                    })
        if exact_counts is not None and not isinstance(exact_counts, Mapping):
            errors.append({
                "source": "exact_status_counts",
                "kind": "DashboardReadError",
                "message": "exact status counts provider returned a non-object",
            })
            exact_counts = None

    if exact_counts is not None:
        status_counts = {
            status: int(exact_counts.get(status) or 0)
            for status in ALL_CANONICAL_STATUSES
        }
    else:
        status_counts = {
            status: len(task_groups[status]) for status in ACTIVE_STATUSES
        }
        for status in ("blocked", "finished", "archived"):
            rows = _safe_read(
                f"tasks.{status}",
                partial(data_provider.list_tasks, status),
                errors,
                [],
            )
            status_counts[status] = len(rows)
    status_counts["stale"] = len(stale_tasks)
    status_counts["active"] = sum(
        status_counts[status] for status in ACTIVE_STATUSES
    )
    # Unchanged definition on purpose -- see the identical note in the full
    # builder. ``work_card_outcomes`` carries the corrected series.
    outcome_counts = {
        "accepted": _bounded_int(manager_decision_totals.get("accepted")),
        "rejected": _bounded_int(manager_decision_totals.get("rejected")),
        "archived": status_counts.get("archived", 0),
        "superseded": status_counts.get("superseded", 0),
        "finished": status_counts.get("finished", 0),
    }
    work_card_outcomes = _work_card_outcome_projection(
        work_card_decision_totals,
        event_counted_outcomes=outcome_counts,
    )

    row_counts: dict[str, dict[str, Any]] = {}
    for status in ACTIVE_STATUSES:
        returned = len(task_groups[status])
        exact = status_counts.get(status, returned)
        row_counts[status] = {
            "returned": returned,
            "exact": exact,
            "truncated": returned < exact,
        }
    for status in ("blocked", "finished", "archived"):
        exact = status_counts.get(status, 0)
        row_counts[status] = {
            "returned": 0,
            "exact": exact,
            "truncated": exact > 0,
        }
    cache_stats_reader = getattr(data_provider, "snapshot_cache_stats", None)
    cache_stats = cache_stats_reader() if callable(cache_stats_reader) else {}
    read_bounds = {
        f"tasks.{status}": _read_bound_metadata(
            f"tasks.{status}",
            configured_limit=getattr(data_provider, "task_limit", DEFAULT_TASK_LIMIT),
            returned_count=row_counts[status]["returned"],
            authoritative_count=row_counts[status]["exact"],
            cache_stats=cache_stats,
        )
        for status in ACTIVE_STATUSES
    }
    for status in ("blocked", "finished", "archived"):
        read_bounds[f"tasks.{status}"] = _read_bound_metadata(
            f"tasks.{status}",
            configured_limit=0,
            returned_count=0,
            authoritative_count=row_counts[status]["exact"],
            cache_stats=cache_stats,
        )

    collision_warnings = [
        dict(item)
        for item in collision_report.get("file_collisions", []) or []
        if isinstance(item, Mapping)
    ]
    mismatch_warnings = [
        dict(item)
        for item in inbox.get("runner_mismatch_warnings", []) or []
        if isinstance(item, Mapping)
    ]
    foundation = _coding_foundation_projections(data_provider, ownership="summary")
    return {
        "schema_version": 1,
        "generated_at": _utc_now(),
        "readonly": True,
        "storage": dict(storage_state),
        "storage_usage": dict(storage_usage),
        "health": {
            "ok": not errors,
            "degraded": bool(errors),
            "provider_error_count": len(errors),
        },
        "status_counts": status_counts,
        "outcome_counts": outcome_counts,
        "work_card_outcomes": work_card_outcomes,
        "row_counts": row_counts,
        "read_bounds": read_bounds,
        "warnings": {
            "stale": stale_tasks,
            "collisions": collision_warnings,
            "runner_mismatches": mismatch_warnings,
        },
        "errors": errors,
        # Shape-only placeholders preserve truthful ``omitted_fields`` in the
        # manager projection without executing any full-Webview provider read.
        "tasks": {},
        "summaries": {},
        "completion_inbox": {},
        "cost_usage": {},
        "collision_report": {},
        "agent_processes": {},
        "adapter_readiness": {},
        "environment_preflight": {},
        "workforce_catalog": {},
        "source_graph_telemetry": {},
        "source_graph_index_health": {},
        "read_efficiency_telemetry": {},
        "project_context_telemetry": {},
        "context_graph_runtime": {},
        "protocol_alert_telemetry": {},
        "kpi_analytics": {},
        "callback_bridge_health": {},
        "task_plan": {},
        "needfix": {},
        "roadmap": {},
        **_coding_foundation_snapshot_fields(foundation, ownership="summary"),
    }


def build_snapshot(
    provider: Any | None = None,
    *,
    summary_only: bool = False,
    previous: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one dashboard snapshot while isolating every provider failure.

    Fails closed on storage: an uninitialized or degraded repository (no
    manifest, no verified canonical DB, authority not canonical, corrupt
    schema/quick_check) returns an empty UNINITIALIZED/DEGRADED snapshot --
    zero task counts, zero rows -- and never calls any secondary provider,
    so no legacy row can ever leak into the response. There is no fallback
    path: readiness is verified registry/database authority, never
    directory existence alone (see ``task_store.storage_readiness``).
    """
    data_provider = provider or DashboardProvider()
    # NF-2026-02965: per-phase build timings land in ``snapshot_meta`` so the
    # dominant phase (and, on the full path, the dominant read) is measurable.
    clock = _SnapshotPhaseClock()

    readiness_reader = getattr(data_provider, "get_storage_readiness", None)
    readiness = readiness_reader() if readiness_reader is not None else None
    storage_state = {
        "ready": bool(getattr(readiness, "ready", True)) if readiness is not None else True,
        "reason": str(getattr(readiness, "reason", "unknown_provider")) if readiness is not None else "unknown_provider",
        "repo_id": str(getattr(readiness, "repo_id", "")) if readiness is not None else "",
    }
    clock.lap("storage_readiness")
    provider_root = getattr(data_provider, "repo_root", None)
    storage_usage = storage_observability.snapshot(provider_root or _default_repo_root())
    clock.lap("storage_usage")
    if readiness is not None and not storage_state["ready"]:
        zero_counts = {status: 0 for status in ALL_CANONICAL_STATUSES}
        zero_counts["stale"] = 0
        zero_counts["active"] = 0
        zero_outcomes = {
            "accepted": 0, "rejected": 0, "archived": 0,
            "superseded": 0, "finished": 0,
        }
        empty_tasks = {status: [] for status in (*ACTIVE_STATUSES, "blocked", "finished", "archived", "stale")}
        storage_not_ready = {
            key: _storage_not_ready_projection(key, "full")
            for key in _CODING_FOUNDATION_KEYS
        }
        snapshot = _retain_coding_foundation_evidence(
            {
            "schema_version": 1,
            "generated_at": _utc_now(),
            "readonly": True,
            "storage": storage_state,
            "storage_usage": storage_usage,
            "health": {"ok": False, "degraded": True, "provider_error_count": 0},
            "status_counts": zero_counts,
            "outcome_counts": zero_outcomes,
            # Storage is not ready, so nothing was measured. Reporting zero
            # accepted work cards here would read as a measured collapse.
            "work_card_outcomes": _work_card_outcomes_unmeasured(
                "storage_not_ready"
            ),
            "history_series": history_series.history_series_unmeasured(
                "storage_not_ready"
            ),
            "row_counts": {
                status: {"returned": 0, "exact": 0, "truncated": False} for status in ALL_CANONICAL_STATUSES
            },
            "tasks": empty_tasks,
            "summaries": {"topics": [], "runners": []},
            "completion_inbox": {},
            "cost_usage": {"totals": _cost_totals(None), "ledger": {}},
            "collision_report": {},
            "agent_processes": {},
            "adapter_readiness": {},
            "source_graph_telemetry": _source_graph_telemetry({}),
            "source_graph_index_health": {},
            "read_efficiency_telemetry": _read_efficiency_telemetry({}),
            "project_context_telemetry": _project_context_telemetry({}),
            "context_graph_runtime": {},
            "protocol_alert_telemetry": _protocol_alert_telemetry(None),
            "kpi_analytics": dashboard_kpis.build_kpi_snapshot(
                process_report={},
                source_graph=_source_graph_telemetry({}),
                project_context=_project_context_telemetry({}),
                callback_health={},
                cost_totals=_cost_totals(None),
                process_limit=DEFAULT_SNAPSHOT_PROCESS_LIMIT,
                manager_decision_totals={},
            ),
            "callback_bridge_health": {},
            "task_plan": {},
            "needfix": _needfix_unavailable(),
            "roadmap": _roadmap_unavailable(),
            "warnings": {"stale": [], "collisions": [], "runner_mismatches": []},
            "errors": [],
            "development_rules": storage_not_ready["development_rules"],
            "skills": storage_not_ready["skills"],
            "tool_recipes": storage_not_ready["tool_recipes"],
            "semantic_edit_coverage": storage_not_ready["semantic_edit_coverage"],
            },
            previous,
        )
        clock.lap("assemble")
        return _with_snapshot_meta(snapshot, clock.meta("storage_not_ready"))

    snapshot_scope = getattr(data_provider, "snapshot_read_scope", None)
    if summary_only:
        with snapshot_scope() if callable(snapshot_scope) else nullcontext():
            snapshot = _retain_coding_foundation_evidence(
                _build_summary_snapshot(
                    data_provider,
                    storage_state=storage_state,
                    storage_usage=storage_usage,
                ),
                previous,
            )
        clock.lap("summary_build")
        return _with_snapshot_meta(snapshot, clock.meta("summary"))

    errors: list[dict[str, str]] = []
    task_groups: dict[str, list[dict[str, Any]]] = {}

    process_reader = getattr(
        data_provider,
        "get_agent_processes",
        lambda: {"ok": True, "processes": [], "total_requests": 0},
    )
    kpi_process_reader = getattr(data_provider, "get_kpi_processes", None)
    adapter_reader = getattr(
        data_provider,
        "get_adapter_readiness",
        lambda: {"ok": True, "readonly": True, "adapters": []},
    )
    preflight_reader = getattr(data_provider, "get_environment_preflight", lambda: {})
    workforce_reader = getattr(data_provider, "get_workforce_catalog", lambda: {})
    callback_reader = getattr(
        data_provider,
        "get_callback_bridge_health",
        lambda: {"bound_task_count": 0, "unbound_task_count": 0, "by_state": {}},
    )
    plan_reader = getattr(data_provider, "get_task_plan", lambda: {})
    needfix_reader = getattr(
        data_provider,
        "get_needfix_snapshot",
        partial(_build_needfix_snapshot, provider_root or _default_repo_root()),
    )
    roadmap_reader = getattr(
        data_provider,
        "get_roadmap_snapshot",
        _build_roadmap_snapshot,
    )
    resolved_root = Path(provider_root or _default_repo_root()).resolve()

    read_operations: dict[str, tuple[str, Callable[[], Any], Any]] = {
        **{
            f"tasks.{status}": (
                f"tasks.{status}",
                partial(data_provider.list_tasks, status),
                [],
            )
            for status in ACTIVE_STATUSES
        },
        "completion_inbox": ("completion_inbox", data_provider.get_completion_inbox, {}),
        "cost_ledger": ("cost_ledger", data_provider.get_cost_ledger, {}),
        "collision_guard": ("collision_guard", data_provider.get_collision_report, {}),
        "agent_processes": ("agent_processes", process_reader, {}),
        "adapter_readiness": ("adapter_readiness", adapter_reader, {}),
        "environment_preflight": ("environment_preflight", preflight_reader, {}),
        "workforce_catalog": ("workforce_catalog", workforce_reader, {}),
        "callback_bridge_health": ("callback_bridge_health", callback_reader, {}),
        "task_plan": ("task_plan", plan_reader, {}),
        "source_graph_index_health": (
            "source_graph_index_health",
            partial(source_graph_daemon.daemon_health, resolved_root),
            {},
        ),
        "context_graph_runtime": (
            "context_graph_runtime",
            partial(context_graph.status, resolved_root),
            {},
        ),
        "protocol_alert_telemetry": (
            "protocol_alert_telemetry",
            partial(_protocol_alert_telemetry, provider_root or _default_repo_root()),
            {},
        ),
        "manager_decision_counts": (
            "manager_decision_counts",
            getattr(data_provider, "get_manager_decision_counts", lambda: {}),
            {},
        ),
        # Separate read: per-distinct-card decisions split by population. A
        # provider that cannot supply it yields ``None`` here, which the
        # projection reports as unmeasured -- never as zero decisions.
        "work_card_decision_counts": (
            "work_card_decision_counts",
            getattr(data_provider, "get_work_card_decision_counts", lambda: None),
            None,
        ),
        # Canonical-store history for a charts page. ``kpi_analytics`` above
        # is bounded to the live process report (37 runs); this read reaches
        # the 44-day store history instead. A provider that cannot supply it
        # yields ``None``, reported as unmeasured -- never as an empty history.
        "history_series": (
            "history_series",
            getattr(data_provider, "get_history_series", lambda: None),
            None,
        ),
        "needfix": (
            "needfix",
            needfix_reader,
            _needfix_unavailable(),
        ),
        "roadmap": ("roadmap", roadmap_reader, _roadmap_unavailable()),
    }
    if kpi_process_reader is not None:
        read_operations["kpi_process_history"] = (
            "kpi_process_history",
            kpi_process_reader,
            {},
        )

    clock.lap("read_plan")
    read_timings: dict[str, float] = {}
    with snapshot_scope() if callable(snapshot_scope) else nullcontext():
        reads = _parallel_snapshot_reads(read_operations, errors, read_timings)
    clock.lap("reads")
    for status in ACTIVE_STATUSES:
        value = reads[f"tasks.{status}"]
        task_groups[status] = _safe_read(
            f"tasks.{status}.normalize",
            partial(
                _normalize_task_rows,
                value,
                status,
                limit=getattr(data_provider, "task_limit", DEFAULT_TASK_LIMIT),
            ),
            errors,
            [],
        )

    inbox = reads["completion_inbox"]
    if not isinstance(inbox, Mapping):
        errors.append({
            "source": "completion_inbox",
            "kind": "DashboardReadError",
            "message": "completion inbox returned a non-object",
        })
        inbox = {}

    ledger = reads["cost_ledger"]
    if not isinstance(ledger, Mapping):
        errors.append({
            "source": "cost_ledger",
            "kind": "DashboardReadError",
            "message": "cost ledger returned a non-object",
        })
        ledger = {}

    collision_report = reads["collision_guard"]
    if not isinstance(collision_report, Mapping):
        errors.append({
            "source": "collision_guard",
            "kind": "DashboardReadError",
            "message": "collision guard returned a non-object",
        })
        collision_report = {}

    process_report = reads["agent_processes"]
    if not isinstance(process_report, Mapping):
        errors.append({
            "source": "agent_processes",
            "kind": "DashboardReadError",
            "message": "agent process provider returned a non-object",
        })
        process_report = {}

    if kpi_process_reader is None:
        kpi_process_report = process_report
        kpi_process_limit = DEFAULT_SNAPSHOT_PROCESS_LIMIT
    else:
        kpi_process_report = reads["kpi_process_history"]
        if not isinstance(kpi_process_report, Mapping):
            errors.append({
                "source": "kpi_process_history",
                "kind": "DashboardReadError",
                "message": "KPI process history provider returned a non-object",
            })
            kpi_process_report = process_report
        kpi_process_limit = DEFAULT_KPI_HISTORY_PROCESS_LIMIT

    adapter_readiness = reads["adapter_readiness"]
    if not isinstance(adapter_readiness, Mapping):
        errors.append({
            "source": "adapter_readiness",
            "kind": "DashboardReadError",
            "message": "adapter readiness provider returned a non-object",
        })
        adapter_readiness = {}

    environment_preflight = reads["environment_preflight"]
    if not isinstance(environment_preflight, Mapping):
        errors.append({
            "source": "environment_preflight",
            "kind": "DashboardReadError",
            "message": "environment preflight provider returned a non-object",
        })
        environment_preflight = {}

    workforce = reads["workforce_catalog"]
    if not isinstance(workforce, Mapping):
        errors.append({
            "source": "workforce_catalog",
            "kind": "DashboardReadError",
            "message": "workforce catalog provider returned a non-object",
        })
        workforce = {}

    callback_bridge_health = reads["callback_bridge_health"]
    if not isinstance(callback_bridge_health, Mapping):
        errors.append({
            "source": "callback_bridge_health",
            "kind": "DashboardReadError",
            "message": "callback bridge health provider returned a non-object",
        })
        callback_bridge_health = {}

    task_plan_snapshot = reads["task_plan"]
    if not isinstance(task_plan_snapshot, Mapping):
        errors.append({
            "source": "task_plan",
            "kind": "DashboardReadError",
            "message": "task plan provider returned a non-object",
        })
        task_plan_snapshot = {}

    _merge_inbox_facts(task_groups, inbox)
    _merge_process_liveness_into_tasks(task_groups, process_report)

    stale_tasks = [dict(item) for item in inbox.get("stale_processing", []) if isinstance(item, Mapping)]
    stale_ids = {str(item.get("task_id")) for item in stale_tasks if item.get("task_id")}
    for row in task_groups["processing"]:
        if row.get("task_id") in stale_ids:
            row["stale"] = True

    for read_error in inbox.get("read_errors", []) or []:
        if isinstance(read_error, Mapping):
            errors.append({
                "source": f"completion_inbox.{read_error.get('scope') or 'read'}",
                "kind": str(read_error.get("error_kind") or "read_error"),
                "message": _bounded_text(read_error.get("error_message")),
            })

    source_status = ledger.get("source_status") or {}
    if isinstance(source_status, Mapping):
        for name, ok in source_status.items():
            if ok is False:
                errors.append({
                    "source": f"cost_ledger.{name}",
                    "kind": "source_unavailable",
                    "message": "cost or usage source reported unavailable",
                })

    collision_warnings = [
        dict(item)
        for item in collision_report.get("file_collisions", []) or []
        if isinstance(item, Mapping)
    ]
    mismatch_warnings = [
        dict(item)
        for item in inbox.get("runner_mismatch_warnings", []) or []
        if isinstance(item, Mapping)
    ]
    clock.lap("merge")

    # Exact whole-queue totals (see exact_status_counts): a single narrow
    # SQLite aggregate over (archived_at, status, worker_status) only, never
    # a per-row payload, so blocked/finished/archived stay exact past
    # DEFAULT_TASK_LIMIT. Providers without this optional method (e.g. test
    # doubles) fall back to the historical bounded-row-length behavior.
    exact_reader = getattr(data_provider, "get_exact_status_counts", None)
    exact_counts: Mapping[str, Any] | None = None
    if exact_reader is not None:
        # Retry once for read-source transients (e.g. SQLite lock timeout).
        # A single transient failure does not degrade or log; persistent
        # failure after the retry degrades truthfully and falls back to
        # bounded task_limit counts.
        for attempt in range(2):
            try:
                exact_counts = exact_reader()
                break
            except Exception as exc:
                if attempt == 1:
                    errors.append({
                        "source": "exact_status_counts",
                        "kind": type(exc).__name__,
                        "message": _bounded_text(exc),
                    })
        if exact_counts is not None and not isinstance(exact_counts, Mapping):
            errors.append({
                "source": "exact_status_counts",
                "kind": "DashboardReadError",
                "message": "exact status counts provider returned a non-object",
            })
            exact_counts = None

    if exact_counts is not None:
        status_counts = {
            status: int(exact_counts.get(status) or 0) for status in ALL_CANONICAL_STATUSES
        }
    else:
        status_counts = {status: len(task_groups[status]) for status in ACTIVE_STATUSES}
        for s in ("blocked", "finished", "archived"):
            value = _safe_read(
                f"tasks.{s}",
                partial(data_provider.list_tasks, s),
                errors,
                [],
            )
            status_counts[s] = len(value)
    clock.lap("exact_status_counts")

    status_counts["stale"] = len(stale_tasks)
    # Active = only non-archived pending+processing+review, exact.
    status_counts["active"] = (
        status_counts["pending"] + status_counts["processing"] + status_counts["review"]
    )
    manager_decision_counts = reads["manager_decision_counts"]
    if not isinstance(manager_decision_counts, Mapping):
        manager_decision_counts = {}
    # ``outcome_counts`` is deliberately left exactly as it was: decision
    # EVENTS, every topic. The Webview summary strip and existing consumers
    # read these five numbers, so their definition is not changed under them.
    # ``work_card_outcomes`` below is the correctly-defined series and names
    # the distortion in these fields explicitly.
    outcome_counts = {
        "accepted": _bounded_int(manager_decision_counts.get("accepted")),
        "rejected": _bounded_int(manager_decision_counts.get("rejected")),
        "archived": status_counts.get("archived", 0),
        "superseded": status_counts.get("superseded", 0),
        "finished": status_counts.get("finished", 0),
    }
    work_card_outcomes = _work_card_outcome_projection(
        reads["work_card_decision_counts"],
        event_counted_outcomes=outcome_counts,
    )
    # A provider that returned nothing, or a payload that is not an object,
    # is unmeasured history -- never an empty one. Rendering zero days here
    # would read as "the system did no work", which is the exact failure the
    # canonical-store series exists to correct.
    history = reads["history_series"]
    if not isinstance(history, Mapping) or not history.get("measured", False):
        reason = "provider_unavailable"
        if isinstance(history, Mapping):
            reason = str(history.get("reason") or "provider_reported_unmeasured")
        history = history_series.history_series_unmeasured(reason)
    else:
        history = dict(history)

    # Bounded-row-list truncation metadata: how many rows the returned
    # snapshot actually carries per status vs. the exact authoritative
    # total, so a consumer can tell "500 shown" apart from "500 total".
    row_counts: dict[str, dict[str, Any]] = {}
    for status in ACTIVE_STATUSES:
        returned = len(task_groups[status])
        exact = status_counts.get(status, returned)
        row_counts[status] = {
            "returned": returned,
            "exact": exact,
            "truncated": returned < exact,
        }
    for status in ("blocked", "finished", "archived"):
        exact = status_counts.get(status, 0)
        row_counts[status] = {"returned": 0, "exact": exact, "truncated": exact > 0}
    cache_stats_reader = getattr(data_provider, "snapshot_cache_stats", None)
    cache_stats = cache_stats_reader() if callable(cache_stats_reader) else {}
    read_bounds = {
        f"tasks.{status}": _read_bound_metadata(
            f"tasks.{status}",
            configured_limit=getattr(data_provider, "task_limit", DEFAULT_TASK_LIMIT),
            returned_count=row_counts[status]["returned"],
            authoritative_count=row_counts[status]["exact"],
            cache_stats=cache_stats,
        )
        for status in ACTIVE_STATUSES
    }
    for status in ("blocked", "finished", "archived"):
        read_bounds[f"tasks.{status}"] = _read_bound_metadata(
            f"tasks.{status}",
            configured_limit=0,
            returned_count=0,
            authoritative_count=row_counts[status]["exact"],
            cache_stats=cache_stats,
        )
    process_bounds = process_report.get("read_bounds")
    if isinstance(process_bounds, Mapping):
        read_bounds["agent_processes"] = dict(process_bounds)
    kpi_process_bounds = kpi_process_report.get("read_bounds") if isinstance(kpi_process_report, Mapping) else None
    if isinstance(kpi_process_bounds, Mapping):
        read_bounds["kpi_process_history"] = dict(kpi_process_bounds)
    if isinstance(ledger.get("read_bounds"), Mapping):
        read_bounds["cost_ledger.tasks"] = dict(ledger["read_bounds"])

    source_graph_telemetry = _source_graph_telemetry(process_report)
    source_graph_index_health = reads["source_graph_index_health"]
    read_efficiency_telemetry = _read_efficiency_telemetry(process_report)
    project_context_telemetry = _project_context_telemetry(process_report)
    context_graph_runtime = reads["context_graph_runtime"]
    if isinstance(context_graph_runtime, Mapping):
        query_telemetry = context_graph_runtime.get("query_telemetry")
        query_telemetry = query_telemetry if isinstance(query_telemetry, Mapping) else {}
        calls = int(query_telemetry.get("calls") or 0)
        project_context_telemetry["context_graph"] = {
            "requested_tasks": calls,
            "executed_tasks": calls,
            "hit_count": int(query_telemetry.get("hits") or 0),
            "bytes": int(query_telemetry.get("bytes") or 0),
            "degraded_tasks": 0,
            "events": int(context_graph_runtime.get("events") or 0),
            "nodes": int(context_graph_runtime.get("nodes") or 0),
            "edges": int(context_graph_runtime.get("edges") or 0),
            "by_operation": dict(query_telemetry.get("by_operation") or {}),
        }
    protocol_alert_telemetry = reads["protocol_alert_telemetry"]
    cost_totals = _cost_totals(ledger)
    clock.lap("projections")
    kpi_analytics = dashboard_kpis.build_kpi_snapshot(
        process_report=kpi_process_report,
        source_graph=_source_graph_telemetry(kpi_process_report),
        project_context=_project_context_telemetry(kpi_process_report),
        callback_health=callback_bridge_health,
        cost_totals=cost_totals,
        process_limit=kpi_process_limit,
        manager_decision_totals=manager_decision_counts,
    )
    clock.lap("kpi_analytics")
    needfix_snapshot = reads["needfix"]
    roadmap_snapshot = reads["roadmap"]
    foundation = _coding_foundation_projections(
        data_provider,
        ownership="full",
        semantic_edit_kpi=kpi_analytics.get("semantic_edit_coverage"),
    )
    clock.lap("coding_foundation")

    snapshot = _retain_coding_foundation_evidence(
        {
        "schema_version": 1,
        "generated_at": _utc_now(),
        "readonly": True,
        "storage": storage_state,
        "storage_usage": storage_usage,
        "health": {
            "ok": not errors,
            "degraded": bool(errors),
            "provider_error_count": len(errors),
        },
        "status_counts": status_counts,
        "outcome_counts": outcome_counts,
        "work_card_outcomes": work_card_outcomes,
        # New top-level key. Existing keys keep their exact shape; the VS Code
        # webview renders those and a charts page reads this one.
        "history_series": history,
        "row_counts": row_counts,
        "read_bounds": read_bounds,
        "tasks": {
            **task_groups,
            "stale": stale_tasks,
        },
        "summaries": {
            "topics": _build_dimension_summary(task_groups, "topic", stale_ids),
            "runners": _build_dimension_summary(task_groups, "runner", stale_ids),
        },
        "completion_inbox": dict(inbox),
        "cost_usage": {
            "totals": cost_totals,
            "ledger": dict(ledger),
        },
        "collision_report": dict(collision_report),
        "agent_processes": dict(process_report),
        "adapter_readiness": dict(adapter_readiness),
        "environment_preflight": dict(environment_preflight),
        "workforce_catalog": dict(workforce),
        "source_graph_telemetry": source_graph_telemetry,
        "source_graph_index_health": dict(source_graph_index_health),
        "read_efficiency_telemetry": read_efficiency_telemetry,
        "project_context_telemetry": project_context_telemetry,
        "context_graph_runtime": dict(context_graph_runtime) if isinstance(context_graph_runtime, Mapping) else {},
        "protocol_alert_telemetry": protocol_alert_telemetry,
        "kpi_analytics": kpi_analytics,
        "callback_bridge_health": dict(callback_bridge_health),
        "task_plan": dict(task_plan_snapshot),
        "needfix": needfix_snapshot,
        "roadmap": roadmap_snapshot,
        **_coding_foundation_snapshot_fields(foundation, ownership="full"),
        "warnings": {
            "stale": stale_tasks,
            "collisions": collision_warnings,
            "runner_mismatches": mismatch_warnings,
        },
        "errors": errors,
        },
        previous,
    )
    clock.lap("assemble")
    return _with_snapshot_meta(snapshot, clock.meta("full", read_timings))


# Closed/resolved statuses: not counted as "open" intake NeedFix items.
_NEEDFIX_CLOSED_STATUSES: frozenset[str] = frozenset(
    {"resolved", "archived", "rejected", "duplicate"}
)


def _needfix_unavailable() -> dict[str, Any]:
    """Bounded unavailable state for uninitialized/degraded storage."""
    return {
        "schema_id": "aiworkhub.needfix_snapshot.v1",
        "available": False,
        "error": "needfix_store_unavailable",
        "open": 0,
        "total": 0,
        "items": [],
        "limit": 0,
        "truncated": False,
    }


def _build_needfix_snapshot(
    repo_root: Path,
    *,
    task_cards_snapshot: tuple[dict[str, Any], ...] | None = None,
    task_cards_snapshot_complete: bool = False,
) -> dict[str, Any]:
    """Build a bounded NeedFix snapshot from the canonical store.

    Routes through ``needfix_ingest.list_active`` -- the derived-by-default
    operator entry point -- so the panel shows the read-time active set (a
    landed/owned record is hidden by its linked card's status) instead of the
    raw stored list. No hooks are passed by hand: the entry point resolves the
    canonical task-store hooks itself. ``derived``/``underived_reason`` are
    carried out to the snapshot so a degraded repo with no ready task store is
    shown as underived rather than having its stale rows swallowed as an
    authoritative active set. No direct SQLite duplication. Returns an explicit
    loading/error state rather than a false zero on any failure; the error is
    surfaced in the returned object itself, not in the main errors list, so a
    NeedFix store failure never degrades the whole dashboard snapshot.
    """
    try:
        report = needfix_ingest.list_active(
            repo_root,
            task_cards_snapshot=task_cards_snapshot,
            task_cards_snapshot_complete=task_cards_snapshot_complete,
            include_archived=False,
            limit=NEEDFIX_SNAPSHOT_LIMIT,
            order_by="created_at",
            order_dir="DESC",
        )
    except Exception as exc:
        result = _needfix_unavailable()
        result["error"] = str(exc)[:500]
        return result

    rows = report["items"]
    # Counts come from the store, never from the bounded page: ``rows`` holds at
    # most NEEDFIX_SNAPSHOT_LIMIT records, so len(rows) caps the header at the
    # page size on any repo with more active NeedFix than that.
    if report.get("count") is not None:
        # Derived: ``count`` is the full active total (open == total, since a
        # terminal-status row is never derived active) and ``before`` the
        # stored non-archived total feeding ``stored``, both computed by
        # list_active independently of pagination -- no second derivation scan.
        open_count = total = int(report["count"])
        stored = int(report["before"])
    else:
        # Underived: plain SQL counts (archived excluded by default).
        total = needfix_store.count_needfix(repo_root)
        open_count = total - sum(
            needfix_store.count_needfix(repo_root, status=status)
            for status in sorted(_NEEDFIX_CLOSED_STATUSES - {"archived"})
        )
        stored = total
    truncated = len(rows) < open_count

    return {
        "schema_id": "aiworkhub.needfix_snapshot.v1",
        "available": True,
        "error": None,
        "derived": bool(report.get("derived")),
        "underived_reason": report.get("underived_reason"),
        "open": open_count,
        "total": total,
        "stored": stored,
        "items": [
            {
                "id": str(r.get("id") or ""),
                "title": str(r.get("title") or "")[:200],
                "status": str(r.get("status") or ""),
                "kind": str(r.get("kind") or ""),
                "severity": str(r.get("severity") or ""),
                "created_at": str(r.get("created_at") or ""),
                "updated_at": str(r.get("updated_at") or ""),
                "converted_task_id": str(r.get("converted_task_id") or "") or None,
            }
            for r in rows
        ],
        "limit": NEEDFIX_SNAPSHOT_LIMIT,
        "truncated": truncated,
    }


def _roadmap_unavailable(error: str = "roadmap_store_unavailable") -> dict[str, Any]:
    return {
        "schema_id": "aiworkhub.roadmap_snapshot.v1",
        "available": False,
        "error": error,
        "active": 0,
        "total": 0,
        "status_counts": {},
        "items": [],
        "truncated": False,
    }


def _build_roadmap_snapshot(
    *,
    task_cards_snapshot: tuple[dict[str, Any], ...] | None = None,
    task_cards_snapshot_complete: bool = False,
) -> dict[str, Any]:
    """Bounded Roadmap + Task-DAG projection from the canonical core API."""
    try:
        return core.roadmap_snapshot(
            limit=ROADMAP_SNAPSHOT_LIMIT,
            task_cards_snapshot=task_cards_snapshot,
            task_cards_snapshot_complete=task_cards_snapshot_complete,
        )
    except Exception as exc:
        return _roadmap_unavailable(str(exc)[:500])


def _review_validation_ok(item: Mapping[str, Any]) -> bool:
    """Derive authoritative validation truth for one review evidence row.

    Explicit ``ok``/``passed`` booleans are preserved exactly.  Otherwise the
    executed result decides: a zero return code without a timeout is success;
    any nonzero return code, timeout, or launch failure is failure.
    """
    ok = item.get("ok")
    if isinstance(ok, bool):
        return ok
    passed = item.get("passed")
    if isinstance(passed, bool):
        return passed
    return (item.get("returncode") == 0) and not bool(item.get("timed_out"))


def build_task_detail(task_id: str, provider: Any | None = None) -> dict[str, Any] | None:
    data_provider = provider or DashboardProvider()
    readiness_reader = getattr(data_provider, "get_storage_readiness", None)
    if readiness_reader is not None:
        readiness = readiness_reader()
        if not getattr(readiness, "ready", True):
            # Fail closed: never read a task's detail out of an
            # unverified/uninitialized store.
            return None
    card = data_provider.get_task(task_id)
    if card is None:
        return None
    if not isinstance(card, Mapping):
        raise DashboardReadError("task provider returned a non-object")
    result: dict[str, Any] = {
        "generated_at": _utc_now(),
        "readonly": True,
        "task": dict(card),
    }
    # Surface archived_at from the card so the dashboard knows at a glance
    archived_at = str(card.get("archived_at") or "").strip()
    result["task"]["archived_at"] = archived_at
    terminal_review = card.get("terminal_review")
    terminal_evidence: Mapping[str, Any] = {}
    if isinstance(terminal_review, Mapping):
        evidence = terminal_review.get("evidence")
        if isinstance(evidence, Mapping):
            terminal_evidence = evidence
        quality = evidence.get("quality_gate") if isinstance(evidence, Mapping) else None
        if isinstance(quality, Mapping):
            quality_projection: dict[str, Any] = {
                "schema_id": str(quality.get("schema_id") or "")[:100],
                "passed": bool(quality.get("passed")),
                "blocking_checks": [str(v)[:200] for v in (quality.get("blocking_checks") or [])[:40]],
                "config_error": str(quality.get("config_error") or "")[:500],
                "checks": [
                    {
                        "check_id": str(item.get("check_id") or "")[:200],
                        "kind": str(item.get("kind") or "")[:80],
                        "status": str(item.get("status") or "")[:80],
                        "summary": str(item.get("summary") or "")[:500],
                    }
                    for item in (quality.get("checks") or [])[:80]
                    if isinstance(item, Mapping)
                ],
            }
            verdict = quality.get("quality_verdict")
            if isinstance(verdict, Mapping):
                risk = verdict.get("risk_profile")
                quality_projection["quality_verdict"] = {
                    "schema_id": str(verdict.get("schema_id") or "")[:100],
                    "status": str(verdict.get("status") or "unverified")[:80],
                    "passed": bool(verdict.get("passed")),
                    "refine_required": bool(verdict.get("refine_required")),
                    "risk_tier": (
                        str(risk.get("effective_tier") or "unknown")[:40]
                        if isinstance(risk, Mapping)
                        else "unknown"
                    ),
                    "blocking_evidence": [
                        str(value)[:200]
                        for value in (verdict.get("blocking_evidence") or [])[:40]
                    ],
                    "lenses": [
                        {
                            "lens": str(item.get("lens") or "")[:80],
                            "status": str(item.get("status") or "")[:80],
                            "evidence_count": (
                                len(item.get("evidence_ids"))
                                if isinstance(item.get("evidence_ids"), list)
                                else 0
                            ),
                            "finding_count": (
                                len(item.get("finding_ids"))
                                if isinstance(item.get("finding_ids"), list)
                                else 0
                            ),
                        }
                        for item in (verdict.get("lenses") or [])[:12]
                        if isinstance(item, Mapping)
                    ],
                }
            result["task"]["quality_gate"] = quality_projection
    request_identity = terminal_evidence.get("request_identity")
    if not isinstance(request_identity, Mapping):
        request_identity = {}
    current_request_id = str(request_identity.get("request_id") or "").strip()
    process_reader = getattr(
        data_provider,
        "get_agent_processes",
        lambda: {"ok": True, "processes": [], "total_requests": 0},
    )
    try:
        process_report = process_reader()
    except Exception:
        process_report = {}
    selected_process: Mapping[str, Any] = {}
    if isinstance(process_report, Mapping):
        for row in process_report.get("processes") or []:
            if not isinstance(row, Mapping) or str(row.get("task_id") or "") != task_id:
                continue
            if row.get("model"):
                result["task"]["model"] = str(row["model"])[:120]
            if row.get("adapter_id"):
                result["task"]["adapter_id"] = str(row["adapter_id"])[:120]
            if row.get("ai_infra_context"):
                result["task"]["ai_infra_context"] = row["ai_infra_context"]
            selected_process = row
            break

    event_reader = getattr(data_provider, "get_task_events", lambda _task_id: [])
    try:
        raw_events = event_reader(task_id)
    except Exception:
        raw_events = []
    events = [item for item in raw_events if isinstance(item, Mapping)][-100:]
    changed_hashes = terminal_evidence.get("changed_path_hashes")
    if not isinstance(changed_hashes, Mapping):
        changed_hashes = {}
    validations = terminal_evidence.get("validation")
    if not isinstance(validations, list):
        validations = []
    required_outputs = terminal_evidence.get("required_outputs")
    if not isinstance(required_outputs, list):
        required_outputs = []
    validation_summary = [
        {
            "command": _portable_text(item.get("command") or item.get("check_id"), 500),
            "ok": _review_validation_ok(item),
            "returncode": item.get("returncode"),
            "summary": _portable_text(
                item.get("summary") or item.get("stderr") or item.get("stdout") or "",
                1000,
            ),
            "history": False,
        }
        for item in validations[:200]
        if isinstance(item, Mapping)
    ]
    validation_history: list[dict[str, Any]] = []
    for item in events:
        if str(item.get("event") or item.get("action") or "").strip() != "terminal_review":
            continue
        payload = item.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                payload = {}
        if not isinstance(payload, Mapping):
            continue
        evidence = payload.get("evidence")
        if not isinstance(evidence, Mapping):
            continue
        identity = evidence.get("request_identity")
        history_request_id = (
            str(identity.get("request_id") or "").strip()
            if isinstance(identity, Mapping)
            else ""
        )
        if not history_request_id or history_request_id == current_request_id:
            continue
        history_checks = evidence.get("validation")
        if not isinstance(history_checks, list):
            continue
        for check in history_checks[:200]:
            if not isinstance(check, Mapping):
                continue
            validation_history.append(
                {
                    "command": _portable_text(
                        check.get("command") or check.get("check_id"), 500
                    ),
                    "ok": _review_validation_ok(check),
                    "returncode": check.get("returncode"),
                    "summary": _portable_text(
                        check.get("summary")
                        or check.get("stderr")
                        or check.get("stdout")
                        or "",
                        1000,
                    ),
                    "request_id": history_request_id[:120],
                    "history": True,
                }
            )
        if len(validation_history) >= 200:
            break
    validation_history = validation_history[:200]
    required_output_summary = [
        {
            "path": _portable_path(item.get("path")),
            "sha256": str(item.get("sha256") or "")[:128],
            "bytes": _bounded_int(item.get("bytes") or item.get("size")),
            "unchanged_allowed": bool(item.get("unchanged_allowed")),
        }
        if isinstance(item, Mapping)
        else {"path": _portable_path(item)}
        for item in required_outputs[:200]
    ]
    artifact_values: list[str] = []
    for source in (
        card.get("artifacts"),
        card.get("artifact_paths"),
        card.get("required_outputs"),
        terminal_evidence.get("artifacts"),
        terminal_evidence.get("artifact_paths"),
    ):
        values = source if isinstance(source, list) else [source] if isinstance(source, str) else []
        for value in values:
            if isinstance(value, Mapping):
                value = value.get("path") or value.get("artifact") or ""
            text = _portable_path(value)
            if text and text not in artifact_values:
                artifact_values.append(text)
    approval_history: list[dict[str, Any]] = []
    for item in events:
        event_name = str(item.get("event") or item.get("action") or "").strip()
        if not event_name:
            continue
        payload = item.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                payload = {}
        if not isinstance(payload, Mapping):
            payload = {}
        approval_history.append(
            {
                "event": event_name[:80],
                "timestamp": str(item.get("timestamp") or item.get("created_at") or "")[:80],
                "actor": str(item.get("runner") or payload.get("actor") or "")[:120],
                "from_state": str(item.get("from_state") or payload.get("from_state") or "")[:80],
                "to_state": str(item.get("to_state") or payload.get("to_state") or "")[:80],
                "reason": _portable_text(
                    item.get("reason")
                    or item.get("error")
                    or payload.get("reason")
                    or payload.get("error"),
                    300,
                ),
            }
        )
    canonical_review_summary = _canonical_quality_review_summary(terminal_evidence)
    result["task"]["review_evidence_bundle"] = {
        "schema_id": "aiworkhub.review_evidence_bundle.v1",
        "task_id": task_id,
        "generated_at": result["generated_at"],
        "request_identity": {
            "request_id": current_request_id[:120],
            "task_id": str(request_identity.get("task_id") or "")[:120],
            "runner": str(request_identity.get("runner") or "")[:120],
            "topic": str(request_identity.get("topic") or "")[:120],
        },
        "terminal": {
            "status": str(card.get("status") or "")[:80],
            "worker_status": str(card.get("worker_status") or "")[:80],
            "substatus": str(
                card.get("terminal_substatus")
                or (terminal_review.get("substatus") if isinstance(terminal_review, Mapping) else "")
                or ""
            )[:120],
            "process_state": str(selected_process.get("state") or "")[:80],
            "exit_code": selected_process.get("exit_code"),
            "error": str(
                _portable_text(
                    terminal_evidence.get("error") or selected_process.get("error"), 500
                )
            ),
        },
        "diff": {
            "changed_paths": [
                _portable_path(value)
                for value in (
                    terminal_evidence.get("changed_paths")
                    if isinstance(terminal_evidence.get("changed_paths"), list)
                    else []
                )[:500]
            ],
            "changed_path_hashes": {
                _portable_path(key): str(value)[:128]
                for key, value in list(changed_hashes.items())[:500]
            },
            "promoted_paths": [
                _portable_path(value)
                for value in (
                    terminal_evidence.get("promoted_paths")
                    if isinstance(terminal_evidence.get("promoted_paths"), list)
                    else []
                )[:500]
            ],
        },
        "tests": validation_summary,
        "validation_history": validation_history,
        "required_outputs": required_output_summary,
        "logs": {
            "result_summary": _portable_text(
                (
                    canonical_review_summary["text"]
                    if canonical_review_summary is not None
                    else card.get("completion_summary") or card.get("review_summary")
                ),
                2000,
            ),
            "result_summary_source": (
                canonical_review_summary["source"]
                if canonical_review_summary is not None
                else "task_prose"
            ),
            "quality_review": canonical_review_summary or {},
            "usage": {
                str(key)[:80]: value
                for key, value in list((selected_process.get("usage") or {}).items())[:80]
                if isinstance(value, (bool, int, float))
            }
            if isinstance(selected_process.get("usage"), Mapping)
            else {},
        },
        "artifacts": artifact_values[:500],
        "approvals": approval_history,
    }
    return result
