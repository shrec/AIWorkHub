"""NF-2026-03083: the drain projection authenticates only chains that can act.

``drain_projection`` runs on every 30 s reconciler pass. It used to verify
every chain ever recorded and load every outbox row (measured: 2,834 chains,
34,008 rows, 0 pending, 2.2-3.7 s per scan). Its cost must follow the open
work, not the history, while every request id it returns still comes from a
chain verified in the same read transaction.
"""

from __future__ import annotations

import random
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import review_lifecycle, task_reconciler  # noqa: E402


PACKET = "A" * 64
NOW = datetime(2026, 8, 29, 18, 0, tzinfo=timezone.utc)


def _chain(db: Path, index: int) -> review_lifecycle.ReviewChain:
    return review_lifecycle.create_or_replay_chain(
        db,
        target_task_id=f"TASK_TARGET_{index}",
        target_request_id=f"req-{index}",
        claim_epoch="7",
        packet_sha256=PACKET,
        candidate_sha256=f"{index:064x}",
        now=NOW,
    )


def _complete(db: Path, action: review_lifecycle.ReviewAction, token: str,
              moment: datetime, receipt: dict[str, Any] | None = None) -> None:
    assert review_lifecycle.complete_action(
        db,
        action_id=action.action_id,
        owner="worker-a",
        lease_token=token,
        receipt=receipt or {"ok": True},
        now=moment,
    )


def _drain_everything(db: Path, moment: datetime) -> datetime:
    """Honestly drive every reservable action to completed."""
    for _ in range(256):
        moment = moment + timedelta(seconds=1)
        action = review_lifecycle.reserve_next_action(
            db, owner="worker-a", lease_token="lease-a", now=moment, lease_seconds=60
        )
        if action is None:
            return moment
        _complete(db, action, "lease-a", moment)
    raise AssertionError("store never drained")


def _counted_verifications(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    original = review_lifecycle._verify_chain

    def _counted(conn: sqlite3.Connection, chain_row: sqlite3.Row) -> None:
        calls.append(int(chain_row["chain_id"]))
        original(conn, chain_row)

    monkeypatch.setattr(review_lifecycle, "_verify_chain", _counted)
    return calls


def _traced_statements(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    statements: list[str] = []
    original = review_lifecycle._read_connection

    def _open(db_path: str | Path) -> sqlite3.Connection:
        conn = original(db_path)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(review_lifecycle, "_read_connection", _open)
    return statements


def _whole_table_reference(
    db: Path, moment: datetime, max_actions: int
) -> tuple[tuple[str, ...], ...]:
    """The pre-change algorithm: the same walk over the entire outbox."""
    conn = review_lifecycle._read_connection(db)
    try:
        return review_lifecycle._predicted_drain_request_ids(conn, moment, max_actions)
    finally:
        conn.close()


# --- cost follows open work ---------------------------------------------------


def _terminal_store_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chains: int
) -> tuple[list[int], list[str], review_lifecycle.DrainProjection]:
    db = tmp_path / f"terminal-{chains}.sqlite"
    for index in range(chains):
        _chain(db, index)
    # Terminal in one UPDATE: reserving and completing 200 x PLAN actions
    # honestly would dominate the test. These rows would NOT authenticate
    # (no receipts), which is exactly the point -- the projection must never
    # read them, and it raising here would mean it did.
    conn = sqlite3.connect(db)
    try:
        conn.execute("UPDATE review_action_outbox SET state='completed'")
        conn.commit()
    finally:
        conn.close()
    with monkeypatch.context() as patch:
        calls = _counted_verifications(patch)
        statements = _traced_statements(patch)
        projection = review_lifecycle.drain_projection(db, now=NOW)
    return calls, statements, projection


def test_terminal_history_costs_nothing_and_does_not_scale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = _terminal_store_projection(tmp_path, monkeypatch, 5)
    large = _terminal_store_projection(tmp_path, monkeypatch, 200)

    for chains, (calls, statements, projection) in ((5, small), (200, large)):
        # No chain verified, no request named.
        assert calls == []
        assert projection.action_request_ids == ()
        assert projection.counts["completed"] == chains * len(review_lifecycle.PLAN)
        assert projection.counts["pending"] == 0
        # No outbox row body and no chain row was read.
        for statement in statements:
            assert "SELECT *" not in statement
            assert "receipt_json" not in statement
            assert "FROM review_chains" not in statement
    # Executed statements are the same, statement for statement, for 5 and
    # 200 terminal chains: the cost is independent of history.
    assert small[1] == large[1]
    assert len(small[1]) == len(large[1])


def test_terminal_store_still_fails_the_whole_store_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The forged terminal rows above are caught by ``lifecycle_counts``."""
    db = tmp_path / "terminal.sqlite"
    _chain(db, 0)
    conn = sqlite3.connect(db)
    try:
        conn.execute("UPDATE review_action_outbox SET state='completed'")
        conn.commit()
    finally:
        conn.close()
    assert review_lifecycle.drain_projection(db, now=NOW).action_request_ids == ()
    with pytest.raises(review_lifecycle.ReviewLifecycleError):
        review_lifecycle.lifecycle_counts(db)


# --- byte-identical order -----------------------------------------------------


def _seed_mixed_store(db: Path, seed: int) -> datetime:
    """Terminal, failed, pending, reserved and expired-lease chains together."""
    rng = random.Random(seed)
    base = seed * 100
    moment = NOW
    # A wholly completed chain, driven honestly.
    _chain(db, base)
    moment = _drain_everything(db, moment)
    # A chain whose head failed: its descendants are retired or parked.
    _chain(db, base + 1)
    moment = moment + timedelta(seconds=1)
    head = review_lifecycle.reserve_next_action(
        db, owner="worker-a", lease_token="lease-f", now=moment, lease_seconds=60
    )
    assert head is not None
    assert review_lifecycle.fail_action(
        db, action_id=head.action_id, owner="worker-a", lease_token="lease-f",
        reason="injected", now=moment,
    )
    for index in range(2, 6):
        _chain(db, base + index)
    for step in range(rng.randint(20, 40)):
        moment = moment + timedelta(seconds=1)
        token = f"lease-{step}"
        action = review_lifecycle.reserve_next_action(
            db, owner="worker-a", lease_token=token, now=moment,
            lease_seconds=rng.choice((5, 3600)),
        )
        if action is None:
            break
        roll = rng.random()
        if roll < 0.55:
            _complete(db, action, token, moment,
                      {"ok": True, "reviewer_request_id": f"child-{seed}-{step}"})
        elif roll < 0.7:
            assert review_lifecycle.defer_action(
                db, action_id=action.action_id, owner="worker-a",
                lease_token=token, now=moment,
            )
        elif roll < 0.8:
            assert review_lifecycle.fail_action(
                db, action_id=action.action_id, owner="worker-a",
                lease_token=token, reason="injected", now=moment,
            )
        # else: left reserved -- a short lease expires, a long one stays live.
    # Far enough ahead that every 5 s lease has expired.
    return moment + timedelta(seconds=30)


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
def test_open_chain_projection_equals_the_whole_table_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    db = tmp_path / f"mixed-{seed}.sqlite"
    moment = _seed_mixed_store(db, seed)

    conn = review_lifecycle._read_connection(db)
    try:
        cursor, _watermark = review_lifecycle._reservation_cursor_snapshot(conn)
        states = {
            str(row[0]) for row in conn.execute("SELECT state FROM review_action_outbox")
        }
        open_chains = review_lifecycle._open_chain_ids(conn)
        all_chains = [int(row[0]) for row in conn.execute(
            "SELECT chain_id FROM review_chains ORDER BY chain_id"
        )]
    finally:
        conn.close()
    # The seeded store really is the mix the contract names.
    assert cursor != 0
    assert {"completed", "failed", "pending", "reserved"} <= states
    assert len(open_chains) < len(all_chains)

    whole_counts = review_lifecycle.lifecycle_counts(db)
    for max_actions in (1, 3, 8, review_lifecycle.DRAIN_PROJECTION_MAX_ACTIONS):
        reference = _whole_table_reference(db, moment, max_actions)
        with monkeypatch.context() as patch:
            calls = _counted_verifications(patch)
            projection = review_lifecycle.drain_projection(
                db, max_actions=max_actions, now=moment
            )
        assert projection.action_request_ids == reference
        assert dict(projection.counts) == whole_counts
        # Exactly the open chains, each once, in chain order.
        assert calls == list(open_chains)


# --- tamper -------------------------------------------------------------------


def _forge(db: Path, chain_id: int, action_index: int, value: str) -> None:
    conn = sqlite3.connect(db)
    try:
        conn.execute("DROP TRIGGER IF EXISTS trg_review_action_completed_no_update")
        conn.execute(
            "UPDATE review_action_outbox SET target_request_id=? "
            "WHERE chain_id=? AND action_index=?",
            (value, chain_id, action_index),
        )
        conn.commit()
    finally:
        conn.close()


def test_a_tampered_open_chain_raises_the_whole_store_error(tmp_path: Path) -> None:
    db = tmp_path / "open-tamper.sqlite"
    _chain(db, 0)
    _drain_everything(db, NOW)
    victim = _chain(db, 1)
    _forge(db, victim.chain_id, 0, "attacker-request")

    with pytest.raises(review_lifecycle.ReviewLifecycleError) as projected:
        review_lifecycle.drain_projection(db, now=NOW)
    with pytest.raises(review_lifecycle.ReviewLifecycleError) as whole:
        review_lifecycle.lifecycle_counts(db)
    assert str(projected.value) == str(whole.value)
    with pytest.raises(review_lifecycle.ReviewLifecycleError):
        review_lifecycle.drain_process_request_ids(db)


def test_an_open_action_without_a_chain_row_fails_closed(tmp_path: Path) -> None:
    db = tmp_path / "orphan.sqlite"
    chain = _chain(db, 0)
    conn = sqlite3.connect(db)
    try:
        conn.execute("DELETE FROM review_chains WHERE chain_id=?", (chain.chain_id,))
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(review_lifecycle.ReviewLifecycleError, match="descriptor_tamper"):
        review_lifecycle.drain_projection(db, now=NOW)


def test_a_tampered_terminal_chain_is_left_to_the_slower_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "terminal-tamper.sqlite"
    terminal = _chain(db, 0)
    moment = _drain_everything(db, NOW)
    open_chain = _chain(db, 1)
    _forge(db, terminal.chain_id, 0, "attacker-request")

    # The 30 s projection no longer authenticates terminal history...
    with monkeypatch.context() as patch:
        calls = _counted_verifications(patch)
        projection = review_lifecycle.drain_projection(db, now=moment)
    assert calls == [open_chain.chain_id]
    assert projection.request_ids() == ["req-1"]
    assert "attacker-request" not in projection.request_ids()

    # ...the whole-store verification still notices it...
    with pytest.raises(review_lifecycle.ReviewLifecycleError):
        review_lifecycle.lifecycle_counts(db)

    # ...and so does the reconciler's GC-cadence audit, as a named failure.
    monkeypatch.setattr(
        task_reconciler.review_orchestrator, "canonical_review_db", lambda _mgr: db
    )
    audit = task_reconciler._audit_review_chains(object())
    assert audit["state"] == "tamper"
    assert audit["reason"]


# --- the slower periodic whole-store path ------------------------------------


def test_gc_audit_verifies_every_chain_including_terminal_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "audit.sqlite"
    terminal = _chain(db, 0)
    _drain_everything(db, NOW)
    open_chain = _chain(db, 1)
    monkeypatch.setattr(
        task_reconciler.review_orchestrator, "canonical_review_db", lambda _mgr: db
    )
    calls = _counted_verifications(monkeypatch)

    audit = task_reconciler._audit_review_chains(object())

    assert audit["state"] == "ok"
    assert calls == [terminal.chain_id, open_chain.chain_id]
    assert audit["counts"]["completed"] == len(review_lifecycle.PLAN)


def test_gc_audit_names_an_unavailable_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        task_reconciler.review_orchestrator, "canonical_review_db", lambda _mgr: None
    )
    assert task_reconciler._audit_review_chains(object()) == {
        "state": "skipped", "reason": "review_db_unavailable",
    }


class _ScanMgr:
    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def reconcile(self, *, include_gc: bool) -> dict[str, Any]:
        return {}


def _isolate_run_scan(monkeypatch: pytest.MonkeyPatch, audits: list[int]) -> None:
    quiet: dict[str, Any] = {"state": "skipped", "reason": "test"}
    monkeypatch.setattr(task_reconciler.core, "_prune_stale_callbacks", lambda _r: quiet)
    monkeypatch.setattr(
        task_reconciler.core, "_schedule_task_hygiene", lambda **_k: quiet
    )
    for name in (
        "_scan_review_ready_recovery",
        "_scan_wave_goal_bindings",
        "_scan_wave_completion",
        "_scan_transient_retry_relaunch",
        "_scan_owed_relaunches",
        "_scan_operational_retry_relaunch",
        "_scan_orphan_claims",
    ):
        monkeypatch.setattr(task_reconciler, name, lambda _arg: quiet)

    def _no_repository(_root: Path) -> Any:
        raise RuntimeError("isolated")

    monkeypatch.setattr(
        task_reconciler.repository_state, "inspect_repository", _no_repository
    )

    def _audit(_mgr: Any) -> dict[str, Any]:
        audits.append(1)
        return {"state": "ok", "counts": {}}

    monkeypatch.setattr(task_reconciler, "_audit_review_chains", _audit)


def test_run_scan_runs_the_whole_store_audit_only_on_gc_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audits: list[int] = []
    _isolate_run_scan(monkeypatch, audits)
    mgr = _ScanMgr(tmp_path)

    plain = task_reconciler.run_scan(mgr, include_gc=False)  # type: ignore[arg-type]
    assert audits == []
    assert plain["review_chain_audit"] == {
        "state": "skipped", "reason": "gc_not_included",
    }
    assert "review_chain_audit" not in plain["phase_durations_ms"]

    swept = task_reconciler.run_scan(mgr, include_gc=True)  # type: ignore[arg-type]
    assert audits == [1]
    assert swept["review_chain_audit"]["state"] == "ok"
    assert "review_chain_audit" in swept["phase_durations_ms"]
