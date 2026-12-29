"""NF-2026-03384: a worker whose supervisor vanished has an UNKNOWN exit, not a failed one.

After a machine restart or a killed supervisor nobody saw the worker's exit code,
and ``retry_finalization`` refused such a request with
``finalization_retry_worker_not_successful``, so a finished paid run was repeated.
These tests pin the admission rule (supervisor AND child provably dead, no
cancel/timeout/budget, no observed exit code), the two evidence tiers (with and
without the provider's final result event), the honesty of the evidence (never an
exit code 0) and the automatic-accept refusal for a candidate with no result event.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    auto_accept_lane as lane,
    process_identity,
    process_launcher,
    task_store,
    terminal_failure_classification as tfc,
    worker_workspace,
)

_REQUEST_ID = "e" * 32
_TASK_ID = "TASK_NF03384"
_RUNNER = "claude_worker_nf03384"
_TOPIC = "finalization-recovery"
_SUPERVISOR_PID = 4242
_CHILD_PID = 5252
_NOT_SUCCESSFUL = "finalization_retry_worker_not_successful"
_SUCCESS_LOG = (
    '{"type":"assistant","message":"working"}\n'
    '{"type":"result","subtype":"success","is_error":false,"result":"done"}\n'
)
_NO_RESULT_LOG = '{"type":"assistant","message":"working"}\n{"type":"assistant","message":"more"}\n'


@pytest.fixture(autouse=True)
def _isolate_runtime_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(
        "AIWORKHUB_AUDIT_LOG_PATH",
        str(tmp_path / "isolated-runtime" / "process_logs" / "audit.jsonl"),
    )
    monkeypatch.setenv("AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY", "hex:" + ("5a" * 32))
    monkeypatch.setattr(
        process_launcher.storage_retention,
        "schedule_repository_cleanup",
        lambda *_args, **_kwargs: None,
    )


class _Harness:
    def __init__(self, manager, status_path, transitions, finalized):
        self.manager = manager
        self.status_path = status_path
        self.transitions = transitions
        self.finalized = finalized

    def events(self) -> list[dict]:
        return self.manager._request_events(_REQUEST_ID)

    def record(self) -> dict:
        return json.loads(self.status_path.read_text(encoding="utf-8"))


def _harness(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    record: dict | None = None,
    stdout_log: str = _SUCCESS_LOG,
    prior_rows: tuple[dict, ...] = (),
    latest: dict | None = None,
    live_pids: tuple[int, ...] = (),
    changed: tuple[str, ...] = ("out/result.json",),
) -> _Harness:
    monkeypatch.setenv(process_launcher.ALLOW_LAUNCH_ENV, "1")
    monkeypatch.setenv(process_launcher.ALLOW_WRITES_ENV, "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    card = {"task_id": _TASK_ID, "runner": _RUNNER, "topic": _TOPIC, "status": "blocked"}
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=lambda _task_id: {"returncode": 0, "stdout": json.dumps(card), "stderr": ""},
        collision_guard=lambda **_: {"returncode": 0, "stdout": '{"collision_free":true}', "stderr": ""},
        adapter_builder=lambda **_: SimpleNamespace(
            argv=[sys.executable, "-c", "pass"], cwd=str(repo), launchable=True, reason=""
        ),
        isolation_enabled=False,
    )
    worktree_root = tmp_path / "worktrees"
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(worktree_root))
    workspace_path = worktree_root / _REQUEST_ID / "worktree"
    home_path = worktree_root / _REQUEST_ID / "home"
    (workspace_path / "out").mkdir(parents=True)
    home_path.mkdir()
    workspace = worker_workspace.WorkerWorkspace(
        request_id=_REQUEST_ID, repo=manager.repo, path=workspace_path, home=home_path,
        allowed_writes=("out/result.json",), parent_baseline={}, workspace_baseline={},
    )
    stdout_path = tmp_path / "worker.stdout.log"
    stdout_path.write_text(stdout_log, encoding="utf-8")
    status_path = manager.process_dir / f"{_REQUEST_ID}.supervisor.json"
    metadata_path = manager.process_dir / f"{_REQUEST_ID}.request.json"
    worker_workspace.write_json_0600(status_path, record or {
        "state": "running", "child_pid": _CHILD_PID, "child_pid_start_ticks": 222,
    })
    worker_workspace.write_json_0600(metadata_path, {
        "request_id": _REQUEST_ID, "task_id": _TASK_ID, "runner": _RUNNER, "topic": _TOPIC,
        "adapter_id": "claude_cli", "supervisor_status_path": str(status_path),
        "stdout_path": str(stdout_path), "stderr_path": str(tmp_path / "worker.stderr.log"),
        "workspace": workspace.as_metadata(),
    })
    identity = {
        "request_id": _REQUEST_ID, "task_id": _TASK_ID, "runner": _RUNNER, "topic": _TOPIC,
        "adapter_id": "claude_cli", "metadata_path": str(metadata_path),
        "supervisor_status_path": str(status_path), "pid": _SUPERVISOR_PID,
        "pid_start_ticks": 111, "workspace_retained": True,
    }
    for row in prior_rows:
        manager._append_event({**identity, **row})
    manager._append_event({
        **identity, "state": "worker_failed", "process_lost": True,
        "error": "process_lost:supervisor_gone_before_review", "exit_code": None,
        **(latest or {}),
    })
    # The identity probe: every pid is dead except the named live ones; real probing is unit-tested below.
    monkeypatch.setattr(
        process_identity, "_process_proven_dead", lambda pid, _ticks: pid not in live_pids
    )
    monkeypatch.setattr(worker_workspace, "changed_paths", lambda _workspace: list(changed))
    transitions: list = []
    monkeypatch.setattr(
        process_launcher.task_engine, "retry_finalize_failed",
        lambda *args, **kwargs: transitions.append((args, kwargs)) or {"ok": True, "stderr": ""},
    )
    finalized: list = []

    def finalize(request_id, supervisor_returncode=None):
        finalized.append(manager._request_events(request_id)[-1])
        return {"request_id": request_id, "task_id": _TASK_ID, "state": "review_ready",
                "workspace_retained": True, "error": ""}

    monkeypatch.setattr(manager, "_finalize_isolated_request", finalize)
    return _Harness(manager, status_path, transitions, finalized)


def _finalizing_event(harness: _Harness) -> dict:
    return next(row for row in reversed(harness.events()) if row.get("state") == "finalizing")


def _assert_no_exit_zero_claim(harness: _Harness) -> None:
    for row in harness.events():
        assert row.get("exit_code") != 0 and row.get("provider_exit_code") != 0, row
    record = harness.record()
    assert not (record.get("state") == "exited" or record.get("exit_code") == 0), record


# --------------------------------------------------------------------------- #
# the reproduction: a finished run is not repeated
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("stamped", [False, True], ids=["record_running", "record_launcher_stamped"])
def test_killed_supervisor_after_result_event_reaches_review_without_relaunch(
    monkeypatch, tmp_path, stamped
):
    record = {
        "state": "worker_failed", "finalized_by": "launcher",
        "error": "supervisor_incomplete:state=running:rc=None",
        "child_pid": _CHILD_PID, "child_pid_start_ticks": 222,
    } if stamped else None
    harness = _harness(monkeypatch, tmp_path, record=record)

    result = harness.manager.retry_finalization(_REQUEST_ID, _TASK_ID)

    assert result["ok"] is True, result
    assert result["state"] == "review_ready"
    assert result["provider_relaunched"] is False
    assert harness.transitions[0][1]["supervisor_lost"] is True
    assert harness.transitions[0][1]["host_lane"] is False
    event = _finalizing_event(harness)
    assert event["worker_exit"] == "unknown_supervisor_lost"
    assert event["result_event"] is True
    assert event["finalization_retry_provider_launched"] is False
    _assert_no_exit_zero_claim(harness)
    assert harness.record()["state"] == "worker_failed"
    assert harness.record()["finalized_by"] == "launcher"


def test_a_card_not_yet_marked_process_lost_is_admitted_the_same_way(monkeypatch, tmp_path):
    harness = _harness(monkeypatch, tmp_path, latest={"process_lost": False, "error": ""})

    result = harness.manager.retry_finalization(_REQUEST_ID, _TASK_ID)

    assert result["ok"] is True, result
    assert _finalizing_event(harness)["result_event"] is True


# --------------------------------------------------------------------------- #
# no result event: only the manager tool, only with a changed worktree
# --------------------------------------------------------------------------- #


def test_no_result_event_with_changes_needs_allow_unfinished(monkeypatch, tmp_path):
    harness = _harness(monkeypatch, tmp_path, stdout_log=_NO_RESULT_LOG)

    refused = harness.manager.retry_finalization(_REQUEST_ID, _TASK_ID)

    assert refused["ok"] is False and refused["error"] == _NOT_SUCCESSFUL
    assert harness.transitions == [] and harness.finalized == []

    admitted = harness.manager.retry_finalization(_REQUEST_ID, _TASK_ID, allow_unfinished=True)

    assert admitted["ok"] is True, admitted
    assert harness.transitions[0][1]["supervisor_lost"] is True
    event = _finalizing_event(harness)
    assert event["worker_exit"] == "unknown_supervisor_lost"
    assert event["result_event"] is False
    _assert_no_exit_zero_claim(harness)


def test_an_error_result_event_is_not_a_successful_final_result(monkeypatch, tmp_path):
    log = '{"type":"result","subtype":"error_max_turns","is_error":true}\n'
    harness = _harness(monkeypatch, tmp_path, stdout_log=log)

    result = harness.manager.retry_finalization(_REQUEST_ID, _TASK_ID)

    assert result["error"] == _NOT_SUCCESSFUL and harness.transitions == []


def test_no_result_event_and_no_changes_is_refused_as_today(monkeypatch, tmp_path):
    harness = _harness(monkeypatch, tmp_path, stdout_log=_NO_RESULT_LOG, changed=())

    result = harness.manager.retry_finalization(_REQUEST_ID, _TASK_ID, allow_unfinished=True)

    assert result["ok"] is False and result["error"] == _NOT_SUCCESSFUL
    assert harness.transitions == [] and harness.finalized == []


# --------------------------------------------------------------------------- #
# everything that is not an unknown exit stays refused
# --------------------------------------------------------------------------- #

_REFUSED = [
    pytest.param({"live_pids": (_SUPERVISOR_PID,)}, _NOT_SUCCESSFUL, id="supervisor_alive"),
    pytest.param({"live_pids": (_CHILD_PID,)}, _NOT_SUCCESSFUL, id="child_alive"),
    pytest.param(
        {"prior_rows": ({"state": "cancel_requested"},)}, _NOT_SUCCESSFUL, id="cancel_requested"
    ),
    pytest.param(
        {"prior_rows": ({"state": "timed_out"},)}, _NOT_SUCCESSFUL, id="timed_out_row"
    ),
    pytest.param(
        {"prior_rows": ({"state": "output_budget_exceeded"},)}, _NOT_SUCCESSFUL, id="over_budget_row"
    ),
    pytest.param(
        {"record": {"state": "timed_out", "child_pid": _CHILD_PID, "child_pid_start_ticks": 222}},
        _NOT_SUCCESSFUL, id="timed_out_record",
    ),
    pytest.param(
        {"record": {"state": "output_budget_exceeded", "child_pid": _CHILD_PID,
                    "child_pid_start_ticks": 222}},
        _NOT_SUCCESSFUL, id="over_budget_record",
    ),
    pytest.param(
        {"record": {"state": "cancelled", "child_pid": _CHILD_PID, "child_pid_start_ticks": 222}},
        _NOT_SUCCESSFUL, id="cancelled_record",
    ),
    pytest.param(
        {"record": {"state": "exited", "exit_code": 1, "child_pid": _CHILD_PID,
                    "child_pid_start_ticks": 222}, "latest": {"state": "finalize_failed"}},
        _NOT_SUCCESSFUL, id="real_nonzero_exit",
    ),
    pytest.param(
        {"record": {"state": "exited", "exit_code": 1, "child_pid": _CHILD_PID,
                    "child_pid_start_ticks": 222}},
        "request_not_retryable_finalization_failure:worker_failed", id="real_nonzero_exit_worker_failed",
    ),
    pytest.param(
        {"record": {"state": "running"}}, _NOT_SUCCESSFUL, id="child_never_recorded"
    ),
    pytest.param(
        {"record": {"state": "worker_failed", "finalized_by": "supervisor",
                    "child_pid": _CHILD_PID, "child_pid_start_ticks": 222}},
        _NOT_SUCCESSFUL, id="worker_failed_not_launcher_stamped",
    ),
]


@pytest.mark.parametrize(("kwargs", "expected"), _REFUSED)
@pytest.mark.parametrize("allow_unfinished", [False, True])
def test_everything_that_is_not_an_unknown_exit_is_still_refused(
    monkeypatch, tmp_path, kwargs, expected, allow_unfinished
):
    harness = _harness(monkeypatch, tmp_path, **kwargs)
    before = harness.status_path.read_bytes()

    result = harness.manager.retry_finalization(
        _REQUEST_ID, _TASK_ID, allow_unfinished=allow_unfinished
    )

    assert result["ok"] is False and result["error"] == expected, result
    assert harness.transitions == [] and harness.finalized == []
    assert harness.status_path.read_bytes() == before
    assert not any(row.get("state") == "finalizing" for row in harness.events())


def test_an_unknown_process_identity_is_not_proof_of_death():
    """The real probe: a recorded pid without start ticks reads as unknown, never dead."""
    record = {"state": "running", "child_pid": os.getpid(), "child_pid_start_ticks": None}
    identity = {"pid": os.getpid(), "pid_start_ticks": None}

    assert tfc.exit_unknown_after_supervisor_loss(record, [], identity) is False
    assert tfc.exit_unknown_after_supervisor_loss({}, [], identity) is False
    assert tfc.exit_unknown_after_supervisor_loss(None, None, None) is False


@pytest.mark.parametrize("pid", [0, -3, None, "x", True])
def test_a_missing_pid_is_never_read_as_dead(monkeypatch, pid):
    monkeypatch.setattr(process_identity, "_process_proven_dead", lambda *_args: True)
    record = {"state": "running", "child_pid": _CHILD_PID, "child_pid_start_ticks": 1}

    assert tfc.exit_unknown_after_supervisor_loss(record, [], {"pid": _SUPERVISOR_PID, "pid_start_ticks": 1})
    assert not tfc.exit_unknown_after_supervisor_loss(record, [], {"pid": pid, "pid_start_ticks": 1})
    assert not tfc.exit_unknown_after_supervisor_loss(
        {**record, "child_pid": pid}, [], {"pid": _SUPERVISOR_PID, "pid_start_ticks": 1}
    )


def test_the_final_result_event_must_be_the_last_event_and_successful(tmp_path):
    def check(text: str) -> bool:
        path = tmp_path / "out.log"
        path.write_text(text, encoding="utf-8")
        return tfc.successful_final_result_event(path)

    assert check(_SUCCESS_LOG) is True
    assert check(_SUCCESS_LOG + '{"type":"assistant","message":"after"}\n') is False
    assert check('{"type":"result","subtype":"success","is_error":true}\n') is False
    assert check('{"type":"result","subtype":"error_during_execution","is_error":false}\n') is False
    assert check(_NO_RESULT_LOG) is False
    assert check("") is False
    assert tfc.successful_final_result_event(tmp_path / "missing.log") is False
    assert tfc.successful_final_result_event(None) is False


# --------------------------------------------------------------------------- #
# the store admits the two substatuses only when the launcher says so
# --------------------------------------------------------------------------- #


def _seed_blocked_task(tmp_path: Path, substatus: str) -> Path:
    root = tmp_path / "store_repo"
    root.mkdir()
    task_store.initialize_repository(root)
    now = datetime.now(timezone.utc).isoformat()
    card = {
        "launch_request_id": _REQUEST_ID,
        "terminal_failure": {
            "substatus": substatus,
            "evidence": {"error": "process_lost:supervisor_gone_before_review",
                         "request_id": _REQUEST_ID},
        },
    }
    _readiness, db_path = task_store._require_ready(root)
    with task_store._write_connection(db_path) as conn:
        task_store._begin_immediate(conn)
        conn.execute(
            "INSERT INTO tasks (task_id, runner, status, worker_status, claimed_by, card_json, "
            "created_at, updated_at) VALUES (?, ?, 'blocked', 'blocked', ?, ?, ?, ?)",
            (_TASK_ID, _RUNNER, _RUNNER, json.dumps(card), now, now),
        )
        conn.commit()
    return root


@pytest.mark.parametrize("substatus", ["process_lost", "worker_failed"])
def test_task_store_admits_process_lost_and_worker_failed_only_when_the_launcher_says_so(
    tmp_path, substatus
):
    root = _seed_blocked_task(tmp_path, substatus)

    default = task_store.retry_finalize_failed(root, _TASK_ID, runner=_RUNNER, request_id=_REQUEST_ID)
    admitted = task_store.retry_finalize_failed(
        root, _TASK_ID, runner=_RUNNER, request_id=_REQUEST_ID, supervisor_lost=True
    )

    assert default == (False, "terminal_substatus_not_retryable_finalization_failure")
    assert admitted == (True, "processing")
    assert task_store.get_task(root, _TASK_ID)["finalization_retry"]["source_substatus"] == substatus


@pytest.mark.parametrize("substatus", ["cancelled", "timed_out", "launch_failed"])
def test_task_store_keeps_refusing_other_substatuses_even_when_supervisor_lost(tmp_path, substatus):
    root = _seed_blocked_task(tmp_path, substatus)

    result = task_store.retry_finalize_failed(
        root, _TASK_ID, runner=_RUNNER, request_id=_REQUEST_ID, supervisor_lost=True
    )

    assert result == (False, "terminal_substatus_not_retryable_finalization_failure")


# --------------------------------------------------------------------------- #
# automatic accept refuses an unfinished-looking candidate
# --------------------------------------------------------------------------- #


def test_auto_accept_refuses_a_candidate_admitted_without_a_result_event():
    unfinished = {"ok": True, lane.PACKET_WORKER_EXIT: {
        "worker_exit": "unknown_supervisor_lost", "result_event": False}}
    finished = {"ok": True, lane.PACKET_WORKER_EXIT: {
        "worker_exit": "unknown_supervisor_lost", "result_event": True}}
    malformed = {"ok": True, lane.PACKET_WORKER_EXIT: "yes"}

    assert lane.REASON_WORKER_EXIT_UNKNOWN_UNFINISHED in lane.eligibility(unfinished)[1]
    assert lane.REASON_WORKER_EXIT_UNKNOWN_UNFINISHED in lane.eligibility(malformed)[1]
    # With a result event the normal rules apply: this refusal is not among the reasons.
    assert lane.REASON_WORKER_EXIT_UNKNOWN_UNFINISHED not in lane.eligibility(finished)[1]
    assert lane.REASON_WORKER_EXIT_UNKNOWN_UNFINISHED not in lane.eligibility({"ok": True})[1]
    assert lane.REASON_WORKER_EXIT_UNKNOWN_UNFINISHED in lane.ELIGIBILITY_REASONS


def test_the_packet_fact_reads_the_terminal_review_evidence():
    evidence = {"worker_exit": "unknown_supervisor_lost", "result_event": False}

    assert lane.worker_exit_packet_facts({"terminal_review": {"evidence": evidence}}) == {
        lane.PACKET_WORKER_EXIT: evidence
    }
    assert lane.worker_exit_packet_facts(
        {"terminal_review": {"evidence": {**evidence, "result_event": True}}}
    )[lane.PACKET_WORKER_EXIT]["result_event"] is True
    assert lane.worker_exit_packet_facts({"terminal_review": {"evidence": {}}}) == {}
    assert lane.worker_exit_packet_facts(None) == {}
