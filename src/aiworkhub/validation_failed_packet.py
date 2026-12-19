"""Compact ``aiworkhub.validation_failed_packet.v1`` for a validation_failed card.

Diagnosing a red card otherwise needs task_show/review_packet (10-40 KB). The
packet keeps only what a manager reads: the failing command, its exit code and
role, the failing node ids, a short output tail and a pointer to the full log.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from . import core, task_store

SCHEMA_ID = "aiworkhub.validation_failed_packet.v1"
MAX_PACKET_BYTES = 4096
_TAIL_MAX_BYTES = 2048
_TAIL_MIN_BYTES = 256
_NODEIDS_MAX = 10
_NODEIDS_CAPPED = 3
_COMMAND_MAX_BYTES = 512
_NODEID_MAX_BYTES = 256
_DIRTY_PATHS_MAX = 20
_DIRTY_PATH_MAX_BYTES = 256
DIRTY_AT_SEED_HINT = (
    "These canonical files held uncommitted owner edits when the workspace was seeded"
    " and may cause the failure; check them before changing your own code."
)
_LOG_MANIFEST_PARTS = (
    ".aiworkhub", "runtime", "process_logs", "processes", "attempt-artifacts",
)
_NODEID_RE = re.compile(r"^(?:FAILED|ERROR) (\S+)", re.MULTILINE)


def canonical_json(packet: dict[str, Any]) -> str:
    return json.dumps(packet, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _packet_bytes(packet: dict[str, Any]) -> int:
    return len(canonical_json(packet).encode("utf-8"))


def _last_bytes(text: str, limit: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[-limit:].decode("utf-8", errors="ignore")


def _first_bytes(text: str, limit: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:limit].decode("utf-8", errors="ignore")


def _terminal_substatus(card: dict[str, Any]) -> str:
    direct = card.get("terminal_substatus")
    if direct:
        return str(direct)
    review = card.get("terminal_review")
    if isinstance(review, dict):
        return str(review.get("substatus") or "")
    return ""


def _add_nodeid(nodeids: list[str], raw: Any) -> None:
    """Append one bounded, deduplicated id; non-strings and empty entries are skipped."""
    if not isinstance(raw, str) or len(nodeids) >= _NODEIDS_MAX:
        return
    nodeid = _first_bytes(raw.strip(), _NODEID_MAX_BYTES)
    if nodeid and nodeid not in nodeids:
        nodeids.append(nodeid)


def _digest_nodeids(row: dict[str, Any]) -> list[str]:
    """Ids from ``pytest_failure_digest`` (full-stream parse): ``failures[*].test``, then ``nodeids``."""
    digest = row.get("pytest_failure_digest")
    if not isinstance(digest, dict):
        return []
    found: list[str] = []
    failures = digest.get("failures")
    for item in failures if isinstance(failures, list) else []:
        if isinstance(item, dict):
            _add_nodeid(found, item.get("test"))
    extra = digest.get("nodeids")
    for item in extra if isinstance(extra, list) else []:
        _add_nodeid(found, item)
    return found


def _failed_tests_nodeids(row: dict[str, Any]) -> list[str]:
    """Ids from host-stage ``failed_tests`` lines: ``FAILED|ERROR <id>[ - message]``."""
    entries = row.get("failed_tests")
    found: list[str] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, str):
            continue
        # Not stripped on the right yet: a bare ``FAILED `` must still lose its prefix.
        text = entry.lstrip()
        for prefix in ("FAILED", "ERROR"):
            if text == prefix or text.startswith(prefix + " "):
                text = text[len(prefix):]
                break
        _add_nodeid(found, text.partition(" - ")[0])
    return found


def _row_nodeids(row: dict[str, Any], stdout_tail: str, stderr_tail: str) -> list[str]:
    """Digest ids, then ``failed_tests`` ids, then the tail regex; deduplicated and capped."""
    nodeids: list[str] = []
    for source in (_digest_nodeids(row), _failed_tests_nodeids(row)):
        for nodeid in source:
            _add_nodeid(nodeids, nodeid)
    for match in _NODEID_RE.finditer(stdout_tail + "\n" + stderr_tail):
        _add_nodeid(nodeids, match.group(1))
    return nodeids


def _failing_row(row: dict[str, Any], index: int, roles: list[Any]) -> dict[str, Any]:
    stderr_tail = str(row.get("stderr_tail") or "")
    stdout_tail = str(row.get("stdout_tail") or "")
    nodeids = _row_nodeids(row, stdout_tail, stderr_tail)
    role = row.get("behavioral_role")
    if not role and index < len(roles):
        role = roles[index]
    command = str(row.get("declared_command") or row.get("command") or "")
    duration = row.get("duration_s")
    if duration is None:
        duration = row.get("duration")
    return {
        "command": _first_bytes(command, _COMMAND_MAX_BYTES),
        "role": role or None,
        "exit_code": row.get("returncode"),
        "duration_s": duration,
        "timed_out": bool(row.get("timed_out")),
        "failing_nodeids": nodeids,
        "tail": _last_bytes("\n".join(part for part in (stderr_tail, stdout_tail) if part), _TAIL_MAX_BYTES),
    }


def _log_ref(request_id: str, repo_root: str | Path | None) -> dict[str, Any]:
    relative = "/".join((*_LOG_MANIFEST_PARTS, request_id, "manifest.json"))
    digest = None
    if repo_root is not None and request_id:
        manifest = Path(repo_root).joinpath(*_LOG_MANIFEST_PARTS, request_id, "manifest.json")
        try:
            if manifest.is_file():
                digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        except OSError:
            digest = None
    return {"path": relative, "sha256": digest}


def _bound(packet: dict[str, Any], tails: list[str]) -> dict[str, Any]:
    """Shrink ``packet`` to MAX_PACKET_BYTES: halve tails, cap node ids, drop tails, drop rows."""

    failing = packet["failing"]
    if _packet_bytes(packet) <= MAX_PACKET_BYTES:
        return packet
    packet["truncated"] = True
    limit = _TAIL_MAX_BYTES
    while limit > _TAIL_MIN_BYTES and _packet_bytes(packet) > MAX_PACKET_BYTES:
        limit = max(_TAIL_MIN_BYTES, limit // 2)
        for entry, tail in zip(failing, tails):
            entry["tail"] = _last_bytes(tail, limit)
    if _packet_bytes(packet) > MAX_PACKET_BYTES:
        for entry in failing:
            entry["failing_nodeids"] = entry["failing_nodeids"][:_NODEIDS_CAPPED]
    dirty = packet.get("dirty_at_seed")
    if isinstance(dirty, dict):
        # The count and the hint survive; only listed paths are dropped.
        # Dirty paths go before any failing tail is cleared.
        while dirty["paths"] and _packet_bytes(packet) > MAX_PACKET_BYTES:
            dirty["paths"].pop()
            dirty["truncated"] = True
    if _packet_bytes(packet) > MAX_PACKET_BYTES:
        for entry in failing:
            entry["tail"] = ""
    omitted = 0
    while len(failing) > 1 and _packet_bytes(packet) > MAX_PACKET_BYTES:
        failing.pop()
        omitted += 1
        packet["failing_omitted"] = omitted
    return packet


def _dirty_at_seed(evidence: dict[str, Any]) -> dict[str, Any] | None:
    """Bounded ``workspace.dirty_at_seed`` summary, or ``None`` when empty or absent."""
    workspace = evidence.get("workspace")
    raw = workspace.get("dirty_at_seed") if isinstance(workspace, dict) else None
    if not isinstance(raw, list):
        return None
    paths = sorted({item for item in raw if isinstance(item, str) and item})
    if not paths:
        return None
    listed: list[str] = []
    shortened = False
    for path in paths[:_DIRTY_PATHS_MAX]:
        bounded = _first_bytes(path, _DIRTY_PATH_MAX_BYTES)
        shortened = shortened or bounded != path
        # Two long paths sharing a prefix shorten to one entry, listed once.
        if bounded not in listed:
            listed.append(bounded)
    return {
        "paths": listed,
        "count": len(paths),
        "truncated": len(paths) > _DIRTY_PATHS_MAX or shortened,
    }


def _latest_event_payload(repo_root: str | Path, task_id: str, event: str) -> dict[str, Any] | None:
    """The card's newest ``event`` payload, read-only; ``None`` when absent or unreadable."""
    from . import sqlite_readonly

    if not task_id:
        return None
    try:
        db_path = task_store.canonical_db_path(Path(repo_root))
        if not Path(db_path).is_file():
            return None
        conn = sqlite_readonly.connect_readonly(db_path)
        try:
            row = conn.execute(
                "SELECT payload_json FROM task_events WHERE task_id = ? AND event = ?"
                " ORDER BY event_id DESC LIMIT 1",
                (str(task_id), event),
            ).fetchone()
        finally:
            conn.close()
        payload = json.loads(row[0]) if row else None
    except Exception:  # noqa: BLE001 -- an unreadable event is absent, never a state
        return None
    return payload if isinstance(payload, dict) else None


def auto_rework_receipt(repo_root: str | Path, task_id: str, request_id: str) -> dict[str, Any] | None:
    """The latest validation_auto_rework receipt for ``request_id``, read-only.

    ``None`` when the store is absent or unreadable, or the latest receipt
    belongs to another request: the packet then simply carries no state.
    """
    from . import validation_auto_rework

    if not request_id:
        return None
    payload = _latest_event_payload(repo_root, task_id, validation_auto_rework.EVENT)
    if payload is None or str(payload.get("request_id") or "") != request_id:
        return None
    return payload


def last_decline_reason(repo_root: str | Path, task_id: str) -> str | None:
    """Why the card was last not relaunched (any request), or ``None``."""
    from . import validation_auto_rework

    payload = _latest_event_payload(repo_root, task_id, validation_auto_rework.DECLINE_EVENT)
    return str((payload or {}).get("reason") or "") or None


def accepted_card(card: dict[str, Any]) -> bool:
    """True when ``card`` is finished (or archived) WITH ``accept_evidence`` (NF-2026-02800).

    A validation_failed card accepted through a manager correction keeps its
    red ``terminal_review``; it renders as the accepted card, never its packet.
    A finished card without ``accept_evidence`` is not accepted and stays red.
    """
    return task_store.canonical_status(card) in {"finished", "archived"} and isinstance(
        card.get("accept_evidence"), dict
    )


def build_packet(card: dict[str, Any], repo_root: str | Path | None = None) -> dict[str, Any] | None:
    if not isinstance(card, dict) or _terminal_substatus(card) != "validation_failed":
        return None
    if accepted_card(card):
        return None
    review = card.get("terminal_review")
    review = review if isinstance(review, dict) else {}
    evidence = review.get("evidence")
    request_id = str(review.get("request_id") or "")
    receipt = (
        auto_rework_receipt(repo_root, str(card.get("task_id") or ""), request_id)
        if repo_root is not None
        else None
    )
    decline_reason = (
        last_decline_reason(repo_root, str(card.get("task_id") or ""))
        if repo_root is not None
        else None
    )
    return packet_from_evidence(
        task_id=card.get("task_id"),
        request_id=request_id,
        evidence=evidence if isinstance(evidence, dict) else {},
        roles=card.get("validation_roles"),
        repo_root=repo_root,
        auto_rework_receipt=receipt,
        decline_reason=decline_reason,
    )


def packet_from_evidence(
    *,
    task_id: Any,
    request_id: str,
    evidence: dict[str, Any],
    roles: Any,
    repo_root: str | Path | None = None,
    auto_rework_receipt: dict[str, Any] | None = None,
    decline_reason: str | None = None,
) -> dict[str, Any]:
    """The packet from terminal evidence alone (also used before the card is written)."""
    validation = evidence.get("validation")
    rows = [row for row in validation if isinstance(row, dict)] if isinstance(validation, list) else []
    roles = roles if isinstance(roles, list) else []
    failing: list[dict[str, Any]] = []
    tails: list[str] = []
    for index, row in enumerate(rows):
        if row.get("timed_out") or row.get("returncode") not in (0, None):
            entry = _failing_row(row, index, roles)
            failing.append(entry)
            tails.append(entry["tail"])
    hashes = evidence.get("changed_path_hashes")
    packet: dict[str, Any] = {
        "schema_id": SCHEMA_ID,
        "task_id": task_id,
        "request_id": request_id or None,
        "candidate_sha256": core._evidence_identity(hashes)[1] if hashes is not None else None,
        "failing": failing,
        "passing_count": len(rows) - len(failing),
        "log_ref": _log_ref(request_id, repo_root),
    }
    # NF-2026-01922: a validation_failed that reaches the manager says how many
    # mechanical auto-returns this card already had.
    auto_rework = evidence.get("validation_auto_rework")
    if isinstance(auto_rework, dict):
        # An unreadable history is unknown (None), never reported as zero.
        prior = auto_rework.get("prior_auto_returns")
        packet["prior_auto_returns"] = prior if isinstance(prior, int) and not isinstance(prior, bool) else None
        packet["auto_rework_decision"] = str(auto_rework.get("cause") or "")[:64] or None
    # NF-2026-01923: why a planned auto-return did not rework the card (for
    # instance ``environment_blocked``: the command fails on the base commit
    # too) and the NeedFix it was filed under.
    if isinstance(auto_rework_receipt, dict) and auto_rework_receipt.get("state"):
        packet["auto_rework_state"] = str(auto_rework_receipt.get("state"))[:64]
        needfix_id = auto_rework_receipt.get("needfix_id")
        packet["needfix_id"] = str(needfix_id)[:64] if needfix_id else None
    # NF-2026-02835: why the card was last not relaunched.
    if decline_reason:
        packet["auto_rework_decline_reason"] = str(decline_reason)[:64]
    # NF-2026-01042: canonical files that held the owner's uncommitted edits
    # when the workspace was seeded may be what fails; say so.
    dirty = _dirty_at_seed(evidence)
    if dirty is not None:
        packet["dirty_at_seed"] = dirty
        packet["dirty_at_seed_hint"] = DIRTY_AT_SEED_HINT
    return _bound(packet, tails)
