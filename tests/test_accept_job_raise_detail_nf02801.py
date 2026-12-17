"""NF-2026-02801: a raising detached accept names what raised and that a re-call is safe.

``accept_job.run_job`` used to store only ``accept_job_raised:<Type>``. The
outcome now also carries the one-line message, the traceback tail, the job log
path and ``retry_safe``; the traceback still goes to the job log, and an
unwritable log never loses the outcome or its wake.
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

from aiworkhub import accept_job, core  # noqa: E402
from aiworkhub import host_validation_stage as hvs  # noqa: E402

REQUEST_ID = "R-2801"
TASK_ID = "T-2801"
DIGEST = "e" * 16


@pytest.fixture
def wakes(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def _wake(task_id: str, request_id: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"task_id": task_id, "request_id": request_id, **kwargs})
        return {"callback_enqueued": True}

    monkeypatch.setattr(core, "enqueue_decision_wake", _wake)
    return calls


def _run(tmp_path: Path, runner: Any) -> tuple[Path, str, dict[str, Any]]:
    directory = accept_job.job_dir(tmp_path, REQUEST_ID, TASK_ID)
    token = hvs.claim_running(directory)
    assert token is not None
    accept_job.run_job(
        directory,
        token,
        accept_job.job_id(REQUEST_ID, TASK_ID),
        REQUEST_ID,
        TASK_ID,
        DIGEST,
        runner,
        sleep_fn=lambda _seconds: None,
    )
    stored = json.loads((directory / hvs.RESULT_FILE).read_text(encoding="utf-8"))
    return directory, token, stored


def _boom() -> dict[str, Any]:
    raise RuntimeError("boom")


def test_raising_runner_records_message_traceback_log_and_retry_safe(
    tmp_path: Path, wakes: list[dict[str, Any]]
) -> None:
    directory, token, stored = _run(tmp_path, _boom)
    outcome = stored["outcome"]
    assert outcome["ok"] is False
    assert outcome["error"].startswith(f"{accept_job.RAISED_REFUSAL}:RuntimeError")
    assert "boom" in outcome["error"]
    assert len(outcome["error"]) <= accept_job.MAX_ERROR_CHARS
    tail = outcome["raised_traceback_tail"]
    assert "RuntimeError: boom" in tail
    assert len(tail) <= accept_job.MAX_TRACEBACK_TAIL_CHARS
    log = hvs.stage_child_log(directory, token)
    assert outcome["job_log"] == log.relative_to(tmp_path).as_posix()
    assert not Path(outcome["job_log"]).is_absolute()
    assert "RuntimeError: boom" in log.read_text(encoding="utf-8")
    assert outcome["retry_safe"] is True
    assert "identical" in outcome["retry_hint"]
    assert "\n" not in outcome["retry_hint"]
    assert len(wakes) == 1
    assert not hvs.running_marker_live(directory)


def test_multiline_and_long_messages_collapse_and_stay_bounded(
    tmp_path: Path, wakes: list[dict[str, Any]]
) -> None:
    def _raise() -> dict[str, Any]:
        raise ValueError("first line\n  second   line\n" + "x" * 1000)

    _directory, _token, stored = _run(tmp_path, _raise)
    error = stored["outcome"]["error"]
    assert error.startswith(f"{accept_job.RAISED_REFUSAL}:ValueError:first line second line")
    assert "\n" not in error
    assert len(error) == accept_job.MAX_ERROR_CHARS
    assert len(stored["outcome"]["raised_traceback_tail"]) <= accept_job.MAX_TRACEBACK_TAIL_CHARS


def test_empty_message_keeps_the_stable_prefix(tmp_path: Path, wakes: list[dict[str, Any]]) -> None:
    def _raise() -> dict[str, Any]:
        raise KeyError()

    _directory, _token, stored = _run(tmp_path, _raise)
    assert stored["outcome"]["error"] == f"{accept_job.RAISED_REFUSAL}:KeyError"


def test_unwritable_job_log_never_loses_the_outcome_or_the_wake(
    tmp_path: Path, wakes: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "no-such-dir" / "stage_child.log"
    monkeypatch.setattr(hvs, "stage_child_log", lambda _directory, _token: missing)
    _directory, _token, stored = _run(tmp_path, _boom)
    outcome = stored["outcome"]
    assert outcome["error"].startswith(f"{accept_job.RAISED_REFUSAL}:RuntimeError")
    assert outcome["retry_safe"] is True
    assert outcome["job_log"]
    assert not missing.exists()
    assert len(wakes) == 1
