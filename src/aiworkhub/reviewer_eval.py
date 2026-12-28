"""Reviewer recall and noise from recorded history -- deterministic and read-only.

``python -m aiworkhub.reviewer_eval --repo <path> [--json]``

Bug cases are NeedFix rows whose ``caused_by`` is a verified accepted-outcome
identity. The defective lines of each come from
``defect_attribution.blame_fix`` -- the same fix-commit + SZZ blame path
``attribute_needfix`` uses -- restricted to blamed commits that match the
caused-by card's own receipt, in that card's own line numbers. The reviewer
receipts the canonical store holds for that exact accepted request (read only
through ``prior_reviewer_receipts``) are matched against those lines.

Every case gets one outcome (caught, raised_as_nit, wrong_location, missed)
or is excluded as unknown(reason) or no_review; excluded cases are counted and
listed, never scored. Healthy control cards measure noise: the share of
accepted, never-blamed cards whose reviewers still raised a blocking finding.

Everything is derived from ``--repo``. No model, network or provider call is
made and nothing tracked is written: the only write is the bounded per-case
result cache under the repository's own git-ignored runtime state root.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import NormalDist
from types import SimpleNamespace
from typing import Any, Callable, Mapping, Sequence

from aiworkhub import (
    defect_attribution,
    needfix_store,
    quality_reviewer,
    repository_state,
    sdlc_outcome_metrics,
    task_store,
)
from aiworkhub import process_launcher_accepted_row_restore as accepted_row_restore
from aiworkhub.sdlc_attribution import _digest
from aiworkhub.sqlite_readonly import connect_readonly
from .platform_io import atomic_replace

SCHEMA_ID = "reviewer_eval.report.v1"
CACHE_SCHEMA_ID = "reviewer_eval.case_cache.v1"
# Bump whenever matching, classification or cached-row shape changes: it is
# part of every cache key, so an old generation is never read back.
MATCHING_RULE_VERSION = "reviewer_eval.matching.v1"
# A finding matches a defective line when its cited range comes within this
# many lines of it on the same (introducing-commit) path.
LINE_WINDOW = 5
CONTROL_MIN_AGE_DAYS = 14
# Same measure build_accepted_task_eval buckets complexity by: receipt evidence only.
CONTROL_SIZE_METRIC = "promoted_path_count"
CONTROL_AREA_RULE = "dominant_top_level_path_component"
CONTROL_TIE_BREAK = "task_id"
WORKER_HEADROOM_FRACTION = 0.25
CACHE_MAX_ENTRIES = 4096
MAX_ACCEPT_EVENTS = 50_000
MAX_NEEDFIX_ROWS = 50_000
SHORT_SHA = 12
SCORED_OUTCOMES: tuple[str, ...] = ("caught", "raised_as_nit", "wrong_location", "missed")
EXCLUDED_OUTCOMES: tuple[str, ...] = ("unknown", "no_review")
UNRECORDED_PROVIDER = "unrecorded"
PROVIDER_BASIS = "reviewer receipt report.provider (no model field is recorded in the receipt)"
_CACHE_SUBDIR = ("reviewer_eval", "cases")
_Z95 = NormalDist().inv_cdf(0.975)
_ADDED_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,(\d+))? @@")


class ReviewerEvalError(RuntimeError):
    """The evaluation was refused; the message names the cause (fail closed)."""


@dataclass(frozen=True)
class _Target:
    root: Path
    repository_id: str
    runtime_path: Path


# ---------------------------------------------------------------------------
# Read-only inputs
# ---------------------------------------------------------------------------


def _resolve_target(repo: str | Path) -> _Target:
    try:
        state = repository_state.inspect_repository(Path(repo))
    except repository_state.RepositoryStateError as exc:
        raise ReviewerEvalError(f"repository_unresolved:{type(exc).__name__}:{exc}") from exc
    try:
        readiness = task_store.storage_readiness(Path(state.root))
    except (task_store.TaskStoreError, OSError, ValueError) as exc:
        raise ReviewerEvalError(f"task_store_unreadable:{exc}") from exc
    if not readiness.ready:
        # prior_reviewer_receipts answers [] on an unreadable store; refusing
        # here keeps that from ever reading as "no_review".
        raise ReviewerEvalError(f"task_store_not_ready:{readiness.reason}")
    return _Target(Path(state.root), str(state.manifest.repo_id), Path(state.runtime_path))


def _read_accepted(target: _Target) -> tuple[list[dict[str, Any]], bool]:
    """Verified accepted identities, newest accept event first."""
    try:
        db_path = Path(task_store.canonical_db_path(target.root))
        conn = task_store._connect(db_path, readonly=True)
    except (sqlite3.Error, task_store.TaskStoreError, OSError, ValueError) as exc:
        raise ReviewerEvalError(f"task_store_unreadable:{exc}") from exc
    try:
        rows = [
            dict(row)
            for row in conn.execute(
                "SELECT event_id, task_id, event, payload_json, created_at FROM task_events "
                "WHERE event='accept_review' ORDER BY event_id DESC LIMIT ?",
                (MAX_ACCEPT_EVENTS + 1,),
            ).fetchall()
        ]
    except sqlite3.Error as exc:
        raise ReviewerEvalError(f"task_events_unreadable:{exc}") from exc
    finally:
        conn.close()
    accepted: list[dict[str, Any]] = []
    for event in rows[:MAX_ACCEPT_EVENTS]:
        identity = sdlc_outcome_metrics.accepted_outcome_identity(event, target.repository_id)
        if identity is not None:
            accepted.append({"identity": identity, "created_at": str(event.get("created_at") or "")})
    return accepted, len(rows) > MAX_ACCEPT_EVENTS


def _read_needfix(target: _Target) -> tuple[list[dict[str, Any]], bool]:
    path = target.root.joinpath(*needfix_store.NEEDFIX_DB_REL)
    if not path.is_file():
        raise ReviewerEvalError("needfix_store_missing")
    try:
        conn = connect_readonly(path)
    except (sqlite3.Error, OSError) as exc:
        raise ReviewerEvalError(f"needfix_store_unreadable:{exc}") from exc
    conn.row_factory = sqlite3.Row
    try:
        raw_rows = conn.execute(
            "SELECT * FROM needfix ORDER BY id LIMIT ?", (MAX_NEEDFIX_ROWS + 1,)
        ).fetchall()
    except sqlite3.Error as exc:
        raise ReviewerEvalError(f"needfix_store_unreadable:{exc}") from exc
    finally:
        conn.close()
    rows: list[dict[str, Any]] = []
    for row in raw_rows[:MAX_NEEDFIX_ROWS]:
        keys = row.keys()
        caused_raw = row["caused_by_json"] if "caused_by_json" in keys else None
        try:
            caused = json.loads(caused_raw) if caused_raw else None
        except (TypeError, ValueError):
            caused = None
        converted = row["converted_task_id"] if "converted_task_id" in keys else None
        rows.append(
            {
                "id": str(row["id"]),
                "converted_task_id": str(converted or "").strip(),
                "caused_by": caused,
            }
        )
    return rows, len(raw_rows) > MAX_NEEDFIX_ROWS


def _receipt_reader(root: Path) -> Callable[[str, str], list[dict[str, Any]]]:
    """Reviewer reports for one accepted request, read only via prior_reviewer_receipts."""
    from aiworkhub import process_launcher  # the bounds live on ProcessManager

    manager = process_launcher.ProcessManager
    reader_self = SimpleNamespace(
        repo=root,
        _PRIOR_REVIEW_MAX_REVIEWER_CARDS=manager._PRIOR_REVIEW_MAX_REVIEWER_CARDS,
        _PRIOR_REVIEW_MAX_TERMINAL_EVENTS=manager._PRIOR_REVIEW_MAX_TERMINAL_EVENTS,
    )

    def read(task_id: str, request_id: str) -> list[dict[str, Any]]:
        # exclude_request_id="" excludes nothing: every report kept names a request.
        reports, _hashes = accepted_row_restore.prior_reviewer_receipts(reader_self, task_id, "")
        selected = [
            {
                "lens": str(report.get("lens") or ""),
                "reviewer_task_id": str(report.get("reviewer_task_id") or ""),
                "reviewer_request_id": str(report.get("reviewer_request_id") or ""),
                "provider": str(report.get("reviewer_provider") or "") or UNRECORDED_PROVIDER,
                "packet_sha256": str(report.get("packet_sha256") or ""),
                "findings": [
                    dict(item) for item in report.get("findings") or [] if isinstance(item, Mapping)
                ],
            }
            # Only reviewers of the accepted request judged the bytes that landed.
            for report in reports
            if str(report.get("target_request_id") or "") == request_id
        ]
        selected.sort(
            key=lambda r: (r["lens"], r["reviewer_task_id"], r["reviewer_request_id"], r["packet_sha256"])
        )
        return selected

    return read


def _bug_cases(
    target: _Target,
    needfix_rows: Sequence[Mapping[str, Any]],
    accepted: Sequence[Mapping[str, Any]],
    read_reports: Callable[[str, str], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    identities = [entry["identity"] for entry in accepted]
    cases: list[dict[str, Any]] = []
    for row in needfix_rows:
        caused = row["caused_by"]
        cause_key = sdlc_outcome_metrics._verified_identity_key(caused, target.repository_id)
        if cause_key is None:
            continue
        fix_task_id = row["converted_task_id"]
        fix_identity = (
            defect_attribution._find_identity_for_task(identities, fix_task_id, target.repository_id)
            if fix_task_id
            else None
        )
        cases.append(
            {
                "needfix_id": row["id"],
                "caused_by": caused,
                "cause_key": cause_key,
                "fix_task_id": fix_task_id,
                "fix_identity": fix_identity,
                "reports": read_reports(str(caused["task_id"]), str(caused["request_id"])),
            }
        )
    return cases


# ---------------------------------------------------------------------------
# Matching (MATCHING_RULE_VERSION)
# ---------------------------------------------------------------------------


def _is_line(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _finding_location(finding: Mapping[str, Any]) -> tuple[str, int, int] | None:
    reference = finding.get("evidence_reference")
    source: Mapping[str, Any] = finding
    if isinstance(reference, Mapping) and reference.get("kind") == "source":
        source = reference
    path = source.get("path")
    start = source.get("line_start")
    end = source.get("line_end")
    if end is None:
        end = start
    if not path or not _is_line(start) or not _is_line(end) or end < start:
        return None
    return defect_attribution._norm(str(path)), int(start), int(end)


def _is_blocking(finding: Mapping[str, Any]) -> bool:
    severity = str(finding.get("severity") or "").strip()
    if severity not in quality_reviewer.BLOCKING_FINDING_SEVERITIES:
        return False
    actionable = finding.get("actionable")
    if actionable is None:
        actionable = str(finding.get("disposition") or "defect").strip() == "defect"
    return actionable is True


def _hits(location: tuple[str, int, int] | None, ranges: Mapping[str, Sequence[Sequence[int]]]) -> bool:
    if location is None:
        return False
    path, start, end = location
    return any(
        start - LINE_WINDOW <= int(span[1]) and end + LINE_WINDOW >= int(span[0])
        for span in ranges.get(path, ())
    )


def classify(
    findings: Sequence[Mapping[str, Any]], ranges: Mapping[str, Sequence[Sequence[int]]]
) -> str:
    """caught > raised_as_nit > wrong_location > missed, for one set of findings."""
    blocking_any = blocking_hit = nit_hit = False
    for finding in findings:
        hit = _hits(_finding_location(finding), ranges)
        if _is_blocking(finding):
            blocking_any = True
            blocking_hit = blocking_hit or hit
        elif hit:
            nit_hit = True
    if blocking_hit:
        return "caught"
    if nit_hit:
        return "raised_as_nit"
    if blocking_any:
        return "wrong_location"
    return "missed"


def _slices(reports: Sequence[Mapping[str, Any]]) -> tuple[dict[str, list], dict[str, list]]:
    by_lens: dict[str, list] = {}
    by_provider: dict[str, list] = {}
    for report in reports:
        by_lens.setdefault(report["lens"], []).extend(report["findings"])
        by_provider.setdefault(report["provider"], []).extend(report["findings"])
    return by_lens, by_provider


def _all_findings(reports: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [finding for report in reports for finding in report["findings"]]


# ---------------------------------------------------------------------------
# Per-case derivation (git work; runs in the pool)
# ---------------------------------------------------------------------------


def case_cache_key(case: Mapping[str, Any], fix_commit: str) -> str:
    fix_receipt = (case.get("fix_identity") or {}).get("accepted_outcome_receipt") or {}
    return _digest(
        {
            "case": {
                "needfix_id": case["needfix_id"],
                "caused_by": case["cause_key"],
                "fix_task_id": case["fix_task_id"],
                "fix_receipt_id": str(fix_receipt.get("receipt_id") or ""),
            },
            "receipts": sorted(_digest(report) for report in case["reports"]),
            "fix_commit": fix_commit,
            "matching_rule_version": MATCHING_RULE_VERSION,
        }
    )


def _derive_case(root: Path, repository_id: str, case: Mapping[str, Any]) -> dict[str, Any]:
    """Defective lines of one case and its outcomes; ``{"reason"}`` when unknown."""
    caused = case["caused_by"]
    fix_hashes = case["fix_identity"]["accepted_outcome_receipt"].get("changed_path_hashes") or {}
    blame = defect_attribution.blame_fix(root, fix_hashes)
    if blame["reason"] is not None:
        return {"reason": blame["reason"]}
    index = defect_attribution._receipt_hash_index([caused], repository_id)
    cause_commits: set[str] = set()
    try:
        for commit in sorted({line.commit for line in blame["lines"]}):
            matched = defect_attribution._match_commit_to_identity_key(root, commit, index)
            if isinstance(matched, str):
                cause_commits.add(commit)
    except defect_attribution.AttributionError as exc:
        return {"reason": f"git_error:{exc}"}
    if not cause_commits:
        return {"reason": "defect_lines_not_in_cause"}
    ranges = defect_attribution.blamed_line_ranges(blame["lines"], commits=cause_commits)
    reports = case["reports"]
    by_lens, by_provider = _slices(reports)
    introducing = sorted(cause_commits)
    return {
        "outcome": classify(_all_findings(reports), ranges),
        "by_lens": {name: classify(items, ranges) for name, items in sorted(by_lens.items())},
        "by_provider": {name: classify(items, ranges) for name, items in sorted(by_provider.items())},
        "head": introducing[0][:SHORT_SHA],
        "introducing_commits": [commit[:SHORT_SHA] for commit in introducing],
        "defect_ranges": {path: [list(span) for span in spans] for path, spans in ranges.items()},
    }


def _case_row(case: Mapping[str, Any]) -> dict[str, Any]:
    caused = case["caused_by"]
    receipt = caused["accepted_outcome_receipt"]
    return {
        "needfix_id": case["needfix_id"],
        "task_id": str(caused["task_id"]),
        "request_id": str(caused["request_id"]),
        "fix_task_id": case["fix_task_id"],
        "outcome": None,
        "reason": None,
        "base": str(receipt.get("base_oid") or "")[:SHORT_SHA],
        "head": None,
        "fix": None,
        "reviewer_receipts": len(case["reports"]),
        "by_lens": {},
        "by_provider": {},
        "introducing_commits": [],
        "defect_ranges": {},
        "control_task_id": None,
    }


def _exclude(row: dict[str, Any], outcome: str, reason: str) -> dict[str, Any]:
    row["outcome"] = outcome
    row["reason"] = reason
    return row


def _evaluate_case(
    root: Path, repository_id: str, case: Mapping[str, Any], cache: "_CaseCache"
) -> tuple[dict[str, Any], str, str | None, dict[str, Any] | None]:
    """(row, cache status, cache key, result to store). Never writes."""
    row = _case_row(case)
    if not case["reports"]:
        return _exclude(row, "no_review", "no_reviewer_receipt_for_accepted_request"), "skipped", None, None
    if not case["fix_task_id"]:
        return _exclude(row, "unknown", "not_converted"), "skipped", None, None
    if case["fix_identity"] is None:
        return _exclude(row, "unknown", "fix_receipt_unavailable"), "skipped", None, None
    fix_hashes = case["fix_identity"]["accepted_outcome_receipt"].get("changed_path_hashes") or {}
    try:
        fix_commit = defect_attribution._find_landing_commit(root, fix_hashes)
    except defect_attribution.AttributionError as exc:
        return _exclude(row, "unknown", f"git_error:{exc}"), "skipped", None, None
    if fix_commit is None:
        return _exclude(row, "unknown", "fix_commit_not_found"), "skipped", None, None
    row["fix"] = fix_commit[:SHORT_SHA]
    key = case_cache_key(case, fix_commit)
    cached = cache.load(key)
    if cached is not None:
        row.update(cached)
        return row, "hit", key, None
    derived = _derive_case(root, repository_id, case)
    if "reason" in derived:
        # Unknown is never cached: the next run re-checks it.
        return _exclude(row, "unknown", str(derived["reason"])), "miss", key, None
    row.update(derived)
    return row, "miss", key, derived


def default_worker_count() -> int:
    """Threads for the git-bound per-case work, leaving WORKER_HEADROOM_FRACTION idle."""
    return max(1, int((os.cpu_count() or 1) * (1.0 - WORKER_HEADROOM_FRACTION)))


def _run_cases(
    target: _Target, cases: Sequence[Mapping[str, Any]], cache: "_CaseCache", workers: int
) -> list[tuple[dict[str, Any], str, str | None, dict[str, Any] | None]]:
    if workers <= 1 or len(cases) <= 1:
        return [_evaluate_case(target.root, target.repository_id, case, cache) for case in cases]
    with ThreadPoolExecutor(max_workers=min(workers, len(cases))) as pool:
        futures = [
            pool.submit(_evaluate_case, target.root, target.repository_id, case, cache)
            for case in cases
        ]
        return [future.result() for future in futures]


# ---------------------------------------------------------------------------
# Incremental cache (bounded, generation-keyed, measured)
# ---------------------------------------------------------------------------


class _CaseCache:
    """Per-case results keyed by sha256; reads from any thread, writes from the caller's."""

    def __init__(
        self,
        directory: Path | None,
        disabled_reason: str | None,
        *,
        accepts: Callable[[Mapping[str, Any]], bool] | None = None,
    ) -> None:
        self.directory = directory
        self.disabled_reason = disabled_reason
        # Which stored results are readable back; phase 1 keeps scored outcomes only.
        self.accepts = accepts or (lambda result: result.get("outcome") in SCORED_OUTCOMES)
        self.writes = 0
        self.evicted = 0
        self.write_errors = 0

    def load(self, key: str) -> dict[str, Any] | None:
        if self.directory is None:
            return None
        try:
            entry = json.loads((self.directory / f"{key}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if (
            not isinstance(entry, Mapping)
            or entry.get("schema_id") != CACHE_SCHEMA_ID
            or entry.get("key") != key
            or entry.get("matching_rule_version") != MATCHING_RULE_VERSION
        ):
            return None
        result = entry.get("result")
        if not isinstance(result, Mapping) or not self.accepts(result):
            return None
        return dict(result)

    def store(self, key: str, result: Mapping[str, Any]) -> None:
        if self.directory is None:
            return
        entry = {
            "schema_id": CACHE_SCHEMA_ID,
            "key": key,
            "matching_rule_version": MATCHING_RULE_VERSION,
            "result": dict(result),
        }
        final = self.directory / f"{key}.json"
        partial = self.directory / f"{key}.json.partial"
        try:
            partial.write_text(json.dumps(entry, sort_keys=True, separators=(",", ":")), encoding="utf-8")
            atomic_replace(partial, final)
            self.writes += 1
        except OSError:
            self.write_errors += 1

    def evict(self) -> None:
        """Keep at most CACHE_MAX_ENTRIES entries, dropping the oldest-written first."""
        if self.directory is None:
            return
        try:
            entries = sorted((path.stat().st_mtime_ns, path.name, path) for path in self.directory.glob("*.json"))
        except OSError:
            self.write_errors += 1
            return
        for _mtime, _name, path in entries[: max(0, len(entries) - CACHE_MAX_ENTRIES)]:
            try:
                path.unlink()
                self.evicted += 1
            except OSError:
                self.write_errors += 1


def _open_cache(
    target: _Target,
    enabled: bool,
    *,
    subdir: Sequence[str] = _CACHE_SUBDIR,
    accepts: Callable[[Mapping[str, Any]], bool] | None = None,
) -> _CaseCache:
    """A bounded cache under ``subdir`` of the git-ignored runtime root, or a disabled one.

    ``subdir`` and ``accepts`` let later evaluation phases keep their own
    generations beside phase 1's without restating the gitignore check.
    """
    if not enabled:
        return _CaseCache(None, "disabled_by_caller", accepts=accepts)
    runtime = target.runtime_path
    if not runtime.is_dir():
        return _CaseCache(None, "state_root_missing", accepts=accepts)
    try:
        relative = runtime.relative_to(target.root).as_posix()
    except ValueError:
        return _CaseCache(None, "state_root_outside_repository", accepts=accepts)
    try:
        defect_attribution._run_git(["check-ignore", "-q", "--", relative], cwd=target.root)
    except defect_attribution.AttributionError:
        return _CaseCache(None, "state_root_not_gitignored", accepts=accepts)
    directory = runtime.joinpath(*subdir)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _CaseCache(None, f"cache_dir_unwritable:{type(exc).__name__}", accepts=accepts)
    return _CaseCache(directory, None, accepts=accepts)


# ---------------------------------------------------------------------------
# Controls
# ---------------------------------------------------------------------------


def _parse_time(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _area(paths: Sequence[str]) -> str:
    counts: dict[str, int] = {}
    for path in paths:
        top = defect_attribution._norm(str(path)).split("/", 1)[0]
        counts[top] = counts.get(top, 0) + 1
    if not counts:
        return ""
    return min(counts, key=lambda name: (-counts[name], name))


def _added_line_count(root: Path, parent: str, commit: str, path: str) -> int:
    diff = defect_attribution._run_git(
        ["-c", "diff.mnemonicPrefix=false", "diff", "-U0", "--no-color", parent, commit, "--", path],
        cwd=root,
    )
    total = 0
    for line in diff.splitlines():
        match = _ADDED_HUNK_RE.match(line)
        if match:
            total += int(match.group(1)) if match.group(1) is not None else 1
    return total


def _head_blame_count(root: Path, commit: str, path: str) -> int:
    output = defect_attribution._run_git(["blame", "--porcelain", "HEAD", "--", path], cwd=root)
    return sum(
        1
        for line in output.splitlines()
        if defect_attribution._BLAME_HEADER_RE.match(line) and line.split(" ", 1)[0] == commit
    )


def _survives_at_head(root: Path, receipt: Mapping[str, Any]) -> bool:
    """Every line the card's landing commit added still blames to it at HEAD."""
    hashes = receipt.get("changed_path_hashes")
    if not isinstance(hashes, Mapping) or not hashes:
        return False
    checked = 0
    try:
        landing = defect_attribution._find_landing_commit(root, hashes)
        if landing is None:
            return False
        parent = defect_attribution._first_parent(root, landing)
        if parent is None:
            return False
        for path in sorted(str(p) for p, digest in hashes.items() if digest is not None):
            added = _added_line_count(root, parent, landing, path)
            if added == 0:
                continue
            if _head_blame_count(root, landing, path) != added:
                return False
            checked += 1
    except defect_attribution.AttributionError:
        return False
    return checked > 0  # nothing checkable is not evidence of health


def _control_reports(
    root: Path,
    identity: Mapping[str, Any],
    read_reports: Callable[[str, str], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    reports = read_reports(str(identity["task_id"]), str(identity["request_id"]))
    if not reports or not _survives_at_head(root, identity["accepted_outcome_receipt"]):
        return []
    return reports


def _control_row(candidate: Mapping[str, Any], reports: Sequence[Mapping[str, Any]], needfix_id: str) -> dict[str, Any]:
    by_lens, by_provider = _slices(reports)
    blocking = sum(1 for finding in _all_findings(reports) if _is_blocking(finding))
    return {
        "task_id": candidate["task_id"],
        "request_id": str(candidate["identity"]["request_id"]),
        "paired_needfix_id": needfix_id,
        "size": candidate["size"],
        "area": candidate["area"],
        "reviewer_receipts": len(reports),
        "blocking_findings": blocking,
        "noisy": blocking > 0,
        "by_lens": {name: any(_is_blocking(f) for f in items) for name, items in sorted(by_lens.items())},
        "by_provider": {
            name: any(_is_blocking(f) for f in items) for name, items in sorted(by_provider.items())
        },
    }


def _pair_controls(
    target: _Target,
    cases: Sequence[Mapping[str, Any]],
    rows: Sequence[dict[str, Any]],
    accepted: Sequence[Mapping[str, Any]],
    named_task_ids: set[str],
    read_reports: Callable[[str, str], list[dict[str, Any]]],
    now: datetime,
) -> tuple[list[dict[str, Any]], list[str], int]:
    """One healthy control per scored case: same area, nearest size, task-id tie-break.

    Sequential on purpose: candidates are checked lazily in preference order
    and the walk stops at the first eligible one, so the number of checks is
    small and reported (``control_candidates_checked``); unpaired cases are
    reported, never padded.
    """
    latest: dict[str, Mapping[str, Any]] = {}
    for entry in accepted:  # newest accept event first
        latest.setdefault(str(entry["identity"]["task_id"]), entry)
    cutoff = now - timedelta(days=CONTROL_MIN_AGE_DAYS)
    pool: list[dict[str, Any]] = []
    for task_id in sorted(latest):
        if task_id in named_task_ids:
            continue
        accepted_at = _parse_time(str(latest[task_id]["created_at"]))
        if accepted_at is None or accepted_at > cutoff:
            continue
        identity = latest[task_id]["identity"]
        paths = list(identity["accepted_outcome_receipt"].get("promoted_paths") or [])
        pool.append({"task_id": task_id, "identity": identity, "size": len(paths), "area": _area(paths)})
    case_by_id = {case["needfix_id"]: case for case in cases}
    eligible: dict[str, list[dict[str, Any]]] = {}
    used: set[str] = set()
    controls: list[dict[str, Any]] = []
    unpaired: list[str] = []
    for row in rows:
        if row["outcome"] not in SCORED_OUTCOMES:
            continue
        receipt = case_by_id[row["needfix_id"]]["caused_by"]["accepted_outcome_receipt"]
        paths = list(receipt.get("promoted_paths") or [])
        size, area = len(paths), _area(paths)
        ranked = sorted(
            (c for c in pool if c["area"] == area and c["task_id"] not in used),
            key=lambda c: (abs(c["size"] - size), c["task_id"]),
        )
        chosen = None
        for candidate in ranked:
            if candidate["task_id"] not in eligible:
                eligible[candidate["task_id"]] = _control_reports(
                    target.root, candidate["identity"], read_reports
                )
            if eligible[candidate["task_id"]]:
                chosen = candidate
                break
        if chosen is None:
            unpaired.append(row["needfix_id"])
            continue
        used.add(chosen["task_id"])
        row["control_task_id"] = chosen["task_id"]
        controls.append(_control_row(chosen, eligible[chosen["task_id"]], row["needfix_id"]))
    return controls, unpaired, len(eligible)


# ---------------------------------------------------------------------------
# Statistics and report
# ---------------------------------------------------------------------------


def wilson_interval(successes: int, trials: int) -> tuple[float, float] | None:
    """Wilson score 95% interval; None when there are no trials (never 0)."""
    if trials <= 0:
        return None
    p = successes / trials
    z2 = _Z95 * _Z95
    denominator = 1.0 + z2 / trials
    center = (p + z2 / (2 * trials)) / denominator
    half = _Z95 * math.sqrt(p * (1 - p) / trials + z2 / (4 * trials * trials)) / denominator
    return round(max(0.0, center - half), 6), round(min(1.0, center + half), 6)


def _rate(numerator: int, denominator: int) -> dict[str, Any]:
    interval = wilson_interval(numerator, denominator)
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": round(numerator / denominator, 6) if denominator > 0 else None,
        "wilson95": list(interval) if interval is not None else None,
    }


def _split_rates(rows: Sequence[Mapping[str, Any]], field: str, hit: Callable[[Any], bool]) -> dict[str, Any]:
    totals: dict[str, int] = {}
    hits: dict[str, int] = {}
    for row in rows:
        for name, value in (row.get(field) or {}).items():
            totals[name] = totals.get(name, 0) + 1
            hits[name] = hits.get(name, 0) + int(hit(value))
    return {name: _rate(hits[name], totals[name]) for name in sorted(totals)}


def evaluate(
    repo: str | Path,
    *,
    max_workers: int | None = None,
    use_cache: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Recall and noise for ``repo``; raises ReviewerEvalError naming any refusal."""
    target = _resolve_target(repo)
    moment = now or datetime.now(timezone.utc)
    accepted, accept_cut = _read_accepted(target)
    needfix_rows, needfix_cut = _read_needfix(target)
    read_reports = _receipt_reader(target.root)
    cases = _bug_cases(target, needfix_rows, accepted, read_reports)
    cache = _open_cache(target, use_cache)
    workers = default_worker_count() if max_workers is None else max(1, int(max_workers))

    rows: list[dict[str, Any]] = []
    hits = misses = 0
    for row, status, key, result in _run_cases(target, cases, cache, workers):
        rows.append(row)
        if status == "hit":
            hits += 1
        elif status == "miss":
            misses += 1
            if key is not None and result is not None:
                cache.store(key, result)
    cache.evict()

    named = {
        str(row["caused_by"].get("task_id") or "")
        for row in needfix_rows
        if isinstance(row["caused_by"], Mapping)
    }
    controls, unpaired, checked = _pair_controls(
        target, cases, rows, accepted, named, read_reports, moment
    )

    scored = [row for row in rows if row["outcome"] in SCORED_OUTCOMES]
    excluded = [row for row in rows if row["outcome"] in EXCLUDED_OUTCOMES]
    caught = sum(1 for row in scored if row["outcome"] == "caught")
    return {
        "schema_id": SCHEMA_ID,
        "readonly": True,
        "repository_id": target.repository_id,
        "matching_rule_version": MATCHING_RULE_VERSION,
        "line_window": LINE_WINDOW,
        "blocking_severities": sorted(quality_reviewer.BLOCKING_FINDING_SEVERITIES),
        "provider_basis": PROVIDER_BASIS,
        "population": {
            "bug_cases": len(rows),
            "scored": len(scored),
            "accept_events_truncated": accept_cut,
            "needfix_rows_truncated": needfix_cut,
        },
        "outcome_counts": {
            name: sum(1 for row in rows if row["outcome"] == name)
            for name in SCORED_OUTCOMES + EXCLUDED_OUTCOMES
        },
        "recall": {
            "overall": _rate(caught, len(scored)),
            "by_lens": _split_rates(scored, "by_lens", lambda value: value == "caught"),
            "by_provider": _split_rates(scored, "by_provider", lambda value: value == "caught"),
        },
        "noise": {
            "overall": _rate(sum(1 for c in controls if c["noisy"]), len(controls)),
            "by_lens": _split_rates(controls, "by_lens", bool),
            "by_provider": _split_rates(controls, "by_provider", bool),
        },
        "cases": rows,
        "excluded": {
            "count": len(excluded),
            "cases": [
                {"needfix_id": row["needfix_id"], "outcome": row["outcome"], "reason": row["reason"]}
                for row in excluded
            ],
        },
        "controls": controls,
        "unpaired": unpaired,
        "control_policy": {
            "min_age_days": CONTROL_MIN_AGE_DAYS,
            "size_metric": CONTROL_SIZE_METRIC,
            "area_rule": CONTROL_AREA_RULE,
            "tie_break": CONTROL_TIE_BREAK,
            "control_candidates_checked": checked,
        },
        "cache": {
            "enabled": cache.directory is not None,
            "disabled_reason": cache.disabled_reason,
            "hits": hits,
            "misses": misses,
            "writes": cache.writes,
            "evicted": cache.evicted,
            "write_errors": cache.write_errors,
            "max_entries": CACHE_MAX_ENTRIES,
        },
        "workers": workers,
    }


def _format_rate(stat: Mapping[str, Any]) -> str:
    base = f"{stat['numerator']}/{stat['denominator']}"
    if stat["rate"] is None:
        return f"{base} (no data)"
    low, high = stat["wilson95"]
    return f"{base} = {stat['rate']:.3f} [95% {low:.3f}-{high:.3f}]"


def render_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"reviewer_eval repository={report['repository_id']} rule={report['matching_rule_version']} "
        f"window=+-{report['line_window']}",
    ]
    for metric in ("recall", "noise"):
        lines.append(f"{metric}: {_format_rate(report[metric]['overall'])}")
        for split in ("by_lens", "by_provider"):
            for name, stat in report[metric][split].items():
                lines.append(f"  {split[3:]} {name}: {_format_rate(stat)}")
    lines.append("cases:")
    for row in report["cases"]:
        outcome = row["outcome"] if row["reason"] is None else f"{row['outcome']}({row['reason']})"
        lines.append(
            f"  {row['needfix_id']} {outcome} task={row['task_id']} fix_task={row['fix_task_id']} "
            f"base={row['base'] or '-'} head={row['head'] or '-'} fix={row['fix'] or '-'} "
            f"control={row['control_task_id'] or '-'}"
        )
    lines.append(f"excluded: {report['excluded']['count']}")
    lines.append(f"unpaired: {', '.join(report['unpaired']) or '-'}")
    cache = report["cache"]
    lines.append(
        f"cache: enabled={cache['enabled']} hits={cache['hits']} misses={cache['misses']}"
        + (f" disabled_reason={cache['disabled_reason']}" if cache["disabled_reason"] else "")
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aiworkhub.reviewer_eval",
        description="Reviewer recall and noise from recorded history (read-only, deterministic).",
    )
    parser.add_argument("--repo", required=True, help="repository root to evaluate")
    parser.add_argument("--json", action="store_true", help="emit the full report as JSON")
    parser.add_argument("--no-cache", action="store_true", help="re-derive every case")
    parser.add_argument("--workers", type=int, default=None, help="thread count (default: from cpu count)")
    args = parser.parse_args(argv)
    try:
        report = evaluate(args.repo, max_workers=args.workers, use_cache=not args.no_cache)
    except ReviewerEvalError as exc:
        print(f"reviewer_eval refused: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, sort_keys=True, indent=2))
    else:
        print(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
