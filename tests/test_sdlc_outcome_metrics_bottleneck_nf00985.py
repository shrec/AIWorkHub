"""NF-2026-00985: SDLC outcome metrics must locate bottlenecks truthfully."""

from __future__ import annotations

import json
import sqlite3

from aiworkhub import needfix_store, sdlc_outcome_metrics, task_engine

REPO = "repo-one"


def _signed_receipt(task_id: str, request_id: str, **optional):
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
        **optional,
    }
    return {**unsigned, "receipt_id": "sha256:" + task_engine._canonical_json_hash(unsigned)}


def _accept_event(event_id: int, task_id: str, request_id: str, receipt=None):
    return {
        "event_id": event_id,
        "task_id": task_id,
        "event": "accept_review",
        "payload": {
            "request_id": request_id,
            "accepted_outcome_receipt": receipt or _signed_receipt(task_id, request_id),
        },
    }


def test_reviewer_children_never_take_a_cohort_slot():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE task_events(event_id INTEGER PRIMARY KEY, task_id TEXT, event TEXT, "
        "payload_json TEXT, created_at TEXT)"
    )
    # The newest accepts are all reviewer children; the cap is smaller than their count.
    # ``_`` is a LIKE wildcard: a card that merely resembles the prefix is a real card.
    ids = [
        "T1", "T2", "T3", "QUALITYXREVIEWXlookalike",
        "QUALITY_REVIEW_A", "QUALITY_REVIEW_B", "QUALITY_REVIEW_C",
    ]
    for index, task_id in enumerate(ids, start=1):
        conn.execute(
            "INSERT INTO task_events VALUES (?, ?, 'accept_review', ?, '2026-01-01T00:00:00Z')",
            (index, task_id, json.dumps({"request_id": f"R-{task_id}"})),
        )
    rows, cohort = sdlc_outcome_metrics.read_decided_task_cohort(conn, 3)
    assert cohort.selected == ("QUALITYXREVIEWXlookalike", "T3", "T2")
    assert all(not row["task_id"].startswith("QUALITY_REVIEW_") for row in rows)


def test_aggregate_does_not_count_reviewer_cards_by_id_or_topic():
    events = [
        _accept_event(1, "T1", "R1"),
        _accept_event(2, "T2", "R2"),
        _accept_event(3, "QUALITY_REVIEW_X", "R3"),
        _accept_event(4, "T3", "R4"),
    ]
    cohort = sdlc_outcome_metrics.DecidedTaskCohort(
        ("T3", "QUALITY_REVIEW_X", "T2", "T1"), frozenset({"T1", "T2", "T3", "QUALITY_REVIEW_X"})
    )
    result = sdlc_outcome_metrics.aggregate(
        events, [], repository_id=REPO, cohort=cohort,
        task_cards={"T2": {"topic": "quality_review"}, "T1": {"topic": "x"}},
    )
    assert result["decided_task_cohort"]["selected"] == 2
    assert result["decided_task_cohort"]["complete"] == 2
    assert result["first_pass_acceptance"]["denominator"] == 2
    assert result["first_pass_acceptance"]["evidence_total"] == 2
    assert result["auto_accepted"]["denominator"] == result["auto_accepted"]["lane_denominator"] == 2
    # Without a cohort the reviewer card is not derived as decided either.
    derived = sdlc_outcome_metrics.aggregate(events, [], repository_id=REPO)
    assert derived["decided_task_cohort"]["selected"] == 3


def test_receipt_with_an_optional_object_is_verified_not_unverified():
    receipt = _signed_receipt("T1", "R1", manager_correction={"amended_paths": []})
    # The store's field set now accepts the optional object (it used to refuse it, which
    # was the miss): the receipt is well formed and the aggregate counts it as verified.
    assert needfix_store.accepted_outcome_receipt_is_well_formed(
        receipt, task_id="T1", request_id="R1"
    )
    result = sdlc_outcome_metrics.aggregate(
        [_accept_event(1, "T1", "R1", receipt)], [], repository_id=REPO
    )
    assert result["decided_task_cohort"]["complete"] == 1
    assert result["decided_task_cohort"]["unknown"] == 0

    tampered = {**receipt, "manager_correction": {"amended_paths": ["evil.txt"]}}
    refused = sdlc_outcome_metrics.aggregate(
        [_accept_event(1, "T1", "R1", tampered)], [], repository_id=REPO
    )
    assert refused["decided_task_cohort"]["complete"] == 0
    assert refused["decided_task_cohort"]["excluded"] == [
        {"task_id": "T1", "reason": "accepted_outcome_unverified"}
    ]
    # An unknown extra field stays refused.
    extra = _signed_receipt("T1", "R1", unexpected={"a": 1})
    unknown = sdlc_outcome_metrics.aggregate(
        [_accept_event(1, "T1", "R1", extra)], [], repository_id=REPO
    )
    assert unknown["decided_task_cohort"]["unknown"] == 1


def _comparison_excluded(attempts):
    result = sdlc_outcome_metrics.aggregate(
        [_accept_event(1, "T1", "R1")], [], repository_id=REPO, attempts=attempts,
        task_cards={"T1": {"topic": "x", "risk_tier": "low"}},
    )
    return result["reasoning_context_outcome_comparison"]["population"]["excluded"]


def test_a_route_without_a_receipt_is_not_reported_missing():
    ready = {"request_id": "R1", "task_id": "T1", "finished_at": "2026-01-01T00:00:00Z"}
    claude_route = sdlc_outcome_metrics.AttemptEvidence(available=True, review_ready_rows=(ready,))
    assert _comparison_excluded(claude_route) == {"attempt_receipt_not_written_by_route": 1}
    # A complete scan that saw nothing of the request is still ``missing``.
    assert _comparison_excluded(sdlc_outcome_metrics.AttemptEvidence(available=True)) == {
        "attempt_receipt_missing": 1
    }


def _ledger_lines(count: int) -> list[str]:
    return [
        json.dumps({
            "request_id": f"R-{index}",
            "reasoning_context_attempt": {"n": index},
            "pad": "x" * 200,
        })
        for index in range(count)
    ]


def test_a_live_segment_larger_than_the_bound_still_yields_its_newest_rows(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    ledger = logs / "process_events.jsonl"
    lines = _ledger_lines(10)
    # Bytes, not text: a Windows text write would turn each ``\n`` into ``\r\n``.
    ledger.write_bytes(("\n".join(lines) + "\n").encode())
    row_bytes = len(lines[0].encode()) + 1
    bound = 3 * row_bytes + row_bytes // 2

    evidence = sdlc_outcome_metrics.read_attempt_evidence(ledger, byte_bound=bound)

    assert [row["request_id"] for row in evidence.rows] == ["R-7", "R-8", "R-9"]
    assert evidence.truncated and "byte_bound" in evidence.truncation_causes
    assert evidence.bytes_scanned <= bound
    assert evidence.segments_scanned == 1
    # A tail read is not the segment's whole content, so it is never cached as such.
    assert not (tmp_path / "cache").exists()
    # ... and the next full read still sees every row.
    full = sdlc_outcome_metrics.read_attempt_evidence(ledger)
    assert len(full.rows) == 10 and not full.truncated


def test_no_older_segment_is_joined_across_a_tail_cut(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    ledger = logs / "process_events.jsonl"
    lines = _ledger_lines(6)
    archive_name = "process_events.20260101T000000Z.jsonl"
    # Bytes, not text: a Windows text write would turn each ``\n`` into ``\r\n``.
    (logs / archive_name).write_bytes(("\n".join(_ledger_lines(2)) + "\n").encode())
    ledger.write_bytes(("\n".join(lines) + "\n").encode())
    row_bytes = len(lines[0].encode()) + 1

    evidence = sdlc_outcome_metrics.read_attempt_evidence(ledger, byte_bound=2 * row_bytes)

    if evidence.segments_total == 2:
        assert [row["request_id"] for row in evidence.rows] == ["R-4", "R-5"]
        assert evidence.segments_scanned == 1
    assert "byte_bound" in evidence.truncation_causes


def test_a_segment_cache_over_its_bound_evicts_the_oldest_entries(monkeypatch):
    def entry(name: str) -> dict:
        return {"rows": [{"request_id": name, "pad": "y" * 500}]}

    entries = {"old": entry("old"), "mid": entry("mid"), "new": entry("new")}
    one = len(json.dumps(entries["new"], separators=(",", ":")))
    monkeypatch.setattr(sdlc_outcome_metrics, "_SEGMENT_CACHE_MAX_BYTES", 64 + 2 * (one + 12))

    kept = sdlc_outcome_metrics._bound_cache_entries(entries)

    assert list(kept) == ["mid", "new"]
    assert sdlc_outcome_metrics._bound_cache_entries(kept) == kept
