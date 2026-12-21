"""NF-2026-02925: a card brought to review_ready by retry_finalization gets its
required reviewers, once per lens.

Measured on another install: ``aiworkhub_agent_retry_finalization`` brought a
card to review_ready and no required reviewer started. ``retry_finalize_failed``
rewrites ``attempt-artifacts/<request>`` in place, so the manifest digest -- the
chain's ``packet_sha256`` -- always changes, while the chain stays keyed on
``(task, request, claim_epoch)``. Re-seeding raised ``chain_identity_conflict``
and the old chain's launch check stopped on ``target_packet_identity_invalid``.
A manager then launched a reviewer by hand, and a later automatic pass launched
a second reviewer for the same lens.

Fakes only: no provider CLI is started.
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import timedelta
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_review_orchestrator as base  # noqa: E402
from aiworkhub import process_launcher_accept_review  # noqa: E402
from aiworkhub import review_lifecycle  # noqa: E402
from aiworkhub import review_orchestrator  # noqa: E402

NOW = base.NOW
TASK = "TARGET"
REQUEST = "target-request"
FIRST_PACKET = "a" * 64
RETRIED_PACKET = "c" * 64
CANDIDATE = "b" * 64
REQUIRED = ["code_quality", "correctness", "security"]
HAND_LAUNCHED = "QUALITY_REVIEW_MANUAL_SECURITY"


def _first_route(*_args) -> dict[str, str]:
    return dict(base.FIRST_ROUTE)


def _driver(tmp_path: Path, manager) -> review_orchestrator.ReviewOrchestrator:
    return review_orchestrator.ReviewOrchestrator(
        manager, db_path=tmp_path / "nf02925.sqlite", route_selector=_first_route,
    )


def _seed(driver, packet: str) -> review_lifecycle.ReviewChain:
    return driver.ensure_chain(
        target_task_id=TASK, target_request_id=REQUEST, claim_epoch=1,
        packet_sha256=packet, candidate_sha256=CANDIDATE, now=NOW,
    )


def _drain(driver, passes: int = 4) -> None:
    for _ in range(passes):
        driver.drain(max_actions=12, now=NOW)


def _launched(manager) -> list[str]:
    return sorted(call["lens"] for call in manager.provider_launches)


def _failure_reasons(db_path: Path, chain_id: int) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        return [
            str(row[0]) for row in conn.execute(
                "SELECT failure_reason FROM review_action_outbox "
                "WHERE chain_id=? AND state='failed'",
                (chain_id,),
            )
        ]
    finally:
        conn.close()


def _retry_finalized(tmp_path: Path, manager):
    """A chain seeded on the first finalization, then a retry_finalization that
    rewrote the artifacts: the card now carries another manifest digest."""
    driver = _driver(tmp_path, manager)
    first = _seed(driver, FIRST_PACKET)
    manager.target_status = base._target_status(packet_sha256=RETRIED_PACKET)
    driver.drain(max_actions=12, now=NOW)
    # The stale chain can only fail its launch check on the old packet.
    assert manager.provider_launches == []
    assert any(
        reason.endswith("target_packet_identity_invalid")
        for reason in _failure_reasons(driver.db_path, first.chain_id)
    )
    return driver, first


# --- acceptance 1: the retried card reaches the same launch as a first one ---


def test_first_finalization_launches_every_required_lens(tmp_path: Path) -> None:
    manager = base._FailoverManager(tmp_path)
    manager.target_status = base._target_status(packet_sha256=RETRIED_PACKET)
    driver = _driver(tmp_path, manager)
    _seed(driver, RETRIED_PACKET)

    _drain(driver)

    assert _launched(manager) == REQUIRED


def test_retry_finalization_reseed_launches_every_required_lens_once(
    tmp_path: Path,
) -> None:
    manager = base._FailoverManager(tmp_path)
    driver, first = _retry_finalized(tmp_path, manager)

    # Raised chain_identity_conflict before the fix: the review never seeded.
    retried = _seed(driver, RETRIED_PACKET)

    assert retried.chain_id != first.chain_id
    assert retried.chain_identity["packet_sha256"] == RETRIED_PACKET
    assert len(retried.actions) == len(review_lifecycle.PLAN)
    _drain(driver)
    assert _launched(manager) == REQUIRED, "the same launch as a first finalization"

    _drain(driver)
    assert len(manager.provider_launches) == len(REQUIRED), "once per lens"
    # Seeding the same bytes again replays the chain; it never supersedes it.
    assert _seed(driver, RETRIED_PACKET).chain_id == retried.chain_id


# --- acceptance 2: a reviewer already bound to the request answers for its lens


def _bind_by_hand(monkeypatch, substatus: dict[str, str]) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    def rows(_repo, task_id: str, request_id: str, **_kwargs) -> list[dict]:
        calls.append((task_id, request_id))
        if (task_id, request_id) != (TASK, REQUEST):
            return []
        return [{
            "task_id": HAND_LAUNCHED, "lens": "security",
            "packet_sha256": RETRIED_PACKET,
            "terminal_substatus": substatus["value"], "receipt": None,
        }]

    monkeypatch.setattr(process_launcher_accept_review, "bound_reviewer_rows", rows)
    return calls


@pytest.mark.parametrize("standing", ["", "review_ready", "accepted"])
def test_hand_launched_reviewer_is_never_launched_twice(
    tmp_path: Path, monkeypatch, standing: str,
) -> None:
    substatus = {"value": standing}
    calls = _bind_by_hand(monkeypatch, substatus)
    manager = base._FailoverManager(tmp_path)
    driver, _first = _retry_finalized(tmp_path, manager)
    _seed(driver, RETRIED_PACKET)

    _drain(driver)

    assert (TASK, REQUEST) in calls
    assert _launched(manager) == ["code_quality", "correctness"]
    # The settlement pass, long after the readiness window, launches no second one.
    later = NOW + 10 * timedelta(seconds=review_orchestrator._LENS_SETTLE_WINDOW_SECONDS)
    driver.settle_required_lenses(max_relaunches=4, now=later)
    _drain(driver)
    assert _launched(manager) == ["code_quality", "correctness"]

    # Should the hand-launched reviewer fail, the lens is launched -- once.
    substatus["value"] = "worker_failed"
    _drain(driver)
    _drain(driver)
    assert _launched(manager) == REQUIRED


def test_bound_reviewer_gates_a_first_finalization_too(
    tmp_path: Path, monkeypatch,
) -> None:
    _bind_by_hand(monkeypatch, {"value": ""})
    manager = base._FailoverManager(tmp_path)
    manager.target_status = base._target_status(packet_sha256=RETRIED_PACKET)
    driver = _driver(tmp_path, manager)
    _seed(driver, RETRIED_PACKET)

    _drain(driver)

    assert _launched(manager) == ["code_quality", "correctness"]


# --- supersede is bounded: evidence of an effect is never erased -------------


def _db(tmp_path: Path) -> Path:
    return tmp_path / "lifecycle.sqlite"


def _create(tmp_path: Path, packet: str) -> review_lifecycle.ReviewChain:
    return review_lifecycle.create_or_replay_chain(
        _db(tmp_path), target_task_id=TASK, target_request_id=REQUEST,
        claim_epoch=1, packet_sha256=packet, candidate_sha256=CANDIDATE, now=NOW,
    )


def _reserve(tmp_path: Path) -> review_lifecycle.ReviewAction:
    action = review_lifecycle.reserve_next_action(
        _db(tmp_path), owner="nf02925", lease_token="lease", now=NOW,
    )
    assert action is not None and action.action_type == "launch"
    return action


def _complete(tmp_path: Path, action, receipt: dict) -> None:
    assert review_lifecycle.complete_action(
        _db(tmp_path), action_id=action.action_id, owner="nf02925",
        lease_token="lease", receipt=receipt, now=NOW,
    )


def _delete_trigger_present(tmp_path: Path) -> bool:
    conn = sqlite3.connect(_db(tmp_path))
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' "
            "AND name='trg_review_action_completed_no_delete'"
        ).fetchone() is not None
    finally:
        conn.close()


def test_obsolete_bookkeeping_does_not_block_the_supersede(tmp_path: Path) -> None:
    first = _create(tmp_path, FIRST_PACKET)
    _complete(tmp_path, _reserve(tmp_path), {
        "obsolete_reason": "lens_not_required_by_tier:low",
        "result": {"ok": True, "state": "obsolete", "task_id": TASK},
    })

    retried = _create(tmp_path, RETRIED_PACKET)

    assert retried.chain_id != first.chain_id
    assert retried.chain_identity["packet_sha256"] == RETRIED_PACKET
    assert _delete_trigger_present(tmp_path), "completed rows stay undeletable"
    counts = review_lifecycle.lifecycle_counts(_db(tmp_path))
    assert counts.get("completed", 0) == 0
    assert counts.get("pending", 0) == len(review_lifecycle.PLAN)


def test_a_launched_reviewer_is_never_erased_by_a_reseed(tmp_path: Path) -> None:
    first = _create(tmp_path, FIRST_PACKET)
    _complete(tmp_path, _reserve(tmp_path), {
        "reviewer_task_id": "QUALITY_REVIEW_X", "reviewer_request_id": "review-1",
        "result": {"ok": True, "state": "starting"},
    })

    with pytest.raises(review_lifecycle.ReviewLifecycleError) as raised:
        _create(tmp_path, RETRIED_PACKET)

    assert raised.value.code == "chain_identity_conflict"
    assert _create(tmp_path, FIRST_PACKET).chain_id == first.chain_id
    assert _delete_trigger_present(tmp_path)


def test_a_reserved_action_blocks_the_supersede(tmp_path: Path) -> None:
    first = _create(tmp_path, FIRST_PACKET)
    _reserve(tmp_path)

    with pytest.raises(review_lifecycle.ReviewLifecycleError) as raised:
        _create(tmp_path, RETRIED_PACKET)

    assert raised.value.code == "chain_identity_conflict"
    assert _create(tmp_path, FIRST_PACKET).chain_id == first.chain_id
