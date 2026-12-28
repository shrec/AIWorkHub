"""Three-way promotion merges for candidates whose parent changed since launch.

A plain whole-file promote refuses a second accept on the same path even when
two candidates touch disjoint hunks: the canonical hash matches neither the
recorded parent baseline nor the second candidate's bytes.  This module records
parent blob OIDs at workspace creation and merges drifted paths with
``git merge-file`` against that recorded base, so disjoint edits from two
worktrees promote sequentially and overlapping edits fail closed with a named
conflict error (NF-2026-01381).  A conflict in which one side only inserted
lines keeps both sides' work, canonical first (NF-2026-02838, NF-2026-03297).

It also owns the rework base-drift rebase, which merges one predecessor
worktree onto a newer successor base and prefers those same recorded blobs as
its three-way ancestor (NF-2026-01113, NF-2026-01431), and the rework parent
baseline pin that makes a rework candidate's merge ancestor the predecessor's
OWN recorded parent (NF-2026-01452).
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from collections.abc import Mapping
from typing import Any, Callable, Iterable

from .promotion_conflict_detail import conflict_detail
from .rework_overlay_packet import (
    REWORK_CONFLICT_MAX_RECORDS,
    REWORK_CONFLICT_NOTICE_NAME,
    REWORK_CONFLICT_STORE_BYTES,
    bound_rework_conflict_records,
    materialize_rework_conflict_predecessors,
    rework_conflict_record,
)
from .worker_workspace import (
    WorkerWorkspace,
    WorkspaceError,
    _hash_path,
    _isolated_worktree_base_oid,
    _run,
    _same_regular_file_content,
    configured_runtime_root,
    promote,
    promotion_preflight,
)

# The one Git object-name shape every recorded blob and base OID is checked by.
_OID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _regular_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def line_ending_counts(data: bytes) -> tuple[int, int]:
    """``(crlf, lone_lf)`` line-ending counts of ``data`` (NF-2026-02602)."""

    crlf = data.count(b"\r\n")
    return crlf, data.count(b"\n") - crlf


def crlf_dominant(data: bytes) -> bool:
    """True when CRLF line endings outnumber lone-LF ones in non-binary ``data``."""

    if b"\0" in data:
        return False
    crlf, lone_lf = line_ending_counts(data)
    return crlf > lone_lf


def _eol_normalised(data: bytes) -> bytes:
    """``data`` with CRLF folded to LF; binary bytes are returned unchanged."""

    return data if b"\0" in data else data.replace(b"\r\n", b"\n")


def _eol_styled(data: bytes, reference: bytes) -> bytes:
    """Give ``data`` the reference's line-ending style (NF-2026-02602).

    Only LF->CRLF is ever applied, and only when the reference is
    CRLF-dominant text; CRLF is never rewritten to LF and binary bytes on
    either side are returned unchanged.
    """

    if b"\0" in data or not crlf_dominant(reference):
        return data
    return re.sub(rb"(?<!\r)\n", b"\r\n", data)


def record_base_blobs(root: Path, baseline: dict[str, str | None]) -> dict[str, str]:
    """Write one blob per regular baseline file and map path -> OID.

    Exactly one ``git hash-object --stdin-paths`` pass records every baseline
    regular file in the repository.  Any failure returns ``{}`` so a workspace
    without recorded blobs keeps the legacy parent-changed refusal.
    """

    paths = sorted(
        rel
        for rel, value in baseline.items()
        if value is not None
        and value.startswith("file:")
        and _regular_file(root / rel)
    )
    if not paths:
        return {}
    try:
        result = subprocess.run(
            ["git", "hash-object", "-w", "--no-filters", "--stdin-paths"],
            cwd=root,
            input=("\n".join(paths) + "\n").encode("utf-8"),
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if result.returncode != 0:
        return {}
    oids = result.stdout.decode("utf-8", "replace").split()
    if len(oids) != len(paths):
        return {}
    return {rel: oid for rel, oid in zip(paths, oids)}


def merged_path_hashes(merges: dict[str, bytes]) -> dict[str, str]:
    """Map merged paths to the sha256 of their merged bytes."""

    return {rel: hashlib.sha256(data).hexdigest() for rel, data in merges.items()}


def paths_already_in_canonical(
    workspace: WorkerWorkspace, merges: Mapping[str, bytes], paths: Iterable[str]
) -> list[str]:
    """``paths`` whose bytes to promote are the bytes canonical holds now.

    For a merged path those are the merged bytes, not the candidate's own: a
    candidate already promoted by hand onto a newer canonical merges to exactly
    the canonical file, while its worktree file still differs (NF-2026-03319).
    """

    repo = workspace.repo.resolve()
    return [
        rel for rel in paths
        if (
            _regular_file(repo / rel) and (repo / rel).read_bytes() == merges[rel]
            if rel in merges
            else _same_regular_file_content(workspace.path / rel, repo / rel)
        )
    ]


def _parent_digest(workspace: WorkerWorkspace, rel: str) -> str | None:
    value = workspace.parent_baseline.get(rel)
    if value is None or not value.startswith("file:"):
        return None
    return value.rsplit(":", 1)[1]


def _cat_blob(repo: Path, oid: str) -> bytes | None:
    try:
        result = subprocess.run(
            ["git", "cat-file", "blob", oid],
            cwd=repo,
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _merge_attribute_is_union(home: Path, repo: Path, rel: str) -> bool:
    """True only when ``git check-attr merge`` reports ``union`` for ``rel``.

    Any failure (spawn error, non-zero exit, unparsable output) is False so the
    conflict stays a conflict (fail closed, NF-2026-02452).  ``-C`` points at
    the canonical repository; the process cwd stays ``home`` (NF-2026-01401).
    """

    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "check-attr", "merge", "--", rel],
            cwd=home,
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    line = result.stdout.decode("utf-8", "replace").strip()
    return line.rsplit(": ", 1)[-1].strip() == "union"


def _is_noop_against_baseline(
    rel: str, digest: str | None, parent_baseline: Mapping[str, str | None]
) -> bool:
    """True when ``digest`` equals ``rel``'s recorded parent baseline digest.

    The ONE no-op predicate (NF-2026-02452, NF-2026-03052): a path absent from
    the baseline is never a no-op; an absent candidate (``None``) against an
    absent baseline (``None``) is, and so is any identical digest.
    """

    if rel not in parent_baseline:
        return False
    baseline = parent_baseline[rel]
    if digest is None or baseline is None:
        return digest is None and baseline is None
    return digest.removeprefix("sha256:") == baseline.removeprefix("sha256:")


def drop_noop_candidate_paths(
    workspace: WorkerWorkspace, paths: Iterable[str]
) -> list[str]:
    """Sorted unique ``paths`` minus those whose candidate bytes equal the base.

    A path whose candidate hash equals its recorded parent baseline changed
    nothing (a manager correction restored it); it must never reach the
    combined tree or ``promoted_paths`` (NF-2026-02452).  A path with no
    recorded baseline entry is kept.
    """

    worktree = workspace.path.resolve()
    return [
        rel
        for rel in sorted(set(paths))
        if not _is_noop_against_baseline(
            rel, _hash_path(worktree / rel), workspace.parent_baseline
        )
    ]


def drop_noop_sealed_hashes(
    parent_baseline: Mapping[str, str | None] | None,
    path_hashes: Mapping[str, str | None],
) -> dict[str, str | None]:
    """``path_hashes`` (sealed evidence) minus the paths promotion drops as no-ops.

    Accept validation has no worktree, only the sealed digests and the sealed
    ``workspace.parent_baseline``; it applies the same predicate promotion
    uses (NF-2026-03052). A path whose sealed bytes really differ is kept.
    """

    baseline = parent_baseline if isinstance(parent_baseline, Mapping) else {}
    return {
        rel: digest
        for rel, digest in path_hashes.items()
        if not _is_noop_against_baseline(rel, digest, baseline)
    }


def drop_noop_candidate_hashes(
    workspace: WorkerWorkspace, path_hashes: dict[str, str | None]
) -> dict[str, str | None]:
    """``path_hashes`` restricted to the paths promotion actually promotes.

    Promotion drops no-op paths with ``drop_noop_candidate_paths`` (a path the
    worker created and deleted again, or a correction restored), so
    ``promoted_paths`` never names them. The accepted-outcome receipt must
    carry the same set (NF-2026-03052); this reuses that one predicate so the
    two cannot drift. Real paths are returned untouched.
    """

    if not getattr(workspace, "parent_baseline", None):
        # No recorded baseline: no path can equal it, so none is a no-op (the
        # predicate keeps every path without a baseline entry).
        return dict(path_hashes)
    kept = set(drop_noop_candidate_paths(workspace, path_hashes))
    return {rel: digest for rel, digest in path_hashes.items() if rel in kept}


def _merge_file(
    home: Path,
    parent_path: Path,
    base: bytes,
    candidate_path: Path,
    union: bool = False,
    diff3: bool = False,
    marker_size: int | None = None,
) -> tuple[int | None, bytes]:
    """Run ``git merge-file -p``; ``(None, b"")`` means skip this path."""

    fd, base_tmp = tempfile.mkstemp(dir=home)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(base)
        result = subprocess.run(
            [
                "git",
                "merge-file",
                "-p",
                *([f"--marker-size={marker_size}"] if marker_size else []),
                *(["--union"] if union else []),
                *(["--diff3"] if diff3 else []),
                "-L",
                "canonical",
                "-L",
                "base",
                "-L",
                "candidate",
                str(parent_path),
                str(base_tmp),
                str(candidate_path),
            ],
            # NF-2026-01401: never inside the caller's repository; in the
            # AppContainer that cwd is a worker worktree whose gitdir the
            # sandbox cannot read, and git merge-file dies there.
            cwd=home,
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None, b""
    finally:
        try:
            os.unlink(base_tmp)
        except OSError:
            pass
    # git caps a conflict count at 127; 128+ is a die/usage exit and 255 a
    # negative error on Windows, never a conflict count (NF-2026-01401).
    if result.returncode < 0 or result.returncode >= 128:
        return None, b""
    return result.returncode, result.stdout


# git's own conflict marker size; ``--marker-size`` moves it off any run length
# an input already uses (NF-2026-03185).
_DEFAULT_MARKER_SIZE = 7
_MARKER_CHARS = b"<|=>"
# The leading run of one marker character at the start of a line.
_MARKER_RUN_RE = re.compile(rb"^(?:<+|\|+|=+|>+)", re.MULTILINE)


def _marker_re(size: int) -> re.Pattern[bytes]:
    """A line git could have written as a conflict marker of ``size`` characters."""

    alternatives = b"|".join(re.escape(bytes([char]) * size) for char in _MARKER_CHARS)
    return re.compile(rb"^(?:" + alternatives + rb")(?=\s|\Z)")


def _diff3_markers(size: int) -> tuple[bytes, bytes, bytes, bytes]:
    """The four marker lines ``_merge_file(diff3=True)`` writes, in block order."""

    return (
        b"<" * size + b" canonical",
        b"|" * size + b" base",
        b"=" * size,
        b">" * size + b" candidate",
    )


def _free_marker_size(inputs: Iterable[bytes]) -> int:
    """The smallest marker size no input line can be mistaken for a marker of.

    A line is only a marker of size N when its marker-character run is exactly
    N long, so a size no input run has cannot collide (NF-2026-03185).
    """

    used = {
        len(run.group()) for data in inputs for run in _MARKER_RUN_RE.finditer(data)
    }
    size = _DEFAULT_MARKER_SIZE
    while size in used:
        size += 1
    return size


def _both_inserts(first: list[bytes], second: list[bytes]) -> list[bytes]:
    """Two inserts at one point, ``first`` leading; one that holds the other is enough.

    git keeps equal inserts once.  An insert that is part of the other one is
    the same work landed twice, so its lines are not doubled either.
    """

    for part, whole in ((first, second), (second, first)):
        size = len(part)
        if any(whole[at : at + size] == part for at in range(len(whole) - size + 1)):
            return whole
    return first + second


def _resolve_block(
    ours: list[bytes], base: list[bytes], theirs: list[bytes]
) -> list[bytes] | None:
    """One conflict block with both sides' work kept, or None for a real conflict.

    Two inserts at one point keep both, canonical first (NF-2026-02838).  A side
    that still holds the base lines only added lines around them, so the other
    side's version takes the place of those base lines (NF-2026-03297).  The
    base lines must occur exactly once there: with two copies (a closing brace)
    the original one would be a guess.  A side that deleted the base lines stays
    a conflict.
    """

    size = len(base)
    if not size:
        return _both_inserts(ours, theirs)
    ours_at, theirs_at = (
        [at for at in range(len(side) - size + 1) if side[at : at + size] == base]
        for side in (ours, theirs)
    )
    if len(ours_at) > 1 or len(theirs_at) > 1:
        return None
    if ours_at and theirs_at:
        first, second = ours_at[0], theirs_at[0]
        return (
            _both_inserts(ours[:first], theirs[:second]) + base
            + _both_inserts(ours[first + size :], theirs[second + size :])
        )
    if ours_at and theirs:
        return ours[: ours_at[0]] + theirs + ours[ours_at[0] + size :]
    if theirs_at and ours:
        return theirs[: theirs_at[0]] + ours + theirs[theirs_at[0] + size :]
    return None


def _resolve_conflicts(
    diff3_output: bytes, marker_size: int = _DEFAULT_MARKER_SIZE
) -> tuple[bytes, int] | None:
    """The merged bytes and block count when every block resolves, else None.

    None also covers unbalanced or unexpected markers and an output without
    any block, so nothing unproven counts as resolved (NF-2026-02838).
    ``marker_size`` is the size the merge ran with.
    """

    marker_re = _marker_re(marker_size)
    markers = _diff3_markers(marker_size)
    merged: list[bytes] = []
    sections: list[list[bytes]] = []  # canonical, base, candidate of the open block
    blocks = 0
    for raw in diff3_output.split(b"\n"):
        if not marker_re.match(raw):
            (sections[-1] if sections else merged).append(raw)
            continue
        if raw.rstrip(b"\r") != markers[len(sections)]:
            return None
        if len(sections) < 3:
            sections.append([])
            continue
        block = _resolve_block(*sections)
        if block is None:
            return None
        merged += block
        sections = []
        blocks += 1
    return (b"\n".join(merged), blocks) if blocks and not sections else None


def _own_line_ending(data: bytes) -> bytes | None:
    """CRLF or LF by the first line break of ``data``; None without one."""

    pos = data.find(b"\n")
    if pos < 0:
        return None
    return b"\r\n" if data[pos - 1 : pos] == b"\r" else b"\n"


def _with_final_newline(inputs: tuple[bytes, ...]) -> tuple[bytes, ...]:
    """Complete every non-empty input that lacks a final newline.

    The line ending is the input's own, else the first other input's, else LF.
    Without it an append also changes the old last line, so git sees a changed
    base line on both sides instead of two inserts (NF-2026-03185).
    """

    fallback = next(
        (eol for eol in map(_own_line_ending, inputs) if eol), b"\n"
    )
    return tuple(
        data + (_own_line_ending(data) or fallback)
        if data and not data.endswith(b"\n")
        else data
        for data in inputs
    )


def _merge_concurrent_inserts(
    home: Path, parent_path: Path, base: bytes, candidate_path: Path
) -> bytes | None:
    """Keep both sides when in every conflict one side only inserted lines.

    ``_resolve_block`` decides each block; None when any block is a real
    conflict or git fails (NF-2026-02838, NF-2026-03297).  Inputs
    without a final newline are completed in temporary copies under ``home``
    first, so the result ends with a newline; the canonical and worktree files
    are never written.  The run uses a marker size no input line has, so a
    line that already looks like a marker cannot be mistaken for one
    (NF-2026-03185).
    """

    try:
        inputs = (base, parent_path.read_bytes(), candidate_path.read_bytes())
    except OSError:
        return None
    base, parent_bytes, candidate_bytes = _with_final_newline(inputs)
    size = _free_marker_size(inputs)
    copies: list[Path] = []
    try:
        paths = []
        for path, original, completed in (
            (parent_path, inputs[1], parent_bytes),
            (candidate_path, inputs[2], candidate_bytes),
        ):
            if completed != original:
                fd, name = tempfile.mkstemp(dir=home)
                copies.append(Path(name))
                with os.fdopen(fd, "wb") as fh:
                    fh.write(completed)
                path = copies[-1]
            paths.append(path)
        # diff3 also stops git's default refinement from collapsing lines both
        # inserts share (a blank separator, a closing brace) into one copy.
        conflicts, marked = _merge_file(
            home, paths[0], base, paths[1], diff3=True, marker_size=size
        )
    except OSError:
        return None
    finally:
        for copy in copies:
            try:
                copy.unlink()
            except OSError:
                pass
    resolved = _resolve_conflicts(marked, size) if conflicts else None
    # git caps the exit code at 127 conflicts.
    if resolved is None or min(resolved[1], 127) != conflicts:
        return None
    return resolved[0]


def plan_merges(
    workspace: WorkerWorkspace,
    changed: Iterable[str],
    observed: dict[str, str] | None = None,
) -> dict[str, bytes]:
    """Merge drifted changed paths; skip any path that cannot be merged.

    Only paths whose canonical hash matches neither the recorded parent
    baseline nor the candidate worktree are considered.  A path additionally
    needs a recorded blob OID whose verified digest equals the parent baseline
    and regular parent and candidate files.  A conflict in which one side only
    inserted lines keeps both sides (NF-2026-02838, NF-2026-03297).  Any other
    conflict exit code raises ``promotion_merge_conflict`` before any canonical
    write; binary or failed merges leave the path for ``promote``'s existing
    parent-changed refusal.
    """

    repo = workspace.repo.resolve()
    worktree = workspace.path.resolve()
    merges: dict[str, bytes] = {}
    for rel in sorted(set(changed)):
        canonical_hash = _hash_path(repo / rel)
        candidate_hash = _hash_path(worktree / rel)
        if canonical_hash in {
            workspace.parent_baseline.get(rel),
            candidate_hash,
        }:
            continue
        oid = (workspace.parent_baseline_blob or {}).get(rel)
        expected_digest = _parent_digest(workspace, rel)
        parent_path = repo / rel
        candidate_path = worktree / rel
        if (
            not oid
            or expected_digest is None
            or not _regular_file(parent_path)
            or not _regular_file(candidate_path)
        ):
            continue
        base = _cat_blob(repo, oid)
        if base is None or hashlib.sha256(base).hexdigest() != expected_digest:
            continue
        returncode, merged_bytes = _merge_file(
            workspace.home, parent_path, base, candidate_path
        )
        if returncode is None:
            continue
        if returncode != 0:
            if _merge_attribute_is_union(workspace.home, repo, rel):
                # NF-2026-02452: ``merge=union`` keeps both sides' inserts.
                returncode, merged_bytes = _merge_file(
                    workspace.home, parent_path, base, candidate_path, union=True
                )
                if returncode is None:
                    continue
            else:
                both_inserts = _merge_concurrent_inserts(
                    workspace.home, parent_path, base, candidate_path
                )
                if both_inserts is not None:
                    returncode, merged_bytes = 0, both_inserts
        if returncode != 0:
            raise WorkspaceError(
                f"promotion_merge_conflict:{rel}:conflicts={returncode}"
                + conflict_detail(
                    workspace.parent_baseline.get(rel), canonical_hash, candidate_hash
                )
            )
        merges[rel] = merged_bytes
        if observed is not None:
            observed[rel] = canonical_hash
    return merges


def promote_merged(
    workspace: WorkerWorkspace,
    changed: Iterable[str],
    *, merged_hashes: dict[str, str] | None = None,
    promote_fn: Callable[..., list[str]] = promote,
) -> list[str]:
    """Promote changed paths, three-way merging drifted parent files first.

    With no mergeable drift this is exactly ``promote``.  Otherwise a private
    temp directory under the workspace home holds every changed path (merged
    bytes for merged paths, candidate bytes and mode for the rest, deletions
    absent) and ``promote`` runs against that tree with the merged paths'
    parent baseline updated to the current canonical hashes, reusing
    ``promote``'s scope, race and write guards.  When ``merged_hashes`` is
    provided it must equal the merged paths' sha256 mapping.
    """
    observed: dict[str, str] = {}
    changed_rel = drop_noop_candidate_paths(workspace, changed)  # NF-2026-02452
    merges = plan_merges(workspace, changed_rel, observed)
    if merged_hashes is not None and merged_path_hashes(merges) != {
        str(rel): str(digest) for rel, digest in merged_hashes.items()
    }:
        raise WorkspaceError("promotion_merge_changed_since_validation")
    if not merges:
        return promote_fn(workspace, changed_rel)
    tmp = Path(tempfile.mkdtemp(dir=workspace.home))
    try:
        source = workspace.path
        parent_baseline = dict(workspace.parent_baseline)
        for rel in changed_rel:
            origin = source / rel
            destination = tmp / rel
            if rel in merges:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(merges[rel])
                os.chmod(destination, stat.S_IMODE(origin.stat().st_mode))
            elif origin.is_symlink():
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(os.readlink(origin), destination)
            elif origin.is_file():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(origin, destination)
            # Paths that no longer exist stay absent so promote deletes them.
        for rel in merges:
            # A canonical write after plan_merges hashed the parent fails closed
            # (NF-2026-01381). ponytail: an A->B->A flip inside that window passes;
            # snapshot parent bytes into merge-file if promotions race that tightly.
            current_parent = _hash_path(workspace.repo / rel)
            if current_parent != observed[rel]:
                raise WorkspaceError(
                    f"promotion_merge_parent_changed:{rel}"
                    + conflict_detail(
                        observed[rel], current_parent, _hash_path(source / rel)
                    )
                )
            parent_baseline[rel] = current_parent
        return promote_fn(
            replace(workspace, path=tmp, parent_baseline=parent_baseline),
            changed_rel,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def refuse_promotion_conflicts(
    workspace: WorkerWorkspace, changed: Iterable[str]
) -> None:
    """Promotion's pre-write conflict decision, as a dry run (NF-2026-03020).

    Follows the route ``process_launcher._promote_accepted_candidate`` takes and
    raises the identical ``WorkspaceError`` before any validation: a workspace
    without recorded parent blobs faces ``promotion_preflight`` (``promote``'s
    own check) directly; otherwise ``promote_merged``'s noop drop and the
    ``plan_merges`` dry run (``promotion_merge_conflict``) come first, and the
    remaining paths face ``promotion_preflight`` with each merged path's
    baseline moved to the canonical hash it merged against, exactly what
    ``promote_merged`` hands ``promote``.  Nothing is written anywhere;
    promotion re-runs every check as the final authority.
    """
    if not getattr(workspace, "parent_baseline_blob", None):
        promotion_preflight(workspace, changed)
        return
    observed: dict[str, str] = {}
    changed_rel = drop_noop_candidate_paths(workspace, changed)
    plan_merges(workspace, changed_rel, observed)
    if observed:
        workspace = replace(
            workspace, parent_baseline={**workspace.parent_baseline, **observed}
        )
    promotion_preflight(workspace, changed_rel)


ReworkRebase = Callable[[list[tuple[str, bytes | None]]], dict[str, bytes | None]]

REWORK_CONFLICT_SCHEMA_ID = "aiworkhub.rework_base_drift_conflict.v1"
_CONFLICT_DIFF_PATH_LIMIT = 16_000  # chars of predecessor diff kept per path
_CONFLICT_DIFF_TOTAL_LIMIT = 48_000  # chars of predecessor diff kept in all
_DIFF_TRUNCATED = "\n...[diff truncated]"


def _predecessor_diff(relative: str, ancestor: bytes, theirs: bytes) -> str:
    """Unified diff of the predecessor's bytes against its own base, bounded."""
    diff = "\n".join(
        difflib.unified_diff(
            ancestor.decode("utf-8", "replace").splitlines(),
            theirs.decode("utf-8", "replace").splitlines(),
            fromfile=f"a/{relative}",
            tofile=f"b/{relative}",
            lineterm="",
        )
    )
    if len(diff) > _CONFLICT_DIFF_PATH_LIMIT:
        return diff[:_CONFLICT_DIFF_PATH_LIMIT] + _DIFF_TRUNCATED
    return diff


def rework_conflict_notice(
    diffs: dict[str, str], records: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Typed, bounded ``rework_base_drift_conflict:<paths>`` notice payload.

    ``records`` (NF-2026-02723) are the typed per-path conflict records --
    kind, base/predecessor digests and the predecessor's bytes -- bounded by
    ``REWORK_CONFLICT_STORE_BYTES``; they ride into ``rework_overlay.json``
    and from there into the worker prompt and the durable task event.
    """
    paths = sorted(diffs)
    remaining = _CONFLICT_DIFF_TOTAL_LIMIT
    entries: list[dict[str, Any]] = []
    for path in paths:
        full = diffs[path]
        diff = full[: max(remaining, 0)]
        remaining -= len(diff)
        cut = len(diff) < len(full)
        entries.append({
            "path": path,
            "predecessor_diff": diff + _DIFF_TRUNCATED if cut else diff,
            "truncated": cut or full.endswith(_DIFF_TRUNCATED),
        })
    notice: dict[str, Any] = {
        "schema_id": REWORK_CONFLICT_SCHEMA_ID,
        "notice": f"rework_base_drift_conflict:{','.join(paths)}",
        "paths": paths,
        "instruction": (
            "Canonical changed these paths after your predecessor launched, so its "
            "edits could not be merged. Each path now holds CURRENT canonical "
            "bytes; re-apply the predecessor's change from predecessor_diff. A "
            "record's full predecessor bytes are inline, or else in the readable "
            "file at its predecessor_path (sha256 == predecessor_sha256)."
        ),
        "conflicts": entries,
    }
    if records is not None:
        # A record count over the cap never makes the rebase raise: the first
        # REWORK_CONFLICT_MAX_RECORDS paths are kept and the rest are counted
        # (``paths``/``conflicts`` above stay complete).  Inlined records keep
        # ``predecessor_path`` too: the prompt re-bounds them with a smaller
        # budget and must still name the readable copy (NF-2026-02913).
        ordered = sorted(records, key=lambda record: str(record.get("path") or ""))
        notice["records"] = bound_rework_conflict_records(
            ordered[:REWORK_CONFLICT_MAX_RECORDS],
            REWORK_CONFLICT_STORE_BYTES,
            keep_inline_paths=True,
        )
        omitted = len(ordered) - REWORK_CONFLICT_MAX_RECORDS
        if omitted > 0:
            notice["records_omitted"] = omitted
    return notice


def write_rework_conflict_notice(
    home: Path, diffs: dict[str, str], records: list[dict[str, Any]] | None = None
) -> Path:
    """Write the notice beside ``rework_overlay.json`` in the request HOME.

    NF-2026-02913: every record's raw predecessor bytes are first written,
    digest-checked, under ``<HOME>/rework_conflict_predecessors`` (the HOME
    root, which the worker sandbox can read, unlike ``task_mcp_worker_runtime``)
    and the records name the copy as ``predecessor_path``, so a predecessor
    too large to inline stays readable by the worker.
    """
    target = home / "task_mcp_worker_runtime" / REWORK_CONFLICT_NOTICE_NAME
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if records is not None:
        try:
            records = materialize_rework_conflict_predecessors(home, records)
        except (ValueError, OSError) as exc:
            raise WorkspaceError(f"rework_conflict_predecessor_failed:{exc}") from exc
    target.write_text(
        json.dumps(rework_conflict_notice(diffs, records), indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    return target


def rework_base_drift_rebase(
    repo: Path,
    worktree: Path,
    source: WorkerWorkspace,
    notice_home: Path | None = None,
) -> ReworkRebase | None:
    """3-way merge P0=``source.base_oid`` predecessor bytes onto S0
    (NF-2026-01113): ours=S0, base=P0, theirs=predecessor; conflicts and
    symlink/gitlink drift fail closed. ``changed_path_hashes`` pins theirs
    before this merge, never the merged output.

    With ``notice_home`` given, a regular-file CONTENT conflict no longer
    raises: the path merges to S0's current canonical bytes and the typed
    ``rework_base_drift_conflict`` notice (path -> predecessor diff) is written
    into that request HOME (NF-2026-02165); a regular-file add/add with
    different bytes is handled the same way (NF-2026-02721). Every other
    refusal is unchanged.
    A validation-only replay passes None because no worker exists to read a
    notice, so a conflict stays a clear refusal (NF-2026-02210).
    """
    base = source.base_oid
    if not base or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base) is None:
        raise WorkspaceError("rework_base_invalid" if base else "rework_base_unknown")
    if base == (successor := _isolated_worktree_base_oid(repo, worktree)):
        return None

    def git(failure: str, *args: str) -> Any:
        done = _run(["git", *args], cwd=worktree, phase="rework_base_drift", text=False)
        if done.returncode != 0 and failure:
            raise WorkspaceError(failure)
        return None if done.returncode else done.stdout

    def rebase(planned: list[tuple[str, bytes | None]]) -> dict[str, bytes | None]:
        names = [relative for relative, _ in planned]
        argv = ("--literal-pathspecs", "diff-tree", "-r", "-z", base, successor, "--", *names)
        fields = os.fsdecode(git("rework_base_drift_diff_failed", *argv)).split("\0")
        drifted = {path: meta.split()  # [":old_mode", new_mode, P0 oid, S0 oid, status]
                   for meta, path in zip(fields[::2], fields[1::2], strict=False)}
        merged: dict[str, bytes | None] = {}
        hard_conflicts: list[str] = []
        conflicts: dict[str, str] = {}
        conflict_records: list[dict[str, Any]] = []
        content_conflicts: set[str] = set()
        # The sparse worktree holds no .gitattributes and git 2.47 then
        # converts nothing, so both EOL filters read S0's attributes.
        attr_source = f"--attr-source={successor}"

        def launch_ancestor(relative: str, failure: str, scratch_file: Path) -> str | None:
            """P0's recorded launch-time canonical blob, re-cleaned for S0.

            A predecessor provisioned over promoted-but-uncommitted canonical
            bytes really started from those bytes, not from ``base``'s tree. The
            ``base`` ancestor then makes ours AND theirs both look like they
            added the seeded hunk, so an adjacent worker edit conflicts and the
            relaunch fails with a false ``rework_base_drift`` (NF-2026-01431).
            An unrecorded, misshaped, unreadable or digest-mismatched blob keeps
            the ``base`` ancestor; the re-clean is required because an
            un-normalised ancestor would conflict on EOL alone.
            """
            oid = source.parent_baseline_blob.get(relative)
            if not oid or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", oid) is None:
                return None
            raw = _cat_blob(repo, oid)
            digest = _parent_digest(source, relative)
            if raw is None or digest is None or hashlib.sha256(raw).hexdigest() != digest:
                return None
            scratch_file.write_bytes(raw)
            recorded = (attr_source, "hash-object", "-w", f"--path={relative}", str(scratch_file))
            return os.fsdecode(git(failure, *recorded)).strip() or None

        # Scratch lives under the repo runtime root, never system temp, and is
        # removed on exit (NF-2026-02165).
        scratch_root = configured_runtime_root(repo) / "rebase-scratch"
        scratch_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(prefix="aiworkhub-rebase-", dir=scratch_root) as scratch:
            sides = [Path(scratch, name) for name in ("ours", "base", "theirs")]
            for relative, theirs in (entry for entry in planned if entry[0] in drifted):
                failed = f"rework_base_drift_blob_failed:{relative}"
                clean = (attr_source, "hash-object", "-w", f"--path={relative}", str(sides[2]))
                meta = drifted[relative]
                ancestor, ours = (None if set(oid) == {"0"} else oid for oid in meta[2:4])
                launch_blob = launch_ancestor(relative, failed, sides[1])
                ancestor = launch_blob or ancestor
                sides[2].write_bytes(theirs or b"")
                result = None if theirs is None else os.fsdecode(git(failed, *clean)).strip()
                if {meta[0].lstrip(":"), meta[1]} - {"100644", "100755", "000000"}:
                    result = ""
                elif result in (ancestor, ours):
                    result = ours
                elif result is None and ancestor == ours:
                    pass  # theirs deleted a path ours kept at its launch bytes: propagate the deletion
                elif notice_home is not None and ancestor is None and None not in (ours, result):
                    # NF-2026-02721: a regular-file add/add (absent at P0, added by
                    # both sides with different bytes) is a content conflict: provision
                    # S0's canonical bytes and hand the predecessor's add diff to the worker.
                    conflicts[relative] = _predecessor_diff(relative, b"", theirs or b"")
                    conflict_records.append(
                        rework_conflict_record(relative, "add_add", None, theirs or b"")
                    )
                    result = ours
                elif None in (ancestor, ours, result):
                    result = ""
                else:
                    for side, oid in zip(sides, (ours, ancestor, result), strict=True):
                        side.write_bytes(git(failed, "cat-file", "blob", str(oid)))
                    merge = _run(["git", "merge-file", "-p", *map(str, sides)],
                                 cwd=worktree, phase="rework_base_drift", text=False)
                    three_way = merge.stdout if merge.returncode == 0 else None
                    # Exit 1..127 is the conflict count; <0, 255 (binary refusal)
                    # or any other failure stays a hard refusal.
                    content_conflict = 1 <= merge.returncode <= 127
                    if content_conflict and launch_blob:
                        # NF-2026-03297: the same rule promotion uses, so the
                        # worker never redoes work that merges by itself. Only on
                        # the verified launch bytes: against a guessed ancestor a
                        # line both sides already had looks like two inserts.
                        three_way = _merge_concurrent_inserts(
                            Path(scratch), sides[0], sides[1].read_bytes(), sides[2]
                        )
                        content_conflict = three_way is None
                    if notice_home is not None and content_conflict:
                        # A regular-file content conflict: provision CURRENT canonical
                        # bytes and keep the predecessor's own diff for the worker.
                        conflicts[relative] = _predecessor_diff(
                            relative, sides[1].read_bytes(), sides[2].read_bytes()
                        )
                        # NF-2026-02723: the RAW predecessor bytes, which match
                        # changed_path_hashes and the sealed delta; sides[2] holds
                        # the git-cleaned blob.
                        conflict_records.append(rework_conflict_record(
                            relative, "content", sides[1].read_bytes(), theirs or b""
                        ))
                        result = ours
                    else:
                        if content_conflict:
                            content_conflicts.add(relative)
                        sides[2].write_bytes(three_way or b"")
                        result = "" if three_way is None else os.fsdecode(git(failed, *clean)).strip()
                if result == "":
                    hard_conflicts.append(relative)
                else:
                    checkout = (attr_source, "cat-file", "--filters", f"--path={relative}", str(result))
                    # NF-2026-02602: keep the path's real line-ending style --
                    # canonical's on-disk bytes, else the predecessor's -- instead
                    # of whatever core.autocrlf would render. Smudge/filter
                    # attributes still apply; only the EOL decision moves here.
                    canonical_path = repo / relative
                    reference = theirs
                    if _regular_file(canonical_path):
                        try:
                            reference = canonical_path.read_bytes()
                        except OSError:
                            pass
                    # A NUL-bearing reference (a working-tree-encoding path such
                    # as UTF-16) keeps git's own rendering: its style is unreadable.
                    if reference is None or b"\0" in reference:
                        merged[relative] = result and git(failed, *checkout)
                    else:
                        raw_eol = ("-c", "core.autocrlf=false", "-c", "core.eol=lf")
                        rendered = result and git(failed, *raw_eol, *checkout)
                        merged[relative] = rendered and _eol_styled(rendered, reference)
        if hard_conflicts:
            refusal = WorkspaceError(f"rework_base_drift:{','.join(sorted(hard_conflicts))}")
            # NF-2026-02623: the message is unchanged; the typed attribute is set
            # only when EVERY refused path is a regular-file content conflict, so a
            # symlink/gitlink/delete-modify/binary refusal in the mix stays final.
            if set(hard_conflicts) <= content_conflicts:
                refusal.content_conflict_paths = tuple(sorted(hard_conflicts))  # type: ignore[attr-defined]
            raise refusal
        if conflicts and notice_home is not None:
            write_rework_conflict_notice(notice_home, conflicts, conflict_records)
        return merged

    return rebase


def _launch_tree_blob(repo: Path, base_oid: str | None, rel: str) -> bytes | None:
    """The predecessor's launch-time COMMITTED bytes for one path."""

    if not base_oid or _OID_RE.fullmatch(base_oid) is None:
        return None
    return _cat_blob(repo, f"{base_oid}:{rel}")


def _merge_drifted_seed(
    repo: Path,
    worktree: Path,
    source: WorkerWorkspace,
    paths: list[str],
    *,
    rebased_hashes: dict[str, str] | None = None,
) -> None:
    """Merge drifted canonical into seeded bytes that cannot be pinned.

    Without a usable recorded blob the merge cannot be deferred to promotion,
    so it happens here: ours=current canonical, base=the predecessor's
    launch-time committed bytes (the empty one when the predecessor was given
    no file at all), theirs=the seeded bytes, which the merged result replaces.
    An unobtainable ancestor, an ancestor that does not hash to the recorded
    parent digest, an irregular file or a conflict refuses provisioning by name
    instead of handing the successor bytes whose promotion would revert
    canonical.
    """

    with tempfile.TemporaryDirectory(prefix="aiworkhub-drift-") as scratch:
        for rel in paths:
            parent_path = repo / rel
            candidate_path = worktree / rel
            recorded = source.parent_baseline.get(rel)
            base = (
                b""
                if recorded is None
                else _launch_tree_blob(repo, source.base_oid, rel)
            )
            if (
                base is None
                or not _regular_file(parent_path)
                or not _regular_file(candidate_path)
            ):
                raise WorkspaceError(f"rework_canonical_drift_conflict:{rel}")
            # ``base_oid`` is the predecessor's real ancestor only while its
            # committed blob still hashes to the recorded parent digest: an
            # uncommitted accept moves canonical without moving ``base_oid``,
            # so merging on that blob can resurrect a hunk canonical dropped.
            # This is the identity ``rework_pinned_parent_baseline`` already
            # demands of a pinned blob, so an unverifiable ancestor refuses.
            digest = _parent_digest(source, rel)
            if recorded is not None and (
                digest is None or hashlib.sha256(base).hexdigest() != digest
            ):
                raise WorkspaceError(f"rework_canonical_drift_conflict:{rel}")
            # NF-2026-02602: the committed ancestor is normalised while the
            # canonical and seeded bytes are raw, so mixed EOL sides would
            # conflict on line endings alone. Merge all three as LF and give the
            # result canonical's on-disk style.
            try:
                canonical = parent_path.read_bytes()
                seeded = candidate_path.read_bytes()
            except OSError:
                raise WorkspaceError(f"rework_canonical_drift_conflict:{rel}") from None
            lf_sides = (Path(scratch, "canonical"), Path(scratch, "candidate"))
            lf_sides[0].write_bytes(_eol_normalised(canonical))
            lf_sides[1].write_bytes(_eol_normalised(seeded))
            base = _eol_normalised(base)
            returncode, merged = _merge_file(
                Path(scratch), lf_sides[0], base, lf_sides[1]
            )
            # Two different new files share no ancestor: keeping both would
            # glue one whole file after the other.
            if returncode and recorded is not None:
                kept = _merge_concurrent_inserts(
                    Path(scratch), lf_sides[0], base, lf_sides[1]
                )
                if kept is not None:
                    returncode, merged = 0, kept
            if returncode != 0:  # ``None`` is merge-file itself failing.
                raise WorkspaceError(f"rework_canonical_drift_conflict:{rel}")
            merged = _eol_styled(merged, canonical)
            candidate_path.write_bytes(merged)
            if rebased_hashes is not None:
                rebased_hashes[rel] = hashlib.sha256(merged).hexdigest()


def rework_pinned_parent_baseline(
    repo: Path,
    worktree: Path,
    source: WorkerWorkspace,
    seeded: Iterable[str],
    canonical: dict[str, str | None],
    *,
    rebased_hashes: dict[str, str] | None = None,
) -> tuple[dict[str, str | None], dict[str, str]]:
    """Pin the PREDECESSOR's parent baseline over every rework-seeded path.

    ``create_workspace`` records ``parent_baseline`` from the CURRENT canonical
    tree, but a rework worktree is seeded with the predecessor's whole-file
    bytes.  When canonical drifted between the two launches -- an accept that
    promoted into the working tree without committing, so ``base_oid`` never
    moved and ``rework_base_drift_rebase`` above saw no drift at all -- the
    recorded base equals canonical, the candidate diff therefore "removes" the
    drifted hunk, and the promotion merge faithfully applies that removal
    (NF-2026-01452).

    The predecessor's own recorded parent digest and blob OID are the real
    merge ancestor, so returning them makes ``plan_merges`` run base=predecessor
    parent, ours=current canonical, theirs=candidate and keep BOTH hunks.  A
    path whose recorded blob is unavailable cannot defer that merge and goes to
    ``_merge_drifted_seed``; a path canonical never touched is left exactly as
    ``create_workspace`` recorded it.  ``rebased_hashes``, when given, receives
    the digest of every seed-time merge so a sealed inherited output is credited.
    """

    baseline: dict[str, str | None] = {}
    blobs: dict[str, str] = {}
    unpinned: list[str] = []
    for rel in sorted(set(seeded)):
        recorded = source.parent_baseline.get(rel)
        if recorded == canonical.get(rel):
            continue
        oid = str((source.parent_baseline_blob or {}).get(rel) or "")
        digest = _parent_digest(source, rel)
        raw = (
            _cat_blob(repo, oid)
            if digest is not None and _OID_RE.fullmatch(oid) is not None
            else None
        )
        if raw is not None and hashlib.sha256(raw).hexdigest() == digest:
            baseline[rel] = recorded
            blobs[rel] = oid
        else:
            unpinned.append(rel)
    if unpinned:
        _merge_drifted_seed(
            repo, worktree, source, unpinned, rebased_hashes=rebased_hashes
        )
    return baseline, blobs


def drop_replay_grant_for_base_conflict(
    repo: Path,
    task_id: str,
    paths: "list[str] | tuple[str, ...]",
    *,
    actor: str,
    cause: str = "",
) -> tuple[bool, str]:
    """Drop a pending card's validation-only replay grant, audited (NF-2026-02623).

    A replay whose base-drift rebase hits a regular-file content conflict can
    never validate; the grant is consumed under ``replay_base_conflict:<paths>``
    so the same launch can fall through to a provider rework.  Same card-CAS and
    ``task_events`` row shape as the stale-grant consumption in ``task_store``;
    any store trouble or a card that is no longer the pending one fails closed.

    ``cause`` (NF-2026-03078) is a launch-side predecessor-gate refusal instead
    of a conflict: the same drop is then audited as event and reason prefix
    ``replay_predecessor_gate_unusable`` and ``paths`` is ignored.
    """
    import sqlite3
    from datetime import datetime, timezone

    from . import task_store

    event = "replay_predecessor_gate_unusable" if cause else "replay_base_conflict"
    reason = (
        f"{event}:{cause}"
        if cause
        else f"{event}:" + ",".join(sorted(str(path) for path in paths))
    )
    try:
        _readiness, db_path = task_store._require_ready(repo)
        conn = task_store._connect(db_path)
    except (task_store.TaskStoreError, task_store.StorageNotReadyError, sqlite3.Error, OSError) as exc:
        return False, f"{event}_store_unavailable:{exc}"[:300]
    try:
        row = conn.execute(
            "SELECT card_json FROM tasks WHERE task_id=? AND status='pending'", (task_id,)
        ).fetchone()
        if row is None:
            return False, f"{event}_card_not_pending"
        preimage = row["card_json"]
        card = json.loads(preimage)
        grant = card.get("validation_only_replay_authorization") if isinstance(card, dict) else None
        if not isinstance(grant, dict):
            return False, f"{event}_grant_absent"
        card.pop("validation_only_replay_authorization", None)
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            "UPDATE tasks SET card_json=?, updated_at=? WHERE task_id=? "
            "AND status='pending' AND card_json=?",
            (json.dumps(card, ensure_ascii=False, sort_keys=True), now, task_id, preimage),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False, f"{event}_card_changed"
        conn.execute(
            "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) "
            "VALUES (?,?,?,?,?)",
            (
                task_id,
                event,
                actor[:120],
                json.dumps(
                    {
                        "reason": reason,
                        "claim_epoch": card.get("claim_epoch"),
                        "consumed_authorization": grant,
                        "recorded_at": now,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now,
            ),
        )
        conn.commit()
        return True, reason
    except (sqlite3.Error, ValueError) as exc:
        conn.rollback()
        return False, f"{event}_store_failed:{exc}"[:300]
    finally:
        conn.close()
