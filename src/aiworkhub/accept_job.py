"""Opt-in detached accept job (NF-2026-02739).

``aiworkhub_agent_accept_review(..., detach=true)`` must not hold the
manager's tool call for the whole validation. It starts -- or reports -- ONE
accept job per exact (request_id, task_id) and answers at once with
``{accept_job_id, state: "validating" | "done", outcome?}``. The job runs the
unchanged synchronous accept (``detach=false``); its final reply is stored as
one JSON result and announced through ``callback_store.enqueue_callback``
(``core.enqueue_decision_wake``), so the manager's callback wake fires.

The job reuses the host validation stage's machinery (NF-2026-02240,
NF-2026-02666) instead of a new one: the exclusive running marker
(``claim_running``/``release_running``: O_CREAT|O_EXCL, judged by its pid),
one ``result.json`` per job directory, and the never-completed bound
(``_never_completed_refusal``): a marker whose process died before the result
counts as one failed attempt, and after ``MAX_STAGE_ATTEMPTS`` of them the call
is refused by name (``accept_job_never_completed``) instead of re-started.

Unlike the host stage the job runs on a thread of the server process, never in
a detached child: the accept is write-gated on the manager route, which is
proven by this MCP server being the direct child of the manager session
(``core._claude_manager_identity``), and it serializes on the server's
in-process accept locks (NF-2026-02659, NF-2026-02661). A detached child would
fail the first and escape the second. The marker therefore names the server
pid: the server dying mid-accept is the dead-runner case the bound counts.

Refusals that need no validation -- unknown request, a request of another
task, a card not in review (already accepted included), a candidate that is
not ``review_ready`` without a correction -- a hand promotion and a call with
inline ``reviewer_reports`` are answered synchronously by the unchanged accept,
even with ``detach=true``.

A stored successful receipt answers every later call. A stored refusal is
handed back once -- also to a call of other parameters, then with
``parameters_match: false`` (NF-2026-02941) -- and then set aside, so the next
call is a fresh attempt; a call with other parameters while a job validates is
refused by name.

The call itself is stored beside ``job.json`` as ``params.json``, the canonical
JSON its digest names, so ``restart_accept`` (NF-2026-02827) starts a refused
job again by its id, without the parameters being sent again.

``job.json`` also names the owning server process (pid plus start ticks), so a
reused pid is never taken for a running job. ``recover_orphaned_jobs``
(NF-2026-02831), called by the manager bootstrap, restarts every job whose owner
is gone, after undoing the manager correction the kill interrupted. The undo is
part of the one start path (``restore_before_start``, NF-2026-03012), so a
re-sent call and a restart by id run it too. A dead job
whose card left review is not restarted: it gets a terminal ``not_in_review``
result (NF-2026-02895). ``job_in_flight`` says which jobs are still unfinished.

While the accept runs, a daemon heartbeat rewrites ``job.json``'s ``updated_at``
and ``progress`` (``stage``, ``stage_started_at``, ``elapsed_s``; the stage is the
NF-2026-02795 phase) every ``ACCEPT_JOB_HEARTBEAT_S`` (NF-2026-02994), so a slow
stage no longer looks dead; a running record whose heartbeat is older than
``ACCEPT_JOB_STALL_S`` reads as ``stalled`` with its last stage. Reporting only:
recovery and the lock reap still judge the owner process.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
import threading
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PureWindowsPath
from typing import Any

from . import host_validation_stage as hvs
from . import platform_io, process_identity
from .work_threads import start_work_thread

SCHEMA_ID = "aiworkhub.accept_job.v1"
RESULT_SCHEMA_ID = "aiworkhub.accept_job_result.v1"
JOB_SCHEMA_ID = "aiworkhub.accept_job_start.v1"
JOB_ROOT = Path(".aiworkhub") / "runtime" / "accept_jobs"
JOB_FILE = "job.json"
PARAMS_FILE = "params.json"
CALLBACK_FILE = "callback.json"
JOB_ID_PREFIX = "aj-"
JOB_ID_HEX_CHARS = 24
STATE_VALIDATING = "validating"
STATE_DONE = "done"
STATE_FAILED = "failed"
NEVER_COMPLETED_REFUSAL = "accept_job_never_completed"
PARAMETERS_DIFFER_REFUSAL = "accept_job_parameters_differ"
RAISED_REFUSAL = "accept_job_raised"
OUTCOME_NOT_OBJECT = "accept_job_outcome_not_object"
RESULT_UNREADABLE = "accept_job_result_unreadable"
# NF-2026-02827: the refusals of a restart by job id.
ID_UNKNOWN_REFUSAL = "accept_job_id_unknown"
RESTART_MISMATCH_REFUSAL = "accept_job_restart_request_mismatch"
RESTART_CONFLICT_REFUSAL = "accept_job_restart_params_conflict"
PARAMS_NOT_STORED_REFUSAL = "accept_job_params_not_stored"
PARAMS_DIGEST_REFUSAL = "accept_job_params_digest_mismatch"
PARAMS_UNREADABLE_REFUSAL = "accept_job_params_unreadable"
# NF-2026-02831: why the bootstrap recovery pass did not restart an unfinished job.
RECOVERY_OWNER_ALIVE = "owner_alive"
RECOVERY_UNBOUND = "accept_job_record_not_of_this_run"
RECOVERY_NOT_IN_REVIEW = "answered_without_validation"
RECOVERY_RESTORE_REFUSED = "correction_restore_refused"
RECOVERY_NOT_STARTED = "accept_job_not_started"
RECOVERY_RAISED = "accept_job_recovery_raised"
# NF-2026-02895: the terminal outcome of a dead job whose card left review, the
# name ``hvs._archive_superseded_result`` gives a set-aside result, and the age
# past which a lock with no live owner is released.
OUTCOME_NOT_IN_REVIEW = "not_in_review"
SUPERSEDED_RESULT_GLOB = "result.superseded.*.json"
ACCEPT_LOCK_TTL_SECONDS = 15 * 60
# NF-2026-02994: how often a running job rewrites its record's ``updated_at`` and
# ``progress``, the heartbeat age past which a running record reads as stalled,
# and the stage of a job whose accept has reported no phase yet.
ACCEPT_JOB_HEARTBEAT_S = 30.0
ACCEPT_JOB_STALL_S = 120.0
STAGE_UNREPORTED = "unreported"
# NF-2026-03332: the stage of a job whose accept was seen with a phase and whose
# marker is gone: the accept has decided, only follow-up steps still run.
STAGE_FINISHING = "finishing"
# NF-2026-03401: the stage while ``wait_out_host_pending`` sleeps between two polls of
# the host stage: no marker stands, yet the accept has not decided.
STAGE_WAITING_HOST = "waiting_host_stage"
MAX_ERROR_CHARS = 200
MAX_TRACEBACK_TAIL_CHARS = 2048
RETRY_HINT = (
    "retry_safe: call aiworkhub_agent_accept_review again with identical parameters;"
    " the failed attempt is set aside and the accept runs afresh"
)
# The callback class of the outcome wake. ``task_fsm.TERMINAL_CALLBACK_CLASSES``
# has no accept-outcome class; ``review_ready`` is the class a card in review
# already wakes its manager with, and the job-scoped episode keeps this wake
# apart from -- never deduplicated against -- the card's own review wake.
CALLBACK_TRANSITION = "review_ready"
VALIDATING_HINT = (
    "the accept validates in the background: end the turn or do other work, do not send this"
    " call again to poll. Its outcome arrives with the callback wake (members[].accept_outcome);"
    " aiworkhub_agent_task_status of this request reads it any time (accept_job)"
)
# NF-2026-03332: the text of a job whose accept released its marker. It names no
# outcome -- a refused accept releases its marker too.
FINISHING_HINT = (
    "the accept has decided and only its follow-up steps (callbacks, commit, dependents) still"
    " run: end the turn or do other work, do not send this call again. The outcome arrives with"
    " the callback wake (members[].accept_outcome); aiworkhub_agent_task_status of this request"
    " reads it any time (accept_job)"
)
# NF-2026-03021: a restart replays a stored refusal only while it depends on the
# candidate and canonical bytes alone and those are unchanged. A named subset of
# ``promotion_conflict_detail.PRE_WRITE_CONFLICT_PREFIXES``: every other refusal
# re-runs the full accept.
REPLAYABLE_REFUSAL_PREFIXES: tuple[str, ...] = ("parent_changed_since_launch:",)
SUPERSEDED_KEY = "superseded_refusal"
DECLINED_UNMAPPED = "unmapped_refusal"
DECLINED_CANDIDATE_UNKNOWN = "candidate_unknown"
DECLINED_PARAMETERS = "parameters_differ"
DECLINED_PATH_UNSAFE = "path_unsafe"
DECLINED_NOT_EVALUATED = "not_evaluated"
REPLAY_HINT = (
    "the stored refusal is replayed, no validation ran: the candidate and the canonical"
    " bytes of the conflicting paths are unchanged; change one of them, then restart again"
)
# NF-2026-02941: a stored refusal answers a call of other parameters once.
STORED_PARAMETERS_DIFFER_HINT = (
    "this stored refusal answered a job started with other parameters"
    " (stored_parameters_digest); it is now set aside -- call again to start a"
    " fresh accept with this call's parameters"
)

Runner = Callable[[], Any]

# NF-2026-02825: true only while ``run_job`` runs a detached accept -- on the
# job's own thread, in its copied context -- so the accept waits for its card
# lock and the canonical-tree section without the tool's ``accept_busy`` bound
# (no caller waits on the reply; discarding the finished validation after 60 s
# wasted it). Never a tool parameter: the public schema cannot select it.
_IN_DETACHED_JOB: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "aiworkhub_accept_job_detached", default=False
)


def in_detached_job() -> bool:
    """Whether the current context is a detached accept job's run."""
    return _IN_DETACHED_JOB.get()


def job_key(request_id: str, task_id: str) -> str:
    """The job directory name: the accept in-flight marker's own key."""
    from .process_launcher_accept_review import _accept_in_flight_key

    return _accept_in_flight_key(str(task_id), str(request_id))


def job_id(request_id: str, task_id: str) -> str:
    return JOB_ID_PREFIX + job_key(request_id, task_id)[:JOB_ID_HEX_CHARS]


def job_dir(repo_root: str | Path, request_id: str, task_id: str) -> Path:
    return Path(repo_root) / JOB_ROOT / job_key(request_id, task_id)


def _canonical_call(call: Mapping[str, Any]) -> bytes:
    """The accept parameters' canonical JSON: what is stored and what is digested."""
    canonical = json.dumps(
        dict(call), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return canonical.encode("utf-8")


def parameters_digest(call: Mapping[str, Any]) -> str:
    """sha256 of the accept parameters' canonical JSON; the job's identity."""
    return hashlib.sha256(_canonical_call(call)).hexdigest()


def answers_without_validation(
    manager: Any, request_id: str, task_id: str, call: Mapping[str, Any]
) -> bool:
    """Whether the synchronous accept answers this call without validating.

    A cheap read-only routing predicate over the facts the accept itself checks
    first; the answer (the refusal, or the already-accepted receipt) always
    comes from that unchanged accept. An input that cannot be read routes to
    it too, and it names the refusal.
    """
    if call.get("hand_promotion") is not None or call.get("reviewer_reports"):
        return True
    from . import process_launcher as pl

    try:
        events = manager._request_events(request_id)
        if not events or str(events[-1].get("task_id") or "") != task_id:
            return True
        card = pl._parse_card(manager._show_task(task_id), task_id)
        if pl._canonical_task_status(card) != "review":
            return True
        terminal = card.get("terminal_review") or {}
        substatus = str(terminal.get("substatus") or "") if isinstance(terminal, Mapping) else ""
    except Exception:  # noqa: BLE001 -- the accept itself names this refusal
        return True
    if substatus == "review_ready":
        return False
    return not (substatus == "validation_failed" and call.get("manager_correction") is not None)


APPROVAL_MISSING_REFUSAL = "explicit_human_approval_missing"


def high_risk_approval_refusal(
    repo_root: str | Path,
    manager: Any,
    request_id: str,
    task_id: str,
    call: Mapping[str, Any],
) -> dict[str, Any] | None:
    """The accept's own ``explicit_human_approval_missing`` refusal, or ``None``.

    NF-2026-02852. The tier is the one the accept starts from (the finalizer's
    measured tier, raised by a requested one, ``effective_requested_risk_tier``);
    the accept only ever raises it, so a high/critical tier here is high/critical
    there. The approval is the accept's one predicate over the same inputs: no
    owner approval exists on this route, the manager's ``confirm_high_risk``
    counts only while the canonical repository policy does not require an owner.
    A call that confirms is never refused here, and anything that cannot be read
    returns ``None``: the job then runs the unchanged accept, which names it.
    Only this one refusal is predicted; a reviewer blocker the accept would name
    first still comes from the accept when the call confirms.
    """
    if call.get("confirm_high_risk"):
        return None
    from . import process_launcher as pl
    from . import process_launcher_accept_review as par
    from . import quality_evidence as qe

    try:
        card = pl._parse_card(manager._show_task(task_id), task_id)
        tier = par.effective_requested_risk_tier(card, call.get("requested_risk_tier"))
        profile = qe.resolve_risk_profile(tier)
        if not profile.get("explicit_human_approval_required"):
            return None
        if qe.high_risk_approval_satisfied(
            explicit_human_approval=False,
            manager_high_risk_confirmed=False,
            repository_requires_explicit_human_approval=(
                qe.repository_requires_explicit_human_approval(
                    getattr(manager, "repo", repo_root)
                )
            ),
        ):
            return None
    except Exception:  # noqa: BLE001 -- the accept itself names this refusal
        return None
    blocker = par._blocker(APPROVAL_MISSING_REFUSAL)
    return {
        "ok": False,
        "error": str(blocker["error"]),
        "request_id": request_id,
        "task_id": task_id,
        "accept_blockers": [blocker],
        "effective_risk_tier": str(profile["effective_tier"]),
        "requested_risk_tier": tier,
        "combined_tree_materialized": False,
        par.ACCEPT_PHASE_SECONDS_KEY: {},
    }


def _reply(
    job: str,
    state: str,
    request_id: str,
    task_id: str,
    outcome: Mapping[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    reply: dict[str, Any] = {
        "ok": True if outcome is None else bool(outcome.get("ok")),
        "schema_id": SCHEMA_ID,
        "accept_job_id": job,
        "state": state,
        "request_id": request_id,
        "task_id": task_id,
    }
    if outcome is not None:
        reply["outcome"] = dict(outcome)
    reply.update(extra)
    return reply


def _validating(
    directory: Path,
    job: str,
    request_id: str,
    task_id: str,
    digest: str | None,
    in_flight: Callable[[], dict[str, Any] | None],
) -> dict[str, Any]:
    """The running job's reply; ``digest=None`` (a read) compares no parameters.

    NF-2026-02994: it carries the record's heartbeat ``progress`` and names a
    heartbeat older than ``ACCEPT_JOB_STALL_S`` as ``stalled`` (``heartbeat_view``).
    """
    record = hvs._read_json(directory / JOB_FILE) or {}
    view = heartbeat_view(record)
    reply = _reply(
        job, STATE_VALIDATING, request_id, task_id,
        started_at=record.get("started_at"), hint=VALIDATING_HINT, **view,
    )
    running = record.get("parameters_digest")
    if digest is not None and isinstance(running, str) and running != digest:
        return {**reply, "ok": False, "error": PARAMETERS_DIFFER_REFUSAL}
    marker = in_flight()
    phase = _accept_phase(marker)
    # NF-2026-03332: a marker present now wins; only a run whose heartbeat saw a
    # phase and now finds no marker reads as finishing.
    stage = view["progress"].get("stage")
    if not isinstance(marker, Mapping) and stage == STAGE_FINISHING:
        return {**reply, **phase, "phase": STAGE_FINISHING, "hint": FINISHING_HINT}
    # NF-2026-03401: between two host-stage polls the accept has decided nothing yet.
    if not isinstance(marker, Mapping) and stage == STAGE_WAITING_HOST:
        return {**reply, **phase, "phase": STAGE_WAITING_HOST}
    return {**reply, **phase}


def _accept_phase(marker_reply: Mapping[str, Any] | None) -> dict[str, Any]:
    """The phase and ages of the in-flight accept marker, read from the probe.

    The probe is the existing ``accept_in_progress`` shape (NF-2026-02263); no
    marker -- or none yet, before the job's accept has written it -- reads as
    phase ``unreported``, never as a pass or a guessed phase.
    """
    source = marker_reply if isinstance(marker_reply, Mapping) else {}
    return {
        "phase": source.get("phase") or "unreported",
        "updated_at": source.get("updated_at"),
        "age_seconds": source.get("age_seconds"),
        "updated_age_seconds": source.get("updated_age_seconds"),
    }


def _stored_outcome(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The outcome of a readable stored result; None when the result is unreadable."""
    outcome = record.get("outcome")
    if record.get("schema_id") != RESULT_SCHEMA_ID or not isinstance(outcome, dict):
        return None
    return outcome


def _unreadable_reply(
    job: str, request_id: str, task_id: str, record: Mapping[str, Any]
) -> dict[str, Any]:
    """The named failure of an unreadable stored result; never a pass."""
    return {
        **_reply(job, STATE_FAILED, request_id, task_id),
        "ok": False,
        "error": f"{RESULT_UNREADABLE}:{record.get('reason') or 'schema'}"[:MAX_ERROR_CHARS],
    }


def _stored_answer(
    directory: Path, job: str, request_id: str, task_id: str, digest: str
) -> dict[str, Any] | None:
    """The answer a stored result gives this call, or None to go on.

    A successful receipt answers every call. A stored refusal is handed back
    once and set aside, whatever the parameters: under other parameters
    (NF-2026-02941) it carries ``parameters_match: false`` and the stored
    ``stored_parameters_digest``, so a poll without a correction never loses
    the correction run's answer, and the following call starts afresh. An
    unreadable result is never a pass: it is set aside and named, and the next
    call starts afresh.
    """
    record = hvs._read_json(directory / hvs.RESULT_FILE)
    if record is None:
        return None
    outcome = _stored_outcome(record)
    if outcome is None:
        hvs._archive_superseded_result(directory)
        return _unreadable_reply(job, request_id, task_id, record)
    same = record.get("parameters_digest") == digest
    callback = hvs._read_json(directory / CALLBACK_FILE)
    if outcome.get("ok"):
        return _reply(
            job, STATE_DONE, request_id, task_id, outcome,
            parameters_match=same, finished_at=record.get("finished_at"), callback=callback,
        )
    hvs._archive_superseded_result(directory)
    differ: dict[str, Any] = {}
    if not same:
        differ = {
            "parameters_match": False,
            "stored_parameters_digest": record.get("parameters_digest"),
            "hint": STORED_PARAMETERS_DIFFER_HINT,
        }
    return _reply(
        job, STATE_DONE, request_id, task_id, outcome,
        consumed=True, finished_at=record.get("finished_at"), callback=callback, **differ,
    )


def peek(
    repo_root: str | Path,
    request_id: str,
    task_id: str,
    in_flight: Callable[[], dict[str, Any] | None],
) -> dict[str, Any] | None:
    """Read-only view of the accept job of (request_id, task_id), or None.

    NF-2026-02818: the state and outcome of a detached accept, readable by the
    request/task alone. Nothing is consumed, archived or started here: a stored
    refusal is shown as stored (no ``consumed`` flag) and a later identical
    accept call still receives it once. A running job reads as ``validating``
    with the phase of the in-flight probe and no parameters comparison; an
    unreadable result reads as ``failed`` by name, never as a pass. None when
    there is no job directory, or no stored result and no live runner.
    """
    request_id = str(request_id)
    task_id = str(task_id)
    directory = job_dir(repo_root, request_id, task_id)
    if not directory.is_dir():
        return None
    job = job_id(request_id, task_id)
    record = hvs._read_json(directory / hvs.RESULT_FILE)
    if record is not None:
        outcome = _stored_outcome(record)
        if outcome is None:
            return _unreadable_reply(job, request_id, task_id, record)
        return _reply(
            job, STATE_DONE, request_id, task_id, outcome,
            finished_at=record.get("finished_at"),
            callback=hvs._read_json(directory / CALLBACK_FILE),
        )
    if _job_running(directory):
        return _validating(directory, job, request_id, task_id, None, in_flight)
    return None


def _marker_owner(directory: Path) -> dict[str, Any] | None:
    """The process that holds the running marker; None when no job record is its own.

    A job started before NF-2026-02831 recorded no owner: the marker's own pid
    stands in, whose reuse then cannot be told, so it reads as alive.
    """
    marker = hvs._read_json(directory / hvs.RUNNING_FILE) or {}
    record = hvs._read_json(directory / JOB_FILE) or {}
    if not marker.get("token") or marker.get("token") != record.get("token"):
        return None
    owner = record.get("owner")
    return dict(owner) if isinstance(owner, Mapping) else {"pid": marker.get("pid")}


def _owner_gone(owner: Mapping[str, Any]) -> bool:
    """Only a process proven gone: no such pid, or another process wearing it."""
    pid = owner.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    return not platform_io.process_is_alive(pid) or process_identity._process_proven_dead(
        pid, owner.get("pid_start_ticks")
    )


def _job_running(directory: Path) -> bool:
    """Whether a live process runs the job; a reused pid is not its owner."""
    if not hvs.running_marker_live(directory):
        return False
    owner = _marker_owner(directory)
    return owner is None or not _owner_gone(owner)


def job_in_flight(directory: Path) -> bool:
    """Whether the accept job of ``directory`` is in flight (NF-2026-02895).

    The one predicate of the compaction brief and the recovery sweep. A stored
    result is terminal, and so is a superseded one (a refusal set aside) --
    unless a running marker stands: a restart archives the old result and may
    then be killed. Only reads.
    """
    if not (directory / JOB_FILE).is_file() or (directory / hvs.RESULT_FILE).exists():
        return False
    if (directory / hvs.RUNNING_FILE).exists():
        return True
    return not any(directory.glob(SUPERSEDED_RESULT_GLOB))


# NF-2026-02634: the refusal a reject gets while a detached accept is in flight.
ACCEPT_IN_PROGRESS_REFUSAL = "accept_in_progress"
ACCEPT_IN_PROGRESS_HINT = (
    "a detached accept job validates this card's review; reject after its outcome"
    " arrives with the callback wake (members[].accept_outcome)"
)


def card_state(card: Mapping[str, Any]) -> dict[str, Any]:
    """The card's status, terminal substatus and claim_epoch, as refusals name them.

    The one definition shared by the accept's not-review-ready refusal and the
    reject's ``accept_in_progress`` refusal. A field that cannot be read is
    ``""`` (``0`` for the epoch), never a guessed value.
    """
    from . import process_launcher as pl

    try:
        status = str(pl._canonical_task_status(dict(card)) or "")
    except Exception:  # noqa: BLE001 -- an unreadable status is named empty
        status = ""
    terminal = card.get("terminal_review")
    substatus = str(terminal.get("substatus") or "") if isinstance(terminal, Mapping) else ""
    return {
        "status": status,
        "substatus": substatus,
        "claim_epoch": str(card.get("claim_epoch") or 0),
    }


def card_state_text(card: Mapping[str, Any]) -> str:
    """``status=<s>:substatus=<s>:claim_epoch=<n>`` for a refusal's text."""
    state = card_state(card)
    return f"status={state['status']}:substatus={state['substatus']}:claim_epoch={state['claim_epoch']}"


UNKNOWN_REQUEST_ID = "unknown"


def _in_flight_request_ids(repo_root: str | Path, task_id: str, request_id: str) -> list[str]:
    """The request ids whose accept job of ``task_id`` is in flight (durable read).

    A known ``request_id``'s job directory is always read, and the job records of
    the repository are scanned for the task as well, so a live job of the task
    under another request id is found. A job directory that is in flight but
    whose record is unreadable, corrupt or without a ``task_id`` cannot be proven
    to belong to another task: it counts as in flight under ``"unknown"`` (fails
    closed). Only reads.
    """
    found: list[str] = []
    if request_id and job_in_flight(job_dir(repo_root, request_id, task_id)):
        found.append(request_id)
    for job_file in sorted((Path(repo_root) / JOB_ROOT).glob(f"*/{JOB_FILE}")):
        if not job_in_flight(job_file.parent):
            continue
        record = hvs._read_json(job_file)
        owner = record.get("task_id") if isinstance(record, dict) else None
        if isinstance(owner, str) and owner and owner != task_id:
            continue
        found_id = str(record.get("request_id") or "") if isinstance(record, dict) and owner else ""
        found_id = found_id or UNKNOWN_REQUEST_ID
        if found_id not in found:
            found.append(found_id)
    return found


def reject_refusal(
    repo_root: str | Path, card: Mapping[str, Any], task_id: str, request_id: str
) -> dict[str, Any] | None:
    """``accept_in_progress:<request_id>`` while a detached accept job of the card runs.

    NF-2026-02634. Judged from the job directory (``job_in_flight``), so it holds
    across server processes, unlike the in-process registry of the lifecycle
    guard. The refusal names the card's status, substatus and claim_epoch.
    """
    in_flight = _in_flight_request_ids(repo_root, str(task_id), str(request_id or ""))
    if in_detached_job():
        # NF-2026-03309: the job itself returns the card its own accept refused.
        in_flight = [running for running in in_flight if running != request_id]
    if not in_flight:
        return None
    running = in_flight[0]
    state = card_state(card)
    return {
        "ok": False,
        "error": f"{ACCEPT_IN_PROGRESS_REFUSAL}:{running}",
        "request_id": running,
        "task_id": task_id,
        "accept_job_id": job_id(running, str(task_id)),
        "card_state": state,
        "hint": f"{ACCEPT_IN_PROGRESS_HINT} ({card_state_text(card)})",
    }


def _claim(directory: Path) -> str | None:
    """Claim the running marker, also from a dead owner whose pid was reused."""
    owner = _marker_owner(directory)
    if owner is None or not _owner_gone(owner) or not hvs.running_marker_live(directory):
        return hvs.claim_running(directory)
    # Judged again under the marker lock, so a claim made meanwhile stays live.
    return hvs.claim_running(directory, is_alive=lambda _pid: _job_running(directory))


def _refusal_stored(directory: Path) -> bool:
    """Whether a readable refusal is stored; never true for an unreadable result."""
    record = hvs._read_json(directory / hvs.RESULT_FILE)
    outcome = None if record is None else _stored_outcome(record)
    return outcome is not None and not outcome.get("ok")


def _replay_workspace(manager: Any, request_id: str, task_id: str) -> Any | None:
    """The candidate workspace the accept promotes from, or None when it is unknown.

    Resolved as the accept resolves it: the card's ``terminal_review`` evidence.
    Anything that cannot be read is None, which the caller re-runs.
    """
    from . import process_launcher as pl

    try:
        card = pl._parse_card(manager._show_task(task_id), task_id)
        terminal = card.get("terminal_review")
        evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
        meta = evidence.get("workspace") if isinstance(evidence, Mapping) else None
        if not isinstance(meta, dict):
            return None
        workspace = pl.WorkerWorkspace.from_metadata(meta)
        return workspace if workspace.request_id == request_id else None
    except Exception:  # noqa: BLE001 -- an unreadable candidate is re-run, never replayed
        return None


def _stored_conflicts(outcome: Mapping[str, Any]) -> list[dict[str, str]] | None:
    """The conflict entries of a stored refusal that depends on bytes alone, else None.

    The stored error text is parsed again with the owner's parser; an error that
    is not a full match, is truncated, or has another prefix is not mapped.
    """
    from .promotion_conflict_detail import conflict_entries

    error = outcome.get("error")
    if outcome.get("error_class") != "promotion_conflict" or not isinstance(error, str):
        return None
    if not error.startswith(REPLAYABLE_REFUSAL_PREFIXES):
        return None
    parsed = conflict_entries([error])
    entries = parsed["promotion_conflicts"]
    if not entries or parsed["promotion_conflicts_truncated"]:
        return None
    return list(entries)


def _relative_path_unsafe(relative: str) -> bool:
    """Whether a stored path could leave the root it is joined to."""
    windows = PureWindowsPath(relative)
    return (
        not relative
        or os.path.isabs(relative)
        or bool(windows.drive or windows.root)
        or ".." in windows.parts
    )


def _replay_decline(
    manager: Any, request_id: str, task_id: str, outcome: Mapping[str, Any]
) -> str | None:
    """None when the stored refusal's inputs are unchanged; else why it is re-run.

    The inputs are the candidate bytes and the canonical bytes of each
    conflicting path, hashed as the promotion hashes them
    (``_hash_path`` / ``hash_token``). Unknown or unreadable means re-run.
    """
    entries = _stored_conflicts(outcome)
    if entries is None:
        return DECLINED_UNMAPPED
    workspace = _replay_workspace(manager, request_id, task_id)
    if workspace is None:
        return DECLINED_CANDIDATE_UNKNOWN
    from .promotion_conflict_detail import hash_token
    from .worker_workspace import _hash_path

    for entry in entries:
        relative = entry["path"]
        if _relative_path_unsafe(relative):
            return f"{DECLINED_PATH_UNSAFE}:{relative}"
        for side, root, key in (
            ("canonical", workspace.repo, "observed_sha256"),
            ("candidate", workspace.path, "candidate_sha256"),
        ):
            try:
                current = hash_token(_hash_path(Path(root) / relative))
            except Exception:  # noqa: BLE001 -- an unreadable input is a changed input
                return f"{side}_unreadable:{relative}"
            if current != entry[key]:
                return f"{side}_changed:{relative}"
    return None


def _replay_refusal(
    directory: Path, manager: Any, job: str, request_id: str, task_id: str, digest: str
) -> tuple[dict[str, Any] | None, str | None]:
    """``(reply, None)`` to replay the stored refusal, else ``(None, why_not)``.

    Reads only. ``why_not`` is None when no refusal is stored.
    """
    record = hvs._read_json(directory / hvs.RESULT_FILE)
    outcome = None if record is None else _stored_outcome(record)
    if record is None or outcome is None or outcome.get("ok"):
        return None, None
    if record.get("parameters_digest") != digest:
        return None, DECLINED_PARAMETERS
    declined = _replay_decline(manager, request_id, task_id, outcome)
    if declined is not None:
        return None, declined
    reply = _reply(
        job, STATE_DONE, request_id, task_id, outcome,
        replayed=True, finished_at=record.get("finished_at"),
        callback=hvs._read_json(directory / CALLBACK_FILE), hint=REPLAY_HINT,
    )
    return reply, None


def _set_aside_refusal(directory: Path, declined: str | None) -> dict[str, Any]:
    """Archive the stored refusal and describe it for the restart's reply."""
    record = hvs._read_json(directory / hvs.RESULT_FILE) or {}
    outcome = _stored_outcome(record) or {}
    archived = hvs._archive_superseded_result(directory)
    return {
        "error": str(outcome.get("error") or "")[:MAX_ERROR_CHARS],
        "error_class": outcome.get("error_class"),
        "finished_at": record.get("finished_at"),
        "archived_as": None if archived is None else archived.name,
        "replay_declined": (declined or DECLINED_NOT_EVALUATED)[:MAX_ERROR_CHARS],
    }


def restore_before_start(
    manager: Any, request_id: str, task_id: str, directory: Path
) -> str:
    """Undo a killed run's correction before a job starts; ``""`` when nothing is left.

    NF-2026-03012: THE one call of ``restore_orphaned_correction``, made by
    ``detached_accept`` for every start. It is asked only while a correction
    journal of the request exists -- the job directory's copy or the one in the
    manager's process dir (NF-2026-02831: either alone restores) -- since a
    journal is written before the first corrected byte, so without one there is
    nothing to undo. An id ``journal_path`` refuses can never have had a journal
    written. A named reason means the restore refused: the caller starts nothing.
    """
    from .process_launcher_accept_review import (
        correction_journal_dirs,
        restore_orphaned_correction,
    )

    process_dir = getattr(manager, "process_dir", None)
    if not correction_journal_dirs(directory, process_dir, request_id):
        return ""
    return restore_orphaned_correction(manager, task_id, request_id, directory)


def detached_accept(
    repo_root: str | Path,
    manager: Any,
    call: Mapping[str, Any],
    *,
    run: Runner,
    in_flight: Callable[[], dict[str, Any] | None],
    restart: bool = False,
) -> dict[str, Any]:
    """Start or report the one accept job of ``call``'s (request_id, task_id).

    ``run`` is the synchronous accept with exactly ``call``'s parameters;
    ``in_flight`` the early ``accept_in_progress`` probe of a synchronous
    accept of the same request. Answers within the reads below, never after a
    validation. ``restart`` (NF-2026-02827) sets a stored refusal aside instead
    of handing it back, and only once this call holds the running marker: every
    answer that starts nothing leaves the refusal stored.
    """
    from .process_launcher_accept_review import ACCEPT_PHASE_SECONDS_KEY
    from .provider_tool_guards import _atomic_write

    request_id = str(call["request_id"])
    task_id = str(call["task_id"])
    job = job_id(request_id, task_id)
    directory = job_dir(repo_root, request_id, task_id)
    digest = parameters_digest(call)
    if not (restart and _refusal_stored(directory)):
        stored = _stored_answer(directory, job, request_id, task_id, digest)
        if stored is not None:
            return stored
    if _job_running(directory):
        return _validating(directory, job, request_id, task_id, digest, in_flight)
    busy = in_flight()
    if busy is not None:
        return {**busy, ACCEPT_PHASE_SECONDS_KEY: {}}
    if answers_without_validation(manager, request_id, task_id, call):
        return run()
    # NF-2026-03021: a restart of a deterministic refusal whose inputs are
    # unchanged is answered from the stored result: nothing is archived,
    # claimed or written, so the next poll replays it again.
    declined: str | None = None
    superseded: dict[str, Any] | None = None
    if restart:
        replayed, declined = _replay_refusal(
            directory, manager, job, request_id, task_id, digest
        )
        if replayed is not None:
            return replayed
    # NF-2026-03012: every start -- a re-sent call, a restart by id, the
    # bootstrap recovery's restart -- first undoes the correction a killed run
    # of this job left behind. Before the claim, so a refused restore starts
    # nothing and leaves the dead job's marker for the next recovery pass.
    restore = restore_before_start(manager, request_id, task_id, directory)
    if restore:
        return {
            **_reply(job, STATE_FAILED, request_id, task_id),
            "ok": False,
            "error": f"{RECOVERY_RESTORE_REFUSED}:{restore}"[:MAX_ERROR_CHARS],
        }
    # NF-2026-02852: the tier and the flag are known now; a refusal that names
    # them starts no job, no marker and no callback.
    approval = high_risk_approval_refusal(repo_root, manager, request_id, task_id, call)
    if approval is not None:
        return approval
    refusal = hvs._never_completed_refusal(directory, digest, refusal=NEVER_COMPLETED_REFUSAL)
    if refusal:
        return {
            **_reply(job, STATE_FAILED, request_id, task_id),
            "ok": False,
            "error": refusal,
        }
    token = _claim(directory)
    if token is None:
        return _validating(directory, job, request_id, task_id, digest, in_flight)
    try:
        if restart:
            # Read again under the marker: a concurrent restart may have
            # finished in between, and its success is answered, not archived.
            if _refusal_stored(directory):
                superseded = _set_aside_refusal(directory, declined)
            else:
                stored = _stored_answer(directory, job, request_id, task_id, digest)
                if stored is not None:
                    hvs.release_running(directory, token)
                    return stored
        # Bytes, so no platform translates them away from their digest; before
        # job.json, so a job without stored parameters is a legacy one.
        _atomic_write(directory / PARAMS_FILE, _canonical_call(call))
        pid = os.getpid()
        started_at = hvs._now()
        hvs._write_json(
            directory / JOB_FILE,
            {
                "schema_id": JOB_SCHEMA_ID,
                "accept_job_id": job,
                "request_id": request_id,
                "task_id": task_id,
                "parameters_digest": digest,
                "token": token,
                # NF-2026-02831: the start ticks tell this server process from a
                # later one the OS gave the same pid.
                "owner": {"pid": pid, "pid_start_ticks": process_identity._pid_start_ticks(pid)},
                "started_at": started_at,
                # NF-2026-02994: the heartbeat the running job rewrites.
                "updated_at": started_at,
            },
        )
        _start_thread(directory, token, job, request_id, task_id, digest, run, in_flight)
    except BaseException:
        hvs.release_running(directory, token)
        raise
    started = _validating(directory, job, request_id, task_id, digest, in_flight)
    # NF-2026-03021: a restart that ran names the refusal it set aside.
    return started if superseded is None else {**started, SUPERSEDED_KEY: superseded}


class StoredCallRefused(Exception):
    """A stored accept call that cannot be used; ``str()`` is the refusal's name."""


def _find_job(repo_root: str | Path, accept_job_id: str) -> tuple[Path, dict[str, Any]]:
    """The directory and ``job.json`` of a job id, matched by the recorded id only.

    The id is compared, never joined into a path, so no caller text selects a file.
    """
    for job_file in sorted((Path(repo_root) / JOB_ROOT).glob(f"*/{JOB_FILE}")):
        record = hvs._read_json(job_file)
        if record is not None and record.get("accept_job_id") == accept_job_id:
            return job_file.parent, record
    raise StoredCallRefused(ID_UNKNOWN_REFUSAL)


def _load_call(directory: Path, record: Mapping[str, Any]) -> dict[str, Any]:
    """The call stored beside ``job.json``, only when its bytes match the digest there."""
    try:
        with (directory / PARAMS_FILE).open("rb") as handle:
            raw = handle.read(hvs.MAX_STATE_FILE_BYTES + 1)
    except FileNotFoundError:
        raise StoredCallRefused(PARAMS_NOT_STORED_REFUSAL) from None
    except OSError as exc:
        raise StoredCallRefused(f"{PARAMS_UNREADABLE_REFUSAL}:{type(exc).__name__}") from exc
    if len(raw) > hvs.MAX_STATE_FILE_BYTES:
        raise StoredCallRefused(
            f"{PARAMS_UNREADABLE_REFUSAL}:too_large:limit={hvs.MAX_STATE_FILE_BYTES}"
        )
    if hashlib.sha256(raw).hexdigest() != record.get("parameters_digest"):
        raise StoredCallRefused(PARAMS_DIGEST_REFUSAL)
    call: dict[str, Any] = json.loads(raw)
    return call


def stored_call(repo_root: str | Path, accept_job_id: str) -> dict[str, Any]:
    """The exact accept call stored with a job id; raises ``StoredCallRefused`` by name."""
    return _load_call(*_find_job(repo_root, accept_job_id))


def restart_accept(
    repo_root: str | Path,
    accept_job_id: str,
    request_id: str,
    task_id: str,
    *,
    conflicts: Sequence[str],
    manager: Callable[[], Any],
    run: Callable[[dict[str, Any]], Any],
    in_flight: Callable[[Any], dict[str, Any] | None],
) -> dict[str, Any]:
    """Start a refused job again with its stored call, in one call (NF-2026-02827).

    ``conflicts`` names the parameters the caller set beside the job id. Every
    refusal here precedes the first write and the manager itself; from there
    on ``detached_accept`` decides exactly as for the re-sent call.
    """

    def _refused(error: str, **extra: Any) -> dict[str, Any]:
        reply = _reply(
            str(accept_job_id)[:MAX_ERROR_CHARS], STATE_FAILED, request_id, task_id, **extra
        )
        return {**reply, "ok": False, "error": error}

    if conflicts:
        return _refused(RESTART_CONFLICT_REFUSAL, conflicting_parameters=list(conflicts))
    try:
        directory, record = _find_job(repo_root, accept_job_id)
        if (record.get("request_id"), record.get("task_id")) != (request_id, task_id):
            return _refused(RESTART_MISMATCH_REFUSAL)
        call = _load_call(directory, record)
    except StoredCallRefused as exc:
        return _refused(str(exc))
    if (call.get("request_id"), call.get("task_id")) != (request_id, task_id):
        return _refused(RESTART_MISMATCH_REFUSAL)
    live = manager()
    return detached_accept(
        repo_root, live, call,
        run=lambda: run(call), in_flight=lambda: in_flight(live), restart=True,
    )


def recover_orphaned_jobs(
    repo_root: str | Path,
    *,
    manager: Callable[[], Any],
    restart: Callable[[str, str, str], Any],
) -> dict[str, Any]:
    """Restart every job whose server process died mid-accept (NF-2026-02831).

    The pass looks at the jobs ``job_in_flight`` names and at a marker claimed
    before its ``job.json``. NF-2026-02895: a job with no live runner whose card
    left review gets its terminal result instead of a restart, and a dead lock
    with nothing left to restart is released once past its TTL. ``restart`` is
    the existing restart by job id. One OS lock serializes the passes of every
    server of this repository, so a second pass finds the restarted job owned
    by a live process. A job that raises is reported and never stops the rest,
    nor does a dead lock that cannot be released (``locks_kept``).
    """
    report: dict[str, Any] = {"restarted": [], "skipped": []}
    root = Path(repo_root) / JOB_ROOT

    def _candidates() -> list[Path]:
        found = sorted(root.iterdir()) if root.is_dir() else []
        return [
            path for path in found
            if (path / hvs.RUNNING_FILE).exists() or job_in_flight(path)
        ]

    if not _candidates():
        return report
    with hvs._marker_lock(root):
        for directory in _candidates():
            marked = (directory / hvs.RUNNING_FILE).exists()
            unbound = not any((directory / name).exists() for name in (JOB_FILE, hvs.RESULT_FILE))
            if job_in_flight(directory) or (marked and unbound):
                record = hvs._read_json(directory / JOB_FILE) or {}
                job = str(record.get("accept_job_id") or directory.name)
                try:
                    reason = _recover_job(directory, record, job, manager, restart)
                except StoredCallRefused as exc:
                    reason = str(exc)
                except Exception as exc:  # noqa: BLE001 -- one job never stops the pass
                    reason = f"{RECOVERY_RAISED}:{type(exc).__name__}"
                if not reason:
                    report["restarted"].append(job)
                # A job without a marker holds no lock: unbound is nothing to report.
                elif marked or reason != RECOVERY_UNBOUND:
                    report["skipped"].append({"job_id": job, "reason": reason[:MAX_ERROR_CHARS]})
            try:
                _release_dead_lock(directory)
            except OSError as exc:
                # The dead lock stays for the next pass; the other jobs go on.
                report.setdefault("locks_kept", []).append(
                    {"job_id": directory.name, "reason": f"{RECOVERY_RAISED}:{type(exc).__name__}"}
                )
    return report


def _recover_job(
    directory: Path,
    record: Mapping[str, Any],
    job: str,
    manager: Callable[[], Any],
    restart: Callable[[str, str, str], Any],
) -> str:
    """Restart one unfinished job; ``""`` when it started, else why it did not."""
    owner = _marker_owner(directory)
    if owner is not None and not _owner_gone(owner):
        return RECOVERY_OWNER_ALIVE
    if _job_running(directory):
        # A live claim that no job record is bound to yet.
        return RECOVERY_UNBOUND
    request_id = str(record.get("request_id") or "")
    task_id = str(record.get("task_id") or "")
    live = None
    if request_id and task_id:
        live = manager()
        if _card_left_review(live, request_id, task_id):
            _store_not_in_review(directory, record, job, request_id, task_id)
            return RECOVERY_NOT_IN_REVIEW
    if owner is None:
        # Killed between the claim and its job.json: no call is stored for it.
        return RECOVERY_UNBOUND
    call = _load_call(directory, record)
    if (call.get("request_id"), call.get("task_id")) != (request_id, task_id):
        return RESTART_MISMATCH_REFUSAL
    if live is None:
        live = manager()
    if answers_without_validation(live, request_id, task_id, call):
        # Still in review, but the accept would answer without a validation.
        return RECOVERY_NOT_IN_REVIEW
    # NF-2026-03012: the restart's own start path undoes the interrupted
    # correction first (``restore_before_start``); a refused restore comes back
    # as the reply's ``correction_restore_refused:<reason>`` and starts nothing.
    reply = restart(job, request_id, task_id)
    # The reply of a job somebody else runs looks the same: the record decides.
    started = hvs._read_json(directory / JOB_FILE) or {}
    # An unreadable job.json proves nothing started: fall through to the reply.
    if started.get("token") and started.get("token") != record.get("token"):
        return ""
    error = reply.get("error") if isinstance(reply, Mapping) else None
    return str(error or RECOVERY_NOT_STARTED)


def _card_left_review(manager: Any, request_id: str, task_id: str) -> bool:
    """Whether the card is read as no longer in review for ``request_id``.

    Positive evidence only: a card that cannot be read is unknown, never left.
    """
    from . import process_launcher as pl

    try:
        card = pl._parse_card(manager._show_task(task_id), task_id)
        if pl._canonical_task_status(card) != "review":
            return True
        terminal = card.get("terminal_review")
        reviewed = str(terminal.get("request_id") or "") if isinstance(terminal, Mapping) else ""
    except Exception:  # noqa: BLE001 -- unknown keeps the job in flight
        return False
    return bool(reviewed) and reviewed != request_id


def _store_not_in_review(
    directory: Path, record: Mapping[str, Any], job: str, request_id: str, task_id: str
) -> None:
    """Store the terminal result of a dead job whose card left review (NF-2026-02895).

    A refusal, never a receipt: a later accept call is handed it once and the
    unchanged accept answers from then on. The job's own dead lock goes with it.
    """
    token = str(record.get("token") or "")
    with hvs._marker_lock(directory):
        # Judged again under the marker lock, so a claim made meanwhile is kept.
        current = hvs._read_json(directory / JOB_FILE) or {}
        if (
            _job_running(directory)
            or (directory / hvs.RESULT_FILE).exists()
            or current.get("token") != record.get("token")
        ):
            return
        hvs._write_json(
            directory / hvs.RESULT_FILE,
            {
                "schema_id": RESULT_SCHEMA_ID,
                "accept_job_id": job,
                "request_id": request_id,
                "task_id": task_id,
                "parameters_digest": record.get("parameters_digest"),
                "token": token,
                "finished_at": hvs._now(),
                "outcome": {
                    "ok": False,
                    "outcome": OUTCOME_NOT_IN_REVIEW,
                    "error": OUTCOME_NOT_IN_REVIEW,
                    "request_id": request_id,
                    "task_id": task_id,
                },
            },
        )
    hvs.release_running(directory, token)


def _release_dead_lock(directory: Path) -> None:
    """Release a running marker with no live owner, once older than its TTL.

    Only when nothing can be restarted from it: the job has its result, or no
    job record is the marker's own. An unfinished job's marker stays for its
    restart. A live owner's lock is never touched, at any age.
    """
    marker = directory / hvs.RUNNING_FILE

    def _releasable() -> bool:
        try:
            age = time.time() - marker.stat().st_mtime
        except OSError:
            return False
        if age <= ACCEPT_LOCK_TTL_SECONDS or _job_running(directory):
            return False
        return (directory / hvs.RESULT_FILE).exists() or _marker_owner(directory) is None

    if not _releasable():
        return
    with hvs._marker_lock(directory):
        if _releasable():
            platform_io.retrying_unlink(marker, missing_ok=True)


def _start_thread(
    directory: Path,
    token: str,
    job: str,
    request_id: str,
    task_id: str,
    digest: str,
    run: Runner,
    in_flight: Callable[[], Mapping[str, Any] | None] | None = None,
) -> threading.Thread:
    """One thread per claimed job; the exclusive marker bounds them.

    It runs in a copy of the caller's context, as the tool's own worker thread
    (``asyncio.to_thread``) does. It is not a daemon, and it is started through
    ``work_threads.start_work_thread`` (NF-2026-03183): the non-daemon flag alone
    is not enough, because interpreter exit closes every thread pool before it
    joins non-daemon threads, so a running accept would fail on its next pool.
    The helper joins it first, so a server shutting down lets a running accept
    finish, exactly like a synchronous one. ``in_flight`` is the phase probe the
    job's heartbeat reads its stage from (NF-2026-02994).
    """
    context = contextvars.copy_context()
    thread = threading.Thread(
        target=context.run,
        args=(run_job, directory, token, job, request_id, task_id, digest, run),
        kwargs={"in_flight": in_flight},
        name=f"accept-job-{job}",
        daemon=False,
    )
    start_work_thread(thread)
    return thread


def _job_log_reference(directory: Path, log: Path) -> str:
    """The job log path relative to the repo root; absolute when not under it."""
    depth = len(JOB_ROOT.parts)
    root = directory.parents[depth] if len(directory.parents) > depth else None
    if root is not None:
        with contextlib.suppress(ValueError):
            return log.relative_to(root).as_posix()
    return str(log)


def _raised_outcome(exc: BaseException, directory: Path, token: str) -> dict[str, Any]:
    """The named refusal of a raising accept: what raised, and that a re-call is safe.

    The full traceback goes to the job log; an unwritable log must not lose the
    refusal or its wake.
    """
    formatted = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    log = hvs.stage_child_log(directory, token)
    with contextlib.suppress(OSError):
        with log.open("a", encoding="utf-8") as handle:
            handle.write(formatted)
    error = f"{RAISED_REFUSAL}:{type(exc).__name__}"
    try:
        message = " ".join(str(exc).split())
    except Exception:  # noqa: BLE001 -- a raising __str__ must not lose the refusal or its wake
        message = ""
    if message:
        error = f"{error}:{message}"
    return {
        "ok": False,
        "error": error[:MAX_ERROR_CHARS],
        "raised_traceback_tail": formatted[-MAX_TRACEBACK_TAIL_CHARS:],
        "job_log": _job_log_reference(directory, log),
        "retry_safe": True,
        "retry_hint": RETRY_HINT,
    }


InFlightProbe = Callable[[], Mapping[str, Any] | None]


def _probe_stage(
    in_flight: InFlightProbe | None, *, phase_seen: bool = False
) -> tuple[str, Any]:
    """The accept's current phase and since when, from the NF-2026-02795 probe.

    The same ``_accept_phase`` reading the validating reply folds in: no probe or
    a probe that raises reads as ``unreported`` -- never a guess. NF-2026-03332:
    a probe that answers no marker after an earlier beat saw a phase
    (``phase_seen``) reads as ``finishing``; without one it stays ``unreported``.
    """
    if in_flight is None:
        return STAGE_UNREPORTED, None
    try:
        marker = in_flight()
        phase = _accept_phase(marker)
    except Exception:  # noqa: BLE001 -- an unreadable probe is named unreported
        return STAGE_UNREPORTED, None
    if phase_seen and not isinstance(marker, Mapping):
        return STAGE_FINISHING, None
    return str(phase["phase"]), phase.get("updated_at")


class _Heartbeat:
    """NF-2026-02994: rewrite ``job.json``'s ``updated_at`` and ``progress``.

    Only the record of this run (same ``token``) is rewritten, never created:
    a missing or foreign record is left alone. Every write is the job's own
    atomic ``hvs._write_json``. A beat that cannot be written leaves the last
    one, so the record ages toward ``stalled`` and the cause goes to the job log.
    """

    def __init__(self, directory: Path, token: str, in_flight: InFlightProbe | None) -> None:
        self.directory = directory
        self.token = token
        self.in_flight = in_flight
        self.stage = ""
        self.phase_seen = False
        self.stage_started_at: Any = None
        # NF-2026-03401: set while ``wait_out_host_pending`` sleeps between two polls.
        self.waiting = threading.Event()
        self._beat_lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = threading.Thread(
            target=self._loop, name=f"accept-job-heartbeat-{directory.name[:12]}", daemon=True
        )

    def sleeping(self, sleep_fn: Callable[[float], None]) -> Callable[[float], None]:
        """``sleep_fn`` wrapped so the record names the wait while it sleeps.

        NF-2026-03401: the poll sleep (15 s) is shorter than the beat (30 s), so the
        wait writes its own beat on entry. The flag is cleared when the sleep ends:
        the next beat then reads the probe again, ``finishing`` after the last poll.
        """

        def _sleep(seconds: float) -> None:
            self.waiting.set()
            try:
                # A beat that cannot be written leaves the last one; the loop names the cause.
                with contextlib.suppress(Exception):
                    self.beat()
                sleep_fn(seconds)
            finally:
                self.waiting.clear()

        return _sleep

    def beat(self) -> bool:
        """One beat; False once the record belongs to another run (stop beating)."""
        with self._beat_lock:
            return self._beat_locked()

    def _beat_locked(self) -> bool:
        from .process_launcher_accept_review import _seconds_since

        path = self.directory / JOB_FILE
        record = hvs._read_json(path)
        if record is None:
            return True
        if record.get("token") != self.token:
            return False
        stage, since = _probe_stage(self.in_flight, phase_seen=self.phase_seen)
        if stage not in (STAGE_UNREPORTED, STAGE_FINISHING):
            self.phase_seen = True
        if self.waiting.is_set():
            stage, since = STAGE_WAITING_HOST, None
        now = hvs._now()
        if stage != self.stage or self.stage_started_at is None:
            self.stage = stage
            self.stage_started_at = since or now
        record["updated_at"] = now
        record["progress"] = {
            "stage": self.stage,
            "stage_started_at": self.stage_started_at,
            "elapsed_s": _seconds_since(self.stage_started_at),
        }
        hvs._write_json(path, record)
        return True

    def _loop(self) -> None:
        while True:
            try:
                if not self.beat():
                    return
            except Exception as exc:  # noqa: BLE001 -- named in the job log; the record ages
                with contextlib.suppress(OSError):
                    log = hvs.stage_child_log(self.directory, self.token)
                    with log.open("a", encoding="utf-8") as handle:
                        handle.write(f"accept_job_heartbeat_failed:{type(exc).__name__}:{exc}\n")
            if self.stop.wait(ACCEPT_JOB_HEARTBEAT_S):
                return

    def __enter__(self) -> _Heartbeat:
        self.thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        # Stopped and joined before the result and the marker release, so no
        # beat lands on the record of a restart that claims the marker next.
        self.stop.set()
        self.thread.join(ACCEPT_JOB_STALL_S)


def heartbeat_view(record: Mapping[str, Any]) -> dict[str, Any]:
    """The progress of a running job record and whether its heartbeat stalled.

    NF-2026-02994. The heartbeat is ``updated_at`` (``started_at`` for a record
    no beat has rewritten yet); an age that cannot be read, or one past
    ``ACCEPT_JOB_STALL_S``, reads as ``stalled`` with the last stage. Reporting
    only: liveness, recovery and the lock reap stay judged by the owner process
    (NF-2026-02895), so a stalled live owner is never reaped and a dead owner
    with a fresh heartbeat still is.
    """
    from .process_launcher_accept_review import _seconds_since

    beat = record.get("updated_at") or record.get("started_at")
    age = _seconds_since(beat)
    raw = record.get("progress")
    progress = (
        dict(raw)
        if isinstance(raw, Mapping)
        else {"stage": STAGE_UNREPORTED, "stage_started_at": None, "elapsed_s": None}
    )
    view: dict[str, Any] = {
        "progress": progress,
        "heartbeat_at": beat,
        "heartbeat_age_seconds": age,
        "stalled": age is None or age > ACCEPT_JOB_STALL_S,
    }
    if view["stalled"]:
        view["stalled_stage"] = progress.get("stage") or STAGE_UNREPORTED
        view["stall_bound_seconds"] = ACCEPT_JOB_STALL_S
    return view


def run_job(
    directory: Path,
    token: str,
    job: str,
    request_id: str,
    task_id: str,
    digest: str,
    run: Runner,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    in_flight: InFlightProbe | None = None,
) -> None:
    """Run the accept, persist its reply as the one result, wake the manager.

    The accept answers ``host_validation_pending`` while it starts the host
    stage (always, for candidate bytes without a final stage result); that
    transient refusal is waited out like the auto-accept lane does, but up to
    ``hvs.DEFAULT_RESOURCE_WAIT_SECONDS``, with the marker held, and only the final
    outcome is stored and announced once. The marker is released on every exit.
    A raising accept is recorded as a named refusal with its traceback in the
    job log, never as a pass; only the server process dying leaves the marker
    for the attempt bound. While the accept runs, a daemon heartbeat
    (NF-2026-02994) rewrites the record's ``updated_at`` and ``progress`` every
    ``ACCEPT_JOB_HEARTBEAT_S``, its stage read from ``in_flight``.
    """
    detached = _IN_DETACHED_JOB.set(True)
    try:
        try:
            with _Heartbeat(directory, token, in_flight) as heartbeat:
                # NF-2026-03171: this job has its own heartbeat, so it may outwait a queued or
                # long stage; a stage that died is already refused by ``accept_step`` itself.
                # NF-2026-03401: only the sleep between two polls is the named wait.
                outcome = hvs.wait_out_host_pending(
                    run,
                    wait_seconds=hvs.DEFAULT_RESOURCE_WAIT_SECONDS,
                    sleep_fn=heartbeat.sleeping(sleep_fn),
                    clock_fn=clock_fn,
                )
        except Exception as exc:  # noqa: BLE001 -- recorded by name below
            outcome = _raised_outcome(exc, directory, token)
        if not isinstance(outcome, dict):
            outcome = {"ok": False, "error": OUTCOME_NOT_OBJECT}
        outcome.setdefault("request_id", request_id)
        outcome.setdefault("task_id", task_id)
        hvs._write_json(
            directory / hvs.RESULT_FILE,
            {
                "schema_id": RESULT_SCHEMA_ID,
                "accept_job_id": job,
                "request_id": request_id,
                "task_id": task_id,
                "parameters_digest": digest,
                "token": token,
                "finished_at": hvs._now(),
                "outcome": outcome,
            },
        )
        callback = _deliver_with_retry(task_id, request_id, job, token, sleep_fn)
        hvs._write_json(directory / CALLBACK_FILE, callback)
    finally:
        _IN_DETACHED_JOB.reset(detached)
        hvs.release_running(directory, token)


def deliver_outcome(task_id: str, request_id: str, job: str, token: str) -> dict[str, Any]:
    """Enqueue the outcome wake once per job run, in the decision-outcome episode
    namespace delivery keeps deliverable after the card left review."""
    from . import callback_store, core

    return core.enqueue_decision_wake(
        task_id,
        request_id,
        transition=CALLBACK_TRANSITION,
        episode_id=callback_store.decision_outcome_episode(job, token),
        event_id=job,
    )


# A failed wake enqueue (a locked callback database) is tried again before it is recorded:
# the enqueue's episode id is fixed per job run, so a retry never wakes the manager twice.
WAKE_RETRIES = 2
WAKE_RETRY_BASE_S = 0.05


def _deliver_with_retry(
    task_id: str,
    request_id: str,
    job: str,
    token: str,
    sleep_fn: Callable[[float], None],
) -> dict[str, Any]:
    """Deliver the outcome wake; a wake that still fails is recorded by name, never raised."""
    for attempt in range(WAKE_RETRIES):
        try:
            return deliver_outcome(task_id, request_id, job, token)
        except Exception:  # noqa: BLE001 -- retried below, recorded by name when final
            sleep_fn(WAKE_RETRY_BASE_S * (2**attempt))
    try:
        return deliver_outcome(task_id, request_id, job, token)
    except Exception as exc:  # noqa: BLE001 -- recorded by name in callback.json
        return {"ok": False, "error": type(exc).__name__}
