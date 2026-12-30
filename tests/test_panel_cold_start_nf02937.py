"""NF-2026-02937: panel cold start pays no synchronous quick_check on read-only paths.

Measured: every cold dashboard reader and every cold MCP server spent ~6 s in
``PRAGMA quick_check`` on paths that only read. Now

* the dashboard reader serves ``READONLY_TOOLS`` and every ``*_READ_TOOLS`` map
  inside ``task_store.read_only_readiness()``: a cold scan is queued by the
  single-thread fence and runs from ``drain_deferred_work`` after the reply,
  while write maps stay outside the scope;
* the two Codex manager-identity probes in ``core`` call ``storage_readiness``
  inside the scope, and a not-ready verdict still yields no identity;
* ``manager_loop_service.status`` memoizes each lagging-candidate session's
  events-derived turn count, so a repeat status with no session change reads
  no event log;
* an identity whose last scan was not ok is still scanned synchronously.
"""

from __future__ import annotations

import collections
import importlib
import io
import json
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import (
    context_graph,
    core,
    dashboard_mcp_app,
    dashboard_reader,
    feature_settings,
    manager_loop_service,
    task_store,
)

_NOT_OK = "row 7 missing from index nf02937"


# --------------------------------------------------------------------------
# (a) dashboard reader
# --------------------------------------------------------------------------


@pytest.fixture
def fenced_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """An initialized repository with the reader's single-thread fence installed.

    Every attribute the fence replaces is registered with ``monkeypatch`` first,
    so the fence is undone after the test (same pattern as NF-2026-02324).
    """
    from aiworkhub import dashboard, repo_policy

    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(repo))
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo))
    monkeypatch.setattr(dashboard_reader, "_DEFERRED", collections.deque())
    for module_name in dashboard_reader.FENCED_THREAD_MODULES:
        module = importlib.import_module(module_name)
        monkeypatch.setattr(module, "threading", module.threading)
    monkeypatch.setattr(dashboard, "_snapshot_read_worker_limit", dashboard._snapshot_read_worker_limit)
    monkeypatch.setattr(repo_policy, "_POLLED_PROBE_THREAD_CLASS", None)
    repo_policy.reset_provider_probe_caches()
    # Cold, exactly as after a reader restart, and with no ok verdict shared by
    # another process: initialize_repository above has just written that stamp.
    monkeypatch.setattr(task_store, "_quick_check_stamp_path", lambda path: None)
    task_store.reset_storage_readiness_cache()
    dashboard_reader.install_single_thread_fence()
    try:
        yield repo
    finally:
        dashboard_reader.stop_polled_work()
        repo_policy.reset_provider_probe_caches()
        task_store.reset_storage_readiness_cache()


class _Wire(io.BytesIO):
    """The reply stream; every write is logged in the shared call order."""

    def __init__(self, order: list[str]) -> None:
        super().__init__()
        self._order = order

    def write(self, data: Any) -> int:  # type: ignore[override]
        self._order.append("reply")
        return super().write(data)


def _record_order(monkeypatch: pytest.MonkeyPatch, answer: str) -> list[str]:
    order: list[str] = []

    def scan(_path: Any) -> str:
        order.append("quick_check")
        return answer

    real_drain = dashboard_reader.drain_deferred_work

    def drain(*args: Any, **kwargs: Any) -> int:
        order.append("drain")
        return real_drain(*args, **kwargs)

    monkeypatch.setattr(task_store, "quick_check", scan)
    monkeypatch.setattr(dashboard_reader, "drain_deferred_work", drain)
    return order


def _serve_snapshot(order: list[str]) -> dict[str, Any]:
    tools = dashboard_reader.dashboard_tools()
    request = {"id": 1, "tool": "aiworkhub_dashboard_snapshot", "arguments": {"full": True}}
    wire = _Wire(order)
    assert dashboard_reader.serve(io.BytesIO((json.dumps(request) + "\n").encode()), wire, tools) == 0
    (line,) = wire.getvalue().decode("ascii").splitlines()
    return json.loads(line)


def test_cold_snapshot_replies_before_quick_check_runs(
    fenced_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = _record_order(monkeypatch, "ok")

    reply = _serve_snapshot(order)

    assert reply["id"] == 1 and "result" in reply, reply
    assert "quick_check" in order, "the deferred scan never ran from the drain"
    first_scan = order.index("quick_check")
    assert order.index("reply") < first_scan, order
    assert order.index("drain") < first_scan, order
    assert not task_store._READ_ONLY_READINESS.get()


def test_identity_whose_last_scan_failed_is_scanned_before_the_reply(
    fenced_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = _record_order(monkeypatch, _NOT_OK)
    # A writer-side readiness check records the failed verdict for this identity.
    failed = task_store.storage_readiness(fenced_repo)
    assert not failed.ready and failed.reason == f"quick_check_failed:{_NOT_OK}"
    order.clear()

    _serve_snapshot(order)

    assert "quick_check" in order and "reply" in order, order
    assert order.index("quick_check") < order.index("reply"), "fail closed: scan before reply"


def _probe(seen: list[bool]) -> Any:
    def view(**_kwargs: Any) -> dict[str, Any]:
        seen.append(task_store._READ_ONLY_READINESS.get())
        return {"ok": True}

    return view


def test_write_map_tool_runs_outside_read_only_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    write_name = next(iter(dashboard_mcp_app.NEEDFIX_WRITE_TOOLS))
    read_name = next(iter(dashboard_mcp_app.NEEDFIX_READ_TOOLS))
    write_seen: list[bool] = []
    read_seen: list[bool] = []
    monkeypatch.setitem(dashboard_mcp_app.NEEDFIX_WRITE_TOOLS, write_name, _probe(write_seen))
    monkeypatch.setitem(dashboard_mcp_app.NEEDFIX_READ_TOOLS, read_name, _probe(read_seen))
    tools = dashboard_reader.dashboard_tools()

    written = dashboard_reader.handle_request(tools, {"id": 1, "tool": write_name, "arguments": {}})
    read = dashboard_reader.handle_request(tools, {"id": 2, "tool": read_name, "arguments": {}})

    assert written == {"id": 1, "result": {"ok": True}}
    assert read == {"id": 2, "result": {"ok": True}}
    assert write_seen == [False], "a write-map tool must never run inside read_only_readiness"
    assert read_seen == [True]
    assert not task_store._READ_ONLY_READINESS.get()

    # A plain mapping names no read-only tools: every tool keeps the writer default.
    plain = dict(tools)
    dashboard_reader.handle_request(plain, {"id": 3, "tool": read_name, "arguments": {}})
    assert read_seen == [True, False]


def test_read_only_names_are_exactly_the_read_maps() -> None:
    tools = dashboard_reader.dashboard_tools()
    expected: set[str] = set()
    writable: set[str] = set()
    for map_name in dashboard_reader.DASHBOARD_TOOL_MAP_NAMES:
        names = set(getattr(dashboard_mcp_app, map_name))
        if map_name == "READONLY_TOOLS" or map_name.endswith("_READ_TOOLS"):
            expected |= names
        else:
            writable |= names
    assert tools.read_only == frozenset(expected)
    assert "aiworkhub_dashboard_snapshot" in tools.read_only
    assert not tools.read_only & writable
    for map_name in ("INITIALIZE_TOOLS", "NEEDFIX_WRITE_TOOLS", "HUB_MAIL_WRITE_TOOLS", "SETTINGS_UPDATE_TOOLS"):
        assert not dashboard_reader.is_read_only_map(map_name)
        assert not tools.read_only & set(getattr(dashboard_mcp_app, map_name))


# --------------------------------------------------------------------------
# (b) core manager-identity probes
# --------------------------------------------------------------------------


def _scoped_not_ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[bool]:
    scopes: list[bool] = []

    def readiness(root: Any) -> Any:
        scopes.append(task_store._READ_ONLY_READINESS.get())
        return SimpleNamespace(ready=False, reason="not_initialized")

    monkeypatch.setattr(task_store, "storage_readiness", readiness)
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    return scopes


def test_parent_chain_identity_probe_uses_read_only_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scopes = _scoped_not_ready(monkeypatch, tmp_path)

    assert core._codex_route_manager_identity_from_parent_chain() is None
    assert scopes == [True]
    assert not task_store._READ_ONLY_READINESS.get()


def test_env_identity_probe_uses_read_only_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scopes = _scoped_not_ready(monkeypatch, tmp_path)
    monkeypatch.setenv("CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "codex_vscode")
    monkeypatch.setenv("CODEX_THREAD_ID", str(uuid.uuid4()))
    monkeypatch.setenv("VSCODE_IPC_HOOK_CLI", str(tmp_path / "ipc.sock"))

    assert core._codex_vscode_env_manager_identity() is None
    assert scopes == [True]
    assert not task_store._READ_ONLY_READINESS.get()


# --------------------------------------------------------------------------
# (c) incremental manager_loop_service.status health
# --------------------------------------------------------------------------


def _session(session_id: str, turn_count: int) -> SimpleNamespace:
    return SimpleNamespace(
        session_id=session_id, title=session_id, status="idle", backend_id="fake", model="m",
        created_at="2026-12-21T00:00:00+00:00", turn_count=turn_count, passive=False,
    )


class _Store:
    """Sessions with event logs; counts event-log reads per session."""

    def __init__(self) -> None:
        self.items = [_session("alpha", 3), _session("beta", 2)]
        self.logs: dict[str, list[dict[str, Any]]] = {
            "alpha": [
                {"seq": 1, "type": "turn_consumed", "turn": 1},
                {"seq": 2, "type": "assistant_text", "turn": 2},
            ],
            "beta": [{"seq": 1, "type": "assistant_text", "turn": 1}],
        }
        self.reads: collections.Counter[str] = collections.Counter()

    def sessions(self) -> list[SimpleNamespace]:
        return list(self.items)

    def events(self, session_id: str) -> list[dict[str, Any]]:
        self.reads[session_id] += 1
        return list(self.logs[session_id])

    def seq_range(self, session_id: str) -> tuple[int, int]:
        log = self.logs[session_id]
        return (log[0]["seq"], log[-1]["seq"]) if log else (0, 0)


@pytest.fixture
def loop_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    store = _Store()
    entry = SimpleNamespace(
        orchestrator=SimpleNamespace(session=None, store=store, thinking_display=False),
        queue_lock=threading.Lock(), send_queue=[], last_turn=None, turn_lock=threading.Lock(),
    )
    monkeypatch.setattr(manager_loop_service, "_entry_or_error", lambda _repo: (entry, None))
    monkeypatch.setattr(manager_loop_service, "_wake_status", lambda _entry: {})
    monkeypatch.setattr(feature_settings, "enabled", lambda _repo, _name: True)
    # No indexed rows at all: every session is a lagging candidate and needs its events.
    monkeypatch.setattr(
        context_graph, "thread_event_counts", lambda _repo, ids, **_kw: {sid: 0 for sid in ids}
    )
    repo = tmp_path / "repo"
    # NF-2026-03392: the health no longer rides status(); read it through the function
    # doctor.diagnose calls, with the same shape the panel-facing assertions expect.
    def health() -> dict[str, Any]:
        return {"context_graph_health": manager_loop_service._context_graph_health(repo, store)}

    return store, health


def _lagging(result: dict[str, Any]) -> dict[str, int]:
    health = result["context_graph_health"]
    assert health["ok"] is True, health
    return {item["thread_id"]: item["transcript_turns"] for item in health["lagging"]}


def test_repeat_status_with_unchanged_sessions_reads_no_event_log(loop_status: Any) -> None:
    store, status = loop_status
    first = status()
    assert dict(store.reads) == {"alpha": 1, "beta": 1}
    assert _lagging(first) == {"alpha": 2, "beta": 2}
    hits_before = manager_loop_service.transcript_turns_memo_stats()["hits"]

    second = status()

    assert dict(store.reads) == {"alpha": 1, "beta": 1}, "an unchanged session re-read its log"
    assert second["context_graph_health"] == first["context_graph_health"]
    assert manager_loop_service.transcript_turns_memo_stats()["hits"] >= hits_before + 2


def test_changed_turn_count_or_last_seq_is_reread(loop_status: Any) -> None:
    store, status = loop_status
    status()

    store.items[0] = _session("alpha", 4)
    store.logs["alpha"].append({"seq": 3, "type": "assistant_text", "turn": 3})
    assert _lagging(status()) == {"alpha": 3, "beta": 2}
    assert dict(store.reads) == {"alpha": 2, "beta": 1}

    # Same counter, new event: a consumed turn number lands in beta's log.
    store.logs["beta"].append({"seq": 2, "type": "turn_consumed", "turn": 2})
    assert _lagging(status()) == {"alpha": 3, "beta": 1}
    assert dict(store.reads) == {"alpha": 2, "beta": 2}

    status()
    assert dict(store.reads) == {"alpha": 2, "beta": 2}


def test_transcript_turn_memo_is_bounded(loop_status: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    store, status = loop_status
    monkeypatch.setattr(manager_loop_service, "TRANSCRIPT_TURNS_MEMO_MAX_ENTRIES", 1)
    status()
    assert manager_loop_service.transcript_turns_memo_stats()["entries"] <= 1
    # With room for one entry, the older session was evicted and is read again.
    status()
    assert sum(store.reads.values()) > 2
