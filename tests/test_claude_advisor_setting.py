"""Claude Code advisor setting: canonical-root reader, rank decision, argv, env.

The owner toggles ``aiworkhub.claudeAdvisorModel`` in VS Code; the extension
publishes it to the canonical repository's host-local
``.aiworkhub/config/claude_advisor.json``.  A claude_cli worker plan reads it
only from the canonical root the coordinator passes -- never the worker
worktree, its cwd, or git metadata a worker can write.  The worker's launch
env takes Claude Code's advisor kill switch from that plan's one decision --
lifted only for an applied ``--advisor`` -- and never re-reads the file.
These tests pin the fail-closed reader, the capability-rank decision, the
``--advisor`` placement and the kill switch.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import sys
import uuid
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import aiworkhub  # noqa: E402
from aiworkhub import (  # noqa: E402
    process_launcher,
    process_launcher_launch_isolated,
    runtime_adapters,
    runtime_executable_registry,
    workspace_prepare,
)

SCHEMA_ID = "aiworkhub.claude_advisor_setting.v1"
DISABLE_ENV = "CLAUDE_CODE_DISABLE_ADVISOR_TOOL"


@pytest.fixture(autouse=True)
def _portable_claude_planning(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan claude_cli argv without a real CLI, a chmod, or the host-OS gate."""

    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: False)
    monkeypatch.setattr(
        runtime_adapters,
        "resolve_executable",
        lambda adapter_id, _overrides=None: runtime_adapters.ExecutableResolution(
            adapter_id=adapter_id, executable="claude", ok=True, reason=""
        ),
    )
    # A kill switch in the env must come from the builder, never the parent.
    monkeypatch.delenv(DISABLE_ENV, raising=False)


def _linked_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """A canonical checkout plus a git linked worktree of it (the worker cwd).

    The worktree's ``.git`` file, gitdir and commondir lead back to the
    canonical root: metadata a worker can write, so nothing may trust it.
    """

    canonical = tmp_path / "canonical"
    private_git_dir = canonical / ".git" / "worktrees" / "w1"
    private_git_dir.mkdir(parents=True)
    (private_git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    worktree = tmp_path / "worktrees" / "w1"
    worktree.mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {private_git_dir}\n", encoding="utf-8")
    return canonical, worktree


def _write_setting(root: Path, payload: object) -> Path:
    target = root.joinpath(*runtime_adapters.CLAUDE_ADVISOR_SETTING_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, bytes):
        target.write_bytes(payload)
    else:
        text = payload if isinstance(payload, str) else json.dumps(payload)
        target.write_text(text, encoding="utf-8")
    return target


def _setting(model: object) -> dict[str, object]:
    return {"schema_id": SCHEMA_ID, "model": model}


def _worker_plan(
    worktree: Path, model: str | None, canonical: Path | None = None
) -> runtime_adapters.RuntimeAdapterPlan:
    plan = runtime_adapters.build_runtime_command(
        "claude_cli", "Prompt", worktree, model=model, canonical_repo=canonical
    )
    assert plan.launchable, plan.validation_reason
    return plan


def _worker_env(repo: Path, plan: object, adapter_id: str = "claude_cli") -> dict[str, str]:
    """The production worker launch env for one plan: the advisor decision
    comes from that plan alone; ``repo`` only roots the request temp paths."""

    return process_launcher.worker_launch_env(
        adapter_id, repo=repo, request_id=uuid.uuid4().hex, advisor_plan=plan
    )


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(None, id="missing"),
        pytest.param(_setting("off"), id="off"),
        pytest.param("{not json", id="not-json"),
        pytest.param("", id="empty"),
        pytest.param(b"\xff\xfe{}", id="not-utf8"),
        pytest.param("[" * 2000 + "]" * 2000, id="nested-too-deep"),
        pytest.param(["opus"], id="not-an-object"),
        pytest.param({"model": "opus"}, id="no-schema"),
        pytest.param(
            {"schema_id": "aiworkhub.claude_advisor_setting.v0", "model": "opus"},
            id="wrong-schema",
        ),
        pytest.param(_setting("haiku"), id="outside-the-enum"),
        pytest.param(_setting(["opus"]), id="non-string-model"),
    ],
)
def test_off_missing_or_malformed_setting_emits_no_flag_and_sets_the_kill_switch(
    tmp_path: Path, content: object
) -> None:
    canonical, worktree = _linked_worktree(tmp_path)
    if content is not None:
        _write_setting(canonical, content)

    assert runtime_adapters.read_claude_advisor_setting(canonical) == "off"
    plan = _worker_plan(worktree, "sonnet", canonical)
    assert "--advisor" not in plan.argv
    assert plan.advisor_status == "advisor_off"
    assert _worker_env(canonical, plan)[DISABLE_ENV] == "1"


def test_oversized_unreadable_or_absent_setting_is_off(tmp_path: Path) -> None:
    canonical = tmp_path / "canonical"
    padding = " " * runtime_adapters.CLAUDE_ADVISOR_SETTING_MAX_BYTES
    target = _write_setting(canonical, json.dumps(_setting("opus")) + padding)
    assert runtime_adapters.read_claude_advisor_setting(canonical) == "off"

    target.unlink()
    target.mkdir()  # a directory where the file belongs cannot be read
    assert runtime_adapters.read_claude_advisor_setting(canonical) == "off"
    assert runtime_adapters.read_claude_advisor_setting(None) == "off"
    assert runtime_adapters.read_claude_advisor_setting(42) == "off"  # type: ignore[arg-type]


def test_a_plan_built_from_a_worker_worktree_ignores_its_setting_and_git_metadata(
    tmp_path: Path,
) -> None:
    """Only the canonical root the coordinator passes is read: never the
    worktree's own copy, its cwd, or a root derived from the worker-writable
    ``.git`` file, gitdir or commondir."""

    canonical, worktree = _linked_worktree(tmp_path)
    _write_setting(worktree, _setting("opus"))  # a worker-written copy
    _write_setting(canonical, _setting("opus"))  # reachable only through git metadata
    for plan in (
        _worker_plan(worktree, "haiku"),
        runtime_adapters.build_adapter_command("claude_cli", "Prompt", worktree, model="haiku"),
    ):
        assert "--advisor" not in plan.argv
        assert plan.advisor_status == "advisor_off"

    # Git metadata redirected at a tree the worker controls gains nothing.
    rogue = tmp_path / "rogue"
    (rogue / ".git").mkdir(parents=True)
    _write_setting(rogue, _setting("opus"))
    (worktree / ".git").write_text(f"gitdir: {rogue / '.git'}\n", encoding="utf-8")
    assert "--advisor" not in _worker_plan(worktree, "haiku").argv

    # With the canonical root passed, the canonical choice decides -- never
    # the worktree copy -- and the next launch sees a change: no restart.
    _write_setting(canonical, _setting("off"))
    assert "--advisor" not in _worker_plan(worktree, "haiku", canonical).argv
    _write_setting(canonical, _setting("sonnet"))
    plan = _worker_plan(worktree, "haiku", canonical)
    assert plan.argv[plan.argv.index("--advisor") + 1] == "sonnet"


def test_the_reader_depends_on_no_git_resolver_and_never_raises_for_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """runtime_adapters ships in the bundled worker MCP package with a fixed
    import closure (B870).  The reader imports no git resolver at all, so an
    unimportable one can neither escape from it nor change its answer."""

    tree = ast.parse(Path(runtime_adapters.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert not any("repo_git_exclude" in name for name in imported)

    monkeypatch.setitem(sys.modules, "aiworkhub.repo_git_exclude", None)
    monkeypatch.delattr(aiworkhub, "repo_git_exclude", raising=False)
    with pytest.raises(ImportError):
        from aiworkhub import repo_git_exclude  # noqa: F401

    canonical, worktree = _linked_worktree(tmp_path)
    _write_setting(canonical, _setting("opus"))
    assert runtime_adapters.read_claude_advisor_setting(worktree) == "off"
    assert runtime_adapters.read_claude_advisor_setting(None) == "off"
    assert runtime_adapters.read_claude_advisor_setting(canonical) == "opus"


@pytest.mark.parametrize("executor", ["sonnet", "claude-sonnet-5-5", "haiku", "claude-haiku-5-5"])
def test_opus_advisor_applies_to_sonnet_and_haiku_executors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, executor: str
) -> None:
    canonical, worktree = _linked_worktree(tmp_path)
    _write_setting(canonical, _setting("opus"))
    monkeypatch.setenv(DISABLE_ENV, "1")  # a coordinator-side value is never passed through

    plan = _worker_plan(worktree, executor, canonical)
    assert plan.argv[plan.argv.index("--advisor") + 1] == "opus"
    assert plan.argv.count("--advisor") == 1
    assert plan.advisor_status == "advisor_applied:opus"
    assert DISABLE_ENV not in _worker_env(canonical, plan)


@pytest.mark.parametrize("executor", ["opus", "claude-opus-5-5"])
def test_sonnet_advisor_with_an_opus_executor_is_skipped_with_a_reason(
    tmp_path: Path, executor: str
) -> None:
    canonical, worktree = _linked_worktree(tmp_path)
    _write_setting(canonical, _setting("sonnet"))

    plan = _worker_plan(worktree, executor, canonical)
    assert "--advisor" not in plan.argv
    assert plan.advisor_status == "advisor_skipped:advisor_weaker_than_executor"


@pytest.mark.parametrize(
    "executor", [None, "gpt-5.5", "claude-instant", "claude-3-5-sonnet-20241022"]
)
def test_unknown_executor_fails_closed_with_a_reason(tmp_path: Path, executor: str | None) -> None:
    canonical, worktree = _linked_worktree(tmp_path)
    _write_setting(canonical, _setting("opus"))

    plan = _worker_plan(worktree, executor, canonical)
    assert "--advisor" not in plan.argv
    assert plan.advisor_status == "advisor_skipped:executor_model_unknown"


@pytest.mark.parametrize(
    ("advisor", "executor", "reason"),
    [
        pytest.param("opus", "gpt-5.5", "executor_model_unknown", id="opus-unsupported-model"),
        pytest.param("opus", None, "executor_model_unknown", id="opus-no-model"),
        pytest.param("opus", "claude-fable-5-1", "advisor_weaker_than_executor", id="opus-fable"),
        pytest.param("sonnet", "opus", "advisor_weaker_than_executor", id="sonnet-opus"),
        pytest.param("opus", "opus", "advisor_same_tier_as_executor", id="opus-opus"),
    ],
)
def test_a_skipped_decision_keeps_the_kill_switch_and_emits_no_flag(
    tmp_path: Path, advisor: str, executor: str | None, reason: str
) -> None:
    """The owner turned the advisor on but this worker's plan skipped it: the
    launch env still carries the kill switch, so no owner-level
    ``advisorModel`` can reach a worker whose plan carries no ``--advisor``."""

    canonical, worktree = _linked_worktree(tmp_path)
    _write_setting(canonical, _setting(advisor))

    plan = _worker_plan(worktree, executor, canonical)
    assert plan.advisor_status == f"advisor_skipped:{reason}"
    assert "--advisor" not in plan.argv
    assert _worker_env(canonical, plan)[DISABLE_ENV] == "1"


def test_advisor_flag_is_placed_directly_after_the_model_flag(tmp_path: Path) -> None:
    canonical, worktree = _linked_worktree(tmp_path)
    _write_setting(canonical, _setting("opus"))

    plan = _worker_plan(worktree, "sonnet", canonical)
    model_index = plan.argv.index("--model")
    assert plan.argv[model_index : model_index + 4] == [
        "--model",
        runtime_adapters._claude_cli_model_id("sonnet"),
        "--advisor",
        "opus",
    ]
    assert plan.stdin_text == "Prompt"


@pytest.mark.parametrize(
    ("setting", "executor", "expected"),
    [
        ("off", "claude-haiku-5-5", (None, "advisor_off")),
        ("unexpected", "claude-haiku-5-5", (None, "advisor_off")),
        ("sonnet", "claude-haiku-5-5", ("sonnet", "advisor_applied:sonnet")),
        ("opus", "claude-sonnet-5-5", ("opus", "advisor_applied:opus")),
        ("sonnet", "claude-sonnet-5-5", (None, "advisor_skipped:advisor_same_tier_as_executor")),
        ("opus", "claude-opus-5-5", (None, "advisor_skipped:advisor_same_tier_as_executor")),
        ("sonnet", "claude-opus-5-5", (None, "advisor_skipped:advisor_weaker_than_executor")),
        ("opus", "claude-fable-5-1", (None, "advisor_skipped:advisor_weaker_than_executor")),
        ("opus", "claude-mythos-1", (None, "advisor_skipped:advisor_weaker_than_executor")),
        ("opus", "", (None, "advisor_skipped:executor_model_unknown")),
    ],
)
def test_decision_ranks_haiku_sonnet_opus_then_fable_and_mythos(
    setting: str, executor: str, expected: tuple[str | None, str]
) -> None:
    assert runtime_adapters.claude_advisor_decision(setting, executor) == expected


def test_the_env_follows_its_plan_even_when_the_setting_changes_in_between(
    tmp_path: Path,
) -> None:
    """The plan and its launch env share one decision: a setting written after
    the plan was built changes neither, and the next launch's plan sees it."""

    canonical, worktree = _linked_worktree(tmp_path)
    _write_setting(canonical, _setting("opus"))
    applied = _worker_plan(worktree, "sonnet", canonical)
    _write_setting(canonical, _setting("off"))
    assert applied.argv[applied.argv.index("--advisor") + 1] == "opus"
    assert DISABLE_ENV not in _worker_env(canonical, applied)

    off = _worker_plan(worktree, "sonnet", canonical)
    _write_setting(canonical, _setting("opus"))
    assert "--advisor" not in off.argv
    assert _worker_env(canonical, off)[DISABLE_ENV] == "1"

    # The next launch sees a change: no MCP restart and no window reload.
    for model in ("opus", "sonnet"):
        _write_setting(canonical, _setting(model))
        plan = _worker_plan(worktree, "haiku", canonical)
        assert plan.advisor_status == f"advisor_applied:{model}"
        assert DISABLE_ENV not in _worker_env(canonical, plan)


def test_the_kill_switch_lifts_only_for_an_applied_decision_its_argv_carries(
    tmp_path: Path,
) -> None:
    canonical, worktree = _linked_worktree(tmp_path)
    _write_setting(canonical, _setting("opus"))
    applied = _worker_plan(worktree, "sonnet", canonical)
    kill_switch = {DISABLE_ENV: "1"}
    assert runtime_adapters.claude_advisor_worker_env("claude_cli", applied) == {}

    # No plan, or evidence that disagrees, keeps the switch: an applied status
    # whose argv lost the flag, or a flag no applied decision put there.
    flag = applied.argv.index("--advisor")
    unflagged = dataclasses.replace(applied, argv=applied.argv[:flag] + applied.argv[flag + 2 :])
    assert runtime_adapters.claude_advisor_worker_env("claude_cli", unflagged) == kill_switch
    assert runtime_adapters.claude_advisor_worker_env("claude_cli", None) == kill_switch
    for status in (
        None,
        "advisor_off",
        "advisor_skipped:advisor_weaker_than_executor",
        "advisor_applied:sonnet",
    ):
        disagreeing = dataclasses.replace(applied, advisor_status=status)
        assert runtime_adapters.claude_advisor_worker_env("claude_cli", disagreeing) == kill_switch

    for adapter_id in ("codex_cli", "opencode_cli", "grok_kilo_cli"):
        assert runtime_adapters.claude_advisor_worker_env(adapter_id, None) == {}
        assert runtime_adapters.claude_advisor_worker_env(adapter_id, applied) == {}
    assert DISABLE_ENV not in _worker_env(canonical, None, "codex_cli")


def test_mcp_injection_keeps_the_advisor_decision(tmp_path: Path) -> None:
    canonical, worktree = _linked_worktree(tmp_path)
    _write_setting(canonical, _setting("sonnet"))
    config = tmp_path / "worker-mcp.json"
    config.write_text("{}", encoding="utf-8")

    skipped = runtime_adapters.inject_worker_mcp_config(
        _worker_plan(worktree, "opus", canonical), config
    )
    assert skipped.advisor_status == "advisor_skipped:advisor_weaker_than_executor"
    assert "--advisor" not in skipped.argv

    applied = runtime_adapters.inject_worker_mcp_config(
        _worker_plan(worktree, "haiku", canonical), config
    )
    assert applied.advisor_status == "advisor_applied:sonnet"
    assert applied.argv[applied.argv.index("--advisor") + 1] == "sonnet"
    assert applied.argv[-3:] == ["--mcp-config", str(config.resolve()), "--strict-mcp-config"]


def test_manager_seat_and_other_adapters_carry_no_advisor_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canonical, worktree = _linked_worktree(tmp_path)
    _write_setting(canonical, _setting("opus"))

    manager = runtime_adapters.build_manager_command(
        "claude_cli", "Prompt", canonical, model="sonnet"
    )
    assert manager.launchable, manager.validation_reason
    assert "--advisor" not in manager.argv
    assert manager.advisor_status is None

    monkeypatch.delenv(runtime_adapters.CODEX_INNER_SANDBOX_MODE_ENV, raising=False)
    codex = runtime_adapters.build_runtime_command(
        "codex_cli", "Prompt", worktree, canonical_repo=canonical
    )
    assert codex.launchable, codex.validation_reason
    assert codex.advisor_status is None


@pytest.mark.parametrize(
    ("canonical_model", "worker_copy", "flag", "status"),
    [
        pytest.param("opus", "off", "opus", "advisor_applied:opus", id="opus"),
        pytest.param("off", "opus", None, "advisor_off", id="off"),
    ],
)
def test_the_process_manager_plan_and_its_launch_env_follow_the_canonical_setting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    canonical_model: str,
    worker_copy: str,
    flag: str | None,
    status: str,
) -> None:
    """Production wiring: ``ProcessManager._build_adapter`` hands the plan
    builder the manager's own canonical repo -- an isolated launch passes the
    worker worktree as ``repo`` -- and ``worker_launch_env`` takes the kill
    switch from that plan's decision, never from the file."""

    canonical, worktree = _linked_worktree(tmp_path)
    _write_setting(canonical, _setting(canonical_model))
    _write_setting(worktree, _setting(worker_copy))  # a worker-written copy decides nothing
    # No host-installed executable registration may decide this plan.
    monkeypatch.setattr(
        runtime_executable_registry, "select_executable_overrides", lambda *_args: (None, None)
    )
    manager = process_launcher.ProcessManager(
        repo=canonical,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        isolation_enabled=False,
    )

    plan = manager._build_adapter(
        adapter_id="claude_cli", prompt="Prompt", repo=worktree, model="sonnet"
    )
    assert plan.launchable, plan.validation_reason
    assert plan.advisor_status == status
    env = _worker_env(manager.repo, plan)
    if flag is None:
        assert "--advisor" not in plan.argv
        assert env[DISABLE_ENV] == "1"
    else:
        assert plan.argv[plan.argv.index("--advisor") + 1] == flag
        assert DISABLE_ENV not in env


def test_launch_paths_forward_the_plan_and_the_env_never_reads_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single source: the plan's decision reaches ``worker_launch_env`` as the
    plan itself -- the direct and isolated launches forward their plan, the
    auth-retry relaunch the argv it replays -- and building the env never
    reads the setting file."""

    canonical, worktree = _linked_worktree(tmp_path)
    _write_setting(canonical, _setting("opus"))
    applied = _worker_plan(worktree, "sonnet", canonical)

    def _no_read(_root: object) -> str:
        raise AssertionError("a launch env must not re-read claude_advisor.json")

    monkeypatch.setattr(runtime_adapters, "read_claude_advisor_setting", _no_read)
    assert DISABLE_ENV not in _worker_env(canonical, applied)
    assert _worker_env(canonical, None)[DISABLE_ENV] == "1"

    def forwarded(module: ModuleType) -> list[str]:
        """The ``advisor_plan`` each ``worker_launch_env`` call in ``module``
        passes; a call that passes none reads ``None`` and fails the check."""

        tree = ast.parse(Path(str(module.__file__)).read_text(encoding="utf-8"))
        return sorted(
            next(
                (
                    ast.unparse(keyword.value)
                    for keyword in node.keywords
                    if keyword.arg == "advisor_plan"
                ),
                "None",
            )
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "worker_launch_env"
        )

    assert forwarded(process_launcher) == ["plan"]
    # Every production claude_cli worker launch goes through launch_isolated;
    # the auth-retry and fresh relaunches go through spawn_relaunched_supervisor.
    assert forwarded(process_launcher_launch_isolated) == [
        "plan",
        "runtime_adapters.claude_advisor_replay(worker_argv)",
    ]


class _LaunchEnvReached(BaseException):
    """Ends ``launch_isolated`` at its ``worker_launch_env`` call.

    A ``BaseException``, so the launcher's ``except Exception`` failure path --
    which claims, records a blocker and releases the worktree against a real
    task store -- never runs: the launch stops exactly at the call under test.
    """


def _isolated_launch_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    setting: str,
    executor: str | None,
    route_model: str | None = None,
    card_model: str | None = None,
) -> tuple[object, dict[str, str], Path]:
    """Run the real ``ProcessManager._launch_isolated`` -- the production
    claude_cli worker launch -- up to its ``worker_launch_env`` call.

    Returns the ``advisor_plan`` that call received, the env the real
    ``worker_launch_env`` builds from exactly the arguments it was handed, and
    the worker MCP config the plan was injected with.  ``launch_isolated``
    re-binds its collaborators from ``process_launcher`` on entry, so patching
    that module reaches the call.  Only what a unit test cannot host is
    stubbed -- launch gates, preflight and admission, worktree and worker MCP
    provisioning, the prompt and the CLI release probe; the plan itself comes
    from the production builder and the canonical setting.
    """

    canonical, worktree = _linked_worktree(tmp_path)
    _write_setting(canonical, _setting(setting))
    _write_setting(worktree, _setting("opus" if setting == "off" else "off"))  # never read
    home = tmp_path / "home"
    home.mkdir()
    mcp_config = tmp_path / "worker-mcp.json"
    mcp_config.write_text("{}", encoding="utf-8")
    card = {
        "task_id": "TASK_ADVISOR",
        "runner": "claude_worker_advisor",
        "topic": "code",
        "status": "pending",
        "allowed_writes": ["out/result.json"],
    }
    if card_model is not None:
        card["model"] = card_model
    # The route default is the only pinned model unless a test supplies one:
    # the repo's live catalog never decides this launch.
    from aiworkhub import workforce_catalog

    monkeypatch.setattr(workforce_catalog, "catalog_launch_identities", lambda _repo: {})
    if route_model is not None:
        monkeypatch.setitem(
            process_launcher._CANONICAL_WORKFORCE,
            ("claude_worker_advisor", "claude_cli"),
            {
                "model": route_model,
                "enabled": True,
                "available": True,
                "risk_tiers": frozenset({"low", "medium", "high", "critical"}),
            },
        )
    manager = process_launcher.ProcessManager(
        repo=canonical,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        isolation_enabled=False,
    )
    real_worker_launch_env = process_launcher.worker_launch_env
    calls: list[tuple[str, dict[str, Any]]] = []

    def capture(adapter_id: str, **kwargs: Any) -> dict[str, str]:
        calls.append((adapter_id, kwargs))
        raise _LaunchEnvReached

    stubs: dict[str, object] = {
        "launch_gates_open": lambda: True,
        "_validate_adapter_identity": lambda *_args: None,
        "_validation_only_replay_authorization": lambda *_args: None,
        "validate_workforce_identity": lambda _runner, _adapter, model, **_kwargs: model,
        "_external_readonly_dirs": lambda *_args: [],
        "_task_authority_repo": lambda repo, _card: repo,
        "_launch_project_context": lambda *_args, **_kwargs: None,
        "_sandbox_backend_for_adapter": lambda _adapter: "bubblewrap",
        "create_workspace": lambda _repo, request_id, _card, _adapter: (
            process_launcher.WorkerWorkspace(
                request_id=request_id,
                repo=canonical,
                path=worktree,
                home=home,
                allowed_writes=(),
                parent_baseline={},
                workspace_baseline={},
            )
        ),
        "build_residual_contract_manifest": lambda *_args, **_kwargs: [],
        "_provision_worker_mcp_runtime_for_authority": lambda *_args, **_kwargs: (
            SimpleNamespace(claude_mcp_config_path=mcp_config, copilot_mcp_config_path=None)
        ),
        "build_worker_prompt": lambda **_kwargs: "Prompt",
        "worker_launch_env": capture,
    }
    for name, stub in stubs.items():
        monkeypatch.setattr(process_launcher, name, stub)
    monkeypatch.setattr(
        process_launcher.launch_admission,
        "await_memory_admission",
        lambda **_kwargs: {"admit": True},
    )
    monkeypatch.setattr(workspace_prepare, "prepare_once", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runtime_adapters, "probe_release", lambda _executable: {"ok": False})
    monkeypatch.setattr(
        runtime_executable_registry, "select_executable_overrides", lambda *_args: (None, None)
    )
    monkeypatch.setattr(manager, "_preflight_card", lambda *_args, **_kwargs: dict(card))
    monkeypatch.setattr(manager, "_with_dependency_inputs", lambda launch_card: launch_card)
    monkeypatch.setattr(manager, "_resolve_provider_env", lambda _adapter, model: (None, model))

    with pytest.raises(_LaunchEnvReached):
        manager._launch_isolated(
            task_id="TASK_ADVISOR",
            runner="claude_worker_advisor",
            topic="code",
            adapter_id="claude_cli",
            model=executor,
            owner_prompt="",
            timeout_seconds=30,
        )
    [(adapter_id, kwargs)] = calls
    return (
        kwargs.get("advisor_plan"),
        real_worker_launch_env(adapter_id, **kwargs),
        mcp_config,
    )


@pytest.mark.parametrize(
    ("setting", "executor", "flag", "status"),
    [
        pytest.param("opus", "claude-sonnet-5-5", "opus", "advisor_applied:opus", id="applied"),
        pytest.param(
            "sonnet",
            "claude-opus-5-5",
            None,
            "advisor_skipped:advisor_weaker_than_executor",
            id="skipped",
        ),
        pytest.param("off", "claude-sonnet-5-5", None, "advisor_off", id="off"),
    ],
)
def test_the_isolated_launch_hands_worker_launch_env_the_plan_it_built(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
    executor: str,
    flag: str | None,
    status: str,
) -> None:
    """Production wiring: ``process_launcher_launch_isolated`` -- the launch
    every claude_cli worker takes -- hands ``worker_launch_env`` the plan it
    built, after worker MCP injection.  An applied ``--advisor`` lifts the
    kill switch; a skipped or off decision keeps
    ``CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1``."""

    plan, env, mcp_config = _isolated_launch_env(
        tmp_path, monkeypatch, setting=setting, executor=executor
    )
    assert isinstance(plan, runtime_adapters.RuntimeAdapterPlan)
    assert plan.adapter_id == "claude_cli"
    # The final plan whose argv the supervisor runs -- not a stand-in for it.
    assert plan.argv[-3:] == ["--mcp-config", str(mcp_config.resolve()), "--strict-mcp-config"]
    assert plan.advisor_status == status
    if flag is None:
        assert "--advisor" not in plan.argv
        assert env[DISABLE_ENV] == "1"
    else:
        assert plan.argv[plan.argv.index("--advisor") + 1] == flag
        assert DISABLE_ENV not in env


def test_the_auth_retry_relaunch_takes_the_advisor_its_replayed_argv_carries(
    tmp_path: Path,
) -> None:
    """The relaunch holds no plan, only the recorded argv it runs again: that
    argv lifts the switch only with exactly one ``--advisor <alias>``."""

    canonical, _worktree = _linked_worktree(tmp_path)
    sandboxed = ["python", "launcher.py", "--", "claude", "-p", "--model", "claude-haiku-5-5"]
    applied = runtime_adapters.claude_advisor_replay([*sandboxed, "--advisor", "sonnet"])
    assert applied.advisor_status == "advisor_applied:sonnet"
    assert DISABLE_ENV not in _worker_env(canonical, applied)
    for argv in (
        sandboxed,
        [*sandboxed, "--advisor"],
        [*sandboxed, "--advisor", "haiku"],
        [*sandboxed, "--advisor", "off"],
        [*sandboxed, "--advisor", "opus", "--advisor", "opus"],
        [*sandboxed, "--advisor=opus"],
    ):
        replay = runtime_adapters.claude_advisor_replay(argv)
        assert replay.advisor_status is None, argv
        assert _worker_env(canonical, replay)[DISABLE_ENV] == "1", argv


# NF-2026-01094: a claude_cli worker launched with no model resolves its
# executor model (launch -> card -> route default) before the advisor decision.


def _flag_value(argv: list[str], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else None


def test_no_explicit_model_takes_the_route_default_and_applies_the_advisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, env, _config = _isolated_launch_env(
        tmp_path, monkeypatch, setting="opus", executor=None, route_model="claude-sonnet-5-5"
    )
    assert isinstance(plan, runtime_adapters.RuntimeAdapterPlan)
    assert _flag_value(plan.argv, "--model") == runtime_adapters._claude_cli_model_id(
        "claude-sonnet-5-5"
    )
    assert _flag_value(plan.argv, "--advisor") == "opus"
    assert plan.argv.count("--advisor") == 1
    assert plan.advisor_status == "advisor_applied:opus"
    assert DISABLE_ENV not in env


def test_a_card_model_resolves_when_the_launch_passes_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, _env, _config = _isolated_launch_env(
        tmp_path,
        monkeypatch,
        setting="opus",
        executor=None,
        card_model="claude-haiku-5-5",
        route_model="claude-sonnet-5-5",
    )
    assert isinstance(plan, runtime_adapters.RuntimeAdapterPlan)
    assert _flag_value(plan.argv, "--model") == runtime_adapters._claude_cli_model_id(
        "claude-haiku-5-5"
    )
    assert plan.advisor_status == "advisor_applied:opus"


def test_an_explicit_model_wins_over_the_card_and_the_route_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, _env, _config = _isolated_launch_env(
        tmp_path,
        monkeypatch,
        setting="opus",
        executor="claude-haiku-5-5",
        card_model="claude-opus-5-5",
        route_model="claude-sonnet-5-5",
    )
    assert isinstance(plan, runtime_adapters.RuntimeAdapterPlan)
    assert plan.argv.count("--model") == 1
    assert _flag_value(plan.argv, "--model") == runtime_adapters._claude_cli_model_id(
        "claude-haiku-5-5"
    )
    assert _flag_value(plan.argv, "--advisor") == "opus"
    assert plan.advisor_status == "advisor_applied:opus"


def test_nothing_resolvable_keeps_the_fail_closed_unknown_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, env, _config = _isolated_launch_env(
        tmp_path, monkeypatch, setting="opus", executor=None
    )
    assert isinstance(plan, runtime_adapters.RuntimeAdapterPlan)
    assert "--model" not in plan.argv
    assert "--advisor" not in plan.argv
    assert plan.advisor_status == "advisor_skipped:executor_model_unknown"
    assert env[DISABLE_ENV] == "1"


@pytest.mark.parametrize(
    ("setting", "flag", "status"),
    [
        pytest.param(
            "opus", None, "advisor_skipped:advisor_same_tier_as_executor", id="opus-same-tier"
        ),
        pytest.param(
            "sonnet", None, "advisor_skipped:advisor_weaker_than_executor", id="sonnet-weaker"
        ),
    ],
)
def test_an_opus_route_default_keeps_the_rank_rule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
    flag: str | None,
    status: str,
) -> None:
    plan, _env, _config = _isolated_launch_env(
        tmp_path, monkeypatch, setting=setting, executor=None, route_model="claude-opus-5-5"
    )
    assert isinstance(plan, runtime_adapters.RuntimeAdapterPlan)
    assert _flag_value(plan.argv, "--model") == runtime_adapters._claude_cli_model_id(
        "claude-opus-5-5"
    )
    assert _flag_value(plan.argv, "--advisor") == flag
    assert plan.advisor_status == status


@pytest.mark.parametrize(
    ("explicit", "card_model", "route_default", "expected"),
    [
        ("claude-haiku-5-5", "claude-opus-5-5", "claude-sonnet-5-5", ("claude-haiku-5-5", "launch")),
        (None, " claude-opus-5-5 ", "claude-sonnet-5-5", ("claude-opus-5-5", "card")),
        ("", None, "claude-sonnet-5-5", ("claude-sonnet-5-5", "route_default")),
        (None, ["opus"], None, (None, "unresolved")),
        (None, "bad\x00model", "  ", (None, "unresolved")),
        (None, None, None, (None, "unresolved")),
    ],
)
def test_executor_model_precedence_is_launch_then_card_then_route_default(
    explicit: object, card_model: object, route_default: object, expected: tuple[str | None, str]
) -> None:
    assert (
        runtime_adapters.resolve_claude_executor_model(
            explicit, card_model=card_model, route_default=route_default
        )
        == expected
    )
