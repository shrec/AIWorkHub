"""NF-2026-02571: a heartbeating hub-owned tool call pauses the zero-delta clock.

Request e39944882bf645b6a9791d7c55ee5873 was cancelled ``stalled_no_edit`` at
2704 s while its stream showed ``tool_progress`` heartbeats of the hub's own
``aiworkhub_worker_validation_run``. Every test here drives a fake clock and a
synthetic stream; nothing sleeps.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import launch_zero_delta as zd
from aiworkhub import process_launcher
from aiworkhub.worker_workspace import WorkerWorkspace

ALLOWED = "out/result.json"
SEED = b"seed\n"
TIMEOUT = 3_600  # notice after 600 s, enforce after the default 2700 s
VALIDATION = "mcp__aiworkhub_worker_ai_tools__aiworkhub_worker_validation_run"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(zd.ZERO_DELTA_ENFORCE_SECONDS_ENV, raising=False)
    monkeypatch.delenv(zd.ZERO_DELTA_ELAPSED_SHARE_ENV, raising=False)


def _workspace(tmp_path: Path) -> WorkerWorkspace:
    worktree = tmp_path / "request" / "worktree"
    for directory in (tmp_path / "repo", worktree, tmp_path / "request" / "home"):
        directory.mkdir(parents=True, exist_ok=True)
    target = worktree / ALLOWED
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(SEED)
    mode = target.stat().st_mode & 0o777
    baseline = {ALLOWED: f"file:{mode:o}:{hashlib.sha256(SEED).hexdigest()}"}
    return WorkerWorkspace(
        request_id="req",
        repo=tmp_path / "repo",
        path=worktree,
        home=tmp_path / "request" / "home",
        allowed_writes=(ALLOWED,),
        parent_baseline=baseline,
        workspace_baseline=baseline,
    )


def _beat(
    elapsed: float,
    *,
    tool: str = VALIDATION,
    use_id: str = "toolu_1",
    heartbeat: bool = True,
) -> dict[str, Any]:
    return {
        "type": "tool_progress",
        "tool_name": tool,
        "tool_use_id": use_id,
        "elapsed_time_seconds": elapsed,
        "heartbeat": heartbeat,
    }


TOOL_RESULT = {
    "type": "user",
    "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_1"}]},
}


def _jsonl(*events: dict[str, Any]) -> bytes:
    return b"".join(json.dumps(event).encode("utf-8") + b"\n" for event in events)


# --- pure stream reading -------------------------------------------------


def test_last_heartbeat_line_names_the_in_flight_hub_tool() -> None:
    tail = b'tial line from a cut tail"}\n' + _jsonl(
        {"type": "assistant"}, _beat(120.0), _beat(840.0)
    )
    tool = zd.in_flight_hub_tool(tail)
    assert tool == zd.InFlightTool(VALIDATION, "toolu_1", 840.0)


@pytest.mark.parametrize(
    "tail",
    [
        b"",
        b"not json at all\n",
        _jsonl(_beat(840.0), TOOL_RESULT),
        _jsonl(_beat(840.0, heartbeat=False)),
        _jsonl({**_beat(840.0), "heartbeat": "true"}),
        _jsonl(_beat(840.0, tool="Bash")),
        _jsonl(_beat(840.0, tool="mcp__other_server__run")),
        _jsonl({**_beat(0.0), "elapsed_time_seconds": None}),
        _jsonl({**_beat(0.0), "elapsed_time_seconds": -1.0}),
        _jsonl({**_beat(0.0), "elapsed_time_seconds": float("inf")}),
    ],
)
def test_anything_but_a_live_hub_heartbeat_is_not_in_flight(tail: bytes) -> None:
    assert zd.in_flight_hub_tool(tail) is None


def test_stream_read_is_bounded_and_missing_stream_excludes_nothing(
    tmp_path: Path,
) -> None:
    assert zd.read_in_flight_hub_tool(tmp_path / "absent.log") is None
    stream = tmp_path / "stdout.log"
    stream.write_bytes(b"x" * 10_000 + b"\n" + _jsonl(_beat(300.0)))
    tool = zd.read_in_flight_hub_tool(stream, max_bytes=512)
    assert tool is not None and tool.elapsed_seconds == 300.0


@pytest.mark.parametrize(
    ("name", "hub_owned"),
    [
        (VALIDATION, True),
        ("mcp__aiworkhub_worker_ai_tools__aiworkhub_worker_source_graph_query", True),
        ("mcp__other__aiworkhub_worker_x", False),
        ("aiworkhub_worker_x", False),
        ("mcp__aiworkhub_worker_ai_tools__other_tool", False),
        ("Bash", False),
    ],
)
def test_only_the_hub_worker_server_is_hub_owned(name: str, hub_owned: bool) -> None:
    assert zd._is_hub_owned_tool(name) is hub_owned
    assert (zd.in_flight_hub_tool(_jsonl(_beat(5.0, tool=name))) is not None) is hub_owned


def _call(use_id: str, elapsed: float) -> zd.InFlightTool:
    return zd.InFlightTool(VALIDATION, use_id, elapsed)


def test_fresh_clock_excludes_nothing_and_first_sighting_adds_nothing() -> None:
    clock = zd.InFlightToolClock()
    assert clock.excluded_seconds == 0.0 and clock.in_flight_tool is None
    clock = clock.observe(_call("a", 840.0), now=1000.0)
    assert clock.excluded_seconds == 0.0 and clock.in_flight_tool == VALIDATION
    assert clock.observed_at == 1000.0


def test_resumed_call_after_a_gap_never_double_counts() -> None:
    # Heartbeat, gone, the same call again: only hub-measured intervals with
    # the call visible at both ends count, and the gap counts nothing.
    clock = zd.InFlightToolClock()
    clock = clock.observe(_call("a", 30.0), now=1000.0)
    clock = clock.observe(_call("a", 45.0), now=1015.0)
    assert clock.excluded_seconds == 15.0
    clock = clock.observe(None, now=1030.0)
    assert clock.excluded_seconds == 15.0 and clock.in_flight_tool is None
    clock = clock.observe(_call("a", 60.0), now=1045.0)
    assert clock.excluded_seconds == 15.0
    clock = clock.observe(_call("a", 75.0), now=1060.0)
    assert clock.excluded_seconds == 30.0
    # Real in-flight time since the first sighting is 75 - 30 = 45 s.
    assert clock.excluded_seconds <= 75.0 - 30.0
    assert clock.excluded_seconds <= 1060.0 - 1000.0


def test_interleaved_calls_never_exceed_the_hub_span() -> None:
    script = [
        (_call("a", 10.0), 0.0),
        (_call("a", 25.0), 15.0),
        (_call("b", 5.0), 30.0),
        (_call("b", 20.0), 45.0),
        (_call("a", 50.0), 60.0),
        (_call("a", 65.0), 75.0),
        (_call("b", 80.0), 90.0),
    ]
    clock = zd.InFlightToolClock()
    for tool, now in script:
        clock = clock.observe(tool, now=now)
    assert clock.excluded_seconds == 45.0
    assert clock.excluded_seconds <= script[-1][1] - script[0][1]


def test_frozen_heartbeat_adds_nothing() -> None:
    clock = zd.InFlightToolClock()
    for now in (0.0, 15.0, 30.0, 45.0):
        clock = clock.observe(_call("a", 100.0), now=now)
    assert clock.excluded_seconds == 0.0 and clock.in_flight_tool == VALIDATION
    clock = clock.observe(_call("a", 110.0), now=60.0)
    assert clock.excluded_seconds == 10.0


def test_self_reported_jump_is_capped_at_the_hub_interval() -> None:
    clock = zd.InFlightToolClock().observe(_call("a", 10.0), now=0.0)
    clock = clock.observe(_call("a", 500.0), now=15.0)
    assert clock.excluded_seconds == 15.0
    # Elapsed going backwards (a reused id restarting) grants nothing.
    clock = clock.observe(_call("a", 1.0), now=30.0)
    assert clock.excluded_seconds == 15.0


# --- pure tripwire decision ----------------------------------------------


def _evaluate(workspace: WorkerWorkspace, elapsed: float, **kwargs: Any):
    return zd.evaluate_zero_delta_tripwire(
        workspace=workspace,
        elapsed_seconds=elapsed,
        timeout_seconds=TIMEOUT,
        required_outputs=[ALLOWED],
        **kwargs,
    )


def test_excluded_in_flight_time_defers_enforce(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    held = _evaluate(
        workspace,
        2704.0,
        notice_emitted=True,
        excluded_seconds=840.0,
        in_flight_tool=VALIDATION,
    )
    assert held.enforce is False and held.settled is False and held.notice is None
    late = _evaluate(workspace, 3541.0, notice_emitted=True, excluded_seconds=840.0)
    assert late.enforce is True
    assert late.notice is not None
    assert late.notice["reason"] == "stalled_no_edit"
    assert late.notice["excluded_seconds"] == 840.0
    assert late.notice["in_flight_tool"] is None
    assert late.notice["elapsed_seconds"] == 3541.0


@pytest.mark.parametrize("raw", [float("nan"), float("-inf"), -5.0, "abc", None])
def test_invalid_exclusion_excludes_nothing(tmp_path: Path, raw: Any) -> None:
    result = _evaluate(
        _workspace(tmp_path), 2704.0, notice_emitted=True, excluded_seconds=raw
    )
    assert result.enforce is True
    assert result.notice is not None and result.notice["excluded_seconds"] == 0.0


def test_exclusion_never_exceeds_wall_elapsed(tmp_path: Path) -> None:
    result = _evaluate(_workspace(tmp_path), 700.0, excluded_seconds=float("1e9"))
    assert result.notice is None and result.enforce is False


# --- launcher wiring: real monitor loop, fake clock + synthetic stream ----


class _Hub:
    """The two ``ProcessManager`` methods under test on a minimal host."""

    _await_exit_watching_zero_delta = (
        process_launcher.ProcessManager._await_exit_watching_zero_delta
    )
    _maybe_emit_zero_delta_notice = (
        process_launcher.ProcessManager._maybe_emit_zero_delta_notice
    )

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.cancels: list[str] = []

    def cancel(self, request_id: str, reason: str) -> dict[str, Any]:
        self.cancels.append(reason)
        return {"ok": True, "request_id": request_id, "state": "cancel_requested"}

    def _append_event(self, event: dict[str, Any]) -> dict[str, Any]:
        self.events.append(dict(event))
        return dict(event)

    def notices(self) -> list[dict[str, Any]]:
        return [e for e in self.events if e.get("notice") == zd.ZERO_DELTA_NOTICE]


class _ScriptedProcess:
    """Each poll appends its scripted stream lines, then times out; then exits."""

    pid = 4242

    def __init__(self, stream: Path, script: list[list[dict[str, Any]]]) -> None:
        self.stream = stream
        self.script = script
        self.waits = 0

    def wait(self, timeout: float | None = None) -> int:
        if self.waits >= len(self.script):
            return 0
        events = self.script[self.waits]
        if events:
            with self.stream.open("ab") as handle:
                handle.write(_jsonl(*events))
        self.waits += 1
        raise subprocess.TimeoutExpired("worker", timeout or 0.0)

    def poll(self) -> int:
        return 0


def _run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    seconds: list[float],
    script: list[list[dict[str, Any]]],
) -> tuple[_Hub, process_launcher._LiveProcess]:
    assert len(seconds) == len(script) + 1
    workspace = _workspace(tmp_path)
    metadata_path = tmp_path / "req.request.json"
    metadata_path.write_text(
        json.dumps({
            "request_id": "req",
            "workspace": workspace.as_metadata(),
            "required_outputs": [ALLOWED],
        }),
        encoding="utf-8",
    )
    stream = tmp_path / "stdout.log"
    process = _ScriptedProcess(stream, script)
    live = process_launcher._LiveProcess(
        request_id="req",
        task_id="TASK_NF02571",
        runner="claude_worker",
        topic="task_mcp",
        adapter_id="claude_cli",
        model="claude-opus-5",
        process=process,  # type: ignore[arg-type]
        stdout_path=stream,
        stderr_path=tmp_path / "stderr.log",
        started_at="2026-12-08T00:00:00+00:00",
        timeout_seconds=TIMEOUT,
        isolated=True,
        metadata_path=metadata_path,
    )
    monkeypatch.setattr(
        process_launcher.time,
        "monotonic",
        lambda: seconds[min(process.waits, len(seconds) - 1)],
    )
    hub = _Hub()
    hub._await_exit_watching_zero_delta(live)  # type: ignore[arg-type]
    return hub, live


def test_heartbeating_validation_run_across_the_deadline_is_not_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub, live = _run(
        tmp_path,
        monkeypatch,
        seconds=[0.0, 700.0, 2000.0, 2704.0],
        script=[[], [{"type": "assistant"}, _beat(100.0)], [_beat(804.0)]],
    )
    assert hub.cancels == []
    assert [n["enforced"] for n in hub.notices()] == [False]
    assert hub.notices()[0]["in_flight_tool"] is None
    assert hub.notices()[0]["excluded_seconds"] == 0.0
    assert live.zero_delta_tripwire_settled is False
    assert live.zero_delta_tool_clock.in_flight_tool == VALIDATION
    # Only the hub-measured 2000 -> 2704 interval, capped by heartbeat progress
    # (100 -> 804); the 100 s before the first sighting are not credited.
    assert live.zero_delta_tool_clock.excluded_seconds == 704.0


def test_deadline_is_extended_by_exactly_the_in_flight_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 800 hub-measured seconds inside validation_run (1500 -> 2300) move the
    # 2700 s deadline to 3500 s.
    hub, _live = _run(
        tmp_path,
        monkeypatch,
        seconds=[0.0, 700.0, 1500.0, 2300.0, 2704.0, 3499.0, 3501.0],
        script=[[], [_beat(100.0)], [_beat(900.0)], [TOOL_RESULT], [], []],
    )
    assert hub.cancels == ["stalled_no_edit"]
    notices = hub.notices()
    assert [n["enforced"] for n in notices] == [False, True]
    enforced = notices[1]
    assert enforced["reason"] == "stalled_no_edit"
    assert enforced["elapsed_seconds"] == 3501.0
    assert enforced["excluded_seconds"] == 800.0
    assert enforced["in_flight_tool"] is None
    assert enforced["cancel_ok"] is True


def test_frozen_heartbeat_stops_pausing_and_receipt_names_the_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Heartbeats advance 100 -> 400 over 300 hub seconds, then freeze: only
    # those 300 s are excluded, and the frozen tail pauses nothing.
    hub, _live = _run(
        tmp_path,
        monkeypatch,
        seconds=[0.0, 700.0, 2000.0, 2300.0, 3100.0],
        script=[[], [_beat(100.0)], [_beat(400.0)], []],
    )
    assert hub.cancels == ["stalled_no_edit"]
    enforced = hub.notices()[-1]
    assert enforced["enforced"] is True
    assert enforced["in_flight_tool"] == VALIDATION
    assert enforced["excluded_seconds"] == 300.0


def test_no_in_flight_tool_and_no_edit_is_still_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub, live = _run(
        tmp_path,
        monkeypatch,
        seconds=[0.0, 700.0, 2704.0],
        script=[[], []],
    )
    assert hub.cancels == ["stalled_no_edit"]
    enforced = hub.notices()[-1]
    assert enforced["enforced"] is True
    assert enforced["reason"] == "stalled_no_edit"
    assert enforced["in_flight_tool"] is None
    assert enforced["excluded_seconds"] == 0.0
    assert live.zero_delta_tripwire_settled is True


def test_non_hub_tool_heartbeat_does_not_pause_the_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub, _live = _run(
        tmp_path,
        monkeypatch,
        seconds=[0.0, 700.0, 2704.0],
        script=[[], [_beat(2000.0, tool="Bash")]],
    )
    assert hub.cancels == ["stalled_no_edit"]
    assert hub.notices()[-1]["excluded_seconds"] == 0.0
