"""Build and seal retained rework packets for a successor worker request."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

# Owner of the notice file name; promotion_merge writes it (NF-2026-02165).
REWORK_CONFLICT_NOTICE_NAME = "rework_base_drift_conflict.json"

# NF-2026-02723: the typed per-path conflict records promotion_merge computes
# (path, kind, base and predecessor digests, predecessor bytes) and their one
# bounding rule, shared by the HOME notice, the durable task event and the
# worker prompt block.  The store bound caps what is kept per attempt; the
# prompt passes its own (smaller) budget to the same function.
REWORK_CONFLICT_KINDS = frozenset({"content", "add_add"})
REWORK_CONFLICT_STORE_BYTES = 64 * 1024
REWORK_CONFLICT_MAX_RECORDS = 256
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def rework_conflict_record(
    path: str, kind: str, base: bytes | None, predecessor: bytes
) -> dict[str, Any]:
    """One unbounded conflict record; ``base`` is None for an add/add."""
    return {
        "path": path,
        "kind": kind,
        "base_sha256": None if base is None else hashlib.sha256(base).hexdigest(),
        "predecessor_sha256": hashlib.sha256(predecessor).hexdigest(),
        "content_base64": base64.b64encode(predecessor).decode("ascii"),
    }


def _record_content(record: Mapping[str, Any]) -> bytes | None:
    text = record.get("content_text")
    if isinstance(text, str):
        return text.encode("utf-8")
    encoded = record.get("content_base64")
    if isinstance(encoded, str):
        try:
            return base64.b64decode(encoded.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError):
            return None
    return None


# NF-2026-02913: the worker sandbox refuses the runtime ``rework_deltas`` blob
# store, so every conflict record's RAW predecessor bytes are also written to
# ``<request HOME>/<this dir>/<path>``.  The request HOME (not an in-worktree
# path) is used: it lives outside the worktree, so these copies never enter
# the changed-path, diff or scope checks, and the worker sandbox can read the
# HOME root (the worker keeps its own tool state there).  The copies sit
# directly under HOME, NOT beside the notice in ``task_mcp_worker_runtime``:
# that directory holds MCP material and the worker sandbox refuses it (EPERM,
# measured from a sandboxed worker), exactly like the blob store.
REWORK_CONFLICT_PREDECESSOR_DIR = "rework_conflict_predecessors"
_PREDECESSOR_PATH_MAX_CHARS = 4096


def rework_conflict_predecessor_root(home: Path) -> Path:
    """The request-HOME directory holding worker-readable predecessor copies."""
    return home / REWORK_CONFLICT_PREDECESSOR_DIR


def clear_rework_conflict_predecessors(home: Path) -> None:
    """Drop copies an earlier provisioning of this HOME left behind."""
    root = rework_conflict_predecessor_root(home)
    if root.is_symlink() or root.is_file():
        root.unlink()
    elif root.is_dir():
        shutil.rmtree(root)


def materialize_rework_conflict_predecessors(
    home: Path, records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Write each record's raw predecessor bytes under the HOME, digest-checked.

    Returns the records with an absolute ``predecessor_path`` added.  A path
    that is not a plain repo-relative POSIX path (``:`` would name a Windows
    drive or alternate data stream), bytes that do not hash to
    ``predecessor_sha256`` or a copy resolving outside the root refuse by
    name: a silently missing copy would reproduce the unreadable-input block.
    """
    root = rework_conflict_predecessor_root(home)
    clear_rework_conflict_predecessors(home)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    resolved_root = root.resolve()
    located: list[dict[str, Any]] = []
    for record in records:
        path = record.get("path")
        relative = path if isinstance(path, str) else ""
        parts = PurePosixPath(relative).parts
        if (
            not parts
            or "\\" in relative
            or ":" in relative
            or PurePosixPath(relative).is_absolute()
            or any(part in {"", ".", ".."} for part in parts)
        ):
            raise ValueError(f"rework_conflict_predecessor_path_invalid:{str(path)[:200]}")
        content = _record_content(record)
        digest = record.get("predecessor_sha256")
        if content is None or hashlib.sha256(content).hexdigest() != digest:
            raise ValueError(f"rework_conflict_predecessor_digest_mismatch:{relative[:200]}")
        target = root.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not target.parent.resolve().is_relative_to(resolved_root):
            raise ValueError(f"rework_conflict_predecessor_path_escapes:{relative[:200]}")
        target.write_bytes(content)
        located.append({**record, "predecessor_path": str(target)})
    return located


def _verified_predecessor_path(readable: object, digest: object) -> str | None:
    """``readable`` when it is a regular file hashing to ``digest``, else None."""
    if not isinstance(readable, str):
        return None
    candidate = Path(readable)
    try:
        if candidate.is_symlink() or not candidate.is_file():
            return None
        # Only a copy materialized under the predecessor root is ever read or named.
        if REWORK_CONFLICT_PREDECESSOR_DIR not in candidate.resolve().parts[:-1]:
            return None
        actual = hashlib.sha256(candidate.read_bytes()).hexdigest()
    except OSError:
        return None
    return readable if actual == digest else None


def bound_rework_conflict_records(
    records: object, budget_bytes: int, *, keep_inline_paths: bool = False
) -> list[dict[str, Any]]:
    """Normalise conflict records and inline predecessor bytes within a bound.

    Records are sorted by path and filled in that order: a path whose inline
    content would push the running UTF-8 byte total past ``budget_bytes`` (or
    whose bytes are absent or do not hash to ``predecessor_sha256``) is listed
    with ``truncated=true`` and its sealed rework delta digest instead, so the
    output is deterministic for one input and one budget.  A malformed record
    or more than ``REWORK_CONFLICT_MAX_RECORDS`` records refuse by name.

    NF-2026-02913: a truncated entry also names ``predecessor_path``, the
    worker-readable raw copy, when the record carries one that still hashes to
    ``predecessor_sha256`` (an unreadable or stale copy is never named).  An
    inlined entry keeps it only with ``keep_inline_paths`` -- the HOME notice
    sets it so a later, smaller prompt budget can still name the copy.
    """
    if not isinstance(records, list):
        raise ValueError("rework_conflict_records_invalid:not_a_list")
    if len(records) > REWORK_CONFLICT_MAX_RECORDS:
        raise ValueError(
            f"rework_conflict_records_too_many:{len(records)}>{REWORK_CONFLICT_MAX_RECORDS}"
        )
    seen: set[str] = set()
    checked: list[tuple[dict[str, Any], bytes | None, str | None]] = []
    for record in records:
        if not isinstance(record, Mapping):
            raise ValueError("rework_conflict_records_invalid:record")
        path = record.get("path")
        kind = record.get("kind")
        base_digest = record.get("base_sha256")
        digest = record.get("predecessor_sha256")
        readable = record.get("predecessor_path")
        base_ok = base_digest is None or (
            isinstance(base_digest, str) and _SHA256_RE.fullmatch(base_digest) is not None
        )
        readable_ok = readable is None or (
            isinstance(readable, str) and 0 < len(readable) <= _PREDECESSOR_PATH_MAX_CHARS
        )
        if (
            not isinstance(path, str)
            or not path
            or path in seen
            or kind not in REWORK_CONFLICT_KINDS
            or not base_ok
            or not readable_ok
            or not (isinstance(digest, str) and _SHA256_RE.fullmatch(digest))
        ):
            raise ValueError(f"rework_conflict_records_invalid:{str(path)[:200]}")
        seen.add(path)
        content = _record_content(record)
        if content is not None and hashlib.sha256(content).hexdigest() != digest:
            content = None  # fail closed: unverifiable bytes are never inlined
        entry = {
            "path": path,
            "kind": kind,
            "base_sha256": base_digest,
            "predecessor_sha256": digest,
        }
        checked.append((entry, content, _verified_predecessor_path(readable, digest)))
    checked.sort(key=lambda item: item[0]["path"])
    remaining = max(0, int(budget_bytes))
    bounded: list[dict[str, Any]] = []
    for entry, content, readable_path in checked:
        located = {} if readable_path is None else {"predecessor_path": readable_path}
        inline: dict[str, str] | None = None
        if content is not None:
            try:
                inline = {"content_text": content.decode("utf-8")}
            except UnicodeDecodeError:
                inline = {"content_base64": base64.b64encode(content).decode("ascii")}
        # The cost is the value as rendered in compact ASCII-escaped JSON
        # (escapes included, quotes excluded) -- exactly how the prompt block
        # serialises it -- so the bound holds for the bytes the prompt carries.
        cost = (
            len(json.dumps(next(iter(inline.values())), ensure_ascii=True)) - 2
            if inline
            else 0
        )
        if inline is not None and cost <= remaining:
            remaining -= cost
            kept = located if keep_inline_paths else {}
            bounded.append({**entry, **inline, **kept, "truncated": False})
        else:
            bounded.append({
                **entry,
                **located,
                "truncated": True,
                "rework_delta_sha256": entry["predecessor_sha256"],
            })
    return bounded


def materialize_rework_overlay(
    successor_request_id: str,
    successor_task_id: str,
    predecessor_request_id: str,
    predecessor_task_id: str,
    authority_repo: Path,
    file_entries: list[tuple[str, str | None, bytes | None]],
    *,
    request_id_pattern: re.Pattern[str],
    max_files: int,
    max_content_bytes: int,
) -> bytes:
    """Emit a bounded, canonical-digest-bound retained-rework overlay.

    Each file entry is (repo_relative_path, sha256_or_None, content_bytes_or_None).
    sha256=None means delete; content=None with sha256 indicates a hash-only reference.
    Inline bytes are budgeted against ``max_content_bytes`` in path order: a file
    whose bytes would push the running total past the budget is emitted hash-only
    (path + sha256, no content_base64) instead of failing the packet
    (NF-2026-02384).  The caller has already verified that the successor workspace
    holds that file with that hash; a consumer that needs the bytes of an absent
    hash-only entry refuses by name.
    Returns JSON bytes with a deterministic canonical_digest over the sorted files
    payload, exactly as emitted.
    """
    if not request_id_pattern.fullmatch(successor_request_id):
        raise ValueError(f"invalid successor_request_id: {successor_request_id!r}")
    if not request_id_pattern.fullmatch(predecessor_request_id):
        raise ValueError(f"invalid predecessor_request_id: {predecessor_request_id!r}")
    if successor_request_id == predecessor_request_id:
        raise ValueError("successor and predecessor request_ids must be distinct")
    # Rework intentionally reuses the canonical task ID.  The immutable claim
    # attempt is identified by a new request ID, so requiring a distinct task
    # ID made the packet impossible to wire into the real recovery path.
    if not successor_task_id or not predecessor_task_id:
        raise ValueError("successor and predecessor task_ids are required")
    authority_repo = authority_repo.resolve()
    if not authority_repo.is_dir():
        raise FileNotFoundError(f"authority_repo not found: {authority_repo}")
    if len(file_entries) > max_files:
        raise ValueError("rework overlay file count exceeds limit")
    candidates: list[tuple[dict[str, Any], bytes | None]] = []
    seen_paths: set[str] = set()
    for rel_path, file_sha, content in file_entries:
        normalized_path = PurePosixPath(str(rel_path)).as_posix()
        if (
            not rel_path
            or "\\" in str(rel_path)
            or PurePosixPath(str(rel_path)).is_absolute()
            or any(part in {"", ".", ".."} for part in PurePosixPath(str(rel_path)).parts)
        ):
            raise ValueError(f"invalid repo-relative path: {rel_path!r}")
        if normalized_path in seen_paths:
            raise ValueError(f"duplicate rework overlay path: {normalized_path}")
        seen_paths.add(normalized_path)
        entry: dict[str, Any] = {"path": normalized_path}
        if file_sha is None:
            if content is not None:
                raise ValueError(f"deleted overlay path carries content: {normalized_path}")
            entry["deleted"] = True
        else:
            if not re.fullmatch(r"[0-9a-f]{64}", str(file_sha)):
                raise ValueError(f"invalid rework overlay hash: {normalized_path}")
            entry["sha256"] = file_sha
        if content is not None and hashlib.sha256(content).hexdigest() != file_sha:
            raise ValueError(f"rework overlay content hash mismatch: {normalized_path}")
        candidates.append((entry, content))
    # Path order decides which files fit the inline budget, so the emitted
    # packet is independent of the caller's entry order.
    candidates.sort(key=lambda item: item[0]["path"])
    normalized_files: list[dict[str, Any]] = []
    total_content_bytes = 0
    for entry, content in candidates:
        if content is not None and total_content_bytes + len(content) <= max_content_bytes:
            total_content_bytes += len(content)
            entry["content_base64"] = base64.b64encode(content).decode("ascii")
        normalized_files.append(entry)
    normalized_files.sort(key=lambda e: e["path"])
    payload = {
        "successor_request_id": successor_request_id,
        "successor_task_id": successor_task_id,
        "predecessor_request_id": predecessor_request_id,
        "predecessor_task_id": predecessor_task_id,
        "authority_repo": str(authority_repo),
        "files": normalized_files,
    }
    payload_digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    packet = {
        **payload,
        "canonical_digest": payload_digest,
    }
    return json.dumps(packet, indent=2, ensure_ascii=True).encode("utf-8")


def materialize_worker_rework_overlay(
    workspace: Any,
    task_id: str,
    card: Mapping[str, Any],
    materialize: Callable[..., bytes],
    writer: Callable[[Path, dict[str, Any]], None],
    error_type: type[Exception],
    predecessor_owner: Callable[..., str],
) -> tuple[Path | None, dict[str, Any] | None]:
    """Seal verified inherited predecessor bytes into request-private HOME."""
    if not workspace.inherited_rework_paths:
        return None, None
    predecessor = card.get("rework_predecessor")
    if not isinstance(predecessor, Mapping):
        raise error_type("rework_overlay_predecessor_missing")
    predecessor_request_id = str(predecessor.get("request_id") or "").strip()
    # The crash-retry packet binds this same owner (NF-2026-01961).
    owner_task_id = predecessor_owner(card, task_id, authority_repo=workspace.repo)
    predecessor_task_id = str(predecessor.get("task_id") or owner_task_id).strip()
    hashes = predecessor.get("changed_path_hashes")
    if not predecessor_request_id or not predecessor_task_id or not isinstance(hashes, Mapping):
        raise error_type("rework_overlay_predecessor_invalid")

    entries: list[tuple[str, str | None, bytes | None]] = []
    for relative in workspace.inherited_rework_paths:
        if relative not in hashes:
            raise error_type(f"rework_overlay_hash_missing:{relative}")
        expected = hashes.get(relative)
        candidate = workspace.path / relative
        if expected is None:
            if candidate.exists() or candidate.is_symlink():
                raise error_type(f"rework_overlay_deleted_path_present:{relative}")
            entries.append((relative, None, None))
            continue
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise error_type(f"rework_overlay_hash_invalid:{relative}")
        if candidate.is_symlink() or not candidate.is_file():
            raise error_type(f"rework_overlay_file_missing:{relative}")
        content = candidate.read_bytes()
        actual = hashlib.sha256(content).hexdigest()
        # NF-2026-01113: rebase merges bytes; baseline pins "file:<mode>:<sha256>".
        rebased = str((workspace.workspace_baseline or {}).get(relative) or "")
        if actual != expected and not re.fullmatch(rf"file:[0-7]+:{actual}", rebased):
            raise error_type(f"rework_overlay_hash_mismatch:{relative}")
        entries.append((relative, actual, content))

    try:
        packet_bytes = materialize(
            workspace.request_id,
            task_id,
            predecessor_request_id,
            predecessor_task_id,
            workspace.repo,
            entries,
        )
        packet = json.loads(packet_bytes.decode("utf-8"))
    except (ValueError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise error_type(f"rework_overlay_materialization_failed:{exc}") from exc
    path = workspace.home / "task_mcp_worker_runtime" / "rework_overlay.json"
    notice = path.with_name(REWORK_CONFLICT_NOTICE_NAME)
    if notice.is_file() and not notice.is_symlink():
        # NF-2026-02165: top-level, outside ``files`` and ``canonical_digest``.
        try:
            packet["base_drift_conflicts"] = json.loads(notice.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise error_type(f"rework_base_drift_conflict_notice_invalid:{exc}") from exc
    writer(path, packet)
    return path, packet
