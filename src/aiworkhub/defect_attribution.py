"""Git SZZ blame helpers shared with ``reviewer_eval``.

This module decides nothing about who caused a defect. The one decision --
which accepted card introduced a fixed bug, or that none did -- lives in
``sdlc_attribution.attribute_needfix``. What is left here is the read-only git
plumbing ``reviewer_eval`` uses: locating a fix's landing commit from its
promoted-path blob hashes (:func:`blame_fix`), blaming the lines that commit
deleted or modified, and matching a blamed commit's blobs against a corpus of
accepted-outcome receipts. Nothing here writes to ``needfix_store``.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Collection, Mapping, NamedTuple, Sequence

_GIT_TIMEOUT_SECONDS = 30
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")
_BLAME_HEADER_RE = re.compile(r"^[0-9a-f]{40} \d+ \d+")
_AMBIGUOUS = object()  # sentinel: 2+ accepted receipts match one blamed commit's blobs


class AttributionError(Exception):
    """Internal, always-caught failure of a single git step."""


def _run_git(args: Sequence[str], *, cwd: str | Path) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AttributionError(f"git {' '.join(args)} failed to run: {exc}") from exc
    if result.returncode != 0:
        raise AttributionError(
            f"git {' '.join(args)} exited {result.returncode}: {result.stderr.strip()}"
        )
    return result.stdout


def _blob_sha256(repo_root: str | Path, commit: str, path: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "show", f"{commit}:{path}"],
            cwd=str(repo_root),
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AttributionError(f"git show {commit}:{path} failed to run: {exc}") from exc
    if result.returncode != 0:
        return None
    return hashlib.sha256(result.stdout).hexdigest()


def _first_parent(repo_root: str | Path, commit: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", f"{commit}^"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AttributionError(f"git rev-parse {commit}^ failed to run: {exc}") from exc
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _tree_matches(
    repo_root: str | Path, commit: str, changed_path_hashes: Mapping[str, str | None]
) -> bool:
    for path, expected in changed_path_hashes.items():
        actual = _blob_sha256(repo_root, commit, path)
        if expected is None:
            if actual is not None:
                return False
        elif actual != expected:
            return False
    return True


def _find_landing_commit(
    repo_root: str | Path,
    changed_path_hashes: Mapping[str, str | None],
    *,
    ref: str = "main",
) -> str | None:
    if not changed_path_hashes:
        return None
    try:
        history = _run_git(
            ["log", "--first-parent", "--format=%H", ref, "--", *changed_path_hashes.keys()],
            cwd=repo_root,
        )
    except AttributionError:
        return None
    for commit in (line.strip() for line in history.splitlines() if line.strip()):
        if not _tree_matches(repo_root, commit, changed_path_hashes):
            continue
        parent = _first_parent(repo_root, commit)
        if parent is None or not _tree_matches(repo_root, parent, changed_path_hashes):
            return commit
    return None


def _deleted_modified_src_lines(
    repo_root: str | Path, fix_commit: str, parent_commit: str
) -> dict[str, list[int]]:
    """Map parent-side path -> deleted/modified line numbers, restricted to src/."""
    try:
        diff = _run_git(
            [
                "-c", "diff.mnemonicPrefix=false",
                "diff", "-U0", "--no-color", "--no-prefix",
                parent_commit, fix_commit, "--", "src/",
            ],
            cwd=repo_root,
        )
    except AttributionError:
        return {}
    result: dict[str, list[int]] = {}
    current_path: str | None = None
    in_header = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            current_path = None
            in_header = True
        elif in_header and line.startswith("--- "):
            raw = line[4:]
            current_path = None if raw == "/dev/null" else raw
        elif in_header and line.startswith("+++ "):
            continue
        elif line.startswith("@@ "):
            in_header = False
            match = _HUNK_RE.match(line)
            if match and current_path:
                start = int(match.group(1))
                count = int(match.group(2)) if match.group(2) is not None else 1
                if count > 0:
                    result.setdefault(current_path, []).extend(range(start, start + count))
    return result


class BlamedLine(NamedTuple):
    """One line a fix deleted/modified, and where it came from.

    ``path``/``line`` are the fix's parent-side position; ``orig_path`` and
    ``orig_line`` are the same line in the blamed (introducing) commit, which
    is the coordinate system a reviewer of that commit's bytes cited.
    """

    commit: str
    path: str
    line: int
    orig_path: str
    orig_line: int


def _blame_lines(
    repo_root: str | Path, parent_commit: str, path: str, line_numbers: Sequence[int]
) -> list[BlamedLine]:
    if not line_numbers:
        return []
    args = ["blame", "--porcelain"]
    for line in line_numbers:
        args += ["-L", f"{line},{line}"]
    args += [parent_commit, "--", path]
    try:
        output = _run_git(args, cwd=repo_root)
    except AttributionError:
        return []
    # Porcelain prints ``filename`` only the first time a commit appears (or
    # when it has more than one path), so a header without one reuses it.
    headers: list[list[Any]] = []
    filenames: dict[str, str] = {}
    for raw in output.splitlines():
        if _BLAME_HEADER_RE.match(raw):
            commit, orig_line, final_line = raw.split(" ")[:3]
            headers.append([commit, int(orig_line), int(final_line), None])
        elif raw.startswith("filename ") and headers and headers[-1][3] is None:
            headers[-1][3] = raw[len("filename "):]
            filenames[headers[-1][0]] = headers[-1][3]
    return [
        BlamedLine(commit, path, final_line, name or filenames.get(commit, path), orig_line)
        for commit, orig_line, final_line, name in headers
    ]


def blame_fix(
    repo_root: str | Path, changed_path_hashes: Mapping[str, str | None], *, ref: str = "main"
) -> dict[str, Any]:
    """The one SZZ blame path for a fix: its landing commit and blamed lines.

    Returns ``{"fix_commit", "parent_commit", "lines", "reason"}``. ``reason``
    is None when blame evidence exists; otherwise it names why not
    (``fix_commit_not_found``, ``fix_commit_is_root``, ``additive_only_fix``,
    ``no_blame_evidence`` or ``git_error:...``). Read-only: git only.
    """
    evidence: dict[str, Any] = {
        "fix_commit": None, "parent_commit": None, "lines": [], "reason": None,
    }
    lines: list[BlamedLine] = []
    try:
        fix_commit = _find_landing_commit(repo_root, changed_path_hashes, ref=ref)
        if fix_commit is None:
            evidence["reason"] = "fix_commit_not_found"
            return evidence
        evidence["fix_commit"] = fix_commit
        parent_commit = _first_parent(repo_root, fix_commit)
        if parent_commit is None:
            evidence["reason"] = "fix_commit_is_root"
            return evidence
        evidence["parent_commit"] = parent_commit
        deleted_lines = _deleted_modified_src_lines(repo_root, fix_commit, parent_commit)
        if not deleted_lines:
            evidence["reason"] = "additive_only_fix"
            return evidence
        for path, numbers in deleted_lines.items():
            lines.extend(_blame_lines(repo_root, parent_commit, path, numbers))
    except AttributionError as exc:
        evidence["reason"] = f"git_error:{exc}"
        return evidence
    if not lines:
        evidence["reason"] = "no_blame_evidence"
        return evidence
    evidence["lines"] = lines
    return evidence


def blamed_line_ranges(
    lines: Sequence[BlamedLine], *, commits: Collection[str] | None = None
) -> dict[str, list[tuple[int, int]]]:
    """Blamed lines as ``{orig_path: [(start, end), ...]}`` in introducing-commit lines.

    ``commits`` keeps only lines blamed to those commits (e.g. the commits that
    match one accepted card). Paths are normalized and ranges are contiguous.
    """
    by_path: dict[str, set[int]] = {}
    for line in lines:
        if commits is not None and line.commit not in commits:
            continue
        by_path.setdefault(_norm(line.orig_path), set()).add(int(line.orig_line))
    ranges: dict[str, list[tuple[int, int]]] = {}
    for path in sorted(by_path):
        spans: list[tuple[int, int]] = []
        for number in sorted(by_path[path]):
            if spans and number == spans[-1][1] + 1:
                spans[-1] = (spans[-1][0], number)
            else:
                spans.append((number, number))
        ranges[path] = spans
    return ranges


def _identity_key(identity: Mapping[str, Any]) -> str:
    return json.dumps(dict(identity), sort_keys=True, separators=(",", ":"))


def _find_identity_for_task(
    accepted_receipts: Sequence[Mapping[str, Any]], task_id: str, repository_id: str
) -> Mapping[str, Any] | None:
    for identity in accepted_receipts:
        if (
            isinstance(identity, Mapping)
            and str(identity.get("task_id") or "") == task_id
            and str(identity.get("repository_id") or "") == str(repository_id)
            and isinstance(identity.get("accepted_outcome_receipt"), Mapping)
        ):
            return identity
    return None


def _norm(path: str) -> str:
    """Normalize a git path for stable cross-form comparison."""
    return str(path).replace("\\", "/").lstrip("./")


def _receipt_hash_index(
    accepted_receipts: Sequence[Mapping[str, Any]], repository_id: str
) -> dict[tuple[str, str], set[str]]:
    """Map (normalized path, blob sha256) -> identity keys that promoted that exact path+hash."""
    index: dict[tuple[str, str], set[str]] = {}
    for identity in accepted_receipts:
        if not isinstance(identity, Mapping):
            continue
        if str(identity.get("repository_id") or "") != str(repository_id):
            continue
        receipt = identity.get("accepted_outcome_receipt")
        if not isinstance(receipt, Mapping):
            continue
        hashes = receipt.get("changed_path_hashes")
        if not isinstance(hashes, Mapping):
            continue
        key = _identity_key(identity)
        for path, digest in hashes.items():
            if not isinstance(path, str) or not isinstance(digest, str):
                continue
            index.setdefault((_norm(path), digest), set()).add(key)
    return index


def _match_commit_to_identity_key(
    repo_root: str | Path, commit: str, index: Mapping[tuple[str, str], set[str]]
) -> str | None:
    try:
        changed_paths = _run_git(
            ["diff-tree", "--no-commit-id", "--name-only", "-r", commit], cwd=repo_root
        ).splitlines()
    except AttributionError:
        return None
    candidates: set[str] = set()
    for path in (p.strip() for p in changed_paths if p.strip()):
        digest = _blob_sha256(repo_root, commit, path)
        if digest is None:
            continue
        candidates |= index.get((_norm(path), digest), set())
    if not candidates:
        return None
    if len(candidates) > 1:
        return _AMBIGUOUS
    return next(iter(candidates))
