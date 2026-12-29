#!/usr/bin/env python3
"""Watch a release tag's exact-commit CI and Release runs; draft a NeedFix per failure.

Release v0.12.70 and v0.12.71 were never published: the push ``CI`` run for
their commit was red and nobody looked until the next cut. Run this right after
pushing a release tag. It resolves the tag's commit (``git rev-parse
<tag>^{commit}`` unless ``--sha`` is given), polls ``gh run list --commit <sha>``
until every push ``CI`` run and tag ``Release`` run of that commit has completed
or ``--timeout-seconds`` elapses, reads the failing jobs and steps of each run
that did not succeed, and prints one JSON object (also written to ``--output``)
with one NeedFix draft per failed run.

A failed ``Run Python tests`` step names its failing pytest test ids in one check-run
annotation titled ``pytest failed test ids`` (no API lists a step summary). Each failed
job's ``failed_tests`` lists them (``failed_tests_omitted`` counts any past the step's
cap) and the draft repeats them. When the annotation is missing, malformed or itself
unreadable, ``failed_tests`` is null and ``failed_tests_unreadable`` names the reason:
the draft then says the ids could not be read instead of naming only the step.

Every ``gh``/``git`` call is an argv list run through one injectable runner;
nothing here uses a shell.

Exit 0 when every watched run succeeded; 1 when any watched run failed (its
draft is in the output, even if another run was still pending at the timeout);
2 on a timeout, a ``gh``/``git`` error (a run already seen failing still gets
its draft), an unwritable ``--output`` or a bad argument.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

CI_WORKFLOW = "CI"
RELEASE_WORKFLOW = "Release"
WATCHED_WORKFLOWS = (CI_WORKFLOW, RELEASE_WORKFLOW)
# The gating CI run comes from a branch push and the Release run from a tag push.
WATCHED_EVENT = "push"
RUN_FIELDS = "databaseId,workflowName,status,conclusion,event,url"
RUN_LIST_LIMIT = 200
DEFAULT_TIMEOUT_SECONDS = 3600.0
DEFAULT_POLL_SECONDS = 30.0
COMMAND_TIMEOUT_SECONDS = 120.0
DETAIL_CHARS = 2000
DRAFT_DETAIL_CHARS = 200
# The ci.yml step that runs the suite. When it fails, its job's one check-run annotation
# titled FAILED_TESTS_ANNOTATION_TITLE carries the failing pytest ids as JSON: annotations
# are the one place a script can read them, because no API lists a step summary.
# tests/test_ci_failed_test_ids_nf02657.py holds both names to ci.yml.
TEST_STEP = "Run Python tests"
FAILED_TESTS_ANNOTATION_TITLE = "pytest failed test ids"
ANNOTATIONS_PER_PAGE = 100
# A watched run is green only on success: a skipped or neutral run proves nothing.
GREEN_CONCLUSION = "success"
# Inside a failed run, skipped and neutral jobs or steps are collateral, not causes.
_NOT_FAILING = frozenset({"success", "skipped", "neutral"})
_FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/+-]*")
# A "." or ".." name would re-root the gh api path out of repos/{owner}/{name}/.
_REPO = re.compile(
    r"(?:[A-Za-z0-9][A-Za-z0-9.-]*/)?[A-Za-z0-9][A-Za-z0-9_.-]*/(?!\.\.?$)[A-Za-z0-9_.-]+"
)

Runner = Callable[[list[str]], subprocess.CompletedProcess[str]]


class WatchError(RuntimeError):
    """The watch cannot reach a verdict; ``reason`` is a stable name (exit 2)."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail[-DETAIL_CHARS:]


def run_argv(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """Run one argv list (never a shell) and capture its output as UTF-8 text."""
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=COMMAND_TIMEOUT_SECONDS,
        check=False,
    )


def _call(runner: Runner, argv: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return runner(argv)
    except subprocess.TimeoutExpired as exc:
        raise WatchError(f"{argv[0]}_timeout", " ".join(argv)) from exc
    except OSError as exc:
        raise WatchError(f"{argv[0]}_unavailable", f"{' '.join(argv)}: {exc}") from exc


def _gh_json(runner: Runner, argv: list[str]) -> Any:
    done = _call(runner, argv)
    if done.returncode != 0:
        raise WatchError("gh_failed", f"{' '.join(argv)}: {done.stderr or done.stdout}")
    try:
        return json.loads(done.stdout)
    except json.JSONDecodeError as exc:
        raise WatchError("gh_bad_output", f"{' '.join(argv)}: {exc}") from exc


def gh_json(runner: Runner, repo: str | None, args: list[str]) -> Any:
    """Run ``gh <args> [--repo <repo>]`` through ``runner`` and parse its JSON stdout."""
    return _gh_json(runner, ["gh", *args, *(["--repo", repo] if repo else [])])


def gh_api_json(runner: Runner, repo: str | None, path: str) -> Any:
    """Run ``gh api repos/<repo>/<path>`` through ``runner`` and parse its JSON stdout.

    ``gh api`` has no ``--repo``: the repository goes in the path, with ``--hostname``
    for a ``HOST/OWNER/NAME`` repo. Without one, ``gh`` fills ``{owner}/{repo}`` from the
    working directory, as it does for the other calls.
    """
    if repo is not None and not _REPO.fullmatch(repo):
        raise WatchError("invalid_repo", f"not [HOST/]OWNER/NAME: {repo[:80]!r}")
    *host, owner, name = repo.split("/") if repo else ["{owner}", "{repo}"]
    hostname = ["--hostname", host[0]] if host else []
    return _gh_json(runner, ["gh", "api", *hostname, f"repos/{owner}/{name}/{path}"])


def resolve_sha(runner: Runner, tag: str, sha: str | None) -> str:
    """``sha`` itself, or the commit ``git rev-parse --verify <tag>^{commit}`` names."""
    if sha is None:
        done = _call(runner, ["git", "rev-parse", "--verify", f"{tag}^{{commit}}"])
        if done.returncode != 0:
            raise WatchError("tag_not_found", f"{tag}: {done.stderr.strip()}")
        sha = done.stdout.strip()
    if not _FULL_SHA.fullmatch(sha):
        raise WatchError("invalid_sha", f"not a full lowercase commit SHA: {sha[:80]!r}")
    return sha


def _run_record(run: dict[str, Any]) -> dict[str, Any]:
    run_id, status, conclusion = run.get("databaseId"), run.get("status"), run.get("conclusion")
    if type(run_id) is not int or not isinstance(status, str):
        raise WatchError("gh_bad_output", f"malformed run: {json.dumps(run)[:400]}")
    return {
        "workflow": run["workflowName"],
        "id": run_id,
        "url": str(run.get("url") or ""),
        "status": status,
        "conclusion": conclusion if isinstance(conclusion, str) and conclusion else None,
        "failed_jobs": [],
    }


def list_runs(runner: Runner, repo: str | None, sha: str) -> list[dict[str, Any]]:
    """The push ``CI`` and ``Release`` runs of ``sha``, in workflow then run-id order."""
    payload = gh_json(
        runner,
        repo,
        ["run", "list", "--commit", sha, "--limit", str(RUN_LIST_LIMIT), "--json", RUN_FIELDS],
    )
    if not isinstance(payload, list) or not all(isinstance(run, dict) for run in payload):
        raise WatchError("gh_bad_output", "gh run list did not return a list of runs")
    if len(payload) >= RUN_LIST_LIMIT:
        raise WatchError("gh_run_list_truncated", f"{len(payload)} runs reached the limit")
    runs = [
        _run_record(run)
        for run in payload
        if run.get("workflowName") in WATCHED_WORKFLOWS and run.get("event") == WATCHED_EVENT
    ]
    return sorted(runs, key=lambda run: (WATCHED_WORKFLOWS.index(run["workflow"]), run["id"]))


def pending_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A watched workflow with no run yet, and every watched run not yet completed."""
    pending: list[dict[str, Any]] = []
    for workflow in WATCHED_WORKFLOWS:
        mine = [run for run in runs if run["workflow"] == workflow]
        if not mine:
            pending.append({"workflow": workflow, "id": None, "status": "not_registered"})
        pending.extend(
            {"workflow": workflow, "id": run["id"], "status": run["status"]}
            for run in mine
            if run["status"] != "completed"
        )
    return pending


def _did_not_succeed(run: dict[str, Any]) -> bool:
    return run["status"] == "completed" and run["conclusion"] != GREEN_CONCLUSION


def _failing(item: dict[str, Any]) -> bool:
    """A job or step whose conclusion names an outcome other than a pass or a skip."""
    conclusion = item.get("conclusion")
    return isinstance(conclusion, str) and bool(conclusion) and conclusion not in _NOT_FAILING


def _reported_tests(annotations: Any) -> tuple[list[str], int]:
    """The ``(ids, omitted)`` of the job's one failing-tests annotation, or a named refusal."""
    if not isinstance(annotations, list) or not all(isinstance(a, dict) for a in annotations):
        raise WatchError("gh_bad_output", f"not a list of annotations: {str(annotations)[:200]!r}")
    marked = [a for a in annotations if a.get("title") == FAILED_TESTS_ANNOTATION_TITLE]
    if len(marked) != 1:
        raise WatchError(
            "no_test_annotation" if not marked else "ambiguous_test_annotation",
            f"{len(marked)} of {len(annotations)} annotations are titled "
            f"{FAILED_TESTS_ANNOTATION_TITLE!r}",
        )
    message = marked[0].get("message")
    try:
        report = json.loads(message) if isinstance(message, str) else None
    except json.JSONDecodeError:
        report = None
    if not isinstance(report, dict):
        raise WatchError("bad_test_annotation", f"not a JSON object: {str(message)[:200]!r}")
    ids, omitted = report.get("failed_tests"), report.get("omitted")  # the CI step always writes it
    if ids is None and isinstance(report.get("unreadable"), str):
        raise WatchError("ci_reported_unreadable", report["unreadable"])
    if not (
        isinstance(ids, list)
        and ids
        and all(isinstance(test_id, str) and test_id for test_id in ids)
        and type(omitted) is int
        and omitted >= 0
    ):
        raise WatchError("bad_test_annotation", f"unexpected report: {str(message)[:200]!r}")
    return ids, omitted


def failed_tests(runner: Runner, repo: str | None, job_id: object) -> dict[str, Any]:
    """The job record's test fields: the ids its CI step annotated, or why they are unread."""
    try:
        if type(job_id) is not int:
            raise WatchError("job_id_missing", f"no integer databaseId: {job_id!r}")
        path = f"check-runs/{job_id}/annotations?per_page={ANNOTATIONS_PER_PAGE}"
        ids, omitted = _reported_tests(gh_api_json(runner, repo, path))
    except WatchError as exc:
        return {
            "failed_tests": None,
            "failed_tests_omitted": 0,
            "failed_tests_unreadable": {"reason": exc.reason, "detail": exc.detail},
        }
    return {
        "failed_tests": ids,
        "failed_tests_omitted": omitted,
        "failed_tests_unreadable": None,
    }


def failed_jobs(runner: Runner, repo: str | None, run_id: int) -> list[dict[str, Any]]:
    """Each failing job of ``run_id`` with the names of its failing steps.

    A job whose test step failed also carries the fields ``failed_tests`` reads for it.
    """
    payload = gh_json(runner, repo, ["run", "view", str(run_id), "--json", "jobs"])
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list) or not all(isinstance(job, dict) for job in jobs):
        raise WatchError("gh_bad_output", f"gh run view {run_id} did not return a list of jobs")
    failing: list[dict[str, Any]] = []
    for job in jobs:
        if not _failing(job):
            continue
        record: dict[str, Any] = {
            "name": str(job.get("name") or ""),
            "failed_steps": [
                str(step.get("name") or "")
                for step in job.get("steps") or []
                if isinstance(step, dict) and _failing(step)
            ],
        }
        if TEST_STEP in record["failed_steps"]:
            record.update(failed_tests(runner, repo, job.get("databaseId")))
        failing.append(record)
    return failing


def _job_lines(job: dict[str, Any]) -> list[str]:
    """A failing job's lines: its steps, then its failing test ids or why they are unread."""
    lines = [f"- {job['name']}: {', '.join(job['failed_steps']) or 'no failing step reported'}"]
    if "failed_tests" not in job:
        return lines
    unreadable = job["failed_tests_unreadable"]
    if unreadable is not None:
        detail = " ".join(unreadable["detail"].split())[:DRAFT_DETAIL_CHARS]
        cause = f"{unreadable['reason']} ({detail})" if detail else unreadable["reason"]
        return [*lines, f"  failing test ids could not be read: {cause}"]
    omitted = job["failed_tests_omitted"]
    return [
        *lines,
        f"  failing tests ({len(job['failed_tests']) + omitted}):",
        *(f"  - {test_id}" for test_id in job["failed_tests"]),
        *([f"  - ... and {omitted} more (see the run's raw log)"] if omitted else []),
    ]


def needfix_draft(tag: str, sha: str, run: dict[str, Any]) -> dict[str, Any]:
    """One NeedFix draft for one watched run that did not succeed."""
    conclusion = run["conclusion"] or "unknown"
    jobs = run["failed_jobs"]
    lines = [line for job in jobs for line in _job_lines(job)]
    description = "\n".join(
        [
            f"The {run['workflow']} run {run['id']} for release tag {tag} "
            f"(commit {sha}) concluded {conclusion}.",
            f"Run: {run['url']}",
            "Failing jobs and steps:",
            *(lines or ["- no failing job reported"]),
        ]
    )
    return {
        "title": f"Release {tag}: {run['workflow']} run {run['id']} concluded {conclusion}",
        "description": description,
        "kind": "bug",
        "severity": "high",
        "tags": ["release", "ci", tag],
        "evidence": {
            "tag": tag,
            "sha": sha,
            "workflow": run["workflow"],
            "run_id": run["id"],
            "run_url": run["url"],
            "conclusion": conclusion,
            "failed_jobs": jobs,
        },
    }


def watch(
    tag: str,
    sha: str | None = None,
    *,
    repo: str | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    runner: Runner = run_argv,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[int, dict[str, Any]]:
    """``(exit code, result)`` once the watched runs complete or the timeout hits."""
    result: dict[str, Any] = {
        "tag": tag,
        "sha": sha,
        "state": "error",
        "runs": [],
        "pending": [],
        "needfix_drafts": [],
    }
    try:
        commit = result["sha"] = resolve_sha(runner, tag, sha)
        deadline = clock() + timeout_seconds
        while True:
            runs = result["runs"] = list_runs(runner, repo, commit)
            pending = result["pending"] = pending_runs(runs)
            remaining = deadline - clock()
            if not pending or remaining <= 0:
                break
            pause = min(poll_seconds, remaining)
            waiting = ", ".join(f"{item['workflow']} {item['status']}" for item in pending)
            print(
                f"release CI watch: waiting on {waiting}; next check in {pause:g}s",
                file=sys.stderr,
            )
            sleep(pause)
        failed = [run for run in runs if _did_not_succeed(run)]
        for run in failed:
            run["failed_jobs"] = failed_jobs(runner, repo, run["id"])
    except WatchError as exc:
        result.update(reason=exc.reason, detail=exc.detail)
        # A run already seen failing keeps its draft, even if its jobs were never read.
        result["needfix_drafts"] = [
            needfix_draft(tag, result["sha"], run)
            for run in result["runs"]
            if _did_not_succeed(run)
        ]
        return 2, result
    result["needfix_drafts"] = [needfix_draft(tag, commit, run) for run in failed]
    if failed:
        result["state"] = "failed"
        return 1, result
    if pending:
        result["state"] = "timeout"
        return 2, result
    result["state"] = "green"
    return 0, result


# -- NF-2026-03219: the ci-watch step of scripts/release_cut.py ---------------------------
# One pushed commit followed until its CI is settled, and one pushed tag until its GitHub
# Release exists. The state comes from the recipe ci_failures.collect (handed in as
# ``collect``), which owns the run list, and from a Release probe (``release``); nothing here
# starts a process, so the steps only read and tests need no network.

FOLLOW_EXCERPT_CHARS = 240
FOLLOW_NAMED_FAILURES = 3
RELEASE_PUBLISHED = "published"
RELEASE_MISSING = "missing"
RELEASE_DRAFT = "draft"
RELEASE_UNAVAILABLE = "unavailable"
# What collect answers while the commit's runs are not settled; no_runs is a push whose
# runs GitHub has not registered yet, so it is polled on, never reported as green.
FOLLOW_UNSETTLED_STATES = ("pending", "no_runs")
# One read that timed out ended a cut's whole watch while its CI was still running
# (0.13.61), so only this many unreadable polls in a row are an unavailable state.
FOLLOW_UNREADABLE_POLLS = 5
FOLLOW_GH_MISSING = "gh_not_found"  # no later poll can answer

Collect = Callable[[str], dict[str, Any]]
ReleaseProbe = Callable[[], tuple[str, str]]


def _followed(verdict: str, polls: int, payload: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "verdict": verdict,
        "polls": polls,
        "sha": str(payload.get("sha") or ""),
        "state": payload.get("state"),
        "runs": payload.get("runs") or [],
        "failures": payload.get("failures") or [],
        **extra,
    }


def follow(
    collect: Collect,
    release: ReleaseProbe | None,
    *,
    ref: str,
    bound_seconds: float,
    poll_seconds: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    progress: Callable[[str], None],
) -> dict[str, Any]:
    """Poll ``collect(ref)`` until the CI of ``ref`` settles, then check its Release exists.

    ``verdict`` is ``green`` (every run succeeded and ``release()`` says published),
    ``red`` (``failures`` name workflow, job, step and excerpt), ``unsettled`` (the bound
    ended first; ``last`` names what was still awaited), ``unavailable`` (``reason``: the
    state cannot be read, which is a skip, never a pass) or ``unknown_state`` (an answer
    outside the recipe's vocabulary, never read as green). pending, no_runs, a green
    run whose Release is not yet published and fewer than FOLLOW_UNREADABLE_POLLS
    unreadable answers in a row are polled again. The first poll always runs;
    the poll count is also capped by the bound, so a frozen clock cannot loop forever.
    NF-2026-03197: with ``release`` None a green CI is green on its own -- the release cut
    tags only then, and its release-watch step asks for the Release (follow_release).
    """

    deadline = clock() + bound_seconds
    max_polls = math.ceil(bound_seconds / poll_seconds) + 1
    polls = unreadable = 0
    while True:
        polls += 1
        problem = ""
        try:
            payload = collect(ref)
        except Exception as exc:  # the recipe never raises; a bug is a named unavailable
            return _followed("unavailable", polls, {}, reason=f"collector_error:{type(exc).__name__}")
        if not isinstance(payload, dict):
            return _followed("unavailable", polls, {}, reason="collector_bad_payload")
        state = payload.get("state")
        if "unavailable" in payload:
            problem = str(payload["unavailable"])
        elif state == "red":
            return _followed("red", polls, payload)
        elif state == "green":
            if release is None:
                return _followed("green", polls, payload)
            released, detail = release()
            if released == RELEASE_PUBLISHED:
                return _followed("green", polls, payload, release=released)
            if released == RELEASE_UNAVAILABLE:
                problem = detail or "release_unreadable"
            last = f"CI green, GitHub Release {released}"
        elif state in FOLLOW_UNSETTLED_STATES:
            last = f"CI {state}"
        else:
            return _followed("unknown_state", polls, payload, reason=repr(state))
        unreadable = unreadable + 1 if problem else 0
        remaining = deadline - clock()
        ended = remaining <= 0 or polls >= max_polls
        if problem:
            if ended or unreadable >= FOLLOW_UNREADABLE_POLLS or problem == FOLLOW_GH_MISSING:
                return _followed("unavailable", polls, payload, reason=problem)
            last = f"unreadable ({problem})"
        if ended:
            return _followed("unsettled", polls, payload, last=last)
        pause = min(poll_seconds, remaining)
        progress(f"{last}; poll {polls}, next in {pause:g}s")
        sleep(pause)


def follow_release(
    release: ReleaseProbe,
    *,
    bound_seconds: float,
    poll_seconds: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    progress: Callable[[str], None],
) -> dict[str, Any]:
    """Poll ``release()`` until the GitHub Release of a pushed tag is published (NF-2026-03197).

    The tag was pushed only once its commit's CI was green, so this is follow's own loop --
    its bound, pace and poll cap -- fed a CI that answers green: ``verdict`` is
    ``published``, ``unsettled`` (``last`` names the Release's state when the bound ended)
    or ``unavailable`` (``reason``: the Release state cannot be read, never a pass).
    """

    result = follow(
        lambda _ref: {"state": "green"},
        release,
        ref="",
        bound_seconds=bound_seconds,
        poll_seconds=poll_seconds,
        clock=clock,
        sleep=sleep,
        progress=progress,
    )
    if result["verdict"] == "green":
        result["verdict"] = RELEASE_PUBLISHED
    return result


def _step_label(item: dict[str, Any]) -> str:
    """The step a failure names; a job with no named step shows its conclusion instead.

    ``unknown_step`` is the placeholder ``ci_failures.collect`` gives a job with no steps.
    """
    if item.get("step") == "unknown_step" and item.get("job_conclusion"):
        return str(item["job_conclusion"])
    return str(item["step"])


def rerun_commands(result: dict[str, Any]) -> list[str]:
    """The rerun commands that alone fix a red verdict, or [] when a commit may be needed.

    They count only when every failure carries a rerun (every red job of its run was
    cancelled or timed out), every watched run has settled and no red run went unread.
    Anything missing keeps the commit advice.
    """
    failures = result["failures"]
    if not failures or any(not item.get("rerun") for item in failures):
        return []
    if any(run.get("status") != "completed" or run.get("detail_unavailable") for run in result["runs"]):
        return []
    commands: list[str] = []
    for item in failures:
        if item["rerun"] not in commands:
            commands.append(item["rerun"])
    return commands


def rerun_advice(commands: list[str]) -> str:
    """The sentence that replaces the commit advice when a rerun alone fixes the CI; '' if none."""
    if not commands:
        return ""
    return f"no commit is needed: run {'; '.join(commands)}, then rerun the same cut command"


def red_headline(result: dict[str, Any]) -> str:
    """One line for a red verdict: the failing workflow / job / step, then a bounded excerpt.

    The identifying fields come first, so a caller that cuts the line keeps them. The
    excerpt is the first failure's last FOLLOW_EXCERPT_CHARS characters, where the cause is.
    """

    failures = result["failures"]
    if not failures:
        red = [
            f"{run.get('workflow')} ({run.get('conclusion')}"
            f"{', detail unavailable: ' + str(run['detail_unavailable']) if run.get('detail_unavailable') else ''})"
            for run in result["runs"]
            if run.get("status") == "completed" and run.get("conclusion") != GREEN_CONCLUSION
        ]
        return "; ".join(red) or "a run is red; the recipe named no failing job"
    named = [f"{item['workflow']} / {item['job']} / {_step_label(item)}" for item in failures]
    shown = "; ".join(named[:FOLLOW_NAMED_FAILURES])
    if len(named) > FOLLOW_NAMED_FAILURES:
        shown += f"; +{len(named) - FOLLOW_NAMED_FAILURES} more"
    first = failures[0]
    lines = [line.strip() for line in str(first.get("excerpt") or "").splitlines() if line.strip()]
    excerpt = " | ".join(lines)
    if excerpt:
        cut = excerpt[-FOLLOW_EXCERPT_CHARS:]
        return f"{shown}: {'...' if len(cut) < len(excerpt) else ''}{cut}"
    return f"{shown} (log unavailable: {first.get('detail_unavailable') or 'empty'})"


def red_report(result: dict[str, Any]) -> str:
    """Every failure of a red verdict with its whole excerpt, for the log the step writes."""

    parts = [f"CI of {result['sha']} is red"]
    for item in result["failures"]:
        label = f"{item['workflow']} / {item['job']} / {_step_label(item)}"
        parts.append(f"{label}: {item.get('url', '')}")
        if item.get("rerun"):
            parts.append(f"rerun: {item['rerun']}")
        parts.append(str(item.get("excerpt") or f"(log unavailable: {item.get('detail_unavailable')})"))
    for run in result["runs"]:
        parts.append(f"run {run.get('workflow')}: {run.get('status')} {run.get('conclusion')} {run.get('url', '')}")
    return "\n".join(parts) + "\n"


def main(
    argv: list[str] | None = None,
    *,
    runner: Runner = run_argv,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--tag", required=True)
    parser.add_argument("--sha")
    parser.add_argument("--repo")
    parser.add_argument("--timeout-seconds", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--poll-seconds", type=float, default=DEFAULT_POLL_SECONDS)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if not _TAG.fullmatch(args.tag):
        parser.error(f"--tag must be a plain tag name, got {args.tag!r}")
    if args.repo is not None and not _REPO.fullmatch(args.repo):
        parser.error(f"--repo must be [HOST/]OWNER/NAME, got {args.repo!r}")
    if not (math.isfinite(args.timeout_seconds) and args.timeout_seconds >= 0):
        parser.error(f"--timeout-seconds must be finite and >= 0, got {args.timeout_seconds}")
    if not (math.isfinite(args.poll_seconds) and args.poll_seconds > 0):
        parser.error(f"--poll-seconds must be finite and > 0, got {args.poll_seconds}")
    code, result = watch(
        args.tag,
        args.sha,
        repo=args.repo,
        timeout_seconds=args.timeout_seconds,
        poll_seconds=args.poll_seconds,
        runner=runner,
        sleep=sleep,
        clock=clock,
    )
    text = json.dumps(result, indent=2)
    print(text)
    if args.output is not None:
        try:
            args.output.write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"release CI watch: cannot write {args.output}: {exc}", file=sys.stderr)
            return 2
    return code


if __name__ == "__main__":
    raise SystemExit(main())
