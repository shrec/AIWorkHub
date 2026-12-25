"""B865: close VS Code repository binding and child-process lifecycle.

Covers the acceptance surface owned by this card, layered on top of the
already-shipped B850 (activation-time no-bootstrap) / B855 (Live Output) /
B857 (dispatcher lifecycle) work:

1. MCP health after activation/reload reports the exact active repo root,
   repo_id, storage readiness and server version 0.6.2 -- never
   ``repo_root_not_selected`` once a repository is actually bound.
2. Editor-tab deserialization reconnects automatically and converges the ONE
   lifecycle-owned dispatcher for the bound repository (static contract on
   ``reviveDashboardPanel``/``_handshake`` in extension.js; functional
   contract on ``core.dispatcher_ensure_started`` here).
3. Deactivate, reload and repository switch stop the old dispatcher and
   terminate the exact child process before starting a new one -- no orphan
   0.5-era runtime survives (static contract on ``deactivate``/
   ``getMcpClient``/``selectRepositoryCommand``/``stopDispatcherThenTerminate``
   in extension.js; functional contract on the dispatcher registry here).
4. Only ``.aiworkhub`` is ever read/created; ``.aiworkinghub`` never appears
   anywhere in the extension host or the Python backend.
5. Init Repo is gated to a genuinely uninitialized repository
   (``is_not_initialized_reason``), never a corrupt/mismatched one.
6. ``register()`` keeps binding the full read-only + live-output +
   initialize tool surface the Webview depends on.

Every dispatcher/repo fixture below uses its own ``tmp_path`` so this file
stays parallel-safe (see the Parallel-Tests-First rule): no test shares a
canonical DB, outbox, or dispatcher registry key with another.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
from _vscode_source import extension_source

from aiworkhub import __version__, callback_bridge, core, dashboard_mcp_app, task_store

_TOOL_ROOT = Path(__file__).resolve().parents[1]
_SRC = _TOOL_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

_EXTENSION_JS = extension_source()
_DASHBOARD_MCP_APP_SRC = (_SRC / "aiworkhub" / "dashboard_mcp_app.py").read_text(encoding="utf-8")
_CALLBACK_BRIDGE_SRC = (_SRC / "aiworkhub" / "callback_bridge.py").read_text(encoding="utf-8")

_REPO_ID_RE = re.compile(r"^repo_[a-f0-9]{32}$")


def _slice(source: str, marker: str, span: int) -> str:
    start = source.index(marker)
    return source[start : start + span]


# ---------------------------------------------------------------------------
# 1. MCP health reports exact active repo root, repo_id, storage readiness,
#    server version 0.6.2 -- never repo_root_not_selected once bound.
# ---------------------------------------------------------------------------

def test_health_view_reports_full_identity_after_repo_bind(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    init = task_store.initialize_repository(root)
    assert init["ok"], init
    # The extension always spawns the child with both env vars pointing at
    # the same bound repository (see McpStdioClient._start in extension.js).
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(root))
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_WINDOW_ID", "window_b865_test")

    result = dashboard_mcp_app.health_view()

    assert result["ok"] is True
    assert result.get("error") != "repo_root_not_selected"
    assert result["repo"] == str(root)
    assert result["storage"]["ready"] is True
    assert _REPO_ID_RE.match(result["storage"]["repo_id"])
    assert result["server_version"] == __version__


def test_health_view_accepts_manager_mux_repo_binding(tmp_path, monkeypatch):
    root = tmp_path / "repo_manager_mux"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.delenv("AIWORKHUB_REPO_ROOT", raising=False)
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))

    result = dashboard_mcp_app.health_view()

    assert result["ok"] is True
    assert result["repo"] == str(root)
    assert result["storage"]["ready"] is True
    assert result["server_tool"] == "aiworkhub_dashboard_health"
    assert result["dispatcher"]["ok"] is True


def test_health_view_reports_repo_root_not_selected_before_any_bind(monkeypatch):
    monkeypatch.delenv("AIWORKHUB_REPO_ROOT", raising=False)
    monkeypatch.delenv("AIWORKHUB_REPO", raising=False)
    monkeypatch.setattr(core, "repo_root", lambda: (_ for _ in ()).throw(RuntimeError("repo_root_not_selected")))
    result = dashboard_mcp_app.health_view()
    assert result["ok"] is False
    assert result["error"] == "repo_root_not_selected"


def test_health_view_uses_process_cwd_binding_when_global_mcp_has_no_repo_env(tmp_path, monkeypatch):
    root = tmp_path / "repo_global_mcp_cwd"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.delenv("AIWORKHUB_REPO_ROOT", raising=False)
    monkeypatch.delenv("AIWORKHUB_REPO", raising=False)
    monkeypatch.setattr(core, "repo_root", lambda: root)

    result = dashboard_mcp_app.health_view()

    assert result["ok"] is True
    assert result["repo"] == str(root)
    assert result["storage"]["ready"] is True


# ---------------------------------------------------------------------------
# 2 & 3. Dispatcher convergence per repository + clean stop on
#    switch/deactivate -- exercises the exact core/callback_bridge path the
#    extension calls after every MCP handshake and on repo switch/teardown.
# ---------------------------------------------------------------------------

def test_dispatcher_ensure_started_converges_then_stop_unregisters(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    init = task_store.initialize_repository(root)
    assert init["ok"], init
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(root))
    monkeypatch.setenv("AIWORKHUB_WINDOW_ID", "window_b865_dispatcher")
    # RM-2026-00082: no provider is selected by default; drive a Codex route.
    monkeypatch.setattr(
        core,
        "read_selected_coordinator_target",
        lambda _root=None: {"selected_provider": "codex", "targets": {"codex": {}}},
    )
    try:
        started = core.dispatcher_ensure_started()
        assert started["ok"] is True
        assert started["dispatcher_started"] is True

        # A second "handshake" (tab-deserialize/reload) converges -- never a
        # second thread for the same repository.
        started_again = core.dispatcher_ensure_started()
        assert started_again["dispatcher_started"] is True
        assert callback_bridge.get_dispatcher(root) is not None

        stopped = core.dispatcher_stop()
        assert stopped["ok"] is True
        assert stopped["stopped"] is True
        assert callback_bridge.get_dispatcher(root) is None
    finally:
        callback_bridge.stop_dispatcher(root)


def test_repository_switch_stops_old_dispatcher_never_shares_with_new(tmp_path):
    root_a = tmp_path / "repo_a"
    root_b = tmp_path / "repo_b"
    for root in (root_a, root_b):
        root.mkdir()
        init = task_store.initialize_repository(root)
        assert init["ok"], init
    try:
        dispatcher_a = callback_bridge.ensure_dispatcher(root_a, "codex")
        dispatcher_b = callback_bridge.ensure_dispatcher(root_b, "codex")
        assert dispatcher_a is not dispatcher_b
        assert dispatcher_a.is_running()
        assert dispatcher_b.is_running()

        # selectRepositoryCommand()/getMcpClient() stop the OLD repo's
        # dispatcher explicitly before/while binding the new one -- never
        # leaves it running once the window has moved on.
        assert callback_bridge.stop_dispatcher(root_a) is True
        assert dispatcher_a.is_running() is False
        assert dispatcher_b.is_running() is True
        assert callback_bridge.get_dispatcher(root_a) is None
        assert callback_bridge.get_dispatcher(root_b) is dispatcher_b
    finally:
        callback_bridge.stop_dispatcher(root_a)
        callback_bridge.stop_dispatcher(root_b)


def test_extension_reload_restore_disposes_stale_controller_before_adopting_new_panel():
    # Keep the bounded static check large enough to cover the whole restore
    # function as lifecycle diagnostics grow; character count is not a
    # product invariant, the ordered actions below are.
    body = _slice(_EXTENSION_JS, "function reviveDashboardPanel(", 3600)
    stale_dispose = body.index("panel.__aiworkhubViewState.dispose()")
    adopt_new_panel = body.index("panel = ownedPanel;")
    bind_client = body.index("getDashboardClient(context)")
    first_snapshot = body.index('runBackgroundTask("revived dashboard snapshot", () => pushSnapshot(view))')
    # The stale controller is disposed BEFORE the new panel is adopted, and
    # only then is the repo-bound dashboard process client bound and the
    # first snapshot requested.
    assert stale_dispose < adopt_new_panel < bind_client < first_snapshot


def test_extension_first_snapshot_precedes_background_convergence():
    handshake = _slice(_EXTENSION_JS, "async _handshake()", 1800)
    # The dashboard client delegates convergence to the routing child ...
    dashboard_convergence = _slice(_EXTENSION_JS, "_convergeBackgroundServices() {", 120)
    routing_entry = _slice(_EXTENSION_JS, "function convergeRoutingServicesInBackground()", 400)
    # ... whose own convergence is the routing child's dispatcher/source-graph
    # start-up.
    routing_convergence = _slice(_EXTENSION_JS, "if (this.backgroundConvergencePromise) return", 600)
    # The first snapshot posts a bounded summary before the full payload.
    snapshot = _slice(_EXTENSION_JS, "async function pushSnapshotOnce(view)", 8000)
    # The full-snapshot post itself lives in paintFullSnapshot.
    full_paint = _slice(
        _EXTENSION_JS, "function paintFullSnapshot(view, client, payload, options)", 600
    )
    assert "this._convergeBackgroundServices()" not in handshake
    assert "convergeRoutingServicesInBackground();" in dashboard_convergence
    assert routing_entry.index("client.ensureStarted()") < routing_entry.index(
        "client._convergeBackgroundServices()"
    )
    assert "this.ensureDispatcherStarted(5000)" in routing_convergence
    assert "type: OUTBOUND_TYPES.snapshot," in full_paint
    summary_post = snapshot.index("type: OUTBOUND_TYPES.snapshotSummary")
    full_post = snapshot.index("paintFullSnapshot(view, client, payload, { requestSeq })")
    assert summary_post < full_post
    # NF-2026-02966: ensure_started no longer runs from the snapshot push path
    # (pushSnapshotOnce, pushSnapshotNoRetry or the paint); its own timer starts
    # background convergence once a snapshot has painted.
    push_paths = _slice(_EXTENSION_JS, "function paintFullSnapshot(", 900) + snapshot
    assert "_convergeBackgroundServices()" not in push_paths
    assert "_convergeBackgroundServices()" not in _slice(
        _EXTENSION_JS, "async function pushSnapshotNoRetry(", 1500
    )
    tick = _slice(_EXTENSION_JS, "function runBackgroundConvergenceTick()", 400)
    assert "convergeBackgroundServicesOnce(backgroundConvergenceClient)" in tick
    timer = _slice(_EXTENSION_JS, "const backgroundConvergenceTimer = createRearmingTimer(", 120)
    assert "runBackgroundConvergenceTimerTick," in timer
    timer_tick = _slice(_EXTENSION_JS, "function runBackgroundConvergenceTimerTick()", 250)
    assert "convergeBackgroundServicesOnce(backgroundConvergenceClient" in timer_tick


def test_extension_deactivate_stops_dispatcher_before_terminating_child():
    body = _slice(_EXTENSION_JS, "async function deactivate()", 1500)
    assert "stopDispatcherThenTerminate" in body


def test_extension_stop_dispatcher_then_terminate_orders_dispatcher_stop_before_kill():
    body = _slice(_EXTENSION_JS, "async stopDispatcherThenTerminate(", 900)
    stop_tool_index = body.index("DISPATCHER_TOOLS.stop")
    kill_index = body.index("this.stop(")
    assert stop_tool_index < kill_index, (
        "the dispatcher must be told to stop (freeing any nested app-server "
        "subprocess) before the outer MCP child is killed, or the nested "
        "process is orphaned"
    )


def test_extension_repo_switch_stops_old_client_dispatcher_before_rebinding():
    get_client_body = _slice(_EXTENSION_JS, "function getMcpClient(context)", 1500)
    assert "stopDispatcherThenTerminate" in get_client_body

    select_repo_body = _slice(_EXTENSION_JS, "async function selectRepositoryCommand()", 2400)
    assert "stopDispatcherThenTerminate" in select_repo_body


def test_extension_never_spawns_a_second_child_while_one_is_live():
    # DashboardProcessClient.ensureStarted is the only ``async ensureStarted``;
    # the routing McpStdioClient's is a plain method with its own guards.
    body = _slice(_EXTENSION_JS, "async ensureStarted() {", 700)
    live_child_guard = body.index("if (this.child) return;")
    pending_start_guard = body.index("if (this.startPromise) return this.startPromise;")
    spawn = body.index("this._spawn()")
    # A live child returns early, a start already in flight is shared, and
    # only after both guards may a new child be spawned.
    assert live_child_guard < pending_start_guard < spawn


# ---------------------------------------------------------------------------
# 4. Only .aiworkhub is ever read/created -- .aiworkinghub never appears.
# ---------------------------------------------------------------------------

def test_extension_only_reads_aiworkhub_never_the_legacy_aiworkinghub_path():
    assert ".aiworkinghub" not in _EXTENSION_JS
    assert '".aiworkhub"' in _EXTENSION_JS


def test_backend_never_references_the_legacy_aiworkinghub_path():
    assert ".aiworkinghub" not in _DASHBOARD_MCP_APP_SRC
    assert ".aiworkinghub" not in _CALLBACK_BRIDGE_SRC


def test_initialize_view_bootstraps_in_place_never_a_legacy_or_cross_repo_import():
    marker = "def initialize_view("
    start = _DASHBOARD_MCP_APP_SRC.index(marker)
    end = _DASHBOARD_MCP_APP_SRC.index("\n\n\n", start)
    body = _DASHBOARD_MCP_APP_SRC[start:end]
    assert "repository_bootstrap.initialize_repository_full" in body
    for forbidden in ("import_legacy", "migrate_legacy", "copy_from_other_repo", ".aiworkinghub"):
        assert forbidden not in body


# ---------------------------------------------------------------------------
# 5. Init Repo stays gated to a genuinely uninitialized repository.
# ---------------------------------------------------------------------------

def test_is_not_initialized_reason_true_only_for_never_initialized():
    assert dashboard_mcp_app.is_not_initialized_reason("manifest_invalid:manifest_missing:/x/.aiworkhub/project.json") is True
    for corrupt_reason in (
        "manifest_invalid:repo_id_mismatch",
        "manifest_invalid:repository_root_unavailable:/x",
        "registry_repo_id_mismatch",
        "canonical_db_missing",
        "canonical_db_corrupt",
        "quick_check_failed:corrupt",
        "",
    ):
        assert dashboard_mcp_app.is_not_initialized_reason(corrupt_reason) is False


def test_health_view_flags_not_initialized_only_for_a_genuinely_never_initialized_repo(tmp_path, monkeypatch):
    never_initialized = tmp_path / "never_initialized"
    never_initialized.mkdir()
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(never_initialized))
    result = dashboard_mcp_app.health_view()
    assert result["ok"] is False
    assert result["storage"]["not_initialized"] is True


def test_health_view_never_flags_not_initialized_for_a_directory_that_does_not_exist(tmp_path, monkeypatch):
    # A missing/unresolvable root is a different, real failure -- never the
    # "click Init Repo" recommendation a genuinely fresh repository gets.
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(tmp_path / "does_not_exist"))
    result = dashboard_mcp_app.health_view()
    assert result["ok"] is False
    assert result["storage"]["not_initialized"] is False


def test_extension_init_repo_button_stays_inside_the_hidden_uninitialized_alert():
    marker = 'id="uninitialized-alert"'
    idx = _EXTENSION_JS.index(marker)
    section_start = _EXTENSION_JS.rindex("<section", 0, idx)
    section_end = _EXTENSION_JS.index("</section>", idx)
    section = _EXTENSION_JS[section_start:section_end]
    assert "hidden" in section
    assert 'id="initialize-button"' in section


# ---------------------------------------------------------------------------
# 6. register() keeps binding the full tool surface the Webview depends on.
# ---------------------------------------------------------------------------

def test_register_still_binds_dispatcher_dependent_readonly_and_initialize_tools():
    assert dashboard_mcp_app.READONLY_TOOL_NAMES == (
        "aiworkhub_dashboard_snapshot",
        "aiworkhub_dashboard_task_detail",
        "aiworkhub_dashboard_health",
    )
    assert dashboard_mcp_app.LIVE_OUTPUT_TOOL_NAME == "aiworkhub_dashboard_task_live_output"
    assert dashboard_mcp_app.INITIALIZE_TOOL_NAME == "aiworkhub_dashboard_initialize"


def test_extension_dispatcher_tools_match_the_python_server_contract():
    assert 'ensureStarted: "aiworkhub_dispatcher_ensure_started"' in _EXTENSION_JS
    assert 'health: "aiworkhub_dispatcher_health"' in _EXTENSION_JS
    assert 'stop: "aiworkhub_dispatcher_stop"' in _EXTENSION_JS


# ---------------------------------------------------------------------------
# 7. OpenCode's application-global MCP registration never carries a
#    repository path -- the same core.repo_root() precedence Codex and
#    Claude already rely on binds an OpenCode-launched MCP child from its own
#    process cwd, and an explicit workspace-local binding still fails closed
#    on a mismatch rather than silently crossing repositories.
# ---------------------------------------------------------------------------

def test_opencode_global_mcp_entry_never_persists_repository_identity_keys():
    body = _slice(_EXTENSION_JS, "function repairOpencodeConfigJsonObject(", 3200)
    assert "OPENCODE_REPO_IDENTITY_ENV_KEYS" in body
    assert "delete environment[key]" in body
    keys_block = _slice(_EXTENSION_JS, "const OPENCODE_REPO_IDENTITY_ENV_KEYS = Object.freeze([", 200)
    for key in ("AIWORKHUB_REPO_ROOT", "AIWORKHUB_REPO", "AIWORKHUB_REPO_ID"):
        assert f'"{key}"' in keys_block


def test_opencode_global_mcp_repair_strips_every_owned_entry_and_names_the_canonical_one():
    # The legacy names "aiworkhub" and "aiworkhub_ultrafast" are owned;
    # "awh" is recognized separately. Repair sanitizes all owned entries but
    # repoints only the canonical awh entry, regardless of JSON object order.
    # The behavioral regression lives in test_opencode_workforce_integration.py.
    body = _slice(_EXTENSION_JS, "function repairOpencodeConfigJsonObject(", 3200)
    loop_start = body.index("for (const [name, entry] of Object.entries(servers)) {")
    loop_end = body.index("\n  }\n", loop_start)
    loop_body = body[loop_start:loop_end]
    assert "break" not in loop_body
    assert "ownedName" not in body
    assert "const name = CANONICAL_OPENCODE_MCP_SERVER_NAME;" in body


def test_extension_expected_mcp_package_version_tracks_the_canonical_release_version():
    # src/aiworkhub/_version.py is the single source of truth; a drifting
    # projection here makes the extension refuse the installed MCP package at
    # preflight (see scripts/release_metadata.py).
    assert f'const EXPECTED_MCP_PACKAGE_VERSION = "{__version__}";' in _EXTENSION_JS


def test_opencode_registration_runs_at_activation_before_workspace_repair():
    body = _slice(_EXTENSION_JS, 'debugTrace("activation.config_repair.begin");', 400)
    codex_index = body.index("ensureCodexStableMcpRegistered(context)")
    opencode_index = body.index("ensureOpencodeMcpRegistered(context)")
    workspace_index = body.index("ensureWorkspaceMcpConfigsRepaired(context)")
    assert codex_index < opencode_index < workspace_index


def test_opencode_process_launched_in_repository_b_binds_mcp_to_b_even_though_registration_predates_it(
    tmp_path, monkeypatch
):
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    for root in (repo_a, repo_b):
        root.mkdir()
        assert task_store.initialize_repository(root)["ok"]

    # The global OpenCode registration is written once, while repository A is
    # active, and -- unlike the workspace-local Claude/.mcp.json entry -- it
    # never bakes AIWORKHUB_REPO_ROOT/AIWORKHUB_REPO/AIWORKHUB_REPO_ID into the
    # entry (see repairOpencodeConfigJsonObject in extension.js). A later
    # OpenCode process therefore always resolves its own cwd through the real
    # production resolver, never whatever repository happened to be active
    # when the registration file was first written. This exercises the
    # actual cwd-walking resolver (no monkeypatch of resolve_repository_root
    # itself), which is what proves cwd precedence rather than assuming it.
    monkeypatch.delenv("AIWORKHUB_REPO_ROOT", raising=False)
    monkeypatch.delenv("AIWORKHUB_REPO", raising=False)
    # Neutralize the two precedence tiers that sit between the env binding and
    # the cwd resolver -- a process-local manager switch and a live Codex chat
    # route -- so this asserts the cwd tier and nothing else. The production
    # resolver itself (repository_state.resolve_repository_root, reached through
    # core.repo_root) is deliberately NOT patched: it is the behavior under test.
    monkeypatch.setattr(core, "_PROCESS_REPO_ROOT_OVERRIDE", None, raising=False)
    monkeypatch.setattr(core, "_implicit_codex_repository_root", lambda: None)

    monkeypatch.chdir(repo_b)
    assert core.repo_root() == repo_b.resolve()

    # Same process, same application-global registration: the binding follows
    # the cwd, so an OpenCode session started in repository A binds to A.
    monkeypatch.chdir(repo_a)
    assert core.repo_root() == repo_a.resolve()


def test_explicit_workspace_local_opencode_binding_is_immutable_and_fails_closed_on_mismatch(
    tmp_path, monkeypatch
):
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    for root in (repo_a, repo_b):
        root.mkdir()
        assert task_store.initialize_repository(root)["ok"]

    # An explicitly workspace-local OpenCode project config (mirroring Claude
    # Code's .mcp.json, which repairClaudeMcpConfigObject bakes a repository
    # path into on purpose) sets both env vars to the SAME repository -- that
    # binding is immutable and must never be silently overridden.
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(repo_a))
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo_a))
    assert core.repo_root() == repo_a.resolve()

    # A mismatched pair -- as if a stale/foreign binding crossed repositories
    # -- fails closed with a named error instead of silently picking one.
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo_b))
    with pytest.raises(RuntimeError, match="repo_root_env_mismatch"):
        core.repo_root()
