"""NF-2026-02825: a detached accept job waits for the promotion lock.

A detached accept (``aiworkhub_agent_accept_review(detach=true)``) runs on its
own server thread and no caller waits on its reply. It used to take its card
claim and the canonical-tree section bounded by ``ACCEPT_LOCK_WAIT_SECONDS``
exactly like the blocking tool call, so a section held longer than that by
another accept stored ``accept_busy`` (phase ``promotion``) and threw away the
whole validation it had already run. On the job thread it now waits without
bound; the blocking (detach=false) call keeps the bounded wait and its busy
reply.
"""

from __future__ import annotations

import inspect
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import accept_job, core, process_launcher, server, task_store  # noqa: E402
from aiworkhub import host_validation_stage as hvs  # noqa: E402
from aiworkhub import process_launcher_accept_review as par  # noqa: E402

REQUEST_ID = "R-2825"
TASK_ID = "T-2825"
OTHER_TASK_ID = "T-2825-OTHER"
JOIN_SECONDS = 30.0
# Patched in for ACCEPT_LOCK_WAIT_SECONDS; the holder keeps its lock several
# times as long, so a bounded wait would have answered accept_busy meanwhile.
WAIT_SECONDS = 0.2
HOLD_SECONDS = 1.0


class _Manager:
    """The routing reads plus an accept that enters the bound promotion section."""

    def __init__(self) -> None:
        self.entered: list[float] = []

    def _request_events(self, _request_id: str) -> list[dict[str, Any]]:
        return [{"task_id": TASK_ID}]

    def _show_task(self, _task_id: str) -> dict[str, Any]:
        return {"status": "review", "terminal_review": {"substatus": "review_ready"}}

    def accept_review(self, request_id: str, task_id: str, **_kwargs: Any) -> dict[str, Any]:
        # The real accept advances its marker to awaiting_promotion_lock and
        # then enters the section through this very hook.
        refusal = par.promotion_section_enter()
        if refusal is not None:
            return {**refusal, "request_id": request_id, "task_id": task_id}
        self.entered.append(time.monotonic())
        return {"ok": True, "request_id": request_id, "task_id": task_id, "promoted_paths": []}


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Manager:
    fake = _Manager()
    monkeypatch.setattr(server, "ACCEPT_LOCK_WAIT_SECONDS", WAIT_SECONDS)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: fake)
    monkeypatch.setattr(process_launcher, "_parse_card", lambda raw, _task_id: raw)
    monkeypatch.setattr(process_launcher, "_canonical_task_status", lambda card: card.get("status"))
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(core, "enqueue_decision_wake", lambda *_a, **_k: {"callback_enqueued": True})
    monkeypatch.setattr(core, "settle_callbacks_after_decision", lambda _task_id: {})
    monkeypatch.setattr(task_store, "get_task", lambda _root, _task_id: None)
    monkeypatch.setattr(server, "_accept_in_flight_refusal", lambda *_args: None)
    monkeypatch.setattr(server, "_with_runtime_generation", lambda receipt: receipt)
    monkeypatch.setattr(server.accept_commit, "snapshot_before_accept", lambda *_a, **_k: {})
    monkeypatch.setattr(
        server.accept_commit, "commit_promoted", lambda *_a, **_k: {"state": "skipped", "paths": []}
    )
    return fake


@pytest.fixture
def threads(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    started: list[Any] = []
    real = accept_job._start_thread

    def _recording(*args: Any) -> Any:
        thread = real(*args)
        started.append(thread)
        return thread

    monkeypatch.setattr(accept_job, "_start_thread", _recording)
    yield started
    for thread in started:
        thread.join(JOIN_SECONDS)


@contextmanager
def _held(take: Any, give: Any) -> Iterator[threading.Event]:
    """Hold a lock on another thread (``take``/``give`` run there) until released."""
    entered = threading.Event()
    release = threading.Event()

    def _hold() -> None:
        handle = take()
        entered.set()
        try:
            release.wait(JOIN_SECONDS)
        finally:
            give(handle)

    holder = threading.Thread(target=_hold, name="nf02825-holder", daemon=True)
    holder.start()
    assert entered.wait(JOIN_SECONDS)
    try:
        yield release
    finally:
        release.set()
        holder.join(JOIN_SECONDS)
        assert not holder.is_alive()


def _section_held_by_other_task() -> Any:
    def _take() -> None:
        assert server._enter_canonical_section(OTHER_TASK_ID, None)

    return _held(_take, lambda _handle: server._leave_canonical_section(OTHER_TASK_ID))


def _card_held_by_other_accept() -> Any:
    def _take() -> Any:
        card = server._CardAcceptLock(TASK_ID, None)
        assert card.held
        return card

    return _held(_take, lambda card: card.release())


def _accept(**extra: Any) -> dict[str, Any]:
    return server.aiworkhub_agent_accept_review(
        request_id=REQUEST_ID, task_id=TASK_ID, auto_commit=False, detail="full", **extra
    )


@pytest.mark.parametrize(
    "held", [_section_held_by_other_task, _card_held_by_other_accept], ids=["promotion", "card"]
)
def test_a_detached_job_waits_past_the_bound_and_then_completes(tmp_path, manager, threads, held):
    with held() as release:
        first = _accept(detach=True)
        assert first["ok"] is True and first["state"] == accept_job.STATE_VALIDATING
        assert len(threads) == 1
        time.sleep(HOLD_SECONDS)
        # A bounded wait would have stored accept_busy by now and ended the job.
        assert threads[0].is_alive()
        directory = accept_job.job_dir(tmp_path, REQUEST_ID, TASK_ID)
        assert not (directory / hvs.RESULT_FILE).exists()
        assert manager.entered == []
        released_at = time.monotonic()
        release.set()
        threads[0].join(JOIN_SECONDS)
    assert not threads[0].is_alive()

    done = _accept(detach=True)

    assert done["state"] == accept_job.STATE_DONE
    outcome = done["outcome"]
    assert outcome.get("error") != "accept_busy", outcome
    assert done["ok"] is True and outcome["ok"] is True
    assert len(manager.entered) == 1 and manager.entered[0] >= released_at


def test_the_blocking_call_still_answers_accept_busy_after_the_bound(manager, monkeypatch):
    bounds: list[float | None] = []
    real = server._timed_acquire

    def _recording(lock: Any, wait_seconds: float | None) -> bool:
        bounds.append(wait_seconds)
        return real(lock, wait_seconds)

    with _section_held_by_other_task():
        # Patched after the holder took the section, so only this call records.
        monkeypatch.setattr(server, "_timed_acquire", _recording)
        reply = _accept()

    assert reply["ok"] is False and reply["error"] == "accept_busy"
    assert reply["phase"] == "promotion"
    assert OTHER_TASK_ID in reply["accepting_task_ids"]
    # The card claim, then the section: each one acquire with the tool's bound.
    assert bounds == [WAIT_SECONDS, WAIT_SECONDS]
    assert manager.entered == []


def test_the_blocking_call_still_answers_accept_busy_for_a_held_card(manager):
    with _card_held_by_other_accept():
        reply = _accept()

    assert reply["ok"] is False and reply["error"] == "accept_busy"
    assert reply["phase"] == "card"
    assert manager.entered == []


def test_the_unbounded_wait_is_set_only_on_the_job_run(tmp_path, monkeypatch):
    seen: list[bool] = []

    def _run() -> dict[str, Any]:
        seen.append(accept_job.in_detached_job())
        return {"ok": False, "error": "recorded"}

    monkeypatch.setattr(core, "enqueue_decision_wake", lambda *_a, **_k: {"callback_enqueued": True})
    assert accept_job.in_detached_job() is False
    directory = accept_job.job_dir(tmp_path, REQUEST_ID, TASK_ID)
    token = hvs.claim_running(directory)
    assert token is not None
    accept_job.run_job(directory, token, "aj-x", REQUEST_ID, TASK_ID, "d", _run)

    assert seen == [True]
    assert accept_job.in_detached_job() is False


def test_no_public_parameter_selects_the_unbounded_wait():
    parameters = list(inspect.signature(server.aiworkhub_agent_accept_review).parameters)

    assert parameters[-2:] == ["detach", "detail"]
    assert not [name for name in parameters if "wait" in name or "bound" in name]
