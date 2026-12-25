"""NF-2026-01021: compact MCP replies for the two heaviest manager reads.

Measured on a hosted manager seat over 3.7 days: ``aiworkhub_review_packet``
(229 calls, avg 13.2 KB, 14.3% of hub reply bytes) and
``aiworkhub_agent_accept_review`` (176 calls, avg 7.8 KB, 6.5%) answered at full
detail every time, and every later turn re-read those bytes from the cache.

Both functions here are pure: they return a NEW dict and never mutate the input.
They are applied only at the MCP reply layer (``server``); every internal caller
(``auto_accept_lane``, ``completion_inbox``, close_card) keeps the full objects.

Fold rules are explicit allow-lists. Only green or advisory evidence folds, and
each folded section is named under ``folded_sections`` as ``{bytes, sha256}`` of
its canonical JSON, so nothing disappears silently; ``detail="full"`` returns it
verbatim. Everything not on a fold list -- the decision section, reviewer
findings and observations with their ids, gate blockers, destructive-diff
checks, in-scope citation drift, changed paths, failed validation rows, and any
section this module does not recognise -- is kept byte-for-byte.
A reply whose ``ok`` is not exactly True (a refusal or an error) is returned
unchanged.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from . import ci_status, completion_inbox

SUMMARY_DETAIL = "summary"
FULL_DETAIL_HINT = 'call again with detail="full" to receive every folded section verbatim'

# Validation rows: only the output tails of a row that passed fold.
_VALIDATION_TAIL_KEYS = ("stdout_tail", "stderr_tail")
# A validation row with any of these pytest outcome counts above zero is red.
_PYTEST_RED_OUTCOMES = ("failed", "error", "errors")
# Quality-gate check rows whose status is exactly this fold; any other status stays.
_GATE_CHECK_GREEN_STATUS = "passed"
# The three nested accept-receipt objects that fold to their id fields.
RECEIPT_FOLD_KEYS = (
    "reviewer_finalization",
    "acceptance_evidence_record",
    "accepted_outcome_receipt",
)
# Non-id keys that survive an id projection when they carry a value: an error
# inside a folded object is never hidden behind a digest.
_PROJECTION_ALERT_KEYS = ("error", "cleanup_error", "warnings")
# The accept receipt's Source Graph daemon status folds to these keys; the two
# error keys survive whatever their type, the rest only as plain scalars.
REFRESH_KEY = "source_graph_refresh"
_REFRESH_ERROR_KEYS = ("error", "last_error")
_REFRESH_KEEP_KEYS = ("ok", "triggered", "status", "queued", "job_id", "reason", *_REFRESH_ERROR_KEYS)


def canonical_bytes(value: Any) -> bytes:
    """The one encoding every folded digest is computed over."""

    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def fold_stub(value: Any) -> dict[str, Any]:
    """``{bytes, sha256}`` of ``value``'s canonical JSON."""

    encoded = canonical_bytes(value)
    return {"bytes": len(encoded), "sha256": hashlib.sha256(encoded).hexdigest()}


def _summary_marker(reply: dict[str, Any], folded: dict[str, dict[str, Any]]) -> dict[str, Any]:
    reply["detail"] = SUMMARY_DETAIL
    reply["folded_sections"] = folded
    reply["folded_detail_hint"] = FULL_DETAIL_HINT
    return reply


# ---------------------------------------------------------------------------
# Review packet
# ---------------------------------------------------------------------------


def _validation_row_green(row: Any) -> bool:
    """True only for a row with returncode exactly 0 and no red pytest evidence."""

    if not isinstance(row, dict):
        return False
    returncode = row.get("returncode")
    if type(returncode) is not int or returncode != 0:
        return False
    outcomes = row.get("pytest_outcomes")
    if outcomes is not None:
        if not isinstance(outcomes, dict):
            return False
        for key in _PYTEST_RED_OUTCOMES:
            count = outcomes.get(key)
            if count is None:
                continue
            if type(count) is not int or count != 0:
                return False
    return not (row.get("pytest_first_failure") or row.get("pytest_failure_digest"))


def _fold_validation_tails(gates: dict[str, Any], folded: dict[str, dict[str, Any]]) -> None:
    rows = gates.get("validation")
    if not isinstance(rows, list):
        return
    for index, row in enumerate(rows):
        if not _validation_row_green(row):
            continue
        tails = {key: row[key] for key in _VALIDATION_TAIL_KEYS if row.get(key)}
        if not tails:
            continue
        for key in tails:
            del row[key]
        row["output_tails_folded"] = True
        folded[f"gates.validation[{index}].output_tails"] = fold_stub(tails)


def _fold_rows_by_status(
    gates: dict[str, Any],
    rows_key: str,
    green_statuses: tuple[str, ...],
    folded: dict[str, dict[str, Any]],
) -> None:
    rows = gates.get(rows_key)
    if not isinstance(rows, list):
        return
    kept: list[Any] = []
    green: list[Any] = []
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("status"), str) and (
            row["status"] in green_statuses
        ):
            green.append(row)
        else:
            kept.append(row)
    if not green:
        return
    gates[rows_key] = kept
    folded[f"gates.{rows_key}.{'|'.join(green_statuses)}"] = {
        **fold_stub(green),
        "rows": len(green),
    }


def _fold_finding_diff_context(packet: dict[str, Any], folded: dict[str, dict[str, Any]]) -> None:
    section = packet.get("finding_diff_context")
    if not isinstance(section, dict) or not section.get("items"):
        return
    folded["finding_diff_context"] = fold_stub(packet.pop("finding_diff_context"))


def _base_ci_green(section: Any) -> bool:
    if not isinstance(section, dict):
        return False
    if section.get("state") != "ok" or section.get("available") is not True:
        return False
    if section.get("warnings") not in ([], None):
        return False
    runs = section.get("runs")
    if not isinstance(runs, list):
        return False
    for run in runs:
        if not isinstance(run, dict):
            return False
        if str(run.get("conclusion") or "") in ci_status.RED_CONCLUSIONS:
            return False
    return True


def _fold_base_ci(packet: dict[str, Any], folded: dict[str, dict[str, Any]]) -> None:
    if _base_ci_green(packet.get("base_ci")):
        folded["base_ci"] = fold_stub(packet.pop("base_ci"))


def _steering_fully_acked(section: Any) -> bool:
    from . import worker_steering

    if not isinstance(section, dict) or section.get("state") != "present":
        return False
    rows = section.get("corrections")
    if not isinstance(rows, list) or not rows:
        return False
    if section.get(worker_steering.STEERING_UNACKNOWLEDGED) or section.get("undelivered"):
        return False
    return all(
        isinstance(row, dict) and row.get("delivered") is True and row.get("acked") is True
        for row in rows
    )


def _fold_steering(packet: dict[str, Any], folded: dict[str, dict[str, Any]]) -> None:
    if _steering_fully_acked(packet.get("steering")):
        folded["steering"] = fold_stub(packet.pop("steering"))


def compact_review_packet(packet: Any) -> Any:
    """Summary view of one review packet; refusals and errors come back unchanged.

    Folds, and only folds: passed validation rows' output tails, passed
    quality-gate check rows, non-blocking out-of-scope citation drift rows,
    finding_diff_context, a non-red base_ci, and a fully acked steering history.
    """

    if not isinstance(packet, dict) or packet.get("ok") is not True:
        return packet
    reply = copy.deepcopy(packet)
    folded: dict[str, dict[str, Any]] = {}
    gates = reply.get("gates")
    if isinstance(gates, dict):
        _fold_validation_tails(gates, folded)
        _fold_rows_by_status(gates, "quality_gate_checks", (_GATE_CHECK_GREEN_STATUS,), folded)
        # gates.citation_drift (in scope) is never folded; the out-of-scope rows
        # the worker cannot fix fold only when their status is non-blocking.
        _fold_rows_by_status(
            gates,
            "citation_drift_outside_scope",
            tuple(completion_inbox._PACKET_NON_BLOCKING_CITATION),
            folded,
        )
    _fold_finding_diff_context(reply, folded)
    _fold_base_ci(reply, folded)
    _fold_steering(reply, folded)
    return _summary_marker(reply, folded)


# ---------------------------------------------------------------------------
# Accept receipt
# ---------------------------------------------------------------------------


def _is_id_key(key: str) -> bool:
    return key == "id" or key.endswith(("_id", "_ids", "sha256"))


def _is_plain(value: Any) -> bool:
    if value is None or isinstance(value, (str, int, float, bool)):
        return True
    return isinstance(value, list) and all(
        item is None or isinstance(item, (str, int, float, bool)) for item in value
    )


def _id_projection(value: Any) -> Any:
    """The id fields of a folded receipt object (and any non-empty error in it).

    An error is kept whatever its shape, and a scalar is already its own
    projection: neither may read as an empty object.
    """

    if isinstance(value, list):
        return [_id_projection(item) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: item
        for key, item in value.items()
        if isinstance(key, str)
        and (
            (key in _PROJECTION_ALERT_KEYS and item)
            or (_is_id_key(key) and _is_plain(item))
        )
    }


def _refresh_projection(value: dict[str, Any]) -> dict[str, Any]:
    """The scalar status keys of a Source Graph refresh status, and any error whole."""

    return {
        key: value[key]
        for key in _REFRESH_KEEP_KEYS
        if key in value
        and (key in _REFRESH_ERROR_KEYS or value[key] is None or isinstance(value[key], (str, int, float, bool)))
    }


def compact_accept_receipt(receipt: Any) -> Any:
    """Summary view of a successful accept receipt; anything else is unchanged.

    Folds reviewer_finalization, acceptance_evidence_record and
    accepted_outcome_receipt to their id fields, and a dict source_graph_refresh
    (a whole daemon status) to its plain scalar keys ok, triggered, status,
    queued, job_id, reason plus error/last_error verbatim; ``detail=full`` reads
    it whole.  Every other key -- ok, schema_id, status, card identity,
    promoted_paths, commit, needfix_closure, learning keys, warnings, phase
    seconds, the card view -- stays verbatim.
    """

    if not isinstance(receipt, dict) or receipt.get("ok") is not True:
        return receipt
    reply = copy.deepcopy(receipt)
    folded: dict[str, dict[str, Any]] = {}
    for key in RECEIPT_FOLD_KEYS:
        value = reply.get(key)
        if not isinstance(value, (dict, list)):
            continue
        folded[key] = fold_stub(value)
        reply[key] = _id_projection(value)
    refresh = reply.get(REFRESH_KEY)
    if isinstance(refresh, dict):
        folded[REFRESH_KEY] = fold_stub(refresh)
        reply[REFRESH_KEY] = _refresh_projection(refresh)
    return _summary_marker(reply, folded)
