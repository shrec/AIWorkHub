"""NF-2026-03328: quality metrics read reviewer findings where the accepted verdict stores them.

The accepted verdict (accept_evidence) carries the reviewer reports; the terminal verdict is
written before any reviewer runs, so its list is empty and is read only as a fallback.
"""

from __future__ import annotations

import json
import sqlite3

from aiworkhub import server, sdlc_outcome_metrics


def _accepted_verdict(reports):
    return {"accept_evidence": {"quality_gate": {"quality_verdict": {"reviewer_reports": reports}}}}


def _terminal_verdict(reports):
    return {
        "terminal_review": {
            "evidence": {"quality_gate": {"quality_verdict": {"reviewer_reports": reports}}}
        }
    }


def test_findings_come_from_the_accepted_verdict_over_the_empty_terminal_list():
    reports = [{"findings": [{"id": 1}, {"id": 2}]}, {"findings": [{"id": 3}]}]
    card = {**_accepted_verdict(reports), **_terminal_verdict([])}

    assert sdlc_outcome_metrics.review_findings_count(card) == 3
    assert server._review_findings_count(card) == 3
    assert sdlc_outcome_metrics.review_findings_count({}) is None
    assert sdlc_outcome_metrics.review_findings_count(_terminal_verdict([])) is None
    assert sdlc_outcome_metrics.review_findings_count(_terminal_verdict([{"findings": [{}]}])) == 1


def test_stored_card_reports_are_read_from_both_paths(tmp_path):
    shape = {"topic": "t", "risk_tier": "low", "project_context": {"task_type": "code"}}
    cards = {
        "A1": {**shape, **_accepted_verdict([{"findings": [{}, {}, {}]}]), **_terminal_verdict([])},
        "B1": {**shape, **_terminal_verdict([{"findings": [{}]}])},
        "C1": dict(shape),
    }
    conn = sqlite3.connect(str(tmp_path / "tasks.db"))
    try:
        conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, card_json TEXT)")
        conn.executemany(
            "INSERT INTO tasks (task_id, card_json) VALUES (?, ?)",
            [(task_id, json.dumps(card)) for task_id, card in cards.items()],
        )
        conn.commit()
        evidence = sdlc_outcome_metrics.read_task_cards(conn, list(cards))
    finally:
        conn.close()

    assert evidence.available
    counts = {
        task_id: sdlc_outcome_metrics.review_findings_count(evidence.cards[task_id])
        for task_id in cards
    }
    assert counts == {"A1": 3, "B1": 1, "C1": None}
