"""NF-2026-02802: the manager sees whether a validation_failed candidate is reviewable.

The review packet and the task status carry ``reviewable_validation_failed``
(bool) and ``validation_failed_review_refusal`` (the named reason, ``""`` when
reviewable), both read from the ONE predicate
``review_orchestrator.validation_failed_review_refusal`` -- never recomputed.

These tests are platform independent: they build the card in memory and touch
neither native git nor a POSIX-only call.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_validation_failed_auto_reviewer_nf02539 as _nf02539  # noqa: E402

from aiworkhub import review_orchestrator, server, validation_auto_rework  # noqa: E402

_EV = _nf02539._EV
_mutate = _nf02539._mutate
_DROP = _nf02539._DROP


def _first_attempt_card() -> dict:
    """A first-attempt (non-rework) validation_failed card, every other gate green.

    The baseline shape: ``rework_predecessor`` is absent from the card and from
    its evidence, and the evidence carries a sealed ``changed_path_hashes``, a
    sealed ``rework_delta`` and a recorded ``manager`` validation_auto_rework
    decision. A first attempt lacking the sealed ``rework_delta`` or the
    recorded decision is a different shape, built by mutating this one, and is
    refused with a named reason (see the refusal rows below).
    """
    card = _nf02539._reviewable_card()
    assert "rework_predecessor" not in card
    assert "rework_predecessor" not in card["terminal_review"]["evidence"]
    return card


def test_first_attempt_candidate_is_reviewable_and_names_no_refusal() -> None:
    """Which condition refuses a first attempt today? None of the predicate's.

    Reproduced with this fixture (first attempt, quality gate, worker MCP gate
    and required outputs green, ``changed_path_hashes`` sealed): the predicate
    returns ``""``. No condition in ``validation_failed_review_refusal`` reads
    ``rework_predecessor``; the finalizer seals ``rework_delta`` for every
    delta-retaining terminal state including ``validation_failed``, and
    ``validation_auto_rework.plan`` records a decision for every
    ``validation_failed`` terminal (a failure inside it is recorded as
    ``manager``). A first attempt is therefore refused only through a gate that
    names itself, never for being a first attempt.
    """
    card = _first_attempt_card()
    assert review_orchestrator.validation_failed_review_refusal(card) == ""
    assert review_orchestrator.validation_failed_review_fields(card) == {
        "reviewable_validation_failed": True,
        "validation_failed_review_refusal": "",
    }


@pytest.mark.parametrize(
    "mutation, reason",
    [
        (_mutate((*_EV, "changed_path_hashes"), {}), "candidate_hashes_unsealed"),
        (_mutate((*_EV, "quality_gate", "passed"), False), "quality_gate_not_passed"),
        (_mutate((*_EV, "required_outputs"), []), "required_outputs_missing"),
        (
            _mutate((*_EV, "validation_auto_rework"),
                    {"decision": validation_auto_rework.DECISION_AUTO_RETURN}),
            "validation_auto_rework_scheduled",
        ),
        # A first attempt LACKING the sealed rework_delta / the recorded
        # validation_auto_rework decision is refused with a NAMED reason.
        (_mutate((*_EV, "rework_delta"), _DROP), "rework_delta_unsealed"),
        (
            _mutate((*_EV, "validation_auto_rework"), _DROP),
            "validation_auto_rework_unreadable",
        ),
    ],
)
def test_first_attempt_refusals_are_named_in_the_fields(mutation, reason: str) -> None:
    card = _first_attempt_card()
    mutation(card)
    assert review_orchestrator.validation_failed_review_fields(card) == {
        "reviewable_validation_failed": False,
        "validation_failed_review_refusal": reason,
    }
    assert review_orchestrator.validation_failed_review_refusal(card) == reason


def test_fields_are_absent_for_a_card_that_is_not_validation_failed() -> None:
    card = _first_attempt_card()
    card["terminal_substatus"] = "review_ready"
    assert review_orchestrator.validation_failed_review_fields(card) == {}
    assert review_orchestrator.validation_failed_review_fields(None) == {}
    assert review_orchestrator.validation_failed_review_fields("garbage") == {}


def test_server_surface_reads_the_one_predicate() -> None:
    good = _first_attempt_card()
    assert server._validation_failed_review_state(good) == (
        review_orchestrator.validation_failed_review_fields(good)
    )
    bad = _first_attempt_card()
    _mutate((*_EV, "quality_gate", "passed"), False)(bad)
    state = server._validation_failed_review_state(bad)
    assert state["reviewable_validation_failed"] is False
    assert state["validation_failed_review_refusal"] == "quality_gate_not_passed"
    assert server._validation_failed_review_state(None) == {}


_REQUEST_ID = "r-nf02802"


class _StubManager:
    """The slice of ``ProcessManager`` the two tool entries read, with a fixed card."""

    def __init__(self, card: dict) -> None:
        self._card = card

    def status(self, request_id: str) -> dict:
        return {
            "ok": True,
            "request_id": request_id,
            "task_card": self._card,
            "latest_event": {},
        }

    def accept_preview(self, request_id: str, task_id: str) -> dict:
        return {}


def _refused_card() -> dict:
    card = _first_attempt_card()
    _mutate((*_EV, "quality_gate", "passed"), False)(card)
    return card


_CARD_CASES = [
    pytest.param(_first_attempt_card, id="reviewable"),
    pytest.param(_refused_card, id="refused_quality_gate"),
]


def _expected_fields(card: dict) -> dict:
    """The one predicate's verdict for ``card``; the tool replies must equal it."""
    expected = review_orchestrator.validation_failed_review_fields(card)
    assert set(expected) == {"reviewable_validation_failed", "validation_failed_review_refusal"}
    return expected


@pytest.mark.parametrize("detail", ["brief", "summary", "evidence", "full"])
@pytest.mark.parametrize("make_card", _CARD_CASES)
def test_task_status_tool_carries_the_fields_at_every_detail(
    monkeypatch, make_card, detail: str
) -> None:
    card = make_card()
    manager = _StubManager(card)
    monkeypatch.setattr(server.process_launcher, "default_manager", lambda: manager)
    reply = server.aiworkhub_agent_task_status(request_id=_REQUEST_ID, detail=detail)
    expected = _expected_fields(card)
    assert reply["reviewable_validation_failed"] is expected["reviewable_validation_failed"]
    assert reply["validation_failed_review_refusal"] == expected["validation_failed_review_refusal"]
    if make_card is _refused_card:
        assert reply["reviewable_validation_failed"] is False
        assert reply["validation_failed_review_refusal"] == "quality_gate_not_passed"
    else:
        assert reply["reviewable_validation_failed"] is True
        assert reply["validation_failed_review_refusal"] == ""


@pytest.mark.parametrize("make_card", _CARD_CASES)
def test_review_packet_tool_carries_the_fields(monkeypatch, tmp_path, make_card) -> None:
    card = make_card()
    manager = _StubManager(card)
    monkeypatch.setattr(server.process_launcher, "default_manager", lambda: manager)
    monkeypatch.setattr(
        server.completion_inbox,
        "review_packet",
        lambda request_id, **_kwargs: {"ok": True, "request_id": request_id},
    )
    monkeypatch.setattr(server.core, "repo_root", lambda: tmp_path)
    # A caller-supplied task_id reads the stored card, never manager.status.
    monkeypatch.setattr(
        server.host_validation_stage, "review_packet_card", lambda *_args, **_kw: card
    )
    monkeypatch.setattr(
        server.host_validation_stage, "review_packet_section", lambda *_args, **_kw: None
    )
    reply = server.aiworkhub_review_packet(
        request_id=_REQUEST_ID, task_id="TARGET", detail="full"
    )
    expected = _expected_fields(card)
    assert reply["ok"] is True
    assert reply["reviewable_validation_failed"] is expected["reviewable_validation_failed"]
    assert reply["validation_failed_review_refusal"] == expected["validation_failed_review_refusal"]
    if make_card is _refused_card:
        assert reply["validation_failed_review_refusal"] == "quality_gate_not_passed"
    else:
        assert reply["validation_failed_review_refusal"] == ""
