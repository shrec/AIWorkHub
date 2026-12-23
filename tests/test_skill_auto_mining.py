"""Tests for NF-2026-01412: mechanically complete mined skill drafts.

``skill_miner``'s draft used to leave every closed-vocabulary judgement
dimension empty (task_family, triggers, applicability, confidence) and fixed
``stage`` to ``"rework"``, so no mined candidate was ever proposable without a
human retyping it by hand -- and in this repository's real ledger, none ever
was. This module proves that, given at least two of a cluster's member cards
are readable through the exact derivation runtime selection uses, the draft is
COMPLETE (every dimension mechanically derived, ``draft_incomplete`` empty)
and passes ``manager_skill_tools.propose`` unmodified, landing PROPOSED.

NF-2026-03099: the automatic mining/proposing hook after every accepted
``learning_commit`` was removed; skill mining is now the manual
``aiworkhub_manager_skill_mine`` tool (``skill_miner.mine``) only.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

import aiworkhub.core as core
import aiworkhub.skill_registry as sr
from aiworkhub import (
    manager_skill_tools as mst,
    skill_miner,
    skill_registry_store as store,
    task_store,
)

RULE = ("the candidate must enumerate every emitting branch before the field "
        "guarantee is treated as delivered to a reader")


def _db(root):
    return root / ".aiworkhub" / "tasking" / "task_queue.sqlite"


def _connect(root):
    task_store.initialize_repository(root)
    conn = sqlite3.connect(str(_db(root)))
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS learning_commits(
            commit_id TEXT PRIMARY KEY,
            idempotency_key TEXT UNIQUE NOT NULL,
            task_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            repository_id TEXT NOT NULL,
            repo_area TEXT NOT NULL,
            outcome TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            payload_sha256 TEXT NOT NULL,
            projections_json TEXT NOT NULL,
            state TEXT NOT NULL,
            manager_id TEXT NOT NULL,
            manager_provider TEXT NOT NULL,
            provenance TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(task_id, request_id)
        );
        """
    )
    return conn


def seed_card(root, task_id, *, runner="claude", paths=(), instruction="", read_only=False):
    """Write one card carrying a real rejection AND a complete, hand-declared
    selection vocabulary -- so ``project_context._skill_selection_context``
    resolves deterministically instead of depending on risk-signal heuristics
    this module is not testing.
    """
    card = {
        "task_id": task_id,
        "runner": runner,
        "allowed_writes": list(paths),
        "read_only": read_only,
        "skill_task_family": "bugfix",
        "skill_stage": "implementation",
        "skill_triggers": ["code_change"],
        "skill_applicability": ["quality_gate"],
        "risk_tier": "low",
    }
    if instruction:
        card["review_feedback"] = {
            "schema_id": "aiworkhub.rework_feedback_delta.v1",
            "instruction": instruction,
            "predecessor_request_id": f"req-{task_id}",
        }
    conn = _connect(root)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO tasks (task_id,runner,topic,mode,status,worker_status,"
            "priority,objective,card_json,created_at,updated_at,claimed_by,claimed_at,"
            "started_at,completed_at,origin_thread_id,archived_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_id, runner, "code", "", "done", "done", "normal", "objective",
                json.dumps(card), "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:10:00+00:00", runner, "2026-01-01T00:01:00+00:00",
                "2026-01-01T00:01:00+00:00", "2026-01-01T00:10:00+00:00", "t", "",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def seed_commit(root, task_id, request_id, *, invariant="", outcome="rejected",
                 area="src/aiworkhub", failure_category="candidate_code"):
    """Write one ledger-only correction statement, with no backing task card."""
    payload = {
        "invariant_candidate": invariant,
        "lesson_candidate": "",
        "failure_category": failure_category,
    }
    conn = _connect(root)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO learning_commits(commit_id,idempotency_key,task_id,"
            "request_id,repository_id,repo_area,outcome,payload_json,payload_sha256,"
            "projections_json,state,manager_id,manager_provider,provenance,created_at,"
            "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"{task_id}:{request_id}", f"{task_id}:{request_id}", task_id,
                request_id, "repo", area, outcome, json.dumps(payload), "sha",
                "{}", "completed", "m", "claude", "test",
                "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def manager(tmp_path, monkeypatch):
    route = {
        "role": "manager", "provider": "claude", "repo": str(tmp_path),
        "manager_route": {"thread_id": "sess-1", "provider": "claude"},
    }
    monkeypatch.setattr(core, "manager_bootstrap", lambda: route)
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    return tmp_path


def _seed_cluster(manager, *, count=3):
    """Three (or more) cards whose review feedback is one rule family, each
    on its own file under a shared directory and with a complete selection
    vocabulary already declared.
    """
    for index in range(count):
        seed_card(
            manager, f"auto{index}", runner=f"worker{index % 2}",
            paths=[f"src/aiworkhub/shared_{index}.py"],
            instruction=f"{RULE} seen in round {index}",
        )


# ---------------------------------------------------------------------------
# Mechanical draft completion
# ---------------------------------------------------------------------------


def test_a_complete_candidate_passes_propose_and_lands_proposed(manager):
    _seed_cluster(manager, count=3)

    report = skill_miner.mine(manager)
    assert len(report["candidates"]) == 1
    candidate = report["candidates"][0]
    draft = candidate["proposal_draft"]

    assert candidate["draft_incomplete"] == []
    assert draft["task_family"] == "bugfix"
    assert draft["stage"] in {"orientation", "implementation"}
    assert draft["triggers"] == ["code_change"]
    assert draft["applicability"] == ["quality_gate"]
    assert draft["path_or_symbol"]
    assert 0.0 < draft["confidence"] <= 1.0
    assert draft["procedure_steps"]

    result = mst.propose(**skill_miner.candidate_proposal_payload(candidate))
    assert result["ok"] is True, result

    record = store.load_registry(manager).get(draft["identity"], draft["version"])
    assert record is not None
    assert record.lifecycle_state is sr.LifecycleState.PROPOSED


def test_cluster_without_stored_member_cards_stays_incomplete(manager, monkeypatch):
    _seed_cluster(manager)
    monkeypatch.setattr(task_store, "get_task", lambda *_args, **_kwargs: None)

    report = skill_miner.mine(manager)
    assert len(report["candidates"]) == 1
    candidate = report["candidates"][0]

    assert candidate["draft_incomplete"] == ["member_cards_not_in_store"]
    assert candidate["proposal_draft"]["task_family"] == ""

    propose_result = mst.propose(**skill_miner.candidate_proposal_payload(candidate))
    assert propose_result["ok"] is False


# ---------------------------------------------------------------------------
# Deterministic helpers, pinned directly
# ---------------------------------------------------------------------------


def test_modal_tie_breaks_to_lexicographically_smallest():
    assert skill_miner._modal(["b", "a"]) == "a"
    assert skill_miner._modal(["a", "a", "b"]) == "a"
    assert skill_miner._modal([]) == ""


def test_majority_tokens_requires_a_strict_majority():
    assert skill_miner._majority_tokens([["x"], ["x"], ["y"]]) == ("x",)
    assert skill_miner._majority_tokens([["x"], ["y"]]) == ()
    assert skill_miner._majority_tokens([]) == ()


def test_confidence_is_deterministic_and_bounded():
    low = skill_miner._confidence(3, 1)
    same = skill_miner._confidence(3, 1)
    high = skill_miner._confidence(6, 3)
    assert low == same
    assert 0.0 < low <= high <= 1.0


# ---------------------------------------------------------------------------
# Member-resolution causes, pinned directly
# ---------------------------------------------------------------------------


def test_stored_member_without_selection_context_is_named_not_blamed_on_the_store(
    manager, monkeypatch
):
    """NF-2026-02366: a member card the store DOES hold but that derives no
    selection context used to be reported ``member_cards_not_in_store``.
    Each unresolved cause is now named, with the card ids, separately.
    """
    from aiworkhub import project_context

    _seed_cluster(manager)
    monkeypatch.setattr(project_context, "_skill_selection_context", lambda _card: None)

    candidate = skill_miner.mine(manager)["candidates"][0]

    assert candidate["draft_incomplete"] == ["member_cards_without_selection_context"]
    resolution = candidate["member_resolution"]
    assert set(resolution) == {skill_miner.MEMBER_NO_SELECTION_CONTEXT}
    assert resolution[skill_miner.MEMBER_NO_SELECTION_CONTEXT]["count"] == 3


def test_absent_members_are_counted_by_cause(manager, monkeypatch):
    _seed_cluster(manager)
    monkeypatch.setattr(task_store, "get_task", lambda *_args, **_kwargs: None)

    candidate = skill_miner.mine(manager)["candidates"][0]

    assert candidate["member_resolution"] == {
        skill_miner.MEMBER_ABSENT: {
            "count": 3, "card_ids": ["auto0", "auto1", "auto2"],
        },
    }




