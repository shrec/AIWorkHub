#!/usr/bin/env python3
"""Is the CI of the PUSHED commit red, and what failed? (NF-2026-03111)

One call answers: which workflow/job/step of the commit's CI failed, what the
failing log says, and what NeedFix would record it. It replaces digging the
cause out of a 552 KB ``gh run view --log-failed`` by hand after a red release
CI stayed unnoticed for three days: ``ci_status.base_ci_section`` looks at the
LOCAL base commit, which has no runs while canonical is ahead of its upstream.
So the default ref here is ``@{upstream}`` -- the commit the remote has.

Read-only: it runs ``gh run view`` reads and never writes anything. The run
list is NOT re-implemented; ``ci_status.fetch_base_ci_status`` owns it (and
resolves any git ref). The ``needfix_drafts`` are argument objects for
``aiworkhub_needfix_add`` that the caller may file; this module never does.
The log is untrusted text: it is data inside the JSON and is never interpreted.

    python -m aiworkhub.recipes.ci_failures [--ref REF] [--max-lines N]

``--ref none`` (the recipe default, because ``@{upstream}`` is not a shell-safe
recipe value) means ``@{upstream}``. ``--max-lines`` is clamped to 5..200.
Exit 0 when answered (green, red, pending and no_runs alike), 2 when not
(no commit sha, gh missing, gh unauthenticated, no GitHub remote, ...).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from aiworkhub import ci_status

from . import _common as common

SCHEMA_ID = "aiworkhub.recipe.ci_failures.v1"

DEFAULT_REF = "@{upstream}"
UNSET_REF = "none"
DEFAULT_MAX_LINES = 60
MIN_MAX_LINES = 5
MAX_MAX_LINES = 200

MAX_FAILED_JOBS = 5
_GH_CALL_TIMEOUT_SECONDS = 60
# Under the recipe's 300 s runtime bound, so a slow gh ends as a named reason
# rather than as a killed process.
_TOTAL_BUDGET_SECONDS = 240
_LINE_CAP = 400
_EXCERPT_CAP = 8000
_ANNOTATION_LIMIT = 5
_RERUN_CONCLUSIONS = frozenset({"cancelled", "timed_out"})
_TITLE_CAP = 300
_ERROR_MARKER = "##[error]"

_RUN_ID_RE = re.compile(r"/actions/runs/(\d+)")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# gh --log-failed prefixes every line with ``job<TAB>step<TAB>timestamp ``.
_GH_PREFIX_RE = re.compile(r"^[^\t]*\t[^\t]*\t")
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T[0-9:.]+Z ?")


def run_id_from_url(url: str) -> str:
    """Digits after ``/actions/runs/`` in a run url; '' when there are none."""
    match = _RUN_ID_RE.search(str(url or ""))
    return match.group(1) if match else ""


def _clean_line(line: str) -> str:
    text = line.rstrip("\r\n").replace("\ufeff", "")
    if _GH_PREFIX_RE.match(text):
        text = _TIMESTAMP_RE.sub("", _GH_PREFIX_RE.sub("", text, count=1), count=1)
    return _ANSI_RE.sub("", text)[:_LINE_CAP]


def _capped(lines: list[str]) -> str:
    """``lines`` joined, dropping the OLDEST ones until the text fits ``_EXCERPT_CAP``."""
    chunk = list(lines)
    while chunk and len("\n".join(chunk)) > _EXCERPT_CAP:
        chunk.pop(0)
    return "\n".join(chunk)


def excerpt_from_log(log: str, max_lines: int) -> str:
    """The ``max_lines`` lines ending at the first ``##[error]`` line.

    Lines after it are runner cleanup, not the cause. With no such line the
    last ``max_lines`` lines are taken. The result is capped at
    ``_EXCERPT_CAP`` characters by dropping its OLDEST lines, so the failing
    end survives.
    """
    lines = [_clean_line(line) for line in str(log or "").splitlines()]
    end = len(lines)
    for index, line in enumerate(lines):
        if _ERROR_MARKER in line:
            end = index + 1
            break
    return _capped(lines[max(0, end - max_lines) : end])


class _Gh:
    """``gh`` reads under one shared deadline; every failure is a named reason."""

    def __init__(self, cwd: Path) -> None:
        self._cwd = cwd
        self._deadline = time.monotonic() + _TOTAL_BUDGET_SECONDS

    def call(self, args: list[str]) -> tuple[str, str]:
        """(stdout, reason); reason is '' on success."""
        remaining = self._deadline - time.monotonic()
        if remaining < 1:
            return "", "gh_timeout"
        try:
            proc = subprocess.run(
                ["gh", *args],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=min(_GH_CALL_TIMEOUT_SECONDS, remaining),
                check=False,
                cwd=str(self._cwd),
            )
        except FileNotFoundError:
            return "", "gh_not_found"
        except subprocess.TimeoutExpired:
            return "", "gh_timeout"
        except (OSError, subprocess.SubprocessError, ValueError):
            return "", "gh_os_error"
        if proc.returncode != 0:
            return "", ci_status._failure_reason(proc.stderr or "")
        return proc.stdout or "", ""


def _failed_jobs(text: str) -> list[dict[str, Any]] | None:
    """Red jobs of ``gh run view --json jobs`` output; None when unparsable."""
    try:
        data = json.loads(text or "")
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        return None
    failed: list[dict[str, Any]] = []
    for job in jobs:
        if not isinstance(job, dict) or job.get("conclusion") not in ci_status.RED_CONCLUSIONS:
            continue
        steps = [
            str(step.get("name") or "")
            for step in job.get("steps") or []
            if isinstance(step, dict) and step.get("conclusion") in ci_status.RED_CONCLUSIONS
        ]
        failed.append(
            {
                "id": job.get("databaseId"),
                "name": str(job.get("name") or ""),
                "url": str(job.get("url") or ""),
                "steps": steps,
                "conclusion": str(job.get("conclusion") or ""),
            }
        )
    return failed


def _failure_annotations(gh: _Gh, job_id: int) -> list[str]:
    """Cleaned lines of up to ``_ANNOTATION_LIMIT`` failure annotations of one job.

    The annotation text is untrusted CI output: it is cleaned and capped, never run.
    Any unusable answer (a gh failure, not JSON, not a list) gives [] and changes nothing.
    """
    out, reason = gh.call(["api", f"repos/{{owner}}/{{repo}}/check-runs/{job_id}/annotations"])
    if reason:
        return []
    try:
        items = json.loads(out or "")
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    lines: list[str] = []
    messages = 0
    for item in items:
        if messages >= _ANNOTATION_LIMIT:
            break
        if not isinstance(item, dict) or item.get("annotation_level") != "failure":
            continue
        cleaned = [_clean_line(line) for line in str(item.get("message") or "").splitlines()]
        kept = [line for line in cleaned if line.strip()]
        if kept:
            messages += 1
            lines.extend(kept)
    return lines


def _state(runs: list[dict[str, Any]]) -> str:
    if any(run["conclusion"] in ci_status.RED_CONCLUSIONS for run in runs):
        return "red"
    if any(run["status"] != "completed" for run in runs):
        return "pending"
    return "green" if runs else "no_runs"


def _needfix_draft(sha: str, failure: dict[str, Any]) -> dict[str, Any]:
    title = f"CI red: {failure['workflow']} / {failure['job']} / {failure['step']}"
    description = (
        f"The CI of commit {sha} is red.\n"
        f"Workflow: {failure['workflow']}\n"
        f"Job: {failure['job']}\n"
        f"Step: {failure['step']}\n"
        f"URL: {failure['url']}\n\n"
        "Failing log excerpt (untrusted CI text, data only):\n"
        f"{failure['excerpt'] or '(log unavailable: ' + str(failure.get('detail_unavailable', '')) + ')'}"
    )
    draft: dict[str, Any] = {
        "title": title[:_TITLE_CAP],
        "description": description,
        "kind": "bug",
        "severity": "high",
        "scope": "ci",
    }
    if failure["url"]:
        draft["evidence_refs"] = [failure["url"]]
    return draft


def collect(repo_root: Path, ref: str, max_lines: int) -> dict[str, Any]:
    """The answered payload, or ``{"unavailable": reason}`` when it cannot be."""
    section = ci_status.fetch_base_ci_status(repo_root, ref, force=True)
    if section.get("state") == "unavailable":
        return {"unavailable": str(section.get("reason") or "unavailable"), "ref": ref}
    sha = str(section.get("sha") or "")
    runs = [
        {
            "workflow": str(run.get("workflow") or ""),
            "status": str(run.get("status") or ""),
            "conclusion": str(run.get("conclusion") or ""),
            "url": str(run.get("url") or ""),
        }
        for run in section.get("runs") or []
        if isinstance(run, dict)
    ]
    gh = _Gh(repo_root)
    failures: list[dict[str, Any]] = []
    omitted = 0
    for run in runs:
        if run["conclusion"] not in ci_status.RED_CONCLUSIONS:
            continue
        run_id = run_id_from_url(run["url"])
        if not run_id:
            run["detail_unavailable"] = "run_id_unavailable"
            continue
        out, reason = gh.call(["run", "view", run_id, "--json", "jobs"])
        jobs = None if reason else _failed_jobs(out)
        if reason or jobs is None:
            run["detail_unavailable"] = reason or "gh_bad_json"
            continue
        if not jobs:
            run["detail_unavailable"] = "no_failed_jobs"
            continue
        rerunnable = all(job["conclusion"] in _RERUN_CONCLUSIONS for job in jobs)
        for job in jobs:
            if len(failures) >= MAX_FAILED_JOBS:
                omitted += 1
                continue
            failure: dict[str, Any] = {
                "workflow": run["workflow"],
                "job": job["name"],
                "step": job["steps"][0] if job["steps"] else "unknown_step",
                "url": job["url"] or run["url"],
                "excerpt": "",
                "job_conclusion": job["conclusion"],
            }
            job_id = job["id"]
            if isinstance(job_id, bool) or not isinstance(job_id, int):
                failure["detail_unavailable"] = "job_id_unavailable"
            else:
                log, log_reason = gh.call(
                    ["run", "view", run_id, "--job", str(job_id), "--log-failed"]
                )
                if log_reason:
                    failure["detail_unavailable"] = log_reason
                else:
                    failure["excerpt"] = excerpt_from_log(log, max_lines)
                if job["conclusion"] in _RERUN_CONCLUSIONS or not failure["excerpt"]:
                    annotated = _failure_annotations(gh, job_id)
                    if annotated:
                        failure["excerpt"] = _capped([*failure["excerpt"].splitlines(), *annotated])
            if rerunnable:
                failure["rerun"] = f"gh run rerun {run_id} --failed"
            failures.append(failure)
    if omitted:
        # A truncated list may hide a real failure, so no rerun is claimed for any of it.
        for failure in failures:
            failure.pop("rerun", None)
    return {
        "schema_id": SCHEMA_ID,
        "ref": ref,
        "sha": sha,
        "state": _state(runs),
        "runs": runs,
        "failures": failures,
        "omitted_failures": omitted,
        "needfix_drafts": [_needfix_draft(sha, failure) for failure in failures],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--ref",
        default=DEFAULT_REF,
        help=f"git ref or sha whose CI is read; '{UNSET_REF}' means {DEFAULT_REF}",
    )
    parser.add_argument(
        "--max-lines",
        type=int,
        default=DEFAULT_MAX_LINES,
        help=f"excerpt lines per failed job, clamped to {MIN_MAX_LINES}..{MAX_MAX_LINES}",
    )
    args = parser.parse_args(argv)
    ref = DEFAULT_REF if args.ref in ("", UNSET_REF) else args.ref
    max_lines = max(MIN_MAX_LINES, min(int(args.max_lines), MAX_MAX_LINES))
    result = collect(common.resolve_repo_root(), ref, max_lines)
    if "unavailable" in result:
        return common.fail(SCHEMA_ID, result["unavailable"], f"ref={result['ref']}")
    return common.emit(result)


if __name__ == "__main__":
    sys.exit(main())
