"""NF-2026-01922: return a red declared validation to the same worker, once per signature.

About a third of sampled manager rejects said the code was right and only the
card's declared validation failed; each one cost a manager decision that was
purely mechanical: ``reject_review(to=pending)`` with the failing command and
tail, then a relaunch on the same adapter and model. This module owns that step.

Two halves, so the finalizer never acts while it still holds its request lock:

* :func:`plan` runs inside the finalizer, before the ``validation_failed``
  review transition is written. It returns the keys merged into the terminal
  evidence: the decision record, and -- only for an auto-return -- the
  ``manager_callback_deferred`` marker ``task_engine.mark_terminal_review``
  already honours, so no manager callback that needs a decision is enqueued.
* :func:`after_finalize` runs after the finalizing request released its lock.
  It re-reads the card, rejects it back to pending through
  ``core.reject_review`` pinned to the planned request
  (``predecessor_request_id``; a terminal review that moved to another
  request is refused as ``predecessor_request_id_stale`` and the plan is
  dropped as ``stale_plan``), records a mechanical-rework event, and
  relaunches through ``launch``. Any other failure wakes the manager
  immediately; a crash between the halves still surfaces through the callback
  store's deferred-review grace wake.

Auto-return needs all of: a failing declared command (NF-2026-02940: or a
failed host-stage build step, or quality-gate blockers with every declared row
green), no environmental or
operational classification (the terminal-evidence key
``validation_environment_disposition`` the launcher writes, or
``is_operational_validation_failure``), a failure signature never
auto-returned before, fewer than :data:`MAX_AUTO_RETURNS` prior auto-returns,
and a reject that leaves the rework depth under
``launch_replay_guard.REJECT_DEPTH_CAP``. Everything else goes to the manager
exactly as before, with the prior auto-return count on the evidence (and
therefore on the validation_failed packet).

NF-2026-02718: before such a hold is recorded, its failing tests are rerun once
alone (``load_flake_rerun``). When all of them pass, the hold becomes a
``load_flake_replay``: :func:`after_finalize` rejects the card as
``validation_environment`` and starts one validation-only replay of the same
candidate, at most once per candidate and failure signature.

NF-2026-02986: a gate-only auto-return whose blocking check failed in a test
file the candidate did not change, when canonical changed that file since the
candidate's base or the file passes alone on the candidate tree, becomes a
``base_red_or_flake`` replay on the same path instead (:func:`_with_gate_flake`).

NF-2026-03025: the same path takes a gate-only auto-return whose every blocking
check timed out (``validation_replay_policy.gate_timeout_verdict``): a check
that only ran out of time is no verdict on the code, so no paid worker is
relaunched. A second timeout of the same candidate and signature is held for
the manager; one real red check, or an unreadable row, keeps the auto-return.

NF-2026-03011: a blocking gate check whose row is ``not_available`` (the
validation sandbox refused to launch it) is no blocker here: a gate blocked only
by such checks is held for the manager as ``quality_gate_check_not_available``
and never relaunches a worker. The gate itself still blocks accept.
"""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from . import (
    core,
    launch_replay_guard,
    load_flake_rerun,
    process_identity,
    promotion_conflict_detail,
    sqlite_readonly,
    task_store,
    validation_base_triage,
    validation_failed_packet,
    validation_failure_markers,
    validation_replay_policy,
)
from .platform_io import atomic_replace
from .process_launcher_validation import is_operational_validation_failure

SCHEMA_ID = "aiworkhub.validation_auto_rework.v1"
REASON_CODE = "validation_auto_rework"
ACTOR = "aiworkhub_validation_auto_rework"
EVENT = "validation_auto_rework"
# NF-2026-02835: kept apart from EVENT, whose latest row is the receipt the packet reads.
DECLINE_EVENT = "validation_auto_rework_declined"
DECISION_AUTO_RETURN = "auto_return"
DECISION_MANAGER = "manager"
DECISION_STALE_PLAN = "stale_plan"
# NF-2026-02718: every failing test passed alone; replay the validation once.
DECISION_LOAD_FLAKE_REPLAY = "load_flake_replay"
# NF-2026-02986: a blocking gate check failed in a test file the candidate did not
# touch (changed in canonical since its base, or green alone): replay once.
DECISION_BASE_RED_OR_FLAKE = validation_replay_policy.BASE_RED_OR_FLAKE
# The decisions after_finalize carries out; both defer the manager callback.
_EXECUTED_DECISIONS = (DECISION_AUTO_RETURN, DECISION_LOAD_FLAKE_REPLAY, DECISION_BASE_RED_OR_FLAKE)
_REPLAY_DECISIONS = (DECISION_LOAD_FLAKE_REPLAY, DECISION_BASE_RED_OR_FLAKE)
# NF-2026-03309: a real merge conflict is returned like a red validation; the review
# substates a return may start from, and the one a conflict record names.
PROMOTION_CONFLICT_STATE = "promotion_conflict"
_RETURN_STATES = ("validation_failed", PROMOTION_CONFLICT_STATE)
LOAD_FLAKE_REJECT_CATEGORY = validation_replay_policy.GATE_FLAKE_CATEGORY
# NF-2026-02944: a manager accept job of this request is in flight; the manager's
# decision wins, so the auto-return neither rejects nor relaunches.
DEFERRED_MANAGER_ACCEPT_IN_FLIGHT = "deferred_manager_accept_in_flight"
# core._resolve_reject_review_predecessor's refusal for a moved terminal review.
STALE_PREDECESSOR_ERROR = "predecessor_request_id_stale"
# Independent of the reject depth cap: distinct signatures alone could never
# loop past the cap, this bounds the mechanical laps even if the cap's
# counting rules change.
MAX_AUTO_RETURNS = 3
# Well under task_store.MAX_REWORK_FEEDBACK_BYTES: core refuses an over-cap
# reason instead of cutting it.
REASON_MAX_BYTES = 4000
_TAIL_MAX_BYTES = 2048
_MANAGER_FEEDBACK_MAX_BYTES = 1200
_HEADER = "validation_auto_rework signature={signature} auto_return={count}"
_HEADER_RE = re.compile(r"^validation_auto_rework signature=([0-9a-f]{64}) auto_return=(\d+)")
# NF-2026-02718: the durable record that this candidate+signature spent its replay.
_LOAD_FLAKE_HEADER = "validation_load_flake_replay signature={signature} candidate={candidate}"
_LOAD_FLAKE_HEADER_RE = re.compile(
    r"^validation_load_flake_replay signature=([0-9a-f]{64}) candidate=([0-9a-f]{64})"
)

# Volatile tokens stripped before hashing a failure tail. Order matters:
# timestamps before durations (both contain colon-separated digits).
_VOLATILE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<ts>"),
    (
        re.compile(
            r"(?i)[^\s'\"()\[\]<>,;]*(?:[\\/](?:te?mp|tmp[\w.-]*)[\\/]|pytest-of-|[\\/]pytest-\d+[\\/])"
            r"[^\s'\"()\[\]<>,;]*"
        ),
        "<tmp>",
    ),
    (re.compile(r"(?i)\bpid\s*[=:]?\s*\d+"), "pid=<pid>"),
    (re.compile(r"\b0x[0-9a-fA-F]+\b"), "<addr>"),
    (
        re.compile(
            r"(?i)(?:[a-z]:)?[\\/]*\bunion2_[0-9a-f]{16,}_[0-9a-f]{16,}[\\/]+worktree\b"
            r"|\bworktrees[\\/][^\\/\s'\"()\[\]<>,;]+[\\/]+worktree\b"
        ),
        "<worktree>",
    ),
    (re.compile(r"\b[0-9a-fA-F]{16,}\b"), "<hex>"),
    (re.compile(r"\b\d+:\d{2}:\d{2}(?:\.\d+)?\b"), "<dur>"),
    (re.compile(r"(?i)\b\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds)\b"), "<dur>"),
    (re.compile(r"[ \t]+"), " "),
)


class Manager(Protocol):
    repo: Path

    # The reject goes to ``core.reject_review`` pinned (see _reject_pinned);
    # the manager supplies the repository binding, the relaunch and, when it
    # has one, ``cancel_disposed_reviewer_processes``.
    def launch(self, **kwargs: Any) -> dict[str, Any]: ...

    # Read only by the accept entry (NF-2026-03309): the request's launch identity.
    def _request_events(self, request_id: str) -> list[dict[str, Any]]: ...


def _complete_lines(tail: str) -> str:
    """Drop the leading line of a tail that may have been cut by bytes.

    A tail is the last N bytes of a log, so volatile tokens of different length
    later in the log ("in 1.23s" vs "in 12.34s") move the cut point and the
    leading partial line differs between two runs of the same failure. Every
    cut in the pipeline keeps at least ``_TAIL_MIN_BYTES`` (the packet halves a
    tail no further), so a shorter tail is complete and kept whole; a longer
    one is hashed from its first complete line on.
    """
    if len(tail.encode("utf-8")) < validation_failed_packet._TAIL_MIN_BYTES or "\n" not in tail:
        return tail
    return tail.split("\n", 1)[1]


_SIGNATURE_LINES = 12


def normalize_tail(tail: str) -> str:
    text = _complete_lines(str(tail or ""))
    for pattern, replacement in _VOLATILE_PATTERNS:
        text = pattern.sub(replacement, text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    # A byte cut can land on either side of a newline, so two runs of the same
    # failure may start one complete line apart: hash a fixed suffix of lines.
    return "\n".join(lines[-_SIGNATURE_LINES:])


def failure_signature(packet: Mapping[str, Any]) -> str:
    """sha256 over each failing declared command and its normalized tail hash."""
    parts = sorted(
        (
            str(entry.get("command") or ""),
            hashlib.sha256(normalize_tail(str(entry.get("tail") or "")).encode("utf-8")).hexdigest(),
        )
        for entry in packet.get("failing") or []
        if isinstance(entry, Mapping)
    )
    payload = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def auto_return_signatures(reject_events: list[Mapping[str, Any]]) -> list[str]:
    """Signatures of earlier auto-returns, oldest first, read off the durable rows."""
    found: list[str] = []
    for event in reject_events:
        if not isinstance(event, Mapping):
            continue
        match = _HEADER_RE.match(str(event.get("reason") or "").strip())
        if match:
            found.append(match.group(1))
    return found


def _manager_feedback(reject_events: list[Mapping[str, Any]]) -> str:
    """The latest manager-authored reject reason: the newest row this module did not write."""
    for event in reversed(reject_events):
        if not isinstance(event, Mapping):
            continue
        reason = str(event.get("reason") or "").strip()
        if reason and not _HEADER_RE.match(reason) and not _LOAD_FLAKE_HEADER_RE.match(reason):
            return reason
    return ""


_FEEDBACK_LABEL = "manager feedback from the last reject (still applies):"
_FEEDBACK_MIN_BYTES = 64


def reason_with_feedback(
    packet: Mapping[str, Any], signature: str, auto_return: int, manager_feedback: str = "",
    extra: str = "", gate_blockers: list[Mapping[str, Any]] | None = None,
) -> tuple[str, bool]:
    """The rework instruction and whether the manager feedback section made it in.

    The failing-command entries are built first and keep their full budget; the
    manager feedback (head kept: reasons lead with the instruction) only gets the
    bytes still free under REASON_MAX_BYTES, and is omitted below a useful size.
    ``extra`` (NF-2026-02682) is one paragraph placed right after the standard
    instruction, so the head-kept cut never drops it. ``gate_blockers``
    (NF-2026-02940, from :func:`quality_gate_blockers`) lists each blocking
    quality-gate check id and message after the failing commands.
    """
    failing = [entry for entry in packet.get("failing") or [] if isinstance(entry, Mapping)]
    # NF-2026-02985: a packet entry of kind quality_gate is a failed gate check, not a command.
    gate_kind = validation_failed_packet.QUALITY_GATE_KIND
    gate_entries = [entry for entry in failing if entry.get("kind") == gate_kind]
    listed_checks = {str(entry.get("check_id") or "") for entry in gate_entries}
    blockers = [
        entry
        for entry in gate_blockers or []
        if isinstance(entry, Mapping) and str(entry.get("check_id") or "") not in listed_checks
    ]
    only_gate = bool(failing) and len(gate_entries) == len(failing)
    instruction = (
        "The card's declared validation failed on this candidate."
        if (failing and not only_gate) or not (failing or blockers)
        else "The card's declared validation passed, but the quality gate blocked this candidate."
    )
    intro = [
        _HEADER.format(signature=signature, count=auto_return),
        f"reason_code={REASON_CODE} actor={ACTOR}",
        f"{instruction} It was returned "
        "automatically for rework on the same adapter and model; no manager decision "
        "was made. Fix the cause below; do not weaken or change the declared validation.",
    ]
    if str(extra or "").strip():
        intro.append(str(extra).strip())
    lines: list[str] = []
    tail_budget = max(256, _TAIL_MAX_BYTES // max(1, len(failing)))
    for entry in failing:
        if entry.get("kind") == gate_kind:
            lines.append(f"- quality gate check {entry.get('check_id')} failed")
            if entry.get("command"):
                lines.append(f"  command: {entry.get('command')}")
        else:
            nodeids = ", ".join(str(n) for n in entry.get("failing_nodeids") or [])
            lines.append(f"- failing command: {entry.get('command')}")
            lines.append(f"  exit_code: {entry.get('exit_code')} timed_out: {bool(entry.get('timed_out'))}")
            if nodeids:
                lines.append(f"  failing tests: {nodeids}")
            # NF-2026-02084: every failing case header, not only those in the tail's last lines.
            headers, omitted = validation_failure_markers.failing_case_headers(str(entry.get("tail") or ""))
            if headers:
                lines.append("  failing cases:")
                lines.extend(f"    {header}" for header in headers)
                if omitted:
                    lines.append(f"    ... {omitted} more failing case header(s) omitted")
        # NF-2026-03071: a leading failure excerpt (the cause) survives the cut.
        tail = validation_failed_packet.cut_tail(str(entry.get("tail") or ""), tail_budget)
        if tail:
            lines.append("  failure tail:")
            lines.append(tail)
    for entry in blockers:
        lines.append(f"- quality gate blocker: {entry.get('check_id')}")
        message = str(entry.get("message") or "")
        if message:
            lines.append(f"  message: {message}")
    log_ref = packet.get("log_ref")
    if isinstance(log_ref, Mapping) and log_ref.get("path"):
        lines.append(f"full log: {log_ref.get('path')}")
    return _join_reason(intro, lines, manager_feedback)


def _join_reason(intro: list[str], lines: list[str], manager_feedback: str) -> tuple[str, bool]:
    """``intro`` and ``lines`` cut to REASON_MAX_BYTES, the manager feedback in the bytes left; (reason, carried)."""
    feedback = str(manager_feedback or "").strip()
    carried = False
    if feedback:
        used = len("\n".join(intro + lines).encode("utf-8"))
        budget = min(
            _MANAGER_FEEDBACK_MAX_BYTES, REASON_MAX_BYTES - used - len(_FEEDBACK_LABEL.encode("utf-8")) - 2
        )
        if budget >= _FEEDBACK_MIN_BYTES:
            intro = intro + [_FEEDBACK_LABEL, validation_failed_packet._first_bytes(feedback, budget)]
            carried = True
    reason = validation_failed_packet._first_bytes("\n".join(intro + lines), REASON_MAX_BYTES)
    return reason, carried


def build_reason(
    packet: Mapping[str, Any], signature: str, auto_return: int, manager_feedback: str = ""
) -> str:
    """The rework instruction: manager feedback, failing command, exit code and failure tail."""
    return reason_with_feedback(packet, signature, auto_return, manager_feedback)[0]


_RETURNED_FOR_RE = re.compile(r"(?m)^- ((?:failing command: |quality gate (?:check |blocker: )).+)$")


def returned_for(card: Mapping[str, Any]) -> list[str]:
    """NF-2026-03299: what a waiting or running card was returned for, one bounded line each.

    Read back from the lines :func:`reason_with_feedback` wrote into the stored
    rework instruction. Empty for any other card and for a manager's own reject text.
    """
    feedback = card.get("review_feedback")
    instruction = feedback.get("instruction") if isinstance(feedback, Mapping) else None
    if not isinstance(instruction, str) or task_store.canonical_status(card) not in ("pending", "processing"):
        return []
    return [line[:200] for line in _RETURNED_FOR_RE.findall(instruction)[:5]]


# NF-2026-02306: a size-ratchet / line-cap failure needs scope the card lacks; hold for the manager.
_SCOPE_CHANGE_MARKERS: tuple[re.Pattern[str], ...] = (
    re.compile(r"module_size_ratchet|size ratchet|ratchet_exceeded", re.IGNORECASE),
    re.compile(r"line[ _]cap(?=[\s\S]*exceed)|exceed(?=[\s\S]*line[ _]cap)", re.IGNORECASE),
)


# NF-2026-02940: a quality-gate-only failure (every declared row green, gate
# blockers present) is auto-returnable with the blockers in the reason.
GATE_BLOCKER_COMMAND_PREFIX = validation_base_triage.GATE_COMMAND_PREFIX
_GATE_BLOCKERS_MAX = 20
_GATE_MESSAGE_MAX_BYTES = 400
_GATE_VIOLATIONS_MAX_BYTES = 1200


def _gate_check_message(row: Mapping[str, Any]) -> str:
    """What the check found: its violation lines first (NF-2026-03259).

    The summary is the head of the output; an invariants report opens with the
    passing invariants, so its head told a returned worker nothing and gave two
    different violations one signature.
    """
    lines = row.get("violation_lines")
    if isinstance(lines, list) and lines:
        return validation_failed_packet._first_bytes(
            "\n".join(str(line) for line in lines), _GATE_VIOLATIONS_MAX_BYTES
        )
    text = str(row.get("summary") or row.get("error") or "").strip()
    return validation_failed_packet._first_bytes(text, _GATE_MESSAGE_MAX_BYTES)


def _gate_check_rows(evidence: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """``quality_gate.checks`` rows by check id, the first row per id."""
    gate = evidence.get("quality_gate")
    rows = gate.get("checks") if isinstance(gate, Mapping) else None
    by_id: dict[str, Mapping[str, Any]] = {}
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, Mapping) and str(row.get("check_id") or "") not in by_id:
            by_id[str(row.get("check_id") or "")] = row
    return by_id


def _gate_blocking_ids(evidence: Mapping[str, Any]) -> list[str]:
    """The distinct ``quality_gate.blocking_checks`` ids, or ``[]`` (absent, passed, malformed)."""
    gate = evidence.get("quality_gate")
    if not isinstance(gate, Mapping) or gate.get("passed") is True:
        return []
    raw = gate.get("blocking_checks")
    if not isinstance(raw, list):
        return []
    return list(dict.fromkeys(str(item).strip() for item in raw if isinstance(item, str) and item.strip()))


def _gate_row_not_available(row: Mapping[str, Any]) -> bool:
    # Lazy: the owner of the gate status vocabulary; no import cycle at module load.
    from .quality_evidence import STATUS_NOT_AVAILABLE

    return str(row.get("status") or "").strip() == STATUS_NOT_AVAILABLE


def quality_gate_not_available_checks(evidence: Mapping[str, Any]) -> list[str]:
    """NF-2026-03011: blocking check ids whose own row says ``not_available``, bounded.

    Such a check never ran (the validation sandbox could not launch it:
    ``sandbox_environment_blocked:*`` / ``sandbox_unavailable:*``), so it is no
    verdict on the candidate. The gate still blocks accept; this only keeps the
    row out of :func:`quality_gate_blockers`, so it never auto-returns a card.
    """
    by_id = _gate_check_rows(evidence)
    bound = validation_failed_packet._COMMAND_MAX_BYTES
    return [
        validation_failed_packet._first_bytes(check_id, bound)
        for check_id in _gate_blocking_ids(evidence)
        if check_id in by_id and _gate_row_not_available(by_id[check_id])
    ][:_GATE_BLOCKERS_MAX]


def quality_gate_blockers(evidence: Mapping[str, Any]) -> list[dict[str, str]]:
    """``[{check_id, message}]`` for each ``quality_gate.blocking_checks`` id, bounded.

    ``[]`` -- never an auto-return -- when the gate is absent, says it passed, or
    its ``blocking_checks`` is missing, malformed or empty. The message is the
    matching ``checks`` row's violation lines (else its summary, else its error),
    or empty when no row names the id. NF-2026-03011: an id whose row is
    ``not_available`` is left out (see :func:`quality_gate_not_available_checks`);
    an id with no row at all is still a blocker (unknown is never a pass).
    """
    by_id = _gate_check_rows(evidence)
    ids = [
        check_id
        for check_id in _gate_blocking_ids(evidence)
        if not (check_id in by_id and _gate_row_not_available(by_id[check_id]))
    ]
    bound = validation_failed_packet._COMMAND_MAX_BYTES
    return [
        {
            "check_id": validation_failed_packet._first_bytes(check_id, bound),
            "message": _gate_check_message(by_id[check_id]) if check_id in by_id else "",
        }
        for check_id in ids[:_GATE_BLOCKERS_MAX]
    ]


def gate_signature(blockers: list[Mapping[str, Any]]) -> str:
    """:func:`failure_signature` over the blockers, each as ``quality_gate:<id>`` with its message."""
    return failure_signature({
        "failing": [
            {
                "command": GATE_BLOCKER_COMMAND_PREFIX + str(entry.get("check_id") or ""),
                "tail": entry.get("message"),
            }
            for entry in blockers
        ]
    })


def _manager_record(cause: str, prior: int | None, signature: str = "") -> dict[str, Any]:
    # ``prior`` is None when the reject history could not be read: unknown is
    # recorded as unknown, never as zero auto-returns.
    return {
        "schema_id": SCHEMA_ID,
        "decision": DECISION_MANAGER,
        "cause": cause,
        "prior_auto_returns": prior,
        "signature": signature or None,
    }


# NF-2026-01157: a failing test the card may not edit makes the rework unwinnable
# (only weakening the production change could turn it green): hold for the
# manager with the paths as a proposed allowed_writes amendment.
OUT_OF_SCOPE_CAUSE = "auto_rework_refused:failing_tests_outside_allowed_writes"


def _scope_path(path: Any) -> str:
    text = str(path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _failing_test_files(packet: Mapping[str, Any], evidence: Mapping[str, Any], error: str) -> set[str]:
    """Repository-relative ``.py`` files named by the failing node ids.

    Sources: each failing row's ``failing_nodeids`` (finalization neighbour rows
    included), the recorded red finalization neighbour run and the
    ``finalization_neighbour_tests_failed:`` refusal detail in ``error``. A node
    id whose file cannot be read off (absolute, escaping, not a ``.py``) is
    skipped: an undeterminable file never refuses, it keeps today's path.
    """
    from .accept_neighbour_tests import (
        FINALIZATION_FAILURE_PREFIX,
        NEIGHBOUR_FAILURE_PREFIX,
        red_neighbour_view,
    )

    nodeids: list[Any] = [
        nodeid
        for entry in packet.get("failing") or []
        if isinstance(entry, Mapping)
        for nodeid in entry.get("failing_nodeids") or []
    ]
    gate = evidence.get("quality_gate")
    snapshot = gate.get("full_validation_snapshot") if isinstance(gate, Mapping) else None
    recorded = [snapshot.get("neighbour_tests") if isinstance(snapshot, Mapping) else None]
    _, found, detail = str(error or "").partition(FINALIZATION_FAILURE_PREFIX)
    if found:
        recorded.append({"passed": False, "error": NEIGHBOUR_FAILURE_PREFIX + detail})
    for record in recorded:
        view = red_neighbour_view(record)
        if view:
            nodeids.extend(view["failed"])
    files: set[str] = set()
    for nodeid in nodeids:
        path = _scope_path(str(nodeid).split("::", 1)[0])
        if path.endswith(".py") and not path.startswith(("/", "../")) and ":" not in path:
            files.add(path)
    return files


def failing_tests_outside_allowed_writes(
    packet: Mapping[str, Any], evidence: Mapping[str, Any], error: str, allowed_writes: Any
) -> list[str]:
    """Sorted failing test files outside ``allowed_writes``; ``[]`` when none or unknown.

    An absent or empty scope is unknown, not "nothing allowed": it never refuses.
    """
    scope = _scope_entries(allowed_writes)
    if not scope:
        return []
    return sorted(path for path in _failing_test_files(packet, evidence, error) if not _in_scope(path, scope))


def _scope_entries(allowed_writes: Any) -> set[str]:
    """Normalised ``allowed_writes`` entries; empty when absent or not a list."""
    if not isinstance(allowed_writes, list):
        return set()
    return {_scope_path(entry).rstrip("/") for entry in allowed_writes if _scope_path(entry)}


def _in_scope(path: str, scope: set[str]) -> bool:
    return any(path == entry or path.startswith(entry + "/") or fnmatch.fnmatchcase(path, entry) for entry in scope)


_LINE_SUFFIX = re.compile(r":\d+(?::\d+)?:?$|:$")
_FILE_EXTENSION = re.compile(r"\.[A-Za-z0-9]+$")


def _tail_named_paths(tail: str) -> set[str]:
    """Path-like tokens (``path``, ``path::node``, ``path:line``) a failure tail names."""
    named: set[str] = set()
    for token in re.split(r"""[\s'"()<>,\[\]]+""", tail):
        text = _LINE_SUFFIX.sub("", token.split("::", 1)[0]).rstrip(".,;")
        path = _scope_path(text)
        if "/" in path and _FILE_EXTENSION.search(path):
            named.add(path)
    return named


def _failure_verdict_lines(tail: str) -> str:
    """The tail without the test source pytest echoes above its ``E   `` lines.

    NF-2026-03201: the echoed source (lines starting with ``>`` or four spaces)
    names files the test reads, not the files the failure blames. A tail with
    no ``E   `` line is read whole.
    """
    lines = tail.splitlines()
    if not any(line.startswith("E   ") for line in lines):
        return tail
    return "\n".join(line for line in lines if not line.startswith((">", "    ")))


def inventory_offender_files(
    packet: Mapping[str, Any], evidence: Mapping[str, Any], out_of_scope: list[str], allowed_writes: Any
) -> set[str]:
    """Out-of-scope failing test files whose failure names only the candidate's own changed files.

    An inventory/ratchet test fails on offenders inside the candidate's new or
    changed files, so the candidate can repair it. A file qualifies only when
    the tails of its failing rows name at least one repo path and every named
    path (the test file itself excluded) is a key of ``changed_path_hashes``
    inside ``allowed_writes``. No row, no named path, or any other named path
    keeps the refusal.
    """
    changed = evidence.get("changed_path_hashes")
    scope = _scope_entries(allowed_writes)
    if not out_of_scope or not scope or not isinstance(changed, Mapping):
        return set()
    own = {_scope_path(path) for path in changed}
    qualified: set[str] = set()
    for path in out_of_scope:
        tails = [
            str(entry.get("tail") or "")
            for entry in packet.get("failing") or []
            if isinstance(entry, Mapping)
            and any(_scope_path(str(nodeid).split("::", 1)[0]) == path for nodeid in entry.get("failing_nodeids") or [])
        ]
        named = set().union(*(_tail_named_paths(_failure_verdict_lines(tail)) for tail in tails)) - {path}
        if named and all(item in own and _in_scope(item, scope) for item in named):
            qualified.add(path)
    return qualified


BASE_COMPARISON_VERDICTS = (
    "base_green",
    "base_unavailable",
    "base_not_a_test_verdict",
    "rerun_not_a_parseable_test_verdict",
)
BASE_COMPARISON_DETAIL_CHARS = 300


def _base_comparison(
    evidence: Mapping[str, Any], error: str, out_of_scope: list[str]
) -> list[dict[str, Any]]:
    """What the base check said about each out-of-scope source (NF-2026-01199).

    Read-only: it reports the ``base_red_refused`` verdict that a finalization
    neighbour refusal already carries and never reruns the base. A missing or
    unparseable detail is ``unknown``; this never raises and never changes the
    refuse/continue decision.
    """
    from .accept_neighbour_tests import (
        FINALIZATION_FAILURE_PREFIX,
        NEIGHBOUR_FAILURE_PREFIX,
        _refusal_detail,
    )

    details: list[dict[str, Any]] = []
    text = str(error or "")
    _, found, tail = text.partition(FINALIZATION_FAILURE_PREFIX)
    if found:
        details.append(_refusal_detail(NEIGHBOUR_FAILURE_PREFIX + tail))
    gate = evidence.get("quality_gate")
    snapshot = gate.get("full_validation_snapshot") if isinstance(gate, Mapping) else None
    record = snapshot.get("neighbour_tests") if isinstance(snapshot, Mapping) else None
    record_error = record.get("error") if isinstance(record, Mapping) else None
    if isinstance(record_error, str) and record_error.startswith(NEIGHBOUR_FAILURE_PREFIX):
        details.append(_refusal_detail(record_error))

    # Packet failing rows do not say which row was a neighbour, so the
    # neighbour-sourced files are the packet-independent set; any other
    # out-of-scope file came from a declared validation row.
    neighbour_files = _failing_test_files({}, evidence, error)
    comparison: list[dict[str, Any]] = []
    if details and any(path in neighbour_files for path in out_of_scope):
        refused = next(
            (
                detail["base_red_refused"]
                for detail in details
                if isinstance(detail.get("base_red_refused"), str) and detail["base_red_refused"]
            ),
            "",
        )
        head = refused.partition(":")[0]
        comparison.append({
            "source": "finalization_neighbour",
            "verdict": head if head in BASE_COMPARISON_VERDICTS else "unknown",
            "detail": refused[:BASE_COMPARISON_DETAIL_CHARS],
        })
    if any(path not in neighbour_files for path in out_of_scope):
        comparison.append({"source": "declared_validation", "verdict": "not_compared"})
    return comparison


# NF-2026-02682: a base-green neighbour test outside allowed_writes is amended
# into the card automatically (once) instead of waking the manager. Repository
# wide guard/baseline tests never are: they hold a ratchet, not a contract.
AUTO_SCOPE_MAX_PATHS = 3
AUTO_SCOPE_DENY = frozenset({
    "tests/test_module_size_ratchet.py",
    "tests/test_os_dependency_boundary.py",
    "tests/test_declared_invariants.py",
    "tests/test_no_host_paths_in_tracked_files_nf01061.py",
    "tests/test_process_launcher_extraction_seams_nf01729.py",
})
AUTO_SCOPE_DENY_NAME_PARTS = ("ratchet", "boundary", "invariant", "baseline")
# The conditions in evaluation order; ``auto_scope_refused`` names the first that failed.
AUTO_SCOPE_NOT_TESTS_ONLY = "not_tests_only"
AUTO_SCOPE_NOT_BASE_GREEN = "not_base_green"
AUTO_SCOPE_GUARD_TEST = "guard_test"
AUTO_SCOPE_TOO_MANY_PATHS = "too_many_paths"
AUTO_SCOPE_ALREADY_AMENDED = "already_auto_amended"
AUTO_SCOPE_CONDITIONS = (
    AUTO_SCOPE_NOT_TESTS_ONLY,
    AUTO_SCOPE_NOT_BASE_GREEN,
    AUTO_SCOPE_GUARD_TEST,
    AUTO_SCOPE_TOO_MANY_PATHS,
    AUTO_SCOPE_ALREADY_AMENDED,
)
AUTO_SCOPE_AMEND_FAILED = "auto_scope_amend_failed"
_AMENDMENT_HISTORY_KEY = "allowed_writes_amendments"


def auto_amended_paths(card: Mapping[str, Any] | None) -> list[str]:
    """Paths this module amended into the card's allowed_writes, oldest first.

    Read off the ``allowed_writes_amendments`` history task_store appends for
    every applied amendment (``paths`` + ``actor``); the one reader both the
    once-only check and ``auto_accept_lane`` use.
    """
    history = card.get(_AMENDMENT_HISTORY_KEY) if isinstance(card, Mapping) else None
    found: list[str] = []
    for entry in history if isinstance(history, list) else []:
        if not isinstance(entry, Mapping) or entry.get("actor") != ACTOR:
            continue
        for path in entry.get("paths") or []:
            scoped = _scope_path(path)
            if scoped and scoped not in found:
                found.append(scoped)
    return found


def _auto_amended_before(card: Mapping[str, Any]) -> bool:
    """True when an earlier allowed_writes amendment on this card was this module's."""
    if auto_amended_paths(card):
        return True
    history = card.get("history")
    return any(
        isinstance(entry, Mapping)
        and entry.get("actor") == ACTOR
        and "allowed_writes" in (entry.get("fields") or [])
        for entry in (history if isinstance(history, list) else [])
    )


def _guard_test(path: str) -> bool:
    # Case-folded: on a case-insensitive host a case variant names the same guard file.
    lowered = path.lower()
    name = lowered.rsplit("/", 1)[-1]
    return lowered in AUTO_SCOPE_DENY or any(part in name for part in AUTO_SCOPE_DENY_NAME_PARTS)


def _canonical_test_path(path: Any) -> bool:
    """True only for a canonical, repository-relative ``tests/...`` path.

    ``out_of_scope`` is parsed from pytest output the candidate can print to, so
    ``tests/../src/x.py`` or ``tests//guard.py`` must never pass as a test path:
    every later check (deny list, amendment, lane comparison) sees canonical
    paths only.
    """
    if not isinstance(path, str) or not path:
        return False
    if path.startswith("/") or ":" in path or "\\" in path:
        return False
    if path != posixpath.normpath(path) or not path.startswith("tests/"):
        return False
    return not any(segment in ("", ".", "..") for segment in path.split("/"))


def auto_scope_refusal(
    card: Mapping[str, Any], out_of_scope: list[str], comparison: list[Mapping[str, Any]]
) -> str:
    """The first auto-scope condition that fails, ``""`` when the amendment is allowed."""
    if not out_of_scope or not all(_canonical_test_path(path) for path in out_of_scope):
        return AUTO_SCOPE_NOT_TESTS_ONLY
    sources = [entry for entry in comparison if isinstance(entry, Mapping)]
    if not any(
        entry.get("source") == "finalization_neighbour" and entry.get("verdict") == "base_green"
        for entry in sources
    ) or any(entry.get("source") == "declared_validation" for entry in sources):
        return AUTO_SCOPE_NOT_BASE_GREEN
    if any(_guard_test(path) for path in out_of_scope):
        return AUTO_SCOPE_GUARD_TEST
    if len(out_of_scope) > AUTO_SCOPE_MAX_PATHS:
        return AUTO_SCOPE_TOO_MANY_PATHS
    if _auto_amended_before(card):
        return AUTO_SCOPE_ALREADY_AMENDED
    return ""


def auto_scope_paragraph(paths: list[str]) -> str:
    # Written by _reject_pinned BEFORE _auto_amend runs, so it must not claim the
    # amendment already happened: a failed amend leaves this reason on the card.
    return (
        f"auto_scope: the failing test file(s) {', '.join(paths)} lie outside this card's "
        "allowed_writes; this auto-return amends them in (see allowed_writes_auto_amended "
        "on its receipt; if the amendment fails the manager is woken instead of a "
        "relaunch). These tests were green on the "
        "base commit and this candidate made them red: fix the regression in the production "
        "code. Edit an assertion in them only if the card objective deliberately changes "
        "that contract; a candidate that edits them goes to manager review."
    )


# NF-2026-02835: why a card is or is not relaunched, one closed vocabulary.
RELAUNCH_REQUESTED = "relaunch_requested"
RELAUNCH_NOT_REQUESTED = "relaunch_not_requested"
NO_CURRENT_PLAN = "no_current_plan"
ENVIRONMENTAL_HOLD = "environmental"
CARD_UNREADABLE_HOLD = "card_unreadable"
NO_FAILING_COMMAND_HOLD = "no_failing_declared_command"
SCOPE_CHANGE_HOLD = "scope_change_needed"
NO_PROGRESS_HOLD = "no_progress"
REPEAT_SIGNATURE_HOLD = "repeat_signature"
AUTO_RETURN_CAP_HOLD = "auto_return_cap"
REWORK_DEPTH_CAP_HOLD = "rework_depth_cap"
LAUNCH_IDENTITY_HOLD = "launch_identity_missing"
# NF-2026-02986: the gate failed again in the same untouched test file after its
# one validation-only replay: the manager decides, the worker is not relaunched.
GATE_FLAKE_REPLAY_RED_HOLD = "base_red_or_flake_replay_red"
# NF-2026-03160: every unproven gate file is red alone on the candidate AND red on the card's
# base commit: not the worker's fault, the manager decides (no relaunch, no reject).
GATE_RED_ON_BASE_HOLD = "gate_red_on_base"
# More distinct failing files than this in one gate blocker set are not judged: the auto-return stands.
GATE_FLAKE_MAX_FILES = 5
# NF-2026-03011: the only blocking gate checks are not_available (the validation
# sandbox could not launch them): nothing for a worker to fix, the manager decides.
GATE_CHECK_NOT_AVAILABLE_HOLD = "quality_gate_check_not_available"
# The causes a manager hold records.
_PLAN_HOLDS = (
    ENVIRONMENTAL_HOLD,
    CARD_UNREADABLE_HOLD,
    NO_FAILING_COMMAND_HOLD,
    SCOPE_CHANGE_HOLD,
    OUT_OF_SCOPE_CAUSE,
    NO_PROGRESS_HOLD,
    REPEAT_SIGNATURE_HOLD,
    AUTO_RETURN_CAP_HOLD,
    REWORK_DEPTH_CAP_HOLD,
    LAUNCH_IDENTITY_HOLD,
    GATE_FLAKE_REPLAY_RED_HOLD,
    GATE_RED_ON_BASE_HOLD,
    GATE_CHECK_NOT_AVAILABLE_HOLD,
)
RELAUNCH_REASONS = (RELAUNCH_REQUESTED, RELAUNCH_NOT_REQUESTED, NO_CURRENT_PLAN, *_PLAN_HOLDS)


def relaunch_decision(
    *,
    requested: bool = True,
    current_plan: bool = True,
    hold: str = "",
    no_progress: bool = False,
    repeat_signature: bool = False,
    prior_auto_returns: int = 0,
    counted_rejects: int = 0,
    launch_identity: bool = True,
) -> dict[str, Any]:
    """``{relaunch, reason}`` from facts alone; ``reason`` is in ``RELAUNCH_REASONS``.

    ``hold`` is the cause an earlier step recorded; one outside the vocabulary
    (``plan_failed:...``) is no current plan. The first condition that applies wins.
    """
    conditions = (
        (not requested, RELAUNCH_NOT_REQUESTED),
        (hold in _PLAN_HOLDS, hold),
        (bool(hold) or not current_plan, NO_CURRENT_PLAN),
        (no_progress, NO_PROGRESS_HOLD),
        (repeat_signature, REPEAT_SIGNATURE_HOLD),
        (prior_auto_returns >= MAX_AUTO_RETURNS, AUTO_RETURN_CAP_HOLD),
        (counted_rejects + 1 >= launch_replay_guard.REJECT_DEPTH_CAP, REWORK_DEPTH_CAP_HOLD),
        (not launch_identity, LAUNCH_IDENTITY_HOLD),
    )
    reason = next((name for applies, name in conditions if applies), RELAUNCH_REQUESTED)
    return {"relaunch": reason == RELAUNCH_REQUESTED, "reason": reason}


def _held(hold: str, prior: int, signature: str = "") -> dict[str, Any]:
    """The manager record for a ``hold`` that is known before the rest is computed."""
    return _manager_record(relaunch_decision(hold=hold)["reason"], prior, signature)


def _decide(
    repo: Path, metadata: Mapping[str, Any], terminal_state: str, error: str,
    evidence: Mapping[str, Any], reject_events: list[dict[str, Any]],
) -> dict[str, Any]:
    task_id = str(metadata.get("task_id") or "")
    prior_signatures = auto_return_signatures(reject_events)
    prior = len(prior_signatures)
    if evidence.get("validation_environment_disposition") or is_operational_validation_failure(
        terminal_state, error
    ):
        return _held(ENVIRONMENTAL_HOLD, prior)
    card = task_store.get_task(repo, task_id)
    if not isinstance(card, dict):
        return _held(CARD_UNREADABLE_HOLD, prior)
    packet = validation_failed_packet.packet_from_evidence(
        task_id=task_id,
        request_id=str(evidence.get("request_id") or ""),
        evidence=evidence,
        roles=card.get("validation_roles"),
        repo_root=repo,
    )
    failing = [entry for entry in packet["failing"] if entry.get("command")]
    # NF-2026-02940: no failing command (row or host step) but gate blockers:
    # a quality-gate-only failure, returned with the blockers in the reason.
    blockers = [] if failing else quality_gate_blockers(evidence)
    if not failing and not blockers:
        # NF-2026-03011: a blocking gate check that never ran (sandbox launch
        # refused) is no candidate defect: hold, never auto-return or relaunch.
        not_available = quality_gate_not_available_checks(evidence)
        if not_available:
            return {
                **_held(GATE_CHECK_NOT_AVAILABLE_HOLD, prior),
                "quality_gate_not_available": not_available,
            }
        return _held(NO_FAILING_COMMAND_HOLD, prior)
    signature = failure_signature(packet) if failing else gate_signature(blockers)
    scanned = [str(entry.get("tail") or "") for entry in failing] + [
        f"{entry['check_id']}\n{entry['message']}" for entry in blockers
    ]
    if any(marker.search(text) for text in scanned for marker in _SCOPE_CHANGE_MARKERS):
        return _held(SCOPE_CHANGE_HOLD, prior, signature)
    out_of_scope = failing_tests_outside_allowed_writes(packet, evidence, error, card.get("allowed_writes"))
    # NF-2026-02948: an inventory test whose failure names only the candidate's own files is in scope.
    own_offenders = inventory_offender_files(packet, evidence, out_of_scope, card.get("allowed_writes"))
    out_of_scope = [path for path in out_of_scope if path not in own_offenders]
    auto_scope: dict[str, Any] = {}
    if out_of_scope:
        comparison = _base_comparison(evidence, error, out_of_scope)
        refused = auto_scope_refusal(card, out_of_scope, comparison)
        if refused:
            return {
                **_held(OUT_OF_SCOPE_CAUSE, prior, signature),
                "proposed_allowed_writes_amendment": out_of_scope,
                "base_comparison": comparison,
                "auto_scope_refused": refused,
            }
        # NF-2026-02682: base-green neighbour tests only; the remaining holds
        # below still win, the amendment rides on the auto-return record.
        auto_scope = {"auto_amend_allowed_writes": out_of_scope, "base_comparison": comparison}
    adapter_id = str(metadata.get("adapter_id") or "").strip()
    model = str(metadata.get("model") or "").strip()
    decision = _relaunch_verdict(card, evidence, reject_events, signature, adapter_id, model)
    if not decision["relaunch"]:
        return _manager_record(decision["reason"], prior, signature)
    reason, carried = reason_with_feedback(
        packet, signature, prior + 1, manager_feedback=_manager_feedback(reject_events),
        extra=auto_scope_paragraph(out_of_scope) if auto_scope else "",
        # NF-2026-03201: name every red gate, also beside a failing command; the
        # record's quality_gate_blockers and the signature keep using ``blockers``.
        gate_blockers=quality_gate_blockers(evidence),
    )
    # NF-2026-02986: a gate-only failure whose packet lists the gate checks
    # (NF-2026-02985) records them too, so _with_gate_flake can judge it.
    gate_ids = [entry["check_id"] for entry in blockers] or (
        [entry["check_id"] for entry in quality_gate_blockers(evidence)]
        if all(entry.get("kind") == validation_failed_packet.QUALITY_GATE_KIND for entry in failing)
        else []
    )
    gate = {"quality_gate_blockers": gate_ids} if gate_ids else {}
    return {
        "schema_id": SCHEMA_ID,
        "decision": DECISION_AUTO_RETURN,
        "cause": REASON_CODE,
        "prior_auto_returns": prior,
        "signature": signature,
        "adapter_id": adapter_id,
        "model": model,
        "manager_feedback_carried": carried,
        "reason": reason,
        **auto_scope,
        **gate,
    }


def _relaunch_verdict(
    card: Mapping[str, Any], evidence: Mapping[str, Any], reject_events: list[dict[str, Any]],
    signature: str, adapter_id: str, model: str,
) -> dict[str, Any]:
    """``relaunch_decision`` of one candidate's facts: the one rule every return entry shares."""
    prior_signatures = auto_return_signatures(reject_events)
    predecessor = card.get("rework_predecessor")
    predecessor_hashes = predecessor.get("changed_path_hashes") if isinstance(predecessor, dict) else None
    current_hashes = evidence.get("changed_path_hashes")
    counted = launch_replay_guard.counted_candidate_code_rejects(
        reject_events, launch_replay_guard.task_contract_identity(card)
    )
    return relaunch_decision(
        no_progress=(
            isinstance(predecessor_hashes, dict)
            and bool(predecessor_hashes)
            and isinstance(current_hashes, dict)
            and current_hashes == predecessor_hashes
        ),
        repeat_signature=signature in prior_signatures,
        prior_auto_returns=len(prior_signatures),
        counted_rejects=len(counted),
        launch_identity=bool(adapter_id),  # NF-2026-03386: an empty model is the adapter default
    )


def conflict_signature(entries: list[Mapping[str, Any]]) -> str:
    """sha256 over the sorted conflicting paths, each with the canonical sha256 observed on it.

    The same conflict against unchanged canonical is a repeat; canonical that moved
    again is a new signature.
    """
    pairs = sorted({(str(entry["path"]), str(entry["observed_sha256"])) for entry in entries})
    payload = json.dumps(pairs, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def conflict_reason(
    signature: str, auto_return: int, paths: list[str], manager_feedback: str = ""
) -> tuple[str, bool]:
    """The rework instruction of a merge conflict and whether the manager feedback made it in."""
    shown = paths[: promotion_conflict_detail.MAX_CONFLICT_ENTRIES]
    intro = [
        _HEADER.format(signature=signature, count=auto_return),
        f"reason_code={REASON_CODE} actor={ACTOR}",
        "This candidate was refused at promotion: canonical changed the same lines of the file(s) "
        "below, so the two sides do not merge. It was returned automatically for rework on the "
        "same adapter and model; no manager decision was made. The conflict notice in your worker "
        "prompt holds the current canonical bytes and the predecessor diff per file: re-apply your "
        "change on top of those canonical bytes and keep canonical's own changes.",
    ]
    lines = ["conflicting files:", *(f"- {path}" for path in shown)]
    if len(paths) > len(shown):
        lines.append(f"... {len(paths) - len(shown)} more")
    return _join_reason(intro, lines, manager_feedback)


def conflict_decision(
    repo: Path, task_id: str, error: str, evidence: Mapping[str, Any],
    reject_events: list[dict[str, Any]], *, adapter_id: str, model: str,
) -> dict[str, Any]:
    """NF-2026-03309: the return decision of a refused promotion, for both entries.

    Only a ``promotion_merge_*`` refusal that names a path is a content conflict a
    worker can resolve. ``parent_changed_*``, ``promotion_scope*``, dirty-at-seed and a
    refusal without a parsable path mean canonical holds bytes a worker cannot fix:
    the manager decides (the closed vocabulary's ``environmental``). The caps and the
    launch identity are :func:`relaunch_decision`'s, through :func:`_relaunch_verdict`.
    """
    prior_signatures = auto_return_signatures(reject_events)
    prior = len(prior_signatures)
    text = str(error or "")
    entries = promotion_conflict_detail.conflict_entries([text])["promotion_conflicts"]
    if not text.startswith("promotion_merge_") or not entries:
        return _held(ENVIRONMENTAL_HOLD, prior)
    card = task_store.get_task(repo, task_id)
    if not isinstance(card, dict):
        return _held(CARD_UNREADABLE_HOLD, prior)
    paths = sorted({entry["path"] for entry in entries})
    signature = conflict_signature(entries)
    adapter_id, model = adapter_id.strip(), model.strip()
    decision = _relaunch_verdict(card, evidence, reject_events, signature, adapter_id, model)
    if not decision["relaunch"]:
        return _manager_record(decision["reason"], prior, signature)
    reason, carried = conflict_reason(signature, prior + 1, paths, _manager_feedback(reject_events))
    return {
        "schema_id": SCHEMA_ID,
        "decision": DECISION_AUTO_RETURN,
        "cause": REASON_CODE,
        "prior_auto_returns": prior,
        "signature": signature,
        "adapter_id": adapter_id,
        "model": model,
        "manager_feedback_carried": carried,
        "reason": reason,
        "terminal_state": PROMOTION_CONFLICT_STATE,
        "conflicting_paths": paths,
    }


def load_flake_replays(reject_events: list[Mapping[str, Any]]) -> set[tuple[str, str]]:
    """(signature, candidate digest) of every load-flake replay already spent on this card."""
    matches = (
        _LOAD_FLAKE_HEADER_RE.match(str(event.get("reason") or "").strip())
        for event in reject_events
        if isinstance(event, Mapping)
    )
    return {(match.group(1), match.group(2)) for match in matches if match}


# The server's replay entry ``(task_id, reject category)``, assigned by server.py while
# it loads; None in a process that runs no server. Importing the server from here would
# load a second copy of one started with ``python -m aiworkhub.server``.
load_flake_replay_entry: Callable[[str, str], Mapping[str, Any]] | None = None


def _load_flake_replay_refusal(evidence: Mapping[str, Any]) -> str:
    """Why a replay of this candidate could not start, or ``""``.

    Read before anything is rejected: a replay refused after the reject would
    cost the card its review hold. ``core.reject_review`` drops a candidate
    without a sealed delta, and the launcher refuses a predecessor whose worker
    MCP gate is absent or unsatisfied.
    """
    if load_flake_replay_entry is None:
        return "replay_entry_unavailable"
    delta = evidence.get("rework_delta")
    if not isinstance(delta, Mapping) or delta.get("sealed") is not True:
        return "rework_delta_unsealed"
    gate = evidence.get("worker_mcp_gate")
    if not isinstance(gate, Mapping):
        return "worker_mcp_gate_not_passed"
    verification = gate.get("verification")
    if gate.get("gated") and (
        gate.get("satisfied") is not True
        or not isinstance(verification, Mapping)
        or verification.get("ok") is not True
    ):
        return "worker_mcp_gate_not_passed"
    return ""


def _with_isolated_rerun(
    repo: Path, metadata: Mapping[str, Any], evidence: Mapping[str, Any],
    record: dict[str, Any], reject_events: list[dict[str, Any]],
) -> dict[str, Any]:
    """NF-2026-02718: a manager hold whose failing tests all pass alone is a load flake.

    Applies to a manager hold, and to an automatic return whose failing nodes are all
    wall_clock_bound (NF-2026-03198), with a failure signature, i.e. one that judged a
    failing command. Any other verdict returns ``record`` with ``isolated_rerun`` added and
    nothing else changed. The one replay per candidate and signature, and whether a
    replay could start at all, are checked first, so a hold that cannot become a
    replay never even reruns.
    """
    signature = str(record.get("signature") or "")
    decision = record.get("decision")
    if decision not in (DECISION_MANAGER, DECISION_AUTO_RETURN) or not signature:
        return record
    # NF-2026-03198: an automatic return reruns only when every failing node is wall_clock_bound,
    # read from the candidate's own test source; any other automatic return is left exactly as is.
    if decision == DECISION_AUTO_RETURN and not load_flake_rerun.auto_return_wall_clock_bound(
        evidence, load_flake_rerun.candidate_test_source(evidence)
    ):
        return record
    # NF-2026-02940: a gate-only or host-stage-only hold has a signature but no
    # red declared row to rerun alone; it is never judged a load flake.
    rows = evidence.get("validation")
    if not any(
        isinstance(row, dict) and validation_failed_packet._row_red(row)
        for row in (rows if isinstance(rows, list) else [])
    ):
        return record
    candidate = load_flake_rerun.candidate_digest(evidence)
    if str(metadata.get("execution_mode") or "") == "validation_only_replay":
        rerun = load_flake_rerun.not_run("request_is_validation_only_replay")
    elif (signature, candidate) in load_flake_replays(reject_events):
        rerun = load_flake_rerun.not_run("load_flake_replay_already_spent")
    elif refusal := _load_flake_replay_refusal(evidence):
        rerun = load_flake_rerun.not_run(refusal)
    else:
        try:
            card = task_store.get_task(repo, str(metadata.get("task_id") or ""))
        except Exception as exc:  # noqa: BLE001 -- unknown is never a flake
            card = None
            rerun = load_flake_rerun.not_run(f"card_unreadable:{type(exc).__name__}")
        else:
            rerun = load_flake_rerun.not_run("card_unreadable")
        if isinstance(card, Mapping):
            rerun = load_flake_rerun.isolated_rerun(
                repo, card=card, metadata=metadata, evidence=evidence
            )
    if rerun["outcome"] != load_flake_rerun.ISOLATED_PASSED:
        return {**record, "isolated_rerun": rerun}
    nodes = list(rerun["nodeids"])
    reason = "\n".join([
        _LOAD_FLAKE_HEADER.format(signature=signature, candidate=candidate),
        f"reason_code={REASON_CODE} actor={ACTOR}",
        "The declared validation failed under load, but every failing test passed when rerun "
        "alone on this exact candidate. No code change is asked for: the candidate is "
        "re-validated once, unchanged.",
        f"tests: {', '.join(nodes)}",
    ])
    return {
        "schema_id": SCHEMA_ID,
        "decision": DECISION_LOAD_FLAKE_REPLAY,
        "cause": load_flake_rerun.CLASSIFICATION,
        "classification": load_flake_rerun.CLASSIFICATION,
        "held_cause": record.get("cause"),
        "prior_auto_returns": record.get("prior_auto_returns"),
        "signature": signature,
        "isolated_rerun": rerun,
        "reason": validation_failed_packet._first_bytes(reason, REASON_MAX_BYTES),
    }


def _with_gate_flake(
    repo: Path, metadata: Mapping[str, Any], evidence: Mapping[str, Any],
    record: dict[str, Any], reject_events: list[dict[str, Any]],
) -> dict[str, Any]:
    """NF-2026-02986: a gate-only auto-return whose failing test files the candidate never touched.

    Applies only to an auto-return carrying ``quality_gate_blockers``. Every
    blocker must name at least one failing test file, at most
    ``GATE_FLAKE_MAX_FILES`` distinct files in total, and none inside the
    candidate's changed paths (``validation_replay_policy.gate_flake_verdict``),
    else the auto-return stands unchanged (fail closed) without any isolated
    rerun. A replay request that is red again, or a candidate+signature that
    already spent its replay, is held for the manager. Otherwise each file must
    be changed in canonical since the candidate's base or pass one isolated rerun
    alone; then the record becomes a ``base_red_or_flake`` replay that
    :func:`after_finalize` executes like a load-flake replay: reject as
    ``validation_environment``, no worker relaunch.
    """
    from .finalize_retry_dispatch import FinalizationCancelled

    blockers = record.get("quality_gate_blockers")
    if record.get("decision") != DECISION_AUTO_RETURN or not isinstance(blockers, list) or not blockers:
        return record
    try:
        return _gate_flake_record(repo, metadata, evidence, record, reject_events, blockers)
    except FinalizationCancelled:
        raise
    except Exception:  # noqa: BLE001 -- unknown is never a flake: today's auto-return
        return record


def _gate_returned_record(
    record: dict[str, Any], gate_flake: dict[str, Any], verdicts: list[dict[str, Any]]
) -> dict[str, Any]:
    """Today's auto-return, with the judged verdicts and the failing files' own output.

    The header line of ``reason`` stays first (signatures are parsed from it);
    the tails are appended and the whole is cut to ``REASON_MAX_BYTES``.
    """
    reason = str(record.get("reason") or "")
    tails = [f"{entry['file']} failed when run alone:\n{entry['tail']}" for entry in verdicts if entry.get("tail")]
    if reason and tails:
        # The tails get their own bounded share so a full-length head cannot cut them away.
        appended = validation_failed_packet._first_bytes("\n".join(tails), REASON_MAX_BYTES // 2)
        head = validation_failed_packet._first_bytes(
            reason, REASON_MAX_BYTES - len(appended.encode("utf-8")) - 1
        )
        reason = validation_failed_packet._first_bytes("\n".join([head, appended]), REASON_MAX_BYTES)
    return {**record, "gate_flake": gate_flake, **({"reason": reason} if reason else {})}


def _gate_flake_record(
    repo: Path, metadata: Mapping[str, Any], evidence: Mapping[str, Any],
    record: dict[str, Any], reject_events: list[dict[str, Any]], blockers: list[Any],
) -> dict[str, Any]:
    policy = validation_replay_policy
    rows = _gate_check_rows(evidence)
    # NF-2026-03025: every blocking check only ran out of time -> no file to judge, same replay.
    timed_out = policy.gate_timeout_verdict(blockers, rows)
    files: list[str] = []
    changed: list[str] = []
    if not timed_out:
        named = [validation_base_triage.gate_failing_test_files(rows.get(str(check_id))) for check_id in blockers]
        # A blocker naming no file, or more than GATE_FLAKE_MAX_FILES in total, keeps today's
        # auto-return before any isolated rerun.
        if not all(named):
            return record
        files = sorted({path for group in named for path in group})
        if len(files) > GATE_FLAKE_MAX_FILES:
            return record
        hashes = evidence.get("changed_path_hashes")
        changed = sorted({_scope_path(path) for path in hashes}) if isinstance(hashes, Mapping) else []
        for path in files:
            # Fail closed before any git or subprocess: no file, unknown scope, or the candidate's own file.
            if policy.gate_flake_verdict(path, changed, None, None)[1] != policy.GATE_FLAKE_UNPROVEN:
                return record
    signature = str(record.get("signature") or "")
    candidate = load_flake_rerun.candidate_digest(evidence)
    if not signature or not candidate:
        return record
    gate_flake: dict[str, Any] = {"files": list(dict.fromkeys(files))}
    if timed_out:
        gate_flake["timed_out_checks"] = [str(check_id) for check_id in blockers]
    if str(metadata.get("execution_mode") or "") == "validation_only_replay" or (
        (signature, candidate) in load_flake_replays(reject_events)
    ):
        return {**_held(GATE_FLAKE_REPLAY_RED_HOLD, int(record.get("prior_auto_returns") or 0), signature),
                "gate_flake": gate_flake}
    if _load_flake_replay_refusal(evidence):
        return record
    verdicts: list[dict[str, Any]] = []
    if not timed_out:
        card = task_store.get_task(repo, str(metadata.get("task_id") or ""))
        # NF-2026-03343: the commit the rows really ran on (the recorded HEAD when one exists).
        base_oid = _replay_base_oid(repo, evidence)
        # The same adapter id _base_triage reads from the planned record, which is built from this metadata.
        adapter_id = str(metadata.get("adapter_id") or "").strip()
        replayable: list[bool] = []
        # Every file is judged (no early return): the verdicts are the manager's evidence.
        for path in gate_flake["files"]:
            canonical = validation_base_triage.canonical_changed_since(repo, base_oid, path) if base_oid else None
            isolated: bool | None = None
            row: Mapping[str, Any] | None = None
            if canonical is not True and isinstance(card, Mapping):
                with validation_base_triage.capture_isolated_rows() as captured:
                    isolated = validation_base_triage.isolated_file_rerun(card, metadata, evidence, path)
                row = captured[-1] if captured else None
            # NF-2026-03160: the base is asked only for a file that is red alone on the candidate.
            red_on_base: bool | None = None
            if isolated is False and base_oid and isinstance(card, Mapping):
                red_on_base = validation_base_triage.gate_file_red_on_base(
                    repo, card, base_oid, adapter_id, path, row
                )
            replay, reason = policy.gate_flake_verdict(path, changed, canonical, isolated)
            replayable.append(replay)
            entry: dict[str, Any] = {
                "file": path, "reason": reason, "canonical_changed": canonical,
                "isolated_passed": isolated, "red_on_base": red_on_base,
            }
            tail = validation_base_triage.gate_row_tail(row) if isolated is False else ""
            if tail:
                entry["tail"] = tail
            verdicts.append(entry)
        gate_flake["verdicts"] = verdicts
        if not all(replayable):
            red_only = [entry for entry, replay in zip(verdicts, replayable) if not replay]
            if all(entry["red_on_base"] is True for entry in red_only):
                # Every unproven file is red on the base too: not the worker's fault, the manager decides.
                return {**_held(GATE_RED_ON_BASE_HOLD, int(record.get("prior_auto_returns") or 0), signature),
                        "gate_flake": gate_flake}
            return _gate_returned_record(record, gate_flake, verdicts)
    if timed_out:
        detail = [
            "Every blocking quality-gate check ran out of time (timed_out), which says nothing "
            "about the candidate's code. No code change is asked for: the candidate is "
            "re-validated once, unchanged, on current canonical.",
            "timed out: " + ", ".join(gate_flake["timed_out_checks"]),
        ]
    else:
        detail = [
            "The quality gate failed only in test file(s) this candidate did not change, and each "
            "was changed in canonical since the candidate's base or passed when rerun alone. No code "
            "change is asked for: the candidate is re-validated once, unchanged, on current canonical.",
            "files: " + ", ".join(f"{entry['file']} ({entry['reason']})" for entry in verdicts),
        ]
    reason = "\n".join([
        _LOAD_FLAKE_HEADER.format(signature=signature, candidate=candidate),
        f"reason_code={REASON_CODE} actor={ACTOR} classification={DECISION_BASE_RED_OR_FLAKE}",
        *detail,
    ])
    return {
        "schema_id": SCHEMA_ID,
        "decision": DECISION_BASE_RED_OR_FLAKE,
        "cause": DECISION_BASE_RED_OR_FLAKE,
        "classification": DECISION_BASE_RED_OR_FLAKE,
        "failure_category": policy.GATE_FLAKE_CATEGORY,
        "held_cause": record.get("cause"),
        "prior_auto_returns": record.get("prior_auto_returns"),
        "signature": signature,
        "quality_gate_blockers": list(blockers),
        "gate_flake": gate_flake,
        "reason": validation_failed_packet._first_bytes(reason, REASON_MAX_BYTES),
    }


def _reject_history(repo: Path, task_id: str) -> list[dict[str, Any]]:
    """The durable reject rows, decoded by the launch guard's own reader.

    Unlike ``launch_replay_guard.recorded_reject_events`` (which maps an
    unreadable store to "no history"), this raises: an unknown history must
    never look like zero prior auto-returns.
    """
    conn = sqlite_readonly.connect_readonly(task_store.canonical_db_path(repo))
    try:
        return launch_replay_guard.reject_event_payloads(conn, task_id)
    finally:
        conn.close()


def plan(
    repo: Path, metadata: Mapping[str, Any], terminal_state: str, error: str,
    evidence: Mapping[str, Any],
) -> dict[str, Any]:
    """Terminal-evidence keys for a ``validation_failed`` review; ``{}`` otherwise.

    Never raises: an exception is recorded as a manager decision, so the card
    reaches the manager exactly as it did before this module existed. The one
    exception is ``FinalizationCancelled`` from the isolated rerun (NF-2026-02718):
    a fenced finalizer must write no terminal.
    """
    if terminal_state not in _RETURN_STATES:
        return {}
    repo = Path(repo)
    task_id = str(metadata.get("task_id") or "")
    conflict = terminal_state == PROMOTION_CONFLICT_STATE
    try:
        reject_events = _reject_history(repo, task_id)
        prior = len(auto_return_signatures(reject_events))
    except Exception as exc:  # noqa: BLE001 -- unknown history: count unknown
        record = _manager_record(f"plan_failed:{type(exc).__name__}", None)
    else:
        try:
            # NF-2026-03309: a merge conflict has no failing command: its own decision.
            record = (
                conflict_decision(
                    repo, task_id, error, evidence, reject_events,
                    adapter_id=str(metadata.get("adapter_id") or ""), model=str(metadata.get("model") or ""),
                )
                if conflict
                else _decide(repo, metadata, terminal_state, error, evidence, reject_events)
            )
        except Exception as exc:  # noqa: BLE001 -- unknown is never an auto-return
            record = _manager_record(f"plan_failed:{type(exc).__name__}", prior)
        if not conflict:
            record = _with_isolated_rerun(repo, metadata, evidence, record, reject_events)
            # NF-2026-02986: before a gate-only auto-return, judge its untouched failing test file.
            record = _with_gate_flake(repo, metadata, evidence, record, reject_events)
    keys: dict[str, Any] = {"validation_auto_rework": record}
    if record["decision"] in _EXECUTED_DECISIONS:
        keys["manager_callback_deferred"] = {"reason": REASON_CODE}
        # NF-2026-03233: the finalizer may die before after_finalize; best effort.
        _note_planned_return(repo, metadata, evidence, record)
    return keys


def _write_connection(repo: Path) -> Any:
    """A writer on the same canonical store ``task_store.get_task(repo, ...)`` reads."""
    return task_store._connect(task_store.canonical_db_path(repo))


def _record_event(repo: Path, task_id: str, payload: dict[str, Any], event: str = EVENT) -> None:
    from . import callback_store

    conn = _write_connection(repo)
    try:
        callback_store.append_event(conn, task_id, event, ACTOR, payload)
    finally:
        conn.close()


def record_decline(repo: Path | None, task_id: str, request_id: str, reason: str) -> bool:
    """Append one "no relaunch" event to the card; False when none was written.

    ``repo`` None means ``core.repo_root()``. A task the store has no card for
    gets no event. Never raises: it only explains a decision already made, so a
    failed write must not change that decision or wake the manager.
    """
    payload = {"schema_id": SCHEMA_ID, "actor": ACTOR, "request_id": request_id, "reason": reason}
    try:
        root = core.repo_root() if repo is None else repo
        conn = _write_connection(root)
        try:
            known = conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        finally:
            conn.close()
        if known is None:
            return False
        _record_event(root, task_id, payload, event=DECLINE_EVENT)
    except Exception:  # noqa: BLE001
        return False
    return True


def _enqueue_wake(repo: Path, task_id: str, card: Mapping[str, Any], substatus: str, request_id: str) -> bool:
    """Enqueue one manager wake for ``request_id``'s auto-return outcome.

    NF-2026-02869: a ``validation_failed`` wake from here announces what the
    auto-return did (reject_failed, environment_blocked, failed), not the
    review itself, so it is filed in its own decision-outcome episode -- one
    per request -- and is never deduplicated or superseded as a twin of the
    card's deferred ``validation_failed`` review wake on the same route.
    """
    from . import callback_store

    episode = (
        callback_store.decision_outcome_episode(EVENT, request_id)
        if substatus in _RETURN_STATES and request_id
        else None
    )
    conn = _write_connection(repo)
    try:
        callback_store.init_db(conn)
        thread = str(
            callback_store.read_origin_thread(conn, task_id) or card.get("origin_thread_id") or ""
        ).strip()
        return callback_store.enqueue_callback(
            conn,
            task_id,
            thread,
            callback_store.resolve_callback_transition(substatus),
            provider=str(card.get("coordinator_provider") or "").strip().lower(),
            episode_id=episode,
            request_id=request_id,
        )
    finally:
        conn.close()


def _wake_manager(repo: Path, task_id: str, request_id: str) -> bool:
    """Enqueue the validation_failed callback the plan deferred, if still current.

    Bound to ``request_id``: a card whose terminal review belongs to another
    request (a newer attempt) is never woken by a stale caller.
    """
    card = task_store.get_task(repo, task_id)
    if not isinstance(card, Mapping):
        return False
    substatus = str(card.get("terminal_substatus") or "")
    if str(card.get("worker_status") or "") != "review" or substatus not in _RETURN_STATES:
        return False
    review = card.get("terminal_review")
    evidence = review.get("evidence") if isinstance(review, Mapping) else None
    if not isinstance(evidence, Mapping) or str(evidence.get("request_id") or "") != request_id:
        return False
    return _enqueue_wake(repo, task_id, card, substatus, request_id)


_CLAIM_REQUEST_KEYS = ("request_id", "claimed_request_id", "active_request_id")


def _claimed_by_newer_request(card: Mapping[str, Any], request_id: str, *also: str) -> bool:
    """True when a request other than the rejected one (or ``also``) owns the card now."""
    own = {request_id, *also}
    for key in _CLAIM_REQUEST_KEYS:
        claimed = str(card.get(key) or "").strip()
        if claimed and claimed not in own:
            return True
    review = card.get("terminal_review")
    evidence = review.get("evidence") if isinstance(review, Mapping) else None
    terminal = str(evidence.get("request_id") or "").strip() if isinstance(evidence, Mapping) else ""
    return bool(terminal and terminal not in own)


def _wake_relaunch_failed(repo: Path, task_id: str, request_id: str, *also: str) -> bool:
    """The reject committed but the relaunch did not: the card is pending now.

    The review-only wake cannot fire for a pending card, and neither can the
    deferred-review grace wake, so the manager is told through the
    ``launch_failed`` transition, bound to the auto-returned ``request_id``.
    A launch that claimed the card before failing (it moved on from pending,
    or a newer request owns it) is not a stranded card: nothing is enqueued.
    ``also`` names the failed relaunch's own request (NF-2026-03031: an
    orphaned reservation), which does not count as a newer owner. A rejected
    card reads ``worker_status='unclaimed'`` (what ``reject_review(to=pending)``
    writes), so that requeued value is pending too.
    """
    card = task_store.get_task(repo, task_id)
    if not isinstance(card, Mapping):
        return False
    requeued = str(card.get("worker_status") or "") in ("pending", "unclaimed")
    if not requeued or _claimed_by_newer_request(card, request_id, *also):
        return False
    return _enqueue_wake(repo, task_id, card, "launch_failed", request_id)


def _bound_record(card: Mapping[str, Any] | None, request_id: str) -> dict[str, Any]:
    """The auto-rework record stored with ``request_id``'s terminal review, or ``{}``."""
    if not isinstance(card, Mapping):
        return {}
    review = card.get("terminal_review")
    evidence = review.get("evidence") if isinstance(review, Mapping) else None
    if not isinstance(evidence, Mapping) or str(evidence.get("request_id") or "") != request_id:
        return {}
    record = evidence.get("validation_auto_rework")
    return record if isinstance(record, dict) else {}


def _current_plan(card: Mapping[str, Any] | None, request_id: str) -> dict[str, Any] | None:
    record = _bound_record(card, request_id)
    return record if record.get("decision") in _EXECUTED_DECISIONS else None


# NF-2026-02869: the only executed receipt state after which the auto-return
# still owns its request (the relaunched attempt). Every other recorded state
# (reject_failed, environment_blocked, failed, ...) hands the card to the manager.
AUTO_RETURN_OWNING_STATES = frozenset({"relaunched"})


def executed_auto_return_state(repo: Path | str | None, task_id: str, request_id: str) -> str:
    """The recorded receipt state of ``request_id``'s auto-return, or ``""``.

    ``repo`` None means ``core.repo_root()``. ``""`` when no receipt for this
    request was recorded yet (the auto-return is still scheduled) or the store
    cannot be read: an unknown outcome never releases the card.
    """
    if not task_id or not request_id:
        return ""
    try:
        root = core.repo_root() if repo is None else repo
        receipt = validation_failed_packet.auto_rework_receipt(root, task_id, request_id)
    except Exception:  # noqa: BLE001 -- unreadable is "not executed", never a state
        return ""
    return str((receipt or {}).get("state") or "")[:80]


def auto_return_handed_to_manager(state: str) -> bool:
    """True when an executed auto-return receipt leaves the card to the manager."""
    return bool(state) and state not in AUTO_RETURN_OWNING_STATES


def _reject_pinned(
    manager: Manager, task_id: str, reason: str, request_id: str, *, failure_category: str = "",
) -> dict[str, Any]:
    """``core.reject_review`` back to pending, pinned to the planned request.

    ``ProcessManager.reject_review`` forwards no ``predecessor_request_id``, so
    the pin goes to the core transition it wraps (the same code, not a copy);
    core refuses with ``predecessor_request_id_stale`` when the terminal review
    moved to another request. The manager's repository-binding check and its
    post-commit reviewer cleanup are kept around the call. ``failure_category``
    is forwarded only when set.

    NF-2026-02869: this runs in the finalizer, which has no
    ``AIWORKHUB_ALLOW_WRITES`` and no manager route; the reject is the hub's
    own planned transition, so the hub write authority is passed explicitly
    (never through ``os.environ``) -- the same standing the finalizer has when
    it writes the terminal review this reject answers.
    """
    refusal: dict[str, Any] = {"ok": False, "task_id": task_id, "to": "pending"}
    try:
        authority = core.repo_root().resolve()
    except Exception as exc:  # noqa: BLE001 -- an unresolvable root refuses
        return {**refusal, "error": f"repo_authority_unavailable:{type(exc).__name__}"}
    if authority != Path(manager.repo).resolve():
        return {**refusal, "error": "repo_authority_mismatch"}
    category = {"failure_category": failure_category} if failure_category else {}
    result = core.reject_review(
        task_id, reason, to="pending", predecessor_request_id=request_id,
        hub_authority=core.hub_write_authority(ACTOR), **category
    )
    if not isinstance(result, dict):
        return {**refusal, "error": "reject_review_result_invalid"}
    if result.get("ok") is not True:
        result["error"] = str(result.get("stderr") or result.get("error") or "reject_review_failed")
        return result
    cancel = getattr(manager, "cancel_disposed_reviewer_processes", None)
    if callable(cancel) and result.get("reviewer_finalization"):
        try:
            result["reviewer_process_cancellation"] = cancel(
                result["reviewer_finalization"], rejected_request_id=request_id
            )
        except Exception as exc:  # noqa: BLE001 -- the reject committed; cleanup is deferred
            result["cleanup_deferred"] = f"reviewer_process_cancellation:{type(exc).__name__}"
    return result


ENVIRONMENT_BLOCKED = "environment_blocked"
NEEDFIX_TAGS = ("environment", "validation")
NEEDFIX_EVIDENCE_SCHEMA_ID = "aiworkhub.validation_base_triage.needfix_evidence.v1"


def _evidence_base_oid(evidence: Mapping[str, Any]) -> str:
    """The candidate's base commit as the launcher recorded it in the terminal evidence."""
    for holder in (evidence.get("request_identity"), evidence.get("workspace"), evidence):
        if isinstance(holder, Mapping):
            value = str(holder.get("base_oid") or "").strip()
            if value:
                return value
    return ""


def _replay_base_oid(repo: Any, evidence: Mapping[str, Any]) -> str:
    """The commit every base replay of this evidence runs on (NF-2026-03240: one resolver)."""
    return validation_base_triage.resolve_replay_oid(
        repo,
        validation_base_triage.recorded_validated_oid(repo, evidence),
        _evidence_base_oid(evidence),
    )


def _unrunnable_triage(reason: str) -> dict[str, Any]:
    return {
        "schema_id": validation_base_triage.SCHEMA_ID,
        "outcome": validation_base_triage.BASE_UNRUNNABLE,
        "reason": reason[:200],
        "commands": [],
    }


def _base_triage(
    repo: Path, card: Mapping[str, Any], record: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """(triage, candidate packet) for the planned record's failing commands. Never raises."""
    packet: dict[str, Any] = {"failing": []}
    try:
        review = card.get("terminal_review")
        evidence = review.get("evidence") if isinstance(review, Mapping) else None
        evidence = dict(evidence) if isinstance(evidence, Mapping) else {}
        packet = validation_failed_packet.packet_from_evidence(
            task_id=card.get("task_id"),
            request_id=str(evidence.get("request_id") or ""),
            evidence=evidence,
            roles=card.get("validation_roles"),
            repo_root=repo,
        )
        # NF-2026-02940: a host-stage entry names no declared command; it is never base-run.
        # NF-2026-02986: neither is a quality-gate entry (a whole gate command).
        commands = [
            str(entry.get("command"))
            for entry in packet.get("failing") or []
            if isinstance(entry, Mapping) and not validation_base_triage.never_base_run(entry)
        ]
        # The candidate's terminal row per declared command (the last row wins),
        # so the triage compares failure identities, not just return codes.
        candidate_rows = {
            str(row.get("declared_command") or row.get("command") or ""): dict(row)
            for row in evidence.get("validation") or []
            if isinstance(row, Mapping)
        }
        triage = validation_base_triage.triage(
            repo,
            card=card,
            base_oid=_replay_base_oid(repo, evidence),
            adapter_id=str(record.get("adapter_id") or ""),
            commands=commands,
            candidate_rows=candidate_rows,
        )
    except Exception as exc:  # noqa: BLE001 -- never raises into after_finalize
        return _unrunnable_triage(type(exc).__name__), packet
    if not isinstance(triage, Mapping) or triage.get("outcome") not in validation_base_triage.OUTCOMES:
        return _unrunnable_triage("triage_result_invalid"), packet
    return dict(triage), packet


def _triage_summary(triage: Mapping[str, Any]) -> dict[str, Any]:
    """The bounded durable view of a triage: no tails."""
    return {
        "outcome": triage.get("outcome"),
        "reason": str(triage.get("reason") or "")[:200] or None,
        "base_oid": triage.get("base_oid"),
        "base_tree": triage.get("base_tree"),
        "cache_hits": triage.get("cache_hits"),
        "base_runs": triage.get("base_runs"),
        "commands": [
            {
                "command": str(entry.get("command") or "")[:512],
                "outcome": entry.get("outcome"),
                "base_returncode": entry.get("base_returncode"),
                "cached": bool(entry.get("cached")),
            }
            for entry in triage.get("commands") or []
            if isinstance(entry, Mapping)
        ],
    }


_BASE_RED_RECEIPT_SCAN = 64  # newest receipt rows read per replay admission


def _failing_commands(packet: Mapping[str, Any]) -> list[str]:
    """Every failing packet command, bounded like ``_triage_summary``'s commands."""
    if packet.get("failing_omitted"):  # rows dropped by the packet bound: unknown, not base-red
        return []
    return [
        str(entry.get("command") or "")[:512]
        for entry in packet.get("failing") or []
        if isinstance(entry, Mapping)
    ]


def replay_base_red_commands(repo: Path, task_id: str, request_id: str) -> list[str]:
    """NF-2026-03000: the failed commands of ``request_id`` when ALL are base-red, else ``[]``.

    Reads the newest durable receipt this module recorded for that request. It
    counts only when its triage outcome is ``base_failed`` and every failing
    command (host-stage and gate rows included, which are never base-run) is a
    ``base_failed`` triaged command. A missing, unreadable, older-shape or
    unknown receipt is not base-red: the caller keeps its refusal.
    """
    if not task_id or not request_id:
        return []
    try:
        _readiness, db_path = task_store._require_ready(repo)
        conn = task_store._connect(db_path, readonly=True)
        try:
            rows = conn.execute(
                "SELECT payload_json FROM task_events WHERE task_id=? AND event=? "
                "ORDER BY event_id DESC LIMIT ?",
                (task_id, EVENT, _BASE_RED_RECEIPT_SCAN),
            ).fetchall()
        finally:
            conn.close()
        for row in rows:
            payload = json.loads(row["payload_json"] or "{}")
            triage = payload.get("base_triage") if isinstance(payload, dict) else None
            if payload.get("request_id") != request_id or not isinstance(triage, Mapping):
                continue
            if triage.get("outcome") != validation_base_triage.BASE_FAILED:
                return []
            red = {
                str(entry.get("command") or "")
                for entry in triage.get("commands") or []
                if isinstance(entry, Mapping)
                and entry.get("outcome") == validation_base_triage.BASE_FAILED
            }
            failing = payload.get("failing_commands")
            if not isinstance(failing, list) or not failing:
                return []
            if not all(isinstance(c, str) and c and c in red for c in failing):
                return []
            return list(dict.fromkeys(failing))
    except Exception:  # noqa: BLE001 - unreadable evidence is not base-red
        return []
    return []


def _bounded_normalized_tail(tail: Any) -> str:
    return validation_failed_packet._last_bytes(normalize_tail(str(tail or "")), _TAIL_MAX_BYTES)


def _file_environment_needfix(
    task_id: str, request_id: str, triage: Mapping[str, Any], base_entry: Mapping[str, Any],
    candidate_entry: Mapping[str, Any],
) -> dict[str, Any]:
    """File (or dedupe onto) the one NeedFix for (command, base tree)."""
    command = str(base_entry.get("command") or "")
    tree = str(triage.get("base_tree") or "")
    title, description = validation_base_triage.needfix_dedupe_identity(command, tree)
    evidence = {
        "schema_id": NEEDFIX_EVIDENCE_SCHEMA_ID,
        "command": command,
        "base_oid": triage.get("base_oid"),
        "base_tree": tree,
        "adapter_id": triage.get("adapter_id"),
        "base_returncode": base_entry.get("base_returncode"),
        "candidate_returncode": candidate_entry.get("exit_code"),
        "base_tail": _bounded_normalized_tail(base_entry.get("base_tail")),
        "candidate_tail": _bounded_normalized_tail(candidate_entry.get("tail")),
        "task_id": task_id,
        "request_id": request_id,
    }
    return core.needfix_add(
        title,
        description,
        provenance={"origin": "validation_base_triage", "actor": ACTOR,
                    "task_id": task_id, "request_id": request_id},
        evidence=evidence,
        kind="other",
        severity="medium",
        tags=list(NEEDFIX_TAGS),
    )


def _environment_blocked(
    repo: Path, task_id: str, request_id: str, receipt: dict[str, Any],
    triage: Mapping[str, Any], packet: Mapping[str, Any],
) -> dict[str, Any]:
    """Base failed too: no reject, no relaunch; a NeedFix, a receipt and a manager wake."""
    candidates = {
        str(entry.get("command") or ""): entry
        for entry in packet.get("failing") or []
        if isinstance(entry, Mapping)
    }
    needfix_ids: list[str] = []
    errors: list[str] = []
    for entry in triage.get("commands") or []:
        if not isinstance(entry, Mapping) or entry.get("reason") == validation_base_triage.AFTER_BASE_FAILED:
            continue  # a consequence of an earlier entry, which files the one NeedFix
        try:
            row = _file_environment_needfix(
                task_id, request_id, triage, entry, candidates.get(str(entry.get("command") or "")) or {}
            )
        except Exception as exc:  # noqa: BLE001 -- the manager is still woken below
            errors.append(f"needfix_add_raised:{type(exc).__name__}")
            continue
        needfix_id = str(row.get("id") or "") if isinstance(row, Mapping) else ""
        if not needfix_id:
            errors.append("needfix_id_missing")
        elif needfix_id not in needfix_ids:
            needfix_ids.append(needfix_id)
    receipt["state"] = ENVIRONMENT_BLOCKED
    receipt["needfix_id"] = needfix_ids[0] if needfix_ids else None
    receipt["needfix_ids"] = needfix_ids
    if errors:
        receipt["needfix_error"] = errors[0][:300]
    try:
        receipt["manager_woken"] = _wake_manager(repo, task_id, request_id)
    except Exception:  # noqa: BLE001 -- still record the receipt below
        receipt["manager_woken"] = False
    _record_event(repo, task_id, receipt)
    return receipt


def _auto_amend(repo: Path, task_id: str, paths: Any) -> str:
    """Add ``paths`` to the pending card's allowed_writes as ACTOR; ``""`` or the failure."""
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
        return "auto_amend_paths_invalid"
    try:
        result = task_store.amend_pending_card(repo, task_id, actor=ACTOR, allowed_writes=list(paths))
    except Exception as exc:  # noqa: BLE001 -- the manager is woken instead of a launch
        return f"amend_raised:{type(exc).__name__}"
    if not isinstance(result, tuple) or len(result) != 3:
        return "amend_result_invalid"
    ok, reason, _detail = result
    if ok is not True:
        return f"amend_refused:{reason or 'unnamed'}"[:300]
    return ""


def _wake_amend_failed(repo: Path, task_id: str, request_id: str) -> bool:
    """Wake the manager for a card a return left unwoken; never raises.

    ``_wake_manager`` only fires for a card still in review; after the pinned
    reject the card is pending, so the pending-card ``launch_failed`` wake
    bound to the same request carries it when the review wake cannot. A raise
    from the review wake does not skip that second lane (NF-2026-03343).
    """
    try:
        if _wake_manager(repo, task_id, request_id):
            return True
    except Exception:  # noqa: BLE001 -- the second lane still runs
        pass
    try:
        return _wake_relaunch_failed(repo, task_id, request_id)
    except Exception:  # noqa: BLE001 -- still record the receipt
        return False


SIBLING_HANDLED = "skipped_sibling_handled"  # NF-2026-03031


def _sibling_rejected(repo: Path, task_id: str, request_id: str, reason: str) -> bool:
    """Whether the newest durable reject is this request's own planned auto-return.

    NF-2026-03031: two after_finalize calls for one request (the finalize and the
    retry-finalization call sites) can both pass the review check; the second's
    reject is then refused. ``core.reject_review`` writes its reject row in the
    same transaction as the transition, pinned to the predecessor request and
    carrying the reason it was given, so the sibling is proven by that row --
    never inferred from a moved card. Unreadable history proves nothing.
    """
    planned = str(reason or "").strip()
    if not planned:
        return False
    try:
        history = _reject_history(repo, task_id)
    except Exception:  # noqa: BLE001 -- unknown history: the refusal stands
        return False
    newest = history[-1] if history else None
    if not isinstance(newest, Mapping) or str(newest.get("request_id") or "") != request_id:
        return False
    # core refuses an over-cap reason rather than cutting it: equal, never a prefix.
    return str(newest.get("reason") or "").strip() == planned


def _reject_refused(
    repo: Path, task_id: str, request_id: str, receipt: dict[str, Any], reject: Any,
    reason: str = "",
) -> bool:
    """Settle ``receipt`` when the pinned reject did not commit; False when it did."""
    if isinstance(reject, Mapping) and reject.get("ok") is True:
        return False
    error = str((reject or {}).get("error") or "reject_review_failed")[:300]
    if _sibling_rejected(repo, task_id, request_id, reason):
        # The sibling owns this request's one reject and relaunch. No EVENT
        # receipt (it would shadow the sibling's, the one the packet and the
        # owed-relaunch drain read) and no wake: only the decline a later
        # sequential caller records too, from the closed reason vocabulary.
        receipt["state"] = SIBLING_HANDLED
        receipt["refused_error"] = error
        record_decline(repo, task_id, request_id, relaunch_decision(current_plan=False)["reason"])
        return True
    receipt["error"] = error
    if error.startswith(STALE_PREDECESSOR_ERROR):
        # The terminal review moved to another request between the plan
        # read and the reject: that request owns the card now, so neither
        # a launch nor a wake on its behalf belongs to this plan.
        receipt["state"] = DECISION_STALE_PLAN
    else:
        receipt["state"] = "reject_failed"
        receipt["manager_woken"] = _wake_manager(repo, task_id, request_id)
    _record_event(repo, task_id, receipt)
    return True


def _replay_load_flake(
    manager: Manager, repo: Path, task_id: str, request_id: str,
    record: Mapping[str, Any], receipt: dict[str, Any],
) -> dict[str, Any]:
    """NF-2026-02718: reject as environment, then start the one validation-only replay.

    The pinned reject carries ``validation_environment``, so it never counts as a
    candidate-code reject and the store's own one-replay-per-failure refusal
    (``validation_replay_policy.REPEATED_REFUSAL``) applies under its lease. A
    replay that does not start wakes the manager for the now pending card.
    """
    receipt.pop("auto_return", None)
    receipt["classification"] = record.get("classification")
    reason = str(record.get("reason") or "")
    reject = _reject_pinned(
        manager, task_id, reason, request_id,
        failure_category=LOAD_FLAKE_REJECT_CATEGORY,
    )
    if _reject_refused(repo, task_id, request_id, receipt, reject, reason):
        return receipt
    try:
        if load_flake_replay_entry is None:
            raise LookupError("replay_entry_unavailable")
        replay = dict(load_flake_replay_entry(task_id, LOAD_FLAKE_REJECT_CATEGORY))
    except Exception as exc:  # noqa: BLE001 -- the reject already committed
        replay = {"succeeded": False, "reason": f"replay_raised:{type(exc).__name__}"}
    receipt["automatic_validation_replay"] = dict(replay)
    if replay.get("succeeded") is True:
        receipt["state"] = "load_flake_replay_started"
    else:
        receipt["state"] = "load_flake_replay_failed"
        receipt["manager_woken"] = _wake_amend_failed(repo, task_id, request_id)
    _record_event(repo, task_id, receipt)
    return receipt


def _manager_accept_in_flight(repo: Path, request_id: str, task_id: str) -> bool:
    """Whether a manager accept job of this (request, task) is unfinished (NF-2026-02944).

    Read-only: ``accept_job.job_in_flight`` only inspects the job directory.
    Imported here because ``accept_job`` pulls in the host validation stage.
    """
    from . import accept_job

    return accept_job.job_in_flight(accept_job.job_dir(repo, request_id, task_id))


# NF-2026-02990: after_finalize runs inside whichever ProcessManager noticed the
# worker exit; when that process has closed launch gates the relaunch is owed to
# a gate-open reconciler, not failed. One marker per task under the runtime dir.
OWED_RELAUNCH_ROOT = Path(".aiworkhub") / "runtime" / "owed_relaunches"
OWED_RELAUNCH_SCHEMA_ID = "aiworkhub.validation_auto_rework.owed_relaunch.v1"
STATE_RELAUNCH_OWED = "relaunch_owed"
_OWED_FIELDS = ("task_id", "request_id", "runner", "topic", "adapter_id", "model", "owner_prompt")
_LAUNCH_FIELDS = ("task_id", "runner", "topic", "adapter_id", "model")


def _launch_gates_open() -> bool:
    """This process's own launch gates; never defaulted open, never written."""
    from . import process_launcher  # process_launcher imports this module

    return process_launcher.launch_gates_open() is True


def _marker_path(repo: Path | str, root: Path, task_id: str) -> Path:
    """The single marker of ``task_id`` under ``root`` (a hashed, path-safe name)."""
    digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:32]
    return Path(repo) / root / f"{digest}.json"


def owed_relaunch_path(repo: Path | str, task_id: str) -> Path:
    """The single owed-relaunch marker of ``task_id`` (a hashed, path-safe name)."""
    return _marker_path(repo, OWED_RELAUNCH_ROOT, task_id)


def _relaunch_kwargs(
    task_id: str, event: Mapping[str, Any], card: Mapping[str, Any], record: Mapping[str, Any]
) -> dict[str, str]:
    """The exact relaunch identity; the direct launch and an owed drain both use it."""
    return {
        "task_id": task_id,
        "runner": str(event.get("runner") or card.get("runner") or ""),
        "topic": str(event.get("topic") or card.get("topic") or ""),
        "adapter_id": str(record.get("adapter_id") or ""),
        "model": str(record.get("model") or ""),
        "owner_prompt": str(record.get("owner_prompt") or ""),
    }


def _relaunch(manager: Manager, kwargs: Mapping[str, str]) -> Any:
    """``manager.launch`` with ``kwargs``; an empty owner prompt keeps the launch default."""
    # NF-2026-03386: an empty model means the adapter default: the launcher is given none.
    call: dict[str, Any] = {name: kwargs[name] for name in _LAUNCH_FIELDS if name != "model" or kwargs[name]}
    if kwargs.get("owner_prompt"):
        call["owner_prompt"] = kwargs["owner_prompt"]
    try:
        return manager.launch(**call)
    except Exception as exc:  # noqa: BLE001 -- the reject already committed
        return {"ok": False, "error": f"launch_raised:{type(exc).__name__}"}


def _relaunch_summary(launch: Any, kwargs: Mapping[str, str]) -> dict[str, Any]:
    launched = isinstance(launch, Mapping)
    # NF-2026-03298: the launcher names a refusal in ``blocked_reason``, not in ``error``.
    error = (launch.get("error") or launch.get("blocked_reason") or "") if launched else ""
    return {
        "ok": bool(launched and launch.get("ok")),
        "request_id": launch.get("request_id") if launched else None,
        "adapter_id": kwargs.get("adapter_id"),
        "model": kwargs.get("model"),
        # The reason code only: provider/worker stderr never lands in a durable event.
        "error": str(error)[:300] if launched else "launch_result_invalid",
    }


def _write_marker_atomic(path: Path, payload: Mapping[str, Any], prefix: str) -> Path:
    """Atomically (re)write one marker file; identical content on a repeat."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(dict(payload), sort_keys=True, separators=(",", ":")).encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return path


def _write_owed_marker(repo: Path, owed: Mapping[str, Any]) -> Path:
    """Atomically (re)write the task's marker; identical content on a repeat."""
    return _write_marker_atomic(owed_relaunch_path(repo, str(owed["task_id"])), owed, ".owed-")


def _owe_relaunch(
    repo: Path, task_id: str, request_id: str, kwargs: Mapping[str, str], receipt: dict[str, Any],
    orphaned: str = "",
) -> dict[str, Any]:
    """Record the relaunch as owed: no launch call and no ``launch_failed`` wake.

    The receipt is recorded before the marker so a concurrent drain never sees
    a marker whose rejection is not yet the latest receipt. A marker that
    cannot be written leaves the card stranded, so that wakes the manager.
    ``orphaned`` (NF-2026-03031) is the retired relaunch this one replaces.
    """
    receipt["relaunch"] = {**_relaunch_summary({}, kwargs), "owed": True}
    receipt["state"] = STATE_RELAUNCH_OWED
    _record_event(repo, task_id, receipt)
    marker = {"schema_id": OWED_RELAUNCH_SCHEMA_ID, "request_id": request_id, **kwargs}
    if orphaned:
        marker["orphaned_request_id"] = orphaned
    try:
        _write_owed_marker(repo, marker)
    except Exception as exc:  # noqa: BLE001 -- the reject already committed
        receipt["relaunch"] = {**receipt["relaunch"], "owed": False,
                               "error": f"owed_marker_unwritable:{type(exc).__name__}"}
        receipt["state"] = "relaunch_failed"
        try:
            receipt["manager_woken"] = _wake_relaunch_failed(repo, task_id, request_id)
        except Exception:  # noqa: BLE001 -- still record the receipt below
            receipt["manager_woken"] = False
        _record_event(repo, task_id, receipt)
    return receipt


def _list_marker_names(repo: Path | str, root: Path, limit: int) -> dict[str, Any]:
    """A bounded, sorted read of marker names under ``repo/root``; never creates the directory."""
    directory = Path(repo) / root
    if not directory.is_dir():
        return {"markers": [], "truncated": False}
    with os.scandir(directory) as entries:
        names = sorted(
            entry.name for entry in entries
            if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False)
        )
    return {"markers": names[:limit], "truncated": len(names) > limit}


def owed_relaunch_candidates(repo: Path | str, *, limit: int) -> dict[str, Any]:
    """A bounded, sorted read of owed marker names; never creates the directory."""
    return _list_marker_names(repo, OWED_RELAUNCH_ROOT, limit)


def _owed_card_moved(repo: Path, card: Any, task_id: str, request_id: str, *also: str) -> str:
    """Why the owed relaunch no longer belongs to the card, or ``""`` when it does."""
    if not isinstance(card, Mapping):
        return "card_absent"
    # The store's own lifecycle projection: claimed, processing, review,
    # blocked, finished and archived cards are all "moved on".
    if task_store.canonical_status(card) != "pending":
        return "card_not_pending"
    if _claimed_by_newer_request(card, request_id, *(name for name in also if name)):
        return "claimed_by_newer_request"
    if executed_auto_return_state(repo, task_id, request_id) != STATE_RELAUNCH_OWED:
        return "rejection_not_latest"
    return ""


# NF-2026-03031: an auto-rework relaunch whose starting reservation was retired
# as orphaned (its owner died before the child existed) left the card pending
# with no callback. The retire pass runs under the registry lock and does no
# task-store I/O, so it only notes the orphan in the task's owed-marker slot;
# the owed-relaunch drain decides, outside that lock, whether it was ours.
ORPHANED_RELAUNCH_SCHEMA_ID = "aiworkhub.validation_auto_rework.orphaned_relaunch.v1"


def note_orphaned_relaunch(
    repo: Path | str, task_id: str, orphaned_request_id: str, *, runner: str, topic: str
) -> bool:
    """Filesystem-only note of a retired orphan for the drain; False when not written.

    Replaces only an older orphan note: an owed relaunch of the task is
    already the drain's work, and the drain settles one marker per task.
    """
    if not task_id or not orphaned_request_id:
        return False
    path = owed_relaunch_path(repo, task_id)
    data = json.dumps(
        {"schema_id": ORPHANED_RELAUNCH_SCHEMA_ID, "task_id": task_id,
         "orphaned_request_id": orphaned_request_id, "runner": runner, "topic": topic},
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o644)
    except FileExistsError:
        # A newer orphan supersedes an older orphan note; an owed marker stays.
        try:
            held = json.loads(path.read_bytes())
        except (OSError, ValueError):
            return False
        if not isinstance(held, dict) or held.get("schema_id") != ORPHANED_RELAUNCH_SCHEMA_ID:
            return False
        _write_owed_marker(repo, json.loads(data))
        return True
    # A torn write reads as marker_unreadable: kept, never dropped.
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return True


def _orphan_to_manager(
    repo: Path, path: Path, task_id: str, request_id: str, orphaned: str, cause: str
) -> dict[str, str]:
    """Hand a pending card whose orphaned relaunch is not relaunched again to the manager.

    The ``launch_failed`` wake is bound to the auto-returned ``request_id``; the
    receipt hands the card over (``relaunch_failed`` is not an owning state).
    """
    receipt: dict[str, Any] = {
        "schema_id": SCHEMA_ID, "reason_code": REASON_CODE, "actor": ACTOR,
        "rework_kind": "mechanical", "request_id": request_id, "state": "relaunch_failed",
        "orphaned_request_id": orphaned,
        "relaunch": {"ok": False, "request_id": orphaned, "error": cause},
    }
    try:
        receipt["manager_woken"] = _wake_relaunch_failed(repo, task_id, request_id, orphaned)
    except Exception as exc:  # noqa: BLE001 -- keep the note so the next drain retries
        return {"state": "kept", "reason": f"wake_failed:{type(exc).__name__}"}
    _record_event(repo, task_id, receipt)
    path.unlink(missing_ok=True)
    return {"state": "dropped", "reason": f"manager_woken:{cause}"}


def _drain_orphaned_relaunch(
    manager: Manager, repo: Path, path: Path, owed: Mapping[str, Any]
) -> dict[str, str]:
    """Settle an orphan note: owe the auto-rework relaunch again, wake, or drop.

    * The latest receipt is an owning ``relaunched`` one whose relaunch is the
      orphan: the relaunch is owed again through :func:`_owe_relaunch` (which
      replaces this note with the standard marker) and drained at once. A
      relaunch that was itself an orphan's replacement is not relaunched a
      second time: the manager is woken instead.
    * No receipt names it, but the newest reject is an auto-return whose
      request has no receipt at all: its owner died inside the launch, before
      the receipt. The launch identity is unknown, so the manager is woken.
    * Otherwise it was not this module's relaunch: the note is dropped.
    Unreadable reject history keeps the note.
    """
    if (
        any(not isinstance(owed.get(name), str) for name in ("task_id", "orphaned_request_id", "runner", "topic"))
        or not owed["task_id"] or not owed["orphaned_request_id"]
        or owed_relaunch_path(repo, owed["task_id"]).name != path.name
    ):
        return {"state": "kept", "reason": "marker_invalid"}
    task_id, orphaned = str(owed["task_id"]), str(owed["orphaned_request_id"])
    card = task_store.get_task(repo, task_id)
    if not isinstance(card, Mapping) or task_store.canonical_status(card) != "pending":
        path.unlink(missing_ok=True)
        return {"state": "dropped", "reason": "card_not_pending" if isinstance(card, Mapping) else "card_absent"}
    receipt = validation_failed_packet._latest_event_payload(repo, task_id, EVENT) or {}
    relaunch = receipt.get("relaunch")
    request_id = str(receipt.get("request_id") or "")
    if (
        request_id
        and receipt.get("state") in AUTO_RETURN_OWNING_STATES
        and isinstance(relaunch, Mapping)
        and str(relaunch.get("request_id") or "") == orphaned
    ):
        if receipt.get("orphaned_request_id"):
            return _orphan_to_manager(repo, path, task_id, request_id, orphaned, "orphaned_again")
        kwargs = {
            "task_id": task_id,
            "runner": str(owed["runner"] or card.get("runner") or ""),
            "topic": str(owed["topic"] or card.get("topic") or ""),
            "adapter_id": str(relaunch.get("adapter_id") or ""),
            "model": str(relaunch.get("model") or ""),
            "owner_prompt": str(_bound_record(card, request_id).get("owner_prompt") or ""),
        }
        owing: dict[str, Any] = {
            "schema_id": SCHEMA_ID, "reason_code": REASON_CODE, "actor": ACTOR,
            "rework_kind": "mechanical", "request_id": request_id, "orphaned_request_id": orphaned,
        }
        if _owe_relaunch(repo, task_id, request_id, kwargs, owing, orphaned)["state"] != STATE_RELAUNCH_OWED:
            return {"state": "dropped", "reason": "owed_marker_unwritable"}  # it woke the manager
        return drain_owed_relaunch(manager, path.name)
    try:
        history = _reject_history(repo, task_id)
    except Exception as exc:  # noqa: BLE001 -- unknown history decides nothing
        return {"state": "kept", "reason": f"reject_history_unreadable:{type(exc).__name__}"}
    newest = history[-1] if history else {}
    rejected = str(newest.get("request_id") or "") if isinstance(newest, Mapping) else ""
    if (
        rejected
        and _HEADER_RE.match(str(newest.get("reason") or "").strip())
        and not executed_auto_return_state(repo, task_id, rejected)
    ):
        return _orphan_to_manager(repo, path, task_id, rejected, orphaned, "orphaned_before_receipt")
    path.unlink(missing_ok=True)
    return {"state": "dropped", "reason": "not_auto_rework_relaunch"}


def drain_owed_relaunch(manager: Manager, marker: str) -> dict[str, str]:
    """Settle one owed marker in a gate-open process (the caller checks the gates).

    Launches the still-pending card once with the recorded identity and
    deletes the marker; a card that moved on drops the marker without a
    launch; a refused launch or an unreadable marker keeps it.
    """
    repo = Path(manager.repo)
    path = repo / OWED_RELAUNCH_ROOT / marker
    if Path(marker).name != marker or not marker.endswith(".json"):
        return {"state": "kept", "reason": "marker_name_invalid"}
    try:
        owed = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"state": "gone", "reason": "marker_absent"}
    except (OSError, ValueError) as exc:
        return {"state": "kept", "reason": f"marker_unreadable:{type(exc).__name__}"}
    if isinstance(owed, Mapping) and owed.get("schema_id") == ORPHANED_RELAUNCH_SCHEMA_ID:
        return _drain_orphaned_relaunch(manager, repo, path, owed)
    if (
        not isinstance(owed, Mapping)
        or owed.get("schema_id") != OWED_RELAUNCH_SCHEMA_ID
        or any(not isinstance(owed.get(name), str) for name in _OWED_FIELDS)
        or not owed["task_id"] or not owed["request_id"]
        or owed_relaunch_path(repo, owed["task_id"]).name != marker
    ):
        return {"state": "kept", "reason": "marker_invalid"}
    task_id, request_id = str(owed["task_id"]), str(owed["request_id"])
    # NF-2026-03031: an orphan's replacement; that orphan is no newer owner.
    orphaned = str(owed.get("orphaned_request_id") or "")
    moved = _owed_card_moved(repo, task_store.get_task(repo, task_id), task_id, request_id, orphaned)
    if moved:
        path.unlink(missing_ok=True)
        return {"state": "dropped", "reason": moved}
    kwargs = {name: str(owed[name]) for name in _OWED_FIELDS if name != "request_id"}
    launch = _relaunch(manager, kwargs)
    summary = _relaunch_summary(launch, kwargs)
    if not summary["ok"]:
        return {"state": "kept", "reason": f"launch_refused:{summary['error'] or 'unnamed'}"[:300]}
    path.unlink(missing_ok=True)
    drained: dict[str, Any] = {
        "schema_id": SCHEMA_ID, "reason_code": REASON_CODE, "actor": ACTOR,
        "rework_kind": "mechanical", "request_id": request_id, "state": "relaunched",
        "owed_relaunch_drained": True, "relaunch": summary,
        "launch_gate": {"pid": os.getpid(), "launch_gates_open": True},
    }
    if orphaned:
        # Bounds the orphan loop: a second orphan of this lap wakes the manager.
        drained["orphaned_request_id"] = orphaned
    _record_event(repo, task_id, drained)
    return {"state": "relaunched", "reason": ""}


def _execute(manager: Manager, event: Mapping[str, Any]) -> dict[str, Any] | None:
    repo = Path(manager.repo)
    task_id = str(event.get("task_id") or "")
    request_id = str(event.get("request_id") or "")
    card = task_store.get_task(repo, task_id)
    record = _current_plan(card, request_id)
    if record is None:
        if isinstance(card, Mapping):
            # A manager hold _decide recorded for this request is the reason; a
            # missing or failed plan stays no_current_plan.
            held = _bound_record(card, request_id)
            hold = str(held.get("cause") or "") if held.get("decision") == DECISION_MANAGER else ""
            declined = relaunch_decision(current_plan=False, hold=hold)
            record_decline(repo, task_id, request_id, declined["reason"])
        return None
    assert isinstance(card, Mapping)
    receipt = _base_receipt(request_id, record)
    if (
        str(card.get("worker_status") or "") != "review"
        or str(card.get("terminal_substatus") or "") not in _RETURN_STATES
    ):
        receipt["state"] = "skipped_card_moved"
        return receipt
    # NF-2026-02986: a base_red_or_flake gate failure takes the same provider-free replay.
    if record.get("decision") in _REPLAY_DECISIONS:
        # NF-2026-03343: a replay starts like a return, so a manager accept of this request wins.
        if _manager_accept_in_flight(repo, request_id, task_id):
            return _defer_to_manager_accept(repo, task_id, receipt)
        return _replay_load_flake(manager, repo, task_id, request_id, record, receipt)
    if record.get("terminal_state") == PROMOTION_CONFLICT_STATE:
        # NF-2026-03309: no command failed, so there is nothing to triage on the base.
        receipt["conflicting_paths"] = list(record.get("conflicting_paths") or [])
        return _return_to_worker(manager, repo, task_id, request_id, event, card, record, receipt)
    # NF-2026-01923: a command that fails identically on the base commit is
    # environment, never the worker's to fix: no reject, no relaunch.
    triage, packet = _base_triage(repo, card, record)
    receipt["base_triage"] = _triage_summary(triage)
    receipt["failing_commands"] = _failing_commands(packet)  # NF-2026-03000: every red row, not just triaged
    if triage["outcome"] == validation_base_triage.BASE_FAILED:
        return _environment_blocked(repo, task_id, request_id, receipt, triage, packet)
    if triage["outcome"] == validation_base_triage.BASE_UNRUNNABLE:
        receipt["base_unrunnable_reason"] = str(triage.get("reason") or "unknown")[:200]
    return _return_to_worker(manager, repo, task_id, request_id, event, card, record, receipt)


def _base_receipt(request_id: str, record: Mapping[str, Any]) -> dict[str, Any]:
    """The receipt both return entries start from."""
    return {
        "schema_id": SCHEMA_ID,
        "reason_code": REASON_CODE,
        "actor": ACTOR,
        "rework_kind": "mechanical",
        "request_id": request_id,
        "signature": record.get("signature"),
        "auto_return": int(record.get("prior_auto_returns") or 0) + 1,
    }


def _defer_to_manager_accept(repo: Path, task_id: str, receipt: dict[str, Any]) -> dict[str, Any]:
    """The deferred receipt a return or a replay answers while a manager accept is in flight.

    NF-2026-02944 / NF-2026-03343: the accept owns the card, so the auto-return
    records the deferral and touches nothing else.
    """
    receipt["state"] = DEFERRED_MANAGER_ACCEPT_IN_FLIGHT
    _record_event(repo, task_id, receipt)
    return receipt


def _return_to_worker(
    manager: Manager, repo: Path, task_id: str, request_id: str, event: Mapping[str, Any],
    card: Mapping[str, Any], record: Mapping[str, Any], receipt: dict[str, Any],
    *, own_accept: bool = False,
) -> dict[str, Any]:
    """Reject the card back to pending, pinned to ``request_id``, and relaunch it (both entries).

    NF-2026-02944: a manager accept (with its correction) of this request that is in
    flight owns the card, so neither a reject nor a relaunch may race it. The
    manager's decision wins. ``own_accept`` (NF-2026-03309): the caller is the
    accept that produced the refusal this return answers; it is over, so it is no
    such accept.
    """
    if not own_accept and _manager_accept_in_flight(repo, request_id, task_id):
        return _defer_to_manager_accept(repo, task_id, receipt)
    reason = str(record.get("reason") or "")
    reject = _reject_pinned(manager, task_id, reason, request_id)
    if _reject_refused(repo, task_id, request_id, receipt, reject, reason):
        return receipt
    receipt["state"] = "rejected_to_pending"
    if "auto_amend_allowed_writes" in record:
        # NF-2026-02682: the card is pending now; widen its scope by the
        # base-green test files before the relaunch reads the contract.
        paths = record.get("auto_amend_allowed_writes")
        amend_error = _auto_amend(repo, task_id, paths)
        if amend_error:
            receipt["state"] = AUTO_SCOPE_AMEND_FAILED
            receipt["error"] = amend_error
            receipt["manager_woken"] = _wake_amend_failed(repo, task_id, request_id)
            _record_event(repo, task_id, receipt)
            return receipt
        receipt["allowed_writes_auto_amended"] = list(paths)
    gates_open = _launch_gates_open()
    # NF-2026-02990: which process ran this step, and what its own gates allowed.
    receipt["launch_gate"] = {"pid": os.getpid(), "launch_gates_open": gates_open}
    launch_kwargs = _relaunch_kwargs(task_id, event, card, record)
    if not gates_open:
        return _owe_relaunch(repo, task_id, request_id, launch_kwargs, receipt)
    receipt["relaunch"] = _relaunch_summary(_relaunch(manager, launch_kwargs), launch_kwargs)
    if receipt["relaunch"]["ok"]:
        receipt["state"] = "relaunched"
    else:
        receipt["state"] = "relaunch_failed"
        try:
            receipt["manager_woken"] = _wake_relaunch_failed(repo, task_id, request_id)
        except Exception:  # noqa: BLE001 -- still record the receipt below
            receipt["manager_woken"] = False
    _record_event(repo, task_id, receipt)
    return receipt


def _request_launch_identity(manager: Manager, request_id: str, task_id: str) -> dict[str, str]:
    """Adapter, model, runner and topic of the newest request event that names all four, else ``{}``."""
    for event in reversed(list(manager._request_events(request_id))):
        if not isinstance(event, Mapping) or str(event.get("task_id") or "") != task_id:
            continue
        found = {name: str(event.get(name) or "").strip() for name in ("adapter_id", "model", "runner", "topic")}
        if all(found[name] for name in ("adapter_id", "runner", "topic")):  # empty model: adapter default
            return found
    return {}


def return_after_accept_conflict(
    manager: Manager, request_id: str, task_id: str, reply: Mapping[str, Any]
) -> dict[str, Any] | None:
    """NF-2026-03309: the automatic return of a refused accept's real merge conflict.

    Called after the refusing ``accept_review`` released its locks (the reply is
    its unchanged refusal). The decision and the execution are the finalizer's own
    (:func:`conflict_decision`, :func:`_return_to_worker`). ``None`` when the card is
    no longer this request's review, or when the manager keeps the card: that hold
    is recorded as a decline row from the closed vocabulary. Otherwise a short
    summary of the receipt, for the accept reply.
    """
    repo = Path(manager.repo)
    card = task_store.get_task(repo, task_id)
    review = card.get("terminal_review") if isinstance(card, Mapping) else None
    evidence = review.get("evidence") if isinstance(review, Mapping) else None
    if (
        not isinstance(card, Mapping)
        or str(card.get("worker_status") or "") != "review"
        or not isinstance(evidence, Mapping)
        or str(evidence.get("request_id") or "") != request_id
    ):
        return None
    identity = _request_launch_identity(manager, request_id, task_id)
    record = conflict_decision(
        repo, task_id, str(reply.get("error") or ""), evidence, _reject_history(repo, task_id),
        adapter_id=identity.get("adapter_id", ""), model=identity.get("model", ""),
    )
    if record.get("decision") != DECISION_AUTO_RETURN:
        record_decline(repo, task_id, request_id, str(record.get("cause") or ""))
        return None
    receipt = _base_receipt(request_id, record)
    receipt["conflicting_paths"] = list(record.get("conflicting_paths") or [])
    try:
        receipt = _return_to_worker(
            manager, repo, task_id, request_id, identity, card, record, receipt, own_accept=True
        )
    except Exception as exc:  # noqa: BLE001 -- the reply still names the failed return
        receipt, _recorded = _record_failed_return(
            repo, task_id, request_id, type(exc).__name__, f"{type(exc).__name__}:{exc}"
        )
    keep = ("state", "auto_return", "conflicting_paths", "relaunch", "error", "manager_woken")
    return {name: receipt[name] for name in keep if name in receipt}


def _record_failed_return(
    repo: Path, task_id: str, request_id: str, error_class: str, error_text: str
) -> tuple[dict[str, Any], bool]:
    """The ``failed`` receipt of a planned return; ``(receipt, recorded)``.

    The one path a crashed return and an exhausted planned-return recovery
    share: wake the manager, then record the durable receipt the review packet
    reads. ``recorded`` is False when the receipt could not be stored.
    """
    receipt: dict[str, Any] = {
        "schema_id": SCHEMA_ID,
        "reason_code": REASON_CODE,
        "actor": ACTOR,
        "request_id": request_id,
        "state": "failed",
        "error": error_text[:300],
    }
    # NF-2026-03343: the same two-lane wake an amend failure uses; it never raises.
    receipt["manager_woken"] = _wake_amend_failed(repo, task_id, request_id)
    # NF-2026-02869: the durable receipt is what the review packet reads, so
    # a crashed auto-return is no longer reported as still scheduled. Only
    # the exception class is stored: a message may carry provider text.
    try:
        _record_event(repo, task_id, {**receipt, "error": error_class})
    except Exception:  # noqa: BLE001 -- never raises into the monitor thread
        return receipt, False
    return receipt, True


def after_finalize(manager: Manager, event: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Carry out a planned auto-return once the finalizer released its lock.

    ``None`` when the terminal event planned none. Never raises: the monitor
    thread that calls this must stay durable, and a failure wakes the manager.
    NF-2026-03233: once it returned or recorded its failure, the request's
    planned-return marker is removed; only process death leaves one behind.
    """
    if not isinstance(event, Mapping) or event.get("state") not in _RETURN_STATES:
        return None
    task_id = str(event.get("task_id") or "")
    request_id = str(event.get("request_id") or "")
    settled = True
    try:
        return _execute(manager, event)
    except Exception as exc:  # noqa: BLE001
        receipt, settled = _record_failed_return(
            Path(manager.repo), task_id, request_id, type(exc).__name__,
            f"{type(exc).__name__}:{exc}",
        )
        return receipt
    finally:
        if settled:
            _settle_planned_return(Path(manager.repo), task_id, request_id)


# NF-2026-03233: ``plan`` runs in the finalizer and ``after_finalize`` in that
# same process, with base triage (minutes) before its first event. A process
# that ends in between left no trace and the card sat in review. The marker
# names the owner process; the reconciler carries the return out once that
# owner is provably dead. One marker per task, in a sibling of the owed dir.
PLANNED_RETURN_ROOT = Path(".aiworkhub") / "runtime" / "planned_returns"
PLANNED_RETURN_SCHEMA_ID = "aiworkhub.validation_auto_rework.planned_return.v1"
PLANNED_RETURN_MAX_ATTEMPTS = 3
_PLANNED_STRING_FIELDS = ("task_id", "request_id", "runner", "topic")


def planned_return_path(repo: Path | str, task_id: str) -> Path:
    """The single planned-return marker of ``task_id`` (a hashed, path-safe name)."""
    return _marker_path(repo, PLANNED_RETURN_ROOT, task_id)


def planned_return_candidates(repo: Path | str, *, limit: int) -> dict[str, Any]:
    """A bounded, sorted read of planned-return marker names; never creates the directory."""
    return _list_marker_names(repo, PLANNED_RETURN_ROOT, limit)


def _read_planned_marker(path: Path) -> dict[str, Any] | None:
    """The marker's mapping, or ``None`` when it is absent, unreadable or not an object."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _note_planned_return(
    repo: Path | str, metadata: Mapping[str, Any], evidence: Mapping[str, Any], record: Mapping[str, Any]
) -> None:
    """Write this finalizer's planned-return marker; best effort, never raises.

    An unwritable marker leaves the plan exactly as it was: the return still
    runs in this process, only the recovery after its death is lost.
    """
    try:
        if record.get("decision") not in _EXECUTED_DECISIONS:
            return
        task_id = str(metadata.get("task_id") or "")
        request_id = str(evidence.get("request_id") or metadata.get("request_id") or "")
        if not task_id or not request_id:
            return
        pid = os.getpid()
        state = str(record.get("terminal_state") or "validation_failed")
        _write_marker_atomic(planned_return_path(repo, task_id), {
            "schema_id": PLANNED_RETURN_SCHEMA_ID,
            "task_id": task_id,
            "request_id": request_id,
            "runner": str(metadata.get("runner") or ""),
            "topic": str(metadata.get("topic") or ""),
            # NF-2026-03309: a non-validation_failed return names its state; a marker without one is validation_failed.
            **({} if state == "validation_failed" else {"state": state}),
            "owner_pid": pid,
            "owner_pid_start_ticks": process_identity._pid_start_ticks(pid),
            "attempts": 0,
        }, ".planned-")
    except Exception:  # noqa: BLE001 -- the plan never depends on its recovery marker
        return


def _settle_planned_return(repo: Path, task_id: str, request_id: str) -> None:
    """Remove ``request_id``'s own marker; never another request's, never raises."""
    try:
        path = planned_return_path(repo, task_id)
        marker = _read_planned_marker(path)
        if marker is not None and str(marker.get("request_id") or "") == request_id:
            path.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 -- a stale marker is dropped by the next drain
        return


def _planned_return_moved(repo: Path, card: Any, task_id: str, request_id: str) -> str:
    """Why the planned return no longer belongs to the card, or ``""`` when it does."""
    if not isinstance(card, Mapping):
        return "card_absent"
    if (
        str(card.get("worker_status") or "") != "review"
        or str(card.get("terminal_substatus") or "") not in _RETURN_STATES
    ):
        return "card_moved"
    # Also covers a newer request: its terminal review carries another request id.
    if _current_plan(card, request_id) is None:
        return "no_current_plan"
    if executed_auto_return_state(repo, task_id, request_id):
        return "receipt_recorded"
    return ""


def drain_planned_return(
    manager: Manager, marker: str, *, start: Callable[[Callable[[], None]], bool] | None = None
) -> dict[str, str]:
    """Settle one planned-return marker whose finalizer may have died.

    An owner that is alive or whose identity cannot be decided is never run a
    second time. A moved card, a request that lost its plan and a recorded
    receipt drop the marker. A dead owner's marker is taken over (this
    process, attempts + 1) and the unchanged ``after_finalize`` runs once;
    after ``PLANNED_RETURN_MAX_ATTEMPTS`` takeovers a ``failed`` receipt and a
    manager wake replace another run. ``start`` hands the slow run to the
    caller's one owned thread (it returns False when that thread is busy);
    ``None`` runs it inline.
    """
    repo = Path(manager.repo)
    path = repo / PLANNED_RETURN_ROOT / marker
    if Path(marker).name != marker or not marker.endswith(".json"):
        return {"state": "kept", "reason": "marker_name_invalid"}
    try:
        owed = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"state": "gone", "reason": "marker_absent"}
    except (OSError, ValueError) as exc:
        return {"state": "kept", "reason": f"marker_unreadable:{type(exc).__name__}"}
    if (
        not isinstance(owed, dict)
        or owed.get("schema_id") != PLANNED_RETURN_SCHEMA_ID
        or any(not isinstance(owed.get(name), str) for name in _PLANNED_STRING_FIELDS)
        or not owed["task_id"] or not owed["request_id"]
        or not isinstance(owed.get("attempts"), int) or isinstance(owed.get("attempts"), bool)
        or planned_return_path(repo, owed["task_id"]).name != marker
    ):
        return {"state": "kept", "reason": "marker_invalid"}
    task_id, request_id = owed["task_id"], owed["request_id"]
    verdict = process_identity._pid_identity_evidence(
        owed.get("owner_pid"), owed.get("owner_pid_start_ticks")
    ).verdict
    if verdict is process_identity.PidIdentityVerdict.MATCH:
        return {"state": "kept", "reason": "owner_alive"}
    if verdict is not process_identity.PidIdentityVerdict.MISMATCH:
        return {"state": "kept", "reason": "owner_unknown"}
    moved = _planned_return_moved(repo, task_store.get_task(repo, task_id), task_id, request_id)
    if moved:
        path.unlink(missing_ok=True)
        return {"state": "dropped", "reason": moved}
    if owed["attempts"] >= PLANNED_RETURN_MAX_ATTEMPTS:
        _, recorded = _record_failed_return(
            repo, task_id, request_id, "PlannedReturnAttemptsExhausted",
            f"planned_return_attempts_exhausted:{owed['attempts']}",
        )
        if not recorded:
            return {"state": "kept", "reason": "failed_receipt_unrecorded"}
        path.unlink(missing_ok=True)
        return {"state": "failed", "reason": "attempts_exhausted"}
    state = owed.get("state")
    event = {
        "state": state if state in _RETURN_STATES else "validation_failed",
        "task_id": task_id, "request_id": request_id,
        "runner": owed["runner"], "topic": owed["topic"],
    }

    def run() -> None:
        pid = os.getpid()
        try:
            _write_marker_atomic(path, {
                **owed, "owner_pid": pid, "owner_pid_start_ticks": process_identity._pid_start_ticks(pid),
                "attempts": owed["attempts"] + 1,
            }, ".planned-")
        except Exception:  # noqa: BLE001 -- not taken over: never run a second time
            return
        after_finalize(manager, event)

    if start is None:
        run()
        return {"state": "ran", "reason": ""}
    if not start(run):
        return {"state": "kept", "reason": "drain_in_flight"}
    return {"state": "started", "reason": ""}
