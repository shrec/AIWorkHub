"""NF-2026-03002: retry_terminal refuses a quality-reviewer card up front.

A plain retry requeued a blocked reviewer card and the relaunch was then refused
with ``quality_review_binding_required``, because only
``aiworkhub_quality_reviewer_launch`` supplies the reviewer binding.  The retry
now refuses before any state change and names that tool.
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core  # noqa: E402

_REQUEST = "req-nf03002"
_GATE_SENTINEL = "nf03002_past_the_refusal"


def _blocked_card(task_id: str, topic: str, **extra: object) -> dict:
    return {
        "task_id": task_id,
        "status": "blocked",
        "worker_status": "launch_failed",
        "terminal_substatus": "launch_failed",
        "launch_request_id": _REQUEST,
        "runner": "claude_opus-5",
        "topic": topic,
        **extra,
    }


@pytest.fixture()
def harness(monkeypatch):
    """Serve one live card and record every call that would change state."""

    state: dict[str, object] = {"card": {}, "mutations": []}

    monkeypatch.setattr(core, "_live_card", lambda _task_id: (state["card"], None))

    def forbidden(name: str):
        def call(*_args: object, **_kwargs: object) -> object:
            state["mutations"].append(name)  # type: ignore[union-attr]
            return {"ok": False, "stderr": _GATE_SENTINEL}

        return call

    monkeypatch.setattr(core, "_verified_manager_actor", lambda: "manager")
    monkeypatch.setattr(core, "_canonical_write_gate", forbidden("write_gate"))
    monkeypatch.setattr(core.task_store, "terminal_retry_rework_carry", forbidden("rework_carry"))
    return state


def test_retry_terminal_on_a_blocked_reviewer_card_is_refused_and_names_the_launch_tool(harness) -> None:
    card = _blocked_card(
        "REVIEW_X_correctness",
        "quality_review",
        review_target_task_id="PARENT_TASK",
        review_target_request_id="req-parent",
        lens="correctness",
    )
    before = copy.deepcopy(card)
    harness["card"] = card

    reply = core.retry_terminal_task("REVIEW_X_correctness", _REQUEST, "launch_failed")

    assert reply["ok"] is False
    message = str(reply["stderr"])
    assert "aiworkhub_quality_reviewer_launch" in message
    assert "terminal_retry_reviewer_card_requires_reviewer_launch" in message
    assert "parent_task=PARENT_TASK" in message
    assert "parent_request=req-parent" in message
    assert "lens=correctness" in message
    # Nothing was requeued or even attempted.
    assert card == before
    assert harness["mutations"] == []


def test_the_refusal_names_the_tool_even_when_the_card_records_no_parent_or_lens(harness) -> None:
    card = _blocked_card("REVIEW_BARE", "quality_review")
    before = copy.deepcopy(card)
    harness["card"] = card

    reply = core.retry_terminal_task("REVIEW_BARE", _REQUEST, "launch_failed")

    assert reply["ok"] is False
    assert "aiworkhub_quality_reviewer_launch" in str(reply["stderr"])
    assert "parent_task=" not in str(reply["stderr"])
    assert card == before
    assert harness["mutations"] == []


def test_an_automatic_retry_of_a_reviewer_card_is_refused_too(harness) -> None:
    harness["card"] = _blocked_card("REVIEW_AUTO", "quality_review")

    reply = core.retry_terminal_task("REVIEW_AUTO", _REQUEST, "launch_failed", automatic=True)

    assert reply["ok"] is False
    assert "aiworkhub_quality_reviewer_launch" in str(reply["stderr"])
    assert harness["mutations"] == []


def test_a_normal_blocked_card_still_proceeds_past_the_refusal(harness) -> None:
    harness["card"] = _blocked_card("NORMAL_CARD", "aiworkhub")

    reply = core.retry_terminal_task("NORMAL_CARD", _REQUEST, "launch_failed")

    # Reached the write gate (the first state-changing step), which the harness
    # answers with a sentinel: the card was not refused as a reviewer card.
    assert reply["stderr"] == _GATE_SENTINEL
    assert harness["mutations"] == ["write_gate"]


def test_the_launcher_own_auth_relaunch_requeue_is_not_refused(harness) -> None:
    harness["card"] = _blocked_card("REVIEW_AUTH", "quality_review")

    reply = core.retry_terminal_task(
        "REVIEW_AUTH",
        _REQUEST,
        "launch_failed",
        reason="reviewer_auth_relaunch:401 unauthorized",
        topic="quality_review",
    )

    assert reply["stderr"] == _GATE_SENTINEL
    assert harness["mutations"] == ["write_gate"]
