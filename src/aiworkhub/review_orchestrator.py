"""Bounded executor for the authenticated review lifecycle outbox."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from bisect import bisect_left
from collections import Counter
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

from . import (
    auto_accept_lane,
    db_writer,
    finding_reproduction,
    model_settings,
    launch_admission,
    needfix_store,
    provider_route_contracts,
    quality_evidence,
    review_hedge,
    review_lifecycle,
    reviewer_hub_inspection,
    reviewer_launch_refusal,
    runtime_adapters,
    sdlc_phase_timeline,
    sqlite_readonly,
    task_engine,
    task_store,
    terminal_failure_classification,
    workforce_catalog,
    workforce_router,
)
from .evidence_levels import EvidenceLevel
LENSES = ("correctness", "security", "code_quality")
RECEIPT_SCHEMA = "aiworkhub.review_orchestrator_receipt.v1"

# The hard per-pass bound ``drain`` has always enforced, now also its default.
# One action per reconcile pass could not work off an outbox holding 627
# chains: measured, 30 launches completed automatically in six days while 570
# were typed by hand.
DEFAULT_DRAIN_MAX_ACTIONS = 12

# Legacy compatibility constant: target acceptance remains permanently outside
# this orchestrator.  The immutable ``target_accept`` descriptor is interpreted
# as a manager-ready notification boundary, never as authority to accept the
# target.
AUTOMATIC_TARGET_ACCEPT_ENABLED = False

# The actions whose whole purpose is to drive ONE candidate through review.
# A target that has left `review` cannot be driven through it, so attempting
# them can only fail -- and a failed action parks every later action in its
# chain, which is how 129 chains and 1,389 actions became permanently
# unreservable here. ``needfix_close`` is deliberately absent: it is
# bookkeeping that stays meaningful after the review ended.
REVIEW_DRIVING_ACTIONS = frozenset({
    "launch", "accept", "archive", "manager_ready", "target_accept",
})
# Statuses a target can still be driven through review from. Anything else is
# a decided outcome, and fail-closed means an UNREADABLE card counts as still
# reviewable -- never retire an action on a card we could not read.
REVIEWABLE_TARGET_STATUSES = frozenset({"review", "processing", "pending"})
MAX_RECEIPT_BYTES = 16 * 1024


class Manager(Protocol):
    repo: Path

    def _append_event(self, event: Mapping[str, Any]) -> None: ...
    def launch_quality_reviewer(self, **kwargs: Any) -> dict[str, Any]: ...
    def accept_review(self, request_id: str, task_id: str, **kwargs: Any) -> dict[str, Any]: ...
    def reject_review(self, task_id: str, reason: str, *, to: str = ...) -> dict[str, Any]: ...
    def status(self, request_id: str) -> dict[str, Any]: ...


RouteSelector = Callable[[Path, str, str], Mapping[str, Any]]


def _side_table_connection(db_path: str | Path, *, readonly: bool = False) -> sqlite3.Connection:
    """The one way this module opens its own side tables.

    ``review_lifecycle`` owns the authenticated chain and outbox rows and opens
    them itself. Everything the ORCHESTRATOR retains beside them -- the expected
    workspace binding, the tier's lens plan, the replay plan -- lives in the
    same file and was being opened at eight separate call sites that had drifted
    apart in nothing but spelling. One opener means one place to change the
    timeout, the row factory or the journal mode, and one place a reader has to
    look to know how this module talks to that database.
    """
    path = Path(db_path)
    if readonly:
        return sqlite_readonly.connect_readonly(path)
    stack = ExitStack()
    stack.enter_context(db_writer.write_lease(path))
    try:
        conn = sqlite3.connect(path, factory=db_writer._LeasedConnection)
        conn._lease_stack = stack  # type: ignore[attr-defined]
        return conn
    except Exception:
        stack.close()
        raise


def canonical_review_db(manager: Manager) -> Path | None:
    """Return the sole task-store DB, or no authority for an unready fake repo."""
    readiness = task_store.storage_readiness(manager.repo)
    return Path(readiness.canonical_db) if readiness.ready else None


def orchestrator_owns_reviewer_task(db_path: str | Path, reviewer_task_id: str) -> bool:
    """Whether a reviewer card is one of this orchestrator's own route attempts.

    NF-2026-02676: the orchestrator retries a reviewer it launched through its
    NF-2026-02277 same-route retry, under a NEW reviewer task id, so a card it
    launched must never also be relaunched by the transient-retry scan. A store
    that never held a route attempt owns none. Any other read fault raises, so
    a caller can only fail closed on it.
    """
    with closing(_side_table_connection(db_path, readonly=True)) as conn:
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='review_orchestrator_route_attempts'"
        ).fetchone()
        if table is None:
            return False
        row = conn.execute(
            "SELECT 1 FROM review_orchestrator_route_attempts "
            "WHERE reviewer_task_id=? LIMIT 1",
            (str(reviewer_task_id),),
        ).fetchone()
    return row is not None


# --- routing catalog -----------------------------------------------------
#
# ``workforce_catalog.rank_task`` defaults ``catalog`` to a bare
# ``build_catalog(repo)``, whose ``process_rows`` and ``usage_rows`` default to
# empty (workforce_catalog.py:735-750). Ranked on no evidence at all, every
# eligible candidate ties on all nine substantive keys and selection falls
# through to the final lexical ``(provider, model, worker_id)`` tie-break: the
# reviewer for ``risk="critical"`` work chosen by string ordering, a decision
# that looks successful from the outside. Measured here before this call was
# wired: 2 eligible candidates, both accepted_rate=0.5, sample_count=0,
# p50=3600.0, and NO key differing between them.
#
# ``build_routing_catalog`` is the one place that joins the process ledger and
# the cost ledger onto the catalog, so the ranking sees the evidence this
# repository already holds.
#
# It COSTS time, it does not save it: measured bare rank_task 2.20s vs 3.69s
# through the parameterised path, +1.49s per reviewer launch. The justification
# is an evidenced decision, never speed. Because one ``drain`` pass runs up to
# 12 actions, the catalog is memoised so that cost is paid once per pass rather
# than once per launch.
_ROUTING_CATALOG_TTL_SECONDS = 60.0
_ROUTING_CATALOG_CACHE: dict[str, tuple[float, Mapping[str, Any]]] = {}


def reset_routing_catalog_cache() -> None:
    """Drop the memoised routing catalog. Called at the top of every pass."""
    _ROUTING_CATALOG_CACHE.clear()


def _usable_catalog(built: Any) -> Mapping[str, Any] | None:
    """Return a catalog only if it can actually rank; otherwise None.

    ``rank_task`` does ``dict(catalog or build_catalog(repo))``, so a falsy
    catalog already degrades to the conservative prior on its own. A catalog
    that is truthy but carries no workers does NOT: it ranks zero candidates,
    yields ``launch_contract=None`` and takes the reviewer launch down with it.
    That shape is rejected here so it can never reach ``rank_task``.
    """
    if not isinstance(built, Mapping):
        return None
    workers = built.get("workers")
    if not isinstance(workers, (list, tuple)) or not workers:
        return None
    return built


def routing_catalog(repo: Path) -> Mapping[str, Any] | None:
    """Return the evidenced routing catalog, or None to rank on the prior.

    Fail closed means the REVIEW still happens. A reviewer chosen on the
    conservative prior is a worse decision than one chosen on evidence; a
    reviewer that never launches at all, because reading a ledger raised, is
    worse than both. So every failure degrades to None, and the caller ranks
    exactly as it did before this helper existed.
    """
    key = str(repo)
    cached = _ROUTING_CATALOG_CACHE.get(key)
    now = time.monotonic()
    if cached is not None and (now - cached[0]) < _ROUTING_CATALOG_TTL_SECONDS:
        return cached[1]
    try:
        built = workforce_catalog.build_routing_catalog(repo)
    except Exception:
        # Deliberately broad. This reads the cost ledger and, through a lazy
        # ``from . import dashboard``, the process ledger -- a chain that can
        # raise OSError, sqlite3.Error, ValueError on a malformed row, or
        # ImportError/SyntaxError from a module mid-edit (observed live during
        # this change). Any of them must cost evidence, never the review.
        return None
    catalog = _usable_catalog(built)
    if catalog is None:
        return None
    _ROUTING_CATALOG_CACHE[key] = (now, catalog)
    return catalog


def _review_route_identity(route: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        str(route.get("runner") or ""),
        str(route.get("adapter_id") or ""),
        str(route.get("model") or ""),
    )


def _canonical_route_model(runner: str, adapter_id: str, model: str) -> str:
    """Return the launch-time canonical name for ONE route's pinned model.

    A durable route attempt keeps the model alias the route selection named;
    the process that ran keeps the canonical model the launcher resolved from
    it. Deciding they are the same identity belongs to the workforce table
    that performed that resolution -- a second alias map here would be a
    second answer to a question this repository already answers once, and the
    two would drift.

    Fail closed on anything that authority cannot resolve: an adapter it
    refuses, a runner it does not pin, a model outside its table all return
    the raw string, so such a route keeps exactly the byte-for-byte
    comparison it had before.
    """
    from . import process_launcher  # local: process_launcher imports this module

    try:
        canonical = process_launcher.validate_workforce_identity(
            runner, adapter_id, model
        )
    except Exception:  # noqa: BLE001 -- any refusal means "not canonicalizable"
        return model
    return str(canonical or model)


def _route_model_matches(
    runner: str, adapter_id: str, reported: str, planned: str
) -> bool:
    """True when two spellings name ONE pinned model for one exact route.

    The planned side keeps the alias its route selection named; every side that
    describes the process that actually ran -- a polled status and the
    launcher's own synchronous receipt alike -- keeps the canonical model the
    launcher resolved from it. One rule answers "same model?" for all of them,
    because a second call site deriving its own answer is how one of them ends
    up refusing its own reviewer while the other reconciles it.
    """
    return _canonical_route_model(runner, adapter_id, reported) == (
        _canonical_route_model(runner, adapter_id, planned)
    )


def _manager_reserved_codex_route(route: Mapping[str, Any]) -> bool:
    """Keep Codex CLI reserved for the manager, without excluding Copilot GPT."""
    runner, adapter_id, _model = _review_route_identity(route)
    return (
        adapter_id == "codex_cli"
        or runner == "codex"
        or runner.startswith("codex_gpt-")
    )


def _review_route_policy_enabled(
    model_policy: Mapping[str, Any], route: Mapping[str, str]
) -> bool:
    """Whether the owner's model settings enable one reviewer route.

    The adapter resolves to its policy identity and the route is evaluated with
    ``model_settings.evaluate_state``, exactly as ``repo_policy`` readiness and
    ``manager_loop_service.authorize_selected_route`` do. An identity the policy
    cannot evaluate is unknown, and unknown is never enabled.
    """
    try:
        provider, adapter = model_settings.policy_identity_for_adapter(
            route["adapter_id"]
        )
        return model_settings.evaluate_state(
            model_policy, provider=provider, adapter=adapter, model=route["model"]
        )
    except model_settings.ModelSettingsError:
        return False


_REVIEW_ROUTE_SKIP_LIMIT = 16
# NF-2026-01206: the eligible exclusions that say the worker is BELOW the task's
# risk or quality floor (haiku for a high-risk reviewer task, say). A timeout
# fallback must not trade a stalled model for a weaker one, so for it these
# are hard; every other selection keeps them soft exactly as before.
_REVIEW_CAPABILITY_FLOOR_EXCLUSIONS = (
    "observed_or_prior_quality_below_floor",
    "quality_ceiling_below_floor",
    "risk_exceeds_worker_limit",
)
# Ranker exclusions a read-only reviewer can still run under; any other reason
# (unavailable, credentials, quota, provider, pin, kind) means it cannot run.
_REVIEW_FALLBACK_ELIGIBLE_EXCLUSIONS = (
    provider_route_contracts.REASON_NOT_DECLARED + ":",
    "missing_tools:",
    *_REVIEW_CAPABILITY_FLOOR_EXCLUSIONS,
)


class ReviewRouteUnavailable(RuntimeError):
    """No reviewer route survived; ``skipped`` names why each was passed over."""

    def __init__(self, lens: str, skipped: Iterable[Mapping[str, Any]] = ()) -> None:
        super().__init__("review_route_unavailable:" + lens)
        self.skipped = [dict(row) for row in skipped][:_REVIEW_ROUTE_SKIP_LIMIT]


def _ranker_exclusion_reasons(candidate: Mapping[str, Any]) -> tuple[str, ...]:
    raw = candidate.get("exclusion_reasons")
    if isinstance(raw, str):
        raw = (raw,)
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(str(reason) for reason in raw if str(reason))


def _ranker_exclusion_is_fallback_eligible(
    reasons: tuple[str, ...], *, capability_floor_strict: bool = False,
) -> bool:
    # No stated reason is unknown, and unknown is never eligible.
    return bool(reasons) and all(
        reason.startswith(_REVIEW_FALLBACK_ELIGIBLE_EXCLUSIONS)
        and not (
            capability_floor_strict
            and reason.startswith(_REVIEW_CAPABILITY_FLOOR_EXCLUSIONS)
        )
        for reason in reasons
    )


def reviewer_route_adapter_refusal(route: Mapping[str, Any]) -> str:
    """Why this reviewer route's adapter cannot be pinned, or ``""``.

    NF-2026-02388: an automatic reviewer was routed to an adapter the launcher
    could never start, and failed only after it was launched. The rule is the
    launcher's own, read from its owner: the adapter must be in the runner's
    ``adapter_identity_tuple`` and, for a runner that owns any canonical
    workforce row, must own one itself -- exactly ``derive_launch_identity``'s
    ``pinnable`` set. Anything unresolvable is refused, never assumed usable.
    """
    from . import process_launcher  # local import: process_launcher imports this module

    runner, adapter_id, _model = _review_route_identity(route)
    if not runner or not adapter_id:
        return reviewer_launch_refusal.adapter_unpinnable_reason(
            runner, adapter_id, "route_identity_incomplete",
        )
    try:
        process_launcher._validate_adapter_identity(runner, adapter_id)
    except process_launcher.LaunchRejected as exc:
        return reviewer_launch_refusal.adapter_unpinnable_reason(
            runner, adapter_id, str(exc).split(":", 1)[0],
        )
    rows = process_launcher._CANONICAL_WORKFORCE
    if (runner, adapter_id) not in rows and any(owner == runner for owner, _ in rows):
        return reviewer_launch_refusal.adapter_unpinnable_reason(
            runner, adapter_id, "workforce_route_absent",
        )
    return ""


# NF-2026-02404: the soft refusal of a route whose auth/quota circuit is
# half_open. It is a demotion, not a hard filter: select_reviewer_route keeps
# such a route as the last resort only.
CREDENTIAL_UNRECOVERED_REASON = "credential_unrecovered"

# NF-2026-03288: the soft refusal of a half_open route of another failure kind
# that has not succeeded in its window. While a proven route exists on this
# host the lens waits for it; with none, the route is the last resort only.
UNPROVEN_FAILING_REASON = "failing_never_succeeded"
# The soft refusals a selection may keep as its last resort, in preference order.
_DEMOTED_LAST_RESORT_REASONS = frozenset({
    "credential_unrecovered_last_resort",
    "failing_never_succeeded_last_resort",
})


def _review_route_refusal(
    repo: Path,
    route: Mapping[str, str],
    identity: tuple[str, str, str],
    model_policy: Any,
    excluded_routes: frozenset[tuple[str, str, str]],
    excluded_adapters: frozenset[str],
) -> str:
    """The hard-filter reason this route cannot be launched, or ``""``."""
    if identity in excluded_routes:
        return "excluded_route"
    if route["adapter_id"] in excluded_adapters:
        return "excluded_adapter"
    if _manager_reserved_codex_route(route):
        return "manager_reserved"
    unpinnable = reviewer_route_adapter_refusal(route)
    if unpinnable:
        return unpinnable
    if not _review_route_policy_enabled(model_policy, route):
        return "policy_disabled"
    # NF-2026-01588: reviewer selection honors the same route failure
    # circuit that worker launch derivation already consults, so a quota
    # outage stops relaunching reviewers on the failing route. An
    # unreadable circuit skips nothing: any exception reads as
    # "not open", exactly like ``_derivation_route_circuit``.
    try:
        circuit = workforce_catalog.route_circuit_for(
            repo, route["adapter_id"], route["model"]
        )
        state = circuit.get("state")
        failure_kind = str(circuit.get("failure_kind") or "")
    except Exception:
        # An unreadable circuit skips nothing, exactly as before.
        return ""
    if state == "open":
        return "circuit_open"
    # NF-2026-02404: a tripped auth/quota route whose cooldown has passed and
    # that has not succeeded since is DEMOTED, not refused: selection keeps it
    # as the last resort when no other route is launchable.
    if (
        state == "half_open"
        and failure_kind in workforce_catalog.QUOTA_REROUTE_FAILURE_KINDS
    ):
        return CREDENTIAL_UNRECOVERED_REASON
    # NF-2026-03288: a half_open route of another kind with no success in its
    # window. A circuit without the field skips nothing.
    if (
        state == "half_open"
        and failure_kind not in workforce_catalog.QUOTA_REROUTE_FAILURE_KINDS
        and circuit.get("success_in_window") is False
    ):
        return UNPROVEN_FAILING_REASON
    return ""


WORKFORCE_ROUTE_ABSENT_PREFIX = "workforce_route_absent"


def fold_reviewer_runner(runner: str) -> tuple[str, str]:
    """``(canonical_runner, refusal)`` for one reviewer route's runner.

    NF-2026-01009: a reviewer was auto-launched as ``claude_opus-5`` on a host
    whose workforce spells that runner differently (or lacks it), and failed
    only after it started. Every candidate runner is folded through the ONE
    canonical runner fold (``runner_topic_policy.canonical_runner_id``) onto
    the runner ids this host's launcher owns workforce rows for, so a variant
    spelling becomes the launchable id byte-for-byte. A claude-family runner
    that folds onto no row is exactly what the launcher refuses with
    ``workforce_route_absent`` for a pinned model, so it is refused HERE,
    typed, instead. Other runner families keep the launcher's own
    adapter-level handling, as do adapter-named generic runners.
    """
    from . import process_launcher  # local import: process_launcher imports this module
    from . import runner_topic_policy

    rows = process_launcher._CANONICAL_WORKFORCE
    owners = tuple(dict.fromkeys(owner for owner, _adapter in rows))
    canonical = runner_topic_policy.canonical_runner_id(runner, owners)
    if canonical is not None:
        return canonical, ""
    adapters = {adapter for _owner, adapter in rows}
    if runner.startswith("claude_") and runner not in adapters:
        return runner, f"{WORKFORCE_ROUTE_ABSENT_PREFIX}:runner={runner}"
    return runner, ""


BLIND_CARD_SKIP_REASON = "reviewer_skipped:blind_card"
_BLIND_CARD_MARKERS = frozenset({"blind", "annotation"})
# A marker value may name its shard but nothing else: ``blind_spots`` or
# ``type_annotations`` describe code work and never mark a card blind.
_BLIND_CARD_VALUE_TOKENS = _BLIND_CARD_MARKERS | {"shard"}
_CARD_MARKER_SPLIT = re.compile(r"[^a-z0-9]+")


def _card_marker_tokens(value: Any) -> set[str]:
    """Blind markers carried by values made ONLY of blind/annotation/shard tokens."""
    values = [value] if isinstance(value, str) else (
        list(value) if isinstance(value, (list, tuple, set, frozenset)) else []
    )
    tokens: set[str] = set()
    for item in values[:64]:
        if not isinstance(item, str):
            continue
        parts = {t for t in _CARD_MARKER_SPLIT.split(item.lower()[:200]) if t}
        if parts <= _BLIND_CARD_VALUE_TOKENS:
            tokens |= parts & _BLIND_CARD_MARKERS
    return tokens


def reviewer_blind_card_reason(card: Any) -> str:
    """``BLIND_CARD_SKIP_REASON`` when no reviewer may read this card, else ``""``.

    NF-2026-01009: a blind / annotation shard carries no code to review, and a
    reviewer reading it breaks the blind. The card's ``work_kind`` (or
    ``work_kinds``) and ``tags`` decide it: a value made only of the tokens
    ``blind`` / ``annotation`` (optionally ``shard``) marks the card.
    """
    if not isinstance(card, Mapping):
        return ""
    tokens: set[str] = set()
    for key in ("work_kind", "work_kinds", "tags"):
        tokens |= _card_marker_tokens(card.get(key))
    return BLIND_CARD_SKIP_REASON if tokens & _BLIND_CARD_MARKERS else ""


#: NF-2026-01056: a reviewer route whose MEASURED acceptance is 0.0 over at
#: least this many samples is demoted while another eligible reviewer exists.
ZERO_ACCEPTANCE_MIN_SAMPLES = 5
ZERO_ACCEPTANCE_DEMOTION_REASON = "reviewer_demoted:measured_zero_acceptance"


def _zero_acceptance_demotion(candidate: Mapping[str, Any]) -> dict[str, Any] | None:
    """The demotion record for a ranked candidate with 0.0 measured acceptance.

    Reads the workforce outcome evidence the ranker attached
    (``score_components.outcome_evidence``). Absent, non-numeric or
    under-sampled evidence is unknown and never demotes.
    """

    components = candidate.get("score_components")
    evidence = components.get("outcome_evidence") if isinstance(components, Mapping) else None
    if not isinstance(evidence, Mapping):
        return None
    rate = evidence.get("accepted_rate")
    samples = evidence.get("sample_count")
    if (
        isinstance(rate, bool) or not isinstance(rate, (int, float))
        or isinstance(samples, bool) or not isinstance(samples, int)
    ):
        return None
    if rate != 0.0 or samples < ZERO_ACCEPTANCE_MIN_SAMPLES:
        return None
    return {
        "reason": ZERO_ACCEPTANCE_DEMOTION_REASON,
        "accepted_rate": 0.0,
        "sample_count": samples,
        "accepted_rate_source": str(evidence.get("accepted_rate_source") or "")[:200],
    }


# NF-2026-01202: a high/critical candidate, or one above either size, does not
# get a cheapest-tier reviewer while a stronger route is available.
REVIEW_STRONG_FILE_BYTES = 200 * 1024
REVIEW_STRONG_DIFF_BYTES = 64 * 1024
_CHEAPEST_REVIEWER_TIER = "haiku"
_BELOW_REVIEWER_TIER = "below_reviewer_tier_floor"
# Bounds on measuring one candidate; past either the size is a floor, not a total.
_REVIEW_SIZE_PATH_LIMIT = 200
_REVIEW_SIZE_READ_LIMIT = 8 * 1024 * 1024
# Bytes read across both sides of all paths; one selection reads no more.
_REVIEW_SIZE_TOTAL_LIMIT = 32 * 1024 * 1024


def _route_cheapest_tier(route: Mapping[str, Any]) -> bool:
    """Whether ``route`` serves a haiku-class model, under either spelling."""
    model = str(route.get("model") or "")
    canonical = _canonical_route_model(
        str(route.get("runner") or ""), str(route.get("adapter_id") or ""), model,
    )
    return _CHEAPEST_REVIEWER_TIER in f"{model} {canonical}".lower()


def _measured_side(path: Path) -> tuple[int, bytes | None]:
    """Size and line-ending-neutral bytes of one side; an absent file is empty.

    Anything but a regular file is refused: the worker writes this tree, and a
    link to a device or a pipe would stall the drain that routes reviewers. The
    check is on the opened descriptor (no-follow, non-blocking), so the path
    cannot be swapped between check and read. A host without O_NOFOLLOW keeps a
    link pre-check, since its open would follow one.
    """
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        if not nofollow and not stat.S_ISREG(path.lstat().st_mode):
            raise OSError("review_size_not_a_regular_file")
        fd = os.open(
            path,
            os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0),
        )
    except FileNotFoundError:
        return 0, b""
    handle = None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("review_size_not_a_regular_file")
        if info.st_size <= _REVIEW_SIZE_READ_LIMIT:
            handle = os.fdopen(fd, "rb")
    finally:
        if handle is None:
            os.close(fd)
    if handle is None:
        return info.st_size, None
    with handle:
        data = handle.read(_REVIEW_SIZE_READ_LIMIT + 1)
    if len(data) > _REVIEW_SIZE_READ_LIMIT:
        return len(data), None
    return info.st_size, data.replace(b"\r\n", b"\n")


def _changed_line_bytes(old: bytes, new: bytes) -> int:
    """Bytes of the lines that differ between two sides, order included.

    Lines on one side only count by multiset difference. Order is judged on
    anchors, the lines occurring exactly once on each side: the anchors outside
    a longest increasing run of new-side positions (taken in old-side order)
    moved, and count once per side. Duplicated lines count only through the
    multiset difference. O(n log n) in the line count.
    """
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    before = Counter(old_lines)
    after = Counter(new_lines)
    changed = sum(
        len(line) * count
        for side in (after - before, before - after)
        for line, count in side.items()
    )
    position = {
        line: index
        for index, line in enumerate(new_lines)
        if after[line] == 1 and before[line] == 1
    }
    anchors = [line for line in old_lines if line in position]
    tails: list[int] = []
    tail_index: list[int] = []
    previous = [-1] * len(anchors)
    for index, line in enumerate(anchors):
        key = position[line]
        slot = bisect_left(tails, key)
        if slot:
            previous[index] = tail_index[slot - 1]
        if slot == len(tails):
            tails.append(key)
            tail_index.append(index)
        else:
            tails[slot] = key
            tail_index[slot] = index
    in_order = bytearray(len(anchors))
    index = tail_index[-1] if tail_index else -1
    while index >= 0:
        in_order[index] = 1
        index = previous[index]
    moved = sum(len(line) for line, kept in zip(anchors, in_order) if not kept)
    return changed + 2 * moved


def _candidate_byte_sizes(
    repo: Path, worktree: Any, paths: Any
) -> tuple[int | None, int | None]:
    """``(largest touched file, changed bytes)``; ``None`` where unknown.

    Changed bytes are the lines present on one side only, comparing the retained
    candidate with the canonical checkout. A path that cannot be measured, that
    resolves outside its tree, or that would pass the total read budget leaves a
    total unknown unless what was measured already exceeds its threshold.
    """
    if not str(worktree or "") or not isinstance(paths, list) or not paths:
        return None, None
    root = Path(str(worktree))
    if not root.is_dir():
        return None, None
    try:
        root_real, repo_real = root.resolve(), Path(repo).resolve()
    except (OSError, RuntimeError):
        return None, None
    largest = changed = spent = 0
    partial = len(paths) > _REVIEW_SIZE_PATH_LIMIT
    for raw in paths[:_REVIEW_SIZE_PATH_LIMIT]:
        if largest > REVIEW_STRONG_FILE_BYTES and changed > REVIEW_STRONG_DIFF_BYTES:
            partial = True  # both floors already decide routing; stop reading
            break
        relative = Path(str(raw or ""))
        if not relative.parts or relative.anchor or ".." in relative.parts:
            partial = True
            continue
        old_path, new_path = repo_real / relative, root_real / relative
        try:
            # An intermediate symlink or junction directory escapes its tree.
            if not (
                old_path.resolve(strict=False).is_relative_to(repo_real)
                and new_path.resolve(strict=False).is_relative_to(root_real)
            ):
                partial = True
                continue
            old_size, old = _measured_side(old_path)
            new_size, new = _measured_side(new_path)
        except (OSError, ValueError, RuntimeError):  # ValueError: embedded NUL
            partial = True
            continue
        spent += sum(
            len(data) if data is not None else min(size, _REVIEW_SIZE_READ_LIMIT + 1)
            for size, data in ((old_size, old), (new_size, new))
        )
        if spent > _REVIEW_SIZE_TOTAL_LIMIT:
            partial = True  # this file passes the budget: uncounted, read no more
            break
        largest = max(largest, old_size, new_size)
        if old is None or new is None:
            changed += max(old_size, new_size)
            continue
        changed += _changed_line_bytes(old, new)
    if not partial:
        return largest, changed
    return (
        largest if largest > REVIEW_STRONG_FILE_BYTES else None,
        changed if changed > REVIEW_STRONG_DIFF_BYTES else None,
    )


def candidate_review_profile(repo: Path, card: Any) -> dict[str, Any]:
    """Risk tier and byte sizes of the candidate on one target card. Never raises."""
    card = card if isinstance(card, Mapping) else {}
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    evidence = evidence if isinstance(evidence, Mapping) else {}
    gate = evidence.get("quality_gate")
    gate = gate if isinstance(gate, Mapping) else {}
    recorded = [card.get("risk_tier")]
    for key in ("review_risk_profile", "risk_profile"):
        if isinstance(gate.get(key), Mapping):
            recorded.append(gate[key].get("effective_tier"))
    tiers = [str(value or "").strip().lower() for value in recorded]
    workspace = evidence.get("workspace")
    largest, changed = _candidate_byte_sizes(
        Path(repo),
        workspace.get("path") if isinstance(workspace, Mapping) else "",
        evidence.get("changed_paths"),
    )
    return {
        "risk_tier": max(
            (tier for tier in tiers if tier in quality_evidence.RISK_TIERS),
            key=quality_evidence.RISK_TIERS.index, default="",
        ),
        "largest_file_bytes": largest,
        "changed_bytes": changed,
    }


def reviewer_floor_signals(profile: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Why the cheapest reviewer tier is not enough for ``profile``, or ``()``.

    ``None`` states no candidate. In a stated profile an unknown risk or size is
    never read as low or small.
    """
    if profile is None:
        return ()
    signals: list[str] = []
    tier = str(profile.get("risk_tier") or "").strip().lower()
    if tier in (quality_evidence.RISK_HIGH, quality_evidence.RISK_CRITICAL):
        signals.append("risk:" + tier)
    elif tier not in quality_evidence.RISK_TIERS:
        signals.append("risk_unknown")
    for key, limit, name in (
        ("largest_file_bytes", REVIEW_STRONG_FILE_BYTES, "large_file"),
        ("changed_bytes", REVIEW_STRONG_DIFF_BYTES, "large_diff"),
    ):
        size = profile.get(key)
        if type(size) is not int or size < 0:
            signals.append(name + "_unknown")
        elif size > limit:
            signals.append(f"{name}:{size}")
    return tuple(signals)


def _reviewer_downgrade(
    signals: Iterable[str], skipped: Iterable[Mapping[str, Any]]
) -> dict[str, Any]:
    """The record of a forced cheapest-tier reviewer: why no stronger one ran."""
    refused = [
        str(row.get("skip") or "") for row in skipped if not _route_cheapest_tier(row)
    ]
    return {
        # ``policy_disabled`` is the owner's model settings: a choice, not an outage.
        "reason": "cost_policy" if "policy_disabled" in refused else "route_unavailable",
        "signals": list(signals),
        "stronger_route_refusals": sorted({why[:80] for why in refused if why})[:8],
    }


def select_reviewer_route(
    repo: Path,
    reviewer_task_id: str,
    lens: str,
    *,
    excluded_routes: frozenset[tuple[str, str, str]] = frozenset(),
    excluded_adapters: frozenset[str] = frozenset(),
    started_routes: tuple[tuple[str, str, str], ...] = (),
    excluded_models: frozenset[str] = frozenset(),
    capability_floor_strict: bool = False,
    candidate_profile: Mapping[str, Any] | None = None,
    proven_routes: frozenset[tuple[str, str, str]] = frozenset(),
) -> Mapping[str, Any]:
    """Select a reviewer route sized to the candidate (NF-2026-01202).

    When ``candidate_profile`` calls for more than the cheapest tier, those
    routes are set aside first. They are taken only when nothing else can be,
    and the route then carries ``route_downgrade`` naming why.
    """
    options: dict[str, Any] = {
        "excluded_routes": excluded_routes,
        "excluded_adapters": excluded_adapters,
        "started_routes": started_routes,
        "excluded_models": excluded_models,
        "capability_floor_strict": capability_floor_strict,
    }
    if proven_routes:
        options["proven_routes"] = proven_routes
    signals = reviewer_floor_signals(candidate_profile)
    if not signals:
        return _select_reviewer_route_once(repo, reviewer_task_id, lens, **options)
    skipped: list[dict[str, Any]] = []
    stronger: Mapping[str, Any] | None = None
    try:
        first = _select_reviewer_route_once(
            repo, reviewer_task_id, lens, avoid_cheapest_tier=True,
            skipped_out=skipped, **options,
        )
    except ReviewRouteUnavailable as exc:
        skipped = list(exc.skipped)
    else:
        fallback = first.get("route_fallback") or {}
        if fallback.get("reason") not in _DEMOTED_LAST_RESORT_REASONS:
            return first
        stronger = first
    try:
        route = _select_reviewer_route_once(repo, reviewer_task_id, lens, **options)
    except ReviewRouteUnavailable:
        if stronger is None:
            raise
        return stronger
    if not _route_cheapest_tier(route):
        return route
    if (
        stronger is not None
        and (route.get("route_fallback") or {}).get("reason")
        in _DEMOTED_LAST_RESORT_REASONS
    ):
        # Both are half-open: the stronger one wins and nothing was downgraded.
        return stronger
    return {**route, "route_downgrade": _reviewer_downgrade(signals, skipped)}


def _select_reviewer_route_once(
    repo: Path,
    reviewer_task_id: str,
    lens: str,
    *,
    excluded_routes: frozenset[tuple[str, str, str]] = frozenset(),
    excluded_adapters: frozenset[str] = frozenset(),
    started_routes: tuple[tuple[str, str, str], ...] = (),
    excluded_models: frozenset[str] = frozenset(),
    capability_floor_strict: bool = False,
    avoid_cheapest_tier: bool = False,
    skipped_out: list[dict[str, str]] | None = None,
    proven_routes: frozenset[tuple[str, str, str]] = frozenset(),
) -> Mapping[str, Any]:
    """Select one currently available review worker through canonical policy.

    ``started_routes`` (NF-2026-02356) are routes with a recorded successful
    start on this host, best first; empty keeps the plain ranked selection.
    ``excluded_models`` and ``capability_floor_strict`` (NF-2026-01206) are set
    only for a timeout fallback: every route serving the timed-out model is
    skipped, and a route the ranker set aside for the risk/quality floor is
    never taken as a fallback.
    """
    readiness = task_store.storage_readiness(repo)
    if not readiness.ready:
        raise RuntimeError("review_route_storage_not_ready:" + readiness.reason)
    # M4.1: the owner's model settings are the canonical enable switch, loaded
    # once per selection the way repo_policy readiness loads them. Unreadable
    # settings name their cause and defer like every other route refusal; they
    # never read as "everything enabled".
    try:
        model_policy = model_settings.load(repo)
    except model_settings.ModelSettingsError as exc:
        raise RuntimeError("review_route_model_settings_invalid:" + str(exc)) from exc
    task = workforce_router.TaskRequirements.build(
        task_id=reviewer_task_id,
        repo_id=readiness.repo_id,
        kinds=("review",),
        # Reviewers only produce read-only evidence; the manager remains the
        # acceptance authority.  ``critical`` unnecessarily excluded every
        # high-capability fallback when the sole critical route was exhausted.
        risk="high",
        tool_needs=("source-graph", "session-manager", "ai-memory", "kb"),
    )
    # A None catalog makes rank_task rebuild the bare one itself, which is
    # precisely the conservative-prior ranking this did unconditionally before.
    ranked = workforce_catalog.rank_task(repo, task, catalog=routing_catalog(repo))
    primary: list[Mapping[str, Any]] = []
    contract = ranked.get("launch_contract")
    if isinstance(contract, Mapping):
        primary.append(contract)
    ranker_excluded: list[tuple[Mapping[str, Any], tuple[str, ...]]] = []
    # NF-2026-01056: measured-zero-acceptance evidence per (adapter, model).
    zero_acceptance: dict[tuple[str, str], dict[str, Any]] = {}
    for candidate in ranked.get("candidates") or []:
        if not isinstance(candidate, Mapping):
            continue
        entry = {
            "runner": candidate.get("execution_runner"),
            "adapter_id": candidate.get("adapter_id"),
            "model": candidate.get("model"),
        }
        demotion = _zero_acceptance_demotion(candidate)
        if demotion is not None:
            zero_acceptance.setdefault(
                (str(entry["adapter_id"] or ""), str(entry["model"] or "")), demotion
            )
        if candidate.get("excluded") is True:
            ranker_excluded.append((entry, _ranker_exclusion_reasons(candidate)))
        else:
            primary.append(entry)
    seen: set[tuple[str, str, str]] = set()
    skipped: list[dict[str, str]] = []
    # Routes demoted for measured zero acceptance, in rank order: the selection
    # evidence of every returned route, and the last resort when nothing else
    # is eligible.
    demoted_zero: list[dict[str, Any]] = []
    # Ranker exclusion reasons of a zero-acceptance route demoted in the soft
    # fallback pass, so its last-resort selection keeps that context.
    zero_exclusions: dict[tuple[str, str, str], tuple[str, ...]] = {}

    def _demote_zero_acceptance(
        route: Mapping[str, str], *, ranker_exclusion: Iterable[str] = ()
    ) -> bool:
        demotion = zero_acceptance.get((route["adapter_id"], route["model"]))
        if demotion is None:
            return False
        _record_skip(route, demotion["reason"])
        if len(demoted_zero) < _REVIEW_ROUTE_SKIP_LIMIT:
            demoted_zero.append({**route, **demotion})
            reasons = tuple(str(reason) for reason in ranker_exclusion)
            if reasons:
                zero_exclusions.setdefault(_review_route_identity(route), reasons)
        return True

    def _selected(route: Mapping[str, Any]) -> Mapping[str, Any]:
        if not demoted_zero:
            return route
        return {**route, "route_demotions": [dict(row) for row in demoted_zero]}

    def _record_skip(route: Mapping[str, str], why: str) -> None:
        if len(skipped) < _REVIEW_ROUTE_SKIP_LIMIT:
            skipped.append({
                "runner": route["runner"],
                "adapter_id": route["adapter_id"],
                "model": route["model"],
                "skip": why,
            })

    def _examine(candidate: Mapping[str, Any]) -> tuple[dict[str, str], str] | None:
        route = {
            "runner": str(candidate.get("runner") or ""),
            "adapter_id": str(candidate.get("adapter_id") or ""),
            "model": str(candidate.get("model") or ""),
        }
        # NF-2026-01009: fold the runner onto this host's one launchable
        # spelling BEFORE identity/dedupe and the hard filters, so a variant
        # spelling is never returned and an unroutable one is refused typed.
        folded, absent = fold_reviewer_runner(route["runner"]) if route["runner"] else ("", "")
        if folded:
            route["runner"] = folded
        identity = _review_route_identity(route)
        if not all(identity) or identity in seen:
            return None
        seen.add(identity)
        if absent:
            return route, absent
        if _route_model_excluded(route, excluded_models):
            return route, "excluded_model"
        refusal = _review_route_refusal(
            repo, route, identity, model_policy, excluded_routes, excluded_adapters,
        )
        if not refusal and avoid_cheapest_tier and _route_cheapest_tier(route):
            refusal = _BELOW_REVIEWER_TIER
        return route, refusal

    # NF-2026-02356: with a recorded start on this host, a ranked route that
    # has started beats a ranked one that never has; with none, the first
    # launchable ranked route wins exactly as before.
    # NF-2026-02404: the first DEMOTED route (credential_unrecovered), kept as
    # the last resort only; every other refusal is recorded exactly as before.
    demoted: list[dict[str, str]] = []
    # NF-2026-03288: the first route refused as failing_never_succeeded, kept as
    # the last resort only when no proven route exists on this host.
    unproven: list[dict[str, str]] = []
    unproven_ids: set[tuple[str, str, str]] = set()

    def _refuse(route: Mapping[str, str], why: str) -> None:
        _record_skip(route, why)
        # NF-2026-01202: the pass that avoids the cheapest tier never keeps one
        # as its last resort, or it would outrank an equally half-open stronger route.
        if (
            why == CREDENTIAL_UNRECOVERED_REASON and not demoted
            and not (avoid_cheapest_tier and _route_cheapest_tier(route))
        ):
            demoted.append(dict(route))
        # NF-2026-03288: the same first-route rule for a failing route that has
        # never succeeded, under the same cheapest-tier guard.
        if (
            why == UNPROVEN_FAILING_REASON and not unproven
            and not (avoid_cheapest_tier and _route_cheapest_tier(route))
        ):
            unproven.append(dict(route))
        if why == UNPROVEN_FAILING_REASON:
            unproven_ids.add(_review_route_identity(route))

    started = frozenset(started_routes)
    first_launchable: dict[str, str] | None = None
    for candidate in primary:
        examined = _examine(candidate)
        if examined is None:
            continue
        route, refusal = examined
        if refusal:
            _refuse(route, refusal)
            continue
        if _demote_zero_acceptance(route):
            continue
        if not started or _review_route_identity(route) in started:
            return _selected(route)
        if first_launchable is None:
            first_launchable = route
    if first_launchable is not None:
        return _selected(first_launchable)
    # Every ranked route is refused. A route that has STARTED on this host is
    # better evidence than a never-started one the ranker set aside, so it is
    # tried first -- through the same hard filters, and never past a ranker
    # exclusion that says the route cannot run.
    ranker_hard = {
        _review_route_identity(entry): reasons
        for entry, reasons in ranker_excluded
        if not _ranker_exclusion_is_fallback_eligible(
            reasons, capability_floor_strict=capability_floor_strict,
        )
    }
    for identity in started_routes:
        examined = _examine(dict(zip(("runner", "adapter_id", "model"), identity)))
        if examined is None:
            continue
        route, refusal = examined
        if identity in ranker_hard:
            _record_skip(route, "ranker_excluded:" + ",".join(ranker_hard[identity]))
            continue
        if refusal:
            _refuse(route, refusal)
            continue
        if _demote_zero_acceptance(route):
            continue
        return _selected({**route, "route_fallback": {"reason": "started_route_fallback"}})
    # Fallback pass: the ranker preferred nothing, so a launchable route it
    # excluded only for a soft reason beats parking every reviewer lens.
    for candidate, reasons in ranker_excluded:
        examined = _examine(candidate)
        if examined is None:
            continue
        route, refusal = examined
        if not _ranker_exclusion_is_fallback_eligible(
            reasons, capability_floor_strict=capability_floor_strict,
        ):
            _record_skip(route, "ranker_excluded:" + ",".join(reasons))
            continue
        if refusal:
            _refuse(route, refusal)
            continue
        if _demote_zero_acceptance(route, ranker_exclusion=reasons):
            continue
        return _selected({
            **route,
            "route_fallback": {
                "reason": "ranked_routes_exhausted",
                "ranker_exclusion": list(reasons),
            },
        })
    # NF-2026-01056: a launchable route demoted ONLY for measured zero
    # acceptance is the last resort when no other reviewer is eligible. The
    # same started-route preference as the passes above applies, and a route
    # the ranker had set aside keeps its exclusion reasons on the record.
    if demoted_zero:
        last = next(
            (
                row for row in demoted_zero
                if started and _review_route_identity(row) in started
            ),
            demoted_zero[0],
        )
        last_fallback: dict[str, Any] = {"reason": "zero_acceptance_last_resort"}
        exclusion = zero_exclusions.get(_review_route_identity(last))
        if exclusion:
            last_fallback["ranker_exclusion"] = list(exclusion)
        return _selected({
            "runner": last["runner"],
            "adapter_id": last["adapter_id"],
            "model": last["model"],
            "route_fallback": last_fallback,
        })
    if demoted:
        if skipped_out is not None:
            skipped_out.extend(skipped)
        return {
            **demoted[0],
            "route_fallback": {"reason": "credential_unrecovered_last_resort"},
        }
    # NF-2026-03288: a proven route counts only while the owner's model settings
    # enable it and no exclusion names it, so a switched-off route never parks a
    # lens. The unproven route itself is never proof of anything.
    def _proven_usable(identity: tuple[str, str, str]) -> bool:
        if identity in excluded_routes or identity[1] in excluded_adapters:
            return False
        route = {"runner": identity[0], "adapter_id": identity[1], "model": identity[2]}
        if _route_model_excluded(route, excluded_models):
            return False
        return _review_route_policy_enabled(model_policy, route)

    if unproven and not any(
        identity not in unproven_ids and _proven_usable(identity)
        for identity in proven_routes
    ):
        if skipped_out is not None:
            skipped_out.extend(skipped)
        return {
            **unproven[0],
            "route_fallback": {"reason": "failing_never_succeeded_last_resort"},
        }
    raise ReviewRouteUnavailable(lens, skipped)


# A reviewer still spawning (reviewer_claim_bound / provider_spawn_committed)
# or being cancelled is live; treating it as not running fails the chain
# action and retires the chain's remaining actions (NF-2026-02108).
_REVIEWER_RUNNING_STATES = frozenset({
    "starting", "running", "processing", "finalizing", "reconcile_pending",
    "reviewer_claim_bound", "provider_spawn_committed", "cancel_requested",
})
_REVIEWER_MECHANICAL_TERMINAL_STATES = frozenset({
    "launch_failed", "worker_failed", "validation_failed", "finalize_failed",
    "output_budget_exceeded", "blocked", "timed_out", "cancelled", "canceled",
})

# Account limits bar every model on the adapter; the route-scoped provider_quota class does not.
_ACCOUNT_LIMIT_FAILURE_CLASS = "provider_account_limit"
_ACCOUNT_LIMIT_REFUSAL_STEMS = tuple(
    f"{runtime_adapters.OUTCOME_PROVIDER_REFUSED}_{kind}"
    for kind in (
        runtime_adapters.REFUSAL_SESSION_LIMIT,
        runtime_adapters.REFUSAL_QUOTA_EXHAUSTED,
        runtime_adapters.REFUSAL_RATE_LIMITED,
    )
)

# First-match wins: the account-limit class must precede provider_quota and provider_refusal.
_REVIEWER_FAILURE_CLASS_MARKERS = (
    (_ACCOUNT_LIMIT_FAILURE_CLASS, _ACCOUNT_LIMIT_REFUSAL_STEMS),
    ("provider_credit", ("monthly_credit_limit", "credit_limit", "insufficient_credit")),
    ("provider_quota", ("quota", "rate_limit")),
    ("provider_refusal", ("refusal", "refused", "rejected_by_provider")),
    ("provider_timeout", ("timed_out", "timeout")),
    ("provider_auth", ("authentication", "authorization", "credential")),
    ("model_unavailable", ("model_unavailable", "model_not_found")),
    ("output_budget", ("output_budget",)),
    ("cancelled", ("cancelled", "canceled")),
)


def _reviewer_failure_class(status: Mapping[str, Any], card: Mapping[str, Any]) -> str:
    """Classify bounded failure signals without retaining their raw text."""
    latest = status.get("latest_event")
    latest = latest if isinstance(latest, Mapping) else {}
    terminal = card.get("terminal_failure")
    terminal = terminal if isinstance(terminal, Mapping) else {}
    evidence = terminal.get("evidence")
    evidence = evidence if isinstance(evidence, Mapping) else {}
    values = (
        status.get("state"), status.get("terminal_substatus"), status.get("reason"),
        status.get("error_code"), status.get("code"),
        latest.get("failure_kind"), latest.get("diagnostic"), latest.get("error"),
        latest.get("code"), card.get("terminal_substatus"), card.get("worker_status"),
        card.get("blocker_reason"), terminal.get("substatus"),
        terminal.get("failure_class"), evidence.get("error"), evidence.get("code"),
    )
    signal = " ".join(
        str(value).strip().lower() for value in values
        if isinstance(value, str) and value.strip()
    )
    if reviewer_launch_refusal.launch_class_signal(status, card, signal):
        return reviewer_launch_refusal.LAUNCH_FAILURE_CLASS  # NF-2026-02086
    for failure_class, markers in _REVIEWER_FAILURE_CLASS_MARKERS:
        if any(marker in signal for marker in markers):
            return failure_class
    return "mechanical_terminal"


def mechanical_reviewer_failure_reason(status: Any) -> str:
    """Return a bounded system-owned terminal reviewer failure, or ``""``.

    Reviewer cards are read-only and can produce a judgment only through
    ``review_ready``.  A launch/worker/timeout terminal is therefore a route
    attempt failure, never a negative review of the candidate.  Only fixed
    process/card fields are retained here; provider/model prose is never persisted.
    """
    if not isinstance(status, Mapping):
        return ""
    state = str(status.get("state") or "").strip().lower()
    card = status.get("task_card")
    card = card if isinstance(card, Mapping) else {}
    if state == "blocked":
        state = str(
            card.get("terminal_substatus") or card.get("worker_status") or state
        ).strip().lower()
    failure_class = _reviewer_failure_class(status, card)
    if state not in _REVIEWER_MECHANICAL_TERMINAL_STATES:
        if status.get("ok") is False and failure_class != "mechanical_terminal":
            state = "launch_failed"
        else:
            return ""
    if state == "canceled":
        state = "cancelled"
    return f"{state}:{failure_class}"


# --- typed mechanical recovery dispatch (NF-2026-00847) ------------------
#
# ``mechanical_reviewer_failure_reason`` above answers "what shall we RECORD",
# and it keeps its bounded marker vocabulary because durable receipts and
# operator views are pinned to it. It deliberately does NOT answer "what shall
# we DO": its markers are read off a joined signal string, which is exactly the
# prose-shaped evidence a recovery decision may never rest on.
#
# THE DISPATCH BELOW IS THAT SECOND ANSWER, and it has one source: the canonical
# typed disposition in ``terminal_failure_classification``. Only a sealed
# provider receipt, a refusal kind the provider boundary established, or a
# reason AIWorkHub itself minted can name a cause here; everything else
# resolves to ``manager_judgment_unknown`` and starts nothing.
#
# WHY THAT MATTERS HERE SPECIFICALLY. ``_launch_with_successor`` used to give
# EVERY terminal route failure a second provider on a distinct route. A quota
# wall, an exhausted balance, an unavailable dependency and a finalizer race
# all bought a second reviewer launch that could not possibly succeed -- the
# blind relaunch this card exists to remove.

REVIEWER_RECOVERY_SCHEMA = "aiworkhub.review_orchestrator_recovery_dispatch.v1"


def _structured_field(sources: tuple[Any, ...], key: str) -> str:
    """First non-empty ``key`` across ordered structured mappings, else ``""``."""
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


_REVIEWER_CANCELLED_STATES = frozenset({"cancelled", "canceled"})


def _reviewer_route_retry_barred(state: str, card: Mapping[str, Any]) -> bool:
    """Whether a terminal reviewer may NOT take a distinct route (NF-2026-01772).

    A manager/operator cancel is final, and a reviewer whose card carries a
    ``quality_review_submit`` receipt has already reported: relaunching either
    buys a second reviewer nobody asked for. Presence of the receipt alone
    bars it -- the accept fold, not this gate, decides whether it verifies.
    """
    states = {
        state,
        str(card.get("terminal_substatus") or "").strip().lower(),
        str(card.get("worker_status") or "").strip().lower(),
    }
    if states & _REVIEWER_CANCELLED_STATES:
        return True
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    return isinstance(evidence, Mapping) and evidence.get("quality_review_receipt") is not None


def reviewer_terminal_disposition(
    status: Any, *, timeout_route_retry: bool = True,
) -> dict[str, Any]:
    """Canonical typed disposition for one terminal reviewer/worker status.

    Reads ONLY structured, system-owned fields: the process state, the card's
    own terminal substatus, a provider-sealed diagnostic, the refusal kind the
    provider boundary sealed, and the closed-vocabulary reason/diagnostic
    ``terminal_event_authority`` minted. Reviewer, worker and manager prose is
    never an input, so no model can talk its own card into a relaunch.
    """
    if not isinstance(status, Mapping):
        return terminal_failure_classification.failure_disposition_from_substatus()
    card = status.get("task_card")
    card = card if isinstance(card, Mapping) else {}
    latest = status.get("latest_event")
    latest = latest if isinstance(latest, Mapping) else {}
    terminal = card.get("terminal_failure")
    terminal = terminal if isinstance(terminal, Mapping) else {}
    evidence = terminal.get("evidence")
    evidence = evidence if isinstance(evidence, Mapping) else {}

    state = str(status.get("state") or "").strip().lower()
    if state in {"", "blocked"}:
        state = str(
            card.get("terminal_substatus") or card.get("worker_status") or state
        ).strip().lower()

    sealed = None
    for candidate in (
        evidence.get("provider_error"), terminal.get("provider_error"),
        latest.get("provider_error"), status.get("provider_error"),
    ):
        if terminal_failure_classification.sealed_provider_diagnostic(candidate):
            sealed = candidate
            break

    sources = (evidence, terminal, latest, status)
    # ``error``/``diagnostic`` on a terminal event are already the
    # classifier's own closed-vocabulary strings, never provider text --
    # see ``terminal_failure_classification.terminal_event_authority``.
    reason = (
        _structured_field(sources, "reason")
        or _structured_field(sources, "error")
        or _structured_field(sources, "diagnostic")
    )
    # A reviewer's OWN vscode_lm turn-protocol code (NF-2026-01409), a transport
    # or host code (NF-2026-01772) and a launch-class START failure in this
    # sandbox (NF-2026-02086) each name the ADAPTER, not the candidate or the
    # manager: route_retry on a distinct route instead of a manager hold --
    # unless the manager cancelled the reviewer or it already submitted.
    barred = _reviewer_route_retry_barred(state, card)
    if not barred:
        credential_code = terminal_failure_classification.reviewer_route_credential_code(
            reason
        )
        if credential_code:
            return terminal_failure_classification.reviewer_route_credential_disposition(
                credential_code, terminal_state=state,
            )
        behaviour_code = (
            terminal_failure_classification.reviewer_route_behaviour_code(reason)
            or terminal_failure_classification.reviewer_route_transport_code(reason)
            or reviewer_launch_refusal.launch_failure_code(
                mechanical_reviewer_failure_reason(status)
            )
        )
        if behaviour_code:
            return terminal_failure_classification.reviewer_route_retry_disposition(
                behaviour_code, terminal_state=state,
            )
    disposition = terminal_failure_classification.failure_disposition_from_substatus(
        terminal_substatus=state,
        sealed_diagnostics=sealed,
        # ``error_code`` is the launcher's own closed-vocabulary field on a
        # terminal receipt. It is read through the refusal-kind ALLOWLIST, so a
        # value that vocabulary does not contain places nothing -- the field
        # can select a known refusal, never synthesise one.
        refusal_kind=(
            _structured_field(sources, "refusal_kind")
            or _structured_field(sources, "error_code")
        ),
        reason=reason,
    )
    # NF-2026-01206: a reviewer that timed out or stalled, and that nothing
    # stronger placed (a sealed receipt, a refusal kind, a minted reason all
    # win), failed on its ROUTE: one distinct-route retry instead of the
    # fail-closed manager hold. Only the structured state, the card's own
    # terminal failure class/substatus and the minted reason are read.
    if (
        timeout_route_retry
        and not barred
        and terminal_failure_classification.disposition_action(disposition)
        == terminal_failure_classification.ACTION_MANAGER_JUDGMENT_UNKNOWN
    ):
        timeout_code = terminal_failure_classification.reviewer_route_timeout_code(
            state, terminal.get("failure_class"), terminal.get("substatus"), reason,
        )
        if timeout_code:
            return terminal_failure_classification.reviewer_route_timeout_disposition(
                timeout_code, terminal_state=state,
            )
    return disposition


# The actions after which ANOTHER reviewer attempt on this lens cannot help:
# the candidate, the credential, the dependency, the bookkeeping or a manager
# has to move first. ``route_retry`` and ``capacity_hold`` are deliberately
# absent, because both really are answerable by a DISTINCT eligible route --
# immediately for a provider-asserted transient, on a later reconcile pass for
# capacity, and never on the same route before its reset.
ROUTE_HOLD_ACTIONS: frozenset[str] = (
    terminal_failure_classification.DISPOSITION_ACTIONS
    - {
        terminal_failure_classification.ACTION_ROUTE_RETRY,
        terminal_failure_classification.ACTION_CAPACITY_HOLD,
    }
)

# The retired attempt's own ``failure_reason`` carries the hold, so the decision
# survives a process restart with no new table and no new column: the durable
# row that already records WHY this route was retired now also records what the
# typed disposition said to do about it.
_ROUTE_HOLD_MARKER = ":hold="
_PRE_PROVIDER_HOLD_MARKER = ":provider_launched=false"
# NF-2026-02107: the retired attempt's adapter failed on its own credential.
_ADAPTER_CREDENTIAL_MARKER = ":adapter_credential"
# The one refusal ``_review_receipt`` raises when a reviewer card carries no
# sealed terminal receipt.
_REVIEWER_TERMINAL_RECEIPT_MISSING = "reviewer_terminal_receipt_missing"
# NF-2026-02397: a replayed attempt retired because its SOURCE reviewer's
# receipt is gone; the lens then plans a fresh reviewer.
_REPLAY_SOURCE_RECEIPT_MISSING_RETIREMENT = (
    "replay_source_" + _REVIEWER_TERMINAL_RECEIPT_MISSING
)


def _replay_source_identity(
    identity: Mapping[str, Any], replay: Mapping[str, Any]
) -> dict[str, str]:
    """The SOURCE chain's target identity a replayed report was written against."""
    return {
        "target_task_id": str(identity["target_task_id"]),
        "target_request_id": str(replay.get("source_target_request_id") or ""),
        "claim_epoch": str(replay.get("source_claim_epoch") or ""),
    }


def route_attempt_hold(failure_reason: Any) -> str:
    """The held ACTION recorded on a retired route attempt, or ``""``.

    Only an action from :data:`ROUTE_HOLD_ACTIONS` is returned, so a reason
    string carrying anything else -- including one written before this existed
    -- reads as "not held" and keeps the previous behaviour exactly.
    """
    _head, separator, held = str(failure_reason or "").partition(_ROUTE_HOLD_MARKER)
    if not separator:
        return ""
    return held if held in ROUTE_HOLD_ACTIONS else ""


def _route_attempt_was_pre_provider_hold(failure_reason: Any) -> bool:
    """Whether a typed launch receipt proved no provider process was started."""
    return _PRE_PROVIDER_HOLD_MARKER in str(failure_reason or "")


def reviewer_route_account_limited(failure_reason: Any) -> bool:
    """Whether a retired attempt's persisted reason carries the account-limit failure class."""
    tokens = [token.strip() for token in str(failure_reason or "").split(":")]
    return _ACCOUNT_LIMIT_FAILURE_CLASS in tokens


# NF-2026-01620: the reason an attempt is retired with when its reviewer sealed a
# report saying it could not inspect the candidate. ``review_ready`` is the state
# that reviewer really ended in; the class is the accept fold's own status name.
_COULD_NOT_INSPECT_RETIREMENT = (
    "review_ready:" + quality_evidence.STATUS_REVIEWER_COULD_NOT_INSPECT
)


def reviewer_route_could_not_inspect(failure_reason: Any) -> bool:
    """Whether a retired attempt's persisted reason says its reviewer could not inspect."""
    tokens = [token.strip() for token in str(failure_reason or "").split(":")]
    return quality_evidence.STATUS_REVIEWER_COULD_NOT_INSPECT in tokens


# NF-2026-01096: the same retirement when the HUB measured the reviewer blind
# (its audit ledger saw no candidate-overlay read). That is a fact about the one
# reviewer session, so only this reason may fall back to another model on the
# same adapter; a report-side could-not-inspect keeps indicting the adapter.
_OVERLAY_UNREACHABLE_RETIREMENT = (
    _COULD_NOT_INSPECT_RETIREMENT
    + ":"
    + quality_evidence.BLIND_BRANCH_OVERLAY_UNREACHABLE
)


def reviewer_route_overlay_unreachable(failure_reason: Any) -> bool:
    """Whether a retired attempt's reason is the hub-measured could-not-inspect one."""
    tokens = [token.strip() for token in str(failure_reason or "").split(":")]
    return (
        reviewer_route_could_not_inspect(failure_reason)
        and quality_evidence.BLIND_BRANCH_OVERLAY_UNREACHABLE in tokens
    )


def blind_accept_receipt_fields(
    report: Any, lens: str, target_changed_path_hashes: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """NF-2026-01068: the accept-receipt fields of a blind reviewer report, or None.

    Blindness is ``quality_evidence.blind_reviewer_lens_reasons`` -- the accept
    fold's own rule -- bound to the target's sealed ``changed_path_hashes``, so
    a report whose ``inspected_files`` cover only part of the candidate is
    blind here exactly where acceptance refuses it. ``None`` means sighted;
    with no readable target hashes the binding rule is not applied, exactly
    as ``blind_reviewer_lenses`` behaves without them.
    """

    hashes = (
        target_changed_path_hashes
        if isinstance(target_changed_path_hashes, Mapping) and target_changed_path_hashes
        else None
    )
    reasons = quality_evidence.blind_reviewer_lens_reasons(
        (report,), candidate_changed_path_hashes=hashes
    )
    if lens not in reasons:
        return None
    return {
        "could_not_inspect": True,
        "blind_reasons": list(reasons[lens]),
        "missing_paths": list(
            quality_evidence.blind_lens_missing_paths((report,), hashes).get(lens, ())
        ),
    }


def _with_hub_overlay_unreachable(
    blind_fields: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """NF-2026-01096: ``blind_fields`` once the hub measured the reviewer blind.

    The reasons are the accept fold's own vocabulary for the overlay-unreachable
    branch (``quality_evidence.reviewer_report_blind_reasons``), unioned with
    whatever the report-side rules already found; the fact itself comes only
    from ``reviewer_hub_inspection.request_inspection_blind``.
    """

    fields = dict(blind_fields or {})
    reasons = set(fields.get("blind_reasons") or ())
    reasons.update((
        quality_evidence.REVIEWER_BLIND_COULD_NOT_INSPECT,
        f"{quality_evidence.REVIEWER_BLIND_COULD_NOT_INSPECT}:"
        f"{quality_evidence.BLIND_BRANCH_OVERLAY_UNREACHABLE}",
    ))
    fields["could_not_inspect"] = True
    fields["blind_reasons"] = sorted(reasons)
    fields["missing_paths"] = list(fields.get("missing_paths") or ())
    return fields


def accept_receipt_could_not_inspect(receipt: Any) -> bool:
    """Whether a lens's accept receipt recorded a blind (never accepted) reviewer."""
    return isinstance(receipt, Mapping) and receipt.get("could_not_inspect") is True


def manager_ready_reviews(
    lenses: Sequence[str], accept_receipts: Mapping[str, Mapping[str, Any]]
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """The reviews manager_ready PINS, and the blind lenses it only NAMES.

    NF-2026-01068: a lens whose accept receipt is could-not-inspect is never
    pinned -- its reviewer was not accepted and is no verdict -- and is listed
    with its reviewer and the candidate paths it left unread instead. Every
    pinned review still needs the full sealed binding, or this refuses with
    ``manager_ready_review_binding_missing`` exactly as before.
    """

    reviews: list[dict[str, str]] = []
    could_not_inspect: list[dict[str, Any]] = []
    for lens in lenses:
        accepted = accept_receipts.get(lens) or {}
        reviewer_request_id = str(accepted.get("reviewer_request_id") or "")
        # NF-2026-01202: the review packet copies these rows, so each lens names
        # its reviewer model and, when one was forced, why it is the cheap tier.
        route = accepted.get("reviewer_route")
        model = str(route.get("model") or "") if isinstance(route, Mapping) else ""
        downgrade = accepted.get("route_downgrade")
        routing: dict[str, Any] = {"reviewer_model": model} if model else {}
        if isinstance(downgrade, Mapping):
            routing["route_downgrade"] = dict(downgrade)
        if accept_receipt_could_not_inspect(accepted):
            could_not_inspect.append(
                {
                    "lens": lens,
                    "state": quality_evidence.REVIEWER_LENS_STATE_COULD_NOT_INSPECT,
                    "reviewer_request_id": reviewer_request_id,
                    **routing,
                    "missing_paths": [
                        str(path) for path in (accepted.get("missing_paths") or ())
                    ],
                }
            )
            continue
        report_sha256 = str(accepted.get("review_report_sha256") or "")
        receipt_sha256 = str(accepted.get("quality_review_receipt_sha256") or "")
        reviewer_task_id = str(accepted.get("reviewer_task_id") or "")
        submission_id = str(accepted.get("submission_id") or "")
        if (
            not reviewer_request_id
            or not reviewer_task_id
            or not re.fullmatch(r"[0-9a-f]{64}", report_sha256)
            or not re.fullmatch(r"[0-9a-f]{64}", receipt_sha256)
            or not re.fullmatch(r"[0-9a-f]{64}", submission_id)
        ):
            raise RuntimeError("manager_ready_review_binding_missing")
        reviews.append(
            {
                "lens": lens,
                "reviewer_task_id": reviewer_task_id,
                "reviewer_request_id": reviewer_request_id,
                "reviewer_provider": str(accepted.get("reviewer_provider") or ""),
                **routing,
                "report_sha256": report_sha256,
                "quality_review_receipt_sha256": receipt_sha256,
                "submission_id": submission_id,
            }
        )
    return reviews, could_not_inspect


def reviewer_route_adapter_credential(failure_reason: Any) -> bool:
    """Whether a retired attempt's reason says its adapter's credential failed."""
    tokens = [token.strip() for token in str(failure_reason or "").split(":")]
    return _ADAPTER_CREDENTIAL_MARKER.lstrip(":") in tokens


# --- successor start failure (NF-2026-02356) ----------------------------
#
# Measured shape, through the real dispatch over fake launcher receipts: a
# successor that never starts retires as ``launch_failed:mechanical_terminal``
# with ``:hold=manager_judgment_unknown`` (relaunch_distinct_route False), and a
# bare ``ok: False`` refusal carrying no state raised ``reviewer_launch_failed``
# out of ``_require_ok``. Either way the lens then met
# ``review_route_retries_exhausted`` at attempt 2 and parked until a manager
# launched a reviewer by hand.
#
# A start failure is NOT a verdict: no provider ran, so nothing about the
# candidate or the route's judgment is known. It is stamped ``start_failed``,
# which excludes that exact route, lifts the unknown-cause hold, lets the
# successor chain plan the next route, and does not spend an NF847 slot. A typed
# hold (credential, dependency, capacity, account limit), a cancel, a submitted
# report and every failure of a reviewer that RAN keep today's behaviour.
_START_FAILED_MARKER = ":start_failed"
_START_FAILURE_ACTIONS = frozenset({
    terminal_failure_classification.ACTION_MANAGER_JUDGMENT_UNKNOWN,
    terminal_failure_classification.ACTION_ROUTE_RETRY,
})
# Extra attempt rows a lens may hold beyond ``_MAX_ROUTE_ATTEMPTS`` for
# successors that never started: the absolute bound on launches per lens.
_MAX_START_FAILURE_SLOTS = 2
_STARTED_ROUTE_SCAN_LIMIT = 512
_BARE_START_REFUSAL = "launch_failed:launch_refused"


def reviewer_route_start_failed(failure_reason: Any) -> bool:
    """Whether a retired attempt's reason says its reviewer never started."""
    tokens = [token.strip() for token in str(failure_reason or "").split(":")]
    return _START_FAILED_MARKER.lstrip(":") in tokens


def _attempt_never_started(failure_reason: Any) -> bool:
    """Whether a bound attempt's reason proves no provider ever ran for it."""
    return reviewer_route_start_failed(failure_reason) or str(
        failure_reason or ""
    ).startswith("launch_failed:")


def _spent_route_attempts(attempts: Iterable[Mapping[str, Any]]) -> int:
    """Attempts that count against the NF847 ceiling: all but start failures."""
    return sum(
        1 for row in attempts
        if not (
            row["state"] == "retired"
            and reviewer_route_start_failed(row["failure_reason"])
        )
    )


_EXITED_BEFORE_OUTPUT_STATES = frozenset({"worker_failed", "failed", "spawn_failed"})
_PROGRESS_FACT_KEYS = (
    "heartbeat_at", "last_heartbeat_at", "heartbeat_count",
    "last_progress_at", "progress_at", "progress",
)


def _provider_exited_before_output(status: Mapping[str, Any], state: str) -> bool:
    """Whether a terminal failure's provider process wrote nothing and never beat.

    NF-2026-02356 (F0). Only process-owned facts decide it, never model prose:
    the state is a terminal failure, the launcher's provider stdout record
    (``metadata.stdout_path``, the file process_launcher reads the provider's
    output from) is absent or 0 bytes, and no heartbeat or progress fact was
    recorded. An unknown stdout location is not evidence of silence, so a
    status that names no ``stdout_path`` is never a start failure here.
    """
    if state not in _EXITED_BEFORE_OUTPUT_STATES:
        return False
    metadata = status.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    raw_path = str(metadata.get("stdout_path") or status.get("stdout_path") or "")
    if not raw_path:
        return False
    if any(
        source.get(key) not in (None, "", 0, False, [], {})
        for source in (status, metadata)
        for key in _PROGRESS_FACT_KEYS
    ):
        return False
    try:
        return Path(raw_path).stat().st_size == 0
    except FileNotFoundError:
        return True
    except OSError:
        # An unreadable record is unknown, and unknown is never a start failure.
        return False


def _reviewer_start_failure(status: Any, dispatch: Mapping[str, Any]) -> bool:
    """Whether a terminal launch receipt or status is a START failure.

    Only the process vocabulary decides it: a ``launch_failed`` state (no model
    can produce one -- it never ran), a refusal with ``ok: False`` and no
    state at all, or a terminal failure whose provider process exited before
    writing any output or recording any heartbeat. The typed dispatch must
    leave the cause unestablished or name the route itself; any typed hold is
    a cause a second route cannot fix.
    """
    if not isinstance(status, Mapping):
        return False
    card = status.get("task_card")
    card = card if isinstance(card, Mapping) else {}
    state = str(status.get("state") or "").strip().lower()
    reason = mechanical_reviewer_failure_reason(status)
    never_ran = (
        reason.startswith("launch_failed:")
        or (status.get("ok") is False and not state)
        or _provider_exited_before_output(status, state)
    )
    return (
        never_ran
        and dispatch.get("action") in _START_FAILURE_ACTIONS
        and dispatch.get("adapter_credential") is not True
        and not reviewer_route_account_limited(reason)
        and not _reviewer_route_retry_barred(state, card)
        and str(status.get("recovery_state") or "")
        != reviewer_launch_refusal.RETAINED_RECOVERY_STATE
    )


def _mark_start_failure(
    attempt: Mapping[str, Any], status: Any, retirement: str,
    dispatch: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Stamp a SUCCESSOR that never started so the chain plans the next route."""
    if int(attempt["attempt_index"]) < 2 or not _reviewer_start_failure(
        status, dispatch,
    ):
        return retirement, dispatch
    return retirement + _START_FAILED_MARKER, {
        **dispatch,
        "relaunch_distinct_route": True,
        "route_hold": False,
        "start_failure": True,
    }


def _bare_start_refusal_reason(attempt: Mapping[str, Any], result: Any) -> str:
    """The route failure of a successor's bare ``ok: False`` launch refusal, or ``""``."""
    if (
        int(attempt["attempt_index"]) < 2
        or not isinstance(result, Mapping)
        or result.get("ok") is not False
        or str(result.get("state") or "")
        or str(result.get("recovery_state") or "")
        == reviewer_launch_refusal.RETAINED_RECOVERY_STATE
    ):
        return ""
    return _BARE_START_REFUSAL


def _successor_launch_raised_again(attempt: Mapping[str, Any]) -> bool:
    """Whether a successor already recorded one raised launch and bound no request."""
    return (
        int(attempt["attempt_index"]) >= 2
        and not str(attempt.get("reviewer_request_id") or "")
        and str(attempt.get("failure_reason") or "").startswith(
            reviewer_launch_refusal.LAUNCH_EXCEPTION_PREFIX + ":"
        )
    )


def _route_attempt_exclusions(
    attempts: Iterable[Mapping[str, Any]],
    *,
    could_not_inspect_adapter_wide: bool = True,
) -> tuple[frozenset[tuple[str, str, str]], frozenset[str]]:
    """The exact routes, and the whole adapters, a lens's retired attempts exclude.

    ONE derivation, shared by the planner and by the could-not-inspect successor
    check that has to agree with it before a retirement commits (both reach it
    through ``ReviewOrchestrator._select_successor_route``).

    ``could_not_inspect_adapter_wide=False`` is the NF-2026-01096 fallback: a
    HUB-MEASURED could-not-inspect retirement (``_OVERLAY_UNREACHABLE_RETIREMENT``)
    then indicts only its exact route, while a report-side could-not-inspect and
    every other adapter-wide reason still exclude their whole adapter.
    """
    retired = [row for row in attempts if row["state"] == "retired"]
    excluded = frozenset(
        (str(row["runner"]), str(row["adapter_id"]), str(row["model"]))
        for row in retired
    )
    # NF-2026-01409: a retired attempt whose OWN reason names a vscode_lm
    # turn-protocol code indicts the ADAPTER, not just the one model ranked, so
    # the next attempt excludes every route on that adapter. So do a rate, quota
    # or session limit (the whole provider account), a reviewer that could not
    # inspect the candidate (NF-2026-01620), an adapter that could not even
    # start in this sandbox (NF-2026-02086), and a credential scoped to that
    # adapter (NF-2026-02107).
    excluded_adapters = frozenset(
        str(row["adapter_id"])
        for row in retired
        if terminal_failure_classification.reviewer_route_behaviour_code(
            row["failure_reason"]
        )
        or reviewer_route_account_limited(row["failure_reason"])
        or (
            reviewer_route_could_not_inspect(row["failure_reason"])
            and (
                could_not_inspect_adapter_wide
                or not reviewer_route_overlay_unreachable(row["failure_reason"])
            )
        )
        or reviewer_launch_refusal.launch_class_retirement(row["failure_reason"])
        or reviewer_route_adapter_credential(row["failure_reason"])
    )
    return excluded, excluded_adapters


def _recent_auth_failed_adapters(manager: Any) -> frozenset[str]:
    """Adapters the first reviewer selection skips (NF-2026-00974, NF-2026-01171).

    Reuses the launcher's own ledger scan (``recent_provider_auth_failed_lanes``):
    an adapter whose provider recently failed authentication
    (``LANE_AUTH_FAILURE_WINDOW_SECONDS``), or one that has only ever failed on
    this host (``LANE_DEAD_MIN_FAILURES`` failures, no success, newest failure
    inside ``LANE_DEAD_WINDOW_SECONDS``). The first reviewer selection and the
    fallback hop share ONE predicate. An unreadable ledger excludes nothing:
    today's selection then runs unchanged. The excluded adapter surfaces as the
    ranker's ``excluded_adapter`` skip.
    """
    from . import process_launcher_quality_reviewer as _qr

    try:
        adapters, _runners = _qr.recent_provider_auth_failed_lanes(manager)
    except Exception:  # noqa: BLE001 -- ledger/manager unreadable: select as before
        return frozenset()
    return frozenset(adapters)


def reviewer_recovery_dispatch(
    status: Any, *, attempts_made: int = 0, hold_count: int = 0,
) -> dict[str, Any]:
    """The ONE mechanical next step for a terminal reviewer attempt.

    ``relaunch_distinct_route`` is true only for a route failure the PROVIDER
    asserted or a credential scoped to this one adapter, and only within the
    single bounded retry
    ``terminal_failure_classification.MAX_DISTINCT_ROUTE_RETRIES`` allows.

    ``route_hold`` is the stronger statement: no further reviewer attempt on
    this lens can help at all. Capacity is the one action that is neither --
    it spends nothing now and may take a distinct eligible route on a later
    pass. The telemetry counts the provider launch each decision avoided.
    """
    disposition = reviewer_terminal_disposition(status)
    if terminal_failure_classification.reviewer_route_timeout(
        disposition
    ) and not terminal_failure_classification.distinct_route_retry_allowed(
        disposition=disposition, attempts_made=attempts_made,
    ):
        # NF-2026-01206: the ONE timeout fallback is spent. A further timeout on
        # this lens ends exactly as a reviewer timeout always did.
        disposition = reviewer_terminal_disposition(status, timeout_route_retry=False)
    action = terminal_failure_classification.disposition_action(disposition)
    adapter_credential = (
        terminal_failure_classification.adapter_scoped_credential_failure(disposition)
    )
    relaunch = terminal_failure_classification.distinct_route_retry_allowed(
        disposition=disposition, attempts_made=attempts_made,
    ) or terminal_failure_classification.adapter_credential_retry_allowed(
        disposition=disposition, attempts_made=attempts_made,
    )
    return {
        "schema_id": REVIEWER_RECOVERY_SCHEMA,
        "action": action,
        "relaunch_distinct_route": relaunch,
        "route_hold": action in ROUTE_HOLD_ACTIONS and not (adapter_credential and relaunch),
        "adapter_credential": adapter_credential,
        "disposition": dict(disposition),
        "telemetry": terminal_failure_classification.disposition_telemetry(
            disposition,
            hold_count=hold_count,
            attempt_count=attempts_made,
            avoided_provider_launches=0 if relaunch else 1,
        ),
    }


# --- same-route relaunch (NF-2026-02359) --------------------------------
#
# During a provider account/session switch every auto reviewer on the switched
# adapter died terminal_failure while the WORKERS on it recovered through
# transient_retry. The reviewer path only ever bought a DISTINCT route, and with
# the indicted adapter excluded there was none left, so the lens waited forever.
#
# The classification is the canonical one the worker path is placed by: the
# typed disposition's ``failure_class`` (``transient``) and the adapter-scoped
# credential predicate (a login that a reset clears). The budget is the existing
# one -- the very predicates that authorise the distinct-route retry -- so a
# same-route successor is one more attempt inside ``_MAX_ROUTE_ATTEMPTS``, never
# past it. A distinct route is still preferred: the same route is the fallback
# the planner takes only when no other is selectable. Anything else -- a defect,
# an unknown cause, a capacity or account hold -- keeps today's behaviour.
_SAME_ROUTE_RETRY_MARKER = ":same_route_retry"


def reviewer_same_route_retry_allowed(disposition: Any, *, attempts_made: int) -> bool:
    """Whether a reviewer that ran and died may be relaunched on its own route."""
    if terminal_failure_classification.adapter_scoped_credential_failure(disposition):
        return terminal_failure_classification.adapter_credential_retry_allowed(
            disposition=disposition, attempts_made=attempts_made,
        )
    return (
        isinstance(disposition, Mapping)
        and disposition.get("failure_class")
        == terminal_failure_classification.FAILURE_CLASS_TRANSIENT
        and terminal_failure_classification.distinct_route_retry_allowed(
            disposition=disposition, attempts_made=attempts_made,
        )
    )


def reviewer_route_same_route_retry(failure_reason: Any) -> bool:
    """Whether a retired attempt's reason permits a successor on its own route."""
    tokens = [token.strip() for token in str(failure_reason or "").split(":")]
    return (
        _SAME_ROUTE_RETRY_MARKER.lstrip(":") in tokens
        and not route_attempt_hold(failure_reason)
    )


def _allow_same_route_successor(
    attempt: Mapping[str, Any], retirement: str, dispatch: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Stamp a reviewer that RAN and died on a transient/credential-reset signature.

    The stamp travels on the durable retirement, so the planner -- on this pass
    or any later one -- may fall back to the same route. It also lifts the hold
    ``_credential_failover`` places when no other adapter exists: that hold is
    exactly the stranding this card removes.
    """
    if not reviewer_same_route_retry_allowed(
        dispatch.get("disposition"), attempts_made=int(attempt["attempt_index"]),
    ):
        return retirement, dispatch
    return retirement + _SAME_ROUTE_RETRY_MARKER, {
        **dispatch,
        "relaunch_distinct_route": True,
        "relaunch_same_route": True,
        "route_hold": False,
    }


def _same_route_successor(attempts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The retired last attempt's own route, when its reason permits reusing it."""
    if not attempts:
        return None
    last = attempts[-1]
    if str(last["state"]) != "retired" or not reviewer_route_same_route_retry(
        last["failure_reason"]
    ):
        return None
    return {
        "runner": str(last["runner"]),
        "adapter_id": str(last["adapter_id"]),
        "model": str(last["model"]),
    }


# --- reviewer lost with its server (NF-2026-03003) ------------------------
#
# An MCP server restart kills a running required reviewer with it. Its route
# attempt still reads ``launched`` and its status still reads running, so lens
# settlement saw a reviewer and the target sat at ``required_reviewer_missing``
# for ever. A reviewer whose death is PROVEN by process identity, with no sealed
# report, is retired with this reason and gets the lens's one relaunch; the
# same-route stamp is honest because a restart is not a route fault. A second
# proven loss on the lens is its named blocker instead of another relaunch.
_REVIEWER_PROCESS_LOST = "reviewer_process_lost"
_REVIEWER_PROCESS_LOST_AGAIN = "reviewer_process_lost_after_relaunch"


def _reviewer_process_lost(failure_reason: Any) -> bool:
    """Whether a retired attempt was retired because its reviewer was lost."""
    head = str(failure_reason or "").split(":", 1)[0].strip()
    return head == _REVIEWER_PROCESS_LOST


# --- provider-timeout fallback (NF-2026-01206) ---------------------------
#
# A required-lens reviewer that timed out (an Opus stall, measured on a hosted
# project) used to sit on a manager hold until someone launched another model
# by hand. Its ONE distinct-route retry is now automatic, and the durable
# retirement carries this marker so the planner -- on this pass or a later one,
# in this process or a restarted one -- knows the successor is a timeout
# fallback: another MODEL, never a route the ranker set aside for the risk or
# quality floor, recorded as ``route_fallback.reason == "provider_timeout"``.
_TIMEOUT_FALLBACK_MARKER = ":provider_timeout_fallback"
REVIEWER_TIMEOUT_FALLBACK_REASON = "provider_timeout"


def _mark_timeout_fallback(retirement: str, dispatch: Mapping[str, Any]) -> str:
    """Stamp a retirement whose dispatch spends the one timeout fallback."""
    if dispatch.get("relaunch_distinct_route") is True and (
        terminal_failure_classification.reviewer_route_timeout(dispatch.get("disposition"))
    ):
        return retirement + _TIMEOUT_FALLBACK_MARKER
    return retirement


def _timeout_failed_route(
    attempts: list[dict[str, Any]],
) -> tuple[str, str, str] | None:
    """The timed-out route a successor is still owed a fallback for, or ``None``.

    The last attempt that actually STARTED decides: a fallback that never
    started (NF-2026-02356 start failure) spends no slot, so the successor
    planned after it is still the timeout fallback and keeps its constraints.
    """
    started = [
        row for row in attempts
        if str(row["state"]) == "retired"
        and not _attempt_never_started(row["failure_reason"])
    ]
    if not attempts or str(attempts[-1]["state"]) != "retired" or not started:
        return None
    last = started[-1]
    tokens = {token.strip() for token in str(last["failure_reason"] or "").split(":")}
    if _TIMEOUT_FALLBACK_MARKER.lstrip(":") not in tokens:
        return None
    return (str(last["runner"]), str(last["adapter_id"]), str(last["model"]))


def _timeout_excluded_models(failed: tuple[str, str, str] | None) -> frozenset[str]:
    """The failed route's model, as recorded and as the launcher resolves it."""
    if failed is None:
        return frozenset()
    return frozenset({failed[2], _canonical_route_model(*failed)} - {""})


def _route_model_excluded(route: Mapping[str, Any], models: frozenset[str]) -> bool:
    """Whether ``route`` serves one of ``models`` (either spelling)."""
    if not models:
        return False
    model = str(route.get("model") or "")
    return model in models or _canonical_route_model(
        str(route.get("runner") or ""), str(route.get("adapter_id") or ""), model,
    ) in models


def _with_timeout_fallback(
    route: dict[str, Any], failed: tuple[str, str, str] | None,
) -> dict[str, Any]:
    """Record why a timeout successor was chosen, keeping any selection fallback."""
    if failed is None:
        return route
    fallback: dict[str, Any] = {
        "reason": REVIEWER_TIMEOUT_FALLBACK_REASON,
        "failed_route": dict(zip(("runner", "adapter_id", "model"), failed)),
    }
    prior = route.get("route_fallback")
    if isinstance(prior, Mapping):
        fallback["selection_fallback"] = dict(prior)
    return {**route, "route_fallback": fallback}


# --- mechanical short-circuit -------------------------------------------
#
# Measured on this repository's canonical ledger: of 2,470 reject_review
# events, 92.3% were mechanically decidable (69.3% red tests/regression,
# 8.4% unwired/required output unchanged, 7.9% receipt conformance, 5.1%
# workspace/infra, 1.5% lint ratchet, 0.1% scope) and only 3.0% needed a
# model to judge semantic correctness. Every one of those still consumed a
# quality-reviewer launch to discover, at an average 453,650 input tokens
# per reviewer usage record.
#
# The verdict that decides this is ALREADY computed and already on the card:
# task_store._mark_terminal_review_transaction writes
# card["deterministic_verification"] (task_store.py:2155) and the same object
# into card["terminal_review"]["deterministic_verification"] (task_store.py:2120)
# from task_fsm.deterministic_verification (task_fsm.py:394). Nothing in the
# review queue read it. This is the read.
#
# Every rule below is one-directional. A positive, explicit, in-epoch
# mechanical failure short-circuits; ABSOLUTELY EVERYTHING ELSE -- absent,
# malformed, stale, nothing_measured, unreadable, or merely asserted without
# a measured count -- falls through to the normal reviewer launch. Skipping a
# review because evidence was missing would convert "we did not measure" into
# "it passed", the exact inversion this project's fail-closed doctrine
# forbids, and a defect let through unreviewed costs far more than the tokens
# this saves.
# The one mechanical count a reviewable validation_failed candidate is known
# for: its failing declared validation (NF-2026-02539). Every other positive
# count still returns the candidate mechanically.
VALIDATION_FAILURE_COUNT_FIELD = "failed_validation_count"
MECHANICAL_FAILURE_COUNT_FIELDS = (
    VALIDATION_FAILURE_COUNT_FIELD,
    "missing_required_output_count",
)


def _positive_count(verdict: Mapping[str, Any], key: str) -> int:
    """Return a trustworthy non-negative count, or 0 when it is not one.

    A bool is not a count (``True`` is not "one failure"), and neither is a
    string, a float or a negative. Anything unreadable contributes nothing,
    so it can only ever make the short-circuit LESS likely to fire.
    """
    value = verdict.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def mechanical_failure_reason(card: Any, claim_epoch: str) -> str:
    """Name the positive mechanical failure on this card, or "" to review it.

    Pure and total: never raises, never mutates, and returns "" for every
    input that is not an explicit, measured, in-epoch mechanical failure.
    ``claim_epoch`` is the chain's bound epoch; a verdict recorded against a
    different claim is STALE evidence about a previous attempt and must never
    decide this one.
    """
    counts = mechanical_failure_counts(card, claim_epoch)
    if not any(counts.values()):
        return ""
    detail = ",".join(f"{key}={counts[key]}" for key in MECHANICAL_FAILURE_COUNT_FIELDS)
    return "mechanically_failing_candidate:" + detail


def mechanical_failure_counts(card: Any, claim_epoch: str) -> dict[str, int]:
    """The measured in-epoch count for each ``MECHANICAL_FAILURE_COUNT_FIELDS``.

    The one reading ``mechanical_failure_reason`` renders; every field is 0
    for anything that is not an explicit, measured, in-epoch failure.
    """
    none = {key: 0 for key in MECHANICAL_FAILURE_COUNT_FIELDS}
    if not isinstance(card, Mapping):
        return none
    # Same precedence core.py:3939-3941 uses when it gates mark-done on this
    # verdict: the terminal_review copy is the one bound to the outcome, and
    # the hoisted top-level copy is the fallback.
    terminal = card.get("terminal_review")
    verdict = terminal.get("deterministic_verification") if isinstance(terminal, Mapping) else None
    if not isinstance(verdict, Mapping):
        verdict = card.get("deterministic_verification")
    if not isinstance(verdict, Mapping):
        return none
    # `is True` / `is False`, never truthiness: a missing key, None, 0 or ""
    # must read as "no verdict", not as a verdict that failed.
    if verdict.get("applicable") is not True or verdict.get("pass") is not False:
        return none
    if str(verdict.get("claim_epoch") or "") != str(claim_epoch or ""):
        return none
    evidence = verdict.get("evidence_verdict")
    if not isinstance(evidence, Mapping):
        return none
    # "Nothing measured" is not "nothing wrong" -- task_fsm.evidence_verdict
    # exists precisely to keep those apart. An unmeasured candidate is the
    # one that most needs a reviewer, so it always gets one.
    if evidence.get("nothing_measured") is not False:
        return none
    # The decisive requirement: a POSITIVE measured count. `pass: False` alone
    # is an assertion; a non-zero failed/missing count is a measurement. Only
    # a measurement may spend a card's review.
    return {key: _positive_count(evidence, key) for key in MECHANICAL_FAILURE_COUNT_FIELDS}


def register_finalized_candidate(
    manager: Manager,
    *,
    db_path: str | Path,
    metadata: Mapping[str, Any],
    artifact_receipt: Mapping[str, Any],
    changed_path_hashes: Mapping[str, Any],
    quality_gate: Mapping[str, Any] | None = None,
) -> review_lifecycle.ReviewChain:
    """Bind the automatic chain to the exact sealed candidate transition.

    ``quality_gate`` is forwarded so a chain seeded through this entry point
    plans the tier's lens set rather than silently falling back to every lens.
    """
    registration = candidate_registration(
        metadata=metadata,
        artifact_receipt=artifact_receipt,
        changed_path_hashes=changed_path_hashes,
        quality_gate=quality_gate,
    )
    return register_candidate(manager, db_path=db_path, registration=registration)


def seed_review_automation(
    manager: Manager,
    *,
    metadata: Mapping[str, Any],
    artifact_receipt: Mapping[str, Any],
    changed_path_hashes: Mapping[str, Any],
    quality_gate: Mapping[str, Any] | None = None,
    call: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Seed the automatic lens chain at finalize; the event's ``review_automation``.

    The one registration step both finalize branches share -- ``review_ready``
    and, since NF-2026-02539, a reviewable ``validation_failed`` candidate.
    ``seeded`` carries the chain identity; any failure is ``pending`` with the
    exact registration preimage, which ``retry_pending_registrations`` replays
    and ``target_identity_from_registration`` reads. ``call`` lets the
    finalizer time the registration under its own phase clock.
    """
    registration: dict[str, Any] = {}
    try:
        registration = candidate_registration(
            metadata=metadata, artifact_receipt=artifact_receipt,
            changed_path_hashes=changed_path_hashes, quality_gate=quality_gate,
        )
        review_db = canonical_review_db(manager)
        if review_db is None:
            raise RuntimeError("review_lifecycle_store_not_ready")
        if call is None:
            chain = register_candidate(manager, db_path=review_db, registration=registration)
        else:
            chain = call(
                "review_registration", register_candidate,
                manager, db_path=review_db, registration=registration,
            )
    except Exception as exc:  # noqa: BLE001 -- durable pending receipt, retried later
        return dict(
            state="pending", registration=registration,
            error=f"{type(exc).__name__}:{exc}"[:300],
        )
    return dict(
        state="seeded", registration=registration,
        chain_identity_sha256=chain.chain_identity_sha256,
    )


def candidate_digest(changed_path_hashes: Mapping[str, Any]) -> str:
    """Return the exact candidate digest the chain identity is bound to."""
    candidate_json = json.dumps(
        dict(changed_path_hashes), sort_keys=True, separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(candidate_json.encode("utf-8")).hexdigest()


def canonical_digest(value: Any) -> str:
    """Digest one JSON-compatible review artifact deterministically."""

    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def workspace_identity(workspace_metadata: Any) -> str:
    """Return a stable identity for the retained candidate workspace.

    ``WorkerWorkspace.as_metadata`` is the only durable description of the
    workspace a candidate was sealed in, and it is the same object at
    registration and at launch, so a digest over its identifying triple is
    reproducible without storing the whole metadata blob. An unreadable or
    incomplete metadata mapping returns ``""`` -- an absent identity, never a
    fabricated one.
    """
    if not isinstance(workspace_metadata, Mapping):
        return ""
    request_id = str(workspace_metadata.get("request_id") or "")
    path = str(workspace_metadata.get("path") or "")
    if not request_id or not path:
        return ""
    preimage = json.dumps(
        {
            "schema_id": "aiworkhub.review_candidate_workspace_identity.v1",
            "request_id": request_id,
            "path": path,
            "base_oid": str(workspace_metadata.get("base_oid") or ""),
        },
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    )
    return hashlib.sha256(preimage.encode("utf-8")).hexdigest()


def candidate_registration(
    *,
    metadata: Mapping[str, Any],
    artifact_receipt: Mapping[str, Any],
    changed_path_hashes: Mapping[str, Any],
    quality_gate: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the bounded durable preimage needed to retry chain creation.

    ``quality_gate`` carries the finalizer's ``review_risk_profile``
    observation, so the lens plan is decided from the tier the candidate
    actually earned rather than from a static three-lens list. It is optional
    and additive: a registration without it plans every lens, exactly as
    before.
    """
    registration: dict[str, Any] = {
        "target_task_id": str(metadata["task_id"]),
        "target_request_id": str(metadata["request_id"]),
        "claim_epoch": str(metadata["claim_epoch"]),
        "packet_sha256": str(artifact_receipt.get("manifest_sha256") or ""),
        "candidate_sha256": candidate_digest(changed_path_hashes),
    }
    profile = (
        quality_gate.get("review_risk_profile")
        if isinstance(quality_gate, Mapping)
        else None
    )
    if isinstance(profile, Mapping) and not str(profile.get("error") or ""):
        lenses = [
            str(lens)
            for lens in (profile.get("required_reviewer_lenses") or ())
            if str(lens) in LENSES
        ]
        registration["effective_tier"] = str(profile.get("effective_tier") or "")
        registration["required_reviewer_lenses"] = lenses
    return registration


TARGET_IDENTITY_FIELDS = (
    "target_task_id", "target_request_id", "claim_epoch",
    "packet_sha256", "candidate_sha256",
)

# The contract half of a replay key. Identical candidate BYTES reviewed against
# a different CONTRACT is a different review: the same diff can pass an
# objective and fail the one that replaced it, and the acceptance criteria, the
# required outputs, the declared validation and the forbidden set are exactly
# what a lens is asked to judge the bytes against. These are the same fields
# ``quality_reviewer.build_review_packet`` seals into ``packet.contract``.
CONTRACT_IDENTITY_FIELDS = (
    "objective", "acceptance", "required_outputs", "validation", "forbidden",
)
CONTRACT_IDENTITY_SCHEMA = "aiworkhub.review_contract_identity.v1"


def contract_identity_digest(card: Any) -> str:
    """Digest the contract a lens is asked to judge a candidate against.

    Returns ``""`` for an unreadable card. Empty is UNKNOWN, and unknown never
    matches anything, so a card that cannot be read simply launches a fresh
    reviewer -- the same outcome as before any of this existed.
    """
    if not isinstance(card, Mapping):
        return ""
    preimage = {"schema_id": CONTRACT_IDENTITY_SCHEMA}
    for field in CONTRACT_IDENTITY_FIELDS:
        value = card.get(field)
        if isinstance(value, str):
            preimage[field] = value
        elif isinstance(value, (list, tuple)):
            preimage[field] = [str(item) for item in value]
        elif value is None:
            preimage[field] = None
        else:
            # An unexpected shape is not silently normalized into a match.
            return ""
    encoded = json.dumps(
        preimage, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# NF-2026-02293: the two task-store records that link a replay or rework
# episode to the attempt it re-presents. Both are written only by the task
# store onto the card it owns; nothing a caller supplies is ever read as one.
REWORK_PREDECESSOR_SCHEMA = "aiworkhub.rework_predecessor.v1"
VALIDATION_REPLAY_LINEAGE_SCHEMA = "aiworkhub.validation_only_replay_lineage.v1"
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def predecessor_link_request_id(card: Any) -> str:
    """The request the task store's predecessor link NAMES -- a lookup key only.

    Callers use it to find the predecessor's reviewer evidence. It decides
    nothing: whether that evidence carries is :func:`identical_bytes_predecessor`
    alone, which re-reads the same link and cross-checks it against the sealed
    receipt binding.
    """
    link = card.get("rework_predecessor") if isinstance(card, Mapping) else None
    return str(link.get("request_id") or "") if isinstance(link, Mapping) else ""


def sealed_reviewer_binding(receipt: Any, packet: Any) -> dict[str, Any]:
    """The target one reviewer receipt is SEALED to, or ``{}``.

    ``receipt`` is a reviewer receipt the supervisor verified and stored
    (``quality_reviewer.verify_reviewer_receipt`` copies its ``target`` from
    the packet it checked); ``packet`` is the exact packet that receipt is
    bound to. Neither is worker-authored. Every one of these has to hold:

    * the receipt names a non-empty target request and task, and a
      bool-safe ``claim_epoch`` >= 1;
    * the packet's own ``packet_sha256`` is the receipt's;
    * the packet's target names the same request, task and epoch;
    * the packet's ``candidate.changed_paths`` rows give the candidate digest
      (:func:`candidate_digest` over ``{path: sha256}``).

    Anything missing or disagreeing is ``{}``, which never carries.
    """
    if not isinstance(receipt, Mapping) or not isinstance(packet, Mapping):
        return {}
    target = receipt.get("target")
    packet_target = packet.get("target")
    candidate = packet.get("candidate")
    if not (
        isinstance(target, Mapping)
        and isinstance(packet_target, Mapping)
        and isinstance(candidate, Mapping)
    ):
        return {}
    digest = str(receipt.get("packet_sha256") or "")
    epoch = target.get("claim_epoch")
    request = str(target.get("request_id") or "")
    task = str(target.get("task_id") or "")
    if (
        _SHA256_HEX.fullmatch(digest) is None
        or str(packet.get("packet_sha256") or "") != digest
        or not request
        or not task
        or type(epoch) is not int
        or epoch < 1
        or str(packet_target.get("request_id") or "") != request
        or str(packet_target.get("task_id") or "") != task
        or packet_target.get("claim_epoch") != epoch
    ):
        return {}
    rows = candidate.get("changed_paths")
    if not isinstance(rows, list) or not rows:
        return {}
    hashes: dict[str, Any] = {}
    for row in rows:
        path = row.get("path") if isinstance(row, Mapping) else None
        if not isinstance(path, str) or not path or path in hashes:
            return {}
        hashes[path] = row.get("sha256")
    return {
        "request_id": request,
        "task_id": task,
        "claim_epoch": epoch,
        "candidate_sha256": candidate_digest(hashes),
    }


def identical_bytes_predecessor(
    card: Any, request_id: str, sealed_binding: Any
) -> dict[str, str]:
    """The authenticated predecessor whose reviewed bytes ``request_id`` re-presents.

    ONE definition (NF-2026-02293), read by the accept fold, the accept
    reviewer loop and recovery's lens coverage, so "the predecessor's verified
    reviewer receipts still count" means the same thing in all three places.

    It mirrors the hash-keyed replay rule of
    ``quality_evidence.fold_quality_verdict`` (``replay_binding``): BOTH the
    candidate digest and the contract identity must match, and both must be
    known. Here they are compared between this request's own sealed terminal
    evidence, the predecessor link the task store recorded on ``card``, and
    -- because a card dict alone is never sufficient -- the ``sealed_binding``
    of one predecessor reviewer receipt (:func:`sealed_reviewer_binding`):

    * ``card["rework_predecessor"]`` (``aiworkhub.rework_predecessor.v1``) of
      the SAME task names a different, non-empty predecessor request and a
      bool-safe ``claim_epoch``;
    * when the card carries a ``validation_only_replay_lineage`` it is the
      v1 schema, of this task, and names that same predecessor request,
      ``predecessor_claim_epoch`` and hashes;
    * this request's ``changed_path_hashes`` equal the predecessor's exactly,
      and so their ``candidate_digest`` values are equal;
    * the predecessor's recorded ``contract_identity_sha256`` (on the link or
      the lineage; when both carry one they must agree) equals
      :func:`contract_identity_digest` of this card;
    * the sealed receipt binding names that predecessor request, this task,
      the link's claim epoch and that same candidate digest.

    Returns ``{}`` on anything else -- a byte difference, another task, an
    absent or malformed link, an unknown contract, a receipt sealed to other
    bytes, another request or another epoch. Empty is never a carry, so every
    caller keeps its pre-existing refusal. Whether the receipt itself verifies
    is NOT decided here: each caller still verifies it exactly as it verifies
    this request's own.
    """
    if not isinstance(card, Mapping) or not request_id:
        return {}
    task_id = str(card.get("task_id") or "")
    predecessor = card.get("rework_predecessor")
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    identity = (
        evidence.get("request_identity") if isinstance(evidence, Mapping) else None
    )
    if not (
        task_id
        and isinstance(predecessor, Mapping)
        and isinstance(evidence, Mapping)
        and isinstance(identity, Mapping)
        and isinstance(sealed_binding, Mapping)
    ):
        return {}
    predecessor_request_id = str(predecessor.get("request_id") or "")
    predecessor_epoch = predecessor.get("claim_epoch")
    if (
        predecessor.get("schema_id") != REWORK_PREDECESSOR_SCHEMA
        or not predecessor_request_id
        or predecessor_request_id == request_id
        or str(predecessor.get("task_id") or "") != task_id
        or type(predecessor_epoch) is not int
        or predecessor_epoch < 1
        or str(identity.get("request_id") or "") != request_id
        or str(identity.get("task_id") or "") != task_id
    ):
        return {}
    predecessor_hashes = predecessor.get("changed_path_hashes")
    current_hashes = evidence.get("changed_path_hashes")
    if (
        not isinstance(predecessor_hashes, Mapping)
        or not predecessor_hashes
        or not isinstance(current_hashes, Mapping)
        or dict(current_hashes) != dict(predecessor_hashes)
    ):
        return {}
    recorded_contracts = {str(predecessor.get("contract_identity_sha256") or "")}
    lineage = card.get("validation_only_replay_lineage")
    if lineage is not None:
        lineage_hashes = (
            lineage.get("changed_path_hashes") if isinstance(lineage, Mapping) else None
        )
        lineage_epoch = (
            lineage.get("predecessor_claim_epoch")
            if isinstance(lineage, Mapping)
            else None
        )
        if (
            not isinstance(lineage, Mapping)
            or lineage.get("schema_id") != VALIDATION_REPLAY_LINEAGE_SCHEMA
            or str(lineage.get("task_id") or "") != task_id
            or str(lineage.get("predecessor_request_id") or "") != predecessor_request_id
            or type(lineage_epoch) is not int
            or lineage_epoch != predecessor_epoch
            or not isinstance(lineage_hashes, Mapping)
            or dict(lineage_hashes) != dict(predecessor_hashes)
        ):
            return {}
        recorded_contracts.add(str(lineage.get("contract_identity_sha256") or ""))
    recorded_contracts.discard("")
    current_contract = contract_identity_digest(card)
    current_candidate = candidate_digest(current_hashes)
    sealed_epoch = sealed_binding.get("claim_epoch")
    if (
        len(recorded_contracts) != 1
        or not current_contract
        or next(iter(recorded_contracts)) != current_contract
        or _SHA256_HEX.fullmatch(current_contract) is None
        or current_candidate != candidate_digest(predecessor_hashes)
        or str(sealed_binding.get("request_id") or "") != predecessor_request_id
        or str(sealed_binding.get("task_id") or "") != task_id
        or type(sealed_epoch) is not int
        or sealed_epoch != predecessor_epoch
        or str(sealed_binding.get("candidate_sha256") or "") != current_candidate
    ):
        return {}
    return {
        "request_id": predecessor_request_id,
        "task_id": task_id,
        "claim_epoch": str(predecessor_epoch),
        "candidate_sha256": current_candidate,
        "contract_identity_sha256": current_contract,
    }


def replay_predates_recovery(
    card: Any, replay: Any, *, carried_reviewer_request_id: str = "",
) -> bool:
    """Whether a hash-keyed replay names a report from before the card's recovery.

    NF-2026-02945: ``recover_blocked_rework`` starts a new episode, and the
    request launched after it is reviewed afresh. ``allowed_writes`` is not
    part of the review contract (:data:`CONTRACT_IDENTITY_FIELDS`), so a
    relaunch that re-presents the predecessor's bytes still matches the
    pre-recovery chain's replay key -- and that replay names a reviewer bound
    to the OLD request, which the accept fold never counts for the new one.
    The lens was left ``required_reviewer_missing`` with no reviewer launched.

    True when the card records a ``recovery_epoch`` and the replay's source
    claim epoch is older than it (or unreadable: unknown never stands in for a
    reviewer), unless the accept fold itself carries that same reviewer
    (``carried_reviewer_request_id``, from :func:`identical_bytes_predecessor`
    via ``carried_reviewer_evidence``). A never-recovered card is untouched.
    """
    if not isinstance(card, Mapping) or not isinstance(replay, Mapping):
        return False
    recovery_epoch = card.get("recovery_epoch")
    if type(recovery_epoch) is not int or recovery_epoch < 1:
        return False
    try:
        source_epoch = int(str(replay.get("source_claim_epoch") or ""))
    except ValueError:
        source_epoch = -1
    if source_epoch >= recovery_epoch:
        return False
    reviewer = str(replay.get("reviewer_request_id") or "")
    return not (reviewer and reviewer == str(carried_reviewer_request_id or ""))


def target_identity_from_card(card: Any) -> dict[str, str]:
    """Read the candidate identity from where the finalizer actually writes it.

    ``_finalize_isolated_request`` seals every one of these on
    ``terminal_review.evidence``: ``request_identity`` (request/task/epoch),
    ``attempt_artifact_manifest.manifest_sha256`` (the packet digest) and
    ``changed_path_hashes`` (whose canonical digest IS ``candidate_sha256``).
    Nothing writes them as top-level card keys, which is why the readiness
    check that read them there refused 522 of 581 failed launch actions with
    ``target_request_identity_invalid`` -- measured over this repository's
    627 chains, 0 target cards carry a top-level ``request_id``.

    Returns ``{}`` unless every field resolves; a partially readable candidate
    is not an identity and must never be treated as one.
    """
    identity = _target_identity_values(card)
    if identity is None or not all(identity[field] for field in TARGET_IDENTITY_FIELDS):
        return {}
    return identity


def disposition_candidate_sha256(card: Any, task_id: str, request_id: str) -> str:
    """The candidate digest a finding disposition binds to, or ``""``.

    One reader for the dispose tool (which stores it) and the accept fold
    (which binds against it), so both surfaces agree (NF-2026-02490). Only the
    request identity and the candidate digest are required -- not the sealed
    packet digest -- so a validation_failed candidate whose evidence carries no
    ``attempt_artifact_manifest`` still binds. Terminal evidence naming another
    task or request binds nothing.
    """
    identity = _target_identity_values(card)
    if identity is None:
        return ""
    candidate = identity["candidate_sha256"]
    if (
        not candidate
        or identity["target_task_id"] != str(task_id)
        or identity["target_request_id"] != str(request_id)
    ):
        return ""
    return candidate


def target_identity_unresolved(card: Any) -> list[str]:
    """Name why :func:`target_identity_from_card` yields no identity.

    ``["terminal_evidence"]`` when ``terminal_review``, its ``evidence`` or
    its ``request_identity`` is not a mapping; otherwise the sorted names of
    the ``TARGET_IDENTITY_FIELDS`` that did not resolve; ``[]`` when the
    identity resolves. Names only -- never a value (NF-2026-01180).
    """
    identity = _target_identity_values(card)
    if identity is None:
        return ["terminal_evidence"]
    return sorted(field for field in TARGET_IDENTITY_FIELDS if not identity[field])


def _target_identity_values(card: Any) -> dict[str, str] | None:
    """The one derivation shared by the two public readers above.

    ``None`` when the terminal evidence is not readable at all; otherwise
    every field, unresolved ones as ``""``.
    """
    if not isinstance(card, Mapping):
        return None
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    if not isinstance(evidence, Mapping):
        return None
    request_identity = evidence.get("request_identity")
    if not isinstance(request_identity, Mapping):
        return None
    manifest = evidence.get("attempt_artifact_manifest")
    changed_path_hashes = evidence.get("changed_path_hashes")
    epoch = request_identity.get("claim_epoch")
    if epoch is None:
        epoch = card.get("claim_epoch")
    return {
        "target_task_id": str(request_identity.get("task_id") or ""),
        "target_request_id": str(request_identity.get("request_id") or ""),
        "claim_epoch": str(epoch if epoch is not None else ""),
        "packet_sha256": str(
            manifest.get("manifest_sha256") if isinstance(manifest, Mapping) else ""
        ),
        "candidate_sha256": (
            candidate_digest(changed_path_hashes)
            if isinstance(changed_path_hashes, Mapping)
            else ""
        ),
    }


def target_identity_from_registration(event: Any) -> dict[str, str]:
    """Read the identity out of the registration payload the finalizer stored.

    ``process_launcher`` records the exact ``candidate_registration`` preimage
    on the terminal event as ``review_automation.registration``, both when the
    chain seeds and when it stays pending for retry. It is the same five
    fields, written by the same transition, so it is used here to CORROBORATE
    the card read -- and, for a card whose terminal evidence has since been
    replaced, as the only remaining statement of what this chain was bound to.
    """
    if not isinstance(event, Mapping):
        return {}
    automation = event.get("review_automation")
    if not isinstance(automation, Mapping):
        return {}
    registration = automation.get("registration")
    if not isinstance(registration, Mapping):
        return {}
    identity = {field: str(registration.get(field) or "") for field in TARGET_IDENTITY_FIELDS}
    if not all(identity[field] for field in TARGET_IDENTITY_FIELDS):
        return {}
    return identity


def _legacy_card_identity(card: Any) -> dict[str, str]:
    """Top-level card keys. Never produced in production; kept for exact fixtures."""
    if not isinstance(card, Mapping):
        return {}
    identity = {
        "target_task_id": str(card.get("task_id") or ""),
        "target_request_id": str(card.get("request_id") or ""),
        "claim_epoch": str(card.get("claim_epoch") or ""),
        "packet_sha256": str(card.get("packet_sha256") or ""),
        "candidate_sha256": str(card.get("candidate_sha256") or ""),
    }
    if not all(identity[field] for field in TARGET_IDENTITY_FIELDS):
        return {}
    return identity


def resolve_target_identity(status: Any) -> dict[str, Any]:
    """Resolve one candidate identity, its provenance, and any disagreement.

    Precedence is authority order, not convenience order: the canonical card's
    sealed terminal evidence first, the durable registration payload second,
    the legacy top-level keys last. When the first two both resolve and
    disagree, that is reported as a conflict and the caller fails closed --
    two durable statements about which bytes are under review must never be
    silently reconciled by picking one.
    """
    card = status.get("task_card") if isinstance(status, Mapping) else None
    latest_event = status.get("latest_event") if isinstance(status, Mapping) else None
    from_card = target_identity_from_card(card)
    from_registration = target_identity_from_registration(latest_event)
    conflict = ""
    if from_card and from_registration and from_card != from_registration:
        differing = sorted(
            field for field in TARGET_IDENTITY_FIELDS
            if from_card[field] != from_registration[field]
        )
        # A newer claim episode legitimately replaces the sealed evidence while
        # the registration still names the older one; that is supersession, not
        # tampering, and the card (the newer statement) wins.
        if differing == ["claim_epoch"] or "target_request_id" in differing:
            conflict = ""
        else:
            conflict = ",".join(differing)
    legacy = {} if (from_card or from_registration) else _legacy_card_identity(card)
    identity = from_card or from_registration or legacy
    source = (
        "terminal_review_evidence" if from_card
        else "review_automation_registration" if from_registration
        else "card_top_level" if legacy
        else "unavailable"
    )
    workspace = ""
    if isinstance(card, Mapping):
        terminal = card.get("terminal_review")
        evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
        if isinstance(evidence, Mapping):
            workspace = workspace_identity(evidence.get("workspace"))
        if not workspace:
            workspace = str(card.get("workspace_identity") or "")
    return {
        "identity": identity,
        "identity_source": source,
        "workspace_identity": workspace,
        "conflict": conflict,
    }


def register_candidate(
    manager: Manager,
    *,
    db_path: str | Path,
    registration: Mapping[str, Any],
) -> review_lifecycle.ReviewChain:
    """Create or replay one exact chain from a durable registration preimage."""
    return ReviewOrchestrator(manager, db_path=db_path).ensure_chain(
        target_task_id=str(registration["target_task_id"]),
        target_request_id=str(registration["target_request_id"]),
        claim_epoch=str(registration["claim_epoch"]),
        packet_sha256=str(registration["packet_sha256"]),
        candidate_sha256=str(registration["candidate_sha256"]),
        required_reviewer_lenses=registration.get("required_reviewer_lenses"),
        effective_tier=str(registration.get("effective_tier") or ""),
    )


# --- tier-planned lenses -------------------------------------------------
#
# ``review_lifecycle.PLAN`` is a fixed 12-action shape and every stored row is
# authenticated against it (``_verify_action_row`` refuses a chain whose action
# count or per-index descriptor differs), so the lens set cannot be varied by
# shortening the plan without invalidating every chain already on disk.
#
# The plan therefore stays 12 actions and the TIER decides which of them do
# work. A lens the effective profile does not require is completed as an
# explicit ``obsolete`` receipt -- the mechanism already used for an action
# whose target left review -- so the chain still walks its authenticated shape
# while spending no reviewer. Measured on accepted targets: 194 of 893 launches
# (21.7%) were of a lens the accepted tier never required, at ~889K input
# tokens each.
#
# Fail-open on the plan, fail-closed at accept: an unknown or unreadable tier
# binds the full lens set (what happened before this existed), and a tier
# planned too narrowly is caught by ``required_reviewer_missing`` in the accept
# fold, which refuses to accept. Under-planning costs a relaunch; it can never
# buy an acceptance.
# --- hash-keyed replay ---------------------------------------------------
#
# Side table, deliberately outside the immutable lifecycle rows: the plan is a
# DECISION about what to do, not a receipt of what was done. The receipt of the
# replay lands where every other receipt lands -- in the completed launch
# action, carrying ``replayed_from_chain`` and both packet digests.
REPLAY_PLAN_TABLE = (
    "CREATE TABLE IF NOT EXISTS review_orchestrator_replay_plan ("
    "chain_id INTEGER NOT NULL, lens TEXT NOT NULL, plan_json TEXT NOT NULL, "
    "PRIMARY KEY (chain_id, lens))"
)

LENS_PLAN_TABLE = (
    "CREATE TABLE IF NOT EXISTS review_orchestrator_lens_plan ("
    "chain_id INTEGER PRIMARY KEY, lenses TEXT NOT NULL, "
    "effective_tier TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '')"
)

ROUTE_ATTEMPT_TABLE = (
    "CREATE TABLE IF NOT EXISTS review_orchestrator_route_attempts ("
    "chain_id INTEGER NOT NULL, lens TEXT NOT NULL, attempt_index INTEGER NOT NULL, "
    "reviewer_task_id TEXT NOT NULL, reviewer_request_id TEXT NOT NULL DEFAULT '', "
    "runner TEXT NOT NULL, adapter_id TEXT NOT NULL, model TEXT NOT NULL, "
    "state TEXT NOT NULL, failure_reason TEXT NOT NULL DEFAULT '', "
    "PRIMARY KEY (chain_id, lens, attempt_index), "
    "UNIQUE (chain_id, lens, reviewer_task_id))"
)

# NF-2026-01856: the ranker exclusion a fallback-selected attempt launched under.
ROUTE_FALLBACK_TABLE = (
    "CREATE TABLE IF NOT EXISTS review_orchestrator_route_fallbacks ("
    "chain_id INTEGER NOT NULL, lens TEXT NOT NULL, attempt_index INTEGER NOT NULL, "
    "fallback_json TEXT NOT NULL, "
    "PRIMARY KEY (chain_id, lens, attempt_index))"
)

# NF-2026-01202: a cheapest-tier attempt launched although the candidate called
# for more, with why, keyed by its reviewer task.
ROUTE_DOWNGRADE_TABLE = (
    "CREATE TABLE IF NOT EXISTS review_orchestrator_route_downgrades ("
    "chain_id INTEGER NOT NULL, lens TEXT NOT NULL, attempt_index INTEGER NOT NULL, "
    "reviewer_task_id TEXT NOT NULL, downgrade_json TEXT NOT NULL, "
    "PRIMARY KEY (chain_id, lens, attempt_index))"
)

# NF-2026-02107: what each required lens's absence was last reported as, so one
# reason reaches the target once and not on every pass. Three reserved rows share
# the table: ``lens=''`` settles a chain nothing further is owed to, chain 0 holds
# the page cursor, and a settlement fault is named beside the lenses it touched.
LENS_BLOCKER_TABLE = (
    "CREATE TABLE IF NOT EXISTS review_orchestrator_lens_blockers ("
    "chain_id INTEGER NOT NULL, lens TEXT NOT NULL, reason TEXT NOT NULL, "
    "recorded_at TEXT NOT NULL, PRIMARY KEY (chain_id, lens))"
)
_LENS_NOT_OWED = ""
_LENS_SETTLEMENT_CURSOR = "_cursor"
_LENS_SETTLEMENT_FAULT = "_fault"
# The same 60 seconds a deferred launch tells its reader to wait before looking.
_LENS_SETTLE_WINDOW_SECONDS = 60
_LENS_SETTLE_CHAIN_LIMIT = 8
_LENS_REASON_LIMIT = 300
_LENS_DRIVING_ACTION_STATES = frozenset({"pending", "reserved"})
_LENS_BLOCKED = "blocked"
_LENS_RELAUNCH = "relaunch"
_LENS_WAITING_PREFIX = "waiting_on_lens:"
_LENS_FAULT_UNREPORTED = "unreported:"
_TERMINAL_ROUTE_BINDING_INVALID = "reviewer_terminal_route_binding_invalid"


@dataclass
class _LensRelaunchBudget:
    """What one drain's settlement may still launch, and what those launches did."""

    remaining: int
    completed: int = 0
    failed: int = 0


MANAGER_HOLD_DECISION_SCHEMA = "aiworkhub.review_manager_hold_decision.v1"
MANAGER_HOLD_DECISION_TABLE = (
    "CREATE TABLE IF NOT EXISTS review_orchestrator_manager_hold_decisions ("
    "decision_id TEXT PRIMARY KEY, chain_id INTEGER NOT NULL, "
    "target_task_id TEXT NOT NULL, target_request_id TEXT NOT NULL, "
    "claim_epoch TEXT NOT NULL, candidate_sha256 TEXT NOT NULL, "
    "lens TEXT NOT NULL, attempt_index INTEGER NOT NULL, "
    "reviewer_task_id TEXT NOT NULL, reviewer_request_id TEXT NOT NULL DEFAULT '', "
    "prior_hold TEXT NOT NULL, prior_failure_reason TEXT NOT NULL, "
    "decision TEXT NOT NULL, actor TEXT NOT NULL, decided_at TEXT NOT NULL, "
    "applied_at TEXT NOT NULL DEFAULT '', receipt_json TEXT NOT NULL, "
    "receipt_sha256 TEXT NOT NULL, "
    "UNIQUE (chain_id,lens,attempt_index))"
)

# NF-2026-01170: one CURRENT manager disposition per (request, reviewer
# request, finding), bound to the candidate digest and the verified reviewer
# receipt digest so a disposition can never travel to other bytes or another
# report. NF-2026-01682: a manager may re-dispose it (confirmed <-> dismissed)
# with a non-empty reason; the row is then updated in place to the new receipt,
# which names ``prior_disposition`` and ``supersedes_receipt_sha256``, and the
# superseded row is first copied verbatim into the append-only history table
# below in the same transaction. Readers of the current table therefore always
# see exactly one row, the latest, per finding.
FINDING_DISPOSITION_SCHEMA = "aiworkhub.review_finding_disposition.v1"
FINDING_DISPOSITION_TABLE = (
    "CREATE TABLE IF NOT EXISTS review_orchestrator_finding_dispositions ("
    "receipt_sha256 TEXT PRIMARY KEY, target_task_id TEXT NOT NULL, "
    "target_request_id TEXT NOT NULL, reviewer_request_id TEXT NOT NULL, "
    "finding_id TEXT NOT NULL, disposition TEXT NOT NULL, "
    "candidate_sha256 TEXT NOT NULL, reviewer_receipt_sha256 TEXT NOT NULL, "
    "actor TEXT NOT NULL, decided_at TEXT NOT NULL, receipt_json TEXT NOT NULL, "
    "UNIQUE (target_request_id,reviewer_request_id,finding_id))"
)
_FINDING_DISPOSITION_COLUMNS = (
    "receipt_sha256,target_task_id,target_request_id,reviewer_request_id,"
    "finding_id,disposition,candidate_sha256,reviewer_receipt_sha256,"
    "actor,decided_at,receipt_json"
)
# Every receipt a re-disposition superseded, copied verbatim with the receipt
# that superseded it. Append-only: the triggers refuse any UPDATE or DELETE.
FINDING_DISPOSITION_HISTORY_TABLE = (
    "CREATE TABLE IF NOT EXISTS review_orchestrator_finding_disposition_history ("
    "history_id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "receipt_sha256 TEXT NOT NULL, target_task_id TEXT NOT NULL, "
    "target_request_id TEXT NOT NULL, reviewer_request_id TEXT NOT NULL, "
    "finding_id TEXT NOT NULL, disposition TEXT NOT NULL, "
    "candidate_sha256 TEXT NOT NULL, reviewer_receipt_sha256 TEXT NOT NULL, "
    "actor TEXT NOT NULL, decided_at TEXT NOT NULL, receipt_json TEXT NOT NULL, "
    "superseded_by_receipt_sha256 TEXT NOT NULL)"
)
FINDING_DISPOSITION_HISTORY_GUARDS = tuple(
    "CREATE TRIGGER IF NOT EXISTS "
    f"review_orchestrator_finding_disposition_history_no_{verb.lower()} "
    f"BEFORE {verb} ON review_orchestrator_finding_disposition_history "
    "BEGIN SELECT RAISE(ABORT, 'finding disposition history is append-only'); END"
    for verb in ("UPDATE", "DELETE")
)
# A replay differs from its stored receipt only in when it was asked, and a
# stored re-disposition additionally names what it superseded.
_FINDING_DISPOSITION_REPLAY_KEYS_IGNORED = frozenset(
    {"decided_at", "prior_disposition", "supersedes_receipt_sha256"}
)
# ``debt`` is accepted only for a LOW defect while the canonical repository's
# ``low_confirmed_is_debt`` policy is on (NF-2026-02834).
FINDING_DISPOSITIONS = frozenset({"confirmed", "debt", "dismissed"})
# NF-2026-01828: dispositions only a SUCCESSFUL accept may record, for findings
# no manager decided. The manager tool never accepts them.
SYSTEM_FINDING_DISPOSITIONS = frozenset({"fixed_by_correction", "accepted_nonblocking"})
SYSTEM_ACCEPT_ACTOR = "system:accept"
# NF-2026-02821: the reason on a confirmation the accept records for an
# undisposed finding its validated manager_correction names.
CORRECTION_CONFIRMATION_REASON = "confirmed_by_manager_correction"
MAX_FINDING_DISPOSITION_TEXT = 4000
_CONTRACT_CITATION_RE = re.compile(
    r"(?<![\w./\\-])[\w./\\-]+\.\w+:\d+(?:-\d+)?(?!\w)"
    r"|(?:^|(?<=\s))(?:card|kb):[ \t]*\S[^\n]{0,198}",
    re.MULTILINE,
)


def _contract_citations(counter_evidence: str) -> list[str]:
    """Contract references (NF-2026-01838) a HIGH dismissal must cite, in order."""
    found: list[str] = []
    for match in _CONTRACT_CITATION_RE.finditer(counter_evidence):
        text = match.group(0).strip()
        if text not in found:
            found.append(text)
    return found[:20]


def _bound_findings(report: Mapping[str, Any], finding_id: str) -> list[Mapping[str, Any]]:
    """Rows of one reviewer report that ``finding_id`` names.

    A bare row id matches ``id``; the fold's full ``reviewer:<lens>:<id>`` form
    matches the report's lens and row id together.
    """
    lens = str(report.get("lens") or "")
    findings = report.get("findings")
    is_bare_finding_id = not str(finding_id).startswith("reviewer:")
    return [
        row
        for row in (findings if isinstance(findings, list) else [])
        if isinstance(row, Mapping)
        and (
            str(row.get("id") or "") == str(finding_id)
            if is_bare_finding_id
            else f"reviewer:{lens}:{str(row.get('id') or '')}" == str(finding_id)
        )
    ]


def _bound_finding_has_spec(reviewer_receipt: object, finding_id: str) -> bool:
    """Whether the finding ``finding_id`` names carries its own parseable spec."""
    report = (
        reviewer_receipt.get("report") if isinstance(reviewer_receipt, Mapping) else None
    )
    return isinstance(report, Mapping) and any(
        finding_reproduction.parse_reproduction_spec(str(row.get("reproduction") or ""))
        is not None
        for row in _bound_findings(report, finding_id)
    )

MANAGER_HOLD_DECISIONS = frozenset({
    "authorize_distinct_route_successor",
    "callback_reconcile",
    "retry_existing_attempt",
})
MANAGER_RESOLVABLE_ROUTE_HOLDS = frozenset({
    terminal_failure_classification.ACTION_MANAGER_JUDGMENT_UNKNOWN,
    terminal_failure_classification.ACTION_CALLBACK_RECONCILE,
    terminal_failure_classification.ACTION_CREDENTIAL_HOLD,
})


def _normalize_lenses(lenses: Any) -> tuple[str, ...]:
    if isinstance(lenses, str) or not isinstance(lenses, (list, tuple, set, frozenset)):
        return ()
    return tuple(lens for lens in LENSES if lens in {str(value) for value in lenses})


def bind_lens_plan(
    db_path: str | Path,
    *,
    chain_id: int,
    lenses: Any,
    effective_tier: str = "",
    source: str = "registration",
) -> tuple[str, ...]:
    """Bind the required lens set for one chain, once. Returns what is bound."""
    planned = _normalize_lenses(lenses)
    with closing(_side_table_connection(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(LENS_PLAN_TABLE)
        conn.execute(
            "INSERT OR IGNORE INTO review_orchestrator_lens_plan "
            "(chain_id, lenses, effective_tier, source) VALUES (?,?,?,?)",
            (int(chain_id), ",".join(planned), str(effective_tier), str(source)),
        )
        row = conn.execute(
            "SELECT lenses FROM review_orchestrator_lens_plan WHERE chain_id=?",
            (int(chain_id),),
        ).fetchone()
    return _normalize_lenses(str(row[0]).split(",")) if row is not None else planned


def required_lenses(db_path: str | Path, chain_id: int) -> tuple[str, ...]:
    """Return the lens set this chain must launch, or every lens when unplanned."""
    try:
        with closing(_side_table_connection(db_path, readonly=True)) as conn:
            row = conn.execute(
                "SELECT lenses FROM review_orchestrator_lens_plan WHERE chain_id=?",
                (int(chain_id),),
            ).fetchone()
    except sqlite3.Error:
        return LENSES
    if row is None:
        return LENSES
    return _normalize_lenses(str(row[0]).split(","))


def lens_plan_record(db_path: str | Path, chain_id: int) -> dict[str, Any]:
    """Read-only view of one chain's lens plan for a manager or a review packet."""
    try:
        with closing(_side_table_connection(db_path, readonly=True)) as conn:
            row = conn.execute(
                "SELECT lenses, effective_tier, source FROM "
                "review_orchestrator_lens_plan WHERE chain_id=?",
                (int(chain_id),),
            ).fetchone()
    except sqlite3.Error as exc:
        return {"planned": False, "error": f"{type(exc).__name__}"[:80],
                "lenses": list(LENSES), "effective_tier": "", "source": ""}
    if row is None:
        return {"planned": False, "lenses": list(LENSES), "effective_tier": "",
                "source": "unplanned_defaults_to_every_lens"}
    return {
        "planned": True,
        "lenses": list(_normalize_lenses(str(row[0]).split(","))),
        "effective_tier": str(row[1] or ""),
        "source": str(row[2] or ""),
    }


def add_required_lens(db_path: str | Path, *, chain_id: int, lens: str) -> tuple[str, ...]:
    """Manager override: add one lens beyond the tier. Never removes a lens.

    The tier decides the floor; a manager may always ask for more review than
    the floor requires. Nothing here can ask for less, because a lens removed
    after a chain was planned would silently lower an acceptance bar that
    ``accept_review`` is still going to enforce.
    """
    if lens not in LENSES:
        raise ValueError("unknown_review_lens:" + str(lens))
    with closing(_side_table_connection(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(LENS_PLAN_TABLE)
        row = conn.execute(
            "SELECT lenses FROM review_orchestrator_lens_plan WHERE chain_id=?",
            (int(chain_id),),
        ).fetchone()
        current = _normalize_lenses(str(row[0]).split(",")) if row is not None else LENSES
        merged = _normalize_lenses({*current, lens})
        conn.execute(
            "INSERT INTO review_orchestrator_lens_plan "
            "(chain_id, lenses, effective_tier, source) VALUES (?,?,?,'manager_override') "
            "ON CONFLICT(chain_id) DO UPDATE SET lenses=excluded.lenses, "
            "source='manager_override'",
            (int(chain_id), ",".join(merged), ""),
        )
    return merged


def retry_pending_registrations(
    manager: Manager,
    *,
    db_path: str | Path,
    events: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Replay each latest durable pending seed once per reconciliation pass."""
    retried = seeded = failed = 0
    failures: list[dict[str, str]] = []
    for event in events.values():
        automation = event.get("review_automation")
        if not isinstance(automation, dict) or automation.get("state") != "pending":
            continue
        registration = automation.get("registration")
        if not isinstance(registration, dict):
            continue
        retried += 1
        try:
            chain = register_candidate(manager, db_path=db_path, registration=registration)
        except Exception as exc:  # one durable failure receipt per bounded pass
            failed += 1
            error = f"{type(exc).__name__}:{exc}"[:300]
            failures.append({
                "request_id": str(event.get("request_id") or ""),
                "error": error,
            })
            manager._append_event({
                **dict(event),
                "review_automation": {
                    "state": "pending",
                    "registration": dict(registration),
                    "error": error,
                },
            })
        else:
            seeded += 1
            manager._append_event({
                **dict(event),
                "review_automation": {
                    "state": "seeded",
                    "registration": dict(registration),
                    "chain_identity_sha256": str(
                        getattr(chain, "chain_identity_sha256", "")
                    ),
                },
            })
    return {
        "automation_retried": retried,
        "automation_seeded": seeded,
        "automation_failed": failed,
        "automation_failures": failures,
    }


_RECOVERY_SCAN_LIMIT = 500
_RECOVERY_FAILURE_LIMIT = 16
_RECOVERY_REASON_LIMIT = 24


def _recovery_reason(reasons: dict[str, int], reason: str) -> None:
    key = str(reason or "unspecified")[:80]
    if len(reasons) >= _RECOVERY_REASON_LIMIT and key not in reasons:
        key = "reason_cap"
    reasons[key] = int(reasons.get(key) or 0) + 1


def _review_substatus(card: Mapping[str, Any]) -> str:
    terminal = card.get("terminal_review")
    return str(
        card.get("terminal_substatus")
        or (terminal.get("substatus") if isinstance(terminal, Mapping) else "")
        or ""
    ).strip()


def _sealed_hashes(card: Any) -> Mapping[str, Any] | None:
    if not isinstance(card, Mapping):
        return None
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    hashes = evidence.get("changed_path_hashes") if isinstance(evidence, Mapping) else None
    if not isinstance(hashes, Mapping) or not hashes:
        return None
    return hashes


def target_candidate_digest(card: Any) -> str:
    """The target card's candidate digest over its sealed changed-path hashes.

    NF-2026-01102: the digest a reviewer reservation seals and sealed reuse is
    bound to. ``""`` when the card holds no sealed hashes, which never matches.
    """
    hashes = _sealed_hashes(card)
    return candidate_digest(hashes) if hashes is not None else ""


def _quality_gate(card: Any) -> Mapping[str, Any] | None:
    if not isinstance(card, Mapping):
        return None
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    gate = evidence.get("quality_gate") if isinstance(evidence, Mapping) else None
    return gate if isinstance(gate, Mapping) else None


def _card_request_id(card: Mapping[str, Any]) -> str:
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    identity = evidence.get("request_identity") if isinstance(evidence, Mapping) else None
    if isinstance(identity, Mapping):
        return str(identity.get("request_id") or "")
    return ""


def _declared_required_output_paths(card: Mapping[str, Any]) -> frozenset[str] | None:
    """The card's declared required-output paths; ``None`` when unreadable."""
    declared = card.get("required_outputs")
    if declared is None:
        return frozenset()
    if not isinstance(declared, (list, tuple)):
        return None
    paths: set[str] = set()
    for item in declared:
        path = item.get("path") if isinstance(item, Mapping) else item
        if not isinstance(path, str) or not path.strip():
            return None
        paths.add(path.strip())
    return frozenset(paths)


def validation_failed_review_refusal(card: Any, *, repo: str | Path | None = None) -> str:
    """Why ``card`` is NOT a reviewable validation_failed candidate, or ``""``.

    NF-2026-02539: the ONE definition every automatic-review gate reads --
    finalize registration, ``recover_review_ready_targets``, the orchestrator's
    readiness checks and the NF-2026-01845 reviewer-launch exemption. A
    candidate qualifies only when its validation failed while every OTHER gate
    is green and its bytes are sealed: the card sits in review at
    ``validation_failed``; its quality gate passed; its worker MCP gate is not
    failing; every declared required output has a validated record; it carries
    sealed ``changed_path_hashes`` AND a sealed ``rework_delta``;
    ``validation_auto_rework`` recorded a decision and it is not an automatic
    return (NF-2026-02869: or the automatic return already recorded a receipt
    that did not relaunch, read from ``repo``'s store -- ``core.repo_root()``
    when None); and it is not a blind / annotation card. Fail closed: every
    unreadable or absent value names a refusal. Qualifying never accepts
    anything -- the accept bar (required lenses + manager_correction) is
    unchanged.
    """
    if not isinstance(card, Mapping):
        return "card_unreadable"
    if (
        str(card.get("status") or "") != "review"
        or str(card.get("worker_status") or "") != "review"
        or str(card.get("terminal_substatus") or "") != "validation_failed"
    ):
        return "not_validation_failed_review"
    blind = reviewer_blind_card_reason(card)
    if blind:
        return blind
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    if not isinstance(evidence, Mapping):
        return "terminal_evidence_unreadable"
    gate = evidence.get("quality_gate")
    if not isinstance(gate, Mapping) or gate.get("passed") is not True:
        return "quality_gate_not_passed"
    mcp_gate = evidence.get("worker_mcp_gate")
    # ``gated`` must be a bool the gate itself wrote: an absent or non-bool
    # value is unknown, never "not gated". A gated card must be satisfied.
    gated = mcp_gate.get("gated") if isinstance(mcp_gate, Mapping) else None
    if not isinstance(gated, bool) or (gated and mcp_gate.get("satisfied") is not True):
        return "worker_mcp_gate_not_passed"
    declared = _declared_required_output_paths(card)
    if declared is None:
        return "required_outputs_unreadable"
    records = evidence.get("required_outputs")
    if not isinstance(records, (list, tuple)):
        return "required_outputs_unreadable"
    # A record covers a declaration only when it shows the output PRESENT:
    # ``validate_required_outputs`` appends a record only after reading the
    # file, so a satisfied record carries its ``sha256`` and its byte count
    # (0 is legal under allow_empty). A record that merely names a path is not
    # evidence of anything. It names the declared ``pattern`` it satisfied (a
    # glob may resolve to any filename) and the concrete ``path``; either
    # covers the declaration.
    recorded = {
        str(rec.get(key) or "").strip()
        for rec in records if _required_output_record_present(rec)
        for key in ("pattern", "path")
    }
    if not declared <= recorded:
        return "required_outputs_missing"
    if _sealed_hashes(card) is None:
        return "candidate_hashes_unsealed"
    delta = evidence.get("rework_delta")
    if not isinstance(delta, Mapping) or delta.get("sealed") is not True:
        return "rework_delta_unsealed"
    from . import validation_auto_rework  # local: keeps the import graph acyclic

    plan = evidence.get("validation_auto_rework")
    decision = str(plan.get("decision") or "") if isinstance(plan, Mapping) else ""
    if not decision:
        return "validation_auto_rework_unreadable"
    if decision == validation_auto_rework.DECISION_AUTO_RETURN:
        # NF-2026-02869: the plan alone is not the outcome. Once this
        # request's auto-return recorded a receipt that did not relaunch
        # (reject_failed, environment_blocked, failed, ...), the card is the
        # manager's like any manager hold; with no receipt yet, or an
        # unreadable store, it stays scheduled.
        request_id = str(evidence.get("request_id") or terminal.get("request_id") or "")
        executed = validation_auto_rework.executed_auto_return_state(
            repo, str(card.get("task_id") or ""), request_id
        )
        if not validation_auto_rework.auto_return_handed_to_manager(executed):
            return "validation_auto_rework_scheduled"
        return ""
    # Allowlist, never a denylist: only a decision that leaves the call to the
    # manager qualifies, or (NF-2026-02718) a proven load flake, whose sealed
    # candidate is sound; any other (future or forged) decision is refused.
    if decision not in (
        validation_auto_rework.DECISION_MANAGER,
        validation_auto_rework.DECISION_LOAD_FLAKE_REPLAY,
    ):
        return "validation_auto_rework_unrecognised:" + decision[:80]
    return ""


def _required_output_record_present(record: Any) -> bool:
    """True when ``record`` is a satisfied ``validate_required_outputs`` record."""
    if not isinstance(record, Mapping):
        return False
    sha256 = record.get("sha256")
    size = record.get("bytes")
    return (
        isinstance(sha256, str) and bool(sha256.strip())
        and isinstance(size, int) and not isinstance(size, bool) and size >= 0
    )


def reviewable_validation_failed(card: Any, *, repo: str | Path | None = None) -> bool:
    """Whether ``card`` is a reviewable validation_failed candidate (NF-2026-02539)."""
    return _refusal_for(card, repo) == ""


def _refusal_for(card: Any, repo: str | Path | None) -> str:
    """``validation_failed_review_refusal``, forwarding ``repo`` only when bound."""
    if repo is None:
        return validation_failed_review_refusal(card)
    return validation_failed_review_refusal(card, repo=repo)


def validation_failed_review_fields(card: Any, *, repo: str | Path | None = None) -> dict[str, Any]:
    """NF-2026-02802: the manager-visible verdict of the ONE predicate above.

    ``{}`` unless ``card`` sits at ``terminal_substatus`` ``validation_failed``
    (any other card has no such question). Otherwise ``reviewable_validation_failed``
    (bool) and ``validation_failed_review_refusal`` (the named reason, ``""``
    when reviewable) -- both read from :func:`validation_failed_review_refusal`,
    never recomputed, so the status/packet reply cannot disagree with the
    gates that launch the required lenses. NF-2026-02869: a planned
    auto-return that already recorded a receipt adds
    ``validation_auto_rework_state`` (e.g. ``reject_failed``), the executed
    outcome the refusal read.
    """
    if not isinstance(card, Mapping):
        return {}
    if str(card.get("terminal_substatus") or "") != "validation_failed":
        return {}
    refusal = _refusal_for(card, repo)
    fields: dict[str, Any] = {
        "reviewable_validation_failed": refusal == "",
        "validation_failed_review_refusal": refusal,
    }
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    plan = evidence.get("validation_auto_rework") if isinstance(evidence, Mapping) else None
    from . import validation_auto_rework  # local: keeps the import graph acyclic

    if isinstance(plan, Mapping) and plan.get("decision") == validation_auto_rework.DECISION_AUTO_RETURN:
        request_id = str(evidence.get("request_id") or terminal.get("request_id") or "")
        executed = validation_auto_rework.executed_auto_return_state(
            repo, str(card.get("task_id") or ""), request_id
        )
        if executed:
            fields["validation_auto_rework_state"] = executed
    return fields


def _status_review_ready(status: Any) -> bool:
    if not isinstance(status, Mapping):
        return False
    card = status.get("task_card")
    state = str(status.get("state") or "")
    if state == "review_ready":
        return True
    # NF-2026-02539: a sealed validation_failed candidate whose other gates are
    # green is reviewable too; the card, never the process state, decides it.
    if reviewable_validation_failed(card):
        return True
    if state:
        return False
    return isinstance(card, Mapping) and _review_substatus(card) == "review_ready"


# --- usable reviewer coverage -------------------------------------------
#
# Coverage used to mean EXISTENCE: any reviewer task row keyed to the lens
# counted as covered, whatever had become of it. Measured on the queue this
# card was cut from: 5 review_ready targets scanned, 4 skipped as
# ``already_present``, 0 reviewers actually running. Each of those four
# children had stopped -- blocked, worker_failed, cancelled -- without ever
# filing a report, so the parents were reported as owing nothing and stayed
# review_ready forever. A task row is not a review.
#
# ``task_store.canonical_status`` cannot answer this either: it folds every
# state it does not name -- ``worker_failed``, ``launch_failed``,
# ``timed_out``, ``finalize_failed``, ``cancelled`` -- onto ``pending``, so a
# dead reviewer reads there as one still queued. The raw row states decide.
_REVIEWER_FAILED_STATES = frozenset({
    "worker_failed", "launch_failed", "finalize_failed", "cancelled",
    "canceled", "timed_out", "failed", "error",
})
_REVIEWER_STOPPED_STATES = frozenset({
    "archived", "finished", "completed", "stale_already_done", "done",
    "superseded",
})
# The four verdicts a planned lens can carry. Only ``covered`` satisfies it.
_COVERAGE_COVERED = "covered"
_COVERAGE_UNUSABLE = "unusable"
_COVERAGE_EXHAUSTED = "exhausted"
_COVERAGE_ABSENT = "absent"
# One first attempt plus the single distinct-route retry
# ``terminal_failure_classification`` may authorise. That is the WHOLE ceiling
# for one lens, and probing the successor's own canonical task id is what makes
# an unusable reviewer replaced exactly ONCE: the pass after a replacement
# observes the live successor instead of the dead first attempt, and ensures
# nothing further. When every slot inside the ceiling has died the lens is
# ``exhausted`` instead: ensuring it again buys no reviewer and would report
# that it had.
_MAX_ROUTE_ATTEMPTS = 1 + terminal_failure_classification.MAX_DISTINCT_ROUTE_RETRIES


def _reviewer_row_states(row: Mapping[str, Any]) -> frozenset[str]:
    """Every lifecycle state the raw reviewer row actually carries."""
    states = {
        str(row.get(key) or "").strip().lower()
        for key in ("status", "worker_status")
    }
    if str(row.get("archived_at") or "").strip():
        states.add("archived")
    return frozenset(state for state in states if state)


def _verified_lens_report(
    card: Any, identity: Mapping[str, Any], lens: str, reviewer_task_id: str,
) -> bool:
    """True only for a reviewer card carrying THIS claim's sealed lens report.

    This is the card-side half of ``ReviewOrchestrator._review_receipt`` at the
    same strength: the packet binding, the five-field target identity, the
    reviewer's own task binding, the lens, the read-only authority and the
    single-submission counters must all hold, so a report written against
    another request, another claim epoch or another lens is never coverage
    here. The provider-identity half of that check needs the reviewer's LIVE
    status and stays where it is, in the accept fold; recovery only asks
    whether a report exists that the fold could still accept, and answers no
    wherever it cannot tell.
    """
    if not isinstance(card, Mapping):
        return False
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    binding = evidence.get("quality_review") if isinstance(evidence, Mapping) else None
    receipt = evidence.get("quality_review_receipt") if isinstance(evidence, Mapping) else None
    if not isinstance(binding, Mapping) or not isinstance(receipt, Mapping):
        return False
    packet_sha256 = str(binding.get("packet_sha256") or "")
    request_id = str(identity.get("target_request_id") or "")
    task_id = str(identity.get("target_task_id") or "")
    claim_epoch = str(identity.get("claim_epoch") or "")
    if (
        not re.fullmatch(r"[0-9a-f]{64}", packet_sha256)
        or str(binding.get("lens") or "") != lens
        or str(binding.get("target_request_id") or "") != request_id
        or str(binding.get("target_task_id") or "") != task_id
        or str(binding.get("target_claim_epoch") or "") != claim_epoch
    ):
        return False
    target, reviewer, report, authority = (
        receipt.get("target"), receipt.get("reviewer"),
        receipt.get("report"), receipt.get("authority"),
    )
    if not all(
        isinstance(value, Mapping) for value in (target, reviewer, report, authority)
    ):
        return False
    findings = report.get("findings")
    return (
        str(receipt.get("packet_sha256") or "") == packet_sha256
        and str(target.get("request_id") or "") == request_id
        and str(target.get("task_id") or "") == task_id
        and str(target.get("claim_epoch") or "") == claim_epoch
        and str(reviewer.get("task_id") or "") == reviewer_task_id
        and str(report.get("lens") or "") == lens
        and report.get("read_only") is True
        and report.get("can_mutate_repo") is False
        and isinstance(findings, list)
        and all(isinstance(finding, Mapping) for finding in findings)
        and dict(authority) == {
            "process_identity_verified": True,
            "audit_verified": True,
            "terminal_state": "review_ready",
        }
        and re.fullmatch(r"[0-9a-f]{64}", str(receipt.get("submission_id") or "")) is not None
        and receipt.get("physical_submission_count") == 1
        and receipt.get("logical_submission_count") == 1
    )


# NF-2026-02277: the row states of a reviewer child the launcher reserved or
# queued but no worker ever took. Such a row is a plan, not a reviewer: alone it
# is coverage only inside the settle window, never past it.
_REVIEWER_UNSTARTED_STATES = frozenset({
    "pending", "unclaimed", "reserved", "queued", "planned",
})
_REVIEWER_ROW_TIMESTAMP_KEYS = ("updated_at", "claimed_at", "created_at")


def _row_age_seconds(row: Mapping[str, Any], now: datetime) -> float | None:
    """Seconds since the row's newest recorded timestamp, or ``None`` if unreadable."""
    newest: datetime | None = None
    for key in _REVIEWER_ROW_TIMESTAMP_KEYS:
        raw = str(row.get(key) or "").strip()
        if not raw:
            continue
        try:
            stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        if newest is None or stamp > newest:
            newest = stamp
    if newest is None:
        return None
    return (now - newest).total_seconds()


def _reviewer_child_live(
    row: Mapping[str, Any],
    status_of: Callable[[str], Any] | None,
    now: datetime | None,
) -> bool:
    """Whether a non-terminal reviewer child without a verified report is coverage.

    The process ledger is asked first, through the same ``status`` read and the
    same ``_REVIEWER_RUNNING_STATES`` the drain uses to call a reviewer running:
    a running process is live, a mechanically terminal one is not, whatever the
    card still says. A row a worker has taken (claimed, processing, ...) whose
    process cannot be read stays coverage, exactly as before -- ambiguous is
    waited on. Only a row that never left reserved/pending is judged by age: it
    counts inside ``_LENS_SETTLE_WINDOW_SECONDS`` and not after it, and an
    unreadable age is past it (fail closed: nothing proves it will start).
    """
    request_id = str(row.get("launch_request_id") or "").strip()
    if request_id and callable(status_of):
        try:
            status = status_of(request_id)
        except Exception:  # noqa: BLE001 -- unreadable is ambiguous, judged below
            status = None
        state = (
            str(status.get("state") or "").strip().lower()
            if isinstance(status, Mapping) else ""
        )
        if state in _REVIEWER_RUNNING_STATES:
            return True
        if state in _REVIEWER_MECHANICAL_TERMINAL_STATES:
            return False
    states = _reviewer_row_states(row)
    if states and not states <= _REVIEWER_UNSTARTED_STATES:
        return True
    if now is None:
        # No clock to judge the window by: the caller predates this rule.
        return True
    age = _row_age_seconds(row, now)
    return age is not None and age < _LENS_SETTLE_WINDOW_SECONDS


def _reviewer_lens_coverage(
    repo: Path, identity: Mapping[str, str], lenses: tuple[str, ...],
    *,
    status_of: Callable[[str], Any] | None = None,
    now: datetime | None = None,
    existing_of: Callable[[str], Any] | None = None,
    carried_of: Callable[[str], Any] | None = None,
) -> dict[str, str]:
    """Classify each planned lens as covered, unusable, exhausted or absent.

    Live launch/plan paths key reviewer children by the canonical chain
    identity, whose hashed preimage includes schema_id. Normalize the
    recovered five-field mapping through the same review_lifecycle primitive
    so the children observed here are exactly the ones this claim owns -- a
    stale request or a superseded claim epoch hashes to different task ids
    and can never be read as coverage for the current lens.

    NF-2026-02277: ``covered`` means a verified report or a LIVE reviewer
    (:func:`_reviewer_child_live`). A child reserved or pending with no live
    process past the settle window is ``unusable``, so recovery ensures it.
    """
    try:
        canonical = review_lifecycle._chain_identity(
            target_task_id=str(identity.get("target_task_id") or ""),
            target_request_id=str(identity.get("target_request_id") or ""),
            claim_epoch=str(identity.get("claim_epoch") or ""),
            packet_sha256=str(identity.get("packet_sha256") or ""),
            candidate_sha256=str(identity.get("candidate_sha256") or ""),
        )
    except review_lifecycle.ReviewLifecycleError:
        # An identity that cannot be keyed to canonical reviewer children
        # must not crash the scan: report nothing covered and let the
        # caller's sealed registration path fail closed with its bounded
        # ensure_failed reason.
        return {lens: _COVERAGE_ABSENT for lens in lenses}
    coverage = {lens: _COVERAGE_ABSENT for lens in lenses}
    for lens in lenses:
        for attempt in range(1, _MAX_ROUTE_ATTEMPTS + 1):
            task_id = ReviewOrchestrator._reviewer_task_id(
                canonical, lens, attempt_index=attempt
            )
            try:
                row = task_store.get_task(repo, task_id)
            except (task_store.TaskStoreError, OSError, TypeError, ValueError):
                continue
            if row is None:
                continue
            if _verified_lens_report(row, canonical, lens, task_id):
                # Stopped or still open, this child already filed the report
                # the lens exists to obtain. Replacing it would re-review
                # bytes that have been reviewed.
                coverage[lens] = _COVERAGE_COVERED
                break
            states = _reviewer_row_states(row)
            if (
                states & _REVIEWER_FAILED_STATES
                or states & _REVIEWER_STOPPED_STATES
                or any(state.startswith("blocked") for state in states)
                or not _reviewer_child_live(row, status_of, now)
            ):
                # It has stopped -- or never started and is past the window --
                # and it can never file the report this lens still owes. Keep
                # probing: a successor attempt bought by an earlier recovery
                # pass may already be live. The LAST slot inside the retry
                # ceiling dying is a different answer: there is no successor
                # left to buy, so ensuring this chain again would report an
                # ensure that bought nothing.
                coverage[lens] = (
                    _COVERAGE_EXHAUSTED
                    if attempt >= _MAX_ROUTE_ATTEMPTS
                    else _COVERAGE_UNUSABLE
                )
                continue
            # Still live on this claim. Its report is owed, not missing, and a
            # second child would duplicate the reviewer already running.
            coverage[lens] = _COVERAGE_COVERED
            break
    if callable(existing_of):
        # NF-2026-02388: a lens is covered by ANY live or verified reviewer for
        # this exact target request, claim epoch and lens -- a manager's manual
        # reviewer included -- not only by this chain's own hashed children.
        for lens in lenses:
            if coverage[lens] != _COVERAGE_COVERED and _lens_held_elsewhere(
                existing_of, lens
            ):
                coverage[lens] = _COVERAGE_COVERED
    if callable(carried_of):
        # NF-2026-02293: a byte-identical replay of the SAME task carries its
        # authenticated predecessor's VERIFIED lens report. Only a sealed one:
        # a predecessor reviewer still running, or one whose report did not
        # verify, is no receipt and carries nothing.
        for lens in lenses:
            if coverage[lens] != _COVERAGE_COVERED and _lens_held_elsewhere(
                carried_of, lens, sealed_only=True
            ):
                coverage[lens] = _COVERAGE_COVERED
    return coverage


def _lens_held_elsewhere(
    existing_of: Callable[[str], Any], lens: str, *, sealed_only: bool = False,
) -> bool:
    """Whether the shared reuse rule names a reviewer this lens already has.

    The answer is :func:`existing_lens_reviewer`'s, supplied by the manager
    from its own ledger. An unreadable lookup holds nothing, so the lens is
    ensured exactly as before and the launcher's reservation still decides.
    ``sealed_only`` admits only a verified report (``state == "sealed"``).
    """
    try:
        found = existing_of(lens)
    except Exception:  # noqa: BLE001 -- an unreadable lookup proves no reviewer
        return False
    return isinstance(found, Mapping) and bool(
        str(found.get("task_id") or "") and str(found.get("request_id") or "")
    ) and (not sealed_only or str(found.get("state") or "") == "sealed")


def _carried_lens_lookup(
    manager: Any, card: Any, task_id: str, request_id: str
) -> Callable[[str], Any] | None:
    """Per lens, the predecessor reviewer whose receipt this replay carries.

    NF-2026-02293: the rows are exactly the accept fold's
    ``carried_reviewer_evidence`` -- usable, receipted, and each admitted by
    :func:`identical_bytes_predecessor` against its own sealed binding -- so
    seeding skips a lens only when accept would count it. A row so admitted
    is reported ``sealed``. Unreadable evidence carries nothing (``None``),
    and the lens is ensured exactly as before.
    """
    from . import process_launcher_accept_review

    try:
        rows = process_launcher_accept_review.carried_reviewer_evidence(
            manager, card, task_id, request_id
        )
    except Exception:  # noqa: BLE001 -- unreadable evidence carries nothing
        return None
    by_lens: dict[str, dict[str, str]] = {}
    for row in rows:
        lens = str(row.get("lens") or "")
        if lens and lens not in by_lens:
            by_lens[lens] = {
                "task_id": str(row.get("task_id") or ""),
                "request_id": str(row.get("request_id") or ""),
                "state": "sealed",
                # NF-2026-01102: a carried receipt is never a new evaluation.
                "carried_from": str(row.get("task_id") or ""),
            }
    return by_lens.get if by_lens else None


def _manager_lens_lookup(
    manager: Any, identity: Mapping[str, Any],
) -> Callable[[str], Any] | None:
    """The manager's ``existing_lens_reviewer`` bound to one target claim, or None."""
    finder = getattr(manager, "existing_lens_reviewer", None)
    if not callable(finder):
        return None

    def _lookup(lens: str) -> Any:
        return finder(
            target_task_id=str(identity.get("target_task_id") or ""),
            target_request_id=str(identity.get("target_request_id") or ""),
            claim_epoch=str(identity.get("claim_epoch") or ""),
            lens=lens,
        )

    return _lookup


def _relaunch_auth_dead_fallbacks(
    manager: Any, identity: Mapping[str, Any], target_card: Any, lenses: Iterable[str],
) -> bool:
    """Whether any owed lens had its provider_auth-dead lane fallback relaunched.

    NF-2026-02855: the launcher owns the rule (one relaunch on the card's own
    adapter, only for an automatic ``-lanefb`` attempt); this only offers it each
    still-owed lens. Fail closed: any fault leaves the lens exactly as it was.
    """
    from . import process_launcher_quality_reviewer as _qr

    for lens in lenses:
        try:
            record = _qr.relaunch_auth_failed_fallback_for_lens(
                manager,
                target_card=target_card,
                target_task_id=str(identity.get("target_task_id") or ""),
                target_request_id=str(identity.get("target_request_id") or ""),
                target_claim_epoch=str(identity.get("claim_epoch") or ""),
                lens=lens,
            )
        except Exception:  # noqa: BLE001 -- the lens stays as it was
            continue
        if isinstance(record, Mapping) and record.get("outcome") == "auth_retry_launched":
            return True
    return False


# NF-2026-02277: the prefix every recovery skip reason carries on its target.
_RECOVERY_SKIP_PREFIX = "review_recovery_skipped:"


def _lens_blocked_event(
    identity: Mapping[str, Any], lens: str, reason: str, now: datetime, **binding: Any,
) -> dict[str, Any]:
    """The ONE ``review_orchestrator_lens_blocked`` event shape put on a target."""
    return {
        "event_type": "review_orchestrator_lens_blocked",
        "request_id": identity["target_request_id"],
        "task_id": identity["target_task_id"],
        "review_automation": {
            "state": "lens_blocked",
            "lens": lens,
            "reason": reason,
            **binding,
            "recorded_at": now.isoformat(),
        },
    }


# NF-2026-02277: the last recovery reason stamped per (ledger, target, lens).
# ponytail: per-process memory, so a restart re-stamps each skip once and the
# map is simply cleared past _RECOVERY_SKIP_MEMORY_CAP; read the ledger
# instead if a restart duplicate ever matters.
_RECOVERY_SKIP_STAMPED: dict[tuple[str, str, str], str] = {}
_RECOVERY_SKIP_MEMORY_CAP = 4096


def _stamp_recovery_skip(
    manager: Any, identity: Mapping[str, Any], lenses: Iterable[str], reason: str,
) -> None:
    """Name, on the target, why recovery left each still-owed lens unlaunched.

    The same event the drain's settlement records (NF-2026-02107), so a target
    that recovery skipped carries a concrete reason instead of a bare missing
    lens. A reason already stamped for that lens is not stamped again, so a
    reconciler pass repeating the same skip adds no event. Best effort: an
    event the ledger refuses never stops the scan.
    """
    append = getattr(manager, "_append_event", None)
    if not callable(append):
        return
    bounded = (_RECOVERY_SKIP_PREFIX + str(reason))[:_LENS_REASON_LIMIT]
    now = datetime.now(timezone.utc)
    # The ledger the event lands in scopes the memory; without one, never dedupe.
    ledger = str(
        getattr(manager, "process_log_path", None) or getattr(manager, "repo", None) or "",
    )
    for lens in lenses:
        key = (ledger, str(identity["target_request_id"]), str(lens))
        if ledger and _RECOVERY_SKIP_STAMPED.get(key) == bounded:
            continue
        try:
            append(_lens_blocked_event(
                identity, lens, bounded, now, source="review_recovery",
            ))
        except Exception:  # noqa: BLE001 -- never raise through the scan
            continue
        if not ledger:
            continue
        if len(_RECOVERY_SKIP_STAMPED) >= _RECOVERY_SKIP_MEMORY_CAP:
            _RECOVERY_SKIP_STAMPED.clear()
        _RECOVERY_SKIP_STAMPED[key] = bounded


# A reviewer in any of these states can never report for its lens, so it is
# never reused: the lens it was launched for still needs a reviewer. An
# archived reviewer was rejected by the manager, live or sealed, so its report
# must not be handed back as the lens's reviewer either.
_REVIEWER_REUSE_EXCLUDED_STATES = _REVIEWER_FAILED_STATES | frozenset({
    "superseded", "retired", "rejected", "archived",
})
# Ledger states of a finished reviewer whose sealed report may be reused. The
# chain auto-accepts a clean reviewer's own card, moving its ledger state from
# ``review_ready`` to ``accepted``; its verified report is still this claim's
# (NF-2026-01131). The card's report, not the state, is what is trusted.
_REVIEWER_SEALED_EVENT_STATES = frozenset({"review_ready", "accepted"})


def existing_lens_reviewer(
    repo: Path,
    *,
    target_task_id: str,
    target_request_id: str,
    claim_epoch: str,
    lens: str,
    attempts: Iterable[tuple[str, Mapping[str, Any], bool]],
    include_sealed: bool = True,
    candidate_sha256: str | None = None,
) -> dict[str, str] | None:
    """The reviewer already bound to exactly this target identity and lens.

    ONE answer to "is a reviewer for (target task, target request, claim
    epoch, lens) already bought?", shared by the automatic chain and by
    ``ProcessManager``'s reservation. The chain alone used to probe only its
    own hashed children, so a manager-launched reviewer on the same lens was
    invisible to it and a second paid reviewer duplicated a verdict sealed
    minutes earlier (NF-2026-01064).

    ``attempts`` are the process ledger's latest ``(request_id, event, live)``
    rows; the ledger belongs to ``ProcessManager``, which supplies them from
    the snapshot it is deciding on. A sealed reviewer is returned only when
    its card carries THIS claim's verified lens report written by that exact
    request; a live one only when its sealed attempt names this target, lens
    and claim epoch. An attempt with no recorded claim epoch never matches a
    stamped claim: it may belong to a superseded claim, so it fails closed.
    Failed, cancelled, superseded or retired reviewers, other claim epochs
    and other lenses return None, so they still launch normally.

    So does a sealed reviewer whose own report for this lens is blind
    (NF-2026-01158): it is not evidence about this lens, so it is not a
    reviewer this lens already has. Being the single reuse decision, this is
    also the single place that rule has to hold -- the launcher's reservation
    and :meth:`ReviewOrchestrator._adopt_existing_lens_reviewer` both read their
    answer from here -- and the predicate is
    :func:`quality_evidence.reviewer_card_lens_verdict_is_blind`, the one the
    accept fold judges the finished review with.

    NF-2026-01102: ``candidate_sha256`` names the target's candidate digest
    (its sealed changed-path hashes). When a caller names one -- even an empty
    one, meaning "unknown" -- a sealed reviewer is reused only under
    :func:`_sealed_candidate_matches`: byte-identical digests on both sides, or
    no digest on either side (a pre-digest reservation, decided by the claim
    epoch alone), so a replay presenting other bytes, or bytes only one side
    can prove, is reviewed afresh. ``None`` is the pre-digest identity-only key
    (target task, request, claim epoch, lens), kept for lookups that hand back
    no report.
    """
    identity = {
        "target_task_id": str(target_task_id or ""),
        "target_request_id": str(target_request_id or ""),
        "claim_epoch": str(claim_epoch or ""),
    }
    if not identity["target_task_id"] or not identity["target_request_id"] or not lens:
        return None
    running: dict[str, str] | None = None
    for request_id, event, live in attempts:
        if not isinstance(event, Mapping) or event.get("topic") != "quality_review":
            continue
        attempt = event.get("quality_review_attempt")
        if not isinstance(attempt, Mapping) or (
            str(attempt.get("target_task_id") or "") != identity["target_task_id"]
            or str(attempt.get("target_request_id") or "") != identity["target_request_id"]
            or str(attempt.get("lens") or "") != lens
        ):
            continue
        sealed_epoch = str(attempt.get("target_claim_epoch") or "")
        if identity["claim_epoch"] and sealed_epoch != identity["claim_epoch"]:
            continue
        task_id = str(event.get("task_id") or "")
        if not task_id or not request_id:
            continue
        try:
            card = task_store.get_task(repo, task_id)
        except Exception:  # noqa: BLE001 -- unreadable is ambiguous, never absent
            card = None
        states = _reviewer_row_states(card) if isinstance(card, Mapping) else frozenset()
        if states & _REVIEWER_REUSE_EXCLUDED_STATES or any(
            state.startswith("blocked") for state in states
        ):
            continue
        found = {
            "task_id": task_id,
            "request_id": str(request_id),
            "runner": str(event.get("runner") or ""),
            "adapter_id": str(event.get("adapter_id") or ""),
            "model": str(event.get("model") or ""),
        }
        if (
            include_sealed
            and identity["claim_epoch"]
            and str(event.get("state") or "") in _REVIEWER_SEALED_EVENT_STATES
            and _sealed_candidate_matches(attempt, candidate_sha256)
            and _verified_lens_report(card, identity, lens, task_id)
            and _sealed_reviewer_request_id(card) == str(request_id)
            # NF-2026-01158: a sealed report that says "I could not read the
            # packet" is not a verdict ON this lens, so it is disqualified from
            # the reuse POOL here rather than returned and annotated afterwards.
            # Returning it made every relaunch hand the caller back the same
            # blind reviewer with ``reused_existing_reviewer`` True, so the lens
            # could never be cleared and the chain's only remaining exit was a
            # rerun of a candidate whose bytes were never in question.
            #
            # The predicate is resolved off the ``quality_evidence`` module at
            # call time and is the SAME one the accept fold and ``accept_preview``
            # use, which is what keeps this single reuse decision -- the one the
            # launcher's reservation and the chain's adoption both read -- from
            # disagreeing with the gate that judges the result.
            #
            # NF-2026-02308: and a reviewer the HUB measured, from its own
            # authenticated MCP audit ledger, as never having read the
            # candidate is blind whatever its report says, so it is not reused.
            and not quality_evidence.reviewer_card_lens_verdict_is_blind(card, lens)
            and not reviewer_hub_inspection.overlay_unreachable(
                event, str(request_id)
            )
        ):
            return {**found, "state": "sealed"}
        if live and running is None:
            # An unreadable card on a live attempt is ambiguous, and ambiguous
            # is waited on: reading it as "absent" buys the duplicate.
            running = {**found, "state": "running"}
    return running


def _sealed_reviewer_request_id(card: Any) -> str:
    """The reviewer request id recorded in a card's sealed quality receipt."""
    terminal = card.get("terminal_review") if isinstance(card, Mapping) else None
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    receipt = evidence.get("quality_review_receipt") if isinstance(evidence, Mapping) else None
    reviewer = receipt.get("reviewer") if isinstance(receipt, Mapping) else None
    return str(reviewer.get("request_id") or "") if isinstance(reviewer, Mapping) else ""


def _sealed_candidate_matches(attempt: Any, candidate_sha256: str | None) -> bool:
    """Whether a reviewer attempt was sealed to exactly this candidate digest.

    NF-2026-01102: ``None`` asks for no digest binding (identity-only key).
    When either side names a digest, both must be present and byte-identical:
    a digest known on one side only never matches (fail closed). When NEITHER
    side has one -- a pre-digest reservation looked up for a target whose card
    seals no changed-path hashes -- the claim-epoch identity key is the only
    binding either party ever recorded, so it decides exactly as before
    (NF-2026-01158). An explicit manager launch never reaches this check: it
    excludes sealed reviewers outright (``include_sealed=False``).
    """
    if candidate_sha256 is None:
        return True
    sealed = attempt.get("target_candidate_sha256") if isinstance(attempt, Mapping) else None
    if not candidate_sha256 and sealed is None:
        return True
    return bool(candidate_sha256) and isinstance(sealed, str) and sealed == candidate_sha256


# NF-00853: one recovery pass is bounded by wall clock, not by how many parents
# are queued. 15 s is half the reconciler's default 30 s scan interval, leaving
# the rest of the tick to the other scan phases.
RECOVERY_TICK_BUDGET_S = 15.0
# Last review_ready request id examined, keyed by str(repo). The next pass of
# the same repository resumes after it, so a backlog larger than one budget is
# carried round-robin, never re-read from the head, and two repositories in one
# process never resume from each other's request id. Single-flight: the
# reconciler's _REVIEW_RECOVERY_LOCK serialises passes.
_RECOVERY_STATE: dict[str, tuple[str, int]] = {}


def _rotate_after_cursor(
    cards: Any, cursor_id: str, cursor_pos: int,
) -> list[tuple[int, Any]]:
    """Pair each queue card with its index in ``cards``, starting after the cursor.

    The cursor is the last card examined. While it is still queued the pass cuts
    just after it. Once it has left the queue its successors have shifted down
    into its old index, so the cut is that index: the pass resumes at the card
    that followed it rather than restarting at the head, where a card that keeps
    eating the budget would starve everything behind it. An empty cursor at
    position 0 starts at the head.
    """
    indexed = list(enumerate(cards))
    ids = [
        _card_request_id(card) if isinstance(card, Mapping) else ""
        for _, card in indexed
    ]
    if cursor_id and cursor_id in ids:
        cut = ids.index(cursor_id) + 1
    else:
        cut = min(max(int(cursor_pos), 0), len(indexed))
    return indexed[cut:] + indexed[:cut]


def _launchable_reviewer_identity(chain: Any, missing: tuple[str, ...]) -> bool:
    """True only when a durable launch action exists for every missing lens."""
    actions = tuple(getattr(chain, "actions", ()) or ())
    for lens in missing:
        if not any(
            str(getattr(action, "action_type", "")) == "launch"
            and str(getattr(action, "lens", "")) == lens
            and int(getattr(action, "action_id", 0) or 0) > 0
            for action in actions
        ):
            return False
    return True


def recover_review_ready_targets(
    manager: Manager,
    *,
    db_path: str | Path,
    budget_s: float | None = None,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Ensure missing required-lens chains for authenticated review_ready targets.

    Discovers current review-queue episodes only. Identity comes from sealed
    terminal evidence or the durable registration payload -- never chat prose.
    Does not launch reviewers and never accepts the target.

    One pass stops after ``budget_s`` of wall clock (default
    RECOVERY_TICK_BUDGET_S) and resumes after the last examined request id on
    the next pass. ``ensured`` counts a parent only when a durable launch action
    exists for each missing lens; any other parent is a typed hold under
    ``review_recovery_unactionable``.
    """
    scanned = ensured = skipped = failed = unactionable = deferred = 0
    examined = ""
    examined_pos = 0
    reasons: dict[str, int] = {}
    failures: list[dict[str, str]] = []
    repo = Path(getattr(manager, "repo", "") or "")
    # NF-00853: the resume cursor is per repository, never shared across managers.
    repo_key = str(repo)
    try:
        cards = task_store.list_review_queue_cards(repo, limit=_RECOVERY_SCAN_LIMIT)
    except Exception as exc:  # noqa: BLE001 -- fail closed, never raise through scan
        return {
            "review_recovery_scanned": 0,
            "review_recovery_ensured": 0,
            "review_recovery_skipped": 0,
            "review_recovery_failed": 0,
            "review_recovery_reasons": {"store_unreadable": 1},
            "review_recovery_failures": [{
                "request_id": "", "error": f"{type(exc).__name__}"[:80],
            }],
            "state": "skipped",
            "reason": "store_unreadable",
        }
    budget = RECOVERY_TICK_BUDGET_S if budget_s is None else float(budget_s)
    now = clock or time.monotonic
    deadline = now() + budget
    total = len(cards)
    ordered = _rotate_after_cursor(
        cards, *_RECOVERY_STATE.get(repo_key, ("", 0)),
    )
    for position, (origin, card) in enumerate(ordered):
        if now() >= deadline:
            # Wall-clock budget spent: the rest waits for the next tick.
            deferred = total - position
            break
        if not isinstance(card, Mapping):
            continue
        if str(card.get("topic") or "") == "quality_review":
            continue
        # NF-2026-02539: a validation_failed row passes this cheap prefilter;
        # ``_status_review_ready`` below applies the authoritative predicate to
        # the canonical status card, never to this queue row.
        if _review_substatus(card) not in {"review_ready", "validation_failed"}:
            continue
        scanned += 1
        request_id = _card_request_id(card)
        if request_id:
            examined, examined_pos = request_id, origin
        # NF-2026-01009: a blind / annotation shard is never seeded a reviewer.
        blind = reviewer_blind_card_reason(card)
        if blind:
            skipped += 1
            _recovery_reason(reasons, blind)
            continue
        if not request_id:
            skipped += 1
            _recovery_reason(reasons, "missing_registration")
            continue
        try:
            status = manager.status(request_id)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            _recovery_reason(reasons, "status_unreadable")
            if len(failures) < _RECOVERY_FAILURE_LIMIT:
                failures.append({
                    "request_id": request_id,
                    "error": f"{type(exc).__name__}"[:80],
                })
            continue
        if not _status_review_ready(status):
            skipped += 1
            _recovery_reason(reasons, "non_review")
            continue
        status_card = status.get("task_card") if isinstance(status, Mapping) else None
        if _sealed_hashes(status_card) is None:
            skipped += 1
            _recovery_reason(reasons, "empty_delta")
            continue
        resolved = resolve_target_identity(status)
        if str(resolved.get("conflict") or ""):
            skipped += 1
            _recovery_reason(reasons, "changed_candidate")
            continue
        identity = resolved.get("identity")
        source = str(resolved.get("identity_source") or "")
        if not isinstance(identity, Mapping) or not identity:
            skipped += 1
            _recovery_reason(reasons, "missing_registration")
            continue
        if source not in {
            "terminal_review_evidence", "review_automation_registration",
        }:
            skipped += 1
            _recovery_reason(reasons, "stale")
            continue
        if (
            str(identity.get("target_task_id") or "") != str(card.get("task_id") or "")
            or str(identity.get("target_request_id") or "") != request_id
        ):
            skipped += 1
            _recovery_reason(reasons, "mismatched_identity")
            continue
        # manager_ready_marker() only authenticates the card's OWN self-
        # consistency (its stored receipt against its own terminal_review and
        # claim_epoch); a duplicate request can keep task/request/claim
        # identical while sealing a brand-new candidate, so the skip must also
        # bind the receipt's candidate digest to the resolved current episode.
        marker = task_store.manager_ready_marker(card)
        if marker is not None:
            bound_aggregate = marker.get("manager_ready")
            if (
                isinstance(bound_aggregate, Mapping)
                and str(bound_aggregate.get("target_task_id") or "")
                == str(identity.get("target_task_id") or "")
                and str(bound_aggregate.get("target_request_id") or "")
                == str(identity.get("target_request_id") or "")
                and str(bound_aggregate.get("claim_epoch") or "")
                == str(identity.get("claim_epoch") or "")
                and str(bound_aggregate.get("candidate_sha256") or "")
                == str(identity.get("candidate_sha256") or "")
            ):
                skipped += 1
                _recovery_reason(reasons, "manager_ready")
                continue
        hashes = _sealed_hashes(status_card)
        if hashes is None:
            skipped += 1
            _recovery_reason(reasons, "empty_delta")
            continue
        registration = candidate_registration(
            metadata={
                "task_id": identity["target_task_id"],
                "request_id": identity["target_request_id"],
                "claim_epoch": identity["claim_epoch"],
            },
            artifact_receipt={"manifest_sha256": identity["packet_sha256"]},
            changed_path_hashes=hashes,
            quality_gate=_quality_gate(status_card),
        )
        if str(registration.get("candidate_sha256") or "") != str(
            identity.get("candidate_sha256") or ""
        ):
            skipped += 1
            _recovery_reason(reasons, "changed_candidate")
            continue
        planned = _normalize_lenses(registration.get("required_reviewer_lenses"))
        if not planned:
            planned = LENSES
        # NF-2026-02277: coverage is a LIVE reviewer or a verified report. A
        # child reserved or left pending with no live process past the settle
        # window is not one, so this pass ensures the lens instead of skipping it.
        # NF-2026-02293: the predecessor is read only from the task store's own
        # card, never from a caller, and a lens carries only through the SAME
        # fold the accept path uses -- each predecessor receipt cross-checked
        # by identical_bytes_predecessor against its own sealed binding.
        coverage = _reviewer_lens_coverage(
            repo, identity, planned,
            status_of=getattr(manager, "status", None),
            now=datetime.now(timezone.utc),
            existing_of=_manager_lens_lookup(manager, identity),
            carried_of=_carried_lens_lookup(
                manager, card, identity["target_task_id"], request_id
            ),
        )
        missing = tuple(
            lens for lens in planned if coverage[lens] != _COVERAGE_COVERED
        )
        if not missing:
            skipped += 1
            _recovery_reason(reasons, "already_present")
            continue
        # NF-2026-02855: a lane-fallback reviewer that died of provider_auth is
        # only seen dead HERE (its owner returned at provider commit), so this
        # pass gives its lens the one bounded relaunch on the card's own adapter.
        if _relaunch_auth_dead_fallbacks(
            manager, identity, status_card if isinstance(status_card, Mapping) else card,
            missing,
        ):
            ensured += 1
            _recovery_reason(reasons, "auth_retry_launched")
            continue
        if all(coverage[lens] == _COVERAGE_EXHAUSTED for lens in missing):
            # Every lens still owed has spent its whole retry ceiling on dead
            # reviewers. Ensuring the chain again cannot buy one more -- the
            # orchestrator refuses the route beyond that ceiling -- so saying
            # "ensured" here would be the scan reporting work it did not do.
            # A manager or a reset moves this target; the scan only names it.
            skipped += 1
            _recovery_reason(reasons, "retry_exhausted")
            _stamp_recovery_skip(
                manager, identity, missing,
                f"retry_exhausted:attempts={_MAX_ROUTE_ATTEMPTS}",
            )
            continue
        if any(coverage[lens] == _COVERAGE_UNUSABLE for lens in missing):
            # Named apart from a target that never had children: this one DID,
            # and the scan that read their existence as coverage is exactly
            # what stranded it. One reason per target, counted once.
            _recovery_reason(reasons, "unusable_reviewer")
        try:
            chain = register_candidate(manager, db_path=db_path, registration=registration)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            _recovery_reason(reasons, "ensure_failed")
            # Only the exception TYPE reaches the target: its text is not ours.
            _stamp_recovery_skip(
                manager, identity, missing, f"ensure_failed:{type(exc).__name__}",
            )
            if len(failures) < _RECOVERY_FAILURE_LIMIT:
                failures.append({
                    "request_id": request_id,
                    "error": f"{type(exc).__name__}:{exc}"[:80],
                })
            continue
        if not _launchable_reviewer_identity(chain, missing):
            # NF-00853: no durable launch action for a missing lens means no
            # reviewer identity exists to act on. Hold it by name; never ensured.
            unactionable += 1
            _recovery_reason(reasons, "no_reviewer_identity")
            _stamp_recovery_skip(
                manager, identity, missing, "no_reviewer_identity",
            )
            continue
        ensured += 1
        _recovery_reason(reasons, "ensured")
    if deferred and examined:
        _RECOVERY_STATE[repo_key] = (examined, examined_pos)
    elif not deferred:
        _RECOVERY_STATE[repo_key] = ("", 0)
    return {
        "review_recovery_scanned": scanned,
        "review_recovery_ensured": ensured,
        "review_recovery_skipped": skipped,
        "review_recovery_failed": failed,
        "review_recovery_unactionable": unactionable,
        "review_recovery_deferred": deferred,
        "review_recovery_next_cursor": _RECOVERY_STATE.get(repo_key, ("", 0))[0],
        "review_recovery_reasons": reasons,
        "review_recovery_failures": failures,
        "state": "ok",
    }


@dataclass(frozen=True, slots=True)
class DrainResult:
    attempted: int
    completed: int
    failed: int
    pending: int
    counts: dict[str, int]

    def as_dict(self) -> dict[str, Any]:
        return {
            "attempted": self.attempted,
            "completed": self.completed,
            "failed": self.failed,
            "pending": self.pending,
            "review_actions": dict(self.counts),
        }


class _DeferredLaunch(RuntimeError):
    """A recoverable launch gate result, kept distinct from effect failures."""

    def __init__(
        self,
        reason: str,
        receipt: Mapping[str, Any],
        *,
        route_skips: Iterable[Mapping[str, Any]] = (),
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.receipt = dict(receipt)
        self.route_skips = [dict(row) for row in route_skips]


# process_launcher.py returns this bare receipt error while it defers a launch
# whose ledger snapshot it could not prove; it names no route failure either.
_LEDGER_SNAPSHOT_UNPROVEN = "ledger_snapshot_unproven"


def _is_capacity_refusal(reason: str) -> bool:
    """Whether a launch refusal is temporary host capacity, never a route fault.

    The one vocabulary: ``launch_admission.is_admission_refusal`` (concurrency,
    memory, provider limit) plus the launcher's own unproven-ledger deferral.
    """
    return (
        launch_admission.is_admission_refusal(reason)
        or reason == _LEDGER_SNAPSHOT_UNPROVEN
    )


def _is_capacity_deferral(exc: BaseException) -> bool:
    """Whether ``exc`` is a ``_DeferredLaunch`` raised for a capacity refusal."""
    return isinstance(exc, _DeferredLaunch) and _is_capacity_refusal(exc.reason)


def _exception_route_skips(exc: BaseException) -> list[dict[str, Any]]:
    """The per-candidate skip rows a route refusal carries, or none."""
    skipped = getattr(exc, "skipped", None)
    if not isinstance(skipped, (list, tuple)):
        return []
    return [dict(row) for row in skipped if isinstance(row, Mapping)]


def _start_failure_dispatch() -> dict[str, Any]:
    """The dispatch of an attempt retired before any provider ran for it."""
    return {
        "action": terminal_failure_classification.ACTION_ROUTE_RETRY,
        "relaunch_distinct_route": True,
        "route_hold": False,
        "adapter_credential": False,
        "start_failure": True,
        "disposition": {},
    }


def _target_status_review_ready(status: Any) -> bool:
    """Whether a target's status is ``review_ready`` by its process or its card.

    The one readiness predicate a launch is gated on: ``_launch_readiness``
    before a first launch and ``_target_not_review_ready`` around every launch.
    NF-2026-02539: a card matching ``reviewable_validation_failed`` is
    reviewable as well -- the same single predicate, never a restatement.
    """
    if not isinstance(status, Mapping):
        return False
    if str(status.get("state") or "") == "review_ready":
        return True
    card = status.get("task_card")
    return (
        isinstance(card, Mapping)
        and str(card.get("status") or "") == "review"
        and str(card.get("worker_status") or "") == "review"
        and str(card.get("terminal_substatus") or "") == "review_ready"
    ) or reviewable_validation_failed(card)


def _identity_superseded_reason(
    observed: Mapping[str, Any], identity: Mapping[str, Any],
) -> str:
    """Name the newer request or claim epoch that replaced this chain's, or ``""``."""
    if observed["target_request_id"] != str(identity["target_request_id"]):
        return "target_request_superseded:" + observed["target_request_id"]
    if observed["claim_epoch"] != str(identity["claim_epoch"]):
        return "target_claim_epoch_superseded:" + observed["claim_epoch"]
    return ""


class ReviewOrchestrator:
    """Execute at most ``max_actions`` effects, never while SQLite is open."""

    def __init__(
        self,
        manager: Manager,
        *,
        db_path: str | Path,
        route_selector: RouteSelector | None = None,
        owner: str = "process-manager-review-driver",
        lease_seconds: int = 300,
        auto_accept_runner: auto_accept_lane.AutoAcceptRunner | None = None,
    ) -> None:
        self.manager = manager
        self.db_path = Path(db_path)
        self.route_selector = route_selector or select_reviewer_route
        self.owner = str(owner)
        self.lease_seconds = max(1, int(lease_seconds))
        # NF-2026-02103: None means the per-process runner, so its owner token
        # (which marks an attempt as live) survives across orchestrators.
        self.auto_accept_runner = auto_accept_runner

    def ensure_chain(
        self,
        *,
        target_task_id: str,
        target_request_id: str,
        claim_epoch: str | int,
        packet_sha256: str,
        candidate_sha256: str,
        now: datetime | None = None,
        required_reviewer_lenses: Any = None,
        effective_tier: str = "",
    ) -> review_lifecycle.ReviewChain:
        contract_identity = self._contract_identity(target_request_id)
        chain = review_lifecycle.create_or_replay_chain(
            self.db_path,
            target_task_id=target_task_id,
            target_request_id=target_request_id,
            claim_epoch=claim_epoch,
            packet_sha256=packet_sha256,
            candidate_sha256=candidate_sha256,
            now=now,
            contract_identity_sha256=contract_identity,
        )
        self._bind_expected_workspace(chain)
        self._bind_lens_plan(chain, required_reviewer_lenses, effective_tier)
        self._bind_replay_plan(
            chain,
            target_task_id=target_task_id,
            candidate_sha256=candidate_sha256,
            contract_identity_sha256=contract_identity,
        )
        return chain

    def _contract_identity(self, target_request_id: str) -> str:
        """Digest the target's contract, or return ``""`` when it cannot be read."""
        try:
            status = self.manager.status(str(target_request_id))
        except Exception:  # noqa: BLE001 -- unknown contract, never a replay
            return ""
        card = status.get("task_card") if isinstance(status, Mapping) else None
        return contract_identity_digest(card)

    def _bind_replay_plan(
        self,
        chain: review_lifecycle.ReviewChain,
        *,
        target_task_id: str,
        candidate_sha256: str,
        contract_identity_sha256: str,
    ) -> None:
        """Record which lenses this chain may serve from an already-ingested report.

        Decided HERE, at registration, because this is the moment the chain's
        bytes and contract are known and nothing has been spent yet. It is
        APPLIED in ``_execute``, where the launch action completes through the
        ordinary authenticated outbox path -- a replay must not need a second
        way of completing an action, and it does not get one.

        Bound once and never rewritten: ``INSERT OR IGNORE``, so a re-registered
        chain keeps the decision its first registration measured.
        """
        try:
            sources = review_lifecycle.replay_sources(
                self.db_path,
                target_task_id=target_task_id,
                candidate_sha256=candidate_sha256,
                contract_identity_sha256=contract_identity_sha256,
                exclude_chain_id=chain.chain_id,
            )
        except (sqlite3.Error, review_lifecycle.ReviewLifecycleError):
            # A lookup that cannot run means no replay, which means a fresh
            # reviewer: strictly the behaviour that existed before.
            return
        if not sources:
            return
        try:
            with closing(_side_table_connection(self.db_path)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(REPLAY_PLAN_TABLE)
                for lens, plan in sorted(sources.items()):
                    conn.execute(
                        "INSERT OR IGNORE INTO review_orchestrator_replay_plan "
                        "(chain_id, lens, plan_json) VALUES (?, ?, ?)",
                        (
                            chain.chain_id,
                            lens,
                            json.dumps(plan, sort_keys=True, separators=(",", ":")),
                        ),
                    )
        except sqlite3.Error:
            return

    def _replay_plan(self, chain_id: int, lens: str) -> dict[str, Any]:
        """Return this chain's bound replay decision for one lens, or ``{}``."""
        if not lens:
            return {}
        try:
            with closing(_side_table_connection(self.db_path, readonly=True)) as conn:
                row = conn.execute(
                    "SELECT plan_json FROM review_orchestrator_replay_plan "
                    "WHERE chain_id=? AND lens=?",
                    (int(chain_id), str(lens)),
                ).fetchone()
        except sqlite3.Error:
            return {}
        if row is None:
            return {}
        try:
            plan = json.loads(str(row[0] or "{}"))
        except (TypeError, ValueError):
            return {}
        return plan if isinstance(plan, dict) else {}

    def _replay_voided_by_recovery(
        self, identity: Mapping[str, Any], lens: str, replay: Mapping[str, Any],
    ) -> bool:
        """NF-2026-02945: a pre-recovery replay never stands in for this request.

        :func:`replay_predates_recovery` decides it against the target's
        canonical card, with the accept fold's own carried reviewer for the
        lens. An unreadable target leaves the replay decision as it was: the
        launch readiness gate reads the same status first and defers an
        unreadable target, so no launch is bought on an unknown card.
        """
        target_task = str(identity["target_task_id"])
        target_request = str(identity["target_request_id"])
        try:
            status = self.manager.status(target_request)
        except Exception:  # noqa: BLE001 -- unreadable never voids, never launches
            return False
        card = status.get("task_card") if isinstance(status, Mapping) else None
        if not replay_predates_recovery(card, replay):
            return False
        carried = _carried_lens_lookup(self.manager, card, target_task, target_request)
        row = carried(lens) if carried is not None else None
        carried_id = str(row.get("request_id") or "") if isinstance(row, Mapping) else ""
        return replay_predates_recovery(
            card, replay, carried_reviewer_request_id=carried_id,
        )

    def _replay_source_receipt_missing(
        self,
        action: review_lifecycle.ReviewAction,
        identity: Mapping[str, Any],
        replay: Mapping[str, Any],
    ) -> bool:
        """True when a bound replay's source reviewer no longer has its receipt.

        NF-2026-02397: resolved through the SAME ``_review_receipt`` lookup the
        replayed accept uses, so the two can never disagree about what
        "missing" means. Only a missing receipt (or an unreadable source card)
        voids the replay; any other verifier refusal is left exactly where it
        was before -- for the accept action to fail closed on.
        """
        reviewer_request = str(replay.get("reviewer_request_id") or "")
        try:
            status = self.manager.status(reviewer_request)
        except Exception:  # noqa: BLE001 -- an unreadable source card cannot replay
            return True
        if not isinstance(status, Mapping):
            return True
        try:
            self._review_receipt(
                action,
                status,
                reviewer_request,
                str(replay.get("reviewer_task_id") or ""),
                _replay_source_identity(identity, replay),
            )
        except RuntimeError as exc:
            return str(exc) == _REVIEWER_TERMINAL_RECEIPT_MISSING
        return False

    def _bind_lens_plan(
        self,
        chain: review_lifecycle.ReviewChain,
        required_reviewer_lenses: Any,
        effective_tier: str,
    ) -> None:
        """Bind the tier's lens set, falling back to the candidate's own record."""
        planned = _normalize_lenses(required_reviewer_lenses)
        source = "registration"
        if required_reviewer_lenses is None:
            planned, effective_tier, source = self._lens_plan_from_target(chain)
        try:
            bind_lens_plan(
                self.db_path, chain_id=chain.chain_id, lenses=planned,
                effective_tier=effective_tier, source=source,
            )
        except sqlite3.Error:
            # An unbound plan reads as "every lens": more review than the tier
            # asks for, never less. Losing the plan must not lose the review.
            return

    def _lens_plan_from_target(
        self, chain: review_lifecycle.ReviewChain
    ) -> tuple[tuple[str, ...], str, str]:
        """Recover the tier's lens set from the finalizer's own gate record."""
        try:
            status = self.manager.status(str(chain.chain_identity["target_request_id"]))
        except Exception:  # noqa: BLE001 -- an unreadable target plans every lens
            return LENSES, "", "target_unreadable_defaults_to_every_lens"
        card = status.get("task_card") if isinstance(status, Mapping) else None
        terminal = card.get("terminal_review") if isinstance(card, Mapping) else None
        evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
        gate = evidence.get("quality_gate") if isinstance(evidence, Mapping) else None
        profile = gate.get("review_risk_profile") if isinstance(gate, Mapping) else None
        if not isinstance(profile, Mapping) or str(profile.get("error") or ""):
            return LENSES, "", "gate_profile_absent_defaults_to_every_lens"
        return (
            _normalize_lenses(profile.get("required_reviewer_lenses")),
            str(profile.get("effective_tier") or ""),
            "terminal_review_quality_gate",
        )

    def _bind_expected_workspace(self, chain: review_lifecycle.ReviewChain) -> None:
        """Persist the original workspace identity outside immutable lifecycle rows."""
        identity = chain.chain_identity
        expected = ""
        try:
            status = self.manager.status(str(identity["target_request_id"]))
            resolved = resolve_target_identity(status)
            bound = {field: str(identity[field]) for field in TARGET_IDENTITY_FIELDS}
            if not resolved["conflict"] and resolved["identity"] == bound:
                expected = str(resolved["workspace_identity"] or "")
        except Exception:
            pass
        self._repair_expected_workspace(chain.chain_id, expected)

    def _repair_expected_workspace(self, chain_id: int, workspace_identity: str) -> None:
        """Bind a later verified workspace only while the retained binding is empty."""
        with closing(_side_table_connection(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS review_orchestrator_workspace_bindings "
                "(chain_id INTEGER PRIMARY KEY, workspace_identity TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT OR IGNORE INTO review_orchestrator_workspace_bindings "
                "(chain_id, workspace_identity) VALUES (?, ?)",
                (chain_id, workspace_identity),
            )
            if workspace_identity:
                conn.execute(
                    "UPDATE review_orchestrator_workspace_bindings "
                    "SET workspace_identity=? WHERE chain_id=? AND workspace_identity=''",
                    (workspace_identity, chain_id),
                )

    def _expected_workspace_identity(self, chain_id: int) -> str:
        with closing(_side_table_connection(self.db_path, readonly=True)) as conn:
            row = conn.execute(
                "SELECT workspace_identity FROM review_orchestrator_workspace_bindings "
                "WHERE chain_id=?",
                (chain_id,),
            ).fetchone()
        return str(row[0]) if row is not None else ""

    def _publish_completed_manager_ready(self) -> int:
        """Project durable chain receipts into the task card and callback once."""

        canonical_db = canonical_review_db(self.manager)
        if (
            canonical_db is None
            or canonical_db.resolve(strict=False) != self.db_path.resolve(strict=False)
        ):
            # Unit-level/embedded lifecycle stores have no canonical task row
            # to project into.  The authenticated outbox remains testable in
            # isolation without fabricating a callback destination.
            return 0
        projection_table = review_lifecycle.MANAGER_READY_PROJECTION_TABLE
        with closing(_side_table_connection(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {projection_table} "
                "(chain_id INTEGER PRIMARY KEY, projected_at TEXT NOT NULL)"
            )
            projected = {
                int(row[0])
                for row in conn.execute(
                    f"SELECT chain_id FROM {projection_table}"
                ).fetchall()
            }
            attempted = auto_accept_lane.attempted_chain_ids(conn)
        def mark_projected(chain_id: int) -> None:
            with closing(_side_table_connection(self.db_path)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    f"INSERT OR IGNORE INTO {projection_table}"
                    "(chain_id, projected_at) VALUES (?, ?)",
                    (chain_id, datetime.now(timezone.utc).isoformat()),
                )

        published = 0
        lane_enabled = bool(auto_accept_lane.load_config(self.manager.repo)["enabled"])
        # NF-2026-02849: the query leaves out every chain in the projection table
        # created above, so a settled chain is never hydrated again.
        for receipt in review_lifecycle.completed_manager_ready_receipts(self.db_path):
            aggregate = receipt["manager_ready"]
            chain_id = int(aggregate["chain_id"])
            if chain_id in projected:
                continue
            # NF-2026-01127: stamp manager_ready_at when the aggregate is first seen,
            # before any lane settles the chain. The auto-accept lane never reaches
            # publish_manager_ready, and a card accepted before its aggregate fails
            # that function's review-state check; this card-only stamp covers both.
            task_store.record_manager_ready_at(
                self.manager.repo,
                task_id=str(aggregate["target_task_id"]),
                request_id=str(aggregate["target_request_id"]),
                claim_epoch=str(aggregate["claim_epoch"]),
            )
            if lane_enabled or chain_id in attempted:
                # NF-2026-02103: a clean chain is accepted by the lane off this
                # loop; its manager callback waits until that attempt is decided.
                # A chain that already holds an attempt row is settled even with
                # the lane switched off, so an attempt started before the switch
                # finishes before any callback. A disabled lane with no row
                # skips this entirely and publishes manager_ready as before.
                lane_action = self._auto_accept_projection(
                    chain_id, aggregate, enabled=lane_enabled
                )
                if lane_action == auto_accept_lane.ACTION_AUTO_ACCEPTED:
                    published += 1
                    continue
                if lane_action != auto_accept_lane.ACTION_MANAGER_READY:
                    continue
            ok, state, _callback_enqueued = task_store.publish_manager_ready(
                self.manager.repo,
                task_id=str(aggregate["target_task_id"]),
                request_id=str(aggregate["target_request_id"]),
                claim_epoch=str(aggregate["claim_epoch"]),
            )
            if not ok:
                if state == "manager_ready_target_identity_mismatch":
                    # A completed receipt for a superseded request/claim is
                    # permanently stale.  Quarantine it once so it cannot
                    # starve newer review chains; every other publish failure
                    # remains fail-closed and retryable.
                    mark_projected(chain_id)
                    continue
                raise RuntimeError("manager_ready_publish_failed:" + state)
            mark_projected(chain_id)
            published += 1
        return published

    def _auto_accept_projection(
        self, chain_id: int, aggregate: Mapping[str, Any], *, enabled: bool
    ) -> str:
        """Settle one chain through the auto-accept lane (NF-2026-02103).

        Called while the lane is enabled, and for any chain that already holds
        an attempt row whatever the switch says; ``enabled`` gates only a NEW
        claim, and a disabled lane with no row never opens the lane's tables.
        The decision, its task event and -- for an accepted chain -- the
        ``review_ready`` manager wake and the projection row commit in ONE
        transaction, so a replayed chain can neither accept twice nor enqueue
        its wake twice. The attempt itself is started only after that commit,
        never with SQLite open; a claim whose commit fails is released.
        """
        runner = self.auto_accept_runner or auto_accept_lane.default_runner()
        task_id = str(aggregate["target_task_id"])
        request_id = str(aggregate["target_request_id"])
        try:
            with closing(_side_table_connection(self.db_path)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                decision = auto_accept_lane.settle(
                    conn, runner, chain_id=chain_id, task_id=task_id, request_id=request_id,
                    enabled=enabled, now=datetime.now(timezone.utc).isoformat(),
                    claim_epoch=str(aggregate["claim_epoch"]),
                )
                if decision.action == auto_accept_lane.ACTION_AUTO_ACCEPTED:
                    conn.execute(
                        f"INSERT OR IGNORE INTO {review_lifecycle.MANAGER_READY_PROJECTION_TABLE}"
                        "(chain_id, projected_at) VALUES (?, ?)",
                        (chain_id, datetime.now(timezone.utc).isoformat()),
                    )
        except BaseException:
            # The claim rolled back with the transaction; so does its reservation.
            runner.release(chain_id)
            raise
        if decision.persisted_result:
            runner.forget(chain_id)
        if decision.action == auto_accept_lane.ACTION_SUBMIT:
            runner.submit(
                chain_id, self.manager, repo=self.manager.repo,
                task_id=task_id, request_id=request_id,
            )
            return auto_accept_lane.ACTION_DEFER
        if decision.outcome is not None:
            self._record_auto_accept_event(decision)
        return decision.action

    def _record_auto_accept_event(self, decision: auto_accept_lane.Decision) -> None:
        """Best-effort process-ledger copy; the task event is the durable record."""
        append = getattr(self.manager, "_append_event", None)
        if not callable(append) or decision.outcome is None:
            return
        outcome = decision.outcome
        accepted = decision.action == auto_accept_lane.ACTION_AUTO_ACCEPTED
        try:
            append({
                "event_type": (
                    auto_accept_lane.EVENT_AUTO_ACCEPTED if accepted
                    else auto_accept_lane.EVENT_DECLINED
                ),
                "request_id": str(outcome.get("request_id") or ""),
                "task_id": str(outcome.get("task_id") or ""),
                "auto_accept": {
                    "actor": auto_accept_lane.ACTOR,
                    "state": str(outcome.get("state") or ""),
                    "reasons": list(outcome.get("reasons") or [])[:20],
                    "commit": dict(outcome.get("commit") or {}) if accepted else {},
                },
            })
        except Exception:  # noqa: BLE001 -- the task event already carries it
            return

    def _recover_terminal_route_binding_failures(self, *, now: datetime) -> int:
        """Reopen historical alias failures only after the binding now verifies."""
        recovered = 0
        for action in review_lifecycle.terminal_route_binding_failures(self.db_path):
            attempts = self._route_attempts(action.chain_id, action.lens)
            if not attempts:
                continue
            attempt = attempts[-1]
            request_id = str(attempt.get("reviewer_request_id") or "")
            if not request_id:
                continue
            try:
                status = self.manager.status(request_id)
            except Exception:  # noqa: BLE001 -- unreadable evidence stays failed
                continue
            if not isinstance(status, Mapping):
                continue
            if str(status.get("state") or "") in _REVIEWER_RUNNING_STATES:
                continue
            if not mechanical_reviewer_failure_reason(status):
                continue
            if not self._attempt_route_binding_matches(status, attempt):
                # A genuinely foreign terminal process is still fail-closed.
                continue
            result = review_lifecycle.recover_terminal_route_binding_failure(
                self.db_path, action_id=action.action_id, now=now
            )
            recovered += int(result["recovered"])
        return recovered

    def drain(
        self, *, max_actions: int = DEFAULT_DRAIN_MAX_ACTIONS, now: datetime | None = None
    ) -> DrainResult:
        """Claim and execute a bounded number of lifecycle effects exactly once."""
        # One routing catalog per pass, not per action. This pass runs up to 12
        # actions and each launch would otherwise rebuild it at +1.49s measured;
        # the reset also keeps a pass from ever ranking on a previous pass's
        # ledger, so evidence can go stale within a pass but never across one.
        reset_routing_catalog_cache()
        instant = now or datetime.now(timezone.utc)
        review_lifecycle.recover_route_unavailable_chains(
            self.db_path, now=instant
        )
        self._recover_terminal_route_binding_failures(now=instant)
        review_lifecycle.reconcile_dead_chains(self.db_path, now=instant)
        # Recovery-first: a crash after completing the authenticated action but
        # before projecting it into the task card cannot lose the manager wake.
        self._publish_completed_manager_ready()
        attempted = completed = failed = pending = 0
        # One deferred-wait event per pass, not one per deferred action. A pass
        # that now looks at up to 12 actions passes over many chains still
        # waiting on the same thing; recording each of them would grow the
        # event ledger by the size of the backlog on every reconcile.
        deferred_recorded = False
        # A deferred action goes straight back to ``pending``. When that row
        # was the old round's high-water mark, the next reservation rolls over
        # and can select it once more before the new round advances. Release
        # that duplicate and continue: reserving it already moved the durable
        # cursor into the new round, so later ready chains remain reachable.
        # The bounded loop still caps work even if storage is adversarial.
        seen_actions: set[int] = set()
        action_bound = max(0, min(int(max_actions), DEFAULT_DRAIN_MAX_ACTIONS))
        for _ in range(action_bound):
            token = uuid.uuid4().hex
            action = review_lifecycle.reserve_next_action(
                self.db_path,
                owner=self.owner,
                lease_token=token,
                now=instant,
                lease_seconds=self.lease_seconds,
            )
            if action is None:
                break
            if action.action_id in seen_actions:
                review_lifecycle.defer_action(
                    self.db_path, action_id=action.action_id, owner=self.owner,
                    lease_token=token, now=instant,
                )
                continue
            seen_actions.add(action.action_id)
            attempted += 1
            try:
                receipt = self._execute(action)
                if receipt is None:
                    review_lifecycle.defer_action(
                        self.db_path, action_id=action.action_id, owner=self.owner,
                        lease_token=token, now=instant,
                    )
                    pending += 1
                    # Deliberately NOT a break. One chain waiting on a running
                    # reviewer used to end the whole pass, so a single waiting
                    # candidate starved every other chain in the outbox --
                    # which, with one action per pass, meant the outbox never
                    # moved at all. The reservation cursor advances on every
                    # reserve, so continuing cannot re-reserve this same row
                    # within this pass.
                    continue
                self._validate_receipt(action, receipt)
            except _DeferredLaunch as deferred:
                if not deferred_recorded:
                    self._record_deferred_wait(action, deferred, instant)
                    deferred_recorded = True
                review_lifecycle.defer_action(
                    self.db_path, action_id=action.action_id, owner=self.owner,
                    lease_token=token, now=instant,
                )
                pending += 1
                continue
            except Exception as exc:  # fail closed and stop this chain/pass
                review_lifecycle.fail_action(
                    self.db_path,
                    action_id=action.action_id,
                    owner=self.owner,
                    lease_token=token,
                    reason=f"{type(exc).__name__}:{exc}",
                    now=instant,
                )
                failed += 1
                break
            # Deliberately outside the effect-error handler: a crash or store
            # fault here leaves the lease reclaimable and never converts a
            # successful external effect into a terminal action failure.
            review_lifecycle.complete_action(
                self.db_path,
                action_id=action.action_id,
                owner=self.owner,
                lease_token=token,
                receipt=receipt,
                now=instant,
            )
            if isinstance(receipt.get("manager_ready"), Mapping):
                self._publish_completed_manager_ready()
            completed += 1
        relaunches = _LensRelaunchBudget(remaining=max(0, action_bound - attempted))
        self._settle_required_lenses(now=instant, budget=relaunches)
        attempted += relaunches.completed + relaunches.failed
        completed += relaunches.completed
        failed += relaunches.failed
        return DrainResult(
            attempted, completed, failed, pending,
            # Open chains only (3 s -> 10 ms on 2,900 chains); the reconciler GC audits the rest.
            review_lifecycle.drain_projection(self.db_path, max_actions=0, now=instant).counts,
        )

    def _route_attempts(self, chain_id: int, lens: str) -> list[dict[str, Any]]:
        """Return the durable route history for one chain lens in launch order."""
        with closing(_side_table_connection(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(ROUTE_ATTEMPT_TABLE)
            rows = conn.execute(
                "SELECT attempt_index,reviewer_task_id,reviewer_request_id,"
                "runner,adapter_id,model,state,failure_reason "
                "FROM review_orchestrator_route_attempts "
                "WHERE chain_id=? AND lens=? ORDER BY attempt_index",
                (int(chain_id), str(lens)),
            ).fetchall()
        keys = (
            "attempt_index", "reviewer_task_id", "reviewer_request_id",
            "runner", "adapter_id", "model", "state", "failure_reason",
        )
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def _manager_hold_decision(
        self, chain_id: int, lens: str, attempt_index: int,
    ) -> dict[str, Any] | None:
        """Return one authenticated manager hold decision, or fail closed."""
        with closing(_side_table_connection(self.db_path, readonly=True)) as conn:
            try:
                row = conn.execute(
                    "SELECT receipt_json,receipt_sha256,applied_at FROM "
                    "review_orchestrator_manager_hold_decisions "
                    "WHERE chain_id=? AND lens=? AND attempt_index=?",
                    (int(chain_id), str(lens), int(attempt_index)),
                ).fetchone()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return None
                raise
        if row is None:
            return None
        try:
            receipt = json.loads(str(row[0]))
        except (TypeError, ValueError, json.JSONDecodeError):
            raise RuntimeError("review_manager_hold_decision_invalid") from None
        if (
            not isinstance(receipt, dict)
            or receipt.get("schema_id") != MANAGER_HOLD_DECISION_SCHEMA
            or canonical_digest(receipt) != str(row[1])
        ):
            raise RuntimeError("review_manager_hold_decision_invalid")
        receipt["_applied_at"] = str(row[2] or "")
        return receipt

    def _manager_hold_snapshot(
        self,
        *,
        target_task_id: str,
        target_request_id: str,
        claim_epoch: str | int,
        candidate_sha256: str,
        lens: str,
        attempt_index: int,
        reviewer_task_id: str,
        reviewer_request_id: str,
    ) -> dict[str, Any]:
        """Authenticate the exact current chain, lens and retired attempt."""
        if lens not in LENSES:
            raise RuntimeError("review_manager_hold_lens_invalid")
        if not re.fullmatch(r"[0-9a-f]{64}", str(candidate_sha256 or "")):
            raise RuntimeError("review_manager_hold_candidate_invalid")
        if int(attempt_index) < 1:
            raise RuntimeError("review_manager_hold_attempt_invalid")

        expected = {
            "target_task_id": str(target_task_id),
            "target_request_id": str(target_request_id),
            "claim_epoch": str(claim_epoch),
            "candidate_sha256": str(candidate_sha256),
        }
        with closing(_side_table_connection(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(ROUTE_ATTEMPT_TABLE)
            conn.execute(MANAGER_HOLD_DECISION_TABLE)
            chain = conn.execute(
                "SELECT chain_id,chain_identity_json,chain_identity_sha256 "
                "FROM review_chains WHERE target_task_id=? AND target_request_id=? "
                "AND claim_epoch=?",
                (expected["target_task_id"], expected["target_request_id"],
                 expected["claim_epoch"]),
            ).fetchone()
            if chain is None:
                raise RuntimeError("review_manager_hold_chain_missing")
            try:
                chain_identity = json.loads(str(chain[1]))
            except (TypeError, ValueError, json.JSONDecodeError):
                raise RuntimeError("review_manager_hold_chain_invalid") from None
            if (
                not isinstance(chain_identity, dict)
                or any(str(chain_identity.get(key) or "") != value
                       for key, value in expected.items())
                or canonical_digest(chain_identity) != str(chain[2])
            ):
                raise RuntimeError("review_manager_hold_chain_identity_mismatch")
            chain_id = int(chain[0])
            prior = self._manager_hold_decision(chain_id, lens, attempt_index)
            if prior is not None:
                prior_expected = {
                    **expected,
                    "lens": str(lens),
                    "attempt_index": int(attempt_index),
                    "reviewer_task_id": str(reviewer_task_id),
                    "reviewer_request_id": str(reviewer_request_id),
                }
                if any(prior.get(key) != value for key, value in prior_expected.items()):
                    raise RuntimeError("review_manager_hold_attempt_identity_mismatch")
                return {"chain_id": chain_id, "prior_decision": prior}
            latest = conn.execute(
                "SELECT attempt_index,reviewer_task_id,reviewer_request_id,"
                "runner,adapter_id,model,state,failure_reason "
                "FROM review_orchestrator_route_attempts "
                "WHERE chain_id=? AND lens=? ORDER BY attempt_index DESC LIMIT 1",
                (chain_id, lens),
            ).fetchone()
            if latest is None:
                raise RuntimeError("review_manager_hold_attempt_missing")
            keys = (
                "attempt_index", "reviewer_task_id", "reviewer_request_id", "runner",
                "adapter_id", "model", "state", "failure_reason",
            )
            attempt = dict(zip(keys, latest, strict=True))
            if (
                int(attempt["attempt_index"]) != int(attempt_index)
                or str(attempt["reviewer_task_id"]) != str(reviewer_task_id)
                or str(attempt["reviewer_request_id"]) != str(reviewer_request_id)
            ):
                raise RuntimeError("review_manager_hold_attempt_identity_mismatch")
            if str(attempt["state"]) != "retired":
                raise RuntimeError("review_manager_hold_attempt_not_retired")
            hold = route_attempt_hold(attempt["failure_reason"])
            if hold not in MANAGER_RESOLVABLE_ROUTE_HOLDS:
                raise RuntimeError("review_manager_hold_not_resolvable:" + hold)

        # The chain table authenticates its immutable identity; the live target
        # proves those bytes are still the current candidate rather than a
        # superseded chain a manager happened to remember.
        status = self.manager.status(expected["target_request_id"])
        resolved = resolve_target_identity(status)
        live_identity = resolved.get("identity")
        if (
            resolved.get("conflict")
            or not isinstance(live_identity, Mapping)
            or any(str(live_identity.get(key) or "") != value
                   for key, value in expected.items())
        ):
            raise RuntimeError("review_manager_hold_target_identity_stale")
        return {
            "chain_id": chain_id,
            "chain_identity": chain_identity,
            "attempt": attempt,
            "prior_hold": hold,
            "target_status": status,
        }

    def _authorized_successor_decision(
        self, action: review_lifecycle.ReviewAction, attempt: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        receipt = self._manager_hold_decision(
            action.chain_id, action.lens, int(attempt["attempt_index"])
        )
        if receipt is None or receipt.get("decision") != "authorize_distinct_route_successor":
            return None
        identity = action.descriptor["chain_identity"]
        exact = {
            "target_task_id": str(identity["target_task_id"]),
            "target_request_id": str(identity["target_request_id"]),
            "claim_epoch": str(identity["claim_epoch"]),
            "candidate_sha256": str(identity["candidate_sha256"]),
            "lens": action.lens,
            "attempt_index": int(attempt["attempt_index"]),
            "reviewer_task_id": str(attempt["reviewer_task_id"]),
            "reviewer_request_id": str(attempt["reviewer_request_id"]),
            "prior_hold": route_attempt_hold(attempt["failure_reason"]),
        }
        if any(receipt.get(key) != value for key, value in exact.items()):
            raise RuntimeError("review_manager_hold_decision_binding_invalid")
        return receipt

    def resolve_manager_hold(
        self,
        *,
        target_task_id: str,
        target_request_id: str,
        claim_epoch: str | int,
        candidate_sha256: str,
        lens: str,
        attempt_index: int,
        reviewer_task_id: str,
        reviewer_request_id: str,
        decision: str,
        actor: str,
        retry_terminal: Callable[..., Mapping[str, Any]] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Apply one audited manager-only transition to an exact held route.

        This surface never accepts a candidate and never launches an
        implementation worker.  It either makes an already-recorded reviewer
        report visible again, authorizes the one still-unspent distinct route,
        or re-arms the exact pre-provider reviewer attempt after its operational
        blocker was repaired.
        """
        if decision not in MANAGER_HOLD_DECISIONS:
            return {"ok": False, "error": "review_manager_hold_decision_invalid"}
        actor = str(actor or "").strip()
        if not actor or len(actor) > 240:
            return {"ok": False, "error": "review_manager_hold_actor_invalid"}
        try:
            snapshot = self._manager_hold_snapshot(
                target_task_id=target_task_id,
                target_request_id=target_request_id,
                claim_epoch=claim_epoch,
                candidate_sha256=candidate_sha256,
                lens=lens,
                attempt_index=attempt_index,
                reviewer_task_id=reviewer_task_id,
                reviewer_request_id=reviewer_request_id,
            )
        except (RuntimeError, sqlite3.Error, review_lifecycle.ReviewLifecycleError) as exc:
            return {"ok": False, "error": str(exc)[:300]}
        prior = snapshot.get("prior_decision")
        if isinstance(prior, dict):
            if prior.get("decision") != decision or prior.get("actor") != actor:
                return {"ok": False, "error": "review_manager_hold_already_decided"}
            if prior.get("_applied_at"):
                public = {key: value for key, value in prior.items() if not key.startswith("_")}
                return {"ok": True, "idempotent": True, **public}
            receipt = {key: value for key, value in prior.items() if not key.startswith("_")}
            decision_id = canonical_digest(receipt)
            attempts = self._route_attempts(int(prior["chain_id"]), str(prior["lens"]))
            if not attempts:
                return {"ok": False, "error": "review_manager_hold_attempt_missing"}
            attempt = attempts[-1]
            if (
                int(attempt["attempt_index"]) != int(prior["attempt_index"])
                or str(attempt["state"]) != "retired"
                or str(attempt["failure_reason"]) != str(prior["prior_failure_reason"])
                or str(attempt["reviewer_task_id"]) != str(prior["reviewer_task_id"])
                or str(attempt["reviewer_request_id"]) != str(prior["reviewer_request_id"])
            ):
                return {"ok": False, "error": "review_manager_hold_transition_conflict"}
            snapshot = {
                "chain_id": int(prior["chain_id"]),
                "attempt": attempt,
                "prior_hold": str(prior["prior_hold"]),
            }
        else:
            attempt = snapshot["attempt"]
            hold = str(snapshot["prior_hold"])
            decided_at = (now or datetime.now(timezone.utc)).isoformat()
            receipt = {
                "schema_id": MANAGER_HOLD_DECISION_SCHEMA,
                "chain_id": int(snapshot["chain_id"]),
                "target_task_id": str(target_task_id),
                "target_request_id": str(target_request_id),
                "claim_epoch": str(claim_epoch),
                "candidate_sha256": str(candidate_sha256),
                "lens": str(lens),
                "attempt_index": int(attempt_index),
                "reviewer_task_id": str(reviewer_task_id),
                "reviewer_request_id": str(reviewer_request_id),
                "prior_hold": hold,
                "prior_failure_reason": str(attempt["failure_reason"]),
                "decision": decision,
                "actor": actor,
                "decided_at": decided_at,
            }
            decision_id = canonical_digest(receipt)

        hold = str(receipt["prior_hold"])
        status: Mapping[str, Any] | None = None
        if decision == "authorize_distinct_route_successor":
            if int(attempt_index) >= _MAX_ROUTE_ATTEMPTS:
                return {"ok": False, "error": "review_route_retries_exhausted:" + lens}
        elif decision == "callback_reconcile":
            if hold != terminal_failure_classification.ACTION_CALLBACK_RECONCILE:
                return {"ok": False, "error": "review_callback_hold_required"}
            if not reviewer_request_id:
                return {"ok": False, "error": "review_callback_evidence_unavailable"}
            status = self.manager.status(reviewer_request_id)
            if (
                not isinstance(status, Mapping)
                or not self._attempt_route_binding_matches(status, attempt)
                or str(status.get("state") or "") in _REVIEWER_RUNNING_STATES
                or mechanical_reviewer_failure_reason(status)
                or str(status.get("state") or "") != "review_ready"
            ):
                return {"ok": False, "error": "review_callback_evidence_unavailable"}
        else:
            if hold not in {
                terminal_failure_classification.ACTION_MANAGER_JUDGMENT_UNKNOWN,
                terminal_failure_classification.ACTION_CREDENTIAL_HOLD,
            }:
                return {"ok": False, "error": "review_existing_attempt_retry_not_allowed"}
            pre_provider_credential_hold = (
                hold == terminal_failure_classification.ACTION_CREDENTIAL_HOLD
                and not reviewer_request_id
                and _route_attempt_was_pre_provider_hold(attempt["failure_reason"])
            )
            if not pre_provider_credential_hold and (
                not reviewer_request_id or retry_terminal is None
            ):
                return {"ok": False, "error": "review_existing_attempt_retry_unavailable"}
            if not pre_provider_credential_hold:
                status = self.manager.status(reviewer_request_id)
                disposition = reviewer_terminal_disposition(status)
                if (
                    not isinstance(status, Mapping)
                    or not self._attempt_route_binding_matches(status, attempt)
                    or disposition.get("provider_launched") is not False
                ):
                    return {
                        "ok": False,
                        "error": "review_existing_attempt_was_provider_launched",
                    }

        # Persist the manager's exact intent BEFORE any external task-store
        # transition.  A crash after this point is retry-safe: the same call
        # reloads this receipt, the terminal retry is idempotent, and the route
        # CAS below either completes once or reports a real conflict.
        if not isinstance(prior, dict):
            receipt_sha256 = decision_id
            receipt_json = json.dumps(receipt, ensure_ascii=False, sort_keys=True)
            try:
                with closing(_side_table_connection(self.db_path)) as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(ROUTE_ATTEMPT_TABLE)
                    conn.execute(MANAGER_HOLD_DECISION_TABLE)
                    current = conn.execute(
                        "SELECT state,failure_reason,reviewer_task_id,reviewer_request_id "
                        "FROM review_orchestrator_route_attempts "
                        "WHERE chain_id=? AND lens=? AND attempt_index=?",
                        (int(snapshot["chain_id"]), lens, int(attempt_index)),
                    ).fetchone()
                    if current is None or (
                        str(current[0]) != "retired"
                        or str(current[1]) != str(attempt["failure_reason"])
                        or str(current[2]) != reviewer_task_id
                        or str(current[3]) != reviewer_request_id
                    ):
                        raise RuntimeError("review_manager_hold_transition_conflict")
                    conn.execute(
                        "INSERT INTO review_orchestrator_manager_hold_decisions "
                        "(decision_id,chain_id,target_task_id,target_request_id,claim_epoch,"
                        "candidate_sha256,lens,attempt_index,reviewer_task_id,"
                        "reviewer_request_id,prior_hold,prior_failure_reason,decision,actor,"
                        "decided_at,receipt_json,receipt_sha256) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            decision_id, int(snapshot["chain_id"]), target_task_id,
                            target_request_id, str(claim_epoch), candidate_sha256, lens,
                            int(attempt_index), reviewer_task_id, reviewer_request_id,
                            hold, str(attempt["failure_reason"]), decision, actor,
                            receipt["decided_at"], receipt_json, receipt_sha256,
                        ),
                    )
            except (RuntimeError, sqlite3.Error) as exc:
                return {"ok": False, "error": str(exc)[:300]}

        if decision == "authorize_distinct_route_successor":
            return {
                "ok": True,
                "state": "review_manager_hold_successor_authorized",
                "decision_id": decision_id,
                "receipt_sha256": decision_id,
                **receipt,
            }

        if decision == "retry_existing_attempt":
            if reviewer_request_id:
                assert retry_terminal is not None
                assert status is not None
                card = status.get("task_card")
                card = card if isinstance(card, Mapping) else {}
                retry_result = retry_terminal(
                    task_id=reviewer_task_id,
                    request_id=reviewer_request_id,
                    terminal_substatus=str(
                        card.get("terminal_substatus") or card.get("worker_status")
                        or status.get("state") or ""
                    ),
                    topic="quality_review",
                    reason="manager-authorized exact reviewer attempt recovery",
                )
                if (
                    not isinstance(retry_result, Mapping)
                    or retry_result.get("ok") is not True
                ):
                    return {
                        "ok": False,
                        "error": "review_existing_attempt_retry_failed",
                        "decision_id": decision_id,
                        "retry_result": dict(retry_result or {}),
                    }

        applied_at = datetime.now(timezone.utc).isoformat()
        try:
            with closing(_side_table_connection(self.db_path)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(ROUTE_ATTEMPT_TABLE)
                conn.execute(MANAGER_HOLD_DECISION_TABLE)
                current = conn.execute(
                    "SELECT state,failure_reason,reviewer_task_id,reviewer_request_id "
                    "FROM review_orchestrator_route_attempts "
                    "WHERE chain_id=? AND lens=? AND attempt_index=?",
                    (int(snapshot["chain_id"]), lens, int(attempt_index)),
                ).fetchone()
                if current is None or (
                    str(current[0]) != "retired"
                    or str(current[1]) != str(attempt["failure_reason"])
                    or str(current[2]) != reviewer_task_id
                    or str(current[3]) != reviewer_request_id
                ):
                    raise RuntimeError("review_manager_hold_transition_conflict")
                if decision == "callback_reconcile":
                    conn.execute(
                        "UPDATE review_orchestrator_route_attempts SET state='launched' "
                        "WHERE chain_id=? AND lens=? AND attempt_index=? AND state='retired'",
                        (int(snapshot["chain_id"]), lens, int(attempt_index)),
                    )
                elif decision == "retry_existing_attempt":
                    conn.execute(
                        "UPDATE review_orchestrator_route_attempts "
                        "SET state='planned',reviewer_request_id='' "
                        "WHERE chain_id=? AND lens=? AND attempt_index=? AND state='retired'",
                        (int(snapshot["chain_id"]), lens, int(attempt_index)),
                    )
                conn.execute(
                    "UPDATE review_orchestrator_manager_hold_decisions SET applied_at=? "
                    "WHERE decision_id=? AND applied_at=''",
                    (applied_at, decision_id),
                )
        except (RuntimeError, sqlite3.Error) as exc:
            return {"ok": False, "error": str(exc)[:300]}
        return {
            "ok": True,
            "state": "review_manager_hold_resolved",
            "decision_id": decision_id,
            "receipt_sha256": decision_id,
            **receipt,
        }

    def _stored_reproduction_receipt(
        self, request_id: str, reviewer_request_id: str, finding_id: str
    ) -> dict[str, Any] | None:
        """The reproduction receipt stored with this finding's current row.

        Offered to the reproduce callback, which reuses it only after verifying
        its signature and binding; any unreadable row simply offers nothing.
        """
        try:
            with closing(_side_table_connection(self.db_path, readonly=True)) as conn:
                row = conn.execute(
                    "SELECT receipt_json FROM review_orchestrator_finding_dispositions "
                    "WHERE target_request_id=? AND reviewer_request_id=? "
                    "AND finding_id=?",
                    (str(request_id), str(reviewer_request_id), str(finding_id)),
                ).fetchone()
            stored = json.loads(str(row[0])) if row is not None else None
        except Exception:  # noqa: BLE001 -- no table / no store offers nothing
            return None
        receipt = stored.get("reproduction_receipt") if isinstance(stored, dict) else None
        return dict(receipt) if isinstance(receipt, dict) else None

    def _current_finding_disposition(
        self, request_id: str, reviewer_request_id: str, finding_id: str
    ) -> str | None:
        """This finding's current stored disposition, whatever it is bound to.

        ``None`` only when there provably is no row: no store file, no table
        yet, or no row under the key :meth:`dispose_review_finding` writes. Any
        other failure raises, so a caller cannot mistake it for "undisposed".
        """
        if not Path(self.db_path).exists():
            return None
        with closing(_side_table_connection(self.db_path, readonly=True)) as conn:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='review_orchestrator_finding_dispositions'"
            ).fetchone()
            if table is None:
                return None
            row = conn.execute(
                "SELECT disposition FROM review_orchestrator_finding_dispositions "
                "WHERE target_request_id=? AND reviewer_request_id=? "
                "AND finding_id=?",
                (str(request_id), str(reviewer_request_id), str(finding_id)),
            ).fetchone()
        return None if row is None else str(row[0])

    def dispose_review_finding(
        self,
        *,
        task_id: str,
        request_id: str,
        reviewer_request_id: str,
        finding_id: str,
        disposition: str,
        counter_evidence: str,
        reason: str,
        actor: str,
        reviewer_receipt: Mapping[str, Any] | None,
        candidate_sha256: str,
        now: datetime | None = None,
        reproduce: Callable[..., Mapping[str, Any]] | None = None,
        debt_policy_refusal: str = "policy_off",
    ) -> dict[str, Any]:
        """Record one audited manager disposition of one non-blocking finding.

        ``reviewer_receipt`` and ``candidate_sha256`` are derived server-side by
        the caller from the verified reviewer receipt and the target's sealed
        terminal evidence -- never from manager arguments. An identical replay
        returns the stored receipt. A second disposition whose receipt differs is
        a re-disposition (NF-2026-01682): it passes every gate above unchanged,
        additionally needs a non-empty ``reason`` (otherwise
        ``review_finding_disposition_conflict``), and in one BEGIN IMMEDIATE
        transaction copies the superseded row verbatim into the append-only
        history table, then updates the current row to the new receipt, which
        names ``prior_disposition`` and ``supersedes_receipt_sha256``. Nothing
        here accepts a candidate or edits a reviewer report.

        ``reproduce`` (RM-2026-00083) is the coordinator's reproduction
        callback, see :func:`finding_reproduction.dispose_reproducer`. When it
        is given and the finding carries a parseable spec, its signed receipt
        is stored in this row: ``reproduced`` refuses a dismissal unless
        counter_evidence cites the contract exactly as a HIGH dismissal must
        (otherwise ``review_finding_reproduced_not_dismissable``, nothing
        stored; with a citation the row is ``manager_signed``) and raises a
        confirmation to ``evidence_level`` ``reproduced``;
        ``not_reproduced``/``pre_existing`` stand in for counter_evidence. The
        severity gates above apply unchanged. The stored receipt is offered
        back to the callback, so a replay never reruns the reproduction.

        ``debt`` (NF-2026-02834) keeps a LOW defect as recorded technical debt.
        ``debt_policy_refusal`` is the caller's
        :func:`quality_evidence.low_debt_policy_refusal` of the canonical
        repository: anything but ``""`` refuses, and so does the default.
        """
        if disposition not in FINDING_DISPOSITIONS:
            return {"ok": False, "error": "review_finding_disposition_invalid"}
        actor = str(actor or "").strip()
        if not actor or len(actor) > 240:
            return {"ok": False, "error": "review_finding_disposition_actor_invalid"}
        counter_evidence = str(counter_evidence or "")
        reason = str(reason or "")
        # Deferred only for a finding whose own reproduction is a spec, and only
        # with a ``reproduce`` callback: its receipt may stand in for
        # counter_evidence. Every other finding is refused here, as before.
        if (
            disposition == "dismissed"
            and not counter_evidence.strip()
            and not (
                reproduce is not None
                and _bound_finding_has_spec(reviewer_receipt, finding_id)
            )
        ):
            return {
                "ok": False,
                "error": "review_finding_disposition_counter_evidence_required",
            }
        if (
            len(counter_evidence) > MAX_FINDING_DISPOSITION_TEXT
            or len(reason) > MAX_FINDING_DISPOSITION_TEXT
        ):
            return {"ok": False, "error": "review_finding_disposition_text_too_long"}
        receipt_map = reviewer_receipt if isinstance(reviewer_receipt, Mapping) else {}
        target = receipt_map.get("target")
        reviewer = receipt_map.get("reviewer")
        report = receipt_map.get("report")
        if not (
            str(reviewer_request_id or "")
            and isinstance(target, Mapping)
            and isinstance(reviewer, Mapping)
            and isinstance(report, Mapping)
            and str(target.get("task_id") or "") == str(task_id)
            and str(target.get("request_id") or "") == str(request_id)
            and str(reviewer.get("request_id") or "") == str(reviewer_request_id)
        ):
            return {"ok": False, "error": "review_finding_disposition_reviewer_not_bound"}
        if not re.fullmatch(r"[0-9a-f]{64}", str(candidate_sha256 or "")):
            return {
                "ok": False,
                "error": "review_finding_disposition_candidate_unavailable",
            }
        lens = str(report.get("lens") or "")
        is_bare_finding_id = not str(finding_id).startswith("reviewer:")
        matches = _bound_findings(report, finding_id)
        if not matches:
            return {"ok": False, "error": "review_finding_disposition_finding_unknown"}
        if len(matches) > 1:
            # The fold never lifts an id that is not unique, so a receipt
            # naming one would bind to an arbitrary finding and lift nothing.
            return {"ok": False, "error": "review_finding_disposition_ambiguous"}
        finding = matches[0]
        if is_bare_finding_id:
            # The fold names each blocker reviewer:<lens>:<row id> and accept
            # lifts it by that name, so a disposition recorded from the bare
            # row id must store that same full form.
            finding_id = f"reviewer:{lens}:{str(finding.get('id') or '')}"
        severity = str(finding.get("severity") or "")
        if disposition == "debt":
            # NF-2026-02834: ahead of the blocking-severity gate, so every
            # refused debt disposition names the debt rule it broke.
            debt_refusal = debt_policy_refusal
            if not debt_refusal and severity != quality_evidence.SEVERITY_LOW:
                debt_refusal = "severity_not_low"
            if not debt_refusal and (
                finding.get("disposition", quality_evidence.FINDING_DISPOSITION_DEFECT)
                != quality_evidence.FINDING_DISPOSITION_DEFECT
            ):
                debt_refusal = "finding_not_a_defect"
            if not debt_refusal and not reason.strip():
                debt_refusal = "reason_required"
            if debt_refusal:
                return {
                    "ok": False,
                    "error": f"debt_disposition_not_allowed:{debt_refusal}",
                }
        contract_citations: list[str] = []
        # NF-2026-01105: a HIGH finding may be ``confirmed`` -- it stays a
        # blocker until a validated manager_correction repairs it in the same
        # accept. CRITICAL is refused for every disposition, exactly as before.
        if severity in quality_evidence.NON_DISMISSABLE_SEVERITIES or (
            severity in quality_evidence.BLOCKING_SEVERITIES
            and disposition not in {"dismissed", "confirmed"}
        ):
            return {
                "ok": False,
                "error": "review_finding_disposition_blocking_severity",
            }
        if (
            severity in quality_evidence.BLOCKING_SEVERITIES
            and disposition == "dismissed"
        ):
            contract_citations = _contract_citations(counter_evidence)
            if not contract_citations:
                return {
                    "ok": False,
                    "error": "review_finding_disposition_contract_citation_required",
                }
        finding_kind = finding.get(
            "disposition", quality_evidence.FINDING_DISPOSITION_DEFECT
        )
        if disposition == "dismissed" and not (
            (
                finding_kind == quality_evidence.FINDING_DISPOSITION_DEFECT
                and quality_evidence.finding_blocker_liftable(lens, severity)
            )
            or (
                finding_kind == quality_evidence.FINDING_DISPOSITION_PROCESS_LIMIT
                and lens
                in {quality_evidence.LENS_CORRECTNESS, quality_evidence.LENS_SECURITY}
            )
        ):
            # A defect finding is dismissable exactly when the accept fold can
            # lift it (NF-2026-01138: correctness/security at any severity, any
            # judgment lens at a blocking one), and a correctness/security
            # process_limit one is the blindness blocker (NF-2026-01762);
            # dismissing anything else would be a no-op receipt.
            return {"ok": False, "error": "review_finding_disposition_not_a_blocker"}
        # RM-2026-00083: a finding whose reproduction is an executable spec is
        # run by the coordinator before anything is recorded. Only past every
        # gate above, so a refused disposal never pays for a sandbox run.
        reproduction_receipt: dict[str, Any] | None = None
        cited_reproduced_dismissal = False
        spec_text = str(finding.get("reproduction") or "")
        if (
            reproduce is not None
            and finding_reproduction.parse_reproduction_spec(spec_text) is not None
        ):
            binding = {
                "finding_id": str(finding_id),
                "spec_text": spec_text,
                "candidate_sha256": str(candidate_sha256),
                "reviewer_receipt_sha256": canonical_digest(
                    json.loads(json.dumps(dict(receipt_map)))
                ),
            }
            try:
                reproduction_receipt = dict(
                    reproduce(
                        **binding,
                        stored=self._stored_reproduction_receipt(
                            request_id, reviewer_request_id, str(finding_id)
                        ),
                    )
                )
            except Exception as exc:  # noqa: BLE001 -- named, never recorded
                return {
                    "ok": False,
                    "error": f"review_finding_reproduction_failed:{exc}"[:300],
                }
            if not finding_reproduction.receipt_binds(reproduction_receipt, **binding):
                return {"ok": False, "error": "review_finding_reproduction_receipt_invalid"}
            if (
                disposition == "dismissed"
                and reproduction_receipt["classification"]
                == finding_reproduction.REPRODUCED
            ):
                # A reproduction proves only that the candidate differs from its
                # base as the reviewer asserted; the card may mandate exactly
                # that change. So it is dismissable only on a contract citation,
                # held to the HIGH rule (NF-2026-01838) and manager_signed.
                contract_citations = _contract_citations(counter_evidence)
                if not contract_citations:
                    return {
                        "ok": False,
                        "error": "review_finding_reproduced_not_dismissable",
                        "reproduction_receipt": reproduction_receipt,
                    }
                cited_reproduced_dismissal = True
        if reproduce is not None and disposition == "dismissed" and not counter_evidence.strip():
            # The check deferred from the top: only a counter-evidence receipt
            # stands in for the manager's own counter_evidence.
            if not finding_reproduction.is_counter_evidence(reproduction_receipt):
                return {
                    "ok": False,
                    "error": "review_finding_disposition_counter_evidence_required",
                }
            counter_evidence = (
                "coordinator reproduction receipt: "
                + str((reproduction_receipt or {}).get("classification"))
            )
        receipt = {
            "schema_id": FINDING_DISPOSITION_SCHEMA,
            "target_task_id": str(task_id),
            "target_request_id": str(request_id),
            "reviewer_task_id": str(reviewer.get("task_id") or ""),
            "reviewer_request_id": str(reviewer_request_id),
            "finding_id": str(finding_id),
            "lens": lens,
            "severity": severity,
            "disposition": disposition,
            "counter_evidence": counter_evidence,
            "reason": reason,
            "candidate_sha256": str(candidate_sha256),
            "reviewer_receipt_sha256": canonical_digest(
                json.loads(json.dumps(dict(receipt_map)))
            ),
            "actor": actor,
            "decided_at": (now or datetime.now(timezone.utc)).isoformat(),
        }
        if severity == quality_evidence.SEVERITY_HIGH or cited_reproduced_dismissal:
            receipt["manager_signed"] = True
            receipt["contract_citations"] = contract_citations
        if reproduction_receipt is not None:
            receipt["reproduction_receipt"] = reproduction_receipt
            if (
                disposition == "confirmed"
                and reproduction_receipt["classification"]
                == finding_reproduction.REPRODUCED
            ):
                receipt["evidence_level"] = str(EvidenceLevel.REPRODUCED)
        receipt_sha256 = canonical_digest(receipt)

        def _comparable(value: Mapping[str, Any]) -> dict[str, Any]:
            return {
                key: item
                for key, item in value.items()
                if key not in _FINDING_DISPOSITION_REPLAY_KEYS_IGNORED
            }

        refusal: dict[str, Any] | None = None
        replayed: tuple[dict[str, Any], str] | None = None
        try:
            with closing(_side_table_connection(self.db_path)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(FINDING_DISPOSITION_TABLE)
                existing = conn.execute(
                    "SELECT receipt_json,receipt_sha256 "
                    "FROM review_orchestrator_finding_dispositions "
                    "WHERE target_request_id=? AND reviewer_request_id=? "
                    "AND finding_id=?",
                    (str(request_id), str(reviewer_request_id), str(finding_id)),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO review_orchestrator_finding_dispositions "
                        "(receipt_sha256,target_task_id,target_request_id,"
                        "reviewer_request_id,finding_id,disposition,candidate_sha256,"
                        "reviewer_receipt_sha256,actor,decided_at,receipt_json) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            receipt_sha256, str(task_id), str(request_id),
                            str(reviewer_request_id), str(finding_id), disposition,
                            str(candidate_sha256), receipt["reviewer_receipt_sha256"],
                            actor, receipt["decided_at"],
                            json.dumps(receipt, ensure_ascii=False, sort_keys=True),
                        ),
                    )
                else:
                    prior_sha256 = str(existing[1])
                    try:
                        stored = json.loads(str(existing[0]))
                    except ValueError:
                        stored = None
                    if isinstance(stored, dict) and _comparable(stored) == _comparable(
                        receipt
                    ):
                        replayed = (stored, prior_sha256)
                    elif not isinstance(stored, dict) or not reason.strip():
                        # Never supersede a receipt nobody can read, and never
                        # without saying why (NF-2026-01682).
                        refusal = {
                            "ok": False,
                            "error": "review_finding_disposition_conflict",
                            "receipt_sha256": prior_sha256,
                            "detail": (
                                "redisposition_reason_required"
                                if isinstance(stored, dict)
                                else "stored_receipt_unreadable"
                            ),
                        }
                    else:
                        receipt = {
                            **receipt,
                            "prior_disposition": str(stored.get("disposition") or ""),
                            "supersedes_receipt_sha256": prior_sha256,
                        }
                        receipt_sha256 = canonical_digest(receipt)
                        conn.execute(FINDING_DISPOSITION_HISTORY_TABLE)
                        for guard in FINDING_DISPOSITION_HISTORY_GUARDS:
                            conn.execute(guard)
                        copied = conn.execute(
                            "INSERT INTO review_orchestrator_finding_disposition_history "
                            f"({_FINDING_DISPOSITION_COLUMNS},superseded_by_receipt_sha256) "
                            f"SELECT {_FINDING_DISPOSITION_COLUMNS},? "
                            "FROM review_orchestrator_finding_dispositions "
                            "WHERE receipt_sha256=?",
                            (receipt_sha256, prior_sha256),
                        ).rowcount
                        updated = conn.execute(
                            "UPDATE review_orchestrator_finding_dispositions SET "
                            "receipt_sha256=?,target_task_id=?,disposition=?,"
                            "candidate_sha256=?,reviewer_receipt_sha256=?,actor=?,"
                            "decided_at=?,receipt_json=? WHERE receipt_sha256=?",
                            (
                                receipt_sha256, str(task_id), disposition,
                                str(candidate_sha256), receipt["reviewer_receipt_sha256"],
                                actor, receipt["decided_at"],
                                json.dumps(receipt, ensure_ascii=False, sort_keys=True),
                                prior_sha256,
                            ),
                        ).rowcount
                        if copied != 1 or updated != 1:
                            # Raising rolls both back: a current row never
                            # changes without its superseded history row.
                            raise sqlite3.IntegrityError(
                                "review_finding_disposition_supersede_incomplete"
                            )
        except sqlite3.Error as exc:
            return {"ok": False, "error": str(exc)[:300]}
        if refusal is not None:
            return refusal
        if replayed is not None:
            return {
                "ok": True,
                "idempotent": True,
                "state": "review_finding_disposition_recorded",
                **replayed[0],
                "receipt_sha256": replayed[1],
            }
        return {
            "ok": True,
            "idempotent": False,
            "state": "review_finding_disposition_recorded",
            **receipt,
            "receipt_sha256": receipt_sha256,
        }

    def confirm_corrected_findings(
        self,
        *,
        task_id: str,
        request_id: str,
        findings: list[Mapping[str, Any]],
        actor: str,
        candidate_sha256: str,
    ) -> dict[str, Any]:
        """Confirm the undisposed findings a validated correction names (NF-2026-02821).

        Each ``findings`` entry carries ``finding_id``, ``reviewer_request_id``
        and the sealed ``reviewer_receipt``. Every one goes through
        :meth:`dispose_review_finding`, so no gate is bypassed; the first refusal
        stops the batch and is returned with the ``finding_id`` it refused. A
        replay is idempotent. Sequential on purpose: each call is its own write
        transaction on the one disposition table.

        The caller saw only dispositions bound to this candidate and receipt, so
        the CURRENT row is read here whatever it is bound to: a stored dismissal
        is refused ``finding_dismissed`` and never superseded from this implicit
        path, and a store that cannot be read is ``disposition_store_unreadable``.
        Every such guard runs before any write, so a refusal leaves no partial
        ``confirmed`` rows behind.
        """
        for entry in findings:
            finding_id = str(entry.get("finding_id") or "")
            try:
                stored = self._current_finding_disposition(
                    request_id, str(entry.get("reviewer_request_id") or ""), finding_id
                )
            except Exception:  # noqa: BLE001 -- unknown is never undisposed
                return {
                    "ok": False,
                    "error": "disposition_store_unreadable",
                    "finding_id": finding_id,
                }
            if stored == "dismissed":
                return {"ok": False, "error": "finding_dismissed", "finding_id": finding_id}
        for entry in findings:
            finding_id = str(entry.get("finding_id") or "")
            result = self.dispose_review_finding(
                task_id=task_id,
                request_id=request_id,
                reviewer_request_id=str(entry.get("reviewer_request_id") or ""),
                finding_id=finding_id,
                disposition="confirmed",
                counter_evidence="",
                reason=CORRECTION_CONFIRMATION_REASON,
                actor=actor,
                reviewer_receipt=entry.get("reviewer_receipt"),
                candidate_sha256=candidate_sha256,
            )
            if result.get("ok") is not True:
                return {
                    "ok": False,
                    "error": str(result.get("error") or "disposition_not_recorded"),
                    "finding_id": finding_id,
                }
        return {"ok": True}

    def record_accept_system_dispositions(
        self,
        *,
        task_id: str,
        request_id: str,
        candidate_sha256: str,
        accept_receipt_sha256: str,
        findings: list[Mapping[str, Any]],
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Record the system dispositions of one SUCCESSFUL accept (NF-2026-01828).

        Each ``findings`` entry names one finding of a verified reviewer report
        (``reviewer_task_id``, ``reviewer_request_id``,
        ``reviewer_receipt_sha256``, ``finding_id`` in its full
        ``reviewer:<lens>:<id>`` form, ``lens``, ``severity``) and says whether
        the accept's manager correction repaired it (``corrected``). All rows
        are written in one BEGIN IMMEDIATE transaction under actor
        ``system:accept``, bound to the candidate and to the accept receipt.

        A finding with no stored row gets ``accepted_nonblocking``. A finding
        whose stored row is a manager ``confirmed`` bound to this exact
        candidate and reviewer receipt, and which the correction repaired -- a
        confirmed HIGH one included (NF-2026-01105): ``validate_manager_correction``
        admitted that correction before the accept landed -- is
        superseded by ``fixed_by_correction`` through the same append-only
        history copy a manager re-disposition uses, so the manager's receipt is
        kept verbatim. Every other stored row -- a manager decision, or a system
        row from an earlier call -- is left untouched, which makes a replay a
        no-op.
        """
        if not re.fullmatch(r"[0-9a-f]{64}", str(candidate_sha256 or "")):
            return {"ok": False, "error": "system_disposition_candidate_unavailable"}
        if not re.fullmatch(r"[0-9a-f]{64}", str(accept_receipt_sha256 or "")):
            return {"ok": False, "error": "system_disposition_accept_receipt_invalid"}
        decided_at = (now or datetime.now(timezone.utc)).isoformat()
        counts = {name: 0 for name in sorted(SYSTEM_FINDING_DISPOSITIONS)}
        already_recorded = 0
        try:
            with closing(_side_table_connection(self.db_path)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(FINDING_DISPOSITION_TABLE)
                conn.execute(FINDING_DISPOSITION_HISTORY_TABLE)
                for guard in FINDING_DISPOSITION_HISTORY_GUARDS:
                    conn.execute(guard)
                for entry in findings:
                    reviewer_request_id = str(entry.get("reviewer_request_id") or "")
                    finding_id = str(entry.get("finding_id") or "")
                    reviewer_receipt_sha256 = str(
                        entry.get("reviewer_receipt_sha256") or ""
                    )
                    if not (
                        reviewer_request_id
                        and finding_id
                        and re.fullmatch(r"[0-9a-f]{64}", reviewer_receipt_sha256)
                    ):
                        raise sqlite3.IntegrityError(
                            "system_disposition_finding_unbound"
                        )
                    existing = conn.execute(
                        "SELECT receipt_json,receipt_sha256 "
                        "FROM review_orchestrator_finding_dispositions "
                        "WHERE target_request_id=? AND reviewer_request_id=? "
                        "AND finding_id=?",
                        (str(request_id), reviewer_request_id, finding_id),
                    ).fetchone()
                    stored: Any = None
                    if existing is not None:
                        try:
                            stored = json.loads(str(existing[0]))
                        except ValueError:
                            stored = None
                    supersedes = (
                        existing is not None
                        and bool(entry.get("corrected"))
                        and isinstance(stored, dict)
                        and stored.get("disposition") == "confirmed"
                        and stored.get("actor") != SYSTEM_ACCEPT_ACTOR
                        and stored.get("candidate_sha256") == str(candidate_sha256)
                        and stored.get("reviewer_receipt_sha256")
                        == reviewer_receipt_sha256
                    )
                    if existing is not None and not supersedes:
                        already_recorded += 1
                        continue
                    disposition = (
                        "fixed_by_correction" if supersedes else "accepted_nonblocking"
                    )
                    receipt: dict[str, Any] = {
                        "schema_id": FINDING_DISPOSITION_SCHEMA,
                        "target_task_id": str(task_id),
                        "target_request_id": str(request_id),
                        "reviewer_task_id": str(entry.get("reviewer_task_id") or ""),
                        "reviewer_request_id": reviewer_request_id,
                        "finding_id": finding_id,
                        "lens": str(entry.get("lens") or ""),
                        "severity": str(entry.get("severity") or ""),
                        "disposition": disposition,
                        "counter_evidence": "",
                        "reason": (
                            "repaired by the manager correction applied at accept"
                            if supersedes
                            else "left undecided at accept; non-blocking"
                        ),
                        "candidate_sha256": str(candidate_sha256),
                        "reviewer_receipt_sha256": reviewer_receipt_sha256,
                        "actor": SYSTEM_ACCEPT_ACTOR,
                        "accept_receipt_sha256": str(accept_receipt_sha256),
                        "decided_at": decided_at,
                    }
                    if supersedes:
                        receipt["prior_disposition"] = "confirmed"
                        receipt["supersedes_receipt_sha256"] = str(existing[1])
                    receipt_sha256 = canonical_digest(receipt)
                    receipt_json = json.dumps(
                        receipt, ensure_ascii=False, sort_keys=True
                    )
                    if supersedes:
                        copied = conn.execute(
                            "INSERT INTO review_orchestrator_finding_disposition_history "
                            f"({_FINDING_DISPOSITION_COLUMNS},superseded_by_receipt_sha256) "
                            f"SELECT {_FINDING_DISPOSITION_COLUMNS},? "
                            "FROM review_orchestrator_finding_dispositions "
                            "WHERE receipt_sha256=?",
                            (receipt_sha256, str(existing[1])),
                        ).rowcount
                        updated = conn.execute(
                            "UPDATE review_orchestrator_finding_dispositions SET "
                            "receipt_sha256=?,target_task_id=?,disposition=?,"
                            "candidate_sha256=?,reviewer_receipt_sha256=?,actor=?,"
                            "decided_at=?,receipt_json=? WHERE receipt_sha256=?",
                            (
                                receipt_sha256, str(task_id), disposition,
                                str(candidate_sha256), reviewer_receipt_sha256,
                                SYSTEM_ACCEPT_ACTOR, decided_at, receipt_json,
                                str(existing[1]),
                            ),
                        ).rowcount
                        if copied != 1 or updated != 1:
                            raise sqlite3.IntegrityError(
                                "review_finding_disposition_supersede_incomplete"
                            )
                    else:
                        conn.execute(
                            "INSERT INTO review_orchestrator_finding_dispositions "
                            "(receipt_sha256,target_task_id,target_request_id,"
                            "reviewer_request_id,finding_id,disposition,"
                            "candidate_sha256,reviewer_receipt_sha256,actor,"
                            "decided_at,receipt_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                receipt_sha256, str(task_id), str(request_id),
                                reviewer_request_id, finding_id, disposition,
                                str(candidate_sha256), reviewer_receipt_sha256,
                                SYSTEM_ACCEPT_ACTOR, decided_at, receipt_json,
                            ),
                        )
                    counts[disposition] += 1
        except sqlite3.Error as exc:
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "actor": SYSTEM_ACCEPT_ACTOR,
            "accept_receipt_sha256": str(accept_receipt_sha256),
            "candidate_sha256": str(candidate_sha256),
            "counts": counts,
            "already_recorded": already_recorded,
        }

    def review_finding_dispositions(
        self, *, task_id: str, request_id: str
    ) -> list[dict[str, Any]]:
        """Every stored disposition for one exact target request, read-only.

        A row whose receipt no longer hashes to its own ``receipt_sha256`` or
        names another target is dropped. Total: an unreadable store returns
        ``[]``, which can only leave a blocker standing, never lift one.
        """
        try:
            with closing(_side_table_connection(self.db_path, readonly=True)) as conn:
                rows = conn.execute(
                    "SELECT receipt_json,receipt_sha256 "
                    "FROM review_orchestrator_finding_dispositions "
                    "WHERE target_task_id=? AND target_request_id=? "
                    "ORDER BY reviewer_request_id,finding_id",
                    (str(task_id), str(request_id)),
                ).fetchall()
        except Exception:  # noqa: BLE001 -- no table / no store lifts nothing
            return []
        dispositions: list[dict[str, Any]] = []
        for raw_json, stored_sha256 in rows:
            try:
                receipt = json.loads(str(raw_json))
            except ValueError:
                continue
            if (
                not isinstance(receipt, dict)
                or canonical_digest(receipt) != str(stored_sha256)
                or str(receipt.get("target_task_id") or "") != str(task_id)
                or str(receipt.get("target_request_id") or "") != str(request_id)
            ):
                continue
            dispositions.append({**receipt, "receipt_sha256": str(stored_sha256)})
        return dispositions

    def _select_attempt_route(
        self,
        reviewer_task_id: str,
        lens: str,
        excluded: frozenset[tuple[str, str, str]],
        *,
        excluded_adapters: frozenset[str] = frozenset(),
        started_routes: tuple[tuple[str, str, str], ...] = (),
        excluded_models: frozenset[str] = frozenset(),
        capability_floor_strict: bool = False,
        candidate_profile: Mapping[str, Any] | None = None,
        proven_routes: frozenset[tuple[str, str, str]] = frozenset(),
    ) -> dict[str, Any]:
        if self.route_selector is select_reviewer_route:
            selected = select_reviewer_route(
                self.manager.repo, reviewer_task_id, lens,
                excluded_routes=excluded,
                excluded_adapters=excluded_adapters,
                started_routes=started_routes,
                excluded_models=excluded_models,
                capability_floor_strict=capability_floor_strict,
                candidate_profile=candidate_profile,
                # Passed only when non-empty: a fixed-signature stub never sees it.
                **({"proven_routes": proven_routes} if proven_routes else {}),
            )
        else:
            selected = self.route_selector(self.manager.repo, reviewer_task_id, lens)
        route: dict[str, Any] = {
            "runner": str(selected.get("runner") or ""),
            "adapter_id": str(selected.get("adapter_id") or ""),
            "model": str(selected.get("model") or ""),
        }
        identity = _review_route_identity(route)
        if not all(identity) or _manager_reserved_codex_route(route):
            raise RuntimeError("review_route_identity_invalid")
        if identity in excluded or route["adapter_id"] in excluded_adapters:
            raise ReviewRouteUnavailable(lens, [{
                **route,
                "skip": (
                    "excluded_route" if identity in excluded else "excluded_adapter"
                ),
            }])
        # NF-2026-01206: whatever selector chose it, a timeout fallback never
        # runs the timed-out model again.
        if _route_model_excluded(route, excluded_models):
            raise ReviewRouteUnavailable(lens, [{**route, "skip": "excluded_model"}])
        # NF-2026-02388: whatever selector chose it, an adapter the launcher
        # cannot pin is skipped with its reason here, never launched.
        unpinnable = reviewer_route_adapter_refusal(route)
        if unpinnable:
            raise ReviewRouteUnavailable(lens, [{**route, "skip": unpinnable}])
        fallback = selected.get("route_fallback")
        if isinstance(fallback, Mapping):
            route["route_fallback"] = dict(fallback)
        downgrade = selected.get("route_downgrade")
        if isinstance(downgrade, Mapping):
            route["route_downgrade"] = dict(downgrade)
        # NF-2026-01056: why a measured-zero-acceptance reviewer was passed over.
        demotions = selected.get("route_demotions")
        if isinstance(demotions, list) and demotions:
            route["route_demotions"] = [
                dict(row) for row in demotions[:_REVIEW_ROUTE_SKIP_LIMIT]
                if isinstance(row, Mapping)
            ]
        return route

    def _proven_routes(self) -> frozenset[tuple[str, str, str]]:
        """Reviewer routes that have launched on this host and never failed to start.

        NF-2026-03288. A route is proven when at least one of its recorded
        attempts reached a launched state with a bound reviewer request and no
        failure reason. Same readonly ledger, scan limit and fail-open reading
        as ``_started_routes``: an unreadable ledger proves nothing.
        """
        try:
            with closing(_side_table_connection(self.db_path, readonly=True)) as conn:
                rows = conn.execute(
                    "SELECT runner,adapter_id,model "
                    "FROM review_orchestrator_route_attempts "
                    "WHERE state='launched' AND reviewer_request_id<>'' "
                    "AND failure_reason='' ORDER BY rowid DESC LIMIT ?",
                    (_STARTED_ROUTE_SCAN_LIMIT,),
                ).fetchall()
        except (sqlite3.Error, OSError):
            return frozenset()
        return frozenset((str(runner), str(adapter_id), str(model)) for runner, adapter_id, model in rows)

    def _started_routes(self) -> tuple[tuple[str, str, str], ...]:
        """Reviewer routes with a recorded successful start on this host, best first.

        NF-2026-02356. A successful start is a route attempt whose launch bound
        a reviewer request and that did not later retire as never having
        started. The side table is this host's own launch ledger across every
        chain; the most recent ``_STARTED_ROUTE_SCAN_LIMIT`` rows are read and
        the result is ordered by start count, then identity, so selection is
        deterministic. An unreadable ledger yields no preference at all, which
        is exactly the selection that existed before.
        """
        try:
            # A plain read: no write lease, no write lock and no DDL. A missing
            # side table raises OperationalError, which is "no preference" below.
            with closing(_side_table_connection(self.db_path, readonly=True)) as conn:
                rows = conn.execute(
                    "SELECT runner,adapter_id,model,failure_reason "
                    "FROM review_orchestrator_route_attempts "
                    "WHERE reviewer_request_id<>'' ORDER BY rowid DESC LIMIT ?",
                    (_STARTED_ROUTE_SCAN_LIMIT,),
                ).fetchall()
        except (sqlite3.Error, OSError):
            return ()
        counts: dict[tuple[str, str, str], int] = {}
        for runner, adapter_id, model, failure_reason in rows:
            if _attempt_never_started(failure_reason):
                continue
            identity = (str(runner), str(adapter_id), str(model))
            counts[identity] = counts.get(identity, 0) + 1
        ranked = sorted(counts, key=lambda identity: (-counts[identity], identity))
        return tuple(ranked[:_REVIEW_ROUTE_SKIP_LIMIT])

    def _attempt_route_binding_matches(
        self, status: Mapping[str, Any], attempt: Mapping[str, Any]
    ) -> bool:
        """True only when a terminal status names THIS exact durable attempt.

        Request, reviewer task, runner and adapter must match byte for byte. A
        status that names anything else is evidence about a different process,
        and it may never retire this attempt or authorise a successor for it.

        The model must match too, but the two sides spell the SAME identity
        differently: the plan records the alias its route selection named,
        while the process reports the canonical model the launcher resolved.
        Live chains 906 and 916 stored ``opus`` against a status saying
        ``claude-opus-5`` for one identical request, task, runner and adapter,
        so every recovery pass refused its own reviewer as foreign evidence
        instead of reconciling it. Both sides are put through the one
        launch-time authority for that exact ``(runner, adapter)`` pair before
        they are compared; nothing else about the binding is relaxed.
        """
        runner = str(attempt.get("runner") or "")
        adapter_id = str(attempt.get("adapter_id") or "")
        return (
            str(status.get("request_id") or "")
            == str(attempt.get("reviewer_request_id") or "")
            and str(status.get("task_id") or "")
            == str(attempt.get("reviewer_task_id") or "")
            and str(status.get("runner") or "") == runner
            and str(status.get("adapter_id") or "") == adapter_id
            and _route_model_matches(
                runner, adapter_id,
                str(status.get("model") or ""), str(attempt.get("model") or ""),
            )
        )

    def _reconcile_launched_attempt(
        self, action: review_lifecycle.ReviewAction, attempt: Mapping[str, Any]
    ) -> list[dict[str, Any]] | None:
        """Retire a durably ``launched`` attempt whose exact process is terminal.

        A row saying ``launched`` is a claim about a process, not the process.
        When that process is already terminal -- ``launch_failed`` and
        ``finalize_failed`` are the two seen live -- relaunching it reconciles
        nothing, because the reviewer it names can never report; the attempt is
        simply handed back unchanged to every later pass, which is how a
        current candidate can sit on one lens for ever. Retire it to the same
        TYPED disposition the accept path records, and let the bounded retry
        policy below decide whether a successor is owed at all.

        Returns the refreshed attempt history once the attempt is retired, or
        ``None`` when it is still running, still unbound, or unreadable -- each
        of which stays reconcilable exactly as before.
        """
        request_id = str(attempt.get("reviewer_request_id") or "")
        if str(attempt.get("state") or "") != "launched" or not request_id:
            return None
        try:
            status = self.manager.status(request_id)
        except Exception:  # noqa: BLE001 -- an unreadable status stays retryable
            return None
        if not isinstance(status, Mapping):
            return None
        if str(status.get("state") or "") in _REVIEWER_RUNNING_STATES:
            return None
        route_failure = mechanical_reviewer_failure_reason(status)
        if not route_failure:
            # Terminal, but not mechanically so: the accept path owns reading
            # that reviewer's sealed report. Nothing is retired on a guess.
            return None
        if not self._attempt_route_binding_matches(status, attempt):
            raise RuntimeError(_TERMINAL_ROUTE_BINDING_INVALID)
        if self._rearm_infra_failed_attempt(action, attempt, status):
            return None  # NF-2026-03256: re-armed; the next pass relaunches this card
        dispatch = reviewer_recovery_dispatch(
            status, attempts_made=int(attempt["attempt_index"]),
        )
        retirement, dispatch = self._credential_failover(
            action, attempt, route_failure, dispatch,
        )
        retirement, dispatch = _mark_start_failure(
            attempt, status, retirement, dispatch,
        )
        if not dispatch.get("start_failure"):
            # A start failure excludes its own route; it never earns a
            # same-route successor.
            retirement, dispatch = _allow_same_route_successor(
                attempt, retirement, dispatch,
            )
        retirement = _mark_timeout_fallback(retirement, dispatch)
        if dispatch["route_hold"]:
            retirement = f"{retirement}{_ROUTE_HOLD_MARKER}{dispatch['action']}"
        if not self._retire_route_attempt(action, attempt, retirement):
            return None
        return self._route_attempts(action.chain_id, action.lens)

    def _existing_lens_reviewer(
        self, action: review_lifecycle.ReviewAction
    ) -> dict[str, str] | None:
        """A reviewer already bought for this chain's exact target and lens.

        Answered by the manager from its own ledger through
        :func:`existing_lens_reviewer`. A manager without the lookup, or one
        whose answer cannot be read, reports nothing and planning proceeds
        exactly as before; the launcher's reservation still refuses to spawn a
        live duplicate.
        """
        finder = getattr(self.manager, "existing_lens_reviewer", None)
        if not callable(finder):
            return None
        identity = action.descriptor["chain_identity"]
        try:
            found = finder(
                target_task_id=str(identity["target_task_id"]),
                target_request_id=str(identity["target_request_id"]),
                claim_epoch=str(identity["claim_epoch"]),
                lens=action.lens,
                # NF-2026-01102: a sealed reviewer is adopted only for these bytes.
                candidate_sha256=str(identity.get("candidate_sha256") or ""),
            )
        except Exception:  # noqa: BLE001 -- an unreadable lookup plans normally
            return None
        if not isinstance(found, Mapping):
            return None
        found = {key: str(found.get(key) or "") for key in (
            "task_id", "request_id", "runner", "adapter_id", "model", "state",
        )}
        if not all(found[key] for key in ("task_id", "request_id", "runner", "adapter_id")):
            return None
        return found

    def _adopt_existing_lens_reviewer(
        self,
        action: review_lifecycle.ReviewAction,
        attempts: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Bind an already-bought reviewer as this lens's next attempt.

        The adopted attempt is durably ``launched`` on the existing request, so
        the accept path polls and binds that reviewer's sealed verdict exactly
        as it would a chain child's, and no provider is launched for it.
        """
        found = self._existing_lens_reviewer(action)
        if found is None or any(
            str(row["reviewer_task_id"]) == found["task_id"] for row in attempts
        ):
            return None
        attempt_index = len(attempts) + 1
        with closing(_side_table_connection(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(ROUTE_ATTEMPT_TABLE)
            conn.execute(
                "INSERT OR IGNORE INTO review_orchestrator_route_attempts "
                "(chain_id,lens,attempt_index,reviewer_task_id,reviewer_request_id,"
                "runner,adapter_id,model,state) VALUES (?,?,?,?,?,?,?,?,'launched')",
                (
                    int(action.chain_id), action.lens, attempt_index,
                    found["task_id"], found["request_id"], found["runner"],
                    found["adapter_id"], found["model"],
                ),
            )
        planned = self._route_attempts(action.chain_id, action.lens)
        if (
            not planned
            or int(planned[-1]["attempt_index"]) != attempt_index
            or str(planned[-1]["reviewer_task_id"]) != found["task_id"]
        ):
            raise RuntimeError("review_route_attempt_plan_conflict")
        return planned[-1]

    def _is_adopted_attempt(
        self, action: review_lifecycle.ReviewAction, attempt: Mapping[str, Any]
    ) -> bool:
        """Whether a durably launched attempt names a reviewer this chain did not mint."""
        if str(attempt.get("state") or "") != "launched" or not str(
            attempt.get("reviewer_request_id") or ""
        ):
            return False
        canonical = self._reviewer_task_id(
            action.descriptor["chain_identity"], action.lens,
            attempt_index=int(attempt["attempt_index"]),
        )
        return str(attempt.get("reviewer_task_id") or "") != canonical

    def _candidate_profile(
        self, identity: Mapping[str, Any] | None
    ) -> dict[str, Any] | None:
        """The target's risk and size for routing; ``None`` for an injected selector."""
        if identity is None or self.route_selector is not select_reviewer_route:
            return None
        try:
            card = self.manager.status(str(identity["target_request_id"])).get("task_card")
        except Exception:  # noqa: BLE001 -- unreadable is unknown, which routes strong
            card = None
        return candidate_review_profile(self.manager.repo, card)

    def _route_downgrade_fields(
        self, action: review_lifecycle.ReviewAction, attempt: Mapping[str, Any]
    ) -> dict[str, Any]:
        """``{"route_downgrade": ...}`` when this cheapest-tier attempt recorded one."""
        if not _route_cheapest_tier(attempt):
            return {}
        try:
            with closing(_side_table_connection(self.db_path, readonly=True)) as conn:
                row = conn.execute(
                    "SELECT downgrade_json FROM review_orchestrator_route_downgrades "
                    "WHERE chain_id=? AND lens=? AND attempt_index=? "
                    "AND reviewer_task_id=?",
                    (
                        int(action.chain_id), action.lens,
                        int(attempt["attempt_index"]),
                        str(attempt["reviewer_task_id"]),
                    ),
                ).fetchone()
            downgrade = json.loads(str(row[0])) if row else None
        except (sqlite3.Error, OSError, ValueError):  # no table: none was recorded
            return {}
        return {"route_downgrade": downgrade} if isinstance(downgrade, dict) else {}

    def _select_successor_route(
        self,
        reviewer_task_id: str,
        lens: str,
        attempts: Iterable[Mapping[str, Any]],
        *,
        started_routes: tuple[tuple[str, str, str], ...] = (),
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """The next route for a lens given its attempts -- the ONE selection.

        Shared by ``_plan_route_attempt`` and ``_successor_route_selectable`` so
        a could-not-inspect retirement only commits when the planner will find
        the same successor. NF-2026-01620: a could-not-inspect retirement first
        excludes its whole adapter. NF-2026-01096: when that leaves no route
        (``review_route_unavailable``), a HUB-MEASURED could-not-inspect
        retirement falls back to excluding only its exact route, so the next
        ranked route on the same adapter (another model) is chosen; a report-side
        could-not-inspect and every other adapter-wide reason still exclude their
        adapter. Any other refusal propagates unchanged.
        """
        rows = list(attempts)
        excluded, excluded_adapters = _route_attempt_exclusions(rows)
        # NF-2026-01206: a timeout fallback also excludes the timed-out MODEL
        # on every adapter, and never falls back below the capability floor.
        timed_out = _timeout_failed_route(rows)
        floor: dict[str, Any] = {
            "excluded_models": _timeout_excluded_models(timed_out),
            "capability_floor_strict": timed_out is not None,
        }
        # NF-2026-03288: proven routes are read on every selection, the first
        # attempt of a lens included, not only on a retry.
        floor["proven_routes"] = self._proven_routes()
        # NF-2026-01202: the candidate's size and risk, read once per selection.
        profile = self._candidate_profile(target)
        if profile is not None:
            floor["candidate_profile"] = profile

        def _pick(extra_adapters: frozenset[str]) -> dict[str, Any]:
            try:
                return self._select_attempt_route(
                    reviewer_task_id, lens, excluded,
                    excluded_adapters=excluded_adapters | extra_adapters,
                    started_routes=started_routes,
                    **floor,
                )
            except RuntimeError as exc:
                if not str(exc).startswith("review_route_unavailable:"):
                    raise
                _same, narrowed_adapters = _route_attempt_exclusions(
                    rows, could_not_inspect_adapter_wide=False
                )
                if narrowed_adapters == excluded_adapters:
                    raise
                return self._select_attempt_route(
                    reviewer_task_id, lens, excluded,
                    excluded_adapters=narrowed_adapters | extra_adapters,
                    started_routes=started_routes,
                    **floor,
                )

        # NF-2026-00974: the FIRST (and every) selection skips adapters whose
        # provider just failed authentication, as the fallback hop already does.
        # When that leaves no route the unrestricted selection runs instead.
        auth_adapters = _recent_auth_failed_adapters(self.manager)
        if auth_adapters:
            try:
                return _with_timeout_fallback(_pick(auth_adapters), timed_out)
            except RuntimeError as exc:
                if not str(exc).startswith("review_route_unavailable:"):
                    raise
        return _with_timeout_fallback(_pick(frozenset()), timed_out)

    def _plan_route_attempt(
        self, action: review_lifecycle.ReviewAction
    ) -> dict[str, Any]:
        """Bind a distinct reviewer task and route before any external launch."""
        attempts = self._route_attempts(action.chain_id, action.lens)
        if attempts and attempts[-1]["state"] != "retired":
            reconciled = self._reconcile_launched_attempt(action, attempts[-1])
            if reconciled is None:
                return attempts[-1]
            attempts = reconciled
        held = route_attempt_hold(attempts[-1]["failure_reason"]) if attempts else ""
        manager_authorization = (
            self._authorized_successor_decision(action, attempts[-1])
            if held and attempts
            else None
        )
        if held:
            # The typed disposition of the last attempt says no reviewer route
            # can settle this. Planning one anyway is the blind relaunch -- it
            # just spends the next pass's provider instead of this one's.
            if manager_authorization is None:
                raise RuntimeError("review_route_hold:" + held)
        # NF-2026-01064: a reviewer already queued, running or sealed for this
        # exact target request, claim epoch and lens -- typically one a manager
        # launched by hand -- is bound instead of buying a duplicate. Adoption
        # must pass the hold gate like any other attempt, but it is checked
        # before the ceiling: binding it spends nothing.
        adopted = self._adopt_existing_lens_reviewer(action, attempts)
        if adopted is not None:
            return adopted
        if (
            _spent_route_attempts(attempts) >= _MAX_ROUTE_ATTEMPTS
            or len(attempts) >= _MAX_ROUTE_ATTEMPTS + _MAX_START_FAILURE_SLOTS
        ):
            # The NF847 ceiling, stated once where the spend actually happens.
            # Every caller turns a ``review_route_`` failure into a durable
            # deferral, so an exhausted lens waits on a named reason instead of
            # quietly planning a third route the policy never authorised.
            # NF-2026-02356: a successor that never started a provider does not
            # spend a slot, but the absolute row count still bounds the lens.
            raise RuntimeError("review_route_retries_exhausted:" + action.lens)
        attempt_index = len(attempts) + 1
        identity = action.descriptor["chain_identity"]
        reviewer_task_id = self._reviewer_task_id(
            identity, action.lens, attempt_index=attempt_index
        )
        # The could-not-inspect successor check shares this exact selection.
        try:
            route = self._select_successor_route(
                reviewer_task_id, action.lens, attempts,
                started_routes=self._started_routes() if attempts else (),
                target=identity,
            )
        except ReviewRouteUnavailable as exc:
            # NF-2026-02359: a distinct route is still preferred, but a reviewer
            # retired on a transient or credential-reset signature may take its
            # own route again when no other one exists. The successor is a new
            # attempt -- new reviewer task, new request -- inside the same ceiling.
            same_route = _same_route_successor(attempts)
            if same_route is None:
                raise
            route = same_route
            signals = reviewer_floor_signals(self._candidate_profile(identity))
            if signals and _route_cheapest_tier(route):
                route = {
                    **route,
                    "route_downgrade": _reviewer_downgrade(signals, exc.skipped),
                }
        with closing(_side_table_connection(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(ROUTE_ATTEMPT_TABLE)
            conn.execute(MANAGER_HOLD_DECISION_TABLE)
            conn.execute(
                "INSERT OR IGNORE INTO review_orchestrator_route_attempts "
                "(chain_id,lens,attempt_index,reviewer_task_id,runner,adapter_id,"
                "model,state) VALUES (?,?,?,?,?,?,?,'planned')",
                (
                    int(action.chain_id), action.lens, attempt_index,
                    reviewer_task_id, route["runner"], route["adapter_id"],
                    route["model"],
                ),
            )
            if route.get("route_downgrade"):
                # NF-2026-01202: the forced downgrade, keyed by the reviewer task.
                conn.execute(ROUTE_DOWNGRADE_TABLE)
                conn.execute(
                    "INSERT OR IGNORE INTO review_orchestrator_route_downgrades "
                    "(chain_id,lens,attempt_index,reviewer_task_id,downgrade_json) "
                    "VALUES (?,?,?,?,?)",
                    (
                        int(action.chain_id), action.lens, attempt_index,
                        reviewer_task_id,
                        json.dumps(route["route_downgrade"], sort_keys=True),
                    ),
                )
            if route.get("route_fallback"):
                conn.execute(ROUTE_FALLBACK_TABLE)
                conn.execute(
                    "INSERT OR IGNORE INTO review_orchestrator_route_fallbacks "
                    "(chain_id,lens,attempt_index,fallback_json) VALUES (?,?,?,?)",
                    (
                        int(action.chain_id), action.lens, attempt_index,
                        json.dumps(route["route_fallback"], sort_keys=True),
                    ),
                )
            if manager_authorization is not None:
                conn.execute(
                    "UPDATE review_orchestrator_manager_hold_decisions "
                    "SET applied_at=? WHERE decision_id=? AND applied_at=''",
                    (
                        datetime.now(timezone.utc).isoformat(),
                        canonical_digest({
                            key: value for key, value in manager_authorization.items()
                            if not key.startswith("_")
                        }),
                    ),
                )
        planned = self._route_attempts(action.chain_id, action.lens)
        if not planned or int(planned[-1]["attempt_index"]) != attempt_index:
            raise RuntimeError("review_route_attempt_plan_conflict")
        return planned[-1]

    def _plan_deferrable_route_attempt(
        self, action: review_lifecycle.ReviewAction
    ) -> dict[str, Any]:
        """Plan the next attempt, deferring on any typed route refusal.

        A hold, an unavailable route and a spent retry ceiling are all states
        the chain WAITS in, never states it fails in: each raises a
        ``review_route_`` refusal that the drain records as one durable
        deferred-wait and re-reads on the next pass.
        """
        try:
            return self._plan_route_attempt(action)
        except RuntimeError as exc:
            if str(exc).startswith("review_route_"):
                raise _DeferredLaunch(
                    str(exc), {"outcome": "deferred", "reason": str(exc)},
                    route_skips=_exception_route_skips(exc),
                ) from exc
            raise

    def _successor_route_selectable(
        self,
        action: review_lifecycle.ReviewAction,
        attempt: Mapping[str, Any],
        *,
        retirement: str = _COULD_NOT_INSPECT_RETIREMENT,
    ) -> bool:
        """Whether a route is left once ``attempt`` retires with ``retirement``.

        NF-2026-01620: answered BEFORE that retirement commits, and with no side
        effect -- the exclusions ``_plan_route_attempt`` derives from the retired
        row, put to the same selector, nothing written. Only
        ``review_route_unavailable`` means no route is left. Any other typed
        refusal (storage, model settings) is a state this pass cannot settle, so
        the lens waits on it with the attempt unretired and asks again.
        """
        retiring = {
            **attempt, "state": "retired",
            "failure_reason": retirement,
        }
        attempts = [
            row for row in self._route_attempts(action.chain_id, action.lens)
            if int(row["attempt_index"]) != int(attempt["attempt_index"])
        ] + [retiring]
        # NF-2026-01096: the planner's own selection, fallback included.
        try:
            self._select_successor_route(
                self._reviewer_task_id(
                    action.descriptor["chain_identity"], action.lens,
                    attempt_index=len(attempts) + 1,
                ),
                action.lens, attempts,
                started_routes=self._started_routes(),
                target=action.descriptor["chain_identity"],
            )
        except RuntimeError as exc:
            if str(exc).startswith("review_route_unavailable:"):
                return False
            if str(exc).startswith("review_route_"):
                raise _DeferredLaunch(
                    str(exc), {"outcome": "deferred", "reason": str(exc)},
                ) from exc
            raise
        return True

    def _bind_route_attempt_request(
        self, action: review_lifecycle.ReviewAction, attempt: Mapping[str, Any], request_id: str
    ) -> bool:
        """Persist the acknowledged request; false leaves the action retryable."""
        try:
            with closing(_side_table_connection(self.db_path)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(ROUTE_ATTEMPT_TABLE)
                conn.execute(
                    "UPDATE review_orchestrator_route_attempts "
                    "SET reviewer_request_id=?,state='launched',"
                    "failure_reason=CASE WHEN failure_reason LIKE ? THEN '' "
                    "ELSE failure_reason END "
                    "WHERE chain_id=? AND lens=? AND attempt_index=? "
                    "AND state IN ('planned','launched') "
                    "AND reviewer_request_id IN ('',?)",
                    (
                        request_id,
                        reviewer_launch_refusal.LAUNCH_EXCEPTION_PREFIX + ":%",
                        int(action.chain_id), action.lens,
                        int(attempt["attempt_index"]), request_id,
                    ),
                )
                row = conn.execute(
                    "SELECT reviewer_request_id,state FROM review_orchestrator_route_attempts "
                    "WHERE chain_id=? AND lens=? AND attempt_index=?",
                    (int(action.chain_id), action.lens, int(attempt["attempt_index"])),
                ).fetchone()
            return row is not None and row[0] == request_id and row[1] == "launched"
        except Exception:  # noqa: BLE001 -- an acknowledged launch stays retryable
            return False

    def _adopt_reused_launch(
        self,
        action: review_lifecycle.ReviewAction,
        attempt: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Rebind a planned attempt to the live reviewer the launcher reused.

        The launcher's reservation found another live reviewer for this exact
        target and lens and returned its receipt instead of spawning. The
        planned attempt now names that reviewer; ``None`` keeps the action
        retryable when the rebinding is not durable yet.
        """
        task_id = str(result.get("task_id") or "")
        request_id = str(result.get("request_id") or "")
        route = (
            str(result.get("runner") or attempt["runner"]),
            str(result.get("adapter_id") or attempt["adapter_id"]),
            str(result.get("model") or attempt["model"]),
        )
        if not task_id or not request_id:
            raise RuntimeError("reviewer_launch_identity_invalid")
        try:
            with closing(_side_table_connection(self.db_path)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(ROUTE_ATTEMPT_TABLE)
                conn.execute(
                    "UPDATE review_orchestrator_route_attempts "
                    "SET reviewer_task_id=?,reviewer_request_id=?,runner=?,"
                    "adapter_id=?,model=?,state='launched' "
                    "WHERE chain_id=? AND lens=? AND attempt_index=? "
                    "AND state='planned' AND reviewer_request_id=''",
                    (
                        task_id, request_id, *route, int(action.chain_id),
                        action.lens, int(attempt["attempt_index"]),
                    ),
                )
        except Exception:  # noqa: BLE001 -- the reused reviewer stays reconcilable
            return None
        rows = [
            row for row in self._route_attempts(action.chain_id, action.lens)
            if int(row["attempt_index"]) == int(attempt["attempt_index"])
        ]
        if (
            not rows
            or str(rows[0]["reviewer_task_id"]) != task_id
            or str(rows[0]["reviewer_request_id"]) != request_id
            or rows[0]["state"] != "launched"
        ):
            return None
        return rows[0]

    def _launch_route_attempt(
        self, action: review_lifecycle.ReviewAction, attempt: Mapping[str, Any],
        *, hedge_incumbent_request_id: str = "",
    ) -> dict[str, Any] | None:
        """Launch or reconcile one pre-bound attempt without duplicating its provider."""
        identity = action.descriptor["chain_identity"]
        if self._is_adopted_attempt(action, attempt):
            # An adopted reviewer was bought elsewhere and is already bound to
            # its own request. Launching it again under this chain would be the
            # duplicate NF-2026-01064 removed; the accept path reads it instead.
            return {
                "ok": True,
                "request_id": str(attempt["reviewer_request_id"]),
                "task_id": str(attempt["reviewer_task_id"]),
                "runner": str(attempt["runner"]),
                "adapter_id": str(attempt["adapter_id"]),
                "model": str(attempt["model"]),
                "state": "adopted",
                "adopted_existing_reviewer": True,
            }
        # An attempt with no bound request has started no reviewer yet; only
        # such a launch is gated, a bound one is reconciled as before.
        unbound = not str(attempt.get("reviewer_request_id") or "")
        if unbound:
            # NF-2026-02388: every automatic launch -- first attempt, successor,
            # hedge -- passes here. A target that is no longer review_ready at
            # this chain's claim epoch (rejected, superseded, unreadable) gets
            # no reviewer; the action waits on the named reason instead.
            left = self._target_not_review_ready(identity)
            if left:
                raise _DeferredLaunch(left, {"outcome": "deferred", "reason": left})
            unpinnable = reviewer_route_adapter_refusal(attempt)
            if unpinnable:
                # Skipped before any process starts, with its reason recorded on
                # the attempt. A start failure excludes this exact route and
                # spends no NF847 slot, so the successor plans the next route.
                retirement = unpinnable + _START_FAILED_MARKER
                if not self._retire_route_attempt(action, attempt, retirement):
                    return None
                return {
                    "_route_terminal_failure": retirement,
                    "_route_dispatch": _start_failure_dispatch(),
                }
        try:
            result = self.manager.launch_quality_reviewer(
                target_request_id=str(identity["target_request_id"]),
                target_task_id=str(identity["target_task_id"]),
                reviewer_task_id=str(attempt["reviewer_task_id"]),
                runner=str(attempt["runner"]),
                adapter_id=str(attempt["adapter_id"]),
                model=str(attempt["model"]),
                lens=action.lens,
                # Seal the epoch that commissioned this review, not whatever
                # the target card carries by the time the launcher reads it.
                target_claim_epoch=(
                    "" if identity.get("claim_epoch") is None
                    else str(identity["claim_epoch"])
                ),
                **({"hedge_incumbent_request_id": hedge_incumbent_request_id}
                   if hedge_incumbent_request_id else {}),
                # NF-2026-01202: only a recorded forced downgrade is sent.
                **self._route_downgrade_fields(action, attempt),
            )
        except Exception as exc:  # noqa: BLE001 -- reconcile the pre-bound task on retry
            exception_reason = reviewer_launch_refusal.launch_exception_reason(exc)
            # The exception reason goes through the SAME typed vocabulary the
            # synchronous refusal path uses: a credential, dependency, route,
            # capacity, account-limit or retained-recovery hold named by it is
            # a cause a second route cannot fix, so it never retires as a start
            # failure and keeps the old reconcile behaviour below.
            exception_receipt = {"ok": False, "error": exception_reason}
            if (
                _successor_launch_raised_again(attempt)
                and not reviewer_route_account_limited(exception_reason)
                and _reviewer_start_failure(
                    exception_receipt,
                    reviewer_recovery_dispatch(
                        exception_receipt, attempts_made=int(attempt["attempt_index"]),
                    ),
                )
            ):
                # NF-2026-02356: the SAME pre-bound successor raised on a
                # second launch with no request ever bound -- the first retry
                # was its reconcile chance. It never started a provider, so it
                # retires as a start failure and the next route is planned.
                retirement = exception_reason + _START_FAILED_MARKER
                if not self._retire_route_attempt(action, attempt, retirement):
                    return None
                return {
                    "_route_terminal_failure": retirement,
                    "_route_dispatch": _start_failure_dispatch(),
                }
            self._note_route_attempt_launch_fault(action, attempt, exc)
            return None
        if isinstance(result, Mapping) and result.get("ok") is False:
            # NF-2026-03184: a full host (concurrency, memory, provider limit,
            # unproven ledger snapshot) is refused before any reviewer card or
            # reservation row exists, so it says nothing about this route. The
            # planned attempt stays as it is and a later pass launches it.
            refusal = str(result.get("error") or "")
            if _is_capacity_refusal(refusal):
                raise _DeferredLaunch(
                    refusal, {"outcome": "deferred", "reason": refusal},
                )
        route_failure = mechanical_reviewer_failure_reason(
            result
        ) or _bare_start_refusal_reason(attempt, result)
        if route_failure:
            # A synchronous terminal receipt still belongs to the exact route
            # just invoked.  Validate any identity fields it supplies before
            # retiring that durable attempt; an omitted field is legitimate
            # when the provider rejected before allocating a request.
            #
            # A reconciling launch returns the LAUNCHER's receipt, whose model is
            # the canonical name that launch resolved while the durable attempt
            # holds its route's alias (chains 906 and 916): the model goes
            # through the shared rule and every other field stays exact.
            exact = {
                "task_id": str(attempt["reviewer_task_id"]),
                "runner": str(attempt["runner"]),
                "adapter_id": str(attempt["adapter_id"]),
            }
            reported_model = str(result.get("model") or "")
            if any(
                str(result.get(key) or "") not in {"", value}
                for key, value in exact.items()
            ) or (
                reported_model
                and not _route_model_matches(
                    str(attempt["runner"]), str(attempt["adapter_id"]),
                    reported_model, str(attempt["model"]),
                )
            ):
                raise RuntimeError("reviewer_launch_terminal_identity_invalid")
            # The typed dispatch is computed off this exact synchronous receipt, so
            # the successor decision below and every later pass (which reads the
            # hold back out of the durable retirement reason) share one disposition.
            dispatch = reviewer_recovery_dispatch(
                result, attempts_made=int(attempt["attempt_index"]),
            )
            # NF-2026-02086: a launch-class failure names its adapter and request.
            retirement = reviewer_launch_refusal.launch_failure_skip_reason(
                route_failure, result, str(attempt["adapter_id"]),
            )
            retirement, dispatch = self._credential_failover(
                action, attempt, retirement, dispatch,
            )
            retirement, dispatch = _mark_start_failure(
                attempt, result, retirement, dispatch,
            )
            retirement = _mark_timeout_fallback(retirement, dispatch)
            pre_provider_credential_hold = (
                dispatch["action"]
                == terminal_failure_classification.ACTION_CREDENTIAL_HOLD
                and dispatch["disposition"].get("provider_launched") is False
                and result.get("provider_launched") is False
            )
            if pre_provider_credential_hold:
                # The route identity is already bound, but no provider process
                # spent this slot. Keep that fact beside the durable hold so an
                # audited manager can re-arm this exact attempt, never attempt 3.
                retirement += _PRE_PROVIDER_HOLD_MARKER
            if dispatch["route_hold"]:
                retirement = f"{retirement}{_ROUTE_HOLD_MARKER}{dispatch['action']}"
            if not self._retire_route_attempt(action, attempt, retirement):
                return None
            return {
                "_route_terminal_failure": retirement,
                "_route_dispatch": dispatch,
            }
        self._require_ok(result, "reviewer_launch_failed")
        if result.get("reused_existing_reviewer") is True and str(
            result.get("task_id") or ""
        ) != str(attempt["reviewer_task_id"]):
            # The reservation found another live reviewer for this exact
            # target and lens and handed back its receipt instead of spawning.
            adopted = self._adopt_reused_launch(action, attempt, result)
            if adopted is None:
                return None
            return {**result, "_adopted_attempt": adopted}
        request_id = str(result.get("request_id") or "")
        if (
            not request_id
            or str(result.get("task_id") or attempt["reviewer_task_id"])
            != str(attempt["reviewer_task_id"])
        ):
            raise RuntimeError("reviewer_launch_identity_invalid")
        bound = self._bind_route_attempt_request(action, attempt, request_id)
        if unbound:
            # NF-2026-02388: a reject/supersede that landed while this reviewer
            # was being reserved can sweep before its row existed. Re-read the
            # target AFTER the launch: either the reject's cancel sweep saw this
            # reviewer, or this read sees the reject and cancels. It runs even
            # when the bind is not durable: a retry of a still-unbound attempt
            # meets the pre-launch gate, which defers before it could reconcile
            # this reviewer, so this is the one place it can be cancelled. When
            # the bind landed, a reviewer whose cancel fails stays tracked by the
            # bound-attempt path. The pre-launch gate passed, so an unreadable
            # re-read is not evidence of a reject: no cancel.
            left = self._target_not_review_ready(identity)
            if left.startswith("target_status_unavailable:"):
                left = ""
            if left:
                cancelled = self._cancel_orphaned_reviewer(request_id)
                raise _DeferredLaunch(left, {
                    "outcome": "deferred", "reason": left,
                    "cancelled_reviewer_request_id": request_id,
                    "cancel_state": cancelled,
                })
        if not bound:
            # The external launch is acknowledged but its request binding is
            # not durable yet. Keep this action pending: the pre-bound task and
            # route make the retry reconcile the same ProcessManager attempt.
            return None
        return result

    def _launch_with_successor(
        self, action: review_lifecycle.ReviewAction, attempt: Mapping[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Launch an attempt, advancing once when the TYPED action allows it.

        The successor launch is no longer automatic. It happens only when the
        canonical disposition says this was a provider-asserted route failure,
        or a credential scoped to this one adapter (an expired editor-hosted
        token cannot stop a different adapter), and the single bounded
        distinct-route retry is still unspent. A quota wall, an exhausted
        balance, a missing dependency, a finalizer race, a candidate defect and
        an unestablished cause each leave the retired attempt where it is for a
        manager or a hold to settle -- none of them can be fixed by spending a
        second reviewer on a different model.
        """
        current = dict(attempt)
        for launch_index in range(2):
            result = self._launch_route_attempt(action, current)
            if result is None:
                return None
            if "_route_terminal_failure" not in result:
                adopted = result.pop("_adopted_attempt", None)
                return (dict(adopted) if adopted is not None else current), result
            if launch_index:
                # The second exact route is already retired.  A later drain
                # continues from that durable state instead of spinning here.
                return None
            dispatch = result.get("_route_dispatch")
            if not isinstance(dispatch, Mapping) or (
                dispatch.get("relaunch_distinct_route") is not True
            ):
                return None
            current = self._plan_deferrable_route_attempt(action)
        return None

    def _credential_failover(
        self,
        action: review_lifecycle.ReviewAction,
        attempt: Mapping[str, Any],
        retirement: str,
        dispatch: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        """Stamp a scoped credential failure, keeping its relaunch only if it can run.

        NF-2026-02107. The stamp is what excludes the whole adapter from the next
        plan. With no route left off that adapter the failure becomes a hold,
        so the retired attempt names the reason instead of the lens waiting on
        ``review_route_unavailable``.
        """
        if dispatch.get("adapter_credential") is not True:
            return retirement, dispatch
        stamped = retirement + _ADAPTER_CREDENTIAL_MARKER
        if dispatch["relaunch_distinct_route"] is True and self._successor_route_selectable(
            action, attempt, retirement=stamped,
        ):
            return stamped, dispatch
        return stamped, {**dispatch, "relaunch_distinct_route": False, "route_hold": True}

    def _note_route_attempt_launch_fault(
        self,
        action: review_lifecycle.ReviewAction,
        attempt: Mapping[str, Any],
        exc: BaseException,
    ) -> None:
        """Write why a launch raised on its still-retryable attempt (NF-2026-02107)."""
        try:
            with closing(_side_table_connection(self.db_path)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(ROUTE_ATTEMPT_TABLE)
                conn.execute(
                    "UPDATE review_orchestrator_route_attempts SET failure_reason=? "
                    "WHERE chain_id=? AND lens=? AND attempt_index=? "
                    "AND state IN ('planned','launched')",
                    (
                        reviewer_launch_refusal.launch_exception_reason(exc),
                        int(action.chain_id), action.lens,
                        int(attempt["attempt_index"]),
                    ),
                )
        except sqlite3.Error:
            return  # The retry is what matters; it reaches this path again.

    def _rearm_infra_failed_attempt(
        self,
        action: review_lifecycle.ReviewAction,
        attempt: Mapping[str, Any],
        status: Mapping[str, Any],
    ) -> bool:
        """NF-2026-03256: re-arm a bound attempt whose START failed for infrastructure.

        A reviewer that ended ``launch_failed`` on a transient infrastructure
        code (``reviewer_launch_refusal.reviewer_infra_launch_codes``) never
        started a provider, so it says nothing about the route or the candidate.
        While the card's durable relaunch bound allows it, the attempt goes back
        to ``planned`` with no request, and the next pass launches the SAME
        reviewer card id again: ``launch_quality_reviewer`` meets the collision
        and requeues it through ``auth_relaunch_requeue_refusal`` (the one
        requeue).  Launch-class denials keep their failover, a cancelled or
        already-submitted reviewer is barred, and a reviewer that ran is never
        re-armed; each of those, and an exhausted bound, retire as before.
        """
        card = status.get("task_card")
        if not isinstance(card, Mapping):
            return False
        state = str(status.get("state") or "").strip().lower()
        if state in {"", "blocked"}:
            state = str(
                card.get("terminal_substatus") or card.get("worker_status") or state
            ).strip().lower()
        task_id = str(attempt["reviewer_task_id"])
        request_id = str(attempt.get("reviewer_request_id") or "")
        if (
            state != "launch_failed"
            or not request_id
            or _reviewer_route_retry_barred(state, card)
            or _reviewer_failure_class(status, card)
            == reviewer_launch_refusal.LAUNCH_FAILURE_CLASS
            or not reviewer_launch_refusal.reviewer_infra_relaunch_allowed(
                {**card, "task_id": task_id}
            )
        ):
            return False
        try:
            with closing(_side_table_connection(self.db_path)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(ROUTE_ATTEMPT_TABLE)
                rearmed = conn.execute(
                    "UPDATE review_orchestrator_route_attempts "
                    "SET state='planned',reviewer_request_id='' "
                    "WHERE chain_id=? AND lens=? AND attempt_index=? "
                    "AND state='launched' AND reviewer_request_id=?",
                    (
                        int(action.chain_id), action.lens,
                        int(attempt["attempt_index"]), request_id,
                    ),
                ).rowcount
            return rearmed == 1
        except Exception:  # noqa: BLE001 -- an unwritable re-arm retires as before
            return False

    def _retire_route_attempt(
        self,
        action: review_lifecycle.ReviewAction,
        attempt: Mapping[str, Any],
        reason: str,
    ) -> bool:
        try:
            with closing(_side_table_connection(self.db_path)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(ROUTE_ATTEMPT_TABLE)
                conn.execute(
                    "UPDATE review_orchestrator_route_attempts "
                    "SET state='retired',failure_reason=? "
                    "WHERE chain_id=? AND lens=? AND attempt_index=? "
                    "AND state IN ('planned','launched')",
                    (
                        str(reason)[:500], int(action.chain_id), action.lens,
                        int(attempt["attempt_index"]),
                    ),
                )
                row = conn.execute(
                    "SELECT state,failure_reason FROM review_orchestrator_route_attempts "
                    "WHERE chain_id=? AND lens=? AND attempt_index=?",
                    (int(action.chain_id), action.lens, int(attempt["attempt_index"])),
                ).fetchone()
            return row is not None and row[0] == "retired" and bool(row[1])
        except Exception:  # noqa: BLE001 -- route retirement stays retryable
            return False

    def _attempt_for_accept(
        self, action: review_lifecycle.ReviewAction, launch: Mapping[str, Any]
    ) -> dict[str, Any]:
        attempts = self._route_attempts(action.chain_id, action.lens)
        if attempts:
            return attempts[-1]
        route = launch.get("reviewer_route")
        route = route if isinstance(route, Mapping) else {}
        reviewer_task_id = str(launch.get("reviewer_task_id") or "")
        reviewer_request_id = str(launch.get("reviewer_request_id") or "")
        if not reviewer_task_id or not reviewer_request_id or not all(
            _review_route_identity(route)
        ):
            raise RuntimeError("reviewer_launch_binding_missing")
        with closing(_side_table_connection(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(ROUTE_ATTEMPT_TABLE)
            conn.execute(
                "INSERT OR IGNORE INTO review_orchestrator_route_attempts "
                "(chain_id,lens,attempt_index,reviewer_task_id,reviewer_request_id,"
                "runner,adapter_id,model,state) VALUES (?,?,?,?,?,?,?,?,'launched')",
                (
                    int(action.chain_id), action.lens, 1, reviewer_task_id,
                    reviewer_request_id, *_review_route_identity(route),
                ),
            )
        return self._route_attempts(action.chain_id, action.lens)[-1]

    def _execute(self, action: review_lifecycle.ReviewAction) -> dict[str, Any] | None:
        identity = action.descriptor["chain_identity"]
        target_task = str(identity["target_task_id"])
        target_request = str(identity["target_request_id"])
        reviewer_task = self._reviewer_task_id(identity, action.lens)
        prior = self._receipts(action.chain_id)
        if action.action_type in REVIEW_DRIVING_ACTIONS:
            decided = self._target_left_review(target_task)
            if decided:
                # Retiring an obsolete action is a real terminal outcome, not a
                # failure: there was nothing left to do. Failing it instead
                # parked the rest of its chain forever.
                return self._receipt(
                    action,
                    obsolete_reason=f"target_left_review:{decided}",
                    result={"ok": True, "state": "obsolete", "task_id": target_task},
                )
            superseded = self._target_request_superseded(identity)
            if superseded:
                # The task is still IN review, but not for these bytes: a newer
                # request or claim episode replaced the candidate this chain is
                # bound to. Driving it would spend a reviewer on bytes nobody
                # can accept. Measured over the live store's 627 chains, 332 are
                # in exactly this state, and 315 of the 581 failed launch
                # actions belong to them -- every one parked the rest of its
                # chain permanently.
                return self._receipt(
                    action,
                    obsolete_reason=superseded,
                    result={"ok": True, "state": "obsolete", "task_id": target_task},
                )
        if action.lens and action.action_type in {"launch", "accept", "archive"}:
            planned = required_lenses(self.db_path, action.chain_id)
            if action.lens not in planned:
                plan = lens_plan_record(self.db_path, action.chain_id)
                return self._receipt(
                    action,
                    obsolete_reason=(
                        "lens_not_required_by_tier:"
                        + str(plan.get("effective_tier") or "unknown")
                    ),
                    lens_plan=plan,
                    result={"ok": True, "state": "obsolete", "task_id": target_task},
                )
        if action.action_type == "launch":
            readiness = self._launch_readiness(action)
            if readiness["outcome"] == "deferred":
                raise _DeferredLaunch(str(readiness["reason"]), readiness)
            if readiness["outcome"] == "obsolete":
                # A superseded candidate is not a failed one. Failing it here
                # parked every later action in its chain; completing it as
                # obsolete lets the chain walk to its own end.
                return self._receipt(
                    action,
                    obsolete_reason=str(readiness["reason"]),
                    target_readiness_receipt=readiness,
                    result={"ok": True, "state": "obsolete", "task_id": target_task},
                )
            if readiness["outcome"] == "mechanical_rework":
                # The candidate is already measurably failing, so no reviewer
                # is spent on it. Return it to `pending` for rework, then fail
                # this action carrying BOTH the mechanical reason and what the
                # rejection actually did. The rejection is total: a refused one
                # simply leaves the card in `review` for the manager, and the
                # reason is still durable in two independent places -- the
                # target's event stream and the outbox row. Neither outcome
                # leaves a state transition unexplained, and neither can drop
                # a card on a rejection that did not happen.
                rejection = self._return_target_for_rework(action, readiness)
                self._record_mechanical_rework(action, readiness, rejection)
                detail = str(rejection.get("detail") or "")
                raise RuntimeError(
                    str(readiness["reason"])
                    + ":returned_for_rework=" + str(rejection["state"])
                    + ((":" + detail) if detail else "")
                )
            if readiness["outcome"] == "terminal":
                raise RuntimeError(str(readiness["reason"]))
            if readiness["outcome"] != "ready":
                # Fail closed on a vocabulary this branch does not know. An
                # unhandled outcome must never fall through into a launch.
                raise RuntimeError("launch_readiness_outcome_unknown:"
                                   + str(readiness["outcome"]))
            replay = self._replay_plan(action.chain_id, action.lens)
            if replay and self._replay_source_receipt_missing(action, identity, replay):
                # NF-2026-02397: the source reviewer's sealed receipt is gone
                # (its card archived with terminal_review={}, or unreadable),
                # so the replayed accept could only fail closed on
                # reviewer_terminal_receipt_missing and leave the lens missing.
                # Ignore the replay and launch a fresh reviewer below.
                replay = {}
            if replay and self._replay_voided_by_recovery(identity, action.lens, replay):
                # NF-2026-02945: the report predates recover_blocked_rework and
                # is bound to the old request, so the accept fold would leave
                # this lens required_reviewer_missing. Launch a fresh reviewer.
                replay = {}
            if replay:
                # HASH-KEYED REPLAY. The bytes and the contract are identical to
                # a candidate this lens already reported on, and that report was
                # already INGESTED (its accept action completed, which only
                # happens after the sealed receipt authenticated). Nothing about
                # the judgment is re-derived and nothing about it is re-signed:
                # the completed action names the source chain and the original
                # reviewer, and the report itself is still the original
                # reviewer's HMAC-authenticated receipt on the original
                # reviewer's own card, resolved at accept time.
                return self._receipt(
                    action,
                    reviewer_task_id=str(replay.get("reviewer_task_id") or ""),
                    reviewer_request_id=str(replay.get("reviewer_request_id") or ""),
                    reviewer_route=replay.get("reviewer_route") or {},
                    replayed_from_chain=int(replay.get("source_chain_id") or 0),
                    replay={
                        "source_chain_id": int(replay.get("source_chain_id") or 0),
                        "source_target_request_id": str(
                            replay.get("source_target_request_id") or ""
                        ),
                        "source_claim_epoch": str(replay.get("source_claim_epoch") or ""),
                        # BOTH packet digests: the manifest digest of the
                        # candidate this chain is bound to, and the manifest
                        # digest of the chain the report came from. They are
                        # equal only when the two chains really are the same
                        # bytes, and both are on the record either way.
                        "packet_sha256": str(identity["packet_sha256"]),
                        "source_packet_sha256": str(
                            replay.get("source_packet_sha256") or ""
                        ),
                        "candidate_sha256": str(replay.get("candidate_sha256") or ""),
                        "contract_identity_sha256": str(
                            replay.get("contract_identity_sha256") or ""
                        ),
                    },
                    target_readiness_receipt=readiness,
                    result={"ok": True, "state": "replayed", "task_id": target_task},
                )
            if self._lens_reviewer_is_bound(action):
                # NF-2026-02925: one reviewer per (request, lens). A reviewer
                # already live or sealed for this request -- launched by hand,
                # or by a chain this one superseded -- answers for the lens;
                # launching here would be its second. Deferred, not completed:
                # should that reviewer fail, the next pass launches this one.
                raise _DeferredLaunch("lens_reviewer_already_bound", readiness)
            attempt = self._plan_deferrable_route_attempt(action)
            launched = self._launch_with_successor(action, attempt)
            if launched is None:
                return None
            attempt, result = launched
            request_id = str(result["request_id"])
            reviewer_task = str(attempt["reviewer_task_id"])
            route = {
                "runner": str(attempt["runner"]),
                "adapter_id": str(attempt["adapter_id"]),
                "model": str(attempt["model"]),
            }
            return self._receipt(
                action, reviewer_task_id=reviewer_task,
                reviewer_request_id=request_id, reviewer_route=route,
                route_attempt_index=int(attempt["attempt_index"]),
                target_readiness_receipt=readiness, result=result,
            )
        if action.action_type == "accept":
            launch = self._lens_receipt(prior, action.lens, "launch")
            replay = launch.get("replay") if isinstance(launch, Mapping) else None
            replay = replay if isinstance(replay, Mapping) else {}
            attempt = self._attempt_for_accept(action, launch)
            attempt = review_hedge.arbitrate(self, action, attempt)
            if attempt is None:
                return None
            if str(attempt.get("state") or "") == "retired":
                # A LATER pass over an attempt some earlier pass already
                # retired. Polling its status again re-reads the same dead
                # reviewer and returns None for ever -- measured as current
                # candidates parked on one lens with no reviewer alive and no
                # reason recorded. The durable retirement, not this pass's
                # dispatch, is the authority now: ``_plan_route_attempt``
                # honours the recorded hold, refuses anything past the NF847
                # ceiling with a named deferral, and otherwise buys the one
                # distinct-route successor the policy still allows.
                # Exactly as the in-pass terminal branch below ends: the
                # successor is launched and THIS pass stops there. Polling a
                # reviewer that has just started would only re-enter the launch
                # with an attempt whose request binding is not read back yet.
                self._launch_with_successor(
                    action, self._plan_deferrable_route_attempt(action)
                )
                return None
            if not str(attempt.get("reviewer_request_id") or ""):
                launched = self._launch_with_successor(action, attempt)
                if launched is None:
                    return None
                attempt, _result = launched
            reviewer_request = str(attempt["reviewer_request_id"])
            reviewer_task = str(attempt["reviewer_task_id"])
            status = self.manager.status(reviewer_request)
            if str(status.get("state") or "") in _REVIEWER_RUNNING_STATES:
                review_hedge.maybe_launch(self, action, attempt, status)
                return None
            route_failure = mechanical_reviewer_failure_reason(status)
            if route_failure:
                # ONE predicate for "does this terminal status belong to this
                # exact attempt", shared with the launched-attempt
                # reconciliation: two copies of an identity rule are two rules.
                if not self._attempt_route_binding_matches(status, attempt):
                    raise RuntimeError(_TERMINAL_ROUTE_BINDING_INVALID)
                if self._rearm_infra_failed_attempt(action, attempt, status):
                    return None  # NF-2026-03256: the next pass relaunches this card
                # Same typed gate as the launch path. A reviewer that RAN and
                # died is the more expensive half of the measured waste: before
                # this, EVERY terminal reviewer state bought a second reviewer
                # on a distinct route, including the ones no route can fix.
                dispatch = reviewer_recovery_dispatch(
                    status, attempts_made=int(attempt["attempt_index"]),
                )
                retirement, dispatch = self._credential_failover(
                    action, attempt, route_failure, dispatch,
                )
                retirement, dispatch = _allow_same_route_successor(
                    attempt, retirement, dispatch,
                )
                retirement = _mark_timeout_fallback(retirement, dispatch)
                if dispatch["route_hold"]:
                    retirement = (
                        f"{retirement}{_ROUTE_HOLD_MARKER}{dispatch['action']}"
                    )
                if not self._retire_route_attempt(action, attempt, retirement):
                    return None
                if dispatch["relaunch_distinct_route"] is not True:
                    # The SAME bound _launch_with_successor applies, and this
                    # path needs it stated explicitly: ``route_retry`` is not a
                    # route hold, so once its single distinct-route retry is
                    # spent nothing else stops this branch. The retired attempt
                    # is re-read by every later drain pass, and each one would
                    # plan and launch another reviewer. Hold on the durable
                    # retirement instead; a manager or a reset moves it.
                    return None
                try:
                    successor = self._plan_route_attempt(action)
                except RuntimeError as exc:
                    if str(exc).startswith("review_route_"):
                        raise _DeferredLaunch(
                            str(exc),
                            {
                                "outcome": "deferred",
                                "reason": str(exc),
                                "retired_route": {
                                    "runner": str(attempt["runner"]),
                                    "adapter_id": str(attempt["adapter_id"]),
                                    "model": str(attempt["model"]),
                                },
                            },
                            route_skips=_exception_route_skips(exc),
                        ) from exc
                    raise
                self._launch_with_successor(action, successor)
                return None
            if replay and (
                reviewer_request != str(launch.get("reviewer_request_id") or "")
                or reviewer_task != str(launch.get("reviewer_task_id") or "")
            ):
                # NF-2026-02397: the replayed reviewer's receipt was gone, its
                # attempt was retired and a FRESH reviewer now owns this lens.
                # That reviewer's report is bound to THIS chain's target, so it
                # goes through the ordinary verifier and acceptance below.
                replay = {}
            if replay:
                # The replayed report is resolved from the ORIGINAL reviewer's
                # own card, against the SOURCE chain's target identity, through
                # the identical verifier a fresh report goes through. Its
                # provider, its packet digest, its submission counters and its
                # authenticated receipt are the original reviewer's -- nothing
                # here mints a new one, and the independence rung stays
                # resolvable from that reviewer's own provider identity.
                try:
                    receipt = self._review_receipt(
                        action,
                        status,
                        reviewer_request,
                        str(launch.get("reviewer_task_id") or ""),
                        _replay_source_identity(identity, replay),
                    )
                except RuntimeError as exc:
                    if str(exc) != _REVIEWER_TERMINAL_RECEIPT_MISSING:
                        raise
                    # NF-2026-02397: the source reviewer's sealed receipt is no
                    # longer on its card (archived with terminal_review={}), so
                    # this replay can never complete. Retire the replayed
                    # attempt as exactly that and plan a fresh reviewer for the
                    # lens, as the could-not-inspect retirement below does,
                    # instead of leaving the lens missing for ever.
                    if not self._retire_route_attempt(
                        action, attempt, _REPLAY_SOURCE_RECEIPT_MISSING_RETIREMENT
                    ):
                        return None
                    self._launch_with_successor(
                        action, self._plan_deferrable_route_attempt(action)
                    )
                    return None
                findings = receipt["report"]["findings"]
                actionable_findings = any(
                    finding.get("actionable") is True
                    or finding.get("disposition") == "defect"
                    for finding in findings
                )
                report_sha256 = canonical_digest(receipt["report"])
                quality_receipt_sha256 = canonical_digest(receipt)
                # No second acceptance of one report: the source chain already
                # accepted this reviewer task, and accepting it again would put
                # two acceptances behind one piece of work.
                return self._receipt(
                    action,
                    reviewer_task_id=str(launch.get("reviewer_task_id") or ""),
                    reviewer_request_id=reviewer_request,
                    replayed_from_chain=int(replay.get("source_chain_id") or 0),
                    replay=dict(replay),
                    reviewer_provider=str(status.get("adapter_id") or ""),
                    review_report_sha256=report_sha256,
                    quality_review_receipt_sha256=quality_receipt_sha256,
                    submission_id=str(receipt.get("submission_id") or ""),
                    actionable_findings=actionable_findings,
                    result={"ok": True, "state": "replayed", "task_id": reviewer_task},
                )
            # Verified FIRST, on every path: nothing below -- the could-not-
            # inspect retirement included -- acts on a report this verifier has
            # not bound to this attempt, this target and this sealed packet.
            receipt = self._review_receipt(
                action, status, reviewer_request, reviewer_task
            )
            # NF-2026-01068: blindness is judged against THIS target's sealed
            # changed_path_hashes, so a report whose inspected_files cover only
            # part of the candidate is blind here exactly as at the accept fold.
            blind_fields = blind_accept_receipt_fields(
                receipt["report"],
                action.lens,
                self._target_sealed_hashes(
                    target_task, str(identity.get("candidate_sha256") or "")
                ),
            )
            # NF-2026-01096: the hub's OWN measurement of this reviewer request
            # (the events record_inspection_seal reads, never the report) is
            # consulted here too, so a reviewer the ledger proves never read the
            # candidate is retired below instead of only being refused later by
            # the accept fold. Still after the verifier above.
            retirement = _COULD_NOT_INSPECT_RETIREMENT
            if reviewer_hub_inspection.request_inspection_blind(
                self.manager, reviewer_request, receipt
            ):
                blind_fields = _with_hub_overlay_unreachable(blind_fields)
                retirement = _OVERLAY_UNREACHABLE_RETIREMENT
            if (
                # Counted over the whole lens, so a hedge race winner at index 1
                # never buys a third route (NF-2026-00823).
                len(self._route_attempts(action.chain_id, action.lens))
                < _MAX_ROUTE_ATTEMPTS
                and blind_fields is not None
                and self._attempt_route_binding_matches(status, attempt)
                and self._successor_route_selectable(
                    action, attempt, retirement=retirement
                )
            ):
                # NF-2026-01620: a reviewer whose OWN verified report says it
                # could not inspect the candidate is no verdict on this lens --
                # the accept fold would only refuse it as
                # reviewer_could_not_inspect -- and its adapter could not read
                # these bytes. While the NF847 ceiling still has a slot AND a
                # successor route is selectable, the attempt is retired as
                # exactly that, so the successor planned from it leaves the
                # whole adapter when another adapter can take it, or else --
                # only when the hub measured it blind (NF-2026-01096) -- takes
                # the next model on it. Otherwise the blind report is recorded
                # below and the fold names the lens: a retirement nothing can
                # succeed would only lose the report and park the lens on
                # review_route_unavailable.
                if not self._retire_route_attempt(action, attempt, retirement):
                    return None
                self._launch_with_successor(
                    action, self._plan_deferrable_route_attempt(action)
                )
                return None
            findings = receipt["report"]["findings"]
            actionable_findings = any(
                finding.get("actionable") is True
                or finding.get("disposition") == "defect"
                for finding in findings
            )
            report_sha256 = canonical_digest(receipt["report"])
            quality_receipt_sha256 = canonical_digest(receipt)
            if blind_fields is not None and (
                quality_evidence.REVIEWER_BLIND_UNBOUND_TO_CANDIDATE
                in blind_fields["blind_reasons"]
            ):
                # NF-2026-01068: a report blind because its inspected_files are
                # not the candidate's (missing or partial) never auto-accepts
                # (and so never archives) its reviewer card, and manager_ready
                # never pins it. The receipt records the report and the unread
                # paths, so the chain completes and the manager is told what is
                # owed. A process_limit-only report at the ceiling keeps the
                # NF-2026-01620 behaviour below: it is accepted and the fold
                # names the lens reviewer_could_not_inspect.
                return self._receipt(
                    action,
                    reviewer_task_id=reviewer_task,
                    reviewer_request_id=reviewer_request,
                    reviewer_route={
                        "runner": str(attempt["runner"]),
                        "adapter_id": str(attempt["adapter_id"]),
                        "model": str(attempt["model"]),
                    },
                    route_attempt_index=int(attempt["attempt_index"]),
                    reviewer_provider=str(status.get("adapter_id") or ""),
                    **self._route_downgrade_fields(action, attempt),
                    review_report_sha256=report_sha256,
                    quality_review_receipt_sha256=quality_receipt_sha256,
                    submission_id=str(receipt.get("submission_id") or ""),
                    actionable_findings=actionable_findings,
                    **blind_fields,
                    result={
                        "ok": True,
                        "state": quality_evidence.REVIEWER_LENS_STATE_COULD_NOT_INSPECT,
                        "task_id": reviewer_task,
                        "request_id": reviewer_request,
                    },
                )
            # NF-2026-01117: seal from the card's verified receipt -- no process
            # event carries it before this accept, and the accept removes the
            # workspace the measurement reads.
            reviewer_hub_inspection.record_inspection_seal(
                self.manager, reviewer_request, reviewer_task, receipt
            )
            result = self.manager.accept_review(reviewer_request, reviewer_task)
            self._require_ok(result, "reviewer_accept_failed")
            return self._receipt(
                action,
                reviewer_task_id=reviewer_task,
                reviewer_request_id=reviewer_request,
                reviewer_route={
                    "runner": str(attempt["runner"]),
                    "adapter_id": str(attempt["adapter_id"]),
                    "model": str(attempt["model"]),
                },
                route_attempt_index=int(attempt["attempt_index"]),
                reviewer_provider=str(status.get("adapter_id") or ""),
                **self._route_downgrade_fields(action, attempt),
                review_report_sha256=report_sha256,
                quality_review_receipt_sha256=quality_receipt_sha256,
                submission_id=str(receipt.get("submission_id") or ""),
                actionable_findings=actionable_findings,
                result=result,
            )
        if action.action_type == "archive":
            accepted = self._lens_receipt(prior, action.lens, "accept")
            launch = self._lens_receipt(prior, action.lens, "launch")
            if isinstance(launch, Mapping) and launch.get("replay"):
                # The reviewer task belongs to the source chain, which archived
                # it. Archiving it again from here would be a second terminal
                # disposition of one card.
                return self._receipt(
                    action,
                    reviewer_task_id=str(launch.get("reviewer_task_id") or ""),
                    reviewer_request_id=str(accepted.get("reviewer_request_id") or ""),
                    replayed_from_chain=int(
                        (launch.get("replay") or {}).get("source_chain_id") or 0
                    ),
                    result={"ok": True, "state": "replayed", "task_id": target_task},
                )
            if accept_receipt_could_not_inspect(accepted):
                # NF-2026-01068: the reviewer card was never accepted, so it is
                # not archived as "automatic review accepted" either; it stays
                # for the manager, who sees the lens as could_not_inspect.
                return self._receipt(
                    action,
                    reviewer_task_id=str(accepted.get("reviewer_task_id") or ""),
                    reviewer_request_id=str(accepted.get("reviewer_request_id") or ""),
                    could_not_inspect=True,
                    result={
                        "ok": True,
                        "state": quality_evidence.REVIEWER_LENS_STATE_COULD_NOT_INSPECT,
                        "task_id": str(accepted.get("reviewer_task_id") or ""),
                    },
                )
            accepted_reviewer_task = str(
                accepted.get("reviewer_task_id") or reviewer_task
            )
            result = task_engine.archive_task(
                self.manager.repo, accepted_reviewer_task,
                actor=str(
                    (accepted.get("reviewer_route") or {}).get("runner")
                    or (launch.get("reviewer_route") or {}).get("runner")
                    or "system"
                ),
                reason=f"automatic review accepted:{target_request}",
            )
            if (
                result.get("ok") is not True
                and not self._is_archived(accepted_reviewer_task)
            ):
                self._require_ok(result, "reviewer_archive_failed")
            # NF-2026-02404: the dead earlier route attempts of this lens are
            # superseded by the accepted reviewer; best-effort per card.
            self._archive_superseded_attempts(
                action.chain_id, action.lens, accepted_reviewer_task,
                str(accepted["reviewer_request_id"]),
            )
            return self._receipt(
                action, reviewer_task_id=accepted_reviewer_task,
                reviewer_request_id=str(accepted["reviewer_request_id"]), result=result,
            )
        # Computed per branch, not up front: only the two target actions carry
        # reviewer identities into their effect. needfix_close never used them,
        # and hoisting the lookup made it fail with KeyError on a chain whose
        # reviewer actions had been retired as obsolete -- bookkeeping dying of
        # a dependency it did not have.
        def _reviewer_ids() -> list[str]:
            ids: list[str] = []
            for lens in required_lenses(self.db_path, action.chain_id):
                receipt = self._lens_receipt(prior, lens, "accept")
                # NF-2026-01068: a blind reviewer is never named as evidence.
                if accept_receipt_could_not_inspect(receipt):
                    continue
                reviewer_request_id = str(receipt.get("reviewer_request_id") or "")
                if reviewer_request_id:
                    ids.append(reviewer_request_id)
            return ids

        if action.action_type in {"manager_ready", "target_accept"}:
            lenses = required_lenses(self.db_path, action.chain_id)
            reviews, could_not_inspect = manager_ready_reviews(
                lenses,
                {lens: self._lens_receipt(prior, lens, "accept") for lens in lenses},
            )
            aggregate = {
                "schema_id": review_lifecycle.MANAGER_READY_SCHEMA_ID,
                "chain_id": action.chain_id,
                "chain_identity_sha256": str(
                    action.descriptor["chain_identity_sha256"]
                ),
                "target_task_id": target_task,
                "target_request_id": target_request,
                "claim_epoch": str(identity["claim_epoch"]),
                "packet_sha256": str(identity["packet_sha256"]),
                "candidate_sha256": str(identity["candidate_sha256"]),
                "lenses": list(lenses),
                "reviews": reviews,
                # NF-2026-01068: lenses whose only report is blind, named with
                # the candidate paths it left unread -- shown, never pinned.
                **({"could_not_inspect": could_not_inspect} if could_not_inspect else {}),
            }
            return self._receipt(
                action,
                manager_ready=aggregate,
                reviewer_request_ids=[
                    review["reviewer_request_id"] for review in reviews
                ],
                result={
                    "ok": True,
                    "state": "manager_ready",
                    "task_id": target_task,
                    "request_id": target_request,
                },
            )
        if action.action_type == "target_archive":
            # Archival belongs to the manager's eventual accept/reject flow.
            # Complete this compatibility action immediately so one candidate
            # waiting for a manager cannot head-of-line block every later chain.
            reviewer_ids = _reviewer_ids()
            return self._receipt(
                action,
                reviewer_request_ids=reviewer_ids,
                result={
                    "ok": True,
                    "state": "manager_owned",
                    "task_id": target_task,
                    "request_id": target_request,
                },
            )
        if action.action_type == "needfix_close":
            # ProcessManager.accept_review owns linked-NeedFix closure and its
            # recovery ledger. The review chain records that handoff only.
            return self._receipt(
                action,
                result={
                    "ok": True,
                    "state": "manager_owned",
                    "task_id": target_task,
                    "request_id": target_request,
                },
            )
        raise RuntimeError("unknown_review_action")

    def _launch_readiness(self, action: review_lifecycle.ReviewAction) -> dict[str, Any]:
        """Bind one launch evaluation to the retained canonical target envelope."""
        identity = action.descriptor["chain_identity"]
        target_request = str(identity["target_request_id"])
        target_task = str(identity["target_task_id"])
        try:
            status = self.manager.status(target_request)
        except Exception as exc:
            return self._readiness_receipt(
                action, "deferred", "target_status_unavailable:" + type(exc).__name__
            )
        if not isinstance(status, Mapping) or status.get("ok") is not True:
            return self._readiness_receipt(action, "deferred", "target_status_unavailable")
        card = status.get("task_card")
        if not isinstance(card, Mapping):
            return self._readiness_receipt(action, "deferred", "target_card_missing")
        # The identity is read from where ``_finalize_isolated_request`` writes
        # it -- ``terminal_review.evidence`` and the ``review_automation``
        # registration payload -- not from top-level card keys, which nothing
        # has ever written. Measured over this repository's 627 chains: the old
        # read resolved 0 of them and the new read resolves 93 exactly, with
        # 332 correctly classified as superseded and retired rather than failed
        # and 202 unreadable (199 of which the target has already left review,
        # so they retire one check earlier as ``target_left_review``).
        resolved = resolve_target_identity(status)
        if resolved["conflict"]:
            return self._readiness_receipt(
                action, "terminal", "target_identity_conflict:" + str(resolved["conflict"])
            )
        observed = resolved["identity"]
        if not observed:
            return self._readiness_receipt(action, "deferred", "target_identity_unavailable")
        identity_source = str(resolved["identity_source"])
        if observed["target_task_id"] != target_task:
            return self._readiness_receipt(action, "terminal", "target_task_identity_invalid")
        if observed["target_request_id"] != target_request:
            return self._readiness_receipt(
                action, "obsolete",
                "target_request_superseded:" + observed["target_request_id"],
            )
        if observed["claim_epoch"] != str(identity["claim_epoch"]):
            return self._readiness_receipt(
                action, "obsolete",
                "target_claim_epoch_superseded:" + observed["claim_epoch"],
            )
        if observed["packet_sha256"] != str(identity["packet_sha256"]):
            return self._readiness_receipt(action, "terminal", "target_packet_identity_invalid")
        if observed["candidate_sha256"] != str(identity["candidate_sha256"]):
            return self._readiness_receipt(action, "terminal", "target_candidate_identity_invalid")
        if not _target_status_review_ready(status):
            return self._readiness_receipt(action, "deferred", "target_not_review_ready")
        # Every immutable identity above has matched and the card is genuinely
        # at review_ready, so its deterministic verdict is about THIS claim of
        # THIS candidate. Read it before spending a reviewer launch. Placed
        # ahead of the workspace/partition gates deliberately: those exist to
        # get a REVIEWER started, and a mechanically failing candidate is not
        # going to be reviewed, so waiting on a Source Graph partition it will
        # never use would defer it forever instead of returning it for rework.
        # NF-2026-02539: a reviewable validation_failed candidate already had its
        # rework decision made by ``validation_auto_rework`` (manager, not an
        # automatic return); the failing validation it is known for must not
        # be turned into a mechanical rejection the manager never asked for.
        # Only THAT count is excused: any other positive mechanical count (a
        # missing required output, or one added later) still returns it.
        epoch = str(identity["claim_epoch"])
        mechanical = mechanical_failure_reason(card, epoch)
        if mechanical and reviewable_validation_failed(card):
            positive = {
                key for key, count in mechanical_failure_counts(card, epoch).items() if count
            }
            if positive == {VALIDATION_FAILURE_COUNT_FIELD}:
                mechanical = ""
        if mechanical:
            return self._readiness_receipt(action, "mechanical_rework", mechanical)
        workspace = str(resolved["workspace_identity"] or "")
        if not workspace:
            return self._readiness_receipt(action, "deferred", "target_workspace_identity_missing")
        expected_workspace = self._expected_workspace_identity(action.chain_id)
        if not expected_workspace:
            # Chain registration may predate canonical target availability.
            # Bind only after all immutable identities above have matched.
            self._repair_expected_workspace(action.chain_id, workspace)
            expected_workspace = self._expected_workspace_identity(action.chain_id)
            if not expected_workspace:
                return self._readiness_receipt(
                    action, "terminal", "target_workspace_identity_unbound"
                )
        if workspace != expected_workspace:
            return self._readiness_receipt(
                action, "terminal", "target_workspace_identity_invalid"
            )
        # Reviewer Source Graph preparation is launch-owned.  ``launch_task``
        # materializes the sealed lens packet and then prewarms its candidate
        # partition before any provider process starts, failing the reserved
        # reviewer mechanically if that preparation cannot be verified.  A
        # target card cannot truthfully carry that future launch receipt here;
        # requiring it created a circular gate that deferred every automatic
        # review forever.
        return self._readiness_receipt(
            action, "ready", "ready", workspace,
            identity_source=identity_source,
        )

    def _target_request_superseded(self, identity: Mapping[str, Any]) -> str:
        """Name the newer request/claim that replaced these bytes, or "".

        Fail closed on every unreadable answer: an unresolvable target is not a
        superseded one, and retiring a chain on a read failure would silently
        drop a review that is still owed.
        """
        try:
            status = self.manager.status(str(identity["target_request_id"]))
        except Exception:  # noqa: BLE001 -- unreadable is not superseded
            return ""
        resolved = resolve_target_identity(status)
        observed = resolved["identity"]
        if resolved["conflict"] or not observed:
            return ""
        if observed["target_task_id"] != str(identity["target_task_id"]):
            return ""
        return _identity_superseded_reason(observed, identity)

    def _target_not_review_ready(self, identity: Mapping[str, Any]) -> str:
        """Why no automatic reviewer may start on this target now, or ``""``.

        NF-2026-02388: read immediately before AND after every automatic
        launch. Fail closed: an unreadable target, one that is no longer
        ``review_ready`` (a rejected candidate is returned to ``pending``,
        which ``_target_left_review`` still counts as reviewable), a conflicting
        or unresolved identity (``target_identity_unavailable``, as in
        ``_launch_readiness``) and a newer request or claim epoch each name a
        reason.
        """
        try:
            status = self.manager.status(str(identity["target_request_id"]))
        except Exception as exc:  # noqa: BLE001 -- unreadable never launches
            return "target_status_unavailable:" + type(exc).__name__
        if not _target_status_review_ready(status):
            state = str(status.get("state") or "") if isinstance(status, Mapping) else ""
            return "target_not_review_ready:" + (state[:40] or "unknown")
        # NF-2026-01009: a blind / annotation shard has no code to review and a
        # reviewer reading it breaks the blind -- no automatic reviewer starts.
        blind = reviewer_blind_card_reason(status.get("task_card"))
        if blind:
            return blind
        resolved = resolve_target_identity(status)
        if resolved["conflict"]:
            return "target_identity_conflict:" + str(resolved["conflict"])[:80]
        observed = resolved["identity"]
        if not observed:
            # Mirrors _launch_readiness: an unresolved identity never launches.
            return "target_identity_unavailable"
        if observed["target_task_id"] != str(identity["target_task_id"]):
            return "target_task_identity_invalid"
        return _identity_superseded_reason(observed, identity)

    def _cancel_orphaned_reviewer(self, request_id: str) -> str:
        """Cancel a reviewer launched for a target that left review_ready."""
        cancel = getattr(self.manager, "cancel", None)
        if not callable(cancel):
            return "cancel_unavailable"
        try:
            result = cancel(request_id, "parent_candidate_rejected")
        except Exception as exc:  # noqa: BLE001 -- the reject sweep still owns it
            return "cancel_failed:" + type(exc).__name__
        if not isinstance(result, Mapping):
            return "cancel_unknown"
        return str(result.get("state") or ("cancelled" if result.get("ok") else "cancel_refused"))

    @staticmethod
    def _readiness_receipt(
        action: review_lifecycle.ReviewAction,
        outcome: str,
        reason: str,
        workspace_identity: str = "",
        partitions: Mapping[str, Any] | None = None,
        identity_source: str = "",
    ) -> dict[str, Any]:
        identity = action.descriptor["chain_identity"]
        return {
            "schema_id": "aiworkhub.review_target_readiness_receipt.v1",
            "action_id": action.action_id,
            "target_task_id": identity["target_task_id"],
            "target_request_id": identity["target_request_id"],
            "claim_epoch": identity["claim_epoch"],
            "packet_sha256": identity["packet_sha256"],
            "candidate_sha256": identity["candidate_sha256"],
            "workspace_identity": workspace_identity,
            "identity_source": identity_source,
            "partition_readiness": dict(partitions or {}),
            "outcome": outcome,
            "reason": reason,
        }

    def _return_target_for_rework(
        self, action: review_lifecycle.ReviewAction, readiness: Mapping[str, Any]
    ) -> dict[str, str]:
        """Return a mechanically failing target to ``pending`` for rework.

        Total by construction: a manager with no reject surface, a refused
        rejection and a raising one all resolve to a named outcome rather than
        an exception. The caller fails this action either way, so the only
        result that must never occur is a card that left ``review`` with
        nothing saying why -- and a refusal cannot produce one, because it
        leaves the card exactly where it was, in ``review``, for the manager
        to dispose of. That is the safe side of this decision: a rejection
        that did not happen costs one reviewer launch, while a rejection
        wrongly believed to have happened loses a completed review.
        """
        identity = action.descriptor["chain_identity"]
        target_task = str(identity["target_task_id"])
        reject = getattr(self.manager, "reject_review", None)
        if not callable(reject):
            return {"state": "unavailable", "detail": "manager_has_no_reject_review"}
        try:
            result = reject(target_task, str(readiness["reason"]), to="pending")
        except Exception as exc:  # noqa: BLE001 -- a refusal, never a crash
            return {"state": "error", "detail": f"{type(exc).__name__}:{exc}"[:160]}
        if not isinstance(result, Mapping):
            return {"state": "refused", "detail": "reject_result_not_a_mapping"}
        if result.get("ok") is not True:
            detail = str(result.get("error") or result.get("stderr") or "unknown")
            return {"state": "refused", "detail": detail[:160]}
        return {"state": "returned", "detail": "pending"}

    def _record_mechanical_rework(
        self,
        action: review_lifecycle.ReviewAction,
        readiness: Mapping[str, Any],
        rejection: Mapping[str, str] | None = None,
    ) -> None:
        """Record on the target why no reviewer was spent on this candidate.

        The action itself is failed with the same reason immediately after, so
        the mechanical verdict is durable in two independent places: the
        target's event stream and the review outbox row. Best-effort by
        design -- a manager without an event surface must not turn a correct
        short-circuit into a crash, and the outbox reason still explains it.
        A manager whose event surface *raises* must not either: letting that
        escape would replace the mechanical reason on the outbox row with an
        append error, which is exactly the unexplained transition this method
        exists to prevent.
        """
        append = getattr(self.manager, "_append_event", None)
        if not callable(append):
            return
        identity = action.descriptor["chain_identity"]
        try:
            append({
                "event_type": "review_orchestrator_mechanical_rework",
                "request_id": identity["target_request_id"],
                "task_id": identity["target_task_id"],
                "review_automation": {
                    "state": "mechanical_rework",
                    "reason": str(readiness["reason"]),
                    "action_id": action.action_id,
                    "lens": action.lens,
                    "reviewer_launched": False,
                    "disposition": "return_for_rework",
                    "rework_return": dict(rejection or {}),
                    "readiness_receipt": dict(readiness),
                },
            })
        except Exception:  # noqa: BLE001 -- the outbox row still carries the reason
            return

    def _record_deferred_wait(
        self, action: review_lifecycle.ReviewAction, deferred: _DeferredLaunch, now: datetime
    ) -> None:
        append = getattr(self.manager, "_append_event", None)
        if not callable(append):
            return
        identity = action.descriptor["chain_identity"]
        automation: dict[str, Any] = {
            "state": "deferred",
            "reason": deferred.reason,
            "action_id": action.action_id,
            "retry_after_seconds": 60,
            "recorded_at": now.isoformat(),
            "readiness_receipt": deferred.receipt,
        }
        if deferred.route_skips:
            automation["route_skips"] = list(deferred.route_skips)
        append({
            "event_type": "review_orchestrator_wait",
            "request_id": identity["target_request_id"],
            "task_id": identity["target_task_id"],
            "review_automation": automation,
        })

    def _settle_required_lenses(
        self, *, now: datetime, budget: _LensRelaunchBudget,
    ) -> None:
        """Leave no required lens absent without a reviewer or a named reason.

        NF-2026-02107: a lens could end a chain with nothing launched and nothing
        said, so the target sat at ``required_reviewer_missing`` until a manager
        launched it by hand. Runs once at the end of each drain, over a bounded
        page of chains old enough to have left the readiness window, and any
        relaunch spends what is left of that drain's action bound. A store
        fault leaves the pass's committed effects standing; the next pass reads
        the same state again.
        """
        try:
            for chain_id in self._lens_settlement_candidates(now):
                try:
                    self._settle_chain_lenses(chain_id, now, budget)
                except Exception as exc:  # noqa: BLE001 -- one chain cannot end the pass
                    self._record_settlement_fault(chain_id, exc, now)
        except sqlite3.Error:
            return

    def settle_required_lenses(
        self, *, max_relaunches: int, now: datetime | None = None,
    ) -> dict[str, int]:
        """One settlement pass with its OWN relaunch bound, apart from any drain.

        NF-2026-02676: settlement used to run only at the end of ``drain``, and
        only on what was left of that drain's action bound. The periodic scan
        sizes the drain to the reservable backlog, so any backlog of two or more
        actions spent the whole bound and settlement could relaunch nothing,
        while a pass with no backlog did not drain -- and so did not settle --
        at all. A review_ready target whose required lens had no reviewer was
        then left for a manager to launch by hand. The periodic owner calls this
        on every pass; the relaunch rules are exactly the drain's own.
        """
        reset_routing_catalog_cache()
        budget = _LensRelaunchBudget(remaining=max(0, int(max_relaunches)))
        self._settle_required_lenses(
            now=now or datetime.now(timezone.utc), budget=budget,
        )
        return {
            "attempted": budget.completed + budget.failed,
            "completed": budget.completed,
            "failed": budget.failed,
        }

    def _record_settlement_fault(self, chain_id: int, exc: Exception, now: datetime) -> None:
        """Keep one chain's settlement fault and say each new one on its target.

        Event first, as for a lens: a reason the target could not be told is
        stored marked unreported, so the next pass sees it as new and says it.
        """
        reason = reviewer_launch_refusal.launch_exception_reason(exc)[:_LENS_REASON_LIMIT]
        if self._lens_blocker_reasons(chain_id).get(_LENS_SETTLEMENT_FAULT) == reason:
            return
        try:
            action = next(
                row for row in review_lifecycle.actions_for_chain(self.db_path, chain_id)
                if row.action_type == "launch"
            )
            self._append_lens_blocked_event(action, _LENS_SETTLEMENT_FAULT, reason, now)
        except Exception:  # noqa: BLE001 -- telling the target cannot end the pass
            reason = _LENS_FAULT_UNREPORTED + reason
        self._store_lens_blocker(chain_id, _LENS_SETTLEMENT_FAULT, reason, now)

    def _lens_settlement_candidates(self, now: datetime) -> list[int]:
        """One page of unfinished chains, advancing a durable cursor each pass."""
        cutoff = review_lifecycle._format_utc(
            now - timedelta(seconds=_LENS_SETTLE_WINDOW_SECONDS)
        )
        page = (
            "SELECT chain_id FROM review_action_outbox "
            "WHERE action_type='target_accept' AND state<>'completed' "
            "AND created_at<=? AND chain_id>? AND chain_id NOT IN ("
            "SELECT chain_id FROM review_orchestrator_lens_blockers WHERE lens=?) "
            "ORDER BY chain_id LIMIT ?"
        )
        with closing(_side_table_connection(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(LENS_BLOCKER_TABLE)
            row = conn.execute(
                "SELECT reason FROM review_orchestrator_lens_blockers "
                "WHERE chain_id=0 AND lens=?",
                (_LENS_SETTLEMENT_CURSOR,),
            ).fetchone()
            cursor = int(row[0]) if row is not None and str(row[0]).isdigit() else 0
            params = (cutoff, cursor, _LENS_NOT_OWED, _LENS_SETTLE_CHAIN_LIMIT)
            rows = conn.execute(page, params).fetchall()
            if not rows and cursor:
                rows = conn.execute(page, (cutoff, 0, *params[2:])).fetchall()
            conn.execute(
                "INSERT INTO review_orchestrator_lens_blockers "
                "(chain_id,lens,reason,recorded_at) VALUES (0,?,?,?) "
                "ON CONFLICT(chain_id,lens) DO UPDATE SET reason=excluded.reason,"
                "recorded_at=excluded.recorded_at",
                (
                    _LENS_SETTLEMENT_CURSOR,
                    str(int(rows[-1][0]) if rows else 0),
                    now.isoformat(),
                ),
            )
        return [int(row[0]) for row in rows]

    def _store_lens_blocker(
        self, chain_id: int, lens: str, reason: str, now: datetime,
    ) -> None:
        with closing(_side_table_connection(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(LENS_BLOCKER_TABLE)
            conn.execute(
                "INSERT INTO review_orchestrator_lens_blockers "
                "(chain_id,lens,reason,recorded_at) VALUES (?,?,?,?) "
                "ON CONFLICT(chain_id,lens) DO UPDATE SET reason=excluded.reason,"
                "recorded_at=excluded.recorded_at",
                (int(chain_id), lens, str(reason)[:_LENS_REASON_LIMIT], now.isoformat()),
            )

    def _lens_blocker_reasons(self, chain_id: int) -> dict[str, str]:
        with closing(_side_table_connection(self.db_path, readonly=True)) as conn:
            rows = conn.execute(
                "SELECT lens,reason FROM review_orchestrator_lens_blockers WHERE chain_id=?",
                (int(chain_id),),
            ).fetchall()
        return {str(row[0]): str(row[1]) for row in rows}

    def _outbox_lens_states(self, chain_id: int) -> dict[tuple[str, str], tuple[str, str]]:
        with closing(_side_table_connection(self.db_path, readonly=True)) as conn:
            rows = conn.execute(
                "SELECT action_type,lens,state,failure_reason "
                "FROM review_action_outbox WHERE chain_id=?",
                (int(chain_id),),
            ).fetchall()
        return {(str(row[0]), str(row[1])): (str(row[2]), str(row[3] or "")) for row in rows}

    @staticmethod
    def _lens_absence(
        lens: str,
        states: Mapping[tuple[str, str], tuple[str, str]],
        receipts: Iterable[Mapping[str, Any]],
        attempts: list[dict[str, Any]],
        blocked_lens: str,
        *,
        replay_voided: str | None = None,
    ) -> tuple[str, str] | None:
        """``(kind, reason)`` when this lens has no reviewer and nothing driving one.

        ``replay_voided`` (NF-2026-02945) names the reviewer request of a launch
        that completed as a replay :func:`replay_predates_recovery` voids:
        neither that receipt, the route attempt recording it, nor the accept it
        fed is a reviewer for this request.
        """
        launch_state, launch_failure = states.get(("launch", lens), ("", ""))
        accept_state, _accept_failure = states.get(("accept", lens), ("", ""))
        if accept_state == "completed" and replay_voided is None:
            return None
        driven = bool({launch_state, accept_state} & _LENS_DRIVING_ACTION_STATES)
        if replay_voided is not None:
            driven = launch_state in _LENS_DRIVING_ACTION_STATES
            attempts = [
                attempt for attempt in attempts
                if not replay_voided
                or str(attempt["reviewer_request_id"] or "") != replay_voided
            ]
        if attempts:
            last = attempts[-1]
            reason = str(last["failure_reason"] or "")
            if last["state"] == "launched":
                return None
            if last["state"] == "planned":
                # A planned attempt with a live action is still being retried,
                # and any launch fault is already written on it.
                if driven:
                    return None
                return _LENS_BLOCKED, reason or launch_failure or "lens_launch_unfinished"
            if driven and not route_attempt_hold(reason) and len(attempts) < _MAX_ROUTE_ATTEMPTS:
                return None  # The drain plans the successor this lens is still owed.
            return _LENS_BLOCKED, reason or "lens_route_attempts_retired"
        if replay_voided is not None:
            # NF-2026-02945: a launch completed as a pre-recovery replay bought
            # no reviewer for this request; the lens is missing, not covered.
            return _LENS_RELAUNCH, "replay_predates_recovery"
        launch_receipt = next(
            (
                row for row in receipts
                if row.get("lens") == lens and row.get("action_type") == "launch"
            ),
            {},
        )
        if launch_receipt.get("replay") or launch_receipt.get("reviewer_request_id"):
            return None
        if launch_state in _LENS_DRIVING_ACTION_STATES:
            # Its turn has not come. That is only worth saying when the lens
            # ahead of it can no longer finish without somebody acting.
            return (_LENS_BLOCKED, _LENS_WAITING_PREFIX + blocked_lens) if blocked_lens else None
        if launch_state == "failed":
            return _LENS_BLOCKED, launch_failure or "lens_launch_failed"
        return _LENS_RELAUNCH, launch_failure or "lens_never_launched"

    def _recovery_voided_replays(
        self,
        launches: Mapping[str, review_lifecycle.ReviewAction],
        receipts: Iterable[Mapping[str, Any]],
    ) -> dict[str, str]:
        """Per lens whose launch completed as a pre-recovery replay, its reviewer.

        NF-2026-02945: such a chain settled with no reviewer for the current
        request -- the target sat at ``required_reviewer_missing`` while lens
        settlement read the replay receipt as coverage. One status read per
        replayed lens, and only for chains that hold a replay at all.
        """
        voided: dict[str, str] = {}
        for row in receipts:
            lens = str(row.get("lens") or "")
            replay = row.get("replay")
            if (
                row.get("action_type") != "launch"
                or lens not in launches
                or not isinstance(replay, Mapping)
            ):
                continue
            reviewer = str(row.get("reviewer_request_id") or "")
            if self._replay_voided_by_recovery(
                launches[lens].descriptor["chain_identity"], lens,
                {**replay, "reviewer_request_id": reviewer},
            ):
                voided[lens] = reviewer
        return voided

    def _reconciled_lens_attempts(
        self,
        action: review_lifecycle.ReviewAction,
        states: Mapping[tuple[str, str], tuple[str, str]],
    ) -> tuple[list[dict[str, Any]], str]:
        """This lens's attempts, and the binding fault that stopped reading them.

        ``launched`` is a claim about a process. When no action row drives the
        lens, as after a settlement relaunch, nothing else ever tests that
        claim, so a dead reviewer is retired here and reported like any other.
        """
        attempts = self._route_attempts(action.chain_id, action.lens)
        launch_state, _launch_failure = states.get(("launch", action.lens), ("", ""))
        accept_state, _accept_failure = states.get(("accept", action.lens), ("", ""))
        if (
            not attempts
            or attempts[-1]["state"] != "launched"
            or accept_state == "completed"
            or {launch_state, accept_state} & _LENS_DRIVING_ACTION_STATES
        ):
            return attempts, ""
        try:
            return self._reconcile_launched_attempt(action, attempts[-1]) or attempts, ""
        except RuntimeError as exc:
            # One bad binding is this lens's blocker, not the whole chain's fault.
            if str(exc) != _TERMINAL_ROUTE_BINDING_INVALID:
                raise
            return attempts, _TERMINAL_ROUTE_BINDING_INVALID

    def _launched_reviewer_proven_lost(self, attempt: Mapping[str, Any]) -> bool:
        """Whether this ``launched`` attempt's reviewer is PROVEN gone, unreported.

        NF-2026-03003. The proof is restart recovery's own (NF-2026-02859): the
        merged ledger row of the attempt's request, judged by pid plus creation
        time for a reviewer still reading running, or already settled by the
        reconciler as a vanished process. A ledger row naming another request,
        task or route, an unreadable status or ledger, and any identity that is
        not a proven mismatch all answer ``False``: liveness is never guessed,
        so an unknown reviewer is left exactly where it is.
        """
        from . import restart_recovery  # restart_recovery imports this module

        request_id = str(attempt.get("reviewer_request_id") or "")
        if str(attempt.get("state") or "") != "launched" or not request_id:
            return False
        # The ledger reader is the live ProcessManager's, not part of the
        # ``Manager`` protocol: a manager without one can never prove a death.
        observer: Any = self.manager
        read_events = getattr(observer, "_request_events", None)
        if not callable(read_events):
            return False
        try:
            status = self.manager.status(request_id)
            events = read_events(request_id)
            if not isinstance(status, Mapping) or not events:
                return False
            row = restart_recovery._merged_row(observer, request_id, events[-1])
            if not self._attempt_route_binding_matches(row, attempt):
                return False
            state = str(status.get("state") or "")
            if state in _REVIEWER_RUNNING_STATES:
                return restart_recovery._not_lost_reason(row) == ""
            return (
                state in _REVIEWER_MECHANICAL_TERMINAL_STATES
                and restart_recovery._settled_as_lost(row)
            )
        except Exception:  # noqa: BLE001 -- unreadable is unknown, never dead
            return False

    def _lost_reviewer_absence(
        self,
        action: review_lifecycle.ReviewAction,
        states: Mapping[tuple[str, str], tuple[str, str]],
    ) -> tuple[tuple[str, str], dict[str, Any]] | None:
        """``((kind, reason), attempt)`` when the lens's reviewer died unreported.

        NF-2026-03003: the first proven loss on a lens is an absent lens, owed
        its one relaunch; a loss after a lost-reviewer relaunch is the lens's
        named blocker. The once-marker is the route-attempt history, because a
        relaunch that held records nothing in the lens blocker table.
        """
        accept_state, _accept_failure = states.get(("accept", action.lens), ("", ""))
        if accept_state == "completed":
            return None
        attempts = self._route_attempts(action.chain_id, action.lens)
        if not attempts or not self._launched_reviewer_proven_lost(attempts[-1]):
            return None
        if any(
            row["state"] == "retired" and _reviewer_process_lost(row["failure_reason"])
            for row in attempts[:-1]
        ):
            return (_LENS_BLOCKED, _REVIEWER_PROCESS_LOST_AGAIN), attempts[-1]
        return (_LENS_RELAUNCH, _REVIEWER_PROCESS_LOST), attempts[-1]

    def _retire_lost_reviewer(
        self,
        action: review_lifecycle.ReviewAction,
        attempt: Mapping[str, Any],
        budget: _LensRelaunchBudget,
    ) -> bool:
        """Retire the dead reviewer's exact attempt, only when a relaunch can follow.

        Left ``launched``, the planner would resume it and invoke the dead
        reviewer task again. Out of budget, or with a reviewer already bound
        for the lens elsewhere, it stays as it is for the next pass to probe.
        """
        if budget.remaining <= 0 or self._lens_reviewer_is_bound(action):
            return False
        return self._retire_route_attempt(
            action, attempt, _REVIEWER_PROCESS_LOST + _SAME_ROUTE_RETRY_MARKER,
        )

    def _settle_chain_lenses(
        self, chain_id: int, now: datetime, budget: _LensRelaunchBudget,
    ) -> None:
        launches = {
            action.lens: action
            for action in review_lifecycle.actions_for_chain(self.db_path, chain_id)
            if action.action_type == "launch"
        }
        states = self._outbox_lens_states(chain_id)
        receipts = self._receipts(chain_id)
        voided = self._recovery_voided_replays(launches, receipts)
        findings: list[tuple[str, str, str]] = []
        lost: dict[str, dict[str, Any]] = {}
        blocked_lens = ""
        for lens in required_lenses(self.db_path, chain_id):
            dead = self._lost_reviewer_absence(launches[lens], states)
            if dead is not None:
                # NF-2026-03003: probed before reconciliation, which would
                # retire a settled-as-lost reviewer to a generic blocker.
                absence, lost[lens] = dead
            else:
                attempts, binding_fault = self._reconciled_lens_attempts(
                    launches[lens], states,
                )
                absence = (
                    (_LENS_BLOCKED, binding_fault) if binding_fault
                    else self._lens_absence(
                        lens, states, receipts, attempts, blocked_lens,
                        replay_voided=voided.get(lens),
                    )
                )
            if absence is not None:
                findings.append((lens, *absence))
                blocked_lens = blocked_lens or lens
        if not findings:
            return
        first = launches[findings[0][0]]
        decided = self._target_left_review(
            str(first.descriptor["chain_identity"]["target_task_id"])
        )
        if decided:
            self._store_lens_blocker(chain_id, _LENS_NOT_OWED, "target_left_review:" + decided, now)
            return
        # The same gate a launch passes: nothing is owed to a candidate that was
        # superseded, and nothing can be said yet about one not ready for review.
        readiness = self._launch_readiness(first)
        if readiness["outcome"] in {"obsolete", "terminal"}:
            self._store_lens_blocker(chain_id, _LENS_NOT_OWED, str(readiness["reason"]), now)
            return
        if readiness["outcome"] != "ready":
            return
        recorded = self._lens_blocker_reasons(chain_id)
        for lens, kind, reason in findings:
            if kind == _LENS_RELAUNCH:
                # A waiting record says only that an earlier lens held this one
                # back, and spends nothing of the relaunch this lens is owed.
                if lens in recorded and not recorded[lens].startswith(_LENS_WAITING_PREFIX):
                    continue  # Its one relaunch is spent and the reason is on record.
                for attempt in self._route_attempts(chain_id, lens) if voided.get(lens) else ():
                    # NF-2026-02945: the route attempt recording the voided
                    # replay is not this lens's reviewer; retire it so the
                    # relaunch plans a fresh one instead of resuming it.
                    if str(attempt["reviewer_request_id"] or "") == voided[lens]:
                        self._retire_route_attempt(
                            launches[lens], attempt, "replay_predates_recovery",
                        )
                if lens in lost and not self._retire_lost_reviewer(
                    launches[lens], lost[lens], budget,
                ):
                    # NF-2026-03003: nothing can launch for it this pass; the
                    # dead attempt stays as it is and the next pass probes it.
                    continue
                reason = self._relaunch_absent_lens(launches[lens], budget)
                if not reason:
                    continue
            bounded = str(reason)[:_LENS_REASON_LIMIT]
            if recorded.get(lens) != bounded:
                self._record_lens_blocker(launches[lens], bounded, now)

    def _lens_reviewer_is_bound(self, action: review_lifecycle.ReviewAction) -> bool:
        """Whether a reviewer outside this chain's attempts already answers for the lens.

        The launcher's own binding read, so a reviewer started by hand counts,
        unless its terminal substatus shows it failed. It scans every reviewer
        card, so it is asked only when a launch is about to happen.

        NF-2026-02925: the binding is keyed on (target task, target request)
        and the lens, so a reviewer launched by hand, or by an earlier chain of
        the same request (any claim epoch, any packet), counts. Reviewers this
        chain's own route attempts started are excluded: they are this launch
        resuming, not a second reviewer.
        """
        from . import process_launcher_accept_review

        repo = getattr(self.manager, "repo", None)
        if repo is None:
            # Fail closed: a binding that cannot be read never licenses a
            # launch, so a missing repo counts as bound and the launch defers.
            return True
        identity = action.descriptor["chain_identity"]
        standing = {"", *_REVIEWER_SEALED_EVENT_STATES}
        own = {
            str(attempt["reviewer_task_id"] or "")
            for attempt in self._route_attempts(action.chain_id, action.lens)
        }
        return any(
            row["lens"] == action.lens
            and row["terminal_substatus"] in standing
            and row["task_id"] not in own
            for row in process_launcher_accept_review.bound_reviewer_rows(
                repo,
                str(identity["target_task_id"]),
                str(identity["target_request_id"]),
            )
        )

    def _relaunch_absent_lens(
        self, action: review_lifecycle.ReviewAction, budget: _LensRelaunchBudget,
    ) -> str:
        """The lens's one relaunch: ``""`` when nothing more is owed this pass.

        Otherwise why it could not launch. Out of budget means the next pass
        decides, so nothing is said about it here.
        """
        if budget.remaining <= 0 or self._lens_reviewer_is_bound(action):
            return ""
        budget.remaining -= 1
        budget.failed += 1  # Until the launch is seen to have held.
        try:
            self._launch_with_successor(action, self._plan_route_attempt(action))
        except RuntimeError as exc:
            if _is_capacity_deferral(exc):
                # NF-2026-03184: a full host says nothing about the lens. Give
                # back the relaunch and the failed count, record no blocker,
                # and let a later pass with a free slot launch it.
                budget.remaining += 1
                budget.failed -= 1
                return ""
            return reviewer_launch_refusal.launch_exception_reason(exc)
        attempts = self._route_attempts(action.chain_id, action.lens)
        if attempts and attempts[-1]["state"] == "launched":
            budget.failed -= 1
            budget.completed += 1
            return ""
        reason = str(attempts[-1]["failure_reason"] or "") if attempts else ""
        return reason or "lens_relaunch_unacknowledged"

    def _record_lens_blocker(
        self, action: review_lifecycle.ReviewAction, reason: str, now: datetime,
    ) -> None:
        """Put the reason on the target, then remember it was said.

        Event first: if the append raises, nothing is remembered, and the next
        pass says it again.
        """
        self._append_lens_blocked_event(action, action.lens, reason, now)
        self._store_lens_blocker(action.chain_id, action.lens, reason, now)

    def _append_lens_blocked_event(
        self, action: review_lifecycle.ReviewAction, lens: str, reason: str, now: datetime,
    ) -> None:
        append = getattr(self.manager, "_append_event", None)
        if callable(append):
            append(_lens_blocked_event(
                action.descriptor["chain_identity"], lens, reason, now,
                action_id=action.action_id, chain_id=action.chain_id,
            ))

    def _linked_needfix_rows(self, target_task_id: str) -> list[dict[str, Any]]:
        """Return every durable NeedFix row already bound to this exact task."""
        linked: list[dict[str, Any]] = []
        for status in ("task_created", "resolved"):
            offset = 0
            while True:
                page = needfix_store.list_needfix(
                    self.manager.repo,
                    status=status,
                    include_archived=True,
                    limit=500,
                    offset=offset,
                    order_by="created_at",
                    order_dir="ASC",
                )
                linked.extend(
                    row
                    for row in page
                    if str(row.get("converted_task_id") or "") == target_task_id
                )
                if len(page) < 500:
                    break
                offset += len(page)
        return linked

    def _target_sealed_hashes(
        self, target_task_id: str, candidate_sha256: str
    ) -> Mapping[str, Any] | None:
        """NF-2026-01068: the target's sealed ``changed_path_hashes``, or None.

        Read from the target card and admitted only when their canonical digest
        IS this chain's ``candidate_sha256``, so a blind report is judged
        against exactly the bytes it was launched for. Unreadable or unbound
        hashes return None, which leaves the pre-binding blind rule in force.
        """
        if not target_task_id or not candidate_sha256:
            return None
        try:
            status = task_engine.show_task(self.manager.repo, target_task_id)
            if status.get("returncode") != 0:
                return None
            card = json.loads(str(status.get("stdout") or ""))
        except Exception:  # noqa: BLE001 -- unreadable is "no binding", never sighted
            return None
        hashes = _sealed_hashes(card)
        if hashes is None or candidate_digest(hashes) != candidate_sha256:
            return None
        return hashes

    def _receipt(self, action: review_lifecycle.ReviewAction, **payload: Any) -> dict[str, Any]:
        result = payload.pop("result", {})
        bounded_result = {
            key: result[key] for key in ("ok", "already_accepted", "already_reserved",
                                         "request_id", "task_id", "state") if key in result
        }
        return {
            "schema_id": RECEIPT_SCHEMA,
            "action_id": action.action_id,
            "action_index": action.action_index,
            "action_type": action.action_type,
            "lens": action.lens,
            "descriptor_sha256": action.descriptor_sha256,
            "target_task_id": action.descriptor["target_task_id"],
            "target_request_id": action.descriptor["target_request_id"],
            **payload,
            "result": bounded_result,
        }

    def _validate_receipt(self, action: review_lifecycle.ReviewAction,
                          receipt: Mapping[str, Any]) -> None:
        if (
            receipt.get("schema_id") != RECEIPT_SCHEMA
            or receipt.get("action_id") != action.action_id
            or receipt.get("action_index") != action.action_index
            or receipt.get("action_type") != action.action_type
            or receipt.get("lens") != action.lens
            or receipt.get("descriptor_sha256") != action.descriptor_sha256
            or receipt.get("target_task_id") != action.descriptor["target_task_id"]
            or receipt.get("target_request_id") != action.descriptor["target_request_id"]
        ):
            raise RuntimeError("external_receipt_binding_invalid")
        encoded = json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        if len(encoded.encode("utf-8")) > MAX_RECEIPT_BYTES:
            raise RuntimeError("external_receipt_too_large")

    def _receipts(self, chain_id: int) -> list[dict[str, Any]]:
        return list(review_lifecycle.completed_receipts_for_chain(self.db_path, chain_id))

    @staticmethod
    def _review_receipt(
        action: review_lifecycle.ReviewAction,
        status: Mapping[str, Any],
        reviewer_request: str,
        reviewer_task: str,
        identity: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if status.get("ok") is not True or status.get("state") != "review_ready":
            raise RuntimeError(_REVIEWER_TERMINAL_RECEIPT_MISSING)
        event = status.get("latest_event")
        card = status.get("task_card")
        if not isinstance(event, Mapping) or not isinstance(card, Mapping):
            raise RuntimeError(_REVIEWER_TERMINAL_RECEIPT_MISSING)
        terminal = card.get("terminal_review")
        evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
        event_receipt = event.get("quality_review_receipt")
        card_receipt = evidence.get("quality_review_receipt") if isinstance(evidence, Mapping) else None
        if not isinstance(card_receipt, Mapping):
            raise RuntimeError(_REVIEWER_TERMINAL_RECEIPT_MISSING)
        # The task card is the durable terminal authority.  Process events may
        # omit the receipt (the live VS Code LM finalizer does), but when an
        # event copy is present it must still agree byte-for-byte with the
        # card's sealed evidence.
        if event_receipt is not None and (
            not isinstance(event_receipt, Mapping) or event_receipt != card_receipt
        ):
            raise RuntimeError("reviewer_terminal_receipt_mismatch")
        receipt = json.loads(json.dumps(card_receipt, ensure_ascii=False))
        target, reviewer, report, authority = (
            receipt.get("target"), receipt.get("reviewer"),
            receipt.get("report"), receipt.get("authority"),
        )
        # A replayed report was written against the SOURCE chain's target
        # request, not this one, so the caller supplies that identity. Every
        # other binding below -- the reviewer's own request/task, its provider,
        # the lens, the read-only authority, the sealed packet digest and the
        # submission counters -- is checked exactly as it is for a fresh run.
        identity = identity if identity is not None else action.descriptor["chain_identity"]
        if not all(isinstance(value, dict) for value in (target, reviewer, report, authority)):
            raise RuntimeError("reviewer_receipt_shape_invalid")
        # TWO DIGESTS OF TWO DIFFERENT OBJECTS.
        #
        # ``identity["packet_sha256"]`` is the ATTEMPT-ARTIFACT MANIFEST digest
        # (``candidate_registration`` sets it from
        # ``attempt_artifact_manifest.manifest_sha256``); ``receipt`` carries the
        # REVIEW-PACKET digest that ``quality_reviewer.verify_reviewer_receipt``
        # recomputes over the packet body. Comparing them could never be equal:
        # measured over the live store, 0 of 627 chain packet digests appear
        # among the 958 distinct receipt digests, and across the 103 receipts
        # whose target request owns a chain, 0 matched and 103 differed. The
        # branch was reachable only in tests, which put ``"a" * 64`` on both
        # sides.
        #
        # The receipt's true counterpart is on the reviewer's own card:
        # ``terminal_review.evidence.quality_review.packet_sha256`` is the digest
        # of the packet THIS repository sealed and handed to THIS reviewer. That
        # comparison is a real one -- it holds in 2,219 of 2,219 stored reviewer
        # cards, with the lens matching in all 2,219 -- and it proves what the
        # broken one meant to: the report was written against the packet the
        # chain's own launch produced, for this lens, bound to this target.
        binding = evidence.get("quality_review") if isinstance(evidence, Mapping) else None
        if not isinstance(binding, Mapping):
            raise RuntimeError("reviewer_packet_binding_missing")
        review_packet_sha256 = str(binding.get("packet_sha256") or "")
        if not re.fullmatch(r"[0-9a-f]{64}", review_packet_sha256):
            raise RuntimeError("reviewer_packet_binding_invalid")
        if (
            str(binding.get("target_request_id") or "") != identity["target_request_id"]
            or str(binding.get("target_task_id") or "") != identity["target_task_id"]
            or str(binding.get("target_claim_epoch") or "") != identity["claim_epoch"]
            or str(binding.get("lens") or "") != action.lens
        ):
            raise RuntimeError("reviewer_packet_binding_invalid")
        if (
            receipt.get("packet_sha256") != review_packet_sha256
            or target.get("request_id") != identity["target_request_id"]
            or target.get("task_id") != identity["target_task_id"]
            or str(target.get("claim_epoch")) != identity["claim_epoch"]
            or reviewer.get("request_id") != reviewer_request
            or reviewer.get("task_id") != reviewer_task
            or reviewer.get("provider") != status.get("adapter_id")
            or report.get("provider") != status.get("adapter_id")
            or report.get("lens") != action.lens
            or report.get("read_only") is not True
            or report.get("can_mutate_repo") is not False
            or not isinstance(report.get("findings"), list)
            or authority != {
                "process_identity_verified": True,
                "audit_verified": True,
                "terminal_state": "review_ready",
            }
            or not re.fullmatch(r"[0-9a-f]{64}", str(receipt.get("submission_id") or ""))
            or receipt.get("physical_submission_count") != 1
            or receipt.get("logical_submission_count") != 1
        ):
            raise RuntimeError("reviewer_receipt_binding_invalid")
        if not all(isinstance(finding, dict) for finding in report["findings"]):
            raise RuntimeError("reviewer_findings_invalid")
        return receipt

    @staticmethod
    def _lens_receipt(receipts: list[dict[str, Any]], lens: str,
                      action_type: str) -> dict[str, Any]:
        matches = [r for r in receipts if r.get("lens") == lens
                   and r.get("action_type") == action_type]
        if len(matches) != 1:
            raise RuntimeError("reviewer_receipt_missing_or_duplicate")
        return matches[0]

    @staticmethod
    def _require_ok(result: Mapping[str, Any], prefix: str) -> None:
        if result.get("ok") is not True:
            detail = result.get("error") or result.get("stderr") or "unknown"
            raise RuntimeError(prefix + ":" + str(detail))

    def _target_left_review(self, task_id: str) -> str:
        """Canonical status once the target is no longer a review surface.

        Returns "" when the target can still be driven through review AND when
        the card cannot be read at all -- an unreadable card must never cause
        an action to be retired, only a card that is readably decided.
        """
        try:
            status = task_engine.show_task(self.manager.repo, task_id)
            if status.get("returncode") != 0:
                return ""
            card = json.loads(str(status.get("stdout") or ""))
        except Exception:
            return ""
        if not isinstance(card, dict):
            return ""
        canonical = task_store.canonical_status(card)
        return "" if canonical in REVIEWABLE_TARGET_STATUSES else str(canonical)

    def _archive_superseded_attempts(
        self, chain_id: int, lens: str, accepted_reviewer_task: str,
        accepted_request: str,
    ) -> None:
        """NF-2026-02404: archive each earlier route attempt of this chain+lens.

        Every attempt whose reviewer task is not the accepted one and is not
        already archived is superseded by the accepted reviewer. Best-effort per
        card: a failure reading the history or archiving one attempt never fails
        the archive action or the accepted reviewer's own archive.
        """
        try:
            attempts = self._route_attempts(int(chain_id), str(lens))
        except Exception:  # noqa: BLE001 - history unreadable: nothing superseded here
            return
        for attempt in attempts:
            task = str(attempt.get("reviewer_task_id") or "")
            if not task or task == accepted_reviewer_task or self._is_archived(task):
                continue
            try:
                task_engine.archive_task(
                    self.manager.repo, task, actor="system",
                    reason=f"superseded reviewer attempt:verified_by:{accepted_request}",
                )
            except Exception:  # noqa: BLE001 - one attempt's failure is not the action's
                continue

    def _is_archived(self, task_id: str) -> bool:
        try:
            status = task_engine.show_task(self.manager.repo, task_id)
            if status.get("returncode") != 0:
                return False
            card = json.loads(str(status.get("stdout") or ""))
        except Exception:
            return False
        return bool(str(card.get("archived_at") or "").strip())

    @staticmethod
    def _reviewer_task_id(
        identity: Mapping[str, Any], lens: str, *, attempt_index: int = 1
    ) -> str:
        attempt = max(1, int(attempt_index))
        payload: dict[str, Any] = {"identity": dict(identity), "lens": lens}
        # Preserve every existing first-attempt identity. Successors add their
        # ordinal to the preimage and therefore become distinct canonical cards.
        if attempt > 1:
            payload["route_attempt"] = attempt
        preimage = json.dumps(payload,
                              sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        digest = hashlib.sha256(preimage.encode()).hexdigest()[:24].upper()
        return sdlc_phase_timeline.REVIEWER_TASK_ID_PREFIX + digest


# NF-2026-02896: a reviewer card whose subject is closed has nothing left to
# decide, yet a blocked one stayed on the open-card list forever.
# ``blocked`` is deliberately absent: a blocked subject can still be reworked.
SUBJECT_CLOSED_STATUSES = frozenset({"finished", "archived", "superseded"})
# The reviewer states that are archived. A pending or processing reviewer may
# still run and is never archived here.
ORPHAN_REVIEWER_STATUSES = ("blocked", "review")
ORPHAN_REVIEWER_SCAN_LIMIT = 5000
ORPHAN_REVIEWER_ARCHIVE_LIMIT = 200


def _reviewer_title_subject(card: Mapping[str, Any]) -> str:
    """The subject an older reviewer card names only in its canonical title."""
    from . import quality_reviewer

    title = str(card.get("title") or "")
    # A title at the bound may be truncated, and a cut id is never guessed.
    if len(title) >= quality_reviewer.REVIEWER_CARD_TITLE_MAX_CHARS:
        return ""
    subject = title.rpartition(" review for ")[2]
    canonical = subject and any(
        title == quality_reviewer.reviewer_card_title(lens=lens, target_task_id=subject)
        for lens in LENSES
    )
    return subject if canonical else ""


def reviewer_subject_task_id(card: Mapping[str, Any]) -> str:
    """The one subject a reviewer card is bound to; "" when it names none or two."""
    if str(card.get("topic") or "") != "quality_review":
        return ""
    named = {str(card.get("review_target_task_id") or "")}
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    for holder in (card, evidence):
        binding = holder.get("quality_review") if isinstance(holder, Mapping) else None
        if isinstance(binding, Mapping):
            named.add(str(binding.get("target_task_id") or ""))
    named.discard("")
    if not named:
        return _reviewer_title_subject(card)
    return named.pop() if len(named) == 1 else ""


def closed_subject_status(repo: Path, subject_task_id: str) -> str:
    """The subject's status when it is closed, else "".

    A missing or unreadable subject is not closed: its reviewers stay as they are.
    """
    if not subject_task_id:
        return ""
    try:
        card = task_store.get_task(repo, subject_task_id)
        status = task_store.canonical_status(card) if card else ""
    except Exception:  # noqa: BLE001 - unreadable is never "closed"
        return ""
    return status if status in SUBJECT_CLOSED_STATUSES else ""


def is_orphan_reviewer_row(repo: Path, row: Mapping[str, Any]) -> bool:
    """Whether a listed card is a reviewer of a closed subject."""
    if str(row.get("topic") or "") != "quality_review":
        return False
    try:
        card = task_store.get_task(repo, str(row.get("task_id") or ""))
    except Exception:  # noqa: BLE001 - an unreadable card is left listed
        return False
    return bool(card) and bool(closed_subject_status(repo, reviewer_subject_task_id(card)))


def archive_orphan_reviewer_cards(
    repo: Path, *, subject_task_id: str | None = None,
    limit: int = ORPHAN_REVIEWER_ARCHIVE_LIMIT,
) -> dict[str, list[str]]:
    """Archive blocked and review reviewer cards whose subject is closed.

    ``subject_task_id`` narrows the pass to the card just decided; ``None``
    sweeps every subject. Bounded, idempotent and never raising. The archive
    keeps the card and its events, and itself refuses a running reviewer.
    """
    outcome: dict[str, list[str]] = {"archived": [], "errors": []}
    if subject_task_id is not None and not closed_subject_status(repo, subject_task_id):
        return outcome
    try:
        rows = [
            row
            for status in ORPHAN_REVIEWER_STATUSES
            for row in task_store.list_tasks(
                repo, status=status, limit=ORPHAN_REVIEWER_SCAN_LIMIT
            )
            if row.get("topic") == "quality_review"
        ]
    except Exception as exc:  # noqa: BLE001 - reported, the caller's work stands
        outcome["errors"].append(f"reviewer_scan_failed:{type(exc).__name__}")
        return outcome
    for row in rows:
        if len(outcome["archived"]) >= limit:
            break
        task_id = str(row.get("task_id") or "")
        try:
            card = task_store.get_task(repo, task_id)
            # A reviewer relaunched since the scan is running: never archived.
            if not card or str(card.get("status") or "") not in ORPHAN_REVIEWER_STATUSES:
                continue
            subject = reviewer_subject_task_id(card)
            if subject_task_id is not None and subject != subject_task_id:
                continue
            status = closed_subject_status(repo, subject)
            if not status:
                continue
            result = task_engine.archive_task(
                repo, task_id, actor="system",
                reason=f"reviewer_subject_closed:{subject}:{status}",
            )
        except Exception as exc:  # noqa: BLE001 - one card's failure is not the pass's
            outcome["errors"].append(f"{task_id}:{type(exc).__name__}")
            continue
        if result.get("ok") is True:
            outcome["archived"].append(task_id)
        else:
            outcome["errors"].append(f"{task_id}:{result.get('stderr') or 'archive_refused'}")
    return outcome


def archive_closed_subject_reviewers(
    task_id: str, repo: str | Path | None, default_repo: Callable[[], Path]
) -> dict[str, Any]:
    """Archive the reviewers of a decided card that is now closed.

    Never raises; ``{}`` when there was nothing to report. ``default_repo``
    resolves the process repository when ``repo`` is ``None``.
    """
    try:
        root = default_repo() if repo is None else Path(repo)
        outcome = archive_orphan_reviewer_cards(root, subject_task_id=str(task_id or ""))
        return {"orphan_reviewer_cards": outcome} if any(outcome.values()) else {}
    except Exception as exc:  # noqa: BLE001 - the decision already committed
        return {"orphan_reviewer_error": type(exc).__name__}


def orphan_reviewer_hygiene_fields(repo: Path) -> dict[str, Any]:
    """The hygiene-pass result fields for one bounded orphan reviewer sweep.

    NF-2026-02896: archives reviewers orphaned before their subject's close
    archived them, and reviewers of subjects the same pass just archived.
    ``{}`` when nothing was archived; a sweep failure is raised to the caller,
    whose hygiene pass reports it.
    """
    orphans = archive_orphan_reviewer_cards(repo)
    return {"orphan_reviewer_cards": orphans} if any(orphans.values()) else {}
