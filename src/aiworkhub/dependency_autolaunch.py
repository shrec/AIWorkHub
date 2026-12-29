from __future__ import annotations

import ast
import concurrent.futures
import fnmatch
import json
import os
import re
import socket
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

from . import callback_store
from . import db_writer
from . import task_plan
from .sqlite_readonly import connect_readonly


SCHEMA_ID = "aiworkhub.dependency_autolaunch_outcome.v1"

# NF-2026-00549 M4: the write-gate audit measured 3,047 launch-blocked
# entries over 40 days, re-issued in bursts of 4 per 200ms because every
# reconcile trigger re-attempted every denied launch identically.  A denial
# whose reason is deterministic for the current card configuration can only
# repeat, so it holds until the card row changes; anything else backs off
# exponentially instead of retrying on the next trigger.
#
# 2026-09-07: that vocabulary described the dominant denial class of its day
# and was never revisited.  Measured against the 286 launch_blocked events in
# the canonical store it engaged on 5 of them -- 1.7%.  It was also matched by
# bare substring containment, which fails in both directions: `runner_mismatch`
# did not cover `runner_adapter_mismatch` (a near-miss that silently cost
# coverage), while `topic_mismatch` did cover the unrelated
# `quality_review_binding_topic_mismatch` (an accidental claim).  Matching is
# now identifier-exact, and every reason a declared producer can mint must be
# either claimed here or explicitly disclaimed below --
# `test_every_launch_denial_reason_in_the_codebase_is_classified` fails on any
# reason that is neither, so a new denial can never again be silently absent.
#
# Classification rule -- read the code that RAISES the reason, never its name:
#   deterministic: every operand is a field of THIS card's row, so an identical
#                  relaunch can only reproduce the identical denial, and only a
#                  card-row change can clear it.
#   transient:     at least one operand lives outside the card row (another
#                  card's lifecycle, the filesystem, an installed executable, a
#                  live service), so a later identical attempt may succeed.
# Fail closed: a reason that cannot be PROVEN deterministic is disclaimed as
# transient.  Holding a transient denial strands a card that would have
# succeeded; leaving a deterministic one out only costs the retry it would
# have saved.
DETERMINISTIC_DENIAL_REASONS = frozenset(
    {
        # Card-identity write gate, core.py:1619-1636, reached on every
        # reconcile through claim_start_exact -> _canonical_write_gate.  Each
        # check compares the card row against itself.
        "card_scoped_task_unresolved",
        "card_scoped_identity_mismatch",
        # core.py:1621/1624/1630 -- one guard, _is_malformed_identity_token,
        # over three card fields.  Only `malformed_topic` had been claimed; its
        # two siblings were the same near-miss as runner_adapter_mismatch.
        "malformed_runner",
        "malformed_task_id",
        "malformed_topic",
        # Workforce route identity, resolved from the card's runner/model.
        "workforce_route_absent",
        "workforce_model_mismatch",
        "workforce_route_disabled",
        "workforce_route_unavailable",
        "workforce_route_risk_incapable",
        # process_launcher.py:2812-2837 _validate_adapter_identity is a total
        # pure function of (runner, adapter_id) over hardcoded allow-tuples:
        # no I/O, no clock, no external state.  `runner_adapter_mismatch` is
        # that same predicate and was missed only by prefix shape.
        "runner_mismatch",
        "runner_adapter_mismatch",
        "topic_mismatch",
        "identical_relaunch_blocked",
        # process_launcher.py:4085-4099.  Raised iff the card's topic and the
        # caller's binding disagree.  LaunchFn here is Callable[[str, str, str,
        # str], ...] and structurally cannot carry a binding, so a
        # quality_review card denies identically until its topic changes;
        # the documented recovery is launch_quality_reviewer, not a retry.
        "quality_review_binding_required",
        "quality_review_binding_topic_mismatch",
        # launch_replay_guard.py:25-83.  Every check compares two fields of the
        # SAME card (validation_only_replay_authorization against
        # rework_predecessor and claim_epoch).  No filesystem, no task events,
        # no service call -- the purest deterministic family in the set.
        "validation_only_replay_authorization_invalid",
        "validation_only_replay_episode_binding_missing",
        "validation_only_replay_task_mismatch",
        "validation_only_replay_actor_mismatch",
        "validation_only_replay_predecessor_missing",
        "validation_only_replay_predecessor_mismatch",
        "validation_only_replay_hash_manifest_mismatch",
        "validation_only_replay_hash_manifest_invalid",
        "validation_only_replay_claim_epoch_invalid",
        "validation_only_replay_claim_epoch_mismatch",
        # process_launcher_launch_isolated.py:550-551.  The card's read_roots
        # against the sandbox backend of its adapter -- both fixed by the card
        # and the host, so it denies identically until the card changes.
        "read_roots_unsupported_backend",
    }
)
# Reason families whose concrete suffix is minted by the producer.  A family
# matches an identifier equal to it or extending it across a `_` boundary.
DETERMINISTIC_DENIAL_FAMILIES: tuple[str, ...] = ("repo_policy",)

# Explicitly disclaimed: seen, read at the raise site, and NOT proven to depend
# only on this card's row.  Listing them is what makes drift visible -- a new
# reason belongs to neither set and fails the classification test.
#
# The seven measured production reasons deliberately left transient, with the
# event that clears them (none of which is a card-row change):
#   collision_guard_failed (62/286)  process_launcher.py:5454-5456.
#       task_plan.py:668-674 and 757-760 state it outright: a point-in-time
#       pre-claim result that must be re-projected, because "an
#       archived/finished contender leaves ready_capacity at zero forever even
#       though an exact launch would now pass its live guard".  It clears when
#       the OTHER card finishes.  Holding it would strand the largest bucket.
#   task_contract_unwinnable (18)    process_launcher.py:5436-5444.
#       AuthoritySnapshot.available is `not missing`, and `missing` is missing
#       executables/modules -- environment, not card.  repair() states it
#       "cannot invoke a package manager ... unresolved external requirements
#       remain unresolved", so installing the tool clears it without touching
#       the card.
#   workspace_required_input_missing (16)  worker_workspace.py:1233-1243.
#       Card-declared path AND repo filesystem existence.  A sibling card's
#       accept can promote the file into the canonical tree, clearing it.
#   unexpected_launch_error (16)     process_launcher.py:8552-8572.
#       The else-branch for exceptions NOT in the expected tuple: an
#       unbounded, unanticipated exception type.  Unknowable by construction.
#   quality_review_candidate_mismatch (16) worker_workspace.py:5158-5165.
#       Compares observed against retained candidate workspace content, which
#       changes under retention/restore without the card changing.
#   workspace_exists (8)             worker_workspace.py:4326-4331.
#       A leftover worktree directory.  Stranded-worktree recovery removes it
#       and never touches the card row, so a deterministic hold would outlive
#       the repair.
#   vscode_lm_initial_source_graph_prefetch_failed (8)
#       process_launcher.py:8022-8035.  A live Source Graph MCP call; the
#       server can be down, restarting or indexing.
TRANSIENT_DENIAL_REASONS = frozenset(
    {
        # -- measured in production; see the note above for why each is here.
        "collision_guard_failed",
        "task_contract_unwinnable",
        "workspace_required_input_missing",
        "unexpected_launch_error",
        "quality_review_candidate_mismatch",
        "quality_review_candidate_already_in_canonical",  # same comparison, NF-2026-03177
        "workspace_exists",
        "vscode_lm_initial_source_graph_prefetch_failed",
        # NF-2026-02484 transient: trampoline timeout/spawn failure; breakaway denial is retried.
        "supervisor_detach_failed",
        # NF-2026-02449 transient: the predecessor can be accepted without the card changing.
        "dependency_not_done",
        # NF-2026-03019 transient: launch_phase_timing.serialize_behind_overlap.
        # Each clears when OTHER cards move (a blocker is accepted, or the
        # collision verdict / task DB becomes readable), and the depends_on
        # write itself changes the card row, releasing any hold.
        "serialized_behind",
        "serialization_cycle",
        "serialization_unrecorded",
        "serialization_verdict_unreadable",
        # -- task-DB storage/IO failures (NF-2026-02131), not card-row facts.
        # core._check_card_scoped_write_authority raises
        # ``card_scoped_task_lookup_failed`` when show_task could not READ the
        # task DB (disk I/O error, database is locked, unable to open), and
        # task_store readiness reports ``canonical_db_unavailable:<SQLITE_*>``
        # for the same storage error.  The card row was never read, so an
        # identical relaunch after the storage recovers can succeed; holding
        # it as deterministic would strand the card until an unrelated row edit.
        "card_scoped_task_lookup_failed",
        "canonical_db_unavailable",
        # NF-2026-02723: the durable write of a rework launch's base-drift
        # conflicts failed (task-DB storage/IO); a relaunch can succeed.
        "rework_base_drift_conflicts_persist_failed",
        # -- card contract shape.  These read the card, but the launcher also
        # rewrites contract fields during preflight, and a repaired card is a
        # card-row change that releases any hold anyway; claiming them buys
        # nothing and risks stranding.
        "allow_empty_not_in_allowed_writes",
        "allow_empty_not_in_required_outputs",
        "allow_empty_required_outputs_invalid",
        "allow_empty_required_outputs_requires_required_outputs",
        "allow_unchanged_not_in_allowed_writes",
        "allow_unchanged_not_in_required_outputs",
        "allow_unchanged_required_outputs_invalid",
        "allow_unchanged_required_outputs_requires_required_outputs",
        "allowed_write_outside_repo",
        "allowed_writes_empty",
        "allowed_writes_invalid",
        "allowed_writes_missing",
        "contradictory_task_path_contract",
        "git_metadata_write_forbidden",
        "read_only_declaration_required",
        "required_output_not_allowed",
        "required_output_path_invalid",
        "required_outputs_invalid",
        # -- launch-identity DERIVATION (process_launcher.derive_launch_identity).
        # ``launch_identity_underivable`` fires when the card row carries no
        # runner/topic, and ``launch_adapter_underivable`` when no adapter in the
        # runner family's tuple passes repo policy for this card. Both read the
        # card, and both belong here for the same reason as the contract-shape
        # family above: the card row is repairable, and a repaired row releases
        # the hold anyway. The adapter one additionally quotes the repo-policy
        # verdict that refused each candidate, so a genuine ``repo_policy_*``
        # detail inside it is still claimed deterministic by the family rule --
        # which is exactly how the same policy denial is classified on its own.
        "launch_adapter_underivable",
        "launch_identity_underivable",
        # -- lifecycle and claim races.  Every one of these depends on who else
        # is holding the row right now, which is exactly what a retry resolves.
        "card_scoped_action_not_allowed",
        "card_scoped_claim_start_ineligible",
        "card_scoped_claimed_by_mismatch",
        "card_scoped_codex_forbidden",
        "card_scoped_launch_blocker_ineligible",
        "card_scoped_review_ineligible",
        "card_scoped_task_id_required",
        "card_scoped_usage_ineligible",
        "runner_and_topic_required_for_card_scoped_authority",
        "claim_receipt_invalid",
        "claim_start_failed",
        "concurrency_limit_reached",
        "coordinator_runner_cannot_launch_worker",
        "duplicate_live_task",
        "duplicate_persisted_task",
        "duplicate_reserved_task",
        "memory_launch_capacity_denied",
        "task_already_claimed",
        "task_claim_owner_mismatch",
        "task_identity_mismatch",
        "task_launch_already_attached",
        "task_lookup_failed",
        "task_lookup_invalid_json",
        "task_not_launchable",
        "task_not_unclaimed",
        # transient: the scope changed between preflight and claim; the next launch reads the amended card.
        "card_amended_during_launch",
        # -- credentials, providers and live bridges: all resolved outside the
        # card, all restorable without touching it.
        "claude_authentication_unavailable",
        "deepseek_credential_missing",
        "deepseek_model_rejected",
        "deepseek_vscode_lm_unavailable",
        "glm_credential_missing",
        "glm_model_rejected",
        "glm_vscode_lm_unavailable",
        "grok_kilo_auth_unavailable",
        "grok_kilo_model_rejected",
        "vscode_lm_model_required",
        "vscode_lm_unavailable",
        "quality_review_source_graph_authority_unverified",
        "quality_review_source_graph_prewarm_failed",
        # -- the reviewer packet the LAUNCHER derives, not a card field.
        # process_launcher_launch_isolated.py:436-448 refuses a packet whose
        # candidate.scoped_audits carry any lens but the one being launched.
        # That operand is quality_reviewer.build_lens_packet's output over the
        # candidate's evidence, supplied through the caller's binding; a
        # correctly scoped rebuild clears it with no card-row change, so the
        # fail-closed rule above disclaims it rather than claiming it.
        "quality_review_packet_lens_scope_mismatch",
        # -- host, filesystem and external roots.
        "external_readonly_root_not_directory",
        "external_readonly_root_unavailable",
        "external_readonly_source_invalid",
        "external_readonly_source_not_absolute",
        "external_readonly_source_not_file_or_dir",
        "external_readonly_source_outside_roots",
        "external_readonly_source_unavailable",
        "external_readonly_sources_invalid",
        "external_readonly_sources_requires_deepseek_copilot_cli",
        "ledger_snapshot_unproven",
        "supervisor_pid_identity_unavailable",
        "windows_launch_cwd_unavailable",
        # AppContainer identity is derived from repository state, the selected
        # adapter and the host platform. Each input can change without a task
        # row mutation, so these fail-closed launch denials must remain
        # retryable rather than being held as deterministic card defects.
        "windows_appcontainer_backend_platform_mismatch",
        "windows_appcontainer_identity_invalid",
        "windows_appcontainer_repo_identity_unavailable",
        "worker_supervisor_script_missing",
        # The launcher's prompt write to the live supervisor's stdin failed or
        # outran its bound (launch_isolated's _feed_supervisor_stdin). Both
        # operands are the spawned process and the host pipe, never a card
        # field, so an identical relaunch may succeed.
        "worker_prompt_not_delivered",
        # -- replay grants that read task EVENTS or worker MCP gate receipts
        # rather than card fields.  Deliberately split from the card-pure
        # launch_replay_guard family claimed above: a terminal event or a gate
        # receipt can appear later with no card-row change.
        "validation_only_replay_committed_grant_mismatch",
        "validation_only_replay_predecessor_inherited_worker_mcp_gate_mismatch",
        "validation_only_replay_predecessor_terminal_event_missing",
        "validation_only_replay_predecessor_worker_mcp_gate_missing",
        "validation_only_replay_predecessor_worker_mcp_gate_unsatisfied",
    }
)
TRANSIENT_BACKOFF_BASE_SECONDS = 5.0
TRANSIENT_BACKOFF_MAX_SECONDS = 300.0
SUCCESS_STATUSES = frozenset({"finished", "completed", "stale_already_done"})
SUCCESS_WORKER_STATUSES = frozenset({"done"})
FAILED_STATUSES = frozenset({"failed", "cancelled", "canceled"})
FAILED_WORKER_STATUSES = frozenset(
    {
        "failed",
        "cancelled",
        "canceled",
        "worker_failed",
        "validation_failed",
        "launch_failed",
    }
)
ACTIVE_STATUSES = frozenset({"pending"})
ACTIVE_WORKER_STATUSES = frozenset({"", "unclaimed"})
# NF-2026-01674: a pending card whose bound route tripped a quota/auth failure
# circuit sat until a manager rerouted it by hand.  ``reconcile`` now moves it
# through ``core.reroute_launch_identity`` -- every gate of a manual reroute
# still applies -- at most once per circuit episode, and records one blocker on
# the card when nothing capable can take it.  The card schema carries no
# manager pin distinct from ``runner``, so there is no pinned card to exempt.
QUOTA_CIRCUIT_BLOCKER_KIND = "quota_circuit_reroute"
NO_CAPABLE_ROUTE = "no_capable_route"
QUOTA_CIRCUIT_REROUTE_EXHAUSTED = "quota_circuit_reroute_exhausted"
# ``project_context.task_type`` -> the ranking kinds a manager asks for.  A task
# type without an entry is never guessed onto a route: it is held as
# ``no_capable_route`` with that reason.
_RANK_KINDS_BY_TASK_TYPE: Mapping[str, tuple[str, ...]] = {
    "code": ("code",),
    "research": ("research",),
}


LaunchFn = Callable[[str, str, str, str], Mapping[str, Any]]


@dataclass(frozen=True)
class _TaskRow:
    task_id: str
    runner: str
    topic: str
    status: str
    worker_status: str
    card: dict[str, Any]
    updated_at: str = ""
    claimed_at: str = ""
    created_at: str = ""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_card(raw: object) -> dict[str, Any]:
    try:
        card = json.loads(str(raw or "{}"))
    except (TypeError, json.JSONDecodeError):
        card = {}
    return card if isinstance(card, dict) else {}


def _depends_on(card: Mapping[str, Any]) -> list[str]:
    value = card.get("depends_on")
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        dep = str(item or "").strip()
        if dep and dep not in out:
            out.append(dep)
    return out


def _state(row: _TaskRow) -> str:
    status = (row.status or str(row.card.get("status") or "")).strip().lower()
    worker = (row.worker_status or str(row.card.get("worker_status") or "")).strip().lower()
    if status in SUCCESS_STATUSES or worker in SUCCESS_WORKER_STATUSES:
        return "success"
    if status in FAILED_STATUSES or worker in FAILED_WORKER_STATUSES:
        return "failed"
    if status == "review" or worker == "review":
        substatus = str(row.card.get("substatus") or "").strip().lower()
        if substatus in FAILED_WORKER_STATUSES or substatus == "dependency_blocked":
            return "failed"
        return "review"
    if status in {"processing", "in_progress"} or worker in {"claimed", "in_progress"}:
        return "processing"
    return "pending"


# NF-2026-03033: the lifecycle states in which a launch-serialization blocker
# still writes its scope.  Anything else -- accepted, failed, blocked,
# cancelled, back to pending, archived or missing -- releases the card.
SERIALIZATION_WRITING_STATES = frozenset({"processing", "review"})
LAUNCH_SERIALIZATION_RELEASED_EVENT = "launch_serialization_released"
SERIALIZATION_RELEASE_RACE = "serialization_release_race"
# Card key naming the serialization blockers a launch dropped once released,
# so ``reconcile`` keeps owning the card's launch after ``depends_on`` empties.
SERIALIZATION_RELEASED_KEY = "serialization_released"
# NF-2026-03038: an explicit ``parallel_overlap`` launch dropped the edges.
LAUNCH_SERIALIZATION_OVERRIDDEN_EVENT = "launch_serialization_overridden"
# NF-2026-03210: boolean card field that keeps that explicit choice with the
# card; ``serialize_behind_overlap`` honours it only when exactly ``True``.
PARALLEL_OVERLAP_CARD_KEY = "parallel_overlap"
# NF-2026-03049: why an accept's reconcile did not start this dependent.
DEPENDENT_NOT_STARTED_KEY = "dependency_autolaunch_not_started"


def _card_id_list(card: Mapping[str, Any], key: str) -> list[str]:
    value = card.get(key)
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(dep for dep in (str(item or "").strip() for item in value) if dep))


def _serialization_released(card: Mapping[str, Any]) -> list[str]:
    """The serialization blockers already released and dropped from the card."""
    return _card_id_list(card, SERIALIZATION_RELEASED_KEY)


def _serialized_behind(card: Mapping[str, Any]) -> list[str]:
    """The ``depends_on`` ids launch serialization added, not the author."""
    return _card_id_list(card, "serialized_behind")


def _dependency_met(dep: str, row: _TaskRow | None, serialized: list[str]) -> bool:
    """Whether one ``depends_on`` id lets its card start.

    An authored dependency must be accepted.  A serialization blocker only has
    to stop writing; a missing row has stopped.
    """
    if dep in serialized:
        return row is None or _state(row) not in SERIALIZATION_WRITING_STATES
    return row is not None and _state(row) == "success"


def _unaccepted_serialization(
    pairs: Iterable[tuple[str, _TaskRow | None]], serialized: list[str]
) -> list[str]:
    """Released serialization blockers never accepted: the launch drops them."""
    return [
        dep for dep, row in pairs
        if dep in serialized and (row is None or _state(row) != "success")
    ]


def _repo_db(repo_root: Path) -> Path:
    return Path(repo_root) / ".aiworkhub" / "tasking" / "task_queue.sqlite"


@contextmanager
def _write_connection(db: Path) -> Iterator[sqlite3.Connection]:
    with db_writer.write_lease(db):
        conn = sqlite3.connect(str(db), timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()


def _read_connection(db: Path) -> sqlite3.Connection:
    conn = connect_readonly(db)
    conn.row_factory = sqlite3.Row
    return conn


def _task_row(row: sqlite3.Row) -> _TaskRow:
    card = _load_card(row["card_json"])
    return _TaskRow(
        task_id=str(row["task_id"]),
        runner=str(row["runner"] or card.get("runner") or ""),
        topic=str(row["topic"] or card.get("topic") or ""),
        status=str(row["status"] or card.get("status") or ""),
        worker_status=str(row["worker_status"] or card.get("worker_status") or ""),
        card=card,
        updated_at=str(row["updated_at"] or ""),
        # Not every caller's SELECT carries the claim instant (NF-2026-03249).
        claimed_at=str(row["claimed_at"] or "") if "claimed_at" in row.keys() else "",
        created_at=str(row["created_at"] or "") if "created_at" in row.keys() else "",
    )


def _read_rows(conn: sqlite3.Connection) -> dict[str, _TaskRow]:
    rows: dict[str, _TaskRow] = {}
    for row in conn.execute(
        "SELECT task_id, runner, topic, status, worker_status, card_json, updated_at, claimed_at, "
        "created_at "
        "FROM tasks WHERE COALESCE(archived_at, '') = ''"
    ):
        task = _task_row(row)
        rows[task.task_id] = task
    return rows


# NF-2026-03365: the tables a pass reads. A missing one is the only reason a read
# takes the write lease, because creating it is a write.
_SNAPSHOT_TABLES = frozenset(
    {"tasks", "dependency_autolaunch_holds", "dependency_autolaunch_manager_holds"}
)


def _snapshot_from(
    conn: sqlite3.Connection,
) -> tuple[dict[str, _TaskRow], dict[str, dict[str, Any]], set[str]]:
    rows = _read_rows(conn)
    holds = _all_holds(conn)
    manager_held = {
        str(r[0]) for r in conn.execute("SELECT trigger_task_id FROM dependency_autolaunch_manager_holds")
    }
    return rows, holds, manager_held


def _read_snapshot(db: Path) -> tuple[dict[str, _TaskRow], dict[str, dict[str, Any]], set[str]]:
    """Task rows, hold rows and manager holds, read without the write lease.

    The three reads share one deferred read transaction on a read-only
    connection, so they see one committed state. The write lease is taken only
    when a table read here does not exist yet; that path creates the tables as
    before, so only a fresh store's first pass writes here.
    """
    conn = _read_connection(db)
    try:
        present = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if _SNAPSHOT_TABLES <= present:
            conn.execute("BEGIN")
            try:
                return _snapshot_from(conn)
            finally:
                conn.rollback()
    finally:
        conn.close()
    with _write_connection(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        callback_store.init_db(conn)
        _ensure_holds_table(conn)
        _ensure_manager_holds_table(conn)
        conn.commit()
        return _snapshot_from(conn)


# NF-2026-01776: ``_read_rows`` returns live rows only, so a dependency on a
# card that was later superseded read as missing forever and its dependents
# never autolaunched.  An absent dependency is now followed through the
# successor edge ``task supersede`` records on the archived card -- parsed by
# its owner ``task_plan.successor_task_id`` -- to the first live successor,
# whose state then classifies the dependency.  The walk is bounded by
# ``MAX_SUPERSEDE_CHAIN_HOPS`` and refuses to revisit an id, and a chain that
# ends anywhere other than a live card stays ``missing_dependencies``.
MAX_SUPERSEDE_CHAIN_HOPS = 32


def _read_archived_card(db: Path, task_id: str) -> dict[str, Any] | None:
    """Return the card of an archived row, or ``None`` when no archived row exists.

    A store failure raises ``sqlite3.Error``: a read that failed is never an
    answer that the chain ends here.
    """
    conn = _read_connection(db)
    try:
        row = conn.execute(
            "SELECT card_json, archived_at FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None or not str(row["archived_at"] or "").strip():
        return None
    return _load_card(row["card_json"])


def _resolve_superseded_successor(
    dependency_id: str,
    rows: Mapping[str, _TaskRow],
    archived_card: Callable[[str], dict[str, Any] | None],
) -> tuple[_TaskRow | None, list[str], str]:
    """Follow the recorded supersede chain from an absent dependency.

    Returns ``(successor_row, chain, landed)`` where ``chain`` lists every
    superseded id walked, in order.  ``landed`` is the id of an archived card
    met on the way whose work reached the canonical tree
    (``task_plan.archived_dependency_satisfied``): the dependency is met and
    there is no live row (NF-2026-03168).  ``successor_row`` is ``None`` and
    ``landed`` empty when the chain ends nowhere: an id that is neither live
    nor archived as superseded with a valid successor, an archived card that
    never landed work, a cycle, or more than ``MAX_SUPERSEDE_CHAIN_HOPS`` hops.
    """
    current = dependency_id
    chain: list[str] = []
    seen: set[str] = set()
    while len(chain) < MAX_SUPERSEDE_CHAIN_HOPS:
        if current in seen:
            return None, chain, ""
        seen.add(current)
        card = archived_card(current)
        if card is not None and task_plan.archived_dependency_satisfied(card):
            return None, chain, current
        successor = task_plan.successor_task_id(card)
        if not successor:
            return None, chain, ""
        chain.append(current)
        live = rows.get(successor)
        if live is not None:
            return live, chain, ""
        current = successor
    return None, chain, ""


def _dependency_rows(
    rows: Mapping[str, _TaskRow],
    deps: Iterable[str],
    archived_card: Callable[[str], dict[str, Any] | None],
) -> tuple[list[_TaskRow], dict[str, dict[str, Any]], list[str]]:
    """Map each dependency to the live row that decides it.

    Returns ``(dep_rows, resolved, missing)``: ``resolved`` records every
    dependency answered by a supersede successor or by an archived card that
    landed its work (no live row), ``missing`` every dependency with neither.
    """
    dep_rows: list[_TaskRow] = []
    resolved: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for dep in deps:
        row = rows.get(dep)
        if row is None:
            row, chain, landed = _resolve_superseded_successor(dep, rows, archived_card)
            if landed:
                resolved[dep] = {"successor": landed, "chain": chain, "archived_satisfied": True}
                continue
            if row is None:
                missing.append(dep)
                continue
            resolved[dep] = {"successor": row.task_id, "chain": chain}
        dep_rows.append(row)
    return dep_rows, resolved, missing


def _ensure_holds_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dependency_autolaunch_holds ("
        "task_id TEXT PRIMARY KEY, reason TEXT NOT NULL, kind TEXT NOT NULL, "
        "attempts INTEGER NOT NULL, card_updated_at TEXT NOT NULL, "
        "next_attempt_at TEXT NOT NULL, recorded_at TEXT NOT NULL)"
    )


# NF-2026-03168: the manager accepts a card WITHOUT starting its dependents, so
# it can commit results measured after the accept first.  One durable row per
# held trigger; only an explicit release (or a refused accept) removes it.
HELD_BY_MANAGER = "held_by_manager"
RELEASE_HOLD_TOOL = "aiworkhub_task_dependency_autolaunch_reconcile"


def release_hold_call(trigger_task_id: str) -> str:
    """The exact call that releases the hold on ``trigger_task_id``'s dependents."""
    return f'{RELEASE_HOLD_TOOL}(release_hold_of="{trigger_task_id}")'


def _ensure_manager_holds_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dependency_autolaunch_manager_holds ("
        "trigger_task_id TEXT PRIMARY KEY, recorded_at TEXT NOT NULL)"
    )


def release_manager_hold(repo_root: Path | str, trigger_task_id: str) -> bool:
    """Delete the manager hold of ``trigger_task_id``; True iff a row was removed."""
    db = _repo_db(Path(repo_root))
    if not db.exists():
        return False
    with _write_connection(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _ensure_manager_holds_table(conn)
        removed = conn.execute(
            "DELETE FROM dependency_autolaunch_manager_holds WHERE trigger_task_id=?",
            (trigger_task_id,),
        ).rowcount
        conn.commit()
    return removed > 0


class AcceptHold:
    """Record the hold before an accept finishes the card; undo it if refused.

    ``enabled=False`` does nothing at all.  An unreadable store raises: an
    accept that asked to hold its dependents never runs without the row.  Only a
    row this call inserted is ever removed, so a refused repeat accept cannot
    release the hold an earlier accept left.
    """

    def __init__(self, repo_root: Path | str, task_id: str, enabled: bool) -> None:
        self.root, self.task_id, self.enabled = Path(repo_root), task_id, bool(enabled)
        self.inserted = False

    def __enter__(self) -> AcceptHold:
        if not self.enabled:
            return self
        db = _repo_db(self.root)
        if not db.exists():
            raise sqlite3.OperationalError("task_db_missing")
        with _write_connection(db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            _ensure_manager_holds_table(conn)
            self.inserted = conn.execute(
                "INSERT OR IGNORE INTO dependency_autolaunch_manager_holds "
                "(trigger_task_id, recorded_at) VALUES (?, ?)",
                (self.task_id, _now()),
            ).rowcount == 1
            conn.commit()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        if exc_type is not None:
            self._undo()
        return False

    def _undo(self) -> None:
        if self.inserted:
            self.inserted = False
            release_manager_hold(self.root, self.task_id)

    def settle(self, result: Any) -> None:
        """A refused accept (anything but an ok reply) leaves no hold row."""
        if not (isinstance(result, dict) and result.get("ok")):
            self._undo()

    def receipt(self) -> dict[str, Any]:
        if not self.enabled:
            return {}
        return {"dependents_held": True, "release_dependents_call": release_hold_call(self.task_id)}


_REASON_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def denial_reason_tokens(reason: str) -> tuple[str, ...]:
    """Return the maximal identifier runs inside one denial string.

    A denial never arrives bare.  ``claim_start_exact`` wraps the write-gate
    verdict as ``"runner/topic allowlist denied: card_scoped_identity_mismatch"``
    and a launcher rejection appends detail as
    ``"runner_adapter_mismatch:runner=...:got=..."``.  The reason is therefore
    matched as a whole identifier anywhere in the string, never as a bare
    substring: substring containment is what let ``topic_mismatch`` silently
    claim the unrelated ``quality_review_binding_topic_mismatch`` while
    ``runner_mismatch`` silently failed to cover ``runner_adapter_mismatch``.
    """
    return tuple(_REASON_TOKEN_RE.findall(str(reason or "").strip().lower()))


def classify_denial(reason: str) -> str:
    """Classify one launch denial as ``deterministic`` or ``transient``.

    Fail closed.  Only a reason proven to depend solely on this card's row is
    deterministic; everything else -- including a reason nobody has classified
    yet -- backs off and is retried.  Holding a transient denial strands a card
    that would have succeeded, while leaving a deterministic one out costs only
    the retry it would have saved.
    """
    for token in denial_reason_tokens(reason):
        if token in DETERMINISTIC_DENIAL_REASONS:
            return "deterministic"
        for family in DETERMINISTIC_DENIAL_FAMILIES:
            if token == family or token.startswith(family + "_"):
                return "deterministic"
    return "transient"


def _denial_kind(reason: str) -> str:
    return classify_denial(reason)


# ---------------------------------------------------------------------------
# Anti-drift: the vocabulary above must not silently fall behind production.
#
# The producers below are the exact places a launch denial reason is minted.
# ``discover_launch_denial_reasons`` enumerates their literals straight from
# source so a test can refuse any reason this module neither claims nor
# disclaims.  Adding a producer means adding it here; adding a reason inside an
# existing producer is caught with no edit at all.
LAUNCH_DENIAL_RAISE_PRODUCERS: tuple[tuple[str, str], ...] = (
    # LaunchRejected exists only to deny a launch, wherever it is raised.
    ("*.py", "LaunchRejected"),
    # The validation-only replay grant fails closed with a plain ValueError.
    ("launch_replay_guard.py", "ValueError"),
)
# Write-gate authority returns its verdict as a dict rather than raising.
LAUNCH_DENIAL_DECISION_PRODUCERS: tuple[tuple[str, str], ...] = (
    ("core.py", "_check_card_scoped_write_authority"),
    ("core.py", "check_runner_topic_allowlist"),
)


def _static_head(node: ast.AST) -> str | None:
    """Return the leading static text of a reason expression, if it has one."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        first = node.values[0] if node.values else None
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _static_head(node.left)
    return None


def _reason_token(text: str) -> str | None:
    """Reduce ``reason:detail`` to its reason token.

    A head that ends in ``_`` is an f-string stem such as ``f"malformed_{label}"``:
    it names no single reason, so its concrete values are classified instead.
    """
    token = text.split(":", 1)[0].strip()
    return token if token and not token.endswith("_") else None


def _called_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    return getattr(func, "attr", "")


def _may_declare_denial(
    source: str,
    exception_names: set[str],
    decision_functions: set[str],
) -> bool:
    """NF-2026-03371: can this module mint a denial reason, judged from its plain text?

    A raise is matched by its called name, an identifier (``_called_name``), and a
    decision by its function's name, so a module whose text holds none of those names
    yields no finding. The test is a necessary condition only: a substring hit admits
    the module to the parse, which then decides, so no finding is ever dropped.
    """
    return bool(decision_functions) or any(name in source for name in exception_names)


def discover_launch_denial_reasons(
    package_root: Path | str,
) -> dict[str, tuple[str, ...]]:
    """Return ``{reason_token: (file:line, ...)}`` for every declared producer."""
    root = Path(package_root)
    found: dict[str, list[str]] = {}

    def record(token: str, path: Path, lineno: int) -> None:
        found.setdefault(token, []).append(f"{path.name}:{lineno}")

    for path in sorted(root.rglob("*.py")):
        exception_names = {
            name
            for pattern, name in LAUNCH_DENIAL_RAISE_PRODUCERS
            if fnmatch.fnmatch(path.name, pattern)
        }
        decision_functions = {
            function
            for module, function in LAUNCH_DENIAL_DECISION_PRODUCERS
            if module == path.name
        }
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:
            continue
        # NF-2026-03371: a module that cannot mint a reason is never parsed.
        if not _may_declare_denial(source, exception_names, decision_functions):
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        if exception_names:
            for node in ast.walk(tree):
                if not isinstance(node, ast.Raise):
                    continue
                if not isinstance(node.exc, ast.Call) or not node.exc.args:
                    continue
                if _called_name(node.exc) not in exception_names:
                    continue
                head = _static_head(node.exc.args[0])
                token = _reason_token(head) if head else None
                if token:
                    record(token, path, node.lineno)
        if not decision_functions:
            continue
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if function.name not in decision_functions:
                continue
            for node in ast.walk(function):
                if not isinstance(node, ast.Dict):
                    continue
                fields = {
                    key.value: value
                    for key, value in zip(node.keys, node.values)
                    if isinstance(key, ast.Constant)
                }
                allowed = fields.get("allowed")
                if not (isinstance(allowed, ast.Constant) and allowed.value is False):
                    continue
                reason = fields.get("reason")
                head = _static_head(reason) if reason is not None else None
                token = _reason_token(head) if head else None
                if token:
                    record(token, path, node.lineno)
    return {token: tuple(sites) for token, sites in sorted(found.items())}


def unclassified_among(
    discovered: dict[str, tuple[str, ...]],
) -> dict[str, tuple[str, ...]]:
    """NF-2026-03371: the reasons of one ``discover_launch_denial_reasons`` result that
    this module neither claims nor disclaims, so a caller scans the package once."""
    return {
        token: sites
        for token, sites in discovered.items()
        if token not in DETERMINISTIC_DENIAL_REASONS
        and token not in TRANSIENT_DENIAL_REASONS
        and not any(
            token == family or token.startswith(family + "_")
            for family in DETERMINISTIC_DENIAL_FAMILIES
        )
    }


def unclassified_denial_reasons(package_root: Path | str) -> dict[str, tuple[str, ...]]:
    """Return discovered reasons this module neither claims nor disclaims."""
    return unclassified_among(discover_launch_denial_reasons(package_root))


def _hold_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "reason": str(row["reason"]),
        "kind": str(row["kind"]),
        "attempts": int(row["attempts"]),
        "card_updated_at": str(row["card_updated_at"]),
        "next_attempt_at": str(row["next_attempt_at"]),
        "recorded_at": str(row["recorded_at"]),
    }


def _hold_for(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT reason, kind, attempts, card_updated_at, next_attempt_at, recorded_at "
        "FROM dependency_autolaunch_holds WHERE task_id=?",
        (task_id,),
    ).fetchone()
    return None if row is None else _hold_from_row(row)


def _all_holds(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Every hold row keyed by task id, read once per pass (audit 6)."""
    return {
        str(row["task_id"]): _hold_from_row(row)
        for row in conn.execute(
            "SELECT task_id, reason, kind, attempts, card_updated_at, next_attempt_at, "
            "recorded_at FROM dependency_autolaunch_holds"
        )
    }


def _settle_needed(hold: dict[str, Any] | None, card: Mapping[str, Any]) -> bool:
    """Whether a launched card needs its settle write (audit 6).

    Only a card with a denial hold to drop or a not-started note to remove opens
    a write transaction after its launch; every other launch costs none.
    """
    return hold is not None or DEPENDENT_NOT_STARTED_KEY in card


def _launch_serialized_behind(result: Mapping[str, Any]) -> list[str]:
    """NF-2026-03277: blocker ids a launch answer serialized the card behind.

    A ``serialized_behind`` answer is the launcher parking the card behind
    cards that still write its files -- waiting, not a failed attempt.  Empty
    for every other answer, so a real denial keeps its backoff.
    """
    ids = result.get("serialized_behind")
    if isinstance(ids, (list, tuple)):
        named = [str(dep) for dep in ids if str(dep).strip()]
        if named:
            return list(dict.fromkeys(named))
    reason = str(result.get("blocked_reason") or "")
    prefix = "serialized_behind:"
    if reason.startswith(prefix):
        return list(
            dict.fromkeys(dep.strip() for dep in reason[len(prefix):].split(",") if dep.strip())
        )
    return []


def _record_denial(
    conn: sqlite3.Connection, child: _TaskRow, reason: str
) -> dict[str, Any]:
    prior = _hold_for(conn, child.task_id)
    attempts = (prior["attempts"] if prior is not None else 0) + 1
    kind = _denial_kind(reason)
    if kind == "deterministic":
        next_attempt_at = ""
    else:
        delay = min(
            TRANSIENT_BACKOFF_MAX_SECONDS,
            TRANSIENT_BACKOFF_BASE_SECONDS * (2 ** min(max(0, attempts - 1), 16)),
        )
        next_attempt_at = (
            datetime.now(timezone.utc) + timedelta(seconds=delay)
        ).isoformat()
    # NF-2026-01537: re-read the card's CURRENT updated_at from the task
    # table inside this same write connection (the same table/column
    # _read_rows reads). The refused launch itself writes an operational
    # blocker that bumps updated_at after child was read, so storing the
    # stale child.updated_at would let the next pass mistake the launcher's
    # own write for an owner edit and release the hold. A later real card
    # edit still moves updated_at past this stored value and clears it.
    fresh = conn.execute(
        "SELECT updated_at FROM tasks WHERE task_id=?",
        (child.task_id,),
    ).fetchone()
    if fresh is None:
        card_updated_at = child.updated_at
    else:
        card_updated_at = str(fresh["updated_at"] or "") or child.updated_at
    conn.execute(
        "INSERT INTO dependency_autolaunch_holds"
        "(task_id, reason, kind, attempts, card_updated_at, next_attempt_at, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(task_id) DO UPDATE SET reason=excluded.reason, "
        "kind=excluded.kind, attempts=excluded.attempts, "
        "card_updated_at=excluded.card_updated_at, "
        "next_attempt_at=excluded.next_attempt_at, recorded_at=excluded.recorded_at",
        (
            child.task_id,
            str(reason or "")[:240],
            kind,
            attempts,
            card_updated_at,
            next_attempt_at,
            _now(),
        ),
    )
    return {"kind": kind, "attempts": attempts, "next_attempt_at": next_attempt_at}


def _clear_hold(conn: sqlite3.Connection, task_id: str) -> None:
    conn.execute(
        "DELETE FROM dependency_autolaunch_holds WHERE task_id=?", (task_id,)
    )


def _clear_seen_hold(
    conn: sqlite3.Connection, task_id: str, seen: dict[str, Any] | None
) -> None:
    """Delete a hold row only while it is the one this pass read (audit 6).

    A hold another process wrote after the read carries a different
    ``recorded_at``; it is left for the next pass, never deleted unread.
    """
    if seen is None:
        return
    row = conn.execute(
        "SELECT recorded_at FROM dependency_autolaunch_holds WHERE task_id=?",
        (task_id,),
    ).fetchone()
    if row is not None and str(row[0]) == str(seen["recorded_at"]):
        _clear_hold(conn, task_id)


def _settle_launched_card(
    conn: sqlite3.Connection, task_id: str, seen: dict[str, Any] | None
) -> None:
    """Finish a launched card inside its write transaction (audit 5).

    Drops the denial hold this pass read, and the ``not_started`` note that
    still says the card waits.  The live ``card_json`` is re-read because the
    claim has already moved the card to processing; ``updated_at`` is untouched.
    """
    _clear_seen_hold(conn, task_id, seen)
    found = conn.execute(
        "SELECT card_json FROM tasks WHERE task_id=?", (task_id,)
    ).fetchone()
    if found is None:
        return
    card = _load_card(found["card_json"])
    if DEPENDENT_NOT_STARTED_KEY not in card:
        return
    del card[DEPENDENT_NOT_STARTED_KEY]
    conn.execute(
        "UPDATE tasks SET card_json=? WHERE task_id=?",
        (json.dumps(card, ensure_ascii=False, default=str), task_id),
    )


def _guarded_write(
    db: Path,
    outcome: dict[str, Any],
    task_id: str,
    stage: str,
    write: Callable[..., Any],
    *args: Any,
) -> Any:
    """Run one write transaction after a launch answer without aborting the pass.

    An unguarded ``sqlite3.Error`` here used to propagate out of ``reconcile``:
    a card already launched fell out of the outcome and later cards were never
    tried (audit 4).  The error is recorded in ``outcome["storage_errors"]`` and
    ``None`` is returned; the caller keeps the card in the bucket its launch
    answer chose.
    """
    try:
        with _write_connection(db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            value = write(conn, *args)
            conn.commit()
        return value
    except sqlite3.Error as exc:
        outcome.setdefault("storage_errors", []).append(
            {"task_id": task_id, "stage": stage, "detail": str(exc)[:200]}
        )
        return None


def _launch_not_claimed_entry(
    task_id: str, denial: str, hold_state: Mapping[str, Any] | None
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "task_id": task_id,
        "reason": "launch_not_claimed",
        "stderr": denial[:240],
    }
    if hold_state is not None:
        entry.update(
            denial_kind=hold_state["kind"],
            attempts=hold_state["attempts"],
            next_attempt_at=hold_state["next_attempt_at"],
        )
    return entry


def _request_id(parent_task_id: str, child_task_id: str) -> str:
    return f"dependency-autolaunch:{parent_task_id}:{child_task_id}"


# NF-2026-01777: server startup and the accept hook wired ``core.claim_start_exact``
# in as ``launch``.  That call only moves the card to processing/claimed and
# spawns no worker, yet its ``ok`` was reported as launched: the claim then sat
# until the dead-process reconciler blocked it ``launch_never_started``.  A
# launch now counts only when it is not a bare claim.  The bare-claim callable
# is refused before it can claim; a result that itself proves no process started
# (the claim-start receipt, or ``process_started: False``) has its exact claim
# released back to pending/unclaimed with the reason recorded.
LAUNCH_NOT_STARTED = "launch_not_started"

# NF-2026-01780: refusing the bare claim left every dependency-ready child for a
# manager to launch by hand.  Both production call sites now pass
# ``launch_registered``, which forwards to the worker launcher the MCP server
# registers at startup (claim + spawn, the ``aiworkhub_agent_launch_task``
# path).  Nothing registered -- the CLI, the test suite -- is refused up front
# exactly like the bare claim, so no card is ever claimed without a spawner.
# One registration point keeps ``core`` free of a ``process_launcher`` import.
_registered_launch: LaunchFn | None = None
NO_WORKER_LAUNCHER = "no_worker_launcher_registered"


def register_launcher(launch: LaunchFn | None) -> None:
    """Install (or, with ``None``, remove) the process-spawning ``LaunchFn``."""
    global _registered_launch
    _registered_launch = launch


def launch_registered(task_id: str, runner: str, topic: str, request_id: str) -> Mapping[str, Any]:
    """The ``LaunchFn`` production passes: the registered worker launcher."""
    launch = _registered_launch
    if launch is None:
        return {"ok": False, "stderr": NO_WORKER_LAUNCHER}
    return launch(task_id, runner, topic, request_id)


def spawn_receipt(result: Mapping[str, Any]) -> dict[str, Any]:
    """Map a ``ProcessManager.launch`` reply onto this module's launch result.

    ``ok`` stays ``ok`` only with ``process_started`` set from the reply itself:
    a pid, or a running execution (the provider-free validation replay reports
    ``state: running`` with no pid).  An ``ok`` reply proving neither is
    ``process_started: False``, so the NF-2026-01777 guard releases the claim
    the launcher made under its own ``request_id``.
    """
    if not result.get("ok"):
        reason = result.get("blocked_reason") or result.get("stderr") or result.get("error")
        refusal: dict[str, Any] = {
            "ok": False,
            "stderr": str(reason or "launch_refused_without_reason"),
        }
        serialized = _launch_serialized_behind(result)
        if serialized:
            # NF-2026-03277: keep the serialization answer so reconcile sees a park.
            refusal["serialized_behind"] = serialized
        return refusal
    started = bool(result.get("pid")) or result.get("state") == "running"
    return {**result, "process_started": started}


def _unspawnable_launch_detail(launch: LaunchFn) -> str:
    """Name why ``launch`` can never spawn a worker, or ``""`` when it can."""
    from . import core

    if launch is core.claim_start_exact:
        return "launch_callable_claims_without_spawning_a_worker"
    if launch is launch_registered and _registered_launch is None:
        return NO_WORKER_LAUNCHER
    return ""


def _launch_spawned_no_worker(result: Mapping[str, Any]) -> bool:
    if result.get("process_started") is False:
        return True
    command = result.get("command")
    return isinstance(command, (list, tuple)) and bool(command) and command[0] == "claim-start"


def _release_unstarted_claim(conn: sqlite3.Connection, task_id: str, request_id: str) -> bool:
    """Return this request's own processing/claimed card to pending/unclaimed."""
    row = conn.execute(
        "SELECT card_json FROM tasks WHERE task_id=? AND status='processing' "
        "AND worker_status='claimed'",
        (task_id,),
    ).fetchone()
    if row is None:
        return False
    card = _load_card(row["card_json"])
    if str(card.get("launch_request_id") or "") != request_id:
        return False
    card.pop("launch_request_id", None)
    card.update(status="pending", worker_status="unclaimed", claimed_by=None)
    now = _now()
    cur = conn.execute(
        "UPDATE tasks SET status='pending', worker_status='unclaimed', claimed_by=NULL, "
        "claimed_at=NULL, started_at=NULL, card_json=?, updated_at=? "
        "WHERE task_id=? AND status='processing' AND worker_status='claimed' AND card_json=?",
        (json.dumps(card, ensure_ascii=False), now, task_id, row["card_json"]),
    )
    if cur.rowcount != 1:
        return False
    conn.execute(
        "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) VALUES(?,?,?,?,?)",
        (
            task_id,
            LAUNCH_NOT_STARTED,
            "codex",
            json.dumps(
                {
                    "request_id": request_id,
                    "reason": "claim_without_worker",
                    "schema_id": SCHEMA_ID,
                },
                ensure_ascii=False,
            ),
            now,
        ),
    )
    return True


def _mark_dependency_blocked(
    conn: sqlite3.Connection,
    child: _TaskRow,
    blocked_by: Iterable[str],
    trigger_task_id: str,
) -> bool:
    now = _now()
    blocked = sorted(set(blocked_by))
    found = conn.execute(
        "SELECT card_json FROM tasks WHERE task_id=?", (child.task_id,)
    ).fetchone()
    if found is None:
        return False
    card = _load_card(found["card_json"])
    card.update(
        status="review",
        worker_status="review",
        substatus="dependency_blocked",
        dependency_blocked_by=blocked,
    )
    cur = conn.execute(
        "UPDATE tasks SET status='review', worker_status='review', card_json=?, updated_at=? "
        "WHERE task_id=? AND status='pending' AND worker_status='unclaimed'",
        (json.dumps(card, ensure_ascii=False), now, child.task_id),
    )
    if cur.rowcount != 1:
        return False
    conn.execute(
        "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) VALUES(?,?,?,?,?)",
        (
            child.task_id,
            "dependency_blocked",
            "codex",
            json.dumps(
                {
                    "trigger_task_id": trigger_task_id,
                    "blocked_by": blocked,
                    "schema_id": SCHEMA_ID,
                },
                ensure_ascii=False,
            ),
            now,
        ),
    )
    # dependency_blocked is still a terminal review outcome.  Enqueue its
    # manager wake in the same transaction instead of relying solely on the
    # dispatcher's repair scan.
    origin_thread_id = str(
        child.card.get("origin_thread_id") or ""
    ).strip()
    callback_store.enqueue_callback(
        conn,
        child.task_id,
        origin_thread_id,
        "blocked",
        provider=str(child.card.get("coordinator_provider") or "").strip().lower(),
        episode_id=str(child.card.get("claim_epoch") or 0),
    )
    return True


LAUNCH_SERIALIZED_EVENT = "launch_serialized"


def _reaches(graph: Mapping[str, list[str]], start: str, target: str) -> bool:
    """Whether ``target`` is reachable from ``start`` along ``depends_on`` edges.

    Iterative and bounded by the live task table: every id is expanded once.
    """
    seen: set[str] = set()
    stack = [start]
    while stack:
        node = stack.pop()
        if node == target:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(graph.get(node, ()))
    return False


def _parked_before(card: Mapping[str, Any]) -> bool:
    """Whether launch serialization already parked this card once (NF-2026-03286)."""
    return bool(_serialized_behind(card) or _serialization_released(card))


def _created_strictly_later(blocker_created: str, card_created: str) -> bool:
    """Whether the blocker's ``created_at`` is readable and later than the card's.

    Fail closed: a missing, unreadable or mixed naive/aware value, or an equal
    one, is not "later", so the blocker keeps parking the card.
    """
    try:
        later = datetime.fromisoformat(str(blocker_created or "").strip().replace("Z", "+00:00"))
        own = datetime.fromisoformat(str(card_created or "").strip().replace("Z", "+00:00"))
        return later > own
    except (TypeError, ValueError):
        return False


def add_launch_serialization(
    repo_root: Path | str, task_id: str, blockers: Iterable[str]
) -> dict[str, Any]:
    """NF-2026-03019: durably serialize a pending card behind ``blockers``.

    One ``BEGIN IMMEDIATE`` transaction re-reads the live rows, drops every
    blocker that already reaches ``task_id`` through ``depends_on`` (the new
    edge would close a cycle), merges the rest into the card's ``depends_on``
    with a compare-and-set on ``pending``/unclaimed, and records one
    ``launch_serialized`` event.  ``reconcile`` then starts the card once every
    added dependency is accepted.  Returns ``{"ok", "added", "cyclic",
    "depends_on", "younger_skipped"}``; ``ok`` is False with a named ``reason``
    when the task DB is missing or the card is no longer pending/unclaimed.
    NF-2026-03286: a card parked before (non-empty ``serialized_behind`` or
    ``serialization_released``) is not parked again behind a blocker whose
    ``created_at`` is strictly later than its own; those ids are returned as
    ``younger_skipped`` and, when nothing else is added, one
    ``launch_serialized`` event names them.  An equal, missing or unreadable
    ``created_at`` still parks.
    """
    root = Path(repo_root)
    db = _repo_db(root)
    wanted = list(dict.fromkeys(str(item) for item in blockers if str(item or "").strip()))
    if not db.exists():
        return {"ok": False, "reason": "task_db_missing", "added": [], "cyclic": []}
    with _write_connection(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = _read_rows(conn)
        child = rows.get(task_id)
        if (
            child is None
            or _state(child) != "pending"
            or child.worker_status.strip().lower() not in ACTIVE_WORKER_STATUSES
        ):
            conn.rollback()
            return {"ok": False, "reason": "card_not_pending", "added": [], "cyclic": []}
        graph = {row_id: _depends_on(row.card) for row_id, row in rows.items()}
        # A blocker accepted since the collision verdict no longer writes.
        wanted = [b for b in wanted if not (b in rows and _state(rows[b]) == "success")]
        # NF-2026-03286: a card that already waited once does not park again
        # behind a card created after it; only strictly younger, readable
        # created_at values are skipped (equal/missing/unreadable still park).
        younger_skipped: list[str] = []
        if _parked_before(child.card):
            younger_skipped = [
                b for b in wanted
                if b in rows and _created_strictly_later(rows[b].created_at, child.created_at)
            ]
            wanted = [b for b in wanted if b not in younger_skipped]
        cyclic = [blocker for blocker in wanted if _reaches(graph, blocker, task_id)]
        added = [blocker for blocker in wanted if blocker not in cyclic]
        existing = graph.get(task_id, [])
        depends_on = list(dict.fromkeys([*existing, *added]))
        if not added:
            if not younger_skipped:
                conn.rollback()
            else:
                conn.execute(
                    "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) "
                    "VALUES(?,?,?,?,?)",
                    (
                        task_id,
                        LAUNCH_SERIALIZED_EVENT,
                        "codex",
                        json.dumps(
                            {
                                "schema_id": SCHEMA_ID,
                                "serialized_behind": [],
                                "younger_skipped": younger_skipped,
                                "cyclic_skipped": cyclic,
                                "depends_on": depends_on,
                            },
                            ensure_ascii=False,
                        ),
                        _now(),
                    ),
                )
                conn.commit()
            return {
                "ok": True, "added": [], "cyclic": cyclic,
                "depends_on": depends_on, "younger_skipped": younger_skipped,
            }
        now = _now()
        card = dict(child.card)
        card["depends_on"] = depends_on
        # NF-2026-03033: remember which ids serialization itself added, so
        # reconcile releases them once the blocker stops writing.  An id the
        # author already declared keeps the accepted-only semantics.
        prior_serialized = _serialized_behind(child.card)
        authored = [dep for dep in existing if dep not in prior_serialized]
        card["serialized_behind"] = list(
            dict.fromkeys(
                [*(dep for dep in prior_serialized if dep in depends_on),
                 *(dep for dep in added if dep not in authored)]
            )
        )
        cur = conn.execute(
            "UPDATE tasks SET card_json=?, updated_at=? WHERE task_id=? "
            "AND status='pending' AND COALESCE(worker_status, '') IN ('', 'unclaimed')",
            (json.dumps(card, ensure_ascii=False), now, task_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return {"ok": False, "reason": "card_not_pending", "added": [], "cyclic": cyclic}
        conn.execute(
            "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) VALUES(?,?,?,?,?)",
            (
                task_id,
                LAUNCH_SERIALIZED_EVENT,
                "codex",
                json.dumps(
                    {
                        "schema_id": SCHEMA_ID,
                        "serialized_behind": added,
                        "cyclic_skipped": cyclic,
                        "depends_on": depends_on,
                    },
                    ensure_ascii=False,
                ),
                now,
            ),
        )
        conn.commit()
    return {
        "ok": True, "added": added, "cyclic": cyclic,
        "depends_on": depends_on, "younger_skipped": younger_skipped,
    }


def _release_serialization(
    db: Path,
    task_id: str,
    release: Iterable[str] | None,
    *,
    event: str = LAUNCH_SERIALIZATION_RELEASED_EVENT,
    remember: bool = True,
    record_choice: bool = False,
) -> tuple[_TaskRow | None, list[str]]:
    """NF-2026-03033: drop released, never-accepted serialization blockers.

    The launch dependency gate judges every ``depends_on`` id by acceptance, so
    a blocker that stopped writing without being accepted (blocked, cancelled,
    archived, missing or back to pending) is removed from the card's
    ``depends_on`` and ``serialized_behind`` right before the launch.  One
    ``BEGIN IMMEDIATE`` transaction re-reads the row, drops only ids still
    recorded as serialized (never an authored one), compares-and-sets on
    pending/unclaimed and records one ``event`` when it dropped an id.
    ``release=None`` drops every serialized id (NF-2026-03038, the
    ``parallel_overlap`` override); ``remember`` adds the dropped ids to
    ``serialization_released`` so ``reconcile`` keeps owning the launch.
    ``record_choice`` (NF-2026-03210) also sets ``PARALLEL_OVERLAP_CARD_KEY``
    in the same update, also when nothing is dropped (no event then); a card
    that already carries it exactly ``True`` and drops nothing writes nothing.
    Returns the updated row (``None`` when the card is no longer
    pending/unclaimed) and the dropped ids.
    """
    with _write_connection(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        found = conn.execute(
            "SELECT task_id, runner, topic, status, worker_status, card_json, updated_at "
            "FROM tasks WHERE task_id=? AND COALESCE(archived_at, '') = ''",
            (task_id,),
        ).fetchone()
        live = _task_row(found) if found is not None else None
        if (
            live is None
            or _state(live) != "pending"
            or live.worker_status.strip().lower() not in ACTIVE_WORKER_STATUSES
        ):
            conn.rollback()
            return None, []
        serialized = _serialized_behind(live.card)
        wanted = serialized if release is None else list(dict.fromkeys(release))
        drop = [dep for dep in wanted if dep in serialized]
        # Only the exact boolean True counts as a recorded choice.
        record = record_choice and live.card.get(PARALLEL_OVERLAP_CARD_KEY) is not True
        if not drop and not record:
            conn.rollback()
            return live, []
        card = dict(live.card)
        if drop:
            card["depends_on"] = [dep for dep in _depends_on(card) if dep not in drop]
            card["serialized_behind"] = [dep for dep in serialized if dep not in drop]
            if remember:
                card[SERIALIZATION_RELEASED_KEY] = list(
                    dict.fromkeys([*_serialization_released(live.card), *drop])
                )
        if record:
            card[PARALLEL_OVERLAP_CARD_KEY] = True
        now = _now()
        cur = conn.execute(
            "UPDATE tasks SET card_json=?, updated_at=? WHERE task_id=? "
            "AND status='pending' AND COALESCE(worker_status, '') IN ('', 'unclaimed')",
            (json.dumps(card, ensure_ascii=False), now, task_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return None, []
        if drop:
            # Recording the choice alone changes no edge and so has no event.
            conn.execute(
                "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) "
                "VALUES(?,?,?,?,?)",
                (
                    task_id,
                    event,
                    "codex",
                    json.dumps(
                        {
                            "schema_id": SCHEMA_ID,
                            "released": drop,
                            "depends_on": card["depends_on"],
                        },
                        ensure_ascii=False,
                    ),
                    now,
                ),
            )
        conn.commit()
    row = _TaskRow(
        task_id=live.task_id,
        runner=live.runner,
        topic=live.topic,
        status=live.status,
        worker_status=live.worker_status,
        card=card,
        updated_at=now,
    )
    return row, drop


def override_launch_serialization(repo_root: Path | str, task_id: str) -> dict[str, Any]:
    """NF-2026-03038: ``parallel_overlap=True`` drops exactly the serialization edges.

    A ``serialized_behind`` refusal already wrote its blockers into
    ``depends_on``, so the override that refusal advertises was then refused
    ``dependency_not_done``.  The explicit override removes every id the card
    records under ``serialized_behind`` -- never an authored ``depends_on`` id,
    which the launch dependency gate still judges -- and records one
    ``launch_serialization_overridden`` event.  The dropped ids are not
    remembered as released: the caller's own launch owns this card now.
    NF-2026-03210: the choice itself stays with the card
    (``PARALLEL_OVERLAP_CARD_KEY`` true, same transaction and the same
    pending/unclaimed compare-and-set, also when no edge was there to drop), so
    a later launch of the returned card -- automatic rework, an owed relaunch,
    a manager reject -- does not serialize it behind the cards it already ran
    beside.  A card that never had the override serializes afresh, and a card
    that already carries the choice writes nothing.  Returns ``{"ok",
    "dropped"}``; a missing task DB or a card no longer pending/unclaimed drops
    nothing (``reason`` names which), and a storage error is ``ok`` False with
    a named ``reason``.
    """
    db = _repo_db(Path(repo_root))
    if not db.exists():
        return {"ok": True, "dropped": [], "reason": "task_db_missing"}
    try:
        row, dropped = _release_serialization(
            db, task_id, None, event=LAUNCH_SERIALIZATION_OVERRIDDEN_EVENT, remember=False,
            record_choice=True,
        )
    except sqlite3.Error as exc:
        return {"ok": False, "dropped": [], "reason": f"override:{type(exc).__name__}"}
    if row is None:
        return {"ok": True, "dropped": [], "reason": "card_not_pending"}
    return {"ok": True, "dropped": dropped}


def _reread_row(db: Path, task_id: str) -> _TaskRow | None:
    conn = _read_connection(db)
    try:
        row = conn.execute(
            "SELECT task_id, runner, topic, status, worker_status, card_json, updated_at "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
    finally:
        conn.close()
    return _task_row(row) if row is not None else None


def _ranked_alternative(
    root: Path, card: Mapping[str, Any], circuit: Mapping[str, Any]
) -> tuple[list[dict[str, str]], str]:
    """Every available worker for ``card`` other than its tripped route, best first.

    The ranking is ``aiworkhub_manager_workforce_rank``'s own -- ``rank_task``
    over the fully evidenced ``build_routing_catalog`` -- asked for the card's
    task kind and risk tier.  The caller tries the routes in this order.
    Returns the routes, or an empty list and why not.
    """
    from . import task_store, workforce_catalog, workforce_router

    context = card.get("project_context")
    task_type = (
        str(context.get("task_type") or "code") if isinstance(context, Mapping) else "code"
    ).strip().lower()
    kinds = _RANK_KINDS_BY_TASK_TYPE.get(task_type)
    if kinds is None:
        return [], f"task_type_not_rankable:{task_type[:40]}"
    try:
        task = workforce_router.TaskRequirements.build(
            task_id=str(card.get("task_id") or ""),
            repo_id=task_store.storage_readiness(root).repo_id or "unknown",
            kinds=kinds,
            risk=str(card.get("risk_tier") or "medium"),
        )
        ranked = workforce_catalog.rank_task(
            root, task, catalog=workforce_catalog.build_routing_catalog(root)
        )
    except Exception as exc:  # noqa: BLE001 - an unreadable ranking claims nothing
        return [], f"workforce_rank_unavailable:{type(exc).__name__}"
    tripped = (str(circuit.get("adapter_id") or ""), str(circuit.get("model") or ""))
    targets: list[dict[str, str]] = []
    for candidate in ranked.get("candidates") or []:
        if not isinstance(candidate, Mapping) or candidate.get("excluded") is not False:
            continue
        runner = str(candidate.get("execution_runner") or "")
        route = (str(candidate.get("adapter_id") or ""), str(candidate.get("model") or ""))
        if not runner or not all(route) or runner == card.get("runner") or route == tripped:
            continue
        # Catalog availability reads the short-horizon process ledger while the
        # launch gate reads the canonical event log: ask the gate's question.
        if workforce_catalog.route_circuit_for(root, *route).get("state") == "open":
            continue
        targets.append({"runner": runner, "adapter_id": route[0], "model": route[1]})
    return targets, ("" if targets else "no_compatible_available_worker")


def _quota_circuit_entry(child: _TaskRow, circuit: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "task_id": child.task_id,
        "runner": child.runner,
        "route": f"{circuit.get('adapter_id') or ''}/{circuit.get('model') or ''}",
        "failure_kind": str(circuit.get("failure_kind") or ""),
        "reset_at": str(circuit.get("reset_at") or ""),
        "open_until": str(circuit.get("open_until") or ""),
    }


def _record_route_blocker(
    conn: sqlite3.Connection, task_id: str, blocker: Mapping[str, Any]
) -> bool:
    """Record ``blocker`` on a pending card once per circuit episode.

    The same blocker for the same route is not rewritten while the episode it
    names is still open, so a reconcile tick that learns nothing new leaves the
    card row -- and every hold keyed on its ``updated_at`` -- untouched.
    """
    row = conn.execute(
        "SELECT status, worker_status, card_json FROM tasks WHERE task_id=?",
        (task_id,),
    ).fetchone()
    if row is None or (str(row["status"] or ""), str(row["worker_status"] or "")) != (
        "pending",
        "unclaimed",
    ):
        return False
    card = _load_card(row["card_json"])
    now = _now()
    prior = card.get("operational_blocker")
    if (
        isinstance(prior, Mapping)
        and all(
            prior.get(key) == blocker.get(key)
            for key in ("kind", "reason", "adapter_id", "model")
        )
        and str(prior.get("open_until") or "") > now
    ):
        return False
    card["operational_blocker"] = dict(blocker)
    cur = conn.execute(
        "UPDATE tasks SET card_json=?, updated_at=? "
        "WHERE task_id=? AND status='pending' AND worker_status='unclaimed' AND card_json=?",
        (json.dumps(card, ensure_ascii=False, sort_keys=True), now, task_id, row["card_json"]),
    )
    if cur.rowcount != 1:
        return False
    conn.execute(
        "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) VALUES(?,?,?,?,?)",
        (
            task_id,
            "quota_circuit_reroute_blocked",
            "codex",
            json.dumps({**blocker, "schema_id": SCHEMA_ID}, ensure_ascii=False, sort_keys=True),
            now,
        ),
    )
    return True


def _quota_circuit_hold(
    root: Path, child: _TaskRow, circuit: Mapping[str, Any], reason: str, detail: str
) -> dict[str, Any]:
    """Keep the card pending with ``reason`` recorded on it once; never launch it."""
    blocker = {
        "kind": QUOTA_CIRCUIT_BLOCKER_KIND,
        "reason": reason,
        "adapter_id": str(circuit.get("adapter_id") or "")[:128],
        "model": str(circuit.get("model") or "")[:128],
        "failure_kind": str(circuit.get("failure_kind") or ""),
        "reset_at": str(circuit.get("reset_at") or ""),
        "open_until": str(circuit.get("open_until") or ""),
        "detail": str(detail or "")[:240],
        "observed_at": _now(),
    }
    with _write_connection(_repo_db(root)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        recorded = _record_route_blocker(conn, child.task_id, blocker)
        conn.commit()
    return {
        "action": "blocked",
        "entry": {
            **_quota_circuit_entry(child, circuit),
            "reason": reason,
            "detail": blocker["detail"],
            "blocker_recorded": recorded,
        },
    }


def _quota_circuit_reroute(root: Path, child: _TaskRow) -> dict[str, Any]:
    """Move a pending card off an open quota/auth route circuit (NF-2026-01674).

    ``{"action": "none"}`` when no such circuit pins the card, and the ordinary
    launch path runs unchanged; ``{"action": "rerouted"}`` with the re-read row
    once ``core.reroute_launch_identity`` moved it -- every gate of a manual
    reroute applied; ``{"action": "blocked"}`` when the card must stay pending
    this pass.  It never launches anything itself.
    """
    if "quality_review" in (child.topic, str(child.card.get("topic") or "")):
        return {"action": "none"}  # reviewer routing belongs to the review orchestrator
    card = {
        **child.card,
        "task_id": child.task_id,
        "runner": child.runner,
        "topic": child.topic,
        "status": child.status or "pending",
        "worker_status": child.worker_status or "unclaimed",
    }
    try:
        from . import core

        # reroute_launch_identity acts on core's bound repository only.
        if core.repo_root().resolve() != root.resolve():
            return {"action": "none"}
        verdict = core.quota_circuit_reroute_verdict(root, card)
    except Exception:  # noqa: BLE001 - no verdict is never a reason to move a card
        return {"action": "none"}
    reason = str(verdict.get("reason") or "")
    if reason not in {"eligible", "already_rerouted_this_episode"}:
        return {"action": "none"}
    circuit = dict(verdict.get("circuit") or {})
    if reason == "already_rerouted_this_episode":
        # No ping-pong: a second open circuit inside the episode stays put.
        return _quota_circuit_hold(
            root,
            child,
            circuit,
            QUOTA_CIRCUIT_REROUTE_EXHAUSTED,
            "automatic reroute already used in this circuit episode",
        )
    targets, detail = _ranked_alternative(root, card, circuit)
    if not targets:
        if detail.startswith("workforce_rank_unavailable"):
            # Not a measured absence of capacity: nothing is recorded.
            return {
                "action": "blocked",
                "entry": {
                    **_quota_circuit_entry(child, circuit),
                    "reason": "quota_circuit_rank_unavailable",
                    "detail": detail,
                },
            }
        return _quota_circuit_hold(root, child, circuit, NO_CAPABLE_ROUTE, detail)
    refusals: list[str] = []
    for target in targets:
        try:
            result = core.reroute_launch_identity(
                child.task_id,
                from_runner=child.runner,
                to_runner=target["runner"],
                to_adapter_id=target["adapter_id"],
                to_model=target["model"],
                reason=(
                    "operational_provider_reroute:quota_circuit:"
                    f"failure_kind={circuit.get('failure_kind')}:"
                    f"route={circuit.get('adapter_id')}/{circuit.get('model')}:"
                    f"reset_at={circuit.get('reset_at') or 'unreported'}"
                ),
                topic=child.topic,
                quota_circuit=True,
            )
        except Exception as exc:  # noqa: BLE001 - one refused move must not abort the pass
            result = {"ok": False, "stderr": f"reroute_raised:{type(exc).__name__}"}
        if result.get("ok"):
            break
        # core's own gates read a different catalog than the ranking, so a route
        # they refuse falls through to the next ranked one instead of pinning
        # the card behind the open circuit for the whole episode.
        refusals.append(
            f"{target['runner']}:{str(result.get('stderr') or result.get('error') or '')[:120]}"
        )
    rerouted = _reread_row(_repo_db(root), child.task_id) if result.get("ok") else None
    if rerouted is None:
        return {
            "action": "blocked",
            "entry": {
                **_quota_circuit_entry(child, circuit),
                "reason": "quota_circuit_reroute_refused",
                "detail": "; ".join(refusals)[:240],
            },
        }
    return {
        "action": "rerouted",
        "child": rerouted,
        "receipt": {
            "task_id": child.task_id,
            "authority": "quota_circuit",
            "from_runner": child.runner,
            "from_adapter_id": circuit.get("adapter_id"),
            "from_model": circuit.get("model"),
            "to_runner": rerouted.runner,
            "to_adapter_id": target["adapter_id"],
            "to_model": str(result.get("to_model") or target["model"]),
            "failure_kind": circuit.get("failure_kind"),
            "reset_at": circuit.get("reset_at"),
            "open_until": circuit.get("open_until"),
        },
    }


def reconcile(
    repo_root: Path | str,
    *,
    trigger_task_id: str = "",
    launch: LaunchFn,
    capacity: int | None = None,
    only_task_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Launch newly-ready dependents through the canonical exact claim/start hook.

    The durable exact-once guard is the task row itself: children are updated
    from pending/unclaimed to processing/claimed only by ``launch``. Reloads,
    repeated accept hooks, and concurrent reconcilers therefore race on the
    canonical ``claim_start_exact`` compare-and-update instead of an auxiliary
    resolver state file.

    ``only_task_ids`` (NF-2026-03365) restricts the pass to the named cards:
    every other card is passed over before it is examined, so the periodic pass
    can run a chosen subset through this same launch path.
    """
    root = Path(repo_root)
    db = _repo_db(root)
    outcome: dict[str, Any] = {
        "ok": True,
        "schema_id": SCHEMA_ID,
        "repo_root": str(root),
        "trigger_task_id": trigger_task_id,
        "launched": [],
        "rerouted": [],
        "blocked": [],
        "delayed": [],
        "skipped": [],
        "superseded_resolved": [],
    }
    if not db.exists():
        outcome["ok"] = False
        outcome["error"] = "task_db_missing"
        return outcome

    with _write_connection(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        callback_store.init_db(conn)
        _ensure_holds_table(conn)
        _ensure_manager_holds_table(conn)
        conn.commit()
        rows = _read_rows(conn)
        holds = _all_holds(conn)
        manager_held = {
            str(r[0]) for r in conn.execute("SELECT trigger_task_id FROM dependency_autolaunch_manager_holds")
        }

    # Archived cards walked by the supersede chain, per reconcile and bounded
    # by the task table.  A failed read raises before it is recorded, so it is
    # retried rather than remembered as the end of a chain.
    archived_cards: dict[str, dict[str, Any] | None] = {}

    def archived_card(task_id: str) -> dict[str, Any] | None:
        if task_id not in archived_cards:
            archived_cards[task_id] = _read_archived_card(db, task_id)
        return archived_cards[task_id]

    launched_count = 0
    # NF-2026-03277: oldest card first (creation time, task_id as tie-break), so
    # a younger card with an earlier name never takes shared files from it.
    for child in sorted(rows.values(), key=lambda r: (r.created_at, r.task_id)):
        if only_task_ids is not None and child.task_id not in only_task_ids:
            continue
        deps = _depends_on(child.card)
        # NF-2026-03033: a card whose last serialization blocker was released
        # has no deps left but is still this loop's to launch -- a denied
        # launch must come back here under its hold, never strand.
        if not deps and not (
            _serialization_released(child.card)
            and _state(child) == "pending"
            and child.worker_status.strip().lower() in ACTIVE_WORKER_STATUSES
        ):
            continue
        child_state = _state(child)
        if child_state != "pending" or child.worker_status.strip().lower() not in ACTIVE_WORKER_STATUSES:
            outcome["skipped"].append({"task_id": child.task_id, "reason": f"not_pending_unclaimed:{child_state}"})
            continue
        # NF-2026-03033: ids launch serialization added (``serialized_behind``)
        # only wait while their blocker still writes -- a blocked, cancelled,
        # archived or missing blocker releases the card.  Authored
        # dependencies keep the missing/failed/success rules below.
        serialized = _serialized_behind(child.card)
        authored = [dep for dep in deps if dep not in serialized]
        serial_pairs = [(dep, rows.get(dep)) for dep in deps if dep in serialized]
        try:
            dep_rows, resolved, missing = _dependency_rows(rows, authored, archived_card)
        except sqlite3.Error as exc:
            outcome["delayed"].append(
                {
                    "task_id": child.task_id,
                    "reason": "dependency_resolution_unreadable",
                    "detail": str(exc)[:200],
                }
            )
            continue
        if missing:
            outcome["delayed"].append({"task_id": child.task_id, "reason": "missing_dependencies", "dependencies": missing})
            continue
        if resolved:
            outcome["superseded_resolved"].append({"task_id": child.task_id, "dependencies": resolved})
        # Only a dependency its manager finally failed or cancelled blocks the
        # chain.  One still in review -- red validation, a dead worker, its own
        # blocked dependency -- can yet be returned, repaired or accepted, so
        # the child waits; blocking it was a stop nothing lifted by itself.
        failed = sorted(
            {
                dep.task_id
                for dep in dep_rows
                if (dep.status or str(dep.card.get("status") or "")).strip().lower() in FAILED_STATUSES
            }
        )
        if failed:
            blocked = _guarded_write(
                db, outcome, child.task_id, "dependency_block",
                _mark_dependency_blocked, child, failed, trigger_task_id,
            )
            if blocked is None:
                outcome["delayed"].append({"task_id": child.task_id, "reason": "storage_error"})
            elif blocked:
                outcome["blocked"].append({"task_id": child.task_id, "blocked_by": failed})
            else:
                outcome["delayed"].append(
                    {"task_id": child.task_id, "reason": "dependency_block_race"}
                )
            continue
        waiting = list(
            dict.fromkeys(
                [dep.task_id for dep in dep_rows if _state(dep) != "success"]
                + [dep for dep, row in serial_pairs if not _dependency_met(dep, row, serialized)]
            )
        )
        if waiting:
            outcome["delayed"].append({"task_id": child.task_id, "reason": "waiting_dependencies", "dependencies": waiting})
            continue
        # NF-2026-03168: the manager accepted ``held_by[0]`` with hold_dependents
        # and has not released it: no dependent starts, periodic or startup too.
        held_by = sorted(set(deps) & manager_held)
        if held_by:
            outcome["delayed"].append(
                {
                    "task_id": child.task_id,
                    "reason": HELD_BY_MANAGER,
                    "trigger_task_id": held_by[0],
                    "dependencies": held_by,
                    "release_call": release_hold_call(held_by[0]),
                }
            )
            continue
        release = _unaccepted_serialization(serial_pairs, serialized)
        # NF-2026-01674: a launchable card whose bound route tripped a
        # quota/auth circuit moves to the ranked alternative first, so the
        # launch below is the ordinary one, on the new runner.  The reroute
        # changes the card row, which releases any hold kept for the old one.
        reroute = _quota_circuit_reroute(root, child)
        if reroute["action"] == "blocked":
            outcome["delayed"].append(reroute["entry"])
            continue
        if reroute["action"] == "rerouted":
            outcome["rerouted"].append(reroute["receipt"])
            child = reroute["child"]
        hold = holds.get(child.task_id)
        if hold is not None:
            if child.updated_at and child.updated_at > hold["card_updated_at"]:
                # The card changed since the recorded denial: the hold no
                # longer describes this configuration, so it is released.
                _guarded_write(
                    db, outcome, child.task_id, "release_hold",
                    _clear_seen_hold, child.task_id, hold,
                )
            elif hold["kind"] == "deterministic":
                outcome["skipped"].append(
                    {
                        "task_id": child.task_id,
                        "reason": "deterministic_denial_hold:"
                        + hold["reason"][:120],
                    }
                )
                continue
            elif hold["next_attempt_at"] > _now():
                outcome["delayed"].append(
                    {
                        "task_id": child.task_id,
                        "reason": "transient_backoff_hold",
                        "next_attempt_at": hold["next_attempt_at"],
                    }
                )
                continue
        if capacity is not None and launched_count >= capacity:
            outcome["delayed"].append({"task_id": child.task_id, "reason": "capacity"})
            continue
        unspawnable = _unspawnable_launch_detail(launch)
        if unspawnable:
            # NF-2026-01777: claiming here would strand a card no worker runs.
            outcome["delayed"].append(
                {
                    "task_id": child.task_id,
                    "reason": LAUNCH_NOT_STARTED,
                    "detail": unspawnable,
                }
            )
            continue
        if release:
            released_child, _dropped = _release_serialization(db, child.task_id, release)
            if released_child is None:
                outcome["skipped"].append(
                    {"task_id": child.task_id, "reason": SERIALIZATION_RELEASE_RACE}
                )
                continue
            child = released_child
        request_id = _request_id(trigger_task_id, child.task_id)
        result = dict(launch(child.task_id, child.runner, child.topic, request_id))
        if result.get("ok") and _launch_spawned_no_worker(result):
            # A real launcher claims under the request id it minted and reports.
            claim_request_id = str(result.get("request_id") or request_id)
            with _write_connection(db) as conn:
                conn.execute("BEGIN IMMEDIATE")
                released = _release_unstarted_claim(conn, child.task_id, claim_request_id)
                hold_state = _record_denial(
                    conn, child, f"{LAUNCH_NOT_STARTED}:claim_without_worker"
                )
                conn.commit()
            outcome["delayed"].append(
                {
                    "task_id": child.task_id,
                    "reason": LAUNCH_NOT_STARTED,
                    "detail": "claim_without_worker",
                    "claim_released": released,
                    "denial_kind": hold_state["kind"],
                    "attempts": hold_state["attempts"],
                    "next_attempt_at": hold_state["next_attempt_at"],
                }
            )
        elif result.get("ok"):
            launched_count += 1
            if _settle_needed(hold, child.card):
                _guarded_write(
                    db, outcome, child.task_id, "settle_launched", _settle_launched_card,
                    child.task_id, hold,
                )
            outcome["launched"].append({"task_id": child.task_id, "runner": child.runner, "topic": child.topic})
        else:
            denial = str(result.get("stderr") or result.get("error") or "")
            serialized_ids = _launch_serialized_behind(result)
            if serialized_ids:
                # NF-2026-03277: waiting behind a blocker is not a failed
                # attempt: no denial row, any older hold is cleared, and the
                # new depends_on ids carry the card through the waiting branch.
                if hold is not None:
                    _guarded_write(
                        db, outcome, child.task_id, "clear_serialized_hold",
                        _clear_seen_hold, child.task_id, hold,
                    )
                outcome["delayed"].append(
                    {
                        "task_id": child.task_id,
                        "reason": "waiting_dependencies",
                        "dependencies": serialized_ids,
                    }
                )
                continue
            hold_state = _guarded_write(
                db, outcome, child.task_id, "record_denial", _record_denial, child, denial
            )
            outcome["delayed"].append(
                _launch_not_claimed_entry(child.task_id, denial, hold_state)
            )
    return outcome


def reconcile_after_accept(repo_root: Path | str, accepted_task_id: str, launch: LaunchFn) -> dict[str, Any]:
    """Start the dependents ``accepted_task_id`` held back, once it is accepted.

    NF-2026-03049: a dependent of the accepted card that this pass does not
    start carries the reason on its own card (``DEPENDENT_NOT_STARTED_KEY``),
    so a card still pending after its blocker's accept names why instead of
    stalling silently until a manager launches it by hand.
    """
    outcome = reconcile(repo_root, trigger_task_id=accepted_task_id, launch=launch)
    _record_not_started(Path(repo_root), accepted_task_id, outcome)
    return outcome


def _record_not_started(root: Path, trigger: str, outcome: dict[str, Any]) -> None:
    """Write each unstarted dependent's reason onto its card (NF-2026-03049).

    Only a card that names ``trigger`` in ``depends_on`` or among its
    serialization ids, and is still pending, is annotated; a card skipped as
    not pending is someone else's.  ``updated_at`` is deliberately left alone:
    a denial hold compares it to tell an owner edit from this annotation, and
    bumping it would release every hold on the next pass.
    """
    entries: dict[str, dict[str, Any]] = {}
    for bucket in ("delayed", "blocked", "skipped"):
        for entry in outcome.get(bucket) or []:
            task_id = str(entry.get("task_id") or "")
            reason = str(entry.get("reason") or ("dependency_blocked" if bucket == "blocked" else ""))
            if task_id and task_id not in entries and not reason.startswith("not_pending_unclaimed"):
                entries[task_id] = {**entry, "reason": reason}
    recorded: list[str] = []
    if not outcome.get("ok") or not entries:
        outcome["not_started_recorded"] = recorded
        return
    now = _now()
    try:
        with _write_connection(_repo_db(root)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for task_id in sorted(entries):
                found = conn.execute(
                    "SELECT card_json FROM tasks WHERE task_id=? AND status='pending' "
                    "AND COALESCE(archived_at, '') = ''",
                    (task_id,),
                ).fetchone()
                try:
                    card = json.loads(found["card_json"] or "{}") if found is not None else None
                except (TypeError, ValueError):
                    card = None
                if not isinstance(card, dict):
                    continue
                named = {*_depends_on(card), *_serialized_behind(card), *_serialization_released(card)}
                if trigger not in named:
                    continue
                entry = entries[task_id]
                card[DEPENDENT_NOT_STARTED_KEY] = {
                    "schema_id": SCHEMA_ID,
                    "trigger_task_id": trigger,
                    "reason": entry["reason"][:240],
                    "detail": {
                        key: value[:240] if isinstance(value, str) else value
                        for key, value in entry.items()
                        if key not in ("task_id", "reason")
                    },
                    "recorded_at": now,
                }
                conn.execute(
                    "UPDATE tasks SET card_json=? WHERE task_id=?",
                    (json.dumps(card, ensure_ascii=False, default=str), task_id),
                )
                recorded.append(task_id)
            conn.commit()
    except sqlite3.Error as exc:
        outcome["not_started_record_error"] = f"{type(exc).__name__}:{exc}"[:240]
    outcome["not_started_recorded"] = recorded


def reconcile_startup(repo_root: Path | str, launch: LaunchFn, *, capacity: int | None = None) -> dict[str, Any]:
    return reconcile(repo_root, trigger_task_id="startup", launch=launch, capacity=capacity)


def _transient_retry_state(card: Mapping[str, Any]) -> tuple[int, int] | None:
    """Return ``(attempts, budget)`` for a card still inside its retry budget.

    ``None`` for a card with no ``transient_retry`` record, an unparsable one,
    or one whose stored ``attempts`` already exceeds its own ``budget`` --
    none of those are a candidate for this relaunch.  Exhaustion itself is
    handled entirely by ``task_store.mark_transient_retry`` refusing a further
    attempt and the ordinary terminal path blocking the card; this is a
    second, independent fail-closed check against a corrupted or hand-edited
    record.
    """
    transient = card.get("transient_retry")
    if not isinstance(transient, Mapping):
        return None
    try:
        attempts = int(transient.get("attempts") or 0)
        budget = int(transient.get("budget") or 0)
    except (TypeError, ValueError):
        return None
    if attempts <= 0 or attempts > budget:
        return None
    return attempts, budget


def _transient_retry_request_id(task_id: str, attempts: int) -> str:
    return f"transient-retry-autolaunch:{task_id}:{attempts}"


# NF-2026-01663: a relaunch into a dead network must not burn a retry attempt.
NETWORK_PROBE_HOSTS = ("api.anthropic.com", "api.openai.com", "api.x.ai")
NETWORK_PROBE_PORT = 443
NETWORK_PROBE_ATTEMPT_TIMEOUT_SECONDS = 3.0
NETWORK_PROBE_TOTAL_TIMEOUT_SECONDS = 4.0
# Keys a launch result may carry that are copied onto its launched entry.
_LAUNCH_RECEIPT_KEYS = ("timeout_inherited", "timeout_seconds", "timeout_inherit_reason")


def _host_accepts_tcp(host: str) -> bool:
    try:
        for family, socktype, proto, _canonname, address in socket.getaddrinfo(
            host, NETWORK_PROBE_PORT, type=socket.SOCK_STREAM
        ):
            try:
                with socket.socket(family, socktype, proto) as sock:
                    sock.settimeout(NETWORK_PROBE_ATTEMPT_TIMEOUT_SECONDS)
                    sock.connect(address)
                return True
            except Exception:  # noqa: BLE001 -- this address failed; try the next one
                continue
    except Exception:  # noqa: BLE001 -- any resolver failure means the host is unreachable
        return False
    return False


def network_reachable() -> bool:
    """True when any provider API host accepts TCP on 443 within the probe bound."""
    hosts = NETWORK_PROBE_HOSTS
    workers = min(len(hosts), max(1, (os.cpu_count() or 2) - 1))
    pool = concurrent.futures.ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="network-probe"
    )
    try:
        pending = [pool.submit(_host_accepts_tcp, host) for host in hosts]
        # getaddrinfo ignores socket timeouts, so the overall bound is enforced here.
        return any(
            future.result()
            for future in concurrent.futures.as_completed(
                pending, timeout=NETWORK_PROBE_TOTAL_TIMEOUT_SECONDS
            )
        )
    except Exception:  # noqa: BLE001 -- a timeout or any probe error means unreachable
        return False
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


_QUALITY_REVIEW_OWNED = "quality_review_owned_by_review_orchestrator"


def is_quota_wait_parked(card: Any) -> bool:
    """NF-2026-02884: whether a card is parked by a provider quota refusal (``quota_wait``)."""
    transient = card.get("transient_retry") if isinstance(card, dict) else None
    return isinstance(transient, dict) and str(transient.get("kind") or "") == "quota_wait"


def _release_quota_lane(root: Path, card: Any, now: str) -> tuple[list[str], str]:
    """NF-2026-02996: release the lane a just-launched card runs on.

    The lane is the parked card's own quota provider, else the adapter's route
    family exactly as the launcher keys a quota refusal
    (``process_launcher_provider_failures._quota_provider``).  Returns the
    released task ids and a named error ("" when none); a failed release
    leaves the other cards on their own resume instant.
    """
    from . import process_launcher_provider_failures, task_store

    if not isinstance(card, dict):
        return [], ""
    if is_quota_wait_parked(card):
        provider = str(card["transient_retry"].get("provider") or "")
    else:
        provider = process_launcher_provider_failures._quota_provider(card)
    try:
        return task_store.release_quota_lane(root, provider, now=now), ""
    except (task_store.TaskStoreError, sqlite3.Error, OSError) as exc:
        return [], "quota_lane_release_failed:" + type(exc).__name__[:80]


# NF-2026-03249: a launch the claim accepted is not proof the provider answered.
# A quota lane is released only once the provider SERVED a launch newer than the
# parked card's own refusal.  Evidence, cheapest first: (1) provider token usage
# the supervisor observed for the claimed request (a refusal prints text but
# reports no usage, so raw stdout growth is deliberately NOT evidence); (2) the
# claimed run still processing this long after its claim -- a refusal ends in
# 20-31 s; (3) the run ended for a reason that is not a quota refusal.  The age
# is release evidence only: nothing here ends, times out or kills a run.
QUOTA_SERVED_FALLBACK_SECONDS = 180
_QUOTA_USAGE_PHASE = "provider_usage"
_QUOTA_REFUSAL_MARKERS = ("quota", "rate_limit", "429", "provider_limit")
_QUOTA_ENDED_FIELDS = ("blocker_reason", "terminal_substatus", "substatus", "terminal_failure")


@dataclass
class _QuotaLanePlan:
    """What this scan knows about each quota lane (NF-2026-03249)."""

    parked: dict[str, dict[str, datetime]] = field(default_factory=dict)
    in_flight: set[str] = field(default_factory=set)
    released: set[str] = field(default_factory=set)
    errors: list[dict[str, str]] = field(default_factory=list)


def _quota_lane_of(card: Any) -> str:
    """The normalised quota lane a card's launches run on, or ``""`` (no lane)."""
    from . import process_launcher_provider_failures, task_store

    if not isinstance(card, dict):
        return ""
    if is_quota_wait_parked(card):
        provider: object = card["transient_retry"].get("provider")
    else:
        provider = process_launcher_provider_failures._quota_provider(card)
    lane = task_store._quota_lane_key(provider)
    return "" if lane == "unknown" else lane


def _quota_recorded_at(card: Mapping[str, Any]) -> datetime:
    """When the card's park was recorded; an unreadable stamp is never older than a launch."""
    from . import task_store

    transient = card.get("transient_retry")
    recorded = task_store._utc_instant(
        transient.get("recorded_at") if isinstance(transient, dict) else None
    )
    return recorded or datetime.max.replace(tzinfo=timezone.utc)


def _provider_usage_observed(log_path: Path, request_id: str) -> bool:
    """Whether the supervisor of ``request_id`` observed provider token usage (read-only)."""
    if not request_id:
        return False
    from . import process_event_ledger, process_launcher

    events = process_event_ledger.events_for_requests(log_path, [request_id]).get(request_id, [])
    for event in reversed(events):
        raw = event.get("supervisor_status_path")
        if raw:
            status = process_launcher.read_supervisor_status(Path(str(raw)))
            if status.get("last_meaningful_phase") == _QUOTA_USAGE_PHASE:
                return True
    return False


def _ended_for_non_quota_reason(card: Mapping[str, Any]) -> bool:
    text = " ".join(str(card.get(key) or "") for key in _QUOTA_ENDED_FIELDS).lower()
    return not any(marker in text for marker in _QUOTA_REFUSAL_MARKERS)


def _quota_launch_verdict(
    row: _TaskRow, claimed: datetime, now_dt: datetime, usage_probe: Callable[[dict[str, Any]], bool]
) -> str:
    """``served``, ``in_flight`` or ``none`` for the launch claimed at ``claimed``."""
    state = _state(row)
    if state in {"review", "success"}:
        return "served"
    if state == "failed":
        return "served" if _ended_for_non_quota_reason(row.card) else "none"
    if state != "processing":
        return "none"
    if (now_dt - claimed).total_seconds() >= QUOTA_SERVED_FALLBACK_SECONDS:
        return "served"
    return "served" if usage_probe(row.card) else "in_flight"


def _quota_lane_plan(
    root: Path, rows: Mapping[str, _TaskRow], now: str, process_log_path: Path | str | None
) -> _QuotaLanePlan:
    """Release the lanes whose provider served a launch newer than a parked card's refusal.

    Runs on every scan, so a manual launch the provider served counts too.  A
    card is released only when the served launch is newer than its own recorded
    refusal; a sibling refused after it stays parked.  When every parked card of
    the lane qualifies the lane is released through the single writer
    ``task_store.release_quota_lane``; otherwise only the qualifying cards'
    in-memory gate moves.  A lane with an unserved launch still in flight is
    recorded so the scan starts no second probe on it.
    """
    from . import task_store

    plan = _QuotaLanePlan()
    now_dt = task_store._utc_instant(now) or datetime.now(timezone.utc)
    for row in rows.values():
        if (
            is_quota_wait_parked(row.card)
            and _state(row) == "pending"
            and row.worker_status.strip().lower() in ACTIVE_WORKER_STATUSES
        ):
            lane = _quota_lane_of(row.card)
            if lane:
                plan.parked.setdefault(lane, {})[row.task_id] = _quota_recorded_at(row.card)
    if not plan.parked:
        return plan
    floor = min(rec for cards in plan.parked.values() for rec in cards.values())

    def usage_probe(card: dict[str, Any]) -> bool:
        try:
            if process_log_path:
                log_path = Path(process_log_path)
            else:
                from . import process_launcher

                log_path = Path(
                    os.environ.get(
                        process_launcher.PROCESS_LOG_ENV,
                        str(root / process_launcher.PROCESS_LOG_DEFAULT_REL),
                    )
                )
            return _provider_usage_observed(log_path, str(card.get("launch_request_id") or ""))
        except Exception as exc:  # noqa: BLE001 -- unreadable evidence is named, never "served"
            plan.errors.append(
                {"error": "quota_lane_evidence_unreadable:" + type(exc).__name__[:80]}
            )
            return False

    served_at: dict[str, datetime] = {}
    for row in rows.values():
        claimed = task_store._utc_instant(row.claimed_at)
        if claimed is None or _state(row) == "pending":
            continue
        young = (now_dt - claimed).total_seconds() < QUOTA_SERVED_FALLBACK_SECONDS
        if not (claimed > floor or young):
            continue
        lane = _quota_lane_of(row.card)
        if lane not in plan.parked:
            continue
        verdict = _quota_launch_verdict(row, claimed, now_dt, usage_probe)
        if verdict == "served":
            if lane not in served_at or claimed > served_at[lane]:
                served_at[lane] = claimed
        elif verdict == "in_flight":
            plan.in_flight.add(lane)
    for lane, cards in plan.parked.items():
        served = served_at.get(lane)
        eligible = [tid for tid, recorded in cards.items() if served is not None and recorded < served]
        if not eligible:
            continue
        if len(eligible) == len(cards):
            _released, error = _release_quota_lane(root, rows[eligible[0]].card, now)
            if error:
                plan.errors.append({"lane": lane, "error": error})
                continue
        for task_id in eligible:
            rows[task_id].card["retry_not_before"] = now
        plan.released.update(eligible)
    return plan


def _quota_probe_refusal(
    child: _TaskRow,
    rows: Mapping[str, _TaskRow],
    now: str,
    plan: _QuotaLanePlan,
    probed_lanes: set[str],
) -> tuple[str, str] | None:
    """``(reason, lane)`` when a due quota-parked card must not probe now, else ``None``.

    While no launch on the lane was served, one probe per backoff step: none
    while a launch on the lane is in flight or was started earlier in this
    scan, and none for a card whose lane sibling refused later and is still
    inside its own (doubled) backoff.  A card released by served evidence is
    exempt.
    """
    from . import core

    if child.task_id in plan.released:
        return None
    lane = _quota_lane_of(child.card)
    if not lane:
        return None
    if lane in probed_lanes or lane in plan.in_flight:
        return "quota_lane_probe_in_flight", lane
    mine = _quota_recorded_at(child.card)
    for task_id, recorded in plan.parked.get(lane, {}).items():
        other = rows.get(task_id)
        if (
            task_id != child.task_id
            and other is not None
            and recorded > mine
            and core._transient_retry_backoff_active(other.card, now)
        ):
            return "quota_lane_probe_backoff", lane
    return None


def _reviewer_relaunch_refusal(
    db: Path, task_id: str, reviewer_launch: LaunchFn | None, *, quota_wait: bool = False,
) -> str:
    """Why a due reviewer card is not relaunched by this scan, or ``""``.

    NF-2026-02676: without a bound reviewer launcher nothing here may launch a
    reviewer at all; a card among the review orchestrator's own route attempts
    is retried by the orchestrator, never twice. An unreadable owner fails
    closed under a named reason.

    NF-2026-02884: the one owned-card exception is a ``quota_wait`` park. The
    orchestrator's NF-2026-02277 same-route retry does not cover a child parked
    by a provider quota refusal, so the resume belongs to this scan.
    """
    if reviewer_launch is None:
        return _QUALITY_REVIEW_OWNED
    from . import review_orchestrator

    try:
        owned = review_orchestrator.orchestrator_owns_reviewer_task(db, task_id)
    except Exception as exc:  # noqa: BLE001 -- unknown owner is never "nobody"
        return "quality_review_owner_unreadable:" + type(exc).__name__[:80]
    return _QUALITY_REVIEW_OWNED if owned and not quota_wait else ""


def reconcile_transient_due(
    repo_root: Path | str,
    *,
    launch: LaunchFn,
    capacity: int | None = None,
    online: Callable[[], bool] | None = None,
    reviewer_launch: LaunchFn | None = None,
    process_log_path: Path | str | None = None,
) -> dict[str, Any]:
    """Relaunch pending/unclaimed cards whose transient-retry backoff elapsed.

    ``task_store.mark_transient_retry`` returns a card that failed on a
    transient provider error to pending/unclaimed with ``card.transient_retry``
    and ``retry_not_before`` set, but nothing relaunches it: ``reconcile``
    above only fires for cards with ``depends_on``, at accept/startup. This is
    the periodic-scan counterpart, run on every pass: it selects every
    pending/unclaimed card still inside its own finite transient_retry budget
    whose backoff (``core._transient_retry_backoff_active``) has elapsed, and
    launches each through the identical ``launch`` callable and the same hold
    bookkeeping (``_hold_for``/``_record_denial``/``_clear_hold``) ``reconcile``
    uses -- so a concurrent duplicate attempt loses the race on the same
    canonical ``claim_start_exact`` compare-and-update, never twice for one
    attempt.

    A card whose ``depends_on`` is not yet fully finished is left to
    ``reconcile`` instead, which already understands a missing, failed, or
    still-waiting dependency; this function never guesses at that state.

    ``online`` (NF-2026-01663) is an optional connectivity probe, called at most
    once per pass and only once a card is due: False delays every due card as
    ``network_unreachable`` -- no launch, hold or attempt charged -- and sets
    ``outcome["network"]`` to ``"offline"``. ``None`` means no gate.

    ``reviewer_launch`` (NF-2026-02676) is the bound reviewer launcher, with
    ``launch``'s signature, that relaunches a due ``quality_review`` card the
    review orchestrator does not own. ``None`` leaves every reviewer card
    skipped as before.

    NF-2026-03365: a dependent a launch refused for a passing reason keeps a
    transient hold with ``next_attempt_at``. Once that time has passed and its
    dependencies are met, this pass retries it through ``reconcile`` on that
    card alone. A card with no hold, a deterministic hold or a manager hold is
    never retried here, and a pass with no due card opens no write.
    """
    from . import core

    root = Path(repo_root)
    db = _repo_db(root)
    outcome: dict[str, Any] = {
        "ok": True,
        "schema_id": SCHEMA_ID,
        "repo_root": str(root),
        "launched": [],
        "delayed": [],
        "skipped": [],
    }
    if not db.exists():
        outcome["ok"] = False
        outcome["error"] = "task_db_missing"
        return outcome

    rows, holds, manager_held = _read_snapshot(db)

    now = _now()
    # NF-2026-03249: a lane release is only owed while some card is quota-parked,
    # and only on evidence that the provider SERVED a launch (see ``_quota_lane_plan``).
    quota_parked_present = any(is_quota_wait_parked(row.card) for row in rows.values())
    lane_plan = _QuotaLanePlan()
    probed_lanes: set[str] = set()
    if quota_parked_present:
        lane_plan = _quota_lane_plan(root, rows, now, process_log_path)
        if lane_plan.released:
            outcome["quota_lane_released"] = sorted(lane_plan.released)
        if lane_plan.errors:
            outcome["quota_lane_release_errors"] = list(lane_plan.errors)
    launched_count = 0
    reachable: bool | None = None
    for child in sorted(rows.values(), key=lambda r: r.task_id):
        state = _transient_retry_state(child.card)
        if state is None:
            continue
        attempts, _budget = state
        if _state(child) != "pending" or child.worker_status.strip().lower() not in ACTIVE_WORKER_STATUSES:
            continue
        if core._transient_retry_backoff_active(child.card, now):
            outcome["delayed"].append(
                {
                    "task_id": child.task_id,
                    "reason": "transient_retry_not_due",
                    "retry_not_before": str(child.card.get("retry_not_before") or ""),
                }
            )
            continue
        if quota_parked_present and is_quota_wait_parked(child.card):
            probe_refusal = _quota_probe_refusal(child, rows, now, lane_plan, probed_lanes)
            if probe_refusal:
                outcome["delayed"].append(
                    {"task_id": child.task_id, "reason": probe_refusal[0], "lane": probe_refusal[1]}
                )
                continue
        deps = _depends_on(child.card)
        release: list[str] = []
        if deps:
            # NF-2026-03033: a launch-serialization blocker only has to stop
            # writing; an authored dependency still has to be accepted.
            serialized = _serialized_behind(child.card)
            dep_pairs = [(dep, rows.get(dep)) for dep in deps]
            unmet = [
                dep for dep, dep_row in dep_pairs
                if not _dependency_met(dep, dep_row, serialized)
            ]
            if unmet:
                outcome["skipped"].append(
                    {
                        "task_id": child.task_id,
                        "reason": "unmet_depends_on_owned_by_reconcile",
                        "dependencies": unmet,
                    }
                )
                continue
            release = _unaccepted_serialization(dep_pairs, serialized)
        # NF-2026-01537: a reviewer card is never launched through ``launch``,
        # only through the bound reviewer path. NF-2026-02676: a reviewer
        # started by hand (aiworkhub_quality_reviewer_launch) has no other
        # owner, so it is relaunched here through ``reviewer_launch`` -- same
        # lens, target request, runner and adapter -- inside this same
        # transient budget. A card the review orchestrator launched stays its
        # own: its same-route retry (NF-2026-02277) buys the successor. The one
        # exception is a quota_wait park (NF-2026-02884): that same-route retry
        # does not cover a child parked by a provider quota refusal, so this
        # scan owns its resume through the same bound reviewer path.
        launch_fn = launch
        if (child.topic or "") == "quality_review" or (
            isinstance(child.card, dict)
            and child.card.get("topic") == "quality_review"
        ):
            refusal = _reviewer_relaunch_refusal(
                db, child.task_id, reviewer_launch, quota_wait=is_quota_wait_parked(child.card),
            )
            if refusal or reviewer_launch is None:
                outcome["skipped"].append(
                    {"task_id": child.task_id, "reason": refusal or _QUALITY_REVIEW_OWNED}
                )
                continue
            launch_fn = reviewer_launch
        conn = _read_connection(db)
        try:
            hold = _hold_for(conn, child.task_id)
        finally:
            conn.close()
        if hold is not None:
            if child.updated_at and child.updated_at > hold["card_updated_at"]:
                _guarded_write(
                    db, outcome, child.task_id, "release_hold",
                    _clear_seen_hold, child.task_id, hold,
                )
            elif hold["kind"] == "deterministic":
                outcome["skipped"].append(
                    {
                        "task_id": child.task_id,
                        "reason": "deterministic_denial_hold:" + hold["reason"][:120],
                    }
                )
                continue
            elif hold["next_attempt_at"] > _now():
                outcome["delayed"].append(
                    {
                        "task_id": child.task_id,
                        "reason": "transient_backoff_hold",
                        "next_attempt_at": hold["next_attempt_at"],
                    }
                )
                continue
        if online is not None:
            if reachable is None:
                reachable = bool(online())
                if not reachable:
                    outcome["network"] = "offline"
            if not reachable:
                outcome["delayed"].append(
                    {"task_id": child.task_id, "reason": "network_unreachable"}
                )
                continue
        if capacity is not None and launched_count >= capacity:
            outcome["delayed"].append({"task_id": child.task_id, "reason": "capacity"})
            continue
        if release:
            released_child, _dropped = _release_serialization(db, child.task_id, release)
            if released_child is None:
                outcome["skipped"].append(
                    {"task_id": child.task_id, "reason": SERIALIZATION_RELEASE_RACE}
                )
                continue
            child = released_child
        request_id = _transient_retry_request_id(child.task_id, attempts)
        result = dict(launch_fn(child.task_id, child.runner, child.topic, request_id))
        if result.get("ok"):
            launched_count += 1
            if _settle_needed(hold, child.card):
                _guarded_write(
                    db, outcome, child.task_id, "settle_launched", _settle_launched_card,
                    child.task_id, hold,
                )
            # NF-2026-03249: an accepted launch is not proof the provider answered
            # (three parked cards woke each other 132 times in 2 h 50 min, each
            # refused in 20-31 s).  The lane is released only by ``lane_plan``
            # evidence at the start of a later scan; this launch just occupies
            # the lane's one probe for the rest of this scan.
            if quota_parked_present and is_quota_wait_parked(child.card):
                probed_lanes.add(_quota_lane_of(child.card))
            outcome["launched"].append(
                {
                    "task_id": child.task_id,
                    "runner": child.runner,
                    "topic": child.topic,
                    "attempts": attempts,
                    **{key: result[key] for key in _LAUNCH_RECEIPT_KEYS if key in result},
                }
            )
        else:
            denial = str(result.get("stderr") or result.get("error") or "")
            with _write_connection(db) as conn:
                conn.execute("BEGIN IMMEDIATE")
                hold_state = _record_denial(conn, child, denial)
                conn.commit()
            outcome["delayed"].append(
                {
                    "task_id": child.task_id,
                    "reason": "launch_not_claimed",
                    "stderr": denial[:240],
                    "denial_kind": hold_state["kind"],
                    "attempts": hold_state["attempts"],
                    "next_attempt_at": hold_state["next_attempt_at"],
                }
            )
    # NF-2026-03365: a dependent a launch refused for a passing reason keeps a
    # transient hold, and nothing else retries it. This pass does, once the hold
    # has passed, through ``reconcile`` on just those cards, so the reroute check,
    # serialization release, claim-without-worker guard and denial bookkeeping are
    # the ones reconcile already has. A card with no hold is never selected here.
    waiting_due: list[str] = []
    for child in sorted(rows.values(), key=lambda r: r.task_id):
        hold = _waiting_hold(child, rows, holds.get(child.task_id), manager_held)
        if hold is None:
            continue
        if not hold["next_attempt_at"] or hold["next_attempt_at"] > now:
            outcome["delayed"].append(
                {
                    "task_id": child.task_id,
                    "reason": "transient_backoff_hold",
                    "next_attempt_at": hold["next_attempt_at"],
                }
            )
            continue
        waiting_due.append(child.task_id)
    if not waiting_due:
        return outcome
    # The same connectivity gate as the transient loop above: one probe per pass,
    # reached only now that a card is due.
    if online is not None:
        if reachable is None:
            reachable = bool(online())
            if not reachable:
                outcome["network"] = "offline"
        if not reachable:
            outcome["delayed"].extend(
                {"task_id": task_id, "reason": "network_unreachable"} for task_id in waiting_due
            )
            return outcome
    sub = reconcile(
        root,
        launch=launch,
        capacity=None if capacity is None else max(0, capacity - launched_count),
        only_task_ids=frozenset(waiting_due),
    )
    for key in ("launched", "rerouted", "blocked", "delayed", "skipped", "superseded_resolved"):
        outcome.setdefault(key, []).extend(sub.get(key, []))
    if sub.get("storage_errors"):
        outcome.setdefault("storage_errors", []).extend(sub["storage_errors"])
    return outcome


def _waiting_hold(
    child: _TaskRow,
    rows: dict[str, _TaskRow],
    hold: dict[str, Any] | None,
    manager_held: set[str],
) -> dict[str, Any] | None:
    """The transient hold that lets the periodic pass retry ``child``, or ``None``.

    Structural test only; the timing test is the caller's. Qualifies: a
    transient hold (never deterministic) on a pending, unclaimed card that is
    not manager-held itself, whose every ``depends_on`` is met (or whose last
    serialization blocker a refused launch already dropped) and whose
    ``card_updated_at`` still equals the card's ``updated_at``. A card another
    path owns (a transient_retry budget, a quota park, a reviewer card) and a
    card with no hold are never returned.
    """
    if hold is None or hold["kind"] != "transient":
        return None
    if _state(child) != "pending" or child.worker_status.strip().lower() not in ACTIVE_WORKER_STATUSES:
        return None
    if child.task_id in manager_held or child.card.get("transient_retry"):
        return None
    if is_quota_wait_parked(child.card) or "quality_review" in (child.topic, child.card.get("topic")):
        return None
    deps = _depends_on(child.card)
    if not (deps or _serialization_released(child.card)) or hold["card_updated_at"] != child.updated_at:
        return None
    serialized = _serialized_behind(child.card)
    if not all(_dependency_met(dep, rows.get(dep), serialized) for dep in deps):
        return None
    return hold
