"""NF-2026-00981: the Manager console send-queue contract, pinned end to end.

(a) a message sent while a turn runs is queued, shown with its text, and runs as the next turn;
(b) several queued messages run one per turn, FIFO, none lost or duplicated, also around a wake;
(c) the queued strip (``status()["send_queue"]``) loses each message exactly as its turn starts;
(d) Stop drops the queue with one ``queue_dropped`` marker naming the dropped sends;
(e) a message queued behind a rotation is delivered to the successor instead of being lost.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import manager_loop_service  # noqa: E402

from test_manager_loop_service import _install_fakes  # noqa: E402


class _Steps:
    """A backend gate that lets exactly one held turn through per ``set()``."""

    def __init__(self) -> None:
        self._permits = threading.Semaphore(0)

    def wait(self, timeout: float | None = None) -> bool:
        return self._permits.acquire(timeout=timeout)

    def is_set(self) -> bool:
        return False

    def set(self) -> None:
        self._permits.release()


def _gate_every_backend(monkeypatch: Any) -> None:
    """Every backend built from now on (a rotation's successor too) holds its turns on its own gate.

    One gate each: a backend's close() sets its gate, which must never release another's turn.
    """

    build_for = manager_loop_service.manager_backend_factory

    def factory(repo: Any, **options: Any) -> Any:
        build = build_for(repo, **options)

        def gated(backend_id: str, model: str) -> Any:
            backend = build(backend_id, model)
            backend.gate = threading.Event()
            return backend

        return gated

    monkeypatch.setattr(manager_loop_service, "manager_backend_factory", factory)


def _events(tmp_path: Path, session_id: str) -> list[dict[str, Any]]:
    return manager_loop_service.events(tmp_path, session_id, limit=1000)["events"]


def _user_texts(tmp_path: Path, session_id: str) -> list[str]:
    return [
        event["payload"]["text"]
        for event in _events(tmp_path, session_id)
        if event["type"] == "user_message"
    ]


def _session_id(tmp_path: Path) -> str:
    session = manager_loop_service.status(tmp_path)["session"]
    assert session is not None
    return str(session["session_id"])


# (a) ------------------------------------------------------------------------------------------


def test_a_send_during_a_running_turn_is_queued_with_its_text_and_runs_as_the_next_turn(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    backend = backends[0]
    backend.gate = threading.Event()

    first = manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)
    queued = manager_loop_service.send(tmp_path, "two", client_id="q-two")

    assert queued == {"ok": True, "queued": True, "position": 1, "session_id": first["session_id"]}
    assert [item["text"] for item in manager_loop_service.status(tmp_path)["send_queue"]] == ["two"]
    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert backend.messages == ["one", "two"]
    sent = [
        (event["turn"], event["payload"]["text"])
        for event in _events(tmp_path, first["session_id"])
        if event["type"] == "user_message"
    ]
    assert sent == [(1, "one"), (2, "two")]


def test_a_send_typed_while_the_running_turn_still_binds_its_session_is_queued(
    monkeypatch: Any, tmp_path: Path
) -> None:
    # status() already says running while the first send binds (route pin, backend start), so
    # the owner types; that message used to be refused with manager_turn_in_progress and lost.
    backends = _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    binding, release = threading.Event(), threading.Event()
    original = manager_loop_service._bind_turn_session
    calls: list[int] = []

    def slow_bind(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            binding.set()
            assert release.wait(timeout=10)
        return original(*args, **kwargs)

    monkeypatch.setattr(manager_loop_service, "_bind_turn_session", slow_bind)
    first: dict[str, Any] = {}
    sender = threading.Thread(target=lambda: first.update(manager_loop_service.send(tmp_path, "one")))
    sender.start()
    assert binding.wait(timeout=5)
    assert manager_loop_service.status(tmp_path)["running"] is True

    queued = manager_loop_service.send(tmp_path, "two")
    shown = [item["text"] for item in manager_loop_service.status(tmp_path)["send_queue"]]
    release.set()
    sender.join(timeout=5)

    assert queued["ok"] is True and queued.get("queued") is True and queued["position"] == 1
    assert shown == ["two"]
    assert first["ok"] is True
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert backends[0].messages == ["one", "two"]
    assert _user_texts(tmp_path, first["session_id"]) == ["one", "two"]


def test_a_message_queued_behind_a_turn_whose_bind_fails_still_runs(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    binding, release = threading.Event(), threading.Event()
    original = manager_loop_service._bind_turn_session
    calls: list[int] = []

    def failing_first_bind(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            binding.set()
            assert release.wait(timeout=10)
            return None, {"ok": False, "error": "manager_backend_unavailable:fake:gone"}
        return original(*args, **kwargs)

    monkeypatch.setattr(manager_loop_service, "_bind_turn_session", failing_first_bind)
    first: dict[str, Any] = {}
    sender = threading.Thread(target=lambda: first.update(manager_loop_service.send(tmp_path, "one")))
    sender.start()
    assert binding.wait(timeout=5)
    queued = manager_loop_service.send(tmp_path, "two")
    release.set()
    sender.join(timeout=5)

    assert queued.get("queued") is True
    assert first == {"ok": False, "error": "manager_backend_unavailable:fake:gone"}
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert backends[0].messages == ["two"]
    status = manager_loop_service.status(tmp_path)
    assert status["running"] is False and status["send_queue"] == []


# (b) ------------------------------------------------------------------------------------------


def test_several_queued_messages_run_one_per_turn_in_order_with_none_lost_or_duplicated(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    backend = backends[0]
    backend.gate = threading.Event()

    first = manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)
    positions = [manager_loop_service.send(tmp_path, text)["position"] for text in ("A", "B", "C")]
    assert positions == [1, 2, 3]
    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    assert backend.messages == ["one", "A", "B", "C"]
    sent = [
        (event["turn"], event["payload"]["text"])
        for event in _events(tmp_path, first["session_id"])
        if event["type"] == "user_message"
    ]
    assert sent == [(1, "one"), (2, "A"), (3, "B"), (4, "C")]


def test_queued_owner_messages_keep_their_order_around_an_interleaving_callback_wake(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    backend = backends[0]
    backend.gate = threading.Event()
    outcomes: list[bool] = []

    first = manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)
    assert manager_loop_service.send(tmp_path, "A")["position"] == 1
    member = {"task_id": "T-9", "state": "done"}
    assert manager_loop_service._wake_dispatch(
        tmp_path, member, lambda delivered, _errors=(): outcomes.append(delivered)
    ) is True
    assert manager_loop_service.send(tmp_path, "B")["position"] == 2
    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    # The owner goes ahead of the callback; every message runs exactly once.
    assert backend.messages == ["one", "A", "B", "callback: T-9 -> done"]
    assert outcomes == [True]
    assert _user_texts(tmp_path, first["session_id"]) == ["one", "A", "B"]


def test_messages_queued_behind_a_wake_turn_run_before_the_wake_it_starts_next(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    backend = backends[0]
    backend.gate = threading.Event()
    started_next: list[bool] = []

    def done(_delivered: bool, _errors: Any = ()) -> None:
        started_next.append(
            manager_loop_service._wake_dispatch(
                tmp_path, {"task_id": "T-2", "state": "done"}, lambda _d, _e=(): None
            )
        )

    assert manager_loop_service._wake_dispatch(tmp_path, {"task_id": "T-1", "state": "done"}, done)
    assert backend.entered.wait(timeout=5)
    assert manager_loop_service.send(tmp_path, "A")["queued"] is True
    assert manager_loop_service.send(tmp_path, "B")["queued"] is True
    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    assert started_next == [True]
    assert backend.messages == ["callback: T-1 -> done", "A", "B", "callback: T-2 -> done"]
    assert _user_texts(tmp_path, _session_id(tmp_path)) == ["A", "B"]


# (c) ------------------------------------------------------------------------------------------


def test_the_queued_strip_loses_each_message_exactly_when_its_turn_starts(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    backend = backends[0]
    steps = _Steps()
    backend.gate = steps

    first = manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)
    for text in ("A", "B", "C"):
        assert manager_loop_service.send(tmp_path, text)["queued"] is True
    order = ["one", "A", "B", "C"]
    for index in range(len(order)):
        if index:
            assert backend.entered.wait(timeout=5), f"turn {index + 1} never started"
        backend.entered.clear()
        shown = [item["text"] for item in manager_loop_service.status(tmp_path)["send_queue"]]
        # The running message is in the transcript and no longer in the strip; the rest wait.
        assert shown == order[index + 1:]
        assert _user_texts(tmp_path, first["session_id"]) == order[: index + 1]
        steps.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert manager_loop_service.status(tmp_path)["send_queue"] == []


# (d) ------------------------------------------------------------------------------------------


def test_stop_drops_the_queue_as_one_marker_that_names_each_dropped_send(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    backend = backends[0]
    backend.gate = threading.Event()

    first = manager_loop_service.send(tmp_path, "one", client_id="run-1")
    assert backend.entered.wait(timeout=5)
    assert manager_loop_service.send(tmp_path, "two", client_id="q-a")["queued"] is True
    assert manager_loop_service.send(tmp_path, "three", client_id="q-b")["queued"] is True

    assert manager_loop_service.stop(tmp_path)["dropped_queued"] == 2
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    events = _events(tmp_path, first["session_id"])
    (dropped,) = [event for event in events if event["type"] == "queue_dropped"]
    assert dropped["turn"] == 1
    assert dropped["payload"] == {"count": 2, "client_ids": ["q-a", "q-b"]}
    assert backend.messages == ["one"]
    assert manager_loop_service.status(tmp_path)["send_queue"] == []


def test_stop_while_the_turn_binds_drops_the_queue_with_a_visible_marker(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    session_id = _session_id(tmp_path)
    binding, release = threading.Event(), threading.Event()
    original = manager_loop_service._bind_turn_session
    calls: list[int] = []

    def slow_bind(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            binding.set()
            assert release.wait(timeout=10)
        return original(*args, **kwargs)

    monkeypatch.setattr(manager_loop_service, "_bind_turn_session", slow_bind)
    sender = threading.Thread(target=lambda: manager_loop_service.send(tmp_path, "one"))
    sender.start()
    assert binding.wait(timeout=5)
    assert manager_loop_service.send(tmp_path, "two", client_id="q-a").get("queued") is True

    assert manager_loop_service.stop(tmp_path)["dropped_queued"] == 1
    release.set()
    sender.join(timeout=5)
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    dropped = [event for event in _events(tmp_path, session_id) if event["type"] == "queue_dropped"]
    assert [event["payload"] for event in dropped] == [{"count": 1, "client_ids": ["q-a"]}]
    assert "two" not in _user_texts(tmp_path, session_id)


# (e) ------------------------------------------------------------------------------------------


def _rotate_with_a_queued_send(
    monkeypatch: Any, tmp_path: Path, *send_route: str
) -> tuple[list[Any], str]:
    backends = _install_fakes(monkeypatch)
    # The rotated session's route is one the catalog does not name (an owner pick): only the
    # session itself remembers it.
    monkeypatch.setattr(manager_loop_service, "resolve_manager_route", lambda *_a, **_k: None)
    monkeypatch.setattr(
        manager_loop_service, "authorize_selected_route", lambda _repo, backend_id, model: (backend_id, model)
    )
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    rotated = _session_id(tmp_path)
    backend = backends[0]
    backend.gate = threading.Event()

    assert manager_loop_service.rotate(tmp_path, "context full")["ok"] is True
    assert backend.entered.wait(timeout=5)
    queued = manager_loop_service.send(tmp_path, "two", *send_route)
    assert queued["ok"] is True and queued["queued"] is True
    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    return backends, rotated


def test_a_message_queued_behind_a_rotation_is_delivered_to_the_successor(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends, rotated = _rotate_with_a_queued_send(monkeypatch, tmp_path)

    successor = _assert_successor_of(tmp_path, rotated)
    assert _user_texts(tmp_path, successor) == ["two"]
    assert "two" not in _user_texts(tmp_path, rotated)
    assert [backend.messages[-1] for backend in backends[1:]] == ["two"]
    assert (backends[-1].backend_id, backends[-1].model) == ("fake", "model-a")
    assert manager_loop_service.status(tmp_path)["last_turn"]["ok"] is True


def test_a_routed_message_queued_behind_a_rotation_is_delivered_to_the_successor(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends, rotated = _rotate_with_a_queued_send(monkeypatch, tmp_path, "fake", "model-a")

    successor = _assert_successor_of(tmp_path, rotated)
    assert _user_texts(tmp_path, successor) == ["two"]
    assert backends[-1].messages[-1] == "two"


def _assert_successor_of(tmp_path: Path, rotated: str) -> str:
    """The attached session continues ``rotated``: its session_start names it and its handoff."""

    successor = _session_id(tmp_path)
    assert successor != rotated
    start = _events(tmp_path, successor)[0]
    assert start["type"] == "session_start"
    assert start["payload"]["previous_session_id"] == rotated
    assert start["payload"]["handoff_ref"]
    return successor


def test_stop_while_a_first_send_pins_its_route_marks_the_session_it_opens(
    monkeypatch: Any, tmp_path: Path
) -> None:
    # A first send to a passive conversation opens a new pinned session while it binds:
    # the marker of a stop that lands then belongs there, not in the closed passive log.
    _install_fakes(monkeypatch)
    passive = manager_loop_service._entry_for(tmp_path).orchestrator.ensure()
    entered, gate = threading.Event(), threading.Event()

    def resolve(_repo: Any) -> tuple[str, str]:
        entered.set()
        assert gate.wait(timeout=10)
        return ("fake", "model-a")

    monkeypatch.setattr(manager_loop_service, "resolve_manager_route", resolve)
    first: dict[str, Any] = {}
    sender = threading.Thread(target=lambda: first.update(manager_loop_service.send(tmp_path, "one")))
    sender.start()
    assert entered.wait(timeout=5)
    assert manager_loop_service.send(tmp_path, "two", client_id="q-a").get("queued") is True
    assert manager_loop_service.stop(tmp_path)["dropped_queued"] == 1
    gate.set()
    sender.join(timeout=5)
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    opened = _session_id(tmp_path)
    assert first["session_id"] == opened != passive.session_id
    marks = [event for event in _events(tmp_path, opened) if event["type"] == "queue_dropped"]
    assert [event["payload"] for event in marks] == [{"count": 1, "client_ids": ["q-a"]}]
    assert not [e for e in _events(tmp_path, passive.session_id) if e["type"] == "queue_dropped"]
    assert "two" not in _user_texts(tmp_path, opened)


def test_stop_during_a_queued_turn_after_a_rotation_marks_the_successor(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    monkeypatch.setattr(manager_loop_service, "resolve_manager_route", lambda *_a, **_k: None)
    monkeypatch.setattr(
        manager_loop_service, "authorize_selected_route", lambda _repo, backend_id, model: (backend_id, model)
    )
    _gate_every_backend(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    rotated = _session_id(tmp_path)

    assert manager_loop_service.rotate(tmp_path, "context full")["ok"] is True
    assert backends[0].entered.wait(timeout=5)
    assert manager_loop_service.send(tmp_path, "two")["queued"] is True
    backends[0].gate.set()  # the handoff finishes; "two" opens the successor and holds there
    for _ in range(500):
        if len(backends) > 1 and backends[-1].entered.is_set():
            break
        threading.Event().wait(0.01)
    assert len(backends) > 1 and backends[-1].entered.is_set()
    assert backends[-1].messages == ["two"]
    assert manager_loop_service.send(tmp_path, "three", client_id="q-3")["queued"] is True

    assert manager_loop_service.stop(tmp_path)["dropped_queued"] == 1
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    successor = _session_id(tmp_path)
    assert successor != rotated
    marks = [event for event in _events(tmp_path, successor) if event["type"] == "queue_dropped"]
    assert [event["payload"] for event in marks] == [{"count": 1, "client_ids": ["q-3"]}]
    assert not [event for event in _events(tmp_path, rotated) if event["type"] == "queue_dropped"]
