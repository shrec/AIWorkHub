from __future__ import annotations

import functools
import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, NamedTuple

from aiworkhub import (
    completion_inbox,
    launch_queue_persist,
    needfix_store,
    process_launcher,
    task_store,
)


ACTION_RANK = {
    "kill_zombie": 0,
    "requeue": 1,
    "mark_done": 2,
    "escalate": 3,
}

ORPHAN_CLAIM_GRACE_LEASES = 3


def _claim_age_seconds(claimed_at: str | None, now: datetime) -> float | None:
    """Age of a claim, or None when the timestamp cannot prove one."""
    try:
        claimed = datetime.fromisoformat(str(claimed_at or ""))
    except ValueError:
        return None
    if claimed.tzinfo is None:
        return None
    return (now - claimed).total_seconds()


def reconcile_dead_processing_claim(
    *, root: str, task_id: str, request_id: str, claim_epoch: int,
    process_status: dict[str, Any], actor: str,
    claimed_at: str | None = None, now: datetime | None = None,
) -> tuple[bool, str]:
    """Validate exact authenticated launcher evidence and reconcile its claim."""
    if process_status.get("state") == "not_found":
        grace = ORPHAN_CLAIM_GRACE_LEASES * process_launcher.heartbeat_lease_seconds()
        age = _claim_age_seconds(claimed_at, now or datetime.now(timezone.utc))
        if age is None or age < grace:
            return False, "orphan_claim_within_grace"
        return task_store.reconcile_dead_processing_claim(
            root, task_id, request_id=request_id, claim_epoch=claim_epoch,
            terminal_evidence={
                "state": "not_found", "reason": NEVER_STARTED_REASON,
                "request_id": request_id, "task_id": task_id,
                "claimed_at": claimed_at, "grace_seconds": grace,
            },
            actor=actor,
        )
    if not process_status.get("ok"):
        return False, "process_evidence_missing_or_unauthenticated"
    if str(process_status.get("request_id") or "") != request_id:
        return False, "process_request_id_mismatch"
    if str(process_status.get("task_id") or "") != task_id:
        return False, "process_task_id_mismatch"
    if process_status.get("process_alive") is not False:
        return False, "process_not_proven_dead"
    if str(process_status.get("state") or "") != "blocked":
        return False, "process_not_terminal_blocked"
    latest = process_status.get("latest_event")
    if not isinstance(latest, dict):
        return False, "process_latest_event_invalid"
    if str(latest.get("request_id") or "") != request_id:
        return False, "process_latest_event_request_id_mismatch"
    if str(latest.get("task_id") or "") != task_id:
        return False, "process_latest_event_task_id_mismatch"
    if str(latest.get("state") or "") != "blocked":
        return False, "process_latest_event_not_terminal_blocked"
    evidence = {
        key: process_status.get(key)
        for key in (
            "request_id", "task_id", "state", "process_alive", "exit_code",
            "runner", "topic", "error",
        )
    }
    evidence["latest_event"] = latest
    return task_store.reconcile_dead_processing_claim(
        root, task_id, request_id=request_id, claim_epoch=claim_epoch,
        terminal_evidence=evidence, actor=actor,
    )


PROCESS_LOST_SUBSTATUS = "process_lost"


def mark_process_lost(
    root: str | Path, task_id: str, *, runner: str, request_id: str,
    claim_epoch: int, evidence: Mapping[str, Any],
) -> tuple[bool, str]:
    """Block one exact processing claim as ``process_lost`` (NF-2026-02859).

    ``task_store.mark_terminal_failure`` refuses this substatus
    (``task_fsm.MARK_TERMINAL_FAILURE_SUBSTATUSES`` does not list it) although
    ``core.retry_terminal_task`` retries it, so this is its one writer. The
    record is ``task_store``'s own ``_terminal_failure_record`` and the event is
    the same ``terminal_failure``, which the retry's predecessor carry reads.
    The claim is fenced on runner, request id, claim epoch and the card bytes:
    a card that was re-claimed, reviewed or already marked is never touched.
    """
    if not request_id or not task_store.is_bool_safe_int(claim_epoch):
        return False, "process_lost_identity_invalid"
    _readiness, db_path = task_store._require_ready(root)
    with task_store._write_connection(db_path) as conn:
        task_store._begin_immediate(conn)
        row = conn.execute(
            "SELECT runner, status, worker_status, claimed_by, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False, "task_not_found"
        if task_store.canonical_status(dict(row)) != "processing":
            return False, "task_not_processing"
        if str(row["runner"] or "") != runner or str(row["claimed_by"] or "") != runner:
            return False, "claim_owner_mismatch"
        raw_card_json = str(row["card_json"] or "{}")
        try:
            card = json.loads(raw_card_json)
        except json.JSONDecodeError:
            return False, "card_json_invalid"
        if not isinstance(card, dict):
            return False, "card_json_invalid"
        if str(card.get("launch_request_id") or "") != request_id:
            return False, "launch_request_mismatch"
        if card.get("claim_epoch") != claim_epoch:
            return False, "claim_epoch_mismatch"
        now = datetime.now(timezone.utc).isoformat()
        payload = {**evidence, "request_id": request_id}
        terminal, verification = task_store._terminal_failure_record(
            card, PROCESS_LOST_SUBSTATUS, payload, runner=runner,
            card_claim_epoch=claim_epoch, attached_request_id=request_id, now=now,
        )
        card.update(
            status="blocked",
            worker_status=PROCESS_LOST_SUBSTATUS,
            terminal_substatus=PROCESS_LOST_SUBSTATUS,
            terminal_failure=terminal,
            deterministic_verification=verification,
            blocker_reason=str(payload.get("error") or PROCESS_LOST_SUBSTATUS)[:500],
            blocked_at=now,
            blocked_by=runner,
        )
        card.pop("infra_blocked", None)
        cur = conn.execute(
            "UPDATE tasks SET status='blocked', worker_status=?, completed_at=?, "
            "updated_at=?, card_json=? WHERE task_id=? AND status='processing' "
            "AND claimed_by=? AND card_json=?",
            (
                PROCESS_LOST_SUBSTATUS, now, now,
                json.dumps(card, ensure_ascii=False, sort_keys=True),
                task_id, runner, raw_card_json,
            ),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False, "process_lost_transition_conflict"
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'terminal_failure', ?, ?, ?)",
            (task_id, runner, json.dumps(terminal, ensure_ascii=False, sort_keys=True), now),
        )
        conn.commit()
    return True, "blocked"


def _open_entries_by_task(launch_log: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    entries = launch_log.get("last_entries", []) or []
    out: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        task_id = entry.get("task_id")
        if not task_id:
            continue
        if entry.get("decision") == "rolled_back":
            continue
        if entry.get("to_state") not in {"queued", "planned", "blocked_launch_disabled"}:
            continue
        out.setdefault(str(task_id), []).append(entry)
    return out


def classify_stale_row(row: dict[str, Any], open_entries: list[dict[str, Any]]) -> dict[str, Any]:
    task_id = str(row.get("task_id") or "")
    validation_status = str(row.get("validation_status") or row.get("latest_validation_status") or "").upper()
    has_artifact = bool(row.get("has_artifact") or row.get("artifact_present") or row.get("artifacts_existing_count"))
    zombie_hint = bool(row.get("zombie_hint") or row.get("process_state") == "zombie")

    if zombie_hint:
        action_type = "kill_zombie"
        confidence = "low" if not row.get("pid") else "medium"
        reason = "stale row has zombie hint; pid-aware kill remains low-confidence until real pid tracking is available"
    elif open_entries:
        action_type = "requeue"
        confidence = "medium"
        reason = "stale processing row has an open launch-queue request; recommend requeue/owner recovery before a fresh request"
    elif validation_status == "PASS" or has_artifact:
        action_type = "mark_done"
        confidence = "medium"
        reason = "stale row appears to have successful validation or artifacts; recommend Codex review/finalization"
    else:
        action_type = "escalate"
        confidence = "low"
        reason = "stale row lacks launch-log evidence, validation success, artifacts, or pid data"

    return {
        "task_id": task_id,
        "runner": row.get("runner") or row.get("claimed_by"),
        "topic": row.get("topic"),
        "action_type": action_type,
        "confidence": confidence,
        "reason": reason,
        "rank": ACTION_RANK[action_type],
        "readonly": True,
    }


def _finalizing_manager() -> Any:
    """The process manager whose ``finalizing`` rows the live recommendation reads."""
    return process_launcher.default_manager()


def _stalled_finalizations(manager: Any) -> tuple[list[dict[str, Any]], str]:
    """``(reports, error)`` of finalizations past their stall window (NF-2026-02526).

    Read-only.  A ledger or manager that cannot be read answers ``([], cause)``
    so the caller reports an unreadable count rather than zero.
    """
    from aiworkhub import finalize_retry_dispatch

    try:
        return finalize_retry_dispatch.stalled_finalizations(manager), ""
    except Exception as exc:  # noqa: BLE001 -- named cause, never a silent zero
        return [], f"{type(exc).__name__}:{exc}"[:300]


def build_recovery_actions(
    *,
    inbox: dict[str, Any] | None = None,
    launch_log: dict[str, Any] | None = None,
    topic: str | None = None,
    limit: int = 200,
    manager: Any | None = None,
) -> dict[str, Any]:
    """Read-only stale recovery recommendations.

    No taskctl write commands are issued here. When ``inbox``/``launch_log``
    are omitted, this reads the existing completion inbox and launch audit log.

    NF-2026-02526: ``stalled_finalizations`` lists every ``finalizing`` request
    whose finalizer progress stamp is older than its stall window
    (``finalize_retry_dispatch.finalization_stall_report``), whatever its
    supervisor state.  The rows come from ``manager``; without one they come
    from the live process manager only when the inbox and launch log are read
    live too -- an injected snapshot reads no live ledger.  An unreadable
    ledger answers ``counts.stalled_finalizations = None`` with the cause.
    """
    live = inbox is None and launch_log is None
    inbox = inbox if inbox is not None else completion_inbox.build_completion_inbox(topic=topic, limit=limit)
    launch_log = launch_log if launch_log is not None else launch_queue_persist.read_persisted_log(max_entries=limit)
    open_by_task = _open_entries_by_task(launch_log)
    stale_rows = inbox.get("stale_processing", []) or []
    actions = [
        classify_stale_row(row, open_by_task.get(str(row.get("task_id") or ""), []))
        for row in stale_rows
    ]
    actions.sort(key=lambda row: (row["rank"], row.get("task_id") or ""))
    stalled: list[dict[str, Any]] = []
    stalled_error = ""
    if manager is None and live:
        try:
            manager = _finalizing_manager()
        except Exception as exc:  # noqa: BLE001 -- named cause, never a silent zero
            stalled_error = f"{type(exc).__name__}:{exc}"[:300]
    if manager is not None:
        stalled, stalled_error = _stalled_finalizations(manager)
    reply: dict[str, Any] = {
        "tool": "aiworkhub_task_stale_recovery_recommend",
        "contract": "B287_v1_readonly_recommendations",
        "readonly": True,
        "topic": topic,
        "recovery_actions": actions,
        "stalled_finalizations": stalled,
        "counts": {
            "stale_processing": len(stale_rows),
            "recovery_actions": len(actions),
            "by_action": {
                action: sum(1 for row in actions if row["action_type"] == action)
                for action in ACTION_RANK
            },
            "stalled_finalizations": None if stalled_error else len(stalled),
        },
        "authority_flags": _authority_flags(),
    }
    if stalled_error:
        reply["stalled_finalizations_error"] = stalled_error
    return reply


def _authority_flags() -> dict[str, bool]:
    return {
        "runtime_authority": False,
        "support_authority": False,
        "queue_write": False,
        "audit_write": False,
        "process_launch": False,
        "agent_launch": False,
    }


SCOPES = ("processing", "blocked")

TRIAGE_CONTRACT = "NF-2026-01673_blocked_triage_v1"

# Rule order: the first rule that matches a card wins, and rows sort by this rank.
RECOMMENDATION_RANK = {
    "archive": 0,
    "supersede": 1,
    "replay": 2,
    "relaunch": 3,
    "keep": 4,
}

# Operational run failures; a named subset of task_fsm.KNOWN_TERMINAL_SUBSTATUSES, pinned by test.
# ``process_lost`` and ``finalize_failed`` are operational too (NF-2026-03385): the worker or its
# finalizer was lost, so a later card of the same topic says nothing about this one.
RELAUNCH_SUBSTATUSES = frozenset({
    "worker_failed",
    "liveness_lost",
    "launch_failed",
    "timed_out",
    "cancelled",
    "process_lost",
    "finalize_failed",
})

# Substatuses whose first call is ``retry_finalization`` (re-run the finalizer); every other
# operational substatus is ``retry_terminal``. ``finalize_failed`` is never an automatic retry:
# the reconciler's own subset (``task_reconciler.OPERATIONAL_RETRY_SUBSTATUSES``) leaves it out.
FINALIZATION_RETRY_SUBSTATUSES = frozenset({"finalize_failed"})

# A ``process_lost`` card with a verified rework delta is shown as ``replay`` by the triage, but
# the automatic retry carries that same delta, so ``relaunch_candidates`` still offers it.
_REPLAY_RETRY_SUBSTATUSES = frozenset({"process_lost"})

# NF-2026-01777: the one dead_process_reconciled episode that is purely operational.
NEVER_STARTED_SUBSTATUS = "dead_process_reconciled"
NEVER_STARTED_REASON = "launch_never_started"


def never_started_request_id(card: Mapping[str, Any]) -> str:
    """The launch request id of an episode whose launch never started, else ``""``.

    Qualifies only the exact evidence ``reconcile_dead_processing_claim`` records
    for a claim with no process record: terminal_substatus
    ``dead_process_reconciled`` whose ``dead_process_reconciliation`` evidence is
    ``state=not_found`` and ``reason=launch_never_started`` for the same request
    and task.  A worker that ran and then died is never this episode.
    """
    if str(card.get("terminal_substatus") or "") != NEVER_STARTED_SUBSTATUS:
        return ""
    recorded = card.get("dead_process_reconciliation")
    evidence = recorded.get("evidence") if isinstance(recorded, Mapping) else None
    if not isinstance(evidence, Mapping):
        return ""
    request_id = str(recorded.get("request_id") or "").strip()
    if (
        evidence.get("reason") != NEVER_STARTED_REASON
        or evidence.get("state") != "not_found"
        or not request_id
        or str(evidence.get("request_id") or "") != request_id
        or str(evidence.get("task_id") or "") != str(card.get("task_id") or "")
    ):
        return ""
    return request_id

# A named subset of needfix_store.NEEDFIX_TERMINAL_STATUSES, pinned to it by test.
NEEDFIX_CLOSED_STATUSES = frozenset({"resolved", "archived"})

_SIBLING_DONE_STATUSES = ("finished", "archived")
_SIBLING_LIVE_STATUSES = ("pending", "processing", "review")
_STORE_SCAN_CAP = 5000
# Full sibling cards read per call, newest first; a cut is reported in ``scan_capped`` and
# a sibling past it counts as unreadable (``keep``), never as absent.
_SIBLING_READ_CAP = 500
_NEEDFIX_CARD_ID = re.compile(r"needfix-(NF-[0-9]{4}-[0-9]+)(?:-r[0-9]+)?")
_READ_FAILURE = "_read_failure"


class _Sibling(NamedTuple):
    """One done or live card of a topic; it counts only when it does the same work."""

    created: datetime | None
    task_id: str
    status: str
    topic: str
    work: str  # ``_work_identity`` of the card, "" when it names no work
    predecessor_task_id: str  # explicit lineage: this card's ``rework_predecessor``
    predecessor_request_id: str
    unreadable: str  # the named read failure, "" for a card that was read


def _attempt(label: str, read: Callable[..., Any], *args: Any, **kwargs: Any) -> tuple[Any, str]:
    """Run one evidence read; a failure becomes a named reason instead of a raise."""
    try:
        return read(*args, **kwargs), ""
    except Exception as exc:
        return None, f"{label}:{type(exc).__name__}"


def _created_at(card: Mapping[str, Any]) -> datetime | None:
    try:
        return datetime.fromisoformat(str(card.get("created_at") or ""))
    except ValueError:
        return None


def _is_later(candidate: datetime | None, base: datetime | None) -> bool:
    if candidate is None or base is None:
        return False
    if (candidate.tzinfo is None) != (base.tzinfo is None):
        return False
    return candidate > base


def _work_identity(card: Mapping[str, Any]) -> str:
    """Digest of the work a card asks for (objective and allowed_writes), else ``""``.

    ``task_store.card_content_identity`` is the owner of the digest, but its key set
    also hashes task_id, runner and topic, so no two cards ever share the full
    identity; it is applied to the two keys that say what the work is. A card that
    names no objective or no allowed_writes has no identity and matches nothing.
    """
    objective = str(card.get("objective") or "").strip()
    writes = card.get("allowed_writes")
    if not objective or not writes:
        return ""
    if isinstance(writes, (list, tuple)):
        writes = sorted(str(path) for path in writes)
    return task_store.card_content_identity({"objective": objective, "allowed_writes": writes})


def _sibling_index(cards: Iterable[Mapping[str, Any]]) -> list[_Sibling]:
    index: list[_Sibling] = []
    for card in cards:
        topic = str(card.get("topic") or "")
        status = task_store.canonical_status(card)
        if not topic or status not in _SIBLING_DONE_STATUSES + _SIBLING_LIVE_STATUSES:
            continue
        predecessor = card.get("rework_predecessor")
        if not isinstance(predecessor, Mapping):
            predecessor = {}
        index.append(_Sibling(
            _created_at(card),
            str(card.get("task_id") or ""),
            status,
            topic,
            _work_identity(card),
            str(predecessor.get("task_id") or "").strip(),
            str(predecessor.get("request_id") or "").strip(),
            str(card.get(_READ_FAILURE) or ""),
        ))
    return index


def _earliest_later_sibling(
    index: Iterable[_Sibling], card: Mapping[str, Any], statuses: tuple[str, ...],
    *, unreadable: bool = False,
) -> _Sibling | None:
    """The earliest later card of the card's topic that does the same work.

    Same topic alone never matches: a sibling counts only with an equal
    ``_work_identity`` or an explicit lineage (its ``rework_predecessor`` names this
    task, or this card's launch request). ``unreadable=True`` instead answers the
    earliest later same-topic card whose read failed, which proves nothing either way.
    """
    task_id = str(card.get("task_id") or "")
    topic = str(card.get("topic") or "")
    identity = _work_identity(card)
    request_id = str(card.get("launch_request_id") or "").strip()
    created = _created_at(card)

    def same_work(sibling: _Sibling) -> bool:
        return bool(
            (identity and sibling.work == identity)
            or (task_id and sibling.predecessor_task_id == task_id)
            or (request_id and sibling.predecessor_request_id == request_id)
        )

    later = [
        sibling for sibling in index
        if sibling.topic == topic and sibling.task_id != task_id
        and sibling.status in statuses and _is_later(sibling.created, created)
        and (bool(sibling.unreadable) if unreadable else (not sibling.unreadable and same_work(sibling)))
    ]
    return min(later, key=lambda sibling: (sibling.created, sibling.task_id), default=None)


def _needfix_id(task_id: str) -> str | None:
    match = _NEEDFIX_CARD_ID.fullmatch(task_id)
    return match.group(1) if match else None


def _store_needfix_status(root: Path) -> Callable[[str], str | None]:
    db_file = root.joinpath(*needfix_store.NEEDFIX_DB_REL)

    @functools.cache  # per triage call: rework cards share one NeedFix; raises are not cached
    def read(needfix_id: str) -> str | None:
        if not db_file.is_file():  # get_needfix would create a missing database
            return None
        try:
            record = needfix_store.get_needfix(root, needfix_id)
        except needfix_store.NeedFixNotFoundError:
            return None
        return str(record.get("status") or "") or None

    return read


def _sealed_delta(root: Path, predecessor: Any) -> bool:
    # worker_workspace also runs as a bare script; core and task_store import it lazily too.
    from aiworkhub import worker_workspace

    return worker_workspace.has_verified_rework_delta(predecessor, authority_repo=root)


def _read_card(
    root: Path, readiness: task_store.StorageReadiness, row: Mapping[str, Any],
) -> Mapping[str, Any]:
    card, failure = _attempt(
        "card_unreadable", task_store.get_task, root, str(row.get("task_id") or ""),
        readiness=readiness,
    )
    return card if card is not None else {**row, _READ_FAILURE: failure or "card_missing"}


@lru_cache(maxsize=4 * _SIBLING_READ_CAP)
def _sibling_work_fields(
    root: Path, readiness: task_store.StorageReadiness, task_id: str, updated_at: str,
) -> Mapping[str, Any]:
    """What a list row lacks about a sibling's work; ``updated_at`` keys the version read.

    The reconciler asks on every scan while a blocked card waits, and a full card read
    costs about 4 ms: 500 unchanged siblings were 2 s of every 30 s scan. A failed read
    raises, so it is never remembered.
    """
    card = task_store.get_task(root, task_id, readiness=readiness)
    if card is None:
        raise LookupError("card_missing")
    return {key: card.get(key) for key in ("objective", "allowed_writes", "rework_predecessor")}


def _read_sibling_cards(
    root: Path, readiness: task_store.StorageReadiness, blocked: Iterable[Mapping[str, Any]],
    capped: list[str],
) -> list[Mapping[str, Any]]:
    """The done and live cards that may have replaced a blocked card, with their work.

    Topic is only the cheap pre-filter: list rows carry no allowed_writes or lineage,
    so a candidate is a same-topic card created later than a blocked card of that
    topic, read in full (newest first, at most ``_SIBLING_READ_CAP``) so that
    ``_sibling_index`` can compare the work itself.
    """
    created_by_topic: dict[str, list[datetime | None]] = {}
    for card in blocked:
        topic = str(card.get("topic") or "")
        if topic:
            created_by_topic.setdefault(topic, []).append(_created_at(card))
    rows: list[Mapping[str, Any]] = []
    for status in (_SIBLING_DONE_STATUSES + _SIBLING_LIVE_STATUSES if created_by_topic else ()):
        listed = task_store.list_tasks(root, status=status, limit=_STORE_SCAN_CAP)
        if len(listed) >= _STORE_SCAN_CAP:
            capped.append(status)
        for row in listed:
            bases = created_by_topic.get(str(row.get("topic") or ""), ())
            created = _created_at(row)
            if any(_is_later(created, base) for base in bases):
                rows.append(row)
    rows.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
    if len(rows) > _SIBLING_READ_CAP:
        capped.append("sibling_cards")
    cards: list[Mapping[str, Any]] = []
    for position, row in enumerate(rows):
        fields, failure = (None, "sibling_read_cap") if position >= _SIBLING_READ_CAP else _attempt(
            "card_unreadable", _sibling_work_fields, root, readiness,
            str(row.get("task_id") or ""), str(row.get("updated_at") or ""),
        )
        cards.append({**row, **fields} if fields else {**row, _READ_FAILURE: failure})
    return cards


def _read_store(
    root: Path, topic: str | None, limit: int,
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]], int, list[str]]:
    readiness = task_store.storage_readiness(root)
    listed = task_store.list_tasks(root, status="blocked", limit=_STORE_SCAN_CAP)
    capped = ["blocked"] if len(listed) >= _STORE_SCAN_CAP else []
    if topic:
        listed = [row for row in listed if str(row.get("topic") or "") == topic]
    chosen = listed[:limit]
    blocked = [_read_card(root, readiness, row) for row in chosen]
    others = _read_sibling_cards(root, readiness, blocked, capped)
    return blocked, others, len(listed), capped


def _split_injected(
    cards: Iterable[Mapping[str, Any]], topic: str | None, limit: int,
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]], int]:
    blocked: list[Mapping[str, Any]] = []
    others: list[Mapping[str, Any]] = []
    for card in cards:
        (blocked if task_store.canonical_status(card) == "blocked" else others).append(card)
    if topic:
        blocked = [card for card in blocked if str(card.get("topic") or "") == topic]
    return blocked[:limit], others, len(blocked)


def _classify_blocked(
    card: Mapping[str, Any],
    *,
    root: Path,
    siblings: Iterable[_Sibling],
    needfix_status: Callable[[str], str | None],
    relaunch_substatuses: frozenset[str] = RELAUNCH_SUBSTATUSES,
) -> dict[str, Any]:
    # core imports this module, so the owner of the failure-class read is imported lazily.
    from aiworkhub import core

    siblings = list(siblings)
    task_id = str(card.get("task_id") or "")
    substatus = str(card.get("terminal_substatus") or "").strip() or None
    row: dict[str, Any] = {
        "task_id": task_id,
        "topic": str(card.get("topic") or ""),
        "terminal_substatus": substatus,
        "failure_class": core.recorded_failure_class(card) or None,
    }

    def decide(recommendation: str, reason: str, sibling: str | None = None) -> dict[str, Any]:
        row.update(recommendation=recommendation, reason=reason)
        if sibling:
            row["sibling_task_id"] = sibling
        return row

    if card.get(_READ_FAILURE):
        return decide("keep", f"Card could not be read ({card[_READ_FAILURE]}).")

    needfix_id = _needfix_id(task_id)
    closed, needfix_failure = (
        _attempt("needfix_status_unreadable", needfix_status, needfix_id)
        if needfix_id else (None, "")
    )
    if closed in NEEDFIX_CLOSED_STATUSES:
        return decide("archive", f"NeedFix {needfix_id} is {closed}.")
    done = _earliest_later_sibling(siblings, card, _SIBLING_DONE_STATUSES)
    if done:
        return decide(
            "archive", f"Later card {done.task_id} doing the same work is {done.status}.",
            done.task_id,
        )
    if needfix_failure:
        return decide("keep", f"NeedFix status could not be read ({needfix_failure}).")
    unread = _earliest_later_sibling(
        siblings, card, _SIBLING_DONE_STATUSES + _SIBLING_LIVE_STATUSES, unreadable=True,
    )
    if unread:
        return decide(
            "keep", f"Later same-topic card {unread.task_id} could not be read ({unread.unreadable}).",
        )
    # An operational end state is decided before the live-sibling rule: the lost worker's
    # work is recovered, never dropped for a live card that may be doing something else.
    operational = substatus in relaunch_substatuses or bool(never_started_request_id(card))
    live = None if operational else _earliest_later_sibling(siblings, card, _SIBLING_LIVE_STATUSES)
    if live:
        return decide(
            "supersede", f"Later card {live.task_id} doing the same work is {live.status}.",
            live.task_id,
        )
    if card.get("rework_predecessor"):
        verified, delta_failure = _attempt(
            "rework_delta_unreadable", _sealed_delta, root, card["rework_predecessor"],
        )
        if verified:
            return decide("replay", "Rework predecessor has a verified sealed delta.")
        if delta_failure:
            return decide("keep", f"Rework delta could not be verified ({delta_failure}).")
    if substatus in relaunch_substatuses:
        first_call = (
            "retry_finalization" if substatus in FINALIZATION_RETRY_SUBSTATUSES else "retry_terminal"
        )
        return decide(
            "relaunch",
            f"terminal_substatus {substatus} is an operational failure; call {first_call} first.",
        )
    if never_started_request_id(card):
        return decide(
            "relaunch",
            f"terminal_substatus {substatus} records {NEVER_STARTED_REASON}: no worker ever ran, "
            "so the episode is operational and retry_terminal requeues it.",
        )
    if substatus:
        return decide(
            "keep", f"terminal_substatus {substatus} is not operational and no closing evidence exists.",
        )
    return decide("keep", "No terminal_substatus is recorded and no closing evidence exists.")


def build_blocked_triage(
    *,
    root: str | Path,
    topic: str | None = None,
    limit: int = 500,
    sample: int = 10,
    cards: Iterable[Mapping[str, Any]] | None = None,
    needfix_status: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Read-only blocked-card triage: one recommendation per card, never an action."""
    # Test seams: `cards` (non-blocked entries are sibling evidence) and `needfix_status`.
    root = Path(root)
    limit = max(1, min(int(limit), _STORE_SCAN_CAP))
    sample = max(0, int(sample))
    envelope = {
        "tool": "aiworkhub_task_stale_recovery_recommend",
        "contract": TRIAGE_CONTRACT,
        "readonly": True,
        "scope": "blocked",
        "topic": topic,
    }
    try:
        if cards is None:
            blocked, others, matching, capped = _read_store(root, topic, limit)
        else:
            blocked, others, matching = _split_injected(cards, topic, limit)
            capped = []
    except (task_store.TaskStoreError, sqlite3.Error, OSError) as exc:
        return {
            **envelope,
            "ok": False,
            "error": "blocked_queue_unreadable",
            "detail": f"{type(exc).__name__}: {exc}"[:200],
            "authority_flags": _authority_flags(),
        }
    siblings = _sibling_index(others)
    lookup = needfix_status if needfix_status is not None else _store_needfix_status(root)
    # Sequential: in-memory classification, so process-pool overhead exceeds the work.
    rows = [
        _classify_blocked(card, root=root, siblings=siblings, needfix_status=lookup)
        for card in blocked
    ]
    rows.sort(key=lambda row: (RECOMMENDATION_RANK[row["recommendation"]], row["task_id"]))
    by_recommendation = {name: 0 for name in RECOMMENDATION_RANK}
    by_substatus: dict[str, int] = {}
    groups: dict[str, list[dict[str, Any]]] = {name: [] for name in RECOMMENDATION_RANK}
    for row in rows:
        name = row["recommendation"]
        by_recommendation[name] += 1
        if len(groups[name]) < sample:
            groups[name].append(row)
        substatus = row["terminal_substatus"] or "unrecorded"
        by_substatus[substatus] = by_substatus.get(substatus, 0) + 1
    return {
        **envelope,
        "counts": {
            "blocked": len(rows),
            "by_recommendation": by_recommendation,
            "by_substatus": dict(sorted(by_substatus.items())),
        },
        "groups": groups,
        "bounds": {
            "limit": limit,
            "sample": sample,
            "blocked_matching": matching,
            "truncated": matching > len(rows),
            "scan_capped": capped,
        },
        "authority_flags": _authority_flags(),
    }


def relaunch_candidates(
    *,
    root: str | Path,
    substatuses: frozenset[str],
    limit: int,
    needfix_status: Callable[[str], str | None] | None = None,
) -> tuple[list[tuple[Mapping[str, Any], dict[str, Any]]], dict[str, Any]]:
    """Blocked cards ``_classify_blocked`` recommends relaunching, read-only.

    NF-2026-01926: the reconciler's unattended operational retry consults the
    same classifier the manager triage shows, so the two can never disagree
    about which card is relaunchable.  ``substatuses`` is the caller's named
    automatic subset; only rows whose ``worker_status`` could carry one of them
    (or ``blocked``, the never-started episode) are read in full, most recently
    updated first, and at most ``limit`` cards are classified.  Returns
    ``[(card, row), ...]`` for every ``relaunch`` recommendation plus bounds.

    NF-2026-03385: a ``process_lost`` card the triage shows as ``replay`` (it has a
    verified rework delta) is offered too, because the retry carries that delta.
    """
    root = Path(root)
    limit = max(1, min(int(limit), _STORE_SCAN_CAP))
    readiness = task_store.storage_readiness(root)
    listed = task_store.list_tasks(root, status="blocked", limit=_STORE_SCAN_CAP)
    readable_statuses = set(substatuses) | {"blocked"}
    matching = [row for row in listed if str(row.get("worker_status") or "") in readable_statuses]
    chosen = matching[:limit]
    cards = [_read_card(root, readiness, row) for row in chosen]
    capped: list[str] = []
    siblings = _sibling_index(_read_sibling_cards(root, readiness, cards, capped))
    lookup = needfix_status if needfix_status is not None else _store_needfix_status(root)
    candidates: list[tuple[Mapping[str, Any], dict[str, Any]]] = []
    for card in cards:
        row = _classify_blocked(
            card, root=root, siblings=siblings, needfix_status=lookup,
            relaunch_substatuses=substatuses,
        )
        replayed = (
            row["recommendation"] == "replay"
            and row["terminal_substatus"] in substatuses & _REPLAY_RETRY_SUBSTATUSES
        )
        if row["recommendation"] == "relaunch" or replayed:
            candidates.append((card, row))
    bounds = {
        "limit": limit,
        "blocked_matching": len(matching),
        "classified": len(cards),
        "truncated": len(matching) > len(cards),
        "scan_capped": capped,
    }
    return candidates, bounds
