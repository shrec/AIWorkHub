"""NF-2026-02852: a detached accept of a high-tier candidate refuses at once without approval.

``accept_review(detach=true)`` of a high/critical candidate called without
``confirm_high_risk`` used to start a background job that reported
``explicit_human_approval_missing`` only after its validation. The tier and the
flag are known at call time, so the refusal is answered synchronously, with no
job, no job directory and no callback.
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

from aiworkhub import accept_job, core, process_launcher, quality_evidence  # noqa: E402

REQUEST_ID = "R-2852"
TASK_ID = "T-2852"
JOIN_SECONDS = 30.0


def _card(tier: str | None) -> dict[str, Any]:
    terminal: dict[str, Any] = {"substatus": "review_ready"}
    if tier is not None:
        terminal["evidence"] = {"quality_gate": {"review_risk_profile": {"effective_tier": tier}}}
    return {"status": "review", "terminal_review": terminal}


class _Manager:
    def __init__(self, card: Any) -> None:
        self.card = card

    def _request_events(self, _request_id: str) -> list[dict[str, Any]]:
        return [{"task_id": TASK_ID}]

    def _show_task(self, _task_id: str) -> Any:
        if isinstance(self.card, Exception):
            raise self.card
        return self.card


class _Accept:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> dict[str, Any]:
        self.calls += 1
        return {"ok": True, "promoted_paths": ["a.py"]}


def _call(**extra: Any) -> dict[str, Any]:
    return {"request_id": REQUEST_ID, "task_id": TASK_ID, "confirm_high_risk": False, **extra}


def _detach(tmp_path: Path, accept: Any, manager: Any, call: dict[str, Any]) -> dict[str, Any]:
    return accept_job.detached_accept(
        tmp_path, manager, call, run=accept, in_flight=lambda: None
    )


@pytest.fixture(autouse=True)
def _card_seams(monkeypatch: pytest.MonkeyPatch) -> None:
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


@pytest.mark.parametrize("tier", ["high", "critical"])
def test_a_high_tier_without_confirmation_is_refused_before_any_job(
    tmp_path, threads, wakes, tier
):
    accept = _Accept()

    reply = _detach(tmp_path, accept, _Manager(_card(tier)), _call())

    assert reply["ok"] is False
    assert reply["error"] == "explicit_human_approval_missing"
    assert reply["accept_blockers"][0]["kind"] == "explicit_human_approval_missing"
    assert reply["effective_risk_tier"] == tier
    assert "accept_job_id" not in reply and "state" not in reply
    assert not accept_job.job_dir(tmp_path, REQUEST_ID, TASK_ID).exists()
    assert threads == [] and accept.calls == 0 and wakes == []


def test_a_requested_high_tier_over_a_low_card_is_refused(tmp_path, threads, wakes):
    reply = _detach(
        tmp_path, _Accept(), _Manager(_card("low")), _call(requested_risk_tier="critical")
    )

    assert reply["error"] == "explicit_human_approval_missing"
    assert reply["requested_risk_tier"] == "critical"
    assert threads == [] and wakes == []


def test_the_confirmed_call_starts_the_job_as_before(tmp_path, threads, wakes):
    accept = _Accept()

    reply = _detach(tmp_path, accept, _Manager(_card("high")), _call(confirm_high_risk=True))
    threads[0].join(JOIN_SECONDS)

    assert reply["ok"] is True and reply["state"] == "validating"
    assert accept.calls == 1 and len(threads) == 1 and len(wakes) == 1


@pytest.mark.parametrize("tier", ["low", "medium", None])
def test_a_lower_or_unrecorded_tier_starts_the_job(tmp_path, threads, wakes, tier):
    accept = _Accept()

    reply = _detach(tmp_path, accept, _Manager(_card(tier)), _call())
    threads[0].join(JOIN_SECONDS)

    assert reply["state"] == "validating" and accept.calls == 1


def test_an_approval_satisfied_by_policy_does_not_refuse(tmp_path, threads, wakes, monkeypatch):
    seen: list[dict[str, Any]] = []

    def _satisfied(**kwargs: Any) -> bool:
        seen.append(kwargs)
        return True

    monkeypatch.setattr(quality_evidence, "high_risk_approval_satisfied", _satisfied)
    accept = _Accept()

    reply = _detach(tmp_path, accept, _Manager(_card("high")), _call())
    threads[0].join(JOIN_SECONDS)

    assert reply["state"] == "validating" and accept.calls == 1
    assert seen and seen[0]["explicit_human_approval"] is False


def test_an_unreadable_card_is_left_to_the_accept(tmp_path):
    reply = accept_job.high_risk_approval_refusal(
        tmp_path, _Manager(OSError("card unreadable")), REQUEST_ID, TASK_ID, _call()
    )

    assert reply is None


def test_a_refusal_never_replaces_a_synchronous_answer(tmp_path, threads, wakes):
    sync = {"ok": False, "error": "answered_by_the_synchronous_accept"}
    card = {"status": "done", "terminal_review": {"substatus": "review_ready"}}

    reply = _detach(tmp_path, lambda: sync, _Manager(card), _call(requested_risk_tier="high"))

    assert reply is sync and threads == []
