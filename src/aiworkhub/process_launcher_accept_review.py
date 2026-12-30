"""Acceptance of one ``review_ready`` request, extracted from ``ProcessManager``.

``ProcessManager.accept_review`` is a thin delegation to :func:`accept_review`
below.  The move is byte-for-byte: the body is the one that lived in
``process_launcher`` and ``self`` is still the :class:`ProcessManager`
instance, so every ``self.`` collaborator resolves exactly as before.  Module
level collaborators are re-bound from the ``process_launcher`` module object on
entry rather than imported here, because 27 test files monkeypatch that module
and a name captured at import time would leave those patches pointing at code
this function no longer calls -- silently, with the tests still green.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from . import __version__
from . import accept_failure_cause
from . import hidden_unicode_gate
from . import manager_skill_tools
from . import promotion_conflict_return as _promotion_conflict_return
from . import quality_evidence
from . import reviewer_hub_inspection
# NF-2026-01056: the candidate-binding helpers are bound to their owner module
# directly, so a caller that substitutes ``quality_evidence`` (the gate under
# test) never loses the binding inputs the real gate is handed.
from .quality_evidence import (
    REVIEWER_BLIND_CONSTANT_ACROSS_CANDIDATES,
    REVIEWER_BLIND_UNBOUND_TO_CANDIDATE,
    REVIEWER_LENS_STATE_COULD_NOT_INSPECT,
    blind_lens_missing_paths as _blind_lens_missing_paths,
    dismissed_finding_receipts as _dismissed_finding_receipts,
    receipt_candidate_key as _receipt_candidate_key,
    store_other_candidate_report_digests as _store_other_candidate_report_digests,
)
from .platform_io import atomic_replace, lock_fd, process_is_alive, unlock_fd
from .process_identity import (
    PidIdentityVerdict,
    _pid_identity_evidence,
    _pid_start_ticks,
)

if TYPE_CHECKING:  # names used only in annotations, which are never evaluated
    from collections.abc import Iterator

    from .worker_workspace import WorkerWorkspace as _WorkerWorkspaceT

__all__ = [
    "ACCEPT_BLOCKER_KINDS",
    "ACCEPT_IN_FLIGHT_EVENT_SCHEMA_ID",
    "ACCEPT_IN_FLIGHT_SCHEMA_ID",
    "ACCEPT_PREVIEW_SCHEMA_ID",
    "LEARNING_CLEAN_ACCEPT_KEY",
    "LEARNING_DEFAULT_CLEAN_ACCEPT_PROVENANCE",
    "MANAGER_CORRECTION_SCHEMA_ID",
    "SUPPLEMENTAL_REVIEW_SCHEMA_ID",
    "VALIDATION_ROW_ID_PREFIX",
    "VALIDATION_ROW_NOT_FAILED_ERROR",
    "ManagerCorrectionError",
    "accept_in_flight",
    "accept_preview",
    "accept_review",
    "accept_reviewer_rows",
    "bound_reviewer_request_ids",
    "bound_reviewer_rows",
    "bound_reviewer_task_ids",
    "corrected_candidate_texts",
    "create_supplemental_inspection_rounds",
    "derive_effective_risk_profile",
    "dispose_review_finding",
    "effective_requested_risk_tier",
    "failed_validation_rows",
    "fold_accept_blockers",
    "manager_correction_refusal_error",
    "preview_manager_correction",
    "replay_overlay_unreachable",
    "replay_source_lens_packets",
    "retained_sealed_packet",
    "review_finding_dispositions",
    "reviewer_evidence",
    "sealed_review_packet",
    "select_accept_reviewer_set",
    "server_derived_risk_tier",
    "supplemental_rounds_completed",
    "validate_manager_correction",
    "validation_failed_source_evidence",
]

_REVIEWER_USABLE_STATES = ("review_ready", "accepted")
# Janitor rows a late finalize can append after a reviewer request already
# succeeded; they never void that success (NF-2026-01680).
_LATE_FINALIZE_STATES = ("finalize_abandoned", "finalize_failed")
# Reported for a request none of whose ledger rows carries a ``state``: the
# latest-by-request projection REPLACES the row per request, so a stateless
# trailing row (progress/audit/bookkeeping) would otherwise read as ``""``
# (NF-2026-01177). Unknown, never success and never "missing".
REVIEWER_STATE_UNKNOWN = "state_unknown"
REVIEWER_NO_STATEFUL_ROW_CAUSE = "no_stateful_ledger_row"


def _reviewer_row_needs_walk_back(event: Mapping[str, Any]) -> bool:
    """True when this newest row cannot decide a reviewer request by itself.

    A late finalize row (NF-2026-01680) or a row carrying no ``state`` at all
    (NF-2026-01177) never voids an earlier decision; the request's ledger is
    walked back to its last stateful, non-late row instead.
    """
    state = str(event.get("state") or "")
    return not state or state in _LATE_FINALIZE_STATES


def _reviewer_decided_event(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Return a reviewer request's deciding row.

    Walk back from the newest event skipping late finalize rows and stateless
    rows; the first other row decides when it is a ``review_ready``/
    ``accepted`` success. Otherwise (a cancel/failure voided the success, or
    the request only ever failed) the newest STATEFUL (unusable) row is
    returned; a request with no stateful row at all returns its newest row,
    whose missing state the caller reports as ``state_unknown``.
    """
    latest = events[-1]
    newest_stateful = next(
        (event for event in reversed(events) if str(event.get("state") or "")),
        latest,
    )
    for event in reversed(events):
        if _reviewer_row_needs_walk_back(event):
            continue
        state = str(event.get("state") or "")
        return event if state in _REVIEWER_USABLE_STATES else newest_stateful
    return newest_stateful

ACCEPT_PREVIEW_SCHEMA_ID = "aiworkhub.accept_preview.v1"

# Every blocker the fold can name, so a caller can branch on a closed set
# instead of matching prose. The measured frequencies are over the 159 accept
# attempts audited on 2026-09-08, of which 49 (31%) failed on one of these.
ACCEPT_BLOCKER_KINDS = (
    "terminal_substatus_not_review_ready",   # 8 of 159
    "context_write_intents_pending",
    "required_reviewer_missing",             # 19 of 159
    "quality_reviewer_not_review_ready",     # 17 of 159
    "refinement_required",
    "explicit_human_approval_missing",       # 5 of 159
    "destructive_diff_requires_manager_confirmation",
    "reviewer_state_unknown",  # ledger unreadable: neither running nor missing
    # A reviewer that finished and reported it could not READ its packet. Named
    # here because the accept fold refuses with it and the preview now predicts
    # it (NF-2026-01158) -- a caller branching on this closed set has to be able
    # to see it without matching prose.
    "reviewer_could_not_inspect",
    # An accept of this exact request is running right now, in this or another
    # server process: wait for it, never start a second one (NF-2026-01626).
    "accept_in_progress",
    # Its in-flight marker exists but cannot be read, so whether it still runs
    # is unknown -- and unknown is never "not running".
    "accept_in_flight_marker_unreadable",
    # A changed src/aiworkhub module is over the descending line ratchet read
    # from tests/test_module_size_ratchet.py, or could not be measured.
    "module_size_ratchet_exceeded",
    "module_size_ratchet_unreadable",
    # The optional .aiworkhub/config/accept_gate.json policy demands a completed
    # green detached recipe run bound to this exact candidate (NF-2026-01835).
    "gate_policy_invalid",
    "gate_receipt_missing",
    "gate_receipt_pending",
    "gate_receipt_stale",
    "gate_receipt_red",
    # A finalization neighbour run recorded red, named by its failed tests
    # (NF-2026-02436); accept refuses it with the same ``neighbour_tests_failed:``.
    "neighbour_tests_failed",
    # A selected reviewer whose sealed receipt names another lens, or another
    # packet than its binding: not evidence for its lens (NF-2026-01055).
    "quality_reviewer_lens_mismatch",
    "quality_reviewer_candidate_unbound",
    # The optional manager_correction the preview was handed is one accept_review
    # would refuse; ``error`` is accept's exact string (NF-2026-01106).
    "manager_correction_invalid",
)


def _blocker(kind: str, detail: str = "", **extra: Any) -> dict[str, Any]:
    """One named blocker, with the exact error string ``accept_review`` returns."""
    return {
        "kind": str(kind),
        "detail": str(detail)[:300],
        "error": (f"{kind}:{detail}"[:400] if detail else str(kind)),
        **extra,
    }


def accept_gate_blockers(
    repo: Any, *, task_id: str, request_id: str, card: Any
) -> list[dict[str, Any]]:
    """The accept-gate blocker for this exact candidate, or nothing.

    One definition for preview and accept, so both report the same kind. A
    repository without ``.aiworkhub/config/accept_gate.json`` has no gate.
    """
    from . import accept_gate

    gate = accept_gate.gate_blocker(
        repo,
        task_id=task_id,
        request_id=request_id,
        candidate_sha256=_target_candidate_sha256(card),
    )
    if gate is None:
        return []
    kind = str(gate["kind"])
    error = str(gate["error"])
    detail = error[len(kind) + 1 :] if error.startswith(f"{kind}:") else ""
    return [_blocker(kind, detail)]


def module_size_ratchet_blockers(
    repo: Any,
    workspace_path: Any,
    changed: Sequence[str],
    corrected_texts: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Refuse a candidate that grows a ``src/aiworkhub`` module past the ratchet.

    Lines are counted as ``tests/test_module_size_ratchet.py`` counts them and
    the ceiling is read from that test (never copied). A repository without the
    test has no ceiling, so nothing is refused. A manager correction is judged
    on its corrected bytes.
    """
    from .card_contract_advice import _effective_module_limit, _ratchet_ceiling

    paths = [
        path
        for path in dict.fromkeys(str(value) for value in changed)
        if path.startswith("src/aiworkhub/")
        and path.endswith(".py")
        and posixpath.normpath(path) == path
    ]
    if not paths:
        return []
    ceiling = _ratchet_ceiling(Path(repo))
    if ceiling[0] is None:
        return []
    blockers: list[dict[str, Any]] = []
    for path in paths:
        if corrected_texts and path in corrected_texts:
            text = corrected_texts[path]
        else:
            target = Path(workspace_path) / path
            if not target.is_file():
                continue
            try:
                text = target.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                blockers.append(_blocker("module_size_ratchet_unreadable", path))
                continue
        # The module's own lower limit where it has one, else the global
        # ceiling: the same answer card_contract_advice gives.
        limit, _reason, _own_test = _effective_module_limit(Path(repo), path, ceiling)
        lines = len(text.splitlines())
        if limit is not None and lines > limit:
            blockers.append(
                _blocker("module_size_ratchet_exceeded", f"{path}:{lines}>{limit}")
            )
    return blockers


def _codex_route_is_live(core: Any, identity: Mapping[str, Any]) -> bool:
    """A Codex identity backed by a live route: a UUID thread on a target that
    is not route-pending and does accept callbacks."""
    return (
        bool(core._UUID_RE.fullmatch(str(identity.get("thread_id") or "")))
        and str(identity.get("callback_supported") or "").strip().lower() != "false"
        and str(identity.get("route_state") or "available") in ("available", "ready")
    )


def _accept_manager_identity(core: Any) -> dict[str, Any]:
    """Resolve the accepting manager's identity once, best-effort.

    The identity is the one the manager MCP surface stamps on every reply
    (``core.stamped_manager_identity``): same-uid local runtime state
    (provider, session, window), never a credential, and never allowed to
    fail an accept. A Codex identity counts only when its route is live --
    a stale Codex route file is not the manager and is never a fallback for
    another provider (RM-2026-00082); unverified is recorded as unverified.
    """
    try:
        identity = core.stamped_manager_identity()
        if str(identity.get("provider") or "") == "codex" and not _codex_route_is_live(core, identity):
            return {}
        return identity or {}
    except Exception:  # noqa: BLE001 -- describing the caller never fails an accept
        return {}


def bound_reviewer_rows(
    repo: Any,
    parent_task_id: str,
    parent_request_id: str,
    *,
    with_sealed_binding: bool = False,
    with_sealed_packet: bool = False,
) -> list[dict[str, Any]]:
    """One scan over the quality-review children bound to this exact request.

    Returns, per bound reviewer task, the fields every caller here needs: the
    task id, the lens the packet was sealed for, the reviewer's own terminal
    substatus, and the verified receipt if it produced one. One read serves the
    default-reviewer resolution, the cheap blocker fold and the preview, so a
    manager decision costs the store one query rather than one per reviewer.

    The binding read -- ``terminal_review.evidence.quality_review`` with the
    root ``quality_review`` block as the older fallback -- is the SAME one
    ``task_engine.disposition_reviewer_children`` scans to dispose these cards
    at accept and reject. Measured on the live store, 2,219 of 2,219 reviewer
    cards carry it under terminal evidence and none under the root key.

    Read-only and total: any store failure returns an empty list, which can
    only make the caller ask for MORE evidence (a missing required lens blocks
    acceptance), never less.
    """
    from . import task_store

    try:
        _readiness, db_path = task_store._require_ready(repo)
        conn = task_store._connect(db_path, readonly=True)
    except Exception:  # noqa: BLE001 -- enumeration failure never accepts anything
        return []
    import json as _json

    # Streamed: one reviewer card's text and dict alive at a time, never every
    # card. A card whose raw text lacks the request-id literal cannot bind to
    # it, so SQL drops it -- only when the literal is made of characters
    # json.dumps never escapes; any other id scans every reviewer card.
    literal = str(parent_request_id)
    sql = "SELECT task_id, card_json FROM tasks WHERE topic='quality_review'"
    params: tuple[str, ...] = ()
    if literal and all(ch.isascii() and (ch.isalnum() or ch in "_.:-") for ch in literal):
        sql += " AND instr(card_json, ?) > 0"
        params = (literal,)
    bound: list[dict[str, Any]] = []
    try:
        try:
            cursor = conn.execute(sql, params)
        except Exception:  # noqa: BLE001
            return []
        while True:
            try:
                row = cursor.fetchone()
            except Exception:  # noqa: BLE001 -- a failed read enumerates nothing
                return []
            if row is None:
                break
            try:
                card = _json.loads(row["card_json"] or "{}")
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(card, dict):
                continue
            terminal = card.get("terminal_review")
            terminal = terminal if isinstance(terminal, dict) else {}
            terminal_evidence = terminal.get("evidence")
            terminal_evidence = terminal_evidence if isinstance(terminal_evidence, dict) else {}
            terminal_binding = terminal_evidence.get("quality_review")
            root_binding = card.get("quality_review")
            if not isinstance(terminal_binding, dict):
                terminal_binding = {}
            if not isinstance(root_binding, dict):
                root_binding = {}
            if terminal_binding and root_binding and terminal_binding != root_binding:
                # Two durable statements that disagree are not a binding.
                continue
            binding = terminal_binding or root_binding
            if (
                str(binding.get("target_task_id") or "") != str(parent_task_id)
                or str(binding.get("target_request_id") or "") != str(parent_request_id)
            ):
                continue
            task_id = str(row["task_id"] or "")
            if not task_id:
                continue
            receipt = terminal_evidence.get("quality_review_receipt")
            bound_row: dict[str, Any] = {
                "task_id": task_id,
                "lens": str(binding.get("lens") or ""),
                "packet_sha256": str(binding.get("packet_sha256") or ""),
                "terminal_substatus": str(terminal.get("substatus") or ""),
                "receipt": receipt if isinstance(receipt, dict) else None,
            }
            if with_sealed_binding:
                # NF-2026-02293: opt-in, so only a predecessor carry pays for
                # the packet read; every other caller's rows are unchanged.
                bound_row["sealed_binding"] = retained_sealed_binding(
                    binding, terminal_evidence.get("workspace"), receipt
                )
            if with_sealed_packet:
                # NF-2026-01054: opt-in, read only by the replay-source lookup.
                bound_row["sealed_packet"] = retained_sealed_packet(
                    binding, terminal_evidence.get("workspace"), receipt
                )
            bound.append(bound_row)
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return sorted(bound, key=lambda entry: entry["task_id"])


def bound_reviewer_task_ids(
    repo: Any, parent_task_id: str, parent_request_id: str
) -> list[str]:
    """The task ids from :func:`bound_reviewer_rows`, for callers that need only those.

    The server has always known which reviewers belong to a request; only the
    accept surface asked the manager to name them, in 135 of 159 measured
    calls, by copying 32-hex ids out of earlier launch results.
    """
    return [
        row["task_id"]
        for row in bound_reviewer_rows(repo, parent_task_id, parent_request_id)
    ]


def bound_reviewer_request_ids(
    self, parent_task_id: str, parent_request_id: str
) -> list[str]:
    """Return the usable reviewer REQUEST ids bound to this parent request.

    One reviewer task can be relaunched, so a task can own several requests.
    Only ``review_ready``/``accepted`` requests are usable evidence, and where
    a task has more than one the most recently finished wins -- the same
    "latest terminal attempt" rule the accept path applies when the manager
    names an id by hand.
    """
    return [
        row["request_id"]
        for row in reviewer_evidence(self, parent_task_id, parent_request_id)
        if row["usable"]
    ]


def reviewer_evidence(
    self,
    parent_task_id: str,
    parent_request_id: str,
    *,
    with_sealed_binding: bool = False,
    bound_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Resolve, per bound reviewer task, its current attempt and what it proved.

    One reviewer task can be relaunched, so a task can own several requests.
    The latest USABLE (``review_ready``/``accepted``) attempt wins, because that
    is the one carrying evidence; a task with no usable attempt still reports
    its latest attempt so the caller can say "running" instead of "missing" --
    two conditions the accept surface has always conflated and which need
    different answers from a manager.

    ``running`` is liveness, never a state string: it comes only from the
    launcher's per-event rule (``_live_lens_reviewers``) over attempts sealed
    to this exact parent.  A live reviewer whose card carries no binding yet is
    listed from its topic ``quality_review`` ledger event alone (NF-2026-01058).

    Total by construction: any failure of the ledger read or of the liveness
    rule leaves every reviewer with an empty request id, ``usable`` False and
    ``state_unknown`` True, with the exception class name (never its text) in
    ``state_unknown_cause`` -- never a ``running`` False dressed up as
    knowledge -- which blocks acceptance (NF-2026-01164).
    """
    rows = bound_reviewer_rows(
        self.repo, parent_task_id, parent_request_id,
        with_sealed_binding=with_sealed_binding,
    ) if bound_rows is None else list(bound_rows)
    # NF-2026-03354: a request's events are read once for this whole call (the
    # walk-back and the overlay probe share them). Only a successful read is
    # remembered: a failed one raises again, never stands as an empty list.
    events_by_request: dict[str, list[dict[str, Any]]] = {}

    def _events_of(request_id: str) -> list[dict[str, Any]]:
        if request_id not in events_by_request:
            events_by_request[request_id] = self._request_events(request_id)
        return events_by_request[request_id]

    live_lens_reviewers = getattr(self, "_live_lens_reviewers", None)
    try:
        latest = self._latest_by_request()
        live = (
            live_lens_reviewers(latest, parent_task_id, parent_request_id)
            if live_lens_reviewers is not None
            else []
        )
    except Exception as exc:  # noqa: BLE001 -- unknown is neither running nor missing
        # The class name only: exception text can carry host paths.
        unknown = {
            "request_id": "", "state": "", "usable": False, "attempt_count": 0,
            "running": False, "running_request_id": "", "state_unknown": True,
            "state_unknown_cause": type(exc).__name__[:80],
        }
        return [{**row, **unknown} for row in rows] or [{
            "task_id": "", "lens": "", "packet_sha256": "",
            "terminal_substatus": "", "receipt": None, **unknown,
        }]
    live_by_task: dict[str, tuple[str, Mapping[str, Any]]] = {}
    for live_request_id, live_event in live:
        live_by_task.setdefault(
            str(live_event.get("task_id") or ""), (live_request_id, live_event)
        )
    bound_task_ids = {row["task_id"] for row in rows}
    for live_task_id, (_live_request_id, live_event) in live_by_task.items():
        if live_task_id and live_task_id not in bound_task_ids:
            # A running reviewer's binding exists only in its ledger event.
            attempt = live_event.get("quality_review_attempt") or {}
            rows.append({
                "task_id": live_task_id, "lens": str(attempt.get("lens") or ""),
                "packet_sha256": "", "terminal_substatus": "", "receipt": None,
            })
    # Every reviewer this call reports -- bound or live-only -- has its ledger
    # walked when its newest row cannot decide, so ``state_unknown`` is only
    # ever said after the request's rows were actually read (NF-2026-01177).
    reported_task_ids = {row["task_id"] for row in rows}
    attempts: dict[str, list[dict[str, Any]]] = {}
    for request_id, event in latest.items():
        if not isinstance(event, dict):
            continue
        reviewer_task_id = str(event.get("task_id") or "")
        if not reviewer_task_id:
            continue
        decided = event
        unknown_cause = ""
        if _reviewer_row_needs_walk_back(event) and reviewer_task_id in reported_task_ids:
            # NF-2026-01680: a late finalize row never voids an earlier success;
            # NF-2026-01177: neither does a trailing row that carries no state.
            try:
                events = _events_of(str(request_id)) or [event]
                decided = _reviewer_decided_event(events)
            except Exception as exc:  # noqa: BLE001 -- unreadable ledger keeps the failed state (fail closed)
                decided = event
                unknown_cause = f"ledger_unreadable:{type(exc).__name__}"[:80]
        decided_state = str(decided.get("state") or "")
        if not decided_state:
            # No row of this request carries a state: unknown, never "".
            decided_state = REVIEWER_STATE_UNKNOWN
            unknown_cause = unknown_cause or REVIEWER_NO_STATEFUL_ROW_CAUSE
        attempts.setdefault(reviewer_task_id, []).append(
            {
                "request_id": str(request_id),
                "state": decided_state,
                "finished_at": str(decided.get("finished_at") or ""),
                "state_unknown_cause": (
                    unknown_cause if decided_state == REVIEWER_STATE_UNKNOWN else ""
                ),
            }
        )
    resolved: list[dict[str, Any]] = []
    for row in rows:
        candidates = attempts.get(row["task_id"], [])
        usable = [
            attempt
            for attempt in candidates
            if attempt["state"] in _REVIEWER_USABLE_STATES
        ]
        chosen = max(
            usable or candidates,
            key=lambda attempt: (attempt["finished_at"], attempt["request_id"]),
            default=None,
        )
        # NF-2026-01172: the row's report is the card's sealed receipt. When
        # that receipt names the reviewer request that sealed it, THAT attempt
        # supplies the row's request id, state and hub measurement -- a later
        # attempt of the same reviewer task never lends its state to an
        # earlier report it did not seal.
        receipt = row.get("receipt")
        sealer = receipt.get("reviewer") if isinstance(receipt, Mapping) else None
        sealed_request_id = (
            str(sealer.get("request_id") or "") if isinstance(sealer, Mapping) else ""
        )
        sealed_attempt = next(
            (
                attempt
                for attempt in candidates
                if sealed_request_id and attempt["request_id"] == sealed_request_id
            ),
            None,
        )
        if sealed_attempt is not None:
            chosen = sealed_attempt
            usable = (
                [sealed_attempt]
                if sealed_attempt["state"] in _REVIEWER_USABLE_STATES
                else []
            )
        running = live_by_task.get(row["task_id"])
        chosen_request_id = str((chosen or {}).get("request_id") or "")
        resolved.append(
            {
                **row,
                "request_id": chosen_request_id,
                "state": str((chosen or {}).get("state") or ""),
                "usable": bool(usable) and chosen is not None,
                "attempt_count": len(candidates),
                "running": running is not None,
                "running_request_id": running[0] if running else "",
                # NF-2026-01177: an attempt none of whose rows carries a state
                # is unknown (fail closed), with its cause -- never "".
                "state_unknown": bool(
                    chosen is not None
                    and chosen.get("state") == REVIEWER_STATE_UNKNOWN
                ),
                "state_unknown_cause": (
                    str(chosen.get("state_unknown_cause") or "")
                    if chosen is not None
                    and chosen.get("state") == REVIEWER_STATE_UNKNOWN
                    else ""
                ),
                # NF-2026-02308: present only when the reviewer's OWN
                # authenticated MCP audit ledger proves it never read the
                # candidate; never derived from its report.
                **(
                    {"overlay_unreachable": True}
                    if chosen is not None
                    and reviewer_hub_inspection.overlay_unreachable(
                        lambda rid=chosen_request_id: _events_of(rid),
                        chosen_request_id,
                    )
                    else {}
                ),
            }
        )
    return sorted(resolved, key=lambda entry: (entry["lens"], entry["task_id"]))


def retained_sealed_packet(
    binding: Any, workspace: Any, receipt: Any
) -> dict[str, Any] | None:
    """The packet one STORED reviewer receipt is sealed to, or ``None``.

    Recovered exactly as the accept loop recovers it
    (:func:`sealed_review_packet`: inside the reviewer's own home, hashing to
    its own digest, that digest the receipt's), from the binding and workspace
    the supervisor wrote on the reviewer's card. A collected home, a missing
    path or any disagreement is ``None``.
    """
    from types import SimpleNamespace

    home = workspace.get("home") if isinstance(workspace, Mapping) else None
    if (
        not isinstance(binding, Mapping)
        or not isinstance(receipt, Mapping)
        or not isinstance(home, str)
        or not home
    ):
        return None
    return sealed_review_packet(
        {"quality_review": binding}, SimpleNamespace(home=home), receipt
    )


def retained_sealed_binding(
    binding: Any, workspace: Any, receipt: Any
) -> dict[str, Any]:
    """The sealed target of one STORED reviewer receipt, or ``{}``.

    NF-2026-02293: the packet is :func:`retained_sealed_packet`; no packet,
    or any disagreement with the receipt, is ``{}``, which carries nothing.
    """
    from . import review_orchestrator

    packet = retained_sealed_packet(binding, workspace, receipt)
    if packet is None:
        return {}
    return review_orchestrator.sealed_reviewer_binding(receipt, packet)


def carried_reviewer_evidence(
    self,
    card: Any,
    task_id: str,
    request_id: str,
    bound_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """The identical-bytes predecessor's usable, receipted reviewer rows.

    NF-2026-02293: a validation-only replay or rework of the SAME task whose
    candidate bytes and contract are identical to its authenticated predecessor
    keeps that predecessor's reviewers. Each row is admitted on its OWN sealed
    receipt binding by :func:`review_orchestrator.identical_bytes_predecessor`
    (the one definition): the receipt must be sealed to the predecessor
    request, its claim epoch and the identical candidate digest. Only usable
    rows carrying such a receipt are carried; every other predecessor row is
    no evidence and is dropped, so a lens it would have covered stays
    ``required_reviewer_missing`` exactly as before. The accept loop still
    re-verifies each carried receipt like any other.
    """
    from . import review_orchestrator

    link_request_id = review_orchestrator.predecessor_link_request_id(card)
    if not link_request_id or link_request_id == request_id:
        return []
    carried_rows: list[dict[str, Any]] = []
    # NF-2026-03354: rows the caller already read for this predecessor stand in
    # for the scan, without the sealed packet only the replay lookup reads.
    for row in reviewer_evidence(
        self,
        task_id,
        link_request_id,
        with_sealed_binding=True,
        bound_rows=(
            None
            if bound_rows is None
            else [
                {key: value for key, value in bound.items() if key != "sealed_packet"}
                for bound in bound_rows
            ]
        ),
    ):
        if not (
            row.get("usable") is True
            and str(row.get("request_id") or "")
            and str(row.get("lens") or "")
            and isinstance(row.get("receipt"), Mapping)
        ):
            continue
        carried = review_orchestrator.identical_bytes_predecessor(
            card, request_id, row.get("sealed_binding")
        )
        if carried.get("request_id") != link_request_id:
            continue
        carried_rows.append({**row, "carried_from_request_id": link_request_id})
    return carried_rows


def replay_source_lens_packets(
    self,
    card: Any,
    task_id: str,
    request_id: str,
    bound_rows: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Per lens, the replayed SOURCE request's sealed packet, or nothing.

    NF-2026-01054: a request created by a validation-only replay has no review
    packet of its own. A lens packet is taken from the source request ONLY when

    * the source is the predecessor the task store links, and
      :func:`review_orchestrator.identical_bytes_predecessor` admits one of
      its reviewer receipts (same task, contract, claim epoch and candidate
      digest -- the one carry rule), and
    * :func:`quality_reviewer.resolve_replay_lens_packet` verifies the
      packet's own digest, its lens scope and that its candidate
      ``{path: sha256}`` equals this request's ``changed_path_hashes``.

    Anything else -- another candidate, an unreadable packet, a collected
    home, a store failure -- is no packet for that lens (fail closed). The
    first admitted packet per lens wins, in the store's task-id order.
    """
    from . import quality_reviewer, review_orchestrator

    try:
        link_request_id = review_orchestrator.predecessor_link_request_id(card)
        if not link_request_id or link_request_id == request_id:
            return {}
        terminal = card.get("terminal_review") if isinstance(card, Mapping) else None
        evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
        current_hashes = (
            evidence.get("changed_path_hashes") if isinstance(evidence, Mapping) else None
        )
        if not isinstance(current_hashes, Mapping) or not current_hashes:
            return {}
        packets: dict[str, dict[str, Any]] = {}
        for row in (
            bound_rows
            if bound_rows is not None
            else bound_reviewer_rows(
                self.repo, task_id, link_request_id, with_sealed_packet=True
            )
        ):
            lens = str(row.get("lens") or "")
            packet = row.get("sealed_packet")
            if not lens or lens in packets or not isinstance(packet, Mapping):
                continue
            binding = review_orchestrator.sealed_reviewer_binding(
                row.get("receipt"), packet
            )
            admitted = review_orchestrator.identical_bytes_predecessor(
                card, request_id, binding
            )
            if admitted.get("request_id") != link_request_id:
                continue
            resolved, _reason = quality_reviewer.resolve_replay_lens_packet(
                lens=lens,
                source_packet=packet,
                candidate_path_hashes=current_hashes,
            )
            if resolved is not None:
                packets[lens] = resolved
        return packets
    except Exception:  # noqa: BLE001 -- unknown evidence is no packet
        return {}


def replay_overlay_unreachable(
    events: Any,
    reviewer_request_id: str,
    replay_packets: Mapping[str, Mapping[str, Any]] | None,
) -> bool:
    """:func:`reviewer_hub_inspection.overlay_unreachable`, replay-aware.

    NF-2026-01054. The hub's answer stands unless ALL of these hold, in which
    case the same hub measurement is re-taken against the replayed source's
    changed paths instead of the (absent) own packet:

    * the hub measured this reviewer blind;
    * the reviewer's own packet yields no changed paths (the replay case --
      a reviewer that HAS its own packet keeps the hub's answer);
    * ``replay_packets`` holds an admitted source packet for the lens its
      sealed receipt names (:func:`replay_source_lens_packets`); and
    * its ledger verifies and does not show the candidate overlay refused.

    The re-measurement is the hub's own: ``_changed_path_reads_measured`` over
    the source packet's changed paths, then
    :func:`quality_evidence.empty_findings_report_unbound`. Nothing a report
    says can make it sighted, and every failure keeps the reviewer blind.
    """
    hub = reviewer_hub_inspection
    try:
        materialized = hub._event_list(events() if callable(events) else events)
    except Exception:  # noqa: BLE001 -- a row already measured blind stays blind
        return True
    measured = hub.overlay_unreachable(materialized, reviewer_request_id)
    if not measured or not replay_packets:
        return measured
    from . import quality_reviewer

    try:
        receipt = hub._sealed_receipt(materialized)
        metadata = hub._read_metadata(materialized)
        if receipt is None or metadata is None:
            return True
        if hub._candidate_changed_path_hashes(metadata, receipt):
            return True
        packet = replay_packets.get(str(receipt["report"].get("lens") or ""))
        hashes = quality_reviewer.packet_candidate_path_hashes(packet)
        if not hashes:
            return True
        verification = hub._verification(metadata, str(reviewer_request_id))
        if verification is None or hub.overlay_unreachable_from_verification(
            verification
        ):
            return True
        reads = hub._changed_path_reads_measured(
            metadata, str(reviewer_request_id), verification, hashes.keys()
        )
        return quality_evidence.empty_findings_report_unbound(
            receipt["report"],
            candidate_reads_measured=reads,
            changed_path_hashes=hashes,
        )
    except Exception:  # noqa: BLE001 -- a failed re-measurement stays blind
        return True


def accept_reviewer_rows(
    self, card: Any, task_id: str, request_id: str
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """The reviewer rows, and replay-source packets, accept AND preview fold.

    ONE definition (NF-2026-01054/01055): this request's bound reviewers plus
    the identical-bytes predecessor's carried ones, with each hub-measured
    blind row re-measured by :func:`replay_overlay_unreachable` against the
    admitted replay-source packets. A row that re-measures sighted loses its
    ``overlay_unreachable`` flag; every other row is returned unchanged.
    """
    from . import review_orchestrator

    # NF-2026-03354: the predecessor's quality_review cards are read ONCE, with
    # the sealed binding and the sealed packet both, for the two readers below.
    predecessor_rows: list[dict[str, Any]] | None = None
    try:
        link_request_id = review_orchestrator.predecessor_link_request_id(card)
        if link_request_id and link_request_id != request_id:
            predecessor_rows = bound_reviewer_rows(
                self.repo,
                task_id,
                link_request_id,
                with_sealed_binding=True,
                with_sealed_packet=True,
            )
    except Exception:  # noqa: BLE001 -- each reader re-judges the link as before
        predecessor_rows = None
    rows = reviewer_evidence(self, task_id, request_id) + carried_reviewer_evidence(
        self, card, task_id, request_id, predecessor_rows
    )
    replay_packets = replay_source_lens_packets(
        self, card, task_id, request_id, predecessor_rows
    )
    if not replay_packets:
        return rows, replay_packets
    measured: list[dict[str, Any]] = []
    for row in rows:
        reviewer_request_id = str(row.get("request_id") or "")
        if (
            row.get("overlay_unreachable") is True
            and reviewer_request_id
            and str(row.get("lens") or "") in replay_packets
            and not replay_overlay_unreachable(
                lambda rid=reviewer_request_id: self._request_events(rid),
                reviewer_request_id,
                replay_packets,
            )
        ):
            row = {key: value for key, value in row.items() if key != "overlay_unreachable"}
        measured.append(row)
    return measured, replay_packets


def _admitted_reviewer_target(
    card: Any, request_id: str, receipt: Any, sealed_binding: Any
) -> str:
    """The ONE target request a verified reviewer receipt is admitted against.

    This request, unless the receipt is sealed to the identical-bytes
    predecessor that :func:`review_orchestrator.identical_bytes_predecessor`
    admits for ``sealed_binding`` -- then that predecessor. The caller requires
    the receipt's target AND the reviewer's metadata binding to equal this
    same value, so a receipt sealed to one request whose binding names the
    other still meets ``quality_reviewer_target_mismatch``.
    """
    from . import review_orchestrator

    target = receipt.get("target") if isinstance(receipt, Mapping) else None
    receipt_target = (
        str(target.get("request_id") or "") if isinstance(target, Mapping) else ""
    )
    if not receipt_target or receipt_target == request_id:
        return request_id
    carried = review_orchestrator.identical_bytes_predecessor(
        card, request_id, sealed_binding
    )
    if carried.get("request_id") == receipt_target:
        return receipt_target
    return request_id


def _reviewer_target_split(
    bound_target_request_id: str, receipt: Any, admitted_target_request_id: str
) -> bool:
    """Whether the metadata binding or the verified receipt names another target.

    NF-2026-02293: both must equal the ONE admitted target -- a receipt sealed
    to the predecessor whose metadata names this request, or the reverse, is a
    split admission and the caller raises ``quality_reviewer_target_mismatch``.
    """
    target = receipt.get("target") if isinstance(receipt, Mapping) else None
    return (
        not admitted_target_request_id
        or bound_target_request_id != admitted_target_request_id
        or not isinstance(target, Mapping)
        or str(target.get("request_id") or "") != admitted_target_request_id
    )


def _latest_request_identity_event(
    events: list[dict[str, Any]], task_id: str
) -> dict[str, Any] | None:
    """Return the newest exact-task event carrying launch identity.

    Request-scoped orchestration may append bookkeeping events after the
    terminal worker event. Those rows intentionally omit runner/topic and
    must not erase the authenticated execution identity used by acceptance.
    """
    return next(
        (
            event
            for event in reversed(events)
            if str(event.get("task_id") or "") == task_id
            and str(event.get("runner") or "")
            and str(event.get("topic") or "")
        ),
        None,
    )


def _sealed_review_risk_profile(card: Any) -> Mapping[str, Any] | None:
    """The finalizer's sealed ``review_risk_profile``, or None when absent or errored.

    The one reader behind :func:`server_derived_risk_tier` and
    :func:`review_ready_concurrency_evidence` (NF-2026-03062).
    """
    if not isinstance(card, Mapping):
        return None
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    gate = evidence.get("quality_gate") if isinstance(evidence, Mapping) else None
    profile = gate.get("review_risk_profile") if isinstance(gate, Mapping) else None
    if not isinstance(profile, Mapping) or str(profile.get("error") or ""):
        return None
    return profile


def server_derived_risk_tier(card: Any) -> str:
    """The tier the FINALIZER measured for this candidate, or "" when unrecorded.

    ``run_review_ready_quality_gate`` seals ``review_risk_profile`` on
    ``terminal_review.evidence.quality_gate`` at ``review_ready``, with the same
    ``derive_risk_signals`` -> ``resolve_risk_profile`` pair the accept path
    runs. Reading it back means the manager no longer has to predict and retype
    the tier -- and, where the finalizer saw a signal the accept-time
    re-derivation cannot (a destructive diff against a canonical tree that has
    since moved), it is a floor the accept fold keeps rather than loses.
    """
    profile = _sealed_review_risk_profile(card)
    if profile is None:
        return ""
    tier = str(profile.get("effective_tier") or "")
    return tier if tier in quality_evidence._RISK_RANK else ""


def review_ready_concurrency_evidence(card: Any) -> Mapping[str, Any] | None:
    """The concurrency evidence ``review_ready`` persisted, or None (NF-2026-03062).

    Read from the same sealed ``review_risk_profile`` as
    :func:`server_derived_risk_tier`; a profile that recorded an ``error`` is
    not evidence. The caller still binds it to the decided bytes.
    """
    profile = _sealed_review_risk_profile(card)
    recorded = profile.get("concurrency_evidence") if profile is not None else None
    return recorded if isinstance(recorded, Mapping) else None


def decided_candidate_path_hashes(workspace: Any, changed: Any) -> dict[str, Any] | None:
    """``{path: sha256}`` of the retained candidate accept decides, or None.

    Accept's own hash rule (``process_launcher_acceptance.changed_path_hashes``);
    an unreadable workspace answers None, which keeps the concurrency marker.
    """
    from .process_launcher_acceptance import changed_path_hashes

    try:
        return dict(changed_path_hashes(workspace, [str(path) for path in changed]))
    except Exception:  # noqa: BLE001 -- no hashes means no evidence (fail closed)
        return None


def effective_requested_risk_tier(card: Any, requested_risk_tier: Any) -> str:
    """Fold the manager's requested tier over the server-derived one, upward only.

    ``requested_risk_tier`` is an OVERRIDE, and an override of a safety floor
    may only raise it: a manager may always ask for more review than the
    measurement demands, and may never ask for less by naming a lower tier.
    ``None`` means "whatever the server derived", which is the whole point --
    the tier stops being something a manager has to type correctly.
    """
    derived = server_derived_risk_tier(card)
    # The manager's create-time declaration is a floor too (NF-2026-02045):
    # the result is the max of requested, server-derived and declared.
    declared = quality_evidence.declared_risk_tier_floor(card)
    ranks = quality_evidence._RISK_RANK
    if declared and (not derived or ranks[declared] > ranks[derived]):
        derived = declared
    requested = (
        str(requested_risk_tier)
        if isinstance(requested_risk_tier, str) and requested_risk_tier
        else ""
    )
    if requested and requested not in ranks:
        # Fail closed on a tier nobody defined: ``resolve_risk_profile`` will
        # refuse it, and refusing is the correct outcome.
        return requested
    if not requested:
        return derived or quality_evidence.RISK_LOW
    if derived and ranks[derived] > ranks[requested]:
        return derived
    return requested


def derive_effective_risk_profile(
    repo: Any,
    card: Any,
    changed: Any,
    *,
    requested_risk_tier: Any = None,
    extra_signals: Any = (),
    destructive_checks: Any = None,
    protected_patterns: Any = None,
    qe: Any = None,
    decided_path_hashes: Any = None,
) -> tuple[dict[str, Any], list[str]]:
    """The ONE derivation of tier, signals, lenses and approval need (NF-2026-02641).

    ``accept_preview``, ``accept_review`` and the hand-promotion verifier all
    resolve their risk profile here, so the protected-path signal (built-in
    defaults plus the CANONICAL repository's ``protected_paths``) floors the
    tier identically in the preview and in the accept. The preview has no
    retained worktree, so it passes no ``destructive_checks``. An unreadable
    protected-path list raises, never silently drops the signal.

    NF-2026-03062: ``decided_path_hashes`` (``{path: sha256}`` of the bytes this
    caller decides) lets the review_ready concurrency evidence clear the
    ``concurrency`` path marker, but only when every bound hash equals it.
    ``None`` -- the hand-promotion verifier, a manager correction -- keeps the
    marker exactly as before.
    """
    from . import protected_paths_gate

    qe = qe if qe is not None else quality_evidence
    if protected_patterns is None:
        protected_patterns = protected_paths_gate.load_protected_patterns(repo)
    changed_paths = [str(path) for path in changed]
    concurrency_evidence = None
    if decided_path_hashes is not None:
        bind = getattr(
            qe, "concurrency_evidence_bound_to", quality_evidence.concurrency_evidence_bound_to
        )
        concurrency_evidence = bind(
            review_ready_concurrency_evidence(card), decided_path_hashes
        )
    derive_kwargs: dict[str, Any] = {}
    if destructive_checks is not None:
        derive_kwargs["destructive_checks"] = destructive_checks
    if concurrency_evidence is not None:
        derive_kwargs["concurrency_evidence"] = concurrency_evidence
    signals = list(qe.derive_risk_signals(card, changed_paths, **derive_kwargs))
    signals.extend(str(signal) for signal in extra_signals or ())
    if protected_paths_gate.protected_changed_paths(changed_paths, protected_patterns):
        signals.append(getattr(qe, "PROTECTED_PATH_SIGNAL", quality_evidence.PROTECTED_PATH_SIGNAL))
    signals = sorted(dict.fromkeys(signals))
    requested = effective_requested_risk_tier(card, requested_risk_tier)
    return qe.resolve_risk_profile(requested, signals=signals), signals


def _refinement_blockers(
    reviewers: list[dict[str, Any]],
    *,
    finding_dispositions: list[Mapping[str, Any]] | None = None,
    disposition_rows: list[dict[str, Any]] | None = None,
    manager_correction: Mapping[str, Any] | None = None,
    debt_lifts_low: bool = False,
) -> list[dict[str, Any]]:
    """Findings on ALREADY-VERIFIED reports that will refuse this acceptance.

    Only the receipts a reviewer already sealed are read -- nothing is
    re-verified here and nothing unverified is trusted. ``fold_quality_verdict``
    remains the authority; this names in advance the subset of its verdict a
    manager can act on before paying for a combined tree.

    ``finding_dispositions`` are manager disposition receipts ALREADY bound by
    :func:`bound_finding_dispositions`. Each finding they name is appended to
    ``disposition_rows`` with its disposition and receipt digest; a
    ``dismissed`` non-blocking finding is not a blocker (NF-2026-01170), every
    other finding blocks exactly as before.

    ``manager_correction`` is a record ALREADY validated by
    :func:`validate_manager_correction` -- never a caller's claim. Each
    ``confirmed`` correctness/security finding it names is lifted the same way
    a dismissal lifts one, and its ``disposition_rows`` entry says
    ``lifted_by`` ``manager_correction`` (NF-2026-01436). A confirmed HIGH
    finding is liftable this way (NF-2026-01105): without that correction it
    keeps blocking. A CRITICAL finding is never lifted and no other blocker is
    affected.

    ``debt_lifts_low`` is the canonical repository's policy, resolved by the
    caller: only then does a ``debt`` row lift a LOW finding (NF-2026-02834).
    """
    corrected_finding_ids = frozenset(
        str(value)
        for value in ((manager_correction or {}).get("finding_ids") or ())
    )
    implicitly_confirmed_ids = frozenset(
        str(value)
        for value in (
            (manager_correction or {}).get("implicitly_confirmed_finding_ids") or ()
        )
    )
    by_finding = {
        (
            str(row.get("reviewer_request_id") or ""),
            str(row.get("finding_id") or ""),
        ): row
        for row in (finding_dispositions or ())
        if isinstance(row, Mapping)
    }
    dismissed_by_finding = quality_evidence.dismissed_finding_receipts(
        finding_dispositions
    )
    debt_by_finding = (
        quality_evidence.debt_finding_receipts(finding_dispositions)
        if debt_lifts_low
        else {}
    )
    reports: list[tuple[dict[str, Any], str, list[Any]]] = []
    # Ids are counted across EVERY report given, exactly as the fold counts
    # them: an id that is not unique is never lifted by either surface.
    finding_id_counts: dict[str, int] = {}
    for reviewer in reviewers:
        receipt = reviewer.get("receipt")
        report = receipt.get("report") if isinstance(receipt, Mapping) else None
        if not isinstance(report, Mapping):
            continue
        lens = str(report.get("lens") or reviewer.get("lens") or "")
        findings = report.get("findings")
        rows = findings if isinstance(findings, list) else []
        reports.append((reviewer, lens, rows))
        for finding in rows:
            if isinstance(finding, Mapping):
                counted_id = f"reviewer:{lens}:{str(finding.get('id') or '')}"
                finding_id_counts[counted_id] = finding_id_counts.get(counted_id, 0) + 1
    blockers: list[dict[str, Any]] = []
    for reviewer, lens, rows in reports:
        for finding in rows:
            if not isinstance(finding, Mapping):
                continue
            if finding.get("disposition") != "defect":
                continue
            finding_id = f"reviewer:{lens}:{str(finding.get('id') or '')}"
            severity = str(finding.get("severity") or "")
            stored = by_finding.get((str(reviewer.get("request_id") or ""), finding_id))
            disposition = str(stored.get("disposition") or "") if stored else ""
            # NF-2026-01138: the fold's own lens rule, so a code_quality HIGH
            # blocker is liftable here exactly when the fold lifts it.
            liftable = quality_evidence.finding_blocker_liftable(lens, severity)
            lifted = (
                disposition == "dismissed"
                and liftable
                and quality_evidence.dismissal_lifts_finding(
                    finding_id,
                    severity=severity,
                    finding_id_counts=finding_id_counts,
                    dismissed_by_finding=dismissed_by_finding,
                )
            )
            # NF-2026-01436: a CONFIRMED correctness/security finding the
            # manager has actually fixed, with that fix validated before this
            # ran. The uniqueness condition is the dismissal path's own: an id
            # that is not unique across these reports names more than one
            # finding, so correcting it cannot be proven and lifts nothing.
            # NF-2026-01105: a confirmed HIGH finding is lifted the same way;
            # a CRITICAL one falls through to the blocking branch below and is
            # never lifted by either surface.
            # NF-2026-02821: an undisposed finding the validated correction
            # confirms counts as confirmed, so a preview (which stores no row)
            # predicts the lift the accept performs.
            corrected = (
                not lifted
                and finding_id in corrected_finding_ids
                and (
                    disposition == "confirmed"
                    or (stored is None and finding_id in implicitly_confirmed_ids)
                )
                and severity not in quality_evidence.NON_DISMISSABLE_SEVERITIES
                and liftable
                and finding_id_counts.get(finding_id) == 1
            )
            # NF-2026-02834: a LOW finding the manager keeps as debt, by the
            # fold's own rule and only while the canonical policy is on.
            debt_lifted = (
                debt_lifts_low
                and disposition == "debt"
                and liftable
                and quality_evidence.debt_lifts_finding(
                    finding_id,
                    severity=severity,
                    finding_id_counts=finding_id_counts,
                    debt_by_finding=debt_by_finding,
                )
            )
            lifted = lifted or corrected or debt_lifted
            if stored is not None and disposition_rows is not None:
                disposition_rows.append(
                    {
                        "finding_id": finding_id,
                        "reviewer_request_id": str(reviewer.get("request_id") or ""),
                        "lens": lens,
                        "severity": severity,
                        "disposition": disposition,
                        "receipt_sha256": str(stored.get("receipt_sha256") or ""),
                        "blocker_lifted": lifted,
                        # Named only for a manager correction, recorded debt or a
                        # contract-citing HIGH dismissal, so any other row keeps
                        # its shape.
                        **({"lifted_by": "manager_correction"} if corrected else {}),
                        **({"lifted_by": "manager_recorded_debt"} if debt_lifted else {}),
                        **(
                            {"lifted_by": "manager_contract_dismissal"}
                            if lifted
                            and not corrected
                            and severity in quality_evidence.BLOCKING_SEVERITIES
                            else {}
                        ),
                    }
                )
            extra: dict[str, Any] = (
                {
                    "disposition": disposition,
                    "disposition_receipt_sha256": str(
                        stored.get("receipt_sha256") or ""
                    ),
                }
                if stored is not None
                else {}
            )
            if severity in quality_evidence.BLOCKING_SEVERITIES:
                if lifted:
                    continue
                blockers.append(
                    _blocker(
                        "refinement_required", finding_id[:300],
                        lens=lens, severity=severity, blocking_severity=True,
                        **extra,
                    )
                )
            elif lens in {
                quality_evidence.LENS_CORRECTNESS, quality_evidence.LENS_SECURITY
            }:
                if lifted:
                    continue
                blockers.append(
                    _blocker(
                        "refinement_required", finding_id[:300],
                        lens=lens, severity=severity, blocking_severity=False,
                        **extra,
                    )
                )
    return blockers


def _receipt_sha256(receipt: Any) -> str:
    """The canonical digest of one reviewer receipt, or "" when unreadable."""
    import json as _json

    from . import review_orchestrator

    if not isinstance(receipt, Mapping):
        return ""
    try:
        return review_orchestrator.canonical_digest(
            _json.loads(_json.dumps(dict(receipt)))
        )
    except (TypeError, ValueError):
        return ""


def _sealed_receipt_sha256(reviewers: list[dict[str, Any]]) -> dict[str, str]:
    """Reviewer request id -> digest of the receipt the server sealed for it."""
    digests: dict[str, str] = {}
    for row in reviewers:
        request_id = str(row.get("request_id") or "")
        digest = _receipt_sha256(row.get("receipt"))
        if request_id and digest and row.get("usable"):
            digests[request_id] = digest
    return digests


def _target_candidate_sha256(card: Any) -> str:
    """The candidate digest sealed on the target's own terminal evidence."""
    from . import review_orchestrator

    return str(
        review_orchestrator.target_identity_from_card(card).get("candidate_sha256")
        or ""
    )


def _disposition_candidate_sha256(card: Any, task_id: str, request_id: str) -> str:
    """The candidate digest finding dispositions bind on (NF-2026-02490).

    The dispose tool's own reader: candidate digest plus request identity, no
    sealed packet digest, so a validation_failed candidate binds exactly the
    rows the dispose tool stored for it.
    """
    from . import review_orchestrator

    return review_orchestrator.disposition_candidate_sha256(card, task_id, request_id)


def bound_finding_dispositions(
    self: Any,
    task_id: str,
    request_id: str,
    *,
    candidate_sha256: str,
    receipt_sha256_by_reviewer: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Stored finding dispositions still bound to THIS candidate and receipts.

    A row survives only when its stored candidate digest equals
    ``candidate_sha256`` and its stored reviewer receipt digest equals the
    digest of the receipt verified for that reviewer request here. Anything
    else -- other bytes, another report, an unreadable store -- is ignored, so
    the finding blocks exactly as it did before the disposition existed.
    """
    loader = getattr(self, "review_finding_dispositions", None)
    if not callable(loader) or not candidate_sha256:
        return []
    try:
        rows = loader(task_id, request_id)
    except Exception:  # noqa: BLE001 -- an unreadable store lifts nothing
        return []
    bound: list[dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        expected = str(
            receipt_sha256_by_reviewer.get(str(row.get("reviewer_request_id") or ""))
            or ""
        )
        if (
            str(row.get("candidate_sha256") or "") != candidate_sha256
            or not expected
            or str(row.get("reviewer_receipt_sha256") or "") != expected
        ):
            continue
        bound.append(dict(row))
    return bound


#: Provenance of the one learning disposition recorded WITHOUT the manager
#: naming it: a clean accept that carried neither a lesson nor a reason.
LEARNING_DEFAULT_CLEAN_ACCEPT_PROVENANCE = "defaulted_clean_accept"

#: Receipt key that carries :func:`is_clean_accept_for_learning`'s verdict.
LEARNING_CLEAN_ACCEPT_KEY = "learning_clean_accept"


def is_clean_accept_for_learning(
    *,
    card: Any,
    correction_record: Mapping[str, Any] | None,
    reviewer_reports: Any,
) -> bool:
    """True only for an accept with nothing to learn from, judged fail-closed.

    Clean means: no manager correction, no reviewer finding of ANY severity in
    the reports this accept verified, and a card with no rework predecessor.
    Anything unreadable (a non-mapping card, a report or findings list of an
    unexpected shape) is NOT clean, so an unknown never defaults a disposition.
    """

    if correction_record is not None or not isinstance(card, Mapping):
        return False
    if card.get("rework_predecessor"):
        return False
    if not isinstance(reviewer_reports, (list, tuple)):
        return False
    for report in reviewer_reports:
        if not isinstance(report, Mapping):
            return False
        findings = report.get("findings")
        if not isinstance(findings, (list, tuple)) or findings:
            return False
    return True


def file_debt_needfixes(
    *, task_id: str, request_id: str, recorded_debt: Any, reviewer_reports: Any
) -> dict[str, Any]:
    """One ``technical_debt`` NeedFix per finding the gate recorded as debt.

    ``recorded_debt`` is the authoritative verdict's ``manager_recorded_debt``
    (NF-2026-02834); none means ``{}``, so any other accept keeps its receipt.
    The title, description and scope are built only from the sealed finding and
    its ids, so filing the same row again hits the store's dedupe key and gets
    the same id back. The accept already landed: a row that cannot be filed is
    named in ``debt_needfix_errors`` and never raises; that receipt is its only
    record, since a retried accept answers already_accepted and files nothing.
    """
    if not isinstance(recorded_debt, list) or not recorded_debt:
        return {}
    from . import needfix_store
    from . import process_launcher as _pl

    sealed: dict[str, Mapping[str, Any]] = {}
    for report in reviewer_reports if isinstance(reviewer_reports, (list, tuple)) else ():
        rows = report.get("findings") if isinstance(report, Mapping) else None
        for finding in rows if isinstance(rows, list) else []:
            if isinstance(finding, Mapping):
                sealed[f"reviewer:{report.get('lens')}:{finding.get('id')}"] = finding
    needfix_ids: list[str] = []
    errors: list[dict[str, str]] = []
    for row in recorded_debt:
        finding_id = str(row.get("finding_id") or "") if isinstance(row, Mapping) else ""
        try:
            finding = sealed[finding_id]
            path, line = needfix_store._draft_location(finding)
            summary = str(finding.get("summary") or finding_id)[:500]
            filed = _pl.core.needfix_add(
                title=f"LOW review finding kept as debt: {summary}"[:300],
                description=(
                    f"{summary}\n\nFinding {finding_id} of task {task_id} "
                    f"(request {request_id}) was confirmed and accepted as "
                    "technical debt."
                ),
                scope=f"{task_id}:{request_id}:{finding_id}",
                kind="technical_debt",
                severity=quality_evidence.SEVERITY_LOW,
                scope_files=[path] if path else None,
                evidence={
                    "task_id": task_id,
                    "request_id": request_id,
                    "finding_id": finding_id,
                    "lens": str(row.get("lens") or ""),
                    "location": f"{path}:{line}" if path and line else path,
                    "disposition_receipt_sha256": str(row.get("receipt_sha256") or ""),
                },
            )
            needfix_ids.append(str(filed["id"]))
        except Exception as exc:  # noqa: BLE001 -- the accept already landed
            errors.append(
                {
                    "finding_id": finding_id,
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                }
            )
    return {
        "debt_needfix_ids": needfix_ids,
        **({"debt_needfix_errors": errors} if errors else {}),
    }


def record_accept_finding_dispositions(
    self: Any,
    *,
    task_id: str,
    request_id: str,
    card: Any,
    reviewer_ids: Any,
    reviewer_reports: Any,
    reviewer_tasks: list[tuple],
    receipt_sha256_by_reviewer: Mapping[str, str],
    correction_record: Mapping[str, Any] | None,
    accepted_outcome_receipt: Mapping[str, Any],
    recorded_debt: Any = None,
) -> dict[str, Any]:
    """System dispositions for every finding this ACCEPTED request left undecided.

    Called only after the accept has landed, so a failed or refused accept
    records nothing (NF-2026-01828). ``reviewer_ids``, ``reviewer_reports`` and
    ``reviewer_tasks`` (``(task_id, workspace, accepted)`` tuples) are
    index-aligned: the accept loop appends exactly one of each per verified
    reviewer. A failure here never undoes the accept; it is reported in the
    returned receipt instead.

    ``recorded_debt`` is the gate's ``manager_recorded_debt``; each row is filed
    by :func:`file_debt_needfixes` and the ids join this receipt (NF-2026-02834).
    """
    from . import review_orchestrator

    debt_receipt = file_debt_needfixes(
        task_id=task_id,
        request_id=request_id,
        recorded_debt=recorded_debt,
        reviewer_reports=reviewer_reports,
    )
    try:
        ids = list(reviewer_ids)
        reports = list(reviewer_reports)
        reviewer_task_ids = [str(entry[0]) for entry in reviewer_tasks]
        review_db = review_orchestrator.canonical_review_db(self)
        if review_db is None:
            return {"ok": False, "error": "review_storage_unavailable", **debt_receipt}
        corrected_ids = frozenset(
            str(value) for value in ((correction_record or {}).get("finding_ids") or ())
        )
        findings: list[dict[str, Any]] = []
        for reviewer_request_id, report, reviewer_task_id in zip(
            ids, reports, reviewer_task_ids, strict=True
        ):
            lens = str(report.get("lens") or "")
            rows = report.get("findings")
            for finding in rows if isinstance(rows, list) else []:
                if not isinstance(finding, Mapping) or not str(finding.get("id") or ""):
                    continue
                finding_id = f"reviewer:{lens}:{str(finding.get('id'))}"
                findings.append(
                    {
                        "reviewer_task_id": reviewer_task_id,
                        "reviewer_request_id": str(reviewer_request_id),
                        "reviewer_receipt_sha256": str(
                            receipt_sha256_by_reviewer.get(str(reviewer_request_id))
                            or ""
                        ),
                        "finding_id": finding_id,
                        "lens": lens,
                        "severity": str(finding.get("severity") or ""),
                        "corrected": finding_id in corrected_ids,
                    }
                )
        recorded = review_orchestrator.ReviewOrchestrator(
            self, db_path=review_db
        ).record_accept_system_dispositions(
            task_id=task_id,
            request_id=request_id,
            candidate_sha256=_disposition_candidate_sha256(card, task_id, request_id),
            accept_receipt_sha256=str(
                accepted_outcome_receipt.get("receipt_id") or ""
            ).removeprefix("sha256:"),
            findings=findings,
        )
        return {**recorded, **debt_receipt}
    except Exception as exc:  # noqa: BLE001 -- the accept already landed
        return {
            "ok": False,
            "error": f"system_disposition_failed:{type(exc).__name__}",
            **debt_receipt,
        }


def drop_decided_needfix_candidates(
    draft: Any,
    *,
    manager_dispositions: Any,
    corrected_finding_ids: Any,
) -> Any:
    """``draft`` without the reviewer findings the manager already decided (NF-2026-02664).

    Decided means a stored disposition row bound to this candidate that is not
    the system's own ``system:accept`` row (the one read the accept already
    does, taken before the system rows are written), or an id named in the
    accepted correction's ``finding_ids``. Both use the ``reviewer:<lens>:<id>``
    form. Pure and total: anything unreadable returns ``draft`` unchanged, and an
    undisposed finding stays exactly as drafted.
    """
    from . import review_orchestrator

    try:
        if not isinstance(draft, Mapping) or not isinstance(draft.get("candidates"), list):
            return draft
        named = (
            corrected_finding_ids
            if isinstance(corrected_finding_ids, (list, tuple, set, frozenset))
            else ()
        )
        decided = {str(value) for value in named}
        for row in manager_dispositions if isinstance(manager_dispositions, list) else []:
            if (
                isinstance(row, Mapping)
                and str(row.get("actor") or "") != review_orchestrator.SYSTEM_ACCEPT_ACTOR
            ):
                decided.add(str(row.get("finding_id") or ""))
        decided.discard("")
        if not decided:
            return draft
        kept = [
            candidate
            for candidate in draft["candidates"]
            if not (
                isinstance(candidate, Mapping)
                and candidate.get("source") == "reviewer_finding"
                and f"reviewer:{candidate.get('lens')}:{candidate.get('finding_id')}"
                in decided
            )
        ]
        return {**draft, "candidates": kept, "candidate_count": len(kept)}
    except Exception:  # noqa: BLE001 -- receipt shaping must never raise
        return draft


def _reviewer_row_refusal(row: Mapping[str, Any]) -> str:
    """Why one usable reviewer row is not evidence for its bound lens, or ``""``.

    NF-2026-01055: a reviewer the manager names must still be lens-bound and
    candidate-bound. Decided only from the server-sealed receipt and the
    server-written binding on the row; a row that carries neither statement
    is left to the accept loop, which verifies every id by request id.
    """
    if not row.get("usable"):
        return ""
    receipt = row.get("receipt")
    if not isinstance(receipt, Mapping):
        return ""
    report = receipt.get("report")
    report_lens = report.get("lens") if isinstance(report, Mapping) else None
    bound_lens = str(row.get("lens") or "")
    if isinstance(report_lens, str) and report_lens and bound_lens and (
        report_lens != bound_lens
    ):
        return "quality_reviewer_lens_mismatch"
    # Only a receipt that STATES a different packet is unbound here; a receipt
    # silent on its packet is a statement this fold cannot read, so it is left
    # to the accept loop (which verifies by request id) rather than refused --
    # refusing it would replace the blind-lens prediction with a refusal the
    # accept fold never makes (NF-2026-02308).
    bound_packet = str(row.get("packet_sha256") or "")
    receipt_packet = str(receipt.get("packet_sha256") or "")
    if bound_packet and receipt_packet and receipt_packet != bound_packet:
        return "quality_reviewer_candidate_unbound"
    return ""


def select_accept_reviewer_set(
    reviewers: list[dict[str, Any]], reviewer_request_ids: list[str] | None
) -> dict[str, Any]:
    """The ONE reviewer set an accept folds (NF-2026-01055).

    ``accept_preview`` and ``accept_review`` both reach this through
    :func:`fold_accept_blockers`, and the accept verification loop reads the
    ids it verifies back from that fold, so the set the preview cleared is the
    set the gate folds. ``reviewer_request_ids`` given (manager-named) wins;
    ``None`` means every usable server-bound reviewer row. Each selected row is
    still verified: a row whose sealed receipt names another lens or another
    packet than its binding is ``refused`` and is no evidence, and the accept
    loop re-verifies every id against its own sealed receipt.

    Returns ``rows`` (selected, not refused), ``unresolved`` (named ids this
    scan cannot see), ``refused`` (``{request_id, lens, reason}``), ``source``
    and ``reviewer_request_ids`` (the exact ids the accept loop verifies).
    """
    selected = (
        None
        if reviewer_request_ids is None
        else list(dict.fromkeys(str(v) for v in reviewer_request_ids))
    )
    if selected is None:
        candidates = [row for row in reviewers if row["usable"]]
        unresolved: list[str] = []
        source = "server_bound_reviewer_children"
    else:
        known = {row["request_id"]: row for row in reviewers if row["request_id"]}
        candidates = [known[request_id] for request_id in selected if request_id in known]
        unresolved = [request_id for request_id in selected if request_id not in known]
        source = "manager_named"
    rows: list[dict[str, Any]] = []
    refused: list[dict[str, str]] = []
    for row in candidates:
        reason = _reviewer_row_refusal(row)
        if reason:
            refused.append(
                {
                    "request_id": str(row.get("request_id") or row.get("task_id") or ""),
                    "lens": str(row.get("lens") or ""),
                    "reason": reason,
                }
            )
            continue
        rows.append(row)
    return {
        "rows": rows,
        "unresolved": unresolved,
        "refused": refused,
        "source": source,
        "reviewer_request_ids": (
            [row["request_id"] for row in rows if row["usable"]]
            if selected is None
            else list(selected)
        ),
    }


def _selected_reviewer_rows(
    reviewers: list[dict[str, Any]], reviewer_request_ids: list[str] | None
) -> tuple[list[dict[str, Any]], list[str], str]:
    """The reviewer rows one accept acts on, the unresolved ids, and the source.

    A view of :func:`select_accept_reviewer_set`, read by
    :func:`validate_manager_correction`: a manager correction may only name a
    finding on a reviewer this accept actually selected, and "selected" has to
    mean the same thing there as in :func:`fold_accept_blockers` -- otherwise a
    correction could lift a blocker the fold never raised, or fail to lift one
    it did.
    """
    selection = select_accept_reviewer_set(reviewers, reviewer_request_ids)
    return selection["rows"], selection["unresolved"], selection["source"]


# ---------------------------------------------------------------------------
# Manager correction on top of the sealed candidate (NF-2026-01436, flow A).
#
# Measured 2026-10-09: needfix-NF-2026-01334-r1 (request 515c092b) carried ONE
# confirmed LOW correctness finding -- a duplicate test def -- and
# ``accept_review`` still answered ``refinement_required`` with
# ``blocking_severity`` false and ``disposition`` confirmed, because a confirmed
# finding is a real defect and the accept path has no way to say "and here is
# the fix". The only available next step was a full reject plus a rework round
# plus two more high-risk reviewers, and the corrected work was archived instead
# of accepted -- which is why the consumer seat measured ~54% learning-commit
# coverage.
#
# A manager correction is a unified diff applied ON TOP of the sealed candidate
# bytes, naming the confirmed non-blocking findings it repairs. Three rules make
# it safe to accept rather than rework:
#
# * it is decided BEFORE any promotion or state change, and every refusal is the
#   one typed ``manager_correction_invalid:<reason>`` with nothing written;
# * it can only lift a CONFIRMED, non-blocking correctness/security finding --
#   a blocking severity is never lifted and no other blocker is touched; and
# * the reviewer receipts stay bound to the sealed candidate they actually read.
#   The manager's bytes are a separate, separately hashed statement in the
#   accepted-outcome receipt, never a re-keying of what a reviewer saw.
# ---------------------------------------------------------------------------
MANAGER_CORRECTION_SCHEMA_ID = "aiworkhub.manager_correction.v1"

# The only fields a correction may carry; anything else refuses by name rather
# than being silently dropped. ``allowed_writes_amendment`` (NF-2026-02241) is
# optional: exact paths the patch may touch beyond the card's allowed_writes.
# ``manager_measured`` (NF-2026-02304) is optional too: see below.
MANAGER_CORRECTION_FIELDS = frozenset(
    {"patch", "finding_ids", "reason", "allowed_writes_amendment", "manager_measured"}
)

# NF-2026-02304: a failure the manager measured itself (e.g. a neighbour test no
# reviewer lens flagged) is stated inline as ``{"command", "failing_output"}``,
# both non-empty strings within these caps; anything else refuses
# ``manager_measured_invalid``. With it ``finding_ids`` may be empty: it lifts
# no reviewer blocker, and its canonical-JSON digest is bound into the record
# as ``manager_measured_sha256``.
MANAGER_MEASURED_FIELDS = frozenset({"command", "failing_output"})
MAX_MANAGER_MEASURED_COMMAND_CHARS = 1000
MAX_MANAGER_MEASURED_OUTPUT_CHARS = 4000
MANAGER_MEASURED_INVALID_ERROR = "manager_measured_invalid"


def manager_measured_digest(value: Any) -> tuple[str, str]:
    """``(sha256, "")`` for a valid ``manager_measured`` object, else ``("", reason)``.

    The digest is over the canonical JSON (sorted keys, compact separators) of
    exactly the validated object, so the record binds what the manager stated.
    """
    caps = {
        "command": MAX_MANAGER_MEASURED_COMMAND_CHARS,
        "failing_output": MAX_MANAGER_MEASURED_OUTPUT_CHARS,
    }
    if not isinstance(value, Mapping) or set(value) != MANAGER_MEASURED_FIELDS:
        return "", MANAGER_MEASURED_INVALID_ERROR
    for key, cap in caps.items():
        text = value[key]
        if not isinstance(text, str) or not text.strip() or len(text) > cap:
            return "", MANAGER_MEASURED_INVALID_ERROR
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:  # a lone surrogate cannot be bound by digest
            return "", MANAGER_MEASURED_INVALID_ERROR
    canonical = json.dumps(
        {key: value[key] for key in sorted(MANAGER_MEASURED_FIELDS)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest(), ""

# NF-2026-01845: a ``validation_failed`` candidate has no reviewer findings, so
# a correction names the declared-validation row it repairs as
# ``validation:<index>``. A row that did not fail is refused by name.
VALIDATION_ROW_ID_PREFIX = "validation:"
VALIDATION_ROW_NOT_FAILED_ERROR = "manager_correction_validation_row_not_failed:"

# NF-2026-01935: a defect only the manager's own gate or test run measured is
# cited as ``manager:<repo-relative path>@<sha256>``, naming an evidence file
# in the VERIFIED canonical repo under one of these roots. It lifts no reviewer
# finding; it only lets the correction ride instead of a rework round.
MANAGER_EVIDENCE_ID_PREFIX = "manager:"
MANAGER_EVIDENCE_ROOTS = ((".scratch",), (".aiworkhub", "runtime"))
MAX_MANAGER_EVIDENCE_BYTES = 1024 * 1024
MANAGER_GATE_EVIDENCE_ORIGIN = "manager_gate_evidence"


def manager_evidence_entry(repo: Path, finding_id: str) -> tuple[dict[str, str], str]:
    """Verify one ``manager:<path>@<sha256>`` id against the canonical ``repo``.

    Returns ``({"path", "sha256"}, "")`` or ``({}, "<manager_evidence_*>")``.
    Read-only: the path is normalized before anything is opened, every
    component under ``repo`` is checked for a link, and the bytes hashed are the
    bytes size-checked, so a swapped or oversized file refuses by name.
    """
    body = finding_id[len(MANAGER_EVIDENCE_ID_PREFIX) :]
    relative, sep, digest = body.rpartition("@")
    if (
        not sep
        or not relative
        or len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest)
        or "\\" in relative
        or "\x00" in relative
    ):
        return {}, "manager_evidence_malformed"
    parts = tuple(relative.split("/"))
    evidence_root = next(
        (
            root
            for root in MANAGER_EVIDENCE_ROOTS
            if len(parts) > len(root) and parts[: len(root)] == root
        ),
        None,
    )
    if (
        relative.startswith("/")
        or any(":" in part for part in parts)
        or any(part in {"", ".", ".."} for part in parts)
        or evidence_root is None
    ):
        return {}, "manager_evidence_outside_root"
    try:
        root = repo.resolve()
        current = root
        for part in parts:
            current = current / part
            if current.is_symlink():
                return {}, "manager_evidence_outside_root"
        # Contained in the matched evidence root, not merely the repo, and
        # checked before existence: a link the component walk cannot see (a
        # Windows junction) cannot redirect it, and a refusal never reveals
        # whether a file outside the root exists.
        if not current.resolve().is_relative_to(root.joinpath(*evidence_root)):
            return {}, "manager_evidence_outside_root"
        if not current.is_file():
            return {}, "manager_evidence_missing"
        if current.stat().st_size > MAX_MANAGER_EVIDENCE_BYTES:
            return {}, "manager_evidence_too_large"
        with current.open("rb") as handle:
            raw = handle.read(MAX_MANAGER_EVIDENCE_BYTES + 1)
    except OSError:
        return {}, "manager_evidence_missing"
    if len(raw) > MAX_MANAGER_EVIDENCE_BYTES:
        return {}, "manager_evidence_too_large"
    if hashlib.sha256(raw).hexdigest() != digest:
        return {}, "manager_evidence_digest_mismatch"
    return {"path": relative, "sha256": digest}, ""


def failed_validation_rows(terminal_review: Mapping[str, Any]) -> frozenset[int]:
    """Indices of the declared-validation rows that failed in sealed evidence."""
    evidence = terminal_review.get("evidence")
    rows = evidence.get("validation") if isinstance(evidence, Mapping) else None
    if not isinstance(rows, (list, tuple)):
        return frozenset()
    return frozenset(
        index
        for index, row in enumerate(rows)
        if isinstance(row, Mapping)
        and (row.get("timed_out") or row.get("returncode") not in (0, None))
    )


def quality_gate_only_failure(terminal_review: Any) -> bool:
    """NF-2026-01160 / NF-2026-02624: a validation_failed candidate whose ONLY red is a gate.

    True exactly when the sealed evidence names at least one declared
    validation row, EVERY row measurably passed (``returncode`` the integer 0
    and not timed out -- an unrun ``None`` row is not a pass), and EITHER the
    sealed completion quality gate measurably failed (``passed is False``) OR
    its recorded behavioral gate is applicable, not passed and not merely
    awaiting the host stage (``enforce_behavioral_gate`` records that gate
    without flipping ``quality_gate.passed``). Such a candidate has no
    ``validation:<index>`` row a correction could name, so a manager-measured
    correction (``manager_measured`` or ``manager:`` evidence) is what repairs
    it; accept re-runs the behavioral gate on the corrected validations, so a
    correction that does not fix the gate still refuses. Absent or unreadable
    evidence is never this case.
    """
    if not isinstance(terminal_review, Mapping) or (
        str(terminal_review.get("substatus") or "") != "validation_failed"
    ):
        return False
    evidence = terminal_review.get("evidence")
    if not isinstance(evidence, Mapping):
        return False
    rows = evidence.get("validation")
    gate = evidence.get("quality_gate")
    if not isinstance(gate, Mapping):
        return False
    behavioral = gate.get("behavioral_gate")
    behavioral_red = (
        isinstance(behavioral, Mapping)
        and behavioral.get("applicable") is True
        and behavioral.get("passed") is False
        and not quality_evidence.behavioral_gate_awaits_host(behavioral)
    )
    return (
        isinstance(rows, (list, tuple))
        and bool(rows)
        and all(
            isinstance(row, Mapping)
            and not row.get("timed_out")
            and type(row.get("returncode")) is int
            and row.get("returncode") == 0
            for row in rows
        )
        and (gate.get("passed") is False or behavioral_red)
    )


def validation_failed_correction_admitted(
    terminal_substatus: Any, manager_correction: Mapping[str, Any] | None
) -> bool:
    """THE predicate that lets a VALIDATED correction admit validation_failed.

    NF-2026-01160: one definition for ``accept_preview`` and ``accept_review``
    (both reach it through :func:`fold_accept_blockers`). Only the validated
    record's ``correction_origin`` decides, and ``validate_manager_correction``
    sets that origin both for a named failed ``validation:<index>`` row and for
    a manager-measured correction of a :func:`quality_gate_only_failure`
    candidate -- the same origin ``task_engine``'s accept guard requires.
    """
    return (
        str(terminal_substatus) == "validation_failed"
        and isinstance(manager_correction, Mapping)
        and manager_correction.get("correction_origin") == "validation_failed"
    )


def validation_failed_source_evidence(
    events: Sequence[Mapping[str, Any]], evidence: Mapping[str, Any]
) -> tuple[Any, Any]:
    """The attempt-artifact manifest and evidence record of a validation_failed card.

    The sealed terminal evidence of a ``validation_failed`` card omits both;
    they live only on the finalization event, so the card's own values win
    and the latest event carrying one is the fallback.
    """
    found: dict[str, Any] = {}
    for key in ("attempt_artifact_manifest", "evidence_record"):
        value = evidence.get(key)
        if not isinstance(value, dict):
            value = next(
                (
                    event[key]
                    for event in reversed(events)
                    if isinstance(event.get(key), dict)
                ),
                None,
            )
        found[key] = value
    return found["attempt_artifact_manifest"], found["evidence_record"]

# NF-2026-01104: the correction-patch applier and its write/receipt helpers live
# in ``manager_correction_patch`` (one definition, re-exported here so every
# existing caller keeps reading them from this module).
from .manager_correction_patch import (  # noqa: E402
    _MANAGER_CORRECTION_HUNK,
    _MANAGER_CORRECTION_PREAMBLE,
    CREATED_PATHS_KEY,
    DELETED_PATHS_KEY,
    MAX_MANAGER_CORRECTION_FILES,
    MAX_MANAGER_CORRECTION_HUNKS,
    MAX_MANAGER_CORRECTION_PATCH_BYTES,
    MAX_MANAGER_CORRECTION_TARGET_BYTES,
    ManagerCorrectionError,
    _manager_correction_path,
    check_create_target,
    corrected_candidate_changes,
    corrected_candidate_texts,
    correction_identity,
    in_allowed_writes,
    receipt_with_correction,
    unsealed_correction_paths,
    widen_workspace_for_created,
    write_corrected_candidate,
)


def _verified_manager_identity(self: Any, core: Any, path_cls: Any) -> tuple[str, str]:
    """The verified manager actor for THIS repository, or a named refusal.

    The narrow subset :func:`validate_manager_correction` needs: a bootstrap
    that resolves the manager role for this exact repository and names both a
    provider and a session. The write gate is deliberately not re-checked here
    because ``accept_review`` has already refused ``write_gate_closed`` far
    above; :func:`dispose_review_finding` keeps its own four-step ladder and its
    own error strings, which this does not replace or change.
    """
    try:
        route = core.manager_bootstrap()
    except Exception:  # noqa: BLE001 -- an unresolvable route verifies nothing
        return "", "manager_identity_unverified"
    identity = route.get("manager_route") if isinstance(route, dict) else None
    if not isinstance(identity, dict) or route.get("role") != "manager":
        return "", "manager_identity_unverified"
    try:
        repo_matches = bool(route.get("repo")) and (
            path_cls(str(route["repo"])).resolve() == self.repo
        )
    except (OSError, TypeError, ValueError):
        repo_matches = False
    if not repo_matches:
        return "", "manager_repository_mismatch"
    provider = str(identity.get("provider") or route.get("provider") or "").strip()
    session_id = str(
        identity.get("thread_id") or identity.get("session_id") or ""
    ).strip()
    if not provider or not session_id:
        return "", "manager_session_identity_missing"
    return f"{provider}:{session_id}", ""


# NF-2026-02530: the reason cap every validate_manager_correction refusal
# keeps, and the per-field cap of the lens refusal below (chosen so lens,
# severity, policy id and requirement always fit with room for the id).
_CORRECTION_REASON_CHARS = 200
_LENS_REFUSAL_FIELD_CHARS = 24


def _lens_not_correctable_reason(
    finding_id: str, lens: str, severity: str, requirement: str | None
) -> str:
    """The ``finding_lens_not_correctable`` refusal, naming lens, severity and policy.

    Formats only -- ``validate_manager_correction`` decides. The finding id is
    the part shortened to fit ``_CORRECTION_REASON_CHARS``, so the lens, the
    severity, the policy id and any owed confirmation are always named.
    """
    suffix = (
        f":lens={lens[:_LENS_REFUSAL_FIELD_CHARS]}"
        f":severity={severity[:_LENS_REFUSAL_FIELD_CHARS]}"
        f":policy={quality_evidence.MANAGER_CORRECTABLE_LENS_SEVERITIES_ID}"
    )
    if requirement:
        suffix += f":requires={requirement[:_LENS_REFUSAL_FIELD_CHARS]}"
    prefix = "finding_lens_not_correctable:"
    room = max(0, _CORRECTION_REASON_CHARS - len(prefix) - len(suffix))
    return f"{prefix}{finding_id[:room]}{suffix}"


def _correctable_findings(
    reviewers: list[dict[str, Any]], reviewer_request_ids: list[str] | None
) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """The findings a manager correction may name, and how often each id occurs.

    The findings in play are the ``defect`` and ``observation`` findings on the
    SELECTED, usable reviewers' already-sealed receipts (``_refinement_blockers``
    reads the defects; a confirmed observation is accepted too, NF-2026-01869,
    and lifts nothing there). Counting ids over every finding is what makes an
    ambiguous id refuse in the validator rather than lift the wrong blocker.
    """
    selected, _unresolved, _source = _selected_reviewer_rows(
        reviewers, reviewer_request_ids
    )
    findings: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {}
    for row in selected:
        if not row.get("usable"):
            continue
        receipt = row.get("receipt")
        report = receipt.get("report") if isinstance(receipt, Mapping) else None
        if not isinstance(report, Mapping):
            continue
        lens = str(report.get("lens") or row.get("lens") or "")
        reported = report.get("findings")
        for finding in reported if isinstance(reported, list) else []:
            if not isinstance(finding, Mapping):
                continue
            finding_id = f"reviewer:{lens}:{str(finding.get('id') or '')}"
            counts[finding_id] = counts.get(finding_id, 0) + 1
            if finding.get("disposition") not in {"defect", "observation"}:
                continue
            findings[finding_id] = {
                "lens": lens,
                "severity": str(finding.get("severity") or ""),
                "reviewer_request_id": str(row.get("request_id") or ""),
                "reviewer_receipt": receipt,
                # Set only by ``carried_reviewer_evidence``.
                "carried": bool(row.get("carried_from_request_id")),
            }
    return findings, counts


def _stored_dispositions_by_finding(
    finding_dispositions: Any,
) -> dict[tuple[str, str], str]:
    """Bound disposition rows keyed ``(reviewer_request_id, finding_id)``."""
    return {
        (
            str(row.get("reviewer_request_id") or ""),
            str(row.get("finding_id") or ""),
        ): str(row.get("disposition") or "")
        for row in finding_dispositions or ()
        if isinstance(row, Mapping)
    }


def _correctable_finding_refusal(
    finding_id: str,
    findings: Mapping[str, dict[str, Any]],
    counts: Mapping[str, int],
    stored_dispositions: Mapping[tuple[str, str], str],
    *,
    confirm_high_risk: bool,
) -> tuple[str, bool]:
    """Why one named reviewer finding may not be corrected, or ``("", implicit)``.

    THE correctability policy of ``manager_correction.finding_ids`` and of the
    hand promotion's ``finding_ids`` (NF-2026-03275): the finding must exist and
    be unique, not CRITICAL (NF-2026-01105), correctable under
    ``MANAGER_CORRECTABLE_LENS_SEVERITIES`` (NF-2026-02530) and not dismissed.
    ``implicit`` is True for an UNDISPOSED finding the naming confirms
    (NF-2026-02821); a carried reviewer's receipt is sealed to the predecessor
    request, so no confirmation of it can bind to this one and it is refused.
    """
    finding = findings.get(finding_id)
    if finding is None:
        return f"finding_not_found:{finding_id}"[:200], False
    if counts.get(finding_id, 0) != 1:
        return f"finding_id_ambiguous:{finding_id}"[:200], False
    if finding["severity"] in quality_evidence.NON_DISMISSABLE_SEVERITIES:
        return f"finding_blocking_severity:{finding_id}"[:200], False
    # A lens or severity the table lacks, an unknown requirement or a missing
    # confirm_high_risk all refuse by name.
    requirement = quality_evidence.MANAGER_CORRECTABLE_LENS_SEVERITIES.get(
        finding["lens"], {}
    ).get(finding["severity"])
    if not (
        requirement == quality_evidence.CORRECTION_REQUIRES_NOTHING
        or (
            requirement == quality_evidence.CORRECTION_REQUIRES_CONFIRM_HIGH_RISK
            and confirm_high_risk is True
        )
    ):
        return (
            _lens_not_correctable_reason(
                finding_id, finding["lens"], finding["severity"], requirement
            ),
            False,
        )
    stored = stored_dispositions.get((finding["reviewer_request_id"], finding_id))
    if stored is None:
        if finding["carried"]:
            return f"finding_requires_explicit_confirmation:{finding_id}"[:200], False
        return "", True
    if stored == "dismissed":
        return f"finding_dismissed:{finding_id}"[:200], False
    if stored != "confirmed":
        return f"finding_not_confirmed:{finding_id}"[:200], False
    return "", False


def record_implicit_confirmations(
    self: Any,
    correction_record: Mapping[str, Any],
    *,
    task_id: str,
    request_id: str,
    card: Mapping[str, Any],
    reviewers: list[dict[str, Any]],
    reviewer_request_ids: list[str] | None,
    finding_dispositions: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str]:
    """Confirm the undisposed findings a VALIDATED correction names (NF-2026-02821).

    Accept path only; a preview never calls it. Returns the dispositions the
    fold must read and ``""``, or an error that refuses the accept. The rows are
    read back through :func:`bound_finding_dispositions`, so a confirmation that
    is not bound to this candidate and receipt refuses here by name. Without an
    implicitly confirmed id nothing is written and the rows return unchanged.
    """
    from . import review_orchestrator

    ids = list(correction_record.get("implicitly_confirmed_finding_ids") or ())
    if not ids:
        return finding_dispositions, ""
    failed = "manager_correction_confirmation_failed"
    review_db = review_orchestrator.canonical_review_db(self)
    if review_db is None:
        return finding_dispositions, f"{failed}:{ids[0]}:review_storage_unavailable"[:500]
    findings, _counts = _correctable_findings(reviewers, reviewer_request_ids)
    candidate_sha256 = _disposition_candidate_sha256(card, task_id, request_id)
    result = review_orchestrator.ReviewOrchestrator(
        self, db_path=review_db
    ).confirm_corrected_findings(
        task_id=task_id,
        request_id=request_id,
        findings=[{**findings[finding_id], "finding_id": finding_id} for finding_id in ids],
        actor=str(correction_record.get("actor") or ""),
        candidate_sha256=candidate_sha256,
    )
    if result.get("ok") is not True:
        return finding_dispositions, (
            f"{failed}:{result.get('finding_id')}:{result.get('error')}"[:500]
        )
    rebound = bound_finding_dispositions(
        self,
        task_id,
        request_id,
        candidate_sha256=candidate_sha256,
        receipt_sha256_by_reviewer=_sealed_receipt_sha256(reviewers),
    )
    confirmed = {
        (str(row.get("reviewer_request_id") or ""), str(row.get("finding_id") or ""))
        for row in rebound
        if row.get("disposition") == "confirmed"
    }
    for finding_id in ids:
        if (findings[finding_id]["reviewer_request_id"], finding_id) not in confirmed:
            return finding_dispositions, f"{failed}:{finding_id}:not_bound"[:500]
    return rebound, ""


def validate_manager_correction(
    self: Any,
    correction: Any,
    *,
    card: Mapping[str, Any],
    workspace: Any,
    changed: list[str],
    reviewers: list[dict[str, Any]],
    reviewer_request_ids: list[str] | None,
    finding_dispositions: list[Mapping[str, Any]],
    core: Any,
    path_cls: Any,
    confirm_destructive_change: bool = False,
    confirm_high_risk: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, str], str]:
    """Decide one manager correction BEFORE any promotion or state change.

    Returns ``(record, corrected_texts, "")`` when the correction is valid and
    ``(None, {}, reason)`` otherwise, in which case the caller refuses with
    ``manager_correction_invalid:<reason>`` and changes nothing. Read-only
    throughout: the corrected bytes are RETURNED for the caller to write to the
    accept tree once every other cheap blocker has cleared, so a later refusal
    cannot leave a half-corrected tree behind.

    The ``record`` is this module's internal statement of the correction. Its
    ``patch_sha256``/``finding_ids``/``paths``/``candidate_path_hashes``/
    ``corrected_path_hashes``/``reason`` are the six fields
    ``accepted_outcome_receipt`` binds; ``schema_id`` and ``actor`` stay here,
    on the accept path, and are not part of the receipt identity.

    A named finding with NO stored disposition is admitted and listed under the
    record's ``implicitly_confirmed_finding_ids`` (NF-2026-02821); nothing is
    written here, :func:`record_implicit_confirmations` records it on the accept
    path only. A ``dismissed`` one is refused ``finding_dismissed:<id>``, and an
    undisposed one of a reviewer carried from the identical-bytes predecessor
    ``finding_requires_explicit_confirmation:<id>``.

    Each named reviewer finding must be unique, not dismissed, and correctable
    under ``quality_evidence.MANAGER_CORRECTABLE_LENS_SEVERITIES`` (NF-2026-02530),
    the one lens/severity policy this function alone enforces; a pair the table
    marks ``confirm_high_risk`` is admitted only when ``confirm_high_risk`` is
    True, and every other refusal is ``finding_lens_not_correctable:<id>:lens=
    <lens>:severity=<severity>:policy=<table id>[:requires=<argument>]``.
    NF-2026-01105: a HIGH correctness finding is correctable -- a correction
    admitted here is what lets ``_refinement_blockers`` lift that confirmed HIGH
    finding and lets ``record_accept_system_dispositions`` record it
    ``fixed_by_correction`` -- while a CRITICAL one (``NON_DISMISSABLE_SEVERITIES``)
    is still refused with ``finding_blocking_severity``.
    """
    if not isinstance(correction, Mapping):
        return None, {}, "not_an_object"
    unknown = sorted(set(correction) - MANAGER_CORRECTION_FIELDS)
    if unknown:
        return None, {}, ("unknown_field:" + ",".join(unknown))[:200]
    patch = correction.get("patch")
    raw_ids = correction.get("finding_ids")
    reason = correction.get("reason")
    if not isinstance(patch, str) or not patch.strip():
        return None, {}, "patch_empty"
    # NF-2026-02304: a valid ``manager_measured`` lets ``finding_ids`` be empty
    # or absent; it names no finding, so it lifts no reviewer blocker. Neither
    # a finding id nor a valid measurement still refuses ``finding_ids_empty``.
    measured_sha256 = ""
    if correction.get("manager_measured") is not None:
        measured_sha256, measured_reason = manager_measured_digest(
            correction.get("manager_measured")
        )
        if measured_reason:
            return None, {}, measured_reason
    if raw_ids is None and measured_sha256:
        raw_ids = []
    if (
        not isinstance(raw_ids, (list, tuple))
        or (not raw_ids and not measured_sha256)
        or any(not isinstance(value, str) or not value.strip() for value in raw_ids)
    ):
        return None, {}, "finding_ids_empty"
    if reason is not None and not isinstance(reason, str):
        return None, {}, "reason_invalid"
    actor, identity_reason = _verified_manager_identity(self, core, path_cls)
    if identity_reason:
        return None, {}, identity_reason
    from . import manager_card_amend

    amended, amendment_reason = manager_card_amend.correction_allowed_writes_amendment(
        correction.get("allowed_writes_amendment"),
        card=card,
        root=getattr(self, "repo", None),
    )
    if amendment_reason:
        return None, {}, amendment_reason

    findings, counts = _correctable_findings(reviewers, reviewer_request_ids)
    stored_dispositions = _stored_dispositions_by_finding(finding_dispositions)
    implicitly_confirmed: list[str] = []
    finding_ids = sorted({str(value) for value in raw_ids})
    # NF-2026-01845: on a validation_failed origin ``validation:<index>`` names
    # a declared-validation row that failed in the sealed evidence. On any
    # other origin such an id is an unknown finding, refused below as before.
    terminal_review = card.get("terminal_review")
    from_validation_failed = isinstance(terminal_review, Mapping) and (
        str(terminal_review.get("substatus") or "") == "validation_failed"
    )
    failed_rows = (
        failed_validation_rows(terminal_review) if from_validation_failed else ()
    )
    named_rows = 0
    manager_evidence: list[dict[str, str]] = []
    for finding_id in finding_ids:
        # NF-2026-01935: a manager-measured evidence file, on any substatus,
        # verified against the canonical repo (``self.repo``, which
        # ``_verified_manager_identity`` just bound to the manager route).
        if finding_id.startswith(MANAGER_EVIDENCE_ID_PREFIX):
            if not isinstance(reason, str) or not reason.strip():
                return (
                    None,
                    {},
                    f"manager_evidence_reason_required:{finding_id}"[:200],
                )
            entry, evidence_error = manager_evidence_entry(
                Path(str(self.repo)), finding_id
            )
            if evidence_error:
                return None, {}, f"{evidence_error}:{finding_id}"[:200]
            manager_evidence.append(entry)
            continue
        if from_validation_failed and finding_id.startswith(VALIDATION_ROW_ID_PREFIX):
            index_text = finding_id[len(VALIDATION_ROW_ID_PREFIX) :]
            if not (index_text.isascii() and index_text.isdigit()) or (
                int(index_text) not in failed_rows
            ):
                return (
                    None,
                    {},
                    f"{VALIDATION_ROW_NOT_FAILED_ERROR}{index_text}"[:200],
                )
            named_rows += 1
            continue
        # NF-2026-03275: the one correctability policy, shared with the hand
        # promotion gate (:func:`_correctable_finding_refusal`).
        refusal, is_implicit = _correctable_finding_refusal(
            finding_id,
            findings,
            counts,
            stored_dispositions,
            confirm_high_risk=confirm_high_risk,
        )
        if refusal:
            return None, {}, refusal
        if is_implicit:
            implicitly_confirmed.append(finding_id)

    own_allowed = [
        value for value in (card.get("allowed_writes") or []) if isinstance(value, str)
    ]
    allowed = list(own_allowed)
    # NF-2026-02241: the amended exact paths join the scope for THIS patch.
    allowed.extend(amended)
    amended_set = set(amended)
    in_candidate = set(changed)
    candidate_bytes: dict[str, bytes] = {}
    crlf_paths: set[str] = set()

    def _read_candidate(relative: str) -> str:
        # Scope is decided BEFORE the file is opened: a path outside the card's
        # own ``allowed_writes`` is one this accept must not read, let alone
        # promote, and saying so by name is what makes the refusal legible.
        if not in_allowed_writes(relative, allowed):
            raise ManagerCorrectionError(
                f"path_outside_allowed_writes:{relative}"[:200]
            )
        # A path the sealed candidate never changed is not in ``changed``, so it
        # would be corrected in the accept tree and then never promoted or
        # hash-verified. Refuse rather than promote half a correction, unless
        # the correction amends it in by exact path (NF-2026-02241): accept_review
        # then adds it to the promoted set, and its preimage is the CANONICAL
        # file that promotion will replace.
        outside_candidate = relative not in in_candidate
        if outside_candidate and relative not in amended_set:
            raise ManagerCorrectionError(f"path_not_in_candidate:{relative}"[:200])
        source = (
            Path(str(self.repo)) / relative if outside_candidate else workspace.path / relative
        )
        if source.is_symlink() or not source.is_file():
            raise ManagerCorrectionError(f"patch_target_missing:{relative}"[:200])
        if source.stat().st_size > MAX_MANAGER_CORRECTION_TARGET_BYTES:
            raise ManagerCorrectionError(f"patch_target_too_large:{relative}"[:200])
        try:
            raw = source.read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ManagerCorrectionError(
                f"patch_target_unreadable:{relative}"[:200]
            ) from exc
        if "\r\n" in text:
            # NF-2026-02572: a uniform-CRLF target (every "\n" preceded by
            # "\r") is matched LF-normalized and re-encoded after the hunks
            # apply; a file mixing endings has no single re-encoding, so it
            # refuses by name.
            if text.count("\r\n") != text.count("\n"):
                raise ManagerCorrectionError(
                    f"patch_target_line_endings_mixed:{relative}"[:200]
                )
            crlf_paths.add(relative)
            # The exact preimage stays the raw CRLF bytes.
            candidate_bytes[relative] = raw
            return text.replace("\r\n", "\n")
        # The exact preimage the hunks were verified against, so the candidate
        # digest below cannot come from a second, later read of the same file.
        candidate_bytes[relative] = raw
        return text

    def _read_created(relative: str) -> str:
        # NF-2026-01104: a created path must match the card's OWN
        # allowed_writes (an amendment admits existing canonical files only)
        # and exist in neither the candidate, the accept tree nor canonical.
        check_create_target(
            relative,
            allowed_writes=own_allowed,
            in_candidate=in_candidate,
            workspace_root=workspace.path,
            repo_root=Path(str(self.repo)),
        )
        candidate_bytes[relative] = b""
        return ""

    try:
        changes = corrected_candidate_changes(
            patch, _read_candidate, read_created=_read_created
        )
    except ManagerCorrectionError as exc:
        return None, {}, str(exc)[:200]
    # The hunks matched LF-normalized text; a uniform-CRLF target is written
    # back as the CRLF bytes it really has, so the digest below, the returned
    # texts, promotion and hash verification all see the same bytes.
    corrected_texts = {
        relative: (text.replace("\n", "\r\n") if relative in crlf_paths else text)
        for relative, text in changes.texts.items()
    }
    created = set(changes.created)
    deleted = set(changes.deleted)
    for relative in changes.deleted:
        # Only a sealed candidate path may be deleted, and only when the
        # manager confirmed the destructive change; otherwise nothing changes.
        if relative not in in_candidate:
            return None, {}, f"patch_delete_target_not_in_candidate:{relative}"[:200]
        if not confirm_destructive_change:
            return (
                None,
                {},
                f"patch_delete_requires_confirm_destructive_change:{relative}"[:200],
            )
    # Every amended path must be one this patch actually corrects: the
    # amendment widens scope for the patch, never for anything else.
    untouched = [relative for relative in amended if relative not in corrected_texts]
    if untouched:
        return None, {}, f"allowed_writes_amendment_path_untouched:{untouched[0]}"[:200]

    paths = sorted([*corrected_texts, *deleted])
    candidate_hashes: dict[str, str] = {}
    corrected_hashes: dict[str, str | None] = {}
    for relative in paths:
        before = candidate_bytes[relative]
        if relative in deleted:
            # A deleted path's corrected digest is ``None``: absent after.
            candidate_hashes[relative] = hashlib.sha256(before).hexdigest()
            corrected_hashes[relative] = None
            continue
        after = corrected_texts[relative].encode("utf-8")
        if before == after:
            return None, {}, f"patch_changes_nothing:{relative}"[:200]
        candidate_hashes[relative] = hashlib.sha256(before).hexdigest()
        corrected_hashes[relative] = hashlib.sha256(after).hexdigest()
    from . import host_validation_stage

    record: dict[str, Any] = {
        "schema_id": MANAGER_CORRECTION_SCHEMA_ID,
        # NF-2026-01159: the one definition the host stage keys its result on.
        "patch_sha256": host_validation_stage.manager_correction_digest(patch),
        "finding_ids": finding_ids,
        "paths": paths,
        "candidate_path_hashes": candidate_hashes,
        "corrected_path_hashes": corrected_hashes,
        "reason": str(reason or "")[:2000],
        "actor": actor,
    }
    if implicitly_confirmed:
        # NF-2026-02821: named only when present; the accept confirms these.
        record["implicitly_confirmed_finding_ids"] = implicitly_confirmed
    if measured_sha256:
        # NF-2026-02304: the manager's own measured failure, bound by digest.
        record["manager_measured_sha256"] = measured_sha256
    # NF-2026-01160: the origin is decided ONCE. A validation_failed candidate
    # whose only red is the quality gate has no ``validation:<index>`` row to
    # name, so a manager-measured correction (``manager_measured`` or
    # ``manager:`` evidence) of it carries the validation_failed origin too --
    # the origin both the accept fold and the task_engine guard admit. A
    # candidate with a failed declared row still needs that row named.
    if (from_validation_failed and named_rows) or (
        (measured_sha256 or manager_evidence)
        and quality_gate_only_failure(terminal_review)
    ):
        record["correction_origin"] = "validation_failed"
    if manager_evidence:
        record["manager_evidence"] = sorted(
            manager_evidence, key=lambda entry: (entry["path"], entry["sha256"])
        )
        if "correction_origin" not in record:
            record["correction_origin"] = MANAGER_GATE_EVIDENCE_ORIGIN
    if amended:
        # NF-2026-02241: the widened scope travels with the validated record
        # (the reply and the card history name it); the receipt identity still
        # binds every corrected path, amended or not, by its digests.
        record["allowed_writes_amendment"] = list(amended)
        outside = sorted(
            relative
            for relative in paths
            if relative not in in_candidate and relative not in created
        )
        if outside:
            from . import manager_card_amend

            record["paths_outside_candidate"] = outside
            # The canonical bytes each outside path was patched against, so the
            # accept tree re-checks them before seeding and promoting.
            record[manager_card_amend.CANONICAL_PREIMAGE_KEY] = {
                relative: candidate_hashes[relative] for relative in outside
            }
    # NF-2026-01104: named only when present, so a modify-only record is
    # exactly the record it always was.
    if changes.created:
        record[CREATED_PATHS_KEY] = list(changes.created)
    if changes.deleted:
        record[DELETED_PATHS_KEY] = list(changes.deleted)
    return record, corrected_texts, ""


def manager_correction_refusal_error(reason: str) -> str:
    """THE error ``accept_review`` refuses an invalid manager correction with.

    One definition, so ``accept_preview`` names exactly the error the accept
    would raise (NF-2026-01106): a ``VALIDATION_ROW_NOT_FAILED_ERROR`` reason
    passes through, every other one is ``manager_correction_invalid:<reason>``.
    """
    return (
        reason
        if reason.startswith(VALIDATION_ROW_NOT_FAILED_ERROR)
        else f"manager_correction_invalid:{reason}"
    )[:500]


# The validated record's fields a preview reports; never the corrected texts.
_PREVIEW_CORRECTION_FIELDS = (
    "patch_sha256",
    "finding_ids",
    "implicitly_confirmed_finding_ids",
    "paths",
    "candidate_path_hashes",
    "corrected_path_hashes",
    "correction_origin",
    "manager_measured_sha256",
    "allowed_writes_amendment",
    "paths_outside_candidate",
    "actor",
)


def preview_manager_correction(
    self: Any,
    correction: Any,
    *,
    card: Mapping[str, Any],
    request_id: str,
    evidence: Mapping[str, Any],
    changed: list[str],
    reviewers: list[dict[str, Any]],
    reviewer_request_ids: list[str] | None,
    finding_dispositions: list[Mapping[str, Any]],
    confirm_destructive_change: bool = False,
    confirm_high_risk: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Read-only: the verdict ``accept_review`` reaches on ``correction``.

    NF-2026-01106: the same :func:`validate_manager_correction` over the same
    sealed workspace, reviewers and bound dispositions, so an out-of-scope
    path, a stale hunk or a dismissed finding is named before a full accept
    is paid for. Returns ``(report, record)``; ``record`` is the validated
    correction for the preview fold, ``None`` when refused. Nothing is written
    -- the findings accept would confirm are only listed, under
    ``implicitly_confirmed_finding_ids`` (NF-2026-02821) -- and the corrected
    texts are never returned. Never raises.
    ``confirm_high_risk`` is the preview caller's own, handed on unchanged so
    the lens/severity policy (NF-2026-02530) decides exactly as accept would.
    """
    from . import process_launcher as _pl

    def _refused(error: str, reason: str) -> tuple[dict[str, Any], None]:
        return {"ok": False, "error": error[:500], "reason": reason[:200]}, None

    workspace_meta = evidence.get("workspace")
    if not isinstance(workspace_meta, dict):
        return _refused("evidence_workspace_missing", "evidence_workspace_missing")
    try:
        workspace = _pl.WorkerWorkspace.from_metadata(workspace_meta)
    except (KeyError, TypeError, ValueError) as exc:
        return _refused(f"evidence_workspace_invalid:{exc}", "evidence_workspace_invalid")
    if workspace.repo != self.repo or workspace.request_id != request_id:
        return _refused("workspace_identity_mismatch", "workspace_identity_mismatch")
    try:
        record, _corrected_texts, reason = validate_manager_correction(
            self,
            correction,
            card=card,
            workspace=workspace,
            changed=list(changed),
            reviewers=reviewers,
            reviewer_request_ids=reviewer_request_ids,
            finding_dispositions=finding_dispositions,
            core=_pl.core,
            path_cls=_pl.Path,
            confirm_destructive_change=confirm_destructive_change,
            confirm_high_risk=confirm_high_risk,
        )
    except Exception as exc:  # noqa: BLE001 -- a preview never raises at a manager
        unevaluated = f"manager_correction_unevaluated:{type(exc).__name__}"
        return _refused(unevaluated, unevaluated)
    if record is None:
        return _refused(manager_correction_refusal_error(reason), reason)
    report = {"ok": True, "error": "", "reason": ""}
    report.update(
        {key: record[key] for key in _PREVIEW_CORRECTION_FIELDS if key in record}
    )
    return report, record


def _restore_correction_originals(
    workspace: _WorkerWorkspaceT, originals: Mapping[str, bytes]
) -> list[str]:
    """Write back the pre-correction bytes for every corrected path.

    Called on every exit from ``accept_review`` that does not promote after
    the corrected bytes were already written into the retained worktree
    (NF-2026-01469): a correction applied but never accepted must not leave
    the worktree ahead of what the next operation expects. Every path is
    attempted even when an earlier one fails; the relative paths that could
    not be restored are returned (empty list means all restored).
    """
    failed: list[str] = []
    is_seeded = getattr(originals, "is_seeded", None)
    for relative, original in originals.items():
        target = workspace.path / relative
        if is_seeded is not None and is_seeded(target):
            # NF-2026-02241: seeded only for the correction; removed below.
            continue
        try:
            target.write_bytes(original)
        except OSError:
            failed.append(relative)
    remove_seeded = getattr(originals, "remove_seeded", None)
    if remove_seeded is not None:
        failed.extend(remove_seeded(workspace.path))
    return failed


def _reply_with_correction_restored(
    workspace: Any, originals: dict[str, bytes], reply: dict[str, Any]
) -> dict[str, Any]:
    """``reply`` after restoring correction bytes, naming any path that could not be."""
    if originals:
        failed = _restore_correction_originals(workspace, originals)
        if failed:
            reply["correction_restore_failed"] = sorted(failed)[:20]
    return reply


class _CorrectionRestoreGuard:
    """The ONE restore of a manager correction on a non-promoting accept exit.

    NF-2026-02543: ``accept_review`` holds it as the innermost item of its
    lock ``with``, arms it with the retained workspace and the
    ``CorrectionOriginals`` before anything is seeded or written, and disarms it
    only once the accept landed. Every other exit -- a typed refusal, a gate
    refusal, ``promotion_busy`` or any exception -- unwinds through
    ``__exit__``, which runs :func:`_restore_correction_originals` while the
    request and promotion locks are still held. The restore is idempotent, so
    the per-exit calls that name ``correction_restore_failed`` in a reply stay
    correct; paths this final restore could not write are kept in ``failed``
    and never dropped silently: they ride a propagating exception as a note,
    else go to stderr. It never suppresses an exception.
    """

    def __init__(self) -> None:
        self._workspace: Any = None
        self._originals: Mapping[str, bytes] | None = None
        self.failed: list[str] = []
        # NF-2026-02799: the on-disk correction journal written before the
        # first corrected byte; deleted on disarm and after a clean restore,
        # kept when a restore failed so a later verification can finish it.
        self.journal: Any = None
        # NF-2026-02831: a detached job's own copy, in its job directory.
        self.job_journal: Any = None

    def arm(self, workspace: Any, originals: Mapping[str, bytes]) -> None:
        self._workspace = workspace
        self._originals = originals

    def disarm(self) -> None:
        self._originals = None
        self._discard_journal()

    def _discard_journal(self) -> None:
        journals = (self.journal, self.job_journal)
        self.journal = self.job_journal = None
        for journal in journals:
            if journal is not None:
                from . import process_launcher_ext4

                process_launcher_ext4.discard_journal(journal)

    def __enter__(self) -> _CorrectionRestoreGuard:
        return self

    def __exit__(self, _exc_type: object, exc: object, _tb: object) -> None:
        originals, self._originals = self._originals, None
        if originals and self._workspace is not None:
            self.failed = _restore_correction_originals(self._workspace, originals)
            if self.failed:
                note = "correction_restore_failed:" + ",".join(sorted(self.failed))[:200]
                if isinstance(exc, BaseException):
                    exc.add_note(note)
                else:
                    print(f"aiworkhub accept_review: {note}", file=sys.stderr)
        if not self.failed:
            self._discard_journal()


def correction_journal_dirs(
    job_directory: Path, process_dir: Path | str | None, request_id: str
) -> list[Path]:
    """THE directories holding ``request_id``'s correction journal, job directory first.

    NF-2026-03012: the one predicate of "a correction is left to undo", shared by
    the start path's gate (``accept_job.restore_before_start``) and the restore
    itself. ``process_dir`` None is skipped. An id ``journal_path`` refuses can
    never have had a journal written, so it has none.
    """
    from . import process_launcher_ext4 as _journal

    roots = [Path(job_directory)]
    if process_dir is not None:
        roots.append(Path(process_dir))
    try:
        return [root for root in roots if _journal.journal_path(root, request_id).is_file()]
    except _journal.CorrectionJournalError:
        return []


def restore_orphaned_correction(
    self: Any, task_id: str, request_id: str, job_directory: Path
) -> str:
    """Undo a killed detached accept's correction; ``""`` when nothing is left to undo.

    NF-2026-02831, NF-2026-03012: called by every start of a detached job, once
    no live runner holds it. The journal of its
    job directory is tried first, then the review-workspace verification's copy
    in the process dir. The sealed hashes must hold again before either is
    deleted; a named reason leaves both, and the caller then starts nothing.
    Without a journal no corrected byte was written. The request lock is the one
    an accept holds while it corrects, so a live accept's bytes are never undone.
    """
    from . import process_launcher as _pl
    from . import process_launcher_ext4 as _journal

    directories = correction_journal_dirs(job_directory, self.process_dir, request_id)
    if not directories:
        return ""
    # Asked before the lock too: a live accept holds it for its whole validation,
    # and the start that called this must not wait that out.
    if accept_in_flight(self, task_id, request_id) is not None:
        return "accept_in_flight"
    with self._request_lock(request_id):
        if accept_in_flight(self, task_id, request_id) is not None:
            return "accept_in_flight"
        card = _pl._parse_card(self._show_task(task_id), task_id)
        evidence = (card.get("terminal_review") or {}).get("evidence") or {}
        sealed = evidence.get("changed_path_hashes")
        if not isinstance(sealed, dict) or not sealed:
            return "evidence_changed_hashes_missing"
        reason = ""
        try:
            workspace = _pl.WorkerWorkspace.from_metadata(evidence["workspace"])
            if workspace.repo != self.repo or workspace.request_id != request_id:
                return "workspace_identity_mismatch"
            for directory in directories:
                reason = _restore_from_journal(
                    directory, request_id, Path(workspace.path), sealed, Path(self.repo)
                )
                if not reason:
                    break
        except (OSError, ValueError, TypeError, KeyError) as exc:
            return f"correction_journal_unusable:{type(exc).__name__}"
        if not reason:
            for directory in directories:
                _journal.discard_request_journal(directory, request_id)
        return reason


def _restore_from_journal(
    directory: Path, request_id: str, root: Path, sealed: Mapping[str, Any], repo: Path
) -> str:
    """Put ``root`` back to its pre-correction state from one journal; else the reason.

    Compared are the sealed paths AND every path the journal names: an amended
    or created path is outside the sealed hashes, so a kill that only reached
    such a path would otherwise read as nothing to restore.
    """
    from . import manager_card_amend
    from . import process_launcher_ext4 as _journal

    loaded = _journal._load(_journal.journal_path(directory, request_id), request_id, root)
    if loaded is None:
        return "correction_journal_missing"
    entries, created = loaded
    for relative in created:
        # Seeded, but killed before its corrected bytes: still canonical's copy.
        seeded, canonical = root / relative, repo / relative
        if relative in entries and seeded.is_file() and canonical.is_file():
            if seeded.read_bytes() == canonical.read_bytes():
                seeded.unlink()
    expected = {**{key: pre_sha for key, (_, pre_sha, _) in entries.items()}, **sealed}
    observed = _journal._hashes(root, list(expected))
    if observed != expected:
        restored, reason = _journal.recover_interrupted_correction(
            directory, request_id, root, expected, observed
        )
        return "" if restored else reason
    manager_card_amend.remove_created_paths([root / relative for relative in created])
    return ""


def sealed_correction_candidate(evidence: Mapping[str, Any]) -> list[str]:
    """THE sealed candidate set a manager correction is decided against.

    NF-2026-02543: the finalizer's sealed ``changed_paths`` together with the
    keys of its ``changed_path_hashes`` -- never live ``enforce_scope`` output,
    which a retained worktree left holding an amended path's bytes would widen.
    ``accept_preview`` and ``accept_review`` both pass this, so the same patch
    gets the same verdict on both surfaces. An absent or malformed field adds
    nothing, so every path outside the set still needs an amendment or a create.
    """
    raw_paths = evidence.get("changed_paths")
    paths = {
        str(value)
        for value in (raw_paths if isinstance(raw_paths, (list, tuple)) else ())
    }
    hashes = evidence.get("changed_path_hashes")
    if isinstance(hashes, Mapping):
        paths.update(str(key) for key in hashes)
    return sorted(paths)


# NF-2026-02026: how many bounded promotion-lock waits an accept makes once its
# validation has finished. Each wait is one advisory-lock bound (20 s), so this
# is about ten minutes: long enough to outlast a holder re-validating under the
# lock, because giving up here throws away minutes of finished validation.
_PROMOTION_LOCK_WAIT_ATTEMPTS = 30


def _canonical_head_oid(repo: Path) -> str | None:
    """Canonical ``HEAD``, or ``None`` when ``repo`` is not a git checkout at all."""
    from . import worker_workspace

    if not (Path(repo) / ".git").exists():
        return None
    head = worker_workspace._run(["git", "rev-parse", "HEAD"], cwd=repo)
    if head.returncode != 0:
        raise worker_workspace.WorkspaceError(
            "canonical_head_unreadable:" + head.stderr[:300]
        )
    return head.stdout.strip()


def _canonical_path_hash(repo: Path, relative: str) -> object:
    """``relative``'s content hash; an unreadable path hashes to a value equal to nothing."""
    from . import worker_workspace

    try:
        return worker_workspace._hash_path(Path(repo) / relative)
    except (OSError, worker_workspace.WorkspaceError):
        return object()


def _canonical_delta_hashes(repo: Path) -> dict[str, object]:
    """The content hash of every path the live canonical tree differs from ``HEAD`` on."""
    from . import worker_workspace

    if not (Path(repo) / ".git").exists():
        return {}
    return {
        relative: _canonical_path_hash(repo, relative)
        for relative in worker_workspace._canonical_worktree_delta_paths(Path(repo))
    }


def _canonical_drift_paths(
    repo: Path, *, pinned_head: str | None, pinned_delta: Mapping[str, object]
) -> set[str] | None:
    """Paths whose canonical bytes moved since the pin; ``None`` when that is unknowable.

    A path the validated tree already held with these exact bytes did not move:
    a peer's promotion that was dirty at the pin and has since been committed
    changes ``HEAD`` without changing what was validated.
    """
    from . import worker_workspace

    head = _canonical_head_oid(repo)
    if head is None:
        return set()
    committed: set[str] = set()
    if pinned_head != head:
        if not pinned_head:
            return None
        diff = worker_workspace._run(
            ["git", "diff", "--name-only", "--no-renames", "-z", pinned_head, head, "--"],
            cwd=repo,
        )
        if diff.returncode != 0:
            return None
        committed = {value for value in diff.stdout.split("\x00") if value}
    current_delta = _canonical_delta_hashes(repo)
    return {
        relative
        for relative in committed | set(pinned_delta) | set(current_delta)
        if relative not in pinned_delta
        or (
            current_delta[relative]
            if relative in current_delta
            else _canonical_path_hash(repo, relative)
        )
        != pinned_delta[relative]
    }


def _validation_neighbourhood_touched(
    drift: set[str],
    *,
    changed: Sequence[str],
    neighbour_tests: Sequence[str],
    immutable_inputs: Sequence[str],
    declared_commands: Sequence[str],
) -> bool:
    """Whether a moved path is one this candidate's validation depends on.

    A command that cannot be tokenised has no knowable test paths, so any drift
    counts against it.
    """
    from . import card_contract_advice

    if not drift:
        return False
    try:
        declared_paths = card_contract_advice._command_names(
            command for command in declared_commands if isinstance(command, str)
        )
    except (TypeError, ValueError):
        return True
    entries = [*changed, *neighbour_tests, *immutable_inputs, *declared_paths]
    return any(card_contract_advice._covers(entries, path) for path in drift)


def _finalizer_validation_reuse(
    terminal_review: Mapping[str, Any],
    *,
    correction_record: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """The finalizer's recorded combined-tree run, or ``None`` when unusable.

    A manager correction changes the validated bytes, so the record never stands
    in for it: every declared row runs again.
    """
    if correction_record is not None:
        return None
    evidence = terminal_review.get("evidence")
    if not isinstance(evidence, Mapping):
        return None
    rows = evidence.get("validation")
    gate = evidence.get("quality_gate")
    snapshot = gate.get("full_validation_snapshot") if isinstance(gate, Mapping) else None
    if (
        not isinstance(rows, (list, tuple))
        or not rows
        or not isinstance(snapshot, Mapping)
        or not isinstance(snapshot.get("tree_identity_sha256"), str)
    ):
        return None
    return {"full_validation_snapshot": snapshot, "validations": rows}


def _dirty_at_seed_refusal(
    workspace: _WorkerWorkspaceT, changed: Any
) -> dict[str, Any] | None:
    """The promote-time dirty-at-seed refusal, decided before validation.

    NF-2026-01038: runs the single owner ``refuse_dirty_at_seed`` on the
    candidate's changed paths and maps its ``WorkspaceError`` to the same
    ``promotion_conflict_reply`` the promote-time refusal returns.  ``None``
    means no changed path is refused.
    """
    from .dirty_canonical_seed import DIRTY_AT_SEED_CODE, refuse_dirty_at_seed
    from .promotion_conflict_detail import promotion_conflict_reply
    from .worker_workspace import WorkspaceError

    # The seed-time record is a tuple of paths (``WorkerWorkspace``); a
    # workspace without one recorded nothing dirty, exactly as promote reads it.
    if not isinstance(getattr(workspace, "dirty_at_seed", ()), (tuple, list)):
        return None
    try:
        refuse_dirty_at_seed(workspace, sorted(set(changed)))
    except WorkspaceError as exc:
        reason = str(exc)
        if not reason.startswith(DIRTY_AT_SEED_CODE):
            raise
        reply = promotion_conflict_reply(reason)
        if reply is None:
            return {"error": reason[:500], "error_class": "promotion_conflict"}
        return dict(reply)
    return None


def _promotion_conflict_refusal(
    workspace: _WorkerWorkspaceT, changed: Any
) -> dict[str, Any] | None:
    """The promote-time parent-drift and merge-conflict refusal, before validation.

    NF-2026-03020: ``promotion_merge.refuse_promotion_conflicts`` runs the same
    pre-write decision promotion makes (``promote``'s preflight, behind the
    three-way merge dry run for a workspace with recorded parent blobs) and its
    ``WorkspaceError`` maps to the same ``promotion_conflict_reply`` the
    promote-time refusal returns.  Any other error propagates, exactly as it
    does from promotion.  Only a real ``WorkerWorkspace`` carries the recorded
    baselines that decision reads; any other object leaves the decision to
    promotion, which still runs it under the lock.  ``None`` means no refusal.
    """
    from .promotion_conflict_detail import promotion_conflict_reply
    from .promotion_merge import refuse_promotion_conflicts
    from .worker_workspace import WorkerWorkspace, WorkspaceError

    if not isinstance(workspace, WorkerWorkspace):
        return None
    try:
        refuse_promotion_conflicts(workspace, changed)
    except WorkspaceError as exc:
        reply = promotion_conflict_reply(str(exc))
        if reply is None:
            raise
        return dict(reply)
    return None


def _union_validations_once(
    workspace: _WorkerWorkspaceT,
    card: Mapping[str, Any],
    route_metadata: Mapping[str, Any],
    changed: Any,
    **kwargs: Any,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Declared validations for the union, run at most once per accept.

    Resolves the route seam off the live ``process_launcher`` module so a
    patched ``_validation_route_kwargs`` is honoured (NF-2026-01317).
    """
    from . import process_launcher as _pl
    from . import process_launcher_validation as _validation

    return _validation.run_union_validations_once(
        workspace,
        card,
        route_metadata,
        changed,
        route_resolver=_pl._validation_route_kwargs,
        **kwargs,
    )


def _blind_reviewer_lenses(
    reviewers: list[dict[str, Any]],
    finding_dispositions: list[Mapping[str, Any]] | None = None,
    candidate_changed_path_hashes: Mapping[str, Any] | None = None,
    other_candidate_digests: Mapping[str, Any] | None = None,
) -> set[str]:
    """Lenses whose ALREADY-SEALED reports show that nothing inspected them.

    Literally ``quality_evidence.blind_reviewer_lenses`` -- the classifier
    :func:`quality_evidence.fold_quality_verdict` decides acceptance with -- over
    the very receipts the accept path would read. Sharing the function, rather
    than restating the rule, is the whole point: a second hand-written copy of
    "what counts as blind" is how a preview starts promising an acceptance the
    gate then refuses. ``finding_dispositions`` are the ALREADY-bound manager
    receipts, handed to that same function so a dismissed process_limit finding
    stops counting here exactly where the fold stops counting it (NF-2026-01762).

    Only ``receipt.report`` is consulted, and that receipt was verified and
    sealed by the server: nothing here re-verifies anything, and no report a
    model, worker or manager supplied can reach this function.
    """
    return set(
        blind_reviewer_lens_missing_paths(
            reviewers,
            finding_dispositions,
            candidate_changed_path_hashes,
            other_candidate_digests,
        )
    )


def blind_reviewer_lens_missing_paths(
    reviewers: list[dict[str, Any]],
    finding_dispositions: list[Mapping[str, Any]] | None = None,
    candidate_changed_path_hashes: Mapping[str, Any] | None = None,
    other_candidate_digests: Mapping[str, Any] | None = None,
) -> dict[str, list[str]]:
    """Each blind lens -> the candidate paths no report of it bound (NF-2026-01068).

    The keys are exactly :func:`_blind_reviewer_lenses` (the fold's own
    ``quality_evidence.blind_reviewer_lenses``); the values come from
    ``quality_evidence.blind_lens_missing_paths`` and are empty for a lens
    blind for another reason (process_limit only, constant report).
    """
    return {
        lens: list(entry["missing_paths"])
        for lens, entry in blind_reviewer_lens_evidence(
            reviewers,
            finding_dispositions,
            candidate_changed_path_hashes,
            other_candidate_digests,
        ).items()
    }


# NF-2026-01172: the reviewer listed the packet's own candidate hashes in
# ``inspected_files`` while the hub measured no candidate read for its request.
BLIND_REASON_DETAIL_INSPECTED_WITHOUT_MEASURED_READ = (
    "inspected_files_listed_without_measured_read"
)


def blind_reviewer_lens_evidence(
    reviewers: list[dict[str, Any]],
    finding_dispositions: list[Mapping[str, Any]] | None = None,
    candidate_changed_path_hashes: Mapping[str, Any] | None = None,
    other_candidate_digests: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Each blind lens -> ``missing_paths``, ``reasons`` and an optional ``reason_detail``.

    ONE computation (NF-2026-01172): the lens set and its reasons are
    ``quality_evidence.blind_reviewer_lens_reasons`` -- whose keys ARE
    ``quality_evidence.blind_reviewer_lenses`` -- over exactly the inputs the
    fold uses, so naming a reason can never add or drop a blind lens.
    ``reason_detail`` is set when an overlay-unreachable report of the lens
    nonetheless lists ``inspected_files`` whose hashes match the candidate.
    """
    # NF-2026-02308: the hub-measured set, stamped onto the reports by id, so the
    # preview predicts the fold's refusal for a reviewer that never read the
    # candidate exactly where the fold makes it.
    reports, unreachable = reviewer_hub_inspection.blind_inputs(reviewers)
    hashes = (
        dict(candidate_changed_path_hashes) or None
        if isinstance(candidate_changed_path_hashes, Mapping)
        else None
    )
    reasons_by_lens = quality_evidence.blind_reviewer_lens_reasons(
        reports,
        dismissed_by_finding=quality_evidence.dismissed_finding_receipts(
            finding_dispositions
        ),
        **({"overlay_unreachable_reviewers": unreachable} if unreachable else {}),
        # NF-2026-01061: the candidate binding the fold applies (NF-2026-01056),
        # so a report with findings and no matching ``inspected_files`` is
        # predicted blind here exactly where ``fold_quality_verdict`` blinds it.
        candidate_changed_path_hashes=hashes,
        # ...and the cross-candidate digest rule beside it: a report
        # byte-identical to one its provider sealed for ANOTHER candidate is
        # blind in the fold, so the preview must say so too.
        other_candidate_digests=(
            other_candidate_digests
            if isinstance(other_candidate_digests, Mapping)
            else None
        ),
    )
    missing = _blind_lens_missing_paths(reports, hashes)
    overlay_reason = (
        f"{quality_evidence.REVIEWER_BLIND_COULD_NOT_INSPECT}:"
        f"{quality_evidence.BLIND_BRANCH_OVERLAY_UNREACHABLE}"
    )
    evidence: dict[str, dict[str, Any]] = {}
    for lens in sorted(reasons_by_lens):
        reasons = reasons_by_lens[lens]
        entry: dict[str, Any] = {
            "missing_paths": list(missing.get(lens, ())),
            "reasons": list(reasons),
        }
        if overlay_reason in reasons and any(
            report.get("lens") == lens
            and report.get(reviewer_hub_inspection.REVIEWER_REQUEST_ID_KEY)
            in unreachable
            and quality_evidence.inspected_hashes_match_candidate(report, hashes)
            for report in reports
        ):
            entry["reason_detail"] = BLIND_REASON_DETAIL_INSPECTED_WITHOUT_MEASURED_READ
        evidence[lens] = entry
    return evidence


def sealed_reviewer_binding_hashes(
    stored_hashes: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """NF-2026-01065: THE candidate hashes every reviewer report is bound to.

    The sealed candidate's own ``changed_path_hashes`` -- the bytes the
    reviewers were handed and inspected -- copied once, before a manager
    correction writes a byte, and handed to every reviewer fold of one accept
    (the accept fold, the combined-tree sub-gate and the authoritative gate).

    A correction never enters this binding: its ``corrected_path_hashes`` are
    proven by ``verify_manager_correction_candidate`` and the declared
    validation, exactly as before. Binding a report to bytes it could not have
    read would turn every sighted reviewer of the sealed candidate blind, and a
    report that did not inspect the sealed candidate stays unbound here exactly
    as it always was. ``None`` (no binding) for an empty or non-mapping input.
    """
    if not isinstance(stored_hashes, Mapping) or not stored_hashes:
        return None
    return dict(stored_hashes)


#: NF-2026-01065: blind reasons a SEALED report shows against the SEALED
#: candidate by itself. Nothing the accept tree computes can change them, so a
#: lens blind only for these is refused before any tree or test is paid for.
SEALED_BINDING_BLIND_REASONS = frozenset(
    {REVIEWER_BLIND_UNBOUND_TO_CANDIDATE, REVIEWER_BLIND_CONSTANT_ACROSS_CANDIDATES}
)


def sealed_binding_blind_lenses(
    classifier_owner: Any,
    reviewers: list[dict[str, Any]],
    reviewer_request_ids: list[str] | None,
    finding_dispositions: list[Mapping[str, Any]] | None = None,
    candidate_changed_path_hashes: Mapping[str, Any] | None = None,
) -> list[str]:
    """Lenses the reviewer gate WILL refuse for a sealed-binding reason only.

    NF-2026-01065: decided from the selected, usable reviewers' sealed reports
    (:func:`select_accept_reviewer_set`, the set every fold reads) against
    :func:`sealed_reviewer_binding_hashes`, with ``blind_reviewer_lens_reasons``
    of ``classifier_owner`` -- the ``quality_evidence`` module the accept's own
    gate runs with, so this predicts that gate's refusal and never a second
    rule. A lens with any reason outside :data:`SEALED_BINDING_BLIND_REASONS`
    (a ``process_limit`` report, a hub-measured unread report) is left to the
    gate, whose supplemental round may still answer it. An owner without the
    classifier, or no sealed hashes, decides nothing here; the full gate still
    runs later, so this can only refuse EARLIER, never accept.
    """
    reasons_of = getattr(classifier_owner, "blind_reviewer_lens_reasons", None)
    hashes = sealed_reviewer_binding_hashes(candidate_changed_path_hashes)
    if not callable(reasons_of) or hashes is None:
        return []
    rows = [
        row
        for row in select_accept_reviewer_set(reviewers, reviewer_request_ids)["rows"]
        if row.get("usable")
    ]
    reports, unreachable = reviewer_hub_inspection.blind_inputs(rows)
    reasons = reasons_of(
        reports,
        dismissed_by_finding=_dismissed_finding_receipts(finding_dispositions),
        overlay_unreachable_reviewers=unreachable,
        candidate_changed_path_hashes=hashes,
    )
    return sorted(
        str(lens)
        for lens, why in reasons.items()
        if why and set(why) <= SEALED_BINDING_BLIND_REASONS
    )


def accepted_reviewer_sealed_inputs(
    accepted_evidence: Mapping[str, Any] | None,
    receipt: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """The sealed packet and candidate key of one ACCEPTED reviewer's receipt.

    NF-2026-01065: an accepted reviewer's card still names the packet it was
    sealed against (``quality_review.packet_path`` under its retained home);
    :func:`retained_sealed_packet` recovers it only when it hashes to the
    verified receipt's ``packet_sha256``, else ``None``. The candidate key is
    the receipt's own sealed target (:func:`_receipt_candidate_key`), the key
    ``accept_reviewer_verdict`` already excludes from the constant-report
    comparison -- so accept and preview compare the same reports.
    """
    evidence = accepted_evidence if isinstance(accepted_evidence, Mapping) else {}
    packet = retained_sealed_packet(
        evidence.get("quality_review"), evidence.get("workspace"), receipt
    )
    return packet, _receipt_candidate_key(receipt)


# ---------------------------------------------------------------------------
# Supplemental inspection, on the production accept path.
#
# A reviewer that returns nothing but ``process_limit`` findings has told us it
# could not READ its packet.  Until now the only thing that could happen next
# was a manager noticing ``reviewer_could_not_inspect`` in a blocker list and
# launching a reviewer by hand -- or, worse, sending the candidate back through
# the implementation worker, whose bytes were never in question.
#
# The three helpers below make the proportionate answer mechanical: recover the
# exact packet the blind reviewer was sealed against, count how many re-reads
# this lens has already had, and execute the ONE bounded round the gate's own
# plan authorized.  None of them can accept anything: every failure path here
# leaves the acceptance exactly as blocked as it already was.
# ---------------------------------------------------------------------------
SUPPLEMENTAL_REVIEW_SCHEMA_ID = "aiworkhub.accept_supplemental_review.v1"

# The reviewer packet cap the worker MCP surface already enforces when it hands
# the packet to a reviewer. Re-stated here because this read is a SECOND reader
# of the same file and must not become the one unbounded path to it.
MAX_SEALED_PACKET_BYTES = 8 * 1024 * 1024


def sealed_review_packet(
    metadata: Mapping[str, Any],
    workspace: Any,
    receipt: Mapping[str, Any],
) -> dict[str, Any] | None:
    """The exact packet THIS reviewer was sealed against, or ``None``.

    Three independent facts have to line up before a packet is returned, and
    each one is checked here rather than assumed from the one before it: the
    file lives inside the reviewer's own home, its body hashes to its own
    ``packet_sha256``, and that digest is the one the already-verified receipt
    is bound to. A packet that fails any of them is not this reviewer's packet.

    Fail-closed by construction, and cheaply so: ``None`` can only REMOVE the
    supplemental round the gate would otherwise plan. There is no return value
    of this function that satisfies a lens, clears a blocker or weakens
    ``reviewer_could_not_inspect``.
    """

    import json as _json
    from pathlib import Path as _Path

    from . import quality_reviewer

    binding = metadata.get("quality_review") if isinstance(metadata, Mapping) else None
    if not isinstance(binding, Mapping) or not isinstance(receipt, Mapping):
        return None
    raw_path = binding.get("packet_path")
    if not isinstance(raw_path, str) or not raw_path:
        return None
    try:
        packet_path = _Path(raw_path).resolve()
        packet_path.relative_to(_Path(workspace.home).resolve())
        if packet_path.is_symlink() or not packet_path.is_file():
            return None
        if packet_path.stat().st_size > MAX_SEALED_PACKET_BYTES:
            return None
        packet = _json.loads(packet_path.read_text(encoding="utf-8"))
    except (AttributeError, OSError, TypeError, ValueError):
        # ValueError covers both the outside-home ``relative_to`` refusal and
        # every decode failure (JSONDecodeError/UnicodeDecodeError subclass it).
        return None
    if not isinstance(packet, dict):
        return None
    sealed = str(packet.get("packet_sha256") or "")
    if not sealed or sealed != str(receipt.get("packet_sha256") or ""):
        return None
    body = {key: value for key, value in packet.items() if key != "packet_sha256"}
    if quality_reviewer._canonical_digest(body) != sealed:
        return None
    return packet


def supplemental_rounds_completed(
    reviewers: list[dict[str, Any]],
) -> dict[str, int]:
    """How many re-reads each lens has already had, counted from the store.

    The first reviewer for a lens is the review itself; every additional bound
    reviewer task for that same lens is a round that already EXISTS. Counting
    them off the reviewer children -- the same rows the accept fold reads --
    means the bound needs no new durable state and cannot drift from what the
    store actually shows.

    "Exists" rather than "finished" is deliberate and errs toward refusing: a
    second reviewer for a lens that is still running already consumed the
    round, and launching another beside it would spend the bound twice on the
    same question.
    """

    counts: dict[str, int] = {}
    for row in reviewers:
        lens = str(row.get("lens") or "")
        if lens:
            counts[lens] = counts.get(lens, 0) + 1
    return {lens: max(0, count - 1) for lens, count in counts.items()}


def supplemental_rounds_exhausted(reviewers: list[dict[str, Any]]) -> set[str]:
    """NF-2026-02667: lenses whose one bounded re-read already exists.

    ``quality_reviewer.plan_supplemental_inspection`` refuses such a lens a round
    (``attempt_limit_reached``) whatever its packet says, so a blind-lens refusal
    of it is certain before the combined tree and the neighbour stage: the same
    count (:func:`supplemental_rounds_completed`) against the same bound.
    """
    from . import quality_reviewer

    bound = quality_reviewer.MAX_SUPPLEMENTAL_INSPECTION_ROUNDS
    return {
        lens
        for lens, completed in supplemental_rounds_completed(reviewers).items()
        if completed >= bound
    }


def correction_clearable_blind_lenses(
    reviewers: list[dict[str, Any]],
    reviewer_request_ids: list[str] | None,
    gate_check_ids: frozenset[str],
) -> frozenset[str]:
    """NF-2026-01189: lenses a correction's repaired gate check MAY still clear.

    A lens whose selected, usable report has every finding a ``process_limit``
    one citing a check in ``gate_check_ids``
    (``quality_evidence.report_correction_cleared_checks``, the one rule the
    gate's fold reads too). It decides nothing: it only keeps
    :func:`certain_blind_refusal` from calling that lens' refusal certain
    before the gate has measured the check green, so it can only make the
    accept skip LESS. Empty for no ids.
    """
    if not gate_check_ids:
        return frozenset()
    rows = [
        row
        for row in select_accept_reviewer_set(reviewers, reviewer_request_ids)["rows"]
        if row.get("usable")
    ]
    reports, _unreachable = reviewer_hub_inspection.blind_inputs(rows)
    return frozenset(
        str(report["lens"])
        for report in reports
        if isinstance(report, Mapping)
        and isinstance(report.get("lens"), str)
        and quality_evidence.report_correction_cleared_checks(report, gate_check_ids)
    )


def certain_blind_refusal(
    blockers: list[Mapping[str, Any]],
    reviewers: list[dict[str, Any]],
    exempt_lenses: frozenset[str] = frozenset(),
) -> str:
    """NF-2026-02667: the fold's error for a blind lens with no round left, else ``""``.

    The accept fold's ``reviewer_could_not_inspect`` blocker of a lens
    :func:`supplemental_rounds_exhausted` names: the gate refuses it with no
    round to launch, so the neighbour stage before that refusal buys nothing.
    NF-2026-01189: a lens in ``exempt_lenses``
    (:func:`correction_clearable_blind_lenses`) is never certain.
    """
    exhausted = supplemental_rounds_exhausted(reviewers) - exempt_lenses
    for blocker in blockers:
        if blocker.get("kind") == "reviewer_could_not_inspect" and blocker.get(
            "lens"
        ) in exhausted:
            return str(blocker.get("error") or f"reviewer_could_not_inspect:{blocker['lens']}")
    return ""


def _reviewer_launch_route(self, reviewer: Mapping[str, Any]) -> dict[str, str]:
    """The runner/adapter the blind reviewer itself ran on.

    A supplemental round is the same lens on the same route reading the same
    packet: nothing about the review is re-planned, only re-read. An identity
    this cannot recover returns ``{}``, which refuses the round rather than
    guessing a provider.
    """

    request_id = str(reviewer.get("request_id") or "")
    if not request_id:
        return {}
    try:
        events = self._request_events(request_id)
    except Exception:  # noqa: BLE001 -- an unreadable ledger launches nothing
        return {}
    event = _latest_request_identity_event(
        [row for row in (events or []) if isinstance(row, dict)],
        str(reviewer.get("task_id") or ""),
    )
    if event is None:
        return {}
    runner = str(event.get("runner") or "")
    adapter_id = str(event.get("adapter_id") or runner)
    if not runner or not adapter_id:
        return {}
    return {"runner": runner, "adapter_id": adapter_id}


def create_supplemental_inspection_rounds(
    self,
    *,
    request_id: str,
    task_id: str,
    reviewers: list[dict[str, Any]],
    quality_gate: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Execute the bounded re-reads the gate's own plan already authorized.

    This decides nothing. ``run_completion_quality_gate`` computed the plan
    from the sealed packet and the recorded round count; this only launches the
    rounds it marked eligible, on the blind reviewer's own route, against the
    same target request. The implementation worker is never relaunched -- the
    candidate is not what failed -- and no manager has to name a reviewer.

    Every row is reported, launched or not, with the reason it was not: a round
    that could not be created must be visible, because the acceptance stays
    blocked either way and the manager needs to know which of the two states
    they are in.
    """

    plans = quality_gate.get("supplemental_inspection")
    if not isinstance(plans, list) or not plans:
        return []
    launch = getattr(self, "launch_quality_reviewer", None)
    rows: list[dict[str, Any]] = []
    for plan in plans:
        if not isinstance(plan, Mapping):
            continue
        lens = str(plan.get("lens") or "")
        row: dict[str, Any] = {
            "schema_id": SUPPLEMENTAL_REVIEW_SCHEMA_ID,
            "lens": lens,
            "round": int(plan.get("round") or 0),
            "max_rounds": int(plan.get("max_rounds") or 0),
            "packet_sha256": str(plan.get("packet_sha256") or ""),
            "inspection_target_count": len(plan.get("inspection_targets") or []),
            "eligible": bool(plan.get("eligible")),
            "reason": str(plan.get("reason") or "")[:200],
            "created": False,
            "reviewer_task_id": "",
            "reviewer_request_id": "",
            "implementation_worker_relaunched": False,
        }
        if not row["eligible"]:
            rows.append(row)
            continue
        prior = next(
            (
                candidate
                for candidate in reviewers
                if str(candidate.get("lens") or "") == lens
                and str(candidate.get("task_id") or "")
            ),
            None,
        )
        route = _reviewer_launch_route(self, prior) if prior is not None else {}
        if not callable(launch) or not route:
            row["reason"] = "supplemental_route_unavailable"
            rows.append(row)
            continue
        reviewer_task_id = f"{prior['task_id']}-SUPPLEMENTAL-{row['round']}"
        row["reviewer_task_id"] = reviewer_task_id
        try:
            result = launch(
                target_request_id=request_id,
                target_task_id=task_id,
                reviewer_task_id=reviewer_task_id,
                runner=route["runner"],
                adapter_id=route["adapter_id"],
                lens=lens,
            )
        except Exception as exc:  # noqa: BLE001 -- a refused launch never accepts
            row["reason"] = f"supplemental_launch_failed:{type(exc).__name__}"[:200]
            rows.append(row)
            continue
        result = result if isinstance(result, Mapping) else {}
        row["created"] = result.get("ok") is True
        row["reviewer_request_id"] = str(result.get("request_id") or "")
        if not row["created"]:
            row["reason"] = str(
                result.get("error") or "supplemental_launch_refused"
            )[:200]
        rows.append(row)
    return rows


# review_lifecycle's outbox states that mean "queued, not yet executed":
# ``pending`` is waiting for a worker, ``reserved`` is leased to one.
_QUEUED_OUTBOX_STATES = ("pending", "reserved")


def queued_reviewer_actions(self: Any, request_id: str) -> dict[str, str]:
    """Lens -> outbox state for reviewer actions queued for ``request_id``.

    NF-2026-02440: the auto-review chain writes its actions to
    ``review_action_outbox`` before any reviewer card exists, so for that window
    neither a bound reviewer nor a ledger event says a review is on its way.
    This reads the same outbox rows ``ReviewOrchestrator._outbox_lens_states``
    reads, keyed by the parent request instead of a chain id. It only ever ADDS
    a fact to a blocker, so an unreadable store yields ``{}`` -- the unchanged
    blocker -- never a refusal or an acceptance. The earliest queued action of
    a lens names its state.
    """
    from . import review_orchestrator

    try:
        review_db = review_orchestrator.canonical_review_db(self)
        if review_db is None or not str(request_id or ""):
            return {}
        with contextlib.closing(
            review_orchestrator._side_table_connection(review_db, readonly=True)
        ) as conn:
            rows = conn.execute(
                "SELECT lens,state FROM review_action_outbox "
                "WHERE target_request_id=? AND lens<>'' "
                f"AND state IN ({','.join('?' * len(_QUEUED_OUTBOX_STATES))}) "
                "ORDER BY chain_id,action_index",
                (str(request_id), *_QUEUED_OUTBOX_STATES),
            ).fetchall()
    except Exception:  # noqa: BLE001 -- an unreadable outbox adds nothing
        return {}
    queued: dict[str, str] = {}
    for row in rows:
        queued.setdefault(str(row[0]), str(row[1]))
    return queued


def fold_accept_blockers(
    *,
    reviewers: list[dict[str, Any]],
    reviewer_request_ids: list[str] | None,
    risk_profile: Mapping[str, Any],
    terminal_substatus: str,
    pending_context_write_intents: int = 0,
    confirm_high_risk: bool = False,
    explicit_human_approval: bool = False,
    repository_requires_explicit_human_approval: bool = False,
    destructive_blockers: list[str] | None = None,
    confirm_destructive_change: bool = False,
    finding_dispositions: list[Mapping[str, Any]] | None = None,
    manager_correction: Mapping[str, Any] | None = None,
    queued_reviewer_actions: Mapping[str, str] | None = None,
    candidate_changed_path_hashes: Mapping[str, Any] | None = None,
    other_candidate_digests: Mapping[str, Any] | None = None,
    debt_lifts_low: bool = False,
    hand_promotion: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Every acceptance blocker decidable from persisted evidence alone.

    Measured 2026-09-08 over 159 accept attempts: 49 (31%) failed on exactly
    these conditions -- ``required_reviewer_missing`` 19,
    ``quality_reviewer_not_review_ready`` 17,
    ``terminal_substatus_not_review_ready`` 8,
    ``explicit_human_approval_missing`` 5 -- and every one of them failed AFTER
    a combined-tree workspace had been materialized and validated twice. None
    of these needs a single byte of that tree.

    Two rules keep this honest, and they point in opposite directions:

    * it may never ACCEPT anything and never lowers a bar --
      ``fold_quality_verdict`` still runs in full at acceptance over the same
      profile, so a tier planned too narrowly upstream still fails closed
      there; and
    * it may never INVENT a refusal the real path would not have made. When a
      manager names a reviewer request this fold cannot see -- an id outside
      the bound-children scan, whose lens is therefore unknown -- the missing
      -lens question is left entirely to the authoritative loop, which resolves
      that id by request id and verifies its receipt. Not-listed-here is not
      evidence of not-existing.
    """
    required = [
        str(lens) for lens in (risk_profile.get("required_reviewer_lenses") or ())
    ]
    # NF-2026-01055: ONE selection for the preview, this fold and the accept
    # verification loop (which reads ``reviewer_request_ids`` back from here).
    selection = select_accept_reviewer_set(reviewers, reviewer_request_ids)
    chosen = selection["rows"]
    unresolved = selection["unresolved"]
    source = selection["source"]
    blockers: list[dict[str, Any]] = []
    # NF-2026-01845: only a VALIDATED correction whose origin is the
    # validation_failed substatus itself admits that substatus. NF-2026-01160:
    # through the ONE predicate accept_preview and accept_review both fold.
    # NF-2026-03285: a hand_promotion admits exactly promotion_conflict, through
    # the ONE predicate ``task_engine.accept_review`` and ``accept_review`` share.
    from .task_engine import hand_promotion_admits_substatus

    hand_admitted = hand_promotion_admits_substatus(terminal_substatus, hand_promotion)
    if (
        str(terminal_substatus) != "review_ready"
        and not validation_failed_correction_admitted(terminal_substatus, manager_correction)
        and not hand_admitted
    ):
        blockers.append(
            _blocker("terminal_substatus_not_review_ready", str(terminal_substatus))
        )
    if int(pending_context_write_intents or 0) > 0:
        blockers.append(
            _blocker(
                "context_write_intents_pending",
                str(int(pending_context_write_intents)),
            )
        )
    for reviewer in chosen:
        if reviewer["usable"]:
            continue
        blockers.append(
            _blocker(
                "quality_reviewer_not_review_ready",
                reviewer["request_id"] or reviewer["task_id"],
                lens=reviewer["lens"], state=reviewer["state"],
            )
        )
    # A selected reviewer whose sealed receipt names another lens, or another
    # packet than its binding, is not evidence for the lens it is bound to.
    for refused in selection["refused"]:
        blockers.append(
            _blocker(
                str(refused["reason"]),
                str(refused["request_id"]),
                lens=str(refused["lens"]),
            )
        )
    # A reviewer this fold cannot see, or one whose packet binding carries no
    # lens, makes the lens census incomplete -- and an incomplete census cannot
    # say a lens is missing. The accept fold still can, and does.
    lens_census_complete = not unresolved and all(row["lens"] for row in chosen)
    usable_lenses = {row["lens"] for row in chosen if row["usable"]}
    # Running is the launcher's liveness verdict (``running``), never a state
    # string; an unreadable ledger is ``state_unknown``, never "not running".
    running_rows = {
        row["lens"]: row for row in reviewers if row.get("running") and not row["usable"]
    }
    # Judged per lens below: a lens is unknown only through a row of its own.
    unknown_rows = [row for row in reviewers if row.get("state_unknown")]
    # NF-2026-03285: no reviewer can be bound to a promotion_conflict candidate,
    # so a hand_promotion's missing lens is not a blocker (``review_basis`` is
    # recorded as manager_hand_merge); tier confirmation is judged below.
    if lens_census_complete and not hand_admitted:
        for lens in required:
            if lens in usable_lenses:
                continue
            # A row carrying no lens cannot be placed, so it is unknown for
            # every lens (fail closed); a lens with no row is simply missing.
            unknown_here = sorted(
                (row for row in unknown_rows if str(row.get("lens") or "") in (lens, "")),
                key=lambda row: not row.get("lens"),
            )
            if unknown_here:
                state_unknown_cause = next(
                    (
                        str(row.get("state_unknown_cause"))[:80]
                        for row in unknown_here
                        if row.get("state_unknown_cause")
                    ),
                    "",
                )
                cause = {"cause": state_unknown_cause} if state_unknown_cause else {}
                blockers.append(
                    _blocker("reviewer_state_unknown", lens, lens=lens, **cause)
                )
                continue
            live = running_rows.get(lens)
            # NF-2026-02440: an auto-review action still pending/leased in the
            # outbox is neither a missing reviewer to launch nor a running one
            # to wait on; say it is queued. ``reviewer_running`` stays the
            # launcher's liveness verdict, untouched by the queue.
            queued_state = (queued_reviewer_actions or {}).get(lens)
            blockers.append(
                _blocker(
                    "required_reviewer_missing", lens,
                    lens=lens,
                    # The difference between "launch one" and "wait for the one
                    # already running" -- the manager's next action, named.
                    reviewer_running=live is not None,
                    **({
                        "reviewer_task_id": live["task_id"],
                        "reviewer_request_id": (
                            live.get("running_request_id") or live["request_id"]
                        ),
                    } if live is not None else {}),
                    **({
                        "reviewer_queued": True,
                        "queued_action_state": str(queued_state),
                    } if queued_state else {}),
                )
            )
    evidence_rows = [row for row in chosen if row["usable"]]
    disposition_rows: list[dict[str, Any]] = []
    blockers.extend(
        _refinement_blockers(
            evidence_rows,
            finding_dispositions=finding_dispositions,
            disposition_rows=disposition_rows,
            manager_correction=manager_correction,
            debt_lifts_low=debt_lifts_low,
        )
    )
    # NF-2026-01158: the refusal the accept fold WILL make for a lens nothing
    # inspected, predicted here from the same already-verified receipts with the
    # fold's own classifier -- so a manager never reads a clear preview and then
    # meets ``reviewer_could_not_inspect:<lens>`` after paying for a combined
    # tree and two validation runs.
    #
    # Gated on ``required`` for the same reason ``fold_quality_verdict`` gates it
    # on ``review_active``: at a tier that runs no attributable review an
    # unsolicited blind report is non-blocking noise there, so claiming it blocks
    # here would be a refusal the real path never makes. The lens set itself is
    # deliberately NOT narrowed to ``required`` -- the fold blocks on a blind
    # report for any judgment lens, and predicting less would be the same
    # disagreement in the other direction.
    if required:
        # NF-2026-01172: ONE computation names the blind lenses, the paths they
        # left unread and WHY each is blind -- the reasons come from the same
        # classifier call that decided the lens set, never a second rule.
        blind_lenses = blind_reviewer_lens_evidence(
            evidence_rows,
            finding_dispositions,
            candidate_changed_path_hashes,
            other_candidate_digests,
        )
        for lens in sorted(blind_lenses):
            entry = blind_lenses[lens]
            # NF-2026-01068: the blocker names the candidate paths nothing of
            # this lens read, so the manager knows what a fresh reviewer owes.
            blockers.append(
                _blocker(
                    "reviewer_could_not_inspect",
                    lens,
                    lens=lens,
                    **(
                        {"missing_paths": list(entry["missing_paths"])}
                        if entry["missing_paths"]
                        else {}
                    ),
                    reasons=list(entry["reasons"]),
                    **(
                        {"reason_detail": entry["reason_detail"]}
                        if entry.get("reason_detail")
                        else {}
                    ),
                )
            )
    # NF-2026-01068 / NF-2026-01172: a reviewer row whose OWN sealed report is
    # blind is never shown as a usable verdict, whatever its attempt state: the
    # row says could_not_inspect, names the paths it left unread and the
    # reasons, judged from that row's report alone -- never from another
    # attempt or another reviewer of the same lens.
    blind_rows: dict[int, dict[str, Any]] = {}
    for row in reviewers:
        if not isinstance(row.get("receipt"), Mapping):
            continue
        row_blind = blind_reviewer_lens_evidence(
            [row],
            finding_dispositions,
            candidate_changed_path_hashes,
            other_candidate_digests,
        )
        if row_blind:
            blind_rows[id(row)] = {
                "missing_paths": sorted(
                    {
                        path
                        for entry in row_blind.values()
                        for path in entry["missing_paths"]
                    }
                ),
                "blind_reasons": sorted(
                    {
                        reason
                        for entry in row_blind.values()
                        for reason in entry["reasons"]
                    }
                ),
            }
    # NF-2026-01742: the manager's ``confirm_high_risk`` and an owner approval
    # are different facts; the one shared predicate decides which clears this.
    if risk_profile.get(
        "explicit_human_approval_required"
    ) and not quality_evidence.high_risk_approval_satisfied(
        explicit_human_approval=explicit_human_approval,
        manager_high_risk_confirmed=confirm_high_risk,
        repository_requires_explicit_human_approval=(
            repository_requires_explicit_human_approval
        ),
    ):
        blockers.append(_blocker("explicit_human_approval_missing"))
    if not confirm_destructive_change:
        for check_id in destructive_blockers or ():
            blockers.append(
                _blocker(
                    "destructive_diff_requires_manager_confirmation", str(check_id)
                )
            )
    return {
        "blockers": blockers,
        "reviewer_request_ids": list(selection["reviewer_request_ids"]),
        "reviewer_request_id_source": source,
        "required_reviewer_lenses": required,
        "lens_census_complete": lens_census_complete,
        "unresolved_reviewer_request_ids": unresolved,
        "per_lens": sorted(
            (
                {
                    "lens": row["lens"],
                    "task_id": row["task_id"],
                    "request_id": row["request_id"],
                    "state": (
                        REVIEWER_LENS_STATE_COULD_NOT_INSPECT
                        if id(row) in blind_rows
                        else row["state"]
                    ),
                    "usable": bool(row["usable"]) and id(row) not in blind_rows,
                    "running": bool(row.get("running")),
                    "required": row["lens"] in required,
                    "selected": any(
                        chosen_row is row for chosen_row in chosen
                    ),
                    "has_verified_report": isinstance(row.get("receipt"), Mapping),
                    **blind_rows.get(id(row), {}),
                }
                for row in reviewers
            ),
            key=lambda entry: (entry["lens"], entry["task_id"]),
        ),
        # NF-2026-01170: each finding's bound manager disposition, shown only
        # when one exists so a fold without dispositions is unchanged.
        **(
            {"finding_dispositions": disposition_rows}
            if disposition_rows
            else {}
        ),
    }


def accept_reviewer_verdict(
    self: Any,
    *,
    task_id: str,
    request_id: str,
    reviewers: list[dict[str, Any]],
    reviewer_request_ids: list[str] | None,
    **fold_kwargs: Any,
) -> dict[str, Any]:
    """THE reviewer verdict ``accept_preview`` and ``accept_review`` both return.

    NF-2026-01068: one function, so the preview and the accept fold exactly
    the reviewer set the manager named (:func:`select_accept_reviewer_set`)
    with exactly the same inputs -- including the cross-candidate digests
    (NF-2026-01061), read here once from the selected usable receipts. A
    reviewer the manager did not name is never folded when ids are named, so
    an unnamed blind auto reviewer cannot refuse an accept the named verified
    reviewers clear. The store read never raises (``{}`` on failure).
    """
    selected_receipts = [
        row["receipt"]
        for row in select_accept_reviewer_set(reviewers, reviewer_request_ids)["rows"]
        if row.get("usable") and isinstance(row.get("receipt"), Mapping)
    ]
    other_candidate_digests = _store_other_candidate_report_digests(
        getattr(self, "repo", None),
        current_candidates={
            f"{task_id}:{request_id}",
            *(_receipt_candidate_key(receipt) for receipt in selected_receipts),
        },
        providers=[
            str(receipt["report"].get("provider") or "")
            for receipt in selected_receipts
            if isinstance(receipt.get("report"), Mapping)
        ],
        # NF-2026-02665: the same sealed binding the fold judges reports
        # against, so an identical-bytes replay's report is never "other".
        candidate_changed_path_hashes=sealed_reviewer_binding_hashes(
            fold_kwargs.get("candidate_changed_path_hashes")
        ),
    )
    return fold_accept_blockers(
        reviewers=reviewers,
        reviewer_request_ids=reviewer_request_ids,
        other_candidate_digests=other_candidate_digests,
        **fold_kwargs,
    )


# ---------------------------------------------------------------------------
# NF-2026-01626: one in-flight accept per (task_id, request_id).
#
# Measured 2026-10-20 on needfix-NF-2026-01616: the accept-lane validation ran
# for 15 minutes, the MCP client gave up at 1800 s with no progress, and the
# server recorded the accept about a minute later -- while the manager, holding
# only the timeout, took it for cancelled and nearly started a second accept.
# ``accept_review`` now claims a marker before either acceptance lock, so a
# duplicate answers ``accept_in_progress`` at once instead of queueing behind
# the first one's validation, and ``accept_preview`` says the same to a
# manager whose call timed out.
#
# The marker has two witnesses. A small JSON file, created O_CREAT|O_EXCL in
# the process dir beside the request locks, is what another server process
# sees and judges by its holder's pid identity. An in-process entry is the only
# witness that can tell a thread of THIS process still running the accept from
# a file this process failed to remove: this pid is alive by definition.
# ---------------------------------------------------------------------------

ACCEPT_IN_FLIGHT_SCHEMA_ID = "aiworkhub.accept_in_flight.v1"
ACCEPT_IN_FLIGHT_EVENT_SCHEMA_ID = "aiworkhub.accept_in_flight_event.v1"
_ACCEPT_IN_FLIGHT_DIRNAME = ".accept-in-flight"
_ACCEPT_IN_FLIGHT_LOCK_NAME = ".lock"
# Operator-visible evidence: every stale marker cleared, every failed release.
_ACCEPT_IN_FLIGHT_EVENTS_NAME = "events.jsonl"
_ACCEPT_IN_FLIGHT_MAX_BYTES = 4096
# A marker is created empty and filled by the very next write, so a lock-free
# reader landing between the two reads again before calling it unreadable.
_ACCEPT_IN_FLIGHT_READ_ATTEMPTS = 5
# Windows refuses to unlink a file another process holds open -- a preview
# reading the marker at that instant -- so a removal retries, boundedly.
_ACCEPT_IN_FLIGHT_UNLINK_ATTEMPTS = 20
_ACCEPT_IN_FLIGHT_RETRY_SECONDS = 0.01
_ACCEPT_IN_FLIGHT_CREATE_FLAGS = (
    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
)
_ACCEPT_IN_FLIGHT_GUARD = threading.Lock()
# Marker key -> the payload this process holds. An entry lives exactly as long
# as one accept_review call, so the map is bounded by concurrent accepts.
_ACCEPT_IN_FLIGHT_HELD: dict[str, dict[str, Any]] = {}


def _accept_in_flight_key(task_id: str, request_id: str) -> str:
    # The marker key: one file per exact task/request pair.
    return hashlib.sha256("\x00".join((task_id, request_id)).encode("utf-8")).hexdigest()


def _accept_in_flight_path(self: Any, task_id: str, request_id: str) -> Path:
    """The marker for one exact (task_id, request_id), beside the request locks."""
    return (
        Path(self.process_dir)
        / _ACCEPT_IN_FLIGHT_DIRNAME
        / f"{_accept_in_flight_key(task_id, request_id)}.json"
    )


def _forget_accept_in_flight(key: str) -> None:
    with _ACCEPT_IN_FLIGHT_GUARD:
        _ACCEPT_IN_FLIGHT_HELD.pop(key, None)


def _read_accept_marker(path: Path) -> tuple[str, dict[str, Any]]:
    """``("absent" | "present" | "unreadable", marker)`` for one marker file."""
    for attempt in range(_ACCEPT_IN_FLIGHT_READ_ATTEMPTS):
        if attempt:
            time.sleep(_ACCEPT_IN_FLIGHT_RETRY_SECONDS)
        try:
            with path.open("rb") as handle:
                raw = handle.read(_ACCEPT_IN_FLIGHT_MAX_BYTES + 1)
        except (FileNotFoundError, NotADirectoryError):
            # No marker can exist where its directory does not: the claim's
            # own mkdir then names the cause, identically on every platform.
            return "absent", {}
        except OSError:
            continue
        try:
            marker = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            # A deeply nested marker exhausts the decoder's recursion limit:
            # it is unreadable like any other bytes that do not parse.
            continue
        pid = marker.get("pid") if isinstance(marker, dict) else None
        if (
            len(raw) <= _ACCEPT_IN_FLIGHT_MAX_BYTES
            and isinstance(pid, int)
            and not isinstance(pid, bool)
            and pid > 0
        ):
            return "present", marker
    return "unreadable", {}


def _accept_marker_holder(marker: Mapping[str, Any], *, held_here: bool) -> str:
    """``live``, ``dead`` or ``unknown`` for the process that wrote ``marker``.

    Fail-closed like every verdict in ``process_identity``: only a holder
    PROVEN gone -- not alive, or a different process now wearing its pid -- is
    ``dead``, and a pid whose identity cannot be read is ``unknown``. A marker
    naming this very process is judged by ``held_here`` alone.
    """
    pid = int(marker["pid"])
    ticks = marker.get("pid_start_ticks")
    if pid == os.getpid() and ticks == _pid_start_ticks(pid):
        return "live" if held_here else "dead"
    if not process_is_alive(pid):
        return "dead"
    verdict = _pid_identity_evidence(pid, ticks).verdict
    if verdict is PidIdentityVerdict.MATCH:
        return "live"
    if verdict is PidIdentityVerdict.MISMATCH:
        return "dead"
    return "unknown"


def _seconds_since(stamp: Any) -> float | None:
    """Seconds from an aware ISO-8601 ``stamp`` to now; None when it does not parse."""
    if not isinstance(stamp, str):
        return None
    try:
        then = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if then.tzinfo is None:
        return None
    return round(max(0.0, (datetime.now(timezone.utc) - then).total_seconds()), 3)


def _accept_in_progress(
    task_id: str, request_id: str, marker: Mapping[str, Any], *, verified: bool
) -> dict[str, Any]:
    """The one refusal shape for an accept that is still running.

    NF-2026-02263: it names the holder's ``phase`` and both ages -- since the
    start and since the holder last advanced -- so a stalled holder is told
    apart from a slow one. A marker from a server older than the phase
    heartbeat reads as phase ``unreported``, its last update as its start.
    """
    started_at = marker.get("started_at")
    updated_at = marker.get("updated_at") or started_at
    age = _seconds_since(started_at)
    return {
        "ok": False,
        "error": "accept_in_progress",
        "request_id": request_id,
        "task_id": task_id,
        "started_at": started_at,
        "holder_pid": marker.get("pid"),
        "holder_server_version": marker.get("server_version"),
        "holder_identity": "verified" if verified else "unverified",
        "phase": marker.get("phase") or "unreported",
        "updated_at": updated_at,
        "age_seconds": age,
        "updated_age_seconds": age if updated_at == started_at else _seconds_since(updated_at),
    }


def _accept_in_flight_answer(
    task_id: str,
    request_id: str,
    state: str,
    marker: Mapping[str, Any],
    *,
    held_here: bool,
) -> dict[str, Any] | None:
    """The refusal one marker forces, or None when it is absent or stale."""
    if state == "absent":
        return None
    if state != "present":
        return {
            "ok": False,
            "error": "accept_in_flight_marker_unreadable",
            "request_id": request_id,
            "task_id": task_id,
            "marker": (
                f"{_ACCEPT_IN_FLIGHT_DIRNAME}/"
                f"{_accept_in_flight_key(task_id, request_id)}.json"
            ),
        }
    holder = _accept_marker_holder(marker, held_here=held_here)
    if holder == "dead":
        return None
    return _accept_in_progress(task_id, request_id, marker, verified=holder == "live")


def accept_in_flight(self: Any, task_id: str, request_id: str) -> dict[str, Any] | None:
    """READ-ONLY: the refusal an accept of this exact request gets right now.

    ``accept_in_progress`` -- with the holder's ``started_at`` and
    ``holder_pid`` -- while an accept of the same (task_id, request_id) runs in
    this or any other server process; ``accept_in_flight_marker_unreadable``
    when its marker cannot be read; otherwise None. Takes no lock and writes
    nothing, so a stale marker reads as None here: only ``accept_review``
    clears one.
    """
    state, marker = _read_accept_marker(_accept_in_flight_path(self, task_id, request_id))
    # Consulted AFTER the file, so a thread here that claimed or released in
    # between is judged by what it holds now, not by what it held a moment ago.
    with _ACCEPT_IN_FLIGHT_GUARD:
        held = _ACCEPT_IN_FLIGHT_HELD.get(_accept_in_flight_key(task_id, request_id))
    if held is not None:
        return _accept_in_progress(task_id, request_id, held, verified=True)
    return _accept_in_flight_answer(task_id, request_id, state, marker, held_here=False)


@contextlib.contextmanager
def _accept_marker_dir_lock(directory: Path) -> Iterator[None]:
    """Serialize every marker check-and-create and every removal in one dir.

    Held for one read, one liveness probe and one create or unlink -- never
    across an accept -- so a stale marker two server processes judge at once is
    replaced by exactly one of them.
    """
    fd = os.open(
        directory / _ACCEPT_IN_FLIGHT_LOCK_NAME,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0),
        0o600,
    )
    try:
        lock_fd(fd, blocking=True)
        try:
            yield
        finally:
            unlock_fd(fd)
    finally:
        os.close(fd)


def _append_accept_in_flight_event(directory: Path, record: Mapping[str, Any]) -> None:
    """Append one operator-visible line; raises ``OSError`` when it did not land."""
    from . import process_launcher as _pl

    line = json.dumps(
        {
            "schema_id": ACCEPT_IN_FLIGHT_EVENT_SCHEMA_ID,
            "recorded_at": _pl._utcnow(),
            **record,
        },
        sort_keys=True,
        default=str,
    )
    with (directory / _ACCEPT_IN_FLIGHT_EVENTS_NAME).open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def _retry_sharing_violation(action: Any) -> None:
    """Run ``action``, waiting out the sharing violation a Windows reader causes."""
    for attempt in range(_ACCEPT_IN_FLIGHT_UNLINK_ATTEMPTS):
        try:
            action()
            return
        except PermissionError:
            if attempt + 1 == _ACCEPT_IN_FLIGHT_UNLINK_ATTEMPTS:
                raise
            time.sleep(_ACCEPT_IN_FLIGHT_RETRY_SECONDS)


def _unlink_accept_marker(path: Path) -> None:
    """Remove one marker; an already-absent marker is removed."""
    _retry_sharing_violation(lambda: path.unlink(missing_ok=True))


def _rewrite_accept_marker(path: Path, data: bytes, payload: Mapping[str, Any]) -> bytes:
    """Replace this accept's own marker with ``payload``: the bytes now on disk.

    NF-2026-02263. Like a release, only bytes this accept wrote are replaced,
    under the directory lock, and atomically (stage, then replace) so a
    lock-free reader never sees a half-written marker. A failure is recorded,
    not raised: the previous phase then stays visible, older but still true
    about its holder.
    """
    new = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    staged = path.with_name(f"{path.name}.next")
    replaced = False
    try:
        with _accept_marker_dir_lock(path.parent):
            try:
                if path.read_bytes() != data:
                    return data
                staged.write_bytes(new)
                atomic_replace(staged, path)
                replaced = True
            finally:
                with contextlib.suppress(OSError):
                    staged.unlink(missing_ok=True)
        return new
    except OSError as exc:
        with contextlib.suppress(OSError):
            _append_accept_in_flight_event(
                path.parent,
                {
                    "event": "phase_update_failed",
                    "marker": path.name,
                    "phase": payload.get("phase"),
                    "error": type(exc).__name__,
                },
            )
        # A failure after the replace landed: the new bytes are the ones on disk.
        return new if replaced else data


# NF-2026-03354: at most this many other markers are judged per claim.
_ACCEPT_IN_FLIGHT_SWEEP_LIMIT = 64


def _sweep_stale_accept_markers(own: Path, *, cleared_by_pid: Any) -> None:
    """Record and remove the markers of OTHER requests whose holder is proven gone.

    Called with the directory lock held, so a marker two server processes
    judge at once is cleared by exactly one. The proof is the one the claim
    itself uses (:func:`_accept_marker_holder`), never age: a live or unknown
    holder, an unreadable marker, or one whose clearing cannot be recorded
    stays. At most ``_ACCEPT_IN_FLIGHT_SWEEP_LIMIT`` markers are judged, and
    no failure here is the claim's failure.
    """
    directory = own.parent
    examined = 0
    try:
        for entry in directory.iterdir():
            if examined >= _ACCEPT_IN_FLIGHT_SWEEP_LIMIT:
                break
            if entry.name == own.name or not entry.name.endswith(".json"):
                continue
            examined += 1
            try:
                state, marker = _read_accept_marker(entry)
                if state != "present":
                    continue
                # A marker beside a reservation of this process is live here.
                with _ACCEPT_IN_FLIGHT_GUARD:
                    held_here = entry.stem in _ACCEPT_IN_FLIGHT_HELD
                if _accept_marker_holder(marker, held_here=held_here) != "dead":
                    continue
                other_task_id = str(marker.get("task_id") or "")
                other_request_id = str(marker.get("request_id") or "")
                _append_accept_in_flight_event(
                    directory,
                    {
                        "event": "stale_marker_cleared",
                        "task_id": other_task_id,
                        "request_id": other_request_id,
                        "stale_marker": dict(marker),
                        "cleared_by_pid": cleared_by_pid,
                    },
                )
                try:
                    _unlink_accept_marker(entry)
                except OSError as exc:
                    with contextlib.suppress(OSError):
                        _append_accept_in_flight_event(
                            directory,
                            {
                                "event": "stale_marker_clear_failed",
                                "task_id": other_task_id,
                                "request_id": other_request_id,
                                "error": type(exc).__name__,
                            },
                        )
            except Exception:  # noqa: BLE001 -- one marker's failure leaves it in place
                continue
    except OSError:
        return


def _create_accept_marker(
    path: Path, payload: Mapping[str, Any], *, task_id: str, request_id: str
) -> tuple[dict[str, Any] | None, bytes]:
    """Create ``path`` holding ``payload``: ``(refusal, bytes_written)``.

    Judged twice. First lock-free, so a duplicate of a live accept is refused
    without writing anything -- not even the lock file. Then under the
    directory lock, where a marker whose holder is proven gone is recorded,
    removed and replaced; a stale marker that cannot be recorded stays put.
    """
    state, marker = _read_accept_marker(path)
    refusal = _accept_in_flight_answer(task_id, request_id, state, marker, held_here=False)
    if refusal is not None:
        return refusal, b""
    data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _accept_marker_dir_lock(path.parent):
        state, marker = _read_accept_marker(path)
        refusal = _accept_in_flight_answer(
            task_id, request_id, state, marker, held_here=False
        )
        if refusal is not None:
            return refusal, b""
        if state == "present":
            _append_accept_in_flight_event(
                path.parent,
                {
                    "event": "stale_marker_cleared",
                    "task_id": task_id,
                    "request_id": request_id,
                    "stale_marker": dict(marker),
                    "cleared_by_pid": payload.get("pid"),
                },
            )
            try:
                _unlink_accept_marker(path)
            except OSError as exc:
                # The cleared line above records the intent; when the removal
                # then fails, the log says so instead of claiming a clear.
                with contextlib.suppress(OSError):
                    _append_accept_in_flight_event(
                        path.parent,
                        {
                            "event": "stale_marker_clear_failed",
                            "task_id": task_id,
                            "request_id": request_id,
                            "error": type(exc).__name__,
                        },
                    )
                raise
        fd = os.open(path, _ACCEPT_IN_FLIGHT_CREATE_FLAGS, 0o600)
        try:
            try:
                if os.write(fd, data) != len(data):
                    raise OSError(errno.EIO, "short write to the accept in-flight marker")
            finally:
                os.close(fd)
        except BaseException:
            with contextlib.suppress(OSError):
                path.unlink()
            raise
        _sweep_stale_accept_markers(path, cleared_by_pid=payload.get("pid"))
    return None, data


def _release_accept_marker(path: Path, data: bytes) -> None:
    """Remove this accept's own marker; never raises past the accept it ends.

    The accept's outcome -- its receipt above all -- is already decided, so a
    failed removal is recorded instead of raised. The marker left behind names
    this pid and its creation ticks: the next accept here clears it as this
    process's own leftover, and any other process does once this one exits.
    A marker holding other bytes belongs to whoever wrote them and stays.
    """
    try:
        with _accept_marker_dir_lock(path.parent):
            try:
                current: bytes | None = path.read_bytes()
            except FileNotFoundError:
                current = None
            if current == data:
                _unlink_accept_marker(path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            _append_accept_in_flight_event(
                path.parent,
                {
                    "event": "release_failed",
                    "marker": path.name,
                    "error": type(exc).__name__,
                },
            )


class _AcceptInFlight:
    """One ``accept_review`` call's claim on its in-flight marker.

    A refused claim holds nothing and carries the ``refusal`` to return.
    Otherwise this is the context manager that releases the marker -- file and
    in-process entry both -- on every exit, success and exception alike.
    """

    def __init__(
        self,
        *,
        refusal: dict[str, Any] | None = None,
        key: str = "",
        path: Path | None = None,
        data: bytes = b"",
    ) -> None:
        self.refusal = refusal
        self._key = key
        self._path = path
        self._data = data

    def __enter__(self) -> _AcceptInFlight:
        return self

    def advance(self, phase: str) -> None:
        """NF-2026-02263: publish ``phase`` and a fresh ``updated_at``.

        The in-process entry and the marker file both move, so a duplicate in
        this or any other server sees where the accept is and how long since it
        last moved. Never raises past the accept: a failed rewrite leaves the
        previous phase on disk and is recorded in the events log.
        """
        from . import process_launcher as _pl

        if not self._key:
            return
        with _ACCEPT_IN_FLIGHT_GUARD:
            held = _ACCEPT_IN_FLIGHT_HELD.get(self._key)
            if held is None:
                return
            held.update(phase=phase, updated_at=_pl._utcnow())
            payload = dict(held)
        if self._path is not None:
            self._data = _rewrite_accept_marker(self._path, self._data, payload)

    def __exit__(self, *exc_info: object) -> None:
        key, path = self._key, self._path
        self._key, self._path = "", None
        if not key:
            return
        try:
            if path is not None:
                _release_accept_marker(path, self._data)
        finally:
            _forget_accept_in_flight(key)


def _accept_in_flight_marker(self: Any, task_id: str, request_id: str) -> _AcceptInFlight:
    """Claim the in-flight marker for one ``accept_review`` call.

    The in-process entry is reserved first, so a second thread of this server
    is refused without touching the disk; the file follows. A duplicate of a
    live accept is refused without writing anything, and every refusal names
    its own cause.
    """
    from . import process_launcher as _pl

    key = _accept_in_flight_key(task_id, request_id)
    started_at = _pl._utcnow()
    payload: dict[str, Any] = {
        "schema_id": ACCEPT_IN_FLIGHT_SCHEMA_ID,
        "task_id": task_id,
        "request_id": request_id,
        "pid": os.getpid(),
        "pid_start_ticks": _pid_start_ticks(os.getpid()),
        "started_at": started_at,
        "server_version": __version__,
        "phase": "claimed",
        "updated_at": started_at,
    }
    with _ACCEPT_IN_FLIGHT_GUARD:
        held = _ACCEPT_IN_FLIGHT_HELD.setdefault(key, payload)
    if held is not payload:
        return _AcceptInFlight(
            refusal=_accept_in_progress(task_id, request_id, held, verified=True)
        )
    try:
        path = _accept_in_flight_path(self, task_id, request_id)
        refusal, data = _create_accept_marker(
            path, payload, task_id=task_id, request_id=request_id
        )
    except OSError as exc:
        refusal = {
            "ok": False,
            "error": f"accept_in_flight_marker_unavailable:{type(exc).__name__}",
            "request_id": request_id,
            "task_id": task_id,
        }
    except BaseException:
        _forget_accept_in_flight(key)
        raise
    if refusal is not None:
        _forget_accept_in_flight(key)
        return _AcceptInFlight(refusal=refusal)
    return _AcceptInFlight(key=key, path=path, data=data)


def _base_ci_advisory(repo: Any) -> dict[str, Any]:
    """Advisory ``base_ci`` section (NF-2026-02080): never raises, never blocks."""
    from . import ci_status

    try:
        return ci_status.base_ci_section(repo)
    except Exception as exc:  # noqa: BLE001 -- advisory data must not break accept
        return {"state": "unavailable", "reason": type(exc).__name__, "warnings": []}


def accept_preview(self, request_id: str, task_id: str, **overrides: Any) -> dict[str, Any]:
    """Read-only: exactly what would block ``accept_review`` right now.

    Same fold, same inputs, no writes, no workspace, no combined tree -- so a
    manager learns the answer before paying for the two validation runs that
    preceded 49 of 159 measured failures. Optional ``overrides`` mirror the
    accept parameters (``requested_risk_tier``, ``reviewer_request_ids``,
    ``confirm_high_risk``, ``confirm_destructive_change``).

    A clear preview is NOT an acceptance and NOT a promise of one: the
    expensive half -- the combined tree, the declared validations, the
    mechanical gate, the reviewer receipt verification by request id -- runs
    only in ``accept_review`` and can still refuse. ``blocked`` False means
    only that nothing cheap is refusing yet.
    """
    from . import process_launcher as _pl

    result: dict[str, Any] = {
        "ok": True,
        "schema_id": ACCEPT_PREVIEW_SCHEMA_ID,
        "request_id": request_id,
        "task_id": task_id,
        "authoritative": False,
        "evaluated": False,
    }
    try:
        card = _pl._parse_card(self._show_task(task_id), task_id)
    except Exception as exc:  # noqa: BLE001 -- a preview never raises at a manager
        return {**result, "ok": False, "error": f"task_lookup_failed:{exc}"[:300]}
    # NF-2026-01626: a manager whose accept call timed out asks here instead of
    # retrying it. While that accept still runs, that is the whole answer -- its
    # holder and start time, under the same closed blocker set as the rest.
    try:
        in_flight = accept_in_flight(self, task_id, request_id)
    except Exception as exc:  # noqa: BLE001 -- a preview never raises at a manager
        return {
            **result,
            "ok": False,
            "error": f"accept_in_flight_unknown:{type(exc).__name__}",
        }
    if in_flight is not None:
        facts = {
            key: value
            for key, value in in_flight.items()
            if key not in {"ok", "error", "request_id", "task_id"}
        }
        answer = {
            **result,
            "blocked": True,
            "canonical_status": _pl._canonical_task_status(card),
            "blockers": [_blocker(str(in_flight["error"]), **facts)],
        }
        if in_flight["error"] == "accept_in_progress":
            answer["accept_in_progress"] = facts
        return answer
    terminal_review = card.get("terminal_review")
    terminal_review = terminal_review if isinstance(terminal_review, Mapping) else {}
    evidence = terminal_review.get("evidence")
    evidence = evidence if isinstance(evidence, Mapping) else {}
    changed = [str(value) for value in (evidence.get("changed_paths") or ())]
    try:
        # NF-2026-02641: the ONE derivation ``accept_review`` runs too, so the
        # protected-path signal reaches the tier, lenses and approval blocker
        # here exactly as it does there.
        risk_profile, _signals = derive_effective_risk_profile(
            self.repo,
            card,
            changed,
            requested_risk_tier=overrides.get("requested_risk_tier"),
            extra_signals=overrides.get("risk_signals") or (),
            qe=quality_evidence,
            # NF-2026-03062: the sealed candidate bytes accept will decide; a
            # manager correction changes them, so it gets no evidence here.
            decided_path_hashes=(
                None
                if overrides.get("manager_correction") is not None
                else evidence.get("changed_path_hashes")
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return {
            **result,
            "ok": False,
            "error": f"risk_profile_unavailable:{type(exc).__name__}:{exc}"[:300],
        }
    intents = 0
    try:
        snapshot = self._context_write_intent_snapshot(request_id)
        if snapshot.get("ok"):
            intents = int((snapshot.get("counts") or {}).get("pending") or 0)
    except Exception:  # noqa: BLE001 -- an unreadable snapshot blocks nothing here
        intents = 0
    # NF-2026-01054/01055: the same rows, replay measurement and (in the fold)
    # reviewer selection ``accept_review`` uses, so a clear preview is the
    # accept's own answer on its cheap half.
    preview_reviewers, _replay_packets = accept_reviewer_rows(
        self, card, task_id, request_id
    )
    preview_dispositions = bound_finding_dispositions(
        self,
        task_id,
        request_id,
        candidate_sha256=_disposition_candidate_sha256(card, task_id, request_id),
        receipt_sha256_by_reviewer=_sealed_receipt_sha256(preview_reviewers),
    )
    # NF-2026-01106: an optional manager_correction is decided by the same
    # validate_manager_correction accept_review runs, read-only, so an invalid
    # one is named here instead of after a full accept.
    correction_report: dict[str, Any] | None = None
    correction_record: dict[str, Any] | None = None
    if overrides.get("manager_correction") is not None:
        correction_report, correction_record = preview_manager_correction(
            self,
            overrides["manager_correction"],
            card=card,
            request_id=request_id,
            evidence=evidence,
            # NF-2026-02543: the one sealed set accept_review decides on too.
            changed=sealed_correction_candidate(evidence),
            reviewers=preview_reviewers,
            reviewer_request_ids=overrides.get("reviewer_request_ids"),
            finding_dispositions=preview_dispositions,
            confirm_destructive_change=bool(overrides.get("confirm_destructive_change")),
            confirm_high_risk=bool(overrides.get("confirm_high_risk")),
        )
    # The CANONICAL repository's policy, as accept_review reads it; a repo the
    # preview cannot read fails closed to requiring the owner.
    try:
        owner_approval_required = (
            quality_evidence.repository_requires_explicit_human_approval(self.repo)
        )
    except Exception:  # noqa: BLE001 -- a preview never raises at a manager
        owner_approval_required = True
    # NF-2026-02834: likewise canonical; an unreadable policy lifts nothing.
    try:
        debt_lifts_low = quality_evidence.low_debt_policy_refusal(self.repo) == ""
    except Exception:  # noqa: BLE001 -- a preview never raises at a manager
        debt_lifts_low = False
    # NF-2026-01068: THE reviewer verdict accept_review computes too, from the
    # same function over exactly the reviewer_request_ids the manager named
    # (including the NF-2026-01061 cross-candidate digest read).
    fold = accept_reviewer_verdict(
        self,
        task_id=task_id,
        request_id=request_id,
        reviewers=preview_reviewers,
        reviewer_request_ids=overrides.get("reviewer_request_ids"),
        risk_profile=risk_profile,
        terminal_substatus=str(terminal_review.get("substatus") or ""),
        pending_context_write_intents=intents,
        confirm_high_risk=bool(overrides.get("confirm_high_risk")),
        repository_requires_explicit_human_approval=owner_approval_required,
        queued_reviewer_actions=queued_reviewer_actions(self, request_id),
        # NF-2026-01061: the same candidate binding accept_review hands
        # fold_quality_verdict (``evidence.changed_path_hashes``), so the
        # preview predicts reviewer_could_not_inspect exactly where it is raised.
        candidate_changed_path_hashes=(
            evidence.get("changed_path_hashes")
            if isinstance(evidence.get("changed_path_hashes"), Mapping)
            else None
        ),
        **(
            {"finding_dispositions": preview_dispositions}
            if preview_dispositions
            else {}
        ),
        **({"debt_lifts_low": True} if debt_lifts_low else {}),
        # Only a VALIDATED correction reaches the fold, as in accept_review.
        **(
            {"manager_correction": correction_record}
            if correction_record is not None
            else {}
        ),
    )
    # accept_review refuses a missing or invalid workspace on its own, so a
    # preview that cannot resolve one has no candidate bytes to measure.
    preview_blockers = list(fold["blockers"])
    try:
        preview_workspace = _pl.WorkerWorkspace.from_metadata(evidence.get("workspace"))
        preview_blockers.extend(
            module_size_ratchet_blockers(self.repo, preview_workspace.path, changed)
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    preview_blockers.extend(
        accept_gate_blockers(
            self.repo, task_id=task_id, request_id=request_id, card=card
        )
    )
    # NF-2026-02436: a recorded red finalization neighbour run blocks, by test name.
    from . import review_packet

    red_neighbours = review_packet.red_finalization_neighbours(evidence)
    if red_neighbours is not None:
        preview_blockers.append(_blocker(
            "neighbour_tests_failed",
            ",".join(red_neighbours["failed"]) or red_neighbours["first_failure"],
            finalization_neighbour_tests=red_neighbours,
        ))
    from . import recent_accept_clobber as _clobber

    if correction_report is not None and not correction_report["ok"]:
        preview_blockers.append({
            **_blocker("manager_correction_invalid", correction_report["reason"]),
            "error": correction_report["error"],
        })
    return {
        **result,
        "evaluated": True,
        "blocked": bool(preview_blockers),
        "canonical_status": _pl._canonical_task_status(card),
        "terminal_substatus": str(terminal_review.get("substatus") or ""),
        "changed_path_count": len(changed),
        "risk_profile": {
            "requested_tier": risk_profile["requested_tier"],
            "effective_tier": risk_profile["effective_tier"],
            "signals": list(risk_profile["signals"]),
            "required_reviewer_lenses": list(risk_profile["required_reviewer_lenses"]),
            "combined_tree_required": bool(risk_profile["combined_tree_required"]),
            "explicit_human_approval_required": bool(
                risk_profile["explicit_human_approval_required"]
            ),
            "server_derived_tier": server_derived_risk_tier(card),
            "card_declared_risk_tier": str(card.get("risk_tier") or ""),
        },
        "pending_context_write_intents": intents,
        **fold,
        "blockers": preview_blockers,
        # NF-2026-02752: advisory, never in ``blockers``; only the auto-accept lane refuses on it.
        _clobber.PREVIEW_KEY: _clobber.preview_section(self.repo, evidence, changed),
        # NF-2026-02080: advisory only -- warnings here never join ``blockers``.
        "base_ci": _base_ci_advisory(self.repo),
        # NF-2026-01106: present only when a correction was handed in, so a
        # preview without one is unchanged.
        **(
            {"manager_correction": correction_report}
            if correction_report is not None
            else {}
        ),
    }


def preview_reviewer_reports(
    self: Any,
    task_id: str,
    request_id: str,
    reviewer_request_ids: Any,
) -> list[dict[str, Any]]:
    """Read-only: the sealed reports of the selected usable reviewers.

    The same selection the accept verification loop reads, so a manager's
    packet shows the findings it will be asked to dispose. Never raises: an
    unreadable reviewer ledger yields no reports.
    """
    try:
        selected = {str(value) for value in (reviewer_request_ids or ())}
        reports: list[dict[str, Any]] = []
        for row in reviewer_evidence(self, task_id, request_id):
            reviewer_request_id = str(row.get("request_id") or "")
            receipt = row.get("receipt")
            if (
                not row.get("usable")
                or not reviewer_request_id
                or reviewer_request_id not in selected
                or not isinstance(receipt, Mapping)
                or not isinstance(receipt.get("report"), Mapping)
            ):
                continue
            reports.append(
                {**dict(receipt["report"]), "reviewer_request_id": reviewer_request_id}
            )
        return reports
    except Exception:  # noqa: BLE001 -- a packet read never raises at a manager
        return []


def _stale_inputs_touching_candidate(
    drifted_inputs: list[str], candidate_paths: list[str]
) -> list[str]:
    """The drifted immutable inputs that cover a path the candidate changed.

    A declared input may be a file, a directory whose manifest covers every
    entry below it, or a dependency's write pattern (``allowed_writes``
    semantics), so equality alone would call an edit under a drifted directory
    unrelated. Both sides are compared slash-normalized and case-folded, and an
    input naming the whole tree covers every path: each of those can only add a
    refusal, never remove one (NF-2026-01543).
    """

    def _normalized(value: str) -> str:
        return posixpath.normpath(str(value).replace("\\", "/")).lstrip("/").casefold()

    candidates = {_normalized(path) for path in candidate_paths}
    touching: list[str] = []
    for declared in drifted_inputs:
        root = _normalized(declared)
        if root in {"", "."} or any(
            path == root
            or path.startswith(root + "/")
            or root.startswith(path + "/")
            or fnmatch.fnmatchcase(path, root)
            for path in candidates
        ):
            touching.append(declared)
    return touching


# NF-2026-02409: the ``stored_hash_mismatch`` detail stays bounded however many
# paths drifted; a digest is shortened to a prefix that still tells two apart.
_STORED_HASH_MISMATCH_LIST_LIMIT = 12
_STORED_HASH_DIGEST_CHARS = 12


def _stored_hash_mismatch_refusal(
    accepted: Mapping[str, str | None],
    current: Mapping[str, str | None],
    *,
    candidate_root: Path,
    canonical_root: Path,
    before_validation: Mapping[str, str | None] | None = None,
) -> str | None:
    """The ``stored_hash_mismatch`` refusal naming what drifted, or ``None``.

    ``accepted`` is what the accept is about to promote (the sealed candidate's
    hashes, corrected where a manager correction landed) and ``current`` is the
    changed-path hashes of the retained worktree now. The refusal used to be the
    bare token, so a manager could not tell which path moved or why
    (NF-2026-02409); it is now ``stored_hash_mismatch:`` plus compact JSON:

    - ``only_stored`` / ``only_current``: paths in one key set but not the other;
    - ``digest_changed``: ``{path, stored, current}`` with 12-char digests;
    - ``mutated_by_validation``: paths whose digest moved between
      ``before_validation`` and ``current`` -- the declared validation wrote
      into the tree -- present only when there is such a path;
    - ``omitted``: per list, how many entries the bound dropped, only when any.

    A key-set difference whose recorded digest is ``None`` for a path that
    exists neither in the candidate tree nor in canonical is not drift: an
    earlier round created and later deleted it, and there is nothing to
    promote. Every other difference, including any real byte change, refuses.
    """

    def _absent(root: Path, relative: str) -> bool:
        # A rooted, drive-qualified or climbing key is never exempt: it refuses.
        parts = relative.replace("\\", "/").split("/")
        if not relative or relative[0] in "/\\" or ":" in relative or ".." in parts:
            return False
        return not os.path.lexists(Path(root) / relative)

    def _short(digest: str | None) -> str | None:
        return None if digest is None else str(digest)[:_STORED_HASH_DIGEST_CHARS]

    only_stored: list[str] = []
    only_current: list[str] = []
    for relative in sorted(set(accepted) ^ set(current)):
        in_stored = relative in accepted
        recorded = accepted[relative] if in_stored else current[relative]
        if (
            recorded is None
            and _absent(candidate_root, relative)
            and _absent(canonical_root, relative)
        ):
            continue
        (only_stored if in_stored else only_current).append(relative)
    digest_changed = [
        relative
        for relative in sorted(set(accepted) & set(current))
        if accepted[relative] != current[relative]
    ]
    if not (only_stored or only_current or digest_changed):
        return None
    limit = _STORED_HASH_MISMATCH_LIST_LIMIT
    detail: dict[str, Any] = {
        "only_stored": only_stored[:limit],
        "only_current": only_current[:limit],
        "digest_changed": [
            {
                "path": relative,
                "stored": _short(accepted[relative]),
                "current": _short(current[relative]),
            }
            for relative in digest_changed[:limit]
        ],
    }
    totals = {
        "only_stored": len(only_stored),
        "only_current": len(only_current),
        "digest_changed": len(digest_changed),
    }
    if before_validation is not None:
        mutated = sorted(
            relative
            for relative in set(before_validation) | set(current)
            if before_validation.get(relative) != current.get(relative)
        )
        if mutated:
            detail["mutated_by_validation"] = mutated[:limit]
            totals["mutated_by_validation"] = len(mutated)
    omitted = {name: total - limit for name, total in totals.items() if total > limit}
    if omitted:
        detail["omitted"] = omitted
    return "stored_hash_mismatch:" + json.dumps(
        detail, sort_keys=True, separators=(",", ":")
    )


# NF-2026-02425: wall-clock seconds per accept sub-phase. A medium accept took
# ~190-234 s and only its ~42 s of neighbour tests could be attributed, because
# nothing timed the rest. Measurement only: the MCP accept tool binds one
# recorder around the whole accept and replies with it under
# ``ACCEPT_PHASE_SECONDS_KEY``. With no recorder bound every phase runs untimed,
# so ``accept_review``'s own reply, refusals and receipts never change.
ACCEPT_PHASE_SECONDS_KEY = "accept_phase_seconds"
# NF-2026-02815: the phase map also carries ``unattributed``, the accept's total
# seconds minus the seconds its named phases cover (never negative). The phase
# that wraps the whole manager call is a container, not a step: it is recorded
# but its own remainder is exactly what is unattributed.
ACCEPT_UNATTRIBUTED_KEY = "unattributed"
ACCEPT_CONTAINER_PHASE = "accept_review"
_ACCEPT_PHASE_RECORDER: contextvars.ContextVar[dict[str, float] | None] = (
    contextvars.ContextVar("aiworkhub_accept_phase_seconds", default=None)
)
# Seconds the named (non-container) phases cover, each counted once: a phase
# nested in another contributes only its own exclusive seconds. One cell per recorder.
_ACCEPT_NAMED_SECONDS: contextvars.ContextVar[list[float] | None] = (
    contextvars.ContextVar("aiworkhub_accept_named_seconds", default=None)
)
# The innermost open phase's cell: seconds spent in the phases nested inside it.
_ACCEPT_PHASE_FRAME: contextvars.ContextVar[list[float] | None] = (
    contextvars.ContextVar("aiworkhub_accept_phase_frame", default=None)
)


@contextlib.contextmanager
def accept_phases_recorded() -> Iterator[dict[str, float]]:
    """Bind a fresh ``{phase: seconds}`` recorder for the accept run inside the block."""
    phases: dict[str, float] = {}
    token = _ACCEPT_PHASE_RECORDER.set(phases)
    named_token = _ACCEPT_NAMED_SECONDS.set([0.0])
    frame_token = _ACCEPT_PHASE_FRAME.set(None)
    try:
        yield phases
    finally:
        _ACCEPT_PHASE_FRAME.reset(frame_token)
        _ACCEPT_NAMED_SECONDS.reset(named_token)
        _ACCEPT_PHASE_RECORDER.reset(token)


@contextlib.contextmanager
def accept_phase(name: str) -> Iterator[None]:
    """Add the block's ``time.monotonic`` seconds to the bound recorder's ``name``.

    Seconds accumulate, so a phase re-run under the promotion lock reports its
    total, and a block that raises still counts what it spent -- which is how a
    refused accept reports exactly the phases it reached. No recorder: a no-op.
    """
    phases = _ACCEPT_PHASE_RECORDER.get()
    named = _ACCEPT_NAMED_SECONDS.get()
    parent = _ACCEPT_PHASE_FRAME.get()
    frame = [0.0]
    frame_token = _ACCEPT_PHASE_FRAME.set(frame)
    started = time.monotonic()
    frame.append(started)  # frame = [seconds in nested phases, this phase's start]
    try:
        yield
    finally:
        elapsed = max(0.0, time.monotonic() - started)
        _ACCEPT_PHASE_FRAME.reset(frame_token)
        if phases is not None:
            phases[name] = phases.get(name, 0.0) + elapsed
            if parent is not None:
                parent[0] += elapsed
            if named is not None and name != ACCEPT_CONTAINER_PHASE:
                named[0] += max(0.0, elapsed - frame[0])


def accept_phase_credit(name: str, seconds: float) -> float:
    """Attribute ``seconds`` already spent inside the open phase to a nested phase ``name``.

    NF-2026-03014: for time a caller measured itself (a host-slot wait read off
    the rows) inside a phase that cannot be split by opening one. The credit is
    clamped to what the open phase has not yet attributed, so named seconds never
    exceed wall time, and each moment is still counted once. Returns what was
    credited; with no recorder or no open phase, ``0.0``.
    """
    phases = _ACCEPT_PHASE_RECORDER.get()
    frame = _ACCEPT_PHASE_FRAME.get()
    named = _ACCEPT_NAMED_SECONDS.get()
    if phases is None or frame is None or len(frame) < 2:
        return 0.0
    room = max(0.0, time.monotonic() - frame[1] - frame[0])
    credited = min(max(0.0, float(seconds)), room)
    if credited <= 0.0:
        return 0.0
    phases[name] = phases.get(name, 0.0) + credited
    frame[0] += credited
    if named is not None and name != ACCEPT_CONTAINER_PHASE:
        named[0] += credited
    return credited


def declared_slot_wait_seconds(rows: Any) -> float:
    """Host-slot seconds the declared batches in ``rows`` queued (the longest one, else 0.0).

    ``host_heavy_slots.slotted`` stamps its batch's own wait on every row it
    returns as ``host_slot_wait_seconds``; the batches of one run share that
    wait, so the longest is a floor of the time queued, never more than elapsed.
    """
    waits = [
        float(row["host_slot_wait_seconds"])
        for row in (rows if isinstance(rows, (list, tuple)) else ())
        if isinstance(row, Mapping)
        and isinstance(row.get("host_slot_wait_seconds"), (int, float))
        and not isinstance(row.get("host_slot_wait_seconds"), bool)
    ]
    return max(waits, default=0.0)


def accept_total_started() -> float:
    """The clock reading an accept's total seconds are measured from."""
    return time.monotonic()


def phases_with_unattributed(phases: dict[str, float], started: float) -> dict[str, float]:
    """A copy of ``phases`` plus ``unattributed``: total since ``started`` minus named seconds.

    Named seconds count each moment once (a phase nested in another adds only
    its own remainder) and leave out the container phase. Never negative. The
    recorder itself is not changed.
    """
    total = max(0.0, time.monotonic() - started)
    named = _ACCEPT_NAMED_SECONDS.get()
    if named is not None:
        covered = named[0]
    else:
        covered = sum(
            seconds for phase, seconds in phases.items() if phase != ACCEPT_CONTAINER_PHASE
        )
    return {**phases, ACCEPT_UNATTRIBUTED_KEY: max(0.0, total - covered)}


# NF-2026-02661: the caller's in-process canonical-tree section. The MCP accept
# tool binds an ``enter`` callable here and ``accept_review`` calls it just
# before taking the promotion lock -- after its unlocked validation -- so
# accepts of different cards validate concurrently and serialize only from
# promotion on. ``enter`` keeps the section until the binder leaves it (after
# its accept commit), never when ``accept_review`` returns, and answers a
# refusal dict instead of waiting without bound. Nothing bound: a no-op.
_PROMOTION_SECTION: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "aiworkhub_promotion_section", default=None
)


@contextlib.contextmanager
def promotion_section_bound(enter: Any) -> Iterator[None]:
    """Bind ``enter() -> refusal | None`` as the promotion section inside the block."""
    token = _PROMOTION_SECTION.set(enter)
    try:
        yield
    finally:
        _PROMOTION_SECTION.reset(token)


def promotion_section_enter() -> dict[str, Any] | None:
    """Enter the bound promotion section; its refusal, or None (also when unbound)."""
    enter = _PROMOTION_SECTION.get()
    if enter is None:
        return None
    refusal = enter()
    return dict(refusal) if isinstance(refusal, Mapping) else None


def _reviewer_finding_path(finding: Mapping[str, Any], finding_id: str) -> str:
    """The repo-relative path a sealed reviewer finding cites, or ``""``.

    Read from the sealed receipt behind one ``_correctable_findings`` entry, whose
    findings name their place under ``evidence_reference`` only; a finding that
    cites no path yields ``""``, which never matches a commit path.
    """
    receipt = finding.get("reviewer_receipt")
    report = receipt.get("report") if isinstance(receipt, Mapping) else None
    rows = report.get("findings") if isinstance(report, Mapping) else None
    raw_id = finding_id.split(":", 2)[-1]
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, Mapping) and str(row.get("id") or "") == raw_id:
            reference = row.get("evidence_reference")
            cited = reference.get("path") if isinstance(reference, Mapping) else None
            if isinstance(cited, str):
                return cited.replace("\\", "/").removeprefix("./")
    return ""


def _hand_finding_entry(entry: str, known: Mapping[str, Any]) -> tuple[str, str | None]:
    """``(finding id, fix path or None)`` of one hand ``finding_ids`` entry (NF-2026-03389).

    ``reviewer:<lens>:<id>@<repo path>`` names the file in which the commit fixed
    the finding. The split is at the LAST ``@`` and only when the whole entry is
    not itself a known finding id.
    """
    if entry in known:
        return entry, None
    head, separator, tail = entry.rpartition("@")
    if separator and head.strip() and tail.strip():
        return head.strip(), tail.strip().replace("\\", "/").removeprefix("./")
    return entry, None


def _hand_promotion_finding_correction(
    finding_ids: Sequence[str],
    *,
    reviewers: list[dict[str, Any]],
    reviewer_request_ids: list[str] | None,
    dispositions: list[Mapping[str, Any]],
    commit_paths: Sequence[str],
    confirm_high_risk: bool,
) -> tuple[dict[str, Any], str]:
    """NF-2026-03275: the reviewer findings a verified hand commit fixed.

    Returns ``({finding_ids, implicitly_confirmed_finding_ids, finding_fix_paths},
    "")`` -- the record shape ``_refinement_blockers`` already lifts from, so no
    second lifting rule exists -- or ``(detail, reason)``. Each id passes the ONE
    correctability policy ``manager_correction.finding_ids`` passes
    (:func:`_correctable_finding_refusal`: unknown, ambiguous, critical,
    dismissed, lens/severity) and must cite a path the commit touched; a
    finding citing no path is refused, never assumed fixed.

    NF-2026-03389: an entry may be ``<finding id>@<path>``, the commit's file that
    fixed it (it must be a commit path); ``finding_fix_paths`` records those.
    The same finding named with two different paths is refused. Every entry is
    judged before the first refusal is returned, so ``detail`` names every
    untouched finding (``untouched_findings``), the commit's ``touched_paths``
    and the ``next_call`` to send back, each bounded.
    """
    from .process_launcher_acceptance import (
        HAND_PROMOTION_FINDING_PATH_CONFLICT,
        HAND_PROMOTION_FINDING_PATH_NOT_TOUCHED,
        hand_promotion_bounded,
    )

    findings, counts = _correctable_findings(reviewers, reviewer_request_ids)
    stored = _stored_dispositions_by_finding(dispositions)
    touched = set(commit_paths)
    named: dict[str, set[str | None]] = {}
    for entry in finding_ids:
        finding_id, fix_path = _hand_finding_entry(str(entry), findings)
        named.setdefault(finding_id, set()).add(fix_path)
    implicit: list[str] = []
    fix_paths: dict[str, str] = {}
    untouched: list[dict[str, str]] = []
    first = ""
    for finding_id in sorted(named):
        if len(named[finding_id]) > 1:
            first = first or f"{HAND_PROMOTION_FINDING_PATH_CONFLICT}:{finding_id}"[:200]
            continue
        (fix_path,) = named[finding_id]
        refusal, is_implicit = _correctable_finding_refusal(
            finding_id,
            findings,
            counts,
            stored,
            confirm_high_risk=confirm_high_risk,
        )
        if refusal:
            first = first or refusal
            continue
        cited = (
            fix_path
            if fix_path is not None
            else _reviewer_finding_path(findings[finding_id], finding_id)
        )
        if cited not in touched:
            first = first or f"{HAND_PROMOTION_FINDING_PATH_NOT_TOUCHED}:{finding_id}"[:200]
            untouched.append({"finding_id": finding_id, "cited_path": cited})
            continue
        if fix_path is not None:
            fix_paths[finding_id] = fix_path
        if is_implicit:
            implicit.append(finding_id)
    if first:
        if not untouched:
            return {}, first
        lost = {row["finding_id"] for row in untouched}
        resend = []
        for finding_id in sorted(named):
            only = next(iter(named[finding_id])) if len(named[finding_id]) == 1 else None
            if finding_id in lost:
                resend.append(f"{finding_id}@<path>")
            else:
                resend.append(f"{finding_id}@{only}" if only else finding_id)
        return {
            **hand_promotion_bounded("untouched_findings", untouched),
            **hand_promotion_bounded("touched_paths", sorted(touched)),
            "next_call": hand_promotion_bounded("finding_ids", resend),
        }, first
    return {
        "finding_ids": sorted(named),
        "implicitly_confirmed_finding_ids": implicit,
        "finding_fix_paths": fix_paths,
    }, ""


def _hand_promotion_review_gate(
    self: Any,
    *,
    card: dict[str, Any],
    task_id: str,
    request_id: str,
    terminal_review: Mapping[str, Any],
    evidence: Mapping[str, Any],
    verified: Mapping[str, Any],
    quality_evidence_module: Any,
    requested_risk_tier: str | None,
    risk_signals: list[str] | None,
    reviewer_request_ids: list[str] | None,
    confirm_high_risk: bool,
    confirm_destructive_change: bool,
    hand_finding_ids: Sequence[str] = (),
    hand_promotion: Mapping[str, Any] | None = None,
    hand_outcome: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """NF-2026-02524: the reviewer/risk decision ``accept_review`` makes, for a hand commit.

    No second policy: the destructive diff, the protected-path literal rule and
    signal, ``derive_risk_signals`` plus the manager's ``risk_signals``, the
    upward-only tier fold (``effective_requested_risk_tier``, which keeps the
    finalizer's sealed tier as a floor), the sealed reviewer rows and bound
    finding dispositions, ``accept_reviewer_verdict`` (required lenses,
    blocking findings, ``confirm_high_risk``, ``confirm_destructive_change``)
    and ``accept_gate_blockers`` are the writable path's own helpers, refusing
    with its own error names. They judge the verified commit's paths; the
    destructive diff compares the commit's first parent -- materialized through
    git's own smudge filters, so a CRLF checkout is not an EOL flip -- with
    canonical, already proven clean against HEAD. Only the retained-worktree
    byte gates are absent, so EVERY fold blocker refuses here: no later
    combined-tree stage exists to clear one. ``None`` when nothing blocks;
    nothing is written either way. ``quality_evidence_module`` is the caller's
    re-bound ``process_launcher.quality_evidence`` seam.
    """
    import tempfile
    from pathlib import Path as _Path

    from . import protected_paths_gate
    from . import sdlc_attribution as attribution
    from .process_launcher_acceptance import HAND_PROMOTION_PATHS_UNREADABLE

    qe = quality_evidence_module
    commit_paths = [str(path) for path in verified.get("commit_paths") or ()]
    parent = str(verified.get("parent_sha") or "")

    def refuse(error: str, **extra: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "error": error,
            "request_id": request_id,
            "task_id": task_id,
            "promoted_paths": [],
            **extra,
        }

    stored_hashes = evidence.get("changed_path_hashes")
    if not isinstance(stored_hashes, dict) or not stored_hashes:
        return refuse("evidence_changed_hashes_missing")
    if not commit_paths or not attribution.safe_git_oid(parent):
        return refuse(HAND_PROMOTION_PATHS_UNREADABLE)
    try:
        with tempfile.TemporaryDirectory(prefix="aiworkhub-hand-promotion-") as scratch:
            baseline = _Path(scratch)
            for relative in commit_paths:
                rc, listing = attribution.git_run(
                    self.repo, "--literal-pathspecs", "ls-tree", "-z", parent, "--", relative
                )
                if rc != 0:
                    return refuse(f"{HAND_PROMOTION_PATHS_UNREADABLE}:{relative}")
                if not listing.strip(b"\0"):
                    continue  # added by the commit: there is no baseline to lose
                rc, blob = attribution.git_run(
                    self.repo, "cat-file", "--filters", f"{parent}:{relative}"
                )
                if rc != 0:
                    return refuse(f"{HAND_PROMOTION_PATHS_UNREADABLE}:{relative}")
                target = baseline / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(blob)
            destructive_checks = list(
                qe.run_destructive_diff_checks(
                    baseline, self.repo, changed_paths=commit_paths
                )
            )
    except OSError as exc:
        return refuse(f"hand_promotion_baseline_unreadable:{type(exc).__name__}")
    try:
        protected_patterns = protected_paths_gate.load_protected_patterns(self.repo)
    except quality_evidence.MalformedConfigError as exc:
        return refuse("protected_paths_list_unreadable:" + str(exc)[:300])
    glob_only_protected = protected_paths_gate.glob_only_protected(
        card, commit_paths, protected_patterns
    )
    if glob_only_protected:
        return refuse(
            "protected_path_requires_literal_allowed_writes:" + glob_only_protected[0][:300]
        )
    try:
        risk_profile, _signals = derive_effective_risk_profile(
            self.repo,
            card,
            commit_paths,
            requested_risk_tier=requested_risk_tier,
            extra_signals=risk_signals or (),
            destructive_checks=destructive_checks,
            protected_patterns=protected_patterns,
            qe=qe,
        )
    except (KeyError, TypeError, ValueError) as exc:
        return refuse(f"risk_profile_unavailable:{type(exc).__name__}:{exc}"[:300])
    owner_approval_required = qe.repository_requires_explicit_human_approval(self.repo)
    reviewers, _replay_packets = accept_reviewer_rows(self, card, task_id, request_id)
    dispositions = bound_finding_dispositions(
        self,
        task_id,
        request_id,
        candidate_sha256=_disposition_candidate_sha256(card, task_id, request_id),
        receipt_sha256_by_reviewer=_sealed_receipt_sha256(reviewers),
    )
    # NF-2026-03275: findings the manager names as fixed by this very commit.
    hand_correction: dict[str, Any] = {}
    if hand_finding_ids:
        hand_correction, finding_refusal = _hand_promotion_finding_correction(
            hand_finding_ids,
            reviewers=reviewers,
            reviewer_request_ids=reviewer_request_ids,
            dispositions=dispositions,
            commit_paths=commit_paths,
            confirm_high_risk=bool(confirm_high_risk),
        )
        if finding_refusal:
            # NF-2026-03389: ``hand_correction`` is then the refusal's detail lists.
            return refuse(finding_refusal, **hand_correction)
        # The fold's lift reads the plain ids; the fix paths are recorded, never folded.
        fix_paths = hand_correction.pop("finding_fix_paths", {})
        if hand_outcome is not None:
            hand_outcome["finding_ids"] = list(hand_correction["finding_ids"])
            hand_outcome["finding_fix_paths"] = dict(fix_paths)
    fold = accept_reviewer_verdict(
        self,
        task_id=task_id,
        request_id=request_id,
        reviewers=reviewers,
        reviewer_request_ids=reviewer_request_ids,
        risk_profile=risk_profile,
        terminal_substatus=str(terminal_review.get("substatus") or ""),
        confirm_high_risk=bool(confirm_high_risk),
        explicit_human_approval=False,
        repository_requires_explicit_human_approval=owner_approval_required,
        destructive_blockers=[
            check.check_id
            for check in destructive_checks
            if check.status == qe.STATUS_FAILED
        ],
        confirm_destructive_change=bool(confirm_destructive_change),
        # The binding the reviewers saw: the SEALED candidate.
        candidate_changed_path_hashes=sealed_reviewer_binding_hashes(stored_hashes),
        **({"finding_dispositions": dispositions} if dispositions else {}),
        # NF-2026-03275: the named findings enter the fold's own lift, not a second rule.
        **({"manager_correction": hand_correction} if hand_correction else {}),
        # NF-2026-03285: admits promotion_conflict only; ``None`` for a review_ready card.
        hand_promotion=hand_promotion,
    )
    blockers = [
        *fold["blockers"],
        *accept_gate_blockers(self.repo, task_id=task_id, request_id=request_id, card=card),
    ]
    # NF-2026-03285: with the missing-lens blocker waived (no reviewer can be bound to
    # a promotion_conflict), the critical tier must still be refused explicitly --
    # ``confirm_high_risk`` never clears it. High keeps its explicit_human_approval fold.
    from .task_engine import hand_promotion_admits_substatus

    if hand_promotion_admits_substatus(
        terminal_review.get("substatus"), hand_promotion
    ) and str(risk_profile.get("effective_tier") or "") == "critical":
        blockers.append(_blocker("hand_promotion_critical_tier_refused", "critical"))
    if not blockers:
        return None
    return refuse(
        str(blockers[0]["error"]),
        accept_blockers=blockers,
        reviewer_request_ids=fold["reviewer_request_ids"],
        required_reviewer_lenses=fold["required_reviewer_lenses"],
        reviewer_lenses=fold["per_lens"],
        effective_risk_tier=str(risk_profile.get("effective_tier") or ""),
        requested_risk_tier=effective_requested_risk_tier(card, requested_risk_tier),
    )


# The seams are runtime names only.  ``Any`` and ``_WorkerWorkspaceT`` appear
# solely in annotations -- which ``from __future__ import annotations`` leaves
# as strings -- so they are resolved from this module's own imports and are
# deliberately NOT re-bound below.  A name that is never evaluated cannot carry
# a monkeypatch, and shadowing it here would only hide it from the type checker.
#
# THIS module's own names are the second group.  They were never in
# ``process_launcher``, so there is no seam to preserve and re-binding them off
# ``_pl`` would raise ``AttributeError``; a test that patches one patches it
# here, where it lives.  Two kinds qualify: helpers defined in this module, and
# a sibling module imported here and nowhere else on the launcher.  They are
# declared all the same, because the invariant the seam test protects is "no
# global enters this body unannounced" -- and a name that belongs to neither
# list is exactly the drift it exists to catch.
ACCEPT_REVIEW_LOCAL_NAMES: tuple[str, ...] = (
    "accept_failure_cause",
    "hidden_unicode_gate",
    "reviewer_hub_inspection",
    "_receipt_candidate_key",
    "_store_other_candidate_report_digests",
    "accept_gate_blockers",
    "_accept_in_flight_marker",
    "_canonical_delta_hashes",
    "_canonical_drift_paths",
    "_canonical_head_oid",
    "_dirty_at_seed_refusal",
    # NF-2026-03020: promotion's conflict decision, before any validation.
    "_promotion_conflict_refusal",
    "_finalizer_validation_reuse",
    "_PROMOTION_LOCK_WAIT_ATTEMPTS",
    # NF-2026-02667: the certain blind-lens refusal that skips the neighbour stage.
    "certain_blind_refusal",
    # NF-2026-01189: lenses a correction's repaired gate check may still clear.
    "correction_clearable_blind_lenses",
    # NF-2026-03006: the hashes a decided candidate's risk signals are read from.
    "decided_candidate_path_hashes",
    # NF-2026-02664: the already-decided finding filter for needfix_candidates.
    "drop_decided_needfix_candidates",
    # NF-2026-02661: the bound canonical-tree section, entered before promotion.
    "promotion_section_enter",
    "_reply_with_correction_restored",
    # NF-2026-02543: the one restore guard and the sealed correction set.
    "_CorrectionRestoreGuard",
    "sealed_correction_candidate",
    "_validation_neighbourhood_touched",
    "_accept_manager_identity",
    "_restore_correction_originals",
    "_receipt_sha256",
    "_union_validations_once",
    "_sealed_receipt_sha256",
    "_stale_inputs_touching_candidate",
    "_disposition_candidate_sha256",
    "bound_finding_dispositions",
    # NF-2026-01114: the clean-accept learning fact on the accept receipt.
    "is_clean_accept_for_learning",
    "LEARNING_CLEAN_ACCEPT_KEY",
    "contextlib",
    "create_supplemental_inspection_rounds",
    # NF-2026-02641: the one tier/lens/approval derivation, and the requested
    # tier ``accept_review`` echoes in its receipts.
    "effective_requested_risk_tier",
    "derive_effective_risk_profile",
    "accept_reviewer_verdict",
    "_latest_request_identity_event",
    "_reviewer_decided_event",
    "manager_skill_tools",
    "module_size_ratchet_blockers",
    "record_accept_finding_dispositions",
    "accept_reviewer_rows",
    "sealed_review_packet",
    "server_derived_risk_tier",
    "supplemental_rounds_completed",
    "validate_manager_correction",
    # NF-2026-02821: confirms the undisposed findings a correction names.
    "record_implicit_confirmations",
    "VALIDATION_ROW_ID_PREFIX",
    "MANAGER_EVIDENCE_ID_PREFIX",
    "validation_failed_source_evidence",
    "_admitted_reviewer_target",
    "_reviewer_target_split",
    "replay_overlay_unreachable",
    "retained_sealed_binding",
    "_stored_hash_mismatch_refusal",
    "accept_phase",
    # NF-2026-03014: the slot-wait credit the declared-validation phase records.
    "accept_phase_credit",
    "declared_slot_wait_seconds",
    "sealed_reviewer_binding_hashes",
    "sealed_binding_blind_lenses",
    "accepted_reviewer_sealed_inputs",
    "manager_correction_refusal_error",
    # NF-2026-01104: imported from ``manager_correction_patch``, its owner.
    "CREATED_PATHS_KEY",
    "DELETED_PATHS_KEY",
    "ManagerCorrectionError",
    "correction_identity",
    "receipt_with_correction",
    "unsealed_correction_paths",
    "widen_workspace_for_created",
    "write_corrected_candidate",
    # NF-2026-02524: the hand-promotion payload, set by accept_review_hand_promotion,
    # its reviewer/risk gate and the verified-manager rule it shares with a correction.
    "_HAND_PROMOTION_PAYLOAD",
    "_hand_promotion_review_gate",
    "_verified_manager_identity",
)

ACCEPT_REVIEW_SEAM_NAMES: tuple[str, ...] = (
    "GitCommandTimeout",
    "LaunchRejected",
    "Mapping",
    "Path",
    "WorkerWorkspace",
    "WorkspaceError",
    "_accepted_outcome_receipt",
    "_canonical_task_status",
    "_card_is_readonly_quality_review",
    "_card_is_readonly_research",
    "_changed_path_hashes",
    "_declared_validation_commands",
    "_enforce_behavioral_gate",
    "_finished_acceptance_result",
    "_parse_card",
    "_path_manifest",
    "_readonly_research_result_evidence",
    "_run_declared_validations",
    "_run_full_snapshot_validations",
    "_utcnow",
    "_verified_accepted_quality_review_receipt",
    "_verified_quality_review_receipt",
    "_worker_workspace",
    "assert_gc_safe_workspace_shape",
    "cleanup_workspace",
    "core",
    "create_combined_validation_workspace",
    "enforce_scope",
    "evidence_levels",
    "json",
    "learning_commit",
    "quality_evidence",
    "task_engine",
    "validate_required_outputs",
)

# NF-2026-02524: ``ProcessManager.accept_review`` is a fixed-signature delegation
# whose signature is asserted equal to :func:`accept_review`'s, so the hand
# promotion payload reaches that body through this variable, set only by
# :func:`accept_review_hand_promotion` for the length of one call.
_HAND_PROMOTION_PAYLOAD: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "aiworkhub_accept_hand_promotion", default=None
)


def accept_review_hand_promotion(
    self: Any,
    request_id: str,
    task_id: str,
    *,
    hand_promotion: Any,
    confirm_destructive_change: bool = False,
    requested_risk_tier: str | None = None,
    risk_signals: list[str] | None = None,
    reviewer_reports: list[dict[str, Any]] | None = None,
    reviewer_request_ids: list[str] | None = None,
    confirm_high_risk: bool = False,
    manager_correction: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Finish one review-first request whose candidate was committed by hand.

    ``hand_promotion`` is ``{"commit_sha": str, "reason": str}``. It runs the
    one :func:`accept_review` -- same in-flight marker, request lock and
    request/claim/review-state checks, same reviewer/risk fold -- and then,
    instead of the retained-worktree byte gates,
    :func:`process_launcher_acceptance.verify_hand_promotion` proves the commit
    is an ancestor of HEAD newer than the request's base, touches only
    ``allowed_writes`` and that canonical bytes equal HEAD. The card finishes
    with a receipt carrying ``hand_promotion``; nothing is promoted. Refused
    before anything is read when the reason is empty or a
    ``manager_correction`` is also given. Every other accept parameter is
    handed to :func:`accept_review` unchanged.
    """
    if hand_promotion is None:
        return {
            "ok": False,
            "error": "hand_promotion_invalid:missing",
            "request_id": request_id,
            "task_id": task_id,
        }
    token = _HAND_PROMOTION_PAYLOAD.set(hand_promotion)
    try:
        return accept_review(
            self,
            request_id,
            task_id,
            confirm_destructive_change=confirm_destructive_change,
            requested_risk_tier=requested_risk_tier,
            risk_signals=risk_signals,
            reviewer_reports=reviewer_reports,
            reviewer_request_ids=reviewer_request_ids,
            confirm_high_risk=confirm_high_risk,
            manager_correction=manager_correction,
        )
    finally:
        _HAND_PROMOTION_PAYLOAD.reset(token)


@accept_failure_cause.record_accept_failures
def accept_review(
    self,
    request_id: str,
    task_id: str,
    *,
    confirm_destructive_change: bool = False,
    requested_risk_tier: str | None = None,
    risk_signals: list[str] | None = None,
    reviewer_reports: list[dict[str, Any]] | None = None,
    reviewer_request_ids: list[str] | None = None,
    confirm_high_risk: bool = False,
    manager_correction: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Coordinator/write-gated acceptance of one ``review_ready`` request.

    This is Phase 2 of the review-first lifecycle: ``_finalize_isolated_request``
    already retained the isolated worktree and recorded every check's
    evidence on the canonical card's ``terminal_review`` (changed paths +
    hashes, required outputs, validation, the worker MCP gate, and the
    exact request/task/runner/topic identity). Nothing before this method
    may ever touch the canonical repo for a review-first request.  Every
    precondition below is required; any failure leaves the canonical repo
    untouched and the task in ``review`` with the reason returned as
    ``error``.  A retry after this method already promoted and finished
    the exact same request returns ``already_accepted`` instead of
    re-promoting or re-validating anything.

    ``requested_risk_tier`` and ``risk_signals`` are manager-owned inputs, and
    both are OVERRIDES that may only tighten. ``requested_risk_tier=None`` --
    the default -- means "the tier the finalizer already measured for this
    candidate" (:func:`server_derived_risk_tier`); an explicit tier is folded
    over that with :func:`effective_requested_risk_tier`, which takes the
    higher of the two, so naming a tier can add review and can never remove it.
    Medium-and-higher profiles materialize a fresh combined-tree workspace
    and fail closed without the required read-only reviewer reports.
    High/critical profiles additionally require ``confirm_high_risk``.

    ``reviewer_request_ids=None`` -- the default -- means "every verified
    reviewer child bound to this exact (request_id, task_id)", which the server
    already knows: the manager retyped them in 135 of 159 measured calls. An
    explicit list overrides that set, and an explicit ``[]`` excludes every
    reviewer. Whichever way they are chosen, EVERY id is still verified here by
    request id against its own sealed receipt -- defaulting changes who types
    the ids, never what is proven about them.

    ``manager_correction`` -- ``None`` by default, in which case every path
    below behaves exactly as it did before NF-2026-01436 -- is a unified diff
    the verified manager applies ON TOP of the sealed candidate, naming the
    confirmed non-blocking findings it repairs:
    ``{"patch": <unified diff>, "finding_ids": ["reviewer:<lens>:<id>", ...],
    "reason": str}``. It is validated by :func:`validate_manager_correction`
    BEFORE any promotion or state change and refuses with one typed
    ``manager_correction_invalid:<reason>``; a named confirmed finding's
    ``refinement_required`` blocker is then lifted, the corrected bytes are what
    the declared validations and the mechanical gate judge, and the
    accepted-outcome receipt binds the patch digest together with the candidate
    and corrected hashes. A blocking-severity finding is never lifted, and the
    reviewer receipts stay bound to the sealed candidate they actually read.

    A hand promotion (NF-2026-02524) enters through
    :func:`accept_review_hand_promotion`, which hands this body the payload;
    see that function. Without it every path here is unchanged.
    """
    # Every module-level name this function used while it lived in
    # ``process_launcher`` is re-bound here from that exact module object, so a
    # ``monkeypatch.setattr(process_launcher, name, ...)`` seam still reaches the
    # code below.  The list is the function's complete free-variable set and is
    # asserted against it by ``test_process_launcher_accept_review.py``; nothing
    # in the body was rewritten to get here.
    from . import process_launcher as _pl

    GitCommandTimeout = _pl.GitCommandTimeout
    LaunchRejected = _pl.LaunchRejected
    Mapping = _pl.Mapping
    Path = _pl.Path
    WorkerWorkspace = _pl.WorkerWorkspace
    WorkspaceError = _pl.WorkspaceError
    _accepted_outcome_receipt = _pl._accepted_outcome_receipt
    _canonical_task_status = _pl._canonical_task_status
    _card_is_readonly_quality_review = _pl._card_is_readonly_quality_review
    _card_is_readonly_research = _pl._card_is_readonly_research
    _changed_path_hashes = _pl._changed_path_hashes
    _declared_validation_commands = _pl._declared_validation_commands
    _enforce_behavioral_gate = _pl._enforce_behavioral_gate
    _finished_acceptance_result = _pl._finished_acceptance_result
    _parse_card = _pl._parse_card
    _path_manifest = _pl._path_manifest
    _readonly_research_result_evidence = _pl._readonly_research_result_evidence
    _run_declared_validations = _pl._run_declared_validations
    _run_full_snapshot_validations = _pl._run_full_snapshot_validations
    _utcnow = _pl._utcnow
    _verified_accepted_quality_review_receipt = _pl._verified_accepted_quality_review_receipt
    _verified_quality_review_receipt = _pl._verified_quality_review_receipt
    _worker_workspace = _pl._worker_workspace
    assert_gc_safe_workspace_shape = _pl.assert_gc_safe_workspace_shape
    cleanup_workspace = _pl.cleanup_workspace
    core = _pl.core
    create_combined_validation_workspace = _pl.create_combined_validation_workspace
    enforce_scope = _pl.enforce_scope
    evidence_levels = _pl.evidence_levels
    json = _pl.json
    learning_commit = _pl.learning_commit
    quality_evidence = _pl.quality_evidence
    task_engine = _pl.task_engine
    validate_required_outputs = _pl.validate_required_outputs
    # NF-2026-02524: a hand-promotion payload is refused before any lock,
    # marker or read when it is empty-reasoned, malformed or combined with a
    # manager correction; the branch itself runs after the identity checks.
    from functools import partial
    from types import SimpleNamespace

    from .process_launcher_acceptance import (
        HAND_PROMOTION_MANAGER_UNVERIFIED,
        accept_hand_promotion,
        hand_promotion_payload_refusal,
    )

    hand_promotion = _HAND_PROMOTION_PAYLOAD.get()
    hand_refusal = hand_promotion_payload_refusal(hand_promotion, manager_correction)
    if hand_refusal:
        return {
            "ok": False,
            "error": hand_refusal,
            "request_id": request_id,
            "task_id": task_id,
        }
    # A no-change research/reviewer task never promotes repository bytes.
    # A bounded pre-read selects a per-request lock for that case so it
    # does not wait behind an unrelated writable promotion. Every identity
    # and evidence check is repeated below while the selected lock is held.
    readonly_lock_path = False
    try:
        pre_events = self._request_events(request_id)
        pre_latest = pre_events[-1] if pre_events else {}
        pre_card = _parse_card(self._show_task(task_id), task_id)
        pre_evidence = (pre_card.get("terminal_review") or {}).get("evidence") or {}
        readonly_lock_path = bool(
            str(pre_latest.get("task_id") or "") == task_id
            and _canonical_task_status(pre_card) == "review"
            and (
                _card_is_readonly_quality_review(pre_card)
                or _card_is_readonly_research(pre_card)
            )
            and pre_evidence.get("changed_paths") in ([], None)
        )
    except (LaunchRejected, AttributeError, TypeError):
        readonly_lock_path = False
    # NF-2026-02026: only the read-only path takes a lock here. The writable path
    # validates outside the promotion lock and enters it just before promoting.
    acceptance_lock = self._request_lock(request_id) if readonly_lock_path else None
    # NF-2026-01626: claimed before either lock, so a duplicate of an accept
    # that is still validating answers ``accept_in_progress`` at once instead
    # of queueing on those locks for the length of that validation. A refused
    # claim ran nothing and wrote nothing; a granted one is released by the
    # ``with`` below on every exit, success and exception alike.
    accept_started_at = _pl._utcnow()
    in_flight = _accept_in_flight_marker(self, task_id, request_id)
    if in_flight.refusal is not None:
        return in_flight.refusal
    held = contextlib.ExitStack()
    held.enter_context(in_flight)
    if acceptance_lock is not None:
        try:
            held.enter_context(acceptance_lock)
        except BaseException:
            held.close()
            raise

    def _enter_promotion_lock():
        """Hold the promotion lock in ``held``; the ``promotion_busy`` reply if not.

        NF-2026-02026: the lock order is now request-then-promotion (it was
        promotion-then-request), and no inversion exists because this accept is
        the only taker of the promotion lock: finalization, retention GC
        (``_gc_finalized_workspace``) and reviewer recovery take a request lock
        and never this one, and once this one is held the accept acquires no
        further request lock, so nothing can hold it while waiting on a request
        lock that another promotion waiter owns.

        NF-2026-02006: a wait that timed out names its holder as ``{ok: false,
        error: promotion_busy, ...}`` instead of a raw errno string.

        NF-2026-02661: the bound in-process promotion section (the accept
        tool's canonical-tree section) is entered first, so every taker orders
        it before this cross-process lock; its refusal is answered like a
        ``promotion_busy`` one, nothing promoted.
        """
        section_refusal = promotion_section_enter()
        if section_refusal is not None:
            return {**section_refusal, "request_id": request_id, "task_id": task_id}
        busy_reply = None
        for _attempt in range(_PROMOTION_LOCK_WAIT_ATTEMPTS):
            try:
                # A @contextmanager generator's body has not run yet, so the only
                # TypeError here is a seam stub written as ``def _promotion_lock(self)``.
                try:
                    promotion_lock = self._promotion_lock(task_id=task_id, request_id=request_id)
                except TypeError:
                    promotion_lock = self._promotion_lock()
                held.enter_context(promotion_lock)
                return None
            except _pl.PromotionBusy as busy:
                busy_reply = {
                    "ok": False, **busy.diagnostic, "request_id": request_id, "task_id": task_id,
                }
        return busy_reply
    # NF-2026-01515: the writable path must also hold the per-request lock so
    # retention GC (_gc_finalized_workspace) cannot quarantine this workspace
    # mid-correction; the read-only path already holds that lock alone.
    # NF-2026-02543: ``correction_restore`` is the innermost item, so its exit
    # restores the retained worktree before either lock is released.
    correction_restore = _CorrectionRestoreGuard()
    with held, (
        contextlib.nullcontext()
        if readonly_lock_path
        else self._request_lock(request_id)
    ), correction_restore:
        if reviewer_reports:
            return {
                "ok": False,
                "error": "unverified_reviewer_reports_forbidden",
                "request_id": request_id,
                "task_id": task_id,
            }
        events = self._request_events(request_id)
        if not events:
            return {"ok": False, "error": "request_not_found", "request_id": request_id}
        latest_observed = events[-1]
        if str(latest_observed.get("task_id") or "") != task_id:
            return {
                "ok": False,
                "error": "request_task_identity_mismatch",
                "request_id": request_id,
                "task_id": task_id,
            }
        latest = _latest_request_identity_event(events, task_id)
        if latest is None:
            return {
                "ok": False,
                "error": "request_identity_incomplete",
                "request_id": request_id,
                "task_id": task_id,
            }
        runner = str(latest.get("runner") or "")
        topic = str(latest.get("topic") or "")

        try:
            card = _parse_card(self._show_task(task_id), task_id)
        except LaunchRejected as exc:
            return {
                "ok": False,
                "error": f"task_lookup_failed:{exc}",
                "request_id": request_id,
                "task_id": task_id,
            }

        finished_result = _finished_acceptance_result(
            self.repo,
            card,
            task_id=task_id,
            request_id=request_id,
            canonical_status=_canonical_task_status,
            close_needfix=self._close_accepted_task_needfix,
        )
        if finished_result is not None:
            return finished_result
        canonical = _canonical_task_status(card)
        if canonical != "review":
            return {
                "ok": False,
                "error": f"task_not_in_review:{canonical}",
                "request_id": request_id,
                "task_id": task_id,
            }
        if card.get("runner") != runner or card.get("topic") != topic:
            return {
                "ok": False,
                "error": "task_identity_mismatch",
                "request_id": request_id,
                "task_id": task_id,
            }
        if card.get("claimed_by") != runner:
            return {
                "ok": False,
                "error": "claim_ownership_mismatch",
                "request_id": request_id,
                "task_id": task_id,
            }

        terminal_review = card.get("terminal_review") or {}
        correction_offered = (
            str(terminal_review.get("substatus") or "") == "validation_failed"
            and manager_correction is not None
        )
        # NF-2026-01845: a validation_failed candidate is admitted ONLY with a
        # manager correction; without one the refusal below is unchanged.
        # NF-2026-01160: this is only the cheap "a correction was offered"
        # pre-check on the RAW payload. The decision is
        # ``validation_failed_correction_admitted`` on the VALIDATED record,
        # inside the fold accept_preview returns too (``accept_fold`` below).
        # NF-2026-03285: a hand_promotion admits exactly promotion_conflict, through
        # the ONE predicate (``task_engine.hand_promotion_admits_substatus``) the
        # reviewer fold and ``task_engine.accept_review`` also use.
        # A local import: ``task_engine`` here is the re-bound seam name, which a
        # test may replace wholesale; the predicate has exactly one definition.
        from .task_engine import (
            HAND_PROMOTION_CONFLICT_SUBSTATUS,
            hand_promotion_admits_substatus,
        )

        hand_conflict_admitted = hand_promotion_admits_substatus(
            terminal_review.get("substatus"), hand_promotion
        )
        if (
            str(terminal_review.get("substatus") or "") != "review_ready"
            and not correction_offered
            and not hand_conflict_admitted
        ):
            # NF-2026-02634: the refusal names the card's status, substatus and
            # claim_epoch (one definition, ``accept_job.card_state``).
            from . import accept_job

            return {
                "ok": False,
                "error": (
                    "terminal_substatus_not_review_ready:"
                    + str(terminal_review.get("substatus") or "")
                    + ":"
                    + accept_job.card_state_text(card)
                ),
                "card_state": accept_job.card_state(card),
                "request_id": request_id,
                "task_id": task_id,
                # NF-2026-03285: only a promotion_conflict card has a way forward.
                **(
                    {
                        "next": "aiworkhub_task_reject_review with to=pending, relaunch=true and a "
                        "reason naming the conflicting files: the worker redoes the merge on current "
                        "canonical; or merge by hand, commit, then "
                        "aiworkhub_agent_accept_review with hand_promotion={commit_sha, reason}"
                    }
                    if str(terminal_review.get("substatus") or "")
                    == HAND_PROMOTION_CONFLICT_SUBSTATUS
                    else {}
                ),
            }
        deterministic = card.get("deterministic_verification") or {}
        if deterministic:
            expected_epoch = str(card.get("claim_epoch") or 0)
            observed_epoch = str(deterministic.get("claim_epoch") or 0)
            if observed_epoch != expected_epoch:
                return {
                    "ok": False,
                    "error": (
                        "deterministic_verification_claim_epoch_mismatch:"
                        f"expected={expected_epoch}:observed={observed_epoch}"
                    ),
                    "request_id": request_id,
                    "task_id": task_id,
                }
        # NF-2026-01194: task_fsm.deterministic_verification reports pass=False
        # for EVERY non-success substatus, validation_failed included, so the
        # correction lane the pre-check above admits could never get past this
        # gate. The same raw condition lets it through; the validated decision
        # stays in fold_accept_blockers, and the declared validations plus the
        # mechanical gate re-run on the CORRECTED bytes later in accept. The
        # claim_epoch check above is unchanged; without a correction this
        # refusal is unchanged.
        if (
            deterministic.get("applicable")
            and not deterministic.get("pass")
            and not correction_offered
            and not hand_conflict_admitted  # NF-2026-03285: same predicate as above
        ):
            return {
                "ok": False,
                "error": "deterministic_verification_failed",
                "request_id": request_id,
                "task_id": task_id,
            }

        evidence = terminal_review.get("evidence") or {}
        request_identity = evidence.get("request_identity") or {}
        if (
            str(request_identity.get("request_id") or "") != request_id
            or str(request_identity.get("task_id") or "") != task_id
            or str(request_identity.get("runner") or "") != runner
            or str(request_identity.get("topic") or "") != topic
        ):
            return {
                "ok": False,
                "error": "evidence_request_identity_mismatch",
                "request_id": request_id,
                "task_id": task_id,
            }

        predecessor = card.get("rework_predecessor")
        residual_identities = (
            predecessor.get("residual_identities")
            if isinstance(predecessor, dict)
            else None
        )
        if residual_identities:
            residual_contract = evidence.get("residual_contract")
            if not isinstance(residual_contract, list) or not residual_contract:
                return {
                    "ok": False,
                    "error": "residual_contract_evidence_missing",
                    "request_id": request_id,
                    "task_id": task_id,
                }
            if any(
                not isinstance(row, dict) or row.get("pass") is not True
                for row in residual_contract
            ):
                return {
                    "ok": False,
                    "error": "residual_contract_evidence_failed",
                    "request_id": request_id,
                    "task_id": task_id,
                }

        intent_snapshot = self._context_write_intent_snapshot(request_id)
        if intent_snapshot.get("ok"):
            pending_intents = int((intent_snapshot.get("counts") or {}).get("pending") or 0)
            if pending_intents:
                return {
                    "ok": False,
                    "error": f"context_write_intents_pending:{pending_intents}",
                    "request_id": request_id,
                    "task_id": task_id,
                    "pending_context_write_intents": [
                        {
                            "intent_id": row.get("intent_id"),
                            "component": row.get("component"),
                            "action": row.get("action"),
                        }
                        for row in intent_snapshot.get("intents") or []
                        if row.get("status") == "pending_manager_review"
                    ],
                }

        if hand_promotion is not None:
            # NF-2026-02524: the candidate is already on canonical in a hand
            # commit. Every request, claim, review-state, residual-contract and
            # write-intent check above has run. The retained-worktree byte gates
            # below (scope re-run, candidate hashes, combined tree, promotion)
            # judge bytes that are no longer what landed, so the commit is
            # verified instead; the reviewer/risk decision is the same fold
            # (``_hand_promotion_review_gate``), with the same refusal names.
            if not core.writes_allowed():
                return {
                    "ok": False,
                    "error": "write_gate_closed",
                    "request_id": request_id,
                    "task_id": task_id,
                }
            # The same verified-manager rule a manager correction applies; an
            # unverified manager is refused before anything is locked or written.
            hand_actor, hand_identity_reason = _verified_manager_identity(self, core, Path)
            if hand_identity_reason:
                return {
                    "ok": False,
                    "error": f"{HAND_PROMOTION_MANAGER_UNVERIFIED}:{hand_identity_reason}",
                    "request_id": request_id,
                    "task_id": task_id,
                }
            hand_evidence = evidence
            if hand_conflict_admitted:
                # NF-2026-03285: a promotion_conflict card seals no attempt-artifact
                # manifest; like validation_failed it lives only on the finalization
                # event and is verified from disk here, never taken on trust.
                try:
                    conflict_manifest, _unused_record = validation_failed_source_evidence(
                        events, evidence
                    )
                    hand_evidence = {
                        **evidence,
                        "attempt_artifact_manifest": self._verify_attempt_artifact_receipt(
                            request_id, conflict_manifest
                        ),
                    }
                except WorkspaceError as exc:
                    return {
                        "ok": False,
                        "error": f"hand_promotion_attempt_artifact_unverified:{exc}"[:500],
                        "request_id": request_id,
                        "task_id": task_id,
                    }
            # NF-2026-03389: the gate hands the plain finding ids and fix paths back here.
            hand_outcome: dict[str, Any] = {}
            return accept_hand_promotion(
                self,
                request_id=request_id,
                task_id=task_id,
                card=card,
                evidence=hand_evidence,
                latest=latest,
                runner=runner,
                topic=topic,
                hand_promotion=hand_promotion,
                actor=hand_actor,
                started_at=accept_started_at,
                seams=SimpleNamespace(
                    task_engine=task_engine,
                    cleanup_workspace=cleanup_workspace,
                    WorkerWorkspace=WorkerWorkspace,
                    assert_gc_safe_workspace_shape=assert_gc_safe_workspace_shape,
                    utcnow=_utcnow,
                    enter_promotion_lock=_enter_promotion_lock,
                    hand_outcome=hand_outcome,
                    run_declared_validations=_run_declared_validations,
                    review_gate=partial(
                        _hand_promotion_review_gate,
                        self,
                        card=card,
                        task_id=task_id,
                        request_id=request_id,
                        terminal_review=terminal_review,
                        evidence=evidence,
                        quality_evidence_module=quality_evidence,
                        requested_risk_tier=requested_risk_tier,
                        risk_signals=risk_signals,
                        reviewer_request_ids=reviewer_request_ids,
                        confirm_high_risk=confirm_high_risk,
                        confirm_destructive_change=confirm_destructive_change,
                        hand_finding_ids=tuple(hand_promotion.get("finding_ids") or ()),
                        hand_promotion=hand_promotion,
                        hand_outcome=hand_outcome,
                    ),
                ),
            )

        workspace_meta = evidence.get("workspace")
        if not isinstance(workspace_meta, dict):
            return {
                "ok": False,
                "error": "evidence_workspace_missing",
                "request_id": request_id,
                "task_id": task_id,
            }
        try:
            workspace = WorkerWorkspace.from_metadata(workspace_meta)
        except (KeyError, TypeError, ValueError) as exc:
            return {
                "ok": False,
                "error": f"evidence_workspace_invalid:{exc}",
                "request_id": request_id,
                "task_id": task_id,
            }
        if workspace.repo != self.repo or workspace.request_id != request_id:
            return {
                "ok": False,
                "error": "workspace_identity_mismatch",
                "request_id": request_id,
                "task_id": task_id,
            }
        try:
            assert_gc_safe_workspace_shape(
                request_id, workspace.path, workspace.home, repo=self.repo
            )
        except WorkspaceError as exc:
            return {
                "ok": False,
                "error": f"unsafe_workspace_shape:{exc}",
                "request_id": request_id,
                "task_id": task_id,
            }
        if workspace.path.is_symlink() or not workspace.path.is_dir():
            return {
                "ok": False,
                "error": "workspace_missing",
                "request_id": request_id,
                "task_id": task_id,
            }
        # NF-2026-02240: opt-in host validation stage; "" for every other card.
        from . import host_validation_stage

        # NF-2026-01159: with a manager correction the stage runs below, once the
        # correction is validated, on the corrected bytes; without one, here.
        if manager_correction is None:
            host_refusal = host_validation_stage.accept_step(
                self.repo, card, request_id, task_id, workspace, evidence
            )
            if host_refusal:
                # NF-2026-01176: the refusal names the stage verdict it read.
                return {
                    "ok": False,
                    "error": host_refusal,
                    "request_id": request_id,
                    "task_id": task_id,
                    "host_stage": host_validation_stage.refusal_detail(self.repo, request_id),
                }

        readonly_quality_review = _card_is_readonly_quality_review(card)
        readonly_research = (
            _card_is_readonly_research(card) and not readonly_quality_review
        )
        readonly_no_change = readonly_research or readonly_quality_review
        # A no-change research/quality-review task has no candidate bytes to
        # correct, so a correction aimed at one is refused before any evidence
        # is read rather than silently ignored on the zero-promotion branches.
        if manager_correction is not None and readonly_no_change:
            return {
                "ok": False,
                "error": "manager_correction_invalid:no_change_task",
                "request_id": request_id,
                "task_id": task_id,
            }
        try:
            # A validation_failed card carries its manifest and (inconclusive)
            # evidence record only on the finalization event; both are still
            # verified from disk below. The inconclusive source level is the
            # reason the correction path re-proves every declared validation,
            # so the minimum-level floor applies to the acceptance record
            # minted here, not to that source record.
            source_manifest = evidence.get("attempt_artifact_manifest")
            source_record = evidence.get("evidence_record")
            if str(terminal_review.get("substatus") or "") == "validation_failed":
                source_manifest, source_record = validation_failed_source_evidence(
                    events, evidence
                )
            attempt_artifact_receipt = self._verify_attempt_artifact_receipt(
                request_id,
                source_manifest,
            )
            terminal_evidence_record = evidence_levels.validate_evidence_record(
                source_record
            )
            minimum_evidence_level = self._minimum_acceptance_evidence_level(
                card,
                readonly_quality_review=readonly_quality_review,
                readonly_research=readonly_research,
            )
            if str(
                terminal_review.get("substatus") or ""
            ) != "validation_failed" and not evidence_levels.meets_evidence_level(
                terminal_evidence_record.evidence_level,
                minimum_evidence_level,
            ):
                raise WorkspaceError(
                    "evidence_level_below_minimum:"
                    f"observed={terminal_evidence_record}:"
                    f"required={minimum_evidence_level}"
                )
            expected_reference = self._attempt_evidence_reference(
                request_id,
                attempt_artifact_receipt,
            )
            if terminal_evidence_record.reference != expected_reference:
                raise WorkspaceError("evidence_record_reference_mismatch")
        except (
            WorkspaceError,
            evidence_levels.EvidenceValidationError,
            TypeError,
        ) as exc:
            return {
                "ok": False,
                "error": f"evidence_level_gate_failed:{exc}",
                "request_id": request_id,
                "task_id": task_id,
            }
        if readonly_lock_path and not readonly_no_change:
            return {
                "ok": False,
                "error": "review_lock_class_changed_retry",
                "request_id": request_id,
                "task_id": task_id,
            }
        stored_hashes = evidence.get("changed_path_hashes")
        if stored_hashes is None and readonly_no_change:
            stored_hashes = {}
        if not isinstance(stored_hashes, dict) or (
            not stored_hashes and not readonly_no_change
        ):
            return {
                "ok": False,
                "error": "evidence_changed_hashes_missing",
                "request_id": request_id,
                "task_id": task_id,
            }
        if readonly_no_change and stored_hashes:
            return {
                "ok": False,
                "error": (
                    "quality_review_changed_hashes_forbidden"
                    if readonly_quality_review
                    else "research_changed_hashes_forbidden"
                ),
                "request_id": request_id,
                "task_id": task_id,
            }

        if not readonly_no_change:
            # Referential evidence is independently recomputed before the
            # write gate opens and before a single candidate byte is
            # promoted.  Stored prose cannot satisfy this gate.
            from . import evidence_instruments

            evidence_audit = evidence_instruments.review_evidence_audit(
                self.repo,
                workspace.path,
                changed_paths=list(evidence.get("changed_paths") or []),
                stored_hashes=stored_hashes,
                required_outputs=list(evidence.get("required_outputs") or []),
            )
            if evidence_audit.get("blocking"):
                return {
                    "ok": False,
                    "error": "review_evidence_audit_failed:"
                    + ",".join(evidence_audit.get("blockers") or [])[:420],
                    "request_id": request_id,
                    "task_id": task_id,
                    "review_evidence_audit": evidence_audit,
                }

        # B919: fail closed before copying any output whenever a declared
        # immutable/dependency input has drifted since the claim-time
        # snapshot (B914 -- a retained-worktree validation had passed
        # against a stale dependency population). Untouched when a task
        # declares no ``immutable_inputs`` at all.
        declared_immutable_inputs = [
            str(p) for p in (evidence.get("immutable_inputs") or [])
        ]
        stale_input_rebased: list[str] = []
        if declared_immutable_inputs:
            stored_input_manifest = evidence.get("immutable_input_manifest")
            if not isinstance(stored_input_manifest, dict):
                return {
                    "ok": False,
                    "error": "stale_input:dependency_manifest_missing",
                    "request_id": request_id,
                    "task_id": task_id,
                }
            current_input_manifest = _path_manifest(self.repo, declared_immutable_inputs)
            changed_inputs = sorted(
                relative
                for relative in declared_immutable_inputs
                if current_input_manifest.get(relative) != stored_input_manifest.get(relative)
            )
            if changed_inputs:
                # NF-2026-01543: a drift in a frozen input this candidate never
                # changed is rebased in place instead of forcing a full rework
                # round. The full-snapshot revalidation below already runs the
                # card's declared validations on the current canonical tree
                # (HEAD plus its uncommitted delta) with the candidate overlaid
                # last, so that run -- not the claim-time one -- proves the
                # candidate against the drifted bytes, and the accept records
                # the inputs it rebased over. The refusal is unchanged when a
                # drifted input covers a candidate path, when the card declares
                # no validation for that run to execute, and for a no-change
                # task, whose revalidation reads the claim-time worktree.
                try:
                    revalidates_on_head = bool(_declared_validation_commands(card))
                except WorkspaceError:
                    revalidates_on_head = False
                if (
                    readonly_no_change
                    or not revalidates_on_head
                    or _stale_inputs_touching_candidate(
                        changed_inputs,
                        [*(evidence.get("changed_paths") or []), *stored_hashes],
                    )
                ):
                    return {
                        "ok": False,
                        "error": (
                            "stale_input:dependency_changed:" + ",".join(changed_inputs)
                        )[:500],
                        "request_id": request_id,
                        "task_id": task_id,
                    }
                stale_input_rebased = changed_inputs

        if not core.writes_allowed():
            return {
                "ok": False,
                "error": "write_gate_closed",
                "request_id": request_id,
                "task_id": task_id,
            }

        if readonly_quality_review:
            try:
                if enforce_scope(
                    workspace,
                    git_phase="review_acceptance",
                    git_timeout=_worker_workspace.finalization_git_timeout_seconds(),
                ):
                    raise WorkspaceError("quality_review_workspace_mutated")
                if evidence.get("changed_paths") not in ([], None):
                    raise WorkspaceError("quality_review_changed_paths_forbidden")
                required_output_records = validate_required_outputs(
                    workspace,
                    card.get("required_outputs") or [],
                    allow_empty=(),
                    allow_unchanged=(),
                )
                metadata_path = self._metadata_from_events(events)
                if metadata_path is None:
                    raise WorkspaceError("quality_review_metadata_missing")
                # Local: ``accept_review``'s globals are its declared seam set.
                from .request_metadata_limits import REQUEST_METADATA_MAX_BYTES

                if (
                    metadata_path.parent.resolve() != self.process_dir.resolve()
                    or metadata_path.is_symlink()
                    or not metadata_path.is_file()
                    or metadata_path.stat().st_size > REQUEST_METADATA_MAX_BYTES
                ):
                    raise WorkspaceError("quality_review_metadata_invalid")
                try:
                    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise WorkspaceError("quality_review_metadata_unreadable") from exc
                if (
                    str(metadata.get("request_id") or "") != request_id
                    or str(metadata.get("task_id") or "") != task_id
                    or str(metadata.get("runner") or "") != runner
                    or str(metadata.get("topic") or "") != topic
                ):
                    raise WorkspaceError("quality_review_metadata_identity_mismatch")
                try:
                    metadata_workspace = WorkerWorkspace.from_metadata(
                        dict(metadata["workspace"])
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    raise WorkspaceError("quality_review_workspace_invalid") from exc
                if metadata_workspace.as_metadata() != workspace.as_metadata():
                    raise WorkspaceError("quality_review_workspace_identity_mismatch")
                verified_receipt = _verified_quality_review_receipt(
                    metadata, workspace, request_id
                )
                stored_receipt = evidence.get("quality_review_receipt")
                if not isinstance(stored_receipt, dict):
                    raise WorkspaceError("quality_review_receipt_missing")
                if verified_receipt != stored_receipt:
                    raise WorkspaceError("quality_review_receipt_mismatch")
                report = verified_receipt.get("report") or {}
                if (
                    report.get("read_only") is not True
                    or report.get("can_mutate_repo") is not False
                ):
                    raise WorkspaceError("quality_review_receipt_not_readonly")
                in_flight.advance("revalidating")
                validations = _run_declared_validations(
                    workspace, card, latest
                )
            except GitCommandTimeout as exc:
                return {
                    "ok": False,
                    "error": str(exc)[:500],
                    "request_id": request_id,
                    "task_id": task_id,
                }
            except WorkspaceError as exc:
                return {
                    "ok": False,
                    "error": f"revalidation_failed:{exc}",
                    "request_id": request_id,
                    "task_id": task_id,
                    accept_failure_cause.PRIVATE_RESULTS_KEY: getattr(exc, "results", None),
                }

            quality_gate = {
                "schema_id": "aiworkhub.completion_quality_gate.v1",
                "applicable": False,
                "passed": None,
                "reason": "quality_review_no_repository_change",
                "changed_paths": [],
                "checks": [],
                "blocking_checks": [],
            }
            manager_identity = _accept_manager_identity(core)
            acceptance_evidence_record = self._canonical_outcome_evidence(
                request_id,
                attempt_artifact_receipt,
                level=evidence_levels.EvidenceLevel.FIXED_AND_VERIFIED,
                verified_by=(
                    str(manager_identity.get("provider") or "").strip()[:60]
                    or "manager_unverified"
                ),
                message=(
                    "Manager reverified and accepted the sealed quality-review outcome."
                ),
            )
            try:
                accepted_outcome_receipt = _accepted_outcome_receipt(
                    self.repo,
                    task_id=task_id,
                    request_id=request_id,
                    claim_epoch=int(card.get("claim_epoch") or 0),
                    base_oid=str(workspace_meta.get("base_oid") or ""),
                    promoted_paths=[],
                    changed_path_hashes=stored_hashes,
                    attempt_artifact_manifest=attempt_artifact_receipt,
                )
            except (OSError, TypeError, ValueError, WorkspaceError) as exc:
                return {
                    "ok": False,
                    "error": f"accepted_outcome_receipt_failed:{exc}",
                    "request_id": request_id,
                    "task_id": task_id,
                    "promoted_paths": [],
                }
            accept_result = task_engine.accept_review(
                self.repo,
                task_id,
                runner=runner,
                topic=topic,
                request_id=request_id,
                evidence={
                    "started_at": accept_started_at,
                    "promoted_paths": [],
                    "validation": validations,
                    "required_outputs": required_output_records,
                    "quality_gate": quality_gate,
                    "quality_review_receipt": verified_receipt,
                    "source_evidence_record": terminal_evidence_record.to_dict(),
                    "acceptance_evidence_record": acceptance_evidence_record,
                    "attempt_artifact_manifest": attempt_artifact_receipt,
                },
                accepted_outcome_receipt=accepted_outcome_receipt,
            )
            if not accept_result.get("ok"):
                return {
                    "ok": False,
                    "error": (
                        "quality_review_finalize_failed:"
                        + str(
                            accept_result.get("stderr")
                            or accept_result.get("stdout")
                            or ""
                        )
                    )[:500],
                    "request_id": request_id,
                    "task_id": task_id,
                    "promoted_paths": [],
                }
            needfix_closure = self._close_accepted_task_needfix(task_id, request_id)
            cleanup_error = ""
            try:
                cleanup_workspace(workspace.repo, workspace.path, workspace.home)
            except WorkspaceError as exc:
                cleanup_error = str(exc)[:500]
            self._retention_event({
                "request_id": request_id,
                "task_id": task_id,
                "runner": runner,
                "topic": topic,
                "adapter_id": latest.get("adapter_id"),
                "state": "accepted",
                "accepted": True,
                "promoted_paths": [],
                "cleanup_error": cleanup_error,
                "quality_review_receipt": verified_receipt,
                "acceptance_evidence_record": acceptance_evidence_record,
                "accepted_outcome_receipt": accepted_outcome_receipt,
                "reviewer_finalization": [],
                "acceptance_lock_scope": "request",
                "needfix_closure": needfix_closure,
                "finished_at": _utcnow(),
            }, disposition="retained_in_place" if cleanup_error else "removed")
            return {
                "ok": True,
                "request_id": request_id,
                "task_id": task_id,
                "promoted_paths": [],
                "cleanup_error": cleanup_error,
                "quality_review_receipt": verified_receipt,
                "acceptance_evidence_record": acceptance_evidence_record,
                "accepted_outcome_receipt": accepted_outcome_receipt,
                "reviewer_finalization": [],
                "acceptance_lock_scope": "request",
                "needfix_closure": needfix_closure,
            }

        if readonly_research:
            try:
                if enforce_scope(
                    workspace,
                    git_phase="review_acceptance",
                    git_timeout=_worker_workspace.finalization_git_timeout_seconds(),
                ):
                    raise WorkspaceError("research_workspace_mutated")
                if evidence.get("changed_paths") not in ([], None):
                    raise WorkspaceError("research_changed_paths_forbidden")
                required_output_records = validate_required_outputs(
                    workspace,
                    card.get("required_outputs") or [],
                    allow_empty=(),
                    allow_unchanged=(),
                )
                stored_result = evidence.get("research_result")
                if not isinstance(stored_result, dict):
                    raise WorkspaceError("research_result_evidence_missing")
                stdout_raw = latest.get("stdout_path")
                if not stdout_raw:
                    raise WorkspaceError("research_result_path_missing")
                stdout_path = Path(str(stdout_raw))
                try:
                    safe_parent = stdout_path.parent.resolve()
                    expected_parent = self.process_dir.resolve()
                except OSError as exc:
                    raise WorkspaceError("research_result_path_invalid") from exc
                if (
                    safe_parent != expected_parent
                    or stdout_path.name != f"{request_id}.stdout.log"
                ):
                    raise WorkspaceError("research_result_path_identity_mismatch")
                current_result = _readonly_research_result_evidence(stdout_path)
                if not current_result.get("meaningful_output"):
                    raise WorkspaceError(
                        str(
                            current_result.get("reason")
                            or "research_result_missing"
                        )
                    )
                identity_keys = (
                    "schema_id",
                    "meaningful_output",
                    "bytes",
                    "sha256",
                    "result_event_count",
                    "result_chars",
                )
                if any(
                    current_result.get(key) != stored_result.get(key)
                    for key in identity_keys
                ):
                    raise WorkspaceError("research_result_evidence_mismatch")
                worker_mcp_gate = evidence.get("worker_mcp_gate")
                if (
                    isinstance(worker_mcp_gate, dict)
                    and worker_mcp_gate.get("gated")
                    and not worker_mcp_gate.get("satisfied", True)
                ):
                    raise WorkspaceError(
                        "validation_required_aiworkhub_mcp_call_missing:"
                        + str(worker_mcp_gate.get("reason") or "")
                    )
                in_flight.advance("revalidating")
                validations = _run_declared_validations(
                    workspace, card, latest
                )
            except GitCommandTimeout as exc:
                return {
                    "ok": False,
                    "error": str(exc)[:500],
                    "request_id": request_id,
                    "task_id": task_id,
                }
            except WorkspaceError as exc:
                return {
                    "ok": False,
                    "error": f"revalidation_failed:{exc}",
                    "request_id": request_id,
                    "task_id": task_id,
                    accept_failure_cause.PRIVATE_RESULTS_KEY: getattr(exc, "results", None),
                }

            try:
                accepted_outcome_receipt = _accepted_outcome_receipt(
                    self.repo,
                    task_id=task_id,
                    request_id=request_id,
                    claim_epoch=int(card.get("claim_epoch") or 0),
                    base_oid=str(workspace_meta.get("base_oid") or ""),
                    promoted_paths=[],
                    changed_path_hashes=stored_hashes,
                    attempt_artifact_manifest=attempt_artifact_receipt,
                )
            except (OSError, TypeError, ValueError, WorkspaceError) as exc:
                return {
                    "ok": False,
                    "error": f"accepted_outcome_receipt_failed:{exc}",
                    "request_id": request_id,
                    "task_id": task_id,
                    "promoted_paths": [],
                }

            quality_gate = {
                "schema_id": "aiworkhub.completion_quality_gate.v1",
                "applicable": False,
                "passed": None,
                "reason": "research_no_repository_change",
                "changed_paths": [],
                "checks": [],
                "blocking_checks": [],
            }
            manager_identity = _accept_manager_identity(core)
            acceptance_evidence_record = self._canonical_outcome_evidence(
                request_id,
                attempt_artifact_receipt,
                level=evidence_levels.EvidenceLevel.FIXED_AND_VERIFIED,
                verified_by=(
                    str(manager_identity.get("provider") or "").strip()[:60]
                    or "manager_unverified"
                ),
                message=(
                    "Manager reverified and accepted the sealed research outcome."
                ),
            )
            accept_result = task_engine.accept_review(
                self.repo,
                task_id,
                runner=runner,
                topic=topic,
                request_id=request_id,
                evidence={
                    "started_at": accept_started_at,
                    "promoted_paths": [],
                    "validation": validations,
                    "required_outputs": required_output_records,
                    "quality_gate": quality_gate,
                    "research_result": current_result,
                    "source_evidence_record": terminal_evidence_record.to_dict(),
                    "acceptance_evidence_record": acceptance_evidence_record,
                    "attempt_artifact_manifest": attempt_artifact_receipt,
                },
                accepted_outcome_receipt=accepted_outcome_receipt,
            )
            if not accept_result.get("ok"):
                return {
                    "ok": False,
                    "error": (
                        "research_finalize_failed:"
                        + str(
                            accept_result.get("stderr")
                            or accept_result.get("stdout")
                            or ""
                        )
                    )[:500],
                    "request_id": request_id,
                    "task_id": task_id,
                    "promoted_paths": [],
                }
            needfix_closure = self._close_accepted_task_needfix(task_id, request_id)
            cleanup_error = ""
            try:
                cleanup_workspace(workspace.repo, workspace.path, workspace.home)
            except WorkspaceError as exc:
                cleanup_error = str(exc)[:500]
            self._retention_event({
                "request_id": request_id,
                "task_id": task_id,
                "runner": runner,
                "topic": topic,
                "adapter_id": latest.get("adapter_id"),
                "state": "accepted",
                "accepted": True,
                "promoted_paths": [],
                "cleanup_error": cleanup_error,
                "research_result": current_result,
                "acceptance_evidence_record": acceptance_evidence_record,
                "accepted_outcome_receipt": accepted_outcome_receipt,
                "reviewer_finalization": [],
                "needfix_closure": needfix_closure,
                "finished_at": _utcnow(),
            }, disposition="retained_in_place" if cleanup_error else "removed")
            return {
                "ok": True,
                "request_id": request_id,
                "task_id": task_id,
                "promoted_paths": [],
                "cleanup_error": cleanup_error,
                "research_result": current_result,
                "acceptance_evidence_record": acceptance_evidence_record,
                "accepted_outcome_receipt": accepted_outcome_receipt,
                "reviewer_finalization": [],
                "acceptance_lock_scope": "request",
                "needfix_closure": needfix_closure,
            }

        # Snapshot of the pre-correction bytes for any path a manager
        # correction overwrites below, so a non-promoting exit can restore
        # the retained worktree (NF-2026-01469). Declared here, outside the
        # try, so every except handler can read it regardless of where in
        # the try an exception was raised.
        # NF-2026-02241: it also records what amended-path seeding created, so
        # the same restore removes those files and directories.
        from . import manager_card_amend

        correction_originals = manager_card_amend.CorrectionOriginals()
        # NF-2026-02543: the ONE guarantee. The innermost item of the ``with``
        # above restores these on every exit that does not reach the disarm
        # after the accept landed, while both locks are still held; the per-exit
        # calls below remain only to name ``correction_restore_failed``.
        correction_restore.arm(workspace, correction_originals)
        try:
            changed = enforce_scope(
                workspace,
                git_phase="review_acceptance",
                git_timeout=_worker_workspace.finalization_git_timeout_seconds(),
            )
            required_output_records = validate_required_outputs(
                workspace,
                card.get("required_outputs") or [],
                allow_empty=tuple(card.get("allow_empty_required_outputs") or []),
                allow_unchanged=tuple(card.get("allow_unchanged_required_outputs") or []),
            )
            validated_required_paths = {
                rec["path"]
                for rec in required_output_records
                if not rec.get("unchanged_allowed")
            }
            changed = sorted(set(changed) | validated_required_paths)
            if not changed:
                raise WorkspaceError("no_effect")
            # NF-2026-01038: a candidate path that was dirty in canonical at
            # seed is refused HERE, before any declared validation runs, with
            # the exact promotion_canonical_dirty_at_seed error and conflict
            # reply promote's preflight produces; that call stays the last guard.
            dirty_conflict = _dirty_at_seed_refusal(workspace, changed)
            if dirty_conflict is not None:
                return {
                    "ok": False,
                    **dirty_conflict,
                    "request_id": request_id,
                    "task_id": task_id,
                    "promoted_paths": [],
                }
            worker_mcp_gate = evidence.get("worker_mcp_gate")
            if (
                isinstance(worker_mcp_gate, dict)
                and worker_mcp_gate.get("gated")
                and not worker_mcp_gate.get("satisfied", True)
            ):
                raise WorkspaceError(
                    "validation_required_aiworkhub_mcp_call_missing:"
                    + str(worker_mcp_gate.get("reason") or "")
                )
            destructive_checks = quality_evidence.run_destructive_diff_checks(
                self.repo,
                workspace.path,
                changed_paths=changed,
            )
            # NF-2026-02473: hidden Unicode (bidi controls, zero-width runs, tag
            # characters, variation-selector runs) on an ADDED candidate line is
            # refused outright. No manager flag clears it: a legitimate need is a
            # literal escape sequence in source, never the raw character.
            # NF-2026-02922: the refusal names each failing path with its error
            # code and summary (line, code point, character), not only its id.
            hidden_unicode_refusal = hidden_unicode_gate.refusal_message(
                hidden_unicode_gate.run_hidden_unicode_checks(
                    self.repo, workspace.path, changed_paths=changed
                )
            )
            if hidden_unicode_refusal:
                raise WorkspaceError(hidden_unicode_refusal)
            destructive_rows = [check.to_dict() for check in destructive_checks]
            destructive_blockers = [
                check.check_id
                for check in destructive_checks
                if check.status == quality_evidence.STATUS_FAILED
            ]
            if destructive_blockers and not confirm_destructive_change:
                raise WorkspaceError(
                    "destructive_diff_requires_manager_confirmation:"
                    + ",".join(destructive_blockers)[:300]
                )
            # NF-2026-02474: a changed path on the protected list (built-in
            # defaults plus the CANONICAL repository's own ``protected_paths``,
            # never the candidate's copy) must be named literally in
            # allowed_writes; a glob match alone is refused before anything is
            # promoted, and every protected change floors the tier high.
            from . import protected_paths_gate

            try:
                protected_patterns = protected_paths_gate.load_protected_patterns(
                    self.repo
                )
            except quality_evidence.MalformedConfigError as exc:
                raise WorkspaceError(
                    "protected_paths_list_unreadable:" + str(exc)[:300]
                ) from exc
            glob_only_protected = protected_paths_gate.glob_only_protected(
                card, changed, protected_patterns
            )
            if glob_only_protected:
                raise WorkspaceError(
                    "protected_path_requires_literal_allowed_writes:"
                    + glob_only_protected[0][:300]
                )
            # A candidate that empties or removes its own quality policy must
            # not thereby weaken its own acceptance. The weakening is an
            # observed signal that escalates the tier (medium+ then demands
            # combined-tree and reviewer evidence); it does not silently pass.
            policy_authority = quality_evidence.assess_quality_policy_authority(
                self.repo, workspace.path, changed_paths=changed
            )
            # NF-2026-01742: ``confirm_high_risk`` is a MANAGER confirmation,
            # never an owner approval. No owner-authenticated accept path
            # exists, so a manager call never carries explicit human approval;
            # the manager confirmation clears the approval requirement unless
            # the CANONICAL repository policy (never the candidate's own)
            # declares ``explicit_human_approval_required``.
            owner_human_approval = False
            owner_approval_required = (
                quality_evidence.repository_requires_explicit_human_approval(self.repo)
            )
            # NF-2026-02834: read once, from the CANONICAL repository, for both
            # the early reviewer fold and the authoritative gate below.
            debt_lifts_low = quality_evidence.low_debt_policy_refusal(self.repo) == ""
            high_risk_approval = quality_evidence.high_risk_approval_satisfied(
                explicit_human_approval=owner_human_approval,
                manager_high_risk_confirmed=bool(confirm_high_risk),
                repository_requires_explicit_human_approval=owner_approval_required,
            )
            # NF-2026-02641: the ONE derivation ``accept_preview`` calls too. The
            # tier is the FINALIZER-measured one, raised (never lowered) by an
            # explicit manager request; ``None`` means the server-derived tier.
            policy_escalation = (
                [str(policy_authority["escalation_signal"])]
                if policy_authority["weakened"] and policy_authority["escalation_signal"]
                else []
            )
            effective_requested_tier = effective_requested_risk_tier(
                card, requested_risk_tier
            )
            risk_profile, effective_risk_signals = derive_effective_risk_profile(
                self.repo,
                card,
                changed,
                requested_risk_tier=requested_risk_tier,
                extra_signals=[*(risk_signals or []), *policy_escalation],
                destructive_checks=destructive_checks,
                protected_patterns=protected_patterns,
                qe=quality_evidence,
                # NF-2026-03062: the review_ready concurrency evidence counts
                # only for these exact bytes; a manager correction never.
                decided_path_hashes=(
                    None
                    if manager_correction is not None
                    else decided_candidate_path_hashes(workspace, changed)
                ),
            )
            # ---- the cheap fold, BEFORE anything expensive --------------
            #
            # Measured 2026-09-08: 49 of 159 accept attempts (31%) failed on a
            # parameter or timing condition decidable from persisted evidence
            # alone -- and every one of them failed AFTER a combined-tree
            # workspace had been materialized and validated twice. Nothing
            # below this point is needed to know any of them.
            #
            # It refuses; it never accepts. ``fold_quality_verdict`` still runs
            # in full further down over the same profile, so a tier planned too
            # narrowly upstream still fails closed there. This only says so
            # first, for free.
            #
            # Two of the fold's conditions -- the target substatus and the
            # pending write intents -- were already refused far above, so they
            # cannot fire HERE. They are still in the fold because
            # ``accept_preview`` runs the identical function and is where a
            # manager meets them: the point is that the two surfaces answer
            # from one implementation, not two that drift.
            # NF-2026-02293: plus the identical-bytes predecessor's receipted
            # reviewers, so the fold selects them under the one shared rule.
            # NF-2026-01054: and the replay-source packets, measured by the
            # one function ``accept_preview`` reads them through.
            reviewers, replay_packets = accept_reviewer_rows(
                self, card, task_id, request_id
            )
            # Bound against the SEALED receipts here; the gate below re-binds
            # against the receipts it re-verifies, so a disposition that no
            # longer matches is dropped there and the finding blocks again.
            sealed_finding_dispositions = bound_finding_dispositions(
                self,
                task_id,
                request_id,
                candidate_sha256=_disposition_candidate_sha256(
                    card, task_id, request_id
                ),
                receipt_sha256_by_reviewer=_sealed_receipt_sha256(reviewers),
            )
            # NF-2026-01436: the manager correction is decided HERE -- before
            # the combined tree, before a reviewer receipt is re-verified and
            # before any byte is written anywhere. An invalid correction refuses
            # with one typed error and leaves the accept tree, the canonical
            # repo and the card exactly as they were.
            correction_record: dict[str, Any] | None = None
            corrected_texts: dict[str, str] = {}
            accepted_path_hashes: dict[str, str | None] = stored_hashes
            # NF-2026-01065: the reviewer binding is the SEALED candidate, taken
            # before any correction exists; ``accepted_path_hashes`` alone moves
            # to the corrected digests below.
            reviewer_binding_hashes = sealed_reviewer_binding_hashes(stored_hashes)
            if manager_correction is not None:
                correction_record, corrected_texts, correction_reason = (
                    validate_manager_correction(
                        self,
                        manager_correction,
                        card=card,
                        workspace=workspace,
                        # NF-2026-02543: the SEALED set preview passes too; live
                        # ``changed`` stays the promotion scope only.
                        changed=sealed_correction_candidate(evidence),
                        reviewers=reviewers,
                        reviewer_request_ids=reviewer_request_ids,
                        finding_dispositions=sealed_finding_dispositions,
                        core=core,
                        path_cls=Path,
                        confirm_destructive_change=confirm_destructive_change,
                        # NF-2026-02530: the manager's own confirmation, which
                        # the lens/severity policy may require.
                        confirm_high_risk=bool(confirm_high_risk),
                    )
                )
                if correction_record is None:
                    return {
                        "ok": False,
                        "error": manager_correction_refusal_error(correction_reason),
                        "request_id": request_id,
                        "task_id": task_id,
                        "promoted_paths": [],
                    }
                # NF-2026-02241: a path the correction amended in by exact path
                # is promoted, hashed and receipted like every changed path.
                # NF-2026-01104: so is a path the correction creates.
                for relative in unsealed_correction_paths(correction_record):
                    if relative not in changed:
                        changed.append(relative)
                # NF-2026-01159: the host stage judges the CORRECTED bytes. It is
                # keyed on the validated patch digest, so a stale result (failed
                # without, or with another, correction) is re-run on a candidate
                # tree with this patch applied instead of refusing as final.
                host_refusal = host_validation_stage.accept_step(
                    self.repo,
                    card,
                    request_id,
                    task_id,
                    workspace,
                    evidence,
                    correction_patch=str(manager_correction.get("patch") or ""),
                    correction_digest=str(correction_record.get("patch_sha256") or ""),
                )
                if host_refusal:
                    return {
                        "ok": False,
                        "error": host_refusal,
                        "request_id": request_id,
                        "task_id": task_id,
                        "promoted_paths": [],
                        # NF-2026-01176: the refusal names the stage verdict it read.
                        "host_stage": host_validation_stage.refusal_detail(
                            self.repo, request_id
                        ),
                    }
                # NF-2026-02821: only now, with the correction and its host stage
                # both clear, are the named undisposed findings confirmed, and the
                # fold below reads the re-bound rows.
                sealed_finding_dispositions, confirmation_error = (
                    record_implicit_confirmations(
                        self,
                        correction_record,
                        task_id=task_id,
                        request_id=request_id,
                        card=card,
                        reviewers=reviewers,
                        reviewer_request_ids=reviewer_request_ids,
                        finding_dispositions=sealed_finding_dispositions,
                    )
                )
                if confirmation_error:
                    return {
                        "ok": False,
                        "error": confirmation_error,
                        "request_id": request_id,
                        "task_id": task_id,
                        "promoted_paths": [],
                    }
            # NF-2026-01068: the SAME verdict function accept_preview returns.
            accept_fold = accept_reviewer_verdict(
                self,
                task_id=task_id,
                request_id=request_id,
                reviewers=reviewers,
                reviewer_request_ids=reviewer_request_ids,
                risk_profile=risk_profile,
                terminal_substatus=str(terminal_review.get("substatus") or ""),
                confirm_high_risk=confirm_high_risk,
                explicit_human_approval=owner_human_approval,
                repository_requires_explicit_human_approval=owner_approval_required,
                # NF-2026-01061: the binding fold_quality_verdict gets below.
                candidate_changed_path_hashes=reviewer_binding_hashes,
                **(
                    {"finding_dispositions": sealed_finding_dispositions}
                    if sealed_finding_dispositions
                    else {}
                ),
                **({"debt_lifts_low": True} if debt_lifts_low else {}),
                # Only a VALIDATED correction reaches the fold, so the lift it
                # performs can never rest on a claim nothing checked.
                **(
                    {"manager_correction": correction_record}
                    if correction_record is not None
                    else {}
                ),
            )
            # NF-2026-01158: the blind-lens prediction stays in the fold so
            # ``accept_preview`` reports it, but refusing on it HERE would skip
            # the quality-gate path below that launches the one bounded
            # supplemental round -- ``fold_quality_verdict`` refuses it there
            # with the same classifier, so preview and accept still agree.
            # NF-2026-01065: except a lens blind ONLY for a sealed-binding
            # reason -- the sealed report against the sealed candidate already
            # decides it, so it is refused HERE with the preview's own blocker,
            # before the corrected bytes, the combined tree or a neighbour test.
            sealed_blind = set(
                sealed_binding_blind_lenses(
                    quality_evidence,
                    reviewers,
                    reviewer_request_ids,
                    sealed_finding_dispositions,
                    reviewer_binding_hashes,
                )
            )
            early_blockers = [
                blocker
                for blocker in accept_fold["blockers"]
                if blocker["kind"] != "reviewer_could_not_inspect"
                or blocker.get("lens") in sealed_blind
            ]
            early_blockers.extend(
                module_size_ratchet_blockers(
                    self.repo, workspace.path, changed, corrected_texts
                )
            )
            early_blockers.extend(
                accept_gate_blockers(
                    self.repo, task_id=task_id, request_id=request_id, card=card
                )
            )
            if early_blockers:
                return {
                    "ok": False,
                    "error": str(early_blockers[0]["error"]),
                    "request_id": request_id,
                    "task_id": task_id,
                    "accept_blockers": early_blockers,
                    "reviewer_request_ids": accept_fold["reviewer_request_ids"],
                    "reviewer_request_id_source": accept_fold[
                        "reviewer_request_id_source"
                    ],
                    "required_reviewer_lenses": accept_fold["required_reviewer_lenses"],
                    "reviewer_lenses": accept_fold["per_lens"],
                    "effective_risk_tier": str(risk_profile["effective_tier"]),
                    "requested_risk_tier": effective_requested_tier,
                    "combined_tree_materialized": False,
                }
            # NF-2026-02667: a blind lens whose one bounded re-read already exists
            # is refused by the gate below whatever happens (the plan says
            # attempt_limit_reached, no round). 374 s of neighbours were paid
            # before that refusal (needfix-NF-2026-02641): the stage is skipped,
            # the gate still refuses with its own reason and supplemental record,
            # and a gate that unexpectedly passes refuses on the skip (fail closed).
            # NF-2026-01189: the sealed-FAILED gate checks a validated correction
            # repaired. Only the gate's own fold may clear a lens with them (it
            # measures each check green); here they merely stop the stage skip
            # from calling such a lens' refusal "certain" before the gate runs.
            correction_cleared_gate_checks: frozenset[str] = frozenset()
            if correction_record is not None:
                sealed_evidence = terminal_review.get("evidence")
                correction_cleared_gate_checks = quality_evidence.correction_gate_check_ids(
                    sealed_evidence.get("quality_gate")
                    if isinstance(sealed_evidence, Mapping)
                    else None,
                    [
                        relative
                        for relative in correction_record["paths"]
                        if relative not in (correction_record.get(DELETED_PATHS_KEY) or ())
                    ],
                )
            neighbour_skip_reason = certain_blind_refusal(
                accept_fold["blockers"],
                reviewers,
                exempt_lenses=correction_clearable_blind_lenses(
                    reviewers, reviewer_request_ids, correction_cleared_gate_checks
                ),
            )
            # Nothing cheap refuses any more, so the manager's already-validated
            # bytes go onto the accept tree HERE -- before the combined tree is
            # materialized, before the declared validations run and before the
            # mechanical gate reads a byte. Every one of them then judges the
            # CORRECTED candidate, and the bytes promoted below are the bytes
            # that passed. A refusal on any earlier line left the tree alone.
            if correction_record is not None:
                # NF-2026-02241: amended non-candidate paths enter promotion
                # scope with their canonical bytes as the parent baseline.
                from . import manager_card_amend

                try:
                    workspace = manager_card_amend.widen_workspace_for_correction(
                        workspace,
                        correction_record,
                        self.repo,
                        seeded=correction_originals.created,
                    )
                    # NF-2026-02543: a pre-existing outside path restores to
                    # canonical, so no retry ever reads leftover corrected bytes.
                    correction_originals.save_canonical_preimages(
                        correction_record, workspace.path, self.repo
                    )
                except manager_card_amend.AmendedPathRefused as exc:
                    # Nothing was corrected yet: refuse by name, after removing
                    # anything seeding created (NF-2026-02543).
                    return _reply_with_correction_restored(
                        workspace,
                        correction_originals,
                        {
                            "ok": False,
                            "error": str(exc)[:500],
                            "request_id": request_id,
                            "task_id": task_id,
                            "promoted_paths": [],
                        },
                    )
                # NF-2026-02799: persist the originals and the corrected
                # post-image hashes BEFORE the first corrected byte, so a killed
                # accept (server restart mid-validation) leaves a journal the
                # review-workspace verification restores from instead of
                # quarantining the card; the guard deletes it on every exit it sees.
                from . import accept_job
                from . import process_launcher_ext4 as _correction_journal

                journal_inputs: dict[str, Any] = {
                    "paths": correction_record["paths"],
                    "created_paths": correction_record.get(CREATED_PATHS_KEY) or (),
                    "deleted_paths": correction_record.get(DELETED_PATHS_KEY) or (),
                    "corrected_texts": corrected_texts,
                    "originals": correction_originals,
                }
                try:
                    correction_restore.journal = _correction_journal.write_journal(
                        self.process_dir, request_id, workspace.path, **journal_inputs
                    )
                    if accept_job.in_detached_job():
                        # NF-2026-02831: a detached job keeps the same journal in
                        # its own directory, where the bootstrap recovery pass
                        # restores it before it restarts the killed job.
                        correction_restore.job_journal = _correction_journal.write_journal(
                            accept_job.job_dir(self.repo, request_id, task_id),
                            request_id,
                            workspace.path,
                            **journal_inputs,
                        )
                except (OSError, ValueError) as exc:
                    # Nothing was corrected yet: refuse by name (fail closed).
                    return _reply_with_correction_restored(
                        workspace,
                        correction_originals,
                        {
                            "ok": False,
                            "error": (
                                str(exc)
                                if isinstance(exc, _correction_journal.CorrectionJournalError)
                                else f"correction_journal_write_failed:{type(exc).__name__}"
                            )[:500],
                            "request_id": request_id,
                            "task_id": task_id,
                            "promoted_paths": [],
                        },
                    )
                # NF-2026-01104: created and deleted paths are written by
                # ``write_corrected_candidate`` below; a modified path keeps
                # this original overwrite loop.
                not_modified = {
                    *(correction_record.get(CREATED_PATHS_KEY) or ()),
                    *(correction_record.get(DELETED_PATHS_KEY) or ()),
                }
                for relative in correction_record["paths"]:
                    if relative in not_modified:
                        continue
                    target_path = workspace.path / relative
                    # NF-2026-02543: an amended outside path already holds its
                    # verified CANONICAL bytes here; never the worktree's copy.
                    if relative not in correction_originals:
                        correction_originals[relative] = target_path.read_bytes()
                    target_path.write_bytes(
                        corrected_texts[relative].encode("utf-8")
                    )
                if not_modified:
                    workspace = widen_workspace_for_created(workspace, correction_record)
                    try:
                        write_corrected_candidate(
                            workspace.path,
                            correction_record,
                            corrected_texts,
                            correction_originals,
                        )
                    except (ManagerCorrectionError, OSError) as exc:
                        write_reason = (
                            str(exc)
                            if isinstance(exc, ManagerCorrectionError)
                            else f"patch_write_failed:{type(exc).__name__}"
                        )
                        return _reply_with_correction_restored(
                            workspace,
                            correction_originals,
                            {
                                "ok": False,
                                "error": manager_correction_refusal_error(write_reason),
                                "request_id": request_id,
                                "task_id": task_id,
                                "promoted_paths": [],
                            },
                        )
                accepted_path_hashes = {
                    **stored_hashes,
                    **correction_record["corrected_path_hashes"],
                }
            # NF-2026-03020: promotion's parent-drift and three-way merge decision
            # runs HERE, on the (corrected) candidate, before the combined tree and
            # the declared validations spend minutes, with the exact error and
            # conflict reply promotion returns; promote re-decides under the
            # promotion lock, the final authority once canonical has moved.
            early_conflict = _promotion_conflict_refusal(workspace, changed)
            if early_conflict is not None:
                return _reply_with_correction_restored(
                    workspace,
                    correction_originals,
                    {
                        "ok": False,
                        **early_conflict,
                        "request_id": request_id,
                        "task_id": task_id,
                        "promoted_paths": [],
                    },
                )
            combined_tree: dict[str, Any] | None = None
            combined_tree_checks: list[dict[str, Any]] = []
            # One identity decision per accept: the finalizer receipt (never
            # across a manager correction) and, once the union below has run
            # the declared commands, that run -- so they execute at most once.
            validation_reuse = _finalizer_validation_reuse(
                terminal_review, correction_record=correction_record
            )
            union_validation_reuse: dict[str, Any] | None = None
            # NF-2026-02517: the latest combined tree's select_revalidation record.
            revalidation_decision: dict[str, Any] | None = None
            inherited_policy = (
                policy_authority.get("candidate_policy_source") == "canonical_unchanged"
                and (
                    policy_authority.get("canonical_declared_checks")
                    or not policy_authority.get("canonical_config_readable")
                )
            )
            # NF-2026-01814: the tests Source Graph relates to the changed
            # modules that the card's validation does not name run on the
            # combined tree, so a card cannot break a contract only the full
            # suite sees. No selection (index unavailable, nothing related)
            # is recorded with its reason and refuses nothing.
            from . import accept_neighbour_tests, host_heavy_slots

            def _select_neighbour_tests():
                # NF-2026-03014: the selection ran untimed (both call sites).
                with accept_phase("neighbour_selection"):
                    return accept_neighbour_tests.select_neighbour_tests(
                        self.repo, changed, _declared_validation_commands(card),
                        # NF-2026-02102: the candidate copy the finalization snapshot also holds.
                        candidate_root=getattr(workspace, "path", None),
                    )

            # NF-2026-03014: the manager waits on this accept, so both declared-validation
            # call sites (the unlocked first run and the re-validation under the promotion
            # lock) take their host slots in the accept class, as the combined tree does.
            # The slot wait the batches measured is credited to its own phase.
            @host_heavy_slots.slot_priority(host_heavy_slots.ACCEPT)
            def _declared_validation_at_accept(validation_reuse):
                # The parameter reuses the enclosing name on purpose: the seam test
                # counts a nested parameter as a free name unless it is bound here.
                with accept_phase("declared_validation"):
                    validations, snapshot = _run_full_snapshot_validations(
                        workspace, card, latest, changed,
                        **({"reuse": validation_reuse} if validation_reuse else {}),
                    )
                    accept_phase_credit(
                        "declared_slot_wait", declared_slot_wait_seconds(validations)
                    )
                return validations, snapshot

            neighbour_selection = _select_neighbour_tests()
            neighbour_tests = neighbour_selection.evidence()

            # Sparse omission is not policy deletion. Enforce the inherited
            # policy against the complete candidate union, even at low risk;
            # never run full-tree commands against the sparse worker tree.
            def _combined_tree_required():
                return bool(
                    risk_profile.get("combined_tree_required")
                    or inherited_policy
                    or neighbour_selection.tests
                    # NF-2026-03016: switching neighbour tests off keeps the merge gate.
                    or neighbour_selection.reason == "neighbour_tests_disabled"
                )

            # NF-2026-02541: the manager waits on this accept, so every host slot
            # it waits for (declared rows and the neighbour stage hold, both call
            # sites) is served before reruns and worker finalization.
            @host_heavy_slots.slot_priority(host_heavy_slots.ACCEPT)
            def _validate_combined_tree():
                """Validate the combined tree; return the ``HEAD`` it was built on.

                NF-2026-02026: one definition for the unlocked first run and the
                re-validation under the promotion lock, reading ``validation_reuse``
                and ``neighbour_selection`` as the caller last left them.
                """
                nonlocal combined_tree, combined_tree_checks
                nonlocal neighbour_tests, union_validation_reuse, revalidation_decision
                in_flight.advance("combined_tree_gate")
                with accept_phase("combined_tree_preparation"):
                    union_workspace, combined_tree = create_combined_validation_workspace(
                        workspace,
                        card,
                        changed,
                    )
                from . import accept_revalidation

                # NF-2026-02517: one decision per combined tree, bound to the HEAD and
                # the uncommitted canonical delta it saw, so the locked re-validation
                # re-selects against today's delta. In reuse_receipt mode a green
                # finalizer receipt stands for the declared run (and, through the
                # reused record, the neighbour reuse paths); a revalidate selection
                # is shadow evidence and today's full set runs.
                revalidation_decision = accept_revalidation.accept_decision(
                    self.repo,
                    request_id=request_id,
                    base=getattr(workspace, "base_oid", None),
                    canonical_head=union_workspace.base_oid,
                    process_dir=self.process_dir,
                    authority=card,
                    candidate_paths=changed,
                )
                combined_tree[accept_revalidation.EVIDENCE_KEY] = dict(revalidation_decision)
                try:
                    from . import process_launcher_accept_static_first as _static_first

                    # NF-2026-02642: the seconds-long static checks (declared
                    # invariants and critical lint in the quality gate, then the
                    # module size ceiling) refuse before the minutes-long host stage
                    # and neighbour tests, with the unchanged refusal codes.
                    with accept_phase("quality_gates"):
                        union_quality = quality_evidence.run_completion_quality_gate(
                            union_workspace.path,
                            changed_paths=changed,
                            requested_risk_tier=effective_requested_tier,
                            risk_signals=effective_risk_signals,
                            combined_tree_scope=True,
                            policy_root=self.repo if inherited_policy else None,
                            baseline_root=self.repo,
                            # NF-2026-01056: the same candidate binding; this
                            # sub-gate folds no reviewer report, so there is no
                            # provider to read constant-report digests for.
                            candidate_changed_path_hashes=reviewer_binding_hashes,
                            other_candidate_digests={},
                            # NF-2026-00598: each failed check's complete output
                            # lands beside this attempt's other artifacts.
                            failure_artifact_dir=(
                                Path(self.process_dir) / "attempt-artifacts"
                                / request_id / "combined-tree"
                            ),
                        )
                    if not union_quality.get("passed"):
                        # A bounded, always-parseable digest: dropping whole
                        # lines and checks, never slicing mid-JSON. 1900 leaves
                        # room under accept_failure_cause's 2000-char record.
                        raise WorkspaceError(
                            "combined_tree_quality_failed:"
                            + quality_evidence.bounded_failure_refusal(
                                union_quality, limit=1900
                            )
                        )
                    # Refusal only: the ratchet test still runs in the neighbour stage.
                    # NF-2026-02734: this seconds-long refusal also checks a ratchet test
                    # the development budget deferred out of the neighbour selection.
                    from dataclasses import replace as _with_tests

                    _static_first.refuse_oversized_modules(
                        union_workspace.path, changed, _with_tests(
                            neighbour_selection,
                            tests=(*neighbour_selection.tests, *neighbour_selection.deferred_tests),
                        ),
                    )
                    with accept_phase("declared_validation"):
                        union_validations, union_validation_reuse = _union_validations_once(
                            workspace,
                            card,
                            latest,
                            changed,
                            combined_tree=combined_tree,
                            snapshot_base_oid=union_workspace.base_oid,
                            run_declared=lambda: _run_declared_validations(
                                union_workspace, card, latest
                            ),
                            reuse=accept_revalidation.receipt_reuse(
                                validation_reuse,
                                revalidation_decision,
                                request_id=request_id,
                                canonical_head=union_workspace.base_oid,
                                corrected=correction_record is not None,
                            ),
                        )
                    # NF-2026-02436: a red finalization record on this exact tree and
                    # selection refuses now instead of re-running the known failure.
                    accept_neighbour_tests.refuse_recorded_red_neighbours(
                        validation_reuse, union_validation_reuse, neighbour_selection
                    )
                    combined_tree_checks = [
                        {
                            "check_id": "combined-tree-materialized",
                            "kind": "requirements",
                            "status": quality_evidence.STATUS_PASSED,
                            "provenance": "current canonical tree plus exact candidate delta",
                        },
                        *[
                            {
                                **dict(row),
                                "check_id": "combined-tree:" + str(row.get("check_id") or "check"),
                            }
                            for row in union_quality.get("checks") or []
                        ],
                        *[
                            {
                                "check_id": f"combined-tree:validation:{index}",
                                "kind": "test",
                                "status": quality_evidence.STATUS_PASSED,
                                "provenance": str(row.get("command") or "validation")[:2000],
                            }
                            for index, row in enumerate(union_validations)
                        ],
                    ]
                    # One ``python -m pytest`` over the selection, through the
                    # same runner as the declared commands; a red run raises
                    # ``neighbour_tests_failed:`` and the card stays in review.
                    # NF-2026-02069: green finalization evidence on this same
                    # reused tree and selection is reused instead; anything else
                    # runs the whole selection once (NF-2026-03124).
                    # NF-2026-02667: skipped when the gate's refusal is already certain;
                    # never green, and a passing gate refuses on it below.
                    if neighbour_skip_reason:
                        neighbour_tests = {
                            **neighbour_selection.evidence(),
                            "passed": False,
                            "skipped": True,
                            "skip_reason": neighbour_skip_reason,
                            "neighbour_stage_path": "skipped_certain_refusal",
                            "queued_test_count": 0,
                        }
                    else:
                        with accept_phase("neighbour_tests"):
                            exact = accept_neighbour_tests.reused_finalization_neighbours(
                                validation_reuse, union_validation_reuse, neighbour_selection
                            )
                            if exact is not None:
                                neighbour_tests = {
                                    **dict(exact),
                                    "neighbour_stage_path": "reused_finalization_exact",
                                }
                            else:
                                inline = accept_neighbour_tests.run_neighbour_tests(
                                    neighbour_selection,
                                    card,
                                    run=_run_declared_validations,
                                    workspace=union_workspace,
                                    route_metadata=latest,
                                )
                                neighbour_tests = {**dict(inline), "neighbour_stage_path": "inline"}
                    combined_tree["validation"] = union_validations
                    combined_tree["quality_gate"] = union_quality
                    combined_tree["neighbour_tests"] = neighbour_tests
                finally:
                    with accept_phase("combined_tree_cleanup"):
                        cleanup_workspace(
                            union_workspace.repo,
                            union_workspace.path,
                            union_workspace.home,
                            background=True,
                        )
                return union_workspace.base_oid

            # NF-2026-02026: the pin every later "did canonical move?" compares
            # against. The uncommitted delta is read first, and it is pinned at
            # all because a peer's promotion is uncommitted until its auto-commit
            # runs after that accept returns: HEAD alone would not show it.
            pinned_delta = _canonical_delta_hashes(self.repo)
            pinned_head = (
                _validate_combined_tree()
                if _combined_tree_required()
                else _canonical_head_oid(self.repo)
            )
            # The manager named these in 24 of 159 measured calls and retyped
            # what the server already knew in the other 135. ``None`` now means
            # "the verified reviewer children bound to this exact (request_id,
            # task_id)"; an explicit list still overrides, and an explicit ``[]``
            # still excludes every reviewer. Either way each id is verified
            # below against its own sealed receipt -- this decides who TYPES the
            # ids, never what is proven about them.
            #
            # NF-2026-01055: the ids come from the fold, i.e. from
            # :func:`select_accept_reviewer_set` -- the one selection
            # ``accept_preview`` folds too -- so the gate below folds exactly
            # the reviewer set the preview cleared, never a second choice.
            reviewer_ids = list(accept_fold["reviewer_request_ids"])
            reviewer_ids_source = accept_fold["reviewer_request_id_source"]
            if len(reviewer_ids) > quality_evidence.MAX_REVIEW_REPORTS:
                raise WorkspaceError("quality_reviewer_request_overflow")
            if len(set(reviewer_ids)) != len(reviewer_ids):
                raise WorkspaceError("quality_reviewer_request_duplicate")
            verified_reviewer_reports: list[dict[str, Any]] = []
            verified_reviewer_tasks: list[
                tuple[str, _WorkerWorkspaceT | None, bool]
            ] = []
            # The sealed packet each verified reviewer actually read, keyed by
            # the lens its own receipt names. An already-accepted reviewer has
            # no live workspace and therefore contributes none -- which is a
            # fact about what can be proven now, not a defect: a lens with no
            # packet here simply gets no supplemental round.
            sealed_review_packets: dict[str, dict[str, Any]] = {}
            # The digest of each reviewer receipt verified in THIS accept, the
            # only value a stored finding disposition may be bound to.
            verified_receipt_sha256: dict[str, str] = {}
            # NF-2026-01056: the candidate keys the verified receipts were sealed
            # for (this request, or an admitted identical-bytes predecessor), so
            # a carried report is never compared against itself.
            verified_candidate_keys: set[str] = set()
            overlay_unreachable_ids: set[str] = set()
            # NF-2026-02293: the request the task store's predecessor link names
            # -- a pre-filter only. A reviewer bound to it is admitted solely by
            # _admitted_reviewer_target on its own sealed receipt binding.
            from . import review_orchestrator as _carry_rules

            linked_predecessor_request_id = _carry_rules.predecessor_link_request_id(
                card
            )
            for reviewer_request_id in reviewer_ids:
                reviewer_events = self._request_events(reviewer_request_id)
                if not reviewer_events:
                    raise WorkspaceError(
                        f"quality_reviewer_request_not_found:{reviewer_request_id}"
                    )
                # NF-2026-01680: a late finalize row never voids an earlier success.
                reviewer_latest = _reviewer_decided_event(reviewer_events)
                # NF-2026-02308: measured from this reviewer request's own
                # authenticated MCP audit ledger; accept and accept_preview
                # read the same fact. Unknown is never blind. NF-2026-01054:
                # on a validation-only replay the measurement may bind to the
                # replayed source's packet -- the same rule the preview uses.
                reviewer_unreachable = replay_overlay_unreachable(
                    reviewer_events, reviewer_request_id, replay_packets
                )
                if reviewer_unreachable:
                    overlay_unreachable_ids.add(reviewer_request_id)
                reviewer_state = str(reviewer_latest.get("state") or "")
                if reviewer_state == "accepted":
                    reviewer_task_id = str(reviewer_latest.get("task_id") or "")
                    try:
                        reviewer_card = _parse_card(
                            self._show_task(reviewer_task_id), reviewer_task_id
                        )
                        accepted_terminal = reviewer_card.get("terminal_review")
                        accepted_evidence = (
                            accepted_terminal.get("evidence")
                            if isinstance(accepted_terminal, Mapping)
                            else None
                        )
                        if not isinstance(accepted_evidence, Mapping):
                            accepted_evidence = {}
                        accepted_binding = accepted_evidence.get("quality_review")
                        accepted_receipt = reviewer_latest.get("quality_review_receipt")
                        # ONE admitted target for both the receipt (checked by
                        # the verifier below) and the retained binding.
                        accepted_admitted = _admitted_reviewer_target(
                            card,
                            request_id,
                            accepted_receipt,
                            retained_sealed_binding(
                                accepted_binding,
                                accepted_evidence.get("workspace"),
                                accepted_receipt,
                            ),
                        )
                        receipt = _verified_accepted_quality_review_receipt(
                            reviewer_latest,
                            reviewer_card,
                            reviewer_request_id,
                            accepted_admitted,
                            task_id,
                        )
                    except (LaunchRejected, WorkspaceError) as exc:
                        raise WorkspaceError(
                            f"quality_reviewer_accepted_invalid:{reviewer_request_id}:{exc}"
                        ) from exc
                    accepted_bound_target = (
                        str(accepted_binding.get("target_request_id") or "")
                        if isinstance(accepted_binding, Mapping)
                        else ""
                    )
                    if (
                        accepted_admitted != request_id
                        and accepted_bound_target != accepted_admitted
                    ) or accepted_bound_target not in {"", accepted_admitted}:
                        raise WorkspaceError(
                            f"quality_reviewer_target_mismatch:{reviewer_request_id}"
                        )
                    verified_reviewer_reports.append(
                        reviewer_hub_inspection.stamp_report(
                            receipt["report"], reviewer_request_id, reviewer_unreachable
                        )
                    )
                    verified_receipt_sha256[reviewer_request_id] = _receipt_sha256(
                        receipt
                    )
                    verified_reviewer_tasks.append(
                        (reviewer_task_id, None, True)
                    )
                    # NF-2026-01065: an accepted reviewer keeps the packet it
                    # was sealed against (when its retained home still proves
                    # it) and its receipt's own candidate key, exactly as the
                    # review_ready branch below and the preview fold do -- so
                    # the gate neither compares its report against itself nor
                    # reports ``packet_evidence_missing`` for a packet it has.
                    accepted_packet, accepted_key = accepted_reviewer_sealed_inputs(
                        accepted_evidence, receipt
                    )
                    if accepted_key:
                        verified_candidate_keys.add(accepted_key)
                    accepted_lens = str((receipt.get("report") or {}).get("lens") or "")
                    if accepted_packet is not None and accepted_lens:
                        sealed_review_packets.setdefault(accepted_lens, accepted_packet)
                    continue
                if reviewer_state != "review_ready":
                    raise WorkspaceError(
                        f"quality_reviewer_not_review_ready:{reviewer_request_id}"
                    )
                reviewer_metadata_path = self._metadata_from_events(reviewer_events)
                if reviewer_metadata_path is None:
                    raise WorkspaceError(
                        f"quality_reviewer_metadata_missing:{reviewer_request_id}"
                    )
                from .request_metadata_limits import REQUEST_METADATA_MAX_BYTES

                if (
                    reviewer_metadata_path.parent.resolve()
                    != self.process_dir.resolve()
                    or reviewer_metadata_path.is_symlink()
                    or not reviewer_metadata_path.is_file()
                    or reviewer_metadata_path.stat().st_size > REQUEST_METADATA_MAX_BYTES
                ):
                    raise WorkspaceError(
                        f"quality_reviewer_metadata_invalid:{reviewer_request_id}"
                    )
                try:
                    reviewer_metadata = json.loads(
                        reviewer_metadata_path.read_text(encoding="utf-8")
                    )
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise WorkspaceError(
                        f"quality_reviewer_metadata_unreadable:{reviewer_request_id}"
                    ) from exc
                reviewer_binding = reviewer_metadata.get("quality_review") or {}
                bound_target_request_id = str(
                    reviewer_binding.get("target_request_id") or ""
                )
                # NF-2026-02293: a cheap pre-filter -- this request, or the
                # request the predecessor link names. Whether the latter is
                # admitted is decided below on the verified receipt alone.
                if (
                    not bound_target_request_id
                    or bound_target_request_id
                    not in {request_id, linked_predecessor_request_id}
                    or str(reviewer_binding.get("target_task_id") or "") != task_id
                ):
                    raise WorkspaceError(
                        f"quality_reviewer_target_mismatch:{reviewer_request_id}"
                    )
                reviewer_workspace = WorkerWorkspace.from_metadata(
                    dict(reviewer_metadata["workspace"])
                )
                if enforce_scope(
                    reviewer_workspace,
                    git_phase="review_acceptance",
                    git_timeout=_worker_workspace.finalization_git_timeout_seconds(),
                ):
                    raise WorkspaceError(
                        f"quality_reviewer_workspace_mutated:{reviewer_request_id}"
                    )
                receipt = _verified_quality_review_receipt(
                    reviewer_metadata,
                    reviewer_workspace,
                    reviewer_request_id,
                )
                # Recovered from the reviewer's own home and bound to the
                # receipt just verified above, so the gate decides the
                # supplemental question from the packet ITSELF rather than from
                # the report's account of it. Unprovable packets return None
                # and are simply absent.
                reviewer_packet = sealed_review_packet(
                    reviewer_metadata, reviewer_workspace, receipt
                )
                # NF-2026-02293: ONE admitted target, and both the receipt's
                # sealed target and the metadata binding must equal it.
                admitted_target_request_id = _admitted_reviewer_target(
                    card,
                    request_id,
                    receipt,
                    _carry_rules.sealed_reviewer_binding(receipt, reviewer_packet),
                )
                if _reviewer_target_split(
                    bound_target_request_id, receipt, admitted_target_request_id
                ):
                    raise WorkspaceError(
                        f"quality_reviewer_target_mismatch:{reviewer_request_id}"
                    )
                verified_reviewer_reports.append(
                    reviewer_hub_inspection.stamp_report(
                        receipt["report"], reviewer_request_id, reviewer_unreachable
                    )
                )
                verified_receipt_sha256[reviewer_request_id] = _receipt_sha256(receipt)
                verified_candidate_keys.add(_receipt_candidate_key(receipt))
                verified_reviewer_tasks.append(
                    (
                        str(reviewer_metadata.get("task_id") or ""),
                        reviewer_workspace,
                        False,
                    )
                )
                reviewer_report_lens = str(
                    (receipt.get("report") or {}).get("lens") or ""
                )
                if reviewer_packet is not None and reviewer_report_lens:
                    sealed_review_packets[reviewer_report_lens] = reviewer_packet
            # NF-2026-01054: a validation-only replay has no packet of its own;
            # a lens no verified reviewer brought a packet for reads the replayed
            # source request's packet, which ``replay_source_lens_packets``
            # admitted only on equal candidate bytes and a verified digest.
            for replay_lens, replay_packet in replay_packets.items():
                sealed_review_packets.setdefault(replay_lens, replay_packet)
            # NF-2026-01170: only dispositions bound to THIS candidate digest and
            # to the reviewer receipts just verified above reach the fold.
            accepted_finding_dispositions = bound_finding_dispositions(
                self,
                task_id,
                request_id,
                candidate_sha256=_disposition_candidate_sha256(
                    card, task_id, request_id
                ),
                receipt_sha256_by_reviewer=verified_receipt_sha256,
            )
            # NF-2026-01935: a ``manager:`` evidence id lifts no reviewer
            # finding, exactly like a ``validation:`` row id.
            reviewer_corrected_ids = (
                [
                    finding_id
                    for finding_id in correction_record["finding_ids"]
                    if not finding_id.startswith(
                        (VALIDATION_ROW_ID_PREFIX, MANAGER_EVIDENCE_ID_PREFIX)
                    )
                ]
                if correction_record is not None
                else []
            )
            with accept_phase("quality_gates"):
                quality_gate = quality_evidence.run_completion_quality_gate(
                    workspace.path,
                    baseline_root=self.repo,
                    changed_paths=changed,
                    requested_risk_tier=effective_requested_tier,
                    risk_signals=effective_risk_signals,
                    reviewer_reports=verified_reviewer_reports,
                    combined_tree_checks=combined_tree_checks,
                    worker_provider=str(latest.get("adapter_id") or runner),
                    human_approval=high_risk_approval,
                    reachability_inputs=self._candidate_reachability_inputs(
                        workspace, changed
                    ),
                    # The two inputs the supplemental decision needs, and nothing
                    # the gate can use to PASS anything: the packet each lens was
                    # sealed against, and how many re-reads that lens already had.
                    review_packets=sealed_review_packets,
                    supplemental_rounds=supplemental_rounds_completed(reviewers),
                    **(
                        {"finding_dispositions": accepted_finding_dispositions}
                        if accepted_finding_dispositions
                        else {}
                    ),
                    **({"debt_lifts_low": True} if debt_lifts_low else {}),
                    # Only a VALIDATED correction reaches the authoritative gate,
                    # so the lift it performs can never rest on a caller's claim
                    # nothing checked (NF-2026-01469).
                    # ``validation:<i>`` ids name a failed declared row, never a
                    # reviewer finding, so they never reach the reviewer gate.
                    **(
                        {"corrected_finding_ids": reviewer_corrected_ids}
                        if reviewer_corrected_ids
                        else {}
                    ),
                    # NF-2026-01189: the sealed-failed gate checks the validated
                    # correction repaired; the gate's fold still requires each to
                    # be green in THIS run before it clears anything.
                    **(
                        {"corrected_gate_check_ids": correction_cleared_gate_checks}
                        if correction_cleared_gate_checks
                        else {}
                    ),
                    # NF-2026-02308: reviewers the hub MEASURED as never having
                    # read the candidate are blind whatever they filed.
                    **(
                        {
                            "overlay_unreachable_reviewers": frozenset(
                                overlay_unreachable_ids
                            )
                        }
                        if overlay_unreachable_ids
                        else {}
                    ),
                    # NF-2026-01056: every report must be bound to THIS
                    # candidate's sealed bytes, and one byte-identical to a
                    # report its provider sealed for ANOTHER candidate is blind.
                    # A store read failure yields {} (never None).
                    # NF-2026-01065: the SEALED pre-correction hashes, never the
                    # corrected bytes now on the accept tree.
                    candidate_changed_path_hashes=reviewer_binding_hashes,
                    other_candidate_digests=(
                        _store_other_candidate_report_digests(
                            self.repo,
                            current_candidates={
                                f"{task_id}:{request_id}", *verified_candidate_keys
                            },
                            providers=[
                                str(report.get("provider") or "")
                                for report in verified_reviewer_reports
                                if isinstance(report, Mapping)
                            ],
                            # NF-2026-02665: a report sealed over these
                            # exact bytes (a validation-only replay) is
                            # this candidate, never another one.
                            candidate_changed_path_hashes=reviewer_binding_hashes,
                        )
                    ),
                )
            quality_gate["combined_tree"] = combined_tree
            quality_gate["neighbour_tests"] = neighbour_tests
            quality_gate["quality_policy_authority"] = policy_authority
            # WHO accepted, WHO chose the reviewer ids, and WHAT the tier was
            # asked to be -- on the record, in the accept event's own payload.
            #
            # ``confirm_high_risk`` stays an EXPLICIT manager input and is NOT
            # implied by the verified call: a high/critical acceptance remains a
            # decision someone made in words, and
            # ``explicit_human_approval_implied_by_caller`` states in the record
            # itself that it was not inferred. Should that ever change, this
            # field is where the audit has to say so.
            #
            # ``requested_risk_tier_source`` distinguishes a tier the manager
            # typed from one the finalizer measured, so a later reader can tell
            # an override from a default.
            #
            # The identity is same-uid local runtime state (provider, session
            # and window), never a credential, and it is best-effort: an
            # unverifiable route is recorded as unverified rather than
            # fabricated, and never blocks a promotion that has already passed
            # every gate above.
            manager_identity = _accept_manager_identity(core)
            quality_gate["accept_manager_identity"] = {
                "verified": bool(manager_identity),
                "provider": str(manager_identity.get("provider") or "")[:60],
                "session_id": str(
                    manager_identity.get("session_id")
                    or manager_identity.get("thread_id")
                    or ""
                )[:120],
                "window_id": str(manager_identity.get("window_id") or "")[:120],
            }
            quality_gate["accept_parameter_provenance"] = {
                "reviewer_request_ids": list(reviewer_ids),
                "reviewer_request_id_source": (
                    reviewer_ids_source
                    if reviewer_request_ids is None
                    else "manager_named"
                ),
                "requested_risk_tier": effective_requested_tier,
                "requested_risk_tier_source": (
                    "manager_override" if requested_risk_tier else "server_derived"
                ),
                "manager_requested_risk_tier": str(requested_risk_tier or ""),
                "server_derived_risk_tier": server_derived_risk_tier(card),
                # True only from an owner-authenticated path; a manager call
                # never has one (NF-2026-01742).
                "explicit_human_approval": owner_human_approval,
                "explicit_human_approval_implied_by_caller": False,
                "explicit_human_approval_required_by_repository_policy": (
                    owner_approval_required
                ),
                "manager_high_risk_confirmation": {
                    "confirmed": bool(confirm_high_risk),
                    "actor": dict(quality_gate["accept_manager_identity"]),
                    # The reviewer receipts this accept re-verified and binds.
                    "evidence_ids": [
                        *(str(value) for value in reviewer_ids),
                        *(
                            "quality_review_receipt_sha256:"
                            + verified_receipt_sha256[str(value)]
                            for value in reviewer_ids
                            if verified_receipt_sha256.get(str(value))
                        ),
                    ],
                    "satisfied_explicit_human_approval_requirement": bool(
                        risk_profile.get("explicit_human_approval_required")
                        and high_risk_approval
                        and not owner_human_approval
                    ),
                },
                "destructive_change_confirmed_by_manager": bool(
                    confirm_destructive_change
                ),
            }
            if not quality_gate.get("passed"):
                quality_blockers = quality_gate.get("blocking_checks") or []
                if not isinstance(quality_blockers, list):
                    raise WorkspaceError("quality_gate_failed:invalid_blocking_checks")
                reason = quality_gate.get("config_error") or ",".join(str(v) for v in quality_blockers)
                # The acceptance fails either way, and with the identical error
                # string it always had. What changes is what has already
                # happened by the time the manager reads it: where the gate's
                # own plan authorized a bounded same-lens re-read of the same
                # sealed packet, that round is launched HERE, not left as an
                # instruction for someone to carry out. The implementation
                # worker is untouched -- its bytes are not what failed.
                #
                # NF-2026-01065: the corrected bytes leave the accept tree FIRST.
                # A round launched while they were still on it was sealed to a
                # correction nobody accepted, so its report could never bind
                # the sealed candidate and its lens stayed blind on the next
                # accept. Restored once here, the refusal below is the one the
                # ``WorkspaceError`` handler would have produced.
                restore_suffix = ""
                if correction_originals:
                    failed_restores = _restore_correction_originals(
                        workspace, correction_originals
                    )
                    if failed_restores:
                        restore_suffix = (
                            ":correction_restore_failed:"
                            + ",".join(failed_restores)[:200]
                        )
                supplemental = create_supplemental_inspection_rounds(
                    self,
                    request_id=request_id,
                    task_id=task_id,
                    reviewers=reviewers,
                    quality_gate=quality_gate,
                )
                if supplemental:
                    return {
                        "ok": False,
                        "error": (
                            "revalidation_failed:quality_gate_failed:"
                            + str(reason)[:400]
                            + restore_suffix
                        ),
                        "request_id": request_id,
                        "task_id": task_id,
                        "supplemental_inspection": supplemental,
                    }
                if correction_originals:
                    return {
                        "ok": False,
                        "error": (
                            "revalidation_failed:quality_gate_failed:"
                            + str(reason)[:400]
                            + restore_suffix
                        ),
                        "request_id": request_id,
                        "task_id": task_id,
                        accept_failure_cause.PRIVATE_RESULTS_KEY: None,
                    }
                raise WorkspaceError("quality_gate_failed:" + str(reason)[:400])
            if neighbour_skip_reason:
                # NF-2026-02667: the predicted blind-lens refusal did not happen, and
                # the neighbour stage never ran: never accept on that (fail closed).
                raise WorkspaceError(
                    "neighbour_tests_skipped:" + neighbour_skip_reason[:400]
                )
            quality_gate["destructive_diff_checks"] = destructive_rows
            quality_gate["destructive_diff_blockers"] = destructive_blockers
            quality_gate["destructive_change_confirmed"] = bool(
                confirm_destructive_change and destructive_blockers
            )
            def _neighbourhood_touched(canonical_drift):
                return _validation_neighbourhood_touched(
                    canonical_drift,
                    changed=changed,
                    neighbour_tests=neighbour_selection.tests,
                    immutable_inputs=declared_immutable_inputs,
                    declared_commands=_declared_validation_commands(card),
                )

            # The union run above (when there was one) is the same-identity
            # evidence for this tree; the finalizer receipt is the fallback.
            # NF-2026-03291: canonical moving only outside the validation
            # neighbourhood since the pin (an unrelated uncommitted file) leaves it
            # standing; the lock check below stays the final authority.
            if union_validation_reuse is not None:
                from . import accept_revalidation

                unlocked_drift = _canonical_drift_paths(
                    self.repo, pinned_head=pinned_head, pinned_delta=pinned_delta
                )
                union_validation_reuse = accept_revalidation.union_run_reuse(
                    union_validation_reuse,
                    repo=self.repo,
                    drift=unlocked_drift,
                    touched=(
                        True
                        if unlocked_drift is None
                        else _neighbourhood_touched(unlocked_drift)
                    ),
                    request_id=request_id,
                    base=getattr(workspace, "base_oid", None),
                    canonical_head=_canonical_head_oid(self.repo),
                )
            validation_reuse = union_validation_reuse or validation_reuse
            in_flight.advance("revalidating")
            # NF-2026-02409: the declared validation runs inside this workspace,
            # so a test or build step that rewrites a changed path moves its
            # digest without any worker edit. Hashing the changed paths right
            # before it lets the refusal below name the drift validation caused.
            pre_validation_hashes = _changed_path_hashes(workspace, changed)
            validations, full_validation_snapshot = _declared_validation_at_accept(
                validation_reuse
            )
            quality_gate["full_validation_snapshot"] = full_validation_snapshot
            _enforce_behavioral_gate(card, validations, quality_gate)
            # ``accepted_path_hashes`` IS ``stored_hashes`` unless a manager
            # correction was validated and applied above, in which case the
            # corrected paths carry their corrected digests -- so this still
            # proves the tree about to be promoted is the tree just validated.
            current_hashes = _changed_path_hashes(workspace, changed)
            stored_hash_refusal = _stored_hash_mismatch_refusal(
                accepted_path_hashes,
                current_hashes,
                candidate_root=workspace.path,
                canonical_root=self.repo,
                before_validation=pre_validation_hashes,
            )
            if stored_hash_refusal is not None:
                raise WorkspaceError(stored_hash_refusal)
            # NF-2026-02026: everything above ran outside the repo-wide promotion
            # lock, against the canonical pin taken before the first validation.
            # The lock enters ``held`` here, so the ``with`` above releases it on
            # every exit, and it stays held through promotion and the rest of the
            # accept.
            #
            # What the unlocked stretch read from live canonical, and why each
            # read is safe against a promotion that landed meanwhile:
            # - the combined tree, its union gate (``baseline_root``) and the
            #   neighbour selection are re-run below whenever canonical moved under
            #   a candidate or validation-neighbourhood path;
            # - the declared immutable-input manifest is re-read just below;
            # - the destructive-diff, policy-authority and main-gate baselines
            #   only compare candidate paths, so a drift that could change them
            #   overlaps ``changed`` and re-validates, and ``promote``'s own
            #   parent-baseline guard stays the last word on those paths;
            # - the path-hash compare above reads this request's retained worktree,
            #   which the request lock protects and no other accept writes.
            in_flight.advance("awaiting_promotion_lock")
            with accept_phase("promotion_lock_wait"):
                promotion_busy_reply = _enter_promotion_lock()
            if promotion_busy_reply is not None:
                return _reply_with_correction_restored(
                    workspace, correction_originals, promotion_busy_reply
                )
            inputs_moved = False
            if declared_immutable_inputs:
                locked_input_manifest = _path_manifest(self.repo, declared_immutable_inputs)
                inputs_moved = locked_input_manifest != current_input_manifest
                if inputs_moved:
                    stale_input_rebased = sorted(
                        relative
                        for relative in declared_immutable_inputs
                        if locked_input_manifest.get(relative)
                        != stored_input_manifest.get(relative)
                    )
                    if not _declared_validation_commands(
                        card
                    ) or _stale_inputs_touching_candidate(
                        stale_input_rebased,
                        [*(evidence.get("changed_paths") or []), *stored_hashes],
                    ):
                        return _reply_with_correction_restored(
                            workspace,
                            correction_originals,
                            {
                                "ok": False,
                                "error": (
                                    "stale_input:dependency_changed:"
                                    + ",".join(stale_input_rebased)
                                )[:500],
                                "request_id": request_id,
                                "task_id": task_id,
                            },
                        )
            canonical_drift = _canonical_drift_paths(
                self.repo, pinned_head=pinned_head, pinned_delta=pinned_delta
            )
            if (
                inputs_moved
                or canonical_drift is None
                or _neighbourhood_touched(canonical_drift)
            ):
                # Today's serial behaviour, confined to this rare case: the moved
                # canonical tree is validated again while the lock keeps it still.
                # Nothing recorded before the move stands in for this run: every
                # declared row runs again.
                validation_reuse = None
                union_validation_reuse = None
                combined_tree = None
                combined_tree_checks = []
                neighbour_selection = _select_neighbour_tests()
                neighbour_tests = neighbour_selection.evidence()
                if _combined_tree_required():
                    _validate_combined_tree()
                in_flight.advance("revalidating")
                revalidation_reuse = union_validation_reuse or validation_reuse
                validations, full_validation_snapshot = _declared_validation_at_accept(
                    revalidation_reuse
                )
                quality_gate["combined_tree"] = combined_tree
                quality_gate["neighbour_tests"] = neighbour_tests
                quality_gate["full_validation_snapshot"] = full_validation_snapshot
                _enforce_behavioral_gate(card, validations, quality_gate)
                # The re-validation ran in the same retained worktree: bytes it
                # rewrote are refused here, before anything reaches canonical.
                current_hashes = _changed_path_hashes(workspace, changed)
                stored_hash_refusal = _stored_hash_mismatch_refusal(
                    accepted_path_hashes,
                    current_hashes,
                    candidate_root=workspace.path,
                    canonical_root=self.repo,
                    before_validation=pre_validation_hashes,
                )
                if stored_hash_refusal is not None:
                    raise WorkspaceError(stored_hash_refusal)
        except GitCommandTimeout as exc:
            error_message = str(exc)[:500]
            if correction_originals:
                failed_restores = _restore_correction_originals(workspace, correction_originals)
                if failed_restores:
                    error_message += (
                        ":correction_restore_failed:" + ",".join(failed_restores)[:200]
                    )
            return {
                "ok": False,
                "error": error_message,
                "request_id": request_id,
                "task_id": task_id,
            }
        except WorkspaceError as exc:
            error_message = f"revalidation_failed:{exc}"
            # NF-2026-02473: the hidden-Unicode refusal names itself first.
            if str(exc).startswith(hidden_unicode_gate.REFUSAL_PREFIX):
                error_message = str(exc)
            if correction_originals:
                failed_restores = _restore_correction_originals(workspace, correction_originals)
                if failed_restores:
                    error_message += (
                        ":correction_restore_failed:" + ",".join(failed_restores)[:200]
                    )
            return {
                "ok": False,
                "error": error_message,
                "request_id": request_id,
                "task_id": task_id,
                accept_failure_cause.PRIVATE_RESULTS_KEY: getattr(exc, "results", None),
            }
        except BaseException:
            # Any other exception after the correction write (an OSError from
            # a later read/write on a second corrected path, or a raise from
            # a validation/gate helper) still leaves CORRECTED bytes in the
            # retained worktree unless they are restored before it propagates
            # (NF-2026-01469).
            if correction_originals:
                _restore_correction_originals(workspace, correction_originals)
            raise
        # NF-2026-01008: the correction receipt is checked against the CORRECTED
        # candidate about to be promoted -- the same predicate the post-promotion
        # receipt applies -- BEFORE any canonical write, and every canonical path
        # promotion may write is snapshotted so a later failure can roll it back.
        from . import process_launcher_acceptance as _acceptance

        try:
            if correction_record is not None and correction_record.get(
                DELETED_PATHS_KEY
            ):
                # NF-2026-01104: the same owner predicate, a deleted path read
                # as absent from the corrected candidate.
                correction_identity(
                    _acceptance._correction_identity,
                    correction_record,
                    _changed_path_hashes(workspace, changed),
                )
            elif correction_record is not None:
                _acceptance.verify_manager_correction_candidate(
                    correction_record, _changed_path_hashes(workspace, changed)
                )
            canonical_preimages = _acceptance.canonical_preimages(self.repo, changed)
        except (OSError, WorkspaceError) as exc:
            reason = str(exc)
            refusal: dict[str, Any] = {
                "ok": False,
                "error": reason[:500],
                "request_id": request_id,
                "task_id": task_id,
                "promoted_paths": [],
            }
            if reason.startswith(_acceptance.MANAGER_CORRECTION_RECEIPT_MISMATCH):
                refusal["mismatch_field"] = reason.partition(":")[2]
            return _reply_with_correction_restored(
                workspace, correction_originals, refusal
            )
        # Promote exactly the merged bytes validated in the combined tree (NF-2026-01381 part A).
        combined_tree = full_validation_snapshot.get("combined_tree") or {}
        in_flight.advance("promoting")
        try:
            # NF-2026-01469: promotion can raise before writing any byte (a
            # backwards-version refusal) or mid-write; either way CORRECTED
            # bytes must not be left behind in the retained worktree.
            with accept_phase("promotion"):
                promoted = self._promote_accepted_candidate(
                    workspace, changed, merged_hashes=combined_tree.get("merged_paths")
                )
        except WorkspaceError as exc:
            # NF-2026-01008: a mid-write failure leaves no canonical byte behind.
            _acceptance.restore_canonical_preimages(self.repo, canonical_preimages)
            if correction_originals:
                _restore_correction_originals(workspace, correction_originals)
            # NF-2026-01960: a pre-write promotion conflict answers with the
            # full error and its {path, expected/observed/candidate sha256}
            # entries instead of a bare state name; nothing was written, so the
            # task stays in review. Any other error propagates unchanged.
            from .promotion_conflict_detail import promotion_conflict_reply

            conflict_reply = promotion_conflict_reply(str(exc))
            if conflict_reply is None:
                raise
            return {
                "ok": False,
                **conflict_reply,
                "request_id": request_id,
                "task_id": task_id,
            }
        except BaseException:
            _acceptance.restore_canonical_preimages(self.repo, canonical_preimages)
            if correction_originals:
                _restore_correction_originals(workspace, correction_originals)
            raise

        # NF-2026-01008 (rework a): from the first canonical write until the
        # card is durably finalized, EVERY non-success exit restores canonical
        # pre-images -- the typed refusals below return after restoring, and any
        # other exception (a RuntimeError, KeyboardInterrupt, ...) restores in
        # the outer handler and re-raises. Once task_engine.accept_review has
        # landed the accept, canonical holds the accepted outcome and is kept.
        try:
            in_flight.advance("recording")
            # NF-2026-01518: the paths promotion three-way merged, exactly as the
            # combined tree validated them; canonical now holds their MERGED bytes.
            merged_paths = combined_tree.get("merged_paths") or {}
            # NF-2026-03052: promotion dropped no-op paths (created then deleted,
            # or restored by a correction), so ``promoted`` omits them; the receipt
            # carries the same set through the same predicate. Real paths are kept.
            from .promotion_merge import drop_noop_candidate_hashes

            receipt_path_hashes = drop_noop_candidate_hashes(
                workspace, accepted_path_hashes
            )
            try:
                with accept_phase("accepted_outcome_receipt"):
                    accepted_outcome_receipt = _accepted_outcome_receipt(
                        self.repo,
                        task_id=task_id,
                        request_id=request_id,
                        claim_epoch=int(card.get("claim_epoch") or 0),
                        base_oid=str(workspace_meta.get("base_oid") or ""),
                        promoted_paths=promoted,
                        changed_path_hashes=receipt_path_hashes,
                        attempt_artifact_manifest=attempt_artifact_receipt,
                        # Named only when a correction landed, so an accept without one
                        # calls exactly the receipt builder it always called. A
                        # correction that deletes a path is spliced in below instead
                        # (NF-2026-01104): the builder cannot express a removed path.
                        **(
                            {"manager_correction": correction_record}
                            if correction_record is not None
                            and not correction_record.get(DELETED_PATHS_KEY)
                            else {}
                        ),
                        # Likewise named only when a merge landed: each merge consumed
                        # its path's accepted (sealed or corrected) bytes.
                        **(
                            {
                                "promotion_merge": {
                                    "paths": sorted(merged_paths),
                                    "candidate_path_hashes": {
                                        relative: accepted_path_hashes.get(relative)
                                        for relative in merged_paths
                                    },
                                    "merged_path_hashes": dict(merged_paths),
                                }
                            }
                            if merged_paths
                            else {}
                        ),
                    )
                    if correction_record is not None and correction_record.get(
                        DELETED_PATHS_KEY
                    ):
                        accepted_outcome_receipt = receipt_with_correction(
                            accepted_outcome_receipt,
                            correction_record,
                            _acceptance._correction_identity,
                        )
                    # NF-2026-02241: corrected paths admitted by an allowed_writes
                    # amendment were never sealed, so the receipt names them
                    # (``manager_correction.amended_paths``); without one it is unchanged.
                    # NF-2026-01104: a created path is unsealed the same way.
                    unsealed = unsealed_correction_paths(correction_record)
                    if correction_record is not None and unsealed:
                        from . import manager_card_amend

                        accepted_outcome_receipt = manager_card_amend.receipt_with_amended_paths(
                            accepted_outcome_receipt,
                            {**correction_record, "paths_outside_candidate": unsealed},
                        )
            except (OSError, TypeError, ValueError, WorkspaceError) as exc:
                # NF-2026-01008: the accept is atomic. Every promoted canonical
                # path goes back to its pre-image, so a failure here leaves the
                # card in review with nothing half-accepted. The retained worktree
                # must not keep CORRECTED bytes either, or the next review trips
                # review_workspace_hash_mismatch (NF-2026-01518).
                reason = str(exc)
                receipt_mismatch = reason.startswith(
                    _acceptance.MANAGER_CORRECTION_RECEIPT_MISMATCH
                )
                error_message = (
                    reason if receipt_mismatch else f"accepted_outcome_receipt_failed:{exc}"
                )
                canonical_restore_failed = _acceptance.restore_canonical_preimages(
                    self.repo, canonical_preimages
                )
                if correction_originals:
                    failed_restores = _restore_correction_originals(
                        workspace, correction_originals
                    )
                    if failed_restores:
                        error_message += (
                            ":correction_restore_failed:" + ",".join(failed_restores)[:200]
                        )
                receipt_failure: dict[str, Any] = {
                    "ok": False,
                    "error": error_message[:500],
                    "request_id": request_id,
                    "task_id": task_id,
                    "promoted_paths": sorted(canonical_restore_failed),
                    "rolled_back_paths": sorted(
                        set(promoted) - set(canonical_restore_failed)
                    ),
                }
                if receipt_mismatch:
                    receipt_failure["mismatch_field"] = reason.partition(":")[2]
                if canonical_restore_failed:
                    receipt_failure["canonical_restore_failed"] = sorted(
                        canonical_restore_failed
                    )[:20]
                return receipt_failure

            with accept_phase("acceptance_evidence_record"):
                acceptance_evidence_record = self._canonical_outcome_evidence(
                    request_id,
                    attempt_artifact_receipt,
                    level=evidence_levels.EvidenceLevel.FIXED_AND_VERIFIED,
                    verified_by=(
                        str(manager_identity.get("provider") or "").strip()[:60]
                        or "manager_unverified"
                    ),
                    message=(
                        "Manager revalidated, promoted, and accepted the exact sealed candidate."
                    ),
                )

            with accept_phase("card_finalize"):
                accept_result = task_engine.accept_review(
                    self.repo,
                    task_id,
                    runner=runner,
                    topic=topic,
                    request_id=request_id,
                    evidence={
                        "started_at": accept_started_at,
                        "promoted_paths": promoted,
                        "validation": validations,
                        "required_outputs": required_output_records,
                        "quality_gate": quality_gate,
                        "source_evidence_record": terminal_evidence_record.to_dict(),
                        "acceptance_evidence_record": acceptance_evidence_record,
                        "attempt_artifact_manifest": attempt_artifact_receipt,
                        # Named only when a drift in a frozen input the candidate never
                        # changed was rebased in place, so an accept without one records
                        # exactly what it always recorded (NF-2026-01543).
                        **(
                            {"stale_input_rebased": stale_input_rebased}
                            if stale_input_rebased
                            else {}
                        ),
                    },
                    accepted_outcome_receipt=accepted_outcome_receipt,
                )
            if not accept_result.get("ok"):
                # NF-2026-01008: the card was not finalized, so canonical must not
                # keep the promoted bytes either -- roll every promoted path back.
                finalize_restore_failed = _acceptance.restore_canonical_preimages(
                    self.repo, canonical_preimages
                )
                if correction_originals:
                    _restore_correction_originals(workspace, correction_originals)
                finalize_failure: dict[str, Any] = {
                    "ok": False,
                    "error": (
                        "promotion_finalize_failed:"
                        + str(accept_result.get("stderr") or accept_result.get("stdout") or "")
                    )[:500],
                    "request_id": request_id,
                    "task_id": task_id,
                    "promoted_paths": sorted(finalize_restore_failed),
                    "rolled_back_paths": sorted(
                        set(promoted) - set(finalize_restore_failed)
                    ),
                }
                if finalize_restore_failed:
                    finalize_failure["canonical_restore_failed"] = sorted(
                        finalize_restore_failed
                    )[:20]
                return finalize_failure
        except BaseException:
            _acceptance.restore_canonical_preimages(self.repo, canonical_preimages)
            if correction_originals:
                _restore_correction_originals(workspace, correction_originals)
            raise

        # NF-2026-02543: the accept landed, so the retained worktree keeps the
        # promoted corrected bytes; every exit before this line restored them.
        correction_restore.disarm()
        # NF-2026-02241: a correction's allowed_writes amendment lands on the
        # card only now, add-only, so a refused accept amends nothing.
        from . import manager_card_amend

        with accept_phase("allowed_writes_amendment"):
            allowed_writes_amendment = manager_card_amend.record_accept_amendment(
                self.repo, task_id=task_id, request_id=request_id, record=correction_record
            )

        # NF-2026-01828: only AFTER the accept landed, so a refused or failed
        # accept records nothing. The accept is never undone by a failure here.
        with accept_phase("finding_dispositions"):
            auto_finding_dispositions = record_accept_finding_dispositions(
                self,
                task_id=task_id,
                request_id=request_id,
                card=card,
                reviewer_ids=reviewer_ids,
                reviewer_reports=verified_reviewer_reports,
                reviewer_tasks=verified_reviewer_tasks,
                receipt_sha256_by_reviewer=verified_receipt_sha256,
                correction_record=correction_record,
                accepted_outcome_receipt=accepted_outcome_receipt,
                # NF-2026-02834: exactly the rows the authoritative gate lifted.
                recorded_debt=(quality_gate.get("quality_verdict") or {}).get(
                    "manager_recorded_debt"
                ),
            )

        with accept_phase("needfix_closure"):
            needfix_closure = self._close_accepted_task_needfix(task_id, request_id)

        with accept_phase("reviewer_finalization"):
            verified_reviewer_ids = [
                tid for tid, _ws, _accepted in verified_reviewer_tasks
            ]
            disposition_result = task_engine.disposition_reviewer_children(
                self.repo,
                task_id,
                verified_reviewer_task_ids=verified_reviewer_ids,
                parent_request_id=request_id,
                disposition="accepted",
            )
            try:
                disposition_payload = json.loads(
                    str(disposition_result.get("stdout") or "{}")
                )
            except (TypeError, json.JSONDecodeError):
                disposition_payload = {}
            finalized_set = set(disposition_payload.get("finalized") or [])
            reviewer_finalization: list[dict[str, Any]] = []
            for reviewer_task_id, reviewer_workspace, already_accepted in (
                verified_reviewer_tasks
            ):
                row = {
                    "task_id": reviewer_task_id,
                    "finished": already_accepted or reviewer_task_id in finalized_set,
                    "cleanup_error": "",
                }
                if reviewer_workspace is None:
                    reviewer_finalization.append(row)
                    continue
                try:
                    with accept_phase("workspace_cleanup"):
                        cleanup_workspace(
                            reviewer_workspace.repo,
                            reviewer_workspace.path,
                            reviewer_workspace.home,
                            background=True,
                        )
                except WorkspaceError as exc:
                    row["cleanup_error"] = str(exc)[:300]
                reviewer_finalization.append(row)

        # One reply definition, so the cleanup-failed path cannot drift.
        with accept_phase("learning_commit_owed"):
            learning_owed = learning_commit.commit_owed(
                task_id=task_id, request_id=request_id, outcome="accepted",
                changed_paths=list(promoted), evidence_reference=str(
                    (acceptance_evidence_record or {}).get("reference") or ""),
            )
        # One evidence row per skill this card actually received, with the
        # actor DERIVED from the card's own runner. Measured 2026-09-08: across
        # 3,383 recorded decisions there were 0 evidence rows, because the only
        # path was a manager typing skill_add_evidence with a free-text actor --
        # and the one "active" record had 5 rows from a single canonical actor
        # under two spellings. Deriving the actor is what makes two independent
        # actors mean two. Never raises; activation stays a manager decision.
        with accept_phase("decision_evidence"):
            manager_skill_tools.record_decision_evidence(
                self.repo, task_id=task_id, request_id=request_id, outcome="accepted"
            )
        # Imported here, not at module scope: the seam guard treats a function
        # -body import as a binding, and neither module is a ``process_launcher``
        # seam a test could patch.
        from . import learning_commit_store as _learning_store
        from . import needfix_store as _needfix_store

        # Findings that SURVIVED ingest but were not acted on. The accept
        # landed, so nothing here blocked it -- and the reviewer card that
        # carries them is finalized in this same call and archived later (1,796
        # so far), which is where 589 accepted-shape findings went. Drafted
        # from the reports this accept actually verified; the manager files one
        # with needfix_add, or lets it land through capture_proposal as
        # captured/unverified. The DESCRIPTION stays the manager's.
        with accept_phase("needfix_candidates"):
            surviving_findings = _needfix_store.fold_draft_for_receipt(
                _needfix_store.draft_from_review_evidence(
                    {
                        "task_id": task_id,
                        "terminal_review": {
                            "evidence": {
                                "request_identity": {
                                    "request_id": request_id, "task_id": task_id,
                                },
                                "changed_paths": list(promoted),
                                "attempt_artifact_manifest": attempt_artifact_receipt,
                                "quality_gate": {
                                    "quality_verdict": {
                                        "reviewer_reports": verified_reviewer_reports,
                                    },
                                },
                            },
                        },
                    },
                    request_id=request_id,
                )
            )
            # NF-2026-02664: a finding the manager already disposed for this request
            # (the pre-accept read above), or named in the accepted correction, is
            # decided -- not a candidate. Folded in place: the draft is local.
            if isinstance(surviving_findings, dict):
                surviving_findings.update(
                    drop_decided_needfix_candidates(
                        surviving_findings,
                        manager_dispositions=accepted_finding_dispositions,
                        corrected_finding_ids=(correction_record or {}).get("finding_ids") or (),
                    )
                )
        # Measured 2026-09-08: 3,383 accept/reject decisions produced 130
        # session documents, and the injected bundle's session section read
        # evidence_count 0 in 743 of 743 requests -- every mandated session
        # query was empty by construction. One event document per decision,
        # through the same context_writes path the learning-commit projection
        # uses. No model call; learning_commit still owns the lesson text.
        with accept_phase("decision_event"):
            session_decision_event = _learning_store.record_decision_event(
                self.repo,
                task_id=task_id,
                request_id=request_id,
                decision="accepted",
                changed_path_hashes=accepted_path_hashes,
                changed_paths=list(promoted),
                failure_category="",
            )
        accepted_reply = {
            "ok": True, "request_id": request_id, "task_id": task_id,
            "promoted_paths": promoted,
            "reviewer_finalization": reviewer_finalization,
            "acceptance_evidence_record": acceptance_evidence_record,
            "accepted_outcome_receipt": accepted_outcome_receipt,
            "needfix_closure": needfix_closure,
            "auto_finding_dispositions": auto_finding_dispositions,
            "learning_commit_owed": learning_owed,
            # NF-2026-01114: the one fact the inline learning close-out needs to
            # default a disposition for a clean accept; never a caller's claim.
            LEARNING_CLEAN_ACCEPT_KEY: is_clean_accept_for_learning(
                card=card,
                correction_record=correction_record,
                reviewer_reports=verified_reviewer_reports,
            ),
            "needfix_candidates": surviving_findings,
            "session_decision_event": session_decision_event,
            # The same provenance the accept EVENT carries, in the reply, so a
            # caller can see which reviewer ids were used and who supplied them
            # without re-reading the card it just finished.
            "accept_parameter_provenance": quality_gate.get(
                "accept_parameter_provenance", {}
            ),
            "accept_manager_identity": quality_gate.get("accept_manager_identity", {}),
            # The frozen inputs this accept rebased over, as the event records
            # them (NF-2026-01543); absent when nothing drifted.
            **(
                {"stale_input_rebased": stale_input_rebased}
                if stale_input_rebased
                else {}
            ),
            # The correction's recorded allowed_writes amendment (NF-2026-02241);
            # absent when the correction named none.
            **(
                {"allowed_writes_amendment": allowed_writes_amendment}
                if allowed_writes_amendment is not None
                else {}
            ),
        }
        from .validation_compiler_cache import accept_candidate_entries

        accept_candidate_entries(self.repo, request_id)  # NF-2026-02097: warm builds, best effort
        try:
            with accept_phase("workspace_cleanup"):
                cleanup_workspace(
                    workspace.repo, workspace.path, workspace.home, background=True
                )
        except WorkspaceError as exc:
            with accept_phase("retention_event"):
                self._retention_event({
                    "request_id": request_id,
                    "task_id": task_id,
                    "runner": runner,
                    "topic": topic,
                    "adapter_id": latest.get("adapter_id"),
                    "state": "accepted",
                    "accepted": True,
                    "promoted_paths": promoted,
                    "cleanup_error": str(exc)[:500],
                    "reviewer_finalization": reviewer_finalization,
                    "acceptance_evidence_record": acceptance_evidence_record,
                    "accepted_outcome_receipt": accepted_outcome_receipt,
                    "needfix_closure": needfix_closure,
                    "learning_commit_owed": learning_owed,
                    "finished_at": _utcnow(),
                }, disposition="retained_in_place")
            return {**accepted_reply, "cleanup_error": str(exc)[:500]}

        with accept_phase("retention_event"):
            self._retention_event({
                "request_id": request_id,
                "task_id": task_id,
                "runner": runner,
                "topic": topic,
                "adapter_id": latest.get("adapter_id"),
                "state": "accepted",
                "accepted": True,
                "promoted_paths": promoted,
                "learning_commit_owed": learning_owed,
                "reviewer_finalization": reviewer_finalization,
                "acceptance_evidence_record": acceptance_evidence_record,
                "accepted_outcome_receipt": accepted_outcome_receipt,
                "needfix_closure": needfix_closure,
                "finished_at": _utcnow(),
            }, disposition="removed")
        return accepted_reply


# NF-2026-03309: a pre-write promotion conflict refusal is handed back to its
# worker once the accept ended; rebound here, after the def, so the body stays as is.
accept_review = _promotion_conflict_return.returns_conflict(
    accept_review, hand_promotion=_HAND_PROMOTION_PAYLOAD
)


def dismissal_probe_skip_reason(
    reviewer_receipt: Any, finding_id: str, counter_evidence: Any
) -> str | None:
    """Why the probe of one dismissal cannot change its outcome, else None.

    NF-2026-02856: a LOW or MEDIUM finding whose counter_evidence already
    carries a contract citation (path:line, ``card:`` or ``kb:`` quote) is
    dismissable on that citation, so the coordinator skips its probe and the
    stored reproduction receipt records the reason. Every other finding -- HIGH
    or above, an uncited dismissal, an unknown or ambiguous id -- keeps its
    probe. The citation and severity rules are the orchestrator's own.
    """
    from . import finding_reproduction, quality_evidence, review_orchestrator

    report = reviewer_receipt.get("report") if isinstance(reviewer_receipt, dict) else None
    if not isinstance(report, dict):
        return None
    rows = review_orchestrator._bound_findings(report, finding_id)
    if len(rows) != 1 or str(rows[0].get("severity") or "") not in {
        quality_evidence.SEVERITY_LOW,
        quality_evidence.SEVERITY_MEDIUM,
    }:
        return None
    return finding_reproduction.probe_skip_reason(
        citations=review_orchestrator._contract_citations(str(counter_evidence or ""))
    )


def dispose_review_finding(
    self: Any,
    *,
    task_id: str,
    request_id: str,
    reviewer_request_id: str,
    finding_id: str,
    disposition: str,
    counter_evidence: str,
    reason: str,
    progress: Any = None,
) -> dict[str, Any]:
    """Record one manager disposition of one non-blocking reviewer finding.

    Same manager gate as :meth:`resolve_review_route_hold`. The binding --
    the reviewer receipt and the candidate digest -- is derived here from
    the server-sealed reviewer evidence and the target's terminal evidence,
    never from the caller. It never accepts the target (NF-2026-01170).
    ``progress`` is an optional ``(elapsed_seconds, deadline_seconds)`` sink
    called while a coordinator reproduction runs (NF-2026-02095).
    """
    # Re-bound from the ``process_launcher`` module object, as in
    # :func:`accept_review`, so monkeypatches of that module still apply.
    from . import process_launcher as _pl

    Path = _pl.Path
    _parse_card = _pl._parse_card
    core = _pl.core
    review_orchestrator = _pl.review_orchestrator

    route = core.manager_bootstrap()
    identity = route.get("manager_route") if isinstance(route, dict) else None
    if not isinstance(identity, dict) or route.get("role") != "manager":  # route is a dict
        return {"ok": False, "error": "verified_manager_identity_required"}
    if not route.get("repo") or Path(str(route["repo"])).resolve() != self.repo:
        return {"ok": False, "error": "manager_repository_mismatch"}
    if not core.writes_allowed():
        return {"ok": False, "error": "write_gate_closed"}
    provider = str(identity.get("provider") or route.get("provider") or "").strip()
    session_id = str(identity.get("thread_id") or identity.get("session_id") or "").strip()
    if not provider or not session_id:
        return {"ok": False, "error": "manager_session_identity_missing"}
    review_db = review_orchestrator.canonical_review_db(self)
    if review_db is None:
        return {"ok": False, "error": "review_storage_unavailable"}
    try:
        card = _parse_card(self._show_task(task_id), task_id)
    except Exception as exc:  # noqa: BLE001 -- an unreadable target binds nothing
        return {"ok": False, "error": f"task_lookup_failed:{exc}"[:300]}
    # An accepted target's outcome is sealed in its accepted_outcome_receipt;
    # a disposition recorded afterwards could only contradict it
    # (NF-2026-01682). Same finished predicate as the task lifecycle.
    if isinstance(card, dict) and core._lifecycle_state(card) == "finished":
        return {
            "ok": False,
            "error": "review_finding_disposition_frozen_after_accept",
            "detail": {
                "task_status": str(card.get("status") or ""),
                "worker_status": str(card.get("worker_status") or ""),
            },
        }
    bound = next(
        (
            row
            for row in reviewer_evidence(self, task_id, request_id)
            if row.get("usable")
            and str(row.get("request_id") or "") == str(reviewer_request_id)
        ),
        None,
    )
    # NF-2026-01204: a disposition binds only the request identity and the
    # candidate digest. The sealed packet digest is not required, so a
    # validation_failed candidate (which never seals a packet) still binds.
    identity_values = review_orchestrator._target_identity_values(card)
    target_values = identity_values or {}
    target_task_id = str(target_values.get("target_task_id") or "")
    target_request_id = str(target_values.get("target_request_id") or "")
    target_candidate = str(target_values.get("candidate_sha256") or "")
    # Terminal evidence that resolves for another request belongs to that
    # request: nothing may be recorded against it (NF-2026-01180).
    request_mismatch = bool(target_request_id) and target_request_id != str(request_id)
    # NF-2026-02490: the same reader the accept fold binds against.
    bound_candidate = review_orchestrator.disposition_candidate_sha256(
        card, task_id, request_id
    )
    # RM-2026-00083: a report carrying an executable reproduction spec gets
    # the coordinator's reproduction callback; any other report takes the
    # exact pre-existing path, with no callback at all. NF-2026-02184: only a
    # dismissal needs proof -- a confirmation never blocks on a reproduction.
    from . import finding_reproduction

    reproduction: dict[str, Any] = {}
    bound_receipt = (bound or {}).get("receipt")
    if disposition == "dismissed" and finding_reproduction.report_has_spec(
        bound_receipt.get("report") if isinstance(bound_receipt, dict) else None
    ):
        # NF-2026-02095: the run is bounded by the module deadline and feeds
        # ``progress`` while it waits; past the deadline the disposition is
        # stored with an UNRUNNABLE ``timeout`` receipt instead of hanging.
        # NF-2026-02856: a probe still running past the probe limit returns a
        # named pending refusal (nothing stored; re-call) until it is as old as
        # the deadline, and a LOW/MEDIUM dismissal citing the contract skips it.
        reproduction["reproduce"] = finding_reproduction.manager_reproducer(
            self,
            task_id=task_id,
            request_id=request_id,
            card=card,
            progress=progress,
            skip_reason=lambda bound_finding_id: dismissal_probe_skip_reason(
                bound_receipt, bound_finding_id, counter_evidence
            ),
        )
    result = review_orchestrator.ReviewOrchestrator(
        self, db_path=review_db
    ).dispose_review_finding(
        task_id=task_id,
        request_id=request_id,
        reviewer_request_id=reviewer_request_id,
        finding_id=finding_id,
        disposition=disposition,
        counter_evidence=counter_evidence,
        reason=reason,
        actor=f"{provider}:{session_id}",
        reviewer_receipt=(bound or {}).get("receipt"),
        candidate_sha256=bound_candidate,
        # NF-2026-02834: the CANONICAL repository's policy, never a candidate's.
        **(
            {"debt_policy_refusal": quality_evidence.low_debt_policy_refusal(self.repo)}
            if disposition == "debt"
            else {}
        ),
        **reproduction,
    )
    if result.get("error") != "review_finding_disposition_candidate_unavailable":
        return result
    # Names and ids only: never a hash, a path or evidence content. Only the
    # fields a disposition binds are named; a task id that resolves to
    # another task is as unbound as an empty one.
    if identity_values is None:
        unresolved = ["terminal_evidence"]
    elif request_mismatch:
        unresolved = ["request_mismatch"]
    else:
        unresolved = sorted(
            field
            for field, resolved in (
                ("target_task_id", bool(target_task_id) and target_task_id == task_id),
                ("target_request_id", bool(target_request_id)),
                ("candidate_sha256", bool(target_candidate)),
            )
            if not resolved
        ) or ["candidate_sha256"]
    return {
        **result,
        "detail": {
            "unresolved": unresolved,
            "task_status": str(card.get("status") or ""),
            "task_substatus": str(
                card.get("substatus") or card.get("terminal_substatus") or ""
            ),
            "terminal_request_id": target_request_id,
            "requested_request_id": str(request_id),
        },
    }


def review_finding_dispositions(
    self: Any, task_id: str, request_id: str
) -> list[dict[str, Any]]:
    """READ-ONLY: stored finding dispositions for one exact target request."""
    from . import process_launcher as _pl

    review_orchestrator = _pl.review_orchestrator

    review_db = review_orchestrator.canonical_review_db(self)
    if review_db is None:
        return []
    return review_orchestrator.ReviewOrchestrator(
        self, db_path=review_db
    ).review_finding_dispositions(task_id=task_id, request_id=request_id)
