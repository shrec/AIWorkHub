"""Reconcile Claude Code transcript files against the repository Context Graph.

The Stop hook captures only the session that stopped, so a session that ended
by /clear, compaction, window close or a timed-out last Stop loses its tail,
and Claude Code deletes the transcript a few days later (NF-2026-02898).  This
module visits every transcript of the repository's Claude Code project
directory and stores each completed message that is not stored yet.

* It adds no second projection: every session goes through
  :func:`aiworkhub.claude_stop_capture.capture_transcript`, with its
  idempotency keys, repository isolation, redaction and per-session cursor.  A
  steady-state run therefore reads only the bytes after each cursor.
* One run is bounded by ``max_seconds`` and ``MAX_TRANSCRIPTS``; the next run
  resumes from the cursors.  Background runs go oldest first (the transcripts
  closest to deletion); the SessionStart hook goes newest first (the previous
  session's tail).
* Sessions are processed one after another on purpose: every append goes to
  the one SQLite writer of the Context Graph, so parallel sessions would only
  contend for its lock.

Entry points: :func:`schedule` (manager bootstrap and the periodic hygiene
pass, on a short-lived background thread), ``python -m
aiworkhub.claude_capture_reconciler --repo <root>`` (the SessionStart hook's
child), and the read-only ``--coverage`` report.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import claude_stop_capture, context_capture, context_graph, feature_settings
from .claude_code_usage import _config_dir, _matching_project_dirs, _slugify
from .tool_guard_hook import claude_capture_session_name, record_claude_capture_failure

SCHEMA_ID = "aiworkhub.claude_capture_reconciler.v1"
COVERAGE_SCHEMA_ID = "aiworkhub.claude_capture_coverage.v1"
ORDERS = ("oldest", "newest")
MAX_TRANSCRIPTS = 4096
MAX_RUN_SECONDS = 30.0
# Per-session rows returned by one run; the counts stay exact regardless.
MAX_SESSION_ROWS = 64
# Capture stops that mean "more is waiting behind a per-call bound".
_RESUMABLE = frozenset({"time_bound", "message_bound", "scan_bound"})

# Bootstrap and the periodic hygiene pass both call schedule(); one run per
# repository at a time, started at most once per interval.
MIN_SCHEDULE_INTERVAL_SECONDS = 60.0
_WORKER_LIMIT = 4
_REPOSITORY_LIMIT = 128
_LOCK = threading.Lock()
_WORKERS: dict[str, threading.Thread] = {}
_LAST_STARTS: dict[str, float] = {}
_LAST_RESULTS: dict[str, dict[str, Any]] = {}


@dataclass(frozen=True)
class _Transcript:
    path: Path
    session: str
    mtime_ns: int


def transcript_directories(repo: Path | str) -> list[Path]:
    """The Claude Code project directories of ``repo``; empty when there is none."""

    given = Path(repo)
    projects = _config_dir() / "projects"
    found: list[Path] = []
    for root in dict.fromkeys((given, given.resolve())):
        for directory in _matching_project_dirs(projects, _slugify(root)):
            if directory not in found:
                found.append(directory)
    return found


def _list_transcripts(
    directories: list[Path], order: str
) -> tuple[list[_Transcript], dict[str, Any]]:
    """Top-level session transcripts in ``order``, plus what the listing left out.

    Subagent transcripts live in subdirectories and are never listed.
    """

    found: list[_Transcript] = []
    notes: dict[str, Any] = {"malformed_names": 0, "unreadable": [], "over_limit": 0}
    for directory in directories:
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    stem, suffix = os.path.splitext(entry.name)
                    if suffix.lower() != ".jsonl" or not entry.is_file():
                        continue
                    session = claude_capture_session_name(stem)
                    if not session or not context_graph.is_valid_token(session):
                        notes["malformed_names"] += 1
                        continue
                    try:
                        mtime_ns = entry.stat().st_mtime_ns
                    except FileNotFoundError:
                        continue  # deleted by Claude Code since it was listed
                    found.append(_Transcript(Path(entry.path), session, mtime_ns))
        except OSError as exc:
            notes["unreadable"].append(f"{directory.name}:{type(exc).__name__}"[:200])
    found.sort(key=lambda item: (item.mtime_ns, str(item.path)), reverse=order == "newest")
    notes["over_limit"] = max(0, len(found) - MAX_TRANSCRIPTS)
    return found[:MAX_TRANSCRIPTS], notes


def _scope(
    repo: Path | str, transcript_dir: Path | str | None
) -> tuple[Path | None, list[Path], str, str]:
    """``(root, directories, state, reason)``; ``state`` is "" when a run may proceed."""

    root = claude_stop_capture._repo_root(repo)
    if root is None:
        return None, [], "refused", "repository_unavailable"
    if not feature_settings.enabled(root, "context_graph"):
        return root, [], "disabled", "context_graph_disabled"
    if transcript_dir is None:
        directories = transcript_directories(repo)
    else:
        # An explicit directory must be (inside) one of the repository's own
        # Claude project directories; any other path is refused, never read.
        try:
            given = Path(transcript_dir).resolve()
            allowed = [directory.resolve() for directory in transcript_directories(repo)]
            inside = given.is_dir() and any(given.is_relative_to(base) for base in allowed)
        except (OSError, ValueError, RuntimeError):
            inside = False
        directories = [given] if inside else []
    if not directories:
        return root, [], "refused", "transcript_directory_not_found"
    return root, directories, "", ""


# --- reconcile ---------------------------------------------------------------


def _reconcile_session(
    root: Path, item: _Transcript, deadline: float, clock: Callable[[], float]
) -> dict[str, Any]:
    """Capture one session until it is complete, refused, failed or out of time."""

    row: dict[str, Any] = {"session_id": item.session, "captured": 0, "idempotent": 0}
    standing = claude_stop_capture.standing_refusal(root, item.path, item.session)
    if standing and standing[0] in claude_stop_capture.CWD_REFUSAL_CAUSES:
        return {**row, "state": "refused", "reason": standing[0], "offset": standing[1]}
    cursor: str | None = None
    while True:
        result = claude_stop_capture.capture_transcript(
            root,
            str(item.path),
            item.session,
            max_seconds=max(0.0, deadline - clock()),
            clock=clock,
            advance_past_tail=True,
        )
        row["captured"] += int(result["captured"])
        row["idempotent"] += int(result["idempotent"])
        row["reason"] = result["reason"]
        if "offset" in result:
            row["offset"] = result["offset"]
        if result["state"] != "captured":
            return {**row, "state": result["state"]}
        if result["complete"]:
            return {**row, "state": "complete"}
        if result["reason"] == "malformed_record":
            # Everything before the bad record is stored; nothing after it can be.
            return {**row, "state": "refused"}
        # An unmoved cursor means another pass would read the same bytes again.
        moved = result["cursor"] != cursor
        cursor = result["cursor"]
        if result["reason"] not in _RESUMABLE or not moved or clock() >= deadline:
            return {**row, "state": "incomplete"}


def reconcile(
    repo: Path | str,
    *,
    transcript_dir: Path | str | None = None,
    order: str = "oldest",
    max_seconds: float = MAX_RUN_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """One bounded pass over every transcript; returns counts and unfinished sessions.

    ``state`` is ``completed`` (every transcript visited), ``time_bound`` (the
    next run resumes), ``partial`` (more than ``MAX_TRANSCRIPTS`` transcripts,
    so some were never listed), ``disabled`` or ``refused``.  ``ok`` is False
    when the run was refused or partial, a directory was unreadable or a
    session failed.
    """

    if order not in ORDERS:
        raise ValueError(f"order must be one of {ORDERS}: {order!r}")
    deadline = clock() + max_seconds
    result: dict[str, Any] = {
        "schema_id": SCHEMA_ID, "ok": True, "state": "completed", "reason": "",
        "transcripts": 0, "visited": 0, "complete": 0, "refused": 0, "failed": 0,
        "incomplete": 0, "captured": 0, "idempotent": 0, "sessions": [],
    }
    root, directories, state, reason = _scope(repo, transcript_dir)
    if state or root is None:
        return {**result, "ok": state == "disabled", "state": state, "reason": reason}
    transcripts, notes = _list_transcripts(directories, order)
    result.update(notes, transcripts=len(transcripts))
    for item in transcripts:
        # The first session always runs, so every run makes progress.
        if result["visited"] and clock() >= deadline:
            result.update(state="time_bound", reason="max_seconds")
            break
        result["visited"] += 1
        try:
            row = _reconcile_session(root, item, deadline, clock)
        except Exception as exc:  # noqa: BLE001 -- one session's fault never hides the others
            cause = f"reconcile_failed:{type(exc).__name__}"
            record_claude_capture_failure(root, item.session, cause)
            row = {"session_id": item.session, "state": "failed", "reason": cause}
        bucket = row["state"] if row["state"] in ("complete", "refused", "incomplete") else "failed"
        result[bucket] += 1
        result["captured"] += row.get("captured", 0)
        result["idempotent"] += row.get("idempotent", 0)
        if bucket != "complete" and len(result["sessions"]) < MAX_SESSION_ROWS:
            result["sessions"].append(row)
    over_limit = notes["over_limit"]
    if over_limit and result["state"] == "completed":
        # Transcripts beyond MAX_TRANSCRIPTS were never listed, so not every one was visited.
        result.update(state="partial", reason=f"transcript_limit:{MAX_TRANSCRIPTS}")
    result["ok"] = not result["failed"] and not notes["unreadable"] and not over_limit
    return result


# --- coverage ----------------------------------------------------------------


def coverage_report(
    repo: Path | str, *, transcript_dir: Path | str | None = None
) -> dict[str, Any]:
    """Read-only, per session: capturable messages in the transcript vs stored rows.

    Writes no cursor, log or event.  A count that could not be measured is None
    and a capped one is marked ``capturable_is_lower_bound``; neither reads as 0.
    It parses every transcript in full, so it is an on-demand diagnostic and
    never part of a bootstrap or a periodic pass.
    """

    report: dict[str, Any] = {
        "schema_id": COVERAGE_SCHEMA_ID, "ok": True, "state": "completed", "reason": "",
        "capturable": 0, "captured": 0, "missing": 0, "unmeasured": 0, "sessions": [],
    }
    root, directories, state, reason = _scope(repo, transcript_dir)
    if state or root is None:
        return {**report, "ok": False, "state": state, "reason": reason}
    transcripts, notes = _list_transcripts(directories, "oldest")
    report.update(notes)
    stored: dict[str, dict[str, Any]] = {}
    step = context_capture.MAX_COVERAGE_SESSIONS
    try:
        for start in range(0, len(transcripts), step):
            sessions = [item.session for item in transcripts[start : start + step]]
            stored.update(context_capture.captured_claude_sessions(root, sessions))
    except context_graph.ContextGraphError as exc:
        return {**report, "ok": False, "state": "failed", "reason": str(exc)[:200]}
    for item in transcripts:
        found = stored.get(item.session, {})
        captured = int(found.get("captured", 0))
        row: dict[str, Any] = {
            "session_id": item.session,
            "capturable": None,
            "captured": captured,
            "missing": None,
            "last_captured_at": str(found.get("last_captured_at", "")),
        }
        standing = claude_stop_capture.standing_refusal(root, item.path, item.session)
        if standing:
            row["refusal"], row["refusal_offset"] = standing
        report["captured"] += captured
        try:
            capturable, whole = claude_stop_capture.count_session_messages(item.path, item.session)
        except OSError as exc:
            row["reason"] = f"transcript_unreadable:{type(exc).__name__}"
            report["unmeasured"] += 1
        else:
            row.update(capturable=capturable, missing=max(0, capturable - captured))
            report["capturable"] += capturable
            report["missing"] += row["missing"]
            if not whole:
                row["capturable_is_lower_bound"] = True
                report["unmeasured"] += 1
        report["sessions"].append(row)
    report["ok"] = not report["unmeasured"] and not notes["unreadable"] and not notes["over_limit"]
    return report


# --- background schedule -----------------------------------------------------


def _remember(store: dict[str, Any], key: str, value: Any) -> None:
    """Set ``store[key]``, evicting the oldest repository at the bound (caller holds _LOCK)."""

    if key not in store and len(store) >= _REPOSITORY_LIMIT:
        del store[next(iter(store))]
    store[key] = value


def _background_pass(root: Path) -> None:
    key = str(root)
    try:
        run = reconcile(root)
        last = {
            name: run[name]
            for name in (
                "ok", "state", "reason", "transcripts", "visited", "complete",
                "refused", "failed", "incomplete", "captured",
            )
        }
    except Exception as exc:  # noqa: BLE001 -- a background fault is reported, never raised
        # The class name only: the message text may hold paths or secrets and
        # this result reaches the MCP reply through core.
        last = {"ok": False, "state": "failed", "reason": f"reconcile_failed:{type(exc).__name__}"}
    last["completed_at"] = datetime.now(timezone.utc).isoformat()
    with _LOCK:
        _remember(_LAST_RESULTS, key, last)
        if _WORKERS.get(key) is threading.current_thread():
            del _WORKERS[key]


def worker(repo: Path | str) -> threading.Thread | None:
    """The live background run of ``repo``, if there is one."""

    with _LOCK:
        return _WORKERS.get(str(Path(repo).resolve()))


def schedule(repo: Path | str) -> dict[str, Any]:
    """Start one bounded background run for ``repo``; never blocks on capture work.

    ``state`` is ``scheduled``, ``running``, ``throttled`` (started less than
    ``MIN_SCHEDULE_INTERVAL_SECONDS`` ago), ``deferred`` (process worker bound),
    ``disabled`` or ``skipped`` (nothing to read); ``last`` is the previous run.

    ``core._run_off_request_path`` records why a lasting thread is a fork hazard
    in a manager process. This one starts only when the feature is on and a
    transcript directory exists, and ends within ``MAX_RUN_SECONDS`` plus one
    append. It is a daemon: a process exit loses nothing, because the cursor
    follows every stored message.
    """

    root, _directories, state, reason = _scope(repo, None)
    if state or root is None:
        return {"state": "disabled" if state == "disabled" else "skipped", "reason": reason}
    key = str(root)
    now = time.monotonic()
    with _LOCK:
        last = dict(_LAST_RESULTS.get(key) or {})
        running = _WORKERS.get(key)
        if running is not None and running.is_alive():
            return {"state": "running", "last": last}
        started = _LAST_STARTS.get(key)
        if started is not None and now - started < MIN_SCHEDULE_INTERVAL_SECONDS:
            return {"state": "throttled", "last": last}
        for stale in [name for name, thread in _WORKERS.items() if not thread.is_alive()]:
            del _WORKERS[stale]
        if len(_WORKERS) >= _WORKER_LIMIT:
            return {"state": "deferred", "reason": f"worker_limit:{_WORKER_LIMIT}", "last": last}
        thread = threading.Thread(
            target=_background_pass,
            args=(root,),
            name=f"aiworkhub-claude-capture:{root.name}",
            daemon=True,
        )
        thread.start()
        _WORKERS[key] = thread
        _remember(_LAST_STARTS, key, now)
    return {"state": "scheduled", "last": last}


# --- entry -------------------------------------------------------------------


def _seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or not 0 < seconds <= MAX_RUN_SECONDS:
        raise argparse.ArgumentTypeError(f"must be above 0 and at most {MAX_RUN_SECONDS:g}")
    return seconds


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aiworkhub.claude_capture_reconciler",
        description="Capture every Claude transcript message the Stop hook missed.",
    )
    parser.add_argument("--repo", required=True)
    parser.add_argument("--transcript-dir", help="default: the repository's Claude project directory")
    parser.add_argument("--order", choices=ORDERS, default="oldest")
    parser.add_argument("--max-seconds", type=_seconds, default=MAX_RUN_SECONDS)
    parser.add_argument("--coverage", action="store_true", help="read-only per-session report")
    args = parser.parse_args(argv)
    if args.coverage:
        result = coverage_report(args.repo, transcript_dir=args.transcript_dir)
    else:
        result = reconcile(
            args.repo,
            transcript_dir=args.transcript_dir,
            order=args.order,
            max_seconds=args.max_seconds,
        )
    sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")
    return 0 if result["ok"] else 1


__all__ = [
    "MAX_RUN_SECONDS",
    "MAX_TRANSCRIPTS",
    "coverage_report",
    "main",
    "reconcile",
    "schedule",
    "transcript_directories",
    "worker",
]


if __name__ == "__main__":
    raise SystemExit(main())
