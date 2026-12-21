"""NF-2026-02941: a stored refusal is never lost to a call of other parameters.

A detached accept started with a ``manager_correction`` finished with a
refusal; the next poll without the correction used to archive that refusal
unanswered and start a fresh job. Now the stored refusal is handed back once
to that call with ``parameters_match: false`` and the stored parameters
digest, no job starts, and the call after it starts a fresh job as before.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import accept_job, core, process_launcher  # noqa: E402
from aiworkhub import host_validation_stage as hvs  # noqa: E402

REQUEST_ID = "R-2941"
TASK_ID = "T-2941"
JOIN_SECONDS = 30.0
FINISHED_AT = "2026-12-21T00:00:00Z"
REFUSAL = {"ok": False, "error": "accept_blocked:reviewer"}
DIFFER_KEYS = ("parameters_match", "stored_parameters_digest", "hint")


def _call(**extra: Any) -> dict[str, Any]:
    return {"request_id": REQUEST_ID, "task_id": TASK_ID, "confirm_high_risk": False, **extra}


CALL_A = _call(manager_correction={"patch": "--- a\n+++ b\n"})
CALL_B = _call()


class _Manager:
    def _request_events(self, _request_id: str) -> list[dict[str, Any]]:
        return [{"task_id": TASK_ID}]

    def _show_task(self, _task_id: str) -> dict[str, Any]:
        return {"status": "review", "terminal_review": {"substatus": "review_ready"}}


class _Accept:
    def __init__(self, reply: dict[str, Any], *, hold: bool = False) -> None:
        self.reply = reply
        self.calls = 0
        self.release = threading.Event()
        if not hold:
            self.release.set()

    def __call__(self) -> dict[str, Any]:
        self.calls += 1
        assert self.release.wait(JOIN_SECONDS)
        return dict(self.reply)


def _directory(root: Path) -> Path:
    return accept_job.job_dir(root, REQUEST_ID, TASK_ID)


def _detach(root: Path, accept: Any, call: dict[str, Any]) -> dict[str, Any]:
    return accept_job.detached_accept(root, _Manager(), call, run=accept, in_flight=lambda: None)


def _store_result(root: Path, call: dict[str, Any], outcome: dict[str, Any]) -> Path:
    directory = _directory(root)
    directory.mkdir(parents=True)
    hvs._write_json(
        directory / hvs.RESULT_FILE,
        {
            "schema_id": accept_job.RESULT_SCHEMA_ID,
            "accept_job_id": accept_job.job_id(REQUEST_ID, TASK_ID),
            "request_id": REQUEST_ID,
            "task_id": TASK_ID,
            "parameters_digest": accept_job.parameters_digest(call),
            "token": "t",
            "finished_at": FINISHED_AT,
            "outcome": outcome,
        },
    )
    return directory


def _answer(root: Path, call: dict[str, Any]) -> dict[str, Any] | None:
    return accept_job._stored_answer(
        _directory(root),
        accept_job.job_id(REQUEST_ID, TASK_ID),
        REQUEST_ID,
        TASK_ID,
        accept_job.parameters_digest(call),
    )


@pytest.fixture(autouse=True)
def _card_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_launcher, "_parse_card", lambda raw, _task_id: raw)
    monkeypatch.setattr(process_launcher, "_canonical_task_status", lambda card: card.get("status"))
    monkeypatch.setattr(core, "enqueue_decision_wake", lambda *_a, **_k: {"callback_enqueued": True})


@pytest.fixture
def threads(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[threading.Thread]]:
    started: list[threading.Thread] = []
    real = accept_job._start_thread

    def _recording(*args: Any) -> threading.Thread:
        thread = real(*args)
        started.append(thread)
        return thread

    monkeypatch.setattr(accept_job, "_start_thread", _recording)
    yield started
    for thread in started:
        thread.join(JOIN_SECONDS)


def test_a_stored_refusal_answers_other_parameters_once_then_is_set_aside(tmp_path):
    directory = _store_result(tmp_path, CALL_A, REFUSAL)

    handed = _answer(tmp_path, CALL_B)

    assert handed is not None
    assert handed["ok"] is False and handed["state"] == accept_job.STATE_DONE
    assert handed["outcome"] == REFUSAL
    assert handed["consumed"] is True
    assert handed["parameters_match"] is False
    assert handed["stored_parameters_digest"] == accept_job.parameters_digest(CALL_A)
    assert handed["stored_parameters_digest"] != accept_job.parameters_digest(CALL_B)
    assert handed["hint"] == accept_job.STORED_PARAMETERS_DIFFER_HINT
    assert handed["finished_at"] == FINISHED_AT
    assert not (directory / hvs.RESULT_FILE).exists()
    assert list(directory.glob(accept_job.SUPERSEDED_RESULT_GLOB))
    assert _answer(tmp_path, CALL_B) is None


def test_the_poll_without_the_correction_gets_the_refusal_and_starts_nothing(tmp_path, threads):
    corrected = _Accept(REFUSAL)
    plain = _Accept({"ok": True, "promoted_paths": ["a.py"]})

    assert _detach(tmp_path, corrected, CALL_A)["state"] == accept_job.STATE_VALIDATING
    threads[0].join(JOIN_SECONDS)
    assert corrected.calls == 1

    handed = _detach(tmp_path, plain, CALL_B)

    assert handed["ok"] is False and handed["state"] == accept_job.STATE_DONE
    assert handed["outcome"]["error"] == REFUSAL["error"]
    assert handed["parameters_match"] is False
    assert handed["stored_parameters_digest"] == accept_job.parameters_digest(CALL_A)
    assert handed["callback"] == {"callback_enqueued": True}
    assert len(threads) == 1 and plain.calls == 0
    assert not (_directory(tmp_path) / hvs.RUNNING_FILE).exists()

    fresh = _detach(tmp_path, plain, CALL_B)

    assert fresh["ok"] is True and fresh["state"] == accept_job.STATE_VALIDATING
    assert len(threads) == 2
    threads[1].join(JOIN_SECONDS)
    assert plain.calls == 1 and corrected.calls == 1
    job = hvs._read_json(_directory(tmp_path) / accept_job.JOB_FILE)
    assert job is not None and job["parameters_digest"] == accept_job.parameters_digest(CALL_B)
    done = _detach(tmp_path, plain, CALL_B)
    assert done["ok"] is True and done["outcome"]["promoted_paths"] == ["a.py"]


def test_a_refusal_of_the_same_parameters_is_unchanged(tmp_path):
    directory = _store_result(tmp_path, CALL_A, REFUSAL)

    handed = _answer(tmp_path, CALL_A)

    assert handed is not None and handed["consumed"] is True
    assert handed["outcome"] == REFUSAL and handed["ok"] is False
    assert not any(key in handed for key in DIFFER_KEYS)
    assert not (directory / hvs.RESULT_FILE).exists()
    assert _answer(tmp_path, CALL_A) is None


@pytest.mark.parametrize("call", [CALL_A, CALL_B], ids=["same", "other"])
def test_a_stored_success_answers_every_call_unchanged(tmp_path, call):
    outcome = {"ok": True, "promoted_paths": ["a.py"]}
    directory = _store_result(tmp_path, CALL_A, outcome)

    first = _answer(tmp_path, call)
    second = _answer(tmp_path, call)

    assert first is not None and first == second
    assert first["ok"] is True and first["outcome"] == outcome
    assert first["parameters_match"] is (call is CALL_A)
    assert "consumed" not in first and "stored_parameters_digest" not in first
    assert (directory / hvs.RESULT_FILE).exists()


def test_the_running_job_parameters_differ_refusal_is_unchanged(tmp_path, threads):
    corrected = _Accept(REFUSAL, hold=True)
    try:
        _detach(tmp_path, corrected, CALL_A)
        other = _detach(tmp_path, corrected, CALL_B)
    finally:
        corrected.release.set()

    assert other["ok"] is False and other["error"] == accept_job.PARAMETERS_DIFFER_REFUSAL
    assert other["state"] == accept_job.STATE_VALIDATING
    assert "stored_parameters_digest" not in other
    assert len(threads) == 1
