"""NF-2026-01109: the validation receipt names the absolute lane interpreter.

A card declaring ``python -m pytest ...`` got a ``validation_normalization``
entry recording the canonical spelling but not WHICH interpreter the lane runs,
so the manager could not tell a ``.venv`` python from a host python. Each entry
now carries ``executes_as`` -- the absolute path the lane's own resolver picks --
and the executed record's ``executed_argv[0]`` is that same absolute path.
Interpreter selection itself is unchanged: these tests force one deterministic
resolver answer and assert the card, the helper and the executed record agree.
"""
from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import core, task_store, worker_workspace  # noqa: E402
from aiworkhub import validation_executes_as as vea  # noqa: E402

_PYTEST_COMMANDS = (
    "python -m pytest -q tests/test_widget.py",
    "pytest -q tests/test_widget.py",
    "python3.12 -m pytest -q tests/test_widget.py",
)


@pytest.fixture
def no_trusted_root(monkeypatch: pytest.MonkeyPatch) -> str:
    """Force the module-validator resolver onto its ``sys.executable`` fallback."""

    def unavailable(name: str, _repo: Path | None = None) -> Any:
        raise worker_workspace.WorkspaceError(f"validation_executable_unavailable:{name}")

    monkeypatch.setattr(
        worker_workspace, "_resolve_trusted_validation_executable", unavailable
    )
    monkeypatch.setattr(
        worker_workspace,
        "_select_module_validator_interpreter",
        lambda _name, _repo=None: (None, "nf01109_no_trusted_root"),
    )
    return sys.executable


@pytest.fixture
def trusted_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """Force the resolver onto a trusted runtime root's OWN python."""
    root = tmp_path / "trusted_venv"
    python = root / "bin" / "python3"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        worker_workspace,
        "_resolve_trusted_validation_executable",
        lambda name, _repo=None: SimpleNamespace(root=root, path=root / "bin" / name),
    )
    monkeypatch.setattr(
        worker_workspace,
        "_resolve_trusted_validation_root_interpreter",
        lambda _root, _repo=None: SimpleNamespace(path=python, root=root),
    )
    return str(python)


# --- the helper: the lane's own resolver, never a guess -----------------------


@pytest.mark.parametrize("command", _PYTEST_COMMANDS)
def test_python_pytest_heads_name_the_fallback_interpreter(
    no_trusted_root: str, command: str
) -> None:
    executes_as = vea.validation_executes_as(command)
    assert executes_as == no_trusted_root
    assert Path(executes_as).is_absolute()


@pytest.mark.parametrize("command", _PYTEST_COMMANDS)
def test_python_pytest_heads_name_the_trusted_root_interpreter(
    trusted_root: str, command: str
) -> None:
    executes_as = vea.validation_executes_as(command)
    assert executes_as == trusted_root
    assert executes_as != sys.executable
    assert Path(executes_as).is_absolute()


def test_a_plain_python_script_head_names_the_coordinator_interpreter() -> None:
    executes_as = vea.validation_executes_as("python3 scripts/check.py")
    assert executes_as == sys.executable
    assert Path(executes_as).is_absolute()


def test_a_venv_relative_head_is_never_resolved_against_another_root() -> None:
    assert vea.validation_executes_as(".venv/bin/python -m pytest -q") == ""


def test_a_non_absolute_head_is_reported_empty_not_guessed() -> None:
    assert vea.validation_executes_as_head(["python3", "-m", "pytest"]) == ""
    assert vea.validation_executes_as_head([]) == ""
    absolute = str(Path(sys.executable))
    assert vea.validation_executes_as_head([absolute, "-V"]) == absolute


def test_worker_workspace_does_not_own_or_import_the_helper() -> None:
    # Single owner, no import cycle: the lane module neither defines the
    # helper nor imports its owner.
    assert not hasattr(worker_workspace, "validation_executes_as")
    assert not hasattr(worker_workspace, "validation_executes_as_head")
    source = Path(worker_workspace.__file__).read_text(encoding="utf-8")
    assert "validation_executes_as" not in source


# --- card creation: every normalization entry names executes_as ---------------


@pytest.fixture
def coord(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    (root / "src" / "aiworkhub").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "aiworkhub" / "widget.py").write_text("x = 1\n", encoding="utf-8")
    (root / "tests" / "test_widget.py").write_text("def test_x(): pass\n", encoding="utf-8")
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    token = tmp_path / "coordinator.token"
    token.write_text("coord-token\n", encoding="utf-8")
    os.chmod(token, stat.S_IRUSR | stat.S_IWUSR)
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN_FILE", str(token))
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN", "coord-token")
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {
            "provider": "claude",
            "session_id": "019f5097-6dbe-7172-870a-945afc5f3bfa",
            "window_id": "claude_vscode_4242",
        },
    )
    return root


def _create(validation: list[str]) -> dict[str, Any]:
    return core.create_task(
        task_id="T_NF01109",
        title="executes_as card",
        runner="claude_coding",
        topic="coding",
        objective="change the widget",
        acceptance=["it works"],
        allowed_writes=["src/aiworkhub/widget.py"],
        required_outputs=["src/aiworkhub/widget.py"],
        validation=validation,
        callback_required=False,
        custom_template_escape="audited_custom_unclassified",
    )


def test_every_python_normalization_entry_carries_the_lane_interpreter(
    coord: Path, no_trusted_root: str
) -> None:
    declared = list(_PYTEST_COMMANDS)
    result = _create(declared)
    assert result["ok"] is True, result
    entries = result["validation_normalization"]
    assert [entry["declared"] for entry in entries] == declared
    for entry in entries:
        assert entry["executes_as"] == no_trusted_root
        assert Path(entry["executes_as"]).is_absolute()
        assert entry["executes_as"] == vea.validation_executes_as(
            entry["declared"], coord
        )
        assert "executes_as_refused" not in entry


def test_a_refused_resolution_is_named_not_guessed(
    coord: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_command: str, _repo: Path | None = None) -> str:
        raise worker_workspace.WorkspaceError(
            "validation_executable_runtime_root_world_writable:/x"
        )

    monkeypatch.setattr(vea, "validation_executes_as", refuse)
    result = _create(["pytest -q tests/test_widget.py"])
    assert result["ok"] is True, result
    (entry,) = result["validation_normalization"]
    assert entry["executes_as"] == ""
    assert entry["executes_as_refused"] == (
        "validation_executable_runtime_root_world_writable:/x"
    )


# --- the executed receipt: executed_argv[0] IS executes_as --------------------


def _workspace(tmp_path: Path) -> worker_workspace.WorkerWorkspace:
    root = tmp_path / "request"
    (root / "worktree" / "scripts").mkdir(parents=True)
    (root / "worktree" / "scripts" / "check.py").write_text("", encoding="utf-8")
    (root / "home").mkdir()
    repo = tmp_path / "canonical"
    repo.mkdir()
    return worker_workspace.WorkerWorkspace(
        request_id="nf01109_request",
        repo=repo,
        path=root / "worktree",
        home=root / "home",
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )


def _run_in_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str
) -> tuple[dict[str, Any], list[list[str]], worker_workspace.WorkerWorkspace]:
    executed: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        executed.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(worker_workspace, "run_watched", fake_run)
    workspace = _workspace(tmp_path)
    adapter_id = sorted(worker_workspace._VSCODE_LM_IN_PROCESS_ADAPTERS)[0]
    (record,) = worker_workspace.run_validations(
        workspace,
        [command],
        backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
        adapter_id=adapter_id,
    )
    return record, executed, workspace


def test_executed_receipt_pins_the_absolute_interpreter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A ``python -m pytest`` lane run also binds the canonical pytest runtime's
    # site-packages onto PYTHONPATH, which stats the canonical ``.venv`` -- a
    # read the worker AppContainer denies -- so the lane identity is driven with
    # a plain interpreter head; the helper tests above pin the pytest routes.
    command = "python3 scripts/check.py"
    record, executed, workspace = _run_in_lane(monkeypatch, tmp_path, command)
    assert record["returncode"] == 0, record
    head = record["executed_argv"][0]
    assert Path(head).is_absolute()
    assert vea.validation_executes_as_head(record["executed_argv"]) == head
    assert executed and executed[0][0] == head
    # The card-time executes_as names exactly the interpreter the lane executed.
    assert vea.validation_executes_as(command, workspace.repo) == head
