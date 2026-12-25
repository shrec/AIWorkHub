"""NF-2026-03184: a reviewer launch refused for host capacity waits, never fails.

A launch refused with ``concurrency_limit_reached`` (or a memory or provider
limit admission refusal, or ``ledger_snapshot_unproven``) is returned before any
reviewer card or reservation row exists, so it says nothing about the route.
The action goes back to pending and the next pass launches the same planned
attempt. Any other refusal still ends the chain as ``reviewer_launch_failed``.

Fakes only: no provider CLI is started and no real process is probed.
"""

from __future__ import annotations

import sys
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import pytest  # noqa: E402
import test_review_orchestrator as base  # noqa: E402
import test_reviewer_dead_after_restart_relaunch_nf03003 as dead  # noqa: E402
from aiworkhub import launch_admission, review_lifecycle, review_orchestrator  # noqa: E402

NOW = base.NOW
REFUSALS = (
    launch_admission.CONCURRENCY_REFUSAL,
    launch_admission.MEMORY_REFUSAL_PREFIX + '{"reason": "memory_capacity_insufficient"}',
    launch_admission.PROVIDER_LIMIT_REFUSAL_PREFIX + "copilot:3",
    "ledger_snapshot_unproven",
)


class _CapacityManager(dead._LedgerManager):
    """Refuses every NEW reviewer launch with ``refusal`` while it is set.

    A reviewer that already has a request is never refused: the real launcher
    returns a refusal only before any reservation row exists.
    """

    def __init__(self, repo: Path) -> None:
        super().__init__(repo)
        self.refusal = ""
        self.refused: list[str] = []

    def launch_quality_reviewer(self, **kwargs):
        task_id = kwargs["reviewer_task_id"]
        if self.refusal and task_id not in self.requests_by_task:
            self.refused.append(task_id)
            return {"ok": False, "error": self.refusal}
        return super().launch_quality_reviewer(**kwargs)


def _first_chain(tmp_path: Path, manager: _CapacityManager):
    driver = review_orchestrator.ReviewOrchestrator(
        manager,
        db_path=tmp_path / "nf03184.sqlite",
        route_selector=lambda *_args: dict(base.FIRST_ROUTE),
    )
    chain = driver.ensure_chain(
        target_task_id="TARGET", target_request_id="target-request", claim_epoch=1,
        packet_sha256="a" * 64, candidate_sha256="b" * 64, now=NOW,
        **base._one_lens_plan(),
    )
    return driver, chain


def _states(driver) -> set[str]:
    return {row["state"] for row in review_lifecycle.rows_for_test(driver.db_path)}


@pytest.mark.parametrize("refusal", REFUSALS)
def test_first_launch_refused_for_capacity_stays_pending_then_launches_once(
    tmp_path: Path, refusal: str,
) -> None:
    manager = _CapacityManager(tmp_path)
    manager.refusal = refusal
    driver, chain = _first_chain(tmp_path, manager)
    pending_before = review_lifecycle.lifecycle_counts(driver.db_path)["pending"]

    deferred = driver.drain(max_actions=1, now=NOW)

    assert deferred.failed == 0
    assert deferred.pending == 1
    assert manager.refused and not manager.provider_launches
    assert "failed" not in _states(driver)
    assert review_lifecycle.lifecycle_counts(driver.db_path)["pending"] == pending_before
    [attempt] = driver._route_attempts(chain.chain_id, "correctness")
    assert attempt["state"] == "planned"

    manager.refusal = ""
    assert base._drain_lens(driver, "correctness").failed == 0

    assert len(manager.provider_launches) == 1
    [attempt] = driver._route_attempts(chain.chain_id, "correctness")
    assert attempt["state"] == "launched"
    assert driver.drain(max_actions=1, now=NOW).failed == 0
    assert len(manager.provider_launches) == 1, "launched exactly once"


def test_other_launch_refusal_still_ends_as_reviewer_launch_failed(tmp_path: Path) -> None:
    manager = _CapacityManager(tmp_path)
    manager.refusal = "some_unrelated_refusal"
    driver, _chain = _first_chain(tmp_path, manager)

    result = driver.drain(max_actions=1, now=NOW)

    assert result.failed == 1
    failed = [
        row for row in review_lifecycle.rows_for_test(driver.db_path)
        if row["state"] == "failed"
    ]
    assert failed and "reviewer_launch_failed" in str(failed[0].get("error") or failed[0])


@pytest.mark.parametrize("refusal", REFUSALS)
def test_successor_launch_refused_for_capacity_does_not_retire_or_consume_it(
    tmp_path: Path, refusal: str,
) -> None:
    manager = _CapacityManager(tmp_path)
    driver, chain = _first_chain(tmp_path, manager)
    first_task = driver._reviewer_task_id(chain.chain_identity, "correctness")
    driver.route_selector = base._two_route_selector(first_task)
    assert driver.drain(max_actions=1, now=NOW).completed == 1
    first_request = manager.requests_by_task[first_task]
    manager.status_results[first_request] = base._terminal_status(first_request, first_task)
    manager.refusal = refusal

    deferred = driver.drain(max_actions=1, now=NOW)

    assert deferred.failed == 0
    assert len(manager.provider_launches) == 1
    attempts = driver._route_attempts(chain.chain_id, "correctness")
    assert [row["state"] for row in attempts] == ["retired", "planned"]
    assert attempts[1]["attempt_index"] == 2
    assert "failed" not in _states(driver)

    manager.refusal = ""
    assert base._drain_lens(driver, "correctness").failed == 0

    assert len(manager.provider_launches) == 2
    attempts = driver._route_attempts(chain.chain_id, "correctness")
    assert [row["state"] for row in attempts] == ["retired", "launched"]
    assert attempts[1]["attempt_index"] == 2
    driver.drain(max_actions=1, now=NOW)
    assert len(manager.provider_launches) == 2, "the successor launched exactly once"


@pytest.mark.parametrize("refusal", REFUSALS)
def test_settlement_relaunch_survives_a_capacity_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str,
) -> None:
    manager = _CapacityManager(tmp_path)
    _, driver, chain = _bind_chain(tmp_path, monkeypatch, manager)
    dead._running(manager, dead._last(driver, chain, "correctness"), dead.DEAD_PID)
    dead._running(manager, dead._last(driver, chain, "security"), dead.ALIVE_PID)
    manager.refusal = refusal

    refused = dead._settle(driver)

    assert manager.refused, "the relaunch was attempted and refused"
    assert refused == {"attempted": 0, "completed": 0, "failed": 0}
    assert driver._lens_blocker_reasons(chain.chain_id) == {}
    assert manager.events == [] or not any(
        event.get("event_type") == "review_orchestrator_lens_blocked"
        for event in manager.events
    )
    assert len(dead._launches_for(manager, "correctness")) == 1

    # The refused relaunch left its planned attempt behind; the lens's live
    # accept action resumes it on a later pass once a slot is free.
    manager.refusal = ""
    resumed = base._drain_lens(driver, "correctness", now=dead.LATER)

    assert resumed.failed == 0
    assert len(dead._launches_for(manager, "correctness")) == 2
    attempts = driver._route_attempts(chain.chain_id, "correctness")
    assert [row["state"] for row in attempts] == ["retired", "launched"]
    assert driver._lens_blocker_reasons(chain.chain_id) == {}
    dead._settle(driver)
    assert len(dead._launches_for(manager, "correctness")) == 2, "relaunched exactly once"
    assert driver._lens_blocker_reasons(chain.chain_id) == {}


def _bind_chain(tmp_path: Path, monkeypatch, manager):
    """``dead._chain`` over an already-built manager."""
    dead._pin_liveness(monkeypatch)
    driver = review_orchestrator.ReviewOrchestrator(
        manager,
        db_path=tmp_path / "nf03184-settle.sqlite",
        route_selector=base._unlimited_route_selector(),
    )
    chain = driver.ensure_chain(
        target_task_id="TARGET", target_request_id="target-request", claim_epoch=1,
        packet_sha256="a" * 64, candidate_sha256="b" * 64, now=NOW,
        **base._lens_plan(dead.LENSES),
    )
    for _ in range(8):
        driver.drain(max_actions=1, now=NOW)
    for lens in dead.LENSES:
        assert dead._last(driver, chain, lens)["state"] == "launched", lens
    return manager, driver, chain
