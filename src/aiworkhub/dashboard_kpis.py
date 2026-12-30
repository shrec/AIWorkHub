"""Truthful, bounded KPI aggregation for the repository dashboard.

The dashboard process feed is intentionally bounded.  These helpers therefore
describe worker terminal outcomes observed in that window; they never promote
``review_ready`` into a manager acceptance claim and never infer token savings.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, Mapping

from . import context_economics, friction_rollup


# Single source of truth for terminal states: this deterministic per-day
# rendering order. Every entry is emitted daily (count 0 if unobserved) so
# the Webview never has to collapse an unlisted terminal state into an
# "Other" bucket. TERMINAL_STATES is derived from this tuple below rather
# than re-enumerated, so a state can never count toward the terminal
# aggregate while silently missing from daily_rows[*]["states"].
DAILY_STATE_ORDER = (
    "review_ready",
    "accepted",
    "validation_failed",
    "worker_failed",
    "launch_failed",
    "timed_out",
    "cancelled",
    "scope_rejected",
    "rejected",
    "blocked",
    "exited",
)
if len(DAILY_STATE_ORDER) != len(set(DAILY_STATE_ORDER)):
    raise AssertionError(
        "DAILY_STATE_ORDER contains a duplicate state; fix the tuple above"
    )

# ``accepted`` and ``rejected`` are terminal: a run that was accepted (clean
# candidates are auto-accepted) or returned by review is a finished run and
# stays in every denominator. Only PASSED_REVIEW_STATES are successes;
# ``rejected`` is neither a success nor a validation failure.
TERMINAL_STATES = frozenset(DAILY_STATE_ORDER)
PASSED_REVIEW_STATES = frozenset({"review_ready", "accepted"})
if not PASSED_REVIEW_STATES <= TERMINAL_STATES:
    raise AssertionError("PASSED_REVIEW_STATES must be terminal states")
NON_GREEN_STATES = TERMINAL_STATES - PASSED_REVIEW_STATES
QUALITY_REVIEW_TOPIC = "quality_review"
MAX_DAILY_BUCKETS = 30


def _count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _rate(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(100.0 * numerator / denominator, 1)


def _date_bucket(row: Mapping[str, Any]) -> str | None:
    raw = row.get("finished_at") or row.get("timestamp") or row.get("started_at")
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.date().isoformat()


def _latest_task_runs(process_report: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    latest: dict[str, Mapping[str, Any]] = {}
    anonymous: list[Mapping[str, Any]] = []
    for row in process_report.get("processes") or []:
        if not isinstance(row, Mapping):
            continue
        task_id = str(row.get("task_id") or "").strip()
        if task_id:
            if task_id not in latest:
                latest[task_id] = row
        else:
            anonymous.append(row)
    return [*latest.values(), *anonymous]


def _semantic_edit_telemetry(runs: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate path-free semantic-edit receipts without inferring tokens."""

    fields = (
        "file_count",
        "range_count",
        "file_bytes",
        "old_region_bytes",
        "replacement_bytes",
        "model_reemitted_old_bytes",
    )
    totals: dict[str, Any] = {
        "schema_id": "aiworkhub.semantic_edit.telemetry.v1",
        "bounded_runs": len(runs),
        "evidence_observed_runs": 0,
        "evidence_unobserved_runs": 0,
        **{field: 0 for field in fields},
        "replacement_to_file_byte_rate": None,
        "structural_bytes_not_reemitted": 0,
        "structural_byte_ratio": None,
        "measurement_label": (
            "authenticated_semantic_edit_byte_receipts_not_token_or_cost_savings"
        ),
        "token_savings_available": False,
        "cost_savings_available": False,
    }
    for row in runs:
        infra = row.get("ai_infra_context")
        evidence = infra.get("semantic_edit") if isinstance(infra, Mapping) else None
        if not isinstance(evidence, Mapping) or not evidence.get("observed"):
            totals["evidence_unobserved_runs"] += 1
            continue
        if str(evidence.get("schema_id") or "") != (
            "aiworkhub.semantic_edit_runtime_evidence.v1"
        ):
            totals["evidence_unobserved_runs"] += 1
            continue
        totals["evidence_observed_runs"] += 1
        for field in fields:
            totals[field] += _count(evidence.get(field))

    file_bytes = totals["file_bytes"]
    replacement_bytes = totals["replacement_bytes"]
    if file_bytes > 0:
        totals["replacement_to_file_byte_rate"] = round(
            100.0 * replacement_bytes / file_bytes,
            2,
        )
        totals["structural_bytes_not_reemitted"] = max(
            0, file_bytes - replacement_bytes
        )
    if replacement_bytes > 0:
        totals["structural_byte_ratio"] = round(file_bytes / replacement_bytes, 2)
    return totals


def _semantic_edit_coverage_kpi(runs: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Fleet answer to "is semantic edit mandatory, and does everyone use it?".

    Per adapter: attempts, mean coverage, raw-only paths, undeclared raw-only
    paths.  Every number is a count of PATHS or a ratio of BYTES of changed
    files -- never a token or cost claim.

    An attempt whose ledger could not be verified, that changed nothing, or
    whose receipts predate the path identifier counts as UNMEASURED under a
    named reason.  It is never folded into the mean as 0% coverage, because an
    adapter that reports nothing and an adapter that used nothing are different
    facts and this panel exists to keep them apart.

    Nothing here gates anything: no acceptance, promotion or ratchet path reads
    this projection.
    """

    totals: dict[str, Any] = {
        "schema_id": "aiworkhub.semantic_edit_coverage.kpi.v1",
        "bounded_runs": len(runs),
        "measured_runs": 0,
        "unmeasured_runs": 0,
        "unmeasured_reasons": {},
        "semantic_only_attempts": 0,
        "raw_only_attempts": 0,
        "mixed_attempts": 0,
        "changed_paths": 0,
        "range_count": 0,
        "paths_with_apply": 0,
        "paths_raw_only": 0,
        "paths_new_file": 0,
        "undeclared_raw_only": 0,
        "declared_exceptions": 0,
        "derived_exceptions": 0,
        "bytes_changed": 0,
        "bytes_via_apply": 0,
        "byte_coverage_rate": None,
        "mean_attempt_coverage": None,
        "adapters": [],
        "measurement_label": (
            "authenticated_apply_receipts_joined_to_changed_paths_"
            "byte_ratio_not_token_or_cost_savings"
        ),
        "token_savings_available": False,
        "cost_savings_available": False,
        "measurement_only": True,
    }
    per_adapter: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "attempts": 0,
            "measured_attempts": 0,
            "unmeasured_attempts": 0,
            "unmeasured_reasons": {},
            "semantic_only_attempts": 0,
            "raw_only_attempts": 0,
            "mixed_attempts": 0,
            "changed_paths": 0,
            "range_count": 0,
            "paths_with_apply": 0,
            "paths_raw_only": 0,
            "undeclared_raw_only": 0,
            "bytes_changed": 0,
            "bytes_via_apply": 0,
            "_ratios": [],
        }
    )
    ratios: list[float] = []
    for row in runs:
        adapter = str(row.get("adapter_id") or "unknown")[:120]
        bucket = per_adapter[adapter]
        bucket["attempts"] += 1
        infra = row.get("ai_infra_context")
        record = (
            infra.get("semantic_edit_coverage") if isinstance(infra, Mapping) else None
        )
        if not isinstance(record, Mapping) or not record:
            reason = "semantic_edit_coverage_missing"
            totals["unmeasured_runs"] += 1
            bucket["unmeasured_attempts"] += 1
            totals["unmeasured_reasons"][reason] = (
                _count(totals["unmeasured_reasons"].get(reason)) + 1
            )
            bucket["unmeasured_reasons"][reason] = (
                _count(bucket["unmeasured_reasons"].get(reason)) + 1
            )
            continue
        if not record.get("measured"):
            totals["unmeasured_runs"] += 1
            bucket["unmeasured_attempts"] += 1
            reason = str(record.get("unmeasured_reason") or "unnamed")[:120]
            bucket["unmeasured_reasons"][reason] = (
                _count(bucket["unmeasured_reasons"].get(reason)) + 1
            )
            totals["unmeasured_reasons"][reason] = (
                _count(totals["unmeasured_reasons"].get(reason)) + 1
            )
            continue
        totals["measured_runs"] += 1
        bucket["measured_attempts"] += 1
        for key in (
            "changed_paths_count", "paths_with_apply", "paths_raw_only_count",
            "paths_new_file", "undeclared_raw_only_count",
            "declared_exception_count", "derived_exception_count",
            "bytes_changed", "bytes_via_apply",
        ):
            value = _count(record.get(key))
            totals_key = {
                "changed_paths_count": "changed_paths",
                "paths_raw_only_count": "paths_raw_only",
                "undeclared_raw_only_count": "undeclared_raw_only",
                "declared_exception_count": "declared_exceptions",
                "derived_exception_count": "derived_exceptions",
            }.get(key, key)
            totals[totals_key] += value
            if totals_key in bucket:
                bucket[totals_key] += value
        ranges = _count(record.get("range_count"))
        if not ranges:
            telemetry = (
                infra.get("semantic_edit") if isinstance(infra, Mapping) else None
            )
            if isinstance(telemetry, Mapping):
                ranges = _count(telemetry.get("range_count"))
        totals["range_count"] += ranges
        bucket["range_count"] += ranges
        with_apply = _count(record.get("paths_with_apply"))
        raw_only = _count(record.get("paths_raw_only_count"))
        if with_apply and not raw_only:
            totals["semantic_only_attempts"] += 1
            bucket["semantic_only_attempts"] += 1
        elif raw_only and not with_apply:
            totals["raw_only_attempts"] += 1
            bucket["raw_only_attempts"] += 1
        elif raw_only and with_apply:
            totals["mixed_attempts"] += 1
            bucket["mixed_attempts"] += 1
        ratio = record.get("coverage_ratio")
        if isinstance(ratio, (int, float)) and not isinstance(ratio, bool):
            ratios.append(float(ratio))
            bucket["_ratios"].append(float(ratio))

    if totals["bytes_changed"] > 0:
        totals["byte_coverage_rate"] = round(
            100.0 * totals["bytes_via_apply"] / totals["bytes_changed"], 1
        )
    if ratios:
        totals["mean_attempt_coverage"] = round(
            100.0 * sum(ratios) / len(ratios), 1
        )
    adapter_rows = []
    for name, values in per_adapter.items():
        adapter_ratios = values.pop("_ratios")
        row_out = {"name": name, **values}
        row_out["mean_attempt_coverage"] = (
            round(100.0 * sum(adapter_ratios) / len(adapter_ratios), 1)
            if adapter_ratios else None
        )
        row_out["byte_coverage_rate"] = _rate(
            values["bytes_via_apply"], values["bytes_changed"]
        )
        adapter_rows.append(row_out)
    adapter_rows.sort(key=lambda item: (-item["attempts"], item["name"].lower()))
    totals["adapters"] = adapter_rows
    return totals


def _friction_rollup_kpi(runs: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Expose the pure friction rollup over terminal/decided runs as one block.

    Runs without verified ``ai_infra_context.friction`` telemetry are passed
    through as unmeasured; the rollup excludes and counts them.
    """
    decided_states = TERMINAL_STATES
    attempts = []
    for row in runs:
        state = str(row.get("state") or "")
        if state not in decided_states:
            continue
        infra = row.get("ai_infra_context")
        attempts.append(
            {
                "task_id": row.get("task_id"),
                "adapter_id": row.get("adapter_id"),
                "state": state,
                "allowed_writes": row.get("allowed_writes"),
                "friction": (
                    infra.get("friction") if isinstance(infra, Mapping) else None
                ),
            }
        )
    return friction_rollup.rollup(attempts)


def build_kpi_snapshot(
    *,
    process_report: Mapping[str, Any],
    source_graph: Mapping[str, Any],
    project_context: Mapping[str, Any],
    callback_health: Mapping[str, Any],
    cost_totals: Mapping[str, Any],
    process_limit: int,
    manager_decision_totals: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return bounded charts and denominators from canonical snapshot inputs."""
    runs = _latest_task_runs(process_report)
    outcome_counts = Counter(
        str(row.get("state") or "unknown") for row in runs
    )
    if manager_decision_totals is None:
        accepted = outcome_counts["accepted"]
        rejected = outcome_counts["rejected"]
        decision_authority = "bounded_process_projection"
    else:
        accepted = _count(manager_decision_totals.get("accepted"))
        rejected = _count(manager_decision_totals.get("rejected"))
        decision_authority = "canonical_task_event_ledger"
    manager_decisions = accepted + rejected
    terminal_runs = sum(outcome_counts[state] for state in TERMINAL_STATES)
    review_ready = sum(outcome_counts[state] for state in PASSED_REVIEW_STATES)
    validation_failed = outcome_counts["validation_failed"]
    non_green = sum(outcome_counts[state] for state in NON_GREEN_STATES)

    reviewer_receipt = sum(
        1 for row in runs
        if str(row.get("state") or "") in PASSED_REVIEW_STATES
        and str(row.get("topic") or "") == QUALITY_REVIEW_TOPIC
    )
    actionable_review_ready = max(0, review_ready - reviewer_receipt)
    # Worker-run population: every run whose topic is not the reviewer's own
    # quality review. Worker-output rates are divided by this population, and
    # the numerators above are counted over the same runs.
    actionable_runs = [
        row for row in runs
        if str(row.get("topic") or "") != QUALITY_REVIEW_TOPIC
    ]
    actionable_terminal = sum(
        1 for row in actionable_runs
        if str(row.get("state") or "") in TERMINAL_STATES
    )
    actionable_validation_failed = sum(
        1 for row in actionable_runs
        if str(row.get("state") or "") == "validation_failed"
    )

    daily: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "runs": 0,
            "terminal": 0,
            "review_ready": 0,
            "actionable_review_ready": 0,
            "reviewer_receipt": 0,
            "validation_failed": 0,
            "other_non_green": 0,
            "source_graph_live_tasks": 0,
            "source_graph_calls": 0,
            "policy_violations": 0,
        }
    )
    # Exact per-day, per-state accounting. Every terminal state (including
    # ones with zero same-day occurrences) plus every observed nonterminal
    # state is derived from this counter -- no state is folded into a
    # review/failed/other three-bucket collapse.
    daily_state_counts: dict[str, Counter[str]] = defaultdict(Counter)
    invalid_timestamps = 0
    adapters: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "runs": 0,
            "terminal_runs": 0,
            "review_ready_runs": 0,
            "validation_failed_runs": 0,
            "other_non_green_runs": 0,
            "source_graph_live_tasks": 0,
            "source_graph_calls": 0,
        }
    )
    topics: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"runs": 0, "terminal_runs": 0, "review_ready_runs": 0,
                 "validation_failed_runs": 0, "source_graph_live_tasks": 0}
    )
    usage_cohorts: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"runs": 0, "terminal_runs": 0, "review_ready_runs": 0,
                 "validation_failed_runs": 0}
    )
    economics = {
        "measured_tasks": 0,
        "pre_optimization_section_bytes": 0,
        "raw_context_bytes": 0,
        "delivered_bundle_bytes": 0,
        "estimated_context_bytes_avoided": 0,
        "estimated_context_bytes_added": 0,
        "gross_context_bytes_avoided": 0,
        "gross_context_bytes_added": 0,
        "compressed_tasks": 0,
        "expanded_tasks": 0,
        "unchanged_tasks": 0,
        "optimization_measured_tasks": 0,
        "optimized_section_bytes": 0,
        "optimization_bytes_removed": 0,
        "envelope_measured_tasks": 0,
        "envelope_bytes_added": 0,
        "prompt_measured_tasks": 0,
        "initial_prompt_tasks": 0,
        "rework_prompt_tasks": 0,
        "total_prompt_bytes": 0,
        "total_prompt_budget_bytes": 0,
    }
    context_measurements: list[dict[str, Any]] = []
    for row in runs:
        state = str(row.get("state") or "unknown")
        adapter = str(row.get("adapter_id") or "unknown")[:120]
        adapter_row = adapters[adapter]
        adapter_row["runs"] += 1
        if state in TERMINAL_STATES:
            adapter_row["terminal_runs"] += 1
        if state in PASSED_REVIEW_STATES:
            adapter_row["review_ready_runs"] += 1
        elif state == "validation_failed":
            adapter_row["validation_failed_runs"] += 1
        elif state in NON_GREEN_STATES:
            adapter_row["other_non_green_runs"] += 1

        infra = row.get("ai_infra_context")
        tool_use = infra.get("tool_use") if isinstance(infra, Mapping) else None
        live_calls = (
            _count(tool_use.get("source_graph_live_calls"))
            if isinstance(tool_use, Mapping)
            else 0
        )
        calls = _count(tool_use.get("source_graph_calls")) if isinstance(tool_use, Mapping) else 0
        violations = (
            _count(tool_use.get("policy_violations"))
            if isinstance(tool_use, Mapping)
            else 0
        )
        adapter_row["source_graph_calls"] += calls
        if live_calls:
            adapter_row["source_graph_live_tasks"] += 1

        topic = str(row.get("topic") or "unknown")[:120]
        topic_row = topics[topic]
        topic_row["runs"] += 1
        if state in TERMINAL_STATES:
            topic_row["terminal_runs"] += 1
        if state in PASSED_REVIEW_STATES:
            topic_row["review_ready_runs"] += 1
        elif state == "validation_failed":
            topic_row["validation_failed_runs"] += 1
        if live_calls:
            topic_row["source_graph_live_tasks"] += 1

        stage_counts = tool_use.get("source_graph_stage_counts") if isinstance(tool_use, Mapping) else {}
        attributed_stages = {
            str(stage) for stage, count in (stage_counts.items() if isinstance(stage_counts, Mapping) else [])
            if stage != "unspecified" and _count(count) > 0
        }
        satisfaction = str(tool_use.get("source_graph_satisfaction") or "") if isinstance(tool_use, Mapping) else ""
        if live_calls and len(attributed_stages) >= 2:
            cohort_name = "continuous_use"
        elif live_calls:
            cohort_name = "live_single_stage"
        elif satisfaction == "injected_receipt":
            cohort_name = "injected_only"
        elif calls:
            cohort_name = "stale_cached_or_zero_hit"
        else:
            cohort_name = "missing"
        cohort = usage_cohorts[cohort_name]
        cohort["runs"] += 1
        if state in TERMINAL_STATES:
            cohort["terminal_runs"] += 1
        if state in PASSED_REVIEW_STATES:
            cohort["review_ready_runs"] += 1
        elif state == "validation_failed":
            cohort["validation_failed_runs"] += 1

        estimate = infra.get("estimate") if isinstance(infra, Mapping) else None
        if isinstance(estimate, Mapping):
            pre_optimization_bytes = _count(
                estimate.get("pre_optimization_section_bytes")
            ) or _count(estimate.get("raw_context_bytes"))
            bundle_bytes = _count(estimate.get("bundle_bytes"))
            if pre_optimization_bytes > 0:
                economics["measured_tasks"] += 1
                economics["pre_optimization_section_bytes"] += (
                    pre_optimization_bytes
                )
                economics["raw_context_bytes"] += pre_optimization_bytes
                economics["delivered_bundle_bytes"] += bundle_bytes
                task_delta = pre_optimization_bytes - bundle_bytes
                if task_delta > 0:
                    economics["compressed_tasks"] += 1
                    economics["gross_context_bytes_avoided"] += task_delta
                elif task_delta < 0:
                    economics["expanded_tasks"] += 1
                    economics["gross_context_bytes_added"] += -task_delta
                else:
                    economics["unchanged_tasks"] += 1
                optimized_observed = estimate.get(
                    "optimized_section_bytes_observed"
                )
                if optimized_observed is None:
                    optimized_observed = "optimized_section_bytes" in estimate
                if optimized_observed:
                    optimized_bytes = _count(
                        estimate.get("optimized_section_bytes")
                    )
                    economics["optimization_measured_tasks"] += 1
                    economics["optimized_section_bytes"] += optimized_bytes
                    economics["optimization_bytes_removed"] += (
                        pre_optimization_bytes - optimized_bytes
                    )
                    economics["envelope_measured_tasks"] += 1
                    economics["envelope_bytes_added"] += (
                        bundle_bytes - optimized_bytes
                    )
        prompt_budget = infra.get("prompt_budget") if isinstance(infra, Mapping) else None
        if isinstance(prompt_budget, Mapping):
            prompt_bytes = _count(prompt_budget.get("total_bytes"))
            if prompt_bytes > 0:
                economics["prompt_measured_tasks"] += 1
                economics["total_prompt_bytes"] += prompt_bytes
                economics["total_prompt_budget_bytes"] += _count(
                    prompt_budget.get("max_bytes")
                )
                if str(prompt_budget.get("mode") or "") == "rework_delta":
                    economics["rework_prompt_tasks"] += 1
                else:
                    economics["initial_prompt_tasks"] += 1

        if isinstance(infra, Mapping):
            usage = infra.get("usage")
            estimate = infra.get("estimate")
            delivery = infra.get("delivery")
            sections = [
                dict(section)
                for name in ("source_graph", "session_current_state", "ai_memory", "kb")
                if isinstance((section := infra.get(name)), Mapping) and section
            ]
            bundle_bytes = (
                _count(delivery.get("bundle_bytes"))
                if isinstance(delivery, Mapping)
                else 0
            ) or (
                _count(estimate.get("bundle_bytes"))
                if isinstance(estimate, Mapping)
                else 0
            )
            has_usage = isinstance(usage, Mapping) and bool(
                usage.get("input_tokens")
                or usage.get("output_tokens")
                or usage.get("cached_input_tokens")
                or usage.get("cache_creation_input_tokens")
                or usage.get("cost_observed")
            )
            if sections or bundle_bytes or has_usage:
                context_measurements.append(
                    context_economics.measure_context_delivery(
                        project_context_metadata={
                            "sections": sections,
                            "bundle_bytes": bundle_bytes or None,
                        },
                        # Process events currently contain pre-optimization
                        # tool-section bytes, not a raw-file counterfactual.
                        naive_discover_bytes=None,
                        usage=dict(usage) if isinstance(usage, Mapping) else None,
                        adapter_id=adapter,
                        outcome=state,
                        task_id=str(row.get("task_id") or ""),
                        runner=str(row.get("runner") or ""),
                        topic=topic,
                    )
                )

        day = _date_bucket(row)
        if day is None:
            invalid_timestamps += 1
            continue
        daily_state_counts[day][state] += 1
        bucket = daily[day]
        bucket["runs"] += 1
        if state in TERMINAL_STATES:
            bucket["terminal"] += 1
        if state in PASSED_REVIEW_STATES:
            bucket["review_ready"] += 1
            if topic == QUALITY_REVIEW_TOPIC:
                bucket["reviewer_receipt"] += 1
            else:
                bucket["actionable_review_ready"] += 1
        elif state == "validation_failed":
            bucket["validation_failed"] += 1
        elif state in NON_GREEN_STATES:
            bucket["other_non_green"] += 1
        if live_calls:
            bucket["source_graph_live_tasks"] += 1
        bucket["source_graph_calls"] += calls
        bucket["policy_violations"] += violations

    adapter_rows = []
    for name, values in adapters.items():
        row = {"name": name, **values}
        row["review_ready_rate"] = _rate(
            values["review_ready_runs"], values["terminal_runs"]
        )
        row["source_graph_live_rate"] = _rate(
            values["source_graph_live_tasks"], values["runs"]
        )
        adapter_rows.append(row)
    adapter_rows.sort(key=lambda row: (-row["runs"], row["name"].lower()))

    topic_rows = []
    for name, values in topics.items():
        row = {"name": name, **values}
        row["review_ready_rate"] = _rate(values["review_ready_runs"], values["terminal_runs"])
        row["source_graph_live_rate"] = _rate(values["source_graph_live_tasks"], values["runs"])
        topic_rows.append(row)
    topic_rows.sort(key=lambda row: (-row["runs"], row["name"].lower()))

    cohort_rows = []
    for name, values in usage_cohorts.items():
        row = {"name": name, **values}
        row["review_ready_rate"] = _rate(values["review_ready_runs"], values["terminal_runs"])
        cohort_rows.append(row)
    cohort_rows.sort(key=lambda row: (-row["runs"], row["name"]))

    callback_states = callback_health.get("by_state")
    callback_states = callback_states if isinstance(callback_states, Mapping) else {}
    delivered = _count(callback_states.get("delivered"))
    dead_letter = _count(callback_states.get("dead_letter"))
    callback_terminal = delivered + dead_letter

    source_calls = _count(source_graph.get("source_graph_calls"))
    source_failed = _count(source_graph.get("source_graph_failed_calls"))
    source_successful = max(0, source_calls - source_failed)
    mode_attributed = _count(source_graph.get("source_graph_mode_attributed_calls"))
    stage_attributed = _count(source_graph.get("source_graph_stage_attributed_calls"))
    mode_eligible = (
        _count(source_graph.get("source_graph_mode_eligible_calls"))
        if "source_graph_mode_eligible_calls" in source_graph
        else source_calls
    )
    stage_eligible = (
        _count(source_graph.get("source_graph_stage_eligible_calls"))
        if "source_graph_stage_eligible_calls" in source_graph
        else source_calls
    )
    latency = source_graph.get("source_graph_latency")
    latency = latency if isinstance(latency, Mapping) else {}
    call_gaps = source_graph.get("source_graph_call_gaps")
    call_gaps = call_gaps if isinstance(call_gaps, Mapping) else {}
    evidence_rows = source_graph.get("source_graph_evidence_rows")
    evidence_rows = evidence_rows if isinstance(evidence_rows, Mapping) else {}

    mode_rows = [
        {"name": str(name), "calls": _count(count)}
        for name, count in (source_graph.get("source_graph_mode_counts") or {}).items()
        if _count(count) > 0
    ] if isinstance(source_graph.get("source_graph_mode_counts"), Mapping) else []
    mode_rows.sort(key=lambda row: (-row["calls"], row["name"]))
    stage_rows = [
        {"name": str(name), "calls": _count(count)}
        for name, count in (source_graph.get("source_graph_stage_counts") or {}).items()
        if _count(count) > 0
    ] if isinstance(source_graph.get("source_graph_stage_counts"), Mapping) else []
    stage_rows.sort(key=lambda row: (-row["calls"], row["name"]))
    revision_rows = [
        {"name": str(name), "calls": _count(count)}
        for name, count in (source_graph.get("source_graph_index_revision_counts") or {}).items()
        if _count(count) > 0
    ] if isinstance(source_graph.get("source_graph_index_revision_counts"), Mapping) else []
    revision_rows.sort(key=lambda row: (-row["calls"], row["name"]))

    context_rows = []
    for key, label in (
        ("session_current_state", "Session Manager"),
        ("ai_memory", "AI Memory"),
        ("kb", "Knowledge Base"),
    ):
        source = project_context.get(key)
        source = source if isinstance(source, Mapping) else {}
        requested = _count(source.get("requested_tasks"))
        executed = _count(source.get("executed_tasks"))
        context_rows.append(
            {
                "key": key,
                "label": label,
                "requested_tasks": requested,
                "executed_tasks": executed,
                "execution_rate": _rate(executed, requested),
                "hit_count": _count(source.get("hit_count")),
                "bytes": _count(source.get("bytes")),
                "degraded_tasks": _count(source.get("degraded_tasks")),
            }
        )

    observed = len(runs)
    total_requests = _count(process_report.get("total_requests"))
    truncated = bool(process_report.get("truncated")) or total_requests > observed
    ordered_days = sorted(daily)[-MAX_DAILY_BUCKETS:]
    daily_rows = [{"date": day, **daily[day]} for day in ordered_days]
    for row_data in daily_rows:
        state_counts = daily_state_counts.get(row_data["date"], Counter())
        observed_nonterminal = sorted(
            state for state in state_counts if state not in TERMINAL_STATES
        )
        row_data["states"] = [
            {"state": state, "count": state_counts.get(state, 0)}
            for state in DAILY_STATE_ORDER
        ] + [
            {"state": state, "count": state_counts[state]}
            for state in observed_nonterminal
        ]

    raw_context_bytes = economics["pre_optimization_section_bytes"]
    delivered_bundle_bytes = economics["delivered_bundle_bytes"]
    net_context_bytes_delta = raw_context_bytes - delivered_bundle_bytes
    economics["net_context_bytes_delta"] = net_context_bytes_delta
    economics["estimated_context_bytes_avoided"] = max(0, net_context_bytes_delta)
    economics["estimated_context_bytes_added"] = max(0, -net_context_bytes_delta)
    if raw_context_bytes <= 0:
        context_delivery_direction = "unmeasured"
        context_delta_rate = None
        context_compression_rate = None
        context_expansion_rate = None
    elif net_context_bytes_delta > 0:
        context_delivery_direction = "compressed"
        context_delta_rate = round(100.0 * net_context_bytes_delta / raw_context_bytes, 1)
        context_compression_rate = context_delta_rate
        context_expansion_rate = None
    elif net_context_bytes_delta < 0:
        context_delivery_direction = "expanded"
        context_delta_rate = round(100.0 * net_context_bytes_delta / raw_context_bytes, 1)
        context_compression_rate = None
        context_expansion_rate = round(
            100.0 * -net_context_bytes_delta / raw_context_bytes,
            1,
        )
    else:
        context_delivery_direction = "unchanged"
        context_delta_rate = 0.0
        context_compression_rate = 0.0
        context_expansion_rate = 0.0
    optimization_reduction_rate = (
        round(
            100.0
            * economics["optimization_bytes_removed"]
            / raw_context_bytes,
            1,
        )
        if economics["optimization_measured_tasks"] and raw_context_bytes > 0
        else None
    )
    optimized_section_bytes = economics["optimized_section_bytes"]
    envelope_overhead_rate = (
        round(
            100.0
            * economics["envelope_bytes_added"]
            / optimized_section_bytes,
            1,
        )
        if economics["envelope_measured_tasks"] and optimized_section_bytes > 0
        else None
    )
    economics.update({
        "context_delivery_direction": context_delivery_direction,
        "context_delta_rate": context_delta_rate,
        "context_compression_rate": context_compression_rate,
        "context_expansion_rate": context_expansion_rate,
        "optimization_reduction_rate": optimization_reduction_rate,
        "envelope_overhead_rate": envelope_overhead_rate,
        "measurement_label": (
            "pre_optimization_tool_section_bytes_vs_delivered_bundle_bytes"
        ),
        "population_definition": (
            "tool_section_payload_before_optional_suppression_not_raw_"
            "repository_files_or_counterfactual_reads"
        ),
        "raw_file_counterfactual_available": False,
        "source_selection_savings_available": False,
        "source_selection_savings_reason": "no_raw_file_counterfactual_baseline",
        "token_savings_available": False,
        "token_savings_reason": "no_tokenizer_bound_counterfactual_baseline",
        "average_prompt_bytes": (
            round(economics["total_prompt_bytes"] / economics["prompt_measured_tasks"], 1)
            if economics["prompt_measured_tasks"] else None
        ),
        "prompt_budget_utilization_rate": (
            round(
                100.0
                * economics["total_prompt_bytes"]
                / economics["total_prompt_budget_bytes"],
                1,
            )
            if economics["total_prompt_budget_bytes"] else None
        ),
    })
    provider_economics = context_economics.dashboard_record(context_measurements)
    provider_summary = provider_economics["summary"]
    economics["provider_measurement"] = provider_economics
    semantic_edit = _semantic_edit_telemetry(runs)
    semantic_edit_coverage = _semantic_edit_coverage_kpi(runs)
    friction_kpi = _friction_rollup_kpi(runs)

    return {
        "schema_id": "aiworkhub.kpi.dashboard.v4",
        "measurement": "bounded_worker_outcomes_and_explicit_manager_decisions",
        "window": {
            "label": f"latest {process_limit} process runs",
            "population": "latest process run per task within the bounded process history",
            "limit": process_limit,
            "observed_runs": observed,
            "total_requests": total_requests,
            "truncated": truncated,
            "daily_bucket_limit": MAX_DAILY_BUCKETS,
        },
        "headline": {
            "manager_decisions": manager_decisions,
            "accepted_runs": accepted,
            "rejected_runs": rejected,
            "accepted_decisions": accepted,
            "rejected_decisions": rejected,
            "manager_acceptance_rate": _rate(accepted, manager_decisions),
            "manager_rejection_latency_p50_seconds": (
                (manager_decision_totals.get("rejected_latency") or {}).get("p50_seconds")
                if isinstance(manager_decision_totals, Mapping) else None
            ),
            "manager_rejection_latency_p95_seconds": (
                (manager_decision_totals.get("rejected_latency") or {}).get("p95_seconds")
                if isinstance(manager_decision_totals, Mapping) else None
            ),
            "terminal_runs": terminal_runs,
            "review_ready_runs": review_ready,
            "review_ready_rate": _rate(review_ready, terminal_runs),
            "actionable_review_ready_runs": actionable_review_ready,
            "actionable_terminal_runs": actionable_terminal,
            "actionable_review_ready_rate": _rate(actionable_review_ready, actionable_terminal),
            "reviewer_receipt_runs": reviewer_receipt,
            "reviewer_receipt_rate": _rate(reviewer_receipt, terminal_runs),
            "validation_failed_runs": validation_failed,
            "actionable_validation_failed_runs": actionable_validation_failed,
            "validation_failed_rate": _rate(actionable_validation_failed, actionable_terminal),
            "process_failure_population": f"latest {process_limit} process runs",
            "other_non_green_runs": max(0, non_green - validation_failed),
            "source_graph_live_rate": source_graph.get("live_rate"),
            "source_graph_gate_satisfaction_rate": source_graph.get("gate_satisfaction_rate"),
            "source_graph_useful_call_rate": _rate(source_successful, source_calls),
            "source_graph_mode_attribution_rate": _rate(mode_attributed, mode_eligible),
            "source_graph_stage_attribution_rate": _rate(stage_attributed, stage_eligible),
            "source_graph_latency_p50_ms": latency.get("p50_ms"),
            "source_graph_latency_p95_ms": latency.get("p95_ms"),
            "source_graph_call_gap_p50_seconds": call_gaps.get("p50_seconds"),
            "source_graph_call_gap_p95_seconds": call_gaps.get("p95_seconds"),
            "source_graph_long_call_gap_count": _count(
                call_gaps.get("long_gap_count")
            ),
            "source_graph_long_call_gap_rate": call_gaps.get("long_gap_rate"),
            "source_graph_entity_rows": _count(evidence_rows.get("entity_rows")),
            "source_graph_edge_rows": _count(evidence_rows.get("edge_rows")),
            "source_graph_file_rows": _count(evidence_rows.get("file_rows")),
            "source_graph_index_revisions": len(revision_rows),
            "context_delivery_direction": context_delivery_direction,
            "context_delta_rate": context_delta_rate,
            "context_compression_rate": context_compression_rate,
            "context_expansion_rate": context_expansion_rate,
            "estimated_context_bytes_avoided": economics["estimated_context_bytes_avoided"],
            "estimated_context_bytes_added": economics["estimated_context_bytes_added"],
            "optimization_reduction_rate": optimization_reduction_rate,
            "optimization_bytes_removed": economics["optimization_bytes_removed"],
            "envelope_overhead_rate": envelope_overhead_rate,
            "envelope_bytes_added": economics["envelope_bytes_added"],
            "average_prompt_bytes": economics["average_prompt_bytes"],
            "prompt_budget_utilization_rate": economics["prompt_budget_utilization_rate"],
            "provider_measured_tasks": provider_summary["total_tasks"],
            "provider_cache_hit_rate": (
                round(100.0 * provider_summary["overall_cache_hit_rate"], 1)
                if provider_summary["overall_cache_hit_rate"] is not None
                else None
            ),
            "cost_per_review_ready_usd": provider_summary[
                "cost_per_review_ready_usd"
            ],
            "callback_delivery_rate": _rate(delivered, callback_terminal),
            "callback_backlog": _count(callback_health.get("backlog_count")),
            "callback_retries": _count(callback_health.get("retry_count")),
            "callback_dead_letters": dead_letter,
            "total_tokens": _count(cost_totals.get("total_tokens")),
            "cost_usd": round(float(cost_totals.get("cost_usd") or 0.0), 6),
            "cost_complete": bool(cost_totals.get("cost_complete")),
            "cost_unknown_records": _count(cost_totals.get("cost_unknown_records")),
            "tokens_with_unknown_cost": _count(cost_totals.get("tokens_with_unknown_cost")),
            "semantic_edit_observed_runs": semantic_edit["evidence_observed_runs"],
            "semantic_edit_replacement_to_file_byte_rate": semantic_edit[
                "replacement_to_file_byte_rate"
            ],
            "semantic_edit_structural_byte_ratio": semantic_edit[
                "structural_byte_ratio"
            ],
        },
        "outcome_mix": [
            {"state": state, "count": count}
            for state, count in sorted(
                outcome_counts.items(), key=lambda item: (-item[1], item[0])
            )
        ],
        "daily": daily_rows,
        # Canonical rendering order for "daily[*].states", published so the
        # Webview never keeps its own independent copy of this order that
        # could drift out of sync with the backend.
        "daily_state_order": list(DAILY_STATE_ORDER),
        "adapters": adapter_rows,
        "topics": topic_rows[:12],
        "source_graph_modes": mode_rows,
        "source_graph_stages": stage_rows,
        "source_graph_index_revisions": revision_rows,
        "tool_use_cohorts": cohort_rows,
        "economics": economics,
        "semantic_edit": semantic_edit,
        "semantic_edit_coverage": semantic_edit_coverage,
        "friction_rollup": friction_kpi,
        "context": context_rows,
        "data_quality": {
            "acceptance_rate_available": manager_decisions > 0,
            "acceptance_rate_reason": (
                f"explicit_manager_decisions:{decision_authority}"
                if manager_decisions
                else f"no_explicit_manager_decisions:{decision_authority}"
            ),
            "process_window_truncated": truncated,
            "invalid_timestamp_rows": invalid_timestamps,
            "source_graph_unattributed_calls": max(0, mode_eligible - mode_attributed),
            "source_graph_stage_unattributed_calls": max(0, stage_eligible - stage_attributed),
            "source_graph_legacy_mode_calls": _count(source_graph.get("source_graph_mode_legacy_calls")),
            "source_graph_legacy_stage_calls": _count(source_graph.get("source_graph_stage_legacy_calls")),
            "source_graph_latency_samples": _count(latency.get("count")),
            "source_graph_latency_samples_truncated": bool(latency.get("samples_truncated")),
            "source_graph_call_gap_samples": _count(call_gaps.get("count")),
            "source_graph_call_gap_samples_truncated": bool(
                call_gaps.get("samples_truncated")
            ),
            "source_graph_long_call_gap_threshold_seconds": _count(
                call_gaps.get("long_gap_threshold_seconds")
            ),
            "source_graph_call_gap_interpretation": str(
                call_gaps.get("interpretation")
                or "observed_inter_call_gap_not_model_inactivity"
            ),
            "sample_size": observed,
        },
    }
