"""Measure the Claude advisor's effect: launch status, advisor tokens, outcome partitions.

The advisor decision lived only on the in-memory ``RuntimeAdapterPlan``.  These
tests pin that every isolated launch persists it next to ``reasoning_effort``,
that the advisor's own tokens are separate on the usage receipt only when the
stream itemizes them (``unknown`` otherwise, never 0), and that the SDLC outcome
metrics and the cost ledger partition the same matched populations by it --
with every attempt launched before this change landing in ``unknown``, never
``off``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import cost_ledger, provider_usage, runtime_adapters, sdlc_outcome_metrics
from test_process_launcher_launch_isolated import (
    _launch,
    _launch_opencode,
    _prepare_opencode_launch,
    _request_metadata,
)
from test_sdlc_outcome_metrics import _REPO, _decided

SETTING_SCHEMA_ID = "aiworkhub.claude_advisor_setting.v1"


# ---------------------------------------------------------------------------
# 1. Every isolated launch records its plan's advisor decision.
# ---------------------------------------------------------------------------


def _running_event(harness: Any) -> dict[str, Any]:
    [event] = [e for e in harness.manager.events if e.get("state") == "running"]
    return event


def _write_setting(root: Path, model: str) -> None:
    target = root.joinpath(*runtime_adapters.CLAUDE_ADVISOR_SETTING_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"schema_id": SETTING_SCHEMA_ID, "model": model}), encoding="utf-8")


@pytest.mark.parametrize(
    ("setting", "executor", "status"),
    [
        pytest.param("opus", "claude-sonnet-5-5", "advisor_applied:opus", id="applied"),
        pytest.param(
            "sonnet",
            "claude-opus-5-5",
            "advisor_skipped:advisor_weaker_than_executor",
            id="skipped",
        ),
    ],
)
def test_claude_isolated_launch_event_carries_the_plans_advisor_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, setting: str, executor: str, status: str
) -> None:
    harness = _prepare_opencode_launch(monkeypatch, tmp_path, "landlock")
    _write_setting(harness.authority, setting)
    real_build = harness.manager._build_adapter

    def build_from_canonical(**kwargs: Any) -> runtime_adapters.RuntimeAdapterPlan:
        # Production ``ProcessManager._build_adapter`` hands the builder its canonical root.
        kwargs.setdefault("canonical_repo", harness.authority)
        return real_build(**kwargs)

    harness.manager._build_adapter = build_from_canonical
    monkeypatch.setattr(runtime_adapters, "probe_release", lambda _executable: {"ok": False})

    result = _launch(
        harness.manager,
        runner="claude_worker",
        topic="topic",
        adapter_id="claude_cli",
        model=executor,
        timeout_seconds=60,
    )

    assert result["ok"] is True, result
    event = _running_event(harness)
    assert event["advisor_status"] == status
    # Recorded exactly where reasoning_effort is: on the request metadata and the event.
    assert "reasoning_effort" in event
    assert _request_metadata(harness)["advisor_status"] == status


def test_non_claude_isolated_launch_event_records_not_applicable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    harness = _prepare_opencode_launch(monkeypatch, tmp_path, "landlock")

    result = _launch_opencode(harness)

    assert result["ok"] is True, result
    event = _running_event(harness)
    assert event["advisor_status"] == sdlc_outcome_metrics.ADVISOR_STATUS_NOT_APPLICABLE
    assert _request_metadata(harness)["advisor_status"] == "not_applicable"
    assert sdlc_outcome_metrics.advisor_partition(event["advisor_status"]) == "not_applicable"


# ---------------------------------------------------------------------------
# 2. Advisor tokens are separate only when the stream distinguishes them.
# ---------------------------------------------------------------------------


def _write_stream(path: Path, events: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    return path


_INIT = {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5", "tools": []}
_ASSISTANT = {
    "type": "assistant",
    "message": {"model": "claude-sonnet-5-5", "usage": {"input_tokens": 10, "output_tokens": 5}},
}


def test_itemized_advisor_iterations_are_summed_separately(tmp_path: Path) -> None:
    result = {
        "type": "result",
        "subtype": "success",
        "total_cost_usd": 0.12,
        "usage": {
            "input_tokens": 100,
            "output_tokens": 40,
            "cache_read_input_tokens": 7,
            "iterations": [
                {"type": "message", "input_tokens": 100, "output_tokens": 40},
                {"type": "advisor_message", "model": "claude-opus-5-5",
                 "input_tokens": 1200, "output_tokens": 300},
                {"type": "advisor_message", "model": "claude-opus-5-5",
                 "input_tokens": 800, "output_tokens": 100},
            ],
        },
    }
    summary = provider_usage.read_provider_usage(
        _write_stream(tmp_path / "stream.jsonl", [_INIT, _ASSISTANT, result])
    )

    assert summary["advisor_tokens_state"] == provider_usage.ADVISOR_TOKENS_OBSERVED
    assert (summary["advisor_input_tokens"], summary["advisor_output_tokens"]) == (2000, 400)
    # The executor's own accounting is unchanged by the advisor fields.
    assert (summary["input_tokens"], summary["output_tokens"]) == (100, 40)
    assert summary["cached_input_tokens"] == 7


def test_itemized_iterations_without_an_advisor_entry_are_an_observed_zero(
    tmp_path: Path,
) -> None:
    result = {
        "type": "result",
        "usage": {
            "input_tokens": 50,
            "output_tokens": 20,
            "iterations": [{"type": "message", "input_tokens": 50, "output_tokens": 20}],
        },
    }
    summary = provider_usage.read_provider_usage(
        _write_stream(tmp_path / "stream.jsonl", [_INIT, result])
    )
    assert summary["advisor_tokens_state"] == "observed"
    assert (summary["advisor_input_tokens"], summary["advisor_output_tokens"]) == (0, 0)


@pytest.mark.parametrize("stream", ["claude_result_without_iterations", "missing_file"])
def test_an_undistinguished_stream_records_unknown_never_zero(
    tmp_path: Path, stream: str
) -> None:
    path = tmp_path / "stream.jsonl"
    if stream != "missing_file":
        result = {
            "type": "result",
            "total_cost_usd": 0.05,
            "usage": {"input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": 3},
        }
        _write_stream(path, [_INIT, _ASSISTANT, result])
    summary = provider_usage.read_provider_usage(path)
    assert summary["advisor_tokens_state"] == provider_usage.ADVISOR_TOKENS_UNKNOWN
    assert summary["advisor_input_tokens"] is None
    assert summary["advisor_output_tokens"] is None


# ---------------------------------------------------------------------------
# 3. Outcomes grouped by advisor status; legacy attempts are unknown, never off.
# ---------------------------------------------------------------------------


def test_partition_vocabulary_matches_the_advisor_decision() -> None:
    off = runtime_adapters.claude_advisor_decision("off", "claude-sonnet-5-5")[1]
    applied = runtime_adapters.claude_advisor_decision("opus", "claude-sonnet-5-5")[1]
    sonnet = runtime_adapters.claude_advisor_decision("sonnet", "claude-haiku-5-5")[1]
    skipped = runtime_adapters.claude_advisor_decision("sonnet", "claude-opus-5-5")[1]
    unknown_model = runtime_adapters.claude_advisor_decision("opus", "")[1]
    partition = sdlc_outcome_metrics.advisor_partition
    assert [partition(status) for status in (off, applied, sonnet, skipped, unknown_model)] == [
        "off", "opus", "sonnet", "skipped", "skipped",
    ]
    for legacy in (None, "", 0, "advisor_applied:", "advisor_applied:off", "advisor_skipped:",
                   "advisor_applied:haiku", "advisor_on", ["advisor_off"]):
        assert partition(legacy) == "unknown", legacy
    assert set(sdlc_outcome_metrics.ADVISOR_PARTITIONS) == {
        "off", "opus", "sonnet", "skipped", "not_applicable", "unknown",
    }


def _sdlc_fixture() -> tuple[list[dict[str, Any]], tuple[str, ...], list[dict[str, Any]]]:
    events: list[dict[str, Any]] = []
    order: list[str] = []
    advisor_rows: list[dict[str, Any]] = []
    for task_id, rejections, status in (
        ("OPUS1", 0, "advisor_applied:opus"),
        ("OPUS2", 1, "advisor_applied:opus"),
        ("SON1", 0, "advisor_applied:sonnet"),
        ("OFF1", 2, "advisor_off"),
        ("SKIP1", 0, "advisor_skipped:advisor_weaker_than_executor"),
        ("NA1", 0, "not_applicable"),
        ("LEGACY1", 1, None),  # launched before the decision was persisted
        ("CONFLICT1", 0, "conflict"),
    ):
        request_id = _decided(events, task_id, rejections=rejections)
        order.append(task_id)
        if status == "conflict":
            advisor_rows.extend([
                {"request_id": request_id, "advisor_status": "advisor_off"},
                {"request_id": request_id, "advisor_status": "advisor_applied:opus"},
            ])
        elif status is not None:
            advisor_rows.append({"request_id": request_id, "advisor_status": status})
    # A record of a request no decided task accepted changes nothing.
    advisor_rows.append({"request_id": "R-STRAY", "advisor_status": "advisor_applied:opus"})
    return events, tuple(order), advisor_rows


def _sdlc_aggregate(attempts: sdlc_outcome_metrics.AttemptEvidence | None) -> dict[str, Any]:
    events, order, _rows = _sdlc_fixture()
    return sdlc_outcome_metrics.aggregate(
        events,
        [],
        repository_id=_REPO,
        cohort=sdlc_outcome_metrics.DecidedTaskCohort(order, frozenset(order)),
        attempts=attempts,
        task_cards={},
    )


def test_sdlc_metrics_partition_accepted_outcomes_by_advisor_status() -> None:
    _events, _order, advisor_rows = _sdlc_fixture()
    usage_row = {
        "request_id": "R-OPUS1", "task_id": "OPUS1", "timestamp": "2026-11-01T00:00:00Z",
        "usage": {"cost_observed": True, "cost_usd": 0.4},
    }
    result = _sdlc_aggregate(
        sdlc_outcome_metrics.AttemptEvidence(
            rows=(usage_row,), available=True, advisor_rows=tuple(advisor_rows)
        )
    )
    section = result["by_advisor_status"]
    partitions = section["partitions"]

    assert section["denominator"] == result["first_pass_acceptance"]["denominator"] == 8
    assert sum(part["accepted"] for part in partitions.values()) == section["denominator"]
    assert list(partitions) == list(sdlc_outcome_metrics.ADVISOR_PARTITIONS)
    assert {name: part["accepted"] for name, part in partitions.items()} == {
        "off": 1, "opus": 2, "sonnet": 1, "skipped": 1, "not_applicable": 1, "unknown": 2,
    }
    opus = partitions["opus"]
    assert (opus["reject_or_rework"]["numerator"], opus["reject_or_rework"]["denominator"]) == (1, 2)
    assert opus["review_rounds_per_accepted_task"]["numerator"] == 3
    # One accepted attempt's cost is unobserved: UNKNOWN, never a zero-cost average.
    assert opus["accepted_attempt_cost_usd"]["numerator"] == 0.4
    assert opus["accepted_attempt_cost_usd"]["unknown"] == 1
    assert (opus["cost_state"], opus["cost_per_accepted_outcome_usd"]) == ("UNKNOWN", None)
    assert partitions["off"]["reject_or_rework"]["numerator"] == 1
    assert partitions["off"]["review_rounds_per_accepted_task"]["numerator"] == 3
    # The legacy attempt and the conflicting one are unknown -- never folded into off.
    unknown = partitions["unknown"]
    assert unknown["reject_or_rework"]["numerator"] == 1
    assert section["evidence"] == "read" and section["truncated"] is False


def test_sdlc_metrics_without_any_advisor_evidence_are_all_unknown() -> None:
    for attempts in (None, sdlc_outcome_metrics.AttemptEvidence(available=True)):
        section = _sdlc_aggregate(attempts)["by_advisor_status"]
        assert section["partitions"]["unknown"]["accepted"] == 8
        assert section["partitions"]["off"]["accepted"] == 0
        assert section["partitions"]["off"]["cost_state"] == "UNMEASURED"
    assert _sdlc_aggregate(None)["by_advisor_status"]["evidence"] == "UNKNOWN"


def test_read_attempt_evidence_collects_advisor_rows_and_rejects_a_legacy_cache(
    tmp_path: Path,
) -> None:
    logs = tmp_path / "runtime" / "process_logs"
    logs.mkdir(parents=True)
    ledger = logs / "process_events.jsonl"
    lines = [
        {"request_id": "R-1", "task_id": "T-1", "state": "running",
         "reasoning_effort": None, "advisor_status": "advisor_applied:opus"},
        {"request_id": "R-2", "task_id": "T-2", "state": "running", "advisor_status": None},
        {"request_id": "R-3", "task_id": "T-3", "state": "running"},  # legacy launch
        {"request_id": "R-4", "detail": {"advisor_status": "advisor_off"}},  # nested only
    ]
    ledger.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    cache = sdlc_outcome_metrics._segment_cache_path(ledger)
    assert cache is not None
    # A cache entry written before advisor rows were collected is never served.
    info = ledger.lstat()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({
        "version": sdlc_outcome_metrics._SEGMENT_CACHE_VERSION,
        "segments": {os.path.abspath(ledger): {
            "size": info.st_size, "mtime_ns": info.st_mtime_ns, "ino": info.st_ino,
            "row_limit": sdlc_outcome_metrics.MAX_LEDGER_ROW_BYTES,
            "committed": info.st_size, "committed_oversized": 0, "oversized": 0,
            "discarded_tail": False, "rows": [], "review_ready": [],
        }},
    }), encoding="utf-8")

    evidence = sdlc_outcome_metrics.read_attempt_evidence(ledger)

    assert list(evidence.advisor_rows) == [
        {"request_id": "R-1", "advisor_status": "advisor_applied:opus"},
        {"request_id": "R-2", "advisor_status": None},
    ]
    assert evidence.advisor_rows_truncated is False
    assert evidence.bytes_scanned == info.st_size
    saved = json.loads(cache.read_text(encoding="utf-8"))["segments"]
    [entry] = saved.values()
    assert entry["advisor"] == list(evidence.advisor_rows)
    # The rewritten cache now serves the same advisor rows without a read.
    again = sdlc_outcome_metrics.read_attempt_evidence(ledger)
    assert again.advisor_rows == evidence.advisor_rows
    assert again.bytes_scanned == 0


def test_advisor_row_bound_keeps_the_newest_rows_of_the_boundary_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = tmp_path / "runtime" / "process_logs"
    logs.mkdir(parents=True)
    ledger = logs / "process_events.jsonl"
    lines = [
        {"request_id": f"R-{n}", "task_id": f"T-{n}", "state": "running",
         "advisor_status": "advisor_off"}
        for n in (1, 2, 3)
    ]
    ledger.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    monkeypatch.setattr(sdlc_outcome_metrics, "MAX_LEDGER_ROWS", 2)

    evidence = sdlc_outcome_metrics.read_attempt_evidence(ledger)

    assert [row["request_id"] for row in evidence.advisor_rows] == ["R-2", "R-3"]
    assert evidence.advisor_rows_truncated is True


def _usage(task_id: str, status: Any, *, cost: float | None = 0.1) -> dict[str, Any]:
    row: dict[str, Any] = {
        "task_id": task_id,
        "role": "worker",
        "model": "claude-sonnet-5-5",
        "total_tokens": 100,
        "cost_usd": cost or 0.0,
        "cost_known": cost is not None,
    }
    if status != "absent":
        row["advisor_status"] = status
    return row


def test_cost_per_accepted_outcome_partitions_the_matched_population_by_advisor() -> None:
    usage = [
        _usage("OPUS-A", "advisor_applied:opus", cost=0.5),
        _usage("OPUS-R", "advisor_applied:opus", cost=0.2),
        _usage("OPUS-R", "advisor_applied:opus", cost=0.3),  # a rework attempt
        _usage("OFF-A", "advisor_off", cost=0.4),
        _usage("SKIP-R", "advisor_skipped:executor_model_unknown", cost=0.1),
        _usage("NA-A", "not_applicable", cost=0.2),
        _usage("LEGACY-A", "absent", cost=0.3),  # a row built before the field existed
        _usage("NULL-A", None, cost=None),
        _usage("MIXED-A", "advisor_off", cost=0.1),
        _usage("MIXED-A", "advisor_applied:sonnet", cost=0.1),
        _usage("UNMATCHED", "advisor_applied:opus", cost=9.0),  # no decision
    ]
    decisions = {
        "OPUS-A": {"decision": "accepted"},
        "OPUS-R": {"decision": "rejected"},
        "OFF-A": {"decision": "accepted"},
        "SKIP-R": {"decision": "rejected"},
        "NA-A": {"decision": "accepted"},
        "LEGACY-A": {"decision": "accepted"},
        "NULL-A": {"decision": "accepted"},
        "MIXED-A": {"decision": "accepted"},
    }
    cards = [{"task_id": task_id, "project_context": {"task_type": "code"}} for task_id in decisions]

    view = cost_ledger.cost_per_accepted_outcome_view(usage, decisions, cards)
    section = view["by_advisor_status"]
    partitions = section["partitions"]
    route = view["routes"]["sonnet"]["unknown"]["code"]["unknown"]

    # Same matched denominator as the existing route partition.
    assert section["denominator"] == route["matched_decided_tasks"] == 8
    assert list(partitions) == [*sdlc_outcome_metrics.ADVISOR_PARTITIONS, "mixed"]
    assert {name: part["matched_decided_tasks"] for name, part in partitions.items()} == {
        "off": 1, "opus": 2, "sonnet": 0, "skipped": 1, "not_applicable": 1,
        "unknown": 2, "mixed": 1,
    }
    opus = partitions["opus"]
    assert (opus["accepted_outcomes"], opus["rejected_outcomes"]) == (1, 1)
    assert (opus["rejection_rate"], opus["rework_rate"]) == (0.5, 0.5)
    assert opus["total_cost_usd"] == 1.0
    assert (opus["state"], opus["cost_per_accepted_outcome_usd"]) == ("MEASURED", 1.0)
    assert partitions["off"]["cost_per_accepted_outcome_usd"] == 0.4
    skipped = partitions["skipped"]
    assert (skipped["state"], skipped["cost_per_accepted_outcome_usd"]) == ("UNMEASURED", None)
    assert skipped["rejection_rate"] == 1.0
    # Legacy rows are unknown, never off; one unknown-cost attempt fails the bucket closed.
    unknown = partitions["unknown"]
    assert unknown["accepted_outcomes"] == 2
    assert (unknown["state"], unknown["cost_per_accepted_outcome_usd"]) == ("UNKNOWN", None)
    empty = partitions["sonnet"]
    assert (empty["state"], empty["rejection_rate"], empty["rework_rate"]) == (
        "UNMEASURED", None, None,
    )
    # The existing route partition is unchanged by the new one.
    assert route["accepted_outcomes"] == 6 and route["rejected_outcomes"] == 2


def test_cost_ledger_reads_the_advisor_status_from_the_running_event() -> None:
    running = {
        "task_id": "T", "request_id": "R", "state": "running",
        "advisor_status": "advisor_applied:sonnet", "worker_argv": ["x"] * 3,
    }
    exited = {"task_id": "T", "request_id": "R", "state": "exited", "usage": {"cost_usd": 0.1}}
    projected = [cost_ledger._project_process_event(event) for event in (running, exited)]
    assert "worker_argv" not in projected[0]
    merged = cost_ledger._merge_process_events(*projected)
    # A later lifecycle event carries no decision, so the launch's own one survives the merge.
    assert merged["advisor_status"] == "advisor_applied:sonnet"
    assert merged["state"] == "exited"


def test_accepted_cost_joins_the_terminal_review_ready_usage_without_a_receipt(
    tmp_path: Path,
) -> None:
    """A Claude attempt has no VS Code LM receipt; its cost is on its review_ready event."""

    logs = tmp_path / "runtime" / "process_logs"
    logs.mkdir(parents=True)
    ledger = logs / "process_events.jsonl"

    def terminal(request_id: str, task_id: str, usage: dict[str, Any]) -> dict[str, Any]:
        # The isolated finalization's terminal event, as aiworkhub_agent_task_status surfaces it.
        return {
            "request_id": request_id, "task_id": task_id, "state": "review_ready",
            "finished_at": "2026-11-30T00:00:00Z", "finalization_duration_ms": 1200.0,
            "usage": usage,
        }

    observed = {
        "cost_observed": True, "cost_usd": 0.530152, "usage_observed": True,
        "total_tokens_observed": True, "total_tokens": 4321,
    }
    lines = [
        {"request_id": "R-OFF1", "task_id": "OFF1", "state": "running",
         "advisor_status": "advisor_off"},
        {"request_id": "R-SON1", "task_id": "SON1", "state": "running",
         "advisor_status": "advisor_applied:sonnet"},
        terminal("R-OFF1", "OFF1", observed),
        # Usage present but the price was never observed: UNKNOWN, never a zero cost.
        terminal("R-SON1", "SON1", {"cost_observed": False, "cost_usd": 0.0}),
    ]
    ledger.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")

    evidence = sdlc_outcome_metrics.read_attempt_evidence(ledger)

    assert evidence.rows == ()  # no reasoning_context_attempt receipt on any line
    [ready] = [row for row in evidence.review_ready_rows if row["request_id"] == "R-OFF1"]
    assert ready["usage"]["cost_usd"] == 0.530152 and ready["usage"]["cost_observed"] is True
    partitions = _sdlc_aggregate(evidence)["by_advisor_status"]["partitions"]

    off = partitions["off"]
    assert off["accepted"] == 1
    assert off["accepted_attempt_cost_usd"]["numerator"] == 0.530152
    assert off["accepted_attempt_cost_usd"]["unknown"] == 0
    assert (off["cost_state"], off["cost_per_accepted_outcome_usd"]) == ("MEASURED", 0.530152)
    sonnet = partitions["sonnet"]
    assert sonnet["accepted"] == 1
    assert sonnet["accepted_attempt_cost_usd"]["unknown"] == 1
    assert (sonnet["cost_state"], sonnet["cost_per_accepted_outcome_usd"]) == ("UNKNOWN", None)
    # Accepted requests with no terminal row at all stay UNKNOWN too.
    unknown = partitions["unknown"]
    assert unknown["accepted_attempt_cost_usd"]["unknown"] == unknown["accepted"] == 6
    assert unknown["cost_state"] == "UNKNOWN"


# ---------------------------------------------------------------------------
# 4. NF-2026-01095: per-attempt advisor calls, advisor cost share, reviewer findings.
# ---------------------------------------------------------------------------


def _advisor_block(block_id: str) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "id": f"msg-{block_id}", "model": "claude-sonnet-5-5",
            "content": [
                {"type": "server_tool_use", "id": block_id, "name": "advisor", "input": {}},
                {"type": "advisor_tool_result", "tool_use_id": block_id, "content": "plan"},
            ],
        },
    }


def _result(model_usage: dict[str, Any] | None) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "result", "subtype": "success", "total_cost_usd": 0.35,
        # The CLI's own server_tool_use counter never counts advisor calls.
        "usage": {"input_tokens": 100, "output_tokens": 40,
                  "server_tool_use": {"web_search_requests": 0}},
    }
    if model_usage is not None:
        event["modelUsage"] = model_usage
    return event


_MODEL_USAGE = {
    "claude-sonnet-5-5": {"inputTokens": 100, "outputTokens": 40, "costUSD": 0.1},
    "claude-opus-5-5": {"inputTokens": 2000, "outputTokens": 400, "costUSD": 0.25},
}


def test_two_advisor_server_tool_uses_count_two_calls_and_split_the_opus_cost(
    tmp_path: Path,
) -> None:
    events = [
        _INIT, _advisor_block("srvtoolu_1"), _ASSISTANT,
        _advisor_block("srvtoolu_2"),
        _advisor_block("srvtoolu_2"),  # the same block re-emitted counts once
        _result(_MODEL_USAGE),
    ]
    summary = provider_usage.read_provider_usage(_write_stream(tmp_path / "s.jsonl", events))

    assert summary["advisor_call_count"] == 2
    assert summary["advisor_model"] == "claude-opus-5-5"
    assert summary["advisor_cost_usd"] == pytest.approx(0.25)
    # The attempt's total cost is unchanged; the advisor share is a split of it.
    assert summary["cost_usd"] == pytest.approx(0.35)


def test_advisor_cost_share_is_unknown_when_the_model_entry_is_ambiguous(
    tmp_path: Path,
) -> None:
    ambiguous = {**_MODEL_USAGE, "claude-haiku-5-5": {"costUSD": 0.01}}
    path = _write_stream(
        tmp_path / "s.jsonl", [_INIT, _advisor_block("srvtoolu_1"), _result(ambiguous)]
    )
    summary = provider_usage.read_provider_usage(path)
    assert summary["advisor_call_count"] == 1
    assert summary["advisor_cost_usd"] is None
    # The applied alias singles the advisor's entry out.
    hinted = provider_usage.read_provider_usage(path, advisor_model="opus")
    assert hinted["advisor_cost_usd"] == pytest.approx(0.25)
    # Advisor calls with no modelUsage at all: the share stays UNKNOWN, never 0.
    bare = provider_usage.read_provider_usage(
        _write_stream(tmp_path / "b.jsonl", [_INIT, _advisor_block("x"), _result(None)])
    )
    assert (bare["advisor_call_count"], bare["advisor_cost_usd"]) == (1, None)


def test_an_advisor_applied_stream_without_calls_is_an_observed_zero(tmp_path: Path) -> None:
    summary = provider_usage.read_provider_usage(_write_stream(
        tmp_path / "s.jsonl",
        [_INIT, _ASSISTANT, _result({"claude-sonnet-5-5": {"costUSD": 0.1}})],
    ))
    assert summary["advisor_call_count"] == 0
    assert summary["advisor_cost_usd"] == 0.0


def test_zero_advisor_calls_never_attribute_a_background_model_cost(tmp_path: Path) -> None:
    # The CLI routinely lists a background Haiku next to the executor; with no
    # advisor call its cost must not be reported as the advisor's share.
    usage = {
        "claude-sonnet-5-5": {"costUSD": 0.1},
        "claude-haiku-5-5": {"inputTokens": 50, "outputTokens": 5, "costUSD": 0.01},
    }
    summary = provider_usage.read_provider_usage(
        _write_stream(tmp_path / "s.jsonl", [_INIT, _ASSISTANT, _result(usage)])
    )
    assert summary["advisor_call_count"] == 0
    assert summary["advisor_cost_usd"] == 0.0
    assert summary["advisor_model"] == ""


def test_one_advisor_call_without_hint_takes_the_lone_opus_share(tmp_path: Path) -> None:
    summary = provider_usage.read_provider_usage(
        _write_stream(
            tmp_path / "s.jsonl", [_INIT, _advisor_block("srvtoolu_1"), _result(_MODEL_USAGE)]
        )
    )
    assert summary["advisor_call_count"] == 1
    assert summary["advisor_model"] == "claude-opus-5-5"
    assert summary["advisor_cost_usd"] == pytest.approx(0.25)


def test_review_findings_count_ignores_a_non_list_findings_value() -> None:
    reports = [{"findings": 5}, {"findings": [{"id": "a"}, {"id": "b"}]}, {"findings": None}]
    card: dict[str, Any] = {"reviewer_reports": reports}
    for key in reversed(sdlc_outcome_metrics._REVIEWER_REPORTS_PATHS[-1]):
        card = {key: card}
    assert sdlc_outcome_metrics.review_findings_count(card) == 2
    only_bad: dict[str, Any] = {"reviewer_reports": [{"findings": 5}]}
    for key in reversed(sdlc_outcome_metrics._REVIEWER_REPORTS_PATHS[-1]):
        only_bad = {key: only_bad}
    assert sdlc_outcome_metrics.review_findings_count(only_bad) == 0


@pytest.mark.parametrize("stream", ["no_terminal_result", "garbage", "missing_file"])
def test_an_unparseable_stream_records_null_advisor_calls(tmp_path: Path, stream: str) -> None:
    path = tmp_path / "s.jsonl"
    if stream == "no_terminal_result":
        _write_stream(path, [_INIT, _advisor_block("srvtoolu_1")])
    elif stream == "garbage":
        path.write_text("not json at all\n{broken", encoding="utf-8")
    summary = provider_usage.read_provider_usage(path)
    assert summary["advisor_call_count"] is None
    assert summary["advisor_cost_usd"] is None


def test_cost_ledger_carries_the_advisor_calls_next_to_the_advisor_status() -> None:
    running = {"task_id": "T", "request_id": "R", "state": "running",
               "advisor_status": "advisor_applied:opus"}
    exited = {
        "task_id": "T", "request_id": "R", "state": "review_ready",
        "usage": {"cost_observed": True, "cost_usd": 0.35,
                  "advisor_call_count": 2, "advisor_cost_usd": 0.25, "usage_samples": [1]},
    }
    projected = [cost_ledger._project_process_event(event) for event in (running, exited)]
    assert projected[1]["usage"]["advisor_call_count"] == 2
    assert "usage_samples" not in projected[1]["usage"]
    merged = cost_ledger._merge_process_events(*projected)
    matched = {**merged, **merged["usage"]}  # as _matching_process_event joins them
    assert matched["advisor_status"] == "advisor_applied:opus"
    assert provider_usage.observed_advisor_call_count(matched) == 2
    assert provider_usage.observed_advisor_cost_usd(matched) == 0.25
    # A legacy event without the fields, or a malformed value, is UNKNOWN -- never 0.
    for legacy in ({}, {"advisor_call_count": True}, {"advisor_call_count": -1},
                   {"advisor_cost_usd": "0.2"}, None):
        assert provider_usage.observed_advisor_call_count(legacy) is None
        assert provider_usage.observed_advisor_cost_usd(legacy) is None


def _reviewed_card(findings: int | None) -> dict[str, Any]:
    card: dict[str, Any] = {"project_context": {"task_type": "code"}}
    if findings is not None:
        card["terminal_review"] = {"evidence": {"quality_gate": {"quality_verdict": {
            "reviewer_reports": [
                {"lens": "correctness", "findings": [{"id": n} for n in range(findings)]},
                {"lens": "security", "findings": []},
            ],
        }}}}
    return card


def _ready(task_id: str, calls: int | None, advisor_cost: float | None) -> dict[str, Any]:
    usage: dict[str, Any] = {"cost_observed": True, "cost_usd": 0.5}
    if calls is not None:
        usage["advisor_call_count"] = calls
    if advisor_cost is not None:
        usage["advisor_cost_usd"] = advisor_cost
    return {"request_id": f"R-{task_id}", "task_id": task_id,
            "finished_at": "2026-12-02T00:00:00Z", "usage": usage}


def test_partition_aggregates_advisor_calls_and_reviewer_findings() -> None:
    events, order, advisor_rows = _sdlc_fixture()
    attempts = sdlc_outcome_metrics.AttemptEvidence(
        available=True,
        advisor_rows=tuple(advisor_rows),
        review_ready_rows=(
            _ready("OPUS1", 2, 0.25), _ready("OPUS2", 1, 0.1),
            _ready("OFF1", 0, 0.0), _ready("SKIP1", 0, 0.0),
            _ready("SON1", None, None),  # a legacy terminal event: calls unrecorded
        ),
    )
    cards = {
        "OPUS1": _reviewed_card(2), "OPUS2": _reviewed_card(1),
        "OFF1": _reviewed_card(3), "SKIP1": _reviewed_card(0),
        "SON1": _reviewed_card(None),  # never reviewed: findings unknown, not 0
    }
    result = sdlc_outcome_metrics.aggregate(
        events, [], repository_id=_REPO,
        cohort=sdlc_outcome_metrics.DecidedTaskCohort(order, frozenset(order)),
        attempts=attempts, task_cards=cards,
    )
    section = result["by_advisor_status"]
    assert section["schema_id"] == "aiworkhub.advisor_outcome_partition.v1"
    partitions = section["partitions"]

    opus = partitions["opus"]
    assert opus["advisor_calls_total"]["numerator"] == 3
    assert opus["advisor_calls_total"]["unknown"] == 0
    assert opus["advisor_calls_per_attempt"] == 1.5
    assert opus["advisor_cost_usd"]["numerator"] == 0.35
    assert opus["reviewer_findings_total"]["numerator"] == 3
    assert opus["reviewer_findings_per_accepted_task"] == 1.5

    off = partitions["off"]
    assert (off["advisor_calls_total"]["numerator"], off["advisor_calls_per_attempt"]) == (0, 0.0)
    assert off["reviewer_findings_per_accepted_task"] == 3.0
    skipped = partitions["skipped"]
    assert (skipped["advisor_calls_per_attempt"], skipped["advisor_cost_usd"]["numerator"]) == (
        0.0, 0.0,
    )
    assert skipped["reviewer_findings_per_accepted_task"] == 0.0

    # Unrecorded calls or findings are UNKNOWN (None), never a faked 0.
    sonnet = partitions["sonnet"]
    assert sonnet["advisor_calls_total"]["numerator"] is None
    assert sonnet["advisor_calls_total"]["unknown"] == 1
    assert sonnet["advisor_calls_per_attempt"] is None
    assert sonnet["reviewer_findings_per_accepted_task"] is None
    unknown = partitions["unknown"]
    assert unknown["advisor_calls_per_attempt"] is None
    assert unknown["reviewer_findings_total"]["unknown"] == unknown["accepted"] == 2
    # No acceptance in the fixture carries timestamps: wall clock is UNKNOWN too.
    assert "wall_clock_seconds_per_accepted_task" not in opus
    empty = sdlc_outcome_metrics._advisor_outcomes({}, attempts, population_cut=False)
    assert empty["partitions"]["opus"]["advisor_calls_per_attempt"] is None


def test_review_ready_usage_keeps_the_advisor_fields_through_the_ledger_read(
    tmp_path: Path,
) -> None:
    logs = tmp_path / "runtime" / "process_logs"
    logs.mkdir(parents=True)
    ledger = logs / "process_events.jsonl"
    line = {**_ready("OPUS1", 2, 0.25), "state": "review_ready",
            "finalization_duration_ms": 10.0}
    ledger.write_text(json.dumps(line) + "\n", encoding="utf-8")

    evidence = sdlc_outcome_metrics.read_attempt_evidence(ledger)

    [ready] = evidence.review_ready_rows
    assert ready["usage"]["advisor_call_count"] == 2
    assert ready["usage"]["advisor_cost_usd"] == 0.25
    # A cache written before the fields were projected is never served.
    assert sdlc_outcome_metrics._SEGMENT_CACHE_VERSION >= 5


def test_read_task_cards_extracts_the_reviewer_reports() -> None:
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE tasks (task_id TEXT, card_json TEXT)")
    reviewed = {**_reviewed_card(2), "topic": "t", "risk_tier": "low"}
    conn.executemany("INSERT INTO tasks VALUES (?, ?)", [
        ("A", json.dumps(reviewed)),
        ("B", json.dumps({"topic": "t", "risk_tier": "low"})),
    ])
    evidence = sdlc_outcome_metrics.read_task_cards(conn, ["A", "B"])
    assert evidence.available is True
    assert sdlc_outcome_metrics._reviewer_findings(evidence, "A") == 2
    assert sdlc_outcome_metrics._reviewer_findings(evidence, "B") is None
    assert sdlc_outcome_metrics._reviewer_findings(evidence, "MISSING") is None
