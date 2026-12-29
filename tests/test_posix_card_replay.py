"""NF-2026-02904: an accepted card's validation tests are replayed on POSIX.

No real WSL or pytest subprocess runs here: ``recipes.posix_replay.replay`` is
stubbed at its module attribute, the one seam ``posix_card_replay`` calls.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import (
    accept_commit,
    auto_accept_lane,
    core,
    learning_commit_store,
    needfix_store,
    posix_card_replay as pcr,
    process_launcher_validation as validation,
    sdlc_outcome_metrics,
    task_store,
    validation_auto_rework,
)
from aiworkhub.recipes import _common, posix_replay

WAIT = 30.0
SHA_A = "a" * 40
SHA_B = "b" * 40
REPO_ID = "repo_posix_replay_test"
VALIDATION = ["python -m pytest tests/test_widget.py tests/test_gadget.py -q"]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.delenv(pcr.ENV_INTERPRETER, raising=False)
    monkeypatch.delenv(pcr.ENV_WSL_USER, raising=False)
    yield
    assert pcr.wait_idle(None, WAIT), "a replay worker outlived its test"


def _card(task_id: str) -> dict[str, Any]:
    return {"task_id": task_id, "validation": list(VALIDATION), "claim_epoch": 1}


class _Recorder:
    """Stub ``replay``: records calls, tracks concurrency, can block on a gate."""

    def __init__(self, result: dict[str, Any], *, gate: threading.Event | None = None,
                 hold: float = 0.0) -> None:
        self.result = result
        self.gate = gate
        self.hold = hold
        self.calls: list[dict[str, Any]] = []
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()

    def __call__(self, ref, tests_raw, interpreter, wsl_user_raw, *, repo=None):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.calls.append({
                "ref": ref, "tests": tests_raw, "interpreter": interpreter,
                "wsl_user": wsl_user_raw, "repo": repo,
            })
        try:
            if self.gate is not None:
                assert self.gate.wait(WAIT)
            if self.hold:
                time.sleep(self.hold)
            return {"schema_id": posix_replay.SCHEMA_ID, "commit_sha": ref, "platform": "linux",
                    **self.result}
        finally:
            with self.lock:
                self.active -= 1


FAILED = {
    "state": "failed", "passed": 1, "failed": 1, "skipped": 0, "errors": 0,
    "failing_tests": ["tests/test_widget.py::test_posix_only"], "tail": "1 failed, 1 passed",
}
PASSED = {"state": "passed", "passed": 2, "failed": 0, "skipped": 0, "errors": 0,
          "failing_tests": [], "tail": "2 passed"}


@pytest.fixture
def store(monkeypatch):
    """Canonical-store seams: accept events, NeedFix filing and the manager wake."""
    filed: list[dict[str, Any]] = []
    wakes: list[tuple[str, str, str]] = []

    def identity_of(event, repository_id):
        if event.get("event") != "accept_review":
            return None
        return {
            "schema_id": needfix_store.CAUSED_BY_SCHEMA_ID,
            "repository_id": repository_id,
            "task_id": event["task_id"],
            "request_id": event["request_id"],
            "accepted_outcome_receipt": {"task_id": event["task_id"],
                                         "request_id": event["request_id"]},
        }

    def events(repo, task_id, limit=100):
        return [
            {"event": "claim", "request_id": "req-" + task_id},
            {"event": "accept_review", "request_id": "req-" + task_id},
        ]

    def add_needfix(repo_root, **kwargs):
        # The real fail-closed validator must accept what was filed.
        needfix_store.validate_caused_by(
            kwargs["caused_by"],
            repository_id=kwargs["repository_id"],
            verify_accepted_outcome=kwargs["verify_accepted_outcome"],
        )
        filed.append(dict(kwargs, repo_root=repo_root))
        return {"id": f"NF-TEST-{len(filed)}"}

    def enqueue_wake(repo, task_id, card, substatus, request_id):
        wakes.append((task_id, substatus, request_id))
        return True

    monkeypatch.setattr(sdlc_outcome_metrics, "accepted_outcome_identity", identity_of)
    monkeypatch.setattr(needfix_store, "accepted_outcome_receipt_is_well_formed",
                        lambda receipt, **_kw: isinstance(receipt, dict))
    monkeypatch.setattr(task_store, "storage_readiness",
                        lambda repo: SimpleNamespace(ready=True, repo_id=REPO_ID))
    monkeypatch.setattr(task_store, "get_task_events", events)
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: _card(task_id))
    monkeypatch.setattr(needfix_store, "add_needfix", add_needfix)
    monkeypatch.setattr(validation_auto_rework, "_enqueue_wake", enqueue_wake)
    return SimpleNamespace(filed=filed, wakes=wakes)


@pytest.fixture
def lane(monkeypatch, tmp_path):
    """``auto_accept_lane.run_accept`` with every accept dependency stubbed."""
    shas = iter([SHA_A, SHA_B, "c" * 40, "d" * 40])

    class Manager:
        def accept_review(self, request_id, task_id):
            return {"ok": True, "task_id": task_id, "promoted_paths": ["src/x.py"]}

    def commit_promoted(_snapshot, receipt, _card, *, task_id, request_id, **_kw):
        return {"state": "committed", "sha": next(shas), "paths": ["src/x.py"],
                "message_subject": f"accept {task_id}"}

    monkeypatch.setattr(auto_accept_lane, "_accept_scope", lambda _t: contextlib.nullcontext())
    monkeypatch.setattr(accept_commit, "snapshot_before_accept", lambda repo, **_kw: object())
    monkeypatch.setattr(accept_commit, "commit_promoted", commit_promoted)
    monkeypatch.setattr(learning_commit_store, "record_disposition", lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr(core, "settle_callbacks_after_decision",
                        lambda task_id, repo=None: {"callback_settled": []})

    def run(task_id: str) -> dict[str, Any]:
        return auto_accept_lane.run_accept(
            Manager(), repo=tmp_path, task_id=task_id, request_id="req-" + task_id
        )

    return run


def _record(tmp_path: Path, task_id: str) -> dict[str, Any]:
    record = pcr.read_record(tmp_path, task_id)
    assert record is not None, f"no replay record for {task_id}"
    return record


def test_a_failed_replay_records_failed_files_one_needfix_and_wakes_the_manager(
    monkeypatch, tmp_path, store, lane
):
    monkeypatch.setenv(pcr.ENV_INTERPRETER, "python3")
    stub = _Recorder(FAILED)
    monkeypatch.setattr(posix_replay, "replay", stub)

    reply = lane("T-FAIL")
    assert pcr.wait_idle(tmp_path, WAIT)

    assert len(stub.calls) == 1
    call = stub.calls[0]
    assert call["ref"] == SHA_A
    assert call["tests"] == "tests/test_widget.py tests/test_gadget.py"
    assert call["interpreter"] == "python3"
    assert Path(call["repo"]) == tmp_path.resolve()
    record = _record(tmp_path, "T-FAIL")
    assert record["schema_id"] == pcr.SCHEMA_ID
    assert record["state"] == "failed"
    assert record["commit"] == SHA_A
    assert record["request_id"] == "req-T-FAIL"
    assert record["failing_tests"] == ["tests/test_widget.py::test_posix_only"]
    assert record["needfix"] == {"ok": True, "id": "NF-TEST-1", "deduped": False}
    assert record["callback_enqueued"] is True
    assert len(store.filed) == 1
    filed = store.filed[0]
    assert filed["caused_by"]["schema_id"] == "aiworkhub.accepted_outcome_identity.v1"
    assert filed["caused_by"]["task_id"] == "T-FAIL"
    assert filed["caused_by"]["request_id"] == "req-T-FAIL"
    assert filed["caused_by"]["repository_id"] == REPO_ID
    assert filed["evidence"]["posix_card_replay"]["failing_tests"] == [
        "tests/test_widget.py::test_posix_only"
    ]
    assert store.wakes == [("T-FAIL", pcr.CALLBACK_SUBSTATUS, "req-T-FAIL")]
    assert "posix_replay" not in reply and "posix_card_replay" not in reply


def test_the_accept_reply_is_unchanged_by_the_replay(monkeypatch, tmp_path, store, lane):
    monkeypatch.setenv(pcr.ENV_INTERPRETER, "python3")
    monkeypatch.setattr(posix_replay, "replay", _Recorder(FAILED))
    replayed = lane("T-ONE")
    assert pcr.wait_idle(tmp_path, WAIT)

    monkeypatch.setattr(core, "schedule_posix_replay_after_accept", lambda *_a, **_kw: {})
    baseline = lane("T-ONE")
    replayed["commit"].pop("sha")
    baseline["commit"].pop("sha")
    # NF-2026-02998: the reply also carries ``overlap_steering``, whose receipt names the
    # accept commit sha. The sha differs per run exactly like ``commit.sha`` above, so
    # compare the receipts without it; every other key must still be equal.
    replayed_steer = dict(replayed.pop("overlap_steering"))
    baseline_steer = dict(baseline.pop("overlap_steering"))
    replayed_steer.pop("commit_sha", None)
    baseline_steer.pop("commit_sha", None)
    assert replayed_steer == baseline_steer
    # NF-2026-02425: accept_phase_seconds are wall-clock timings and differ per run.
    replayed.pop("accept_phase_seconds", None)
    baseline.pop("accept_phase_seconds", None)
    assert replayed == baseline


def test_the_accept_returns_without_waiting_for_the_replay(monkeypatch, tmp_path, store, lane):
    monkeypatch.setenv(pcr.ENV_INTERPRETER, "python3")
    gate = threading.Event()
    stub = _Recorder(PASSED, gate=gate)
    monkeypatch.setattr(posix_replay, "replay", stub)
    try:
        reply = lane("T-FAST")
        assert reply["ok"] is True
        # The replay is still held: only its pending record exists yet.
        assert _record(tmp_path, "T-FAST")["state"] in pcr.PENDING_STATES
    finally:
        gate.set()
    assert pcr.wait_idle(tmp_path, WAIT)
    assert _record(tmp_path, "T-FAST")["state"] == "passed"
    assert store.filed == [] and store.wakes == []


def test_two_accepts_in_quick_succession_replay_one_after_another(
    monkeypatch, tmp_path, store, lane
):
    monkeypatch.setenv(pcr.ENV_INTERPRETER, "python3")
    stub = _Recorder(PASSED, hold=0.2)
    monkeypatch.setattr(posix_replay, "replay", stub)

    lane("T-FIRST")
    lane("T-SECOND")
    assert pcr.wait_idle(tmp_path, WAIT)

    assert [call["ref"] for call in stub.calls] == [SHA_A, SHA_B]
    assert stub.max_active == 1
    assert _record(tmp_path, "T-FIRST")["state"] == "passed"
    assert _record(tmp_path, "T-SECOND")["state"] == "passed"


def test_no_configured_interpreter_is_unavailable_and_files_nothing(
    monkeypatch, tmp_path, store, lane
):
    stub = _Recorder(FAILED)
    monkeypatch.setattr(posix_replay, "replay", stub)

    lane("T-NOPY")
    assert pcr.wait_idle(tmp_path, WAIT)

    record = _record(tmp_path, "T-NOPY")
    assert (record["state"], record["reason"]) == ("unavailable", "interpreter_not_configured")
    assert stub.calls == []
    assert store.filed == [] and store.wakes == []


def test_wsl_missing_is_recorded_unavailable_with_its_reason_and_files_nothing(
    monkeypatch, tmp_path, store, lane
):
    monkeypatch.setenv(pcr.ENV_INTERPRETER, "python3")
    monkeypatch.setattr(
        posix_replay, "replay",
        _Recorder({"state": "unavailable", "reason": "wsl_not_found", "failing_tests": []}),
    )

    lane("T-NOWSL")
    assert pcr.wait_idle(tmp_path, WAIT)

    record = _record(tmp_path, "T-NOWSL")
    assert (record["state"], record["reason"]) == ("unavailable", "wsl_not_found")
    assert "needfix" not in record
    assert store.filed == [] and store.wakes == []


def test_the_interpreter_comes_from_repository_config(monkeypatch, tmp_path):
    config = tmp_path.joinpath(*pcr.CONFIG_PARTS)
    config.parent.mkdir(parents=True)
    config.write_text('{"interpreter": "/opt/py/bin/python3", "wsl_user": "ci"}', encoding="utf-8")
    assert pcr.resolve_interpreter(tmp_path) == ("/opt/py/bin/python3", "ci", "repository_config")
    monkeypatch.setenv(pcr.ENV_INTERPRETER, "python3.14")
    assert pcr.resolve_interpreter(tmp_path) == ("python3.14", posix_replay.NO_VALUE, "environment")


def test_an_unreadable_config_is_unavailable_never_a_default(tmp_path):
    config = tmp_path.joinpath(*pcr.CONFIG_PARTS)
    config.parent.mkdir(parents=True)
    config.write_text("{not json", encoding="utf-8")
    assert pcr.resolve_interpreter(tmp_path)[0] is None
    assert pcr.resolve_interpreter(tmp_path)[2] == "config_unreadable"


def test_an_unknown_replay_state_is_an_error_never_a_pass(monkeypatch, tmp_path, store):
    monkeypatch.setenv(pcr.ENV_INTERPRETER, "python3")
    monkeypatch.setattr(posix_replay, "replay", _Recorder({"state": "green"}))
    assert pcr.schedule(tmp_path, "T-ODD", "req-T-ODD", SHA_A, ["tests/test_widget.py"])[
        "scheduled"
    ] is True
    assert pcr.wait_idle(tmp_path, WAIT)
    record = _record(tmp_path, "T-ODD")
    assert record["state"] == "error"
    assert record["reason"].startswith("unknown_replay_state")
    assert store.filed == []


def test_a_raising_replay_is_recorded_as_error(monkeypatch, tmp_path, store):
    monkeypatch.setenv(pcr.ENV_INTERPRETER, "python3")

    def boom(*_a, **_kw):
        raise RuntimeError("no")

    monkeypatch.setattr(posix_replay, "replay", boom)
    pcr.schedule(tmp_path, "T-BOOM", "req-T-BOOM", SHA_A, ["tests/test_widget.py"])
    assert pcr.wait_idle(tmp_path, WAIT)
    record = _record(tmp_path, "T-BOOM")
    assert (record["state"], record["reason"]) == ("error", "replay_raised:RuntimeError")


def test_a_card_without_pytest_validation_is_recorded_unavailable(monkeypatch, tmp_path):
    stub = _Recorder(PASSED)
    monkeypatch.setattr(posix_replay, "replay", stub)
    reply = pcr.schedule_after_accept(
        tmp_path, "T-NOTESTS", "req", {"state": "committed", "sha": SHA_A},
        {"validation": ["python scripts/check.py"]},
    )
    assert reply == {"scheduled": False, "reason": "no_validation_test_files"}
    record = _record(tmp_path, "T-NOTESTS")
    assert (record["state"], record["reason"]) == ("unavailable", "no_validation_test_files")
    assert stub.calls == []


@pytest.mark.parametrize(
    "commit",
    [
        {"state": "skipped", "reason": "hand_promotion_already_committed"},
        {"state": "failed", "reason": "git_commit_failed"},
        {"state": "committed"},
        None,
    ],
)
def test_no_accept_commit_schedules_nothing(monkeypatch, tmp_path, commit):
    stub = _Recorder(PASSED)
    monkeypatch.setattr(posix_replay, "replay", stub)
    reply = pcr.schedule_after_accept(tmp_path, "T-NOCOMMIT", "req", commit, _card("T-NOCOMMIT"))
    assert reply == {"scheduled": False, "reason": "no_accept_commit"}
    assert pcr.read_record(tmp_path, "T-NOCOMMIT") is None
    assert stub.calls == []


def test_a_full_queue_is_recorded_never_dropped(monkeypatch, tmp_path):
    monkeypatch.setenv(pcr.ENV_INTERPRETER, "python3")
    monkeypatch.setattr(pcr, "MAX_QUEUED_PER_REPO", 1)
    gate = threading.Event()
    stub = _Recorder(PASSED, gate=gate)
    monkeypatch.setattr(posix_replay, "replay", stub)
    try:
        assert pcr.schedule(tmp_path, "T-Q1", "r1", SHA_A, ["tests/t.py"])["scheduled"]
        deadline = time.monotonic() + WAIT
        while not stub.calls and time.monotonic() < deadline:
            time.sleep(0.01)
        assert pcr.schedule(tmp_path, "T-Q2", "r2", SHA_A, ["tests/t.py"])["scheduled"]
        full = pcr.schedule(tmp_path, "T-Q3", "r3", SHA_A, ["tests/t.py"])
    finally:
        gate.set()
    assert full == {"scheduled": False, "reason": "replay_queue_full"}
    assert pcr.wait_idle(tmp_path, WAIT)
    assert _record(tmp_path, "T-Q3")["reason"] == "replay_queue_full"
    assert _record(tmp_path, "T-Q2")["state"] == "passed"


@pytest.mark.parametrize("task_id", ["../escape", "a/b", "", "a\\b"])
def test_a_task_id_that_is_not_a_plain_name_is_refused(tmp_path, task_id):
    assert pcr.schedule(tmp_path, task_id, "r", SHA_A, ["tests/t.py"]) == {
        "scheduled": False, "reason": "invalid_task_id",
    }
    with pytest.raises(ValueError):
        pcr.record_path(tmp_path, task_id)


def test_core_schedule_never_raises(monkeypatch, tmp_path):
    def boom(*_a, **_kw):
        raise OSError("disk")

    monkeypatch.setattr(pcr, "schedule_after_accept", boom)
    reply = core.schedule_posix_replay_after_accept(
        "T-X", "r", {"state": "committed", "sha": SHA_A}, None, repo=tmp_path
    )
    assert reply == {"scheduled": False, "reason": "schedule_failed:OSError"}


def test_pending_records_show_running_then_queued_while_the_replay_is_held(monkeypatch, tmp_path):
    monkeypatch.setenv(pcr.ENV_INTERPRETER, "python3")
    gate = threading.Event()
    stub = _Recorder(PASSED, gate=gate)
    monkeypatch.setattr(posix_replay, "replay", stub)
    try:
        assert pcr.schedule(tmp_path, "T-RUN", "r1", SHA_A, ["tests/t.py"])["scheduled"]
        deadline = time.monotonic() + WAIT
        while not stub.calls and time.monotonic() < deadline:
            time.sleep(0.01)
        assert stub.calls, "the first replay never started"
        assert pcr.schedule(tmp_path, "T-WAIT", "r2", SHA_B, ["tests/t.py"])["scheduled"]
        running = _record(tmp_path, "T-RUN")
        queued = _record(tmp_path, "T-WAIT")
    finally:
        gate.set()
    assert (running["state"], running["pid"], running["commit"]) == ("running", os.getpid(), SHA_A)
    assert (queued["state"], queued["pid"], queued["commit"]) == ("queued", os.getpid(), SHA_B)
    assert pcr.wait_idle(tmp_path, WAIT)
    assert _record(tmp_path, "T-RUN")["state"] == "passed"
    assert _record(tmp_path, "T-WAIT")["state"] == "passed"


def test_a_failed_running_marker_never_drops_the_replay(monkeypatch, tmp_path, store):
    monkeypatch.setenv(pcr.ENV_INTERPRETER, "python3")
    stub = _Recorder(FAILED)
    monkeypatch.setattr(posix_replay, "replay", stub)
    write = pcr._write_record

    def locked_while_running(request, outcome):
        if outcome["state"] == "running":
            raise PermissionError("held by a reader")
        return write(request, outcome)

    monkeypatch.setattr(pcr, "_write_record", locked_while_running)
    assert pcr.schedule(tmp_path, "T-LOCK", "req-T-LOCK", SHA_A, ["tests/t.py"])["scheduled"]
    assert pcr.wait_idle(tmp_path, WAIT)
    assert len(stub.calls) == 1
    assert _record(tmp_path, "T-LOCK")["state"] == "failed"
    assert len(store.filed) == 1


def test_a_worker_that_failed_to_start_does_not_block_the_next_replay(monkeypatch, tmp_path, store):
    monkeypatch.setenv(pcr.ENV_INTERPRETER, "python3")
    monkeypatch.setattr(posix_replay, "replay", _Recorder(PASSED))
    start = threading.Thread.start

    def no_thread(_self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", no_thread)
    with pytest.raises(RuntimeError):
        pcr.schedule(tmp_path, "T-NOSTART", "r1", SHA_A, ["tests/t.py"])
    monkeypatch.setattr(threading.Thread, "start", start)
    assert pcr.schedule(tmp_path, "T-NEXT", "r2", SHA_B, ["tests/t.py"])["scheduled"]
    assert pcr.wait_idle(tmp_path, WAIT)
    assert _record(tmp_path, "T-NOSTART")["state"] == "passed"
    assert _record(tmp_path, "T-NEXT")["state"] == "passed"


DEAD_PID = 424242


def _pending(tmp_path: Path, task_id: str, state: str = "running") -> Path:
    request = pcr.ReplayRequest(tmp_path.resolve(), task_id, "r", SHA_A, ("tests/t.py",))
    return pcr._write_record(request, {"state": state, "pid": DEAD_PID})


@pytest.mark.parametrize("state", ["running", "queued"])
def test_a_pending_record_of_an_exited_process_reads_as_interrupted(monkeypatch, tmp_path, state):
    path = _pending(tmp_path, "T-GONE", state)
    asked: list[Any] = []

    def dead(pid):
        asked.append(pid)
        return False

    monkeypatch.setattr(_common, "pid_is_alive", dead)
    record = _record(tmp_path, "T-GONE")
    assert (record["state"], record["reason"]) == ("interrupted", "replay_process_exited")
    assert record["pid"] == DEAD_PID and asked == [DEAD_PID]
    # A read stays read-only: the stored record is not rewritten.
    assert json.loads(path.read_text(encoding="utf-8"))["state"] == state


@pytest.mark.parametrize("alive", [None, True])
def test_a_pending_record_with_unknown_or_live_pid_reads_back_unchanged(
    monkeypatch, tmp_path, alive
):
    path = _pending(tmp_path, "T-UNKNOWN")
    monkeypatch.setattr(_common, "pid_is_alive", lambda pid: alive)
    record = _record(tmp_path, "T-UNKNOWN")
    assert record == json.loads(path.read_text(encoding="utf-8"))
    assert record["state"] == "running" and "reason" not in record


@pytest.mark.parametrize(
    ("command", "targets"),
    [
        ("python -m pytest -q tests/test_f.py", ("tests/test_f.py",)),
        ("pytest tests", ("tests",)),
        ("python -m pytest -q", None),
        ("python -m pytest -k f tests/test_f.py", None),
        ("python tools/run.py pytest tests/test_f.py", None),
        ("python -m pytest --pyargs aiworkhub", None),
    ],
)
def test_only_plain_pytest_rows_have_targets(command, targets) -> None:
    assert validation.semantic_row_targets(command) == targets
