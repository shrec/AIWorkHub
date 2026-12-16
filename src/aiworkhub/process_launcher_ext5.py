"""Review-workspace quarantine: owner lookup and removal ledger (NF-2026-02726).

``process_launcher.quarantine_review_workspace`` moves an integrity-failed
review workspace into ``review_workspace_quarantine/<request_id>[.<n>]`` and
never unlinks it.  Nothing reclaimed that root, so on a hosted Linux host it
grew to 21 full workspaces (24 GB) and filled the disk.  The storage janitor
(``storage_retention._janitor_review_quarantine``) now expires an entry once
its card is closed and the entry is aged; this module owns the pieces that are
the quarantine's own vocabulary:

* where the root is for a repository (derived from the launcher's own
  ``review_workspace_quarantine_root``, never a restated directory name);
* which request an entry belongs to and which card owns that request -- first
  from the launcher's ``action == "quarantine"`` retention-audit row that names
  the entry as ``moved_to``, then from the request envelope; anything else is
  unknown, and an unknown owner keeps its entry;
* the append-only removal ledger beside the root, written before an entry is
  deleted so the integrity-failure evidence identity outlives the bytes.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

QUARANTINE_LEDGER_NAME = "review_workspace_quarantine_ledger.jsonl"
QUARANTINE_LEDGER_SCHEMA_ID = "aiworkhub.review_workspace_quarantine_ledger.v1"
REQUEST_ENVELOPE_SCHEMA_ID = "aiworkhub.task_mcp.isolated_request.v1"
# <request_id> or the collision form <request_id>.<n> quarantine_review_workspace makes.
_ENTRY_RE = re.compile(r"^([0-9a-f]{32})(?:\.[1-9][0-9]{0,8})?$")
# The retention audit is streamed line by line; past this many bytes the scan
# stops and the remaining entries stay unattributed (kept), never guessed.
AUDIT_SCAN_MAX_BYTES = 64 * 1024 * 1024
REQUEST_ENVELOPE_MAX_BYTES = 4 * 1024 * 1024


def _process_log_path(repo_root: Path) -> Path:
    # Repo-relative default only: the launcher's PROCESS_LOG_ENV override is
    # process-global, so honouring it here could aim one repository's sweep at
    # another repository's quarantine.
    from . import process_launcher  # local import: cycle-safe

    return Path(repo_root) / process_launcher.PROCESS_LOG_DEFAULT_REL


def repo_quarantine_root(repo_root: Path) -> Path:
    """The review-workspace quarantine root of ``repo_root``."""
    from . import process_launcher  # local import: cycle-safe

    return process_launcher.review_workspace_quarantine_root(_process_log_path(repo_root))


def quarantine_ledger_path(quarantine_root: Path) -> Path:
    """Append-only removal ledger, a sibling of the quarantine root."""
    return Path(quarantine_root).with_name(QUARANTINE_LEDGER_NAME)


def entry_request_id(name: str) -> str | None:
    """The request id a quarantine entry name carries, else ``None``."""
    match = _ENTRY_RE.fullmatch(str(name))
    return match.group(1) if match else None


def _owners_from_audit(
    repo_root: Path, wanted: Mapping[str, str]
) -> tuple[dict[str, str], bool]:
    """Entry name -> task id from the launcher's quarantine audit rows."""
    from . import process_launcher  # local import: cycle-safe

    owners: dict[str, str] = {}
    path = process_launcher.review_workspace_retention_audit_path(
        _process_log_path(repo_root)
    )
    if path.is_symlink() or not path.is_file():
        return owners, False
    consumed = 0
    truncated = False
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                consumed += len(line)
                if consumed > AUDIT_SCAN_MAX_BYTES:
                    truncated = True
                    break
                if '"quarantine"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict) or row.get("action") != "quarantine":
                    continue
                moved_name = Path(str(row.get("moved_to") or "")).name
                request_id = wanted.get(moved_name)
                task_id = str(row.get("task_id") or "").strip()
                if request_id and task_id and str(row.get("request_id") or "") == request_id:
                    owners[moved_name] = task_id
    except OSError:
        return owners, True
    return owners, truncated


def _owner_from_envelope(repo_root: Path, request_id: str) -> str:
    from . import process_launcher  # local import: cycle-safe

    path = (
        Path(repo_root)
        / process_launcher.PROCESS_DIR_DEFAULT_REL
        / f"{request_id}.request.json"
    )
    try:
        if path.is_symlink() or not path.is_file():
            return ""
        if path.stat().st_size > REQUEST_ENVELOPE_MAX_BYTES:
            return ""
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    if payload.get("schema_id") != REQUEST_ENVELOPE_SCHEMA_ID:
        return ""
    if str(payload.get("request_id") or "") != request_id:
        return ""
    return str(payload.get("task_id") or "").strip()


def quarantined_owner_task_ids(
    repo_root: Path, entry_names: Iterable[str]
) -> tuple[dict[str, str], bool]:
    """Map each quarantine entry name to the card owning its request.

    Returns ``(owners, audit_truncated)``.  An entry absent from ``owners`` has
    no provable owner and must be kept.
    """
    wanted: dict[str, str] = {}
    for name in entry_names:
        request_id = entry_request_id(name)
        if request_id is not None:
            wanted[name] = request_id
    owners, truncated = _owners_from_audit(Path(repo_root), wanted)
    for name, request_id in wanted.items():
        if name not in owners:
            task_id = _owner_from_envelope(Path(repo_root), request_id)
            if task_id:
                owners[name] = task_id
    return owners, truncated


def append_ledger_record(quarantine_root: Path, record: Mapping[str, Any]) -> dict[str, Any]:
    """Durably append one removal-ledger line; raises ``OSError`` on failure."""
    line = {"schema_id": QUARANTINE_LEDGER_SCHEMA_ID, **dict(record)}
    path = quarantine_ledger_path(quarantine_root)
    if path.is_symlink():
        raise OSError(f"refusing symlinked quarantine ledger: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(line, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return line
