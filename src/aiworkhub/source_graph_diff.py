"""Source Graph diff core: read a worker candidate's change without a shell.

RM-2026-00071.  Managers and reviewers read a candidate through Source Graph
instead of ``git -C <worktree> diff``.  This module is the pure core only; the
MCP ``mode=diff`` wiring lives elsewhere.

Nothing here owns a rule of its own:

* the changed-path set of a registered worker worktree is exactly
  ``worker_workspace.changed_paths`` -- the rule accept/promotion uses, so a
  coordinator-seeded ``.gitignore`` rewrite, ignored caches and spill never
  appear;
* worktree registration and the recorded base OID come from the same
  process-free ``.git`` control-file verification the workspace uses;
* changed functions/classes come from the Source Graph extractor
  (``source_graph_ast.extract_file_from_bytes``), not a second parser;
* the directory walk skips ``source_graph.DEFAULT_EXCLUDE_DIR_NAMES``;
* per-file hashing is ``worker_workspace._hash_path`` fanned out with the
  shared ``parallelism`` width policy.

Every path is proven to lie inside the verified repository, and a request id
is proven to name a registered worktree, before any candidate byte is read.
"""

from __future__ import annotations

import dataclasses
import difflib
import functools
import hashlib
import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence

from . import parallelism, source_graph, source_graph_ast, worker_workspace
from .semantic_edit import _split_lines

SCHEMA_ID = "aiworkhub.source_graph_diff.v1"
# The page cap: every page's ``page_bytes`` (inventory, hunk entries and
# envelope included) stays <= ``byte_budget`` once the budget can hold one
# page's envelope (NF-2026-02362).
DEFAULT_BYTE_BUDGET = 32 * 1024
MAX_FILE_BYTES = source_graph.SOURCE_GRAPH_AUTHENTICATED_FILE_BYTE_LIMIT
GIT_TIMEOUT_SECONDS = 60.0
_CURSOR_PREFIX = "sgd1"
_INVENTORY_CURSOR_PREFIX = "sgd1i"
_ITEM_SEPARATOR_BYTES = len(", ")
_SYMBOL_KINDS = frozenset({"function", "method", "class", "async_function"})
_WORKTREES_RELATIVE = Path(".aiworkhub") / "runtime" / "worktrees"


class SourceGraphDiffError(ValueError):
    """A refused request; ``str(error)`` is a stable machine reason."""


# ---- authority checks (no candidate byte is read before these pass) --------


def _verified_repo(repo: Path) -> Path:
    try:
        root = Path(repo).resolve(strict=True)
    except OSError as exc:
        raise SourceGraphDiffError("repository_unavailable") from exc
    marker = root / ".git"
    if not root.is_dir() or not (marker.is_dir() or marker.is_file()):
        raise SourceGraphDiffError("repository_unverified")
    return root


def _inside_repo(root: Path, candidate: Path | str) -> Path:
    raw = Path(candidate)
    if not raw.is_absolute():
        raw = root / raw
    resolved = raw.resolve(strict=False)
    if resolved != root and root not in resolved.parents:
        raise SourceGraphDiffError("path_outside_repository")
    return resolved


def registered_worktree(repo: Path, request_id: str) -> tuple[Path, Path, str]:
    """Return ``(repo_root, worktree, admin_head_oid)`` or refuse.

    The worktree must sit at the canonical per-request location and be a
    linked worktree whose administrative record belongs to ``repo``.  A request
    whose worktree is gone is refused as ``worktree_not_registered:<state>``
    (:class:`NotRegisteredError`), the state naming what the request is now.
    """
    root = _verified_repo(repo)
    if not isinstance(request_id, str) or not worker_workspace._REQUEST_ID_RE.fullmatch(
        request_id
    ):
        raise SourceGraphDiffError("invalid_request_id")
    path = _inside_repo(root, _WORKTREES_RELATIVE / request_id / "worktree")
    if not path.is_dir():
        raise NotRegisteredError(_standing(root, request_id))
    try:
        head = worker_workspace._isolated_worktree_base_oid(root, path)
    except (OSError, worker_workspace.WorkspaceError) as exc:
        raise NotRegisteredError(_standing(root, request_id)) from exc
    return root, path, head


# ---- requests whose worktree is gone (NF-2026-02705) -----------------------------

AUTHORITY_ACCEPTED_COMMIT = "accepted_commit"
UNKNOWN_STATE = "unknown"
# A request whose card exists but was never accepted (rejected, archived, ...).
NOT_ACCEPTED_STATE = "not_accepted"
# No scanned card matched and the scan stopped at ``_CARD_SCAN_LIMIT``.
CARD_SCAN_LIMIT_STATE = "card_scan_limit_reached"
_FINISHED_STATES = frozenset({"finished", "done"})
# The request's card or accept commit could not be read: not "no such request".
LOOKUP_FAILED_STATE = "state_lookup_failed"
_OID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_STATE_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")
_ACCEPT_LOG_LIMIT = 16
_CARD_SCAN_LIMIT = 2000
# The trailers ``accept_commit._trailers`` stamps on every accept commit; the
# NF-2026-02705 test builds its commit with that function, so a drift fails there.
_REQUEST_TRAILER = "AIWorkHub-Request: "
_TASK_TRAILER = "AIWorkHub-Task: "


@dataclasses.dataclass(frozen=True)
class AcceptedRequest:
    """What an accepted request's card and accept commit prove together."""

    task_id: str
    base_oid: str
    accept_commit: str
    promoted_paths: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class RequestStanding:
    """``state`` names a gone request; ``accepted`` is set only when it is servable."""

    state: str
    accepted: AcceptedRequest | None = None


class NotRegisteredError(SourceGraphDiffError):
    """A request without a registered worktree; ``standing`` says what it is now."""

    def __init__(self, standing: RequestStanding) -> None:
        super().__init__(f"worktree_not_registered:{standing.state}")
        self.standing = standing


def _holders(detail: Any) -> list[Mapping[str, Any]]:
    if not isinstance(detail, Mapping):
        return []
    nested = detail.get("card")
    return [detail, nested] if isinstance(nested, Mapping) else [detail]


def _first(holders: Sequence[Mapping[str, Any]], key: str) -> Any:
    for holder in holders:
        if key in holder:
            return holder[key]
    return None


def _state_name(value: Any) -> str:
    text = str(value or "").lower()
    return text if _STATE_RE.fullmatch(text) else UNKNOWN_STATE


def _accept_commits(root: Path, request_id: str) -> list[tuple[str, str]]:
    """``(commit, task id)`` of the commits stamped with exactly ``request_id``."""
    out = _git_output(
        root,
        ["log", "-z", f"-n{_ACCEPT_LOG_LIMIT}", "--format=%H%n%B", "--fixed-strings",
         f"--grep={_REQUEST_TRAILER}{request_id}", "HEAD"],
        None, "git_log_failed",
    )
    found: list[tuple[str, str]] = []
    for record in out.split(b"\0"):
        sha, _newline, body = record.decode("utf-8", "replace").strip().partition("\n")
        lines = [line.rstrip() for line in body.splitlines()]
        if not _OID_RE.fullmatch(sha) or _REQUEST_TRAILER + request_id not in lines:
            continue
        task_id = next(
            (line[len(_TASK_TRAILER):].strip() for line in lines if line.startswith(_TASK_TRAILER)),
            "",
        )
        if task_id:
            found.append((sha, task_id))
    return found


def _sealed_promotion(holders: Sequence[Mapping[str, Any]]) -> tuple[str, tuple[str, ...]] | None:
    """The card's sealed ``(base_oid, promoted paths)``; ``None`` unless well-formed."""
    terminal = _first(holders, "terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    if not isinstance(evidence, Mapping):
        return None
    workspace = evidence.get("workspace")
    base_oid = workspace.get("base_oid") if isinstance(workspace, Mapping) else None
    changed = evidence.get("changed_paths")
    if (
        not isinstance(base_oid, str) or not _OID_RE.fullmatch(base_oid)
        or not isinstance(changed, list) or not changed
    ):
        return None
    paths: set[str] = set()
    for path in changed:
        if (
            not isinstance(path, str) or not path or "\0" in path
            or Path(path).is_absolute() or ".." in Path(path).parts
        ):
            return None
        paths.add(path)
    return base_oid, tuple(sorted(paths))


def _evidence_request_id(holders: Sequence[Mapping[str, Any]]) -> Any:
    terminal = _first(holders, "terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    identity = evidence.get("request_identity") if isinstance(evidence, Mapping) else None
    return identity.get("request_id") if isinstance(identity, Mapping) else None


def _card_for_request(
    task_store: Any, root: Path, request_id: str
) -> tuple[list[Mapping[str, Any]], bool]:
    """``(holders, scan_truncated)``; ``holders`` is empty when no scanned card matches."""
    scanned = 0
    for card in task_store.list_task_cards(root, limit=_CARD_SCAN_LIMIT):
        scanned += 1
        holders = _holders(card)
        if (
            _first(holders, "accepted_request_id") == request_id
            or _evidence_request_id(holders) == request_id
        ):
            return holders, False
    return [], scanned >= _CARD_SCAN_LIMIT


def _resolve_standing(root: Path, request_id: str) -> RequestStanding:
    from . import task_store
    from .repository_state import PROJECT_MANIFEST_REL

    # No manifest or no task database, no card: nothing is read or created for an unknown id.
    # Presence only, so a manifest that exists but is broken still fails the lookup below.
    manifest = root / PROJECT_MANIFEST_REL
    if not (manifest.exists() or manifest.is_symlink()):
        return RequestStanding(UNKNOWN_STATE)
    if not task_store.canonical_db_path(root).is_file():
        return RequestStanding(UNKNOWN_STATE)
    for commit, task_id in _accept_commits(root, request_id):
        holders = _holders(task_store.get_task(root, task_id))
        if (
            _first(holders, "status") != "finished"
            or _first(holders, "accepted_request_id") != request_id
        ):
            continue
        sealed = _sealed_promotion(holders)
        if sealed is None or _evidence_request_id(holders) != request_id:
            return RequestStanding("accepted_evidence_invalid")
        return RequestStanding(
            AUTHORITY_ACCEPTED_COMMIT, AcceptedRequest(task_id, sealed[0], commit, sealed[1])
        )
    holders, truncated = _card_for_request(task_store, root, request_id)
    if not holders:
        return RequestStanding(CARD_SCAN_LIMIT_STATE if truncated else UNKNOWN_STATE)
    accepted_by = _first(holders, "accepted_request_id")
    if accepted_by == request_id:
        # Accepted, yet no commit carries its trailers: skipped, failed or off HEAD.
        return RequestStanding("accepted_without_commit")
    if accepted_by:
        return RequestStanding("superseded")
    state = _state_name(_first(holders, "status"))
    # A never-accepted request must not report finished/done: its worker may be done.
    if state in _FINISHED_STATES:
        return RequestStanding(NOT_ACCEPTED_STATE)
    return RequestStanding(state)


def _standing(root: Path, request_id: str) -> RequestStanding:
    """Never raises; a lookup that fails leaves the request ``unknown``, never accepted."""
    try:
        return _resolve_standing(root, request_id)
    except Exception:  # noqa: BLE001 -- fail closed to a named refusal
        return RequestStanding(LOOKUP_FAILED_STATE)


def _diff_accepted(
    root: Path, request_id: str, accepted: AcceptedRequest, *,
    base_oid: str | None, byte_budget: int, cursor: str | None, query: str = "",
) -> dict[str, Any]:
    """``git diff base_oid..accept_commit`` over the promoted paths."""
    if base_oid and base_oid != accepted.base_oid:
        raise SourceGraphDiffError("base_oid_mismatch")
    relatives = list(accepted.promoted_paths)
    for relative in relatives:
        _inside_repo(root, relative)
    old = _base_blobs(root, accepted.base_oid, relatives)
    new = _base_blobs(root, accepted.accept_commit, relatives)
    return _assemble(
        root, root, old, new, byte_budget=byte_budget, cursor=cursor, query=query,
        repo_prefixes=("", ""),
        extra={
            "request_id": request_id, "base_oid": accepted.base_oid,
            "accept_commit": accepted.accept_commit,
            "authority_state": AUTHORITY_ACCEPTED_COMMIT,
        },
    )


# ---- per-file fan-out ----------------------------------------------------------


def _fan_out(
    function: Callable[[tuple[Path, str]], Any], items: Sequence[tuple[Path, str]],
    max_workers: int | None,
) -> list[Any]:
    if max_workers is None:
        workers, _selection = parallelism.compute_worker_count(
            candidate_count=len(items), reserve=1
        )
    else:
        workers = max(1, int(max_workers))
    if workers <= 1 or len(items) < 2:
        return [function(item) for item in items]
    # hashlib and file reads release the GIL, so threads use real cores
    # without pickling paths into child processes.
    with parallelism.worker_pool_scope(), ThreadPoolExecutor(workers) as pool:
        return list(pool.map(function, items))


def _hash_one(item: tuple[Path, str]) -> str | None:
    root, relative = item
    return worker_workspace._hash_path(root / relative)


def _map_files(
    function: Callable[[tuple[Path, str]], Any],
    root: Path,
    relatives: Sequence[str],
    max_workers: int | None,
) -> dict[str, Any]:
    """The one pooled per-file map: sorted, de-duplicated, order-stable."""
    ordered = sorted(set(relatives))
    items = [(root, relative) for relative in ordered]
    return dict(zip(ordered, _fan_out(function, items, max_workers)))


def hash_files(
    root: Path, relatives: Sequence[str], *, max_workers: int | None = None
) -> dict[str, str | None]:
    """Hash ``relatives`` under ``root``; identical at any worker count."""
    return _map_files(_hash_one, root, relatives, max_workers)


# ---- byte sources ------------------------------------------------------------


class _Oversized:
    """Marks a side over ``MAX_FILE_BYTES``: reported and skipped, never read."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "OVERSIZED"


OVERSIZED = _Oversized()


class _Unreadable:
    """Marks a side whose read raised ``OSError``: reported and skipped."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "UNREADABLE"


UNREADABLE = _Unreadable()
Blob = bytes | _Oversized | _Unreadable | None


def _normalize(raw: Blob) -> Blob:
    """Fold CRLF to LF in text content, as git's ``text`` clean filter does.

    The old side comes from the object store (LF) while the new side is the
    checkout, which ``core.autocrlf``/``eol=crlf`` writes as CRLF.  Folding both
    sides alike keeps a one-line edit one hunk and a moved file a rename.
    """
    if not isinstance(raw, bytes) or b"\x00" in raw:
        return raw
    return raw.replace(b"\r\n", b"\n")


def _read_side(path: Path) -> Blob:
    # A locked, unreadable or vanished file (removed between the walk and
    # the read) is reported and skipped, never a raw OSError.
    try:
        if path.is_symlink():
            return ("symlink:" + os.readlink(path)).encode("utf-8", "surrogateescape")
        if not path.is_file():
            return None
        if path.stat().st_size > MAX_FILE_BYTES:
            return OVERSIZED
        return path.read_bytes()
    except OSError:
        return UNREADABLE


def _read_one(item: tuple[Path, str]) -> Blob:
    root, relative = item
    return _read_side(root / relative)


def _git_output(worktree: Path, args: Sequence[str], stdin: bytes | None, reason: str) -> bytes:
    """Run git without a shell; any failure is the module's typed refusal."""
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=worktree,
            input=stdin,
            stdin=subprocess.DEVNULL if stdin is None else None,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SourceGraphDiffError(reason) from exc
    if completed.returncode != 0:
        raise SourceGraphDiffError(reason)
    return completed.stdout


def _base_entries(
    worktree: Path, base_oid: str, relatives: Sequence[str]
) -> dict[str, tuple[bytes, bytes, str, int]]:
    """``path -> (mode, type, object id, size)`` for entries present in ``base_oid``.

    Existence is decided by the tree listing itself: a path is present exactly
    when ``ls-tree`` names it, so no git message is ever parsed.
    """
    entries: dict[str, tuple[bytes, bytes, str, int]] = {}
    for start in range(0, len(relatives), 256):
        out = _git_output(
            worktree,
            ["--literal-pathspecs", "ls-tree", "-z", "-l", "--full-tree", base_oid,
             "--", *relatives[start:start + 256]],
            None, "git_ls_tree_failed",
        )
        for record in out.split(b"\0"):
            if not record:
                continue
            meta, tab, name = record.partition(b"\t")
            fields = meta.split()
            if not tab or len(fields) != 4:
                raise SourceGraphDiffError("git_ls_tree_output_invalid")
            mode, kind, oid, size = fields
            entries[name.decode("utf-8", "surrogateescape")] = (
                mode, kind, oid.decode("ascii"), int(size) if size.isdigit() else -1,
            )
    return entries


def _base_blobs(worktree: Path, base_oid: str, relatives: Sequence[str]) -> dict[str, Blob]:
    if not relatives:
        return {}
    # Sizes come with the listing, so an oversized base blob is never read.
    blobs: dict[str, Blob] = {}
    wanted: list[tuple[str, str, bool]] = []
    entries = _base_entries(worktree, base_oid, relatives)
    for relative in relatives:
        entry = entries.get(relative)
        if entry is None or entry[1] != b"blob":
            blobs[relative] = None
        elif entry[3] > MAX_FILE_BYTES:
            blobs[relative] = OVERSIZED
        else:
            wanted.append((relative, entry[2], entry[0] == b"120000"))
    if wanted:
        # Object ids, not ``rev:path`` specs, so no path text reaches cat-file.
        spec = "".join(f"{oid}\n" for _relative, oid, _link in wanted).encode("ascii")
        out = _git_output(worktree, ["cat-file", "--batch"], spec, "git_cat_file_failed")
        offset = 0
        try:
            for relative, _oid, link in wanted:
                newline = out.index(b"\n", offset)
                size = int(out[offset:newline].split()[2])
                offset = newline + 1
                data = out[offset:offset + size]
                # A symlink blob holds its target; describe it as the worktree side does.
                blobs[relative] = b"symlink:" + data if link else data
                offset += size + 1
        except (ValueError, IndexError) as exc:
            raise SourceGraphDiffError("git_cat_file_output_invalid") from exc
    return {relative: blobs[relative] for relative in relatives}


# ---- classification, hunks and symbols ---------------------------------------


def _digest(raw: Blob) -> str | None:
    return hashlib.sha256(raw).hexdigest() if isinstance(raw, bytes) else None


def _classify(
    old: Mapping[str, Blob], new: Mapping[str, Blob],
    raw_old: Mapping[str, Blob], raw_new: Mapping[str, Blob],
) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for relative in sorted(set(old) | set(new)):
        before, after = old.get(relative), new.get(relative)
        if before is None and after is None:
            continue
        oversized = isinstance(before, _Oversized) or isinstance(after, _Oversized)
        unreadable = isinstance(before, _Unreadable) or isinstance(after, _Unreadable)
        if before == after and not (oversized or unreadable):
            if raw_old.get(relative) != raw_new.get(relative):
                # Only CRLF/LF differs: the file is promoted, so report it.
                rows[relative] = {
                    "status": "modified", "path": relative, "old_path": relative,
                    "line_endings_only": True,
                }
            continue
        # A created file is "added" and still gets its hunks (pinned by
        # tests/test_manager_correction_prepare_nf02819.py, NF-2026-02819).
        status = "added" if before is None else "deleted" if after is None else "modified"
        rows[relative] = {"status": status, "path": relative, "old_path": relative}
        if unreadable:
            rows[relative]["unreadable"] = True
        elif oversized:
            rows[relative]["oversized"] = True
    # Renames match on the normalized bytes both sides are diffed with.
    added_by_digest: dict[str, list[str]] = {}
    for relative, row in rows.items():
        digest = _digest(new.get(relative)) if row["status"] == "added" else None
        if digest is not None:
            added_by_digest.setdefault(digest, []).append(relative)
    for relative in sorted(rows):
        row = rows[relative]
        digest = _digest(old.get(relative)) if row["status"] == "deleted" else None
        candidates = added_by_digest.get(digest) if digest is not None else None
        if not candidates:
            continue
        destination = candidates.pop(0)
        rows[destination] = {"status": "renamed", "path": destination, "old_path": relative}
        del rows[relative]
    return [rows[key] for key in sorted(rows)]


def _decode(raw: bytes | None) -> str | None:
    if raw is None:
        return ""
    if b"\x00" in raw:
        return None
    return raw.decode("utf-8", "replace")


def _hides_byte_change(
    before: bytes | None, after: bytes | None, old_lines: list[str], new_lines: list[str]
) -> bool:
    """True when a line the text diff pairs as unchanged still differs in bytes.

    ``errors="replace"`` folds every invalid byte to U+FFFD, so lines that differ
    only in invalid UTF-8 decode alike and the diff has nothing to show for them.
    """
    if before is None or after is None or before == after:
        return False
    if old_lines == new_lines:
        return True
    # ``surrogateescape`` keeps each invalid byte distinct and never moves a
    # ``\n``, so these lines pair one for one with the decoded ones.
    old_raw = _split_lines(before.decode("utf-8", "surrogateescape"))
    new_raw = _split_lines(after.decode("utf-8", "surrogateescape"))
    if old_raw == old_lines and new_raw == new_lines:
        return False  # valid UTF-8 differs exactly where its text does
    # ``unified_diff`` draws its pairing with this same matcher: the equal lines
    # are the context it prints and the stretches it leaves out.
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines)
    return any(
        old_raw[i:i + size] != new_raw[j:j + size]
        for i, j, size in matcher.get_matching_blocks()
    )


def _file_hunks(row: Mapping[str, Any], before: bytes | None, after: bytes | None) -> list[dict[str, Any]]:
    old_text, new_text = _decode(before), _decode(after)
    binary: list[dict[str, Any]] = [
        {"path": row["path"], "header": "binary", "text": "Binary files differ\n"}
    ]
    if old_text is None or new_text is None:
        return binary
    old_lines, new_lines = _split_lines(old_text), _split_lines(new_text)
    if _hides_byte_change(before, after, old_lines, new_lines):
        # A line changed only in invalid UTF-8 reads as unchanged, alone or beside
        # a visible edit; report the file as binary, not silence.
        return binary
    lines = list(difflib.unified_diff(
        old_lines, new_lines,
        fromfile=f"a/{row['old_path']}", tofile=f"b/{row['path']}", n=3,
    ))
    hunks: list[dict[str, Any]] = []
    for line in lines[2:]:
        if not line.endswith("\n"):
            line += "\n\\ No newline at end of file\n"
        if line.startswith("@@"):
            hunks.append({"path": row["path"], "header": line.rstrip("\n"), "text": line})
        elif hunks:
            hunks[-1]["text"] += line
    return hunks


@functools.lru_cache(maxsize=32)  # keyed by the bytes: every page of a diff asks again
def _entities(
    root: Path, relative: str, raw: bytes | None
) -> tuple[dict[str, tuple[str, str, str]], str | None]:
    """Return ``(symbols, failure_reason)``.

    Only a real extraction error (parse/decode) is a failure. A language
    without a symbol extractor (``file_evidence_only``, unsupported) simply
    has no symbols, on both sides, and carries no marker.
    """
    if raw is None:
        return {}, None
    extraction = source_graph_ast.extract_file_from_bytes(
        root, root / relative, raw, build_revision=source_graph.BUILD_REVISION
    )
    if extraction.status in {"file_evidence_only", "unsupported_fail_closed"}:
        return {}, None
    if extraction.status != "ok":
        detail = str(getattr(extraction, "error", "") or "")[:160]
        return {}, f"{extraction.status}:{detail}" if detail else extraction.status
    # AST line numbers count only \n, \r\n and \r; str.splitlines would also
    # break on \f, \v, \x1c-\x1e, \x85, U+2028/9 and shift every later body.
    text = raw.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.removesuffix("\n") for line in _split_lines(text)]
    prefix = f"{relative}."
    found: dict[str, tuple[str, str, str]] = {}
    for entity in extraction.entities:
        if entity.kind not in _SYMBOL_KINDS or not entity.qualname.startswith(prefix):
            continue
        body = "\n".join(lines[entity.line_start - 1:entity.line_end])
        found[entity.qualname[len(prefix):]] = (entity.kind, entity.qualname, body)
    return found, None


def _changed_symbols(
    root_old: Path, root_new: Path, row: dict[str, Any],
    before: bytes | None, after: bytes | None,
) -> list[dict[str, Any]]:
    old, old_failure = _entities(root_old, row["old_path"], before)
    new, new_failure = _entities(root_new, row["path"], after)
    if old_failure or new_failure:
        # One side is unreadable: its symbols are unknown, so no delta is
        # claimed rather than reporting the other side as wholly added/deleted.
        side, reason = ("base", old_failure) if old_failure else ("candidate", new_failure)
        row["symbols_unavailable"] = {"side": side, "reason": reason}
        return []
    changes: list[dict[str, Any]] = []
    for symbol in sorted(set(old) | set(new)):
        if symbol in old and symbol in new and old[symbol][2] == new[symbol][2]:
            continue
        change = "added" if symbol not in old else "deleted" if symbol not in new else "modified"
        kind, _qualname, _body = new.get(symbol) or old[symbol]
        # No qualname: it is ``path.symbol``, and cost a third of the inventory.
        changes.append({
            "path": row["path"], "symbol": symbol, "kind": kind, "change": change,
        })
    return changes


# ---- byte-budgeted pagination -----------------------------------------------


def _fingerprint(files: Sequence[Mapping[str, Any]], hunks: Sequence[Mapping[str, Any]]) -> str:
    digest = hashlib.sha256()
    for row in files:
        # A non-UTF-8 POSIX file name arrives surrogate-escaped; encode it
        # as tolerantly as the hunk text below.
        digest.update(
            f"{row['status']}\0{row['old_path']}\0{row['path']}\0".encode(
                "utf-8", "surrogateescape"
            )
        )
    for hunk in hunks:
        digest.update(hunk["text"].encode("utf-8", "surrogateescape"))
    return digest.hexdigest()[:16]


def _ascii_digits(text: str) -> bool:
    # str.isdigit() alone admits '²' and other digits int() then rejects.
    return text.isascii() and text.isdigit()


def page_bytes(page: Any) -> int:
    """The size a diff page's ``byte_budget`` caps (NF-2026-02362).

    ``json.dumps`` defaults: ASCII-escaped with ``", "``/``": "`` separators,
    never smaller than the compact or UTF-8 encoding a transport sends.
    """
    return len(json.dumps(page))


def _parse_cursor(cursor: str | None, fingerprint: str) -> tuple[bool, int, int]:
    """``(in_inventory, index, offset)``; no cursor starts at the inventory."""
    if cursor is None or cursor == "":
        return True, 0, 0
    if not isinstance(cursor, str):
        raise SourceGraphDiffError("cursor_invalid")
    parts = cursor.split(":")
    if (
        len(parts) != 4 or parts[0] not in (_CURSOR_PREFIX, _INVENTORY_CURSOR_PREFIX)
        or not _ascii_digits(parts[1]) or not _ascii_digits(parts[2])
    ):
        raise SourceGraphDiffError("cursor_invalid")
    if parts[3] != fingerprint:
        raise SourceGraphDiffError("cursor_stale")
    in_inventory = parts[0] == _INVENTORY_CURSOR_PREFIX
    if in_inventory and parts[2] != "0":
        raise SourceGraphDiffError("cursor_invalid")
    return in_inventory, int(parts[1]), int(parts[2])


def _char_end(data: bytes, offset: int, allowance: int) -> int:
    """The last UTF-8 character boundary at or before ``offset + allowance``."""
    end = min(len(data), offset + max(0, allowance))
    while end < len(data) and end > offset and (data[end] & 0xC0) == 0x80:
        end -= 1
    return end


def _fitting_end(data: bytes, offset: int, allowance: int) -> int:
    """The largest ``end`` whose JSON-escaped ``data[offset:end]`` fits ``allowance``.

    Escaping never shrinks a byte, so the raw boundary bounds the search.
    """
    end = _char_end(data, offset, allowance)
    if end == offset:
        return end
    text = data[offset:end].decode("utf-8", "surrogateescape")
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if page_bytes(text[:middle]) - 2 <= allowance:
            low = middle
        else:
            high = middle - 1
    return offset + len(text[:low].encode("utf-8", "surrogateescape"))


def _paginate(
    hunks: Sequence[Mapping[str, Any]], inventory: Mapping[str, Sequence[Mapping[str, Any]]],
    head: Mapping[str, Any], byte_budget: int, cursor: str | None, fingerprint: str,
) -> dict[str, Any]:
    """One page whose ``page_bytes`` stays within ``byte_budget``.

    The files/symbols/skipped inventory leads the cursor chain: the first page
    carries it (and pages on if it alone overflows); later pages carry only its
    ``inventory_total`` counts, then the hunk pieces in order.  A budget too
    small for one page's envelope still advances: such a page carries exactly
    one inventory row or one hunk piece of at most ``byte_budget`` raw bytes.
    """
    if byte_budget < 1:
        raise SourceGraphDiffError("byte_budget_invalid")
    in_inventory, index, offset = _parse_cursor(cursor, fingerprint)
    rows = [(key, row) for key, listed in inventory.items() for row in listed]
    if index > (len(rows) if in_inventory else len(hunks)):
        raise SourceGraphDiffError("cursor_invalid")
    sections: dict[str, list[Any]] = {key: [] for key in inventory}
    page: list[dict[str, Any]] = []
    marker = f"[source_graph_diff truncated at {byte_budget} bytes; resume with cursor]"

    def build(truncated: bool, next_cursor: str | None, shown: str | None) -> dict[str, Any]:
        return {
            **head, **sections,
            "inventory_total": {key: len(listed) for key, listed in inventory.items()},
            "fingerprint": fingerprint, "hunks": page, "hunk_total": len(hunks),
            "byte_budget": byte_budget, "truncated": truncated,
            "truncation_marker": shown, "next_cursor": next_cursor,
        }

    widest = max([len(rows), len(hunks), *(4 * len(hunk["text"]) for hunk in hunks)])
    widest_cursor = f"{_INVENTORY_CURSOR_PREFIX}:{widest}:{widest}:{fingerprint}"
    # An envelope bound for every final state ("false" outweighs "true").
    remaining = byte_budget - page_bytes(build(False, widest_cursor, marker))
    emitted = 0
    while in_inventory and index < len(rows):
        key, row = rows[index]
        cost = page_bytes(row) + _ITEM_SEPARATOR_BYTES
        if cost > remaining and emitted:
            break
        sections[key].append(row)
        remaining -= cost
        emitted += 1
        index += 1
    if in_inventory and index >= len(rows):
        in_inventory, index, offset = False, 0, 0
    while not in_inventory and index < len(hunks):
        hunk = hunks[index]
        data = hunk["text"].encode("utf-8", "surrogateescape")
        if offset > len(data):
            raise SourceGraphDiffError("cursor_invalid")
        entry = {
            "index": index, "path": hunk["path"], "header": hunk["header"],
            "offset": offset, "text": "", "complete": False,
        }
        end = _fitting_end(data, offset, remaining - page_bytes(entry) - _ITEM_SEPARATOR_BYTES)
        if end == offset:
            if emitted:
                break
            # Minimum progress: this budget cannot hold the page's envelope.
            end = _char_end(data, offset, byte_budget)
            if end == offset:
                end = offset + 1
                while end < len(data) and (data[end] & 0xC0) == 0x80:
                    end += 1
        entry["text"] = data[offset:end].decode("utf-8", "surrogateescape")
        entry["complete"] = end == len(data)
        page.append(entry)
        remaining -= page_bytes(entry) + _ITEM_SEPARATOR_BYTES
        emitted += 1
        offset = end
        if offset >= len(data):
            index, offset = index + 1, 0
    if in_inventory:
        return build(True, f"{_INVENTORY_CURSOR_PREFIX}:{index}:0:{fingerprint}", marker)
    truncated = index < len(hunks)
    next_cursor = f"{_CURSOR_PREFIX}:{index}:{offset}:{fingerprint}" if truncated else None
    return build(truncated, next_cursor, marker if truncated else None)


def _repo_path(prefix: str, relative: str) -> str:
    return f"{prefix}/{relative}" if prefix not in ("", ".") else relative


def _path_filter(
    files: list[dict[str, Any]], query: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The changed files ``query`` names, and the reply's record of that filter.

    A name is a repository path, a folder, or the tail of a path (``core.py``);
    several are separated by spaces or commas.  A query that names no changed file
    filters nothing when it is a plain word (``hunks``) and keeps no file when it
    is a path, so a path outside the change never answers with the whole change.
    """
    query = query.replace("\\", "/")
    names = [
        PurePosixPath(part).as_posix() for part in (query, *query.replace(",", " ").split())
    ]
    kept = [
        row for row in files if any(
            f"{row[side]}/".startswith(f"{name}/") or row[side].endswith(f"/{name}")
            for side in ("path", "old_path") for name in names
        )
    ]
    if not kept and "/" not in query:
        return files, {}
    return kept, {"path_filter": {"query": query, "files": len(kept), "of": len(files)}}


def _assemble(
    root_old: Path, root_new: Path, old: Mapping[str, Blob], new: Mapping[str, Blob],
    *, byte_budget: int, cursor: str | None, repo_prefixes: tuple[str, str],
    extra: Mapping[str, Any], query: str = "",
) -> dict[str, Any]:
    raw_old, raw_new = old, new
    old = {relative: _normalize(raw) for relative, raw in raw_old.items()}
    new = {relative: _normalize(raw) for relative, raw in raw_new.items()}
    # After the classification, so a rename keeps both of its sides.
    files, shown = _path_filter(_classify(old, new, raw_old, raw_new), query)
    hunks: list[dict[str, Any]] = []
    symbols: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for row in files:
        before, after = old.get(row["old_path"]), new.get(row["path"])
        if row.get("line_endings_only"):
            # Normalized text is identical: reported, but there is no hunk.
            continue
        if row.get("oversized") or row.get("unreadable"):
            # One oversized or unreadable file is reported and skipped; the
            # rest still diff.  The prefix names the side the reason blames.
            blamed = _Unreadable if row.get("unreadable") else _Oversized
            prefix, relative = (
                (repo_prefixes[0], row["old_path"])
                if after is None or isinstance(before, blamed)
                else (repo_prefixes[1], row["path"])
            )
            skipped.append(
                {"path": _repo_path(prefix, relative), "reason": "unreadable"}
                if row.get("unreadable") else {
                    "path": _repo_path(prefix, relative),
                    "reason": "file_over_byte_limit", "byte_limit": MAX_FILE_BYTES,
                }
            )
            continue
        hunks.extend(_file_hunks(row, before, after))
        changed = _changed_symbols(root_old, root_new, row, before, after)
        if row["status"] != "added":
            # A new file's only hunk is the whole file: its symbols are named there,
            # and rows for them pushed the hunks of the real edits off the page.
            symbols.extend(changed)
    fingerprint = _fingerprint(files, hunks)
    inventory = {"files": files, "symbols": symbols, "skipped": skipped}
    return _paginate(
        hunks, inventory, {"schema_id": SCHEMA_ID, **extra, **shown}, byte_budget, cursor,
        fingerprint,
    )


# ---- public entry points -------------------------------------------------------


def _launch_record(root: Path, path: Path, request_id: str) -> Mapping[str, Any] | None:
    """The request's recorded workspace; None, and seeded files show too, when it is gone."""
    from . import tree_baseline_projection as records

    return records._on_disk_workspace(
        {"request_id": request_id, "path": str(path)},
        records.request_metadata_path(records.default_process_dir(root), request_id),
    )


def diff_registered_worktree(
    repo: Path,
    request_id: str,
    *,
    workspace_metadata: Mapping[str, Any] | None = None,
    base_oid: str | None = None,
    byte_budget: int = DEFAULT_BYTE_BUDGET,
    cursor: str | None = None,
    max_workers: int | None = None,
    query: str = "",
) -> dict[str, Any]:
    """Diff a registered worker worktree against its recorded ``base_oid``.

    ``workspace_metadata`` is the coordinator's ``WorkerWorkspace`` record; its
    ``workspace_baseline`` is what lets ``changed_paths`` drop seeded noise.
    Omitted, the request's own launch record is read.  A ``query`` naming changed
    files or folders limits the diff to them (:func:`_path_filter`).
    """
    try:
        root, path, head = registered_worktree(repo, request_id)
    except NotRegisteredError as gone:
        # NF-2026-02705: an accepted request's worktree is reclaimed; its change
        # is read from git.  Any other gone state keeps its named refusal.
        if gone.standing.accepted is None:
            raise
        return _diff_accepted(
            _verified_repo(repo), request_id, gone.standing.accepted,
            base_oid=base_oid, byte_budget=byte_budget, cursor=cursor, query=query,
        )
    if workspace_metadata is None:
        workspace_metadata = _launch_record(root, path, request_id)
    if workspace_metadata is not None:
        workspace = worker_workspace.WorkerWorkspace.from_metadata(dict(workspace_metadata))
        if (
            workspace.request_id != request_id
            or workspace.repo != root
            or workspace.path != path
        ):
            raise SourceGraphDiffError("workspace_metadata_mismatch")
    else:
        workspace = worker_workspace.WorkerWorkspace(
            request_id=request_id, repo=root, path=path, home=path.parent / "home",
            allowed_writes=(), parent_baseline={}, workspace_baseline={},
        )
    recorded = base_oid or workspace.base_oid or head
    if base_oid and workspace.base_oid and base_oid != workspace.base_oid:
        raise SourceGraphDiffError("base_oid_mismatch")
    workspace = dataclasses.replace(workspace, base_oid=recorded)
    try:
        relatives = worker_workspace.changed_paths(workspace, git_timeout=GIT_TIMEOUT_SECONDS)
    except worker_workspace.WorkspaceError as exc:
        raise SourceGraphDiffError(f"changed_paths_failed:{exc}") from exc
    for relative in relatives:
        # The parent must stay inside; a symlink leaf is read, never followed.
        _inside_repo(path, Path(relative).parent)
    old = _base_blobs(path, recorded, relatives)
    new = _map_files(_read_one, path, relatives, max_workers)
    return _assemble(
        path, path, old, new, byte_budget=byte_budget, cursor=cursor, query=query,
        repo_prefixes=("", ""), extra={"request_id": request_id, "base_oid": recorded},
    )


def _walk(root: Path) -> list[str]:
    rows: list[str] = []
    for current, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in source_graph.DEFAULT_EXCLUDE_DIR_NAMES)
        base = Path(current)
        rows.extend((base / name).relative_to(root).as_posix() for name in names)
    return rows


def diff_directories(
    repo: Path,
    old_dir: Path | str,
    new_dir: Path | str,
    *,
    byte_budget: int = DEFAULT_BYTE_BUDGET,
    cursor: str | None = None,
    max_workers: int | None = None,
) -> dict[str, Any]:
    """Diff two directories that both lie inside the verified repository."""
    root = _verified_repo(repo)
    old_root, new_root = _inside_repo(root, old_dir), _inside_repo(root, new_dir)
    if not old_root.is_dir() or not new_root.is_dir():
        raise SourceGraphDiffError("directory_unavailable")
    old_paths, new_paths = _walk(old_root), _walk(new_root)
    old_hashes = hash_files(old_root, old_paths, max_workers=max_workers)
    new_hashes = hash_files(new_root, new_paths, max_workers=max_workers)
    changed = sorted(
        relative for relative in set(old_hashes) | set(new_hashes)
        if old_hashes.get(relative) != new_hashes.get(relative)
    )
    old = _map_files(_read_one, old_root, [r for r in changed if r in old_hashes], max_workers)
    new = _map_files(_read_one, new_root, [r for r in changed if r in new_hashes], max_workers)
    old_dir = old_root.relative_to(root).as_posix()
    new_dir = new_root.relative_to(root).as_posix()
    return _assemble(
        old_root, new_root, old, new, byte_budget=byte_budget, cursor=cursor,
        repo_prefixes=(old_dir, new_dir),
        extra={"old_dir": old_dir, "new_dir": new_dir},
    )
