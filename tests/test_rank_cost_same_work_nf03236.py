"""Route ranking compares the cost of the same kind of work (NF-2026-03236).

``rank_task`` used to estimate a route's cost from an average over ALL of its
attempts, so a route that mostly reviews (short runs) looked cheaper than one
that mostly implements, although on the same work it costs more.  A route with
no attempt had no cost at all and never got tried.  These tests pin that cost
is now read from the partition of the requested work (review or other work),
that an untried route is priced from the published price ratio, and that the
overall outcome numbers keep their values.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import cost_ledger, workforce_catalog, workforce_router

OPUS = "claude-opus-5-5"
SONNET = "claude-sonnet-5-5"
UNPRICED = "gpt-5.5"


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".aiworkhub/config").mkdir(parents=True)
    (root / ".aiworkhub/project.json").write_text("{}\n", encoding="utf-8")
    return root


def _usage(attempts: int, tokens: int, cost_per_attempt: float) -> dict[str, Any]:
    """One partition: ``tokens`` and ``cost_per_attempt`` are per attempt."""
    total_tokens = attempts * tokens
    return {
        "attempts": attempts,
        "total_tokens": total_tokens,
        "estimated_tokens_per_attempt": tokens if attempts else None,
        "cost_usd_per_1k_tokens": (
            cost_per_attempt * 1000.0 / tokens if attempts and tokens else None
        ),
    }


def _outcomes(review: dict[str, Any], work: dict[str, Any]) -> dict[str, Any]:
    """Overall numbers computed from the partitions, as build_catalog does."""
    attempts = review["attempts"] + work["attempts"]
    tokens = review["total_tokens"] + work["total_tokens"]
    cost = sum(
        part["attempts"]
        * (part["estimated_tokens_per_attempt"] or 0)
        * (part["cost_usd_per_1k_tokens"] or 0.0)
        / 1000.0
        for part in (review, work)
    )
    return {
        "sample_count": 0,
        "attempt_count": attempts,
        "total_tokens": tokens,
        "estimated_tokens_per_attempt": round(tokens / attempts) if attempts else None,
        "cost_usd_per_1k_tokens": cost * 1000.0 / tokens if tokens else None,
        "usage_by_work": {"review": review, "work": work},
    }


def _worker(
    model: str,
    *,
    outcomes: dict[str, Any] | None = None,
    provider: str = "anthropic",
    adapter_id: str = "claude_cli",
) -> dict[str, Any]:
    return {
        "worker_id": model,
        "adapter_id": adapter_id,
        "model": model,
        "provider": provider,
        "enabled": True,
        "supports": ["code", "review"],
        "tools": ["filesystem"],
        "max_context_tokens": 1000,
        "max_risk": "high",
        "quality_ceiling": 1.0,
        "manager_score_adjustment": 0.0,
        "available": True,
        "outcomes": outcomes if outcomes is not None else {"sample_count": 0},
        "cost_per_accepted_outcome": {},
    }


def _task(kind: str) -> workforce_router.TaskRequirements:
    return workforce_router.TaskRequirements.build(
        task_id="T-same-work",
        repo_id="repo",
        kinds=[kind],
        risk="medium",
        tool_needs=["filesystem"],
    )


def _rank(tmp_path: Path, kind: str, workers: list[dict[str, Any]]) -> dict[str, Any]:
    return workforce_catalog.rank_task(
        _root(tmp_path), _task(kind), catalog={"workers": workers}
    )


def _candidate(decision: dict[str, Any], model: str) -> dict[str, Any]:
    return next(item for item in decision["candidates"] if item["model"] == model)


def _sources(decision: dict[str, Any], model: str) -> dict[str, str]:
    return _candidate(decision, model)["score_components"]["evidence_sources"]


def _measured_pair() -> list[dict[str, Any]]:
    # opus mostly reviews: 170 reviews at $1.22 / 683k tokens each.
    opus = _outcomes(_usage(170, 683_000, 1.22), _usage(0, 0, 0.0))
    # sonnet: 13 reviews at $0.38 / 398k tokens and 121 implementation runs
    # at $3.35 / 10.9M tokens, so its overall average is about $3.06.
    sonnet = _outcomes(_usage(13, 398_000, 0.38), _usage(121, 10_900_000, 3.35))
    return [_worker(OPUS, outcomes=opus), _worker(SONNET, outcomes=sonnet)]


def test_review_is_ranked_on_review_cost_not_the_overall_average(tmp_path: Path) -> None:
    workers = _measured_pair()
    overall = {w["model"]: w["outcomes"] for w in workers}
    # The overall average alone favours opus: this is what the base selected.
    opus_overall = (
        overall[OPUS]["cost_usd_per_1k_tokens"] * overall[OPUS]["estimated_tokens_per_attempt"]
    )
    sonnet_overall = (
        overall[SONNET]["cost_usd_per_1k_tokens"]
        * overall[SONNET]["estimated_tokens_per_attempt"]
    )
    assert opus_overall < sonnet_overall

    decision = _rank(tmp_path, "review", workers)

    assert decision["selected_model"] == SONNET
    components = _candidate(decision, SONNET)["score_components"]
    assert components["estimated_cost_usd"] == pytest.approx(0.38, rel=1e-3)
    assert _candidate(decision, OPUS)["score_components"]["estimated_cost_usd"] == (
        pytest.approx(1.22, rel=1e-3)
    )
    assert _sources(decision, SONNET)["cost_usd_per_1k_tokens"] == "observed"
    assert _sources(decision, SONNET)["estimated_tokens"] == "observed"


def test_code_work_is_ranked_on_the_work_partition(tmp_path: Path) -> None:
    decision = _rank(tmp_path, "code", _measured_pair())

    # opus never implemented: it is priced from sonnet's work rate by the
    # published price ratio, and costs more than sonnet's measured work run.
    assert decision["selected_model"] == SONNET
    opus = _candidate(decision, OPUS)["score_components"]
    sonnet = _candidate(decision, SONNET)["score_components"]
    assert _sources(decision, OPUS)["cost_usd_per_1k_tokens"] == "published_price_ratio"
    assert opus["cost_usd_per_1k_tokens"] == pytest.approx(
        sonnet["cost_usd_per_1k_tokens"]
        * cost_ledger.published_input_price(OPUS)
        / cost_ledger.published_input_price(SONNET)
    )


def test_untried_route_is_priced_by_ratio_against_the_measured_reference(
    tmp_path: Path,
) -> None:
    measured = _outcomes(_usage(20, 400_000, 0.40), _usage(0, 0, 0.0))
    workers = [_worker(OPUS), _worker(SONNET, outcomes=measured)]

    decision = _rank(tmp_path, "review", workers)

    assert decision["selected_model"] == SONNET
    assert _sources(decision, OPUS)["cost_usd_per_1k_tokens"] == "published_price_ratio"
    ratio = cost_ledger.published_input_price(OPUS) / cost_ledger.published_input_price(SONNET)
    assert _candidate(decision, OPUS)["score_components"]["cost_usd_per_1k_tokens"] == (
        pytest.approx(measured["usage_by_work"]["review"]["cost_usd_per_1k_tokens"] * ratio)
    )
    # Its token estimate is the measured routes' median, not the 100k prior.
    assert _sources(decision, OPUS)["estimated_tokens"] == "partition_median"
    assert _candidate(decision, OPUS)["score_components"]["estimated_tokens"] == 400_000


@pytest.mark.parametrize("kind", ["review", "code"])
def test_nothing_measured_selects_the_lowest_published_price(
    tmp_path: Path, kind: str
) -> None:
    workers = [
        _worker(OPUS),
        _worker(UNPRICED, provider="openai", adapter_id="codex_cli"),
        _worker(SONNET),
    ]

    decision = _rank(tmp_path, kind, workers)

    assert decision["selected_model"] == SONNET
    assert _sources(decision, SONNET)["cost_usd_per_1k_tokens"] == "published_price"
    assert _sources(decision, OPUS)["cost_usd_per_1k_tokens"] == "published_price"
    assert _sources(decision, UNPRICED)["cost_usd_per_1k_tokens"] == "unknown"
    order = [item["model"] for item in decision["candidates"]]
    assert order.index(SONNET) < order.index(OPUS) < order.index(UNPRICED)
    # Every route is priced on the same (prior) token estimate.
    tokens = {
        item["score_components"]["estimated_tokens"] for item in decision["candidates"]
    }
    assert len(tokens) == 1


def test_route_measured_only_in_the_other_partition_uses_its_overall_rate(
    tmp_path: Path,
) -> None:
    other = _outcomes(_usage(0, 0, 0.0), _usage(20, 50_000, 0.50))
    reference = _outcomes(_usage(20, 400_000, 0.40), _usage(0, 0, 0.0))
    workers = [
        _worker(SONNET, outcomes=reference),
        _worker(UNPRICED, outcomes=other, provider="openai", adapter_id="codex_cli"),
    ]

    decision = _rank(tmp_path, "review", workers)

    candidate = _candidate(decision, UNPRICED)["score_components"]
    assert _sources(decision, UNPRICED)["cost_usd_per_1k_tokens"] == "observed_other_work"
    assert candidate["cost_usd_per_1k_tokens"] == pytest.approx(other["cost_usd_per_1k_tokens"])


def test_catalog_without_usage_by_work_keeps_the_overall_numbers(tmp_path: Path) -> None:
    flat = {"sample_count": 0, "attempt_count": 3, "estimated_tokens_per_attempt": 2_000,
            "cost_usd_per_1k_tokens": 0.5}
    decision = _rank(tmp_path, "review", [_worker(SONNET, outcomes=flat)])

    components = _candidate(decision, SONNET)["score_components"]
    assert components["cost_usd_per_1k_tokens"] == 0.5
    assert components["estimated_tokens"] == 2_000
    assert _sources(decision, SONNET)["cost_usd_per_1k_tokens"] == "observed"


def test_resolver_tokens_follow_own_partition_then_median_then_prior() -> None:
    def route(model: str, attempts: int, tokens: int) -> dict[str, Any]:
        return _worker(model, outcomes={"usage_by_work": {"work": _usage(attempts, tokens, 1.0)}})

    minimum = workforce_router.MIN_OUTCOME_SAMPLES
    routes = [
        route("claude-opus-5-5", minimum, 100),
        route("claude-sonnet-5-5", minimum + 2, 300),
        route("claude-haiku-5-5", minimum - 1, 9_999),
    ]
    resolved = workforce_catalog._resolve_route_costs(routes, "work")
    assert [(r["tokens"], r["tokens_source"]) for r in resolved] == [
        (100, "observed"),
        (300, "observed"),
        (200, "partition_median"),
    ]

    thin = [route("claude-opus-5-5", minimum - 1, 100), route("claude-sonnet-5-5", 1, 300)]
    assert [r["tokens"] for r in workforce_catalog._resolve_route_costs(thin, "work")] == [
        None,
        None,
    ]


def test_published_input_price_resolves_exact_alias_and_refuses_the_rest() -> None:
    table = cost_ledger._CLAUDE_CODE_MODEL_RATES_USD_PER_MTOK
    assert cost_ledger.published_input_price("claude-opus-5-5") == table["claude-opus-5-5"]["input"]
    assert cost_ledger.published_input_price("claude-opus-5-5-20260101") == (
        table["claude-opus-5-5"]["input"]
    )
    assert cost_ledger.published_input_price("opus") == table["claude-opus-5-6"]["input"]
    assert cost_ledger.published_input_price("claude-sonnet") == (
        table["claude-sonnet-5-6"]["input"]
    )
    assert cost_ledger.published_input_price("haiku") == table["claude-haiku-5-5"]["input"]
    assert cost_ledger.published_input_price("fable") == table["claude-fable-5-2"]["input"]
    for unlisted in ("claude-opus-5-7", "gpt-5.5", "xai/grok-4.6", "claude", ""):
        assert cost_ledger.published_input_price(unlisted) is None


def test_build_catalog_splits_usage_by_work_and_keeps_overall_fields(tmp_path: Path) -> None:
    root = _root(tmp_path)

    def process(task_id: str) -> dict[str, Any]:
        return {
            "request_id": f"r-{task_id}", "task_id": task_id, "runner": "codex_runner",
            "adapter_id": "codex_cli", "model": "gpt-5.5",
        }

    def usage(task_id: str, tokens: int, cost: float) -> dict[str, Any]:
        return {
            "task_id": task_id, "runner": "codex_runner", "model": "gpt-5.5",
            "total_tokens": tokens, "cost_usd": cost, "cost_known": True,
        }

    done = {"status": "finished", "terminal_substatus": "review_ready"}
    snapshot = workforce_catalog.build_catalog(
        root,
        cards=[
            {"task_id": "R1", "topic": "quality_review", **done},
            {"task_id": "W1", **done},
            {"task_id": "W2", **done},
        ],
        process_rows=[process("R1"), process("W1"), process("W2")],
        usage_rows=[usage("R1", 1_000, 1.0), usage("W1", 3_000, 6.0), usage("W2", 2_000, 2.0)],
        preflight={"providers": [{"adapter_id": "codex_cli", "launchable": True, "status": "ready"}]},
    )

    outcomes = next(row for row in snapshot["workers"] if row["worker_id"] == UNPRICED)["outcomes"]
    assert outcomes["total_tokens"] == 6_000
    assert outcomes["estimated_tokens_per_attempt"] == 2_000
    assert outcomes["cost_usd"] == 9.0
    assert outcomes["cost_usd_per_1k_tokens"] == 1.5
    assert outcomes["usage_by_work"] == {
        "review": {
            "attempts": 1, "total_tokens": 1_000,
            "estimated_tokens_per_attempt": 1_000, "cost_usd_per_1k_tokens": 1.0,
        },
        "work": {
            "attempts": 2, "total_tokens": 5_000,
            "estimated_tokens_per_attempt": 2_500, "cost_usd_per_1k_tokens": 1.6,
        },
    }
