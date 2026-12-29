"""Audit of the background and automatic accept.

Every ``xfail`` below is one proven defect: strict, naming the exact exception, and
paired with a plain control that runs the same setup on an input that already works.
The last block holds passing tests for risky branches no other test covers.
"""

from __future__ import annotations

import contextlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_commit, accept_job, auto_accept_lane, core
from aiworkhub import host_validation_stage as hvs

TASK = "TASK-AUDIT-1"
REQUEST = "req-audit-1"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# 1. accept_job.run_job: the outcome wake
# ---------------------------------------------------------------------------


def _claimed_job(tmp_path: Path) -> tuple[Path, str]:
    directory = tmp_path / "job"
    directory.mkdir()
    token = hvs.claim_running(directory)
    assert token
    return directory, token


def _run_job(directory: Path, token: str) -> None:
    accept_job.run_job(
        directory, token, "aj-audit", REQUEST, TASK, "d" * 64,
        lambda: {"ok": True, "accepted": True},
    )


def test_control_run_job_stores_result_and_callback_when_the_wake_is_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(core, "enqueue_decision_wake", lambda *a, **k: {"enqueued": True})
    directory, token = _claimed_job(tmp_path)
    _run_job(directory, token)
    assert (directory / hvs.RESULT_FILE).is_file()
    assert hvs._read_json(directory / accept_job.CALLBACK_FILE) == {"enqueued": True}
    assert not (directory / hvs.RUNNING_FILE).exists()


@pytest.mark.xfail(
    strict=True,
    raises=RuntimeError,
    reason=(
        "AUDIT medium src/aiworkhub/accept_job.py:1418 deliver_outcome is not guarded: a"
        " failing core.enqueue_decision_wake (locked callback database) escapes run_job's"
        " thread after result.json is stored, so callback.json is never written and the"
        " manager is never woken for the finished accept; the one caller is"
        " accept_job._start_thread"
    ),
)
def test_run_job_records_a_failed_wake_instead_of_losing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def locked(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(core, "enqueue_decision_wake", locked)
    directory, token = _claimed_job(tmp_path)
    _run_job(directory, token)
    assert (directory / hvs.RESULT_FILE).is_file()
    # The wake failed: the job must say so durably, so the outcome is not silently unannounced.
    assert (directory / accept_job.CALLBACK_FILE).is_file()
    assert not (directory / hvs.RUNNING_FILE).exists()


# ---------------------------------------------------------------------------
# 2. auto_accept_lane.AutoAcceptRunner.submit: a reservation nothing leaves
# ---------------------------------------------------------------------------


def _attempt_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE task_events(task_id TEXT, event TEXT, runner TEXT, "
        "payload_json TEXT, created_at TEXT)"
    )
    return conn


def _settle(conn: sqlite3.Connection, runner: Any, chain_id: int = 1) -> Any:
    decision = auto_accept_lane.settle(
        conn, runner, chain_id=chain_id, task_id=TASK, request_id=REQUEST,
        enabled=True, now=_now(), claim_epoch="1",
    )
    conn.commit()
    return decision


class _ExplodingPool:
    """A pool that cannot start a worker, as ``ThreadPoolExecutor`` when threads run out."""

    def submit(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("can't start new thread")

    def shutdown(self, wait: bool = True) -> None:
        return None


def _never_eligible(_manager: Any, *, request_id: str, task_id: str) -> None:
    return None  # an unavailable packet: the attempt ends refused, no accept runs


def test_control_runner_that_started_its_attempt_settles_to_manager_ready(
    tmp_path: Path,
) -> None:
    conn = _attempt_conn()
    runner = auto_accept_lane.AutoAcceptRunner(packet_fn=_never_eligible)
    try:
        assert _settle(conn, runner).action == auto_accept_lane.ACTION_SUBMIT
        assert runner.submit(
            1, object(), repo=tmp_path, task_id=TASK, request_id=REQUEST,
            begin_fn=lambda: None,
        )
        assert runner.wait(30)
        assert _settle(conn, runner).action == auto_accept_lane.ACTION_MANAGER_READY
    finally:
        runner.shutdown()


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/auto_accept_lane.py:945 submit() leaves the chain reserved"
        " when the pool raises, so settle() answers defer for it on every later drain pass and"
        " the clean card never reaches the manager until the process restarts; the caller is"
        " review_orchestrator._auto_accept_projection (runner.submit, line 4920)"
    ),
)
def test_failed_submit_does_not_leave_the_chain_deferred_forever(tmp_path: Path) -> None:
    conn = _attempt_conn()
    runner = auto_accept_lane.AutoAcceptRunner(packet_fn=_never_eligible)
    runner._executor = _ExplodingPool()  # type: ignore[assignment]
    assert _settle(conn, runner).action == auto_accept_lane.ACTION_SUBMIT
    with contextlib.suppress(RuntimeError):
        runner.submit(
            1, object(), repo=tmp_path, task_id=TASK, request_id=REQUEST,
            begin_fn=lambda: None,
        )
    assert _settle(conn, runner).action != auto_accept_lane.ACTION_DEFER


# ---------------------------------------------------------------------------
# 3. auto_accept_lane.load_config: a BOM silently switches the lane off
# ---------------------------------------------------------------------------

_CONFIG_BODY = b'{"enabled": true}'


def _write_config(repo: Path, payload: bytes) -> None:
    path = auto_accept_lane.config_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def test_control_load_config_reads_a_plain_utf8_opt_in(tmp_path: Path) -> None:
    _write_config(tmp_path, _CONFIG_BODY)
    assert auto_accept_lane.load_config(tmp_path)["enabled"] is True


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/auto_accept_lane.py:216 the config is decoded as plain utf-8,"
        " so a file saved with a UTF-8 BOM (Windows PowerShell 5.1 Set-Content/Out-File,"
        " old Notepad) reads as config_invalid_json and the owner's opt-in is ignored; the"
        " caller is review_orchestrator.py:4830 (lane_enabled)"
    ),
)
def test_load_config_accepts_a_utf8_bom(tmp_path: Path) -> None:
    _write_config(tmp_path, b"\xef\xbb\xbf" + _CONFIG_BODY)
    assert auto_accept_lane.load_config(tmp_path)["enabled"] is True


# ---------------------------------------------------------------------------
# 4. auto_accept_lane.attempt_may_run: a full table scan per deferred callback
# ---------------------------------------------------------------------------


def _vm_steps(conn: sqlite3.Connection, call: Any) -> int:
    steps = [0]

    def tick() -> int:
        steps[0] += 1
        return 0

    conn.set_progress_handler(tick, 1)
    try:
        call()
    finally:
        conn.set_progress_handler(None, 0)
    return steps[0]


def _attempt_table(rows: int) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    auto_accept_lane.ensure_attempt_table(conn)
    now = _now()
    for chain in range(1, rows + 1):
        assert auto_accept_lane.claim_attempt(
            conn, chain_id=chain, task_id=f"T{chain}", request_id=f"r{chain}", owner="o",
            now=now,
        )
    conn.commit()
    return conn


def test_control_attempt_may_run_answers_for_a_known_and_an_unknown_chain() -> None:
    conn = _attempt_table(20)
    assert auto_accept_lane.attempt_may_run(conn, 5, _now()) is True
    assert auto_accept_lane.attempt_may_run(conn, 999, _now()) is False


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/auto_accept_lane.py:1380 attempted_chain_ids reads EVERY chain"
        " id of the ever-growing attempt table to answer for one chain, so each deferred"
        " review callback costs O(rows) database work (about 100x the VM steps at 2000 rows"
        " as at 20); the caller is callback_store._review_chain_state (line 3599)"
    ),
)
def test_attempt_may_run_cost_does_not_grow_with_the_table() -> None:
    small, large = _attempt_table(20), _attempt_table(2000)
    now = _now()
    small_steps = _vm_steps(small, lambda: auto_accept_lane.attempt_may_run(small, 5, now))
    large_steps = _vm_steps(large, lambda: auto_accept_lane.attempt_may_run(large, 5, now))
    assert large_steps <= small_steps * 3, (small_steps, large_steps)


# ---------------------------------------------------------------------------
# 5. auto_accept_lane.build_review_packet: the same card read twice per packet
# ---------------------------------------------------------------------------


class _PreviewManager:
    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def accept_preview(self, request_id: str, task_id: str, **_kw: Any) -> dict[str, Any]:
        return {"evaluated": True}


def _count_card_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[int], dict[str, Any]]:
    from aiworkhub import completion_inbox, task_store

    reads = [0]

    def get_task(_repo: Any, _task_id: str) -> dict[str, Any]:
        reads[0] += 1
        return {"title": "card"}

    monkeypatch.setattr(task_store, "get_task", get_task)
    monkeypatch.setattr(
        completion_inbox, "review_packet", lambda *_a, **_k: {"ok": True, "gates": {}}
    )
    monkeypatch.setattr(
        auto_accept_lane.returned_test_guard, "returned_test_section", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        auto_accept_lane.recent_accept_clobber, "packet_section", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        auto_accept_lane.auto_accept_earned_autonomy, "packet_verdict", lambda *_a, **_k: None
    )
    packet = auto_accept_lane.build_review_packet(
        _PreviewManager(tmp_path), request_id=REQUEST, task_id=TASK
    )
    return reads, packet


def test_control_build_review_packet_carries_the_amendment_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads, packet = _count_card_reads(tmp_path, monkeypatch)
    assert reads[0] >= 1
    assert packet[auto_accept_lane.PACKET_AUTO_SCOPE_TESTS] == []


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/auto_accept_lane.py:538,550 returned_test_packet_facts and"
        " auto_scope_packet_facts each call task_store.get_task for the same card: two card"
        " reads per review packet where one is enough; the caller is"
        " review_orchestrator._auto_accept_projection via AutoAcceptRunner.packet_fn"
    ),
)
def test_build_review_packet_reads_the_card_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads, _packet = _count_card_reads(tmp_path, monkeypatch)
    assert reads[0] == 1, reads[0]


# ---------------------------------------------------------------------------
# Passing tests for risky branches no other test covers
# ---------------------------------------------------------------------------


def _eligible_packet() -> dict[str, Any]:
    return {
        "ok": True,
        "gates": {
            "quality_gate_passed": True,
            "worker_mcp_gate": {"present": True, "satisfied": True},
            "destructive_diff_checks": [],
        },
        "review": {
            "lenses": [
                {"lens": "correctness", "selected": True, "usable": True,
                 "required": True, "finding_count": 0},
            ],
            "findings": [],
        },
        "accept_preview": {"evaluated": True, "blocked": False, "blockers": []},
        "risk": {"effective_tier": "low", "required_reviewer_lenses": ["correctness"]},
        "diff": {"changed_paths": ["src/a.py"], "changed_path_count": 1},
        auto_accept_lane.PACKET_AUTO_SCOPE_TESTS: [],
    }


def test_eligibility_accepts_a_clean_low_risk_packet() -> None:
    assert auto_accept_lane.eligibility(_eligible_packet()) == (True, [])


def test_eligibility_holds_a_packet_the_card_declared_high() -> None:
    packet = _eligible_packet()
    packet["risk"]["card_declared_risk_tier"] = "high"
    eligible, reasons = auto_accept_lane.eligibility(packet)
    assert not eligible
    assert any(reason.startswith(auto_accept_lane.REASON_RISK_TIER) for reason in reasons)


def test_eligibility_holds_an_unreadable_defect_count() -> None:
    packet = _eligible_packet()
    packet["review"]["lenses"][0]["finding_count"] = None
    eligible, reasons = auto_accept_lane.eligibility(packet)
    assert not eligible
    assert any(reason.startswith(auto_accept_lane.REASON_DEFECTS) for reason in reasons)


def test_eligibility_holds_a_blocked_preview_that_names_nothing() -> None:
    packet = _eligible_packet()
    packet["accept_preview"] = {"evaluated": True, "blocked": True, "blockers": []}
    eligible, reasons = auto_accept_lane.eligibility(packet)
    assert not eligible
    assert auto_accept_lane.REASON_PREVIEW_BLOCKED in reasons


def test_declared_resolves_lines_survive_crlf_objectives() -> None:
    card = {"objective": "Fix it.\r\nResolves: NF-2026-00001\r\n"}
    assert accept_commit._declared_records(card, None) == ["NF-2026-00001"]


@pytest.mark.parametrize(
    "raw",
    ["../escape.py", "C:/abs.py", "/abs.py", "a/./b.py", "a//b.py"],
)
def test_promoted_paths_refuse_paths_that_could_leave_the_repo(raw: str) -> None:
    assert accept_commit._promoted_paths([raw]) is None


def test_promoted_paths_normalize_separators_and_drop_duplicates() -> None:
    assert accept_commit._promoted_paths(["a\\b.py", "a/b.py"]) == ["a/b.py"]


@pytest.mark.parametrize(
    "relative",
    ["", "..\\x", "a/../b", "C:evil", "\\\\host\\share\\f", "/etc/passwd"],
)
def test_replay_refuses_stored_paths_that_could_leave_the_root(relative: str) -> None:
    assert accept_job._relative_path_unsafe(relative) is True
    assert accept_job._relative_path_unsafe("src/aiworkhub/a.py") is False
