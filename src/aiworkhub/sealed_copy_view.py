"""Read-only sealed-copy view for a request whose worktree is gone.

When a cancelled or superseded card's worktree is no longer registered, its
candidate files may still lie sealed in ``<runtime>/rework_deltas/<sha256>.json``,
kept at least ``JANITOR_MIN_AGE_SECONDS`` by the janitor. :func:`find_sealed_copy`
describes the highest-epoch sealed delta of exactly one request. It writes nothing,
restores nothing and never changes a file's bytes or times.

Every case that proves nothing returns ``None``, so the caller keeps today's answer:
no ``rework_deltas`` directory, an unreadable or over-bound directory, no header naming
this request, or a best candidate whose bytes no longer hash to its file name.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# The row cap keeps the refusal bounded; files_total still reports the full count.
SEALED_COPY_MAX_ROWS = 200
SEALED_COPY_HOW_TO_READ = (
    "files[].content_base64 holds the bytes; a row with blob_sha256 lies in "
    "rework_deltas/blobs/<blob_sha256>"
)


def find_sealed_copy(repo: Path, request_id: str) -> dict[str, Any] | None:
    """Describe the highest-epoch sealed rework delta of ``request_id``, or ``None``."""
    from . import storage_retention
    from .worker_workspace import WorkspaceError, configured_runtime_root

    try:
        directory = configured_runtime_root(repo) / "rework_deltas"
        best = _best_header_match(directory, request_id, storage_retention)
        if best is None:
            return None
        path, digest, fields = best
        document = _verified_document(path, digest, request_id, fields)
        if document is None:
            return None
        rows = _file_rows(document["files"])
        if rows is None:
            return None
        mtime = storage_retention._janitor_mtime(path)
    except (OSError, WorkspaceError):
        return None
    return {
        "path": str(path),
        "sha256": digest,
        "task_id": fields["task_id"],
        "claim_epoch": fields["claim_epoch"],
        "sealed_at": _iso(mtime),
        "kept_at_least_until": _iso(mtime + storage_retention.JANITOR_MIN_AGE_SECONDS),
        "files": rows,
        "files_total": len(document["files"]),
        "how_to_read": SEALED_COPY_HOW_TO_READ,
    }


def _best_header_match(
    directory: Path, request_id: str, storage_retention: Any
) -> tuple[Path, str, dict[str, Any]] | None:
    """Highest ``(claim_epoch, name)`` header naming ``request_id``.

    Sequential by design: one bounded directory listing plus one header read per
    ``*.json``, so parallel reads would add contention without shortening the scan.
    """
    try:
        iterator = os.scandir(directory)
    except OSError:  # missing (nothing sealed) or unreadable: both prove nothing
        return None
    best_key: tuple[int, str] | None = None
    best: tuple[Path, str, dict[str, Any]] | None = None
    with iterator:
        seen = 0
        for entry in iterator:
            seen += 1
            if seen > storage_retention._BASE_PIN_SCAN_MAX_ENTRIES:
                return None  # a truncated scan proves nothing
            if not entry.name.endswith(".json"):
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                fields = _header_fields(Path(entry.path), storage_retention)
            except (OSError, ValueError):
                continue
            epoch = fields.get("claim_epoch")
            if fields.get("request_id") != request_id or type(epoch) is not int:
                continue
            key = (epoch, entry.name)
            if best_key is None or key > best_key:
                best_key = key
                best = (Path(entry.path), entry.name[: -len(".json")], fields)
    return best


def _header_fields(path: Path, storage_retention: Any) -> dict[str, Any]:
    """Identity keys from the artifact header bytes only; the file body is not read."""
    with open(path, "rb") as handle:
        head = handle.read(storage_retention._REWORK_DELTA_HEADER_BYTES)
    fields: dict[str, Any] = {}
    for match in storage_retention._REWORK_DELTA_HEADER_FIELD.finditer(head):
        fields.setdefault(match.group(1).decode("ascii"), json.loads(match.group(2)))
    return fields


def _verified_document(
    path: Path, digest: str, request_id: str, fields: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The whole artifact, only when its bytes hash to its name and agree with the header."""
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        return None
    try:
        document = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(document, dict) or not isinstance(document.get("files"), list):
        return None
    if (
        document.get("request_id") != request_id
        or document.get("task_id") != fields.get("task_id")
        or document.get("claim_epoch") != fields.get("claim_epoch")
    ):
        return None
    return document


def _file_rows(files: list[Any]) -> list[dict[str, Any]] | None:
    """Bounded per-file rows; ``None`` when any entry is malformed."""
    rows: list[dict[str, Any]] = []
    for item in files[:SEALED_COPY_MAX_ROWS]:
        if not isinstance(item, Mapping) or not isinstance(item.get("path"), str):
            return None
        row: dict[str, Any] = {"path": item["path"], "deleted": item.get("deleted") is True}
        if row["deleted"]:
            row.update({"sha256": None, "size": None})
        else:
            row["sha256"] = item.get("sha256")
            size = item.get("size")
            if not isinstance(size, int):
                try:
                    size = len(base64.b64decode(str(item.get("content_base64", "")), validate=True))
                except ValueError:
                    return None
            row["size"] = size
        if "blob_sha256" in item:
            row["blob_sha256"] = item["blob_sha256"]
        rows.append(row)
    return rows


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()
