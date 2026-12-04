"""Live worker steering: a manager correction reaches a running worker (RM-2026-00047).

One durable, append-only store per launched request:

    <authority_repo>/.aiworkhub/runtime/worker_steering/<request_id>.jsonl

Each row is one manager correction: ``seq`` (1, 2, 3, ... strictly increasing),
``issued_at``, the manager ``provider`` and ``session_id``, ``message`` and
``message_sha256``. Appends are serialised by an exclusive cross-process lock,
so a seq can never repeat or skip. A reader returns the rows in order and
REFUSES a history whose seq order is broken (``steering_seq_order_broken``):
an unorderable history fails conformance and is never silently re-sorted.

A correction carries TEXT ONLY. Nothing here reads or writes the task card,
allowed_writes, forbidden, required_outputs, sandbox, repository, approval
class, risk tier or the launch contract, and nothing restarts the attempt: the
request id, worktree and audit ledger stay exactly what they were.

The worker MCP server (``worker_ai_tools_mcp.register_tools``) delivers every
row whose seq is above the last acknowledged one on EVERY tool reply and writes
``delivered``/``acked`` receipts beside the store
(``<request_id>.receipts.jsonl``); the review packet folds both into its
``steering`` section. Cancel and finalization never delete either file.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import platform_io

CORRECTION_SCHEMA_ID = "aiworkhub.worker_steering.correction.v1"
RECEIPT_SCHEMA_ID = "aiworkhub.worker_steering.receipt.v1"
STEER_RESULT_SCHEMA_ID = "aiworkhub.worker_steering.steer_result.v1"
ACK_RESULT_SCHEMA_ID = "aiworkhub.worker_steering.ack_result.v1"
REVIEW_SECTION_SCHEMA_ID = "aiworkhub.worker_steering.review_section.v1"

STEERING_RELATIVE_DIR = Path(".aiworkhub") / "runtime" / "worker_steering"
MAX_MESSAGE_CHARS = 2000
MAX_ACK_NOTE_CHARS = 500
# A history longer than this is refused rather than read without bound; a
# manager that needs more corrections than this should cancel and relaunch.
MAX_CORRECTIONS = 256
MAX_STORE_BYTES = 4 * 1024 * 1024

# The worker request-id grammar, identical to worker_ai_tools_mcp._REQUEST_ID_RE
# (tests/test_worker_steering_rm47.py asserts the identity). Restated rather
# than imported because worker_ai_tools_mcp imports this module; it doubles as
# the store-name guard, so no caller value can traverse out of the store dir.
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

# Only a request whose process is running right now can be steered.
LIVE_REQUEST_STATES = frozenset({"running"})

# Typed refusals of aiworkhub_manager_worker_steer.
REFUSAL_REQUEST_NOT_LIVE = "request_not_live"
REFUSAL_MESSAGE_EMPTY = "message_empty"
REFUSAL_MESSAGE_TOO_LONG = "message_too_long"
REFUSAL_MANAGER_UNVERIFIED = "manager_unverified"
REFUSAL_REQUEST_UNKNOWN = "request_unknown"
STEER_REFUSALS = (
    REFUSAL_REQUEST_NOT_LIVE,
    REFUSAL_MESSAGE_EMPTY,
    REFUSAL_MESSAGE_TOO_LONG,
    REFUSAL_MANAGER_UNVERIFIED,
    REFUSAL_REQUEST_UNKNOWN,
)

# Conformance errors of a stored history.
CONFORMANCE_SEQ_ORDER_BROKEN = "steering_seq_order_broken"
CONFORMANCE_ROW_MALFORMED = "steering_row_malformed"
CONFORMANCE_DIGEST_MISMATCH = "steering_row_digest_mismatch"
CONFORMANCE_HISTORY_TOO_LARGE = "steering_history_too_large"
CONFORMANCE_RECEIPT_MALFORMED = "steering_receipt_malformed"

DELIVERY_UNAVAILABLE = "delivery_unavailable"
STEERING_UNACKNOWLEDGED = "steering_unacknowledged"

WORKER_INSTRUCTION = (
    "A verified manager corrected this running attempt. Obey every correction "
    "in manager_corrections from now on, within the unchanged card and "
    "allowed_writes, then call aiworkhub_worker_steering_ack with the highest "
    "seq you have applied."
)


class SteeringError(ValueError):
    """A typed refusal; ``code`` is the stable machine-readable cause."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


class SteeringConformanceError(SteeringError):
    """A stored history that cannot be read in seq order."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_request_id(request_id: Any) -> str:
    value = str(request_id or "").strip()
    if not _REQUEST_ID_RE.fullmatch(value):
        raise SteeringError(REFUSAL_REQUEST_UNKNOWN, "request_id is not a worker request id")
    return value


def validate_message(message: Any) -> str:
    text = message if isinstance(message, str) else ""
    if not text.strip():
        raise SteeringError(REFUSAL_MESSAGE_EMPTY, "message is blank")
    if len(text) > MAX_MESSAGE_CHARS:
        raise SteeringError(
            REFUSAL_MESSAGE_TOO_LONG,
            f"message has {len(text)} characters; the limit is {MAX_MESSAGE_CHARS}",
        )
    return text


def steering_dir(authority_repo: Path) -> Path:
    return Path(authority_repo) / STEERING_RELATIVE_DIR


def store_path(authority_repo: Path, request_id: str) -> Path:
    return steering_dir(authority_repo) / f"{validate_request_id(request_id)}.jsonl"


def receipts_path(authority_repo: Path, request_id: str) -> Path:
    return steering_dir(authority_repo) / f"{validate_request_id(request_id)}.receipts.jsonl"


def _lock_path(authority_repo: Path, request_id: str) -> Path:
    return steering_dir(authority_repo) / f"{validate_request_id(request_id)}.lock"


# In-process serialisation on top of the cross-process file lock: two threads
# of one server must not interleave either.
_PROCESS_LOCK = threading.Lock()


class _ExclusiveStoreLock:
    """Exclusive advisory lock for one request's store; released on exit."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    def __enter__(self) -> _ExclusiveStoreLock:
        _PROCESS_LOCK.acquire()
        try:
            self._fd = platform_io.open_lock_file(self._path)
            platform_io.lock_fd(self._fd, blocking=True)
        except BaseException:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
            _PROCESS_LOCK.release()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        try:
            if self._fd is not None:
                os.close(self._fd)  # closing the descriptor releases the lock
        finally:
            self._fd = None
            _PROCESS_LOCK.release()


def _append_line(path: Path, row: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(row), ensure_ascii=False, sort_keys=True) + "\n"
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    fd = os.open(str(path), flags, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_jsonl(path: Path) -> list[Any]:
    """Every non-blank line decoded; ``[]`` for an absent file.

    A malformed line raises ``ValueError`` -- the callers turn it into their own
    typed conformance error, never a skip.
    """

    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return []
    if size > MAX_STORE_BYTES:
        raise SteeringConformanceError(
            CONFORMANCE_HISTORY_TOO_LARGE, f"{path.name} exceeds {MAX_STORE_BYTES} bytes"
        )
    rows: list[Any] = []
    with path.open("rb") as handle:
        for raw in handle:
            text = raw.decode("utf-8").strip()
            if text:
                rows.append(json.loads(text))
    return rows


def parse_corrections(rows: list[Any]) -> list[dict[str, Any]]:
    """Validate decoded rows as one ordered history; refuse, never re-sort."""

    if len(rows) > MAX_CORRECTIONS:
        raise SteeringConformanceError(
            CONFORMANCE_HISTORY_TOO_LARGE, f"{len(rows)} corrections exceed {MAX_CORRECTIONS}"
        )
    history: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if (
            not isinstance(row, dict)
            or row.get("schema_id") != CORRECTION_SCHEMA_ID
            or not isinstance(row.get("seq"), int)
            or isinstance(row.get("seq"), bool)
            or not isinstance(row.get("message"), str)
        ):
            raise SteeringConformanceError(CONFORMANCE_ROW_MALFORMED, f"row {index + 1}")
        if row["seq"] != index + 1:
            raise SteeringConformanceError(
                CONFORMANCE_SEQ_ORDER_BROKEN,
                f"row {index + 1} carries seq {row['seq']}; expected {index + 1}",
            )
        if row.get("message_sha256") != _sha256(row["message"]):
            raise SteeringConformanceError(CONFORMANCE_DIGEST_MISMATCH, f"seq {row['seq']}")
        history.append(dict(row))
    return history


def read_corrections(authority_repo: Path, request_id: str) -> list[dict[str, Any]]:
    """The ordered correction history of one request (``[]`` when none)."""

    path = store_path(authority_repo, request_id)
    try:
        rows = _read_jsonl(path)
    except (ValueError, UnicodeDecodeError) as exc:
        if isinstance(exc, SteeringConformanceError):
            raise
        raise SteeringConformanceError(CONFORMANCE_ROW_MALFORMED, type(exc).__name__) from exc
    return parse_corrections(rows)


def append_correction(
    authority_repo: Path,
    request_id: str,
    message: str,
    *,
    provider: str,
    session_id: str,
) -> dict[str, Any]:
    """Append one correction under the store lock and return the written row."""

    text = validate_message(message)
    request = validate_request_id(request_id)
    path = store_path(authority_repo, request)
    with _ExclusiveStoreLock(_lock_path(authority_repo, request)):
        history = read_corrections(authority_repo, request)
        if len(history) >= MAX_CORRECTIONS:
            raise SteeringConformanceError(
                CONFORMANCE_HISTORY_TOO_LARGE, f"{MAX_CORRECTIONS} corrections already recorded"
            )
        row = {
            "schema_id": CORRECTION_SCHEMA_ID,
            "request_id": request,
            "seq": len(history) + 1,
            "issued_at": _now(),
            "manager": {"provider": str(provider)[:64], "session_id": str(session_id)[:128]},
            "message": text,
            "message_sha256": _sha256(text),
        }
        _append_line(path, row)
    return row


def _refusal(code: str, detail: str = "", **extra: Any) -> dict[str, Any]:
    return {
        "ok": False,
        "schema_id": STEER_RESULT_SCHEMA_ID,
        "error": code,
        "reason": detail,
        **extra,
    }


def steer(
    authority_repo: Path,
    request_id: Any,
    message: Any,
    *,
    manager: Mapping[str, Any] | None,
    status_fn: Callable[[str], Mapping[str, Any]],
) -> dict[str, Any]:
    """Record one correction for a live request, or return a typed refusal.

    ``manager`` is the verified manager route (``provider``/``session_id``) or
    ``None``; ``status_fn`` is the process manager's status read and is called
    only after the cheap checks pass. Nothing about the card or launch contract
    is an input here, so nothing about them can change.
    """

    provider = str((manager or {}).get("provider") or "").strip()
    session_id = str((manager or {}).get("session_id") or "").strip()
    if not manager or not provider or not session_id:
        return _refusal(REFUSAL_MANAGER_UNVERIFIED, "a verified manager route is required")
    try:
        request = validate_request_id(request_id)
        text = validate_message(message)
    except SteeringError as exc:
        return _refusal(exc.code, exc.detail)
    try:
        status = status_fn(request)
    except Exception as exc:  # noqa: BLE001 -- an unreadable status is never "live"
        return _refusal(REFUSAL_REQUEST_UNKNOWN, f"status_unreadable:{type(exc).__name__}")
    status = status if isinstance(status, Mapping) else {}
    state = str(status.get("state") or "")
    if not status.get("ok") or state in {"", "not_found"}:
        return _refusal(REFUSAL_REQUEST_UNKNOWN, f"no launched request {request}")
    if state not in LIVE_REQUEST_STATES or status.get("process_alive") is not True:
        return _refusal(
            REFUSAL_REQUEST_NOT_LIVE,
            f"request state is {state}; process_alive={status.get('process_alive')!r}",
            state=state,
        )
    try:
        row = append_correction(
            authority_repo, request, text, provider=provider, session_id=session_id
        )
    except SteeringError as exc:
        return _refusal(exc.code, exc.detail)
    return {
        "ok": True,
        "schema_id": STEER_RESULT_SCHEMA_ID,
        "request_id": request,
        "seq": row["seq"],
        "issued_at": row["issued_at"],
        "message_sha256": row["message_sha256"],
        "manager": row["manager"],
        # Steering never restarts, relaunches or rebinds the attempt.
        "restarted": False,
        "store": str(STEERING_RELATIVE_DIR / f"{request}.jsonl").replace(os.sep, "/"),
    }


# ---------------------------------------------------------------------------
# Receipts: what the worker MCP server delivered and what the worker acked
# ---------------------------------------------------------------------------

def append_receipt(authority_repo: Path, request_id: str, row: Mapping[str, Any]) -> None:
    request = validate_request_id(request_id)
    with _ExclusiveStoreLock(_lock_path(authority_repo, request)):
        _append_line(
            receipts_path(authority_repo, request),
            {"schema_id": RECEIPT_SCHEMA_ID, "request_id": request, "at": _now(), **dict(row)},
        )


def read_receipts(authority_repo: Path, request_id: str) -> tuple[dict[int, str], dict[int, str]]:
    """``(delivered_at_by_seq, acked_at_by_seq)``; an ack covers every seq up to it."""

    path = receipts_path(authority_repo, request_id)
    try:
        rows = _read_jsonl(path)
    except (ValueError, UnicodeDecodeError) as exc:
        raise SteeringConformanceError(CONFORMANCE_RECEIPT_MALFORMED, type(exc).__name__) from exc
    delivered: dict[int, str] = {}
    acked_upto: list[tuple[int, str]] = []
    for index, row in enumerate(rows):
        seq = row.get("seq") if isinstance(row, dict) else None
        if (
            not isinstance(row, dict)
            or row.get("schema_id") != RECEIPT_SCHEMA_ID
            or row.get("event") not in {"delivered", "acked"}
            or not isinstance(seq, int)
            or isinstance(seq, bool)
            or seq < 1
            or seq > MAX_CORRECTIONS  # ack() never exceeds the history bound
        ):
            raise SteeringConformanceError(CONFORMANCE_RECEIPT_MALFORMED, f"receipt {index + 1}")
        at = str(row.get("at") or "")
        if row["event"] == "delivered":
            delivered.setdefault(seq, at)
        else:
            acked_upto.append((seq, at))
    acked: dict[int, str] = {}
    for upto, at in acked_upto:
        for seq in range(1, upto + 1):
            acked.setdefault(seq, at)
    return delivered, acked


@dataclass
class _StoreSnapshot:
    signature: tuple[int, int]
    rows: list[dict[str, Any]]


class WorkerSteeringDelivery:
    """Per-request delivery state held by one worker MCP server.

    The hot path is one ``stat`` per tool reply: the parsed history is reused
    while the store's (size, mtime_ns) is unchanged (a single-entry cache, so
    memory stays bounded by the history bound).
    """

    def __init__(self, authority_repo: Path, request_id: str) -> None:
        self._authority_repo = Path(authority_repo)
        self._request_id = str(request_id or "")
        self._lock = threading.Lock()
        self._snapshot: _StoreSnapshot | None = None
        self._delivered: set[int] = set()
        self._acked_seq = 0
        self._receipts_loaded = False
        self._enabled = bool(_REQUEST_ID_RE.fullmatch(self._request_id))

    @property
    def acked_seq(self) -> int:
        return self._acked_seq

    def _load_receipts_once(self) -> None:
        # A restarted server resumes from the durable receipts, never from 0.
        if self._receipts_loaded:
            return
        delivered, acked = read_receipts(self._authority_repo, self._request_id)
        self._delivered = set(delivered)
        self._acked_seq = max(acked, default=0)
        self._receipts_loaded = True

    def _history(self) -> list[dict[str, Any]]:
        path = store_path(self._authority_repo, self._request_id)
        try:
            stat = path.stat()
        except FileNotFoundError:
            self._snapshot = None
            return []
        signature = (stat.st_size, stat.st_mtime_ns)
        if self._snapshot is not None and self._snapshot.signature == signature:
            return self._snapshot.rows
        rows = read_corrections(self._authority_repo, self._request_id)
        self._snapshot = _StoreSnapshot(signature, rows)
        return rows

    def pending(self) -> tuple[dict[str, Any] | None, list[int]]:
        """``(reply_fields, newly_delivered_seqs)`` for one tool reply.

        ``reply_fields`` is ``None`` when there is nothing to carry. A store the
        server cannot read reports ``delivery_unavailable`` instead of pretending
        delivery happened; a broken history reports its conformance error.
        """

        if not self._enabled:
            return None, []
        with self._lock:
            try:
                history = self._history()
                if not history:
                    return None, []
                self._load_receipts_once()
            except SteeringConformanceError as exc:
                return {
                    "manager_corrections_delivery": {"state": exc.code, "reason": exc.detail},
                }, []
            except OSError as exc:
                return {
                    "manager_corrections_delivery": {
                        "state": DELIVERY_UNAVAILABLE,
                        "reason": f"{type(exc).__name__}: steering store unreadable",
                    },
                }, []
            rows = [row for row in history if row["seq"] > self._acked_seq]
            if not rows:
                return None, []
            fresh = [row["seq"] for row in rows if row["seq"] not in self._delivered]
            self._delivered.update(fresh)
            fields = {
                "manager_corrections": [
                    {
                        "seq": row["seq"],
                        "issued_at": row["issued_at"],
                        "message": row["message"],
                        "message_sha256": row["message_sha256"],
                    }
                    for row in rows
                ],
                "manager_corrections_instruction": WORKER_INSTRUCTION,
            }
            return fields, fresh

    def record_delivery(self, seqs: list[int], tool: str) -> bool:
        if not seqs:
            return True
        try:
            for seq in seqs:
                append_receipt(
                    self._authority_repo, self._request_id,
                    {"event": "delivered", "seq": int(seq), "tool": str(tool)[:96]},
                )
        except (OSError, SteeringError):
            return False
        return True

    def ack(self, seq: Any, note: Any = "") -> dict[str, Any]:
        base = {"schema_id": ACK_RESULT_SCHEMA_ID, "request_id": self._request_id}
        if not self._enabled:
            return {**base, "ok": False, "error": "steering_request_unbound"}
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
            return {**base, "ok": False, "error": "steering_ack_seq_invalid",
                    "reason": "seq must be an integer >= 1"}
        note_text = note if isinstance(note, str) else ""
        if len(note_text) > MAX_ACK_NOTE_CHARS:
            return {**base, "ok": False, "error": "steering_ack_note_too_long",
                    "reason": f"note exceeds {MAX_ACK_NOTE_CHARS} characters"}
        with self._lock:
            try:
                history = self._history()
                self._load_receipts_once()
            except SteeringConformanceError as exc:
                return {**base, "ok": False, "error": exc.code, "reason": exc.detail}
            except OSError as exc:
                return {**base, "ok": False, "error": DELIVERY_UNAVAILABLE,
                        "reason": f"{type(exc).__name__}: steering store unreadable"}
            if seq > len(history):
                return {**base, "ok": False, "error": "steering_ack_seq_beyond_history",
                        "reason": f"seq {seq} > last correction {len(history)}"}
            if seq > max(self._delivered, default=0):
                return {**base, "ok": False, "error": "steering_ack_seq_undelivered",
                        "reason": f"seq {seq} was never delivered to this worker"}
            if seq <= self._acked_seq:
                return {**base, "ok": True, "acked_seq": self._acked_seq, "already_acked": True}
            try:
                append_receipt(
                    self._authority_repo, self._request_id,
                    {"event": "acked", "seq": seq, "note_sha256": _sha256(note_text)},
                )
            except (OSError, SteeringError) as exc:
                return {**base, "ok": False, "error": DELIVERY_UNAVAILABLE,
                        "reason": f"{type(exc).__name__}: ack receipt not written"}
            self._acked_seq = seq
            return {**base, "ok": True, "acked_seq": seq, "already_acked": False}


# ---------------------------------------------------------------------------
# Review packet section
# ---------------------------------------------------------------------------

def review_section(authority_repo: Path, request_id: str) -> dict[str, Any]:
    """The ordered correction history with delivered/acked state per seq.

    A delivered but unacknowledged correction is listed under
    ``steering_unacknowledged`` -- a fact for the reviewer, not a verdict. A
    history whose seq order is broken returns its typed conformance error and
    no rows; it is never reordered.
    """

    section: dict[str, Any] = {"schema_id": REVIEW_SECTION_SCHEMA_ID, "request_id": str(request_id)}
    try:
        history = read_corrections(authority_repo, request_id)
        delivered, acked = read_receipts(authority_repo, request_id) if history else ({}, {})
    except SteeringError as exc:
        return {**section, "state": "conformance_error", "error": exc.code, "reason": exc.detail}
    except OSError as exc:
        return {**section, "state": "unavailable", "reason": type(exc).__name__}
    if not history:
        return {**section, "state": "absent", "corrections": [], STEERING_UNACKNOWLEDGED: []}
    rows = []
    for row in history:
        seq = row["seq"]
        rows.append({
            "seq": seq,
            "issued_at": row.get("issued_at"),
            "manager": row.get("manager"),
            "message": row["message"],
            "message_sha256": row["message_sha256"],
            "delivered": seq in delivered,
            "delivered_at": delivered.get(seq),
            "acked": seq in acked,
            "acked_at": acked.get(seq),
        })
    return {
        **section,
        "state": "present",
        "corrections": rows,
        STEERING_UNACKNOWLEDGED: [r["seq"] for r in rows if r["delivered"] and not r["acked"]],
        "undelivered": [r["seq"] for r in rows if not r["delivered"]],
    }


__all__ = [
    "ACK_RESULT_SCHEMA_ID",
    "CORRECTION_SCHEMA_ID",
    "DELIVERY_UNAVAILABLE",
    "LIVE_REQUEST_STATES",
    "MAX_MESSAGE_CHARS",
    "RECEIPT_SCHEMA_ID",
    "REVIEW_SECTION_SCHEMA_ID",
    "STEER_REFUSALS",
    "STEERING_UNACKNOWLEDGED",
    "SteeringConformanceError",
    "SteeringError",
    "WorkerSteeringDelivery",
    "append_correction",
    "read_corrections",
    "read_receipts",
    "review_section",
    "steer",
    "store_path",
]
