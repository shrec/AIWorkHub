from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, roadmap_store, task_reconciler, task_store  # noqa: E402

NOW = datetime(2026, 8, 29, 18, 0, tzinfo=timezone.utc)


class _Mgr:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.reconcile_calls = 0

    def reconcile(self, *, include_gc: bool = True) -> dict:
        self.reconcile_calls += 1
        return {"finalized": 3, "watched": 1, "gc_included": include_gc}


def test_run_scan_exposes_review_recovery_and_does_not_block(monkeypatch, tmp_path):
    mgr = _Mgr(tmp_path)
    monkeypatch.setattr(
        task_reconciler.review_orchestrator,
        "canonical_review_db",
        lambda _mgr: None,
    )
    result = task_reconciler.run_scan(mgr, include_gc=False)
    assert result["ok"] is True
    assert result["finalized"] == 3
    assert mgr.reconcile_calls == 1
    assert result["review_recovery"]["state"] == "skipped"
    assert result["review_recovery"]["reason"] == "review_db_unavailable"
    assert result["callback_prune"]["reason"] == "gc_not_included"


def test_run_scan_recovery_error_does_not_block_worker_reconcile(monkeypatch, tmp_path):
    mgr = _Mgr(tmp_path)
    monkeypatch.setattr(
        task_reconciler.review_orchestrator,
        "canonical_review_db",
        lambda _mgr: tmp_path / "review.sqlite",
    )
    monkeypatch.setattr(
        task_reconciler.review_orchestrator,
        "recover_review_ready_targets",
        lambda _mgr, *, db_path: (_ for _ in ()).throw(RuntimeError("recovery_exploded")),
    )
    result = task_reconciler.run_scan(mgr, include_gc=False)
    assert result["finalized"] == 3
    assert result["review_recovery"]["state"] == "skipped"
    assert "RuntimeError" in result["review_recovery"]["reason"]


class _Outbox:
    """Drain-shaped stand-in for the durable review action outbox.

    An action is leased exactly once and leaves the outbox when it is
    executed, which is the property that makes a repeated pass a no-op
    rather than a duplicate launch.
    """

    def __init__(self, pending):
        self.pending = list(pending)
        self.executed: list[str] = []
        self.budgets: list[int] = []

    def counts(self, _db_path):
        return {
            "pending": len(self.pending),
            "pending_parked": 0,
            "pending_reservable": len(self.pending),
            "completed": len(self.executed),
        }

    def projection(self, _db_path, *, max_actions, now=None):
        """One authenticated read answering depth AND this drain's targets.

        The groups are ordered exactly as the drain will reserve them, so a
        budget smaller than ``max_actions`` primes a prefix of what runs.
        """
        return task_reconciler.review_lifecycle.DrainProjection(
            counts=self.counts(_db_path),
            action_request_ids=tuple(
                (f"req-{name}",) for name in self.pending[:max_actions]
            ),
        )

    def driver(self):
        outbox = self

        class _Driver:
            def __init__(self, manager, *, db_path):
                self.manager = manager
                self.db_path = db_path

            def drain(self, *, max_actions, **_kwargs):
                outbox.budgets.append(max_actions)
                taken = outbox.pending[:max_actions]
                del outbox.pending[: len(taken)]
                outbox.executed.extend(taken)
                return SimpleNamespace(
                    as_dict=lambda: {
                        "attempted": len(taken),
                        "completed": len(taken),
                        "failed": 0,
                        "pending": 0,
                        "review_actions": outbox.counts(None),
                    }
                )

        return _Driver


def _install_recovery(monkeypatch, tmp_path, outbox, *, ensured=0, skipped=0):
    monkeypatch.setattr(
        task_reconciler.review_orchestrator,
        "canonical_review_db",
        lambda _mgr: tmp_path / "review.sqlite",
    )
    monkeypatch.setattr(
        task_reconciler.review_orchestrator,
        "recover_review_ready_targets",
        lambda _mgr, *, db_path: {
            "state": "ok",
            "review_recovery_scanned": ensured + skipped,
            "review_recovery_ensured": ensured,
            "review_recovery_skipped": skipped,
            "review_recovery_failed": 0,
            "review_recovery_reasons": {},
            "review_recovery_failures": [],
        },
    )
    monkeypatch.setattr(
        task_reconciler.review_lifecycle, "drain_projection", outbox.projection,
    )
    monkeypatch.setattr(
        task_reconciler.review_orchestrator, "ReviewOrchestrator", outbox.driver(),
    )


def test_run_scan_drains_a_bounded_batch_and_records_the_budget(monkeypatch, tmp_path):
    mgr = _Mgr(tmp_path)
    outbox = _Outbox([f"action-{index}" for index in range(9)])
    _install_recovery(monkeypatch, tmp_path, outbox, ensured=2)

    result = task_reconciler.run_scan(mgr, include_gc=False)

    drain = result["review_recovery"]["review_recovery_drain"]
    # More than one action per pass, and never more than the headroom bound.
    assert task_reconciler.REVIEW_DRAIN_MIN_ACTIONS > 1
    assert outbox.budgets == [task_reconciler.REVIEW_DRAIN_MAX_ACTIONS]
    assert drain["budget"] == task_reconciler.REVIEW_DRAIN_MAX_ACTIONS
    # The receipt carries the whole truth of the pass: what it tried, what it
    # got, and what the outbox looked like before and after.
    assert drain["attempted"] == task_reconciler.REVIEW_DRAIN_MAX_ACTIONS
    assert drain["completed"] == task_reconciler.REVIEW_DRAIN_MAX_ACTIONS
    assert drain["pending"] == 0
    assert drain["ready"] == 9
    assert drain["backlog"]["pending_reservable"] == 9
    assert drain["backlog"]["pending_parked"] == 0
    assert drain["review_actions"]["pending"] == 3
    assert result["finalized"] == 3


def test_run_scan_drains_a_backlog_no_pass_ensured(monkeypatch, tmp_path):
    """Gating the drain on ``ensured`` was the other half of the starvation:
    a backlog nobody adds to must still be worked off."""
    mgr = _Mgr(tmp_path)
    outbox = _Outbox(["stale-0", "stale-1", "stale-2"])
    _install_recovery(monkeypatch, tmp_path, outbox, skipped=1)

    result = task_reconciler.run_scan(mgr, include_gc=False)

    assert outbox.executed == ["stale-0", "stale-1", "stale-2"]
    assert result["review_recovery"]["review_recovery_drain"]["budget"] == 3


def test_run_scan_drains_an_ensure_the_counts_have_not_caught_up_with(
    monkeypatch, tmp_path
):
    """An ensure still opens the gate on its own, so a chain written this pass
    is never left to the next one."""
    mgr = _Mgr(tmp_path)
    outbox = _Outbox([])
    _install_recovery(monkeypatch, tmp_path, outbox, ensured=1)

    result = task_reconciler.run_scan(mgr, include_gc=False)

    assert outbox.budgets == [task_reconciler.REVIEW_DRAIN_MIN_ACTIONS]
    assert result["review_recovery"]["review_recovery_drain"]["attempted"] == 0


def test_run_scan_skips_the_drain_without_ready_work(monkeypatch, tmp_path):
    mgr = _Mgr(tmp_path)
    outbox = _Outbox([])
    _install_recovery(monkeypatch, tmp_path, outbox, skipped=1)

    result = task_reconciler.run_scan(mgr, include_gc=False)

    drain = result["review_recovery"]["review_recovery_drain"]
    assert outbox.budgets == []
    assert drain["reason"] == "no_work"
    assert drain["budget"] == 0
    assert drain["backlog"]["pending_reservable"] == 0
    assert mgr.reconcile_calls == 1


def test_nf865_target_is_not_starved_behind_a_35_action_backlog(monkeypatch, tmp_path):
    """The 0.11.37 shape: 35 pending actions and a one-action budget, so a
    target ensured behind them waited one whole pass per backlog action. The
    bounded batch must reach it in passes proportional to the budget, and no
    number of passes may run an action twice."""
    mgr = _Mgr(tmp_path)
    outbox = _Outbox([f"backlog-{index:02d}" for index in range(35)])
    seeded = {"done": False}

    def _recover(_mgr, *, db_path):
        # The NF865 target becomes review_ready once, behind the whole
        # backlog; later passes only re-observe an already-present chain.
        first = not seeded["done"]
        if first:
            outbox.pending.append("NF865")
            seeded["done"] = True
        return {
            "state": "ok",
            "review_recovery_scanned": 1,
            "review_recovery_ensured": 1 if first else 0,
            "review_recovery_skipped": 0 if first else 1,
            "review_recovery_failed": 0,
            "review_recovery_reasons": {},
            "review_recovery_failures": [],
        }

    monkeypatch.setattr(
        task_reconciler.review_orchestrator,
        "canonical_review_db",
        lambda _mgr: tmp_path / "review.sqlite",
    )
    monkeypatch.setattr(
        task_reconciler.review_orchestrator, "recover_review_ready_targets", _recover,
    )
    monkeypatch.setattr(
        task_reconciler.review_lifecycle, "drain_projection", outbox.projection,
    )
    monkeypatch.setattr(
        task_reconciler.review_orchestrator, "ReviewOrchestrator", outbox.driver(),
    )

    passes = 0
    while "NF865" not in outbox.executed:
        task_reconciler.run_scan(mgr, include_gc=False)
        passes += 1
        # The fuse is the old behaviour: one pass per backlog action.
        assert passes < 36, "NF865 starved behind the backlog"

    assert passes == 6
    assert outbox.pending == []
    assert len(outbox.executed) == 36
    assert len(set(outbox.executed)) == 36
    assert min(outbox.budgets) > 1
    assert max(outbox.budgets) <= task_reconciler.REVIEW_DRAIN_MAX_ACTIONS

    # A further pass over a drained outbox is a no-op, not a second launch.
    result = task_reconciler.run_scan(mgr, include_gc=False)
    assert len(outbox.executed) == 36
    assert result["review_recovery"]["review_recovery_drain"]["reason"] == "no_work"


# --- One bounded projection per drain (NF-853) -------------------------------


class _PrimingMgr(_Mgr):
    def __init__(self, repo: Path) -> None:
        super().__init__(repo)
        self.primed: list[list[str]] = []

    def prime_request_events(self, request_ids) -> int:
        batch = list(request_ids)
        self.primed.append(batch)
        return len(batch)


def _projection(groups, counts=None):
    return task_reconciler.review_lifecycle.DrainProjection(
        counts=dict(counts or {}),
        action_request_ids=tuple(tuple(group) for group in groups),
    )


def test_drain_projects_every_target_request_in_one_batch(tmp_path):
    mgr = _PrimingMgr(tmp_path)
    # A chain yields far more than two request ids -- one target plus every
    # reviewer child an accept reads back -- so the batch is sized by the
    # actions this budget can reserve, not by a fixed per-action guess.
    groups = [
        (f"request-{index:02d}", f"child-{index:02d}-a", f"child-{index:02d}-b")
        for index in range(6)
    ]

    projected = task_reconciler._prime_drain_process_events(
        mgr, _projection(groups), 6
    )

    # One batch for the whole drain, in the order the drain will read them.
    assert len(mgr.primed) == 1
    assert mgr.primed[0] == [name for group in groups for name in group]
    assert projected == 18


def test_priming_never_exceeds_the_actions_the_budget_can_reserve(tmp_path):
    """A smaller budget primes a prefix of the drain's own reservation order.

    Never a differently chosen set: the projection is ordered by what
    ``reserve_next_action`` will hand out, so a prefix is exactly what a
    shorter pass consumes.
    """
    mgr = _PrimingMgr(tmp_path)
    groups = [(f"request-{index:02d}",) for index in range(6)]

    assert task_reconciler._prime_drain_process_events(mgr, _projection(groups), 2) == 2
    assert mgr.primed == [["request-00", "request-01"]]


def test_priming_is_advisory_and_never_blocks_the_drain(tmp_path):
    groups = [("request-00",)]

    # A manager that predates the batch projection.
    assert task_reconciler._prime_drain_process_events(
        SimpleNamespace(), _projection(groups), 6
    ) == 0

    class _Exploding(_PrimingMgr):
        def prime_request_events(self, request_ids) -> int:
            raise RuntimeError("ledger unreadable")

    assert task_reconciler._prime_drain_process_events(
        _Exploding(tmp_path), _projection(groups), 6
    ) == 0

    # Nothing to project is zero, not a failure and not a claimed success.
    mgr = _PrimingMgr(tmp_path)
    assert task_reconciler._prime_drain_process_events(mgr, _projection([]), 6) == 0
    assert mgr.primed == []


def test_a_22_action_backlog_primes_once_for_the_whole_pass(monkeypatch, tmp_path):
    """The measured NF-853 shape: 22 pending actions, one projection.

    Asserted as a bounded call count and never as wall-clock time. The defect
    was O(full ledger x action), so the property that matters is that the
    number of ledger passes does not grow with the backlog.
    """
    mgr = _PrimingMgr(tmp_path)
    outbox = _Outbox([f"action-{index:02d}" for index in range(22)])
    _install_recovery(monkeypatch, tmp_path, outbox, skipped=1)

    result = task_reconciler.run_scan(mgr, include_gc=False)
    drain = result["review_recovery"]["review_recovery_drain"]

    assert drain["budget"] == task_reconciler.REVIEW_DRAIN_MAX_ACTIONS
    assert len(mgr.primed) == 1
    assert mgr.primed[0] == [
        f"req-action-{index:02d}"
        for index in range(task_reconciler.REVIEW_DRAIN_MAX_ACTIONS)
    ]
    assert drain["process_events_projected"] == task_reconciler.REVIEW_DRAIN_MAX_ACTIONS


def test_one_recovery_pass_authenticates_the_review_store_once(monkeypatch, tmp_path):
    """Sizing the batch and naming its requests are one authenticated read.

    Two entry points each ran ``_verify_all_chains``, so every 30 s pass paid
    for a second whole-store authenticated scan of rows that had not moved in
    between. Since NF-2026-03083 the pass authenticates each open chain
    exactly once, not the store-wide review history.
    """
    review_lifecycle = task_reconciler.review_lifecycle
    review_db = tmp_path / "review.sqlite"
    for index in range(3):
        review_lifecycle.create_or_replay_chain(
            review_db,
            target_task_id=f"TASK_TARGET_{index}",
            target_request_id=f"req-{index}",
            claim_epoch="7",
            packet_sha256="a" * 64,
            candidate_sha256=f"{index:064x}",
            now=NOW,
        )

    calls: list[int] = []
    verify_chain = review_lifecycle._verify_chain

    def _counted(conn, chain_row) -> None:
        calls.append(int(chain_row["chain_id"]))
        verify_chain(conn, chain_row)

    monkeypatch.setattr(review_lifecycle, "_verify_chain", _counted)
    monkeypatch.setattr(
        task_reconciler.review_orchestrator,
        "canonical_review_db",
        lambda _mgr: review_db,
    )
    monkeypatch.setattr(
        task_reconciler.review_orchestrator,
        "recover_review_ready_targets",
        lambda _mgr, *, db_path: {
            "state": "ok",
            "review_recovery_scanned": 3,
            "review_recovery_ensured": 0,
            "review_recovery_skipped": 3,
            "review_recovery_failed": 0,
            "review_recovery_reasons": {},
            "review_recovery_failures": [],
        },
    )

    class _Driver:
        def __init__(self, manager, *, db_path) -> None:
            self.manager = manager
            self.db_path = db_path

        def drain(self, *, max_actions, **_kwargs):
            return SimpleNamespace(
                as_dict=lambda: {"attempted": 0, "completed": 0, "failed": 0}
            )

    monkeypatch.setattr(
        task_reconciler.review_orchestrator, "ReviewOrchestrator", _Driver
    )

    mgr = _PrimingMgr(tmp_path)
    recovery = task_reconciler._scan_review_ready_recovery(mgr)
    drain = recovery["review_recovery_drain"]

    # The pass really took the drain path, and authenticated each open chain
    # exactly once while doing it (NF-2026-03083), not the store-wide history.
    assert drain["state"] == "ok"
    assert drain["budget"] == task_reconciler.REVIEW_DRAIN_MAX_ACTIONS
    assert drain["backlog"]["pending_reservable"] == 3 * len(review_lifecycle.PLAN)
    assert len(calls) == 3 and len(set(calls)) == 3
    # Lenses inside one parent stay sequential, so a fresh cursor spends the
    # whole budget on one chain and one request answers the batch.
    assert mgr.primed == [["req-0"]]
def test_written_status_is_readable_back_on_this_host(tmp_path: Path) -> None:
    # NF-2026-00012: Windows synthesises 0o666 for every writable file, so the
    # POSIX ``mode & 0o077`` privacy test was ALWAYS true there and read_status
    # discarded the heartbeat write_status had just produced -- which is why
    # durable_status_present read false on a healthy host.
    task_reconciler.write_status(
        tmp_path, {"authority_state": "standby", "last_error": ""}
    )

    record = task_reconciler.read_status(tmp_path)

    assert record.get("schema_id") == "aiworkhub.task_reconciler_status.v1"
    assert record.get("authority_state") == "standby"
    assert bool(record) is True


def test_world_readable_status_is_still_discarded(tmp_path: Path) -> None:
    import os
    import stat as stat_module
    import subprocess

    task_reconciler.write_status(tmp_path, {"authority_state": "standby"})
    target = task_reconciler.status_path(tmp_path)
    if os.name == "nt":
        exposed = subprocess.run(
            ["icacls", str(target), "/grant", "*S-1-1-0:(R)"],
            capture_output=True,
            check=False,
        )
        if exposed.returncode != 0:
            import pytest

            pytest.skip("validation_unsupported_in_sandbox:cannot_expose_status")
    else:
        os.chmod(target, stat_module.S_IRUSR | stat_module.S_IWUSR | stat_module.S_IROTH)

    assert task_reconciler.read_status(tmp_path) == {}


def _grant_everyone_inheritable(target: Path) -> bool:
    """Grant Everyone read, inherited by every file created under ``target``.

    Mirrors ``tests/test_terminal_authority_windows.py``'s helper of the same
    name: a runtime directory whose DACL grants a broad principal, from
    before write_status hardened the temp file it creates under it. Returns
    whether the grant was actually applied, so a test can skip rather than
    assert against a setup that never happened.
    """
    import subprocess

    completed = subprocess.run(
        ["icacls", str(target), "/grant", "*S-1-1-0:(OI)(CI)(R)"],
        capture_output=True,
        check=False,
    )
    return completed.returncode == 0


def test_write_status_hardens_inherited_dacl_so_reader_trusts_it(
    tmp_path: Path,
) -> None:
    import os

    if os.name != "nt":
        import pytest

        pytest.skip("windows_only")

    if not _grant_everyone_inheritable(tmp_path):
        import pytest

        pytest.skip("validation_unsupported_in_sandbox:cannot_grant_inheritable_dacl")

    task_reconciler.write_status(tmp_path, {"authority_state": "standby"})

    record = task_reconciler.read_status(tmp_path)
    assert record.get("schema_id") == "aiworkhub.task_reconciler_status.v1"
    assert bool(record) is True

    from aiworkhub.platform_io import windows_descriptor_secret_trust

    target = task_reconciler.status_path(tmp_path)
    fd = os.open(target, os.O_RDONLY)
    try:
        trusted, _reason = windows_descriptor_secret_trust(fd)
    finally:
        os.close(fd)
    assert trusted is True


def test_write_status_dacl_hardening_failure_leaves_no_residue(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(task_reconciler, "is_windows", lambda: True)
    monkeypatch.setattr(
        task_reconciler,
        "windows_descriptor_secret_trust",
        lambda _fd: (False, "world_readable_ace:S-1-5-11"),
    )
    monkeypatch.setattr(
        task_reconciler,
        "windows_harden_owner_only_key_dacl",
        lambda _path: (False, "x"),
    )

    task_reconciler.write_status(tmp_path, {"authority_state": "standby"})

    target = task_reconciler.status_path(tmp_path)
    assert not target.exists()
    assert list(target.parent.glob(f".{target.name}.*.tmp")) == []


def test_write_status_never_hardens_an_already_trusted_temp(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(task_reconciler, "is_windows", lambda: True)
    monkeypatch.setattr(
        task_reconciler, "windows_descriptor_secret_trust", lambda _fd: (True, "")
    )

    def _must_not_be_called(_path):
        raise AssertionError("hardening must not run on an already-trusted temp")

    monkeypatch.setattr(
        task_reconciler, "windows_harden_owner_only_key_dacl", _must_not_be_called
    )

    task_reconciler.write_status(tmp_path, {"authority_state": "standby"})

    record = task_reconciler.read_status(tmp_path)
    assert record.get("schema_id") == "aiworkhub.task_reconciler_status.v1"


# --- Pending exact wave-goal bindings --------------------------------------


def test_run_scan_reports_the_binding_pass_without_blocking_worker_reconcile(
    monkeypatch, tmp_path
):
    mgr = _Mgr(tmp_path)
    monkeypatch.setattr(
        task_reconciler.review_orchestrator, "canonical_review_db", lambda _mgr: None
    )

    result = task_reconciler.run_scan(mgr, include_gc=False)

    # tmp_path is no AIWorkHub repository: the pass says so and reconcile runs.
    assert result["finalized"] == 3
    assert result["wave_goal_bindings"]["state"] == "skipped"
    assert result["wave_goal_bindings"]["pending"] == 0


def test_binding_repair_reads_only_pending_cards_and_honours_the_write_gate(
    monkeypatch, tmp_path
):
    requested: list[int] = []
    applied: list[tuple[Path, str]] = []

    def pending(repo, *, limit):
        requested.append(limit)
        return {"task_ids": ["T_PENDING"], "truncated": False}

    def apply(repo, task_id):
        applied.append((repo, task_id))
        return {"task_id": task_id, "state": "applied", "reason": ""}

    monkeypatch.setattr(task_reconciler.core, "pending_wave_goal_bindings", pending)
    monkeypatch.setattr(task_reconciler.core, "apply_wave_goal_binding", apply)
    monkeypatch.setattr(task_reconciler.core, "writes_allowed", lambda: False)

    blocked = task_reconciler._scan_wave_goal_bindings(tmp_path)

    assert blocked == {
        "state": "skipped",
        "reason": "writes_disabled",
        "pending": 1,
        "truncated": False,
        "task_ids": ["T_PENDING"],
    }
    assert applied == []

    monkeypatch.setattr(task_reconciler.core, "writes_allowed", lambda: True)
    repaired = task_reconciler._scan_wave_goal_bindings(tmp_path)

    assert repaired["outcomes"] == [
        {"task_id": "T_PENDING", "state": "applied", "reason": ""}
    ]
    assert applied == [(tmp_path, "T_PENDING")]
    assert requested == [task_reconciler.WAVE_GOAL_BINDING_REPAIR_LIMIT] * 2


_CREATED_AT = NOW.isoformat()


def _insert_card(
    root: Path, task_id: str, card: dict, *, pending: dict | None = None
) -> None:
    """Persist a card exactly as an interrupted create left it."""
    conn = sqlite3.connect(task_store.storage_readiness(root).canonical_db)
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, runner, topic, status, worker_status, "
            "card_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                task_id, "claude_wave", "wave", "pending", "unclaimed",
                json.dumps({"task_id": task_id, **card}), _CREATED_AT, _CREATED_AT,
            ),
        )
        if pending is not None:
            conn.execute(
                "INSERT INTO task_events (task_id, event, runner, payload_json, "
                "created_at) VALUES (?,?,?,?,?)",
                (
                    task_id, core._WAVE_GOAL_BINDING_PENDING_EVENT, "codex",
                    json.dumps(pending), _CREATED_AT,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _task_events(root: Path, event: str) -> list[str]:
    conn = sqlite3.connect(task_store.storage_readiness(root).canonical_db)
    try:
        rows = conn.execute(
            "SELECT task_id FROM task_events WHERE event=? ORDER BY event_id", (event,)
        ).fetchall()
    finally:
        conn.close()
    return [row[0] for row in rows]


def _successor_events(root: Path, roadmap_id: str) -> list[dict]:
    return [
        event["detail"]
        for event in roadmap_store.list_events(root, roadmap_id)
        if event["event"] == roadmap_store.WAVE_GOAL_SUCCESSOR_EVENT
    ]


def test_interrupted_binding_converges_from_the_durable_card_binding(
    monkeypatch, tmp_path
):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    wave = roadmap_store.add_item(
        root,
        title="Wave",
        outcome="Deliver the wave",
        milestone="0.11.51",
        acceptance=["LSP index integrated"],
        provenance={"wave_goals": [{"id": "lsp", "label": "LSP", "task_ids": ["V1"]}]},
    )
    roadmap_store.link_task(root, wave["id"], "V1")
    roadmap_store.transition_item(root, wave["id"], "approved", reason="planned")
    roadmap_store.transition_item(root, wave["id"], "in_progress", reason="started")
    first = {"roadmap_id": wave["id"], "goal_id": "lsp", "predecessor_task_id": "V1"}
    _insert_card(root, "V1", {})
    _insert_card(root, "V2", {"wave_goal_binding": first}, pending=first)
    # Named like a successor, but it declared nothing: never a candidate.
    _insert_card(root, "V1_SUCCESSOR_V3", {"title": "LSP index integration V3"})

    monkeypatch.delenv("AIWORKHUB_ALLOW_WRITES", raising=False)
    untouched = roadmap_store.get_item(root, wave["id"])
    assert core.pending_wave_goal_bindings(root) == {
        "task_ids": ["V2"], "truncated": False,
    }
    blocked = task_reconciler._scan_wave_goal_bindings(root)
    assert (blocked["reason"], blocked["task_ids"]) == ("writes_disabled", ["V2"])
    assert core.apply_wave_goal_binding(root, "V2")["state"] == "pending"
    # Neither the pending read nor the gated pass touched the Roadmap.
    assert roadmap_store.get_item(root, wave["id"]) == untouched
    assert _successor_events(root, wave["id"]) == []

    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    repaired = task_reconciler._scan_wave_goal_bindings(root)
    rescanned = task_reconciler._scan_wave_goal_bindings(root)

    assert repaired["outcomes"] == [{"task_id": "V2", "state": "applied", "reason": ""}]
    assert rescanned["reason"] == "no_work"
    bound = roadmap_store.get_item(root, wave["id"])
    assert bound["provenance"]["wave_goals"][0]["task_ids"] == ["V2"]
    assert bound["task_ids"] == ["V1", "V2"]

    # The Roadmap write committed but its process died before the verdict was
    # recorded: the durable card binding is still pending, and the repair
    # converges on already_applied instead of writing a second event.
    second = {"roadmap_id": wave["id"], "goal_id": "lsp", "predecessor_task_id": "V2"}
    _insert_card(root, "V3", {"wave_goal_binding": second}, pending=second)
    assert roadmap_store.bind_goal_successor(
        root, successor_task_id="V3", **second
    )["state"] == "applied"
    converged = task_reconciler._scan_wave_goal_bindings(root)

    assert converged["outcomes"] == [{"task_id": "V3", "state": "applied", "reason": ""}]
    assert core.apply_wave_goal_binding(root, "V3")["roadmap_state"] == "already_applied"
    assert _successor_events(root, wave["id"]) == [
        {"goal_id": "lsp", "from": "V2", "to": "V3"},
        {"goal_id": "lsp", "from": "V1", "to": "V2"},
    ]
    assert _task_events(root, "wave_goal_binding_applied") == ["V2", "V3"]
    assert roadmap_store.get_item(root, wave["id"])["task_ids"] == ["V1", "V2", "V3"]


def test_a_pending_marker_without_a_card_binding_is_refused_once(monkeypatch, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    marker = {"roadmap_id": "RM-2026-00001", "goal_id": "lsp", "predecessor_task_id": "V1"}
    _insert_card(root, "STRAY", {"title": "LSP index integration V2"}, pending=marker)
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")

    first = task_reconciler._scan_wave_goal_bindings(root)
    second = task_reconciler._scan_wave_goal_bindings(root)

    # The marker alone is not a binding: nothing is inferred from it or the
    # title, it is refused once, and the next pass has no work at all.
    assert first["outcomes"] == [{
        "task_id": "STRAY",
        "state": "refused",
        "reason": "invalid_wave_goal_binding:absent",
    }]
    assert second["reason"] == "no_work"
    assert not (root / ".aiworkhub" / "tasking" / "roadmap.sqlite").exists()


# --- Evidence-gated wave completion -----------------------------------------


def test_run_scan_reports_the_completion_pass_without_creating_a_roadmap(
    monkeypatch, tmp_path
):
    mgr = _Mgr(tmp_path)
    monkeypatch.setattr(
        task_reconciler.review_orchestrator, "canonical_review_db", lambda _mgr: None
    )

    result = task_reconciler.run_scan(mgr, include_gc=False)

    assert result["finalized"] == 3
    assert result["wave_completion"] == {
        "state": "skipped", "reason": "no_work", "active": 0, "truncated": False,
    }
    assert not (tmp_path / ".aiworkhub" / "tasking" / "roadmap.sqlite").exists()


def test_completion_pass_honours_the_write_gate_and_isolates_failures(
    monkeypatch, tmp_path
):
    decided: list[str] = []

    def active(repo, *, limit):
        assert limit == task_reconciler.WAVE_COMPLETION_SCAN_LIMIT
        return {"wave_ids": ["RM-2026-00001", "RM-2026-00002"], "truncated": False}

    def reconcile(repo, wave_id):
        decided.append(wave_id)
        if wave_id == "RM-2026-00001":
            raise RuntimeError("roadmap locked")
        return {"state": "pending_evidence", "reason": "task_evidence_pending"}

    monkeypatch.setattr(task_reconciler.roadmap_store, "active_wave_ids", active)
    monkeypatch.setattr(task_reconciler.roadmap_store, "reconcile_wave_completion", reconcile)
    monkeypatch.setattr(task_reconciler.core, "writes_allowed", lambda: False)

    blocked = task_reconciler._scan_wave_completion(tmp_path)

    assert blocked == {
        "state": "skipped",
        "reason": "writes_disabled",
        "active": 2,
        "truncated": False,
        "wave_ids": ["RM-2026-00001", "RM-2026-00002"],
    }
    assert decided == []

    monkeypatch.setattr(task_reconciler.core, "writes_allowed", lambda: True)
    scanned = task_reconciler._scan_wave_completion(tmp_path)

    assert scanned["outcomes"] == [
        {"wave_id": "RM-2026-00001", "state": "unknown", "reason": "RuntimeError"},
        {
            "wave_id": "RM-2026-00002",
            "state": "pending_evidence",
            "reason": "task_evidence_pending",
        },
    ]


def test_completion_pass_closes_an_accepted_wave_once_under_the_write_gate(
    monkeypatch, tmp_path
):
    root = tmp_path / "repo"
    root.mkdir()
    wave = roadmap_store.add_item(
        root,
        title="Wave",
        outcome="Deliver the wave",
        milestone="0.11.51",
        acceptance=["LSP index integrated"],
        provenance={"wave_goals": [
            {"id": "lsp", "label": "LSP", "task_ids": ["V2"], "acceptance_indices": [1]},
        ]},
    )
    roadmap_store.transition_item(root, wave["id"], "approved", reason="planned")
    roadmap_store.transition_item(root, wave["id"], "in_progress", reason="started")
    cards = {
        "V2": {
            "task_id": "V2",
            "status": "finished",
            "accepted_request_id": "req-v2",
            "accepted_by": "codex",
            "accepted_at": _CREATED_AT,
            "accept_evidence": {"accepted_outcome_receipt": {
                "schema_id": "aiworkhub.accepted_outcome_receipt.v1",
                "receipt_id": "sha256:" + "b" * 64,
                "task_id": "V2",
                "request_id": "req-v2",
            }},
        },
    }
    monkeypatch.setattr(task_store, "get_task", lambda _root, task_id: cards.get(task_id))

    monkeypatch.delenv("AIWORKHUB_ALLOW_WRITES", raising=False)
    gated = task_reconciler._scan_wave_completion(root)
    assert (gated["reason"], gated["wave_ids"]) == ("writes_disabled", [wave["id"]])
    assert roadmap_store.get_item(root, wave["id"])["status"] == "in_progress"

    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    closed = task_reconciler._scan_wave_completion(root)
    rescanned = task_reconciler._scan_wave_completion(root)

    assert closed["outcomes"] == [
        {"wave_id": wave["id"], "state": "completed", "reason": "all_mapped_goals_accepted"}
    ]
    assert rescanned["reason"] == "no_work"
    final = roadmap_store.get_item(root, wave["id"])
    assert (final["status"], final["milestone"]) == ("completed", "0.11.51")
    assert [
        event["detail"]["to"]
        for event in roadmap_store.list_events(root, wave["id"])
        if event["event"] == "transitioned"
    ].count("completed") == 1


def _stub_repository_id(monkeypatch) -> None:
    monkeypatch.setattr(
        task_reconciler.repository_state,
        "inspect_repository",
        lambda _repo: SimpleNamespace(manifest=SimpleNamespace(repo_id="repo_test")),
    )


def test_run_scan_survives_an_sdlc_sync_exception(monkeypatch, tmp_path):
    mgr = _Mgr(tmp_path)
    monkeypatch.setattr(
        task_reconciler.review_orchestrator, "canonical_review_db", lambda _mgr: None
    )
    _stub_repository_id(monkeypatch)
    monkeypatch.setattr(
        task_reconciler.sdlc_sync,
        "sync_once",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("sync_exploded")),
    )

    result = task_reconciler.run_scan(mgr, include_gc=False)

    assert result["ok"] is True
    assert result["finalized"] == 3
    assert result["sdlc_sync"] == {"state": "skipped", "reason": "RuntimeError"}


def test_run_scan_reports_a_failed_sdlc_part_while_the_others_run(monkeypatch, tmp_path):
    mgr = _Mgr(tmp_path)
    monkeypatch.setattr(
        task_reconciler.review_orchestrator, "canonical_review_db", lambda _mgr: None
    )
    seen: list[tuple[Path, str]] = []

    def sync_once(repo_root, repository_id):
        seen.append((repo_root, repository_id))
        return real_sync_once(repo_root, repository_id)

    real_sync_once = task_reconciler.sdlc_sync.sync_once
    _stub_repository_id(monkeypatch)
    monkeypatch.setattr(task_reconciler.sdlc_sync, "sync_once", sync_once)
    monkeypatch.setattr(
        task_reconciler.sdlc_sync,
        "_read_window",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("window_exploded")),
    )

    result = task_reconciler.run_scan(mgr, include_gc=False)

    assert result["ok"] is True
    assert seen == [(tmp_path.resolve(), "repo_test")]
    sdlc = result["sdlc_sync"]
    assert sdlc["failures"] == ["sdlc_sync:cases:failed"]
    assert {part: sdlc["parts"][part]["state"] for part in ("stages", "attribution", "bands")} == {
        "stages": "ok", "attribution": "idle", "bands": "idle",
    }
