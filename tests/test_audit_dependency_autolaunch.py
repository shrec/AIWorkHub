"""Audit of ``src/aiworkhub/dependency_autolaunch.py`` (AUDIT_DEPENDENCY_AUTOLAUNCH_20261229).

Each ``xfail(strict=True, raises=...)`` test proves one defect by asserting the
CORRECT behaviour through a function production calls; the control test next to
it runs the same setup on a neighbouring input that already works.  No test
starts a provider process: every ``launch`` here is a local fake that does the
same compare-and-set claim the canonical ``claim_start_exact`` does.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import dependency_autolaunch as autolaunch

SRC_FILE = "src/aiworkhub/dependency_autolaunch.py"
AMENDED = "amended by manager while the pass was running"


def _db(repo: Path) -> Path:
    return repo / ".aiworkhub" / "tasking" / "task_queue.sqlite"


def _init_repo(root: Path) -> Path:
    repo = root / "repo"
    (repo / ".aiworkhub" / "tasking").mkdir(parents=True)
    conn = sqlite3.connect(_db(repo))
    conn.execute(
        "CREATE TABLE tasks("
        "task_id TEXT PRIMARY KEY, runner TEXT, topic TEXT, mode TEXT DEFAULT '', "
        "status TEXT, worker_status TEXT, priority TEXT DEFAULT 'normal', "
        "objective TEXT DEFAULT '', card_json TEXT, created_at TEXT DEFAULT '', "
        "updated_at TEXT DEFAULT '', completed_at TEXT DEFAULT '', "
        "claimed_by TEXT DEFAULT '', claimed_at TEXT DEFAULT '', "
        "started_at TEXT DEFAULT '', origin_thread_id TEXT DEFAULT '', "
        "archived_at TEXT DEFAULT '')"
    )
    conn.execute(
        "CREATE TABLE task_events("
        "task_id TEXT, event TEXT, runner TEXT, payload_json TEXT, created_at TEXT)"
    )
    conn.commit()
    conn.close()
    return repo


def _add(
    repo: Path,
    task_id: str,
    *,
    deps: list[str] | None = None,
    status: str = "pending",
    worker: str = "unclaimed",
) -> None:
    card = {
        "task_id": task_id,
        "runner": f"runner_{task_id.lower()}",
        "topic": "task_mcp",
        "status": status,
        "worker_status": worker,
        "depends_on": list(deps or []),
        "objective": "original objective",
        "origin_thread_id": f"thread_{task_id.lower()}",
        "coordinator_provider": "codex",
    }
    conn = sqlite3.connect(_db(repo))
    conn.execute(
        "INSERT INTO tasks(task_id, runner, topic, status, worker_status, card_json, "
        "origin_thread_id) VALUES(?,?,?,?,?,?,?)",
        (task_id, card["runner"], "task_mcp", status, worker, json.dumps(card),
         card["origin_thread_id"]),
    )
    conn.commit()
    conn.close()


def _accept(repo: Path, task_id: str) -> None:
    conn = sqlite3.connect(_db(repo))
    conn.execute(
        "UPDATE tasks SET status='finished', worker_status='done' WHERE task_id=?", (task_id,)
    )
    conn.commit()
    conn.close()


def _state(repo: Path, task_id: str) -> tuple[str, str, dict[str, Any]]:
    conn = sqlite3.connect(_db(repo))
    row = conn.execute(
        "SELECT status, worker_status, card_json FROM tasks WHERE task_id=?", (task_id,)
    ).fetchone()
    conn.close()
    return row[0], row[1], json.loads(row[2])


def _claim(repo: Path, calls: list[str], task_id: str, runner: str, topic: str) -> dict[str, Any]:
    """The same compare-and-set claim as the canonical hook, with no spawn."""
    conn = sqlite3.connect(_db(repo))
    try:
        cur = conn.execute(
            "UPDATE tasks SET status='processing', worker_status='claimed', claimed_by=? "
            "WHERE task_id=? AND runner=? AND topic=? AND status='pending' "
            "AND worker_status='unclaimed'",
            (runner, task_id, runner, topic),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return {"ok": False, "stderr": "claim_conflict"}
        conn.commit()
        calls.append(task_id)
        return {"ok": True}
    finally:
        conn.close()


def _claiming(repo: Path, calls: list[str]):
    def launch(task_id: str, runner: str, topic: str, request_id: str) -> dict[str, Any]:
        return _claim(repo, calls, task_id, runner, topic)

    return launch


def _hold_rows(repo: Path) -> list[tuple[str, int]]:
    conn = sqlite3.connect(_db(repo))
    try:
        return [
            (str(r[0]), int(r[1]))
            for r in conn.execute("SELECT task_id, attempts FROM dependency_autolaunch_holds")
        ]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _seed_transient_hold(repo: Path, task_id: str, attempts: int) -> None:
    """A due transient hold row exactly as ``_record_denial`` leaves it."""
    conn = sqlite3.connect(_db(repo))
    autolaunch._ensure_holds_table(conn)
    conn.execute(
        "INSERT INTO dependency_autolaunch_holds(task_id, reason, kind, attempts, "
        "card_updated_at, next_attempt_at, recorded_at) VALUES(?,?,?,?,?,?,?)",
        (task_id, "concurrency_limit_reached", "transient", attempts, "",
         "2000-01-01T00:00:00+00:00", "2000-01-01T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()


# --------------------------------------------------------------------------
# 1. AUDIT high: the transient backoff overflows after 1 024 refusals and
#    aborts the whole pass (and every later pass) for all cards.
# --------------------------------------------------------------------------


def _backoff_case(tmp_path: Path, prior_attempts: int) -> dict[str, Any]:
    repo = _init_repo(tmp_path)
    _add(repo, "PARENT", status="finished", worker="done")
    _add(repo, "A_STUCK", deps=["PARENT"])
    _add(repo, "B_OTHER", deps=["PARENT"])
    _seed_transient_hold(repo, "A_STUCK", prior_attempts)
    calls: list[str] = []
    claim = _claiming(repo, calls)

    def launch(task_id: str, runner: str, topic: str, request_id: str) -> dict[str, Any]:
        if task_id == "A_STUCK":
            return {"ok": False, "stderr": "concurrency_limit_reached"}
        return claim(task_id, runner, topic, request_id)

    outcome = autolaunch.reconcile(repo, trigger_task_id="PARENT", launch=launch)
    outcome["_calls"] = calls
    return outcome


def _assert_backoff_recorded(outcome: dict[str, Any], prior_attempts: int) -> None:
    assert [row["task_id"] for row in outcome["launched"]] == ["B_OTHER"]
    [stuck] = [row for row in outcome["delayed"] if row["task_id"] == "A_STUCK"]
    assert stuck["denial_kind"] == "transient"
    assert stuck["attempts"] == prior_attempts + 1
    assert stuck["next_attempt_at"] > autolaunch._now()[:19]


def test_control_backoff_below_the_float_limit_records_the_denial_and_continues(tmp_path):
    outcome = _backoff_case(tmp_path, prior_attempts=1023)
    _assert_backoff_recorded(outcome, 1023)


@pytest.mark.xfail(
    strict=True,
    raises=OverflowError,
    reason=(
        f"AUDIT high {SRC_FILE}:907-910 backoff 5.0 * 2**(attempts-1) raises OverflowError "
        "(int too large to convert to float) once a card has been refused 1 025 times "
        "(3.5 days at the 300 s cap); the hold row keeps attempts, so reconcile aborts for "
        "every card on every pass.  Callers: core.start_dependents_after_accept, "
        "server.aiworkhub_task_dependency_autolaunch_reconcile, and "
        "task_reconciler's reconcile_transient_due pass, where `except Exception` hides it "
        "as state=skipped."
    ),
)
def test_audit_backoff_overflow_stops_the_pass_for_every_card(tmp_path):
    outcome = _backoff_case(tmp_path, prior_attempts=1024)
    _assert_backoff_recorded(outcome, 1024)


# --------------------------------------------------------------------------
# 2. AUDIT medium: spawn_receipt drops the serialization answer, so waiting
#    behind a blocker is recorded as a failed launch attempt with a backoff.
# --------------------------------------------------------------------------


def _serialized_reply() -> dict[str, Any]:
    # What ProcessManager.launch answers when launch_phase_timing raised
    # LaunchRejected("serialized_behind:BLOCKER") and annotate_serialized_reply ran.
    return {
        "ok": False,
        "blocked_reason": "serialized_behind:BLOCKER",
        "serialized_behind": ["BLOCKER"],
    }


def _serialized_case(tmp_path: Path, through_spawn_receipt: bool):
    repo = _init_repo(tmp_path)
    _add(repo, "PARENT", status="finished", worker="done")
    _add(repo, "CHILD", deps=["PARENT"])

    def launch(task_id: str, runner: str, topic: str, request_id: str) -> dict[str, Any]:
        reply = _serialized_reply()
        return autolaunch.spawn_receipt(reply) if through_spawn_receipt else reply

    outcome = autolaunch.reconcile(repo, trigger_task_id="PARENT", launch=launch)
    return repo, outcome


def _assert_waiting_not_failed(repo: Path, outcome: dict[str, Any]) -> None:
    [entry] = outcome["delayed"]
    assert entry["reason"] == "waiting_dependencies"
    assert entry["dependencies"] == ["BLOCKER"]
    assert _hold_rows(repo) == []


def test_control_a_raw_serialization_answer_is_waiting_not_a_failed_attempt(tmp_path):
    repo, outcome = _serialized_case(tmp_path, through_spawn_receipt=False)
    _assert_waiting_not_failed(repo, outcome)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        f"AUDIT medium {SRC_FILE}:1004-1006 and :889 spawn_receipt keeps only `stderr` of a "
        "refusal, while _launch_serialized_behind reads `serialized_behind`/`blocked_reason`, "
        "so a serialized_behind answer from server._dependency_autolaunch_launch (the launch "
        "reconcile and core.start_dependents_after_accept really use) is charged as a failed "
        "attempt: a backoff hold row, attempts+1, and the card note reads launch_not_claimed "
        "instead of waiting_dependencies (NF-2026-03277 never engages in production)."
    ),
)
def test_audit_spawn_receipt_hides_a_serialization_answer_from_reconcile(tmp_path):
    repo, outcome = _serialized_case(tmp_path, through_spawn_receipt=True)
    _assert_waiting_not_failed(repo, outcome)


# --------------------------------------------------------------------------
# 3. AUDIT medium: marking a dependent blocked overwrites a concurrent edit.
# --------------------------------------------------------------------------


def _amend_objective(repo: Path, task_id: str) -> None:
    conn = sqlite3.connect(_db(repo))
    conn.execute(
        "UPDATE tasks SET card_json=json_set(card_json, '$.objective', ?), "
        "updated_at='2026-12-29T00:00:00+00:00' WHERE task_id=?",
        (AMENDED, task_id),
    )
    conn.commit()
    conn.close()


def _blocked_case(tmp_path: Path, amend_before_pass: bool):
    repo = _init_repo(tmp_path)
    _add(repo, "PARENT", status="finished", worker="done")
    _add(repo, "FAILED_DEP", status="failed", worker="worker_failed")
    _add(repo, "A_READY", deps=["PARENT"])
    _add(repo, "B_BLOCKED", deps=["FAILED_DEP"])
    calls: list[str] = []
    claim = _claiming(repo, calls)
    if amend_before_pass:
        _amend_objective(repo, "B_BLOCKED")

    def launch(task_id: str, runner: str, topic: str, request_id: str) -> dict[str, Any]:
        result = claim(task_id, runner, topic, request_id)
        if task_id == "A_READY" and not amend_before_pass:
            _amend_objective(repo, "B_BLOCKED")  # a manager edit during a slow launch
        return result

    outcome = autolaunch.reconcile(repo, trigger_task_id="FAILED_DEP", launch=launch)
    return repo, outcome


def _assert_blocked_keeps_the_edit(repo: Path, outcome: dict[str, Any]) -> None:
    assert outcome["blocked"] == [{"task_id": "B_BLOCKED", "blocked_by": ["FAILED_DEP"]}]
    status, worker, card = _state(repo, "B_BLOCKED")
    assert (status, worker, card["substatus"]) == ("review", "review", "dependency_blocked")
    assert card["objective"] == AMENDED


def test_control_blocking_a_dependent_keeps_an_edit_made_before_the_pass(tmp_path):
    repo, outcome = _blocked_case(tmp_path, amend_before_pass=True)
    _assert_blocked_keeps_the_edit(repo, outcome)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        f"AUDIT medium {SRC_FILE}:1080-1091 _mark_dependency_blocked writes card_json from the "
        "snapshot read at the start of the pass and guards only status/worker_status, so a "
        "manager amend (allowed_writes, validation, depends_on, objective) made while an "
        "earlier card of the same pass was launching is silently overwritten; the sibling "
        "writers _release_serialization and _record_route_blocker re-read or compare card_json. "
        "Caller: reconcile via core.start_dependents_after_accept."
    ),
)
def test_audit_blocking_a_dependent_overwrites_a_concurrent_card_edit(tmp_path):
    repo, outcome = _blocked_case(tmp_path, amend_before_pass=False)
    _assert_blocked_keeps_the_edit(repo, outcome)


# --------------------------------------------------------------------------
# 4. AUDIT low: a dependent keeps a "not started" note after it started.
# --------------------------------------------------------------------------


def test_control_a_single_dependency_child_starts_and_carries_no_note(tmp_path):
    repo = _init_repo(tmp_path)
    _add(repo, "A", status="finished", worker="done")
    _add(repo, "ONLY_A", deps=["A"])
    _add(repo, "BOTH", deps=["A", "B"])
    _add(repo, "B")  # not accepted: BOTH waits and is annotated
    calls: list[str] = []
    outcome = autolaunch.reconcile_after_accept(repo, "A", _claiming(repo, calls))
    assert calls == ["ONLY_A"] and [r["task_id"] for r in outcome["launched"]] == ["ONLY_A"]
    assert autolaunch.DEPENDENT_NOT_STARTED_KEY not in _state(repo, "ONLY_A")[2]
    note = _state(repo, "BOTH")[2][autolaunch.DEPENDENT_NOT_STARTED_KEY]
    assert note["reason"] == "waiting_dependencies"
    assert note["detail"]["dependencies"] == ["B"]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        f"AUDIT low {SRC_FILE}:2027-2037 and :1931-1937 _record_not_started writes "
        "dependency_autolaunch_not_started and nothing in src removes it (it is referenced "
        "only here), so after the last dependency is accepted and the card is launched, "
        "`task show` still tells the manager the card waits for that dependency.  "
        "Caller: core.start_dependents_after_accept -> reconcile_after_accept."
    ),
)
def test_audit_a_started_dependent_keeps_its_waiting_note(tmp_path):
    repo = _init_repo(tmp_path)
    _add(repo, "A", status="finished", worker="done")
    _add(repo, "B")
    _add(repo, "BOTH", deps=["A", "B"])
    calls: list[str] = []
    launch = _claiming(repo, calls)
    autolaunch.reconcile_after_accept(repo, "A", launch)
    assert _state(repo, "BOTH")[2][autolaunch.DEPENDENT_NOT_STARTED_KEY]["reason"] == (
        "waiting_dependencies"
    )
    _accept(repo, "B")
    outcome = autolaunch.reconcile_after_accept(repo, "B", launch)
    assert [r["task_id"] for r in outcome["launched"]] == ["BOTH"]
    assert _state(repo, "BOTH")[:2] == ("processing", "claimed")
    assert autolaunch.DEPENDENT_NOT_STARTED_KEY not in _state(repo, "BOTH")[2]


# --------------------------------------------------------------------------
# 5. AUDIT medium: a storage error after one launch aborts the pass.
# --------------------------------------------------------------------------


def _clear_hold_case(tmp_path: Path, monkeypatch, fail_first: bool):
    repo = _init_repo(tmp_path)
    _add(repo, "PARENT", status="finished", worker="done")
    _add(repo, "A_ONE", deps=["PARENT"])
    _add(repo, "B_TWO", deps=["PARENT"])
    real_clear = autolaunch._clear_hold
    seen = {"calls": 0}

    def flaky_clear(conn: sqlite3.Connection, task_id: str) -> None:
        seen["calls"] += 1
        if fail_first and seen["calls"] == 1:
            raise sqlite3.OperationalError("database is locked")
        real_clear(conn, task_id)

    monkeypatch.setattr(autolaunch, "_clear_hold", flaky_clear)
    calls: list[str] = []
    outcome = autolaunch.reconcile(repo, trigger_task_id="PARENT", launch=_claiming(repo, calls))
    return calls, outcome


def _assert_both_launched(calls: list[str], outcome: dict[str, Any]) -> None:
    assert calls == ["A_ONE", "B_TWO"]
    assert [row["task_id"] for row in outcome["launched"]] == ["A_ONE", "B_TWO"]


def test_control_without_a_storage_error_both_cards_launch(tmp_path, monkeypatch):
    calls, outcome = _clear_hold_case(tmp_path, monkeypatch, fail_first=False)
    _assert_both_launched(calls, outcome)


@pytest.mark.xfail(
    strict=True,
    raises=sqlite3.OperationalError,
    reason=(
        f"AUDIT medium {SRC_FILE}:1932-1936 (also :1807-1818, :1945-1960, :2589-2592) the "
        "post-launch hold clear is an unguarded write: one `database is locked`/I-O error "
        "propagates out of reconcile, the card already claimed is lost from the outcome, "
        "and every later card in the pass is never tried, while _dependency_rows already "
        "turns the same sqlite3.Error into a named delayed entry.  Callers: "
        "core.start_dependents_after_accept and the manual reconcile tool."
    ),
)
def test_audit_a_storage_error_after_one_launch_stops_the_pass(tmp_path, monkeypatch):
    calls, outcome = _clear_hold_case(tmp_path, monkeypatch, fail_first=True)
    _assert_both_launched(calls, outcome)


# --------------------------------------------------------------------------
# 6. AUDIT low: repeated work.  Counted calls of one pass with 0, 50 waiting
#    and 50 ready cards.
# --------------------------------------------------------------------------


@pytest.fixture
def counted(monkeypatch):
    counts = {"write": 0, "read": 0}
    real_write = autolaunch._write_connection
    real_read = autolaunch._read_connection

    @contextmanager
    def write(db: Path):
        counts["write"] += 1
        with real_write(db) as conn:
            yield conn

    def read(db: Path):
        counts["read"] += 1
        return real_read(db)

    monkeypatch.setattr(autolaunch, "_write_connection", write)
    monkeypatch.setattr(autolaunch, "_read_connection", read)
    return counts


def _ready_children(repo: Path, count: int, *, parent_accepted: bool) -> None:
    _add(
        repo, "PARENT",
        status="finished" if parent_accepted else "pending",
        worker="done" if parent_accepted else "unclaimed",
    )
    for index in range(count):
        _add(repo, f"CHILD_{index:03d}", deps=["PARENT"])


def test_control_a_pass_over_no_cards_and_over_50_waiting_cards_costs_one_write(
    tmp_path, counted
):
    empty = _init_repo(tmp_path / "empty")
    autolaunch.reconcile(empty, trigger_task_id="x", launch=_claiming(empty, []))
    assert counted == {"write": 1, "read": 0}

    counted.update(write=0, read=0)
    waiting = _init_repo(tmp_path / "waiting")
    _ready_children(waiting, 50, parent_accepted=False)
    outcome = autolaunch.reconcile(waiting, trigger_task_id="x", launch=_claiming(waiting, []))
    assert len(outcome["delayed"]) == 50 and outcome["launched"] == []
    assert counted == {"write": 1, "read": 0}


def test_control_one_ready_card_costs_one_hold_read_and_one_hold_write(tmp_path, counted):
    repo = _init_repo(tmp_path)
    _ready_children(repo, 1, parent_accepted=True)
    calls: list[str] = []
    outcome = autolaunch.reconcile(repo, trigger_task_id="x", launch=_claiming(repo, calls))
    assert [row["task_id"] for row in outcome["launched"]] == ["CHILD_000"]
    assert counted == {"write": 2, "read": 1}


def test_control_50_ready_cards_cost_50_hold_reads_and_51_write_transactions(
    tmp_path, counted
):
    repo = _init_repo(tmp_path)
    _ready_children(repo, 50, parent_accepted=True)
    calls: list[str] = []
    outcome = autolaunch.reconcile(repo, trigger_task_id="x", launch=_claiming(repo, calls))
    assert len(outcome["launched"]) == 50 and len(calls) == 50
    assert counted == {"write": 51, "read": 50}


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        f"AUDIT low {SRC_FILE}:1855-1859 and :1933-1936 for every launchable card reconcile "
        "opens a read connection to look up one hold row and, after a successful launch, a "
        "write lease plus BEGIN IMMEDIATE to delete a hold row that does not exist: 50 ready "
        "cards = 50 reads + 51 write transactions where the hold table could be read once "
        "(inside the first transaction) and written only for cards that have a row.  "
        "Caller: core.start_dependents_after_accept on every accept."
    ),
)
def test_audit_launching_cards_without_a_hold_opens_no_hold_connections(tmp_path, counted):
    repo = _init_repo(tmp_path)
    _ready_children(repo, 50, parent_accepted=True)
    calls: list[str] = []
    outcome = autolaunch.reconcile(repo, trigger_task_id="x", launch=_claiming(repo, calls))
    assert len(outcome["launched"]) == 50
    assert counted["read"] <= 1 and counted["write"] <= 2
