"""NF-2026-02491: ``validation_only`` on a request that was itself a replay is refused up front.

Measured: ``aiworkhub_task_reject_review(to=pending, validation_only=true)`` on a
request that was a validation-only replay landed the reject (card -> pending,
unclaimed) and only afterwards reported ``rejected_request_was_validation_only_replay``.
The other ``validation_only`` refusals are checked before anything changes; this
one is now too: a named error and the card left in review.  NF-2026-02929: the
next action is a ``validation_environment`` reject (one capped replay), since
the finalization retry refuses validation_failed.  Fixtures and helpers are
those of the NF-2026-02189 suite.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import server, validation_replay_policy
from test_infra_reject_auto_replay_nf02189 import (  # noqa: F401  (fixtures are used by name)
    _NF1112_REQUEST,
    _REPLAY_REQUEST,
    _Manager,
    _card,
    _events,
    _patch_card,
    _retained_review,
    _row,
    manager,
    nf1112_coord,
)


def _as_a_replay(repo: Path, task_id: str) -> None:
    """A retained candidate whose review episode was itself a validation-only replay."""
    _retained_review(repo, task_id)
    _patch_card(
        repo,
        task_id,
        validation_only_replay_authorization={
            "task_id": task_id,
            "request_id": _NF1112_REQUEST,
            "one_episode_binding": True,
        },
    )


def _reject_validation_only(task_id: str, **kwargs: Any) -> dict[str, Any]:
    return server.aiworkhub_task_reject_review(
        task_id=task_id, reason="re-validate", to="pending", validation_only=True, **kwargs
    )


def test_the_refusal_names_are_the_policy_constants() -> None:
    assert validation_replay_policy.REPLAY_REPEATED_ERROR == "validation_only_replay_repeated"
    # NF-2026-02929: retry_finalization refuses validation_failed; a
    # validation_environment reject accepts it and earns one capped replay.
    assert validation_replay_policy.REPLAY_REPEATED_NEXT_ACTION == "aiworkhub_task_reject_review"
    assert dict(validation_replay_policy.REPLAY_REPEATED_NEXT_ARGUMENTS) == {
        "failure_category": "validation_environment",
        "validation_only": False,
    }


def test_validation_only_reject_of_a_replay_is_refused_and_changes_nothing(
    nf1112_coord: Path, manager: _Manager
) -> None:
    task_id = "NF02491_REPLAY_REFUSED"
    _as_a_replay(nf1112_coord, task_id)
    row_before = _row(nf1112_coord, task_id)
    events_before = {
        event: _events(nf1112_coord, task_id, event)
        for event in ("blocked_rework_recovery", "terminal_review", "review_rejected")
    }
    assert row_before["status"] == "review" or row_before["worker_status"] == "review"

    reply = _reject_validation_only(task_id)

    assert reply["ok"] is False, reply
    assert reply["error"] == "validation_only_replay_repeated"
    assert reply["next_action"] == "aiworkhub_task_reject_review"
    assert reply["next_action_arguments"] == {
        "failure_category": "validation_environment",
        "validation_only": False,
    }
    assert "automatic_validation_replay" not in reply
    # The card, its claim and its review request are byte-identical to before.
    assert _row(nf1112_coord, task_id) == row_before
    assert {
        event: _events(nf1112_coord, task_id, event) for event in events_before
    } == events_before
    assert manager.launch_calls == []


def test_a_repeated_refusal_is_stable(nf1112_coord: Path, manager: _Manager) -> None:
    task_id = "NF02491_REPLAY_TWICE"
    _as_a_replay(nf1112_coord, task_id)
    row_before = _row(nf1112_coord, task_id)

    first = _reject_validation_only(task_id)
    second = _reject_validation_only(task_id)

    assert first["error"] == second["error"] == "validation_only_replay_repeated"
    assert _row(nf1112_coord, task_id) == row_before


def test_validation_only_on_a_normal_request_still_lands_and_replays(
    nf1112_coord: Path, manager: _Manager
) -> None:
    task_id = "NF02491_NORMAL"
    _retained_review(nf1112_coord, task_id)

    reply = _reject_validation_only(task_id)

    assert reply["ok"] is True, reply
    assert reply["validation_only"] is True
    assert reply["automatic_validation_replay"]["attempted"] is True
    assert reply["automatic_validation_replay"]["succeeded"] is True
    assert reply["automatic_validation_replay"]["request_id"] == _REPLAY_REQUEST
    assert manager.launch_calls == [{"task_id": task_id}]
    assert _row(nf1112_coord, task_id)["status"] == "pending"
    assert _card(nf1112_coord, task_id)["rejection_disposition"]["validation_only"] is True


def test_a_grant_for_another_request_is_not_a_replay(
    nf1112_coord: Path, manager: _Manager
) -> None:
    task_id = "NF02491_STALE_GRANT"
    _retained_review(nf1112_coord, task_id)
    _patch_card(
        nf1112_coord,
        task_id,
        validation_only_replay_authorization={"task_id": task_id, "request_id": "f" * 32},
    )

    reply = _reject_validation_only(task_id)

    assert reply["ok"] is True, reply
    assert reply["automatic_validation_replay"]["succeeded"] is True
    assert manager.launch_calls == [{"task_id": task_id}]
