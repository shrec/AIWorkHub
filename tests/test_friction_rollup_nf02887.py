import copy

import pytest

from aiworkhub import friction_rollup
from aiworkhub.dashboard_kpis import build_kpi_snapshot
from aiworkhub.friction_rollup import noop_edit_meter, rollup


def _signal(count, tokens=None, seconds=None, bytes_=None):
    return {"count": count, "tokens": tokens, "seconds": seconds, "bytes": bytes_}


def _attempt(task, adapter, state, writes, signals=None, **friction_extra):
    friction = {"verified": True, "signals": signals or {}}
    friction.update(friction_extra)
    return {
        "task_id": task,
        "adapter_id": adapter,
        "state": state,
        "allowed_writes": writes,
        "friction": friction,
    }


def _unmeasured(task, friction=None):
    row = {
        "task_id": task,
        "adapter_id": "claude",
        "state": "accepted",
        "allowed_writes": ["src/a.py"],
    }
    if friction is not None:
        row["friction"] = friction
    return row


def _synthetic():
    return [
        _attempt(
            "A1", "claude", "accepted", ["src/a.py"],
            {
                "repeated_query": _signal(4, tokens=400, seconds=40),
                "reread": _signal(1, tokens=100, seconds=5),
            },
        ),
        _attempt(
            "A2", "claude", "rejected", ["src/b.py"],
            {"repeated_query": _signal(2, tokens=200, seconds=20)},
        ),
        _attempt(
            "A3", "codex", "accepted", ["tests/test_a.py"],
            {
                "repeated_query": _signal(1, tokens=100, seconds=10),
                "slow_validation": _signal(1, tokens=50, seconds=300),
            },
        ),
    ]


def test_rollup_ranks_signals_per_accepted_outcome():
    result = rollup(_synthetic())

    assert result["status"] == "ok"
    assert result["accepted_outcomes"] == 2
    ranking = result["ranking"]
    assert [row["signal"] for row in ranking] == [
        "repeated_query",
        "reread",
        "slow_validation",
    ]
    assert [row["rank"] for row in ranking] == [1, 2, 3]
    # 700 tokens / 2 accepted outcomes; the rejected attempt's cost still counts.
    assert ranking[0]["tokens_per_accepted"] == 350
    assert ranking[0]["seconds_per_accepted"] == 35
    assert ranking[1]["tokens_per_accepted"] == 50
    assert ranking[2]["seconds_per_accepted"] == 150
    assert ranking[2]["tokens_per_accepted"] == 25


def test_rollup_groups_by_area_and_adapter_with_group_denominators():
    result = rollup(_synthetic())

    by_area = {row["group"]: row for row in result["by_area"]}
    assert set(by_area) == {"src", "tests"}
    assert by_area["src"]["accepted_outcomes"] == 1
    assert by_area["src"]["measured_attempts"] == 2
    assert by_area["src"]["signals"][0]["signal"] == "repeated_query"
    assert by_area["src"]["signals"][0]["tokens_per_accepted"] == 600
    assert by_area["tests"]["signals"][0]["tokens_per_accepted"] == 100
    # Most expensive group first.
    assert [row["group"] for row in result["by_area"]] == ["src", "tests"]

    by_adapter = {row["group"]: row for row in result["by_adapter"]}
    assert set(by_adapter) == {"claude", "codex"}
    assert by_adapter["claude"]["total_tokens_per_accepted"] == 700
    assert by_adapter["codex"]["total_tokens_per_accepted"] == 150
    assert [row["group"] for row in result["by_adapter"]] == ["claude", "codex"]


def test_rollup_is_pure_and_deterministic():
    attempts = _synthetic()
    snapshot = copy.deepcopy(attempts)

    first = rollup(attempts)
    second = rollup(iter(attempts))
    reordered = rollup(list(reversed(attempts)))

    assert attempts == snapshot
    assert first == second == reordered


def test_noop_edit_meter_counts_absent_edit_and_not_landed_edit():
    edits = [
        {"path": "src\\a.py", "start_line": 10, "end_line": 12, "tokens": 30},
        {"path": "src/a.py", "start_line": 50, "end_line": 52, "tokens": 70, "seconds": 4},
        {"path": "src/b.py", "start_line": 1, "end_line": 2},
    ]
    final_diff = {"src/a.py": [[11, 11]], "src/b.py": [[1, 3]]}

    meter = noop_edit_meter(edits, final_diff)

    assert meter["measured"] is True
    assert meter["edits"] == 3
    assert meter["landed_edits"] == 2
    assert meter["noop_edits"] == 1
    assert meter["noop_edit_indices"] == [1]
    assert meter["noop_tokens"] == 70
    assert meter["noop_seconds"] == 4
    assert meter["noop_rate"] == pytest.approx(0.3333, abs=1e-4)


def test_noop_edit_meter_is_unmeasured_without_final_diff():
    meter = noop_edit_meter([{"path": "a.py", "start_line": 1, "end_line": 2}], None)

    assert meter["measured"] is False
    assert meter["noop_edits"] == 0
    assert meter["noop_rate"] is None


def test_rollup_surfaces_noop_edit_signal_from_edits_and_final_diff():
    attempts = [
        _attempt(
            "N1", "claude", "accepted", ["src/a.py"],
            edits=[
                {"path": "src/a.py", "start_line": 1, "end_line": 5, "tokens": 90},
                {"path": "src/a.py", "start_line": 20, "end_line": 25, "tokens": 10},
            ],
            final_diff={"src/a.py": [[20, 22]]},
        ),
    ]

    result = rollup(attempts)

    assert result["status"] == "ok"
    assert result["ranking"][0]["signal"] == "noop_edit"
    assert result["ranking"][0]["count"] == 1
    assert result["ranking"][0]["tokens_per_accepted"] == 90
    assert result["noop_edit"] == {
        "attempts_with_edit_telemetry": 1,
        "edits": 2,
        "noop_edits": 1,
        "noop_rate": 0.5,
    }


def test_rollup_with_edits_but_no_final_diff_is_unmeasured():
    attempts = [
        _attempt(
            "N1", "claude", "accepted", ["src/a.py"],
            edits=[{"path": "src/a.py", "start_line": 1, "end_line": 5}],
        ),
    ]

    result = rollup(attempts)

    assert result["status"] == "insufficient_evidence"
    assert result["window"]["unmeasured_attempts"] == 1


def test_rollup_derives_reread_signals_from_read_events():
    event = {
        "path": "src/a.py",
        "content_sha256": "h1",
        "offset": 0,
        "limit": 10,
        "bytes_returned": 100,
    }
    attempts = [
        _attempt(
            "R1", "claude", "accepted", ["src/a.py"],
            read_events=[dict(event), dict(event)],
        )
    ]

    result = rollup(attempts)

    assert result["status"] == "ok"
    row = result["ranking"][0]
    assert row["signal"] == "exact_reread"
    assert row["count"] == 1
    assert row["bytes"] == 100


def test_unmeasured_attempts_are_excluded_and_counted():
    attempts = _synthetic() + [
        _unmeasured("U2", {"verified": False, "signals": {"x": _signal(99, 9999)}}),
        _unmeasured("U3", {"verified": True, "signals": {"x": _signal(-1)}}),
    ]
    attempts.append("not-a-mapping")

    result = rollup(attempts)

    assert result["status"] == "ok"
    window = result["window"]
    assert window["attempts"] == 6
    assert window["measured_attempts"] == 3
    assert window["unmeasured_attempts"] == 3
    assert window["measured_share"] == 0.5
    # The unmeasured 'x' signal never reaches the ranking.
    assert "x" not in [row["signal"] for row in result["ranking"]]
    assert result["accepted_outcomes"] == 2


def test_rollup_with_less_than_half_measured_is_insufficient_and_unranked():
    attempts = _synthetic()[:1] + [_unmeasured("U1"), _unmeasured("U2")]

    result = rollup(attempts)

    assert result["status"] == "insufficient_evidence"
    assert result["reason"] == "measured_share_below_minimum"
    assert result["ranking"] == []
    assert result["by_area"] == []
    assert result["by_adapter"] == []
    assert result["candidates"] == []
    assert result["window"]["measured_attempts"] == 1
    assert result["window"]["unmeasured_attempts"] == 2


def test_rollup_with_exactly_half_measured_is_ranked():
    attempts = _synthetic()[:1] + [_unmeasured("U1")]

    assert rollup(attempts)["status"] == "ok"


def test_rollup_refuses_empty_window_and_missing_accepted_outcome():
    assert rollup([])["status"] == "insufficient_evidence"
    assert rollup([])["reason"] == "empty_window"

    only_rejected = [
        _attempt("A", "claude", "rejected", ["src/a.py"], {"q": _signal(1, 10)})
    ]
    result = rollup(only_rejected)
    assert result["status"] == "insufficient_evidence"
    assert result["ranking"] == []


def test_rollup_bounds_window_and_validates_limits():
    attempts = _synthetic()

    result = rollup(attempts, max_attempts=2)

    assert result["window"]["attempts"] == 2
    assert result["window"]["truncated"] is True
    with pytest.raises(ValueError):
        rollup(attempts, max_attempts=0)
    with pytest.raises(ValueError):
        rollup(attempts, min_measured_share=0)


def test_rollup_returns_structured_candidates_without_drafted_text():
    result = rollup(_synthetic())

    assert result["candidates"]
    allowed = {
        "kind",
        "signal",
        "rank",
        "count",
        "tokens_per_accepted",
        "seconds_per_accepted",
        "measured_attempts",
        "accepted_outcomes",
    }
    for candidate in result["candidates"]:
        assert set(candidate) == allowed
        assert candidate["kind"] == "friction_candidate"
    assert result["candidates"][0]["signal"] == "repeated_query"


def _kpi_snapshot(processes):
    return build_kpi_snapshot(
        process_report={
            "processes": processes,
            "total_requests": len(processes),
            "truncated": False,
        },
        source_graph={},
        project_context={},
        callback_health={},
        cost_totals={},
        process_limit=50,
    )


def test_dashboard_kpis_expose_friction_rollup_block():
    processes = [
        {
            "task_id": "A",
            "state": "accepted",
            "finished_at": "2026-08-01T12:00:00Z",
            "adapter_id": "claude",
            "allowed_writes": ["src/x.py"],
            "ai_infra_context": {
                "friction": {
                    "verified": True,
                    "signals": {"repeated_query": _signal(3, tokens=300)},
                }
            },
        },
        {
            "task_id": "B",
            "state": "processing",
            "finished_at": "2026-08-01T13:00:00Z",
        },
    ]

    block = _kpi_snapshot(processes)["friction_rollup"]

    assert block["schema_id"] == friction_rollup.SCHEMA_ID
    assert block["status"] == "ok"
    # Non-terminal runs are not part of the window.
    assert block["window"]["attempts"] == 1
    assert block["ranking"][0]["tokens_per_accepted"] == 300


def test_dashboard_kpis_report_insufficient_evidence_without_telemetry():
    processes = [
        {
            "task_id": "A",
            "state": "review_ready",
            "finished_at": "2026-08-01T12:00:00Z",
            "adapter_id": "claude",
        }
    ]

    block = _kpi_snapshot(processes)["friction_rollup"]

    assert block["status"] == "insufficient_evidence"
    assert block["ranking"] == []
    assert block["window"]["unmeasured_attempts"] == 1
