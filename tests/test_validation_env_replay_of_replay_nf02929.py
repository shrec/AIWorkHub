"""NF-2026-02929: a validation_environment reject of a validation-only replay replays once more.

Measured: a reviewed candidate whose validation-only replay failed for an
environmental reason (CPU starvation, timeouts) and was rejected with
``failure_category=validation_environment`` answered
``rejected_request_was_validation_only_replay`` and started nothing, and the
refusal's hint named ``aiworkhub_agent_retry_finalization``, which refuses a
validation_failed request.  Now such a reject starts one replay, bounded by the
NF-2026-02253 once-per-(candidate, failure signature) cap; every other
non-base_drift category keeps the one-shot refusal.  Fixtures and helpers are
those of the NF-2026-02189 suite.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import core, server, task_store, validation_replay_policy
from test_infra_reject_auto_replay_nf02189 import (  # noqa: F401  (fixtures are used by name)
    _BOTH_DISPOSITIONS,
    _NF1112_REQUEST,
    _REPLAY_REQUEST,
    _Manager,
    _card,
    _connect,
    _events,
    _patch_card,
    _reject,
    _retained_review,
    _row,
    manager,
    nf1112_coord,
)

_CATEGORY = "validation_environment"
_ONE_SHOT = "rejected_request_was_validation_only_replay"


@pytest.fixture(autouse=True)
def _hang_watchdog(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory):
    import faulthandler

    path = tmp_path_factory.getbasetemp() / "nf02929_hang.txt"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"START {request.node.nodeid}\n")
        handle.flush()
        faulthandler.dump_traceback_later(240, exit=True, file=handle)
        try:
            yield
        finally:
            faulthandler.cancel_dump_traceback_later()
            handle.write(f"END {request.node.nodeid}\n")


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


def _restore(repo: Path, task_id: str, row: dict[str, Any]) -> None:
    """Put the card back in review exactly as before; the event history stays."""
    conn = _connect(repo)
    try:
        conn.execute(
            "UPDATE tasks SET status=?, worker_status=?, claimed_by=?, claimed_at=?, "
            "started_at=?, completed_at=?, card_json=? WHERE task_id=?",
            (
                row["status"],
                row["worker_status"],
                row["claimed_by"],
                row["claimed_at"],
                row["started_at"],
                row["completed_at"],
                row["card_json"],
                task_id,
            ),
        )
        conn.commit()
    finally:
        conn.close()


@_BOTH_DISPOSITIONS
def test_first_validation_environment_reject_of_a_replay_replays(
    nf1112_coord: Path, manager: _Manager, to: str
) -> None:
    task_id = f"NF02929_FIRST_{to}".upper()
    _as_a_replay(nf1112_coord, task_id)

    reply = _reject(task_id, to=to, failure_category=_CATEGORY)

    assert reply["failure_category"] == _CATEGORY
    assert reply["automatic_validation_replay"] == {
        "attempted": True,
        "succeeded": True,
        "reason": f"validation_only_replay_started:{_CATEGORY}",
        "request_id": _REPLAY_REQUEST,
    }
    assert manager.launch_calls == [{"task_id": task_id}]
    assert _row(nf1112_coord, task_id)["status"] == "pending"
    assert _card(nf1112_coord, task_id)["rejection_disposition"][
        "rejected_validation_only_replay"
    ] is True
    (recovery,) = _events(nf1112_coord, task_id, "blocked_rework_recovery")
    assert recovery["infra_reject_replay"] is True
    assert recovery["validation_only_replay"] is True
    assert recovery["automatic_replay_key"]["failure_category"] == _CATEGORY


@_BOTH_DISPOSITIONS
def test_the_same_failure_on_the_same_candidate_is_skipped(
    nf1112_coord: Path, manager: _Manager, to: str
) -> None:
    task_id = f"NF02929_REPEAT_{to}".upper()
    _as_a_replay(nf1112_coord, task_id)
    in_review = _row(nf1112_coord, task_id)

    first = _reject(task_id, to=to, failure_category=_CATEGORY)
    assert first["automatic_validation_replay"]["succeeded"] is True

    # The replay measured the same environment failure and came back to review.
    _restore(nf1112_coord, task_id, in_review)
    second = _reject(task_id, to=to, failure_category=_CATEGORY)

    assert second["automatic_validation_replay"] == {
        "attempted": False,
        "succeeded": False,
        "reason": f"{validation_replay_policy.SKIP_REASON}:{_CATEGORY}",
        "request_id": None,
    }
    assert second["automatic_validation_replay"]["reason"] == (
        "environment_failure_repeated:validation_environment"
    )
    assert manager.launch_calls == [{"task_id": task_id}]
    assert len(_events(nf1112_coord, task_id, "blocked_rework_recovery")) == 1
    assert _row(nf1112_coord, task_id)["status"] == to


@pytest.mark.parametrize(
    "category", ["provider_runtime", "cancellation_or_timeout", "scope_violation", "", None]
)
def test_every_other_category_keeps_the_one_shot_refusal(
    monkeypatch: pytest.MonkeyPatch, category: str | None
) -> None:
    def recovery_is_not_wanted(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("a one-shot refusal must not recover")

    monkeypatch.setattr(core, "recover_blocked_rework", recovery_is_not_wanted)
    rejection = {"rejected_validation_only_replay": True, "failure_category": category}

    assert validation_replay_policy.base_drift_replay_refusal(rejection) == _ONE_SHOT
    assert server._automatic_validation_replay(
        "NF02929_OTHER", str(category or ""), {"rejection_disposition": rejection}
    ) == {"attempted": False, "succeeded": False, "reason": _ONE_SHOT, "request_id": None}


def test_the_recovery_shares_the_decision() -> None:
    """The recovery transaction asks the same owner: only the category differs."""
    rejection = {
        "to": "pending",
        "validation_only": True,
        "rejected_validation_only_replay": True,
        "request_id": _NF1112_REQUEST,
    }
    predecessor = {"request_id": _NF1112_REQUEST, "changed_path_hashes": {"a.py": "0" * 64}}
    other = {"rejection_disposition": {**rejection, "failure_category": "provider_runtime"}}
    env = {
        "rejection_disposition": {**rejection, "failure_category": _CATEGORY},
        "rework_predecessor": predecessor,
    }

    assert task_store._infra_reject_replay_refusal(other, "pending") == (
        "infra_reject_replay_already_replayed"
    )
    assert task_store._infra_reject_replay_refusal(env, "pending") is None


def test_the_repeated_refusal_names_a_call_that_accepts_validation_failed() -> None:
    assert validation_replay_policy.REPLAY_REPEATED_NEXT_ACTION != (
        "aiworkhub_agent_retry_finalization"
    )
    assert validation_replay_policy.REPLAY_REPEATED_NEXT_ACTION == "aiworkhub_task_reject_review"
    arguments = dict(validation_replay_policy.REPLAY_REPEATED_NEXT_ARGUMENTS)
    assert arguments["failure_category"] in validation_replay_policy.CAPPED_CATEGORIES
    assert arguments["validation_only"] is False
    json.dumps(arguments)  # the reply carries it verbatim
