"""NF-2026-03000: a validation-only replay needs no predecessor gate when every
failed row of the predecessor is red on canonical base; anything else still
fails closed with ``validation_only_replay_predecessor_gate_missing``."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import (
    core,
    process_event_ledger,
    process_launcher,
    task_store,
    validation_auto_rework,
    validation_base_triage,
)

REQUEST = "5" * 32
TASK = "NF03000_TASK"
PYTEST_CMD = "python -m pytest -q tests/test_a.py"
HOST_CMD = "host_stage:install"
REFUSAL = "validation_only_replay_predecessor_gate_missing"


@pytest.fixture
def coord(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    monkeypatch.setenv(process_launcher.PROCESS_LOG_ENV, str(tmp_path / "processes.jsonl"))
    monkeypatch.setenv(process_launcher.PROCESS_DIR_ENV, str(tmp_path / "processes"))
    terminal = {
        "request_id": REQUEST,
        "task_id": TASK,
        "state": "validation_failed",
    }  # a terminal event that carries no worker_mcp_gate
    monkeypatch.setattr(
        process_event_ledger,
        "events_for_requests",
        lambda _path, ids: {str(rid): [dict(terminal)] for rid in ids},
    )
    return repo


def _card() -> dict[str, Any]:
    return {
        "task_id": TASK,
        "topic": "coding",
        "status": "blocked",
        "worker_status": "blocked",
        "claim_epoch": 2,
        "project_context": {"task_type": "code", "required": True},
        "rework_predecessor": {
            "schema_id": "aiworkhub.rework_predecessor.v1",
            "request_id": REQUEST,
            "changed_path_hashes": {"src/aiworkhub/x.py": "a" * 64},
        },
    }


def _insert(repo: Path, card: dict[str, Any]) -> None:
    now = "2026-09-29T00:00:00+00:00"
    _readiness, db_path = task_store._require_ready(repo)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id,runner,topic,mode,status,worker_status,priority,"
            "objective,card_json,created_at,updated_at,claimed_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (TASK, "claude_coding", "coding", "solo", "blocked", "blocked", "normal",
             "obj", json.dumps(card), now, now, "claude_coding"),
        )


def _receipt(
    repo: Path,
    *,
    failing: list[str] | None,
    triaged: dict[str, str],
    outcome: str = validation_base_triage.BASE_FAILED,
    request_id: str = REQUEST,
) -> None:
    payload: dict[str, Any] = {
        "request_id": request_id,
        "state": "environment_blocked",
        "base_triage": {
            "outcome": outcome,
            "commands": [
                {"command": command, "outcome": verdict} for command, verdict in triaged.items()
            ],
        },
    }
    if failing is not None:
        payload["failing_commands"] = failing
    validation_auto_rework._record_event(repo, TASK, payload)


def _seed(repo: Path, **receipt: Any) -> dict[str, Any]:
    card = _card()
    _insert(repo, card)
    if receipt:
        _receipt(repo, **receipt)
    return card


def _gate_missing(card: dict[str, Any]) -> bool:
    return core._validation_replay_predecessor_gate_missing(card, task_id=TASK)


def _launcher_receipt(repo: Path, card: dict[str, Any]) -> Any:
    manager = SimpleNamespace(
        repo=repo,
        process_dir=repo / "no-processes",
        _request_events=lambda _rid: [
            {"request_id": REQUEST, "task_id": TASK, "state": "validation_failed"}
        ],
    )
    authorization = {"predecessor_request_id": REQUEST, "changed_path_hashes": {}}
    return process_launcher.ProcessManager._validation_replay_predecessor_mcp_receipt(
        manager, card, authorization, TASK
    )


def test_only_failed_row_base_red_replay_is_admitted(coord: Path) -> None:
    card = _seed(coord, failing=[PYTEST_CMD], triaged={PYTEST_CMD: "base_failed"})

    assert validation_auto_rework.replay_base_red_commands(coord, TASK, REQUEST) == [PYTEST_CMD]
    assert _gate_missing(card) is False
    assert _launcher_receipt(coord, card) is None  # ungated, never a fabricated gate
    result = core.recover_blocked_rework(
        TASK, feedback_reason="replay validation", validation_only_replay=True
    )
    assert REFUSAL not in str(result), result


def test_genuinely_red_row_keeps_refusal(coord: Path) -> None:
    card = _seed(
        coord,
        failing=[PYTEST_CMD],
        triaged={PYTEST_CMD: "base_passed"},
        outcome=validation_base_triage.BASE_PASSED,
    )

    assert validation_auto_rework.replay_base_red_commands(coord, TASK, REQUEST) == []
    assert _gate_missing(card) is True
    with pytest.raises(process_launcher.LaunchRejected):
        _launcher_receipt(coord, card)
    result = core.recover_blocked_rework(
        TASK, feedback_reason="replay validation", validation_only_replay=True
    )
    assert result["ok"] is False
    assert result["reason"] == REFUSAL


@pytest.mark.parametrize(
    "receipt",
    [
        None,  # no receipt: unknown base status
        {"failing": [PYTEST_CMD, HOST_CMD], "triaged": {PYTEST_CMD: "base_failed"}},
        {"failing": None, "triaged": {PYTEST_CMD: "base_failed"}},  # older receipt shape
        {"failing": [], "triaged": {PYTEST_CMD: "base_failed"}},
        {
            "failing": [PYTEST_CMD],
            "triaged": {PYTEST_CMD: "base_unrunnable"},
            "outcome": validation_base_triage.BASE_UNRUNNABLE,
        },
        {"failing": [PYTEST_CMD], "triaged": {PYTEST_CMD: "base_failed"}, "request_id": "6" * 32},
    ],
    ids=["no_receipt", "unbased_row", "no_failing_list", "empty_failing", "unrunnable", "other_request"],
)
def test_unknown_or_partial_base_status_is_not_base_red(
    coord: Path, receipt: dict[str, Any] | None
) -> None:
    card = _seed(coord, **receipt) if receipt else _seed(coord)

    assert validation_auto_rework.replay_base_red_commands(coord, TASK, REQUEST) == []
    assert _gate_missing(card) is True


def test_rows_dropped_by_packet_bound_are_unknown_not_base_red() -> None:
    packet = {"failing": [{"command": PYTEST_CMD}], "failing_omitted": 1}

    assert validation_auto_rework._failing_commands(packet) == []
