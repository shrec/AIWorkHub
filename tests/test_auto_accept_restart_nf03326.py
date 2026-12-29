"""NF-2026-03326: a restart no longer cancels an automatic accept that never began.

The attempt row is claimed when the attempt is QUEUED and the pool runs one at a
time, so after a restart every queued row used to be settled as
``auto_accept_interrupted`` although its accept never began. ``begun_at`` marks
the one moment the accept starts: a never-begun row of a dead owner is claimed
again and submitted once; a begun row, a live owner or an unknown one never is.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (str(_SRC), str(_TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from aiworkhub import auto_accept_lane, process_identity  # noqa: E402
from test_auto_accept_lane_nf02103 import (  # noqa: E402,F401
    _accept_ok,
    _iso,
    _Lane,
    _packet,
    _probe,
    lanes,
)

DEAD_OWNER = "auto_accept_lane:dead-process"
CHAINS = (7, 8, 9)


def _receipt(chain: int) -> dict[str, Any]:
    return {
        "manager_ready": {
            "chain_id": chain,
            "target_task_id": f"TARGET{chain}",
            "target_request_id": f"target-request-{chain}",
            "claim_epoch": "1",
        }
    }


def _claim(lane: _Lane, chain: int, *, begun: bool, owner: str = DEAD_OWNER, now: str = "") -> None:
    conn = sqlite3.connect(lane.db_path)
    try:
        assert auto_accept_lane.claim_attempt(
            conn, chain_id=chain, task_id=f"TARGET{chain}", request_id=f"target-request-{chain}",
            owner=owner, now=now or _iso(), owner_pid=4242, owner_start_ticks="99",
        )
        if begun:
            conn.execute(
                "UPDATE auto_accept_lane_attempts SET begun_at=? WHERE chain_id=?",
                (_iso(), chain),
            )
        conn.commit()
    finally:
        conn.close()


def _row(lane: _Lane, chain: int) -> auto_accept_lane.Attempt:
    conn = sqlite3.connect(lane.db_path)
    try:
        attempt = auto_accept_lane.read_attempt(conn, chain)
    finally:
        conn.close()
    assert attempt is not None
    return attempt


def _settle(lane: _Lane, chain: int, *, enabled: bool = True) -> auto_accept_lane.Decision:
    conn = sqlite3.connect(lane.db_path)
    try:
        decision = auto_accept_lane.settle(
            conn, lane.runner, chain_id=chain, task_id=f"TARGET{chain}",
            request_id=f"target-request-{chain}", enabled=enabled, now=_iso(), claim_epoch="1",
        )
        conn.commit()
    finally:
        conn.close()
    return decision


def _declined_reasons(lane: _Lane, chain: int) -> list[Any]:
    conn = sqlite3.connect(lane.db_path)
    try:
        rows = conn.execute(
            "SELECT payload_json FROM task_events WHERE task_id=? AND event=?",
            (f"TARGET{chain}", auto_accept_lane.EVENT_DECLINED),
        ).fetchall()
    finally:
        conn.close()
    import json

    return [json.loads(row[0])["reasons"] for row in rows]


def test_restart_settles_the_begun_chain_and_submits_the_other_two_once(
    tmp_path, monkeypatch, lanes
) -> None:
    lane = _Lane(tmp_path, monkeypatch, enabled=True, accept_fn=_accept_ok)
    lanes.append(lane)
    lane.receipts[:] = [_receipt(chain) for chain in CHAINS]
    _claim(lane, 7, begun=True)
    _claim(lane, 8, begun=False)
    _claim(lane, 9, begun=False)
    _probe(monkeypatch, process_identity.PidIdentityVerdict.MISMATCH)

    # Only the chain whose accept began is settled; the other two are re-claimed.
    assert lane.driver()._publish_completed_manager_ready() == 1
    assert lane.published == ["target-request-7"]
    assert _declined_reasons(lane, 7) == [["auto_accept_interrupted"]]
    assert _row(lane, 7).state == auto_accept_lane.STATE_FAILED
    for chain in (8, 9):
        assert _row(lane, chain).owner == lane.runner.owner
        assert _declined_reasons(lane, chain) == []

    assert lane.settle() == 2
    assert lane.accept_calls == 2
    for chain in (8, 9):
        attempt = _row(lane, chain)
        assert attempt.state == auto_accept_lane.STATE_ACCEPTED
        assert attempt.begun_at
    # Replaying changes nothing: nothing is submitted a second time.
    assert lane.settle() == 0
    assert lane.accept_calls == 2


@pytest.mark.parametrize("begun", [False, True], ids=["not_begun", "begun"])
@pytest.mark.parametrize("verdict_name", ["MATCH", "UNKNOWN"])
def test_alive_or_unknown_owner_is_never_claimed_again(
    tmp_path, monkeypatch, lanes, verdict_name, begun
) -> None:
    lane = _Lane(tmp_path, monkeypatch, enabled=True, accept_fn=_accept_ok)
    lanes.append(lane)
    _claim(lane, 7, begun=begun)
    _probe(monkeypatch, getattr(process_identity.PidIdentityVerdict, verdict_name))
    decision = _settle(lane, 7)
    assert decision.action == auto_accept_lane.ACTION_DEFER
    attempt = _row(lane, 7)
    assert (attempt.owner, attempt.state) == (DEAD_OWNER, auto_accept_lane.STATE_RUNNING)
    assert not lane.runner.tracking(7)
    assert lane.accept_calls == 0


def test_stale_unknown_owner_is_interrupted_not_reclaimed(tmp_path, monkeypatch, lanes) -> None:
    lane = _Lane(tmp_path, monkeypatch, enabled=True, accept_fn=_accept_ok)
    lanes.append(lane)
    _claim(lane, 7, begun=False, now=_iso(auto_accept_lane.ATTEMPT_STALE_SECONDS + 60))
    _probe(monkeypatch, process_identity.PidIdentityVerdict.UNKNOWN)
    decision = _settle(lane, 7)
    assert decision.action == auto_accept_lane.ACTION_MANAGER_READY
    assert decision.outcome is not None
    assert decision.outcome["reasons"] == [auto_accept_lane.REASON_INTERRUPTED]
    assert lane.accept_calls == 0


def test_disabled_lane_still_interrupts_a_never_begun_dead_row(
    tmp_path, monkeypatch, lanes
) -> None:
    lane = _Lane(tmp_path, monkeypatch, enabled=False, accept_fn=_accept_ok)
    lanes.append(lane)
    _claim(lane, 7, begun=False)
    _probe(monkeypatch, process_identity.PidIdentityVerdict.MISMATCH)
    decision = _settle(lane, 7, enabled=False)
    assert decision.action == auto_accept_lane.ACTION_MANAGER_READY
    assert decision.outcome is not None
    assert decision.outcome["reasons"] == [auto_accept_lane.REASON_INTERRUPTED]
    assert _row(lane, 7).state == auto_accept_lane.STATE_FAILED
    assert not lane.runner.tracking(7)
    assert lane.accept_calls == 0


def test_lost_reclaim_defers_without_submitting(tmp_path, monkeypatch, lanes) -> None:
    lane = _Lane(tmp_path, monkeypatch, enabled=True, accept_fn=_accept_ok)
    lanes.append(lane)
    _claim(lane, 7, begun=False)
    _probe(monkeypatch, process_identity.PidIdentityVerdict.MISMATCH)
    monkeypatch.setattr(auto_accept_lane, "reclaim_attempt", lambda *_a, **_k: False)
    assert _settle(lane, 7).action == auto_accept_lane.ACTION_DEFER
    assert not lane.runner.tracking(7)
    assert _row(lane, 7).owner == DEAD_OWNER


def test_table_made_before_the_column_gains_it_and_its_rows_count_as_begun(
    tmp_path, monkeypatch, lanes
) -> None:
    lane = _Lane(tmp_path, monkeypatch, enabled=True, accept_fn=_accept_ok)
    lanes.append(lane)
    started = _iso()
    conn = sqlite3.connect(lane.db_path)
    try:
        conn.execute(
            "CREATE TABLE auto_accept_lane_attempts ("
            "chain_id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, request_id TEXT NOT NULL, "
            "state TEXT NOT NULL, owner TEXT NOT NULL, owner_pid INTEGER NOT NULL DEFAULT 0, "
            "owner_start_ticks TEXT NOT NULL DEFAULT '', outcome_json TEXT NOT NULL DEFAULT '{}', "
            "declined_recorded INTEGER NOT NULL DEFAULT 0, started_at TEXT NOT NULL, "
            "finished_at TEXT NOT NULL DEFAULT '')"
        )
        for chain in (7, 8):
            conn.execute(
                "INSERT INTO auto_accept_lane_attempts"
                "(chain_id, task_id, request_id, state, owner, owner_pid, owner_start_ticks, "
                "started_at) VALUES (?, ?, ?, 'running', ?, 4242, '99', ?)",
                (chain, f"TARGET{chain}", f"target-request-{chain}", DEAD_OWNER, started),
            )
        conn.commit()
    finally:
        conn.close()

    def begun_columns() -> int:
        conn = sqlite3.connect(lane.db_path)
        try:
            assert auto_accept_lane.attempted_chain_ids(conn) == {7, 8}
            rows = conn.execute("PRAGMA table_info(auto_accept_lane_attempts)").fetchall()
        finally:
            conn.close()
        return [row[1] for row in rows].count("begun_at")

    # The callback watcher reads the not yet upgraded table on a read-only connection.
    _probe(monkeypatch, process_identity.PidIdentityVerdict.MATCH)
    reader = sqlite3.connect(f"{Path(lane.db_path).resolve().as_uri()}?mode=ro", uri=True)
    try:
        first = auto_accept_lane.read_attempt(reader, 7)
        assert auto_accept_lane.attempt_may_run(reader, 7, _iso())
    finally:
        reader.close()
    assert first is not None and first.begun_at == started
    assert begun_columns() == 0  # reading upgrades nothing

    # A pre-upgrade row of a dead owner has an unknown begin state: never re-run.
    _probe(monkeypatch, process_identity.PidIdentityVerdict.MISMATCH)
    decision = _settle(lane, 8)
    assert decision.action == auto_accept_lane.ACTION_MANAGER_READY
    assert decision.outcome is not None
    assert decision.outcome["reasons"] == [auto_accept_lane.REASON_INTERRUPTED]
    assert not lane.runner.tracking(8)
    assert lane.accept_calls == 0
    assert begun_columns() == 1  # the writer upgraded it, with the same answer for old rows
    assert _row(lane, 7) == first


def test_unwritable_begin_mark_never_calls_accept_through_the_runner(
    tmp_path, monkeypatch, lanes
) -> None:
    lane = _Lane(tmp_path, monkeypatch, enabled=True, accept_fn=_accept_ok)
    lanes.append(lane)

    def _boom(*_a, **_k):
        raise RuntimeError("store down")

    monkeypatch.setattr(auto_accept_lane, "record_begun", _boom)
    lane.receipts[:] = [_receipt(7)]
    assert lane.driver()._publish_completed_manager_ready() == 0
    assert lane.runner.wait(timeout=30)
    assert lane.driver()._publish_completed_manager_ready() == 1
    assert lane.accept_calls == 0
    assert _declined_reasons(lane, 7) == [
        [f"{auto_accept_lane.REASON_INTERNAL_ERROR}:RuntimeError"]
    ]
    assert _row(lane, 7).state == auto_accept_lane.STATE_FAILED


def test_run_attempt_records_the_begin_once_before_the_accept_and_not_when_it_fails() -> None:
    order: list[str] = []

    def accept(*_a, **_k):
        order.append("accept")
        return _accept_ok()

    def begin() -> None:
        order.append("begin")

    outcome = auto_accept_lane.run_attempt(
        object(), repo=".", task_id="T", request_id="R",
        packet_fn=lambda *_a, **_k: _packet(), accept_fn=accept, begin_fn=begin,
    )
    assert outcome["state"] == auto_accept_lane.STATE_ACCEPTED
    assert order == ["begin", "accept"]

    order.clear()

    def refuse() -> None:
        raise OSError("disk full")

    failed = auto_accept_lane.run_attempt(
        object(), repo=".", task_id="T", request_id="R",
        packet_fn=lambda *_a, **_k: _packet(), accept_fn=accept, begin_fn=refuse,
    )
    assert failed["state"] == auto_accept_lane.STATE_FAILED
    assert failed["reasons"] == [f"{auto_accept_lane.REASON_INTERNAL_ERROR}:OSError"]
    assert order == []


def test_record_begun_stamps_only_the_owners_running_unbegun_row(
    tmp_path, monkeypatch, lanes
) -> None:
    lane = _Lane(tmp_path, monkeypatch, enabled=True, accept_fn=_accept_ok)
    lanes.append(lane)
    _claim(lane, 7, begun=False, owner=lane.runner.owner)
    auto_accept_lane.record_begun(tmp_path, chain_id=7, owner=lane.runner.owner, now="T1")
    assert _row(lane, 7).begun_at == "T1"
    # A second stamp, a foreign owner or a missing row is refused, never ignored.
    for chain, owner in ((7, lane.runner.owner), (7, "someone-else"), (99, lane.runner.owner)):
        with pytest.raises(RuntimeError):
            auto_accept_lane.record_begun(tmp_path, chain_id=chain, owner=owner, now="T2")
    assert _row(lane, 7).begun_at == "T1"
