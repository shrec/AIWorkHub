"""Claude Code Stop-hook passive capture into the repository Context Graph.

``tool_guard_hook --stop`` runs ``python -m aiworkhub.claude_stop_capture
--repo <root> --transcript <transcript_path> --session-id <session_id>`` as a
bounded child before its block/allow decision.  This entry reads the session's
append-only Claude transcript JSONL from a per-session cursor and hands the
completed final user/assistant messages to :mod:`aiworkhub.context_capture`,
the one Claude projection, with the same exclusions as the Codex adapter: no
reasoning/thinking, tool calls, tool output, commands, approvals, deltas,
sidechain or meta records.  ``context_capture`` redacts every message with
:func:`aiworkhub.vscode_lm_activity.redact_captured_message` as it appends it.

Contract:

* Repository isolation fails closed: a malformed session id or transcript
  path, a record whose ``cwd`` lies outside the repository root, or a message
  record with no ``cwd`` refuses the run and writes no event and no cursor.
  A refusal of a well-formed session (foreign_repository, missing_cwd,
  malformed_record) leaves one refusal log line per session naming the reason
  and the refusing record's byte offset (NF-2026-02898).  Messages of another
  session id are never captured here.
* Context Graph disabled writes nothing.
* The cursor ``.aiworkhub/runtime/context_capture/claude/<session_id>.json``
  holds the last captured uuid (after a full scan window without a message,
  the last uuid scanned past) plus that line's offset as a resume hint, and is
  published by a same-directory temp file and ``platform_io.atomic_replace``.
  A missing, garbled or stale cursor restarts from the beginning, which the
  idempotency keys make safe; it never skips a message.
* One run is bounded by ``MAX_MESSAGES_PER_RUN``, ``MAX_RUN_SECONDS`` and the
  transcript scan cap; the next Stop resumes from the cursor.
* An unreadable transcript or a malformed (non-JSON) record is logged once per
  session and capture stops before it; it is never skipped past.
* NF-2026-02899: a session whose first user message (judged from offset 0) is
  Claude Code's own summarization prompt is no conversation with the manager
  and is never captured; the verdict is kept in the cursor.  A run that
  finished the transcript stamps the cursor with the transcript's size and
  mtime, so a later run over an unchanged transcript reads no byte of it.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator

from . import context_capture, context_graph, feature_settings, platform_io
from .tool_guard_hook import (
    _TRANSCRIPT_CHUNK_BYTES,
    _TRANSCRIPT_SCAN_MAX_BYTES,
    CLAUDE_CAPTURE_RUN_SECONDS,
    claude_capture_dir,
    claude_capture_refusal_path,
    claude_capture_session_name,
    record_claude_capture_failure,
    record_claude_capture_refusal,
)

CURSOR_SCHEMA_ID = "aiworkhub.claude_stop_capture.cursor.v1"
# Per-run bounds: the next Stop resumes from the cursor. The wall-clock bound
# is checked before every message after the first, so one run outlives it by
# at most a single Context Graph append.
MAX_MESSAGES_PER_RUN = 100
# NF-2026-03393: one capture call, and so one write transaction, per this many messages;
# the deadline is checked between batches, so a run outlives it by at most one batch.
CAPTURE_BATCH_MESSAGES = 25
MAX_RUN_SECONDS = CLAUDE_CAPTURE_RUN_SECONDS
MAX_SCAN_BYTES = _TRANSCRIPT_SCAN_MAX_BYTES
# A line longer than this cannot hold a capturable message (content bound plus
# worst-case JSON escaping and record envelope); it is skipped, never parsed.
MAX_RECORD_BYTES = 8 * context_capture.MAX_CAPTURE_CONTENT_BYTES + (64 << 10)
MAX_CURSOR_BYTES = 4096


# --- bounded transcript reading ----------------------------------------------


@dataclass(frozen=True)
class _Line:
    start: int
    end: int
    data: bytes | None  # None: longer than MAX_RECORD_BYTES


@dataclass(frozen=True)
class _Pending:
    record: dict[str, Any]
    uuid: str
    start: int


def _lines(
    handle: BinaryIO, start: int, scan_limit: int, status: dict[str, bool] | None = None
) -> Iterator[_Line]:
    """Complete newline-terminated lines from ``start``, reading <= ``scan_limit`` bytes.

    The chunked read mirrors ``tool_guard_hook.aiworkhub_mcp_loaded``.  A last
    line without its newline is still being written and is never yielded, so
    the cursor can never pass a partial record.  ``status["exhausted"]`` is set
    when the scan cap, not the end of the file, stopped the read.
    """

    handle.seek(start)
    offset = line_start = start
    buffer = bytearray()
    oversize = False
    scanned = 0
    while True:
        if scanned >= scan_limit:
            if status is not None:
                status["exhausted"] = True
            return
        chunk = handle.read(_TRANSCRIPT_CHUNK_BYTES)
        if not chunk:
            return
        scanned += len(chunk)
        position = 0
        while True:
            newline = chunk.find(b"\n", position)
            if not oversize:
                buffer += chunk[position:] if newline < 0 else chunk[position:newline]
                if len(buffer) > MAX_RECORD_BYTES:
                    oversize = True
                    buffer.clear()
            if newline < 0:
                break
            end = offset + newline + 1
            yield _Line(line_start, end, None if oversize else bytes(buffer))
            buffer.clear()
            oversize = False
            line_start = end
            position = newline + 1
        offset += len(chunk)


def _record(data: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(data)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _line_has_uuid(line: _Line, uuid: str) -> bool:
    if line.data is None or uuid.encode("utf-8") not in line.data:
        return False
    record = _record(line.data)
    return record is not None and record.get("uuid") == uuid


def _resume_offset(handle: BinaryIO, cursor: tuple[str, int] | None) -> int:
    """The byte offset just after the cursor's record, or 0 to restart safely."""

    if cursor is None:
        return 0
    uuid, hint = cursor
    for line in _lines(handle, hint, MAX_RECORD_BYTES + _TRANSCRIPT_CHUNK_BYTES):
        if _line_has_uuid(line, uuid):
            return line.end
        break
    for line in _lines(handle, 0, MAX_SCAN_BYTES):
        if _line_has_uuid(line, uuid):
            return line.end
    return 0


def _inside(root: Path, cwd: object) -> bool:
    if not isinstance(cwd, str) or not cwd.strip() or "\x00" in cwd:
        return False
    try:
        candidate = Path(cwd)
        if not candidate.is_absolute():
            return False
        resolved = Path(os.path.normcase(str(candidate.resolve())))
    except (OSError, ValueError, RuntimeError):
        return False
    base = Path(os.path.normcase(str(root)))
    return resolved == base or base in resolved.parents


# A cwd refusal refuses the whole run; a malformed record only stops it there.
CWD_REFUSAL_CAUSES = ("foreign_repository", "missing_cwd")
REFUSAL_CAUSES = (*CWD_REFUSAL_CAUSES, "malformed_record")


def _cwd_refusal(record: dict[str, Any], root: Path) -> str:
    """Why ``record`` breaks repository isolation (a CWD_REFUSAL_CAUSES name), or ""."""

    cwd = record.get("cwd")
    if cwd is not None:
        return "" if _inside(root, cwd) else "foreign_repository"
    return "missing_cwd" if context_capture.extract_claude_completed_message(record) else ""


def _collect(
    handle: BinaryIO, start: int, root: Path, session: str, max_messages: int
) -> tuple[list[_Pending], str, dict[str, int], tuple[str, int] | None, int]:
    """This run's in-repository messages after ``start``, why collection stopped,
    the uuid and offset of the last record it scanned past, and the byte offset
    of the record that refused the run (-1 when no record refused it)."""

    pending: list[_Pending] = []
    passed: tuple[str, int] | None = None
    counts = {"other_session": 0, "oversize": 0}
    status = {"exhausted": False}
    for line in _lines(handle, start, MAX_SCAN_BYTES, status):
        if line.data is None:
            counts["oversize"] += 1
            continue
        if not line.data.strip():
            continue
        record = _record(line.data)
        if record is None:
            return pending, "malformed_record", counts, passed, line.start
        refusal = _cwd_refusal(record, root)
        if refusal:
            return [], refusal, counts, passed, line.start
        uuid = record.get("uuid")
        if isinstance(uuid, str) and 0 < len(uuid) <= 256:
            passed = uuid, line.start
        message = context_capture.extract_claude_completed_message(record)
        if message is None:
            continue
        if message.session_id != session:
            counts["other_session"] += 1
            continue
        pending.append(_Pending(record=record, uuid=message.item_id, start=line.start))
        if len(pending) >= max_messages:
            return pending, "message_bound", counts, passed, -1
    cause = "scan_bound" if status["exhausted"] else "end_of_transcript"
    return pending, cause, counts, passed, -1


def standing_refusal(root: Path, transcript: Path, session: str) -> tuple[str, int] | None:
    """The logged refusal of ``session`` as ``(reason, offset)`` while it still holds.

    Re-judges the one record the refusal log names instead of trusting the log,
    so a refused session costs one record per reconciler run, and one whose
    record is accepted now is captured again. None: no log, or it no longer holds.
    """

    path = claude_capture_refusal_path(root, session)
    if path is None:
        return None
    try:
        with path.open("rb") as handle:
            row = _record(handle.read(MAX_CURSOR_BYTES))
        offset = (row or {}).get("offset")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return None
        with transcript.open("rb") as handle:
            limit = MAX_RECORD_BYTES + _TRANSCRIPT_CHUNK_BYTES
            line = next(_lines(handle, offset, limit), None)
    except OSError:
        return None
    if line is None or line.data is None or not line.data.strip():
        return None
    record = _record(line.data)
    reason = "malformed_record" if record is None else _cwd_refusal(record, root)
    return (reason, offset) if reason else None


def count_session_messages(transcript: Path, session: str) -> tuple[int, bool]:
    """Read-only: distinct capturable messages of ``session``, and whether all were read.

    False means the scan cap stopped the read, so the count is a lower bound.
    Records the capture refuses are counted too: a refused session must show as
    a gap. Raises ``OSError`` when the transcript cannot be read.
    """

    uuids: set[str] = set()
    status = {"exhausted": False}
    with transcript.open("rb") as handle:
        for line in _lines(handle, 0, MAX_SCAN_BYTES, status):
            record = _record(line.data) if line.data else None
            message = context_capture.extract_claude_completed_message(record) if record else None
            if message is not None and message.session_id == session:
                uuids.add(message.item_id)
    return len(uuids), not status["exhausted"]


# --- session kind and recorded cwd (NF-2026-02899) -----------------------------

SESSION_CONVERSATION = "conversation"
SESSION_SUMMARIZATION = "summarization"
SESSION_KINDS = (SESSION_CONVERSATION, SESSION_SUMMARIZATION)
# A head read for the recorded cwd stops here; a transcript that names no cwd
# within it is judged foreign, never captured.
HEAD_SCAN_BYTES = 2 * MAX_RECORD_BYTES


def _session_kind(handle: BinaryIO, session: str) -> str:
    """Judge ``session`` by its first user message, read from offset 0.

    A SESSION_KINDS name, or "" while no user message of it is readable yet (not
    written, behind a malformed record or past the scan cap).  A message that
    quotes the summarization prompt later in a conversation changes nothing.
    """

    for line in _lines(handle, 0, MAX_SCAN_BYTES):
        if line.data is None or not line.data.strip():
            continue
        record = _record(line.data)
        if record is None:
            return ""
        message = context_capture.extract_claude_completed_message(record)
        if message is None or message.session_id != session or message.role != "user":
            continue
        if context_graph.is_claude_summarization_prompt(message.content):
            return SESSION_SUMMARIZATION
        return SESSION_CONVERSATION
    return ""


def is_summarization_transcript(transcript: Path, session: str) -> bool:
    """Read-only: whether ``session`` opens with Claude Code's summarization prompt.

    Raises ``OSError`` when the transcript cannot be read.
    """

    with transcript.open("rb") as handle:
        return _session_kind(handle, session) == SESSION_SUMMARIZATION


def transcript_cwd_inside(root: Path, transcript: Path) -> bool:
    """Read-only: whether the first record of ``transcript`` naming a cwd names one in ``root``.

    False when that cwd lies outside, a record before it is malformed, or no
    record within ``HEAD_SCAN_BYTES`` names one.  Raises ``OSError`` when the
    transcript cannot be read.  Capture still judges every record's cwd itself.
    """

    with transcript.open("rb") as handle:
        for line in _lines(handle, 0, HEAD_SCAN_BYTES):
            if line.data is None or not line.data.strip():
                continue
            record = _record(line.data)
            if record is None:
                return False
            if "cwd" in record:
                return _inside(root, record.get("cwd"))
    return False


# --- cursor ------------------------------------------------------------------


def cursor_path(repo: Path | str, session_id: object) -> Path | None:
    """The cursor file of ``session_id`` in ``repo``; None for a malformed id."""

    name = claude_capture_session_name(session_id)
    return claude_capture_dir(repo) / f"{name}.json" if name else None


@dataclass(frozen=True)
class _Cursor:
    uuid: str  # "" only in a summarization session's cursor
    offset: int
    kind: str = ""  # a SESSION_KINDS name once judged
    stamp: tuple[int, int] | None = None  # (size, mtime_ns) when a run finished the transcript

    @property
    def position(self) -> tuple[str, int] | None:
        return (self.uuid, self.offset) if self.uuid else None


def _int_field(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else -1


def _load_cursor(path: Path, session: str) -> _Cursor | None:
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_CURSOR_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_CURSOR_BYTES:
        return None
    value = _record(raw)
    if value is None or value.get("schema_id") != CURSOR_SCHEMA_ID:
        return None
    uuid, offset, kind = value.get("uuid"), _int_field(value.get("offset")), value.get("kind", "")
    if value.get("session_id") != session or not isinstance(uuid, str) or offset < 0:
        return None
    size, mtime_ns = _int_field(value.get("transcript_bytes")), _int_field(value.get("transcript_mtime_ns"))
    stamp = (size, mtime_ns) if size >= 0 and mtime_ns >= 0 else None
    # No uuid: a summarization verdict, or a finished transcript without one yet.
    if kind not in ("", *SESSION_KINDS) or (not uuid and kind != SESSION_SUMMARIZATION and not stamp):
        return None
    return _Cursor(uuid, offset, kind, stamp)


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    """Publish ``value`` at ``path`` by a same-directory temp file and atomic replace."""

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, sort_keys=True).encode("utf-8")
    descriptor, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
        platform_io.atomic_replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _write_cursor(
    path: Path,
    session: str,
    uuid: str,
    offset: int,
    kind: str = "",
    stamp: tuple[int, int] | None = None,
) -> None:
    """Publish the cursor; ``stamp`` only when this run finished the transcript."""

    value: dict[str, Any] = {
        "schema_id": CURSOR_SCHEMA_ID, "session_id": session, "uuid": uuid, "offset": offset,
    }
    if kind:
        value["kind"] = kind
    if stamp is not None:
        value["transcript_bytes"], value["transcript_mtime_ns"] = stamp
    write_json_atomic(path, value)


# --- entry -------------------------------------------------------------------


def _result(state: str, reason: str = "", **fields: Any) -> dict[str, Any]:
    return {
        "ok": state not in ("refused", "failed"),
        "provider": "claude",
        "state": state,
        "reason": reason,
        "captured": 0,
        "idempotent": 0,
        "skipped": 0,
        **fields,
    }


def _repo_root(repo: object) -> Path | None:
    if not isinstance(repo, (str, Path)) or not str(repo).strip() or "\x00" in str(repo):
        return None
    try:
        candidate = Path(repo)
        if not candidate.is_absolute():
            return None
        root = candidate.resolve()
        if not root.is_dir() or not (root / ".aiworkhub").is_dir():
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    return root


def _transcript(path: object) -> Path | None:
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        return None
    try:
        candidate = Path(os.path.expanduser(path))
        if not candidate.is_absolute() or candidate.suffix.lower() != ".jsonl":
            return None
        resolved = candidate.resolve()
        if not resolved.is_file():
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    return resolved


def _capture_items(root: Path, items: list[_Pending]) -> dict[str, Any] | None:
    """One ``capture_claude_records`` call over ``items``; its summary, or None when it failed.

    A failed call stored nothing of the batch (one write transaction), so the caller repeats
    it one message at a time; the idempotency keys make any repeat harmless.
    """
    try:
        summary = context_capture.capture_claude_records(root, [item.record for item in items])
    except (context_graph.ContextGraphError, sqlite3.Error):
        return None
    if not summary.get("ok") or summary.get("seen") != len(items):
        return None
    return summary


def capture_transcript(
    repo: Path | str,
    transcript_path: str,
    session_id: str,
    *,
    max_messages: int = MAX_MESSAGES_PER_RUN,
    max_seconds: float = MAX_RUN_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    advance_past_tail: bool = False,
) -> dict[str, Any]:
    """Capture this run's bounded slice of a Claude transcript; return named counts.

    ``advance_past_tail`` (the reconciler's mode, NF-2026-02898): when the run
    reached the end of the transcript with every collected message stored, the
    cursor moves to the last record scanned past, so a later run reads only
    bytes appended after it instead of rescanning a message-free tail.
    """

    started = clock()
    session = claude_capture_session_name(session_id)
    if not session or not context_graph.is_valid_token(session):
        return _result("refused", "malformed_session_id")
    root = _repo_root(repo)
    if root is None:
        return _result("refused", "repository_unavailable")
    transcript = _transcript(transcript_path)
    if transcript is None:
        return _result("refused", "malformed_transcript_path")
    if not feature_settings.enabled(root, "context_graph"):
        return _result("disabled", "context_graph_disabled")

    cursor_file = claude_capture_dir(root) / f"{session}.json"
    cursor = _load_cursor(cursor_file, session)
    pending: list[_Pending] = []
    passed: tuple[str, int] | None = None
    counts: dict[str, int] = {}
    stop_cause, refused_at = "", -1
    try:
        with transcript.open("rb") as handle:
            # One stat before any read: bytes appended during this run change it.
            stat = os.fstat(handle.fileno())
            size, stamp = stat.st_size, (stat.st_size, stat.st_mtime_ns)
            unchanged = cursor is not None and cursor.stamp == stamp
            kind = cursor.kind if cursor is not None else ""
            if not unchanged and kind != SESSION_CONVERSATION:
                kind = _session_kind(handle, session)
            if not unchanged and kind != SESSION_SUMMARIZATION:
                start = _resume_offset(handle, cursor.position if cursor else None)
                pending, stop_cause, counts, passed, refused_at = _collect(
                    handle, start, root, session, max_messages
                )
    except OSError as exc:
        record_claude_capture_failure(root, session, f"transcript_unreadable:{type(exc).__name__}")
        return _result("failed", "transcript_unreadable")
    if unchanged or kind == SESSION_SUMMARIZATION:
        # Nothing was written since a run finished this transcript, or the session
        # is Claude Code's own summarization: no byte is read past the verdict.
        if not unchanged:
            _write_cursor(cursor_file, session, "", 0, kind, stamp)
        summarization = kind == SESSION_SUMMARIZATION
        return _result(
            "captured",
            "summarization_session" if summarization else "end_of_transcript",
            messages=0,
            remaining_in_window=0,
            complete=True,
            cursor="" if summarization or cursor is None else cursor.uuid,
            transcript_bytes=size,
            session_kind=kind,
            unchanged=unchanged,
        )
    if stop_cause in REFUSAL_CAUSES:
        record_claude_capture_refusal(root, session, stop_cause, refused_at, size)
    if stop_cause in CWD_REFUSAL_CAUSES:
        return _result("refused", stop_cause, offset=refused_at, transcript_bytes=size)
    if stop_cause == "malformed_record":
        record_claude_capture_failure(root, session, "malformed_transcript_record")

    totals = {"captured": 0, "idempotent": 0, "skipped": 0, "rejected": 0}
    position = cursor.position if cursor is not None else None
    if stop_cause == "scan_bound" and not pending and passed:
        # Move past a full window without a message, or every later Stop would
        # rescan it and never reach the messages behind it.
        position = passed
        _write_cursor(cursor_file, session, *passed, kind)
    processed = 0
    deadline = started + max_seconds
    halted = False
    for first in range(0, len(pending), CAPTURE_BATCH_MESSAGES):
        # The deadline is checked before every batch but the first, so a run always makes
        # progress and never outlives its bound by more than one batch.
        if first and clock() >= deadline:
            stop_cause = "time_bound"
            break
        batch = pending[first : first + CAPTURE_BATCH_MESSAGES]
        summary = _capture_items(root, batch)
        if summary is not None:
            # Committed: the cursor moves once, to the last message of the batch.
            for key in totals:
                totals[key] += int(summary.get(key) or 0)
            processed += len(batch)
            position = batch[-1].uuid, batch[-1].start
            _write_cursor(cursor_file, session, *position, kind)
            continue
        # The batch failed as a whole and the cursor stayed: one message at a time, so the
        # cursor still advances up to the message that cannot be stored.
        for index, item in enumerate(batch):
            if index and clock() >= deadline:
                stop_cause, halted = "time_bound", True
                break
            summary = _capture_items(root, [item])
            if summary is None:
                stop_cause, halted = "capture_unavailable", True
                break
            for key in totals:
                totals[key] += int(summary.get(key) or 0)
            processed += 1
            position = item.uuid, item.start
            _write_cursor(cursor_file, session, *position, kind)
        if halted:
            break
    complete = stop_cause == "end_of_transcript" and processed == len(pending)
    if advance_past_tail and complete and passed:
        # ``passed`` is at or after every collected message: _collect updates it
        # before it appends a message, so nothing uncaptured lies before it.
        position = passed
    if complete:
        # Only a finished run stamps the cursor; every write above drops the stamp.
        # A transcript with no uuid yet (summary lines only) is stamped too, with
        # no position: once it changes, capture restarts from its first byte.
        _write_cursor(cursor_file, session, *(position or ("", 0)), kind, stamp)
    return _result(
        "captured",
        stop_cause,
        **totals,
        messages=processed,
        remaining_in_window=len(pending) - processed,
        complete=complete,
        cursor=position[0] if position is not None else "",
        transcript_bytes=size,
        session_kind=kind,
        **({"offset": refused_at} if refused_at >= 0 else {}),
        **counts,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aiworkhub.claude_stop_capture",
        description="Capture completed Claude manager messages into the Context Graph.",
    )
    parser.add_argument("--repo", required=True)
    parser.add_argument("--transcript", required=True)
    parser.add_argument("--session-id", required=True)
    args = parser.parse_args(argv)
    result = capture_transcript(args.repo, args.transcript, args.session_id)
    sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")
    return 0


__all__ = [
    "CWD_REFUSAL_CAUSES",
    "MAX_MESSAGES_PER_RUN",
    "MAX_RUN_SECONDS",
    "REFUSAL_CAUSES",
    "SESSION_KINDS",
    "capture_transcript",
    "count_session_messages",
    "cursor_path",
    "is_summarization_transcript",
    "main",
    "standing_refusal",
    "transcript_cwd_inside",
    "write_json_atomic",
]


if __name__ == "__main__":
    raise SystemExit(main())
