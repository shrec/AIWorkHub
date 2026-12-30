"""Claude manager-chat capture for the repository Context Graph.

The Codex manager transcript is projected by
:mod:`aiworkhub.manager_transcript_capture`, which consumes completed
``item/completed`` messages from a verified Codex App Server mux.  Claude Code
has no such mux; it persists an append-only JSONL session transcript instead.
This module is the Claude equivalent of that adapter: it projects only
completed final user/assistant messages from Claude transcript records into the
Context Graph, mirroring the Codex adapter's ``final_items`` contract.  It never
records reasoning, tool calls, tool results, sidechain (sub-agent) turns or
meta bookkeeping records, and it fails closed on any malformed record.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from . import capture_adapters, context_graph, feature_settings, vscode_lm_activity

_PROVIDER = context_graph.CLAUDE_PROVIDER
_EVENT_TYPE = "chat_message"
MAX_CAPTURE_CONTENT_BYTES = context_graph.MAX_CONTENT_BYTES
# Claude Code opens its session-continuation summary with this fixed sentence.
_COMPACTION_SUMMARY_PREFIX = "This session is being continued from a previous conversation"


@dataclass(frozen=True)
class ClaudeChatMessage:
    session_id: str
    item_id: str
    role: str
    content: str
    occurred_at: str
    event_type: str = _EVENT_TYPE
    truncated: bool = False
    full_content_sha256: str = ""
    full_content_bytes: int = 0


def _clip(content: str) -> str:
    """The longest UTF-8 prefix of ``content`` within the capture cap, cut on a character."""
    raw = content.encode("utf-8")
    if len(raw) <= MAX_CAPTURE_CONTENT_BYTES:
        return content
    return raw[:MAX_CAPTURE_CONTENT_BYTES].decode("utf-8", "ignore")


def _is_compaction_summary(record: dict[str, Any], content: str) -> bool:
    """The transcript's own summary flag when present, else the fixed opening sentence."""
    flag = record.get("isCompactSummary")
    if flag is not None:
        return flag is True
    return content.startswith(_COMPACTION_SUMMARY_PREFIX)


def _token(value: Any, maximum: int = 256) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or "\x00" in text or len(text.encode("utf-8")) > maximum:
        return ""
    return text


def _message_text(content: Any) -> str:
    """Join the completed text blocks of a Claude message; ignore tool/other parts."""
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = [
        str(part.get("text") or "")
        for part in content
        if isinstance(part, dict) and part.get("type") == "text"
    ]
    return "\n".join(part for part in parts if part).strip()


def extract_claude_completed_message(record: dict[str, Any]) -> ClaudeChatMessage | None:
    """Project one completed final user/assistant message; ignore every other record."""
    if not isinstance(record, dict):
        return None
    if record.get("isSidechain") or record.get("isMeta"):
        return None
    record_type = _token(record.get("type"), 64)
    if record_type not in ("user", "assistant"):
        return None
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    role = _token(message.get("role"), 64)
    if role not in ("user", "assistant"):
        return None
    # A lone surrogate (text cut inside an emoji) cannot be stored as UTF-8.
    content = _message_text(message.get("content")).encode("utf-8", "replace").decode("utf-8")
    session_id = _token(record.get("sessionId"))
    item_id = _token(record.get("uuid"))
    if not session_id or not item_id or not content or "\x00" in content:
        return None
    event_type, event_role = _EVENT_TYPE, role
    if _is_compaction_summary(record, content):
        event_type, event_role = context_graph.COMPACTION_SUMMARY_EVENT_TYPE, "system"
    full_bytes = len(content.encode("utf-8"))
    full_sha256 = ""
    truncated = full_bytes > MAX_CAPTURE_CONTENT_BYTES
    if truncated:
        full_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
        content = _clip(content)
    occurred_at = _token(record.get("timestamp"), 80)
    return ClaudeChatMessage(
        session_id=session_id,
        item_id=item_id,
        role=event_role,
        content=content,
        occurred_at=occurred_at,
        event_type=event_type,
        truncated=truncated,
        full_content_sha256=full_sha256,
        full_content_bytes=full_bytes if truncated else 0,
    )


def claude_idempotency_key(session_id: str, item_id: str) -> str:
    """The one Context Graph idempotency key of a Claude message: replay-safe by uuid."""
    digest = hashlib.sha256(f"{session_id}\0{item_id}".encode()).hexdigest()
    return f"claude-item-{digest}"


def _claude_event_fields(message: ClaudeChatMessage) -> dict[str, Any]:
    """The ``append_event`` arguments of one completed Claude message, redacted and bounded."""
    content, redaction = vscode_lm_activity.redact_captured_message(message.content)
    truncated = message.truncated
    full_sha256 = message.full_content_sha256
    full_bytes = message.full_content_bytes
    if len(content.encode("utf-8")) > MAX_CAPTURE_CONTENT_BYTES:
        # Redaction can grow the text past the cap; clip it rather than abort the batch.
        if not truncated:
            full_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
            full_bytes = len(content.encode("utf-8"))
        content = _clip(content)
        truncated = True
    metadata: dict[str, Any] = {
        "manager_only": True,
        "session_id": message.session_id,
        "item_id": message.item_id,
        **redaction,
    }
    if truncated:
        metadata["truncated"] = True
        metadata["full_content_sha256"] = full_sha256
        metadata["full_content_bytes"] = full_bytes
    return {
        "thread_id": message.session_id,
        "session_id": message.session_id,
        "provider": _PROVIDER,
        "role": message.role,
        "event_type": message.event_type,
        "content": content,
        "source_ref": f"{context_graph.CLAUDE_TRANSCRIPT_REF_PREFIX}{message.item_id}",
        "idempotency_key": claude_idempotency_key(message.session_id, message.item_id),
        "metadata": metadata,
        "occurred_at": message.occurred_at,
        # NF-2026-03008: a resumed/forked session repeats the prior history under the same
        # uuid and a new sessionId; the uuid's first stored event is that message.
        "dedupe_by_source_ref": True,
    }


def capture_claude_message(repo: Path | str, message: ClaudeChatMessage) -> dict[str, Any]:
    """Append one completed Claude message, redacted, as a manager event."""
    return context_graph.append_event(repo, **_claude_event_fields(message))


# Bound the named-rejection detail so an adversarial transcript cannot grow the
# result without limit; the ``rejected`` count stays exact regardless.
MAX_REJECTED_DETAIL = 64


def capture_claude_records(
    repo: Path | str,
    records: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    """Project a stream of Claude transcript records; return bounded capture counts.

    ``skipped`` counts records that are not projectable manager messages (tool
    output, sidechain, meta) -- normal for any transcript -- and a message that
    redaction grew past the content bound.  ``rejected`` counts
    completed messages whose ``sessionId`` violates the Context Graph's strict
    token rule; each is skipped by name in ``rejected_records`` and the rest of
    the batch is still captured, so one malformed id can no longer raise
    mid-batch and discard every good record alongside it.  A visible ``rejected``
    count lets an operator tell a quiet repository from a rejected batch.
    """
    counts = {"seen": 0, "captured": 0, "idempotent": 0, "skipped": 0, "rejected": 0}
    rejected_records: list[dict[str, str]] = []
    if not feature_settings.enabled(repo, "context_graph"):
        return {
            **feature_settings.disabled_result("context_graph"),
            "provider": _PROVIDER,
            "rejected_records": rejected_records,
            **counts,
        }

    descriptor = capture_adapters.adapter(_PROVIDER) or {}
    if not capture_adapters.is_configured(_PROVIDER):
        # No capture path for this provider; report the state, capture nothing.
        return {
            "ok": True,
            "provider": _PROVIDER,
            "state": descriptor.get("state", "not_configured"),
            "rejected_records": rejected_records,
            **counts,
        }
    events: list[dict[str, Any]] = []
    for record in records:
        counts["seen"] += 1
        message = extract_claude_completed_message(record)
        if message is None:
            counts["skipped"] += 1
            continue
        if not context_graph.is_valid_token(message.session_id):
            # Fail closed on the charset case: the strict token rule
            # append_event applies would raise and abort the whole batch, so
            # skip this record by name and keep capturing the rest.
            counts["rejected"] += 1
            if len(rejected_records) < MAX_REJECTED_DETAIL:
                rejected_records.append(
                    {
                        "item_id": message.item_id,
                        "session_id": message.session_id,
                        "reason": "invalid_session_id",
                    }
                )
            continue
        events.append(_claude_event_fields(message))
    if events:
        # NF-2026-03008: copies stored before the fix go once per call that writes, before
        # the append; incremental past the recorded mark, so a clean ledger is not rescanned.
        context_graph.remove_claude_fork_duplicates(repo)
        # NF-2026-03393: the whole call is one write transaction, results in input order.
        for result in context_graph.append_events(repo, events):
            if result.get("idempotent"):
                counts["idempotent"] += 1
            elif result.get("ok") and result.get("event_id"):
                counts["captured"] += 1
            else:
                counts["skipped"] += 1
    return {
        "ok": True,
        "provider": _PROVIDER,
        "state": descriptor.get("state", ""),
        "rejected_records": rejected_records,
        **counts,
    }


MAX_COVERAGE_SESSIONS = context_graph.MAX_COUNT_THREADS


def captured_claude_sessions(
    repo: Path | str, session_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """Read-only: stored Claude chat messages per session (NF-2026-02898 coverage).

    One ``GROUP BY`` over at most ``MAX_COVERAGE_SESSIONS`` sessions returns
    ``{"captured": rows, "last_captured_at": max occurred_at}`` per session that
    has a row; a session with none is absent, a missing ledger table is an
    empty one. Every other storage failure raises ``ContextGraphError``.
    """
    if len(session_ids) > MAX_COVERAGE_SESSIONS:
        raise context_graph.ContextGraphError("too_many_threads")
    sessions = [session for session in session_ids if context_graph.is_valid_token(session)]
    if not sessions:
        return {}
    con, _repo_id = context_graph._connect(repo, read_only=True)
    try:
        table = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_events'"
        ).fetchone()
        if table is None:
            return {}
        marks = ",".join("?" for _ in sessions)
        rows = con.execute(
            "SELECT thread_id, COUNT(*) AS rows_found, MAX(occurred_at) AS last_at "
            "FROM conversation_events WHERE provider=? AND event_type IN (?, ?) "
            f"AND thread_id IN ({marks}) GROUP BY thread_id",
            (_PROVIDER, _EVENT_TYPE, context_graph.COMPACTION_SUMMARY_EVENT_TYPE, *sessions),
        ).fetchall()
        return {
            str(row["thread_id"]): {
                "captured": int(row["rows_found"]),
                "last_captured_at": str(row["last_at"] or ""),
            }
            for row in rows
        }
    except sqlite3.Error as exc:
        raise context_graph.storage_failure("claude_coverage_failed", exc) from exc
    finally:
        con.close()


__all__ = [
    "ClaudeChatMessage",
    "MAX_COVERAGE_SESSIONS",
    "capture_claude_message",
    "capture_claude_records",
    "captured_claude_sessions",
    "claude_idempotency_key",
    "extract_claude_completed_message",
]
