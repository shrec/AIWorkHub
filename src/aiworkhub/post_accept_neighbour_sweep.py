"""NF-2026-02621: accept trusts the finalizer's green neighbour record; drift is swept later.

Measured over 14 days, 306 accepts spent 52.7 h in the accept-time neighbour stage
(median 359 s) with at most 4 catches. The finalizer already runs the same
neighbour selection on the sealed candidate bytes and stops a red candidate
(NF-2026-02436), so re-running it at accept only re-proves canonical drift.

At accept (:func:`accept_neighbour_stage`): exact reuse is unchanged; otherwise a
GREEN finalization record of this request whose candidate digests equal the
accept's candidate bytes is reused even though canonical HEAD moved, and the tests
exact reuse could not cover (the NF-2026-02582 partial-reuse remainder, or the
whole selection when that plan declines) are written atomically to a durable
queue under ``.aiworkhub/runtime/``. After promotion (:func:`after_promotion`) ONE
coalesced background sweep (:func:`run_sweep`, single-flight) drains every queued
entry, runs the deduped union once against canonical HEAD through the existing
neighbour runner (:func:`neighbour_executor`), and on red writes NeedFix-shaped
evidence plus an auto-accept hold that :func:`hold_state` reports and only a green
sweep clears.

Fail closed: no green record, a red or unparsed record, a candidate digest
mismatch, an unknown risk tier, or a queue write failure all run the neighbours
inline exactly as before. NF-2026-02734: high and critical tiers reuse a green
record too; the development budget's ``deferred_tests`` are queued on every path
(inline in budget-sized chunks when the queue cannot be written); a manager
correction runs only its own paths' budgeted selection inline. Nothing here assumes
a language or a runner: entries hold opaque test ids and the sweep runs them with
whatever command the neighbour runner builds for the project.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, MutableMapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from . import accept_neighbour_tests, neighbour_select, platform_io, quality_evidence
from . import worker_workspace as _workspace

# --- the accept-side contract ------------------------------------------------------
PATH_KEY = "neighbour_stage_path"
PATH_EXACT = "reused_finalization_exact"
PATH_DEFERRED = "reused_finalization_green_deferred_sweep"
# NF-2026-02734: a green record reused across a manager correction; only the
# correction's own budgeted selection ran inline.
PATH_CORRECTED = "reused_finalization_green_corrected"
PATH_INLINE = "inline"
QUEUED_COUNT_KEY = "queued_test_count"
QUEUED_TESTS_KEY = "queued_tests"
DEFERRAL_DECLINED_KEY = "deferral_declined"
# NF-2026-02734: why the budget's deferred tests could not be queued, and the inline
# runs that replaced the queue; the correction's selection and its inline run.
DEFERRED_QUEUE_FAILED_KEY = "deferred_queue_failed"
DEFERRED_INLINE_RUNS_KEY = "deferred_inline_runs"
CORRECTION_SELECTION_KEY = "correction_selection"
CORRECTION_RUN_KEY = "correction_run"
# ``accept_phase_seconds`` gains ``neighbour_tests.<path>`` beside ``neighbour_tests``.
PHASE_PREFIX = "neighbour_tests."
# NF-2026-02734: every known tier reuses a green record of these candidate bytes; an
# unknown or empty tier still runs inline (fail closed).
DEFERRABLE_RISK_TIERS = frozenset({
    quality_evidence.RISK_LOW, quality_evidence.RISK_MEDIUM,
    quality_evidence.RISK_HIGH, quality_evidence.RISK_CRITICAL,
})
# Partial-plan refusals that doubt the record or the candidate, never only the drift.
_RECORD_DOUBT_CAUSES = ("finalization_record_unreadable", "candidate_delta_changed")

# --- durable state ------------------------------------------------------------------
RUNTIME_RELATIVE = Path(".aiworkhub") / "runtime" / "post_accept_neighbour_sweep"
QUEUE_ENTRY_SCHEMA_ID = "aiworkhub.post_accept_neighbour_sweep.entry.v1"
SWEEP_EVIDENCE_SCHEMA_ID = "aiworkhub.post_accept_neighbour_sweep.evidence.v1"
HOLD_SCHEMA_ID = "aiworkhub.post_accept_neighbour_sweep.hold.v1"
# The accept-preview blocker kind the auto-accept lane reads (``preview_blocked:<kind>``).
HOLD_BLOCKER_KIND = "post_accept_neighbour_sweep_hold"
# A red sweep re-queues its failing tests under this id so the next sweep re-checks them.
RECHECK_REQUEST_ID = "post-accept-neighbour-sweep-recheck"
SWEEP_REASON = "post_accept_neighbour_sweep"

# NF-2026-02740: finalization no longer runs its neighbours under the test-impact
# recorder (it was on every card's critical path). The accept queues its neighbour
# selection here, one entry per request beside the drift queue; after promotion the
# sweep runs the promoted entries' union ONCE on canonical HEAD with the recorder
# (:func:`record_queued_impact`), harvests that run as one request shard and merges it
# into the map. Recording is advisory: it never changes a sweep status or the hold.
IMPACT_QUEUE_DIRECTORY = "impact_queue"
IMPACT_REASON = "post_accept_impact_record"
# The executor attribute carrying the recorder (:func:`neighbour_executor`); a sweep
# whose executor has none keeps the impact entries queued for one that has it.
IMPACT_RECORDER_ATTR = "impact_recorder"
# The sweep reply / accept-stage evidence keys naming the recording's outcome.
IMPACT_RESULT_KEY = "impact_recording"
IMPACT_QUEUE_FAILED_KEY = "impact_queue_failed"
IMPACT_SHARD_PREFIX = "post-accept-sweep-"

STATUS_GREEN = "green"
STATUS_RED = "red"
STATUS_UNRUNNABLE = "unrunnable"
# NF-2026-02708: a base_red that the sweep tree's git state alone explains -- each red
# node's own failure line is a ``git show HEAD:<path>`` failure on a path untracked on
# canonical whose git state differs in the sweep tree -- is the tree's environment, not
# canonical HEAD's: it is recorded and drained like a green, never holds auto-accept,
# and releases a hold whose required re-check it drained (else that hold never clears).
STATUS_ENVIRONMENT = "environment"
CAUSE_BASE_RED_CANONICAL_UNTRACKED = "base_red_canonical_untracked_state"
# The evidence key :func:`neighbour_executor`'s run stamps with the explaining paths.
BASE_RED_CANONICAL_UNTRACKED_KEY = "base_red_canonical_untracked_paths"
# The evidence key recording the seeded base_red rerun that alone may prove that stamp.
BASE_RED_CANONICAL_UNTRACKED_RERUN_KEY = "base_red_canonical_untracked_rerun"
_GIT_STATE_FAILURE = re.compile(r"exit status 128|fatal: path '")
_GIT_FAILURE_LINE = re.compile(r"CalledProcessError|exit status 128|fatal: path '")
_HEAD_REF = re.compile(r"\bHEAD:([^\s'\"\]\),]+)")
_HEAD_PATH_PATTERNS = (
    re.compile(
        r"fatal: path '([^'\r\n]+)' "
        r"(?:exists on disk, but not in|does not exist in) 'HEAD'"
    ),
    _HEAD_REF,
)

# NF-2026-02643: a red sweep is rerun once, alone and serially (``-n 0``), before it
# holds; an explicit green rerun is green under this cause, and drains like any green.
CAUSE_LOAD_FLAKE_RERUN_GREEN = "load_flake_rerun_green"
# NF-2026-02805: a red rerun that named failures gets one last run of just those nodes
# in a fresh serial process; an explicit green there means the union's order polluted
# them. Green for hold purposes (no hold, no blame); the nodes stay under this key.
CAUSE_ORDER_DEPENDENT_ISOLATED_GREEN = "order_dependent_isolated_green"
ORDER_DEPENDENT_NODES_KEY = "order_dependent_nodes"
# The attribute :func:`neighbour_executor` sets on its executor: the same run with the
# owner's serial command (``accept_neighbour_tests.neighbour_command(serial=True)``).
SERIAL_VARIANT_ATTR = "serial_variant"
# The variant's report of its last run: ``{"serial": bool, "reason": str}``. ``serial`` is
# ``True`` only when a command was really replaced by a different serial one; a variant
# without this report is never recorded as serial.
SERIAL_STATE_ATTR = "serial_state"
# The failed node ids pytest's ``lastfailed`` cache named for a red run (an exception attr).
LASTFAILED_ATTR = "post_accept_sweep_lastfailed"
# Why the ``lastfailed`` enrichment of a refusal failed (an exception attr); the refusal stays.
ENRICHMENT_ERROR_ATTR = "enrichment_error"
# A ``lastfailed`` cache larger than this is not read (bounded work).
MAX_LASTFAILED_BYTES = 1 << 20
# NF-2026-02668: every red attempt records at most this much of what its run printed.
MAX_OUTPUT_TAIL_CHARS = 4096
# NF-2026-02805: each source text is scanned for its first failure block up to this long.
MAX_FAILURE_SCAN_CHARS = 16 * MAX_OUTPUT_TAIL_CHARS
# pytest's per-test traceback header: ``____ test_name ____``.
_TRACEBACK_HEADER = re.compile(r"^_{2,} .+ _{2,}$")
# The hold's reason names at most this many nodes and is cut to this many characters.
HOLD_REASON_NODES = 5
MAX_HOLD_REASON_CHARS = 1024

# NF-2026-02914: every sweep since at least 8 runs recorded red / failures_unparsed with
# failed=[]: the attempt's tail was the runner's reason (``validation_failed:<argv>:...``),
# which starts with thousands of node ids and is cut before any pytest output. The
# executor now keeps the runner rows (the owner's refusal carries none) on the exception
# under this attribute, at most this many rows, and names failures from their output.
ROWS_ATTR = "post_accept_sweep_rows"
MAX_CAPTURED_ROWS = 16
# A ``first_failure`` echoing a runner reason (or a captured command) is never recorded.
_REASON_ECHO_PREFIXES = ("validation_failed:",)
_ECHO_MIN_CHARS = 16
_ECHO_PROBE_CHARS = 120
# pytest's failure-block headers: a collection error names its file; a setup/teardown
# error names its test; a traceback location is ``<file>:<line>:``.
_COLLECTION_HEADER = re.compile(r"^_{2,} ERROR collecting (\S+\.py) _{2,}$")
_PHASE_PREFIX = re.compile(r"^ERROR at (?:setup|teardown) of ")
_TRACEBACK_LOCATION = re.compile(r"^(\S+\.py):\d+:")
# The sweep's node list reaches pytest through ``@<argfile>`` (pytest >= 8.2), one test
# per line, under the checkout's ignored pytest cache; green evidence names the outcome.
ARGFILE_DIRECTORY = Path(".pytest_cache") / "aiworkhub-sweep-args"
ARGFILE_MIN_PYTEST = (8, 2)
ARGFILE_STATE_KEY = "argfile"
# A red without complete names is narrowed (NF-2026-03013: at once, no whole-union
# rerun first, then a red multi-file group per file): at most this many first runs,
# one per test file (merged in order beyond it). Named nodes are the red; when every
# narrowed run is green the sweep is green under CAUSE_NARROWED_GREEN; when nothing can be
# named it is an environment outcome under CAUSE_UNNAMED_AFTER_NARROWING with the measured
# cause, recorded but never holding the lane. The runs stay under NARROWED_KEY; the tests
# of red runs that still named nothing beside named ones under NARROW_UNNAMED_KEY.
MAX_NARROW_RUNS = 16
CAUSE_NARROWED_GREEN = "narrowed_per_file_green"
CAUSE_UNNAMED_AFTER_NARROWING = "failures_unnamed_after_narrowing"
NARROWED_KEY = "narrowed_runs"
NARROW_UNNAMED_KEY = "narrowed_unnamed_tests"

# NF-2026-03013: 56 of 64 sweeps were red, 37 failures_unparsed, and the re-checked
# union grew 74 -> 7262 ids. The latest parallel run printed ``no tests ran`` on a
# 1971-file union and was recorded red; its serial rerun took 6417 s. Now:
# - a run that ran zero tests on a non-empty selection (the owner's NF-2026-02637
#   predicate, ``accept_neighbour_tests._zero_collection_row``) is never red or green:
#   STATUS_INCONCLUSIVE under ``sweep_infrastructure:no_tests_ran``;
# - a red without complete names (and a zero-test first run) is resolved by bounded
#   per-file runs on canonical HEAD (the serial ``-n 0`` variant, so no nested xdist),
#   executed in parallel by a core-derived worker count with headroom (_narrow_workers),
#   never by one serial rerun of the whole union; a red multi-file group is split
#   into its files (at most MAX_ISOLATED_RUNS more runs) so every name is confirmed red
#   in isolation and every isolated-green file is recorded under
#   ISOLATED_GREEN_FILES_KEY and leaves the pending union.
CAUSE_NO_TESTS_RAN = "no_tests_ran"
ISOLATED_GREEN_FILES_KEY = "isolated_green_files"
MAX_ISOLATED_RUNS = 256
NARROW_HEADROOM_FRACTION = 0.25
# An executor may carry an int here: the narrowed runs' worker count (tests, callers).
NARROW_WORKERS_ATTR = "narrow_workers"

# NF-2026-02995: the hold blocked every clean candidate on failures that were not real.
# A sweep ending in a git subprocess timeout or error, or in runner rows that all timed
# out or crashed without naming a node, is INCONCLUSIVE: recorded, nothing drained, no
# hold written or kept, and retried with bounded backoff (RETRY_BASE_SECONDS doubling up
# to RETRY_MAX_SECONDS, at most MAX_INCONCLUSIVE_RETRIES times; the plan sits in
# RETRY_STATE_FILE and under RETRY_RESULT_KEY). An attempt names its reason under
# INFRASTRUCTURE_KEY. The NF-2026-02805 isolated run decides which nodes hold: those it
# found green on current HEAD clear (CLEARED_ON_ISOLATED_RERUN_KEY). A hold measured on a
# HEAD canonical has moved past is re-swept through one RESWEEP_REQUEST_ID entry.
STATUS_INCONCLUSIVE = "inconclusive"
CAUSE_INFRASTRUCTURE = "sweep_infrastructure"
INFRASTRUCTURE_KEY = "infrastructure"
CLEARED_ON_ISOLATED_RERUN_KEY = "cleared_on_isolated_rerun"
RETRY_SCHEMA_ID = "aiworkhub.post_accept_neighbour_sweep.retry.v1"
RETRY_STATE_FILE = "retry.json"
RETRY_RESULT_KEY = "retry"
RETRY_BASE_SECONDS = 60.0
RETRY_MAX_SECONDS = 3600.0
MAX_INCONCLUSIVE_RETRIES = 8
RESWEEP_REQUEST_ID = f"{RECHECK_REQUEST_ID}:resweep"
STALE_HOLD_KEY = "stale_hold_resweep"
STALE_HOLD_SCHEDULED_KEY = "stale_hold_resweep_scheduled"
# A hold's evidence record larger than this is not read (bounded work).
MAX_HOLD_EVIDENCE_BYTES = 1 << 20
_INFRASTRUCTURE_ERRORS: tuple[type[BaseException], ...] = (
    _workspace.GitCommandTimeout, subprocess.TimeoutExpired, TimeoutError,
)
_GIT_EXECUTABLES = frozenset({"git", "git.exe"})

# Bounded work: an entry over this many tests is not deferred (inline run); one sweep
# drains at most this many entries (the rest stay queued for the next pass); reports
# and retained evidence files are capped.
MAX_ENTRY_TESTS = 5000
MAX_SWEEP_ENTRIES = 256
MAX_REPORTED = 200
MAX_EVIDENCE_FILES = 64
# A lock file older than this lease belongs to a sweep that cannot still be running.
LOCK_LEASE_SECONDS = 4 * _workspace.MAX_VALIDATION_SECONDS
# An entry still unpromoted after this long is swept anyway: any promotion of it has
# long landed on canonical HEAD, and an abandoned accept must not pin the queue.
UNPROMOTED_GRACE_SECONDS = LOCK_LEASE_SECONDS
_OID_PATTERN = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# NF-2026-02854: the accept's auto-commit writes this exact trailer line
# (``accept_commit._trailers``; a test asserts the two agree). A queue entry's
# ``accept_commit_state`` is pending until the commit is found, then committed; a
# blame row reads lookup_failed when git could not answer. The trailer lookup never
# yields not_found: it cannot tell a skipped commit from one not yet landed.
ACCEPT_REQUEST_TRAILER = "AIWorkHub-Request: "
ACCEPT_COMMIT_PENDING = "pending"
ACCEPT_COMMIT_COMMITTED = "committed"
ACCEPT_COMMIT_NOT_FOUND = "not_found"
ACCEPT_COMMIT_LOOKUP_FAILED = "lookup_failed"
ACCEPT_COMMIT_LOOKUP_LIMIT = 20

# Repositories with a sweep running in this process (bounded by concurrent sweeps).
_ACTIVE_GUARD = threading.Lock()
# NF-2026-03013: parallel narrowed runs create and remove canonical-HEAD checkouts of one
# repository; those git worktree steps run one at a time (the runs themselves overlap).
_CHECKOUT_LOCK = threading.Lock()
_ACTIVE_REPOS: set[str] = set()


def _switched_off(repo: Any) -> bool:
    """NF-2026-03016: the owner switched neighbour tests off; nothing is swept or held."""
    return (Path(repo) / neighbour_select.NEIGHBOUR_TESTS_OFF).is_file()


def runtime_dir(repo: Any) -> Path:
    return Path(repo) / RUNTIME_RELATIVE


def _queue_dir(repo: Any) -> Path:
    return runtime_dir(repo) / "queue"


def _impact_queue_dir(repo: Any) -> Path:
    return runtime_dir(repo) / IMPACT_QUEUE_DIRECTORY


def _lock_path(repo: Any) -> Path:
    return runtime_dir(repo) / "sweep.lock"


def hold_path(repo: Any) -> Path:
    return runtime_dir(repo) / "auto_accept_hold.json"


def _evidence_dir(repo: Any) -> Path:
    return runtime_dir(repo) / "evidence"


def _entry_path(repo: Any, request_id: str) -> Path:
    digest = hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:32]
    return _queue_dir(repo) / f"{digest}.json"


def _write_json_replace(path: Path, payload: Mapping[str, Any]) -> None:
    """Write ``payload`` to a sibling temp file, then publish it with the shared replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, sort_keys=True, indent=1).encode("utf-8")
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        # No fsync: readers only ever see a whole file (atomic replace); a file torn by
        # a power loss reads as unreadable, which the sweep treats as red (fail closed).
        with open(temp, "wb") as handle:
            handle.write(data)
        platform_io.atomic_replace(temp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temp.unlink()


def _head_oid(repo: Any) -> str | None:
    try:
        oid = _workspace._repository_head_oid(Path(repo))
    except Exception:  # noqa: BLE001 -- an unknown HEAD is recorded as unknown
        return None
    return _oid(oid)


# --- accept -------------------------------------------------------------------------


def subset_runner(
    card: Any, *, run: Callable[..., Any], workspace: Any, route_metadata: Any
) -> Callable[[accept_neighbour_tests.NeighbourSelection], Mapping[str, Any]]:
    """The accept's ``run_subset``: one budgeted selection through the neighbour runner.

    NF-2026-02734: built here so the accept site keeps exactly one inline
    ``run_neighbour_tests`` call and no closure parameters of its own.
    """

    def _run(subset: accept_neighbour_tests.NeighbourSelection) -> Mapping[str, Any]:
        return accept_neighbour_tests.run_neighbour_tests(
            subset, card, run=run, workspace=workspace, route_metadata=route_metadata,
        )

    return _run


def corrected_selector(
    repo: Any, declared_commands: Sequence[str], *, candidate_root: Any
) -> Callable[[Sequence[str]], accept_neighbour_tests.NeighbourSelection]:
    """The accept's ``select_corrected``: the budgeted selection of a correction's paths."""

    def _select(paths: Sequence[str]) -> accept_neighbour_tests.NeighbourSelection:
        return accept_neighbour_tests.select_neighbour_tests(
            repo, paths, declared_commands, candidate_root=candidate_root,
        )

    return _select


def accept_neighbour_stage(
    selection: accept_neighbour_tests.NeighbourSelection,
    finalizer_reuse: Mapping[str, Any] | None,
    union_reuse: Mapping[str, Any] | None,
    *,
    inline: Callable[[], Mapping[str, Any]],
    combined_tree: Mapping[str, Any] | None,
    workspace: Any,
    request_id: str | None,
    task_id: str | None,
    candidate_paths: Iterable[Any] | None,
    risk_tier: Any,
    repo: Any,
    phases: MutableMapping[str, float] | None = None,
    clock: Callable[[], float] = time.monotonic,
    run_subset: Callable[[accept_neighbour_tests.NeighbourSelection], Mapping[str, Any]]
    | None = None,
    finalization_record: Mapping[str, Any] | None = None,
    corrected_paths: Iterable[Any] | None = None,
    select_corrected: Callable[[Sequence[str]], accept_neighbour_tests.NeighbourSelection]
    | None = None,
) -> dict[str, Any]:
    """The accept's neighbour evidence: exact reuse, green-deferred, else ``inline()``.

    The evidence names the path under :data:`PATH_KEY` and the queued count under
    :data:`QUEUED_COUNT_KEY`; an inline run names why deferral was declined under
    :data:`DEFERRAL_DECLINED_KEY`. ``phases`` (the accept's phase recorder) gains
    the stage's seconds under ``neighbour_tests.<path>``.

    NF-2026-02734: ``selection.deferred_tests`` (what the development budget cut) are
    queued on every path; when the queue cannot be written they run inline through
    ``run_subset`` in budget-sized chunks and the cause is named under
    :data:`DEFERRED_QUEUE_FAILED_KEY`. ``finalization_record`` is the finalizer record
    the green-deferred path reads (default ``finalizer_reuse``). With
    ``corrected_paths`` (a manager correction) that record is reused when only the
    corrected paths differ, and only ``select_corrected(corrected_paths)`` -- the
    budgeted selection of the correction's own paths -- runs inline (``run_subset``).
    NF-2026-02740: on every path ``selection.tests`` is queued for the post-accept
    impact recording (:func:`queue_impact_recording`); a failed write is named under
    :data:`IMPACT_QUEUE_FAILED_KEY` and never refuses the accept.
    """
    started = clock()
    path = PATH_INLINE
    candidates = None if candidate_paths is None else list(candidate_paths)
    corrected = (
        None if corrected_paths is None
        else sorted(dict.fromkeys(str(item) for item in corrected_paths))
    )
    queue_context: dict[str, Any] = {
        "repo": repo, "request_id": request_id, "task_id": task_id,
        "workspace": workspace, "candidate_paths": candidates, "run_subset": run_subset,
    }
    impact_cause = queue_impact_recording(
        repo, request_id=request_id, task_id=task_id, tests=selection.tests
    )
    try:
        exact = accept_neighbour_tests.reused_finalization_neighbours(
            finalizer_reuse, union_reuse, selection
        )
        if exact is not None:
            path = PATH_EXACT
            evidence = {**dict(exact), PATH_KEY: path, QUEUED_COUNT_KEY: 0}
            evidence = _with_budget_deferred(evidence, selection, **queue_context)
            return _impact_noted(evidence, impact_cause)
        deferred, declined = _deferred_evidence(
            selection,
            finalizer_reuse if finalization_record is None else finalization_record,
            combined_tree, workspace=workspace,
            request_id=request_id, task_id=task_id, candidate_paths=candidates,
            risk_tier=risk_tier, repo=repo, corrected_paths=corrected,
            select_corrected=select_corrected, run_subset=run_subset,
        )
        if deferred is not None:
            path = PATH_DEFERRED if corrected is None else PATH_CORRECTED
            return _impact_noted({**deferred, PATH_KEY: path}, impact_cause)
        evidence = dict(inline())
        evidence[PATH_KEY] = path
        evidence.setdefault(QUEUED_COUNT_KEY, 0)
        if declined:
            evidence[DEFERRAL_DECLINED_KEY] = declined
        evidence = _with_budget_deferred(evidence, selection, **queue_context)
        return _impact_noted(evidence, impact_cause)
    finally:
        if phases is not None:
            key = PHASE_PREFIX + path
            phases[key] = phases.get(key, 0.0) + max(0.0, clock() - started)


IMPACT_ENTRY_SCHEMA_ID = "aiworkhub.post_accept_neighbour_sweep.impact_entry.v1"


def _impact_entry_path(repo: Any, request_id: str) -> Path:
    return _impact_queue_dir(repo) / _entry_path(repo, request_id).name


def queue_impact_recording(
    repo: Any, *, request_id: str | None, task_id: str | None, tests: Sequence[Any]
) -> str:
    """NF-2026-02740: queue this accept's neighbour selection for the recorded sweep run.

    One entry per request (a re-run rewrites it), unpromoted until :func:`after_promotion`
    stamps it; only a promoted entry is ever recorded. ``""`` when written or when there is
    nothing to key or record (no selection, request or repository); else the named cause.
    """
    if not tests or repo is None or not str(repo) or not request_id:
        return ""
    listed = list(dict.fromkeys(str(test) for test in tests))
    if len(listed) > MAX_ENTRY_TESTS:
        return f"impact_entry_over_limit:{len(listed)}>{MAX_ENTRY_TESTS}"
    entry = {
        "schema_id": IMPACT_ENTRY_SCHEMA_ID,
        "request_id": str(request_id),
        "task_id": str(task_id or ""),
        "tests": listed,
        "promoted": False,
        "queued_at": time.time(),
    }
    try:
        _write_json_replace(_impact_entry_path(repo, str(request_id)), entry)
    except (OSError, TypeError, ValueError) as exc:
        return f"impact_queue_write_failed:{type(exc).__name__}"
    return ""


def _impact_noted(evidence: dict[str, Any], cause: str) -> dict[str, Any]:
    if cause:
        evidence[IMPACT_QUEUE_FAILED_KEY] = cause
    return evidence


def _queue_cause(
    tests: Sequence[str],
    *,
    repo: Any,
    request_id: str | None,
    task_id: str | None,
    workspace: Any,
    candidate_paths: Sequence[Any] | None,
) -> str:
    """Enqueue ``tests`` (one entry per request); ``""`` on success, else the named cause."""
    if len(tests) > MAX_ENTRY_TESTS:
        return f"queue_entry_over_limit:{len(tests)}>{MAX_ENTRY_TESTS}"
    try:
        enqueue(
            repo, request_id=str(request_id or ""), task_id=task_id,
            canonical_head=getattr(workspace, "base_oid", None),
            changed_paths=list(candidate_paths or ()), tests=tests,
        )
    except (OSError, TypeError, ValueError) as exc:
        return f"queue_write_failed:{type(exc).__name__}"
    return ""


def _queued_fields(queued: Sequence[str]) -> dict[str, Any]:
    return {
        QUEUED_TESTS_KEY: list(queued[:MAX_REPORTED]),
        QUEUED_COUNT_KEY: len(queued),
        "deferred_to": SWEEP_REASON if queued else None,
        "rerun_deferred": bool(queued),
    }


def _budget_chunks(tests: Sequence[str]) -> list[list[str]]:
    """``tests`` grouped by file, at most ``DEV_NEIGHBOUR_BUDGET_FILES`` files per chunk."""
    files: dict[str, list[str]] = {}
    for test in tests:
        files.setdefault(accept_neighbour_tests._entry_file(test), []).append(test)
    groups = list(files.values())
    size = accept_neighbour_tests.DEV_NEIGHBOUR_BUDGET_FILES
    return [
        [test for group in groups[start:start + size] for test in group]
        for start in range(0, len(groups), size)
    ]


def _with_budget_deferred(
    evidence: dict[str, Any],
    selection: accept_neighbour_tests.NeighbourSelection,
    *,
    repo: Any,
    request_id: str | None,
    task_id: str | None,
    workspace: Any,
    candidate_paths: Sequence[Any] | None,
    run_subset: Callable[[accept_neighbour_tests.NeighbourSelection], Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """NF-2026-02734: queue the budget's deferred tests, or run them inline (fail closed).

    A queue failure runs them in budget-sized chunks through ``run_subset`` (a red
    chunk raises and refuses the accept); with no runner the accept refuses, naming
    the cause. Never silently dropped.
    """
    deferred = list(selection.deferred_tests)
    if not deferred:
        return evidence
    cause = _queue_cause(
        deferred, repo=repo, request_id=request_id, task_id=task_id,
        workspace=workspace, candidate_paths=candidate_paths,
    )
    if not cause:
        evidence.update(_queued_fields(deferred))
        return evidence
    evidence[DEFERRED_QUEUE_FAILED_KEY] = cause
    if run_subset is None:
        raise _workspace.WorkspaceError(
            f"{accept_neighbour_tests.NEIGHBOUR_FAILURE_PREFIX}deferred_unrunnable:{cause}"
        )
    runs: list[dict[str, Any]] = []
    for chunk in _budget_chunks(deferred):
        # A red chunk raises inside the runner; one that returned is green.
        ran = dict(run_subset(replace(selection, tests=tuple(chunk), deferred_tests=())))
        runs.append({
            "tests": list(chunk[:MAX_REPORTED]),
            "test_count": len(chunk),
            "passed": ran.get("passed", True) is True,
            "duration_seconds": ran.get("duration_seconds"),
        })
    evidence[DEFERRED_INLINE_RUNS_KEY] = runs
    if not all(run["passed"] for run in runs):
        evidence["passed"] = False
    return evidence


def _deferred_evidence(
    selection: accept_neighbour_tests.NeighbourSelection,
    finalizer_reuse: Mapping[str, Any] | None,
    combined_tree: Mapping[str, Any] | None,
    *,
    workspace: Any,
    request_id: str | None,
    task_id: str | None,
    candidate_paths: Iterable[Any] | None,
    risk_tier: Any,
    repo: Any,
    corrected_paths: Sequence[str] | None = None,
    select_corrected: Callable[[Sequence[str]], accept_neighbour_tests.NeighbourSelection]
    | None = None,
    run_subset: Callable[[accept_neighbour_tests.NeighbourSelection], Mapping[str, Any]]
    | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """``(evidence, "")`` when the green record is reused and the remainder queued.

    Else ``(None, cause)``: the caller runs the neighbours inline. NF-2026-02734: the
    queued remainder includes the budget's ``deferred_tests``; with ``corrected_paths``
    the correction's own budgeted selection runs inline first and joins the evidence.
    """
    if not selection.tests:
        return None, "no_selection"
    tier = str(risk_tier or "").strip().lower()
    if tier not in DEFERRABLE_RISK_TIERS:
        return None, f"risk_tier:{tier or 'unknown'}"
    if repo is None or not str(repo):
        return None, "repo_unknown"
    if corrected_paths is not None and (select_corrected is None or run_subset is None):
        return None, "correction_runner_missing"
    owner = accept_neighbour_tests
    candidates = list(candidate_paths or ())
    try:
        # A green record of THIS request (never red, unparsed or another request's) ...
        _snapshot, recorded = owner._green_finalization_record(finalizer_reuse, request_id)
        tree = owner._tree_root(workspace)
        if tree is None:
            raise owner._PartialReuseDeclined("accept_tree_unknown")
        # ... for exactly these candidate bytes (a correction may differ only in its paths).
        owner._require_same_candidate(recorded, Path(tree), candidates, corrected_paths)
    except owner._PartialReuseDeclined as exc:
        return None, str(exc) or "finalization_record_declined"
    plan: Mapping[str, Any] | None = None
    plan_declined = ""
    try:
        plan = owner._partial_reuse_plan(
            selection, finalizer_reuse, combined_tree or {}, workspace=workspace,
            request_id=request_id, candidate_paths=candidates, corrected_paths=corrected_paths,
        )
    except owner._PartialReuseDeclined as exc:
        # The drift cannot be narrowed (e.g. a non-import-mapped path): the sweep
        # re-checks the whole selection, which keeps this language-general.
        plan_declined = str(exc) or "partial_reuse_declined"
        # ... but an unparsed record or a changed candidate proves nothing: inline run.
        if plan_declined.startswith(_RECORD_DOUBT_CAUSES):
            return None, plan_declined
    correction = None
    if corrected_paths is not None and select_corrected is not None:
        correction = select_corrected(list(corrected_paths))
    ran_inline = set(correction.tests) if correction is not None else set()
    remainder = list(selection.tests) if plan is None else [str(test) for test in plan["rerun"]]
    queued = [
        test for test in dict.fromkeys([
            *remainder, *selection.deferred_tests,
            *(correction.deferred_tests if correction is not None else ()),
        ])
        if test not in ran_inline
    ]
    if len(queued) > MAX_ENTRY_TESTS:
        return None, f"queue_entry_over_limit:{len(queued)}>{MAX_ENTRY_TESTS}"
    correction_run: dict[str, Any] | None = None
    if correction is not None and correction.tests and run_subset is not None:
        # A red correction run raises inside the runner and refuses the accept.
        correction_run = dict(run_subset(replace(correction, deferred_tests=())))
    if queued:
        cause = _queue_cause(
            queued, repo=repo, request_id=request_id, task_id=task_id,
            workspace=workspace, candidate_paths=candidates,
        )
        if cause:
            return None, cause
    if plan is not None:
        evidence = owner._partial_evidence(selection, plan, None)
    else:
        evidence = {
            **selection.evidence(),
            "passed": True,
            "duration_seconds": 0.0,
            "reused_from": owner.FINALIZATION_REUSE_SOURCE,
            owner.PARTIAL_REUSE_DECLINED_KEY: plan_declined,
        }
    if correction is not None:
        evidence.update({
            owner.CORRECTED_PATHS_KEY: list(corrected_paths or ()),
            CORRECTION_SELECTION_KEY: correction.evidence(),
            CORRECTION_RUN_KEY: correction_run,
        })
        if correction_run is not None and correction_run.get("passed", True) is not True:
            evidence["passed"] = False
    evidence.update(_queued_fields(queued))
    return evidence, ""


def enqueue(
    repo: Any,
    *,
    request_id: str,
    task_id: str | None,
    canonical_head: Any,
    changed_paths: Iterable[Any],
    tests: Sequence[Any],
    caused_by: Sequence[Mapping[str, Any]] = (),
    promoted_commit: str | None = None,
) -> Path:
    """Atomically write one queue entry; one file per request, so a re-run rewrites it.

    An accept enqueues before its promotion (``promoted_commit`` unset); a sweep
    drains the entry only once :func:`after_promotion` stamped the commit and the
    swept HEAD contains it. A re-check entry is born promoted onto its sweep's HEAD.
    """
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("request_id_missing")
    commit = _oid(promoted_commit)
    entry = {
        "schema_id": QUEUE_ENTRY_SCHEMA_ID,
        "request_id": request_id,
        "task_id": str(task_id or ""),
        "canonical_head": canonical_head if isinstance(canonical_head, str) else None,
        # Stamped by :func:`after_promotion`: the canonical commit the promotion landed on.
        "promoted_commit": commit,
        "promoted": commit is not None,
        "changed_paths": sorted(dict.fromkeys(str(path) for path in changed_paths)),
        "tests": list(dict.fromkeys(str(test) for test in tests)),
        "caused_by": [dict(row) for row in caused_by][:MAX_REPORTED],
        "queued_at": time.time(),
    }
    path = _entry_path(repo, request_id)
    _write_json_replace(path, entry)
    return path


def queued_entries(repo: Any) -> list[dict[str, Any]]:
    """Every readable queued entry (read-only), in file-name order."""
    return [entry for _path, _raw, entry in _snapshot(repo)[0]]


def _snapshot(
    repo: Any, directory: Path | None = None
) -> tuple[list[tuple[Path, bytes, dict[str, Any]]], list[str]]:
    """The first :data:`MAX_SWEEP_ENTRIES` entries with their exact bytes, plus unreadable names.

    ``directory`` defaults to the drift queue; NF-2026-02740 reads the impact queue with it.
    """
    folder = _queue_dir(repo) if directory is None else directory
    try:
        names = sorted(path for path in folder.glob("*.json") if path.is_file())
    except OSError:
        return [], []
    entries: list[tuple[Path, bytes, dict[str, Any]]] = []
    unreadable: list[str] = []
    for path in names[:MAX_SWEEP_ENTRIES]:
        try:
            raw = path.read_bytes()
            entry = json.loads(raw)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            unreadable.append(path.name)
            continue
        tests = entry.get("tests") if isinstance(entry, dict) else None
        if not isinstance(tests, list) or not all(isinstance(test, str) for test in tests):
            unreadable.append(path.name)
            continue
        entries.append((path, raw, entry))
    return entries, unreadable


# --- promotion and the sweep --------------------------------------------------------


def after_promotion(
    repo: Any,
    request_id: str,
    *,
    execute: Callable[[tuple[str, ...]], Mapping[str, Any]],
    start: Callable[[Callable[[], Any]], Any] | None = None,
) -> dict[str, Any] | None:
    """Stamp this request's entry with the promoted commit and schedule one sweep.

    ``None`` when nothing is queued, so an accept that deferred nothing replies as before.
    NF-2026-02740: this request's impact entry is stamped too (``impact_entry_promoted``),
    and it alone schedules the sweep that records it.
    NF-2026-02995: with nothing queued, a hold measured on another HEAD
    (:func:`hold_may_be_stale`) still schedules a sweep, which re-sweeps that hold: a held
    lane promotes nothing on its own, so without this its hold would never be re-checked.
    """
    entries, unreadable = _snapshot(repo)
    impact_path = _impact_entry_path(repo, request_id) if request_id else None
    impact = (
        _stamp_promoted(repo, impact_path)
        if impact_path is not None and impact_path.is_file() else None
    )
    impact_reply = {} if impact is None else {"impact_entry_promoted": impact}
    if not entries and not unreadable:
        if impact is None:
            if not hold_may_be_stale(repo):
                return None
            return {
                STALE_HOLD_SCHEDULED_KEY: True, **schedule_sweep(repo, execute, start=start),
            }
        return {**impact_reply, **schedule_sweep(repo, execute, start=start)}
    path = _entry_path(repo, request_id) if request_id else None
    stamped = path is not None and path.is_file() and _stamp_promoted(repo, path)
    return {
        "queued_entry_promoted": stamped, **impact_reply,
        **schedule_sweep(repo, execute, start=start),
    }


def _stamp_promoted(repo: Any, path: Path) -> bool:
    """Mark the entry at ``path`` promoted; ``False`` when it cannot be.

    NF-2026-02854: this runs before the accept's auto-commit, so HEAD is the commit's
    parent. It is kept as ``canonical_head_before``; ``promoted_commit`` stays unset and
    ``accept_commit_state`` is ``pending`` until a sweep finds the accept's own commit
    (:func:`accept_commit_oid`). A skipped or failed commit never gains one.
    """
    try:
        entry = json.loads(path.read_bytes())
        entry.update(
            promoted=True, promoted_commit=None, accept_commit_state=ACCEPT_COMMIT_PENDING,
            canonical_head_before=_head_oid(repo),
        )
        _write_json_replace(path, entry)
    except (OSError, ValueError, AttributeError):
        return False
    return True


def schedule_sweep(
    repo: Any,
    execute: Callable[[tuple[str, ...]], Mapping[str, Any]],
    *,
    start: Callable[[Callable[[], Any]], Any] | None = None,
) -> dict[str, Any]:
    """Start one background :func:`run_sweep`; ``start`` is injectable for tests.

    NF-2026-02995: that sweep retries itself after an inconclusive outcome
    (:func:`start_retry_timer`, bounded backoff and count).
    """

    def job() -> dict[str, Any]:
        return run_sweep(repo, execute=execute, schedule_retry=start_retry_timer)

    try:
        (start or _start_thread)(job)
    except Exception as exc:  # noqa: BLE001 -- the entries stay queued for the next pass
        return {"sweep_scheduled": False, "reason": f"start_failed:{type(exc).__name__}"}
    return {"sweep_scheduled": True}


def _start_thread(target: Callable[[], Any]) -> None:
    def guarded() -> None:
        with contextlib.suppress(Exception):
            target()

    threading.Thread(target=guarded, name="aiworkhub-post-accept-neighbour-sweep", daemon=True).start()


def neighbour_executor(
    repo: Any,
    card: Mapping[str, Any],
    run: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    route_metadata: Mapping[str, Any],
) -> Callable[[tuple[str, ...]], Mapping[str, Any]]:
    """The production sweep: the existing neighbour runner on a checkout of canonical HEAD.

    :func:`accept_neighbour_tests.run_neighbour_tests` keeps its host slot (width
    budget), its serial rerun of failed nodes and its command building. Its base-red
    comparison is pointed at the same HEAD tree, so a node red there is reported as
    ``base_red``, which :func:`run_sweep` counts as a failure. The executor carries
    the same run under :data:`SERIAL_VARIANT_ATTR`, its selection command built by the
    owner with ``serial=True`` (:func:`_serial_run`); that variant reports under
    :data:`SERIAL_STATE_ATTR` whether its last run really ran a serial command.
    NF-2026-02740: it carries the impact recorder under :data:`IMPACT_RECORDER_ATTR`.
    """
    execute = _neighbour_execute(repo, card, run, route_metadata)
    setattr(
        execute, SERIAL_VARIANT_ATTR, _neighbour_execute(repo, card, run, route_metadata, serial=True)
    )
    setattr(execute, IMPACT_RECORDER_ATTR, _impact_recorder(repo, card, run, route_metadata))
    # NF-2026-03013: each call opens its own canonical-HEAD checkout and its serial report
    # is per thread, so narrowed runs may call it in parallel (core-derived width).
    setattr(execute, NARROW_WORKERS_ATTR, core_narrow_workers)
    return execute


def _impact_recorder(
    repo: Any,
    card: Mapping[str, Any],
    run: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    route_metadata: Mapping[str, Any],
) -> Callable[[tuple[str, ...], str], Mapping[str, Any]]:
    """NF-2026-02740: the recorded run of ``tests`` on a checkout of canonical HEAD."""
    owner = accept_neighbour_tests

    def record(tests: tuple[str, ...], shard_id: str) -> Mapping[str, Any]:
        anchor = SimpleNamespace(repo=Path(repo), allowed_writes=())
        with owner.base_commit_workspace(anchor, card) as base:
            return record_impact_in_tree(
                repo, tests, shard_id, card=card, run=run, workspace=base,
                route_metadata=route_metadata,
            )

    return record


def record_impact_in_tree(
    repo: Any,
    tests: Sequence[str],
    shard_id: str,
    *,
    card: Mapping[str, Any],
    run: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    workspace: Any,
    route_metadata: Mapping[str, Any],
) -> dict[str, Any]:
    """NF-2026-02740: run ``tests`` in ``workspace`` with the recorder, harvest, then merge.

    The owner's runner (:func:`accept_neighbour_tests.run_neighbour_tests`) keeps its
    host slot and its rerun rules; only a green recorded run is harvested
    (:func:`accept_neighbour_tests.record_impact_shard`, as ``shard_id``) and merged into
    ``repo``'s map (:func:`accept_neighbour_tests.merge_accepted_impact_shard`), which
    refuses unless ``repo`` still holds every recorded digest. Never raises: ``shard``
    and ``merge`` name each step's outcome (``merge`` is ``None`` when none was tried).
    """
    owner = accept_neighbour_tests
    selection = owner.NeighbourSelection(tests=tuple(tests), reason=IMPACT_REASON, limit=len(tests))
    try:
        evidence = owner.run_neighbour_tests(
            selection, card, run=run, workspace=workspace, route_metadata=route_metadata,
            base_workspace=lambda _ws, _card: contextlib.nullcontext(workspace),
            record_impact=True,
        )
    except Exception as exc:  # noqa: BLE001 -- a red recorded run leaves the map as it is
        return {"shard": owner._impact_failure("run", exc), "merge": None}
    if not evidence.get(owner.IMPACT_RECORDED_KEY):
        reason = evidence.get("impact_recording_discarded") or "recorded_run_env_skipped"
        return {"shard": owner._impact_result(None, f"not_recorded:{reason}"), "merge": None}
    shard = owner.record_impact_shard(
        owner._tree_root(workspace), repo, request_id=shard_id, rows=evidence.get("validation")
    )
    if shard.get("reason") is not None:
        return {"shard": shard, "merge": None}
    return {"shard": shard, "merge": owner.merge_accepted_impact_shard(repo, shard_id)}


def _neighbour_execute(
    repo: Any,
    card: Mapping[str, Any],
    run: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    route_metadata: Mapping[str, Any],
    *,
    serial: bool = False,
) -> Callable[[tuple[str, ...]], Mapping[str, Any]]:
    owner = accept_neighbour_tests
    # NF-2026-03013: narrowed runs call this executor from several threads at once; each
    # thread reads the serial report of its own last run.
    state: MutableMapping[str, Any] = _ThreadState()

    def execute(tests: tuple[str, ...]) -> Mapping[str, Any]:
        # Every call starts unproven: a run that fails before its command is built
        # never inherits an earlier call's ``serial``.
        state.update(serial=False, reason="not_run")
        anchor = SimpleNamespace(repo=Path(repo), allowed_writes=())
        with _serialised_checkout(owner.base_commit_workspace(anchor, card)) as base:
            selection = owner.NeighbourSelection(
                tests=tuple(tests), reason=SWEEP_REASON, limit=len(tests)
            )
            # NF-2026-02914: capture the runner's own rows (the refusal carries none) and
            # pass the node list through an argfile so the argv and its echo stay short.
            captured: list[dict[str, Any]] = []
            argfile_state: dict[str, Any] = {}
            runner = _argfile_run(_capturing_run(run, captured), tuple(tests), base, argfile_state)
            if serial:
                runner = _serial_run(runner, tuple(tests), base, state)
            try:
                evidence = dict(owner.run_neighbour_tests(
                    selection, card, run=runner, workspace=base, route_metadata=route_metadata,
                    base_workspace=lambda _ws, _card: contextlib.nullcontext(base),
                ))
            except Exception as exc:
                _attach_rows(exc, captured)
                # The argfile outcome of a red run too, so a broken ``@file`` is measured.
                with contextlib.suppress(AttributeError):
                    setattr(exc, ARGFILE_STATE_KEY, dict(argfile_state))
                # Read while the checkout exists: pytest's own record of the red nodes.
                _attach_lastfailed(exc, base, tests)
                raise
            # run_finalization_neighbours' rule: a red run raises, a returned one is
            # green. Unstamped, every green sweep read as an unparsed red.
            evidence.setdefault("passed", True)
            evidence.setdefault("sweep_head", getattr(base, "base_oid", None))
            evidence.setdefault(ARGFILE_STATE_KEY, dict(argfile_state))
            # NF-2026-02708: a base_red canonical's untracked paths may explain is measured
            # here, while the base checkout still exists: the pre-filter only names
            # candidate paths, so seed canonical's bytes for them (on disk, never
            # indexed -- canonical's own git state) and re-run only the base_red nodes
            # once. Only a rerun that returns without a base_red proves the tree's git
            # state, not canonical's code, made the run red; _execute_detailed reads
            # the stamp. A raise or a base_red leaves it unstamped (fail closed).
            explained = canonical_untracked_explanation(
                repo, getattr(base, "path", None), evidence
            )
            if explained:
                red_nodes = tuple(_test_ids(evidence["base_red"].get("nodes")))
                proven = False
                try:
                    repo_root, base_root = Path(repo).resolve(), Path(base.path).resolve()
                    for path in explained:
                        source = Path(repo) / path
                        seeded = Path(base.path) / path
                        # A symlinked source or a path leaving either tree proves
                        # nothing and is never read or written: fail closed.
                        if (
                            source.is_symlink()
                            or not source.resolve().is_relative_to(repo_root)
                            or not seeded.resolve().is_relative_to(base_root)
                        ):
                            raise ValueError(f"seed_path_unsafe:{path}")
                        seeded.parent.mkdir(parents=True, exist_ok=True)
                        seeded.write_bytes(source.read_bytes())
                    rerun = owner.run_neighbour_tests(
                        owner.NeighbourSelection(
                            tests=red_nodes, reason=SWEEP_REASON, limit=len(red_nodes)
                        ),
                        card, run=runner, workspace=base, route_metadata=route_metadata,
                        base_workspace=lambda _ws, _card: contextlib.nullcontext(base),
                    )
                    # An env-skipped rerun ran nothing it could judge: unproven.
                    proven = (
                        isinstance(rerun, Mapping) and bool(red_nodes)
                        and not rerun.get("base_red") and rerun.get("passed") is not False
                        and not rerun.get(owner.ENV_SKIPPED_KEY)
                    )
                except Exception:  # noqa: BLE001 -- an unproven rerun leaves the red standing
                    proven = False
                evidence[BASE_RED_CANONICAL_UNTRACKED_RERUN_KEY] = {
                    "passed": proven, "nodes": list(red_nodes),
                }
                if proven:
                    evidence[BASE_RED_CANONICAL_UNTRACKED_KEY] = explained
            return evidence

    if serial:
        setattr(execute, SERIAL_STATE_ATTR, state)
    return execute


@contextlib.contextmanager
def _serialised_checkout(manager: contextlib.AbstractContextManager[Any]) -> Iterator[Any]:
    """NF-2026-03013: ``manager``'s checkout, created and removed under :data:`_CHECKOUT_LOCK`.

    Only the git worktree steps (enter, exit) are serialised; the block in between -- the
    neighbour run -- overlaps other threads' runs. The removal always runs (and an error
    of the block still propagates after it).
    """
    with _CHECKOUT_LOCK:
        base = manager.__enter__()
    try:
        yield base
    finally:
        with _CHECKOUT_LOCK:
            manager.__exit__(None, None, None)


def _attach_lastfailed(exc: BaseException, base: Any, tests: Sequence[str]) -> None:
    """Name ``exc``'s red nodes from ``lastfailed``; a failing enrichment never replaces ``exc``.

    The enrichment has its own guard: when it raises, the original refusal is kept
    and only gains :data:`ENRICHMENT_ERROR_ATTR` naming the enrichment's error.
    """
    try:
        names = _lastfailed(accept_neighbour_tests._tree_root(base), tests)
    except Exception as error:  # noqa: BLE001 -- the refusal, not the enrichment, is the result
        with contextlib.suppress(AttributeError):
            setattr(exc, ENRICHMENT_ERROR_ATTR, f"{type(error).__name__}: {error}"[:MAX_REPORTED])
        return
    if names:
        with contextlib.suppress(AttributeError):
            setattr(exc, LASTFAILED_ATTR, names)


def _attach_rows(exc: BaseException, captured: Sequence[Mapping[str, Any]]) -> None:
    """NF-2026-02914: give a red run's exception the runner rows the sweep captured.

    The owner's refusal carries none, so without them a sweep attempt could only read the
    refusal's ``first_failure`` -- the runner reason, which starts with the whole argv. An
    exception that refuses attributes keeps its own text; the rows are only added.
    """
    if captured:
        with contextlib.suppress(AttributeError):
            setattr(exc, ROWS_ATTR, [dict(row) for row in captured])


def _capturing_run(
    run: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    captured: list[dict[str, Any]],
) -> Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]]:
    """``run`` keeping the last :data:`MAX_CAPTURED_ROWS` rows it returned or raised with."""

    def keep(rows: Any) -> None:
        if isinstance(rows, (list, tuple)):
            captured.extend(dict(row) for row in rows if isinstance(row, Mapping))
            del captured[:-MAX_CAPTURED_ROWS]

    def capture(workspace: Any, authority: Mapping[str, Any], meta: Mapping[str, Any]) -> list[dict[str, Any]]:
        try:
            rows = run(workspace, authority, meta)
        except BaseException as exc:
            keep(getattr(exc, "results", None))
            raise
        keep(rows)
        return rows

    return capture


def _argfile_unsupported() -> str:
    """``""`` when the installed pytest reads ``@file`` arguments, else the measured reason.

    pytest reads one argument per line from ``@<path>`` since 8.2; an older one would take
    the token for a test path. Probed, never assumed.
    """
    try:
        from importlib import metadata

        version = metadata.version("pytest")
    except Exception as exc:  # noqa: BLE001 -- unknown capability: the argv stays inline
        return f"argfile_unsupported:pytest_version_unknown:{type(exc).__name__}"
    parsed = re.match(r"(\d+)\.(\d+)", version)
    if parsed is None or (int(parsed.group(1)), int(parsed.group(2))) < ARGFILE_MIN_PYTEST:
        return f"argfile_unsupported:pytest_{version}"[:MAX_REPORTED]
    return ""


def _argfile_run(
    run: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    tests: tuple[str, ...],
    base: Any,
    state: MutableMapping[str, Any],
) -> Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]]:
    """NF-2026-02914: ``run`` with the selection's node list passed through ``@<argfile>``.

    The owner's command for ``tests`` (:func:`accept_neighbour_tests.neighbour_command`,
    parallel or serial, with or without the recorder) ends with the space-joined tests and
    `` -q``; exactly that tail becomes ``@<argfile> -q``, the file holding one test per
    line. The argfile lives under :data:`ARGFILE_DIRECTORY` of ``base``'s tree (ignored
    pytest cache, removed with the checkout), written just before the run and removed
    after it. Any other command -- a node rerun, a base-red run, a foreign command -- runs
    unchanged. ``state`` says ``used`` only for a run that really passed an argfile, else
    keeps the ``reason`` the argv stayed inline.
    """
    owner = accept_neighbour_tests
    state.update(used=False, reason="no_owner_built_command")
    unsupported = _argfile_unsupported()
    if unsupported:
        state.update(reason=unsupported)
        return run
    replacements: dict[str, str] = {}
    try:
        tree = owner._tree_root(base)
        if tree is None or not tests:
            raise ValueError("tree_or_tests_unknown")
        relative = (ARGFILE_DIRECTORY / f"{uuid.uuid4().hex}.args").as_posix()
        for serial in (False, True):
            for record_impact in (False, True):
                command = owner.neighbour_command(
                    tests, serial=serial, tree=tree, record_impact=record_impact
                )
                replaced = owner.argfile_command(command, tests, relative)
                if replaced is not None:
                    replacements[command] = replaced
        if not replacements:
            raise ValueError("no_argfile_form")
    except Exception as exc:  # noqa: BLE001 -- unbuildable: run unchanged, never claim used
        state.update(reason=f"argfile_unbuildable:{type(exc).__name__}")
        return run
    path = Path(tree) / relative
    # NF-2026-03013: the owner builds its command after waiting for a host slot, and
    # neighbour_width samples idle cores then, so the ``-n`` it states may differ from
    # the one precomputed here; a miss silently ran the inline argv. The owner's own
    # command of another width is recognised by its width-free shape at call time.
    shapes = {_width_free(command) for command in replacements}

    def form(command: Any) -> str | None:
        if not isinstance(command, str):
            return None
        if command in replacements:
            return replacements[command]
        if _width_free(command) in shapes:
            return owner.argfile_command(command, tests, relative)
        return None

    def argfile_run(workspace: Any, authority: Mapping[str, Any], meta: Mapping[str, Any]) -> list[dict[str, Any]]:
        commands = authority.get("validation")
        if not isinstance(commands, (list, tuple)) or not any(
            form(command) is not None for command in commands
        ):
            return run(workspace, authority, meta)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(tests) + "\n", encoding="utf-8")
        except OSError as exc:
            state.update(used=False, reason=f"argfile_write_failed:{type(exc).__name__}")
            return run(workspace, authority, meta)
        built = [form(command) or command for command in commands]
        state.update(used=True, reason="")
        try:
            return run(workspace, {**authority, "validation": built}, meta)
        finally:
            with contextlib.suppress(OSError):
                path.unlink()

    return argfile_run


def _serial_run(
    run: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    tests: tuple[str, ...],
    base: Any,
    state: MutableMapping[str, Any],
) -> Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]]:
    """``run`` with the selection's own command replaced by the owner's serial command.

    No command string is rewritten: both the parallel command and its serial
    replacement come from :func:`accept_neighbour_tests.neighbour_command` (the
    builder the owner's own serial reruns use with ``serial=True``) for ``tests`` on
    ``base``'s tree, with and without the impact recorder. Any other command runs
    unchanged. ``state`` says ``serial`` only when a run's command really changed;
    otherwise it keeps a ``reason`` and never claims a serial run.
    """
    owner = accept_neighbour_tests
    state.update(serial=False, reason="no_owner_built_command")
    replacements: dict[str, str] = {}
    try:
        tree = owner._tree_root(base)
        for record_impact in (False, True):
            parallel = owner.neighbour_command(tests, tree=tree, record_impact=record_impact)
            replacements[parallel] = owner.neighbour_command(
                tests, serial=True, tree=tree, record_impact=record_impact
            )
    except Exception as exc:  # noqa: BLE001 -- unbuildable: run unchanged, never claim serial
        replacements.clear()
        state.update(reason=f"serial_command_unbuildable:{type(exc).__name__}")

    # NF-2026-03013: matched by width-free shape too (the owner's ``-n`` is sampled at
    # its own call), else a width drift ran the "serial" rerun with xdist.
    by_shape = {_width_free(parallel): replaced for parallel, replaced in replacements.items()}
    serial_forms = set(replacements.values())

    def replacement(command: Any) -> str | None:
        if not isinstance(command, str) or command in serial_forms:
            return None
        return replacements.get(command) or by_shape.get(_width_free(command))

    def serial(workspace: Any, authority: Mapping[str, Any], meta: Mapping[str, Any]) -> list[dict[str, Any]]:
        commands = authority.get("validation")
        if isinstance(commands, (list, tuple)):
            built = [replacement(command) or command for command in commands]
            if built != list(commands):
                state.update(serial=True, reason="")
            elif state.get("serial") is not True and any(
                replacement(command) is not None for command in commands
            ):
                state.update(reason="serial_command_identical")
            authority = {**authority, "validation": built}
        return run(workspace, authority, meta)

    return serial


_PYTEST_WIDTH = re.compile(r"^(python -m pytest -n )\d+ ")


def _width_free(command: str) -> str:
    """``command`` with the owner's leading ``-n <width>`` blanked (its only sampled token)."""
    return _PYTEST_WIDTH.sub(r"\g<1>* ", command, count=1)


class _ThreadState(MutableMapping[str, Any]):
    """NF-2026-03013: a ``{"serial", "reason"}`` report kept per thread.

    The serial variant's report (:data:`SERIAL_STATE_ATTR`) is read right after the run
    by the thread that ran it; parallel narrowed runs never read one another's report.
    """

    def __init__(self) -> None:
        self._local = threading.local()

    def _state(self) -> dict[str, Any]:
        state = getattr(self._local, "state", None)
        if state is None:
            state = self._local.state = {"serial": False, "reason": "not_run"}
        return state

    def __getitem__(self, key: str) -> Any:
        return self._state()[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self._state()[key] = value

    def __delitem__(self, key: str) -> None:
        del self._state()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(dict(self._state()))

    def __len__(self) -> int:
        return len(self._state())


def _lastfailed(tree: Any, tests: Sequence[str]) -> list[str]:
    """The selected node ids pytest's ``lastfailed`` cache in ``tree`` names; ``[]`` if none.

    Names only: a missing, oversized or unparsed cache names nothing and never makes a
    result green. Keys outside the selection (a stale node of an unselected file) are dropped.
    """
    if tree is None:
        return []
    path = Path(tree) / ".pytest_cache" / "v" / "cache" / "lastfailed"
    try:
        if path.stat().st_size > MAX_LASTFAILED_BYTES:
            return []
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    selected = set(tests)
    whole = {test for test in tests if "::" not in test}
    names = [
        key for key in data
        if isinstance(key, str) and "::" in key
        and (key in selected or key.split("::", 1)[0] in whole)
    ]
    return sorted(names)[:MAX_REPORTED]


def _repo_key(repo: Any) -> str:
    path = Path(repo)
    try:
        return str(path.resolve())
    except OSError:
        return str(path.absolute())


@contextlib.contextmanager
def _single_flight(repo: Any) -> Iterator[bool]:
    """``True`` while this caller owns the sweep of ``repo``; ``False`` when one already runs.

    In-process ownership is keyed by the resolved repository path, so a sweep of one
    repository never reports another as running; the lock file fences other processes.
    """
    key = _repo_key(repo)
    with _ACTIVE_GUARD:
        busy = key in _ACTIVE_REPOS
        if not busy:
            _ACTIVE_REPOS.add(key)
    if busy:
        yield False
        return
    try:
        lock = _lock_path(repo)
        token = uuid.uuid4().hex
        # Reaching here proves this caller holds the repository's only in-process
        # slot, so a lock naming this pid is a leftover of an earlier failed release.
        owned = _take_lock_file(lock, token, held_in_process=True)
        try:
            yield owned
        finally:
            if owned:
                _release_lock_file(lock, token)
    finally:
        with _ACTIVE_GUARD:
            _ACTIVE_REPOS.discard(key)


def _take_lock_file(lock: Path, token: str, *, held_in_process: bool = False) -> bool:
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    payload = json.dumps({"pid": os.getpid(), "token": token, "acquired_at": time.time()})
    for attempt in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if attempt == 0 and _lock_expired(lock, held_in_process=held_in_process):
                with contextlib.suppress(FileNotFoundError):
                    lock.unlink()
                continue
            return False
        except OSError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        return True
    return False


# A sweep lock payload is a few dozen bytes; a larger file is not one we wrote.
LOCK_MAX_BYTES = 4096


def _lock_owner_pid(lock: Path) -> int | None:
    """The positive int ``pid`` a sweep lock names; ``None`` when unreadable or absent."""
    try:
        with lock.open("rb") as handle:
            raw = handle.read(LOCK_MAX_BYTES + 1)
    except OSError:
        return None
    if len(raw) > LOCK_MAX_BYTES:
        return None
    try:
        record = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        return None
    pid = record.get("pid") if isinstance(record, dict) else None
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        return pid
    return None


def _lock_expired(lock: Path, *, held_in_process: bool = False) -> bool:
    """A held sweep lock is stale when its owner is provably gone or its lease ran out.

    Mirrors ``storage_observability._lock_is_stale``: a lock naming this pid while the
    caller holds the in-process slot is a failed release's leftover, and a foreign pid
    the platform proves dead cannot still be sweeping. A live or unknown owner (and an
    unreadable payload) waits for the unchanged ``LOCK_LEASE_SECONDS`` mtime rule.
    """
    pid = _lock_owner_pid(lock)
    if pid is not None:
        if pid == os.getpid():
            if held_in_process:
                return True
        elif not platform_io.process_is_alive(pid):
            return True
    try:
        return time.time() - lock.stat().st_mtime > LOCK_LEASE_SECONDS
    except OSError:
        return False


def _release_lock_file(lock: Path, token: str) -> None:
    try:
        held = json.loads(lock.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(held, dict) and held.get("token") == token:
        with contextlib.suppress(FileNotFoundError):
            lock.unlink()


def run_sweep(
    repo: Any,
    *,
    execute: Callable[[tuple[str, ...]], Mapping[str, Any]],
    clock: Callable[[], float] = time.monotonic,
    contains: Callable[[Any, str, str], bool] | None = None,
    schedule_retry: Callable[[float, Callable[[], Any]], Any] | None = None,
) -> dict[str, Any]:
    """The drift sweep (:func:`_sweep_queue`), then the queued impact recording; never raises.

    NF-2026-02740: the recording's outcome is added under :data:`IMPACT_RESULT_KEY` only
    when impact entries were queued, and it never changes the drift sweep's status or hold.
    NF-2026-02995: an inconclusive sweep's planned retry is started through
    ``schedule_retry(delay_seconds, job)`` (:func:`schedule_sweep` passes
    :func:`start_retry_timer`); without one the plan stays recorded and ``reason`` says
    ``no_retry_scheduler`` -- the entries stay queued for the next sweep either way.
    """
    if _switched_off(repo):
        # Queued entries stay on disk; they are swept after the switch is removed.
        return {"ran": False, "reason": neighbour_select.NEIGHBOUR_TESTS_OFF_REASON}
    result = _sweep_queue(repo, execute=execute, clock=clock, contains=contains)
    impact = record_queued_impact(repo, getattr(execute, IMPACT_RECORDER_ATTR, None))
    if impact is not None:
        result[IMPACT_RESULT_KEY] = impact
    retry = result.get(RETRY_RESULT_KEY)
    if isinstance(retry, dict) and retry.get("reason") is None:
        if schedule_retry is None:
            retry["reason"] = "no_retry_scheduler"
        else:
            def again() -> dict[str, Any]:
                return run_sweep(
                    repo, execute=execute, clock=clock, contains=contains,
                    schedule_retry=schedule_retry,
                )

            try:
                schedule_retry(float(retry["delay_seconds"]), again)
                retry["scheduled"] = True
            except Exception as exc:  # noqa: BLE001 -- the plan stays; the entries stay queued
                retry["reason"] = f"retry_start_failed:{type(exc).__name__}"
    return result


def record_queued_impact(
    repo: Any, recorder: Callable[[tuple[str, ...], str], Mapping[str, Any]] | None
) -> dict[str, Any] | None:
    """NF-2026-02740: record the promoted impact entries' union in ONE run; ``None`` if none queued.

    Single-flight with the drift sweep. Promoted entries are recorded together (at most
    :data:`MAX_ENTRY_TESTS` tests; the rest wait for the next pass) as one shard named
    :data:`IMPACT_SHARD_PREFIX` + a sweep id, then drained whatever the outcome: the
    recording is advisory and the map's own digests decide what stays stale. A refused or
    abandoned accept's entry is never recorded and is dropped once stale; unreadable
    entries are dropped by name. Without a ``recorder`` every promoted entry stays queued.
    The outcome is also written to ``impact_last.json`` beside the queue.
    """
    folder = _impact_queue_dir(repo)
    if _snapshot(repo, folder) == ([], []):
        return None
    with _single_flight(repo) as owned:
        if not owned:
            return {"recorded": False, "reason": "already_running"}
        entries, unreadable = _snapshot(repo, folder)
        for name in unreadable:
            with contextlib.suppress(OSError):
                (folder / name).unlink()
        now = time.time()
        ready = [row for row in entries if row[2].get("promoted") is True]
        expired = [
            row for row in entries
            if row[2].get("promoted") is not True and _stale(row[2], now)
        ]
        result: dict[str, Any] = {
            "recorded": False,
            "dropped_unpromoted": sorted(_drain(expired))[:MAX_REPORTED],
            "dropped_unreadable": unreadable[:MAX_REPORTED],
        }
        if not ready:
            result["reason"] = "nothing_promoted"
            return _impact_outcome(repo, result)
        if recorder is None:
            result.update(reason="recorder_unavailable", kept_count=len(ready))
            return _impact_outcome(repo, result)
        batch: list[tuple[Path, bytes, dict[str, Any]]] = []
        tests: dict[str, None] = {}
        for row in ready:
            union = dict.fromkeys([*tests, *row[2]["tests"]])
            if batch and len(union) > MAX_ENTRY_TESTS:
                break
            batch.append(row)
            tests = union
        shard_id = f"{IMPACT_SHARD_PREFIX}{int(now * 1000):015d}-{uuid.uuid4().hex[:8]}"
        started = time.monotonic()
        try:
            outcome = dict(recorder(tuple(sorted(tests)), shard_id))
        except Exception as exc:  # noqa: BLE001 -- advisory: the outcome names the failure
            failed = f"record_failed:{type(exc).__name__}:{str(exc)[:200]}"
            outcome = {"shard": {"path": None, "reason": failed, "tests": 0}, "merge": None}
        drained = _drain(batch)
        shard, merge = outcome.get("shard"), outcome.get("merge")
        steps = [step for step in (shard, merge) if isinstance(step, Mapping)]
        reason = next((step.get("reason") for step in steps if step.get("reason")), None)
        recorded = isinstance(merge, Mapping) and merge.get("reason") is None
        result.update(
            recorded=recorded,
            reason=None if recorded else (reason or "outcome_unparsed"),
            shard_id=shard_id, test_count=len(tests), entry_count=len(batch),
            drained=sorted(drained)[:MAX_REPORTED], kept_count=len(ready) - len(batch),
            shard=shard, merge=merge,
            duration_seconds=round(max(0.0, time.monotonic() - started), 3),
        )
        return _impact_outcome(repo, result)


def _impact_outcome(repo: Any, result: dict[str, Any]) -> dict[str, Any]:
    """Keep the last recording's outcome on disk: the background sweep's reply is not read."""
    try:
        _write_json_replace(
            runtime_dir(repo) / "impact_last.json", {**result, "finished_at": time.time()}
        )
    except (OSError, TypeError, ValueError) as exc:
        result["outcome_write_failed"] = type(exc).__name__
    return result


def _sweep_queue(
    repo: Any,
    *,
    execute: Callable[[tuple[str, ...]], Mapping[str, Any]],
    clock: Callable[[], float] = time.monotonic,
    contains: Callable[[Any, str, str], bool] | None = None,
) -> dict[str, Any]:
    """Drain the queue into ONE run of the deduped union; never raises.

    Single-flight per repository: while a sweep runs, a second call returns
    ``already_running`` and leaves every entry queued. Only an entry whose promoted
    commit the swept HEAD contains (``contains``, default :func:`commit_contains`)
    is drained; every other entry stays queued for a later pass. Green drains and
    clears the hold only when it drained what the hold requires. Red writes
    NeedFix-shaped evidence, sets the hold, re-queues the failing tests and only
    then drains; when the hold or the re-queue cannot be written nothing is drained
    and the sweep reports unrunnable. An unrunnable sweep holds and keeps every entry.
    NF-2026-02643: a red is first rerun once, alone and serially (NF-2026-03013: only a
    completely named one; any other red is narrowed per file, in parallel)
    (:func:`_execute_with_rerun`); only a red that survives it holds.

    NF-2026-02995: a hold whose swept HEAD canonical has moved past is re-swept first
    (:func:`_resweep_stale_hold`). A sweep that ends for an infrastructure reason is
    :data:`STATUS_INCONCLUSIVE`: it drains nothing, writes no hold, releases a hold an
    infrastructure failure wrote, and plans a retry (:func:`_plan_retry`, under
    :data:`RETRY_RESULT_KEY`); every conclusive sweep resets that retry budget.
    """
    with _single_flight(repo) as owned:
        if not owned:
            return {"ran": False, "reason": "already_running"}
        check = contains or commit_contains
        # Read before the run: the runner checks out this HEAD or a later one.
        head_before = _head_oid(repo)
        stale = _resweep_stale_hold(repo, head_before, check)
        noted: dict[str, Any] = {} if stale is None else {STALE_HOLD_KEY: stale}
        entries, unreadable = _snapshot(repo)
        if not entries and not unreadable:
            return {"ran": False, "reason": "queue_empty", **noted}
        now = time.time()
        eligible = [row for row in entries if _eligible(row[2], now)]
        if not eligible and not unreadable:
            return {
                "ran": False, "reason": "nothing_promoted", "kept_count": len(entries), **noted,
            }
        tests = sorted({test for _path, _raw, entry in eligible for test in entry["tests"]})
        started = clock()
        # NF-2026-02754: background work queues for host heavy slots behind every live
        # card; bind_priority carries the class to the runner's pool workers.
        from . import host_heavy_slots

        with host_heavy_slots.sweep_priority():
            status, failed, cause, evidence, attempts = _execute_with_rerun(
                execute, tuple(tests), clock
            )
        # After the rerun: a green rerun never excuses an entry the sweep could not read,
        # nor does an environment outcome (NF-2026-02914: it would drain and never hold).
        if unreadable and status in (STATUS_GREEN, STATUS_ENVIRONMENT):
            status, cause = STATUS_RED, "unreadable_queue_entry"
        duration = round(max(0.0, clock() - started), 3)
        sweep_head = _oid((evidence or {}).get("sweep_head")) or head_before
        covered = [row for row in eligible if _covered(repo, row[2], sweep_head, now, check)]
        # NF-2026-02914: an unnamed environment outcome proves nothing about nodes an
        # earlier red named: such a hold stays, and so do the entries it requires.
        named_hold_kept = False
        if status == STATUS_ENVIRONMENT and cause.startswith(CAUSE_UNNAMED_AFTER_NARROWING):
            covered, named_hold_kept = _without_named_hold_entries(repo, covered)
        # NF-2026-02854: only a sweep that may hold blames, so only it looks up accept commits.
        caused_by = _caused_by(
            (entry for _path, _raw, entry in eligible),
            repo=None if status in (STATUS_GREEN, STATUS_INCONCLUSIVE) else repo,
            sweep_head=sweep_head,
        )
        swept_ids = [str(entry.get("request_id") or "") for _path, _raw, entry in eligible]
        sweep_id = f"{int(now * 1000):015d}-{uuid.uuid4().hex[:8]}"
        evidence_file = _evidence_dir(repo) / f"{sweep_id}.json"
        evidence_path = evidence_file.relative_to(Path(repo)).as_posix()
        result: dict[str, Any] = dict(noted)
        hold_error = ""
        # NF-2026-02708: an explained environment base_red drains too (never holds).
        drain = status in (STATUS_GREEN, STATUS_ENVIRONMENT)
        # NF-2026-02668: a red that named no node names the swept nodes it did not
        # account for (or the unreadable entries it could not sweep) instead.
        unaccounted: list[str] = []
        if status != STATUS_GREEN and not failed:
            unaccounted = list(unreadable if cause == "unreadable_queue_entry" else tests)
        if status == STATUS_RED:
            # Hold, then re-queue, then drain: the failing tests never leave the queue
            # while auto-accept is open, and a hold the re-queue could not back still
            # requires the kept entries to drain before it clears.
            recheck_id = f"{RECHECK_REQUEST_ID}:{sweep_id}"
            hold_error = _write_hold(
                repo, status, sweep_id, evidence_path, failed, caused_by,
                clear_requires=[recheck_id, *swept_ids], cause=cause, unaccounted=unaccounted,
                sweep_head=sweep_head,
            )
            if hold_error:
                status, cause = STATUS_UNRUNNABLE, f"hold_write_failed:{hold_error}"
            else:
                # NF-2026-02914: a narrowed red keeps its still-unnamed groups queued too.
                recheck = list(dict.fromkeys([*failed, *_narrow_unnamed(evidence)])) or tests
                try:
                    enqueue(
                        repo, request_id=recheck_id, task_id="", canonical_head=sweep_head,
                        promoted_commit=sweep_head, changed_paths=(), tests=recheck,
                        caused_by=caused_by,
                    )
                    drain = True
                except (OSError, TypeError, ValueError) as exc:
                    status, cause = STATUS_UNRUNNABLE, f"recheck_enqueue_failed:{type(exc).__name__}"
        elif status == STATUS_UNRUNNABLE:
            hold_error = _write_hold(
                repo, status, sweep_id, evidence_path, failed, caused_by,
                clear_requires=swept_ids, cause=cause, unaccounted=unaccounted,
                sweep_head=sweep_head,
            )
        drained = _drain(covered) if drain else set()
        _record_accept_commits(eligible, caused_by)
        record = {
            "schema_id": SWEEP_EVIDENCE_SCHEMA_ID,
            "sweep_id": sweep_id,
            "status": status,
            "cause": cause,
            "sweep_head": sweep_head,
            "entry_count": len(eligible),
            "drained_count": len(drained),
            "kept_count": len(entries) - len(drained),
            "unreadable_entries": unreadable[:MAX_REPORTED],
            "test_count": len(tests),
            "tests": tests[:MAX_REPORTED],
            "duration_seconds": duration,
            # Every run of this sweep: the first and, after a red, its rerun and -- when
            # that named failures -- one isolated run of just those nodes.
            "attempts": attempts,
            "finished_at": time.time(),
        }
        if stale is not None:
            record[STALE_HOLD_KEY] = stale
        if cause == CAUSE_ORDER_DEPENDENT_ISOLATED_GREEN and isinstance(evidence, Mapping):
            # NF-2026-02805: the nodes that failed in the union and passed alone.
            polluted = evidence.get(ORDER_DEPENDENT_NODES_KEY)
            record[ORDER_DEPENDENT_NODES_KEY] = (
                list(polluted[:MAX_REPORTED]) if isinstance(polluted, list) else []
            )
        cleared = evidence.get(CLEARED_ON_ISOLATED_RERUN_KEY) if isinstance(evidence, Mapping) else None
        if status == STATUS_RED and isinstance(cleared, list):
            # NF-2026-02995: the nodes the isolated run on current HEAD found green.
            record[CLEARED_ON_ISOLATED_RERUN_KEY] = cleared[:MAX_REPORTED]
            result["cleared_count"] = len(cleared)
        narrowed = evidence.get(NARROWED_KEY) if isinstance(evidence, Mapping) else None
        if isinstance(narrowed, list):
            # NF-2026-02914: every narrowed run, its status, cause and measured last line.
            record[NARROWED_KEY] = narrowed[:MAX_NARROW_RUNS]
        isolated_green = (
            evidence.get(ISOLATED_GREEN_FILES_KEY) if isinstance(evidence, Mapping) else None
        )
        if isinstance(isolated_green, list):
            # NF-2026-03013: files green in their own narrowed run: never re-queued.
            record[ISOLATED_GREEN_FILES_KEY] = isolated_green[:MAX_REPORTED]
            result["isolated_green_file_count"] = len(isolated_green)
        result.update({
            "ran": True, "status": status, "cause": cause, "sweep_id": sweep_id,
            "test_count": len(tests), "entry_count": len(eligible),
            "drained_count": len(drained), "kept_count": len(entries) - len(drained),
            "failed_count": len(failed), "attempt_count": len(attempts),
            "duration_seconds": duration,
        })
        if status == STATUS_INCONCLUSIVE:
            retry = _plan_retry(repo, cause, sweep_id)
            record[RETRY_RESULT_KEY] = retry
            result[RETRY_RESULT_KEY] = retry
        else:
            _clear_retry(repo)
        if status not in (STATUS_GREEN, STATUS_INCONCLUSIVE):
            reason = hold_reason(status, cause, failed, unaccounted, evidence_path)
            if failed:
                title = f"Post-accept neighbour sweep {status}: {len(failed)} failing test(s)"
            else:
                title = (
                    f"Post-accept neighbour sweep {status} ({cause}): "
                    f"{len(unaccounted)} swept test(s) unaccounted for"
                )
            record["needfix"] = {
                "title": title,
                "category": "environment" if status == STATUS_ENVIRONMENT else "regression",
                "failing_tests": failed[:MAX_REPORTED],
                "failed_count": len(failed),
                "unaccounted_tests": unaccounted[:MAX_REPORTED],
                "unaccounted_count": len(unaccounted),
                "evidence_path": evidence_path,
                "hold_reason": reason,
                "caused_by": caused_by,
                "cause": cause,
            }
            # The callback report names what the hold names.
            result.update({
                "hold_reason": reason,
                "failing_tests": failed[:HOLD_REASON_NODES],
                "unaccounted_tests": unaccounted[:HOLD_REASON_NODES],
                "unaccounted_count": len(unaccounted),
            })
        try:
            _write_json_replace(evidence_file, record)
            result["evidence_path"] = evidence_path
            _prune_evidence(repo)
        except OSError as exc:
            result["evidence_write_failed"] = type(exc).__name__
        if status == STATUS_INCONCLUSIVE:
            # Never written, never kept: only a red hold of an earlier sweep survives it.
            result["hold"] = _release_infrastructure_hold(repo)
            return result
        if status in (STATUS_GREEN, STATUS_ENVIRONMENT):
            # NF-2026-02708: an explained environment writes no hold; like a green it
            # releases one whose required entries it drained, or that hold would wait
            # forever on a re-check entry no later sweep can drain again.
            if named_hold_kept:
                result["hold"] = True
                result["named_hold_kept"] = True
                return result
            result["hold"] = _release_hold(repo, drained)
            return result
        result["hold"] = not hold_error
        if hold_error:
            result["hold_write_failed"] = hold_error
        return result


def _oid(value: Any) -> str | None:
    """A full hex object id, else ``None`` (never an argv flag or a ref name)."""
    return value if isinstance(value, str) and _OID_PATTERN.fullmatch(value) else None


def commit_contains(repo: Any, ancestor: str, head: str) -> bool:
    """``True`` when ``head`` is ``ancestor`` or descends from it; unprovable is ``False``."""
    if _oid(ancestor) is None or _oid(head) is None:
        return False
    if ancestor == head:
        return True
    try:
        done = _workspace._run(
            ["git", "merge-base", "--is-ancestor", ancestor, head],
            cwd=Path(repo), timeout=60, phase="post_accept_neighbour_sweep",
        )
    except Exception:  # noqa: BLE001 -- an unprovable ancestry keeps the entry queued
        return False
    return done.returncode == 0


def _stale(entry: Mapping[str, Any], now: float) -> bool:
    """Queued so long ago that any promotion of it has landed on canonical HEAD."""
    queued = entry.get("queued_at")
    if isinstance(queued, bool) or not isinstance(queued, (int, float)):
        return False
    return now - float(queued) > UNPROMOTED_GRACE_SECONDS


def _gate_commit(entry: Mapping[str, Any]) -> str | None:
    """The commit the swept HEAD must contain for this promoted entry; ``None`` when unknown.

    NF-2026-02854: ``promoted_commit`` is the accept's own commit once known. While the
    accept's commit is ``pending`` the gate is the HEAD the accept started from
    (``canonical_head_before``) -- a gate only, never recorded as ``promoted_commit``.
    """
    if entry.get("promoted") is not True:
        return None
    commit = _oid(entry.get("promoted_commit"))
    if commit is None and entry.get("accept_commit_state") == ACCEPT_COMMIT_PENDING:
        return _oid(entry.get("canonical_head_before"))
    return commit


def _eligible(entry: Mapping[str, Any], now: float) -> bool:
    """Promoted onto a known commit, or stale; a fresh unpromoted entry waits."""
    if _gate_commit(entry):
        return True
    return _stale(entry, now)


def _covered(
    repo: Any,
    entry: Mapping[str, Any],
    sweep_head: str | None,
    now: float,
    contains: Callable[[Any, str, str], bool],
) -> bool:
    """Whether the swept HEAD contains this entry's promoted change."""
    commit = _gate_commit(entry)
    if commit is None:
        return _stale(entry, now)
    if sweep_head is None:
        return False
    try:
        return contains(repo, commit, sweep_head) is True
    except Exception:  # noqa: BLE001 -- unprovable containment keeps the entry queued
        return False


def hold_reason(
    status: str,
    cause: str,
    failed: Sequence[str],
    unaccounted: Sequence[str],
    evidence_path: str,
) -> str:
    """The hold's one-line reason: status, cause, the first nodes and the evidence path.

    NF-2026-02668: accept_preview echoes this as its blocker reason, so a hold never
    reads as a bare ``post_accept_neighbour_sweep_hold``. ``failed`` names the red
    nodes; when nothing was named, ``unaccounted`` (the swept nodes the run did not
    account for) is listed instead. At most :data:`HOLD_REASON_NODES` nodes and
    :data:`MAX_HOLD_REASON_CHARS` characters (bounded output).
    """
    label, nodes = ("failing", list(failed)) if failed else ("unaccounted", list(unaccounted))
    shown = ",".join(nodes[:HOLD_REASON_NODES]) or "none"
    more = f" (+{len(nodes) - HOLD_REASON_NODES} more)" if len(nodes) > HOLD_REASON_NODES else ""
    text = (
        f"post_accept_neighbour_sweep_{status}: cause={cause or 'unknown'}; "
        f"evidence={evidence_path or 'unwritten'}; {label}={shown}{more}"
    )
    return text[:MAX_HOLD_REASON_CHARS]


def _write_hold(
    repo: Any,
    status: str,
    sweep_id: str,
    evidence_path: str,
    failed: Sequence[str],
    caused_by: Sequence[Mapping[str, Any]],
    *,
    clear_requires: Sequence[str],
    cause: str = "",
    unaccounted: Sequence[str] = (),
    sweep_head: str | None = None,
) -> str:
    """Set (or extend) the auto-accept hold; ``""`` on success, else the error type.

    ``clear_requires`` names the queue entries a green sweep must drain before the
    hold clears; a still-queued requirement of an earlier hold is carried over. A
    hold this module cannot parse is left in place (it stays held). The hold names
    its ``cause``, the failing nodes or -- when none was named -- the unaccounted
    swept nodes, and the evidence path, in its fields and in :func:`hold_reason`.
    NF-2026-02995: it also names the ``sweep_head`` it was measured on, so a hold that
    canonical's accepted commits moved past is re-swept (:func:`_resweep_stale_hold`).
    """
    required = [request_id for request_id in clear_requires if request_id]
    previous = hold_state(repo)
    if previous is not None:
        earlier = previous.get("clear_requires")
        if not isinstance(earlier, list):
            return ""
        required.extend(
            request_id for request_id in earlier
            if isinstance(request_id, str) and request_id
            and _entry_path(repo, request_id).exists()
        )
    try:
        _write_json_replace(hold_path(repo), {
            "schema_id": HOLD_SCHEMA_ID,
            "held": True,
            "reason": hold_reason(status, cause, failed, unaccounted, evidence_path),
            "status": status,
            "cause": cause,
            "sweep_id": sweep_id,
            "sweep_head": _oid(sweep_head),
            "evidence_path": evidence_path,
            "failing_tests": list(failed[:20]),
            "failed_count": len(failed),
            "unaccounted_tests": list(unaccounted[:20]),
            "unaccounted_count": len(unaccounted),
            "caused_by_request_ids": [str(row.get("request_id") or "") for row in caused_by][:20],
            "clear_requires": sorted(dict.fromkeys(required)),
            "set_at": time.time(),
        })
    except OSError as exc:
        return type(exc).__name__
    return ""


def _without_named_hold_entries(
    repo: Any, covered: list[tuple[Path, bytes, dict[str, Any]]]
) -> tuple[list[tuple[Path, bytes, dict[str, Any]]], bool]:
    """NF-2026-02914: ``covered`` minus the entries a hold naming failing tests requires.

    ``(covered, False)`` when no hold names a failing test (an unnamed hold may still
    release). Otherwise the hold is kept: its ``clear_requires`` entries stay queued, and
    every entry stays when that list cannot be read (fail closed).
    """
    hold = hold_state(repo)
    if hold is None or not hold.get("failing_tests"):
        return covered, False
    required = hold.get("clear_requires")
    if not isinstance(required, list):
        return [], True
    blocked = {request_id for request_id in required if isinstance(request_id, str)}
    return [row for row in covered if str(row[2].get("request_id") or "") not in blocked], True


def _release_hold(repo: Any, drained: set[str]) -> bool:
    """Clear the hold when this green sweep drained what it requires; ``True`` if still held."""
    hold = hold_state(repo)
    if hold is None:
        return False
    required = hold.get("clear_requires")
    if (
        not isinstance(required, list)
        or not required
        or not all(isinstance(request_id, str) and request_id for request_id in required)
    ):
        return True
    if drained.isdisjoint(required):
        return True
    if any(_entry_path(repo, request_id).exists() for request_id in required):
        return True
    try:
        hold_path(repo).unlink()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


# --- NF-2026-02995: infrastructure outcomes, the retry and the stale hold ------------


def _infrastructure_error(exc: BaseException) -> str:
    """The type name when ``exc`` is a git subprocess timeout or error, else ``""``.

    A git child that timed out (:class:`worker_workspace.GitCommandTimeout`, a raw
    :class:`subprocess.TimeoutExpired` or :class:`TimeoutError`) or a failed git process
    (any exception whose ``argv`` / ``cmd`` runs ``git``) says nothing about the tests.
    Every other exception keeps the NF-2026-02621 unrunnable outcome, which holds.
    """
    if isinstance(exc, _INFRASTRUCTURE_ERRORS):
        return type(exc).__name__
    for attribute in ("argv", "cmd"):
        argv = getattr(exc, attribute, None)
        if isinstance(argv, (list, tuple)) and argv and isinstance(argv[0], (str, os.PathLike)):
            if Path(argv[0]).name.lower() in _GIT_EXECUTABLES:
                return type(exc).__name__
    return ""


def _infrastructure_rows(rows: Any, tests: Sequence[str] = ()) -> str:
    """Why a red that named nothing never judged its tests, from its runner rows; else ``""``.

    ``runner_timed_out`` when every red row timed out; ``runner_crashed`` when every red
    row timed out or ended without an exit code (killed, crashed, no report) or by a signal
    (a negative code). A red row with an ordinary non-zero exit ran its tests: ``""``.
    NF-2026-03013: :data:`CAUSE_NO_TESTS_RAN` when ``tests`` is non-empty and the owner's
    zero-collection predicate (pytest exit 5, ``no tests ran`` / ``collected 0 items``,
    no node named) holds for the rows: such a run judged nothing.
    """
    red = _red_rows(rows)
    if not red:
        return ""
    if tests and _zero_collected(red, tests):
        return CAUSE_NO_TESTS_RAN
    if all(row.get("timed_out") is True for row in red):
        return "runner_timed_out"

    def crashed(row: Mapping[str, Any]) -> bool:
        code = row.get("returncode")
        if row.get("timed_out") is True or code is None:
            return True
        return isinstance(code, int) and not isinstance(code, bool) and code < 0

    return "runner_crashed" if all(crashed(row) for row in red) else ""


def _zero_collected(rows: Sequence[Mapping[str, Any]], tests: Sequence[str]) -> bool:
    """NF-2026-03013: whether ``rows`` ran zero of the non-empty ``tests``.

    The owner's own predicate (:func:`accept_neighbour_tests._zero_collection_row`,
    NF-2026-02637) decides; an error inside it is not a zero run (the red stands).
    """
    owner = accept_neighbour_tests
    try:
        selection = owner.NeighbourSelection(
            tests=tuple(tests), reason=SWEEP_REASON, limit=len(tests)
        )
        return owner._zero_collection_row(None, [dict(row) for row in rows], selection) is not None
    except Exception:  # noqa: BLE001 -- unknown is never a zero run; the red stays red
        return False


def _is_infrastructure_hold(hold: Mapping[str, Any]) -> bool:
    """A hold an infrastructure failure wrote: no failing node, an infrastructure cause.

    Before NF-2026-02995 a git timeout ended ``unrunnable`` under
    ``sweep_unrunnable:<type>`` and held; such a hold is recognised by that type.
    """
    if hold.get("failing_tests"):
        return False
    cause = hold.get("cause")
    if not isinstance(cause, str):
        return False
    if cause.startswith(f"{CAUSE_INFRASTRUCTURE}:"):
        return True
    legacy = {f"sweep_unrunnable:{error.__name__}" for error in _INFRASTRUCTURE_ERRORS}
    return hold.get("status") == STATUS_UNRUNNABLE and cause in legacy


def _release_infrastructure_hold(repo: Any) -> bool:
    """An inconclusive sweep never keeps a hold an infrastructure failure wrote.

    ``True`` while a hold remains: a hold naming failing tests (a real red, re-checked by
    its own entries and :func:`_resweep_stale_hold`) or one this module cannot read stays.
    """
    hold = hold_state(repo)
    if hold is None:
        return False
    if not _is_infrastructure_hold(hold):
        return True
    try:
        hold_path(repo).unlink()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def _retry_path(repo: Any) -> Path:
    return runtime_dir(repo) / RETRY_STATE_FILE


def _clear_retry(repo: Any) -> None:
    """A conclusive sweep resets the inconclusive retry budget."""
    with contextlib.suppress(OSError):
        _retry_path(repo).unlink()


def _plan_retry(repo: Any, cause: str, sweep_id: str) -> dict[str, Any]:
    """Persist the next inconclusive retry: bounded exponential backoff, bounded count.

    Attempt ``n`` waits ``min(RETRY_BASE_SECONDS * 2 ** (n - 1), RETRY_MAX_SECONDS)``.
    Past :data:`MAX_INCONCLUSIVE_RETRIES` nothing more is scheduled (``reason`` names it);
    the entries stay queued for the next promotion's sweep. An unreadable state file
    counts as attempt 0 (a retry is never lost to it).
    """
    previous = 0
    try:
        state = json.loads(_retry_path(repo).read_bytes())
        count = state.get("attempt") if isinstance(state, dict) else None
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            previous = count
    except (OSError, ValueError):
        previous = 0
    attempt = previous + 1
    if attempt > MAX_INCONCLUSIVE_RETRIES:
        return {
            "scheduled": False, "reason": "retry_budget_exhausted",
            "attempt": previous, "max_attempts": MAX_INCONCLUSIVE_RETRIES, "cause": cause,
        }
    delay = min(RETRY_BASE_SECONDS * 2 ** (attempt - 1), RETRY_MAX_SECONDS)
    plan: dict[str, Any] = {
        "schema_id": RETRY_SCHEMA_ID, "attempt": attempt,
        "max_attempts": MAX_INCONCLUSIVE_RETRIES, "delay_seconds": delay,
        "due_at": time.time() + delay, "cause": cause, "sweep_id": sweep_id,
    }
    try:
        _write_json_replace(_retry_path(repo), plan)
    except OSError as exc:
        plan["state_write_failed"] = type(exc).__name__
    return {**plan, "scheduled": False, "reason": None}


def start_retry_timer(delay: float, target: Callable[[], Any]) -> None:
    """The production retry: one daemon timer running ``target`` after ``delay`` seconds."""

    def guarded() -> None:
        with contextlib.suppress(Exception):
            target()

    timer = threading.Timer(max(0.0, float(delay)), guarded)
    timer.daemon = True
    timer.name = "aiworkhub-post-accept-neighbour-sweep-retry"
    timer.start()


def _hold_sweep_head(repo: Any, hold: Mapping[str, Any]) -> str | None:
    """The HEAD the hold's sweep ran on: its own field, else its evidence record's."""
    head = _oid(hold.get("sweep_head"))
    if head is not None:
        return head
    record = _hold_evidence(repo, hold)
    return _oid(record.get("sweep_head")) if record else None


def _hold_evidence(repo: Any, hold: Mapping[str, Any]) -> dict[str, Any]:
    """The hold's evidence record when it lies in this module's evidence folder, else ``{}``."""
    relative = hold.get("evidence_path")
    if not isinstance(relative, str) or not relative:
        return {}
    try:
        folder = _evidence_dir(repo).resolve()
        path = (Path(repo) / relative).resolve()
        if path.parent != folder or path.stat().st_size > MAX_HOLD_EVIDENCE_BYTES:
            return {}
        record = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _hold_tests(repo: Any, hold: Mapping[str, Any], record: Mapping[str, Any]) -> list[str]:
    """What a re-sweep of ``hold`` runs: its still-queued entries' tests plus its named nodes.

    The hold lists at most 20 nodes; its evidence's NeedFix lists up to :data:`MAX_REPORTED`
    and its re-check entry the whole list, so all three are joined (bounded).
    """
    tests: list[str] = []
    required = hold.get("clear_requires")
    for request_id in required if isinstance(required, list) else ():
        if not isinstance(request_id, str) or not request_id:
            continue
        try:
            entry = json.loads(_entry_path(repo, request_id).read_bytes())
        except (OSError, ValueError):
            continue
        listed = entry.get("tests") if isinstance(entry, dict) else None
        tests.extend(test for test in listed or () if isinstance(test, str) and test)
    needfix = record.get("needfix")
    for source in (needfix if isinstance(needfix, Mapping) else {}, hold):
        for key in ("failing_tests", "unaccounted_tests"):
            listed = source.get(key)
            if isinstance(listed, list):
                tests.extend(test for test in listed if isinstance(test, str) and test)
    return list(dict.fromkeys(tests))[:MAX_ENTRY_TESTS]


def hold_may_be_stale(repo: Any) -> bool:
    """A held lane whose sweep ran on a HEAD other than canonical's: worth a re-sweep.

    Cheap (no git): :func:`_resweep_stale_hold` proves the ancestry inside the sweep.
    """
    hold = hold_state(repo)
    if hold is None:
        return False
    swept, head = _hold_sweep_head(repo, hold), _head_oid(repo)
    return swept is not None and head is not None and swept != head


def _resweep_stale_hold(
    repo: Any, head: str | None, contains: Callable[[Any, str, str], bool]
) -> dict[str, Any] | None:
    """Queue a re-sweep of a hold whose swept HEAD is behind canonical; ``None`` if none is due.

    The hold was measured on an older HEAD that canonical's accepted commits have since
    moved past, so it is re-checked instead of kept: one promoted entry
    (:data:`RESWEEP_REQUEST_ID`) on ``head`` carries the hold's tests, and the hold now
    requires it, so the sweep that runs it either releases the hold (green) or replaces
    it with one naming only the nodes still red on ``head``. An unknown swept HEAD, an
    unprovable ancestry or an unreadable hold keeps the hold as it is (fail closed).
    """
    hold = hold_state(repo)
    if hold is None or head is None:
        return None
    swept = _hold_sweep_head(repo, hold)
    if swept is None or swept == head:
        return None
    try:
        behind = contains(repo, swept, head) is True
    except Exception:  # noqa: BLE001 -- unprovable ancestry keeps the hold
        behind = False
    outcome: dict[str, Any] = {"queued": False, "hold_sweep_head": swept, "sweep_head": head}
    if not behind:
        return {**outcome, "reason": "ancestry_unproven"}
    if not isinstance(hold.get("clear_requires"), list):
        return {**outcome, "reason": "hold_unparsed"}
    request_id = f"{RESWEEP_REQUEST_ID}:{hold.get('sweep_id') or swept}:{head[:12]}"
    if _entry_path(repo, request_id).exists():
        return {**outcome, "reason": "already_queued", "request_id": request_id}
    record = _hold_evidence(repo, hold)
    tests = _hold_tests(repo, hold, record)
    if not tests:
        return {**outcome, "reason": "hold_tests_unknown"}
    needfix = record.get("needfix")
    caused = needfix.get("caused_by") if isinstance(needfix, Mapping) else None
    caused_by = [dict(row) for row in caused or () if isinstance(row, Mapping)]
    try:
        # The hold requires the re-sweep first: a re-sweep entry the hold did not require
        # could drain without ever releasing it.
        data = json.loads(hold_path(repo).read_bytes())
        if not isinstance(data, dict) or not isinstance(data.get("clear_requires"), list):
            return {**outcome, "reason": "hold_unparsed"}
        data["clear_requires"] = sorted(dict.fromkeys([
            *(item for item in data["clear_requires"] if isinstance(item, str) and item),
            request_id,
        ]))
        data["resweep"] = {"request_id": request_id, "sweep_head": head, "at": time.time()}
        _write_json_replace(hold_path(repo), data)
        enqueue(
            repo, request_id=request_id, task_id="", canonical_head=head,
            promoted_commit=head, changed_paths=(), tests=tests, caused_by=caused_by,
        )
    except (OSError, TypeError, ValueError) as exc:
        return {**outcome, "reason": f"resweep_enqueue_failed:{type(exc).__name__}"}
    return {**outcome, "queued": True, "request_id": request_id, "test_count": len(tests)}


def _execute_with_rerun(
    execute: Callable[[tuple[str, ...]], Mapping[str, Any]],
    tests: tuple[str, ...],
    clock: Callable[[], float],
) -> tuple[str, list[str], str, Mapping[str, Any] | None, list[dict[str, Any]]]:
    """:func:`_execute`, then -- only when that is red -- once more, alone, serially.

    The rerun covers the named failures when they are known to be every red node (else,
    for more than one test, NF-2026-03013 narrows per file instead; a lone entry is rerun
    as it is -- a green rerun of a capped list would prove nothing). It uses the
    executor's :data:`SERIAL_VARIANT_ATTR` when it has one; the attempt is recorded as
    serial only when that variant reports (:data:`SERIAL_STATE_ATTR`) a really changed
    serial command, else ``serial`` is ``False`` with a ``serial_reason``. Explicit green
    on the rerun is green under :data:`CAUSE_LOAD_FLAKE_RERUN_GREEN`; named failures on
    it are the red; anything else (unnamed, unrunnable, unparsed) keeps the first red.

    NF-2026-02805: a red rerun whose names are known to be every red node gets exactly
    one more run of just those nodes through the same serial variant (a fresh process).
    An explicit green there means the union polluted them: green under
    :data:`CAUSE_ORDER_DEPENDENT_ISOLATED_GREEN`, the nodes kept under
    :data:`ORDER_DEPENDENT_NODES_KEY` of the evidence. Anything else on that third run
    (red, unnamed, unrunnable, unparsed) keeps the rerun's red. A named red never gets a
    fourth run and an unknown result never becomes green.

    NF-2026-02914: a red whose first run and rerun both named no node is narrowed
    (:func:`_narrowed`): one more bounded run per test file, until a node is named, else an
    environment outcome with the measured cause that does not hold the lane.

    NF-2026-02995: the third run is the hold's truth check. It runs on the canonical HEAD
    the executor checks out at that moment (the newest of the sweep), and when its names
    are complete only the nodes still red there are the red; the rest clear and are kept
    under :data:`CLEARED_ON_ISOLATED_RERUN_KEY`. A run that ends for an infrastructure
    reason -- a git timeout or error on any run, or a rerun / isolated run whose every red
    row timed out or crashed without naming a node -- makes the sweep
    :data:`STATUS_INCONCLUSIVE`: it never confirms or excuses a red, so it never holds.

    NF-2026-03013: a red whose names are not complete (unnamed, unparsed, capped) and a
    first run that ran zero tests (:data:`CAUSE_NO_TESTS_RAN`) are, for more than one
    test, never rerun whole and serially: they go straight to :func:`_narrowed`, whose
    per-file runs on canonical HEAD execute in parallel (:func:`_narrow_workers`). Only a
    red whose names are complete keeps the serial rerun and the isolated third run.
    """
    started = clock()
    status, failed, cause, evidence, complete, tail, text, infra = _execute_outcome(
        execute, tests
    )
    attempts = [_attempt_record(
        1, status, cause, failed, tests, False, clock() - started,
        output_tail=tail, failure_text=text, infrastructure=infra,
    )]
    variant = getattr(execute, SERIAL_VARIANT_ATTR, None)
    runner = variant if callable(variant) else execute
    workers = _narrow_workers(execute)
    zero_ran = status == STATUS_INCONCLUSIVE and infra == CAUSE_NO_TESTS_RAN
    if len(tests) > 1 and (zero_ran or (status == STATUS_RED and not (failed and complete))):
        return _narrowed(runner, variant, tests, evidence, attempts, clock, workers=workers)
    if status != STATUS_RED:
        return status, failed, cause, evidence, attempts
    rerun_tests = tuple(failed) if failed and complete else tests
    started = clock()
    (again, again_failed, again_cause, again_evidence, again_complete, again_tail, again_text,
     again_infra) = _execute_outcome(runner, rerun_tests)
    serial, serial_reason = _serial_outcome(variant)
    attempts.append(_attempt_record(
        2, again, again_cause, again_failed, rerun_tests, serial, clock() - started,
        serial_reason=serial_reason, output_tail=again_tail, failure_text=again_text,
        infrastructure=again_infra,
    ))
    if again == STATUS_GREEN:
        green = _headed(again_evidence, evidence)
        return STATUS_GREEN, [], CAUSE_LOAD_FLAKE_RERUN_GREEN, green, attempts
    if again == STATUS_INCONCLUSIVE or (failed and again == STATUS_RED and again_infra):
        return STATUS_INCONCLUSIVE, [], _infrastructure_cause(again_cause, again_infra), (
            evidence
        ), attempts
    if again == STATUS_RED and again_failed:
        red_evidence = _headed(again_evidence, evidence)
        if again_complete:
            polluted = tuple(again_failed)
            started = clock()
            (third, third_failed, third_cause, third_evidence, third_complete, third_tail,
             third_text, third_infra) = _execute_outcome(runner, polluted)
            serial, serial_reason = _serial_outcome(variant)
            attempts.append(_attempt_record(
                3, third, third_cause, third_failed, polluted, serial, clock() - started,
                serial_reason=serial_reason, output_tail=third_tail, failure_text=third_text,
                infrastructure=third_infra,
            ))
            if third == STATUS_GREEN:
                isolated = {**(_headed(third_evidence, red_evidence) or {})}
                isolated[ORDER_DEPENDENT_NODES_KEY] = list(polluted)
                return STATUS_GREEN, [], CAUSE_ORDER_DEPENDENT_ISOLATED_GREEN, isolated, attempts
            if third == STATUS_INCONCLUSIVE or (third == STATUS_RED and third_infra):
                return STATUS_INCONCLUSIVE, [], _infrastructure_cause(third_cause, third_infra), (
                    red_evidence
                ), attempts
            still = _still_red(polluted, third, third_failed, third_complete)
            if still:
                truth = {**(_headed(third_evidence, red_evidence) or {})}
                truth[CLEARED_ON_ISOLATED_RERUN_KEY] = [
                    node for node in polluted if node not in still
                ]
                return STATUS_RED, still, third_cause, truth, attempts
        return STATUS_RED, again_failed, again_cause, red_evidence, attempts
    if not failed and again == STATUS_RED:
        # NF-2026-02914: both runs ran and named no node -- narrow instead of holding
        # forever. A rerun that did not run (unrunnable, unparsed) keeps the first red.
        return _narrowed(runner, variant, tests, evidence, attempts, clock)
    return status, failed, cause, evidence, attempts


def _still_red(
    polluted: Sequence[str], status: str, failed: Sequence[str], complete: bool
) -> list[str]:
    """NF-2026-02995: the isolated run's red nodes, in ``polluted`` order; ``[]`` when unknown.

    Only a red whose names are complete and all among the isolated nodes narrows the hold;
    anything else (unnamed, capped, a name outside the isolated set) proves nothing and the
    caller keeps the rerun's red (fail closed).
    """
    named = set(failed)
    if status != STATUS_RED or not complete or not named or not named <= set(polluted):
        return []
    return [node for node in polluted if node in named]


def _infrastructure_cause(cause: str, infra: str) -> str:
    """The cause an inconclusive outcome records: the run's own when it already names it."""
    if cause.startswith(f"{CAUSE_INFRASTRUCTURE}:"):
        return cause
    return f"{CAUSE_INFRASTRUCTURE}:{infra or 'unknown'}"


def _narrow_groups(tests: Sequence[str]) -> list[tuple[str, ...]]:
    """The union split for narrowing: one group per test file, at most :data:`MAX_NARROW_RUNS`.

    A union of one file splits into its own entries (node ids) instead; more groups than
    the cap are merged in order into that many groups (bounded work, deterministic).
    """
    groups = [list(part) for part in _file_groups(tests)]
    if len(groups) == 1:
        groups = [[test] for test in groups[0]]
    if len(groups) > MAX_NARROW_RUNS:
        size = -(-len(groups) // MAX_NARROW_RUNS)
        groups = [
            [test for group in groups[start:start + size] for test in group]
            for start in range(0, len(groups), size)
        ]
    return [tuple(group) for group in groups]


def _last_line(text: str) -> str:
    """The last non-blank line of ``text``, capped: a narrowed run's measured symptom."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:MAX_REPORTED] if lines else ""


def _narrow_unnamed(evidence: Mapping[str, Any] | None) -> list[str]:
    """The tests of narrowed red runs that named nothing (:data:`NARROW_UNNAMED_KEY`)."""
    listed = evidence.get(NARROW_UNNAMED_KEY) if isinstance(evidence, Mapping) else None
    if not isinstance(listed, list):
        return []
    return [test for test in listed if isinstance(test, str) and test]


def _narrowed(
    runner: Callable[[tuple[str, ...]], Mapping[str, Any]],
    variant: Any,
    tests: tuple[str, ...],
    evidence: Mapping[str, Any] | None,
    attempts: list[dict[str, Any]],
    clock: Callable[[], float],
    *,
    workers: int = 1,
) -> tuple[str, list[str], str, Mapping[str, Any] | None, list[dict[str, Any]]]:
    """NF-2026-02914: a red that named no node, rerun per file until named.

    Each group of :func:`_narrow_groups` runs once through ``runner`` (the serial
    variant) and is recorded as one more attempt. Nodes named by any group are the red
    (``neighbour_tests_failed``); the tests of red groups that still named nothing stay
    under :data:`NARROW_UNNAMED_KEY` so the re-check keeps them. Every group explicitly
    green is green under :data:`CAUSE_NARROWED_GREEN`. When nothing can be named -- one
    entry that cannot be split, or groups that ran red and named nothing -- the outcome is
    :data:`STATUS_ENVIRONMENT` under :data:`CAUSE_UNNAMED_AFTER_NARROWING` with the
    measured cause: it records the evidence and no longer holds the auto-accept lane
    (``_sweep_queue`` still keeps a hold that names failing tests). Groups that never ran
    (unrunnable, unparsed) prove nothing: :data:`STATUS_UNRUNNABLE`, which holds.
    Every narrowed run is kept under :data:`NARROWED_KEY` (status, cause, last line).
    NF-2026-02995: when nothing was named and a run (or, for one entry, the rerun) could
    not judge its tests for an infrastructure reason, the outcome is
    :data:`STATUS_INCONCLUSIVE` (retried, never held) instead of an environment outcome.

    NF-2026-03013: the runs execute in parallel on ``workers`` threads
    (:func:`_run_groups`; attempts are numbered in group order, so the outcome is
    identical to a sequential pass). A non-green group spanning several files is split
    into one run per file (only its named files when its names were complete; at most
    :data:`MAX_ISOLATED_RUNS`): names are then confirmed red in isolation, and files green
    in their own runs are kept under :data:`ISOLATED_GREEN_FILES_KEY` and leave the
    pending union. Files past that cap were not judged: they stay pending as unnamed, and
    alone they make the sweep inconclusive (``isolation_capped``), never green.
    """
    owner = accept_neighbour_tests
    groups = _narrow_groups(tests)
    runs: list[dict[str, Any]] = []
    names: list[str] = []
    unnamed: list[str] = []
    green: list[tuple[str, ...]] = []
    judged_red: set[str] = set()
    measured = ""
    unrunnable = ""
    infrastructure = ""
    if len(groups) > 1:
        finals: list[tuple[tuple[str, ...], tuple[Any, ...]]] = []
        split: list[tuple[str, ...]] = []
        for group, outcome in zip(groups, _run_groups(runner, variant, groups, attempts, clock, workers)):
            runs.append(_narrow_run(group, outcome))
            files = _file_groups(group)
            status, failed, complete = outcome[0], outcome[1], outcome[4]
            if status == STATUS_GREEN or len(files) < 2:
                finals.append((group, outcome))
                continue
            named = {owner._entry_file(name) for name in failed}
            if status == STATUS_RED and failed and complete:
                # Complete names: the other files ran and failed nothing.
                green.extend(part for part in files if owner._entry_file(part[0]) not in named)
                split.extend(part for part in files if owner._entry_file(part[0]) in named)
            else:
                split.extend(files)
        isolated, capped = split[:MAX_ISOLATED_RUNS], split[MAX_ISOLATED_RUNS:]
        for group, outcome in zip(isolated, _run_groups(runner, variant, isolated, attempts, clock, workers)):
            runs.append(_narrow_run(group, outcome))
            finals.append((group, outcome))
        for group in capped:
            unnamed.extend(group)
            infrastructure = infrastructure or "isolation_capped"
        for group, outcome in finals:
            status, failed, cause, infra = outcome[0], outcome[1], outcome[2], outcome[7]
            if status == STATUS_GREEN:
                green.append(group)
                continue
            judged_red.update(owner._entry_file(test) for test in group)
            if status == STATUS_RED and failed:
                names.extend(failed)
                continue
            unnamed.extend(group)
            if infra:
                infrastructure = infrastructure or infra
            elif status == STATUS_RED:
                # A run that executed and still named nothing: the measured cause.
                measured = measured or cause
            else:
                unrunnable = unrunnable or cause or status
    else:
        # The caller narrows only after a red rerun that named nothing: it ran.
        latest = attempts[-1].get("cause") if attempts else ""
        infrastructure = str(attempts[-1].get(INFRASTRUCTURE_KEY) or "") if attempts else ""
        measured = f"not_narrowable:{latest or 'unknown'}"
    narrowed: dict[str, Any] = {
        **(dict(evidence) if isinstance(evidence, Mapping) else {}), NARROWED_KEY: runs,
    }
    green_files = sorted({
        owner._entry_file(test) for group in green for test in group
    } - judged_red - {owner._entry_file(test) for test in unnamed})
    if green_files:
        narrowed[ISOLATED_GREEN_FILES_KEY] = green_files[:MAX_ENTRY_TESTS]
    if names:
        narrowed[NARROW_UNNAMED_KEY] = unnamed[:MAX_ENTRY_TESTS]
        return STATUS_RED, _merged(names), "neighbour_tests_failed", narrowed, attempts
    if runs and not unnamed:
        return STATUS_GREEN, [], CAUSE_NARROWED_GREEN, narrowed, attempts
    if infrastructure and not unrunnable:
        cause = f"{CAUSE_INFRASTRUCTURE}:{infrastructure}"
        return STATUS_INCONCLUSIVE, [], cause, narrowed, attempts
    if not measured:
        # No narrowed run executed and judged anything: unknown is never environment.
        return (
            STATUS_UNRUNNABLE, [], f"narrowing_unrunnable:{unrunnable or 'unknown'}",
            narrowed, attempts,
        )
    cause = f"{CAUSE_UNNAMED_AFTER_NARROWING}:{measured}"
    return STATUS_ENVIRONMENT, [], cause, narrowed, attempts


def _file_groups(group: Sequence[str]) -> list[tuple[str, ...]]:
    """NF-2026-03013: ``group`` split into one tuple per test file, in first-seen order."""
    files: dict[str, list[str]] = {}
    for test in group:
        files.setdefault(accept_neighbour_tests._entry_file(test), []).append(test)
    return [tuple(part) for part in files.values()]


def _narrow_run(group: Sequence[str], outcome: Sequence[Any]) -> dict[str, Any]:
    """One :data:`NARROWED_KEY` row: the run's size, status, cause and last output line."""
    status, failed, cause, tail = outcome[0], outcome[1], outcome[2], outcome[5]
    return {
        "test_count": len(group), "tests": list(group[:HOLD_REASON_NODES]),
        "status": status, "cause": cause, "failed_count": len(failed),
        "last_output_line": _last_line(tail),
    }


def _narrow_workers(execute: Any) -> int:
    """NF-2026-03013: threads for the narrowed runs of ``execute``.

    Only an executor that declares itself safe to call from several threads carries
    :data:`NARROW_WORKERS_ATTR`: a positive int, or a callable returning one
    (:func:`neighbour_executor` carries :func:`core_narrow_workers`). Any other
    executor -- a scripted stand-in answering calls in order -- runs its groups one at
    a time (``1``); an unusable declaration is ``1`` too.
    """
    declared = getattr(execute, NARROW_WORKERS_ATTR, None)
    if callable(declared):
        try:
            declared = declared()
        except Exception:  # noqa: BLE001 -- an unknown width runs sequentially
            return 1
    if isinstance(declared, int) and not isinstance(declared, bool) and declared >= 1:
        return declared
    return 1


def core_narrow_workers(cores: int | None = None) -> int:
    """NF-2026-03013: the observed cores less a headroom (AGENTS.md multicore rule).

    ``cores`` (default ``os.cpu_count()``) less :data:`NARROW_HEADROOM_FRACTION` of it,
    rounded up and at least one core, never below one worker. Each narrowed run is
    serial (``-n 0``) and still waits for its own host heavy slot in the owner, so the
    host bound applies on top of this thread count.
    """
    observed = cores if isinstance(cores, int) and cores > 0 else (os.cpu_count() or 1)
    return max(1, observed - max(1, math.ceil(observed * NARROW_HEADROOM_FRACTION)))


def _run_groups(
    runner: Callable[[tuple[str, ...]], Mapping[str, Any]],
    variant: Any,
    groups: Sequence[tuple[str, ...]],
    attempts: list[dict[str, Any]],
    clock: Callable[[], float],
    workers: int,
) -> list[tuple[Any, ...]]:
    """NF-2026-03013: :func:`_execute_outcome` of every group, in parallel, in group order.

    Each run's serial report is read by the thread that ran it (:class:`_ThreadState`);
    pool threads take the sweep's host-slot priority themselves. Attempts are appended
    only after every run returned, numbered in group order: the records and the result
    are identical to a sequential pass whatever order the runs finished in.
    """
    from . import host_heavy_slots

    def one(group: tuple[str, ...], pooled: bool) -> tuple[tuple[Any, ...], float, tuple[bool, str]]:
        started = clock()
        with host_heavy_slots.sweep_priority() if pooled else contextlib.nullcontext():
            outcome = _execute_outcome(runner, group)
        return outcome, clock() - started, _serial_outcome(variant)

    count = min(max(1, workers), len(groups))
    if count <= 1:
        results = [one(group, False) for group in groups]
    else:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=count, thread_name_prefix="sweep-narrow") as pool:
            results = list(pool.map(lambda group: one(group, True), groups))
    outcomes: list[tuple[Any, ...]] = []
    for group, (outcome, seconds, (serial, serial_reason)) in zip(groups, results):
        status, failed, cause, _evidence, _complete, tail, text, infra = outcome
        attempts.append(_attempt_record(
            len(attempts) + 1, status, cause, failed, group, serial, seconds,
            serial_reason=serial_reason, output_tail=tail, failure_text=text,
            infrastructure=infra,
        ))
        outcomes.append(outcome)
    return outcomes


def _serial_outcome(variant: Any) -> tuple[bool, str]:
    """``(serial, reason)`` for a rerun through ``variant``: serial only when it says so."""
    if not callable(variant):
        return False, "no_serial_variant"
    state = getattr(variant, SERIAL_STATE_ATTR, None)
    if not isinstance(state, Mapping):
        return False, "serial_state_unreported"
    if state.get("serial") is True:
        return True, ""
    reason = state.get("reason")
    return False, reason if isinstance(reason, str) and reason else "serial_state_unreported"


def _headed(
    preferred: Mapping[str, Any] | None, fallback: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    """``preferred`` when it names the HEAD its run swept, else ``fallback``."""
    if isinstance(preferred, Mapping) and _oid(preferred.get("sweep_head")):
        return preferred
    return fallback


def _attempt_record(
    number: int,
    status: str,
    cause: str,
    failed: Sequence[str],
    tests: Sequence[str],
    serial: bool,
    seconds: float,
    *,
    serial_reason: str = "",
    output_tail: str = "",
    failure_text: str = "",
    infrastructure: str = "",
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "attempt": number,
        "status": status,
        "cause": cause,
        "serial": serial,
        "failed": list(failed[:MAX_REPORTED]),
        "failed_count": len(failed),
        "test_count": len(tests),
        "tests": list(tests[:MAX_REPORTED]),
        "duration_seconds": round(max(0.0, seconds), 3),
    }
    if serial_reason:
        record["serial_reason"] = serial_reason
    if infrastructure:
        # NF-2026-02995: why this run could not judge its tests (git timeout, crashed row).
        record[INFRASTRUCTURE_KEY] = infrastructure
    if status != STATUS_GREEN:
        # NF-2026-02668: every red (or unrunnable) attempt carries what its run printed;
        # ``""`` when the run left no output this module may record.
        record["output_tail"] = output_tail[-MAX_OUTPUT_TAIL_CHARS:]
        # NF-2026-02805: and the first failure block of that output (``""`` when none).
        record["failure_text"] = failure_text[:MAX_OUTPUT_TAIL_CHARS]
    return record


def _execute(
    execute: Callable[[tuple[str, ...]], Mapping[str, Any]], tests: tuple[str, ...]
) -> tuple[str, list[str], str, Mapping[str, Any] | None, bool]:
    """``(status, failed tests, cause, evidence, complete)``: only an explicit green is green.

    Failing node ids come from structured results: the refusal's ``failed`` and
    ``environment_suspect_nodes``, the evidence's ``base_red.nodes``, ``failed`` and
    ``neighbour_rerun.nodes``, the runner rows' digests and pytest's ``lastfailed``
    (:data:`LASTFAILED_ATTR`). ``complete`` is ``True`` only when the names are known
    to be every red node. A red naming nothing is ``failures_unparsed`` -- still red.
    """
    status, failed, cause, evidence, complete, _tail, _text = _execute_detailed(execute, tests)
    return status, failed, cause, evidence, complete


def _execute_detailed(
    execute: Callable[[tuple[str, ...]], Mapping[str, Any]], tests: tuple[str, ...]
) -> tuple[str, list[str], str, Mapping[str, Any] | None, bool, str, str]:
    """:func:`_execute` plus the run's output tail and failure text (``""`` when green or unknown).

    NF-2026-02668: an exception without the refusal shape whose runner rows
    (``results``) show a red run -- a timeout, a crashed worker, a missing report --
    ran the tests and is red (and so rerun), never an unrunnable skip; an exception
    without red rows stays unrunnable. The tail comes only from the refusal's own
    ``output_tail`` or the runner rows, never from exception text. NF-2026-02805: the
    failure text is taken from the same full output, not from the trimmed tail.
    NF-2026-02914: a refusal's rows are the ones :func:`_neighbour_execute` captured
    (:func:`_rows_of`); failing nodes are also read from the run's own output
    (:func:`_output_failures`), never from a reason string echoing the argv.
    """
    status, failed, cause, evidence, complete, tail, text, _infra = _execute_outcome(execute, tests)
    return status, failed, cause, evidence, complete, tail, text


def _execute_outcome(
    execute: Callable[[tuple[str, ...]], Mapping[str, Any]], tests: tuple[str, ...]
) -> tuple[str, list[str], str, Mapping[str, Any] | None, bool, str, str, str]:
    """:func:`_execute_classified`, with a run that ran zero tests made inconclusive.

    NF-2026-03013: a red that named nothing whose rows ran zero of the non-empty
    selection (:func:`_infrastructure_rows` -> :data:`CAUSE_NO_TESTS_RAN`) judged
    nothing: never red (no hold, no blame) and never green (nothing drained) --
    :data:`STATUS_INCONCLUSIVE` under ``sweep_infrastructure:no_tests_ran``.
    """
    outcome = _execute_classified(execute, tests)
    status, failed, _cause, evidence, _complete, tail, text, infra = outcome
    if status == STATUS_RED and not failed and infra == CAUSE_NO_TESTS_RAN:
        return (
            STATUS_INCONCLUSIVE, [], f"{CAUSE_INFRASTRUCTURE}:{CAUSE_NO_TESTS_RAN}", evidence,
            False, tail, text, infra,
        )
    return outcome


def _execute_classified(
    execute: Callable[[tuple[str, ...]], Mapping[str, Any]], tests: tuple[str, ...]
) -> tuple[str, list[str], str, Mapping[str, Any] | None, bool, str, str, str]:
    """:func:`_execute_detailed` plus the run's infrastructure reason (``""`` when none).

    NF-2026-02995: a git subprocess timeout or error (:func:`_infrastructure_error`) is
    :data:`STATUS_INCONCLUSIVE` under :data:`CAUSE_INFRASTRUCTURE` and the type name, never
    a red or unrunnable outcome. A red that named no node and whose every red runner row
    timed out or crashed (:func:`_infrastructure_rows`) stays red -- it is rerun -- but
    carries that reason, which decides the sweep only when nothing is ever named.
    """
    if not tests:
        return STATUS_GREEN, [], "", None, True, "", "", ""
    prefix = accept_neighbour_tests.NEIGHBOUR_FAILURE_PREFIX
    try:
        evidence = execute(tests)
    except Exception as exc:  # noqa: BLE001 -- every failure is named, none is a pass
        infra = _infrastructure_error(exc)
        if infra:
            # The type only: a GitCommandTimeout's text names the host's cwd.
            return (
                STATUS_INCONCLUSIVE, [], f"{CAUSE_INFRASTRUCTURE}:{infra}", None, False,
                "", "", infra,
            )
        text = str(exc)
        rows = _rows_of(exc)
        lastfailed = getattr(exc, LASTFAILED_ATTR, None)
        if text.startswith(prefix):
            payload = _payload(text[len(prefix):])
            named = _test_ids(payload.get("failed"))
            tail, failure, from_output = _attempt_output_named(payload, rows, tests)
            failed = _merged(
                named, payload.get("environment_suspect_nodes"), _row_failures(rows), lastfailed,
                from_output,
            )
            complete = bool(named) and _count(payload.get("failed_omitted")) == 0
            # NF-2026-02995: a capped refusal is complete too when the names merged from
            # its rows, lastfailed and output reach its own failed_count -- else a large
            # red never reaches the isolated truth check and holds every capped name.
            total = _count(payload.get("failed_count"))
            complete = complete or (bool(named) and total is not None and 0 < total <= len(failed))
            cause = "neighbour_tests_failed" if failed else "failures_unparsed"
            infra = "" if failed else _infrastructure_rows(rows, tests)
            return STATUS_RED, failed, cause, None, complete, tail, failure, infra
        if _red_rows(rows):
            tail, failure, from_output = _attempt_output_named({}, rows, tests)
            failed = _merged(_row_failures(rows), lastfailed, from_output)
            cause = "neighbour_tests_failed" if failed else "failures_unparsed"
            infra = "" if failed else _infrastructure_rows(rows, tests)
            return STATUS_RED, failed, cause, None, False, tail, failure, infra
        # Only the type: the text can carry host paths or user names, and this cause
        # lands in evidence that can become a NeedFix in a public repository.
        return (
            STATUS_UNRUNNABLE, [], f"sweep_unrunnable:{type(exc).__name__}", None, False,
            "", "", "",
        )
    if not isinstance(evidence, Mapping):
        return STATUS_UNRUNNABLE, [], "sweep_evidence_unparsed", None, False, "", "", ""
    base_red = evidence.get("base_red")
    if base_red:
        nodes = _test_ids(base_red.get("nodes") if isinstance(base_red, Mapping) else None)
        failed = nodes or _evidence_failures(evidence)
        output = _attempt_output({}, evidence.get("validation"))
        explained = evidence.get(BASE_RED_CANONICAL_UNTRACKED_KEY)
        if nodes and isinstance(explained, list) and explained and all(
            isinstance(path, str) and path for path in explained
        ):
            # NF-2026-02708: canonical's untracked git state, not its HEAD, failed these.
            return (
                STATUS_ENVIRONMENT, failed, CAUSE_BASE_RED_CANONICAL_UNTRACKED, evidence,
                True, *output, "",
            )
        cause = "red_on_canonical_head" if failed else "failures_unparsed"
        return STATUS_RED, failed, cause, evidence, bool(nodes), *output, ""
    if evidence.get("passed") is not True:
        rows = evidence.get("validation")
        tail, failure, from_output = _attempt_output_named({}, rows, tests)
        failed = _merged(_evidence_failures(evidence), from_output)
        cause = "neighbour_tests_failed" if failed else "failures_unparsed"
        infra = "" if failed else _infrastructure_rows(rows, tests)
        return STATUS_RED, failed, cause, evidence, False, tail, failure, infra
    return STATUS_GREEN, [], "", evidence, True, "", "", ""


def canonical_untracked_explanation(repo: Any, tree: Any, evidence: Any) -> list[str]:
    """CANDIDATE canonical-untracked paths that may explain ``evidence``'s base_red, else ``[]``.

    A cheap pre-filter, never proof: ``git show HEAD:<path>`` does not read the disk,
    so a test calling it unconditionally is red on canonical's working copy too. A
    path is proven only by the seeded base_red rerun in :func:`_neighbour_execute`
    (canonical's bytes on disk, unindexed); only that rerun stamps
    :data:`BASE_RED_CANONICAL_UNTRACKED_KEY`.

    NF-2026-02708: explained means, in the base run's own bounded output, that every
    base_red node's own ``FAILED <node> - ...`` line is a git failure naming only
    ``HEAD:<path>`` refs; that every path the output names that way is untracked and
    not ignored on canonical (on disk there, absent from its index and HEAD); and that
    each such path's git state (on disk, indexed) in ``tree`` differs from canonical's
    -- so the tree's git state, never canonical's code, made the run red. Anything
    else (no base_red, no output, a node without its own git-failure line, a tracked
    path, a path whose state matches canonical, a git error) explains nothing and the
    red stays red (fail closed). A pytest-truncated ``HEAD:<prefix>...`` in a node's
    line counts only as a prefix of a full name the output also carries.
    """
    base_red = evidence.get("base_red") if isinstance(evidence, Mapping) else None
    if not isinstance(base_red, Mapping) or not isinstance(tree, (str, os.PathLike)):
        return []
    nodes = _test_ids(base_red.get("nodes"))
    tail = _attempt_output_tail({}, base_red.get("validation"))
    if not nodes or not tail or not _GIT_STATE_FAILURE.search(tail):
        return []
    named = {
        ref for pattern in _HEAD_PATH_PATTERNS for ref in pattern.findall(tail)
        if ref and not ref.endswith("...")
    }
    if not named:
        return []
    lines = tail.splitlines()
    for node in nodes:
        own = [
            line for line in lines
            if line.startswith((f"FAILED {node} - ", f"ERROR {node} - "))
            and _GIT_FAILURE_LINE.search(line)
        ]
        refs = {ref for line in own for ref in _HEAD_REF.findall(line)}
        if not refs or not all(
            ref in named
            or (ref.endswith("...") and any(full.startswith(ref[:-3]) for full in named))
            for ref in refs
        ):
            return []
    paths = sorted(named)
    root = Path(tree)
    try:
        _tracked, untracked = _workspace._canonical_worktree_delta_split(Path(repo))
        listed = _workspace._run(
            ["git", "--literal-pathspecs", "ls-files", "-z", "--", *paths], cwd=root
        )
    except Exception:  # noqa: BLE001 -- an unreadable git state explains nothing
        return []
    if not set(paths) <= set(untracked) or listed.returncode != 0:
        return []
    indexed = {item for item in str(listed.stdout or "").split("\x00") if item}
    # Canonical holds each path on disk and outside its index; the tree must not.
    if any(os.path.lexists(root / path) and path not in indexed for path in paths):
        return []
    return paths


def _red_rows(rows: Any) -> list[Mapping[str, Any]]:
    """The runner rows that ran red: a non-zero (or unknown) exit code, or a timeout."""
    if not isinstance(rows, list):
        return []
    return [
        row for row in rows
        if isinstance(row, Mapping) and (row.get("returncode") != 0 or row.get("timed_out"))
    ]


def _attempt_output_full(payload: Mapping[str, Any], rows: Any, limit: int) -> str:
    """What a red run printed, ANSI stripped, each source text cut to its last ``limit`` chars.

    NF-2026-02914: the red rows' own output first (stdout and stderr tails, else the
    receipt's tail, :func:`_row_texts`), else the refusal's own ``output_tail``, else its
    structured ``first_failure`` / ``failure_reasons`` -- never a ``first_failure`` that is
    a runner reason echoing the argv (:func:`_echoes_reason`): the measured tails were
    thousands of node ids cut before any pytest output. Not the owner's
    ``accept_neighbour_tests._output_tail``: that one drops the tail of any row naming a
    node (NF-2026-02408), while a sweep attempt records every red's output. Bounded work:
    each text is cut to ``limit`` before it is joined.
    """
    texts: list[str] = []
    for row in _red_rows(rows):
        texts.extend(text[-limit:] for text in _row_texts(row))
    own = payload.get("output_tail")
    if not texts and isinstance(own, str) and own:
        texts.append(own[-limit:])
    if not texts:
        first = payload.get("first_failure")
        if isinstance(first, str) and first and not _echoes_reason(first, rows):
            texts.append(first[-limit:])
        reasons = payload.get("failure_reasons")
        if isinstance(reasons, Mapping):
            texts.extend(
                f"{node}: {reason}"[-limit:]
                for node, reason in list(reasons.items())[:HOLD_REASON_NODES]
                if isinstance(node, str) and isinstance(reason, str) and reason
            )
    if not texts:
        return ""
    return accept_neighbour_tests._strip_ansi("\n".join(texts[-(HOLD_REASON_NODES + 1):]))


def _attempt_output_tail(payload: Mapping[str, Any], rows: Any) -> str:
    """The last :data:`MAX_OUTPUT_TAIL_CHARS` a red run printed, ANSI stripped; ``""`` if none."""
    return _attempt_output_full(payload, rows, MAX_OUTPUT_TAIL_CHARS)[-MAX_OUTPUT_TAIL_CHARS:]


def _failure_text(output: str) -> str:
    """The first bounded block of pytest failure text in ``output``; ``""`` when it has none.

    NF-2026-02805: the first ``____ test ____`` traceback header and the ``E `` lines
    that follow it up to the next header (the first failing node's block); without a
    header, the first ``E `` lines. Cut to :data:`MAX_OUTPUT_TAIL_CHARS`.
    """
    lines = output.splitlines()
    start = next((i for i, line in enumerate(lines) if _TRACEBACK_HEADER.match(line)), None)
    block: list[str] = []
    if start is not None:
        block.append(lines[start])
        for line in lines[start + 1:]:
            if _TRACEBACK_HEADER.match(line):
                break
            if line.startswith("E "):
                block.append(line)
        if len(block) == 1:
            return ""
    else:
        block = [line for line in lines if line.startswith("E ")]
    return "\n".join(block)[:MAX_OUTPUT_TAIL_CHARS]


def _attempt_output(payload: Mapping[str, Any], rows: Any) -> tuple[str, str]:
    """``(output tail, failure text)`` of one red run, the text taken from the untrimmed output."""
    tail, text, _names = _attempt_output_named(payload, rows, ())
    return tail, text


def _attempt_output_named(
    payload: Mapping[str, Any], rows: Any, tests: Sequence[str]
) -> tuple[str, str, list[str]]:
    """``(output tail, failure text, named nodes)`` of one red run, from its untrimmed output.

    NF-2026-02914: the nodes are read from that same output (:func:`_output_failures`),
    which never holds a runner reason that echoes the argv (:func:`_echoes_reason`).
    """
    full = _attempt_output_full(payload, rows, MAX_FAILURE_SCAN_CHARS)
    return full[-MAX_OUTPUT_TAIL_CHARS:], _failure_text(full), _output_failures(full, tests)


def _within_selection(names: Iterable[str], tests: Sequence[str]) -> list[str]:
    """``names`` that are a selected entry or lie in a selected entry's file, sorted, capped."""
    owner = accept_neighbour_tests
    selected = set(tests)
    files = {owner._entry_file(test) for test in tests}
    kept = [
        name for name in names
        if isinstance(name, str) and name
        and (name in selected or owner._entry_file(name) in files)
    ]
    return sorted(dict.fromkeys(kept))[:MAX_REPORTED]


def _output_failures(output: str, tests: Sequence[str]) -> list[str]:
    """NF-2026-02914: the selected nodes a run's own output names as red; ``[]`` if none.

    pytest's ``-rfEs`` short summary (``FAILED <node>`` / ``ERROR <node>``, the owner's
    pattern) and each failure block's ``____ <test> ____`` header joined to the first
    traceback location in a selected file (:func:`_traceback_failures`). Only names inside
    the selection count: a stray path in the output never becomes a failing node.
    """
    if not output or not tests:
        return []
    names = [
        match.group(1) for match in accept_neighbour_tests._PYTEST_FAILURE.finditer(output)
    ]
    files = {accept_neighbour_tests._entry_file(test) for test in tests}
    if not names:
        # Only without a short summary: a header-derived id is the weaker source.
        names = _traceback_failures(output, files)
    return _within_selection(names, tests)


def _traceback_failures(output: str, files: set[str]) -> list[str]:
    """Node ids from pytest failure blocks: header title plus its first selected-file location.

    ``____ ERROR collecting <file> ____`` names that file; ``____ TestX.test_y[p] ____``
    followed (before the next header) by ``<file>:<line>:`` with ``<file>`` selected names
    ``<file>::TestX::test_y[p]``. A header without such a location names nothing.
    """
    lines = output.splitlines()
    names: list[str] = []
    for index, line in enumerate(lines):
        if not _TRACEBACK_HEADER.match(line):
            continue
        collecting = _COLLECTION_HEADER.match(line)
        if collecting:
            names.append(collecting.group(1).replace("\\", "/"))
            continue
        title = _PHASE_PREFIX.sub("", line.strip("_").strip())
        base, bracket, param = title.partition("[")
        if not base or " " in base:
            continue
        for follow in lines[index + 1:]:
            if _TRACEBACK_HEADER.match(follow):
                break
            located = _TRACEBACK_LOCATION.match(follow.strip())
            path = located.group(1).replace("\\", "/") if located else ""
            if path in files:
                names.append(f"{path}::{base.replace('.', '::')}{bracket}{param}")
                break
    return names


def _row_texts(row: Mapping[str, Any]) -> list[str]:
    """A runner row's own output: its stdout and stderr tails, else its receipt's tail.

    NF-2026-02692: the AppContainer lane reports a red row's text under
    ``failure_receipt.diagnostic_tail`` while its raw tails may be empty.
    """
    texts = [
        text for text in (row.get("stdout_tail"), row.get("stderr_tail"))
        if isinstance(text, str) and text
    ]
    if not texts:
        receipt = row.get("failure_receipt")
        tail = receipt.get("diagnostic_tail") if isinstance(receipt, Mapping) else None
        if isinstance(tail, str) and tail:
            texts.append(tail)
    return texts


def _echoes_reason(text: str, rows: Any) -> bool:
    """Whether ``text`` is a runner reason echoing its command (``validation_failed:<argv>``).

    NF-2026-02914: such a reason starts with the whole pytest argv, so a tail taken from it
    shows thousands of node ids and none of pytest's output; it is never recorded.
    """
    if text.startswith(_REASON_ECHO_PREFIXES):
        return True
    for row in rows if isinstance(rows, list) else ():
        command = row.get("command") if isinstance(row, Mapping) else None
        if isinstance(command, str) and len(command) >= _ECHO_MIN_CHARS:
            if command[:_ECHO_PROBE_CHARS] in text:
                return True
    return False


def _rows_of(exc: BaseException) -> list[dict[str, Any]] | None:
    """The runner rows of a red run: the exception's ``results``, else the sweep's capture.

    NF-2026-02914: the owner's ``neighbour_tests_failed:`` refusal carries no rows, so
    :func:`_neighbour_execute` attaches what its runner returned under :data:`ROWS_ATTR`.
    """
    for source in (getattr(exc, "results", None), getattr(exc, ROWS_ATTR, None)):
        if isinstance(source, list) and source:
            return [dict(row) for row in source if isinstance(row, Mapping)]
    return None


def _payload(text: str) -> Mapping[str, Any]:
    """The refusal's JSON detail; ``{}`` when it does not parse."""
    try:
        payload = json.loads(text)
    except ValueError:
        return {}
    return payload if isinstance(payload, Mapping) else {}


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _evidence_failures(evidence: Mapping[str, Any]) -> list[str]:
    rerun = evidence.get("neighbour_rerun")
    return _merged(
        evidence.get("failed"),
        rerun.get("nodes") if isinstance(rerun, Mapping) else None,
        _row_failures(evidence.get("validation")),
    )


def _row_failures(rows: Any) -> list[str]:
    """The node ids the owner's digest parser reads from runner rows; ``[]`` if none."""
    if not isinstance(rows, list):
        return []
    mappings = [row for row in rows if isinstance(row, Mapping)]
    if not mappings:
        return []
    try:
        names, _first = accept_neighbour_tests._failed_tests(mappings, MAX_REPORTED)
    except Exception:  # noqa: BLE001 -- an unparsable row names nothing; it never passes
        return []
    return [name for name in names if isinstance(name, str) and name]


def _merged(*sources: Any) -> list[str]:
    ids: list[str] = []
    for source in sources:
        ids.extend(_test_ids(source))
    return sorted(dict.fromkeys(ids))


def _test_ids(rows: Any) -> list[str]:
    if not isinstance(rows, list):
        return []
    ids: list[str] = []
    for row in rows:
        if isinstance(row, Mapping):
            row = row.get("test") or row.get("nodeid") or row.get("node")
        if isinstance(row, str) and row:
            ids.append(row)
    return sorted(dict.fromkeys(ids))


def accept_commit_oid(
    repo: Any, request_id: str, head_before: Any, head: str
) -> tuple[str | None, str]:
    """NF-2026-02854: ``(oid, state)`` of this request's accept commit in ``head_before..head``.

    The accept's own auto-commit carries an exact ``AIWorkHub-Request: <id>`` trailer line
    (:data:`ACCEPT_REQUEST_TRAILER`). ``head`` is the swept HEAD, never the live one, so a
    commit the swept tree did not have is not named. ``committed`` carries the oid;
    ``pending`` means no such commit is in the range (it may not have landed yet);
    ``lookup_failed`` means the lookup could not be answered. HEAD is never substituted.
    """
    base, tip = _oid(head_before), _oid(head)
    if base is None or tip is None or not isinstance(request_id, str) or not request_id:
        return None, ACCEPT_COMMIT_LOOKUP_FAILED
    wanted = ACCEPT_REQUEST_TRAILER + request_id
    try:
        done = _workspace._run(
            [
                "git", "log", "-n", str(ACCEPT_COMMIT_LOOKUP_LIMIT), "--fixed-strings",
                "--grep", wanted, "--format=%H%x1f%B%x1e", f"{base}..{tip}",
            ],
            cwd=Path(repo), timeout=60, phase="post_accept_neighbour_sweep",
        )
    except Exception:  # noqa: BLE001 -- reported as lookup_failed, retried next sweep
        return None, ACCEPT_COMMIT_LOOKUP_FAILED
    if done.returncode != 0:
        return None, ACCEPT_COMMIT_LOOKUP_FAILED
    out = done.stdout
    text = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or "")
    for record in text.split("\x1e"):
        oid, _sep, body = record.strip().partition("\x1f")
        if _oid(oid) is not None and wanted in (line.strip() for line in body.splitlines()):
            return oid, ACCEPT_COMMIT_COMMITTED
    return None, ACCEPT_COMMIT_PENDING


def _caused_by(
    entries: Iterable[Mapping[str, Any]], repo: Any = None, sweep_head: str | None = None
) -> list[dict[str, Any]]:
    """The queued entries as blame rows.

    NF-2026-02854: ``promoted_commit`` is the accept's own commit. An entry still
    ``pending`` its commit is looked up once up to ``sweep_head`` (only when both it and
    ``repo`` are given); found it names that sha, otherwise it names none and
    ``accept_commit_state`` says why (:func:`accept_commit_oid`). The HEAD the accept
    started from stays ``canonical_head_before``.
    """
    rows: list[dict[str, Any]] = []
    for entry in entries:
        if str(entry.get("request_id") or "").startswith(RECHECK_REQUEST_ID):
            rows.extend(dict(row) for row in entry.get("caused_by") or () if isinstance(row, Mapping))
            continue
        request_id = str(entry.get("request_id") or "")
        commit = _oid(entry.get("promoted_commit"))
        state = entry.get("accept_commit_state")
        before = entry.get("canonical_head_before")
        if (
            commit is None and state == ACCEPT_COMMIT_PENDING
            and repo is not None and sweep_head is not None
        ):
            commit, state = accept_commit_oid(repo, request_id, before, sweep_head)
        rows.append({
            "request_id": request_id,
            "task_id": str(entry.get("task_id") or ""),
            "promoted": entry.get("promoted") is True,
            "promoted_commit": commit,
            "accept_commit_state": state,
            "canonical_head_before": before,
            "canonical_head": entry.get("canonical_head"),
            "changed_paths": list(entry.get("changed_paths") or ())[:50],
        })
    unique: dict[str, dict[str, Any]] = {}
    for row in rows:
        unique.setdefault(str(row.get("request_id") or ""), row)
    return list(unique.values())[:MAX_REPORTED]


def _record_accept_commits(
    entries: Sequence[tuple[Path, bytes, Mapping[str, Any]]],
    rows: Iterable[Mapping[str, Any]],
) -> None:
    """NF-2026-02854: store each found accept commit in its still-queued entry, best effort.

    Call after :func:`_drain`, which removes only byte-identical entries. A drained entry
    is gone and is not recreated; a pending or failed lookup writes nothing, so the next
    sweep retries it.
    """
    found = {
        row.get("request_id"): row.get("promoted_commit")
        for row in rows
        if row.get("accept_commit_state") == ACCEPT_COMMIT_COMMITTED
    }
    for path, _raw, entry in entries:
        request_id = entry.get("request_id")
        commit = found.get(request_id)
        if commit is None:
            continue
        try:
            current = json.loads(path.read_bytes())
            if (
                current.get("request_id") != request_id
                or current.get("accept_commit_state") != ACCEPT_COMMIT_PENDING
            ):
                continue
            current.update(promoted_commit=commit, accept_commit_state=ACCEPT_COMMIT_COMMITTED)
            _write_json_replace(path, current)
        except (OSError, ValueError, AttributeError):
            continue


def _drain(entries: Sequence[tuple[Path, bytes, Mapping[str, Any]]]) -> set[str]:
    """Remove exactly the swept entries; one rewritten meanwhile stays for the next pass.

    Returns the request ids whose entry this call removed.
    """
    drained: set[str] = set()
    for path, raw, entry in entries:
        try:
            if path.read_bytes() == raw:
                path.unlink()
                drained.add(str(entry.get("request_id") or ""))
        except OSError:
            continue
    drained.discard("")
    return drained


def _prune_evidence(repo: Any) -> None:
    files = sorted(_evidence_dir(repo).glob("*.json"))
    for stale in files[:-MAX_EVIDENCE_FILES]:
        with contextlib.suppress(OSError):
            stale.unlink()


# --- the auto-accept hold -----------------------------------------------------------


def hold_state(repo: Any) -> dict[str, Any] | None:
    """The hold a red sweep set, else ``None``; an unreadable hold is held (fail closed)."""
    if _switched_off(repo):
        return None
    try:
        raw = hold_path(repo).read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return {"held": True, "reason": f"hold_unreadable:{type(exc).__name__}"}
    try:
        data = json.loads(raw)
    except ValueError:
        return {"held": True, "reason": "hold_unparsed"}
    if not isinstance(data, dict):
        return {"held": True, "reason": "hold_unparsed"}
    return {**data, "held": True}
