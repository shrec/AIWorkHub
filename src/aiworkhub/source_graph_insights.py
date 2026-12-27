"""Bounded, repository-neutral reasoning signals for Source Graph queries.

This module distils the useful analytical layer from the proven
UltrafastSecp256k1 Source Graph without importing any project-specific packet,
curve, build-layout, or domain rules.  Every result is derived from canonical
AIWorkHub graph rows, bounded source snippets, or bounded Git history reads.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import platform_io


_TEST_PATH_RE = re.compile(r"(^|/)(tests?|specs?)(/|$)|(^|/)(test_|spec_)", re.IGNORECASE)
_TODO_RE = re.compile(r"\b(TODO|FIXME|HACK|XXX)\b[:\s-]*(.{0,180})", re.IGNORECASE)
_COMMENT_PREFIX_RE = re.compile(
    r"(?:^|\s)(?:#|//|/\*|\*|<!--|--|;|REM\s+)", re.IGNORECASE,
)
_BRANCH_RE = re.compile(r"\b(if|elif|else|switch|case|match|catch|except)\b|\?")
_LOOP_RE = re.compile(r"\b(for|while|loop)\b")
_SECURITY_RE = re.compile(
    r"\b(auth|credential|password|secret|token|permission|sandbox|signature|crypto)\b",
    re.IGNORECASE,
)


def candidate_files(matches: list[dict[str, Any]], *, limit: int) -> list[str]:
    files: list[str] = []
    for row in matches:
        path = str(row.get("file_path") or "")
        if path and path not in files:
            files.append(path)
        if len(files) >= max(1, limit):
            break
    return files


def call_edges(
    conn: sqlite3.Connection,
    files: list[str],
    *,
    limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not files:
        return [], []
    placeholders = ",".join("?" for _ in files)
    select = (
        "SELECT DISTINCT e.src_qualname AS caller_symbol, e.file_path AS caller_file, "
        "e.dst_name AS callee_symbol, e.dst_qualname, t.file_path AS callee_file, "
        "e.line, e.evidence_label, e.confidence FROM edges e "
        "LEFT JOIN entities t ON t.qualname=e.dst_qualname "
    )
    cap = max(1, limit)
    outgoing = [dict(row) for row in conn.execute(
        select + f"WHERE e.kind='calls' AND e.file_path IN ({placeholders}) "
        "ORDER BY e.confidence DESC, e.file_path, e.line LIMIT ?",
        (*files, cap),
    )]
    incoming = [dict(row) for row in conn.execute(
        select + f"WHERE e.kind='calls' AND t.file_path IN ({placeholders}) "
        "ORDER BY e.confidence DESC, t.file_path, e.line LIMIT ?",
        (*files, cap),
    )]
    return outgoing, incoming


def call_edges_for_symbols(
    conn: sqlite3.Connection,
    qualnames: list[str],
    *,
    limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return only call edges that touch the selected symbol authorities.

    A file can contain hundreds of unrelated functions.  ``slice`` is a
    symbol-level operation, so widening an exact target to every call in the
    containing file wastes response bytes and can send an agent toward the
    wrong implementation boundary.  Keep file-level expansion available to
    ``impact``/``trace`` while making the minimal slice exact.
    """

    selected = list(dict.fromkeys(item for item in qualnames if item))
    if not selected:
        return [], []
    placeholders = ",".join("?" for _ in selected)
    select = (
        "SELECT DISTINCT e.src_qualname AS caller_symbol, e.file_path AS caller_file, "
        "e.dst_name AS callee_symbol, e.dst_qualname, t.file_path AS callee_file, "
        "e.line, e.evidence_label, e.confidence FROM edges e "
        "LEFT JOIN entities t ON t.qualname=e.dst_qualname "
    )
    cap = max(1, limit)
    outgoing = [dict(row) for row in conn.execute(
        select + f"WHERE e.kind='calls' AND e.src_qualname IN ({placeholders}) "
        "ORDER BY e.confidence DESC, e.file_path, e.line LIMIT ?",
        (*selected, cap),
    )]
    incoming = [dict(row) for row in conn.execute(
        select + f"WHERE e.kind='calls' AND e.dst_qualname IN ({placeholders}) "
        "ORDER BY e.confidence DESC, e.file_path, e.line LIMIT ?",
        (*selected, cap),
    )]
    return outgoing, incoming


def _safe_lines(repo_root: Path, relative_path: str) -> list[str]:
    try:
        root = repo_root.resolve()
        target = (root / relative_path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return []
        return target.read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, ValueError):
        return []


# LIKE patterns bound per statement (far below SQLite's variable limit) and the
# most rows one statement may return; both only bound the work, the stem filter
# decides what is returned.
_LIKE_PATTERN_CHUNK = 200
_STEM_PATH_ROW_CAP = 20000
_EXACT_NAME_SUFFIXES = ("_test", ".test", ".spec")


def _like_escape(text: str) -> str:
    """Escape LIKE wildcards so a stem matches only its own characters."""

    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _exact_name_patterns(escaped_stem: str) -> list[str]:
    """LIKE patterns for test_<stem>.*, <stem>_test.*, <stem>.test.*, <stem>.spec.*."""

    return [
        f"%test\\_{escaped_stem}.%",
        f"%{escaped_stem}\\_test.%",
        f"%{escaped_stem}.test.%",
        f"%{escaped_stem}.spec.%",
    ]


def _exact_test_stem(path: str) -> str:
    """The stem an exactly named test file targets, or '' for any other path."""

    name = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    base, dot, _extension = name.rpartition(".")
    if not dot:
        return ""
    if base.startswith("test_"):
        return base[len("test_"):]
    for suffix in _EXACT_NAME_SUFFIXES:
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return ""


def _paths_like(conn: sqlite3.Connection, patterns: list[str]) -> set[str]:
    """Test/spec paths matching any LIKE pattern; the stem is in the SQL itself."""

    found: set[str] = set()
    ordered = sorted(set(patterns))
    for start in range(0, len(ordered), _LIKE_PATTERN_CHUNK):
        chunk = ordered[start:start + _LIKE_PATTERN_CHUNK]
        clause = " OR ".join("lower(file_path) LIKE ? ESCAPE '\\'" for _ in chunk)
        rows = conn.execute(
            "SELECT file_path FROM files WHERE (lower(file_path) LIKE '%test%' "
            "OR lower(file_path) LIKE '%spec%') AND (" + clause + ") "
            "ORDER BY file_path LIMIT ?",
            (*chunk, _STEM_PATH_ROW_CAP),
        ).fetchall()
        found.update(str(row[0]) for row in rows)
    return found


def _test_candidates(
    conn: sqlite3.Connection,
    files: list[str],
    matches: list[dict[str, Any]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    if not files:
        return []
    target_qualnames = {
        str(row.get("qualname") or "") for row in matches if row.get("qualname")
    }
    scored: dict[str, dict[str, Any]] = {}

    if target_qualnames:
        placeholders = ",".join("?" for _ in target_qualnames)
        rows = conn.execute(
            f"SELECT file_path, dst_qualname, COUNT(*) AS edge_count FROM edges "
            f"WHERE kind='calls' AND dst_qualname IN ({placeholders}) "
            "GROUP BY file_path, dst_qualname ORDER BY edge_count DESC LIMIT ?",
            (*sorted(target_qualnames), max(1, limit * 4)),
        ).fetchall()
        for row in rows:
            path = str(row["file_path"])
            if not _TEST_PATH_RE.search(path):
                continue
            entry = scored.setdefault(path, {"file_path": path, "score": 0, "reasons": []})
            entry["score"] += int(row["edge_count"]) * 4
            entry["reasons"].append(f"calls:{row['dst_qualname']}")

    stems = {Path(path).stem.lower().removeprefix("test_").removesuffix("_test") for path in files}
    # Short stems match too much to say anything; the same floor applies to the
    # SQL filter, the substring overlap and the exact-name rule.
    usable = sorted(stem for stem in stems if len(stem) >= 3)
    exact_bonus = 2 * (len(usable) + 1)
    # The stem is part of the SQL condition, so a repository with thousands of
    # test paths still yields every path that names a stem; the exactly named
    # patterns are looked up separately so a broad substring never hides them.
    stem_paths = _paths_like(conn, [f"%{_like_escape(stem)}%" for stem in usable])
    stem_paths |= _paths_like(conn, [
        pattern
        for stem in usable
        for pattern in _exact_name_patterns(_like_escape(stem))
    ])
    for path in sorted(stem_paths):
        lowered = path.lower()
        overlap = [stem for stem in usable if stem in lowered]
        if not overlap:
            continue
        entry = scored.setdefault(path, {"file_path": path, "score": 0, "reasons": []})
        entry["score"] += len(overlap) * 2
        if _exact_test_stem(path) in usable:
            entry["score"] += exact_bonus
        entry["reasons"].append("path_stem_match")

    results = sorted(scored.values(), key=lambda row: (-int(row["score"]), row["file_path"]))
    return results[: max(1, limit)]


def test_candidates(
    conn: sqlite3.Connection,
    files: list[str],
    matches: list[dict[str, Any]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Public bounded structural test mapping used by analytics modes."""

    return _test_candidates(conn, files, matches, limit=limit)


# NF-2026-03199: one walk may take a minute on a large history, so it is capped
# well above the measured 9-14 s; it runs outside the write transaction.
GIT_WALK_TIMEOUT_SECONDS = 60.0
# A failed or timed-out walk, and a moved HEAD, are retried at most this often.
GIT_WALK_RETRY_SECONDS = 6 * 3600.0
_GIT_WALK_KILL_TIMEOUT_SECONDS = 2.0
_GIT_ATTEMPT_META_KEY = "git_history_attempt"


def _end_git_process_tree(proc: subprocess.Popen[str]) -> None:
    """End the walk's whole process tree; the root is reaped, never left."""

    def tree_alive(identity: int) -> bool:
        # poll() reaps the root, so on POSIX only real survivors of its
        # process group still count.
        if proc.poll() is None:
            return True
        return not platform_io.is_windows() and platform_io.probe_process_group(identity)

    if tree_alive(proc.pid):
        platform_io.terminate_process_tree(
            proc.pid, timeout=_GIT_WALK_KILL_TIMEOUT_SECONDS, probe=tree_alive,
        )
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


def _run_git_walk(
    argv: list[str], cwd: Path, timeout: float,
) -> subprocess.CompletedProcess[str]:
    """Run one git walk; on timeout the whole process tree ends before return.

    ``subprocess.run`` kills only the root on timeout, and on Windows a child
    that still holds the output pipe then blocks the call indefinitely. The
    walk gets its own session (POSIX) so the tree is addressable as a group.
    """

    launch: dict[str, Any] = {} if platform_io.is_windows() else {"start_new_session": True}
    with subprocess.Popen(
        argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
        **launch,
    ) as proc:
        try:
            stdout, _ = proc.communicate(timeout=timeout)
        except BaseException:
            _end_git_process_tree(proc)
            try:
                proc.communicate(timeout=_GIT_WALK_KILL_TIMEOUT_SECONDS)
            except (subprocess.TimeoutExpired, OSError, ValueError):
                pass
            raise
        return subprocess.CompletedProcess(argv, proc.returncode, stdout or "", "")


def _read_git_attempt(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """The last recorded walk attempt, or None when absent or unreadable."""

    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key=?", (_GIT_ATTEMPT_META_KEY,)
        ).fetchone()
        attempt = json.loads(row["value"]) if row is not None else None
    except (sqlite3.Error, TypeError, ValueError, KeyError, IndexError):
        return None
    if (
        not isinstance(attempt, dict)
        or isinstance(attempt.get("at"), bool)
        or not isinstance(attempt.get("at"), (int, float))
        or not isinstance(attempt.get("ok"), bool)
    ):
        return None
    return attempt


def _git_walk_due(history_count: int, attempt: dict[str, Any] | None, now: float) -> bool:
    """Whether a changed or unknown HEAD may start a new walk now.

    With rows kept, a walk waits for the last attempt to age out; an unknown
    attempt walks (fail closed to the full check). An empty table walks at
    once unless a FAILED attempt is still younger than the retry window.
    """

    if attempt is None:
        return True
    age = now - float(attempt["at"])
    recent = 0 <= age < GIT_WALK_RETRY_SECONDS
    if history_count:
        return not recent
    return not (recent and attempt["ok"] is False)


def _kept_plan(
    head: str, reason: str, *, available: bool, attempt: dict[str, Any] | None,
) -> dict[str, Any]:
    """Plan that leaves the previous rows and head untouched."""

    return {
        "action": "kept", "delete_history": False, "rows": [], "head": head,
        "attempt": attempt,
        "result": {
            "available": available, "window": "90d", "reason": reason, "files": [],
        },
    }


def compute_git_metrics(
    conn: sqlite3.Connection,
    repo_root: Path,
    files: list[str],
    *,
    limit: int = 10000,
    now: float | None = None,
    walk_timeout: float | None = None,
) -> dict[str, Any]:
    """Run the bounded 90-day git walk OUTSIDE any held write transaction.

    The git subprocess -- ``rev-parse`` and, only when due, the
    ``git log --numstat`` walk -- happens here and nowhere else, so it never
    executes while the index write transaction holds the connection. The
    recorded HEAD oid is the generation key: an unchanged HEAD with rows
    returns a ``cached`` plan. A moved HEAD walks only when the last attempt
    is older than :data:`GIT_WALK_RETRY_SECONDS`; a failed or timed-out walk
    returns a ``kept`` plan that leaves the last good rows and head intact and
    records the attempt, so the next refresh does not repeat it. The returned
    plan is pure data; :func:`persist_git_metrics` applies it with SQLite-only
    work. Only reads run against ``conn`` here, never a write.
    """

    selected = files[: max(1, min(limit, 10000))]
    selected_set = set(selected)
    if not selected:
        return {
            "action": "noop", "delete_history": False, "rows": [], "head": "",
            "result": {"available": True, "window": "90d", "files": []},
        }
    if not (repo_root / ".git").exists():
        return {
            "action": "noop", "delete_history": False, "rows": [], "head": "",
            "result": {
                "available": False, "window": "90d",
                "reason": "not_git_repo", "files": [],
            },
        }
    try:
        head_result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=2, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "action": "noop", "delete_history": False, "rows": [], "head": "",
            "result": {
                "available": False, "window": "90d",
                "reason": type(exc).__name__, "files": [],
            },
        }
    head = head_result.stdout.strip() if head_result.returncode == 0 else ""
    prior = conn.execute("SELECT value FROM meta WHERE key='git_history_head'").fetchone()
    history_count = int(conn.execute("SELECT COUNT(*) FROM file_history").fetchone()[0])
    if head and prior is not None and prior["value"] == head and history_count:
        return {
            "action": "cached", "delete_history": False, "rows": [], "head": head,
            "result": {"available": True, "window": "90d", "cached": True, "files": []},
        }
    started_at = time.time() if now is None else now
    if not _git_walk_due(history_count, _read_git_attempt(conn), started_at):
        # No walk, no attempt row: the retry clock counts from the last real walk.
        return _kept_plan(
            head, "git_walk_throttled", available=history_count > 0, attempt=None,
        )
    failed_attempt = {"head": head, "at": started_at, "ok": False}
    try:
        result = _run_git_walk(
            [
                "git", "log", "--since=90 days", "--no-renames", "--format=@@%an",
                "--numstat", "--", ".",
            ],
            repo_root,
            GIT_WALK_TIMEOUT_SECONDS if walk_timeout is None else walk_timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _kept_plan(
            head, type(exc).__name__, available=False, attempt=failed_attempt,
        )
    if result.returncode != 0:
        return _kept_plan(
            head, f"git_exit_{result.returncode}", available=False,
            attempt=failed_attempt,
        )

    commits: Counter[str] = Counter()
    additions: Counter[str] = Counter()
    deletions: Counter[str] = Counter()
    authors: defaultdict[str, Counter[str]] = defaultdict(Counter)
    current_author = "unknown"
    for raw in result.stdout.splitlines():
        if raw.startswith("@@"):
            current_author = raw[2:].strip() or "unknown"
            continue
        parts = raw.split("\t", 2)
        if len(parts) != 3:
            continue
        added, deleted, path = parts
        if path not in selected_set:
            continue
        commits[path] += 1
        authors[path][current_author] += 1
        if added.isdigit():
            additions[path] += int(added)
        if deleted.isdigit():
            deletions[path] += int(deleted)

    rows: list[dict[str, Any]] = []
    for path in selected:
        primary = authors[path].most_common(1)
        rows.append({
            "file_path": path,
            "commit_file_touches_90d": commits[path],
            "lines_added_90d": additions[path],
            "lines_deleted_90d": deletions[path],
            "churn_90d": additions[path] + deletions[path],
            "authors_90d": len(authors[path]),
            "primary_author_90d": primary[0][0] if primary else None,
            "ownership_evidence": "git_commit_file_touches",
        })
    return {
        "action": "write", "delete_history": True, "rows": rows, "head": head,
        "attempt": {"head": head, "at": started_at, "ok": True},
        "result": {"available": True, "window": "90d", "files": rows},
    }


def persist_git_metrics(
    conn: sqlite3.Connection, plan: dict[str, Any]
) -> dict[str, Any]:
    """Apply a :func:`compute_git_metrics` plan inside the held write txn.

    Pure SQLite work -- no subprocess. Rewriting ``file_history`` and the HEAD
    generation marker is fast, so this is the only git-metrics step that runs
    while the index write transaction owns the connection. A ``cached``/
    ``noop``/``kept`` plan leaves history and head untouched (a failed walk
    keeps the last good rows); a ``write`` plan rematerialises byte-identical
    rows and records the new HEAD generation key. A plan carrying an
    ``attempt`` stores it in the single ``git_history_attempt`` meta row.
    """

    if plan.get("delete_history"):
        conn.execute("DELETE FROM file_history")
    for row in plan.get("rows", ()):  # type: ignore[assignment]
        conn.execute(
            "INSERT INTO file_history "
            "(file_path, commit_touches_90d, lines_added_90d, lines_deleted_90d, "
            "authors_90d, primary_author_90d, evidence) VALUES (?,?,?,?,?,?,?)",
            (
                row["file_path"], row["commit_file_touches_90d"],
                row["lines_added_90d"], row["lines_deleted_90d"],
                row["authors_90d"], row["primary_author_90d"],
                row["ownership_evidence"],
            ),
        )
    if plan.get("action") == "write" and plan.get("head"):
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('git_history_head', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (plan["head"],),
        )
    if plan.get("attempt"):
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_GIT_ATTEMPT_META_KEY, json.dumps(plan["attempt"], sort_keys=True)),
        )
    return plan["result"]


# NF-2026-03199: a scorecard measured within this age and with at most 1 % of
# the files changed since is reused by an incremental build.
QUALITY_REUSE_MAX_AGE_SECONDS = 3600.0
QUALITY_REUSE_MAX_CHANGED_PERCENT = 1


def reusable_quality_scorecard(
    previous: Any,
    *,
    incremental: bool,
    changed: int,
    removed: int,
    files_seen: int,
    finished_at: str,
    build_revision: str,
) -> dict[str, Any] | None:
    """The previous scorecard carried to this generation, or None to measure.

    A full build, a missing or other-revision scorecard always measures. A
    no-op generation reuses verbatim. Otherwise the files changed+removed since
    the scorecard was MEASURED (cumulative, ``changed_since_measured``) must be
    at most 1 % of ``files_seen`` and ``measured_at`` younger than one hour; an
    unreadable ``measured_at`` or count measures. The reused scorecard keeps
    its ``measured_at``, carries the new cumulative count and this generation's
    ``finished_at``.
    """

    if (
        not incremental
        or not isinstance(previous, dict) or not previous
        or previous.get("build_revision") != build_revision
    ):
        return None
    if changed == 0 and removed == 0:
        return {**previous, "finished_at": finished_at}
    base = previous.get("changed_since_measured", 0)
    if isinstance(base, bool) or not isinstance(base, int) or base < 0:
        return None
    try:
        age = (
            datetime.fromisoformat(finished_at)
            - datetime.fromisoformat(previous.get("measured_at"))
        ).total_seconds()
    except (TypeError, ValueError):
        return None
    cumulative = base + max(0, changed) + max(0, removed)
    if (
        not 0 <= age < QUALITY_REUSE_MAX_AGE_SECONDS
        or cumulative * 100 > QUALITY_REUSE_MAX_CHANGED_PERCENT * max(0, files_seen)
    ):
        return None
    return {**previous, "finished_at": finished_at, "changed_since_measured": cumulative}


def materialize_git_metrics(
    conn: sqlite3.Connection,
    repo_root: Path,
    files: list[str],
    *,
    limit: int = 10000,
) -> dict[str, Any]:
    """Refresh bounded 90-day history during indexing, never during a query.

    Retained as the single-call form for callers outside the index build. The
    build path splits this into :func:`compute_git_metrics` (the git walk, run
    with no write transaction held) and :func:`persist_git_metrics` (the
    SQLite-only apply). Calling both here in one connection is byte-identical to
    the prior monolithic behaviour.
    """

    return persist_git_metrics(
        conn, compute_git_metrics(conn, repo_root, files, limit=limit)
    )


def _git_metrics(conn: sqlite3.Connection, files: list[str], *, limit: int) -> dict[str, Any]:
    selected = files[: max(1, min(limit, 16))]
    if not selected:
        return {"available": True, "window": "90d", "files": []}
    placeholders = ",".join("?" for _ in selected)
    try:
        rows = [dict(row) for row in conn.execute(
            "SELECT file_path, commit_touches_90d AS commit_file_touches_90d, "
            "lines_added_90d, lines_deleted_90d, "
            "(lines_added_90d + lines_deleted_90d) AS churn_90d, authors_90d, "
            "primary_author_90d, evidence AS ownership_evidence FROM file_history "
            f"WHERE file_path IN ({placeholders}) ORDER BY churn_90d DESC, file_path",
            selected,
        )]
    except sqlite3.OperationalError:
        return {"available": False, "window": "90d", "reason": "not_materialized", "files": []}
    return {"available": True, "window": "90d", "files": rows}


def _symbol_metrics(
    conn: sqlite3.Connection,
    repo_root: Path,
    matches: list[dict[str, Any]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    lines_by_path: dict[str, list[str]] = {}
    for match in matches:
        if str(match.get("kind") or "") not in {
            "function", "method", "class", "struct", "union", "enum", "namespace",
        }:
            continue
        qualname = str(match.get("qualname") or "")
        if not qualname or qualname in seen:
            continue
        seen.add(qualname)
        path = str(match.get("file_path") or "")
        start = max(1, int(match.get("line_start") or 1))
        end = max(start, int(match.get("line_end") or start))
        lines = lines_by_path.get(path)
        if lines is None:
            lines = _safe_lines(repo_root, path)
            lines_by_path[path] = lines
        source = "\n".join(lines[start - 1:end])[:12000]
        branches = len(_BRANCH_RE.findall(source))
        loops = len(_LOOP_RE.findall(source))
        incoming = int(conn.execute(
            "SELECT COUNT(*) FROM edges WHERE kind='calls' AND dst_qualname=?", (qualname,)
        ).fetchone()[0])
        outgoing = int(conn.execute(
            "SELECT COUNT(*) FROM edges WHERE kind='calls' AND src_qualname=?", (qualname,)
        ).fetchone()[0])
        span = end - start + 1
        risk_reasons: list[str] = []
        if _SECURITY_RE.search(f"{qualname} {path}"):
            risk_reasons.append("security_sensitive_name_or_path")
        if branches >= 8:
            risk_reasons.append("branch_heavy")
        if span >= 120:
            risk_reasons.append("large_symbol")
        score = incoming * 4 + outgoing * 2 + loops * 3 + branches + min(span // 20, 10)
        rows.append({
            **match,
            "line_span": span,
            "incoming_calls": incoming,
            "outgoing_calls": outgoing,
            "loop_count": loops,
            "branch_count": branches,
            "priority_score": score,
            "risk_reasons": risk_reasons,
            "metrics_evidence": "deterministic_lexical_and_graph",
        })
        if len(rows) >= max(1, limit * 2):
            break
    rows.sort(key=lambda row: (-int(row["priority_score"]), str(row["qualname"])))
    return rows[: max(1, limit)]


def symbol_metrics(
    conn: sqlite3.Connection,
    repo_root: Path,
    matches: list[dict[str, Any]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Public deterministic symbol metrics over canonical graph evidence."""

    return _symbol_metrics(conn, repo_root, matches, limit=limit)


def _todos(repo_root: Path, files: list[str], *, limit: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in files:
        for line_number, line in enumerate(_safe_lines(repo_root, path), start=1):
            match = _TODO_RE.search(line)
            # A TODO-like identifier or string literal is not repository work
            # evidence.  Require an observed comment marker before the tag;
            # this stays language-neutral and deliberately conservative.
            if match and _COMMENT_PREFIX_RE.search(line[:match.start()]):
                rows.append({
                    "file_path": path,
                    "line": line_number,
                    "marker": match.group(1).upper(),
                    "text": match.group(2).strip(),
                })
                if len(rows) >= max(1, limit):
                    return rows
    return rows


def todos(repo_root: Path, files: list[str], *, limit: int) -> list[dict[str, Any]]:
    """Public bounded TODO/FIXME evidence for repository summaries."""

    return _todos(repo_root, files, limit=limit)


# The per-symbol metrics a focus reply carries ON the match row itself.  One
# row per symbol: ``ranked_symbols`` (full duplicate rows), ``hot_symbols`` (a
# projection of the same rows) and ``risks`` (another projection) used to
# restate every match up to three times in parallel lists that a reader then
# had to reconcile to find one line range; measured at 35% of focus bytes and
# used downstream twice in 27 sessions.
FOLDED_SYMBOL_METRIC_KEYS: tuple[str, ...] = (
    "priority_score", "incoming_calls", "outgoing_calls", "branch_count",
    "loop_count", "risk_reasons", "line_span", "metrics_evidence",
)


def _metric_row_identity(row: dict[str, Any]) -> tuple[str, str, int, int]:
    """The exact row a metrics row was computed from."""

    def line(raw: Any) -> int:
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    return (
        str(row.get("qualname") or ""),
        str(row.get("file_path") or ""),
        line(row.get("line_start")),
        line(row.get("line_end")),
    )


def fold_symbol_metrics(
    matches: list[dict[str, Any]], ranked: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return ``matches`` with each ranked row's metrics folded into its row.

    Rows without computed metrics (non-symbol kinds, or beyond the metrics
    limit) are returned unchanged, so the absence of ``priority_score`` on a
    row is itself truthful: it was not scored.

    The ranking order the old ``ranked_symbols`` list carried is not lost:
    ``_symbol_metrics`` orders by ``(-priority_score, qualname)`` and both keys
    ride on the folded row, so a reader recovers the exact former order by
    sorting the scored matches.
    """

    # ``_symbol_metrics`` de-duplicates by qualname alone, so a qualname that
    # occurs in two files is scored once.  Key the fold on the exact row
    # identity instead: the unscored twin then carries no metrics (truthful)
    # rather than inheriting the other file's line span and call counts.
    by_identity = {
        _metric_row_identity(row): row for row in ranked if row.get("qualname")
    }
    folded: list[dict[str, Any]] = []
    for match in matches:
        metrics = (
            by_identity.get(_metric_row_identity(match))
            if match.get("qualname") else None
        )
        if metrics is None:
            folded.append(match)
            continue
        folded.append({
            **match,
            **{key: metrics[key] for key in FOLDED_SYMBOL_METRIC_KEYS if key in metrics},
        })
    return folded


def focus_insights(
    conn: sqlite3.Connection,
    repo_root: Path,
    matches: list[dict[str, Any]],
    *,
    budget: int,
    include_git: bool = False,
) -> dict[str, Any]:
    """Focus evidence: metrics folded into ``matches``, tests, todos, next steps.

    ``git_signals`` (per-file churn/ownership over 90 days) is unrequested
    context on a focus call and is emitted only on ``include_git``; the
    ``churn``/``ownership``/``hotspots`` modes remain the on-demand surface.
    """

    files = candidate_files(matches, limit=min(12, budget))
    ranked = _symbol_metrics(conn, repo_root, matches, limit=min(12, budget))
    tests = _test_candidates(conn, files, matches, limit=min(8, budget))
    insights: dict[str, Any] = {
        "matches": fold_symbol_metrics(matches, ranked),
        "related_tests": tests,
        "todos": _todos(repo_root, files, limit=min(8, budget)),
        "recommended_next_steps": (
            [f"slice:{ranked[0]['qualname']}", f"context:{ranked[0]['file_path']}"]
            if ranked else []
        ),
    }
    if include_git:
        insights["git_signals"] = _git_metrics(conn, files, limit=min(12, budget))
    return insights


def slice_insights(
    conn: sqlite3.Connection,
    repo_root: Path,
    matches: list[dict[str, Any]],
    *,
    budget: int,
) -> dict[str, Any]:
    files = candidate_files(matches, limit=min(12, budget))
    qualnames = [
        str(row.get("qualname") or "")
        for row in matches
        if row.get("qualname")
    ]
    outgoing, incoming = call_edges_for_symbols(
        conn, qualnames, limit=min(50, budget),
    )
    return {
        "entry_symbols": _symbol_metrics(conn, repo_root, matches, limit=min(16, budget)),
        "outgoing_calls": outgoing,
        "incoming_calls": incoming,
        "related_tests": _test_candidates(conn, files, matches, limit=min(12, budget)),
    }


def trace_insights(
    conn: sqlite3.Connection,
    matches: list[dict[str, Any]],
    *,
    budget: int,
) -> dict[str, Any]:
    files = candidate_files(matches, limit=min(16, budget))
    outgoing, incoming = call_edges(conn, files, limit=min(64, budget))
    return {
        "outgoing_calls": outgoing,
        "incoming_calls": incoming,
        "related_tests": _test_candidates(conn, files, matches, limit=min(12, budget)),
        "trace_evidence": "resolved_call_edges_and_test_path_heuristics",
    }


def impact_insights(
    conn: sqlite3.Connection,
    repo_root: Path,
    matches: list[dict[str, Any]],
    *,
    budget: int,
) -> dict[str, Any]:
    files = candidate_files(matches, limit=min(24, budget))
    outgoing, incoming = call_edges(conn, files, limit=min(100, budget * 2))
    affected: dict[str, dict[str, Any]] = {
        path: {"file_path": path, "inbound": 0, "outbound": 0, "score": 0}
        for path in files
    }
    for edge in incoming:
        caller = str(edge.get("caller_file") or "")
        callee = str(edge.get("callee_file") or "")
        if callee in affected:
            affected[callee]["inbound"] += 1
            affected[callee]["score"] += 4
        if caller and caller not in affected:
            affected[caller] = {"file_path": caller, "inbound": 0, "outbound": 1, "score": 2}
    for edge in outgoing:
        caller = str(edge.get("caller_file") or "")
        callee = str(edge.get("callee_file") or "")
        if caller in affected:
            affected[caller]["outbound"] += 1
            affected[caller]["score"] += 2
        if callee and callee not in affected:
            affected[callee] = {"file_path": callee, "inbound": 1, "outbound": 0, "score": 4}
    ranked = sorted(affected.values(), key=lambda row: (-int(row["score"]), row["file_path"]))
    return {
        "affected_files": ranked[: max(1, budget)],
        "related_tests": _test_candidates(conn, files, matches, limit=min(16, budget)),
        "git_signals": _git_metrics(conn, files, limit=min(16, budget)),
        "impact_evidence": "bidirectional_resolved_calls_plus_bounded_git_history",
    }


__all__ = [
    "call_edges",
    "call_edges_for_symbols",
    "candidate_files",
    "focus_insights",
    "impact_insights",
    "materialize_git_metrics",
    "symbol_metrics",
    "slice_insights",
    "test_candidates",
    "todos",
    "trace_insights",
]
