"""NF-2026-03288: a reviewer lens waits for a proven route instead of launching a
half_open route that has never succeeded on this host.

Fakes only: no provider CLI is started.
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_reviewer_route_circuit_nf01588 as circuit_case  # noqa: E402
from aiworkhub import review_orchestrator, workforce_catalog  # noqa: E402

NOW = 1_800_000_000.0
PROVEN = circuit_case._OTHER_ROUTE  # copilot / gpt-5.5: launches and succeeds
FAILING = circuit_case._VSCODE_LM_ROUTE  # vscode_lm / glm-5.3: never succeeded
PROVEN_ID = ("copilot", "copilot", "gpt-5.5")
LAST_RESORT = {"reason": "failing_never_succeeded_last_resort"}
UNPROVEN_SKIP = "failing_never_succeeded"

_CLOSED = {"state": "closed", "failure_kind": ""}
_OPEN = {"state": "open", "failure_kind": "transient"}
_UNPROVEN = {
    "state": "half_open", "failure_kind": "transient", "success_in_window": False,
}
_SUCCEEDED_IN_WINDOW = {**_UNPROVEN, "success_in_window": True}


def _circuits(monkeypatch, by_adapter: dict) -> None:
    monkeypatch.setattr(
        review_orchestrator.workforce_catalog,
        "route_circuit_for",
        lambda _repo, adapter_id, _model: dict(by_adapter.get(adapter_id, _CLOSED)),
    )


def _skips(exc: review_orchestrator.ReviewRouteUnavailable) -> set[tuple[str, str]]:
    return {(row["adapter_id"], row["skip"]) for row in exc.skipped}


# --- selection: the lens waits for a proven route ---------------------------


def test_a_refused_proven_route_makes_the_lens_wait_for_it(
    monkeypatch, tmp_path: Path,
) -> None:
    circuit_case._rank(monkeypatch, tmp_path, PROVEN, FAILING)
    _circuits(monkeypatch, {"copilot": _OPEN, "vscode_lm": _UNPROVEN})

    with pytest.raises(review_orchestrator.ReviewRouteUnavailable) as info:
        review_orchestrator.select_reviewer_route(
            tmp_path, "UNPROVEN_WAITS", "correctness",
            proven_routes=frozenset({PROVEN_ID}),
        )

    assert ("vscode_lm", UNPROVEN_SKIP) in _skips(info.value)


def test_without_a_proven_route_the_failing_route_is_the_last_resort(
    monkeypatch, tmp_path: Path,
) -> None:
    circuit_case._rank(monkeypatch, tmp_path, FAILING)
    _circuits(monkeypatch, {"vscode_lm": _UNPROVEN})

    route = review_orchestrator.select_reviewer_route(
        tmp_path, "UNPROVEN_LAST_RESORT", "correctness",
        proven_routes=frozenset(),
    )

    assert route == {**FAILING, "route_fallback": LAST_RESORT}


def test_a_proven_route_the_owner_switched_off_never_parks_the_lens(
    monkeypatch, tmp_path: Path,
) -> None:
    circuit_case._rank(monkeypatch, tmp_path, PROVEN, FAILING)
    _circuits(monkeypatch, {"copilot": _OPEN, "vscode_lm": _UNPROVEN})
    monkeypatch.setattr(
        review_orchestrator,
        "_review_route_policy_enabled",
        lambda _policy, route: route["adapter_id"] != "copilot",
    )

    route = review_orchestrator.select_reviewer_route(
        tmp_path, "UNPROVEN_SWITCHED_OFF", "correctness",
        proven_routes=frozenset({PROVEN_ID}),
    )

    assert route == {**FAILING, "route_fallback": LAST_RESORT}


def test_an_excluded_proven_route_never_parks_the_lens(
    monkeypatch, tmp_path: Path,
) -> None:
    circuit_case._rank(monkeypatch, tmp_path, PROVEN, FAILING)
    _circuits(monkeypatch, {"copilot": _OPEN, "vscode_lm": _UNPROVEN})

    route = review_orchestrator.select_reviewer_route(
        tmp_path, "UNPROVEN_EXCLUDED", "correctness",
        proven_routes=frozenset({PROVEN_ID}),
        excluded_adapters=frozenset({"copilot"}),
    )

    assert route == {**FAILING, "route_fallback": LAST_RESORT}


def test_a_half_open_route_with_a_success_in_its_window_is_selected_as_before(
    monkeypatch, tmp_path: Path,
) -> None:
    circuit_case._rank(monkeypatch, tmp_path, FAILING)
    _circuits(monkeypatch, {"vscode_lm": _SUCCEEDED_IN_WINDOW})

    route = review_orchestrator.select_reviewer_route(
        tmp_path, "UNPROVEN_SUCCEEDED", "correctness",
        proven_routes=frozenset({PROVEN_ID}),
    )

    assert route == FAILING


def test_a_circuit_without_the_success_field_skips_nothing(
    monkeypatch, tmp_path: Path,
) -> None:
    circuit_case._rank(monkeypatch, tmp_path, FAILING)
    _circuits(monkeypatch, {"vscode_lm": {"state": "half_open", "failure_kind": "transient"}})

    route = review_orchestrator.select_reviewer_route(
        tmp_path, "UNPROVEN_NO_FIELD", "correctness",
        proven_routes=frozenset({PROVEN_ID}),
    )

    assert route == FAILING


# --- the proven set is read from the launch ledger ---------------------------


def test_proven_routes_are_launched_rows_with_a_bound_request_and_no_failure(
    tmp_path: Path,
) -> None:
    db = tmp_path / "queue.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE review_orchestrator_route_attempts ("
            "chain_id INTEGER NOT NULL, lens TEXT NOT NULL, attempt_index INTEGER NOT NULL, "
            "reviewer_task_id TEXT NOT NULL, reviewer_request_id TEXT NOT NULL DEFAULT '', "
            "runner TEXT NOT NULL, adapter_id TEXT NOT NULL, model TEXT NOT NULL, "
            "state TEXT NOT NULL, failure_reason TEXT NOT NULL DEFAULT '', "
            "PRIMARY KEY (chain_id, lens, attempt_index), "
            "UNIQUE (chain_id, lens, reviewer_task_id))"
        )
        conn.executemany(
            "INSERT INTO review_orchestrator_route_attempts VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                (1, "L", 1, "t1", "req-1", "copilot", "copilot", "gpt-5.5", "launched", ""),
                (1, "L", 2, "t2", "", "vscode_lm", "vscode_lm", "glm-5.3", "launched", ""),
                (1, "L", 3, "t3", "req-3", "vscode_lm", "vscode_lm", "glm-5.3", "failed", "timeout"),
                (2, "L", 1, "t4", "req-4", "deepseek", "deepseek", "x", "launched", "spawn_failed"),
            ],
        )
    orchestrator = object.__new__(review_orchestrator.ReviewOrchestrator)
    orchestrator.db_path = db

    assert orchestrator._proven_routes() == frozenset({PROVEN_ID})


def test_the_first_attempt_of_a_lens_also_gets_the_proven_routes(
    monkeypatch, tmp_path: Path,
) -> None:
    db = tmp_path / "queue.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE review_orchestrator_route_attempts ("
            "chain_id INTEGER NOT NULL, lens TEXT NOT NULL, attempt_index INTEGER NOT NULL, "
            "reviewer_task_id TEXT NOT NULL, reviewer_request_id TEXT NOT NULL DEFAULT '', "
            "runner TEXT NOT NULL, adapter_id TEXT NOT NULL, model TEXT NOT NULL, "
            "state TEXT NOT NULL, failure_reason TEXT NOT NULL DEFAULT '', "
            "PRIMARY KEY (chain_id, lens, attempt_index), "
            "UNIQUE (chain_id, lens, reviewer_task_id))"
        )
        conn.execute(
            "INSERT INTO review_orchestrator_route_attempts VALUES "
            "(1,'L',1,'t1','req-1','copilot','copilot','gpt-5.5','launched','')"
        )
    orchestrator = object.__new__(review_orchestrator.ReviewOrchestrator)
    orchestrator.db_path = db
    orchestrator.manager = SimpleNamespace(repo=tmp_path)
    monkeypatch.setattr(review_orchestrator, "_recent_auth_failed_adapters", lambda _m: frozenset())
    monkeypatch.setattr(orchestrator, "_candidate_profile", lambda _target: None)
    captured: dict = {}

    def _fake_attempt(self, _task_id, _lens, _excluded, **kwargs):
        captured.update(kwargs)
        return dict(PROVEN)

    monkeypatch.setattr(
        review_orchestrator.ReviewOrchestrator, "_select_attempt_route", _fake_attempt,
    )

    orchestrator._select_successor_route("FIRST_ATTEMPT", "correctness", attempts=[])

    assert captured["proven_routes"] == frozenset({PROVEN_ID})


# --- the catalog reports whether the route has succeeded in its window -------


def _observation(adapter_id: str, model: str, state: str, *, age_seconds: float) -> dict:
    finished = datetime.fromtimestamp(NOW - age_seconds, tz=timezone.utc).isoformat()
    return {
        "adapter_id": adapter_id,
        "model": model,
        "state": state,
        "error": "",
        "finished_at": finished,
    }


def test_success_in_window_counts_a_success_older_than_the_failures() -> None:
    cooldown = workforce_catalog.ROUTE_CIRCUIT_COOLDOWN_SECONDS
    failures = [
        _observation("vscode_lm", "glm-5.3", "timed_out", age_seconds=cooldown + 60)
        for _ in range(workforce_catalog.ROUTE_CIRCUIT_TRANSIENT_THRESHOLD)
    ]
    circuit = workforce_catalog.route_circuit_for(
        Path("."), "vscode_lm", "glm-5.3", now_epoch=NOW,
        observations=[
            *failures,
            _observation("vscode_lm", "glm-5.3", "review_ready", age_seconds=cooldown + 600),
        ],
    )

    assert circuit["state"] == "half_open"
    assert circuit["success_in_window"] is True


def test_success_in_window_is_false_without_any_success() -> None:
    cooldown = workforce_catalog.ROUTE_CIRCUIT_COOLDOWN_SECONDS
    failures = [
        _observation("vscode_lm", "glm-5.3", "timed_out", age_seconds=cooldown + 60)
        for _ in range(workforce_catalog.ROUTE_CIRCUIT_TRANSIENT_THRESHOLD)
    ]
    circuit = workforce_catalog.route_circuit_for(
        Path("."), "vscode_lm", "glm-5.3", now_epoch=NOW, observations=failures,
    )

    assert circuit["state"] == "half_open"
    assert circuit["success_in_window"] is False
