"""NF-2026-02994: a detached accept job heartbeats and reports stage progress.

While ``run_job`` runs, a daemon heartbeat rewrites the job record's
``updated_at`` and ``progress`` ({stage, stage_started_at, elapsed_s}; the stage
is the NF-2026-02795 phase of the ``in_flight`` probe) every
``ACCEPT_JOB_HEARTBEAT_S`` and stops when the job ends. The read-by-recall reply
carries ``progress``; a running record whose heartbeat is older than
``ACCEPT_JOB_STALL_S`` reads as ``stalled`` with its last stage. The stale-reap
rules of NF-2026-02895 still judge the owner: a stalled live owner is never
reaped, a dead owner with a fresh heartbeat still is.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import accept_job, core, process_launcher  # noqa: E402
from aiworkhub import host_validation_stage as hvs  # noqa: E402

REQUEST_ID = "R-2994"
TASK_ID = "T-2994"
JOIN_SECONDS = 30.0
BEAT_S = 0.05
STAGE = "combined_tree_gate"
IN_REVIEW = {"status": "review", "terminal_review": {"substatus": "review_ready"}}
FINISHED = {"status": "finished", "worker_status": "done"}


class _Manager:
    def __init__(self, card: dict[str, Any] | None = None) -> None:
        self.card = dict(card if card is not None else IN_REVIEW)

    def _request_events(self, _request_id: str) -> list[dict[str, Any]]:
        return [{"task_id": TASK_ID}]

    def _show_task(self, _task_id: str) -> dict[str, Any]:
        return dict(self.card)


class _Accept:
    """A stage that blocks until released."""

    def __init__(self) -> None:
        self.release = threading.Event()

    def __call__(self) -> dict[str, Any]:
        assert self.release.wait(JOIN_SECONDS)
        return {"ok": True, "promoted_paths": ["a.py"]}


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


def _call() -> dict[str, Any]:
    return {"request_id": REQUEST_ID, "task_id": TASK_ID, "confirm_high_risk": False}


def _detach(tmp_path: Path, accept: Any, in_flight: Any) -> dict[str, Any]:
    return accept_job.detached_accept(tmp_path, _Manager(), _call(), run=accept, in_flight=in_flight)


def _directory(tmp_path: Path) -> Path:
    return accept_job.job_dir(tmp_path, REQUEST_ID, TASK_ID)


def _record(directory: Path) -> dict[str, Any]:
    record = hvs._read_json(directory / accept_job.JOB_FILE)
    assert isinstance(record, dict)
    return record


def _edit_record(directory: Path, **changes: Any) -> None:
    hvs._write_json(directory / accept_job.JOB_FILE, {**_record(directory), **changes})


def _stage_probe(stage_started_at: str) -> Callable[[], dict[str, Any] | None]:
    """The in-flight probe: no accept before the claim, then the accept in ``STAGE``."""
    probes: list[int] = []

    def _in_flight() -> dict[str, Any] | None:
        probes.append(1)
        if len(probes) == 1:
            return None
        return {
            "ok": False,
            "error": "accept_in_progress",
            "phase": STAGE,
            "updated_at": stage_started_at,
        }

    return _in_flight


def _wait_for(
    directory: Path, predicate: Callable[[dict[str, Any]], bool], what: str
) -> dict[str, Any]:
    deadline = time.monotonic() + JOIN_SECONDS
    while time.monotonic() < deadline:
        record = hvs._read_json(directory / accept_job.JOB_FILE)
        if isinstance(record, dict) and predicate(record):
            return record
        time.sleep(BEAT_S / 5)
    raise AssertionError(f"job record never showed {what} within {JOIN_SECONDS}s")


def _stale_stamp() -> str:
    past = datetime.now(timezone.utc) - timedelta(seconds=accept_job.ACCEPT_JOB_STALL_S + 60)
    return past.isoformat()


def _start_unrun(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A started job whose thread never ran; its owner is this live process."""
    with monkeypatch.context() as patched:
        patched.setattr(accept_job, "_start_thread", lambda *_args: None)
        reply = _detach(tmp_path, _Accept(), lambda: None)
    assert reply["state"] == "validating"
    return _directory(tmp_path)


def _dead_pid() -> int:
    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
        child.wait(JOIN_SECONDS)
    return child.pid


def _no_restart(*_args: Any) -> dict[str, Any]:
    raise AssertionError("no job may be restarted here")


def test_named_constants() -> None:
    assert accept_job.ACCEPT_JOB_HEARTBEAT_S == 30.0
    assert accept_job.ACCEPT_JOB_STALL_S == 120.0


def test_a_blocking_stage_advances_updated_at_and_elapsed(tmp_path, threads, monkeypatch):
    monkeypatch.setattr(accept_job, "ACCEPT_JOB_HEARTBEAT_S", BEAT_S)
    directory = _directory(tmp_path)
    accept = _Accept()
    stage_started_at = hvs._now()
    in_flight = _stage_probe(stage_started_at)
    try:
        started = _detach(tmp_path, accept, in_flight)
        assert started["state"] == "validating"
        first = _wait_for(
            directory, lambda r: (r.get("progress") or {}).get("stage") == STAGE, "the stage"
        )
        assert first["progress"]["stage_started_at"] == stage_started_at
        time.sleep(2 * BEAT_S)

        def _advanced(than: dict[str, Any]) -> Callable[[dict[str, Any]], bool]:
            return lambda r: (
                r.get("updated_at") != than["updated_at"]
                and r["progress"]["elapsed_s"] > than["progress"]["elapsed_s"]
            )

        second = _wait_for(directory, _advanced(first), "a second beat")
        third = _wait_for(directory, _advanced(second), "a third beat")
        assert third["progress"]["stage"] == STAGE
        assert third["progress"]["stage_started_at"] == stage_started_at
        assert third["started_at"] == first["started_at"]
        assert not (directory / hvs.RESULT_FILE).exists()

        # The read-by-recall reply, by request/task alone and with the same call.
        recall = accept_job.peek(tmp_path, REQUEST_ID, TASK_ID, in_flight)
        assert recall is not None and recall["state"] == "validating"
        assert recall["progress"]["stage"] == STAGE
        assert recall["progress"]["elapsed_s"] >= third["progress"]["elapsed_s"]
        assert recall["stalled"] is False
        same = _detach(tmp_path, accept, in_flight)
        assert same["ok"] is True and same["state"] == "validating"
        assert same["progress"]["stage"] == STAGE
        assert same["phase"] == STAGE
    finally:
        accept.release.set()
    for thread in threads:
        thread.join(JOIN_SECONDS)

    # The heartbeat stops with the job: the record no longer moves.
    assert (directory / hvs.RESULT_FILE).is_file()
    final = _record(directory)
    time.sleep(4 * BEAT_S)
    assert _record(directory) == final
    assert not [
        thread for thread in threading.enumerate()
        if thread.name.startswith("accept-job-heartbeat-") and thread.is_alive()
    ]


def test_a_job_without_a_reported_phase_beats_as_unreported(tmp_path, monkeypatch):
    monkeypatch.setattr(accept_job, "ACCEPT_JOB_HEARTBEAT_S", BEAT_S)
    directory = _start_unrun(tmp_path, monkeypatch)
    token = _record(directory)["token"]
    released = threading.Event()

    def _stage() -> dict[str, Any]:
        _wait_for(directory, lambda r: "progress" in r, "a first beat")
        released.set()
        return {"ok": True}

    accept_job.run_job(directory, token, "aj-x", REQUEST_ID, TASK_ID, "d", _stage)

    assert released.is_set()
    progress = _record(directory)["progress"]
    assert progress["stage"] == accept_job.STAGE_UNREPORTED
    assert progress["stage_started_at"] is not None
    assert accept_job._probe_stage(None) == (accept_job.STAGE_UNREPORTED, None)

    def _raising() -> dict[str, Any]:
        raise OSError("marker unreadable")

    assert accept_job._probe_stage(_raising) == (accept_job.STAGE_UNREPORTED, None)


def test_a_heartbeat_never_rewrites_another_runs_record(tmp_path, monkeypatch):
    directory = _start_unrun(tmp_path, monkeypatch)
    before = _record(directory)
    beat = accept_job._Heartbeat(directory, "another-token", None)

    assert beat.beat() is False
    assert _record(directory) == before


def test_a_running_record_with_an_old_heartbeat_reads_stalled(tmp_path, monkeypatch):
    directory = _start_unrun(tmp_path, monkeypatch)
    fresh = accept_job.peek(tmp_path, REQUEST_ID, TASK_ID, lambda: None)
    assert fresh is not None and fresh["state"] == "validating"
    assert fresh["stalled"] is False and "stalled_stage" not in fresh

    _edit_record(
        directory,
        updated_at=_stale_stamp(),
        progress={"stage": STAGE, "stage_started_at": _stale_stamp(), "elapsed_s": 1.0},
    )
    reply = accept_job.peek(tmp_path, REQUEST_ID, TASK_ID, lambda: None)

    assert reply is not None and reply["state"] == "validating"
    assert reply["stalled"] is True
    assert reply["stalled_stage"] == STAGE
    assert reply["progress"]["stage"] == STAGE
    assert reply["stall_bound_seconds"] == accept_job.ACCEPT_JOB_STALL_S
    assert reply["heartbeat_age_seconds"] > accept_job.ACCEPT_JOB_STALL_S


def test_a_stalled_live_owner_is_never_reaped(tmp_path, monkeypatch):
    directory = _start_unrun(tmp_path, monkeypatch)
    _edit_record(directory, updated_at=_stale_stamp())
    monkeypatch.setattr(accept_job, "ACCEPT_LOCK_TTL_SECONDS", -1)

    report = accept_job.recover_orphaned_jobs(
        tmp_path, manager=lambda: _Manager(FINISHED), restart=_no_restart
    )

    job = accept_job.job_id(REQUEST_ID, TASK_ID)
    assert report == {
        "restarted": [],
        "skipped": [{"job_id": job, "reason": accept_job.RECOVERY_OWNER_ALIVE}],
    }
    assert (directory / hvs.RUNNING_FILE).exists()
    assert not (directory / hvs.RESULT_FILE).exists()


def test_a_dead_owner_with_a_fresh_heartbeat_is_still_reaped(tmp_path, monkeypatch):
    directory = _start_unrun(tmp_path, monkeypatch)
    dead = _dead_pid()
    _edit_record(
        directory,
        owner={"pid": dead, "pid_start_ticks": 1},
        updated_at=hvs._now(),
        progress={"stage": STAGE, "stage_started_at": hvs._now(), "elapsed_s": 0.0},
    )
    marker = directory / hvs.RUNNING_FILE
    marker.write_text(
        json.dumps({**json.loads(marker.read_text(encoding="utf-8")), "pid": dead}),
        encoding="utf-8",
    )

    report = accept_job.recover_orphaned_jobs(
        tmp_path, manager=lambda: _Manager(FINISHED), restart=_no_restart
    )

    job = accept_job.job_id(REQUEST_ID, TASK_ID)
    assert report == {
        "restarted": [],
        "skipped": [{"job_id": job, "reason": accept_job.RECOVERY_NOT_IN_REVIEW}],
    }
    stored = hvs._read_json(directory / hvs.RESULT_FILE)
    assert stored is not None and stored["outcome"]["outcome"] == accept_job.OUTCOME_NOT_IN_REVIEW
    assert not marker.exists()
