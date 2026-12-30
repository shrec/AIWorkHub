"""Per-MCP-tool call meter (NF-2026-01074).

One JSON row per ``tools/call`` is appended to a bounded rotating file under
``.aiworkhub/runtime/mcp_call_meter/``: tool name, surface, ok/error and
duration; a failed call's row also carries ``error``, one bounded identifier (letters,
digits and underscores, 3..64 characters, or ``unnamed``). Argument and result values
are still never recorded, only that identifier. Recording is
append-only and best effort: ``record_call`` never raises and never waits on
another thread, so a metering fault cannot fail or slow a tool call. Both MCP
backends in ``server.py`` (the stdlib stdio one and the SDK one) call it.

``scripts/mcp_tool_inventory.py`` reads the same files through
``read_call_counts``; a tool's count is ``None`` only while the meter has not
started (no first-day marker and no retained row).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Iterable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA_ID = "aiworkhub.mcp_call_meter.v1"
METER_PATH_ENV = "AIWORKHUB_MCP_CALL_METER_PATH"
METER_SWITCH_ENV = "AIWORKHUB_MCP_CALL_METER"
METER_REL = Path(".aiworkhub") / "runtime" / "mcp_call_meter" / "calls.jsonl"
MARKER_SUFFIX = ".started"
WINDOW_DAYS = 30
# Bounded storage: the live file rotates past MAX_FILE_BYTES and at most
# ROTATED_FILES older files are kept (about MAX_FILE_BYTES * (1 + ROTATED_FILES)).
MAX_FILE_BYTES = 8 * 1024 * 1024
ROTATED_FILES = 3
READ_MAX_BYTES = MAX_FILE_BYTES * (1 + ROTATED_FILES)
_MAX_NAME_CHARS = 160
_OFF_VALUES = frozenset({"0", "off", "false", "no"})
# A failed row's ``error``: this shape alone, never free text.
UNNAMED_ERROR = "unnamed"
_ERROR_RE = re.compile(r"[A-Za-z0-9_]{3,64}")
_LEADING_NAME_RE = re.compile(r"[A-Za-z0-9_]+")
_FAILED_MARK = '"ok":false'
# A rotated file whose mtime is older than a window's start holds no row of it.
_MTIME_SLACK_SECONDS = 2.0

_ROTATE_LOCK = threading.Lock()
_MARKED: list[str] = []  # the one marker path this process already ensured


def meter_path(repo: Path | None = None) -> Path | None:
    """The live meter file, or ``None`` when metering is off.

    ``AIWORKHUB_MCP_CALL_METER=0`` turns it off. Inside pytest, metering stays
    off unless ``AIWORKHUB_MCP_CALL_METER_PATH`` names a file explicitly, so a
    test run never writes into the real repository's runtime directory.
    """
    if os.environ.get(METER_SWITCH_ENV, "").strip().lower() in _OFF_VALUES:
        return None
    explicit = os.environ.get(METER_PATH_ENV, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    if repo is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    if repo is None:
        from .core import repo_root

        repo = repo_root()
    return Path(repo) / METER_REL


def result_ok(result: Any) -> bool:
    """A tool result is an error when it is a mapping carrying ``ok: false``."""
    return not (isinstance(result, dict) and result.get("ok") is False)


def error_name(value: Any) -> str:
    """``value`` when it is a bounded identifier (3..64 of letters, digits, ``_``), else ``unnamed``."""
    return value if isinstance(value, str) and _ERROR_RE.fullmatch(value) else UNNAMED_ERROR


def result_error(result: Any) -> str | None:
    """``None`` for a successful result, else the failure's bounded identifier.

    The first string of ``error``, ``reason``, ``code``, ``blocked_reason``, ``outcome.error``,
    a ``stderr`` that starts with a code, and ``status`` is cut at its first
    character outside letters, digits and ``_`` (so ``"code: free text"`` stores ``code``);
    it is kept only when 3..64 characters starting with a lowercase letter, else ``unnamed``.
    """
    if result_ok(result):
        return None
    outcome = result.get("outcome")
    stderr = result.get("stderr")
    lead = _LEADING_NAME_RE.match(stderr) if isinstance(stderr, str) else None
    for value in (
        result.get("error"),
        result.get("reason"),
        result.get("code"),
        result.get("blocked_reason") or None,
        (outcome.get("error") or None) if isinstance(outcome, dict) else None,
        # stderr is often free text: only a word with "_" in it is a refusal code.
        stderr if lead and "_" in lead.group(0) else None,
        result.get("status"),
    ):
        if isinstance(value, str):
            lead = _LEADING_NAME_RE.match(value)
            name = lead.group(0) if lead else ""
            return error_name(name) if name[:1].islower() else UNNAMED_ERROR
    return UNNAMED_ERROR


def _rotated(path: Path, index: int) -> Path:
    return path.with_name(f"{path.name}.{index}")


def meter_files(path: Path) -> list[Path]:
    """The rotated files and the live one, oldest first; a listed file may not exist."""
    return [_rotated(path, index) for index in range(ROTATED_FILES, 0, -1)] + [path]


def _marker(path: Path) -> Path:
    return path.with_name(path.name + MARKER_SUFFIX)


def _ensure_marker(path: Path, day: str) -> None:
    """Record the meter's first day once; it survives rotation of old rows."""
    key = str(path)
    if _MARKED and _MARKED[0] == key:
        return
    marker = _marker(path)
    marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        with marker.open("x", encoding="utf-8") as handle:
            handle.write(day + "\n")
    except FileExistsError:
        pass
    _MARKED[:] = [key]


def _rotate(path: Path) -> None:
    if not _ROTATE_LOCK.acquire(blocking=False):
        return
    try:
        # Re-check under the lock: another thread or process may have rotated.
        if path.stat().st_size <= MAX_FILE_BYTES:
            return
        for index in range(ROTATED_FILES - 1, 0, -1):
            source = _rotated(path, index)
            if source.exists():
                os.replace(source, _rotated(path, index + 1))
        os.replace(path, _rotated(path, 1))
    finally:
        _ROTATE_LOCK.release()


def _append(path: Path, line: bytes) -> int:
    """One O_APPEND write; returns the file size after it."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
    try:
        descriptor = os.open(path, flags, 0o644)
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, flags, 0o644)
    try:
        os.write(descriptor, line)
        return os.fstat(descriptor).st_size
    finally:
        os.close(descriptor)


def record_call(
    tool: Any, surface: Any, ok: bool, started: float, *, path: Path | None = None, error: Any = None
) -> None:
    """Append one row for a finished call; never raises, never blocks on a peer.

    ``started`` is the ``time.monotonic()`` reading taken before the tool ran.
    Only the tool name, surface, outcome and duration are written, plus for a failed
    call ``error``: one bounded identifier (``result_error`` or an exception's type name).
    """
    try:
        target = path if path is not None else meter_path()
        if target is None or not isinstance(tool, str) or not tool:
            return
        now = datetime.now(timezone.utc)
        row = {
            "ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tool": tool[:_MAX_NAME_CHARS],
            "surface": str(surface)[:32],
            "ok": bool(ok),
            "duration_ms": max(0, int((time.monotonic() - started) * 1000)),
        }
        if not ok and error is not None:
            row["error"] = error_name(error)
        line = (json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8")
        _ensure_marker(target, now.strftime("%Y-%m-%d"))
        if _append(target, line) > MAX_FILE_BYTES:
            _rotate(target)
    except Exception:  # noqa: BLE001 -- metering never fails or slows a tool call
        return


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _rows(path: Path, budget: list[int]) -> Iterator[str]:
    """Lines of one meter file, oldest first, within the shared byte ``budget``."""
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            budget[0] -= len(line.encode("utf-8"))
            if budget[0] < 0:
                raise OverflowError
            yield line


def read_call_counts(
    path: Path, names: Iterable[str], *, now: datetime | None = None, window_days: int = WINDOW_DAYS
) -> tuple[dict[str, int | None], dict[str, Any]]:
    """Per-tool calls over the window as ``(counts, status)``.

    Counts are ``None`` for every tool only while the meter has not started
    (no first-day marker and no retained row), or when it cannot be read.
    ``status`` names the state, the first day, ``coverage_days`` (how much of
    the window the meter has existed for) and ``retained_since`` (the oldest
    row still on disk), so a zero is never mistaken for a full-window zero.
    """
    now = now or datetime.now(timezone.utc)
    wanted = list(names)
    counts: dict[str, int | None] = {name: None for name in wanted}
    status: dict[str, Any] = {
        "schema_id": SCHEMA_ID,
        "state": "not_started",
        "window_days": window_days,
        "rows_read": 0,
        "rows_malformed": 0,
        "rows_in_window": 0,
        "started_day": None,
        "coverage_days": 0,
        "retained_since": None,
        "truncated": False,
    }
    first_day: datetime | None = None
    try:
        text = _marker(path).read_text(encoding="utf-8").strip()
        first_day = _parse_ts(text) if text else None
    except FileNotFoundError:
        pass
    except OSError as exc:
        status.update(state="unreadable", error=type(exc).__name__)
        return counts, status
    files = meter_files(path)
    known = set(wanted)
    in_window: dict[str, int] = {}
    since = now - timedelta(days=window_days)
    budget = [READ_MAX_BYTES]
    oldest: datetime | None = None
    try:
        for file in files:
            if not file.is_file():
                continue
            for line in _rows(file, budget):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    status["rows_malformed"] += 1
                    continue
                stamp = _parse_ts(row.get("ts")) if isinstance(row, dict) else None
                tool = row.get("tool") if isinstance(row, dict) else None
                if stamp is None or not isinstance(tool, str):
                    status["rows_malformed"] += 1
                    continue
                status["rows_read"] += 1
                oldest = stamp if oldest is None or stamp < oldest else oldest
                if tool in known and since <= stamp <= now:
                    in_window[tool] = in_window.get(tool, 0) + 1
                    status["rows_in_window"] += 1
    except OverflowError:
        status["truncated"] = True
    except OSError as exc:
        status.update(state="unreadable", error=type(exc).__name__)
        return {name: None for name in wanted}, status
    if first_day is None:
        first_day = oldest
    if first_day is None:
        return counts, status
    status["state"] = "read"
    status["started_day"] = first_day.strftime("%Y-%m-%d")
    status["coverage_days"] = max(0, min(window_days, (now - first_day).days + 1))
    status["retained_since"] = oldest.strftime("%Y-%m-%dT%H:%M:%SZ") if oldest else None
    return {name: in_window.get(name, 0) for name in wanted}, status


def failed_rows(path: Path, start: datetime, end: datetime) -> Iterator[tuple[str, str, int]]:
    """``(tool, error, duration_ms)`` of every failed row with ``start <= ts < end``.

    Rotated files then the live one, oldest first, within the byte budget
    ``read_call_counts`` uses. A line without ``"ok":false`` is skipped before it is
    parsed. A failed row without the ``error`` field is skipped: a version before 0.13.62
    wrote it, and nobody can tell what failed. A row with an invalid ``error`` is
    ``unnamed``. A rotated file older than ``start`` is not opened. OSError propagates.
    """
    budget = [READ_MAX_BYTES]
    floor = start.timestamp() - _MTIME_SLACK_SECONDS
    for file in meter_files(path):
        try:
            if not file.is_file() or file.stat().st_mtime < floor:
                continue
            for line in _rows(file, budget):
                if _FAILED_MARK not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("ok") is not False or "error" not in row:
                    continue
                stamp, tool = _parse_ts(row.get("ts")), row.get("tool")
                if stamp is None or not isinstance(tool, str) or not start <= stamp < end:
                    continue
                millis = row.get("duration_ms")
                millis = millis if isinstance(millis, int) and not isinstance(millis, bool) else 0
                yield tool, error_name(row.get("error")), max(0, millis)
        except FileNotFoundError:
            continue  # rotated away between the listing and the open
        except OverflowError:
            return
