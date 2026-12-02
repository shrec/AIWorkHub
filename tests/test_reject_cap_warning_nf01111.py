"""NF-2026-01111: warn the manager BEFORE the reject that continues a capped card.

The second reject on a card silently created ``<task_id>-c1`` through the
capped continuation.  The review packet's ``decision.reject_call`` now carries
``reject_depth`` {reject_count, reject_cap, last_before_continuation, note}
from the count ``aiworkhub_task_show`` reports, and a reject that lands at the
cap without ``relaunch`` names the continuation under ``continuation_next``.
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path
from typing import Any

import pytest

TESTS = Path(__file__).resolve().parent
SRC = TESTS.parent / "src"
for _path in (SRC, TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from aiworkhub import (  # noqa: E402
    completion_inbox,
    launch_replay_guard,
    manager_card_amend,
    server,
    task_store,
)

# The real tmp-repo reject flow (NF-2026-02368): its fixtures and helpers reused.
import test_reject_relaunch_cap_nf02368 as capped  # noqa: E402
from test_reject_relaunch_cap_nf02368 import (  # noqa: E402,F401
    launches,
    pin_sealed_delta,
    repo,
)

NOTE_CALL = "aiworkhub_task_supersede(task_id=T-1, continue_capped=true)"


def _card() -> dict[str, Any]:
    return {
        "task_id": "T-1",
        "runner": "claude_coding",
        "topic": "coding",
        "status": "review",
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {
                "request_identity": {"request_id": "R-1", "task_id": "T-1"},
                "changed_paths": ["src/aiworkhub/mod_0.py"],
                "quality_gate": {"passed": True, "quality_verdict": {}},
            },
        },
    }


def _preview() -> dict[str, Any]:
    return {
        "evaluated": True,
        "blocked": False,
        "blockers": [],
        # Present, so review_packet never asks the live CI.
        "base_ci": {"state": "unavailable", "reason": "stubbed", "warnings": []},
    }


def _packet(monkeypatch, fields: dict[str, Any]) -> dict[str, Any]:
    seen: list[dict[str, Any]] = []

    def fake_review_state_fields(card, *, repo, manager):
        seen.append(dict(card))
        return dict(fields)

    monkeypatch.setattr(manager_card_amend, "review_state_fields", fake_review_state_fields)
    monkeypatch.setattr(
        completion_inbox.core, "repo_root", lambda: Path("no_such_repo_root_nf01111")
    )
    packet = completion_inbox.review_packet(
        "R-1", card=_card(), task_id="T-1", accept_preview=_preview(), reviewer_reports=[]
    )
    # Read once, where the packet is built, from the card itself.
    assert [card["task_id"] for card in seen] == ["T-1"]
    return packet


def test_count_zero_of_two_is_not_last_before_continuation(monkeypatch):
    packet = _packet(monkeypatch, {"reject_count": 0, "reject_cap": 2})
    assert packet["decision"]["reject_call"]["reject_depth"] == {
        "reject_count": 0,
        "reject_cap": 2,
        "last_before_continuation": False,
        "note": "",
    }


def test_count_one_of_two_is_last_before_continuation_with_the_note(monkeypatch):
    packet = _packet(monkeypatch, {"reject_count": 1, "reject_cap": 2})
    depth = packet["decision"]["reject_call"]["reject_depth"]
    assert depth["reject_count"] == 1
    assert depth["reject_cap"] == 2
    assert depth["last_before_continuation"] is True
    assert NOTE_CALL in depth["note"]
    assert "successor" in depth["note"]
    assert "relaunch=true" in depth["note"]
    assert "\n" not in depth["note"]
    assert "reject_count_unavailable" not in depth


@pytest.mark.parametrize("count,expected", [(0, False), (1, True), (2, True)])
def test_last_before_continuation_is_count_plus_one_reaching_the_cap(
    monkeypatch, count, expected
):
    packet = _packet(monkeypatch, {"reject_count": count, "reject_cap": 2})
    depth = packet["decision"]["reject_call"]["reject_depth"]
    assert depth["last_before_continuation"] is expected


def test_unknown_count_is_none_with_a_cause_never_zero(monkeypatch):
    packet = _packet(
        monkeypatch,
        {"reject_count": None, "reject_cap": 2, "reject_count_unavailable": "OperationalError"},
    )
    depth = packet["decision"]["reject_call"]["reject_depth"]
    assert depth["reject_count"] is None
    assert depth["reject_cap"] == 2
    assert depth["last_before_continuation"] is None
    assert depth["reject_count_unavailable"] == "OperationalError"
    assert depth["note"] == ""


def test_a_raising_derivation_is_reported_unknown(monkeypatch):
    def explode(card, *, repo, manager):
        raise RuntimeError("store gone")

    monkeypatch.setattr(manager_card_amend, "review_state_fields", explode)
    packet = completion_inbox.review_packet(
        "R-1", card=_card(), task_id="T-1", accept_preview=_preview(), reviewer_reports=[]
    )
    depth = packet["decision"]["reject_call"]["reject_depth"]
    assert depth["reject_count"] is None
    assert depth["last_before_continuation"] is None
    assert depth["reject_count_unavailable"] == "RuntimeError"
    assert "store gone" not in str(packet)


def test_a_packet_without_the_section_is_unknown_not_zero():
    decision = completion_inbox._packet_decision({"request_id": "R-1", "task_id": "T-1"}, {})
    depth = decision["reject_call"]["reject_depth"]
    assert depth["reject_count"] is None
    assert depth["last_before_continuation"] is None
    assert depth["reject_count_unavailable"] == "reject_depth_not_in_packet"


def test_reject_depth_sits_beside_arguments_never_inside(monkeypatch):
    reject = _packet(monkeypatch, {"reject_count": 1, "reject_cap": 2})["decision"][
        "reject_call"
    ]
    assert set(reject) == {"tool", "arguments", "reject_depth"}
    assert reject["arguments"] == {
        "task_id": "T-1", "predecessor_request_id": "R-1", "reason": "",
    }
    params = inspect.signature(server.aiworkhub_task_reject_review).parameters
    assert set(reject["arguments"]) <= set(params)


# ---------------------------------------------------------------------------
# The real reject flow over a tmp repo: the count comes from the task store.
# ---------------------------------------------------------------------------


def test_packet_after_one_counted_reject_warns_of_the_last_reject(repo):
    capped._one_round_rejected(repo)

    packet = completion_inbox.review_packet(
        "b" * 32,
        card=capped._card(repo, capped.TASK_ID),
        task_id=capped.TASK_ID,
        accept_preview=_preview(),
        reviewer_reports=[],
    )

    depth = packet["decision"]["reject_call"]["reject_depth"]
    assert depth["reject_count"] == 1
    assert depth["reject_cap"] == launch_replay_guard.REJECT_DEPTH_CAP == 2
    assert depth["last_before_continuation"] is True
    assert capped.NEXT_ACTION in depth["note"]


def test_reject_at_the_cap_without_relaunch_names_the_continuation(repo, launches):
    capped._one_round_rejected(repo)

    reply = server.aiworkhub_task_reject_review(task_id=capped.TASK_ID, reason=capped.REASON)

    assert reply["ok"] is True, reply
    assert reply["continuation_next"] == {
        "reject_count": 2,
        "reject_cap": launch_replay_guard.REJECT_DEPTH_CAP,
        "next_action": capped.NEXT_ACTION,
    }
    # Only named: nothing launched, nothing continued.
    assert launches.calls == []
    assert "relaunch" not in reply
    assert task_store.get_task(repo, capped.SUCCESSOR_ID) is None


def test_reject_under_the_cap_carries_no_continuation(repo, launches):
    capped._to_review(repo, capped.TASK_ID, "a" * 32)

    reply = server.aiworkhub_task_reject_review(task_id=capped.TASK_ID, reason=capped.REASON)

    assert reply["ok"] is True, reply
    assert "continuation_next" not in reply


def test_relaunch_at_the_cap_keeps_continued_capped(repo, pin_sealed_delta, launches):
    capped._one_round_rejected(repo)

    reply = server.aiworkhub_task_reject_review(
        task_id=capped.TASK_ID, reason=capped.REASON, relaunch=True
    )

    assert reply["ok"] is True, reply
    assert reply["relaunch"]["continued_capped"]["successor_task_id"] == capped.SUCCESSOR_ID
    assert "continuation_next" not in reply
