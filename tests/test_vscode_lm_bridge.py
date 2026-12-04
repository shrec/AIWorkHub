from __future__ import annotations

import hashlib
import json
import os
import threading
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from aiworkhub import (
    platform_io,
    process_launcher,
    quality_reviewer,
    repository_state,
    task_store,
    vscode_lm_bridge,
    vscode_lm_worker,
    worker_ai_tools_mcp,
)


def test_vscode_lm_bridge_uses_canonical_platform_io_helpers() -> None:
    assert vscode_lm_bridge.chmod_fd is platform_io.chmod_fd
    assert vscode_lm_bridge.chmod_path is platform_io.chmod_path
    assert vscode_lm_bridge.posix_path_modes_supported is platform_io.posix_path_modes_supported


def test_atomic_json_skips_redundant_chmod_in_restricted_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "private" / "request.json"

    def denied(*_args, **_kwargs):
        raise PermissionError("sandbox denies chmod")

    monkeypatch.setattr(vscode_lm_bridge.os, "chmod", denied)
    monkeypatch.setattr(vscode_lm_bridge, "chmod_fd", denied)
    vscode_lm_bridge._atomic_json(target, {"text": "ქართული → UTF-8"})

    assert json.loads(target.read_text(encoding="utf-8"))["text"] == "ქართული → UTF-8"
    if vscode_lm_bridge.posix_path_modes_supported():
        assert target.parent.stat().st_mode & 0o777 == 0o700
        assert target.stat().st_mode & 0o777 == 0o600


def test_vscode_lm_tool_input_invalid_has_bounded_diagnostics(tmp_path: Path) -> None:
    source = (
        Path(__file__).resolve().parents[1] / "vscode-extension" / "extension.js"
    ).read_text(encoding="utf-8")
    invalid_branch_start = source.index(
        'if (!envelope.input || typeof envelope.input !== "object" || Array.isArray(envelope.input)) {'
    )
    invalid_branch = source[invalid_branch_start:invalid_branch_start + 1800]
    assert "buildToolInputInvalidDiagnostic(" in invalid_branch
    assert "responseDiagnostics = diagnostic" in invalid_branch
    outer_catch_start = source.index("diagnostics = {", invalid_branch_start)
    outer_catch = source[outer_catch_start:outer_catch_start + 1200]
    assert "tool_input_invalid: (err && err.responseDiagnostics) || null" in outer_catch

    helper_start = source.index("const TOOL_INPUT_DIAGNOSTIC_MAX_CHARS")
    helper_end = source.index("// Record HOW this extension host dies", helper_start)
    helper_source = source[helper_start:helper_end]
    sanitize_start = source.index("function sanitizeStderrChunk(")
    sanitize_open = source.index("{", sanitize_start)
    depth = 0
    sanitize_end = sanitize_open
    while sanitize_end < len(source):
        if source[sanitize_end] == "{":
            depth += 1
        elif source[sanitize_end] == "}":
            depth -= 1
            if depth == 0:
                sanitize_end += 1
                break
        sanitize_end += 1
    sanitize_source = source[sanitize_start:sanitize_end]
    node = shutil.which("node")
    if node is None:
        pytest.skip("node executable is required for the bounded diagnostic harness")
    harness = f"""
const MCP_MAX_STDERR_LOG_BYTES = 4096;
{sanitize_source}
{helper_source}
const trace = Array.from({{length: 20}}, (_, index) => ({{index}}));
const result = buildToolInputInvalidDiagnostic(
  "aiworkhub_worker_source_graph_query",
  new Error("schema mismatch"),
  {{authorization: "Bearer secret-value", nested: {{api_key: "sk-secretvalue"}}, payload: "x".repeat(5000)}},
  trace,
);
process.stdout.write(JSON.stringify(result));
"""
    harness_path = tmp_path / "harness.js"
    harness_path.write_text(harness, encoding="utf-8")
    # --preserve-symlinks-main skips node's realpath walk of the main script,
    # which lstat()s every ancestor up to the drive root; restricted sandboxes
    # deny that (EPERM on 'D:\') even though the harness file itself is readable.
    completed = subprocess.run(
        [node, "--preserve-symlinks-main", str(harness_path)],
        check=False, capture_output=True, text=True, timeout=10,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    diagnostic = json.loads(completed.stdout)
    assert diagnostic["tool_name"] == "aiworkhub_worker_source_graph_query"
    assert diagnostic["parser_error"] == "schema mismatch"
    assert 0 < len(diagnostic["protocol_preview"]) <= 780
    assert "secret-value" not in diagnostic["protocol_preview"]
    assert "sk-secretvalue" not in diagnostic["protocol_preview"]
    assert "[redacted]" in diagnostic["protocol_preview"]
    assert len(diagnostic["turn_trace"]) == 8


def test_atomic_json_fails_closed_when_parent_identity_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "private"
    target = parent / "note.json"
    parent.mkdir(parents=True)
    original_inode = parent.stat().st_ino
    real_mkstemp = vscode_lm_bridge.tempfile.mkstemp

    def rotating_mkstemp(*args, **kwargs):
        moved = parent.with_name(parent.name + ".moved")
        parent.rename(moved)
        parent.mkdir()
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(vscode_lm_bridge.tempfile, "mkstemp", rotating_mkstemp)

    with pytest.raises((OSError, RuntimeError)):
        vscode_lm_bridge._atomic_json(target, {"rotation": "detected"})  # noqa: SLF001

    assert not target.exists()
    assert list(parent.iterdir()) == []
    assert parent.stat().st_ino != original_inode


def test_atomic_json_rejects_symlink_replacement_via_descriptor_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "private"
    target = parent / "note.json"
    parent.mkdir(parents=True)
    decoy = tmp_path / "decoy.json"
    decoy.write_text("attacker", encoding="utf-8")
    decoy_mode = decoy.stat().st_mode & 0o777
    real_replace = os.replace

    def racing_replace(src, dst):
        real_replace(src, dst)
        replaced = Path(dst)
        replaced.unlink()
        replaced.symlink_to(decoy)

    monkeypatch.setattr(vscode_lm_bridge.os, "replace", racing_replace)

    with pytest.raises((OSError, RuntimeError)):
        vscode_lm_bridge._atomic_json(target, {"safe": "no"})  # noqa: SLF001

    assert decoy.read_text(encoding="utf-8") == "attacker"
    assert decoy.stat().st_mode & 0o777 == decoy_mode


def test_atomic_json_remains_portable_when_getuid_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "private" / "note.json"
    monkeypatch.setattr(platform_io.sys, "platform", "win32")
    monkeypatch.delattr(vscode_lm_bridge.os, "getuid", raising=False)
    payload = {"portable": "über", "ok": True}

    vscode_lm_bridge._atomic_json(target, payload)  # noqa: SLF001

    raw = target.read_bytes()
    assert "über".encode("utf-8") in raw
    assert json.loads(raw.decode("utf-8")) == payload
    assert target.is_file()
    if vscode_lm_bridge.posix_path_modes_supported():
        assert target.stat().st_mode & 0o777 == 0o600


def test_atomic_json_retries_repo_spool_cleanup_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "requests" / "repo_test" / "request.json"
    real_replace = os.replace
    replace_calls = 0

    caller = threading.get_ident()

    def cleanup_before_first_publish(src, dst):
        nonlocal replace_calls
        if threading.get_ident() != caller:
            return real_replace(src, dst)
        replace_calls += 1
        if replace_calls == 1:
            Path(src).unlink()
            Path(dst).parent.rmdir()
            raise FileNotFoundError(dst)
        real_replace(src, dst)

    monkeypatch.setattr(vscode_lm_bridge.os, "replace", cleanup_before_first_publish)

    vscode_lm_bridge._atomic_json(target, {"retry": "bounded"})  # noqa: SLF001

    assert replace_calls == 2
    assert json.loads(target.read_text(encoding="utf-8")) == {"retry": "bounded"}


def test_atomic_json_accepts_immediate_owner_only_request_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "requests" / "repo_test" / "request.json"
    claim = Path(f"{target}.claim-window_test")
    real_replace = os.replace

    caller = threading.get_ident()

    def claim_immediately(src, dst):
        real_replace(src, dst)
        if threading.get_ident() == caller:
            real_replace(dst, claim)

    monkeypatch.setattr(vscode_lm_bridge.os, "replace", claim_immediately)

    vscode_lm_bridge._atomic_json(  # noqa: SLF001
        target,
        {"claimed": True},
        allow_owner_claim_move=True,
    )

    assert not target.exists()
    assert json.loads(claim.read_text(encoding="utf-8")) == {"claimed": True}


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    return repo


def _host(
    bridge_root: Path,
    repo_id: str,
    *,
    models: list[str],
    access_state: str = "unknown",
    metadata_extra: dict[str, object] | None = None,
) -> Path:
    path = bridge_root / "hosts" / repo_id / "window_test.json"
    extra = dict(metadata_extra or {})
    vscode_lm_bridge._atomic_json(  # noqa: SLF001 - contract-level test
        path,
        {
            "schema_id": vscode_lm_bridge.HOST_SCHEMA_ID,
            "repo_id": repo_id,
            "window_id": "window_test",
            "models": models,
            "model_metadata": [
                {
                    "canonical": model,
                    "id": model,
                    "family": model,
                    "access_state": access_state,
                    **extra,
                }
                for model in models
            ],
            "permission_granted": access_state.startswith("granted"),
            "extension_host_pid": 4242,
            "extension_version": "0.9.test",
            "bridge_capabilities": ["offline_staged_semantic_edit_v1"],
        },
    )
    return path


def test_readiness_is_repo_scoped_and_credential_free(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    repo_id = repository_state.inspect_repository(repo).manifest.repo_id

    absent = vscode_lm_bridge.bridge_readiness(repo)
    assert absent["launchable"] is False
    assert absent["blocker_reason"] == "vscode_lm_host_unavailable"
    assert absent["credential_required"] is False

    host = _host(root, repo_id, models=["glm-5.2"])
    ready = vscode_lm_bridge.bridge_readiness(repo)
    assert ready["launchable"] is True
    assert ready["access_observed"] is False
    assert ready["consent_required"] is True
    assert ready["window_id"] == "window_test"
    deepseek_absent = vscode_lm_bridge.bridge_readiness(
        repo, model="deepseek-v4-pro", adapter_id="deepseek_vscode_lm"
    )
    assert deepseek_absent["adapter_id"] == "deepseek_vscode_lm"
    assert deepseek_absent["launchable"] is False
    _host(root, repo_id, models=["glm-5.2", "deepseek-v4-pro"])
    deepseek_ready = vscode_lm_bridge.bridge_readiness(
        repo, model="deepseek-v4-pro", adapter_id="deepseek_vscode_lm"
    )
    assert deepseek_ready["launchable"] is True
    assert deepseek_ready["access_state"] == "unknown"
    assert deepseek_ready["credential_required"] is False
    shared = vscode_lm_bridge.bridge_readiness(
        repo, model=None, adapter_id="vscode_lm"
    )
    assert shared["launchable"] is True
    assert shared["access_observed"] is False
    assert shared["live_host_count"] == 1
    assert shared["observed_models"] == ["deepseek-v4-pro", "glm-5.2"]
    if os.name != "nt":
        assert host.stat().st_mode & 0o077 == 0


def test_readiness_reports_durable_model_consent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    repo_id = repository_state.inspect_repository(repo).manifest.repo_id
    _host(root, repo_id, models=["glm-5.2"], access_state="granted_remembered")

    ready = vscode_lm_bridge.bridge_readiness(repo)

    assert ready["launchable"] is True
    assert ready["access_observed"] is True
    assert ready["consent_required"] is False
    assert ready["access_state"] == "granted_remembered"


def test_create_request_targets_selected_fresh_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    repo_id = repository_state.inspect_repository(repo).manifest.repo_id
    _host(root, repo_id, models=["deepseek-v4-pro"], access_state="granted_remembered")
    request_id = "a" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()

    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="Target the selected live window.",
        model="deepseek-v4-pro",
        allowed_writes=[],
        timeout_seconds=30,
    )

    payload = json.loads(request.request_path.read_text(encoding="utf-8"))
    assert payload["target_window_id"] == "window_test"
    spec = json.loads(request.worker_spec_path.read_text(encoding="utf-8"))
    expected_activity = str(home / ".aiworkhub_vscode_lm_activity.jsonl")
    assert payload["activity_path"] == spec["activity_path"] == expected_activity
    assert payload["activity_capture"] is spec["activity_capture"] is True
    assert spec["workspace_home"] == str(home)
    assert not Path(expected_activity).exists(), "coordinator must not pre-create/overwrite the host journal"


def _bridge_request_for_cancel_test(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    request_id: str,
) -> vscode_lm_bridge.BridgeRequest:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = tmp_path / "repo"
    if not repo.exists():
        repo.mkdir()
        task_store.initialize_repository(repo)
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    return vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="Bounded cancellation test.",
        model="glm-5.2",
        allowed_writes=[],
        timeout_seconds=30,
    )


def _response_decision(
    request: vscode_lm_bridge.BridgeRequest,
) -> dict[str, object]:
    return {
        "repo_id": request.repo_id,
        "decision": {
            "action": "response",
            "cancel_token": request.cancel_token,
        },
    }


def test_cancel_before_claim_removes_request_without_stale_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _bridge_request_for_cancel_test(
        tmp_path, monkeypatch, request_id="1" * 32,
    )

    assert vscode_lm_bridge.cancel_request(request) == "removed"

    assert not request.request_path.exists()
    assert not request.cancel_path.exists()


def test_cancel_after_claim_publishes_private_identity_bound_decision_in_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cancelled = _bridge_request_for_cancel_test(
        tmp_path, monkeypatch, request_id="2" * 32,
    )
    isolated = _bridge_request_for_cancel_test(
        tmp_path, monkeypatch, request_id="3" * 32,
    )
    claim_path = Path(f"{cancelled.request_path}.claim-window_test")
    cancelled.request_path.rename(claim_path)

    assert vscode_lm_bridge.cancel_request(cancelled) == "cancelled"
    assert vscode_lm_bridge.cancel_request(cancelled) == "cancelled"

    decision = json.loads(cancelled.cancel_path.read_text(encoding="utf-8"))
    assert decision["schema_id"] == vscode_lm_bridge.RESPONSE_SCHEMA_ID
    assert decision["request_id"] == cancelled.request_id
    assert decision["repo_id"] == cancelled.repo_id
    assert decision["error"] == "vscode_lm_request_cancelled"
    assert decision["diagnostics"] == {
        "action": "cancel",
        "cancel_token": cancelled.cancel_token,
        "phase": "cancelled",
    }
    assert isolated.request_path.is_file()
    assert not isolated.cancel_path.exists()
    if vscode_lm_bridge.posix_path_modes_supported():
        assert cancelled.cancel_path.stat().st_mode & 0o777 == 0o600


def test_cancel_after_claim_does_not_reclassify_private_completed_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _bridge_request_for_cancel_test(
        tmp_path, monkeypatch, request_id="4" * 32,
    )
    claim_path = Path(f"{request.request_path}.claim-window_test")
    request.request_path.rename(claim_path)
    vscode_lm_bridge._atomic_json(  # noqa: SLF001 - exact bridge response contract
        request.response_path,
        {
            "schema_id": vscode_lm_bridge.RESPONSE_SCHEMA_ID,
            "request_id": request.request_id,
            "repo_id": request.repo_id,
            "decision": {
                "action": "response",
                "cancel_token": request.cancel_token,
            },
        },
    )

    assert vscode_lm_bridge.cancel_request(request) == "completed"
    assert request.cancel_path.exists()
    assert json.loads(request.cancel_path.read_text(encoding="utf-8"))["decision"] == {
        "action": "response",
        "cancel_token": request.cancel_token,
    }


def test_cancel_claim_rename_race_publishes_terminal_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _bridge_request_for_cancel_test(
        tmp_path, monkeypatch, request_id="8" * 32,
    )
    claim_path = Path(f"{request.request_path}.claim-window_race")
    real_rename = vscode_lm_bridge.os.rename

    def claim_before_cancel(source, destination):
        if Path(source) == request.request_path:
            real_rename(source, claim_path)
            raise FileNotFoundError(source)
        return real_rename(source, destination)

    monkeypatch.setattr(vscode_lm_bridge.os, "rename", claim_before_cancel)

    assert vscode_lm_bridge.cancel_request(request) == "cancelled"
    assert claim_path.is_file()
    payload = json.loads(request.response_path.read_text(encoding="utf-8"))
    assert payload["decision"] == {
        "action": "cancel",
        "cancel_token": request.cancel_token,
    }


def test_cancel_never_unlinks_request_replaced_by_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _bridge_request_for_cancel_test(
        tmp_path, monkeypatch, request_id="9" * 32,
    )
    decoy = tmp_path / "decoy.json"
    decoy.write_text("do-not-touch", encoding="utf-8")
    probe = tmp_path / "symlink-probe"
    try:
        probe.symlink_to(decoy)
    except OSError:
        pytest.skip("file symlinks are unavailable on this Windows host")
    probe.unlink()
    real_rename = vscode_lm_bridge.os.rename

    def replace_before_move(source, destination):
        if Path(source) == request.request_path:
            request.request_path.unlink()
            request.request_path.symlink_to(decoy)
        return real_rename(source, destination)

    monkeypatch.setattr(vscode_lm_bridge.os, "rename", replace_before_move)

    with pytest.raises(
        vscode_lm_bridge.BridgeError,
        match="quarantined_identity_changed",
    ):
        vscode_lm_bridge.cancel_request(request)

    assert decoy.read_text(encoding="utf-8") == "do-not-touch"
    quarantined = list(request.request_path.parent.glob(".*.cancel-*"))
    assert len(quarantined) == 1
    assert quarantined[0].is_symlink()


def test_cancel_retries_then_reports_persistent_partial_decision_without_deleting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _bridge_request_for_cancel_test(
        tmp_path, monkeypatch, request_id="c" * 32,
    )
    request.request_path.rename(Path(f"{request.request_path}.claim-window_test"))
    request.response_path.write_bytes(b"{")
    if vscode_lm_bridge.posix_path_modes_supported():
        request.response_path.chmod(0o600)
    monkeypatch.setattr(vscode_lm_bridge.time, "sleep", lambda _seconds: None)

    with pytest.raises(
        vscode_lm_bridge.BridgeError,
        match="bridge_terminal_decision_persistent_invalid",
    ):
        vscode_lm_bridge.cancel_request(request)

    assert request.response_path.read_bytes() == b"{"


def test_cancel_rejects_forged_response_token_and_preserves_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _bridge_request_for_cancel_test(
        tmp_path, monkeypatch, request_id="d" * 32,
    )
    request.request_path.rename(Path(f"{request.request_path}.claim-window_test"))
    forged = {
        "schema_id": vscode_lm_bridge.RESPONSE_SCHEMA_ID,
        "request_id": request.request_id,
        "repo_id": request.repo_id,
        "error": "",
        "decision": {"action": "response", "cancel_token": "0" * 64},
    }
    vscode_lm_bridge._atomic_json(request.response_path, forged)  # noqa: SLF001

    with pytest.raises(
        vscode_lm_bridge.BridgeError,
        match="bridge_terminal_decision_contract_mismatch",
    ):
        vscode_lm_bridge.cancel_request(request)

    assert json.loads(request.response_path.read_text(encoding="utf-8")) == forged


def test_persisted_bridge_metadata_round_trips_and_rejects_path_tampering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _bridge_request_for_cancel_test(
        tmp_path, monkeypatch, request_id="e" * 32,
    )
    metadata = vscode_lm_bridge.bridge_request_metadata(request)

    restored = vscode_lm_bridge.bridge_request_from_metadata(
        metadata, expected_request_id=request.request_id,
    )
    assert restored == request

    tampered = {**metadata, "cancel_path": str(tmp_path / "foreign.json")}
    with pytest.raises(
        vscode_lm_bridge.BridgeError,
        match="decision_path_mismatch",
    ):
        vscode_lm_bridge.bridge_request_from_metadata(
            tampered, expected_request_id=request.request_id,
        )


def test_isolated_process_exit_publishes_claimed_bridge_cancellation_before_finalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _bridge_request_for_cancel_test(
        tmp_path, monkeypatch, request_id="5" * 32,
    )
    claim_path = Path(f"{request.request_path}.claim-window_test")
    request.request_path.rename(claim_path)
    finalized: list[tuple[str, int | None]] = []

    class ExitedProcess:
        pid = 12345

        @staticmethod
        def wait(*, timeout: float) -> int:
            assert timeout > 0
            return 1

        @staticmethod
        def poll() -> int:
            return 1

    manager = process_launcher.ProcessManager(
        repo=tmp_path / "repo",
        process_log_path=tmp_path / "processes.jsonl",
        process_dir=tmp_path / "processes",
    )
    monkeypatch.setattr(
        manager,
        "_finalize_after_process_exit",
        lambda request_id, returncode: finalized.append((request_id, returncode)),
    )
    live = process_launcher._LiveProcess(  # noqa: SLF001 - monitor contract test
        request_id=request.request_id,
        task_id="CANCEL_MONITOR_TEST",
        runner="codex",
        topic="cancel-monitor",
        adapter_id="vscode_lm",
        model="glm-5.2",
        process=ExitedProcess(),  # type: ignore[arg-type]
        stdout_path=tmp_path / "stdout.log",
        stderr_path=tmp_path / "stderr.log",
        started_at="2026-08-10T00:00:00+00:00",
        timeout_seconds=30,
        isolated=True,
        bridge_request=request,
    )
    manager._live[request.request_id] = live  # noqa: SLF001

    manager._monitor(live)  # noqa: SLF001

    assert finalized == [(request.request_id, 1)]
    assert json.loads(request.cancel_path.read_text(encoding="utf-8"))["diagnostics"]["action"] == "cancel"


def test_prompt_process_cancel_publishes_bridge_terminal_before_process_termination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _bridge_request_for_cancel_test(
        tmp_path, monkeypatch, request_id="6" * 32,
    )
    request.request_path.rename(Path(f"{request.request_path}.claim-window_test"))
    order: list[str] = []
    real_cancel = vscode_lm_bridge.cancel_request

    def publish_cancel(bound_request: vscode_lm_bridge.BridgeRequest) -> str:
        order.append("bridge")
        return real_cancel(bound_request)

    monkeypatch.setattr(vscode_lm_bridge, "cancel_request", publish_cancel)
    monkeypatch.setattr(
        process_launcher,
        "_terminate_process_group",
        lambda _pid, *, grace_seconds: order.append(f"terminate:{grace_seconds}"),
    )

    class RunningProcess:
        pid = 23456

        @staticmethod
        def poll() -> None:
            return None

    manager = process_launcher.ProcessManager(
        repo=tmp_path / "repo",
        process_log_path=tmp_path / "cancel-processes.jsonl",
        process_dir=tmp_path / "cancel-processes",
    )
    live = process_launcher._LiveProcess(  # noqa: SLF001 - cancellation contract
        request_id=request.request_id,
        task_id="PROMPT_CANCEL_TEST",
        runner="codex",
        topic="prompt-cancel",
        adapter_id="vscode_lm",
        model="glm-5.2",
        process=RunningProcess(),  # type: ignore[arg-type]
        stdout_path=tmp_path / "stdout.log",
        stderr_path=tmp_path / "stderr.log",
        started_at="2026-08-10T00:00:00+00:00",
        timeout_seconds=30,
        bridge_request=request,
    )
    manager._live[request.request_id] = live  # noqa: SLF001
    manager._append_event({  # noqa: SLF001
        "request_id": request.request_id,
        "task_id": live.task_id,
        "runner": live.runner,
        "topic": live.topic,
        "adapter_id": live.adapter_id,
        "state": "running",
        "pid": live.process.pid,
    })

    result = manager.cancel(request.request_id, "test cancellation")

    assert result["ok"] is True
    assert result["state"] == "cancelled"
    assert order == ["bridge", "terminate:5.0"]
    assert json.loads(request.response_path.read_text(encoding="utf-8"))["error"] == (
        "vscode_lm_request_cancelled"
    )


def test_worker_bridge_tool_authorization_denies_cancel_requested_state(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "auth-processes.jsonl",
        process_dir=tmp_path / "auth-processes",
    )
    request_id = "7" * 32
    manager._append_event({  # noqa: SLF001 - exact authorization-state setup
        "request_id": request_id,
        "task_id": "CANCEL_AUTH_TEST",
        "runner": "codex",
        "topic": "cancel-auth",
        "adapter_id": "vscode_lm",
        "state": "cancel_requested",
    })

    result = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_manager_session_write_intent",
        {"action": "append", "content": "must not run"},
    )

    assert result == {"ok": False, "reason": "worker_bridge_request_not_active"}


def test_readiness_distinguishes_stale_host_from_missing_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    repo_id = repository_state.inspect_repository(repo).manifest.repo_id
    host = _host(root, repo_id, models=["glm-5.2"])

    missing = vscode_lm_bridge.bridge_readiness(
        repo, model="deepseek-v4-pro", adapter_id="deepseek_vscode_lm"
    )
    assert missing["blocker_reason"] == "vscode_lm_model_not_visible"
    assert missing["live_host_count"] == 1

    # Age the same fresh host past its TTL by advancing the observed clock,
    # not by back-dating the file's mtime: os.utime is denied inside the worker
    # sandbox (PermissionError), and a staleness contract should be constructed
    # as a value rather than by making the filesystem lie about time.
    observed_now = vscode_lm_bridge.time.time() + vscode_lm_bridge.HOST_TTL_SECONDS + 5
    stale = vscode_lm_bridge.bridge_readiness(
        repo, model="deepseek-v4-pro", adapter_id="deepseek_vscode_lm", now=observed_now
    )
    assert stale["launchable"] is False
    assert stale["blocker_reason"] == "vscode_lm_host_stale"
    assert stale["live_host_count"] == 0
    assert stale["stale_host_count"] == 1
    assert stale["observed_models"] == []


def test_worker_applies_only_fully_validated_allowed_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    repo_id = repository_state.inspect_repository(repo).manifest.repo_id
    _host(root, repo_id, models=["glm-5.2"])
    request_id = "a" * 32
    request_root = tmp_path / request_id
    workspace = request_root / "worktree"
    home = request_root / "home"
    workspace.mkdir(parents=True)
    home.mkdir()

    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="Use Source Graph and implement the bounded output.",
        model="glm-5.2",
        allowed_writes=["out/*.txt"],
        timeout_seconds=30,
        source_graph_request={"mode": "focus", "query": "bounded output", "budget": 32},
    )
    published = json.loads(request.request_path.read_text(encoding="utf-8"))
    assert published["request_kind"] == "worker"
    assert published["initial_source_graph_request"] == {
        "mode": "focus",
        "query": "bounded output",
        "budget": 32,
        "workflow_stage": "orientation",
    }
    assert published["initial_source_graph_result"] is None
    response = {
        "schema_id": vscode_lm_bridge.RESPONSE_SCHEMA_ID,
        "request_id": request_id,
        "repo_id": repo_id,
        "model": {"id": "glm-5.2"},
        "text": json.dumps(
            {
                "schema_id": vscode_lm_bridge.EDIT_RESPONSE_SCHEMA_ID,
                "summary": "implemented",
                "creates": [{"path": "out/result.txt", "content": "ok\n"}],
                "edits": [],
            }
        ),
        "error": "",
        **_response_decision(request),
    }
    vscode_lm_bridge._atomic_json(request.response_path, response)  # noqa: SLF001
    # The production Landlock/seccomp worker denies fchmod.  The writer must
    # rely on mkstemp's owner-only mode and remain functional without it.
    def _deny_fchmod(_fd: int, _mode: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(vscode_lm_worker.os, "fchmod", _deny_fchmod, raising=False)
    result = vscode_lm_worker.run(request.worker_spec_path)
    assert result["is_error"] is False
    assert result["changed_paths"] == ["out/result.txt"]
    assert (workspace / "out" / "result.txt").read_text(encoding="utf-8") == "ok\n"
    if os.name != "nt":
        assert (workspace / "out" / "result.txt").stat().st_mode & 0o077 == 0


def _attempt_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request_id: str,
) -> vscode_lm_bridge.BridgeRequest:
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(tmp_path / "bridge"))
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir(mode=0o700)
    return vscode_lm_bridge.create_request(
        repo=_repo(tmp_path),
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="Use Source Graph and implement the bounded output.",
        model="glm-5.2",
        allowed_writes=["out/*.txt"],
        timeout_seconds=30,
    )


def _attempt_receipt(
    request: vscode_lm_bridge.BridgeRequest, **overrides: object,
) -> dict[str, object]:
    receipt: dict[str, object] = {
        "schema_id": vscode_lm_worker.REASONING_CONTEXT_ATTEMPT_SCHEMA_ID,
        "request_id": request.request_id,
        "repo_id": request.repo_id,
        "requested_model": "glm-5.2",
        "host_model": {
            "id": "glm-5.2",
            "family": "glm-5.2",
            "name": "GLM-5.2",
            "vendor": "customendpoint",
            "version": "1.0.0",
        },
        "requested_profile": "canonical_high",
        "send_state": "sent",
        "send_turn_count": 2,
        "provider_request_acknowledged": True,
        "option_status": "applied",
        "option_key": "reasoningEffort",
        "option_value": "high",
        "context_capacity_tokens": 128000,
        "context_capacity_source": "model.maxInputTokens",
        "provider_internal_state": "unknown",
        "unknown_reason": None,
    }
    receipt.update(overrides)
    return receipt


def _publish_attempt_response(
    request: vscode_lm_bridge.BridgeRequest, **extra: object,
) -> None:
    response = {
        "schema_id": vscode_lm_bridge.RESPONSE_SCHEMA_ID,
        "request_id": request.request_id,
        "model": {"id": "glm-5.2"},
        "text": json.dumps(
            {
                "schema_id": vscode_lm_bridge.EDIT_RESPONSE_SCHEMA_ID,
                "summary": "implemented",
                "creates": [{"path": "out/result.txt", "content": "ok\n"}],
                "edits": [],
            }
        ),
        "error": "",
        **_response_decision(request),
        **extra,
    }
    vscode_lm_bridge._atomic_json(request.response_path, response)  # noqa: SLF001


def test_create_request_pins_requested_model_in_private_worker_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _attempt_request(tmp_path, monkeypatch, "d" * 32)

    published = json.loads(request.request_path.read_text(encoding="utf-8"))
    spec = json.loads(request.worker_spec_path.read_text(encoding="utf-8"))

    assert spec["model"] == "glm-5.2"
    assert spec["model"] == published["model"]
    assert spec["request_id"] == request.request_id
    assert spec["repo_id"] == request.repo_id


def test_worker_forwards_host_attempt_receipt_bound_to_the_real_request_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _attempt_request(tmp_path, monkeypatch, "c" * 32)
    receipt = _attempt_receipt(request)
    _publish_attempt_response(request, reasoning_context_attempt=receipt)

    result = vscode_lm_worker.run(request.worker_spec_path)

    assert result["is_error"] is False
    assert result["changed_paths"] == ["out/result.txt"]
    assert result["reasoning_context_attempt"] == receipt


@pytest.mark.parametrize(
    "overrides",
    [
        {"request_id": "b" * 32},
        {"repo_id": "repo_" + "0" * 32},
        {"requested_model": "deepseek-v4-pro"},
    ],
)
def test_worker_refuses_host_attempt_receipt_for_another_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, object],
) -> None:
    request = _attempt_request(tmp_path, monkeypatch, "c" * 32)
    _publish_attempt_response(
        request, reasoning_context_attempt=_attempt_receipt(request, **overrides),
    )

    result = vscode_lm_worker.run(request.worker_spec_path)

    attempt = result["reasoning_context_attempt"]
    assert result["is_error"] is False
    assert attempt["send_state"] == "unknown"
    assert attempt["option_status"] == "unknown"
    assert attempt["unknown_reason"] == "receipt_identity_mismatch"
    assert attempt["request_id"] == request.request_id
    assert attempt["repo_id"] == request.repo_id
    assert attempt["requested_model"] == "glm-5.2"


def test_worker_result_without_a_host_attempt_receipt_stays_successful_and_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _attempt_request(tmp_path, monkeypatch, "c" * 32)
    _publish_attempt_response(request)

    result = vscode_lm_worker.run(request.worker_spec_path)

    assert result["is_error"] is False
    assert result["changed_paths"] == ["out/result.txt"]
    assert result["reasoning_context_attempt"]["unknown_reason"] == "receipt_absent"


def test_worker_terminal_error_keeps_its_failure_and_does_not_surface_the_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _attempt_request(tmp_path, monkeypatch, "c" * 32)
    _publish_attempt_response(
        request,
        error="provider_send_failed",
        reasoning_context_attempt=_attempt_receipt(
            request, provider_request_acknowledged=False,
        ),
    )

    with pytest.raises(RuntimeError) as failure:
        vscode_lm_worker.run(request.worker_spec_path)

    assert str(failure.value) == "vscode_lm_request_failed:provider_send_failed"


def test_quality_review_request_kind_is_explicit_and_validated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(tmp_path / "bridge"))
    repo = _repo(tmp_path)
    request_id = "f" * 32
    request_root = tmp_path / request_id
    workspace = request_root / "worktree"
    home = request_root / "home"
    workspace.mkdir(parents=True)
    home.mkdir()

    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="Review the bound packet.",
        model="claude-sonnet-5",
        allowed_writes=[],
        timeout_seconds=30,
        request_kind="quality_review",
    )
    published = json.loads(request.request_path.read_text(encoding="utf-8"))
    assert published["request_kind"] == "quality_review"

    with pytest.raises(vscode_lm_bridge.BridgeError, match="request_kind_invalid"):
        vscode_lm_bridge.create_request(
            repo=repo,
            request_id="e" * 32,
            workspace_path=tmp_path / ("e" * 32) / "worktree",
            workspace_home=tmp_path / ("e" * 32) / "home",
            prompt="bad kind",
            model="claude-sonnet-5",
            allowed_writes=[],
            timeout_seconds=30,
            request_kind="other",
        )


def test_request_carries_verified_initial_source_graph_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    request_id = "9" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    result = {
        "ok": True,
        "tool": "source_graph",
        "mode": "focus",
        "workflow_stage": "orientation",
        "content": "{\"matches\":[]}",
        "hit_count": 0,
    }

    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="Use the verified graph receipt.",
        model="glm-5.2",
        allowed_writes=[],
        timeout_seconds=30,
        source_graph_request={"mode": "focus", "query": "bootstrap"},
        source_graph_result=result,
    )

    published = json.loads(request.request_path.read_text(encoding="utf-8"))
    assert published["initial_source_graph_result"] == result


def test_request_rejects_unverified_initial_source_graph_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    request_id = "8" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()

    with pytest.raises(
        vscode_lm_bridge.BridgeError,
        match="bridge_source_graph_result_invalid",
    ):
        vscode_lm_bridge.create_request(
            repo=repo,
            request_id=request_id,
            workspace_path=workspace,
            workspace_home=home,
            prompt="Do not trust failed graph evidence.",
            model="glm-5.2",
            allowed_writes=[],
            timeout_seconds=30,
            source_graph_request={"mode": "focus", "query": "bootstrap"},
            source_graph_result={"ok": False, "reason": "database is locked"},
        )


def test_request_publishes_hash_pinned_edit_and_create_path_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    request_id = "f" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    (workspace / "src").mkdir(parents=True)
    (workspace / "tests").mkdir(parents=True)
    home.mkdir()
    current = workspace / "src" / "app.py"
    current.write_text("print('current')\n", encoding="utf-8")
    placeholder = workspace / "tests" / "test_new.py"
    placeholder.write_bytes(b"")

    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="bounded",
        model="glm-5.2",
        allowed_writes=["src/app.py", "tests/test_new.py", "docs/*.md"],
        workspace_parent_baseline={
            "src/app.py": "file:664:prior",
            "tests/test_new.py": None,
        },
        timeout_seconds=30,
    )
    published = json.loads(request.request_path.read_text(encoding="utf-8"))
    spec = json.loads(request.worker_spec_path.read_text(encoding="utf-8"))
    contracts = published["path_contracts"]
    assert contracts["src/app.py"] == {
        "action": "edit",
        "current_sha256": hashlib.sha256(current.read_bytes()).hexdigest(),
        "line_count": 1,
        "parent_existed": True,
    }
    assert contracts["tests/test_new.py"]["action"] == "create"
    assert contracts["tests/test_new.py"]["current_sha256"] == (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )
    assert contracts["tests/test_new.py"]["line_count"] == 0
    assert "docs/*.md" not in contracts
    assert spec["create_paths"] == ["tests/test_new.py"]
    assert spec["path_contracts"] == contracts


def test_missing_parent_baseline_with_nonempty_rework_file_is_edit_not_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    request_id = "e" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    (workspace / "src").mkdir(parents=True)
    (workspace / "tests").mkdir(parents=True)
    home.mkdir(mode=0o700)
    inherited = workspace / "src" / "reworked.py"
    inherited.write_text("print('inherited from predecessor rework')\n", encoding="utf-8")

    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="bounded",
        model="glm-5.2",
        allowed_writes=["src/reworked.py", "tests/test_truly_new.py"],
        workspace_parent_baseline={
            "src/reworked.py": None,
            "tests/test_truly_new.py": None,
        },
        timeout_seconds=30,
    )

    published = json.loads(request.request_path.read_text(encoding="utf-8"))
    spec = json.loads(request.worker_spec_path.read_text(encoding="utf-8"))
    contracts = published["path_contracts"]
    assert contracts["src/reworked.py"] == {
        "action": "edit",
        "current_sha256": hashlib.sha256(inherited.read_bytes()).hexdigest(),
        "line_count": 1,
        "parent_existed": False,
    }
    assert contracts["tests/test_truly_new.py"]["action"] == "create"
    assert contracts["tests/test_truly_new.py"]["parent_existed"] is False
    assert "src/reworked.py" not in spec["create_paths"]
    assert spec["create_paths"] == ["tests/test_truly_new.py"]


def test_path_contract_line_count_matches_semantic_edit_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    request_id = "0" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    (workspace / "trailing.py").write_text("one\ntwo\n", encoding="utf-8")
    (workspace / "no_trailing.py").write_text("one\ntwo", encoding="utf-8")
    (workspace / "empty.py").write_bytes(b"")
    (workspace / "crlf.py").write_bytes(b"one\r\ntwo\r\n")

    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="bounded",
        model="glm-5.2",
        allowed_writes=["trailing.py", "no_trailing.py", "empty.py", "crlf.py"],
        timeout_seconds=30,
    )
    contracts = json.loads(request.request_path.read_text(encoding="utf-8"))["path_contracts"]
    assert contracts["trailing.py"]["line_count"] == 2
    assert contracts["no_trailing.py"]["line_count"] == 2
    assert contracts["empty.py"]["line_count"] == 0
    assert contracts["crlf.py"]["line_count"] == 2


def test_worker_rejects_whole_mixed_scope_response_before_writing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    request_id = "b" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="bounded",
        model="glm-5.2",
        allowed_writes=["out/*.txt"],
        timeout_seconds=30,
    )
    vscode_lm_bridge._atomic_json(  # noqa: SLF001
        request.response_path,
        {
            "schema_id": vscode_lm_bridge.RESPONSE_SCHEMA_ID,
            "request_id": request_id,
            **_response_decision(request),
            "error": "",
            "text": json.dumps(
                {
                    "schema_id": vscode_lm_bridge.EDIT_RESPONSE_SCHEMA_ID_V1,
                    "summary": "bad mixed response",
                    "files": [
                        {"path": "out/good.txt", "content": "must not land"},
                        {"path": "../escape.txt", "content": "bad"},
                    ],
                }
            ),
        },
    )
    with pytest.raises(RuntimeError, match="path_escape"):
        vscode_lm_worker.run(request.worker_spec_path)
    assert not (workspace / "out" / "good.txt").exists()


def test_worker_surfaces_bounded_bridge_diagnostics_on_provider_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(tmp_path / "bridge"))
    repo = _repo(tmp_path)
    request_id = "e" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="bounded",
        model="glm-5.2",
        allowed_writes=["out/*.txt"],
        timeout_seconds=30,
    )
    vscode_lm_bridge._atomic_json(  # noqa: SLF001
        request.response_path,
        {
            "schema_id": vscode_lm_bridge.RESPONSE_SCHEMA_ID,
            "request_id": request_id,
            **_response_decision(request),
            "error": "vscode_lm_finalization_limit",
            "text": "",
            "diagnostics": {
                "protocol_preview": "unsupported provider prose",
                "turn_trace": [{"turn": 13, "phase": "final", "outcome": "invalid_json"}],
            },
        },
    )

    with pytest.raises(RuntimeError) as captured:
        vscode_lm_worker.run(request.worker_spec_path)

    message = str(captured.value)
    assert "vscode_lm_request_failed:vscode_lm_finalization_limit" in message
    assert "unsupported provider prose" in message
    assert '"phase":"final"' in message


def test_create_request_rejects_cross_request_workspace(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    request_id = "c" * 32
    workspace = tmp_path / "different" / "worktree"
    home = tmp_path / "different" / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    with pytest.raises(vscode_lm_bridge.BridgeError, match="request_mismatch"):
        vscode_lm_bridge.create_request(
            repo=repo,
            request_id=request_id,
            workspace_path=workspace,
            workspace_home=home,
            prompt="bounded",
            model="glm-5.2",
            allowed_writes=[],
            timeout_seconds=30,
        )


def test_packaged_glm_worker_module_is_importable_from_isolated_cwd(tmp_path: Path) -> None:
    package_root = worker_ai_tools_mcp.resolve_host_package_import_root()
    provider_env = process_launcher._glm_vscode_worker_env(None, package_root)  # noqa: SLF001
    env = process_launcher.sanitized_env(
        "glm_vscode_lm",
        home=tmp_path,
        isolated_task_queue_db=True,
        provider_env=provider_env,
    )
    completed = subprocess.run(
        [sys.executable, "-m", "aiworkhub.vscode_lm_worker", "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "--spec" in completed.stdout


@pytest.fixture
def nf1291_editor_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Real coordinator/editor/HMAC, using synthetic owned request metadata only."""
    repo = _repo(tmp_path)
    process_dir = repo / ".aiworkhub" / "runtime" / "processes"
    process_dir.mkdir(parents=True)
    manager = process_launcher.ProcessManager(
        repo=repo, process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir, isolation_enabled=False,
    )
    events = {}
    monkeypatch.setattr(manager, "_request_events", lambda request_id: events.get(request_id, []))
    monkeypatch.setenv(process_launcher.ALLOW_WRITES_ENV, "1")

    def request(request_id: str):
        workspace = tmp_path / request_id / "worktree"
        home = tmp_path / request_id / "home"
        workspace.mkdir(parents=True)
        home.mkdir()
        source = workspace / "src" / "app.py"
        source.parent.mkdir()
        source.write_bytes(b"before\nsecond\n")
        ledger, key = home / "audit.jsonl", home / "audit.key"
        ledger.write_text("", encoding="utf-8")
        key.write_bytes(b"k" * 32)
        metadata = {
            "request_id": request_id, "task_id": "NF1291_TEST",
            "runner": "editor_test", "topic": "semantic_restore", "adapter_id": "glm_vscode_lm",
            "workspace": {"path": str(workspace), "home": str(home)},
            "worker_mcp": {
                "authority_repo": str(repo), "source_graph_targets": ["src"],
                "allowed_writes": ["src/app.py"], "session_topic": "semantic_restore",
                "audit_ledger_path": str(ledger), "audit_hmac_key_path": str(key),
            },
        }
        metadata_path = process_dir / f"{request_id}.request.json"
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        event = {"request_id": request_id, "adapter_id": "glm_vscode_lm",
                 "state": "running", "metadata_path": str(metadata_path)}
        events[request_id] = [event]
        return source, metadata_path, metadata, event, ledger, key

    return manager, request


def _nf1291_prepare(manager, request_id, **overrides):
    return manager.invoke_vscode_lm_worker_tool(
        request_id, "aiworkhub_worker_semantic_edit_prepare",
        {"file_path": "src/app.py", "start_line": 1, "end_line": 1,
         # NF-2026-01533: the bridge forwards the content anchors.
         "expected_first_line": "before", "expected_last_line": "before",
         "provider_call_id": "nf1291.prepare", **overrides},
    )


def _nf1291_apply(manager, request_id, prepared, **overrides):
    return manager.invoke_vscode_lm_worker_tool(
        request_id, "aiworkhub_worker_semantic_edit_apply",
        {"target_id": prepared["target_id"], "new": "after\n",
         "idempotency_key": "nf1291.apply", "provider_call_id": "nf1291.apply", **overrides},
    )


@pytest.mark.parametrize("field", ["workspace", "scope", "ledger", "key", "runner", "authority"])
def test_nf1291_cached_editor_rejects_identity_drift(nf1291_editor_bridge, field):
    manager, request = nf1291_editor_bridge
    request_id = "1" * 32
    source, metadata_path, metadata, _event, _ledger, _key = request(request_id)
    prepared = _nf1291_prepare(manager, request_id)
    assert prepared["ok"] is True
    if field == "workspace":
        metadata["workspace"]["path"] += "-different"
    elif field == "scope":
        metadata["worker_mcp"]["allowed_writes"] = ["src/*.py"]
    elif field == "ledger":
        metadata["worker_mcp"]["audit_ledger_path"] += "-different"
    elif field == "key":
        metadata["worker_mcp"]["audit_hmac_key_path"] += "-different"
    elif field == "runner":
        metadata["runner"] = "different_actor"
    else:
        metadata["worker_mcp"]["authority_repo"] += "-different"
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    applied = _nf1291_apply(manager, request_id, prepared)
    assert applied == {"ok": False, "reason": "worker_bridge_semantic_identity_changed"}
    assert source.read_bytes() == b"before\nsecond\n"
    assert request_id not in manager._vscode_lm_semantic_sessions


def test_nf1291_target_cannot_cross_requests(nf1291_editor_bridge):
    manager, request = nf1291_editor_bridge
    first, second = "1" * 32, "2" * 32
    first_source, *_ = request(first)
    second_source, *_ = request(second)
    prepared = _nf1291_prepare(manager, first)
    assert prepared["ok"] is True
    applied = _nf1291_apply(manager, second, prepared)
    assert applied["ok"] is False and "target_unknown" in applied["reason"]
    assert first_source.read_bytes() == second_source.read_bytes() == b"before\nsecond\n"


@pytest.mark.parametrize("state", ["exited", "timed_out", "cancelled", "worker_failed"])
def test_nf1291_terminal_revokes_editor_handles(nf1291_editor_bridge, state):
    manager, request = nf1291_editor_bridge
    request_id = "1" * 32
    source, _path, _meta, event, *_ = request(request_id)
    prepared = _nf1291_prepare(manager, request_id)
    event["state"] = state
    applied = _nf1291_apply(manager, request_id, prepared)
    assert applied == {"ok": False, "reason": "worker_bridge_request_not_active"}
    assert request_id not in manager._vscode_lm_semantic_sessions
    assert request_id not in manager._vscode_lm_tool_locks
    event["state"] = "running"
    fresh = _nf1291_apply(manager, request_id, prepared)
    assert fresh["ok"] is False and "target_unknown" in fresh["reason"]
    assert source.read_bytes() == b"before\nsecond\n"


def test_nf1291_stale_preimage_is_not_applied(nf1291_editor_bridge):
    manager, request = nf1291_editor_bridge
    request_id = "1" * 32
    source, *_ = request(request_id)
    prepared = _nf1291_prepare(manager, request_id)
    source.write_bytes(b"external change\n")
    applied = _nf1291_apply(manager, request_id, prepared)
    assert applied["ok"] is False and "stale" in applied["reason"]
    assert source.read_bytes() == b"external change\n"


def test_nf1291_idempotency_conflict_and_provenance(nf1291_editor_bridge):
    manager, request = nf1291_editor_bridge
    request_id = "1" * 32
    source, _path, _meta, _event, ledger, key = request(request_id)
    prepared = _nf1291_prepare(manager, request_id)
    applied = _nf1291_apply(manager, request_id, prepared)
    assert applied["ok"] is True and applied["preimage_verified"] is True
    replay = _nf1291_apply(manager, request_id, prepared, provider_call_id="nf1291.replay")
    assert replay["ok"] is True and replay["idempotent_replay"] is True
    assert manager._vscode_lm_semantic_sessions[request_id][1].ctx.provider_call_id == "nf1291.replay"
    conflict = _nf1291_apply(manager, request_id, prepared, new="different\n")
    assert conflict["ok"] is False and "idempotency_key_conflict" in conflict["reason"]
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    applies = [row for row in rows if row["tool"] == "semantic_edit_apply" and row["ok"]]
    assert len(applies) == 1 and applies[0]["provider_call_id"] == "nf1291.apply"
    verified = worker_ai_tools_mcp.verify_audit_ledger(
        ledger, key, task_id="NF1291_TEST", runner="editor_test",
        topic="semantic_restore", request_id=request_id,
    )
    assert verified["ok"] is True and len(verified["semantic_edit_apply_receipts"]) == 1
    assert source.read_bytes() == b"after\nsecond\n"


def test_nf1291_write_gate_and_scope_reject_before_mutation(nf1291_editor_bridge, monkeypatch):
    manager, request = nf1291_editor_bridge
    request_id = "1" * 32
    source, *_ = request(request_id)
    outside = _nf1291_prepare(manager, request_id, file_path="outside.py")
    assert outside["ok"] is False
    prepared = _nf1291_prepare(manager, request_id)
    monkeypatch.delenv(process_launcher.ALLOW_WRITES_ENV)
    applied = _nf1291_apply(manager, request_id, prepared)
    assert applied == {"ok": False, "reason": "worker_bridge_write_gate_closed"}
    assert source.read_bytes() == b"before\nsecond\n"


def test_nf1373_bridge_derives_idempotency_key_the_model_omitted(nf1291_editor_bridge):
    """Request de6bf0a1: deepseek omitted the key 4 more times after it was named."""
    manager, request = nf1291_editor_bridge
    request_id = "1" * 32
    source, *_ = request(request_id)
    prepared = _nf1291_prepare(manager, request_id)
    call = {"target_id": prepared["target_id"], "new": "after\n"}
    applied = manager.invoke_vscode_lm_worker_tool(
        request_id, "aiworkhub_worker_semantic_edit_apply", {**call, "provider_call_id": "nf1373.a"},
    )
    assert applied["ok"] is True and applied["idempotent_replay"] is False
    replay = manager.invoke_vscode_lm_worker_tool(
        request_id, "aiworkhub_worker_semantic_edit_apply", {**call, "provider_call_id": "nf1373.b"},
    )
    assert replay["ok"] is True and replay["idempotent_replay"] is True
    assert source.read_bytes() == b"after\nsecond\n"


def test_nf1291_source_graph_delivery_is_not_reemitted(nf1291_editor_bridge, monkeypatch):
    manager, request = nf1291_editor_bridge
    request_id = "1" * 32
    source, *_ = request(request_id)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    graph = {"ok": True, "content": json.dumps({"matches": [{
        "file_path": "src/app.py", "line_start": 1, "line_end": 1,
        "source": "before", "freshness": {"state": "fresh", "disk_source_hash": digest},
    }]})}
    monkeypatch.setattr(worker_ai_tools_mcp, "source_graph_query", lambda *_args, **_kwargs: graph)
    assert manager.invoke_vscode_lm_worker_tool(
        request_id, "aiworkhub_manager_source_graph_query",
        {"mode": "body", "query": "app", "target": "src/app.py",
         "provider_call_id": "nf1291.source"},
    )["ok"] is True
    prepared = _nf1291_prepare(manager, request_id)
    assert prepared["ok"] is True and "fragment" not in prepared
    assert prepared["fragment_bytes_avoided"] > 0
    assert _nf1291_apply(manager, request_id, prepared)["preimage_verified"] is True


def test_nf1291_nondurable_apply_never_becomes_success(nf1291_editor_bridge, monkeypatch):
    manager, request = nf1291_editor_bridge
    request_id = "1" * 32
    _source, _path, _meta, _event, ledger, key = request(request_id)
    prepared = _nf1291_prepare(manager, request_id)
    monkeypatch.setattr(worker_ai_tools_mcp, "_append_audit", lambda *_args, **_kwargs: False)
    applied = _nf1291_apply(manager, request_id, prepared)
    assert applied["ok"] is False and applied["reason"] == "semantic_edit_apply_not_durable"
    assert manager._vscode_lm_semantic_sessions[request_id][1]._receipts == {}
    verified = worker_ai_tools_mcp.verify_audit_ledger(
        ledger, key, task_id="NF1291_TEST", runner="editor_test",
        topic="semantic_restore", request_id=request_id,
    )
    assert verified["ok"] is True and verified["semantic_edit_apply_receipts"] == []


def test_glm_bridge_tool_runs_with_exact_worker_audit_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    process_dir = repo / ".aiworkhub" / "runtime" / "processes"
    process_dir.mkdir(parents=True)
    request_id = "d" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    source_file = workspace / "src" / "app.py"
    source_file.parent.mkdir()
    source_file.write_bytes(b"before\ndef target():\n    return 1\nafter\n")
    home.mkdir()
    ledger = home / "audit.jsonl"
    key = home / "audit.key"
    ledger.write_text("", encoding="utf-8")
    key.write_bytes(b"k" * 32)
    overlay_path = home / "task_mcp_worker_runtime" / "rework_overlay.json"
    overlay_path.parent.mkdir()
    overlay_payload = {
        "successor_task_id": "GLM_BRIDGE_TEST",
        "successor_request_id": request_id,
        "predecessor_task_id": "GLM_BRIDGE_TEST",
        "predecessor_request_id": "e" * 32,
        "authority_repo": str(repo),
        "files": [],
    }
    overlay_payload["canonical_digest"] = hashlib.sha256(
        json.dumps(overlay_payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    overlay_path.write_text(json.dumps(overlay_payload), encoding="utf-8")
    metadata_path = process_dir / f"{request_id}.request.json"
    metadata_path.write_text(json.dumps({
        "request_id": request_id,
        "task_id": "GLM_BRIDGE_TEST",
        "runner": "glm52_bridge_test",
        "topic": "bridge_test",
        "adapter_id": "glm_vscode_lm",
        "workspace": {"path": str(workspace), "home": str(home)},
        "worker_mcp": {
            "authority_repo": str(repo),
            "source_graph_targets": ["src/aiworkhub"],
            "allowed_writes": ["src/*.py"],
            "session_topic": "bounded bridge test",
            "audit_ledger_path": str(ledger),
            "audit_hmac_key_path": str(key),
            "source_graph_authority": {
                "authority_source": "rework_overlay",
                "authority_state": "request_scoped_predecessor",
                "packet_path": str(overlay_path),
                "target_request_id": overlay_payload["predecessor_request_id"],
                "target_task_id": overlay_payload["predecessor_task_id"],
                "packet_sha256": overlay_payload["canonical_digest"],
            },
        },
    }), encoding="utf-8")
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir,
        isolation_enabled=False,
    )
    event = {
        "request_id": request_id,
        "adapter_id": "glm_vscode_lm",
        "state": "running",
        "metadata_path": str(metadata_path),
    }
    monkeypatch.setattr(manager, "_request_events", lambda _rid: [event])
    observed: dict[str, object] = {}

    def _source(ctx: worker_ai_tools_mcp.WorkerToolContext, **kwargs: object) -> dict[str, object]:
        observed.update({"ctx": ctx, "kwargs": kwargs})
        return {"ok": True, "tool": "source_graph", "hit_count": 1}

    monkeypatch.setattr(worker_ai_tools_mcp, "source_graph_query", _source)
    result = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_manager_source_graph_query",
        {"mode": "focus", "query": "bridge", "budget": 16},
    )
    ctx = observed["ctx"]
    assert result["ok"] is True
    assert isinstance(ctx, worker_ai_tools_mcp.WorkerToolContext)
    assert ctx.request_id == request_id
    assert ctx.task_id == "GLM_BRIDGE_TEST"
    assert ctx.authority_repo == repo.resolve()
    assert ctx.audit_ledger_path == ledger
    assert ctx.rework_overlay_packet == overlay_payload
    assert ctx.rework_overlay_packet_path == overlay_path
    assert observed["kwargs"] == {"mode": "focus", "query": "bridge", "budget": 16}

    prepared = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_manager_semantic_edit_prepare",
        {"file_path": "src/app.py", "start_line": 2, "end_line": 3,
         "expected_first_line": "def target():", "expected_last_line": "return 1"},
    )
    assert prepared["ok"] is True
    assert prepared["fragment"] == "def target():\n    return 1\n"
    assert "anchor_relocated_from" not in prepared
    assert prepared["file_bytes"] > prepared["fragment_bytes"]
    assert prepared["token_savings_claimed"] is False

    text_provider_alias = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_manager_semantic_edit_prepare",
        {"path": "src/app.py", "start_line": 2, "end_line": 3},
    )
    assert text_provider_alias["ok"] is True
    assert text_provider_alias["path"] == "src/app.py"
    assert text_provider_alias["fragment"] == prepared["fragment"]

    # NF-2026-01533: anchors that match nowhere near are refused with the real
    # lines rather than bound to whatever the numbers point at.
    refused = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_manager_semantic_edit_prepare",
        {"path": "src/app.py", "start_line": 2, "end_line": 3,
         "expected_first_line": "def other():", "expected_last_line": "return 1"},
    )
    assert refused["ok"] is False
    assert refused["reason"] == "semantic_edit_anchor_mismatch:src/app.py"
    assert refused["actual_first_line"] == "def target():"
    assert refused["candidates"] == []

    # NF1291: use the advertised worker pair, not the legacy manager alias.
    monkeypatch.setenv(process_launcher.ALLOW_WRITES_ENV, "1")
    # A range one line short of its anchors is moved onto them by the bridge.
    worker_prepared = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_worker_semantic_edit_prepare",
        {"file_path": "src/app.py", "start_line": 1, "end_line": 2,
         "expected_first_line": "def target():", "expected_last_line": "return 1",
         "provider_call_id": "nf1291.prepare"},
    )
    assert worker_prepared["ok"] is True, worker_prepared
    assert (worker_prepared["start_line"], worker_prepared["end_line"]) == (2, 3)
    assert worker_prepared["anchor_relocated_from"] == {"start_line": 1, "end_line": 2}
    replacement = "def target():\n    return 2\n"
    apply_input = {
        "target_id": worker_prepared["target_id"], "new": replacement,
        "idempotency_key": "nf1291.apply", "provider_call_id": "nf1291.apply",
    }
    applied = manager.invoke_vscode_lm_worker_tool(
        request_id, "aiworkhub_worker_semantic_edit_apply", dict(apply_input),
    )
    assert applied["ok"] is True, applied
    assert (applied["start_line"], applied["end_line"]) == (2, 3)
    assert source_file.read_bytes() == b"before\ndef target():\n    return 2\nafter\n"
    assert applied["before_sha256"] == worker_prepared["current_sha256"]
    assert applied["preimage_verified"] is True
    replay = manager.invoke_vscode_lm_worker_tool(
        request_id, "aiworkhub_worker_semantic_edit_apply", dict(apply_input),
    )
    assert replay["ok"] is True and replay["idempotent_replay"] is True
    verification = worker_ai_tools_mcp.verify_audit_ledger(
        ledger, key, task_id="GLM_BRIDGE_TEST", runner="glm52_bridge_test",
        topic="bridge_test", request_id=request_id,
    )
    assert verification["ok"] is True
    assert len(verification["semantic_edit_apply_receipts"]) == 1
    audit_rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    apply_rows = [row for row in audit_rows if row.get("tool") == "semantic_edit_apply"]
    assert apply_rows and all(row["provider_call_id"] == "nf1291.apply" for row in apply_rows)

    def _session_intent(
        bound_ctx: worker_ai_tools_mcp.WorkerToolContext, **kwargs: object,
    ) -> dict[str, object]:
        observed.update({"intent_ctx": bound_ctx, "intent_kwargs": kwargs})
        return {"ok": True, "status": "pending_manager_review", "intent_id": "f" * 64}

    monkeypatch.setattr(worker_ai_tools_mcp, "session_write_intent", _session_intent)
    intent = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_manager_session_write_intent",
        {
            "action": "checkpoint",
            "content": "bounded",
            "idempotency_key": "session:bridge:0001",
            "provenance": "bridge test",
        },
    )
    assert intent["status"] == "pending_manager_review"
    assert observed["intent_ctx"] is ctx or observed["intent_ctx"].request_id == request_id
    assert observed["intent_kwargs"] == {
        "action": "checkpoint",
        "content": "bounded",
        "idempotency_key": "session:bridge:0001",
        "provenance": "bridge test",
    }

    tampered = dict(overlay_payload)
    tampered["files"] = [{"path": "src/app.py", "sha256": "0" * 64}]
    overlay_path.write_text(json.dumps(tampered), encoding="utf-8")
    rejected = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_manager_source_graph_query",
        {"mode": "focus", "query": "bridge", "budget": 16},
    )
    assert rejected["ok"] is False
    assert rejected["reason"].startswith(
        "worker_bridge_rework_overlay_verification_failed:rework_packet_digest_mismatch"
    )

    with overlay_path.open("wb") as handle:
        handle.truncate(worker_ai_tools_mcp.MAX_REWORK_OVERLAY_PACKET_BYTES + 1)
    oversized = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_manager_source_graph_query",
        {"mode": "focus", "query": "bridge", "budget": 16},
    )
    assert oversized == {
        "ok": False,
        "reason": "worker_bridge_rework_overlay_too_large",
    }

    overlay_path.unlink()
    missing = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_manager_source_graph_query",
        {"mode": "focus", "query": "bridge", "budget": 16},
    )
    assert missing == {
        "ok": False,
        "reason": "worker_bridge_rework_overlay_unreadable",
    }

    symlink_target = home / "overlay-target.json"
    symlink_target.write_text(json.dumps(overlay_payload), encoding="utf-8")
    try:
        overlay_path.symlink_to(symlink_target)
    except OSError:
        pass  # Native Windows may deny unprivileged symlink creation.
    else:
        symlinked = manager.invoke_vscode_lm_worker_tool(
            request_id,
            "aiworkhub_manager_source_graph_query",
            {"mode": "focus", "query": "bridge", "budget": 16},
        )
        assert symlinked == {
            "ok": False,
            "reason": "worker_bridge_rework_overlay_symlink_forbidden",
        }


def test_bridge_dispatches_reviewer_packet_read_with_server_side_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file-transport reviewer must be able to read its own evidence.

    When a review packet is too large to inline, ``quality_reviewer`` tells the
    reviewer to call ``aiworkhub_worker_quality_review_packet_read`` with no
    arguments, and forbids supplying a path or identity to it.  The
    editor-hosted bridge dispatched every other reviewer tool but not that one,
    so the call fell through to ``worker_bridge_tool_not_allowed`` and the
    reviewer could never see what it was reviewing.

    This is a read on the way IN; the reviewer prompt's ban on submission tools
    is untouched.  Identity is server-side by construction: the packet path
    comes from the request metadata the launcher wrote, so a provider that
    invents a path cannot redirect the read.
    """

    repo = _repo(tmp_path)
    process_dir = repo / ".aiworkhub" / "runtime" / "processes"
    process_dir.mkdir(parents=True)
    request_id = "c" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    candidate = workspace / "src" / "app.py"
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"def target():\n    return 1\n")
    home.mkdir(parents=True)
    ledger = home / "audit.jsonl"
    key = home / "audit.key"
    ledger.write_text("", encoding="utf-8")
    key.write_bytes(b"k" * 32)
    packet = quality_reviewer.build_review_packet(
        request_id=request_id,
        task_id="PACKET_READ_BRIDGE_TEST",
        claim_epoch=1,
        worker_provider="glm",
        changed_path_hashes={
            "src/app.py": hashlib.sha256(candidate.read_bytes()).hexdigest()
        },
        objective="the reviewer must be able to read this packet",
        validation=["python3 -m pytest -q"],
    )
    packet_path = home / "review-packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    # The packet a provider must never be able to redirect the read to.
    decoy = home / "decoy-packet.json"
    decoy.write_text(json.dumps({"schema_id": "not-a-packet"}), encoding="utf-8")
    metadata_path = process_dir / f"{request_id}.request.json"
    metadata_path.write_text(json.dumps({
        "request_id": request_id,
        "task_id": "PACKET_READ_BRIDGE_TEST",
        "runner": "glm52_bridge_test",
        "topic": "quality_review",
        "adapter_id": "glm_vscode_lm",
        "workspace": {"path": str(workspace), "home": str(home)},
        "worker_mcp": {
            "authority_repo": str(repo),
            "source_graph_targets": ["src"],
            "allowed_writes": [],
            "session_topic": "bounded review",
            "audit_ledger_path": str(ledger),
            "audit_hmac_key_path": str(key),
        },
        "quality_review": {
            "lens": "correctness",
            "packet_sha256": packet["packet_sha256"],
            "packet_path": str(packet_path),
        },
    }), encoding="utf-8")
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir,
        isolation_enabled=False,
    )
    event = {
        "request_id": request_id,
        "adapter_id": "glm_vscode_lm",
        "state": "running",
        "metadata_path": str(metadata_path),
    }
    monkeypatch.setattr(manager, "_request_events", lambda _rid: [event])

    result = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_worker_quality_review_packet_read",
        {},
    )
    # The read is paged under the host inline limit (NF-2026-01029): a small
    # packet is one part whose text is the canonical packet body.
    assert {key: result[key] for key in ("ok", "tool", "packet_sha256", "part", "part_count")} == {
        "ok": True,
        "tool": "quality_review_packet_read",
        "packet_sha256": packet["packet_sha256"],
        "part": 0,
        "part_count": 1,
    }
    assert json.loads(result["text"]) == {
        key: value for key, value in packet.items() if key != "packet_sha256"
    }

    # A provider that supplies a path or an identity is ignored, never obeyed,
    # and never punished for the call the prompt told it to make.
    redirected = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_worker_quality_review_packet_read",
        {
            "path": str(decoy),
            "packet_path": str(decoy),
            "task_id": "SOME_OTHER_TASK",
        },
    )
    assert redirected == result

    # The bridge ran it with the launched worker's own HMAC audit identity, so
    # completion gates observe genuine worker tool use.
    verification = worker_ai_tools_mcp.verify_audit_ledger(
        ledger,
        key,
        task_id="PACKET_READ_BRIDGE_TEST",
        runner="glm52_bridge_test",
        topic="quality_review",
        request_id=request_id,
    )
    assert verification["ok"] is True
    assert verification["entries_tampered"] == 0
    assert (
        verification["successful_call_count_by_tool"]["quality_review_packet_read"]
        == 2
    )


def _progress_payload(*, sequence: int = 1) -> dict[str, object]:
    return {
        "schema_id": vscode_lm_bridge.PROGRESS_RECEIPT_SCHEMA_ID,
        "request_id": "a" * 32,
        "repo_id": "repo_test",
        "sequence": sequence,
        "phase": "tool_turn",
        "updated_at": "2026-08-06T08:00:00+00:00",
        "tool_name": "aiworkhub_worker_quality_review_submit",
        "tool_state": "failed",
        "elapsed_ms": 120001,
        "error_code": "mcp_request_timeout",
        "timeout_phase": "request_wait",
        "timeout_ms": 120000,
    }


def test_progress_receipt_missing_is_backward_compatible_no_progress(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    assert vscode_lm_bridge.read_progress_receipt(
        missing, "a" * 32, "repo_test",
    ) == {}
    assert vscode_lm_worker._read_progress_with_retry(
        missing,
        "a" * 32,
        "repo_test",
        defer_transient=False,
    ) == ({}, None)


def test_progress_receipt_is_owner_private_identity_bound_and_monotonic(tmp_path: Path) -> None:
    progress = tmp_path / "progress.json"
    vscode_lm_bridge._atomic_json(progress, _progress_payload(sequence=2))
    receipt = vscode_lm_bridge.read_progress_receipt(
        progress,
        "a" * 32,
        "repo_test",
        owner_uid=os.getuid() if hasattr(os, "getuid") else None,
        previous_sequence=1,
    )
    assert receipt["sequence"] == 2
    assert receipt["tool_name"] == "aiworkhub_worker_quality_review_submit"
    assert receipt["timeout_phase"] == "request_wait"
    with pytest.raises(vscode_lm_bridge.BridgeError, match="bridge_progress_non_monotonic"):
        vscode_lm_bridge.read_progress_receipt(
            progress, "a" * 32, "repo_test", previous_sequence=2,
        )


def test_progress_receipt_persistent_malformed_json_fails_closed(tmp_path: Path) -> None:
    progress = tmp_path / "progress.json"
    progress.write_text("{", encoding="utf-8")
    if os.name != "nt":
        os.chmod(progress, 0o600)

    with pytest.raises(vscode_lm_bridge.BridgeError) as captured:
        vscode_lm_bridge.read_progress_receipt(progress, "a" * 32, "repo_test")

    diagnostic = str(captured.value)
    assert diagnostic.startswith("bridge_progress_invalid_json:line=1:column=2:")
    assert "bytes=1" in diagnostic
    assert f"sha256={hashlib.sha256(b'{').hexdigest()}" in diagnostic


def test_progress_receipt_present_unsafe_sidecars_fail_closed(tmp_path: Path) -> None:
    progress = tmp_path / "progress.json"
    vscode_lm_bridge._atomic_json(progress, _progress_payload())
    if os.name != "nt":
        os.chmod(progress, 0o644)
        with pytest.raises(vscode_lm_bridge.BridgeError, match="bridge_progress_insecure_mode"):
            vscode_lm_bridge.read_progress_receipt(progress, "a" * 32, "repo_test")
    progress.unlink()
    progress.symlink_to(tmp_path / "absent-target.json")
    with pytest.raises(vscode_lm_bridge.BridgeError, match="bridge_progress_symlink"):
        vscode_lm_bridge.read_progress_receipt(progress, "a" * 32, "repo_test")


def test_progress_receipt_open_handle_rejects_aba_swapped_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    progress = tmp_path / "progress.json"
    saved = tmp_path / "saved.json"
    forged = tmp_path / "forged.json"
    vscode_lm_bridge._atomic_json(progress, _progress_payload(sequence=1))
    forged_payload = _progress_payload(sequence=99)
    forged_payload["phase"] = "final_edit"
    vscode_lm_bridge._atomic_json(forged, forged_payload)

    real_read_bytes = Path.read_bytes
    real_open = vscode_lm_bridge.os.open

    def path_read_aba(path: Path) -> bytes:
        if path != progress:
            return real_read_bytes(path)
        progress.rename(saved)
        try:
            return real_read_bytes(forged)
        finally:
            saved.rename(progress)

    def redirected_open(path: str | os.PathLike[str], flags: int) -> int:
        if Path(path) == progress:
            return real_open(forged, flags)
        return real_open(path, flags)

    # The old path-based implementation accepted the forged bytes after the
    # path was restored.  The handle-bound implementation detects that the
    # opened file identity does not match the pre-open lstat identity.
    monkeypatch.setattr(Path, "read_bytes", path_read_aba)
    monkeypatch.setattr(vscode_lm_bridge.os, "open", redirected_open)
    with pytest.raises(
        vscode_lm_bridge.ProgressReadTransientError,
        match="bridge_progress_snapshot_changed",
    ):
        vscode_lm_bridge.read_progress_receipt_snapshot(
            progress, "a" * 32, "repo_test",
        )

    assert json.loads(progress.read_text(encoding="utf-8"))["sequence"] == 1


def test_progress_security_failure_receipt_is_structured_and_path_free(
    tmp_path: Path,
) -> None:
    progress = tmp_path / "sensitive-parent" / "progress.json"
    progress.parent.mkdir()
    vscode_lm_bridge._atomic_json(progress, _progress_payload(sequence=7))

    with pytest.raises(vscode_lm_bridge.ProgressReceiptSecurityError) as captured:
        vscode_lm_bridge.read_progress_receipt(
            progress,
            "a" * 32,
            "different_repo",
        )

    assert captured.value.receipt == {
        "schema_id": "aiworkhub.vscode_lm.progress_security_failure.v1",
        "validation_phase": "repository_identity",
        "invariant": "bridge_progress_repo_mismatch",
        "observed_sequence": 7,
    }
    assert str(progress) not in json.dumps(captured.value.receipt)


def test_worker_streams_monotonic_progress_before_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    repo_id = repository_state.inspect_repository(repo).manifest.repo_id
    _host(root, repo_id, models=["glm-5.2"])
    request_id = "a" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="Return one bounded edit.",
        model="glm-5.2",
        allowed_writes=["out.txt"],
        timeout_seconds=30,
    )
    progress_path = Path(
        json.loads(request.worker_spec_path.read_text(encoding="utf-8"))["progress_path"]
    )
    response = {
        "schema_id": vscode_lm_bridge.RESPONSE_SCHEMA_ID,
        "request_id": request_id,
        "repo_id": repo_id,
        "model": {"id": "glm-5.2"},
        "text": json.dumps({
            "schema_id": vscode_lm_bridge.EDIT_RESPONSE_SCHEMA_ID,
            "summary": "done",
            "creates": [{"path": "out.txt", "content": "ok\n"}],
            "edits": [],
        }),
        "error": "",
        **_response_decision(request),
    }
    sleeps = 0
    progress_read_failures = 0
    real_os_read = vscode_lm_bridge.os.read

    def transient_progress_read(fd: int, size: int) -> bytes:
        nonlocal progress_read_failures
        if progress_read_failures < 2:
            progress_read_failures += 1
            raise PermissionError(13, "simulated Windows sharing violation")
        return real_os_read(fd, size)

    def advance(_seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 1:
            vscode_lm_bridge._atomic_json(
                progress_path,
                {
                    "schema_id": vscode_lm_bridge.PROGRESS_RECEIPT_SCHEMA_ID,
                    "request_id": request_id,
                    "repo_id": repo_id,
                    "sequence": 1,
                    "phase": "tool_turn",
                    "updated_at": "2026-08-06T08:00:00+00:00",
                },
            )
        elif sleeps == 2:
            vscode_lm_bridge._atomic_json(
                progress_path,
                {
                    "schema_id": vscode_lm_bridge.PROGRESS_RECEIPT_SCHEMA_ID,
                    "request_id": request_id,
                    "repo_id": repo_id,
                    "sequence": 2,
                    "phase": "tool_turn",
                    "updated_at": "2026-08-06T08:00:01+00:00",
                },
            )
        elif sleeps == 5:
            vscode_lm_bridge._atomic_json(request.response_path, response)

    monkeypatch.setattr(vscode_lm_bridge.os, "read", transient_progress_read)
    monkeypatch.setattr(vscode_lm_worker.time, "sleep", advance)

    result = vscode_lm_worker.run(request.worker_spec_path)

    output = capsys.readouterr().out
    records = [json.loads(line) for line in output.splitlines() if line]
    progress_records = [record for record in records if record.get("type") == "aiworkhub_progress"]
    assert len(progress_records) == 1
    progress = progress_records[0]
    activity_status = [record for record in records
                       if record.get("type") == "aiworkhub_tool_activity"]
    assert activity_status == [{
        "type": "aiworkhub_tool_activity", "kind": "status",
        "capture_status": "unknown", "request_id": request_id, "repo_id": repo_id,
        "final_drain": True, "capture_end": False, "dropped_events": None,
        "rejected_capture": False,
    }]
    assert len(records) == 2
    assert progress == {
        "phase": "tool_turn",
        "sequence": 2,
        "type": "aiworkhub_progress",
        "updated_at": "2026-08-06T08:00:01+00:00",
    }
    assert sleeps == 5
    assert progress_read_failures == 2
    assert result["is_error"] is False


def test_worker_terminal_progress_read_persistent_error_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    repo_id = repository_state.inspect_repository(repo).manifest.repo_id
    _host(root, repo_id, models=["glm-5.2"])
    request_id = "b" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="Return one read-only result.",
        model="glm-5.2",
        allowed_writes=[],
        timeout_seconds=30,
    )
    worker_spec = json.loads(request.worker_spec_path.read_text(encoding="utf-8"))
    progress_path = Path(worker_spec["progress_path"])
    vscode_lm_bridge._atomic_json(
        progress_path,
        {
            **_progress_payload(sequence=1),
            "request_id": request_id,
            "repo_id": repo_id,
        },
    )
    vscode_lm_bridge._atomic_json(
        request.response_path,
        {
            "schema_id": vscode_lm_bridge.RESPONSE_SCHEMA_ID,
            "request_id": request_id,
            "repo_id": repo_id,
            "model": {"id": "glm-5.2"},
            "text": json.dumps({
                "schema_id": vscode_lm_bridge.EDIT_RESPONSE_SCHEMA_ID,
                "summary": "read only",
                "creates": [],
                "edits": [],
            }),
            "error": "",
            **_response_decision(request),
        },
    )
    progress_read_attempts = 0

    def persistently_denied(_fd: int) -> bytes:
        nonlocal progress_read_attempts
        progress_read_attempts += 1
        raise vscode_lm_bridge.ProgressReadTransientError(
            "bridge_progress_read_transient:operation=read:"
            "type=PermissionError:errno=13"
        )

    monkeypatch.setattr(vscode_lm_bridge, "_read_progress_fd", persistently_denied)
    with pytest.raises(RuntimeError) as captured:
        vscode_lm_worker.run(request.worker_spec_path)

    assert str(captured.value) == (
        "vscode_lm_progress_terminal_read_failed:"
        "bridge_progress_read_transient:operation=read:"
        "type=PermissionError:errno=13"
    )
    assert progress_read_attempts == vscode_lm_worker.PROGRESS_READ_MAX_ATTEMPTS


# ---------------------------------------------------------------------------
# NF-2026-00118 / NF-2026-00131: quality-review bridge transport regressions
# ---------------------------------------------------------------------------


def test_quality_review_bridge_request_includes_request_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A quality_review bridge request must carry request_kind=quality_review
    in the public request document so the extension can enforce the correct
    tool set and submission lifecycle."""
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    request_id = "a" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()

    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="Quality review of candidate workspace.",
        model="deepseek-v4-pro",
        allowed_writes=[],
        timeout_seconds=30,
        request_kind="quality_review",
    )

    assert request.request_id == request_id
    public_doc = json.loads(request.request_path.read_text(encoding="utf-8"))
    assert public_doc["request_kind"] == "quality_review"


def test_quality_review_bridge_rejects_invalid_request_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bridge must reject request_kind values other than worker or
    quality_review, failing closed rather than accepting a fabricated kind."""
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    request_id = "b" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()

    with pytest.raises(vscode_lm_bridge.BridgeError, match="bridge_request_kind_invalid"):
        vscode_lm_bridge.create_request(
            repo=repo,
            request_id=request_id,
            workspace_path=workspace,
            workspace_home=home,
            prompt="Invalid kind.",
            model="deepseek-v4-pro",
            allowed_writes=[],
            timeout_seconds=30,
            request_kind="manager",
        )


def test_quality_review_bridge_worker_spec_excludes_manager_tool_prefixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The private worker spec for a quality_review request must not contain
    manager-scoped tool references; the extension uses the spec identity to
    select the worker-only tool menu."""
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    request_id = "c" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()

    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="Review candidate.",
        model="deepseek-v4-pro",
        allowed_writes=[],
        timeout_seconds=30,
        request_kind="quality_review",
    )

    worker_spec = json.loads(request.worker_spec_path.read_text(encoding="utf-8"))
    spec_json = json.dumps(worker_spec, ensure_ascii=False)
    # Manager-scoped tool names must not appear in the worker spec
    assert "aiworkhub_manager_semantic_edit_prepare" not in spec_json
    assert "aiworkhub_manager_session_write_intent" not in spec_json
    assert "aiworkhub_manager_ai_memory_write_intent" not in spec_json
    assert "aiworkhub_manager_kb_write_intent" not in spec_json
    assert "aiworkhub_manager_context_graph_search" not in spec_json


def test_quality_review_bridge_preserves_large_prompt_without_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A quality_review prompt must be transmitted in full through the bridge
    request document — the bridge must not silently truncate a prompt that
    fits within MAX_PROMPT_BYTES."""
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    request_id = "d" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()

    # Build a prompt near but under MAX_PROMPT_BYTES
    large_prompt = "You are an independent quality reviewer.\n" + "VERIFY: " * 8192
    assert len(large_prompt.encode("utf-8")) < vscode_lm_bridge.MAX_PROMPT_BYTES

    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt=large_prompt,
        model="deepseek-v4-pro",
        allowed_writes=[],
        timeout_seconds=30,
        request_kind="quality_review",
    )

    public_doc = json.loads(request.request_path.read_text(encoding="utf-8"))
    assert public_doc["prompt"] == large_prompt
    assert len(public_doc["prompt"].encode("utf-8")) == len(large_prompt.encode("utf-8"))


def _required_output_request_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    request_id: str,
) -> tuple[Path, Path, Path, Path]:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir(mode=0o700)
    return root, repo, workspace, home


def test_create_request_omits_required_outputs_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_id = "e" * 32
    _root, repo, workspace, home = _required_output_request_env(
        tmp_path, monkeypatch, request_id=request_id
    )
    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="legacy request without required outputs",
        model="glm-5.2",
        allowed_writes=["src/app.py"],
        timeout_seconds=30,
    )
    published = json.loads(request.request_path.read_text(encoding="utf-8"))
    spec = json.loads(request.worker_spec_path.read_text(encoding="utf-8"))
    assert "required_outputs" not in published
    assert "required_outputs" not in spec


def test_create_request_publishes_normalized_required_outputs_identically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_id = "1" * 32
    _root, repo, workspace, home = _required_output_request_env(
        tmp_path, monkeypatch, request_id=request_id
    )
    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="stage required outputs",
        model="glm-5.2",
        allowed_writes=["./src/z.py", "src\\a.py", "docs/*.md"],
        required_outputs=["src/z.py", "  ./src/a.py  "],
        timeout_seconds=30,
    )
    published = json.loads(request.request_path.read_text(encoding="utf-8"))
    spec = json.loads(request.worker_spec_path.read_text(encoding="utf-8"))
    expected = ["src/a.py", "src/z.py"]
    assert published["required_outputs"] == expected
    assert spec["required_outputs"] == expected
    assert published["required_outputs"] is not spec["required_outputs"]
    assert published["required_outputs"] == spec["required_outputs"]


@pytest.mark.parametrize(
    ("required_outputs", "case_id"),
    [
        ("not-a-list", "non-list"),
        ({"src/app.py"}, "non-list-set"),
        ([1], "non-string"),
        ([""], "empty-path"),
        (["   "], "empty-whitespace"),
        (["src/app.py", "src/app.py"], "duplicate"),
        (["src/app.py", "./src/app.py"], "duplicate-normalized"),
        (["src/*.py"], "glob"),
        (["src/app?.py"], "glob-question"),
        (["/tmp/app.py"], "absolute"),
        (["C:/tmp/app.py"], "absolute-drive"),
        (["../secret.py"], "traversal"),
        (["src/../secret.py"], "traversal-inner"),
        (["src/missing.py"], "out-of-contract"),
    ],
    ids=[
        "non-list",
        "non-list-set",
        "non-string",
        "empty-path",
        "empty-whitespace",
        "duplicate",
        "duplicate-normalized",
        "glob",
        "glob-question",
        "absolute",
        "absolute-drive",
        "traversal",
        "traversal-inner",
        "out-of-contract",
    ],
)
def test_create_request_rejects_required_outputs_before_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    required_outputs: object,
    case_id: str,
) -> None:
    request_id = hashlib.sha256(case_id.encode("utf-8")).hexdigest()[:32]
    root, repo, workspace, home = _required_output_request_env(
        tmp_path, monkeypatch, request_id=request_id
    )
    repo_id = repository_state.inspect_repository(repo).manifest.repo_id
    with pytest.raises(
        vscode_lm_bridge.BridgeError,
        match="bridge_required_outputs_invalid",
    ):
        vscode_lm_bridge.create_request(
            repo=repo,
            request_id=request_id,
            workspace_path=workspace,
            workspace_home=home,
            prompt="must not publish invalid required outputs",
            model="glm-5.2",
            allowed_writes=["src/app.py", "docs/*.md"],
            required_outputs=required_outputs,  # type: ignore[arg-type]
            timeout_seconds=30,
        )
    assert not (home / ".aiworkhub_vscode_lm_worker.json").exists()
    assert not (root / "requests" / repo_id / f"{request_id}.json").exists()


def test_normalize_required_outputs_accepts_glob_covered_output() -> None:
    assert vscode_lm_bridge._normalize_required_outputs(
        ["tests/test_x.py", "./src/app.py", "docs/guide/a.md"],
        ["src/app.py", "tests/test_*.py", "docs/**/*.md"],
    ) == ["docs/guide/a.md", "src/app.py", "tests/test_x.py"]


def test_normalize_required_outputs_accepts_glob_equal_to_allowed_glob() -> None:
    assert vscode_lm_bridge._normalize_required_outputs(
        ["tests/test_*.py", "apps/dashboard/**"],
        ["src/app.py", "tests/test_*.py", "apps/dashboard/**"],
    ) == ["apps/dashboard/**", "tests/test_*.py"]


def test_normalize_required_outputs_refuses_unsafe_glob_even_if_allowed() -> None:
    for unsafe in ("../x/**", "/abs/**", "C:/abs/*.py", "tests/../x/*.py"):
        with pytest.raises(
            vscode_lm_bridge.BridgeError,
            match="bridge_required_outputs_invalid",
        ):
            vscode_lm_bridge._normalize_required_outputs([unsafe], [unsafe])


@pytest.mark.parametrize(
    "required_outputs",
    [
        ["tests/helper.py"],
        ["tests/sub/test_x.py"],
        ["src/other.py"],
        ["tests/*.py"],
        ["tests/../secret.py"],
        ["/abs/tests/test_*.py"],
    ],
    ids=["no-glob-match", "glob-single-segment", "no-exact-no-glob", "glob-broader-than-allowed", "traversal", "glob-absolute"],
)
def test_normalize_required_outputs_refuses_uncovered_with_glob_allowed(
    required_outputs: list[str],
) -> None:
    with pytest.raises(
        vscode_lm_bridge.BridgeError,
        match="bridge_required_outputs_invalid",
    ):
        vscode_lm_bridge._normalize_required_outputs(
            required_outputs, ["src/app.py", "tests/test_*.py"]
        )


def test_normalize_required_outputs_refuses_duplicate_glob_covered_output() -> None:
    with pytest.raises(
        vscode_lm_bridge.BridgeError,
        match="bridge_required_outputs_invalid",
    ):
        vscode_lm_bridge._normalize_required_outputs(
            ["tests/test_x.py", "./tests/test_x.py"], ["tests/test_*.py"]
        )

def test_read_only_review_allows_explicit_empty_required_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_id = "9" * 32
    _root, repo, workspace, home = _required_output_request_env(
        tmp_path, monkeypatch, request_id=request_id
    )
    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="read-only quality review",
        model="glm-5.2",
        allowed_writes=[],
        required_outputs=[],
        timeout_seconds=30,
        request_kind="quality_review",
    )
    published = json.loads(request.request_path.read_text(encoding="utf-8"))
    assert published["allowed_writes"] == []
    assert published["required_outputs"] == []


def test_writable_bridge_request_allows_explicit_empty_required_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_id = "8" * 32
    _root, repo, workspace, home = _required_output_request_env(
        tmp_path, monkeypatch, request_id=request_id
    )
    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="writable worker",
        model="glm-5.2",
        allowed_writes=["src/app.py"],
        required_outputs=[],
        timeout_seconds=30,
    )
    published = json.loads(request.request_path.read_text(encoding="utf-8"))
    worker_spec = json.loads(request.worker_spec_path.read_text(encoding="utf-8"))
    assert published["allowed_writes"] == ["src/app.py"]
    assert published["required_outputs"] == []
    assert worker_spec["required_outputs"] == []


def test_bridge_validates_and_forwards_provider_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NF389: the ProcessManager bridge exposes the exact fail-closed
    provider_call_id/provenance validators the worker audit ledger uses, and
    forwards validated provenance through the write-intent tool. Empty,
    oversized, malformed or spoofed identity fails closed with a named error
    before it can reach any audit row."""
    # 1. The bridge surface shares the worker ledger's fail-closed validators.
    assert (
        process_launcher.validate_provider_call_id
        is worker_ai_tools_mcp.validate_provider_call_id
    )
    assert process_launcher.validate_provenance is worker_ai_tools_mcp.validate_provenance
    assert process_launcher.validate_provider_call_id("pci_bridge_1") == "pci_bridge_1"
    assert process_launcher.validate_provenance("live") == "live"

    # 2. Empty/oversized/malformed provider_call_id and spoofed provenance fail
    #    closed with a named error at the bridge surface.
    for bad in (
        None, "", "x" * 33, "has space", "bad$char", "pci_bridge_1\n",
        "pci_bridge_1 ", 123, True, 3.14, ["pci"], {"id": "pci"},
    ):
        with pytest.raises(process_launcher.WorkerToolError) as exc:
            process_launcher.validate_provider_call_id(bad)
        assert "worker_mcp_provider_call_id" in str(exc.value)
    for bad in (None, "", "spoofed", "LIVE", "cached", 123, True, 3.14, ["live"], {"p": "live"}):
        with pytest.raises(process_launcher.WorkerToolError) as exc:
            process_launcher.validate_provenance(bad)
        assert "worker_mcp_provenance" in str(exc.value)

    class _StrLive:
        def __str__(self) -> str:
            return "live"

    with pytest.raises(process_launcher.WorkerToolError) as exc:
        process_launcher.validate_provenance(_StrLive())
    assert "worker_mcp_provenance" in str(exc.value)

    # 3. Validated provenance is forwarded through the bridge write-intent tool.
    repo = _repo(tmp_path)
    process_dir = repo / ".aiworkhub" / "runtime" / "processes"
    process_dir.mkdir(parents=True)
    request_id = "d" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    ledger = home / "audit.jsonl"
    key = home / "audit.key"
    ledger.write_text("", encoding="utf-8")
    key.write_bytes(b"k" * 32)
    metadata_path = process_dir / f"{request_id}.request.json"
    metadata_path.write_text(json.dumps({
        "request_id": request_id,
        "task_id": "GLM_BRIDGE_TEST",
        "runner": "glm52_bridge_test",
        "topic": "bridge_test",
        "adapter_id": "glm_vscode_lm",
        "workspace": {"path": str(workspace), "home": str(home)},
        "worker_mcp": {
            "authority_repo": str(repo),
            "source_graph_targets": ["src/aiworkhub"],
            "allowed_writes": ["src/*.py"],
            "session_topic": "bounded bridge test",
            "audit_ledger_path": str(ledger),
            "audit_hmac_key_path": str(key),
        },
    }), encoding="utf-8")
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir,
        isolation_enabled=False,
    )
    event = {
        "request_id": request_id,
        "adapter_id": "glm_vscode_lm",
        "state": "running",
        "metadata_path": str(metadata_path),
    }
    monkeypatch.setattr(manager, "_request_events", lambda _rid: [event])

    observed: dict[str, object] = {}

    def _session_intent(
        bound_ctx: worker_ai_tools_mcp.WorkerToolContext, **kwargs: object,
    ) -> dict[str, object]:
        observed.update({"ctx": bound_ctx, "kwargs": kwargs})
        return {"ok": True, "status": "pending_manager_review", "intent_id": "f" * 64}

    monkeypatch.setattr(worker_ai_tools_mcp, "session_write_intent", _session_intent)
    intent = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_manager_session_write_intent",
        {
            "action": "checkpoint",
            "content": "bounded",
            "idempotency_key": "session:bridge:nf389",
            "provenance": "live",
        },
    )
    assert intent["status"] == "pending_manager_review"
    assert observed["kwargs"]["provenance"] == "live"


def test_bridge_source_graph_dispatch_consumes_provider_call_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NF389 sealed correction: the bridge strips the authenticated
    provider_call_id from tool_input before dispatching source_graph_query, so
    the native call never raises TypeError, while the exact id still lands in
    the HMAC-covered audit row."""
    repo = _repo(tmp_path)
    process_dir = repo / ".aiworkhub" / "runtime" / "processes"
    process_dir.mkdir(parents=True)
    request_id = "e" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    ledger = home / "audit.jsonl"
    key = home / "audit.key"
    # Create the audit ledger/key with the same 0600 mode the coordinator
    # provisions (chmod/fchmod is seccomp-blocked in this sandbox, so the
    # mode must be set atomically at creation time).
    ledger_fd = os.open(ledger, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    os.close(ledger_fd)
    key_fd = os.open(key, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    os.write(key_fd, b"k" * 32)
    os.close(key_fd)
    metadata_path = process_dir / f"{request_id}.request.json"
    metadata_path.write_text(json.dumps({
        "request_id": request_id,
        "task_id": "GLM_BRIDGE_DISPATCH_TEST",
        "runner": "glm52_bridge_test",
        "topic": "bridge_test",
        "adapter_id": "glm_vscode_lm",
        "workspace": {"path": str(workspace), "home": str(home)},
        "worker_mcp": {
            "authority_repo": str(repo),
            "source_graph_targets": ["src/aiworkhub"],
            "allowed_writes": ["src/*.py"],
            "session_topic": "bounded bridge test",
            "audit_ledger_path": str(ledger),
            "audit_hmac_key_path": str(key),
        },
    }), encoding="utf-8")
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir,
        isolation_enabled=False,
    )
    event = {
        "request_id": request_id,
        "adapter_id": "glm_vscode_lm",
        "state": "running",
        "metadata_path": str(metadata_path),
    }
    monkeypatch.setattr(manager, "_request_events", lambda _rid: [event])

    observed: dict[str, object] = {}

    def _fake_source_graph(
        bound_ctx: worker_ai_tools_mcp.WorkerToolContext, **kwargs: object,
    ) -> dict[str, object]:
        observed["ctx"] = bound_ctx
        observed["kwargs"] = kwargs
        worker_ai_tools_mcp._append_audit(
            bound_ctx,
            tool="source_graph",
            ok=True,
            cache_hit=False,
            hit_count=0,
            bytes_returned=0,
            provenance="live",
        )
        return {"ok": True, "tool": "source_graph", "content": "{}", "hit_count": 0}

    monkeypatch.setattr(worker_ai_tools_mcp, "source_graph_query", _fake_source_graph)
    result = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_manager_source_graph_query",
        {
            "mode": "focus",
            "query": "nf389 dispatch",
            "provider_call_id": "pci_dispatch_id",
        },
    )
    assert result.get("ok") is True
    # No TypeError: the authenticated identity was consumed, not forwarded.
    assert "provider_call_id" not in observed["kwargs"]
    assert observed["kwargs"]["mode"] == "focus"
    assert observed["kwargs"]["query"] == "nf389 dispatch"

    verification = worker_ai_tools_mcp.verify_audit_ledger(
        ledger,
        key,
        task_id="GLM_BRIDGE_DISPATCH_TEST",
        runner="glm52_bridge_test",
        topic="bridge_test",
        request_id=request_id,
    )
    assert verification["entries_tampered"] == 0
    assert verification["provider_call_ids"] == ["pci_dispatch_id"]


def test_bridge_absent_vs_explicit_empty_identity(tmp_path: Path) -> None:
    """NF389/r6: an absent provider_call_id/provenance binds the empty sentinel,
    while an explicit empty value fails closed with the named error before any
    audit row can be reached."""
    repo = _repo(tmp_path)
    process_dir = repo / ".aiworkhub" / "runtime" / "processes"
    process_dir.mkdir(parents=True)
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir,
        isolation_enabled=False,
    )
    # Explicit empty provider_call_id fails closed at the bridge surface.
    result = manager.invoke_vscode_lm_worker_tool(
        "e" * 32,
        "aiworkhub_manager_source_graph_query",
        {"mode": "focus", "query": "x", "provider_call_id": ""},
    )
    assert result["ok"] is False
    assert result["reason"] == "worker_mcp_provider_call_id_empty"
    # Explicit empty provenance on the Source Graph dispatch fails closed.
    result = manager.invoke_vscode_lm_worker_tool(
        "e" * 32,
        "aiworkhub_manager_source_graph_query",
        {"mode": "focus", "query": "x", "provenance": ""},
    )
    assert result["ok"] is False
    assert result["reason"] == "worker_mcp_provenance_invalid"


def test_bridge_prefetch_provenance_auditable_never_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NF389/r6: the extension fallback prefetch propagates provenance="prefetch"
    through the bridge into the worker audit context, so it is auditable but
    never increments live_source_graph_calls; a genuine provider call (absent
    provenance -> live default) counts exactly once."""
    repo = _repo(tmp_path)
    process_dir = repo / ".aiworkhub" / "runtime" / "processes"
    process_dir.mkdir(parents=True)
    request_id = "f" * 32
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    ledger = home / "audit.jsonl"
    key = home / "audit.key"
    ledger_fd = os.open(ledger, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    os.close(ledger_fd)
    key_fd = os.open(key, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    os.write(key_fd, b"k" * 32)
    os.close(key_fd)
    metadata_path = process_dir / f"{request_id}.request.json"
    metadata_path.write_text(json.dumps({
        "request_id": request_id,
        "task_id": "GLM_BRIDGE_PREFETCH_TEST",
        "runner": "glm52_bridge_test",
        "topic": "bridge_test",
        "adapter_id": "glm_vscode_lm",
        "workspace": {"path": str(workspace), "home": str(home)},
        "worker_mcp": {
            "authority_repo": str(repo),
            "source_graph_targets": ["src/aiworkhub"],
            "allowed_writes": ["src/*.py"],
            "session_topic": "bounded bridge test",
            "audit_ledger_path": str(ledger),
            "audit_hmac_key_path": str(key),
        },
    }), encoding="utf-8")
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir,
        isolation_enabled=False,
    )
    event = {
        "request_id": request_id,
        "adapter_id": "glm_vscode_lm",
        "state": "running",
        "metadata_path": str(metadata_path),
    }
    monkeypatch.setattr(manager, "_request_events", lambda _rid: [event])

    observed_ctxs: list[worker_ai_tools_mcp.WorkerToolContext] = []
    observed_kwargs: list[dict[str, object]] = []

    def _fake_source_graph(
        bound_ctx: worker_ai_tools_mcp.WorkerToolContext, **kwargs: object,
    ) -> dict[str, object]:
        observed_ctxs.append(bound_ctx)
        observed_kwargs.append(kwargs)
        worker_ai_tools_mcp._append_audit(
            bound_ctx,
            tool="source_graph",
            ok=True,
            cache_hit=False,
            hit_count=0,
            bytes_returned=0,
            authority_source="canonical",
            authority_state="canonical_active",
            provenance=bound_ctx.provenance or "live",
        )
        return {"ok": True, "tool": "source_graph", "content": "{}", "hit_count": 0}

    monkeypatch.setattr(worker_ai_tools_mcp, "source_graph_query", _fake_source_graph)

    # 1. Prefetch branch: provenance="prefetch" is consumed and bound, never
    #    forwarded into the source_graph_query kwargs.
    prefetch = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_manager_source_graph_query",
        {"mode": "focus", "query": "nf389 prefetch", "provenance": "prefetch"},
    )
    assert prefetch.get("ok") is True
    assert observed_ctxs[-1].provenance == "prefetch"
    assert "provenance" not in observed_kwargs[-1]

    verification = worker_ai_tools_mcp.verify_audit_ledger(
        ledger,
        key,
        task_id="GLM_BRIDGE_PREFETCH_TEST",
        runner="glm52_bridge_test",
        topic="bridge_test",
        request_id=request_id,
    )
    assert verification["entries_tampered"] == 0
    assert verification["provenance_counts"] == {"prefetch": 1}
    assert verification["live_source_graph_calls"] == 0
    assert verification["fresh_source_graph_calls"] == 0

    # 2. Genuine provider call (absent provenance -> live default) counts once.
    live = manager.invoke_vscode_lm_worker_tool(
        request_id,
        "aiworkhub_manager_source_graph_query",
        {"mode": "focus", "query": "nf389 genuine"},
    )
    assert live.get("ok") is True
    assert observed_ctxs[-1].provenance == ""

    verification2 = worker_ai_tools_mcp.verify_audit_ledger(
        ledger,
        key,
        task_id="GLM_BRIDGE_PREFETCH_TEST",
        runner="glm52_bridge_test",
        topic="bridge_test",
        request_id=request_id,
    )
    assert verification2["provenance_counts"] == {"prefetch": 1, "live": 1}
    assert verification2["live_source_graph_calls"] == 1
    assert verification2["fresh_source_graph_calls"] == 1


def _effort_workspace(tmp_path: Path, request_id: str) -> tuple[Path, Path]:
    workspace = tmp_path / request_id / "worktree"
    home = tmp_path / request_id / "home"
    workspace.mkdir(parents=True)
    home.mkdir()
    return workspace, home


def test_create_request_worker_ordinary_code_selects_high_without_claiming_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    repo_id = repository_state.inspect_repository(repo).manifest.repo_id
    _host(root, repo_id, models=["glm-5.2"], access_state="granted_remembered")
    request_id = "b" * 32
    workspace, home = _effort_workspace(tmp_path, request_id)

    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="Ordinary repository coding.",
        model="glm-5.2",
        allowed_writes=[],
        timeout_seconds=30,
        token_budget={"cap_tokens": 2048},
    )
    payload = json.loads(request.request_path.read_text(encoding="utf-8"))
    decision = payload["reasoning_decision"]
    effort = decision["route_effort"]
    context = payload["model_context"]
    assert decision["schema_id"] == "aiworkhub.reasoning_policy.decision.v1"
    assert decision["profile"] == "canonical_high"
    assert decision["request"]["role"] == "implementer"
    assert decision["request"]["work_kind"] == "repository_coding"
    assert effort["applied"] is False
    assert effort["status"] == "unsupported"
    assert effort["applied_key"] is None
    assert context["capacity_tokens"] is None
    assert context["capacity_source"] == "unknown"
    assert context["prompt_byte_cap"] == vscode_lm_bridge.MAX_PROMPT_BYTES
    assert context["pad_prompt"] is False
    assert context["token_spend_cap_tokens"] is None


def test_create_request_critical_target_review_selects_maximum_and_applies_verified_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    repo_id = repository_state.inspect_repository(repo).manifest.repo_id
    _host(
        root,
        repo_id,
        models=["glm-5.2"],
        access_state="granted_remembered",
        metadata_extra={
            "maxInputTokens": 128000,
            "effortOptionKey": "reasoningEffort",
            "effortKeys": ["low", "medium", "high", "xhigh"],
        },
    )
    request_id = "c" * 32
    workspace, home = _effort_workspace(tmp_path, request_id)

    worker = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="Ordinary repository coding with verified keys.",
        model="glm-5.2",
        allowed_writes=[],
        timeout_seconds=30,
        token_budget={"cap_tokens": 512},
    )
    worker_payload = json.loads(worker.request_path.read_text(encoding="utf-8"))
    worker_effort = worker_payload["reasoning_decision"]["route_effort"]
    assert worker_payload["reasoning_decision"]["profile"] == "canonical_high"
    assert worker_effort["applied"] is True
    assert worker_effort["status"] == "applied"
    assert worker_effort["applied_key"] == "high"
    assert worker_effort["option_key"] == "reasoningEffort"
    assert worker_payload["model_context"]["capacity_tokens"] == 128000
    assert worker_payload["model_context"]["capacity_source"] == "model.maxInputTokens"
    assert worker_payload["model_context"]["token_spend_cap_tokens"] is None

    review_id = "d" * 32
    review_workspace, review_home = _effort_workspace(tmp_path, review_id)
    review = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=review_id,
        workspace_path=review_workspace,
        workspace_home=review_home,
        prompt="Quality review.",
        model="glm-5.2",
        allowed_writes=[],
        timeout_seconds=30,
        request_kind="quality_review",
        card={
            "role": "reviewer",
            "risk_tier": "critical",
            "work_kind": "correctness_review",
            "difficulty": "complex",
        },
        target_card={"risk_tier": "critical", "difficulty": "complex"},
        token_budget={"cap_tokens": 99},
    )
    review_payload = json.loads(review.request_path.read_text(encoding="utf-8"))
    review_effort = review_payload["reasoning_decision"]["route_effort"]
    assert review_payload["reasoning_decision"]["profile"] == "canonical_maximum"
    assert review_effort["applied"] is True
    assert review_effort["applied_key"] == "xhigh"
    assert review_payload["model_context"]["capacity_tokens"] == 128000
    assert review_payload["model_context"]["token_spend_cap_tokens"] is None

    undeclared_id = "e" * 32
    undeclared_workspace, undeclared_home = _effort_workspace(tmp_path, undeclared_id)
    undeclared = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=undeclared_id,
        workspace_path=undeclared_workspace,
        workspace_home=undeclared_home,
        prompt="Quality review of an undeclared target.",
        model="glm-5.2",
        allowed_writes=[],
        timeout_seconds=30,
        request_kind="quality_review",
        card={"role": "reviewer", "risk_tier": "critical"},
        token_budget={"cap_tokens": 99},
    )
    undeclared_payload = json.loads(undeclared.request_path.read_text(encoding="utf-8"))
    undeclared_effort = undeclared_payload["reasoning_decision"]["route_effort"]
    assert undeclared_payload["reasoning_decision"]["profile"] == "canonical_high"
    assert undeclared_effort["applied"] is True
    assert undeclared_effort["applied_key"] == "high"


def test_resolve_vscode_lm_reasoning_uses_card_and_never_applies_without_keys() -> None:
    decision, context = vscode_lm_bridge.resolve_vscode_lm_reasoning(
        request_kind="worker",
        model="glm-5.2",
        card={
            "role": "implementer",
            "risk_tier": "high",
            "work_kind": "architecture",
            "difficulty": "complex",
        },
        host_readiness={},
        token_budget={"cap_tokens": 32},
    )
    assert decision["profile"] == "canonical_high"
    assert decision["request"]["risk_tier"] == "high"
    assert decision["request"]["work_kind"] == "architecture"
    assert decision["request"]["difficulty"] == "complex"
    assert decision["route_effort"]["applied"] is False
    assert decision["route_effort"]["status"] == "unsupported"
    assert decision["route_effort"]["applied_key"] is None
    assert context["token_spend_cap_tokens"] is None
    assert context["pad_prompt"] is False


def test_resolve_vscode_lm_reasoning_applies_only_declared_selectable_keys() -> None:
    host = {
        "selected_model_entry": {
            "id": "glm-5.2",
            "maxInputTokens": 64000,
            "effortOptionKey": "reasoningEffort",
            "effortKeys": ["low", "medium", "high", "xhigh"],
        }
    }
    worker, worker_ctx = vscode_lm_bridge.resolve_vscode_lm_reasoning(
        request_kind="worker",
        model="glm-5.2",
        card={"risk_tier": "medium", "work_kind": "repository_coding"},
        host_readiness=host,
        token_budget={"cap_tokens": 8},
    )
    assert worker["profile"] == "canonical_high"
    assert worker["route_effort"]["applied"] is True
    assert worker["route_effort"]["applied_key"] == "high"
    assert worker["route_effort"]["option_key"] == "reasoningEffort"
    assert worker_ctx["capacity_tokens"] == 64000
    assert worker_ctx["capacity_source"] == "model.maxInputTokens"
    assert worker_ctx["token_spend_cap_tokens"] is None

    review, _review_ctx = vscode_lm_bridge.resolve_vscode_lm_reasoning(
        request_kind="quality_review",
        model="glm-5.2",
        card={
            "role": "reviewer",
            "risk_tier": "critical",
            "work_kind": "correctness_review",
            "difficulty": "complex",
        },
        host_readiness=host,
        target_card={"risk_tier": "critical", "difficulty": "complex"},
    )
    assert review["profile"] == "canonical_maximum"
    assert review["request"]["role"] == "reviewer"
    assert review["route_effort"]["applied_key"] == "xhigh"


def test_create_request_production_card_work_kinds_generic_and_bugfix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    repo_id = repository_state.inspect_repository(repo).manifest.repo_id
    _host(root, repo_id, models=["glm-5.2"], access_state="granted_remembered")
    for work_kind, request_id in (("generic", "e" * 32), ("bugfix", "f" * 32)):
        workspace, home = _effort_workspace(tmp_path, request_id)
        request = vscode_lm_bridge.create_request(
            repo=repo,
            request_id=request_id,
            workspace_path=workspace,
            workspace_home=home,
            prompt=f"Production {work_kind} card.",
            model="glm-5.2",
            allowed_writes=[],
            timeout_seconds=30,
            card={"work_kind": work_kind, "risk_tier": "medium"},
        )
        payload = json.loads(request.request_path.read_text(encoding="utf-8"))
        assert payload["reasoning_decision"]["request"]["work_kind"] == "repository_coding"
        assert payload["reasoning_decision"]["profile"] == "canonical_high"


def test_create_request_security_stays_security_and_review_stays_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    repo_id = repository_state.inspect_repository(repo).manifest.repo_id
    _host(root, repo_id, models=["glm-5.2"], access_state="granted_remembered")
    security_id = "a" * 32
    workspace, home = _effort_workspace(tmp_path, security_id)
    security = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=security_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="Security card.",
        model="glm-5.2",
        allowed_writes=[],
        timeout_seconds=30,
        card={"work_kind": "security"},
    )
    security_payload = json.loads(security.request_path.read_text(encoding="utf-8"))
    assert security_payload["reasoning_decision"]["request"]["work_kind"] == "security"
    review_id = "1" * 32
    review_workspace, review_home = _effort_workspace(tmp_path, review_id)
    review = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=review_id,
        workspace_path=review_workspace,
        workspace_home=review_home,
        prompt="Review card.",
        model="glm-5.2",
        allowed_writes=[],
        timeout_seconds=30,
        request_kind="quality_review",
        card={"work_kind": "generic"},
    )
    review_payload = json.loads(review.request_path.read_text(encoding="utf-8"))
    assert review_payload["reasoning_decision"]["request"]["work_kind"] == "correctness_review"
    assert review_payload["request_kind"] == "quality_review"


def test_create_request_reasoning_receipt_matches_request_json_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bridge"
    monkeypatch.setenv(vscode_lm_bridge.BRIDGE_ROOT_ENV, str(root))
    repo = _repo(tmp_path)
    repo_id = repository_state.inspect_repository(repo).manifest.repo_id
    _host(root, repo_id, models=["glm-5.2"], access_state="granted_remembered")
    request_id = "b" * 32
    workspace, home = _effort_workspace(tmp_path, request_id)
    request = vscode_lm_bridge.create_request(
        repo=repo,
        request_id=request_id,
        workspace_path=workspace,
        workspace_home=home,
        prompt="Receipt card.",
        model="glm-5.2",
        allowed_writes=[],
        timeout_seconds=30,
        card={"work_kind": "security"},
    )
    decision = json.loads(request.request_path.read_text(encoding="utf-8"))[
        "reasoning_decision"
    ]
    receipt = request.reasoning_receipt
    assert receipt is not None
    assert receipt["profile"] == decision["profile"]
    assert receipt["status"] == decision["route_effort"]["status"]
    assert receipt["applied"] is bool(decision["route_effort"]["applied"])
    assert receipt["provider_family"] == decision["request"]["provider_family"]
    assert receipt["difficulty"] == decision["request"]["difficulty"]


def test_vscode_lm_effort_request_maps_card_vocabulary_without_bridge_error() -> None:
    generic = vscode_lm_bridge.vscode_lm_effort_request(
        request_kind="worker", card={"work_kind": "generic"},
    )
    bugfix = vscode_lm_bridge.vscode_lm_effort_request(
        request_kind="worker", card={"work_kind": "bugfix"},
    )
    refactor = vscode_lm_bridge.vscode_lm_effort_request(
        request_kind="worker", card={"work_kind": "refactor"},
    )
    performance = vscode_lm_bridge.vscode_lm_effort_request(
        request_kind="worker", card={"work_kind": "performance"},
    )
    data_ml = vscode_lm_bridge.vscode_lm_effort_request(
        request_kind="worker", card={"work_kind": "data_ml"},
    )
    security = vscode_lm_bridge.vscode_lm_effort_request(
        request_kind="worker", card={"work_kind": "security"},
    )
    review = vscode_lm_bridge.vscode_lm_effort_request(
        request_kind="quality_review", card={"work_kind": "bugfix"},
    )
    assert generic.work_kind.value == "repository_coding"
    assert bugfix.work_kind.value == "repository_coding"
    assert refactor.work_kind.value == "repository_coding"
    assert performance.work_kind.value == "repository_coding"
    assert data_ml.work_kind.value == "repository_coding"
    assert security.work_kind.value == "security"
    assert review.work_kind.value == "correctness_review"


def test_resolve_vscode_lm_reasoning_review_effort_follows_the_target_card_and_lens() -> None:
    host = {
        "selected_model_entry": {
            "id": "glm-5.2",
            "maxInputTokens": 64000,
            "effortOptionKey": "reasoningEffort",
            "effortKeys": ["low", "medium", "high", "xhigh"],
        }
    }
    reviewer_card = {"role": "reviewer", "risk_tier": "critical", "difficulty": "complex"}
    benign = {"risk_tier": "low", "difficulty": "bounded"}

    baseline, _ctx = vscode_lm_bridge.resolve_vscode_lm_reasoning(
        request_kind="quality_review",
        model="glm-5.2",
        card=reviewer_card,
        host_readiness=host,
        target_card=benign,
        lens="correctness",
    )
    assert baseline["profile"] == "canonical_medium"
    assert baseline["route_effort"]["applied_key"] == "medium"

    security_lens, _ctx = vscode_lm_bridge.resolve_vscode_lm_reasoning(
        request_kind="quality_review",
        model="glm-5.2",
        card=reviewer_card,
        host_readiness=host,
        target_card=benign,
        lens="security",
    )
    assert security_lens["profile"] == "canonical_high"
    assert security_lens["request"]["review_lens"] == "security"
    assert security_lens["route_effort"]["applied_key"] == "high"

    risky_target, _ctx = vscode_lm_bridge.resolve_vscode_lm_reasoning(
        request_kind="quality_review",
        model="glm-5.2",
        card={"role": "reviewer", "risk_tier": "low"},
        host_readiness=host,
        target_card={"risk_tier": "high"},
        lens="correctness",
    )
    assert risky_target["profile"] == "canonical_high"
    assert risky_target["route_effort"]["applied_key"] == "high"

    critical_target, _ctx = vscode_lm_bridge.resolve_vscode_lm_reasoning(
        request_kind="quality_review",
        model="glm-5.2",
        card={"role": "reviewer", "risk_tier": "low"},
        host_readiness=host,
        target_card={"risk_tier": "critical"},
        lens="correctness",
    )
    assert critical_target["profile"] == "canonical_maximum"
    assert critical_target["route_effort"]["applied_key"] == "xhigh"

    security_target, _ctx = vscode_lm_bridge.resolve_vscode_lm_reasoning(
        request_kind="quality_review",
        model="glm-5.2",
        card={"role": "reviewer", "risk_tier": "low"},
        host_readiness=host,
        target_card={"risk_tier": "medium", "work_kind": "security"},
        lens="correctness",
    )
    assert security_target["profile"] == "canonical_high"
    assert security_target["request"]["work_kind"] == "security"

    unknown_target, _ctx = vscode_lm_bridge.resolve_vscode_lm_reasoning(
        request_kind="quality_review",
        model="glm-5.2",
        card={"role": "reviewer", "risk_tier": "low"},
        host_readiness=host,
    )
    assert unknown_target["profile"] == "canonical_high"
    assert unknown_target["route_effort"]["applied_key"] == "high"
