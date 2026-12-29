"""Auto-accept lane: a clean low/medium candidate is accepted without a manager turn.

NF-2026-02103 measured 145 cards: reviewers-done -> accepted was 83% of
review_ready -> accepted time (median 26.2 min, p90 77.8 min, 108 h in total)
while the accept itself takes about 3 minutes. The candidates waiting were
mostly ones nothing objected to. This lane accepts exactly those, by
measurement, and leaves every other candidate to the manager.

Four pieces, each testable on its own:

* :func:`load_config` -- the opt-in switch. Anything but a readable JSON object
  whose ``enabled`` is literally ``true`` is disabled (fail closed); the code
  default is disabled.
* :func:`eligibility` -- PURE over the review packet ``aiworkhub_review_packet``
  builds (:func:`completion_inbox.review_packet`), never a re-derivation of the
  card. It returns ``(eligible, reasons)`` with one named reason per failing
  condition.
* :func:`run_attempt` -- the SAME accept path ``aiworkhub_agent_accept_review``
  runs (``accept_review``: gates, combined tree, neighbour tests; then
  ``accept_commit`` with its Resolves trailer, then the learning disposition
  ``mechanical_change_only``) under the explicit system actor
  ``auto_accept_lane``. It never raises.
* :class:`AutoAcceptRunner` plus the per-chain attempt ledger -- the attempt
  runs OFF the review drain loop, and one durable row per ``chain_id`` makes it
  idempotent: a replayed chain finds its row and never accepts twice.

The review orchestrator owns every SQLite transaction; :func:`settle` only
executes statements on the connection it is handed, so the outcome, the
``auto_accepted`` / ``auto_accept_declined`` task event and the manager-ready
projection commit together or not at all.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple

from . import (
    auto_accept_earned_autonomy,
    host_validation_stage,
    recent_accept_clobber,
    returned_test_guard,
)
from .work_threads import on_exit

ACTOR = "auto_accept_lane"
CONFIG_REL = (".aiworkhub", "config", "auto_accept.json")
CONFIG_MAX_BYTES = 4096
ELIGIBLE_RISK_TIERS = ("low", "medium")
NO_NEW_LESSON_REASON = "mechanical_change_only"
PACKET_MAX_BYTES = 90_000
OUTCOME_SCHEMA_ID = "aiworkhub.auto_accept_outcome.v1"
ACCEPT_RECEIPT_SCHEMA_ID = "aiworkhub.accept_review_receipt.v1"
MAX_REASONS = 20
MAX_OUTCOME_BYTES = 16 * 1024

# Task events this lane writes; ``sdlc_outcome_metrics`` counts the first.
EVENT_AUTO_ACCEPTED = "auto_accepted"
EVENT_DECLINED = "auto_accept_declined"

STATE_RUNNING = "running"
STATE_ACCEPTED = "accepted"
# The accept landed but its auto-commit did not: not auto-accepted; manager_ready.
STATE_ACCEPTED_UNCOMMITTED = "accepted_uncommitted"
STATE_REFUSED = "refused"
STATE_FAILED = "failed"
TERMINAL_STATES = frozenset(
    {STATE_ACCEPTED, STATE_ACCEPTED_UNCOMMITTED, STATE_REFUSED, STATE_FAILED}
)

# What the orchestrator does with a chain after :func:`settle`.
ACTION_DEFER = "defer"
ACTION_SUBMIT = "submit"
ACTION_AUTO_ACCEPTED = "auto_accepted"
ACTION_MANAGER_READY = "manager_ready"

# The closed set of eligibility reasons; a reason may carry ``:<detail>``.
REASON_PACKET_UNAVAILABLE = "packet_unavailable"
REASON_PACKET_TRUNCATED = "packet_truncated"
REASON_QUALITY_GATE = "quality_gate_not_passed"
REASON_MCP_GATE_ABSENT = "worker_mcp_gate_absent"
REASON_MCP_GATE = "worker_mcp_gate_not_satisfied"
REASON_REPORTS_UNAVAILABLE = "reviewer_reports_unavailable"
REASON_NO_REVIEWER = "no_required_reviewer_lens"
REASON_LENS_NOT_USABLE = "required_lens_not_usable"
REASON_DEFECTS = "reviewer_defect_findings"
REASON_REFINEMENT = "refinement_required"
REASON_PREVIEW_NOT_EVALUATED = "accept_preview_not_evaluated"
REASON_PREVIEW_BLOCKED = "accept_preview_blocked"
REASON_DESTRUCTIVE = "destructive_diff_blocker"
REASON_RISK_TIER = "risk_tier_not_low_or_medium"
# NF-2026-02751: the low/medium class's recent auto-accepts were reverted or
# caused defects above the earned-autonomy threshold: manager review.
REASON_EARNED_AUTONOMY_DEMOTED = "earned_autonomy_demoted"
# NF-2026-02682: the candidate edited a test validation_auto_rework amended into
# the card (NF-2026-01157: the worker could have weakened it): manager review.
REASON_AUTO_SCOPE_TEST_EDITED = "auto_scope_test_edited"
# NF-2026-03200: the candidate changed or removed an assertion of a test that
# returned this card, or that could not be decided: manager review.
REASON_RETURNED_TEST_CHANGED = "returned_test_assertion_changed"
# NF-2026-03384: the worker's supervisor vanished, its exit was never observed and
# no successful final result event was seen: the work may be unfinished. Manager review.
REASON_WORKER_EXIT_UNKNOWN_UNFINISHED = "worker_exit_unknown_no_result_event"
# NF-2026-02752: the candidate undoes lines a recent accept introduced, or the
# clobber check could not be decided: manager review. Owned by recent_accept_clobber.
REASON_RECENT_ACCEPT_CLOBBER = recent_accept_clobber.FINDING_KIND
REASON_CLOBBER_CHECK_UNAVAILABLE = recent_accept_clobber.NOTE_UNAVAILABLE
ELIGIBILITY_REASONS = (
    REASON_PACKET_UNAVAILABLE,
    REASON_PACKET_TRUNCATED,
    REASON_QUALITY_GATE,
    REASON_MCP_GATE_ABSENT,
    REASON_MCP_GATE,
    REASON_REPORTS_UNAVAILABLE,
    REASON_NO_REVIEWER,
    REASON_LENS_NOT_USABLE,
    REASON_DEFECTS,
    REASON_REFINEMENT,
    REASON_PREVIEW_NOT_EVALUATED,
    REASON_PREVIEW_BLOCKED,
    REASON_DESTRUCTIVE,
    REASON_RISK_TIER,
    REASON_EARNED_AUTONOMY_DEMOTED,
    REASON_AUTO_SCOPE_TEST_EDITED,
    REASON_RETURNED_TEST_CHANGED,
    REASON_RECENT_ACCEPT_CLOBBER,
    REASON_CLOBBER_CHECK_UNAVAILABLE,
    REASON_WORKER_EXIT_UNKNOWN_UNFINISHED,
)
# Packet keys build_review_packet adds from the card's amendment history.
PACKET_AUTO_SCOPE_TESTS = "auto_scope_amended_tests"
PACKET_AUTO_SCOPE_UNAVAILABLE = "auto_scope_amended_tests_unavailable"
# The returned-test guard section (returned_test_guard); set only for a returned card.
PACKET_RETURNED_TEST_GUARD = returned_test_guard.PACKET_KEY
# The class verdict (auto_accept_earned_autonomy.packet_verdict); absent means today's rule.
PACKET_EARNED_AUTONOMY = "earned_autonomy"
# The accept preview's clobber section (recent_accept_clobber.packet_section).
PACKET_RECENT_ACCEPT_CLOBBER = recent_accept_clobber.PREVIEW_KEY
# The unobserved-exit marker of the card's terminal evidence (worker_exit_packet_facts).
PACKET_WORKER_EXIT = "worker_exit_unknown"
# Attempt failures (never eligibility reasons).
REASON_ACCEPT_REFUSED = "accept_refused"
REASON_INTERNAL_ERROR = "auto_accept_internal_error"
REASON_INTERRUPTED = "auto_accept_interrupted"
# ``auto_commit_<commit state>:<commit reason>`` for an accept whose commit did not land.
REASON_AUTO_COMMIT = "auto_commit"
# The one commit state ``accept_commit.commit_promoted`` reports for a landed commit.
COMMIT_STATE_COMMITTED = "committed"

# ``owner_liveness`` verdicts; only ``dead`` lets a foreign running row be settled.
OWNER_ALIVE = "alive"
OWNER_DEAD = "dead"
OWNER_UNKNOWN = "unknown"
# The accept itself measured ~3 min; an unknown owner's claim older than this 10x headroom is stale.
ATTEMPT_STALE_SECONDS = 1800
# The host-pending wait lives in host_validation_stage (one definition); these are aliases.
# The wait stays below ATTEMPT_STALE_SECONDS so the running row is never reclaimed mid-wait.
HOST_PENDING_WAIT_SECONDS = host_validation_stage.HOST_PENDING_WAIT_SECONDS
HOST_PENDING_POLL_SECONDS = host_validation_stage.HOST_PENDING_POLL_SECONDS
REASON_HOST_PENDING_TIMEOUT = host_validation_stage.REASON_HOST_PENDING_TIMEOUT

# The manager wake an auto-accepted chain enqueues: the one the manager already consumes.
CALLBACK_TRANSITION = "review_ready"

# Accept-fold blocker kinds that have their own named eligibility reason.
_REFINEMENT_BLOCKER = "refinement_required"
_DESTRUCTIVE_BLOCKER = "destructive_diff_requires_manager_confirmation"

ATTEMPT_TABLE = (
    "CREATE TABLE IF NOT EXISTS auto_accept_lane_attempts ("
    "chain_id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, request_id TEXT NOT NULL, "
    "state TEXT NOT NULL, owner TEXT NOT NULL, owner_pid INTEGER NOT NULL DEFAULT 0, "
    "owner_start_ticks TEXT NOT NULL DEFAULT '', outcome_json TEXT NOT NULL DEFAULT '{}', "
    "declined_recorded INTEGER NOT NULL DEFAULT 0, started_at TEXT NOT NULL, "
    "finished_at TEXT NOT NULL DEFAULT '', begun_at TEXT NOT NULL DEFAULT '')"
)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def config_path(repo: str | Path) -> Path:
    return Path(repo).joinpath(*CONFIG_REL)


def _disabled(reason: str) -> dict[str, Any]:
    # A disabled config never widens.
    return {"enabled": False, "widen_high": False, "reason": reason}


def load_config(repo: str | Path) -> dict[str, Any]:
    """``{"enabled": bool, "widen_high": bool, "reason": str}``.

    Missing or unreadable means disabled. ``widen_high`` (NF-2026-03128) is the
    repository's opt-in for auto-accepting clean high-risk candidates: missing
    is False, a present non-boolean disables the whole config, and a disabled
    config never widens.
    """

    path = config_path(repo)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _disabled("config_missing")
    except OSError as exc:
        return _disabled(f"config_unreadable:{type(exc).__name__}")
    if len(raw) > CONFIG_MAX_BYTES:
        return _disabled("config_too_large")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return _disabled("config_invalid_json")
    if not isinstance(data, dict):
        return _disabled("config_not_an_object")
    enabled = data.get("enabled")
    if not isinstance(enabled, bool):
        return _disabled("config_enabled_not_boolean")
    widen_high = data.get("widen_high", False)
    if not isinstance(widen_high, bool):
        # Present but not a boolean (null included): unknown is never an opt-in.
        return _disabled("config_widen_high_not_boolean")
    return {
        "enabled": enabled,
        "widen_high": enabled and widen_high,
        "reason": "config_enabled" if enabled else "config_disabled",
    }


def _widen_high_opted_in(manager: Any) -> bool:
    """The repository's ``widen_high`` opt-in for ``manager.repo``; False on any doubt."""
    repo = getattr(manager, "repo", None)
    if not isinstance(repo, (str, Path)) or not str(repo):
        return False
    try:
        config = load_config(repo)
    except Exception:  # noqa: BLE001 -- an unreadable opt-in is no opt-in
        return False
    return config.get("enabled") is True and config.get("widen_high") is True


# ---------------------------------------------------------------------------
# Eligibility (pure)
# ---------------------------------------------------------------------------


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _rows(value: Any) -> list[Mapping[str, Any]]:
    return [row for row in value if isinstance(row, Mapping)] if isinstance(value, list) else []


def _defect_count(value: Any) -> int:
    """A count the packet recorded; a missing or unreadable count is never zero."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 1


def _count_or_none(value: Any) -> int | None:
    """A reported count for the callback facts; None when it was not recorded."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _required_lenses(packet: Mapping[str, Any], lenses: list[Mapping[str, Any]]) -> list[str]:
    """The risk profile's required lenses, plus any lens row marked required.

    A profile that names none (a low tier) still needs reviewer evidence before
    anything is accepted without a manager: every selected lens then counts as
    required, and with no selected lens at all the candidate is ineligible.
    """
    risk = _mapping(packet.get("risk"))
    required = [str(lens) for lens in (risk.get("required_reviewer_lenses") or []) if str(lens)]
    required.extend(str(row.get("lens") or "") for row in lenses if row.get("required") is True)
    if not required:
        required = [str(row.get("lens") or "") for row in lenses if row.get("selected") is True]
    return sorted({lens for lens in required if lens})


def _auto_scope_edit(packet: Mapping[str, Any]) -> str:
    """The detail for REASON_AUTO_SCOPE_TEST_EDITED, ``""`` when it does not apply.

    Unknown is never clean: an unreadable amendment history, or a changed-path
    list that cannot cover the whole diff while a test was auto-amended, refuses.
    """
    from .validation_auto_rework import _scope_path

    if packet.get(PACKET_AUTO_SCOPE_UNAVAILABLE) or PACKET_AUTO_SCOPE_TESTS not in packet:
        # build_review_packet always sets one of the two keys; neither is unknown.
        return "amendment_history_unavailable"
    amended = packet.get(PACKET_AUTO_SCOPE_TESTS)
    if not isinstance(amended, list):
        return "amendment_history_unavailable"
    if not amended:
        return ""
    diff = _mapping(packet.get("diff"))
    listed = diff.get("changed_paths")
    if not isinstance(listed, list):
        return "changed_paths_unavailable"
    changed = {_scope_path(path) for path in listed}
    edited = sorted({_scope_path(path) for path in amended} & changed)
    if edited:
        return ",".join(edited)
    count = diff.get("changed_path_count")
    if not isinstance(count, int) or isinstance(count, bool) or count > len(listed):
        return "changed_paths_incomplete"
    return ""


def _returned_test_edit(packet: Mapping[str, Any]) -> str:
    """The detail for REASON_RETURNED_TEST_CHANGED, ``""`` when it does not apply.

    ``build_review_packet`` sets the section only for a card that was returned
    (a never-returned card costs nothing); every state but ``clear`` refuses, so
    an unreadable history, workspace or test file is never read as clean.
    """
    if PACKET_RETURNED_TEST_GUARD not in packet:
        return ""
    section = packet.get(PACKET_RETURNED_TEST_GUARD)
    if not isinstance(section, Mapping):
        return "unavailable:malformed"
    state = section.get("state")
    if state == returned_test_guard.STATE_CLEAR:
        return ""
    if state == returned_test_guard.STATE_CHANGED:
        ids = {str(row.get("test_id") or "") for row in _rows(section.get("findings"))}
        return ",".join(sorted(ids - {""})) or "changed"
    return f"unavailable:{section.get('reason') or 'unknown'}"


def eligibility(packet: Mapping[str, Any] | None) -> tuple[bool, list[str]]:
    """``(eligible, reasons)`` over one review packet; no I/O, no clock.

    Eligible only when every condition holds: the quality gate passed, the
    worker MCP gate is satisfied, every required reviewer lens is selected and
    usable, no reviewer reported a defect (observations are allowed), nothing
    requires refinement, the accept preview was evaluated and is not blocked,
    no destructive-diff check failed, and the higher of the effective and the
    card-declared risk tier is low or medium. Each failing condition
    contributes one named reason.
    """
    from . import quality_evidence

    if not isinstance(packet, Mapping) or packet.get("ok") is not True:
        return False, [REASON_PACKET_UNAVAILABLE]
    reasons: list[str] = []
    if _mapping(packet.get("truncation")).get("dropped_sections"):
        reasons.append(REASON_PACKET_TRUNCATED)
    gates = _mapping(packet.get("gates"))
    if gates.get("quality_gate_passed") is not True:
        reasons.append(REASON_QUALITY_GATE)
    mcp = _mapping(gates.get("worker_mcp_gate"))
    if mcp.get("present") is not True:
        reasons.append(REASON_MCP_GATE_ABSENT)
    elif mcp.get("satisfied") is not True or mcp.get("receipt_conformance_blocking"):
        # Fail closed: a present gate is cleared only by an explicit
        # ``satisfied: true``, whatever ``gated`` says or omits.
        reasons.append(REASON_MCP_GATE)

    review = _mapping(packet.get("review"))
    lenses = _rows(review.get("lenses"))
    if packet.get("reviewer_reports_unavailable"):
        reasons.append(REASON_REPORTS_UNAVAILABLE)
    required = _required_lenses(packet, lenses)
    if not required:
        reasons.append(REASON_NO_REVIEWER)
    for lens in required:
        if not any(
            str(row.get("lens") or "") == lens
            and row.get("selected") is True
            and row.get("usable") is True
            for row in lenses
        ):
            reasons.append(f"{REASON_LENS_NOT_USABLE}:{lens}")
    defect_lenses = sorted(
        {str(row.get("lens") or "") for row in lenses if _defect_count(row.get("finding_count"))}
    )
    findings = _rows(review.get("findings"))
    if defect_lenses or findings:
        detail = ",".join(lens for lens in defect_lenses if lens) or str(len(findings))
        reasons.append(f"{REASON_DEFECTS}:{detail}")

    preview = _mapping(packet.get("accept_preview"))
    blockers = _rows(preview.get("blockers"))
    kinds = [str(row.get("kind") or "") for row in blockers]
    if review.get("refine_required") or _REFINEMENT_BLOCKER in kinds:
        reasons.append(REASON_REFINEMENT)
    if preview.get("evaluated") is not True:
        reasons.append(REASON_PREVIEW_NOT_EVALUATED)
    else:
        named = [kind for kind in kinds if kind not in (_REFINEMENT_BLOCKER, _DESTRUCTIVE_BLOCKER)]
        reasons.extend(f"{REASON_PREVIEW_BLOCKED}:{kind or 'unnamed'}" for kind in named)
        if preview.get("blocked") is not False and not blockers:
            # Blocked with nothing named, or an unknown ``blocked``: never clear.
            reasons.append(REASON_PREVIEW_BLOCKED)
    # NF-2026-02752: a candidate that undoes a recent accept's lines, or whose
    # clobber check could not be decided, goes to the manager (fail closed).
    if PACKET_RECENT_ACCEPT_CLOBBER in packet:
        refusal = recent_accept_clobber.lane_refusal(packet.get(PACKET_RECENT_ACCEPT_CLOBBER))
        if refusal:
            reasons.append(refusal)

    for row in _rows(gates.get("destructive_diff_checks")):
        if str(row.get("status") or "") == quality_evidence.STATUS_FAILED:
            reasons.append(f"{REASON_DESTRUCTIVE}:{row.get('check_id') or 'unnamed'}")
    for row in blockers:
        if str(row.get("kind") or "") == _DESTRUCTIVE_BLOCKER:
            reasons.append(f"{REASON_DESTRUCTIVE}:{row.get('detail') or 'unnamed'}")

    edited = _auto_scope_edit(packet)
    if edited:
        reasons.append(f"{REASON_AUTO_SCOPE_TEST_EDITED}:{edited}")
    weakened = _returned_test_edit(packet)
    if weakened:
        reasons.append(f"{REASON_RETURNED_TEST_CHANGED}:{weakened}")
    if PACKET_WORKER_EXIT in packet:
        # Fail closed: only an explicit ``result_event: true`` lets such a candidate through.
        exit_section = packet[PACKET_WORKER_EXIT]
        if not isinstance(exit_section, Mapping) or exit_section.get("result_event") is not True:
            reasons.append(REASON_WORKER_EXIT_UNKNOWN_UNFINISHED)

    tier = _decided_tier(packet)
    # NF-2026-02751: the class verdict narrows low/medium and (opt-in) widens high.
    earned = packet.get(PACKET_EARNED_AUTONOMY)
    if tier in ELIGIBLE_RISK_TIERS:
        demoted = auto_accept_earned_autonomy.demoted_reason(tier, earned)
        if demoted:
            reasons.append(f"{REASON_EARNED_AUTONOMY_DEMOTED}:{demoted}")
    elif not widened_high(packet):
        reasons.append(f"{REASON_RISK_TIER}:{tier or 'unknown'}")

    unique = list(dict.fromkeys(reason[:300] for reason in reasons))[:MAX_REASONS]
    return not unique, unique


def _eligibility_tier(risk: Mapping[str, Any], ranked_tiers: tuple[str, ...]) -> str:
    """The tier eligibility and the earned-autonomy lookup are decided on.

    NF-2026-03042: the higher, by ``ranked_tiers`` (``quality_evidence.RISK_TIERS``,
    lowest first), of the measured ``effective_tier`` and the card's declared
    ``card_declared_risk_tier``: a manager-declared high card is never
    auto-accepted because its diff measured lower. Only a known declared tier
    above a known effective tier raises it; a missing or unknown declared tier
    keeps the effective tier, and an unknown effective tier stays unknown so
    it is still refused (fail closed: a declared tier never makes it eligible).
    """
    effective = str(risk.get("effective_tier") or "").strip().lower()
    declared = str(risk.get("card_declared_risk_tier") or "").strip().lower()
    if effective in ranked_tiers and declared in ranked_tiers:
        if ranked_tiers.index(declared) > ranked_tiers.index(effective):
            return declared
    return effective


def _decided_tier(packet: Mapping[str, Any]) -> str:
    """The packet's decided tier: :func:`_eligibility_tier` over its risk section."""
    from . import quality_evidence

    return _eligibility_tier(_mapping(packet.get("risk")), quality_evidence.RISK_TIERS)


def widened_high(packet: Mapping[str, Any] | None) -> bool:
    """True only when the packet's decided tier is high and its own class verdict
    widened it under the repository opt-in (NF-2026-03128).

    The one predicate :func:`eligibility` admits a high candidate by and
    :func:`run_attempt` confirms the high-risk accept by.
    """
    if not isinstance(packet, Mapping):
        return False
    return auto_accept_earned_autonomy.widened_for(
        _decided_tier(packet), packet.get(PACKET_EARNED_AUTONOMY)
    )


def eligibility_facts(packet: Mapping[str, Any] | None) -> dict[str, Any]:
    """The bounded facts an eligibility verdict was decided on, for the callback."""
    packet = _mapping(packet)
    gates = _mapping(packet.get("gates"))
    mcp = _mapping(gates.get("worker_mcp_gate"))
    review = _mapping(packet.get("review"))
    lenses = _rows(review.get("lenses"))
    preview = _mapping(packet.get("accept_preview"))
    return {
        "effective_tier": str(_mapping(packet.get("risk")).get("effective_tier") or "")[:20],
        "quality_gate_passed": gates.get("quality_gate_passed") is True,
        "worker_mcp_gate_satisfied": mcp.get("satisfied"),
        "accept_preview_evaluated": preview.get("evaluated") is True,
        "accept_preview_blocked": preview.get("blocked"),
        "lenses": [
            {
                "lens": str(row.get("lens") or "")[:40],
                "usable": row.get("usable") is True,
                "finding_count": _defect_count(row.get("finding_count")),
                "observation_count": _count_or_none(row.get("observation_count")),
            }
            for row in lenses[:10]
        ],
        "changed_path_count": _mapping(packet.get("diff")).get("changed_path_count"),
    }


# ---------------------------------------------------------------------------
# The accept attempt
# ---------------------------------------------------------------------------


def build_review_packet(manager: Any, *, request_id: str, task_id: str) -> dict[str, Any]:
    """The packet ``aiworkhub_review_packet`` returns for this request.

    The same three calls in the same order as ``server._review_packet_one``:
    the read-only accept preview, the selected reviewers' sealed reports, and
    :func:`completion_inbox.review_packet` over both. Nothing is re-derived.
    """
    from . import completion_inbox, process_launcher_accept_review

    # NF-2026-03128: read once; it drives the preview's high-risk confirmation
    # and the class verdict alike. Without the opt-in the preview call is
    # exactly today's (no keyword), so its high-risk blocker stays in place.
    widen_high = _widen_high_opted_in(manager)
    confirm = {"confirm_high_risk": True} if widen_high else {}
    preview = manager.accept_preview(request_id, task_id, **confirm)
    preview = preview if isinstance(preview, dict) else None
    reviewer_ids = preview.get("reviewer_request_ids") if preview is not None else None
    reports = (
        process_launcher_accept_review.preview_reviewer_reports(
            manager, task_id, request_id, reviewer_ids
        )
        if isinstance(reviewer_ids, list) and reviewer_ids
        else []
    )
    # NF-2026-03200: read before the packet is built so the manager's packet carries
    # the same section; a card never returned reads nothing.
    # The card is read once here and handed to both card sections below.
    card = _read_card(manager, task_id)
    returned = returned_test_packet_facts(manager, task_id, card=card)
    packet = completion_inbox.review_packet(
        request_id,
        task_id=task_id,
        accept_preview=preview,
        max_bytes=PACKET_MAX_BYTES,
        **({"reviewer_reports": reports} if reports else {}),
        **returned,
    )
    if isinstance(packet, dict) and isinstance(reviewer_ids, list) and reviewer_ids and not reports:
        packet["reviewer_reports_unavailable"] = True
    if isinstance(packet, dict):
        packet.update(auto_scope_packet_facts(manager, task_id, card))
        packet.update(returned)
        packet.update(worker_exit_packet_facts(card))
        # NF-2026-02752: carry the preview's clobber section so eligibility stays pure.
        clobber_section = recent_accept_clobber.packet_section(preview)
        if clobber_section is not None:
            packet[PACKET_RECENT_ACCEPT_CLOBBER] = clobber_section
        # NF-2026-02751: read the class history here so eligibility stays pure.
        # NF-2026-03128: looked up with the tier eligibility decides on, so a
        # declared-high card measured lower is judged by its high class.
        packet[PACKET_EARNED_AUTONOMY] = auto_accept_earned_autonomy.packet_verdict(
            manager,
            task_id=task_id,
            tier=_decided_tier(packet),
            widen_high=widen_high,
        )
    return packet


# Passed as ``card`` when the caller has not read the card: the helper reads it then.
_UNREAD: Any = object()


def _read_card(manager: Any, task_id: str) -> Any:
    """The card the repo holds for ``task_id``, or None when it cannot be read."""
    from . import task_store

    try:
        return task_store.get_task(manager.repo, task_id)
    except Exception:  # noqa: BLE001 -- unknown history refuses in eligibility
        return None


def auto_scope_packet_facts(
    manager: Any, task_id: str, card: Any = _UNREAD
) -> dict[str, Any]:
    """The test paths validation_auto_rework amended into this card (NF-2026-02682).

    Read here, from the card's own amendment history, so :func:`eligibility`
    stays free of I/O; an unreadable card is recorded as unavailable, never as
    "nothing amended". ``card`` is the card the caller already read, if any.
    """
    from . import validation_auto_rework

    if card is _UNREAD:
        card = _read_card(manager, task_id)
    if not isinstance(card, Mapping):
        return {PACKET_AUTO_SCOPE_UNAVAILABLE: True}
    paths = validation_auto_rework.auto_amended_paths(card)
    if not paths and validation_auto_rework._auto_amended_before(card):
        # The once-only check sees an auto-amendment the path list cannot name:
        # the edited-test comparison would be vacuous, so it is unknown, not clean.
        return {PACKET_AUTO_SCOPE_UNAVAILABLE: True}
    return {PACKET_AUTO_SCOPE_TESTS: paths}


def returned_test_packet_facts(
    manager: Any, task_id: str, *, card: Any = _UNREAD
) -> dict[str, Any]:
    """The returned-test guard section for this card (NF-2026-03200).

    ``{}`` for a card that was never returned: nothing is read for it. Read
    here, so :func:`eligibility` stays free of I/O. An unreadable card yields
    ``{}`` too, because :func:`auto_scope_packet_facts` already records it as
    unavailable and refuses; every other unknown is an ``unavailable`` section.
    The key is the one ``completion_inbox.review_packet`` takes as a keyword.
    """
    if card is _UNREAD:
        card = _read_card(manager, task_id)
    if not isinstance(card, Mapping):
        return {}
    section = returned_test_guard.returned_test_section(
        manager.repo, {**card, "task_id": task_id}
    )
    return {} if section is None else {PACKET_RETURNED_TEST_GUARD: section}


def worker_exit_packet_facts(card: Any) -> dict[str, Any]:
    """The unobserved-exit marker of the card's terminal evidence (NF-2026-03384).

    ``{}`` for a card whose worker exit was observed. A card admitted by a retry
    after a supervisor loss carries ``worker_exit`` and ``result_event`` in its
    terminal review evidence; read here so :func:`eligibility` stays free of I/O.
    """
    terminal = card.get("terminal_review") if isinstance(card, Mapping) else None
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    if not isinstance(evidence, Mapping) or "worker_exit" not in evidence:
        return {}
    return {
        PACKET_WORKER_EXIT: {
            "worker_exit": str(evidence.get("worker_exit"))[:60],
            "result_event": evidence.get("result_event") is True,
        }
    }


def _accept_scope(task_id: str) -> Any:
    """The server's accept scope for ``task_id`` when the MCP server is loaded here.

    ``server._TaskAcceptScope`` holds the card's accept lock and announces the card
    to lifecycle writes across the whole accept (NF-2026-02587). It enters the
    canonical-tree section only at promotion, through the hook the tool binds too
    (NF-2026-02661), so validation runs outside the section while the promotion and
    commit of one accept stay exclusive against every other accept, lane or tool.
    It is looked up, never imported: importing the server module would start
    nothing useful here and pull the whole MCP surface in.
    """
    server = sys.modules.get(f"{__package__}.server")
    scope = getattr(server, "_TaskAcceptScope", None)
    if callable(scope):
        return scope(task_id)
    return contextlib.nullcontext()


def _settle_callbacks(repo: str | Path, task_id: str) -> dict[str, Any]:
    """NF-2026-02703: settle the leased callback batches of the accepted card.

    Bound to the lane's own ``repo`` (task ids repeat across repos).  Best-effort:
    nothing raises and the accept is never undone.
    """
    try:
        from . import core

        reply = core.settle_callbacks_after_decision(task_id, repo=repo)
        return dict(reply) if isinstance(reply, Mapping) else {"callback_settled": []}
    except Exception as exc:  # noqa: BLE001 -- the accept already landed
        return {"callback_settled": [], "callback_settle_error": f"settle_failed:{type(exc).__name__}"}


def _schedule_posix_replay(
    repo: str | Path, task_id: str, request_id: str, commit: Any, card: Any
) -> dict[str, Any]:
    """NF-2026-02904: queue the background POSIX replay of the lane's accept commit.

    Bound to the lane's own ``repo``; never waits, never raises, and its
    result is not part of the accept reply.
    """
    try:
        from . import core

        return core.schedule_posix_replay_after_accept(
            task_id, request_id, commit, card if isinstance(card, Mapping) else None, repo=repo
        )
    except Exception as exc:  # noqa: BLE001 -- the accept already landed
        return {"scheduled": False, "reason": f"schedule_failed:{type(exc).__name__}"}


def run_accept(
    manager: Any,
    *,
    repo: str | Path,
    task_id: str,
    request_id: str,
    confirm_high_risk: bool = False,
) -> dict[str, Any]:
    """``aiworkhub_agent_accept_review`` with its defaults, as the lane actor.

    ``accept_review`` with every override at its default (measured tier,
    every verified bound reviewer, no destructive confirmation), then
    ``auto_commit`` of exactly the promoted paths with the Resolves trailer,
    then ``no_new_lesson_reason=mechanical_change_only``. A commit or
    disposition failure never undoes an accept that landed.

    Validation runs outside the canonical-tree section; the lane enters it only
    to promote and commit (see :func:`_run_accept`). ``confirm_high_risk``
    (NF-2026-03128) is True only when :func:`run_attempt` found the packet's
    high class widened under the repository opt-in; only then does
    ``accept_review`` receive ``confirm_high_risk=True``, otherwise the call
    carries no such keyword at all.

    The reply carries ``accept_phase_seconds`` (NF-2026-02425), refusals
    included: this call's seconds per phase plus ``unattributed``.
    """
    from . import process_launcher_accept_review

    started = process_launcher_accept_review.accept_total_started()
    with process_launcher_accept_review.accept_phases_recorded() as phases:
        reply = _run_accept(
            manager,
            repo=repo,
            task_id=task_id,
            request_id=request_id,
            confirm_high_risk=confirm_high_risk,
        )
        reply[process_launcher_accept_review.ACCEPT_PHASE_SECONDS_KEY] = (
            process_launcher_accept_review.phases_with_unattributed(phases, started)
        )
    return reply


def _run_accept(
    manager: Any,
    *,
    repo: str | Path,
    task_id: str,
    request_id: str,
    confirm_high_risk: bool,
) -> dict[str, Any]:
    """The accept :func:`run_accept` performs, inside its phase recorder.

    The card's accept lock and registration are held for the whole call
    (``_TaskAcceptScope``). The canonical-tree section is entered only when the
    accept promotes, through the hook the scope binds: the host gate first, then
    the section, then a snapshot taken inside it. The commit is judged against
    that snapshot and runs before the scope ends.
    """
    from . import accept_commit, accept_overlap_steer, learning_commit_store, task_store
    from . import process_launcher_accept_review, process_launcher_ext17

    confirm = {"confirm_high_risk": True} if confirm_high_risk is True else {}
    with _accept_scope(task_id) as scope:
        # The unlocked snapshot serves a manager that promotes without the bound
        # hook; with the hook, the commit uses the snapshot retaken in the section.
        snapshots = [accept_commit.snapshot_before_accept(repo, auto_commit=True)]
        binder: Any = contextlib.nullcontext()
        if scope is not None:

            def _enter_then_snapshot() -> dict[str, Any] | None:
                refusal = scope.enter_promotion(request_id)
                if refusal is None and len(snapshots) == 1:
                    snapshots.append(accept_commit.snapshot_before_accept(repo, auto_commit=True))
                return refusal

            binder = process_launcher_accept_review.promotion_section_bound(_enter_then_snapshot)
        with binder:
            result = manager.accept_review(request_id, task_id, **confirm)
        if not isinstance(result, dict) or result.get("ok") is not True:
            error = result.get("error") if isinstance(result, Mapping) else None
            return {"ok": False, "error": str(error or "accept_review_invalid_reply")[:400]}
        # accept_review takes no actor argument; the lane's receipt names it.
        receipt: dict[str, Any] = {
            "schema_id": ACCEPT_RECEIPT_SCHEMA_ID, **result, "accepted_by": ACTOR,
        }
        try:
            card = task_store.get_task(repo, task_id)
        except Exception:  # noqa: BLE001 -- the accept landed; the card read is best-effort
            card = None
        # A promotion the bound hook did not enter takes the section here, as the
        # tool's commit does; a busy section commits nothing and says so.
        busy = None
        if scope is not None and result.get("promoted_paths"):
            busy = scope.enter_section()
        if busy is None:
            commit = accept_commit.commit_promoted(
                snapshots[-1],
                receipt,
                card if isinstance(card, dict) else None,
                task_id=task_id,
                request_id=request_id,
            )
        else:
            commit = {
                "state": "failed",
                "reason": "canonical_section_busy",
                "paths": list(result.get("promoted_paths") or []),
                "message_subject": "",
            }
    _schedule_posix_replay(repo, task_id, request_id, commit, card)
    settle = _settle_callbacks(repo, task_id)
    try:
        disposition: Any = learning_commit_store.record_disposition(
            repo,
            task_id=task_id,
            request_id=request_id,
            disposition=learning_commit_store.DISPOSITION_NO_NEW_LESSON,
            reason=NO_NEW_LESSON_REASON,
            recorded_by=ACTOR,
        )
    except Exception as exc:  # noqa: BLE001 -- the accept already landed
        disposition = {"ok": False, "error": f"learning_closeout_failed:{type(exc).__name__}"}
    paths = result.get("promoted_paths")
    # NF-2026-02998: tell overlapping running workers; best effort, never raises.
    overlap = accept_overlap_steer.steer_after_accept(
        repo,
        {**result, "commit": commit},
        task_id=task_id,
        request_id=request_id,
        manager={"provider": ACTOR, "session_id": f"{ACTOR}:{request_id}"[:128]},
    )
    # NF-2026-03139: dependents start only after the accept scope, its commit
    # (a failed or skipped one included) and steering, so they seed from HEAD.
    started = process_launcher_ext17.start_dependents_after_accept(
        Path(repo), task_id, {"ok": True}
    )
    reply: dict[str, Any] = {
        "ok": True,
        "accepted_by": ACTOR,
        "commit": dict(commit) if isinstance(commit, Mapping) else {},
        "promoted_path_count": len(paths) if isinstance(paths, list) else 0,
        "learning_disposition": disposition,
        "callback_settled": settle.get("callback_settled", []),
        "overlap_steering": overlap,
        "dependency_autolaunch": started.get("dependency_autolaunch"),
    }
    if settle.get("callback_settle_error"):
        reply["callback_settle_error"] = settle["callback_settle_error"]
    return reply


def _commit_facts(commit: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "state": str(commit.get("state") or "")[:40],
        "sha": str(commit.get("sha") or "")[:64],
        "reason": str(commit.get("reason") or "")[:200],
    }


def _disposition_facts(value: Any) -> dict[str, Any]:
    value = _mapping(value)
    return {
        key: str(value.get(key) or "")[:200]
        for key in ("disposition", "reason", "recorded_by", "error")
        if value.get(key)
    }


_host_pending = host_validation_stage.host_pending


def run_attempt(
    manager: Any,
    *,
    repo: str | Path,
    task_id: str,
    request_id: str,
    packet_fn: Callable[..., Any] = build_review_packet,
    accept_fn: Callable[..., Any] = run_accept,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    begin_fn: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Decide eligibility, then accept. Returns the outcome; never raises.

    The first accept answers ``host_validation_pending`` while the background host
    validation starts; that refusal is transient, so the accept is retried every
    ``HOST_PENDING_POLL_SECONDS`` until a non-pending answer or the
    ``HOST_PENDING_WAIT_SECONDS`` deadline (``..._pending_timeout``).
    """
    from . import process_launcher_accept_review

    outcome: dict[str, Any] = {
        "schema_id": OUTCOME_SCHEMA_ID,
        "actor": ACTOR,
        "task_id": str(task_id),
        "request_id": str(request_id),
        # NF-2026-02425: the accept's phase seconds; {} when no accept ran.
        process_launcher_accept_review.ACCEPT_PHASE_SECONDS_KEY: {},
    }
    try:
        packet = packet_fn(manager, request_id=request_id, task_id=task_id)
        eligible, reasons = eligibility(packet)
        outcome["eligibility"] = {
            "eligible": eligible,
            "reasons": reasons,
            "facts": eligibility_facts(packet),
        }
        if not eligible:
            return {**outcome, "state": STATE_REFUSED, "reasons": reasons}
        # NF-2026-03128: only an accept whose high class widened carries the
        # manager's high-risk confirmation; every other accept is today's call.
        confirm = {"confirm_high_risk": True} if widened_high(packet) else {}
        # NF-2026-03326: the begin is recorded once, before the first accept call
        # and never per host-pending poll. A failed write fails the attempt here,
        # so an accept whose begin is unrecorded is never started.
        if begin_fn is not None:
            begin_fn()
        accepted = host_validation_stage.wait_out_host_pending(
            lambda: accept_fn(
                manager, repo=repo, task_id=task_id, request_id=request_id, **confirm
            ),
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
        )
    except Exception as exc:  # noqa: BLE001 -- every failure returns to the manager
        return {
            **outcome,
            "state": STATE_FAILED,
            "reasons": [f"{REASON_INTERNAL_ERROR}:{type(exc).__name__}"],
        }
    # NF-2026-02425: the phases of the accept call that settled this attempt (a
    # host-pending retry overwrites the earlier ones).
    outcome[process_launcher_accept_review.ACCEPT_PHASE_SECONDS_KEY] = (
        _mapping(accepted).get(process_launcher_accept_review.ACCEPT_PHASE_SECONDS_KEY) or {}
    )
    if not isinstance(accepted, Mapping) or accepted.get("ok") is not True:
        error = accepted.get("error") if isinstance(accepted, Mapping) else None
        return {
            **outcome,
            "state": STATE_FAILED,
            "reasons": [f"{REASON_ACCEPT_REFUSED}:{error or 'unknown'}"[:400]],
        }
    commit = _commit_facts(_mapping(accepted.get("commit")))
    landed = {
        **outcome,
        "accepted_by": ACTOR,
        "commit": commit,
        "promoted_path_count": accepted.get("promoted_path_count"),
        "learning_disposition": _disposition_facts(accepted.get("learning_disposition")),
    }
    if commit["state"] != COMMIT_STATE_COMMITTED:
        # The accept landed but its commit did not: never report it as
        # auto-accepted; the manager is called to commit it by hand.
        return {
            **landed,
            "state": STATE_ACCEPTED_UNCOMMITTED,
            "reasons": [
                f"{REASON_AUTO_COMMIT}_{commit['state'] or 'unknown'}:"
                f"{commit['reason'] or 'unnamed'}"[:400]
            ],
        }
    return {**landed, "state": STATE_ACCEPTED, "reasons": []}


def interrupted_outcome(task_id: str, request_id: str) -> dict[str, Any]:
    """The outcome of a running row no live runner in this process still owns."""
    return {
        "schema_id": OUTCOME_SCHEMA_ID,
        "actor": ACTOR,
        "task_id": str(task_id),
        "request_id": str(request_id),
        "state": STATE_FAILED,
        "reasons": [REASON_INTERRUPTED],
    }


# ---------------------------------------------------------------------------
# Off-loop runner
# ---------------------------------------------------------------------------


def _refused_outcome(task_id: str, request_id: str, exc: BaseException) -> dict[str, Any]:
    """The refused attempt an exception ends an attempt in: named by its type, never a pass."""
    return {
        **interrupted_outcome(task_id, request_id),
        "reasons": [f"{REASON_INTERNAL_ERROR}:{type(exc).__name__}"],
    }


def _pool_width() -> int:
    """Attempts the lane runs at once: a quarter of the observed CPU capacity, 1 to 3.

    Each accept's own validation already fans out across cores under the host
    slots, so a wide lane pool would only queue behind those slots. The canonical
    section serializes promotion and commit at any width, so the width changes
    throughput only.
    """
    from . import parallelism

    return min(3, max(1, parallelism.get_cpu_capacity() // 4))


class AutoAcceptRunner:
    """Run attempts off the review drain loop, on a small bounded pool.

    Up to :func:`_pool_width` attempts run at once, so cards of different ids
    validate side by side. Each one holds the canonical-tree section only from its
    promotion through its commit (the lane's :class:`server._TaskAcceptScope`), so
    promotion and ``git commit`` never interleave. Results are collected, not pushed.
    """

    def __init__(
        self,
        *,
        packet_fn: Callable[..., Any] = build_review_packet,
        accept_fn: Callable[..., Any] = run_accept,
    ) -> None:
        self.owner = f"{ACTOR}:{uuid.uuid4().hex}"
        # This process's identity, persisted with every row it claims, so a
        # runner in another process can tell a live owner from a dead one.
        self.owner_pid = os.getpid()
        self.owner_start_ticks = _own_start_ticks(self.owner_pid)
        self.packet_fn = packet_fn
        self.accept_fn = accept_fn
        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._futures: dict[int, Future[dict[str, Any]]] = {}
        self._results: dict[int, dict[str, Any]] = {}
        # Claimed (inside the settle transaction) but not yet submitted.
        self._reserved: set[int] = set()

    def _pool(self) -> ThreadPoolExecutor:
        if self._executor is None:
            pool = ThreadPoolExecutor(
                max_workers=_pool_width(), thread_name_prefix="aiworkhub-auto-accept"
            )
            self._executor = pool
            # NF-2026-03183: interpreter exit closes every pool before it joins
            # threads, so an attempt still running here would fail on the next
            # pool it opens. Exit waits for it first (wait=True, nothing
            # cancelled); the work_threads hook runs before the pools close.
            on_exit(lambda: pool.shutdown(wait=True))
        return self._executor

    def submit(
        self,
        chain_id: int,
        manager: Any,
        *,
        repo: str | Path,
        task_id: str,
        request_id: str,
        begin_fn: Callable[[], None] | None = None,
    ) -> bool:
        """Start the attempt :meth:`reserve` claimed for ``chain_id``.

        False when ``chain_id`` was never reserved (its claim did not commit,
        or it was released) or its attempt already started. The attempt records
        its begin through ``begin_fn``, by default :func:`record_begun` for this
        runner's row.
        """
        chain = int(chain_id)
        def _record_own_begin() -> None:
            record_begun(
                repo, chain_id=chain, owner=self.owner,
                now=datetime.now(timezone.utc).isoformat(),
            )

        begin = begin_fn if begin_fn is not None else _record_own_begin

        with self._lock:
            if chain not in self._reserved or chain in self._futures or chain in self._results:
                return False
            try:
                future = self._pool().submit(
                    run_attempt,
                    manager,
                    repo=repo,
                    task_id=task_id,
                    request_id=request_id,
                    packet_fn=self.packet_fn,
                    accept_fn=self.accept_fn,
                    begin_fn=begin,
                )
            except Exception as exc:  # noqa: BLE001 -- handed to the manager, never raised
                # The pool could not start the attempt: it is refused here, not left reserved,
                # so the next settle() answers manager_ready for the chain.
                self._reserved.discard(chain)
                self._results[chain] = _refused_outcome(task_id, request_id, exc)
                return False
            self._reserved.discard(chain)
            self._futures[chain] = future

        def _collect(done: Future[dict[str, Any]]) -> None:
            try:
                result = done.result()
            except BaseException as exc:  # noqa: BLE001 -- run_attempt never raises; belt only
                result = _refused_outcome(task_id, request_id, exc)
            with self._lock:
                self._futures.pop(chain, None)
                self._results[chain] = result

        future.add_done_callback(_collect)
        return True

    def reserve(self, chain_id: int) -> None:
        """Mark ``chain_id`` tracked, with no result, from its claim until submit."""
        with self._lock:
            self._reserved.add(int(chain_id))

    def release(self, chain_id: int) -> None:
        """Drop a reservation whose claim did not commit; a started attempt is kept."""
        with self._lock:
            self._reserved.discard(int(chain_id))

    def tracking(self, chain_id: int) -> bool:
        chain = int(chain_id)
        with self._lock:
            return chain in self._reserved or chain in self._futures or chain in self._results

    def result(self, chain_id: int) -> dict[str, Any] | None:
        """The finished outcome, or None while the attempt still runs."""
        with self._lock:
            return self._results.get(int(chain_id))

    def forget(self, chain_id: int) -> None:
        """Drop a result only after its outcome was durably persisted."""
        with self._lock:
            self._results.pop(int(chain_id), None)

    def wait(self, timeout: float | None = None) -> bool:
        """Block until every submitted attempt has a result (tests, shutdown)."""
        with self._lock:
            futures = list(self._futures.values())
        for future in futures:
            try:
                future.result(timeout=timeout)
            except BaseException:  # noqa: BLE001 -- collected by the done callback
                pass
        with self._lock:
            return not self._futures

    def shutdown(self) -> None:
        with self._lock:
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=True)


_DEFAULT_RUNNER: AutoAcceptRunner | None = None
_DEFAULT_RUNNER_LOCK = threading.Lock()


def default_runner() -> AutoAcceptRunner:
    """One runner per process, so its owner token is stable across drain passes."""
    global _DEFAULT_RUNNER
    with _DEFAULT_RUNNER_LOCK:
        if _DEFAULT_RUNNER is None:
            _DEFAULT_RUNNER = AutoAcceptRunner()
        return _DEFAULT_RUNNER


# ---------------------------------------------------------------------------
# Attempt ledger (executed on a connection the orchestrator owns)
# ---------------------------------------------------------------------------


class Attempt(NamedTuple):
    chain_id: int
    task_id: str
    request_id: str
    state: str
    owner: str
    outcome: dict[str, Any]
    declined_recorded: bool
    owner_pid: int = 0
    owner_start_ticks: str = ""
    # The ``now`` claim_attempt stored; bounds how long an unknown owner defers.
    started_at: str = ""
    # When run_attempt recorded that the accept is about to start; empty means
    # the attempt was only queued and may be claimed again by a later runner.
    begun_at: str = ""


class Decision(NamedTuple):
    action: str
    outcome: dict[str, Any] | None = None
    persisted_result: bool = False


def _bounded_json(value: Mapping[str, Any]) -> str:
    text = json.dumps(dict(value), ensure_ascii=False, sort_keys=True, default=str)
    if len(text.encode("utf-8")) <= MAX_OUTCOME_BYTES:
        return text
    # Keep the verdict; drop the facts that pushed it over the bound.
    slim = {
        key: value[key]
        for key in (
            "schema_id", "actor", "accepted_by", "task_id", "request_id", "state", "reasons",
            "commit", "promoted_path_count",
        )
        if key in value
    }
    slim["truncated"] = True
    return json.dumps(slim, ensure_ascii=False, sort_keys=True, default=str)[:MAX_OUTCOME_BYTES]


def _has_begun_column(conn: sqlite3.Connection) -> bool:
    return any(
        str(row[1]) == "begun_at"
        for row in conn.execute("PRAGMA table_info(auto_accept_lane_attempts)").fetchall()
    )


def ensure_attempt_table(conn: sqlite3.Connection) -> None:
    """Create the attempt table, or add ``begun_at`` to one made before it existed.

    The one place the table is ensured. A row claimed before the column existed
    has an unknown begin state, so the same step backfills it as begun (never
    re-run); the ALTER and the backfill commit together or not at all.
    """
    conn.execute(ATTEMPT_TABLE)
    if _has_begun_column(conn):
        return
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN IMMEDIATE")
    try:
        if not _has_begun_column(conn):  # re-checked under the write lock
            conn.execute(
                "ALTER TABLE auto_accept_lane_attempts "
                "ADD COLUMN begun_at TEXT NOT NULL DEFAULT ''"
            )
            conn.execute(
                "UPDATE auto_accept_lane_attempts "
                "SET begun_at=COALESCE(NULLIF(started_at, ''), 'legacy')"
            )
    except BaseException:
        if own:
            conn.rollback()
        raise
    if own:
        conn.commit()


def read_attempt(conn: sqlite3.Connection, chain_id: int) -> Attempt | None:
    """The chain's attempt row, by reads alone: a watcher calls this on ``mode=ro``.

    A table made before ``begun_at`` existed answers what the upgrade in
    :func:`ensure_attempt_table` would store: its rows count as begun.
    """
    begun = "begun_at" if _has_begun_column(conn) else "COALESCE(NULLIF(started_at, ''), 'legacy')"
    row = conn.execute(
        "SELECT chain_id, task_id, request_id, state, owner, outcome_json, declined_recorded, "
        f"owner_pid, owner_start_ticks, started_at, {begun} FROM auto_accept_lane_attempts "
        "WHERE chain_id=?",
        (int(chain_id),),
    ).fetchone()
    if row is None:
        return None
    try:
        outcome = json.loads(str(row[5] or "{}"))
    except ValueError:
        outcome = {}
    try:
        owner_pid = int(row[7] or 0)
    except (TypeError, ValueError):
        owner_pid = 0
    return Attempt(
        int(row[0]), str(row[1]), str(row[2]), str(row[3]), str(row[4]),
        outcome if isinstance(outcome, dict) else {}, bool(row[6]),
        owner_pid, str(row[8] or ""), str(row[9] or ""), str(row[10] or ""),
    )


def record_begun(repo: str | Path, *, chain_id: int, owner: str, now: str) -> None:
    """Stamp ``begun_at`` on the chain's running row, on its own short write connection.

    Raises when the canonical store is not ready or the row is not this owner's
    running, never-begun row: an unrecorded begin could later be re-run, so the
    caller must not start the accept.
    """
    from . import core

    # The canonical store's own writer: a leased connection that is not open
    # while the accept runs, so the mark is its own short write.
    with contextlib.closing(core._canonical_connect(repo=repo)) as conn, conn:
        ensure_attempt_table(conn)
        cursor = conn.execute(
            "UPDATE auto_accept_lane_attempts SET begun_at=? "
            "WHERE chain_id=? AND owner=? AND state=? AND begun_at=''",
            (now, int(chain_id), str(owner), STATE_RUNNING),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("begin_mark_not_recorded")


def reclaim_attempt(
    conn: sqlite3.Connection, attempt: Attempt, runner: "AutoAcceptRunner", now: str
) -> bool:
    """Move a never-begun running row from its dead owner to ``runner``; False if lost."""
    ticks = "" if runner.owner_start_ticks in (None, "") else str(runner.owner_start_ticks)
    cursor = conn.execute(
        "UPDATE auto_accept_lane_attempts SET owner=?, owner_pid=?, owner_start_ticks=?, "
        "started_at=? WHERE chain_id=? AND owner=? AND state=? AND begun_at=''",
        (
            runner.owner, int(runner.owner_pid or 0), ticks, now, attempt.chain_id,
            attempt.owner, STATE_RUNNING,
        ),
    )
    return cursor.rowcount == 1


def claim_attempt(
    conn: sqlite3.Connection,
    *,
    chain_id: int,
    task_id: str,
    request_id: str,
    owner: str,
    now: str,
    owner_pid: int = 0,
    owner_start_ticks: Any = None,
) -> bool:
    """Insert the chain's one attempt row; False when any row already exists.

    The owner's pid and process start identity are stored with the row, so a
    runner in another process can tell a live owner from a dead one
    (:func:`owner_liveness`) instead of guessing from the wall clock.
    """
    ensure_attempt_table(conn)
    ticks = "" if owner_start_ticks in (None, "") else str(owner_start_ticks)
    cursor = conn.execute(
        "INSERT OR IGNORE INTO auto_accept_lane_attempts"
        "(chain_id, task_id, request_id, state, owner, owner_pid, owner_start_ticks, started_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            int(chain_id), str(task_id), str(request_id), STATE_RUNNING, str(owner),
            int(owner_pid or 0), ticks, now,
        ),
    )
    return cursor.rowcount == 1


def finish_attempt(
    conn: sqlite3.Connection, *, chain_id: int, outcome: Mapping[str, Any], now: str
) -> None:
    state = str(outcome.get("state") or "")
    if state not in TERMINAL_STATES:
        state = STATE_FAILED
    conn.execute(
        "UPDATE auto_accept_lane_attempts SET state=?, outcome_json=?, finished_at=? "
        "WHERE chain_id=? AND state=?",
        (state, _bounded_json(outcome), now, int(chain_id), STATE_RUNNING),
    )


def _own_start_ticks(pid: int) -> int | None:
    """This process's start identity, or None when the platform probe cannot read it."""
    from . import process_identity

    try:
        return process_identity._pid_start_ticks(pid)
    except Exception:  # noqa: BLE001 -- unknown identity; owner_liveness then never says dead
        return None


def owner_liveness(owner_pid: Any, owner_start_ticks: Any) -> str:
    """``dead`` only when the repo's pid identity probe proves the owner is gone.

    ``process_identity._pid_identity_evidence`` is the one pid-plus-start-time
    probe: MISMATCH means the pid no longer exists or now belongs to another
    process, so the owner is provably dead; MATCH means it still runs. A row
    with no recorded pid or start identity, or a probe that cannot decide, is
    ``unknown`` -- and unknown is never treated as dead.
    """
    from . import process_identity

    try:
        if int(owner_pid or 0) <= 0 or owner_start_ticks in (None, ""):
            return OWNER_UNKNOWN
        verdict = process_identity._pid_identity_evidence(owner_pid, owner_start_ticks).verdict
    except Exception:  # noqa: BLE001 -- an unreadable probe is unknown, never dead
        return OWNER_UNKNOWN
    if verdict is process_identity.PidIdentityVerdict.MISMATCH:
        return OWNER_DEAD
    if verdict is process_identity.PidIdentityVerdict.MATCH:
        return OWNER_ALIVE
    return OWNER_UNKNOWN


def _task_event(
    conn: sqlite3.Connection, task_id: str, event: str, payload: Mapping[str, Any], now: str
) -> None:
    conn.execute(
        "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (str(task_id), event, ACTOR, _bounded_json(payload), now),
    )


def callback_payload(chain_id: int, outcome: Mapping[str, Any]) -> dict[str, Any]:
    """The ``auto_accepted`` callback: identity, commit sha, path count, eligibility facts."""
    commit = _mapping(outcome.get("commit"))
    eligibility_section = _mapping(outcome.get("eligibility"))
    count = outcome.get("promoted_path_count")
    return {
        "schema_id": OUTCOME_SCHEMA_ID,
        "actor": ACTOR,
        # accept_review takes no actor argument, so the lane's identity is
        # recorded here and in its accept receipt instead.
        "accepted_by": ACTOR,
        "chain_id": int(chain_id),
        "task_id": str(outcome.get("task_id") or ""),
        "request_id": str(outcome.get("request_id") or ""),
        "commit_sha": str(commit.get("sha") or ""),
        "commit_state": str(commit.get("state") or ""),
        "promoted_path_count": (
            count if isinstance(count, int) and not isinstance(count, bool) else None
        ),
        "eligibility_facts": dict(_mapping(eligibility_section.get("facts"))),
    }


def enqueue_callback(
    conn: sqlite3.Connection, *, task_id: str, request_id: str, claim_epoch: str, now: str
) -> bool:
    """Wake the manager for an auto-accepted chain, inside the caller's transaction.

    The wake is the ``review_ready`` callback the manager already consumes,
    written by ``task_store._enqueue_terminal_callback_row`` -- the
    in-transaction callback authority ``publish_manager_ready`` writes its own
    wake with -- bound to the chain's claim episode and the card's provider and
    origin thread, exactly as ``publish_manager_ready`` resolves them. The card
    is then done; the ``auto_accepted`` task event carries the commit sha and
    the eligibility facts. ``auto_accepted`` itself is not a routable callback
    class (``task_fsm.TERMINAL_CALLBACK_CLASSES`` is bound to the terminal
    substatus vocabulary).

    When that insert is refused because this episode already holds a delivered
    ``review_ready`` row, the delivered rows are re-armed exactly as
    ``publish_manager_ready`` re-arms them (NF-2026-01220). False means no
    pending wake exists for the manager (no task row or origin thread, an
    unroutable provider, or nothing delivered to re-arm); the ``auto_accepted``
    task event records that verdict.
    """
    from . import task_store

    try:
        row = conn.execute(
            "SELECT card_json, origin_thread_id FROM tasks WHERE task_id=?", (str(task_id),)
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    if row is None:
        return False
    try:
        card = json.loads(str(row[0] or "{}"))
    except ValueError:
        card = {}
    card = card if isinstance(card, dict) else {}
    if task_store._enqueue_terminal_callback_row(
        conn,
        task_id=str(task_id),
        provider=str(card.get("coordinator_provider") or ""),
        origin_thread_id=str(row[1] or card.get("origin_thread_id") or ""),
        transition=CALLBACK_TRANSITION,
        episode_id=str(claim_epoch),
        request_id=str(request_id),
        now=now,
    ):
        return True
    rearmed = conn.execute(
        "UPDATE callback_outbox SET state='pending', batch_id='', lease_id='', "
        "lease_expires_at='', attempts=0, last_error='', updated_at=? "
        "WHERE task_id=? AND episode_id=? AND transition=? AND state='delivered'",
        (now, str(task_id), str(claim_epoch), CALLBACK_TRANSITION),
    ).rowcount
    if not rearmed:
        return False
    conn.execute(
        "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
        "VALUES (?, 'callback_rearmed', 'system', ?, ?)",
        (
            str(task_id),
            json.dumps(
                {
                    "transition": CALLBACK_TRANSITION,
                    "episode_id": str(claim_epoch),
                    "rows": rearmed,
                },
                sort_keys=True,
            ),
            now,
        ),
    )
    return True


def _attempt_table_present(conn: sqlite3.Connection) -> bool:
    """Whether the lane's attempt table exists; read without creating it."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='auto_accept_lane_attempts'"
    ).fetchone()
    return row is not None


def attempted_chain_ids(conn: sqlite3.Connection) -> set[int]:
    """Chain ids holding an attempt row, read WITHOUT creating the lane's table.

    The orchestrator settles every such chain whatever the lane's switch says,
    while a disabled lane with no rows never creates or touches the table.
    """
    if not _attempt_table_present(conn):
        return set()
    return {
        int(row[0])
        for row in conn.execute("SELECT chain_id FROM auto_accept_lane_attempts").fetchall()
    }


def _age_seconds(started_at: str, now: str) -> float | None:
    """Seconds between two ISO timestamps; None when either is unreadable."""
    try:
        start = datetime.fromisoformat(str(started_at))
        return (datetime.fromisoformat(str(now)) - start).total_seconds()
    except (TypeError, ValueError):
        return None


def _foreign_owner_may_run(attempt: Attempt, now: str) -> bool:
    """True while another process's running attempt may still be accepting.

    A live owner keeps its row; a provably dead one does not. An unknown
    liveness defers only while the claim is younger than
    :data:`ATTEMPT_STALE_SECONDS`, so it can never hold a chain forever; an
    unreadable claim time has no provable age and is treated as past the cap.
    """
    liveness = owner_liveness(attempt.owner_pid, attempt.owner_start_ticks)
    if liveness == OWNER_ALIVE:
        return True
    if liveness == OWNER_DEAD:
        return False
    age = _age_seconds(attempt.started_at, now)
    return age is not None and age <= ATTEMPT_STALE_SECONDS


def attempt_may_run(conn: sqlite3.Connection, chain_id: int, now: str) -> bool:
    """Is this chain's accept attempt still running under a live owner? Read-only.

    One primary-key row (``chain_id`` is the table's key), never the whole table.
    """
    if not _attempt_table_present(conn):
        return False
    attempt = read_attempt(conn, chain_id)
    return (
        attempt is not None
        and attempt.state == STATE_RUNNING
        and _foreign_owner_may_run(attempt, now)
    )


def settle(
    conn: sqlite3.Connection,
    runner: AutoAcceptRunner,
    *,
    chain_id: int,
    task_id: str,
    request_id: str,
    enabled: bool,
    now: str,
    claim_epoch: str = "",
) -> Decision:
    """Decide one completed chain's projection, inside the caller's transaction.

    * no row, lane disabled -> ``manager_ready`` exactly as before the lane;
    * no row, lane enabled -> claim it and ``submit`` (the caller starts the
      runner AFTER its commit, never with SQLite open);
    * running and still running here -> ``defer``: no callback yet; a row this
      runner reserved at its claim but has not started yet also defers;
    * running, owned by another runner whose process is alive -> ``defer``
      with the row left running; likewise while its liveness is unknown and
      the claim is younger than :data:`ATTEMPT_STALE_SECONDS`;
    * running, owner provably dead and the accept never began (``begun_at``
      empty), lane enabled -> the row is claimed again for this runner and
      answered ``submit`` like a new claim;
    * running, owner provably dead with a begun accept, unknown past that cap,
      or this runner no longer tracks its own row -> interrupted, which is a
      failure, so ``manager_ready``; an attempt that began is never re-run;
    * accepted -> write the one ``auto_accepted`` task event and enqueue the one
      ``review_ready`` manager wake (:func:`enqueue_callback`); the caller
      projects the chain in the same transaction, so both are written once;
    * refused/failed/accepted_uncommitted -> write one ``auto_accept_declined``
      event carrying the reasons, then ``manager_ready``.

    ``enabled`` gates only claiming a NEW attempt: an existing row is settled
    whatever it says, so an attempt started before the lane was switched off
    is finished before any manager callback.
    """
    ensure_attempt_table(conn)
    attempt = read_attempt(conn, chain_id)
    if attempt is None:
        if not enabled:
            return Decision(ACTION_MANAGER_READY)
        claimed = claim_attempt(
            conn, chain_id=chain_id, task_id=task_id, request_id=request_id,
            owner=runner.owner, now=now,
            owner_pid=runner.owner_pid, owner_start_ticks=runner.owner_start_ticks,
        )
        if not claimed:
            return Decision(ACTION_DEFER)
        # Tracked from the claim on, inside this transaction: a settle between
        # the caller's commit and its submit defers instead of declaring the
        # row interrupted while the accept is about to start.
        runner.reserve(chain_id)
        return Decision(ACTION_SUBMIT)
    persisted = False
    if attempt.state == STATE_RUNNING:
        outcome: dict[str, Any] | None
        if attempt.owner == runner.owner and runner.tracking(chain_id):
            outcome = runner.result(chain_id)
            if outcome is None:
                return Decision(ACTION_DEFER)
            persisted = True
        elif attempt.owner != runner.owner and _foreign_owner_may_run(attempt, now):
            # Another process owns this attempt and may still be accepting.
            return Decision(ACTION_DEFER)
        elif (
            enabled
            and attempt.owner != runner.owner
            and not attempt.begun_at
            and owner_liveness(attempt.owner_pid, attempt.owner_start_ticks) == OWNER_DEAD
        ):
            # Queued by a runner that died before its accept began: nothing ran,
            # so this runner takes the row over and submits it, once.
            if not reclaim_attempt(conn, attempt, runner, now):
                return Decision(ACTION_DEFER)
            runner.reserve(chain_id)
            return Decision(ACTION_SUBMIT)
        else:
            outcome = interrupted_outcome(task_id, request_id)
        finish_attempt(conn, chain_id=chain_id, outcome=outcome, now=now)
        attempt = attempt._replace(
            state=str(outcome.get("state") or STATE_FAILED)
            if str(outcome.get("state") or "") in TERMINAL_STATES
            else STATE_FAILED,
            outcome=dict(outcome),
        )
    if attempt.state == STATE_ACCEPTED:
        payload = callback_payload(chain_id, attempt.outcome)
        payload["claim_epoch"] = str(claim_epoch)
        payload["callback_enqueued"] = enqueue_callback(
            conn, task_id=task_id, request_id=request_id, claim_epoch=claim_epoch, now=now
        )
        _task_event(conn, task_id, EVENT_AUTO_ACCEPTED, payload, now)
        return Decision(ACTION_AUTO_ACCEPTED, attempt.outcome, persisted)
    if not attempt.declined_recorded:
        _task_event(
            conn,
            task_id,
            EVENT_DECLINED,
            {
                "actor": ACTOR,
                "chain_id": int(chain_id),
                "request_id": str(request_id),
                "claim_epoch": str(claim_epoch),
                "state": attempt.state,
                "reasons": list(attempt.outcome.get("reasons") or [])[:MAX_REASONS],
            },
            now,
        )
        conn.execute(
            "UPDATE auto_accept_lane_attempts SET declined_recorded=1 WHERE chain_id=?",
            (int(chain_id),),
        )
    return Decision(ACTION_MANAGER_READY, attempt.outcome, persisted)
