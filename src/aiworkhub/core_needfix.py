"""NeedFix manager API, extracted from ``core`` (NF-2026-02911).

``core.py`` sat 18 lines under its ``CORE_MAX_LINES`` ratchet, so the NeedFix
block -- ``_needfix_store_module`` through
``needfix_reopen_superseded_task_link``, including ``NeedfixListing``,
``NeedfixCount``, the bounded previewed-plan cache and the integrated-commit
verifier -- moved here verbatim.  ``core`` re-binds every moved name, so
``core.<name>`` is the identical object and every caller keeps using
``core.<name>``.

This module never imports ``core`` at import time (``core`` imports it).  Each
moved function re-binds the ``core`` module-level collaborators it reads from
the ``core`` module object on entry instead of importing them here, because the
test suite monkeypatches ``core`` (``repo_root``, ``_needfix_store_module``,
``create_task`` ...) and a name captured at import time would leave those
patches pointing at code this module no longer calls -- silently, with the
tests still green.
"""

from __future__ import annotations

import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Mapping

# The union of every moved function's ``name = _core.name`` re-binds: the
# complete runtime free-variable set of the moved bodies on ``core``.  ``Any``
# and ``Path`` appear only in annotations, which are never evaluated, so they
# resolve from this module's own imports and are deliberately NOT re-bound;
# ``Mapping`` is also used at runtime (``isinstance``), so it is re-bound like
# the rest.  ``NEEDFIX_BODY_MAX_BYTES`` is read only by a default argument,
# evaluated once at definition time, so it is not a body seam either.
NEEDFIX_SEAM_NAMES: tuple[str, ...] = (
    "Mapping",
    "NeedfixCount",
    "NeedfixListing",
    "PREVIEWED_PLAN_CACHE_MAX_ENTRIES",
    "PREVIEWED_PLAN_TTL_SECONDS",
    "_INTEGRATED_COMMIT_GIT_TIMEOUT_SECONDS",
    "_INTEGRATED_COMMIT_RE",
    "_NEEDFIX_BODY_KEYS",
    "_canonical_task",
    "_evidence_identity",
    "_needfix_ingest_module",
    "_needfix_store_module",
    "_previewed_plan",
    "_previewed_plan_counters",
    "_previewed_plan_lock",
    "_previewed_plans",
    "_remember_previewed_plan",
    "_validation_roles_requirement",
    "_verify_integrated_commit",
    "create_task",
    "re",
    "repo_root",
    "subprocess",
    "task_store",
    "time",
)


def _needfix_store_module():
    from . import needfix_store

    return needfix_store


def _needfix_ingest_module():
    from . import needfix_ingest

    return needfix_ingest


class NeedfixListing(list):
    """A NeedFix listing that also states whether read-time derivation ran.

    Subclasses ``list`` so every existing caller -- the ``needfix_list`` MCP
    tool typed ``list[dict]`` and the dashboard webview that iterates the rows
    -- keeps working unchanged, while ``derived``/``underived_reason`` tell a
    caller when the linked-card active state could NOT be resolved (no ready
    task store) instead of passing raw stored rows off as an authoritative
    active set. See ``needfix_store.ACTIVE_STATE_DEFINITION``.
    """

    __slots__ = ("derived", "underived_reason")

    def __init__(self, items, *, derived: bool, underived_reason: str | None):
        super().__init__(items)
        self.derived = bool(derived)
        self.underived_reason = underived_reason


class NeedfixCount(int):
    """A NeedFix count that also states whether read-time derivation ran.

    Subclasses ``int`` so the ``needfix_count`` MCP tool typed ``-> int`` and
    every arithmetic caller keep working, while ``derived``/``underived_reason``
    distinguish a derived active count from a raw fallback total taken when no
    ready task store could resolve the linked-card state.
    """

    def __new__(cls, value: int, *, derived: bool, underived_reason: str | None):
        obj = super().__new__(cls, int(value))
        obj.derived = bool(derived)
        obj.underived_reason = underived_reason
        return obj


def needfix_list(
    status: str | None = None,
    kind: str | None = None,
    severity: str | None = None,
    include_archived: bool = False,
    limit: int = 100,
    offset: int = 0,
    order_by: str = "created_at",
    order_dir: str = "DESC",
    query: str = "",
) -> "NeedfixListing":
    """Operator-facing NeedFix listing, derived at read time by default.

    Routes through ``needfix_ingest.list_active`` so a record whose linked card
    has landed (or is owned by an in-flight task) is hidden without any caller
    remembering to pass task-store hooks -- derivation is the default door, not
    an opt-in a surface can forget. The return is a ``list`` subclass so the
    ``needfix_list`` MCP tool and the dashboard webview keep receiving an
    iterable list of rows, while ``derived``/``underived_reason`` on it say when
    the active state could not be resolved (no ready task store) rather than
    silently presenting raw rows as an authoritative active set.

    An explicit ``status``/``kind``/``severity`` filter is a raw field browse
    (a terminal status is never in the derived active set), so it returns the
    raw filtered rows marked ``derived=False`` -- not silently, the reason says
    so -- rather than an empty derived page. A non-blank ``query`` (id/title
    substring, before paging) routes through ``needfix_store.operator_list_active``;
    with ``include_archived`` it is a raw browse too, since the active set never
    holds an archived row (NF-2026-03262).
    """
    from . import core as _core
    NeedfixListing = _core.NeedfixListing
    _needfix_ingest_module = _core._needfix_ingest_module
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    window = dict(include_archived=include_archived, limit=limit, offset=offset, order_by=order_by, order_dir=order_dir)
    if status is not None or kind is not None or severity is not None or (include_archived and query.strip()):
        ns = _needfix_store_module()
        rows = ns.list_needfix(repo_root(), status=status, kind=kind, severity=severity, query=query, **window)
        return NeedfixListing(rows, derived=False, underived_reason=ns.RAW_FILTER_UNDERIVED_REASON)
    if query.strip():
        report = _needfix_store_module().operator_list_active(repo_root(), query=query, **window)
    else:
        report = _needfix_ingest_module().list_active(repo_root(), **window)
    return NeedfixListing(
        report["items"],
        derived=report.get("derived", False),
        underived_reason=report.get("underived_reason"),
    )


def needfix_show(needfix_id: str) -> dict[str, Any]:
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.get_needfix(repo_root(), needfix_id)


# NF-2026-01447: needfix_show was measured at avg 4 KB over 51 calls, max
# 12 KB, almost all of it the filer-authored bodies. Past this cap a body is
# replaced by its own identity so the row stays addressable; the authoritative
# row from :func:`needfix_show` is unchanged, and this projection is applied at
# the MCP boundary by callers that ask for it.
NEEDFIX_BODY_MAX_BYTES = 1024
_NEEDFIX_BODY_KEYS = ("description", "evidence", "scope", "provenance")


def needfix_bodies_bounded(
    row: Mapping[str, Any],
    *,
    full: bool = False,
    max_bytes: int = NEEDFIX_BODY_MAX_BYTES,
) -> dict[str, Any]:
    """Return ``row`` with each oversized filer-authored body folded.

    The fold is per body and only when that body's own canonical JSON exceeds
    :data:`NEEDFIX_BODY_MAX_BYTES`, so a short description is still returned
    verbatim. A folded body reports ``{summarized, bytes, length, sha256}``:
    ``bytes`` is its canonical JSON size, ``length`` its character or entry
    count. ``full=True`` returns an exact copy.
    """
    from . import core as _core
    _NEEDFIX_BODY_KEYS = _core._NEEDFIX_BODY_KEYS
    _evidence_identity = _core._evidence_identity

    result = dict(row)
    if full:
        return result
    for key in _NEEDFIX_BODY_KEYS:
        value = result.get(key)
        if not isinstance(value, (str, list, dict)) or not value:
            continue
        size, digest = _evidence_identity(value)
        if size <= max_bytes:
            continue
        result[key] = {
            "summarized": True,
            "bytes": size,
            "length": len(value),
            "sha256": digest,
        }
    return result


def needfix_add(
    title: str,
    description: str,
    scope: str | None = None,
    provenance: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
    status: str = "captured",
    kind: str = "other",
    severity: str = "medium",
    tags: list[str] | None = None,
    scope_files: list[str] | None = None,
    scope_symbols: list[str] | None = None,
    evidence_refs: list[str] | None = None,
    readiness_score: int = 0,
) -> dict[str, Any]:
    """Manager mutation entry point. Distinct from worker capture authority."""
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.add_needfix(
        repo_root(),
        title=title,
        description=description,
        scope=scope,
        provenance=provenance,
        evidence=evidence,
        status=status,
        kind=kind,
        severity=severity,
        tags=tags,
        scope_files=scope_files,
        scope_symbols=scope_symbols,
        evidence_refs=evidence_refs,
        readiness_score=readiness_score,
    )


def needfix_capture(
    title: str,
    description: str,
    scope: str | None = None,
    provenance: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
    kind: str = "other",
    severity: str = "medium",
    tags: list[str] | None = None,
    scope_files: list[str] | None = None,
    scope_symbols: list[str] | None = None,
    evidence_refs: list[str] | None = None,
    readiness_score: int = 0,
) -> dict[str, Any]:
    """Worker/unverified proposal entry point. Always lands as captured."""
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.capture_proposal(
        repo_root(),
        title=title,
        description=description,
        scope=scope,
        provenance=provenance,
        evidence=evidence,
        kind=kind,
        severity=severity,
        tags=tags,
        scope_files=scope_files,
        scope_symbols=scope_symbols,
        evidence_refs=evidence_refs,
        readiness_score=readiness_score,
    )


def needfix_triage(needfix_id: str, *, readiness_score: int | None = None, triage_note: str | None = None) -> dict[str, Any]:
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.triage_needfix(repo_root(), needfix_id, readiness_score=readiness_score, triage_note=triage_note)


def needfix_accept(needfix_id: str, *, readiness_score: int | None = None) -> dict[str, Any]:
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.accept_needfix(repo_root(), needfix_id, readiness_score=readiness_score)


def needfix_reject(needfix_id: str, *, reason: str) -> dict[str, Any]:
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.reject_needfix(repo_root(), needfix_id, reason=reason)


def retire_unlaunched_card(
    root: Any,
    task_id: str,
    reason: str,
    *,
    task_store: Any,
    ns: Any,
    close_requests: Any = None,
) -> dict[str, Any]:
    """Archive the never-launched pending card of a ``task_created`` NeedFix.

    NF-2026-02600. Fail closed: anything but a pristine pending card (never
    claimed, no launch request, not accepted) raises
    ``ns.NeedFixConflictError`` and nothing is written.  ``task_store.archive_task``
    adds its own refusal of a held launch reservation or a processing card.
    ``core.archive_task`` is deliberately not used: it refuses a card that an
    open NeedFix holds, and the NeedFix being closed is that holder.
    """
    card = task_store.get_task(root, task_id)
    if card is None:
        raise ns.NeedFixConflictError(f"needfix_close_unlaunched_card_not_found:{task_id}")
    status = task_store.canonical_status(card)
    if (
        status != "pending"
        or str(card.get("accepted_at") or "").strip()
        or not task_store.is_pristine_pending_card(card)
    ):
        raise ns.NeedFixConflictError(
            f"needfix_close_unlaunched_card_not_unlaunched:{task_id}:{status}"
        )
    ok, state = task_store.archive_task(
        root, task_id, actor="manager", reason=str(reason)[:200], operation="archived"
    )
    if not ok:
        raise ns.NeedFixConflictError(
            f"needfix_close_unlaunched_card_archive_refused:{task_id}:{state}"
        )
    outcome: dict[str, Any] = {"operation": "archived", "state": state}
    if close_requests is not None:
        closed = close_requests(task_id).get("never_launched_closed") or []
        outcome["never_launched_closed"] = ",".join(str(item) for item in closed)
    return outcome


def _unlaunched_card_retirer() -> Any:
    """The ``retire_card_fn`` the store calls for a ``task_created`` close."""
    from . import core as _core
    from . import process_launcher_ext2

    task_store = _core.task_store
    root = _core.repo_root()
    ns = _core._needfix_store_module()

    def retire(task_id: str, reason: str) -> dict[str, Any]:
        return retire_unlaunched_card(
            root,
            task_id,
            reason,
            task_store=task_store,
            ns=ns,
            close_requests=lambda tid: (
                process_launcher_ext2.close_never_launched_requests_after_decision(root, tid)
            ),
        )

    return retire


def needfix_mark_duplicate(needfix_id: str, duplicate_parent_id: str, *, reason: str | None = None) -> dict[str, Any]:
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.mark_duplicate(
        repo_root(),
        needfix_id,
        duplicate_parent_id,
        reason=reason,
        retire_card_fn=_unlaunched_card_retirer(),
    )


def needfix_defer(needfix_id: str, *, reason: str | None = None) -> dict[str, Any]:
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.defer_needfix(repo_root(), needfix_id, reason=reason)


def needfix_mark_task_planned(needfix_id: str) -> dict[str, Any]:
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.mark_task_planned(repo_root(), needfix_id)


def needfix_resolve(needfix_id: str, *, resolution_note: str | None = None) -> dict[str, Any]:
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.resolve_needfix(repo_root(), needfix_id, resolution_note=resolution_note)


def needfix_resolve_verified(needfix_id: str, *, resolution_note: str) -> dict[str, Any]:
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.resolve_verified_needfix(
        repo_root(),
        needfix_id,
        resolution_note=resolution_note,
        retire_card_fn=_unlaunched_card_retirer(),
    )


def needfix_update(
    needfix_id: str,
    *,
    title: str | None = None,
    description: str | None = None,
    scope: str | None = None,
    kind: str | None = None,
    severity: str | None = None,
    tags: list[str] | None = None,
    scope_files: list[str] | None = None,
    scope_symbols: list[str] | None = None,
    evidence: dict[str, Any] | None = None,
    evidence_refs: list[str] | None = None,
    readiness_score: int | None = None,
) -> dict[str, Any]:
    """Manager update of mutable NeedFix fields."""
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.update_needfix(
        repo_root(),
        needfix_id,
        title=title,
        description=description,
        scope=scope,
        kind=kind,
        severity=severity,
        tags=tags,
        scope_files=scope_files,
        scope_symbols=scope_symbols,
        evidence=evidence,
        evidence_refs=evidence_refs,
        readiness_score=readiness_score,
    )


def needfix_archive(needfix_id: str, reason: str | None = None) -> dict[str, Any]:
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.archive_needfix(repo_root(), needfix_id, reason=reason)


def needfix_restore(needfix_id: str, target_status: str = "captured") -> dict[str, Any]:
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.restore_needfix(repo_root(), needfix_id, target_status=target_status)


def needfix_purge(needfix_id: str, audit_reason: str) -> dict[str, Any]:
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.purge_needfix(repo_root(), needfix_id, audit_reason=audit_reason)


def needfix_count(status: str | None = None, kind: str | None = None, severity: str | None = None, breakdown: bool = False) -> "NeedfixCount | dict[str, Any]":
    """Operator-facing NeedFix count, derived at read time by default.

    Uses ``needfix_ingest.count_active`` -- the same resolved hooks and default
    filter as :func:`needfix_list` -- so the derived count and the derived list
    describe the same active set. An explicit ``status``/``kind``/``severity``
    filter is a raw field browse and returns the raw count marked
    ``derived=False``. When no ready task store can resolve the linked-card
    state the count is the raw total, marked underived (with a reason) so it is
    never mistaken for an authoritative active count. ``breakdown=True`` returns
    ``needfix_store.operator_count_breakdown``: ``{count, by_work_state, by_status}``.
    """
    from . import core as _core
    NeedfixCount = _core.NeedfixCount
    _needfix_ingest_module = _core._needfix_ingest_module
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    if breakdown:
        return _needfix_store_module().operator_count_breakdown(repo_root(), status=status, kind=kind, severity=severity)
    if status is not None or kind is not None or severity is not None:
        ns = _needfix_store_module()
        raw = ns.count_needfix(repo_root(), status=status, kind=kind, severity=severity)
        return NeedfixCount(raw, derived=False, underived_reason=ns.RAW_FILTER_UNDERIVED_REASON)
    ni = _needfix_ingest_module()
    report = ni.count_active(repo_root())
    if report.get("count") is None:
        return NeedfixCount(
            report.get("raw_total") or 0,
            derived=False,
            underived_reason=report.get("underived_reason"),
        )
    return NeedfixCount(report["count"], derived=True, underived_reason=None)


def needfix_events(needfix_id: str, limit: int = 100) -> list[dict[str, Any]]:
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.list_events(repo_root(), needfix_id, limit=limit)


# NF-2026-01447: convert refused ``plan_digest`` alone with "missing task_plan
# fields: runner, topic", so the manager resent the whole plan it had just
# previewed -- measured ~6 KB echoed three times on NF-2026-01452. Preview
# records the exact plan it signed, keyed by the digest it returned, and
# convert reuses it. Bounded and self-evicting: at most
# PREVIEWED_PLAN_CACHE_MAX_ENTRIES live entries, LRU-evicted, each expiring
# after PREVIEWED_PLAN_TTL_SECONDS, and never an authority -- it holds only the
# plan body, while the digest comparison in needfix_convert stays the gate.
PREVIEWED_PLAN_CACHE_MAX_ENTRIES = 32
PREVIEWED_PLAN_TTL_SECONDS = 3600.0
_previewed_plans: "OrderedDict[str, tuple[float, dict[str, Any]]]" = OrderedDict()
_previewed_plan_lock = threading.Lock()
_previewed_plan_counters: dict[str, int] = {
    "writes": 0,
    "hits": 0,
    "misses": 0,
    "evictions": 0,
    "expirations": 0,
}


def _remember_previewed_plan(digest: Any, task_plan: Any) -> None:
    """Record the exact plan one preview signed, under the digest it returned.

    A preview with no plan body (already converted, or a store that returned
    none) records nothing: an empty plan is not a plan a commit could reuse,
    and caching it would let convert claim a previewed plan it never had.
    """
    from . import core as _core
    Mapping = _core.Mapping
    PREVIEWED_PLAN_CACHE_MAX_ENTRIES = _core.PREVIEWED_PLAN_CACHE_MAX_ENTRIES
    _previewed_plan_counters = _core._previewed_plan_counters
    _previewed_plan_lock = _core._previewed_plan_lock
    _previewed_plans = _core._previewed_plans
    time = _core.time

    if not digest or not isinstance(task_plan, Mapping) or not task_plan:
        return
    key = str(digest)
    with _previewed_plan_lock:
        _previewed_plans.pop(key, None)
        _previewed_plans[key] = (time.monotonic(), dict(task_plan))
        _previewed_plan_counters["writes"] += 1
        while len(_previewed_plans) > PREVIEWED_PLAN_CACHE_MAX_ENTRIES:
            _previewed_plans.popitem(last=False)
            _previewed_plan_counters["evictions"] += 1


def _previewed_plan(digest: Any) -> dict[str, Any] | None:
    """The plan a preview signed under ``digest``, or None when it is not held."""
    from . import core as _core
    PREVIEWED_PLAN_TTL_SECONDS = _core.PREVIEWED_PLAN_TTL_SECONDS
    _previewed_plan_counters = _core._previewed_plan_counters
    _previewed_plan_lock = _core._previewed_plan_lock
    _previewed_plans = _core._previewed_plans
    time = _core.time

    key = str(digest or "")
    if not key:
        return None
    with _previewed_plan_lock:
        entry = _previewed_plans.get(key)
        if entry is None:
            _previewed_plan_counters["misses"] += 1
            return None
        stored_at, plan = entry
        if time.monotonic() - stored_at > PREVIEWED_PLAN_TTL_SECONDS:
            del _previewed_plans[key]
            _previewed_plan_counters["expirations"] += 1
            _previewed_plan_counters["misses"] += 1
            return None
        _previewed_plans.move_to_end(key)
        _previewed_plan_counters["hits"] += 1
        return dict(plan)


def previewed_plan_cache_stats() -> dict[str, Any]:
    """Measured state of the bounded previewed-plan cache."""
    from . import core as _core
    PREVIEWED_PLAN_CACHE_MAX_ENTRIES = _core.PREVIEWED_PLAN_CACHE_MAX_ENTRIES
    PREVIEWED_PLAN_TTL_SECONDS = _core.PREVIEWED_PLAN_TTL_SECONDS
    _previewed_plan_counters = _core._previewed_plan_counters
    _previewed_plan_lock = _core._previewed_plan_lock
    _previewed_plans = _core._previewed_plans

    with _previewed_plan_lock:
        return {
            "stored": len(_previewed_plans),
            "capacity": PREVIEWED_PLAN_CACHE_MAX_ENTRIES,
            "ttl_seconds": PREVIEWED_PLAN_TTL_SECONDS,
            **_previewed_plan_counters,
        }


def previewed_plan_cache_invalidate() -> int:
    """Drop every remembered plan; returns how many were held."""
    from . import core as _core
    _previewed_plan_lock = _core._previewed_plan_lock
    _previewed_plans = _core._previewed_plans

    with _previewed_plan_lock:
        held = len(_previewed_plans)
        _previewed_plans.clear()
        return held


def _validation_roles_requirement(task_plan: Any) -> dict[str, Any] | None:
    """The validation roles one plan's ``work_kind`` must declare, and its gap.

    ``quality_evidence.normalize_behavioral_contract`` is the single owner of
    this contract and decides it at task creation; this reports what it will
    require so a preview that looks valid cannot fail at commit with
    ``behavioral_validation_roles_missing`` (NF-2026-01447). The required-role
    table is read from that module rather than restated here.
    """
    from . import core as _core
    Mapping = _core.Mapping

    if not isinstance(task_plan, Mapping):
        return None
    from . import quality_evidence

    work_kind = str(task_plan.get("work_kind") or quality_evidence.WORK_KIND_GENERIC)
    required = list(
        quality_evidence._REQUIRED_BEHAVIORAL_ROLES.get(work_kind.strip().lower(), ())
    )
    declared = [
        str(role or "").strip().lower()
        for role in (task_plan.get("validation_roles") or [])
    ]
    # A combined role ("reproduction+regression") covers every role it names;
    # the splitter is the owner's, so an unknown part covers nothing here and
    # is refused by normalize_behavioral_contract below.
    covered: set[str] = set()
    for role in declared:
        try:
            covered.update(quality_evidence.validation_role_parts(role))
        except ValueError:
            continue
    requirement: dict[str, Any] = {
        "work_kind": work_kind,
        "required_roles": required,
        "declared_roles": declared,
        "missing_roles": [role for role in required if role not in covered],
        "validation_command_count": len(list(task_plan.get("validation") or [])),
    }
    try:
        _kind, roles = quality_evidence.normalize_behavioral_contract(
            work_kind,
            # NF-2026-03072: a host-commands-only plan's roles align with host_commands.
            quality_evidence.behavioral_contract_rows(
                {
                    "validation": task_plan.get("validation"),
                    "host_commands": task_plan.get("host_commands"),
                    "work_kind": work_kind,
                }
            ),
            task_plan.get("validation_roles"),
        )
    except ValueError as exc:
        requirement["satisfied"] = False
        requirement["refusal"] = str(exc)[:200]
        return requirement
    requirement["satisfied"] = True
    requirement["resolved_roles"] = roles
    return requirement


def needfix_preview_convert(
    needfix_id: str, *, task_plan: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Preview one conversion and remember the exact plan it signs.

    Adds ``plan_digest_accepted_alone`` -- true when :func:`needfix_convert`
    can commit from ``plan_digest`` with no plan body -- and
    ``validation_roles_requirement``, which names the roles this plan's
    ``work_kind`` must declare (``bugfix``: reproduction, regression) and
    whether the previewed plan already satisfies them. ``contract_advice`` (only
    with a previewed plan) is the advisory Source Graph and ratchet report; it is
    added after ``plan_digest`` is fixed and never changes it. ``apply_contract_advice``
    in ``task_plan`` opts in to merging high-score tests before signing (NF-2026-01791).
    """
    from . import core as _core
    Mapping = _core.Mapping
    _needfix_store_module = _core._needfix_store_module
    _remember_previewed_plan = _core._remember_previewed_plan
    _validation_roles_requirement = _core._validation_roles_requirement
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    from . import card_contract_advice

    preview = card_contract_advice.preview_convert_applying_advice(
        repo_root(), ns, needfix_id, task_plan
    )
    if not isinstance(preview, dict):
        return preview
    digest = preview.get("plan_digest")
    previewed = preview.get("task_plan")
    _remember_previewed_plan(digest, previewed)
    preview["plan_digest_accepted_alone"] = (
        bool(digest) and isinstance(previewed, Mapping) and bool(previewed)
    )
    requirement = _validation_roles_requirement(previewed)
    if requirement is not None:
        preview["validation_roles_requirement"] = requirement
    if isinstance(previewed, Mapping) and previewed:
        # NF-2026-03216: a drafting preview already ran it once (testmap ~11 s); reuse that.
        if not isinstance(preview.get("contract_advice"), dict):
            preview["contract_advice"] = card_contract_advice.contract_advice(
                repo_root(), previewed
            )
    return preview


def needfix_convert(
    needfix_id: str,
    *,
    task_plan: dict[str, Any] | None = None,
    plan_digest: str | None = None,
    evidence: str | None = None,
) -> dict[str, Any]:
    """Explicit conversion using the existing authoritative create_task.

    ``task_plan`` must explicitly bind the workforce-selected ``runner`` and
    ``topic``; writable cards must also declare non-empty
    ``required_outputs``. Scope-derived defaults never guess either decision.
    The plan is strictly validated and overrides the scope-derived base field
    by field. Never infers ``max_live_tokens`` on the caller's behalf -- the
    created task stays uncapped unless ``task_plan`` explicitly sets it.
    Every confirmed non-idempotent
    conversion must bind to a ``plan_digest`` the matching preview
    returned, so any NeedFix drift between preview and commit
    fails closed instead of silently committing a different plan.
    ``plan_digest`` alone is sufficient: :func:`needfix_preview_convert`
    remembers the exact plan it signed under that digest and this commits that
    plan, so the body never has to be resent (NF-2026-01447). A digest this
    process no longer holds is refused with ``previewed_plan_unavailable``.
    Idempotent already-task_created retries short-circuit before this
    enforcement, preserving reconciliation without a new create.

    The store mints a deterministic ``task_id`` from the NeedFix's current
    ``reopen_generation``: ``needfix-{NF-ID}`` for the original conversion
    and ``needfix-{NF-ID}-rN`` after the Nth verified reopen of an archived
    superseded task link. When an existing terminal card already holds that
    generation's id, the store skips it and takes the next free ``-rN``.
    """
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    _previewed_plan = _core._previewed_plan
    create_task = _core.create_task
    repo_root = _core.repo_root
    from . import task_templates

    ns = _needfix_store_module()
    # NF-2026-03166: plan fields validate_task_plan accepts that create_task takes
    # as keywords but the fixed list in ``_create_task_fn`` does not name.  A
    # function-local name (not a module global) keeps this body's free names
    # equal to its ``core`` seams.
    forwarded_optional_plan_fields: tuple[str, ...] = (
        "host_commands",
        "host_sweep",
        "resource_class",
        "materialize",
        "checkout",
        "read_roots",
        "deny_read",
    )

    def _create_task_fn(card: dict[str, Any]) -> dict[str, Any]:
        def _require_str(key: str) -> str:
            """Extract a required non-empty string from the conversion card.

            Raises the typed ``NeedFixError`` (never a raw ``KeyError``) when
            the field is missing, not a string, or empty/whitespace-only.
            """
            value = card.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ns.NeedFixError(
                    f"conversion card is missing required field {key!r}"
                )
            return value

        return create_task(
            task_id=_require_str("task_id"),
            title=_require_str("title"),
            runner=card.get("runner", "claude"),
            topic=card.get("topic", "needfix_conversion"),
            objective=_require_str("objective"),
            acceptance=card.get("acceptance", ["Resolve the reported NeedFix"]),
            allowed_writes=card.get("allowed_writes", []),
            forbidden=card.get("forbidden"),
            required_outputs=card.get("required_outputs"),
            allow_empty_required_outputs=card.get("allow_empty_required_outputs"),
            allow_unchanged_required_outputs=card.get("allow_unchanged_required_outputs"),
            validation=card.get("validation"),
            validation_roles=card.get("validation_roles"),
            priority=card.get("priority", "normal"),
            work_kind=card.get("work_kind", "generic"),
            risk_tier=card.get("risk_tier"),
            difficulty=card.get("difficulty"),
            callback_required=card.get("callback_required", True),
            task_type=card.get("task_type", "code"),
            depends_on=card.get("depends_on"),
            read_first=card.get("read_first"),
            immutable_inputs=card.get("immutable_inputs"),
            read_only=card.get("read_only", False),
            max_live_tokens=card.get("max_live_tokens"),
            skill_task_family=card.get("skill_task_family"),
            custom_template_escape=task_templates.AUDITED_CUSTOM_ESCAPE,
            evidence=evidence,
            **({"blind": card["blind"]} if "blind" in card else {}),  # NF-2026-03051
            # NF-2026-03166: every plan field create_task accepts beyond the fixed
            # list above, forwarded only when the card carries it.
            **{key: card[key] for key in forwarded_optional_plan_fields if key in card},
        )

    def _task_card_builder(needfix_snapshot: dict[str, Any]) -> dict[str, Any]:
        if plan_digest is None:
            raise ns.NeedFixError(
                "plan_digest is required to bind a confirmed conversion to "
                "the previewed plan; re-preview before committing"
            )
        plan = task_plan
        if plan is None:
            # NF-2026-01447: ``plan_digest`` alone commits the exact plan the
            # matching preview signed, so a manager never resends the body it
            # just received (measured ~6 KB echoed three times on
            # NF-2026-01452, because this refused with "missing task_plan
            # fields: runner, topic"). Nothing is reconstructed or guessed: a
            # digest this process no longer holds is refused outright, and the
            # digest re-check below is unchanged, so NeedFix drift between
            # preview and commit still fails closed.
            plan = _previewed_plan(plan_digest)
            if plan is None:
                raise ns.NeedFixError(
                    "previewed_plan_unavailable: no previewed plan is held for "
                    f"plan_digest={str(plan_digest)[:16]}; call "
                    "needfix_preview_convert again, or pass task_plan explicitly"
                )
        card = ns.normalize_task_plan(needfix_snapshot, plan)
        actual_digest = ns.plan_digest(card)
        if actual_digest != plan_digest:
            raise ns.NeedFixConflictError(
                "task_plan digest mismatch -- the previewed plan no longer "
                "matches the current NeedFix state; re-preview before committing"
            )
        return card

    return ns.convert_needfix(
        repo_root(), needfix_id, _create_task_fn, task_card_builder=_task_card_builder
    )


def _canonical_task(task_id: str) -> dict[str, Any] | None:
    from . import core as _core
    repo_root = _core.repo_root
    task_store = _core.task_store
    return task_store.get_task(repo_root(), task_id)


_INTEGRATED_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_INTEGRATED_COMMIT_GIT_TIMEOUT_SECONDS = 15


def _verify_integrated_commit(root: Path, commit: str) -> str | None:
    """Return the full 40-hex oid for ``commit`` iff it names a real commit
    reachable from HEAD in the repository at ``root``; otherwise ``None``.

    Rejects anything that is not a bare hex short/full sha *before* running
    git, so a value like ``--output=x`` can never be parsed as an option.
    Never raises: a missing git binary, a timeout, or an OSError all resolve
    to ``None`` -- this is a verifier, not a diagnostic.
    """
    from . import core as _core
    _INTEGRATED_COMMIT_GIT_TIMEOUT_SECONDS = _core._INTEGRATED_COMMIT_GIT_TIMEOUT_SECONDS
    _INTEGRATED_COMMIT_RE = _core._INTEGRATED_COMMIT_RE
    re = _core.re
    subprocess = _core.subprocess
    candidate = str(commit or "").strip()
    if not _INTEGRATED_COMMIT_RE.match(candidate):
        return None
    try:
        resolved = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"],
            capture_output=True,
            timeout=_INTEGRATED_COMMIT_GIT_TIMEOUT_SECONDS,
            check=False,
        )
        if resolved.returncode != 0:
            return None
        oid = resolved.stdout.decode("utf-8").strip()
        if not re.fullmatch(r"[0-9a-f]{40}", oid):
            return None
        ancestry = subprocess.run(
            ["git", "-C", str(root), "merge-base", "--is-ancestor", oid, "HEAD"],
            capture_output=True,
            timeout=_INTEGRATED_COMMIT_GIT_TIMEOUT_SECONDS,
            check=False,
        )
        if ancestry.returncode != 0:
            return None
        return oid
    except (OSError, subprocess.SubprocessError):
        return None


def needfix_link_existing_task(
    needfix_id: str, existing_task_id: str, integrated_commit: str = ""
) -> dict[str, Any]:
    """Explicit manager-only link of a NeedFix to an already-existing,
    same-repository canonical task that is manager-accepted and finished."""
    from . import core as _core
    _canonical_task = _core._canonical_task
    _needfix_store_module = _core._needfix_store_module
    _verify_integrated_commit = _core._verify_integrated_commit
    repo_root = _core.repo_root
    task_store = _core.task_store
    ns = _needfix_store_module()
    root = repo_root()

    return ns.link_existing_task(
        root,
        needfix_id,
        existing_task_id,
        _canonical_task,
        task_store.canonical_status,
        integrated_commit=integrated_commit,
        verify_commit_fn=lambda commit: _verify_integrated_commit(root, commit),
    )


def needfix_recover_conversion_claim(
    needfix_id: str,
    *,
    expected_updated_at: str,
    expected_conversion_claim_id: str,
    reason: str,
    minimum_age_seconds: int = 300,
) -> dict[str, Any]:
    """Manager-facing guarded recovery for a stale conversion/link claim."""
    from . import core as _core
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    ns = _needfix_store_module()
    return ns.recover_interrupted_conversion_claim(
        repo_root(),
        needfix_id,
        expected_updated_at=expected_updated_at,
        expected_conversion_claim_id=expected_conversion_claim_id,
        reason=reason,
        minimum_age_seconds=minimum_age_seconds,
    )


def needfix_reopen_superseded_task_link(
    needfix_id: str, reason: str
) -> dict[str, Any]:
    """Manager-only reconciliation of an archived superseded task link.

    Each verified reopen increments the store's ``reopen_generation`` so a
    later conversion mints a deterministic ``-rN`` successor task_id.
    """
    from . import core as _core
    _canonical_task = _core._canonical_task
    _needfix_store_module = _core._needfix_store_module
    repo_root = _core.repo_root
    task_store = _core.task_store
    ns = _needfix_store_module()

    return ns.reopen_superseded_task_link(
        repo_root(),
        needfix_id,
        get_task_fn=_canonical_task,
        canonical_status_fn=task_store.canonical_status,
        reason=reason,
    )
