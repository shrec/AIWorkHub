"""Workforce outcomes come from decided canonical cards (NF-2026-02901).

The catalog used to read outcomes only through the rotating process ledger,
matched models by exact string, and counted a card as accepted only while its
status was ``finished``.  Every enabled worker therefore published
``sample_count`` 0 beside thousands of decided cards, and ranking fell to the
lexical tie-break.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import task_store, workforce_catalog, workforce_router

_PINNED_OPUS = workforce_catalog.cli_model_discovery.CLAUDE_CLI_PINNED_MODELS["opus"]


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".aiworkhub/config").mkdir(parents=True)
    (root / ".aiworkhub/project.json").write_text("{}\n", encoding="utf-8")
    return root


def _configure(root: Path, *workers: dict[str, Any]) -> None:
    (root / workforce_catalog.CATALOG_RELATIVE_PATH).write_text(
        json.dumps({
            "schema_id": workforce_catalog.SCHEMA_ID,
            "revision": 1,
            "workers": list(workers),
        }),
        encoding="utf-8",
    )


def _default_worker(seed_id: str, **overrides: Any) -> dict[str, Any]:
    seed = next(
        item for item in workforce_catalog.DEFAULT_WORKERS if item["worker_id"] == seed_id
    )
    return {**seed, **overrides}


def _card(
    task_id: str,
    *,
    accepted: bool = True,
    model: str = _PINNED_OPUS,
    adapter_id: str = "claude_cli",
    runner: str = "claude_opus-5",
    risk: str = "medium",
    task_type: str = "code",
    **overrides: Any,
) -> dict[str, Any]:
    """One archived decided card: accepted, or failed by its own validation."""
    return {
        "task_id": task_id,
        "runner": runner,
        "status": "archived",
        "accepted_at": "2026-12-01T00:00:00+00:00" if accepted else None,
        "risk_tier": risk,
        "project_context": {"task_type": task_type},
        "terminal_review": {
            "substatus": "review_ready" if accepted else "validation_failed",
            "evidence": {"adapter_id": adapter_id, "model": model},
        },
        **overrides,
    }


def _build(
    root: Path,
    cards: list[dict[str, Any]],
    process_rows: list[dict[str, Any]] | None = None,
    adapters: tuple[str, ...] = ("claude_cli",),
) -> dict[str, Any]:
    return workforce_catalog.build_catalog(
        root,
        cards=cards,
        process_rows=process_rows or [],
        preflight={"providers": [
            {"adapter_id": adapter, "launchable": True, "status": "ready"}
            for adapter in adapters
        ]},
        now_epoch=2_000_000_000.0,
    )


def _row(snapshot: dict[str, Any], worker_id: str) -> dict[str, Any]:
    return next(row for row in snapshot["workers"] if row["worker_id"] == worker_id)


def test_archived_accepted_cards_count_without_any_process_row(tmp_path: Path) -> None:
    cards = [_card(f"ok-{i}") for i in range(4)] + [_card("bad", accepted=False)]

    snapshot = _build(_root(tmp_path), cards)

    row = _row(snapshot, "claude-opus-5")
    outcomes = row["outcomes"]
    assert outcomes["sample_count"] == 5
    assert outcomes["attempted_task_count"] == 5
    assert outcomes["accepted_rate"] == 0.8
    # An accepted card was review-ready first; a status-only test made this 0
    # and dragged the effective score to 0 with it.
    assert outcomes["review_ready_rate"] == 0.8
    assert outcomes["validation_failure_rate"] == 0.2
    assert outcomes["rate_basis"]["accepted_rate"]["numerator"] == 4
    assert outcomes["evidence_source"] == "observed"
    assert row["observed_score"] > 0
    # Live-state figures still come from the (empty) process ledger only.
    assert outcomes["attempt_count"] == 0
    assert outcomes["retry_rate"] is None
    assert outcomes["p50_latency_seconds"] is None
    assert snapshot["summary"]["observed"] == 1
    assert snapshot["summary"]["decided_cards"] == 5
    assert snapshot["summary"]["unattributed_decided_cards"] == 0


def test_the_store_projection_carries_the_acceptance_field() -> None:
    """``build_catalog`` reads the narrow summary projection, not whole cards."""
    value_paths, _typed = task_store._task_summary_layout()
    assert ("accepted_at",) in value_paths


def test_every_alias_spelling_attributes_cards_and_process_rows(tmp_path: Path) -> None:
    spellings = sorted(workforce_catalog.route_model_identities("opus"))
    assert {"opus", "claude-opus-5-5"} <= set(spellings)
    cards = [_card(f"T-{i}", model=name) for i, name in enumerate(spellings)]
    processes = [
        {
            "request_id": f"r-{i}", "task_id": f"T-{i}",
            "adapter_id": "claude_cli", "model": name,
            "started_at": "2026-12-01T00:00:00+00:00",
            "finished_at": "2026-12-01T00:01:00+00:00",
        }
        for i, name in enumerate(spellings)
    ]

    snapshot = _build(_root(tmp_path), cards, processes)

    outcomes = _row(snapshot, "claude-opus-5")["outcomes"]
    assert snapshot["summary"]["unattributed_process_rows"] == 0
    assert outcomes["attempt_count"] == len(spellings)
    assert outcomes["p50_latency_seconds"] == 60.0
    # Linked by both ledgers, counted once.
    assert outcomes["sample_count"] == len(spellings)
    assert outcomes["accepted_rate"] == 1.0


def test_a_renamed_worker_keeps_its_history(tmp_path: Path) -> None:
    root = _root(tmp_path)
    _configure(root, _default_worker("claude-opus-5", worker_id="house-lead"))
    with_evidence = [_card(f"E-{i}") for i in range(3)]
    runner_only = [_card(f"R-{i}", terminal_review={"substatus": "review_ready"}) for i in range(2)]

    row = _row(_build(root, with_evidence + runner_only), "house-lead")

    assert row["execution_runner"] != "claude_opus-5"
    assert row["outcomes"]["sample_count"] == 5
    assert row["outcomes"]["accepted_rate"] == 1.0


def test_history_survives_a_new_adapter_for_the_same_model_family(tmp_path: Path) -> None:
    root = _root(tmp_path)
    _configure(
        root,
        _default_worker("claude-opus-5", adapter_id="vscode_lm", model="claude-opus-5"),
    )

    row = _row(_build(root, [_card(f"T-{i}") for i in range(3)]), "claude-opus-5")

    assert row["adapter_id"] == "vscode_lm"
    assert row["outcomes"]["sample_count"] == 3
    # The new transport itself has still never been observed.
    assert row["route_observation"]["prior_observation_count"] == 0


def test_runner_attributes_a_card_that_records_no_model(tmp_path: Path) -> None:
    bare = {"terminal_review": {"substatus": "review_ready"}}
    cards = [
        _card("underscore", runner="claude_haiku", **bare),
        _card("worker-id", runner="claude-haiku", **bare),
        _card("vendor-only", runner="claude", **bare),
    ]

    snapshot = _build(_root(tmp_path), cards)

    assert _row(snapshot, "claude-haiku")["outcomes"]["sample_count"] == 2
    assert snapshot["summary"]["unattributed_decided_cards"] == 1


def test_a_model_no_row_declares_is_unattributed_not_guessed(tmp_path: Path) -> None:
    cards = [_card("other-model", model="claude-unlisted-9", runner="claude_opus-5")]

    snapshot = _build(_root(tmp_path), cards)

    assert snapshot["summary"]["observed"] == 0
    assert snapshot["summary"]["unattributed_decided_cards"] == 1


def test_a_process_row_never_credits_a_card_that_names_another_route(tmp_path: Path) -> None:
    """A card retried on Opus is Opus's acceptance, not the first route's."""
    snapshot = _build(
        _root(tmp_path),
        [_card("rerouted")],
        [{
            "request_id": "r1", "task_id": "rerouted",
            "adapter_id": "deepseek_vscode_lm", "model": "deepseek-v4-pro",
        }],
        adapters=("claude_cli", "deepseek_vscode_lm"),
    )

    assert _row(snapshot, "claude-opus-5")["outcomes"]["accepted_rate"] == 1.0
    deepseek = _row(snapshot, "deepseek-v4-pro")["outcomes"]
    assert deepseek["attempt_count"] == 1
    assert deepseek["sample_count"] == 0
    assert deepseek["accepted_rate"] is None


_HAIKU_ROW = {"adapter_id": "claude_cli", "model": "haiku"}
_OPUS_ROW = {"adapter_id": "claude_cli", "model": "opus"}
_UNDECLARED_ROW = {"adapter_id": "claude_cli", "model": "claude-unlisted-9"}


@pytest.mark.parametrize(
    ("rows", "credited"),
    [
        ([_OPUS_ROW], 1),
        ([_OPUS_ROW, {**_OPUS_ROW, "model": _PINNED_OPUS}], 1),
        ([_HAIKU_ROW, _OPUS_ROW], 0),
        ([_UNDECLARED_ROW, _OPUS_ROW], 0),
    ],
)
def test_a_process_row_identifies_a_bare_card_only_when_it_ran_on_one_route(
    tmp_path: Path, rows: list[dict[str, Any]], credited: int
) -> None:
    card = _card("bare", runner="claude", terminal_review={"substatus": "review_ready"})

    snapshot = _build(
        _root(tmp_path),
        [card],
        [{**row, "task_id": "bare", "request_id": f"r{i}"} for i, row in enumerate(rows)],
    )

    assert _row(snapshot, "claude-opus-5")["outcomes"]["sample_count"] == credited
    assert _row(snapshot, "claude-haiku")["outcomes"]["sample_count"] == 0
    assert snapshot["summary"]["unattributed_decided_cards"] == 1 - credited


def test_a_running_card_is_an_attempt_not_an_outcome(tmp_path: Path) -> None:
    card = _card("live", accepted=False, status="processing", terminal_review=None)

    snapshot = _build(
        _root(tmp_path), [card], [{**_OPUS_ROW, "task_id": "live", "request_id": "r1"}]
    )

    outcomes = _row(snapshot, "claude-opus-5")["outcomes"]
    assert (outcomes["attempt_count"], outcomes["attempted_task_count"]) == (1, 0)
    assert outcomes["accepted_rate"] is None
    assert snapshot["summary"]["decided_cards"] == 0


def _class_cards(
    prefix: str, model: str, risk: str, *, accepted: int, failed: int
) -> list[dict[str, Any]]:
    return [
        _card(
            f"{prefix}-{risk}-{i}", model=model, runner=f"claude_{prefix}",
            risk=risk, accepted=i < accepted,
        )
        for i in range(accepted + failed)
    ]


def _biased_history() -> list[dict[str, Any]]:
    """Haiku leads overall only because it was handed the easy cards."""
    return [
        *_class_cards("haiku", "haiku", "low", accepted=80, failed=0),
        *_class_cards("haiku", "haiku", "medium", accepted=12, failed=28),
        *_class_cards("opus-5", "opus", "medium", accepted=36, failed=4),
        *_class_cards("opus-5", "opus", "high", accepted=24, failed=56),
    ]


def test_outcomes_are_published_per_family_and_risk(tmp_path: Path) -> None:
    cards = _biased_history() + [_card("research", task_type="research", risk="low")]

    outcomes = _row(_build(_root(tmp_path), cards), "claude-opus-5")["outcomes"]

    by_class = outcomes["by_class"]
    assert by_class["code"]["medium"]["sample_count"] == 40
    assert by_class["code"]["medium"]["accepted_count"] == 36
    assert by_class["code"]["medium"]["accepted_rate"] == 0.9
    assert by_class["code"]["medium"]["validation_failure_rate"] == 0.1
    assert by_class["code"]["high"]["accepted_rate"] == 0.3
    assert by_class["research"]["low"]["sample_count"] == 1
    assert outcomes["sample_count"] == sum(
        cell["sample_count"] for risks in by_class.values() for cell in risks.values()
    )


def _rank(root: Path, snapshot: dict[str, Any], *, risk: str) -> dict[str, Any]:
    task = workforce_router.TaskRequirements.build(
        task_id="T-rank", repo_id="repo", kinds=["code"], risk=risk,
        tool_needs=["source-graph"],
    )
    return workforce_catalog.rank_task(root, task, catalog=snapshot)


def test_rank_compares_models_inside_one_class_not_on_overall_rates(tmp_path: Path) -> None:
    root = _root(tmp_path)
    snapshot = _build(root, _biased_history())
    haiku_overall = _row(snapshot, "claude-haiku")["outcomes"]["accepted_rate"]
    opus_overall = _row(snapshot, "claude-opus-5")["outcomes"]["accepted_rate"]
    assert haiku_overall > opus_overall

    decision = _rank(root, snapshot, risk="medium")

    # The rates of this class decide, not the overall ones: Haiku is the cheapest
    # route, but here it fails as often as it succeeds, so it goes last.
    chain = decision["fallback_chain"]
    assert chain.index("claude-opus-5") < chain.index("claude-haiku") == len(chain) - 1
    evidence = {
        item["worker_id"]: item["score_components"]["outcome_evidence"]
        for item in decision["candidates"]
    }
    assert evidence["claude-opus-5"]["accepted_rate"] == 0.9
    assert evidence["claude-opus-5"]["sample_count"] == 40
    assert (
        evidence["claude-opus-5"]["accepted_rate_source"]
        == workforce_catalog.CARD_CLASS_RATE_SOURCE
    )
    assert evidence["claude-opus-5"]["accepted_rate_basis"]["numerator"] == 36
    assert evidence["claude-haiku"]["accepted_rate"] == 0.3


def test_a_class_without_history_keeps_the_labelled_prior(tmp_path: Path) -> None:
    root = _root(tmp_path)
    snapshot = _build(root, _class_cards("opus-5", "opus", "medium", accepted=40, failed=0))

    decision = _rank(root, snapshot, risk="low")

    opus = next(
        item for item in decision["candidates"] if item["worker_id"] == "claude-opus-5"
    )["score_components"]
    assert opus["sample_count"] == 0
    assert opus["outcome_evidence"]["accepted_rate_source"] == "conservative_prior"
    assert opus["evidence_sources"]["accepted_rate"] == "conservative_prior"
