"""NF-2026-02449: launch preflight refuses ``dependency_not_done:<id>``.

A card whose ``depends_on`` predecessor is not ACCEPTED must be refused in
``ProcessManager._preflight_card`` -- before any claim, workspace or provider
spend -- using the one predicate in ``core`` (no second predicate). The card
stays pending so the dependency autolaunch reconcile can launch it later.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, launch_dependency_gate, process_launcher, task_engine  # noqa: E402

RUNNER = "runner_x"
TOPIC = "topic_x"


def _card(task_id: str, **extra: Any) -> dict[str, Any]:
    card: dict[str, Any] = {
        "task_id": task_id,
        "runner": RUNNER,
        "topic": TOPIC,
        "status": "pending",
        "worker_status": "unclaimed",
        "allowed_writes": [f"out/{task_id}.txt"],
    }
    card.update(extra)
    return card


class _Store:
    """Injectable ``show_task`` that records every lookup."""

    def __init__(self, cards: dict[str, dict[str, Any]]) -> None:
        self.cards = cards
        self.calls: list[str] = []

    def __call__(self, task_id: str) -> dict[str, Any]:
        self.calls.append(task_id)
        card = self.cards.get(task_id)
        if card is None:
            return {"ok": False, "returncode": 1, "stdout": "", "stderr": "not_found"}
        return {"ok": True, "returncode": 0, "stdout": json.dumps(card), "stderr": ""}


class _GateReached(Exception):
    pass


@pytest.fixture
def downstream(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stub the first step AFTER the gate; record whether it was reached."""
    reached: list[str] = []

    def fake_validate_scope(repo: Path, card: dict[str, Any]) -> None:
        reached.append(str(card.get("task_id")))
        raise _GateReached()

    monkeypatch.setattr(process_launcher, "_validate_scope", fake_validate_scope)
    return reached


def _manager(tmp_path: Path, store: _Store) -> process_launcher.ProcessManager:
    return process_launcher.ProcessManager(
        repo=tmp_path,
        process_dir=tmp_path / "proc",
        show_task=store,
        isolation_enabled=False,
    )


def _accept(monkeypatch: pytest.MonkeyPatch, card: dict[str, Any]) -> None:
    card["status"] = "finished"
    card["worker_status"] = "done"
    card["accept_evidence"] = {"accepted_outcome_receipt": {"request_id": "req-a"}}
    monkeypatch.setattr(
        task_engine,
        "_validate_accepted_outcome_receipt",
        # NF-2026-02569: dependency readiness passes require_canonical_bytes=False.
        lambda root, dep, dep_id, request_id, receipt, **_kw: ({"ok": True}, ""),
    )


@pytest.mark.parametrize(
    ("a_state", "sub_check"),
    [
        ({"status": "pending", "worker_status": "unclaimed"}, "dependency_not_finished:pending"),
        (
            {"status": "processing", "worker_status": "claimed"},
            "dependency_not_finished:processing",
        ),
        # Finished lifecycle projection alone is NOT acceptance authority.
        ({"status": "finished", "worker_status": "done"}, "accepted_outcome_receipt_missing"),
    ],
)
def test_unaccepted_dependency_is_refused_before_anything_else(
    tmp_path: Path, downstream: list[str], a_state: dict[str, str], sub_check: str
) -> None:
    a = _card("A", **a_state)
    b = _card("B", depends_on=["A"])
    store = _Store({"A": a, "B": b})
    mgr = _manager(tmp_path, store)

    with pytest.raises(process_launcher.LaunchRejected) as excinfo:
        mgr._preflight_card("B", RUNNER, TOPIC, "adapter_x")

    # The refusal token stays exact (NF-2026-02569); NF-2026-02550 names the
    # failing sub-check beside it.
    assert str(excinfo.value) == "dependency_not_done:A"
    assert excinfo.value.diagnostic == {
        "dependency_id": "A",
        "dependency_refusal_reason": sub_check,
    }
    assert downstream == []  # nothing after the gate ran
    assert b["status"] == "pending" and b["worker_status"] == "unclaimed"
    assert not (tmp_path / "proc").exists()  # no process dir / event / workspace


def test_first_unaccepted_dependency_id_is_named(
    tmp_path: Path, downstream: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _card("A")
    _accept(monkeypatch, a)
    c = _card("C")
    b = _card("B", depends_on=["A", "C"])
    mgr = _manager(tmp_path, _Store({"A": a, "B": b, "C": c}))

    with pytest.raises(process_launcher.LaunchRejected) as excinfo:
        mgr._preflight_card("B", RUNNER, TOPIC, "adapter_x")

    assert str(excinfo.value) == "dependency_not_done:C"
    assert excinfo.value.diagnostic["dependency_refusal_reason"] == (
        "dependency_not_finished:pending"
    )
    assert downstream == []


def test_dependency_archived_after_its_accept_stays_accepted_nf02580(
    tmp_path: Path, downstream: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """NF-2026-02580: archiving an accepted card (NF closure) must not block its dependents."""
    a = _card("A")
    _accept(monkeypatch, a)
    a["archived_at"] = "2026-12-09T00:00:00+00:00"
    b = _card("B", depends_on=["A"])
    mgr = _manager(tmp_path, _Store({"A": a, "B": b}))

    with pytest.raises(_GateReached):
        mgr._preflight_card("B", RUNNER, TOPIC, "adapter_x")
    assert downstream == ["B"]

    # Archived WITHOUT an accept stays refused by its lifecycle state.
    del a["accept_evidence"]
    with pytest.raises(process_launcher.LaunchRejected) as excinfo:
        mgr._preflight_card("B", RUNNER, TOPIC, "adapter_x")
    assert excinfo.value.diagnostic["dependency_refusal_reason"] == (
        "dependency_not_finished:archived"
    )


def test_gate_reuses_core_predicate_for_the_failing_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _card("A")
    b = _card("B", depends_on=["A"])
    assert launch_dependency_gate.first_unaccepted(b, {"A": a}.get, repo=tmp_path) == "A"
    assert core._card_dependencies_have_accepted_outcomes(b, {"A": a}) is False
    _accept(monkeypatch, a)
    assert launch_dependency_gate.first_unaccepted(b, {"A": a}.get, repo=tmp_path) is None
    assert core._card_dependencies_have_accepted_outcomes(b, {"A": a}) is True
    # Malformed / blank entries fail closed under a named placeholder.
    assert launch_dependency_gate.first_unaccepted(
        {"depends_on": "A"}, {}.get, repo=tmp_path
    ) == (launch_dependency_gate.MALFORMED_DEPENDS_ON)
    assert launch_dependency_gate.first_unaccepted(
        {"depends_on": [" "]}, {}.get, repo=tmp_path
    ) == (launch_dependency_gate.BLANK_DEPENDENCY_ID)


def test_accepted_dependency_passes_the_gate(
    tmp_path: Path, downstream: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _card("A")
    _accept(monkeypatch, a)
    b = _card("B", depends_on=["A"])
    mgr = _manager(tmp_path, _Store({"A": a, "B": b}))

    with pytest.raises(_GateReached):
        mgr._preflight_card("B", RUNNER, TOPIC, "adapter_x")

    assert downstream == ["B"]


@pytest.mark.parametrize("extra", [{}, {"depends_on": []}, {"depends_on": None}])
def test_card_without_depends_on_is_unaffected(
    tmp_path: Path, downstream: list[str], extra: dict[str, Any]
) -> None:
    b = _card("B", **extra)
    store = _Store({"B": b})
    mgr = _manager(tmp_path, store)

    with pytest.raises(_GateReached):
        mgr._preflight_card("B", RUNNER, TOPIC, "adapter_x")

    assert downstream == ["B"]
    assert store.calls == ["B"]  # no dependency lookups at all


def test_launch_entry_blocks_with_named_reason_and_never_spawns(
    tmp_path: Path, downstream: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(process_launcher, "launch_gates_open", lambda: True)
    monkeypatch.setattr(process_launcher, "_validate_adapter_identity", lambda *a, **k: None)
    a = _card("A", status="processing", worker_status="claimed")
    b = _card("B", depends_on=["A"])
    mgr = _manager(tmp_path, _Store({"A": a, "B": b}))

    def no_spawn(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("provider process must not be spawned")

    monkeypatch.setattr(mgr, "_popen", no_spawn, raising=False)

    result = mgr._launch_direct_for_tests(
        task_id="B", runner=RUNNER, topic=TOPIC, adapter_id="adapter_x"
    )

    assert result["ok"] is False
    assert result["state"] == "blocked"
    assert result["blocked_reason"] == "dependency_not_done:A"
    assert result["diagnostic"]["dependency_refusal_reason"] == (
        "dependency_not_finished:processing"
    )
    assert downstream == []
    assert b["status"] == "pending"


def test_unreadable_dependency_is_refused_even_when_core_would_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The gate never asks the predicate to fall back to some store for an id it
    # could not read through the launching repo's lookup: it refuses it by name.
    monkeypatch.setattr(task_engine, "dependency_acceptance_refusal", lambda *a, **k: "")
    b = _card("B", depends_on=["GHOST"])

    assert launch_dependency_gate.first_unaccepted(b, lambda _id: {}, repo=tmp_path) == "GHOST"
    with pytest.raises(RuntimeError, match="^dependency_not_done:GHOST$") as excinfo:
        launch_dependency_gate.refuse_unaccepted_dependency(
            b, _Store({"B": b}), RuntimeError, repo=tmp_path
        )
    assert getattr(excinfo.value, "diagnostic") == {
        "dependency_id": "GHOST",
        "dependency_refusal_reason": "dependency_unreadable",
    }
