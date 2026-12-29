"""Deterministic escaped-defect attribution: which accepted card introduced a NeedFix.

Component B of the SDLC loop-closure design. Given a NeedFix whose converted
task was manager-accepted, this answers one narrow question from immutable
evidence only: whose promoted bytes did the fix have to delete or rewrite?

The whole chain is receipts and git plumbing. Nothing here reads a title, a
description or any other prose, and nothing here calls a model:

1. The fix card's own ``accepted_outcome_receipt`` carries ``base_oid`` and the
   promoted paths. Its canonical commit is the first descendant of ``base_oid``
   holding every promoted-path hash -- :func:`first_holding_commit`, the same
   helper ``scripts/build_accepted_task_eval.py --verify-provenance`` uses, so
   provenance and attribution can never drift into two answers. The commit is
   identified from *every* promoted path (that is what the receipt seals); only
   the non-test ones are then examined for blame.
2. ``git diff <parent>..fix_commit -- <path>`` names the pre-image lines the fix
   deleted or modified, and ``git blame`` at ``<parent>`` names the commit each
   of those lines came from. ``<parent>`` is the landing commit's first parent
   (``base_oid`` when that cannot be resolved): changes other cards made between
   ``base_oid`` and the landing are not this fix's deletions (NF-2026-03366).
3. A blamed commit is explained by an accepted receipt when that receipt
   promoted the same path and its own first canonical holding commit IS the
   blamed commit. Identity, never resemblance.
4. The receipt explaining the most blamed lines is the cause. A tie, a purely
   additive fix, and a line that could not be proven unexplained are each
   ``unknown`` with a typed reason -- and ``unknown`` never writes.
5. When every blamed line is PROVEN explained by no accepted receipt, the
   verdict is ``non_card``: the bug was not introduced by an accepted card.
   Proof means ``explaining_card`` answered ``None`` with nothing undecided
   -- a failed git read, an unreadable history, or a path with no readable
   bytes at the blamed commit (a rename) is undecided, never a proof.

Only step 4's single winner is written as ``caused_by`` (through
``needfix_store`` with its own ``validate_caused_by`` verification), and only
step 5's proof is written as the write-once ``attribution_json`` verdict
(state ``non_card_change``, through ``validate_attribution_json``). Every git
call is an argument list; ``shell=True`` appears nowhere in this module.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import needfix_store, task_store

SCHEMA_ID = "aiworkhub.sdlc_attribution.v1"
REPORT_SCHEMA_ID = "aiworkhub.sdlc_attribution_report.v1"

#: The reasons that write: a cause, or a proven absence of one. Every other
#: reason below leaves the row alone.
ATTRIBUTED = "attributed"
NON_CARD = "non_card"
UNKNOWN_ADDITIVE_ONLY = "additive_only"
UNKNOWN_NO_RECEIPT = "no_receipt"
UNKNOWN_TIE = "tie"
UNKNOWN_NOT_CONVERTED = "not_converted"
UNKNOWN_FIX_NOT_ACCEPTED = "fix_not_accepted"
UNKNOWN_NO_SOURCE_PATHS = "no_non_test_promoted_paths"
UNKNOWN_FIX_COMMIT_NOT_FOUND = "fix_commit_not_found"
UNKNOWN_GIT_UNAVAILABLE = "git_unavailable"
UNKNOWN_ROW_UNREADABLE = "row_unreadable"
class BudgetExceeded(Exception):
    """Raised mid-``attribute_needfix`` when the pass deadline has passed.

    The id must never reach ``pending_done``: it stays pending for the next
    pass, exactly like an id the loop never started. :func:`first_holding_commit`
    raises it too when its own walk outlives the deadline.
    """


UNKNOWN_REASONS: tuple[str, ...] = (
    UNKNOWN_ADDITIVE_ONLY,
    UNKNOWN_NO_RECEIPT,
    UNKNOWN_TIE,
    UNKNOWN_NOT_CONVERTED,
    UNKNOWN_FIX_NOT_ACCEPTED,
    UNKNOWN_NO_SOURCE_PATHS,
    UNKNOWN_FIX_COMMIT_NOT_FOUND,
    UNKNOWN_GIT_UNAVAILABLE,
    UNKNOWN_ROW_UNREADABLE,
)

GIT_TIMEOUT_SECONDS = 30
GIT_ENV_BLOCKLIST = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR", "GIT_PREFIX",
)

#: :func:`first_holding_commit` failure tokens. A history that could not be read
#: is not a history that answered "no such commit", so they are typed apart.
GIT_UNAVAILABLE = "git_unavailable"
HASH_MISMATCH = "hash_mismatch"

#: Holding-walk progress a :class:`HoldingWalkStore` records per
#: ``(task_id, request_id, base_oid)`` (NF-2026-02342): the found holding commit,
#: or the last descendant commit a walk fully examined without a match.
WALK_FOUND = "found"
WALK_THROUGH = "walked_through"


class HoldingWalkStore(Protocol):
    """Durable holding-commit walk progress, so a deadline-bounded walk converges.

    ``read_walk`` answers ``(kind, commit)`` with ``kind`` one of
    :data:`WALK_FOUND` / :data:`WALK_THROUGH`, or ``None`` when nothing is
    recorded or the record is unreadable.
    """

    def read_walk(self, key: tuple[str, str, str]) -> tuple[str, str] | None: ...

    def record_walk(self, key: tuple[str, str, str], kind: str, commit: str) -> None: ...


MAX_TASK_CARDS = 5000
MAX_NEEDFIX_ROWS = 5000
#: Bound on one catalog's ``(commit, path) -> sha256`` memo (a digest per entry).
MAX_PATH_SHA_MEMO = 200_000

_HUNK_RE = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+")
# 40 hex for a sha1 object format, 64 for sha256; the repository decides, not us.
_BLAME_HEADER_RE = re.compile(r"^([0-9a-f]{40,64}) \d+ \d+(?: \d+)?$")
_TEST_DIRECTORY_NAMES = frozenset({"test", "tests"})


# --------------------------------------------------------------------------- #
# git plumbing -- moved here from scripts/build_accepted_task_eval.py so the
# script and this module share one definition of "the commit that holds these
# promoted bytes". src/ never imports from scripts/; the dependency runs the
# other way.
# --------------------------------------------------------------------------- #

def git_env() -> dict[str, str]:
    """The inherited environment with git's repository-override variables gone.

    A caller invoked from inside another git operation inherits ``GIT_DIR`` and
    friends, which would silently retarget every command below at that
    repository instead of ``repo``.
    """
    env = os.environ.copy()
    for key in GIT_ENV_BLOCKLIST:
        env.pop(key, None)
    return env


def git_run(repo: Path, *args: str, stdin: bytes | None = None) -> tuple[int, bytes]:
    """Run one argument-list git command in ``repo``; never a shell.

    Returns ``(returncode, stdout)``; a launch failure or timeout is reported as
    a non-zero return code with empty output rather than raising, so a caller
    reads one failure shape. ``stdin`` is the bytes piped to a ``--batch``
    command (NF-2026-03264); ``None`` leaves the input untouched as before.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            env=git_env(),
            input=stdin,
        )
    except (OSError, subprocess.SubprocessError):
        return 1, b""
    return result.returncode, result.stdout


def safe_git_oid(value: str) -> bool:
    """True only for a bare hex object name -- never an option or a revision range."""
    if not value or value.startswith("-") or ".." in value:
        return False
    if any(char.isspace() for char in value):
        return False
    return 7 <= len(value) <= 64 and all(
        char in "0123456789abcdefABCDEF" for char in value
    )


def safe_repo_relative_path(relative: str) -> bool:
    """True only for a forward-slash repository-relative path with no traversal."""
    if not relative or relative.startswith("/") or "\\" in relative or ":" in relative:
        return False
    if any(char in relative for char in ("\x00", "\n", "\r")):
        return False
    parts = relative.split("/")
    return bool(parts) and all(part not in ("", ".", "..") for part in parts)


def descendant_commits(repo: Path, base_oid: str) -> list[str] | None:
    """Canonical commits after ``base_oid`` on the path to HEAD, oldest first.

    ``None`` when ``base_oid`` is not a readable commit in this repository --
    which is a different fact from "no descendant holds those bytes".
    """
    if not safe_git_oid(base_oid):
        return None
    rc, kind = git_run(repo, "cat-file", "-t", "--", base_oid)
    if rc != 0 or kind.strip() != b"commit":
        return None
    rc, out = git_run(
        repo, "rev-list", "--reverse", "--ancestry-path", f"{base_oid}..HEAD",
    )
    if rc != 0:
        return None
    return [
        line.decode("ascii", "replace").strip()
        for line in out.splitlines() if line.strip()
    ]


#: Most paths one ``git ls-tree`` command line names (Windows command-line limit).
LS_TREE_MAX_PATHS = 500
_REGULAR_FILE_MODES = (b"100644", b"100755")


def _ls_tree_blob_ids(
    listing: bytes, paths: Sequence[str],
) -> dict[str, str | None] | None:
    """Blob id per requested path from one ``ls-tree -z`` listing.

    Only a regular file (mode 100644 or 100755, type blob) has a blob id; a path
    that is absent, a tree, a link or a submodule maps to ``None``. ``None`` for
    the whole listing when an entry is malformed, repeated, or names a path that
    was not asked for: the caller then uses the per-lookup form.
    """
    wanted = {path.encode("utf-8"): path for path in paths}
    ids: dict[str, str | None] = {path: None for path in paths}
    seen: set[bytes] = set()
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        meta, sep, name = entry.partition(b"\t")
        parts = meta.split(b" ", 2)
        if not sep or len(parts) != 3 or name not in wanted or name in seen:
            return None
        seen.add(name)
        mode, kind, blob = parts
        if (
            kind == b"blob"
            and mode in _REGULAR_FILE_MODES
            and 40 <= len(blob) <= 64
            and set(blob) <= _HEX_DIGITS
        ):
            ids[wanted[name]] = blob.decode("ascii")
    return ids


def commit_path_sha256(repo: Path, commit: str, path: str) -> str | None:
    """sha256 of ``path``'s blob in ``commit``'s tree, or ``None`` if it is not one.

    A path that resolves to a tree, a submodule, a symlink or more than one
    entry is refused rather than hashed: only a regular file's committed bytes
    can be compared against a receipt.
    """
    if not safe_git_oid(commit) or not safe_repo_relative_path(path):
        return None
    rc, listing = git_run(
        repo, "ls-tree", "--full-tree", "-z", commit, "--", path,
    )
    if rc != 0 or not listing:
        return None
    blob_ids = _ls_tree_blob_ids(listing, [path])
    if blob_ids is None or blob_ids[path] is None:
        return None
    rc, blob = git_run(repo, "cat-file", "blob", f"{commit}:{path}")
    if rc != 0:
        return None
    return hashlib.sha256(blob).hexdigest()


def commit_is_ancestor_of_head(repo: Path, commit: str) -> bool:
    """True only when ``git merge-base --is-ancestor commit HEAD`` says so.

    Any other answer -- not an ancestor, an unsafe name, an unreadable
    history -- is False, so a caller re-walks rather than trusting a record.
    """
    if not safe_git_oid(commit):
        return False
    rc, _out = git_run(repo, "merge-base", "--is-ancestor", commit, "HEAD")
    return rc == 0


#: Most ``<commit>:<path>`` lines one ``git cat-file --batch-check`` process is
#: asked about (NF-2026-03264); the deadline is checked between chunks.
BATCH_CHECK_MAX_LINES = 300

_OBJECT_TYPES = (b"blob", b"tree", b"commit", b"tag")
_HEX_DIGITS = frozenset(b"0123456789abcdef")

#: ``(commits, paths) -> {commit: {path: sha256}}`` for the commits whose tree
#: carries every path as a blob entry; ``None`` when the batch was unusable.
BatchPathDigests = Callable[[Sequence[str], Sequence[str]], "Mapping[str, Mapping[str, str]] | None"]


def _batch_object_types(repo: Path, specs: Sequence[str]) -> list[tuple[str, bytes] | None] | None:
    """``(blob id, type)`` -- or ``None`` for a missing entry -- per ``<commit>:<path>`` spec.

    One ``git cat-file --batch-check`` process. A non-zero exit, a different
    number of answers than specs, or any line that is neither ``<oid> <type>
    <size>`` nor ``<spec> missing`` makes the whole answer ``None`` so the
    caller falls back to the per-lookup form.
    """
    stdin = ("\n".join(specs) + "\n").encode("utf-8")
    rc, out = git_run(repo, "cat-file", "--batch-check", stdin=stdin)
    if rc != 0:
        return None
    lines = out.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    if len(lines) != len(specs):
        return None
    answers: list[tuple[str, bytes] | None] = []
    for line in lines:
        parts = line.split(b" ")
        if (
            len(parts) == 3
            and parts[1] in _OBJECT_TYPES
            and 40 <= len(parts[0]) <= 64
            and all(char in _HEX_DIGITS for char in parts[0])
            and parts[2].isdigit()
        ):
            answers.append((parts[0].decode("ascii"), parts[1]))
        elif line.endswith(b" missing"):
            answers.append(None)
        else:
            return None
    return answers


def _batch_blob_sha256(
    repo: Path, blob_ids: Sequence[str], memo: dict[str, str],
) -> dict[str, str] | None:
    """sha256 per distinct blob id: memoized ids are reused, the rest read by ONE process.

    ``None`` when ``git cat-file --batch`` fails or answers anything but the
    exact ``<oid> blob <size>`` framing for every id asked.
    """
    digests = {blob_id: memo[blob_id] for blob_id in blob_ids if blob_id in memo}
    todo = [blob_id for blob_id in dict.fromkeys(blob_ids) if blob_id not in digests]
    if not todo:
        return digests
    rc, out = git_run(
        repo, "cat-file", "--batch", stdin=("\n".join(todo) + "\n").encode("ascii"),
    )
    if rc != 0:
        return None
    position = 0
    for blob_id in todo:
        newline = out.find(b"\n", position)
        if newline < 0:
            return None
        header = out[position:newline].split(b" ")
        if len(header) != 3 or header[0] != blob_id.encode("ascii") or header[1] != b"blob":
            return None
        if not header[2].isdigit():
            return None
        begin = newline + 1
        end = begin + int(header[2])
        if end >= len(out) or out[end:end + 1] != b"\n":
            return None
        digests[blob_id] = hashlib.sha256(out[begin:end]).hexdigest()
        position = end + 1
    if position != len(out):
        return None
    for blob_id in todo:
        if len(memo) < MAX_PATH_SHA_MEMO:
            memo[blob_id] = digests[blob_id]
    return digests


def batch_path_digests(
    repo: Path,
    commits: Sequence[str],
    paths: Sequence[str],
    blob_memo: dict[str, str],
) -> dict[str, dict[str, str]] | None:
    """Blob digests of ``paths`` for many ``commits`` with one batch-check process.

    Only a commit whose tree carries EVERY path as a blob entry appears in the
    answer, with each path's sha256 (hashed once per distinct blob id, via
    ``blob_memo``). The file mode is not read here: a caller confirms a match
    with :func:`commit_path_sha256`. ``None`` -- for any path that is not a safe
    single-line repository path, any unsafe commit name, or an unusable batch
    answer -- means "use the per-lookup form"; it is never "no match".
    """
    if not paths or not all(safe_repo_relative_path(path) for path in paths):
        return None
    if not all(safe_git_oid(commit) for commit in commits):
        return None
    specs = [f"{commit}:{path}" for commit in commits for path in paths]
    answers = _batch_object_types(repo, specs)
    if answers is None:
        return None
    width = len(paths)
    complete: dict[str, list[str]] = {}
    for index, commit in enumerate(commits):
        row = answers[index * width:(index + 1) * width]
        if all(entry is not None and entry[1] == b"blob" for entry in row):
            complete[commit] = [entry[0] for entry in row if entry is not None]
    blob_ids = [blob_id for ids in complete.values() for blob_id in ids]
    digests = _batch_blob_sha256(repo, blob_ids, blob_memo)
    if digests is None:
        return None
    return {
        commit: {path: digests[blob_id] for path, blob_id in zip(paths, ids, strict=True)}
        for commit, ids in complete.items()
    }


def first_holding_commit(
    repo: Path,
    base_oid: str,
    paths: Sequence[str],
    path_hashes: Mapping[str, str],
    *,
    path_sha256: Callable[[str, str], str | None] | None = None,
    deadline: float | None = None,
    resume_after: str | None = None,
    on_walked: Callable[[str], None] | None = None,
    stop_at: str | None = None,
    batch_digests: BatchPathDigests | None = None,
) -> tuple[str | None, str]:
    """First canonical descendant of ``base_oid`` holding every promoted-path hash.

    Returns ``(commit, "")`` on a match, ``(None, GIT_UNAVAILABLE)`` when the
    history could not be read at all, and ``(None, HASH_MISMATCH)`` when it was
    read and no descendant commit's tree carries exactly those bytes. Isolated
    blobs that are in the object database but in no descendant tree are refused:
    a promoted path must have actually landed.

    ``path_sha256(commit, path)`` replaces :func:`commit_path_sha256` -- the
    ``AcceptedCatalog`` passes its per-pass memo -- and must answer identically.

    NF-2026-02342, all three ``None`` by default (the unbounded walk from
    ``base_oid``): ``deadline`` is a ``time.monotonic()`` value checked before
    each (commit, path) lookup, and once it has passed :class:`BudgetExceeded`
    is raised.
    ``resume_after`` is a commit an earlier walk of the same receipt fully
    examined without a match; while it is still in this walk's descendant list
    (so still an ancestor of HEAD) the walk starts after it, otherwise from
    ``base_oid``. ``on_walked(commit)`` is told, once, the last commit this walk
    fully examined without a match when it ends in ``HASH_MISMATCH`` or
    :class:`BudgetExceeded` having examined at least one commit; a failing
    ``on_walked`` never replaces that outcome.

    NF-2026-03264: ``stop_at`` (default ``None``: today's whole walk) is a
    commit that ends the walk after it has been examined. Reaching it without a
    match answers ``(None, HASH_MISMATCH)`` -- "``stop_at`` is not the first
    holder", not "no descendant holds" -- and ``on_walked`` is told ``stop_at``
    at most, never a later commit. A ``stop_at`` outside the descendant list is
    ignored. Without a ``path_sha256`` seam, or with ``batch_digests``, the
    (commit, path) pairs are read one ``git cat-file --batch-check`` process per
    chunk of at most :data:`BATCH_CHECK_MAX_LINES` lines (the deadline is
    checked between chunks); a commit the batch says matches is confirmed by
    ``path_sha256`` / :func:`commit_path_sha256`, which also checks the file
    mode, and the walk continues when that disagrees. An unusable batch answer
    falls back to the per-lookup form for the rest of the walk.
    """
    lookup = path_sha256 or (lambda commit, relative: commit_path_sha256(repo, commit, relative))
    many = batch_digests
    if many is None and path_sha256 is None:
        many = functools.partial(batch_path_digests, repo, blob_memo={})

    commits = descendant_commits(repo, base_oid)
    if commits is None:
        return None, GIT_UNAVAILABLE
    start = 0
    if resume_after and resume_after in commits:
        start = commits.index(resume_after) + 1
    end = commits.index(stop_at) + 1 if stop_at is not None and stop_at in commits else len(commits)
    wanted = dict(path_hashes)

    def check_deadline(position: int) -> None:
        if deadline is not None and time.monotonic() >= deadline:
            if on_walked is not None and position > start:
                _record_walked(on_walked, commits[position - 1])
            raise BudgetExceeded(base_oid)

    def per_lookup(commit: str, position: int) -> dict[str, str] | None:
        observed: dict[str, str] = {}
        for relative in paths:
            check_deadline(position)
            digest = lookup(commit, relative)
            if digest is None:
                return None
            observed[relative] = digest
        return observed

    # One commit per round without a batch (per-lookup deadline checks as before).
    size = max(1, BATCH_CHECK_MAX_LINES // max(1, len(paths))) if many is not None else 1
    for chunk_start in range(start, end, size):
        chunk = commits[chunk_start:min(end, chunk_start + size)]
        preloaded: Mapping[str, Mapping[str, str]] | None = None
        if many is not None:
            check_deadline(chunk_start)
            preloaded = many(chunk, paths)
            if preloaded is None:
                many = None  # the batch is unusable here: per-lookup for the rest
        for offset, commit in enumerate(chunk):
            position = chunk_start + offset
            if preloaded is None:
                observed = per_lookup(commit, position)
            elif commit in preloaded and dict(preloaded[commit]) == wanted:
                # The batch has no file mode: the existing lookup confirms it.
                observed = per_lookup(commit, position)
            else:
                continue
            if observed is not None and observed == wanted:
                return commit, ""
    if on_walked is not None and end > start:
        _record_walked(on_walked, commits[end - 1])
    return None, HASH_MISMATCH


def _record_walked(on_walked: Callable[[str], None], commit: str) -> None:
    """Best-effort walk note: a store failure never replaces the walk's own outcome."""
    try:
        on_walked(commit)
    except Exception:  # noqa: BLE001 - an injected store; the next pass re-walks from its older record
        return


def _digest(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def historical_accepted_outcome_authority(
    repo: Path,
    card: dict[str, Any],
    task_id: str,
    request_id: str,
    receipt: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, str]:
    """Read-only historical authority: sealed identity plus git ancestry hashes.

    Moved here from ``scripts/build_accepted_task_eval.py`` (which re-exports
    it) so the SDLC test stage can ask the same historical question: was this
    accepted receipt's promoted bytes ever landed in a canonical descendant of
    ``base_oid``, whatever later commits did to those files.
    """
    # Deferred: task_engine pulls in the whole core module, and the git half of
    # this module is what ``scripts`` imports without it.
    from . import task_engine

    if not isinstance(receipt, dict):
        return None, "accepted_outcome_receipt_missing"
    required = {
        "schema_id", "receipt_id", "task_id", "request_id", "claim_epoch",
        "base_oid", "promoted_paths", "changed_path_hashes",
        "attempt_artifact_manifest_id", "repository_revision",
    }
    if (
        set(receipt) != required
        or receipt.get("schema_id") != task_engine.ACCEPTED_OUTCOME_RECEIPT_SCHEMA
    ):
        return None, "accepted_outcome_receipt_malformed"
    digest_fields = (
        receipt.get("receipt_id"),
        receipt.get("attempt_artifact_manifest_id"),
        receipt.get("repository_revision"),
    )
    promoted_paths = receipt.get("promoted_paths")
    if (
        not isinstance(receipt.get("task_id"), str)
        or not isinstance(receipt.get("request_id"), str)
        or not isinstance(receipt.get("claim_epoch"), int)
        or isinstance(receipt.get("claim_epoch"), bool)
        or not isinstance(receipt.get("base_oid"), str)
        or not receipt.get("base_oid")
        or not isinstance(promoted_paths, list)
        or any(not isinstance(path, str) for path in promoted_paths)
        or promoted_paths != sorted(set(promoted_paths))
        or not isinstance(receipt.get("changed_path_hashes"), dict)
        or any(
            not isinstance(raw_digest, str)
            or len(raw_digest.removeprefix("sha256:")) != 64
            or any(
                char not in "0123456789abcdef"
                for char in raw_digest.removeprefix("sha256:")
            )
            for raw_digest in digest_fields
        )
    ):
        return None, "accepted_outcome_receipt_malformed"
    terminal = card.get("terminal_review") or {}
    sealed = terminal.get("evidence") or {}
    paths = sorted(str(path) for path in (sealed.get("changed_paths") or []))
    hashes = sealed.get("changed_path_hashes")
    manifest = sealed.get("attempt_artifact_manifest")
    workspace = sealed.get("workspace") or {}
    expected = {
        "schema_id": task_engine.ACCEPTED_OUTCOME_RECEIPT_SCHEMA,
        "task_id": task_id,
        "request_id": request_id,
        "claim_epoch": int(card.get("claim_epoch") or 0),
        "base_oid": str(workspace.get("base_oid") or ""),
        "promoted_paths": paths,
        "changed_path_hashes": hashes,
        "attempt_artifact_manifest_id": _digest(manifest),
    }
    if not isinstance(hashes, dict) or not isinstance(manifest, dict):
        return None, "accepted_outcome_receipt_sealed_evidence_missing"
    if any(receipt.get(key) != value for key, value in expected.items()):
        return None, "accepted_outcome_receipt_identity_mismatch"
    if any(not safe_repo_relative_path(path) for path in paths):
        return None, "accepted_outcome_receipt_path_traversal"
    if paths:
        commit, failure = first_holding_commit(
            repo, expected["base_oid"], paths, hashes,
        )
        if failure == GIT_UNAVAILABLE:
            return None, "accepted_outcome_receipt_historical_git_unavailable"
        if commit is None:
            return None, "accepted_outcome_receipt_historical_hash_mismatch"
    revision = "sha256:" + _digest({
        "base_oid": expected["base_oid"], "changed_path_hashes": hashes,
    })
    if receipt.get("repository_revision") != revision:
        return None, "accepted_outcome_receipt_revision_mismatch"
    unsigned = dict(receipt)
    receipt_id = str(unsigned.pop("receipt_id", ""))
    if receipt_id != "sha256:" + _digest(unsigned):
        return None, "accepted_outcome_receipt_id_mismatch"
    return dict(receipt), ""


def is_test_path(relative: str) -> bool:
    """True for a test file, decided by path shape alone -- never by its contents."""
    parts = relative.split("/")
    name = parts[-1]
    if any(part.lower() in _TEST_DIRECTORY_NAMES for part in parts[:-1]):
        return True
    stem = name.rsplit(".", 1)[0].lower()
    return stem.startswith("test_") or stem.endswith("_test")


def _landing_base(repo: Path, fix_commit: str, base_oid: str) -> str:
    """The revision a landing commit's own change is measured against.

    The first parent of ``fix_commit``. A card lands on a newer main, so lines
    other cards wrote between ``base_oid`` and the landing are not lines this fix
    deleted; diffing and blaming against ``base_oid`` would name them. Falls back
    to ``base_oid`` when the parent cannot be resolved (a root commit or an
    unreadable history).
    """
    if not safe_git_oid(fix_commit):
        return base_oid
    rc, out = git_run(repo, "rev-parse", "--verify", f"{fix_commit}^1")
    if rc != 0:
        return base_oid
    parent = out.decode("ascii", "replace").strip()
    return parent if safe_git_oid(parent) else base_oid


def deleted_preimage_ranges(
    repo: Path, base_oid: str, fix_commit: str, path: str
) -> list[tuple[int, int]] | None:
    """Inclusive line ranges of ``base_oid`` the fix deleted or modified in ``path``.

    ``base_oid`` is the revision the diff starts from: the landing commit's first
    parent (see :func:`_landing_base`). A hunk's pre-image count is zero for a
    pure insertion, so a fix that only added lines yields no ranges at all -- which
    is exactly the evidence that nothing was overwritten and nobody is to blame.
    ``None`` on any git failure.
    """
    if not safe_git_oid(base_oid) or not safe_git_oid(fix_commit):
        return None
    if not safe_repo_relative_path(path):
        return None
    rc, out = git_run(
        repo, "diff", "--unified=0", "--no-color", "--no-renames", "--no-ext-diff",
        f"{base_oid}..{fix_commit}", "--", path,
    )
    if rc != 0:
        return None
    ranges: list[tuple[int, int]] = []
    for line in out.splitlines():
        match = _HUNK_RE.match(line)
        if match is None:
            continue
        start = int(match.group(1))
        count = 1 if match.group(2) is None else int(match.group(2))
        if count > 0:
            ranges.append((start, start + count - 1))
    return ranges


#: Most ``-L`` ranges one ``git blame`` command line carries (NF-2026-03366);
#: a file with more changed hunks is blamed in chunks of this many.
BLAME_MAX_RANGES = 500


def blamed_commits(
    repo: Path, rev: str, path: str, ranges: Sequence[tuple[int, int]],
) -> list[str] | None:
    """The commit each of ``path``'s lines in ``ranges`` came from, at ``rev``.

    ``ranges`` are inclusive line ranges of one path. Every range is its own
    ``-L`` option of ONE ``git blame --line-porcelain`` per :data:`BLAME_MAX_RANGES`
    ranges. Git answers each line once, so the result has one entry per blamed
    line and a caller counts lines per commit. An empty list starts no process.
    ``None`` on any git failure or malformed range.
    """
    if not ranges:
        return []
    if not safe_git_oid(rev) or not safe_repo_relative_path(path):
        return None
    if any(start < 1 or end < start for start, end in ranges):
        return None
    commits: list[str] = []
    for offset in range(0, len(ranges), BLAME_MAX_RANGES):
        options: list[str] = []
        for start, end in ranges[offset:offset + BLAME_MAX_RANGES]:
            options += ["-L", f"{start},{end}"]
        rc, out = git_run(
            repo, "blame", "--line-porcelain", *options, rev, "--", path,
        )
        if rc != 0:
            return None
        for raw in out.decode("utf-8", "replace").splitlines():
            # Content lines are tab-prefixed in porcelain output, so a line of source
            # that happens to look like a header can never be read as one.
            if raw.startswith("\t"):
                continue
            match = _BLAME_HEADER_RE.match(raw)
            if match is not None:
                commits.append(match.group(1))
    return commits


# --------------------------------------------------------------------------- #
# accepted-card evidence
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class AcceptedCard:
    """One manager-accepted card's sealed identity and promoted-byte evidence."""

    task_id: str
    request_id: str
    base_oid: str
    promoted_paths: tuple[str, ...]
    changed_path_hashes: Mapping[str, str]
    identity: Mapping[str, Any]

    @property
    def key(self) -> tuple[str, str]:
        return (self.task_id, self.request_id)


@dataclass(frozen=True)
class Attribution:
    """One NeedFix's verdict. ``caused_by`` is set only when ``attributed``."""

    schema_id: str
    needfix_id: str
    repository_id: str
    attributed: bool
    reason: str
    caused_by: dict[str, Any] | None = None
    fix_task_id: str = ""
    fix_commit: str = ""
    blamed_lines: dict[str, int] = field(default_factory=dict)
    unexplained_lines: int = 0
    written: bool = False
    detail: str = ""


@dataclass(frozen=True)
class AttributionReport:
    """Whole-repository counts. One unreadable row is counted, never raised.

    ``non_card`` rows are decided (a proven "no accepted card wrote it"), so
    they are in neither ``attributed`` nor ``unknown``.
    """

    schema_id: str
    repository_id: str
    considered: int
    attributed: int
    unknown: int
    written: int
    non_card: int = 0
    unknown_by_reason: dict[str, int] = field(default_factory=dict)
    attributions: tuple[Attribution, ...] = ()


class AcceptedCatalog:
    """Every manager-accepted card in one repository, read once and reused.

    ``discover_candidates`` in ``scripts/build_accepted_task_eval.py`` records
    why this is read once: letting each card re-run the whole-store queries
    turns an N-card store into N full-table scans. The holding-commit memo is
    per-instance and bounded by the card count -- never a module-level cache.
    """

    def __init__(
        self,
        repo: Path,
        cards: Sequence[AcceptedCard],
        *,
        walk_store: HoldingWalkStore | None = None,
    ) -> None:
        self._repo = repo
        self._cards = tuple(cards)
        self._by_task = {card.task_id: card for card in self._cards}
        self._by_key = {card.key: card for card in self._cards}
        self._holding: dict[tuple[str, str], tuple[str | None, str]] = {}
        # None keeps every walk in this pass's memory only (the pre-NF-02342 shape).
        self._walk_store = walk_store
        # One catalog lives for one attribution pass; every holding-commit walk
        # and every blamed-commit lookup in that pass shares these bytes. Bounded
        # by MAX_PATH_SHA_MEMO, with hits/misses kept so the hit rate is measured.
        self._path_sha: dict[tuple[str, str], str | None] = {}
        self.path_sha_hits = 0
        self.path_sha_misses = 0
        # NF-2026-03264: blob id -> sha256 (bounded by MAX_PATH_SHA_MEMO) so a blob
        # shared by many commits is hashed once per pass, and the last commit a
        # ``stop_at`` walk examined per card (bounded by the card count).
        self._blob_sha: dict[str, str] = {}
        self._stopped_through: dict[tuple[str, str], str] = {}
        # NF-2026-03263: how many ``explaining_card`` answers were ``None``
        # without proof; a caller diffs it around a call (one pass, one thread).
        self.undecided_lookups = 0

    @property
    def cards(self) -> tuple[AcceptedCard, ...]:
        return self._cards

    def card_for_task(self, task_id: str) -> AcceptedCard | None:
        return self._by_task.get(task_id)

    def card_for_key(self, key: tuple[str, str]) -> AcceptedCard | None:
        return self._by_key.get(key)

    def path_sha256(self, commit: str, path: str) -> str | None:
        """``commit_path_sha256`` memoized per ``(commit, path)`` for this catalog."""
        key = (commit, path)
        if key in self._path_sha:
            self.path_sha_hits += 1
            return self._path_sha[key]
        self.path_sha_misses += 1
        digest = commit_path_sha256(self._repo, commit, path)
        if len(self._path_sha) < MAX_PATH_SHA_MEMO:
            self._path_sha[key] = digest
        return digest

    def _prime_path_shas(self, commit: str, paths: Sequence[str]) -> None:
        """Memoize the not-yet-memoized ``paths`` at ``commit``: one ls-tree, at most one batch read.

        Answers are exactly :func:`commit_path_sha256`'s. A failed listing or read
        stores nothing, so :meth:`path_sha256` answers those paths per lookup.
        """
        todo = [path for path in dict.fromkeys(paths) if (commit, path) not in self._path_sha]
        if not todo or len(todo) > LS_TREE_MAX_PATHS:
            return
        if not safe_git_oid(commit) or not all(safe_repo_relative_path(p) for p in todo):
            return
        rc, listing = git_run(self._repo, "ls-tree", "--full-tree", "-z", commit, "--", *todo)
        if rc != 0:
            return
        blob_ids = _ls_tree_blob_ids(listing, todo)
        if blob_ids is None:
            return
        digests = _batch_blob_sha256(
            self._repo, [blob for blob in blob_ids.values() if blob is not None], self._blob_sha,
        )
        if digests is None:
            return
        self.path_sha_misses += len(todo)
        for path in todo:
            blob = blob_ids[path]
            if len(self._path_sha) < MAX_PATH_SHA_MEMO:
                self._path_sha[(commit, path)] = None if blob is None else digests[blob]

    def use_walk_store(self, walk_store: HoldingWalkStore | None) -> None:
        """Persist holding-commit walk progress through ``walk_store`` from now on."""
        self._walk_store = walk_store

    def holding_commit(
        self,
        card: AcceptedCard,
        *,
        deadline: float | None = None,
        stop_at: str | None = None,
    ) -> tuple[str | None, str]:
        """``first_holding_commit`` for ``card``, computed at most once per catalog.

        ``deadline`` bounds the walk; an aborted walk raises
        :class:`BudgetExceeded` and is never memoized as a result. With a walk
        store (NF-2026-02342) a recorded found commit that is still an ancestor
        of HEAD is the answer without a walk, a recorded walked-through commit
        is where the walk resumes, and the store learns the found commit or the
        last commit walked without a match. ``GIT_UNAVAILABLE`` is never
        recorded: an unreadable history is not progress.

        NF-2026-03264: ``stop_at`` ends the walk at that commit. A holder found
        on the way is the card's true first holder and is memoized and recorded
        like any other; ``(None, HASH_MISMATCH)`` then only means ``stop_at`` is
        not the first holder, so it is neither memoized nor recorded past what
        the walk examined. Progress of such a walk is kept for this pass so the
        next ``stop_at`` for the same card resumes after it.
        """
        memo = self._holding.get(card.key)
        if memo is not None:
            return memo
        store = self._walk_store
        walk_key = (card.task_id, card.request_id, card.base_oid)
        resume_after: str | None = self._stopped_through.get(card.key)
        record_through: Callable[[str], None] | None = None
        if store is not None:
            recorded = store.read_walk(walk_key)
            if recorded is not None:
                kind, recorded_commit = recorded
                if kind == WALK_FOUND and commit_is_ancestor_of_head(self._repo, recorded_commit):
                    memo = (recorded_commit, "")
                    self._holding[card.key] = memo
                    return memo
                if kind == WALK_THROUGH:
                    resume_after = recorded_commit
            record_through = functools.partial(store.record_walk, walk_key, WALK_THROUGH)
        on_walked: Callable[[str], None] | None = record_through
        if stop_at is not None:
            def note_walked(commit: str) -> None:
                self._stopped_through[card.key] = commit
                if record_through is not None:
                    record_through(commit)

            on_walked = note_walked
        memo = first_holding_commit(
            self._repo, card.base_oid, card.promoted_paths, card.changed_path_hashes,
            path_sha256=self.path_sha256,
            deadline=deadline,
            resume_after=resume_after,
            on_walked=on_walked,
            stop_at=stop_at,
            batch_digests=self._batch_digests,
        )
        if store is not None and memo[0] is not None:
            _record_walked(functools.partial(store.record_walk, walk_key, WALK_FOUND), memo[0])
        if stop_at is None or memo[0] is not None or memo[1] == GIT_UNAVAILABLE:
            self._holding[card.key] = memo
        return memo

    def _batch_digests(
        self, commits: Sequence[str], paths: Sequence[str],
    ) -> dict[str, dict[str, str]] | None:
        """``batch_path_digests`` for this catalog's repository, hashing each blob id once."""
        return batch_path_digests(self._repo, commits, paths, self._blob_sha)

    def explaining_card(
        self,
        path: str,
        commit: str,
        *,
        exclude: tuple[str, str],
        deadline: float | None = None,
    ) -> AcceptedCard | None:
        """The accepted card that promoted ``path`` in exactly ``commit``.

        Both halves are required: a card that promoted the path but landed in a
        different commit did not write this line, and a card whose commit
        matches but never promoted this path did not write it either.

        Inverted for cost, same answer: ``holding_commit(card) == commit`` means
        ``commit``'s tree carries every promoted-path hash of ``card``. A card
        whose tree at ``commit`` differs at any promoted path (the first
        differing one ends the check) is skipped without walking its history,
        and for a survivor the question is only whether ``commit`` is the FIRST
        holder after ``card.base_oid``, so its walk stops at ``commit``.
        Survivors are verified in the same card order as before.

        ``None`` is not always a proof (NF-2026-03263). It is one only when
        :attr:`undecided_lookups` did not move during the call: a read that
        failed, a path with no readable bytes at ``commit`` (git cannot tell a
        failed read from an absent file, and blame follows a rename to a
        commit that holds the file under another name), and an unreadable
        history each add one and leave the answer undecided.
        """
        observed = self.path_sha256(commit, path)
        if observed is None:
            self.undecided_lookups += 1
            return None
        for card in self._cards:
            if card.key == exclude or path not in card.promoted_paths:
                continue
            if card.changed_path_hashes.get(path) != observed:
                continue
            carries = self._tree_carries_every_hash(card, commit)
            if carries is None:
                self.undecided_lookups += 1
            if not carries:
                continue
            holder, failure = self.holding_commit(card, deadline=deadline, stop_at=commit)
            if holder == commit:
                return card
            if holder is None and failure == GIT_UNAVAILABLE:
                self.undecided_lookups += 1
        return None

    def _tree_carries_every_hash(self, card: AcceptedCard, commit: str) -> bool | None:
        """Whether ``commit``'s tree holds every promoted-path hash of ``card``.

        ``False`` is a proven no: the card's own path set disagrees with its
        hashes, or a readable blob differs. ``None`` means some promoted path
        has no readable regular-file bytes at ``commit`` -- absent or a failed
        git read, which ``path_sha256`` cannot tell apart -- and no other path
        already refuted the card. Callers that only branch on truth treat
        ``None`` like ``False``.

        NF-2026-03366: the promoted paths not yet memoized are read first with one
        ls-tree and at most one batch read (:meth:`_prime_path_shas`), so a card of
        N paths costs two git processes here, not one per path. The answers are the
        per-path ones either way.
        """
        expected = card.changed_path_hashes
        if {*card.promoted_paths} != {*expected}:
            return False
        self._prime_path_shas(commit, card.promoted_paths)
        unread = False
        for promoted in card.promoted_paths:
            digest = self.path_sha256(commit, promoted)
            if digest is None:
                unread = True
            elif digest != expected.get(promoted):
                return False
        return None if unread else True

    def verify_accepted_outcome(
        self, identity: Mapping[str, Any]
    ) -> Mapping[str, Any] | None:
        """The canonical verifier ``needfix_store.validate_caused_by`` demands.

        It answers from this repository's own store-derived index, so a caller
        cannot hand in an identity that vouches for itself: every field must
        equal the one the canonical store produced.
        """
        key = (
            str(identity.get("task_id") or ""),
            str(identity.get("request_id") or ""),
        )
        card = self._by_key.get(key)
        if card is None or dict(identity) != dict(card.identity):
            return None
        return {**dict(card.identity), "outcome": "accepted"}


def load_accepted_catalog(
    repo_root: str | Path, repository_id: str, *, deadline: float | None = None,
) -> AcceptedCatalog | None:
    """Index every manager-accepted card whose sealed receipt is well formed.

    Manager acceptance is the canonical decision index's answer, never a status
    string read off a card. The identity is built by
    ``sdlc_outcome_metrics.accepted_outcome_identity`` -- one definition of what
    an accepted identity is -- fed the ``accept_review`` event shape the card's
    own sealed accept evidence reconstructs exactly.

    ``deadline`` is a ``time.monotonic()`` value. A pass that runs out of time
    while this scales with the full accepted-card count returns ``None`` --
    never a partial catalog -- so the caller defers every pending id rather
    than attributing against an incomplete index.
    """
    # Deferred: only the store-reading half of this module needs the metrics
    # module, while the git half above is what ``scripts`` imports. Keeping the
    # dependency inside the call leaves the plumbing free of it and leaves no
    # import cycle for the later card that wires attribution into the reconciler.
    from . import sdlc_outcome_metrics

    repo = Path(repo_root)
    decisions = task_store.latest_manager_decisions(repo)
    accepted_ids = {
        task_id for task_id, decision in decisions.items()
        if decision.get("decision") == "accepted"
    }
    if not accepted_ids:
        return AcceptedCatalog(repo, ())
    if deadline is not None and time.monotonic() >= deadline:
        return None
    # NF-2026-02118: read only the accepted cards, and of each only the request
    # id and sealed receipt, instead of decoding every card whole. The order is
    # the one the full ``list_task_cards`` scan produced (same bounded
    # newest-first snapshot, restricted to accepted ids): ``explaining_card``
    # returns the first matching card, so card order is observable.
    ordered_ids = [
        raw_id
        for raw_id in task_store.list_task_ids_newest_first(repo, limit=MAX_TASK_CARDS)
        if raw_id.strip() in accepted_ids
    ]
    if deadline is not None and time.monotonic() >= deadline:
        return None
    projected = task_store.get_tasks(
        repo, ordered_ids, projection=task_store.ACCEPTED_RECEIPT_PROJECTION
    )
    accepted: list[AcceptedCard] = []
    for position, raw_id in enumerate(ordered_ids):
        if deadline is not None and position % 256 == 0 and time.monotonic() >= deadline:
            return None
        card = projected.get(raw_id)
        if card is None:
            continue
        task_id = str(card.get("task_id") or "").strip()
        if decisions.get(task_id, {}).get("decision") != "accepted":
            continue
        request_id = str(card.get("accepted_request_id") or "").strip()
        evidence = card.get("accept_evidence")
        receipt = (
            evidence.get("accepted_outcome_receipt")
            if isinstance(evidence, Mapping) else None
        )
        identity = sdlc_outcome_metrics.accepted_outcome_identity(
            {
                "event": "accept_review",
                "task_id": task_id,
                "payload": {
                    "request_id": request_id,
                    "accepted_outcome_receipt": receipt,
                },
            },
            repository_id,
        )
        if identity is None or not isinstance(receipt, Mapping):
            continue
        accepted.append(AcceptedCard(
            task_id=task_id,
            request_id=request_id,
            base_oid=str(receipt.get("base_oid") or ""),
            promoted_paths=tuple(str(path) for path in receipt.get("promoted_paths") or ()),
            changed_path_hashes=dict(receipt.get("changed_path_hashes") or {}),
            identity=identity,
        ))
    return AcceptedCatalog(repo, accepted)


# --------------------------------------------------------------------------- #
# attribution
# --------------------------------------------------------------------------- #

def _attribution(
    needfix_id: str,
    repository_id: str,
    reason: str,
    *,
    caused_by: Mapping[str, Any] | None = None,
    fix_task_id: str = "",
    fix_commit: str = "",
    blamed_lines: Mapping[str, int] | None = None,
    unexplained_lines: int = 0,
    written: bool = False,
    detail: str = "",
) -> Attribution:
    return Attribution(
        schema_id=SCHEMA_ID,
        needfix_id=needfix_id,
        repository_id=repository_id,
        attributed=reason == ATTRIBUTED,
        reason=reason,
        caused_by=dict(caused_by) if caused_by is not None else None,
        fix_task_id=fix_task_id,
        fix_commit=fix_commit,
        blamed_lines=dict(blamed_lines or {}),
        unexplained_lines=unexplained_lines,
        written=written,
        detail=detail,
    )


#: ``needfix_store.validate_attribution_json`` accepts only 40-hex commit names.
_STORE_OID_RE = re.compile(r"[0-9a-f]{40}")


def _non_card_verdict(
    repo: Path,
    repository_id: str,
    needfix_id: str,
    row: Mapping[str, Any],
    *,
    blamed: Sequence[str],
    write: bool,
    measured: Mapping[str, Any],
) -> Attribution:
    """The proven "no accepted card wrote the deleted lines" verdict.

    The caller has proven every blamed line unexplained (``explaining_card``
    answered ``None`` with nothing undecided). The verdict is write-once, so a
    row that already carries ``caused_by`` or ``attribution_json`` is left
    alone, and anything ``needfix_store`` could not store keeps today's
    ``no_receipt`` reason and writes nothing. ``write=False`` writes nothing.
    """
    fix_commit = str(measured.get("fix_commit") or "")
    if (
        row.get("caused_by")
        or not blamed
        or not _STORE_OID_RE.fullmatch(fix_commit)
        or not all(_STORE_OID_RE.fullmatch(commit) for commit in blamed)
    ):
        return _attribution(needfix_id, repository_id, UNKNOWN_NO_RECEIPT, **measured)
    written = False
    if write and not row.get("attribution_json"):
        updated = needfix_store.update_needfix(
            repo,
            needfix_id,
            attribution_json={
                "schema_id": needfix_store.ATTRIBUTION_SCHEMA_ID,
                "state": "non_card_change",
                "method": "szz_blame_v1",
                "fix_commit": fix_commit,
                "introducing_commits": list(blamed),
                "evidence": {"unexplained_lines": int(measured["unexplained_lines"])},
            },
            repository_id=repository_id,
        )
        written = "attribution_json" in updated["update_receipt"]["fields_changed"]
    return _attribution(needfix_id, repository_id, NON_CARD, written=written, **measured)


def attribute_needfix(
    repo_root: str | Path,
    repository_id: str,
    needfix_id: str,
    *,
    catalog: AcceptedCatalog | None = None,
    write: bool = True,
    deadline: float | None = None,
) -> Attribution:
    """Attribute one NeedFix to the accepted card whose bytes its fix overwrote.

    Requires a NeedFix whose converted task is itself manager-accepted: the fix
    card's receipt is what names the commit to diff. Every other shape returns
    an ``unknown`` reason and writes nothing.

    The lines counted are the ones the landing commit itself deleted: the diff and
    the blame both start at its first parent (``base_oid`` when that parent cannot
    be resolved), so another card's change between ``base_oid`` and the landing is
    never blamed on this fix. Each distinct blamed commit is asked about once and
    carries its line count (NF-2026-03366).

    Re-running is a no-op. The second run recomputes the identical identity,
    ``update_needfix`` sees the stored cause already equals it, and no write
    happens (``written`` is False while ``caused_by`` still reports the cause).
    A *different* cause on a row that already has one is refused by
    ``needfix_store`` with a typed error rather than rewritten here.

    ``deadline`` is a ``time.monotonic()`` value. If it passes while the git
    blame work below -- the part that scales per blamed line -- is still
    running, :class:`BudgetExceeded` is raised and nothing is written; the
    caller leaves this id pending rather than marking it attributed or failed.
    The same deadline bounds every holding-commit walk this call starts.
    """
    def _expired() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    if _expired():
        raise BudgetExceeded(needfix_id)

    repo = Path(repo_root)
    row = needfix_store.get_needfix(repo, needfix_id)
    fix_task_id = str(row.get("converted_task_id") or "").strip()
    if not fix_task_id:
        return _attribution(needfix_id, repository_id, UNKNOWN_NOT_CONVERTED)

    index = (
        catalog if catalog is not None
        else load_accepted_catalog(repo, repository_id, deadline=deadline)
    )
    if index is None:
        raise BudgetExceeded(needfix_id)
    fix = index.card_for_task(fix_task_id)
    if fix is None:
        return _attribution(
            needfix_id, repository_id, UNKNOWN_FIX_NOT_ACCEPTED, fix_task_id=fix_task_id,
        )
    subject = tuple(path for path in fix.promoted_paths if not is_test_path(path))
    if not subject:
        return _attribution(
            needfix_id, repository_id, UNKNOWN_NO_SOURCE_PATHS, fix_task_id=fix_task_id,
        )
    fix_commit, failure = index.holding_commit(fix, deadline=deadline)
    if fix_commit is None:
        return _attribution(
            needfix_id,
            repository_id,
            UNKNOWN_GIT_UNAVAILABLE if failure == GIT_UNAVAILABLE
            else UNKNOWN_FIX_COMMIT_NOT_FOUND,
            fix_task_id=fix_task_id,
        )

    counts: dict[tuple[str, str], int] = {}
    preimage_lines = 0
    unexplained = 0
    # Blamed lines explaining_card could not prove unexplained (git failed, or
    # the path is absent at the commit): they forbid the write-once verdict.
    undecided = 0
    blamed_seen: set[str] = set()
    diff_base = _landing_base(repo, fix_commit, fix.base_oid)
    for path in subject:
        if _expired():
            raise BudgetExceeded(needfix_id)
        ranges = deleted_preimage_ranges(repo, diff_base, fix_commit, path)
        if ranges is None:
            return _attribution(
                needfix_id, repository_id, UNKNOWN_GIT_UNAVAILABLE,
                fix_task_id=fix_task_id, fix_commit=fix_commit,
            )
        preimage_lines += sum(end - start + 1 for start, end in ranges)
        if not ranges:
            continue
        if _expired():
            raise BudgetExceeded(needfix_id)
        # One blame per file: every changed range is its own -L of that one call.
        blamed = blamed_commits(repo, diff_base, path, ranges)
        if blamed is None:
            return _attribution(
                needfix_id, repository_id, UNKNOWN_GIT_UNAVAILABLE,
                fix_task_id=fix_task_id, fix_commit=fix_commit,
            )
        # One question per distinct commit; its line count is what the per-line
        # loop added one line at a time.
        lines_by_commit: dict[str, int] = {}
        for commit in blamed:
            lines_by_commit[commit] = lines_by_commit.get(commit, 0) + 1
        for commit, lines in lines_by_commit.items():
            # explaining_card can walk a candidate's history (git per commit
            # on a memo miss), so the budget is re-checked per distinct commit
            # and reaches that walk too (NF-2026-02342).
            if _expired():
                raise BudgetExceeded(needfix_id)
            undecided_before = index.undecided_lookups
            cause = index.explaining_card(
                path, commit, exclude=fix.key, deadline=deadline,
            )
            blamed_seen.add(commit)
            if cause is None:
                unexplained += lines
                if index.undecided_lookups != undecided_before:
                    undecided += lines
            else:
                counts[cause.key] = counts.get(cause.key, 0) + lines

    measured: dict[str, Any] = {
        "fix_task_id": fix_task_id,
        "fix_commit": fix_commit,
        "blamed_lines": {f"{task}:{request}": n for (task, request), n in counts.items()},
        "unexplained_lines": unexplained,
    }
    if not preimage_lines:
        return _attribution(needfix_id, repository_id, UNKNOWN_ADDITIVE_ONLY, **measured)
    if not counts:
        if undecided:
            # At least one blamed line could not be proven unexplained.
            return _attribution(needfix_id, repository_id, UNKNOWN_NO_RECEIPT, **measured)
        return _non_card_verdict(
            repo, repository_id, needfix_id, row,
            blamed=sorted(blamed_seen), write=write, measured=measured,
        )
    most = max(counts.values())
    winners = sorted(key for key, lines in counts.items() if lines == most)
    if len(winners) > 1:
        return _attribution(needfix_id, repository_id, UNKNOWN_TIE, **measured)
    cause_card = index.card_for_key(winners[0])
    if cause_card is None:
        return _attribution(needfix_id, repository_id, UNKNOWN_NO_RECEIPT, **measured)

    written = False
    if write:
        updated = needfix_store.update_needfix(
            repo,
            needfix_id,
            caused_by=cause_card.identity,
            repository_id=repository_id,
            verify_accepted_outcome=index.verify_accepted_outcome,
        )
        written = "caused_by" in updated["update_receipt"]["fields_changed"]
    return _attribution(
        needfix_id, repository_id, ATTRIBUTED,
        caused_by=cause_card.identity, written=written, **measured,
    )


def converted_needfix_ids(repo_root: str | Path) -> list[str]:
    """Every NeedFix id that has a converted task, oldest first, bounded."""
    repo = Path(repo_root)
    ids: list[str] = []
    offset = 0
    while len(ids) < MAX_NEEDFIX_ROWS:
        page = needfix_store.list_needfix(
            repo,
            include_archived=True,
            limit=needfix_store.MAX_LIST_LIMIT,
            offset=offset,
            order_by="created_at",
            order_dir="ASC",
        )
        if not page:
            break
        for record in page:
            if str(record.get("converted_task_id") or "").strip():
                ids.append(str(record.get("id") or ""))
        offset += len(page)
        if len(page) < needfix_store.MAX_LIST_LIMIT:
            break
    return ids[:MAX_NEEDFIX_ROWS]


def attribute_all(
    repo_root: str | Path, repository_id: str, *, write: bool = True,
) -> AttributionReport:
    """Attribute every converted NeedFix in one repository.

    One unreadable row is a counted ``row_unreadable`` verdict carrying its
    exception type, never a raise: a report that dies on row 7 tells an operator
    nothing about rows 8 onward, and the rows it did decide are still true.
    """
    repo = Path(repo_root)
    catalog = load_accepted_catalog(repo, repository_id)
    results: list[Attribution] = []
    # Sequential is the deliberate exception to "independent items run in parallel",
    # measured: a one-off backfill of 336 rows takes 74.6s, and the reconciler sweep
    # handles only fix cards accepted since its cursor, so the per-row cost never
    # dominates. update_needfix writes the same SQLite store, so rows are decided in
    # order.
    for needfix_id in converted_needfix_ids(repo):
        try:
            results.append(attribute_needfix(
                repo, repository_id, needfix_id, catalog=catalog, write=write,
            ))
        except Exception as exc:  # noqa: BLE001 -- one bad row never costs the report
            results.append(_attribution(
                needfix_id, repository_id, UNKNOWN_ROW_UNREADABLE,
                detail=type(exc).__name__,
            ))

    unknown_by_reason: dict[str, int] = {}
    for result in results:
        # A proven non-card verdict is a decided answer, not an unknown one.
        if not result.attributed and result.reason != NON_CARD:
            unknown_by_reason[result.reason] = unknown_by_reason.get(result.reason, 0) + 1
    attributed = sum(1 for result in results if result.attributed)
    non_card = sum(1 for result in results if result.reason == NON_CARD)
    return AttributionReport(
        schema_id=REPORT_SCHEMA_ID,
        repository_id=repository_id,
        considered=len(results),
        attributed=attributed,
        unknown=len(results) - attributed - non_card,
        written=sum(1 for result in results if result.written),
        non_card=non_card,
        unknown_by_reason=unknown_by_reason,
        attributions=tuple(results),
    )
