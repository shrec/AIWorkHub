"""NF-2026-02859: recover, once, what an MCP server restart killed.

A VS Code reload, a VSIX install or a power cut kills the MCP server and with
it required quality reviewers and workers whose candidate never reached review.
``bootstrap_pass`` runs at manager bootstrap:

* a REQUIRED reviewer whose process is gone is relaunched once per target
  request and lens, under a new reviewer task id, so it gets its own request and
  worktree. It is never retried on its old card: that would carry the dead
  attempt's files into a read-only review, which reads as ``scope_violation``;
* a worker whose supervisor is gone before review is blocked as
  ``process_lost`` and gets one ``core.retry_terminal_task`` relaunch.

Death is proven by process identity (pid plus creation time), never by age.
Unknown identity counts as alive. An attempt whose supervisor recorded a
terminal state is finished, not lost, and stays with the finalizer.

The scan reads through a passive observer: constructing an isolating
``ProcessManager`` already finalizes dead requests, which would erase the very
rows this pass looks for. ``safe_to_reload`` uses the same observer and writes
nothing.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import sqlite3
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import (
    accept_job,
    core,
    host_job,
    host_validation_stage,
    process_launcher,
    process_launcher_accept_review,
    process_identity,
    review_lifecycle,
    review_orchestrator,
    stale_recovery,
    task_store,
    terminal_attempt_delta,
    terminal_failure_classification,
    worker_workspace,
)
from .work_threads import start_work_thread

SCHEMA_ID = "aiworkhub.restart_recovery.v1"
RELOAD_SCHEMA_ID = "aiworkhub.safe_to_reload.v1"
# The once-marker: a reservation row for a task id with this suffix, sealed to
# the same target request and lens, is the spent relaunch.
RESTART_RELAUNCH_TASK_SUFFIX = "-restartfb"
PROCESS_LOST_ERROR = "process_lost:supervisor_gone_before_review"
BOOTSTRAP_WAIT_SECONDS = 2.0
MAX_IDS = 20
_ERROR_LIMIT = 200
_REVIEWER_TOPIC = "quality_review"
_SPAWN_COMMITTED = "provider_spawn_committed"
# The ``review_lifecycle.PLAN`` lens action whose receipt binds the reviewer's
# report; a lens's ``launch`` completes as soon as a reviewer merely started.
_LENS_REPORT_ACTION = "accept"
# What ``reviewer_reservation_recovery`` records for a pid proven gone.
_DEAD_RESERVATION_REASONS = frozenset({
    "reservation_owner_dead",
    "reservation_process_false",
    "provider_spawn_committed_owner_dead",
    "provider_spawn_committed_provider_dead",
})
_IDENTITY_KEYS = (
    ("provider_pid", "provider_pid_start_ticks"),
    ("pid", "pid_start_ticks"),
    ("owner_pid", "owner_pid_start_ticks"),
)
_Verdict = process_identity.PidIdentityVerdict


class _LedgerObserver(process_launcher.ProcessManager):
    """A manager that only reads: construction finalizes and closes nothing."""

    def __init__(self, repo: Path) -> None:
        super().__init__(repo=repo, isolation_enabled=False)

    def _reconcile_pending_needfix_closures(self) -> None:
        return None


@dataclass
class _Lost:
    reviewers: list[dict[str, Any]] = field(default_factory=list)
    workers: list[dict[str, Any]] = field(default_factory=list)
    marked: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _error(exc: BaseException) -> str:
    return f"{type(exc).__name__}:{exc}"[:_ERROR_LIMIT]


def _pid_verdict(pid: int, ticks: Any) -> process_identity.PidIdentityVerdict:
    """The shared identity verdict; an absent pid needs no creation time to be gone."""
    if ticks in (None, "") and not process_identity._pid_alive(pid):
        return _Verdict.MISMATCH
    return process_identity._pid_identity_evidence(pid, ticks).verdict


def _event_verdict(event: Mapping[str, Any]) -> process_identity.PidIdentityVerdict | None:
    """Identity of the processes driving this row; ``None`` when none was recorded.

    The provider and its supervisor are judged together: the row is gone only
    when every recorded one of them is proven gone, because a live supervisor
    still finalizes it. ``owner_pid`` speaks only when neither was recorded.
    """
    for group in (_IDENTITY_KEYS[:2], _IDENTITY_KEYS[2:]):
        recorded = False
        for pid_key, ticks_key in group:
            pid, ambiguous = process_launcher._parse_durable_pid(event.get(pid_key))
            if ambiguous:
                return _Verdict.UNKNOWN
            if pid:
                recorded = True
                verdict = _pid_verdict(pid, event.get(ticks_key))
                if verdict is not _Verdict.MISMATCH:
                    return verdict
        if recorded:
            return _Verdict.MISMATCH
    return None


def _supervisor_record(event: Mapping[str, Any]) -> dict[str, Any]:
    path = str(event.get("supervisor_status_path") or "")
    return process_launcher.read_supervisor_status(Path(path)) if path else {}


def _launcher_stamped_incomplete(record: Mapping[str, Any]) -> bool:
    """A supervisor record the launcher settled for a supervisor that vanished.

    ``process_launcher.finalize_supervisor_record`` replaces a stale
    ``running`` claim with ``worker_failed`` plus the typed
    ``supervisor_incomplete`` reason and ``finalized_by: launcher``. No exit
    code was ever seen, so it is not a worker that ran to its end.
    """
    from . import task_reconciler

    return (
        record.get("state") == "worker_failed"
        and record.get("finalized_by") == "launcher"
        and record.get("exit_code") is None
        and task_reconciler._SUPERVISOR_INCOMPLETE_MARKER in str(record.get("error") or "")
    )


def _not_lost_reason(event: Mapping[str, Any], *, dead_finalizer: bool = False) -> str:
    """Why this attempt is not lost, else ``""``.

    ``dead_finalizer`` (NF-2026-03387): the row is a dead finalizer's, whose
    supervisor record the launcher may already have settled as incomplete.
    """
    verdict = _event_verdict(event)
    if verdict is None:
        return "identity_not_recorded"
    if verdict is not _Verdict.MISMATCH:
        return f"identity_{verdict.value}"
    record = _supervisor_record(event)
    if str(record.get("state") or "") not in {"", "starting", "running"} and not (
        dead_finalizer and _launcher_stamped_incomplete(record)
    ):
        return "finished_left_to_finalizer"
    child, ambiguous = process_launcher._parse_durable_pid(record.get("child_pid"))
    if ambiguous or (
        child
        and _pid_verdict(child, record.get("child_pid_start_ticks")) is not _Verdict.MISMATCH
    ):
        return "child_process_alive"
    return ""


def _settled_as_lost(event: Mapping[str, Any]) -> bool:
    """A reviewer the reconciler already settled because its process vanished.

    The reconciler starts with the server and can settle the dead row before the
    first bootstrap; its own identity-proven verdict is the proof used here.
    """
    from . import task_reconciler

    if event.get("state") == "blocked":
        return str(event.get("blocked_reason") or "") in _DEAD_RESERVATION_REASONS
    return event.get("state") == "worker_failed" and any(
        task_reconciler._SUPERVISOR_INCOMPLETE_MARKER in str(event.get(key) or "")
        for key in ("error", "terminal_reason")
    )


def _merged_row(
    observer: process_launcher.ProcessManager, request_id: str, row: Mapping[str, Any]
) -> dict[str, Any]:
    """The latest row plus the identity fields sparse lifecycle rows omit."""
    events = observer._request_events(request_id)
    merged = {**observer._event_identity(events), **row, "request_id": request_id}
    if merged.get("timeout_seconds") is None:
        for event in events:
            if event.get("timeout_seconds") is not None:
                merged["timeout_seconds"] = event["timeout_seconds"]
    return merged


def _target_chain(
    observer: process_launcher.ProcessManager, card: Mapping[str, Any], seal: Mapping[str, Any]
) -> tuple[Any, int] | None:
    """``(db_path, chain_id)`` of the sealed target claim's review chain, else ``None``."""
    db_path = review_orchestrator.canonical_review_db(observer)
    if db_path is None:
        return None
    chain_id = review_lifecycle.chain_id_for_target(
        db_path, str(seal["target_task_id"]), str(seal["target_request_id"]),
        str(seal.get("target_claim_epoch") or card.get("claim_epoch") or ""),
    )
    return None if chain_id is None else (db_path, chain_id)


def _required_lenses(
    observer: process_launcher.ProcessManager, card: Mapping[str, Any], seal: Mapping[str, Any]
) -> tuple[str, ...]:
    """The target's required lenses: its review chain's plan, else its gate profile.

    The plan also holds lenses a manager added. Without a chain, an absent or
    failed profile requires every lens, the orchestrator's own rule.
    """
    chain = _target_chain(observer, card, seal)
    if chain is not None:
        return review_orchestrator.required_lenses(*chain)
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    gate = evidence.get("quality_gate") if isinstance(evidence, Mapping) else None
    profile = gate.get("review_risk_profile") if isinstance(gate, Mapping) else None
    if not isinstance(profile, Mapping) or str(profile.get("error") or ""):
        return tuple(review_orchestrator.LENSES)
    return review_orchestrator._normalize_lenses(profile.get("required_reviewer_lenses"))


def _target_refusal(
    observer: process_launcher.ProcessManager,
    card: Mapping[str, Any] | None,
    seal: Mapping[str, Any],
) -> str:
    if not card:
        return "target_card_missing"
    if task_store.canonical_status(card) != "review":
        return "target_left_review"
    terminal = card.get("terminal_review")
    current = ""
    if isinstance(terminal, Mapping):
        evidence = terminal.get("evidence")
        identity = evidence.get("request_identity") if isinstance(evidence, Mapping) else None
        current = str(
            terminal.get("request_id")
            or (identity.get("request_id") if isinstance(identity, Mapping) else "")
            or ""
        )
    if current != str(seal.get("target_request_id") or ""):
        return "target_request_superseded"
    epoch = str(seal.get("target_claim_epoch") or "")
    if epoch and epoch != str(card.get("claim_epoch") or ""):
        return "target_claim_superseded"
    if str(seal.get("lens") or "") not in _required_lenses(observer, card, seal):
        return "lens_not_required"
    return ""


def _chain_reported_lens(
    observer: process_launcher.ProcessManager, card: Mapping[str, Any], seal: Mapping[str, Any]
) -> bool:
    """Whether the target's review chain already accepted this lens's report.

    A reviewer killed after its report reached the chain, but before its ledger
    row settled, is not owed a relaunch. An unreadable chain proves nothing, so
    the ledger checks decide.
    """
    try:
        chain = _target_chain(observer, card, seal)
        receipts = () if chain is None else review_lifecycle.completed_receipts_for_chain(*chain)
    except (OSError, ValueError, sqlite3.Error, review_lifecycle.ReviewLifecycleError):
        return False
    lens = str(seal["lens"])
    return any(
        isinstance(receipt, Mapping)
        and receipt.get("lens") == lens
        and receipt.get("action_type") == _LENS_REPORT_ACTION
        for receipt in receipts
    )


def _lens_refusal(
    observer: process_launcher.ProcessManager,
    latest: Mapping[str, Mapping[str, Any]],
    card: Mapping[str, Any],
    seal: Mapping[str, Any],
) -> str:
    """Why this target and lens is owed no relaunch, else ``""``."""
    if _chain_reported_lens(observer, card, seal):
        return "lens_already_reported"
    attempts = process_launcher._sealed_lens_attempts(
        latest, str(seal["target_task_id"]), str(seal["target_request_id"]),
        str(seal["lens"]), observer.process_log_path,
    )
    for _request_id, row in attempts:
        if str(row.get("task_id") or "").endswith(RESTART_RELAUNCH_TASK_SUFFIX):
            return "relaunch_already_spent"
        if row.get("state") == "review_ready":
            return "lens_already_reported"
        if observer._reviewer_event_live(row):
            return "lens_reviewer_alive"
    return ""


def _task_ids(repo: Path, status: str) -> set[str]:
    rows = task_store.list_tasks(repo, status=status, limit=stale_recovery._STORE_SCAN_CAP)
    return {str(row["task_id"]) for row in rows}


def _newest(rows: dict[str, dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """The newest candidates first, capped like the reconciler's own classify pass."""
    from . import task_reconciler

    return list(reversed(rows.items()))[: task_reconciler.OPERATIONAL_RETRY_CLASSIFY_LIMIT]


def _scan_reviewers(
    observer: process_launcher.ProcessManager,
    latest: Mapping[str, Mapping[str, Any]],
    lost: _Lost,
) -> None:
    running = process_launcher.TAKEOVER_FINALIZATION_ROW_STATES | {_SPAWN_COMMITTED}
    seals = process_launcher.process_event_ledger.sealed_request_field(
        observer.process_log_path, "quality_review_attempt"
    )
    # Only a target still in review is owed a reviewer; that drops history
    # before any process is probed.
    in_review = _task_ids(observer.repo, "review")
    rows = {
        request_id: dict(row) for request_id, row in latest.items()
        if row.get("topic") == _REVIEWER_TOPIC
        and str((seals.get(request_id) or {}).get("target_task_id") or "") in in_review
        and (row.get("state") in running or _settled_as_lost(row))
    }
    candidates = _newest(rows)
    targets = task_store.get_tasks(
        observer.repo, sorted({str(seals[rid]["target_task_id"]) for rid, _row in candidates})
    )
    observer.prime_request_events(rid for rid, _row in candidates)
    seen: set[tuple[str, str]] = set()
    # The newest dead attempt of a lens names the route to relaunch on.
    for request_id, latest_row in candidates:
        seal = seals[request_id]
        row = _merged_row(observer, request_id, latest_row)
        missing = [key for key in ("target_request_id", "lens") if not seal.get(key)] + [
            key for key in ("task_id", "runner", "adapter_id") if not row.get(key)
        ]
        card = targets.get(str(seal["target_task_id"]))
        reason = (
            "binding_unreadable:" + ",".join(missing) if missing
            else _target_refusal(observer, card, seal)
            # A target that passed ``_target_refusal`` has a card.
            or _lens_refusal(observer, latest, card or {}, seal)
            or ("" if _settled_as_lost(row) else _not_lost_reason(row))
        )
        if reason:
            lost.skipped.append({"request_id": request_id, "reason": reason})
            continue
        key = (str(seal["target_request_id"]), str(seal["lens"]))
        if key not in seen:
            seen.add(key)
            lost.reviewers.append({**row, "seal": dict(seal)})


def _scan_workers(
    observer: process_launcher.ProcessManager,
    latest: Mapping[str, Mapping[str, Any]],
    lost: _Lost,
) -> None:
    processing = _task_ids(observer.repo, "processing")
    rows = {
        request_id: dict(row) for request_id, row in latest.items()
        if row.get("topic") != _REVIEWER_TOPIC
        and row.get("state") in process_launcher.TAKEOVER_FINALIZATION_ROW_STATES
        and str(row.get("task_id") or "") in processing
        # A pid-null row never launched; the reservation rules own it.
        and process_launcher._parse_durable_pid(row.get("pid"))[0]
    }
    for request_id, row in _newest(rows):
        if _event_verdict(row) is not _Verdict.MISMATCH:
            continue
        merged = _merged_row(observer, request_id, row)
        reason = _not_lost_reason(merged)
        if reason:
            lost.skipped.append({"request_id": request_id, "reason": reason})
        else:
            lost.workers.append(merged)


def _scan_marked(
    observer: process_launcher.ProcessManager,
    _latest: Mapping[str, Mapping[str, Any]],
    lost: _Lost,
) -> None:
    """Cards ``mark_lost_workers`` blocked at startup that still owe their retry."""
    from . import task_reconciler

    listed = task_store.list_tasks(
        observer.repo, status="blocked", limit=stale_recovery._STORE_SCAN_CAP
    )
    marked = [
        str(row["task_id"]) for row in listed
        if row.get("worker_status") == stale_recovery.PROCESS_LOST_SUBSTATUS
    ][: task_reconciler.OPERATIONAL_RETRY_CLASSIFY_LIMIT]
    for task_id, card in task_store.get_tasks(observer.repo, marked).items():
        row = {
            "task_id": task_id, "runner": card.get("runner"), "topic": card.get("topic"),
            "request_id": task_reconciler._blocked_request_id(card), "already_marked": True,
        }
        refusal = _retry_refusal(observer.repo, task_id)
        if refusal:
            lost.skipped.append({"request_id": row["request_id"], "reason": refusal})
        else:
            lost.marked.append(row)


def find_lost(observer: process_launcher.ProcessManager) -> _Lost:
    """Read-only: the reviewers and workers a restart killed. One failed scan is named."""
    lost = _Lost()
    if observer.process_log_path.is_file():
        latest = observer._latest_by_request()
        for scan in (_scan_reviewers, _scan_workers, _scan_marked):
            try:
                scan(observer, latest, lost)
            except Exception as exc:  # noqa: BLE001 -- reported; the other scans still run
                lost.errors.append(f"{scan.__name__}:{_error(exc)}")
    return lost


def _relaunch_reviewer(manager: Any, row: Mapping[str, Any]) -> dict[str, Any]:
    from . import task_reconciler

    seal = row["seal"]
    task_id = str(row["task_id"]) + RESTART_RELAUNCH_TASK_SUFFIX
    outcome = {
        "task_id": task_id,
        "lost_request_id": str(row["request_id"]),
        "target_request_id": str(seal["target_request_id"]),
        "lens": str(seal["lens"]),
    }
    timeout = task_reconciler._positive_seconds(row.get("timeout_seconds"))
    receipt = manager.launch_quality_reviewer(
        target_request_id=str(seal["target_request_id"]),
        target_task_id=str(seal["target_task_id"]),
        reviewer_task_id=task_id,
        runner=str(row["runner"]),
        adapter_id=str(row["adapter_id"]),
        lens=str(seal["lens"]),
        model=str(row.get("model") or "") or None,
        # The reservation refuses a second live reviewer of this lens.
        refuse_live_lens=True,
        target_claim_epoch=str(seal.get("target_claim_epoch") or ""),
        **({} if timeout is None else {"timeout_seconds": timeout}),
    )
    if isinstance(receipt, Mapping) and receipt.get("ok") is True:
        return {**outcome, "state": "relaunched", "request_id": str(receipt.get("request_id") or "")}
    detail = receipt if isinstance(receipt, Mapping) else {}
    return {
        **outcome, "state": "launch_refused",
        "error": str(detail.get("error") or "non_ok_receipt")[:_ERROR_LIMIT],
    }


def _lost_evidence(repo: Path, row: Mapping[str, Any]) -> dict[str, Any]:
    """Terminal evidence, with the attempt's partial delta so the retry keeps it."""
    request_id = str(row["request_id"])
    record = _supervisor_record(row)
    evidence: dict[str, Any] = {
        "request_id": request_id,
        "adapter_id": row.get("adapter_id"),
        "model": row.get("model"),
        "error": PROCESS_LOST_ERROR,
        "supervisor_state": str(record.get("state") or ""),
        "supervisor_pid": row.get("pid"),
        "supervisor_pid_start_ticks": row.get("pid_start_ticks"),
        "exit_code": None,
    }
    try:
        metadata = json.loads(Path(str(row["metadata_path"])).read_text(encoding="utf-8"))
        workspace = worker_workspace.WorkerWorkspace.from_metadata(metadata["workspace"])
    except (OSError, KeyError, TypeError, ValueError) as exc:
        return {**evidence, "attempt_delta": f"metadata_unreadable:{type(exc).__name__}"}
    delta, reason = terminal_attempt_delta.measure_retained_attempt_delta(
        repo, workspace, metadata, request_id
    )
    return {**(delta or {}), **evidence, "attempt_delta": reason or "measured"}


def _enqueue_lost_callback(repo: Path, task_id: str, request_id: str) -> None:
    """Wake the manager for a lost worker that stays blocked."""
    from . import callback_store

    card = task_store.get_task(repo, task_id) or {}
    _readiness, db_path = task_store._require_ready(repo)
    conn = task_store._connect(db_path)
    try:
        callback_store.init_db(conn)
        callback_store.enqueue_callback(
            conn,
            task_id,
            callback_store.read_origin_thread(conn, task_id)
            or str(card.get("origin_thread_id") or "").strip(),
            callback_store.resolve_callback_transition(stale_recovery.PROCESS_LOST_SUBSTATUS),
            provider=str(card.get("coordinator_provider") or "").strip().lower(),
            episode_id=str(card.get("claim_epoch") or 0),
            request_id=request_id,
        )
        conn.commit()
    finally:
        conn.close()


def mark_lost(
    observer: process_launcher.ProcessManager,
    row: Mapping[str, Any],
    *,
    dead_finalizer: bool = False,
) -> str:
    """Block the lost worker's card and settle its ledger row; ``""`` on success.

    Under the request lock a finalizer takes, after re-reading the row, so the
    two can never both settle one attempt. ``dead_finalizer`` (NF-2026-03387)
    settles a ``finalizing`` row whose finalizer died with a worker that never
    exited: the same process_lost record, delta and callback, never a second.
    """
    request_id, task_id = str(row["request_id"]), str(row["task_id"])
    runner = str(row.get("runner") or "")
    settles = (
        frozenset({"finalizing"}) if dead_finalizer
        else process_launcher.TAKEOVER_FINALIZATION_ROW_STATES
    )
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(observer._request_lock(request_id, blocking=False))
        except OSError as exc:
            return f"request_lock_busy:{type(exc).__name__}"
        events = observer._request_events(request_id)
        current = observer._latest_by_request().get(request_id) or {}
        if current.get("state") not in settles:
            return "attempt_already_settled"
        reason = _not_lost_reason(
            {**observer._event_identity(events), **current}, dead_finalizer=dead_finalizer
        )
        if reason:
            return reason
        card = task_store.get_task(observer.repo, task_id) or {}
        if (
            task_store.canonical_status(card) != "processing"
            or str(card.get("launch_request_id") or "") != request_id
        ):
            return "card_not_processing_this_request"
        evidence = _lost_evidence(observer.repo, row)
        ok, state = stale_recovery.mark_process_lost(
            observer.repo, task_id, runner=runner, request_id=request_id,
            claim_epoch=card.get("claim_epoch"), evidence=evidence,
        )
        if not ok:
            return state
        observer._append_event({
            **observer._event_identity(events),
            "request_id": request_id,
            "state": "worker_failed",
            "process_lost": True,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            **terminal_failure_classification.terminal_event_authority(
                state="worker_failed", exit_code=None, error=PROCESS_LOST_ERROR,
                reason=terminal_failure_classification.supervisor_incomplete_reason(
                    evidence["supervisor_state"], None
                ),
            ),
        })
    # Delivery re-checks the card, so a wake for a retried worker is dropped.
    _enqueue_lost_callback(observer.repo, task_id, request_id)
    return ""


def _retry_refusal(repo: Path, task_id: str) -> str:
    """Why the one automatic retry is not owed, else ``""``.

    Counted over the card's whole durable history under the reconciler's own
    actor, so neither a later restart nor the reconciler's scan adds a second.
    """
    from . import task_reconciler

    if core.repo_root().resolve() != repo:
        return "repository_not_selected"
    used = core.automatic_retries_since(
        task_id, actor=task_reconciler.OPERATIONAL_RETRY_ACTOR, since=""
    )
    if used:
        return "automatic_retry_already_spent"
    return "" if process_launcher.launch_gates_open() else "launch_gate_closed"


def _recover_worker(
    observer: process_launcher.ProcessManager, manager: Callable[[], Any], row: Mapping[str, Any]
) -> dict[str, Any]:
    from . import task_reconciler

    request_id, task_id = str(row["request_id"]), str(row.get("task_id") or "")
    outcome: dict[str, Any] = {"task_id": task_id, "lost_request_id": request_id}
    if not row.get("already_marked"):
        reason = mark_lost(observer, row)
        if reason:
            return {**outcome, "state": "not_marked", "reason": reason}
    substatus = stale_recovery.PROCESS_LOST_SUBSTATUS
    outcome["marked"] = substatus
    runner, topic = str(row.get("runner") or ""), str(row.get("topic") or "")
    launcher: Any = None
    try:
        launcher = manager()
        # NF-2026-03387: a worker that had already written its final result
        # needs no second paid run; the manager admits that case itself.
        finalization = launcher.retry_finalization(request_id, task_id)
    except Exception:  # noqa: BLE001 -- any refusal or failure keeps today's retry
        finalization = None
    if isinstance(finalization, Mapping) and (
        finalization.get("ok") is True or finalization.get("already_in_flight")
    ):
        return {**outcome, "state": "refinalized"}
    refusal = _retry_refusal(observer.repo, task_id)
    if not refusal:
        retry = core.retry_terminal_task(
            task_id, request_id, substatus, reason="restart_recovery:process_lost",
            topic=topic, automatic=True,
            provenance={
                "actor": task_reconciler.OPERATIONAL_RETRY_ACTOR,
                "retry_of": request_id, "failure_class": None,
            },
        )
        if not retry.get("ok"):
            refusal = str(retry.get("stderr") or retry.get("error") or "retry_refused")[:_ERROR_LIMIT]
        elif retry.get("idempotent"):
            # The reconciler's scan retried this episode first and launches it.
            refusal = "already_retried_elsewhere"
    if refusal:
        return {**outcome, "state": "marked_only", "reason": refusal}
    try:
        launcher = launcher if launcher is not None else manager()
        launch = task_reconciler._operational_launch(launcher, task_id, runner, topic, request_id)
    except Exception as exc:  # noqa: BLE001 -- the card must not stay silently pending
        launch = {"ok": False, "error": _error(exc)}
    if launch["ok"]:
        return {**outcome, "state": "relaunched", "request_id": launch["request_id"]}
    reblock = task_reconciler._reblock_unlaunched(
        launcher or observer, task_id, runner, topic, launch["error"]
    )
    return {**outcome, "state": "launch_failed", "error": launch["error"], "reblock": reblock}


def _act(
    observer: process_launcher.ProcessManager, lost: _Lost, manager: Callable[[], Any]
) -> dict[str, Any]:
    """Relaunch what the scan found, bounded per kind; one failure stops no other."""
    from . import task_reconciler

    capacity = task_reconciler.OPERATIONAL_RETRY_RELAUNCH_CAPACITY
    errors: list[str] = list(lost.errors)
    # Workers first, and every lost worker is marked before any launch: building
    # the real manager finalizes dead requests, and these must be marked before.
    lost_workers = [*lost.workers, *lost.marked]
    staged: list[tuple[bool, dict[str, Any]]] = []  # (recover?, row or outcome)
    for row in lost_workers[:capacity]:
        try:
            reason = "" if row.get("already_marked") else mark_lost(observer, row)
            if reason:
                staged.append((False, {
                    "task_id": str(row.get("task_id") or ""),
                    "lost_request_id": str(row["request_id"]),
                    "state": "not_marked", "reason": reason,
                }))
            else:
                staged.append((True, {**row, "already_marked": True}))
        except Exception as exc:  # noqa: BLE001 -- isolate one card, report it
            errors.append(f"worker:{row.get('task_id')}:{_error(exc)}")
    workers: list[dict[str, Any]] = []
    for recover, item in staged:
        if not recover:
            workers.append(item)
            continue
        try:
            workers.append(_recover_worker(observer, manager, item))
        except Exception as exc:  # noqa: BLE001 -- isolate one card, report it
            errors.append(f"worker:{item.get('task_id')}:{_error(exc)}")
    reviewers: list[dict[str, Any]] = []
    for row in lost.reviewers[:capacity]:
        try:
            reviewers.append(_relaunch_reviewer(manager(), row))
        except Exception as exc:  # noqa: BLE001 -- isolate one reviewer, report it
            errors.append(f"reviewer:{row.get('task_id')}:{_error(exc)}")
    errors += [
        f"{item['task_id']}:{item['error']}" for item in (*workers, *reviewers) if item.get("error")
    ]
    return {
        "schema_id": SCHEMA_ID,
        "ok": not errors,
        "state": "ran",
        "reviewers": reviewers,
        "workers": workers,
        "deferred": max(0, len(lost.reviewers) - capacity) + max(0, len(lost_workers) - capacity),
        "skipped": lost.skipped[:MAX_IDS],
        "skipped_count": len(lost.skipped),
        "errors": errors[:MAX_IDS],
    }


def mark_lost_workers(root: str | Path) -> dict[str, Any]:
    """Server startup, before the task reconciler: mark the lost workers only.

    The reconciler settles a dead worker as ``worker_failed`` within seconds of
    server start, long before a manager bootstraps. Marked here, the card gets
    its one retry from whichever comes first, the reconciler's operational scan
    or ``bootstrap_pass``; both spend the same budget. Never raises.
    """
    closed = _closed_gate()
    if closed is not None:
        return closed
    try:
        observer = _LedgerObserver(Path(root).resolve())
        lost = _Lost()
        if observer.process_log_path.is_file():
            _scan_workers(observer, observer._latest_by_request(), lost)
        marked: list[str] = []
        errors: list[str] = []
        for row in lost.workers:
            try:
                if not mark_lost(observer, row):
                    marked.append(str(row["task_id"]))
            except Exception as exc:  # noqa: BLE001 -- isolate one card, report it
                errors.append(f"worker:{row.get('task_id')}:{_error(exc)}")
        return {
            "schema_id": SCHEMA_ID, "ok": not errors, "state": "ran",
            "marked": marked, "errors": errors[:MAX_IDS],
        }
    except Exception as exc:  # noqa: BLE001 -- reported, never raised
        return _failed(exc)


def _live_manager(root: Path) -> process_launcher.ProcessManager:
    manager = process_launcher.default_manager()
    return manager if manager.repo == root else process_launcher.ProcessManager(repo=root)


def _failed(exc: BaseException) -> dict[str, Any]:
    return {"schema_id": SCHEMA_ID, "ok": False, "state": "error", "errors": [_error(exc)]}


def _closed_gate() -> dict[str, Any] | None:
    if core.writes_allowed():
        return None
    return {"schema_id": SCHEMA_ID, "ok": True, "state": "skipped", "reason": "writes_disabled"}


def run_recovery_pass(root: str | Path, *, manager: Any = None) -> dict[str, Any]:
    """One synchronous, idempotent pass. Never raises."""
    closed = _closed_gate()
    if closed is not None:
        return closed
    try:
        repo = Path(root).resolve()
        observer = _LedgerObserver(repo)
        return _act(
            observer, find_lost(observer),
            (lambda: manager) if manager is not None else (lambda: _live_manager(repo)),
        )
    except Exception as exc:  # noqa: BLE001 -- reported, never raised
        return _failed(exc)


_PASS_LOCK = threading.Lock()
# One running pass per repository, and the last result a caller did not wait for.
_RUNNING: dict[str, threading.Thread] = {}
_LAST: dict[str, dict[str, Any]] = {}


def bootstrap_pass(
    root: str | Path, *, manager: Any = None, wait_seconds: float = BOOTSTRAP_WAIT_SECONDS
) -> dict[str, Any]:
    """The pass for manager bootstrap: never raises, never waits for a launch.

    The scan runs here. Only when something was lost does one thread per
    repository relaunch it, and this call waits ``wait_seconds`` at most; a
    later bootstrap reports the finished result as ``last``.
    """
    closed = _closed_gate()
    if closed is not None:
        return closed
    try:
        repo = Path(root).resolve()
        key = str(repo)
        with _PASS_LOCK:
            running = _RUNNING.get(key)
            if running is not None and running.is_alive():
                return {"schema_id": SCHEMA_ID, "ok": True, "state": "running"}
            last = _LAST.pop(key, None)
            observer = _LedgerObserver(repo)
            lost = find_lost(observer)
            if not (lost.workers or lost.marked or lost.reviewers):
                reply = _act(observer, lost, lambda: manager)
                return {**reply, "last": last} if last else reply
            done: list[dict[str, Any]] = []

            def _run() -> None:
                try:
                    result = _act(
                        observer, lost,
                        (lambda: manager) if manager is not None else (lambda: _live_manager(repo)),
                    )
                except Exception as exc:  # noqa: BLE001 -- reported in the reply
                    result = _failed(exc)
                with _PASS_LOCK:
                    _RUNNING.pop(key, None)
                    _LAST[key] = result
                    while len(_LAST) > core._TASK_HYGIENE_REPOSITORY_LIMIT:
                        del _LAST[next(iter(_LAST))]
                done.append(result)

            # The retry gate reads the manager route from the caller's context.
            # Not a daemon: a reload between the retry and its launch would
            # strand the card pending, where nothing looks at it again. Started
            # through the helper because the non-daemon flag alone does not let
            # it finish: interpreter exit closes every thread pool first, and the
            # launch opens pools (NF-2026-03183).
            thread = threading.Thread(
                target=contextvars.copy_context().run, args=(_run,),
                name=f"aiworkhub-restart-recovery:{repo.name}", daemon=False,
            )
            _RUNNING[key] = thread
            start_work_thread(thread)
        thread.join(max(0.0, wait_seconds))
        if not done:
            return {
                "schema_id": SCHEMA_ID, "ok": True, "state": "running",
                "lost_workers": len(lost.workers), "lost_reviewers": len(lost.reviewers),
            }
        _LAST.pop(key, None)
        return done[0]
    except Exception as exc:  # noqa: BLE001 -- bootstrap must remain available
        return _failed(exc)


def _listing(ids: list[str]) -> dict[str, Any]:
    return {"count": len(ids), "ids": ids[:MAX_IDS], "truncated": len(ids) > MAX_IDS}


def _accept_jobs(root: Path) -> dict[str, Any]:
    base = root / accept_job.JOB_ROOT
    ids = []
    for directory in sorted(base.iterdir()) if base.is_dir() else []:
        if host_validation_stage.running_marker_live(directory):
            record = host_validation_stage._read_json(directory / accept_job.JOB_FILE) or {}
            ids.append(str(record.get("accept_job_id") or directory.name))
    return _listing(ids)


def _accepts_in_flight(observer: _LedgerObserver) -> dict[str, Any]:
    # Every accept_review call writes one marker: the automatic lane and the
    # blocking call alike. Markers are named *.json; events.jsonl and .lock are
    # bookkeeping and never match. A holder proven dead is not listed; an
    # unreadable marker is named by its stem, because unknown is never safe.
    base = Path(observer.process_dir) / process_launcher_accept_review._ACCEPT_IN_FLIGHT_DIRNAME
    try:
        entries = sorted(base.iterdir())
    except FileNotFoundError:
        entries = []
    ids: list[str] = []
    for path in entries:
        if path.suffix != ".json":
            continue
        state, marker = process_launcher_accept_review._read_accept_marker(path)
        if state == "absent":
            continue
        if state != "present":
            ids.append(path.stem)
            continue
        with process_launcher_accept_review._ACCEPT_IN_FLIGHT_GUARD:
            held_here = path.stem in process_launcher_accept_review._ACCEPT_IN_FLIGHT_HELD
        holder = process_launcher_accept_review._accept_marker_holder(
            marker, held_here=held_here
        )
        if holder != "dead":
            ids.append(str(marker.get("task_id") or path.stem))
    return _listing(ids)


def _finalizing(row: Mapping[str, Any]) -> bool:
    # The supervisor status is read only for a row that can be pending
    # finalization: the ledger holds thousands of finished requests. The
    # judgment itself is process_launcher.finalizer_liveness, as in
    # ProcessManager._liveness_snapshot.
    state = row.get("state")
    if (
        state not in process_launcher.FINALIZATION_PENDING_STATES
        and state not in process_launcher.TAKEOVER_FINALIZATION_ROW_STATES
    ):
        return False
    raw = row.get("supervisor_status_path")
    if not raw:
        return False
    status = process_launcher.read_supervisor_status(Path(str(raw)))
    return bool(process_launcher.finalizer_liveness(row, status))


def _worker_running(row: Mapping[str, Any]) -> bool:
    if (
        row.get("topic") == _REVIEWER_TOPIC
        or row.get("state") not in process_launcher.ACTIVE_PROCESS_STATES
    ):
        return False
    verdict = _event_verdict(row)
    if verdict is None:  # reserved, no process recorded yet
        return process_launcher._reservation_deadline_is_live(
            row.get("reservation_expires_at_epoch")
        )
    return verdict is not _Verdict.MISMATCH


def _host_jobs(root: Path) -> dict[str, Any]:
    # Every record, not the newest page: an old job may still be running. An
    # unreadable record has no state and is listed: unknown is never "safe".
    return _listing([
        job_id for mtime, job_id in host_job._job_records(root)
        if host_job._list_row(root, job_id, mtime)["state"] not in host_job.TERMINAL_STATES
    ])


def safe_to_reload(root: str | Path) -> dict[str, Any]:
    """Read-only: what a restart would kill now, by section. Never raises.

    ``safe`` is true only when every section was read and is empty; a section
    that cannot be read carries its error and ``count: null``.
    """
    repo = Path(root).resolve()
    ledger: dict[str, Mapping[str, Any]] | None = None
    observer: _LedgerObserver | None = None

    def _ledger_observer() -> _LedgerObserver:
        nonlocal observer
        if observer is None:
            observer = _LedgerObserver(repo)
        return observer

    def _rows(wanted: Callable[[_LedgerObserver, Mapping[str, Any]], bool]) -> dict[str, Any]:
        nonlocal ledger
        reader = _ledger_observer()
        if ledger is None:
            ledger = (
                dict(reader._latest_by_request()) if reader.process_log_path.is_file() else {}
            )
        return _listing([rid for rid, row in ledger.items() if wanted(reader, row)])

    readers: dict[str, Callable[[], dict[str, Any]]] = {
        "accept_jobs": lambda: _accept_jobs(repo),
        "accepts_in_flight": lambda: _accepts_in_flight(_ledger_observer()),
        "workers": lambda: _rows(lambda _reader, row: _worker_running(row)),
        "finalizations": lambda: _rows(lambda _reader, row: _finalizing(row)),
        "reviewers": lambda: _rows(
            lambda reader, row: row.get("topic") == _REVIEWER_TOPIC
            and reader._reviewer_event_live(row)
        ),
        "host_jobs": lambda: _host_jobs(repo),
    }
    sections: dict[str, dict[str, Any]] = {}
    for name, read in readers.items():
        try:
            sections[name] = read()
        except Exception as exc:  # noqa: BLE001 -- unreadable is named, never "safe"
            sections[name] = {"count": None, "ids": [], "truncated": False, "error": _error(exc)}
    return {
        "schema_id": RELOAD_SCHEMA_ID,
        "safe": all(section["count"] == 0 for section in sections.values()),
        **sections,
    }
