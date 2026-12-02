from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from aiworkhub import (
    source_graph_languages,
    toolchain_authority,
    validation_toolchains,
    worker_workspace,
)


def _workspace(tmp_path: Path) -> worker_workspace.WorkerWorkspace:
    worktree = tmp_path / "worktree"
    home = tmp_path / "home"
    worktree.mkdir()
    home.mkdir()
    return worker_workspace.WorkerWorkspace(
        request_id="b1460",
        repo=tmp_path,
        path=worktree,
        home=home,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )


def _executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o755)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\nexit 0\n")
    return path


def _runtime_executable(runtime_root: Path, name: str) -> Path:
    relative = (
        Path("Scripts") / f"{name}.exe"
        if os.name == "nt"
        else Path("bin") / name
    )
    return _executable(runtime_root / relative)


def test_bare_approved_ruff_resolves_to_arbitrary_repo_venv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "D Dev Project"
    runtime_root = repo / ".venv"
    ruff = _runtime_executable(runtime_root, "ruff")
    home = tmp_path / "home"
    home_runtime = _runtime_executable(home / "AIWorkHub" / ".venv", "ruff")
    monkeypatch.setattr(worker_workspace.Path, "home", lambda: home)

    assert home_runtime.resolve() != ruff.resolve()
    assert (
        worker_workspace.resolve_trusted_validation_executable("ruff", repo)
        == ruff.resolve()
    )
    assert worker_workspace._normalize_trusted_validation_executable_argv(
        ["ruff", "check", "src"], repo
    ) == [str(ruff.resolve()), "check", "src"]


def test_python_module_ruff_preserves_safe_module_form_without_runtime_interpreter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "project"
    runtime_root = repo / ".venv"
    ruff = _runtime_executable(runtime_root, "ruff")
    monkeypatch.setattr(
        worker_workspace,
        "_trusted_validation_runtime_roots",
        lambda repo=None: (runtime_root,),
    )

    argv, roots = (
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            ["python3", "-m", "ruff", "check", "src"], repo
        )
    )

    assert ruff.is_file()
    assert argv == [sys.executable, "-P", "-m", "ruff", "check", "src"]
    assert roots == ()


def test_bare_python_validation_uses_portable_python3_alias() -> None:
    argv, roots = (
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            ["python", "-m", "compileall", "-q", "src"]
        )
    )

    assert argv == [sys.executable, "-m", "compileall", "-q", "src"]
    assert roots == ()


def test_unrelated_home_aiworkhub_runtime_is_not_selected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "customer-repository"
    repo.mkdir()
    home = tmp_path / "home"
    _runtime_executable(home / "AIWorkHub" / ".venv", "ruff")
    monkeypatch.setattr(worker_workspace.Path, "home", lambda: home)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setattr(
        worker_workspace.sys, "prefix", worker_workspace.sys.base_prefix
    )

    with pytest.raises(
        worker_workspace.WorkspaceError, match="validation_executable_unavailable"
    ):
        worker_workspace.resolve_trusted_validation_executable("ruff", repo)


def test_windows_runtime_path_uses_venv_scripts_exe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runtime_root = tmp_path / "project" / ".venv"
    ruff = _executable(runtime_root / "Scripts" / "ruff.exe")
    monkeypatch.setattr(worker_workspace.os, "name", "nt")
    monkeypatch.setattr(
        worker_workspace,
        "_trusted_validation_runtime_roots",
        lambda repo=None: (runtime_root,),
    )

    assert worker_workspace.resolve_trusted_validation_executable("ruff") == ruff.resolve()


def test_unapproved_bare_executable_is_not_rewritten() -> None:
    assert worker_workspace._normalize_trusted_validation_executable_argv(
        ["pylint", "src"]
    ) == ["pylint", "src"]
    with pytest.raises(
        worker_workspace.WorkspaceError, match="validation_executable_not_approved"
    ):
        worker_workspace.resolve_trusted_validation_executable("pylint")


def test_missing_approved_executable_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        worker_workspace,
        "_trusted_validation_runtime_roots",
        lambda repo=None: (tmp_path / ".venv",),
    )
    with pytest.raises(
        worker_workspace.WorkspaceError, match="validation_executable_unavailable"
    ):
        worker_workspace._normalize_trusted_validation_executable_argv(["ruff", "check"])


def test_runtime_symlink_escape_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, make_symlink
) -> None:
    runtime_root = tmp_path / "project" / ".venv"
    escaped = _executable(tmp_path / "elsewhere" / "ruff")
    link = (
        runtime_root / "Scripts" / "ruff.exe"
        if os.name == "nt"
        else runtime_root / "bin" / "ruff"
    )
    link.parent.mkdir(parents=True)
    make_symlink(escaped, link)
    monkeypatch.setattr(
        worker_workspace,
        "_trusted_validation_runtime_roots",
        lambda repo=None: (runtime_root,),
    )

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_executable_untrusted_runtime_root",
    ):
        worker_workspace.resolve_trusted_validation_executable("ruff")


def test_world_writable_runtime_root_and_executable_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        worker_workspace,
        "posix_path_modes_supported",
        lambda _platform=None: True,
    )
    runtime_root = tmp_path / "project" / ".venv"
    ruff = _runtime_executable(runtime_root, "ruff")
    monkeypatch.setattr(
        worker_workspace,
        "_trusted_validation_runtime_roots",
        lambda repo=None: (runtime_root,),
    )

    monkeypatch.setattr(worker_workspace.stat, "S_IMODE", lambda mode: 0o002)
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_executable_runtime_root_world_writable",
    ):
        worker_workspace.resolve_trusted_validation_executable("ruff")

    seen_root = False

    def fake_imode(mode: int) -> int:
        nonlocal seen_root
        if not seen_root:
            seen_root = True
            return 0o755
        return 0o002

    monkeypatch.setattr(worker_workspace.stat, "S_IMODE", fake_imode)
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_executable_world_writable",
    ):
        worker_workspace.resolve_trusted_validation_executable("ruff")


def test_bubblewrap_binds_runtime_root_and_rewrites_executable_path(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    runtime_root = tmp_path / "runtime" / ".venv"
    ruff = _runtime_executable(runtime_root, "ruff")

    argv = worker_workspace.sandbox_argv(
        workspace,
        "validation",
        [str(ruff.resolve()), "check", "src"],
        backend="bubblewrap",
        validation_executable_roots=(runtime_root,),
    )

    alias = f"{worker_workspace.SANDBOX_VALIDATION_EXECUTABLE_ROOT}/0"
    validation_dir_index = argv.index(worker_workspace.SANDBOX_VALIDATION_EXECUTABLE_ROOT)
    assert argv[validation_dir_index - 1 : validation_dir_index + 1] == [
        "--dir",
        worker_workspace.SANDBOX_VALIDATION_EXECUTABLE_ROOT,
    ]
    assert ["--ro-bind", str(runtime_root.resolve()), alias] == argv[
        argv.index(str(runtime_root.resolve())) - 1 : argv.index(str(runtime_root.resolve())) + 2
    ]
    sandbox_relative = "Scripts/ruff.exe" if os.name == "nt" else "bin/ruff"
    assert argv[-3:] == [f"{alias}/{sandbox_relative}", "check", "src"]


def test_run_validations_resolves_ruff_before_landlock_exec(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = _workspace(tmp_path)
    runtime_root = tmp_path / "project" / ".venv"
    ruff = _runtime_executable(runtime_root, "ruff")
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        worker_workspace,
        "_trusted_validation_runtime_roots",
        lambda repo=None: (runtime_root,),
    )
    monkeypatch.setattr(worker_workspace, "select_sandbox_backend", lambda: "landlock")
    monkeypatch.setattr(
        worker_workspace,
        "provision_validation_exec_scratch",
        lambda ws, **_: tmp_path / "scratch",
    )
    monkeypatch.setattr(worker_workspace, "cleanup_validation_exec_scratch", lambda path: None)
    monkeypatch.setattr(
        worker_workspace,
        "sandbox_argv",
        lambda ws, adapter_id, argv, **kw: list(argv),
    )
    monkeypatch.setattr(
        worker_workspace, "sanitized_env", lambda *a, **kw: {"PATH": "/bin"}
    )

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["shell"] = kwargs.get("shell")
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(worker_workspace.subprocess, "run", fake_run)

    result = worker_workspace.run_validations(workspace, ["ruff check src"])

    assert result[0]["argv"] == [str(ruff.resolve()), "check", "src"]
    assert result[0]["declared_command"] == "ruff check src"
    assert result[0]["declared_argv"] == ["ruff", "check", "src"]
    assert result[0]["executed_argv"] == [str(ruff.resolve()), "check", "src"]
    assert result[0]["argv_rewritten"] is True
    assert captured["argv"] == [str(ruff.resolve()), "check", "src"]
    assert captured["shell"] is False
    assert captured["env"]["RUFF_CACHE_DIR"] == str(tmp_path / "scratch")


def test_toolchain_receipt_detects_executable_swap(tmp_path: Path) -> None:
    first = _executable(tmp_path / "first" / "node")
    second = _executable(tmp_path / "second" / "node")
    status = first.stat()
    receipt = {
        "schema_id": "aiworkhub.toolchain_authority.receipt.v1",
        "executables": [
            {
                "canonical_path": str(second.resolve()),
                "device": status.st_dev,
                "inode": status.st_ino,
                "size": status.st_size,
                "mode": status.st_mode & 0o777,
                "mtime_ns": status.st_mtime_ns,
            }
        ],
    }

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_toolchain_authority_executable_identity_drift",
    ):
        worker_workspace._verify_authority_receipt_executable(receipt, str(second))


def test_toolchain_receipt_accepts_large_executable_bounded_fingerprint(
    tmp_path: Path,
) -> None:
    executable = tmp_path / "bin" / "large-tool"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"#!/bin/sh\nexit 0\n" + b"x" * (2 * 1024 * 1024))
    executable.chmod(0o700)
    fact = toolchain_authority._executable_fact(
        "large-tool", str(executable), version_fact="large-tool 1.0"
    )
    assert fact is not None
    receipt = {
        "schema_id": "aiworkhub.toolchain_authority.receipt.v1",
        "executables": [fact.as_dict()],
    }

    assert worker_workspace._verify_authority_receipt_executable(
        receipt, str(executable)
    ) == fact.as_dict()


def _authority_receipt_for(
    repo: Path, monkeypatch: pytest.MonkeyPatch, executable: Path
) -> tuple[dict[str, object], dict[str, object]]:
    monkeypatch.setattr(
        worker_workspace,
        "_normalize_trusted_validation_executable_argv_with_roots",
        lambda argv, _repo: ([str(executable.resolve()), *argv[1:]], ()),
    )
    monkeypatch.setattr(
        worker_workspace,
        "trusted_validation_executable_version",
        lambda _resolved: "tool 1.2.3",
    )
    card = {
        "task_id": "TASK_RECEIPT",
        "request_id": "request-a",
        "validation": ["tool --check"],
    }
    snapshot = toolchain_authority.ToolchainAuthority(
        repo, capability_probe=lambda _repo, _card: ()
    ).evaluate(card)
    return toolchain_authority.authority_receipt(snapshot, card), card


def test_toolchain_receipt_rejects_tampered_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _executable(tmp_path / "bin" / "tool")
    receipt, card = _authority_receipt_for(tmp_path, monkeypatch, executable)
    receipt["snapshot_digest"] = "0" * 64

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_toolchain_authority_receipt_mac_mismatch",
    ):
        worker_workspace._verify_authority_receipt(receipt, tmp_path, card)


def test_toolchain_receipt_rejects_cross_repo_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo-a"
    other = tmp_path / "repo-b"
    repo.mkdir()
    other.mkdir()
    executable = _executable(tmp_path / "bin" / "tool")
    receipt, card = _authority_receipt_for(repo, monkeypatch, executable)

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_toolchain_authority_receipt_repository_mismatch",
    ):
        worker_workspace._verify_authority_receipt(receipt, other, card)


def test_toolchain_receipt_rejects_altered_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _executable(tmp_path / "bin" / "tool")
    receipt, card = _authority_receipt_for(tmp_path, monkeypatch, executable)
    facts = receipt["executables"]
    assert isinstance(facts, list)
    facts[0]["version_fact"] = "tool 9.9.9"

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_toolchain_authority_receipt_mac_mismatch",
    ):
        worker_workspace._verify_authority_receipt(receipt, tmp_path, card)


def test_toolchain_receipt_rejects_altered_fact_with_recomputed_public_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _executable(tmp_path / "bin" / "tool")
    receipt, card = _authority_receipt_for(tmp_path, monkeypatch, executable)
    facts = receipt["executables"]
    assert isinstance(facts, list)
    facts[0]["version_fact"] = "tool 9.9.9"
    raw_snapshot = dict(receipt)
    raw_snapshot["schema_id"] = toolchain_authority.SCHEMA_ID
    raw_snapshot["digest"] = receipt["snapshot_digest"]
    snapshot = toolchain_authority.ToolchainAuthority._snapshot_from_dict(
        raw_snapshot
    )
    assert snapshot is not None
    receipt["snapshot_digest"] = toolchain_authority.ToolchainAuthority._payload_digest(
        snapshot
    )

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_toolchain_authority_receipt_mac_mismatch",
    ):
        worker_workspace._verify_authority_receipt(receipt, tmp_path, card)


def test_toolchain_receipt_rejects_wrong_hmac_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _executable(tmp_path / "bin" / "tool")
    receipt, card = _authority_receipt_for(tmp_path, monkeypatch, executable)
    monkeypatch.setenv(
        "AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY",
        "hex:" + ("42" * 32),
    )

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_toolchain_authority_receipt_mac_mismatch",
    ):
        worker_workspace._verify_authority_receipt(receipt, tmp_path, card)


def test_toolchain_receipt_rejects_cross_request_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _executable(tmp_path / "bin" / "tool")
    receipt, card = _authority_receipt_for(tmp_path, monkeypatch, executable)
    replay_card = dict(card)
    replay_card["request_id"] = "request-b"

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_toolchain_authority_receipt_request_id_mismatch",
    ):
        worker_workspace._verify_authority_receipt(receipt, tmp_path, replay_card)


def test_toolchain_receipt_rejects_executable_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _executable(tmp_path / "bin" / "tool")
    receipt, card = _authority_receipt_for(tmp_path, monkeypatch, executable)
    executable.write_text("#!/bin/sh\nexit 0\n# changed\n", encoding="utf-8")

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_toolchain_authority_executable_identity_drift",
    ):
        worker_workspace._verify_authority_receipt(receipt, tmp_path, card)


def test_version_probe_uses_sandbox_boundary_not_direct_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _executable(tmp_path / "bin" / "tool")
    captured: dict[str, object] = {}
    monkeypatch.setattr(worker_workspace, "select_sandbox_backend", lambda: "bubblewrap")
    monkeypatch.setattr(
        worker_workspace,
        "sandbox_argv",
        lambda ws, adapter_id, argv, **kw: captured.update(
            {
                "workspace": ws,
                "argv": list(argv),
                "roots": kw.get("validation_executable_roots"),
            }
        )
        or ["sandboxed-tool", "--version"],
    )
    monkeypatch.setattr(
        worker_workspace,
        "sanitized_env",
        lambda *args, **kwargs: {"PATH": "/usr/bin:/bin"},
    )

    def fake_run(argv, **kwargs):
        assert argv != [str(executable.resolve()), "--version"]
        captured["run_argv"] = list(argv)
        return subprocess.CompletedProcess(argv, 0, "tool 1.2.3\n", "")

    monkeypatch.setattr(worker_workspace.subprocess, "run", fake_run)

    assert worker_workspace.trusted_validation_executable_version(str(executable)) == "tool 1.2.3"
    assert captured["argv"] == [str(executable.resolve()), "--version"]
    assert captured["run_argv"] == ["sandboxed-tool", "--version"]
    assert captured["roots"] == (executable.resolve().parent,)


def test_version_probe_publishes_hosted_python_base_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = tmp_path / "hosted-python"
    executable = _executable(runtime / "bin" / "python3.12")
    captured: dict[str, object] = {}
    monkeypatch.setattr(worker_workspace.sys, "base_prefix", str(runtime))
    monkeypatch.setattr(worker_workspace, "select_sandbox_backend", lambda: "bubblewrap")
    monkeypatch.setattr(
        worker_workspace,
        "sandbox_argv",
        lambda ws, adapter_id, argv, **kw: captured.update(
            {
                "roots": kw.get("validation_executable_roots"),
                "identity_root": kw.get("validation_python_runtime_identity_root"),
            }
        )
        or ["sandboxed-python", "--version"],
    )
    monkeypatch.setattr(
        worker_workspace,
        "sanitized_env",
        lambda *args, **kwargs: {"PATH": "/usr/bin:/bin"},
    )
    monkeypatch.setattr(
        worker_workspace.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, "Python 3.12.0\n", ""
        ),
    )

    assert (
        worker_workspace.trusted_validation_executable_version(str(executable))
        == "Python 3.12.0"
    )
    assert captured["roots"] == ()
    assert captured["identity_root"] == runtime.resolve()


def test_version_probe_uses_authoritative_current_interpreter_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        worker_workspace.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("current interpreter must not be reprobed"),
    )

    expected = sys.version_info
    assert worker_workspace.trusted_validation_executable_version(sys.executable) == (
        f"Python {expected.major}.{expected.minor}.{expected.micro}"
    )


def test_bubblewrap_identity_root_keeps_runtime_at_original_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path)
    (workspace.path / ".git").write_text(
        "gitdir: /nonexistent/b1460\n", encoding="utf-8"
    )
    runtime = tmp_path / "hosted-python"
    executable = _executable(runtime / "bin" / "python3.12")
    monkeypatch.setattr(worker_workspace.sys, "base_prefix", str(runtime))

    argv = worker_workspace.sandbox_argv(
        workspace,
        "validation",
        [str(executable), "--version"],
        backend="bubblewrap",
        validation_python_runtime_identity_root=runtime,
    )

    bind_index = argv.index(str(runtime.resolve()))
    assert argv[bind_index - 1] == "--ro-bind"
    assert argv[bind_index + 1] == str(runtime.resolve())
    assert argv[-2:] == [str(executable.resolve()), "--version"]
    if not Path("/usr/bin/bwrap").is_file():
        pytest.skip("bubblewrap unavailable")
    result = subprocess.run(argv, capture_output=True, text=True, check=False)
    if result.returncode != 0 and "setting up uid map: Permission denied" in result.stderr:
        pytest.skip("bubblewrap user namespaces unavailable")
    assert result.returncode == 0, result.stderr


def test_bubblewrap_identity_root_rejects_untrusted_or_unrelated_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path)
    trusted_runtime = tmp_path / "trusted-python"
    untrusted_runtime = tmp_path / "untrusted-python"
    executable = _executable(untrusted_runtime / "bin" / "python3.12")
    trusted_runtime.mkdir()
    monkeypatch.setattr(worker_workspace.sys, "base_prefix", str(trusted_runtime))

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_python_runtime_identity_root_untrusted",
    ):
        worker_workspace.sandbox_argv(
            workspace,
            "validation",
            [str(executable), "--version"],
            backend="bubblewrap",
            validation_python_runtime_identity_root=untrusted_runtime,
        )

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_python_runtime_executable_outside_root",
    ):
        worker_workspace.sandbox_argv(
            workspace,
            "validation",
            [str(executable), "--version"],
            backend="bubblewrap",
            validation_python_runtime_identity_root=trusted_runtime,
        )


def test_run_validations_passes_runtime_root_to_bubblewrap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = _workspace(tmp_path)
    runtime_root = tmp_path / "project" / ".venv"
    ruff = _runtime_executable(runtime_root, "ruff")
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        worker_workspace,
        "_trusted_validation_runtime_roots",
        lambda repo=None: (runtime_root,),
    )
    monkeypatch.setattr(worker_workspace, "select_sandbox_backend", lambda: "bubblewrap")
    monkeypatch.setattr(
        worker_workspace,
        "provision_validation_exec_scratch",
        lambda ws, **_: tmp_path / "scratch",
    )
    monkeypatch.setattr(worker_workspace, "cleanup_validation_exec_scratch", lambda path: None)

    def fake_sandbox_argv(ws, adapter_id, argv, **kwargs):
        captured["argv"] = argv
        captured["validation_executable_roots"] = kwargs.get("validation_executable_roots")
        return list(argv)

    monkeypatch.setattr(worker_workspace, "sandbox_argv", fake_sandbox_argv)
    monkeypatch.setattr(worker_workspace, "sanitized_env", lambda *a, **kw: {"PATH": "/bin"})
    monkeypatch.setattr(
        worker_workspace.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, "ok", ""),
    )

    worker_workspace.run_validations(workspace, ["ruff check src"])

    assert captured["argv"] == [str(ruff.resolve()), "check", "src"]
    assert captured["validation_executable_roots"] == (runtime_root.resolve(strict=False),)


def test_pytest_console_script_normalization_is_preserved() -> None:
    assert worker_workspace._normalize_pytest_validation_argv(["pytest", "-q"]) == [
        worker_workspace.sys.executable,
        "-m",
        "pytest",
        "-q",
    ]
    explicit = ["python3", "-m", "pytest", "--version"]
    assert worker_workspace._normalize_pytest_validation_argv(explicit) == explicit


def test_pytest_uses_the_trusted_module_validator_authority() -> None:
    assert "pytest" in worker_workspace._TRUSTED_VALIDATION_BARE_EXECUTABLES
    assert worker_workspace._is_module_validator_invocation(
        ["python", "-m", "pytest", "tests/test_x.py"]
    )


def test_git_uses_the_trusted_system_tool_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_git = tmp_path.parent / f"system-{tmp_path.name}" / "git"
    system_git.parent.mkdir(parents=True)
    system_git.write_text("#!/bin/sh\n", encoding="utf-8")
    system_git.chmod(0o755)
    monkeypatch.setattr(
        worker_workspace.shutil, "which", lambda name, path=None: str(system_git)
    )

    normalized, roots = (
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            ["git", "diff", "--check"], tmp_path
        )
    )

    assert normalized == [str(system_git.resolve()), "diff", "--check"]
    assert roots == ()


def test_node_uses_system_authority_and_publishes_nvm_runtime_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    runtime_root = tmp_path / ".nvm" / "versions" / "node" / "v24.15.0"
    system_node = _executable(runtime_root / "bin" / "node")
    monkeypatch.setattr(
        worker_workspace.shutil,
        "which",
        lambda name, path=None: str(system_node) if name == "node" else None,
    )

    normalized, roots = (
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            ["node", "test/check.js"], repo
        )
    )

    assert normalized == [str(system_node.resolve()), "test/check.js"]
    assert roots == (runtime_root.resolve(),)


@pytest.mark.parametrize("tool", ["npm", "npx"])
def test_npm_family_uses_system_authority_and_publishes_nvm_runtime_root(
    tool: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    runtime_root = tmp_path / ".nvm" / "versions" / "node" / "v24.15.0"
    system_tool = _executable(runtime_root / "bin" / tool)
    monkeypatch.setattr(
        worker_workspace.shutil,
        "which",
        lambda name, path=None: str(system_tool) if name == tool else None,
    )

    normalized, roots = (
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            [tool, "--prefix", "vscode-extension", "test"], repo
        )
    )

    assert normalized == [
        str(system_tool.resolve()),
        "--prefix",
        "vscode-extension",
        "test",
    ]
    assert roots == (runtime_root.resolve(),)


def test_distro_npm_does_not_publish_a_widened_sandbox_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    distro_npm = _executable(tmp_path / "usr" / "bin" / "npm")
    monkeypatch.setattr(
        worker_workspace.shutil,
        "which",
        lambda name, path=None: str(distro_npm) if name == "npm" else None,
    )

    normalized, roots = (
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            ["npm", "test"], repo
        )
    )

    assert normalized == [str(distro_npm.resolve()), "test"]
    assert roots == ()


def test_bubblewrap_publishes_nvm_root_for_npm_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path)
    (workspace.path / ".git").write_text(
        "gitdir: /nonexistent/npm-nvm\n", encoding="utf-8"
    )
    home = (tmp_path / "fake-home").resolve()
    home.mkdir()
    runtime_root = home / ".nvm" / "versions" / "node" / "v24.15.0"
    npm = _executable(runtime_root / "bin" / "npm")
    monkeypatch.setattr(worker_workspace.Path, "home", lambda: home)

    argv = worker_workspace.sandbox_argv(
        workspace,
        "validation",
        [str(npm.resolve()), "--prefix", "vscode-extension", "test"],
        backend="bubblewrap",
    )

    bind_index = argv.index(str(runtime_root.resolve()))
    assert argv[bind_index - 1] == "--ro-bind"
    assert argv[bind_index + 1] == str(runtime_root.resolve())


def test_bubblewrap_does_not_publish_a_root_for_distro_npm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path)
    (workspace.path / ".git").write_text(
        "gitdir: /nonexistent/npm-distro\n", encoding="utf-8"
    )
    home = tmp_path / "fake-home"
    home.mkdir()
    distro_npm = _executable(tmp_path / "usr" / "bin" / "npm")
    monkeypatch.setattr(worker_workspace.Path, "home", lambda: home)

    argv = worker_workspace.sandbox_argv(
        workspace,
        "validation",
        [str(distro_npm.resolve()), "test"],
        backend="bubblewrap",
    )

    # Present exactly once, as the executed command -- never as an extra
    # ``--ro-bind`` mount target, since a distro-owned command lives beneath
    # the already-published ``/usr`` bind and needs no extra sandbox root.
    assert argv.count(str(distro_npm.resolve())) == 1
    assert argv[-2:] == [str(distro_npm.resolve()), "test"]


def test_npm_capability_preflight_prefix_card_becomes_launch_capable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_npm = _executable(tmp_path.parent / "system" / "npm")
    monkeypatch.setattr(
        worker_workspace.shutil,
        "which",
        lambda name, path=None: str(system_npm) if name == "npm" else None,
    )
    monkeypatch.setattr(
        worker_workspace,
        "_declared_workspace_seed_closure",
        lambda *args: ((), (), ()),
    )

    assert worker_workspace.preflight_validation_capabilities(
        tmp_path,
        {
            "allowed_writes": [],
            "validation": ["npm --prefix vscode-extension test"],
        },
    ) == ()


def test_npm_capability_preflight_reports_exact_failure_when_untrusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker_workspace.shutil, "which", lambda name, path=None: None)
    monkeypatch.setattr(
        worker_workspace,
        "_declared_workspace_seed_closure",
        lambda *args: ((), (), ()),
    )

    missing = worker_workspace.preflight_validation_capabilities(
        tmp_path,
        {
            "allowed_writes": [],
            "validation": ["npm --prefix vscode-extension test"],
        },
    )

    assert missing == ("executable:validation_executable_unavailable:npm",)


def test_npm_family_nvm_root_rejects_foreign_owner_and_world_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    runtime_root = tmp_path / ".nvm" / "versions" / "node" / "v24.15.0"
    system_npx = _executable(runtime_root / "bin" / "npx")
    monkeypatch.setattr(
        worker_workspace.shutil,
        "which",
        lambda name, path=None: str(system_npx) if name == "npx" else None,
    )
    monkeypatch.setattr(
        worker_workspace, "stat_owned_by_current_user", lambda _info: False
    )

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_executable_runtime_root_untrusted_owner",
    ):
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            ["npx", "mocha"], repo
        )

    monkeypatch.setattr(
        worker_workspace, "stat_owned_by_current_user", lambda _info: True
    )
    monkeypatch.setattr(
        worker_workspace, "posix_path_modes_supported", lambda _platform=None: True
    )
    monkeypatch.setattr(worker_workspace.stat, "S_IMODE", lambda mode: 0o002)
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_executable_runtime_root_world_writable",
    ):
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            ["npx", "mocha"], repo
        )


def test_npm_system_tool_authority_rejects_repository_owned_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_npm = _executable(tmp_path / "bin" / "npm")
    monkeypatch.setattr(
        worker_workspace.shutil, "which", lambda name, path=None: str(repo_npm)
    )

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_executable_repository_owned",
    ):
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            ["npm", "test"], tmp_path
        )


def test_node_capability_preflight_uses_the_same_system_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_node = _executable(tmp_path.parent / "system" / "node")
    monkeypatch.setattr(
        worker_workspace.shutil,
        "which",
        lambda name, path=None: str(system_node) if name == "node" else None,
    )
    monkeypatch.setattr(
        worker_workspace,
        "_declared_workspace_seed_closure",
        lambda *args: ((), (), ()),
    )

    assert worker_workspace.preflight_validation_capabilities(
        tmp_path,
        {"allowed_writes": [], "validation": ["node test/check.js"]},
    ) == ()


@pytest.mark.parametrize(
    ("tool", "command"),
    [
        ("cmake", "cmake --build --preset windows-llvm-debug"),
        ("ctest", "ctest --preset windows-llvm-debug"),
    ],
)
def test_cmake_family_uses_the_trusted_system_tool_authority(
    tool: str, command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_tool = _executable(tmp_path.parent / "system" / tool)
    monkeypatch.setattr(
        worker_workspace.shutil,
        "which",
        lambda name, path=None: str(system_tool) if name == tool else None,
    )
    monkeypatch.setattr(
        worker_workspace,
        "_declared_workspace_seed_closure",
        lambda *args: ((), (), ()),
    )

    normalized, roots = (
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            command.split(), tmp_path
        )
    )
    assert normalized == [str(system_tool.resolve()), *command.split()[1:]]
    assert roots == ()
    assert worker_workspace.preflight_validation_capabilities(
        tmp_path, {"allowed_writes": [], "validation": [command]}
    ) == ()


def test_every_source_graph_language_has_a_trusted_validation_executable() -> None:
    by_language = validation_toolchains.VALIDATION_EXECUTABLES_BY_LANGUAGE
    assert set(by_language) == set(source_graph_languages.LANGUAGE_BY_ID)
    runnable = (
        worker_workspace._TRUSTED_VALIDATION_SYSTEM_EXECUTABLES
        | worker_workspace._TRUSTED_VALIDATION_BARE_EXECUTABLES
    )
    for language_id in source_graph_languages.LANGUAGE_BY_ID:
        assert by_language[language_id], language_id
        assert by_language[language_id] <= runnable, language_id
    assert (
        worker_workspace._TRUSTED_VALIDATION_SYSTEM_EXECUTABLES
        == validation_toolchains.SYSTEM_VALIDATION_EXECUTABLES
    )
    assert {"git", "node", "npm", "npx", "cmake", "ctest", "g++", "clang++"} <= (
        validation_toolchains.SYSTEM_VALIDATION_EXECUTABLES
    )
    # Versioned and cross driver names stay registry-only (NF-2026-02164).
    assert not {"clang++-20", "x86_64-w64-mingw32-g++-posix"} & (
        validation_toolchains.SYSTEM_VALIDATION_EXECUTABLES
    )
    assert not (
        validation_toolchains.SYSTEM_VALIDATION_EXECUTABLES
        & worker_workspace._TRUSTED_VALIDATION_BARE_EXECUTABLES
    )


_LANGUAGE_TOOL_COMMANDS = [
    ("php", "php vendor/bin/phpunit"),
    ("phpunit", "phpunit --testdox"),
    ("go", "go test ./..."),
    ("cargo", "cargo test --locked"),
    ("dotnet", "dotnet test"),
    ("node", "node test/check.js"),
]


@pytest.mark.parametrize(("tool", "command"), _LANGUAGE_TOOL_COMMANDS)
def test_language_toolchain_head_outside_repo_is_trusted(
    tool: str, command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    system_tool = _executable(tmp_path / "system" / tool)
    monkeypatch.setattr(
        worker_workspace.shutil,
        "which",
        lambda name, path=None: str(system_tool) if name == tool else None,
    )

    normalized, roots = (
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            command.split(), repo
        )
    )
    assert normalized == [str(system_tool.resolve()), *command.split()[1:]]
    assert roots == ()


@pytest.mark.parametrize("owned_dir", ["bin", ".aiworkhub/worktrees/w1/bin"])
@pytest.mark.parametrize(("tool", "command"), _LANGUAGE_TOOL_COMMANDS)
def test_language_toolchain_head_inside_repo_or_worktree_is_refused(
    tool: str,
    command: str,
    owned_dir: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo_tool = _executable(repo / owned_dir / tool)
    monkeypatch.setattr(
        worker_workspace.shutil, "which", lambda name, path=None: str(repo_tool)
    )

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_executable_repository_owned",
    ):
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            command.split(), repo
        )


def test_unlisted_bare_head_is_still_not_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        worker_workspace.shutil,
        "which",
        lambda name, path=None: pytest.fail(f"unexpected which({name})"),
    )
    assert worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
        ["cpack", "-G", "ZIP"], tmp_path
    ) == (["cpack", "-G", "ZIP"], ())
    with pytest.raises(
        worker_workspace.WorkspaceError, match="validation_executable_not_approved"
    ):
        worker_workspace._resolve_trusted_system_validation_executable("cpack", tmp_path)


def test_cmake_capability_preflight_refuses_when_unresolvable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker_workspace.shutil, "which", lambda name, path=None: None)
    monkeypatch.setattr(
        worker_workspace,
        "_declared_workspace_seed_closure",
        lambda *args: ((), (), ()),
    )

    missing = worker_workspace.preflight_validation_capabilities(
        tmp_path,
        {"allowed_writes": [], "validation": ["cmake --build out/build"]},
    )

    assert missing == ("executable:validation_executable_unavailable:cmake",)


def test_cmake_system_tool_authority_rejects_repository_owned_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_cmake = _executable(tmp_path / "tools" / "cmake")
    monkeypatch.setattr(
        worker_workspace.shutil, "which", lambda name, path=None: str(repo_cmake)
    )

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_executable_repository_owned",
    ):
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            ["cmake", "--build", "out/build"], tmp_path
        )


@pytest.mark.parametrize("tool", ["cmake", "ctest"])
def test_installed_cmake_family_is_trusted_and_version_verified(
    tool: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    discovered = shutil.which(tool)
    if discovered is None:
        pytest.skip(f"{tool} is not installed on this host")
    normalized, _roots = (
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            [tool, "--version"], tmp_path
        )
    )
    assert normalized[0] == str(Path(discovered).resolve())
    # The coordinator-side probe the toolchain authority records as the fact.
    _no_secure_lane(monkeypatch)
    version = worker_workspace.trusted_validation_executable_version(normalized[0])
    assert version.startswith(f"{tool} version ")


def test_git_system_tool_authority_rejects_repository_owned_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_git = tmp_path / "bin" / "git"
    repo_git.parent.mkdir()
    repo_git.write_text("#!/bin/sh\n", encoding="utf-8")
    repo_git.chmod(0o755)
    monkeypatch.setattr(
        worker_workspace.shutil, "which", lambda name, path=None: str(repo_git)
    )

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_executable_repository_owned",
    ):
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            ["git", "diff", "--check"], tmp_path
        )


def test_repo_venv_mypy_preferred_over_system(tmp_path, monkeypatch) -> None:
    repo_mypy = _runtime_executable(tmp_path / ".venv", "mypy")

    sys_prefix = tmp_path / "sys"
    sys_mypy = _runtime_executable(sys_prefix, "mypy")

    fake_module = tmp_path / "src" / "aiworkhub" / "worker_workspace.py"
    fake_module.parent.mkdir(parents=True, exist_ok=True)
    fake_module.touch()
    monkeypatch.setattr(worker_workspace, "__file__", str(fake_module))

    approved = set(worker_workspace._TRUSTED_VALIDATION_BARE_EXECUTABLES)
    with monkeypatch.context() as m:
        m.setattr(
            worker_workspace,
            "_TRUSTED_VALIDATION_BARE_EXECUTABLES",
            approved | {"mypy"},
        )
        m.setattr(worker_workspace.sys, "prefix", str(sys_prefix))
        m.setattr(worker_workspace.sys, "base_prefix", "/something/else")
        m.delenv("VIRTUAL_ENV", raising=False)

        result = worker_workspace._resolve_trusted_validation_executable(
            "mypy", repo=None
        )

    assert result.path == repo_mypy.resolve()
    assert result.root == (tmp_path / ".venv").resolve(strict=False)


def test_run_validations_mypy_declared_argv_bare_executed_is_repo_venv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = _workspace(tmp_path)
    mypy = _runtime_executable(tmp_path / ".venv", "mypy")
    captured: dict[str, object] = {}
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setattr(
        worker_workspace.sys, "prefix", worker_workspace.sys.base_prefix
    )
    monkeypatch.setattr(
        worker_workspace, "select_sandbox_backend", lambda: "landlock"
    )
    monkeypatch.setattr(
        worker_workspace,
        "provision_validation_exec_scratch",
        lambda ws, **_: tmp_path / "scratch",
    )
    monkeypatch.setattr(
        worker_workspace, "cleanup_validation_exec_scratch", lambda path: None
    )
    monkeypatch.setattr(
        worker_workspace,
        "sandbox_argv",
        lambda ws, adapter_id, argv, **kw: list(argv),
    )
    monkeypatch.setattr(
        worker_workspace, "sanitized_env", lambda *a, **kw: {"PATH": "/bin"}
    )

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["shell"] = kwargs.get("shell")
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(worker_workspace.subprocess, "run", fake_run)

    result = worker_workspace.run_validations(workspace, ["mypy check src"])

    assert result[0]["declared_command"] == "mypy check src"
    assert result[0]["declared_argv"] == ["mypy", "check", "src"]
    assert result[0]["argv"] == [str(mypy.resolve()), "check", "src"]
    assert result[0]["executed_argv"] == [str(mypy.resolve()), "check", "src"]
    assert result[0]["argv_rewritten"] is True
    assert captured["argv"] == [str(mypy.resolve()), "check", "src"]
    assert captured["shell"] is False


def test_run_validations_bare_pytest_executes_trusted_repo_interpreter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """NF-2026-00271: a bare ``pytest`` command must execute through the trusted
    repository interpreter (``sys.executable -m pytest``) when a trusted pytest
    runtime root is available -- never through an unverifiable PATH ``pytest``."""
    workspace = _workspace(tmp_path)
    runtime_root = tmp_path / "project" / ".venv"
    runtime_root.mkdir(parents=True)
    interpreter = runtime_root / worker_workspace._python_interpreter_relative_paths()[0]
    interpreter.parent.mkdir(parents=True, exist_ok=True)
    interpreter.write_text("#!/bin/sh\n", encoding="utf-8")
    interpreter.chmod(0o700)
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        worker_workspace,
        "_resolve_trusted_validation_executable",
        lambda name, repo=None: worker_workspace.TrustedValidationExecutable(
            path=runtime_root / "bin" / name,
            root=runtime_root.resolve(strict=False),
        ),
    )
    monkeypatch.setattr(
        worker_workspace,
        "resolve_trusted_pytest_runtime_root",
        lambda: runtime_root.resolve(strict=False),
    )
    monkeypatch.setattr(
        worker_workspace,
        "_validation_pythonpath_readonly_dirs",
        lambda components: tuple(Path(c) for c in components),
    )
    monkeypatch.setattr(
        worker_workspace,
        "resolve_validation_pythonpath",
        lambda workspace, backend, components: str(runtime_root.resolve(strict=False)),
    )
    monkeypatch.setattr(worker_workspace, "select_sandbox_backend", lambda: "landlock")
    monkeypatch.setattr(
        worker_workspace,
        "provision_validation_exec_scratch",
        lambda ws, **_: tmp_path / "scratch",
    )
    monkeypatch.setattr(
        worker_workspace, "cleanup_validation_exec_scratch", lambda path: None
    )
    monkeypatch.setattr(
        worker_workspace,
        "sandbox_argv",
        lambda ws, adapter_id, argv, **kw: list(argv),
    )
    monkeypatch.setattr(
        worker_workspace, "sanitized_env", lambda *a, **kw: {"PATH": "/bin"}
    )

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["shell"] = kwargs.get("shell")
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(worker_workspace.subprocess, "run", fake_run)

    result = worker_workspace.run_validations(workspace, ["pytest -q"])

    expected = [str(interpreter), "-P", "-m", "pytest", "-q"]
    assert result[0]["executed_argv"] == expected
    assert result[0]["argv"] == expected
    assert result[0]["argv_rewritten"] is True
    assert captured["argv"] == expected
    assert captured["shell"] is False


def _no_secure_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable() -> str:
        raise worker_workspace.WorkspaceError(
            "windows_appcontainer_sandbox_unavailable:win32_appcontainer_unavailable"
        )

    monkeypatch.setattr(worker_workspace, "select_sandbox_backend", unavailable)


def _capture_direct_probe(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stdout: str = "tool 9.9.9\n",
    returncode: int = 0,
) -> dict[str, object]:
    captured: dict[str, object] = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, returncode, stdout, "")

    monkeypatch.setattr(worker_workspace.subprocess, "run", fake_run)
    monkeypatch.setattr(
        worker_workspace,
        "sanitized_env",
        lambda *args, **kwargs: {"PATH": "/usr/bin:/bin", "PYTHONPATH": "/attacker"},
    )
    monkeypatch.setattr(
        worker_workspace,
        "sandbox_argv",
        lambda *args, **kwargs: pytest.fail("this host has no sandbox lane to use"),
    )
    return captured


def test_version_probe_measures_directly_when_no_secure_lane_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # NF-2026-00010: Windows has neither bubblewrap nor Landlock, and returning
    # the empty fact there recorded every installed tool as version-less.
    executable = _executable(tmp_path / "bin" / "tool")
    _no_secure_lane(monkeypatch)
    captured = _capture_direct_probe(monkeypatch)

    assert (
        worker_workspace.trusted_validation_executable_version(str(executable))
        == "tool 9.9.9"
    )
    assert captured["argv"] == [str(executable.resolve()), "--version"]


def test_version_probe_measures_directly_on_editor_hosted_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _executable(tmp_path / "bin" / "tool")
    monkeypatch.setattr(
        worker_workspace,
        "select_sandbox_backend",
        lambda: worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
    )
    captured = _capture_direct_probe(monkeypatch)

    assert (
        worker_workspace.trusted_validation_executable_version(str(executable))
        == "tool 9.9.9"
    )
    assert captured["argv"] == [str(executable.resolve()), "--version"]


def test_direct_version_probe_is_shell_free_path_bound_and_time_limited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _executable(tmp_path / "bin" / "tool")
    _no_secure_lane(monkeypatch)
    captured = _capture_direct_probe(monkeypatch)

    worker_workspace.trusted_validation_executable_version(str(executable))

    kwargs = captured["kwargs"]
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == 5
    assert Path(captured["argv"][0]).is_absolute()
    # The probe must not inherit an import path that could shadow a validator.
    assert "PYTHONPATH" not in kwargs["env"]
    assert kwargs["cwd"] != str(tmp_path)


def _inject_probe_run(monkeypatch: pytest.MonkeyPatch, outcomes: list[object]):
    timeouts: list[float] = []

    def fake_run(argv, **kwargs):
        timeouts.append(kwargs["timeout"])
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(worker_workspace.subprocess, "run", fake_run)
    monkeypatch.setattr(
        worker_workspace,
        "sanitized_env",
        lambda *args, **kwargs: {"PATH": "/usr/bin:/bin"},
    )
    return timeouts


def test_direct_version_probe_retries_once_with_longer_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _executable(tmp_path / "bin" / "ctest")
    argv = (str(executable), "--version")
    timeouts = _inject_probe_run(
        monkeypatch,
        [
            subprocess.TimeoutExpired(argv, 5),
            subprocess.CompletedProcess(argv, 0, "ctest version 3.31.0\n", ""),
        ],
    )

    assert (
        worker_workspace._direct_trusted_version_fact(argv)
        == "ctest version 3.31.0"
    )
    assert timeouts == [5, 20]


def test_direct_version_probe_second_timeout_stays_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _executable(tmp_path / "bin" / "ctest")
    argv = (str(executable), "--version")
    timeouts = _inject_probe_run(
        monkeypatch,
        [subprocess.TimeoutExpired(argv, 5), subprocess.TimeoutExpired(argv, 20)],
    )

    assert worker_workspace._direct_trusted_version_fact(argv) == ""
    assert timeouts == [5, 20]


def test_direct_version_probe_does_not_retry_other_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _executable(tmp_path / "bin" / "ctest")
    argv = (str(executable), "--version")
    timeouts = _inject_probe_run(monkeypatch, [OSError("launch failed")])

    assert worker_workspace._direct_trusted_version_fact(argv) == ""
    assert timeouts == [5]


def test_direct_version_probe_stays_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _executable(tmp_path / "bin" / "tool")
    _no_secure_lane(monkeypatch)
    _capture_direct_probe(monkeypatch, returncode=1)

    assert worker_workspace.trusted_validation_executable_version(str(executable)) == ""

    _no_secure_lane(monkeypatch)
    _capture_direct_probe(monkeypatch, stdout="   \n")

    assert worker_workspace.trusted_validation_executable_version(str(executable)) == ""


def test_direct_version_probe_refuses_a_missing_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_secure_lane(monkeypatch)
    monkeypatch.setattr(
        worker_workspace.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("a missing tool must never be probed"),
    )

    assert (
        worker_workspace.trusted_validation_executable_version(
            str(tmp_path / "bin" / "absent")
        )
        == ""
    )


def test_module_version_probe_reports_the_module_not_the_interpreter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The running interpreter answers its own ``--version`` from sys.version_info,
    # but ``-m ruff`` asks about Ruff and must still be measured (NF-2026-00010).
    _no_secure_lane(monkeypatch)
    captured = _capture_direct_probe(monkeypatch, stdout="ruff 0.16.1\n")

    assert (
        worker_workspace.trusted_validation_module_version(sys.executable, "ruff")
        == "ruff 0.16.1"
    )
    assert captured["argv"][1:] == ["-I", "-m", "ruff", "--version"]


def test_module_version_probe_refuses_a_malformed_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        worker_workspace.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("a malformed module must never be probed"),
    )

    assert worker_workspace.trusted_validation_module_version(sys.executable, "") == ""
    assert (
        worker_workspace.trusted_validation_module_version(sys.executable, "ruff check")
        == ""
    )
    assert (
        worker_workspace.trusted_validation_module_version(sys.executable, "-mruff")
        == ""
    )
