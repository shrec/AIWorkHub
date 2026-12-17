"""Recent-accept clobber detector (NF-2026-02752).

A candidate built on a base older than a recently accepted card can silently
undo that card's lines while its promotion merge stays conflict-free: when the
recorded merge ancestor already carries the accept's lines and the candidate
does not, ``git merge-file`` takes the candidate's side.  For every changed
path an accept commit since the candidate's base touched, this module lands the
path exactly as ``promotion_merge.plan_merges`` would and names each hunk where
that landing removes lines the accept introduced and restores their pre-accept
content.

Bounded: only accept commits (the ``AIWorkHub-Task:`` trailer accept_commit
writes) in ``base..HEAD`` that touched a path the candidate changes, at most
:data:`MAX_ACCEPT_COMMITS` commits, :data:`MAX_PATHS` paths and
:data:`MAX_FILE_BYTES` per file.  Read-only and advisory: a finding is never an
``accept_review`` blocker, it routes the auto-accept lane to the manager.  An
unreadable history is a ``clobber_check_unavailable`` note, never a silent pass.
"""

from __future__ import annotations

import difflib
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping

SCHEMA_ID = "aiworkhub.recent_accept_clobber.v1"
# The accept_preview key, the review-packet key and the lane reason prefix.
PREVIEW_KEY = "recent_accept_clobber"
FINDING_KIND = "recent_accept_clobber"
NOTE_UNAVAILABLE = "clobber_check_unavailable"
STATE_CLEAR = "clear"
STATE_CLOBBER = "clobber"
STATE_UNAVAILABLE = "unavailable"
# The trailers accept_commit writes on every accept commit (accept_commit.py).
TASK_TRAILER = "AIWorkHub-Task"
REQUEST_TRAILER = "AIWorkHub-Request"
MAX_ACCEPT_COMMITS = 64
MAX_PATHS = 256
MAX_FILE_BYTES = 1_000_000
MAX_FINDINGS = 20
MAX_NOTES = 20
GIT_TIMEOUT_SECONDS = 60
FINDING_FIELDS = ("kind", "task_id", "request_id", "commit", "path", "line_start", "line_end")

_BLAME_HEADER = re.compile(r"^([0-9a-f]{40}|[0-9a-f]{64}) \d+ (\d+)(?: \d+)?$")


class _Unavailable(Exception):
    """One named reason the whole check could not be decided."""


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(
            ["git", "--literal-pathspecs", "-C", str(repo), "-c", "core.quotePath=false", *args],
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _git_ok(repo: Path, failure: str, *args: str) -> bytes:
    result = _git(repo, *args)
    if result is None or result.returncode != 0:
        raise _Unavailable(failure)
    return result.stdout


def _lines(data: bytes) -> list[str]:
    """Lines split on ``\\n`` only, as ``git blame`` numbers them."""
    lines = data.decode("utf-8", "replace").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def _trailer(body: str, key: str) -> str:
    value = ""
    prefix = f"{key}:"
    for line in body.splitlines():
        if line.startswith(prefix):
            value = line[len(prefix):].strip()
    return value[:200]


def _section(findings: list[dict[str, Any]], notes: list[str], checked: int) -> dict[str, Any]:
    state = STATE_CLOBBER if findings else (STATE_UNAVAILABLE if notes else STATE_CLEAR)
    return {
        "schema_id": SCHEMA_ID,
        "state": state,
        "finding_count": len(findings),
        "findings": findings[:MAX_FINDINGS],
        "notes": notes[:MAX_NOTES],
        "accept_commits_checked": checked,
    }


def _verified_base(repo: Path, base_oid: Any) -> str:
    from .promotion_merge import _OID_RE

    base = str(base_oid or "")
    if _OID_RE.fullmatch(base) is None:
        raise _Unavailable("base_oid_unrecorded")
    result = _git(repo, "merge-base", "--is-ancestor", base, "HEAD")
    if result is None or result.returncode not in (0, 1):
        raise _Unavailable("git_history_unreadable")
    if result.returncode == 1:
        raise _Unavailable("base_not_ancestor_of_head")
    return base


def _accept_commits(
    repo: Path, base: str, paths: list[str], notes: list[str]
) -> list[dict[str, Any]]:
    """Accept commits in ``base..HEAD`` touching ``paths``, newest first, capped."""
    raw = _git_ok(
        repo,
        "accept_history_unreadable",
        "log",
        f"--max-count={MAX_ACCEPT_COMMITS + 1}",
        "--no-renames",
        "--name-only",
        "--format=%x1e%H%x1f%B%x1f",
        f"{base}..HEAD",
        "--",
        *paths,
    )
    records = [rec for rec in raw.decode("utf-8", "replace").split("\x1e") if rec.strip()]
    if len(records) > MAX_ACCEPT_COMMITS:
        notes.append(f"{NOTE_UNAVAILABLE}:accept_commit_cap_exceeded:{MAX_ACCEPT_COMMITS}")
        records = records[:MAX_ACCEPT_COMMITS]
    wanted = set(paths)
    accepts: list[dict[str, Any]] = []
    for record in records:
        parts = record.split("\x1f", 2)
        if len(parts) != 3:
            raise _Unavailable("accept_history_unparsable")
        sha, body, names = parts
        task_id = _trailer(body, TASK_TRAILER)
        touched = sorted({name.strip() for name in names.splitlines() if name.strip()} & wanted)
        if task_id and touched:
            accepts.append({
                "commit": sha.strip(),
                "task_id": task_id,
                "request_id": _trailer(body, REQUEST_TRAILER),
                "paths": touched,
            })
    return accepts


def _base_blob(repo: Path, base: str, rel: str) -> bytes | None:
    """``rel`` at ``base``; ``b""`` when absent there, None when unreadable."""
    from .promotion_merge import _cat_blob

    listed = _git(repo, "ls-tree", "-z", base, "--", rel)
    if listed is None or listed.returncode != 0:
        return None
    if not listed.stdout.strip(b"\0"):
        return b""
    return _cat_blob(repo, f"{base}:{rel}")


def _blame(repo: Path, base: str, rel: str, current_path: Path) -> dict[int, str]:
    """0-based canonical line -> the commit after ``base`` that introduced it.

    ``^base`` with no positive revision blames ``--contents`` as a child of
    ``HEAD`` (uncommitted lines are the all-zero OID), stopping at ``base``.
    """
    raw = _git_ok(
        repo,
        f"blame_unreadable:{rel}",
        "blame",
        "--porcelain",
        "--contents",
        str(current_path),
        f"^{base}",
        "--",
        rel,
    )
    owners: dict[int, str] = {}
    sha, line_no = "", 0
    for line in raw.decode("utf-8", "replace").split("\n"):
        match = _BLAME_HEADER.match(line)
        if match:
            sha, line_no = match.group(1), int(match.group(2))
        elif line.startswith("\t") and sha:
            owners[line_no - 1] = sha
    return owners


def _contained(worktree: Path, rel: str) -> Path | None:
    """``worktree / rel`` when it stays inside ``worktree`` through no symlink, else None."""
    root, candidate = worktree.resolve(), worktree / rel
    try:
        if not candidate.resolve().is_relative_to(root):
            return None
        probe = worktree
        for part in Path(rel).parts:
            probe = probe / part
            if probe.is_symlink():
                return None
    except (OSError, RuntimeError, ValueError):
        return None
    return candidate


def _landed(
    repo: Path, worktree: Path, base: str, rel: str, ancestor_oid: str, scratch: Path,
    notes: list[str],
) -> tuple[bytes, bytes] | None:
    """``(canonical, landed)`` bytes for ``rel`` as plan_merges would land it."""
    from .promotion_merge import _OID_RE, _cat_blob, _merge_file, _regular_file

    current_path, candidate_path = repo / rel, _contained(worktree, rel)
    if not _regular_file(current_path):
        return None  # the accept's lines are no longer in the canonical tree
    if candidate_path is None:
        notes.append(f"{NOTE_UNAVAILABLE}:candidate_outside_worktree:{rel}")
        return None
    if not _regular_file(candidate_path):
        notes.append(f"{NOTE_UNAVAILABLE}:candidate_not_regular_file:{rel}")
        return None
    try:
        # Sized before any read: an oversized file is never loaded.
        if max(current_path.stat().st_size, candidate_path.stat().st_size) > MAX_FILE_BYTES:
            notes.append(f"{NOTE_UNAVAILABLE}:file_too_large:{rel}:{MAX_FILE_BYTES}")
            return None
        current, candidate = current_path.read_bytes(), candidate_path.read_bytes()
    except OSError:
        notes.append(f"{NOTE_UNAVAILABLE}:file_unreadable:{rel}")
        return None
    if b"\0" in current or b"\0" in candidate:
        notes.append(f"{NOTE_UNAVAILABLE}:binary_file:{rel}")
        return None
    if current == candidate:
        return None
    if ancestor_oid and _OID_RE.fullmatch(ancestor_oid) is None:
        notes.append(f"{NOTE_UNAVAILABLE}:ancestor_unreadable:{rel}")
        return None  # only a full hex object id ever reaches git
    ancestor = _cat_blob(repo, ancestor_oid) if ancestor_oid else _base_blob(repo, base, rel)
    if ancestor is None:
        notes.append(f"{NOTE_UNAVAILABLE}:ancestor_unreadable:{rel}")
        return None
    if ancestor == current:
        return current, candidate  # an undrifted path promotes the whole candidate
    returncode, merged = _merge_file(scratch, current_path, ancestor, candidate_path)
    if returncode is None:
        notes.append(f"{NOTE_UNAVAILABLE}:merge_unavailable:{rel}")
        return None
    # A conflicting merge lands nothing: promotion refuses it on its own.
    return (current, merged) if returncode == 0 else None


def _restored_lines(
    repo: Path, base: str, sha: str, rel: str, notes: list[str]
) -> tuple[set[str], set[str]] | None:
    """``(restored, added)`` stripped lines of accept ``sha`` on ``rel``; None (noted) when unreadable.

    ``restored``: lines the accept removed. A replacement line restores the
    pre-accept content when it is one of these: present before the accept or at
    the candidate's base, gone after it. The base counts because over chained
    accepts on one line ``sha^`` already holds an earlier accept's version, while
    a stale candidate restores the base's.
    ``added``: lines the accept inserted (not changed in place), absent both before
    it and at the base: a pure insert hunk, or the surplus lines of a replace hunk
    that grew; a replace that drops one of them undoes the accept even with new
    content, while rewriting a changed line with new content does not.
    """
    from .promotion_merge import _cat_blob

    before = _base_blob(repo, f"{sha}^", rel)
    origin = _base_blob(repo, base, rel)
    after = _cat_blob(repo, f"{sha}:{rel}")
    if before is None or origin is None or after is None:
        notes.append(f"{NOTE_UNAVAILABLE}:pre_accept_unreadable:{rel}")
        return None
    before_lines, after_lines = _lines(before), _lines(after)
    accept_lines = {line.strip() for line in after_lines if line.strip()}
    prior_lines = {line.strip() for line in before_lines + _lines(origin) if line.strip()}
    # A replace hunk pairs its first i2-i1 new lines with the old ones (changed in
    # place); only its surplus lines are inserted. An insert has i1 == i2.
    # ponytail: positional pairing, so an added line placed BEFORE its changed
    # neighbour counts the neighbour as added; that over-flags (fail-closed to
    # manager review), never under-flags. Pair by similarity if it gets noisy.
    inserted = {
        line.strip()
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
            None, before_lines, after_lines, autojunk=False
        ).get_opcodes()
        if tag in ("insert", "replace")
        for line in after_lines[j1 + i2 - i1:j2]
    }
    return prior_lines - accept_lines, (inserted & accept_lines) - prior_lines


def _path_findings(
    repo: Path, base: str, rel: str, landed: tuple[bytes, bytes],
    accepts: Mapping[str, Mapping[str, Any]], notes: list[str],
) -> list[dict[str, Any]]:
    owners = _blame(repo, base, rel, repo / rel)
    current_lines, landed_lines = _lines(landed[0]), _lines(landed[1])
    restored_by: dict[str, tuple[set[str], set[str]] | None] = {}
    findings: list[dict[str, Any]] = []
    matcher = difflib.SequenceMatcher(None, current_lines, landed_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag not in ("delete", "replace"):
            continue
        hits: dict[str, list[int]] = {}
        for index in range(i1, i2):
            sha = owners.get(index, "")
            if sha in accepts and current_lines[index].strip():
                hits.setdefault(sha, []).append(index)
        replacement = {line.strip() for line in landed_lines[j1:j2] if line.strip()}
        for sha, hit_indexes in sorted(hits.items()):
            indexes = hit_indexes
            if replacement:
                if sha not in restored_by:
                    restored_by[sha] = _restored_lines(repo, base, sha, rel, notes)
                accept_sets = restored_by[sha]
                # Unreadable pre-accept content fails closed: the finding stands.
                if accept_sets is not None and not replacement & accept_sets[0]:
                    # No replacement line restores a pre-accept line; only lines the
                    # accept added that this replace drops are still a clobber.
                    indexes = [
                        index for index in indexes
                        if current_lines[index].strip() in accept_sets[1]
                        and current_lines[index].strip() not in replacement
                    ]
                    if not indexes:
                        continue
            accept = accepts[sha]
            findings.append({
                "kind": FINDING_KIND,
                "task_id": accept["task_id"],
                "request_id": accept["request_id"],
                "commit": sha,
                "path": rel,
                "line_start": min(indexes) + 1,
                "line_end": max(indexes) + 1,
            })
    return findings


def detect(
    repo: str | Path,
    *,
    base_oid: str | None,
    candidate_root: str | Path,
    changed: Iterable[str],
    ancestor_blobs: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The clobber section for one candidate; unreadable history is a named note.

    ``ancestor_blobs`` maps a path to the recorded parent blob OID promotion
    merges against (``WorkerWorkspace.parent_baseline_blob``); a path without
    one merges against its content at ``base_oid``.
    """
    repo_path, worktree = Path(repo).resolve(), Path(candidate_root).resolve()
    notes: list[str] = []
    paths = sorted({str(path).replace("\\", "/") for path in changed if str(path)})
    if not paths:
        return _section([], notes, 0)
    if len(paths) > MAX_PATHS:
        notes.append(f"{NOTE_UNAVAILABLE}:path_cap_exceeded:{MAX_PATHS}")
        paths = paths[:MAX_PATHS]
    findings: list[dict[str, Any]] = []
    try:
        base = _verified_base(repo_path, base_oid)
        accepts = _accept_commits(repo_path, base, paths, notes)
        by_sha = {row["commit"]: row for row in accepts}
        overlapping = sorted({rel for row in accepts for rel in row["paths"]})
        if overlapping:
            with tempfile.TemporaryDirectory(prefix="aiworkhub-clobber-") as scratch:
                for rel in overlapping:
                    landed = _landed(
                        repo_path, worktree, base, rel,
                        str((ancestor_blobs or {}).get(rel) or ""), Path(scratch), notes,
                    )
                    if landed is not None:
                        findings.extend(
                            _path_findings(repo_path, base, rel, landed, by_sha, notes)
                        )
    except _Unavailable as exc:
        return _section(findings, [*notes, f"{NOTE_UNAVAILABLE}:{exc}"], 0)
    return _section(findings, notes, len(accepts))


def preview_section(
    repo: str | Path, evidence: Mapping[str, Any], changed: list[str]
) -> dict[str, Any]:
    """``accept_preview``'s section; never raises and never joins ``blockers``."""
    if not changed:
        return _section([], [], 0)
    try:
        from .worker_workspace import WorkerWorkspace

        workspace = WorkerWorkspace.from_metadata(evidence.get("workspace"))  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001 -- no workspace is a named note, never a pass
        return _section([], [f"{NOTE_UNAVAILABLE}:workspace_unavailable"], 0)
    try:
        return detect(
            repo,
            base_oid=workspace.base_oid,
            candidate_root=workspace.path,
            changed=changed,
            ancestor_blobs=workspace.parent_baseline_blob,
        )
    except Exception as exc:  # noqa: BLE001 -- a preview never raises at a manager
        return _section([], [f"{NOTE_UNAVAILABLE}:internal_error:{type(exc).__name__}"], 0)


def packet_section(preview: Any) -> dict[str, Any] | None:
    """The bounded copy of the preview section the auto-accept packet carries."""
    section = preview.get(PREVIEW_KEY) if isinstance(preview, Mapping) else None
    if section is None:
        return None
    if not isinstance(section, Mapping):
        return {"state": "malformed", "findings": [], "notes": []}
    rows = section.get("findings")
    notes = section.get("notes")
    return {
        "state": str(section.get("state") or "")[:20],
        "findings": [
            {key: row.get(key) if key.startswith("line_") else str(row.get(key) or "")[:200]
             for key in FINDING_FIELDS}
            for row in (rows if isinstance(rows, list) else [])[:MAX_FINDINGS]
            if isinstance(row, Mapping)
        ],
        "notes": [
            str(note)[:300] for note in (notes if isinstance(notes, list) else [])[:MAX_NOTES]
        ],
    }


def lane_refusal(section: Any) -> str:
    """The auto-accept refusal for one packet section; ``""`` only when clear."""
    if not isinstance(section, Mapping):
        return f"{NOTE_UNAVAILABLE}:malformed"
    rows = section.get("findings")
    findings = [row for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []
    state = str(section.get("state") or "")
    if findings or state == STATE_CLOBBER:
        detail = ",".join(
            f"{row.get('task_id') or 'unnamed'}:{row.get('path') or ''}"
            f":{row.get('line_start')}-{row.get('line_end')}"
            for row in findings[:3]
        )
        return f"{FINDING_KIND}:{detail or 'unnamed'}"
    notes = section.get("notes")
    notes = [str(note) for note in notes] if isinstance(notes, list) else []
    if state == STATE_CLEAR and not notes:
        return ""
    note = notes[0] if notes else f"state_{state or 'unknown'}"
    return note if note.startswith(f"{NOTE_UNAVAILABLE}:") else f"{NOTE_UNAVAILABLE}:{note}"
