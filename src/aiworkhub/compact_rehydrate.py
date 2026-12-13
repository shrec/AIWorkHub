"""``python -m aiworkhub.compact_rehydrate``: the brief a compacted manager chat restarts from.

After Claude Code auto-compacts a chat, its SessionStart hook (matcher ``compact``)
runs ``tool_guard_hook --reminder``. That hook is stdlib-only and copied into
``.claude/hooks``, so it cannot import this package; it runs this module as a
bounded subprocess and appends what it prints to the tool-guard reminder.

The brief is :class:`manager_loop.BriefBuilder` over its real open-card and
role-rule sources plus the latest stored rotation handoff
(:func:`latest_handoff`). Session state and Context Graph need a verified
manager MCP identity that a hook process does not have, so
``BriefBuilder.for_compaction`` names the call that loads them instead.

Read-only: it reads the manifest, the manager-loop session records and handoffs
and the task store through read-only connections, and writes nothing. Any
failure prints nothing and exits 1 with the cause on stderr, and the hook then
prints the plain reminder.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import manager_loop, repository_state, task_store
from .tool_guard_hook import TASK_QUEUE_DB_PARTS, rehydrate_budget


def latest_handoff(store: manager_loop.SessionStore) -> str:
    """The stored handoff the compacted chat continues, or ``""`` when none is stored.

    The conversation is the panel's selected session, else the newest one. Its own
    handoff wins, then that of the session it continues (``previous_session_id``),
    then the newest closed session's. Only reads: no selection, record or lock
    is written.
    """

    sessions = {session.session_id: session for session in store.sessions()}
    selected = store.read_selection()
    current = sessions.get(selected) if selected else None
    if current is None and sessions:
        current = max(sessions.values(), key=lambda item: (item.created_at, item.session_id))
    candidates: list[str | None] = []
    if current is not None:
        candidates += [current.session_id, current.previous_session_id]
    closed = store.latest_closed()
    if closed is not None:
        candidates.append(closed.session_id)
    for session_id in candidates:
        if session_id:
            text = store.read_handoff(session_id)
            if text.strip():
                return text
    return ""


def _handoff_or_reason(store: manager_loop.SessionStore) -> str:
    """The handoff, or the named reason it could not be read: stated, never dropped."""

    try:
        return latest_handoff(store)
    except (manager_loop.ManagerLoopError, OSError, ValueError) as exc:
        return f"unavailable: {type(exc).__name__}: {exc}"


def build_brief(repo: str | Path, *, max_bytes: int) -> str:
    """The bounded brief for ``repo``; raises when the repository has no task database."""

    root = Path(repo)
    if not root.joinpath(*TASK_QUEUE_DB_PARTS).is_file():
        raise FileNotFoundError("task_database_missing")
    state = repository_state.inspect_repository(root)
    # A read-only caller: a cold quick_check runs in the background instead of
    # holding the hook past its timeout; authority checks still run every call.
    with task_store.read_only_readiness():
        handoff = _handoff_or_reason(manager_loop.SessionStore.for_repository(state))
        builder = manager_loop.BriefBuilder.for_compaction(state.root, max_bytes=max_bytes)
        return builder.build(handoff=handoff)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aiworkhub.compact_rehydrate",
        description="Print the read-only manager brief a compacted Claude Code chat is rehydrated from.",
    )
    parser.add_argument("--repo", default=None, help="repository root (default: CLAUDE_PROJECT_DIR or cwd)")
    parser.add_argument("--max-bytes", type=int, default=None, help="brief budget in UTF-8 bytes")
    args = parser.parse_args(argv)
    repo = args.repo or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    max_bytes = rehydrate_budget() if args.max_bytes is None else args.max_bytes
    try:
        brief = build_brief(repo, max_bytes=max_bytes)
    except Exception as exc:  # noqa: BLE001 - the hook falls back; stderr names the cause
        sys.stderr.write(f"compact_rehydrate: {type(exc).__name__}: {exc}\n")
        return 1
    # Bytes, not text: the brief is UTF-8 whatever the console code page is.
    sys.stdout.buffer.write(brief.encode("utf-8"))
    sys.stdout.flush()
    return 0


__all__ = ["build_brief", "latest_handoff", "main"]


if __name__ == "__main__":
    raise SystemExit(main())
