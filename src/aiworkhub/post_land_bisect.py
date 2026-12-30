"""Post-land bisect: attribute red test ids to the landed commit that broke them.

``attribute`` starts no process. It asks the caller's ``run_ids(commit, ids)``
for one verdict per id. ``run_ids_in_tree`` is the shipped runner: a detached
worktree per call, argv without a shell, and the tree is always removed.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import host_job, recent_accept_clobber, worker_workspace
from .validation_base_triage import failed_node_ids

PASSED = "passed"
FAILED = "failed"
MISSING = "missing"
UNKNOWN = "unknown"
_STATUSES = (PASSED, FAILED, MISSING, UNKNOWN)
SCOPE = "post_land_bisect"
DEFAULT_MAX_IDS = 200
# pytest's own wording for a node id it cannot resolve (exit code 4).
_NOT_FOUND_RE = re.compile(r"^ERROR: not found: (.+)$", re.MULTILINE)
_GIT_FAILURES = (OSError, worker_workspace.GitCommandTimeout)
_TRAILER_FORMAT = (
    "--format=%s%x1f"
    f"%(trailers:key={recent_accept_clobber.TASK_TRAILER},valueonly)%x1f"
    f"%(trailers:key={recent_accept_clobber.REQUEST_TRAILER},valueonly)"
)


def _file_part(node: str) -> str:
    return node.split("::", 1)[0]


def _clean_ids(ids: Sequence[str]) -> list[str]:
    return sorted({node.strip() for node in ids if isinstance(node, str) and node.strip()})


def _all(ids: Sequence[str], status: str) -> dict[str, str]:
    return {node: status for node in ids}


def _git(argv: list[str], root: Path, *, phase: str) -> Any:
    """One bounded git step; a timeout or a missing git is None, never a verdict."""
    try:
        return host_job._git(argv, root, phase=phase)
    except _GIT_FAILURES:
        return None


def _invoke(
    tree: Path, argv_prefix: Sequence[str], ids: Sequence[str], timeout: float
) -> dict[str, Any] | None:
    """Run ``argv_prefix + ids`` in ``tree``; None when the command did not start."""
    try:
        result = worker_workspace._run(
            [*argv_prefix, *ids], cwd=tree, timeout=timeout, phase="post_land_bisect_run"
        )
    except worker_workspace.GitCommandTimeout:
        return {"returncode": None, "timed_out": True, "stdout_tail": "", "stderr_tail": ""}
    except OSError:
        return None
    # Whole output, not a tail: a clipped run would be unparseable and fail closed.
    return {
        "returncode": result.returncode,
        "timed_out": False,
        "stdout_tail": result.stdout or "",
        "stderr_tail": result.stderr or "",
    }


def _classify(ids: Sequence[str], row: Mapping[str, Any]) -> dict[str, str]:
    """Verdict per id of one finished run. Anything not provably decided is unknown."""
    if row["timed_out"] or row["returncode"] is None:
        return _all(ids, UNKNOWN)
    if row["returncode"] == 0:
        return _all(ids, PASSED)
    failed = failed_node_ids(row)
    if failed is None:
        return _all(ids, UNKNOWN)
    if row["returncode"] != 1:
        # Usage, interrupted or internal error: only the named failures are facts.
        return {node: FAILED if node in failed else UNKNOWN for node in ids}
    requested = set(ids)
    # A collection error names a file ("ERROR tests/x.py"), not a node id: every
    # requested id under that file is unknown, never green.
    errored_files = {_file_part(name) for name in failed if name not in requested}
    verdicts: dict[str, str] = {}
    for node in ids:
        if node in failed:
            verdicts[node] = FAILED
        elif _file_part(node) in errored_files:
            verdicts[node] = UNKNOWN
        else:
            verdicts[node] = PASSED
    return verdicts


def _names_node(reported: str, node: str) -> bool:
    """True when pytest's not-found echo names ``node``, whatever path form it printed.

    pytest may echo the argument relative or absolute, with native separators
    (backslashes on Windows). Only the path part is normalised, because a
    parametrize id may legitimately contain backslashes. The suffix match is on a
    path boundary, so ``x.py::t`` never names ``tests/x.py::t`` by accident.
    """
    path, sep, rest = reported.partition("::")
    normalized = path.replace("\\", "/") + sep + rest
    return normalized == node or normalized.endswith("/" + node)


def _run_in_tree(
    tree: Path, requested: Sequence[str], argv_prefix: Sequence[str], timeout: float
) -> dict[str, str]:
    verdicts: dict[str, str] = {}
    pending: list[str] = []
    for node in requested:
        if (tree / _file_part(node)).is_file():
            pending.append(node)
        else:
            verdicts[node] = MISSING
    # One retry at most: pytest refuses a run that names an unknown node id, so the
    # ids it reports as not found are missing and the rest runs again.
    for _attempt in range(2):
        if not pending:
            break
        row = _invoke(tree, argv_prefix, pending, timeout)
        if row is None:
            break
        if row["returncode"] == 4:
            text = row["stdout_tail"] + "\n" + row["stderr_tail"]
            reported = [name.strip() for name in _NOT_FOUND_RE.findall(text)]
            gone = [node for node in pending if any(_names_node(r, node) for r in reported)]
            if gone:
                for node in gone:
                    verdicts[node] = MISSING
                pending = [node for node in pending if node not in gone]
                continue
        verdicts.update(_classify(pending, row))
        pending = []
    for node in pending:
        verdicts[node] = UNKNOWN
    return {node: verdicts[node] for node in requested}


def run_ids_in_tree(
    repo: str | Path,
    commit: str,
    ids: Sequence[str],
    argv_prefix: Sequence[str],
    timeout: float,
) -> dict[str, str]:
    """Run ``argv_prefix + ids`` on ``commit`` in a detached tree and return per-id verdicts.

    argv_prefix must make the command print pytest's short summary (the default).
    No shell is used. The tree is removed in ``finally``, also when the command
    fails to start or times out. ``timeout`` is in seconds.
    """
    root = Path(repo).resolve()
    requested = _clean_ids(ids)
    if not requested:
        return {}
    try:
        oid = host_job.resolve_commit(root, commit)
    except (host_job.HostJobError, *_GIT_FAILURES):
        return _all(requested, UNKNOWN)
    job_id = uuid.uuid4().hex
    path, home = host_job._tree_paths(root, job_id)
    try:
        tree = host_job._create_tree(root, job_id, oid)
    except (host_job.HostJobError, *_GIT_FAILURES):
        return _all(requested, UNKNOWN)
    try:
        return _run_in_tree(tree, requested, list(argv_prefix), timeout)
    finally:
        worker_workspace.cleanup_workspace(root, path, home)


def _verdict(raw: object, node: str) -> str:
    if not isinstance(raw, Mapping):
        return UNKNOWN
    value = raw.get(node)
    return value if value in _STATUSES else UNKNOWN


class _Search:
    """Per-(commit, id) verdicts over one ordered commit list.

    The memo is bounded by len(commits) x len(ids) for one call and dies with it.
    The loop is sequential on purpose: each midpoint depends on the previous
    verdict, and a run is a full worktree plus a test process, so there is no
    independent work to spread across cores.
    """

    def __init__(self, commits: Sequence[str], run_ids: Callable[[str, Sequence[str]], Mapping[str, str]]):
        self.commits = list(commits)
        self._run_ids = run_ids
        self._memo: dict[tuple[str, str], str] = {}
        self.run_calls = 0
        self.run_errors = 0

    def probe(self, index: int, ids: Sequence[str]) -> dict[str, str]:
        commit = self.commits[index]
        todo = [node for node in ids if (commit, node) not in self._memo]
        if todo:
            self.run_calls += 1
            try:
                raw: object = self._run_ids(commit, list(todo))
            except Exception:  # noqa: BLE001 -- a crashing runner is unknown, never a verdict
                self.run_errors += 1
                raw = None
            for node in todo:
                self._memo[(commit, node)] = _verdict(raw, node)
        return {node: self._memo[(commit, node)] for node in ids}


def _route(
    verdicts: Mapping[str, str],
    index: int,
    lo: int,
    hi: int,
    nxt: dict[tuple[int, int], list[str]],
) -> list[str]:
    """Bracket each decided id; return the ids that are still unknown."""
    unknown: list[str] = []
    for node in sorted(verdicts):
        verdict = verdicts[node]
        if verdict == FAILED:
            nxt.setdefault((lo, index), []).append(node)
        elif verdict in (PASSED, MISSING):
            nxt.setdefault((index, hi), []).append(node)
        else:
            unknown.append(node)
    return unknown


def _single_trailer(text: str) -> str | None:
    values = [value.strip() for value in text.splitlines() if value.strip()]
    return values[0] if len(values) == 1 else None


def _commit_info(root: Path, sha: str) -> dict[str, Any]:
    info: dict[str, Any] = {"subject": "", "task_id": None, "request_id": None}
    result = _git(["git", "log", "-1", _TRAILER_FORMAT, sha, "--"], root, phase="post_land_bisect_info")
    if result is None or result.returncode != 0:
        return info
    parts = (result.stdout or "").rstrip("\n").split("\x1f")
    if len(parts) == 3:
        info["subject"] = parts[0].strip()
        info["task_id"] = _single_trailer(parts[1])
        info["request_id"] = _single_trailer(parts[2])
    return info


def _file_needfix(root: Path, info: Mapping[str, Any]) -> dict[str, Any]:
    """File one NeedFix for a guilty commit. A refusal is reported, never raised.

    The title holds only the short sha and the test count, and the description
    holds no timestamp, so a repeated run produces the same dedupe key.
    """
    from . import needfix_store, posix_card_replay, task_store

    failing = list(info["failing_ids"])
    sha = str(info["sha"])
    # A caller with no commit to blame (the first suite run) brings its own wording.
    title = str(info.get("title") or "") or f"post-land bisect: {sha[:12]} broke {len(failing)} test(s)"
    description = str(info.get("description") or "") or (
        f"Commit {sha} ({info['subject']}) turned these tests red after landing:\n\n"
        + "\n".join(f"- {node}" for node in failing)
    )
    try:
        identity: dict[str, Any] | None = None
        verify: Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None = None
        repo_id = ""
        readiness = task_store.storage_readiness(root)
        if readiness.ready:
            repo_id = str(readiness.repo_id)
        task_id, request_id = info.get("task_id"), info.get("request_id")
        if repo_id and task_id and request_id:
            identity = posix_card_replay._accepted_identity(root, repo_id, task_id, request_id)

        if identity is not None:
            def verify(candidate: Mapping[str, Any]) -> Mapping[str, Any] | None:
                current = posix_card_replay._accepted_identity(
                    root, repo_id, str(candidate.get("task_id") or ""),
                    str(candidate.get("request_id") or ""),
                )
                if current is None or current != dict(candidate):
                    return None
                return {**current, "outcome": "accepted"}

        row = needfix_store.add_needfix(
            root,
            title=title,
            description=description,
            scope=SCOPE,
            evidence={"post_land_bisect": {"commit": sha, "subject": info["subject"], "failing_tests": failing}},
            kind="bug",
            severity="high",
            tags=[SCOPE],
            scope_files=sorted({_file_part(node) for node in failing}),
            caused_by=identity,
            repository_id=repo_id,
            verify_accepted_outcome=verify,
        )
    except Exception as exc:  # noqa: BLE001 -- the refusal is reported with its cause
        return {"ok": False, "error": f"needfix_add_failed:{type(exc).__name__}"}
    row = row if isinstance(row, Mapping) else {}
    return {
        "ok": True,
        "id": row.get("id"),
        "deduped": bool(row.get("deduped")),
        "caused_by": identity is not None,
    }


def attribute(
    repo: str | Path,
    *,
    good_commit: str,
    bad_commit: str,
    failed_ids: Sequence[str],
    run_ids: Callable[[str, Sequence[str]], Mapping[str, str]],
    file_needfix: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    max_ids: int = DEFAULT_MAX_IDS,
) -> dict[str, Any]:
    """Attribute each red id to the first landed commit that turned it red.

    ``run_ids(commit, ids)`` maps each id to passed | failed | missing | unknown.
    Nothing is guessed: an unknown verdict leaves its range unresolved.
    """
    root = Path(repo).resolve()
    ids = _clean_ids(failed_ids)
    report: dict[str, Any] = {
        "good_commit": good_commit,
        "bad_commit": bad_commit,
        "guilty": [],
        "load_dependent": [],
        "already_red": [],
        "unresolved": [],
        "run_ids_calls": 0,
        "run_errors": 0,
    }

    def unresolved(range_: tuple[str, str], reason: str, nodes: Sequence[str]) -> None:
        if nodes:
            report["unresolved"].append({"range": list(range_), "reason": reason, "ids": sorted(nodes)})

    if not ids:
        return report
    if len(ids) > max_ids:
        unresolved((good_commit, bad_commit), "max_ids_exceeded", ids)
        return report
    try:
        good = host_job.resolve_commit(root, good_commit)
        bad = host_job.resolve_commit(root, bad_commit)
    except (host_job.HostJobError, *_GIT_FAILURES) as exc:
        unresolved((good_commit, bad_commit), f"commit_unresolved:{str(exc)[:120]}", ids)
        return report
    ancestor = _git(["git", "merge-base", "--is-ancestor", good, bad], root, phase="post_land_bisect_ancestor")
    if ancestor is None:
        unresolved((good, bad), "git_unavailable", ids)
        return report
    if ancestor.returncode != 0:
        unresolved((good, bad), "good_not_ancestor_of_bad", ids)
        return report
    listing = _git(
        ["git", "rev-list", "--first-parent", "--reverse", f"{good}..{bad}"],
        root,
        phase="post_land_bisect_rev_list",
    )
    if listing is None or listing.returncode != 0:
        unresolved((good, bad), "rev_list_failed", ids)
        return report
    commits = [good, *[line.strip() for line in (listing.stdout or "").splitlines() if line.strip()]]
    if len(commits) < 2 or commits[-1] != bad:
        unresolved((good, bad), "bad_not_on_first_parent_range", ids)
        return report

    search = _Search(commits, run_ids)
    last = len(commits) - 1
    # Step 1: the failing ids rerun on the bad commit; green there is load_dependent.
    bad_verdicts = search.probe(last, ids)
    red: list[str] = []
    for node in ids:
        verdict = bad_verdicts[node]
        if verdict == PASSED:
            report["load_dependent"].append(node)
        elif verdict == FAILED:
            red.append(node)
        else:
            unresolved((bad, bad), f"bad_commit_{verdict}", [node])
    # Step 2: red on the good commit is already_red; unknown there ends the search.
    candidates: list[str] = []
    if red:
        good_verdicts = search.probe(0, red)
        for node in red:
            verdict = good_verdicts[node]
            if verdict == FAILED:
                report["already_red"].append(node)
            elif verdict == UNKNOWN:
                unresolved((good, bad), "good_commit_unknown", [node])
            else:
                candidates.append(node)  # passed, or missing (it arrives in the range)

    # Step 3: bisect. Invariant per group (lo, hi): ids are green or missing at
    # commits[lo] and failed at commits[hi]. Ids that share a bracket share a run.
    pending: dict[tuple[int, int], list[str]] = {(0, last): candidates} if candidates else {}
    guilty: dict[int, list[str]] = {}
    while pending:
        lo, hi = min(pending)
        group = sorted(pending.pop((lo, hi)))
        if hi - lo == 1:
            guilty.setdefault(hi, []).extend(group)
            continue
        mid = (lo + hi) // 2
        nxt: dict[tuple[int, int], list[str]] = {}
        unknown = _route(search.probe(mid, group), mid, lo, hi, nxt)
        # Unknown at the midpoint: the two neighbours get one try each, strictly inside.
        for neighbour in (mid - 1, mid + 1):
            if unknown and lo < neighbour < hi:
                unknown = _route(search.probe(neighbour, unknown), neighbour, lo, hi, nxt)
        unresolved((commits[lo + 1], commits[hi]), "unknown_at_midpoint", unknown)
        for key, members in nxt.items():
            pending.setdefault(key, []).extend(members)

    filer = file_needfix or (lambda info: _file_needfix(root, info))
    for index in sorted(guilty):
        sha = commits[index]
        info = _commit_info(root, sha)
        nodes = sorted(guilty[index])
        filed = dict(
            filer(
                {
                    "repo": str(root),
                    "sha": sha,
                    "subject": info["subject"],
                    "task_id": info["task_id"],
                    "request_id": info["request_id"],
                    "failing_ids": nodes,
                }
            )
        )
        report["guilty"].append(
            {
                "sha": sha,
                "subject": info["subject"],
                "task_id": info["task_id"],
                "failing_ids": nodes,
                "needfix_id": filed.get("id"),
                "needfix": filed,
            }
        )
    report["run_ids_calls"] = search.run_calls
    report["run_errors"] = search.run_errors
    return report
