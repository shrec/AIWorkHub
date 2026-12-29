"""RM-2026-00078: one declarative MCP tool profile table, a listed/callable split, and a manager default surface."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import MappingProxyType

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, dashboard_mcp_app, mcp_tool_metadata, server, task_store  # noqa: E402
from aiworkhub.tool_recovery import unknown_tool_message  # noqa: E402

_PAYLOAD_PREFIX = "RM00078_PAYLOAD="
_METADATA_PY = _SRC / "aiworkhub" / "mcp_tool_metadata.py"
_WORKER_MCP_PY = _SRC / "aiworkhub" / "worker_ai_tools_mcp.py"
_EXTENSION_JS = _ROOT / "vscode-extension" / "extension.js"
_DASHBOARD = "aiworkhub_dashboard_"
# The dashboard runs in its own process: the manager profile keeps no dashboard tool.
_KEEP: frozenset = frozenset()
_WRITE_GATED = {
    "aiworkhub_task_auto_pickup",
    "aiworkhub_task_mark_review",
    "aiworkhub_task_mark_done",
    "aiworkhub_task_export_jsonl",
}
_CALLABLE_ONLY = "aiworkhub_task_template_list"
_HIDDEN_PROBE = "aiworkhub_dashboard_health"
_MANAGER_PROBE = "aiworkhub_task_list"
_NEVER_EXISTED = "aiworkhub_no_such_tool_rm00078"
_WORKER_ONLY = "aiworkhub_worker_source_graph_query"
_WRITE_PROBE = "aiworkhub_task_mark_done"
# NF-2026-00964: a renamed tool and its pre-rename alias; called with no id, both refuse before any read.
_RENAME_PROBES = ("aiworkhub_needfix_show", "needfix_show")

# Measured on base 739a7c70, plus aiworkhub_manager_callback_lane_claim (NF-2026-01802), minus the five
# retired manager Hub Mail tools and the three retired dashboard ones, plus the dashboard peers view,
# plus aiworkhub_manager_recipe_run_status (NF-2026-01849), plus the manager needfix_transition, plus the
# 20 pre-rename needfix_*/roadmap_* rename aliases (NF-2026-00964), plus the six manager-callable
# aiworkhub_roadmap_wave_* authoring tools (NF-2026-00987), plus the provider-neutral
# aiworkhub_manager_callback_wait/_ack mailbox tools (NF-2026-00240).
# aiworkhub_manager_development_rules (rm35_development_rules) is the 260th registered tool.
# aiworkhub_manager_worker_steer (RM-2026-00047) is the 261st; it is not write-gated.
# aiworkhub_manager_runtime_publish (NF-2026-02495) is the 262nd; it is manager-callable (unlisted) and
# not registration-gated: manager_ai_tools._write_invoke refuses it with write_gate_closed instead.
# NF-2026-02500: + aiworkhub_manager_host_job_start/_status/_cancel (not write-gated): 265 / 261.
# NF-2026-02521: + aiworkhub_manager_call, the manager router (not write-gated): 266 / 262.
# NF-2026-02518: + aiworkhub_manager_close_card; like aiworkhub_agent_accept_review it is not
# registration-gated (the accept it runs refuses without writes): 267 / 263.
# NF-2026-01016: + aiworkhub_manager_recipe_unregister, manager-callable like recipe_register and not
# registration-gated (unregister refuses without writes): 268 / 264.
# manager-context-pruning-2: + aiworkhub_manager_topic_close, manager-callable (unlisted): 269 / 265.
# NF-2026-02819: + aiworkhub_manager_correction_prepare, manager-callable (unlisted) and not
# registration-gated (it writes only its own dry-run copy under runtime): 270 / 266.
# NF-2026-02841: + aiworkhub_manager_exchange_push/_pull/_confirm, manager-callable (unlisted) and
# not registration-gated (OFF until client.json names a server url): 273 / 269.
# NF-2026-03344: - aiworkhub_router_known_repositories, aiworkhub_repo_list, aiworkhub_repo_switch: 271 / 267.
_PRE_TABLE_ALL_COUNT = 271
_PRE_TABLE_ALL_READ_ONLY_COUNT = 267
# NF-2026-02139: manager 130 -> 115, the 15 rows below moved to manager-callable. Then 118 -> 117:
# aiworkhub_dashboard_snapshot and aiworkhub_dashboard_needfix_transition left, needfix_transition joined.
# NF-2026-01979: 117 -> 118, aiworkhub_manager_skill_propose is listed (skill_mine tells clients to call it).
# NF-2026-00964: 118 -> 116, the needfix_count and aiworkhub_task_codex_handoff_markdown facet aliases left.
# NF-2026-00240: 116 -> 118, aiworkhub_manager_callback_wait/_ack listed.
# NF-2026-00977: 118 -> 116, measured from the profile table: aiworkhub_task_review_summarize and
# aiworkhub_task_review_queue folded (manager-callable, unlisted). Per-tool 30-day call counts were
# unmeasured (ledger unreadable from the worker sandbox), so no zero-call tool was unlisted; worker and
# dashboard are unchanged. Pinned as a literal so the table and MANAGER_LISTED_CEILING cannot drift together.
# rm35_development_rules: aiworkhub_manager_development_rules is manager-callable (unlisted), so 116 stays.
# RM-2026-00047: aiworkhub_manager_worker_steer is manager-callable (unlisted), so 116 stays; the worker
# profile gains aiworkhub_worker_steering_ack, 19 -> 20.
# NF-2026-02495: aiworkhub_manager_runtime_publish is manager-callable (unlisted), so 116 stays.
# NF-2026-02500: 116 -> 119, aiworkhub_manager_host_job_start/_status/_cancel are listed _MANAGER rows.
# NF-2026-02518: 119 -> 120, aiworkhub_manager_close_card is a listed _MANAGER row.
# NF-2026-02533: 120 -> 121, aiworkhub_manager_development_rules is a listed _MANAGER row (the
# bootstrap hint names it); it is no longer manager-callable (unlisted).
# NF-2026-02655: the worker profile gains aiworkhub_worker_blocker_report, 20 -> 21.
# NF-2026-02842: 121 -> 122, aiworkhub_manager_call (the router) is a listed _MANAGER row.
# NF-2026-02841: aiworkhub_manager_exchange_push/_pull/_confirm are manager-callable (unlisted),
# so 122 stays.
# NF-2026-03096: aiworkhub_task_create_plan is listed and aiworkhub_manager_skill_evidence_sweep became
# manager-callable (unlisted), so 122 stays.
# NF-2026-03344: 122 -> 120, aiworkhub_repo_list and aiworkhub_repo_switch are removed _MANAGER rows.
_LISTED_COUNTS = {"manager": 120, "worker": 22, "dashboard": 67}
# NF-2026-00977: folded read-only tools, callable by exact name on manager and absent from its tools/list.
_NF00977_FOLDED = ("aiworkhub_task_review_summarize", "aiworkhub_task_review_queue")
# NF-2026-02139: callable by exact name on manager, absent from its tools/list. The extension (dashboard
# surface) calls the loop/vscode_lm rows; managers finalize with accept_review/reject_review, not mark_*.
_NF02139_DASHBOARD_LISTED = (
    "aiworkhub_manager_loop_start",
    "aiworkhub_manager_loop_ensure",
    "aiworkhub_manager_loop_restore",
    "aiworkhub_manager_loop_discard",
    "aiworkhub_manager_loop_new",
    "aiworkhub_manager_loop_send",
    "aiworkhub_manager_loop_close",
    "aiworkhub_vscode_lm_worker_tool",
)
_NF02139_MANAGER_CALLABLE = (
    *_NF02139_DASHBOARD_LISTED,
    "aiworkhub_task_queue_request",
    "aiworkhub_cli_adapter_report_readonly",
    "aiworkhub_launch_queue_evaluate_readonly",
    "aiworkhub_task_export_jsonl",
    "aiworkhub_manager_sdlc_case_for_task",
    "aiworkhub_task_mark_review",
    "aiworkhub_task_mark_done",
)
# NF-2026-03101: the manager retirement write; callable by exact name, never listed.
_NF03101_SKILL_RETIRE = "aiworkhub_manager_skill_retire"
_ARG_PROBE_ERROR_PREFIX = "unexpected_arguments:['__rm00078_probe__']"
# The 45 webview-only dashboard tools the pre-table manager surface hid, plus the two it kept
# (snapshot, needfix_transition) until the dashboard moved to its own process: all 47 now.
_PRE_TABLE_MANAGER_HIDDEN = frozenset({
    "aiworkhub_dashboard_snapshot",
    "aiworkhub_dashboard_needfix_transition",
    "aiworkhub_dashboard_task_detail",
    "aiworkhub_dashboard_health",
    "aiworkhub_dashboard_task_live_output",
    "aiworkhub_dashboard_memory",
    "aiworkhub_dashboard_sessions",
    "aiworkhub_dashboard_kb",
    "aiworkhub_dashboard_skills",
    "aiworkhub_dashboard_needfix_list",
    "aiworkhub_dashboard_needfix_detail",
    "aiworkhub_dashboard_needfix_convert_preview",
    "aiworkhub_dashboard_needfix_capture",
    "aiworkhub_dashboard_needfix_update",
    "aiworkhub_dashboard_needfix_archive",
    "aiworkhub_dashboard_needfix_restore",
    "aiworkhub_dashboard_needfix_purge",
    "aiworkhub_dashboard_needfix_convert_commit",
    "aiworkhub_dashboard_needfix_link_existing_task",
    "aiworkhub_dashboard_needfix_reopen_superseded_task_link",
    "aiworkhub_dashboard_roadmap_list",
    "aiworkhub_dashboard_roadmap_detail",
    "aiworkhub_dashboard_hub_mail",
    "aiworkhub_dashboard_hub_mail_detail",
    "aiworkhub_dashboard_hub_mail_peers",
    "aiworkhub_dashboard_settings",
    "aiworkhub_dashboard_settings_update",
    "aiworkhub_dashboard_model_settings_update",
    "aiworkhub_dashboard_source_graph_settings_update",
    "aiworkhub_dashboard_storage_retention_preview",
    "aiworkhub_dashboard_storage_quarantine",
    "aiworkhub_dashboard_storage_registration_prune",
    "aiworkhub_dashboard_storage_restore",
    "aiworkhub_dashboard_storage_purge",
    "aiworkhub_dashboard_terminal_log_retention_preview",
    "aiworkhub_dashboard_terminal_log_usage_backfill",
    "aiworkhub_dashboard_terminal_log_quarantine",
    "aiworkhub_dashboard_terminal_log_restore",
    "aiworkhub_dashboard_terminal_log_purge",
    "aiworkhub_dashboard_task_retention_preview",
    "aiworkhub_dashboard_task_archive",
    "aiworkhub_dashboard_task_restore",
    "aiworkhub_dashboard_task_restart",
    "aiworkhub_dashboard_task_quarantine",
    "aiworkhub_dashboard_task_quarantine_restore",
    "aiworkhub_dashboard_task_quarantine_purge",
    "aiworkhub_dashboard_initialize",
})

_CHILD = r"""
try:
    import sitecustomize  # noqa: F401 - -S skips site; the AppContainer lane shim must still load
except ImportError:
    pass
import json
import os
from types import MappingProxyType
from aiworkhub import mcp_tool_metadata, server

ARGS = json.loads(os.environ["RM00078_ARGS"])
assert not server._MCP_SDK_AVAILABLE
real = server.mcp._tools


def rpc(method, params=None):
    try:
        return {"result": server._stdio_dispatch("AIWorkHub MCP", real, method, params, "", 1)}
    except server._StdioProtocolError as exc:
        return {"error": {"code": exc.code, "message": exc.message}}


def listed():
    return [entry["name"] for entry in rpc("tools/list")["result"]["tools"]]


report = {"surface": server.mcp_surface(), "registered": list(real), "listed": listed(), "probes": {}}
for name in ARGS.get("probes", []):
    report["probes"][name] = rpc("tools/call", {"name": name, "arguments": {}})
# An unexpected argument is refused before the tool body runs, so the probe proves dispatch without side effects.
report["arg_probes"] = {
    name: rpc("tools/call", {"name": name, "arguments": {"__rm00078_probe__": 1}})
    for name in ARGS.get("arg_probes", [])
}
callable_only = ARGS.get("callable_only")
if callable_only:
    entry = {report["surface"]: mcp_tool_metadata.MCP_VISIBILITY_CALLABLE}
    mcp_tool_metadata.MCP_TOOL_PROFILES[callable_only] = MappingProxyType(entry)
    report["callable_only"] = {
        "listed": listed(),
        "call": rpc("tools/call", {"name": callable_only, "arguments": {}}),
    }
print(PREFIX + json.dumps(report))
"""

_RUNS = {
    "unset": {"surface": None, "writes": True},
    "blank": {"surface": "  ", "writes": True},
    "all": {"surface": "all", "writes": True},
    "all_read_only": {"surface": "all", "writes": False},
    "unset_read_only": {"surface": None, "writes": False, "args": {"probes": [_WRITE_PROBE]}},
    "manager": {
        "surface": "manager", "writes": True,
        "args": {
            "probes": [_HIDDEN_PROBE, _NEVER_EXISTED, _WORKER_ONLY, *_RENAME_PROBES],
            "callable_only": _CALLABLE_ONLY,
            "arg_probes": [*_NF02139_MANAGER_CALLABLE, *_NF00977_FOLDED, _NF03101_SKILL_RETIRE],
        },
    },
    "unknown": {"surface": "Bogus-Profile", "writes": True},
    "worker": {"surface": "worker", "writes": True, "args": {"probes": [_MANAGER_PROBE]}},
    "dashboard": {"surface": "dashboard", "writes": True, "args": {"probes": [_MANAGER_PROBE]}},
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
        RM00078_ARGS=json.dumps(args),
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
    root = tmp_path_factory.mktemp("rm00078_repo")
    assert task_store.initialize_repository(root)["ok"]
    with ThreadPoolExecutor(max_workers=max(1, min(len(_RUNS), os.cpu_count() or 1))) as pool:
        futures = {
            label: pool.submit(_run_child, root, spec["surface"], spec["writes"], spec.get("args", {}))
            for label, spec in _RUNS.items()
        }
        return {label: future.result() for label, future in futures.items()}


def _profile_names(profile: str) -> set:
    return {name for name, entry in mcp_tool_metadata.MCP_TOOL_PROFILES.items() if profile in entry}


_UNLISTED = frozenset(
    name
    for name, entry in mcp_tool_metadata.MCP_TOOL_PROFILES.items()
    if entry.get(mcp_tool_metadata.MCP_PROFILE_MANAGER) == mcp_tool_metadata.MCP_VISIBILITY_CALLABLE
)


def _listed_names(profile: str) -> set:
    return {
        name
        for name, entry in mcp_tool_metadata.MCP_TOOL_PROFILES.items()
        if entry.get(profile) == mcp_tool_metadata.MCP_VISIBILITY_LISTED
    }


def _pre_table_manager_rule(name: str) -> bool:
    return not (name.startswith(_DASHBOARD) and name not in _KEEP)


def _error(reply: dict) -> dict:
    assert "result" not in reply, reply
    return reply["error"]


def _literal_assignment(path: Path, target: str) -> ast.expr:
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == target:
            return node.value
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == target for t in node.targets):
            return node.value
    raise AssertionError(f"{target} is not assigned at module level in {path}")


class _Collector:
    def __init__(self) -> None:
        self.names: list[str] = []

    def tool(self, name: str):
        def decorate(function):
            self.names.append(name)
            return function

        return decorate


def _dashboard_app_tool_names() -> set:
    collector = _Collector()
    returned = dashboard_mcp_app.register(collector)
    assert sorted(returned) == sorted(collector.names)
    return set(collector.names)


_TOOL_NAME = r"(?:aiworkhub|needfix|roadmap)_[a-z0-9_]+"


def _extension_dashboard_tool_names() -> set:
    """Tool names the extension's dashboard code calls: its *_TOOLS maps, *_TOOL constants, literal callTool names.

    The VSCODE_LM_* constants and the VSCODE_LM_PRIVATE_TOOLS array describe the language-model
    bridge's own tools, not dashboard calls.
    """
    assert _EXTENSION_JS.is_file(), f"missing {_EXTENSION_JS}: the dashboard profile cannot be checked"
    from _vscode_source import extension_source

    text = extension_source()
    names: set = set()
    for block in re.finditer(r"const [A-Z0-9_]+_TOOLS = Object\.freeze\(\{(.*?)\}\);", text, re.S):
        names |= set(re.findall(rf'"({_TOOL_NAME})"', block.group(1)))
    for const in re.finditer(rf'const ([A-Z0-9_]+)_TOOL = "({_TOOL_NAME})";', text):
        if not const.group(1).startswith("VSCODE_LM_"):
            names.add(const.group(2))
    names |= set(re.findall(rf'(?:callTool|_callToolRaw)\(\s*"({_TOOL_NAME})"', text))
    return names


def test_profile_table_is_one_literal_and_the_module_scans_nothing() -> None:
    table = _literal_assignment(_METADATA_PY, "MCP_TOOL_PROFILES")
    assert isinstance(table, ast.Dict)
    keys = [key.value for key in table.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)]
    assert len(keys) == len(table.keys) == len(set(keys)) == len(mcp_tool_metadata.MCP_TOOL_PROFILES)
    assert {getattr(value, "id", None) for value in table.values} <= {
        "_MANAGER", "_MANAGER_CALLABLE", "_DASHBOARD", "_MANAGER_DASHBOARD",
        "_MANAGER_CALLABLE_DASHBOARD", "_WORKER",
    }
    module_imports = set()
    for node in ast.parse(_METADATA_PY.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Import):
            module_imports |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            module_imports.add(node.module)
    assert module_imports == {"__future__", "inspect", "typing", "collections.abc", "types"}
    for name, entry in mcp_tool_metadata.MCP_TOOL_PROFILES.items():
        assert entry and set(entry) <= set(mcp_tool_metadata.MCP_PROFILES), name
        assert set(entry.values()) <= set(mcp_tool_metadata.MCP_VISIBILITIES), name
    assert mcp_tool_metadata.MCP_SURFACES == ("all", "manager", "worker", "dashboard", "manager_lean")
    assert server.MCP_SURFACES is mcp_tool_metadata.MCP_SURFACES
    assert server.MCP_DASHBOARD_TOOL_PREFIX == mcp_tool_metadata.MCP_DASHBOARD_TOOL_PREFIX == _DASHBOARD


def test_all_lists_exactly_the_pre_table_tools(runs: dict) -> None:
    explicit, read_only = runs["all"], runs["all_read_only"]
    assert explicit["surface"] == read_only["surface"] == "all"
    # NF-2026-00965: tools/list is sorted by name; registration order stays as declared.
    assert explicit["listed"] == sorted(explicit["registered"])
    assert len(explicit["listed"]) == len(set(explicit["listed"])) == _PRE_TABLE_ALL_COUNT
    assert read_only["listed"] == sorted(read_only["registered"])
    assert len(read_only["listed"]) == _PRE_TABLE_ALL_READ_ONLY_COUNT
    assert read_only["listed"] == [name for name in explicit["listed"] if name not in _WRITE_GATED]
    # No real tool relies on the table's fallback rule for unknown names.
    assert set(explicit["registered"]) <= set(mcp_tool_metadata.MCP_TOOL_PROFILES)


def test_unset_and_blank_serve_exactly_the_manager_listed_rows(runs: dict) -> None:
    # Card 4: a client config that names no surface, or a blank one, gets manager instead of all.
    manager = runs["manager"]
    assert len(manager["listed"]) == len(set(manager["listed"]))
    assert set(manager["listed"]) == _listed_names("manager")
    for label in ("unset", "blank"):
        run = runs[label]
        assert run["surface"] == "manager", label
        assert run["registered"] == manager["registered"], label
        assert run["listed"] == manager["listed"], label
        assert run["stderr_surface_lines"] == [], label


def test_default_surface_still_refuses_write_tools_without_allow_writes(runs: dict) -> None:
    # The manager default picks the profile; AIWORKHUB_ALLOW_WRITES still decides whether its write tools exist.
    writable, gated = runs["unset"], runs["unset_read_only"]
    assert gated["surface"] == "manager" and gated["stderr_surface_lines"] == []
    assert _WRITE_GATED <= set(writable["registered"]) and "aiworkhub_task_auto_pickup" in writable["listed"]
    assert _WRITE_PROBE not in writable["listed"]  # NF-2026-02139: manager-callable only
    assert gated["registered"] == [name for name in writable["registered"] if name not in _WRITE_GATED]
    assert gated["listed"] == [name for name in writable["listed"] if name not in _WRITE_GATED]
    assert _error(gated["probes"][_WRITE_PROBE]) == {
        "code": -32602,
        "message": unknown_tool_message(_WRITE_PROBE, gated["listed"]),
    }


def test_manager_lists_the_pre_table_manager_tools_minus_the_callable_only_tools(runs: dict) -> None:
    full, manager = runs["all"]["registered"], runs["manager"]
    assert manager["surface"] == "manager"
    manager_visible = [name for name in full if _pre_table_manager_rule(name)]
    assert manager["registered"] == manager_visible
    assert manager["listed"] == sorted([name for name in manager_visible if name not in _UNLISTED])
    assert {name for name in full if not _pre_table_manager_rule(name)} == _PRE_TABLE_MANAGER_HIDDEN
    assert _profile_names("manager") == set(full) - _PRE_TABLE_MANAGER_HIDDEN
    assert {name for name in _profile_names("manager") if name.startswith(_DASHBOARD)} == set(
        server.MANAGER_SURFACE_DASHBOARD_KEEP
    ) == _KEEP


def test_unknown_surface_serves_manager_and_reports_once_on_stderr(runs: dict) -> None:
    unknown = runs["unknown"]
    assert unknown["surface"] == "manager"
    assert unknown["listed"] == runs["manager"]["listed"]
    [line] = unknown["stderr_surface_lines"]
    assert "AIWORKHUB_MCP_SURFACE='bogus-profile'" in line and "'manager'" in line
    for label in ("unset", "all", "manager", "worker", "dashboard"):
        assert runs[label]["stderr_surface_lines"] == [], label


def test_unknown_surface_value_writes_exactly_one_stderr_line_in_process(monkeypatch, capsys) -> None:
    monkeypatch.setattr(server, "_unknown_surfaces_reported", set())
    monkeypatch.setenv(server.MCP_SURFACE_ENV, " Bogus-Profile ")
    assert [server.mcp_surface() for _ in range(3)] == ["manager"] * 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines() == [
        "aiworkhub.mcp_surface: unknown AIWORKHUB_MCP_SURFACE='bogus-profile'; using 'manager' "
        "(accepted: all, dashboard, manager, manager_lean, worker)"
    ]
    for value, expected in (
        (None, "manager"), ("", "manager"), ("ALL", "all"), ("worker", "worker"), ("dashboard", "dashboard"),
    ):
        if value is None:
            monkeypatch.delenv(server.MCP_SURFACE_ENV, raising=False)
        else:
            monkeypatch.setenv(server.MCP_SURFACE_ENV, value)
        assert server.mcp_surface() == expected
    assert capsys.readouterr() == ("", "")


def test_unset_and_blank_default_to_manager_and_explicit_all_stays_all(monkeypatch, capsys) -> None:
    monkeypatch.setattr(server, "_unknown_surfaces_reported", set())
    monkeypatch.delenv(server.MCP_SURFACE_ENV, raising=False)
    assert server.mcp_surface() == server.MCP_SURFACE_MANAGER == "manager"
    assert server.mcp_tool_callable(_HIDDEN_PROBE) is False
    for blank in ("", " ", "   "):
        monkeypatch.setenv(server.MCP_SURFACE_ENV, blank)
        assert server.mcp_surface() == "manager", repr(blank)
    for explicit in ("all", "ALL", " All "):
        monkeypatch.setenv(server.MCP_SURFACE_ENV, explicit)
        assert server.mcp_surface() == server.MCP_SURFACE_ALL == "all", repr(explicit)
    assert server.mcp_tool_callable(_HIDDEN_PROBE) is True
    # A blank value is the default, not an unknown one: no stderr line, nothing remembered.
    assert capsys.readouterr() == ("", "")
    assert server._unknown_surfaces_reported == set()


def test_worker_profile_is_exactly_the_worker_tools(runs: dict) -> None:
    worker_names = set(ast.literal_eval(_literal_assignment(_WORKER_MCP_PY, "MCP_TOOL_NAMES")))
    assert worker_names and all(name.startswith("aiworkhub_worker_") for name in worker_names)
    assert _profile_names("worker") == worker_names
    assert {name for name in mcp_tool_metadata.MCP_TOOL_PROFILES if name.startswith("aiworkhub_worker_")} == worker_names
    assert all(set(mcp_tool_metadata.MCP_TOOL_PROFILES[name]) == {"worker"} for name in worker_names)
    worker = runs["worker"]
    assert worker["surface"] == "worker"
    full = runs["all"]["listed"]
    assert worker["listed"] == worker["registered"] == [name for name in full if name.startswith("aiworkhub_worker_")]


def test_dashboard_profile_is_the_dashboard_app_plus_every_extension_called_tool(runs: dict) -> None:
    app_names = _dashboard_app_tool_names()
    extension_names = _extension_dashboard_tool_names()
    assert len(app_names) == 47 and all(name.startswith(_DASHBOARD) for name in app_names)
    assert extension_names
    dashboard = _profile_names("dashboard")
    missing = sorted(extension_names - dashboard)
    assert missing == [], f"extension-called tools absent from the dashboard profile: {missing}"
    assert app_names <= dashboard
    assert dashboard == app_names | extension_names
    run = runs["dashboard"]
    assert run["surface"] == "dashboard"
    full = runs["all"]["registered"]
    assert run["registered"] == [name for name in full if name in dashboard]
    assert run["listed"] == sorted([name for name in full if name in dashboard])


def test_callable_entry_is_callable_by_exact_name_but_absent_from_tools_list(monkeypatch, runs: dict) -> None:
    monkeypatch.setitem(
        mcp_tool_metadata.MCP_TOOL_PROFILES, _CALLABLE_ONLY, MappingProxyType({"manager": "callable"})
    )
    assert server.mcp_tool_callable(_CALLABLE_ONLY, "manager") is True
    assert server.mcp_tool_listed(_CALLABLE_ONLY, "manager") is False
    assert server.mcp_tool_listed(_CALLABLE_ONLY, "all") is True
    assert server.mcp_tool_callable(_CALLABLE_ONLY, "dashboard") is False
    manager = runs["manager"]
    assert _CALLABLE_ONLY in manager["listed"]
    patched = manager["callable_only"]
    assert patched["listed"] == [name for name in manager["listed"] if name != _CALLABLE_ONLY]
    result = patched["call"]["result"]
    assert list(result) == ["content"]
    assert json.loads(result["content"][0]["text"])["schema_id"] == "aiworkhub.task_template_list.v1"


@pytest.mark.skipif(not server._MCP_SDK_AVAILABLE, reason="mcp SDK is not importable in this process")
def test_sdk_tools_list_paths_publish_only_listed_tools(monkeypatch) -> None:
    from mcp import types

    def via_handler() -> list:
        reply = asyncio.run(server._lowlevel_server.request_handlers[types.ListToolsRequest](None))
        return [tool.name for tool in reply.root.tools]

    # all lists every tool this process registered; an unset surface lists manager's only.
    monkeypatch.setenv(server.MCP_SURFACE_ENV, "all")
    everything = [tool.name for tool in asyncio.run(server.mcp.list_tools())]
    assert everything == via_handler() == [tool.name for tool in server.mcp._tool_manager.list_tools()]
    monkeypatch.setitem(
        mcp_tool_metadata.MCP_TOOL_PROFILES, _CALLABLE_ONLY, MappingProxyType({"manager": "callable"})
    )
    monkeypatch.setenv(server.MCP_SURFACE_ENV, "manager")
    expected = [name for name in everything if server.mcp_tool_listed(name, "manager")]
    # _HIDDEN_PROBE is never registered under the manager default, so check the table, not `everything`.
    assert _CALLABLE_ONLY not in expected and not server.mcp_tool_listed(_HIDDEN_PROBE, "manager")
    assert [tool.name for tool in asyncio.run(server.mcp.list_tools())] == expected
    assert via_handler() == expected
    assert server.mcp._tool_manager.get_tool(_CALLABLE_ONLY) is not None


def test_off_profile_calls_name_the_active_and_exposing_profiles(runs: dict) -> None:
    manager = runs["manager"]
    hidden = _error(manager["probes"][_HIDDEN_PROBE])
    assert hidden == {
        "code": -32602,
        "message": unknown_tool_message(
            _HIDDEN_PROBE, manager["listed"], active_profile="manager", exposing_profiles=("dashboard", "all"),
        ),
    }
    payload = json.loads(hidden["message"])
    assert payload["active_profile"] == "manager" and payload["exposed_in"] == ["dashboard", "all"]
    assert _error(manager["probes"][_NEVER_EXISTED])["message"] == unknown_tool_message(
        _NEVER_EXISTED, manager["listed"]
    )
    for label in ("worker", "dashboard"):
        run = runs[label]
        refusal = json.loads(_error(run["probes"][_MANAGER_PROBE])["message"])
        # NF-2026-02521: manager_lean calls whatever manager calls, so it exposes the probe too.
        assert refusal["active_profile"] == label and refusal["exposed_in"] == ["manager", "manager_lean", "all"], label
        assert refusal["reason"] == "not_in_active_profile" and refusal["requested"] == _MANAGER_PROBE


def test_unknown_tool_message_helper_distinguishes_known_and_unknown_names() -> None:
    tools = {"aiworkhub_task_list": object(), "aiworkhub_dashboard_health": object(), "synthetic_plain": object()}
    listed = ["aiworkhub_task_list", "synthetic_plain"]
    known = json.loads(server.mcp_unknown_tool_message("aiworkhub_dashboard_health", tools, "manager"))
    assert known["exposed_in"] == ["dashboard", "all"]
    # Worker-only names live on the worker MCP server: no profile here serves them.
    assert server.mcp_unknown_tool_message("aiworkhub_worker_exit_preflight", tools, "manager") == (
        unknown_tool_message("aiworkhub_worker_exit_preflight", listed)
    )
    for name in ("aiworkhub_no_such_tool", None, 5):
        assert server.mcp_unknown_tool_message(name, tools, "manager") == unknown_tool_message(name, listed)
    assert server.mcp_unknown_tool_message("aiworkhub_task_list", tools, "manager") == unknown_tool_message(
        "aiworkhub_task_list", listed
    )


def test_write_gate_skipped_tool_gets_the_generic_refusal(monkeypatch) -> None:
    # Skipped while writes are off, the tool is served by no profile: a surface switch cannot help.
    name = _WRITE_PROBE
    assert name in mcp_tool_metadata.MCP_TOOL_PROFILES
    tools = {"aiworkhub_dashboard_health": object(), "aiworkhub_task_list": object()}
    monkeypatch.setattr(server, "_WRITE_GATE_SKIPPED", {name})
    for surface in ("dashboard", "worker", "manager"):
        listed = [candidate for candidate in tools if server.mcp_tool_listed(candidate, surface)]
        assert server.mcp_unknown_tool_message(name, tools, surface) == unknown_tool_message(name, listed)
    monkeypatch.setattr(server, "_WRITE_GATE_SKIPPED", set())
    assert json.loads(server.mcp_unknown_tool_message(name, tools, "dashboard"))["exposed_in"] == [
        "manager", "manager_lean", "all",
    ]


def test_manager_call_to_a_worker_only_tool_gets_the_generic_refusal(runs: dict) -> None:
    manager = runs["manager"]
    assert _WORKER_ONLY in mcp_tool_metadata.MCP_TOOL_PROFILES and _WORKER_ONLY not in manager["registered"]
    assert _error(manager["probes"][_WORKER_ONLY]) == {
        "code": -32602,
        "message": unknown_tool_message(_WORKER_ONLY, manager["listed"]),
    }


def test_alternating_unknown_surface_values_report_each_value_once(monkeypatch, capsys) -> None:
    monkeypatch.setattr(server, "_unknown_surfaces_reported", set())
    for _ in range(3):
        for value in ("bogus-one", "bogus-two"):
            monkeypatch.setenv(server.MCP_SURFACE_ENV, value)
            assert server.mcp_surface() == "manager"
    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.splitlines()
    assert len(lines) == 2
    assert "AIWORKHUB_MCP_SURFACE='bogus-one'" in lines[0] and "AIWORKHUB_MCP_SURFACE='bogus-two'" in lines[1]


def test_manager_dashboard_keep_set_matches_the_profile_table() -> None:
    assert {
        name
        for name, entry in mcp_tool_metadata.MCP_TOOL_PROFILES.items()
        if name.startswith(mcp_tool_metadata.MCP_DASHBOARD_TOOL_PREFIX) and "manager" in entry
    } == server.MANAGER_SURFACE_DASHBOARD_KEEP


_ALIAS_DESCRIPTION_PREFIX = "Deprecated alias of {canonical}; call {canonical}. "


def test_aliases_are_manager_callable_but_unlisted_and_canonicals_stay_listed(runs: dict) -> None:
    aliases = {
        alias: mcp_tool_metadata.alias_canonical(alias) for alias in mcp_tool_metadata.MCP_TOOL_ALIASES
    }
    assert aliases and not set(aliases) & set(aliases.values())
    manager = runs["manager"]
    for alias, canonical in aliases.items():
        assert server.mcp_tool_callable(alias, "manager") is True
        assert server.mcp_tool_listed(alias, "manager") is False
        assert alias in manager["registered"] and alias not in manager["listed"]
        # A rename alias keeps its canonical's own visibility: a canonical that
        # is itself callable-only on manager (needfix_purge, roadmap_events)
        # stays unlisted under its new aiworkhub_ name.
        canonical_listed = (
            mcp_tool_metadata.MCP_TOOL_PROFILES[canonical].get(mcp_tool_metadata.MCP_PROFILE_MANAGER)
            == mcp_tool_metadata.MCP_VISIBILITY_LISTED
        )
        assert server.mcp_tool_callable(canonical, "manager") is True
        assert server.mcp_tool_listed(canonical, "manager") is canonical_listed
        assert server.mcp_tool_listed(alias, "all") is True
        assert server.mcp_tool_callable(alias, "worker") is False
        assert server.mcp_tool_callable(alias, "dashboard") is False
        assert dict(mcp_tool_metadata.MCP_TOOL_PROFILES[alias]) == {
            "manager": mcp_tool_metadata.MCP_VISIBILITY_CALLABLE,
        }


def test_alias_description_carries_the_deprecation_prefix() -> None:
    for alias in mcp_tool_metadata.MCP_TOOL_ALIASES:
        canonical = mcp_tool_metadata.alias_canonical(alias)
        function = getattr(server, alias)
        cleaned, _ = mcp_tool_metadata.split_docstring(function.__doc__)
        _args, kwargs, _signature = mcp_tool_metadata.prepare_registration(function, (alias,), {})
        assert kwargs["description"] == _ALIAS_DESCRIPTION_PREFIX.format(canonical=canonical) + cleaned
        # NF-2026-00964: a prefix-renamed tool's Python function keeps the pre-rename (alias) name.
        if alias in mcp_tool_metadata.MCP_PREFIX_RENAMED_TOOLS:
            assert canonical == f"aiworkhub_{alias}" and not hasattr(server, canonical)
            canonical_function = function
        else:
            canonical_function = getattr(server, canonical)
        _canonical_args, canonical_kwargs, _canonical_signature = mcp_tool_metadata.prepare_registration(
            canonical_function, (canonical,), {}
        )
        assert kwargs["annotations"].readOnlyHint == canonical_kwargs["annotations"].readOnlyHint


def test_every_tool_named_in_the_manager_banner_is_listed_on_manager() -> None:
    named = set(re.findall(r"aiworkhub_[a-z0-9_]+", core.MCP_MANAGER_CONTRACT_BANNER))
    assert named
    assert named <= _listed_names("manager")


def test_listed_counts_per_profile_are_pinned(runs: dict) -> None:
    assert {profile: len(_listed_names(profile)) for profile in _LISTED_COUNTS} == _LISTED_COUNTS
    assert len(runs["manager"]["listed"]) == _LISTED_COUNTS["manager"]
    assert len(runs["dashboard"]["listed"]) == _LISTED_COUNTS["dashboard"]


def test_nf02139_rows_are_manager_callable_by_exact_name_but_unlisted(runs: dict) -> None:
    manager, dashboard = runs["manager"], runs["dashboard"]
    for name in _NF02139_MANAGER_CALLABLE:
        assert mcp_tool_metadata.MCP_TOOL_PROFILES[name]["manager"] == mcp_tool_metadata.MCP_VISIBILITY_CALLABLE
        assert server.mcp_tool_callable(name, "manager") is True, name
        assert server.mcp_tool_listed(name, "manager") is False, name
        assert name in manager["registered"] and name not in manager["listed"], name
        # Dispatched by exact name: the call reaches the tool's argument check, not the unknown-tool refusal.
        assert _error(manager["arg_probes"][name])["message"].startswith(_ARG_PROBE_ERROR_PREFIX), name
    for name in _NF02139_DASHBOARD_LISTED:
        assert server.mcp_tool_listed(name, "dashboard") is True and name in dashboard["listed"], name
    # The Manager Chat seat enables these for its LLM (runtime_adapters.MANAGER_SEAT_MCP_TOOLS): kept listed.
    for name in ("aiworkhub_manager_loop_status", "aiworkhub_manager_loop_events"):
        assert name in manager["listed"] and name in dashboard["listed"], name


def test_prefix_renamed_tools_are_listed_under_the_new_name_and_alias_the_old_one(runs: dict) -> None:
    # NF-2026-00964: every needfix_*/roadmap_* tool is listed as aiworkhub_<name>; the old name is a
    # manager-callable rename alias whose reply is stamped, and server.<old name> stays the canonical function.
    renamed = mcp_tool_metadata.MCP_PREFIX_RENAMED_TOOLS
    assert len(renamed) == len(set(renamed)) == 20
    assert all(name.startswith(("needfix_", "roadmap_")) for name in renamed)
    manager = runs["manager"]
    unprefixed_listed = sorted(name for name in manager["listed"] if not name.startswith("aiworkhub_"))
    assert unprefixed_listed == []
    kept_callable_names = ("aiworkhub_needfix_purge", "aiworkhub_roadmap_events")
    for old in renamed:
        new = f"aiworkhub_{old}"
        record = mcp_tool_metadata.MCP_TOOL_ALIASES[old]
        assert (record["canonical"], record["since"], record["remove_in"]) == (new, "0.13.16", "0.14.0")
        assert dict(mcp_tool_metadata.MCP_TOOL_PROFILES[old]) == {"manager": "callable"}
        assert old in manager["registered"] and old not in manager["listed"], old
        if new in kept_callable_names:
            assert new in manager["registered"] and new not in manager["listed"], new
        else:
            assert new in manager["listed"], new
        function = getattr(server, old)
        assert function.__name__ == old and not hasattr(function, "__wrapped__") and not hasattr(server, new)
    for kept_callable in ("aiworkhub_needfix_purge", "aiworkhub_roadmap_events"):
        assert dict(mcp_tool_metadata.MCP_TOOL_PROFILES[kept_callable]) == {"manager": "callable"}
    for facet_alias in mcp_tool_metadata.MCP_DEPRECATED_FACET_ALIASES:
        assert dict(mcp_tool_metadata.MCP_TOOL_PROFILES[facet_alias]) == {"manager": "callable"}
        assert facet_alias in manager["registered"] and facet_alias not in manager["listed"]

    refusal = {"ok": False, "error": "needfix_id_or_needfix_ids_required"}
    assert server.needfix_show() == refusal
    stamp = {"alias": "needfix_show", "canonical": "aiworkhub_needfix_show", "remove_in": "0.14.0"}
    replies = {}
    for name in _RENAME_PROBES:
        result = manager["probes"][name]["result"]
        replies[name] = json.loads(result["content"][0]["text"])
    assert replies["aiworkhub_needfix_show"] == refusal
    assert replies["needfix_show"] == {**refusal, mcp_tool_metadata.MCP_ALIAS_REPLY_KEY: stamp}


def test_nf00977_folded_tools_are_manager_callable_but_unlisted_and_owners_stay_listed(runs: dict) -> None:
    manager, everything = runs["manager"], runs["all"]
    assert set(_NF00977_FOLDED) == set(mcp_tool_metadata.MCP_FOLDED_TOOL_ALIASES)
    for name in _NF00977_FOLDED:
        assert dict(mcp_tool_metadata.MCP_TOOL_PROFILES[name]) == {"manager": "callable"}, name
        assert name in manager["registered"] and name not in manager["listed"], name
        assert name in everything["listed"], name
        # Dispatched by exact name: the call reaches the tool's argument check, not the unknown-tool refusal.
        assert _error(manager["arg_probes"][name])["message"].startswith(_ARG_PROBE_ERROR_PREFIX), name
        owner = mcp_tool_metadata.MCP_FOLDED_TOOL_ALIASES[name]["canonical"]
        assert owner in manager["listed"], (name, owner)
    # Every fold candidate kept listed carries a recorded reason and is still listed.
    for kept in ("aiworkhub_agent_task_status", "aiworkhub_task_codex_handoff",
                 "aiworkhub_task_show", "aiworkhub_completion_inbox"):
        assert mcp_tool_metadata.MCP_FOLD_KEPT_REASONS[kept], kept
        assert kept in manager["listed"], kept


def test_nf03101_skill_retire_is_manager_callable_but_unlisted(runs: dict) -> None:
    manager = runs["manager"]
    name = _NF03101_SKILL_RETIRE
    assert dict(mcp_tool_metadata.MCP_TOOL_PROFILES[name]) == {"manager": "callable"}
    assert server.mcp_tool_callable(name, "manager") is True
    assert server.mcp_tool_listed(name, "manager") is False
    assert name in manager["registered"] and name not in manager["listed"]
    # Dispatched by exact name: the call reaches the tool's argument check, not the unknown-tool refusal.
    assert _error(manager["arg_probes"][name])["message"].startswith(_ARG_PROBE_ERROR_PREFIX)
