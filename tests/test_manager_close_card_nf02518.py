"""NF-2026-02518: aiworkhub_manager_close_card accepts a green card in one call.

The red-item fold (completion_inbox.close_card_red_items) is driven with packets
whose decision section is built by the real completion_inbox._packet_decision;
the tool is driven with the packet builder and the accept tool stubbed, so no
hub, worktree or git state is touched.
"""

from __future__ import annotations

import inspect
import re
import sys
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import pytest  # noqa: E402

from aiworkhub import completion_inbox, mcp_tool_metadata, server  # noqa: E402

_TOOL = "aiworkhub_manager_close_card"
_TASK = "needfix-NF-2026-99999"
_REQUEST = "req-nf02518"
_REVIEWER = "rev-nf02518"
_FINDING = {
    "id": "F1",
    "lenses": ["correctness"],
    "severity": "high",
    "summary": "off-by-one in the loop bound",
    "reviewer_request_id": _REVIEWER,
}
_FINDING_ID = "reviewer:correctness:F1"
_APPROVAL_BLOCKER = {
    "kind": "explicit_human_approval_missing",
    "error": "explicit_human_approval_missing",
}
_GREEN_ROW = {"declared_command": "python -m pytest -q tests/test_x.py", "returncode": 0}
_RECEIPT = {
    "ok": True,
    "schema_id": "aiworkhub.accept_review_receipt.v1",
    "status": "done",
    "promoted_paths": ["src/a.py", "tests/test_a.py"],
    "commit": {"state": "committed", "sha": "abc123", "paths": []},
    "needfix_closure": {"closed": ["NF-2026-99999"]},
}


def _packet(
    *,
    tier: str = "medium",
    canonical_status: str = "review",
    substatus: str = "review_ready",
    validation: Any = None,
    findings: tuple = (),
    dispositions: tuple = (),
    preview_blockers: tuple = (),
    evaluated: bool = True,
) -> dict[str, Any]:
    packet: dict[str, Any] = {
        "ok": True,
        "request_id": _REQUEST,
        "task_id": _TASK,
        "status": {
            "canonical_status": canonical_status,
            "terminal_substatus": substatus,
            "error": "",
        },
        "risk": {"effective_tier": tier},
        "gates": {"validation": [dict(_GREEN_ROW)] if validation is None else validation},
        "review": {"findings": [dict(row) for row in findings], "observations": []},
        "accept_preview": {
            "evaluated": evaluated,
            "blocked": bool(preview_blockers),
            "blockers": [dict(row) for row in preview_blockers],
        },
        "truncation": {"dropped_sections": [], "max_bytes": 1 << 20},
        "reject_depth": {"reject_count": 0, "reject_cap": 3},
    }
    preview = {
        "per_lens": [{"lens": "correctness", "request_id": _REVIEWER, "usable": True}],
        "finding_dispositions": [dict(row) for row in dispositions],
    }
    packet["decision"] = completion_inbox._packet_decision(packet, preview)
    return packet


def _fold(packet: Any, *, confirm_high_risk: bool = False) -> dict[str, Any]:
    return completion_inbox.close_card_red_items(
        packet, request_id=_REQUEST, task_id=_TASK, confirm_high_risk=confirm_high_risk
    )


def _kinds(fold: dict[str, Any]) -> list[str]:
    return [row["kind"] for row in fold["red"]]


# --------------------------------------------------------------------------- the pure fold


def test_green_packet_has_no_red_items() -> None:
    fold = _fold(_packet())
    assert fold["green"] is True
    assert fold["red"] == []
    assert fold["already_closed"] is False
    assert [call["tool"] for call in fold["next_calls"]] == [
        "aiworkhub_agent_accept_review",
        "aiworkhub_task_reject_review",
    ]


def test_undisposed_finding_is_red_with_its_prefilled_dispose_call() -> None:
    fold = _fold(_packet(findings=(_FINDING,)))
    assert fold["green"] is False
    assert fold["red"] == [
        {
            "id": _FINDING_ID,
            "kind": "undisposed_finding",
            "reason": "high correctness off-by-one in the loop bound",
        }
    ]
    dispose = fold["next_calls"][0]
    assert dispose["tool"] == "aiworkhub_manager_review_finding_dispose"
    assert dispose["arguments"]["finding_id"] == _FINDING_ID
    assert dispose["arguments"]["reviewer_request_id"] == _REVIEWER
    assert dispose["arguments"]["disposition"] == ""
    assert [call["tool"] for call in fold["next_calls"][1:]] == [
        "aiworkhub_agent_accept_review",
        "aiworkhub_task_reject_review",
    ]


def test_process_limit_observation_is_red_until_disposed() -> None:
    packet = _packet()
    packet["review"]["observations"] = [
        {"id": "O1", "lenses": ["security"], "disposition": "process_limit", "summary": "blind"}
    ]
    packet["decision"] = completion_inbox._packet_decision(packet, {})
    fold = _fold(packet)
    assert _kinds(fold) == ["undisposed_finding"]
    assert fold["red"][0]["id"] == "reviewer:security:O1"


def test_disposed_finding_is_not_red() -> None:
    fold = _fold(
        _packet(
            findings=(_FINDING,),
            dispositions=({"finding_id": _FINDING_ID, "reviewer_request_id": _REVIEWER},),
        )
    )
    assert fold["green"] is True, fold["red"]


def test_preview_blocker_and_unevaluated_preview_are_red() -> None:
    blocker = {"kind": "lens_pending", "error": "required lens security still running"}
    fold = _fold(_packet(preview_blockers=(blocker,)))
    assert fold["red"] == [
        {"id": "lens_pending", "kind": "preview_blocker", "reason": blocker["error"]}
    ]
    assert _kinds(_fold(_packet(evaluated=False))) == ["preview_unevaluated"]


@pytest.mark.parametrize(
    ("rows", "kind", "item_id"),
    [
        ([dict(_GREEN_ROW, returncode=1)], "validation_red", "validation:0"),
        ([dict(_GREEN_ROW, returncode=None)], "validation_red", "validation:0"),
        ([dict(_GREEN_ROW), dict(_GREEN_ROW, returncode=2)], "validation_red", "validation:1"),
        ([dict(_GREEN_ROW, returncode=True)], "validation_red", "validation:0"),
        ([], "validation_absent", "gates.validation"),
        ("not-a-list", "validation_unreadable", "gates.validation"),
    ],
)
def test_validation_row_that_is_not_green_is_red(rows: Any, kind: str, item_id: str) -> None:
    fold = _fold(_packet(validation=rows))
    assert [(row["id"], row["kind"]) for row in fold["red"]] == [(item_id, kind)]


def test_dropped_validation_section_is_red_not_absent() -> None:
    packet = _packet()
    packet["gates"]["validation"] = []
    packet["truncation"]["dropped_sections"] = ["validation"]
    assert _kinds(_fold(packet)) == ["validation_unreadable"]
    packet["truncation"] = {}
    assert _kinds(_fold(packet)) == ["validation_unreadable"]


@pytest.mark.parametrize("tier", ["high", "critical"])
def test_high_tier_needs_the_callers_confirmation_not_the_prefill(tier: str) -> None:
    packet = _packet(tier=tier, preview_blockers=(_APPROVAL_BLOCKER,))
    # The decision prefill offers confirm_high_risk=True; the fold never reads it.
    assert packet["decision"]["accept_call"]["arguments"]["confirm_high_risk"] is True
    fold = _fold(packet, confirm_high_risk=False)
    assert _kinds(fold) == ["high_risk_confirmation_missing"]
    assert _fold(packet, confirm_high_risk=True)["green"] is True


def test_live_approval_blocker_on_a_lower_tier_is_red_without_confirmation() -> None:
    packet = _packet(tier="medium", preview_blockers=(_APPROVAL_BLOCKER,))
    assert _kinds(_fold(packet)) == ["high_risk_confirmation_missing"]
    assert _fold(packet, confirm_high_risk=True)["green"] is True


@pytest.mark.parametrize("tier", ["", "bogus"])
def test_unknown_tier_is_red(tier: str) -> None:
    assert "tier_unknown" in _kinds(_fold(_packet(tier=tier), confirm_high_risk=True))


def test_card_that_is_not_review_ready_is_red() -> None:
    fold = _fold(_packet(substatus="validation_failed"))
    assert _kinds(fold) == ["not_review_ready"]


@pytest.mark.parametrize(
    ("packet", "kind"),
    [
        (None, "packet_unreadable"),
        ({"ok": False, "error": "card_unreadable"}, "packet_error"),
        ({"ok": True}, "decision_unreadable"),
    ],
)
def test_unreadable_packet_is_red(packet: Any, kind: str) -> None:
    fold = _fold(packet)
    assert fold["green"] is False
    assert _kinds(fold) == [kind]


def test_identity_mismatch_is_red() -> None:
    fold = completion_inbox.close_card_red_items(
        _packet(), request_id="other-request", task_id=_TASK, confirm_high_risk=False
    )
    assert "identity_mismatch" in _kinds(fold)


def test_compacted_dispose_calls_stay_red_for_every_finding() -> None:
    packet = _packet()
    packet["decision"]["dispose_calls"] = {
        "count": 3,
        "finding_ids": ["reviewer:correctness:A", "reviewer:correctness:B"],
        "omitted_finding_id_count": 0,
        "template": {"task_id": _TASK, "request_id": _REQUEST},
    }
    fold = _fold(packet)
    assert [row["id"] for row in fold["red"]] == [
        "reviewer:correctness:A",
        "reviewer:correctness:B",
        "decision.dispose_calls",
    ]
    assert fold["next_calls"][0]["compacted"]["count"] == 3
    packet["decision"]["dispose_calls"] = None
    assert _kinds(_fold(packet)) == ["decision_unreadable"]


@pytest.mark.parametrize("status", ["finished", "completed"])
def test_finished_card_is_handed_to_accept_not_folded(status: str) -> None:
    fold = _fold(_packet(canonical_status=status, substatus="accepted"))
    assert fold["already_closed"] is True
    assert fold["red"] == []


def test_done_is_not_a_finished_lifecycle_state() -> None:
    # core._lifecycle_state classifies; a bare "done" status is not finished there.
    fold = _fold(_packet(canonical_status="done", substatus="accepted"))
    assert fold["already_closed"] is False
    assert _kinds(fold) == ["not_review_ready"]


# --------------------------------------------------------------------------- the tool


class _Hub:
    """Records every stubbed call close_card makes."""

    def __init__(self, packet: Any, accept_reply: Any = None) -> None:
        self.packet = packet
        self.accept_reply = dict(_RECEIPT) if accept_reply is None else accept_reply
        self.packet_calls: list[tuple] = []
        self.accept_calls: list[dict[str, Any]] = []

    def review_packet_one(self, request_id: str, task_id: str, max_bytes: int) -> Any:
        self.packet_calls.append((request_id, task_id, max_bytes))
        if isinstance(self.packet, Exception):
            raise self.packet
        return self.packet

    def accept_review(self, **kwargs: Any) -> Any:
        self.accept_calls.append(kwargs)
        return self.accept_reply


@pytest.fixture
def hub(monkeypatch):
    def install(packet: Any, accept_reply: Any = None) -> _Hub:
        recorder = _Hub(packet, accept_reply)
        monkeypatch.setattr(server, "_review_packet_one", recorder.review_packet_one)
        monkeypatch.setattr(server, "aiworkhub_agent_accept_review", recorder.accept_review)
        return recorder

    return install


def _close(**kwargs: Any) -> dict[str, Any]:
    return server.aiworkhub_manager_close_card(**{"task_id": _TASK, "request_id": _REQUEST, **kwargs})


def test_signature_matches_the_contract() -> None:
    params = inspect.signature(server.aiworkhub_manager_close_card).parameters
    assert list(params) == [
        "task_id",
        "request_id",
        "confirm_high_risk",
        "no_new_lesson_reason",
        "lesson_candidate",
        "include_receipt",
    ]
    assert params["request_id"].default == ""
    assert params["confirm_high_risk"].default is False
    assert params["no_new_lesson_reason"].default == ""
    assert params["lesson_candidate"].default == ""
    assert params["include_receipt"].default is False


def test_green_card_is_accepted_by_one_call_with_a_compact_reply(hub) -> None:
    recorder = hub(_packet())
    reply = _close()
    assert reply == {
        "ok": True,
        "closed": True,
        "tool": _TOOL,
        "task_id": _TASK,
        "request_id": _REQUEST,
        "request_id_source": "caller",
        "status": "done",
        "promoted_path_count": 2,
        "commit_sha": "abc123",
        "needfix_closure": {"closed": ["NF-2026-99999"]},
    }
    assert len(recorder.packet_calls) == 1
    assert recorder.accept_calls == [
        {
            "request_id": _REQUEST,
            "task_id": _TASK,
            "confirm_high_risk": False,
            "lesson_candidate": None,
            "no_new_lesson_reason": None,
            "detail": "full",
        }
    ]


def test_include_receipt_adds_the_full_accept_receipt(hub) -> None:
    hub(_packet())
    reply = _close(include_receipt=True, no_new_lesson_reason="mechanical_change_only")
    assert reply["closed"] is True
    assert reply["receipt"] == _RECEIPT


def test_lesson_arguments_pass_through_to_accept(hub) -> None:
    recorder = hub(_packet())
    _close(lesson_candidate="always pin the ceiling", no_new_lesson_reason="")
    assert recorder.accept_calls[0]["lesson_candidate"] == "always pin the ceiling"
    assert recorder.accept_calls[0]["no_new_lesson_reason"] is None


def test_red_card_changes_nothing_and_returns_red_items_and_next_calls(hub) -> None:
    packet = _packet(findings=(_FINDING,), validation=[dict(_GREEN_ROW, returncode=1)])
    recorder = hub(packet)
    reply = _close()
    assert reply["closed"] is False
    assert recorder.accept_calls == []
    assert [row["kind"] for row in reply["red"]] == ["undisposed_finding", "validation_red"]
    assert all(set(row) == {"id", "kind", "reason"} for row in reply["red"])
    assert [call["tool"] for call in reply["next_calls"]] == [
        "aiworkhub_manager_review_finding_dispose",
        "aiworkhub_agent_accept_review",
        "aiworkhub_task_reject_review",
    ]
    assert "receipt" not in reply


@pytest.mark.parametrize("tier", ["high", "critical"])
def test_high_tier_is_not_accepted_without_the_callers_confirmation(hub, tier: str) -> None:
    recorder = hub(_packet(tier=tier, preview_blockers=(_APPROVAL_BLOCKER,)))
    reply = _close()
    assert reply["closed"] is False
    assert [row["kind"] for row in reply["red"]] == ["high_risk_confirmation_missing"]
    assert recorder.accept_calls == []
    reply = _close(confirm_high_risk=True)
    assert reply["closed"] is True
    assert recorder.accept_calls[-1]["confirm_high_risk"] is True


def test_accept_is_never_given_a_correction_or_a_disposition(hub) -> None:
    recorder = hub(_packet())
    _close(confirm_high_risk=False)
    assert set(recorder.accept_calls[0]) == {
        "request_id",
        "task_id",
        "confirm_high_risk",
        "lesson_candidate",
        "no_new_lesson_reason",
        "detail",
    }


def test_late_accept_refusal_is_returned_unchanged_as_not_closed(hub) -> None:
    refusal = {"ok": False, "error": "combined_tree_validation_failed"}
    recorder = hub(_packet(), accept_reply=refusal)
    reply = _close()
    assert reply["ok"] is False
    assert reply["closed"] is False
    assert reply["error"] == "combined_tree_validation_failed"
    assert reply["red"] == [
        {"id": _TOOL, "kind": "accept_refused", "reason": "combined_tree_validation_failed"}
    ]
    assert len(recorder.accept_calls) == 1


def _finished_reply(*, already: bool) -> dict[str, Any]:
    # The shape process_launcher_acceptance.finished_acceptance_result returns, as
    # aiworkhub_agent_accept_review folds it into its receipt.
    return {
        "ok": already,
        "already_accepted": already,
        "request_id": _REQUEST,
        "task_id": _TASK,
        "error": "" if already else "task_already_finished_by_other_request",
        "accepted_outcome_receipt": None,
        "needfix_closure": {"state": "closed"} if already else {"state": "not_attempted"},
        **({"status": "finished"} if already else {}),
    }


def test_already_accepted_request_returns_accepts_own_answer(hub) -> None:
    recorder = hub(
        _packet(canonical_status="finished", substatus="accepted"),
        accept_reply=_finished_reply(already=True),
    )
    reply = _close()
    assert reply["closed"] is True
    assert reply["already_accepted"] is True
    assert reply["needfix_closure"] == {"state": "closed"}
    assert reply["status"] == "finished"
    assert len(recorder.accept_calls) == 1


def test_card_finished_by_another_request_is_not_closed(hub) -> None:
    recorder = hub(
        _packet(canonical_status="finished", substatus="accepted"),
        accept_reply=_finished_reply(already=False),
    )
    reply = _close()
    assert reply["closed"] is False
    assert reply["error"] == "task_already_finished_by_other_request"
    assert len(recorder.accept_calls) == 1


@pytest.mark.parametrize("packet", [RuntimeError("store offline"), {"ok": False, "error": "card_unreadable"}])
def test_unreadable_packet_fails_closed(hub, packet: Any) -> None:
    recorder = hub(packet)
    reply = _close()
    assert reply["closed"] is False
    assert [row["kind"] for row in reply["red"]] == ["packet_error"]
    assert recorder.accept_calls == []


def test_missing_task_id_is_refused_before_any_read(hub) -> None:
    recorder = hub(_packet())
    reply = server.aiworkhub_manager_close_card(task_id="", request_id=_REQUEST)
    assert reply["closed"] is False
    assert reply["error"] == "task_id_required"
    assert recorder.packet_calls == [] and recorder.accept_calls == []


def test_happy_path_card_costs_at_most_six_hub_calls(hub, monkeypatch) -> None:
    recorder = hub(_packet())
    calls: list[str] = []

    def forbidden(name: str) -> Any:
        def call(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError(f"close_card fanned out to {name}")

        return call

    # close_card reads the packet once and accepts once; it never re-enters
    # another tool entry point (each would be one more hub round trip).
    for name in (
        "aiworkhub_review_packet",
        "aiworkhub_agent_accept_preview",
        "aiworkhub_manager_review_finding_dispose",
        "aiworkhub_task_reject_review",
    ):
        monkeypatch.setattr(server, name, forbidden(name))

    def stub(name: str) -> Any:
        def call(**_kwargs: Any) -> dict[str, Any]:
            calls.append(name)
            return {"ok": True}

        return call

    tools = {
        "aiworkhub_task_create": stub("aiworkhub_task_create"),
        "aiworkhub_agent_launch_task": stub("aiworkhub_agent_launch_task"),
        "aiworkhub_claude_callback_wait": stub("aiworkhub_claude_callback_wait"),
        "aiworkhub_claude_callback_ack": stub("aiworkhub_claude_callback_ack"),
    }

    def close_card(**kwargs: Any) -> dict[str, Any]:
        calls.append(_TOOL)
        return server.aiworkhub_manager_close_card(**kwargs)

    tools[_TOOL] = close_card
    tools["aiworkhub_task_create"](task_id=_TASK)
    tools["aiworkhub_agent_launch_task"](task_id=_TASK)
    tools["aiworkhub_claude_callback_wait"]()
    tools["aiworkhub_claude_callback_ack"]()
    reply = tools[_TOOL](task_id=_TASK, request_id=_REQUEST)
    assert reply["closed"] is True
    assert calls == [
        "aiworkhub_task_create",
        "aiworkhub_agent_launch_task",
        "aiworkhub_claude_callback_wait",
        "aiworkhub_claude_callback_ack",
        _TOOL,
    ]
    assert len(calls) <= 6
    # The one close_card call built one packet and ran one accept.
    assert len(recorder.packet_calls) == 1 and len(recorder.accept_calls) == 1
    # Every call of the chain is listed even on the lean manager profile.
    assert set(calls) <= mcp_tool_metadata.MANAGER_LEAN_LISTED


# --------------------------------------------------------------------------- listing


def test_close_card_is_listed_on_manager_and_manager_lean() -> None:
    assert mcp_tool_metadata.MCP_TOOL_PROFILES[_TOOL] == {"manager": "listed"}
    assert _TOOL in mcp_tool_metadata.MANAGER_LEAN_LISTED
    assert server.mcp_tool_listed(_TOOL, "manager") is True
    assert server.mcp_tool_listed(_TOOL, "manager_lean") is True
    assert mcp_tool_metadata.MANAGER_LISTED_CEILING == 121


def test_docstring_names_only_manager_listed_tools() -> None:
    doc = inspect.getdoc(server.aiworkhub_manager_close_card) or ""
    named = set(re.findall(r"\baiworkhub_[a-z0-9_]+\b", doc))
    assert named, "the docstring names the tools it folds"
    assert {name for name in named if not server.mcp_tool_listed(name, "manager")} == set()
    assert doc.startswith("COORDINATOR/WRITE-GATED:")
