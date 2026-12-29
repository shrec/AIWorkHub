"""NF-2026-02859: one recovery pass after an MCP restart, idempotent per attempt."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import (
    accept_job,
    core,
    host_job,
    hub_resource_queue,
    process_event_ledger,
    process_identity,
    process_launcher,
    process_launcher_accept_review,
    restart_recovery,
    review_lifecycle,
    review_orchestrator,
    server,
    task_reconciler,
    task_store,
)

LIVE_PID = os.getpid()
LIVE_TICKS = process_identity._pid_start_ticks(LIVE_PID)
TARGET = "TARGET_TASK"
TARGET_REQUEST = "a" * 32
REVIEWER = "QUALITY_REVIEW_TARGET_security"
WORKER = "LOST_WORKER"
WORKER_REQUEST = "b" * 32


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    monkeypatch.setenv("AIWORKHUB_ALLOW_LAUNCH", "1")
    monkeypatch.delenv(process_launcher.PROCESS_LOG_ENV, raising=False)
    monkeypatch.delenv(process_launcher.PROCESS_DIR_ENV, raising=False)
    token = tmp_path / "coordinator.token"
    # Created owner-only: the sandbox denies a later chmod.
    with os.fdopen(os.open(token, os.O_CREAT | os.O_WRONLY, 0o600), "w") as handle:
        handle.write("coordinator-token\n")
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN_FILE", str(token))
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN", "coordinator-token")
    restart_recovery._RUNNING.clear()
    restart_recovery._LAST.clear()
    return root.resolve()


def _append(root: Path, **event: Any) -> None:
    process_event_ledger.append_event(
        root / process_launcher.PROCESS_LOG_DEFAULT_REL,
        {"schema_id": "aiworkhub.task_mcp.process_event.v1", **event},
    )


def _insert(root: Path, card: dict[str, Any]) -> None:
    now = "2026-12-01T00:00:00+00:00"
    conn = sqlite3.connect(task_store.storage_readiness(root).canonical_db)
    try:
        conn.execute(
            "INSERT INTO tasks (task_id,runner,topic,mode,status,worker_status,priority,"
            "objective,card_json,created_at,updated_at,claimed_by,claimed_at,started_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                card["task_id"], card["runner"], card["topic"], "solo", card["status"],
                card["worker_status"], "normal", "objective", json.dumps(card), now, now,
                card["claimed_by"], now, now,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _card(root: Path, task_id: str) -> dict[str, Any]:
    card = task_store.get_task(root, task_id)
    assert card is not None
    return card


def _events(root: Path, task_id: str, event: str) -> int:
    conn = sqlite3.connect(task_store.storage_readiness(root).canonical_db)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id=? AND event=?", (task_id, event)
        ).fetchone()[0]
    finally:
        conn.close()


def _target(root: Path, *, lenses: tuple[str, ...] = ("security",)) -> None:
    _insert(root, {
        "task_id": TARGET, "runner": "worker_runner", "topic": "work", "status": "review",
        "worker_status": "review", "claimed_by": "worker_runner", "claim_epoch": 3,
        "terminal_review": {
            "substatus": "review_ready",
            "request_id": TARGET_REQUEST,
            "evidence": {
                "request_identity": {"request_id": TARGET_REQUEST},
                "quality_gate": {"review_risk_profile": {"required_reviewer_lenses": list(lenses)}},
            },
        },
    })


def _reviewer(
    root: Path, *, pid: int, ticks: int | None, request_id: str = "c" * 32,
    task_id: str = REVIEWER, **extra: Any,
) -> None:
    """A reservation row carrying the seal, then the running row that omits it."""
    base = {
        "request_id": request_id, "task_id": task_id, "runner": "claude_opus",
        "topic": "quality_review", "adapter_id": "claude_cli", "model": "opus",
    }
    _append(root, **base, state="starting", timeout_seconds=900, quality_review_attempt={
        "target_request_id": TARGET_REQUEST, "target_task_id": TARGET,
        "lens": "security", "target_claim_epoch": "3",
    })
    _append(root, **{**base, "state": "running", "pid": pid, "pid_start_ticks": ticks, **extra})


def _worker(
    root: Path, *, pid: int, ticks: int | None, status: dict[str, Any] | None = None, **row: Any,
) -> None:
    _insert(root, {
        "task_id": WORKER, "runner": "worker_runner", "topic": "work", "status": "processing",
        "worker_status": "claimed", "claimed_by": "worker_runner", "claim_epoch": 5,
        "launch_request_id": WORKER_REQUEST, "objective": "objective",
    })
    extra: dict[str, Any] = {}
    if status is not None:
        path = root / "supervisor.json"
        with os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600), "w") as handle:
            json.dump(status, handle)
        extra["supervisor_status_path"] = str(path)
    _append(
        root, request_id=WORKER_REQUEST, task_id=WORKER, runner="worker_runner", topic="work",
        adapter_id="claude_cli", model="opus", state="running", pid=pid, pid_start_ticks=ticks,
        timeout_seconds=600, **extra, **row,
    )


class _Launcher:
    """Records launches and writes the reservation row a real launch writes."""

    def __init__(self, root: Path) -> None:
        self.repo = root
        self.process_log_path = root / process_launcher.PROCESS_LOG_DEFAULT_REL
        self.reviewers: list[dict[str, Any]] = []
        self.workers: list[dict[str, Any]] = []

    def launch_quality_reviewer(self, **kwargs: Any) -> dict[str, Any]:
        self.reviewers.append(kwargs)
        request_id = f"{len(self.reviewers):032x}"
        _append(
            self.repo, request_id=request_id, task_id=kwargs["reviewer_task_id"],
            runner=kwargs["runner"], topic="quality_review", adapter_id=kwargs["adapter_id"],
            state="running", pid=LIVE_PID, pid_start_ticks=LIVE_TICKS,
            quality_review_attempt={
                key: kwargs[key]
                for key in ("target_request_id", "target_task_id", "lens", "target_claim_epoch")
            },
        )
        return {"ok": True, "request_id": request_id}

    def status(self, _request_id: str) -> dict[str, Any]:
        return {"ok": True, "latest_event": {"timeout_seconds": 600}}

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        self.workers.append(kwargs)
        return {"ok": True, "request_id": "d" * 32}


def _run(root: Path, launcher: Any) -> dict[str, Any]:
    return restart_recovery.run_recovery_pass(root, manager=launcher)


# --- reviewers ---------------------------------------------------------------


def test_dead_required_reviewer_is_relaunched_once_for_the_same_target_and_lens(repo: Path) -> None:
    _target(repo)
    _reviewer(repo, pid=LIVE_PID, ticks=1)  # the pid was recycled by another process
    launcher = _Launcher(repo)

    first = _run(repo, launcher)

    assert first["ok"] is True, first
    assert [item["state"] for item in first["reviewers"]] == ["relaunched"]
    (launch,) = launcher.reviewers
    assert launch["target_request_id"] == TARGET_REQUEST
    assert launch["target_task_id"] == TARGET
    assert launch["lens"] == "security"
    assert launch["target_claim_epoch"] == "3"
    assert launch["refuse_live_lens"] is True
    assert (launch["runner"], launch["adapter_id"], launch["model"]) == (
        "claude_opus", "claude_cli", "opus",
    )
    assert launch["timeout_seconds"] == 900
    # A new identity: nothing of the dead attempt's card or worktree is reused,
    # so its files can never read as this reviewer's scope_violation.
    assert launch["reviewer_task_id"] == REVIEWER + restart_recovery.RESTART_RELAUNCH_TASK_SUFFIX
    assert "c" * 32 not in json.dumps(launch)
    assert _events(repo, REVIEWER, "retry_terminal") == 0

    assert _run(repo, launcher)["reviewers"] == []
    assert len(launcher.reviewers) == 1


def test_the_relaunch_stays_spent_when_the_relaunched_reviewer_dies_too(repo: Path) -> None:
    _target(repo)
    _reviewer(repo, pid=LIVE_PID, ticks=1)
    _reviewer(
        repo, pid=LIVE_PID, ticks=2, request_id="e" * 32,
        task_id=REVIEWER + restart_recovery.RESTART_RELAUNCH_TASK_SUFFIX,
    )
    launcher = _Launcher(repo)
    reply = _run(repo, launcher)
    assert launcher.reviewers == []
    assert {item["reason"] for item in reply["skipped"]} == {"relaunch_already_spent"}


def test_two_dead_attempts_of_one_lens_get_one_relaunch(repo: Path) -> None:
    _target(repo)
    _reviewer(repo, pid=LIVE_PID, ticks=1)
    _reviewer(repo, pid=LIVE_PID, ticks=2, request_id="e" * 32, task_id=REVIEWER + "-lanefb")
    launcher = _Launcher(repo)
    _run(repo, launcher)
    assert len(launcher.reviewers) == 1


@pytest.mark.parametrize("ticks", [LIVE_TICKS, None], ids=["match", "unknown"])
def test_live_or_unproven_reviewer_is_never_relaunched_however_old(
    repo: Path, ticks: int | None
) -> None:
    _target(repo)
    _reviewer(repo, pid=LIVE_PID, ticks=ticks, timestamp="2020-01-01T00:00:00+00:00")
    launcher = _Launcher(repo)
    assert _run(repo, launcher)["ok"] is True
    assert launcher.reviewers == []


def test_reviewer_already_settled_by_the_reconciler_is_still_relaunched(repo: Path) -> None:
    _target(repo)
    _reviewer(
        repo, pid=LIVE_PID, ticks=1, state="worker_failed",
        error="supervisor_incomplete:state=running",
    )
    launcher = _Launcher(repo)
    _run(repo, launcher)
    assert len(launcher.reviewers) == 1


def test_a_lens_the_target_does_not_require_is_not_relaunched(repo: Path) -> None:
    _target(repo, lenses=("correctness",))
    _reviewer(repo, pid=LIVE_PID, ticks=1)
    launcher = _Launcher(repo)
    reply = _run(repo, launcher)
    assert launcher.reviewers == []
    assert reply["skipped"][0]["reason"] == "lens_not_required"


def test_a_lens_the_manager_added_to_the_chain_is_required(repo: Path) -> None:
    _target(repo, lenses=("correctness",))
    _reviewer(repo, pid=LIVE_PID, ticks=1)
    db_path = task_store.storage_readiness(repo).canonical_db
    chain = review_lifecycle.create_or_replay_chain(
        db_path, target_task_id=TARGET, target_request_id=TARGET_REQUEST, claim_epoch=3,
        packet_sha256="1" * 64, candidate_sha256="2" * 64,
    )
    review_orchestrator.bind_lens_plan(
        db_path, chain_id=chain.chain_id, lenses=("correctness", "security")
    )
    launcher = _Launcher(repo)
    _run(repo, launcher)
    assert [launch["lens"] for launch in launcher.reviewers] == ["security"]


def test_reviewer_killed_during_preparation_is_relaunched_after_reservation_recovery(
    repo: Path,
) -> None:
    _target(repo)
    _append(
        repo, request_id="c" * 32, task_id=REVIEWER, runner="claude_opus", topic="quality_review",
        adapter_id="claude_cli", model="opus", state="starting", timeout_seconds=900,
        owner_pid=LIVE_PID, owner_pid_start_ticks=1, reviewer_claim_epoch=1,
        reservation_expires_at_epoch=time.time() + 600,
        quality_review_attempt={
            "target_request_id": TARGET_REQUEST, "target_task_id": TARGET,
            "lens": "security", "target_claim_epoch": "3",
        },
    )
    # The real recovery, as the reconciler runs it before any bootstrap.
    recovery = process_launcher.ProcessManager(repo=repo, isolation_enabled=False)
    recovery._reconcile_expired_starting_reservations()
    row = recovery._latest_by_request()["c" * 32]
    assert (row["state"], row["blocked_reason"]) == ("blocked", "reservation_owner_dead")

    launcher = _Launcher(repo)
    _run(repo, launcher)
    (launch,) = launcher.reviewers
    assert (launch["lens"], launch["model"], launch["timeout_seconds"]) == ("security", "opus", 900)
    _run(repo, launcher)
    assert len(launcher.reviewers) == 1


# --- workers -----------------------------------------------------------------


def test_lost_worker_is_marked_process_lost_and_relaunched_once(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _worker(repo, pid=LIVE_PID, ticks=1, status={"state": "running"})
    launcher = _Launcher(repo)
    retried: list[tuple[str, str, str]] = []
    retry = core.retry_terminal_task

    def _spy(task_id: str, request_id: str, substatus: str, **kwargs: Any) -> dict[str, Any]:
        blocked = _card(repo, task_id)
        assert (blocked["status"], blocked["terminal_substatus"]) == ("blocked", "process_lost")
        retried.append((task_id, request_id, substatus))
        return retry(task_id, request_id, substatus, **kwargs)

    monkeypatch.setattr(core, "retry_terminal_task", _spy)

    first = _run(repo, launcher)

    assert first["ok"] is True, first
    (outcome,) = first["workers"]
    assert (outcome["marked"], outcome["state"]) == ("process_lost", "relaunched")
    assert retried == [(WORKER, WORKER_REQUEST, "process_lost")]
    assert [launch["task_id"] for launch in launcher.workers] == [WORKER]
    assert launcher.workers[0]["timeout_seconds"] == 600
    card = _card(repo, WORKER)
    assert card["status"] == "pending"
    assert card["terminal_retry"]["terminal_substatus"] == "process_lost"
    assert card["terminal_retry"]["actor"] == task_reconciler.OPERATIONAL_RETRY_ACTOR

    assert _run(repo, launcher)["workers"] == []
    assert len(launcher.workers) == 1
    assert _events(repo, WORKER, "terminal_failure") == 1
    assert _events(repo, WORKER, "retry_terminal") == 1


@pytest.mark.parametrize("ticks", [LIVE_TICKS, None], ids=["match", "unknown"])
def test_live_worker_is_never_touched(repo: Path, ticks: int | None) -> None:
    _worker(repo, pid=LIVE_PID, ticks=ticks, status={"state": "running"})
    before = _card(repo, WORKER)
    launcher = _Launcher(repo)
    assert _run(repo, launcher)["workers"] == []
    assert _card(repo, WORKER) == before
    assert launcher.workers == []


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ({"state": "exited", "exit_code": 0}, "finished_left_to_finalizer"),
        (
            {"state": "running", "child_pid": LIVE_PID, "child_pid_start_ticks": LIVE_TICKS},
            "child_process_alive",
        ),
    ],
)
def test_finished_or_still_running_work_is_not_lost(
    repo: Path, status: dict[str, Any], reason: str
) -> None:
    _worker(repo, pid=LIVE_PID, ticks=1, status=status)
    before = _card(repo, WORKER)
    reply = _run(repo, _Launcher(repo))
    assert reply["workers"] == []
    assert reply["skipped"] == [{"request_id": WORKER_REQUEST, "reason": reason}]
    assert _card(repo, WORKER) == before


def test_spent_automatic_retry_leaves_the_lost_worker_blocked(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _worker(repo, pid=LIVE_PID, ticks=1)
    monkeypatch.setattr(core, "automatic_retries_since", lambda *_a, **_k: 1)
    launcher = _Launcher(repo)
    (outcome,) = _run(repo, launcher)["workers"]
    assert (outcome["state"], outcome["reason"]) == ("marked_only", "automatic_retry_already_spent")
    assert launcher.workers == []
    assert _card(repo, WORKER)["worker_status"] == "process_lost"


def test_refused_launch_returns_the_card_to_blocked_and_is_reported(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _worker(repo, pid=LIVE_PID, ticks=1)
    launcher = _Launcher(repo)
    monkeypatch.setattr(
        launcher, "launch", lambda **_kwargs: {"ok": False, "error": "concurrency_limit_reached"}
    )
    reply = _run(repo, launcher)
    assert reply["ok"] is False
    assert "concurrency_limit_reached" in reply["errors"][0]
    assert _card(repo, WORKER)["status"] == "blocked"


def test_server_startup_marks_the_lost_worker_before_the_reconciler_settles_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _worker(repo, pid=LIVE_PID, ticks=1, status={"state": "running"})
    metadata = repo / "metadata.json"
    metadata.write_text("{}", encoding="utf-8")
    # ``metadata_path`` is what makes the reconciling constructor finalize a row.
    _append(
        repo, request_id=WORKER_REQUEST, task_id=WORKER, runner="worker_runner", topic="work",
        state="running", pid=LIVE_PID, pid_start_ticks=1, metadata_path=str(metadata),
        supervisor_status_path=str(repo / "supervisor.json"),
    )
    settled: list[str] = []

    def _ensure_started(root: Path) -> None:
        process_launcher.ProcessManager(repo=root)
        settled.append(_card(repo, WORKER)["worker_status"])

    monkeypatch.setattr(task_reconciler, "ensure_started", _ensure_started)
    server._start_task_reconciler_safely(repo)
    assert settled == ["process_lost"]

    launcher = _Launcher(repo)
    first = _run(repo, launcher)
    assert [item["state"] for item in first["workers"]] == ["relaunched"], first
    assert _run(repo, launcher)["workers"] == []
    assert len(launcher.workers) == 1
    assert _events(repo, WORKER, "terminal_failure") == 1
    assert _events(repo, WORKER, "retry_terminal") == 1


def test_every_lost_worker_is_marked_before_the_first_manager_is_built(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marked: list[str] = []
    seen_at_first_build: list[list[str]] = []
    builds: list[int] = []

    def _mark(_observer: Any, row: Any) -> str:
        marked.append(str(row["request_id"]))
        return ""

    def _manager() -> Any:
        if not builds:
            seen_at_first_build.append(list(marked))
        builds.append(1)
        return object()

    monkeypatch.setattr(task_reconciler, "OPERATIONAL_RETRY_RELAUNCH_CAPACITY", 4)
    monkeypatch.setattr(restart_recovery, "_mark_lost", _mark)
    monkeypatch.setattr(restart_recovery, "_retry_refusal", lambda *_a: "")
    monkeypatch.setattr(core, "retry_terminal_task", lambda *_a, **_k: {"ok": True})
    monkeypatch.setattr(
        task_reconciler, "_operational_launch",
        lambda _launcher, task_id, *_a: {"ok": True, "request_id": task_id + "-relaunch"},
    )
    rows = [
        {"request_id": "1" * 32, "task_id": "LOST_ONE", "runner": "r", "topic": "t"},
        {"request_id": "2" * 32, "task_id": "LOST_TWO", "runner": "r", "topic": "t"},
    ]
    observer = restart_recovery._LedgerObserver(repo)

    reply = restart_recovery._act(observer, restart_recovery._Lost(workers=rows), _manager)

    assert seen_at_first_build == [["1" * 32, "2" * 32]]
    assert [item["state"] for item in reply["workers"]] == ["relaunched", "relaunched"]
    assert reply["ok"] is True, reply


# --- bootstrap ---------------------------------------------------------------


def test_bootstrap_reports_the_pass_and_survives_its_failure(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    readiness = task_store.storage_readiness(repo)
    health = core._bootstrap_task_health(repo, readiness)
    assert health["restart_recovery"]["state"] == "ran"

    def _broken(_observer: Any) -> Any:
        raise RuntimeError("ledger broken")

    monkeypatch.setattr(restart_recovery, "find_lost", _broken)
    health = core._bootstrap_task_health(repo, readiness)
    assert health["ok"] is True
    assert health["restart_recovery"]["ok"] is False
    assert "ledger broken" in health["restart_recovery"]["errors"][0]


def test_bootstrap_never_waits_for_a_slow_relaunch(repo: Path) -> None:
    _target(repo)
    _reviewer(repo, pid=LIVE_PID, ticks=1)
    release = threading.Event()
    launcher = _Launcher(repo)
    launch = launcher.launch_quality_reviewer

    def _slow(**kwargs: Any) -> dict[str, Any]:
        assert release.wait(30)
        return launch(**kwargs)

    launcher.launch_quality_reviewer = _slow  # type: ignore[method-assign]
    reply = restart_recovery.bootstrap_pass(repo, manager=launcher, wait_seconds=0.05)
    assert reply["state"] == "running"
    assert restart_recovery.bootstrap_pass(repo, manager=launcher)["state"] == "running"
    thread = restart_recovery._RUNNING[str(repo)]
    # A reload exits gracefully and must not cut a retry off from its launch.
    assert thread.daemon is False
    release.set()
    thread.join(30)
    assert restart_recovery._RUNNING == {}
    later = restart_recovery.bootstrap_pass(repo, manager=launcher)
    assert later["reviewers"] == []
    assert [item["state"] for item in later["last"]["reviewers"]] == ["relaunched"]
    assert len(launcher.reviewers) == 1


def test_closed_write_gate_skips_the_pass(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _worker(repo, pid=LIVE_PID, ticks=1)
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "0")
    assert restart_recovery.bootstrap_pass(repo)["reason"] == "writes_disabled"
    assert _card(repo, WORKER)["status"] == "processing"


# --- safe_to_reload ----------------------------------------------------------


def _tree(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): (
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
        )
        for path in sorted(root.rglob("*"))
        # SQLite's own reader bookkeeping, not repository state.
        if not path.name.endswith(("-shm", "-wal"))
    }


def test_resource_status_lists_what_a_restart_would_kill_and_writes_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    monkeypatch.setattr(hub_resource_queue, "status_reply", lambda *_a: {"ok": True})
    _target(repo)
    _reviewer(repo, pid=LIVE_PID, ticks=LIVE_TICKS)
    _worker(repo, pid=LIVE_PID, ticks=LIVE_TICKS)
    job = repo / accept_job.JOB_ROOT / "job"
    job.mkdir(parents=True)
    (job / accept_job.JOB_FILE).write_text(json.dumps({"accept_job_id": "aj-1"}), encoding="utf-8")
    assert restart_recovery.host_validation_stage.claim_running(job)
    states = {"running": "running", "lost": host_job.STATE_LOST}
    monkeypatch.setattr(host_job, "_job_records", lambda _root: [(0.0, name) for name in states])
    monkeypatch.setattr(host_job, "_list_row", lambda _root, name, _mtime: {"state": states[name]})
    before = _tree(repo)

    reply = server.aiworkhub_manager_resource_status()["safe_to_reload"]

    assert _tree(repo) == before
    assert reply["safe"] is False
    assert reply["accept_jobs"]["ids"] == ["aj-1"]
    assert reply["workers"]["ids"] == [WORKER_REQUEST]
    assert reply["reviewers"]["ids"] == ["c" * 32]
    assert reply["host_jobs"]["ids"] == ["running"]


def test_idle_repository_is_safe_and_dead_processes_do_not_count(repo: Path) -> None:
    _worker(repo, pid=LIVE_PID, ticks=1)
    reply = restart_recovery.safe_to_reload(repo)
    assert reply["safe"] is True, reply
    assert all(
        reply[name]["count"] == 0
        for name in (
            "accept_jobs", "accepts_in_flight", "workers", "finalizations", "reviewers", "host_jobs",
        )
    )


def test_unreadable_section_is_never_safe_and_ids_are_bounded(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _unreadable(*_args: Any) -> Any:
        raise OSError("denied")

    monkeypatch.setattr(host_job, "_job_records", _unreadable)
    reply = restart_recovery.safe_to_reload(repo)
    assert reply["safe"] is False
    assert reply["host_jobs"]["count"] is None and "denied" in reply["host_jobs"]["error"]
    listed = restart_recovery._listing([str(number) for number in range(50)])
    assert listed["count"] == 50 and len(listed["ids"]) == restart_recovery.MAX_IDS
    assert listed["truncated"] is True


# --- identity of provider and supervisor -------------------------------------


def test_identity_is_lost_only_when_provider_and_supervisor_are_both_gone() -> None:
    verdict = restart_recovery._event_verdict
    mismatch = process_identity.PidIdentityVerdict.MISMATCH
    dead_supervisor = {"pid": LIVE_PID, "pid_start_ticks": 1}
    dead_provider = {"provider_pid": LIVE_PID, "provider_pid_start_ticks": 1}
    live_provider = {"provider_pid": LIVE_PID, "provider_pid_start_ticks": LIVE_TICKS}
    live_supervisor = {"pid": LIVE_PID, "pid_start_ticks": LIVE_TICKS}
    live_owner = {"owner_pid": LIVE_PID, "owner_pid_start_ticks": LIVE_TICKS}
    assert verdict({**dead_provider, **dead_supervisor}) is mismatch
    assert verdict({**dead_provider, **live_supervisor}) is not mismatch
    assert verdict({**live_provider, **dead_supervisor}) is not mismatch
    # The owner speaks only when neither provider nor supervisor was recorded.
    assert verdict({**dead_supervisor, **live_owner}) is mismatch
    assert verdict(live_owner) is not mismatch
    assert verdict({"owner_pid": LIVE_PID, "owner_pid_start_ticks": 1}) is mismatch
    assert verdict({}) is None


def test_worker_whose_provider_died_under_a_live_supervisor_is_not_lost(repo: Path) -> None:
    _worker(
        repo, pid=LIVE_PID, ticks=LIVE_TICKS, status={"state": "running"},
        provider_pid=LIVE_PID, provider_pid_start_ticks=1,  # recycled: proven gone
    )
    before = _card(repo, WORKER)
    launcher = _Launcher(repo)

    reply = _run(repo, launcher)

    assert reply["ok"] is True, reply
    assert reply["workers"] == []
    assert launcher.workers == []
    assert _card(repo, WORKER) == before
    assert _events(repo, WORKER, "terminal_failure") == 0
    assert _events(repo, WORKER, "retry_terminal") == 0
    observer = restart_recovery._LedgerObserver(repo)
    row = restart_recovery._merged_row(
        observer, WORKER_REQUEST, observer._latest_by_request()[WORKER_REQUEST]
    )
    assert row["provider_pid_start_ticks"] == 1
    assert restart_recovery._not_lost_reason(row).startswith("identity_")


# --- a report the review chain already holds ---------------------------------


def _complete_lens_actions(db_path: Path, lens: str, action_types: tuple[str, ...]) -> None:
    """Drive the real chain store: complete ``lens``'s actions, defer every other."""
    now = datetime.now(timezone.utc)
    owner, token = "restart-recovery-test", "lease"
    done: set[str] = set()
    for _ in range(64):
        action = review_lifecycle.reserve_next_action(
            db_path, owner=owner, lease_token=token, now=now, lease_seconds=600
        )
        assert action is not None
        if action.lens == lens and action.action_type in action_types:
            assert review_lifecycle.complete_action(
                db_path, action_id=action.action_id, owner=owner, lease_token=token, now=now,
                receipt={
                    "action_id": action.action_id, "action_type": action.action_type,
                    "lens": action.lens,
                },
            )
            done.add(action.action_type)
            if done == set(action_types):
                return
        else:
            assert review_lifecycle.defer_action(
                db_path, action_id=action.action_id, owner=owner, lease_token=token, now=now
            )
    raise AssertionError(f"{lens} actions {action_types} were never reserved")


@pytest.mark.parametrize(
    ("completed", "relaunches"),
    [(("launch", "accept"), 0), (("launch",), 1)],
    ids=["report_accepted", "launched_only"],
)
def test_a_lens_whose_report_the_chain_already_holds_is_not_relaunched(
    repo: Path, completed: tuple[str, ...], relaunches: int
) -> None:
    _target(repo)
    # Killed after its report reached the chain; the ledger row never settled.
    _reviewer(repo, pid=LIVE_PID, ticks=1)
    db_path = task_store.storage_readiness(repo).canonical_db
    review_lifecycle.create_or_replay_chain(
        db_path, target_task_id=TARGET, target_request_id=TARGET_REQUEST, claim_epoch=3,
        packet_sha256="1" * 64, candidate_sha256="2" * 64,
    )
    _complete_lens_actions(db_path, "security", completed)
    launcher = _Launcher(repo)

    reply = _run(repo, launcher)

    assert reply["ok"] is True, reply
    assert len(launcher.reviewers) == relaunches
    if not relaunches:
        assert reply["skipped"] == [{"request_id": "c" * 32, "reason": "lens_already_reported"}]


def test_an_unreadable_chain_falls_through_to_the_ledger_checks(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _target(repo)
    _reviewer(repo, pid=LIVE_PID, ticks=1)
    db_path = task_store.storage_readiness(repo).canonical_db
    review_lifecycle.create_or_replay_chain(
        db_path, target_task_id=TARGET, target_request_id=TARGET_REQUEST, claim_epoch=3,
        packet_sha256="1" * 64, candidate_sha256="2" * 64,
    )

    def _tampered(*_args: Any) -> Any:
        raise review_lifecycle.ReviewLifecycleError("descriptor_tamper")

    monkeypatch.setattr(review_lifecycle, "completed_receipts_for_chain", _tampered)
    launcher = _Launcher(repo)
    _run(repo, launcher)
    assert [launch["lens"] for launch in launcher.reviewers] == ["security"]


# --- accepts and finalizations a restart would kill --------------------------


def _accept_key(task_id: str) -> str:
    return process_launcher_accept_review._accept_in_flight_key(task_id, "f" * 32)


def _accept_marker(task_id: str, pid: int, ticks: int | None) -> dict[str, Any]:
    return {
        "schema_id": process_launcher_accept_review.ACCEPT_IN_FLIGHT_SCHEMA_ID,
        "task_id": task_id, "request_id": "f" * 32, "pid": pid, "pid_start_ticks": ticks,
        "started_at": "2026-12-01T00:00:00+00:00", "phase": "claimed",
        "updated_at": "2026-12-01T00:00:00+00:00",
    }


def _accept_marker_file(repo: Path, stem: str, body: bytes | dict[str, Any]) -> Path:
    directory = Path(restart_recovery._LedgerObserver(repo).process_dir)
    directory = directory / process_launcher_accept_review._ACCEPT_IN_FLIGHT_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{stem}.json"
    path.write_bytes(body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))
    return path


def test_accept_held_by_another_live_process_is_listed_and_not_safe(repo: Path) -> None:
    parent = os.getppid()
    ticks = process_identity._pid_start_ticks(parent)
    _accept_marker_file(repo, _accept_key("PARENT_ACCEPT"), _accept_marker("PARENT_ACCEPT", parent, ticks))
    reply = restart_recovery.safe_to_reload(repo)
    assert reply["accepts_in_flight"]["ids"] == ["PARENT_ACCEPT"]
    assert reply["safe"] is False


def test_accept_marker_is_listed_only_while_its_holder_is_live(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = process_launcher_accept_review._ACCEPT_IN_FLIGHT_HELD
    _accept_marker_file(repo, _accept_key("REUSED_PID"), _accept_marker("REUSED_PID", LIVE_PID, 1))
    own = _accept_key("OWN_ACCEPT")
    _accept_marker_file(repo, own, _accept_marker("OWN_ACCEPT", LIVE_PID, LIVE_TICKS))
    assert restart_recovery.safe_to_reload(repo)["accepts_in_flight"]["ids"] == []
    monkeypatch.setitem(held, own, {"task_id": "OWN_ACCEPT"})
    assert restart_recovery.safe_to_reload(repo)["accepts_in_flight"]["ids"] == ["OWN_ACCEPT"]


def test_unreadable_accept_marker_is_named_by_stem_and_bookkeeping_is_not_a_marker(
    repo: Path,
) -> None:
    stem = _accept_key("BAD_ACCEPT")
    path = _accept_marker_file(repo, stem, b"{not json")
    (path.parent / process_launcher_accept_review._ACCEPT_IN_FLIGHT_EVENTS_NAME).write_text(
        "{}\n", encoding="utf-8"
    )
    (path.parent / process_launcher_accept_review._ACCEPT_IN_FLIGHT_LOCK_NAME).write_bytes(b"")
    reply = restart_recovery.safe_to_reload(repo)
    assert reply["accepts_in_flight"]["ids"] == [stem]
    assert reply["safe"] is False


def _status_file(root: Path, name: str, payload: dict[str, Any]) -> str:
    path = root / name
    with os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600), "w") as handle:
        json.dump(payload, handle)
    return str(path)


def _finalizing_row(
    root: Path, name: str, *, request_id: str, task_id: str, state: str = "finalizing",
    ticks: int = LIVE_TICKS, beat: float | None = None, topic: str = "work",
) -> None:
    section = {
        "pid": LIVE_PID, "pid_start_ticks": ticks,
        "heartbeat_at_epoch": time.time() if beat is None else beat,
    }
    status = {
        "state": "exited", "exit_code": 0,
        process_launcher.FINALIZER_STATUS_SECTION: section,
    }
    path = _status_file(root, f"{name}.json", status)
    _append(
        root, request_id=request_id, task_id=task_id, runner="worker_runner", topic=topic,
        adapter_id="claude_cli", model="opus", state=state, pid=LIVE_PID, pid_start_ticks=1,
        timeout_seconds=600, supervisor_status_path=path,
    )


def test_exited_worker_with_a_live_finalizer_is_listed_and_stale_or_dead_ones_are_not(
    repo: Path,
) -> None:
    _finalizing_row(repo, "fresh", request_id="1" * 32, task_id="FIN_FRESH")
    _finalizing_row(repo, "stale", request_id="2" * 32, task_id="FIN_STALE", beat=time.time() - 10**6)
    _finalizing_row(repo, "dead", request_id="3" * 32, task_id="FIN_DEAD", ticks=1)
    reply = restart_recovery.safe_to_reload(repo)
    assert reply["finalizations"]["ids"] == ["1" * 32]
    assert reply["safe"] is False


def test_reviewer_with_a_live_finalizer_is_listed(repo: Path) -> None:
    _finalizing_row(
        repo, "reviewer", request_id="4" * 32, task_id=REVIEWER, state="running",
        topic="quality_review",
    )
    assert restart_recovery.safe_to_reload(repo)["finalizations"]["ids"] == ["4" * 32]


def test_supervisor_status_is_read_only_for_rows_that_can_be_pending(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished = sorted(process_launcher.TERMINAL_PROCESS_STATES)[0]
    done = _status_file(repo, "done.json", {"state": "exited", "exit_code": 0})
    for number in range(40):
        _append(
            repo, request_id=f"{number:032x}", task_id=f"DONE_{number}", runner="worker_runner",
            topic="work", adapter_id="claude_cli", model="opus", state=finished,
            pid=LIVE_PID, pid_start_ticks=1, timeout_seconds=600, supervisor_status_path=done,
        )
    _finalizing_row(repo, "pending", request_id="a" * 32, task_id="PENDING")
    reads: list[str] = []
    real = process_launcher.read_supervisor_status

    def _counting(path: Path) -> dict[str, Any]:
        reads.append(str(path))
        return real(path)

    monkeypatch.setattr(process_launcher, "read_supervisor_status", _counting)
    reply = restart_recovery.safe_to_reload(repo)
    assert len(reads) == 1, reads
    assert reply["finalizations"]["ids"] == ["a" * 32]
