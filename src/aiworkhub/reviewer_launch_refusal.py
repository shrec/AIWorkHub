"""Refusal shapes for a reviewer launch that cannot bind its card (NF-2026-01993).

``ProcessManager._ensure_quality_reviewer_card_bound`` names its reserved
request, reviewer card, target request/task and adapter in every non-ok
reply.  The identity builder and the shared refusal shapes moved here
unchanged under the ``process_launcher`` module size ratchet (NF-2026-02036);
``process_launcher`` imports this module and owns no second copy.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from . import vscode_lm_activity

RETAINED_RECOVERY_STATE = "starting_reservation_retained"
DETAIL_LIMIT = 500


def refusal_identity(
    *,
    request_id: str,
    task_id: str,
    target_request_id: str,
    target_task_id: str,
    adapter_id: str,
) -> dict[str, str]:
    """The identity keys every refused reviewer launch carries by value."""

    return {
        "request_id": request_id,
        "task_id": task_id,
        "target_request_id": target_request_id,
        "target_task_id": target_task_id,
        "adapter_id": adapter_id,
    }


def refusal(ident: Mapping[str, str], error: str) -> dict[str, Any]:
    """A plain fail-closed refusal: ``ok``/``error`` plus the launch identity."""

    return {"ok": False, "error": error, **ident}


def retained_refusal(
    ident: Mapping[str, str],
    error: str,
    *,
    claim_recovery_bound: bool,
    **evidence: Any,
) -> dict[str, Any]:
    """A refusal whose starting reservation is retained for reconciliation."""

    return {
        "ok": False,
        **ident,
        "error": error,
        "recovery_state": RETAINED_RECOVERY_STATE,
        "claim_recovery_bound": claim_recovery_bound,
        **evidence,
    }


def reply_detail(reply: Mapping[str, Any]) -> str:
    """The bounded stderr/stdout/error text of a task-engine reply."""

    return str(
        reply.get("stderr") or reply.get("stdout") or reply.get("error") or ""
    )[:DETAIL_LIMIT]


def create_receipt_structured(created: Mapping[str, Any]) -> bool:
    """A non-ok create reply that still proves the identical card exists."""

    return (
        created.get("reconciled") is True
        or str(created.get("receipt_state") or "") == "existing_identical"
    )


def claim_failure_reason(claim: Mapping[str, Any]) -> str:
    """The refusal reason of a reviewer claim the task engine did not grant."""

    return "quality_review_claim_failed:" + str(
        claim.get("stderr") or claim.get("stdout") or ""
    )[:DETAIL_LIMIT]


def auth_relaunch_requeue_refusal(
    created: Mapping[str, Any],
    *,
    reviewer_task_id: str,
    read_card: Callable[[str], object],
    read_errors: tuple[type[BaseException], ...],
    ineligible: Callable[[Mapping[str, Any]], str],
    requeue: Callable[[str], Mapping[str, Any]],
) -> str:
    """NF-2026-02622: requeue an auth-failed reviewer card under its own id.

    ``""`` means there is nothing to refuse: the create did not collide with
    this exact card, the card is not the one eligible lifecycle (``ineligible``
    names why not and the existing disposition path then names its own reason),
    or the card was requeued to ``pending`` and relaunches as any requeued card
    does.  A requeue the task store declined is the named refusal returned.
    """

    if str(created.get("stderr") or "").strip() != f"task_already_exists:{reviewer_task_id}":
        return ""
    try:
        card = read_card(reviewer_task_id)
    except read_errors:
        return ""
    if not isinstance(card, Mapping):
        return ""
    why = ineligible(card)
    if why.startswith(INFRA_RELAUNCH_BOUND_REFUSALS):
        # NF-2026-03256: an infrastructure failure past its relaunch bound is
        # refused by name; the review then ends as it did before the relaunch.
        return (INFRA_RELAUNCH_REFUSED_PREFIX + why)[:DETAIL_LIMIT]
    if why:
        return ""
    reply = requeue(reviewer_task_id)
    if reply.get("ok") is True:
        return ""
    return ("quality_review_auth_relaunch_failed:" + reply_detail(reply))[:DETAIL_LIMIT]


REVIEWER_AUTH_RELAUNCH_ALLOWED_REASON = "card_scoped_reviewer_auth_relaunch_allowed"

# NF-2026-03256: a reviewer START that failed for an infrastructure reason
# (no provider process existed) says nothing about the reviewer or the
# candidate, so the same card is relaunched under its own id -- through the
# one path the auth relaunch already uses -- at most INFRA_RELAUNCH_MAX times.
# The count is read from the durable ``retry_terminal`` events whose reason
# carries ``REVIEWER_INFRA_RELAUNCH_REASON_PREFIX``, never from memory.
REVIEWER_AUTH_RELAUNCH_REASON_PREFIX = "reviewer_auth_relaunch:"
REVIEWER_INFRA_RELAUNCH_REASON_PREFIX = "reviewer_infra_relaunch:"
INFRA_RELAUNCH_MAX = 2
INFRA_RELAUNCH_EXHAUSTED = "reviewer_infra_relaunch_exhausted"
INFRA_RELAUNCH_COUNT_UNAVAILABLE = "reviewer_infra_relaunch_count_unavailable"
INFRA_RELAUNCH_BOUND_REFUSALS = (
    INFRA_RELAUNCH_EXHAUSTED, INFRA_RELAUNCH_COUNT_UNAVAILABLE,
)
INFRA_RELAUNCH_REFUSED_PREFIX = "quality_review_infra_relaunch_refused:"
# The reviewer-launch codes of ``dependency_autolaunch.TRANSIENT_DENIAL_REASONS``
# (the one retryable-launch vocabulary) that name the Source Graph authority
# the launcher verifies before any provider exists.  Selected from that set by
# family, never retyped here.
_INFRA_LAUNCH_CODE_FAMILY = "quality_review_source_graph_"


def reviewer_infra_launch_codes() -> frozenset[str]:
    """The transient infrastructure launch-failure codes a reviewer relaunch accepts.

    ``dependency_autolaunch`` is imported lazily: it is the owner of the set and
    this module is loaded by ``core`` at import time.
    """

    from .dependency_autolaunch import TRANSIENT_DENIAL_REASONS

    return frozenset(
        code for code in TRANSIENT_DENIAL_REASONS
        if code.startswith(_INFRA_LAUNCH_CODE_FAMILY)
    )


def launch_reason_code(reason: Any) -> str:
    """The code of a launch-failure reason: the text before its first ``:``."""

    return str(reason or "").strip().split(":", 1)[0].strip()


def infra_relaunch_count(task_id: str) -> int:
    """How many infrastructure relaunches the durable history records for ``task_id``.

    An unreadable store raises: the caller refuses rather than permits.
    """

    from . import core

    return sum(
        1
        for payload in core.retry_terminal_event_payloads(task_id)
        if str(payload.get("reason") or "").startswith(
            REVIEWER_INFRA_RELAUNCH_REASON_PREFIX
        )
    )


def infra_relaunch_bound_refusal(task_id: str) -> str:
    """The named refusal once ``task_id`` used its relaunches, else ``""``."""

    try:
        used = infra_relaunch_count(task_id)
    except Exception:  # noqa: BLE001 -- an unreadable history refuses, never permits
        return INFRA_RELAUNCH_COUNT_UNAVAILABLE
    if used >= INFRA_RELAUNCH_MAX:
        return f"{INFRA_RELAUNCH_EXHAUSTED}:{used}"
    return ""


def reviewer_auth_relaunch_refusal(card: Mapping[str, Any]) -> str:
    """Why this card may NOT be relaunched under its own id, else ``""``.

    NF-2026-02622: the one blocked lifecycle a reviewer relaunch accepts is a
    ``quality_review`` card that ended ``launch_failed`` with a reason from
    ``claude_auth.TYPED_AUTH_FAILURE_REASONS`` (the single auth vocabulary).
    NF-2026-03256: or with a code from :func:`reviewer_infra_launch_codes`,
    bounded by :func:`infra_relaunch_bound_refusal`.
    Every other blocked card keeps its refusal, and each refusal is named.
    ``core`` is imported lazily: it imports this module at load time.
    """

    from . import claude_auth, core

    if str(card.get("topic") or "") != "quality_review":
        return "reviewer_auth_relaunch_not_quality_review"
    lifecycle = core._lifecycle_state(dict(card))
    if lifecycle != "blocked":
        return f"reviewer_auth_relaunch_not_blocked:{lifecycle}"
    worker_status = str(card.get("worker_status") or "")
    substatus = str(card.get("terminal_substatus") or worker_status)
    if worker_status != "launch_failed" or substatus != "launch_failed":
        return f"reviewer_auth_relaunch_not_launch_failed:{substatus[:60]}"
    reason = str(card.get("blocker_reason") or card.get("launch_error") or "").strip()
    if reason not in claude_auth.TYPED_AUTH_FAILURE_REASONS:
        if launch_reason_code(reason) not in reviewer_infra_launch_codes():
            return "reviewer_auth_relaunch_not_auth_classified"
        bound = infra_relaunch_bound_refusal(str(card.get("task_id") or ""))
        if bound:
            return bound
    claimed_by = str(card.get("claimed_by") or "")
    if claimed_by and claimed_by != str(card.get("runner") or ""):
        return "reviewer_auth_relaunch_claimed_by_other_runner"
    return ""


def reviewer_infra_relaunch_allowed(card: Mapping[str, Any]) -> bool:
    """Whether ``card`` ended on an infrastructure launch code the predicate relaunches."""

    reason = str(card.get("blocker_reason") or card.get("launch_error") or "")
    return (
        launch_reason_code(reason) in reviewer_infra_launch_codes()
        and not reviewer_auth_relaunch_refusal(card)
    )


def relaunch_auth_failed_reviewer_card(task_id: str) -> dict[str, Any]:
    """Requeue an auth- or infrastructure-failed reviewer card under the SAME task id.

    The canonical claim compare-and-swap only takes a ``pending`` card, so the
    one eligible blocked episode is first returned to ``pending`` through
    ``core.retry_terminal_task`` (same id, durable ``retry_terminal`` event).
    Anything the predicate refuses is returned with its named reason.
    """

    from . import claude_auth, core

    card, error = core._live_card(task_id)
    if error:
        return error
    assert card is not None
    refusal_reason = reviewer_auth_relaunch_refusal(card)
    if refusal_reason:
        return core._lifecycle_error(refusal_reason)
    terminal_failure = card.get("terminal_failure")
    evidence = (
        terminal_failure.get("evidence") if isinstance(terminal_failure, Mapping) else None
    )
    request_id = str(
        (evidence.get("request_id") if isinstance(evidence, Mapping) else "")
        or card.get("launch_request_id")
        or ""
    ).strip()
    if not request_id:
        return core._lifecycle_error("reviewer_auth_relaunch_request_id_missing")
    # Not ``automatic``: the credential class is exactly what an unattended
    # retry refuses, and this relaunch is bounded by the predicate above. The
    # reason names the same field the predicate classified (blocker_reason,
    # else launch_error), never a missing one.
    auth_reason = str(card.get("blocker_reason") or card.get("launch_error") or "").strip()
    prefix = (
        REVIEWER_AUTH_RELAUNCH_REASON_PREFIX
        if auth_reason in claude_auth.TYPED_AUTH_FAILURE_REASONS
        else REVIEWER_INFRA_RELAUNCH_REASON_PREFIX
    )
    return core.retry_terminal_task(
        task_id,
        request_id,
        "launch_failed",
        reason=f"{prefix}{auth_reason}"[:500],
        topic="quality_review",
    )


def binding_failure_reason(exc: BaseException) -> str:
    """The refusal reason of a claim-epoch binding that raised."""

    return (
        f"quality_review_claim_binding_failed:{type(exc).__name__}:{exc}"
    )[:DETAIL_LIMIT]


def card_identity_mismatch(
    card: Mapping[str, Any],
    *,
    runner: str,
    request_id: str,
    require_launch_request: bool,
) -> str:
    """The identity-mismatch refusal of a durable reviewer card, or ``""``.

    The runner comparison is strict equality by design (NF-2026-02875): the
    caller passes the runner already folded once by
    ``core.resolve_create_time_runner`` -- the same fold ``core.create_task``
    applies before storing ``card["runner"]`` -- so a spelling variant such as
    ``glm-5.3`` matches its stored ``glm_5.3`` while a genuinely different
    runner still refuses ``quality_review_card_identity_mismatch:runner``.
    """

    allowed_writes = card.get("allowed_writes")
    mismatches: list[str] = []
    if card.get("read_only") is not True:
        mismatches.append("read_only")
    if not isinstance(allowed_writes, list) or list(allowed_writes) != []:
        mismatches.append("allowed_writes")
    if card.get("topic") != "quality_review":
        mismatches.append("topic")
    if card.get("runner") != runner:
        mismatches.append("runner")
    if require_launch_request and card.get("launch_request_id") != request_id:
        mismatches.append("launch_request_id")
    if not mismatches:
        return ""
    return "quality_review_card_identity_mismatch:" + ",".join(mismatches)


# --- launch-class reviewer start failures (NF-2026-02086) -----------------
#
# A reviewer START that failed because this sandbox cannot run the adapter at
# all: the spawn was denied, the executable is missing, or a Windows
# AppContainer refused it (WinError 5 / WinError 2; errno 13 / errno 2 on
# POSIX).  No provider ran and the candidate was never read, so it says
# nothing about the candidate, and another start on the same adapter fails
# the same way.  ``review_orchestrator._reviewer_failure_class`` -- the one
# reviewer failure classifier -- names it, the lens fails over to the next
# ranked adapter, and the ``workforce_catalog`` route circuit keeps the route
# skipped until a later start of it succeeds.
#
# Only a failed START qualifies.  A reviewer that ran and then failed on the
# candidate or its own review content is never launch-class, whatever its text
# says, and no model can produce a ``launch_failed`` state: it never ran.
LAUNCH_FAILURE_CLASS = "launch_denied"
LAUNCH_FAILURE_STATES = frozenset({"launch_failed"})
_LAUNCH_FAILURE_MARKER = re.compile(
    r"winerror\s*[25]\b|\[errno (?:2|13)\]|access[\s_]+(?:is[\s_]+)?denied"
    r"|spawn[\s_]+denied|executable[\s_]+not[\s_]+found|appcontainer"
    r"|cannot find the file specified"
)
_SKIP_FIELD_UNSAFE = re.compile(r"[^A-Za-z0-9_.\-]")
SKIP_FIELD_LIMIT = 128


def launch_class_signal(
    status: Mapping[str, Any], card: Mapping[str, Any], signal: str,
) -> bool:
    """Whether a terminal reviewer status is a launch-class START failure.

    ``signal`` is the bounded failure text the caller already joined.  The
    state is resolved the way ``mechanical_reviewer_failure_reason`` resolves
    it: a ``blocked`` card reads its own terminal substatus, and a synchronous
    ``ok: False`` receipt carrying no state is a failed launch.
    """

    state = str(status.get("state") or "").strip().lower()
    if state in {"", "blocked"}:
        state = str(
            card.get("terminal_substatus") or card.get("worker_status") or ""
        ).strip().lower() or ("launch_failed" if status.get("ok") is False else "")
    return (
        state in LAUNCH_FAILURE_STATES
        and _LAUNCH_FAILURE_MARKER.search(str(signal or "").lower()) is not None
    )


def launch_class_retirement(failure_reason: Any) -> bool:
    """Whether a retired route attempt's reason is a launch-class failure."""

    parts = str(failure_reason or "").split(":", 2)
    return (
        len(parts) >= 2
        and parts[0] in LAUNCH_FAILURE_STATES
        and parts[1] == LAUNCH_FAILURE_CLASS
    )


def launch_failure_code(failure_reason: Any) -> str:
    """``LAUNCH_FAILURE_CLASS`` for a launch-class reason, else ``""``."""

    return LAUNCH_FAILURE_CLASS if launch_class_retirement(failure_reason) else ""


LAUNCH_EXCEPTION_PREFIX = "launch_exception"
_EXCEPTION_MESSAGE_UNSAFE = re.compile(r"[^A-Za-z0-9_.\- ]+")
EXCEPTION_MESSAGE_LIMIT = 160


def launch_exception_reason(exc: BaseException) -> str:
    """The bounded fault a reviewer launch that raised leaves on its attempt.

    NF-2026-02107. Its class and message, reduced to a closed character set so
    the ``:``-separated reason stays parseable and no message can spell the
    route-hold marker. Recognized secrets are redacted first, because the
    filter strips the ``=`` and ``:`` the redaction patterns need.
    """

    redacted = vscode_lm_activity.redact_text(str(exc), parse_json=False)
    message = _EXCEPTION_MESSAGE_UNSAFE.sub(" ", redacted).strip()
    return (
        f"{LAUNCH_EXCEPTION_PREFIX}:{type(exc).__name__}"
        f":{message[:EXCEPTION_MESSAGE_LIMIT]}"
    )


def launch_failure_skip_reason(
    route_failure: str, receipt: Mapping[str, Any], adapter_id: str,
) -> str:
    """The retirement reason a launch-class failure records on its lens.

    It names the adapter that could not start and the reviewer request the
    launcher reserved for it, beside the failure class; any other failure is
    returned unchanged.  Both fields are reduced to a closed character set so
    the ``:``-separated reason stays parseable.
    """

    if not launch_class_retirement(route_failure):
        return route_failure

    return (
        f"{route_failure}:adapter={_skip_field(adapter_id) or 'unknown'}"
        f":reviewer_request={_skip_field(receipt.get('request_id')) or 'unallocated'}"
    )


def _skip_field(value: Any) -> str:
    """``value`` reduced to the closed skip character set and field limit."""

    return _SKIP_FIELD_UNSAFE.sub("", str(value or ""))[:SKIP_FIELD_LIMIT]


ADAPTER_UNPINNABLE = "adapter_unpinnable"


def adapter_unpinnable_reason(runner: Any, adapter_id: Any, cause: str) -> str:
    """The skip reason of a reviewer route whose adapter cannot be pinned.

    NF-2026-02388: recorded instead of a launch, never after one. Every field
    is reduced to the closed skip character set so the ``:``-separated reason
    stays parseable and can never spell a route-hold marker.
    """

    return (
        f"{ADAPTER_UNPINNABLE}:{_skip_field(cause) or 'unknown'}"
        f":runner={_skip_field(runner) or 'unknown'}:adapter={_skip_field(adapter_id) or 'unknown'}"
    )
