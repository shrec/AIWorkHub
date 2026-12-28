"""NF-2026-02634: reject_review refuses while a detached accept job is in flight.

The guard reads the job directory (``accept_job.job_in_flight``), never the
in-process registry of ``server._ACCEPTING_TASK_IDS``, so a reject from another
server process is refused too: these tests leave that registry empty.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_job, core
from aiworkhub import host_validation_stage as hvs
from aiworkhub import process_launcher as pl

TASK_ID = "task-nf02634"
REQUEST_ID = "req-nf02634"


def _card(substatus: str = "review_ready", claim_epoch: Any = 3) -> dict[str, Any]:
    return {
        "task_id": TASK_ID,
        "topic": "topic-nf02634",
        "status": "review",
        "claim_epoch": claim_epoch,
        "terminal_review": {
            "substatus": substatus,
            "evidence": {"request_identity": {"request_id": REQUEST_ID}},
        },
    }


@pytest.fixture(autouse=True)
def _review_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pl, "_canonical_task_status", lambda card: "review")


def _start_job(repo: Path, request_id: str = REQUEST_ID, task_id: str = TASK_ID) -> Path:
    """A job as ``detached_accept`` leaves it while validating: job.json + marker."""
    directory = accept_job.job_dir(repo, request_id, task_id)
    directory.mkdir(parents=True)
    record = json.dumps({"task_id": task_id, "request_id": request_id})
    (directory / accept_job.JOB_FILE).write_text(record, encoding="utf-8")
    (directory / hvs.RUNNING_FILE).write_text("{}", encoding="utf-8")
    return directory


def test_in_flight_job_refuses_reject_by_request_id(tmp_path: Path) -> None:
    _start_job(tmp_path)
    refusal = accept_job.reject_refusal(tmp_path, _card(), TASK_ID, REQUEST_ID)
    assert refusal is not None
    assert refusal["ok"] is False
    assert refusal["error"] == f"accept_in_progress:{REQUEST_ID}"
    assert refusal["task_id"] == TASK_ID
    assert refusal["card_state"] == {
        "status": "review",
        "substatus": "review_ready",
        "claim_epoch": "3",
    }
    assert "status=review:substatus=review_ready:claim_epoch=3" in refusal["hint"]


def test_finished_job_does_not_refuse(tmp_path: Path) -> None:
    directory = _start_job(tmp_path)
    (directory / hvs.RUNNING_FILE).unlink()
    (directory / hvs.RESULT_FILE).write_text("{}", encoding="utf-8")
    assert accept_job.reject_refusal(tmp_path, _card(), TASK_ID, REQUEST_ID) is None


def test_no_job_directory_does_not_refuse(tmp_path: Path) -> None:
    assert accept_job.reject_refusal(tmp_path, _card(), TASK_ID, REQUEST_ID) is None


def test_job_of_another_task_does_not_refuse(tmp_path: Path) -> None:
    _start_job(tmp_path, request_id="req-other", task_id="task-other")
    assert accept_job.reject_refusal(tmp_path, _card(), TASK_ID, REQUEST_ID) is None


def test_unknown_request_scans_job_records_of_the_task(tmp_path: Path) -> None:
    _start_job(tmp_path)
    refusal = accept_job.reject_refusal(tmp_path, _card(), TASK_ID, "")
    assert refusal is not None
    assert refusal["error"] == f"accept_in_progress:{REQUEST_ID}"


def test_live_job_under_another_request_id_of_the_task_refuses(tmp_path: Path) -> None:
    _start_job(tmp_path, request_id="req-other")
    refusal = accept_job.reject_refusal(tmp_path, _card(), TASK_ID, REQUEST_ID)
    assert refusal is not None
    assert refusal["error"] == "accept_in_progress:req-other"


@pytest.mark.parametrize("content", ["{not json", "{}", '{"request_id": "req-x"}', "[]"])
def test_in_flight_job_with_unreadable_record_refuses_even_without_request_id(
    tmp_path: Path, content: str
) -> None:
    directory = _start_job(tmp_path)
    (directory / accept_job.JOB_FILE).write_text(content, encoding="utf-8")
    refusal = accept_job.reject_refusal(tmp_path, _card(), TASK_ID, "")
    assert refusal is not None
    assert refusal["error"] == f"accept_in_progress:{accept_job.UNKNOWN_REQUEST_ID}"


def test_finished_job_with_unreadable_record_does_not_refuse(tmp_path: Path) -> None:
    directory = _start_job(tmp_path)
    (directory / accept_job.JOB_FILE).write_text("{not json", encoding="utf-8")
    (directory / hvs.RUNNING_FILE).unlink()
    (directory / hvs.RESULT_FILE).write_text("{}", encoding="utf-8")
    assert accept_job.reject_refusal(tmp_path, _card(), TASK_ID, "") is None


def test_the_job_itself_returns_the_card_it_refused(tmp_path: Path) -> None:
    """NF-2026-03309: a refused accept's automatic return runs inside its own, still unfinished job."""
    _start_job(tmp_path)
    own = accept_job._IN_DETACHED_JOB.set(True)
    try:
        assert accept_job.reject_refusal(tmp_path, _card(), TASK_ID, REQUEST_ID) is None
        _start_job(tmp_path, request_id="req-other")
        refusal = accept_job.reject_refusal(tmp_path, _card(), TASK_ID, REQUEST_ID)
        assert refusal is not None and refusal["error"] == "accept_in_progress:req-other"
    finally:
        accept_job._IN_DETACHED_JOB.reset(own)


def test_core_reject_review_refuses_while_job_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import server

    _start_job(tmp_path)
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(core, "_live_card", lambda task_id: (_card(), None))
    assert not server._ACCEPTING_TASK_IDS.get(TASK_ID)
    result = core.reject_review(TASK_ID, "reason")
    assert result["ok"] is False
    assert result["error"] == f"accept_in_progress:{REQUEST_ID}"


def test_card_state_text_names_status_substatus_and_claim_epoch() -> None:
    text = accept_job.card_state_text(_card(substatus="validation_failed", claim_epoch=7))
    assert text == "status=review:substatus=validation_failed:claim_epoch=7"


def test_card_state_without_claim_epoch_names_zero() -> None:
    card = _card()
    card.pop("claim_epoch")
    assert accept_job.card_state(card)["claim_epoch"] == "0"


def test_card_state_without_terminal_review_names_empty_substatus() -> None:
    card = {"task_id": TASK_ID, "claim_epoch": 1}
    assert accept_job.card_state(card)["substatus"] == ""
