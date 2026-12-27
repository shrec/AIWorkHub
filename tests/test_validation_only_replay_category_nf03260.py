"""NF-2026-03260: a nameless ``validation_only`` return is not the worker's fault.

``reject_review(validation_only=true)`` with no category used to pin the terminal
evidence's ``candidate_code`` verdict, although the manager's own reason says
the candidate is sound.  It now pins ``validation_environment`` (or
``base_drift`` when the base triage evidence already on the card proves the
failure red on its base) with ``failure_category_source=validation_only_replay``.
An explicit or failed-accept category and every other classification keep what
they stored, a plain return is unchanged, and the repeat bound still judges the
original classification.  The fixtures are the NF-2026-01107 ones.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

SRC = Path(__file__).resolve().parents[1] / "src"
for _path in (SRC, Path(__file__).resolve().parent):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from test_reject_validation_only_nf01107 import (  # noqa: E402,F401  (fixtures)
    REASON,
    REQUEST_ID,
    TASK_ID,
    _reject_events,
    launches,
    manager,
    recovery,
    repo,
)

from aiworkhub import (  # noqa: E402
    accept_failure_cause,
    core,
    server,
    task_store,
    validation_auto_rework,
)
from aiworkhub.learning_commit import FailureCategory  # noqa: E402

SOURCE = "validation_only_replay"


def _pinned(root: Path) -> dict[str, Any]:
    rejection = task_store.get_task(root, TASK_ID)["rejection_disposition"]
    (event,) = [json.loads(row["payload_json"]) for row in _reject_events(root)]
    # The card pin and the durable row must say the same thing.
    assert (event["failure_category"], event["failure_category_source"]) == (
        rejection["failure_category"], rejection["failure_category_source"],
    )
    assert event["terminal_disposition"] == event["failure_category"]
    return rejection


def _one_replay(recovery, manager, launches) -> None:
    assert len(recovery.calls) == 1
    assert manager.launch.calls == [{"args": (), "task_id": TASK_ID}]
    assert launches.calls == []


def test_nameless_validation_only_return_is_validation_environment(
    repo, recovery, manager, launches
):
    reply = server.aiworkhub_task_reject_review(
        task_id=TASK_ID, reason=REASON, validation_only=True
    )

    assert reply["ok"] is True, reply
    pinned = _pinned(repo)
    assert pinned["failure_category"] == "validation_environment"
    assert pinned["failure_category_source"] == SOURCE
    assert pinned["validation_only"] is True
    assert reply["failure_category"] == "validation_environment"
    assert reply["failure_category_source"] == SOURCE
    _one_replay(recovery, manager, launches)


def test_base_red_evidence_on_the_card_makes_it_base_drift(
    repo, recovery, manager, launches, monkeypatch
):
    asked: list[tuple[Any, ...]] = []

    def _red(_repo: Path, task_id: str, request_id: str) -> list[str]:
        asked.append((task_id, request_id))
        return ["python -m pytest -q tests/test_x.py"]

    monkeypatch.setattr(validation_auto_rework, "replay_base_red_commands", _red)

    reply = server.aiworkhub_task_reject_review(
        task_id=TASK_ID, reason=REASON, validation_only=True
    )

    assert reply["ok"] is True, reply
    pinned = _pinned(repo)
    assert (pinned["failure_category"], pinned["failure_category_source"]) == (
        "base_drift", SOURCE,
    )
    assert asked == [(TASK_ID, REQUEST_ID)]
    _one_replay(recovery, manager, launches)


def test_explicit_category_wins_with_its_own_source(repo, recovery, manager, launches):
    reply = server.aiworkhub_task_reject_review(
        task_id=TASK_ID, reason=REASON, failure_category="validation_environment",
        validation_only=True,
    )

    assert reply["ok"] is True, reply
    pinned = _pinned(repo)
    assert pinned["failure_category"] == "validation_environment"
    assert pinned["failure_category_source"] == "manager_explicit_infrastructure"
    _one_replay(recovery, manager, launches)


def test_accept_failure_category_wins_with_its_own_source(
    repo, recovery, manager, launches, monkeypatch
):
    monkeypatch.setattr(
        accept_failure_cause, "classify_reject", lambda *_a, **_k: ("validation_environment", None)
    )

    reply = server.aiworkhub_task_reject_review(
        task_id=TASK_ID, reason=REASON, validation_only=True
    )

    assert reply["ok"] is True, reply
    pinned = _pinned(repo)
    assert pinned["failure_category"] == "validation_environment"
    assert pinned["failure_category_source"] == accept_failure_cause.FAILURE_CATEGORY_SOURCE
    _one_replay(recovery, manager, launches)


def test_another_classification_is_kept(repo, recovery, manager, launches, monkeypatch):
    monkeypatch.setattr(
        core, "classify_terminal_disposition", lambda _card: FailureCategory.PROVIDER_RUNTIME
    )

    reply = server.aiworkhub_task_reject_review(
        task_id=TASK_ID, reason=REASON, validation_only=True
    )

    assert reply["ok"] is True, reply
    pinned = _pinned(repo)
    assert pinned["failure_category"] == "provider_runtime"
    assert pinned["failure_category_source"] == "terminal_evidence"


def test_a_normal_return_stores_what_it_stored_before(repo, recovery, manager, launches):
    reply = server.aiworkhub_task_reject_review(task_id=TASK_ID, reason=REASON)

    assert reply["ok"] is True, reply
    pinned = _pinned(repo)
    assert pinned["failure_category"] == "candidate_code"
    assert pinned["failure_category_source"] == "terminal_evidence"
    assert "validation_only" not in pinned
    assert recovery.calls == [] and manager.launch.calls == []


def test_repeat_bound_still_judges_the_original_classification(
    repo, recovery, manager, launches
):
    """A validation-only return of a request that was itself a replay is refused."""
    conn = sqlite3.connect(task_store.canonical_db_path(repo))
    try:
        (raw,) = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (TASK_ID,)).fetchone()
        card = json.loads(raw)
        card["validation_only_replay_authorization"] = {"task_id": TASK_ID, "request_id": REQUEST_ID}
        conn.execute("UPDATE tasks SET card_json=? WHERE task_id=?", (json.dumps(card), TASK_ID))
        conn.commit()
    finally:
        conn.close()

    reply = server.aiworkhub_task_reject_review(
        task_id=TASK_ID, reason=REASON, validation_only=True
    )

    assert reply["error"] == "validation_only_replay_repeated", reply
    assert _reject_events(repo) == []
    assert recovery.calls == [] and manager.launch.calls == []
    assert task_store.get_task(repo, TASK_ID)["status"] == "review"
