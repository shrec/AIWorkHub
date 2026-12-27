"""NF-2026-03249: a quota lane is released only after the provider SERVED a launch.

Measured (hosted): three cards parked by a provider limit woke each other in a
circle and were launched 132 times in 2 h 50 min, each refused in 20-31 s,
because an accepted launch released the whole lane.  These tests pin the new
contract: an accepted launch only occupies the lane's one probe; the lane is
released on a later scan by evidence (provider usage, the claimed run still
processing for ``QUOTA_SERVED_FALLBACK_SECONDS``, or a non-quota end) newer
than the parked card's own refusal.  The NF-2026-02499 helpers are imported.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest


_SPEC = importlib.util.spec_from_file_location(
    "_nf02499_quota_wait_helpers_for_nf03249",
    Path(__file__).resolve().parent / "test_provider_quota_wait_nf02499.py",
)
assert _SPEC is not None and _SPEC.loader is not None
nf02499 = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(nf02499)

autolaunch = nf02499.autolaunch
task_store = nf02499.task_store
REFUSED_AT = nf02499.REFUSED_AT
FALLBACK = timedelta(seconds=autolaunch.QUOTA_SERVED_FALLBACK_SECONDS)
FIRST_PARK = timedelta(seconds=task_store.QUOTA_FIRST_PARK_MAX_S)
RESET = REFUSED_AT + timedelta(days=3)
SECOND = timedelta(seconds=1)
PARKED = ("A", "B", "C")


@pytest.fixture
def clock(monkeypatch):
    state = {"now": REFUSED_AT}
    monkeypatch.setattr(autolaunch, "_now", lambda: state["now"].isoformat())
    # No ledger evidence unless a test supplies it.
    monkeypatch.setattr(autolaunch, "_provider_usage_observed", lambda *_a: False)
    return state


def _runner(task_id: str) -> str:
    return f"runner_{task_id.lower()}"


def _park(root: Path, task_id: str, *, now=REFUSED_AT) -> None:
    # A refusal names the request that was refused: the claim recorded it.
    request_id = str(nf02499._card(root, task_id).get("launch_request_id") or "")
    ok, state = nf02499._park(
        root, task_id, _runner(task_id), reset_at=RESET.isoformat(), now=now, request_id=request_id,
    )
    assert ok, state


def _park_cards(root: Path, ids=PARKED, *, now=REFUSED_AT) -> None:
    for task_id in ids:
        nf02499._insert_processing_card(root, task_id, runner=_runner(task_id))
        _park(root, task_id, now=now)


def _all_due(root: Path, ids=PARKED):
    return max(nf02499._instant(nf02499._card(root, t)["retry_not_before"]) for t in ids) + SECOND


def _launch(root: Path, calls: list[str], clock: dict):
    """The real claim's effect: processing, claim instant and request id recorded."""

    def launch(task_id: str, runner: str, topic: str, request_id: str) -> dict:
        calls.append(task_id)
        conn = sqlite3.connect(nf02499._db(root))
        try:
            card = json.loads(
                conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()[0]
            )
            card.update(
                status="processing", worker_status="claimed", claimed_by=runner,
                launch_request_id=request_id,
            )
            cur = conn.execute(
                "UPDATE tasks SET status='processing', worker_status='claimed', claimed_by=?, "
                "claimed_at=?, card_json=? WHERE task_id=? AND runner=? AND topic=? "
                "AND status='pending' AND worker_status='unclaimed'",
                (runner, clock["now"].isoformat(), json.dumps(card, sort_keys=True),
                 task_id, runner, topic),
            )
            conn.commit()
            return {"ok": cur.rowcount == 1}
        finally:
            conn.close()

    return launch


def _scan(root: Path, calls: list[str], clock: dict) -> dict:
    return autolaunch.reconcile_transient_due(
        root, launch=_launch(root, calls, clock), process_log_path=root / "no_process_events.jsonl",
    )


def _delayed(outcome: dict) -> dict[str, str]:
    return {row["task_id"]: row["reason"] for row in outcome["delayed"]}


def _set_claimed_at(root: Path, task_id: str, instant, request_id: str) -> None:
    conn = sqlite3.connect(nf02499._db(root))
    try:
        conn.execute(
            "UPDATE tasks SET claimed_at=? WHERE task_id=?", (instant.isoformat(), task_id)
        )
        card = nf02499._card(root, task_id)
        card = {k: v for k, v in card.items() if not k.startswith("_")}
        card["launch_request_id"] = request_id
        conn.execute(
            "UPDATE tasks SET card_json=? WHERE task_id=?", (json.dumps(card, sort_keys=True), task_id)
        )
        conn.commit()
    finally:
        conn.close()


def _set_state(root: Path, task_id: str, status: str, worker_status: str) -> None:
    conn = sqlite3.connect(nf02499._db(root))
    try:
        conn.execute(
            "UPDATE tasks SET status=?, worker_status=? WHERE task_id=?",
            (status, worker_status, task_id),
        )
        conn.commit()
    finally:
        conn.close()


# --- (1) an accepted probe launch does not release the siblings ------------ #


def test_probe_launch_ok_does_not_release_the_siblings_in_the_same_scan(tmp_path, clock):
    root = nf02499._init_repo(tmp_path)
    _park_cards(root)
    before = {t: nf02499._card(root, t)["retry_not_before"] for t in "BC"}
    clock["now"] = _all_due(root)
    calls: list[str] = []

    outcome = _scan(root, calls, clock)

    assert calls == ["A"]
    assert [row["task_id"] for row in outcome["launched"]] == ["A"]
    assert "quota_lane_released" not in outcome
    assert _delayed(outcome) == {"B": "quota_lane_probe_in_flight", "C": "quota_lane_probe_in_flight"}
    for task_id in "BC":
        card = nf02499._card(root, task_id)
        assert card["_status"] == "pending"
        assert card["retry_not_before"] == before[task_id]


# --- (2) later scans release on evidence ----------------------------------- #


def test_siblings_stay_parked_while_the_probe_is_young_then_release_at_the_fallback_age(
    tmp_path, clock,
):
    root = nf02499._init_repo(tmp_path)
    _park_cards(root)
    clock["now"] = launched_at = _all_due(root)
    calls: list[str] = []
    _scan(root, calls, clock)

    clock["now"] = launched_at + FALLBACK - SECOND
    young = _scan(root, calls, clock)
    assert calls == ["A"] and "quota_lane_released" not in young
    assert set(_delayed(young).values()) == {"quota_lane_probe_in_flight"}

    clock["now"] = launched_at + FALLBACK
    served = _scan(root, calls, clock)
    assert calls == ["A", "B", "C"]
    assert served["quota_lane_released"] == ["B", "C"]


def test_provider_usage_for_the_probe_releases_the_siblings_at_once(tmp_path, clock, monkeypatch):
    root = nf02499._init_repo(tmp_path)
    _park_cards(root)
    clock["now"] = launched_at = _all_due(root)
    calls: list[str] = []
    _scan(root, calls, clock)
    asked: list[str] = []

    def usage(_log_path, request_id):
        asked.append(request_id)
        return True

    monkeypatch.setattr(autolaunch, "_provider_usage_observed", usage)
    clock["now"] = launched_at + 10 * SECOND
    outcome = _scan(root, calls, clock)

    assert asked == [autolaunch._transient_retry_request_id("A", 1)]
    assert calls == ["A", "B", "C"]
    assert outcome["quota_lane_released"] == ["B", "C"]


def test_probe_that_ended_for_a_non_quota_reason_releases_the_siblings(tmp_path, clock):
    root = nf02499._init_repo(tmp_path)
    _park_cards(root)
    clock["now"] = launched_at = _all_due(root)
    calls: list[str] = []
    _scan(root, calls, clock)

    _set_state(root, "A", "review", "review")
    clock["now"] = launched_at + 5 * SECOND
    outcome = _scan(root, calls, clock)

    assert calls == ["A", "B", "C"]
    assert outcome["quota_lane_released"] == ["B", "C"]


def test_unreadable_evidence_releases_nothing_and_names_the_cause(tmp_path, clock, monkeypatch):
    root = nf02499._init_repo(tmp_path)
    _park_cards(root)
    clock["now"] = launched_at = _all_due(root)
    calls: list[str] = []
    _scan(root, calls, clock)

    def unreadable(*_args):
        raise OSError("ledger unreadable")

    monkeypatch.setattr(autolaunch, "_provider_usage_observed", unreadable)
    clock["now"] = launched_at + 10 * SECOND
    outcome = _scan(root, calls, clock)

    assert calls == ["A"] and "quota_lane_released" not in outcome
    assert {"error": "quota_lane_evidence_unreadable:OSError"} in outcome["quota_lane_release_errors"]


# --- (3) a refused probe keeps the lane parked and doubles the interval ---- #


def test_probe_refused_again_keeps_the_siblings_parked_and_doubles_the_interval(tmp_path, clock):
    root = nf02499._init_repo(tmp_path)
    _park_cards(root)
    clock["now"] = launched_at = _all_due(root)
    calls: list[str] = []
    _scan(root, calls, clock)

    refused_at = launched_at + 25 * SECOND
    _park(root, "A", now=refused_at)
    clock["now"] = launched_at + 30 * SECOND
    outcome = _scan(root, calls, clock)

    assert calls == ["A"]
    delayed = _delayed(outcome)
    assert delayed["B"] == delayed["C"] == "quota_lane_probe_backoff"
    assert delayed["A"] == "transient_retry_not_due"
    card = nf02499._card(root, "A")
    assert card["transient_retry"]["probe_level"] == 1
    assert nf02499._instant(card["retry_not_before"]) >= refused_at + 2 * FIRST_PARK


def test_a_circle_of_three_cards_launches_once_per_backoff_step(tmp_path, clock):
    root = nf02499._init_repo(tmp_path)
    _park_cards(root)
    clock["now"] = _all_due(root)
    horizon = REFUSED_AT + timedelta(hours=3)
    calls: list[str] = []
    launches = []

    while clock["now"] < horizon:
        before = len(calls)
        _scan(root, calls, clock)
        assert len(calls) - before <= 1, "one probe per scan at most"
        if len(calls) > before:
            launches.append(clock["now"])
            # The provider refuses the launch 25 s after the claim.
            _park(root, calls[-1], now=clock["now"] + 25 * SECOND)
        clock["now"] += 180 * SECOND

    # 15 min, then 30, 60 ...: three steps fit in three hours (the old circle
    # launched on every scan).
    assert len(launches) == len(calls) == 3
    assert launches[1] - launches[0] >= 2 * FIRST_PARK
    assert launches[2] - launches[1] >= 4 * FIRST_PARK


# --- (4) a manual launch the provider served ------------------------------- #


def test_manual_launch_served_on_the_lane_releases_the_parked_card_at_the_next_scan(
    tmp_path, clock,
):
    root = nf02499._init_repo(tmp_path)
    _park_cards(root, ("S1",))
    parked_resume = nf02499._instant(nf02499._card(root, "S1")["retry_not_before"])
    manual_at = REFUSED_AT + 5 * 60 * SECOND
    # The manual launch names its lane the way the launcher keys a refusal.
    nf02499._insert_processing_card(root, "M", runner="runner_m", extra={"provider": "claude"})
    _set_claimed_at(root, "M", manual_at, "manual-launch-1")
    calls: list[str] = []

    clock["now"] = manual_at + FALLBACK - SECOND
    young = _scan(root, calls, clock)
    assert calls == [] and "quota_lane_released" not in young

    clock["now"] = manual_at + FALLBACK
    assert clock["now"] < parked_resume
    served = _scan(root, calls, clock)

    assert calls == ["S1"]
    assert served["quota_lane_released"] == ["S1"]


# --- (5) a sibling refused after the served launch stays parked ------------ #


def test_sibling_refused_after_the_served_launch_stays_parked(tmp_path, clock):
    root = nf02499._init_repo(tmp_path)
    _park_cards(root, ("S_OLD",))
    refused_later = REFUSED_AT + 10 * 60 * SECOND
    _park_cards(root, ("S_NEW",), now=refused_later)
    manual_at = REFUSED_AT + 5 * 60 * SECOND
    nf02499._insert_processing_card(root, "M", runner="runner_m", extra={"provider": "claude"})
    _set_claimed_at(root, "M", manual_at, "manual-launch-2")
    new_before = nf02499._card(root, "S_NEW")["retry_not_before"]
    calls: list[str] = []

    clock["now"] = refused_later + SECOND
    outcome = _scan(root, calls, clock)

    assert calls == ["S_OLD"]
    assert outcome["quota_lane_released"] == ["S_OLD"]
    new = nf02499._card(root, "S_NEW")
    assert new["_status"] == "pending" and new["retry_not_before"] == new_before
    assert _delayed(outcome)["S_NEW"] == "transient_retry_not_due"
