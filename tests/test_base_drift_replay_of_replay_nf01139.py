"""NF-2026-01139: a base_drift reject of a validation-only replay replays again onto a moved HEAD.

Measured on needfix-NF-2026-01137-r1 (reject dcb14aa1): the base_drift reject of a
replay answered ``rejected_request_was_validation_only_replay`` and left the card
unclaimed.  A base_drift reject is proven by git: its pinned ``base_drift_proof``
names the base the rejected run recorded and the canonical HEAD that moved past
it, so the retained candidate is replayed onto that HEAD.  The loop guard is the
pair (candidate, HEAD): a replay whose run base already is the proven HEAD is
never replayed again, and an unknown base keeps the one-shot refusal.  Fixtures
and helpers are those of the NF-2026-02189 suite.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import core, validation_replay_policy
from test_infra_reject_auto_replay_nf02189 import (  # noqa: F401  (fixtures are used by name)
    _BOTH_DISPOSITIONS,
    _NF1112_PATH,
    _NF1112_REQUEST,
    _REPLAY_REQUEST,
    _Manager,
    _card,
    _events,
    _patch_card,
    _reject,
    _retained_review,
    _route_kwargs,
    _row,
    manager,
    nf1112_coord,
    proven_drift,
)

# The proof ``proven_drift`` pins: the rejected run's base and the canonical HEAD.
_PROVEN_BASE = "b" * 40
_PROVEN_HEAD = "c" * 40
_ONE_SHOT = "rejected_request_was_validation_only_replay"


def _prove(monkeypatch: pytest.MonkeyPatch, base_oid: str, head_oid: str) -> None:
    """Replace ``proven_drift``'s proof: the rejected run's base and the HEAD."""
    proof = {"base_oid": base_oid, "head_oid": head_oid, "drifted_paths": [_NF1112_PATH]}
    monkeypatch.setattr(
        core.base_drift_proof_module, "base_drift_proof", lambda *_a, **_k: (proof, None)
    )


def _rejected_replay(repo: Path, task_id: str) -> None:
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


def _assert_refused(repo: Path, task_id: str, to: str, reply: dict[str, Any], reason: str) -> None:
    assert reply["failure_category"] == "base_drift"
    assert reply["automatic_validation_replay"] == {
        "attempted": False,
        "succeeded": False,
        "reason": reason,
        "request_id": None,
    }
    assert _row(repo, task_id)["status"] == to
    assert _events(repo, task_id, "blocked_rework_recovery") == []
    assert _card(repo, task_id)["rejection_disposition"]["rejected_validation_only_replay"] is True


@_BOTH_DISPOSITIONS
def test_base_drift_reject_of_a_replay_with_a_moved_head_replays_again(
    nf1112_coord: Path, manager: _Manager, proven_drift: None, to: str
) -> None:
    task_id = f"NF01139_MOVED_{to}".upper()
    _rejected_replay(nf1112_coord, task_id)
    kwargs, category = _route_kwargs(nf1112_coord, task_id, "base_drift")

    reply = _reject(task_id, to=to, **kwargs)

    assert reply["failure_category"] == category == "base_drift"
    assert _card(nf1112_coord, task_id)["rejection_disposition"][
        "rejected_validation_only_replay"
    ] is True
    assert reply["automatic_validation_replay"]["reason"] == (
        "validation_only_replay_started:base_drift"
    )
    assert reply["automatic_validation_replay"] == {
        "attempted": True,
        "succeeded": True,
        "reason": "validation_only_replay_started:base_drift",
        "request_id": _REPLAY_REQUEST,
    }
    assert manager.launch_calls == [{"task_id": task_id}]
    assert _row(nf1112_coord, task_id)["status"] == "pending"


@_BOTH_DISPOSITIONS
def test_the_same_candidate_on_the_same_head_is_not_replayed_twice(
    nf1112_coord: Path,
    manager: _Manager,
    proven_drift: None,
    monkeypatch: pytest.MonkeyPatch,
    to: str,
) -> None:
    task_id = f"NF01139_SAME_HEAD_{to}".upper()
    # The rejected replay already ran on the HEAD the reject is proven against.
    _prove(monkeypatch, _PROVEN_HEAD, _PROVEN_HEAD)
    _rejected_replay(nf1112_coord, task_id)
    kwargs, _category = _route_kwargs(nf1112_coord, task_id, "base_drift")

    reply = _reject(task_id, to=to, **kwargs)

    _assert_refused(
        nf1112_coord, task_id, to, reply, validation_replay_policy.SAME_BASE_REFUSAL
    )
    assert reply["automatic_validation_replay"]["reason"] == "base_drift_replay_same_base"
    assert manager.launch_calls == []


@_BOTH_DISPOSITIONS
def test_an_unknown_base_keeps_the_one_shot_refusal(
    nf1112_coord: Path,
    manager: _Manager,
    proven_drift: None,
    monkeypatch: pytest.MonkeyPatch,
    to: str,
) -> None:
    task_id = f"NF01139_UNKNOWN_BASE_{to}".upper()
    _prove(monkeypatch, "", _PROVEN_HEAD)
    _rejected_replay(nf1112_coord, task_id)
    kwargs, _category = _route_kwargs(nf1112_coord, task_id, "base_drift")

    reply = _reject(task_id, to=to, **kwargs)

    _assert_refused(nf1112_coord, task_id, to, reply, _ONE_SHOT)
    assert manager.launch_calls == []


def _drift(base_oid: Any, head_oid: Any) -> dict[str, Any]:
    return {
        "failure_category": "base_drift",
        "base_drift_proof": {"base_oid": base_oid, "head_oid": head_oid},
    }


@pytest.mark.parametrize(
    ("rejection", "expected"),
    [
        (_drift(_PROVEN_BASE, _PROVEN_HEAD), None),
        (_drift(_PROVEN_HEAD, _PROVEN_HEAD), "base_drift_replay_same_base"),
        (_drift(None, _PROVEN_HEAD), _ONE_SHOT),
        (_drift(_PROVEN_BASE, None), _ONE_SHOT),
        (_drift({"oid": _PROVEN_BASE}, _PROVEN_HEAD), _ONE_SHOT),
        ({"failure_category": "base_drift"}, _ONE_SHOT),
        # NF-2026-02929: validation_environment replays again (the recovery caps it).
        ({**_drift(_PROVEN_BASE, _PROVEN_HEAD), "failure_category": "validation_environment"},
         None),
        ({**_drift(_PROVEN_BASE, _PROVEN_HEAD), "failure_category": "provider_runtime"},
         _ONE_SHOT),
        (None, _ONE_SHOT),
    ],
)
def test_the_policy_owns_the_replay_of_replay_decision(
    rejection: dict[str, Any] | None, expected: str | None
) -> None:
    assert validation_replay_policy.base_drift_replay_refusal(rejection) == expected
    assert validation_replay_policy.ONE_SHOT_REFUSAL == _ONE_SHOT
