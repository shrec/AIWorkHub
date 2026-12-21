"""NF-2026-02916: a launch survives the MCP server dying after its reservation.

``server._bounded_launch`` ran ``launch(request_id)`` only on a daemon thread of
the MCP server; a client that killed the server mid-launch killed the
provisioning, and the hub then settled the reservation
``dispatch_abandoned``/``owner_dead`` -- the card stayed pending.  With the
detached owner registered (``launch_job.enable``, as ``server.main`` does), the
whole launch runs in a detached process that adopts the reservation and
outlives the server.  The first test kills a real server process right after
its dispatching reply; the others pin the hand-off seams.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import (  # noqa: E402
    accept_job,
    launch_job,
    launch_request_reservation,
    process_launcher,
    process_launcher_ext8,
    server,
    task_store,
)

TASK_ID = "NF2916_T"
RUNNER = "claude_coding"
TOPIC = "coding"
ADAPTER = "claude_cli"
GATES = ("AIWORKHUB_ALLOW_LAUNCH", "AIWORKHUB_ALLOW_WRITES")
# Only a safety net so a broken test cannot hang the run; never the expectation.
SAFETY_SECONDS = 240.0

# A served MCP process: the owner registered as ``main`` registers it, and the
# process dies right after the dispatching reply -- as a SIGTERM'd server does --
# while its detached owner is still starting and provisioning the launch.
SERVER_SCRIPT = r"""
import json, os, sys
sys.path.insert(0, sys.argv[1])
from aiworkhub import launch_job, server
launch_job.enable()
server._RELAUNCH_REPLY_BOUND_SECONDS = 0.5
reply = server.aiworkhub_agent_launch_task(
    task_id=sys.argv[2], runner=sys.argv[3], topic=sys.argv[4], adapter_id=sys.argv[5]
)
sys.stdout.write(json.dumps(reply, default=str) + "\n")
sys.stdout.flush()
os._exit(9)
"""


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    # The ledger every process here builds by default -- this test, the killed
    # server and the owner it hands off to -- so all of them read one ledger.
    ledger_dir = root / "process_ledger"
    ledger_dir.mkdir()
    monkeypatch.setenv(process_launcher.PROCESS_LOG_ENV, str(ledger_dir / "processes.jsonl"))
    monkeypatch.setenv(process_launcher.PROCESS_DIR_ENV, str(ledger_dir / "requests"))
    # The detached launch reaches the real launcher, whose launch gate stays closed.
    for gate in GATES:
        monkeypatch.delenv(gate, raising=False)
    yield root
    # The registration is process-global; no other test may inherit it.
    launch_job.enable(False)


@pytest.fixture
def manager(repo, monkeypatch) -> process_launcher.ProcessManager:
    real = process_launcher.ProcessManager(repo=repo)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: real)
    return real


def _job_diagnostics(directory: Path) -> dict[str, Any]:
    """What the owner left in its job directory, for a failing assertion."""
    found: dict[str, Any] = {"exists": directory.exists()}
    for name in (launch_job.LOG_FILE, launch_job.RESULT_FILE, launch_job.ADOPTED_FILE):
        path = directory / name
        if path.is_file():
            found[name] = path.read_text(encoding="utf-8", errors="replace")[-2000:]
    return found


def _events(manager: process_launcher.ProcessManager, request_id: str) -> list[dict[str, Any]]:
    return [dict(event) for event in manager._request_events(request_id)]


def _owner_rows(events: list[dict[str, Any]], owner: str) -> list[dict[str, Any]]:
    return [event for event in events if event.get("launch_owner") == owner]


def _owner_alive(row: dict[str, Any]) -> bool:
    return not accept_job._owner_gone(
        {"pid": row.get("owner_pid"), "pid_start_ticks": row.get("owner_pid_start_ticks")}
    )


def _stop(row: dict[str, Any] | None) -> None:
    """Never leave an owner behind: wait for it, then end it by its proven identity."""
    if row is None:
        return
    deadline = time.monotonic() + 60.0
    while _owner_alive(row) and time.monotonic() < deadline:
        time.sleep(0.2)
    if _owner_alive(row):
        process_launcher._terminate_process_group(int(row["owner_pid"]), grace_seconds=5.0)


def _assert_never_abandoned(events: list[dict[str, Any]]) -> None:
    for event in events:
        assert event.get("blocked_reason") != launch_request_reservation.DISPATCH_ABANDONED_REASON
        assert "abandon_cause" not in event, event


def _assert_gate_refusal(latest: dict[str, Any]) -> None:
    """The real launcher's refusal under the reserved id: a real launch failure."""
    assert latest["state"] == "blocked", latest
    assert str(latest["blocked_reason"]).startswith("dual_gate_closed"), latest


def test_a_server_killed_mid_launch_leaves_the_launch_running_in_its_owner(repo):
    env = {key: value for key, value in os.environ.items() if key not in GATES}
    env["AIWORKHUB_REPO"] = str(repo)
    env.pop("PYTHONPATH", None)
    completed = subprocess.run(
        [sys.executable, "-c", SERVER_SCRIPT, str(SRC), TASK_ID, RUNNER, TOPIC, ADAPTER],
        capture_output=True, text=True, env=env, cwd=str(repo), timeout=SAFETY_SECONDS,
        check=False,
    )
    assert completed.returncode == 9, completed.stderr[-2000:]
    reply = json.loads(completed.stdout.strip().splitlines()[-1])
    assert reply["state"] == "dispatching", reply
    assert reply.get("launch_owner") == launch_job.OWNER_ADOPTED, reply
    request_id = reply["request_id"]
    assert launch_request_reservation.valid_request_id(request_id)

    manager = process_launcher.ProcessManager(repo=repo)
    directory = launch_job.job_dir(repo, request_id)
    adopted: dict[str, Any] | None = None
    try:
        (adopted,) = _owner_rows(_events(manager, request_id), launch_job.OWNER_ADOPTED)
        assert adopted["owner_pid"] == reply["launch_owner_pid"]
        deadline = time.monotonic() + SAFETY_SECONDS
        while True:
            # What the hub does after the kill: the owner it judges is the
            # detached process, alive, so the reservation is never abandoned.
            manager._reconcile_expired_starting_reservations()
            latest = manager.status(request_id)["latest_event"]
            if latest["state"] != launch_request_reservation.DISPATCH_RESERVATION_STATE:
                break
            assert time.monotonic() < deadline, {**latest, **_job_diagnostics(directory)}
            time.sleep(0.25)
    finally:
        _stop(adopted)

    events = _events(manager, request_id)
    _assert_never_abandoned(events)
    (running,) = _owner_rows(events, launch_job.OWNER_RUNNING)
    # The running interpreter names itself; the adopted pid may be the Windows
    # venv redirector that started it, so the two are not compared.
    assert type(running["owner_pid"]) is int and running["owner_pid"] > 0
    assert running["state"] == launch_request_reservation.DISPATCH_RESERVATION_STATE
    _assert_gate_refusal(manager.status(request_id)["latest_event"])
    # Nobody removed the dead server's job: its result stays readable.
    spec = json.loads((directory / launch_job.SPEC_FILE).read_text(encoding="utf-8"))
    assert spec["process_log_path"] == str(Path(manager.process_log_path).resolve())
    result = json.loads((directory / launch_job.RESULT_FILE).read_text(encoding="utf-8"))
    assert result["outcome"]["request_id"] == request_id


def test_a_detached_launch_within_the_bound_replies_with_its_result(manager, monkeypatch):
    monkeypatch.setattr(server, "_RELAUNCH_REPLY_BOUND_SECONDS", SAFETY_SECONDS)
    launch_job.enable()

    reply = server.aiworkhub_agent_launch_task(
        task_id=TASK_ID, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER
    )

    (request_id,) = manager._latest_by_request()
    events = _events(manager, request_id)
    (adopted,) = _owner_rows(events, launch_job.OWNER_ADOPTED)
    directory = launch_job.job_dir(manager.repo, request_id)
    try:
        assert reply["request_id"] == request_id, reply
        assert str(reply["blocked_reason"]).startswith("dual_gate_closed"), reply
        assert len(_owner_rows(events, launch_job.OWNER_RUNNING)) == 1
        _assert_gate_refusal(manager.status(request_id)["latest_event"])
        # The owner exits; the watcher releases the card's claim and the job.
        deadline = time.monotonic() + SAFETY_SECONDS / 2
        while directory.exists() or _owner_alive(adopted):
            assert time.monotonic() < deadline, _job_diagnostics(directory)
            time.sleep(0.2)
    finally:
        _stop(adopted)
    with process_launcher_ext8.task_launch_claim(TASK_ID, None) as holder:
        assert holder is None
    _assert_never_abandoned(_events(manager, request_id))


def test_without_the_registered_owner_nothing_is_spawned(manager, monkeypatch):
    seen: list[dict[str, Any]] = []

    def launch(**kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs)
        return {"ok": True, "request_id": kwargs["request_id"], "state": "running"}

    monkeypatch.setattr(server, "_launch_task_internal", launch)
    assert not launch_job.enabled()

    reply = server.aiworkhub_agent_launch_task(
        task_id=TASK_ID, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER
    )

    assert reply == {"ok": True, "request_id": seen[0]["request_id"], "state": "running"}
    assert not (manager.repo / launch_job.JOB_ROOT).exists()
    assert not any(event.get("launch_owner") for event in _events(manager, reply["request_id"]))


def test_a_card_this_server_already_launches_gets_no_second_owner(manager, monkeypatch):
    monkeypatch.setattr(server, "_launch_task_internal", lambda **_kwargs: pytest.fail("ran"))
    launch_job.enable()
    first = "a" * 32

    with process_launcher_ext8.task_launch_claim(TASK_ID, first) as holder:
        assert holder is None
        server.aiworkhub_agent_launch_task(
            task_id=TASK_ID, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER
        )

    # NF-2026-02861: answered by the in-process claim, nothing spawned.
    assert not (manager.repo / launch_job.JOB_ROOT).exists()
    (request_id,) = manager._latest_by_request()
    assert not any(event.get("launch_owner") for event in _events(manager, request_id))


def _spec(manager: process_launcher.ProcessManager, request_id: str) -> dict[str, Any]:
    return {
        "schema_id": launch_job.SPEC_SCHEMA_ID,
        "request_id": request_id,
        "task_id": TASK_ID,
        "kind": launch_job.KIND_LAUNCH_TASK,
        "kwargs": {"runner": RUNNER, "topic": TOPIC, "adapter_id": ADAPTER},
        "server": {"pid": 4_000_001, "pid_start_ticks": "1"},
        "process_log_path": str(Path(manager.process_log_path).resolve()),
    }


def test_run_job_runs_the_launch_under_its_reserved_id(manager, monkeypatch):
    seen: list[dict[str, Any]] = []

    def launch(**kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs)
        manager._append_event({
            "request_id": kwargs["request_id"], "task_id": kwargs["task_id"],
            "runner": RUNNER, "topic": TOPIC, "adapter_id": ADAPTER, "state": "running",
        })
        return {"ok": True, "request_id": kwargs["request_id"], "state": "running"}

    monkeypatch.setattr(server, "_launch_task_internal", launch)
    request_id = manager.reserve_launch_request(
        task_id=TASK_ID, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER
    )
    directory = launch_job.job_dir(manager.repo, request_id)

    assert launch_job.run_job(directory, _spec(manager, request_id)) == 0

    assert [call["request_id"] for call in seen] == [request_id]
    events = _events(manager, request_id)
    (running,) = _owner_rows(events, launch_job.OWNER_RUNNING)
    assert running["owner_pid"] == os.getpid()
    assert running["state"] == launch_request_reservation.DISPATCH_RESERVATION_STATE
    manager._reconcile_expired_starting_reservations()
    assert manager.status(request_id)["latest_event"]["state"] == "running"
    _assert_never_abandoned(_events(manager, request_id))
    result = json.loads((directory / launch_job.RESULT_FILE).read_text(encoding="utf-8"))
    assert result["ok"] is True and result["outcome"]["state"] == "running"


def test_run_job_never_launches_a_row_already_past_dispatching(manager, monkeypatch):
    def launch(**_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("a settled reservation was launched again")

    monkeypatch.setattr(server, "_launch_task_internal", launch)
    request_id = manager.reserve_launch_request(
        task_id=TASK_ID, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER
    )
    manager._blocked(TASK_ID, RUNNER, TOPIC, ADAPTER, "launch_gate_closed", request_id=request_id)
    before = len(_events(manager, request_id))
    directory = launch_job.job_dir(manager.repo, request_id)

    assert launch_job.run_job(directory, _spec(manager, request_id)) == 0

    assert len(_events(manager, request_id)) == before
    result = json.loads((directory / launch_job.RESULT_FILE).read_text(encoding="utf-8"))
    assert result["error"] == f"{launch_job.NOT_RUN}:blocked"


def test_run_job_refuses_another_ledger_and_writes_nothing(manager, monkeypatch):
    monkeypatch.setattr(server, "_launch_task_internal", lambda **_kwargs: pytest.fail("ran"))
    request_id = manager.reserve_launch_request(task_id=TASK_ID)
    before = len(_events(manager, request_id))
    directory = launch_job.job_dir(manager.repo, request_id)
    spec = {**_spec(manager, request_id), "process_log_path": str(manager.repo / "other.jsonl")}

    assert launch_job.run_job(directory, spec) == 3

    assert len(_events(manager, request_id)) == before
    result = json.loads((directory / launch_job.RESULT_FILE).read_text(encoding="utf-8"))
    assert result["error"] == launch_job.LEDGER_MISMATCH


def test_a_hand_off_failing_after_adoption_gives_the_row_back(manager, monkeypatch):
    request_id = manager.reserve_launch_request(
        task_id=TASK_ID, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER
    )
    reserved = _events(manager, request_id)[-1]
    stopped: list[int] = []
    monkeypatch.setattr(launch_job, "_spawn", lambda _directory: os.getpid())
    monkeypatch.setattr(
        process_launcher, "_terminate_process_group",
        lambda pid, grace_seconds: stopped.append(pid),
    )
    real_write = launch_job.hvs._write_json

    def write(path: Path, payload: Any) -> None:
        if path.name == launch_job.ADOPTED_FILE:
            raise OSError("adopted_unwritable")
        real_write(path, payload)

    monkeypatch.setattr(launch_job.hvs, "_write_json", write)
    spec = {"kind": launch_job.KIND_LAUNCH_TASK, "kwargs": {}}

    with pytest.raises(OSError, match="adopted_unwritable"):
        launch_job._hand_off(manager, request_id, TASK_ID, spec)

    assert stopped == [os.getpid()]
    latest = _events(manager, request_id)[-1]
    assert latest["state"] == launch_request_reservation.DISPATCH_RESERVATION_STATE
    assert latest.get("launch_owner") == reserved.get("launch_owner") != launch_job.OWNER_ADOPTED
