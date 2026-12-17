"""NF-2026-02788: a dead owner's sweep lock is reclaimed; refusal details are named.

A ``sweep.lock`` naming a pid the platform proves dead (or this pid, left by a failed
release) is stale at once; a live or unknown owner still waits for the lease. The
auto-accept refusal metric adds ``by_detail``: the full reason strings, beside the
unchanged prefix counts.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import auto_accept_lane, sdlc_outcome_metrics
from aiworkhub import post_accept_neighbour_sweep as sweep

_HEAD = "c" * 40
_ACC = "b" * 40
_FOREIGN_PID = 424242


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """No host slot and no git: the hub's canonical HEAD reads as ``_HEAD``."""

    @contextlib.contextmanager
    def hold(*_args: Any, **_kwargs: Any) -> Iterator[None]:
        yield None

    monkeypatch.setattr(neighbours.host_heavy_slots, "hold", hold)
    monkeypatch.setattr(sweep, "_head_oid", lambda _repo: _HEAD)


@pytest.fixture()
def hub(tmp_path: Path) -> Path:
    root = tmp_path / "hub"
    root.mkdir()
    sweep.enqueue(
        root, request_id="r1", task_id="t-r1", canonical_head=_ACC,
        changed_paths=["src/r1.py"], tests=["tests/test_a.py"], promoted_commit=_HEAD,
    )
    return root


class _Execute:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, tests: tuple[str, ...]) -> Any:
        self.calls.append(tests)
        return {"passed": True, "sweep_head": _HEAD}


def _lock(hub: Path, record: Any) -> Path:
    lock = sweep.runtime_dir(hub) / "sweep.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(record if isinstance(record, str) else json.dumps(record), encoding="utf-8")
    return lock


def _probe(monkeypatch: pytest.MonkeyPatch, alive: bool) -> list[int]:
    asked: list[int] = []

    def process_is_alive(pid: int) -> bool:
        asked.append(pid)
        return alive

    monkeypatch.setattr(sweep.platform_io, "process_is_alive", process_is_alive)
    return asked


def test_dead_foreign_owner_is_reclaimed_without_waiting_for_the_lease(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = _lock(hub, {"pid": _FOREIGN_PID, "token": "other"})
    asked = _probe(monkeypatch, alive=False)
    lease = sweep.LOCK_LEASE_SECONDS
    execute = _Execute()
    result = sweep.run_sweep(hub, execute=execute)
    assert result["ran"] is True and execute.calls == [("tests/test_a.py",)]
    assert asked == [_FOREIGN_PID]
    assert sweep.LOCK_LEASE_SECONDS == lease
    assert not lock.exists()


def test_live_foreign_owner_younger_than_the_lease_is_never_touched(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = _lock(hub, {"pid": _FOREIGN_PID, "token": "other"})
    before = lock.read_bytes()
    asked = _probe(monkeypatch, alive=True)
    execute = _Execute()
    assert sweep.run_sweep(hub, execute=execute) == {"ran": False, "reason": "already_running"}
    assert asked == [_FOREIGN_PID] and execute.calls == []
    assert lock.read_bytes() == before


@pytest.mark.parametrize(
    "record", [{"token": "other"}, {"pid": True}, {"pid": 0}, {"pid": "7"}, "{torn", [1]]
)
def test_payload_without_a_pid_keeps_the_lease_rule(
    hub: Path, monkeypatch: pytest.MonkeyPatch, record: Any
) -> None:
    lock = _lock(hub, record)
    before = lock.read_bytes()

    def never(_pid: int) -> bool:
        raise AssertionError("liveness probed without a pid")

    monkeypatch.setattr(sweep.platform_io, "process_is_alive", never)
    execute = _Execute()
    assert sweep.run_sweep(hub, execute=execute) == {"ran": False, "reason": "already_running"}
    assert lock.read_bytes() == before
    # Older than the lease: reclaimed exactly as before.
    monkeypatch.setattr(sweep, "LOCK_LEASE_SECONDS", -1.0)
    assert sweep.run_sweep(hub, execute=execute)["ran"] is True
    assert not lock.exists()


def test_own_pid_left_by_a_failed_release_is_reclaimed(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = _lock(hub, {"pid": os.getpid(), "token": "leftover"})
    asked = _probe(monkeypatch, alive=True)
    execute = _Execute()
    assert sweep.run_sweep(hub, execute=execute)["ran"] is True
    assert asked == [] and not lock.exists()


def _declined(task_id: str, reasons: list[str]) -> dict[str, Any]:
    return {
        "event_id": "d-" + task_id, "task_id": task_id,
        "event": auto_accept_lane.EVENT_DECLINED,
        "payload": {"state": "declined", "reasons": reasons},
    }


def test_by_detail_names_the_full_refusal_reason() -> None:
    hold = f"{auto_accept_lane.REASON_PREVIEW_BLOCKED}:{sweep.HOLD_BLOCKER_KIND}"
    per_task = {
        "B": [_declined("B", ["accept_refused:a"]), _declined("B", [hold, hold, "x:1"])],
        "C": [_declined("C", [hold])],
        "D": [],
    }
    refusals = sdlc_outcome_metrics.auto_accept_refusals(per_task, ["B", "C", "D"])
    assert refusals["by_reason"] == {
        auto_accept_lane.REASON_PREVIEW_BLOCKED: 2, "no_lane_attempt": 1, "x": 1,
    }
    assert refusals["by_detail"] == {hold: 2, "x:1": 1}
    assert list(refusals["by_detail"]) == sorted(refusals["by_detail"])


def test_by_detail_keeps_the_most_common_reasons_up_to_the_cap() -> None:
    cap = sdlc_outcome_metrics.REFUSAL_DETAIL_MAX_KEYS
    per_task = {
        f"T{index}": [_declined(f"T{index}", ["common:x", f"rare:{index:03d}"])]
        for index in range(cap + 5)
    }
    refusals = sdlc_outcome_metrics.auto_accept_refusals(per_task, list(per_task))
    detail = refusals["by_detail"]
    assert len(detail) == cap and detail["common:x"] == cap + 5
    assert [key for key in detail if key.startswith("rare:")] == [
        f"rare:{index:03d}" for index in range(cap - 1)
    ]
    assert refusals["by_reason"] == {"common": cap + 5, "rare": cap + 5}
