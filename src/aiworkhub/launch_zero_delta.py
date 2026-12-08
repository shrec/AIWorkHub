"""In-run zero-delta observation for isolated worker launches."""

from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .agent_tool_instructions import WORKER_MCP_SERVER_NAME
from .worker_workspace import WorkerWorkspace


ZERO_DELTA_NOTICE = "zero_required_output_delta_warning"
RUNTIME_NOTICE_EVENT_KIND = "runtime_notice"
# Stateless review-orchestrator observation copies (no top-level ``state``):
# the task event is the durable record, and readers take them from raw events
# filtered by ``event_type``, never from the latest-per-request projection.
# NF-2026-02412 added the auto-accept and lens-blocked rows, which otherwise
# REPLACED a ``review_ready`` + ``workspace_retained`` row and hid it from GC.
ORCHESTRATOR_ADVISORY_EVENT_TYPES = frozenset({
    "review_orchestrator_wait",
    "review_orchestrator_mechanical_rework",
    "auto_accepted",
    "auto_accept_declined",
    "review_orchestrator_lens_blocked",
})
ZERO_DELTA_ELAPSED_SHARE_ENV = "AIWORKHUB_ZERO_DELTA_ELAPSED_SHARE"
ZERO_DELTA_DEFAULT_ELAPSED_SHARE = 0.5
ZERO_DELTA_MIN_SECONDS = 60.0
ZERO_DELTA_MAX_SECONDS = 600.0
ZERO_DELTA_POLL_SECONDS = 15.0
ZERO_DELTA_ENFORCE_SECONDS_ENV = "AIWORKHUB_ZERO_DELTA_ENFORCE_SECONDS"
ZERO_DELTA_DEFAULT_ENFORCE_SECONDS = 2700.0
ZERO_DELTA_ENFORCE_REASON = "stalled_no_edit"
# NF-2026-02571: a worker waiting inside a heartbeating hub-owned tool call
# (``tool_progress`` with ``heartbeat: true`` naming an ``aiworkhub_worker_*``
# MCP tool, e.g. validation_run) is waiting on the hub, not stalled.
TOOL_PROGRESS_EVENT_TYPE = "tool_progress"
HUB_OWNED_TOOL_PREFIX = "aiworkhub_worker_"
ZERO_DELTA_STREAM_TAIL_BYTES = 65_536


def split_lifecycle_tail(
    events: Iterable[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Split an event list into its last lifecycle row and latest advisory row.

    An advisory ``runtime_notice`` row (see ``RUNTIME_NOTICE_EVENT_KIND``) has
    no ``state`` and carries ``pid`` without ``pid_start_ticks``. Every reader
    that took lifecycle state from ``events[-1]`` must read the last LIFECYCLE
    row instead, or a quiet worker's own notice stops reconciliation forever.
    Stateless review-orchestrator rows (``ORCHESTRATOR_ADVISORY_EVENT_TYPES``)
    are skipped entirely: they are neither the lifecycle tail nor the notice.
    Returns ``({}, None)`` for an empty or notice-only list so every caller's
    ``.get(...)`` stays safe without its own None-guard.
    """

    lifecycle: dict[str, Any] = {}
    advisory: dict[str, Any] | None = None
    for event in events:
        kind = _tail_row_kind(event)
        if kind == "advisory":
            advisory = event
        elif kind == "lifecycle":
            lifecycle = event
    return lifecycle, advisory


def _tail_row_kind(event: dict[str, Any]) -> str:
    """``skip`` (stateless observation), ``advisory`` (runtime notice) or ``lifecycle``."""

    event_type = str(event.get("event_type") or "")
    if event_type in ORCHESTRATOR_ADVISORY_EVENT_TYPES:
        return "skip"
    if str(event.get("event_kind") or "") == RUNTIME_NOTICE_EVENT_KIND:
        return "advisory"
    return "lifecycle"


def stated_lifecycle_tail(
    events: Iterable[dict[str, Any]],
) -> tuple[dict[str, Any], str]:
    """``split_lifecycle_tail``'s lifecycle row, with a state whenever one exists.

    NF-2026-02358: a lifecycle tail can end in a row that carries no ``state``
    (a small delta row), and a status reader that took ``state`` from it
    reported ``null``. The tail row stays authoritative for every other field;
    only a missing/blank ``state`` is filled from the LAST lifecycle row that
    has one. Returns ``(row, source)`` where source is ``lifecycle_tail``,
    ``last_stated_lifecycle_row`` or ``absent`` (no lifecycle row has a state;
    the caller must derive one from elsewhere, never report null).
    """

    rows = list(events)
    tail, _advisory = split_lifecycle_tail(rows)
    if str(tail.get("state") or "").strip():
        return tail, "lifecycle_tail"
    for event in reversed(rows):
        if _tail_row_kind(event) != "lifecycle":
            continue
        state = str(event.get("state") or "").strip()
        if state:
            return {**tail, "state": state}, "last_stated_lifecycle_row"
    return tail, "absent"


def zero_delta_elapsed_share() -> float:
    raw = os.environ.get(ZERO_DELTA_ELAPSED_SHARE_ENV)
    if raw is None or not str(raw).strip():
        return ZERO_DELTA_DEFAULT_ELAPSED_SHARE
    try:
        share = float(str(raw).strip())
    except ValueError:
        return ZERO_DELTA_DEFAULT_ELAPSED_SHARE
    if not 0.0 < share <= 1.0:
        return ZERO_DELTA_DEFAULT_ELAPSED_SHARE
    return share


def zero_delta_notice_after_seconds(timeout_seconds: Any) -> float:
    try:
        ceiling = float(int(timeout_seconds))
    except (TypeError, ValueError):
        ceiling = 0.0
    scaled = max(0.0, ceiling) * zero_delta_elapsed_share()
    return min(ZERO_DELTA_MAX_SECONDS, max(ZERO_DELTA_MIN_SECONDS, scaled))


def zero_delta_enforce_after_seconds(timeout_seconds: Any) -> float:
    notice_after = zero_delta_notice_after_seconds(timeout_seconds)
    raw = os.environ.get(ZERO_DELTA_ENFORCE_SECONDS_ENV)
    configured = ZERO_DELTA_DEFAULT_ENFORCE_SECONDS
    if raw is not None and str(raw).strip():
        try:
            value = float(str(raw).strip())
        except ValueError:
            value = 0.0
        if math.isfinite(value) and value > 0.0:
            configured = value
    return max(notice_after, configured)


def changed_allowed_write_paths(workspace: WorkerWorkspace) -> list[str]:
    """Name allowed-write paths already differing from their baseline."""

    changed: list[str] = []
    for raw in workspace.allowed_writes:
        pattern = str(raw or "").strip().replace("\\", "/")
        if not pattern:
            continue
        if any(ch in pattern for ch in "*?["):
            matches = sorted(workspace.path.glob(pattern))
        else:
            candidate = workspace.path / pattern
            matches = [candidate] if candidate.exists() else []
        if not matches:
            if workspace.workspace_baseline.get(pattern) is not None:
                changed.append(pattern)
            continue
        for path in matches:
            try:
                relative = path.relative_to(workspace.path).as_posix()
            except ValueError:
                continue
            try:
                if path.is_symlink() or not path.is_file():
                    changed.append(relative)
                    continue
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                current = f"file:{path.stat().st_mode & 0o777:o}:{digest}"
            except OSError:
                changed.append(relative)
                continue
            baseline = workspace.workspace_baseline.get(relative)
            if baseline is None or baseline not in {digest, current}:
                changed.append(relative)
    return sorted(set(changed))


@dataclass(frozen=True)
class ZeroDeltaTripwire:
    settled: bool
    notice: dict[str, Any] | None = None
    enforce: bool = False


def evaluate_zero_delta_tripwire(
    *,
    workspace: WorkerWorkspace,
    elapsed_seconds: float,
    timeout_seconds: Any,
    required_outputs: Iterable[str] = (),
    read_only: bool = False,
    allow_unchanged_required_outputs: Iterable[str] = (),
    notice_emitted: bool = False,
    excluded_seconds: Any = 0.0,
    in_flight_tool: str | None = None,
) -> ZeroDeltaTripwire:
    """Decide notice/enforce on the run's stall clock, not its wall clock.

    NF-2026-02571: ``excluded_seconds`` (see ``InFlightToolClock``) is the time
    the worker spent waiting inside a heartbeating hub-owned tool call; it is
    subtracted before both thresholds, so such a wait extends the deadline by
    exactly its own length. With nothing excluded the decision is unchanged.
    """

    allowed_writes = [
        str(value) for value in workspace.allowed_writes if str(value or "").strip()
    ]
    if read_only or not allowed_writes:
        return ZeroDeltaTripwire(settled=True)
    if [str(value) for value in allow_unchanged_required_outputs]:
        return ZeroDeltaTripwire(settled=True)
    if changed_allowed_write_paths(workspace):
        return ZeroDeltaTripwire(settled=True)
    notice_after = zero_delta_notice_after_seconds(timeout_seconds)
    elapsed = float(elapsed_seconds)
    excluded = _bounded_excluded_seconds(excluded_seconds, elapsed)
    stalled = elapsed - excluded
    if stalled < notice_after:
        return ZeroDeltaTripwire(settled=False)
    enforce_after = zero_delta_enforce_after_seconds(timeout_seconds)
    if notice_emitted and stalled < enforce_after:
        return ZeroDeltaTripwire(settled=False)
    enforce = notice_emitted
    try:
        ceiling = float(int(timeout_seconds))
    except (TypeError, ValueError):
        ceiling = 0.0
    notice: dict[str, Any] = {
        "notice": ZERO_DELTA_NOTICE,
        "elapsed_seconds": round(elapsed, 3),
        "elapsed_share": round(elapsed / ceiling, 4) if ceiling > 0 else None,
        "notice_after_seconds": round(notice_after, 3),
        "enforce_after_seconds": round(enforce_after, 3),
        "timeout_seconds": int(ceiling),
        "required_outputs": [str(value) for value in required_outputs],
        "allowed_writes": allowed_writes,
        "changed_allowed_writes": [],
        "enforced": enforce,
        "in_flight_tool": str(in_flight_tool) if in_flight_tool else None,
        "excluded_seconds": round(excluded, 3),
    }
    if enforce:
        notice["reason"] = ZERO_DELTA_ENFORCE_REASON
    return ZeroDeltaTripwire(settled=enforce, notice=notice, enforce=enforce)


def _bounded_excluded_seconds(raw: Any, elapsed: float) -> float:
    """A finite, non-negative exclusion never larger than the wall elapsed."""

    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value) or value <= 0.0:
        return 0.0
    return min(value, max(0.0, elapsed))


@dataclass(frozen=True)
class InFlightTool:
    """The hub-owned tool call a worker stream shows heartbeating at its end."""

    tool_name: str
    tool_use_id: str
    elapsed_seconds: float


def _is_hub_owned_tool(tool_name: str) -> bool:
    """Only the hub's own worker MCP server's tools; a look-alike name never counts."""

    return tool_name.startswith(f"mcp__{WORKER_MCP_SERVER_NAME}__{HUB_OWNED_TOOL_PREFIX}")


def _heartbeat_tool(event: dict[str, Any]) -> InFlightTool | None:
    if event.get("type") != TOOL_PROGRESS_EVENT_TYPE or event.get("heartbeat") is not True:
        return None
    name = str(event.get("tool_name") or "").strip()
    if not name or not _is_hub_owned_tool(name):
        return None
    try:
        elapsed = float(event.get("elapsed_time_seconds", event.get("elapsed_seconds")))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(elapsed) or elapsed < 0.0:
        return None
    return InFlightTool(name, str(event.get("tool_use_id") or ""), elapsed)


def in_flight_hub_tool(stream_tail: bytes) -> InFlightTool | None:
    """The hub-owned tool still heartbeating at the END of a JSONL stream tail.

    Only the last JSON object line decides: a heartbeat followed by any other
    event (the tool result, the next assistant turn) means the call is over.
    A partial first line or non-JSON noise is skipped. A non-hub tool (Bash,
    a provider built-in) never pauses the clock, so a stalled worker cannot
    hide behind its own long-running command.
    """

    for raw_line in reversed(stream_tail.splitlines()):
        line = raw_line.strip()
        if not line.startswith(b"{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            return _heartbeat_tool(event)
    return None


def read_in_flight_hub_tool(
    stream_path: Path, *, max_bytes: int = ZERO_DELTA_STREAM_TAIL_BYTES
) -> InFlightTool | None:
    """Bounded tail read of the provider stream; unreadable means nothing excluded."""

    try:
        with stream_path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - max_bytes))
            tail = handle.read(max_bytes)
    except OSError:
        return None
    return in_flight_hub_tool(tail)


@dataclass(frozen=True)
class InFlightToolClock:
    """Hub-measured seconds a run spent inside heartbeating hub-owned tool calls.

    One timeline of hub ``time.monotonic()`` poll intervals: an interval counts
    only when the SAME call (name and use id) is heartbeating at both ends, and
    then at most ``min(hub interval, heartbeat progress)``. So the total never
    exceeds wall time, parallel or interleaved calls cannot double-count, a
    frozen heartbeat adds nothing, and an interval where the call was not
    visible adds nothing (fails closed). Self-reported elapsed can only cap a
    gain, never grant time beyond the hub-measured interval.
    """

    excluded_seconds: float = 0.0
    current: InFlightTool | None = None
    observed_at: float | None = None  # hub time.monotonic() when ``current`` was read

    @property
    def in_flight_tool(self) -> str | None:
        return self.current.tool_name if self.current is not None else None

    def observe(self, tool: InFlightTool | None, now: float) -> InFlightToolClock:
        gained = 0.0
        prev = self.current
        if (
            prev is not None
            and tool is not None
            and self.observed_at is not None
            and tool.tool_name == prev.tool_name
            and tool.tool_use_id == prev.tool_use_id
        ):
            gained = max(
                0.0,
                min(now - self.observed_at, tool.elapsed_seconds - prev.elapsed_seconds),
            )
        return InFlightToolClock(self.excluded_seconds + gained, tool, now)
