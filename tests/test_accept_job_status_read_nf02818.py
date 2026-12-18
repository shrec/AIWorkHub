"""NF-2026-02818: a detached accept job is readable by request/task alone.

``accept_job.peek`` and ``aiworkhub_agent_task_status`` show the state and the
stored outcome of a job without the accept parameters, and a read consumes or
archives nothing: a later identical accept call still receives a stored
refusal exactly once.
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

from aiworkhub import accept_job, core, process_launcher, server  # noqa: E402
from aiworkhub import host_validation_stage as hvs  # noqa: E402

REQUEST_ID = "R-2818"
TASK_ID = "T-2818"
CALL = {"request_id": REQUEST_ID, "task_id": TASK_ID, "confirm_high_risk": False}
FINISHED_AT = "2026-12-18T00:00:00Z"


def _no_probe() -> None:
    return None


def _directory(root: Path) -> Path:
    return accept_job.job_dir(root, REQUEST_ID, TASK_ID)


def _store_result(root: Path, outcome: dict[str, Any]) -> Path:
    directory = _directory(root)
    directory.mkdir(parents=True)
    hvs._write_json(
        directory / hvs.RESULT_FILE,
        {
            "schema_id": accept_job.RESULT_SCHEMA_ID,
            "accept_job_id": accept_job.job_id(REQUEST_ID, TASK_ID),
            "request_id": REQUEST_ID,
            "task_id": TASK_ID,
            "parameters_digest": accept_job.parameters_digest(CALL),
            "token": "t",
            "finished_at": FINISHED_AT,
            "outcome": outcome,
        },
    )
    return directory


def _answer(root: Path) -> dict[str, Any] | None:
    return accept_job._stored_answer(
        _directory(root),
        accept_job.job_id(REQUEST_ID, TASK_ID),
        REQUEST_ID,
        TASK_ID,
        accept_job.parameters_digest(CALL),
    )


def test_no_job_directory_reads_as_none(tmp_path):
    assert accept_job.peek(tmp_path, REQUEST_ID, TASK_ID, _no_probe) is None


def test_a_job_directory_without_result_or_live_runner_reads_as_none(tmp_path):
    _directory(tmp_path).mkdir(parents=True)
    assert accept_job.peek(tmp_path, REQUEST_ID, TASK_ID, _no_probe) is None


def test_a_stored_refusal_is_readable_and_the_read_consumes_nothing(tmp_path):
    outcome = {"ok": False, "error": "accept_blocked:reviewer"}
    directory = _store_result(tmp_path, outcome)

    for _ in range(2):
        seen = accept_job.peek(tmp_path, REQUEST_ID, TASK_ID, _no_probe)
        assert seen is not None
        assert seen["state"] == accept_job.STATE_DONE and seen["ok"] is False
        assert seen["outcome"] == outcome
        assert seen["finished_at"] == FINISHED_AT
        assert "consumed" not in seen
    assert (directory / hvs.RESULT_FILE).exists()

    again = _answer(tmp_path)
    assert again is not None and again["consumed"] is True
    assert again["outcome"] == outcome
    assert not (directory / hvs.RESULT_FILE).exists()
    assert _answer(tmp_path) is None


def test_a_successful_job_reads_as_done_with_the_receipt_outcome(tmp_path):
    outcome = {"ok": True, "promoted_paths": ["a.py"]}
    _store_result(tmp_path, outcome)

    seen = accept_job.peek(tmp_path, REQUEST_ID, TASK_ID, _no_probe)

    assert seen is not None and seen["ok"] is True
    assert seen["state"] == accept_job.STATE_DONE and seen["outcome"] == outcome
    assert accept_job.peek(tmp_path, REQUEST_ID, TASK_ID, _no_probe) == seen


def test_a_running_job_reads_as_validating_with_its_phase(tmp_path):
    directory = _directory(tmp_path)
    token = hvs.claim_running(directory)
    assert token is not None
    try:
        hvs._write_json(
            directory / accept_job.JOB_FILE,
            {"parameters_digest": "not-the-reader's", "started_at": "2026-12-18T00:00:01Z"},
        )
        probe = {"phase": "promotion", "updated_at": "u", "age_seconds": 3}

        seen = accept_job.peek(tmp_path, REQUEST_ID, TASK_ID, lambda: probe)
        idle = accept_job.peek(tmp_path, REQUEST_ID, TASK_ID, _no_probe)
    finally:
        hvs.release_running(directory, token)

    assert seen is not None and seen["ok"] is True
    assert seen["state"] == accept_job.STATE_VALIDATING
    assert seen["started_at"] == "2026-12-18T00:00:01Z"
    assert seen["phase"] == "promotion" and seen["age_seconds"] == 3
    assert "error" not in seen
    assert idle is not None and idle["phase"] == "unreported"


@pytest.mark.parametrize("raw", ["{not json", json.dumps({"schema_id": "other", "outcome": {}})])
def test_an_unreadable_result_reads_as_failed_and_is_not_archived(tmp_path, raw):
    directory = _directory(tmp_path)
    directory.mkdir(parents=True)
    (directory / hvs.RESULT_FILE).write_text(raw, encoding="utf-8")

    seen = accept_job.peek(tmp_path, REQUEST_ID, TASK_ID, _no_probe)

    assert seen is not None and seen["ok"] is False
    assert seen["state"] == accept_job.STATE_FAILED
    assert seen["error"].startswith(accept_job.RESULT_UNREADABLE)
    assert "outcome" not in seen
    assert (directory / hvs.RESULT_FILE).read_text(encoding="utf-8") == raw


class _StatusManager:
    def status(self, request_id: str) -> dict[str, Any]:
        return {
            "ok": True,
            "request_id": request_id,
            "task_card": {"task_id": TASK_ID},
            "latest_event": {"task_id": TASK_ID},
        }


@pytest.fixture
def status_tool(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: _StatusManager())
    monkeypatch.setattr(server, "_accept_in_flight_refusal", lambda *_args: None)
    monkeypatch.setattr(
        server, "_request_id_for_tool", lambda request_id, _task, **_kw: (request_id, "request_id", None)
    )

    def _read(detail: str) -> dict[str, Any]:
        return server.aiworkhub_agent_task_status(request_id=REQUEST_ID, detail=detail)

    return _read


def test_task_status_has_no_accept_job_key_without_a_job(status_tool):
    assert "accept_job" not in status_tool("full")


@pytest.mark.parametrize("detail", ["full", "brief"])
def test_task_status_shows_the_stored_refusal_and_a_later_accept_still_gets_it_once(
    tmp_path, status_tool, detail
):
    outcome = {"ok": False, "error": "accept_blocked:reviewer"}
    _store_result(tmp_path, outcome)

    first = status_tool(detail)
    second = status_tool(detail)

    for reply in (first, second):
        assert reply["accept_job"]["state"] == accept_job.STATE_DONE
        assert reply["accept_job"]["outcome"] == outcome
    again = _answer(tmp_path)
    assert again is not None and again["consumed"] is True and again["outcome"] == outcome
    assert "accept_job" not in status_tool(detail)
