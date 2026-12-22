"""NF-2026-02795: a validating detached accept job names its accept phase and ages.

While the job validates, ``detached_accept`` calls the ``in_flight`` probe it
already receives and folds ``phase``, ``updated_at``, ``age_seconds`` and
``updated_age_seconds`` of the in-flight accept marker into the validating
reply. No marker reads as phase ``unreported``. Nothing else changes.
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

from aiworkhub import accept_job, core, platform_io, process_launcher  # noqa: E402
from aiworkhub import host_validation_stage as hvs  # noqa: E402

REQUEST_ID = "R-2795"
TASK_ID = "T-2795"
JOIN_SECONDS = 30.0
PHASE_KEYS = ("phase", "updated_at", "age_seconds", "updated_age_seconds")


class _Manager:
    def _request_events(self, _request_id: str) -> list[dict[str, Any]]:
        return [{"task_id": TASK_ID}]

    def _show_task(self, _task_id: str) -> dict[str, Any]:
        return {"status": "review", "terminal_review": {"substatus": "review_ready"}}


class _Accept:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.calls = 0

    def __call__(self) -> dict[str, Any]:
        self.calls += 1
        assert self.release.wait(JOIN_SECONDS)
        return {"ok": True, "promoted_paths": ["a.py"]}


def _call(**extra: Any) -> dict[str, Any]:
    return {"request_id": REQUEST_ID, "task_id": TASK_ID, "confirm_high_risk": False, **extra}


def _detach(tmp_path: Path, accept: Any, in_flight: Any, call: Any = None) -> dict[str, Any]:
    return accept_job.detached_accept(
        tmp_path,
        _Manager(),
        call if call is not None else _call(),
        run=accept,
        in_flight=in_flight,
    )


def _marker_reply() -> dict[str, Any]:
    return {
        "ok": False,
        "error": "accept_in_progress",
        "phase": "validation",
        "updated_at": "2026-01-01T00:00:05+00:00",
        "age_seconds": 12.5,
        "updated_age_seconds": 7.5,
    }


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


def test_validating_reply_folds_the_in_flight_marker_phase_and_ages(tmp_path, threads):
    accept = _Accept()
    marker = _marker_reply()
    probes: list[int] = []

    def _in_flight() -> dict[str, Any] | None:
        probes.append(1)
        # The first probe (before the claim) finds no sync accept in flight.
        return None if len(probes) == 1 else marker

    try:
        started = _detach(tmp_path, accept, _in_flight)
        assert started["state"] == "validating"
        again = _detach(tmp_path, accept, _in_flight)
    finally:
        accept.release.set()

    assert again["ok"] is True and again["state"] == "validating"
    assert again["phase"] == "validation"
    assert again["updated_at"] == marker["updated_at"]
    assert again["age_seconds"] == 12.5
    assert again["updated_age_seconds"] == 7.5
    assert "error" not in again
    assert len(threads) == 1


def test_validating_reply_without_a_marker_is_unreported(tmp_path, threads):
    accept = _Accept()
    try:
        first = _detach(tmp_path, accept, lambda: None)
        second = _detach(tmp_path, accept, lambda: None)
    finally:
        accept.release.set()

    for reply in (first, second):
        assert reply["state"] == "validating" and reply["ok"] is True
        assert reply["phase"] == "unreported"
        assert reply["age_seconds"] is None and reply["updated_age_seconds"] is None


def test_the_validating_reply_changes_only_by_the_phase_keys(tmp_path, threads):
    accept = _Accept()
    try:
        plain = _detach(tmp_path, accept, lambda: None)
        folded = _detach(tmp_path, accept, _marker_reply)
    finally:
        accept.release.set()

    assert set(folded) == set(plain)
    # NF-2026-02994: the heartbeat keys move with time between the two reads.
    moving = (*PHASE_KEYS, "progress", "heartbeat_at", "heartbeat_age_seconds")
    assert {key: value for key, value in folded.items() if key not in moving} == {
        key: value for key, value in plain.items() if key not in moving
    }


def test_parameters_differ_refusal_is_unchanged(tmp_path, threads):
    accept = _Accept()
    try:
        _detach(tmp_path, accept, lambda: None)
        other = _detach(tmp_path, accept, _marker_reply, call=_call(confirm_high_risk=True))
    finally:
        accept.release.set()

    assert other["ok"] is False and other["error"] == accept_job.PARAMETERS_DIFFER_REFUSAL
    assert "phase" not in other


def test_stored_answer_path_is_unchanged(tmp_path, threads):
    accept = _Accept()
    accept.release.set()
    _detach(tmp_path, accept, lambda: None)
    threads[0].join(JOIN_SECONDS)

    def _never_probed() -> None:
        raise AssertionError("a stored answer must not probe the marker")

    done = _detach(tmp_path, accept, _never_probed)
    assert done["state"] == "done" and done["ok"] is True
    assert not any(key in done for key in PHASE_KEYS)


def test_never_completed_path_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(accept_job, "_start_thread", lambda *_args: None)
    monkeypatch.setattr(platform_io, "process_is_alive", lambda _pid: False)
    accept = _Accept()
    accept.release.set()

    for _ in range(hvs.MAX_STAGE_ATTEMPTS):
        assert _detach(tmp_path, accept, lambda: None)["state"] == "validating"
    refused = _detach(tmp_path, accept, lambda: None)

    prefix = f"{accept_job.NEVER_COMPLETED_REFUSAL}:attempts={hvs.MAX_STAGE_ATTEMPTS}:"
    assert refused["ok"] is False and refused["state"] == "failed"
    assert refused["error"].startswith(prefix)
    assert not any(key in refused for key in PHASE_KEYS)
