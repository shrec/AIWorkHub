"""NF-2026-02915: heavy evidence fields of the hot request projection.

``ProcessManager._latest_by_request`` is the launcher's hot, cached
replace-fold of the process ledger.  Measured on a 29-segment ledger (11,391
requests) its projection weighed 93.8 MB against the 64 MiB
``_LATEST_EVENT_CACHE_MAX_BYTES`` bound, so ``_cache_bounded_projection``
never retained it and every call was a ~4 s GIL-bound cold rebuild that
starved the MCP server during launch.  The fields below carried most of that
weight (``quality_review_receipt`` alone 44.5 %) and no decision taken on a
hot-projection row reads them: their readers walk the request's own
``events`` (``events_for_requests``) or the task card.  They are therefore
dropped from the cached rows, which keeps the projection bounded by
construction.

A path that re-appends a projected row as a new ledger event would otherwise
silently persist a row without that evidence; it restores the fields from the
one request's full latest row first (``with_heavy_fields``), read through the
key-indexed single-key lookup (``process_event_ledger.latest_event``, ~0.03 s
warm) instead of the full projection.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from . import process_event_ledger

# Dropped from the cached ``_latest_by_request`` rows; the one owner of this
# vocabulary (``process_launcher._LATEST_BY_REQUEST_DROP_FIELDS`` extends it).
HOT_REQUEST_PROJECTION_HEAVY_FIELDS: tuple[str, ...] = (
    "acceptance_evidence_record",
    "learning_commit_owed",
    "needfix_closure",
    "project_context",
    "quality_gate",
    "quality_review_receipt",
    "worker_mcp_gate",
)


def with_heavy_fields(
    path: Path,
    request_id: str,
    row: Mapping[str, Any],
    *,
    skip_event_kinds: tuple[str, ...],
) -> dict[str, Any]:
    """A copy of hot-projection ``row`` with its dropped heavy fields restored.

    The request's full latest row is read with the hot projection's own fold
    options minus the drop list, so it is the same ledger row whenever no
    append landed in between.  The fields are restored only when that row is
    provably the same one (identical ``timestamp``): a newer row's evidence is
    never grafted onto an older snapshot, and the copy is then returned as is.
    """

    restored = dict(row)
    missing = [
        field for field in HOT_REQUEST_PROJECTION_HEAVY_FIELDS if field not in restored
    ]
    if not missing or not request_id:
        return restored
    full = process_event_ledger.latest_event(
        path,
        request_id,
        key_field="request_id",
        skip_event_kinds=skip_event_kinds,
        replace=True,
    )
    if not isinstance(full, dict) or full.get("timestamp") != row.get("timestamp"):
        return restored
    for field in missing:
        if field in full:
            restored[field] = full[field]
    return restored


def pending_review_automation_rows(
    path: Path,
    latest: Mapping[str, Mapping[str, Any]],
    *,
    skip_event_kinds: tuple[str, ...],
) -> dict[str, dict[str, Any]]:
    """The rows ``review_orchestrator.retry_pending_registrations`` acts on.

    It only touches rows whose ``review_automation`` state is ``pending`` and
    re-appends each as ``{**row, ...}``; handing it exactly those rows, each
    with its heavy fields restored, keeps the re-appended rows identical to
    what a full-row projection produced.
    """

    rows: dict[str, dict[str, Any]] = {}
    for request_id, event in latest.items():
        automation = event.get("review_automation")
        if isinstance(automation, dict) and automation.get("state") == "pending":
            rows[request_id] = with_heavy_fields(
                path, str(request_id), event, skip_event_kinds=skip_event_kinds
            )
    return rows
