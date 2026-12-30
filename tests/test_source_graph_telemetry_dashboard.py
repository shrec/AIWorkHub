from __future__ import annotations

import json

from aiworkhub import dashboard, process_launcher


def _row(task_id: str, adapter: str, tool_use: dict) -> dict:
    return {
        "task_id": task_id,
        "adapter_id": adapter,
        "ai_infra_context": {"tool_use": tool_use},
    }


def _row_with_denials(
    task_id: str, adapter: str, tool_use: dict, provider_tool_denials: dict,
) -> dict:
    row = _row(task_id, adapter, tool_use)
    row["ai_infra_context"]["provider_tool_denials"] = provider_tool_denials
    return row


def test_source_graph_telemetry_separates_live_from_injected_and_stale() -> None:
    report = {
        "processes": [
            _row_with_denials(
                "LIVE",
                "deepseek_copilot_cli",
                {
                    "gated": True,
                    "satisfied": True,
                    "source_graph_satisfaction": "live_worker_call",
                    "source_graph_calls": 3,
                    "source_graph_fresh_calls": 3,
                    "source_graph_live_calls": 2,
                    "source_graph_hit_count": 7,
                    "source_graph_zero_hit_calls": 1,
                    "source_graph_failed_calls": 0,
                    "source_graph_bytes": 900,
                    "source_graph_cache_hits": 1,
                    "source_graph_mode_counts": {"focus": 1, "bodygrep": 2},
                    "source_graph_mode_sequence": ["focus", "bodygrep", "bodygrep"],
                    "source_graph_stage_counts": {"orientation": 1, "implementation": 1, "validation": 1},
                    "source_graph_stage_sequence": ["orientation", "implementation", "validation"],
                    "source_graph_mode_stage_counts": {
                        "orientation": {"focus": 1},
                        "implementation": {"bodygrep": 1},
                        "validation": {"bodygrep": 1},
                    },
                    "source_graph_latency": {
                        "count": 3,
                        "samples_ms": [2.0, 5.0, 9.0],
                        "samples_truncated": False,
                    },
                    "source_graph_call_gaps": {
                        "count": 3,
                        "samples_seconds": [12.0, 45.0, 901.0],
                        "samples_truncated": False,
                    },
                    "source_graph_evidence_rows": {
                        "entity_rows": 8,
                        "edge_rows": 5,
                        "file_rows": 3,
                    },
                    "source_graph_index_revision_counts": {
                        "aiworkhub.source_graph.semantic.v5": 3,
                    },
                    "source_graph_index_sequence": [
                        {
                            "revision": "aiworkhub.source_graph.semantic.v5",
                            "finished_at": "2026-08-01T12:00:00Z",
                        },
                    ],
                    "call_count_by_tool": {
                        "source_graph": 3, "session_current_state": 1, "kb": 2,
                    },
                    "successful_call_count_by_tool": {
                        "source_graph": 3, "session_current_state": 1, "kb": 2,
                    },
                    "bounded_bytes_by_tool": {
                        "source_graph": 900, "session_current_state": 80, "kb": 120,
                    },
                    "cache_hits_by_tool": {"source_graph": 1, "kb": 1},
                    "policy_violations": 0,
                    "entries_tampered": 0,
                },
                {
                    "evidence_observed": True,
                    "permission_denials_total": 2,
                    "raw_discovery_denials": 1,
                    "raw_discovery_labels": ["rg"],
                },
            ),
            _row(
                "INJECTED",
                "claude_cli",
                {
                    "gated": True,
                    "satisfied": True,
                    "source_graph_satisfaction": "injected_receipt",
                    "source_graph_calls": 0,
                    "source_graph_live_calls": 0,
                    "source_graph_hit_count": 0,
                    "source_graph_zero_hit_calls": 0,
                    "source_graph_failed_calls": 0,
                    "policy_violations": 1,
                    "entries_tampered": 0,
                },
            ),
            _row(
                "STALE",
                "claude_cli",
                {
                    "gated": True,
                    "satisfied": False,
                    "source_graph_satisfaction": "stale_or_cached",
                    "source_graph_calls": 1,
                    "source_graph_live_calls": 0,
                    "source_graph_hit_count": 0,
                    "source_graph_zero_hit_calls": 1,
                    "source_graph_failed_calls": 1,
                    "source_graph_cache_hits": 1,
                    "call_count_by_tool": {"source_graph": 1},
                    "successful_call_count_by_tool": {},
                    "bounded_bytes_by_tool": {"source_graph": 0},
                    "cache_hits_by_tool": {"source_graph": 1},
                    "policy_violations": 0,
                    "entries_tampered": 1,
                },
            ),
            # A retry for LIVE is older because the process list is newest first;
            # telemetry counts the task once and keeps the first row.
            _row(
                "LIVE",
                "deepseek_copilot_cli",
                {
                    "gated": True,
                    "satisfied": False,
                    "source_graph_satisfaction": "",
                    "source_graph_calls": 0,
                    "source_graph_live_calls": 0,
                },
            ),
        ]
    }

    result = dashboard._source_graph_telemetry(report)

    assert result["observed_tasks"] == 3
    assert result["gated_tasks"] == 3
    assert result["satisfied_tasks"] == 2
    assert result["source_graph_any_tasks"] == 3
    assert result["source_graph_live_tasks"] == 1
    assert result["source_graph_injected_only_tasks"] == 1
    assert result["source_graph_stale_or_cached_tasks"] == 1
    assert result["source_graph_missing_tasks"] == 0
    assert result["source_graph_calls"] == 4
    assert result["source_graph_fresh_calls"] == 3
    assert result["source_graph_live_calls"] == 2
    assert result["source_graph_hit_count"] == 7
    assert result["source_graph_zero_hit_calls"] == 2
    assert result["source_graph_failed_calls"] == 1
    assert result["source_graph_bytes"] == 900
    assert result["source_graph_cache_hits"] == 2
    assert result["source_graph_mode_counts"] == {"focus": 1, "bodygrep": 2}
    assert result["source_graph_mode_sequence"] == ["focus", "bodygrep", "bodygrep"]
    assert result["source_graph_mode_attributed_calls"] == 3
    assert result["source_graph_mode_eligible_calls"] == 3
    assert result["source_graph_mode_unattributed_calls"] == 0
    assert result["source_graph_mode_legacy_calls"] == 1
    assert result["source_graph_distinct_modes"] == 2
    assert result["source_graph_mode_attribution_rate"] == 100.0
    assert result["source_graph_stage_counts"] == {
        "orientation": 1, "implementation": 1, "validation": 1,
    }
    assert result["source_graph_stage_attributed_calls"] == 3
    assert result["source_graph_stage_eligible_calls"] == 3
    assert result["source_graph_stage_unattributed_calls"] == 0
    assert result["source_graph_stage_legacy_calls"] == 1
    assert result["source_graph_stage_attribution_rate"] == 100.0
    assert result["source_graph_mode_stage_counts"]["orientation"] == {"focus": 1}
    assert result["source_graph_latency"]["count"] == 3
    assert result["source_graph_latency"]["p50_ms"] == 5.0
    assert result["source_graph_latency"]["p95_ms"] == 9.0
    assert result["source_graph_call_gaps"]["count"] == 3
    assert result["source_graph_call_gaps"]["p50_seconds"] == 45.0
    assert result["source_graph_call_gaps"]["p95_seconds"] == 901.0
    assert result["source_graph_call_gaps"]["long_gap_threshold_seconds"] == 900
    assert result["source_graph_call_gaps"]["long_gap_count"] == 1
    assert result["source_graph_call_gaps"]["long_gap_rate"] == 33.3
    assert result["source_graph_call_gaps"]["alert_state"] == "observed"
    assert result["source_graph_call_gaps"]["interpretation"] == (
        "observed_inter_call_gap_not_model_inactivity"
    )
    assert result["source_graph_evidence_rows"] == {
        "entity_rows": 8,
        "edge_rows": 5,
        "file_rows": 3,
    }
    assert result["source_graph_index_revision_counts"] == {
        "aiworkhub.source_graph.semantic.v5": 3,
    }
    assert result["source_graph_index_sequence"] == [
        {
            "revision": "aiworkhub.source_graph.semantic.v5",
            "finished_at": "2026-08-01T12:00:00Z",
        },
    ]
    assert result["tool_call_counts"] == {
        "source_graph": 4, "session_current_state": 1, "kb": 2,
    }
    assert result["tool_success_counts"] == {
        "source_graph": 3, "session_current_state": 1, "kb": 2,
    }
    assert result["tool_bytes"] == {
        "source_graph": 900, "session_current_state": 80, "kb": 120,
    }
    assert result["tool_cache_hits"] == {"source_graph": 2, "kb": 1}
    assert result["policy_violation_tasks"] == 1
    assert result["policy_violations"] == 1
    assert result["tampered_ledger_tasks"] == 1
    assert result["provider_permission_denials"] == 2
    assert result["raw_discovery_denials"] == 1
    assert result["raw_discovery_denial_tasks"] == 1
    assert result["provider_denial_evidence_tasks"] == 1
    assert result["live_rate"] == 33.3
    assert result["fresh_rate"] == 33.3
    assert result["any_rate"] == 100.0
    assert result["gate_satisfaction_rate"] == 66.7
    assert result["measurement_label"] == (
        "authenticated_calls_and_returned_bytes_only_no_token_or_cost_claim"
    )
    assert result["blocked_reason_counts"] == {"unspecified": 1}
    assert result["by_adapter"]["claude_cli"]["source_graph_zero_hit_calls"] == 1
    assert result["by_adapter"]["deepseek_copilot_cli"]["live_tasks"] == 1
    assert result["by_adapter"]["deepseek_copilot_cli"]["raw_discovery_denials"] == 1
    assert result["by_adapter"]["deepseek_copilot_cli"]["tool_call_counts"]["kb"] == 2
    assert result["by_adapter"]["deepseek_copilot_cli"]["source_graph_mode_counts"] == {
        "focus": 1,
        "bodygrep": 2,
    }
    assert result["by_adapter"]["deepseek_copilot_cli"]["source_graph_mode_attributed_calls"] == 3
    assert result["by_adapter"]["claude_cli"]["source_graph_mode_unattributed_calls"] == 1
    assert result["by_adapter"]["claude_cli"]["injected_only_tasks"] == 1


def test_source_graph_telemetry_ignores_ungated_tasks() -> None:
    result = dashboard._source_graph_telemetry(
        {"processes": [
            _row("GATED", "deepseek_copilot_cli", {
                "gated": True,
                "source_graph_fresh_calls": 0,
            }),
            _row("UNGATED", "deepseek_copilot_cli", {
                "gated": False,
                "source_graph_fresh_calls": 5,
            }),
        ]}
    )
    assert result["observed_tasks"] == 2
    assert result["gated_tasks"] == 1
    assert result["source_graph_fresh_tasks"] == 0
    assert result["fresh_rate"] == 0.0
    assert result["live_rate"] == 0.0
    assert result["source_graph_call_gaps"]["alert_state"] == "not_available"


def test_provider_denial_parser_counts_without_persisting_raw_payload(tmp_path) -> None:
    output = tmp_path / "worker.jsonl"
    output.write_text(
        json.dumps({
            "type": "result",
            "permission_denials": [
                {"tool": "Bash", "input": {"command": "rg -n secret src"}},
                {"tool": "Write", "path": "/private/secret.txt"},
            ],
        }) + "\n",
        encoding="utf-8",
    )

    result = process_launcher._provider_tool_denials_from_output(output)

    assert result == {
        "schema_id": "aiworkhub.provider_tool_denials.v1",
        "evidence_observed": True,
        "permission_denials_total": 2,
        "raw_discovery_denials": 1,
        "raw_discovery_labels": ["rg"],
    }
    assert "secret" not in json.dumps(result)


def test_provider_denial_parser_reports_unobserved_not_false_zero(tmp_path) -> None:
    output = tmp_path / "worker.jsonl"
    output.write_text(json.dumps({"type": "result", "ok": True}) + "\n", encoding="utf-8")

    result = process_launcher._provider_tool_denials_from_output(output)

    assert result["evidence_observed"] is False
    assert result["permission_denials_total"] == 0
    assert result["raw_discovery_denials"] == 0


def _compact_tool_use(verification: dict) -> dict:
    compact = dashboard._compact_ai_infra({
        "worker_mcp_gate": {"gated": True, "satisfied": True, "verification": verification},
    })
    return compact["tool_use"]


def test_tool_failures_reach_the_snapshot_beside_the_unchanged_gate_counter() -> None:
    # NF-2026-03396: 248 calls, 83 under canonical authority, 2 failed.
    tool_use = _compact_tool_use({
        "call_count_by_tool": {"source_graph": 248, "validation_command": 51},
        "successful_call_count_by_tool": {"source_graph": 83, "validation_command": 0},
        "failed_call_count_by_tool": {"source_graph": 2},
    })
    assert tool_use["failed_call_count_by_tool"] == {"source_graph": 2}
    assert tool_use["successful_call_count_by_tool"] == {
        "source_graph": 83, "validation_command": 0,
    }

    result = dashboard._source_graph_telemetry({"processes": [_row("RUN", "claude_cli", tool_use)]})

    assert result["tool_call_counts"] == {"source_graph": 248, "validation_command": 51}
    assert result["tool_failure_counts"] == {"source_graph": 2}
    assert result["tool_failure_unmeasured_calls"] == {}
    calls = result["tool_call_counts"]
    failures = result["tool_failure_counts"]
    assert calls["source_graph"] - failures.get("source_graph", 0) == 246
    assert calls["validation_command"] - failures.get("validation_command", 0) == 51
    # The gate's evidence counter is untouched.
    assert result["tool_success_counts"] == {"source_graph": 83, "validation_command": 0}


def test_run_without_failure_field_is_unmeasured_not_zero_failures() -> None:
    legacy = _compact_tool_use({
        "call_count_by_tool": {"source_graph": 10},
        "successful_call_count_by_tool": {"source_graph": 10},
    })
    assert legacy["failed_call_count_by_tool"] is None

    measured = _compact_tool_use({
        "call_count_by_tool": {"source_graph": 6, "kb": 1},
        "successful_call_count_by_tool": {"source_graph": 6, "kb": 1},
        "failed_call_count_by_tool": {},
    })
    assert measured["failed_call_count_by_tool"] == {}

    result = dashboard._source_graph_telemetry({"processes": [
        _row("LEGACY", "claude_cli", legacy),
        _row("MEASURED", "claude_cli", measured),
    ]})

    assert result["tool_failure_counts"] == {}
    assert result["tool_failure_unmeasured_calls"] == {"source_graph": 10}
    assert result["tool_call_counts"] == {"source_graph": 16, "kb": 1}
