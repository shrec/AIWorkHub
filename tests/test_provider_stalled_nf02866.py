"""NF-2026-02866: a request stuck at request_accepted ends as provider_stalled."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher_quality_reviewer as pqr  # noqa: E402
from aiworkhub import review_orchestrator as ro  # noqa: E402
from aiworkhub import worker_supervisor  # noqa: E402
from aiworkhub.worker_workspace import write_json_0600  # noqa: E402

_ACCEPTED = {"sequence": 1, "phase": "request_accepted"}
_STALL = worker_supervisor.FIRST_RESPONSE_STALL_SECONDS


def test_first_response_window_is_one_module_constant() -> None:
    assert worker_supervisor.FIRST_RESPONSE_STALL_SECONDS == 300
    assert worker_supervisor.PROVIDER_STALLED_REASON == "provider_stalled"
    # the existing deadline floor / stall window policy is untouched
    assert worker_supervisor.DEFAULT_STALL_WINDOW_SECONDS == 1800
    assert worker_supervisor.MIN_STALL_WINDOW_SECONDS == 60
    assert worker_supervisor.MAX_STALL_WINDOW_SECONDS == 86_400


@pytest.mark.parametrize(
    ("phase", "event", "tokens", "idle", "stalled"),
    [
        ("request_accepted", _ACCEPTED, None, _STALL, True),
        ("request_accepted", _ACCEPTED, None, _STALL + 1, True),
        ("request_accepted", _ACCEPTED, None, _STALL - 1, False),  # window not reached
        ("request_accepted", _ACCEPTED, 12, _STALL * 5, False),  # usage reported
        ("tool_turn", {"sequence": 2, "phase": "tool_turn"}, None, _STALL * 5, False),
        ("provider_usage", _ACCEPTED, None, _STALL * 5, False),
        ("worker_started", {}, None, _STALL * 5, False),  # nothing accepted yet
        # a later, non-meaningful phase is still a later phase
        ("request_accepted", {"sequence": 2, "phase": "provider_response"}, None, _STALL * 5, False),
    ],
)
def test_first_response_stall_idle_only_for_request_accepted(
    phase: str, event: dict[str, Any], tokens: int | None, idle: float, stalled: bool
) -> None:
    result = worker_supervisor._first_response_stall_idle(phase, event, tokens, idle)
    assert (result is not None) is stalled
    if stalled:
        assert result == idle


def _supervise_spec(tmp_path: Path, script: str, *, timeout: int) -> dict[str, Any]:
    process_dir = tmp_path / "processes"
    process_dir.mkdir(mode=0o700)
    spec = {
        "argv": [sys.executable, "-c", script],
        "cwd": str(tmp_path),
        "timeout_seconds": timeout,
        "status_path": str(process_dir / "status.json"),
        "cancel_path": str(process_dir / "cancel.json"),
        "stdout_path": str(process_dir / "stdout.log"),
        "stderr_path": str(process_dir / "stderr.log"),
        "adapter_id": "vscode_lm",
        "heartbeat_interval_seconds": 0.05,
    }
    write_json_0600(process_dir / "request.spec.json", spec)
    return spec


def _emit(*events: dict[str, Any]) -> str:
    lines = [{"type": "aiworkhub_progress", **event} for event in events]
    return (
        "import json,time,sys\n"
        f"for e in {lines!r}:\n"
        "    print(json.dumps(e), flush=True)\n"
    )


def test_child_stuck_at_request_accepted_is_ended_before_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker_supervisor, "FIRST_RESPONSE_STALL_SECONDS", 1.0)
    spec = _supervise_spec(
        tmp_path, _emit(_ACCEPTED) + "time.sleep(120)\n", timeout=3600
    )

    worker_supervisor.supervise(spec)

    status = json.loads(Path(spec["status_path"]).read_text(encoding="utf-8"))
    assert status["state"] == "timed_out"
    assert status["stall_reason"] == "provider_stalled"
    assert status["stall_idle_seconds"] >= 1
    assert status["last_meaningful_phase"] == "request_accepted"
    assert "provider_stalled" in status["error"].split(":")
    # ended by the first-response window, far before the 3600 s deadline
    assert status["finished_at_epoch"] < status["deadline_epoch"] - 3000
    assert status["timeout_policy"] == "stall_gated"
    assert status["stall_window_seconds"] == worker_supervisor.DEFAULT_STALL_WINDOW_SECONDS


def test_child_that_reported_a_later_phase_is_not_ended_by_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker_supervisor, "FIRST_RESPONSE_STALL_SECONDS", 0.5)
    later = {"sequence": 2, "phase": "tool_turn"}
    spec = _supervise_spec(
        tmp_path, _emit(_ACCEPTED, later) + "time.sleep(3)\n", timeout=3600
    )

    worker_supervisor.supervise(spec)

    status = json.loads(Path(spec["status_path"]).read_text(encoding="utf-8"))
    assert status["state"] == "exited"
    assert status["exit_code"] == 0
    assert "stall_reason" not in status


def test_child_with_later_output_after_accept_is_not_ended_by_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker_supervisor, "FIRST_RESPONSE_STALL_SECONDS", 1.0)
    # new output keeps arriving inside every window, though the phase stays put
    script = _emit(_ACCEPTED) + (
        "for _ in range(6):\n"
        "    time.sleep(0.5)\n"
        "    print('partial answer', flush=True)\n"
    )
    spec = _supervise_spec(tmp_path, script, timeout=3600)

    worker_supervisor.supervise(spec)

    status = json.loads(Path(spec["status_path"]).read_text(encoding="utf-8"))
    assert status["state"] == "exited"
    assert "stall_reason" not in status


# --- reviewer lane fallback ---------------------------------------------------


class _Manager:
    repo = "repo"

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = {row["request_id"]: row for row in rows}
        self.appended: list[dict[str, Any]] = []

    def _latest_by_request(self) -> dict[str, dict[str, Any]]:
        return dict(self.rows)

    def _append_event(self, event: dict[str, Any]) -> None:
        self.appended.append(event)
        self.rows[event["request_id"]] = event


def _stalled_row(**overrides: Any) -> dict[str, Any]:
    row = {
        "request_id": "req-1",
        "task_id": "review-1",
        "state": "timed_out",
        "runner": "glm_5.3",
        "adapter_id": "glm_vscode_lm",
        "model": "glm-5.3",
        "error": "worker_timed_out:provider_stalled:stall_idle_seconds=300",
        "timeout_seconds": 900,
        "quality_review_attempt": {
            "target_request_id": "target-req",
            "target_task_id": "target-task",
            "lens": "security",
            "target_claim_epoch": "e1",
        },
    }
    row.update(overrides)
    return row


def test_lane_provider_stalled_reads_only_the_typed_whole_token() -> None:
    assert pqr.lane_provider_stalled(_stalled_row())
    assert pqr.lane_provider_stalled(_stalled_row(error="", stall_reason="provider_stalled"))
    assert not pqr.lane_provider_stalled(_stalled_row(error="worker_timed_out:timeout_seconds=9"))
    assert not pqr.lane_provider_stalled(_stalled_row(error="not_provider_stalled_really"))
    assert not pqr.lane_provider_stalled(_stalled_row(state="exited"))
    assert not pqr.lane_provider_stalled("provider_stalled")


def test_stalled_lanes_are_scoped_to_the_same_target() -> None:
    manager = _Manager([_stalled_row()])
    assert pqr.stalled_lanes_for_target(manager, "target-req", "target-task") == {
        ("glm_5.3", "glm_vscode_lm", "glm-5.3")
    }
    assert pqr.stalled_lanes_for_target(manager, "other-req", "target-task") == frozenset()
    assert pqr.stalled_lanes_for_target(manager, "", "") == frozenset()


def test_next_lane_excludes_the_stalled_lane_for_that_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    stalled_route = {"runner": "glm_5.3", "adapter_id": "glm_vscode_lm", "model": "glm-5.3"}

    def _select(repo: Any, task_id: str, lens: str, **kwargs: Any) -> dict[str, str]:
        calls.append(kwargs)
        return stalled_route  # a ranker that ignores its exclusions

    monkeypatch.setattr(ro, "select_reviewer_route", _select)
    manager = _Manager([_stalled_row()])

    lane = pqr._next_launchable_lane(
        manager,
        {},
        ("other", "other_adapter", "m"),
        "review-1-lanefb",
        "security",
        target_request_id="target-req",
        target_task_id="target-task",
    )

    assert lane is None
    assert ("glm_5.3", "glm_vscode_lm", "glm-5.3") in calls[0]["excluded_routes"]
    assert "glm_vscode_lm" in calls[0]["excluded_adapters"]

    # a different target is not constrained by this stall
    lane = pqr._next_launchable_lane(
        manager,
        {},
        ("other", "other_adapter", "m"),
        "review-1-lanefb",
        "security",
        target_request_id="another-req",
        target_task_id="another-task",
    )
    assert lane is not None and lane["adapter_id"] == "glm_vscode_lm"


def test_stalled_reviewer_is_replaced_once_on_another_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fresh = {"runner": "sonnet", "adapter_id": "claude_cli", "model": "m2"}
    monkeypatch.setattr(ro, "select_reviewer_route", lambda *a, **k: fresh)
    launches: list[dict[str, Any]] = []

    def _launch(manager: Any, **kwargs: Any) -> dict[str, Any]:
        launches.append(kwargs)
        return {"ok": True}

    monkeypatch.setattr(pqr, "launch_quality_reviewer", _launch)
    manager = _Manager([_stalled_row()])

    record = pqr.relaunch_stalled_reviewer_for_lens(
        manager,
        target_card={},
        target_task_id="target-task",
        target_request_id="target-req",
        target_claim_epoch="e1",
        lens="security",
    )

    assert record is not None and record["outcome"] == "fallback_launched"
    assert record["first_attempt"]["adapter_id"] == "glm_vscode_lm"
    assert record["fallback_attempt"]["task_id"] == "review-1" + pqr.LANE_FALLBACK_TASK_SUFFIX
    assert [call["adapter_id"] for call in launches] == ["claude_cli"]
    assert launches[0]["reviewer_task_id"] == "review-1" + pqr.LANE_FALLBACK_TASK_SUFFIX

    # the derived fallback id is the once-guard: a second pass launches nothing
    manager.rows["req-2"] = {
        "request_id": "req-2",
        "task_id": "review-1" + pqr.LANE_FALLBACK_TASK_SUFFIX,
        "state": "running",
    }
    assert pqr.relaunch_stalled_reviewer_for_lens(
        manager,
        target_card={},
        target_task_id="target-task",
        target_request_id="target-req",
        target_claim_epoch="e1",
        lens="security",
    ) is None
    assert len(launches) == 1


def test_stalled_reviewer_of_another_claim_or_lens_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ro, "select_reviewer_route",
        lambda *a, **k: {"runner": "sonnet", "adapter_id": "claude_cli", "model": "m2"},
    )
    launches: list[Any] = []
    monkeypatch.setattr(
        pqr, "launch_quality_reviewer", lambda *a, **k: launches.append(k) or {"ok": True}
    )
    manager = _Manager([_stalled_row()])
    common = {"target_card": {}, "target_task_id": "target-task", "target_request_id": "target-req"}

    assert pqr.relaunch_stalled_reviewer_for_lens(
        manager, target_claim_epoch="e2", lens="security", **common
    ) is None
    assert pqr.relaunch_stalled_reviewer_for_lens(
        manager, target_claim_epoch="e1", lens="correctness", **common
    ) is None
    assert launches == []
