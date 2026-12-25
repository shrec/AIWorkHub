"""NF-2026-03172: owner messages and callbacks reach the RUNNING Claude Manager Chat turn.

Backend level: the real ``CliManagerBackend`` drives a scripted child process that speaks the
measured ``--input-format stream-json --replay-user-messages`` protocol (no provider call).
Service level: a backend that takes live input shows when ``send`` / a callback wake is injected
into the running turn and when it is queued as before, and that nothing injected is ever lost
or delivered twice.
"""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import manager_loop_backends as mlb  # noqa: E402
from aiworkhub import manager_loop_service  # noqa: E402

from conftest import wall_clock_scale  # noqa: E402
from test_manager_loop_backends import _ADAPTER_SHAPES, SimplePlan, kinds  # noqa: E402
from test_manager_loop_service import (  # noqa: E402
    _PNG,
    FakeManagerBackend,
    _attached,
    _install_fakes,
)

_CHILD = r'''
import json, sys, time
from pathlib import Path

scenario, marks = sys.argv[1], Path(sys.argv[2])


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def mark(name):
    (marks / name).write_text("x", encoding="utf-8")


def wait_for(name, limit=60.0):
    end = time.time() + limit
    while not (marks / name).exists() and time.time() < end:
        time.sleep(0.02)


def read():
    line = sys.stdin.readline()
    return json.loads(line) if line.strip() else None


def replay(message):
    out({"type": "user", "uuid": message["uuid"], "isReplay": True, "message": message["message"]})


def say(text):
    out({"type": "assistant", "message": {"role": "assistant", "model": "m",
                                          "content": [{"type": "text", "text": text}]}})


def use(i, cw, cr, o):
    return {"input_tokens": i, "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr,
            "output_tokens": o, "iterations": [{"input_tokens": i, "output_tokens": o}]}


def result(usage, cost, subtype="success"):
    out({"type": "result", "subtype": subtype, "is_error": subtype != "success", "result": "",
         "session_id": "s-1", "total_cost_usd": cost, "usage": usage})


def background(tasks):
    out({"type": "system", "subtype": "background_tasks_changed", "tasks": tasks})


def drain():
    while sys.stdin.readline():
        pass


JOB = [{"task_id": "b1", "run_id": "r1", "task_type": "local_bash", "description": "sleep",
        "start_time": 1}]

if scenario == "deaf":
    say("working")
    time.sleep(120)
    sys.exit(0)

replay(read())
if scenario == "plain":
    say("hello")
    result(use(1, 2, 3, 4), 0.001)
    mark("result1")
    drain()
elif scenario == "tool":
    out({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t1", "name": "mcp__probe__wait", "input": {}}]}})
    second = read()
    out({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "waited"}]}})
    replay(second)
    say("done")
    result(use(1, 2, 3, 4), 0.002)
    drain()
elif scenario == "text":
    say("first answer")
    result(use(1, 10, 20, 30), 0.001)
    second = read()
    time.sleep(0.2)
    replay(second)
    say("second answer")
    result(use(2, 5, 6, 7), 0.003)
    drain()
elif scenario == "background":
    background(JOB)
    say("working")
    result(use(4, 8639, 13571, 343), 0.00217)
    mark("result1")
    wait_for("release")
    background([])
    say("finished")
    result(use(4, 392, 11351, 154), 0.00244)
    drain()
elif scenario == "silent":
    background(JOB)
    say("working")
    result(use(4, 8639, 13571, 343), 0.00217)
    mark("result1")
    time.sleep(120)
elif scenario == "die":
    say("working")
    read()
    sys.exit(3)
elif scenario == "budget":
    say("working")
    read()
    result(use(1, 1, 1, 1), 0.01, "error_max_budget_usd")
    sys.exit(1)
'''


def _until(predicate: Callable[[], Any], limit: float = 20.0) -> bool:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


class Rig:
    """The real claude backend over one scripted child per turn."""

    def __init__(self, tmp_path: Path, scenario: str, **options: Any) -> None:
        self.marks = tmp_path / "marks"
        self.marks.mkdir()
        self.script = tmp_path / "live_child.py"
        self.script.write_text(_CHILD, encoding="utf-8")
        self.scenario = scenario
        self.argv_calls: list[list[str]] = []
        self.stdin_texts: list[str | None] = []
        self.children: list[Any] = []
        self.cli = mlb.CliManagerBackend(
            "claude_cli",
            "fixture-model",
            tmp_path,
            plan_builder=self.plan_builder,
            spawn=self.spawn,
            **options,
        )
        self.cli.start("brief")

    def plan_builder(self, backend_id: str, prompt: str, repo: Any, *, model: str = "") -> Any:
        return SimplePlan(_ADAPTER_SHAPES[backend_id](prompt, model), str(repo))

    def spawn(self, argv: Any, cwd: str | None, stdin_text: str | None = None) -> Any:
        self.argv_calls.append(list(argv))
        self.stdin_texts.append(stdin_text)
        child = subprocess.Popen(
            [sys.executable, str(self.script), self.scenario, str(self.marks)],
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self.children.append(child)
        return child


def _line(uid: str = "u-1", text: str = "second", client_id: str = "c-1") -> dict[str, Any]:
    return {"type": "user_message", "payload": {"text": text, "client_id": client_id}, "uuid": uid}


def _send_injecting(rig: Rig, trigger: str) -> tuple[list[dict[str, Any]], list[bool]]:
    """Run one turn, injecting one message when the first ``trigger`` event arrives."""
    events: list[dict[str, Any]] = []
    injected: list[bool] = []
    for event in rig.cli.send("go"):
        events.append(event)
        if not injected and event["type"] == trigger:
            injected.append(rig.cli.inject("u-1", "second", _line()))
    return events, injected


def _end_spy(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []
    original = mlb._end_process

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(mlb, "_end_process", spy)
    return calls


def _consume(rig: Rig) -> tuple[list[dict[str, Any]], threading.Event]:
    events: list[dict[str, Any]] = []
    finished = threading.Event()

    def run() -> None:
        for event in rig.cli.send("go"):
            events.append(event)
        finished.set()

    threading.Thread(target=run, daemon=True).start()
    return events, finished


# Backend level -------------------------------------------------------------------------------


def test_a_claude_turn_opens_with_one_stream_json_line_and_the_replay_flags(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "plain")
    events = list(rig.cli.send("go"))

    (argv,) = rig.argv_calls
    start = argv.index("--input-format")
    assert argv[start : start + 3] == list(mlb.CLAUDE_STREAM_INPUT_TOKENS)
    (stdin_text,) = rig.stdin_texts
    assert stdin_text is not None and stdin_text.endswith("\n") and stdin_text.count("\n") == 1
    first = json.loads(stdin_text)
    assert first["type"] == "user" and first["uuid"]
    assert first["message"]["role"] == "user"
    assert first["message"]["content"] == [{"type": "text", "text": "brief\n\ngo"}]
    assert kinds(events) == ["assistant_text", "turn_end"], "the first prompt's replay yields nothing"
    rig.cli.close()


def test_a_message_injected_during_a_tool_call_is_recorded_after_its_tool_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A host under load may take a while to let a CLI exit; that is not a kill to assert on.
    monkeypatch.setattr(mlb, "TERMINAL_EXIT_GRACE_SECONDS", 30.0)
    rig = Rig(tmp_path, "tool")
    events, injected = _send_injecting(rig, "tool_call")

    assert injected == [True]
    assert kinds(events) == ["tool_call", "tool_result", "user_message", "assistant_text", "turn_end"]
    assert events[2]["payload"]["client_id"] == "c-1" and events[2]["payload"]["text"] == "second"
    assert rig.cli.undelivered() == []
    assert rig.children[-1].wait(timeout=10) == 0
    rig.cli.close()


def test_a_message_injected_while_the_last_text_streams_holds_the_first_result(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "text")
    events, injected = _send_injecting(rig, "assistant_text")

    assert injected == [True]
    assert kinds(events) == ["assistant_text", "user_message", "assistant_text", "turn_end"]
    assert [e["payload"]["text"] for e in events if e["type"] == "assistant_text"] == [
        "first answer",
        "second answer",
    ]
    usage = events[-1]["payload"]["usage"]
    assert (usage["input"], usage["cache_write"], usage["cache_read"], usage["output"]) == (3, 15, 26, 37)
    assert usage["cost_usd"] == pytest.approx(0.003)
    assert rig.cli.undelivered() == []
    rig.cli.close()


def test_a_background_job_keeps_the_turn_and_the_process_alive_until_it_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mlb, "TERMINAL_EXIT_GRACE_SECONDS", 0.3)
    ended = _end_spy(monkeypatch)
    rig = Rig(tmp_path, "background")
    events, finished = _consume(rig)

    assert _until(lambda: (rig.marks / "result1").exists())
    time.sleep(1.0)  # well past the exit grace: the first result must not have armed it
    assert not finished.is_set() and "turn_end" not in kinds(events)
    child = rig.children[-1]
    assert child.poll() is None
    # The grace is read when the turn really ends: give a loaded host room to let the CLI leave.
    monkeypatch.setattr(mlb, "TERMINAL_EXIT_GRACE_SECONDS", 30.0)
    (rig.marks / "release").write_text("go", encoding="utf-8")

    assert finished.wait(timeout=20)
    assert kinds(events) == ["assistant_text", "assistant_text", "turn_end"]
    usage = events[-1]["payload"]["usage"]
    assert (usage["input"], usage["cache_write"], usage["cache_read"], usage["output"]) == (
        8, 9031, 24922, 497,
    )
    assert usage["cost_usd"] == pytest.approx(0.00244)
    assert (child.wait(timeout=10), ended) == (0, []), "the CLI left by itself and nothing was killed"
    assert child.stdin.closed
    rig.cli.close()


def test_without_injection_or_background_one_result_ends_the_turn_and_the_process_leaves_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mlb, "TERMINAL_EXIT_GRACE_SECONDS", 30.0)
    ended = _end_spy(monkeypatch)
    rig = Rig(tmp_path, "plain")

    events = list(rig.cli.send("go"))

    assert kinds(events) == ["assistant_text", "turn_end"]
    child = rig.children[-1]
    assert _until(lambda: child.stdin.closed, 5.0)
    assert (child.wait(timeout=10), ended) == (0, []), "the CLI left by itself and nothing was killed"
    assert rig.cli.inject("late", "too late", _line("late")) is False
    assert rig.cli.undelivered() == []
    rig.cli.close()


@pytest.mark.wall_clock_bound
def test_a_background_job_silent_for_the_window_ends_the_turn_with_its_held_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ended = _end_spy(monkeypatch)
    rig = Rig(tmp_path, "silent", timeout_seconds=2.0)

    began = time.monotonic()
    events = list(rig.cli.send("go"))

    assert time.monotonic() - began < 30.0 * wall_clock_scale()
    assert kinds(events) == ["assistant_text", "turn_end"], "the held result stands, it is not an error"
    assert events[-1]["payload"]["usage"]["output"] == 343
    assert ended, "the silent process tree is ended"
    assert rig.children[-1].wait(timeout=10) is not None
    assert not rig.cli.is_running()
    rig.cli.close()


@pytest.mark.wall_clock_bound
def test_inject_never_blocks_on_a_child_that_does_not_read_stdin(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "deaf", timeout_seconds=60.0)
    events: list[dict[str, Any]] = []
    timing: dict[str, Any] = {}

    def run() -> None:
        for event in rig.cli.send("go"):
            events.append(event)
            if event["type"] == "assistant_text" and "ok" not in timing:
                began = time.monotonic()
                timing["ok"] = rig.cli.inject("u-big", "x" * 1_000_000, _line("u-big", "big"))
                timing["took"] = time.monotonic() - began

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    assert _until(lambda: "took" in timing)
    assert timing["ok"] is True and timing["took"] < 2.0 * wall_clock_scale()

    closing = time.monotonic()
    rig.cli.close()
    worker.join(timeout=20)
    assert not worker.is_alive() and time.monotonic() - closing < 20.0 * wall_clock_scale()
    assert events[-1]["type"] in {"error", "turn_stopped"}
    assert rig.cli.undelivered() == ["u-big"]
    assert rig.children[-1].wait(timeout=10) is not None


def test_a_message_the_process_never_echoed_is_undelivered_when_the_process_dies(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "die")
    events, injected = _send_injecting(rig, "assistant_text")

    assert injected == [True]
    assert kinds(events) == ["assistant_text", "error"]
    assert rig.cli.undelivered() == ["u-1"]
    rig.cli.close()


def test_a_budget_stop_ends_the_turn_and_leaves_the_pending_message_undelivered(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "budget")
    events, injected = _send_injecting(rig, "assistant_text")

    assert injected == [True]
    assert kinds(events) == ["assistant_text", "turn_end"]
    assert events[-1]["payload"].get("stopped") == "budget"
    assert rig.cli.undelivered() == ["u-1"]
    rig.cli.close()


def test_inject_is_refused_without_a_running_turn(tmp_path: Path) -> None:
    rig = Rig(tmp_path, "plain")
    assert rig.cli.inject("u-0", "nobody listens", _line("u-0")) is False
    assert rig.cli.undelivered() == []
    rig.cli.close()


# Service level -------------------------------------------------------------------------------


class LiveBackend(FakeManagerBackend):
    """A backend that takes live input: its first turn runs on the test's commands.

    ``replay`` yields the n-th injected event, ``end`` finishes the turn, ``die`` fails it.
    Every later turn finishes by itself, so a requeued message runs as a normal turn.
    """

    def __init__(self, backend_id: str, model: str) -> None:
        super().__init__(backend_id, model)
        self.reasoning_level = ""
        self.injected: list[tuple[str, str, Any]] = []
        self.commands: queue.Queue[tuple[str, int]] = queue.Queue()
        self.turns = 0
        self._accepting = False
        self._lock = threading.Lock()

    def inject(self, message_uuid: str, text: str, event: Any) -> bool:
        with self._lock:
            if not self._accepting:
                return False
            self.injected.append((message_uuid, text, event))
            return True

    def send(self, message: str) -> Any:
        self.messages.append(message)
        self.images_seen.append(tuple(getattr(self, "images", ())))
        self.turns += 1
        manual = self.turns == 1
        if manual:
            with self._lock:
                self._accepting = True
        self.entered.set()
        return self._stream(message, manual)

    def _stream(self, message: str, manual: bool) -> Any:
        yield {"type": "assistant_text", "payload": {"text": f"ack: {message}"}}
        if not manual:
            yield {"type": "turn_end", "payload": {}}
            return
        try:
            while True:
                command, index = self.commands.get(timeout=20)
                if command == "replay":
                    yield self.injected[index][2]
                elif command == "end":
                    yield {"type": "turn_end", "payload": {}}
                    return
                else:
                    yield {"type": "error", "payload": {"source": "backend", "error": "worker_failed"}}
                    return
        finally:
            with self._lock:
                self._accepting = False

    def close(self) -> None:
        self.closed = True
        self.commands.put(("die", 0))


def _install_live(monkeypatch: pytest.MonkeyPatch) -> list[LiveBackend]:
    _install_fakes(monkeypatch)
    built: list[LiveBackend] = []

    def factory(repo: Any, **_options: Any) -> Callable[[str, str], LiveBackend]:
        def build(backend_id: str, model: str) -> LiveBackend:
            backend = LiveBackend(backend_id, model)
            built.append(backend)
            return backend

        return build

    monkeypatch.setattr(manager_loop_service, "manager_backend_factory", factory)
    return built


def _events(tmp_path: Path, session_id: str) -> list[dict[str, Any]]:
    return manager_loop_service.events(tmp_path, session_id, limit=1000)["events"]


def _of(tmp_path: Path, session_id: str, kind: str) -> list[dict[str, Any]]:
    return [event for event in _events(tmp_path, session_id) if event["type"] == kind]


def _running(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[LiveBackend, str]:
    """A started session whose first turn ("one") runs and takes live input."""
    backends = _install_live(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    first = manager_loop_service.send(tmp_path, "one")
    assert first["ok"] is True
    backend = backends[0]
    assert backend.entered.wait(timeout=5)
    return backend, str(first["session_id"])


def test_a_send_during_a_running_turn_is_injected_and_recorded_where_the_cli_replays_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend, session_id = _running(monkeypatch, tmp_path)

    result = manager_loop_service.send(tmp_path, "two", client_id="c2")

    assert result == {"ok": True, "injected": True, "session_id": session_id}
    assert manager_loop_service.status(tmp_path)["send_queue"] == []
    assert [text for _uid, text, _event in backend.injected] == ["two"]
    assert [e["payload"]["text"] for e in _of(tmp_path, session_id, "user_message")] == ["one"]
    backend.commands.put(("replay", 0))
    backend.commands.put(("end", 0))
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=10) is True
    sent = _of(tmp_path, session_id, "user_message")
    assert [e["payload"]["text"] for e in sent] == ["one", "two"]
    assert sent[1]["payload"]["client_id"] == "c2"
    assert backend.messages == ["one"], "an injected message is not also a turn of its own"


def test_a_send_that_names_the_running_route_is_injected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        manager_loop_service, "authorize_selected_route", lambda repo, backend_id, model: (backend_id, model)
    )
    backend, session_id = _running(monkeypatch, tmp_path)

    result = manager_loop_service.send(tmp_path, "two", "fake", "model-a")

    assert result == {"ok": True, "injected": True, "session_id": session_id}
    backend.commands.put(("end", 0))
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=10) is True


@pytest.mark.parametrize("case", ["images", "depth", "route", "behind_queue"])
def test_a_send_that_cannot_join_the_running_turn_is_queued_as_before(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    monkeypatch.setattr(
        manager_loop_service, "authorize_selected_route", lambda repo, backend_id, model: (backend_id, model)
    )
    backend, _session_id = _running(monkeypatch, tmp_path)

    if case == "images":
        result = manager_loop_service.send(tmp_path, "two", images=_attached(_PNG))
    elif case == "depth":
        result = manager_loop_service.send(tmp_path, "two", reasoning="high")
    elif case == "route":
        result = manager_loop_service.send(tmp_path, "two", "fake", "model-b")
    else:
        assert manager_loop_service.send(tmp_path, "two", images=_attached(_PNG))["queued"] is True
        result = manager_loop_service.send(tmp_path, "three")

    assert result["ok"] is True and result.get("queued") is True and "injected" not in result
    assert backend.injected == []
    manager_loop_service.stop(tmp_path)
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=10) is True
    assert backend.messages == ["one"]


def test_a_message_never_replayed_runs_as_the_next_turn_once_and_before_later_queued_ones(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend, session_id = _running(monkeypatch, tmp_path)
    assert manager_loop_service.send(tmp_path, "two", client_id="c2")["injected"] is True
    queued = manager_loop_service.send(tmp_path, "pic", images=_attached(_PNG))
    assert queued["queued"] is True

    backend.commands.put(("die", 0))  # the turn fails before the CLI ever replayed "two"
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=10) is True

    assert backend.messages == ["one", "two", "pic"]
    assert [e["payload"]["text"] for e in _of(tmp_path, session_id, "user_message")] == [
        "one",
        "two",
        "pic",
    ]
    assert len(backend.injected) == 1, "the requeued message is run, never injected twice"


def test_an_owner_stop_drops_the_undelivered_message_and_reports_its_client_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend, session_id = _running(monkeypatch, tmp_path)
    assert manager_loop_service.send(tmp_path, "two", client_id="c2")["injected"] is True

    stopped = manager_loop_service.stop(tmp_path)

    assert stopped["dropped_queued"] == 1
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=10) is True
    (dropped,) = _of(tmp_path, session_id, "queue_dropped")
    assert dropped["payload"] == {"count": 1, "client_ids": ["c2"]}
    assert backend.messages == ["one"]
    assert [e["payload"]["text"] for e in _of(tmp_path, session_id, "user_message")] == ["one"]


def test_a_callback_wake_is_injected_recorded_and_reported_done_once_at_the_replay(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend, session_id = _running(monkeypatch, tmp_path)
    outcomes: list[tuple[bool, list[Any]]] = []

    def done(delivered: bool, errors: Any = ()) -> None:
        outcomes.append((delivered, list(errors)))

    assert manager_loop_service._wake_dispatch(tmp_path, {"task_id": "T-1", "state": "done"}, done) is True
    assert [text for _uid, text, _event in backend.injected] == ["callback: T-1 -> done"]
    assert outcomes == [], "reported only once the CLI took the line up"

    backend.commands.put(("replay", 0))
    assert _until(lambda: outcomes, 10.0)
    assert outcomes == [(True, [])]
    backend.commands.put(("end", 0))
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=10) is True

    assert outcomes == [(True, [])]
    (callback,) = _of(tmp_path, session_id, "callback")
    assert callback["payload"]["task_id"] == "T-1"
    assert backend.messages == ["one"]


def test_a_callback_wake_never_replayed_is_requeued_and_runs_as_a_wake_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend, _session_id = _running(monkeypatch, tmp_path)
    outcomes: list[bool] = []

    def done(delivered: bool, _errors: Any = ()) -> None:
        outcomes.append(delivered)

    assert manager_loop_service._wake_dispatch(tmp_path, {"task_id": "T-1", "state": "done"}, done) is True
    assert outcomes == []
    backend.commands.put(("die", 0))
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=10) is True

    assert backend.messages == ["one", "callback: T-1 -> done"]
    assert outcomes == [True], "reported once, after the turn that really carried it"
    assert len(backend.injected) == 1


def test_a_callback_wake_queues_behind_a_queued_owner_send(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend, _session_id = _running(monkeypatch, tmp_path)
    outcomes: list[bool] = []
    assert manager_loop_service.send(tmp_path, "pic", images=_attached(_PNG))["queued"] is True

    assert manager_loop_service._wake_dispatch(
        tmp_path, {"task_id": "T-1", "state": "done"}, lambda delivered, _errors=(): outcomes.append(delivered)
    ) is True
    assert backend.injected == []
    backend.commands.put(("end", 0))
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=10) is True

    assert backend.messages == ["one", "pic", "callback: T-1 -> done"]
    assert outcomes == [True]
