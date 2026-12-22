"""Pure canonical task-status transition legality for AIWorkHub (v0.6.20).

One source of truth for which ``task_store.canonical_status`` values a
launched/claimed processing task may legally transition *from* when a
terminal outcome (success, validation_failed, worker_failed, launch_failed,
scope_rejected, cancelled, stale/process_lost) is recorded. Every such
terminal outcome routes to ``status=review`` with a terminal substatus and
evidence -- never directly to ``pending`` or ``finished``. Only the
coordinator's own accept/reject/archive APIs (``core.mark_done``,
``core.reject_review``, ``task_store.archive_task``/``restore_task``) may
move a task out of ``review``; nothing in this module grants that authority.

This module is intentionally pure: no I/O, no mutation, no imports beyond
the standard library. ``task_store.mark_terminal_review`` is the sole
caller that turns a rejected transition into a fail-closed refusal plus an
auditable ``task_events`` row.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

# A terminal-review transition is legal only from a task that is still
# "in flight" from the coordinator's perspective: freshly claimed/launched
# (``processing``) or claimed-but-not-yet-committed (``pending`` -- e.g. a
# launch failure recorded before ``claim_start_exact`` ever ran). Recording
# a new terminal outcome against a task already in ``review``, ``finished``,
# ``archived``, or ``blocked`` would silently clobber a coordinator decision
# (or another worker's terminal record) and must fail closed instead.
#
# ``blocked`` is a real, legal TERMINAL outcome (see ``KNOWN_TERMINAL_SUBSTATUSES``),
# not a trap (NF-2026-00341). Refusing it as a *source* here does not strand a
# card: re-terminalizing an already-terminal card is never the way out of
# ``blocked``. The defined exit is the coordinator's own recovery instrument
# ``task_store.recover_blocked_rework`` (rework-eligible outcomes -> back to a
# legal ``pending`` source status, from which terminal review is legal again)
# or the accept/reject/archive APIs. So ``blocked`` is legal to enter AND has a
# defined transition out; it is simply a different transition than the one this
# pure function guards.
# The lifecycle states one claim can legitimately be observed in AFTER its
# attempt has run. Provider spend is a fact about an attempt that already
# happened, so the ledger must still accept it once the card has advanced --
# refusing on "status != processing" silently discarded the cost of every
# worker that succeeded, leaving a ledger that recorded only failures.
# Forgery is prevented by claim identity (launch_request_id plus claim_epoch,
# which a re-claim increments), never by the card's current status.
# The statuses in which a hash-pinned rework predecessor must still be kept.
#
# The pin exists for two different readers and an earlier version of this set
# saw only one of them. ``task_store.recover_blocked_rework`` reads it to
# recover a ``blocked`` card, and ``pending``/``processing`` cover an episode
# already recovered and in flight -- that much was right. But ``accept_review``
# ALSO revalidates the successor against the predecessor workspace, so a card
# sitting in ``review`` needs the pin most of all.
#
# Measured the hard way: omitting ``review`` purged the predecessor of
# AIWORKHUB_01078 the moment its rework reached review_ready, and the accept
# that followed failed with rework_predecessor_workspace_missing. A pin is held
# until the episode is DECIDED, not until the successor stops being in flight.
REWORK_RECOVERABLE_STATUSES: frozenset[str] = frozenset({
    "blocked",
    "pending",
    "processing",
    "review",
})


CLAIM_ATTEMPT_ACCOUNTABLE_STATUSES: frozenset[str] = frozenset({
    "processing",
    "review",
    "blocked",
    "finished",
})


LEGAL_SOURCE_STATUSES_FOR_TERMINAL_REVIEW: frozenset[str] = frozenset({"pending", "processing"})

# The single, authoritative terminal-substatus vocabulary for AIWorkHub. This
# module OWNS it; every other site (``task_store``, ``callback_store``,
# ``process_launcher``) imports the names below rather than restating a literal
# copy. Three hand-copied duplicates had already drifted (NF-2026-00339)
# precisely because agreement was maintained by comments instead of by import.
#
# It is exhaustive and fail-closed: an empty/oversized/malformed or otherwise
# unrecognized substatus is always illegal, and ``check_terminal_review_transition``
# refuses it regardless of source status. A NEW terminal outcome is added HERE
# (and, when it is a producible launcher state, to ``LAUNCHER_TERMINAL_SUBSTATUSES``
# below) -- never invented at the site that produces it, which is exactly how
# outcomes ended up validated in one place and produced in another.
KNOWN_TERMINAL_SUBSTATUSES: frozenset[str] = frozenset(
    {
        "exited",
        "review_ready",
        "validation_failed",
        "worker_failed",
        "launch_failed",
        "scope_rejected",
        "cancelled",
        "timed_out",
        "promotion_conflict",
        "finalize_failed",
        "stale",
        "process_lost",
        "required_output_unchanged",
        "blocked",
        "dependency_blocked",
        "liveness_lost",
        # Launcher-produced outcomes (``process_launcher.TERMINAL_PROCESS_STATES``).
        # These were emitted by the launcher but omitted from this vocabulary,
        # so ``check_terminal_review_transition`` called them illegal even though
        # the callback layer supports them end to end (NF-2026-00339). The
        # barrier now holds by contract, not by which routing call happens to
        # run for them.
        "exited_without_review",
        "finalize_abandoned",
        "monitor_error",
        "token_budget_exceeded",
        "output_budget_exceeded",
        # NF-2026-01161: a reviewer whose packet preparation was refused
        # deterministically (e.g. ``quality_review_target_invalid``). It never
        # started a provider, so it is not ``liveness_lost`` and a relaunch
        # would only meet the same refusal: it is deliberately absent from
        # every relaunch/recoverable set.
        "reviewer_preparation_refused",
    }
)

# The exact subset of ``KNOWN_TERMINAL_SUBSTATUSES`` that ``process_launcher``
# can actually emit as a terminal process state. A named subset of the owner
# vocabulary, not a second copy: ``process_launcher.TERMINAL_PROCESS_STATES``
# IS this object.
LAUNCHER_TERMINAL_SUBSTATUSES: frozenset[str] = frozenset(
    {
        "review_ready",
        "exited",
        "exited_without_review",
        "timed_out",
        "token_budget_exceeded",
        "output_budget_exceeded",
        "cancelled",
        "launch_failed",
        "worker_failed",
        "scope_rejected",
        "validation_failed",
        "promotion_conflict",
        "finalize_failed",
        "finalize_abandoned",
        "monitor_error",
        "blocked",
    }
)

# The subset of terminal substatuses ``task_store.mark_terminal_failure``
# accepts as post-launch failures routed to the canonical ``blocked`` bucket.
# A named policy subset of the owner vocabulary; ``task_store`` references this
# object instead of restating it.
MARK_TERMINAL_FAILURE_SUBSTATUSES: frozenset[str] = frozenset(
    {
        "timed_out",
        "token_budget_exceeded",
        "output_budget_exceeded",
        "worker_failed",
        "finalize_failed",
        "cancelled",
        "liveness_lost",
        "reviewer_preparation_refused",
    }
)

# The canonical callback-delivery transition classes. Every terminal substatus
# collapses onto exactly one of these coarse classes for delivery/eligibility:
# ``callback_store.CALLBACK_ELIGIBLE_TRANSITIONS`` and
# ``task_store._ATOMIC_CALLBACK_TRANSITIONS`` ARE this object. Every class is
# itself a member of ``KNOWN_TERMINAL_SUBSTATUSES``.
TERMINAL_CALLBACK_CLASSES: frozenset[str] = frozenset(
    {
        "review_ready",
        "blocked",
        "launch_failed",
        "worker_failed",
        "validation_failed",
        "scope_rejected",
        "timed_out",
        "token_budget_exceeded",
        "output_budget_exceeded",
        "cancelled",
    }
)

# The authoritative map from a terminal substatus to its canonical callback
# class. ``callback_store`` layers only its own input-spelling aliases (e.g.
# ``"review"``, ``"deferred"``) on top of this; the substatus->class truth lives
# HERE so a blocked-class outcome can never be delivered as ``review_ready``
# (B921 / NF-2026-00340). Every key is a ``KNOWN_TERMINAL_SUBSTATUSES`` member
# and every value is a ``TERMINAL_CALLBACK_CLASSES`` member.
TERMINAL_SUBSTATUS_TO_CALLBACK_CLASS: Mapping[str, str] = MappingProxyType(
    {
        "review_ready": "review_ready",
        "exited": "review_ready",
        "blocked": "blocked",
        "dependency_blocked": "blocked",
        "liveness_lost": "blocked",
        "reviewer_preparation_refused": "blocked",
        "promotion_conflict": "blocked",
        "finalize_failed": "blocked",
        "finalize_abandoned": "blocked",
        "monitor_error": "blocked",
        "process_lost": "blocked",
        "stale": "blocked",
        "launch_failed": "launch_failed",
        "exited_without_review": "launch_failed",
        "worker_failed": "worker_failed",
        "validation_failed": "validation_failed",
        "required_output_unchanged": "validation_failed",
        "scope_rejected": "scope_rejected",
        "timed_out": "timed_out",
        "token_budget_exceeded": "token_budget_exceeded",
        "output_budget_exceeded": "output_budget_exceeded",
        "cancelled": "cancelled",
    }
)


def check_terminal_review_transition(
    current_canonical_status: str, substatus: str
) -> tuple[bool, str]:
    """Pure legality check for one ``-> review`` terminal transition.

    Returns ``(True, "ok")`` when legal, else ``(False, reason)``. Never
    raises, never touches storage. Fail-closed on the substatus vocabulary
    itself: an unrecognized terminal substatus is illegal regardless of the
    source status, so a typo'd or spoofed outcome can never be audited in as
    if it were one of the known terminal classes.
    """
    substatus = (substatus or "").strip()
    if not substatus:
        return False, "illegal_transition:empty_substatus"
    if substatus not in KNOWN_TERMINAL_SUBSTATUSES:
        return False, f"illegal_transition:unknown_substatus={substatus}"
    if current_canonical_status not in LEGAL_SOURCE_STATUSES_FOR_TERMINAL_REVIEW:
        return False, f"illegal_transition:from={current_canonical_status}:to=review"
    return True, "ok"


def is_idempotent_terminal_review_repeat(
    current_canonical_status: str,
    recorded_terminal: object,
    *,
    substatus: str,
    request_id: str,
    claim_epoch: int,
    runner: str,
) -> bool:
    """True when a ``-> review`` write repeats the one the card already holds.

    NF-2026-02735: a second finalizer pass for the SAME request (supervisor
    racing ``finalize_retry_dispatch.reconcile_pending_finalization``, or a
    reconciler retry) re-writes the terminal review that request already
    recorded. ``check_terminal_review_transition`` refuses ``review -> review``,
    so the repeat was audited as illegal and the request stranded in
    ``review_pending``. A repeat is idempotent only when every identity field
    matches exactly: canonical status ``review``, a non-empty request id, the
    same claim epoch, the same substatus and the same runner. Anything else --
    including an absent or empty request id on either side -- is not a repeat
    and stays refused by ``check_terminal_review_transition``.
    """
    if current_canonical_status != "review" or not isinstance(recorded_terminal, Mapping):
        return False
    request_id = (request_id or "").strip()
    substatus = (substatus or "").strip()
    if not request_id or substatus not in KNOWN_TERMINAL_SUBSTATUSES:
        return False
    try:
        recorded_epoch = int(recorded_terminal.get("claim_epoch"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return (
        str(recorded_terminal.get("request_id") or "").strip() == request_id
        and str(recorded_terminal.get("substatus") or "").strip() == substatus
        and str(recorded_terminal.get("runner") or "") == runner
        and recorded_epoch == claim_epoch
    )


def evidence_verdict(
    validations: list[Mapping[str, object]] | None,
    required_output_records: list[Mapping[str, object]] | None,
    *,
    declared_validation_count: int = 0,
) -> dict[str, object]:
    """Deterministic pass/fail predicate over already-recorded evidence rows.

    Consumes only the bounded, machine-produced records ``run_validations``
    and ``validate_required_outputs`` already append to a terminal-review
    event -- a validation command's exit code, a required output's recorded
    sha256/size. It never inspects free-text worker output and never grants
    promotion authority: the coordinator's own accept (``core.mark_done``)
    remains the sole authority that finalizes a task, regardless of this
    verdict. This function only records what already passed or failed so
    that decision does not depend on re-parsing an LLM's own claims.
    """
    validations = list(validations or [])
    required_output_records = list(required_output_records or [])

    def _validation_failed(v: object) -> bool:
        if not isinstance(v, Mapping):
            return True
        returncode = v.get("returncode")
        # A missing or ``None`` returncode is an unproven validation, not a
        # proven pass -- never coerce it to 0 via ``or 0`` (that previously
        # let an unrecorded/aborted validation run silently count as green).
        if isinstance(returncode, bool) or not isinstance(returncode, int):
            return True
        return returncode != 0

    def _required_output_missing(r: object) -> bool:
        if not isinstance(r, Mapping):
            return True
        sha256 = r.get("sha256")
        path = r.get("path")
        size = r.get("bytes")
        # NF-2026-03024: a required output the candidate deleted on purpose is
        # a measured, present result. Only the exact host deletion shape
        # (non-empty string path, ``deleted is True``, null sha256) counts; a
        # truthy-but-not-True ``deleted`` or a missing path still fails closed.
        if (
            r.get("deleted") is True
            and sha256 is None
            and isinstance(path, str)
            and path.strip()
        ):
            return False
        if not path or not isinstance(sha256, str) or not sha256:
            return True
        # ``validate_required_outputs`` already enforces allow-empty
        # semantics before a record is ever produced, so by this point a
        # recorded size must be a non-negative integer -- never negative,
        # never a non-numeric placeholder.
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            return True
        return False

    failed_validations = [v for v in validations if _validation_failed(v)]
    missing_required_outputs = [
        r for r in required_output_records if _required_output_missing(r)
    ]

    # Nothing measured is not the same as nothing wrong. With no validation and
    # no required-output evidence there is nothing that proves a pass, so an
    # empty verdict must not read as passed: ``passed`` stays False and
    # ``nothing_measured`` says which of the two -- a vacuum, or a clean run --
    # this is. deterministic_verification's no_gates_recorded guard is correct
    # and unchanged; this fixes the exported field that is otherwise copied,
    # green, straight into a terminal record as evidence_verdict.passed.
    nothing_measured = not validations and not required_output_records
    # NF-2026-01392: a declared validation command with no recorded row never ran,
    # and required-output records alone never prove the declared validations passed.
    unrun_validation_count = max(0, declared_validation_count - len(validations))
    passed = (
        not nothing_measured
        and not unrun_validation_count
        and not failed_validations
        and not missing_required_outputs
    )
    verdict: dict[str, object] = {
        "passed": passed,
        "nothing_measured": nothing_measured,
        "validation_count": len(validations),
        "failed_validation_count": len(failed_validations),
        "required_output_count": len(required_output_records),
        "missing_required_output_count": len(missing_required_outputs),
    }
    # Present only when nonzero, so a verdict recorded before NF-2026-01392
    # recomputes byte-identically (sdlc_stage_evidence._verify_acceptance).
    if unrun_validation_count:
        verdict["unrun_validation_count"] = unrun_validation_count
    return verdict


# Terminal substatuses that represent a recorded success outcome eligible for
# a meaningful deterministic pass. Every other known terminal substatus is a
# failure class: it can only ever deterministically fail, never pass.
_SUCCESS_TERMINAL_SUBSTATUSES: frozenset[str] = frozenset({"review_ready", "exited"})

# The failure substatuses whose MEANING is a claim about recorded evidence.
# ``validation_failed`` asserts one specific measurable thing: a declared
# validation was run and it failed. That assertion is checkable against the
# same evidence_verdict the record already carries, so it is the one failure
# class whose reason must be derived rather than asserted.
#
# Deliberately narrow. ``worker_failed``, ``cancelled``, ``timed_out`` and the
# rest are claims about the PROCESS, not about validation evidence, and an
# absent measurement is honest for them -- a worker that died before running
# anything genuinely has nothing to measure. ``required_output_unchanged`` is
# excluded too: "unchanged" is not what ``missing_required_output_count``
# counts (that counts records with no path/sha256/size), so this verdict
# cannot adjudicate it and must not pretend to.
_EVIDENCE_BEARING_FAILURE_SUBSTATUSES: frozenset[str] = frozenset({"validation_failed"})

# What the recorded evidence says about an evidence-bearing failure claim.
EVIDENCE_SUPPORT_NOT_APPLICABLE = "not_applicable"
EVIDENCE_SUPPORT_SUPPORTED = "supported"
EVIDENCE_SUPPORT_UNMEASURED = "unmeasured"
EVIDENCE_SUPPORT_CONTRADICTED = "contradicted"

# Reason strings keyed by what the evidence actually supports. ``supported``
# and ``not_applicable`` keep the historical ``known_failure_substatus`` value
# so every existing reader of a correctly-recorded failure keeps working; only
# the two cases that were previously mislabelled get their own names.
_FAILURE_REASON_BY_SUPPORT: Mapping[str, str] = MappingProxyType(
    {
        EVIDENCE_SUPPORT_NOT_APPLICABLE: "known_failure_substatus",
        EVIDENCE_SUPPORT_SUPPORTED: "known_failure_substatus",
        EVIDENCE_SUPPORT_UNMEASURED: "substatus_unsupported_no_evidence_recorded",
        EVIDENCE_SUPPORT_CONTRADICTED: "substatus_contradicted_by_evidence",
    }
)


def evidence_support(substatus: str, verdict: Mapping[str, object]) -> str:
    """Say what the recorded evidence supports about one terminal claim.

    Measured on the canonical ledger of this repository (NF-2026-00621):
    of 1,589 ``validation_failed`` terminal_review records, 189 (11.9%) had
    ``failed_validation_count == 0`` with ``validation_count > 0`` -- the
    declared validations ran and none of them failed -- and 333 (21.0%)
    carried no measurement at all. Every one of those was nevertheless
    recorded with ``reason = "known_failure_substatus"``, because the reason
    was asserted from the substatus instead of derived from the evidence
    sitting in the same record. That made the mechanical/genuine split
    uncomputable from the ledger.

    Pure and total: never raises, never mutates, returns one of the four
    ``EVIDENCE_SUPPORT_*`` constants.
    """
    substatus = (substatus or "").strip()
    if substatus not in _EVIDENCE_BEARING_FAILURE_SUBSTATUSES:
        return EVIDENCE_SUPPORT_NOT_APPLICABLE

    def _count(key: str) -> int:
        value = verdict.get(key) if isinstance(verdict, Mapping) else None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return 0
        return value

    failed = _count("failed_validation_count")
    missing = _count("missing_required_output_count")
    if failed > 0 or missing > 0:
        return EVIDENCE_SUPPORT_SUPPORTED

    # NF-2026-01392: a declared validation that never ran cannot contradict a
    # validation-failure claim; the attempt is unmeasured, not self-contradicting.
    if _count("unrun_validation_count"):
        return EVIDENCE_SUPPORT_UNMEASURED

    # Nothing was measured at all: no validation ran and no required output
    # was checked, so nothing proves a validation failure either way. This is
    # an unmeasured attempt, not a measured one that failed.
    measured = _count("validation_count") + _count("required_output_count")
    if not measured:
        return EVIDENCE_SUPPORT_UNMEASURED

    # Evidence exists and every piece of it passed, yet the outcome claims a
    # validation failure. The record contradicts itself.
    return EVIDENCE_SUPPORT_CONTRADICTED


def deterministic_verification(
    substatus: str,
    validations: list[Mapping[str, object]] | None,
    required_output_records: list[Mapping[str, object]] | None,
    *,
    claim_epoch: int = 0,
    declared_validation_count: int = 0,
) -> dict[str, object]:
    """Deterministic, fail-closed pass/fail record for one terminal outcome.

    Never grants promotion authority (see ``evidence_verdict``); this is
    additionally substatus-aware so a known failure outcome can never be
    reported as passing regardless of what evidence happens to be attached,
    and a success outcome with no recorded gates is reported as
    inapplicable rather than a hollow, meaningless pass.
    """
    substatus = (substatus or "").strip()
    validations = list(validations or [])
    required_output_records = list(required_output_records or [])
    verdict = evidence_verdict(
        validations,
        required_output_records,
        declared_validation_count=declared_validation_count,
    )
    try:
        epoch = max(0, int(claim_epoch))
    except (TypeError, ValueError):
        epoch = 0

    support = evidence_support(substatus, verdict)

    if substatus not in KNOWN_TERMINAL_SUBSTATUSES:
        return {
            "applicable": False,
            "pass": False,
            "substatus": substatus,
            "reason": "unknown_substatus",
            "evidence_support": EVIDENCE_SUPPORT_NOT_APPLICABLE,
            "claim_epoch": epoch,
            "evidence_verdict": verdict,
        }

    if substatus not in _SUCCESS_TERMINAL_SUBSTATUSES:
        # The reason is DERIVED from the evidence in this same record, never
        # asserted from the substatus alone. A failure class whose evidence
        # does not support it is reported as unsupported or contradicted, so
        # a self-contradicting outcome can no longer be audited in as a
        # measured failure (NF-2026-00621).
        return {
            "applicable": True,
            "pass": False,
            "substatus": substatus,
            "reason": _FAILURE_REASON_BY_SUPPORT[support],
            "evidence_support": support,
            "claim_epoch": epoch,
            "evidence_verdict": verdict,
        }

    if not validations and not required_output_records:
        return {
            "applicable": False,
            "pass": False,
            "substatus": substatus,
            "reason": "no_gates_recorded",
            "evidence_support": EVIDENCE_SUPPORT_NOT_APPLICABLE,
            "claim_epoch": epoch,
            "evidence_verdict": verdict,
        }

    return {
        "applicable": True,
        "pass": bool(verdict["passed"]),
        "substatus": substatus,
        "reason": "evidence_verdict_passed" if verdict["passed"] else "evidence_verdict_failed",
        "evidence_support": EVIDENCE_SUPPORT_NOT_APPLICABLE,
        "claim_epoch": epoch,
        "evidence_verdict": verdict,
    }


__all__ = [
    "EVIDENCE_SUPPORT_CONTRADICTED",
    "EVIDENCE_SUPPORT_NOT_APPLICABLE",
    "EVIDENCE_SUPPORT_SUPPORTED",
    "EVIDENCE_SUPPORT_UNMEASURED",
    "KNOWN_TERMINAL_SUBSTATUSES",
    "LAUNCHER_TERMINAL_SUBSTATUSES",
    "LEGAL_SOURCE_STATUSES_FOR_TERMINAL_REVIEW",
    "MARK_TERMINAL_FAILURE_SUBSTATUSES",
    "TERMINAL_CALLBACK_CLASSES",
    "TERMINAL_SUBSTATUS_TO_CALLBACK_CLASS",
    "check_terminal_review_transition",
    "deterministic_verification",
    "evidence_support",
    "evidence_verdict",
]
