"""NF-2026-02871: a reject relaunch at the depth cap launches the capped successor.

Field report: ``aiworkhub_task_reject_review(to=pending, relaunch=true)`` on the
second reject replied ``dispatching`` past the 20-second bound; the retry was
refused at the cap, the card was continued in the background into ``<id>-c1``,
yet no worker was ever launched for the successor, and a manual
``aiworkhub_task_supersede(continue_capped=true)`` answered the misleading
``continuation_not_capped``.  Now:

* a supersede on an already-continued card names its successor;
* a relaunch whose card was already continued launches that pending successor;
* the late ``finish`` of a detached relaunch continues and launches the
  successor in the request's own context, and names it on the reserved id.
"""
from __future__ import annotations

import contextvars
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest

from test_capped_continuation_nf01837 import (  # noqa: F401  (``repo`` is a fixture)
    _capped,
    _card,
    _db,
    _insert_task,
    repo,
)
from aiworkhub import (  # noqa: E402
    capped_continuation,
    core,
    launch_job,
    launch_replay_guard,
    launch_request_reservation,
    process_launcher,
    server,
    server_ext,
    task_store,
)

TASK_ID = "NF2871_CAP"
SUCCESSOR_ID = f"{TASK_ID}-c1"
DIGEST = "ab" * 32
SUCCESSOR_REQUEST = "c" * 32
# Only a safety net so a broken test cannot hang the run; never the expectation.
SAFETY_SECONDS = 30.0
_PROBE: contextvars.ContextVar[str] = contextvars.ContextVar("nf02871_probe", default="unset")


def _cap_refusal() -> dict[str, Any]:
    reason = f"{launch_replay_guard.REJECT_DEPTH_CAP_REACHED_REASON}:2:2:decompose_or_supersede_required"
    return {"ok": False, "task_id": TASK_ID, "state": "blocked", "blocked_reason": reason}


class _Launches:
    """``server._launch_task_internal`` recorder: never starts a provider."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.probes: list[str] = []

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(dict(kwargs))
        self.probes.append(_PROBE.get())
        return {"ok": True, "task_id": kwargs["task_id"], "request_id": SUCCESSOR_REQUEST}


@pytest.fixture
def server_repo(repo: Path, monkeypatch) -> Path:
    """nf01837's repo plus the server-side gates a manager call passes."""

    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    # The coordinator token file needs chmod 0600, which the sandbox denies;
    # the capability itself is not what this regression is about.
    monkeypatch.setattr(
        core, "_verify_coordinator_capability", lambda _runner: (True, "test_coordinator")
    )
    ledger_dir = repo / "process_ledger"
    ledger_dir.mkdir()
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=ledger_dir / "processes.jsonl",
        process_dir=ledger_dir / "requests",
    )
    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
    return repo


@pytest.fixture
def launches(server_repo: Path, monkeypatch) -> _Launches:
    recorder = _Launches()
    monkeypatch.setattr(server, "_launch_task_internal", recorder)
    return recorder


def _set_status(root: Path, task_id: str, status: str) -> None:
    conn = sqlite3.connect(_db(root))
    try:
        conn.execute("UPDATE tasks SET status=? WHERE task_id=?", (status, task_id))
        conn.commit()
    finally:
        conn.close()


def test_continuing_an_already_continued_card_names_its_successor(repo):
    _capped(repo, TASK_ID)
    first = core.continue_capped_task(TASK_ID, reason="continue at the cap")
    assert first["continuation"]["successor_task_id"] == SUCCESSOR_ID

    with pytest.raises(capped_continuation.AlreadyContinued) as raised:
        core.continue_capped_task(TASK_ID, reason="again")

    assert str(raised.value) == f"{capped_continuation.ALREADY_CONTINUED}:{SUCCESSOR_ID}"
    assert capped_continuation.NOT_CAPPED not in str(raised.value)
    assert raised.value.successor == SUCCESSOR_ID
    assert raised.value.delta_digest == DIGEST
    # Nothing new was written: no second successor.
    assert task_store.get_task(repo, f"{TASK_ID}-c2") is None


def test_a_card_superseded_by_an_unrelated_task_stays_not_capped(repo):
    _capped(repo, TASK_ID)
    _insert_task(repo, "NF2871_OTHER")
    assert core.supersede_task(TASK_ID, reason="replaced", by="NF2871_OTHER")["ok"] is True

    with pytest.raises(ValueError) as raised:
        core.continue_capped_task(TASK_ID, reason="continue")

    assert not isinstance(raised.value, capped_continuation.AlreadyContinued)
    assert str(raised.value) == capped_continuation.NOT_CAPPED


def test_supersede_continue_capped_on_a_continued_card_names_the_successor(server_repo):
    _capped(server_repo, TASK_ID)
    assert server.aiworkhub_task_supersede(task_id=TASK_ID, continue_capped=True)["ok"] is True

    reply = server.aiworkhub_task_supersede(task_id=TASK_ID, continue_capped=True)

    assert reply["ok"] is False, reply
    assert reply["error"] == f"{capped_continuation.ALREADY_CONTINUED}:{SUCCESSOR_ID}"
    assert reply["successor_task_id"] == SUCCESSOR_ID
    assert reply["next_action"] == f"aiworkhub_agent_launch_task(task_id={SUCCESSOR_ID})"


def test_a_relaunch_whose_card_was_already_continued_launches_the_successor(
    server_repo, launches
):
    # The field state: continued in the background, successor pending, never launched.
    _capped(server_repo, TASK_ID)
    core.continue_capped_task(TASK_ID, reason="")
    assert _card(server_repo, SUCCESSOR_ID)["status"] == "pending"

    reply = server._relaunch_continue(TASK_ID, None, None, _cap_refusal())

    assert reply["ok"] is True, reply
    assert reply["request_id"] == SUCCESSOR_REQUEST
    assert reply["already_continued"] is True
    assert reply["continued_capped"] == {
        "predecessor_task_id": TASK_ID,
        "successor_task_id": SUCCESSOR_ID,
        "delta_digest": DIGEST,
    }
    assert [call["task_id"] for call in launches.calls] == [SUCCESSOR_ID]
    assert launches.calls[0]["adapter_id"] is None


def test_a_continued_successor_that_is_not_pending_is_not_launched(server_repo, launches):
    _capped(server_repo, TASK_ID)
    core.continue_capped_task(TASK_ID, reason="")
    _set_status(server_repo, SUCCESSOR_ID, "processing")

    reply = server._relaunch_continue(TASK_ID, None, None, _cap_refusal())

    assert reply["ok"] is False, reply
    assert reply["error"].startswith(f"{server_ext.SUCCESSOR_NOT_PENDING}:{SUCCESSOR_ID}:")
    assert reply["continued_capped"]["successor_task_id"] == SUCCESSOR_ID
    assert launches.calls == []


def test_a_late_detached_finish_continues_and_launches_the_successor(
    server_repo, launches, monkeypatch
):
    """Past the dispatch bound the background finish still launches the successor."""

    captured: dict[str, Any] = {}

    def dispatching(manager, request_id, task_id, spec, *, bound_seconds, finish=None):
        captured.update(request_id=request_id, task_id=task_id, finish=finish)
        return launch_job.MODE_DISPATCHING, {"launch_owner": "adopted", "launch_owner_pid": 1}

    successors: list[tuple[str, str]] = []
    monkeypatch.setattr(launch_job, "run_detached", dispatching)
    monkeypatch.setattr(
        launch_request_reservation,
        "record_successor",
        lambda _manager, reserved, successor: successors.append((reserved, successor)),
    )
    _capped(server_repo, TASK_ID)

    token = _PROBE.set("request")
    try:
        relaunch = server._bounded_relaunch_after_reject(TASK_ID, adapter_id="")
    finally:
        _PROBE.reset(token)

    assert relaunch["state"] == "dispatching", relaunch
    reserved = relaunch["request_id"]
    assert captured["request_id"] == reserved and captured["task_id"] == TASK_ID
    # Nothing is continued before the detached retry replied.
    assert _card(server_repo, TASK_ID)["status"] == "pending"
    assert launches.calls == []

    finished: dict[str, Any] = {}
    watcher = threading.Thread(
        target=lambda: finished.update(reply=captured["finish"](reserved, _cap_refusal())),
        name="nf02871-launch-owner-watcher",
    )
    watcher.start()
    watcher.join(SAFETY_SECONDS)
    assert not watcher.is_alive()

    reply = finished["reply"]
    assert reply["ok"] is True, reply
    assert reply["continued_capped"]["successor_task_id"] == SUCCESSOR_ID
    assert _card(server_repo, TASK_ID)["superseded_by"] == SUCCESSOR_ID
    assert [call["task_id"] for call in launches.calls] == [SUCCESSOR_ID]
    # The successor launch ran in the request's context, as the thread route does.
    assert launches.probes == ["request"]
    # The reserved id leads its holder to the successor's launch.
    assert successors == [(reserved, SUCCESSOR_REQUEST)]


def test_a_step_raising_after_the_supersede_committed_still_launches_the_successor(
    server_repo, launches, monkeypatch
):
    """The archive commits before the needfix rebind; a raise there must not strand -c1."""

    def explode(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("secret rebind detail")

    monkeypatch.setattr(core, "_rebind_superseded_needfix", explode)
    _capped(server_repo, TASK_ID)

    reply = server._relaunch_continue(TASK_ID, None, None, _cap_refusal())

    assert reply["ok"] is True, reply
    assert reply["continuation_error"] == "continuation_raised:RuntimeError"
    assert "secret rebind detail" not in repr(reply)
    assert reply["continued_capped"]["successor_task_id"] == SUCCESSOR_ID
    assert _card(server_repo, TASK_ID)["superseded_by"] == SUCCESSOR_ID
    assert [call["task_id"] for call in launches.calls] == [SUCCESSOR_ID]


def test_a_non_ok_continuation_that_landed_still_launches_the_successor(
    server_repo, launches, monkeypatch
):
    real = core.continue_capped_task

    def landed_but_failed(**kwargs: Any) -> dict[str, Any]:
        real(**kwargs)
        return {"ok": False, "error": "continuation_follow_up_failed"}

    monkeypatch.setattr(core, "continue_capped_task", landed_but_failed)
    _capped(server_repo, TASK_ID)

    reply = server._relaunch_continue(TASK_ID, None, None, _cap_refusal())

    assert reply["ok"] is True, reply
    assert reply["continuation_error"]
    assert [call["task_id"] for call in launches.calls] == [SUCCESSOR_ID]


def test_a_raising_continuation_that_never_landed_launches_nothing(
    server_repo, launches, monkeypatch
):
    def explode(**_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("before any write")

    monkeypatch.setattr(core, "continue_capped_task", explode)
    _capped(server_repo, TASK_ID)

    reply = server._relaunch_continue(TASK_ID, None, None, _cap_refusal())

    assert reply["ok"] is False, reply
    assert reply["error"] == "continuation_raised:RuntimeError"
    assert "continuation_error" not in reply
    assert launches.calls == []
    assert task_store.get_task(server_repo, SUCCESSOR_ID) is None
