"""NF-2026-03385: blocked-card triage matches a sibling by the work it does, not by topic.

``topic`` is a wave label many unrelated cards share, so a later card of the same
topic is no evidence that it replaced a blocked one.  A sibling counts only with the
same work (objective and allowed_writes) or an explicit recorded lineage, and an
operational end state is recovered before the live-sibling rule is consulted.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from aiworkhub import stale_recovery, task_reconciler, task_store

EARLY = "2026-01-01T00:00:00+00:00"
LATE = "2026-02-01T00:00:00+00:00"
TOPIC = "wave"
WORK = {"objective": "Recover the lost worker.", "allowed_writes": ["src/a.py"]}
OTHER_WORK = {"objective": "Something else entirely.", "allowed_writes": ["src/b.py"]}
AUTOMATIC = task_reconciler.OPERATIONAL_RETRY_SUBSTATUSES


@pytest.fixture
def store(tmp_path, monkeypatch):
    db = tmp_path / "tasks.db"
    connection = sqlite3.connect(db)
    connection.executescript(task_store.SCHEMA)
    connection.commit()
    connection.close()
    readiness = task_store.StorageReadiness(True, "ready", "repo", str(db))
    monkeypatch.setattr(task_store, "storage_readiness", lambda root: readiness)
    return db


def _insert(db, task_id, *, status="blocked", substatus=None, created_at=EARLY, **card):
    """Insert one card; a blocked card carries its substatus as worker_status."""
    card = {"task_id": task_id, "topic": TOPIC, **card}
    if substatus:
        card["terminal_substatus"] = substatus
    connection = sqlite3.connect(db)
    connection.execute(
        "INSERT INTO tasks(task_id, topic, status, worker_status, objective, card_json, "
        "created_at, updated_at, archived_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            task_id, card["topic"], status, substatus or status, card.get("objective"),
            json.dumps(card), created_at, created_at, "",
        ),
    )
    connection.commit()
    connection.close()


def _triage(tmp_path):
    result = stale_recovery.build_blocked_triage(
        root=tmp_path, needfix_status=lambda needfix_id: None,
    )
    return {
        row["task_id"]: row for group in result["groups"].values() for row in group
    }


def _candidates(tmp_path, substatuses=AUTOMATIC):
    found, bounds = stale_recovery.relaunch_candidates(
        root=tmp_path, substatuses=frozenset(substatuses), limit=50,
        needfix_status=lambda needfix_id: None,
    )
    return {row["task_id"]: row for _card, row in found}, bounds


def _delta(monkeypatch, verified):
    monkeypatch.setattr(
        "aiworkhub.worker_workspace.has_verified_rework_delta",
        lambda predecessor, *, authority_repo: verified,
    )


def test_a_later_pending_card_of_another_objective_does_not_hide_a_lost_worker(tmp_path, store):
    _insert(store, "LOST", substatus="process_lost", **WORK)
    _insert(store, "UNRELATED", status="pending", created_at=LATE, **OTHER_WORK)

    row = _triage(tmp_path)["LOST"]
    candidates, bounds = _candidates(tmp_path)

    assert row["recommendation"] == "relaunch"
    assert "sibling_task_id" not in row
    assert "retry_terminal" in row["reason"]
    assert list(candidates) == ["LOST"]
    assert bounds["scan_capped"] == []


@pytest.mark.parametrize(
    "other",
    [{"objective": "Another objective."}, {"allowed_writes": ["src/other.py"]}],
    ids=["other-objective", "other-allowed-writes"],
)
@pytest.mark.parametrize("status", ["finished", "pending"])
def test_same_topic_with_different_work_never_matches(tmp_path, store, status, other):
    _insert(store, "OLD", substatus="exited", **WORK)
    _insert(store, "NEW", status=status, created_at=LATE, **{**WORK, **other})

    assert _triage(tmp_path)["OLD"]["recommendation"] == "keep"


def test_a_later_finished_card_with_the_same_work_still_archives(tmp_path, store):
    _insert(store, "LOST", substatus="process_lost", **WORK)
    _insert(store, "DONE", status="finished", created_at=LATE, **WORK)

    row = _triage(tmp_path)["LOST"]

    assert (row["recommendation"], row["sibling_task_id"]) == ("archive", "DONE")
    assert _candidates(tmp_path)[0] == {}


def test_a_later_live_card_with_the_same_work_supersedes_a_non_operational_end_state(
    tmp_path, store,
):
    _insert(store, "OLD", substatus="exited", **WORK)
    _insert(store, "LIVE", status="review", created_at=LATE, **WORK)

    row = _triage(tmp_path)["OLD"]

    assert (row["recommendation"], row["sibling_task_id"]) == ("supersede", "LIVE")


def test_an_operational_end_state_is_recovered_before_the_live_sibling_rule(tmp_path, store):
    _insert(store, "LOST", substatus="process_lost", **WORK)
    _insert(store, "LIVE", status="pending", created_at=LATE, **WORK)

    assert _triage(tmp_path)["LOST"]["recommendation"] == "relaunch"
    assert list(_candidates(tmp_path)[0]) == ["LOST"]


def test_an_explicit_rework_lineage_counts_without_the_same_objective(tmp_path, store):
    _insert(store, "BY-TASK", substatus="exited", **WORK)
    _insert(
        store, "REWORK-1", status="pending", created_at=LATE, **OTHER_WORK,
        rework_predecessor={"task_id": "BY-TASK"},
    )
    _insert(store, "BY-REQUEST", substatus="exited", topic="t2", launch_request_id="req-9", **WORK)
    _insert(
        store, "REWORK-2", status="processing", created_at=LATE, topic="t2", **OTHER_WORK,
        rework_predecessor={"task_id": "elsewhere", "request_id": "req-9"},
    )

    rows = _triage(tmp_path)

    assert (rows["BY-TASK"]["recommendation"], rows["BY-TASK"]["sibling_task_id"]) == (
        "supersede", "REWORK-1",
    )
    assert rows["BY-REQUEST"]["sibling_task_id"] == "REWORK-2"


def test_finalize_failed_names_retry_finalization_and_is_never_retried_automatically(
    tmp_path, store,
):
    _insert(store, "FINALIZE", substatus="finalize_failed", **WORK)

    row = _triage(tmp_path)["FINALIZE"]

    assert row["recommendation"] == "relaunch"
    assert "retry_finalization" in row["reason"] and "retry_terminal" not in row["reason"]
    assert "finalize_failed" in stale_recovery.RELAUNCH_SUBSTATUSES
    assert "finalize_failed" not in AUTOMATIC
    assert _candidates(tmp_path)[0] == {}


@pytest.mark.parametrize("substatus", ["process_lost", "worker_failed", "liveness_lost", "launch_failed"])
def test_the_other_operational_substatuses_name_retry_terminal(tmp_path, store, substatus):
    _insert(store, "OP", substatus=substatus, **WORK)

    row = _triage(tmp_path)["OP"]

    assert row["recommendation"] == "relaunch"
    assert "retry_terminal" in row["reason"] and len(row["reason"]) <= 120


def test_a_process_lost_card_with_a_verified_delta_is_still_offered_to_the_retry(
    tmp_path, store, monkeypatch,
):
    _delta(monkeypatch, True)
    _insert(store, "LOST", substatus="process_lost", rework_predecessor={"task_id": "P-1"}, **WORK)
    _insert(store, "REWORK", substatus="worker_failed", rework_predecessor={"task_id": "P-2"},
            topic="t2", **WORK)

    rows = _triage(tmp_path)
    candidates, _bounds = _candidates(tmp_path)

    # The manager triage is unchanged for both: a verified delta is a replay.
    assert rows["LOST"]["recommendation"] == rows["REWORK"]["recommendation"] == "replay"
    # Only the lost worker is retried automatically; the retry carries its delta.
    assert list(candidates) == ["LOST"]


def test_an_unreadable_later_sibling_keeps_the_card_with_a_named_reason(
    tmp_path, store, monkeypatch,
):
    _insert(store, "LOST", substatus="process_lost", **WORK)
    _insert(store, "SIBLING", status="finished", created_at=LATE, **WORK)
    real = task_store.get_task

    def flaky(root, task_id, **kwargs):
        if task_id == "SIBLING":
            raise sqlite3.DatabaseError("malformed")
        return real(root, task_id, **kwargs)

    monkeypatch.setattr(task_store, "get_task", flaky)

    row = _triage(tmp_path)["LOST"]

    assert row["recommendation"] == "keep"
    assert "SIBLING" in row["reason"] and "DatabaseError" in row["reason"]
    assert _candidates(tmp_path)[0] == {}


def test_a_sibling_past_the_read_cap_keeps_the_card_instead_of_relaunching_it(
    tmp_path, store, monkeypatch,
):
    monkeypatch.setattr(stale_recovery, "_SIBLING_READ_CAP", 1)
    _insert(store, "LOST", substatus="process_lost", **WORK)
    _insert(store, "DONE", status="finished", created_at=LATE, **WORK)
    _insert(
        store, "NEWER", status="pending", created_at="2026-03-01T00:00:00+00:00", **OTHER_WORK,
    )

    row = _triage(tmp_path)["LOST"]
    candidates, bounds = _candidates(tmp_path)

    assert row["recommendation"] == "keep"
    assert "DONE" in row["reason"] and "sibling_read_cap" in row["reason"]
    assert candidates == {} and bounds["scan_capped"] == ["sibling_cards"]


def test_an_unchanged_sibling_is_read_once_across_scans(tmp_path, store, monkeypatch):
    _insert(store, "LOST", substatus="process_lost", **WORK)
    _insert(store, "SIBLING", status="pending", created_at=LATE, **OTHER_WORK)
    real, reads = task_store.get_task, []

    def counting(root, task_id, **kwargs):
        reads.append(task_id)
        return real(root, task_id, **kwargs)

    monkeypatch.setattr(task_store, "get_task", counting)
    assert list(_candidates(tmp_path)[0]) == list(_candidates(tmp_path)[0]) == ["LOST"]
    assert reads.count("SIBLING") == 1

    # The card now does the lost card's work and is finished: a new version is read again.
    connection = sqlite3.connect(store)
    connection.execute(
        "UPDATE tasks SET status='finished', worker_status='finished', updated_at=?, "
        "objective=?, card_json=? WHERE task_id='SIBLING'",
        (
            "2026-02-02T00:00:00+00:00", WORK["objective"],
            json.dumps({"task_id": "SIBLING", "topic": TOPIC, **WORK}),
        ),
    )
    connection.commit()
    connection.close()

    assert _candidates(tmp_path)[0] == {}
    assert reads.count("SIBLING") == 2
