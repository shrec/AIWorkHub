"""``python -m aiworkhub.compact_rehydrate``: the brief a compacted manager chat restarts from.

After Claude Code auto-compacts a chat, its SessionStart hook (matcher ``compact``)
runs ``tool_guard_hook --reminder``. That hook is stdlib-only and copied into
``.claude/hooks``, so it cannot import this package; it runs this module as a
bounded subprocess and appends what it prints to the tool-guard reminder.

The brief is :class:`manager_loop.BriefBuilder` over its real open-card and
role-rule sources plus the rotation handoff the compacted session itself recorded
(:func:`latest_handoff`), and only while it is fresh. Session state and Context
Graph need a verified manager MCP identity that a hook process does not have, so
the state section is :func:`live_state` -- in-flight accept jobs, cards waiting
in review and pending callbacks, read without an identity -- and
``BriefBuilder.for_compaction`` names the call that loads Context Graph facts.

Read-only: it reads the manifest, the manager-loop session records and handoffs,
the accept job directories and the task store through read-only connections, and
writes nothing. Any failure prints nothing and exits 1 with the cause on stderr,
and the hook then prints the plain reminder.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from contextlib import closing
from pathlib import Path

from . import accept_job, manager_loop, repository_state, runtime_generation, task_store
from .sqlite_readonly import connect_readonly
from .tool_guard_hook import TASK_QUEUE_DB_PARTS, rehydrate_budget

# A handoff older than this is dropped whichever runtime wrote it (NF-2026-02730).
HANDOFF_MAX_AGE_SECONDS = 3 * 24 * 60 * 60
NO_OWN_HANDOFF = "(none: no fresh handoff recorded by this session)"
# NF-2026-02822: the live-state block is bounded line by line, item by item and file by file.
MAX_STATE_ITEMS = manager_loop.MAX_BRIEF_CARDS
MAX_STATE_LINE_CHARS = 200
MAX_JOB_FILE_BYTES = 16 * 1024
MAX_REVIEW_CARDS = 500
STATE_POINTER = "full session state: call aiworkhub_manager_session_current_state"


def live_generation_since() -> float:
    """When ``runtime/current.json`` was written for the live generation (POSIX time).

    0.0 for a dev checkout, which has no generation. Infinity when an installed
    runtime cannot read its pointer: unknown is never fresh.
    """

    root = runtime_generation.storage_runtime_root()
    if root is None:
        return 0.0
    if runtime_generation.read_current_pointer(root) is None:
        return math.inf
    try:
        return (root / "current.json").stat().st_mtime
    except OSError:
        return math.inf


def latest_handoff(store: manager_loop.SessionStore, origin_session: str) -> str:
    """The fresh handoff ``origin_session`` itself recorded, or ``""``.

    Only that id is read: not the panel's selection, the newest session, its
    predecessor or the last closed one, since any of those can be another seat's.
    A handoff written before the live runtime generation, or more than
    ``HANDOFF_MAX_AGE_SECONDS`` ago, is dropped. Only reads.
    """

    if not origin_session:
        return ""
    text = store.read_handoff(origin_session)
    if not text.strip():
        return ""
    # The store owns the path layout; its file time is when the handoff was recorded.
    written = store._path("handoffs", origin_session).stat().st_mtime
    oldest = max(time.time() - HANDOFF_MAX_AGE_SECONDS, live_generation_since())
    return text if written >= oldest else ""


def _handoff_or_reason(store: manager_loop.SessionStore, origin_session: str) -> str:
    """The handoff, or the named reason there is none: stated, never dropped."""

    try:
        return latest_handoff(store, origin_session) or NO_OWN_HANDOFF
    except (manager_loop.ManagerLoopError, OSError, ValueError) as exc:
        return f"unavailable: {type(exc).__name__}: {exc}"


def _one_line(text: object, limit: int = MAX_STATE_LINE_CHARS) -> str:
    """``text`` on one line, cut to ``limit`` characters."""

    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def _cut(items: list[str]) -> list[str]:
    """At most ``MAX_STATE_ITEMS`` detail lines; the rest is counted, never dropped silently."""

    shown = items[:MAX_STATE_ITEMS]
    if len(items) > len(shown):
        shown.append(f"- (+{len(items) - len(shown)} more)")
    return shown


def _read_job_record(job_file: Path) -> dict[str, object]:
    """The bounded ``job.json`` of one accept job; ``ValueError`` when it is unusable."""

    if job_file.stat().st_size > MAX_JOB_FILE_BYTES:
        raise ValueError("job_file_too_large")
    record = json.loads(job_file.read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError("job_record_not_object")
    return record


def pending_accept_jobs(root: Path) -> list[tuple[Path, dict[str, object] | Exception, bool]]:
    """Accept job directories with a ``job.json`` and no result yet, in name order.

    Each entry is ``(directory, record, live)``: ``record`` is the bounded
    ``job.json`` or the error that made it unusable, ``live`` the liveness test
    ``accept_job.peek`` uses. The one walk this brief and ``truth_gate`` share.
    """

    jobs_dir = root / accept_job.JOB_ROOT
    if not jobs_dir.is_dir():
        return []
    pending: list[tuple[Path, dict[str, object] | Exception, bool]] = []
    for directory in sorted(jobs_dir.iterdir()):
        job_file = directory / accept_job.JOB_FILE
        if not job_file.is_file() or (directory / accept_job.hvs.RESULT_FILE).exists():
            continue
        try:
            record: dict[str, object] | Exception = _read_job_record(job_file)
        except (OSError, ValueError) as exc:
            record = exc
        pending.append((directory, record, bool(accept_job.hvs.running_marker_live(directory))))
    return pending


def _accept_jobs(root: Path) -> tuple[str, list[str]]:
    """Accept job directories with a ``job.json`` and no result yet: decided, not landed.

    A job whose runner is gone (an MCP restart kills the thread) is ``stale``,
    never ``validating``: the liveness test is the one ``accept_job.peek`` uses.
    """

    lines: list[str] = []
    for directory, record, live in pending_accept_jobs(root):
        if isinstance(record, Exception):
            lines.append(_one_line(f"- {directory.name} unavailable: {type(record).__name__}: {record}"))
            continue
        if live:
            state = accept_job.STATE_VALIDATING
            if record.get("phase"):
                state += f" phase={record['phase']}"
        else:
            state = "stale (no live runner)"
        lines.append(
            _one_line(
                f"- {record.get('accept_job_id') or directory.name}"
                f" task={record.get('task_id') or '?'}"
                f" request={record.get('request_id') or '?'}"
                f" state={state}"
                f" started={record.get('started_at') or '?'}"
            )
        )
    return str(len(lines)), _cut(lines)


def _review_cards(root: Path) -> tuple[str, list[str]]:
    """Cards waiting in ``review`` for the manager's decision."""

    ids = sorted(
        str(row.get("task_id"))
        for row in task_store.list_tasks(root, status="review", limit=MAX_REVIEW_CARDS)
    )
    # list_tasks is capped: a full page means "at least", never an exact count.
    count = f"{MAX_REVIEW_CARDS}+" if len(ids) >= MAX_REVIEW_CARDS else str(len(ids))
    return count, _cut([_one_line(f"- {task_id}") for task_id in ids])


def _pending_callbacks(root: Path) -> tuple[str, list[str]]:
    """Undelivered wakes, counted through a read-only connection that never creates a table."""

    path = root.joinpath(*TASK_QUEUE_DB_PARTS)
    counts: dict[str, int] = {}
    with closing(connect_readonly(path, timeout=5)) as con:
        con.execute("PRAGMA query_only=ON")
        for table in ("callback_outbox", "callback_batches"):
            present = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            counts[table] = (
                int(con.execute(f"SELECT COUNT(*) FROM {table} WHERE state='pending'").fetchone()[0])
                if present
                else 0
            )
    batches = counts["callback_batches"]
    return str(counts["callback_outbox"]) + (f" (pending batches: {batches})" if batches else ""), []


def live_state(repo: str | Path) -> str:
    """The manager's live state without a manager identity, strictly read-only.

    In-flight accept jobs, cards waiting in review and pending callbacks, one
    bounded block each. A source that fails renders ``unavailable: <reason>``
    in its own place and never fails the brief. No release-target line: no
    repository-local record of it is readable without an identity.
    """

    root = Path(repo)
    lines: list[str] = []
    for label, source in (
        ("in-flight accept jobs", _accept_jobs),
        ("review cards waiting", _review_cards),
        ("pending callbacks", _pending_callbacks),
    ):
        try:
            value, details = source(root)
        except Exception as exc:  # noqa: BLE001 - a failing source is stated, never fatal
            value, details = _one_line(f"unavailable: {type(exc).__name__}: {exc}"), []
        lines.append(f"{label}: {value}")
        lines.extend(details)
    lines.append(STATE_POINTER)
    return "\n".join(lines)


def build_brief(repo: str | Path, *, max_bytes: int, origin_session: str = "") -> str:
    """The bounded brief for ``repo``; raises when the repository has no task database."""

    root = Path(repo)
    if not root.joinpath(*TASK_QUEUE_DB_PARTS).is_file():
        raise FileNotFoundError("task_database_missing")
    state = repository_state.inspect_repository(root)
    # A read-only caller: a cold quick_check runs in the background instead of
    # holding the hook past its timeout; authority checks still run every call.
    with task_store.read_only_readiness():
        store = manager_loop.SessionStore.for_repository(state)
        handoff = _handoff_or_reason(store, origin_session)
        builder = manager_loop.BriefBuilder.for_compaction(state.root, max_bytes=max_bytes)
        return builder.build(handoff=handoff)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aiworkhub.compact_rehydrate",
        description="Print the read-only manager brief a compacted Claude Code chat is rehydrated from.",
    )
    parser.add_argument("--repo", default=None, help="repository root (default: CLAUDE_PROJECT_DIR or cwd)")
    parser.add_argument("--max-bytes", type=int, default=None, help="brief budget in UTF-8 bytes")
    parser.add_argument(
        "--origin-session", default="", help="session id whose own handoff may be included"
    )
    args = parser.parse_args(argv)
    repo = args.repo or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    max_bytes = rehydrate_budget() if args.max_bytes is None else args.max_bytes
    try:
        brief = build_brief(repo, max_bytes=max_bytes, origin_session=args.origin_session)
    except Exception as exc:  # noqa: BLE001 - the hook falls back; stderr names the cause
        sys.stderr.write(f"compact_rehydrate: {type(exc).__name__}: {exc}\n")
        return 1
    # Bytes, not text: the brief is UTF-8 whatever the console code page is.
    sys.stdout.buffer.write(brief.encode("utf-8"))
    sys.stdout.flush()
    return 0


__all__ = ["build_brief", "latest_handoff", "live_state", "main", "pending_accept_jobs"]


if __name__ == "__main__":
    raise SystemExit(main())
