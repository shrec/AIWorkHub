"""NF-2026-03210: the explicit ``parallel_overlap`` choice stays with the card.

``parallel_overlap=true`` is a choice of one launch call.  When the candidate
comes back (automatic rework, an owed relaunch, a manager reject) the next
launch omits it, so launch serialization used to park the card behind the very
cards it had run beside.  ``override_launch_serialization`` now records the
choice on the card (``parallel_overlap`` exactly ``True``) and
``serialize_behind_overlap`` honours it; a card that never had it serializes as
before and its authored ``depends_on`` still faces the dependency gate.
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import dependency_autolaunch, task_store  # noqa: E402

_NF03019_PATH = Path(__file__).resolve().parent / "test_launch_serialization_nf03019.py"
_spec = importlib.util.spec_from_file_location("_nf03019_helpers_for_nf03210", _NF03019_PATH)
assert _spec is not None and _spec.loader is not None
s19 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(s19)

# The NF-2026-03019 fixtures: a real task DB (autouse) and a real
# ProcessManager over it that stops right after preflight.
repo = s19.repo
manager = s19.manager

KEY = dependency_autolaunch.PARALLEL_OVERLAP_CARD_KEY
OVERRIDDEN = dependency_autolaunch.LAUNCH_SERIALIZATION_OVERRIDDEN_EVENT


def _row_state(repo_root: Path, task_id: str) -> tuple[str, int]:
    """The row's ``updated_at`` and its total event count (any write moves one)."""
    conn = sqlite3.connect(s19._db(repo_root))
    try:
        updated = conn.execute(
            "SELECT updated_at FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()[0]
        events = conn.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id=?", (task_id,)
        ).fetchone()[0]
    finally:
        conn.close()
    return str(updated), int(events)


def test_the_choice_survives_the_return_of_the_card_to_the_next_launch(repo, manager):
    s19._launched(repo, "owner", ["src/shared.py"])
    s19._insert_card(repo, "candidate", allowed_writes=["src/shared.py"])

    assert s19._launch(manager, parallel_overlap=True)["blocked_reason"] == "stop_after_preflight"
    assert s19._card(repo, "candidate")[KEY] is True

    # The candidate came back to pending/unclaimed; the relaunch omits the parameter.
    result = s19._launch(manager)

    assert result["blocked_reason"] == "stop_after_preflight"
    assert "serialized_behind" not in result
    card = s19._card(repo, "candidate")
    assert card["depends_on"] == []
    assert s19._events(repo, "candidate", "launch_serialized") == []
    assert [risk["task_id"] for risk in result["merge_risks"]] == ["owner"]


def test_the_choice_is_honoured_after_a_serialized_refusal_was_overridden(repo, manager):
    s19._launched(repo, "owner", ["src/shared.py"], status="review")
    s19._insert_card(repo, "candidate", allowed_writes=["src/shared.py"])
    assert s19._launch(manager)["blocked_reason"] == "serialized_behind:owner"

    assert s19._launch(manager, parallel_overlap=True)["blocked_reason"] == "stop_after_preflight"
    assert s19._launch(manager)["blocked_reason"] == "stop_after_preflight"

    card = s19._card(repo, "candidate")
    assert (card["depends_on"], card["serialized_behind"], card[KEY]) == ([], [], True)


def test_a_card_that_never_had_the_choice_still_serializes(repo, manager):
    s19._launched(repo, "owner", ["src/shared.py"])
    s19._insert_card(repo, "candidate", allowed_writes=["src/shared.py"])

    result = s19._launch(manager)

    assert result["blocked_reason"] == "serialized_behind:owner"
    card = s19._card(repo, "candidate")
    assert card["depends_on"] == ["owner"]
    assert card["serialized_behind"] == ["owner"]
    assert KEY not in card


def test_the_choice_is_recorded_when_there_is_no_serialized_edge_to_drop(repo):
    s19._insert_card(repo, "candidate", allowed_writes=["src/shared.py"])
    before = _row_state(repo, "candidate")

    outcome = dependency_autolaunch.override_launch_serialization(repo, "candidate")

    assert outcome == {"ok": True, "dropped": []}
    card = s19._card(repo, "candidate")
    assert card[KEY] is True
    assert card["depends_on"] == []
    assert _row_state(repo, "candidate")[0] != before[0]
    # Nothing was dropped, so no overridden event claims otherwise.
    assert s19._events(repo, "candidate", OVERRIDDEN) == []


def test_a_second_override_writes_no_second_event_or_row_update(repo):
    s19._insert_card(repo, "candidate", depends_on=["owner"], serialized_behind=["owner"])
    s19._insert_card(repo, "bare", allowed_writes=["src/other.py"])

    for task_id in ("candidate", "bare"):
        first = dependency_autolaunch.override_launch_serialization(repo, task_id)
        assert first["ok"] is True
        settled = _row_state(repo, task_id)
        events = s19._events(repo, task_id, OVERRIDDEN)

        second = dependency_autolaunch.override_launch_serialization(repo, task_id)

        assert second == {"ok": True, "dropped": []}
        assert _row_state(repo, task_id) == settled
        assert s19._events(repo, task_id, OVERRIDDEN) == events
        assert s19._card(repo, task_id)[KEY] is True
    assert len(s19._events(repo, "candidate", OVERRIDDEN)) == 1


def test_a_card_no_longer_pending_records_nothing(repo):
    s19._launched(repo, "claimed", ["src/shared.py"])

    outcome = dependency_autolaunch.override_launch_serialization(repo, "claimed")

    assert outcome == {"ok": True, "dropped": [], "reason": "card_not_pending"}
    assert KEY not in s19._card(repo, "claimed")


def test_an_authored_unaccepted_dependency_still_refuses_a_card_with_the_choice(repo, manager):
    s19._launched(repo, "owner", ["src/shared.py"], status="review")
    s19._insert_card(repo, "authored_dep")
    s19._insert_card(
        repo, "candidate", allowed_writes=["src/shared.py"], depends_on=["authored_dep"],
        **{KEY: True},
    )

    result = s19._launch(manager)

    assert result["ok"] is False
    assert result["blocked_reason"] == "dependency_not_done:authored_dep"
    assert s19._card(repo, "candidate")["depends_on"] == ["authored_dep"]


@pytest.mark.parametrize("value", ["true", "True", 1, [True], {"x": True}, None, False, 0])
def test_only_the_exact_boolean_true_is_honoured(repo, manager, value):
    s19._launched(repo, "owner", ["src/shared.py"])
    s19._insert_card(repo, "candidate", allowed_writes=["src/shared.py"], **{KEY: value})

    result = s19._launch(manager)

    assert result["blocked_reason"] == "serialized_behind:owner"
    assert s19._card(repo, "candidate")["depends_on"] == ["owner"]


def test_a_non_boolean_value_is_replaced_by_the_recorded_choice(repo):
    s19._insert_card(repo, "candidate", **{KEY: 1})

    dependency_autolaunch.override_launch_serialization(repo, "candidate")

    assert s19._card(repo, "candidate")[KEY] is True


def test_the_field_is_outside_the_task_contract_digest_and_the_episode_reset(repo):
    base = {
        "task_id": "candidate", "runner": "codex_a", "topic": "coding",
        "objective": "x", "allowed_writes": ["src/a.py"],
    }
    assert KEY not in task_store.TASK_CONTRACT_KEYS
    assert KEY not in task_store.CURRENT_EPISODE_CARD_FIELDS
    assert task_store.card_content_identity({**base, KEY: True}) == (
        task_store.card_content_identity(base)
    )
    # The field is not an amendment: no history entry accompanies it.
    s19._insert_card(repo, "candidate", allowed_writes=["src/a.py"])
    dependency_autolaunch.override_launch_serialization(repo, "candidate")
    assert "history" not in s19._card(repo, "candidate")
