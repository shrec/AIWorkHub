"""Neighbour-run execution: command, width, rerun and base-red (NF-2026-02756).

Phase 2.2 of the ``accept_neighbour_tests`` split: the code that runs a neighbour
selection once on the combined tree -- the ``python -m pytest`` command and its
xdist width, the stage's host slot, the serial rerun of failed nodes, the
stage budget and the base-red run on canonical HEAD. Behaviour is unchanged:
every body below was moved verbatim from :mod:`aiworkhub.accept_neighbour_tests`.

:mod:`aiworkhub.accept_neighbour_tests` stays the public facade and re-exports
every name defined here, so no caller changes.

Name-resolution rule (shared with :mod:`aiworkhub.neighbour_evidence`): the
facade is the one patch surface. A moved body binds every neighbour-lane name it
reads -- a function, class or constant of the facade or of either split module,
its own module included -- with one function-local ``from .accept_neighbour_tests
import ...`` executed at call time, so ``monkeypatch.setattr(accept_neighbour_tests,
"_run_selection", ...)`` (or ``neighbour_command``, ``_tree_root``,
``base_commit_workspace``) keeps intercepting the call and no test is repointed.
Names owned elsewhere (the standard library, ``host_heavy_slots``,
``finalize_retry_dispatch``, ``worker_workspace``, ``validation_skip_audit``) are
imported from their owner at module load: the same module objects the facade
holds, so patches such as ``host_heavy_slots.hold``, ``_workspace._run`` or
``os.cpu_count`` still apply. Neither split module imports the facade at module
load, so there is no import cycle.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import finalize_retry_dispatch as _finalizer
from . import host_heavy_slots
from . import worker_workspace as _workspace
from .validation_skip_audit import VALIDATION_ENV_SKIPPED
from .worker_workspace import ValidationRunError, WorkspaceError

if TYPE_CHECKING:
    from .accept_neighbour_tests import NeighbourSelection


def neighbour_width(tests: Sequence[str]) -> int:
    """xdist workers for one neighbour run (NF-2026-02069, NF-2026-02434, NF-2026-02489).

    ``max(1, min(distinct test files, elastic_run_cores(cores),
    bounded_xdist_workers()))`` with ``cores`` sampled now. On a busy or
    unmeasured host ``host_heavy_slots.elastic_run_cores`` is one heavy slot's
    core budget (``per_run_cores``), so ``slot_count`` concurrent runs together
    stay within ``cores - per_run_cores``; on an idle host it widens to the cores
    measured idle less a headroom fraction (NF-2026-02617). Host CPU is sampled
    only when the file count and the memory bound both exceed ``per_run_cores``,
    since widening cannot change a smaller result. A run never starts more
    workers than it has files, and the result never exceeds
    ``validation_runner.bounded_xdist_workers()`` for the same host facts, so the
    memory bound of the worker lane applies here too. Width changes only speed:
    which tests run and their verdicts do not depend on it.
    """
    from . import host_heavy_slots
    from .validation_runner import bounded_xdist_workers

    files = {str(test).split("::", 1)[0] for test in tests}
    cores = os.cpu_count() or 1
    ceiling = min(len(files), bounded_xdist_workers())
    budget = host_heavy_slots.per_run_cores(cores)
    if ceiling > budget:
        budget = host_heavy_slots.elastic_run_cores(cores)
    return max(1, min(ceiling, budget))


def _neighbour_config_args(tree: str | os.PathLike[str] | None) -> str:
    """The rootdir/config pin for a run in ``tree`` (NF-2026-01001).

    ``None`` keeps ``NEIGHBOUR_CONFIG_ARGS``. Otherwise the first config file
    present in ``tree`` in pytest's own lookup order is pinned, relative to the
    tree; a tree with none pins only ``--rootdir=.``, never a missing file.
    """
    from .accept_neighbour_tests import _PYTEST_CONFIG_FILES, NEIGHBOUR_CONFIG_ARGS

    if tree is None:
        return NEIGHBOUR_CONFIG_ARGS
    root = Path(tree)
    for name in _PYTEST_CONFIG_FILES:
        if (root / name).is_file():
            return f"--rootdir=. --config-file={name}"
    return "--rootdir=."


def neighbour_command(
    tests: Sequence[str],
    *,
    serial: bool = False,
    tree: str | os.PathLike[str] | None = None,
    record_impact: bool = False,
) -> str:
    """One ``python -m pytest`` over ``tests`` with an explicit ``-n`` width.

    The width is always stated, so the repository's ``-n auto`` addopts never
    decides it; ``serial`` is ``-n 0``. ``-rfEs`` keeps the FAILED/ERROR summary
    lines even when a consumer ``addopts`` sets a narrower ``-r`` (NF-2026-02435)
    and the SKIPPED reasons the lane's env-skip audit reads: a command-line ``-r``
    replaces the lane's ``-rs`` addopts, so it must ask for ``s`` (NF-2026-02598).
    The config pin (:func:`_neighbour_config_args`) ties rootdir and config to
    ``tree``, the tree the command runs in, never an enclosing checkout's
    (NF-2026-01001); candidate, rerun and base pass the same ``tree``.
    ``record_impact`` loads the test-impact recorder (NF-2026-02560), as one
    dash token so no argv parser takes the plugin name for a test path.
    """
    from .accept_neighbour_tests import IMPACT_RECORDER_ARG, _neighbour_config_args, neighbour_width

    width = 0 if serial else neighbour_width(tests)
    plugin = f" {IMPACT_RECORDER_ARG}" if record_impact else ""
    return (
        f"python -m pytest -n {width} -rfEs{plugin} {_neighbour_config_args(tree)} "
        + " ".join(tests)
        + " -q"
    )


def _digest_has_clipped_test(rows: Iterable[Mapping[str, Any]]) -> bool:
    """NF-2026-01166: whether any row's digest carries an item flagged ``test_clipped``."""
    for row in rows:
        digest = row.get("pytest_failure_digest")
        failures = digest.get("failures") if isinstance(digest, Mapping) else None
        if not isinstance(failures, (list, tuple)):
            continue
        if any(isinstance(item, Mapping) and item.get("test_clipped") for item in failures):
            return True
    return False


def _env_skipped_only(rows: Sequence[Mapping[str, Any]]) -> bool:
    """True when every red row is a sandbox env-skip row whose pytest exit was 0.

    NF-2026-02319: an AppContainer-skipped neighbour test rewrites its green row to
    ``returncode`` None (NF-2026-02307), but pytest itself exited 0, so every
    collected non-skipped test passed. A timed-out row, a real non-zero returncode,
    or an env-skip row whose ``pytest_returncode`` is not 0 is never excused.
    """
    red = [row for row in rows if row.get("returncode") != 0 or row.get("timed_out")]
    return bool(red) and all(
        row.get(VALIDATION_ENV_SKIPPED)
        and row.get("pytest_returncode") == 0
        and not row.get("timed_out")
        for row in red
    )


def _attempt(
    run: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    workspace: Any,
    card: Mapping[str, Any],
    command: str,
    route_metadata: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], str, bool]:
    """One run: its rows, its error text, and whether a red result may be re-run.

    Only a plain red run -- returned rows, or a bare ``ValidationRunError``
    carrying them -- is a test verdict; any other refusal is not re-run.
    """
    from .accept_neighbour_tests import neighbour_authority

    try:
        authority = neighbour_authority(card, command)
        return [dict(row) for row in run(workspace, authority, route_metadata)], "", True
    except WorkspaceError as exc:
        rows = [dict(row) for row in getattr(exc, "results", None) or []]
        return rows, str(exc) or type(exc).__name__, type(exc) is ValidationRunError


def _rerun_plan(
    selection: NeighbourSelection, rows: Sequence[Mapping[str, Any]], rerunnable: bool
) -> tuple[list[str], str]:
    """The failed node ids of a red run worth one serial rerun, and why not.

    NF-2026-01037: up to ``MAX_RERUN_NODES`` nodes parse (NF-2026-02740: at most
    ``MAX_FLAKY_RERUN_NODES`` rerun, any more refuse), independent of the
    ``MAX_REPORTED_FAILURES`` reporting cap. Above that reporting cap the parsed
    node count must equal the run's failed+errors totals (a truncated digest or
    tail refuses). A collection ``ERROR tests/x.py`` row is the file's own node.
    NF-2026-02583: a refusal returns ``([], reason)`` with exactly one reason per
    early exit: ``not_rerunnable``, ``no_rows``, ``clipped_node``, ``no_failed_nodes``,
    ``truncated_node``, ``over_max_nodes:<n>``, ``totals_mismatch`` or
    ``node_outside_selection:<node>``; a rerun returns ``(nodes, "")``.
    """
    from .accept_neighbour_tests import (
        MAX_FLAKY_RERUN_NODES,
        MAX_REPORTED_FAILURES,
        MAX_RERUN_NODES,
        _digest_has_clipped_test,
        _failed_tests,
        _node_outside_selection,
        _red_totals,
    )

    if not rerunnable:
        return [], "not_rerunnable"
    if not rows:
        return [], "no_rows"
    # NF-2026-01166: a clipped node id is an identifier pytest cannot find; refuse
    # the whole rerun rather than hand a mangled id to argv.
    if _digest_has_clipped_test(rows):
        return [], "clipped_node"
    nodes, _first = _failed_tests(rows, MAX_RERUN_NODES + 1)
    if not nodes:
        return [], "no_failed_nodes"
    if any(node.endswith("...") for node in nodes):
        return [], "truncated_node"
    if len(nodes) > MAX_RERUN_NODES:
        return [], f"over_max_nodes:{len(nodes)}"
    if len(nodes) > MAX_REPORTED_FAILURES and _red_totals(rows) != len(nodes):
        return [], "totals_mismatch"
    if len(nodes) > MAX_FLAKY_RERUN_NODES:
        return [], f"over_max_nodes:{len(nodes)}"
    outside = _node_outside_selection(nodes, selection.tests)
    if outside:
        return [], f"node_outside_selection:{outside}"
    return nodes, ""


def _rerun_nodes(
    selection: NeighbourSelection, rows: Sequence[Mapping[str, Any]], rerunnable: bool
) -> list[str]:
    """The failed node ids of a red run worth one serial rerun, or ``[]`` to refuse."""
    from .accept_neighbour_tests import _rerun_plan

    return _rerun_plan(selection, rows, rerunnable)[0]


def _stage_budget_spent(now: float, stage_started: float) -> bool:
    """Whether the neighbour stage has used ``NEIGHBOUR_STAGE_BUDGET_SECONDS``.

    NF-2026-02757: the budget is one wall-clock ceiling over the candidate run, the
    flaky rerun and the base-red run. ``now`` is a clock reading the stage already
    took (no extra tick); an unreadable reading counts as spent.
    """
    from .accept_neighbour_tests import NEIGHBOUR_STAGE_BUDGET_SECONDS

    try:
        return float(now) - stage_started >= NEIGHBOUR_STAGE_BUDGET_SECONDS
    except (TypeError, ValueError):
        return True


def _environment_only_failure(rows: Sequence[Mapping[str, Any]], tree: str | None) -> bool:
    """Whether every failed node of a red run is an environment fault.

    NF-2026-02757: the verdict is fail-closed. It needs parsed node ids, one pytest
    red count that equals them (an unparsed failure may be a real one), no clipped
    or truncated id, and every node named by its own summary line as an environment
    cause (scope ``node``): a row-wide guess, a timeout or any unclassified node
    keeps the full rerun and base-red path.
    """
    from .accept_neighbour_tests import (
        MAX_RERUN_NODES,
        _digest_has_clipped_test,
        _environment_suspects,
        _failed_tests,
        _red_totals,
    )

    if any(row.get("timed_out") for row in rows) or _digest_has_clipped_test(rows):
        return False
    nodes, _first = _failed_tests(rows, MAX_RERUN_NODES + 1)
    if not nodes or any(node.endswith("...") for node in nodes):
        return False
    if _red_totals(rows) != len(nodes):
        return False
    suspects, cause, _tail, scope = _environment_suspects(rows, tree)
    return bool(cause) and scope == "node" and set(nodes) <= suspects


def run_neighbour_tests(
    selection: NeighbourSelection,
    card: Mapping[str, Any],
    *,
    finalization_reuse: Mapping[str, Any] | None = None,
    combined_tree: Mapping[str, Any] | None = None,
    request_id: str | None = None,
    candidate_paths: Iterable[Any] | None = None,
    red_resume: Mapping[str, Any] | None = None,
    corrected_paths: Iterable[Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """:func:`_run_selection` holding one host slot for the whole stage.

    NF-2026-02551: the run, its serial rerun and the base-red run each queued for
    a slot of their own (81% of one 6257s neighbour stage was queueing); now they
    share one thread-local hold, and the batches inside take no slot of their
    own, so their rows report ``host_slot_wait_seconds`` 0.0 and time only their
    commands. The stage's single wait still counts in the stage-level
    ``duration_seconds``, as it did when it happened inside the first run.
    NF-2026-02582: given the accept's ``combined_tree``, a green finalization
    record of ``request_id`` whose candidate digests equal ``candidate_paths``'
    in this tree narrows the run to the tests whose inputs changed since
    finalization (:func:`_partial_reuse_plan`); any doubt runs them all and names
    why under ``partial_reuse_declined``. A red subset refuses as usual.
    NF-2026-02607: ``red_resume`` (a finalization replay's prior reuse) narrows the
    run the same way from a prior red record (:func:`_red_resume_plan`) and never
    from a green one. A narrowed run records no impact shard, and a red run's
    exception carries the resume fields under :data:`NEIGHBOUR_RESUME_ATTR`.
    NF-2026-02717: ``corrected_paths`` (an accept's manager correction) lets that
    green record narrow a corrected candidate: the corrected paths count as changed.
    NF-2026-02758: after that plan, an import-derived entry whose input-digest key has
    a green result from any earlier run is dropped (:mod:`neighbour_digest_cache`);
    the evidence then carries ``digest_cache`` and a green run records its keys.
    """
    from . import neighbour_digest_cache as _digest_cache
    from .accept_neighbour_tests import (
        NEIGHBOUR_RESUME_ATTR,
        PARTIAL_REUSE_DECLINED_KEY,
        _partial_evidence,
        _partial_reuse_plan,
        _PartialReuseDeclined,
        _plan_fields,
        _red_resume_plan,
        _run_selection,
    )

    if not selection.tests:
        return selection.evidence()
    plan: dict[str, Any] | None = None
    declined = ""
    if red_resume is not None or combined_tree is not None:
        try:
            if red_resume is not None:
                plan = _red_resume_plan(
                    selection, red_resume, combined_tree,
                    workspace=kwargs.get("workspace"), request_id=request_id,
                    candidate_paths=candidate_paths,
                )
            else:
                plan = _partial_reuse_plan(
                    selection, finalization_reuse, combined_tree or {},
                    workspace=kwargs.get("workspace"), request_id=request_id,
                    candidate_paths=candidate_paths, corrected_paths=corrected_paths,
                )
        except _PartialReuseDeclined as exc:
            declined = str(exc)
    discarded: dict[str, Any] = {}
    if plan is not None and kwargs.pop("record_impact", False):
        # A subset run would record a partial impact shard: none is recorded.
        discarded["impact_recording_discarded"] = "partial_neighbour_run"
    if plan is not None and not plan["rerun"]:
        return {**_partial_evidence(selection, plan, None), **discarded}
    subset = selection if plan is None else replace(selection, tests=tuple(plan["rerun"]))
    # NF-2026-02758: an import-derived entry whose input-digest key already has a green
    # result from any earlier run is not run again; a narrowed run records no impact shard.
    cache = _digest_cache.lookup_green(
        selection, subset.tests, kwargs.get("workspace"), kwargs.get("route_metadata")
    )
    if cache is not None and cache.hits:
        if kwargs.pop("record_impact", False):
            discarded.setdefault("impact_recording_discarded", "partial_neighbour_run")
        cached = set(cache.hits)
        subset = replace(subset, tests=tuple(t for t in subset.tests if t not in cached))
        if not subset.tests:
            reused = (
                _partial_evidence(selection, plan, None) if plan is not None
                else {**selection.evidence(), "duration_seconds": 0.0, "passed": True}
            )
            if plan is None and declined:
                reused[PARTIAL_REUSE_DECLINED_KEY] = declined
            return _digest_cache.with_cached({**reused, **discarded}, selection, cache)
    # NF-2026-02541: a red-resumed stage reruns only the failed nodes, so it waits
    # under the rerun class; every other stage (partial reuse too) stays finalization.
    # The class only rises: inside an accept it is the accept class either way.
    stage_class = (
        host_heavy_slots.RERUN if plan is not None and red_resume is not None
        else host_heavy_slots.FINALIZATION
    )
    # NF-2026-02604: a finalizer publishes that it queues for a host slot (and, via
    # on_wait, that every slot was held), then that it runs; no-ops off a finalizer,
    # where hold is called exactly as before.
    on_wait = _finalizer.slot_wait_stage_callback()
    hold_kwargs: dict[str, Any] = {} if on_wait is None else {"on_wait": on_wait}
    _finalizer.note_stage(_finalizer.FINALIZER_STAGE_NEIGHBOURS_WAITING_SLOT)
    # NF-2026-03014: an accept's phase map splits this stage's host-slot wait from
    # its run, so neither hides inside the phase that wraps the stage; both are
    # no-ops with no accept recorder bound.
    from .process_launcher_accept_review import accept_phase, accept_phase_credit

    queued_at = time.monotonic()
    try:
        with host_heavy_slots.slot_priority(stage_class), host_heavy_slots.hold(
            _workspace.MAX_VALIDATION_SECONDS, **hold_kwargs
        ) as slot_wait:
            accept_phase_credit("neighbour_slot_wait", time.monotonic() - queued_at)
            _finalizer.note_stage(
                _finalizer.FINALIZER_STAGE_NEIGHBOURS_RUNNING,
                len(subset.tests),
                slot_wait_seconds=0.0 if slot_wait is None else slot_wait["waited_seconds"],
            )
            with accept_phase("neighbour_run"):
                evidence = _run_selection(subset, card, **kwargs)
    except Exception as exc:
        note = (
            _plan_fields(plan) if plan is not None
            else {PARTIAL_REUSE_DECLINED_KEY: declined} if declined else {}
        )
        if note:
            try:
                setattr(exc, NEIGHBOUR_RESUME_ATTR, note)
            except AttributeError:  # an exception without a __dict__ keeps its text
                pass
        raise
    finally:
        _finalizer.note_stage("")
    if slot_wait is not None and "duration_seconds" in evidence:
        evidence["duration_seconds"] = round(
            evidence["duration_seconds"] + slot_wait["waited_seconds"], 3
        )
    if plan is not None:
        # A red subset raised inside _run_selection; one that returned is green --
        # the rule run_finalization_neighbours stamps ``passed`` by, too.
        evidence["passed"] = True
    if cache is not None:
        # NF-2026-02758: a returned run records the key of every entry it proved green.
        _digest_cache.record_green(cache, evidence, subset.tests)
    if plan is not None:
        result = {**_partial_evidence(selection, plan, evidence), **discarded}
        return result if cache is None else _digest_cache.with_cached(result, selection, cache)
    if declined:
        evidence[PARTIAL_REUSE_DECLINED_KEY] = declined
    if cache is None:
        return evidence
    return _digest_cache.with_cached({**evidence, **discarded}, selection, cache)


def _run_selection(
    selection: NeighbourSelection,
    card: Mapping[str, Any],
    *,
    run: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    workspace: Any,
    route_metadata: Mapping[str, Any],
    clock: Callable[[], float] = time.monotonic,
    base_workspace: Callable[[Any, Mapping[str, Any]], AbstractContextManager[Any]] | None = None,
    record_impact: bool = False,
) -> dict[str, Any]:
    """Run the selection through ``run`` and return its evidence.

    ``run`` is the accept's own declared-validation runner, called as
    ``run(workspace, authority, route_metadata)``. A failing, erroring or
    evidence-free run raises ``WorkspaceError("neighbour_tests_failed:" + json)``
    naming the selected and failed tests, so the card stays in review.
    NF-2026-02070: a red run whose failed node ids parse (at most
    ``MAX_FLAKY_RERUN_NODES``, NF-2026-01037/02740) re-runs only those nodes once,
    serially; an all-green rerun is recorded as ``neighbour_flaky_rerun`` and does
    not refuse. NF-2026-02101: nodes still red after that rerun (at most
    ``MAX_BASE_RED_NODES``) run once more on
    a full checkout of canonical HEAD as it is now (``base_workspace``, default
    :func:`base_commit_workspace`); when every one of them fails there too the
    failure is not the candidate's and is recorded as ``base_red`` instead of
    refusing. A base that cannot be built or judged refuses as before.
    NF-2026-02946: a red set the rerun planner declines as ``not_rerunnable`` but whose
    every red node parses goes straight to the same base-red run; the refusal names its
    early exit, then ``;`` and the base-red reason (``base_green:<nodes>`` and so on).
    NF-2026-02868: a spent stage budget (NF-2026-02757) no longer skips the serial rerun:
    at most ``MAX_FLAKY_RERUN_NODES`` nodes rerun once with ``-n 0`` before base-red, and
    a refusal after that still names the budget and defers the still-red nodes.
    NF-2026-02560: ``record_impact`` loads the test-impact recorder in the first
    candidate attempt only; a green one sets ``impact_recorded``. Any other result
    may be the recorder's doing: a red set the serial node rerun re-decides goes
    straight to that rerun, which runs without the recorder (NF-2026-02740);
    anything else runs the plain command once more, which decides everything above
    exactly as without the recorder (``impact_recording_discarded``).
    """
    from .accept_neighbour_tests import (
        ENV_SKIPPED_KEY,
        ENVIRONMENT_FAILURE_NOT_RERUN,
        IMPACT_RECORDED_KEY,
        NEIGHBOUR_STAGE_BUDGET_EXHAUSTED,
        RERUN_NOT_ATTEMPTED,
        _attempt,
        _base_red,
        _env_skipped_only,
        _environment_only_failure,
        _red,
        _red_totals,
        _refusal,
        _rerun_nodes,
        _rerun_plan,
        _stage_budget_spent,
        _tree_root,
        _with_unexecuted,
        base_commit_workspace,
        neighbour_command,
    )

    evidence = selection.evidence()
    if not selection.tests:
        return evidence
    # NF-2026-01001: candidate, rerun and base all pin the candidate tree's config.
    tree = _tree_root(workspace)
    recorded = {"record_impact": True} if record_impact else {}
    command = neighbour_command(selection.tests, tree=tree, **recorded)
    evidence["command"] = command
    started = stage_started = clock()  # NF-2026-02757: the stage budget runs from here
    rows, error, rerunnable = _attempt(run, workspace, card, command, route_metadata)
    if (
        not record_impact
        and rows
        and rerunnable
        and _red(rows)
        and _environment_only_failure(rows, tree)
    ):
        # NF-2026-02757: every failed node is an environment fault, which a rerun or a
        # base-red run cannot change: the candidate command ran exactly once. A
        # recorder-loaded run may be the recorder's doing (NF-2026-02560/02740) and
        # keeps its recorder-free rerun below.
        raise _refusal(
            selection.tests, rows, error, base_red_refused=ENVIRONMENT_FAILURE_NOT_RERUN,
            tree=tree,
        )
    if record_impact:
        if rows and not error and not _red(rows):
            evidence[IMPACT_RECORDED_KEY] = True
        elif not (rows and rerunnable and _env_skipped_only(rows)):
            evidence["impact_recording_discarded"] = "recorded_run_not_green"
            # NF-2026-02740: a red set the serial node rerun below re-decides (that rerun
            # never loads the recorder) is not first rerun in full; only a run without
            # one may be the recorder's doing, and only that reruns plain.
            if not _rerun_plan(selection, rows, rerunnable and _red(rows))[0]:
                command = neighbour_command(selection.tests, tree=tree)
                evidence["command"] = command
                rows, error, rerunnable = _attempt(run, workspace, card, command, route_metadata)
    candidate_ended = clock()  # one reading serves the duration and the budget check
    evidence["duration_seconds"] = round(max(0.0, candidate_ended - started), 3)
    if rows and not error and not _red(rows):
        evidence["validation"] = rows
        return _with_unexecuted(evidence, selection, rows, tree)  # NF-2026-01130
    if rows and rerunnable and _env_skipped_only(rows):
        # NF-2026-02319: an env-skipped green row is evidence, not a refusal.
        evidence["validation"] = rows
        evidence[ENV_SKIPPED_KEY] = [
            dict(item) for row in rows for item in row.get("env_skipped_tests") or ()
        ]
        return _with_unexecuted(evidence, selection, rows, tree)
    nodes, no_rerun_reason = _rerun_plan(selection, rows, rerunnable and _red(rows))
    early_exit = ""
    if not nodes:
        # NF-2026-02558: the base_red rule never ran -- say so instead of nothing.
        # NF-2026-02583: and say which early exit of the rerun planner fired.
        # NF-2026-02946: a red run that is not a plain verdict but whose every red node
        # parses (a structurally valid set, no timeout, pytest's red count equal to it)
        # still goes to base-red once; anything less refuses as before (fail closed).
        if rows and _red(rows) and not any(row.get("timed_out") for row in rows):
            nodes = _rerun_plan(selection, rows, True)[0]
        if not nodes or _red_totals(rows) != len(nodes):
            raise _refusal(
                selection.tests,
                rows,
                error,
                base_red_refused=RERUN_NOT_ATTEMPTED + no_rerun_reason,
                tree=tree,
            )
        early_exit = RERUN_NOT_ATTEMPTED + no_rerun_reason
    # NF-2026-02868: a spent stage budget (NF-2026-02757) no longer skips the serial rerun:
    # ``nodes`` is at most MAX_FLAKY_RERUN_NODES here (the planner refuses more), so the
    # bounded ``-n 0`` rerun below runs first and only a still-red set reaches base-red.
    if early_exit:
        # NF-2026-02946: the base-red comparison still runs once for the failed nodes
        # (bounded by MAX_BASE_RED_NODES and the base run's own timeout): all red on
        # canonical HEAD is base_red; any node green there stays charged and is named.
        with host_heavy_slots.slot_priority(host_heavy_slots.RERUN):
            base_red, refused = _base_red(
                nodes, card, run=run, workspace=workspace, route_metadata=route_metadata,
                clock=clock, base_workspace=base_workspace or base_commit_workspace,
            )
        if not base_red:
            budget = early_exit == NEIGHBOUR_STAGE_BUDGET_EXHAUSTED
            raise _refusal(
                selection.tests, rows, error, base_red_refused=f"{early_exit};{refused}",
                tree=tree, deferred=nodes if budget else (),
            )
        evidence["validation"] = rows
        evidence["base_red"] = base_red
        return evidence
    rerun_command = neighbour_command(nodes, serial=True, tree=tree)
    started = clock()
    # NF-2026-02541: a few failed nodes outrank whole finalization suites for a slot.
    with host_heavy_slots.slot_priority(host_heavy_slots.RERUN):
        rerun_rows, rerun_error, rerun_verdict = _attempt(
            run, workspace, card, rerun_command, route_metadata
        )
    rerun_ended = clock()  # one reading serves the duration and the budget check
    rerun = {
        "nodes": nodes,
        "command": rerun_command,
        "duration_seconds": round(max(0.0, rerun_ended - started), 3),
        "validation": rerun_rows,
    }
    evidence["validation"] = rows
    if not rerun_error and rerun_rows and not _red(rerun_rows):
        evidence["neighbour_flaky_rerun"] = rerun
        return _with_unexecuted(evidence, selection, rows, tree)
    still_red = _rerun_nodes(selection, rerun_rows, rerun_verdict and _red(rerun_rows))
    # NF-2026-02757/02946: a spent stage budget no longer skips base-red -- the base run
    # is bounded by MAX_BASE_RED_NODES and its own timeout; a refusal still names the
    # budget and the still-red nodes as deferred.
    budget_spent = bool(still_red) and _stage_budget_spent(rerun_ended, stage_started)
    if still_red:
        with host_heavy_slots.slot_priority(host_heavy_slots.RERUN):
            base_red, refused = _base_red(
                still_red, card, run=run, workspace=workspace, route_metadata=route_metadata,
                clock=clock, base_workspace=base_workspace or base_commit_workspace,
            )
    else:
        base_red, refused = None, "rerun_not_a_parseable_test_verdict"
    if not base_red:
        raise _refusal(
            selection.tests, rerun_rows, rerun_error, default_failed=nodes,
            base_red_refused=(
                f"{NEIGHBOUR_STAGE_BUDGET_EXHAUSTED};{refused}" if budget_spent else refused
            ),
            tree=_tree_root(workspace), deferred=still_red if budget_spent else (),
        )
    evidence["neighbour_rerun"] = rerun
    evidence["base_red"] = base_red
    return evidence


def _base_red(
    nodes: Sequence[str],
    card: Mapping[str, Any],
    *,
    run: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    workspace: Any,
    route_metadata: Mapping[str, Any],
    clock: Callable[[], float],
    base_workspace: Callable[[Any, Mapping[str, Any]], AbstractContextManager[Any]],
) -> tuple[dict[str, Any] | None, str]:
    """The base-commit record when every one of ``nodes`` fails there too.

    Unknown is never base_red: an unbuildable base, a refusal that is not a
    plain test verdict, or a node that passes or goes unreported all yield
    ``(None, reason)``, and the reason names which of those it was so the
    refusal states its cause instead of swallowing it.
    """
    from .accept_neighbour_tests import (
        MAX_BASE_RED_NODES,
        MAX_RERUN_NODES,
        _attempt,
        _failed_tests,
        _red,
        _tree_root,
        neighbour_command,
    )

    if len(nodes) > MAX_BASE_RED_NODES:
        # NF-2026-02740: the base run checks out and expands a full canonical tree under
        # the stage's heavy slot; past a handful of still-red nodes the candidate is
        # refused instead of proven node by node.
        return None, f"over_max_base_red_nodes:{len(nodes)}"
    # The candidate tree's pin, so the base command is byte-identical to the rerun's.
    command = neighbour_command(nodes, serial=True, tree=_tree_root(workspace))
    # NF-2026-02604: a PROCESSING card says it is rerunning on the base (no-op off a finalizer).
    _finalizer.note_stage(_finalizer.FINALIZER_STAGE_BASE_RED_RERUN, len(nodes))
    try:
        with ExitStack() as stack:
            # Neighbour refactor Phase 0.4: the base tree is built (disk IO, no tests)
            # with the stage's heavy slot given back; it is queued for before the run.
            with host_heavy_slots.released(_workspace.MAX_VALIDATION_SECONDS):
                base = stack.enter_context(base_workspace(workspace, card))
            # Timed once the base exists: an unbuildable base reads no clock.
            started = clock()
            rows, error, verdict = _attempt(run, base, card, command, route_metadata)
            seconds = round(max(0.0, clock() - started), 3)
    except Exception as exc:  # an unbuildable base is unknown, and unknown never excuses a failure
        return None, f"base_unavailable:{type(exc).__name__}:{exc}"
    finally:
        _finalizer.note_stage("")  # the base rerun is over: its stage must not outlive it
    if not verdict:
        return None, f"base_not_a_test_verdict:{error or 'no_rows'}"
    failed, _first = _failed_tests(rows, MAX_RERUN_NODES + 1)
    green = [node for node in nodes if node not in failed] if _red(rows) else list(nodes)
    if green:
        return None, "base_green:" + ",".join(green)
    return {
        "nodes": list(nodes),
        # The commit the base run actually checked out: canonical HEAD at this run.
        "base_oid": getattr(base, "base_oid", None),
        "base_source": "canonical_head",
        "command": command,
        "duration_seconds": seconds,
        "validation": rows,
    }, ""
