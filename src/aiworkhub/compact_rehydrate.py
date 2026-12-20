"""``python -m aiworkhub.compact_rehydrate``: the brief a compacted manager chat restarts from.

After Claude Code auto-compacts a chat, its SessionStart hook (matcher ``compact``)
runs ``tool_guard_hook --reminder``. That hook is stdlib-only and copied into
``.claude/hooks``, so it cannot import this package; it runs this module as a
bounded subprocess and appends what it prints to the tool-guard reminder.

The brief is :class:`manager_loop.BriefBuilder` over its real open-card and
role-rule sources plus the rotation handoff the compacted session itself recorded
(:func:`latest_handoff`), and only while it is fresh. A Claude CLI session never
records one, so without it the handoff is the mechanical ledger of that session
(:func:`session_ledger`): its decisions, launched cards, callback leases,
accept-job results and accept commits. Session state and Context
Graph need a verified manager MCP identity that a hook process does not have, so
the state section is :func:`live_state` -- in-flight accept jobs, cards waiting
in review and pending callbacks, read without an identity -- and
``BriefBuilder.for_compaction`` names the call that loads Context Graph facts.

It reads the manifest, the manager-loop session records and handoffs, the accept
job directories, the local git log, and the task and transcript stores through
read-only connections. Its one write is the session's own ledger file under
``.aiworkhub/runtime/compaction_ledgers``, only when a session id is given and
that session has no fresh handoff. Any failure of the brief itself prints nothing
and exits 1 with the cause on stderr, and the hook then prints the plain reminder.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import time
from contextlib import closing, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from . import (
    accept_job,
    callback_store,
    manager_loop,
    repository_state,
    runtime_generation,
    storage_registry,
    task_store,
)
from .sqlite_readonly import connect_readonly
from .tool_guard_hook import TASK_QUEUE_DB_PARTS, _card_origin, rehydrate_budget

# A handoff older than this is dropped whichever runtime wrote it (NF-2026-02730).
HANDOFF_MAX_AGE_SECONDS = 3 * 24 * 60 * 60
NO_OWN_HANDOFF = "(none: no fresh handoff recorded by this session)"
# NF-2026-02822: the live-state block is bounded line by line, item by item and file by file.
MAX_STATE_ITEMS = manager_loop.MAX_BRIEF_CARDS
MAX_STATE_LINE_CHARS = 200
MAX_JOB_FILE_BYTES = 16 * 1024
MAX_REVIEW_CARDS = 500
STATE_POINTER = "full session state: call aiworkhub_manager_session_current_state"
# NF-2026-02893: the mechanical session ledger; every list is read and shown within these bounds.
LEDGER_DIRNAME = "compaction_ledgers"
LEDGER_SCHEMA_ID = "aiworkhub.compaction_ledger.v1"
LEDGER_HEADING = "(mechanical ledger of this session, newest first, times UTC)"
MAX_LEDGER_FILES = 20
MAX_LEDGER_ITEMS = 5
MAX_LEDGER_LINE_CHARS = 160
MAX_LEDGER_ROWS = 500
MAX_LEDGER_CARDS_SCANNED = 2000
MAX_LEDGER_JOB_RESULTS = 200
MAX_LEDGER_COMMITS_SCANNED = 400
# Shared by all ledger sources, so the brief stays inside the hook's 5 s subprocess bound.
LEDGER_BUDGET_SECONDS = 1.5
# ``learning_commit_store.DECISION_EVENT_SCHEMA_ID``: importing its owner here would load the
# whole server core into the hook's time budget, so a test asserts the two are equal.
DECISION_EVENT_SCHEMA_ID = "aiworkhub.review_decision_event.v1"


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
    """The accept job directories ``accept_job.job_in_flight`` names, in name order.

    Each entry is ``(directory, record, live)``: ``record`` is the bounded
    ``job.json`` or the error that made it unusable, ``live`` the liveness test
    ``accept_job.peek`` uses. The one walk this brief and ``truth_gate`` share.
    """

    jobs_dir = root / accept_job.JOB_ROOT
    if not jobs_dir.is_dir():
        return []
    pending: list[tuple[Path, dict[str, object] | Exception, bool]] = []
    for directory in sorted(jobs_dir.iterdir()):
        if not accept_job.job_in_flight(directory):
            continue
        try:
            record: dict[str, object] | Exception = _read_job_record(directory / accept_job.JOB_FILE)
        except (OSError, ValueError) as exc:
            record = exc
        pending.append((directory, record, accept_job._job_running(directory)))
    return pending


def _accept_jobs(root: Path) -> tuple[str, list[str]]:
    """The in-flight accept jobs (``accept_job.job_in_flight``): decided, not landed.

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


def _has_table(con: sqlite3.Connection, table: str) -> bool:
    return (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        is not None
    )


def _pending_callbacks(root: Path) -> tuple[str, list[str]]:
    """Undelivered wakes, counted through a read-only connection that never creates a table."""

    path = root.joinpath(*TASK_QUEUE_DB_PARTS)
    counts: dict[str, int] = {}
    with closing(connect_readonly(path, timeout=5)) as con:
        con.execute("PRAGMA query_only=ON")
        for table in ("callback_outbox", "callback_batches"):
            counts[table] = (
                int(con.execute(f"SELECT COUNT(*) FROM {table} WHERE state='pending'").fetchone()[0])
                if _has_table(con, table)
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


# --- NF-2026-02893: the mechanical ledger of a session that recorded no handoff ---


@dataclass(frozen=True)
class LedgerList:
    """One bounded list of the ledger: every row found, or the reason it could not be read."""

    label: str
    rows: list[str] = field(default_factory=list)
    note: str = ""
    error: str = ""

    def to_json(self) -> dict[str, object]:
        shown = [_one_line(row, MAX_LEDGER_LINE_CHARS) for row in self.rows[:MAX_LEDGER_ITEMS]]
        return {
            "label": self.label,
            "rows": shown,
            "left_out": len(self.rows) - len(shown),
            "note": self.note,
            "error": self.error,
        }

    def render(self) -> list[str]:
        if self.error:
            return [f"{self.label}: {self.error}"]
        record = self.to_json()
        shown = cast("list[str]", record["rows"])
        head = f"{self.label}: {len(self.rows)}"
        if shown:
            head += f" ({len(shown)} shown, {record['left_out']} left out)"
        return [head + (f"; {self.note}" if self.note else ""), *shown]


def _failure(exc: Exception) -> str:
    return _one_line(f"unavailable: {type(exc).__name__}: {exc}", MAX_LEDGER_LINE_CHARS)


def _utc(value: object) -> str:
    """An ISO-8601 stamp as ``YYYY-mm-ddTHH:MM:SSZ``; ``?`` when it is not one."""

    parsed = callback_store.parse_utc_timestamp(value)
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ") if parsed else "?"


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("ledger_time_budget_spent")
    return left


def _ledger_connection(path: Path, deadline: float) -> sqlite3.Connection:
    """A read-only connection whose statements are interrupted at ``deadline``."""

    con = connect_readonly(path, timeout=_remaining(deadline))
    con.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
    return con


def _session_decisions(root: Path, session: str, deadline: float) -> list[dict[str, Any]]:
    """The review decision events ``session`` itself recorded, newest first.

    ``learning_commit_store.record_decision_event`` writes one session document
    per decision; ``context_mutations`` names the session that wrote it.
    """

    registry = storage_registry.load_storage_registry(root)
    path = storage_registry.resolve_database_path(registry, "transcript")
    with closing(_ledger_connection(path, deadline)) as con:
        # The table is created by the first context write: absent means none yet.
        if not _has_table(con, "context_mutations"):
            return []
        rows = con.execute(
            "SELECT d.content FROM context_mutations m CROSS JOIN documents d "
            "ON d.rowid = CAST(substr(m.entity_key, length('document:') + 1) AS INTEGER) "
            "WHERE m.component='session' AND m.action='event' AND m.session_id=? "
            "AND CASE WHEN json_valid(d.content) "
            "THEN json_extract(d.content, '$.schema_id') END = ? "
            "ORDER BY m.id DESC LIMIT ?",
            (session, DECISION_EVENT_SCHEMA_ID, MAX_LEDGER_ROWS),
        ).fetchall()
    return [json.loads(row[0]) for row in rows]


def _launched_cards(root: Path, session: str, deadline: float) -> tuple[list[tuple[str, str, str]], bool]:
    """``(created_at, task_id, status)`` of the cards ``session`` launched, newest first.

    Walks the most recently updated cards along the ``updated_at`` index; the
    flag says the walk stopped at its bound, so older cards were not read.
    """

    with closing(_ledger_connection(root.joinpath(*TASK_QUEUE_DB_PARTS), deadline)) as con:
        rows = con.execute(
            "SELECT created_at, task_id, status, origin_thread_id, "
            "CASE WHEN COALESCE(origin_thread_id, '') = '' THEN card_json END "
            "FROM tasks WHERE updated_at > '' ORDER BY updated_at DESC LIMIT ?",
            (MAX_LEDGER_CARDS_SCANNED,),
        ).fetchall()
    cards = [
        (str(created), str(task_id), str(status))
        for created, task_id, status, origin, card_json in rows
        if (origin or _card_origin(card_json)) == session
    ]
    return sorted(cards, reverse=True), len(rows) >= MAX_LEDGER_CARDS_SCANNED


def _callback_leases(root: Path, session: str, deadline: float) -> list[str]:
    """The callback batches ``session`` claimed and has not acknowledged."""

    now = datetime.now(timezone.utc)
    lines: list[str] = []
    with closing(_ledger_connection(root.joinpath(*TASK_QUEUE_DB_PARTS), deadline)) as con:
        if not _has_table(con, "callback_batches"):
            return []
        for batch_id, expires_at in con.execute(
            "SELECT batch_id, lease_expires_at FROM callback_batches "
            "WHERE state='inflight' AND origin_thread_id=? ORDER BY updated_at DESC LIMIT ?",
            (session, MAX_LEDGER_ROWS),
        ).fetchall():
            tasks = [
                str(row[0])
                for row in con.execute(
                    "SELECT DISTINCT task_id FROM callback_outbox WHERE batch_id=? ORDER BY task_id",
                    (batch_id,),
                )
            ]
            expires = callback_store.parse_utc_timestamp(expires_at)
            if expires is None:
                state = "lease expiry unknown"
            else:
                state = f"{'expired' if expires < now else 'leased until'} {_utc(expires_at)}"
            lines.append(f"- {batch_id} {state} cards={len(tasks)}: {', '.join(tasks)}")
    return lines


def _accept_results(
    root: Path, tasks: set[str], since: float, deadline: float
) -> tuple[list[str], int, int]:
    """Accept-job outcomes on ``tasks`` stored since ``since``, newest first.

    A job records no session, so a job is this session's when the session
    launched or decided its card. A refusal that was read and set aside
    (``result.superseded.*``) still counts. The second value is the number of
    stored results past the read bound, the third the number of read ones that
    name no card in the result or in ``job.json``.
    """

    jobs_dir = root / accept_job.JOB_ROOT
    if not tasks or not jobs_dir.is_dir():
        return [], 0, 0
    stored: list[tuple[float, Path]] = []
    for path in jobs_dir.glob(f"*/{Path(accept_job.hvs.RESULT_FILE).stem}*.json"):
        _remaining(deadline)
        written = path.stat().st_mtime
        if written >= since:
            stored.append((written, path))
    stored.sort(key=lambda item: (item[0], item[1].as_posix()), reverse=True)
    lines: list[str] = []
    unattributed = 0
    for _written, path in stored[:MAX_LEDGER_JOB_RESULTS]:
        _remaining(deadline)
        record = accept_job.hvs._read_json(path) or {}
        outcome = accept_job._stored_outcome(record)
        if outcome is None:
            record = accept_job.hvs._read_json(path.parent / accept_job.JOB_FILE) or {}
        task_id = str(record.get("task_id") or "")
        if not task_id:
            unattributed += 1
            continue
        if task_id not in tasks:
            continue
        if outcome is None:
            lines.append(f"- {task_id} {accept_job.RESULT_UNREADABLE}")
            continue
        commit = outcome.get("commit")
        verdict = "landed" if outcome.get("ok") else f"refused: {outcome.get('error') or '?'}"
        if isinstance(commit, dict):
            verdict += f" commit={commit.get('state') or '?'}"
        lines.append(f"- {task_id} {_utc(record.get('finished_at'))} {verdict}")
    return lines, max(0, len(stored) - MAX_LEDGER_JOB_RESULTS), unattributed


def _accept_commits(
    root: Path, decisions: list[dict[str, Any]], deadline: float
) -> tuple[list[str], str]:
    """The commits whose ``AIWorkHub-Request`` trailer names a request this session accepted."""

    accepted = {
        str(item.get("request_id")): str(item.get("task_id"))
        for item in decisions
        if item.get("decision") == "accepted"
    }
    if not accepted:
        return [], ""
    from . import accept_commit

    log = accept_commit._git(
        root,
        "log",
        f"--max-count={MAX_LEDGER_COMMITS_SCANNED}",
        "--format=%H%x1f%cI%x1f%(trailers:key=AIWorkHub-Request,valueonly,separator=%x2C)",
        timeout=_remaining(deadline),
    )
    if log.returncode != 0:
        raise OSError(f"git_log_exit_{log.returncode}")
    lines: list[str] = []
    found: set[str] = set()
    for entry in log.stdout.decode("utf-8", "replace").splitlines():
        sha, _, rest = entry.partition("\x1f")
        committed_at, _, requests = rest.partition("\x1f")
        for request_id in (value.strip() for value in requests.split(",")):
            if request_id in accepted:
                found.add(request_id)
                lines.append(f"- {sha[:12]} {_utc(committed_at)} {accepted[request_id]}")
    missing = len(accepted.keys() - found)
    note = (
        f"{missing} accepted without one in the newest {MAX_LEDGER_COMMITS_SCANNED} commits"
        if missing
        else ""
    )
    return lines, note


def _ledger_path(state: repository_state.RepositoryState, session: str) -> Path:
    """This session's own ledger file; the only ledger a brief ever reads."""

    return state.runtime_path / LEDGER_DIRNAME / f"{session}.json"


def _previous_compaction(path: Path, session: str) -> float:
    """Up to when this session's ledgers read all accept results (POSIX time); 0.0 without one."""

    if not path.is_file():
        return 0.0
    record = _read_job_record(path)
    if record.get("session_id") != session:
        return 0.0
    value = record.get("results_read_to")
    if value is None or value == "":
        return 0.0
    read_to = callback_store.parse_utc_timestamp(value)
    if read_to is None:
        raise ValueError("ledger_written_at_invalid")
    return read_to.timestamp()


def _write_ledger(path: Path, payload: dict[str, object]) -> None:
    """Publish the ledger atomically."""

    manager_loop._publish(path, json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def _prune_ledgers(path: Path) -> None:
    """Keep ``path`` and the newest other ledgers, ``MAX_LEDGER_FILES`` in all."""

    others: list[tuple[float, Path]] = []
    for other in path.parent.glob("*.json"):
        # A concurrent session's pruning may remove a file between the listing and here.
        with suppress(FileNotFoundError):
            if other.name != path.name:
                others.append((other.stat().st_mtime, other))
    others.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    for _written, stale in others[MAX_LEDGER_FILES - 1 :]:
        stale.unlink(missing_ok=True)


def session_ledger(state: repository_state.RepositoryState, session: str) -> tuple[str, str]:
    """``(handoff, last decisions)`` built from the canonical stores for ``session`` alone.

    No model and no network: the transcript store, the task store, the accept
    job directories and the local git log, all read-only, share one time budget.
    A source that fails is named in its own place. The ledger is stored per
    session, which is what "since the last compaction" is measured from; a
    failed write is named too.
    """

    root = state.root
    started = datetime.now(timezone.utc)
    deadline = time.monotonic() + LEDGER_BUDGET_SECONDS
    path = _ledger_path(state, session)
    problems: list[str] = []
    try:
        since = _previous_compaction(path, session)
    except (OSError, ValueError) as exc:
        since = 0.0
        problems.append(f"previous ledger {_failure(exc)}")

    unread: list[str] = []
    decisions: list[dict[str, Any]] = []
    decided = LedgerList("accept/reject decisions")
    try:
        decisions = _session_decisions(root, session, deadline)
        decided = LedgerList(
            decided.label,
            [
                f"- {item.get('decision')} {item.get('task_id')} {_utc(item.get('recorded_at'))}"
                for item in decisions
            ],
            note=f"only the newest {MAX_LEDGER_ROWS} read" if len(decisions) >= MAX_LEDGER_ROWS else "",
        )
    except Exception as exc:  # noqa: BLE001 - a failing source is stated, never fatal
        decided = LedgerList(decided.label, error=_failure(exc))
        unread.append("decisions")

    cards: list[tuple[str, str, str]] = []
    launched = LedgerList("cards launched")
    try:
        cards, capped = _launched_cards(root, session, deadline)
        launched = LedgerList(
            launched.label,
            [f"- [{status}] {task_id} {_utc(created)}" for created, task_id, status in cards],
            note=f"only the newest {MAX_LEDGER_CARDS_SCANNED} cards read" if capped else "",
        )
    except Exception as exc:  # noqa: BLE001 - as above
        launched = LedgerList(launched.label, error=_failure(exc))
        unread.append("launched cards")

    leases = LedgerList("callback leases in flight")
    try:
        rows = _callback_leases(root, session, deadline)
        leases = LedgerList(
            leases.label,
            rows,
            note=f"only the newest {MAX_LEDGER_ROWS} read" if len(rows) >= MAX_LEDGER_ROWS else "",
        )
    except Exception as exc:  # noqa: BLE001 - as above
        leases = LedgerList(leases.label, error=_failure(exc))

    # Which jobs and commits are this session's follows from the lists above.
    partial = f"incomplete: {', '.join(unread)} unavailable" if unread else ""
    results = LedgerList(
        "accept-job results since "
        + (_utc(datetime.fromtimestamp(since, timezone.utc).isoformat()) if since else "the session start")
    )
    # The next ledger's cutoff moves only past results this one read completely.
    read_to = datetime.fromtimestamp(since, timezone.utc).isoformat() if since else ""
    try:
        tasks = {task_id for _, task_id, _ in cards} | {str(item.get("task_id")) for item in decisions}
        rows, skipped, unattributed = _accept_results(root, tasks, since, deadline)
        notes = [
            partial,
            f"{skipped} older results not read" if skipped else "",
            f"{unattributed} unreadable results not attributed to a card" if unattributed else "",
        ]
        results = LedgerList(results.label, rows, note="; ".join(filter(None, notes)))
        if not skipped and not unread:
            read_to = started.isoformat()
    except Exception as exc:  # noqa: BLE001 - as above
        results = LedgerList(results.label, error=_failure(exc))

    commits = LedgerList("commits through accept")
    try:
        rows, missing = _accept_commits(root, decisions, deadline)
        notes = ["incomplete: decisions unavailable" if "decisions" in unread else "", missing]
        commits = LedgerList(commits.label, rows, note="; ".join(filter(None, notes)))
    except Exception as exc:  # noqa: BLE001 - as above
        commits = LedgerList(commits.label, error=_failure(exc))

    lists = (decided, launched, leases, results, commits)
    try:
        _write_ledger(
            path,
            {
                "schema_id": LEDGER_SCHEMA_ID,
                "session_id": session,
                "written_at": started.isoformat(),
                "results_read_to": read_to,
                "lists": [item.to_json() for item in lists],
            },
        )
    except Exception as exc:  # noqa: BLE001 - the brief names it and is still printed
        problems.append(f"ledger write {_failure(exc)}")
    try:
        _prune_ledgers(path)
    except Exception as exc:  # noqa: BLE001 - as above
        problems.append(f"old ledgers not pruned, {_failure(exc)}")

    if any(item.rows or item.error for item in lists):
        lines = [LEDGER_HEADING, *problems, *(line for item in lists for line in item.render())]
    else:
        lines = [NO_OWN_HANDOFF, *problems]
    context = LedgerList(
        "last decisions of this session",
        [
            f"- {item.get('decision')} {item.get('task_id')} request={item.get('request_id')}"
            f" paths={item.get('changed_path_count')}"
            + (f" failure={item['failure_category']}" if item.get("failure_category") else "")
            for item in decisions
        ],
    )
    return "\n".join(lines), "\n".join(context.render()) if decisions else ""


def _handoff_sections(
    store: manager_loop.SessionStore, state: repository_state.RepositoryState, origin_session: str
) -> tuple[str, str]:
    """``(handoff, last decisions)``: the recorded handoff, else the mechanical ledger.

    A fresh manager-loop handoff wins and nothing is built or written. The
    reason there is no handoff is stated, never dropped.
    """

    reason = ""
    try:
        own = latest_handoff(store, origin_session)
        if own:
            return own, ""
    except (manager_loop.ManagerLoopError, OSError, ValueError) as exc:
        reason = f"unavailable: {type(exc).__name__}: {exc}"
    # The id names a file: one the session store would refuse gets no ledger.
    if not manager_loop._SESSION_ID_RE.fullmatch(origin_session):
        return reason or NO_OWN_HANDOFF, ""
    try:
        handoff, decisions = session_ledger(state, origin_session)
    except Exception as exc:  # noqa: BLE001 - the rest of the brief is still worth printing
        handoff, decisions = f"{NO_OWN_HANDOFF}\nsession ledger {_failure(exc)}", ""
    return "\n".join(part for part in (reason, handoff) if part), decisions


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
        handoff, decisions = _handoff_sections(store, state, origin_session)
        builder = manager_loop.BriefBuilder.for_compaction(
            state.root, max_bytes=max_bytes, session_context=decisions
        )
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


__all__ = [
    "build_brief",
    "latest_handoff",
    "live_state",
    "main",
    "pending_accept_jobs",
    "session_ledger",
]


if __name__ == "__main__":
    raise SystemExit(main())
