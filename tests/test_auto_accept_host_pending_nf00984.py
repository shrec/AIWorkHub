"""NF-2026-00984: the auto-accept lane waits out a transient host_validation_pending refusal.

``host_validation_stage.accept_step`` answers the FIRST accept with
``host_validation_pending`` while it starts the background host validation; a later
accept reads the persisted result. ``run_attempt`` must retry that refusal (bounded,
injectable clock and sleep) instead of returning ``STATE_FAILED`` at once. The
``auto_accepted`` metric also reports a ``lane_denominator`` without reviewer cards.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))

from aiworkhub import (  # noqa: E402
    auto_accept_lane,
    host_validation_stage,
    sdlc_outcome_metrics,
)
from test_auto_accept_lane_nf02103 import _accept_ok, _packet  # noqa: E402

PENDING = {"ok": False, "error": host_validation_stage.PENDING_REFUSAL}


class _Clock:
    """A fake monotonic clock that only the fake sleep advances."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _run(accept_fn, clock: _Clock) -> dict[str, Any]:
    return auto_accept_lane.run_attempt(
        object(), repo=".", task_id="T", request_id="R",
        packet_fn=lambda *_a, **_k: _packet(), accept_fn=accept_fn,
        sleep_fn=clock.sleep, clock_fn=clock,
    )


def test_pending_refusal_is_retried_until_the_accept_commits() -> None:
    clock = _Clock()
    calls: list[dict[str, Any]] = []

    def accept(*_args, **kwargs) -> dict[str, Any]:
        calls.append(kwargs)
        return dict(PENDING) if len(calls) == 1 else _accept_ok()

    outcome = _run(accept, clock)
    assert outcome["state"] == auto_accept_lane.STATE_ACCEPTED
    assert outcome["reasons"] == []
    assert len(calls) == 2
    assert calls[0] == calls[1] == {"repo": ".", "task_id": "T", "request_id": "R"}
    assert clock.sleeps == [auto_accept_lane.HOST_PENDING_POLL_SECONDS]


def test_pending_forever_times_out_with_bounded_calls() -> None:
    clock = _Clock()
    calls: list[int] = []

    def accept(*_args, **_kwargs) -> dict[str, Any]:
        calls.append(1)
        return dict(PENDING)

    outcome = _run(accept, clock)
    assert outcome["state"] == auto_accept_lane.STATE_FAILED
    assert outcome["reasons"] == ["accept_refused:host_validation_pending_timeout"]
    wait = auto_accept_lane.HOST_PENDING_WAIT_SECONDS
    poll = auto_accept_lane.HOST_PENDING_POLL_SECONDS
    assert len(calls) == wait // poll + 1
    assert sum(clock.sleeps) <= wait


def test_other_refusals_are_not_retried() -> None:
    clock = _Clock()
    calls: list[int] = []

    def accept(*_args, **_kwargs) -> dict[str, Any]:
        calls.append(1)
        return {"ok": False, "error": "neighbour_tests_failed:t.py"}

    outcome = _run(accept, clock)
    assert outcome["state"] == auto_accept_lane.STATE_FAILED
    assert outcome["reasons"] == ["accept_refused:neighbour_tests_failed:t.py"]
    assert len(calls) == 1
    assert clock.sleeps == []


def test_exception_from_a_retry_keeps_the_internal_error_path() -> None:
    clock = _Clock()
    calls: list[int] = []

    def accept(*_args, **_kwargs) -> dict[str, Any]:
        calls.append(1)
        if len(calls) == 1:
            return dict(PENDING)
        raise RuntimeError("store down")

    outcome = _run(accept, clock)
    assert outcome["state"] == auto_accept_lane.STATE_FAILED
    assert outcome["reasons"] == ["auto_accept_internal_error:RuntimeError"]


def test_host_pending_wait_stays_below_the_stale_claim_window() -> None:
    assert auto_accept_lane.HOST_PENDING_WAIT_SECONDS < auto_accept_lane.ATTEMPT_STALE_SECONDS
    assert auto_accept_lane.HOST_PENDING_POLL_SECONDS > 0


def test_lane_denominator_excludes_quality_review_cards(monkeypatch) -> None:
    events = [
        {"event_id": "e1", "task_id": "needfix-NF-1", "event": "accept_review"},
        {"event_id": "e2", "task_id": "needfix-NF-1", "event": "auto_accepted"},
        {"event_id": "e3", "task_id": "QUALITY_REVIEW_X", "event": "accept_review"},
    ]
    # Whether an acceptance receipt verifies is not what this test measures.
    monkeypatch.setattr(
        sdlc_outcome_metrics,
        "_first_verified_acceptance",
        lambda history, _repo: sdlc_outcome_metrics._Acceptance(
            0, "r", 1, f"key-{history[0]['task_id']}", 1.0, 0
        ),
    )
    result = sdlc_outcome_metrics.aggregate([*events], [], repository_id="repo-one")
    assert result["auto_accepted"] == {
        "numerator": 1,
        "denominator": 2,
        "lane_denominator": 1,
        "event": auto_accept_lane.EVENT_AUTO_ACCEPTED,
    }
