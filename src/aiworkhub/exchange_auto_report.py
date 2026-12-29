"""A hub reports its own repeated AIWorkHub tool failures to the Exchange server.

A problem reaches the server only when a model calls the push tool, so a tool that fails
again and again stayed unknown. ``run`` reads the failed rows of the call meter
(``mcp_call_meter``: tool and a bounded error identifier, never an argument, a result, a
path or the token), groups them by (tool, error) and sends each group of at least
``MIN_OCCURRENCES`` as one ``exchange_client.push_report`` -- no model call.

* State: ``.aiworkhub/runtime/exchange/auto_report.json`` = ``{window_end, pending}``. The
  first run looks back 24 hours. The window is ``[window_end, now)``, at most 7 days, so
  windows never overlap and no call is counted twice. Less than 24 hours after
  ``window_end`` with nothing pending, ``run`` returns without reading the meter.
* ``conditions`` hold only the error identifier, which is the same on every hub, so one
  failure on two hubs is one problem with two reports on the server.
* The new window end and the unsent reports are written before the first push; each sent
  or permanently refused report (invalid, private name) leaves ``pending`` at once, any
  other refusal -- a hub that cannot be reached included -- stops the run and leaves the
  rest for the next one. At most ``MAX_PENDING`` stay pending, the oldest dropped.
* Exchange off, or metering off: nothing is read, written or sent. A state file that is a
  link, a directory or unreadable is left alone; one that is oversized or corrupt reads
  as empty. ``run`` returns counts only and never raises.

Pending reports are rebuilt from validated numbers and identifiers on every load, so a
state file edited by hand cannot carry other text to the server.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import exchange_client, mcp_call_meter

__all__ = ["run"]

STATE_NAME = "auto_report.json"
KIND = "tool_error"
# The first window looks back this far; a window starts at least this long after the last.
INTERVAL = timedelta(hours=24)
MAX_WINDOW = timedelta(days=7)
MIN_OCCURRENCES = 5
MAX_GROUPS = 10
MAX_PENDING = 50
# 50 pending reports of about 600 bytes each.
MAX_STATE_BYTES = 256 * 1024
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_TOOL_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_PERMANENT_REFUSALS = frozenset({"exchange_report_invalid", "private_name_refused"})
_MAX_MEASURED = 1e9


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_MEASURED:
        return None
    return value


def _seconds(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or not 0 <= value <= _MAX_MEASURED:
        return None
    return value


def _report(tool: str, error: str, occurrences: int, window_seconds: Any, lost_seconds: Any) -> dict[str, Any]:
    named = error != mcp_call_meter.UNNAMED_ERROR
    return {
        "title": f"{tool} fails with {error}" if named else f"{tool} fails and its reply does not name the error",
        "tool": tool,
        "kind": KIND,
        "severity": "medium",
        "conditions": {"error": error},
        "measured": {
            "occurrences": occurrences,
            "window_seconds": window_seconds,
            "lost_seconds": lost_seconds,
            "lost_tokens": 0,
        },
    }


def _rebuild(item: Any) -> dict[str, Any] | None:
    """A pending report read back from the state file, rebuilt from validated parts."""

    if not isinstance(item, dict):
        return None
    conditions, measured = item.get("conditions"), item.get("measured")
    if not isinstance(conditions, dict) or not isinstance(measured, dict):
        return None
    tool, error = item.get("tool"), conditions.get("error")
    if not isinstance(tool, str) or _TOOL_RE.fullmatch(tool) is None:
        return None
    if mcp_call_meter.error_name(error) != error:
        return None
    occurrences = _count(measured.get("occurrences"))
    window_seconds, lost_seconds = _seconds(measured.get("window_seconds")), _seconds(measured.get("lost_seconds"))
    if occurrences is None or window_seconds is None or lost_seconds is None:
        return None
    return _report(tool, error, occurrences, window_seconds, lost_seconds)


def _read_state(directory: Path) -> dict[str, Any] | None:
    """The state, ``{}`` when absent or unusable content; None when it must be left alone
    (a link, a directory, an I/O error)."""

    try:
        raw = exchange_client._read_capped(directory / STATE_NAME, MAX_STATE_BYTES)
    except FileNotFoundError:
        return {}
    except (exchange_client._NotAFile, OSError):
        return None
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, RecursionError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(directory: Path, window_end: datetime | None, pending: list[dict[str, Any]]) -> bool:
    state = {"window_end": None if window_end is None else window_end.strftime(_TIME_FORMAT), "pending": pending}
    try:
        exchange_client._write_atomic(directory / STATE_NAME, exchange_client._json_bytes(state))
    except (OSError, UnicodeEncodeError, RecursionError, ValueError, TypeError):
        return False
    return True


def _collect(meter: Path, start: datetime, end: datetime) -> list[dict[str, Any]] | None:
    """The reports of the window, or None when there is no meter file or it cannot be read."""

    if not any(file.is_file() for file in mcp_call_meter.meter_files(meter)):
        return None
    groups: dict[tuple[str, str], list[int]] = {}
    try:
        for tool, error, millis in mcp_call_meter.failed_rows(meter, start, end):
            if _TOOL_RE.fullmatch(tool) is None:
                continue
            slot = groups.setdefault((tool, error), [0, 0])
            slot[0] += 1
            slot[1] += millis
    except (OSError, ValueError):
        return None
    kept = sorted(((key, slot) for key, slot in groups.items() if slot[0] >= MIN_OCCURRENCES), key=lambda item: (-item[1][0], item[0]))
    window_seconds = int((end - start).total_seconds())
    return [
        _report(tool, error, slot[0], window_seconds, round(slot[1] / 1000, 3))
        for (tool, error), slot in kept[:MAX_GROUPS]
    ]


def _aware(now: datetime | None) -> datetime:
    """``now`` in UTC without sub-second parts, so a window end round-trips exactly."""

    moment = now if now is not None else datetime.now(timezone.utc)
    moment = moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)
    return moment.replace(microsecond=0)


def _run(root: Path, now: datetime | None, counts: dict[str, int]) -> None:
    meter = mcp_call_meter.meter_path(root)
    if meter is None:
        return
    if not isinstance(exchange_client.load_config(root), exchange_client.ExchangeConfig):
        return
    end = _aware(now)
    try:
        directory = exchange_client._contained_dir(root, exchange_client.EXCHANGE_PARTS, create=False)
    except OSError:
        return
    if directory is None:
        return
    state = _read_state(directory)
    if state is None:
        return
    window_end = mcp_call_meter._parse_ts(state.get("window_end"))
    pending = [report for report in map(_rebuild, state.get("pending") if isinstance(state.get("pending"), list) else []) if report]
    pending = pending[-MAX_PENDING:]
    if (window_end is None or end - window_end >= INTERVAL) and (
        reports := _collect(meter, max(window_end or end - INTERVAL, end - MAX_WINDOW), end)
    ) is not None:
        pending = (pending + reports)[-MAX_PENDING:]
        window_end = end
        # Before the first push: a run that stops half way never counts a call twice.
        if not _write_state(directory, window_end, pending):
            return
        counts["problems"] = len(reports)
    while pending:
        reply = exchange_client.push_report(root, pending[0])
        if reply.get("ok") is True:
            counts["sent"] += 1
        elif reply.get("error") in _PERMANENT_REFUSALS:
            counts["refused"] += 1
        else:
            break  # unreachable hub or any other refusal: the rest waits for the next run
        del pending[0]
        _write_state(directory, window_end, pending)
    counts["pending"] = len(pending)


def run(repo: str | Path, now: datetime | None = None) -> dict[str, int]:
    """Report the window's repeated tool failures; counts only, never raises.

    ``{problems, sent, refused, pending}``: groups found in this window, reports the
    server took, reports it permanently refused, and reports still waiting.
    """

    counts = {"problems": 0, "sent": 0, "refused": 0, "pending": 0}
    try:
        _run(Path(repo), now, counts)
    except Exception:  # noqa: BLE001 - a report fault never reaches the sync thread
        pass
    return counts
