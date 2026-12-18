"""NF-2026-02739: accept_review(detach=true) answers at once; the outcome arrives by callback.

Before this, accept_review held the manager's MCP tool call for its whole
validation. With the opt-in ``detach=true`` the call starts (or reports) one
accept job per (request_id, task_id) and replies within the reads it makes;
the job runs the unchanged synchronous accept, stores its reply as one JSON
result and enqueues a callback wake. ``detach`` defaults to false, so every
existing caller keeps the synchronous call.
"""

from __future__ import annotations

import inspect
import json
import sqlite3
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    accept_job,
    callback_store,
    core,
    platform_io,
    process_launcher,
    server,
    task_store,
)
from aiworkhub import host_validation_stage as hvs  # noqa: E402
from aiworkhub import process_launcher_accept_review as par  # noqa: E402
from conftest import wall_clock_scale  # noqa: E402

REQUEST_ID = "R-2739"
TASK_ID = "T-2739"
JOIN_SECONDS = 30.0


class _Manager:
    """The two reads the routing predicate makes, nothing else."""

    def __init__(
        self, *, events: list[dict[str, Any]] | None = None, card: dict[str, Any] | None = None
    ) -> None:
        self.events = [{"task_id": TASK_ID}] if events is None else events
        self.card = (
            {"status": "review", "terminal_review": {"substatus": "review_ready"}}
            if card is None
            else card
        )

    def _request_events(self, _request_id: str) -> list[dict[str, Any]]:
        return list(self.events)

    def _show_task(self, _task_id: str) -> dict[str, Any]:
        return self.card


class _Accept:
    """The synchronous accept the job runs: counts calls, can be held open."""

    def __init__(self, reply: dict[str, Any] | None = None, *, hold: bool = False) -> None:
        self.reply = reply if reply is not None else {"ok": True, "promoted_paths": ["a.py"]}
        self.calls = 0
        self.release = threading.Event()
        if not hold:
            self.release.set()

    def __call__(self) -> dict[str, Any]:
        self.calls += 1
        assert self.release.wait(JOIN_SECONDS)
        return dict(self.reply)


def _call(**extra: Any) -> dict[str, Any]:
    return {"request_id": REQUEST_ID, "task_id": TASK_ID, "confirm_high_risk": False, **extra}


def _detach(tmp_path: Path, accept: Any, *, manager: Any = None, call: Any = None,
            in_flight: Any = None) -> dict[str, Any]:
    return accept_job.detached_accept(
        tmp_path,
        manager if manager is not None else _Manager(),
        call if call is not None else _call(),
        run=accept,
        in_flight=in_flight if in_flight is not None else (lambda: None),
    )


def _never_started(*_args: Any) -> None:
    raise AssertionError("no accept job may start here")


@pytest.fixture(autouse=True)
def _card_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    # The predicate resolves these through the process_launcher module object.
    monkeypatch.setattr(process_launcher, "_parse_card", lambda raw, _task_id: raw)
    monkeypatch.setattr(process_launcher, "_canonical_task_status", lambda card: card.get("status"))


@pytest.fixture
def wakes(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def _wake(task_id: str, request_id: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"task_id": task_id, "request_id": request_id, **kwargs})
        return {"callback_enqueued": True}

    monkeypatch.setattr(core, "enqueue_decision_wake", _wake)
    return calls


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


@pytest.mark.wall_clock_bound
def test_detach_replies_validating_at_once_then_the_stored_receipt(tmp_path, threads, wakes):
    accept = _Accept(hold=True)
    job = accept_job.job_id(REQUEST_ID, TASK_ID)

    began = time.monotonic()
    first = _detach(tmp_path, accept)
    assert time.monotonic() - began < 5.0 * wall_clock_scale()
    assert first["ok"] is True and first["state"] == "validating"
    assert first["accept_job_id"] == job and "outcome" not in first

    again = _detach(tmp_path, accept)
    assert again["ok"] is True and again["state"] == "validating"
    other = _detach(tmp_path, accept, call=_call(confirm_high_risk=True))
    assert other["ok"] is False and other["error"] == accept_job.PARAMETERS_DIFFER_REFUSAL
    assert len(threads) == 1

    accept.release.set()
    threads[0].join(JOIN_SECONDS)
    assert not threads[0].is_alive()
    directory = accept_job.job_dir(tmp_path, REQUEST_ID, TASK_ID)
    assert not (directory / hvs.RUNNING_FILE).exists()

    done = _detach(tmp_path, accept)
    assert done["ok"] is True and done["state"] == "done"
    assert done["outcome"]["promoted_paths"] == ["a.py"]
    assert done["callback"] == {"callback_enqueued": True}
    assert _detach(tmp_path, accept)["outcome"] == done["outcome"]
    assert accept.calls == 1

    assert len(wakes) == 1
    wake = wakes[0]
    assert (wake["task_id"], wake["request_id"]) == (TASK_ID, REQUEST_ID)
    assert wake["transition"] == accept_job.CALLBACK_TRANSITION
    assert wake["transition"] in callback_store.CALLBACK_ELIGIBLE_TRANSITIONS
    assert wake["episode_id"].startswith(callback_store.DECISION_OUTCOME_EPISODE_PREFIX + job + ":")
    assert wake["event_id"] == job


def test_a_refused_outcome_is_handed_back_once_then_a_new_job_runs(tmp_path, threads, wakes):
    accept = _Accept({"ok": False, "error": "accept_blocked:reviewer"})

    assert _detach(tmp_path, accept)["state"] == "validating"
    threads[0].join(JOIN_SECONDS)
    refused = _detach(tmp_path, accept)
    assert refused["ok"] is False and refused["state"] == "done"
    assert refused["consumed"] is True
    assert refused["outcome"]["error"] == "accept_blocked:reviewer"

    assert _detach(tmp_path, accept)["state"] == "validating"
    threads[1].join(JOIN_SECONDS)
    assert accept.calls == 2 and len(wakes) == 2
    assert wakes[0]["episode_id"] != wakes[1]["episode_id"]


def test_a_raising_accept_is_a_named_refusal_and_releases_the_marker(tmp_path, threads, wakes):
    def _boom() -> dict[str, Any]:
        raise RuntimeError("validation exploded")

    _detach(tmp_path, _boom)
    threads[0].join(JOIN_SECONDS)
    directory = accept_job.job_dir(tmp_path, REQUEST_ID, TASK_ID)
    assert not (directory / hvs.RUNNING_FILE).exists()

    reply = _detach(tmp_path, _boom)
    assert reply["ok"] is False
    # NF-2026-02801: the stable prefix is kept and the message is appended.
    error = reply["outcome"]["error"]
    assert error == f"{accept_job.RAISED_REFUSAL}:RuntimeError:validation exploded"
    assert len(wakes) == 1


def test_an_unwritable_job_log_still_stores_the_raised_refusal(
    tmp_path, threads, wakes, monkeypatch
):
    def _boom() -> dict[str, Any]:
        raise RuntimeError("validation exploded")

    monkeypatch.setattr(hvs, "stage_child_log", lambda *_args: tmp_path / "absent" / "job.log")
    _detach(tmp_path, _boom)
    threads[0].join(JOIN_SECONDS)
    reply = _detach(tmp_path, _boom)
    error = reply["outcome"]["error"]
    assert error == f"{accept_job.RAISED_REFUSAL}:RuntimeError:validation exploded"
    assert len(wakes) == 1


def test_a_job_whose_runner_dies_is_retried_a_bounded_number_of_times(
    tmp_path, monkeypatch, wakes
):
    starts: list[tuple[Any, ...]] = []
    # The runner dies before writing any result: the marker stays, its pid gone.
    monkeypatch.setattr(accept_job, "_start_thread", lambda *args: starts.append(args))
    monkeypatch.setattr(platform_io, "process_is_alive", lambda _pid: False)
    accept = _Accept()

    for _ in range(hvs.MAX_STAGE_ATTEMPTS):
        assert _detach(tmp_path, accept)["state"] == "validating"
    refused = _detach(tmp_path, accept)

    prefix = f"{accept_job.NEVER_COMPLETED_REFUSAL}:attempts={hvs.MAX_STAGE_ATTEMPTS}:"
    assert refused["ok"] is False and refused["state"] == "failed"
    assert refused["error"].startswith(prefix)
    assert len(starts) == hvs.MAX_STAGE_ATTEMPTS and accept.calls == 0
    assert _detach(tmp_path, accept)["error"] == refused["error"]
    assert wakes == []


@pytest.mark.parametrize(
    ("manager", "call"),
    [
        (_Manager(events=[]), _call()),
        (_Manager(events=[{"task_id": "T-OTHER"}]), _call()),
        (_Manager(card={"status": "done", "terminal_review": {"substatus": "review_ready"}}), _call()),
        (
            _Manager(card={"status": "review", "terminal_review": {"substatus": "validation_failed"}}),
            _call(),
        ),
        (_Manager(), _call(hand_promotion={"commit_sha": "abc", "reason": "landed by hand"})),
    ],
    ids=[
        "unknown_request",
        "request_of_another_task",
        "already_accepted",
        "not_review_ready",
        "hand_promotion",
    ],
)
def test_refusals_that_need_no_validation_answer_synchronously(tmp_path, monkeypatch, manager, call):
    monkeypatch.setattr(accept_job, "_start_thread", _never_started)
    sync = {"ok": False, "error": "answered_by_the_synchronous_accept"}

    reply = _detach(tmp_path, lambda: sync, manager=manager, call=call)

    assert reply is sync
    assert not accept_job.job_dir(tmp_path, REQUEST_ID, TASK_ID).exists()


def test_a_corrected_validation_failed_candidate_validates_in_the_background():
    failed = _Manager(card={"status": "review", "terminal_review": {"substatus": "validation_failed"}})

    assert not accept_job.answers_without_validation(
        failed, REQUEST_ID, TASK_ID, _call(manager_correction={"patch": "--- a\n+++ b\n"})
    )
    assert not accept_job.answers_without_validation(_Manager(), REQUEST_ID, TASK_ID, _call())


def test_a_synchronous_accept_in_flight_is_answered_by_name(tmp_path, monkeypatch):
    monkeypatch.setattr(accept_job, "_start_thread", _never_started)
    busy = {"ok": False, "error": "accept_in_progress", "request_id": REQUEST_ID}

    reply = _detach(tmp_path, _Accept(), in_flight=lambda: busy)

    assert reply["error"] == "accept_in_progress"
    assert reply[par.ACCEPT_PHASE_SECONDS_KEY] == {}


def test_an_unreadable_result_is_never_a_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(accept_job, "_start_thread", _never_started)
    directory = accept_job.job_dir(tmp_path, REQUEST_ID, TASK_ID)
    directory.mkdir(parents=True)
    (directory / hvs.RESULT_FILE).write_text("{not json", encoding="utf-8")

    reply = _detach(tmp_path, _Accept())

    assert reply["ok"] is False and reply["error"].startswith(accept_job.RESULT_UNREADABLE)
    assert not (directory / hvs.RESULT_FILE).exists()


def test_the_tool_defaults_to_the_synchronous_accept():
    parameters = inspect.signature(server.aiworkhub_agent_accept_review).parameters

    # ``detail`` stays last (NF-2026-01021); ``detach`` sits right before it.
    assert list(parameters)[-2:] == ["detach", "detail"]
    assert parameters["detach"].default is False


def test_detach_true_hands_every_parameter_to_the_job(tmp_path, monkeypatch):
    manager = object()
    seen: dict[str, Any] = {}
    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)

    def _detached(repo_root, mgr, call, *, run, in_flight):
        seen.update(repo_root=repo_root, manager=mgr, call=dict(call), run=run)
        return {"ok": True, "state": "validating"}

    monkeypatch.setattr(accept_job, "detached_accept", _detached)
    tool = server.aiworkhub_agent_accept_review
    # NF-2026-02827: the restart id selects a stored call; it is never part of one.
    expected = [
        name for name in inspect.signature(tool).parameters
        if name not in ("detach", "restart_accept_job_id")
    ]

    reply = tool(request_id=REQUEST_ID, task_id=TASK_ID, confirm_high_risk=True, detach=True)

    assert reply == {"ok": True, "state": "validating"}
    assert list(seen["call"]) == expected
    assert seen["call"]["confirm_high_risk"] is True
    assert seen["manager"] is manager and seen["repo_root"] == tmp_path
    # The job runs this very tool again with detach left false.
    recorded: dict[str, Any] = {}
    monkeypatch.setattr(
        server, "aiworkhub_agent_accept_review", lambda **kw: recorded.update(kw) or {"ok": True}
    )
    assert seen["run"]() == {"ok": True}
    assert recorded == seen["call"] and "detach" not in recorded


def test_the_outcome_wake_is_routed_like_the_review_wake(tmp_path, monkeypatch):
    card = {"task_id": TASK_ID, "origin_thread_id": "thread-9", "coordinator_provider": "claude"}
    enqueued: list[tuple[Any, ...]] = []
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(task_store, "get_task", lambda _root, _task: dict(card))
    monkeypatch.setattr(core, "_canonical_connect", lambda: sqlite3.connect(":memory:"))
    monkeypatch.setattr(callback_store, "init_db", lambda _conn: None)
    monkeypatch.setattr(callback_store, "read_origin_thread", lambda _conn, _task: "")
    monkeypatch.setattr(
        callback_store,
        "enqueue_callback",
        lambda _conn, task_id, origin, transition, **kw: enqueued.append(
            (task_id, origin, transition, kw)
        ) or True,
    )

    reply = core.enqueue_decision_wake(
        TASK_ID, REQUEST_ID, transition="review_ready", episode_id="aj-x:tok", event_id="aj-x"
    )

    assert reply == {"callback_enqueued": True}
    assert enqueued == [
        (
            TASK_ID,
            "thread-9",
            "review_ready",
            {"provider": "claude", "episode_id": "aj-x:tok", "event_id": "aj-x",
             "request_id": REQUEST_ID},
        )
    ]


def test_an_unavailable_store_never_fails_the_wake(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(task_store, "get_task", lambda _root, _task: None)

    def _down() -> sqlite3.Connection:
        raise OSError("store down")

    monkeypatch.setattr(core, "_canonical_connect", _down)

    reply = core.enqueue_decision_wake(TASK_ID, REQUEST_ID, transition="review_ready", episode_id="e")

    assert reply == {"callback_enqueued": False, "callback_error": "store_unavailable:OSError"}


_SESSION = "claude-session-2739"


def _finished_card_store(tmp_path: Path) -> sqlite3.Connection:
    """A real callback store holding one card the accept already finished."""
    conn = callback_store.open_db(tmp_path / "task_queue.sqlite")
    callback_store.init_db(conn)
    now = callback_store.utc_now()
    card = {
        "schema_id": "aiworkhub.machine_task_card.v1",
        "task_id": TASK_ID,
        "status": "finished",
        "worker_status": "done",
        "runner": "r",
        "topic": "task_mcp",
        "priority": "high",
        "objective": "detached-accept-outcome",
        "origin_thread_id": _SESSION,
        "claim_epoch": 0,
    }
    conn.execute(
        "INSERT INTO tasks (task_id, runner, topic, status, worker_status, priority, objective,"
        " card_json, created_at, updated_at, origin_thread_id)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            TASK_ID, "r", "task_mcp", "finished", "done", "high", card["objective"],
            json.dumps(card, sort_keys=True), now, now, _SESSION,
        ),
    )
    conn.commit()
    return conn


def test_the_outcome_wake_of_a_finished_card_is_delivered(tmp_path):
    conn = _finished_card_store(tmp_path)
    try:
        episode = callback_store.decision_outcome_episode("aj-x", "tok")
        assert callback_store.enqueue_callback(
            conn, TASK_ID, _SESSION, accept_job.CALLBACK_TRANSITION, provider="claude",
            episode_id=episode, event_id="aj-x", request_id=REQUEST_ID,
        )

        batch = callback_store.claim_pending_callback_batch(
            conn, provider="claude", origin_thread_id=_SESSION
        )

        assert batch is not None
        assert TASK_ID in json.dumps(batch, default=str)
    finally:
        conn.close()


def test_a_review_episode_wake_of_a_finished_card_is_still_superseded(tmp_path):
    conn = _finished_card_store(tmp_path)
    try:
        assert callback_store.enqueue_callback(
            conn, TASK_ID, _SESSION, "review_ready", provider="claude", episode_id="0",
        )

        assert callback_store.claim_pending_callback_batch(
            conn, provider="claude", origin_thread_id=_SESSION
        ) is None
    finally:
        conn.close()
