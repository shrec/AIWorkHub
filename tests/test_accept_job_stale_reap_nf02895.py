"""NF-2026-02895: stale accept jobs are reaped, and one predicate says which are in flight.

A dead job whose card left review gets a terminal ``not_in_review`` result, so
the compaction brief stops counting it. A kill is simulated as in
NF-2026-02831: the job never runs and its recorded owner is a process that is
gone.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _entry in (str(_SRC), str(_TESTS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from test_accept_job_detached_nf02739 import (  # noqa: E402, F401
    JOIN_SECONDS,
    REQUEST_ID,
    TASK_ID,
)
from test_accept_job_orphan_recovery_nf02831 import (  # noqa: E402, F401
    NOTHING,
    _directory,
    _end_owner,
    _read,
    _recover,
    _start_unrun,
    runs,
)
from test_accept_job_restart_by_id_nf02827 import FULL_CALL, JOB, TOOL, _tree  # noqa: E402

from aiworkhub import accept_job, compact_rehydrate, process_launcher  # noqa: E402
from aiworkhub import host_validation_stage as hvs  # noqa: E402

FINISHED = {"status": "finished", "worker_status": "done"}
REQUEUED = {"status": "pending", "worker_status": ""}
REVIEWING_ANOTHER_REQUEST = {
    "status": "review",
    "terminal_review": {"substatus": "review_ready", "request_id": "R-later"},
}


def _set_card(card: dict[str, Any]) -> None:
    process_launcher.default_manager().card = card


def _in_flight_count(tmp_path: Path) -> str:
    return compact_rehydrate._accept_jobs(tmp_path)[0]


def _dead_pid() -> int:
    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
        child.wait(JOIN_SECONDS)
    return child.pid


@pytest.mark.parametrize(
    "card",
    [FINISHED, REQUEUED, REVIEWING_ANOTHER_REQUEST],
    ids=["finished", "requeued", "reviewing_another_request"],
)
def test_a_dead_job_whose_card_left_review_gets_a_terminal_result(
    tmp_path, runs, monkeypatch, card  # noqa: F811
):
    directory = _start_unrun(tmp_path, monkeypatch)
    _end_owner(directory)
    _set_card(card)

    report = _recover()

    assert (directory / hvs.RESULT_FILE).is_file()
    stored = _read(directory / hvs.RESULT_FILE)
    assert stored["outcome"]["outcome"] == "not_in_review"
    assert stored["outcome"]["ok"] is False
    assert report == {
        "restarted": [],
        "skipped": [{"job_id": JOB, "reason": accept_job.RECOVERY_NOT_IN_REVIEW}],
    }
    assert not (directory / hvs.RUNNING_FILE).exists()
    assert _recover() == NOTHING
    assert runs.calls == []

    # Handed back once and set aside: a superseded result is still terminal.
    reply = TOOL(request_id=REQUEST_ID, task_id=TASK_ID, detach=True, **FULL_CALL)
    assert reply["outcome"]["error"] == "not_in_review"
    assert not (directory / hvs.RESULT_FILE).exists()
    assert _in_flight_count(tmp_path) == "0"
    assert _recover() == NOTHING


def test_seven_stale_jobs_leave_the_brief_after_one_sweep(tmp_path, runs, monkeypatch):  # noqa: F811
    directories = []
    with monkeypatch.context() as patched:
        patched.setattr(accept_job, "_start_thread", lambda *_args: None)
        for index in range(7):
            request_id = f"R-2895-{index}"
            accept_job.detached_accept(
                tmp_path,
                process_launcher.default_manager(),
                {"request_id": request_id, "task_id": TASK_ID, "confirm_high_risk": True},
                run=dict,
                in_flight=lambda: None,
            )
            directories.append(accept_job.job_dir(tmp_path, request_id, TASK_ID))
    for index, directory in enumerate(directories):
        _end_owner(directory)
        if index % 2:
            # Ended without a result: no marker is left to find the job by.
            (directory / hvs.RUNNING_FILE).unlink()
    _set_card(FINISHED)
    assert _in_flight_count(tmp_path) == "7"

    report = _recover()

    assert all((directory / hvs.RESULT_FILE).is_file() for directory in directories)
    assert len(report["skipped"]) == 7

    assert _in_flight_count(tmp_path) == "0"
    assert _recover() == NOTHING


@pytest.mark.parametrize("card", [FINISHED, None], ids=["card_left_review", "card_in_review"])
def test_a_live_owner_is_never_touched_at_any_age(tmp_path, runs, monkeypatch, card):  # noqa: F811
    directory = _start_unrun(tmp_path, monkeypatch)
    if card is not None:
        _set_card(card)
    monkeypatch.setattr(accept_job, "ACCEPT_LOCK_TTL_SECONDS", -1)
    before = _tree(directory)

    assert _recover()["skipped"] == [{"job_id": JOB, "reason": accept_job.RECOVERY_OWNER_ALIVE}]

    assert _tree(directory) == before
    assert _in_flight_count(tmp_path) == "1"


@pytest.mark.parametrize("unreadable", [False, True], ids=["in_review", "unreadable"])
def test_a_card_not_proven_out_of_review_keeps_its_job(
    tmp_path, runs, monkeypatch, unreadable  # noqa: F811
):
    directory = _start_unrun(tmp_path, monkeypatch)
    _end_owner(directory)
    monkeypatch.setattr(accept_job, "ACCEPT_LOCK_TTL_SECONDS", -1)
    if unreadable:
        monkeypatch.setattr(
            process_launcher.default_manager(),
            "_show_task",
            lambda _task_id: {"returncode": 1, "stderr": "database is locked"},
        )
    else:
        _set_card({"status": "review", "terminal_review": {"substatus": "review_rejected"}})

    assert _recover()["skipped"] == [
        {"job_id": JOB, "reason": accept_job.RECOVERY_NOT_IN_REVIEW}
    ]

    assert not (directory / hvs.RESULT_FILE).exists()
    assert (directory / hvs.RUNNING_FILE).exists()
    assert _in_flight_count(tmp_path) == "1"


def test_a_superseded_result_is_terminal_unless_a_restart_holds_the_marker(
    tmp_path, runs, monkeypatch  # noqa: F811
):
    directory = _start_unrun(tmp_path, monkeypatch)
    (directory / hvs.RESULT_FILE).write_text("{}", encoding="utf-8")
    assert not accept_job.job_in_flight(directory)
    assert hvs._archive_superseded_result(directory) is not None

    assert accept_job.job_in_flight(directory)
    (directory / hvs.RUNNING_FILE).unlink()

    assert not accept_job.job_in_flight(directory)
    assert _in_flight_count(tmp_path) == "0"
    assert _recover() == NOTHING


@pytest.mark.parametrize("alive", [False, True], ids=["owner_gone", "owner_alive"])
def test_an_unbound_lock_is_released_only_dead_and_past_its_ttl(
    tmp_path, runs, monkeypatch, alive  # noqa: F811
):
    directory = _directory(tmp_path)
    token = hvs.claim_running(directory)
    assert token
    marker = directory / hvs.RUNNING_FILE
    if not alive:
        payload = {**_read(marker), "pid": _dead_pid()}
        marker.write_text(json.dumps(payload), encoding="utf-8")
    skipped = [{"job_id": directory.name, "reason": accept_job.RECOVERY_UNBOUND}]

    assert _recover()["skipped"] == skipped
    assert marker.exists()

    monkeypatch.setattr(accept_job, "ACCEPT_LOCK_TTL_SECONDS", -1)
    assert _recover()["skipped"] == skipped
    assert marker.exists() is alive
    assert _recover() == ({"restarted": [], "skipped": skipped} if alive else NOTHING)


def test_a_lock_that_cannot_be_released_never_stops_the_pass(
    tmp_path, runs, monkeypatch  # noqa: F811
):
    root = tmp_path / accept_job.JOB_ROOT
    for name in ("a", "b"):
        (root / name).mkdir(parents=True)
        assert hvs.claim_running(root / name)
        marker = root / name / hvs.RUNNING_FILE
        marker.write_text(json.dumps({**_read(marker), "pid": _dead_pid()}), encoding="utf-8")
    monkeypatch.setattr(accept_job, "ACCEPT_LOCK_TTL_SECONDS", -1)
    marker_lock = hvs._marker_lock

    def _held_open(directory):
        if directory.name == "a":
            raise PermissionError("marker held open")
        return marker_lock(directory)

    monkeypatch.setattr(hvs, "_marker_lock", _held_open)

    report = _recover()

    assert [row["job_id"] for row in report["skipped"]] == ["a", "b"]
    assert report["locks_kept"] == [
        {"job_id": "a", "reason": f"{accept_job.RECOVERY_RAISED}:PermissionError"}
    ]
    assert (root / "a" / hvs.RUNNING_FILE).exists()
    assert not (root / "b" / hvs.RUNNING_FILE).exists()
