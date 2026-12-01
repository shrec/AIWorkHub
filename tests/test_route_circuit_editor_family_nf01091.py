"""NF-2026-01091: the route circuit covers every editor-bridge adapter.

``_route_failure_kind`` used to gate its editor branch on the literal adapter
``vscode_lm`` and returned ``""`` for a ``worker_failed`` start that ran no
model, so ``deepseek_vscode_lm`` / ``glm_vscode_lm`` never tripped the circuit
and every new review chain re-picked the same dead route.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import review_orchestrator, runtime_adapters, workforce_catalog
from aiworkhub.terminal_failure_classification import VSCODE_LM_CREDENTIAL_REJECTED

EDITOR_ADAPTERS = sorted(
    adapter
    for adapter, family in runtime_adapters._ROUTE_FAMILY_BY_ADAPTER.items()
    if family == runtime_adapters.ROUTE_FAMILY_EDITOR_VSCODE_LM
)
DEEPSEEK = "deepseek_vscode_lm"
MODEL = "deepseek-v4-pro"


def _process(adapter_id: str, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "adapter_id": adapter_id,
        "state": "worker_failed",
        "error": "",
    }
    row.update(overrides)
    return row


def _dead_start(adapter_id: str = DEEPSEEK) -> dict[str, Any]:
    return _process(
        adapter_id,
        exit_code=1,
        usage={"total_tokens": 0, "input_tokens": 0, "output_tokens": 0},
        output_tail="",
    )


def _observation(adapter_id: str, seconds_ago: int, **overrides: Any) -> dict[str, Any]:
    finished = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    return _process(
        adapter_id, model=MODEL, finished_at=finished.isoformat(), **overrides
    )


def _stub_store(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> None:
    monkeypatch.setattr(
        workforce_catalog.task_store,
        "route_terminal_observations",
        lambda *args, **kwargs: [dict(row) for row in rows],
    )


def test_editor_family_is_the_owner_set() -> None:
    assert {"vscode_lm", "glm_vscode_lm", DEEPSEEK} <= set(EDITOR_ADAPTERS)


@pytest.mark.parametrize("adapter_id", EDITOR_ADAPTERS)
def test_credential_error_classifies_auth_for_every_editor_adapter(
    adapter_id: str,
) -> None:
    process = _process(adapter_id, error=VSCODE_LM_CREDENTIAL_REJECTED)
    assert workforce_catalog._route_failure_kind(process) == "auth"


@pytest.mark.parametrize("adapter_id", EDITOR_ADAPTERS)
def test_dead_on_start_editor_process_is_transient(adapter_id: str) -> None:
    assert workforce_catalog._route_failure_kind(_dead_start(adapter_id)) == "transient"


def test_dead_start_shaped_like_a_canonical_terminal_row_is_transient() -> None:
    # route_terminal_observations rows carry no token/tail/exit fields at all.
    assert workforce_catalog._route_failure_kind(_process(DEEPSEEK)) == "transient"


@pytest.mark.parametrize(
    "overrides",
    [
        {"usage": {"total_tokens": 120}},
        {"total_tokens": 5},
        {"usage_output_tokens": 7},
        {"output_tail": "model said something"},
        {"exit_code": 0},
    ],
)
def test_failure_that_shows_the_model_ran_is_not_counted(
    overrides: dict[str, Any],
) -> None:
    assert workforce_catalog._route_failure_kind(_process(DEEPSEEK, **overrides)) == ""


def test_non_empty_error_keeps_todays_classification() -> None:
    process = _process(DEEPSEEK, error="some free text that names nothing known")
    assert workforce_catalog._route_failure_kind(process) == ""


def test_claude_cli_dead_start_is_unaffected() -> None:
    assert workforce_catalog._route_failure_kind(_dead_start("claude_cli")) == ""


def test_repeated_dead_starts_open_the_circuit_and_refuse_the_review_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    threshold = workforce_catalog.ROUTE_CIRCUIT_TRANSIENT_THRESHOLD
    rows = [_observation(DEEPSEEK, 10 + index) for index in range(threshold)]
    _stub_store(monkeypatch, rows)

    circuit = workforce_catalog.route_circuit_for(tmp_path, DEEPSEEK, MODEL)
    assert circuit["state"] == "open"
    assert circuit["failure_kind"] == "transient"
    assert circuit["consecutive_failures"] >= threshold

    monkeypatch.setattr(review_orchestrator, "reviewer_route_adapter_refusal", lambda _r: "")
    monkeypatch.setattr(review_orchestrator, "_review_route_policy_enabled", lambda _p, _r: True)
    route = {"adapter_id": DEEPSEEK, "model": MODEL}
    refusal = review_orchestrator._review_route_refusal(
        tmp_path, route, ("claude_sonnet-5", DEEPSEEK, MODEL), {}, frozenset(), frozenset()
    )
    assert refusal == "circuit_open"


def test_a_single_dead_start_stays_below_the_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_store(monkeypatch, [_observation(DEEPSEEK, 10)])
    circuit = workforce_catalog.route_circuit_for(tmp_path, DEEPSEEK, MODEL)
    assert circuit["state"] != "open"


def test_failures_with_tokens_never_open_the_circuit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        _observation(DEEPSEEK, 10 + index, exit_code=1, usage={"total_tokens": 900})
        for index in range(workforce_catalog.ROUTE_CIRCUIT_TRANSIENT_THRESHOLD + 2)
    ]
    _stub_store(monkeypatch, rows)
    circuit = workforce_catalog.route_circuit_for(tmp_path, DEEPSEEK, MODEL)
    assert circuit["state"] != "open"
    assert circuit["consecutive_failures"] == 0


def test_claude_cli_dead_starts_never_open_the_circuit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        _observation("claude_cli", 10 + index)
        for index in range(workforce_catalog.ROUTE_CIRCUIT_TRANSIENT_THRESHOLD + 2)
    ]
    _stub_store(monkeypatch, rows)
    circuit = workforce_catalog.route_circuit_for(tmp_path, "claude_cli", MODEL)
    assert circuit["state"] != "open"


@pytest.mark.parametrize(
    "overrides",
    [
        {"provider_error": {"owner": "model", "sealed": False, "code": "x"}},
        {"failure_kind": "sandbox_filesystem_denied"},
    ],
)
def test_a_row_that_already_names_its_cause_is_not_a_dead_start(
    overrides: dict[str, Any],
) -> None:
    assert workforce_catalog._route_failure_kind(_process("glm_vscode_lm", **overrides)) == ""
