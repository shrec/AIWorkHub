"""NF-2026-02521: the manager_lean MCP profile and the aiworkhub_manager_call router (slice 1).

manager_lean lists only MANAGER_LEAN_LISTED and can call exactly what manager can
call; aiworkhub_manager_call forwards to any manager-callable tool through the
same call gate as a direct tools/call, refuses everything else with a stable
reason before the target runs, and returns the target's reply unchanged.
Surface-dependent behaviour is measured in ``-S`` stdlib children, with the same
environment discipline as tests/test_mcp_tool_profiles_rm00078.py.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import mcp_tool_metadata, server, task_store  # noqa: E402
from aiworkhub.tool_recovery import unknown_tool_message  # noqa: E402

_PAYLOAD_PREFIX = "NF02521_PAYLOAD="
_ROUTER = "aiworkhub_manager_call"
_LEAN = "manager_lean"
_MANAGER = "manager"
_UNKNOWN = "aiworkhub_no_such_tool_nf02521"
_WORKER_ONLY = "aiworkhub_worker_source_graph_query"
_DASHBOARD_ONLY = "aiworkhub_dashboard_health"
_WRITE_GATED = "aiworkhub_task_mark_done"
_LEAN_UNLISTED_READ = "aiworkhub_task_template_list"
_ARG_PROBE = "__nf02521_probe__"
_EXPECTED_LEAN_LISTED = frozenset({
    "aiworkhub_manager_bootstrap",
    "aiworkhub_manager_source_graph_query",
    "aiworkhub_task_create",
    "aiworkhub_agent_launch_task",
    "aiworkhub_claude_callback_wait",
    "aiworkhub_claude_callback_ack",
    "aiworkhub_review_packet",
    "aiworkhub_agent_accept_review",
    "aiworkhub_manager_close_card",  # NF-2026-02518
    "aiworkhub_task_reject_review",
    "aiworkhub_task_show",
    "aiworkhub_task_list",
    "aiworkhub_needfix_add",
    "aiworkhub_manager_semantic_edit_prepare",
    "aiworkhub_manager_semantic_edit_apply",
    "aiworkhub_manager_session_write",
    "aiworkhub_manager_kb_search",
    "aiworkhub_manager_ai_memory_search",
    _ROUTER,
})
# One read tool, one listed-on-lean read tool, and one tool-level refusal path.
_PAIRS = [
    ["aiworkhub_task_list", {"status": "all"}],
    [_LEAN_UNLISTED_READ, {}],
    ["aiworkhub_needfix_show", {}],
]
_ROUTER_REFUSALS = [
    ["tool_not_string", 5, {}],
    ["unknown_tool", _UNKNOWN, {}],
    ["worker_only", _WORKER_ONLY, {}],
    ["dashboard_only", _DASHBOARD_ONLY, {}],
    ["recursion", _ROUTER, {"tool": "aiworkhub_task_list"}],
    ["arguments_list", "aiworkhub_task_list", [1]],
    ["arguments_string", "aiworkhub_task_list", "status=all"],
    ["unexpected_argument", "aiworkhub_task_list", {_ARG_PROBE: 1}],
    ["missing_required", "aiworkhub_task_show", {}],
]

_CHILD = r"""
try:
    import sitecustomize  # noqa: F401 - -S skips site; the AppContainer lane shim must still load
except ImportError:
    pass
import json
import os
from aiworkhub import server

ARGS = json.loads(os.environ["NF02521_ARGS"])
assert not server._MCP_SDK_AVAILABLE
real = server.mcp._tools


def rpc(method, params=None):
    try:
        return {"result": server._stdio_dispatch("AIWorkHub MCP", real, method, params, "", 1)}
    except server._StdioProtocolError as exc:
        return {"error": {"code": exc.code, "message": exc.message}}


def call(name, arguments):
    return rpc("tools/call", {"name": name, "arguments": arguments})


def routed(tool, arguments):
    return call("aiworkhub_manager_call", {"tool": tool, "arguments": arguments})


report = {
    "surface": server.mcp_surface(),
    "registered": list(real),
    "shared_registry": list(server._MCP_TOOL_FUNCTIONS),
    "listed": [entry["name"] for entry in rpc("tools/list")["result"]["tools"]],
    "tool_profile": server._bootstrap_tool_profile(),
    "pairs": {
        name: {"direct": call(name, arguments), "routed": routed(name, arguments)}
        for name, arguments in ARGS.get("pairs", [])
    },
    "routed": {label: routed(tool, arguments) for label, tool, arguments in ARGS.get("routed", [])},
    "direct": {name: call(name, {}) for name in ARGS.get("direct", [])},
}
print(PREFIX + json.dumps(report))
"""

_RUNS = {
    "lean": {
        "surface": _LEAN, "writes": True,
        "args": {
            "pairs": _PAIRS,
            "routed": _ROUTER_REFUSALS,
            "direct": [_LEAN_UNLISTED_READ, _DASHBOARD_ONLY, _WORKER_ONLY],
        },
    },
    "lean_read_only": {
        "surface": _LEAN, "writes": False,
        "args": {"routed": [["write_gated", _WRITE_GATED, {}]]},
    },
    "manager": {"surface": _MANAGER, "writes": True, "args": {"pairs": _PAIRS[:1]}},
    "unset": {"surface": None, "writes": True},
    "all": {"surface": "all", "writes": True, "args": {"routed": [["dashboard_only", _DASHBOARD_ONLY, {}]]}},
    "worker": {"surface": "worker", "writes": True, "args": {"direct": [_ROUTER]}},
    "dashboard": {"surface": "dashboard", "writes": True, "args": {"direct": [_ROUTER]}},
}


def _run_child(repo_root: Path, surface: str | None, writes: bool, args: dict) -> dict:
    # Extend PYTHONPATH, never replace it, and drop the SDK entries -S could not hide.
    inherited = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    inherited = [p for p in inherited if not (Path(p, "mcp").is_dir() or Path(p, "pydantic").is_dir())]
    env = dict(
        os.environ,
        AIWORKHUB_MCP_STDIO_BACKEND="stdlib",
        AIWORKHUB_REPO_ROOT=str(repo_root),
        AIWORKHUB_REPO=str(repo_root),
        NF02521_ARGS=json.dumps(args),
        PYTHONPATH=os.pathsep.join([str(_SRC), *inherited]),
    )
    for key in ("AIWORKHUB_MCP_SURFACE", "AIWORKHUB_ALLOW_WRITES"):
        env.pop(key, None)
    if surface is not None:
        env["AIWORKHUB_MCP_SURFACE"] = surface
    if writes:
        env["AIWORKHUB_ALLOW_WRITES"] = "1"
    script = f"PREFIX = {_PAYLOAD_PREFIX!r}\n{_CHILD}"
    completed = subprocess.run(
        [sys.executable, "-S", "-c", script], env=env, capture_output=True, text=True, timeout=180,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    lines = completed.stdout.splitlines()
    assert len(lines) == 1 and lines[0].startswith(_PAYLOAD_PREFIX), completed.stdout[-2000:]
    report = json.loads(lines[0][len(_PAYLOAD_PREFIX):])
    report["stderr_surface_lines"] = [
        line for line in completed.stderr.splitlines() if line.startswith("aiworkhub.mcp_surface:")
    ]
    return report


@pytest.fixture(scope="module")
def runs(tmp_path_factory) -> dict:
    root = tmp_path_factory.mktemp("nf02521_repo")
    assert task_store.initialize_repository(root)["ok"]
    with ThreadPoolExecutor(max_workers=max(1, min(len(_RUNS), os.cpu_count() or 1))) as pool:
        futures = {
            label: pool.submit(_run_child, root, spec["surface"], spec["writes"], spec.get("args", {}))
            for label, spec in _RUNS.items()
        }
        return {label: future.result() for label, future in futures.items()}


def _routed_reply(reply: dict) -> dict:
    result = reply["result"]
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


def _manager_listed_rows() -> set:
    return {
        name
        for name, entry in mcp_tool_metadata.MCP_TOOL_PROFILES.items()
        if entry.get(_MANAGER) == mcp_tool_metadata.MCP_VISIBILITY_LISTED
    }


# --- profile table -------------------------------------------------------------


def test_manager_lean_is_a_recognised_surface_and_the_default_stays_manager(monkeypatch, capsys) -> None:
    assert mcp_tool_metadata.MCP_PROFILE_MANAGER_LEAN == _LEAN
    assert _LEAN in mcp_tool_metadata.MCP_PROFILES and _LEAN in mcp_tool_metadata.MCP_SURFACES
    assert server.MCP_SURFACES is mcp_tool_metadata.MCP_SURFACES
    monkeypatch.setattr(server, "_unknown_surfaces_reported", set())
    for value in ("manager_lean", " Manager_Lean "):
        monkeypatch.setenv(server.MCP_SURFACE_ENV, value)
        assert server.mcp_surface() == _LEAN, repr(value)
    monkeypatch.delenv(server.MCP_SURFACE_ENV, raising=False)
    assert server.mcp_surface() == _MANAGER
    assert capsys.readouterr() == ("", "")
    assert server._unknown_surfaces_reported == set()


def test_lean_listed_set_is_the_card_set_and_every_name_is_manager_callable() -> None:
    lean = mcp_tool_metadata.MANAGER_LEAN_LISTED
    assert isinstance(lean, frozenset) and lean == _EXPECTED_LEAN_LISTED and len(lean) <= 20
    assert mcp_tool_metadata.MANAGER_ROUTER_TOOL == _ROUTER
    for name in lean:
        assert name in mcp_tool_metadata.MCP_TOOL_PROFILES, name
        assert mcp_tool_metadata.tool_profile_visibility(name, _MANAGER) is not None, name
        assert mcp_tool_metadata.tool_profile_visibility(name, _LEAN) == mcp_tool_metadata.MCP_VISIBILITY_LISTED


def test_lean_visibility_is_derived_from_the_manager_row_and_has_no_rows_of_its_own() -> None:
    listed, callable_ = mcp_tool_metadata.MCP_VISIBILITY_LISTED, mcp_tool_metadata.MCP_VISIBILITY_CALLABLE
    for name, entry in mcp_tool_metadata.MCP_TOOL_PROFILES.items():
        assert _LEAN not in entry, name
        manager = mcp_tool_metadata.tool_profile_visibility(name, _MANAGER)
        lean = mcp_tool_metadata.tool_profile_visibility(name, _LEAN)
        if manager is None:
            assert lean is None, name
        else:
            assert lean == (listed if name in mcp_tool_metadata.MANAGER_LEAN_LISTED else callable_), name
    for name in (_WORKER_ONLY, _DASHBOARD_ONLY):
        assert mcp_tool_metadata.tool_profile_visibility(name, _LEAN) is None, name
    # A name the table does not know follows the manager fallback: callable, never listed.
    assert mcp_tool_metadata.tool_profile_visibility(_UNKNOWN, _LEAN) == callable_
    for name in (None, 5, ["aiworkhub_task_list"]):
        assert mcp_tool_metadata.tool_profile_visibility(name, _LEAN) is None


def test_router_row_is_manager_listed_and_the_ceiling_is_the_measured_count() -> None:
    assert dict(mcp_tool_metadata.MCP_TOOL_PROFILES[_ROUTER]) == {_MANAGER: mcp_tool_metadata.MCP_VISIBILITY_LISTED}
    assert server.mcp_tool_callable(_ROUTER, _MANAGER) and server.mcp_tool_listed(_ROUTER, _MANAGER)
    assert server.mcp_tool_listed(_ROUTER, _LEAN)
    for surface in ("worker", "dashboard"):
        assert not server.mcp_tool_callable(_ROUTER, surface), surface
    # The ceiling stays the measured manager count (NF-2026-02518 lists aiworkhub_manager_close_card:
    # 119 -> 120; NF-2026-02533 lists aiworkhub_manager_development_rules: 120 -> 121;
    # NF-2026-02842 lists the router itself: 121 -> 122).
    assert len(_manager_listed_rows()) == mcp_tool_metadata.MANAGER_LISTED_CEILING == 122


# --- live stdio surfaces ----------------------------------------------------------


def test_lean_tools_list_publishes_exactly_the_lean_set(runs: dict) -> None:
    lean = runs["lean"]
    assert lean["surface"] == _LEAN and lean["stderr_surface_lines"] == []
    assert lean["listed"] == sorted(_EXPECTED_LEAN_LISTED)
    assert set(lean["listed"]) <= set(lean["registered"])
    assert lean["tool_profile"] == {"active": _LEAN, "listed_count": len(lean["listed"]), "router": _ROUTER}


def test_lean_registers_exactly_what_manager_registers(runs: dict) -> None:
    lean, manager = runs["lean"], runs["manager"]
    assert lean["registered"] == manager["registered"]
    # One registry: the stdlib decorator fills the shared map with every name it registers.
    for run in (lean, manager, runs["all"], runs["worker"], runs["dashboard"]):
        assert run["shared_registry"] == run["registered"]
    assert _ROUTER in manager["registered"]


def test_manager_listing_is_the_table_and_includes_the_router(runs: dict) -> None:
    manager = runs["manager"]
    assert _ROUTER in manager["listed"]  # NF-2026-02842
    assert set(manager["listed"]) == _manager_listed_rows()
    assert len(manager["listed"]) == mcp_tool_metadata.MANAGER_LISTED_CEILING
    assert manager["tool_profile"] == {
        "active": _MANAGER, "listed_count": len(manager["listed"]), "router": _ROUTER,
    }
    unset = runs["unset"]
    assert unset["surface"] == _MANAGER and unset["listed"] == manager["listed"]
    assert unset["stderr_surface_lines"] == []


def test_router_is_absent_on_worker_and_dashboard(runs: dict) -> None:
    for label in ("worker", "dashboard"):
        run = runs[label]
        assert _ROUTER not in run["registered"] and _ROUTER not in run["listed"], label
        refusal = run["direct"][_ROUTER]
        assert "result" not in refusal, label
        assert refusal["error"]["code"] == -32602, label
        payload = json.loads(refusal["error"]["message"])
        assert payload["error"] == "unknown_tool" and payload["requested"] == _ROUTER, label


def test_router_and_direct_calls_reply_byte_for_byte_alike(runs: dict) -> None:
    for label in ("lean", "manager"):
        for name, pair in runs[label]["pairs"].items():
            assert "result" in pair["direct"], (label, name, pair["direct"])
            assert json.dumps(pair["routed"], sort_keys=False) == json.dumps(pair["direct"], sort_keys=False), (
                label, name,
            )
    lean = runs["lean"]["pairs"]
    # The tool-level refusal path: the router forwards the tool's own refusal unchanged.
    assert _routed_reply(lean["aiworkhub_needfix_show"]["routed"]) == {
        "ok": False, "error": "needfix_id_or_needfix_ids_required",
    }
    assert _routed_reply(lean[_LEAN_UNLISTED_READ]["routed"])["schema_id"] == "aiworkhub.task_template_list.v1"


def test_lean_unlisted_tools_stay_callable_by_exact_name_and_off_profile_tools_do_not(runs: dict) -> None:
    lean = runs["lean"]
    assert _LEAN_UNLISTED_READ not in lean["listed"] and _LEAN_UNLISTED_READ in lean["registered"]
    assert _routed_reply(lean["direct"][_LEAN_UNLISTED_READ])["schema_id"] == "aiworkhub.task_template_list.v1"
    dashboard = json.loads(lean["direct"][_DASHBOARD_ONLY]["error"]["message"])
    assert dashboard["reason"] == "not_in_active_profile" and dashboard["active_profile"] == _LEAN
    assert dashboard["exposed_in"] == ["dashboard", "all"] and "router" not in dashboard
    worker = json.loads(lean["direct"][_WORKER_ONLY]["error"]["message"])
    assert worker["error"] == "unknown_tool" and "reason" not in worker


def test_router_refusals_carry_stable_reasons_on_the_wire(runs: dict) -> None:
    expected = {
        "tool_not_string": "tool_not_string",
        "unknown_tool": "unknown_tool",
        "worker_only": "not_manager_callable",
        "dashboard_only": "not_manager_callable",
        "recursion": "router_recursion",
        "arguments_list": "arguments_not_object",
        "arguments_string": "arguments_not_object",
        "unexpected_argument": "unexpected_arguments",
        "missing_required": "missing_required_arguments",
    }
    routed = runs["lean"]["routed"]
    assert set(routed) == set(expected)
    for label, reason in expected.items():
        reply = _routed_reply(routed[label])
        assert reply["ok"] is False and reply["error"] == "manager_call_refused", label
        assert reply["reason"] == reason and reason in server.MANAGER_CALL_REFUSAL_REASONS, label
    assert _routed_reply(routed["unexpected_argument"])["detail"].startswith(f"unexpected_arguments:['{_ARG_PROBE}']")
    assert _routed_reply(routed["missing_required"])["detail"].startswith("missing_required_arguments:[task_id]")
    # A dashboard tool registered on the all surface is still beyond the router.
    assert _routed_reply(runs["all"]["routed"]["dashboard_only"])["reason"] == "not_manager_callable"
    gated = _routed_reply(runs["lean_read_only"]["routed"]["write_gated"])
    assert gated["reason"] == "write_gate_closed"
    assert _WRITE_GATED not in runs["lean_read_only"]["registered"]
    assert runs["lean_read_only"]["tool_profile"]["listed_count"] == len(runs["lean_read_only"]["listed"])


# --- in-process router gate (spies prove no side effect) ---------------------------


class _Spy:
    def __init__(self) -> None:
        self.calls: list = []
        self.reply = {"ok": True, "spy": "nf02521"}


def _list_spy(spy: _Spy):
    def tool(status: str = "pending", topic: str | None = None, limit: int = 80) -> dict:
        spy.calls.append({"status": status, "topic": topic, "limit": limit})
        return spy.reply

    return tool


def _show_spy(spy: _Spy):
    def tool(task_id: str, full: bool = False) -> dict:
        spy.calls.append({"task_id": task_id, "full": full})
        return spy.reply

    return tool


def test_router_returns_the_target_reply_object_unchanged(monkeypatch) -> None:
    spy = _Spy()
    monkeypatch.setitem(server._MCP_TOOL_FUNCTIONS, "aiworkhub_task_list", _list_spy(spy))
    assert server.aiworkhub_manager_call("aiworkhub_task_list", {"status": "all"}) is spy.reply
    assert server.manager_call_dispatch("aiworkhub_task_list") is spy.reply
    # Arguments reach the target by name, exactly as a direct call passes them.
    assert server.manager_call_dispatch("aiworkhub_task_list", {"limit": 3}) is spy.reply
    assert spy.calls == [
        {"status": "all", "topic": None, "limit": 80},
        {"status": "pending", "topic": None, "limit": 80},
        {"status": "pending", "topic": None, "limit": 3},
    ]


@pytest.mark.parametrize(
    ("tool", "arguments", "reason"),
    [
        (5, {}, "tool_not_string"),
        (None, {}, "tool_not_string"),
        (["aiworkhub_task_list"], {}, "tool_not_string"),
        (_ROUTER, {"tool": "aiworkhub_task_list"}, "router_recursion"),
        ("aiworkhub_task_list", ["status"], "arguments_not_object"),
        ("aiworkhub_task_list", "status=all", "arguments_not_object"),
        ("aiworkhub_task_list", {_ARG_PROBE: 1}, "unexpected_arguments"),
        ("aiworkhub_task_list", {"actor": "worker", "route": "codex"}, "unexpected_arguments"),
        ("aiworkhub_task_show", {}, "missing_required_arguments"),
    ],
)
def test_router_refuses_before_the_target_runs(monkeypatch, tool, arguments, reason) -> None:
    spy = _Spy()
    monkeypatch.setitem(server._MCP_TOOL_FUNCTIONS, "aiworkhub_task_list", _list_spy(spy))
    monkeypatch.setitem(server._MCP_TOOL_FUNCTIONS, "aiworkhub_task_show", _show_spy(spy))
    reply = server.manager_call_dispatch(tool, arguments)
    assert reply["ok"] is False and reply["error"] == "manager_call_refused"
    assert reply["reason"] == reason and isinstance(reply["detail"], str) and reply["detail"]
    assert spy.calls == []


def test_router_never_reaches_a_tool_the_manager_profile_cannot_call(monkeypatch) -> None:
    spy = _Spy()
    # Even a function sitting in the registry under these names is never called.
    for name in (_WORKER_ONLY, _DASHBOARD_ONLY):
        monkeypatch.setitem(server._MCP_TOOL_FUNCTIONS, name, _list_spy(spy))
        reply = server.manager_call_dispatch(name, {})
        assert reply["reason"] == "not_manager_callable", name
        assert reply["detail"] == server.mcp_unknown_tool_message(name, server._MCP_TOOL_FUNCTIONS, _MANAGER)
    monkeypatch.setitem(server._MCP_TOOL_FUNCTIONS, _WRITE_GATED, _list_spy(spy))
    monkeypatch.setattr(server, "_WRITE_GATE_SKIPPED", {_WRITE_GATED})
    assert server.manager_call_dispatch(_WRITE_GATED, {})["reason"] == "write_gate_closed"
    unknown = server.manager_call_dispatch(_UNKNOWN, {})
    assert unknown["reason"] == "unknown_tool"
    assert unknown["detail"] == server.mcp_unknown_tool_message(_UNKNOWN, server._MCP_TOOL_FUNCTIONS, _MANAGER)
    assert spy.calls == []


def test_refusal_reasons_are_a_closed_vocabulary() -> None:
    assert len(server.MANAGER_CALL_REFUSAL_REASONS) == len(set(server.MANAGER_CALL_REFUSAL_REASONS))
    with pytest.raises(ValueError):
        server._manager_call_refusal("not_a_reason", "x", "detail")


# --- recovery text and bootstrap ----------------------------------------------------


def test_lean_recovery_points_at_the_router_only_for_manager_callable_names() -> None:
    routed = json.loads(unknown_tool_message(
        "aiworkhub_task_list", [], active_profile=_LEAN, exposing_profiles=("manager", "manager_lean", "all"),
    ))
    assert routed["reason"] == "not_in_active_profile" and routed["router"] == _ROUTER
    assert _ROUTER in routed["recovery"] and "AIWORKHUB_MCP_SURFACE" not in routed["recovery"]
    dashboard = json.loads(unknown_tool_message(
        _DASHBOARD_ONLY, [], active_profile=_LEAN, exposing_profiles=("dashboard", "all"),
    ))
    assert "router" not in dashboard and "AIWORKHUB_MCP_SURFACE" in dashboard["recovery"]
    manager = json.loads(unknown_tool_message(
        _DASHBOARD_ONLY, [], active_profile=_MANAGER, exposing_profiles=("dashboard", "all"),
    ))
    assert "router" not in manager and "AIWORKHUB_MCP_SURFACE" in manager["recovery"]


def test_tool_profile_keeps_the_compact_bootstrap_inside_the_nf01447_bound(monkeypatch) -> None:
    # The NF-2026-01447 fixture and byte bound, imported, never restated.
    import test_manager_context_compact_nf01447 as nf01447

    monkeypatch.setattr(server.hub_resource_queue, "bootstrap_quota_summary", lambda _root: None)
    # NF-2026-02939: never read the host repository's real Exchange inbox.
    monkeypatch.setattr(server, "_bootstrap_exchange_inbox", lambda: None)
    for surface in (_MANAGER, _LEAN):
        monkeypatch.setenv(server.MCP_SURFACE_ENV, surface)
        reply = nf01447._bootstrap_reply(contract_delivered=False)
        monkeypatch.setattr(server.core, "manager_bootstrap", lambda _reply=reply, **_kwargs: json.loads(json.dumps(_reply)))
        compact = server.aiworkhub_manager_bootstrap()
        size = nf01447._size(compact)
        assert "tool_profile" in compact
        assert size <= nf01447._MANAGER_BOOTSTRAP_COMPACT_MAX_BYTES, (surface, size, nf01447._size(compact["tool_profile"]))


def _bootstrap_reply(*, contract_delivered: bool) -> dict:
    return {
        "ok": True,
        "schema_id": "aiworkhub.manager_bootstrap.v2",
        "role": "manager",
        "contract_delivered": contract_delivered,
        "task_hygiene": {"ran": True, "last": {"tasks": []}},
        "task_health": {"pending": 0, "rows": []},
    }


@pytest.mark.parametrize("surface", [_LEAN, _MANAGER])
def test_bootstrap_carries_the_tool_profile_on_both_reply_shapes(monkeypatch, surface) -> None:
    monkeypatch.setenv(server.MCP_SURFACE_ENV, surface)
    monkeypatch.setattr(server.hub_resource_queue, "bootstrap_quota_summary", lambda _root: None)
    # NF-2026-02939: never read the host repository's real Exchange inbox.
    monkeypatch.setattr(server, "_bootstrap_exchange_inbox", lambda: None)
    expected = {
        "active": surface,
        "listed_count": sum(1 for name in server._MCP_TOOL_FUNCTIONS if server.mcp_tool_listed(name, surface)),
        "router": _ROUTER,
    }
    if surface == _LEAN:
        assert 0 < expected["listed_count"] <= len(mcp_tool_metadata.MANAGER_LEAN_LISTED)
    for delivered, kwargs in ((False, {}), (False, {"include_diagnostics": True}), (True, {})):
        reply = _bootstrap_reply(contract_delivered=delivered)
        monkeypatch.setattr(server.core, "manager_bootstrap", lambda _reply=reply, **_kwargs: dict(_reply))
        result = server.aiworkhub_manager_bootstrap(**kwargs)
        assert result["tool_profile"] == expected, (delivered, kwargs)
