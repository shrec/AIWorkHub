"""NF-2026-00949: a native CLI request's arm comes from its launch event's effort receipt."""

from __future__ import annotations

import json

from aiworkhub import sdlc_outcome_metrics, task_engine

REPO = "repo-one"
EFFORT = {
    "applied": True,
    "applied_key": "high",
    "context_capacity": 1000000,
    "difficulty": "standard",
    "flag_emitted": True,
    "profile": "canonical_high",
    "provider_family": "claude",
    "status": "applied",
}
CARDS = {"T1": {"topic": "x", "risk_tier": "low", "project_context": {"task_type": "code"}}}
USAGE = {
    "cost_observed": True, "cost_usd": 0.5,
    "total_tokens_observed": True, "total_tokens": 1234,
}


def _accept_event(task_id: str, request_id: str):
    hashes = {"fixed.txt": "a" * 64}
    unsigned = {
        "schema_id": task_engine.ACCEPTED_OUTCOME_RECEIPT_SCHEMA,
        "task_id": task_id,
        "request_id": request_id,
        "claim_epoch": 1,
        "base_oid": "base",
        "promoted_paths": ["fixed.txt"],
        "changed_path_hashes": hashes,
        "attempt_artifact_manifest_id": "b" * 64,
        "repository_revision": "sha256:" + task_engine._canonical_json_hash({
            "base_oid": "base", "changed_path_hashes": hashes
        }),
    }
    receipt = {**unsigned, "receipt_id": "sha256:" + task_engine._canonical_json_hash(unsigned)}
    return {
        "event_id": 1,
        "task_id": task_id,
        "event": "accept_review",
        "payload": {"request_id": request_id, "accepted_outcome_receipt": receipt},
    }


def _launch(task_id="T1", request_id="R1", **changes):
    row = {
        "request_id": request_id, "task_id": task_id, "state": "running",
        "adapter_id": "claude_cli", "model": "claude-x", "timestamp": "2026-01-01T00:00:00Z",
        "reasoning_effort": dict(EFFORT),
    }
    return {**row, **changes}


def _ready(task_id="T1", request_id="R1"):
    return {
        "request_id": request_id, "task_id": task_id, "state": "review_ready",
        "finished_at": "2026-01-01T00:10:00Z", "finalization_duration_ms": 5,
        "usage": dict(USAGE),
    }


def _comparison(attempts):
    result = sdlc_outcome_metrics.aggregate(
        [_accept_event("T1", "R1")], [], repository_id=REPO, attempts=attempts,
        task_cards=CARDS,
    )
    return result["reasoning_context_outcome_comparison"]


def _evidence(launch_rows):
    return sdlc_outcome_metrics.AttemptEvidence(
        available=True,
        launch_rows=tuple(launch_rows),
        review_ready_rows=(sdlc_outcome_metrics._project_review_ready_row(_ready()),),
    )


def _projected(row):
    return sdlc_outcome_metrics._project_launch_row(row)


def _write_ledger(log, rows):
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_native_launch_receipt_makes_the_request_matchable():
    comparison = _comparison(_evidence([_projected(_launch())]))
    assert comparison["population"]["joined"] == 1
    assert comparison["population"]["excluded"] == {}
    assert comparison["population"]["option_status_counts"] == {"applied": 1}
    (cohort,) = comparison["cohorts"]
    assert cohort["route"] == "claude_cli"
    assert cohort["model"] == "claude-x"
    assert cohort["task_family"] == "code"
    assert cohort["risk_tier"] == "low"
    assert cohort["effort_setting"] == {
        "requested_profile": "canonical_high",
        "option_status": "applied",
        "option_key": "effort",
        "option_value": "high",
    }
    assert "0.5" in json.dumps(cohort["metrics"]["accepted_attempt_cost_usd"])
    capacity = cohort["metrics"]["context_capacity"]
    assert capacity["sources"] == {"native_launch_receipt": 1}
    assert capacity["tokens_max"] == 1000000


def test_a_ready_row_without_any_launch_effort_stays_not_written_by_route():
    assert _comparison(_evidence([]))["population"]["excluded"] == {
        "attempt_receipt_not_written_by_route": 1
    }


def test_a_launch_row_of_another_task_is_foreign():
    comparison = _comparison(_evidence([_projected(_launch(task_id="T2"))]))
    assert comparison["population"]["excluded"] == {"attempt_identity_foreign": 1}
    assert comparison["population"]["joined"] == 0


def test_an_effort_that_was_not_applied_never_makes_an_arm():
    for applied in (False, None, "true", 1):
        effort = {**EFFORT, "applied": applied}
        comparison = _comparison(_evidence([_projected(_launch(reasoning_effort=effort))]))
        assert comparison["population"]["joined"] == 0
        assert comparison["population"]["excluded"] == {"attempt_receipt_malformed": 1}


def test_an_incomplete_or_unknown_effort_is_malformed_not_guessed():
    for changes in (
        {"applied_key": None}, {"profile": ""}, {"status": None}, {"provider_family": "other"},
    ):
        effort = {**EFFORT, **changes}
        comparison = _comparison(_evidence([_projected(_launch(reasoning_effort=effort))]))
        assert comparison["population"]["joined"] == 0
        assert comparison["population"]["excluded"] == {"attempt_receipt_malformed": 1}


def test_a_non_mapping_reasoning_effort_never_makes_an_arm():
    comparison = _comparison(_evidence([_launch(reasoning_effort="high")]))
    assert comparison["population"]["joined"] == 0
    assert comparison["population"]["excluded"] == {"attempt_receipt_malformed": 1}


def test_a_launch_row_of_another_request_is_not_this_requests_arm():
    comparison = _comparison(_evidence([_projected(_launch(request_id="R9"))]))
    assert comparison["population"]["excluded"] == {"attempt_receipt_not_written_by_route": 1}


def test_a_real_ledger_file_yields_the_launch_rows_it_holds(tmp_path):
    log = tmp_path / "process_logs" / "process_events.jsonl"
    _write_ledger(log, [
        _launch(),
        # Only a running launch event carries the arm; a terminal event's copy is not read.
        {**_launch(request_id="R7"), "state": "failed"},
        {"request_id": "R8", "state": "running", "reasoning_effort": "high"},
        _ready(),
    ])
    for _ in range(2):  # the second read is served from the persisted segment cache
        attempts = sdlc_outcome_metrics.read_attempt_evidence(log)
        assert [row["request_id"] for row in attempts.launch_rows] == ["R1"]
        assert not attempts.truncated
        assert len(attempts.review_ready_rows) == 1
        comparison = _comparison(attempts)
        assert comparison["population"]["joined"] == 1
        assert comparison["cohorts"][0]["effort_setting"]["option_value"] == "high"


def test_a_cut_ledger_reads_launch_rows_within_the_same_byte_bound(tmp_path):
    log = tmp_path / "process_logs" / "process_events.jsonl"
    filler = [{"request_id": f"X{i}", "state": "queued"} for i in range(50)]
    _write_ledger(log, [_launch(request_id="OLD"), *filler, _launch()])
    attempts = sdlc_outcome_metrics.read_attempt_evidence(log, byte_bound=1500)
    assert attempts.truncated
    assert attempts.bytes_scanned <= 1500
    assert [row["request_id"] for row in attempts.launch_rows] == ["R1"]
