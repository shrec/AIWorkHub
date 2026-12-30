"""NF-2026-03309: a real merge conflict is returned to its worker automatically."""

from __future__ import annotations

import contextvars
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    launch_replay_guard,
    process_launcher,
    process_launcher_accept_review,
    promotion_conflict_detail as pdetail,
    promotion_conflict_return,
    task_store,
    validation_auto_rework as auto,
)

_TASK = "TASK_CONFLICT"
_REQ = "req-conflict-0001"
_H1, _H2, _H3, _H4 = ("1" * 64, "2" * 64, "3" * 64, "4" * 64)
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli", "model": "claude-opus-5-5"}
_CARD = {"task_id": _TASK, "runner": "claude", "topic": "t"}
_HASHES = {"src/x.py": "h1"}


def _err(path: str = "src/x.py", observed: str = _H2, code: str = "promotion_merge_conflict") -> str:
    middle = ":conflicts=1" if code == "promotion_merge_conflict" else ""
    return f"{code}:{path}{middle}" + pdetail.conflict_detail(_H1, observed, _H3)


def _evidence(**extra: Any) -> dict[str, Any]:
    return {"request_id": _REQ, "changed_path_hashes": dict(_HASHES), **extra}


@pytest.fixture(autouse=True)
def seams(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"history": [], "counted": [], "in_flight": False, "events": [], "wakes": [],
                             "declines": [], "card": None}

    monkeypatch.setattr(auto, "_reject_history", lambda repo, task_id: list(state["history"]))
    monkeypatch.setattr(
        launch_replay_guard, "counted_candidate_code_rejects", lambda events, identity: list(state["counted"])
    )
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: state["card"] or dict(_CARD))
    monkeypatch.setattr(auto, "_manager_accept_in_flight", lambda repo, rid, tid: state["in_flight"])
    monkeypatch.setattr(auto, "_record_event", lambda repo, tid, payload: state["events"].append(payload))
    monkeypatch.setattr(auto, "_wake_manager", lambda repo, tid, rid: state["wakes"].append(rid) or True)
    monkeypatch.setattr(auto, "record_decline", lambda repo, tid, rid, why: state["declines"].append((rid, why)))
    monkeypatch.setattr(
        auto, "_reject_pinned",
        lambda manager, task_id, reason, request_id: manager.reject_review(
            task_id, reason, to="pending", predecessor_request_id=request_id),
    )
    monkeypatch.setattr(process_launcher, "launch_gates_open", lambda: True)

    def no_triage(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("base triage must not run for a promotion conflict")

    monkeypatch.setattr(auto, "_base_triage", no_triage)
    return state


class _Manager:
    def __init__(self, tmp: Path, *, identity: bool = True) -> None:
        self.repo = tmp
        self.rejects: list[tuple] = []
        self.pins: list[str | None] = []
        self.launches: list[dict] = []
        self.identity = identity

    def reject_review(self, task_id: str, reason: str, *, to: str = "pending",
                      predecessor_request_id: str | None = None) -> dict:
        self.rejects.append((task_id, reason, to))
        self.pins.append(predecessor_request_id)
        return {"ok": True}

    def launch(self, **kwargs: Any) -> dict:
        self.launches.append(kwargs)
        return {"ok": True, "request_id": "req-next"}

    def _request_events(self, request_id: str) -> list[dict]:
        if not self.identity:
            return [{"task_id": _TASK, "runner": "claude", "topic": "t"}]
        return [
            {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli",
             "model": "claude-opus-5-5"},
            {"task_id": _TASK, "request_id": request_id},  # a later bookkeeping row
        ]


def _plan(tmp: Path, error: str, **kwargs: Any) -> dict[str, Any]:
    metadata = {**_METADATA, **kwargs}
    return auto.plan(tmp, metadata, "promotion_conflict", error, _evidence())


def _conflict_card(seams: dict, plan_keys: dict, substatus: str = "promotion_conflict") -> dict[str, Any]:
    card = {**_CARD, "worker_status": "review", "terminal_substatus": substatus,
            "terminal_review": {"request_id": _REQ, "evidence": {**_evidence(), **plan_keys}}}
    seams["card"] = card
    return card


# --- finalization entry -------------------------------------------------------


def test_a_content_conflict_is_planned_as_an_auto_return_naming_its_files(tmp_path: Path) -> None:
    keys = _plan(tmp_path, _err())
    record = keys["validation_auto_rework"]
    assert (record["decision"], record["terminal_state"]) == ("auto_return", "promotion_conflict")
    assert record["conflicting_paths"] == ["src/x.py"]
    assert (record["adapter_id"], record["model"]) == ("claude_cli", "claude-opus-5-5")
    assert keys["manager_callback_deferred"] == {"reason": "validation_auto_rework"}
    reason = record["reason"]
    assert reason.startswith(f"validation_auto_rework signature={record['signature']} auto_return=1")
    assert "src/x.py" in reason and "conflict notice in your worker prompt" in reason
    assert auto.auto_return_signatures([{"reason": reason}]) == [record["signature"]]


def test_the_finalizer_return_rejects_pinned_relaunches_and_runs_no_base_triage(
    tmp_path: Path, seams: dict
) -> None:
    _conflict_card(seams, _plan(tmp_path, _err()))
    manager = _Manager(tmp_path)
    event = {"state": "promotion_conflict", "task_id": _TASK, "request_id": _REQ, "runner": "claude", "topic": "t"}
    receipt = auto.after_finalize(manager, event)
    plan = seams["card"]["terminal_review"]["evidence"]["validation_auto_rework"]
    assert receipt is not None and receipt["state"] == "relaunched"
    assert receipt["conflicting_paths"] == ["src/x.py"]
    assert manager.rejects == [(_TASK, plan["reason"], "pending")] and manager.pins == [_REQ]
    assert manager.launches == [{"task_id": _TASK, "runner": "claude", "topic": "t",
                                 "adapter_id": "claude_cli", "model": "claude-opus-5-5"}]
    assert "base_triage" not in receipt and "failing_commands" not in receipt
    assert seams["wakes"] == []


def test_a_manager_accept_in_flight_still_wins_over_the_finalizer_return(tmp_path: Path, seams: dict) -> None:
    _conflict_card(seams, _plan(tmp_path, _err()))
    seams["in_flight"] = True
    manager = _Manager(tmp_path)
    event = {"state": "promotion_conflict", "task_id": _TASK, "request_id": _REQ, "runner": "claude", "topic": "t"}
    receipt = auto.after_finalize(manager, event)
    assert receipt is not None and receipt["state"] == auto.DEFERRED_MANAGER_ACCEPT_IN_FLIGHT
    assert manager.rejects == [] and manager.launches == []


@pytest.mark.parametrize(
    "error",
    [
        _err(code="parent_changed_since_launch"),
        _err(code="promotion_scope_violation"),
        _err(code="promotion_canonical_dirty_at_seed"),
        "promotion_merge_changed_since_validation",
        "promotion_merge_conflict:src/x.py:conflicts=1",  # no parsable hash tail
        "",
    ],
)
def test_refusals_the_worker_cannot_fix_stay_with_the_manager(tmp_path: Path, error: str) -> None:
    keys = _plan(tmp_path, error)
    record = keys["validation_auto_rework"]
    assert (record["decision"], record["cause"]) == ("manager", "environmental")
    assert "manager_callback_deferred" not in keys
    assert record["cause"] in auto.RELAUNCH_REASONS


def test_the_decision_edge_is_the_prefix_plus_a_parsed_path(tmp_path: Path) -> None:
    # promotion_merge_parent_changed names its path in the same tail: returned.
    record = _plan(tmp_path, _err(code="promotion_merge_parent_changed"))["validation_auto_rework"]
    assert record["decision"] == "auto_return"


def test_caps_repeat_signature_and_identity_hold_the_card_in_review(
    tmp_path: Path, seams: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _plan(tmp_path, _err())["validation_auto_rework"]
    seams["history"].append({"reason": first["reason"]})
    # the same conflict against the same canonical digest is a repeat
    repeat = _plan(tmp_path, _err())["validation_auto_rework"]
    assert (repeat["decision"], repeat["cause"], repeat["prior_auto_returns"]) == ("manager", "repeat_signature", 1)
    # canonical that moved again is a new conflict
    moved = _plan(tmp_path, _err(observed=_H4))["validation_auto_rework"]
    assert moved["decision"] == "auto_return" and moved["signature"] != first["signature"]
    assert "auto_return=2" in moved["reason"].splitlines()[0]
    # another path against the same digest is a new signature too
    assert _plan(tmp_path, _err(path="src/y.py"))["validation_auto_rework"]["signature"] != first["signature"]
    # no launch identity: no adapter holds the card, an empty model is the adapter's own default
    held = _plan(tmp_path, _err(observed=_H4), adapter_id="")["validation_auto_rework"]
    assert (held["decision"], held["cause"]) == ("manager", "launch_identity_missing")
    assert _plan(tmp_path, _err(observed=_H4), model="")["validation_auto_rework"]["decision"] == "auto_return"
    # reject depth cap
    seams["counted"] = ["r"] * (launch_replay_guard.REJECT_DEPTH_CAP - 1)
    capped = _plan(tmp_path, _err(observed=_H4))["validation_auto_rework"]
    assert (capped["decision"], capped["cause"]) == ("manager", "rework_depth_cap")
    seams["counted"] = []
    # MAX_AUTO_RETURNS
    seams["history"] = [
        {"reason": f"validation_auto_rework signature={index:064x} auto_return={index + 1}"}
        for index in range(auto.MAX_AUTO_RETURNS)
    ]
    cap = _plan(tmp_path, _err(observed=_H4))["validation_auto_rework"]
    assert (cap["decision"], cap["cause"]) == ("manager", "auto_return_cap")
    # no progress: the candidate bytes equal the predecessor's
    seams["history"] = []
    seams["card"] = {**_CARD, "rework_predecessor": {"changed_path_hashes": dict(_HASHES)}}
    stuck = _plan(tmp_path, _err())["validation_auto_rework"]
    assert (stuck["decision"], stuck["cause"]) == ("manager", "no_progress")


def test_a_failed_pinned_reject_wakes_the_manager_for_a_conflict_card(tmp_path: Path, seams: dict) -> None:
    _conflict_card(seams, _plan(tmp_path, _err()))

    class Refusing(_Manager):
        def reject_review(self, *args: Any, **kwargs: Any) -> dict:
            return {"ok": False, "error": "write_gate_closed"}

    manager = Refusing(tmp_path)
    event = {"state": "promotion_conflict", "task_id": _TASK, "request_id": _REQ, "runner": "claude", "topic": "t"}
    receipt = auto.after_finalize(manager, event)
    assert receipt is not None and receipt["state"] == "reject_failed"
    assert seams["wakes"] == [_REQ] and manager.launches == []


def test_the_wake_of_a_conflict_review_names_its_own_substatus(
    monkeypatch: pytest.MonkeyPatch, seams: dict
) -> None:
    monkeypatch.undo()  # the real _wake_manager, nothing else patched
    card = {**_CARD, "worker_status": "review", "terminal_substatus": "promotion_conflict",
            "terminal_review": {"evidence": {"request_id": _REQ}}}
    enqueued: list[tuple] = []
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: card)
    monkeypatch.setattr(auto, "_enqueue_wake", lambda *args: enqueued.append(args) or True)
    assert auto._wake_manager(Path("."), _TASK, _REQ) is True
    assert [args[3:] for args in enqueued] == [("promotion_conflict", _REQ)]


def test_the_planned_return_marker_remembers_the_conflict_state(tmp_path: Path) -> None:
    _plan(tmp_path, _err())
    marker = json.loads(auto.planned_return_path(tmp_path, _TASK).read_text(encoding="utf-8"))
    assert marker["state"] == "promotion_conflict" and marker["request_id"] == _REQ


# --- accept entry ------------------------------------------------------------


def _refusal(error: str) -> dict[str, Any]:
    return {"ok": False, "error": error, "error_class": "promotion_conflict", "request_id": _REQ, "task_id": _TASK,
            **pdetail.conflict_entries([error])}


def _review_ready_card(seams: dict, request_id: str = _REQ) -> None:
    seams["card"] = {**_CARD, "worker_status": "review", "terminal_substatus": "review_ready",
                     "terminal_review": {"request_id": request_id, "evidence": _evidence(request_id=request_id)}}


def test_a_refused_accept_is_returned_once_it_is_over_even_inside_its_own_job(tmp_path: Path, seams: dict) -> None:
    _review_ready_card(seams)
    seams["in_flight"] = True  # the detached job of THIS accept is still unfinished
    manager = _Manager(tmp_path)
    outcome = auto.return_after_accept_conflict(manager, _REQ, _TASK, _refusal(_err()))
    assert outcome is not None and outcome["state"] == "relaunched"
    assert outcome["conflicting_paths"] == ["src/x.py"] and outcome["auto_return"] == 1
    [(task_id, reason, to)] = manager.rejects
    assert (task_id, to, manager.pins) == (_TASK, "pending", [_REQ]) and "src/x.py" in reason
    assert manager.launches == [{"task_id": _TASK, "runner": "claude", "topic": "t",
                                 "adapter_id": "claude_cli", "model": "claude-opus-5-5"}]
    assert [event["state"] for event in seams["events"]] == ["relaunched"]


@pytest.mark.parametrize("error", [_err(code="parent_changed_since_launch"), "promotion_merge_changed_since_validation"])
def test_an_accept_refusal_that_is_not_a_content_conflict_is_only_declined(
    tmp_path: Path, seams: dict, error: str
) -> None:
    _review_ready_card(seams)
    manager = _Manager(tmp_path)
    assert auto.return_after_accept_conflict(manager, _REQ, _TASK, _refusal(error)) is None
    assert manager.rejects == [] and manager.launches == []
    assert seams["declines"] == [(_REQ, "environmental")]


def test_an_accept_return_holds_for_a_repeat_and_for_a_missing_identity(tmp_path: Path, seams: dict) -> None:
    _review_ready_card(seams)
    manager = _Manager(tmp_path)
    seams["history"].append({"reason": auto.conflict_reason(auto.conflict_signature(
        pdetail.conflict_entries([_err()])["promotion_conflicts"]), 1, ["src/x.py"])[0]})
    assert auto.return_after_accept_conflict(manager, _REQ, _TASK, _refusal(_err())) is None
    assert seams["declines"] == [(_REQ, "repeat_signature")]
    blind = _Manager(tmp_path, identity=False)
    assert auto.return_after_accept_conflict(blind, _REQ, _TASK, _refusal(_err(observed=_H4))) is None
    assert seams["declines"][-1] == (_REQ, "launch_identity_missing")
    assert manager.rejects == [] and blind.rejects == []


def test_an_accept_return_never_touches_a_card_that_left_this_request(tmp_path: Path, seams: dict) -> None:
    _review_ready_card(seams, request_id="req-newer")
    manager = _Manager(tmp_path)
    assert auto.return_after_accept_conflict(manager, _REQ, _TASK, _refusal(_err())) is None
    assert manager.rejects == [] and seams["declines"] == []


# --- the accept hook -----------------------------------------------------------


def _wrapped(monkeypatch: pytest.MonkeyPatch, reply: dict) -> tuple[Any, list[tuple], contextvars.ContextVar]:
    calls: list[tuple] = []
    payload: contextvars.ContextVar = contextvars.ContextVar("hand", default=None)

    def accept(self: Any, request_id: str, task_id: str, **kwargs: Any) -> dict:
        return dict(reply)

    monkeypatch.setattr(
        auto, "return_after_accept_conflict",
        lambda manager, rid, tid, result: calls.append((rid, tid)) or {"state": "relaunched"},
    )
    return promotion_conflict_return.returns_conflict(accept, hand_promotion=payload), calls, payload


def test_the_accept_reply_stays_a_refusal_and_names_the_automatic_return(monkeypatch: pytest.MonkeyPatch) -> None:
    reply = _refusal(_err())
    wrapper, calls, _payload = _wrapped(monkeypatch, reply)
    result = wrapper(object(), _REQ, _TASK)
    assert calls == [(_REQ, _TASK)]
    assert result == {**reply, "automatic_return": {"state": "relaunched"}}
    assert result["ok"] is False and result["error"] == reply["error"]


def test_hand_promotion_manager_correction_and_other_replies_never_start_the_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply = _refusal(_err())
    wrapper, calls, payload = _wrapped(monkeypatch, reply)
    assert wrapper(object(), _REQ, _TASK, manager_correction={"patch": "x"}) == reply
    token = payload.set({"commit_sha": "abc", "reason": "by hand"})
    try:
        assert wrapper(object(), _REQ, _TASK) == reply
    finally:
        payload.reset(token)
    other, other_calls, _ = _wrapped(monkeypatch, {"ok": False, "error": "accept_in_progress"})
    assert other(object(), _REQ, _TASK) == {"ok": False, "error": "accept_in_progress"}
    assert calls == [] and other_calls == []


def test_a_return_that_raises_leaves_the_refusal_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    reply = _refusal(_err())
    wrapper, _calls, _payload = _wrapped(monkeypatch, reply)

    def boom(*args: Any) -> Any:
        raise OSError("store down")

    monkeypatch.setattr(auto, "return_after_accept_conflict", boom)
    assert wrapper(object(), _REQ, _TASK) == reply


def test_the_real_accept_review_is_the_wrapped_one() -> None:
    accept = process_launcher_accept_review.accept_review
    assert accept.__code__.co_filename.endswith("promotion_conflict_return.py")
    assert accept.__name__ == "accept_review"
