"""``python -m aiworkhub.compact_rehydrate``: the brief a compacted manager chat restarts from.

After Claude Code auto-compacts a chat, its SessionStart hook (matcher ``compact``)
runs ``tool_guard_hook --reminder``. That hook is stdlib-only and copied into
``.claude/hooks``, so it cannot import this package; it runs this module as a
bounded subprocess and appends what it prints to the tool-guard reminder.

The brief is :class:`manager_loop.BriefBuilder` over its real open-card and
role-rule sources plus the rotation handoff the compacted session itself recorded
(:func:`latest_handoff`), and only while it is fresh. Session state and Context
Graph need a verified manager MCP identity that a hook process does not have, so
``BriefBuilder.for_compaction`` names the call that loads them instead.

Read-only: it reads the manifest, the manager-loop session records and handoffs
and the task store through read-only connections, and writes nothing. Any
failure prints nothing and exits 1 with the cause on stderr, and the hook then
prints the plain reminder.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import time
from pathlib import Path

from . import manager_loop, repository_state, runtime_generation, task_store
from .tool_guard_hook import TASK_QUEUE_DB_PARTS, rehydrate_budget

# A handoff older than this is dropped whichever runtime wrote it (NF-2026-02730).
HANDOFF_MAX_AGE_SECONDS = 3 * 24 * 60 * 60
NO_OWN_HANDOFF = "(none: no fresh handoff recorded by this session)"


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


__all__ = ["build_brief", "latest_handoff", "main"]


if __name__ == "__main__":
    raise SystemExit(main())
