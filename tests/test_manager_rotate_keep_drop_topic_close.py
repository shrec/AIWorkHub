"""Manager context pruning 2/4: rotate with explicit keep/drop and aiworkhub_manager_topic_close."""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    core,
    feature_settings,
    manager_ai_tools,
    manager_loop as ml,
    manager_loop_service,
    manager_route_probe,
    mcp_tool_metadata,
    runtime_adapters,
    server,
    task_store,
)

_SESSION_ID = "019f5097-6dbe-7172-870a-945afc5f3bfa"


class _Backend:
    """A scripted ManagerBackend: an optional gate holds a turn open."""

    def __init__(self, backend_id: str, model: str) -> None:
        self.backend_id = backend_id
        self.model = model
        self.briefs: list[str] = []
        self.messages: list[str] = []
        self.gate: threading.Event | None = None
        self.entered = threading.Event()

    def start(self, brief: str) -> str:
        self.briefs.append(brief)
        return f"{self.backend_id}:{self.model}:{len(self.briefs)}"

    def send(self, message: str) -> Iterator[dict[str, Any]]:
        self.messages.append(message)
        self.entered.set()
        if self.gate is not None:
            assert self.gate.wait(timeout=10)
        return iter([
            {"type": "assistant_text", "payload": {"text": f"ack: {message}"}},
            {"type": "turn_end", "payload": {}},
        ])

    def close(self) -> None:
        if self.gate is not None:
            self.gate.set()


def _orchestrator(root: Path, backends: list[_Backend]) -> ml.ManagerOrchestrator:
    store = ml.SessionStore(root / "manager_loop", "repo:keep_drop")
    builder = ml.BriefBuilder(
        open_cards=lambda: "", state=lambda: {}, context=lambda: "", rules=lambda: "", max_bytes=4096,
    )
    issued = {"n": 0}

    def new_id() -> str:
        issued["n"] += 1
        return f"mls-{issued['n']:032x}"

    def factory(backend_id: str, model: str) -> _Backend:
        backends.append(_Backend(backend_id, model))
        return backends[-1]

    return ml.ManagerOrchestrator(
        store,
        backend_factory=factory,
        brief_builder=builder,
        event_writer=lambda **fields: {"ok": True},
        session_writer=lambda **fields: {"ok": True},
        new_id=new_id,
    )


@pytest.fixture
def orchestrator(tmp_path: Path) -> Iterator[tuple[ml.ManagerOrchestrator, list[_Backend]]]:
    backends: list[_Backend] = []
    orch = _orchestrator(tmp_path, backends)
    yield orch, backends
    orch.close()


def _handoff_requests(orch: ml.ManagerOrchestrator, session_id: str) -> list[dict[str, Any]]:
    return [e for e in orch.store.events(session_id) if e["type"] == "handoff_request"]


def test_reason_only_rotate_is_identical_to_before(orchestrator) -> None:
    orch, backends = orchestrator
    session = orch.start("fake", "model-a")

    orch.rotate("context threshold")

    (request,) = _handoff_requests(orch, session.session_id)
    assert request["payload"] == {"reason": "context threshold"}
    assert backends[0].messages[-1] == ml.HANDOFF_PROMPT.format(reason="context threshold")


@pytest.mark.parametrize("keep, drop", [("", ""), ("   ", "\n\t")])
def test_empty_keep_and_drop_leave_prompt_and_event_unchanged(orchestrator, keep: str, drop: str) -> None:
    orch, backends = orchestrator
    session = orch.start("fake", "model-a")

    orch.rotate("r", keep=keep, drop=drop)

    (request,) = _handoff_requests(orch, session.session_id)
    assert request["payload"] == {"reason": "r"}
    assert backends[0].messages[-1] == ml.HANDOFF_PROMPT.format(reason="r")


def test_keep_and_drop_are_normalized_clipped_and_appended(orchestrator) -> None:
    orch, backends = orchestrator
    session = orch.start("fake", "model-a")
    long_drop = "d" * 900

    orch.rotate("r", keep="  decision   A\n and B ", drop=long_drop)

    (request,) = _handoff_requests(orch, session.session_id)
    assert request["payload"] == {"reason": "r", "keep": "decision A and B", "drop": "d" * 500}
    expected = (
        ml.HANDOFF_PROMPT.format(reason="r")
        + " Keep verbatim under decisions/open: decision A and B."
        + " Move to archive (refs only): " + "d" * 500 + "."
    )
    assert backends[0].messages[-1] == expected


def test_keep_alone_is_recorded_with_an_empty_drop(orchestrator) -> None:
    orch, backends = orchestrator
    session = orch.start("fake", "model-a")

    orch.rotate("r", keep="only this")

    (request,) = _handoff_requests(orch, session.session_id)
    assert request["payload"] == {"reason": "r", "keep": "only this", "drop": ""}
    assert backends[0].messages[-1].endswith(
        "Keep verbatim under decisions/open: only this. Move to archive (refs only): ."
    )


def _install_service_fakes(monkeypatch: Any, tmp_path: Path) -> list[_Backend]:
    backends: list[_Backend] = []

    class _Factory:
        @staticmethod
        def for_repository(repo: Any, backend_factory: Callable[[str, str], Any], **_options: Any):
            return _orchestrator(Path(repo), backends)

    def backend_factory(repo: Any, **_options: Any) -> Callable[[str, str], _Backend]:
        return lambda backend_id, model: _Backend(backend_id, model)

    monkeypatch.setattr(manager_loop_service, "ManagerOrchestrator", _Factory)
    monkeypatch.setattr(manager_loop_service, "manager_backend_factory", backend_factory)
    monkeypatch.setattr(
        manager_loop_service,
        "default_callback_source",
        lambda **_kwargs: (lambda: None, lambda batch_id, lease_id: True),
    )
    monkeypatch.setattr(manager_loop_service, "WAKE_IDLE_POLL_SECONDS", 0.05)
    monkeypatch.setattr(manager_loop_service, "WAKE_RETRY_POLL_SECONDS", 0.05)
    monkeypatch.setattr(manager_loop_service, "_opencode_discovered_models", lambda: [])
    return backends


@pytest.mark.parametrize("notes", [{}, {"keep": "k", "drop": "d"}])
def test_service_rotate_refuses_while_a_turn_runs_with_or_without_keep_drop(
    monkeypatch: Any, tmp_path: Path, notes: dict[str, str]
) -> None:
    backends = _install_service_fakes(monkeypatch, tmp_path)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    backend = backends[0]
    backend.gate = threading.Event()
    manager_loop_service.send(tmp_path, "one")
    assert backend.entered.wait(timeout=5)

    refused = manager_loop_service.rotate(tmp_path, "x", **notes)

    assert refused == {"ok": False, "error": "manager_turn_in_progress"}
    assert backend.messages == ["one"]
    backend.gate.set()
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True


def test_service_rotate_threads_keep_and_drop_to_the_session(monkeypatch: Any, tmp_path: Path) -> None:
    backends = _install_service_fakes(monkeypatch, tmp_path)
    manager_loop_service.start(tmp_path, "fake", "model-a")
    manager_loop_service.send(tmp_path, "hello")
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    result = manager_loop_service.rotate(tmp_path, "handing off", keep="the plan", drop="old chatter")
    assert result["ok"] is True
    assert manager_loop_service.wait_for_idle(tmp_path, timeout=5) is True

    assert backends[0].messages[-1].endswith(
        "Keep verbatim under decisions/open: the plan. Move to archive (refs only): old chatter."
    )


def test_server_rotate_tool_forwards_keep_and_drop(monkeypatch: Any, tmp_path: Path) -> None:
    seen: list[tuple[Any, ...]] = []
    monkeypatch.setattr(server, "_manager_loop_repo_root", lambda launching=False: (tmp_path, None))
    monkeypatch.setattr(
        manager_loop_service,
        "rotate",
        lambda root, reason, keep="", drop="": seen.append((reason, keep, drop)) or {"ok": True},
    )

    assert server.aiworkhub_manager_loop_rotate("why", keep="k", drop="d") == {"ok": True}
    assert server.aiworkhub_manager_loop_rotate("why") == {"ok": True}
    assert seen == [("why", "k", "d"), ("why", "", "")]


# --- aiworkhub_manager_topic_close -------------------------------------------------------


def _manager_route(root: Path) -> dict[str, Any]:
    return {
        "ok": True,
        "role": "manager",
        "provider": "codex",
        "repo": str(root),
        "manager_route": {"provider": "codex", "session_id": _SESSION_ID, "thread_id": _SESSION_ID},
    }


@pytest.fixture
def graph_repo(tmp_path: Path, monkeypatch: Any) -> Path:
    monkeypatch.setattr(manager_route_probe, "claude_ancestry_present", lambda: False)
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    feature_settings.update(root, changes={"context_graph": True}, expected_revision=0)
    monkeypatch.setattr(core, "manager_bootstrap", lambda: _manager_route(root))
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    return root


def _closed_count(topic_word: str) -> int:
    return int(manager_ai_tools.context_graph_search(query=topic_word)["count"])


def test_topic_close_writes_one_topic_closed_event_and_is_idempotent(graph_repo: Path) -> None:
    first = manager_ai_tools.topic_close(topic="  Release   plan ", outcome="shipped\nin v2")
    again = manager_ai_tools.topic_close(topic="Release plan", outcome="shipped in v2 (different words)")

    assert first["ok"] is True and first["idempotent"] is False
    assert again["ok"] is True and again["idempotent"] is True
    assert again["event_id"] == first["event_id"]
    assert _closed_count("shipped") == 1
    assert _closed_count("different") == 0


def test_topic_close_distinct_topics_write_distinct_events(graph_repo: Path) -> None:
    one = manager_ai_tools.topic_close(topic="alpha", outcome="closedout")
    two = manager_ai_tools.topic_close(topic="beta", outcome="closedout")

    assert one["event_id"] != two["event_id"]
    assert _closed_count("closedout") == 2


def test_topic_close_bounds_topic_and_outcome(graph_repo: Path) -> None:
    written = manager_ai_tools.topic_close(topic="t" * 900, outcome="o" * 900)
    repeat = manager_ai_tools.topic_close(topic="t" * 200 + "different tail", outcome="x")

    assert written["ok"] is True
    assert repeat["idempotent"] is True


def test_topic_close_refuses_a_blank_topic_and_writes_nothing(graph_repo: Path) -> None:
    refused = manager_ai_tools.topic_close(topic="   ", outcome="blankwrite")

    assert refused["ok"] is False and refused["error"] == "topic_required"
    assert _closed_count("blankwrite") == 0


def test_topic_close_refuses_without_a_verified_manager(graph_repo: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(core, "manager_bootstrap", lambda: {"ok": True, "role": "worker"})

    refused = manager_ai_tools.topic_close(topic="alpha", outcome="unverifiedwrite")

    assert refused == {"ok": False, "error": "verified_manager_identity_required"}
    monkeypatch.setattr(core, "manager_bootstrap", lambda: _manager_route(graph_repo))
    assert _closed_count("unverifiedwrite") == 0


def test_topic_close_refuses_with_the_write_gate_closed(graph_repo: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(core, "writes_allowed", lambda: False)

    refused = manager_ai_tools.topic_close(topic="alpha", outcome="gatedwrite")

    assert refused["ok"] is False and refused["error"] == "write_gate_closed"
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    assert _closed_count("gatedwrite") == 0
    assert manager_ai_tools.topic_close(topic="alpha", outcome="gatedwrite")["idempotent"] is False


def test_topic_close_refuses_with_the_context_graph_disabled(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(manager_route_probe, "claude_ancestry_present", lambda: False)
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setattr(core, "manager_bootstrap", lambda: _manager_route(root))
    monkeypatch.setattr(core, "writes_allowed", lambda: True)

    refused = manager_ai_tools.topic_close(topic="alpha", outcome="disabledwrite")

    assert refused["ok"] is False


def test_topic_close_is_registered_on_every_manager_surface() -> None:
    name = "aiworkhub_manager_topic_close"

    assert callable(getattr(server, name))
    assert mcp_tool_metadata.tool_profile_visibility(name, "manager") == "callable"
    assert name in runtime_adapters.MANAGER_SEAT_MCP_TOOLS
    # No ``confirm`` parameter, so it is not an approval-class (confirm-gated) tool.
    assert name not in mcp_tool_metadata.TOOL_APPROVAL_CLASS
    assert manager_loop_service.rotate  # keep the service import exercised
