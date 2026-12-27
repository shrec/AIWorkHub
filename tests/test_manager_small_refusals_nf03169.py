"""NF-2026-03169: four small manager refusals, each fixed at its shared entry.

1. ``aiworkhub_agent_accept_review`` reads an empty ``manager_correction`` /
   ``hand_promotion`` object as "none"; a non-empty one is passed on untouched.
2. A card that never ran (its rejection_disposition / rework_predecessor carry
   an empty ``request_id``) has no launch history, so its objective can be
   amended; a card whose records name a request stays protected.
3. The callback wait survives one write lease timeout in seed, acknowledge and
   claim, and acknowledges the batch exactly once.
4. The claimed lease is at least one shared 900 s constant in both modules.
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    core,
    db_writer,
    manager_callback_wait,
    manager_card_amend,
    manager_loop_wake,
)

SESSION = "nf03169-session"
PROVIDER = "claude"


# --- (1) empty accept objects -------------------------------------------------


def _drive_accept(monkeypatch: pytest.MonkeyPatch, **objects: Any) -> tuple[dict, list]:
    """Call the real tool body (detached branch) and capture what it forwards."""
    from aiworkhub import accept_job, host_job, process_launcher, server

    gate_seen: list = []
    captured: dict[str, Any] = {}

    def _gate(task_id, request_id, manager_correction=None):
        gate_seen.append(manager_correction)
        return None

    def _detached(root, manager, call, **_kwargs):
        captured.update(call)
        return {"ok": True, "state": "started"}

    monkeypatch.setattr(host_job, "gate_refusal", _gate)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: object())
    monkeypatch.setattr(accept_job, "detached_accept", _detached)
    tool = inspect.unwrap(server.aiworkhub_agent_accept_review)
    result = tool("a" * 32, "TASK_NF03169", detach=True, **objects)
    assert result == {"ok": True, "state": "started"}
    return captured, gate_seen


def test_empty_objects_behave_like_no_objects(monkeypatch: pytest.MonkeyPatch) -> None:
    plain, plain_gate = _drive_accept(monkeypatch)
    empty, empty_gate = _drive_accept(monkeypatch, manager_correction={}, hand_promotion={})
    assert empty == plain
    assert empty["manager_correction"] is None and empty["hand_promotion"] is None
    assert empty_gate == plain_gate == [None]


def test_non_empty_object_is_forwarded_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    correction = {"patch": "", "reason": ""}
    promotion = {"commit_sha": "bad"}
    captured, gate_seen = _drive_accept(
        monkeypatch, manager_correction=correction, hand_promotion=promotion
    )
    assert captured["manager_correction"] == correction
    assert captured["hand_promotion"] == promotion
    assert gate_seen == [correction]


# --- (2) amend before the first launch ----------------------------------------


def _card(**extra: Any) -> dict[str, Any]:
    return {"objective": "never seen by a worker", **extra}


@pytest.mark.parametrize("key", ["rejection_disposition", "rework_predecessor"])
def test_record_with_empty_request_id_is_not_launch_history(key: str) -> None:
    for record in ({"request_id": ""}, {"request_id": "  "}, {"to": "pending"}):
        card = _card(**{key: record})
        assert manager_card_amend.contract_launch_history(card, card) is False


@pytest.mark.parametrize("key", ["rejection_disposition", "rework_predecessor"])
def test_record_naming_a_request_is_launch_history(key: str) -> None:
    card = _card(**{key: {"request_id": "r" * 32}})
    assert manager_card_amend.contract_launch_history(card, card) is True


def test_other_launch_evidence_still_protects_the_contract() -> None:
    for card in (
        _card(launch_request_id="r" * 32),
        _card(started_at="2026-01-01T00:00:00+00:00"),
        _card(history=[{"request_id": "r" * 32}]),
        _card(rejection_disposition="not-a-mapping"),
    ):
        assert manager_card_amend.contract_launch_history(card, card) is True


# --- (3) callback wait retries a write lease timeout --------------------------


class _Conn:
    def close(self) -> None:
        pass


def _lease_timeout() -> db_writer.WriteLeaseTimeout:
    holder = {"pid": 1, "acquired_at_epoch": 0.0, "callsite": "other_writer"}
    return db_writer.WriteLeaseTimeout("task_queue.sqlite", 10.0, 10.0, holder)


class _Store:
    """Fake callback store: ``fail_in`` names the one call that times out once."""

    def __init__(self, fail_in: str) -> None:
        self.fail_in = fail_in
        self.failed = False
        self.calls: dict[str, int] = {"seed": 0, "ack": 0, "claim": 0}
        self.acknowledged: list[tuple[str, str]] = []
        self.leases: list[int] = []

    def _maybe_fail(self, step: str) -> None:
        self.calls[step] += 1
        if step == self.fail_in and not self.failed:
            self.failed = True
            raise _lease_timeout()

    def _batch(self) -> dict[str, Any]:
        return {
            "batch_id": "b1", "lease_id": "l2", "origin_thread_id": SESSION, "members": [],
        }

    def seed_missing_review_callbacks(self, conn, **kwargs) -> None:
        self._maybe_fail("seed")

    def rebind_pending_callbacks(self, conn, **kwargs) -> int:
        # NF-2026-03254: the wait adopts dead origins' rows after the seed; the
        # fake holds none, and the call is not a step that can time out.
        return 0

    def acknowledge_then_claim(self, conn, **kwargs):
        self._maybe_fail("ack")
        self.acknowledged.append((kwargs["ack_batch_id"], kwargs["ack_lease_id"]))
        self.leases.append(kwargs["lease_seconds"])
        return {"acknowledged": True, "batch_id": kwargs["ack_batch_id"]}, self._batch()

    def claim_pending_callback_batch(self, conn, **kwargs):
        self._maybe_fail("claim")
        self.leases.append(kwargs["lease_seconds"])
        return self._batch()


def _wait(monkeypatch: pytest.MonkeyPatch, store: _Store, **kwargs: Any) -> dict[str, Any]:
    monkeypatch.setattr(core, "callback_store", store)
    monkeypatch.setattr(core, "_canonical_connect", lambda readonly=False: _Conn())
    monkeypatch.setattr(core.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        manager_callback_wait, "_callback_launch_blocked", lambda provider: {"launch_blocked": []}
    )
    return manager_callback_wait.route_callback_wait(
        {"session_id": SESSION}, PROVIDER, timeout_seconds=30, **kwargs
    )


def test_wait_survives_one_timeout_in_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store("seed")
    result = _wait(monkeypatch, store)
    assert result["status"] == "callback_ready"
    assert store.calls == {"seed": 2, "ack": 0, "claim": 1}


def test_wait_survives_one_timeout_in_acknowledge(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store("ack")
    result = _wait(monkeypatch, store, ack_batch_id="b0", ack_lease_id="l1")
    assert result["status"] == "callback_ready"
    assert result["ack"] == {"acknowledged": True, "batch_id": "b0"}
    # The failed attempt acknowledged nothing; the retry acknowledged once.
    assert store.calls["ack"] == 2
    assert store.acknowledged == [("b0", "l1")]
    assert store.calls["claim"] == 0


def test_wait_survives_one_timeout_in_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store("claim")
    result = _wait(monkeypatch, store)
    assert result["status"] == "callback_ready"
    assert store.calls == {"seed": 2, "ack": 0, "claim": 2}


def test_wait_acknowledges_exactly_once_across_the_whole_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store("seed")
    _wait(monkeypatch, store, ack_batch_id="b0", ack_lease_id="l1")
    assert store.acknowledged == [("b0", "l1")]


def test_a_persistent_timeout_still_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store("claim")

    def _always(step: str) -> None:
        store.calls[step] += 1
        raise _lease_timeout()

    monkeypatch.setattr(store, "_maybe_fail", _always)
    with pytest.raises(db_writer.WriteLeaseTimeout):
        _wait(monkeypatch, store)


# --- (4) one lease floor ------------------------------------------------------


def test_lease_floor_is_one_shared_900_second_constant() -> None:
    assert manager_loop_wake.CALLBACK_LEASE_SECONDS == 900
    assert manager_callback_wait.CALLBACK_LEASE_SECONDS is manager_loop_wake.CALLBACK_LEASE_SECONDS


@pytest.mark.parametrize("with_ack", [False, True])
def test_wait_claims_at_least_the_floor(monkeypatch: pytest.MonkeyPatch, with_ack: bool) -> None:
    store = _Store("")
    kwargs = {"ack_batch_id": "b0", "ack_lease_id": "l1"} if with_ack else {}
    _wait(monkeypatch, store, **kwargs)
    assert store.leases and all(
        lease >= manager_loop_wake.CALLBACK_LEASE_SECONDS for lease in store.leases
    )


def test_a_long_timeout_still_extends_the_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store("")
    monkeypatch.setattr(core, "callback_store", store)
    monkeypatch.setattr(core, "_canonical_connect", lambda readonly=False: _Conn())
    monkeypatch.setattr(
        manager_callback_wait, "_callback_launch_blocked", lambda provider: {"launch_blocked": []}
    )
    monkeypatch.setattr(
        "aiworkhub.callback_watch.callback_wait_timing", lambda seconds: (3600, {})
    )
    manager_callback_wait.route_callback_wait({"session_id": SESSION}, PROVIDER)
    assert store.leases == [3600 + 30]


@pytest.mark.parametrize("provider", [None, PROVIDER])
def test_loop_wake_claims_at_least_the_floor(
    monkeypatch: pytest.MonkeyPatch, provider: str | None
) -> None:
    from aiworkhub import callback_store

    leases: list[int] = []

    def _claim(conn, *, lease_seconds, **_kwargs):
        leases.append(lease_seconds)
        return None

    for name in (
        "mirror_pending_to_manager_chat",
        "seed_missing_review_callbacks",
        "rebind_pending_callbacks",
    ):
        monkeypatch.setattr(callback_store, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(callback_store, "claim_pending_callback_batch", _claim)
    monkeypatch.setattr(core, "_canonical_connect", lambda readonly=False: _Conn())

    for requested in (60, 120):
        claim, _ack = manager_loop_wake.default_callback_source(
            session_id=SESSION, provider=provider, lease_seconds=requested
        )
        assert claim() is None
    claim, _ack = manager_loop_wake.default_callback_source(session_id=SESSION, provider=provider)
    assert claim() is None
    assert leases == [manager_loop_wake.CALLBACK_LEASE_SECONDS] * 3
