"""Canonical, repository-bound task-authority reads (B863).

``core.show_task`` resolves its own repository ambiently, via
``core.repo_root()`` (the ``AIWORKHUB_REPO`` env var, or a ``DEFAULT_REPO``
fallback). A caller that already knows exactly which repository's isolated
workspace it launched a worker against -- e.g. ``ProcessManager.repo``, or an
explicit ``--repo`` passed to the reconciler daemon -- has no way to make
``core.show_task`` honor that binding: it always re-resolves the repo on its
own, independently, at call time. When the ambient resolution and the
caller's already-known repo diverge (multiple repositories handled by one
process, a reconciler invoked with an explicit ``--repo``, or a nested
independent repository misresolved to its outer checkout), the launcher and
the finalizer end up reading two different ``.aiworkhub/tasking/task_queue.sqlite``
files for the same claim/finalization decision -- the exact disagreement that
produces a false ``claim_ownership_lost``.

Every read here takes ``repo`` explicitly and never falls back to ambient
env/cwd state, so a caller bound to one repository can never have its
claim/finalization authority silently answered by a different repository's
queue. This is also, by construction, immune to "legacy JSONL/card_json
claim field" override: the only data source is ``task_store.get_task``,
whose canonical SQLite row always wins over any stale ``card_json`` copy.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import callback_store
from . import core
from . import db_writer
from . import dependency_successor
from . import task_store
from .needfix_store import (
    ACCEPTED_OUTCOME_RECEIPT_FIELDS,
    ACCEPTED_OUTCOME_RECEIPT_OPTIONAL_FIELDS,
)


def _effective_topic(row: Any) -> str:
    """Same fallback ``task_store.get_task``/``list_tasks`` already apply:
    an older writer could persist the canonical topic only in ``card_json``
    while leaving the ``tasks.topic`` SQL column at its schema default of
    ``''`` (see ``task_store.py``'s own migration comment for this exact
    class of task). A raw ``row["topic"]`` compare would then read as a
    mismatch for a task every read path already reports correctly."""
    topic = str(row["topic"] or "")
    if topic:
        return topic
    try:
        card_json = json.loads(row["card_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        return topic
    return str(card_json.get("topic") or "") if isinstance(card_json, dict) else topic


def _claim_start_exact_once(
    repo: Path, task_id: str, runner: str, topic: str, request_id: str = ""
) -> dict[str, Any]:
    """One attempt at the claim CAS. ``claim_start_exact`` is the front door.

    Same wire contract and authority as ``core.claim_start_exact`` --
    same write gate, same fail-closed identity/collision behavior -- but
    bound to an explicit ``repo`` (see module docstring) instead of an
    ambiently re-resolved one, and normalized against the same topic
    fallback ``_effective_topic``/``task_store.get_task`` already tolerate
    for reads. This is the one place a caller that already knows its exact
    bound repository (``ProcessManager.repo``) claims a task; it never
    widens the write gate -- ``core._canonical_write_gate`` (the same
    runner/topic allowlist plus card-scoped authority check
    ``core.claim_start_exact`` itself uses) still runs unchanged first.
    """
    command = ["claim-start", task_id, "--runner", runner, "--topic", topic]
    if request_id:
        command.extend(["--request-id", request_id])
    blocked = core._canonical_write_gate(
        "claim-start", runner=runner, topic=topic, task_id=task_id
    )
    if blocked is not None:
        return blocked
    now = datetime.now(timezone.utc).isoformat()
    try:
        _readiness, db_path = task_store._require_ready(repo)
    except task_store.TaskStoreError as exc:
        return {"ok": False, "returncode": 1, "command": command, "stdout": "", "stderr": str(exc)}
    # One serialized writer per database, ACROSS PROCESSES. The claim CAS below
    # is the exact statement the measured launch-path traceback dies on
    # (process_launcher._launch_isolated -> task_engine.claim_start_exact ->
    # conn.execute -> sqlite3.OperationalError: database is locked), and its
    # competing writers are separate supervisor OS processes -- 169 distinct
    # pids, up to 12 alive at once -- so an in-process queue could not have
    # made them take turns. The lease changes the failure mode from
    # "lock -> fail -> retry" to "queue -> transaction -> commit"; it does not
    # change the transaction, the preimage CAS, or the error contract below.
    #
    # The lease is taken BEFORE _connect deliberately: _connect issues
    # "PRAGMA journal_mode=WAL", which is itself a write and does raise
    # "database is locked" under contention (callback_store.open_db already
    # retries that exact statement). Connecting outside the lease would leave
    # the first statement of the claim path unserialized.
    # A lease failure is no longer settled here: ``claim_start_exact`` owns the
    # bounded retry and the one typed receipt, so a timeout must reach it rather
    # than become a distinct terminal answer on the first contended attempt.
    lease_stack = contextlib.ExitStack()
    lease_stack.enter_context(db_writer.write_lease(db_path))
    try:
        conn = task_store._connect(db_path)
    except task_store.TaskStoreError as exc:
        lease_stack.close()
        return {"ok": False, "returncode": 1, "command": command, "stdout": "", "stderr": str(exc)}
    except BaseException:
        # ``_connect`` now takes the lease itself, so it can fail for reasons
        # other than TaskStoreError. Releasing here keeps a failed attempt from
        # stranding the lease this function already holds -- which would make
        # the retry above wait on its own predecessor.
        lease_stack.close()
        raise
    try:
        row = conn.execute(
            "SELECT runner, topic, status, worker_status, claimed_by, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            conn.rollback()
            return {
                "ok": False, "returncode": 1, "command": command, "stdout": "",
                "stderr": f"task_not_found:{task_id}",
            }
        if row["runner"] != runner or _effective_topic(row) != topic:
            conn.rollback()
            return {
                "ok": False, "returncode": 1, "command": command, "stdout": "",
                "stderr": f"identity_mismatch:task_id={task_id}",
            }
        try:
            stored_card = json.loads(row["card_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            stored_card = {}
        if not isinstance(stored_card, dict):
            stored_card = {}
        raw_card_json = str(row["card_json"] or "{}")
        status = str(row["status"] or "").strip().lower()
        worker_status = str(row["worker_status"] or "").strip().lower()
        claimed_by = str(row["claimed_by"] or "")
        attached_request_id = str(stored_card.get("launch_request_id") or "")

        if status == "processing" and worker_status == "claimed" and claimed_by == runner:
            if not request_id:
                conn.rollback()
                return {
                    "ok": False, "returncode": 1, "command": command, "stdout": "",
                    "stderr": f"claimed_task_requires_launch_request_id:task_id={task_id}",
                }
            if attached_request_id == request_id:
                conn.rollback()
                card = task_store.get_task(repo, task_id)
                stdout = json.dumps(card, ensure_ascii=False, default=str) if card else ""
                return {
                    "ok": True,
                    "returncode": 0,
                    "command": command,
                    "stdout": stdout,
                    "stderr": "",
                    "claim_reconciled": True,
                }
            if attached_request_id:
                conn.rollback()
                return {
                    "ok": False, "returncode": 1, "command": command, "stdout": "",
                    "stderr": f"launch_request_conflict:task_id={task_id}",
                }
            stored_card["launch_request_id"] = request_id
            cur = conn.execute(
                "UPDATE tasks SET card_json=?, updated_at=? "
                "WHERE task_id=? AND status='processing' AND worker_status='claimed' "
                "AND claimed_by=? AND card_json=?",
                (
                    json.dumps(stored_card, ensure_ascii=False, sort_keys=True),
                    now,
                    task_id,
                    runner,
                    raw_card_json,
                ),
            )
            event_name = "launch_attach"
            try:
                claim_epoch = int(stored_card.get("claim_epoch") or 0)
            except (TypeError, ValueError):
                claim_epoch = 0
            prior_episode: dict[str, Any] = {}
        else:
            try:
                claim_epoch = int(stored_card.get("claim_epoch") or 0) + 1
            except (TypeError, ValueError):
                claim_epoch = 1
            replay = stored_card.get("validation_only_replay_authorization")
            if replay is not None:
                predecessor = stored_card.get("rework_predecessor")
                hashes = replay.get("changed_path_hashes") if isinstance(replay, dict) else None
                if (
                    not isinstance(replay, dict)
                    or not isinstance(predecessor, dict)
                    or replay.get("task_id") != task_id
                    or replay.get("actor") not in core.VERIFIED_MANAGER_ACTORS
                    or replay.get("one_episode_binding") is not True
                    or type(replay.get("next_claim_epoch")) is not int
                    or replay["next_claim_epoch"] != claim_epoch - 1
                    or not request_id
                    or replay.get("request_id")
                    or replay.get("repo") not in (None, "", str(repo.resolve()))
                    or not replay.get("predecessor_request_id")
                    or replay["predecessor_request_id"] != predecessor.get("request_id")
                    or not isinstance(hashes, dict)
                    or not hashes
                    or hashes != predecessor.get("changed_path_hashes")
                    or not all(
                        isinstance(path, str) and path.strip()
                        # None seals a deleted path (changed_path_hashes).
                        and (digest is None or isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest))
                        for path, digest in hashes.items()
                    )
                ):
                    conn.rollback()
                    return {
                        "ok": False, "returncode": 1, "command": command, "stdout": "",
                        "stderr": "validation_only_replay_claim_binding_invalid",
                    }
                # Consume the pending grant in the same CAS as the new claim.
                # The launcher must derive its receipt from this committed
                # episode, never rewrite an inherited/signed evidence receipt.
                stored_card["validation_only_replay_authorization"] = {
                    **replay, "next_claim_epoch": claim_epoch,
                    "request_id": request_id, "repo": str(repo.resolve()),
                }
            prior_episode = task_store.begin_claim_episode(stored_card)
            # A prior pre-claim launch failure is operational history, not a
            # permanent task lifecycle state.  This exact successful claim is
            # the authority that clears it.
            stored_card.pop("operational_blocker", None)
            stored_card.update(
                claim_epoch=claim_epoch,
                launch_request_id=request_id,
                status="processing",
                worker_status="claimed",
                claimed_by=runner,
            )
            cur = conn.execute(
                "UPDATE tasks SET card_json=?, worker_status='claimed', status='processing', claimed_by=?, "
                "claimed_at=?, started_at=?, completed_at=NULL, updated_at=? "
                "WHERE task_id=? AND worker_status='unclaimed' AND status='pending' AND card_json=?",
                (
                    json.dumps(stored_card, ensure_ascii=False, sort_keys=True),
                    runner,
                    now,
                    now,
                    now,
                    task_id,
                    raw_card_json,
                ),
            )
            event_name = "claim_start"
        if cur.rowcount != 1:
            conn.rollback()
            return {
                "ok": False, "returncode": 1, "command": command, "stdout": "",
                "stderr": f"claim_conflict:task_id={task_id}",
            }
        conn.execute(
            "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
            (
                task_id, event_name, runner,
                json.dumps(
                    {
                        "runner": runner,
                        "topic": topic,
                        "request_id": request_id,
                        "claim_epoch": claim_epoch,
                        "prior_episode": prior_episode,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now,
            ),
        )
        conn.commit()
    finally:
        try:
            conn.close()
        finally:
            lease_stack.close()
    card = task_store.get_task(repo, task_id)
    stdout = json.dumps(card, ensure_ascii=False, default=str) if card else ""
    return {"ok": True, "returncode": 0, "command": command, "stdout": stdout, "stderr": ""}


# NF-2026-00846: a pre-provider SQLite lock must never escape a launch as a raw
# ``sqlite3.OperationalError: database is locked``. With every write-capable
# ``task_queue.sqlite`` connection now leased (``task_store._connect``), genuine
# contention here is a bounded *wait*, not a failure -- but the lease itself is
# bounded, and a wedged holder still surfaces as ``WriteLeaseTimeout``. Both are
# converted, at this one boundary, into a typed durable receipt.
#
# The retry is mechanical and bounded, never open-ended, and it is safe only
# because it replays the SAME ``request_id``: ``_claim_start_exact_once`` already
# reconciles a re-presented request onto the claim it committed
# (``claim_reconciled``) instead of taking a second epoch. So a retry can neither
# duplicate a claim epoch nor duplicate a provider launch -- the caller has not
# spawned anything yet when this runs.
CLAIM_CONTENTION_ATTEMPTS = 3
_CLAIM_CONTENTION_BACKOFF_S = 0.05
CLAIM_CONTENTION_SCHEMA = "aiworkhub.task_queue.write_contention.v1"
# NF-2026-00804: the ``claim_recovery_state`` of a reviewer reservation kept
# ``starting`` because contention refused its claim before anything committed
# (distinct from ``claim_commit_ambiguous``, where a commit may exist).
CLAIM_CONTENTION_RECOVERY_STATE = "claim_write_contention_deferred"


def trusted_claim_contention(
    result: Mapping[str, Any], *, task_id: str, request_id: str
) -> dict[str, Any] | None:
    """Return the receipt when ``result`` is a trusted retryable contention.

    NF-2026-00804: the one predicate both launcher claim callers use to tell a
    bounded pre-provider ``task_queue_contention`` (defer, same identity) from
    every other claim failure (fail closed). Anything short of the exact
    receipt shape for this task and request -- absent, wrong schema, not
    retryable, a provider already launched -- is ``None``.
    """
    if not isinstance(result, Mapping) or result.get("ok") is not False:
        return None
    receipt = result.get("task_queue_contention")
    if (
        not isinstance(receipt, Mapping)
        or receipt.get("schema_id") != CLAIM_CONTENTION_SCHEMA
        or receipt.get("retryable") is not True
        or receipt.get("provider_launched") is not False
        or receipt.get("task_id") != task_id
        or receipt.get("request_id") != request_id
    ):
        return None
    return dict(receipt)


def contention_deferral(receipt: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The typed, non-terminal outcome a launch records for a trusted receipt.

    ``None`` for no receipt, so callers can pass the predicate result through.
    Nothing was claimed or launched, so the card stays pending with its
    candidate and the next scan retries the same request identity.
    """
    if receipt is None:
        return None
    return {
        "outcome": "deferred",
        "deferred": True,
        "retryable": True,
        "terminal": False,
        "provider_launched": False,
        "task_queue_contention": dict(receipt),
    }


def _is_write_contention(exc: BaseException) -> bool:
    """True only for a contended writer, never for a real SQLite fault.

    A corrupt database, a missing table or a constraint violation must keep
    failing exactly as it does today; retrying those would hide them.
    """
    if isinstance(exc, db_writer.WriteLeaseError):
        return True
    if isinstance(exc, sqlite3.OperationalError):
        text = str(exc).lower()
        return "database is locked" in text or "database is busy" in text
    return False


def claim_start_exact(
    repo: Path, task_id: str, runner: str, topic: str, request_id: str = ""
) -> dict[str, Any]:
    """``_claim_start_exact_once`` with a bounded, identity-preserving retry.

    Same wire contract, same authority, same fail-closed identity behavior.
    The only addition is that writer contention reached before the provider is
    launched resolves to either the exact committed claim or a typed receipt --
    never to a raw lock error crossing the launch boundary.
    """
    command = ["claim-start", task_id, "--runner", runner, "--topic", topic]
    if request_id:
        command.extend(["--request-id", request_id])
    error_class = ""
    for attempt in range(CLAIM_CONTENTION_ATTEMPTS):
        try:
            return _claim_start_exact_once(repo, task_id, runner, topic, request_id)
        except BaseException as exc:  # noqa: BLE001 -- re-raised unless contended
            if not _is_write_contention(exc):
                raise
            error_class = type(exc).__name__
            if attempt == CLAIM_CONTENTION_ATTEMPTS - 1:
                break
            time.sleep(_CLAIM_CONTENTION_BACKOFF_S * (attempt + 1))
    return {
        "ok": False,
        "returncode": 1,
        "command": command,
        "stdout": "",
        "stderr": (
            f"task_queue_write_contention:task_id={task_id}"
            f":request_id={request_id}:attempts={CLAIM_CONTENTION_ATTEMPTS}"
            f":{error_class}"
        ),
        "task_queue_contention": {
            "schema_id": CLAIM_CONTENTION_SCHEMA,
            "task_id": task_id,
            "runner": runner,
            "topic": topic,
            "request_id": request_id,
            "attempts": CLAIM_CONTENTION_ATTEMPTS,
            "error_class": error_class,
            "provider_launched": False,
            "retryable": True,
        },
    }


def record_launch_blocker(
    repo: Path,
    task_id: str,
    runner: str,
    topic: str,
    *,
    adapter_id: str,
    reason: str,
    request_id: str = "",
) -> dict[str, Any]:
    """Record a pre-claim launch blocker without fabricating a claim.

    The card remains pending/unclaimed and can be retried explicitly after the
    environment is repaired, but Plan-DAG/auto-pickup can now see the exact
    operational blocker instead of looping or reporting an empty blocker map.

    A launch-preflight rejection observed against a card THIS exact runner
    already owns (status=processing/worker_status=claimed/claimed_by=runner --
    e.g. a retried launch attempt whose earlier claim succeeded before this
    rejection) can never go through the CAS below: the card-scoped
    "launch-blocked" write gate itself only authorizes a pending/unclaimed
    card, so it denies this case before the CAS ever runs. NF-2026-00772: the
    caller (process_launcher's isolated-launch failure path) branches on
    whether ITS OWN attempt performed the claim, so a retry against an
    already-owned claim used to hit that gate denial with no fallback,
    leaving the card stuck ``processing``/``claimed`` forever with no
    recorded reason -- a phantom processing owner. Detecting that exact case
    up front and retiring the claim atomically through the same terminal
    ``mark_launch_failed`` transition a post-claim failure already uses
    closes that gap: the rejection always resolves to exactly one typed,
    persisted blocker.
    """
    command = ["launch-blocked", task_id, "--runner", runner]
    try:
        precheck = task_store.get_task(repo, task_id) or {}
    except task_store.StorageNotReadyError:
        precheck = {}
    if (
        precheck.get("runner") == runner
        and str(precheck.get("topic") or "") == topic
        and str(precheck.get("status") or "").lower() == "processing"
        and str(precheck.get("worker_status") or "").lower() == "claimed"
        and str(precheck.get("claimed_by") or "") == runner
    ):
        effective_request_id = request_id or str(precheck.get("launch_request_id") or "")
        return mark_launch_failed(
            repo, task_id, runner, reason=reason, request_id=effective_request_id,
        )
    # A launch blocker is a narrower card-scoped write than claim-start. It is
    # authorized only for this exact pending/unclaimed card, including legacy
    # cards incorrectly owned by the coordinator runner; it never grants that
    # runner claim/review/usage authority and has no coordinator token-file
    # dependency.
    blocked = core._canonical_write_gate(
        "launch-blocked",
        runner=runner,
        topic=topic,
        task_id=task_id,
    )
    if blocked is not None:
        # Preserve the card-gate denial while reporting the operation the
        # launcher actually requested.
        return {**blocked, "command": command}
    now = datetime.now(timezone.utc).isoformat()
    try:
        _readiness, db_path = task_store._require_ready(repo)
        conn = task_store._connect(db_path)
    except task_store.TaskStoreError as exc:
        return {"ok": False, "returncode": 1, "command": command, "stdout": "", "stderr": str(exc)}
    try:
        row = conn.execute(
            "SELECT runner, topic, status, worker_status, claimed_by, card_json FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            conn.rollback()
            return {"ok": False, "returncode": 1, "command": command, "stdout": "", "stderr": f"task_not_found:{task_id}"}
        if row["runner"] != runner or _effective_topic(row) != topic:
            conn.rollback()
            return {"ok": False, "returncode": 1, "command": command, "stdout": "", "stderr": "identity_mismatch"}
        status = str(row["status"] or "").lower()
        worker_status = str(row["worker_status"] or "").lower()
        if status == "processing" and worker_status == "claimed" and str(row["claimed_by"] or "") == runner:
            try:
                stuck_card = json.loads(str(row["card_json"] or "{}"))
            except (TypeError, json.JSONDecodeError):
                stuck_card = {}
            if not isinstance(stuck_card, dict):
                stuck_card = {}
            effective_request_id = request_id or str(stuck_card.get("launch_request_id") or "")
            conn.rollback()
            return mark_launch_failed(
                repo, task_id, runner, reason=reason, request_id=effective_request_id,
            )
        if status != "pending" or worker_status != "unclaimed":
            conn.rollback()
            return {"ok": False, "returncode": 1, "command": command, "stdout": "", "stderr": "task_not_pending_unclaimed"}
        raw_card = str(row["card_json"] or "{}")
        try:
            card = json.loads(raw_card)
        except (TypeError, json.JSONDecodeError):
            card = {}
        if not isinstance(card, dict):
            card = {}
        blocker: dict[str, Any] = {
            "kind": "launch_blocked",
            "adapter_id": str(adapter_id)[:128],
            "reason": str(reason)[:500],
            "observed_at": now,
        }
        if request_id:
            # NF-2026-01192.  The pre-claim blocker is the only record this
            # rejection leaves, so it has to name the request that died; a
            # blocker with no linkage cannot be matched to the launch it refers
            # to.  Omitted entirely when the caller names none, so a legacy
            # blocker payload stays byte-identical.
            blocker["request_id"] = str(request_id)[:120]
        card["operational_blocker"] = blocker
        cur = conn.execute(
            "UPDATE tasks SET card_json=?, updated_at=? "
            "WHERE task_id=? AND status='pending' AND worker_status='unclaimed' AND card_json=?",
            (json.dumps(card, ensure_ascii=False, sort_keys=True), now, task_id, raw_card),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return {"ok": False, "returncode": 1, "command": command, "stdout": "", "stderr": "launch_blocker_conflict"}
        conn.execute(
            "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
            (
                task_id,
                "launch_blocked",
                runner,
                json.dumps(card["operational_blocker"], ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "ok": True,
        "returncode": 0,
        "command": command,
        "stdout": json.dumps({"task_id": task_id, "status": "pending"}, ensure_ascii=False),
        "stderr": "",
    }


def show_task(repo: Path, task_id: str) -> dict[str, Any]:
    """Same wire contract as ``core.show_task`` (a ``TaskCtlResult.as_dict()``
    envelope whose ``stdout`` is the canonical card JSON), but bound to an
    explicit ``repo`` instead of an ambiently re-resolved one."""
    command = ["show", task_id]
    try:
        card = task_store.get_task(repo, task_id)
    except task_store.TaskStoreError as exc:
        return {"ok": False, "returncode": 1, "command": command, "stdout": "", "stderr": str(exc)}
    if card is None:
        return {
            "ok": True,
            "returncode": 0,
            "command": command,
            "stdout": f"Task not found: {task_id}",
            "stderr": "",
        }
    stdout = json.dumps(card, indent=2, ensure_ascii=False, default=str)
    return {"ok": True, "returncode": 0, "command": command, "stdout": stdout, "stderr": ""}


def mark_terminal_review(
    repo: Path,
    task_id: str,
    runner: str,
    substatus: str,
    *,
    evidence: dict[str, Any] | None = None,
    notify_manager: bool = True,
) -> dict[str, Any]:
    command = ["terminal-review", task_id, "--runner", runner, "--substatus", substatus]
    card = task_store.get_task(repo, task_id) or {}
    provider = str(card.get("coordinator_provider") or "").strip().lower()
    callback_deferred = isinstance(
        (evidence or {}).get("manager_callback_deferred"), dict
    )
    transition = (
        callback_store.resolve_callback_transition(substatus)
        if notify_manager and not callback_deferred
        else ""
    )
    try:
        ok, state, callback_enqueued = task_store.mark_terminal_review_with_callback(
            repo,
            task_id,
            runner=runner,
            substatus=substatus,
            evidence=evidence or {},
            callback_transition=transition,
            callback_provider=provider,
            callback_request_id=str((evidence or {}).get("request_id") or ""),
        )
    except (task_store.TaskStoreError, sqlite3.Error) as exc:
        return {"ok": False, "returncode": 1, "command": command, "stdout": "", "stderr": str(exc)}
    return {
        "ok": ok,
        "returncode": 0 if ok else 1,
        "command": command,
        "stdout": json.dumps({"task_id": task_id, "status": state}, ensure_ascii=False),
        "stderr": "" if ok else state,
        "callback_enqueued": callback_enqueued,
    }


def _transition_blocked_and_notify(
    repo: Path,
    task_id: str,
    command: list[str],
    store_call: Callable[[], tuple[bool, str]],
    transition: str,
    request_id: str,
) -> dict[str, Any]:
    """Run one store transition, then enqueue its manager callback."""
    try:
        ok, state = store_call()
    except task_store.TaskStoreError as exc:
        return {
            "ok": False,
            "returncode": 1,
            "command": command,
            "stdout": "",
            "stderr": str(exc),
            "callback_enqueued": False,
        }
    callback_enqueued = False
    if ok:
        card = task_store.get_task(repo, task_id) or {}
        try:
            _readiness, db_path = task_store._require_ready(repo)
            conn = task_store._connect(db_path)
            try:
                callback_store.init_db(conn)
                origin_thread_id = (
                    callback_store.read_origin_thread(conn, task_id)
                    or str(card.get("origin_thread_id") or "").strip()
                )
                provider = str(card.get("coordinator_provider") or "").strip().lower()
                callback_enqueued = callback_store.enqueue_callback(
                    conn,
                    task_id,
                    origin_thread_id,
                    callback_store.resolve_callback_transition(transition),
                    provider=provider,
                    episode_id=str(card.get("claim_epoch") or 0),
                    request_id=request_id,
                )
                conn.commit()
            finally:
                conn.close()
        except task_store.TaskStoreError:
            callback_enqueued = False
    return {
        "ok": ok,
        "returncode": 0 if ok else 1,
        "command": command,
        "stdout": json.dumps({"task_id": task_id, "status": state}, ensure_ascii=False),
        "stderr": "" if ok else state,
        "callback_enqueued": callback_enqueued,
    }


def mark_launch_failed(
    repo: Path,
    task_id: str,
    runner: str,
    *,
    reason: str,
    request_id: str = "",
) -> dict[str, Any]:
    """Truthfully block a task whose worker process never launched."""
    return _transition_blocked_and_notify(
        repo,
        task_id,
        ["launch-failed", task_id, "--runner", runner],
        lambda: task_store.mark_launch_failed(
            repo,
            task_id,
            runner=runner,
            reason=reason,
            request_id=request_id,
        ),
        "launch_failed",
        request_id,
    )


def mark_terminal_failure(
    repo: Path,
    task_id: str,
    runner: str,
    substatus: str,
    *,
    evidence: dict[str, Any] | None = None,
    request_id: str = "",
) -> dict[str, Any]:
    """Truthfully block one launched worker failure and notify the manager."""
    return _transition_blocked_and_notify(
        repo,
        task_id,
        ["terminal-failure", task_id, "--runner", runner, "--substatus", substatus],
        lambda: task_store.mark_terminal_failure(
            repo,
            task_id,
            runner=runner,
            substatus=substatus,
            evidence=evidence or {},
            request_id=request_id,
        ),
        substatus,
        request_id,
    )


def mark_review_workspace_missing(
    repo: Path,
    task_id: str,
    runner: str,
    request_id: str,
    *,
    reason: str,
) -> dict[str, Any]:
    """Block an exact unusable review and notify its canonical manager."""

    return _transition_blocked_and_notify(
        repo,
        task_id,
        ["review-workspace-missing", task_id, "--request-id", request_id],
        lambda: task_store.mark_review_workspace_missing(
            repo,
            task_id,
            runner=runner,
            request_id=request_id,
            reason=reason,
        ),
        "finalize_failed",
        request_id,
    )


def retry_finalize_failed(
    repo: Path,
    task_id: str,
    runner: str,
    request_id: str,
    *,
    actor: str = "codex",
    host_lane: bool = False,
    supervisor_lost: bool = False,
) -> dict[str, Any]:
    """Authorize deterministic finalization retry for one retained request."""
    command = ["retry-finalization", task_id, "--request-id", request_id]
    try:
        ok, state = task_store.retry_finalize_failed(
            repo,
            task_id,
            runner=runner,
            request_id=request_id,
            actor=actor,
            host_lane=host_lane,
            supervisor_lost=supervisor_lost,
        )
    except task_store.TaskStoreError as exc:
        return {
            "ok": False,
            "returncode": 1,
            "command": command,
            "stdout": "",
            "stderr": str(exc),
        }
    return {
        "ok": ok,
        "returncode": 0 if ok else 1,
        "command": command,
        "stdout": json.dumps({"task_id": task_id, "status": state}, ensure_ascii=False),
        "stderr": "" if ok else state,
    }


ACCEPTED_OUTCOME_RECEIPT_SCHEMA = "aiworkhub.accepted_outcome_receipt.v1"
VALIDATION_FAILED_CORRECTION_ORIGIN = "validation_failed"
MANAGER_GATE_EVIDENCE_CORRECTION_ORIGIN = "manager_gate_evidence"
CORRECTION_ORIGINS = frozenset(
    {VALIDATION_FAILED_CORRECTION_ORIGIN, MANAGER_GATE_EVIDENCE_CORRECTION_ORIGIN}
)


def _canonical_json_hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


def _manager_correction_shape(
    correction: Any, sealed_paths: list[str], sealed_hashes: dict[str, Any]
) -> tuple[dict[str, str | None] | None, str]:
    """The corrected digests one receipt's ``manager_correction`` declares.

    Returns ``({path: corrected_digest}, "")`` when the optional object is
    well-formed and consistent with the SEALED candidate it was applied to, and
    ``(None, reason)`` otherwise. Each touched path must be one the candidate
    changed, its declared candidate digest must be the sealed candidate digest,
    and the corrected digest must differ from it: an object that claims to have
    corrected bytes nobody sealed, or to have changed nothing, is malformed
    rather than merely unverified (NF-2026-01436).
    """
    if not isinstance(correction, dict):
        return None, "accepted_outcome_receipt_manager_correction_malformed"
    fields = {
        "patch_sha256", "finding_ids", "paths",
        "candidate_path_hashes", "corrected_path_hashes", "reason",
    }
    # NF-2026-01845: ``correction_origin`` is optional, and its only legal
    # values are the validation_failed and (NF-2026-01935) manager_gate_evidence
    # origins.
    if "correction_origin" in correction:
        if correction["correction_origin"] not in CORRECTION_ORIGINS:
            return None, "accepted_outcome_receipt_manager_correction_malformed"
        fields = fields | {"correction_origin"}
    # NF-2026-01935: the optional, sorted manager-measured evidence list.
    if "manager_evidence" in correction:
        evidence = correction["manager_evidence"]
        if (
            not isinstance(evidence, list)
            or not evidence
            or any(
                not isinstance(entry, dict)
                or set(entry) != {"path", "sha256"}
                or not isinstance(entry["path"], str)
                or not entry["path"]
                or not _is_hex_digest(entry["sha256"])
                for entry in evidence
            )
            or evidence
            != sorted(evidence, key=lambda entry: (entry["path"], entry["sha256"]))
        ):
            return None, "accepted_outcome_receipt_manager_correction_malformed"
        fields = fields | {"manager_evidence"}
    # NF-2026-02241: the optional, sorted corrected paths an allowed_writes
    # amendment admitted from OUTSIDE the sealed candidate. Each was patched
    # against its canonical bytes, so it must not be a sealed path and its
    # candidate digest is that canonical baseline digest, not a sealed one.
    amended: set[str] = set()
    if "amended_paths" in correction:
        listed = correction["amended_paths"]
        if (
            not isinstance(listed, list)
            or not listed
            or any(not isinstance(value, str) or not value for value in listed)
            or listed != sorted(set(listed))
        ):
            return None, "accepted_outcome_receipt_manager_correction_malformed"
        amended = set(listed)
        fields = fields | {"amended_paths"}
    # NF-2026-01103: the optional digest of a manager-measured {command,
    # failing_output} (NF-2026-02304). It is the only thing that lets a
    # correction name no finding, so it must be a bare 64-hex digest.
    measured_sha256 = correction.get("manager_measured_sha256")
    if "manager_measured_sha256" in correction:
        if (
            not isinstance(measured_sha256, str)
            or measured_sha256.startswith("sha256:")
            or not _is_hex_digest(measured_sha256)
        ):
            return None, "accepted_outcome_receipt_manager_correction_malformed"
        fields = fields | {"manager_measured_sha256"}
    if set(correction) != fields:
        return None, "accepted_outcome_receipt_manager_correction_malformed"
    paths = correction.get("paths")
    finding_ids = correction.get("finding_ids")
    candidate = correction.get("candidate_path_hashes")
    corrected = correction.get("corrected_path_hashes")
    if (
        not _is_hex_digest(correction.get("patch_sha256"))
        or not isinstance(correction.get("reason"), str)
        or not isinstance(finding_ids, list)
        or (not finding_ids and "manager_measured_sha256" not in correction)
        or any(not isinstance(value, str) or not value for value in finding_ids)
        or finding_ids != sorted(set(finding_ids))
        or not isinstance(paths, list)
        or not paths
        or any(not isinstance(value, str) or not value for value in paths)
        or paths != sorted(set(paths))
        or not amended <= set(paths)
        or not isinstance(candidate, dict)
        or not isinstance(corrected, dict)
        or paths != sorted(candidate)
        or paths != sorted(corrected)
        or any(
            # NF-2026-01104: a ``None`` digest is a path absent on that side --
            # a created path (amended, absent at baseline) or a deleted sealed
            # path (absent after the correction). None on both is a no-op.
            not (
                _is_hex_digest(candidate[relative])
                or (candidate[relative] is None and relative in amended)
            )
            or not (
                _is_hex_digest(corrected[relative])
                or (corrected[relative] is None and relative not in amended)
            )
            or candidate[relative] == corrected[relative]
            or (
                relative in sealed_paths
                if relative in amended
                else (
                    relative not in sealed_paths
                    or candidate[relative] != sealed_hashes.get(relative)
                )
            )
            for relative in paths
        )
    ):
        return None, "accepted_outcome_receipt_manager_correction_malformed"
    # NF-2026-01935: every ``manager:`` id names exactly one cited evidence
    # entry, the manager_gate_evidence origin cites evidence, and cited
    # evidence always carries an origin.
    named_evidence = {
        finding_id for finding_id in finding_ids if finding_id.startswith("manager:")
    }
    cited_evidence = {
        f"manager:{entry['path']}@{entry['sha256']}"
        for entry in correction.get("manager_evidence") or ()
    }
    origin = correction.get("correction_origin")
    if (
        named_evidence != cited_evidence
        or (origin == MANAGER_GATE_EVIDENCE_CORRECTION_ORIGIN and not cited_evidence)
        or (cited_evidence and origin is None)
    ):
        return None, "accepted_outcome_receipt_manager_correction_malformed"
    return {
        relative: None if corrected[relative] is None else str(corrected[relative])
        for relative in paths
    }, ""


def _promotion_merge_shape(
    merge: Any, sealed_paths: list[str], accepted_hashes: dict[str, Any]
) -> tuple[dict[str, str] | None, str]:
    """The merged digests one receipt's ``promotion_merge`` declares.

    Returns ``({path: merged_digest}, "")`` when the optional object is
    well-formed and consistent with the candidate the promotion merged, and
    ``(None, reason)`` otherwise. Each merged path must be one the candidate
    changed, and its declared candidate digest must be the digest accept
    promoted from -- ``accepted_hashes``, the sealed digests with any manager
    correction applied -- because the three-way merge consumed exactly those
    bytes and canonical holds what it wrote (NF-2026-01518).
    """
    if not isinstance(merge, dict):
        return None, "accepted_outcome_receipt_promotion_merge_malformed"
    if set(merge) != {"paths", "candidate_path_hashes", "merged_path_hashes"}:
        return None, "accepted_outcome_receipt_promotion_merge_malformed"
    paths = merge.get("paths")
    candidate = merge.get("candidate_path_hashes")
    merged = merge.get("merged_path_hashes")
    if (
        not isinstance(paths, list)
        or not paths
        or any(not isinstance(value, str) or not value for value in paths)
        or paths != sorted(set(paths))
        or not isinstance(candidate, dict)
        or not isinstance(merged, dict)
        or paths != sorted(candidate)
        or paths != sorted(merged)
        or any(
            not _is_hex_digest(candidate[relative])
            or not _is_hex_digest(merged[relative])
            or relative not in sealed_paths
            or candidate[relative] != accepted_hashes.get(relative)
            for relative in paths
        )
    ):
        return None, "accepted_outcome_receipt_promotion_merge_malformed"
    return {relative: str(merged[relative]) for relative in paths}, ""


HAND_PROMOTION_FIELDS = frozenset({"commit_sha", "reason", "actor", "commit_paths"})
HAND_PROMOTION_MALFORMED = "accepted_outcome_receipt_hand_promotion_malformed"


def _hand_promotion_shape(
    promotion: Any,
    promoted_paths: list[str],
    landed_hashes: Any,
    allowed_writes: Any,
    *,
    exclusive_with: set[str],
) -> tuple[dict[str, str | None] | None, str]:
    """The landed digests one receipt's ``hand_promotion`` declares (NF-2026-02524).

    Returns ``({path: canonical_digest_or_None}, "")`` when the optional object
    is well-formed: exactly ``commit_sha`` (a safe git object name), a
    non-blank ``reason`` and ``actor``, and ``commit_paths`` -- sorted, unique,
    equal to the receipt's ``promoted_paths``, each inside the card's
    ``allowed_writes`` -- with ``changed_path_hashes`` keyed by exactly those
    paths (``None`` for a path the commit deleted). It never combines with a
    ``manager_correction`` or ``promotion_merge``. ``(None, reason)`` otherwise.
    The ancestry and canonical-bytes facts are proven by the launcher before
    the receipt is built; the canonical-bytes pass of the caller re-binds the
    digests to the tree at accept time.
    """
    from .sdlc_attribution import safe_git_oid, safe_repo_relative_path
    from .semantic_edit import path_is_allowed

    if exclusive_with or not isinstance(promotion, dict):
        return None, HAND_PROMOTION_MALFORMED
    if set(promotion) != HAND_PROMOTION_FIELDS:
        return None, HAND_PROMOTION_MALFORMED
    commit_sha = promotion.get("commit_sha")
    reason = promotion.get("reason")
    actor = promotion.get("actor")
    commit_paths = promotion.get("commit_paths")
    if (
        not isinstance(commit_sha, str)
        or not safe_git_oid(commit_sha)
        or not isinstance(reason, str)
        or not reason.strip()
        or not isinstance(actor, str)
        or not actor.strip()
        or not isinstance(commit_paths, list)
        or not commit_paths
        or any(not isinstance(value, str) or not value for value in commit_paths)
        or commit_paths != sorted(set(commit_paths))
        or commit_paths != promoted_paths
        or not isinstance(landed_hashes, dict)
        or sorted(landed_hashes) != commit_paths
        or any(
            not safe_repo_relative_path(relative)
            or not path_is_allowed(relative, allowed_writes)
            or (
                landed_hashes[relative] is not None
                and not _is_hex_digest(landed_hashes[relative])
            )
            for relative in commit_paths
        )
    ):
        return None, HAND_PROMOTION_MALFORMED
    return {
        relative: None if landed_hashes[relative] is None else str(landed_hashes[relative])
        for relative in commit_paths
    }, ""


def _is_hex_digest(value: Any) -> bool:
    """True when ``value`` is one bare or ``sha256:``-prefixed sha256 digest."""
    if not isinstance(value, str):
        return False
    bare = value.removeprefix("sha256:")
    return len(bare) == 64 and all(char in "0123456789abcdef" for char in bare)


def _validate_accepted_outcome_receipt(
    repo: Path,
    card: dict[str, Any],
    task_id: str,
    request_id: str,
    receipt: dict[str, Any] | None,
    *,
    require_canonical_bytes: bool = True,
    sealed_evidence: bool = True,
) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(receipt, dict):
        return None, "accepted_outcome_receipt_missing"
    required = ACCEPTED_OUTCOME_RECEIPT_FIELDS
    # ``manager_correction`` (NF-2026-01436), ``promotion_merge``
    # (NF-2026-01518) and ``hand_promotion`` (NF-2026-02524) are the OPTIONAL
    # fields, named once in needfix_store (NF-2026-03082). A receipt without
    # them is validated exactly as before, down to the error string; a receipt
    # with any must also carry a well-formed one.
    optional = ACCEPTED_OUTCOME_RECEIPT_OPTIONAL_FIELDS & set(receipt)
    if (
        set(receipt) != required | optional
        or receipt.get("schema_id") != ACCEPTED_OUTCOME_RECEIPT_SCHEMA
    ):
        return None, "accepted_outcome_receipt_malformed"
    digest_fields = (
        receipt.get("receipt_id"),
        receipt.get("attempt_artifact_manifest_id"),
        receipt.get("repository_revision"),
    )
    promoted_paths = receipt.get("promoted_paths")
    if (
        not isinstance(receipt.get("task_id"), str)
        or not isinstance(receipt.get("request_id"), str)
        or not isinstance(receipt.get("claim_epoch"), int)
        or isinstance(receipt.get("claim_epoch"), bool)
        or not isinstance(receipt.get("base_oid"), str)
        or not receipt.get("base_oid")
        or not isinstance(promoted_paths, list)
        or any(not isinstance(path, str) for path in promoted_paths)
        or promoted_paths != sorted(set(promoted_paths))
        or not isinstance(receipt.get("changed_path_hashes"), dict)
        or any(
            not isinstance(raw_digest, str)
            or len(raw_digest.removeprefix("sha256:")) != 64
            or any(
                char not in "0123456789abcdef"
                for char in raw_digest.removeprefix("sha256:")
            )
            for raw_digest in digest_fields
        )
    ):
        return None, "accepted_outcome_receipt_malformed"
    if not sealed_evidence:
        # NF-2026-02765: a LATER request now owns ``terminal_review`` and the
        # claim epoch, so the accepting request's sealed packet is gone. The
        # receipt was validated against that packet in the accept transaction;
        # here it must bind this task and request and recompute its own digests.
        if receipt.get("task_id") != task_id or receipt.get("request_id") != request_id:
            return None, "accepted_outcome_receipt_identity_mismatch"
        own_hashes = dict(receipt["changed_path_hashes"])
        if sorted(own_hashes) != promoted_paths:
            return None, "accepted_outcome_receipt_promoted_set_mismatch"
        own_reason = _receipt_digest_refusal(receipt, receipt["base_oid"], own_hashes)
        return (None, own_reason) if own_reason else (dict(receipt), "")
    terminal = card.get("terminal_review") or {}
    sealed = terminal.get("evidence") or {}
    paths = sorted(str(path) for path in (sealed.get("changed_paths") or []))
    hashes = sealed.get("changed_path_hashes")
    manifest = sealed.get("attempt_artifact_manifest")
    workspace = sealed.get("workspace") or {}
    if not isinstance(hashes, dict) or not isinstance(manifest, dict):
        return None, "accepted_outcome_receipt_sealed_evidence_missing"
    # Without a correction or a merge this IS the sealed candidate map, so
    # every comparison below is byte-identical to the pre-NF-2026-01436
    # behaviour.
    expected_hashes: dict[str, Any] = hashes
    # The promoted set is the sealed set, plus (NF-2026-02241) exactly the
    # unsealed paths the correction lists in ``amended_paths``.
    promoted_expected = paths
    if "manager_correction" in optional:
        corrected, correction_error = _manager_correction_shape(
            receipt.get("manager_correction"), paths, hashes
        )
        if corrected is None:
            return None, correction_error
        expected_hashes = {**hashes, **corrected}
        amended_paths = receipt["manager_correction"].get("amended_paths") or []
        if amended_paths:
            promoted_expected = sorted(set(paths) | set(amended_paths))
    # NF-2026-03052: promotion drops no-op paths (created then deleted, or
    # restored by a correction), so the receipt omits them. Apply the SAME
    # predicate (one definition, in promotion_merge) to the sealed-or-corrected
    # digests; a path that really differs from its baseline is kept.
    from .promotion_merge import drop_noop_sealed_hashes
    from .tree_baseline_projection import resolved_workspace_metadata

    try:
        # NF-2026-03151: the sealed workspace stores a stand-in for a big map.
        kept_hashes = drop_noop_sealed_hashes(
            resolved_workspace_metadata(workspace).get("parent_baseline"), expected_hashes
        )
    except ValueError:
        # Unresolvable parent_baseline: drop nothing, the stricter result.
        kept_hashes = dict(expected_hashes)
    dropped = set(expected_hashes) - set(kept_hashes)
    promoted_expected = [path for path in promoted_expected if path not in dropped]
    expected_hashes = kept_hashes
    if "promotion_merge" in optional:
        # Each merge consumed the sealed-or-corrected bytes and canonical holds
        # what it wrote: sealed + corrected + merged (NF-2026-01518).
        merged, merge_error = _promotion_merge_shape(
            receipt.get("promotion_merge"), paths, expected_hashes
        )
        if merged is None:
            return None, merge_error
        expected_hashes = {**expected_hashes, **merged}
    if "hand_promotion" in optional:
        # NF-2026-02524: the manager landed the candidate by hand, so the
        # promoted set is the commit's own paths and canonical holds the bytes
        # that commit (and HEAD) carry -- never the sealed candidate's. It is
        # exclusive with the other two optional objects.
        landed, hand_error = _hand_promotion_shape(
            receipt.get("hand_promotion"),
            promoted_paths,
            receipt.get("changed_path_hashes"),
            card.get("allowed_writes"),
            exclusive_with=optional - {"hand_promotion"},
        )
        if landed is None:
            return None, hand_error
        expected_hashes = landed
        promoted_expected = list(promoted_paths)
    expected = {
        "schema_id": ACCEPTED_OUTCOME_RECEIPT_SCHEMA,
        "task_id": task_id,
        "request_id": request_id,
        "claim_epoch": int(card.get("claim_epoch") or 0),
        "base_oid": str(workspace.get("base_oid") or ""),
        "promoted_paths": promoted_expected,
        "changed_path_hashes": expected_hashes,
        "attempt_artifact_manifest_id": _canonical_json_hash(manifest),
    }
    if any(receipt.get(key) != value for key, value in expected.items()):
        return None, "accepted_outcome_receipt_identity_mismatch"
    canonical_hashes: dict[str, str | None] = {}
    if not require_canonical_bytes:
        # NF-2026-02569: readiness of a dependency is a fact about ITS accept,
        # sealed in its own evidence. Today's canonical bytes may legitimately
        # differ once a later accepted card rewrote a promoted path, so the
        # revision is recomputed from the receipt's own (identity-checked)
        # hashes instead; every other binding below stays in force.
        canonical_hashes = dict(receipt["changed_path_hashes"])
        if sorted(canonical_hashes) != promoted_expected:
            return None, "accepted_outcome_receipt_promoted_set_mismatch"
    else:
        for relative in promoted_expected:
            path = repo / relative
            canonical_hashes[relative] = (
                hashlib.sha256(path.read_bytes()).hexdigest()
                if path.is_file() and not path.is_symlink() else None
            )
        if canonical_hashes != expected_hashes:
            return None, "accepted_outcome_receipt_canonical_hash_mismatch"
    digest_reason = _receipt_digest_refusal(receipt, expected["base_oid"], canonical_hashes)
    if digest_reason:
        return None, digest_reason
    return dict(receipt), ""


def _receipt_digest_refusal(
    receipt: dict[str, Any], base_oid: str, changed_path_hashes: dict[str, Any]
) -> str:
    """``""`` when the receipt's own revision and id digests recompute, else the named reason."""
    revision = "sha256:" + _canonical_json_hash({
        "base_oid": base_oid, "changed_path_hashes": changed_path_hashes,
    })
    if receipt.get("repository_revision") != revision:
        return "accepted_outcome_receipt_revision_mismatch"
    unsigned = dict(receipt)
    receipt_id = str(unsigned.pop("receipt_id", ""))
    if receipt_id != "sha256:" + _canonical_json_hash(unsigned):
        return "accepted_outcome_receipt_id_mismatch"
    return ""


def _accepted_request_survived_later_request(
    dependency: dict[str, Any], receipt: Any
) -> bool:
    """True when ``receipt`` is the card's recorded accept and a LATER request holds the card.

    NF-2026-02765: an accepted card that was re-claimed (an auto-returned or
    ``validation_failed`` retry) no longer carries the accepting request's
    sealed ``terminal_review`` packet, and its lifecycle left ``finished``.
    Its accepted outcome is still recorded: ``accepted_request_id`` names the
    request the receipt was minted for. A card that was never accepted has no
    receipt and is never matched here.
    """
    if not isinstance(receipt, dict):
        return False
    accepted_request = str(dependency.get("accepted_request_id") or "").strip()
    receipt_request = str(receipt.get("request_id") or "").strip()
    if not accepted_request or accepted_request != receipt_request:
        return False
    if task_store.canonical_status(dependency) not in {"finished", "archived"}:
        return True
    terminal = dependency.get("terminal_review")
    terminal = terminal if isinstance(terminal, dict) else {}
    evidence = terminal.get("evidence")
    identity = evidence.get("request_identity") if isinstance(evidence, dict) else None
    terminal_request = str(
        terminal.get("request_id")
        or (identity.get("request_id") if isinstance(identity, dict) else "")
        or ""
    ).strip()
    return bool(terminal_request) and terminal_request != receipt_request


def _correction_accepted_from_validation_failed(card: dict[str, Any], receipt: Any) -> bool:
    """True when ``card`` stopped at validation_failed and ``receipt`` corrects it.

    NF-2026-01845: only a receipt declaring a validation_failed-origin
    ``manager_correction`` admits a validation_failed candidate.
    """
    terminal = card.get("terminal_review")
    terminal = terminal if isinstance(terminal, dict) else {}
    correction = receipt.get("manager_correction") if isinstance(receipt, dict) else None
    return (
        str(terminal.get("substatus") or "") == "validation_failed"
        and isinstance(correction, dict)
        and correction.get("correction_origin") == VALIDATION_FAILED_CORRECTION_ORIGIN
    )


HAND_PROMOTION_CONFLICT_SUBSTATUS = "promotion_conflict"


def hand_promotion_admits_substatus(terminal_substatus: Any, hand_promotion: Any) -> bool:
    """THE predicate that lets a ``hand_promotion`` admit a non-review_ready card.

    NF-2026-03285: exactly ``promotion_conflict`` -- a candidate the finalizer
    could not merge, so its declared validations never ran -- and only when a
    hand-promotion payload (the accept's validated payload, or the receipt's own
    ``hand_promotion`` object) is present. One definition for the accept's
    substatus and deterministic-verification refusals, the reviewer fold and
    ``accept_review`` below; every other substatus stays refused.
    """
    return (
        str(terminal_substatus or "") == HAND_PROMOTION_CONFLICT_SUBSTATUS
        and isinstance(hand_promotion, dict)
        and bool(hand_promotion)
    )


def _receipt_sealed_card(
    card: dict[str, Any], receipt: Any, attempt_artifact_manifest: Any
) -> dict[str, Any]:
    """The card whose sealed evidence ``receipt`` is validated against.

    The one definition shared by ``accept_review`` and the readiness predicate
    (NF-2026-02800). A validation_failed packet seals no attempt-artifact
    manifest, so a validation_failed-origin correction-accept binds the
    launcher-verified one -- passed to accept as ``evidence`` and persisted as
    ``accept_evidence`` -- still hash-bound by ``attempt_artifact_manifest_id``.
    Every other card is returned unchanged; the stored card is never mutated.
    """
    terminal_now = card.get("terminal_review")
    hand_admitted = hand_promotion_admits_substatus(
        str(terminal_now.get("substatus") or "") if isinstance(terminal_now, dict) else "",
        receipt.get("hand_promotion") if isinstance(receipt, dict) else None,
    )  # NF-2026-03285: a hand-promoted promotion_conflict seals no manifest either
    if not _correction_accepted_from_validation_failed(card, receipt) and not hand_admitted:
        return card
    terminal_review = card["terminal_review"]
    evidence = terminal_review.get("evidence")
    sealed_evidence = dict(evidence) if isinstance(evidence, dict) else {}
    if not isinstance(sealed_evidence.get("attempt_artifact_manifest"), dict):
        sealed_evidence["attempt_artifact_manifest"] = attempt_artifact_manifest
    return {**card, "terminal_review": {**terminal_review, "evidence": sealed_evidence}}


def dependency_acceptance_refusal(
    repo: Path, dependency_id: str, dependency: dict[str, Any] | None
) -> str:
    """Return ``""`` when ``dependency`` carries an accepted outcome, else the named reason.

    The one dependency-readiness predicate (NF-2026-02569): the launch gate,
    the plan snapshot, the collision scan and the retention archive fence all
    reach it through ``core._card_dependencies_have_accepted_outcomes`` or
    ``launch_dependency_gate``. A bare ``finished`` projection is not
    acceptance; the receipt must validate against the dependency's own sealed
    evidence. Live canonical bytes are NOT required to still equal the
    promoted hashes -- a later accept may have rewritten them.

    NF-2026-02765: a card accepted by request R and later re-claimed by a
    request R2 is judged by R's receipt (``accepted_request_id``), never by
    R2's packet or the card's current lifecycle.
    """
    if not isinstance(dependency, dict):
        return "dependency_unknown"
    status = task_store.canonical_status(dependency)
    # NF-2026-02580: a card archived AFTER its accept (NF closure, retention) keeps its
    # accepted outcome -- the receipt below decides; archived without accept stays refused.
    archived_accept = status == "archived" and isinstance(dependency.get("accept_evidence"), dict)
    # NF-2026-02633: archived by a supersede (no accept of its own) -> its successor decides.
    if dependency_successor.successor_id(dependency):
        return dependency_successor.successor_refusal(
            repo, dependency_id, dependency, dependency_acceptance_refusal
        )
    accept_evidence = dependency.get("accept_evidence")
    receipt = (
        accept_evidence.get("accepted_outcome_receipt")
        if isinstance(accept_evidence, dict)
        else None
    )
    later_request = _accepted_request_survived_later_request(dependency, receipt)
    if status != "finished" and not archived_accept and not later_request:
        return f"dependency_not_finished:{status}"
    request_id = (
        str(receipt.get("request_id") or "").strip() if isinstance(receipt, dict) else ""
    )
    if not request_id:
        return "accepted_outcome_receipt_missing"
    # NF-2026-02800: judge the receipt against the SAME sealed evidence the
    # accept transaction bound (a validation_failed correction-accept adds the
    # launcher-verified manifest persisted in accept_evidence).
    judged = _receipt_sealed_card(
        dependency,
        receipt,
        accept_evidence.get("attempt_artifact_manifest")
        if isinstance(accept_evidence, dict)
        else None,
    )
    validated, reason = _validate_accepted_outcome_receipt(
        repo, judged, dependency_id, request_id, receipt,
        require_canonical_bytes=False, sealed_evidence=not later_request,
    )
    if validated is None:
        return reason or "accepted_outcome_receipt_invalid"
    return ""


def accept_review(
    repo: Path,
    task_id: str,
    *,
    runner: str,
    topic: str,
    request_id: str,
    evidence: dict[str, Any] | None = None,
    accepted_outcome_receipt: dict[str, Any] | None = None,
    allowed_writes_amendment: list[str] | None = None,
    amendment_actor: str = "",
) -> dict[str, Any]:
    """Coordinator-only promotion finalize: ``review`` -> ``finished``.

    This is the sole authority that may move a review-first request's task
    out of ``review`` after ``ProcessManager.accept_review`` has already
    re-run scope/required-output/validation gates and promoted the exact,
    hash-verified changed paths into this bound ``repo``. Every identity
    check here re-derives from the canonical row read under the same write
    transaction (never a stale caller-supplied copy), so a concurrent
    accept-review call for a different request can never race this one into
    finishing the task twice. Idempotent: retrying the exact same
    already-finished request returns ``ok: True`` with ``already_accepted``;
    a different request retried against an already-finished task fails
    closed instead of silently re-finishing it.

    ``allowed_writes_amendment`` (NF-2026-03389) adds exact, already judged paths
    to the card before the receipt is checked and is stored by the same UPDATE:
    a refusal widens nothing.
    """
    command = [
        "accept-review", task_id, "--runner", runner, "--topic", topic,
        "--request-id", request_id,
    ]
    now = datetime.now(timezone.utc).isoformat()
    from . import task_store_compaction  # local import: cycle-safe, outside the write

    try:
        _readiness, db_path = task_store._require_ready(repo)
        conn = task_store._connect(db_path)
    except task_store.TaskStoreError as exc:
        return {"ok": False, "returncode": 1, "command": command, "stdout": "", "stderr": str(exc)}
    try:
        row = conn.execute(
            "SELECT runner, topic, status, worker_status, claimed_by, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            conn.rollback()
            return {
                "ok": False, "returncode": 1, "command": command, "stdout": "",
                "stderr": f"task_not_found:{task_id}",
            }
        if row["runner"] != runner or _effective_topic(row) != topic:
            conn.rollback()
            return {
                "ok": False, "returncode": 1, "command": command, "stdout": "",
                "stderr": f"identity_mismatch:task_id={task_id}",
            }
        if row["claimed_by"] != runner:
            conn.rollback()
            return {
                "ok": False, "returncode": 1, "command": command, "stdout": "",
                "stderr": f"claim_mismatch:claimed_by={row['claimed_by']}",
            }
        try:
            card = json.loads(row["card_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            card = {}
        if not isinstance(card, dict):
            card = {}
        status = str(row["status"] or "")
        worker_status = str(row["worker_status"] or "")
        if status == "finished" or worker_status == "done":
            already = str(card.get("accepted_request_id") or "") == request_id
            persisted_evidence = card.get("accept_evidence") or {}
            persisted_receipt = (
                persisted_evidence.get("accepted_outcome_receipt")
                if isinstance(persisted_evidence, dict)
                else None
            )
            conn.rollback()
            return {
                "ok": already,
                "returncode": 0 if already else 1,
                "command": command,
                "stdout": json.dumps(
                    {
                        "task_id": task_id,
                        "already_accepted": already,
                        "accepted_outcome_receipt": (
                            persisted_receipt if already else None
                        ),
                    },
                    ensure_ascii=False,
                ),
                "stderr": "" if already else "task_already_finished_by_other_request",
            }
        terminal_review = card.get("terminal_review") or {}
        terminal_substatus = str(terminal_review.get("substatus") or "")
        # NF-2026-01845: a validation_failed candidate is admitted only when
        # the receipt itself declares a validation_failed-origin correction.
        from_validation_failed = _correction_accepted_from_validation_failed(
            card, accepted_outcome_receipt
        )
        # NF-2026-03285: the receipt's own ``hand_promotion`` admits a
        # promotion_conflict candidate, through the one shared predicate.
        if (
            terminal_substatus != "review_ready"
            and not from_validation_failed
            and not hand_promotion_admits_substatus(
                terminal_substatus,
                accepted_outcome_receipt.get("hand_promotion")
                if isinstance(accepted_outcome_receipt, dict)
                else None,
            )
        ):
            conn.rollback()
            return {
                "ok": False, "returncode": 1, "command": command, "stdout": "",
                "stderr": "terminal_substatus_not_review_ready:" + terminal_substatus,
            }
        request_identity = (terminal_review.get("evidence") or {}).get("request_identity") or {}
        if str(request_identity.get("request_id") or "") != request_id:
            conn.rollback()
            return {
                "ok": False, "returncode": 1, "command": command, "stdout": "",
                "stderr": "request_identity_mismatch",
            }
        if status != "review" or worker_status != "review":
            conn.rollback()
            return {
                "ok": False, "returncode": 1, "command": command, "stdout": "",
                "stderr": f"task_not_reviewable:status={status}:worker_status={worker_status}",
            }
        if allowed_writes_amendment:
            try:
                task_store.apply_allowed_writes_amendment(
                    card, allowed_writes_amendment,
                    actor=amendment_actor or runner, request_id=request_id,
                )
            except ValueError as exc:
                conn.rollback()
                return {
                    "ok": False, "returncode": 1, "command": command, "stdout": "",
                    "stderr": str(exc),
                }
        # The sealed validation_failed evidence omits the attempt-artifact
        # manifest, which the launcher verified from disk and passes here; it
        # is persisted in accept_evidence, where the readiness predicate
        # re-binds the very same one (NF-2026-02800).
        receipt_card = _receipt_sealed_card(
            card,
            accepted_outcome_receipt,
            evidence.get("attempt_artifact_manifest") if isinstance(evidence, dict) else None,
        )
        receipt, receipt_error = _validate_accepted_outcome_receipt(
            repo, receipt_card, task_id, request_id, accepted_outcome_receipt
        )
        if receipt is None:
            conn.rollback()
            return {
                "ok": False,
                "returncode": 1,
                "command": command,
                "stdout": "",
                "stderr": receipt_error,
            }
        if not isinstance(evidence, dict) or "accepted_outcome_receipt" in evidence:
            conn.rollback()
            return {
                "ok": False, "returncode": 1, "command": command, "stdout": "",
                "stderr": "accept_evidence_malformed",
            }
        acceptance_evidence = dict(evidence)
        acceptance_evidence["accepted_outcome_receipt"] = receipt
        card["accepted_request_id"] = request_id
        card["accepted_by"] = runner
        card["accepted_at"] = now
        card["accept_evidence"] = acceptance_evidence
        update = conn.execute(
            "UPDATE tasks SET status='finished', worker_status='done', "
            "completed_at=COALESCE(NULLIF(completed_at, ''), ?), updated_at=?, card_json=? "
            "WHERE task_id=? AND runner IS ? AND topic IS ? AND status IS ? "
            "AND worker_status IS ? AND claimed_by IS ? AND card_json IS ?",
            (
                now,
                now,
                json.dumps(card, ensure_ascii=False, sort_keys=True),
                task_id,
                row["runner"],
                row["topic"],
                row["status"],
                row["worker_status"],
                row["claimed_by"],
                row["card_json"],
            ),
        )
        if update.rowcount != 1:
            conn.rollback()
            return {
                "ok": False,
                "returncode": 1,
                "command": command,
                "stdout": "",
                "stderr": "accept_review_preimage_changed",
            }
        # NF-2026-02106: the event row duplicates card["accept_evidence"], so
        # its bulky evidence blocks are stored as identities; the card keeps
        # them full. request_id and accepted_outcome_receipt stay verbatim.
        conn.execute(
            "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
            (
                task_id, "accept_review", runner,
                json.dumps(
                    task_store_compaction.bound_event_payload(
                        "accept_review", {"request_id": request_id, **acceptance_evidence}
                    ),
                    ensure_ascii=False, default=str, sort_keys=True,
                ),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    card2 = task_store.get_task(repo, task_id)
    stdout = json.dumps(card2, ensure_ascii=False, default=str) if card2 else ""
    return {"ok": True, "returncode": 0, "command": command, "stdout": stdout, "stderr": ""}


def archive_task(
    repo: Path,
    task_id: str,
    *,
    actor: str,
    reason: str = "",
    supersede: bool = False,
) -> dict[str, Any]:
    operation = "superseded" if supersede else "archived"
    command = [operation, task_id, "--actor", actor]
    try:
        ok, state = task_store.archive_task(
            repo,
            task_id,
            actor=actor,
            reason=reason,
            allow_processing=supersede,
            operation=operation,
        )
    except task_store.TaskStoreError as exc:
        return {"ok": False, "returncode": 1, "command": command, "stdout": "", "stderr": str(exc)}
    return {
        "ok": ok,
        "returncode": 0 if ok else 1,
        "command": command,
        "stdout": json.dumps({"task_id": task_id, "status": state}, ensure_ascii=False),
        "stderr": "" if ok else state,
    }


# Batch archive surface. Measured: 210 single-id archive calls in 27 manager
# sessions (62% of all assistant turns were pure tool relays), each re-sending
# the whole manager context to the provider for a 195-byte envelope. The loop
# runs here under the same per-item write gate the single form uses; each
# item keeps its own audit event and its own receipt, so one refusal never
# hides behind an all-or-nothing reply.
MAX_ARCHIVE_BATCH = 200
ARCHIVE_SELECTOR_FIELDS = ("status", "topic", "older_than_hours", "task_id_prefix")
_ARCHIVE_SELECTION_SCAN_LIMIT = 5000


def archive_receipt(task_id: str, result: Any) -> dict[str, Any]:
    """Project one archive envelope (``archive_task``/``core.archive_task``)
    to a per-id receipt ``{task_id, ok, status_after, error?}``."""

    if not isinstance(result, dict):
        return {"task_id": task_id, "ok": False, "status_after": None, "error": "archive_result_invalid"}
    ok = bool(result.get("ok"))
    status_after = None
    stdout = result.get("stdout")
    if isinstance(stdout, str) and stdout:
        try:
            payload = json.loads(stdout)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            status_after = payload.get("status")
    receipt: dict[str, Any] = {"task_id": task_id, "ok": ok, "status_after": status_after}
    if not ok:
        receipt["error"] = str(
            result.get("stderr") or result.get("error") or "archive_failed"
        )[:300]
    return receipt


def _parse_iso_timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def select_archivable_tasks(
    repo: Path,
    *,
    status: str | None = None,
    topic: str | None = None,
    older_than_hours: float | None = None,
    task_id_prefix: str | None = None,
    limit: int = MAX_ARCHIVE_BATCH,
) -> dict[str, Any]:
    """Read-only selection of cards a batch archive would act on.

    Filters are conjunctive. Already archived/superseded rows are skipped;
    ``processing`` rows are listed under ``refused`` (the archive backend
    refuses them, ``allow_processing=False``) so a preview names them instead
    of silently dropping them. Never writes.
    """

    rows = task_store.list_tasks(repo, status=status or None, limit=_ARCHIVE_SELECTION_SCAN_LIMIT)
    now = datetime.now(timezone.utc)
    bounded_limit = max(1, min(int(limit), MAX_ARCHIVE_BATCH))
    selected: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    for row in rows:
        task_id = str(row.get("task_id") or "")
        canonical = str(row.get("status") or "")
        row_topic = str(row.get("topic") or "")
        if topic and row_topic != topic:
            continue
        if task_id_prefix and not task_id.startswith(task_id_prefix):
            continue
        if older_than_hours is not None:
            updated = _parse_iso_timestamp(row.get("updated_at"))
            if updated is None or (now - updated).total_seconds() < float(older_than_hours) * 3600.0:
                continue
        entry = {
            "task_id": task_id,
            "status": canonical,
            "topic": row_topic,
            "updated_at": row.get("updated_at"),
        }
        if canonical in ("archived", "superseded"):
            continue
        if canonical == "processing":
            refused.append({**entry, "reason": "processing_refused"})
            continue
        selected.append(entry)
    # A card an open NeedFix still holds (converted_task_id, non-terminal NF)
    # must not be archived: the NF would point at a hidden card and never
    # relaunch. One lookup for the whole batch; release = close the NF first.
    from . import needfix_store  # local import: cycle-safe

    held = needfix_store.open_needfix_ids_by_task(repo, [e["task_id"] for e in selected])
    if held:
        refused.extend(
            {**e, "reason": "needfix_held_open", "needfix_id": held[e["task_id"]]}
            for e in selected
            if e["task_id"] in held
        )
        selected = [e for e in selected if e["task_id"] not in held]
    return {
        "selected": selected[:bounded_limit],
        "selected_count": min(len(selected), bounded_limit),
        "truncated": len(selected) > bounded_limit,
        "refused": refused,
        "scanned": len(rows),
        "limit": bounded_limit,
    }


_REVIEWER_CHILD_TERMINAL_STATUSES = ("finished", "done", "archived", "superseded")


def _claim_epoch_for_request(conn: Any, task_id: str, request_id: str) -> int | None:
    """Resolve the claim epoch of one exact launch episode of ``task_id``.

    ``claim_start_exact`` writes ``{"request_id": ..., "claim_epoch": ...}`` on
    every ``claim_start``/``launch_attach`` event, and ``claim_epoch`` is only
    ever incremented for a new episode (never reset, never reused), so those
    events are a durable total order over one task's launch episodes.  Returns
    ``None`` when the episode was never recorded -- never a guess.
    """
    if not task_id or not request_id:
        return None
    try:
        rows = conn.execute(
            "SELECT payload_json FROM task_events "
            "WHERE task_id=? AND event IN ('claim_start','launch_attach') "
            "ORDER BY event_id DESC",
            (task_id,),
        ).fetchall()
    except Exception:
        return None
    for row in rows:
        try:
            payload = json.loads(row[0] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        if str(payload.get("request_id") or "") != request_id:
            continue
        epoch = payload.get("claim_epoch")
        if type(epoch) is int:
            return epoch
    return None


def _parent_claim_epoch(conn: Any, task_id: str, request_id: str) -> int | None:
    """Claim epoch of ``request_id`` on ``task_id``, or ``None`` if unknowable.

    The event log is authority.  The card is consulted only when it names this
    exact request as the live episode: a card epoch paired with a *different*
    ``launch_request_id`` describes a later relaunch and proves nothing about
    the request being disposed.
    """
    epoch = _claim_epoch_for_request(conn, task_id, request_id)
    if epoch is not None:
        return epoch
    try:
        row = conn.execute(
            "SELECT card_json FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    try:
        card = json.loads(row[0] or "{}")
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(card, dict):
        return None
    if str(card.get("launch_request_id") or "") != request_id:
        return None
    epoch = card.get("claim_epoch")
    return epoch if type(epoch) is int else None


def _reviewer_child_mismatch_reason(
    target_task_id: str,
    target_request_id: str,
    target_claim_epoch: Any,
    *,
    parent_task_id: str,
    parent_request_id: str,
    parent_claim_epoch: int | None,
) -> str | None:
    """Name why a mismatched reviewer child may not be disposed, or ``None``.

    ``None`` means exactly one thing: the child is bound to *this* parent task
    at a strictly earlier launch episode.  Its review packet was sealed against
    candidate bytes that this request no longer carries, so its verdict can
    never be verified against this or any later request -- superseding it is
    the only honest disposition, and re-binding it to the current request would
    credit an inspection that never happened.

    Every other mismatch is refused by name:

    * ``foreign_target_task`` -- another parent's child; never ours to touch.
    * ``child_claim_epoch_newer_than_parent_request`` -- a *later* episode's
      reviewer.  ``reject_review`` disposes the rejected request while a rework
      relaunch may already be in flight, and that relaunch's reviewers must
      survive (see ``_finalize_bound_reviewers`` in ``core.py``).
    * ``child_claim_epoch_equal_request_conflict`` -- one episode cannot carry
      two request ids; the binding is not trustworthy enough to act on.
    * ``*_unknown``/``*_unresolved`` -- no order, so no authority to dispose.
    """
    if target_task_id != parent_task_id:
        return "foreign_target_task"
    if not target_request_id:
        return "child_request_id_missing"
    if target_request_id == parent_request_id:
        return None
    if type(target_claim_epoch) is not int:
        return "child_claim_epoch_unknown"
    if parent_claim_epoch is None:
        return "parent_claim_epoch_unresolved"
    if target_claim_epoch > parent_claim_epoch:
        return "child_claim_epoch_newer_than_parent_request"
    if target_claim_epoch == parent_claim_epoch:
        return "child_claim_epoch_equal_request_conflict"
    return None


def disposition_reviewer_children(
    repo: Path,
    parent_task_id: str,
    *,
    verified_reviewer_task_ids: list[str],
    parent_request_id: str,
    disposition: str = "accepted",
) -> dict[str, Any]:
    """Atomically disposition exact reviewer child cards for one parent.

    When a parent candidate is accepted or rejected, every bound quality-review
    child card is disposed without deleting its immutable receipt/audit history:
    * verified (successful) reviewer tasks are finalized, preserving their
      receipts and leaving an actionable Review event.
    * redundant/failed sibling reviewer attempts are superseded so they are
      not counted in future dashboard KPIs yet remain in history.

    Idempotent: a repeat call with the same verified set updates nothing already
    finalized or superseded.  Fail-closed on identity: another task's child is
    silently skipped because it says nothing about this parent; an unordered
    episode of this task is left untouched and reported in ``refused`` and as a
    ``reviewer_child_disposition_refused`` event.  A child bound to this task at
    a strictly earlier claim epoch is superseded as ``stale_claim_episode``.
    """
    verified_set = frozenset(str(tid) for tid in (verified_reviewer_task_ids or []))
    command = [
        "disposition-reviewer-children", parent_task_id,
        "--request-id", parent_request_id, "--disposition", disposition,
    ]
    now = datetime.now(timezone.utc).isoformat()
    try:
        _readiness, db_path = task_store._require_ready(repo)
        conn = task_store._connect(db_path)
    except task_store.TaskStoreError as exc:
        return {"ok": False, "returncode": 1, "command": command, "stdout": "", "stderr": str(exc)}
    try:
        rows = conn.execute(
            "SELECT task_id, runner, topic, status, worker_status, card_json "
            "FROM tasks WHERE topic='quality_review' AND (status NOT IN ('archived'))"
        ).fetchall()
    except Exception:
        conn.rollback()
        conn.close()
        return {"ok": False, "returncode": 1, "command": command, "stdout": "",
                "stderr": "reviewer_children_query_failed"}
    # One durable episode order for this parent, resolved once.  A reviewer
    # child bound to a strictly earlier episode is provably stale; nothing else
    # is, so nothing else may be disposed on identity grounds.
    parent_claim_epoch = _parent_claim_epoch(conn, parent_task_id, parent_request_id)
    finalized: list[str] = []
    superseded: list[str] = []
    stale_superseded: list[str] = []
    skipped: list[str] = []
    refused: list[str] = []
    errors: list[str] = []
    for row in rows:
        child_task_id = str(row["task_id"] or "")
        try:
            card = json.loads(row["card_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            card = {}
        if not isinstance(card, dict):
            card = {}
        root_binding = card.get("quality_review") or {}
        terminal_review = card.get("terminal_review") or {}
        terminal_evidence = (
            terminal_review.get("evidence") or {}
            if isinstance(terminal_review, dict)
            else {}
        )
        terminal_binding = (
            terminal_evidence.get("quality_review") or {}
            if isinstance(terminal_evidence, dict)
            else {}
        )
        if not isinstance(root_binding, dict):
            root_binding = {}
        if not isinstance(terminal_binding, dict):
            terminal_binding = {}
        if root_binding and terminal_binding and root_binding != terminal_binding:
            errors.append(f"{child_task_id}:reviewer_binding_conflict")
            continue
        # Current terminal-review cards persist the authenticated target binding
        # with the terminal evidence.  Keep the root lookup for older cards, but
        # never guess when both durable representations disagree.
        binding = terminal_binding or root_binding
        target = str(binding.get("target_task_id") or "")
        target_request = str(binding.get("target_request_id") or "")
        target_epoch = binding.get("target_claim_epoch")
        child_status = str(row["status"] or "")
        child_runner = str(row["runner"] or "")
        stale_episode = False
        if target != parent_task_id or target_request != parent_request_id:
            # NF: this branch used to be a bare ``continue``.  A reviewer bound
            # to a *superseded launch episode* of this same parent was skipped
            # with no row change, no list entry and no event: the transition
            # that never happened was also never explained, and the children of
            # every relaunch were stranded in review until a human cleared them
            # by hand.  Classify the mismatch instead, and act only where the
            # durable episode order proves the child is stale.
            reason = _reviewer_child_mismatch_reason(
                target,
                target_request,
                target_epoch,
                parent_task_id=parent_task_id,
                parent_request_id=parent_request_id,
                parent_claim_epoch=parent_claim_epoch,
            )
            if reason == "foreign_target_task":
                # Another parent's child says nothing about this disposition.
                # Do not amplify every parent decision into a durable O(N) event storm.
                skipped.append(child_task_id)
                continue
            if reason is not None:
                if child_status in _REVIEWER_CHILD_TERMINAL_STATUSES:
                    # Already terminal: its own disposition event explains it,
                    # and re-emitting here would grow the log without adding a
                    # fact.
                    skipped.append(child_task_id)
                    continue
                # Refusing to dispose is itself a decision about a live card.
                # Record it by name so the stranded population is measurable.
                conn.execute(
                    "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (
                        child_task_id, "reviewer_child_disposition_refused", child_runner,
                        json.dumps({
                            "parent_task_id": parent_task_id,
                            "parent_request_id": parent_request_id,
                            "parent_claim_epoch": parent_claim_epoch,
                            "child_target_task_id": target,
                            "child_target_request_id": target_request,
                            "child_target_claim_epoch": target_epoch,
                            "child_status": child_status,
                            "disposition": disposition,
                            "reason": reason,
                        }, ensure_ascii=False, default=str, sort_keys=True),
                        now,
                    ),
                )
                refused.append(f"{child_task_id}:{reason}")
                continue
            stale_episode = True
        if child_status in _REVIEWER_CHILD_TERMINAL_STATUSES:
            skipped.append(child_task_id)
            continue
        # A stale-episode child is never finalized even if it appears in the
        # verified set: its verdict was authenticated against candidate bytes
        # this request no longer carries.
        if child_task_id in verified_set and not stale_episode:
            card["reviewer_disposition"] = {
                "parent_task_id": parent_task_id,
                "parent_request_id": parent_request_id,
                "disposition": disposition,
                "disposed_at": now,
            }
            conn.execute(
                "UPDATE tasks SET status='finished', worker_status='done', "
                "completed_at=COALESCE(NULLIF(completed_at, ''), ?), updated_at=?, card_json=? "
                "WHERE task_id=?",
                (now, now, json.dumps(card, ensure_ascii=False, sort_keys=True), child_task_id),
            )
            conn.execute(
                "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) "
                "VALUES (?,?,?,?,?)",
                (
                    child_task_id, "reviewer_child_finalized", child_runner,
                    json.dumps({
                        "parent_task_id": parent_task_id,
                        "parent_request_id": parent_request_id,
                        "disposition": disposition,
                    }, ensure_ascii=False, default=str, sort_keys=True),
                    now,
                ),
            )
            finalized.append(child_task_id)
        else:
            supersede_reason = (
                "stale_claim_episode" if stale_episode else "redundant_sibling"
            )
            card["reviewer_disposition"] = {
                "parent_task_id": parent_task_id,
                "parent_request_id": parent_request_id,
                "disposition": "superseded",
                "reason": supersede_reason,
                "disposed_at": now,
            }
            if stale_episode:
                card["reviewer_disposition"].update(
                    parent_claim_epoch=parent_claim_epoch,
                    child_target_request_id=target_request,
                    child_target_claim_epoch=target_epoch,
                )
            # Durable superseded status must remain visible through task_store.canonical_status.
            conn.execute(
                "UPDATE tasks SET status='superseded', worker_status='superseded', "
                "updated_at=?, card_json=? WHERE task_id=?",
                (now, json.dumps(card, ensure_ascii=False, sort_keys=True), child_task_id),
            )
            conn.execute(
                "INSERT INTO task_events (task_id, event, runner, payload_json, created_at) "
                "VALUES (?,?,?,?,?)",
                (
                    child_task_id, "reviewer_child_superseded", child_runner,
                    json.dumps({
                        "parent_task_id": parent_task_id,
                        "parent_request_id": parent_request_id,
                        "parent_claim_epoch": parent_claim_epoch,
                        "child_target_request_id": target_request,
                        "child_target_claim_epoch": target_epoch,
                        "disposition": "superseded",
                        "reason": supersede_reason,
                    }, ensure_ascii=False, default=str, sort_keys=True),
                    now,
                ),
            )
            superseded.append(child_task_id)
            if stale_episode:
                stale_superseded.append(child_task_id)
    conn.commit()
    conn.close()
    return {
        "ok": True,
        "returncode": 0,
        "command": command,
        "stdout": json.dumps({
            "parent_task_id": parent_task_id,
            "parent_request_id": parent_request_id,
            "parent_claim_epoch": parent_claim_epoch,
            "finalized": finalized,
            "superseded": superseded,
            "stale_superseded": stale_superseded,
            "skipped": skipped,
            "refused": refused,
            "errors": errors,
        }, ensure_ascii=False),
        "stderr": "",
    }


__all__ = [
    "show_task", "claim_start_exact", "mark_terminal_review", "mark_launch_failed", "accept_review",
    "archive_task", "disposition_reviewer_children",
]
