"""NF-2026-02548: inventory of raw wall-clock bounds in tests/*.py.

Measured: tests asserting a constant elapsed-time bound failed under 12-16
xdist workers or concurrent accepts and passed alone, and every false red cost
a full accept rerun. A raw constant bound measures host load, not the property:

* where the property is bounded WORK, assert that instead -- a count, or a
  same-process ratio between two input sizes;
* where real time IS the property (a deadline), scale the idle-serial bound by
  ``conftest.wall_clock_scale()`` and mark the test
  ``@pytest.mark.wall_clock_bound``.

The inventory parses every ``tests/*.py`` with stdlib :mod:`ast` for a value
derived from a subtraction involving ``time.perf_counter``, ``time.monotonic``
or ``time.time`` -- their ``_ns`` forms, ``from time import ...`` names and
aliases such as ``clock = __import__("time").perf_counter`` included -- that
an ``assert`` compares (``<``, ``<=``, ``>``, ``>=``) with a numeric constant:
a literal, arithmetic over literals, or a name bound only to one. Such a hit
fails unless its test carries the marker or is listed in ``LEGACY``, the
offenders recorded when this slice landed, so only NEW raw bounds fail. A file
that names a clock and does not parse fails the inventory with its path.
"""

from __future__ import annotations

import ast
import re
import tomllib
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

import conftest

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
MARKER = conftest.WALL_CLOCK_BOUND_MARKER
CLOCK_FUNCTIONS = frozenset(
    {"monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns", "time", "time_ns"}
)
# Calls that pass a number through: round(time.monotonic() - started, 3).
_NUMERIC_WRAPPERS = frozenset({"abs", "float", "int", "max", "min", "round"})
_BOUND_OPERATORS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
_MODULE_UNIT = "<module>"

# The raw bounds that predate this inventory, as sorted 'path::test' ids: only
# these may stay raw. A later card converts each one -- to bounded work, or to
# a marked, calibrated deadline -- and deletes its entry; a NEW raw bound is
# never added here.
LEGACY: tuple[str, ...] = (
    "tests/test_aiworkhub_accept_review_input_hash_guard_b919.py::test_accept_review_git_timeout_is_structured_and_releases_promotion_lock",
    "tests/test_aiworkhub_source_graph_b849.py::test_live_like_noop_refresh_stays_fast_with_hash_and_quality_reuse",
    "tests/test_aiworkhub_source_graph_b849.py::test_python_large_scope_member_analysis_is_bounded",
    "tests/test_aiworkhub_source_graph_daemon_lifecycle_b920.py::test_exited_group_leader_pipe_inheriting_grandchild",
    "tests/test_aiworkhub_source_graph_daemon_lifecycle_b920.py::test_stop_is_bounded_when_group_leader_exits_but_grandchild_survives",
    "tests/test_aiworkhub_source_graph_daemon_lifecycle_b920.py::test_stop_reaps_entire_build_tree_including_pipe_inheriting_grandchild",
    "tests/test_aiworkhub_source_graph_daemon_lifecycle_b920.py::test_stop_reaps_sigterm_ignoring_pipe_inheriting_grandchild",
    "tests/test_aiworkhub_source_graph_daemon_lifecycle_b920.py::test_unchanged_incremental_refresh_reaches_succeeded_terminal_state_quickly",
    "tests/test_aiworkhub_source_graph_powerloss_recovery.py::test_health_bounded_latency_during_writer_activity_and_never_falsely_ready",
    "tests/test_aiworkhub_source_graph_powerloss_recovery.py::test_staged_recovery_hot_journal_under_shared_reader_is_not_locked",
    "tests/test_app_server_mux.py::test_deferred_route_binding_never_delays_initialize_and_attaches_sideband_later",
    "tests/test_app_server_mux_liveness.py::test_silent_client_dropped_within_end_to_end_deadline",
    "tests/test_auto_accept_lane_nf02103.py::test_drain_is_not_blocked_while_the_accept_runs",
    "tests/test_callback_idle_atomic_no_resume_b684_v1.py::test_delivery_never_waits_on_a_slow_thread_resume_the_b683_defect",
    "tests/test_callback_wait_launch_blocked_nf01850.py::test_blocker_appearing_during_wait_wakes_with_launch_blocked",
    "tests/test_callback_watch_readonly_nf01769.py::test_a_state_change_wakes_the_read_only_watch_before_the_timeout",
    "tests/test_callback_watch_readonly_nf01769.py::test_a_watch_that_sees_no_change_times_out_within_the_cap",
    "tests/test_dashboard_reader_probe_nonblocking_nf02324.py::test_drain_starts_without_waiting_and_a_later_drain_publishes_rows",
    "tests/test_dashboard_reader_probe_nonblocking_nf02324.py::test_serve_answers_the_next_request_while_the_probe_child_runs",
    "tests/test_dashboard_snapshot_cost_nf00633.py::test_full_snapshot_reports_an_in_progress_scan_without_sleeping",
    "tests/test_dashboard_snapshot_latency_nf02274.py::test_full_snapshot_never_runs_probes_or_dirty_seed_scan_on_its_thread",
    "tests/test_dashboard_snapshot_latency_nf02274.py::test_nonblocking_get_never_computes_on_the_caller_and_is_single_flight",
    "tests/test_dispose_reproduction_deadline_nf02095.py::test_manager_reproducer_bounds_a_hung_target_resolution",
    "tests/test_dispose_reproduction_deadline_nf02095.py::test_past_the_run_cap_with_abandoned_runs_no_new_run_starts",
    "tests/test_dispose_reproduction_deadline_nf02095.py::test_the_run_cap_counts_awaited_runs_too",
    "tests/test_finalizer_phase_split_nf02479.py::test_materializer_without_progress_is_materialization_stalled",
    "tests/test_host_validation_stage_nf02240.py::test_accept_starts_the_stage_in_the_background_and_returns_pending",
    "tests/test_hub_mail_pairing_nf01818.py::test_resends_stop_once_the_wanted_machine_is_found",
    "tests/test_launch_early_exit_nf01184.py::test_exit_without_finished_finalization_reports_exited_with_a_pointer",
    "tests/test_launch_early_exit_nf01184.py::test_immediate_provider_error_exit_reports_the_finalized_terminal_state",
    "tests/test_launch_early_exit_nf01184.py::test_long_running_child_stays_running_within_the_bounded_window",
    "tests/test_launch_early_exit_nf01184.py::test_zero_window_restores_the_immediate_running_reply",
    "tests/test_manager_loop_backends.py::test_a_result_followed_by_a_lingering_exit_is_one_turn_end",
    "tests/test_manager_loop_backends.py::test_a_result_followed_by_a_stall_ends_the_turn_at_the_exit_grace",
    "tests/test_manager_loop_backends.py::test_close_before_the_first_event_ends_the_turn",
    "tests/test_manager_loop_backends.py::test_close_between_send_and_the_first_iteration_stops_the_turn",
    "tests/test_manager_loop_provisional_result_nf02424.py::test_a_provisional_then_silence_expiry_emits_the_provisional_once",
    "tests/test_manager_loop_provisional_result_nf02424.py::test_an_empty_usage_result_still_ends_at_the_exit_grace",
    "tests/test_needfix_auto_link.py::test_reconcile_over_164_records_is_responsive_and_reports_residue",
    "tests/test_opencode_probe_disk_record_nf02421.py::test_ok_probe_record_is_written_atomically",
    "tests/test_platform_io_blocking_lock.py::test_blocking_lock_gives_up_instead_of_hanging_forever",
    "tests/test_platform_io_blocking_lock.py::test_blocking_lock_waits_for_a_real_cross_process_holder",
    "tests/test_posix_lock_truth.py::test_posix_blocking_lock_times_out_instead_of_waiting_forever",
    "tests/test_promotion_write_failure_nf01198.py::test_transient_sharing_violation_retried_with_bounded_backoff",
    "tests/test_quality_reviewer_candidate_source_graph_b1461.py::test_quality_review_prewarm_distinct_candidates_build_concurrently_without_build_index",
    "tests/test_quality_reviewer_launch_reservation.py::test_blocked_card_read_never_delays_a_disjoint_reservation",
    "tests/test_quality_reviewer_starting_reservation_recovery.py::_assert_nonregular_intent_is_contained",
    "tests/test_reconcile_review_drain_order_nf01730.py::test_gc_included_sweep_duration_at_scale",
    "tests/test_reject_relaunch_bounded_reply_nf02573.py::test_a_launch_outliving_the_bound_replies_dispatching_and_launches_once",
    "tests/test_release_cut_stall_watchdog_nf02312.py::test_a_new_test_directory_resets_the_stall_clock",
    "tests/test_release_cut_stall_watchdog_nf02312.py::test_a_run_that_keeps_touching_its_basetemp_past_the_budget_keeps_its_exit_code",
    "tests/test_release_cut_stall_watchdog_nf02312.py::test_a_writer_a_finished_test_leaked_does_not_hold_the_suite_run_open",
    "tests/test_retry_finalization_nonblocking_nf02099.py::test_a_busy_request_lock_is_refused_at_once_never_waited_on",
    "tests/test_review_lifecycle_read_lease_nf01912.py::test_lifecycle_counts_does_not_wait_for_another_holder",
    "tests/test_review_successor_start_fallback_nf02356.py::test_started_routes_reads_promptly_while_another_writer_holds_the_lock",
    "tests/test_reviewer_prewarm_wedge_nf00027.py::test_saturated_prewarm_slots_fail_the_launch_with_a_named_reason",
    "tests/test_source_graph_cross_file_resolution_nf02061.py::test_resolution_is_bounded_and_equals_former_implementation",
    "tests/test_source_graph_line_offset_nf02126.py::test_line_for_offset_benchmark_20000_calls_under_one_second",
    "tests/test_source_graph_lsp.py::_stalled_large_didopen",
    "tests/test_source_graph_standby_nf02081.py::test_idle_lease_holder_honors_standby_handoff_without_waiting_an_interval",
    "tests/test_source_graph_standby_nf02081.py::test_writer_wait_ends_within_one_slice_on_stop_and_ignores_missing_handoff",
    "tests/test_storage_retention_measurement_completes.py::test_preview_completes_and_produces_real_candidates",
    "tests/test_storage_retention_rework_protection.py::test_preview_is_bounded_on_150_worktrees",
    "tests/test_storage_retention_rework_protection.py::test_quarantine_is_bounded_and_refuses_incomplete_measurement",
    "tests/test_task_liveness_reconciler.py::test_daemon_sigterm_wakes_long_wait_and_standby_takes_over",
    "tests/test_transient_retry_network_gate_timeout.py::test_probe_gives_up_within_its_total_bound_when_resolution_hangs",
    "tests/test_validation_event_liveness_nf02486.py::test_busy_row_with_no_output_dies_at_the_backstop",
    "tests/test_validation_event_liveness_nf02486.py::test_row_that_keeps_printing_past_stall_and_the_old_cap_is_not_killed",
    "tests/test_validation_event_liveness_nf02486.py::test_silent_idle_row_dies_at_the_stall_window_as_hung",
    "tests/test_validation_output_distill.py::test_hostile_input_is_bounded_before_patterns_run",
    "tests/test_validation_sandbox_portability_v7.py::TestMetadataBrokerHandshake::test_timeout_is_bounded_and_observable",
    "tests/test_validation_stall_nf02269.py::test_an_error_after_spawn_kills_the_child_instead_of_blocking",
    "tests/test_validation_stall_nf02269.py::test_cancel_kills_the_running_command_and_raises_cancelled",
    "tests/test_validation_stall_nf02269.py::test_silent_idle_command_is_killed_as_hung",
    "tests/test_windows_appcontainer.py::test_worker_pipe_accept_gives_up_at_its_timeout",
    "tests/test_windows_launch_lock_regression.py::test_launch_reservation_releases_registry_before_expensive_setup",
    "tests/test_windows_launch_lock_regression.py::test_long_request_finalization_does_not_block_launch_registry",
    "tests/test_windows_launch_lock_regression.py::test_long_review_promotion_does_not_block_launch_registry",
    "tests/test_windows_review_git_probe.py::test_acceptance_scope_reads_detached_head_metadata_without_rev_parse",
    "tests/test_windows_review_git_probe.py::test_review_git_timeout_is_structured_bounded_and_reaps_child",
    "tests/test_worker_supervisor.py::test_terminate_child_tree_kill_timeout_falls_back_and_raises",
    "tests/test_worker_workspace.py::test_nonblocking_preflight_coalesces_and_publishes_success",
    "tests/test_worker_workspace.py::test_pytest_validation_seeds_literal_repository_asset_bounds_deep_parent_chain",
    "tests/test_worker_workspace.py::test_pytest_validation_seeds_literal_repository_asset_refuses_impossible_climb",
)


class InventoryError(Exception):
    """A tests file the inventory cannot read or parse: reported, never skipped."""


@dataclass(frozen=True)
class Hit:
    """An ``assert`` comparing an elapsed wall-clock value with a numeric constant."""

    test_id: str
    line: int


def _imports_time(node: ast.AST) -> bool:
    """``__import__("time")``."""

    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "__import__"
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "time"
    )


def _is_numeric_wrapper(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _NUMERIC_WRAPPERS
    )


def _pairs(target: ast.AST, value: ast.AST) -> Iterator[tuple[ast.AST, ast.AST]]:
    """``a, b = x, y`` binds element-wise; anything else binds as a whole."""

    if (
        isinstance(target, (ast.Tuple, ast.List))
        and isinstance(value, (ast.Tuple, ast.List))
        and len(target.elts) == len(value.elts)
    ):
        for sub_target, sub_value in zip(target.elts, value.elts):
            yield from _pairs(sub_target, sub_value)
    else:
        yield target, value


def _bindings(nodes: Iterable[ast.AST]) -> Iterator[tuple[str, ast.AST, bool]]:
    """``(name, value, subtracted)`` for every name bound to an expression."""

    for node in nodes:
        if isinstance(node, ast.AugAssign):
            if isinstance(node.target, ast.Name):
                yield node.target.id, node.value, isinstance(node.op, ast.Sub)
            continue
        if isinstance(node, ast.Assign):
            pairs = [pair for target in node.targets for pair in _pairs(target, node.value)]
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            pairs = list(_pairs(node.target, node.value))
        else:
            continue
        for target, value in pairs:
            if isinstance(target, ast.Name):
                yield target.id, value, False


def _walk_outside_definitions(nodes: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """``ast.walk`` that never enters a function, lambda or class body."""

    pending = list(nodes)
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
        ):
            pending.extend(ast.iter_child_nodes(node))


class _Clocks:
    """File-wide names bound to the ``time`` module or to one of its clocks."""

    def __init__(self, tree: ast.Module) -> None:
        self.modules: set[str] = set()
        self.functions: set[str] = set()
        self.inline = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.modules.update(
                    alias.asname or alias.name for alias in node.names if alias.name == "time"
                )
            elif isinstance(node, ast.ImportFrom) and node.module == "time" and not node.level:
                self.functions.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name in CLOCK_FUNCTIONS
                )
            elif _imports_time(node):
                self.inline = True
        if not self:
            return
        bindings = [(name, value) for name, value, _ in _bindings(ast.walk(tree))]
        grew = True
        while grew:
            grew = False
            for name, value in bindings:
                if name not in self.modules and self.is_module(value):
                    self.modules.add(name)
                    grew = True
                elif name not in self.functions and self.is_function(value):
                    self.functions.add(name)
                    grew = True

    def __bool__(self) -> bool:
        return bool(self.modules or self.functions or self.inline)

    def is_module(self, node: ast.AST) -> bool:
        return (isinstance(node, ast.Name) and node.id in self.modules) or _imports_time(node)

    def is_function(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.functions
        return (
            isinstance(node, ast.Attribute)
            and node.attr in CLOCK_FUNCTIONS
            and self.is_module(node.value)
        )

    def is_call(self, node: ast.AST) -> bool:
        return isinstance(node, ast.Call) and self.is_function(node.func)


class _Taint:
    """Names holding a clock reading (``readings``) or a span between two (``spans``)."""

    def __init__(
        self, clocks: _Clocks, readings: Iterable[str] = (), spans: Iterable[str] = ()
    ) -> None:
        self.clocks = clocks
        self.readings = set(readings)
        self.spans = set(spans)

    def reads_clock(self, node: ast.AST) -> bool:
        """``node`` is a clock reading, or arithmetic over one."""

        pending = [node]
        while pending:
            current = pending.pop()
            if self.clocks.is_call(current):
                return True
            if isinstance(current, ast.Name):
                if current.id in self.readings or current.id in self.spans:
                    return True
            elif isinstance(current, ast.BinOp):
                pending += (current.left, current.right)
            elif isinstance(current, ast.UnaryOp):
                pending.append(current.operand)
            elif _is_numeric_wrapper(current):
                pending.extend(current.args)
        return False

    def is_span(self, node: ast.AST) -> bool:
        """``node`` is elapsed time: derived from a subtraction involving a reading."""

        pending = [node]
        while pending:
            current = pending.pop()
            if isinstance(current, ast.Name):
                if current.id in self.spans:
                    return True
            elif isinstance(current, ast.BinOp):
                if isinstance(current.op, ast.Sub) and (
                    self.reads_clock(current.left) or self.reads_clock(current.right)
                ):
                    return True
                pending += (current.left, current.right)
            elif isinstance(current, ast.UnaryOp):
                pending.append(current.operand)
            elif _is_numeric_wrapper(current):
                pending.extend(current.args)
        return False

    def absorb(self, nodes: Iterable[ast.AST]) -> None:
        bindings = list(_bindings(nodes))
        grew = True
        while grew:
            grew = False
            for name, value, subtracted in bindings:
                if name in self.spans:
                    continue
                if self.is_span(value) or (subtracted and self.reads_clock(value)):
                    self.spans.add(name)
                    grew = True
                elif name not in self.readings and self.reads_clock(value):
                    self.readings.add(name)
                    grew = True


def _numeric(node: ast.AST, constants: frozenset[str]) -> bool:
    """A number literal, arithmetic over them, or a name bound only to one."""

    pending = [node]
    while pending:
        current = pending.pop()
        if isinstance(current, ast.Constant):
            if isinstance(current.value, bool) or not isinstance(current.value, (int, float)):
                return False
        elif isinstance(current, ast.UnaryOp) and isinstance(current.op, (ast.UAdd, ast.USub)):
            pending.append(current.operand)
        elif isinstance(current, ast.BinOp):
            pending += (current.left, current.right)
        elif not (isinstance(current, ast.Name) and current.id in constants):
            return False
    return True


def _scope(nodes: list[ast.AST], inherited: frozenset[str]) -> tuple[set[str], frozenset[str]]:
    """(every name ``nodes`` bind, the numeric constants visible in them).

    A name is a constant when each of its bindings assigns a numeric constant;
    ``inherited`` (module constants) stay visible unless ``nodes`` rebind them.
    """

    stores: Counter[str] = Counter()
    other: set[str] = set()
    candidates: list[tuple[str, ast.AST]] = []
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            stores[node.id] += 1
        elif isinstance(node, ast.arg):
            other.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            other.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            other.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            other.add(node.name)
        elif isinstance(node, ast.Assign):
            candidates.extend(
                (target.id, node.value) for target in node.targets if isinstance(target, ast.Name)
            )
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            candidates.append((node.target.id, node.value))
    bound = set(stores) | other
    known = frozenset(inherited - bound)
    while True:
        counts = Counter(name for name, value in candidates if _numeric(value, known))
        found = {
            name
            for name, count in counts.items()
            if count == stores[name] and name not in other and name not in known
        }
        if not found:
            return bound, known
        known |= found


def _is_marker(node: ast.AST, aliases: frozenset[str]) -> bool:
    """``pytest.mark.wall_clock_bound`` or ``mark.wall_clock_bound``, called or not."""

    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Name):
        return node.id in aliases
    if not (isinstance(node, ast.Attribute) and node.attr == MARKER):
        return False
    owner = node.value
    return (isinstance(owner, ast.Attribute) and owner.attr == "mark") or (
        isinstance(owner, ast.Name) and owner.id == "mark"
    )


def _marks_every_test(body: list[ast.stmt], aliases: frozenset[str]) -> bool:
    """A ``pytestmark`` in ``body`` (a module's or a class's) carries the marker."""

    for statement in body:
        if isinstance(statement, ast.Assign):
            targets, value = statement.targets, statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets, value = [statement.target], statement.value
        else:
            continue
        if not any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in targets):
            continue
        marks = value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
        if any(_is_marker(mark, aliases) for mark in marks):
            return True
    return False


def _child_blocks(statement: ast.stmt) -> Iterator[list[ast.stmt]]:
    """Statement lists nested in a compound statement, where tests may be defined."""

    for field in ("body", "orelse", "finalbody"):
        block = getattr(statement, field, None)
        if isinstance(block, list):
            yield block
    for nested in (*getattr(statement, "handlers", ()), *getattr(statement, "cases", ())):
        yield nested.body


def _definitions(
    body: list[ast.stmt], prefix: str, marked: bool, aliases: frozenset[str]
) -> Iterator[tuple[str, ast.AST, bool]]:
    """``(test id, function, marked)`` for each module-level function and method."""

    for statement in body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield (
                f"{prefix}::{statement.name}",
                statement,
                marked or any(_is_marker(d, aliases) for d in statement.decorator_list),
            )
        elif isinstance(statement, ast.ClassDef):
            yield from _definitions(
                statement.body,
                f"{prefix}::{statement.name}",
                marked
                or any(_is_marker(d, aliases) for d in statement.decorator_list)
                or _marks_every_test(statement.body, aliases),
                aliases,
            )
        else:
            for block in _child_blocks(statement):
                yield from _definitions(block, prefix, marked, aliases)


def _raw_bounds(
    test_id: str, nodes: Iterable[ast.AST], taint: _Taint, constants: frozenset[str]
) -> list[Hit]:
    hits = []
    for node in nodes:
        if not isinstance(node, ast.Assert):
            continue
        for compare in ast.walk(node.test):
            if not isinstance(compare, ast.Compare):
                continue
            operands = [compare.left, *compare.comparators]
            if any(
                isinstance(op, _BOUND_OPERATORS)
                and (
                    (taint.is_span(left) and _numeric(right, constants))
                    or (_numeric(left, constants) and taint.is_span(right))
                )
                for left, op, right in zip(operands, compare.ops, operands[1:])
            ):
                hits.append(Hit(test_id, compare.lineno))
    return hits


def inventory_source(source: str | bytes, relpath: str) -> list[Hit]:
    """The raw wall-clock bounds in one tests file that no marker clears.

    Hits are attributed to the enclosing module-level function or method
    (nested helpers included), as ``relpath::name`` / ``relpath::Class::name``.
    A source that does not parse raises ``InventoryError`` naming ``relpath``.
    """

    try:
        tree = ast.parse(source, filename=relpath)
    except SyntaxError as exc:
        raise InventoryError(f"{relpath}: SyntaxError: {exc.msg} (line {exc.lineno})") from exc
    except ValueError as exc:  # a NUL byte, on interpreters that raise ValueError for it
        raise InventoryError(f"{relpath}: ValueError: {exc}") from exc
    clocks = _Clocks(tree)
    if not clocks:
        return []
    module_nodes = list(_walk_outside_definitions(tree.body))
    aliases = frozenset(
        name for name, value, _ in _bindings(module_nodes) if _is_marker(value, frozenset())
    )
    module_marked = _marks_every_test(tree.body, aliases)
    _, module_constants = _scope(module_nodes, frozenset())
    module_taint = _Taint(clocks)
    module_taint.absorb(module_nodes)
    hits: list[Hit] = []
    if not module_marked:
        hits += _raw_bounds(
            f"{relpath}::{_MODULE_UNIT}", module_nodes, module_taint, module_constants
        )
    for test_id, definition, marked in _definitions(tree.body, relpath, module_marked, aliases):
        if marked:
            continue
        nodes = list(ast.walk(definition))
        bound, constants = _scope(nodes, module_constants)
        taint = _Taint(clocks, module_taint.readings - bound, module_taint.spans - bound)
        taint.absorb(nodes)
        hits += _raw_bounds(test_id, nodes, taint, constants)
    return sorted(hits, key=lambda hit: (hit.line, hit.test_id))


# Every clock _Clocks knows starts from an import of ``time``, so a file without one has no
# bound and is not parsed: 1,590 of the 1,878 tests files, most of this scan's time.
_CLOCK_WORD = re.compile(rb"\b(?:import|from)\b[^\n]*\btime\b|__import__")


def scan_tests(directory: Path, prefix: str = "tests") -> tuple[list[str], list[Hit]]:
    """Inventory every ``*.py`` directly under ``directory``.

    Returns the files scanned and their hits. A file that names a clock and
    cannot be parsed, or any file that cannot be read, fails the whole
    inventory with its path instead of being skipped.
    """

    scanned: list[str] = []
    hits: list[Hit] = []
    failures: list[str] = []
    for path in sorted(directory.glob("*.py")):
        relpath = f"{prefix}/{path.name}"
        try:
            source = path.read_bytes()
            if _CLOCK_WORD.search(source):
                hits += inventory_source(source, relpath)
        except InventoryError as exc:
            failures.append(str(exc))
        except OSError as exc:
            failures.append(f"{relpath}: unreadable: {exc}")
        else:
            scanned.append(relpath)
    if failures:
        raise InventoryError(
            "the wall-clock inventory never skips a tests file it cannot read or parse:\n  "
            + "\n  ".join(failures)
        )
    return scanned, hits


def unlisted(hits: Iterable[Hit], legacy: Iterable[str] = LEGACY) -> list[str]:
    """Sorted ids of the hits the legacy baseline does not excuse."""

    return sorted({hit.test_id for hit in hits} - set(legacy))


def test_every_raw_wall_clock_bound_is_marked_or_legacy():
    assert list(LEGACY) == sorted(set(LEGACY)), "LEGACY must stay sorted and free of duplicates"
    scanned, hits = scan_tests(TESTS_DIR)
    # Not vacuous: the scan really covered the tests tree this file lives in.
    assert {"tests/conftest.py", f"tests/{Path(__file__).name}"} <= set(scanned), scanned
    offenders = unlisted(hits)
    lines: dict[str, list[int]] = {}
    for hit in hits:
        lines.setdefault(hit.test_id, []).append(hit.line)
    assert not offenders, (
        f"{len(offenders)} raw wall-clock bound(s) outside LEGACY. Assert bounded work "
        "instead, or scale the deadline by conftest.wall_clock_scale() and mark the test "
        f"@pytest.mark.{MARKER}. Only a bound that predates this inventory may be "
        "recorded in LEGACY instead (sorted):\n"
        + "\n".join(
            f'    "{test_id}",  # line {", ".join(map(str, lines[test_id]))}'
            for test_id in offenders
        )
    )


_SYNTHETIC = "tests/test_synthetic.py"
_RAW = """\
import time

import pytest


def test_raw_bound():
    started = time.perf_counter()
    sum(range(1000))
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0
"""
_RAW_ID = f"{_SYNTHETIC}::test_raw_bound"


def test_an_unmarked_unlisted_raw_bound_is_reported():
    hits = inventory_source(_RAW, _SYNTHETIC)
    assert hits == [Hit(_RAW_ID, 10)]
    assert unlisted(hits, legacy=()) == [_RAW_ID]
    assert unlisted(hits, legacy=(_RAW_ID,)) == []


_MARKED_CLASS = f"""\
import time

import pytest


@pytest.mark.{MARKER}
class TestBound:
    def test_raw_bound(self):
        started = time.perf_counter()
        elapsed = time.perf_counter() - started
        assert elapsed < 2.0
"""


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            _RAW.replace("def test_raw_bound", f"@pytest.mark.{MARKER}\ndef test_raw_bound"),
            id="decorator",
        ),
        pytest.param(
            _RAW.replace("def test_raw_bound", f"@pytest.mark.{MARKER}()\ndef test_raw_bound"),
            id="called-decorator",
        ),
        pytest.param(_RAW + f"\n\npytestmark = [pytest.mark.{MARKER}]\n", id="module-pytestmark"),
        pytest.param(_MARKED_CLASS, id="class-decorator"),
    ],
)
def test_the_marker_clears_a_raw_bound(source):
    assert inventory_source(source, _SYNTHETIC) == []


_ALIASED = """\
def test_aliased_clock():
    clock = __import__("time").perf_counter
    started = clock()
    sum(range(1000))
    elapsed = clock() - started
    assert elapsed < 2.0
"""
_MONOTONIC = """\
import time


def test_monotonic_bound():
    started = time.monotonic()
    sum(range(1000))
    elapsed = time.monotonic() - started
    assert elapsed < 2.0
"""
_SHAPES = """\
import time as clock_module
from time import monotonic, perf_counter as now

BUDGET = 2.0


def test_from_import_deadline():
    started = monotonic()
    assert monotonic() - started <= 5


def test_constant_on_the_left():
    started = clock_module.time()
    assert BUDGET > clock_module.time() - started


class TestShapes:
    def test_end_minus_start(self):
        start = now()
        end = now()
        assert 0 <= end - start < BUDGET * 2

    def test_nested_helper(self):
        def measure():
            begin = clock_module.monotonic_ns()
            spent_ms = (clock_module.monotonic_ns() - begin) / 1e6
            assert spent_ms >= 1

        measure()
"""


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param(_ALIASED, ["test_aliased_clock"], id="dunder-import-alias"),
        pytest.param(_MONOTONIC, ["test_monotonic_bound"], id="time.monotonic"),
        pytest.param(
            _SHAPES,
            [
                "TestShapes::test_end_minus_start",
                "TestShapes::test_nested_helper",
                "test_constant_on_the_left",
                "test_from_import_deadline",
            ],
            id="from-import-chained-left-constant-nested",
        ),
    ],
)
def test_clock_aliases_and_bound_shapes_are_reported(source, expected):
    hits = inventory_source(source, _SYNTHETIC)
    assert unlisted(hits, legacy=()) == [f"{_SYNTHETIC}::{name}" for name in expected]


_NOT_RAW = """\
import time

from conftest import wall_clock_scale


def test_calibrated_deadline():
    started = time.monotonic()
    assert time.monotonic() - started < 20.0 * wall_clock_scale()


def test_deadline_and_timestamps():
    deadline = time.monotonic() + 5
    assert time.monotonic() < deadline
    assert time.time() > 1_600_000_000
    assert deadline - time.monotonic() != 0


def test_work_ratio(measure):
    small, large = measure(200), measure(2000)
    assert large <= 30 * small
"""


def test_calibrated_deadlines_timestamps_and_work_ratios_are_not_raw_bounds():
    assert inventory_source(_NOT_RAW, _SYNTHETIC) == []


@pytest.mark.parametrize(
    "broken", ["def test_broken(:\n", "x = 1\x00\n"], ids=["syntax", "nul-byte"]
)
def test_an_unparseable_source_fails_with_its_path(broken):
    with pytest.raises(InventoryError, match=r"^tests/test_broken\.py: "):
        inventory_source(broken, "tests/test_broken.py")


def test_an_unparseable_file_fails_the_scan_with_its_path(tmp_path):
    (tmp_path / "test_fine.py").write_text(_RAW, encoding="utf-8")
    (tmp_path / "test_broken.py").write_text("import time\ndef test_broken(:\n", encoding="utf-8")
    with pytest.raises(InventoryError, match=r"tests/test_broken\.py: SyntaxError"):
        scan_tests(tmp_path)


def test_the_scan_reports_every_file_it_parsed(tmp_path):
    (tmp_path / "test_fine.py").write_text(_RAW, encoding="utf-8")
    scanned, hits = scan_tests(tmp_path)
    assert scanned == ["tests/test_fine.py"]
    assert unlisted(hits, legacy=()) == ["tests/test_fine.py::test_raw_bound"]


@pytest.fixture
def unloaded(monkeypatch):
    """No xdist worker count and no override, whatever ran this test."""

    monkeypatch.delenv(conftest.WALL_CLOCK_SCALE_ENV, raising=False)
    monkeypatch.delenv(conftest.XDIST_WORKER_COUNT_ENV, raising=False)
    return monkeypatch


def test_the_scale_is_exactly_one_serially_without_an_override(unloaded):
    assert conftest.wall_clock_scale() == 1.0


def test_the_scale_grows_with_xdist_workers_per_core(unloaded):
    unloaded.setattr(conftest, "observed_cores", lambda: 16)
    scales = []
    for workers in ("1", "14", "16", "32"):
        unloaded.setenv(conftest.XDIST_WORKER_COUNT_ENV, workers)
        scales.append(conftest.wall_clock_scale())
    # 14 workers on 16 cores is `-n auto` there: the measured flake needs relief.
    assert scales == [1.0625, 1.875, 2.0, 3.0]


def test_the_override_wins_and_is_clamped_to_one(unloaded):
    unloaded.setenv(conftest.XDIST_WORKER_COUNT_ENV, "14")
    unloaded.setenv(conftest.WALL_CLOCK_SCALE_ENV, "3")
    assert conftest.wall_clock_scale() == 3.0
    unloaded.setenv(conftest.WALL_CLOCK_SCALE_ENV, "0.5")
    assert conftest.wall_clock_scale() == 1.0


def test_an_empty_override_counts_as_unset(unloaded):
    unloaded.setenv(conftest.WALL_CLOCK_SCALE_ENV, "  ")
    assert conftest.wall_clock_scale() == 1.0


@pytest.mark.parametrize("raw", ["abc", "2x", "nan", "inf", "-inf", "1e999", "0", "-1.5"])
def test_a_malformed_override_raises_instead_of_loosening(unloaded, raw):
    unloaded.setenv(conftest.WALL_CLOCK_SCALE_ENV, raw)
    with pytest.raises(ValueError, match=conftest.WALL_CLOCK_SCALE_ENV):
        conftest.wall_clock_scale()


@pytest.mark.parametrize("raw", ["many", "-1", "2.5"])
def test_a_malformed_xdist_worker_count_raises(unloaded, raw):
    unloaded.setenv(conftest.XDIST_WORKER_COUNT_ENV, raw)
    with pytest.raises(ValueError, match=conftest.XDIST_WORKER_COUNT_ENV):
        conftest.wall_clock_scale()


def _marker_names(lines: Iterable[str]) -> set[str]:
    return {line.split(":", 1)[0].strip() for line in lines}


def test_the_marker_is_registered_for_strict_markers(request, monkeypatch):
    # What --strict-markers consults in this very run.
    assert MARKER in _marker_names(request.config.getini("markers"))
    # pyproject.toml [tool.pytest.ini_options].markers ...
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert MARKER in _marker_names(pyproject["tool"]["pytest"]["ini_options"]["markers"])
    # ... and tests/conftest.py pytest_configure, each on its own.
    registered: list[tuple[str, str]] = []
    config = SimpleNamespace(addinivalue_line=lambda name, line: registered.append((name, line)))
    monkeypatch.setitem(conftest._METRIC_CONFIG, "config", conftest._METRIC_CONFIG.get("config"))
    conftest.pytest_configure(config)
    assert MARKER in _marker_names(line for name, line in registered if name == "markers")
