from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from aiworkhub import (
    model_settings,
    repo_policy,
    runtime_adapters,
    source_graph_daemon,
    task_reconciler,
    worker_workspace,
)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".aiworkhub/config").mkdir(parents=True)
    (root / ".aiworkhub/project.json").write_text("{}\n", encoding="utf-8")
    return root


def _common(monkeypatch, *, graph: dict[str, object]) -> None:
    monkeypatch.setattr(
        repo_policy.task_store,
        "storage_readiness",
        lambda _root: SimpleNamespace(ready=True, reason="ready", repo_id="repo_test"),
    )
    monkeypatch.setattr(repo_policy.source_graph_daemon, "daemon_health", lambda _root: graph)
    monkeypatch.setattr(
        repo_policy.task_store,
        "callback_bridge_health",
        lambda _root: {"ok": True, "backlog_count": 0, "retry_count": 0},
    )
    monkeypatch.setattr(
        repo_policy.worker_workspace,
        "finalization_preflight_probe_nonblocking",
        lambda _root, _adapter: {
            "ok": True,
            "status": "ready",
            "reason": "",
            "phase": "preflight_finalization",
        },
    )
    # The aggregate now consults reconciler authority as its own evidence
    # source, and an UNMEASURED reconciler degrades it on purpose. These
    # fixtures are about provider-route coverage and finalization, so hand
    # them a measured, healthy reconciler and leave each test's subject alone.
    monkeypatch.setattr(
        task_reconciler,
        "reconciler_health",
        lambda _root: {
            "ok": True,
            "running": True,
            "authority_state": "active_owner",
            "active_owner": True,
        },
    )


def _ready_graph() -> dict[str, object]:
    return {
        "ok": True,
        "status": source_graph_daemon.STATUS_READY,
        "running": True,
        "registered": True,
        "readable_generation": True,
        "last_success_at": "2026-08-03T12:00:00+00:00",
        "stale_reason": "",
        "build_revision": "aiworkhub.source_graph.semantic.v5",
        "files_seen": 3,
    }


def test_cli_adapter_is_not_launchable_without_enforceable_sandbox(monkeypatch, tmp_path):
    root = _root(tmp_path)
    _common(monkeypatch, graph=_ready_graph())

    def unavailable() -> str:
        raise worker_workspace.WorkspaceError("secure_sandbox_unavailable")

    monkeypatch.setattr(repo_policy.worker_workspace, "select_sandbox_backend", unavailable)
    monkeypatch.setattr(
        repo_policy.runtime_adapters,
        "resolve_executable",
        lambda adapter_id: runtime_adapters.ExecutableResolution(adapter_id, "/bin/x", True, ""),
    )
    report = repo_policy.build_preflight(root, adapter_id="claude_cli")
    by_adapter = {item["adapter_id"]: item for item in report["providers"]}
    assert report["ok"] is False
    assert "selected_adapter_not_launchable" in report["errors"]
    assert by_adapter["claude_cli"]["status"] == "sandbox_unavailable"
    assert report["sandbox"]["enforceable"] is False


def test_ready_vscode_lm_route_does_not_require_subprocess_sandbox(monkeypatch, tmp_path):
    root = _root(tmp_path)
    _common(monkeypatch, graph=_ready_graph())
    monkeypatch.setattr(repo_policy, "_is_windows_host", lambda: False)
    monkeypatch.setattr(
        repo_policy.worker_workspace,
        "select_sandbox_backend",
        lambda: (_ for _ in ()).throw(worker_workspace.WorkspaceError("unavailable")),
    )
    monkeypatch.setattr(
        repo_policy.runtime_adapters,
        "resolve_executable",
        lambda adapter_id: runtime_adapters.ExecutableResolution(adapter_id, "/bin/code", True, ""),
    )
    monkeypatch.setattr(
        repo_policy.vscode_lm_bridge,
        "bridge_readiness",
        lambda *args, **kwargs: {
            "launchable": True,
            "blocker_reason": "",
            "access_observed": True,
            "consent_required": False,
        },
    )
    report = repo_policy.build_preflight(root, adapter_id=runtime_adapters.VSCODE_LM_ADAPTER)
    by_adapter = {item["adapter_id"]: item for item in report["providers"]}
    assert "selected_adapter_not_launchable" not in report["errors"]
    assert by_adapter[runtime_adapters.VSCODE_LM_ADAPTER]["launchable"] is True
    assert by_adapter[runtime_adapters.VSCODE_LM_ADAPTER]["sandbox_backend"] == "vscode_lm_in_process"
    assert report["sandbox"]["enforceable"] is True
    assert report["sandbox"]["backend"] == "vscode_lm_in_process"
    assert report["sandbox"]["native_cli_enforceable"] is False
    assert report["provider_summary"]["launchable_route_count"] >= 1
    assert report["ok"] is True
    assert report["status"] == "degraded"
    assert report["provider_summary"]["coverage_status"] == "degraded"
    assert report["provider_summary"]["unavailable_route_count"] >= 1
    assert report["provider_summary"]["unavailable_routes"]
    assert all(
        item["adapter_id"] and item["status"] and item["reason"]
        for item in report["provider_summary"]["unavailable_routes"]
    )


def test_windows_platform_exclusions_do_not_degrade_ready_editor_routes(monkeypatch, tmp_path):
    root = _root(tmp_path)
    report = _ready_editor_preflight(monkeypatch, root)
    summary = report["provider_summary"]

    assert report["ok"] is True
    assert report["status"] == "ready"
    assert report["warnings"] == []
    assert summary["coverage_status"] == "full"
    assert summary["eligible_route_count"] == 3
    assert summary["launchable_route_count"] == 3
    assert summary["unavailable_route_count"] == 0
    assert summary["excluded_route_count"] == 6
    assert summary["coverage_ratio"] == 1.0
    assert all(item["exclusion"] == "platform" for item in summary["excluded_routes"])


def test_repository_disabled_route_is_excluded_from_preflight_coverage(
    monkeypatch, tmp_path,
):
    root = _root(tmp_path)
    _common(monkeypatch, graph=_ready_graph())
    model_settings.update(
        root,
        provider="zhipu",
        adapter="glm_copilot_cli",
        enabled=False,
        expected_revision=0,
    )
    monkeypatch.setattr(repo_policy, "_is_windows_host", lambda: False)
    monkeypatch.setattr(
        repo_policy.worker_workspace,
        "select_sandbox_backend",
        lambda: "bubblewrap",
    )
    monkeypatch.setattr(
        repo_policy.runtime_adapters,
        "resolve_executable",
        lambda adapter_id: runtime_adapters.ExecutableResolution(
            adapter_id,
            "/bin/x" if adapter_id != "glm_copilot_cli" else "",
            adapter_id != "glm_copilot_cli",
            "" if adapter_id != "glm_copilot_cli" else "credential_absent",
        ),
    )
    monkeypatch.setattr(
        repo_policy.vscode_lm_bridge,
        "bridge_readiness",
        lambda *args, **kwargs: {
            "launchable": True,
            "blocker_reason": "",
            "access_observed": True,
        },
    )

    report = repo_policy.build_preflight(root)
    by_adapter = {item["adapter_id"]: item for item in report["providers"]}

    assert by_adapter["glm_copilot_cli"]["coverage_required"] is False
    assert by_adapter["glm_copilot_cli"]["launchable"] is False
    assert by_adapter["glm_copilot_cli"]["status"] == "repository_model_policy_disabled"
    assert not any(
        item["adapter_id"] == "glm_copilot_cli"
        for item in report["provider_summary"]["unavailable_routes"]
    )
    assert any(
        item["adapter_id"] == "glm_copilot_cli"
        and item["exclusion"] == "repository_model_policy"
        for item in report["provider_summary"]["excluded_routes"]
    )


def test_windows_finalization_probe_blocks_false_ready(monkeypatch, tmp_path):
    root = _root(tmp_path)
    _common(monkeypatch, graph=_ready_graph())
    monkeypatch.setattr(repo_policy, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        repo_policy.worker_workspace,
        "finalization_preflight_probe_nonblocking",
        lambda _root, _adapter: {
            "ok": False,
            "status": "blocked",
            "reason": "worker_finalization_timeout:command=git diff",
            "phase": "preflight_finalization",
        },
    )
    monkeypatch.setattr(
        repo_policy.worker_workspace, "select_sandbox_backend", lambda: "windows"
    )
    monkeypatch.setattr(
        repo_policy.runtime_adapters,
        "resolve_executable",
        lambda adapter_id: runtime_adapters.ExecutableResolution(
            adapter_id, "/bin/x", True, ""
        ),
    )
    monkeypatch.setattr(
        repo_policy.vscode_lm_bridge,
        "bridge_readiness",
        lambda *args, **kwargs: {
            "launchable": True,
            "blocker_reason": "",
            "access_observed": True,
            "consent_required": False,
        },
    )

    report = repo_policy.build_preflight(root)

    assert report["ok"] is False
    assert report["status"] == "blocked"
    assert "worker_finalization_not_ready" in report["errors"]
    assert report["worker_finalization"]["phase"] == "preflight_finalization"
    assert "git diff" in report["worker_finalization"]["reason"]


def test_windows_cold_finalization_probe_warms_without_transient_blocked(
    monkeypatch, tmp_path
):
    root = _root(tmp_path)
    _common(monkeypatch, graph=_ready_graph())
    monkeypatch.setattr(repo_policy, "_is_windows_host", lambda: True)
    responses = iter(
        [
            {
                "ok": False,
                "status": "probing",
                "reason": "worker_finalization_probe_started",
                "phase": "preflight_finalization",
            },
            {
                "ok": True,
                "status": "ready",
                "reason": "",
                "phase": "preflight_finalization",
                "duration_ms": 320,
            },
        ]
    )
    monkeypatch.setattr(
        repo_policy.worker_workspace,
        "finalization_preflight_probe_nonblocking",
        lambda _root, _adapter: next(responses),
    )
    monkeypatch.setattr(
        repo_policy.worker_workspace, "select_sandbox_backend", lambda: "windows"
    )
    monkeypatch.setattr(
        repo_policy.runtime_adapters,
        "resolve_executable",
        lambda adapter_id: runtime_adapters.ExecutableResolution(
            adapter_id, "/bin/x", True, ""
        ),
    )
    monkeypatch.setattr(
        repo_policy.vscode_lm_bridge,
        "bridge_readiness",
        lambda *args, **kwargs: {
            "launchable": True,
            "blocker_reason": "",
            "access_observed": True,
            "consent_required": False,
        },
    )

    report = repo_policy.build_preflight(root)

    assert report["ok"] is True
    assert report["status"] == "ready"
    assert "worker_finalization_not_ready" not in report["errors"]
    assert report["worker_finalization"]["duration_ms"] == 320


def test_zero_launchable_routes_is_a_global_preflight_blocker(monkeypatch, tmp_path):
    root = _root(tmp_path)
    _common(monkeypatch, graph=_ready_graph())
    monkeypatch.setattr(
        repo_policy.worker_workspace,
        "select_sandbox_backend",
        lambda: (_ for _ in ()).throw(worker_workspace.WorkspaceError("unavailable")),
    )
    monkeypatch.setattr(
        repo_policy.runtime_adapters,
        "resolve_executable",
        lambda adapter_id: runtime_adapters.ExecutableResolution(
            adapter_id, "", False, "executable_absent"
        ),
    )
    monkeypatch.setattr(
        repo_policy.vscode_lm_bridge,
        "bridge_readiness",
        lambda *args, **kwargs: {
            "launchable": False,
            "blocker_reason": "bridge_unavailable",
            "access_observed": False,
        },
    )

    report = repo_policy.build_preflight(root)

    assert report["ok"] is False
    assert report["status"] == "blocked"
    assert "no_launchable_provider_routes" in report["errors"]
    assert report["provider_summary"]["coverage_status"] == "blocked"
    assert report["provider_summary"]["launchable_route_count"] == 0


def test_visible_vscode_lm_route_reports_consent_required_without_global_blocker(monkeypatch, tmp_path):
    root = _root(tmp_path)
    _common(monkeypatch, graph=_ready_graph())
    monkeypatch.setattr(
        repo_policy.worker_workspace,
        "select_sandbox_backend",
        lambda: (_ for _ in ()).throw(worker_workspace.WorkspaceError("unavailable")),
    )
    monkeypatch.setattr(
        repo_policy.runtime_adapters,
        "resolve_executable",
        lambda adapter_id: runtime_adapters.ExecutableResolution(adapter_id, "/bin/code", True, ""),
    )
    monkeypatch.setattr(
        repo_policy.vscode_lm_bridge,
        "bridge_readiness",
        lambda *args, **kwargs: {
            "launchable": True,
            "blocker_reason": "",
            "access_observed": False,
            "consent_required": True,
            "access_state": "not_granted",
        },
    )

    report = repo_policy.build_preflight(root, adapter_id=runtime_adapters.VSCODE_LM_ADAPTER)
    selected = report["selected_adapter"]

    assert report["ok"] is True
    assert selected["launchable"] is True
    assert selected["access_observed"] is False
    assert selected["status"] == "consent_required"
    assert selected["access_state"] == "not_granted"


def test_source_graph_requires_success_identity_not_only_ready_label(monkeypatch, tmp_path):
    root = _root(tmp_path)
    graph = _ready_graph()
    graph["last_success_at"] = ""
    graph["build_revision"] = ""
    _common(monkeypatch, graph=graph)
    monkeypatch.setattr(repo_policy.worker_workspace, "select_sandbox_backend", lambda: "bubblewrap")
    report = repo_policy.build_preflight(root)
    assert "source_graph_not_ready" in report["errors"]
    assert report["source_graph"]["ready_for_code"] is False


def test_source_graph_stopped_fence_blocks_old_readable_generation(
    monkeypatch, tmp_path,
):
    root = _root(tmp_path)
    graph = _ready_graph()
    graph.update(
        {
            "status": source_graph_daemon.STATUS_STOPPED,
            "running": True,
            "last_error": "build_start_fenced",
            "writer_state": "active",
            "refresh_job": {"state": "failed", "error": "build_start_fenced"},
        }
    )
    _common(monkeypatch, graph=graph)
    monkeypatch.setattr(
        repo_policy.worker_workspace, "select_sandbox_backend", lambda: "bubblewrap"
    )

    report = repo_policy.build_preflight(root)

    assert "source_graph_not_ready" in report["errors"]
    assert report["source_graph"]["ready_for_code"] is False
    assert report["source_graph"]["refreshable_for_code"] is False
    assert report["source_graph"]["last_error"] == "build_start_fenced"


def test_source_graph_latest_failed_refresh_blocks_ready_label(monkeypatch, tmp_path):
    root = _root(tmp_path)
    graph = _ready_graph()
    graph["refresh_job"] = {"state": "failed", "error": "refresh failed"}
    _common(monkeypatch, graph=graph)
    monkeypatch.setattr(
        repo_policy.worker_workspace, "select_sandbox_backend", lambda: "bubblewrap"
    )

    report = repo_policy.build_preflight(root)

    assert "source_graph_not_ready" in report["errors"]
    assert report["source_graph"]["ready_for_code"] is False
    assert report["source_graph"]["refreshable_for_code"] is False


def test_source_graph_fresh_standby_generation_is_ready_for_code(monkeypatch, tmp_path):
    root = _root(tmp_path)
    graph = _ready_graph()
    graph["status"] = source_graph_daemon.STATUS_STANDBY
    graph["readable_generation"] = True
    _common(monkeypatch, graph=graph)
    monkeypatch.setattr(repo_policy.worker_workspace, "select_sandbox_backend", lambda: "bubblewrap")

    report = repo_policy.build_preflight(root)

    assert "source_graph_not_ready" not in report["errors"]
    assert report["source_graph"]["ready_for_code"] is True


def test_source_graph_fresh_readable_generation_remains_ready_while_indexing(
    monkeypatch, tmp_path,
):
    root = _root(tmp_path)
    graph = _ready_graph()
    graph["status"] = source_graph_daemon.STATUS_INDEXING
    _common(monkeypatch, graph=graph)
    monkeypatch.setattr(
        repo_policy.worker_workspace, "select_sandbox_backend", lambda: "bubblewrap"
    )

    report = repo_policy.build_preflight(root)

    assert "source_graph_not_ready" not in report["errors"]
    assert report["source_graph"]["ready_for_code"] is True


def test_windows_preflight_and_its_projections_name_one_appcontainer_cause(
    monkeypatch, tmp_path,
):
    """NF-2026-00876: row, sandbox block and summary must state one cause.

    A native CLI row that published only the legacy blocker code, beside a
    sandbox block that published the raw selection error, left an operator
    reconciling two different answers to the same question -- and neither of
    them said whether this host cannot build an AppContainer or whether the
    execution path was simply never wired to one.
    """

    root = _root(tmp_path)
    _common(monkeypatch, graph=_ready_graph())
    monkeypatch.setattr(repo_policy, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        repo_policy.worker_workspace,
        "select_sandbox_backend",
        lambda: (_ for _ in ()).throw(
            worker_workspace.WorkspaceError(
                "windows_appcontainer_sandbox_unavailable:execution_path_not_wired"
            )
        ),
    )
    monkeypatch.setattr(
        repo_policy.runtime_adapters,
        "resolve_executable",
        lambda adapter_id: runtime_adapters.ExecutableResolution(adapter_id, "/bin/x", True, ""),
    )
    monkeypatch.setattr(
        repo_policy.vscode_lm_bridge,
        "bridge_readiness",
        lambda *args, **kwargs: {
            "launchable": True,
            "blocker_reason": "",
            "access_observed": True,
        },
    )

    report = repo_policy.build_preflight(root)
    by_adapter = {item["adapter_id"]: item for item in report["providers"]}
    native = by_adapter["claude_cli"]

    # Fail-closed is unchanged; only the diagnosis got better.
    assert native["launchable"] is False
    assert native["platform_excluded"] is True
    assert native["reason"] == runtime_adapters.WINDOWS_NATIVE_CLI_REQUIRES_APPCONTAINER
    assert (
        native["sandbox_unavailable_cause"]
        == repo_policy.SANDBOX_CAUSE_EXECUTION_PATH_NOT_WIRED
    )
    # The global sandbox block names the same measured cause as the row...
    assert report["sandbox"]["native_cli_cause"] == native["sandbox_unavailable_cause"]
    # ...and so does the summary projection a workforce reader consumes.
    projected = {
        row["adapter_id"]: row
        for row in report["provider_summary"]["excluded_routes"]
    }
    assert projected["claude_cli"]["cause"] == native["sandbox_unavailable_cause"]
    assert projected["claude_cli"]["blocker_code"] == native["sandbox_blocker_code"]
    # The editor-hosted route is untouched by the native CLI refusal.
    editor = by_adapter[runtime_adapters.GLM_VSCODE_LM_ADAPTER]
    assert editor["launchable"] is True
    assert editor["sandbox_backend"] == "vscode_lm_in_process"
    assert editor["sandbox_unavailable_cause"] == ""


def test_a_shared_selection_family_reads_the_same_on_windows_and_off_it(
    monkeypatch, tmp_path,
):
    """NF-2026-00876 rework: the platform must not change a shared diagnosis.

    ``select_sandbox_backend`` reads the environment on every host, so
    ``invalid_sandbox_backend:<env value>`` is the SAME refusal on both. The
    Windows derivation answered it with ``selection_cause_unrecognized`` while
    the POSIX one named the family, so a Windows operator was told strictly
    less about an identical error -- and the environment value was the only
    part that ever needed dropping.
    """

    leaked = "s3cret-backend-name-from-the-environment"

    def _report(*, windows: bool, name: str) -> dict:
        root = _root(tmp_path / name)
        _common(monkeypatch, graph=_ready_graph())
        monkeypatch.setattr(repo_policy, "_is_windows_host", lambda: windows)
        monkeypatch.setattr(
            repo_policy.worker_workspace,
            "select_sandbox_backend",
            lambda: (_ for _ in ()).throw(
                worker_workspace.WorkspaceError(
                    f"{repo_policy.SANDBOX_FAMILY_INVALID_BACKEND}:{leaked}"
                )
            ),
        )
        monkeypatch.setattr(
            repo_policy.runtime_adapters,
            "resolve_executable",
            lambda adapter_id: runtime_adapters.ExecutableResolution(
                adapter_id, "/bin/x", True, ""
            ),
        )
        monkeypatch.setattr(
            repo_policy.vscode_lm_bridge,
            "bridge_readiness",
            lambda *args, **kwargs: {
                "launchable": True,
                "blocker_reason": "",
                "access_observed": True,
            },
        )
        return repo_policy.build_preflight(root)

    windows_report = _report(windows=True, name="windows_family")
    posix_report = _report(windows=False, name="posix_family")
    windows_row = {
        item["adapter_id"]: item for item in windows_report["providers"]
    }["claude_cli"]
    posix_row = {
        item["adapter_id"]: item for item in posix_report["providers"]
    }["claude_cli"]

    assert (
        windows_row["sandbox_unavailable_cause"]
        == repo_policy.SANDBOX_FAMILY_INVALID_BACKEND
    )
    assert (
        windows_row["sandbox_unavailable_cause"]
        == posix_row["sandbox_unavailable_cause"]
    )
    assert (
        windows_row["sandbox_unavailable_detail"]
        == posix_row["sandbox_unavailable_detail"]
    )
    # Row and global block still answer with one measurement, on both hosts.
    for report, row in ((windows_report, windows_row), (posix_report, posix_row)):
        block = report["sandbox"]
        assert block["native_cli_cause"] == row["sandbox_unavailable_cause"]
        assert block["native_cli_reason"] == row["sandbox_unavailable_detail"]
        assert block["native_cli_enforceable"] is False
        assert leaked not in json.dumps(report, sort_keys=True, default=str)

    # Naming the family never relaxes admission, and the two hosts keep their
    # distinct blocker codes: Windows excludes the route on platform grounds,
    # a POSIX host could run it the moment a sandbox exists.
    assert windows_row["launchable"] is False
    assert posix_row["launchable"] is False
    assert windows_row["platform_excluded"] is True
    assert posix_row["platform_excluded"] is False
    assert (
        windows_row["sandbox_blocker_code"]
        == runtime_adapters.WINDOWS_NATIVE_CLI_REQUIRES_APPCONTAINER
    )
    assert (
        posix_row["sandbox_blocker_code"]
        == repo_policy.SANDBOX_BLOCKER_ENFORCEABLE_SANDBOX_UNAVAILABLE
    )


def _ready_editor_preflight(monkeypatch, root: Path) -> dict:
    _common(monkeypatch, graph=_ready_graph())
    monkeypatch.setattr(repo_policy, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        repo_policy.worker_workspace,
        "select_sandbox_backend",
        lambda: (_ for _ in ()).throw(
            worker_workspace.WorkspaceError("windows_appcontainer_sandbox_unavailable")
        ),
    )
    monkeypatch.setattr(
        repo_policy.runtime_adapters,
        "resolve_executable",
        lambda adapter_id: runtime_adapters.ExecutableResolution(
            adapter_id, "/bin/x", True, ""
        ),
    )
    monkeypatch.setattr(
        repo_policy.vscode_lm_bridge,
        "bridge_readiness",
        lambda *args, **kwargs: {
            "launchable": True,
            "blocker_reason": "",
            "access_observed": True,
            "consent_required": False,
        },
    )
    return repo_policy.build_preflight(root)


def test_preflight_reports_toolchain_registry_without_adding_errors(monkeypatch, tmp_path):
    """NF-2026-02513: the registry block is informational, absent or invalid."""

    root = _root(tmp_path)
    absent = _ready_editor_preflight(monkeypatch, root)
    assert absent["toolchain_registry"]["state"] == "absent"
    assert absent["toolchain_registry"]["path"] == ".aiworkhub/config/toolchains.json"
    assert absent["toolchain_registry"]["schema"] == "aiworkhub.toolchains.v1"
    assert absent["ok"] is True and absent["status"] == "ready"

    (root / ".aiworkhub/config/toolchains.json").write_text(
        json.dumps({"schema_id": "wrong", "toolchains": {}}), encoding="utf-8"
    )
    invalid = _ready_editor_preflight(monkeypatch, root)
    assert invalid["toolchain_registry"]["state"] == "invalid"
    assert invalid["toolchain_registry"]["reason"] == "toolchain_registry_invalid:schema_id_mismatch"
    assert invalid["ok"] is True and invalid["status"] == "ready"
    assert invalid["errors"] == absent["errors"]
