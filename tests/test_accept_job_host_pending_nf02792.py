"""NF-2026-02792: a detached accept job waits out ``host_validation_pending``.

``accept_job.run_job`` runs the synchronous accept; for candidate bytes without
a final host-stage result that accept answers ``host_validation_pending`` while
it starts the stage. The job retries it like the auto-accept lane does
(``host_validation_stage.wait_out_host_pending``) and stores only the final
outcome, with one callback and the running marker held until then. No test
sleeps: the sleep and the clock are injected.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    accept_job,
    auto_accept_lane,
    core,
)
from aiworkhub import host_validation_stage as hvs  # noqa: E402

REQUEST_ID = "R-2792"
TASK_ID = "T-2792"
DIGEST = "d" * 16
PENDING = {"ok": False, "error": hvs.PENDING_REFUSAL}
SUCCESS = {"ok": True, "promoted_paths": ["a.py"]}


class _Clock:
    """A fake monotonic clock that only the fake sleep advances."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _Runner:
    """Answers ``replies`` in order, then the last one forever."""

    def __init__(self, *replies: dict[str, Any]) -> None:
        self.replies = list(replies)
        self.calls = 0
        self.marker_live_during_calls: list[bool] = []
        self.directory: Path | None = None

    def __call__(self) -> dict[str, Any]:
        self.calls += 1
        if self.directory is not None:
            self.marker_live_during_calls.append(hvs.running_marker_live(self.directory))
        index = min(self.calls, len(self.replies)) - 1
        return dict(self.replies[index])


@pytest.fixture
def wakes(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def _wake(task_id: str, request_id: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"task_id": task_id, "request_id": request_id, **kwargs})
        return {"callback_enqueued": True}

    monkeypatch.setattr(core, "enqueue_decision_wake", _wake)
    return calls


def _job(tmp_path: Path, runner: _Runner, clock: _Clock) -> tuple[Path, dict[str, Any]]:
    directory = accept_job.job_dir(tmp_path, REQUEST_ID, TASK_ID)
    token = hvs.claim_running(directory)
    assert token is not None
    runner.directory = directory
    accept_job.run_job(
        directory,
        token,
        accept_job.job_id(REQUEST_ID, TASK_ID),
        REQUEST_ID,
        TASK_ID,
        DIGEST,
        runner,
        sleep_fn=clock.sleep,
        clock_fn=clock,
    )
    stored = json.loads((directory / hvs.RESULT_FILE).read_text(encoding="utf-8"))
    return directory, stored


def test_pending_twice_then_success_stores_the_receipt_with_one_callback(
    tmp_path: Path, wakes: list[dict[str, Any]]
) -> None:
    clock = _Clock()
    runner = _Runner(PENDING, PENDING, SUCCESS)
    directory, stored = _job(tmp_path, runner, clock)
    assert runner.calls == 3
    assert clock.sleeps == [hvs.HOST_PENDING_POLL_SECONDS] * 2
    assert stored["outcome"]["ok"] is True
    assert stored["outcome"]["promoted_paths"] == ["a.py"]
    assert len(wakes) == 1
    assert (directory / accept_job.CALLBACK_FILE).is_file()
    # The marker is held across the whole wait and released at the end.
    assert runner.marker_live_during_calls == [True, True, True]
    assert not hvs.running_marker_live(directory)


def test_pending_past_the_deadline_stores_the_timeout_refusal(
    tmp_path: Path, wakes: list[dict[str, Any]]
) -> None:
    clock = _Clock()
    runner = _Runner(PENDING)
    directory, stored = _job(tmp_path, runner, clock)
    assert stored["outcome"]["ok"] is False
    assert stored["outcome"]["error"] == "host_validation_pending_timeout"
    wait = hvs.DEFAULT_RESOURCE_WAIT_SECONDS
    assert runner.calls == wait // hvs.HOST_PENDING_POLL_SECONDS + 1
    assert sum(clock.sleeps) <= wait
    assert len(wakes) == 1
    assert not hvs.running_marker_live(directory)


def test_a_stage_longer_than_the_lane_wait_is_still_accepted(
    tmp_path: Path, wakes: list[dict[str, Any]]
) -> None:
    """NF-2026-03171: a 26-minute stage used to end as host_validation_pending_timeout."""
    clock = _Clock()
    polls = int(26 * 60 / hvs.HOST_PENDING_POLL_SECONDS)
    assert 26 * 60 > hvs.HOST_PENDING_WAIT_SECONDS
    runner = _Runner(*[PENDING] * polls, SUCCESS)
    _directory, stored = _job(tmp_path, runner, clock)
    assert stored["outcome"]["ok"] is True
    assert len(wakes) == 1


def test_any_other_refusal_is_stored_at_once_without_sleeping(
    tmp_path: Path, wakes: list[dict[str, Any]]
) -> None:
    clock = _Clock()
    refusal = {"ok": False, "error": "neighbour_tests_failed:t.py"}
    runner = _Runner(refusal)
    directory, stored = _job(tmp_path, runner, clock)
    assert runner.calls == 1
    assert clock.sleeps == []
    assert stored["outcome"]["error"] == "neighbour_tests_failed:t.py"
    assert len(wakes) == 1
    assert not hvs.running_marker_live(directory)


def test_the_wait_has_one_definition_and_the_lane_keeps_aliases() -> None:
    assert auto_accept_lane.HOST_PENDING_WAIT_SECONDS == hvs.HOST_PENDING_WAIT_SECONDS
    assert auto_accept_lane.HOST_PENDING_POLL_SECONDS == hvs.HOST_PENDING_POLL_SECONDS
    assert auto_accept_lane.REASON_HOST_PENDING_TIMEOUT == hvs.REASON_HOST_PENDING_TIMEOUT
    assert auto_accept_lane._host_pending is hvs.host_pending
    assert hvs.host_pending(PENDING)
    assert not hvs.host_pending({"ok": True, "error": hvs.PENDING_REFUSAL})
    assert not hvs.host_pending(None)
