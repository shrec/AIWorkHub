"""NF-2026-02753: deterministic exploration share in select_worker."""

from __future__ import annotations

import pytest

from aiworkhub import workforce_router as wr

TASK_IDS = tuple(f"task-{index:03d}" for index in range(100))
# Exact count of exploration picks for TASK_IDS at share 0.25 (hash of task id).
EXPECTED_EXPLORATION_PICKS = 30


def _worker(worker_id: str, samples: int, *, available: bool = True) -> wr.WorkerCapability:
    return wr.WorkerCapability.build(
        worker_id=worker_id,
        adapter_id="claude_cli",
        model=f"model-{worker_id}",
        provider="anthropic",
        supports=["code"],
        max_risk="critical",
        available=available,
        evidence=wr.OutcomeEvidence(
            accepted_rate=0.9,
            review_ready_rate=0.9,
            validation_failure_rate=0.05,
            sample_count=samples,
        ),
    )


def _task(task_id: str, *, risk: str = "medium", rework: bool = False) -> wr.TaskRequirements:
    return wr.TaskRequirements.build(
        task_id=task_id, repo_id="repo", kinds=["code"], risk=risk, rework=rework
    )


def _picks(workers, **task_kwargs) -> list[wr.WorkforceDecision]:
    return [wr.select_worker(_task(task_id, **task_kwargs), workers) for task_id in TASK_IDS]


def _explored(decisions) -> int:
    return sum(1 for d in decisions if d.policy.get("selection_reason") == "exploration")


@pytest.fixture
def share(monkeypatch):
    def _set(value: str) -> None:
        monkeypatch.setenv(wr.EXPLORATION_SHARE_ENV, value)

    return _set


def test_share_zero_matches_the_ranked_pick(share) -> None:
    share("0")
    workers = [_worker("proven", 12), _worker("fresh", 0)]
    for task_id in TASK_IDS:
        task = _task(task_id)
        assert wr.select_worker(task, workers) == wr.rank_workforce(task, workers)


def test_fixed_task_ids_give_the_exact_exploration_count(share) -> None:
    share("0.25")
    workers = [_worker("proven", 12), _worker("fresh", 0)]
    decisions = _picks(workers)
    assert _explored(decisions) == EXPECTED_EXPLORATION_PICKS
    assert [d.selected_worker_id for d in decisions] == [
        d.selected_worker_id for d in _picks(workers)
    ]
    for task_id, decision in zip(TASK_IDS, decisions):
        ranked = wr.rank_workforce(_task(task_id), workers)
        assert decision.candidates == ranked.candidates
        if decision.policy.get("selection_reason") == "exploration":
            assert decision.selected_worker_id == "fresh"
            assert decision.policy["ranked_best_worker_id"] == "proven"
        else:
            assert decision.selected_worker_id == ranked.selected_worker_id


@pytest.mark.parametrize("risk", ["high", "critical"])
def test_high_tiers_never_explore(share, risk) -> None:
    share("0.25")
    assert _explored(_picks([_worker("proven", 12), _worker("fresh", 0)], risk=risk)) == 0


def test_rework_cards_never_explore(share) -> None:
    share("0.25")
    assert _explored(_picks([_worker("proven", 12), _worker("fresh", 0)], rework=True)) == 0


def test_fully_evidenced_runners_never_explore(share) -> None:
    share("0.25")
    workers = [_worker("a", wr.MIN_OUTCOME_SAMPLES), _worker("b", 12)]
    assert _explored(_picks(workers)) == 0


def test_unlaunchable_under_sampled_runner_is_never_picked(share) -> None:
    share("0.25")
    workers = [_worker("proven", 12), _worker("fresh", 0, available=False)]
    decisions = _picks(workers)
    assert _explored(decisions) == 0
    assert {d.selected_worker_id for d in decisions} == {"proven"}


@pytest.mark.parametrize("raw", ["nan", "garbage", "-1"])
def test_bad_env_values_turn_exploration_off(share, raw) -> None:
    share(raw)
    assert wr.exploration_share() == 0.0


def test_env_value_is_capped(share) -> None:
    share("1")
    assert wr.exploration_share() == wr.EXPLORATION_SHARE_MAX
