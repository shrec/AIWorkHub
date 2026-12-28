"""Owner escalation for cards nobody decided in time (NF-2026-02905).

The one owner of two questions:

* :func:`read_waiting_cards` -- which cards wait for a manager decision right
  now.  ``manager_mailbox`` counts the same cards for its ``wake_path`` health.
* :func:`check_escalations` -- which of them have waited longer than the
  threshold (:data:`THRESHOLD_ENV`, default 30 minutes).  Each gets exactly one
  record per ``(task_id, state, request_id)``.

The check covers the whole repository, not one manager session: the card most
likely to be stranded is the one whose session is gone.  Every record names its
``origin_thread_id``.

Records live in :data:`ESCALATIONS_PARTS`, one JSON object rewritten by atomic
replace and only when it changes.  They are derived from the canonical task
store: a decided card no longer waits, so its record is dropped, which also
bounds the file.  ``escalation_id`` is a digest of the key, so two processes
that check at the same moment write the same record, never a second one.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, NamedTuple

from . import callback_store
from . import task_store
# The one spelling of the reviewer-card prefix.
from .manager_callback_wait import _QUALITY_REVIEW_TASK_PREFIX as QUALITY_REVIEW_PREFIX
from .platform_io import atomic_replace

SCHEMA_ID = "aiworkhub.review_wait_escalation.v1"
THRESHOLD_ENV = "AIWORKHUB_REVIEW_WAIT_ESCALATION_MINUTES"
THRESHOLD_DEFAULT_MINUTES = 30
_THRESHOLD_RANGE_MINUTES = (1, 10080)
ESCALATIONS_PARTS = (".aiworkhub", "runtime", "review_wait_escalations.json")
ESCALATIONS_MAX_BYTES = 4 * 1024 * 1024
LISTED_LIMIT = 20

STATE_REVIEW_READY = "review_ready"
STATE_VALIDATION_FAILED = "validation_failed"
STATE_BLOCKED = "blocked"


class WaitingCard(NamedTuple):
    """One card that waits for a manager decision."""

    task_id: str
    state: str
    request_id: str
    provider: str  # '' when the card names no coordinator
    origin_thread_id: str
    terminal_substatus: str
    waiting_since: str  # '' when the store holds no readable time

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.task_id, self.state, self.request_id)


def escalation_threshold() -> dict[str, Any]:
    """The effective threshold in minutes and where the value came from."""

    raw = os.environ.get(THRESHOLD_ENV, "").strip()
    if not raw:
        return {"minutes": THRESHOLD_DEFAULT_MINUTES, "source": "default"}
    try:
        value = int(raw)
    except ValueError:
        return {"minutes": THRESHOLD_DEFAULT_MINUTES, "source": f"default:invalid_{THRESHOLD_ENV}"}
    low, high = _THRESHOLD_RANGE_MINUTES
    return {"minutes": max(low, min(value, high)), "source": f"env:{THRESHOLD_ENV}"}


def _waiting_state(lifecycle: str, substatus: str) -> str:
    """``review_ready``/``validation_failed``/``blocked``, or '' when nothing waits.

    Every other failure class (scope_rejected, worker_failed, ...) is
    ``blocked``: a manager must look at it.  A cancelled card was already
    decided.  A review row without a known substatus is ready for review, the
    same rule the callback seed applies.
    """

    transition = callback_store.normalize_callback_transition(substatus)
    if transition == "cancelled":
        return ""
    if lifecycle == "blocked":
        return STATE_BLOCKED
    if transition is None or transition == STATE_REVIEW_READY:
        return STATE_REVIEW_READY
    return STATE_VALIDATION_FAILED if transition == STATE_VALIDATION_FAILED else STATE_BLOCKED


def _waiting_since(row: Mapping[str, Any], card: Mapping[str, Any], lifecycle: str) -> str:
    """When the card entered this state: never a later unrelated card write.

    ``updated_at`` is only the fallback, because any write to the card moves it.
    """

    review = card.get("terminal_review")
    entered = (
        row.get("completed_at") if lifecycle == "blocked"
        else review.get("recorded_at") if isinstance(review, dict) else None
    )
    for value in (entered, row.get("updated_at")):
        parsed = callback_store.parse_utc_timestamp(value)
        if parsed is not None:
            return parsed.isoformat()
    return ""


def read_waiting_cards(conn: sqlite3.Connection) -> list[WaitingCard]:
    """Every undecided card in the repository, longest wait first.  Read-only.

    ``QUALITY_REVIEW_*`` cards are left out: the card they review is the one
    that waits.  Raises ``sqlite3.Error`` when the store cannot be read.
    """

    # ponytail: reads every undecided card, one row in memory at a time, so the
    # counts are exact; page it if a store ever holds tens of thousands of them.
    rows = conn.execute(
        "SELECT task_id, status, worker_status, archived_at, completed_at, updated_at, "
        "origin_thread_id, card_json FROM tasks "
        "WHERE status IN ('review', 'blocked') AND (archived_at IS NULL OR archived_at='') "
        "AND substr(task_id, 1, ?) <> ?",
        (len(QUALITY_REVIEW_PREFIX), QUALITY_REVIEW_PREFIX),
    )
    cards: list[WaitingCard] = []
    for raw in rows:
        row = dict(raw)
        lifecycle = task_store.canonical_status(row)
        if lifecycle not in {"review", "blocked"}:
            continue
        try:
            card = json.loads(row["card_json"] or "{}")
        except (TypeError, ValueError):
            card = {}
        if not isinstance(card, dict):
            card = {}
        substatus = str(card.get("terminal_substatus") or "").strip()
        state = _waiting_state(lifecycle, substatus)
        if not state:
            continue
        cards.append(WaitingCard(
            task_id=str(row["task_id"] or ""),
            state=state,
            request_id=callback_store._seed_callback_request_identity(card)[0],
            provider=str(card.get("coordinator_provider") or "").strip().lower(),
            origin_thread_id=str(row["origin_thread_id"] or card.get("origin_thread_id") or "").strip(),
            terminal_substatus=substatus,
            waiting_since=_waiting_since(row, card, lifecycle),
        ))
    cards.sort(key=lambda item: (item.waiting_since, item.key))
    return cards


def escalations_path(root: str | Path) -> Path:
    return Path(root).joinpath(*ESCALATIONS_PARTS)


def _record_key(record: Mapping[str, Any]) -> tuple[str, str, str]:
    return (str(record["task_id"]), str(record["state"]), str(record["request_id"]))


def _load_records(path: Path) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Stored records by key; ``{}`` when there is no file yet.

    ``OSError`` means unreadable, ``ValueError`` means malformed.
    """

    try:
        with open(path, "rb") as handle:
            raw = handle.read(ESCALATIONS_MAX_BYTES + 1)
    except FileNotFoundError:
        return {}
    if len(raw) > ESCALATIONS_MAX_BYTES:
        raise ValueError("review_wait_escalations_oversized")
    data = json.loads(raw.decode("utf-8"))
    records = data.get("records") if isinstance(data, dict) else None
    if not isinstance(records, list):
        raise ValueError("review_wait_escalations_malformed")
    try:
        return {_record_key(record): dict(record) for record in records}
    except (KeyError, TypeError) as exc:
        raise ValueError("review_wait_escalations_malformed") from exc


def _write_records(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump({"schema_id": SCHEMA_ID, "records": records}, handle, sort_keys=True)
        atomic_replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _new_record(card: WaitingCard, now: datetime) -> dict[str, Any]:
    digest = hashlib.sha256(json.dumps(card.key).encode("utf-8")).hexdigest()
    return {
        "escalation_id": digest[:16],
        "task_id": card.task_id,
        "state": card.state,
        "request_id": card.request_id,
        "terminal_substatus": card.terminal_substatus,
        "coordinator_provider": card.provider,
        "origin_thread_id": card.origin_thread_id,
        "waiting_since": card.waiting_since,
        "escalated_at": now.isoformat(),
    }


def _overdue(card: WaitingCard, cutoff: datetime) -> bool:
    since = callback_store.parse_utc_timestamp(card.waiting_since)
    # An unreadable age is never proof of a short wait.
    return since is None or since <= cutoff


def check_escalations(
    root: str | Path, *, now: datetime | None = None, threshold_minutes: int | None = None,
) -> dict[str, Any]:
    """Bring the records up to date and return the ones that still wait.

    Raises when the task store cannot be read; the record file is then left as
    it was.  A record-file problem is named in ``owner_escalations_error`` and
    the escalations are still returned.
    """

    from . import core  # lazy: core imports manager_mailbox, which imports this module

    threshold = (
        escalation_threshold() if threshold_minutes is None
        else {"minutes": threshold_minutes, "source": "argument"}
    )
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = current - timedelta(minutes=threshold["minutes"])
    conn = core._canonical_connect(readonly=True, repo=root)
    try:
        waiting = read_waiting_cards(conn)
    finally:
        conn.close()

    path = escalations_path(root)
    error = ""
    writable = True
    try:
        stored = _load_records(path)
    except OSError as exc:
        # The records exist but cannot be read now: never overwrite them.
        stored, writable, error = {}, False, f"records_unreadable:{type(exc).__name__}"
    except ValueError:
        stored, error = {}, "records_malformed_rebuilt"

    records = [
        stored.get(card.key) or _new_record(card, current)
        for card in waiting
        if card.key in stored or _overdue(card, cutoff)
    ]
    if writable and (error or records != list(stored.values())):
        try:
            _write_records(path, records)
        except OSError as exc:
            error = f"records_unwritable:{type(exc).__name__}"

    result: dict[str, Any] = {
        "owner_escalations": records[:LISTED_LIMIT],
        "owner_escalation_threshold": threshold,
    }
    if len(records) > LISTED_LIMIT:
        result["owner_escalations_hidden"] = len(records) - LISTED_LIMIT
    if error:
        result["owner_escalations_error"] = error
    return result
