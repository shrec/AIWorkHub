from __future__ import annotations

import base64
import hashlib
import json
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import callback_store  # noqa: E402
from aiworkhub import manager_loop as ml  # noqa: E402
from aiworkhub import manager_loop_backends  # noqa: E402
from aiworkhub import manager_loop_service  # noqa: E402
from aiworkhub import model_settings  # noqa: E402
from aiworkhub import server  # noqa: E402
from aiworkhub import workforce_catalog  # noqa: E402


class FakeManagerBackend:
    """A minimal scripted ManagerBackend: an optional gate holds a turn open."""

    def __init__(self, backend_id: str, model: str) -> None:
        self.backend_id = backend_id
        self.model = model
        self.briefs: list[str] = []
        self.messages: list[str] = []
        self.images_seen: list[tuple[str, ...]] = []
        self.closed = False
        self.gate: threading.Event | None = None
        self.entered = threading.Event()
        self.process_ended_early = False
        self.next_error: str | None = None

    def start(self, brief: str) -> str:
        self.briefs.append(brief)
        return f"{self.backend_id}:{self.model}:{len(self.briefs)}"

    def send(self, message: str) -> Iterator[dict[str, Any]]:
        self.messages.append(message)
        self.images_seen.append(tuple(getattr(self, "images", ())))
        self.entered.set()
        if self.gate is not None:
            assert self.gate.wait(timeout=10)
        if self.next_error is not None:
            error, self.next_error = self.next_error, None
            return iter([{"type": "error", "payload": {"source": "backend", "error": error}}])
        if self.process_ended_early:
            self.process_ended_early = False
            return iter([{"type": "error", "payload": {"source": "backend", "error": "worker_failed"}}])
        return iter([
            {"type": "assistant_text", "payload": {"text": f"ack: {message}"}},
            {"type": "turn_end", "payload": {}},
        ])

    def close(self) -> None:
        self.closed = True
        self.process_ended_early = True
        if self.gate is not None and not self.gate.is_set():
            self.gate.set()


class _FakeOrchestratorFactory:
    """Stands in for ``ManagerOrchestrator`` so tests never touch a real repo.

    ``for_repository`` mirrors what the real classmethod does in production
    (build a store, a brief builder, an orchestrator) but with the same
    fully-local fakes ``tests/test_manager_loop.py``'s own ``Harness`` uses,
    so ``manager_loop_service`` is exercised against a real
    ``ManagerOrchestrator``/``SessionStore`` without depending on
    ``repository_state`` or the real Context Graph writers.
    """

    @staticmethod
    def for_repository(
        repo: Any, backend_factory: Callable[[str, str], Any], **_options: Any
    ) -> ml.ManagerOrchestrator:
        root = Path(repo)
        store = ml.SessionStore(root / "manager_loop", f"repo:{root.name}")
        builder = ml.BriefBuilder(
            open_cards=lambda: "",
            state=lambda: {},
            context=lambda: "",
            rules=lambda: "",
            max_bytes=4096,
        )
        issued = {"n": 0}

        def new_id() -> str:
            issued["n"] += 1
            return f"mls-{issued['n']:032x}"

        return ml.ManagerOrchestrator(
            store,
            backend_factory=backend_factory,
            brief_builder=builder,
            event_writer=lambda **fields: {"ok": True},
            session_writer=lambda **fields: {"ok": True},
            new_id=new_id,
        )


def _install_fakes(monkeypatch: Any) -> list[FakeManagerBackend]:
    backends: list[FakeManagerBackend] = []

    def factory(repo: Any, **_options: Any) -> Callable[[str, str], FakeManagerBackend]:
        def build(backend_id: str, model: str) -> FakeManagerBackend:
            backend = FakeManagerBackend(backend_id, model)
            backends.append(backend)
            return backend

        return build

    def no_wake_source(**_kwargs: Any) -> tuple[Callable[[], Any], Callable[[str, str], bool]]:
        return (lambda: None, lambda batch_id, lease_id: True)

    monkeypatch.setattr(manager_loop_service, "ManagerOrchestrator", _FakeOrchestratorFactory)
    monkeypatch.setattr(manager_loop_service, "manager_backend_factory", factory)
    # Every start() now also launches a wake consumer; keep it off the real
    # callback outbox and fast so it never touches a database in a test.
    monkeypatch.setattr(manager_loop_service, "default_callback_source", no_wake_source)
    monkeypatch.setattr(manager_loop_service, "WAKE_IDLE_POLL_SECONDS", 0.05)
    monkeypatch.setattr(manager_loop_service, "WAKE_RETRY_POLL_SECONDS", 0.05)
    # OpenCode CLI seats are manager routes even when policy disables them.
    # Keep service tests off the live probe unless a case lists models itself.
    monkeypatch.setattr(manager_loop_service, "_opencode_discovered_models", lambda: [])
    return backends


def _run_turn(tmp_path: Path, text: str = "hello") -> dict[str, Any]:
    assert manager_loop_service.send(tmp_path, text)["ok"] is True
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    return manager_loop_service.status(tmp_path)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("Usage limit reached, resets 5am", "provider_limit"),
        ("Failed to authenticate. Please run /login", "provider_auth"),
    ],
)
def test_status_reports_provider_failure_after_a_failed_turn(
    monkeypatch: Any, tmp_path: Path, error: str, expected: str
) -> None:
    backends = _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    backends[-1].next_error = error

    status = _run_turn(tmp_path)

    assert status["last_turn"]["ok"] is False
    assert status["provider_failure"] == expected


def test_status_provider_failure_is_none_after_a_generic_failure(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    backends[-1].next_error = "worker_failed"

    status = _run_turn(tmp_path)

    assert status["last_turn"]["ok"] is False
    assert status["provider_failure"] is None


def test_status_provider_failure_clears_after_a_good_turn(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    assert manager_loop_service.status(tmp_path)["provider_failure"] is None, "no turn yet"
    backends[-1].next_error = "Usage limit reached"
    assert _run_turn(tmp_path)["provider_failure"] == "provider_limit"

    status = _run_turn(tmp_path, "again")

    assert status["last_turn"]["ok"] is True
    assert status["provider_failure"] is None


def test_send_runs_in_background_and_status_and_events_catch_up_once_finished(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    backend = backends[0]
    backend.gate = threading.Event()

    result = manager_loop_service.send(tmp_path, "hello")
    assert result["ok"] is True
    assert result["state"] == "running"
    assert result["turn"] == 1
    assert backend.entered.wait(timeout=5)

    mid_flight = manager_loop_service.status(tmp_path)
    assert mid_flight["running"] is True
    assert mid_flight["last_turn"] is None

    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    settled = manager_loop_service.status(tmp_path)
    assert settled["running"] is False
    assert settled["last_turn"] == {"turn": 1, "ok": True, "errors": [], "reply": "ack: hello"}

    events = manager_loop_service.events(tmp_path, result["session_id"])
    assert events["ok"] is True
    assert [event["type"] for event in events["events"]] == [
        "session_start", "user_message", "assistant_text", "turn_end",
    ]


def test_send_while_a_turn_is_running_is_queued_and_runs_next_on_the_same_session(
    monkeypatch: Any, tmp_path: Path
) -> None:
    # The owner's second message used to be refused with manager_turn_in_progress
    # and lost; callback turns run back to back, so the owner had no window at all.
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()

    first = manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)

    queued = manager_loop_service.send(tmp_path, "two", reasoning="High")
    assert queued == {"ok": True, "queued": True, "position": 1, "session_id": first["session_id"]}
    assert manager_loop_service.status(tmp_path)["send_queue"] == [
        {"text": "two", "backend_id": "", "model": "", "images": 0}
    ]
    # Everything that is not an owner send still refuses while the turn runs.
    assert manager_loop_service.rotate(tmp_path, "x") == {"ok": False, "error": "manager_turn_in_progress"}
    assert manager_loop_service.close(tmp_path) == {"ok": False, "error": "manager_turn_in_progress"}

    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert backend.messages == ["one", "two"]
    assert backend.reasoning_level == "high"
    settled = manager_loop_service.status(tmp_path)
    assert settled["running"] is False and settled["send_queue"] == []
    assert settled["last_turn"]["turn"] == 2 and settled["last_turn"]["ok"] is True
    kinds = [
        (event["turn"], event["type"])
        for event in manager_loop_service.events(tmp_path, first["session_id"])["events"]
    ]
    assert kinds[1:] == [
        (1, "user_message"), (1, "assistant_text"), (1, "turn_end"),
        (2, "user_message"), (2, "assistant_text"), (2, "turn_end"),
    ]


def test_the_owner_send_queue_is_bounded(monkeypatch: Any, tmp_path: Path) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()
    manager_loop_service.send(tmp_path, "running")
    assert backend.entered.wait(timeout=5)

    positions = [
        manager_loop_service.send(tmp_path, f"q{n}")["position"]
        for n in range(manager_loop_service.SEND_QUEUE_LIMIT)
    ]
    assert positions == list(range(1, manager_loop_service.SEND_QUEUE_LIMIT + 1))
    assert manager_loop_service.send(tmp_path, "overflow") == {
        "ok": False, "error": "manager_send_queue_full",
    }

    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=10) is True
    assert backend.messages == ["running", *[f"q{n}" for n in range(manager_loop_service.SEND_QUEUE_LIMIT)]]


def test_an_unrunnable_route_is_refused_at_once_even_while_a_turn_runs(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()
    manager_loop_service.send(tmp_path, "running")
    assert backend.entered.wait(timeout=5)
    monkeypatch.setattr(manager_loop_service, "authorize_selected_route", lambda *a: None)

    assert manager_loop_service.send(tmp_path, "later", "fake", "nope") == {
        "ok": False, "error": "manager_backend_unavailable:fake:nope",
    }
    assert manager_loop_service.status(tmp_path)["send_queue"] == []
    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert backend.messages == ["running"]


def test_a_queued_owner_message_runs_before_the_next_callback_wake(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()
    member = {"task_id": "T-1", "state": "review_ready"}
    next_wake_started: list[bool] = []

    def done(delivered: bool, errors: Any = ()) -> None:
        # The wake consumer starts its next member once a turn reports done;
        # the queued owner message already owns the lock by then, so the next
        # wake is queued behind it instead of refused.
        next_wake_started.append(
            manager_loop_service._wake_dispatch(
                tmp_path, {"task_id": "T-2", "state": "done"}, lambda _d, _e=(): None
            )
        )

    assert manager_loop_service._wake_dispatch(tmp_path, member, done) is True
    assert backend.entered.wait(timeout=5)
    queued = manager_loop_service.send(tmp_path, "owner says hi")
    assert queued["queued"] is True and queued["position"] == 1

    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert next_wake_started == [True]
    assert backend.messages == [
        "callback: T-1 -> review_ready",
        "owner says hi",
        "callback: T-2 -> done",
    ]


def test_a_queued_message_that_cannot_bind_its_route_is_that_turns_error_event(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    monkeypatch.setattr(
        manager_loop_service, "authorize_selected_route", lambda repo, backend_id, model: (backend_id, model)
    )
    session_id = manager_loop_service.start(tmp_path, "fake", "model-a")["session"]["session_id"]
    backend = backends[0]
    backend.gate = threading.Event()
    manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)
    orchestrator = manager_loop_service._entry_for(tmp_path).orchestrator

    def unbindable(backend_id: str, model: str) -> Any:
        raise ml.ManagerLoopError(f"manager_backend_unavailable:{backend_id}:{model}")

    monkeypatch.setattr(orchestrator, "continue_on_route", unbindable)
    assert manager_loop_service.send(tmp_path, "two", "fake", "model-b")["queued"] is True

    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert backend.messages == ["one"]
    errors = [
        event for event in manager_loop_service.events(tmp_path, session_id)["events"]
        if event["type"] == "error"
    ]
    assert len(errors) == 1 and errors[0]["turn"] == 2
    assert errors[0]["payload"]["source"] == "send_queue"
    assert errors[0]["payload"]["text"] == "two"
    assert "manager_backend_unavailable:fake:model-b" in errors[0]["payload"]["error"]
    last = manager_loop_service.status(tmp_path)["last_turn"]
    assert last["ok"] is False and "manager_backend_unavailable:fake:model-b" in last["errors"][0]
    assert manager_loop_service.status(tmp_path)["running"] is False


def test_stop_ends_the_running_turn_and_the_session_stays_usable(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()

    first = manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)

    result = manager_loop_service.stop(tmp_path)
    assert result == {"ok": True, "stopped": True, "armed": False, "dropped_queued": 0}
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert backend.closed is True

    settled = manager_loop_service.status(tmp_path)
    assert settled["running"] is False
    assert settled["last_turn"] == {
        "turn": 1,
        "ok": False,
        "errors": [{"source": "loop", "error": "turn_stopped"}],
        "reply": "",
    }
    events = manager_loop_service.events(tmp_path, first["session_id"])
    assert [event["type"] for event in events["events"]] == [
        "session_start", "user_message", "turn_stopped",
    ]

    second = manager_loop_service.send(tmp_path, "two")
    assert second["ok"] is True
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert backend.messages == ["one", "two"]


def test_stop_drops_and_counts_the_queued_sends(monkeypatch: Any, tmp_path: Path) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()

    manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)
    queued = manager_loop_service.send(tmp_path, "two")
    assert queued["queued"] is True

    result = manager_loop_service.stop(tmp_path)
    assert result == {"ok": True, "stopped": True, "armed": False, "dropped_queued": 1}
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert manager_loop_service.status(tmp_path)["send_queue"] == []
    assert backend.messages == ["one"]


def test_stop_pauses_the_running_turn_and_keeps_the_wake_consumer(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()
    entry = manager_loop_service._entry_for(tmp_path)

    manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)
    old_wake = entry.wake
    assert old_wake is not None

    assert manager_loop_service.stop(tmp_path)["ok"] is True
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    # Stop pauses the current turn only: the consumer that wakes this session stays.
    assert entry.suspended is False
    assert entry.wake is old_wake
    assert old_wake.status()["running"] is True

    second = manager_loop_service.send(tmp_path, "two")
    assert second["ok"] is True
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is True
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_stop_when_idle_is_a_no_op(monkeypatch: Any, tmp_path: Path) -> None:
    _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    entry = manager_loop_service._entry_for(tmp_path)
    wake_before = entry.wake

    result = manager_loop_service.stop(tmp_path)

    assert result == {"ok": True, "stopped": False, "armed": False, "dropped_queued": 0}
    assert entry.suspended is False
    assert entry.wake is wake_before
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_a_stopped_turn_is_not_a_delivered_turn() -> None:
    stopped = {"ok": False, "errors": [{"source": "loop", "error": "turn_stopped"}]}
    assert manager_loop_service._turn_delivered(stopped) is False
    assert manager_loop_service._turn_delivered(
        {"ok": False, "errors": [*stopped["errors"], {"source": "context_graph_event_write"}]}
    ) is False


def test_stop_drops_the_queued_sends_as_one_queue_dropped_event(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()

    first = manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)
    assert manager_loop_service.send(tmp_path, "two")["queued"] is True
    assert manager_loop_service.send(tmp_path, "three")["queued"] is True

    assert manager_loop_service.stop(tmp_path)["dropped_queued"] == 2
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    events = manager_loop_service.events(tmp_path, first["session_id"])["events"]
    dropped = [event for event in events if event["type"] == "queue_dropped"]
    assert len(dropped) == 1
    assert dropped[0]["payload"] == {"count": 2}
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))


def test_stop_with_nothing_queued_records_no_queue_dropped_event(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()

    first = manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)
    assert manager_loop_service.stop(tmp_path)["dropped_queued"] == 0
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    events = manager_loop_service.events(tmp_path, first["session_id"])["events"]
    assert "queue_dropped" not in [event["type"] for event in events]


def test_send_records_its_client_id_on_its_own_user_message(monkeypatch: Any, tmp_path: Path) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()

    first = manager_loop_service.send(tmp_path, "one", client_id="id-one")
    assert backend.entered.wait(timeout=5)
    assert manager_loop_service.send(tmp_path, "two", client_id="id_two")["queued"] is True
    assert manager_loop_service.send(tmp_path, "three")["queued"] is True
    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    events = manager_loop_service.events(tmp_path, first["session_id"])["events"]
    sent = [event for event in events if event["type"] == "user_message"]
    assert [(event["turn"], event["payload"]) for event in sent] == [
        (1, {"text": "one", "client_id": "id-one"}),
        (2, {"text": "two", "client_id": "id_two"}),
        (3, {"text": "three"}),
    ]


def test_send_drops_an_invalid_client_id_and_still_runs(monkeypatch: Any, tmp_path: Path) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    session_id = ""
    for index, bad in enumerate(["x" * 65, "has space", "semi;colon", 7, ["a"]]):
        result = manager_loop_service.send(tmp_path, f"m{index}", client_id=bad)  # type: ignore[arg-type]
        assert result["ok"] is True
        session_id = result["session_id"]
        assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    kept = manager_loop_service.send(tmp_path, "kept", client_id="y" * 64)
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    events = manager_loop_service.events(tmp_path, session_id)["events"]
    sent = [event["payload"] for event in events if event["type"] == "user_message"]
    assert backends[0].messages == ["m0", "m1", "m2", "m3", "m4", "kept"]
    assert all("client_id" not in payload for payload in sent[:5])
    assert sent[5] == {"text": "kept", "client_id": "y" * 64}
    assert kept["ok"] is True


def test_stop_records_the_dropped_sends_client_ids_in_queue_order(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()

    first = manager_loop_service.send(tmp_path, "one", client_id="run-1")
    assert backend.entered.wait(timeout=5)
    assert manager_loop_service.send(tmp_path, "two", client_id="q-a")["queued"] is True
    assert manager_loop_service.send(tmp_path, "three")["queued"] is True
    assert manager_loop_service.send(tmp_path, "four", client_id="q-c")["queued"] is True

    assert manager_loop_service.stop(tmp_path)["dropped_queued"] == 3
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    events = manager_loop_service.events(tmp_path, first["session_id"])["events"]
    dropped = [event for event in events if event["type"] == "queue_dropped"]
    assert len(dropped) == 1
    assert dropped[0]["payload"] == {"count": 3, "client_ids": ["q-a", "q-c"]}


def test_stop_without_client_ids_records_no_client_ids_key(monkeypatch: Any, tmp_path: Path) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()

    first = manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)
    assert manager_loop_service.send(tmp_path, "two")["queued"] is True
    assert manager_loop_service.stop(tmp_path)["dropped_queued"] == 1
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    events = manager_loop_service.events(tmp_path, first["session_id"])["events"]
    (dropped,) = [event for event in events if event["type"] == "queue_dropped"]
    assert dropped["payload"] == {"count": 1}


def test_a_stop_flag_left_by_a_stopped_turn_does_not_stop_the_next_turn(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()

    first = manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)
    assert manager_loop_service.stop(tmp_path)["stopped"] is True
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    # The next turn fails on its own: a leftover stop flag would relabel that failure
    # as turn_stopped, which a succeeding turn could never show.
    backend.gate = None
    backend.process_ended_early = True
    assert manager_loop_service.send(tmp_path, "two")["ok"] is True
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    last = manager_loop_service.status(tmp_path)["last_turn"]
    failure = {"source": "backend", "error": "worker_failed"}
    assert last["turn"] == 2 and last["ok"] is False and last["errors"] == [failure]
    types = [
        event["type"]
        for event in manager_loop_service.events(tmp_path, first["session_id"])["events"]
        if event["turn"] == 2
    ]
    assert "turn_stopped" not in types and types[-1] == "error"


def test_events_reports_the_log_bounds_and_whether_more_remain(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    first = manager_loop_service.send(tmp_path, "one")
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    session_id = first["session_id"]

    full = manager_loop_service.events(tmp_path, session_id)
    total = len(full["events"])
    assert total >= 3
    assert full["first_seq"] == 1 and full["last_seq"] == total
    assert full["has_more"] is False and full["session_not_found"] is False
    assert {"ok", "events", "partial"} <= set(full)

    page = manager_loop_service.events(tmp_path, session_id, after_seq=0, limit=2)
    assert [event["seq"] for event in page["events"]] == [1, 2]
    assert page["has_more"] is True and page["last_seq"] == total

    tail = manager_loop_service.events(tmp_path, session_id, after_seq=total)
    assert tail["events"] == [] and tail["has_more"] is False
    assert tail["first_seq"] == 1 and tail["last_seq"] == total


def test_events_flags_an_unknown_session_and_keeps_the_existing_keys(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")

    unknown = manager_loop_service.events(tmp_path, f"mls-{4242:032x}")

    assert unknown["ok"] is True
    assert unknown["events"] == [] and unknown["partial"] is None
    assert unknown["session_not_found"] is True
    assert unknown["first_seq"] == 0 and unknown["last_seq"] == 0
    assert unknown["has_more"] is False


def test_events_poll_sees_the_final_event_or_its_partial_never_neither(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    session_id = manager_loop_service.start(tmp_path, "fake", "model-a")["session"]["session_id"]
    orchestrator = manager_loop_service._entry_for(tmp_path).orchestrator
    session = orchestrator.session
    orchestrator._partial = {"session_id": session_id, "turn": 1, "text": "final"}
    original = orchestrator.store.events

    def writer_after_the_log_read(*args: Any, **kwargs: Any) -> Any:
        stale = original(*args, **kwargs)
        orchestrator._record(session, 1, "assistant_text", {"text": "final"})
        orchestrator._partial = None
        return stale

    monkeypatch.setattr(orchestrator.store, "events", writer_after_the_log_read)

    polled = manager_loop_service.events(tmp_path, session_id)

    in_log = any(event["type"] == "assistant_text" for event in polled["events"])
    in_partial = polled["partial"] is not None and polled["partial"]["text"] == "final"
    assert in_log or in_partial


def test_events_flags_a_gap_when_the_page_starts_after_unreturned_records(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    session_id = manager_loop_service.start(tmp_path, "fake", "model-a")["session"]["session_id"]
    manager_loop_service.send(tmp_path, "one")
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    store = manager_loop_service._entry_for(tmp_path).orchestrator.store

    whole = manager_loop_service.events(tmp_path, session_id)
    total = len(whole["events"])
    assert total >= 4 and whole["gap"] is False

    store.max_events = 2
    behind = manager_loop_service.events(tmp_path, session_id, after_seq=0)
    assert behind["first_seq"] == 1 and behind["last_seq"] == total
    assert [event["seq"] for event in behind["events"]] == [total - 1, total]
    assert behind["gap"] is True

    caught_up = manager_loop_service.events(tmp_path, session_id, after_seq=total - 2)
    assert [event["seq"] for event in caught_up["events"]] == [total - 1, total]
    assert caught_up["gap"] is False


def test_a_failing_queue_dropped_write_does_not_fail_the_stop(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()
    store = manager_loop_service._entry_for(tmp_path).orchestrator.store
    original = store.append_event

    def failing(session_id: str, event: dict[str, Any]) -> Any:
        if event["type"] == "queue_dropped":
            raise OSError("disk full")
        return original(session_id, event)

    monkeypatch.setattr(store, "append_event", failing)

    first = manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)
    assert manager_loop_service.send(tmp_path, "two")["queued"] is True

    result = manager_loop_service.stop(tmp_path)

    assert result["ok"] is True and result["dropped_queued"] == 1
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    types = [e["type"] for e in manager_loop_service.events(tmp_path, first["session_id"])["events"]]
    assert "queue_dropped" not in types and types[-1] == "turn_stopped"


def test_a_stop_after_the_exchange_finished_logs_queue_dropped_on_the_turn_that_ran(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    orchestrator = manager_loop_service._entry_for(tmp_path).orchestrator
    finished, hold = threading.Event(), threading.Event()
    real_send = orchestrator.send

    def send_then_hold(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = real_send(*args, **kwargs)
        finished.set()
        assert hold.wait(timeout=10)
        return result

    monkeypatch.setattr(orchestrator, "send", send_then_hold)

    first = manager_loop_service.send(tmp_path, "one")
    assert finished.wait(timeout=5)
    assert manager_loop_service.send(tmp_path, "two")["queued"] is True

    # The turn is over but still held by the dispatcher: the slot is free, so the stop
    # is armed rather than delivered.
    result = manager_loop_service.stop(tmp_path)
    hold.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    assert result == {"ok": True, "stopped": False, "armed": True, "dropped_queued": 1}
    events = manager_loop_service.events(tmp_path, first["session_id"])["events"]
    dropped = [event for event in events if event["type"] == "queue_dropped"]
    assert [(event["turn"], event["payload"]) for event in dropped] == [(1, {"count": 1})]


_PNG = b"\x89PNG\r\n\x1a\n" + b"pixels"
_GIF = b"GIF89a" + b"frames"
_WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 "


def _attached(*blobs: bytes) -> list[dict[str, str]]:
    return [
        {"name": f"shot{index}", "data": base64.b64encode(blob).decode("ascii")}
        for index, blob in enumerate(blobs)
    ]


def test_attached_images_are_stored_once_by_content_and_reach_the_backend_as_paths(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    session_id = manager_loop_service.start(tmp_path, "fake", "model-a")["session"]["session_id"]

    result = manager_loop_service.send(tmp_path, "see these", images=_attached(_PNG, _GIF, _PNG))
    assert result["ok"] is True
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    folder = tmp_path / "manager_loop" / "attachments"
    png = folder / f"{hashlib.sha256(_PNG).hexdigest()}.png"
    gif = folder / f"{hashlib.sha256(_GIF).hexdigest()}.gif"
    assert sorted(path.name for path in folder.iterdir()) == sorted([png.name, gif.name])
    assert png.read_bytes() == _PNG and gif.read_bytes() == _GIF
    assert backends[0].images_seen == [(str(png.resolve()), str(gif.resolve()), str(png.resolve()))]
    # The transcript says how many images the message carried, never their bytes.
    asked = [
        event["payload"] for event in manager_loop_service.events(tmp_path, session_id)["events"]
        if event["type"] == "user_message"
    ]
    assert asked == [{"text": "see these", "images": 3}]
    log = (tmp_path / "manager_loop" / "events" / f"{session_id}.jsonl").read_text(encoding="utf-8")
    assert base64.b64encode(_PNG).decode("ascii") not in log

    # A later message without images carries none of the earlier ones.
    manager_loop_service.send(tmp_path, "and now text only")
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert backends[0].images_seen[1] == ()


def test_a_queued_message_keeps_its_images_for_its_own_turn(monkeypatch: Any, tmp_path: Path) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()
    manager_loop_service.send(tmp_path, "running")
    assert backend.entered.wait(timeout=5)

    assert manager_loop_service.send(tmp_path, "look", images=_attached(_WEBP))["queued"] is True
    assert manager_loop_service.status(tmp_path)["send_queue"] == [
        {"text": "look", "backend_id": "", "model": "", "images": 1}
    ]
    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    webp = tmp_path / "manager_loop" / "attachments" / f"{hashlib.sha256(_WEBP).hexdigest()}.webp"
    assert backend.images_seen == [(), (str(webp.resolve()),)]


def test_attached_images_are_validated_before_anything_is_stored_or_run(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    monkeypatch.setattr(manager_loop_service, "MANAGER_IMAGE_MAX_BYTES", 16)
    send = manager_loop_service.send

    assert send(tmp_path, "five", images=_attached(*[_PNG] * 5)) == {
        "ok": False, "error": "manager_image_limit", "limit": 4,
    }
    assert send(tmp_path, "text", images=_attached(b"%PDF-1.7 not an image")) == {
        "ok": False, "error": "manager_image_invalid:0:size",
    }
    assert send(tmp_path, "text", images=_attached(_GIF, b"plain text")) == {
        "ok": False, "error": "manager_image_invalid:1:type",
    }
    assert send(tmp_path, "text", images=[{"name": "x", "data": "not base64!"}]) == {
        "ok": False, "error": "manager_image_invalid:0:encoding",
    }
    assert send(tmp_path, "text", images=["bare string"]) == {
        "ok": False, "error": "manager_image_invalid:0:encoding",
    }
    assert send(tmp_path, "  ", images=_attached(_PNG)) == {
        "ok": False, "error": "manager_image_needs_text",
    }
    assert not (tmp_path / "manager_loop" / "attachments").exists()
    assert backends[0].messages == []


def test_stored_attachments_keep_only_the_newest_files(monkeypatch: Any, tmp_path: Path) -> None:
    _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    monkeypatch.setattr(manager_loop_service, "MANAGER_IMAGE_KEEP", 2)
    for blob in (_PNG + b"1", _PNG + b"2", _PNG + b"3"):
        assert manager_loop_service.send(tmp_path, "one more", images=_attached(blob))["ok"] is True
        assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
        time.sleep(0.02)

    kept = sorted(path.name for path in (tmp_path / "manager_loop" / "attachments").iterdir())
    assert kept == sorted(f"{hashlib.sha256(_PNG + tail).hexdigest()}.png" for tail in (b"2", b"3"))


def test_the_send_tool_passes_attached_images_to_the_service(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr(
        server.core,
        "manager_bootstrap",
        lambda: {"role": "manager", "repo": str(tmp_path), "manager_route": {"thread_id": "t1"}},
    )
    monkeypatch.setenv("AIWORKHUB_ALLOW_LAUNCH", "1")
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    calls: list[tuple[Any, ...]] = []
    kwargs: list[dict[str, Any]] = []
    monkeypatch.setattr(
        manager_loop_service,
        "send",
        lambda *args, **kw: calls.append(args) or kwargs.append(kw) or {"ok": True},
    )

    images = _attached(_PNG)
    assert server.aiworkhub_manager_loop_send("look", images=images, client_id="echo-1") == {"ok": True}
    assert server.aiworkhub_manager_loop_send("plain") == {"ok": True}
    assert calls[0][1:] == ("look", None, None, None, images)
    assert calls[1][1:] == ("plain", None, None, None)
    assert kwargs == [{"client_id": "echo-1"}, {"client_id": ""}]


def test_events_after_seq_returns_only_newer_events_and_respects_limit(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    manager_loop_service.send(tmp_path, "one")
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    manager_loop_service.send(tmp_path, "two")
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    session_id = manager_loop_service.status(tmp_path)["session"]["session_id"]
    everything = manager_loop_service.events(tmp_path, session_id)["events"]
    all_seqs = [event["seq"] for event in everything]
    assert all_seqs == sorted(all_seqs)
    assert len(all_seqs) >= 4

    midpoint = all_seqs[2]
    newer = manager_loop_service.events(tmp_path, session_id, after_seq=midpoint)
    assert [event["seq"] for event in newer["events"]] == [s for s in all_seqs if s > midpoint]

    limited = manager_loop_service.events(tmp_path, session_id, after_seq=0, limit=2)
    assert [event["seq"] for event in limited["events"]] == all_seqs[:2]


def test_rotate_runs_in_the_background_and_the_next_start_sees_the_handoff(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    manager_loop_service.send(tmp_path, "hello")
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    result = manager_loop_service.rotate(tmp_path, "handing off")
    assert result["ok"] is True
    assert result["state"] == "running"
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    assert manager_loop_service.status(tmp_path)["session"] is None

    next_start = manager_loop_service.start(tmp_path, "fake", "model-b")
    assert next_start["ok"] is True
    assert len(backends) == 2
    assert "## handoff" in backends[1].briefs[0]
    assert "ack:" in backends[1].briefs[0]


def test_a_manager_loop_error_surfaces_as_ok_false_and_never_raises(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")

    result = manager_loop_service.events(tmp_path, "not a valid session id")
    assert result == {"ok": False, "error": "session_id_invalid"}


def test_one_orchestrator_per_repository_root(monkeypatch: Any, tmp_path: Path) -> None:
    _install_fakes(monkeypatch)
    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    repo_b = tmp_path / "repo_b"
    repo_b.mkdir()

    first = manager_loop_service.start(repo_a, "fake", "model-a")
    again = manager_loop_service.start(repo_a, "fake", "model-a")
    other = manager_loop_service.start(repo_b, "fake", "model-a")

    assert first["ok"] is True
    assert again == {"ok": False, "error": "manager_session_already_active"}
    assert other["ok"] is True


def test_a_non_manager_loop_error_during_a_turn_is_recorded_and_never_raises(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")

    def boom(message: str, **_: Any) -> Any:
        raise OSError("disk exploded")

    entry = manager_loop_service._entry_for(tmp_path)
    monkeypatch.setattr(entry.orchestrator, "send", boom)

    result = manager_loop_service.send(tmp_path, "hello")
    assert result["ok"] is True
    assert result["state"] == "running"

    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    settled = manager_loop_service.status(tmp_path)
    assert settled["running"] is False
    assert settled["last_turn"] == {
        "turn": 1, "ok": False, "errors": ["OSError: disk exploded"], "reply": "",
    }


def test_a_non_manager_loop_error_building_the_entry_surfaces_as_ok_false(
    monkeypatch: Any, tmp_path: Path
) -> None:
    class _BrokenOrchestratorFactory:
        @staticmethod
        def for_repository(repo: Any, backend_factory: Any, **_options: Any) -> Any:
            raise RuntimeError("repository inspection exploded")

    monkeypatch.setattr(manager_loop_service, "ManagerOrchestrator", _BrokenOrchestratorFactory)
    monkeypatch.setattr(
        manager_loop_service, "manager_backend_factory", lambda repo, **_o: (lambda b, m: None)
    )

    result = manager_loop_service.start(tmp_path, "fake", "model-a")

    assert result == {"ok": False, "error": "manager_loop_unavailable:RuntimeError"}


def _verified_manager(monkeypatch: Any, root: Path) -> list[str]:
    """A verified manager route and a service that records calls instead of
    spawning a CLI, so no gate test ever depends on -- or launches with --
    the ambient identity of the process running the suite."""

    monkeypatch.setattr(
        server.core,
        "manager_bootstrap",
        lambda: {"role": "manager", "repo": str(root), "manager_route": {"thread_id": "t1"}},
    )
    calls: list[str] = []
    for name in ("start", "send", "rotate"):
        monkeypatch.setattr(
            manager_loop_service, name, lambda *_a, _n=name, **_k: calls.append(_n) or {"ok": True}
        )
    return calls


def test_start_send_rotate_refuse_without_the_launch_gate(monkeypatch: Any, tmp_path: Path) -> None:
    calls = _verified_manager(monkeypatch, tmp_path)
    monkeypatch.delenv("AIWORKHUB_ALLOW_LAUNCH", raising=False)
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")

    refusal = {"ok": False, "error": "launch_gate_closed"}
    assert server.aiworkhub_manager_loop_start("claude_cli", "opus") == refusal
    assert server.aiworkhub_manager_loop_continue("mls-aaaa1111bbbb2222") == refusal
    assert server.aiworkhub_manager_loop_new() == refusal
    assert server.aiworkhub_manager_loop_send("hello") == refusal
    assert server.aiworkhub_manager_loop_rotate("handoff") == refusal
    assert calls == []


def test_start_send_rotate_refuse_without_the_write_gate(monkeypatch: Any, tmp_path: Path) -> None:
    calls = _verified_manager(monkeypatch, tmp_path)
    monkeypatch.setenv("AIWORKHUB_ALLOW_LAUNCH", "1")
    monkeypatch.delenv("AIWORKHUB_ALLOW_WRITES", raising=False)

    refusal = {"ok": False, "error": "write_gate_closed"}
    assert server.aiworkhub_manager_loop_start("claude_cli", "opus") == refusal
    assert server.aiworkhub_manager_loop_continue("mls-aaaa1111bbbb2222") == refusal
    assert server.aiworkhub_manager_loop_new() == refusal
    assert server.aiworkhub_manager_loop_send("hello") == refusal
    assert server.aiworkhub_manager_loop_rotate("handoff") == refusal
    assert calls == []


def test_start_send_rotate_proceed_past_the_gates_once_both_are_open(
    monkeypatch: Any, tmp_path: Path
) -> None:
    calls = _verified_manager(monkeypatch, tmp_path)
    monkeypatch.setenv("AIWORKHUB_ALLOW_LAUNCH", "1")
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")

    assert server.aiworkhub_manager_loop_start("claude_cli", "opus") == {"ok": True}
    assert server.aiworkhub_manager_loop_send("hello") == {"ok": True}
    assert server.aiworkhub_manager_loop_rotate("handoff") == {"ok": True}
    assert calls == ["start", "send", "rotate"]


def test_status_events_close_do_not_require_the_launch_or_write_gate(monkeypatch: Any) -> None:
    monkeypatch.delenv("AIWORKHUB_ALLOW_LAUNCH", raising=False)
    monkeypatch.delenv("AIWORKHUB_ALLOW_WRITES", raising=False)

    for result in (
        server.aiworkhub_manager_loop_status(),
        server.aiworkhub_manager_loop_events("mls-aaaa1111bbbb2222"),
        server.aiworkhub_manager_loop_close(),
    ):
        assert result.get("error") not in ("launch_gate_closed", "write_gate_closed")


NO_MANAGER_ROUTE = {
    "ok": False,
    "error": "no_manager_route_available",
    "hint": manager_loop_service.NO_MANAGER_ROUTE_HINT,
}


def _resolves(monkeypatch: Any, route: Any) -> list[Any]:
    """Stand in for ``resolve_manager_route``; returns every repository it was asked about."""

    asked: list[Any] = []

    def resolve(repo: Any) -> Any:
        asked.append(repo)
        if isinstance(route, Exception):
            raise route
        return route

    monkeypatch.setattr(manager_loop_service, "resolve_manager_route", resolve)
    return asked


def test_first_send_pins_the_resolved_route_and_starts_one_background_turn(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    asked = _resolves(monkeypatch, ("fake", "model-a"))
    orchestrator = manager_loop_service._entry_for(tmp_path).orchestrator
    passive = orchestrator.ensure()
    assert passive.passive and backends == []

    result = manager_loop_service.send(tmp_path, "hello")

    assert result["ok"] is True
    assert (result["state"], result["turn"]) == ("running", 1)
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert asked == [tmp_path]
    (backend,) = backends
    assert (backend.backend_id, backend.model, backend.messages) == ("fake", "model-a", ["hello"])
    settled = manager_loop_service.status(tmp_path)
    pinned = settled["session"]
    assert pinned["session_id"] == result["session_id"] != passive.session_id
    assert (pinned["backend_id"], pinned["model"]) == ("fake", "model-a")
    assert pinned["previous_session_id"] == passive.session_id
    assert {item.session_id: item.status for item in orchestrator.store.sessions()} == {
        passive.session_id: "closed",
        pinned["session_id"]: "active",
    }
    assert settled["last_turn"] == {"turn": 1, "ok": True, "errors": [], "reply": "ack: hello"}
    assert settled["wake"]["running"] is True
    events = manager_loop_service.events(tmp_path, pinned["session_id"])["events"]
    assert [event["type"] for event in events] == [
        "session_start", "user_message", "assistant_text", "turn_end",
    ]
    assert manager_loop_service.start(tmp_path, "fake", "model-b") == {
        "ok": False, "error": "manager_session_already_active",
    }
    assert len(backends) == 1
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_later_sends_reuse_the_pinned_route_without_resolving_again(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    asked = _resolves(monkeypatch, ("fake", "model-a"))
    manager_loop_service._entry_for(tmp_path).orchestrator.ensure()

    first = manager_loop_service.send(tmp_path, "one")
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    second = manager_loop_service.send(tmp_path, "two")
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    assert first["ok"] is True and second["ok"] is True
    assert second["session_id"] == first["session_id"]
    assert (first["turn"], second["turn"]) == (1, 2)
    assert asked == [tmp_path]
    (backend,) = backends
    assert backend.messages == ["one", "two"]
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_explicit_start_stays_authoritative_over_the_first_send_route(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    asked = _resolves(monkeypatch, ("fake", "auto-model"))
    manager_loop_service._entry_for(tmp_path).orchestrator.ensure()

    started = manager_loop_service.start(tmp_path, "fake", "explicit-model")
    result = manager_loop_service.send(tmp_path, "hello")
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    assert started["ok"] is True and result["ok"] is True
    assert result["session_id"] == started["session"]["session_id"]
    assert asked == []
    (backend,) = backends
    assert (backend.model, backend.messages) == ("explicit-model", ["hello"])
    assert manager_loop_service.status(tmp_path)["session"]["model"] == "explicit-model"
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_first_send_without_a_manager_route_is_one_stable_error_and_stays_passive(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    asked = _resolves(monkeypatch, None)
    entry = manager_loop_service._entry_for(tmp_path)
    passive = entry.orchestrator.ensure()
    sessions = entry.orchestrator.store.sessions()
    events = entry.orchestrator.store.events(passive.session_id)

    refusals = [manager_loop_service.send(tmp_path, "hello") for _ in range(2)]

    assert refusals == [NO_MANAGER_ROUTE, NO_MANAGER_ROUTE]
    assert asked == [tmp_path, tmp_path]
    assert backends == [] and entry.thread is None
    settled = manager_loop_service.status(tmp_path)
    assert settled["session"] == passive.to_json()
    assert (settled["running"], settled["last_turn"]) == (False, None)
    assert settled["wake"]["running"] is False
    assert entry.orchestrator.store.sessions() == sessions
    assert entry.orchestrator.store.events(passive.session_id) == events

    _resolves(monkeypatch, ("fake", "model-a"))
    recovered = manager_loop_service.send(tmp_path, "hello")
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert recovered["ok"] is True and len(backends) == 1
    pinned = manager_loop_service.status(tmp_path)["session"]
    assert pinned["previous_session_id"] == passive.session_id
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_a_route_resolution_failure_is_the_same_stable_refusal_with_its_reason(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    unreadable = model_settings.ModelSettingsError("model_settings_invalid_json:JSONDecodeError")
    _resolves(monkeypatch, unreadable)
    entry = manager_loop_service._entry_for(tmp_path)
    passive = entry.orchestrator.ensure()

    refusal = manager_loop_service.send(tmp_path, "hello")

    assert refusal == {
        **NO_MANAGER_ROUTE,
        "detail": "ModelSettingsError: model_settings_invalid_json:JSONDecodeError",
    }
    assert backends == [] and entry.orchestrator.session == passive
    assert manager_loop_service.status(tmp_path)["running"] is False


def test_a_failed_pin_is_returned_as_ok_false_and_releases_the_turn_lock(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    _resolves(monkeypatch, ("fake", "model-a"))
    entry = manager_loop_service._entry_for(tmp_path)
    entry.orchestrator.ensure()
    unavailable = "manager_backend_unavailable:fake:model-a"

    for failure, error in (
        (ml.ManagerLoopError(unavailable), unavailable),
        (OSError("disk exploded"), "manager_loop_unavailable:OSError"),
    ):

        def refuse(backend_id: str, model: str, _failure: Exception = failure) -> Any:
            raise _failure

        monkeypatch.setattr(entry.orchestrator, "start", refuse)
        assert manager_loop_service.send(tmp_path, "hello") == {"ok": False, "error": error}
        assert manager_loop_service.status(tmp_path)["running"] is False

    assert backends == [] and entry.thread is None


def test_a_blank_first_send_pins_no_route(monkeypatch: Any, tmp_path: Path) -> None:
    backends = _install_fakes(monkeypatch)
    asked = _resolves(monkeypatch, ("fake", "model-a"))
    orchestrator = manager_loop_service._entry_for(tmp_path).orchestrator
    passive = orchestrator.ensure()

    manager_loop_service.send(tmp_path, "   ")
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    assert asked == [] and backends == []
    assert orchestrator.session == passive and passive.passive


def test_first_send_with_no_conversation_ensures_and_pins_without_start(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    asked = _resolves(monkeypatch, ("fake", "model-a"))
    orchestrator = manager_loop_service._entry_for(tmp_path).orchestrator
    assert orchestrator.session is None

    result = manager_loop_service.send(tmp_path, "hello")

    assert result["ok"] is True and result["turn"] == 1
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert asked == [tmp_path]
    (backend,) = backends
    assert (backend.backend_id, backend.model, backend.messages) == ("fake", "model-a", ["hello"])
    pinned = manager_loop_service.status(tmp_path)["session"]
    assert pinned["session_id"] == result["session_id"]
    assert (pinned["backend_id"], pinned["model"]) == ("fake", "model-a")
    assert manager_loop_service.status(tmp_path)["last_turn"]["ok"] is True


def test_first_send_without_a_route_is_a_stable_refusal_and_stays_passive(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    _resolves(monkeypatch, None)
    orchestrator = manager_loop_service._entry_for(tmp_path).orchestrator

    refusal = manager_loop_service.send(tmp_path, "hello")

    assert refusal == NO_MANAGER_ROUTE
    assert backends == []
    assert manager_loop_service.status(tmp_path)["running"] is False
    session = orchestrator.session
    assert session is not None and session.passive


def test_ensure_attaches_one_passive_conversation_without_any_provider(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    asked = _resolves(monkeypatch, ("fake", "model-a"))

    first = manager_loop_service.ensure(tmp_path)
    second = manager_loop_service.ensure(tmp_path)

    assert first["ok"] is True and first["running"] is False
    assert first["session"]["session_id"] == second["session"]["session_id"]
    assert backends == [] and asked == []
    assert manager_loop_service.status(tmp_path)["running"] is False


def test_send_with_a_picker_route_binds_it_instead_of_the_default(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    asked = _resolves(monkeypatch, ("fake", "default-model"))
    monkeypatch.setattr(
        manager_loop_service,
        "authorize_selected_route",
        lambda repo, backend_id, model: (backend_id, model),
    )

    result = manager_loop_service.send(tmp_path, "hello", "fake", "picked-model")

    assert result["ok"] is True
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert asked == [], "the policy default must not resolve when a route is picked"
    (backend,) = backends
    assert (backend.backend_id, backend.model) == ("fake", "picked-model")
    pinned = manager_loop_service.status(tmp_path)["session"]
    assert (pinned["backend_id"], pinned["model"]) == ("fake", "picked-model")


def test_send_with_an_unrunnable_route_is_refused_before_any_spawn(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    monkeypatch.setattr(manager_loop_service, "authorize_selected_route", lambda *a: None)

    result = manager_loop_service.send(tmp_path, "hello", "fake", "nope")

    assert result == {"ok": False, "error": "manager_backend_unavailable:fake:nope"}
    assert backends == []
    assert manager_loop_service.status(tmp_path)["session"] is None


def test_send_with_half_a_route_is_refused_as_incomplete(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)

    assert manager_loop_service.send(tmp_path, "hello", "fake", None) == {
        "ok": False, "error": "manager_route_selection_incomplete",
    }
    assert backends == []


def _persist_passive(tmp_path: Path) -> ml.ManagerSession:
    """The repository's passive conversation, persisted by an earlier process under its own id."""

    earlier = _FakeOrchestratorFactory.for_repository(tmp_path, lambda backend_id, model: None)
    earlier._new_id = lambda: "mls-" + "2c" * 16
    passive = earlier.ensure()
    assert passive.passive
    return passive


def test_a_first_send_without_start_activates_the_persisted_passive_conversation(
    monkeypatch: Any, tmp_path: Path
) -> None:
    # NF-2026-00989: the picker route binds the repository's conversation by its own id;
    # it is not retired for a second session. A second send meanwhile used to be refused
    # with manager_turn_in_progress; the owner send queue now holds it and runs it on the
    # same conversation, so it still opens no second session.
    backends = _install_fakes(monkeypatch)
    monkeypatch.setattr(
        manager_loop_service, "authorize_selected_route", lambda repo, backend_id, model: (backend_id, model)
    )
    passive = _persist_passive(tmp_path)
    gate = threading.Event()
    started = FakeManagerBackend.start

    def gated_start(self: FakeManagerBackend, brief: str) -> str:
        self.gate = gate
        return started(self, brief)

    monkeypatch.setattr(FakeManagerBackend, "start", gated_start)

    result = manager_loop_service.send(tmp_path, "hello", "fake", "model-a")

    assert result["ok"] is True and result["session_id"] == passive.session_id
    (backend,) = backends
    assert backend.entered.wait(timeout=5)
    assert manager_loop_service.send(tmp_path, "again", "fake", "model-a") == {
        "ok": True, "queued": True, "position": 1, "session_id": passive.session_id,
    }
    gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert (backend.backend_id, backend.model, backend.messages) == ("fake", "model-a", ["hello", "again"])
    store = manager_loop_service._entry_for(tmp_path).orchestrator.store
    assert [(item.session_id, item.status) for item in store.sessions()] == [(passive.session_id, "active")]
    pinned = manager_loop_service.status(tmp_path)["session"]
    assert (pinned["session_id"], pinned["backend_id"], pinned["model"]) == (passive.session_id, "fake", "model-a")
    assert len(backends) == 1


def test_a_send_to_an_active_session_keeps_it_and_its_backend(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    monkeypatch.setattr(
        manager_loop_service, "authorize_selected_route", lambda repo, backend_id, model: (backend_id, model)
    )
    opened = manager_loop_service.start(tmp_path, "fake", "model-a")["session"]["session_id"]

    result = manager_loop_service.send(tmp_path, "hello", "fake", "model-a")

    assert result["ok"] is True and result["session_id"] == opened
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    (backend,) = backends
    assert backend.messages == ["hello"] and not backend.closed


def test_an_unavailable_route_leaves_the_persisted_passive_conversation_untouched(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    monkeypatch.setattr(manager_loop_service, "authorize_selected_route", lambda *a: None)
    passive = _persist_passive(tmp_path)

    result = manager_loop_service.send(tmp_path, "hello", "fake", "nope")

    assert result == {"ok": False, "error": "manager_backend_unavailable:fake:nope"}
    assert backends == []
    store = manager_loop_service._entry_for(tmp_path).orchestrator.store
    assert [(item.session_id, item.status, item.passive) for item in store.sessions()] == [
        (passive.session_id, "active", True)
    ]


def test_racing_first_sends_pin_one_route_and_queue_every_other_send(
    monkeypatch: Any, tmp_path: Path
) -> None:
    # NF-2026-00981: a send typed while the first send still pins its route used to be
    # refused (manager_turn_in_progress) and lost; it queues and runs after the winner.
    backends = _install_fakes(monkeypatch)
    orchestrator = manager_loop_service._entry_for(tmp_path).orchestrator
    passive = orchestrator.ensure()
    entered, gate = threading.Event(), threading.Event()
    asked: list[Any] = []

    def resolve(repo: Any) -> tuple[str, str]:
        asked.append(repo)
        entered.set()
        assert gate.wait(timeout=10)
        return ("fake", "model-a")

    monkeypatch.setattr(manager_loop_service, "resolve_manager_route", resolve)
    racers = 6
    starting_line = threading.Barrier(racers)
    outcomes: list[tuple[int, dict[str, Any]]] = []
    guard = threading.Lock()

    def race(number: int) -> None:
        starting_line.wait(timeout=10)
        outcome = manager_loop_service.send(tmp_path, f"message-{number}")
        with guard:
            outcomes.append((number, outcome))

    threads = [threading.Thread(target=race, args=(n,), daemon=True) for n in range(racers)]
    for thread in threads:
        thread.start()
    try:
        assert entered.wait(timeout=10)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with guard:
                if len(outcomes) == racers - 1:
                    break
            time.sleep(0.01)
        with guard:
            waiting = [outcome for _, outcome in outcomes]
        assert len(waiting) == racers - 1
        assert all(outcome["ok"] is True and outcome["queued"] is True for outcome in waiting)
        assert sorted(outcome["position"] for outcome in waiting) == list(range(1, racers))
        # Only a send queues: every other call is still refused while the turn binds.
        assert manager_loop_service.start(tmp_path, "fake", "model-b") == {
            "ok": False, "error": "manager_turn_in_progress",
        }
        assert len(asked) == 1
    finally:
        gate.set()
        for thread in threads:
            thread.join(timeout=10)

    assert not any(thread.is_alive() for thread in threads)
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    ((winner_number, winner),) = [(n, outcome) for n, outcome in outcomes if not outcome.get("queued")]
    assert len(outcomes) == racers and len(asked) == 1
    assert (winner["state"], winner["turn"]) == ("running", 1)
    queue_order = [n for n, outcome in sorted(
        ((n, outcome) for n, outcome in outcomes if outcome.get("queued")),
        key=lambda item: item[1]["position"],
    )]
    (backend,) = backends
    assert backend.messages == [f"message-{n}" for n in [winner_number, *queue_order]]
    assert {item.session_id: item.status for item in orchestrator.store.sessions()} == {
        passive.session_id: "closed",
        winner["session_id"]: "active",
    }
    assert manager_loop_service.status(tmp_path)["session"]["session_id"] == winner["session_id"]
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_status_lists_saved_sessions_and_continue_attaches_one(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    first = manager_loop_service.ensure(tmp_path)
    assert first["ok"] is True
    first_id = first["session"]["session_id"]
    entry = manager_loop_service._entry_for(tmp_path)
    second = ml.ManagerSession(
        session_id="saved-session-02",
        repo_id=entry.orchestrator.store.repo_id,
        backend_id="",
        model="",
        status="closed",
        created_at="2026-09-26T00:00:00+00:00",
        closed_at="2026-09-26T00:01:00+00:00",
    )
    entry.orchestrator.store.save(second)

    listed = manager_loop_service.status(tmp_path)
    assert listed["ok"] is True
    assert {row["session_id"] for row in listed["sessions"]} >= {first_id, "saved-session-02"}

    continued = manager_loop_service.continue_session(tmp_path, "saved-session-02")
    assert continued["ok"] is True
    assert continued["session"]["session_id"] == "saved-session-02"
    assert continued["session"]["status"] == "active"
    assert manager_loop_service.status(tmp_path)["session"]["session_id"] == "saved-session-02"

    fresh = manager_loop_service.begin_new(tmp_path)
    assert fresh["ok"] is True
    assert fresh["session"]["session_id"] not in {first_id, "saved-session-02"}
    assert manager_loop_service.continue_session(tmp_path, "missing-session-01") == {
        "ok": False,
        "error": "session_not_found",
    }


def _catalog_row(adapter_id: str, model: str, **fields: Any) -> dict[str, Any]:
    return {
        "worker_id": f"{adapter_id}-{model}",
        "adapter_id": adapter_id,
        "model": model,
        "provider": "vendor-x",
        "enabled": True,
        "manager": True,
        "quality_ceiling": 0.5,
        **fields,
    }


def _route(rows: list[dict[str, Any]], **policy: Any) -> tuple[str, str] | None:
    state = {"providers": {}, "adapters": {}, "models": {}, **policy}
    return manager_loop_service.resolve_manager_route(
        "repo", load_catalog=lambda _repo: {"workers": rows}, load_policy=lambda _repo: state
    )


def test_route_resolution_offers_only_enabled_manager_capable_supported_rows() -> None:
    first, second = manager_loop_backends.MANAGER_BACKEND_IDS[:2]
    rows = [
        _catalog_row(first, "worker-only", manager=False, quality_ceiling=1.0),
        _catalog_row(first, "switched-off", enabled=False, quality_ceiling=1.0),
        _catalog_row("editor_only_adapter", "no-cli-backend", quality_ceiling=1.0),
        _catalog_row(second, "eligible", quality_ceiling=0.1),
    ]

    assert _route(rows) == (second, "eligible")
    assert _route(rows[:3]) is None
    assert _route([]) is None


def test_route_resolution_honors_the_repository_model_policy() -> None:
    first, second = manager_loop_backends.MANAGER_BACKEND_IDS[:2]
    rows = [
        _catalog_row(first, "best", quality_ceiling=0.9),
        _catalog_row(second, "next", quality_ceiling=0.5),
    ]

    assert _route(rows) == (first, "best")
    assert _route(rows, providers={"vendor-x": False}) is None
    assert _route(rows, adapters={"vendor-x": {first: False}}) == (second, "next")
    assert _route(rows, models={"vendor-x": {first: {"best": False}}}) == (second, "next")
    assert _route(rows, models={"vendor-x": {second: {"next": False}}}) == (first, "best")


def test_route_resolution_prefers_quality_and_keeps_catalog_order_on_ties() -> None:
    first, second = manager_loop_backends.MANAGER_BACKEND_IDS[:2]
    rows = [
        _catalog_row(first, "modest", quality_ceiling=0.6),
        _catalog_row(second, "tied-early", quality_ceiling=0.9),
        _catalog_row(first, "tied-late", quality_ceiling=0.9),
    ]

    assert _route(rows) == (second, "tied-early")
    assert _route(list(reversed(rows))) == (first, "tied-late")


def test_route_resolution_defaults_are_the_existing_catalog_and_policy_loaders() -> None:
    defaults = manager_loop_service.resolve_manager_route.__kwdefaults__

    assert defaults["load_catalog"] is workforce_catalog.load_catalog
    assert defaults["load_policy"] is model_settings.load


def _offered_rows(root: Path) -> list[dict[str, Any]]:
    return [
        worker
        for worker in workforce_catalog.load_catalog(root)["workers"]
        if worker["manager"]
        and worker["enabled"]
        and worker["adapter_id"] in manager_loop_backends.MANAGER_BACKEND_IDS
    ]


def _policy_owner(worker: dict[str, Any]) -> str:
    return workforce_catalog.policy_route_identity(worker["provider"], worker["adapter_id"])[0]


def _write_model_policy(root: Path, **policy: Any) -> None:
    path = model_settings.settings_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {"schema_id": model_settings.SCHEMA_ID, "revision": 1, **policy}
    path.write_text(json.dumps(document), encoding="utf-8")


def test_default_route_resolution_reads_the_repository_catalog_and_policy(tmp_path: Path) -> None:
    offered = _offered_rows(tmp_path)
    assert offered
    routes = {(worker["adapter_id"], worker["model"]) for worker in offered}
    assert manager_loop_service.resolve_manager_route(tmp_path) in routes

    owners = sorted({_policy_owner(worker) for worker in offered})
    _write_model_policy(tmp_path, providers={owner: False for owner in owners})
    assert manager_loop_service.resolve_manager_route(tmp_path) is None

    _write_model_policy(tmp_path, providers={owner: False for owner in owners[1:]})
    kept = {
        (worker["adapter_id"], worker["model"])
        for worker in offered
        if _policy_owner(worker) == owners[0]
    }
    assert manager_loop_service.resolve_manager_route(tmp_path) in kept


def test_first_send_through_the_default_resolver_pins_only_a_policy_authorized_route(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    entry = manager_loop_service._entry_for(tmp_path)
    passive = entry.orchestrator.ensure()
    owners = {_policy_owner(worker) for worker in _offered_rows(tmp_path)}
    _write_model_policy(tmp_path, providers={owner: False for owner in owners})

    assert manager_loop_service.send(tmp_path, "hello") == NO_MANAGER_ROUTE
    assert backends == [] and entry.orchestrator.session == passive

    model_settings.settings_path(tmp_path).unlink()
    expected = manager_loop_service.resolve_manager_route(tmp_path)
    assert expected is not None
    result = manager_loop_service.send(tmp_path, "hello")
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    assert result["ok"] is True
    (backend,) = backends
    assert (backend.backend_id, backend.model) == expected
    assert backend.backend_id in manager_loop_backends.MANAGER_BACKEND_IDS
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_cli_discovery_does_not_reauthorize_a_policy_disabled_catalog_route(
    monkeypatch: Any,
) -> None:
    backend = manager_loop_backends.MANAGER_BACKEND_IDS[0]
    declared = "catalog-declared"
    absent = "cli-only"
    monkeypatch.setattr(manager_loop_service, "cli_discovers_model", lambda *_args: True)
    rows = [_catalog_row(backend, declared, provider="vendor-x")]
    policy = {"providers": {"vendor-x": False}, "adapters": {}, "models": {}}

    def load_catalog(_repo: Any) -> dict[str, Any]:
        return {"workers": rows}

    def load_policy(_repo: Any) -> dict[str, Any]:
        return policy

    assert (
        manager_loop_service.authorize_selected_route(
            "repo", backend, declared, load_catalog=load_catalog, load_policy=load_policy
        )
        is None
    )
    assert manager_loop_service.authorize_selected_route(
        "repo", backend, absent, load_catalog=load_catalog, load_policy=load_policy
    ) == (backend, absent)

    owner = model_settings.policy_identity_for_adapter(backend)[0]
    blocked = {"providers": {owner: False}, "adapters": {}, "models": {}}
    assert (
        manager_loop_service.authorize_selected_route(
            "repo",
            backend,
            absent,
            load_catalog=load_catalog,
            load_policy=lambda _repo: blocked,
        )
        is None
    )


def test_every_cli_listed_opencode_model_is_a_manager_seat_even_when_policy_disables_it(
    monkeypatch: Any,
) -> None:
    listed = "xai/grok-4.7"
    paid = "openai/gpt-4o"
    monkeypatch.setattr(
        manager_loop_service, "_opencode_discovered_models", lambda: [listed, paid]
    )
    rows = [
        {
            "worker_id": "claude-opus-5",
            "adapter_id": "claude_cli",
            "model": "opus",
            "provider": "anthropic",
            "enabled": True,
            "manager": True,
            "quality_ceiling": 1.0,
        }
    ]
    policy = {
        "providers": {"opencode": False, "xai": False, "openai": False},
        "adapters": {},
        "models": {},
    }

    def load_catalog(_repo: Any) -> dict[str, Any]:
        return {"workers": rows}

    def load_policy(_repo: Any) -> dict[str, Any]:
        return policy

    assert manager_loop_service.authorize_selected_route(
        "repo", "opencode_cli", listed, load_catalog=load_catalog, load_policy=load_policy
    ) == ("opencode_cli", listed)
    assert manager_loop_service.authorize_selected_route(
        "repo", "opencode_cli", paid, load_catalog=load_catalog, load_policy=load_policy
    ) == ("opencode_cli", paid)
    assert manager_loop_service.authorize_selected_route(
        "repo", "opencode_cli", "not-listed", load_catalog=load_catalog, load_policy=load_policy
    ) is None
    assert manager_loop_service.resolve_manager_route(
        "repo", load_catalog=load_catalog, load_policy=load_policy
    ) == ("claude_cli", "opus")


def test_non_numeric_wake_cap_returns_unavailable_and_leaves_the_turn_lock_unlocked(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    entry = manager_loop_service._entry_for(tmp_path)

    for bad, name in (("not-a-number", "ValueError"), (None, "TypeError")):
        result = manager_loop_service.start(tmp_path, "fake", "model-a", wake_cap_per_hour=bad)
        assert result == {"ok": False, "error": f"manager_loop_unavailable:{name}"}
        assert entry.turn_lock.locked() is False

    recovered = manager_loop_service.start(tmp_path, "fake", "model-a", wake_cap_per_hour=3)
    assert recovered["ok"] is True
    assert entry.turn_lock.locked() is False
    assert entry.wake_cap_per_hour == 3
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def _seat_record(
    entry: Any,
    session_id: str,
    *,
    backend_id: str = "fake",
    model: str = "model-a",
    hours_idle: float = 0,
) -> ml.ManagerSession:
    """Save one active conversation as the selected one, last touched ``hours_idle`` hours ago."""

    touched = (datetime.now(timezone.utc) - timedelta(hours=hours_idle)).isoformat()
    session = ml.ManagerSession(
        session_id=session_id,
        repo_id=entry.orchestrator.store.repo_id,
        backend_id=backend_id,
        model=model,
        status="active",
        created_at=touched,
    )
    entry.orchestrator.store.save(session)
    entry.orchestrator.store.write_selection(session_id)
    entry.orchestrator.store.append_event(
        session_id, {"at": touched, "turn": 0, "type": "session_start", "payload": {}}
    )
    return session


def _watching_wake_source(monkeypatch: Any) -> list[dict[str, Any]]:
    """Record each ``default_callback_source`` call's keyword arguments; claim nothing."""

    sources: list[dict[str, Any]] = []

    def watching_source(**kwargs: Any) -> tuple[Callable[[], Any], Callable[[str, str], bool]]:
        sources.append(kwargs)
        return (lambda: None, lambda batch_id, lease_id: True)

    monkeypatch.setattr(manager_loop_service, "default_callback_source", watching_source)
    return sources


def test_restore_does_not_renew_the_seat_lease_of_a_bound_session_idle_past_it(
    monkeypatch: Any, tmp_path: Path
) -> None:
    # NF-2026-01914: restore fires on every panel open and never renews the seat lease.
    # The restored bound session still gets its wake consumer, which claims the cards
    # stamped with it but, past the lease, rebinds nothing else onto it.
    _install_fakes(monkeypatch)
    sources = _watching_wake_source(monkeypatch)
    entry = manager_loop_service._entry_for(tmp_path)
    stale = _seat_record(entry, "mls-" + "0a" * 16, hours_idle=13)

    restored = manager_loop_service.restore(tmp_path)

    assert restored["ok"] is True
    assert restored["session"]["session_id"] == stale.session_id
    assert restored["session"]["updated_at"] == stale.updated_at
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is True
    (source,) = sources
    assert source["session_id"]() == stale.session_id
    assert source["holds_seat"]() is False
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_restore_starts_no_wake_consumer_for_a_passive_conversation(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    entry = manager_loop_service._entry_for(tmp_path)
    passive = _seat_record(entry, "mls-" + "0b" * 16, backend_id="", model="")

    restored = manager_loop_service.restore(tmp_path)

    assert restored["ok"] is True
    assert restored["session"]["session_id"] == passive.session_id
    assert entry.wake is None
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is False
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_restore_and_ensure_arm_the_wake_consumer_of_a_bound_selected_session(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    entry = manager_loop_service._entry_for(tmp_path)
    fresh = _seat_record(entry, "mls-" + "0c" * 16)

    restored = manager_loop_service.restore(tmp_path)

    assert restored["ok"] is True
    assert restored["session"]["session_id"] == fresh.session_id
    consumer = entry.wake
    assert consumer is not None
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is True

    assert manager_loop_service.ensure(tmp_path)["ok"] is True
    attached = manager_loop_service.continue_session(tmp_path, fresh.session_id)

    assert attached["ok"] is True
    assert entry.wake is consumer
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is True
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_ensure_arms_the_wake_consumer_of_a_bound_selected_session(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    entry = manager_loop_service._entry_for(tmp_path)
    stale = _seat_record(entry, "mls-" + "0f" * 16, hours_idle=13)

    ensured = manager_loop_service.ensure(tmp_path)

    assert ensured["ok"] is True
    assert ensured["session"]["session_id"] == stale.session_id
    assert entry.wake is not None
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is True
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_a_session_created_long_ago_but_used_within_the_lease_keeps_its_wake_consumer(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    entry = manager_loop_service._entry_for(tmp_path)
    session = _seat_record(entry, "mls-" + "0d" * 16, hours_idle=72)
    entry.orchestrator.store.append_event(
        session.session_id,
        {
            "at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
            "turn": 1,
            "type": "user_message",
            "payload": {},
        },
    )

    assert manager_loop_service.continue_session(tmp_path, session.session_id)["ok"] is True

    assert manager_loop_service.status(tmp_path)["wake"]["running"] is True
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_no_session_means_no_wake_consumer_even_when_asked_for_one(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    entry = manager_loop_service._entry_for(tmp_path)
    assert entry.orchestrator.session is None

    manager_loop_service._ensure_wake_started(entry, tmp_path)

    assert entry.wake is None


def test_the_wake_claim_asks_the_shared_seat_predicate_before_rebinding_for_others(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    sources = _watching_wake_source(monkeypatch)
    asked: list[Any] = []

    def refuse(record: Any, **_kwargs: Any) -> bool:
        asked.append(record)
        return False

    monkeypatch.setattr(callback_store, "manager_chat_record_holds_seat", refuse)

    started = manager_loop_service.start(tmp_path, "fake", "model-a")

    assert started["ok"] is True
    # A bound session gets its consumer whatever the seat says; the seat only
    # decides whether its claim may rebind other sessions' pending rows.
    assert manager_loop_service._entry_for(tmp_path).wake is not None
    (source,) = sources
    assert source["session_id"]() == started["session"]["session_id"]
    assert source["holds_seat"]() is False
    assert [record["session_id"] for record in asked] == [started["session"]["session_id"]]
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_a_route_send_to_a_session_idle_past_the_lease_starts_its_wake_once_the_turn_is_logged(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    monkeypatch.setattr(
        manager_loop_service,
        "authorize_selected_route",
        lambda repo, backend_id, model: (backend_id, model),
    )
    entry = manager_loop_service._entry_for(tmp_path)
    idle = _seat_record(entry, "mls-" + "0e" * 16, backend_id="", model="", hours_idle=72)
    assert entry.orchestrator.ensure().session_id == idle.session_id
    assert entry.wake is None

    result = manager_loop_service.send(tmp_path, "hello", "fake", "model-a")

    assert result["ok"] is True
    assert result["session_id"] == idle.session_id
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    (backend,) = backends
    assert backend.messages == ["hello"]
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is True
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_a_same_route_send_to_a_bound_session_idle_past_the_lease_starts_its_wake(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    monkeypatch.setattr(
        manager_loop_service,
        "authorize_selected_route",
        lambda repo, backend_id, model: (backend_id, model),
    )
    entry = manager_loop_service._entry_for(tmp_path)
    stale = _seat_record(entry, "mls-" + "1a" * 16, hours_idle=13)
    assert entry.orchestrator.restore_latest().session_id == stale.session_id
    assert entry.wake is None

    result = manager_loop_service.send(tmp_path, "hello", "fake", "model-a")

    assert result["ok"] is True
    assert result["session_id"] == stale.session_id
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    (backend,) = backends
    assert backend.messages == ["hello"]
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is True
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_a_routeless_send_to_a_bound_session_idle_past_the_lease_starts_its_wake(
    monkeypatch: Any, tmp_path: Path
) -> None:
    backends = _install_fakes(monkeypatch)
    entry = manager_loop_service._entry_for(tmp_path)
    stale = _seat_record(entry, "mls-" + "1b" * 16, hours_idle=13)
    assert entry.orchestrator.restore_latest().session_id == stale.session_id
    # A turn needs a live backend and restore is provider-free: bind the session's own
    # route on the orchestrator directly, which arms no wake consumer.
    assert entry.orchestrator.continue_on_route("fake", "model-a").session_id == stale.session_id
    assert entry.wake is None

    result = manager_loop_service.send(tmp_path, "hello")

    assert result["ok"] is True
    assert result["session_id"] == stale.session_id
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    (backend,) = backends
    assert backend.messages == ["hello"]
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is True
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_continue_session_starts_the_wake_for_a_bound_session_after_a_stale_restore(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    entry = manager_loop_service._entry_for(tmp_path)
    stale = _seat_record(entry, "mls-" + "1c" * 16, hours_idle=13)
    # Neither the orchestrator-level restore nor manager_loop_service.restore arms a
    # wake consumer; only an owner action like continue_session does.
    assert entry.orchestrator.restore_latest().session_id == stale.session_id
    assert entry.wake is None
    fresh = _seat_record(entry, "mls-" + "1d" * 16)

    attached = manager_loop_service.continue_session(tmp_path, fresh.session_id)

    assert attached["ok"] is True
    assert attached["session"]["session_id"] == fresh.session_id
    assert entry.wake is not None
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is True
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_continue_session_renews_the_seat_lease_of_a_session_idle_past_it(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    entry = manager_loop_service._entry_for(tmp_path)
    stale = _seat_record(entry, "mls-" + "1e" * 16, hours_idle=13)

    attached = manager_loop_service.continue_session(tmp_path, stale.session_id)

    assert attached["ok"] is True
    assert attached["session"]["session_id"] == stale.session_id
    assert attached["session"]["updated_at"]
    assert entry.wake is not None
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is True
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_continue_session_with_a_picked_route_pins_it_and_takes_the_seat(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    monkeypatch.setattr(
        manager_loop_service,
        "authorize_selected_route",
        lambda repo, backend_id, model: (backend_id, model),
    )
    entry = manager_loop_service._entry_for(tmp_path)
    idle = _seat_record(entry, "mls-" + "1f" * 16, backend_id="", model="", hours_idle=13)

    attached = manager_loop_service.continue_session(tmp_path, idle.session_id, "fake", "model-b")

    assert attached["ok"] is True
    assert (attached["session"]["backend_id"], attached["session"]["model"]) == ("fake", "model-b")
    (saved,) = entry.orchestrator.store.sessions()
    assert (saved.backend_id, saved.model) == ("fake", "model-b")
    assert saved.updated_at
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is True
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_continue_session_refuses_a_picked_route_that_is_not_authorized(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    monkeypatch.setattr(manager_loop_service, "authorize_selected_route", lambda *_args: None)
    entry = manager_loop_service._entry_for(tmp_path)
    idle = _seat_record(entry, "mls-" + "2b" * 16, backend_id="", model="", hours_idle=13)

    refused = manager_loop_service.continue_session(tmp_path, idle.session_id, "fake", "model-b")

    assert refused == {"ok": False, "error": "manager_backend_unavailable:fake:model-b"}
    (saved,) = entry.orchestrator.store.sessions()
    assert (saved.backend_id, saved.model, saved.updated_at) == ("", "", "")
    assert entry.wake is None


def test_continue_session_refuses_half_a_route(monkeypatch: Any, tmp_path: Path) -> None:
    _install_fakes(monkeypatch)
    entry = manager_loop_service._entry_for(tmp_path)
    idle = _seat_record(entry, "mls-" + "2c" * 16, backend_id="", model="")

    refused = manager_loop_service.continue_session(tmp_path, idle.session_id, "fake", "")

    assert refused == {"ok": False, "error": "manager_route_selection_incomplete"}


def test_ensure_attaches_a_saved_session_without_renewing_its_seat_lease(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    entry = manager_loop_service._entry_for(tmp_path)
    stale = _seat_record(entry, "mls-" + "2d" * 16, hours_idle=13)

    assert entry.orchestrator.ensure().session_id == stale.session_id

    (saved,) = entry.orchestrator.store.sessions()
    assert saved.updated_at == ""


def _running_wake(entry: Any) -> Any:
    """The consumer ``start`` armed for a seated session, once it is confirmed running."""

    consumer = entry.wake
    assert consumer is not None
    assert consumer.status()["running"] is True
    return consumer


def test_begin_new_stops_the_running_wake_consumer_for_the_passive_conversation_it_opens(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    started = manager_loop_service.start(tmp_path, "fake", "model-a")
    assert started["ok"] is True
    entry = manager_loop_service._entry_for(tmp_path)
    consumer = _running_wake(entry)

    fresh = manager_loop_service.begin_new(tmp_path)

    assert fresh["ok"] is True
    assert fresh["session"]["session_id"] != started["session"]["session_id"]
    assert (fresh["session"]["backend_id"], fresh["session"]["model"]) == ("", "")
    assert entry.wake is None
    assert consumer.status()["running"] is False
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is False
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_continue_session_onto_a_passive_conversation_stops_the_running_wake_consumer(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    entry = manager_loop_service._entry_for(tmp_path)
    consumer = _running_wake(entry)
    passive = _seat_record(entry, "mls-" + "2a" * 16, backend_id="", model="")

    attached = manager_loop_service.continue_session(tmp_path, passive.session_id)

    assert attached["ok"] is True
    assert attached["session"]["session_id"] == passive.session_id
    assert entry.wake is None
    assert consumer.status()["running"] is False
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is False
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_continue_session_onto_a_fresh_bound_session_keeps_the_running_wake_consumer(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    entry = manager_loop_service._entry_for(tmp_path)
    consumer = _running_wake(entry)
    fresh = _seat_record(entry, "mls-" + "2b" * 16)

    attached = manager_loop_service.continue_session(tmp_path, fresh.session_id)

    assert attached["ok"] is True
    assert attached["session"]["session_id"] == fresh.session_id
    assert entry.wake is consumer
    assert consumer.status()["running"] is True
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_discarding_the_loaded_session_stops_the_running_wake_consumer(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    started = manager_loop_service.start(tmp_path, "fake", "model-a")
    assert started["ok"] is True
    entry = manager_loop_service._entry_for(tmp_path)
    consumer = _running_wake(entry)

    discarded = manager_loop_service.discard_session(tmp_path, started["session"]["session_id"])

    assert discarded == {"ok": True, "session": None}
    assert entry.wake is None
    assert consumer.status()["running"] is False
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_a_running_wake_consumer_survives_the_seat_lease_and_stops_once_the_session_is_unbound(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    entry = manager_loop_service._entry_for(tmp_path)
    consumer = _running_wake(entry)
    monkeypatch.setattr(
        callback_store, "manager_chat_record_holds_seat", lambda record, **_kwargs: False
    )

    manager_loop_service._ensure_wake_started(entry, tmp_path)

    assert entry.wake is consumer
    assert consumer.status()["running"] is True

    monkeypatch.setattr(callback_store, "manager_chat_record_bound", lambda record: False)
    manager_loop_service._ensure_wake_started(entry, tmp_path)

    assert entry.wake is None
    assert consumer.status()["running"] is False
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_a_rotate_that_ends_the_session_stops_the_wake_consumer(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    entry = manager_loop_service._entry_for(tmp_path)
    consumer = _running_wake(entry)

    assert manager_loop_service.rotate(tmp_path, "handing off")["ok"] is True
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    assert entry.orchestrator.session is None
    assert entry.wake is None
    assert consumer.status()["running"] is False
    assert manager_loop_service.close(tmp_path) == {"ok": True}


class _SwapAtLockEntry:
    """A stand-in ``wake_lock`` that runs one action as its critical section is entered.

    The action runs before the lock is held: the window in which a session swap can land
    between a caller deciding to arm the wake consumer and the consumer being installed.
    """

    def __init__(self, action: Callable[[], Any]) -> None:
        self._lock = threading.Lock()
        self._action: Callable[[], Any] | None = action

    def __enter__(self) -> _SwapAtLockEntry:
        action, self._action = self._action, None
        if action is not None:
            action()
        self._lock.acquire()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._lock.release()


def _arm_the_wake_across_a_swap(
    monkeypatch: Any, tmp_path: Path, swap: Callable[[Any], Any]
) -> Any:
    """Arm the wake consumer for a seated session while ``swap`` replaces that session.

    ``swap`` runs as ``_ensure_wake_started`` enters ``wake_lock``: after the call was made
    for the seated session and before any consumer is installed. Returns the entry.
    """

    _install_fakes(monkeypatch)
    started = manager_loop_service.start(tmp_path, "fake", "model-a")
    assert started["ok"] is True
    entry = manager_loop_service._entry_for(tmp_path)
    manager_loop_service._stop_wake(entry)
    seated_id = started["session"]["session_id"]
    assert entry.orchestrator.session.session_id == seated_id
    assert entry.wake is None
    entry.wake_lock = _SwapAtLockEntry(lambda: swap(entry))

    manager_loop_service._ensure_wake_started(entry, tmp_path)

    assert entry.orchestrator.session.session_id != seated_id
    return entry


def test_a_session_swapped_for_a_passive_one_as_the_wake_is_armed_gets_no_consumer(
    monkeypatch: Any, tmp_path: Path
) -> None:
    entry = _arm_the_wake_across_a_swap(
        monkeypatch, tmp_path, lambda _entry: manager_loop_service.begin_new(tmp_path)
    )

    assert entry.orchestrator.session.passive
    assert entry.wake is None
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is False
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_a_seated_session_idle_past_the_lease_still_claims_for_itself_but_rebinds_nothing(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    sources = _watching_wake_source(monkeypatch)
    started = manager_loop_service.start(tmp_path, "fake", "model-a")
    assert started["ok"] is True
    session_id = started["session"]["session_id"]
    (source,) = sources
    claim_origin, holds_seat = source["session_id"], source["holds_seat"]
    assert claim_origin() == session_id
    assert holds_seat() is True

    # Judge the same session 13 hours on: its record and log are all older than the lease.
    seat_rule = callback_store.manager_chat_record_holds_seat
    later = datetime.now(timezone.utc) + timedelta(hours=13)
    monkeypatch.setattr(
        callback_store,
        "manager_chat_record_holds_seat",
        lambda record, **kwargs: seat_rule(record, **{**kwargs, "now": later}),
    )
    # Its stamped cards still wake it; only other sessions' rows are no longer rebound.
    assert claim_origin() == session_id
    assert holds_seat() is False

    # Activity logged since then holds the seat again.
    entry = manager_loop_service._entry_for(tmp_path)
    entry.orchestrator.store.append_event(
        session_id,
        {
            "at": (later - timedelta(hours=1)).isoformat(),
            "turn": 1,
            "type": "user_message",
            "payload": {},
        },
    )
    assert claim_origin() == session_id
    assert holds_seat() is True
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_a_close_that_overtakes_the_post_turn_re_arm_leaves_no_wake_consumer(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    started = manager_loop_service.start(tmp_path, "fake", "model-a")
    assert started["ok"] is True
    entry = manager_loop_service._entry_for(tmp_path)
    consumer = _running_wake(entry)
    closed: list[dict[str, Any]] = []
    # From here the first entry into wake_lock is the re-arm at the end of the turn, after
    # the turn lock was released: close() lands once the turn is over and before the re-arm
    # reads the session it was called for.
    entry.wake_lock = _SwapAtLockEntry(lambda: closed.append(manager_loop_service.close(tmp_path)))

    assert manager_loop_service.send(tmp_path, "hello")["ok"] is True
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    assert closed == [{"ok": True}]
    assert entry.orchestrator.session is None
    assert entry.wake is None
    assert consumer.status()["running"] is False
    assert manager_loop_service.status(tmp_path)["wake"]["running"] is False
    # close() leaves the record active, bound and fresh, so the shared seat rule still holds
    # for it on disk: whether a consumer runs is decided by the entry's own session.
    saved = next(
        row
        for row in entry.orchestrator.store.sessions()
        if row.session_id == started["session"]["session_id"]
    )
    assert callback_store.manager_chat_record_holds_seat(
        saved.to_json(), state_dir=entry.orchestrator.store.root
    )


def test_close_after_a_turn_retires_the_wake_consumer_the_turn_left_running(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    assert manager_loop_service.start(tmp_path, "fake", "model-a")["ok"] is True
    entry = manager_loop_service._entry_for(tmp_path)
    consumer = _running_wake(entry)

    assert manager_loop_service.send(tmp_path, "hello")["ok"] is True
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    assert entry.wake is consumer

    assert manager_loop_service.close(tmp_path) == {"ok": True}

    assert entry.wake is None
    assert consumer.status()["running"] is False


def test_events_carry_a_null_partial_once_the_turn_is_over(monkeypatch: Any, tmp_path: Path) -> None:
    _install_fakes(monkeypatch)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    manager_loop_service.send(tmp_path, "one")
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True
    session_id = manager_loop_service.status(tmp_path)["session"]["session_id"]

    result = manager_loop_service.events(tmp_path, session_id)

    assert "partial" in result
    assert result["partial"] is None


def test_rotate_on_an_unbound_session_is_an_error_not_a_running_turn(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)

    assert manager_loop_service.rotate(tmp_path, "handing off") == {
        "ok": False,
        "error": "no_active_manager_session",
    }

    entry = manager_loop_service._entry_for(tmp_path)
    _seat_record(entry, "mls-" + "4a" * 16, backend_id="", model="")
    assert manager_loop_service.ensure(tmp_path)["ok"] is True

    assert manager_loop_service.rotate(tmp_path, "handing off") == {
        "ok": False,
        "error": "manager_session_not_bound",
    }
    assert entry.turn_lock.locked() is False
    assert entry.orchestrator.session is not None
    assert manager_loop_service.close(tmp_path) == {"ok": True}


def test_start_and_close_turn_unexpected_exceptions_into_errors(
    monkeypatch: Any, tmp_path: Path
) -> None:
    _install_fakes(monkeypatch)
    entry = manager_loop_service._entry_for(tmp_path)

    def explode(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("backend build failed")

    monkeypatch.setattr(entry.orchestrator, "start", explode)
    assert manager_loop_service.start(tmp_path, "fake", "model-a") == {
        "ok": False,
        "error": "manager_loop_unavailable:RuntimeError",
    }
    assert entry.turn_lock.locked() is False

    monkeypatch.setattr(entry.orchestrator, "close", explode)
    assert manager_loop_service.close(tmp_path) == {
        "ok": False,
        "error": "manager_loop_unavailable:RuntimeError",
    }
    assert entry.turn_lock.locked() is False
