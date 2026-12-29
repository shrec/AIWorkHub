"""Audit of ``process_launcher_launch_isolated`` (AUDIT_WORKER_LAUNCH_20261229).

Every ``xfail`` below is a defect proven by a test that asserts the CORRECT
behaviour through ``ProcessManager._launch_isolated`` (the delegation the
``aiworkhub_agent_launch_task`` tool reaches) and fails today with an
``AssertionError``.  Each one has a passing control that runs the same setup
with a neighbouring input the code already handles.  The tests that carry no
marker are passing tests for branches no other test covers.  No test starts a
provider process: the spawn, the task engine and every collaborator are doubles.
"""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher
from aiworkhub import process_launcher_launch_isolated as pli
from aiworkhub import runtime_adapters
from aiworkhub import worker_workspace
from test_process_launcher_launch_isolated import _launch, _StubManager

REQUEST_ID = "R-audit-launch"
TASK_ID = "T-audit-launch"
REQUEST_SCHEMA = "aiworkhub.task_mcp.isolated_request.v1"


class _Stdin:
    def write(self, data: bytes) -> int:
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


class _Engine:
    """Task engine double that counts every call changing the card."""

    def __init__(self, *, claim_ok: bool) -> None:
        self.claim_ok = claim_ok
        self.claim_calls = 0
        self.failed: list[str] = []
        self.blockers: list[str] = []

    def claim_start_exact(self, *_a: object, **_k: object) -> dict[str, object]:
        self.claim_calls += 1
        if self.claim_ok:
            return {"ok": True, "card": {"claim_epoch": 1}}
        return {
            "ok": False,
            "returncode": 1,
            "stdout": "",
            "stderr": f"claim_conflict:task_id={TASK_ID}",
        }

    def mark_launch_failed(self, *_a: object, reason: str, **_k: object) -> dict[str, object]:
        self.failed.append(reason)
        return {"ok": True}

    def record_launch_blocker(self, *_a: object, reason: str, **_k: object) -> dict[str, object]:
        self.blockers.append(reason)
        return {"ok": True}


class _Manager(_StubManager):
    def __init__(self, authority: Path, process_dir: Path, *, fail_running_event: bool) -> None:
        super().__init__(authority)
        self.process_dir = process_dir
        self._live: dict[str, object] = {}
        self._lock = contextlib.nullcontext()
        self.fail_running_event = fail_running_event
        self.plan: object = None

    def _append_event(self, event: dict[str, object]) -> dict[str, object]:
        if self.fail_running_event and event.get("state") == "running":
            raise OSError("ledger write failed")
        return super()._append_event(event)

    def _preflight_card(self, *_a: object, **_k: object) -> dict[str, object]:
        return {
            "request_id": REQUEST_ID,
            "allowed_writes": ["src/a.py"],
            "required_outputs": ["src/a.py"],
        }

    def _with_dependency_inputs(self, card: dict[str, object]) -> dict[str, object]:
        return dict(card)

    def _resolve_provider_env(self, _adapter_id: str, model: str | None) -> tuple[None, str | None]:
        return None, model

    def _launch_reservation(self, _event: dict[str, object]) -> contextlib.AbstractContextManager[None]:
        return contextlib.nullcontext()

    def _terminal_authority_grant_path(self, request_id: str) -> Path:
        return self.process_dir / f"{request_id}.authority.json"

    def _terminal_authority_key(self) -> bytes:
        return b"test-key"

    def _build_adapter(self, **_kwargs: object) -> object:
        return self.plan

    def _popen(self, _argv: list[str], **_kwargs: object) -> object:
        return SimpleNamespace(pid=9191, stdin=_Stdin(), poll=lambda: None)

    def _monitor(self, _live: object) -> None:
        return None


def _prepare(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    claim_ok: bool = True,
    claim_allowed_writes: tuple[str, ...] = ("src/a.py",),
    fail_running_event: bool = False,
    start_ticks: int | None = 123,
) -> SimpleNamespace:
    base = tmp_path.resolve()
    authority = base / "authority"
    root = base / ".aiworkhub" / "runtime" / "worktrees" / REQUEST_ID
    workspace = worker_workspace.WorkerWorkspace(
        request_id=REQUEST_ID,
        repo=authority,
        path=root / "worktree",
        home=root / "home",
        allowed_writes=("src/a.py",),
        parent_baseline={},
        workspace_baseline={},
    )
    process_dir = base / "processes"
    for directory in (authority, workspace.path, workspace.home, process_dir):
        directory.mkdir(parents=True)
    (workspace.home / "claude.json").write_text("{}", encoding="utf-8")
    plan = runtime_adapters.RuntimeAdapterPlan(
        adapter_id="claude_cli",
        argv=[sys.executable, "-c", "pass"],
        cwd=str(workspace.path),
        executable=sys.executable,
        launchable=True,
        manual_only=False,
        validation_ok=True,
        validation_reason="",
        reasoning_decision=None,
        context_capacity=None,
        stdin_text="prompt-text",
    )
    runtime = SimpleNamespace(
        server_name="test-worker-mcp",
        tool_names=(),
        env={},
        audit_ledger_path=None,
        audit_hmac_key_path=None,
        claude_mcp_config_path=workspace.home / "claude.json",
        copilot_mcp_config_path=workspace.home / "copilot.json",
        codex_config_toml_path=workspace.home / "config.toml",
        kilo_config_path=workspace.home / "kilo.json",
        package_import_root=tmp_path,
    )
    manager = _Manager(authority, process_dir, fail_running_event=fail_running_event)
    manager.plan = plan
    ctx = SimpleNamespace(
        manager=manager,
        engine=_Engine(claim_ok=claim_ok),
        terminated=[],
        writes=[],
        provisioned_allowed_writes=[],
    )

    def _provision(_workspace: object, **kwargs: Any) -> SimpleNamespace:
        ctx.provisioned_allowed_writes.append(list(kwargs["allowed_writes"]))
        return runtime

    def _set(name: str, value: object) -> None:
        monkeypatch.setattr(process_launcher, name, value)

    monkeypatch.setattr(pli, "LAUNCH_EARLY_EXIT_PROBE_SECONDS", 0.0)
    monkeypatch.setattr(worker_workspace, "chmod_path", lambda *_a, **_k: None)
    monkeypatch.setattr(runtime_adapters, "probe_release", lambda _exe: {"ok": False})
    _set("launch_gates_open", lambda: True)
    _set("task_engine", ctx.engine)
    _set("_validate_adapter_identity", lambda *_a: None)
    _set("validate_workforce_identity", lambda _r, _a, model, **_k: model)
    _set("_memory_launch_admission", lambda: {"admit": True})
    _set("_external_readonly_dirs", lambda *_a: [])
    _set("_task_authority_repo", lambda *_a: authority)
    _set("_launch_project_context", lambda *_a: None)
    _set("_launch_source_graph_request", lambda *_a: None)
    _set("_sandbox_backend_for_adapter", lambda _adapter_id: "landlock")
    _set("sandbox_argv", lambda _ws, _adapter, argv, **_k: list(argv))
    _set("create_workspace", lambda *_a: workspace)
    _set("build_residual_contract_manifest", lambda *_a: [])
    _set("_materialize_worker_rework_overlay", lambda *_a, **_k: (None, None))
    _set("_materialize_crash_retry_packet", lambda *_a, **_k: (None, None))
    _set("_provision_worker_mcp_runtime_for_authority", _provision)
    _set("_worker_mcp_source_graph_targets", lambda _context: ("src/a.py",))
    _set("_worker_mcp_session_topic", lambda *_a: "topic")
    _set("build_worker_prompt", lambda **_k: "prompt-text")
    _set("worker_launch_env", lambda *_a, **_k: dict(os.environ))
    _set("worker_temp_environment", lambda _repo, _request_id: {})
    _set("worker_validation_affordance_env", lambda *_a, **_k: {})
    _set("_worker_launch_cwd", lambda path: str(path))
    _set("_worker_supervisor_script", lambda: tmp_path / "supervisor.py")
    _set("_touch_0600", lambda path: Path(path).write_text("", encoding="utf-8"))
    _set("chmod_path", lambda *_a: None)
    _set("write_json_0600", lambda path, data: ctx.writes.append((Path(path), data)))
    _set("_write_terminal_authority_grant", lambda *_a, **_k: None)
    _set("_release_launch_request_resources", lambda **_k: [])
    _set("_pid_start_ticks", lambda _pid: start_ticks)
    _set("process_group_launch_kwargs", lambda _name: {})
    _set("_terminate_process_group", lambda pid, *, grace_seconds: ctx.terminated.append((pid, grace_seconds)))
    _set(
        "_committed_claim_card",
        lambda _claim, **_k: {
            "request_id": REQUEST_ID,
            "claim_epoch": 1,
            "allowed_writes": list(claim_allowed_writes),
        },
    )
    return ctx


def _run(ctx: SimpleNamespace) -> dict[str, object]:
    return _launch(
        ctx.manager,
        task_id=TASK_ID,
        runner="claude",
        topic="topic",
        adapter_id="claude_cli",
        model=None,
        owner_prompt="",
        timeout_seconds=120,
    )


def _request_metadata(writes: list[tuple[Path, Any]]) -> dict[str, Any] | None:
    for _path, data in writes:
        if isinstance(data, dict) and data.get("schema_id") == REQUEST_SCHEMA:
            return data
    return None


# --- defect 1 (high): a failure after the spawn leaves the worker running ----


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT high src/aiworkhub/process_launcher_launch_isolated.py:2305-2387 and "
        "2427-2623: a failure after the supervisor spawn (ledger append, live row, "
        "monitor thread) reaches the handler, which marks the claimed card "
        "launch_failed and deletes the workspace but never terminates the spawned "
        "supervisor nor drops its _live entry; a worker keeps running on a released "
        "card (caller ProcessManager._launch_isolated <- aiworkhub_agent_launch_task)"
    ),
)
def test_failed_running_event_after_spawn_terminates_the_spawned_supervisor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _prepare(monkeypatch, tmp_path, fail_running_event=True)

    result = _run(ctx)

    assert result["ok"] is False
    assert [pid for pid, _grace in ctx.terminated] == [9191]
    assert REQUEST_ID not in ctx.manager._live


def test_control_unknown_supervisor_identity_after_spawn_terminates_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _prepare(monkeypatch, tmp_path, start_ticks=None)

    result = _run(ctx)

    assert result["ok"] is False
    assert ctx.terminated == [(9191, 5.0)]
    assert ctx.manager._live == {}
    assert len(ctx.engine.failed) == 1


# --- defect 2 (medium): prompt and runtime built from a card the claim replaced


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/process_launcher_launch_isolated.py:1896-1903 "
        "with 1431-1444 and 2034-2036: the claim swaps in the card committed by "
        "claim_start_exact, but the worker MCP runtime, workspace and prompt were "
        "built from the card read before the claim; a card amended during the ~20 s "
        "preparation gets a worker bounded by the old allowed_writes while request.json "
        "records the new ones (caller ProcessManager._launch_isolated <- "
        "aiworkhub_agent_launch_task)"
    ),
)
def test_request_metadata_records_the_scope_the_worker_runtime_was_built_with(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _prepare(monkeypatch, tmp_path, claim_allowed_writes=("src/a.py", "src/b.py"))

    _run(ctx)

    metadata = _request_metadata(ctx.writes)
    if metadata is not None:  # refusing the amended card writes no request.json
        assert metadata["worker_mcp"]["allowed_writes"] == ctx.provisioned_allowed_writes[0]


def test_control_request_metadata_matches_the_worker_runtime_when_the_card_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _prepare(monkeypatch, tmp_path)

    result = _run(ctx)

    metadata = _request_metadata(ctx.writes)
    assert result["ok"] is True
    assert metadata is not None
    assert metadata["worker_mcp"]["allowed_writes"] == ctx.provisioned_allowed_writes[0]


# --- defect 3 (low): the failure handler claims again after the claim failed ---


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/process_launcher_launch_isolated.py:2543-2554: when "
        "claim_start_exact itself was refused, the handler calls claim_start_exact a "
        "second time (a second write transaction that cannot win) and appends its "
        "refusal to the reason, so the stored cause reads claim_start_failed:X:"
        "launch_failure_claim_failed:X (caller ProcessManager._launch_isolated <- "
        "aiworkhub_agent_launch_task)"
    ),
)
def test_refused_claim_is_not_retried_by_the_failure_handler(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _prepare(monkeypatch, tmp_path, claim_ok=False)

    result = _run(ctx)

    assert result["ok"] is False
    assert ctx.engine.claim_calls == 1


def test_control_claimed_launch_failure_claims_once_and_releases_the_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _prepare(monkeypatch, tmp_path, start_ticks=None)

    result = _run(ctx)

    assert result["ok"] is False
    assert ctx.engine.claim_calls == 1
    assert len(ctx.engine.failed) == 1
    assert ctx.engine.blockers == []


# --- passing tests for branches no other test covers -------------------------


def test_duplicate_live_request_id_names_only_duplicate_refusals() -> None:
    assert pli.duplicate_live_request_id("duplicate_live_task:abc") == "abc"
    assert pli.duplicate_live_request_id("duplicate_reserved_task: def ") == "def"
    assert pli.duplicate_live_request_id("task_launch_already_attached:abc") == ""


def test_launch_release_failures_drops_only_the_reviewer_live_candidate_hold() -> None:
    held = pli.LIVE_CANDIDATE_RETAINED + "T-1"
    other = "cleanup_failed:permission"

    assert pli.launch_release_failures([held, other], reviewer=True) == [other]
    assert pli.launch_release_failures([held, other], reviewer=False) == [held, other]


class _JobDenied(PermissionError):
    winerror = 5


class _OtherDenied(PermissionError):
    winerror = 32


def test_popen_breaking_away_retries_without_breakaway_when_the_job_forbids_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pli, "_is_windows_host", lambda: True)
    calls: list[dict[str, object]] = []

    def _popen(_argv: list[str], **kwargs: object) -> str:
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise _JobDenied(13, "denied")
        return "child"

    assert pli.popen_breaking_away(_popen, ["x"], stdin=None, creationflags=8) == "child"
    assert calls[0]["creationflags"] == 8 | pli._breakaway_creation_flag()
    assert calls[1]["creationflags"] == 8


def test_popen_breaking_away_reraises_any_other_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pli, "_is_windows_host", lambda: True)

    def _popen(_argv: list[str], **_kwargs: object) -> str:
        raise _OtherDenied(13, "sharing violation")

    with pytest.raises(_OtherDenied):
        pli.popen_breaking_away(_popen, ["x"], stdin=None)


def test_probe_launch_early_exit_surfaces_the_finalizers_terminal_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pli, "LAUNCH_EARLY_EXIT_PROBE_SECONDS", 1.0)
    monitor = SimpleNamespace(is_alive=lambda: False, join=lambda _timeout=None: None)
    process = SimpleNamespace(poll=lambda: 3)
    manager = SimpleNamespace(
        _request_events=lambda _rid: [
            {"state": "running"},
            {"state": "worker_failed", "exit_code": 3, "unrelated": "dropped"},
        ]
    )

    reply = pli.probe_launch_early_exit(manager, "R-1", process, monitor, {"state": "running"})

    assert reply["state"] == "worker_failed"
    assert reply["exit_code"] == 3
    assert reply["terminal_event"] == {"state": "worker_failed", "exit_code": 3}
