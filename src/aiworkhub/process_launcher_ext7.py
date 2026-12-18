"""NF-2026-02812: a rework after the manager amended the card's declared validation.

A correct delta can fail only because the manager-authored declared validation
was incomplete. Once the manager amends it, re-running the very same sealed
bytes under the amended validation IS the recovery: it is neither ignored
reject feedback (``rework_no_delta``) nor a replay without gate evidence.
This module is the single owner of both facts:

* ``validation_amended_since_predecessor`` -- the declared validation now in
  force differs from the validation recorded in the predecessor's OWN request
  packet, located through the same ``rework_predecessor`` record that pins the
  sealed bytes, so the two sides can never describe two predecessors;
* ``amended_replay_gate`` -- the ``worker_mcp_gate`` recorded on a terminal
  process event of the request the manager rejected, offered for a
  validation-only replay only when that rejection pinned exactly the sealed
  predecessor bytes AND the validation was amended since. The launcher still
  authenticates the gate it receives exactly as before.

Unknown, absent, unreadable, oversized or mismatched evidence admits nothing.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Container, Iterable, Mapping

# A request packet is coordinator-written JSON; a larger file is refused
# unread instead of being parsed without bound.
MAX_REQUEST_PACKET_BYTES = 8 * 1024 * 1024
MAX_REQUEST_ID_CHARS = 128
_REQUEST_ID_FORBIDDEN = ("/", "\\", ":", "\0", "..")


def safe_request_id(value: Any) -> str:
    """``value`` stripped when it can name a packet file, else ``""``."""
    if not isinstance(value, str):
        return ""
    request_id = value.strip()
    if (
        not request_id
        or len(request_id) > MAX_REQUEST_ID_CHARS
        or request_id == "."
        or any(token in request_id for token in _REQUEST_ID_FORBIDDEN)
    ):
        return ""
    return request_id


def default_process_dir(repo: Path | str) -> Path:
    """The process directory ``core`` resolves: the env override, else the repo default."""
    from . import process_launcher

    return Path(
        os.environ.get(
            process_launcher.PROCESS_DIR_ENV,
            str(Path(repo) / process_launcher.PROCESS_DIR_DEFAULT_REL),
        )
    )


def launch_process_dir(metadata: Mapping[str, Any], repo: Path | str) -> Path:
    """The directory holding this launch's own packet, else the default one."""
    raw = metadata.get("metadata_path")
    request_id = safe_request_id(metadata.get("request_id"))
    if isinstance(raw, str) and raw and request_id:
        path = Path(raw)
        if path.name == f"{request_id}.request.json":
            return path.parent
    return default_process_dir(repo)


def request_packet(
    process_dir: Path | str, request_id: Any, task_id: Any
) -> dict[str, Any] | None:
    """The bounded request packet of ``request_id`` for ``task_id``, or ``None``."""
    rid = safe_request_id(request_id)
    if not rid or not isinstance(task_id, str) or not task_id:
        return None
    try:
        with (Path(process_dir) / f"{rid}.request.json").open("rb") as handle:
            payload = handle.read(MAX_REQUEST_PACKET_BYTES + 1)
    except (OSError, ValueError):
        return None
    if len(payload) > MAX_REQUEST_PACKET_BYTES:
        return None
    try:
        packet = json.loads(payload.decode("utf-8"))
    except ValueError:  # UnicodeDecodeError is a ValueError
        return None
    if (
        not isinstance(packet, dict)
        or packet.get("request_id") != rid
        or packet.get("task_id") != task_id
    ):
        return None
    return packet


def declared_validation(authority: Mapping[str, Any]) -> list[str] | None:
    """The declared validation commands, or ``None`` when absent or malformed."""
    from .process_launcher_validation import declared_validation_commands
    from .worker_workspace import WorkspaceError

    if not isinstance(authority.get("validation"), list):
        return None
    try:
        return declared_validation_commands(authority)
    except WorkspaceError:
        return None


def validation_amended_since_predecessor(
    authority: Mapping[str, Any], *, task_id: Any, process_dir: Path | str
) -> bool:
    """Whether ``authority``'s declared validation differs from its predecessor's.

    ``authority`` is the launch metadata or the card; the predecessor side is
    read from the packet of ``authority["rework_predecessor"]["request_id"]``
    -- the record that pins the sealed bytes. Either side absent, unreadable or
    malformed is not an amendment.
    """
    predecessor = authority.get("rework_predecessor")
    if not isinstance(predecessor, dict):
        return False
    current = declared_validation(authority)
    if current is None:
        return False
    packet = request_packet(process_dir, predecessor.get("request_id"), task_id)
    if packet is None:
        return False
    recorded = declared_validation(packet)
    return recorded is not None and recorded != current


def amended_replay_gate(
    card: Mapping[str, Any],
    *,
    task_id: str,
    predecessor_request_id: str,
    process_dir: Path | str,
    request_events: Callable[[str], Iterable[Mapping[str, Any]]],
    terminal_states: Container[str],
) -> dict[str, Any] | None:
    """The rejected request's terminal ``worker_mcp_gate`` for an amended replay.

    ``None`` unless the card's ``rework_predecessor`` names
    ``predecessor_request_id``, its ``aiworkhub.rejection_disposition.v1``
    pins non-empty ``changed_path_hashes`` equal to the sealed predecessor
    hashes, the declared validation was amended since that predecessor, and a
    terminal event of the disposition's request for this task carries a gate.
    """
    from .process_launcher_evidence import REJECTION_DISPOSITION_SCHEMA_ID, _digest_map

    predecessor = card.get("rework_predecessor")
    rid = safe_request_id(predecessor_request_id)
    if (
        not isinstance(predecessor, dict)
        or not rid
        or safe_request_id(predecessor.get("request_id")) != rid
    ):
        return None
    disposition = card.get("rejection_disposition")
    if (
        not isinstance(disposition, dict)
        or disposition.get("schema_id") != REJECTION_DISPOSITION_SCHEMA_ID
    ):
        return None
    rejected = safe_request_id(disposition.get("request_id"))
    sealed = _digest_map(predecessor.get("changed_path_hashes"))
    if (
        not rejected
        or sealed is None
        or _digest_map(disposition.get("changed_path_hashes")) != sealed
    ):
        return None
    if not validation_amended_since_predecessor(
        card, task_id=task_id, process_dir=process_dir
    ):
        return None
    for event in reversed(list(request_events(rejected))):
        if (
            isinstance(event, Mapping)
            and event.get("request_id") == rejected
            and event.get("task_id") == task_id
            and event.get("state") in terminal_states
            and isinstance(event.get("worker_mcp_gate"), dict)
        ):
            return dict(event["worker_mcp_gate"])
    return None
