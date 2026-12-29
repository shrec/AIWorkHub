"""Bounded, read-only SDLC outcome metrics from canonical event evidence.

Complete decided-task histories are joined to exact durable reasoning/context attempt receipts
and compared only inside matched route, model, task-family and risk-tier cohorts.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

from . import needfix_store, process_event_ledger, runtime_adapters, task_store, vscode_lm_worker
from . import provider_usage, sdlc_phase_timeline
from .auto_accept_lane import EVENT_AUTO_ACCEPTED, EVENT_DECLINED
from .platform_io import atomic_replace
from .sqlite_readonly import connect_readonly

SCHEMA_ID = "aiworkhub.sdlc_outcome_metrics.v1"
COMPARISON_SCHEMA_ID = "aiworkhub.reasoning_context_outcome_comparison.v1"
ATTEMPT_EVENT_SCHEMA_ID = "aiworkhub.reasoning_context_attempt_event.v1"
DEFAULT_LIMIT = 500
MAX_LIMIT = 2000
MAX_EXCLUDED_LISTED = 25
MAX_COHORTS_LISTED = 50
MAX_LEDGER_BYTES = 128 * 1024 * 1024
MAX_LEDGER_ROW_BYTES = 4 * 1024 * 1024
MAX_LEDGER_ROWS = 20_000
# The NeedFix scan's own bound, independent of the caller's limit (the extra row proves truncation).
MAX_NEEDFIX_ROWS = 20_000
# The only NeedFix columns the escaped-defect scan reads.
_NEEDFIX_SCAN_COLUMNS = (
    "id", "severity", "converted_task_id", "caused_by_json", "attribution_json",
)
PROCESS_LEDGER_REL = (".aiworkhub", "runtime", "process_logs", "process_events.jsonl")
SEVERE_SEVERITIES = frozenset({"critical", "high"})
CLAIM_BOUNDARY = (
    "Observational association within matched route, model, task-family and risk-tier "
    "cohorts only. A sent option is not evidence of provider-internal reasoning, context "
    "capacity is capacity and not consumption, and unobserved cost or time is UNKNOWN and "
    "never extrapolated. No causal quality claim follows."
)
_REJECTION_EVENTS = frozenset({"reject_review", "review_rejected"})
# Events task_store/core write when a card is reworked, retried or replaced without a reject row.
_REWORK_EVENTS = frozenset({
    "blocked_rework_recovery", "retry_terminal", "transient_retry", "superseded",
})
_NOT_FIRST_PASS_EVENTS = _REJECTION_EVENTS | _REWORK_EVENTS
_AUTH_STATUSES = frozenset({401, 403})
_EFFORT_FIELDS = ("requested_profile", "option_status", "option_key", "option_value")
_IDENTITY_NAMES = ("adapter_id", "model")
_FAMILY_BY_TASK_TYPE = {"code": "code", "research": "research", "data_classification": "linguistic"}
_RISK_TIERS = frozenset({"low", "medium", "high", "critical"})
_STATUS_TOKEN = re.compile(r"http_status=([0-9]{3})")
_LABEL = re.compile(r"[a-z][a-z0-9_]{0,63}")
_ATTEMPT_MARKER = b'"reasoning_context_attempt"'
_REVIEW_READY_MARKER = b'"finalization_duration_ms"'
# The isolated launch's running event records its plan's advisor decision under this key.
_ADVISOR_MARKER = b'"advisor_status"'
# A native CLI launch's running event records the applied effort under this key.
_LAUNCH_MARKER = b'"reasoning_effort"'
_LAUNCH_EFFORT_FIELDS = (
    "applied", "applied_key", "context_capacity", "profile", "provider_family", "status",
)
_LAUNCH_STAMP_FIELDS = ("timestamp", "started_at", "created_at")
# The provider's own name for the effort option, by the receipt's provider_family.
_NATIVE_EFFORT_OPTION = {"claude": "effort", "codex": "model_reasoning_effort"}
_NATIVE_CAPACITY_SOURCE = "native_launch_receipt"
ADVISOR_SCHEMA_ID = "aiworkhub.advisor_outcome_partition.v1"
# What the launch records for a route that makes no advisor decision.
ADVISOR_STATUS_NOT_APPLICABLE = "not_applicable"
# ``claude_advisor_decision``'s status for an owner setting of off (pinned by a test).
_ADVISOR_STATUS_OFF = "advisor_off"
ADVISOR_PARTITION_UNKNOWN = "unknown"
# Attempts of one task that recorded different partitions (cost ledger only).
ADVISOR_PARTITION_MIXED = "mixed"
ADVISOR_PARTITIONS: tuple[str, ...] = (
    "off", "opus", "sonnet", "skipped", ADVISOR_STATUS_NOT_APPLICABLE, ADVISOR_PARTITION_UNKNOWN,
)
ADVISOR_CLAIM_BOUNDARY = (
    "Observational association by the advisor decision each attempt recorded at launch. "
    "An attempt launched before the decision was recorded is 'unknown', never 'off'. "
    "No causal quality claim follows."
)


def advisor_partition(status: Any) -> str:
    """The partition of one recorded advisor status; anything unrecorded is ``unknown``.

    ``advisor_applied:<alias>`` is its alias, ``advisor_off`` is ``off``, any
    ``advisor_skipped:<reason>`` is ``skipped`` and the launch's own
    ``not_applicable`` stays itself.  A missing, empty or unrecognised value -- every
    attempt launched before the decision was persisted -- is ``unknown``, never ``off``.
    """

    if not isinstance(status, str):
        return ADVISOR_PARTITION_UNKNOWN
    if status == _ADVISOR_STATUS_OFF:
        return "off"
    if status == ADVISOR_STATUS_NOT_APPLICABLE:
        return ADVISOR_STATUS_NOT_APPLICABLE
    skipped = runtime_adapters.CLAUDE_ADVISOR_SKIPPED_PREFIX
    if status.startswith(skipped) and len(status) > len(skipped):
        return "skipped"
    applied = runtime_adapters.CLAUDE_ADVISOR_APPLIED_PREFIX
    alias = status[len(applied):] if status.startswith(applied) else ""
    # Only an alias the decision can apply (never ``off``) names its own partition.
    if alias != "off" and alias in runtime_adapters.CLAUDE_ADVISOR_CHOICES:
        if alias in ADVISOR_PARTITIONS:
            return alias
    return ADVISOR_PARTITION_UNKNOWN


LESSONS_SCHEMA_ID = "aiworkhub.lessons_outcome_partition.v1"
LESSONS_STATE_DELIVERED = "delivered"
LESSONS_STATE_HELD_OUT = "held_out"
# The states the launch's ``prompt_budget.lessons`` records, in the precedence one task takes.
LESSONS_STATES: tuple[str, ...] = (
    LESSONS_STATE_DELIVERED, LESSONS_STATE_HELD_OUT, "none", "unavailable",
)
# A task none of whose launches recorded a state (launched before the feature existed).
LESSONS_PARTITION_UNKNOWN = "unknown"
LESSONS_PARTITIONS: tuple[str, ...] = (*LESSONS_STATES, LESSONS_PARTITION_UNKNOWN)
# Accepted tasks each of delivered and held_out needs before a comparison is MEASURED.
LESSONS_MIN_ACCEPTED = 20
LESSONS_CLAIM_BOUNDARY = (
    "Observational comparison of accepted tasks by the lessons state their launches recorded. "
    "Only held_out is a control group: those cards had matching lessons withheld or were "
    "never checked. 'none' is not a control group: no matching lesson existed for those "
    "cards, so they differ from delivered cards in more than the lessons. A task launched "
    "before the state was recorded is 'unknown', never 'none' or 'held_out'. The comparison "
    "is MEASURED only with at least 20 accepted tasks in both delivered and held_out, and "
    "no causal claim follows beyond that."
)


def lessons_state_of(row: Mapping[str, Any]) -> str | None:
    """The lessons state a launch event recorded under ``prompt_budget.lessons``, else None."""

    budget = row.get("prompt_budget")
    lessons = budget.get("lessons") if isinstance(budget, Mapping) else None
    state = lessons.get("state") if isinstance(lessons, Mapping) else None
    return state if isinstance(state, str) and state in LESSONS_STATES else None
_ROW_FIELDS = (
    "request_id", "task_id", "adapter_id", "model", "timestamp", "failure_kind", "diagnostic",
)
_ROW_MAPPINGS = (
    ("usage", (
        "role", "cost_observed", "cost_usd", "total_tokens_observed", "total_tokens",
        "advisor_call_count", "advisor_cost_usd",
    )),
    ("provider_error", ("owner", "sealed", "http_status")),
    ("terminal_reason", ("code",)),
)
_USAGE_ROW_FIELDS: tuple[str, ...] = dict(_ROW_MAPPINGS)["usage"]
# These cuts stop before whole segments older than every scanned one, so they cannot hide a
# newer row of a request the scan joined; every other scan cause can.
_OLDER_SEGMENT_CUTS = frozenset({"byte_bound", "row_bound"})
_CARD_CHUNK = 500
# Where a card records its reviewers' reports (read by ``server._review_findings_count``).
# The accepted verdict's reports come first: the terminal verdict is written before any reviewer
# runs, so its list is empty and is read only when the accepted verdict records no report.
_REVIEWER_REPORTS_PATHS: tuple[tuple[str, ...], ...] = (
    ("accept_evidence", "quality_gate", "quality_verdict"),
    ("terminal_review", "evidence", "quality_gate", "quality_verdict"),
)
# A malformed card extracts NULL rather than raising, so it is typed apart from a store error.
_CARD_SQL = (
    "SELECT task_id, CASE WHEN json_valid(card_json) THEN json_extract(card_json, '$.topic', "
    "'$.risk_tier', '$.project_context.task_type', '$.rework_predecessor', "
    + ", ".join("'$." + ".".join(path) + ".reviewer_reports'" for path in _REVIEWER_REPORTS_PATHS)
    + ") END FROM tasks WHERE task_id IN ({})"
)

# CROSS JOIN keeps the newest-first accept scan outermost, so LIMIT can only cut the last history.
# Only acceptance and lane-refusal payloads (both bounded) are loaded; claim and review_ready
# payloads stay unread. NF-2026-00985: a quality-reviewer child task is not a card, so it is
# excluded before LIMIT and can never take a cohort slot (``substr``, not ``LIKE``: the
# prefix's ``_`` is a LIKE wildcard); parameters are (prefix length, prefix, row limit).
_DECIDED_COHORT_SQL = """
SELECT e.event_id AS event_id, e.task_id AS task_id, e.event AS event,
       CASE WHEN e.event IN ('accept_review', 'auto_accept_declined')
            THEN e.payload_json END AS payload_json,
       e.created_at AS created_at
FROM task_events AS a CROSS JOIN task_events AS e ON e.task_id = a.task_id
WHERE a.event = 'accept_review' AND a.task_id <> ''
  AND substr(a.task_id, 1, ?) <> ?
  AND NOT EXISTS (
    SELECT 1 FROM task_events AS later
    WHERE later.task_id = a.task_id AND later.event = 'accept_review'
      AND later.event_id > a.event_id
  )
ORDER BY a.event_id DESC, e.event_id ASC
LIMIT ?
"""


@dataclass(frozen=True)
class DecidedTaskCohort:
    """Decided tasks in read order and which of them had their whole history read."""

    selected: tuple[str, ...]
    complete: frozenset[str]


@dataclass(frozen=True)
class AttemptEvidence:
    """A bounded read of the durable attempt ledger; ``available`` is False when none was read.

    ``truncation_causes`` types every reason ``truncated`` is set; see ``_OLDER_SEGMENT_CUTS``.
    """

    rows: tuple[Mapping[str, Any], ...] = ()
    available: bool = False
    truncated: bool = False
    segments_total: int = 0
    segments_scanned: int = 0
    bytes_scanned: int = 0
    byte_bound: int = MAX_LEDGER_BYTES
    oversized_rows: int = 0
    truncation_causes: tuple[str, ...] = ()
    # Finalization timings of ``review_ready`` rows, read in the same pass as ``rows``.
    review_ready_rows: tuple[Mapping[str, Any], ...] = ()
    # Running launch events carrying a ``reasoning_effort`` mapping (native CLI routes), read in
    # the same pass; the arm of a request that wrote no ``reasoning_context_attempt`` receipt.
    launch_rows: tuple[Mapping[str, Any], ...] = ()
    # ``{request_id, advisor_status}`` of every event that recorded one, read in the same pass.
    advisor_rows: tuple[Mapping[str, Any], ...] = ()
    advisor_rows_truncated: bool = False


@dataclass(frozen=True)
class TaskCardEvidence:
    """Decided tasks' cards; ``available`` is False with a typed ``failure`` when none was read."""

    cards: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    available: bool = False
    failure: str | None = None
    rework_successors: frozenset[str] = frozenset()


def _payload(event: Mapping[str, Any]) -> Mapping[str, Any]:
    value = event.get("payload", event.get("payload_json", {}))
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return value if isinstance(value, Mapping) else {}


# The writer (``task_engine._validate_accepted_outcome_receipt``) also admits these optional
# objects; ``needfix_store``'s strict field set predates them (NF-2026-00985).
_RECEIPT_OPTIONAL_FIELDS = frozenset({"manager_correction", "promotion_merge", "hand_promotion"})


def _receipt_verifies(receipt: Any, *, task_id: str, request_id: str) -> bool:
    """True for an accepted-outcome receipt the accept transaction itself would have sealed.

    A receipt of exactly the base fields keeps ``needfix_store``'s check. A recent accept that a
    manager corrected, merged or promoted by hand carries one optional object, which that check
    refuses, so such an accept read as ``accepted_outcome_unverified``. It is verified instead
    by the writer's own post-accept predicate (shape, task and request binding, and both
    digests); anything that cannot be checked is refused.
    """

    if needfix_store.accepted_outcome_receipt_is_well_formed(
        receipt, task_id=task_id, request_id=request_id
    ):
        return True
    extra = _RECEIPT_OPTIONAL_FIELDS & set(receipt) if isinstance(receipt, Mapping) else set()
    if not extra or not all(isinstance(receipt[name], Mapping) for name in extra):
        return False
    try:
        from . import task_engine

        validated, _reason = task_engine._validate_accepted_outcome_receipt(
            Path("."), {}, task_id, request_id, dict(receipt),
            require_canonical_bytes=False, sealed_evidence=False,
        )
    except ImportError:
        return False
    return validated is not None


def accepted_outcome_identity(
    event: Mapping[str, Any], repository_id: str
) -> dict[str, Any] | None:
    """Extract an accepted identity only when all receipt evidence is present."""

    if str(event.get("event") or "") != "accept_review":
        return None
    payload = _payload(event)
    receipt = payload.get("accepted_outcome_receipt")
    task_id = str(event.get("task_id") or "")
    request_id = str(payload.get("request_id") or "")
    if not _receipt_verifies(receipt, task_id=task_id, request_id=request_id):
        return None
    identity = {
        "schema_id": needfix_store.CAUSED_BY_SCHEMA_ID,
        "repository_id": str(repository_id),
        "task_id": task_id,
        "request_id": request_id,
        "accepted_outcome_receipt": dict(receipt),
    }
    if not all(identity.values()):
        return None
    return identity


def _verified_identity_key(
    identity: Any, repository_id: str
) -> str | None:
    """Canonical key for an exact, locally valid accepted-outcome identity."""

    fields = {
        "schema_id", "repository_id", "task_id", "request_id",
        "accepted_outcome_receipt",
    }
    if not isinstance(identity, Mapping) or set(identity) != fields:
        return None
    if (
        identity.get("schema_id") != needfix_store.CAUSED_BY_SCHEMA_ID
        or identity.get("repository_id") != repository_id
        or not isinstance(identity.get("task_id"), str)
        or not isinstance(identity.get("request_id"), str)
        or not _receipt_verifies(
            identity.get("accepted_outcome_receipt"),
            task_id=identity.get("task_id", ""),
            request_id=identity.get("request_id", ""),
        )
    ):
        return None
    return json.dumps(dict(identity), sort_keys=True, separators=(",", ":"))


def _event_order(item: Mapping[str, Any]) -> tuple[int, str]:
    raw = item.get("event_id") or item.get("seq") or 0
    try:
        sequence = int(raw)
    except (TypeError, ValueError):
        sequence = 0
    return sequence, str(item.get("created_at") or "")


def _seconds_between(start: Any, end: Any) -> float | None:
    """Seconds from ``start`` to ``end``; None when either is missing, unparseable or reversed."""

    try:
        first, last = (
            datetime.fromisoformat(str(value).replace("Z", "+00:00")) for value in (start, end)
        )
        seconds = (
            last.replace(tzinfo=last.tzinfo or timezone.utc)
            - first.replace(tzinfo=first.tzinfo or timezone.utc)
        ).total_seconds()
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


class _Acceptance(NamedTuple):
    """The first verified acceptance of one whole history and what preceded it."""

    rejections: int
    request_id: str
    claim_epoch: int
    identity_key: str
    elapsed_seconds: float | None
    reworks: int = 0
    accepted_at: str = ""

    @property
    def first_pass(self) -> bool:
        return self.rejections == 0 and self.reworks == 0


def _first_verified_acceptance(
    history: Sequence[Mapping[str, Any]], repository_id: str
) -> _Acceptance | None:
    """The first verified acceptance and its rejections, or None when none is verified."""

    ordered = sorted(history, key=_event_order)
    for index, event in enumerate(ordered):
        identity = accepted_outcome_identity(event, repository_id)
        key = _verified_identity_key(identity, repository_id) if identity else None
        if identity is None or key is None:
            continue
        prior_events = [str(prior.get("event") or "") for prior in ordered[:index]]
        return _Acceptance(
            sum(name in _REJECTION_EVENTS for name in prior_events),
            identity["request_id"],
            identity["accepted_outcome_receipt"]["claim_epoch"],
            key,
            _seconds_between(ordered[0].get("created_at"), event.get("created_at")),
            sum(name in _REWORK_EVENTS for name in prior_events),
            str(event.get("created_at") or ""),
        )
    return None


_MIN_THROUGHPUT_ACCEPTED = 5


def _accepted_throughput(
    accepted: Mapping[str, _Acceptance], *, population_cut: bool
) -> dict[str, Any]:
    """Accepted tasks per hour over the min..max accept time; UNKNOWN names its reason."""

    stamps = [item.accepted_at for item in accepted.values()]
    start = end = None
    minutes = 0.0
    parseable = all(stamp and _seconds_between(stamp, stamp) is not None for stamp in stamps)
    if stamps and parseable:
        start = end = stamps[0]
        for stamp in stamps[1:]:
            if _seconds_between(stamp, start) is not None:
                start = stamp
            if _seconds_between(end, stamp) is not None:
                end = stamp
        minutes = (_seconds_between(start, end) or 0.0) / 60
    if len(stamps) < _MIN_THROUGHPUT_ACCEPTED:
        reason = "insufficient_accepted"
    elif population_cut:
        reason = "population_cut"
    elif not parseable or minutes <= 0:
        reason = "window_unmeasurable"
    else:
        reason = None
    return {
        "accepted_count": len(stamps),
        "window_start": start,
        "window_end": end,
        "window_minutes": minutes if parseable and stamps else None,
        "per_hour": round(len(stamps) / (minutes / 60), 3) if reason is None else None,
        "state": "measured" if reason is None else "UNKNOWN",
        "unknown_reason": reason,
    }


class _Joined(NamedTuple):
    """One accepted attempt joined to its exact, verified receipt."""

    route: str
    model: str
    effort: tuple[str | None, ...]
    capacity: tuple[int | None, str]
    cost_usd: float | None
    total_tokens: int | None
    family: str = ""
    risk: str = ""


class _Verdict(NamedTuple):
    """Why one decided task did or did not join an exact attempt receipt."""

    reason: str = ""
    detail: str | None = None
    joined: _Joined | None = None


class _Task(NamedTuple):
    acceptance: _Acceptance
    joined: _Joined
    severe: int
    unknown_severity: int


def _label(value: Any) -> str | None:
    return value if isinstance(value, str) and _LABEL.fullmatch(value) else None


def _observed_cost(usage: Any) -> float | None:
    """Observed cost in USD; an unobserved or unusable price is None, never zero."""

    if not isinstance(usage, Mapping) or usage.get("cost_observed") is not True:
        return None
    cost = usage.get("cost_usd")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return None
    try:
        value = float(cost)
    except OverflowError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _observed_tokens(usage: Any) -> int | None:
    """Observed total tokens; a zero the provider did not report as observed is None."""

    if not isinstance(usage, Mapping) or usage.get("total_tokens_observed") is not True:
        return None
    tokens = usage.get("total_tokens")
    return tokens if type(tokens) is int and tokens >= 0 else None


def _provider_status(row: Mapping[str, Any]) -> int | None:
    """HTTP status from the sealed provider error, else the launcher's own diagnostic token."""

    sealed = row.get("provider_error")
    if (
        isinstance(sealed, Mapping)
        and str(sealed.get("owner") or "").strip().casefold() == "provider"
        and sealed.get("sealed") is True
        and type(sealed.get("http_status")) is int
    ):
        return sealed["http_status"]
    diagnostic = row.get("diagnostic")
    for token in (diagnostic.split(":") if isinstance(diagnostic, str) else ()):
        match = _STATUS_TOKEN.fullmatch(token)
        if match:
            return int(match.group(1))
    return None


def _failure_verdict(row: Mapping[str, Any]) -> _Verdict | None:
    """Type a failed attempt from typed evidence only; None for an attempt that ran to a candidate."""

    if not row.get("failure_kind") and not isinstance(row.get("terminal_reason"), Mapping):
        return None
    status = _provider_status(row)
    if status in runtime_adapters.PROVIDER_REFUSAL_STATUSES:
        reason = "provider_auth_refusal" if status in _AUTH_STATUSES else "provider_quota_refusal"
        return _Verdict(reason, f"http_{status}")
    return _Verdict("attempt_failed_non_provider", _label(row.get("failure_kind")))


def _identity_reason(
    task_id: str,
    acceptance: _Acceptance,
    row: Mapping[str, Any],
    identity: Mapping[str, Any],
    repository_id: str,
) -> str:
    """Empty when the attempt is the accepted claim's own.

    ``foreign`` is any repository, task, request or adapter that is not the accepted one;
    ``stale`` is a claim epoch that is not the accepted epoch, including an unrecorded one.
    """

    pinned = {"repo_id": repository_id, "task_id": task_id, "request_id": acceptance.request_id}
    if (
        any(identity.get(key) != value for key, value in pinned.items())
        or row.get("task_id") != task_id
        or row.get("request_id") != acceptance.request_id
        or row.get("adapter_id") not in (None, identity["adapter_id"])
    ):
        return "attempt_identity_foreign"
    epoch = identity.get("claim_epoch")
    if type(epoch) is not int or epoch != acceptance.claim_epoch:
        return "attempt_identity_stale"
    return ""


def _receipt_verdict(
    acceptance: _Acceptance,
    row: Mapping[str, Any],
    identity: Mapping[str, Any],
    receipt: Mapping[str, Any],
    repository_id: str,
) -> _Verdict:
    if receipt.get("send_state") == "unknown":
        return _Verdict("attempt_receipt_unknown", _label(receipt.get("unknown_reason")))
    # The worker's own validator decides what a valid receipt is, against the pinned identity.
    spec = {
        "request_id": acceptance.request_id, "repo_id": repository_id, "model": identity["model"],
    }
    verified = vscode_lm_worker._reasoning_context_attempt_result(
        {"reasoning_context_attempt": receipt}, spec
    )
    if verified["send_state"] != "sent":
        if verified["unknown_reason"] == "receipt_identity_mismatch":
            return _Verdict("attempt_identity_foreign")
        return _Verdict("attempt_receipt_malformed", _label(verified["unknown_reason"]))
    if verified["option_status"] == "unknown":
        # The host sent the request but could not name the option: not an effort setting.
        return _Verdict("attempt_receipt_unknown", _label(verified["unknown_reason"]))
    usage = row.get("usage")
    return _Verdict(joined=_Joined(
        identity["adapter_id"],
        identity["model"],
        tuple(verified[field] for field in _EFFORT_FIELDS),
        (verified["context_capacity_tokens"], verified["context_capacity_source"]),
        _observed_cost(usage),
        _observed_tokens(usage),
    ))


def _attempt_verdict(
    task_id: str, acceptance: _Acceptance, row: Mapping[str, Any], repository_id: str
) -> _Verdict:
    """Join the accepted request to its durable attempt row, or type why it cannot be joined."""

    attempt = row.get("reasoning_context_attempt")
    if not isinstance(attempt, Mapping):
        return _Verdict("attempt_receipt_missing")
    identity, receipt = attempt.get("identity"), attempt.get("receipt")
    if (
        attempt.get("schema_id") != ATTEMPT_EVENT_SCHEMA_ID
        or not isinstance(receipt, Mapping)
        or not isinstance(identity, Mapping)
        or not all(isinstance(identity.get(key), str) and identity[key] for key in _IDENTITY_NAMES)
    ):
        return _Verdict("attempt_receipt_malformed")
    reason = _identity_reason(task_id, acceptance, row, identity, repository_id)
    if reason:
        return _Verdict(reason)
    return _failure_verdict(row) or _receipt_verdict(
        acceptance, row, identity, receipt, repository_id
    )


def _task_family(card: Mapping[str, Any]) -> str:
    """Routing family of a card; mirrors the cost ledger's partition (pinned by a test)."""

    if str(card.get("topic") or "").strip() == "quality_review":
        return "review"
    context = card.get("project_context")
    task_type = context.get("task_type") if isinstance(context, Mapping) else None
    return _FAMILY_BY_TASK_TYPE.get(str(task_type or "").strip().lower(), "unknown")


def _task_risk(card: Mapping[str, Any]) -> str:
    risk = str(card.get("risk_tier") or "").strip().lower()
    return risk if risk in _RISK_TIERS else "unknown"


def _native_launch_verdict(
    task_id: str, launch: Mapping[str, Any] | None, ready: Mapping[str, Any] | None
) -> _Verdict:
    """Join a native CLI request to the effort its launch event recorded, or type why not.

    The effort is read from the launch receipt only; nothing here infers or defaults one.
    """

    if launch is None:
        return _Verdict("attempt_receipt_not_written_by_route")
    owner = launch.get("task_id")
    if not isinstance(owner, str) or not owner:
        return _Verdict("attempt_receipt_malformed", "launch_task_missing")
    ready_owner = ready.get("task_id") if ready is not None else None
    if owner != task_id or (ready_owner is not None and ready_owner != task_id):
        return _Verdict("attempt_identity_foreign")
    effort = launch.get("reasoning_effort")
    if not isinstance(effort, Mapping):
        return _Verdict("attempt_receipt_malformed", "launch_effort_missing")
    if effort.get("applied") is not True:
        return _Verdict("attempt_receipt_malformed", "launch_effort_not_applied")
    names = tuple(launch.get(key) for key in _IDENTITY_NAMES)
    if not all(isinstance(name, str) and name for name in names):
        return _Verdict("attempt_receipt_malformed", "launch_identity_missing")
    option = _NATIVE_EFFORT_OPTION.get(effort.get("provider_family"))
    if option is None:
        return _Verdict("attempt_receipt_malformed", "launch_provider_family_unknown")
    setting = (effort.get("profile"), effort.get("status"), option, effort.get("applied_key"))
    if not all(isinstance(item, str) and item for item in (setting[0], setting[1], setting[3])):
        return _Verdict("attempt_receipt_malformed", "launch_effort_incomplete")
    capacity = effort.get("context_capacity")
    usage = ready.get("usage") if ready is not None else None
    return _Verdict(joined=_Joined(
        names[0],
        names[1],
        setting,
        (capacity if type(capacity) is int and capacity >= 0 else None, _NATIVE_CAPACITY_SOURCE),
        _observed_cost(usage),
        _observed_tokens(usage),
    ))


def _task_verdict(
    task_id: str,
    acceptance: _Acceptance,
    indexed: Mapping[str, Mapping[str, Any]],
    attempts: AttemptEvidence,
    cards: TaskCardEvidence,
    repository_id: str,
    ready_requests: frozenset[str] = frozenset(),
    launches: Mapping[str, Mapping[str, Any]] | None = None,
    ready_rows: Mapping[str, Mapping[str, Any]] | None = None,
) -> _Verdict:
    """Type one decided task: joined to its exact attempt and matchable, or excluded."""

    if not attempts.available:
        return _Verdict("attempt_ledger_unavailable")
    request_id = acceptance.request_id
    row = indexed.get(request_id)
    if row is not None:
        verdict = _attempt_verdict(task_id, acceptance, row, repository_id)
    elif request_id in ready_requests:
        # NF-2026-00985: a request whose terminal ``review_ready`` line was read but carries no
        # receipt ran on a route that writes none (only VS Code LM launches do); it was not
        # missed by the scan, so it is neither ``missing`` nor ``outside_scan_bound``.
        # NF-2026-00949: a native CLI launch's own event names the effort it applied.
        verdict = _native_launch_verdict(
            task_id, (launches or {}).get(request_id), (ready_rows or {}).get(request_id)
        )
    else:
        # Only a complete scan can call an absent row missing; a cut scan can only say UNKNOWN.
        return _Verdict(
            "attempt_receipt_outside_scan_bound" if attempts.truncated else "attempt_receipt_missing"
        )
    if verdict.joined is None:
        return verdict
    # An unread card store says nothing about family or risk; only a read card can lack them.
    if not cards.available:
        return _Verdict("task_card_unavailable", cards.failure)
    card = cards.cards.get(task_id)
    if card is None:
        return _Verdict("task_card_missing")
    family, risk = _task_family(card), _task_risk(card)
    if family == "unknown":
        return _Verdict("task_family_unknown")
    if risk == "unknown":
        return _Verdict("risk_tier_unknown")
    return _Verdict(joined=verdict.joined._replace(family=family, risk=risk))


def _card_evidence(
    task_cards: TaskCardEvidence | Mapping[str, Mapping[str, Any]] | None,
) -> TaskCardEvidence:
    if isinstance(task_cards, TaskCardEvidence):
        return task_cards
    if task_cards is None:
        return TaskCardEvidence(failure="not_supplied")
    successors = frozenset(
        task_id for task_id, card in task_cards.items()
        if isinstance(card, Mapping) and card.get("rework_predecessor")
    )
    return TaskCardEvidence(task_cards, available=True, rework_successors=successors)


def _is_reviewer_card(task_id: str, cards: TaskCardEvidence) -> bool:
    """True for a quality-reviewer child task: its minted id, or a card with that topic."""

    if sdlc_phase_timeline.is_reviewer_task(task_id):
        return True
    card = cards.cards.get(task_id)
    return isinstance(card, Mapping) and str(card.get("topic") or "").strip() == "quality_review"


def _index_attempts(
    rows: Sequence[Mapping[str, Any]], stamp: str = "timestamp",
) -> tuple[dict[str, Mapping[str, Any]], int]:
    """Newest row per request id by ``stamp``, and how many rows a newer one superseded."""

    newest: dict[str, Mapping[str, Any]] = {}
    seen = 0
    for row in rows:
        request_id = row.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            continue
        seen += 1
        held = newest.get(request_id)
        if held is None or str(row.get(stamp) or "") >= str(held.get(stamp) or ""):
            newest[request_id] = row
    return newest, seen - len(newest)


def _accepted_attempt_usage(attempts: AttemptEvidence) -> dict[str, Any]:
    """Usage per request id: the newest receipt row's, else the newest ``review_ready`` row's.

    Only VS Code LM launches write a ``reasoning_context_attempt`` receipt; every other
    route's observed usage lives on its terminal ``review_ready`` event (the same line a
    receipt is on when there is one). A request with neither stays absent, so its cost is
    UNKNOWN, never zero.
    """

    ready, _ = _index_attempts(attempts.review_ready_rows, "finished_at")
    usage: dict[str, Any] = {key: row.get("usage") for key, row in ready.items()}
    receipts, _ = _index_attempts(attempts.rows)
    for request_id, row in receipts.items():
        if isinstance(row.get("usage"), Mapping) or request_id not in usage:
            usage[request_id] = row.get("usage")
    return usage


def _severity_by_identity(
    needfix_rows: Sequence[Mapping[str, Any]], repository_id: str
) -> dict[str, tuple[int, int]]:
    """(severe, unknown-severity) NeedFix counts for each exact accepted-outcome identity."""

    counts: dict[str, list[int]] = {}
    for row in needfix_rows:
        key = _verified_identity_key(row.get("caused_by"), repository_id)
        if key is None:
            continue
        severity = row.get("severity")
        tally = counts.setdefault(key, [0, 0])
        if isinstance(severity, str) and severity in SEVERE_SEVERITIES:
            tally[0] += 1
        elif not isinstance(severity, str) or severity not in needfix_store.SEVERITIES:
            tally[1] += 1
    return {key: (severe, unknown) for key, (severe, unknown) in counts.items()}


def _arm_id(effort: Sequence[str | None]) -> str:
    return "|".join(part or "-" for part in effort)


def _metric(
    numerator: float | int | None,
    denominator: int,
    covered: int,
    total: int,
    truncated: bool,
    **extra: Any,
) -> dict[str, Any]:
    """One metric with its sample size, denominator, coverage, UNKNOWN count and truncation."""

    return {
        "numerator": numerator,
        "denominator": denominator,
        "sample_size": covered,
        "evidence_covered": covered,
        "evidence_total": total,
        "unknown": total - covered,
        "truncated": truncated,
        **extra,
    }


def _observed_metric(
    values: Sequence[float | None], truncated: bool, digits: int | None = None
) -> dict[str, Any]:
    """A sum over the observed values only: UNKNOWN (None) when none was observed, never zero."""

    observed = [value for value in values if value is not None]
    numerator = None
    if observed:
        numerator = sum(observed) if digits is None else round(sum(observed), digits)
    return _metric(numerator, len(observed), len(observed), len(values), truncated)


def _arm_metrics(tasks: Sequence[_Task], cut: bool, needfix_cut: bool) -> dict[str, Any]:
    count = len(tasks)
    capacity = [task.joined.capacity for task in tasks]
    sizes = [size for size, _ in capacity if size is not None]
    return {
        "first_pass_acceptance": _metric(
            sum(task.acceptance.first_pass for task in tasks), count, count, count, cut
        ),
        "review_rounds_per_accepted_task": _metric(
            sum(task.acceptance.rejections + 1 for task in tasks), count, count, count, cut
        ),
        "severe_findings": _metric(
            sum(task.severe for task in tasks),
            count,
            0 if needfix_cut else count,
            count,
            cut or needfix_cut,
            unknown_severity=sum(task.unknown_severity for task in tasks),
        ),
        "elapsed_seconds": _observed_metric(
            [task.acceptance.elapsed_seconds for task in tasks], cut, 3
        ),
        "accepted_attempt_total_tokens": _observed_metric(
            [task.joined.total_tokens for task in tasks], cut
        ),
        "accepted_attempt_cost_usd": _observed_metric(
            [task.joined.cost_usd for task in tasks], cut, 6
        ),
        "context_capacity": {
            **_metric(None, len(sizes), len(sizes), count, cut),
            "sources": dict(sorted(Counter(source for _, source in capacity).items())),
            "tokens_min": min(sizes, default=None),
            "tokens_max": max(sizes, default=None),
            "basis": "model_capacity_not_consumption",
        },
    }


def _cohort_rows(
    cells: Mapping[tuple[str, ...], Mapping[tuple[str | None, ...], Sequence[_Task]]],
    cut: bool,
    needfix_cut: bool,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for cell in sorted(cells):
        arms = cells[cell]
        for effort in sorted(arms, key=_arm_id):
            rows.append({
                "route": cell[0],
                "model": cell[1],
                "task_family": cell[2],
                "risk_tier": cell[3],
                "arm_id": _arm_id(effort),
                "effort_setting": dict(zip(_EFFORT_FIELDS, effort)),
                "comparable": len(arms) > 1,
                "cell_effort_settings": len(arms),
                "sample_size": len(arms[effort]),
                "metrics": _arm_metrics(arms[effort], cut, needfix_cut),
            })
    return rows


def _ledger_summary(
    attempts: AttemptEvidence,
    indexed: Mapping[str, Mapping[str, Any]],
    superseded: int,
    accepted: Mapping[str, _Acceptance],
) -> dict[str, Any]:
    matched = {task.request_id for task in accepted.values()}.intersection(indexed)
    return {
        "available": attempts.available,
        "truncated": attempts.truncated,
        "truncation_reasons": list(attempts.truncation_causes),
        "segments_total": attempts.segments_total,
        "segments_scanned": attempts.segments_scanned,
        "bytes_scanned": attempts.bytes_scanned,
        "byte_bound": attempts.byte_bound,
        "oversized_rows_skipped": attempts.oversized_rows,
        "receipt_rows": len(indexed),
        "receipt_rows_superseded": superseded,
        "receipt_rows_unmatched": len(indexed) - len(matched),
    }


def _compare_matched_outcomes(
    selected: Sequence[str],
    excluded: Sequence[Mapping[str, str]],
    accepted: Mapping[str, _Acceptance],
    attempts: AttemptEvidence,
    cards: TaskCardEvidence,
    needfix_rows: Sequence[Mapping[str, Any]],
    *,
    repository_id: str,
    population_cut: bool,
    needfix_cut: bool,
) -> dict[str, Any]:
    """Join complete decided tasks to exact attempt receipts; compare matched cohorts only."""

    unjoined = {entry["task_id"]: entry["reason"] for entry in excluded}
    indexed, superseded = _index_attempts(attempts.rows)
    severity = _severity_by_identity(needfix_rows, repository_id)
    reasons: Counter[str] = Counter()
    statuses: Counter[str] = Counter()
    listed: list[dict[str, str]] = []
    cells: dict[tuple[str, ...], dict[tuple[str | None, ...], list[_Task]]] = {}
    ready_requests = frozenset(
        row["request_id"] for row in attempts.review_ready_rows
        if isinstance(row.get("request_id"), str) and row["request_id"]
    )
    launches, _ = _index_attempts(attempts.launch_rows)
    ready_rows, _ = _index_attempts(attempts.review_ready_rows, "finished_at")
    for task_id in selected:
        if task_id in accepted:
            verdict = _task_verdict(
                task_id, accepted[task_id], indexed, attempts, cards, repository_id,
                ready_requests, launches, ready_rows,
            )
        else:
            verdict = _Verdict(unjoined[task_id])
        joined = verdict.joined
        if joined is None:
            reasons[verdict.reason] += 1
            detail = {"detail": verdict.detail} if verdict.detail else {}
            listed.append({"task_id": task_id, "reason": verdict.reason, **detail})
            continue
        acceptance = accepted[task_id]
        statuses[joined.effort[1]] += 1
        cell = (joined.route, joined.model, joined.family, joined.risk)
        cells.setdefault(cell, {}).setdefault(joined.effort, []).append(
            _Task(acceptance, joined, *severity.get(acceptance.identity_key, (0, 0)))
        )

    joined_count = sum(len(tasks) for arms in cells.values() for tasks in arms.values())
    comparable_cells = [cell for cell, arms in cells.items() if len(arms) > 1]
    comparable = sum(len(tasks) for cell in comparable_cells for tasks in cells[cell].values())
    unmatched = joined_count - comparable
    # A cut that only dropped older whole segments matters only if it left a decided task
    # unjoined; any other (or untyped) cause may hide a newer row of an already joined request.
    older_only = bool(attempts.truncation_causes) and set(attempts.truncation_causes) <= (
        _OLDER_SEGMENT_CUTS
    )
    scan_cut = attempts.truncated and (
        not older_only or bool(reasons["attempt_receipt_outside_scan_bound"])
    )
    cohorts = _cohort_rows(cells, population_cut or scan_cut, needfix_cut)
    if comparable:
        state = "MATCHED_OBSERVATIONAL"
    else:
        state = "NO_MATCHED_COHORT" if joined_count else "UNKNOWN"
    return {
        "schema_id": COMPARISON_SCHEMA_ID,
        "state": state,
        "claim_boundary": CLAIM_BOUNDARY,
        "attempt_ledger": _ledger_summary(attempts, indexed, superseded, accepted),
        "population": {
            "selected": len(selected),
            "joined": joined_count,
            "comparable": comparable,
            "unmatched": unmatched,
            "unmatched_reasons": {"single_effort_arm": unmatched} if unmatched else {},
            "option_status_counts": dict(sorted(statuses.items())),
            "excluded": dict(sorted(reasons.items())),
            "excluded_listed": sorted(listed, key=lambda entry: entry["task_id"])[
                :MAX_EXCLUDED_LISTED
            ],
            "excluded_truncated": len(listed) > MAX_EXCLUDED_LISTED,
            "truncated": population_cut,
        },
        "cells": {"total": len(cells), "comparable": len(comparable_cells)},
        "cohorts": cohorts[:MAX_COHORTS_LISTED],
        "cohorts_truncated": len(cohorts) > MAX_COHORTS_LISTED,
    }


REFUSAL_NO_LANE_ATTEMPT = "no_lane_attempt"
REFUSAL_REASONS_UNRECORDED = "reasons_unrecorded"
# ``by_detail`` keeps at most this many full reason strings (most common first).
REFUSAL_DETAIL_MAX_KEYS = 50


def auto_accept_refusals(
    per_task: Mapping[str, Sequence[Mapping[str, Any]]], task_ids: Sequence[str]
) -> dict[str, Any]:
    """Lane candidates without an ``auto_accepted`` event, counted by recorded refusal reason.

    A candidate is a verified-accepted task the lane can reach (no reviewer card). Its newest
    ``auto_accept_declined`` payload gives the reasons; each distinct reason prefix (before
    ``:``) counts the candidate once. A declined event with no readable reason is
    ``reasons_unrecorded`` and a refused candidate with no declined event is
    ``no_lane_attempt``: neither is dropped nor guessed. ``by_detail`` counts each distinct
    full reason string of that newest event once per candidate, capped at
    ``REFUSAL_DETAIL_MAX_KEYS`` (most common kept, ties by name), sorted by name.
    """

    candidates = [t for t in task_ids if not sdlc_phase_timeline.is_reviewer_task(t)]
    by_reason: Counter[str] = Counter()
    by_detail: Counter[str] = Counter()
    refused = 0
    for task_id in candidates:
        history = per_task.get(task_id, ())
        if any(str(event.get("event") or "") == EVENT_AUTO_ACCEPTED for event in history):
            continue
        refused += 1
        declined = [e for e in history if str(e.get("event") or "") == EVENT_DECLINED]
        if not declined:
            by_reason[REFUSAL_NO_LANE_ATTEMPT] += 1
            continue
        reasons = _payload(declined[-1]).get("reasons")
        readable = [
            reason for reason in (reasons if isinstance(reasons, list) else [])
            if isinstance(reason, str) and reason.split(":", 1)[0].strip()
        ]
        prefixes = {reason.split(":", 1)[0].strip() for reason in readable}
        for prefix in prefixes or {REFUSAL_REASONS_UNRECORDED}:
            by_reason[prefix] += 1
        for detail in set(readable):
            by_detail[detail] += 1
    kept = sorted(by_detail.items(), key=lambda item: (-item[1], item[0]))
    return {
        "candidates": len(candidates),
        "refused": refused,
        "by_reason": dict(sorted(by_reason.items())),
        "by_detail": dict(sorted(kept[:REFUSAL_DETAIL_MAX_KEYS])),
        "event": EVENT_DECLINED,
    }


def auto_accepted_count(
    per_task: Mapping[str, Sequence[Mapping[str, Any]]], task_ids: Sequence[str]
) -> int:
    """How many of ``task_ids`` carry the lane's ``auto_accepted`` task event."""

    return sum(
        1
        for task_id in task_ids
        if any(
            str(event.get("event") or "") == EVENT_AUTO_ACCEPTED
            for event in per_task.get(task_id, ())
        )
    )


def _advisor_index(rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Each request's advisor partition; requests whose records disagree are ``unknown``."""

    seen: dict[str, set[str]] = {}
    for row in rows:
        request_id = row.get("request_id")
        if isinstance(request_id, str) and request_id:
            seen.setdefault(request_id, set()).add(advisor_partition(row.get("advisor_status")))
    return {
        request_id: next(iter(found)) if len(found) == 1 else ADVISOR_PARTITION_UNKNOWN
        for request_id, found in seen.items()
    }


def _recorded_reports(card: Any, path: tuple[str, ...]) -> list[Mapping[str, Any]]:
    """The reviewer reports a card records at ``path``; empty when it records none."""

    node: Any = card
    for key in path:
        if not isinstance(node, Mapping):
            return []
        node = node.get(key)
    reports = node.get("reviewer_reports") if isinstance(node, Mapping) else None
    if not isinstance(reports, list):
        return []
    return [report for report in reports if isinstance(report, Mapping)]


def review_findings_count(card: Any) -> int | None:
    """Reviewer findings a card records; None when no path records a reviewer report.

    The one implementation: ``server._review_findings_count`` delegates here. The accepted
    verdict's reports are read first; the terminal verdict's only when the first records none.
    A count is reported only when at least one reviewer report (a mapping) was recorded; no
    reports, including an empty list, is unmeasured, never a clean review of 0 findings.
    """

    for path in _REVIEWER_REPORTS_PATHS:
        recorded = _recorded_reports(card, path)
        if recorded:
            return sum(
                len(findings)
                for report in recorded
                if isinstance(findings := report.get("findings"), list)
            )
    return None


def _reviewer_findings(cards: TaskCardEvidence, task_id: str) -> int | None:
    """Reviewer findings the task's card records; None when its reviews were never read."""

    card = cards.cards.get(task_id) if cards.available else None
    return None if card is None else review_findings_count(card)


def _per_accepted(metric: Mapping[str, Any], count: int, digits: int) -> float | None:
    """``numerator / count`` only when every member was observed; otherwise UNKNOWN."""

    if count == 0 or metric["unknown"] or metric["numerator"] is None:
        return None
    return round(metric["numerator"] / count, digits)


def _advisor_outcomes(
    accepted: Mapping[str, _Acceptance],
    attempts: AttemptEvidence,
    *,
    population_cut: bool,
    cards: TaskCardEvidence | None = None,
) -> dict[str, Any]:
    """Accepted outcomes split by the advisor decision of each task's accepted attempt.

    The denominator is the verified-accepted, whole-history population the first-pass and
    review-round metrics use. An accepted attempt with no recorded decision is ``unknown``;
    cost is the accepted attempt's observed cost, so an unobserved one makes the cost per
    accepted outcome UNKNOWN, never zero. Advisor calls and cost share come from the same
    accepted attempt's usage and reviewer findings from the task's card; each per-task
    rate is UNKNOWN (None) as soon as one member's value was not recorded.
    """

    statuses = _advisor_index(attempts.advisor_rows)
    usage = _accepted_attempt_usage(attempts)
    card_evidence = cards if cards is not None else TaskCardEvidence(failure="not_supplied")
    truncated = population_cut or attempts.truncated or attempts.advisor_rows_truncated
    grouped: dict[str, list[tuple[str, _Acceptance]]] = {
        partition: [] for partition in ADVISOR_PARTITIONS
    }
    for task_id, acceptance in accepted.items():
        partition = statuses.get(acceptance.request_id, ADVISOR_PARTITION_UNKNOWN)
        grouped[partition].append((task_id, acceptance))
    partitions: dict[str, Any] = {}
    for partition, members in grouped.items():
        count = len(members)
        attempt_usage = [usage.get(task.request_id) for _, task in members]
        calls = _observed_metric(
            [provider_usage.observed_advisor_call_count(item) for item in attempt_usage],
            truncated,
        )
        findings = _observed_metric(
            [_reviewer_findings(card_evidence, task_id) for task_id, _ in members], truncated
        )
        # Wall clock is deliberately absent: it needs event created_at, which only the
        # store read carries, so the store and pure aggregate would disagree on it.
        partitions[partition] = {
            **_outcome_core(members, attempt_usage, truncated),
            # NF-2026-01095: what the advisor actually did on the accepted attempt.
            "advisor_calls_total": calls,
            "advisor_calls_per_attempt": _per_accepted(calls, count, 6),
            "advisor_cost_usd": _observed_metric(
                [provider_usage.observed_advisor_cost_usd(item) for item in attempt_usage],
                truncated,
                6,
            ),
            "reviewer_findings_total": findings,
            "reviewer_findings_per_accepted_task": _per_accepted(findings, count, 6),
        }
    return {
        "schema_id": ADVISOR_SCHEMA_ID,
        "claim_boundary": ADVISOR_CLAIM_BOUNDARY,
        "denominator": len(accepted),
        "evidence": "read" if attempts.available else "UNKNOWN",
        "truncated": truncated,
        "partitions": partitions,
    }


def _outcome_core(
    members: Sequence[tuple[str, _Acceptance]],
    attempt_usage: Sequence[Any],
    truncated: bool,
) -> dict[str, Any]:
    """What every partition of accepted tasks reports: counts, rework, rounds and observed cost.

    ``attempt_usage`` is the accepted attempt's usage of each member, in member order. An
    unobserved cost makes the cost per accepted outcome UNKNOWN, never zero.
    """

    count = len(members)
    cost = _observed_metric([_observed_cost(item) for item in attempt_usage], truncated, 6)
    if count == 0:
        state, per_accepted = "UNMEASURED", None
    elif cost["unknown"]:
        state, per_accepted = "UNKNOWN", None
    else:
        state, per_accepted = "MEASURED", round(cost["numerator"] / count, 6)
    return {
        "accepted": count,
        "reject_or_rework": _metric(
            sum(not task.first_pass for _, task in members), count, count, count, truncated
        ),
        "review_rounds_per_accepted_task": _metric(
            sum(task.rejections + 1 for _, task in members), count, count, count, truncated
        ),
        "accepted_attempt_cost_usd": cost,
        "cost_per_accepted_outcome_usd": per_accepted,
        "cost_state": state,
    }


def _lessons_index(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Lessons states recorded per task id and per request id; unrecorded rows add nothing."""

    by_task: dict[str, set[str]] = {}
    by_request: dict[str, set[str]] = {}
    for row in rows:
        state = row.get("lessons_state")
        if not isinstance(state, str) or state not in LESSONS_STATES:
            continue
        request_id, task_id = row.get("request_id"), row.get("task_id")
        if isinstance(request_id, str) and request_id:
            by_request.setdefault(request_id, set()).add(state)
        if isinstance(task_id, str) and task_id:
            by_task.setdefault(task_id, set()).add(state)
    return by_task, by_request


def lessons_partition(states: Collection[str]) -> str:
    """One task's partition from the states of its launches; none recorded is ``unknown``.

    Precedence: delivered, held_out, none, unavailable. A task launched before the lessons
    state was recorded is ``unknown``, never ``none`` or ``held_out``.
    """

    for state in LESSONS_STATES:
        if state in states:
            return state
    return LESSONS_PARTITION_UNKNOWN


def _lessons_comparison(
    grouped: Mapping[str, Sequence[tuple[str, _Acceptance]]],
) -> dict[str, Any]:
    """First-pass share of delivered against held_out; MEASURED only with enough of both."""

    groups: dict[str, dict[str, Any]] = {}
    for name in (LESSONS_STATE_DELIVERED, LESSONS_STATE_HELD_OUT):
        members = grouped[name]
        first_pass = sum(1 for _, task in members if task.first_pass)
        groups[name] = {
            "accepted": len(members),
            "first_pass": first_pass,
            "first_pass_share": round(first_pass / len(members), 6) if members else None,
        }
    measured = all(group["accepted"] >= LESSONS_MIN_ACCEPTED for group in groups.values())
    delivered, held_out = groups[LESSONS_STATE_DELIVERED], groups[LESSONS_STATE_HELD_OUT]
    if not measured:
        # Below the minimum the counts are reported, never a share that invites a reading.
        for group in groups.values():
            group["first_pass_share"] = None
    return {
        "state": "MEASURED" if measured else "INSUFFICIENT",
        "minimum_accepted_per_group": LESSONS_MIN_ACCEPTED,
        **groups,
        "first_pass_share_difference": (
            round(delivered["first_pass_share"] - held_out["first_pass_share"], 6)
            if measured else None
        ),
    }


def _lessons_outcomes(
    accepted: Mapping[str, _Acceptance],
    attempts: AttemptEvidence,
    *,
    population_cut: bool,
) -> dict[str, Any]:
    """Accepted outcomes split by the lessons state of each accepted task's launches.

    Same population, helpers and rows as ``_advisor_outcomes``. The holdout is decided per task
    id and a rework relaunch has its own request id, so a task is keyed by the states of all its
    launches when the rows carry its id, else by its accepted request's own rows.
    """

    by_task, by_request = _lessons_index(attempts.advisor_rows)
    usage = _accepted_attempt_usage(attempts)
    truncated = population_cut or attempts.truncated or attempts.advisor_rows_truncated
    grouped: dict[str, list[tuple[str, _Acceptance]]] = {
        partition: [] for partition in LESSONS_PARTITIONS
    }
    for task_id, acceptance in accepted.items():
        states = by_task.get(task_id) or by_request.get(acceptance.request_id) or ()
        grouped[lessons_partition(states)].append((task_id, acceptance))
    return {
        "schema_id": LESSONS_SCHEMA_ID,
        "claim_boundary": LESSONS_CLAIM_BOUNDARY,
        "denominator": len(accepted),
        "evidence": "read" if attempts.available else "UNKNOWN",
        "truncated": truncated,
        "partitions": {
            partition: _outcome_core(
                members, [usage.get(task.request_id) for _, task in members], truncated
            )
            for partition, members in grouped.items()
        },
        "comparison": _lessons_comparison(grouped),
    }


def aggregate(
    task_events: Sequence[Mapping[str, Any]],
    needfix_rows: Sequence[Mapping[str, Any]],
    *,
    repository_id: str,
    limit: int = DEFAULT_LIMIT,
    cohort: DecidedTaskCohort | None = None,
    attempts: AttemptEvidence | None = None,
    task_cards: TaskCardEvidence | Mapping[str, Mapping[str, Any]] | None = None,
    phase_evidence: sdlc_phase_timeline.PhaseEvidence | None = None,
) -> dict[str, Any]:
    """Compute bounded aggregates without consulting prose or mutable status."""

    cap = max(1, min(int(limit), MAX_LIMIT))
    events = list(task_events)[:cap]
    rows = list(needfix_rows)[:MAX_NEEDFIX_ROWS]
    events_truncated = len(task_events) > cap
    unique: dict[str, Mapping[str, Any]] = {}
    for index, event in enumerate(events):
        event_id = str(event.get("event_id") or event.get("seq") or f"row:{index}")
        unique.setdefault(event_id, event)

    per_task: dict[str, list[Mapping[str, Any]]] = {}
    identities: set[str] = set()
    for event in unique.values():
        task_id = str(event.get("task_id") or "")
        if task_id:
            per_task.setdefault(task_id, []).append(event)
        identity = accepted_outcome_identity(event, repository_id)
        if identity is not None:
            key = _verified_identity_key(identity, repository_id)
            if key is not None:
                identities.add(key)

    # Only decided tasks whose whole history was read enter the outcome metrics.
    card_evidence = _card_evidence(task_cards)
    # NF-2026-00985: a quality-reviewer child task is not a card in any cohort; its cost belongs
    # to the reviewed card's review phase.
    per_task = {
        task_id: history for task_id, history in per_task.items()
        if not _is_reviewer_card(task_id, card_evidence)
    }
    if cohort is None:
        decided = sorted(
            task_id for task_id, history in per_task.items()
            if any(str(event.get("event") or "") == "accept_review" for event in history)
        )
        cohort = DecidedTaskCohort(
            tuple(decided), frozenset() if events_truncated else frozenset(decided)
        )
    selected = tuple(
        task_id for task_id in cohort.selected if not _is_reviewer_card(task_id, card_evidence)
    )
    # A selected task with no events in hand can never be vouched for.
    complete = cohort.complete.intersection(per_task)
    accepted_tasks = 0
    first_pass = 0
    review_rounds = 0
    rework_successors = 0
    incomplete_tasks = 0
    unknown_tasks = 0
    excluded: list[dict[str, str]] = []
    accepted: dict[str, _Acceptance] = {}
    for task_id in selected:
        if task_id not in complete:
            incomplete_tasks += 1
            excluded.append({"task_id": task_id, "reason": "history_incomplete"})
            continue
        acceptance = _first_verified_acceptance(per_task[task_id], repository_id)
        if acceptance is None:
            unknown_tasks += 1
            excluded.append({"task_id": task_id, "reason": "accepted_outcome_unverified"})
            continue
        if task_id in card_evidence.rework_successors:
            acceptance = acceptance._replace(reworks=acceptance.reworks + 1)
            rework_successors += 1
        accepted[task_id] = acceptance
        accepted_tasks += 1
        first_pass += int(acceptance.first_pass)
        review_rounds += acceptance.rejections + 1

    # Only a NeedFix converted into a task is attributable; the store verified and froze
    # caused_by at write time, so a canonical identity counts whatever the event window holds.
    attributable = 0
    attributed = 0
    non_card = 0
    unknown = 0
    excluded_unconverted = 0
    outside_event_window = 0
    for row in rows:
        if not str(row.get("converted_task_id") or "").strip():
            excluded_unconverted += 1
            continue
        attributable += 1
        key = _verified_identity_key(row.get("caused_by"), repository_id)
        if key is not None:
            attributed += 1
            outside_event_window += int(key not in identities)
            continue
        disposition = row.get("attribution_json")
        if isinstance(disposition, Mapping) and disposition.get("state") == "non_card_change":
            non_card += 1
            continue
        unknown += 1

    return {
        "schema_id": SCHEMA_ID,
        "readonly": True,
        "population_bounds": {
            "limit": cap,
            "task_events_scanned": len(events),
            "canonical_events_after_deduplication": len(unique),
            "needfix_rows_scanned": len(rows),
            "task_events_truncated": events_truncated,
            "needfix_row_bound": MAX_NEEDFIX_ROWS,
            "needfix_rows_truncated": len(needfix_rows) > MAX_NEEDFIX_ROWS,
        },
        "decided_task_cohort": {
            "selected": len(selected),
            "complete": accepted_tasks,
            "incomplete": incomplete_tasks,
            "unknown": unknown_tasks,
            "truncated": events_truncated,
            "excluded": excluded[:MAX_EXCLUDED_LISTED],
            "excluded_truncated": len(excluded) > MAX_EXCLUDED_LISTED,
        },
        "first_pass_acceptance": {
            "numerator": first_pass,
            "denominator": accepted_tasks,
            "evidence_covered": accepted_tasks,
            "evidence_total": len(per_task),
        },
        "first_pass_acceptance_basis": {
            "counted_events": sorted(_NOT_FIRST_PASS_EVENTS),
            "rework_successors": rework_successors,
            "rework_predecessor_evidence": "read" if card_evidence.available else "UNKNOWN",
            "unknown_reason": None if card_evidence.available else card_evidence.failure,
        },
        "review_rounds_per_accepted_task": {
            "numerator": review_rounds,
            "denominator": accepted_tasks,
            "evidence_covered": accepted_tasks,
            "evidence_total": len(per_task),
        },
        # NF-2026-02103: verified-accepted tasks the auto-accept lane accepted.
        "auto_accepted": {
            "numerator": auto_accepted_count(per_task, tuple(accepted)),
            "denominator": accepted_tasks,
            # Reviewer cards are no longer in ``accepted`` (NF-2026-00985), so this equals the
            # denominator; the key stays because other tests pin the exact shape.
            "lane_denominator": sum(
                1 for task_id in accepted if not sdlc_phase_timeline.is_reviewer_task(task_id)
            ),
            "event": EVENT_AUTO_ACCEPTED,
        },
        # NF-2026-02596: why the lane refused the candidates it did not accept. A sibling of
        # ``auto_accepted``, whose exact shape other tests pin; it only counts, never decides.
        "auto_accept_refusals": auto_accept_refusals(per_task, tuple(accepted)),
        # The same verified-accepted, whole-history denominator, split by the advisor
        # decision the accepted attempt recorded at launch.
        "by_advisor_status": _advisor_outcomes(
            accepted,
            attempts if attempts is not None else AttemptEvidence(),
            population_cut=events_truncated,
            cards=card_evidence,
        ),
        # NF-2026-03102: the same population split by the lessons state of the task's launches.
        "by_lessons": _lessons_outcomes(
            accepted,
            attempts if attempts is not None else AttemptEvidence(),
            population_cut=events_truncated,
        ),
        "escaped_defect_attribution": {
            "numerator": attributed,
            "denominator": attributable,
            "evidence_covered": attributed + non_card,
            "evidence_total": attributable,
            "non_card": non_card,
            "unknown_unattributed": unknown,
            "excluded_unconverted": excluded_unconverted,
            "outside_event_window": outside_event_window,
        },
        "reasoning_context_outcome_comparison": _compare_matched_outcomes(
            selected,
            excluded,
            accepted,
            attempts if attempts is not None else AttemptEvidence(),
            card_evidence,
            rows,
            repository_id=repository_id,
            population_cut=events_truncated,
            needfix_cut=len(needfix_rows) > MAX_NEEDFIX_ROWS,
        ),
        # Only verified-accepted, whole-history tasks are timed; see sdlc_phase_timeline.
        "phase_timeline": sdlc_phase_timeline.summarize(
            phase_evidence, tuple(accepted),
            attempts.review_ready_rows if attempts is not None else (),
        ),
        # RM-2026-00018: accepted tasks per hour over the span of their accept events.
        "accepted_throughput": _accepted_throughput(accepted, population_cut=events_truncated),
    }


def read_decided_task_cohort(
    conn: sqlite3.Connection, limit: int = DEFAULT_LIMIT
) -> tuple[list[dict[str, Any]], DecidedTaskCohort]:
    """Whole histories of the newest accepted tasks, read in one bounded statement."""

    cap = max(1, min(int(limit), MAX_LIMIT))
    # The extra row past ``cap`` only proves truncation.
    prefix = sdlc_phase_timeline.REVIEWER_TASK_ID_PREFIX
    cursor = conn.execute(_DECIDED_COHORT_SQL, (len(prefix), prefix, cap + 1))
    names = [column[0] for column in cursor.description]
    rows = [dict(zip(names, row)) for row in cursor.fetchall()]
    selected: list[str] = []
    for row in rows[:cap]:
        if not selected or selected[-1] != row["task_id"]:
            selected.append(row["task_id"])
    complete = set(selected)
    # A row past the bound cuts the last history only when it belongs to that same task.
    if len(rows) > cap and rows[cap]["task_id"] == selected[-1]:
        complete.discard(selected[-1])
    return rows, DecidedTaskCohort(tuple(selected), frozenset(complete))


def read_task_cards(conn: sqlite3.Connection, task_ids: Sequence[str]) -> TaskCardEvidence:
    """Family and risk fields of the decided tasks' cards in bounded chunks.

    An unreadable store or any malformed card fails the whole read closed with a typed failure
    rather than biasing the subset; a task the readable store holds no card for is just absent.
    """

    ids = list(dict.fromkeys(task_ids))
    cards: dict[str, dict[str, Any]] = {}
    successors: set[str] = set()
    try:
        for start in range(0, len(ids), _CARD_CHUNK):
            chunk = ids[start:start + _CARD_CHUNK]
            for task_id, fields in conn.execute(
                _CARD_SQL.format(",".join("?" * len(chunk))), chunk
            ):
                decoded = json.loads(fields) if isinstance(fields, str) else None
                width = 4 + len(_REVIEWER_REPORTS_PATHS)
                if not isinstance(decoded, list) or len(decoded) != width:
                    return TaskCardEvidence(failure="card_malformed")
                topic, risk_tier, task_type, predecessor, *reports = decoded
                card: dict[str, Any] = {
                    "topic": topic,
                    "risk_tier": risk_tier,
                    "project_context": {"task_type": task_type},
                }
                for path, found in zip(_REVIEWER_REPORTS_PATHS, reports):
                    if found is not None:
                        # Re-nested at each card path so the one findings counter reads it.
                        node = card
                        for key in path:
                            node = node.setdefault(key, {})
                        node["reviewer_reports"] = found
                cards[task_id] = card
                if predecessor:
                    successors.add(task_id)
    except sqlite3.Error:
        return TaskCardEvidence(failure="store_error")
    except ValueError:
        return TaskCardEvidence(failure="card_malformed")
    return TaskCardEvidence(cards, available=True, rework_successors=frozenset(successors))


def _project_attempt_row(row: Mapping[str, Any]) -> dict[str, Any]:
    projected = {key: row.get(key) for key in _ROW_FIELDS}
    projected["reasoning_context_attempt"] = row["reasoning_context_attempt"]
    for name, fields in _ROW_MAPPINGS:
        value = row.get(name)
        if isinstance(value, Mapping):
            projected[name] = {key: value.get(key) for key in fields}
    return projected


# NF-2026-02541: ``priority`` is part of a batch's identity (absent on older notes).
_SLOT_NOTE_BATCH_FIELDS = ("waited_seconds", "slots", "acquired", "reason", "priority")


def _declared_slot_wait_seconds(validations: Any) -> float | None:
    """Host-slot queue time of the declared batches; None when no row has a usable note.

    ``host_heavy_slots.slotted`` copies one note onto every row of a batch, so an identical
    note counts once. A row reused from an earlier run waited for nothing here. Only the
    top-level list is read: neighbour-batch wait is already inside the neighbour
    ``duration_seconds``.
    """

    if not isinstance(validations, list):
        return None
    batches: dict[tuple[Any, ...], float] = {}
    for row in validations:
        note = row.get("host_slot_wait") if isinstance(row, Mapping) else None
        if not isinstance(note, Mapping) or row.get("reused_from"):
            continue
        waited = sdlc_phase_timeline._seconds(note.get("waited_seconds"))
        if waited is not None:
            fields = (note.get(name) for name in _SLOT_NOTE_BATCH_FIELDS)
            batch = tuple(item if isinstance(item, (str, int, float)) else None for item in fields)
            batches[batch] = waited
    return round(sum(batches.values()), 3) if batches else None


def _project_review_ready_row(row: Mapping[str, Any]) -> dict[str, Any]:
    durations = row.get("finalization_phase_durations_ms")
    projected = {
        "request_id": row.get("request_id"),
        "task_id": row.get("task_id"),
        "finished_at": row.get("finished_at"),
        "finalization_duration_ms": row.get("finalization_duration_ms"),
        "validation_ms": durations.get("validation") if isinstance(durations, Mapping) else None,
    }
    slot_wait = _declared_slot_wait_seconds(row.get("validation"))
    if slot_wait is not None:
        projected["declared_slot_wait_seconds"] = slot_wait
    # The terminal event's usage: the only observed cost of a route without a VS Code LM receipt.
    usage = row.get("usage")
    if isinstance(usage, Mapping):
        projected["usage"] = {key: usage.get(key) for key in _USAGE_ROW_FIELDS}
    return projected


def _project_launch_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """The launch event's identity and its reasoning_effort receipt, scalar fields only."""

    effort = row["reasoning_effort"]
    stamp = next(
        (row[name] for name in _LAUNCH_STAMP_FIELDS if isinstance(row.get(name), str)), None
    )
    return {
        "request_id": row.get("request_id"),
        "task_id": row.get("task_id"),
        "adapter_id": row.get("adapter_id"),
        "model": row.get("model"),
        "timestamp": stamp,
        "reasoning_effort": {
            name: effort.get(name) for name in _LAUNCH_EFFORT_FIELDS
            if isinstance(effort.get(name), (str, int, bool, type(None)))
        },
    }


def _collect_ledger_row(
    line: bytes,
    rows: list[dict[str, Any]] | None,
    review_ready: list[dict[str, Any]] | None,
    advisor: list[dict[str, Any]] | None = None,
    launch: list[dict[str, Any]] | None = None,
) -> None:
    """Parse one marked line once; a ``None`` target means its marker was not on the line."""

    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return
    if not isinstance(row, dict) or not isinstance(row.get("request_id"), str):
        return
    if not row["request_id"]:
        return
    if rows is not None and isinstance(row.get("reasoning_context_attempt"), Mapping):
        rows.append(_project_attempt_row(row))
    if review_ready is not None and row.get("state") == "review_ready":
        review_ready.append(_project_review_ready_row(row))
    if advisor is not None and "advisor_status" in row:
        status = row["advisor_status"]
        projected: dict[str, Any] = {
            "request_id": row["request_id"],
            "advisor_status": status if isinstance(status, str) else None,
        }
        # The running event carries the lessons state beside the advisor decision: it rides on
        # the same row, so no second marker or scan is needed. An event that recorded none adds
        # nothing, so the row stays what it was.
        lessons = lessons_state_of(row)
        if lessons is not None:
            projected["lessons_state"] = lessons
            if isinstance(row.get("task_id"), str) and row["task_id"]:
                projected["task_id"] = row["task_id"]
        advisor.append(projected)
    # A native CLI launch's running event is the only place its applied effort is written.
    if (
        launch is not None
        and row.get("state") == "running"
        and isinstance(row.get("reasoning_effort"), Mapping)
    ):
        launch.append(_project_launch_row(row))


class _RangeScan(NamedTuple):
    end: int
    oversized: int
    discarded_tail: bool
    grew: bool
    committed: int
    committed_oversized: int
    review_ready: list[dict[str, Any]]
    advisor: list[dict[str, Any]]
    launch: list[dict[str, Any]]


def _scan_range(path: Path, start: int, size: int, rows: list[dict[str, Any]]) -> _RangeScan:
    """Collect projected receipt rows from bytes ``[start, size)`` of one ledger file.

    ``start`` must be a line start. No read passes the lstat snapshot, so a live append can
    neither overrun the byte bound nor keep an oversized drain going; only newline-terminated
    lines are admitted, so a record the snapshot cuts never parses as a receipt. ``committed``
    is the offset after the last newline-terminated line (the only safe place to resume) and
    ``committed_oversized`` the oversized rows that ended at or before it.
    """

    limit = MAX_LEDGER_ROW_BYTES
    consumed = committed = start
    oversized = committed_oversized = 0
    review_ready: list[dict[str, Any]] = []
    advisor: list[dict[str, Any]] = []
    launch: list[dict[str, Any]] = []
    discarded_tail = False
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as handle:
        if start:
            handle.seek(start)
        while consumed < size:
            line = handle.readline(min(limit + 1, size - consumed))
            if not line:
                break
            consumed += len(line)
            if not line.endswith(b"\n"):
                if len(line) > limit:
                    oversized += 1
                    while consumed < size:
                        line = handle.readline(min(1 << 20, size - consumed))
                        if not line:
                            break
                        consumed += len(line)
                        if line.endswith(b"\n"):
                            committed, committed_oversized = consumed, oversized
                            break
                else:
                    # An unterminated tail is never a receipt, but it is an excluded record.
                    discarded_tail = True
            else:
                committed = consumed
                attempt = _ATTEMPT_MARKER in line
                ready = _REVIEW_READY_MARKER in line
                advised = _ADVISOR_MARKER in line
                launched = _LAUNCH_MARKER in line
                if attempt or ready or advised or launched:
                    _collect_ledger_row(
                        line,
                        rows if attempt else None,
                        review_ready if ready else None,
                        advisor if advised else None,
                        launch if launched else None,
                    )
        grew = bool(handle.read(1))
    return _RangeScan(
        consumed, oversized, discarded_tail, grew, committed, committed_oversized, review_ready,
        advisor, launch,
    )


# 4: review_ready rows carry the terminal event's usage, so an older cache is rescanned.
# 5: that usage keeps the advisor call count and cost share.
# 6: segments also keep the launch rows that carry a reasoning_effort receipt.
# 7: advisor rows also keep the launch's recorded lessons state (and its task id).
_SEGMENT_CACHE_VERSION = 7
_SEGMENT_CACHE_MAX_BYTES = 64 * 1024 * 1024
_SEGMENT_CACHE_INT_FIELDS = ("size", "mtime_ns", "ino", "row_limit", "committed",
                             "committed_oversized", "oversized")


def _segment_cache_path(process_log: Path) -> Path | None:
    return process_log.parent.parent / "cache" / "sdlc_ledger_segments_v1.json"


def _valid_cache_entry(entry: Any) -> bool:
    if not isinstance(entry, dict) or not isinstance(entry.get("discarded_tail"), bool):
        return False
    for name in _SEGMENT_CACHE_INT_FIELDS:
        value = entry.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return False
    rows = entry.get("rows")
    ready = entry.get("review_ready")
    # An entry written before advisor rows were collected lacks them: it is rescanned, never
    # served as a segment that recorded no advisor decision.
    advisor = entry.get("advisor")
    launch = entry.get("launch")
    return (
        entry["committed"] <= entry["size"]
        and entry["committed_oversized"] <= entry["oversized"]
        and isinstance(rows, list)
        and isinstance(ready, list)
        and isinstance(advisor, list)
        and isinstance(launch, list)
        and all(isinstance(row, dict) for row in (*rows, *ready, *advisor, *launch))
    )


def _load_segment_cache(path: Path | None) -> dict[str, dict[str, Any]]:
    """Cached per-segment scans; a missing, corrupt or version-mismatched file is just empty."""

    if path is None:
        return {}
    try:
        if path.stat().st_size > _SEGMENT_CACHE_MAX_BYTES:
            return {}
        payload = json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != _SEGMENT_CACHE_VERSION:
        return {}
    segments = payload.get("segments")
    if not isinstance(segments, dict) or not all(
        isinstance(key, str) and _valid_cache_entry(entry) for key, entry in segments.items()
    ):
        return {}
    return segments


def _save_segment_cache(path: Path | None, entries: dict[str, dict[str, Any]]) -> None:
    if path is None:
        return
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        payload = json.dumps({"version": _SEGMENT_CACHE_VERSION, "segments": entries},
                             separators=(",", ":"))
        path.parent.mkdir(parents=True, exist_ok=True)
        temp.write_text(payload, encoding="utf-8")
        atomic_replace(temp, path)
    except (OSError, ValueError):
        try:
            temp.unlink()
        except OSError:
            pass


def _cache_identity(entry: Mapping[str, Any] | None, info: os.stat_result) -> bool:
    return (
        entry is not None
        and entry["row_limit"] == MAX_LEDGER_ROW_BYTES
        and entry["ino"] == info.st_ino
    )


def _bound_cache_entries(entries: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """``entries`` (oldest segment first) without the oldest ones until the file stays loadable.

    ``_load_segment_cache`` rejects a file past ``_SEGMENT_CACHE_MAX_BYTES``, so an unbounded
    save would be written and then never reused (NF-2026-00985).
    """

    sizes = {
        key: len(json.dumps(key)) + len(json.dumps(entry, separators=(",", ":"))) + 2
        for key, entry in entries.items()
    }
    total = 64 + sum(sizes.values())
    kept = dict(entries)
    for key in entries:
        if total <= _SEGMENT_CACHE_MAX_BYTES:
            break
        total -= sizes[key]
        del kept[key]
    return kept


def _tail_start(path: Path, offset: int, size: int) -> int:
    """First line start at or after ``offset`` of one ledger file; ``size`` when none begins.

    No read passes ``size`` (the lstat snapshot), so a live append cannot extend the search.
    """

    if offset <= 0:
        return 0
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as handle:
        position = offset - 1
        handle.seek(position)
        while position < size:
            chunk = handle.read(min(1 << 20, size - position))
            if not chunk:
                break
            found = chunk.find(b"\n")
            if found >= 0:
                return position + found + 1
            position += len(chunk)
    return size


def read_attempt_evidence(
    process_log: str | Path, *, byte_bound: int = MAX_LEDGER_BYTES
) -> AttemptEvidence:
    """Newest-first, read-only scan of the process ledger for attempt receipts.

    Sealed segments (all but the live newest) whose size, mtime and inode match the persisted
    cache are served without reading, and the live segment is read only from the offset after
    its last cached complete line when it merely grew. ``byte_bound`` limits the bytes read in
    this call, never the bytes covered.
    """

    log = Path(process_log)
    segments = process_event_ledger.ledger_paths(log)
    cache_path = _segment_cache_path(log) if segments else None
    cached = _load_segment_cache(cache_path)
    entries: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    review_ready: list[dict[str, Any]] = []
    launch: list[dict[str, Any]] = []
    advisor: list[dict[str, Any]] = []
    advisor_cut = False
    scanned = bytes_scanned = oversized = 0
    causes: set[str] = set()
    for index in range(len(segments) - 1, -1, -1):
        segment = segments[index]
        key = os.path.abspath(segment)
        entry = cached.get(key)
        partial = False
        try:
            info = segment.lstat()
            size = info.st_size
            segment_rows: list[dict[str, Any]]
            segment_ready: list[dict[str, Any]]
            segment_advisor: list[dict[str, Any]]
            if (
                _cache_identity(entry, info)
                and entry["size"] == size
                and entry["mtime_ns"] == info.st_mtime_ns
            ):
                segment_rows, skipped = list(entry["rows"]), entry["oversized"]
                segment_ready = list(entry["review_ready"])
                segment_advisor = list(entry["advisor"])
                segment_launch = list(entry["launch"])
                changed = entry["discarded_tail"]
                entries[key] = entry
            else:
                resume = (
                    entry
                    if index == len(segments) - 1
                    and _cache_identity(entry, info)
                    and size > entry["size"]
                    and info.st_mtime_ns >= entry["mtime_ns"]
                    else None
                )
                start = resume["committed"] if resume else 0
                raw_start = start
                budget = byte_bound - bytes_scanned
                if size - start > budget:
                    # NF-2026-00985: the segment does not fit the remaining budget. Its newest
                    # tail is still read (every older row is the cut) instead of dropping the
                    # newest rows together with the whole segment.
                    causes.add("byte_bound")
                    if budget <= 0:
                        break
                    partial = True
                    resume = None
                    raw_start = size - budget
                    start = _tail_start(segment, raw_start, size)
                    if start >= size:
                        break
                segment_rows = list(resume["rows"]) if resume else []
                scan = _scan_range(segment, start, size, segment_rows)
                segment_ready = [*(resume["review_ready"] if resume else ()), *scan.review_ready]
                segment_advisor = [*(resume["advisor"] if resume else ()), *scan.advisor]
                segment_launch = [*(resume["launch"] if resume else ()), *scan.launch]
                consumed = scan.end - start
                skipped = (resume["committed_oversized"] if resume else 0) + scan.oversized
                changed = scan.discarded_tail or scan.end != size or scan.grew
                # The bytes skipped to reach a line start were read too.
                bytes_scanned += consumed + (start - raw_start)
                # A tail read is never cached: it is not the segment's whole content.
                if scan.end == size and not partial:
                    entries[key] = {
                        "size": size, "mtime_ns": info.st_mtime_ns, "ino": info.st_ino,
                        "row_limit": MAX_LEDGER_ROW_BYTES, "committed": scan.committed,
                        "committed_oversized": (
                            (resume["committed_oversized"] if resume else 0)
                            + scan.committed_oversized
                        ),
                        "oversized": skipped, "discarded_tail": scan.discarded_tail,
                        "rows": segment_rows, "review_ready": segment_ready,
                        "advisor": segment_advisor, "launch": segment_launch,
                    }
        except OSError:
            # Older segments are still read, so the skipped rows may be any request's newest.
            causes.add("segment_unreadable")
            continue
        rows.extend(segment_rows)
        review_ready.extend(segment_ready)
        launch.extend(segment_launch)
        # Advisor rows are bounded on their own: past the bound older segments' decisions are
        # dropped and reported, and the attempt receipts are read exactly as before.
        if not advisor_cut:
            # Rows inside a segment are oldest-first: a cut keeps the segment's newest rows.
            room = MAX_LEDGER_ROWS - len(advisor)
            if len(segment_advisor) > room:
                advisor_cut = True
            advisor.extend(segment_advisor[max(0, len(segment_advisor) - room):])
        scanned += 1
        oversized += skipped
        if changed:
            causes.add("segment_incomplete")
        if skipped:
            causes.add("oversized_row")
        if partial:
            # Only the segment's newest tail was read: older rows are the cut, and nothing older
            # may be joined across that gap.
            break
        # A segment is read whole, so the newest rows are never the ones a row bound drops.
        if any(len(kept) > MAX_LEDGER_ROWS for kept in (rows, review_ready, launch)):
            causes.add("row_bound")
            break
    if cache_path is not None:
        union = {**cached, **entries}
        # Oldest segment first, so a size bound evicts the entries a newest-first scan needs last.
        ordered = {
            key: union[key]
            for key in (os.path.abspath(segment) for segment in segments)
            if key in union
        }
        if ordered != cached:
            merged = _bound_cache_entries(ordered)
            if merged != cached:
                _save_segment_cache(cache_path, merged)
    return AttemptEvidence(
        rows=tuple(rows),
        available=bool(segments),
        truncated=bool(causes),
        segments_total=len(segments),
        segments_scanned=scanned,
        bytes_scanned=bytes_scanned,
        byte_bound=byte_bound,
        oversized_rows=oversized,
        truncation_causes=tuple(sorted(causes)),
        review_ready_rows=tuple(review_ready),
        launch_rows=tuple(launch),
        advisor_rows=tuple(advisor),
        advisor_rows_truncated=advisor_cut,
    )


def read_repository_metrics(
    repo_root: str | Path,
    *,
    repository_id: str,
    limit: int = DEFAULT_LIMIT,
    process_log_path: str | Path | None = None,
    ledger_byte_bound: int = MAX_LEDGER_BYTES,
) -> dict[str, Any]:
    """Read the stores and process ledger read-only; events are the newest decided tasks' histories."""

    cap = max(1, min(int(limit), MAX_LIMIT))
    readiness = task_store.storage_readiness(Path(repo_root))
    if not readiness.ready:
        raise task_store.StorageNotReadyError(readiness.reason)
    task_conn = connect_readonly(readiness.canonical_db)
    try:
        event_rows, cohort = read_decided_task_cohort(task_conn, cap)
        cards = read_task_cards(task_conn, cohort.selected)
        phases = sdlc_phase_timeline.read_phase_evidence(
            task_conn, cohort.selected, chunk=_CARD_CHUNK
        )
    finally:
        task_conn.close()
    attempts = AttemptEvidence(byte_bound=ledger_byte_bound)
    if cohort.selected:
        attempts = read_attempt_evidence(
            process_log_path or Path(repo_root).joinpath(*PROCESS_LEDGER_REL),
            byte_bound=ledger_byte_bound,
        )
    needfix_path = Path(repo_root).joinpath(*needfix_store.NEEDFIX_DB_REL)
    needfix_rows: list[dict[str, Any]] = []
    if needfix_path.is_file():
        nf_conn = connect_readonly(needfix_path)
        nf_conn.row_factory = sqlite3.Row
        try:
            # Only the columns the scan reads; a store without one of them reads it as absent.
            present = {
                column[0]
                for column in nf_conn.execute("SELECT * FROM needfix LIMIT 0").description
            }
            columns = [name for name in _NEEDFIX_SCAN_COLUMNS if name in present]
            needfix_rows = [
                {
                    "id": row["id"],
                    "severity": row["severity"] if "severity" in row.keys() else None,
                    "converted_task_id": row["converted_task_id"]
                    if "converted_task_id" in row.keys() else None,
                    "caused_by": json.loads(row["caused_by_json"])
                    if "caused_by_json" in row.keys() and row["caused_by_json"] else None,
                    "attribution_json": json.loads(row["attribution_json"])
                    if "attribution_json" in row.keys() and row["attribution_json"] else None,
                }
                for row in nf_conn.execute(
                    f"SELECT {', '.join(columns)} FROM needfix "
                    "ORDER BY created_at DESC, id DESC LIMIT ?",
                    (MAX_NEEDFIX_ROWS + 1,),
                ).fetchall()
            ]
        finally:
            nf_conn.close()
    return aggregate(
        event_rows,
        needfix_rows,
        repository_id=repository_id,
        limit=cap,
        cohort=cohort,
        attempts=attempts,
        task_cards=cards,
        phase_evidence=phases,
    )
