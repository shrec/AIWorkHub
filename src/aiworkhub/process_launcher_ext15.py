"""Live Output process-row lookup (NF-2026-00734), split out of process_launcher."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .launch_zero_delta import RUNTIME_NOTICE_EVENT_KIND


def latest_process_row_for_task(
    task_id: str,
    repo: Path,
    *,
    max_scan_bytes: int = 8 * 1024 * 1024,
    current_request_id: str = "",
) -> dict[str, Any] | None:
    """Return the most recent merged process-log row for EXACTLY ``task_id``.

    Scans (a bounded tail of) the process event log filtering by ``task_id``
    as each line is parsed -- no row for any other task is ever merged,
    retained, or returned. When ``current_request_id`` is given only that
    request's rows are merged, so a prior attempt is never returned in its
    place. This is the only place that reads ``process_events.jsonl`` for the
    Live Output feature; every stdout/stderr tail read that follows uses only
    the one path pair this row carries.
    """
    from .process_launcher import _process_log_path  # lazy: avoids an import cycle

    path = _process_log_path(repo)
    if not path.is_file():
        return None
    size = path.stat().st_size
    start = max(0, size - max_scan_bytes)
    with path.open("rb") as handle:
        if start:
            handle.seek(start - 1)
            if handle.read(1) != b"\n":
                handle.readline()
        payload = handle.read(max_scan_bytes)

    latest: dict[str, dict[str, Any]] = {}
    for raw_line in payload.splitlines():
        try:
            event = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(event, dict):
            continue
        # Runtime notices (NF-2026-00548) ride the same ledger but are not
        # process rows; merging one here would move the Live Output row's
        # timestamp without any lifecycle change behind it.
        if str(event.get("event_kind") or "") == RUNTIME_NOTICE_EVENT_KIND:
            continue
        if str(event.get("task_id") or "") != task_id:
            continue
        request_id = str(event.get("request_id") or "").strip()
        if not request_id or (current_request_id and request_id != current_request_id):
            continue
        latest[request_id] = {**latest.get(request_id, {}), **event, "request_id": request_id}

    if not latest:
        return None
    rows = sorted(
        latest.values(),
        key=lambda row: str(row.get("timestamp") or row.get("finished_at") or row.get("started_at") or ""),
    )
    return rows[-1]
