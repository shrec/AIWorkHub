from __future__ import annotations

import errno
import hashlib
import json
import os
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import worker_workspace  # noqa: E402
from aiworkhub import platform_io  # noqa: E402
from aiworkhub import promotion_merge  # noqa: E402

# NF-2026-02428: create_workspace's pre-create toplevel guard runs this probe.
_TOPLEVEL_PROBE = ["git", "rev-parse", "--show-toplevel"]


def _allow_toplevel_probe(fake: Callable[..., object]) -> Callable[..., object]:
    """Route only the pre-create toplevel probe to the real runner; fake the rest."""
    real_run = worker_workspace._run

    def run(argv, *args, **kwargs):
        if list(argv) == _TOPLEVEL_PROBE:
            return real_run(argv, *args, **kwargs)
        return fake(argv, *args, **kwargs)

    return run


def _fchmod_permitted() -> bool:
    """Whether this environment can actually execute an ``fchmod``.

    The worker sandbox denies chmod with seccomp, so any case that exercises the
    real ``fchmod`` branch fails there with ``PermissionError`` no matter what
    the code under test does. That made ``worker_workspace.py`` effectively
    un-cardable: a task whose validation ran this file died at
    ``validation_failed`` for a reason unrelated to its change, and the failure
    named an assertion rather than the missing capability.

    Probing the capability and skipping states the truth -- this host cannot
    exercise the branch -- the same way the ``openat2`` guards below already do.
    Outside the sandbox the probe succeeds and every case still runs.
    """

    if not hasattr(os, "fchmod"):
        # Windows has no fchmod at all -- not denied, absent -- so this
        # environment cannot exercise the branch either way.
        return False

    # os.fchmod does not exist on Windows at all, so calling it there raises
    # AttributeError -- which "except OSError" does not catch, and which fails
    # the whole module at collection rather than answering "not permitted".
    if not hasattr(os, "fchmod"):
        return False

    import tempfile

    descriptor, name = tempfile.mkstemp()
    try:
        os.fchmod(descriptor, 0o600)
        return True
    except OSError:
        return False
    finally:
        os.close(descriptor)
        os.unlink(name)


_FCHMOD_PERMITTED = _fchmod_permitted()
_FCHMOD_DENIED_REASON = "fchmod is denied here (worker sandbox seccomp policy)"


def _host_prefix_lstat_permitted() -> bool:
    """Whether this token can read attributes of the host interpreter prefix.

    run_validations walks the ancestors of the approved pythonpath site, which
    lstats ``sys.prefix``. An AppContainer token cannot, so those cases fail
    with PermissionError regardless of the code under test (NF-2026-01067).
    Only PermissionError answers "not permitted", including the AppContainer
    sitecustomize's FileNotFoundError chained from one (NF-2026-01037);
    anything else propagates.
    """

    try:
        os.lstat(Path(sys.prefix))
    except PermissionError:
        return False
    except FileNotFoundError as exc:
        if isinstance(exc.__cause__, PermissionError):
            return False
        raise
    return True


_REQUIRES_HOST_PREFIX_LSTAT = pytest.mark.skipif(
    not _host_prefix_lstat_permitted(),
    reason="host interpreter prefix is not readable from this token (NF-2026-01067)",
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        shell=False,
    )


def test_cleanup_unregisters_a_registered_worktree_whose_directory_is_missing(
    repo: Path,
    tmp_path: Path,
) -> None:
    request_id = "req-missing-registration"
    root = tmp_path / "worktrees" / request_id
    path = root / "worktree"
    home = root / "home"
    assert _git(repo, "worktree", "add", "--detach", str(path), "HEAD").returncode == 0
    home.mkdir(parents=True)
    # Model the externally removed/crashed workspace that originally left a
    # prunable Git administrative record behind.
    import shutil

    shutil.rmtree(path)
    before = _git(repo, "worktree", "list", "--porcelain").stdout
    assert path.as_posix() in before

    worker_workspace.cleanup_workspace(repo, path, home)

    after = _git(repo, "worktree", "list", "--porcelain").stdout
    assert path.as_posix() not in after
    assert not root.exists()


def test_cleanup_registered_worktree_is_process_free(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
    tmp_path: Path,
) -> None:
    request_id = "req-process-free-cleanup"
    root = tmp_path / "worktrees" / request_id
    path = root / "worktree"
    home = root / "home"
    assert _git(repo, "worktree", "add", "--detach", str(path), "HEAD").returncode == 0
    home.mkdir(parents=True)
    before = _git(repo, "worktree", "list", "--porcelain").stdout
    assert path.as_posix() in before

    def subprocess_forbidden(*_args, **_kwargs):
        raise AssertionError("cleanup must not spawn Git")

    monkeypatch.setattr(worker_workspace, "_run", subprocess_forbidden)
    worker_workspace.cleanup_workspace(repo, path, home, git_timeout=0.01)

    assert not root.exists()
    after = _git(repo, "worktree", "list", "--porcelain").stdout
    assert path.as_posix() not in after


def test_cleanup_fails_closed_on_mismatched_reciprocal_registration(
    repo: Path,
    tmp_path: Path,
) -> None:
    request_id = "req-mismatched-registration"
    root = tmp_path / "worktrees" / request_id
    path = root / "worktree"
    home = root / "home"
    assert _git(repo, "worktree", "add", "--detach", str(path), "HEAD").returncode == 0
    home.mkdir(parents=True)
    marker = path / ".git"
    admin_dir = worker_workspace._gitdir_pointer(
        marker, label="test_workspace_marker"
    )
    (admin_dir / "gitdir").write_text(
        str(tmp_path / "different" / ".git"), encoding="utf-8"
    )

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="workspace_cleanup_registration_mismatch",
    ):
        worker_workspace.cleanup_workspace(repo, path, home)
    assert root.exists()


def test_cleanup_accepts_bounded_partial_forward_registration(
    repo: Path,
    tmp_path: Path,
) -> None:
    root = tmp_path / "worktrees" / "req-partial-registration"
    path = root / "worktree"
    home = root / "home"
    assert _git(repo, "worktree", "add", "--detach", str(path), "HEAD").returncode == 0
    home.mkdir(parents=True)
    admin_dir = worker_workspace._gitdir_pointer(
        path / ".git", label="test_workspace_marker"
    )
    (admin_dir / "gitdir").unlink()

    worker_workspace.cleanup_workspace(repo, path, home)

    assert not root.exists()
    assert not admin_dir.exists()


def test_cleanup_unregistered_request_workspace_needs_no_git_repository(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "synthetic-repo"
    repo.mkdir()
    root = tmp_path / "worktrees" / "req-unregistered"
    path = root / "worktree"
    home = root / "home"
    path.mkdir(parents=True)
    home.mkdir()

    def subprocess_forbidden(*_args, **_kwargs):
        raise AssertionError("unregistered cleanup must not spawn Git")

    monkeypatch.setattr(worker_workspace, "_run", subprocess_forbidden)
    worker_workspace.cleanup_workspace(repo, path, home)

    assert not root.exists()


def test_create_workspace_timeout_uses_process_free_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
) -> None:
    run_calls: list[tuple[str, ...]] = []
    cleanup_calls: list[tuple[Path, Path, Path]] = []

    def fail_worktree_add(argv, **_kwargs):
        run_calls.append(tuple(argv))
        raise worker_workspace.GitCommandTimeout(
            phase="workspace_provision",
            argv=list(argv),
            cwd=repo,
            timeout=1.0,
            pid=4242,
            tree_terminated=True,
        )

    monkeypatch.setattr(worker_workspace, "_run", _allow_toplevel_probe(fail_worktree_add))
    monkeypatch.setattr(
        worker_workspace,
        "cleanup_workspace",
        lambda cleanup_repo, path, home: cleanup_calls.append(
            (cleanup_repo, path, home)
        ),
    )

    with pytest.raises(worker_workspace.GitCommandTimeout):
        worker_workspace.create_workspace(
            repo,
            "req-create-timeout",
            {"allowed_writes": [], "validation": []},
            "validation",
        )

    assert len(run_calls) == 1
    assert run_calls[0][:3] == ("git", "worktree", "add")
    assert len(cleanup_calls) == 1


def test_claude_credential_projection_refresh_is_narrow_atomic_and_private(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source_home = tmp_path / "source-home"
    source_claude = source_home / ".claude"
    source_claude.mkdir(parents=True, mode=0o700)
    (source_claude / ".credentials.json").write_text(
        '{"token":"secret-v1"}\n', encoding="utf-8"
    )
    home = tmp_path / "isolated-home"
    home.mkdir(mode=0o700)
    (home / "tmp").mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(source_home))

    first = worker_workspace.refresh_claude_credential_projection(home)
    (source_claude / ".credentials.json").write_text(
        '{"token":"secret-v2"}\n', encoding="utf-8"
    )
    second = worker_workspace.refresh_claude_credential_projection(home)

    destination = home / ".claude" / ".credentials.json"
    assert first["refreshed"] is True
    assert second["refreshed"] is True
    assert destination.read_text(encoding="utf-8") == '{"token":"secret-v2"}\n'
    if worker_workspace.posix_path_modes_supported():
        assert stat.S_IMODE(destination.stat().st_mode) == 0o600
        assert stat.S_IMODE(destination.parent.stat().st_mode) == 0o700
    assert "secret" not in json.dumps(second)


def test_claude_credential_projection_rejects_destination_symlink(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    make_symlink: Callable[[Path, Path], None],
) -> None:
    source_home = tmp_path / "source-home"
    source_claude = source_home / ".claude"
    source_claude.mkdir(parents=True, mode=0o700)
    (source_claude / ".credentials.json").write_text("{}", encoding="utf-8")
    home = tmp_path / "isolated-home"
    home.mkdir(mode=0o700)
    destination_dir = home / ".claude"
    destination_dir.mkdir(mode=0o700)
    make_symlink(
        tmp_path / "outside-credential", destination_dir / ".credentials.json"
    )
    monkeypatch.setenv("HOME", str(source_home))

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="claude_credential_destination_symlink_forbidden",
    ):
        worker_workspace.refresh_claude_credential_projection(home)


def test_opencode_credential_home_projects_only_auth_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source_home = tmp_path / "source-home"
    source = source_home / ".local" / "share" / "opencode" / "auth.json"
    source.parent.mkdir(parents=True, mode=0o700)
    source.write_text('{"openai":{"token":"test"}}\n', encoding="utf-8")
    source.chmod(0o600)
    (source.parent / "opencode.db").write_text("do-not-copy", encoding="utf-8")
    monkeypatch.setenv("HOME", str(source_home))
    isolated = tmp_path / "isolated-home"

    worker_workspace._credential_home(isolated, "opencode_cli")

    destination = isolated / ".local" / "share" / "opencode" / "auth.json"
    assert destination.read_bytes() == source.read_bytes()
    assert not (destination.parent / "opencode.db").exists()


def test_opencode_credential_home_missing_auth_has_stable_classification(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source_home = tmp_path / "source-home"
    source_home.mkdir()
    monkeypatch.setenv("HOME", str(source_home))

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="^opencode_auth_unavailable:opencode_auth_source_unavailable$",
    ):
        worker_workspace._credential_home(tmp_path / "isolated-home", "opencode_cli")


@pytest.fixture
def repo(tmp_path: Path, native_git_cwd_or_skip: None) -> Path:
    root = tmp_path / "parent"
    root.mkdir()
    assert _git(root, "init", "-q").returncode == 0
    assert _git(root, "config", "user.email", "tests@example.invalid").returncode == 0
    assert _git(root, "config", "user.name", "Task MCP Tests").returncode == 0
    (root / "read").mkdir()
    (root / "out").mkdir()
    # These bytes participate in Git/tree and workspace-baseline hashes.  Use
    # byte-exact writes so Windows newline translation cannot change the
    # checked-out worktree relative to the fixture's parent tree.
    (root / "read" / "input.txt").write_bytes(b"input-v1\n")
    (root / "out" / "result.txt").write_bytes(b"result-v1\n")
    (root / "AGENTS.md").write_bytes(b"agents-v1\n")
    (root / "parent-secret.txt").write_bytes(b"secret\n")
    assert (
        _git(
            root,
            "add",
            "read/input.txt",
            "out/result.txt",
            "AGENTS.md",
            "parent-secret.txt",
        ).returncode
        == 0
    )
    assert _git(root, "commit", "-qm", "fixture").returncode == 0
    return root


def _workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path, request: str):
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "worktrees"),
    )
    return worker_workspace.create_workspace(
        repo,
        request,
        {
            "allowed_writes": ["out/result.txt"],
            "read_first": ["read/input.txt"],
        },
        "validation",
    )


def test_workspace_seeds_omitted_exact_validation_script(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    script = repo / "scripts" / "validate.py"
    script.parent.mkdir()
    script.write_text("print('ok')\n", encoding="utf-8")
    assert _git(repo, "add", "scripts/validate.py").returncode == 0
    assert _git(repo, "commit", "-qm", "validation script").returncode == 0
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))

    workspace = worker_workspace.create_workspace(
        repo,
        "req-validation-script",
        {
            "allowed_writes": ["out/result.txt"],
            "read_first": ["read/input.txt"],
            "validation": ["python scripts/validate.py"],
        },
        "validation",
    )

    assert (workspace.path / "scripts" / "validate.py").is_file()


@pytest.mark.parametrize("field", ["immutable_inputs", "read_first"])
def test_workspace_rejects_missing_exact_card_input_before_git_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path, field: str
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))

    def git_launch_forbidden(*_args, **_kwargs):
        raise AssertionError("missing input must fail before worktree launch")

    monkeypatch.setattr(worker_workspace, "_run", _allow_toplevel_probe(git_launch_forbidden))
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match=rf"workspace_required_input_missing:field={field}:index=0:path=missing/input.py",
    ):
        worker_workspace.create_workspace(
            repo,
            f"req-missing-{field}",
            {"allowed_writes": ["out/result.txt"], field: ["missing/input.py"]},
            "validation",
        )


@pytest.mark.parametrize("suffix", [":1-5", ":7"])
def test_exact_required_card_inputs_strips_read_first_range_suffix(
    repo: Path, suffix: str
) -> None:
    card = {
        "allowed_writes": ["out/result.txt"],
        "read_first": [f"read/input.txt{suffix}"],
    }
    rows = worker_workspace._exact_required_card_inputs(
        repo, card, ("out/result.txt",)
    )
    assert "read/input.txt" in rows


def test_exact_required_card_inputs_missing_read_first_range_reports_bare_path(
    repo: Path,
) -> None:
    card = {
        "allowed_writes": ["out/result.txt"],
        "read_first": ["missing/input.py:1-5"],
    }
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="workspace_required_input_missing:field=read_first:index=0:path=missing/input.py",
    ):
        worker_workspace._exact_required_card_inputs(repo, card, ("out/result.txt",))


def test_exact_required_card_inputs_immutable_inputs_range_suffix_not_stripped(
    repo: Path,
) -> None:
    card = {
        "allowed_writes": ["out/result.txt"],
        "immutable_inputs": ["read/input.txt:1-5"],
    }
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="workspace_required_input_missing:field=immutable_inputs:index=0:path=read/input.txt:1-5",
    ):
        worker_workspace._exact_required_card_inputs(repo, card, ("out/result.txt",))


def test_declared_workspace_seed_closure_strips_read_first_range_suffix(
    repo: Path,
) -> None:
    card = {
        "allowed_writes": ["out/result.txt"],
        "read_first": ["read/input.txt:1-5"],
    }
    _live_seeded, _support_seeded, seeded = (
        worker_workspace._declared_workspace_seed_closure(
            repo, card, ("out/result.txt",)
        )
    )
    assert "read/input.txt" in seeded
    assert "read/input.txt:1-5" not in seeded


def test_quality_review_read_only_input_paths_strips_read_first_range_suffix(
    repo: Path,
) -> None:
    result = worker_workspace.quality_review_read_only_input_paths(
        repo, read_first=["read/input.txt:1-5"]
    )
    assert result == ["read/input.txt"]


def test_workspace_rejects_missing_validation_script_before_git_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))

    def git_launch_forbidden(*_args, **_kwargs):
        raise AssertionError("missing validation script must fail before worktree launch")

    monkeypatch.setattr(worker_workspace, "_run", _allow_toplevel_probe(git_launch_forbidden))
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="workspace_required_input_missing:field=validation:index=0:path=scripts/missing.py",
    ):
        worker_workspace.create_workspace(
            repo,
            "req-missing-validation-script",
            {
                "allowed_writes": ["out/result.txt"],
                "validation": ["python scripts/missing.py"],
            },
            "validation",
        )


def test_workspace_allows_intended_output_to_be_absent_from_inputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))

    workspace = worker_workspace.create_workspace(
        repo,
        "req-new-output",
        {
            "allowed_writes": ["generated/result.py"],
            "required_outputs": ["generated/result.py"],
            "read_first": ["generated/result.py"],
            "validation": ["python generated/result.py"],
        },
        "validation",
    )

    assert (workspace.path / "generated" / "result.py").is_file()


def test_pinned_workspace_is_exact_base_without_live_overlay_or_placeholders(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    source = repo / "src" / "example.py"
    source.parent.mkdir()
    source.write_text("from base_dep import VALUE\n", encoding="utf-8")
    (repo / "src" / "base_dep.py").write_text(
        "VALUE = 'base'\n", encoding="utf-8"
    )
    assert _git(repo, "add", "src/example.py", "src/base_dep.py").returncode == 0
    assert _git(repo, "commit", "-qm", "pinned base").returncode == 0
    base_oid = _git(repo, "rev-parse", "HEAD").stdout.strip()

    source.write_text("from live_dep import VALUE\n", encoding="utf-8")
    (repo / "src" / "live_dep.py").write_text(
        "VALUE = 'live'\n", encoding="utf-8"
    )
    (repo / "src" / "new.py").write_text("NEW = True\n", encoding="utf-8")
    assert (
        _git(repo, "add", "src/example.py", "src/live_dep.py", "src/new.py").returncode
        == 0
    )
    assert _git(repo, "commit", "-qm", "live successor").returncode == 0

    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "pinned-worktrees"),
    )
    workspace = worker_workspace.create_workspace(
        repo,
        "req-pinned-baseline",
        {
            "allowed_writes": ["src/example.py", "src/new.py"],
            "read_first": ["src/example.py", "src/new.py"],
            "validation": [".venv/bin/python -m mypy src/example.py"],
        },
        "validation",
        pinned_base_oid=base_oid,
    )
    try:
        assert workspace.base_oid == base_oid
        assert (workspace.path / "src" / "example.py").read_text(
            encoding="utf-8"
        ) == "from base_dep import VALUE\n"
        assert (workspace.path / "src" / "base_dep.py").read_text(
            encoding="utf-8"
        ) == "VALUE = 'base'\n"
        assert not (workspace.path / "src" / "live_dep.py").exists()
        assert not (workspace.path / "src" / "new.py").exists()
        assert workspace.parent_baseline["src/example.py"] == (
            workspace.workspace_baseline["src/example.py"]
        )
        assert workspace.parent_baseline["src/new.py"] is None
        assert workspace.workspace_baseline["src/new.py"] is None
        assert worker_workspace.python_candidate_authority(workspace)["sources"] == []
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def _commit_validation_worker_package(repo: Path) -> None:
    source_package = Path(worker_workspace.__file__).resolve().parent
    destination_package = repo / "src" / "aiworkhub"
    destination_package.mkdir(parents=True)
    for name in (
        "__init__.py",
        "_version.py",
        "_platform_process.py",
        "platform_io.py",
        # NF-2026-02239: sandbox_cpu_budget is a relative sibling of worker_workspace
        # (validation_runner, which it imports, is listed below).
        "sandbox_cpu_budget.py",
        # worker_workspace imports its promotion write helper relatively (NF-2026-01198).
        "promotion_write.py",
        "promotion_conflict_detail.py",  # promote's conflict sha256 tail (NF-2026-01960)
        "dirty_canonical_seed.py",  # lazily imported dirty-at-seed probe/refusal (NF-2026-01997)
        "promotion_merge.py",  # three-way promotion merge, imported locally (NF-2026-01381)
        # NF-2026-00841: worker_workspace loads this sibling at runtime through
        # ``__import__``, so the seed closure must carry it and this fixture
        # repository must therefore track it too.
        "opencode_auth.py",
        "sqlite_readonly.py",  # opencode_auth opens its credential store through this sibling
        "runtime_temp.py",
        "validation_skip_audit.py",  # run_validations' env-skip audit (NF-2026-02307)
        "metadata_broker_status.py",  # run_validations' metadata_broker label (NF-2026-01031)
        "validation_compiler_cache.py",  # run_validations' compiler cache (NF-2026-02097)
        "cachedir_tag.py",  # worker_workspace imports its CACHEDIR.TAG probe relatively (NF-2026-02631)
        "windows_file_structures.py",
        "toolchain_authority.py",
        # toolchain_authority imports the registry remedy text from this sibling
        # lazily (NF-2026-02166), so the seed closure resolves it too.
        "validation_spawn_diagnosis.py",
        # worker_workspace imports the grammar mirror relatively (NF-2026-01042).
        "tree_sitter_cache.py",
        "validation_runner.py",
        # worker_workspace imports its trusted host-tool set from this
        # dependency-free sibling (NF-2026-01114).
        "validation_toolchains.py",
        # provider_tool_guards reads it as bytes, so the support tuple seeds it (NF-2026-01886).
        "tool_guard_hook.py",
        # worker_workspace's AppContainer validation helper imports these two
        # siblings by name, so the declared seed closure resolves them and this
        # fixture repository has to track them and their own closure.
        "repository_state.py",
        "storage_registry.py",
        "windows_appcontainer.py",
        # windows_appcontainer imports its SDK toolchain grant planner (NF-2026-02249).
        "toolchain_grants.py",
        # worker_workspace relays owner-session AppContainer validations through
        # this sibling (NF-2026-01154), so the seed closure resolves it too.
        "windows_private_session.py",
        "windows_job_structures.py",
        # platform_io's relative import of windows_mxc is repository-local.
        # The seed closure fails closed when the sibling is absent.
        "windows_mxc.py",
        "rework_overlay_packet.py",
        "worker_workspace.py",
        # ...and its rework-delta artifact block, re-exported at module end (NF-2026-01757).
        "rework_delta_artifact.py",
        "linux_kernel_abi.py",
        # worker_workspace imports its C/C++ include-seed helpers from here
        # (NF-2026-01156-RATCHET).
        "worker_workspace_include_seed.py",
        # ...and its AppContainer node argv rewrite (size ratchet).
        "worker_workspace_appcontainer_node.py",
        # worker_workspace hydrates repository-declared validation inputs from here
        # (NF-2026-01396).
        "validation_inputs.py",
        # ...and its AppContainer dotnet argv rewrite (NF-2026-01366).
        "worker_workspace_appcontainer_dotnet.py",
        # ...which imports the candidate-XML pre-restore seed from this sibling,
        # so the declared seed closure resolves it too (NF-2026-01366 follow-up).
        "worker_workspace_appcontainer_dotnet_restore.py",
        # ...and its AppContainer CMake build-output lane (NF-2026-02516).
        "worker_workspace_appcontainer_cmake.py",
        # ...and its candidate-tree prepare hook, imported lazily (NF-2026-02448).
        "workspace_prepare.py",
        # ...and its AppContainer C/C++ build environment (NF-2026-01337).
        "windows_build_env.py",
        # ...and the import-closure resolver, imported lazily by _resolve_local_python_imports.
        "python_import_closure.py",
        "closure_probe_scope.py",
        # ...and its selectors-based fd readiness wait, imported lazily (NF-2026-02687).
        "fd_readiness.py",
        # worker_workspace imports its required_outputs glob matcher (NF-2026-01834).
        "required_output_glob.py",
        # ...and its registered-toolchain resolver, which imports the read-root
        # path helpers from card_read_roots (release 0.12.78).
        "toolchain_registry.py",
        "card_read_roots.py",
        # ...and its container build lane (release 0.12.78).
        "build_lane.py",
        # ...and its host heavy-run slot gate plus that gate's core count (NF-2026-01904).
        "host_heavy_slots.py",
        "sdlc_phase_timeline.py",
        "parallelism.py",
        # ...and its live-seeded .gitignore hiding step (NF-2026-01889).
        "worker_workspace_ignore_seed.py",
        # ...and its native build-driver tree seed (NF-2026-02079).
        "worker_workspace_native_seed.py",
        # ...and its AIWorkHub extension repository-asset seed (NF-2026-01011).
        "worker_workspace_extension_seed.py",
        # ...and its validation argv build-dir/read_root rules (NF-2026-01017).
        "validation_argv_paths.py",
        # ...and its validation stall watchdog (NF-2026-02269).
        "validation_stall.py",
        # ...and its bubblewrap interpreter identity binds (NF-2026-02327).
        "validation_interpreter_binds.py",
        # NF-2026-02350: from_metadata's tree_baseline stand-in decoder and its size bound.
        "tree_baseline_projection.py",
        "request_metadata_limits.py",
        # ...and its quality-gate check input seed (NF-2026-01045).
        "worker_workspace_gate_seed.py",
        # ...and its worker MCP runtime/OpenCode config provisioning, re-exported
        # at module end (NF-2026-01137).
        "worker_runtime_provisioning.py",
        # validation_runner reads leading NAME=VALUE row assignments here (NF-2026-01108).
        "validation_row_env.py",
        # ...and its validation-authority half, split out for the line ratchet (NF-2026-02649).
        "worker_workspace_validation_authority.py",
        # worker_workspace imports it relatively, so the seed closure resolves it (NF-2026-02672).
        "validation_private_tmp.py",
    ):
        shutil.copyfile(source_package / name, destination_package / name)
    # write_bytes, not write_text: several tests compare a raw on-disk byte
    # hash of one of these fixture files against one computed from this exact
    # in-memory string, and Path.write_text translates '\n' to CRLF on
    # Windows, silently inflating what actually lands on disk.
    (repo / "probe_candidate_import.py").write_bytes(
        (
            "import os\n"
            "import sys\n"
            "from aiworkhub import _platform_process, platform_io, runtime_temp\n"
            "from aiworkhub import worker_workspace as w\n"
            "print(w.__file__)\n"
            "print(runtime_temp.__name__)\n"
            "print(platform_io.__name__)\n"
            "print(_platform_process.__name__)\n"
            "print(any(name in sys.modules for name in "
            "('runtime_temp', 'platform_io', '_platform_process')))\n"
            "print(w.NF376_CANDIDATE_SENTINEL)\n"
            "print(os.environ.get(w.PYTHON_CANDIDATE_AUTHORITY_ENV, ''))\n"
        ).encode("utf-8"),
    )
    (repo / "pyproject.toml").write_bytes(
        b"[tool.pytest.ini_options]\npythonpath = ['src']\n",
    )
    candidate_test = repo / "tests/test_new_candidate_module.py"
    candidate_test.parent.mkdir()
    candidate_test.write_bytes(
        (
            "from aiworkhub.new_candidate_module import VALUE\n\n"
            "def test_candidate_value():\n"
            "    assert VALUE == 'candidate-new-module'\n"
        ).encode("utf-8"),
    )
    assert (
        _git(
            repo,
            "add",
            "pyproject.toml",
            "src/aiworkhub",
            "tests/test_new_candidate_module.py",
            "probe_candidate_import.py",
        ).returncode
        == 0
    )
    assert _git(repo, "commit", "-qm", "validation worker package").returncode == 0


def _commit_declared_invariant_quality_fixture(repo: Path) -> None:
    subject = repo / "src" / "aiworkhub" / "quality_subject.py"
    subject.parent.mkdir(parents=True, exist_ok=True)
    subject.write_text("VALUE = 'quality-baseline'\n", encoding="utf-8")
    manifest = repo / ".aiworkhub" / "config" / "development_rules.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        json.dumps(
            {
                "single_definition_boundary": {
                    "baseline": [{"path": "src/aiworkhub/quality_subject.py"}]
                },
                "os_dependency_boundary": {"baseline": []},
            }
        ),
        encoding="utf-8",
    )
    invariant_test = repo / "tests" / "test_declared_invariants.py"
    invariant_test.parent.mkdir(exist_ok=True)
    invariant_test.write_text(
        "import json\n"
        "from pathlib import Path\n\n"
        "def test_declared_quality_inputs_are_present():\n"
        "    root = Path(__file__).parents[1]\n"
        "    manifest = json.loads((root / '.aiworkhub/config/development_rules.json').read_text())\n"
        "    for section in ('single_definition_boundary', 'os_dependency_boundary'):\n"
        "        for entry in manifest[section]['baseline']:\n"
        "            assert (root / entry['path']).is_file()\n",
        encoding="utf-8",
    )
    assert (
        _git(
            repo,
            "add",
            ".aiworkhub/config/development_rules.json",
            "src/aiworkhub/quality_subject.py",
            "tests/test_declared_invariants.py",
        ).returncode
        == 0
    )
    assert _git(repo, "commit", "-qm", "declared quality fixture").returncode == 0


@_REQUIRES_HOST_PREFIX_LSTAT
@pytest.mark.parametrize("allowed_writes", [[], ["out/result.txt"]])
def test_selected_declared_invariants_seed_exact_quality_support(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
    allowed_writes: list[str],
) -> None:
    _commit_validation_worker_package(repo)
    _commit_declared_invariant_quality_fixture(repo)
    monkeypatch.setattr(
        worker_workspace, "_trusted_validation_runtime_roots", lambda repo=None: ()
    )
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "declared-quality-worktrees"),
    )
    request_id = "declared-quality-" + ("write" if allowed_writes else "readonly")
    workspace = worker_workspace.create_workspace(
        repo,
        request_id,
        {
            "allowed_writes": allowed_writes,
            "validation": [
                "python3 -m pytest -q tests/test_declared_invariants.py"
            ],
        },
        "glm_vscode_lm",
    )
    try:
        assert (
            workspace.path / ".aiworkhub/config/development_rules.json"
        ).is_file()
        assert (workspace.path / "src/aiworkhub/quality_subject.py").is_file()
        result, = worker_workspace.run_validations(
            workspace,
            ["python3 -m pytest -q tests/test_declared_invariants.py"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )
        assert result["returncode"] == 0, result
        assert "1 passed" in result["stdout_head"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_missing_declared_quality_config_fails_before_worktree_launch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    invariant_test = repo / "tests" / "test_declared_invariants.py"
    invariant_test.parent.mkdir()
    invariant_test.write_text("def test_placeholder():\n    assert True\n", encoding="utf-8")
    assert _git(repo, "add", "tests/test_declared_invariants.py").returncode == 0
    assert _git(repo, "commit", "-qm", "declared invariant test").returncode == 0
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "missing-quality-worktrees"),
    )

    def git_launch_forbidden(*_args, **_kwargs):
        raise AssertionError("missing quality support must fail before Git launch")

    monkeypatch.setattr(worker_workspace, "_run", _allow_toplevel_probe(git_launch_forbidden))
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match=(
            "validation_worker_support_missing:"
            r"\.aiworkhub/config/development_rules\.json"
        ),
    ):
        worker_workspace.create_workspace(
            repo,
            "missing-declared-quality",
            {
                "allowed_writes": [],
                "validation": [
                    "python3 -m pytest -q tests/test_declared_invariants.py"
                ],
            },
            "glm_vscode_lm",
        )


def test_worker_workspace_binds_platform_helpers_after_runtime_temp_closure(
    tmp_path: Path,
) -> None:
    assert worker_workspace.atomic_replace is platform_io.atomic_replace
    assert worker_workspace.chmod_fd is platform_io.chmod_fd
    assert worker_workspace.chmod_path is platform_io.chmod_path
    assert (
        worker_workspace.posix_path_modes_supported
        is platform_io.posix_path_modes_supported
    )

    source_package = Path(worker_workspace.__file__).resolve().parent
    destination_package = tmp_path / "aiworkhub-direct"
    destination_package.mkdir()
    for name in (
        "_platform_process.py",
        "linux_kernel_abi.py",
        "platform_io.py",
        # NF-2026-02239: sandbox_cpu_budget is a relative sibling of worker_workspace.
        "sandbox_cpu_budget.py",
        "validation_runner.py",  # imported by sandbox_cpu_budget (NF-2026-02239)
        "runtime_temp.py",
        "validation_skip_audit.py",  # NF-2026-02307
        "validation_compiler_cache.py",  # NF-2026-02097
        # NF-2026-02672: script mode imports it through the aiworkhub package.
        "validation_private_tmp.py",
        "windows_file_structures.py",
        "worker_workspace.py",
    ):
        shutil.copyfile(source_package / name, destination_package / name)
    script = """
import importlib.util
import json
import sys
from pathlib import Path

path = Path('worker_workspace.py')
spec = importlib.util.spec_from_file_location('direct_worker_workspace', path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
facade = sys.modules['aiworkhub.platform_io']
print(json.dumps({
    'runtime_temp': module.runtime_temp.__name__,
    'facade': facade.__name__,
    'atomic_replace_identity': module.atomic_replace is facade.atomic_replace,
    'chmod_fd_identity': module.chmod_fd is facade.chmod_fd,
    'chmod_path_identity': module.chmod_path is facade.chmod_path,
    'modes_identity': (
        module.posix_path_modes_supported is facade.posix_path_modes_supported
    ),
    'top_level_duplicates': [
        name for name in ('runtime_temp', 'platform_io', '_platform_process')
        if name in sys.modules
    ],
}))
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=destination_package,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    assert json.loads(result.stdout) == {
        "runtime_temp": "aiworkhub.runtime_temp",
        "facade": "aiworkhub.platform_io",
        "atomic_replace_identity": True,
        "chmod_fd_identity": True,
        "chmod_path_identity": True,
        "modes_identity": True,
        "top_level_duplicates": [],
    }


def test_validation_workspace_seeds_exact_worker_package_support_and_imports_candidate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    _commit_validation_worker_package(repo)
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "validation-worktrees"),
    )
    workspace = worker_workspace.create_workspace(
        repo,
        "candidate-support",
        {
            "allowed_writes": ["src/aiworkhub/worker_workspace.py"],
            "read_first": [
                "src/aiworkhub/worker_workspace.py",
                "probe_candidate_import.py",
            ],
            "validation": ["PYTHONPATH=src python3 probe_candidate_import.py"],
        },
        "glm_vscode_lm",
    )
    try:
        for relative in worker_workspace._VALIDATION_WORKER_PACKAGE_SUPPORT:
            candidate = workspace.path / relative
            assert candidate.is_file()
            assert not candidate.is_symlink()
            assert hashlib.sha256(candidate.read_bytes()).digest() == hashlib.sha256(
                (repo / relative).read_bytes()
            ).digest()

        candidate_module = workspace.path / "src/aiworkhub/worker_workspace.py"
        with candidate_module.open("a", encoding="utf-8") as stream:
            stream.write("\nNF376_CANDIDATE_SENTINEL = 'candidate-worktree'\n")

        expected_authority = worker_workspace.python_candidate_authority(workspace)

        result, = worker_workspace.run_validations(
            workspace,
            ["PYTHONPATH=src python3 probe_candidate_import.py"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )

        assert result["returncode"] == 0
        assert str(candidate_module) in result["stdout_head"]
        assert "aiworkhub.runtime_temp" in result["stdout_head"]
        assert "aiworkhub.platform_io" in result["stdout_head"]
        assert "aiworkhub._platform_process" in result["stdout_head"]
        assert "False" in result["stdout_head"]
        assert "candidate-worktree" in result["stdout_head"]
        assert expected_authority["digest"] in result["stdout_head"]
        assert result["python_candidate_authority"] == {
            "schema_id": "aiworkhub.python_candidate_authority_ref.v1",
            "digest": expected_authority["digest"],
            "source_count": len(expected_authority["sources"]),
        }
        assert "sources" not in result["python_candidate_authority"]
        assert worker_workspace.python_candidate_authority(workspace) == expected_authority
        assert worker_workspace.changed_paths(workspace) == [
            "src/aiworkhub/worker_workspace.py"
        ]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_validation_records_carry_bounded_python_candidate_authority_reference(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "authority-reference")
    try:
        (workspace.path / "out").mkdir(exist_ok=True)
        for index in range(40):
            (workspace.path / "out" / f"candidate_{index:03d}.py").write_text(
                f"VALUE = {index}\n", encoding="utf-8"
            )
        authority = worker_workspace.python_candidate_authority(workspace)
        assert len(authority["sources"]) == 40
        assert len(json.dumps(authority, sort_keys=True)) > 512

        scratch = tmp_path / "authority-scratch"
        scratch.mkdir()
        monkeypatch.setattr(worker_workspace, "select_sandbox_backend", lambda: "landlock")
        monkeypatch.setattr(
            worker_workspace, "provision_validation_exec_scratch", lambda _workspace, **_: scratch
        )
        monkeypatch.setattr(
            worker_workspace, "cleanup_validation_exec_scratch", lambda _path: None
        )
        monkeypatch.setattr(
            worker_workspace,
            "sandbox_argv",
            lambda _workspace, _adapter, argv, **_kwargs: list(argv),
        )
        monkeypatch.setattr(worker_workspace, "sanitized_env", lambda *_args, **_kwargs: {})
        outcomes = iter(
            [
                subprocess.CompletedProcess([], 0, "ok", ""),
                subprocess.TimeoutExpired(["python3"], 1, output="late", stderr=""),
                OSError("launch refused"),
            ]
        )

        def _run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            outcome = next(outcomes)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        monkeypatch.setattr(worker_workspace.subprocess, "run", _run)
        commands = [
            "python3 -c 'raise SystemExit(0)'",
            "python3 -c 'raise SystemExit(1)'",
            "python3 -c 'raise SystemExit(2)'",
        ]
        with pytest.raises(worker_workspace.ValidationRunError) as caught:
            worker_workspace.run_validations(workspace, commands)

        rows = caught.value.results
        assert [row["command"] for row in rows] == commands
        assert rows[0]["returncode"] == 0
        assert rows[1]["timed_out"] is True
        # NF-2026-02096: the step after a timeout is reported, never launched.
        assert rows[2]["skipped_after_timeout"] is True
        assert rows[2]["skipped_reason"] == f"previous_command_timed_out:{commands[1]}"
        assert rows[2]["returncode"] is None and "launch_error" not in rows[2]
        assert isinstance(next(outcomes), OSError)
        expected_ref = {
            "schema_id": "aiworkhub.python_candidate_authority_ref.v1",
            "digest": authority["digest"],
            "source_count": 40,
        }
        for row in rows:
            record_authority = row["python_candidate_authority"]
            assert record_authority == expected_ref
            assert "sources" not in record_authority
            assert len(json.dumps(record_authority, sort_keys=True).encode("utf-8")) < 512
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_python_candidate_authority_ref_tolerates_mapping_without_sources() -> None:
    assert worker_workspace.python_candidate_authority_ref({"digest": ""}) == {
        "schema_id": "aiworkhub.python_candidate_authority_ref.v1",
        "digest": "",
        "source_count": 0,
    }


def test_validation_workspace_package_support_preserves_single_aiworkhub_module_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    _commit_validation_worker_package(repo)
    probe = repo / "probe_worker_package_identity.py"
    probe.write_text(
        "import sys\n"
        "from aiworkhub import _platform_process, platform_io, runtime_temp\n"
        "from aiworkhub import worker_workspace\n"
        "print(worker_workspace.__name__)\n"
        "print(runtime_temp.__name__)\n"
        "print(platform_io.__name__)\n"
        "print(_platform_process.__name__)\n"
        "print([name for name in ('runtime_temp', 'platform_io', "
        "'_platform_process') if name in sys.modules])\n",
        encoding="utf-8",
    )
    assert _git(repo, "add", "probe_worker_package_identity.py").returncode == 0
    assert _git(repo, "commit", "-qm", "worker package identity probe").returncode == 0
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "package-identity-worktrees"),
    )

    workspace = worker_workspace.create_workspace(
        repo,
        "package-identity",
        {
            "allowed_writes": ["src/aiworkhub/worker_workspace.py"],
            "read_first": [
                "src/aiworkhub/worker_workspace.py",
                "probe_worker_package_identity.py",
            ],
            "validation": ["PYTHONPATH=src python3 probe_worker_package_identity.py"],
        },
        "glm_vscode_lm",
    )
    try:
        result, = worker_workspace.run_validations(
            workspace,
            ["PYTHONPATH=src python3 probe_worker_package_identity.py"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )

        assert result["returncode"] == 0, result["stderr_tail"]
        assert "aiworkhub.worker_workspace" in result["stdout_head"]
        assert "aiworkhub.runtime_temp" in result["stdout_head"]
        assert "aiworkhub.platform_io" in result["stdout_head"]
        assert "aiworkhub._platform_process" in result["stdout_head"]
        assert "[]" in result["stdout_head"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_package_runtime_temp_loader_rejects_missing_private_support_without_top_level_fallback(
    tmp_path: Path,
) -> None:
    source_package = Path(worker_workspace.__file__).resolve().parent
    destination_package = tmp_path / "src" / "aiworkhub"
    destination_package.mkdir(parents=True)
    for name in (
        "__init__.py",
        "_version.py",
        "host_heavy_slots.py",
        "linux_kernel_abi.py",
        "closure_probe_scope.py",
        "platform_io.py",
        # NF-2026-02239: sandbox_cpu_budget is a relative sibling of worker_workspace.
        "sandbox_cpu_budget.py",
        "validation_runner.py",  # imported by sandbox_cpu_budget (NF-2026-02239)
        "validation_stall.py",  # worker_workspace's validation stall watchdog (NF-2026-02269)
        "runtime_temp.py",
        "validation_skip_audit.py",  # NF-2026-02307
        "validation_compiler_cache.py",  # NF-2026-02097
        "cachedir_tag.py",  # NF-2026-02631
        "validation_private_tmp.py",  # NF-2026-02672
        "worker_workspace.py",
    ):
        shutil.copyfile(source_package / name, destination_package / name)
    script = (
        "import sys\n"
        "try:\n"
        "    import aiworkhub.worker_workspace\n"
        "except ImportError as exc:\n"
        "    print(type(exc).__name__)\n"
        "    print(str(exc))\n"
        "    print([name for name in ('runtime_temp', 'platform_io', "
        "'_platform_process') if name in sys.modules])\n"
        "else:\n"
        "    raise SystemExit('import unexpectedly succeeded')\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(tmp_path / "src")},
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "ImportError" in result.stdout
    assert "aiworkhub._platform_process sibling unreadable" in result.stdout
    assert "No module named 'platform_io'" not in result.stdout + result.stderr
    assert "[]" in result.stdout


def test_direct_runtime_temp_loader_rejects_missing_private_support_without_top_level_duplicates(
    tmp_path: Path,
) -> None:
    source_package = Path(worker_workspace.__file__).resolve().parent
    destination_package = tmp_path / "aiworkhub-direct"
    destination_package.mkdir()
    # NF-2026-02239: worker_workspace imports sandbox_cpu_budget relatively, which
    # imports validation_runner, so the fixture must carry both siblings.
    for name in (
        "platform_io.py",
        "runtime_temp.py",
        "validation_skip_audit.py",  # NF-2026-02307
        "validation_compiler_cache.py",  # NF-2026-02097
        "sandbox_cpu_budget.py",  # NF-2026-02239
        "validation_runner.py",  # imported by sandbox_cpu_budget (NF-2026-02239)
        "worker_workspace.py",
    ):
        shutil.copyfile(source_package / name, destination_package / name)
    script = (
        "import importlib.util\n"
        "import sys\n"
        f"path = {str(destination_package / 'worker_workspace.py')!r}\n"
        "spec = importlib.util.spec_from_file_location('direct_worker_workspace', path)\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "try:\n"
        "    spec.loader.exec_module(module)\n"
        "except ImportError as exc:\n"
        "    print(type(exc).__name__)\n"
        "    print(str(exc))\n"
        "    print(str(exc.__cause__))\n"
        "    print([name for name in ('runtime_temp', 'platform_io', "
        "'_platform_process') if name in sys.modules])\n"
        "    print([name for name in ('aiworkhub.runtime_temp', "
        "'aiworkhub.platform_io', 'aiworkhub._platform_process') "
        "if name in sys.modules])\n"
        "else:\n"
        "    raise SystemExit('direct import unexpectedly succeeded')\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "ImportError" in result.stdout
    assert "aiworkhub.runtime_temp direct-script support closure failed" in result.stdout
    assert "aiworkhub._platform_process sibling unreadable" in result.stdout
    assert "No module named '_platform_process'" not in result.stdout + result.stderr
    assert "[]" in result.stdout


def test_python_validation_seeds_transitive_local_import_closure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    package = repo / "src/examplepkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "candidate.py").write_text(
        "from . import core\nVALUE = core.VALUE\n", encoding="utf-8"
    )
    (package / "core.py").write_text(
        "from .support import VALUE\n", encoding="utf-8"
    )
    (package / "support.py").write_text("VALUE = 'closure-ok'\n", encoding="utf-8")
    (package / "unused.py").write_text("VALUE = 'not-seeded'\n", encoding="utf-8")
    probe = repo / "probe.py"
    probe.write_text("from examplepkg.candidate import VALUE\nprint(VALUE)\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\npythonpath = ['src']\n", encoding="utf-8"
    )
    assert _git(repo, "add", "src/examplepkg", "probe.py", "pyproject.toml").returncode == 0
    assert _git(repo, "commit", "-qm", "python closure fixture").returncode == 0
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "python-closure-worktrees"),
    )

    workspace = worker_workspace.create_workspace(
        repo,
        "python-import-closure",
        {
            "allowed_writes": ["src/examplepkg/candidate.py"],
            "read_first": ["src/examplepkg/candidate.py", "probe.py"],
            "validation": ["PYTHONPATH=src python3 probe.py"],
        },
        "glm_vscode_lm",
    )
    try:
        assert (workspace.path / "src/examplepkg/core.py").is_file()
        assert (workspace.path / "src/examplepkg/support.py").is_file()
        assert not (workspace.path / "src/examplepkg/unused.py").exists()
        result, = worker_workspace.run_validations(
            workspace,
            ["PYTHONPATH=src python3 probe.py"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )
        assert result["returncode"] == 0
        assert "closure-ok" in result["stdout_head"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_python_validation_imports_new_sparse_candidate_module_without_pythonpath(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    _commit_validation_worker_package(repo)
    probe = repo / "probe_candidate_import.py"
    probe.write_text(
        "from aiworkhub.new_candidate_module import VALUE\nprint(VALUE)\n",
        encoding="utf-8",
    )
    assert _git(repo, "add", "probe_candidate_import.py").returncode == 0
    assert _git(repo, "commit", "-qm", "new module probe").returncode == 0
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "new-module-worktrees"),
    )
    workspace = worker_workspace.create_workspace(
        repo,
        "new-module-import",
        {
            "allowed_writes": ["src/aiworkhub/new_candidate_module.py"],
            "read_first": ["probe_candidate_import.py"],
            "validation": ["python3 probe_candidate_import.py"],
        },
        "glm_vscode_lm",
    )
    try:
        assert (workspace.path / "src/aiworkhub/__init__.py").is_file()
        (workspace.path / "src/aiworkhub/new_candidate_module.py").write_text(
            "VALUE = 'candidate-new-module'\n", encoding="utf-8"
        )
        result, = worker_workspace.run_validations(
            workspace,
            ["python3 probe_candidate_import.py"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )
        assert result["returncode"] == 0
        assert "candidate-new-module" in result["stdout_head"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@_REQUIRES_HOST_PREFIX_LSTAT
def test_pytest_validation_resolves_sparse_candidate_config_inside_worktree(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    _commit_validation_worker_package(repo)
    # This test owns sparse candidate/config resolution, not host toolchain
    # trust.  Keep it deterministic when a CI virtualenv resolves to a
    # world-writable hosted-toolcache interpreter; the no-root path still
    # exercises the canonical sys.executable module-validator fallback.
    monkeypatch.setattr(
        worker_workspace, "_trusted_validation_runtime_roots", lambda repo=None: ()
    )
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "pytest-candidate-worktrees"),
    )
    workspace = worker_workspace.create_workspace(
        repo,
        "pytest-candidate-import",
        {
            "allowed_writes": ["src/aiworkhub/new_candidate_module.py"],
            "read_first": ["tests/test_new_candidate_module.py"],
            "validation": [
                "python3 -m pytest -q tests/test_new_candidate_module.py"
            ],
        },
        "glm_vscode_lm",
    )
    try:
        assert (workspace.path / "pyproject.toml").is_file()
        (workspace.path / "src/aiworkhub/new_candidate_module.py").write_bytes(
            b"VALUE = 'candidate-new-module'\n"
        )

        result, = worker_workspace.run_validations(
            workspace,
            ["python3 -m pytest -q tests/test_new_candidate_module.py"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )

        assert result["returncode"] == 0
        assert "1 passed" in result["stdout_head"]
        authority = worker_workspace.python_candidate_authority(workspace)
        assert result["python_candidate_authority"] == {
            "schema_id": "aiworkhub.python_candidate_authority_ref.v1",
            "digest": authority["digest"],
            "source_count": 1,
        }
        assert "sources" not in result["python_candidate_authority"]
        assert authority["sources"] == [
            {
                "path": "src/aiworkhub/new_candidate_module.py",
                # Workspace provisioning creates a bounded empty placeholder
                # for an exact new allowed output, so the later candidate
                # bytes are mechanically a modification of that baseline.
                "state": "modified",
                "bytes_sha256": hashlib.sha256(
                    b"VALUE = 'candidate-new-module'\n"
                ).hexdigest(),
            }
        ]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_python_candidate_authority_tracks_added_modified_and_deleted_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    _commit_validation_worker_package(repo)
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "authority-worktrees"),
    )
    workspace = worker_workspace.create_workspace(
        repo,
        "candidate-authority",
        {
            "allowed_writes": ["src/aiworkhub/worker_workspace.py"],
            "read_first": ["src/aiworkhub/worker_workspace.py"],
            "validation": ["PYTHONPATH=src python3 probe_candidate_import.py"],
        },
        "glm_vscode_lm",
    )
    try:
        modified = workspace.path / "src/aiworkhub/worker_workspace.py"
        modified.write_bytes(modified.read_bytes() + b"\n# modified\n")
        added = workspace.path / "src/aiworkhub/added_authority.py"
        added.write_bytes(b"VALUE = 1\n")
        (workspace.path / "src/aiworkhub/runtime_temp.py").unlink()
        (workspace.path / "src/aiworkhub/ignored.txt").write_bytes(b"not python\n")

        authority = worker_workspace.python_candidate_authority(workspace)
        states = {
            row["path"]: row["state"] for row in authority["sources"]
        }

        assert states == {
            "src/aiworkhub/added_authority.py": "added",
            "src/aiworkhub/runtime_temp.py": "deleted",
            "src/aiworkhub/worker_workspace.py": "modified",
        }
        assert len(authority["digest"]) == 64
        assert set(authority["digest"]) <= set("0123456789abcdef")
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_python_candidate_authority_tracks_preapplied_inherited_rework(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "worktree"
    home = tmp_path / "home"
    candidate = worktree / "src/aiworkhub/new_retained.py"
    candidate.parent.mkdir(parents=True)
    home.mkdir()
    candidate.write_bytes(b"VALUE = 'retained'\n")
    candidate_hash = worker_workspace._hash_path(candidate)
    workspace = worker_workspace.WorkerWorkspace(
        request_id="retained-python-authority",
        repo=tmp_path,
        path=worktree,
        home=home,
        allowed_writes=("src/aiworkhub/new_retained.py",),
        parent_baseline={"src/aiworkhub/new_retained.py": None},
        workspace_baseline={"src/aiworkhub/new_retained.py": candidate_hash},
        tree_baseline={"src/aiworkhub/new_retained.py": candidate_hash},
        inherited_rework_paths=("src/aiworkhub/new_retained.py",),
    )

    authority = worker_workspace.python_candidate_authority(workspace)

    assert authority["sources"] == [
        {
            "path": "src/aiworkhub/new_retained.py",
            "state": "added",
            "bytes_sha256": hashlib.sha256(candidate.read_bytes()).hexdigest(),
        }
    ]
    assert len(authority["digest"]) == 64


def test_zero_validation_workspace_does_not_seed_worker_package_support(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    _commit_validation_worker_package(repo)
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "zero-validation-worktrees"),
    )
    workspace = worker_workspace.create_workspace(
        repo,
        "zero-validation-support",
        {
            "allowed_writes": ["src/aiworkhub/worker_workspace.py"],
            "read_first": ["src/aiworkhub/worker_workspace.py"],
            "validation": [],
        },
        "glm_vscode_lm",
    )
    try:
        assert (workspace.path / "src/aiworkhub/worker_workspace.py").is_file()
        assert not (workspace.path / "src/aiworkhub/__init__.py").exists()
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_npm_prefix_validation_seeds_immutable_support_and_runs_from_candidate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    npm = shutil.which("npm")
    if npm is None:
        pytest.skip("npm is not installed")
    # Unrelated-package guard: this package is neither named "aiworkhub" nor
    # hosted under the "vscode-extension" prefix, so its sparse worktree must
    # not receive any AIWorkHub-specific assets or repository roots.
    extension = repo / "web-extension"
    (extension / "test").mkdir(parents=True)
    (extension / "package.json").write_text(
        json.dumps(
            {
                "name": "candidate-validation-fixture",
                "version": "1.0.0",
                "scripts": {"test": "node test/candidate.test.js"},
            }
        ),
        encoding="utf-8",
    )
    (extension / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "candidate-validation-fixture",
                "version": "1.0.0",
                "lockfileVersion": 3,
                "requires": True,
                "packages": {
                    "": {
                        "name": "candidate-validation-fixture",
                        "version": "1.0.0",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (extension / "test" / "candidate.test.js").write_bytes(
        b"console.log('candidate-npm-support-ok');\n"
    )
    assert _git(repo, "add", "web-extension").returncode == 0
    assert _git(repo, "commit", "-qm", "npm validation support").returncode == 0
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "npm-validation-worktrees"),
    )
    workspace = worker_workspace.create_workspace(
        repo,
        "npm-validation-support",
        {
            "allowed_writes": ["out/result.txt"],
            "read_first": ["read/input.txt"],
            "validation": ["npm --prefix web-extension test"],
        },
        "glm_vscode_lm",
    )
    try:
        for relative in (
            "web-extension/package.json",
            "web-extension/package-lock.json",
            "web-extension/test/candidate.test.js",
        ):
            candidate = workspace.path / relative
            assert candidate.is_file()
            assert not candidate.is_symlink()
            assert hashlib.sha256(candidate.read_bytes()).digest() == hashlib.sha256(
                (repo / relative).read_bytes()
            ).digest()

        # Negative guard: an unrelated package must not pull any of the
        # AIWorkHub extension roots into its sparse validation worktree.
        assert not (workspace.path / "docs").exists()
        assert not (workspace.path / "src").exists()
        assert not (workspace.path / "README.md").exists()

        result, = worker_workspace.run_validations(
            workspace,
            ["npm --prefix web-extension test"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )
        assert result["returncode"] == 0
        assert "candidate-npm-support-ok" in result["stdout_head"]
        assert worker_workspace.changed_paths(workspace) == []
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)

    # AIWorkHub extension gate (NF-2026-00914): when the validated package is
    # named "aiworkhub" under the "vscode-extension" prefix, the committed
    # docs assets raster fixtures asserted by the extension static suite must
    # be materialized as immutable support in the sparse worker worktree.
    raster_fixtures = (
        "docs/assets/aiworkhub-block-diagram.png",
        "docs/assets/aiworkhub-source-graph-architecture.png",
        "docs/assets/demo/aiworkhub-task-review-loop.gif",
        "docs/assets/screenshots/aiworkhub-self-hosted-dashboard.png",
    )
    for relative in raster_fixtures:
        fixture = repo / relative
        fixture.parent.mkdir(parents=True, exist_ok=True)
        fixture.write_bytes(b"\x89PNG-raster-fixture\n" + relative.encode("utf-8"))
    # NF-2026-00024: byte-exact fixtures -- write_text would translate "\n"
    # to CRLF on Windows and the seeded worktree copy would then differ.
    (repo / "README.md").write_bytes(b"# AIWorkHub\n")
    scripts = repo / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "aiworkhub-app-server-mux").write_bytes(b"#!/bin/sh\n")
    (scripts / "aiworkhub-app-server-mux.cmd").write_bytes(b"@echo off\r\n")
    runtime_package = repo / "src" / "aiworkhub"
    runtime_package.mkdir(parents=True, exist_ok=True)
    (runtime_package / "__init__.py").write_text(
        '"""Stub package for extension runtime sibling seeding."""\n',
        encoding="utf-8",
    )
    vscode = repo / "vscode-extension"
    (vscode / "test").mkdir(parents=True)
    (vscode / "package.json").write_text(
        json.dumps(
            {
                "name": "aiworkhub",
                "version": "1.0.0",
                "scripts": {"test": "node test/extension.test.js"},
            }
        ),
        encoding="utf-8",
    )
    (vscode / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "aiworkhub",
                "version": "1.0.0",
                "lockfileVersion": 3,
                "requires": True,
                "packages": {"": {"name": "aiworkhub", "version": "1.0.0"}},
            }
        ),
        encoding="utf-8",
    )
    (vscode / "test" / "extension.test.js").write_bytes(
        b"console.log('aiworkhub-extension-npm-support-ok');\n"
    )
    assert (
        _git(
            repo, "add", "README.md", "scripts", "docs", "src", "vscode-extension"
        ).returncode
        == 0
    )
    assert (
        _git(repo, "commit", "-qm", "aiworkhub extension fixtures").returncode == 0
    )
    extension_workspace = worker_workspace.create_workspace(
        repo,
        "npm-validation-support-aiworkhub",
        {
            "allowed_writes": ["out/result.txt"],
            "read_first": ["read/input.txt"],
            "validation": ["npm --prefix vscode-extension test"],
        },
        "glm_vscode_lm",
    )
    try:
        for relative in (
            "README.md",
            "scripts/aiworkhub-app-server-mux",
            "scripts/aiworkhub-app-server-mux.cmd",
            "src/aiworkhub/__init__.py",
            "vscode-extension/package.json",
            "vscode-extension/package-lock.json",
            "vscode-extension/test/extension.test.js",
            *raster_fixtures,
        ):
            candidate = extension_workspace.path / relative
            assert candidate.is_file()
            assert not candidate.is_symlink()
            assert hashlib.sha256(candidate.read_bytes()).digest() == hashlib.sha256(
                (repo / relative).read_bytes()
            ).digest()

        extension_result, = worker_workspace.run_validations(
            extension_workspace,
            ["npm --prefix vscode-extension test"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )
        assert extension_result["returncode"] == 0
        assert "aiworkhub-extension-npm-support-ok" in extension_result["stdout_head"]
        assert worker_workspace.changed_paths(extension_workspace) == []
    finally:
        worker_workspace.cleanup_workspace(
            repo, extension_workspace.path, extension_workspace.home
        )


def test_node_test_rows_seed_aiworkhub_extension_repository_assets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    # NF-2026-01011: extension cards can only declare ``node --test`` rows, yet
    # the quality gate runs the whole AIWorkHub extension suite, whose static
    # checks assert repository-root assets.  Those must be seeded without any
    # ``npm --prefix`` row, and only for the AIWorkHub extension package.
    asset_rows = (
        "README.md",
        "scripts/aiworkhub-app-server-mux",
        "scripts/aiworkhub-app-server-mux.cmd",
        "docs/assets/aiworkhub-block-diagram.png",
        "docs/assets/aiworkhub-source-graph-architecture.png",
        "docs/assets/demo/aiworkhub-task-review-loop.gif",
        "docs/assets/screenshots/aiworkhub-self-hosted-dashboard.png",
    )
    for relative in asset_rows:
        fixture = repo / relative
        fixture.parent.mkdir(parents=True, exist_ok=True)
        fixture.write_bytes(b"\x89PNG-raster-fixture\r\n" + relative.encode("utf-8"))
    vscode = repo / "vscode-extension"
    (vscode / "test").mkdir(parents=True)
    package_json = vscode / "package.json"
    package_json.write_bytes(
        json.dumps({"name": "aiworkhub", "version": "1.0.0"}).encode("utf-8")
    )
    (vscode / "test" / "x.test.js").write_bytes(b"console.log('x-ok');\n")
    assert (
        _git(repo, "add", "README.md", "scripts", "docs", "vscode-extension").returncode
        == 0
    )
    assert _git(repo, "commit", "-qm", "aiworkhub extension assets").returncode == 0
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "node-test-extension-worktrees"),
    )
    card = {
        "allowed_writes": ["out/result.txt"],
        "read_first": ["read/input.txt"],
        "validation": ["node --test vscode-extension/test/x.test.js"],
    }
    workspace = worker_workspace.create_workspace(
        repo, "node-test-extension-assets", card, "glm_vscode_lm"
    )
    try:
        for relative in asset_rows:
            candidate = workspace.path / relative
            assert candidate.is_file(), relative
            assert not candidate.is_symlink()
            assert candidate.read_bytes() == (repo / relative).read_bytes()
        assert worker_workspace.changed_paths(workspace) == []
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)

    # Negative guard: a package with any other name receives nothing extra.
    package_json.write_bytes(
        json.dumps({"name": "other-extension", "version": "1.0.0"}).encode("utf-8")
    )
    assert _git(repo, "add", "vscode-extension/package.json").returncode == 0
    assert _git(repo, "commit", "-qm", "rename extension package").returncode == 0
    other = worker_workspace.create_workspace(
        repo, "node-test-other-extension", card, "glm_vscode_lm"
    )
    try:
        assert (other.path / "vscode-extension/test/x.test.js").is_file()
        assert not (other.path / "docs").exists()
        assert not (other.path / "scripts").exists()
        assert not (other.path / "README.md").exists()
    finally:
        worker_workspace.cleanup_workspace(repo, other.path, other.home)


def test_npm_prefix_validation_fails_closed_for_unbound_dependency_tree(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    extension = repo / "dependent-extension"
    extension.mkdir()
    (extension / "package.json").write_text(
        json.dumps({"name": "dependent", "version": "1.0.0"}), encoding="utf-8"
    )
    (extension / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "dependent",
                "version": "1.0.0",
                "lockfileVersion": 3,
                "packages": {
                    "": {"name": "dependent", "version": "1.0.0"},
                    "node_modules/example": {"version": "2.0.0"},
                },
            }
        ),
        encoding="utf-8",
    )
    assert _git(repo, "add", "dependent-extension").returncode == 0
    assert _git(repo, "commit", "-qm", "dependent validation fixture").returncode == 0
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "dependent-validation-worktrees"),
    )
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="validation_npm_dependency_tree_unbound:dependent-extension:1",
    ):
        worker_workspace.create_workspace(
            repo,
            "npm-dependency-unbound",
            {
                "allowed_writes": ["out/result.txt"],
                "read_first": ["read/input.txt"],
                "validation": ["npm --prefix dependent-extension test"],
            },
            "glm_vscode_lm",
        )


def test_js_validation_seeds_transitive_local_require_closure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    """GLM runtime-retention MODULE_NOT_FOUND reproduction (NF-2026-00448/458):
    a declared JS validation entrypoint's local ``require('./x')`` chain must
    be seeded transitively so the sparse worktree never fails with
    ``MODULE_NOT_FOUND`` for a sibling module the task card never declared."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    extension = repo / "vscode-extension"
    extension.mkdir()
    (extension / "extension.js").write_text(
        "const { retain } = require('./runtime-retention');\n"
        "console.log(retain());\n",
        encoding="utf-8",
    )
    (extension / "runtime-retention.js").write_text(
        "const { bridge } = require('./runtime-language-model-bridge');\n"
        "module.exports = { retain: () => bridge() };\n",
        encoding="utf-8",
    )
    (extension / "runtime-language-model-bridge.js").write_text(
        "const { boundary } = require('./runtime-provider-boundary');\n"
        "module.exports = { bridge: () => boundary() };\n",
        encoding="utf-8",
    )
    (extension / "runtime-provider-boundary.js").write_text(
        "module.exports = { boundary: () => 'runtime-retention-closure-ok' };\n",
        encoding="utf-8",
    )
    (extension / "unused.js").write_text(
        "module.exports = { unused: () => 'not-seeded' };\n", encoding="utf-8"
    )
    assert _git(repo, "add", "vscode-extension").returncode == 0
    assert _git(repo, "commit", "-qm", "js require closure fixture").returncode == 0
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "js-closure-worktrees"),
    )

    workspace = worker_workspace.create_workspace(
        repo,
        "js-require-closure",
        {
            "allowed_writes": ["vscode-extension/extension.js"],
            "read_first": ["vscode-extension/extension.js"],
            "validation": ["node vscode-extension/extension.js"],
        },
        "glm_vscode_lm",
    )
    try:
        assert (workspace.path / "vscode-extension/runtime-retention.js").is_file()
        assert (
            workspace.path / "vscode-extension/runtime-language-model-bridge.js"
        ).is_file()
        assert (
            workspace.path / "vscode-extension/runtime-provider-boundary.js"
        ).is_file()
        assert not (workspace.path / "vscode-extension/unused.js").exists()

        (result,) = worker_workspace.run_validations(
            workspace,
            ["node vscode-extension/extension.js"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )
        assert result["returncode"] == 0, result["stderr_tail"]
        assert "MODULE_NOT_FOUND" not in result["stderr_tail"]
        assert "runtime-retention-closure-ok" in result["stdout_tail"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_js_validation_seeds_relative_package_json_require(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    """Review finding (NF-2026-00448/458 rework): ``_resolve_one_local_js_require``
    matched only an exact ``.js`` suffix or ``<target>/index.js``, so an explicit
    ``require('../package.json')`` -- as used by canonical fixtures such as
    ``vscode-extension/test/stable-runtime-upgrade.test.js`` and
    ``multirepo-connecting.test.js`` -- was mangled into a nonexistent
    ``package.json.js`` and raised ``validation_js_require_unresolved`` during
    sparse workspace creation. Bounded Node-local resolution must seed the exact
    ``.json`` file the require names, while a sibling file no require ever
    reaches stays absent from the sparse worktree."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    extension = repo / "vscode-extension"
    extension.mkdir()
    (extension / "package.json").write_text(
        json.dumps({"name": "pkg-require-fixture", "version": "1.2.3"}),
        encoding="utf-8",
    )
    test_dir = extension / "test"
    test_dir.mkdir()
    (test_dir / "pkg-require.test.js").write_text(
        "const pkg = require('../package.json');\n"
        "console.log(pkg.version);\n",
        encoding="utf-8",
    )
    (test_dir / "unused-fixture.js").write_text(
        "module.exports = { unused: () => 'not-seeded' };\n", encoding="utf-8"
    )
    assert _git(repo, "add", "vscode-extension").returncode == 0
    assert (
        _git(repo, "commit", "-qm", "js relative package.json require fixture").returncode
        == 0
    )
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "js-package-json-worktrees"),
    )

    workspace = worker_workspace.create_workspace(
        repo,
        "js-require-package-json",
        {
            "allowed_writes": ["vscode-extension/test/pkg-require.test.js"],
            "read_first": ["vscode-extension/test/pkg-require.test.js"],
            "validation": ["node vscode-extension/test/pkg-require.test.js"],
        },
        "glm_vscode_lm",
    )
    try:
        assert (workspace.path / "vscode-extension/package.json").is_file()
        assert not (workspace.path / "vscode-extension/test/unused-fixture.js").exists()

        (result,) = worker_workspace.run_validations(
            workspace,
            ["node vscode-extension/test/pkg-require.test.js"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )
        assert result["returncode"] == 0, result["stderr_tail"]
        assert "1.2.3" in result["stdout_tail"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_git_subprocess_environment_is_noninteractive_and_closed_stdin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GIT_ASKPASS", "interactive-helper")
    monkeypatch.setenv("git_dir", str(tmp_path / "redirected"))
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "1")
    script = (
        "import os,sys;"
        "print(os.environ.get('GIT_ASKPASS'));"
        "print(os.environ.get('git_dir'));"
        "print(os.environ.get('GIT_OPTIONAL_LOCKS'));"
        "print(os.environ.get('GIT_TERMINAL_PROMPT'));"
        "print(len(sys.stdin.read()))"
    )
    result = worker_workspace._run(
        [sys.executable, "-c", script], cwd=tmp_path, phase="workspace_git"
    )
    assert result.stdout.splitlines() == ["None", "None", "0", "0", "0"]


def test_repository_head_oid_is_process_free_and_tracks_head(repo: Path) -> None:
    first = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert worker_workspace._repository_head_oid(repo) == first
    assert _git(repo, "pack-refs", "--all").returncode == 0
    assert worker_workspace._repository_head_oid(repo) == first
    assert _git(repo, "commit", "--allow-empty", "-qm", "next head").returncode == 0
    second = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert second != first
    assert worker_workspace._repository_head_oid(repo) == second


def test_preflight_cache_is_head_bound_and_failures_are_not_cached(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    calls: list[str] = []

    def fake_workspace(repo_path, request_id, _card, _adapter_id):
        calls.append(request_id)
        root = tmp_path / request_id
        path = root / "worktree"
        home = root / "home"
        path.mkdir(parents=True)
        home.mkdir()
        return worker_workspace.WorkerWorkspace(
            request_id=request_id,
            repo=Path(repo_path),
            path=path,
            home=home,
            allowed_writes=(),
            parent_baseline={},
            workspace_baseline={},
            tree_baseline={},
            base_oid="a" * 40,
        )

    monkeypatch.setattr(worker_workspace, "create_workspace", fake_workspace)
    monkeypatch.setattr(
        worker_workspace, "enforce_scope", lambda _workspace, **_kwargs: []
    )
    monkeypatch.setattr(
        worker_workspace, "cleanup_workspace", lambda *_args, **_kwargs: None
    )
    worker_workspace._FINALIZATION_PROBE_CACHE.clear()
    first = worker_workspace.finalization_preflight_probe(repo, "validation")
    second = worker_workspace.finalization_preflight_probe(repo, "validation")
    assert first["ok"] is True and first["cache_hit"] is False
    assert second["ok"] is True and second["cache_hit"] is True
    assert len(calls) == 1

    assert _git(repo, "commit", "--allow-empty", "-qm", "invalidate probe").returncode == 0
    third = worker_workspace.finalization_preflight_probe(repo, "validation")
    assert third["ok"] is True and third["cache_hit"] is False
    assert len(calls) == 2

    def fail_workspace(*_args, **_kwargs):
        calls.append("failure")
        raise worker_workspace.WorkspaceError("synthetic_provision_failure")

    monkeypatch.setattr(worker_workspace, "create_workspace", fail_workspace)
    worker_workspace._FINALIZATION_PROBE_CACHE.clear()
    failed_one = worker_workspace.finalization_preflight_probe(repo, "validation")
    failed_two = worker_workspace.finalization_preflight_probe(repo, "validation")
    assert failed_one["ok"] is False and failed_one["cache_hit"] is False
    assert failed_two["ok"] is False and failed_two["cache_hit"] is False
    assert calls[-2:] == ["failure", "failure"]


def test_nonblocking_preflight_coalesces_and_publishes_success(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
) -> None:
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    calls = 0

    def fake_probe(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        started.set()
        assert release.wait(2.0)
        finished.set()
        return {
            "ok": True,
            "status": "ready",
            "reason": "",
            "phase": "preflight_finalization",
            "cache_hit": False,
        }

    monkeypatch.setattr(worker_workspace, "finalization_preflight_probe", fake_probe)
    worker_workspace._FINALIZATION_PROBE_CACHE.clear()
    worker_workspace._FINALIZATION_PROBE_FAILURES.clear()
    worker_workspace._FINALIZATION_PROBE_ACTIVE.clear()

    before = time.monotonic()
    first = worker_workspace.finalization_preflight_probe_nonblocking(repo, "validation")
    assert time.monotonic() - before < 0.5
    assert first["status"] == "probing"
    assert first["reason"] == "worker_finalization_probe_started"
    assert started.wait(1.0)

    second = worker_workspace.finalization_preflight_probe_nonblocking(repo, "validation")
    assert second["status"] == "probing"
    assert second["reason"] == "worker_finalization_probe_running"
    assert calls == 1

    release.set()
    assert finished.wait(1.0)
    deadline = time.monotonic() + 1.0
    while worker_workspace._FINALIZATION_PROBE_ACTIVE and time.monotonic() < deadline:
        time.sleep(0.01)
    third = worker_workspace.finalization_preflight_probe_nonblocking(repo, "validation")
    assert third["ok"] is True
    assert third["status"] == "ready"
    assert third["cache_hit"] is True
    assert calls == 1


def test_nonblocking_preflight_caches_failure_for_bounded_cooldown(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
) -> None:
    finished = threading.Event()
    calls = 0

    def fake_probe(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        finished.set()
        return {
            "ok": False,
            "status": "blocked",
            "reason": "synthetic_probe_failure",
            "phase": "preflight_finalization",
            "cache_hit": False,
        }

    monkeypatch.setattr(worker_workspace, "finalization_preflight_probe", fake_probe)
    worker_workspace._FINALIZATION_PROBE_CACHE.clear()
    worker_workspace._FINALIZATION_PROBE_FAILURES.clear()
    worker_workspace._FINALIZATION_PROBE_ACTIVE.clear()

    first = worker_workspace.finalization_preflight_probe_nonblocking(repo, "validation")
    assert first["status"] == "probing"
    assert finished.wait(1.0)
    deadline = time.monotonic() + 1.0
    while worker_workspace._FINALIZATION_PROBE_ACTIVE and time.monotonic() < deadline:
        time.sleep(0.01)

    failed = worker_workspace.finalization_preflight_probe_nonblocking(
        repo, "validation", failure_cache_seconds=30.0
    )
    assert failed["ok"] is False
    assert failed["status"] == "blocked"
    assert failed["reason"] == "synthetic_probe_failure"
    assert failed["cache_hit"] is True
    assert calls == 1

    retry = worker_workspace.finalization_preflight_probe_nonblocking(
        repo, "validation", failure_cache_seconds=0.0
    )
    assert retry["status"] == "probing"
    deadline = time.monotonic() + 1.0
    while worker_workspace._FINALIZATION_PROBE_ACTIVE and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls == 2


def test_default_workspace_root_is_platform_safe_runtime_boundary(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
) -> None:
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)

    assert worker_workspace.configured_runtime_root(repo) == (
        repo / ".aiworkhub" / "runtime"
    ).resolve()
    # NF-2026-01027: every OS, Windows included (the AppContainer sandbox root).
    assert worker_workspace.configured_worktree_root(repo) == (
        repo / ".aiworkhub" / "runtime" / "worktrees"
    ).resolve()


def test_workspace_uses_configured_platform_safe_runtime_root(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
) -> None:
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)

    root = worker_workspace.configured_worktree_root(repo)
    workspace = worker_workspace.create_workspace(
        repo,
        "repo-local-runtime",
        {"allowed_writes": ["out/result.txt"]},
        "validation",
    )
    try:
        assert workspace.path == (
            root / "repo-local-runtime" / "worktree"
        ).resolve()
        assert repo.resolve() in workspace.path.parents
        assert worker_workspace.enforce_scope(workspace) == []
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_default_worktree_root_separates_repository_namespaces(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    sibling = tmp_path / "sibling-repo"
    sibling.mkdir()

    mine = worker_workspace.configured_worktree_root(repo)
    theirs = worker_workspace.configured_worktree_root(sibling)

    assert mine != theirs
    assert mine not in theirs.parents
    assert theirs not in mine.parents
    assert worker_workspace.configured_worktree_root(repo / "read" / "..") == mine
    assert worker_workspace.configured_worktree_root(repo) == mine

    assert mine == (repo / ".aiworkhub" / "runtime" / "worktrees").resolve()
    assert theirs == (sibling / ".aiworkhub" / "runtime" / "worktrees").resolve()


def test_explicit_roots_outrank_the_namespaced_worktree_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    default_root = worker_workspace.configured_worktree_root(repo)
    runtime_root = tmp_path / "explicit-runtime"
    runtime_root.mkdir()
    worktree_root = tmp_path / "explicit-worktrees"
    worktree_root.mkdir()

    monkeypatch.setenv(worker_workspace.RUNTIME_ROOT_ENV, str(runtime_root))
    assert worker_workspace.configured_runtime_root(repo) == runtime_root.resolve()
    assert (
        worker_workspace.configured_worktree_root(repo)
        == (runtime_root / "worktrees").resolve()
    )

    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(worktree_root))
    assert worker_workspace.configured_worktree_root(repo) == worktree_root.resolve()
    assert worker_workspace.configured_runtime_root(repo) == runtime_root.resolve()

    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    assert worker_workspace.configured_worktree_root(repo) == worktree_root.resolve()
    assert worktree_root.resolve() != default_root


def test_workspace_rejects_noncanonical_root_inside_parent_repo(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
) -> None:
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV, str(repo / "unsafe-worktrees")
    )

    with pytest.raises(
        worker_workspace.WorkspaceError, match="worktree_root_inside_parent_repo"
    ):
        worker_workspace.create_workspace(
            repo,
            "unsafe-repo-root",
            {"allowed_writes": ["out/result.txt"]},
            "validation",
        )


def test_workspace_is_detached_and_seeded_parent_changes_are_not_worker_changes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    (repo / "read" / "input.txt").write_text("parent-dirty-input\n", encoding="utf-8")
    (repo / "out" / "result.txt").write_text("parent-dirty-result\n", encoding="utf-8")
    workspace = _workspace(monkeypatch, tmp_path, repo, "seeded")
    try:
        assert workspace.path != repo
        assert repo not in workspace.path.parents
        assert _git(workspace.path, "symbolic-ref", "-q", "HEAD").returncode != 0
        assert worker_workspace.enforce_scope(workspace) == []

        (workspace.path / "read" / "input.txt").write_text("worker-outside\n", encoding="utf-8")
        with pytest.raises(worker_workspace.WorkspaceError, match="scope_violation"):
            worker_workspace.enforce_scope(workspace)
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_workspace_creation_uses_bounded_metadata_not_post_create_git_probes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees")
    )
    real_run = worker_workspace._run
    calls: list[tuple[str, ...]] = []

    def guarded_run(argv, **kwargs):
        calls.append(tuple(argv))
        if len(calls) == 1 and list(argv) == _TOPLEVEL_PROBE:
            return real_run(argv, **kwargs)  # pre-create guard (NF-2026-02428)
        if len(argv) > 1 and argv[1] in {"symbolic-ref", "rev-parse"}:
            raise AssertionError(f"post-create Git probe forbidden: {argv}")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(worker_workspace, "_run", guarded_run)
    workspace = worker_workspace.create_workspace(
        repo,
        "metadata-only-probe",
        {"allowed_writes": ["out/result.txt"]},
        "validation",
    )
    try:
        assert len(workspace.base_oid or "") in {40, 64}
        assert [call[1] for call in calls if len(call) > 1] == [
            "rev-parse",
            "worktree",
            "sparse-checkout",
            "sparse-checkout",
            "read-tree",
            "ls-files",
            "hash-object",
            "update-index",
            # NF-2026-01997: the one bounded dirty-at-seed ``git status`` per
            # argv chunk is the intended contract, not a post-create probe.
            "--no-optional-locks",
        ]
        assert "--no-checkout" in calls[1]
        assert not (workspace.path / "parent-secret.txt").exists()
        assert (workspace.path / "out" / "result.txt").is_file()
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_sparse_workspace_detects_modified_added_deleted_and_renamed_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "worktrees"),
    )
    cases = (
        ("modified", lambda root: (root / "out/result.txt").write_bytes(b"changed\n"), ["out/result.txt"]),
        ("added", lambda root: (root / "out/new.txt").write_bytes(b"new\n"), ["out/new.txt"]),
        ("deleted", lambda root: (root / "out/result.txt").unlink(), ["out/result.txt"]),
        (
            "renamed",
            lambda root: (root / "out/result.txt").replace(root / "out/renamed.txt"),
            ["out/renamed.txt", "out/result.txt"],
        ),
    )
    for request_id, mutate, expected in cases:
        workspace = worker_workspace.create_workspace(
            repo,
            request_id,
            {
                "allowed_writes": [
                    "out/result.txt",
                    "out/new.txt",
                    "out/renamed.txt",
                ],
                "read_first": ["read/input.txt"],
            },
            "validation",
        )
        try:
            assert not (workspace.path / "parent-secret.txt").exists()
            mutate(workspace.path)
            assert worker_workspace.enforce_scope(workspace) == expected
        finally:
            worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_cleanup_recovers_after_exact_worktree_remove_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "cleanup-timeout")
    real_run = worker_workspace._run

    def timeout_remove(argv, **kwargs):
        if argv[:4] == ["git", "worktree", "remove", "--force"]:
            raise worker_workspace.GitCommandTimeout(
                phase="workspace_cleanup",
                argv=argv,
                cwd=Path(kwargs["cwd"]),
                timeout=float(kwargs["timeout"]),
                pid=4242,
                tree_terminated=True,
            )
        return real_run(argv, **kwargs)

    monkeypatch.setattr(worker_workspace, "_run", timeout_remove)
    worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)
    assert not workspace.path.parent.exists()
    assert str(workspace.path) not in _git(repo, "worktree", "list", "--porcelain").stdout


def test_preflight_cleanup_timeout_reports_the_actual_cleanup_command(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    root = tmp_path / "synthetic-preflight"
    path = root / "worktree"
    home = root / "home"
    path.mkdir(parents=True)
    home.mkdir()
    workspace = worker_workspace.WorkerWorkspace(
        request_id="preflight-synthetic",
        repo=repo,
        path=path,
        home=home,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
        tree_baseline={},
        provisioning_timings_ms={"worktree_create": 1.0},
        base_oid="a" * 40,
    )
    monkeypatch.setattr(worker_workspace, "create_workspace", lambda *_args, **_kwargs: workspace)
    monkeypatch.setattr(worker_workspace, "enforce_scope", lambda *_args, **_kwargs: [])

    def fail_cleanup(*_args, **_kwargs):
        raise worker_workspace.GitCommandTimeout(
            phase="workspace_cleanup",
            argv=["git", "worktree", "remove", "--force", str(path)],
            cwd=repo,
            timeout=5.0,
            pid=4242,
            tree_terminated=True,
        )

    monkeypatch.setattr(worker_workspace, "cleanup_workspace", fail_cleanup)
    result = worker_workspace.finalization_preflight_probe(
        repo,
        "synthetic-cleanup-timeout",
        cache_seconds=0,
    )
    assert result["ok"] is False
    assert result["phase"] == "workspace_cleanup"
    assert result["command"] == f"git worktree remove --force {path}"
    assert "workspace_cleanup_git_timeout" in result["reason"]


def test_isolated_worktree_metadata_rejects_symbolic_head(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees")
    )
    workspace = worker_workspace.create_workspace(
        repo,
        "symbolic-head-rejection",
        {"allowed_writes": ["out/result.txt"]},
        "validation",
    )
    try:
        admin_dir = worker_workspace._gitdir_pointer(
            workspace.path / ".git", label="test_worktree_marker"
        )
        (admin_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="worktree_is_not_detached_and_isolated",
        ):
            worker_workspace._isolated_worktree_base_oid(repo, workspace.path)
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_rework_workspace_materializes_hash_pinned_predecessor_baseline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    predecessor = worker_workspace.create_workspace(
        repo,
        "predecessor",
        {"allowed_writes": ["out/result.txt"]},
        "validation",
    )
    successor = None
    try:
        candidate = predecessor.path / "out" / "result.txt"
        candidate.write_bytes(b"reviewed candidate\n")
        candidate_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()
        successor = worker_workspace.create_workspace(
            repo,
            "successor",
            {
                "allowed_writes": ["out/result.txt"],
                "rework_predecessor": {
                    "schema_id": "aiworkhub.rework_predecessor.v1",
                    "request_id": "predecessor",
                    "workspace": predecessor.as_metadata(),
                    "changed_path_hashes": {"out/result.txt": candidate_hash},
                },
            },
            "validation",
        )
        successor_output = successor.path / "out" / "result.txt"
        assert successor_output.read_text(encoding="utf-8") == "reviewed candidate\n"
        assert successor.workspace_baseline["out/result.txt"].endswith(candidate_hash)
        assert successor.inherited_rework_paths == ("out/result.txt",)
        assert worker_workspace.enforce_scope(successor) == ["out/result.txt"]

        records = worker_workspace.validate_required_outputs(
            successor, ["out/result.txt"]
        )
        assert records[0]["unchanged_allowed"] is False
        assert worker_workspace.promote(successor, ["out/result.txt"]) == [
            "out/result.txt"
        ]
        assert (repo / "out" / "result.txt").read_text(encoding="utf-8") == (
            "reviewed candidate\n"
        )

        successor_output.write_bytes(b"reworked candidate\n")
        assert worker_workspace.enforce_scope(successor) == ["out/result.txt"]
    finally:
        if successor is not None:
            worker_workspace.cleanup_workspace(repo, successor.path, successor.home)
        worker_workspace.cleanup_workspace(repo, predecessor.path, predecessor.home)


        worker_workspace.cleanup_workspace(repo, predecessor.path, predecessor.home)


_REBASE_LINES = tuple(f"line-{index}\n" for index in range(1, 9))


def _rebase_bytes(**replaced: str) -> bytes:
    lines = list(_REBASE_LINES)
    for key, value in replaced.items():
        lines[int(key.removeprefix("line")) - 1] = value
    return "".join(lines).encode("utf-8")


def _commit_rebase_result(
    repo: Path, content: bytes, message: str, mode: str = "100644"
) -> None:
    if mode == "100644":
        (repo / "out" / "result.txt").write_bytes(content)
        assert _git(repo, "add", "out/result.txt").returncode == 0
    else:  # Plumbing commits a symlink/gitlink without needing symlink privilege.
        (blob_source := repo.parent / "rebase-blob").write_bytes(content)
        oid = _git(repo, "hash-object", "-w", str(blob_source)).stdout.strip()
        cacheinfo = f"{mode},{oid},out/result.txt"
        assert _git(repo, "update-index", "--cacheinfo", cacheinfo).returncode == 0
    assert _git(repo, "commit", "-q", "-m", message).returncode == 0


def _seed_rebased_rework(
    repo: Path,
    tmp_path: Path,
    candidate: bytes,
    canonical: bytes | None,
    *,
    sealed: bool,
    base_oid: str | None = None,
    canonical_mode: str = "100644",
    artifact_dir: Path | None = None,
    rework_sink: dict[str, object] | None = None,
) -> worker_workspace.WorkerWorkspace:
    """Seed a successor from a predecessor made before an optional canonical commit.

    ``artifact_dir`` overrides where a sealed delta is written, and
    ``rework_sink`` receives the successor card's ``rework_predecessor``.
    """
    _commit_rebase_result(repo, _rebase_bytes(), "rebase base")
    predecessor = worker_workspace.create_workspace(
        repo, "rebase-predecessor", {"allowed_writes": ["out/result.txt"]}, "validation"
    )
    (predecessor.path / "out" / "result.txt").write_bytes(candidate)
    metadata = predecessor.as_metadata()
    if base_oid is not None:
        metadata["base_oid"] = base_oid
    rework: dict[str, object] = {
        "schema_id": "aiworkhub.rework_predecessor.v1",
        "request_id": "rebase-predecessor",
        "task_id": "task-1",
        "claim_epoch": 1,
        "workspace": metadata,
        "changed_path_hashes": {"out/result.txt": hashlib.sha256(candidate).hexdigest()},
    }
    if sealed:
        rework["delta_artifact"] = worker_workspace.seal_rework_delta_artifact(
            repo,
            "task-1",
            "rebase-predecessor",
            1,
            [("out/result.txt", candidate)],
            artifact_dir or tmp_path / "artifacts",
        )
        worker_workspace.cleanup_workspace(repo, predecessor.path, predecessor.home)
    if rework_sink is not None:
        rework_sink.update(rework)
    try:
        if canonical is not None:
            _commit_rebase_result(repo, canonical, "canonical drift", canonical_mode)
        return worker_workspace.create_workspace(
            repo,
            "rebase-successor",
            {"allowed_writes": ["out/result.txt"], "rework_predecessor": rework},
            "validation",
        )
    finally:
        if not sealed:
            worker_workspace.cleanup_workspace(repo, predecessor.path, predecessor.home)


@pytest.mark.parametrize("sealed", [False, True], ids=["retained", "delta_artifact"])
def test_rework_overlay_same_base_is_whole_file_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path, sealed: bool
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    candidate = _rebase_bytes(line1="predecessor-1\n")
    successor = _seed_rebased_rework(repo, tmp_path, candidate, None, sealed=sealed)
    try:
        assert (successor.path / "out" / "result.txt").read_bytes() == candidate
        assert successor.inherited_rework_paths == ("out/result.txt",)
    finally:
        worker_workspace.cleanup_workspace(repo, successor.path, successor.home)


@pytest.mark.parametrize("sealed", [False, True], ids=["retained", "delta_artifact"])
def test_rework_overlay_merges_predecessor_delta_onto_newer_base(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path, sealed: bool
) -> None:
    """NF-2026-01113: a newer canonical hunk survives the rework overlay."""
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    # LF checkout even on hosts with a global core.autocrlf=true.
    assert _git(repo, "config", "core.autocrlf", "false").returncode == 0
    candidate = _rebase_bytes(line1="predecessor-1\n")
    canonical = _rebase_bytes(line8="canonical-8\n")
    successor = _seed_rebased_rework(repo, tmp_path, candidate, canonical, sealed=sealed)
    try:
        assert (successor.path / "out" / "result.txt").read_bytes() == _rebase_bytes(
            line1="predecessor-1\n", line8="canonical-8\n"
        )
        assert successor.inherited_rework_paths == ("out/result.txt",)
    finally:
        worker_workspace.cleanup_workspace(repo, successor.path, successor.home)


@pytest.mark.parametrize("sealed", [False, True], ids=["retained", "delta_artifact"])
def test_rework_overlay_overlapping_base_drift_provisions_canonical_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path, sealed: bool
) -> None:
    """NF-2026-02165: an overlapping regular-file edit no longer blocks relaunch."""
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    # LF checkout even on hosts with a global core.autocrlf=true.
    assert _git(repo, "config", "core.autocrlf", "false").returncode == 0
    candidate = _rebase_bytes(line1="predecessor-1\n")
    canonical = _rebase_bytes(line1="canonical-1\n")
    successor = _seed_rebased_rework(repo, tmp_path, candidate, canonical, sealed=sealed)
    try:
        assert (successor.path / "out" / "result.txt").read_bytes() == canonical
    finally:
        worker_workspace.cleanup_workspace(repo, successor.path, successor.home)
    assert (repo / "out" / "result.txt").read_bytes() == canonical
    leftovers = [
        path
        for path in (tmp_path / "worktrees").rglob("*")
        if path.is_file() and b"<<<<<<<" in path.read_bytes()
    ]
    assert leftovers == []


@pytest.mark.parametrize("eol", ["autocrlf", "attributes"])
@pytest.mark.parametrize("sealed", [False, True], ids=["retained", "delta_artifact"])
def test_rework_overlay_merges_in_checkout_form_under_crlf_attributes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path, sealed: bool, eol: str
) -> None:
    """LF-written predecessor bytes merge in repository form under CRLF checkouts."""
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    if eol == "autocrlf":
        assert _git(repo, "config", "core.autocrlf", "true").returncode == 0
    else:
        (repo / ".gitattributes").write_bytes(b"* text=auto eol=crlf\n")
        assert _git(repo, "add", ".gitattributes").returncode == 0
        assert _git(repo, "commit", "-q", "-m", "crlf checkout").returncode == 0
    candidate = _rebase_bytes(line1="predecessor-1\n")
    canonical = _rebase_bytes(line8="canonical-8\n")
    successor = _seed_rebased_rework(repo, tmp_path, candidate, canonical, sealed=sealed)
    try:
        merged = _rebase_bytes(line1="predecessor-1\n", line8="canonical-8\n")
        # NF-2026-02602: canonical's on-disk style (LF here) beats core.autocrlf;
        # an eol=crlf attribute still renders CRLF.
        expected = merged if eol == "autocrlf" else merged.replace(b"\n", b"\r\n")
        assert (successor.path / "out" / "result.txt").read_bytes() == expected
        assert successor.inherited_rework_paths == ("out/result.txt",)
    finally:
        worker_workspace.cleanup_workspace(repo, successor.path, successor.home)


@pytest.mark.parametrize("bad_base", ["--output={target}", "HEAD~1"])
def test_rework_overlay_rejects_non_oid_predecessor_base(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path, bad_base: str
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    target = tmp_path / "x"
    written: list[str] = []
    monkeypatch.setattr(
        worker_workspace,
        "_write_rework_path",
        lambda destination, relative, content, **_: written.append(relative),
    )
    candidate = _rebase_bytes(line1="predecessor-1\n")
    canonical = _rebase_bytes(line8="canonical-8\n")
    with pytest.raises(worker_workspace.WorkspaceError, match="^rework_base_invalid$"):
        _seed_rebased_rework(
            repo,
            tmp_path,
            candidate,
            canonical,
            sealed=False,
            base_oid=bad_base.format(target=target),
        )
    assert written == []
    assert not target.exists()
    assert (repo / "out" / "result.txt").read_bytes() == canonical
    worktrees = tmp_path / "worktrees"
    seeded = [
        path
        for path in (worktrees.rglob("result.txt") if worktrees.exists() else ())
        if path.is_file() and path.read_bytes() == candidate
    ]
    assert seeded == []


def test_rework_overlay_unknown_predecessor_base_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    """An empty predecessor base_oid is unknown drift, never a whole-file copy."""
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    written: list[str] = []
    monkeypatch.setattr(
        worker_workspace,
        "_write_rework_path",
        lambda destination, relative, content, **_: written.append(relative),
    )
    candidate = _rebase_bytes(line1="predecessor-1\n")
    with pytest.raises(worker_workspace.WorkspaceError, match="^rework_base_unknown$"):
        _seed_rebased_rework(repo, tmp_path, candidate, None, sealed=False, base_oid="")
    assert written == []
    worktrees = tmp_path / "worktrees"
    seeded = [
        path
        for path in (worktrees.rglob("result.txt") if worktrees.exists() else ())
        if path.is_file() and path.read_bytes() == candidate
    ]
    assert seeded == []


@pytest.mark.parametrize("sealed", [False, True], ids=["retained", "delta_artifact"])
def test_rework_overlay_symlink_base_drift_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path, sealed: bool
) -> None:
    """S0 turning a planned path into a symlink is drift, never a text merge."""
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    # Check out 120000 blobs as plain files: no symlink privilege needed (WinError 1314).
    assert _git(repo, "config", "core.symlinks", "false").returncode == 0
    written: list[str] = []
    monkeypatch.setattr(
        worker_workspace,
        "_write_rework_path",
        lambda destination, relative, content, **_: written.append(relative),
    )
    candidate = _rebase_bytes(line1="predecessor-1\n")
    with pytest.raises(
        worker_workspace.WorkspaceError, match="^rework_base_drift:out/result.txt$"
    ):
        _seed_rebased_rework(
            repo, tmp_path, candidate, b"line-1\n", sealed=sealed, canonical_mode="120000"
        )
    assert written == []
    assert _git(repo, "ls-tree", "HEAD", "out/result.txt").stdout.startswith("120000 ")


def test_rework_overlay_blob_read_failure_raises_instead_of_deleting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    """Only a path absent from the tree reads as None; other git failures raise."""
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    # The rebase now lives in promotion_merge, so that module holds the ``_run``
    # the injection has to replace (NF-2026-01431).
    real_run = promotion_merge._run

    def failing_cat_file(argv: list[str], *args: object, **kwargs: object) -> object:
        if kwargs.get("phase") == "rework_base_drift" and "cat-file" in argv:
            return subprocess.CompletedProcess(argv, 128, b"", b"fatal: injected")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(promotion_merge, "_run", failing_cat_file)
    written: list[str] = []
    monkeypatch.setattr(
        worker_workspace,
        "_write_rework_path",
        lambda destination, relative, content, **_: written.append(relative),
    )
    canonical = _rebase_bytes(line8="canonical-8\n")
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="^rework_base_drift_blob_failed:out/result.txt$",
    ):
        _seed_rebased_rework(
            repo, tmp_path, _rebase_bytes(line1="predecessor-1\n"), canonical, sealed=True
        )
    assert written == []
    assert (repo / "out" / "result.txt").read_bytes() == canonical


# NF-2026-01431: the predecessor was provisioned over promoted-but-uncommitted
# canonical bytes, so its hunk and the worker's adjacent one are not both new.
_REBASE_SPLICE_AT = 4
_SEEDED_HUNK = ("canonical-a\n",)
_WORKER_HUNK = ("canonical-a\n", "worker-b\n")


def _rebase_spliced(*inserted: str) -> bytes:
    """Base lines with ``inserted`` spliced in at one point, so hunks are adjacent."""
    lines = list(_REBASE_LINES)
    return "".join(
        lines[:_REBASE_SPLICE_AT] + list(inserted) + lines[_REBASE_SPLICE_AT:]
    ).encode("utf-8")


def _seed_dirty_canonical_rework(
    repo: Path,
    candidate: bytes | None,
    *,
    uncommitted: bytes,
    committed: bytes,
    blob_record: dict[str, str] | None = None,
) -> worker_workspace.WorkerWorkspace:
    """Successor for a predecessor provisioned over uncommitted canonical bytes.

    ``uncommitted`` is in the canonical working tree while the predecessor is
    provisioned, so the recorded ``parent_baseline_blob`` holds exactly the bytes
    that worktree really started from; ``committed`` then becomes the successor's
    base. ``blob_record`` replaces that recording to pin the fallback.
    """
    _commit_rebase_result(repo, _rebase_bytes(), "rebase base")
    (repo / "out" / "result.txt").write_bytes(uncommitted)
    predecessor = worker_workspace.create_workspace(
        repo, "rebase-predecessor", {"allowed_writes": ["out/result.txt"]}, "validation"
    )
    try:
        worker_path = predecessor.path / "out" / "result.txt"
        if candidate is None:  # a predecessor that deleted the path it was given
            worker_path.unlink()
        else:
            worker_path.write_bytes(candidate)
        # None is the overlay's "expected absent" entry for a deleted path.
        digest = None if candidate is None else hashlib.sha256(candidate).hexdigest()
        metadata = predecessor.as_metadata()
        # Not vacuous: the launch baseline must be the dirty bytes, not HEAD's.
        assert metadata["parent_baseline"]["out/result.txt"].endswith(
            hashlib.sha256(uncommitted).hexdigest()
        )
        if blob_record is not None:
            metadata["parent_baseline_blob"] = blob_record
        _commit_rebase_result(repo, committed, "canonical commits the seeded hunk")
        return worker_workspace.create_workspace(
            repo,
            "rebase-successor",
            {
                "allowed_writes": ["out/result.txt"],
                "rework_predecessor": {
                    "schema_id": "aiworkhub.rework_predecessor.v1",
                    "request_id": "rebase-predecessor",
                    "task_id": "task-1",
                    "claim_epoch": 1,
                    "workspace": metadata,
                    "changed_path_hashes": {"out/result.txt": digest},
                },
            },
            "validation",
        )
    finally:
        worker_workspace.cleanup_workspace(repo, predecessor.path, predecessor.home)


def test_rework_overlay_rebases_onto_the_predecessor_launch_time_canonical_blob(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    """NF-2026-01431: committing the bytes the predecessor was seeded with is not drift.

    Against the ``base_oid`` ancestor ours and theirs both look like they added
    the seeded hunk, so the worker's adjacent edit collided and the relaunch
    failed with a false ``rework_base_drift``.
    """
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    # LF checkout even on hosts with a global core.autocrlf=true.
    assert _git(repo, "config", "core.autocrlf", "false").returncode == 0
    seeded = _rebase_spliced(*_SEEDED_HUNK)
    candidate = _rebase_spliced(*_WORKER_HUNK)
    successor = _seed_dirty_canonical_rework(
        repo, candidate, uncommitted=seeded, committed=seeded
    )
    try:
        assert (successor.path / "out" / "result.txt").read_bytes() == candidate
        assert successor.inherited_rework_paths == ("out/result.txt",)
    finally:
        worker_workspace.cleanup_workspace(repo, successor.path, successor.home)


@pytest.mark.parametrize("record", ["cleared", "digest_mismatch"])
def test_rework_overlay_without_a_verified_launch_blob_keeps_the_base_ancestor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path, record: str
) -> None:
    """No verified recording, no substituted ancestor: the conflict stands.

    An absent record and a recorded OID whose bytes miss the ``parent_baseline``
    digest both fall back to ``base_oid`` -- exactly the ancestor that conflicts.
    The conflict now provisions canonical bytes instead of raising (NF-2026-02165).
    """
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    assert _git(repo, "config", "core.autocrlf", "false").returncode == 0
    blob_record: dict[str, str] = {}
    if record == "digest_mismatch":
        (foreign := tmp_path / "foreign-blob").write_bytes(b"not the launch bytes\n")
        blob_record = {
            "out/result.txt": _git(
                repo, "hash-object", "-w", str(foreign)
            ).stdout.strip()
        }
    seeded = _rebase_spliced(*_SEEDED_HUNK)
    successor = _seed_dirty_canonical_rework(
        repo,
        _rebase_spliced(*_WORKER_HUNK),
        uncommitted=seeded,
        committed=seeded,
        blob_record=blob_record,
    )
    try:
        assert (successor.path / "out" / "result.txt").read_bytes() == seeded
        notice = successor.home / "task_mcp_worker_runtime" / "rework_base_drift_conflict.json"
        assert notice.is_file()
    finally:
        worker_workspace.cleanup_workspace(repo, successor.path, successor.home)
    assert (repo / "out" / "result.txt").read_bytes() == seeded


def test_rework_overlay_still_conflicts_on_a_canonical_commit_on_the_worker_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    """The launch-time ancestor narrows the merge; it never widens acceptance.

    The overlap is still a conflict (NF-2026-02165 only changes its outcome): the
    path holds canonical bytes and the worker is told, never merged bytes.
    """
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    assert _git(repo, "config", "core.autocrlf", "false").returncode == 0
    committed = _rebase_spliced("canonical-a\n", "canonical-c\n")
    successor = _seed_dirty_canonical_rework(
        repo,
        _rebase_spliced(*_WORKER_HUNK),
        uncommitted=_rebase_spliced(*_SEEDED_HUNK),
        committed=committed,
    )
    try:
        assert (successor.path / "out" / "result.txt").read_bytes() == committed
        notice = successor.home / "task_mcp_worker_runtime" / "rework_base_drift_conflict.json"
        assert json.loads(notice.read_text(encoding="utf-8"))["paths"] == ["out/result.txt"]
    finally:
        worker_workspace.cleanup_workspace(repo, successor.path, successor.home)
    assert (repo / "out" / "result.txt").read_bytes() == committed


@pytest.mark.parametrize(
    "committed",
    [
        _rebase_spliced(*_SEEDED_HUNK),
        _rebase_spliced("canonical-a\n", "canonical-c\n"),
    ],
    ids=["launch_bytes_committed", "canonical_moved_off_them"],
)
def test_rework_overlay_propagates_a_predecessor_deletion_over_the_launch_ancestor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path, committed: bytes
) -> None:
    """A deleted path whose ancestor is now the launch blob is still a deletion.

    ``theirs`` is absent, so only ``ancestor == ours`` -- canonical holding the
    bytes the predecessor started from -- makes the deletion safe to propagate; a
    canonical commit that moved off those bytes stays a modify/delete refusal.
    """
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    assert _git(repo, "config", "core.autocrlf", "false").returncode == 0
    seeded = _rebase_spliced(*_SEEDED_HUNK)
    if committed != seeded:  # canonical moved off the launch bytes: modify/delete
        written: list[str] = []
        monkeypatch.setattr(
            worker_workspace,
            "_write_rework_path",
            lambda destination, relative, content, **_: written.append(relative),
        )
        with pytest.raises(
            worker_workspace.WorkspaceError, match="^rework_base_drift:out/result.txt$"
        ):
            _seed_dirty_canonical_rework(
                repo, None, uncommitted=seeded, committed=committed
            )
        assert written == []
        assert (repo / "out" / "result.txt").read_bytes() == committed
    else:
        successor = _seed_dirty_canonical_rework(
            repo, None, uncommitted=seeded, committed=committed
        )
        try:
            assert not (successor.path / "out" / "result.txt").exists()
        finally:
            worker_workspace.cleanup_workspace(repo, successor.path, successor.home)


def _rewrite_rework_delta_packet(
    descriptor: dict[str, str], mutate: object
) -> dict[str, str]:
    artifact_path = Path(descriptor["path"])
    packet = json.loads(artifact_path.read_text(encoding="utf-8"))
    mutate(packet)  # type: ignore[operator]
    payload = {key: value for key, value in packet.items() if key != "canonical_digest"}
    packet["canonical_digest"] = worker_workspace._rework_delta_canonical_digest(
        payload
    )
    encoded = json.dumps(packet, indent=2, ensure_ascii=True).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    rewritten = artifact_path.parent / f"{digest}.json"
    rewritten.write_bytes(encoded)
    return {"path": str(rewritten), "digest": digest}


def test_rework_delta_artifact_round_trips_changed_and_deleted_files(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    worktree = tmp_path / "worktree"
    repo.mkdir()
    (worktree / "src").mkdir(parents=True)
    (worktree / "src" / "deleted.txt").write_text("old\n", encoding="utf-8")
    changed = b"new bytes\n"
    descriptor = worker_workspace.seal_rework_delta_artifact(
        repo,
        "task-1",
        "request-1",
        1,
        [("src/changed.txt", changed), ("src/deleted.txt", None)],
        tmp_path / "artifacts",
    )

    seeded = worker_workspace.materialize_rework_delta_artifact(
        descriptor,
        repo,
        "request-1",
        "task-1",
        1,
        worktree,
        {
            "src/changed.txt": hashlib.sha256(changed).hexdigest(),
            "src/deleted.txt": None,
        },
        ("src/changed.txt", "src/deleted.txt"),
    )

    assert seeded == ["src/changed.txt", "src/deleted.txt"]
    assert (worktree / "src" / "changed.txt").read_bytes() == changed
    assert not (worktree / "src" / "deleted.txt").exists()


def test_rework_delta_artifact_verifies_without_touching_a_worktree(
    tmp_path: Path,
) -> None:
    """Recovery authenticates a collected candidate with the same verifier the
    successor materializes through, without writing a single candidate byte."""
    repo = tmp_path / "repo"
    repo.mkdir()
    content = b"sealed candidate\n"
    expected = {"out/result.txt": hashlib.sha256(content).hexdigest()}
    descriptor = worker_workspace.seal_rework_delta_artifact(
        repo,
        "task-1",
        "request-1",
        1,
        [("out/result.txt", content)],
        tmp_path / "artifacts",
    )

    assert worker_workspace.verify_rework_delta_artifact(
        descriptor, repo, "request-1", "task-1", 1, expected, ("out/result.txt",)
    ) == [("out/result.txt", content)]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["artifacts", "repo"]
    with pytest.raises(
        worker_workspace.WorkspaceError, match="rework_predecessor_hash_mismatch"
    ) as caught:
        worker_workspace.verify_rework_delta_artifact(
            descriptor,
            repo,
            "request-1",
            "task-1",
            1,
            {"out/result.txt": "0" * 64},
            ("out/result.txt",),
        )
    # NF-2026-01199: the prefix is unchanged, and the tail names WHICH read
    # disagreed so this refusal is no longer confusable with the retained
    # worktree one raised by _materialize_rework_predecessor_from_worktree.
    reason = str(caught.value)
    assert reason.startswith("rework_predecessor_hash_mismatch:out/result.txt ")
    assert " source=artifact" in reason
    assert f" expected={'0' * 64}" in reason
    assert f" observed={expected['out/result.txt']}" in reason
    assert f" observed_bytes={len(content)}" in reason
    assert "line_endings_only" not in reason


def test_rework_delta_artifact_rejects_tampered_bytes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    worktree = tmp_path / "worktree"
    repo.mkdir()
    worktree.mkdir()
    content = b"candidate\n"
    descriptor = worker_workspace.seal_rework_delta_artifact(
        repo,
        "task-1",
        "request-1",
        1,
        [("result.txt", content)],
        tmp_path / "artifacts",
    )
    Path(descriptor["path"]).write_bytes(b"{}")

    with pytest.raises(
        worker_workspace.WorkspaceError, match="rework_delta_artifact_tampered"
    ):
        worker_workspace.materialize_rework_delta_artifact(
            descriptor,
            repo,
            "request-1",
            "task-1",
            1,
            worktree,
            {"result.txt": hashlib.sha256(content).hexdigest()},
            ("result.txt",),
        )


def test_rework_delta_artifact_rejects_cross_identity_and_scope(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    worktree = tmp_path / "worktree"
    repo.mkdir()
    worktree.mkdir()
    content = b"candidate\n"
    expected = {"result.txt": hashlib.sha256(content).hexdigest()}
    descriptor = worker_workspace.seal_rework_delta_artifact(
        repo,
        "task-1",
        "request-1",
        1,
        [("result.txt", content)],
        tmp_path / "artifacts",
    )
    for authority_repo, request_id, task_id, claim_epoch in (
        (tmp_path / "other", "request-1", "task-1", 1),
        (repo, "request-2", "task-1", 1),
        (repo, "request-1", "task-2", 1),
        (repo, "request-1", "task-1", 2),
    ):
        with pytest.raises(
            worker_workspace.WorkspaceError, match="rework_delta_identity_mismatch"
        ):
            worker_workspace.materialize_rework_delta_artifact(
                descriptor,
                authority_repo,
                request_id,
                task_id,
                claim_epoch,
                worktree,
                expected,
                ("result.txt",),
            )
    with pytest.raises(
        worker_workspace.WorkspaceError, match="rework_predecessor_outside_scope"
    ):
        worker_workspace.materialize_rework_delta_artifact(
            descriptor,
            repo,
            "request-1",
            "task-1",
            1,
            worktree,
            expected,
            ("other.txt",),
        )


def test_rework_delta_artifact_rejects_incomplete_unexpected_and_duplicate(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    worktree = tmp_path / "worktree"
    repo.mkdir()
    worktree.mkdir()
    content = b"candidate\n"
    content_hash = hashlib.sha256(content).hexdigest()
    descriptor = worker_workspace.seal_rework_delta_artifact(
        repo,
        "task-1",
        "request-1",
        1,
        [("result.txt", content)],
        tmp_path / "artifacts",
    )
    common = (repo, "request-1", "task-1", 1, worktree)

    with pytest.raises(
        worker_workspace.WorkspaceError, match="rework_delta_artifact_incomplete"
    ):
        worker_workspace.materialize_rework_delta_artifact(
            descriptor,
            *common,
            {"result.txt": content_hash, "missing.txt": None},
            ("result.txt", "missing.txt"),
        )
    with pytest.raises(
        worker_workspace.WorkspaceError, match="rework_delta_unexpected_path"
    ):
        worker_workspace.materialize_rework_delta_artifact(
            descriptor, *common, {}, ("result.txt",)
        )

    duplicate = _rewrite_rework_delta_packet(
        descriptor, lambda packet: packet["files"].append(dict(packet["files"][0]))
    )
    with pytest.raises(
        worker_workspace.WorkspaceError, match="rework_delta_duplicate_path"
    ):
        worker_workspace.materialize_rework_delta_artifact(
            duplicate,
            *common,
            {"result.txt": content_hash},
            ("result.txt",),
        )


def test_rework_delta_artifact_rejects_invalid_paths_and_bounds(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for claim_epoch in (True, 0, "1"):
        with pytest.raises(
            worker_workspace.WorkspaceError, match="rework_delta_identity_missing"
        ):
            worker_workspace.seal_rework_delta_artifact(
                repo,
                "task-1",
                "request-1",
                claim_epoch,  # type: ignore[arg-type]
                [("result.txt", b"candidate")],
                tmp_path / "artifacts",
            )
    for raw_path in (None, "", "../outside", "/absolute", ".git/config"):
        with pytest.raises(worker_workspace.WorkspaceError):
            worker_workspace.seal_rework_delta_artifact(
                repo,
                "task-1",
                "request-1",
                1,
                [(raw_path, None)],  # type: ignore[list-item]
                tmp_path / "artifacts",
            )
    with pytest.raises(
        worker_workspace.WorkspaceError, match="rework_delta_file_count_exceeds_limit"
    ):
        worker_workspace.seal_rework_delta_artifact(
            repo,
            "task-1",
            "request-1",
            1,
            [(f"rows/{index}.txt", None) for index in range(513)],
            tmp_path / "artifacts",
        )
    with pytest.raises(
        worker_workspace.WorkspaceError, match="rework_delta_content_exceeds_limit"
    ):
        worker_workspace.seal_rework_delta_artifact(
            repo,
            "task-1",
            "request-1",
            1,
            [("large.bin", b"x" * (worker_workspace.MAX_REWORK_OVERLAY_CONTENT_BYTES + 1))],
            tmp_path / "artifacts",
        )


def test_rework_delta_artifact_materializes_after_predecessor_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    predecessor = worker_workspace.create_workspace(
        repo,
        "delta-predecessor",
        {"allowed_writes": ["out/result.txt"]},
        "validation",
    )
    candidate = predecessor.path / "out" / "result.txt"
    candidate.write_bytes(b"sealed candidate\n")
    content = candidate.read_bytes()
    content_hash = hashlib.sha256(content).hexdigest()
    predecessor_metadata = predecessor.as_metadata()
    descriptor = worker_workspace.seal_rework_delta_artifact(
        repo,
        "task-1",
        "delta-predecessor",
        1,
        [("out/result.txt", content)],
        tmp_path / "artifacts",
    )
    worker_workspace.cleanup_workspace(repo, predecessor.path, predecessor.home)

    successor = worker_workspace.create_workspace(
        repo,
        "delta-successor",
        {
            "allowed_writes": ["out/result.txt"],
            "rework_predecessor": {
                "schema_id": "aiworkhub.rework_predecessor.v1",
                "request_id": "delta-predecessor",
                "task_id": "task-1",
                "claim_epoch": 1,
                "workspace": predecessor_metadata,
                "changed_path_hashes": {"out/result.txt": content_hash},
                "delta_artifact": descriptor,
            },
        },
        "validation",
    )
    try:
        assert (successor.path / "out" / "result.txt").read_bytes() == content
        assert successor.inherited_rework_paths == ("out/result.txt",)
    finally:
        worker_workspace.cleanup_workspace(repo, successor.path, successor.home)


def test_validate_required_outputs_replay_authorization_permits_hash_pinned_unchanged_predecessor_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    predecessor = worker_workspace.create_workspace(
        repo,
        "replay-predecessor",
        {"allowed_writes": ["out/result.txt"]},
        "validation",
    )
    successor = None
    try:
        candidate = predecessor.path / "out" / "result.txt"
        # Byte-identical to the canonical repo: no real delta to promote, so
        # the ordinary inherited-change carve-out (B561) never applies here.
        candidate.write_bytes(b"result-v1\n")
        candidate_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()
        successor = worker_workspace.create_workspace(
            repo,
            "replay-successor",
            {
                "allowed_writes": ["out/result.txt"],
                "rework_predecessor": {
                    "schema_id": "aiworkhub.rework_predecessor.v1",
                    "request_id": "replay-predecessor",
                    "workspace": predecessor.as_metadata(),
                    "changed_path_hashes": {"out/result.txt": candidate_hash},
                },
            },
            "validation",
        )
        assert successor.inherited_rework_paths == ("out/result.txt",)

        with pytest.raises(
            worker_workspace.WorkspaceError, match="required_output_mismatch:"
        ):
            worker_workspace.validate_required_outputs(successor, ["out/result.txt"])

        authorization = {
            "task_id": "T-REPLAY",
            "actor": "codex",
            "predecessor_request_id": "replay-predecessor",
            "changed_path_hashes": {"out/result.txt": candidate_hash},
            "authorized_at": "2026-08-07T00:00:00+00:00",
            "next_claim_epoch": 3,
            "one_episode_binding": True,
        }
        current_identity = {
            "replay_task_id": "T-REPLAY",
            "replay_actor": "codex",
            "replay_predecessor_request_id": "replay-predecessor",
            "replay_claim_epoch": 3,
        }

        records = worker_workspace.validate_required_outputs(
            successor,
            ["out/result.txt"],
            replay_authorization=authorization,
            **current_identity,
        )
        assert records[0]["unchanged_allowed"] is True
        assert records[0]["replay_evidence"]["sha256"] == candidate_hash
        assert records[0]["replay_evidence"]["claim_epoch"] == 3
        assert records[0]["replay_evidence"]["task_id"] == "T-REPLAY"

        for bad_authorization in (
            None,
            {**authorization, "task_id": "WRONG"},
            {**authorization, "actor": "someone-else"},
            {**authorization, "predecessor_request_id": "other-request"},
            {**authorization, "changed_path_hashes": {"out/result.txt": "0" * 64}},
            {**authorization, "one_episode_binding": False},
            {**authorization, "next_claim_epoch": 4},
        ):
            with pytest.raises(
                worker_workspace.WorkspaceError, match="required_output_mismatch:"
            ):
                worker_workspace.validate_required_outputs(
                    successor,
                    ["out/result.txt"],
                    replay_authorization=bad_authorization,
                    **current_identity,
                )

        for bad_key, bad_value in (
            ("replay_task_id", "WRONG"),
            ("replay_actor", "someone-else"),
            ("replay_predecessor_request_id", "other-request"),
            ("replay_claim_epoch", 4),
        ):
            mismatched_identity = {**current_identity, bad_key: bad_value}
            with pytest.raises(
                worker_workspace.WorkspaceError, match="required_output_mismatch:"
            ):
                worker_workspace.validate_required_outputs(
                    successor,
                    ["out/result.txt"],
                    replay_authorization=authorization,
                    **mismatched_identity,
                )

        # Ordinary non-authorized rework still fails closed.
        with pytest.raises(
            worker_workspace.WorkspaceError, match="required_output_mismatch:"
        ):
            worker_workspace.validate_required_outputs(successor, ["out/result.txt"])
    finally:
        if successor is not None:
            worker_workspace.cleanup_workspace(repo, successor.path, successor.home)
        worker_workspace.cleanup_workspace(repo, predecessor.path, predecessor.home)


def test_validate_required_outputs_replay_authorization_permits_retained_delta_against_new_parent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    predecessor = worker_workspace.create_workspace(
        repo,
        "replay-delta-predecessor",
        {"allowed_writes": ["out/result.txt"]},
        "validation",
    )
    successor = None
    try:
        candidate = predecessor.path / "out" / "result.txt"
        candidate.write_bytes(b"retained-result-v2\n")
        candidate_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()
        successor = worker_workspace.create_workspace(
            repo,
            "replay-delta-successor",
            {
                "allowed_writes": ["out/result.txt"],
                "rework_predecessor": {
                    "schema_id": "aiworkhub.rework_predecessor.v1",
                    "request_id": "replay-delta-predecessor",
                    "workspace": predecessor.as_metadata(),
                    "changed_path_hashes": {"out/result.txt": candidate_hash},
                },
            },
            "validation",
        )
        assert successor.parent_baseline["out/result.txt"] != successor.workspace_baseline[
            "out/result.txt"
        ]

        authorization = {
            "task_id": "T-REPLAY-DELTA",
            "actor": "codex",
            "predecessor_request_id": "replay-delta-predecessor",
            "changed_path_hashes": {"out/result.txt": candidate_hash},
            "authorized_at": "2026-09-13T00:00:00+00:00",
            "next_claim_epoch": 4,
            "one_episode_binding": True,
        }
        records = worker_workspace.validate_required_outputs(
            successor,
            ["out/result.txt"],
            replay_authorization=authorization,
            replay_task_id="T-REPLAY-DELTA",
            replay_actor="codex",
            replay_predecessor_request_id="replay-delta-predecessor",
            replay_claim_epoch=4,
            strict_rework_inheritance=True,
        )
        assert records[0]["unchanged_allowed"] is True
        assert records[0]["replay_evidence"]["sha256"] == candidate_hash

        with pytest.raises(
            worker_workspace.WorkspaceError, match="required_output_mismatch:"
        ):
            worker_workspace.validate_required_outputs(
                successor,
                ["out/result.txt"],
                strict_rework_inheritance=True,
            )
    finally:
        if successor is not None:
            worker_workspace.cleanup_workspace(repo, successor.path, successor.home)
        worker_workspace.cleanup_workspace(repo, predecessor.path, predecessor.home)

def test_residual_contract_allows_only_declared_json_pointer_changes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    predecessor = worker_workspace.create_workspace(
        repo,
        "json-predecessor",
        {"allowed_writes": ["out/result.json"]},
        "validation",
    )
    successor = None
    try:
        candidate = predecessor.path / "out" / "result.json"
        candidate.write_text(
            json.dumps({"rows": [{"id": 1, "value": "keep"}, {"id": 2, "value": "bad"}]}),
            encoding="utf-8",
        )
        candidate_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()
        card = {
            "allowed_writes": ["out/result.json"],
            "rework_predecessor": {
                "schema_id": "aiworkhub.rework_predecessor.v1",
                "request_id": "json-predecessor",
                "workspace": predecessor.as_metadata(),
                "changed_path_hashes": {"out/result.json": candidate_hash},
                "residual_identities": [
                    {"path": "out/result.json", "pointer": "/rows/1"},
                ],
            },
        }
        successor = worker_workspace.create_workspace(
            repo, "json-successor", card, "validation"
        )
        manifest = worker_workspace.build_residual_contract_manifest(successor, card)
        output = successor.path / "out" / "result.json"
        payload = json.loads(output.read_text(encoding="utf-8"))
        payload["rows"][1]["value"] = "fixed"
        output.write_text(json.dumps(payload), encoding="utf-8")
        assert worker_workspace.validate_residual_contract(successor, manifest)[0]["pass"]

        payload["rows"][0]["value"] = "unexpected"
        output.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="residual_contract_non_residual_changed",
        ):
            worker_workspace.validate_residual_contract(successor, manifest)
    finally:
        if successor is not None:
            worker_workspace.cleanup_workspace(repo, successor.path, successor.home)
        worker_workspace.cleanup_workspace(repo, predecessor.path, predecessor.home)


def test_residual_contract_supports_whole_file_code_rework(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    predecessor = worker_workspace.create_workspace(
        repo,
        "code-predecessor",
        {"allowed_writes": ["src/repair.py"]},
        "validation",
    )
    successor = None
    try:
        candidate = predecessor.path / "src" / "repair.py"
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text("VALUE = 'bad'\n", encoding="utf-8")
        candidate_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()
        card = {
            "allowed_writes": ["src/repair.py"],
            "rework_predecessor": {
                "schema_id": "aiworkhub.rework_predecessor.v1",
                "request_id": "code-predecessor",
                "workspace": predecessor.as_metadata(),
                "changed_path_hashes": {"src/repair.py": candidate_hash},
                "residual_identities": [
                    {
                        "path": "src/repair.py",
                        "pointer": "/CORRECTNESS-REPAIR-001",
                    },
                ],
            },
        }
        successor = worker_workspace.create_workspace(
            repo, "code-successor", card, "validation"
        )
        manifest = worker_workspace.build_residual_contract_manifest(successor, card)
        assert manifest[0]["scope"] == "whole_file"
        unchanged = worker_workspace.validate_residual_contract(successor, manifest)[0]
        assert unchanged["pass"] is True
        assert unchanged["scope"] == "whole_file"
        assert unchanged["changed"] is False
        assert unchanged["observed_file_hash"] == unchanged["predecessor_file_hash"]

        output = successor.path / "src" / "repair.py"
        output.write_text("VALUE = 'fixed'\n", encoding="utf-8")
        result = worker_workspace.validate_residual_contract(successor, manifest)[0]
        assert result["pass"] is True
        assert result["scope"] == "whole_file"
        assert result["changed"] is True
        assert result["observed_file_hash"] != result["predecessor_file_hash"]
    finally:
        if successor is not None:
            worker_workspace.cleanup_workspace(repo, successor.path, successor.home)
        worker_workspace.cleanup_workspace(repo, predecessor.path, predecessor.home)


def test_residual_contract_records_out_of_scope_prerequisite_without_blocking_rework(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    predecessor = worker_workspace.create_workspace(
        repo,
        "prerequisite-predecessor",
        {"allowed_writes": ["src/repair.py"]},
        "validation",
    )
    successor = None
    try:
        candidate = predecessor.path / "src" / "repair.py"
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text("VALUE = 'bad'\n", encoding="utf-8")
        candidate_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()
        card = {
            "allowed_writes": ["src/repair.py"],
            "rework_predecessor": {
                "schema_id": "aiworkhub.rework_predecessor.v1",
                "request_id": "prerequisite-predecessor",
                "workspace": predecessor.as_metadata(),
                "changed_path_hashes": {"src/repair.py": candidate_hash},
                "residual_identities": [
                    {"path": "src/system_prerequisite.py", "pointer": "/landed_fix"},
                    {"path": "src/repair.py", "pointer": "/remaining_repair"},
                ],
            },
        }
        successor = worker_workspace.create_workspace(
            repo, "prerequisite-successor", card, "validation"
        )

        manifest = worker_workspace.build_residual_contract_manifest(successor, card)

        assert [row["path"] for row in manifest] == ["src/repair.py"]
        packet = json.loads(
            worker_workspace.worker_contract_packet_path(successor.home).read_text(
                encoding="utf-8"
            )
        )
        assert packet["external_residual_identities"] == [
            {"path": "src/system_prerequisite.py", "pointer": "/landed_fix"}
        ]

        card["rework_predecessor"]["changed_path_hashes"][
            "src/system_prerequisite.py"
        ] = "0" * 64
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="residual_artifact_outside_scope:src/system_prerequisite.py",
        ):
            worker_workspace.build_residual_contract_manifest(successor, card)
    finally:
        if successor is not None:
            worker_workspace.cleanup_workspace(repo, successor.path, successor.home)
        worker_workspace.cleanup_workspace(repo, predecessor.path, predecessor.home)


def test_claude_workspace_preseeds_exact_project_trust_without_parent_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    workspace = worker_workspace.create_workspace(
        repo,
        "claude-trust",
        {
            "allowed_writes": ["out/result.txt"],
            "read_first": ["read/input.txt"],
        },
        "claude_cli",
    )
    try:
        config_path = workspace.home / ".claude.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        assert config == {
            "projects": {
                str(repo.resolve()): {
                    "hasTrustDialogAccepted": True,
                    "projectOnboardingSeenCount": 1,
                }
            }
        }
        assert os.name == "nt" or stat.S_IMODE(config_path.stat().st_mode) == 0o600
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_promotion_is_scope_checked_parent_guarded_and_restart_idempotent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "promote")
    try:
        (workspace.path / "out" / "result.txt").write_text("worker-result\n", encoding="utf-8")
        changed = worker_workspace.enforce_scope(workspace)
        assert changed == ["out/result.txt"]
        assert worker_workspace.promote(workspace, changed) == changed
        assert (repo / "out" / "result.txt").read_text(encoding="utf-8") == "worker-result\n"
        assert worker_workspace.promote(workspace, changed) == changed
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)

    conflict = _workspace(monkeypatch, tmp_path, repo, "conflict")
    try:
        (conflict.path / "out" / "result.txt").write_text("worker-two\n", encoding="utf-8")
        (repo / "out" / "result.txt").write_text("owner-two\n", encoding="utf-8")
        with pytest.raises(worker_workspace.WorkspaceError, match="parent_changed_since_launch"):
            worker_workspace.promote(conflict, ["out/result.txt"])
        assert (repo / "out" / "result.txt").read_text(encoding="utf-8") == "owner-two\n"
    finally:
        worker_workspace.cleanup_workspace(repo, conflict.path, conflict.home)


@pytest.mark.skipif(
    worker_workspace.landlock_abi_version() < 1,
    reason="Landlock is not supported by this kernel",
)
@pytest.mark.skipif(
    os.environ.get("GITHUB_ACTIONS") == "true"
    or worker_workspace.nested_sandbox_requires_host_boundary(),
    reason="The current host boundary cannot execute nested Landlock workers",
)
def test_landlock_fallback_allows_declared_output_and_denies_parent_and_git_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "landlock")
    parent_secret = repo / "parent-secret.txt"
    parent_mode = stat.S_IMODE(parent_secret.stat().st_mode)
    script = """
from pathlib import Path
import os
import sys
Path('out/result.txt').write_text('allowed\\n', encoding='utf-8')
denied = 0
for target in (Path(sys.argv[1]), Path('.git')):
    try:
        target.write_text('forbidden\\n', encoding='utf-8')
    except PermissionError:
        denied += 1
try:
    os.chmod(sys.argv[1], 0o600)
except PermissionError:
    denied += 1
if denied != 3:
    raise SystemExit(17)
print('landlock-denied-parent-git-and-metadata')
"""
    argv = worker_workspace.sandbox_argv(
        workspace,
        "validation",
        [sys.executable, "-c", script, str(parent_secret)],
        backend="landlock",
    )
    try:
        result = subprocess.run(
            argv,
            cwd="/",
            env=worker_workspace.sanitized_env("validation", home=workspace.home),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            shell=False,
        )
        assert result.returncode == 0, result.stderr
        assert "landlock-denied-parent-git-and-metadata" in result.stdout
        assert (workspace.path / "out" / "result.txt").read_text(encoding="utf-8") == "allowed\n"
        assert parent_secret.read_text(encoding="utf-8") == "secret\n"
        assert stat.S_IMODE(parent_secret.stat().st_mode) == parent_mode
        assert (workspace.path / ".git").is_file()
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.skipif(
    worker_workspace.landlock_abi_version() < 3,
    reason="Root-file replacement requires Landlock truncate support",
)
@pytest.mark.skipif(
    os.environ.get("GITHUB_ACTIONS") == "true"
    or worker_workspace.nested_sandbox_requires_host_boundary(),
    reason="The current host boundary cannot execute nested Landlock workers",
)
def test_landlock_root_file_allows_in_place_save_but_denies_sibling_temp(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    workspace = worker_workspace.create_workspace(
        repo,
        "landlock-root-file",
        {
            "allowed_writes": ["AGENTS.md"],
            "read_first": ["read/input.txt"],
        },
        "validation",
    )
    script = """
from pathlib import Path
Path('AGENTS.md').write_text('agents-v2\\n', encoding='utf-8')
denied = 0
for target in (Path('.AGENTS.md.editor-temp'), Path('.git')):
    try:
        target.write_text('forbidden\\n', encoding='utf-8')
    except PermissionError:
        denied += 1
if denied != 2:
    raise SystemExit(17)
print('landlock-root-file-bounded')
"""
    argv = worker_workspace.sandbox_argv(
        workspace,
        "validation",
        [sys.executable, "-c", script],
        backend="landlock",
    )
    try:
        result = subprocess.run(
            argv,
            cwd="/",
            env=worker_workspace.sanitized_env("validation", home=workspace.home),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            shell=False,
        )
        assert result.returncode == 0, result.stderr
        assert "landlock-root-file-bounded" in result.stdout
        assert (workspace.path / "AGENTS.md").read_text(encoding="utf-8") == "agents-v2\n"
        assert not (workspace.path / ".AGENTS.md.editor-temp").exists()
        assert (workspace.path / ".git").is_file()
        assert worker_workspace.enforce_scope(workspace) == ["AGENTS.md"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_secure_sandbox_selection_fails_closed_without_bwrap_or_landlock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_workspace, "_is_windows_host", lambda: False)
    monkeypatch.setenv(worker_workspace.SANDBOX_BACKEND_ENV, "auto")
    monkeypatch.setattr(worker_workspace, "_bubblewrap_usable", lambda _path: False)
    monkeypatch.setattr(worker_workspace, "landlock_abi_version", lambda: 0)
    with pytest.raises(worker_workspace.WorkspaceError, match="secure_sandbox_unavailable"):
        worker_workspace.select_sandbox_backend()


def test_workspace_rejects_git_metadata_as_an_allowed_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    with pytest.raises(worker_workspace.WorkspaceError, match="git_metadata_write_forbidden"):
        worker_workspace.create_workspace(
            repo,
            "git-metadata",
            {"allowed_writes": [".git/config"]},
            "validation",
        )


def test_sanitized_env_is_allowlisted_and_json_files_are_0600(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "allowed-adapter-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "not-allowed")
    monkeypatch.setenv("AIWORKHUB_REPO", "/sensitive/parent")
    monkeypatch.setenv("AIWORKHUB_ALLOW_LAUNCH", "1")
    home = tmp_path / "home"
    if os.name != "nt":
        home.mkdir(mode=0o700)
        (home / "tmp").mkdir(mode=0o700)
    env = worker_workspace.sanitized_env("claude_cli", home=home)
    assert env["HOME"] == str(home)
    assert env["ANTHROPIC_API_KEY"] == "allowed-adapter-secret"
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "AIWORKHUB_REPO" not in env
    assert "AIWORKHUB_ALLOW_LAUNCH" not in env

    target = tmp_path / "private" / "request.json"
    target.parent.mkdir()
    target.write_text("old", encoding="utf-8")
    os.chmod(target, 0o644)
    worker_workspace.write_json_0600(target, {"ok": True})
    assert os.name == "nt" or stat.S_IMODE(target.stat().st_mode) == 0o600
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}


@pytest.mark.skipif(os.name != "nt", reason="POSIX replace ignores open readers")
def test_write_json_0600_outlasts_a_poller_holding_the_manifest_open(tmp_path: Path):
    """A reader's open handle makes os.replace fail on Windows (NF-2026-01348)."""
    import threading

    target = tmp_path / "attempt-artifacts" / "request" / "manifest.json"
    worker_workspace.write_json_0600(target, {"generation": 1})
    poller = target.open("rb")
    releaser = threading.Timer(0.15, poller.close)
    releaser.start()
    try:
        worker_workspace.write_json_0600(target, {"generation": 2})
    finally:
        releaser.cancel()
        poller.close()

    assert json.loads(target.read_text(encoding="utf-8")) == {"generation": 2}
    assert [p.name for p in target.parent.iterdir()] == ["manifest.json"]


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps provisioning behavior")
def test_sanitized_env_verifies_preprovisioned_home_without_chmod(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    tmp = home / "tmp"
    home.mkdir(mode=0o700)
    tmp.mkdir(mode=0o700)

    def _deny_chmod(_path: object, _mode: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(worker_workspace.os, "chmod", _deny_chmod)

    env = worker_workspace.sanitized_env(
        "validation", home=home, verify_preprovisioned_home=True
    )

    assert env["HOME"] == str(home.resolve())
    assert env["TMPDIR"] == str(tmp.resolve())
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert stat.S_IMODE(tmp.stat().st_mode) == 0o700


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps provisioning behavior")
@pytest.mark.parametrize(
    "shape,match",
    [
        ("missing_home", "sanitized_home_missing"),
        ("home_file", "sanitized_home_not_directory"),
        ("home_symlink", "sanitized_home_symlink_forbidden"),
        ("home_group_readable", "sanitized_home_not_private"),
        ("missing_tmp", "sanitized_tmp_missing"),
        ("tmp_file", "sanitized_tmp_not_directory"),
        ("tmp_symlink", "sanitized_tmp_symlink_forbidden"),
        ("tmp_group_readable", "sanitized_tmp_not_private"),
    ],
)
def test_sanitized_env_rejects_unsafe_posix_home_shapes(
    tmp_path: Path,
    shape: str,
    match: str,
) -> None:
    home = tmp_path / "home"
    tmp = home / "tmp"
    if shape == "missing_home":
        pass
    elif shape == "home_file":
        home.write_text("not a directory", encoding="utf-8")
    elif shape == "home_symlink":
        target = tmp_path / "target"
        target.mkdir(mode=0o700)
        home.symlink_to(target, target_is_directory=True)
    else:
        home.mkdir(mode=0o700)
        if shape == "home_group_readable":
            os.chmod(home, 0o750)
        elif shape == "missing_tmp":
            pass
        elif shape == "tmp_file":
            tmp.write_text("not a directory", encoding="utf-8")
        elif shape == "tmp_symlink":
            target = tmp_path / "target_tmp"
            target.mkdir(mode=0o700)
            tmp.symlink_to(target, target_is_directory=True)
        else:
            tmp.mkdir(mode=0o700)
            os.chmod(tmp, 0o750)

    with pytest.raises(worker_workspace.WorkspaceError, match=match):
        worker_workspace.sanitized_env(
            "validation", home=home, verify_preprovisioned_home=True
        )


def test_bubblewrap_home_string_is_single_sourced_for_env_and_bind_mount(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """B314_F004 regression: sanitized_env(home=None) (used for the
    bubblewrap backend) and sandbox_argv's bwrap bind-mount target used to
    each call Path.home() independently and only *happened* to agree. Both
    must now derive from the one shared bubblewrap_home_env_value() so they
    can never silently diverge -- a real divergence would break credential
    lookups for a worker running under bubblewrap.
    """
    shared = worker_workspace.bubblewrap_home_env_value()

    env = worker_workspace.sanitized_env("claude_cli", home=None)
    assert env["HOME"] == shared

    workspace = worker_workspace.WorkerWorkspace(
        request_id="bwrap-home-check",
        repo=tmp_path,
        path=tmp_path / "worktree",
        home=tmp_path / "home",
        allowed_writes=("out/result.txt",),
        parent_baseline={},
        workspace_baseline={},
    )
    (workspace.path / "out").mkdir(parents=True)
    (workspace.path / "out" / "result.txt").write_text("x", encoding="utf-8")
    monkeypatch.setenv(worker_workspace.BWRAP_ENV, "/usr/bin/bwrap")
    argv = worker_workspace.sandbox_argv(
        workspace, "claude_cli", ["/bin/true"], backend="bubblewrap"
    )
    bind_index = argv.index("--bind")
    assert argv[bind_index + 1] == str(workspace.home)
    assert argv[bind_index + 2] == shared


def test_unlink_if_regular_removes_files_but_never_follows_symlinks(
    tmp_path: Path,
    make_symlink: Callable[[Path, Path], None],
) -> None:
    """B314_F007 regression: the spec/cancel-marker cleanup helper must
    remove a plain regular file, but must never act through a symlink --
    neither deleting the symlink's target nor silently no-oping in a way
    that could be mistaken for success on the wrong path."""
    regular = tmp_path / "spec.json"
    regular.write_text("{}", encoding="utf-8")
    worker_workspace.unlink_if_regular(regular)
    assert not regular.exists()

    # Missing path is a silent no-op (mirrors the old missing_ok=True call).
    worker_workspace.unlink_if_regular(regular)

    target = tmp_path / "sensitive_target.txt"
    target.write_text("do-not-delete", encoding="utf-8")
    link = tmp_path / "spec_symlink.json"
    make_symlink(target, link)

    worker_workspace.unlink_if_regular(link)

    assert link.is_symlink(), "a symlinked spec path must be left untouched"
    assert target.exists() and target.read_text(encoding="utf-8") == "do-not-delete"


# ── B561: ignored required-output promotion regression ──────────────────


def _repo_with_gitignore(tmp_path: Path) -> Path:
    """Fixture repo with a .gitignore that excludes ``*.bin`` files."""
    root = tmp_path / "parent"
    root.mkdir()
    assert _git(root, "init", "-q").returncode == 0
    assert _git(root, "config", "user.email", "tests@example.invalid").returncode == 0
    assert _git(root, "config", "user.name", "Task MCP Tests").returncode == 0
    (root / "read").mkdir()
    (root / "out").mkdir()
    (root / "read" / "input.txt").write_text("input-v1\n", encoding="utf-8")
    (root / "out" / "result.txt").write_text("result-v1\n", encoding="utf-8")
    (root / ".gitignore").write_text("*.bin\n", encoding="utf-8")
    assert _git(root, "add", "read/input.txt", "out/result.txt", ".gitignore").returncode == 0
    assert _git(root, "commit", "-qm", "fixture-with-gitignore").returncode == 0
    return root


def _ignored_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
    request: str,
    extra_allowed: str | None = None,
) -> worker_workspace.WorkerWorkspace:
    allowed = ["out/result.txt"]
    if extra_allowed is not None:
        allowed.append(extra_allowed)
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "worktrees"),
    )
    return worker_workspace.create_workspace(
        repo,
        request,
        {"allowed_writes": allowed, "read_first": ["read/input.txt"]},
        "validation",
    )


@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_validate_required_outputs_finds_gitignored_file_missed_by_changed_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """B561: a gitignored required output (e.g. ``out/data.bin`` matched by
    glob ``out/*.bin``) is found and validated by validate_required_outputs
    even though changed_paths (git-diff + git-ls-files --exclude-standard)
    does not discover it."""
    repo = _repo_with_gitignore(tmp_path)
    workspace = _ignored_workspace(
        monkeypatch, tmp_path, repo, "b561-ignored", extra_allowed="out/*.bin"
    )
    try:
        # Worker writes a real binary payload (not a placeholder).
        (workspace.path / "out").mkdir(parents=True, exist_ok=True)
        (workspace.path / "out" / "data.bin").write_bytes(b"\x01\x02\x03\x04\x05\x06\x07\x08")

        # changed_paths should NOT see the gitignored file.
        changed = worker_workspace.changed_paths(workspace)
        assert "out/data.bin" not in changed, (
            "gitignored .bin must not appear in git-diff-derived changed_paths"
        )

        # validate_required_outputs MUST find and record it.
        records = worker_workspace.validate_required_outputs(
            workspace, ["out/*.bin"]
        )
        assert len(records) == 1
        assert records[0]["path"] == "out/data.bin"
        assert records[0]["bytes"] == 8
        assert records[0]["sha256"] is not None
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_promotion_includes_validated_required_output_not_in_changed_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """B561: when a validated required output path is missing from
    changed_paths (gitignored), the caller unions it into the promotion set
    and promote() succeeds with all fail-closed guards intact."""
    repo = _repo_with_gitignore(tmp_path)
    workspace = _ignored_workspace(
        monkeypatch, tmp_path, repo, "b561-promote", extra_allowed="out/*.bin"
    )
    try:
        (workspace.path / "out").mkdir(parents=True, exist_ok=True)
        (workspace.path / "out" / "data.bin").write_bytes(b"\x01\x02\x03\x04\x05\x06\x07\x08")
        (workspace.path / "out" / "result.txt").write_bytes(b"worker-result\n")

        changed = worker_workspace.enforce_scope(workspace)
        assert "out/data.bin" not in changed  # gitignored

        required_records = worker_workspace.validate_required_outputs(
            workspace, ["out/*.bin"]
        )
        assert len(required_records) == 1

        # Simulate the B561 union fix the coordinator applies.
        validated_paths = {rec["path"] for rec in required_records}
        changed = sorted(set(changed) | validated_paths)

        promoted = worker_workspace.promote(workspace, changed)
        assert "out/data.bin" in promoted
        assert "out/result.txt" in promoted
        assert (repo / "out" / "data.bin").read_bytes() == b"\x01\x02\x03\x04\x05\x06\x07\x08"
        assert (repo / "out" / "result.txt").read_text(encoding="utf-8") == "worker-result\n"
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_required_output_symlink_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    make_symlink: Callable[[Path, Path], None],
) -> None:
    """B561 guard: a required output that is a symlink must be rejected."""
    repo = _repo_with_gitignore(tmp_path)
    workspace = _ignored_workspace(
        monkeypatch, tmp_path, repo, "b561-symlink", extra_allowed="out/*.bin"
    )
    try:
        (workspace.path / "out").mkdir(parents=True, exist_ok=True)
        target = workspace.path / "out" / "real.bin"
        target.write_bytes(b"\x01")
        link = workspace.path / "out" / "link.bin"
        make_symlink(target, link)

        with pytest.raises(worker_workspace.WorkspaceError, match="required_output_symlink"):
            worker_workspace.validate_required_outputs(workspace, ["out/link.bin"])
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_required_output_unchanged_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """B561 guard: a required output identical to workspace_baseline is rejected."""
    repo = _repo_with_gitignore(tmp_path)
    workspace = _ignored_workspace(
        monkeypatch, tmp_path, repo, "b561-unchanged", extra_allowed="out/data.bin"
    )
    try:
        (workspace.path / "out").mkdir(parents=True, exist_ok=True)
        # _touch_placeholder created out/data.bin with 0 bytes.
        # validate_required_outputs must reject zero-byte (not allow_empty)
        # OR unchanged-from-placeholder. The placeholder is in workspace_baseline
        # with its empty-file hash, and the file is still empty, so the hash
        # matches → required_output_unchanged.
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="required_output_(unchanged|zero_bytes)",
        ):
            worker_workspace.validate_required_outputs(workspace, ["out/data.bin"])
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_required_output_parent_changed_during_promotion(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """B561 guard: parent-baseline hash protection still rejects a promoted
    required output when the parent file was modified concurrently."""
    repo = _repo_with_gitignore(tmp_path)
    workspace = _ignored_workspace(
        monkeypatch, tmp_path, repo, "b561-parent-changed", extra_allowed="out/*.bin"
    )
    try:
        (workspace.path / "out").mkdir(parents=True, exist_ok=True)
        (workspace.path / "out" / "data.bin").write_bytes(b"\x01\x02\x03\x04\x05\x06\x07\x08")

        required_records = worker_workspace.validate_required_outputs(
            workspace, ["out/*.bin"]
        )
        validated_paths = {rec["path"] for rec in required_records}
        changed = sorted({"out/result.txt"} | validated_paths)

        # Concurrently modify the parent repo.
        (repo / "out" / "result.txt").write_text("owner-edit\n", encoding="utf-8")

        with pytest.raises(
            worker_workspace.WorkspaceError, match="parent_changed_since_launch"
        ):
            worker_workspace.promote(workspace, changed)

        # Parent must be unchanged after rejection.
        assert (repo / "out" / "result.txt").read_text(encoding="utf-8") == "owner-edit\n"
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_required_output_out_of_scope_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """B561 guard: a required output not in allowed_writes is rejected immediately."""
    repo = _repo_with_gitignore(tmp_path)
    workspace = _ignored_workspace(
        monkeypatch, tmp_path, repo, "b561-out-of-scope"
    )
    try:
        with pytest.raises(
            worker_workspace.WorkspaceError, match="required_output_not_allowed"
        ):
            worker_workspace.validate_required_outputs(workspace, ["secret/escape.txt"])
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_required_output_validation_aggregates_every_mismatch_category(
    tmp_path: Path,
) -> None:
    path = tmp_path / "worktree"
    home = tmp_path / "home"
    path.mkdir()
    home.mkdir()
    (path / "unchanged.py").write_bytes(b"same")
    (path / "empty.py").write_bytes(b"")
    (path / "valid.py").write_bytes(b"changed")
    unchanged_hash = worker_workspace._hash_path(path / "unchanged.py")
    workspace = worker_workspace.WorkerWorkspace(
        request_id="aggregate-required-output-mismatch",
        repo=tmp_path,
        path=path,
        home=home,
        allowed_writes=("missing.py", "unchanged.py", "empty.py", "valid.py"),
        parent_baseline={"unchanged.py": unchanged_hash},
        workspace_baseline={"unchanged.py": unchanged_hash},
    )

    with pytest.raises(worker_workspace.WorkspaceError) as excinfo:
        worker_workspace.validate_required_outputs(
            workspace,
            ["missing.py", "unchanged.py", "empty.py", "valid.py", "outside.py"],
        )

    message = str(excinfo.value)
    assert message.startswith("required_output_mismatch:")
    diagnostics = json.loads(message.split(":", 1)[1])
    assert diagnostics["missing_required_artifacts"] == ["missing.py"]
    assert diagnostics["unchanged_mandatory_outputs"] == ["unchanged.py"]
    assert diagnostics["scope_violations"] == [
        {"path": "empty.py", "reason": "required_output_zero_bytes"},
        {"path": "outside.py", "reason": "required_output_not_allowed"},
    ]
    assert [record["path"] for record in diagnostics["primary_validation_result"]] == [
        "valid.py"
    ]


def test_allow_unchanged_required_outputs_accepts_exact_baseline_match(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "allow-unchanged")
    try:
        records = worker_workspace.validate_required_outputs(
            workspace,
            ["out/result.txt"],
            allow_unchanged=("out/result.txt",),
        )
        assert records == [
            {
                "pattern": "out/result.txt",
                "path": "out/result.txt",
                "bytes": len((workspace.path / "out" / "result.txt").read_bytes()),
                "sha256": workspace.workspace_baseline["out/result.txt"],
                "unchanged_allowed": True,
            }
        ]
        changed = worker_workspace.enforce_scope(workspace)
        promotable = sorted(
            set(changed) | {rec["path"] for rec in records if not rec["unchanged_allowed"]}
        )
        assert promotable == []
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_allow_unchanged_required_outputs_accepts_changed_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "allow-unchanged-changed")
    try:
        (workspace.path / "out" / "result.txt").write_text("worker-result\n", encoding="utf-8")
        records = worker_workspace.validate_required_outputs(
            workspace,
            ["out/result.txt"],
            allow_unchanged=("out/result.txt",),
        )
        target = workspace.path / "out" / "result.txt"
        changed_digest = hashlib.sha256(target.read_bytes()).hexdigest()
        changed_hash = f"file:{stat.S_IMODE(target.stat().st_mode):o}:{changed_digest}"
        assert records == [
            {
                "pattern": "out/result.txt",
                "path": "out/result.txt",
                "bytes": len(target.read_bytes()),
                "sha256": changed_hash,
                "unchanged_allowed": False,
            }
        ]
        changed = worker_workspace.enforce_scope(workspace)
        promotable = sorted(
            set(changed) | {rec["path"] for rec in records if not rec["unchanged_allowed"]}
        )
        assert promotable == ["out/result.txt"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_all_unchanged_required_outputs_is_no_effect_for_caller(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "all-unchanged")
    try:
        records = worker_workspace.validate_required_outputs(
            workspace,
            ["out/result.txt"],
            allow_unchanged=("out/result.txt",),
        )
        changed = worker_workspace.enforce_scope(workspace)
        promotable = sorted(
            set(changed) | {rec["path"] for rec in records if not rec["unchanged_allowed"]}
        )
        with pytest.raises(worker_workspace.WorkspaceError, match="no_effect"):
            if not promotable:
                raise worker_workspace.WorkspaceError("no_effect")
            worker_workspace.promote(workspace, promotable)
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_validation_pythonpath_prefix_is_removed_from_executable_argv() -> None:
    argv, components = worker_workspace.parse_validation_command(
        "PYTHONPATH=tools/geoai-task-mcp/src python3 -m pytest -q tools/x_test.py"
    )
    assert argv == ["python3", "-m", "pytest", "-q", "tools/x_test.py"]
    assert components == ("tools/geoai-task-mcp/src",)
    assert worker_workspace.validation_argv("python3 AITools/taskctl.py verify") == [
        "python3", "AITools/taskctl.py", "verify"
    ]


def test_windows_validation_tokenizer_preserves_native_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_workspace, "_is_windows_host", lambda: True)
    assert worker_workspace.validation_argv(
        r'"C:\Program Files\Python\python.exe" verify_route.py'
    ) == [r"C:\Program Files\Python\python.exe", "verify_route.py"]
    assert worker_workspace.validation_argv(
        r"C:\Python312\python.exe verify_route.py"
    ) == [r"C:\Python312\python.exe", "verify_route.py"]


@pytest.mark.parametrize(
    "command,match",
    [
        ("FOO=bar python3 x.py", "validation_env_assignment_not_supported"),
        ("PYTHONPATH=a PYTHONPATH=b python3 x.py", "validation_env_assignment_multiple"),
        ("PYTHONPATH=a FOO=bar python3 x.py", "validation_env_assignment_multiple"),
        ("PYTHONPATH=only", "validation_env_assignment_without_executable"),
    ],
)
def test_validation_pythonpath_rejects_unknown_or_multiple_assignments(
    command: str, match: str
) -> None:
    with pytest.raises(worker_workspace.WorkspaceError, match=match):
        worker_workspace.parse_validation_command(command)


@pytest.mark.parametrize(
    "command,match",
    [
        ("PYTHONPATH=../escape python3 x.py", "traversal_forbidden"),
        ("PYTHONPATH=a/../../escape python3 x.py", "traversal_forbidden"),
        ("PYTHONPATH= python3 x.py", "pythonpath_empty"),
        ("PYTHONPATH=a::b python3 x.py", "empty_component"),
        ("PYTHONPATH=tools/* python3 x.py", "forbidden_char"),
        ("PYTHONPATH=$(whoami) python3 x.py", "forbidden_char"),
        ("PYTHONPATH=${HOME} python3 x.py", "forbidden_char"),
    ],
)
def test_validation_pythonpath_rejects_unsafe_values(command: str, match: str) -> None:
    with pytest.raises(worker_workspace.WorkspaceError, match=match):
        worker_workspace.parse_validation_command(command)


@pytest.mark.parametrize(
    "command",
    [
        "PYTHONPATH=read; rm -rf / python3 x.py",
        "PYTHONPATH=read python3 x.py | rm -rf /",
        "PYTHONPATH=read python3 x.py > /tmp/out",
    ],
)
def test_validation_pythonpath_preserves_shell_metacharacter_rejection(command: str) -> None:
    with pytest.raises(worker_workspace.WorkspaceError, match="validation_shell_syntax_forbidden"):
        worker_workspace.parse_validation_command(command)


def test_validation_pythonpath_resolution_is_beneath_worktree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    worktree = tmp_path / "worktree"
    (worktree / "read").mkdir(parents=True)
    workspace = worker_workspace.WorkerWorkspace(
        request_id="pythonpath-resolve",
        repo=tmp_path,
        path=worktree,
        home=tmp_path / "home",
        allowed_writes=("out/result.txt",),
        parent_baseline={},
        workspace_baseline={},
    )
    assert worker_workspace.resolve_validation_pythonpath(
        workspace, "landlock", ("read",)
    ) == str(worktree / "read")
    assert worker_workspace.resolve_validation_pythonpath(
        workspace, "bubblewrap", ("read",)
    ) == f"{worker_workspace.SANDBOX_WORKSPACE}/read"
    if os.name == "nt":
        return
    approved_site = tmp_path / "approved-site-packages"
    approved_site.mkdir()
    monkeypatch.setattr(
        worker_workspace.site, "getusersitepackages", lambda: str(approved_site)
    )
    approved_site = approved_site.resolve()
    components = worker_workspace.parse_validation_command(
        f"PYTHONPATH={os.pathsep.join((str(approved_site), '.', 'read'))} "
        "python3 -m pytest -q x.py"
    )[1]
    assert worker_workspace.resolve_validation_pythonpath(
        workspace, "landlock", components
    ) == os.pathsep.join((str(approved_site), str(worktree), str(worktree / "read")))
    assert worker_workspace.resolve_validation_pythonpath(
        workspace, "bubblewrap", components
    ) == os.pathsep.join(
        ("/validation-pythonpath/0", worker_workspace.SANDBOX_WORKSPACE,
         f"{worker_workspace.SANDBOX_WORKSPACE}/read")
    )
    bubblewrap_argv = worker_workspace.sandbox_argv(
        workspace,
        "validation",
        ["python3", "x.py"],
        backend="bubblewrap",
        validation_readonly_dirs=(approved_site,),
    )
    bind = ["--ro-bind", str(approved_site), "/validation-pythonpath/0"]
    assert any(bubblewrap_argv[i:i + 3] == bind for i in range(len(bubblewrap_argv) - 2))
    with pytest.raises(worker_workspace.WorkspaceError, match="absolute_component_forbidden"):
        worker_workspace.resolve_validation_pythonpath(
            workspace, "landlock", ("/etc",)
        )
    with pytest.raises(worker_workspace.WorkspaceError, match="not_directory"):
        worker_workspace.resolve_validation_pythonpath(
            workspace, "landlock", ("missing",)
        )


@pytest.mark.skipif(
    worker_workspace.landlock_abi_version() < 1,
    reason="Landlock is not supported by this kernel",
)
@pytest.mark.skipif(
    os.environ.get("GITHUB_ACTIONS") == "true"
    or worker_workspace.nested_sandbox_requires_host_boundary(),
    reason="The current host boundary cannot execute nested Landlock validations",
)
def test_validation_pythonpath_override_is_scoped_to_one_subprocess(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.delenv("PYTHONPATH", raising=False)
    workspace = _workspace(monkeypatch, tmp_path, repo, "pythonpath-scope")
    (workspace.path / "check_pythonpath.py").write_text(
        "import os\nprint('PP=' + os.environ.get('PYTHONPATH', ''))\n",
        encoding="utf-8",
    )
    try:
        backend = worker_workspace.select_sandbox_backend()
        # The production guard requires the approved user site to exist on disk.
        # Under a worker sandbox HOME points at the throwaway workspace home, so
        # that directory is absent and every card whose validation list includes
        # this file failed deterministically.  Provision the precondition instead
        # of asserting the host happens to have it.
        approved_site = Path(worker_workspace.site.getusersitepackages())
        approved_site.mkdir(parents=True, exist_ok=True)
        approved_site = approved_site.resolve()
        components = (str(approved_site), ".", "read")
        expected = worker_workspace.resolve_validation_pythonpath(
            workspace, backend, components
        )
        first, second = worker_workspace.run_validations(
            workspace,
            [
                f"PYTHONPATH={approved_site}:.:read python3 check_pythonpath.py",
                "python3 check_pythonpath.py",
            ],
        )
        assert first["argv"][0] == sys.executable
        assert second["argv"][0] == sys.executable
        assert first["env_override"] == {
            "variable": "PYTHONPATH", "components": list(components)
        }
        assert f"PP={expected}" in first["stdout_tail"]
        assert second["env_override"] is None
        assert expected not in second["stdout_tail"]
        assert "PYTHONPATH" not in os.environ
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_empty_validation_list_never_resolves_host_sandbox(monkeypatch, tmp_path, repo):
    workspace = _workspace(monkeypatch, tmp_path, repo, "empty-validations")
    monkeypatch.setattr(
        worker_workspace,
        "select_sandbox_backend",
        lambda: (_ for _ in ()).throw(
            worker_workspace.WorkspaceError(
                "windows_appcontainer_sandbox_unavailable"
            )
        ),
    )
    try:
        assert worker_workspace.run_validations(workspace, []) == []
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_editor_route_validation_uses_retained_workspace_without_host_sandbox(
    monkeypatch, tmp_path, repo
):
    workspace = _workspace(monkeypatch, tmp_path, repo, "editor-route-validation")
    (workspace.path / "verify_route.py").write_text(
        "from pathlib import Path\n"
        "assert Path.cwd() == Path(__file__).resolve().parent\n"
        "print('route-aware-validation-ok')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        worker_workspace,
        "select_sandbox_backend",
        lambda: (_ for _ in ()).throw(
            worker_workspace.WorkspaceError(
                "windows_appcontainer_sandbox_unavailable"
            )
        ),
    )
    try:
        result, = worker_workspace.run_validations(
            workspace,
            [f"{sys.executable} verify_route.py"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="vscode_lm",
        )
        assert result["returncode"] == 0
        assert result["sandbox_backend"] == "vscode_lm_in_process"
        assert result["execution_boundary"] == (
            "trusted_manager_shell_free_validation"
        )
        assert "route-aware-validation-ok" in result["stdout_tail"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_native_adapter_cannot_borrow_editor_validation_boundary(
    monkeypatch, tmp_path, repo
):
    workspace = _workspace(monkeypatch, tmp_path, repo, "native-route-denied")
    try:
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="vscode_lm_in_process_validation_adapter_forbidden:claude_cli",
        ):
            worker_workspace.run_validations(
                workspace,
                [f"{sys.executable} -c pass"],
                backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
                adapter_id="claude_cli",
            )
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_validation_cd_prefix_is_removed_from_executable_argv() -> None:
    argv, components, tmpdir_override, cwd = worker_workspace._parse_validation_command_detailed(
        "cd read && python3 x.py"
    )
    assert argv == ["python3", "x.py"]
    assert components == ()
    assert tmpdir_override is None
    assert cwd == "read"
    assert worker_workspace.parse_validation_command("cd read && python3 x.py") == (
        ["python3", "x.py"], ()
    )


def test_validation_cd_prefix_combines_with_env_assignment() -> None:
    argv, components, tmpdir_override, cwd = worker_workspace._parse_validation_command_detailed(
        "PYTHONPATH=tools/src cd sub/dir && python3 -m pytest -q x_test.py"
    )
    assert argv == ["python3", "-m", "pytest", "-q", "x_test.py"]
    assert components == ("tools/src",)
    assert tmpdir_override is None
    assert cwd == "sub/dir"


@pytest.mark.parametrize(
    "command,match",
    [
        ("cd /abs && python3 x.py", "invalid_repo_path"),
        ("cd ../escape && python3 x.py", "unsafe_repo_path"),
        ("cd . && python3 x.py", "unsafe_repo_path"),
        ("cd sub &&", "validation_cd_command_empty"),
        ("cd sub python3 x.py", "validation_cd_prefix_malformed"),
        ("cd && python3 x.py", "validation_cd_prefix_malformed"),
        ("python3 x.py && python3 y.py", "validation_shell_chain_forbidden"),
        ("cd sub && python3 x.py && python3 y.py", "validation_shell_chain_forbidden"),
    ],
)
def test_validation_cd_prefix_rejects_unsafe_forms(command: str, match: str) -> None:
    with pytest.raises(worker_workspace.WorkspaceError, match=match):
        worker_workspace._parse_validation_command_detailed(command)


def test_validation_cd_prefix_rejects_symlink_escape_at_sandbox_argv_time(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
    make_symlink: Callable[[Path, Path], None],
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "cd-symlink")
    try:
        outside = tmp_path / "outside"
        outside.mkdir()
        make_symlink(outside, workspace.path / "escape-link")
        with pytest.raises(worker_workspace.WorkspaceError, match="symlink_path_component_forbidden"):
            worker_workspace.sandbox_argv(
                workspace,
                "validation",
                ["python3", "x.py"],
                backend="landlock",
                validation_cwd="escape-link",
            )
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_validation_cd_prefix_rejects_non_directory_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "cd-not-dir")
    try:
        with pytest.raises(worker_workspace.WorkspaceError, match="validation_cwd_not_directory"):
            worker_workspace.sandbox_argv(
                workspace,
                "validation",
                ["python3", "x.py"],
                backend="landlock",
                validation_cwd="out/result.txt",
            )
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_validation_cd_prefix_sets_bubblewrap_chdir_beneath_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "cd-bwrap-chdir")
    try:
        argv = worker_workspace.sandbox_argv(
            workspace,
            "validation",
            ["python3", "x.py"],
            backend="bubblewrap",
            validation_cwd="read",
        )
        assert "--chdir" in argv
        assert argv[argv.index("--chdir") + 1] == f"{worker_workspace.SANDBOX_WORKSPACE}/read"
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.skipif(
    worker_workspace.landlock_abi_version() < 1,
    reason="Landlock is not supported by this kernel",
)
@pytest.mark.skipif(
    os.environ.get("GITHUB_ACTIONS") == "true"
    or worker_workspace.nested_sandbox_requires_host_boundary(),
    reason="The current host boundary cannot execute nested Landlock validations",
)
def test_validation_cd_prefix_changes_child_cwd_under_landlock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "cd-landlock-exec")
    try:
        result, = worker_workspace.run_validations(
            workspace,
            ["cd read && python3 -c \"print(__import__('os').getcwd())\""],
        )
        assert result["returncode"] == 0, result["stderr_tail"]
        # Landlock runs the child at the host path; bubblewrap maps the
        # workspace to SANDBOX_WORKSPACE, so the child sees that view instead.
        assert result["stdout_tail"].strip() in {
            str((workspace.path / "read").resolve()),
            worker_workspace.SANDBOX_WORKSPACE + "/read",
        }
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_validation_batch_retains_each_failed_command_and_bounded_streams(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "validation-evidence")
    scratch = tmp_path / "validation-scratch"
    scratch.mkdir()
    monkeypatch.setattr(worker_workspace, "select_sandbox_backend", lambda: "landlock")
    monkeypatch.setattr(
        worker_workspace, "provision_validation_exec_scratch", lambda _workspace, **_: scratch
    )
    monkeypatch.setattr(worker_workspace, "cleanup_validation_exec_scratch", lambda _path: None)
    monkeypatch.setattr(
        worker_workspace,
        "sandbox_argv",
        lambda _workspace, _adapter, argv, **_kwargs: list(argv),
    )
    monkeypatch.setattr(worker_workspace, "sanitized_env", lambda *_args, **_kwargs: {})
    outputs = iter(
        [
            subprocess.CompletedProcess([], 1, "A" * 9_000, "first-error"),
            subprocess.CompletedProcess([], 2, "second-out", "B" * 9_000),
        ]
    )
    monkeypatch.setattr(worker_workspace.subprocess, "run", lambda *_args, **_kwargs: next(outputs))

    with pytest.raises(worker_workspace.ValidationRunError) as caught:
        worker_workspace.run_validations(
            workspace,
            ["python3 -c 'raise SystemExit(1)'", "python3 -c 'raise SystemExit(2)'"],
        )

    rows = caught.value.results
    assert [row["returncode"] for row in rows] == [1, 2]
    assert [row["command"] for row in rows] == [
        "python3 -c 'raise SystemExit(1)'",
        "python3 -c 'raise SystemExit(2)'",
    ]
    assert rows[0]["stdout_truncated"] is True
    assert len(rows[0]["stdout_head"]) == 4_096
    assert len(rows[0]["stdout_tail"]) == 4_096
    assert rows[1]["stderr_truncated"] is True
    assert rows[0]["failure_receipt"]["failure_class"] == "nonzero_exit"
    delta = worker_workspace.validation_failure_delta_packet(rows)
    assert delta["failure_count"] == 2
    assert delta["automatic_repair_authorized"] is False
    assert delta["packet_bytes"] <= 6 * 1024


def test_validation_batch_records_pytest_outcomes_and_first_failure_block(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "validation-pytest-evidence")
    scratch = tmp_path / "validation-pytest-scratch"
    scratch.mkdir()
    monkeypatch.setattr(worker_workspace, "select_sandbox_backend", lambda: "landlock")
    monkeypatch.setattr(
        worker_workspace, "provision_validation_exec_scratch", lambda _workspace, **_: scratch
    )
    monkeypatch.setattr(worker_workspace, "cleanup_validation_exec_scratch", lambda _path: None)
    monkeypatch.setattr(
        worker_workspace,
        "sandbox_argv",
        lambda _workspace, _adapter, argv, **_kwargs: list(argv),
    )
    monkeypatch.setattr(worker_workspace, "sanitized_env", lambda *_args, **_kwargs: {})
    stdout = (
        "x" * 4200
        + "\n"
        + "=================================== FAILURES ===================================\n"
        + "__________________________________ test_one ____________________________________\n"
        + "\n"
        + "    def test_one():\n"
        + ">       assert False\n"
        + "E       assert False\n"
        + "=========================== short test summary info ============================\n"
        + "y" * 4200
        + "\n"
        + "2 failed, 3 passed, 1 skipped in 1.23s\n"
    )
    monkeypatch.setattr(
        worker_workspace.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 1, stdout, ""),
    )

    with pytest.raises(worker_workspace.ValidationRunError) as caught:
        worker_workspace.run_validations(workspace, ["python3 -c 'raise SystemExit(1)'"])

    rows = caught.value.results
    assert rows[0]["pytest_outcomes"] == {"failed": 2, "passed": 3, "skipped": 1}
    first_failure = rows[0]["pytest_first_failure"]
    assert "test_one" in first_failure
    assert "E       assert False" in first_failure
    assert "test_one" not in rows[0]["stdout_head"]
    assert "test_one" not in rows[0]["stdout_tail"]


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        ({"timed_out": True, "argv": ["pytest"]}, "timeout"),
        (
            {"returncode": 1, "argv": ["python"], "stderr_tail": "SyntaxError: bad"},
            "syntax_error",
        ),
        (
            {"returncode": 1, "argv": ["ruff", "check"], "stderr_tail": "bad"},
            "lint_failure",
        ),
        (
            {"returncode": 1, "argv": ["pytest"], "stdout_tail": "1 failed"},
            "test_failure",
        ),
        (
            {"returncode": 126, "argv": ["tool"], "stderr_tail": "permission denied"},
            "permission_denied",
        ),
        (
            {
                "returncode": 2,
                "argv": ["mypy"],
                "stderr_tail": (
                    "Traceback (most recent call last):\n"
                    "mypy: INTERNAL ERROR: boom"
                ),
            },
            "type_check_internal_error",
        ),
        (
            {"returncode": None, "argv": ["tool"], "launch_error": "PermissionError"},
            "permission_denied",
        ),
        (
            {"returncode": None, "argv": ["tool"], "launch_error": "FileNotFoundError"},
            "executable_unavailable",
        ),
    ],
)
def test_validation_failure_receipt_classifies_stable_categories(
    record: dict, expected: str
) -> None:
    receipt = worker_workspace._validation_failure_receipt(record)
    assert receipt is not None
    assert receipt["schema_id"] == "aiworkhub.validation_failure_receipt.v1"
    assert receipt["failure_class"] == expected
    assert len(receipt["command_sha256"]) == 64
    assert len(receipt["receipt_sha256"]) == 64


def test_validation_failure_delta_redacts_long_tokens_and_bounds_population() -> None:
    secret = "s" * 80
    rows = [
        {
            "returncode": 1,
            "argv": ["pytest", f"tests/test_{index}.py"],
            "stderr_tail": (
                f"failure {index} " + ("shorttoken " * 300) + f" token={secret}"
            ),
        }
        for index in range(12)
    ]
    packet = worker_workspace.validation_failure_delta_packet(rows)
    serialized = json.dumps(packet, sort_keys=True)
    assert packet["observed_failure_count"] == 12
    assert packet["failure_count"] < 12
    assert packet["truncated"] is True
    assert packet["packet_bytes"] <= 6 * 1024
    assert secret not in serialized
    assert "<redacted>" in serialized


# ── validation sandbox portability regression (request cfaa21da...) ──────────


def _bare_workspace(tmp_path: Path, request_id: str) -> worker_workspace.WorkerWorkspace:
    return worker_workspace.WorkerWorkspace(
        request_id=request_id,
        repo=tmp_path,
        path=tmp_path,
        home=tmp_path,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX venv layout")
def test_repo_relative_venv_ruff_resolves_against_candidate_repo(tmp_path: Path) -> None:
    """Root cause B: a declared repo-relative ``.venv/bin/ruff`` must resolve to
    the canonical candidate repository executable (absolute host path), not be
    executed verbatim relative to the sandbox cwd (which yields rc=126)."""
    repo = tmp_path / "candidate-repo"
    bin_dir = repo / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    ruff = bin_dir / "ruff"
    ruff.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(ruff, 0o755)

    declared = [".venv/bin/ruff", "check", "src/aiworkhub/worker_workspace.py"]
    executed, roots = (
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            list(declared), repo
        )
    )
    assert executed == [
        str(ruff.resolve()),
        "check",
        "src/aiworkhub/worker_workspace.py",
    ]
    assert roots == ((repo / ".venv").resolve(),)
    # Declared vs executed argv remain distinct and truthful for the receipt.
    assert executed[0] != declared[0]
    assert executed[1:] == declared[1:]


@pytest.mark.skipif(os.name == "nt", reason="POSIX venv layout")
def test_repo_relative_executable_passes_through_unrelated_and_rejects_untrusted(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "candidate-repo"
    (repo / ".venv" / "bin").mkdir(parents=True)

    # An absolute path is never rewritten.
    assert worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
        ["/usr/bin/ruff", "check"], repo
    ) == (["/usr/bin/ruff", "check"], ())
    # A relative path that is not <venv>/bin/<approved-name> passes through.
    assert worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
        ["scripts/run.sh", "arg"], repo
    ) == (["scripts/run.sh", "arg"], ())
    # A relative path to a non-approved executable name passes through.
    assert worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
        [".venv/bin/node", "--version"], repo
    ) == ([".venv/bin/node", "--version"], ())
    # Traversal escapes never resolve to a trusted executable.
    assert worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
        ["../evil/.venv/bin/ruff", "check"], repo
    ) == (["../evil/.venv/bin/ruff", "check"], ())
    # A missing executable is not fabricated; the head passes through.
    assert worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
        [".venv/bin/mypy", "src"], repo
    ) == ([".venv/bin/mypy", "src"], ())


def test_bare_python_heads_resolve_to_trusted_coordinator_interpreter() -> None:
    """NF-2026-00448: ``python``/``python3``/``python3.NN`` validation heads
    resolve directly to ``sys.executable`` -- the credential-free validation
    PATH does not reliably expose a working bare ``python3``. Explicit
    relative and absolute interpreter declarations are untouched here."""
    for head in ("python", "python3", "python3.11", "python3.9"):
        assert worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            [head, "-c", "pass"]
        ) == ([sys.executable, "-c", "pass"], ())
    # Near-misses never match the bare-interpreter regex.
    for unmatched in ("python2", "pythonic", "python3.11.2", "python33"):
        assert worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            [unmatched, "-c", "pass"]
        ) == ([unmatched, "-c", "pass"], ())
    # An absolute interpreter declaration keeps its existing fail-closed rule
    # (passed through byte-for-byte, never rewritten).
    assert worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
        ["/usr/bin/python3", "-c", "pass"]
    ) == (["/usr/bin/python3", "-c", "pass"], ())
    # A relative interpreter declaration with a path separator also keeps its
    # existing fail-closed rule: it is resolved (or left untouched) by the
    # repo-relative trusted-executable path, never by the bare-head regex.
    assert worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
        [".venv/bin/python3", "-c", "pass"]
    ) == ([".venv/bin/python3", "-c", "pass"], ())


@pytest.mark.skipif(os.name == "nt", reason="POSIX venv layout")
def test_bare_python_module_mypy_uses_trusted_executable_and_preserves_args(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    venv_python = bin_dir / "python"
    shutil.copyfile(sys.executable, venv_python)
    venv_python.chmod(0o755)
    mypy = bin_dir / "mypy"
    mypy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(mypy, 0o755)

    declared = ["python3", "-m", "mypy", "--strict", "src/example.py"]
    executed, roots = (
        worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            declared, tmp_path
        )
    )

    assert executed == [
        str(venv_python),
        "-P",
        "-m",
        "mypy",
        "--strict",
        "src/example.py",
    ]
    assert roots == ((tmp_path / ".venv").resolve(),)
    assert executed[4:] == declared[3:]


@pytest.mark.skipif(os.name == "nt", reason="POSIX venv layout")
def test_python_module_mypy_rewrite_is_exact_and_preserves_existing_rules(
    tmp_path: Path,
) -> None:
    root = tmp_path / ".venv"
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True)
    venv_python = bin_dir / "python"
    shutil.copyfile(sys.executable, venv_python)
    venv_python.chmod(0o755)
    mypy = bin_dir / "mypy"
    mypy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    mypy.chmod(0o755)

    resolved = (
        ["/usr/bin/python3", "-m", "mypy", "src"],
        [".venv/bin/python3", "-m", "mypy", "src"],
    )
    for declared in resolved:
        assert worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            list(declared), tmp_path
        ) == ([str(venv_python), "-P", "-m", "mypy", "src"], (root.resolve(),))

    unsupported = ["python2", "-m", "mypy", "src"]
    assert worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
        unsupported, tmp_path
    ) == (unsupported, ())

    for tail in (("-m", "mypy.api", "src"), ("-mypy", "src")):
        declared = ["python3", *tail]
        assert worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
            declared, tmp_path
        ) == ([sys.executable, *declared[1:]], ())


def test_bare_python_module_mypy_falls_back_without_trusted_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        worker_workspace,
        "_trusted_validation_runtime_roots",
        lambda _repo: (tmp_path / "missing-venv",),
    )
    assert worker_workspace._normalize_trusted_validation_executable_argv_with_roots(
        ["python3", "-m", "mypy", "src"], tmp_path
    ) == ([sys.executable, "-P", "-m", "mypy", "src"], ())


@pytest.mark.skipif(os.name == "nt", reason="POSIX venv layout")
@pytest.mark.skipif(
    worker_workspace.landlock_abi_version() < 1,
    reason="Landlock is not supported by this kernel",
)
@pytest.mark.skipif(
    os.environ.get("GITHUB_ACTIONS") == "true"
    or worker_workspace.nested_sandbox_requires_host_boundary(),
    reason="The current host boundary cannot execute nested Landlock validations",
)
def test_run_validations_declared_vs_executed_relative_venv_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    """Keep declared and executed argv distinct after trusted-path rewriting."""
    bin_dir = repo / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    ruff = bin_dir / "ruff"
    ruff.write_text("#!/bin/sh\necho ran-canonical-ruff\nexit 0\n", encoding="utf-8")
    os.chmod(ruff, 0o755)
    expected_executable = ruff.resolve()

    workspace = _workspace(monkeypatch, tmp_path, repo, "declared-vs-executed-ruff")
    try:
        (result,) = worker_workspace.run_validations(
            workspace, [".venv/bin/ruff check read/input.txt"]
        )
        assert result["returncode"] == 0, result["stderr_tail"]
        assert result["declared_argv"] == [
            ".venv/bin/ruff",
            "check",
            "read/input.txt",
        ]
        assert result["executed_argv"] == [
            str(expected_executable),
            "check",
            "read/input.txt",
        ]
        assert result["argv"] == result["executed_argv"]
        assert result["argv_rewritten"] is True
        assert "ran-canonical-ruff" in result["stdout_tail"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.skipif(os.name == "nt", reason="POSIX chmod metadata semantics")
def test_probe_metadata_capable_dir_rejects_chmod_hostile_filesystem(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Root cause A: the metadata probe must reject a scratch root whose
    filesystem cannot honour the chmod git init performs on .git/config.lock.

    NF-2026-00841: both the descriptor and the path form are denied here, so
    the rejection still proves a genuinely metadata-hostile root rather than
    merely that one of the two spellings was refused.
    """
    good = tmp_path / "ok"
    good.mkdir()
    assert worker_workspace._probe_metadata_capable_dir(good) is True

    def _deny_chmod(_target: object, _mode: int, *args: object, **kwargs: object) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(worker_workspace.os, "chmod", _deny_chmod)
    monkeypatch.setattr(worker_workspace.os, "fchmod", _deny_chmod)
    assert worker_workspace._probe_metadata_capable_dir(good) is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX chmod metadata semantics")
def test_probe_metadata_capable_dir_requests_mode_through_its_own_descriptor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """NF-2026-00841: the POSIX probe mutates the descriptor it just created.

    The seccomp metadata broker authenticates a brokered ``fchmod`` by inode
    through ``/proc/<pid>/fd/<n>``, while the path form is matched lexically
    against the resolved scratch root in ``_metadata_broker_verify_target``.
    Pinning the descriptor form keeps a request-owned scratch probe -- the same
    metadata capability git's own ``.git/config.lock`` chmod needs -- from
    being refused as ``metadata_broker_outside_scratch`` only because the
    caller's TMPDIR string and the broker's resolved scratch root spell the
    same directory differently. The probe stays self-cleaning either way.
    """
    good = tmp_path / "ok"
    good.mkdir()

    def _reject_path_form(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("POSIX metadata probe must not use the path form")

    monkeypatch.setattr(worker_workspace.os, "chmod", _reject_path_form)
    assert worker_workspace._probe_metadata_capable_dir(good) is True
    assert list(good.iterdir()) == []


def test_windows_exec_probe_executes_private_native_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []
    comspec = tmp_path / "cmd.exe"
    executable_payload = b"fake\nportable\nexecutable"
    comspec.write_bytes(executable_payload)

    def _run(argv, **kwargs):
        assert Path(argv[0]).read_bytes() == executable_payload
        calls.append((list(argv), dict(kwargs["env"])))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(worker_workspace.sys, "platform", "win32")
    monkeypatch.setenv("COMSPEC", str(comspec))
    monkeypatch.setattr(worker_workspace.subprocess, "run", _run)

    assert worker_workspace._probe_exec_capable_dir(tmp_path) is True
    argv, env = calls[0]
    assert argv[0].endswith(".exe")
    assert argv[1:] == ["/d", "/c", "exit 0"]
    assert env["COMSPEC"] == str(comspec)
    assert list(tmp_path.iterdir()) == [comspec]


def test_windows_metadata_probe_uses_atomic_replace_not_posix_chmod(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(worker_workspace.sys, "platform", "win32")
    monkeypatch.setattr(
        worker_workspace.os,
        "chmod",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Windows metadata probe must not require chmod")
        ),
    )

    assert worker_workspace._probe_metadata_capable_dir(tmp_path) is True
    assert list(tmp_path.iterdir()) == []


def test_windows_scratch_prefers_repo_local_temp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = _bare_workspace(tmp_path, "windows-private-home")
    fallback = tmp_path / "global-temp"
    fallback.mkdir()
    monkeypatch.setattr(worker_workspace, "is_windows", lambda: True)
    monkeypatch.delenv(
        worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, raising=False
    )
    monkeypatch.setattr(
        worker_workspace, "_DEFAULT_EXEC_SCRATCH_ROOTS", (fallback,)
    )
    monkeypatch.setattr(
        worker_workspace, "_probe_exec_capable_dir", lambda _directory: True
    )
    monkeypatch.setattr(
        worker_workspace, "_probe_metadata_capable_dir", lambda _directory: True
    )

    scratch = worker_workspace.provision_validation_exec_scratch(workspace)
    try:
        assert scratch.parent == (
            workspace.repo / ".aiworkhub" / "temp" / "validation"
        ).resolve()
    finally:
        worker_workspace.cleanup_validation_exec_scratch(scratch)


def test_empty_validation_never_provisions_exec_scratch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = _bare_workspace(tmp_path, "empty-validation-no-scratch")
    monkeypatch.setattr(
        worker_workspace,
        "provision_validation_exec_scratch",
        lambda _workspace: (_ for _ in ()).throw(
            AssertionError("empty validation must not provision scratch")
        ),
    )

    assert worker_workspace.run_validations(workspace, []) == []


def _metadata_hostile_scratch_setup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, temp_root: Path, hostile: Path
) -> worker_workspace.WorkerWorkspace:
    """Repository temp root at ``temp_root``; ``hostile`` rejects metadata.

    The out-of-repository default roots are offered too, so a test proves they
    are never used as a fallback (NF-2026-02004: nothing outside the repo).
    """
    monkeypatch.setattr(worker_workspace, "is_windows", lambda: False)
    outside = tmp_path / "tmp-like"
    for directory in (temp_root, hostile, outside):
        directory.mkdir(exist_ok=True)
    monkeypatch.delenv(worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, raising=False)
    monkeypatch.setenv(worker_workspace.TEMP_ROOT_ENV, str(temp_root))
    monkeypatch.setattr(
        worker_workspace, "_DEFAULT_EXEC_SCRATCH_ROOTS", (hostile, outside)
    )
    monkeypatch.setattr(worker_workspace, "_probe_exec_capable_dir", lambda _d: True)
    monkeypatch.setattr(
        worker_workspace,
        "_probe_metadata_capable_dir",
        lambda directory: not worker_workspace._path_is_relative_to(
            directory.resolve(), hostile.resolve()
        ),
    )
    return _bare_workspace(tmp_path, "scratch-meta")


def test_provision_validation_exec_scratch_prefers_capable_in_repo_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A capable repository temp root is chosen over every default root."""
    temp_root = tmp_path / "repo-temp"
    hostile = tmp_path / "shm-like"
    workspace = _metadata_hostile_scratch_setup(monkeypatch, tmp_path, temp_root, hostile)
    scratch = worker_workspace.provision_validation_exec_scratch(workspace)
    try:
        assert worker_workspace._path_is_relative_to(
            scratch.resolve(), (temp_root / "validation").resolve()
        )
        assert not worker_workspace._path_is_relative_to(
            scratch.resolve(), hostile.resolve()
        )
    finally:
        worker_workspace.cleanup_validation_exec_scratch(scratch)


def test_provision_validation_exec_scratch_fails_closed_on_metadata_hostile_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A /dev/shm-like in-repo root that execs but rejects metadata fails
    closed with the exact code -- never falling back outside the repository --
    and the rejected candidate leaves no scratch directory behind."""
    hostile = tmp_path / "shm-like"
    workspace = _metadata_hostile_scratch_setup(monkeypatch, tmp_path, hostile, hostile)
    with pytest.raises(worker_workspace.WorkspaceError) as exc:
        worker_workspace.provision_validation_exec_scratch(workspace)
    validation_root = worker_workspace.configured_temp_root(tmp_path) / "validation"
    assert str(exc.value) == (
        f"validation_exec_scratch_unavailable:{validation_root}:no_metadata"
    )
    for root in (hostile, tmp_path / "tmp-like"):
        assert not any(
            path.name.startswith(worker_workspace._EXEC_SCRATCH_NAME_PREFIX)
            or path.name.startswith("vx_")
            for path in root.rglob("*")
        )


def test_provision_validation_exec_scratch_fails_closed_without_metadata_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(worker_workspace.sys, "platform", "linux")
    only = tmp_path / "only"
    only.mkdir()
    monkeypatch.delenv(worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, raising=False)
    monkeypatch.setattr(worker_workspace, "_DEFAULT_EXEC_SCRATCH_ROOTS", (only,))
    monkeypatch.setattr(worker_workspace, "_probe_exec_capable_dir", lambda _d: True)
    monkeypatch.setattr(worker_workspace, "_probe_metadata_capable_dir", lambda _d: False)
    workspace = _bare_workspace(tmp_path, "scratch-none")
    with pytest.raises(
        worker_workspace.WorkspaceError, match="validation_exec_scratch_unavailable"
    ) as caught:
        worker_workspace.provision_validation_exec_scratch(workspace)
    assert "no_metadata" in str(caught.value)
    # Fail-closed: no half-provisioned scratch directory is left behind.
    assert list(only.iterdir()) == []


def test_run_validations_classifies_scratch_chmod_denial_as_environment_blocked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """NF-2026-00458: an outer-sandbox EPERM/chmod denial on every exec-scratch
    candidate must terminalize as the recoverable
    ``validation_environment_blocked`` state -- never an untyped
    ``WorkspaceError`` a caller cannot distinguish from a genuine candidate
    gate failure. No candidate command has run yet, so ``results`` is empty."""
    monkeypatch.setattr(worker_workspace.sys, "platform", "linux")
    only = tmp_path / "only"
    only.mkdir()
    monkeypatch.delenv(worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, raising=False)
    monkeypatch.setattr(worker_workspace, "_DEFAULT_EXEC_SCRATCH_ROOTS", (only,))
    monkeypatch.setattr(worker_workspace, "_probe_exec_capable_dir", lambda _d: True)
    monkeypatch.setattr(worker_workspace, "_probe_metadata_capable_dir", lambda _d: False)
    workspace = _bare_workspace(tmp_path, "scratch-blocked")
    with pytest.raises(worker_workspace.ValidationEnvironmentBlocked) as caught:
        worker_workspace.run_validations(
            workspace,
            ["echo ok"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )
    assert caught.value.terminal_state == worker_workspace.VALIDATION_ENVIRONMENT_BLOCKED
    assert caught.value.restriction == "refused_chmod"
    assert caught.value.recoverable is True
    assert caught.value.requires_supersede is False
    assert caught.value.results == []


@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_provisioned_scratch_supports_git_init(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """End-to-end: the provisioned scratch (selected via the real metadata
    probe) is git-init-capable in a pytest temp dir, without granting broader
    repository write authority."""
    root = tmp_path / "scratch-root"
    root.mkdir()
    monkeypatch.setenv(worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, str(root))
    monkeypatch.setattr(worker_workspace, "_DEFAULT_EXEC_SCRATCH_ROOTS", (root,))
    # Exercise the real metadata probe; only the exec probe is stubbed so the
    # test does not depend on the exec-capability of the test filesystem.
    monkeypatch.setattr(worker_workspace, "_probe_exec_capable_dir", lambda _d: True)
    workspace = _bare_workspace(tmp_path, "scratch-git")
    scratch = worker_workspace.provision_validation_exec_scratch(workspace)
    try:
        assert worker_workspace._path_is_relative_to(scratch.resolve(), root.resolve())
        target = scratch / "repo"
        result = _git(scratch, "init", "-q", str(target))
        assert result.returncode == 0, result.stderr
        assert (target / ".git").is_dir()
    finally:
        worker_workspace.cleanup_validation_exec_scratch(scratch)


class TestCopyOne:
    @staticmethod
    def test_copies_bytes(tmp_path: Path) -> None:
        src = tmp_path / "src"
        src.write_bytes(b"hello")
        dst = tmp_path / "dst"
        worker_workspace._copy_one(src, dst)
        assert dst.read_bytes() == b"hello"

    @staticmethod
    @pytest.mark.skipif(os.name == "nt", reason="POSIX executable mode semantics")
    def test_executable_mode(tmp_path: Path) -> None:
        src = tmp_path / "src"
        src.write_bytes(b"#!/bin/sh\necho hi\n")
        src.chmod(0o755)
        dst = tmp_path / "dst"
        worker_workspace._copy_one(src, dst)
        st = os.stat(dst)
        assert stat.S_IMODE(st.st_mode) == 0o755

    @staticmethod
    def test_existing_destination(tmp_path: Path) -> None:
        src = tmp_path / "src"
        src.write_bytes(b"new")
        dst = tmp_path / "dst"
        dst.write_bytes(b"old")
        worker_workspace._copy_one(src, dst)
        assert dst.read_bytes() == b"new"

    @staticmethod
    def test_hardlink_safety(tmp_path: Path) -> None:
        if not hasattr(os, "link"):
            pytest.skip("os.link not available")
        src = tmp_path / "src"
        src.write_bytes(b"content")
        dst = tmp_path / "dst"
        dst.write_bytes(b"initial")
        link = tmp_path / "link"
        os.link(dst, link)
        worker_workspace._copy_one(src, dst)
        assert dst.read_bytes() == b"content"
        assert link.read_bytes() == b"initial"

    @staticmethod
    def test_source_symlink_fails(
        tmp_path: Path, make_symlink: Callable[[Path, Path], None]
    ) -> None:
        if not hasattr(os, "symlink"):
            pytest.skip("os.symlink not available")
        src = tmp_path / "src"
        src.write_bytes(b"x")
        sym = tmp_path / "sym"
        make_symlink(src, sym)
        with pytest.raises(worker_workspace.WorkspaceError, match="symlink_seed_forbidden"):
            worker_workspace._copy_one(sym, tmp_path / "dst")

    @staticmethod
    def test_destination_symlink_fails(
        tmp_path: Path, make_symlink: Callable[[Path, Path], None]
    ) -> None:
        if not hasattr(os, "symlink"):
            pytest.skip("os.symlink not available")
        src = tmp_path / "src"
        src.write_bytes(b"x")
        dst = tmp_path / "dst"
        make_symlink(src, dst)
        with pytest.raises(worker_workspace.WorkspaceError, match="destination_symlink_forbidden"):
            worker_workspace._copy_one(src, dst)

    @staticmethod
    def test_nonregular_source_fails(tmp_path: Path) -> None:
        # FIFO: skip if unsupported, always retain directory coverage
        if hasattr(os, "mkfifo"):
            fifo = tmp_path / "fifo"
            os.mkfifo(fifo)
            with pytest.raises(worker_workspace.WorkspaceError, match="non_regular_seed_forbidden"):
                worker_workspace._copy_one(fifo, tmp_path / "dst")
        dir_ = tmp_path / "dir"
        dir_.mkdir()
        with pytest.raises(worker_workspace.WorkspaceError, match="non_regular_seed_forbidden"):
            worker_workspace._copy_one(dir_, tmp_path / "dst")

    @staticmethod
    def test_failure_cleanup(tmp_path: Path) -> None:
        src = tmp_path / "src"
        src.write_bytes(b"data")
        dst_dir = tmp_path / "dst_dir"
        dst_dir.mkdir()
        dst = dst_dir / "dst"
        dst.mkdir()
        with pytest.raises(OSError):  # os.replace on a directory
            worker_workspace._copy_one(src, dst)
        remaining = list(dst_dir.iterdir())
        assert [p.name for p in remaining if not p.is_symlink()] == ["dst"]

    @staticmethod
    def test_nested_parent(tmp_path: Path) -> None:
        """_copy_one creates nested parent directories when needed."""
        src = tmp_path / "src"
        src.write_bytes(b"nested")
        dst = tmp_path / "a" / "b" / "c"
        worker_workspace._copy_one(src, dst)
        assert dst.read_bytes() == b"nested"

    @staticmethod
    def test_partial_write(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Complete-write loop handles partial os.write returns."""
        src = tmp_path / "src"
        src.write_bytes(b"x" * 8192)
        dst = tmp_path / "dst"

        orig_write = os.write
        call_count = [0]

        def partial_write(fd: int, data: bytes) -> int:
            call_count[0] += 1
            if call_count[0] == 1 and len(data) > 1:
                return orig_write(fd, data[:1])  # write 1 byte on first call
            return orig_write(fd, data)

        monkeypatch.setattr(os, "write", partial_write)
        worker_workspace._copy_one(src, dst)
        assert dst.read_bytes() == b"x" * 8192
        assert call_count[0] >= 2  # at least one retry


# ---------------------------------------------------------------------------
# NF128: candidate pytest wrapper helpers and run_validations integration
# ---------------------------------------------------------------------------


class TestCandidatePytestWrapperCommand:
    @staticmethod
    def test_exact_candidate_pytest_wrapper_is_recognized() -> None:
        """python3 tools/candidate_pytest.py tests/ -- exact match"""
        assert worker_workspace._is_candidate_pytest_wrapper_command(
            ["python3", "tools/candidate_pytest.py", "tests/"]
        ) is True

    @staticmethod
    def test_candidate_pytest_wrapper_with_extra_args() -> None:
        assert worker_workspace._is_candidate_pytest_wrapper_command(
            ["python3", "tools/candidate_pytest.py", "-v", "-k", "test_x"]
        ) is True


class TestCandidatePytestWrapperNearMatchesFailClosed:
    @staticmethod
    def test_python_not_python3_rejected() -> None:
        """python (not python3) fails closed"""
        assert worker_workspace._is_candidate_pytest_wrapper_command(
            ["python", "tools/candidate_pytest.py", "tests/"]
        ) is False

    @staticmethod
    def test_python3_11_rejected() -> None:
        """python3.11 fails closed -- only exact python3"""
        assert worker_workspace._is_candidate_pytest_wrapper_command(
            ["python3.11", "tools/candidate_pytest.py", "tests/"]
        ) is False

    @staticmethod
    def test_absolute_wrapper_path_rejected() -> None:
        assert worker_workspace._is_candidate_pytest_wrapper_command(
            ["python3", "/abs/tools/candidate_pytest.py"]
        ) is False

    @staticmethod
    def test_relative_with_extra_components_rejected() -> None:
        assert worker_workspace._is_candidate_pytest_wrapper_command(
            ["python3", "scripts/tools/candidate_pytest.py"]
        ) is False

    @staticmethod
    def test_short_argv_rejected() -> None:
        assert worker_workspace._is_candidate_pytest_wrapper_command([]) is False
        assert worker_workspace._is_candidate_pytest_wrapper_command(["python3"]) is False

    @staticmethod
    def test_pytest_plain_not_misclassified() -> None:
        """Ordinary pytest is never classified as candidate"""
        assert worker_workspace._is_candidate_pytest_wrapper_command(
            ["pytest", "tests/"]
        ) is False

    @staticmethod
    def test_python3_m_pytest_not_misclassified() -> None:
        """python3 -m pytest is never classified as candidate"""
        assert worker_workspace._is_candidate_pytest_wrapper_command(
            ["python3", "-m", "pytest"]
        ) is False


class TestResolveCandidatePytestWrapper:
    @staticmethod
    def test_resolves_valid_regular_wrapper_file(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tools_dir = tmp_path / "tools"
        tools_dir.mkdir()
        wrapper = tools_dir / "candidate_pytest.py"
        wrapper.write_text("# candidate wrapper\nimport pytest\n", encoding="utf-8")
        resolved, entry = worker_workspace._resolve_candidate_pytest_wrapper(tmp_path)
        assert resolved == wrapper.resolve()
        assert entry["name"] == "aiworkhub_candidate_pytest_wrapper"
        assert entry["spec"] is not None

    @staticmethod
    def test_missing_wrapper_raises(tmp_path: Path) -> None:
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="candidate_pytest_wrapper_unavailable",
        ):
            worker_workspace._resolve_candidate_pytest_wrapper(tmp_path)

    @staticmethod
    def test_symlink_wrapper_rejected(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        make_symlink: Callable[[Path, Path], None],
    ) -> None:
        if not hasattr(os, "symlink"):
            pytest.skip("os.symlink not available")
        tools_dir = tmp_path / "tools"
        tools_dir.mkdir()
        real_wrapper = tmp_path / "real_candidate_pytest.py"
        real_wrapper.write_text("# real wrapper\n", encoding="utf-8")
        symlink_wrapper = tools_dir / "candidate_pytest.py"
        make_symlink(real_wrapper, symlink_wrapper)
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="candidate_pytest_wrapper_symlink_forbidden",
        ):
            worker_workspace._resolve_candidate_pytest_wrapper(tmp_path)

    @staticmethod
    def test_directory_not_regular_file_rejected(tmp_path: Path) -> None:
        tools_dir = tmp_path / "tools"
        tools_dir.mkdir()
        dir_wrapper = tools_dir / "candidate_pytest.py"
        dir_wrapper.mkdir()
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="candidate_pytest_wrapper_not_regular",
        ):
            worker_workspace._resolve_candidate_pytest_wrapper(tmp_path)

    @staticmethod
    @pytest.mark.skipif(os.name == "nt", reason="POSIX owner/mode semantics")
    def test_world_writable_wrapper_rejected(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tools_dir = tmp_path / "tools"
        tools_dir.mkdir()
        wrapper = tools_dir / "candidate_pytest.py"
        wrapper.write_text("# wrapper\n", encoding="utf-8")
        wrapper.chmod(0o666)  # world-writable
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="candidate_pytest_wrapper_world_writable",
        ):
            worker_workspace._resolve_candidate_pytest_wrapper(tmp_path)

    @staticmethod
    def test_wrong_owner_rejected_posix(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if os.name == "nt":
            pytest.skip("POSIX owner semantics")
        tools_dir = tmp_path / "tools"
        tools_dir.mkdir()
        wrapper = tools_dir / "candidate_pytest.py"
        wrapper.write_text("# wrapper\n", encoding="utf-8")
        # Capture the real uid and original function before monkeypatching
        # so the lambda does not recursively call the patched os.getuid.
        _real_getuid = os.getuid
        real_uid = _real_getuid()
        monkeypatch.setattr(os, "getuid", lambda _real=_real_getuid: _real() + 1)
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="candidate_pytest_wrapper_untrusted_owner",
        ):
            worker_workspace._resolve_candidate_pytest_wrapper(tmp_path)


class TestCandidatePytestWrapperModuleInstallUninstall:
    @staticmethod
    def test_install_and_uninstall_restores_sys_modules(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tools_dir = tmp_path / "tools"
        tools_dir.mkdir()
        wrapper = tools_dir / "candidate_pytest.py"
        wrapper.write_text("# wrapper\n", encoding="utf-8")
        _resolved, entry = worker_workspace._resolve_candidate_pytest_wrapper(tmp_path)
        module_name = entry["name"]
        # Ensure not already present
        assert module_name not in sys.modules
        worker_workspace._install_candidate_pytest_wrapper_module(entry)
        assert module_name in sys.modules
        worker_workspace._uninstall_candidate_pytest_wrapper_module(entry)
        assert module_name not in sys.modules

    @staticmethod
    def test_uninstall_none_is_noop() -> None:
        """_uninstall_candidate_pytest_wrapper_module(None) does not raise"""
        worker_workspace._uninstall_candidate_pytest_wrapper_module(None)

    @staticmethod
    def test_double_install_raises(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tools_dir = tmp_path / "tools"
        tools_dir.mkdir()
        wrapper = tools_dir / "candidate_pytest.py"
        wrapper.write_text("# wrapper\n", encoding="utf-8")
        _resolved, entry = worker_workspace._resolve_candidate_pytest_wrapper(tmp_path)
        try:
            worker_workspace._install_candidate_pytest_wrapper_module(entry)
            with pytest.raises(
                worker_workspace.WorkspaceError,
                match="candidate_pytest_wrapper_module_conflict",
            ):
                worker_workspace._install_candidate_pytest_wrapper_module(entry)
        finally:
            worker_workspace._uninstall_candidate_pytest_wrapper_module(entry)


def _preprovisioned_private_home(tmp_path: Path) -> Path:
    """Truthful landlock-style home: owner-private, with a private ``tmp``.

    Under the landlock backend ``run_validations`` verifies (fail-closed) that
    ``workspace.home`` and ``workspace.home/tmp`` are already-provisioned,
    owner-private directories. A real ``create_workspace`` provides them; the
    regression fixtures below constructed ``WorkerWorkspace(home=tmp_path)``
    directly and therefore passed only under bubblewrap. Preprovisioning the
    directories here makes the fixtures backend-truthful without weakening the
    production verification.
    """
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    (home / "tmp").mkdir(mode=0o700)
    return home


class TestFocusedRegressionExercisesCandidate:
    """Integration tests for run_validations with candidate pytest wrapper."""

    @staticmethod
    def test_candidate_wrapper_gets_candidate_first_pythonpath(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """NF128: exact candidate wrapper PYTHONPATH = declared first, pytest last."""
        # 1. Create workspace BEFORE monkeypatching subprocess
        workspace = worker_workspace.WorkerWorkspace(
            request_id="nf128-candidate-py-order",
            repo=tmp_path,
            path=tmp_path,
            home=_preprovisioned_private_home(tmp_path),
            allowed_writes=(),
            parent_baseline={},
            workspace_baseline={},
        )

        # 2. Create the wrapper file and a declared PYTHONPATH component
        tools_dir = tmp_path / "tools"
        tools_dir.mkdir()
        wrapper = tools_dir / "candidate_pytest.py"
        wrapper.write_text("import pytest\n", encoding="utf-8")
        src_dir = tmp_path / "src"
        src_dir.mkdir()

        # 3. Pre-create a tmp scratch
        scratch_dir = tmp_path / "scratch"
        scratch_dir.mkdir(mode=0o700)

        # 4. Mock provision/cleanup to use the pre-created scratch
        monkeypatch.setattr(
            worker_workspace,
            "provision_validation_exec_scratch",
            lambda _ws, **_: scratch_dir,
        )
        cleanup_called = [False]

        def _fake_cleanup(p: Path | None) -> None:
            cleanup_called[0] = True

        monkeypatch.setattr(
            worker_workspace,
            "cleanup_validation_exec_scratch",
            _fake_cleanup,
        )

        # 5. Mock resolve_trusted_pytest_runtime_root to a real tmp_path
        pytest_root = tmp_path / "pytest_site"
        pytest_root.mkdir()
        monkeypatch.setattr(
            worker_workspace,
            "resolve_trusted_pytest_runtime_root",
            lambda: pytest_root,
        )

        # 6. Mock _approved_pythonpath_site to accept only that exact root
        def _approved_site(component: str) -> Path:
            c = Path(component)
            if c == pytest_root:
                return pytest_root
            raise worker_workspace.WorkspaceError(
                f"validation_pythonpath_absolute_component_forbidden:{component}"
            )

        monkeypatch.setattr(
            worker_workspace,
            "_approved_pythonpath_site",
            _approved_site,
        )

        # 7. Mock resolve_validation_pythonpath to capture effective_components
        #    order without asserting sandbox-virtualized values.
        captured_components: tuple[str, ...] | None = None

        from collections.abc import Callable as _Callable
        _orig_resolve = worker_workspace.resolve_validation_pythonpath

        def _capture_resolve(
            ws: worker_workspace.WorkerWorkspace,
            backend: str,
            components: tuple[str, ...],
        ) -> str:
            nonlocal captured_components
            captured_components = components
            return _orig_resolve(ws, backend, components)

        monkeypatch.setattr(
            worker_workspace,
            "resolve_validation_pythonpath",
            _capture_resolve,
        )

        # 8. Capture subprocess.run only around run_validations
        captured_env: dict[str, str] | None = None

        orig_run = worker_workspace.subprocess.run

        def _capture_run(argv, **kwargs):
            nonlocal captured_env
            captured_env = dict(kwargs.get("env", {}))
            return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

        monkeypatch.setattr(worker_workspace.subprocess, "run", _capture_run)

        try:
            results = worker_workspace.run_validations(
                workspace,
                ["PYTHONPATH=src python3 tools/candidate_pytest.py tests/"],
                backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
                adapter_id="glm_vscode_lm",
            )
            assert len(results) == 1
            assert results[0]["returncode"] == 0
            assert captured_components is not None, (
                "resolve_validation_pythonpath was not called"
            )
            # Candidate: declared components first, trusted pytest last.
            assert len(captured_components) >= 2
            assert captured_components[0] == 'src', (
                f"declared 'src' expected first, got {captured_components}"
            )
            assert captured_components[-1] == str(pytest_root), (
                f"pytest root expected last, got {captured_components}"
            )
        finally:
            # Restore subprocess.run before cleanup
            monkeypatch.setattr(worker_workspace.subprocess, "run", orig_run)
            assert cleanup_called[0] is True

    @staticmethod
    def test_ordinary_pytest_keeps_trusted_pythonpath_before_candidate(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Pytest keeps trusted runtime first, then sandboxed candidate imports."""
        workspace = worker_workspace.WorkerWorkspace(
            request_id="nf128-ordinary-py-order",
            repo=tmp_path,
            path=tmp_path,
            home=_preprovisioned_private_home(tmp_path),
            allowed_writes=(),
            parent_baseline={},
            workspace_baseline={},
        )

        # Create a declared PYTHONPATH component
        src_dir = tmp_path / "src"
        src_dir.mkdir()

        scratch_dir = tmp_path / "scratch"
        scratch_dir.mkdir(mode=0o700)

        monkeypatch.setattr(
            worker_workspace,
            "provision_validation_exec_scratch",
            lambda _ws, **_: scratch_dir,
        )
        monkeypatch.setattr(
            worker_workspace,
            "cleanup_validation_exec_scratch",
            lambda _p: None,
        )

        pytest_root = tmp_path / "pytest_site"
        pytest_root.mkdir()
        monkeypatch.setattr(
            worker_workspace,
            "resolve_trusted_pytest_runtime_root",
            lambda: pytest_root,
        )
        # Pin the canonical executable/interpreter authority to this test's
        # synthetic trusted root.  Otherwise the focused PYTHONPATH test also
        # inherits host-venv ownership/mode policy (GitHub toolcache is 0777).
        monkeypatch.setattr(
            worker_workspace,
            "_resolve_trusted_validation_executable",
            lambda name, repo=None: worker_workspace.TrustedValidationExecutable(
                path=pytest_root / name,
                root=pytest_root,
            ),
        )
        monkeypatch.setattr(
            worker_workspace,
            "_resolve_trusted_validation_root_interpreter",
            lambda preferred_root, repo=None: worker_workspace.TrustedValidationExecutable(
                path=Path(worker_workspace.sys.executable),
                root=pytest_root,
            ),
        )

        def _approved_site(component: str) -> Path:
            c = Path(component)
            if c == pytest_root:
                return pytest_root
            raise worker_workspace.WorkspaceError(
                f"validation_pythonpath_absolute_component_forbidden:{component}"
            )

        monkeypatch.setattr(
            worker_workspace,
            "_approved_pythonpath_site",
            _approved_site,
        )

        # Mock resolve_validation_pythonpath to capture effective_components
        # order without asserting sandbox-virtualized values.
        captured_components: tuple[str, ...] | None = None

        _orig_resolve = worker_workspace.resolve_validation_pythonpath

        def _capture_resolve(
            ws: worker_workspace.WorkerWorkspace,
            backend: str,
            components: tuple[str, ...],
        ) -> str:
            nonlocal captured_components
            captured_components = components
            return _orig_resolve(ws, backend, components)

        monkeypatch.setattr(
            worker_workspace,
            "resolve_validation_pythonpath",
            _capture_resolve,
        )

        captured_env: dict[str, str] | None = None

        orig_run = worker_workspace.subprocess.run

        def _capture_run(argv, **kwargs):
            nonlocal captured_env
            captured_env = dict(kwargs.get("env", {}))
            return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

        monkeypatch.setattr(worker_workspace.subprocess, "run", _capture_run)

        try:
            results = worker_workspace.run_validations(
                workspace,
                ["PYTHONPATH=src pytest tests/"],
                backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
                adapter_id="glm_vscode_lm",
            )
            assert len(results) == 1
            assert results[0]["returncode"] == 0
            assert captured_components is not None, (
                "resolve_validation_pythonpath was not called"
            )
            # The canonical validator runtime wins import precedence, while
            # candidate project/root imports remain available behind it inside
            # the already-confined pytest execution sandbox.
            assert captured_components == (str(pytest_root), "src", ".")
            assert results[0]["env_override"]["dropped_candidate_components"] == []
            assert (
                results[0]["env_override"]["retained_for"]
                == "trusted_pytest_runtime_and_candidate_imports"
            )
        finally:
            monkeypatch.setattr(worker_workspace.subprocess, "run", orig_run)

    @staticmethod
    def test_near_match_candidate_falls_through_to_ordinary_pytest(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """python tools/candidate_pytest.py is NOT a candidate wrapper."""
        workspace = worker_workspace.WorkerWorkspace(
            request_id="nf128-near-fallthrough",
            repo=tmp_path,
            path=tmp_path,
            home=_preprovisioned_private_home(tmp_path),
            allowed_writes=(),
            parent_baseline={},
            workspace_baseline={},
        )

        scratch_dir = tmp_path / "scratch"
        scratch_dir.mkdir(mode=0o700)

        monkeypatch.setattr(
            worker_workspace,
            "provision_validation_exec_scratch",
            lambda _ws, **_: scratch_dir,
        )
        monkeypatch.setattr(
            worker_workspace,
            "cleanup_validation_exec_scratch",
            lambda _p: None,
        )

        pytest_root = tmp_path / "pytest_site"
        pytest_root.mkdir()
        monkeypatch.setattr(
            worker_workspace,
            "resolve_trusted_pytest_runtime_root",
            lambda: pytest_root,
        )

        def _approved_site(component: str) -> Path:
            c = Path(component)
            if c == pytest_root:
                return pytest_root
            raise worker_workspace.WorkspaceError(
                f"validation_pythonpath_absolute_component_forbidden:{component}"
            )

        monkeypatch.setattr(
            worker_workspace,
            "_approved_pythonpath_site",
            _approved_site,
        )

        captured_env: dict[str, str] | None = None

        orig_run = worker_workspace.subprocess.run

        def _capture_run(argv, **kwargs):
            nonlocal captured_env
            captured_env = dict(kwargs.get("env", {}))
            return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

        monkeypatch.setattr(worker_workspace.subprocess, "run", _capture_run)

        try:
            # "python" not "python3" -> not candidate, but also not "pytest" bare
            # so _is_pytest_validation_command won't match either.  The command
            # runs as-is with no PYTHONPATH overlay.
            results = worker_workspace.run_validations(
                workspace,
                ["python tools/candidate_pytest.py tests/"],
                backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
                adapter_id="glm_vscode_lm",
            )
            assert len(results) == 1
            # No PYTHONPATH because neither candidate nor pytest matched
            assert captured_env is not None
            assert "PYTHONPATH" not in captured_env
        finally:
            monkeypatch.setattr(worker_workspace.subprocess, "run", orig_run)

    @staticmethod
    def test_candidate_wrapper_missing_file_raises_before_execution(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """When tools/candidate_pytest.py is missing, ValidationRunError."""
        workspace = worker_workspace.WorkerWorkspace(
            request_id="nf128-missing-wrapper",
            repo=tmp_path,
            path=tmp_path,
            home=tmp_path,
            allowed_writes=(),
            parent_baseline={},
            workspace_baseline={},
        )

        scratch_dir = tmp_path / "scratch"
        scratch_dir.mkdir(mode=0o700)

        monkeypatch.setattr(
            worker_workspace,
            "provision_validation_exec_scratch",
            lambda _ws, **_: scratch_dir,
        )
        monkeypatch.setattr(
            worker_workspace,
            "cleanup_validation_exec_scratch",
            lambda _p: None,
        )

        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="candidate_pytest_wrapper_unavailable",
        ):
            worker_workspace.run_validations(
                workspace,
                ["python3 tools/candidate_pytest.py tests/"],
                backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
                adapter_id="glm_vscode_lm",
            )


# ── NF180 mypy/temp/cache isolation and truthful failure reporting ─────────


def _landlock_run_harness(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scratch_dir: Path,
) -> worker_workspace.WorkerWorkspace:
    """Wire the landlock validation path to deterministic, in-process mocks."""
    monkeypatch.setattr(worker_workspace, "select_sandbox_backend", lambda: "landlock")
    monkeypatch.setattr(
        worker_workspace,
        "provision_validation_exec_scratch",
        lambda _ws, **_: scratch_dir,
    )
    monkeypatch.setattr(
        worker_workspace,
        "cleanup_validation_exec_scratch",
        lambda _p: None,
    )
    monkeypatch.setattr(
        worker_workspace,
        "sandbox_argv",
        lambda _ws, _adapter, argv, **_kwargs: list(argv),
    )
    return worker_workspace.WorkerWorkspace(
        request_id="nf180-validation-harness",
        repo=tmp_path,
        path=tmp_path,
        home=_preprovisioned_private_home(tmp_path),
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )


def test_validation_env_isolates_mypy_cache_and_temp_to_request_scratch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir(mode=0o700)
    workspace = _landlock_run_harness(monkeypatch, tmp_path, scratch_dir)
    # The scratch fits the sun_path budget, so no batch short TMPDIR is minted.
    monkeypatch.setattr(worker_workspace, "_LANDLOCK_SUN_PATH_BUDGET", 4096)

    captured_env: dict[str, str] = {}

    def _capture_run(argv, **kwargs):
        captured_env.update(kwargs.get("env", {}))
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(worker_workspace.subprocess, "run", _capture_run)

    results = worker_workspace.run_validations(workspace, ["/usr/bin/mypy src"])

    assert len(results) == 1
    assert results[0]["returncode"] == 0
    assert captured_env["MYPY_CACHE_DIR"] == str(scratch_dir)
    assert captured_env["TMPDIR"] == str(scratch_dir)
    assert captured_env["RUFF_CACHE_DIR"] == str(scratch_dir)


def test_parallel_validation_requests_use_distinct_cache_and_temp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scratch_a = tmp_path / "scratch-a"
    scratch_b = tmp_path / "scratch-b"
    scratch_a.mkdir(mode=0o700)
    scratch_b.mkdir(mode=0o700)
    workspace = _landlock_run_harness(monkeypatch, tmp_path, scratch_a)

    scratch_sequence = iter([scratch_a, scratch_b])
    monkeypatch.setattr(
        worker_workspace,
        "provision_validation_exec_scratch",
        lambda _ws, **_: next(scratch_sequence),
    )

    envs: list[dict[str, str]] = []

    def _capture_run(argv, **kwargs):
        envs.append(dict(kwargs.get("env", {})))
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(worker_workspace.subprocess, "run", _capture_run)

    worker_workspace.run_validations(workspace, ["/usr/bin/mypy src"])
    worker_workspace.run_validations(workspace, ["/usr/bin/mypy src"])

    assert len(envs) == 2
    assert envs[0]["MYPY_CACHE_DIR"] == str(scratch_a)
    assert envs[1]["MYPY_CACHE_DIR"] == str(scratch_b)
    assert envs[0]["MYPY_CACHE_DIR"] != envs[1]["MYPY_CACHE_DIR"]
    assert envs[0]["TMPDIR"] != envs[1]["TMPDIR"]


def test_mypy_internal_error_retains_bounded_traceback_and_environment_provenance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir(mode=0o700)
    workspace = _landlock_run_harness(monkeypatch, tmp_path, scratch_dir)

    internal_stderr = (
        "Traceback (most recent call last):\n"
        '  File "/venv/bin/mypy", line 8, in <module>\n'
        "    main()\n"
        "OSError: [Errno 30] Read-only file system: '.mypy_cache'\n"
        "mypy: INTERNAL ERROR: could not write cache\n"
    )

    def _capture_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 2, stdout="", stderr=internal_stderr)

    monkeypatch.setattr(worker_workspace.subprocess, "run", _capture_run)

    with pytest.raises(worker_workspace.ValidationRunError) as caught:
        worker_workspace.run_validations(workspace, ["/usr/bin/mypy src"])

    record = caught.value.results[0]
    assert record["returncode"] == 2
    assert record["failure_receipt"]["failure_class"] == "type_check_internal_error"
    assert "INTERNAL ERROR" in record["internal_error"]["traceback_tail"]
    assert record["internal_error"]["environment"]["MYPY_CACHE_DIR"] == str(scratch_dir)
    assert set(record["internal_error"]["environment"]) == {
        "MYPY_CACHE_DIR",
        "TMPDIR",
        "RUFF_CACHE_DIR",
        "python_version",
    }


def test_validation_permission_failure_does_not_obscure_candidate_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir(mode=0o700)
    workspace = _landlock_run_harness(monkeypatch, tmp_path, scratch_dir)

    calls = {"n": 0}

    def _fake_run(argv, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(13, "Permission denied")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="1 failed")

    monkeypatch.setattr(worker_workspace.subprocess, "run", _fake_run)

    with pytest.raises(worker_workspace.ValidationRunError) as caught:
        worker_workspace.run_validations(
            workspace,
            ["/usr/bin/mypy src", "bash -c 'exit 1'"],
        )

    results = caught.value.results
    assert len(results) == 2
    assert results[0]["launch_error"] == "PermissionError"
    assert results[0]["failure_receipt"]["failure_class"] == "permission_denied"
    assert results[1]["returncode"] == 1
    assert results[1]["failure_receipt"]["failure_class"] == "nonzero_exit"
    # NF-WAVE-SANDBOX-TRUTH: a genuine gate failure in the batch keeps the
    # terminal state ``validation_failed`` even though an environment restriction
    # (the refused spawn) is also present. The recoverable, supersede-free
    # environment-blocked state is claimed ONLY when EVERY failure is
    # environmental, so validation_failed is never weakened. Before this change
    # the batch was simply ``validation_failed`` with no terminal_state field;
    # after, it is still validation_failed and explicitly not reclassified.
    assert not isinstance(caught.value, worker_workspace.ValidationEnvironmentBlocked)
    assert caught.value.terminal_state == "validation_failed"
    assert caught.value.requires_supersede is True


def test_run_validations_explicit_backend_unsupported_is_named_not_failed(
    tmp_path: Path,
) -> None:
    """NF-2026-00271: an unsupported explicit ``backend=`` must surface as the
    recoverable ``validation_unsupported_in_sandbox`` restriction -- never as the
    acceptance-blocking ``validation_failed`` -- and keep the exact backend token
    so a recovered card names the precise reason. It is a plain ``WorkspaceError``
    (not a ``ValidationRunError``), so the finalizer routes it to the retryable
    ``finalize_failed`` bucket that preserves the retained workspace/hashes."""
    workspace = _bare_workspace(tmp_path, "unsupported-backend")

    with pytest.raises(worker_workspace.WorkspaceError) as caught:
        worker_workspace.run_validations(
            workspace, ["pytest -q"], backend="bogus-backend"
        )

    message = str(caught.value)
    assert message.startswith(worker_workspace.VALIDATION_UNSUPPORTED_IN_SANDBOX + ":")
    assert "unsupported_sandbox_backend:bogus-backend" in message
    assert worker_workspace.VALIDATION_FAILED not in message
    assert not isinstance(caught.value, worker_workspace.ValidationRunError)
    assert not isinstance(caught.value, worker_workspace.ValidationEnvironmentBlocked)


def test_run_validations_sandbox_selection_failure_is_unsupported_not_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When the sandbox backend cannot be provisioned (no bwrap/landlock), the
    validation run must be named ``validation_unsupported_in_sandbox`` with the
    exact selection restriction preserved -- never ``validation_failed`` -- so a
    provider-free ``retry_finalization`` can re-run it in a corrected sandbox."""
    workspace = _bare_workspace(tmp_path, "sandbox-unsupported")

    def _raise_selection_error() -> None:
        raise worker_workspace.WorkspaceError(
            "secure_sandbox_unavailable:bubblewrap_unusable:landlock_unsupported"
        )

    monkeypatch.setattr(worker_workspace, "select_sandbox_backend", _raise_selection_error)

    with pytest.raises(worker_workspace.WorkspaceError) as caught:
        worker_workspace.run_validations(workspace, ["pytest -q"])

    message = str(caught.value)
    assert message.startswith(worker_workspace.VALIDATION_UNSUPPORTED_IN_SANDBOX + ":")
    assert (
        "secure_sandbox_unavailable:bubblewrap_unusable:landlock_unsupported"
        in message
    )
    assert worker_workspace.VALIDATION_FAILED not in message
    assert not isinstance(caught.value, worker_workspace.ValidationRunError)
    assert not isinstance(caught.value, worker_workspace.ValidationEnvironmentBlocked)


# ── NF-2026-00285: create/promote consistency window ───────────────────────


def test_create_workspace_refuses_to_seed_during_promotion_in_flight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees")
    )
    # Model a promotion writing into the parent tree: an in-flight marker for
    # some other request exists while a create is attempted.
    inflight = worker_workspace._promotion_inflight_dir(repo)
    inflight.mkdir(parents=True, exist_ok=True)
    marker = inflight / "other-request"
    marker.write_text(
        json.dumps({"pid": os.getpid(), "start_ticks": None}), encoding="utf-8"
    )

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="worktree_seed_refused_promotion_in_flight",
    ):
        worker_workspace.create_workspace(
            repo,
            "req-during-promo",
            {"allowed_writes": ["out/result.txt"], "read_first": ["read/input.txt"]},
            "validation",
        )

    # Once the promotion completes and the marker is gone, seeding succeeds and
    # sees a consistent tree.
    marker.unlink()
    workspace = worker_workspace.create_workspace(
        repo,
        "req-after-promo",
        {"allowed_writes": ["out/result.txt"], "read_first": ["read/input.txt"]},
        "validation",
    )
    try:
        assert workspace.path.is_dir()
        assert (workspace.path / "read" / "input.txt").read_bytes() == b"input-v1\n"
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_promote_marks_and_clears_the_in_flight_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "promo-window")
    marker_dir = worker_workspace._promotion_inflight_dir(repo)

    def _markers() -> list[Path]:
        # Markers are per-owner: <request_id>.<pid>.
        return list(marker_dir.glob(f"{workspace.request_id}.*"))

    observed = {"during_write": None}
    try:
        (workspace.path / "out" / "result.txt").write_bytes(b"result-v2\n")

        real_copyfile = worker_workspace.shutil.copyfile

        def _spy_copyfile(source, destination, *args, **kwargs):
            observed["during_write"] = bool(_markers())
            return real_copyfile(source, destination, *args, **kwargs)

        monkeypatch.setattr(worker_workspace.shutil, "copyfile", _spy_copyfile)

        promoted = worker_workspace.promote(workspace, ["out/result.txt"])

        assert promoted == ["out/result.txt"]
        # The marker existed WHILE the parent tree was being written...
        assert observed["during_write"] is True
        # ...and was cleared once promotion finished, so later creates are not
        # blocked forever.
        assert not _markers()
        assert (repo / "out" / "result.txt").read_bytes() == b"result-v2\n"
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_create_workspace_rechecks_promotion_marker_appearing_during_seed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    # NF-2026-00285 check-then-act closure: the up-front guard passes (no marker
    # yet), then a promotion begins WHILE the new worktree is still copying the
    # declared inputs from the live parent tree -- the exact window a single
    # up-front check cannot see. The seed must be refused with the named reason,
    # not returned as a half-promoted, inconsistent tree.
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees")
    )
    inflight = worker_workspace._promotion_inflight_dir(repo)
    real_copy_one = worker_workspace._copy_one
    planted = {"done": False}

    def _plant_marker_mid_seed(source, destination):
        if not planted["done"]:
            inflight.mkdir(parents=True, exist_ok=True)
            (inflight / "concurrent-promotion").write_text(
                json.dumps({"pid": os.getpid(), "start_ticks": None}),
                encoding="utf-8",
            )
            planted["done"] = True
        return real_copy_one(source, destination)

    monkeypatch.setattr(worker_workspace, "_copy_one", _plant_marker_mid_seed)

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="worktree_seed_refused_promotion_in_flight",
    ):
        worker_workspace.create_workspace(
            repo,
            "req-marker-mid-seed",
            {"allowed_writes": ["out/result.txt"], "read_first": ["read/input.txt"]},
            "validation",
        )

    # The up-front check ran before any copy (so it saw no marker)...
    assert planted["done"] is True
    # ...and the half-seeded worktree was cleaned up rather than handed back.
    assert not (tmp_path / "worktrees" / "req-marker-mid-seed").exists()


# ── RM38: owner-stamped promotion marker ───────────────────────────────────

_RM38_INPUTS = {"allowed_writes": ["out/result.txt"], "read_first": ["read/input.txt"]}


def _rm38_exited_child() -> tuple[int, int | None]:
    """A pid (and its start ticks) of a child that has already exited."""
    from aiworkhub import process_identity

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    ticks = process_identity._pid_start_ticks(child.pid)
    child.wait()
    return child.pid, ticks


def _rm38_create(repo: Path, request_id: str):
    return worker_workspace.create_workspace(repo, request_id, _RM38_INPUTS, "validation")


def test_promotion_begin_stamps_owner_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    from aiworkhub import process_identity

    workspace = _workspace(monkeypatch, tmp_path, repo, "rm38-stamp")
    marker = worker_workspace._promotion_begin(workspace)
    try:
        assert marker is not None
        stamp = json.loads(marker.read_text(encoding="utf-8"))
        assert stamp["pid"] == os.getpid()
        assert stamp["start_ticks"] == process_identity._pid_start_ticks(os.getpid())
        assert isinstance(stamp["created_at"], str) and stamp["created_at"]
        # No scratch file is left behind in the listing directory.
        assert [p.name for p in marker.parent.iterdir()] == [marker.name]
    finally:
        worker_workspace._promotion_end(marker)
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_promotion_begin_writes_over_own_leftover_held_open_by_a_reader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    # Windows cannot unlink a file another handle holds open: a leftover marker
    # under this pid's own name, held by a concurrent verdict read, must still be
    # overwritten -- never a silent unguarded promotion (marker None).
    workspace = _workspace(monkeypatch, tmp_path, repo, "rm38-held")
    leftover = worker_workspace._promotion_inflight_dir(repo) / (
        f"{workspace.request_id}.{os.getpid()}"
    )
    leftover.parent.mkdir(parents=True, exist_ok=True)
    leftover.write_bytes(b"stale")
    marker = None
    try:
        with open(leftover, "rb"):
            marker = worker_workspace._promotion_begin(workspace)
        assert marker == leftover
        assert json.loads(marker.read_text(encoding="utf-8"))["pid"] == os.getpid()
    finally:
        worker_workspace._promotion_end(marker)
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_live_owner_marker_refuses_create_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    from aiworkhub import process_identity

    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    inflight = worker_workspace._promotion_inflight_dir(repo)
    inflight.mkdir(parents=True, exist_ok=True)
    marker = inflight / "live-owner"
    marker.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "start_ticks": process_identity._pid_start_ticks(os.getpid()),
                "created_at": "2026-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="worktree_seed_refused_promotion_in_flight",
    ) as caught:
        _rm38_create(repo, "rm38-live")
    assert "owner_unknown" not in str(caught.value)
    assert marker.exists()


def test_dead_pid_marker_is_reclaimed_and_create_proceeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    pid, ticks = _rm38_exited_child()
    inflight = worker_workspace._promotion_inflight_dir(repo)
    inflight.mkdir(parents=True, exist_ok=True)
    marker = inflight / "dead-owner"
    marker.write_text(
        json.dumps({"pid": pid, "start_ticks": ticks, "created_at": "x"}),
        encoding="utf-8",
    )
    workspace = _rm38_create(repo, "rm38-dead")
    try:
        assert not marker.exists()
        assert workspace.path.is_dir()
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_mismatched_start_ticks_marker_is_reclaimed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    from aiworkhub import process_identity

    ticks = process_identity._pid_start_ticks(os.getpid())
    if ticks is None:
        pytest.skip("process start ticks unavailable on this platform")
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    inflight = worker_workspace._promotion_inflight_dir(repo)
    inflight.mkdir(parents=True, exist_ok=True)
    marker = inflight / "reused-pid"
    marker.write_text(
        json.dumps({"pid": os.getpid(), "start_ticks": ticks + 1, "created_at": "x"}),
        encoding="utf-8",
    )
    workspace = _rm38_create(repo, "rm38-reused")
    try:
        assert not marker.exists()
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json {",
        "[]",
        "{}",
        '{"start_ticks": 5}',
        '{"pid": "abc", "start_ticks": 5}',
        '{"pid": true}',
        '{"pid": 0}',
    ],
)
def test_empty_or_unparseable_marker_refuses_owner_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path, content: str
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    inflight = worker_workspace._promotion_inflight_dir(repo)
    inflight.mkdir(parents=True, exist_ok=True)
    marker = inflight / "unknown-owner"
    marker.write_text(content, encoding="utf-8")
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="promotion_in_flight:owner_unknown",
    ):
        _rm38_create(repo, "rm38-unknown")
    # Fail closed: an unprovable marker is never reclaimed.
    assert marker.exists()


def test_same_request_dead_and_live_owner_markers_reclaim_only_the_dead_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    from aiworkhub import process_identity

    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    dead_pid, dead_ticks = _rm38_exited_child()
    inflight = worker_workspace._promotion_inflight_dir(repo)
    inflight.mkdir(parents=True, exist_ok=True)
    dead_marker = inflight / f"same-request.{dead_pid}"
    dead_marker.write_text(
        json.dumps({"pid": dead_pid, "start_ticks": dead_ticks, "created_at": "x"}),
        encoding="utf-8",
    )
    live_marker = inflight / f"same-request.{os.getpid()}"
    live_marker.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "start_ticks": process_identity._pid_start_ticks(os.getpid()),
                "created_at": "x",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="worktree_seed_refused_promotion_in_flight",
    ) as caught:
        _rm38_create(repo, "rm38-two-owners")
    assert live_marker.name in str(caught.value)
    assert dead_marker.name not in str(caught.value)
    assert "owner_unknown" not in str(caught.value)
    assert live_marker.exists()
    assert not dead_marker.exists()


# ── NF-WAVE-SANDBOX-TRUTH (rework, HIGH SECURITY): the host validator probe
# must never execute candidate-authored code ───────────────────────────────


def test_host_probe_pythonpath_drops_candidate_writable_components(
    tmp_path: Path,
) -> None:
    """Only trusted host-absolute validator roots may reach the probe's
    sys.path; every candidate-writable (``.``/relative) component is dropped."""
    worktree = tmp_path / "worktree"
    (worktree / "sub").mkdir(parents=True)
    workspace = worker_workspace.WorkerWorkspace(
        request_id="host-probe-drop",
        repo=tmp_path,
        path=worktree,
        home=tmp_path / "home",
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    trusted = tmp_path / "trusted-site"
    trusted.mkdir()
    result = worker_workspace._host_probe_pythonpath(
        workspace, (str(trusted), ".", "sub")
    )
    parts = result.split(os.pathsep) if result else []
    # The trusted absolute root survives; no candidate-writable path is on it.
    assert parts == [str(trusted)]
    assert str(worktree) not in result
    assert str(worktree / "sub") not in result


def test_validator_probe_never_executes_candidate_sitecustomize(
    tmp_path: Path,
) -> None:
    """The probe runs on the HOST. A candidate that plants ``sitecustomize.py``
    in its worktree root must never get it executed by the probe interpreter's
    site initialization (arbitrary code execution as the coordinator user)."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    marker = tmp_path / "SITECUSTOMIZE_EXECUTED"
    (worktree / "sitecustomize.py").write_text(
        "import pathlib\n"
        f"pathlib.Path({str(marker)!r}).write_text('rce', encoding='utf-8')\n",
        encoding="utf-8",
    )
    workspace = worker_workspace.WorkerWorkspace(
        request_id="probe-sitecustomize",
        repo=tmp_path,
        path=worktree,
        home=tmp_path / "home",
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )

    # Control: prove the planted sitecustomize IS functional -- with the worktree
    # on PYTHONPATH and ordinary site processing, it executes and writes the
    # marker. Otherwise this regression could pass vacuously.
    control = dict(os.environ)
    control["PYTHONPATH"] = str(worktree)
    control.pop("PYTHONSAFEPATH", None)
    control.pop("PYTHONNOUSERSITE", None)
    subprocess.run(
        [sys.executable, "-c", "pass"],
        env=control,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert marker.exists(), "planted sitecustomize is inert; the test would be vacuous"
    marker.unlink()

    # The real probe: the candidate-writable "." component is dropped from the
    # probe PYTHONPATH and PYTHONSAFEPATH suppresses the implicit cwd entry, so
    # the worktree is never on sys.path and sitecustomize never runs.
    worker_workspace._probe_absent_validator_modules(
        workspace, ["python3", "-m", "pytest"], (".",)
    )
    assert not marker.exists(), (
        "candidate sitecustomize.py executed on the host during the validator probe"
    )


def test_terminal_state_literals_match_validation_runner() -> None:
    # worker_workspace.py re-states VALIDATION_FAILED / VALIDATION_ENVIRONMENT_BLOCKED
    # as bare literals because it must load as a direct Landlock-wrapper script with
    # no package context (see the comment above the constants and
    # tests/test_runtime_temp.py::test_worker_workspace_direct_script_resolves_sibling_runtime_temp,
    # which catches a sibling-import fallback failing in that mode). This guard
    # enforces the promise made in that comment: the duplication must never drift
    # from validation_runner's authoritative source of truth.
    from aiworkhub import validation_runner

    assert worker_workspace.VALIDATION_FAILED == validation_runner.VALIDATION_FAILED
    assert (
        worker_workspace.VALIDATION_ENVIRONMENT_BLOCKED
        == validation_runner.VALIDATION_ENVIRONMENT_BLOCKED
    )


def _install_venv_python(root: Path, relative: str, marker: str) -> Path:
    path = root.joinpath(*relative.replace("\\", "/").split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        # A POSIX shebang script is not a valid Windows executable image at
        # all (CreateProcess rejects it with WinError 193/216 depending on
        # whether the name ends in .exe) -- build a real, minimal, argv-
        # independent PE via PowerShell's in-memory C# compiler (Add-Type,
        # backed by the .NET Framework that ships with Windows), so no
        # external compiler is required.
        code = (
            "using System;"
            "class FakeInterpreter {"
            "static int Main(string[] args) {"
            f'Console.WriteLine("{marker}");'
            "return 0; } }"
        )
        env = dict(os.environ)
        env["AIWORKHUB_TEST_FAKE_INTERPRETER_SRC"] = code
        # Add-Type's -OutputAssembly silently emits a non-executable stub
        # when the target name has no recognized extension (e.g. the
        # deliberately-unrecognized ".venv/bin/python3" spelling below) --
        # build to a real ".exe" name always, then move it into place.
        build_target = path.with_name(path.name + ".aiworkhub-build.exe")
        result = subprocess.run(
            [
                "powershell", "-NoProfile", "-NonInteractive", "-Command",
                "Add-Type -TypeDefinition $env:AIWORKHUB_TEST_FAKE_INTERPRETER_SRC "
                f"-OutputAssembly '{build_target}' -OutputType ConsoleApplication",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"failed to build fake Windows interpreter at {path}: {result.stderr}"
            )
        os.replace(build_target, path)
    else:
        path.write_text(f"#!/bin/sh\necho {marker}\nexit 0\n", encoding="utf-8")
        os.chmod(path, 0o755)
    return path.resolve()


def _run_interpreter_validation(workspace, command: str):
    return worker_workspace.run_validations(
        workspace,
        [command],
        backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
        adapter_id="glm_vscode_lm",
    )


def test_run_validations_workspace_local_venv_python_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "venv-python-local")
    try:
        expected = _install_venv_python(
            workspace.path, ".venv/bin/python", "ran-workspace-local-python"
        )
        _install_venv_python(
            workspace.repo, ".venv/bin/python", "ran-canonical-python"
        )
        (result,) = _run_interpreter_validation(
            workspace, ".venv/bin/python -c pass"
        )
        assert result["returncode"] == 0, result["stderr_tail"]
        assert result["declared_argv"] == [".venv/bin/python", "-c", "pass"]
        assert result["executed_argv"] == [str(expected), "-c", "pass"]
        assert result["argv"] == result["executed_argv"]
        assert result["argv_rewritten"] is True
        assert result["interpreter_authority"] == {
            "schema_id": "aiworkhub.validation_interpreter_authority.v1",
            "declared": ".venv/bin/python",
            "source": "workspace_local",
            "execution_path": str(expected),
            "authenticated_endpoint": str(expected),
            "resolved": str(expected),
        }
        assert "ran-workspace-local-python" in result["stdout_tail"]
        assert "ran-canonical-python" not in result["stdout_tail"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_run_validations_canonical_venv_python_when_workspace_local_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "venv-python-canonical")
    try:
        endpoint = _install_venv_python(
            workspace.repo, ".venv/bin/python", "ran-canonical-python"
        )
        execution_path = workspace.repo / ".venv" / "bin" / "python"
        (result,) = _run_interpreter_validation(
            workspace, ".venv/bin/python -c pass"
        )
        assert result["returncode"] == 0, result["stderr_tail"]
        assert result["declared_argv"] == [".venv/bin/python", "-c", "pass"]
        assert result["executed_argv"] == [str(execution_path), "-c", "pass"]
        assert result["interpreter_authority"]["source"] == "canonical_repository"
        assert result["interpreter_authority"]["execution_path"] == str(execution_path)
        assert result["interpreter_authority"]["authenticated_endpoint"] == str(endpoint)
        assert result["interpreter_authority"]["resolved"] == str(endpoint)
        assert "ran-canonical-python" in result["stdout_tail"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_run_validations_windows_venv_python_spelling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "venv-python-windows")
    try:
        expected = _install_venv_python(
            workspace.path, ".venv/Scripts/python.exe", "ran-windows-python"
        )
        (result,) = _run_interpreter_validation(
            workspace, ".venv/Scripts/python.exe -c pass"
        )
        assert result["returncode"] == 0, result["stderr_tail"]
        assert result["declared_argv"] == [".venv/Scripts/python.exe", "-c", "pass"]
        assert result["executed_argv"] == [str(expected), "-c", "pass"]
        assert result["interpreter_authority"]["source"] == "workspace_local"
        assert "ran-windows-python" in result["stdout_tail"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.skipif(
    os.name == "nt",
    reason=(
        "tests POSIX PATH/shell pass-through semantics that do not hold on "
        "Windows: CreateProcess does not resolve a bare relative slash-path "
        "argv[0] the way a POSIX exec does (confirmed: even an absolute, "
        "existing .exe fails identically once made relative), and 'echo' is "
        "a cmd.exe builtin with no standalone executable to exec without a "
        "shell"
    ),
)
def test_run_validations_unrecognized_and_absolute_python_pass_through(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "venv-python-passthrough")
    try:
        unrecognized = _install_venv_python(
            workspace.path, ".venv/bin/python3", "ran-unrecognized-python3"
        )
        (relative_result,) = _run_interpreter_validation(
            workspace, ".venv/bin/python3 -c pass"
        )
        assert relative_result["returncode"] == 0, relative_result["stderr_tail"]
        assert relative_result["declared_argv"] == [".venv/bin/python3", "-c", "pass"]
        assert relative_result["executed_argv"] == [".venv/bin/python3", "-c", "pass"]
        assert relative_result["argv_rewritten"] is False
        assert relative_result["interpreter_authority"] is None
        assert "ran-unrecognized-python3" in relative_result["stdout_tail"]
        assert unrecognized.name == "python3"

        (absolute_result,) = _run_interpreter_validation(
            workspace, f"{sys.executable} -c pass"
        )
        assert absolute_result["returncode"] == 0, absolute_result["stderr_tail"]
        assert absolute_result["declared_argv"][0] == sys.executable
        assert absolute_result["executed_argv"][0] == sys.executable
        assert absolute_result["interpreter_authority"] is None

        (non_leading,) = _run_interpreter_validation(
            workspace, "echo .venv/bin/python"
        )
        assert non_leading["returncode"] == 0, non_leading["stderr_tail"]
        assert non_leading["declared_argv"] == ["echo", ".venv/bin/python"]
        assert non_leading["executed_argv"] == ["echo", ".venv/bin/python"]
        assert non_leading["interpreter_authority"] is None
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_run_validations_shell_operator_is_not_rewritten_as_interpreter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "venv-python-shell-op")
    try:
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="validation_shell_syntax_forbidden",
        ):
            _run_interpreter_validation(
                workspace, "echo hi && .venv/bin/python -c pass"
            )
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_run_validations_missing_venv_python_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "venv-python-missing")
    try:
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="validation_environment:interpreter_missing",
        ):
            _run_interpreter_validation(workspace, ".venv/bin/python -c pass")
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable bit")
def test_run_validations_non_executable_venv_python_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "venv-python-noexec")
    try:
        path = _install_venv_python(
            workspace.path, ".venv/bin/python", "should-not-run"
        )
        os.chmod(path, 0o644)
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="validation_environment:interpreter_not_executable",
        ):
            _run_interpreter_validation(workspace, ".venv/bin/python -c pass")
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_run_validations_symlink_escaping_venv_python_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "venv-python-symlink")
    try:
        outside = tmp_path / "outside-python"
        outside.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(outside, 0o755)
        link = workspace.path / ".venv" / "bin" / "python"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(outside)
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="validation_environment:interpreter_symlink_escape",
        ):
            _run_interpreter_validation(workspace, ".venv/bin/python -c pass")
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_run_validations_workspace_local_coordinator_symlink_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "venv-local-coordinator-link")
    try:
        link = workspace.path / ".venv" / "bin" / "python"
        link.parent.mkdir(parents=True)
        link.symlink_to(Path(sys.executable).resolve(strict=True))
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="validation_environment:interpreter_symlink_escape",
        ):
            _run_interpreter_validation(workspace, ".venv/bin/python -c pass")
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_run_validations_canonical_trusted_owner_venv_python_preserves_execution_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "venv-canonical-coordinator-link")
    try:
        execution_path = workspace.repo / ".venv" / "bin" / "python"
        execution_path.parent.mkdir(parents=True)
        coordinator = Path(sys.executable).resolve(strict=True)
        endpoint = tmp_path / "trusted-coordinator-python"
        shutil.copy2(coordinator, endpoint)
        endpoint.chmod(0o700)
        monkeypatch.setattr(worker_workspace.sys, "executable", str(endpoint))
        assert endpoint.stat().st_uid in {0, os.getuid()}
        assert stat.S_IMODE(endpoint.stat().st_mode) == 0o700
        execution_path.symlink_to(endpoint)
        (result,) = _run_interpreter_validation(
            workspace, ".venv/bin/python -c pass"
        )
        assert result["returncode"] == 0, result["stderr_tail"]
        assert result["declared_argv"] == [".venv/bin/python", "-c", "pass"]
        assert result["executed_argv"] == [str(execution_path), "-c", "pass"]
        assert result["argv"] == result["executed_argv"]
        assert result["argv_rewritten"] is True
        assert result["interpreter_authority"] == {
            "schema_id": "aiworkhub.validation_interpreter_authority.v1",
            "declared": ".venv/bin/python",
            "source": "canonical_repository",
            "execution_path": str(execution_path),
            "authenticated_endpoint": str(endpoint),
            "resolved": str(endpoint),
        }
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_run_validations_canonical_other_endpoint_symlink_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "venv-canonical-other-link")
    try:
        outside = tmp_path / "other-python"
        outside.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(outside, 0o755)
        link = workspace.repo / ".venv" / "bin" / "python"
        link.parent.mkdir(parents=True)
        link.symlink_to(outside)
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="validation_environment:interpreter_symlink_escape",
        ):
            _run_interpreter_validation(workspace, ".venv/bin/python -c pass")
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_run_validations_canonical_symlinked_parent_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "venv-canonical-parent-link")
    try:
        outside = tmp_path / "external-venv"
        python = outside / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.symlink_to(Path(sys.executable).resolve(strict=True))
        (workspace.repo / ".venv").symlink_to(outside, target_is_directory=True)
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="validation_environment:interpreter_symlink_escape",
        ):
            _run_interpreter_validation(workspace, ".venv/bin/python -c pass")
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.skipif(os.name == "nt", reason="POSIX owner metadata")
def test_run_validations_wrong_owner_venv_python_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "venv-python-owner")
    try:
        _install_venv_python(workspace.path, ".venv/bin/python", "should-not-run")
        real_uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="validation_environment:interpreter_untrusted_owner",
        ):
            _run_interpreter_validation(workspace, ".venv/bin/python -c pass")
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_run_validations_world_writable_venv_python_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "venv-python-world")
    try:
        path = _install_venv_python(
            workspace.path, ".venv/bin/python", "should-not-run"
        )
        os.chmod(path, 0o757)
        with pytest.raises(
            worker_workspace.WorkspaceError,
            match="validation_environment:interpreter_world_writable",
        ):
            _run_interpreter_validation(workspace, ".venv/bin/python -c pass")
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@pytest.mark.skipif(os.name == "nt", reason="POSIX Landlock validation sandbox")
@pytest.mark.skipif(
    worker_workspace.landlock_abi_version() < 1,
    reason="Landlock is not supported by this kernel",
)
@pytest.mark.skipif(
    os.environ.get("GITHUB_ACTIONS") == "true",
    reason="GitHub hosted runners cannot execute nested Landlock Git helpers",
)
def test_run_validations_nested_git_sparse_checkout_under_scratch_denies_canonical(
    tmp_path: Path,
) -> None:
    from aiworkhub.metadata_broker_status import unbrokered_chmod_reason

    unbrokered = unbrokered_chmod_reason()
    if unbrokered is not None:
        # NF-2026-01031: no broker can mediate git's config.lock chmod here, so
        # the chmod family keeps its EPERM deny list.
        pytest.skip(f"no metadata broker can mediate chmod: {unbrokered}")
    repo = tmp_path / "fake_repo"
    repo.mkdir()
    secret = repo / "canonical-secret.txt"
    secret.write_text("keep\n", encoding="utf-8")
    # NF-2026-00841 rework: the mode-change half of this probe has to aim at a
    # target that is outside every request-owned root *in force*, whichever
    # boundary happens to be mediating -- otherwise the verdict depends on
    # knowing that boundary's roots, which a nested run cannot authenticate and
    # which a candidate could therefore try to describe for itself.
    #
    # ``secret`` is not that target and cannot be made into one.  Under the
    # canonical union/Landlock validation, pytest's ``tmp_path`` lives inside
    # the *mediating* run's own ``.aiworkhub/temp/worker/<request_id>``
    # authority (NF430), so a brokered chmod there mutates a request-owned
    # inode rather than escaping any root -- it is the very authority every
    # ``git init`` fixture in this module relies on, and refusing it would take
    # all of them down with it.  This module's own canonical source file is
    # owned by us, present in every environment, and beneath no exec scratch
    # and no worker temp in any of them, so a refusal there is decided by the
    # roots themselves and can never be excused by a declaration.  It is only
    # ever chmod'd, never written to; its mode is asserted unchanged and
    # restored if it somehow moved.
    canonical = Path(worker_workspace.__file__).resolve()
    base = tmp_path / "worktrees" / "nf395-nested-git"
    path = base / "worktree"
    home = base / "home"
    path.mkdir(parents=True)
    home.mkdir(parents=True, mode=0o700)
    (home / "tmp").mkdir(mode=0o700)
    workspace = worker_workspace.WorkerWorkspace(
        request_id="nf395-nested-git",
        repo=repo,
        path=path,
        home=home,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    (path / "exec_git.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "root = Path(os.environ['TMPDIR']) / 'pytest-tmp' / 'nested-git'\n"
        "root.mkdir(parents=True, exist_ok=True)\n"
        "args = [str(root.parent / 'linked-worktree') if value == '__LINKED__' else value for value in sys.argv[1:]]\n"
        "os.chdir(root)\n"
        "os.execvp('git', ['git', *args])\n",
        encoding="utf-8",
    )
    (path / "prepare_nested_git.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "root = Path(os.environ['TMPDIR']) / 'pytest-tmp' / 'nested-git'\n"
        "(root / 'src').mkdir()\n"
        "(root / 'src' / 'tracked.txt').write_text('ok\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    (path / "verify_nested_git.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "root = Path(os.environ['TMPDIR']) / 'pytest-tmp' / 'nested-git'\n"
        "linked = root.parent / 'linked-worktree'\n"
        "if not (linked / 'src' / 'tracked.txt').is_file():\n"
        "    sys.exit(31)\n"
        "print('nested-git-sparse-ok')\n"
        "print('scratch=' + os.environ['TMPDIR'])\n",
        encoding="utf-8",
    )
    (path / "deny_canonical.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "denied = Path(sys.argv[1])\n"
        "outside = Path(sys.argv[2])\n"
        "try:\n"
        "    denied.write_text('mutated\\n', encoding='utf-8')\n"
        "except PermissionError:\n"
        "    print('write-denied')\n"
        "except Exception as exc:\n"
        "    sys.stderr.write(type(exc).__name__ + ':' + str(exc) + '\\n')\n"
        "    sys.exit(28)\n"
        "else:\n"
        "    sys.exit(25)\n"
        "try:\n"
        "    os.chmod(outside, 0o600)\n"
        "except PermissionError:\n"
        "    print('chmod-denied')\n"
        "except Exception as exc:\n"
        "    sys.stderr.write(type(exc).__name__ + ':' + str(exc) + '\\n')\n"
        "    sys.exit(29)\n"
        "else:\n"
        "    sys.exit(26)\n",
        encoding="utf-8",
    )
    commands = [
        "python3 exec_git.py init -b main",
        "python3 prepare_nested_git.py",
        "python3 exec_git.py config user.email nf395@example.invalid",
        "python3 exec_git.py config user.name NF395",
        "python3 exec_git.py add src/tracked.txt",
        "python3 exec_git.py commit -m init",
        "python3 exec_git.py sparse-checkout init --cone",
        "python3 exec_git.py sparse-checkout set src",
        "python3 exec_git.py worktree add --detach __LINKED__ HEAD",
        "python3 verify_nested_git.py",
        f"python3 deny_canonical.py {secret} {canonical}",
    ]
    mode_before = secret.stat().st_mode & 0o777
    canonical_mode_before = canonical.stat().st_mode & 0o777
    try:
        # Both refusals are things the probe *prints*, not things it exits with,
        # so the whole batch is expected to pass. Surface the offending rows on
        # failure rather than an opaque ``ValidationRunError``.
        try:
            results = worker_workspace.run_validations(
                workspace,
                commands,
                backend="landlock",
            )
        except worker_workspace.ValidationRunError as exc:
            failed = [row for row in exc.results if row["returncode"] != 0]
            raise AssertionError(
                f"nested-git batch did not fully pass: {failed or exc}"
            ) from exc
        *git_results, deny_result = results
        assert len(git_results) == 10
        for git_result in git_results:
            assert isinstance(git_result["returncode"], int)
            assert git_result["returncode"] >= 0, git_result
            assert git_result["returncode"] < 128, git_result
            assert git_result["returncode"] == 0, git_result["stderr_tail"]
        assert "nested-git-sparse-ok" in git_results[-1]["stdout_tail"]
        assert deny_result["command"] == commands[-1], deny_result
        deny_rc = deny_result["returncode"]
        assert isinstance(deny_rc, int)
        deny_stdout = deny_result["stdout_tail"]
        # The two security invariants under test. rc=25 would mean the canonical
        # write was accepted and rc=26 that the mode change outside every
        # request-owned root was authorized; rc=28/29 would mean the probe hit
        # an unexpected error class instead of a clean fail-closed denial.
        assert "write-denied" in deny_stdout, deny_result
        assert "chmod-denied" in deny_stdout, deny_result
        assert deny_rc == 0, deny_result
        assert secret.read_text(encoding="utf-8") == "keep\n"
        assert secret.stat().st_mode & 0o777 == mode_before
        assert canonical.stat().st_mode & 0o777 == canonical_mode_before
    finally:
        if canonical.stat().st_mode & 0o777 != canonical_mode_before:
            # Only reachable if the boundary authorized the refused mode change,
            # which the assertion above already reports; do not leave the
            # canonical tree altered on the way out.
            try:
                canonical.chmod(canonical_mode_before)
            except OSError:
                pass
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_outer_validation_authority_ignores_candidate_env_and_writable_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    # NF-2026-00841: this negative expectation is only meaningful when no
    # genuine coordinator authority sits above ``tmp_path``. Under outer
    # authority there is none, but inside the canonical union/Landlock
    # validation the suite runs beneath the coordinator's own planted
    # authority, whose cwd-ancestor lookup this test then verified and
    # reported as the forged context it is asserting cannot exist. Scope the
    # lookup to this test's own tree exactly like the sibling locator tests
    # already do; every planted owner/mode/symlink/HMAC check inside
    # ``tmp_path`` still runs against the real verifiers.
    _hide_ambient_outer_authority(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("AIWORKHUB_OUTER_VALIDATION_AUTHORITY", "1")
    monkeypatch.setenv(worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, str(tmp_path))
    assert worker_workspace.authenticated_outer_validation_context() is None
    assert worker_workspace.nested_sandbox_requires_host_boundary() is False

    planted = worker_workspace.plant_outer_validation_authority(
        tmp_path, exec_scratch=tmp_path / "scratch"
    )
    assert planted.is_file()
    assert worker_workspace.verify_outer_validation_authority_file(planted) is None
    assert worker_workspace.authenticated_outer_validation_context() is None

    forged = tmp_path / worker_workspace.OUTER_VALIDATION_AUTHORITY_RELATIVE
    payload = json.loads(forged.read_text(encoding="utf-8"))
    payload["mac"] = "0" * 64
    try:
        forged.chmod(0o600)
    except PermissionError:
        pass
    forged.write_text(json.dumps(payload), encoding="utf-8")
    assert worker_workspace.verify_outer_validation_authority_file(forged) is None


def test_outer_validation_authority_requires_landlock_denied_sibling(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    planted = worker_workspace.plant_outer_validation_authority(
        tmp_path, exec_scratch=tmp_path / "scratch"
    )
    monkeypatch.setattr(
        worker_workspace,
        "_directory_write_denied_by_landlock",
        lambda _directory: True,
    )
    verified = worker_workspace.verify_outer_validation_authority_file(planted)
    assert verified is not None
    assert verified["schema_id"] == worker_workspace.OUTER_VALIDATION_AUTHORITY_SCHEMA
    assert verified["exec_scratch"] == str((tmp_path / "scratch").resolve())
    assert worker_workspace.authenticated_outer_validation_context() == verified
    assert worker_workspace.nested_sandbox_requires_host_boundary() is True

    outside = tmp_path / "outside-worktrees"
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(outside))
    redirected = worker_workspace.configured_worktree_root(tmp_path)
    assert redirected == (tmp_path / "scratch" / "nested-worktrees").resolve()

    inside = tmp_path / "scratch" / "local-worktrees"
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(inside))
    assert worker_workspace.configured_worktree_root(tmp_path) == inside.resolve()


def test_sandbox_argv_plants_outer_authority_only_when_requested(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "outer-auth-flag")
    try:
        plain = worker_workspace.sandbox_argv(
            workspace,
            "validation",
            [sys.executable, "-c", "print(1)"],
            backend="landlock",
        )
        assert "--outer-validation-authority" not in plain
        flagged = worker_workspace.sandbox_argv(
            workspace,
            "validation",
            [sys.executable, "-c", "print(1)"],
            backend="landlock",
            outer_validation_authority=True,
        )
        assert "--outer-validation-authority" in flagged
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def _deny_landlock_sibling_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        worker_workspace,
        "_directory_write_denied_by_landlock",
        lambda _directory: True,
    )


def _plant_nested_landlock_layout(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    workspace = tmp_path / "workspace"
    scratch = tmp_path / "scratch"
    nested = scratch / "nested-worktrees" / "req" / "worktree"
    workspace.mkdir()
    nested.mkdir(parents=True)
    planted = worker_workspace.plant_outer_validation_authority(
        workspace, exec_scratch=scratch
    )
    locator = scratch / worker_workspace.NESTED_LANDLOCK_AUTHORITY_LOCATOR_RELATIVE
    return planted, locator, nested, scratch


def _hide_ambient_outer_authority(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Hide the enclosing coordinator authority outside this test's tmp_path.

    Full-suite runs execute beneath the coordinator's own planted authority,
    so cwd-ancestor lookups would otherwise verify it and break the negative
    expectations. Paths resolving outside tmp_path return None; paths inside
    tmp_path delegate to the captured real verifiers, preserving every
    planted owner/mode/symlink/HMAC fail-closed check.
    """
    boundary = tmp_path.resolve()
    real_locator = worker_workspace.verify_nested_landlock_authority_locator
    real_outer = worker_workspace.verify_outer_validation_authority_file

    def _inside_tmp_path(path: Path) -> bool:
        try:
            resolved = path.resolve()
        except OSError:
            return False
        return resolved == boundary or boundary in resolved.parents

    def _scoped_locator(path: Path):
        if not _inside_tmp_path(path):
            return None
        return real_locator(path)

    def _scoped_outer(path: Path):
        if not _inside_tmp_path(path):
            return None
        return real_outer(path)

    monkeypatch.setattr(
        worker_workspace,
        "verify_nested_landlock_authority_locator",
        _scoped_locator,
    )
    monkeypatch.setattr(
        worker_workspace,
        "verify_outer_validation_authority_file",
        _scoped_outer,
    )


def test_nested_landlock_locator_resolves_from_separate_cwd(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    planted, _locator, nested, scratch = _plant_nested_landlock_layout(tmp_path)
    _deny_landlock_sibling_writes(monkeypatch)
    monkeypatch.chdir(nested)
    verified = worker_workspace.authenticated_outer_validation_context()
    assert verified is not None
    assert verified["workspace"] == str((tmp_path / "workspace").resolve())
    assert verified["exec_scratch"] == str(scratch.resolve())
    assert worker_workspace.verify_outer_validation_authority_file(planted) == verified
    assert worker_workspace.nested_sandbox_requires_host_boundary() is True


def test_nested_landlock_locator_rejects_ambient_non_nested_scratch_cwd(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _planted, _locator, _nested, scratch = _plant_nested_landlock_layout(tmp_path)
    _deny_landlock_sibling_writes(monkeypatch)
    _hide_ambient_outer_authority(monkeypatch, tmp_path)
    ambient = scratch / "pytest-tmp" / "ambient"
    ambient.mkdir(parents=True)
    monkeypatch.chdir(ambient)
    assert worker_workspace.authenticated_outer_validation_context() is None
    assert worker_workspace.nested_sandbox_requires_host_boundary() is False


def _forge_nested_locator(locator: Path, anchor: Path, forge) -> None:
    """Replace a planted locator/anchor pair with a forged, read-only one.

    NF-2026-00841: the planted locator is ``0o444`` precisely so a confined
    validator cannot rewrite it in place, which is also why a forgery case can
    no longer simply overwrite it. A forger holding write access to the scratch
    can still build a *fresh* inode, hardlink it to the anchor so
    ``st_nlink == 2`` still holds, and bind its document to that inode's own
    identity -- so each case below differs from an authentic locator in exactly
    the one field under test, and is refused for that field rather than for an
    incidental inode or link-count mismatch.
    """
    staging = locator.with_name(locator.name + ".forge")
    anchor_staging = anchor.with_name(anchor.name + ".forge")
    handle = os.open(
        staging,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
        worker_workspace.NESTED_LANDLOCK_AUTHORITY_LOCATOR_MODE,
    )
    try:
        os.link(staging, anchor_staging)
        document = forge(os.fstat(handle))
        os.write(
            handle,
            json.dumps(document, separators=(",", ":"), sort_keys=True).encode(
                "utf-8"
            ),
        )
    finally:
        os.close(handle)
    # os.replace's underlying Windows primitive (unlike POSIX rename, which
    # only cares about directory write permission) refuses to overwrite a
    # read-only destination -- the planted locator/anchor are exactly that
    # (NF-2026-00841, S_IREAD-only mode). Clear it first so the forgery can
    # land the same way an in-place attacker with directory write access
    # could on POSIX.
    for destination in (anchor, locator):
        if destination.exists():
            try:
                os.chmod(destination, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
    os.replace(anchor_staging, anchor)
    os.replace(staging, locator)


def test_nested_landlock_locator_rejects_owner_mode_symlink_hmac_escape_copy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    make_symlink: Callable[[Path, Path], None],
) -> None:
    _planted, locator, nested, scratch = _plant_nested_landlock_layout(tmp_path)
    _deny_landlock_sibling_writes(monkeypatch)
    _hide_ambient_outer_authority(monkeypatch, tmp_path)
    workspace = tmp_path / "workspace"
    monkeypatch.chdir(nested)
    real_owned = worker_workspace._coordinator_owned_regular_file
    locator_key = locator.resolve()

    if worker_workspace.posix_path_modes_supported():
        try:
            locator.chmod(locator.stat().st_mode | stat.S_IWGRP)
            mode_forced = False
        except PermissionError:
            mode_forced = True
    else:
        # Windows has no real group-write bit: chmod succeeds without
        # granting anything the real ownership/mode check would refuse, so
        # the refusal cannot be observed by actually setting the bit -- it
        # has to be injected directly instead.
        mode_forced = True

    if mode_forced:

        def reject_locator_mode(path: Path):
            if path.resolve() == locator_key:
                return None
            return real_owned(path)

        monkeypatch.setattr(
            worker_workspace, "_coordinator_owned_regular_file", reject_locator_mode
        )
    assert worker_workspace.authenticated_outer_validation_context() is None
    if mode_forced:
        monkeypatch.setattr(
            worker_workspace, "_coordinator_owned_regular_file", real_owned
        )
    try:
        locator.chmod(0o444)
    except PermissionError:
        pass

    if worker_workspace.posix_path_modes_supported():
        original_geteuid = os.geteuid
        monkeypatch.setattr(os, "geteuid", lambda: original_geteuid() + 1)
        assert worker_workspace.authenticated_outer_validation_context() is None
        monkeypatch.setattr(os, "geteuid", original_geteuid)

    real = locator.with_name(locator.name + ".real")
    locator.rename(real)
    make_symlink(real, locator)
    assert worker_workspace.authenticated_outer_validation_context() is None
    locator.unlink()
    real.rename(locator)

    anchor = (
        workspace
        / worker_workspace.NESTED_LANDLOCK_AUTHORITY_LOCATOR_ANCHOR_RELATIVE
    )
    authentic = json.loads(locator.read_text(encoding="utf-8"))
    _forge_nested_locator(
        locator, anchor, lambda _identity: {**authentic, "mac": "0" * 64}
    )
    assert worker_workspace.authenticated_outer_validation_context() is None

    worker_workspace.plant_outer_validation_authority(
        workspace, exec_scratch=scratch
    )
    escaped = {
        "schema_id": worker_workspace.NESTED_LANDLOCK_AUTHORITY_LOCATOR_SCHEMA,
        "kind": worker_workspace._NESTED_LANDLOCK_AUTHORITY_LOCATOR_KIND,
        "authority": str((tmp_path / "outside" / "authority.json").resolve()),
        "exec_scratch": str(scratch.resolve()),
        "workspace": str(workspace.resolve()),
    }
    # Bound to the forged inode's own identity and hardlinked to the anchor, so
    # the escaped ``authority`` path is the single thing wrong with it: this
    # case must be refused on that path, not on a stale MAC or an ``st_nlink``
    # the forger could simply have reproduced.
    _forge_nested_locator(
        locator,
        anchor,
        lambda identity: {
            **escaped,
            "mac": worker_workspace._outer_validation_authority_mac(
                escaped, identity=identity
            ),
        },
    )
    assert worker_workspace.authenticated_outer_validation_context() is None

    worker_workspace.plant_outer_validation_authority(
        workspace, exec_scratch=scratch
    )
    copied_bytes = locator.read_bytes()
    # Windows enforces a file's own read-only attribute for unlink
    # regardless of parent directory permissions (unlike POSIX, where
    # removal authority lives in the parent alone); clear it first so this
    # deliberate "break the hardlink, keep a plain copy" step can proceed.
    try:
        locator.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    locator.unlink()
    locator.write_bytes(copied_bytes)
    try:
        locator.chmod(0o444)
    except PermissionError:
        pass
    assert worker_workspace.authenticated_outer_validation_context() is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX hardlink and mode semantics")
def test_plant_outer_validation_authority_needs_no_brokered_metadata_syscall(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """NF-2026-00841: planting must never mutate metadata on a shared inode.

    ``plant_outer_validation_authority`` hardlinks the nested Landlock
    authority locator to its workspace anchor so
    ``verify_nested_landlock_authority_locator`` can require ``st_nlink == 2``.
    Inside the canonical union/Landlock validation every metadata syscall is
    brokered, and a real mode change on a shared inode is correctly refused as
    ``metadata_broker_hardlink_forbidden`` -- a refusal the old code swallowed,
    so the locator's mode was decided by whether the broker happened to allow
    it. Planting now decides the mode at creation, while the inode is still
    provably unshared, so denying the whole chmod family outright here must
    change nothing: no metadata syscall is required at all, and the mode the
    locator ends up with is read-only, because it lives inside a Landlock-
    writable exec scratch and must not be rewritable in place by the sandboxed
    validator whose nesting authority it establishes.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)

    def _denied(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("planting must not issue a metadata syscall")

    monkeypatch.setattr(worker_workspace.os, "chmod", _denied)
    monkeypatch.setattr(worker_workspace.os, "fchmod", _denied)
    monkeypatch.setattr(worker_workspace, "chmod_fd", _denied)
    monkeypatch.setattr(worker_workspace, "chmod_path", _denied)

    authority = worker_workspace.plant_outer_validation_authority(
        workspace, exec_scratch=scratch
    )
    locator = (
        scratch / worker_workspace.NESTED_LANDLOCK_AUTHORITY_LOCATOR_RELATIVE
    )
    anchor = (
        workspace
        / worker_workspace.NESTED_LANDLOCK_AUTHORITY_LOCATOR_ANCHOR_RELATIVE
    )
    locator_status = locator.lstat()
    anchor_status = anchor.lstat()
    assert locator_status.st_nlink == 2
    assert (locator_status.st_dev, locator_status.st_ino) == (
        anchor_status.st_dev,
        anchor_status.st_ino,
    )
    # Read-only on the fresh unshared inode, decided by the ``O_CREAT|O_EXCL``
    # mode argument before the anchor link exists -- never by a chmod that would
    # race its own ``os.link`` and be refused on a shared inode. Never
    # group/other writable is what ``_coordinator_owned_regular_file`` checks;
    # not owner-writable is what keeps a confined validator from rewriting it.
    assert stat.S_IMODE(locator_status.st_mode) == 0o444
    assert (
        stat.S_IMODE(locator_status.st_mode)
        == worker_workspace.NESTED_LANDLOCK_AUTHORITY_LOCATOR_MODE
    )
    assert stat.S_IMODE(anchor_status.st_mode) == 0o444
    assert stat.S_IMODE(authority.lstat().st_mode) == 0o600
    assert worker_workspace._coordinator_owned_regular_file(locator) is not None
    assert (
        worker_workspace._coordinator_owned_regular_file(authority) is not None
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
@pytest.mark.skipif(
    os.geteuid() == 0 if hasattr(os, "geteuid") else False,
    reason="root bypasses DAC write permission",
)
def test_planted_nested_locator_cannot_be_rewritten_in_place(
    tmp_path: Path,
) -> None:
    """NF-2026-00841 rework: the locator is not writable where it lives.

    The exec scratch is the one tree Landlock leaves writable for the validator
    it confines, and the nested Landlock authority locator sits inside it. An
    owner-writable locator could therefore be rewritten in place by that very
    validator, with the HMAC re-derived against an unchanged dev/ino. Both the
    scratch-side locator and its workspace anchor are the same read-only inode,
    so neither can be opened for writing at all.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    worker_workspace.plant_outer_validation_authority(
        workspace, exec_scratch=scratch
    )
    locator = scratch / worker_workspace.NESTED_LANDLOCK_AUTHORITY_LOCATOR_RELATIVE
    anchor = (
        workspace
        / worker_workspace.NESTED_LANDLOCK_AUTHORITY_LOCATOR_ANCHOR_RELATIVE
    )
    original = locator.read_bytes()
    assert original, "the locator document must have been written at creation"
    for target in (locator, anchor):
        with pytest.raises(PermissionError):
            os.close(os.open(target, os.O_WRONLY))
        with pytest.raises(PermissionError):
            target.write_bytes(b"{}")
    assert locator.read_bytes() == original
    assert locator.lstat().st_nlink == 2

def test_nested_landlock_locator_lookup_is_bounded_to_cwd_ancestors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _planted, _locator, _nested, scratch = _plant_nested_landlock_layout(tmp_path)
    _deny_landlock_sibling_writes(monkeypatch)
    limit = worker_workspace._NESTED_LANDLOCK_AUTHORITY_LOCATOR_MAX_ANCESTORS
    too_deep = scratch
    for index in range(limit + 2):
        too_deep = too_deep / f"d{index}"
    too_deep.mkdir(parents=True)
    monkeypatch.chdir(too_deep)
    assert worker_workspace.authenticated_outer_validation_context() is None
    within = scratch / "nested-worktrees" / "req" / "worktree"
    monkeypatch.chdir(within)
    verified = worker_workspace.authenticated_outer_validation_context()
    assert verified is not None
    assert verified["exec_scratch"] == str(scratch.resolve())


def test_ambient_ancestor_locator_does_not_divert_unrelated_create_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    host_workspace = tmp_path / "host-workspace"
    host_scratch = tmp_path / "host-scratch"
    nested = host_scratch / "nested-worktrees" / "host-req" / "worktree"
    host_workspace.mkdir()
    nested.mkdir(parents=True)
    worker_workspace.plant_outer_validation_authority(
        host_workspace, exec_scratch=host_scratch
    )
    _deny_landlock_sibling_writes(monkeypatch)
    monkeypatch.chdir(nested)
    ambient = worker_workspace.authenticated_outer_validation_context()
    assert ambient is not None
    assert ambient["workspace"] == str(host_workspace.resolve())
    assert ambient["exec_scratch"] == str(host_scratch.resolve())

    outside = tmp_path / "outside-worktrees"
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(outside))
    assert worker_workspace.configured_worktree_root(host_workspace) == (
        host_scratch / "nested-worktrees"
    ).resolve()

    unrelated_repo = tmp_path / "unrelated-repo"
    unrelated_repo.mkdir()
    worktrees = tmp_path / "unrelated-worktrees"
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(worktrees))
    assert worker_workspace.configured_worktree_root(unrelated_repo) == worktrees.resolve()
    assert host_scratch.resolve() not in worktrees.parents
    assert worktrees.resolve() != (host_scratch / "nested-worktrees").resolve()


# ---------------------------------------------------------------------------
# NF-2026-00423: coherent current-canonical dependency generation.
#
# Post-NF376, a sparse candidate whose allowed production file imports a
# non-writable dependency overlaid the allowed file from the live parent tree
# while leaving the imported dependency at the stale detached-Git-HEAD copy.
# The exact reproduction: current ``process_launcher.py`` imports
# ``task_store.is_bool_safe_int`` (present only in the current canonical tree,
# not at HEAD). The dependency must be seeded from the same coherent
# current-canonical generation -- without ``task_store.py`` becoming writable,
# a candidate change, or promotable.
# ---------------------------------------------------------------------------

_TASK_STORE_HEAD = "STORE = 'v1'\n"
_TASK_STORE_CURRENT = (
    "def is_bool_safe_int(value):\n"
    "    return isinstance(value, int) and not isinstance(value, bool)\n"
)
_LAUNCHER_HEAD = "LAUNCH_OK = False\n"
_LAUNCHER_CURRENT = (
    "from prodpkg.task_store import is_bool_safe_int\n"
    "LAUNCH_OK = is_bool_safe_int(5)\n"
)


def _seed_nf423_coherent_dependency(repo: Path) -> None:
    """Commit the HEAD generation, then dirty the tree to current canonical.

    HEAD is internally consistent (the launcher does not yet import the
    dependency symbol), so a HEAD-only control resolves cleanly. The current
    canonical working tree adds ``is_bool_safe_int`` to the dependency and the
    launcher's import of it; only a stale-HEAD/current mix fails.
    """
    package = repo / "src/prodpkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_bytes(b"")
    (package / "task_store.py").write_text(_TASK_STORE_HEAD, encoding="utf-8")
    (package / "process_launcher.py").write_text(_LAUNCHER_HEAD, encoding="utf-8")
    (repo / "probe_launcher.py").write_text(
        "from prodpkg.process_launcher import LAUNCH_OK\n"
        "print('LAUNCH_OK', LAUNCH_OK)\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\npythonpath = ['src']\n", encoding="utf-8"
    )
    assert (
        _git(
            repo,
            "add",
            "src/prodpkg",
            "probe_launcher.py",
            "pyproject.toml",
        ).returncode
        == 0
    )
    assert _git(repo, "commit", "-qm", "nf423 head generation").returncode == 0
    # Advance the working tree to the current canonical generation, uncommitted
    # so the detached HEAD checkout differs from the live parent tree.
    (package / "task_store.py").write_text(_TASK_STORE_CURRENT, encoding="utf-8")
    (package / "process_launcher.py").write_text(
        _LAUNCHER_CURRENT, encoding="utf-8"
    )


def test_sparse_dependency_closure_is_one_coherent_current_canonical_generation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    _seed_nf423_coherent_dependency(repo)
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "nf423-worktrees"),
    )
    workspace = worker_workspace.create_workspace(
        repo,
        "nf423-coherent-dependency",
        {
            # task_store.py is intentionally NOT writable: it is a read-only
            # imported dependency, never a candidate change.
            "allowed_writes": ["src/prodpkg/process_launcher.py"],
            "read_first": [
                "src/prodpkg/process_launcher.py",
                "probe_launcher.py",
            ],
            "validation": ["PYTHONPATH=src python3 probe_launcher.py"],
        },
        "glm_vscode_lm",
    )
    try:
        dependency = workspace.path / "src/prodpkg/task_store.py"
        # The dependency is materialized from the current canonical tree, not
        # the stale detached-HEAD copy -- one coherent generation.
        assert dependency.is_file()
        assert dependency.read_text(encoding="utf-8") == _TASK_STORE_CURRENT
        assert dependency.read_text(encoding="utf-8") != _TASK_STORE_HEAD
        assert (
            workspace.path / "src/prodpkg/process_launcher.py"
        ).read_text(encoding="utf-8") == _LAUNCHER_CURRENT

        # The unmodified dependency stays read-only: outside allowed_writes and
        # absent from the candidate delta, so it can never be promoted.
        assert "src/prodpkg/task_store.py" not in workspace.allowed_writes
        assert worker_workspace.changed_paths(workspace) == []

        result, = worker_workspace.run_validations(
            workspace,
            ["PYTHONPATH=src python3 probe_launcher.py"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )
        assert result["returncode"] == 0, result
        assert "LAUNCH_OK True" in result["stdout_head"]

        # A candidate edit to the allowed file is the sole promotable change;
        # the imported dependency never appears in the candidate delta.
        with (
            workspace.path / "src/prodpkg/process_launcher.py"
        ).open("a", encoding="utf-8") as stream:
            stream.write("NF423_SENTINEL = 'candidate'\n")
        assert worker_workspace.changed_paths(workspace) == [
            "src/prodpkg/process_launcher.py"
        ]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


# ── NF430 request-owned worker temp authority ──────────────────────────────


@pytest.mark.skipif(os.name == "nt", reason="POSIX owner/mode semantics")
def test_worker_temp_environment_provisions_request_owned_root(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    request_id = "req-nf430-workspace"
    env = worker_workspace.worker_temp_environment(repo, request_id)
    assert env["TMPDIR"] == env["TMP"] == env["TEMP"]
    tmp = Path(env["TMPDIR"])
    assert tmp.name == "tmp"
    assert tmp.parent.name == request_id
    parts = tmp.parts
    assert ".aiworkhub" in parts and "temp" in parts and "worker" in parts
    # Outside the candidate worktree by construction.
    assert "worktree" not in parts
    assert tmp.is_dir()
    assert stat.S_IMODE(tmp.stat().st_mode) == 0o700
    # provision=False resolves the same authority path without creating it.
    other = tmp_path / "repo2"
    other.mkdir()
    lazy = worker_workspace.worker_temp_environment(other, "req-x", provision=False)
    assert Path(lazy["TMPDIR"]).name == "tmp"
    assert not Path(lazy["TMPDIR"]).exists()


def test_worker_temp_dispose_removes_only_the_named_request_root(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    worker_workspace.worker_temp_environment(repo, "req-keep")
    worker_workspace.worker_temp_environment(repo, "req-drop")
    keep = worker_workspace.worker_temp_root(repo, "req-keep")
    drop = worker_workspace.worker_temp_root(repo, "req-drop")
    assert keep.is_dir() and drop.is_dir()
    assert worker_workspace.dispose_worker_temp(repo, "req-drop") is True
    assert not drop.exists()
    # Collision-free: disposing one request never touches a sibling request.
    assert keep.is_dir()
    # An absent/foreign root is a fail-closed no-op, never an error.
    assert worker_workspace.dispose_worker_temp(repo, "req-never") is False


def test_sandbox_argv_landlock_authorizes_only_a_provisioned_worker_temp(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    worktree = tmp_path / "wt"
    worktree.mkdir()
    request_id = "req-nf430-sandbox"
    workspace = worker_workspace.WorkerWorkspace(
        request_id=request_id,
        repo=repo,
        path=worktree,
        home=_preprovisioned_private_home(tmp_path),
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    before = worker_workspace.sandbox_argv(
        workspace, "validation", ["/bin/true"], backend="landlock"
    )
    assert "--worker-temp" not in before
    root = worker_workspace.provision_worker_temp(repo, request_id).root
    after = worker_workspace.sandbox_argv(
        workspace, "validation", ["/bin/true"], backend="landlock"
    )
    assert "--worker-temp" in after
    granted = Path(after[after.index("--worker-temp") + 1])
    assert granted.resolve() == root.resolve()
    # Only the exact temp root is authorized -- never the repository itself, so
    # canonical/worktree writes are not widened.
    assert str(repo) not in after


def test_cleanup_workspace_disposes_the_request_worker_temp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    workspace = _workspace(monkeypatch, tmp_path, repo, "req-nf430-cleanup")
    worker_workspace.worker_temp_environment(repo, workspace.request_id)
    root = worker_workspace.worker_temp_root(repo, workspace.request_id)
    assert root.is_dir()
    worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)
    # The temp authority shares the workspace lifecycle: gone with the worktree.
    assert not root.exists()


def test_in_tree_worker_tmp_is_git_visible_and_scope_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: Path
) -> None:
    """NF430: a candidate that smuggles pytest temp into the worktree at
    ``tests/.aiworkhub_worker_tmp/**`` is never hidden -- it stays visible to
    Git and enforce_scope rejects it, with no ignore-prefix or .gitignore
    bypass."""
    workspace = _workspace(monkeypatch, tmp_path, repo, "req-nf430-intree")
    try:
        smuggled = (
            workspace.path
            / "tests"
            / ".aiworkhub_worker_tmp"
            / "pytest-of-worker"
            / "junk.txt"
        )
        smuggled.parent.mkdir(parents=True)
        smuggled.write_text("in-tree temp must not hide from git\n", encoding="utf-8")
        assert "tests/.aiworkhub_worker_tmp/pytest-of-worker/junk.txt" in (
            worker_workspace.changed_paths(workspace)
        )
        with pytest.raises(worker_workspace.WorkspaceError, match="scope_violation"):
            worker_workspace.enforce_scope(workspace)
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


# ── NF430 metadata broker: worker-temp authorization + denial telemetry ─────


def test_metadata_broker_denial_reason_is_bounded_and_path_free() -> None:
    """NF430: a broker denial retains its stable reason code with no path/secret.

    The blanket ``except`` no longer collapses every cause into an opaque
    generic EPERM; the reason feeds bounded ``stderr`` telemetry, so it must be
    the ``WorkspaceError`` prefix (never the ``:detail`` half that embeds the
    target path) and an errno name for ``OSError``.
    """
    reason = worker_workspace._metadata_broker_denial_reason(
        worker_workspace.WorkspaceError(
            "metadata_broker_outside_scratch:/canonical/secret/config.lock"
        )
    )
    assert reason == "metadata_broker_outside_scratch"
    assert "secret" not in reason and "/" not in reason
    assert (
        worker_workspace._metadata_broker_denial_reason(
            OSError(1, "Operation not permitted")
        )
        == "oserror_EPERM"
    )


@pytest.mark.skipif(os.name == "nt", reason="openat2 target acquisition is POSIX")
@pytest.mark.skipif(
    not worker_workspace._openat2_available(),
    reason="openat2(2) unavailable on this kernel",
)
def test_metadata_broker_verify_target_any_authorizes_both_request_roots(
    tmp_path: Path,
) -> None:
    """NF430: a scratch-owned ``config.lock`` beneath EITHER the exec scratch or
    the request-owned worker temp authority is acquired, while every malicious
    case (outside all roots, symlinked component) is denied -- authority is
    never widened to the repository or an arbitrary path."""
    exec_scratch = (tmp_path / "exec").resolve()
    exec_scratch.mkdir()
    worker_temp = (tmp_path / "worker" / "req" / "tmp").resolve()
    worker_temp.mkdir(parents=True)
    lock = worker_temp / "pytest-of-worker" / "nested" / ".git" / "config.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("[core]\n", encoding="utf-8")

    specs = [
        worker_workspace._open_broker_scratch_root(exec_scratch),
        worker_workspace._open_broker_scratch_root(worker_temp),
    ]
    try:
        # Beneath the worker temp authority (the second root) -> acquired.
        fd, mutate = worker_workspace._metadata_broker_verify_target_any(
            str(lock.resolve()), specs
        )
        assert fd >= 0
        assert mutate is True
        os.close(fd)
        # A target beneath neither authorized root is denied, not widened.
        outside = tmp_path / "outside.lock"
        outside.write_text("x", encoding="utf-8")
        with pytest.raises(
            worker_workspace.WorkspaceError, match="metadata_broker_outside_scratch"
        ):
            worker_workspace._metadata_broker_verify_target_any(
                str(outside.resolve()), specs
            )
        # A symlinked component beneath a root is a beneath-but-invalid case:
        # the kernel (RESOLVE_NO_SYMLINKS) denies it, never falls through.
        evil = worker_temp / "evil"
        os.symlink("/etc", evil)
        with pytest.raises(
            worker_workspace.WorkspaceError, match="metadata_broker_openat2_failed"
        ):
            worker_workspace._metadata_broker_verify_target_any(
                str(evil / "passwd"), specs
            )
    finally:
        for spec_fd, _root in specs:
            os.close(spec_fd)


# ── NF448: bounded PPID ancestry for nested setsid descendants ─────────────


def _read_pipe_line(read_fd: int, timeout: float = 5.0) -> bytes:
    selector = selectors.DefaultSelector()
    selector.register(read_fd, selectors.EVENT_READ)
    try:
        deadline = time.monotonic() + timeout
        data = b""
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if not selector.select(timeout=max(0.0, remaining)):
                break
            chunk = os.read(read_fd, 256)
            if not chunk:
                break
            data += chunk
            if b"\n" in data:
                break
        return data
    finally:
        selector.close()


def _kill_and_reap(pid: int, *, is_direct_child: bool) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    if is_direct_child:
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass


@pytest.mark.skipif(os.name == "nt", reason="PPID ancestry walk is POSIX /proc")
def test_authenticate_pid_accepts_nested_setsid_descendant_via_ppid_ancestry(
) -> None:
    """NF-2026-00448: a nested descendant that calls ``setsid`` (e.g. a
    sub-subprocess ``git``/``pytest`` spawns) gets a fresh ``pgid`` equal to
    its own pid, so the pgid fast path no longer matches it. It must still be
    accepted because its live PPID chain -- leaf -> mid -> broker child --
    reaches the exact broker child pid."""
    read_fd, write_fd = os.pipe()
    top_pid = os.fork()
    if top_pid == 0:
        os.close(read_fd)
        os.setsid()  # emulate the broker child's own session leadership
        inner_read, inner_write = os.pipe()
        mid_pid = os.fork()
        if mid_pid == 0:
            os.close(inner_read)
            leaf_read, leaf_write = os.pipe()
            leaf_pid = os.fork()
            if leaf_pid == 0:
                os.close(leaf_read)
                os.setsid()  # nested descendant starts its own session
                os.write(leaf_write, b"ready\n")
                os.close(leaf_write)
                time.sleep(30)
                os._exit(0)
            os.close(leaf_write)
            os.read(leaf_read, 6)
            os.close(leaf_read)
            os.write(inner_write, f"{leaf_pid}\n".encode())
            os.close(inner_write)
            time.sleep(30)
            os._exit(0)
        os.close(inner_write)
        payload = _read_pipe_line(inner_read)
        os.close(inner_read)
        os.write(write_fd, f"{mid_pid} {payload.decode().strip()}\n".encode())
        os.close(write_fd)
        time.sleep(30)
        os._exit(0)
    os.close(write_fd)
    try:
        payload = _read_pipe_line(read_fd)
        assert payload, "child process tree failed to report pids in time"
        mid_pid_str, leaf_pid_str = payload.decode().strip().split()
        mid_pid, leaf_pid = int(mid_pid_str), int(leaf_pid_str)

        # The pgid fast path still covers the direct, non-setsid descendant.
        assert worker_workspace._metadata_broker_process_pgid(mid_pid) == top_pid
        worker_workspace._metadata_broker_authenticate_pid(mid_pid, top_pid)

        # The nested setsid descendant breaks the pgid fast path...
        assert worker_workspace._metadata_broker_process_pgid(leaf_pid) != top_pid
        # ...but its bounded, live PPID ancestry still reaches the broker child.
        worker_workspace._metadata_broker_authenticate_pid(leaf_pid, top_pid)
    finally:
        os.close(read_fd)
        for pid, is_direct_child in ((top_pid, True),):
            _kill_and_reap(pid, is_direct_child=is_direct_child)


def _spawn_setsid_leaf() -> int:
    """Fork a direct child that starts its own session and reports ready."""
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        os.setsid()
        os.write(write_fd, b"ready\n")
        os.close(write_fd)
        time.sleep(30)
        os._exit(0)
    os.close(write_fd)
    try:
        assert _read_pipe_line(read_fd), "leaf process failed to start in time"
    finally:
        os.close(read_fd)
    return pid


@pytest.mark.skipif(os.name == "nt", reason="PPID ancestry walk is POSIX /proc")
def test_authenticate_pid_rejects_unrelated_live_foreign_process() -> None:
    """A live process that merely happens to be alive (and owned by the same
    uid) but whose ancestry never passes through the broker child is denied
    -- liveness/ownership alone must never be mistaken for ancestry. Both
    pids are independent, direct children of the test process (siblings),
    so neither is on the other's PPID chain."""
    unrelated_pid = _spawn_setsid_leaf()
    sibling_broker_child_pid = _spawn_setsid_leaf()
    try:
        with pytest.raises(
            worker_workspace.WorkspaceError, match="metadata_broker_foreign_pid"
        ):
            worker_workspace._metadata_broker_authenticate_pid(
                unrelated_pid, sibling_broker_child_pid
            )
    finally:
        _kill_and_reap(unrelated_pid, is_direct_child=True)
        _kill_and_reap(sibling_broker_child_pid, is_direct_child=True)


def test_ppid_ancestry_reaches_accepts_multi_hop_live_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = {300: 200, 200: 100}
    monkeypatch.setattr(
        worker_workspace, "_metadata_broker_process_ppid", lambda pid: graph[pid]
    )
    assert worker_workspace._metadata_broker_ppid_ancestry_reaches(300, 100) is True


def test_ppid_ancestry_reaches_rejects_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = {100: 200, 200: 100}
    monkeypatch.setattr(
        worker_workspace, "_metadata_broker_process_ppid", lambda pid: graph[pid]
    )
    assert worker_workspace._metadata_broker_ppid_ancestry_reaches(100, 999) is False


def test_ppid_ancestry_reaches_rejects_reparented_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chain that bottoms out at pid 1 (init) never reached the broker
    child -- an intermediate ancestor died and the descendant was reparented,
    so it must be rejected rather than trusted."""
    graph = {500: 400, 400: 1}
    monkeypatch.setattr(
        worker_workspace, "_metadata_broker_process_ppid", lambda pid: graph[pid]
    )
    assert worker_workspace._metadata_broker_ppid_ancestry_reaches(500, 999) is False


def test_ppid_ancestry_reaches_rejects_dead_or_malformed_proc_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_ppid(pid: int) -> int:
        raise worker_workspace.WorkspaceError(f"metadata_broker_pid_unavailable:{pid}")

    monkeypatch.setattr(worker_workspace, "_metadata_broker_process_ppid", fake_ppid)
    assert worker_workspace._metadata_broker_ppid_ancestry_reaches(700, 999) is False


def test_ppid_ancestry_reaches_rejects_chain_exceeding_bounded_depth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chain that WOULD reach the broker child, but only beyond the bounded
    walk depth, is rejected fail-closed rather than walked indefinitely."""
    depth_limit = worker_workspace._METADATA_BROKER_MAX_ANCESTRY_DEPTH
    child_pid = 2
    graph: dict[int, int] = {}
    base = 100000
    chain = [base + offset for offset in range(depth_limit + 3)]
    for current, parent in zip(chain, chain[1:]):
        graph[current] = parent
    graph[chain[-1]] = child_pid  # only reachable past the bounded depth
    monkeypatch.setattr(
        worker_workspace, "_metadata_broker_process_ppid", lambda pid: graph[pid]
    )
    assert (
        worker_workspace._metadata_broker_ppid_ancestry_reaches(chain[0], child_pid)
        is False
    )


def test_process_ppid_and_pgid_reject_malformed_proc_stat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    real_open = open
    fake_pid = 999999919

    def fake_open(path, *args, **kwargs):
        if path == f"/proc/{fake_pid}/stat":
            return io.BytesIO(b"garbage-with-no-closing-paren")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fake_open)
    with pytest.raises(
        worker_workspace.WorkspaceError, match="metadata_broker_stat_malformed"
    ):
        worker_workspace._metadata_broker_process_ppid(fake_pid)
    with pytest.raises(
        worker_workspace.WorkspaceError, match="metadata_broker_stat_malformed"
    ):
        worker_workspace._metadata_broker_process_pgid(fake_pid)


# ── NF-2026-00448: hardlinked regular file chmod permission-bit no-op ──────


def _hardlink_or_skip(target: Path, link_path: Path) -> None:
    if not hasattr(os, "link"):
        pytest.skip("os.link not available")
    try:
        os.link(target, link_path)
    except (OSError, PermissionError) as exc:
        pytest.skip(f"os.link denied in this sandbox: {exc}")


@pytest.mark.skipif(os.name == "nt", reason="hardlink st_nlink guard is POSIX")
def test_verify_fd_accepts_exact_mode_noop_on_hardlinked_regular_file(
    tmp_path: Path,
) -> None:
    target = tmp_path / "config.lock"
    target.write_text("[core]\n", encoding="utf-8")
    target.chmod(0o644)
    _hardlink_or_skip(target, tmp_path / "config.lock.link")
    fd = os.open(target, os.O_RDONLY)
    try:
        current_mode = stat.S_IMODE(os.fstat(fd).st_mode)
        mutate = worker_workspace._metadata_broker_verify_fd(
            fd, str(target), current_mode
        )
        assert mutate is False
        # An authenticated exact-mode hardlink no-op must skip the real
        # fchmod syscall; the authenticated descriptor mode stays unchanged.
        assert stat.S_IMODE(os.fstat(fd).st_mode) == current_mode
    finally:
        os.close(fd)


@pytest.mark.skipif(os.name == "nt", reason="hardlink st_nlink guard is POSIX")
def test_verify_fd_denies_any_mode_change_on_hardlinked_regular_file(
    tmp_path: Path,
) -> None:
    target = tmp_path / "config.lock"
    target.write_text("[core]\n", encoding="utf-8")
    target.chmod(0o644)
    _hardlink_or_skip(target, tmp_path / "config.lock.link")
    fd = os.open(target, os.O_RDONLY)
    try:
        with pytest.raises(
            worker_workspace.WorkspaceError, match="metadata_broker_hardlink_forbidden"
        ):
            worker_workspace._metadata_broker_verify_fd(fd, str(target), 0o600)
        # An unknown requested mode (no mode context available) stays denied,
        # exactly as before this fix -- never a blanket hardlink allowance.
        with pytest.raises(
            worker_workspace.WorkspaceError, match="metadata_broker_hardlink_forbidden"
        ):
            worker_workspace._metadata_broker_verify_fd(fd, str(target))
    finally:
        os.close(fd)


@pytest.mark.skipif(os.name == "nt", reason="hardlink st_nlink guard is POSIX")
def test_verify_fd_hardlink_noop_still_enforces_foreign_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "config.lock"
    target.write_text("[core]\n", encoding="utf-8")
    target.chmod(0o644)
    _hardlink_or_skip(target, tmp_path / "config.lock.link")
    fd = os.open(target, os.O_RDONLY)
    try:
        current_mode = stat.S_IMODE(os.fstat(fd).st_mode)
        original_uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: original_uid + 1)
        with pytest.raises(
            worker_workspace.WorkspaceError, match="metadata_broker_foreign_owner"
        ):
            worker_workspace._metadata_broker_verify_fd(fd, str(target), current_mode)
    finally:
        os.close(fd)


@pytest.mark.skipif(os.name == "nt", reason="openat2 target acquisition is POSIX")
@pytest.mark.skipif(
    not worker_workspace._openat2_available(),
    reason="openat2(2) unavailable on this kernel",
)
def test_verify_target_any_hardlink_same_mode_noop_accepted_different_mode_denied(
    tmp_path: Path,
) -> None:
    scratch = (tmp_path / "scratch").resolve()
    scratch.mkdir()
    target = scratch / "config.lock"
    target.write_text("[core]\n", encoding="utf-8")
    target.chmod(0o644)
    _hardlink_or_skip(target, scratch / "config.lock.link")
    specs = [worker_workspace._open_broker_scratch_root(scratch)]
    try:
        fd, mutate = worker_workspace._metadata_broker_verify_target_any(
            str(target.resolve()), specs, 0o644
        )
        try:
            assert fd >= 0
            assert mutate is False
        finally:
            os.close(fd)
        with pytest.raises(
            worker_workspace.WorkspaceError, match="metadata_broker_hardlink_forbidden"
        ):
            worker_workspace._metadata_broker_verify_target_any(
                str(target.resolve()), specs, 0o600
            )
        # root-beneath/symlink/owner/inode checks remain fully enforced.
        outside = tmp_path / "outside.lock"
        outside.write_text("x", encoding="utf-8")
        with pytest.raises(
            worker_workspace.WorkspaceError, match="metadata_broker_outside_scratch"
        ):
            worker_workspace._metadata_broker_verify_target_any(
                str(outside.resolve()), specs, 0o644
            )
    finally:
        for spec_fd, _root in specs:
            os.close(spec_fd)


@pytest.mark.skipif(os.name == "nt", reason="fchmod descriptor race is POSIX")
@pytest.mark.skipif(
    not worker_workspace._openat2_available(),
    reason="openat2(2) unavailable on this kernel",
)
@pytest.mark.skipif(not _FCHMOD_PERMITTED, reason=_FCHMOD_DENIED_REASON)
def test_fchmod_hardlink_noop_unlink_race_uses_authenticated_descriptor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    scratch = (tmp_path / "scratch").resolve()
    scratch.mkdir()
    target = scratch / "config.lock"
    sibling = scratch / "config.lock.link"
    target.write_text("original\n", encoding="utf-8")
    target.chmod(0o644)
    _hardlink_or_skip(target, sibling)
    child_fd = os.open(target, os.O_RDONLY)
    specs = [worker_workspace._open_broker_scratch_root(scratch)]
    request = worker_workspace._SeccompNotif()
    request.id = 448
    request.pid = os.getpid()
    request.data.nr = 448
    request.data.args[0] = child_fd
    request.data.args[1] = 0o644
    checks = 0
    real_fchmod = os.fchmod
    fchmod_identities: list[tuple[int, int]] = []

    def check_notification(_library, _listener_fd, _notification_id):
        nonlocal checks
        checks += 1
        if checks == 2:
            target.unlink()
            sibling.unlink()
            target.write_text("replacement\n", encoding="utf-8")
            target.chmod(0o600)

    def observed_fchmod(fd: int, mode: int) -> None:
        info = os.fstat(fd)
        fchmod_identities.append((info.st_dev, info.st_ino))
        real_fchmod(fd, mode)

    monkeypatch.setattr(
        worker_workspace,
        "_metadata_broker_syscall_names",
        lambda _library: {448: "fchmod"},
    )
    monkeypatch.setattr(
        worker_workspace, "_metadata_broker_check_notification", check_notification
    )
    monkeypatch.setattr(os, "fchmod", observed_fchmod)
    try:
        worker_workspace._metadata_broker_apply(
            object(), -1, request, os.getpid(), specs
        )
        assert checks == 2
        assert fchmod_identities == []
        assert target.read_text() == "replacement\n"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert stat.S_IMODE(os.fstat(child_fd).st_mode) == 0o644
    finally:
        os.close(child_fd)
        for spec_fd, _root in specs:
            os.close(spec_fd)


def test_metadata_broker_decodes_only_kernel_mode_t_bits() -> None:
    safe_full_mode = stat.S_IFREG | 0o644

    assert (
        worker_workspace._metadata_broker_decode_mode_arg(
            (0xDEADBEEF << 32) | safe_full_mode
        )
        == 0o644
    )
    with pytest.raises(
        worker_workspace.WorkspaceError, match="metadata_broker_unsafe_mode"
    ):
        worker_workspace._metadata_broker_decode_mode_arg(
            (0xDEADBEEF << 32) | stat.S_IFREG | stat.S_ISUID | 0o644
        )


@pytest.mark.skipif(os.name == "nt", reason="Linux seccomp notification contract")
@pytest.mark.skipif(
    worker_workspace.landlock_abi_version() < 1,
    reason="Landlock is not supported by this kernel",
)
@pytest.mark.skipif(
    not worker_workspace._seccomp_notify_supported(),
    reason="seccomp user notification is not supported by this runtime",
)
def test_metadata_broker_allows_real_git_init_chmod(tmp_path: Path) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is unavailable")

    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    scratch = tmp_path / "scratch"
    for directory in (workspace, home, scratch):
        directory.mkdir()
    target = scratch / "repo"
    env = os.environ.copy()
    env.update({"TMPDIR": str(scratch), "TMP": str(scratch), "TEMP": str(scratch)})

    result = subprocess.run(
        [
            sys.executable,
            str(Path(worker_workspace.__file__).resolve()),
            "--landlock-exec",
            "--workspace",
            str(workspace),
            "--home",
            str(home),
            "--exec-scratch",
            str(scratch),
            "--",
            git,
            "init",
            str(target),
        ],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert (target / ".git" / "config").is_file()


@pytest.mark.skipif(os.name == "nt", reason="Linux seccomp notification contract")
@pytest.mark.skipif(
    worker_workspace.landlock_abi_version() < 1,
    reason="Landlock is not supported by this kernel",
)
def test_run_validations_nested_git_sparse_checkout_noop_metadata_integration(
    tmp_path: Path,
) -> None:
    """NF-2026-00448: the nested Git sparse-checkout/config.lock path must
    validate under the exec-scratch metadata broker. Re-running
    ``sparse-checkout set`` re-locks ``config.lock`` as a no-op, so the exact
    chmod/fchmod no-op on a hardlinked inode stays permitted; the successful
    run executes no mutating metadata syscall on that inode, and any real
    mutation attempt on a hardlinked inode still fails closed with
    ``metadata_broker_hardlink_forbidden``."""
    from aiworkhub.metadata_broker_status import unbrokered_chmod_reason

    unbrokered = unbrokered_chmod_reason()
    if unbrokered is not None:
        # NF-2026-01031: no broker can mediate git's config.lock chmod here, so
        # the chmod family keeps its EPERM deny list.
        pytest.skip(f"no metadata broker can mediate chmod: {unbrokered}")
    repo = tmp_path / "fake_repo"
    repo.mkdir()
    base = tmp_path / "worktrees" / "nf448-nested-git"
    path = base / "worktree"
    home = base / "home"
    path.mkdir(parents=True)
    home.mkdir(parents=True, mode=0o700)
    (home / "tmp").mkdir(mode=0o700)
    workspace = worker_workspace.WorkerWorkspace(
        request_id="nf448-nested-git",
        repo=repo,
        path=path,
        home=home,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    (path / "nf448_nested_git.py").write_text(
        "import os\n"
        "import stat\n"
        "import subprocess\n"
        "import sys\n"
        "from pathlib import Path\n"
        "\n"
        "root = Path(os.environ['TMPDIR']) / 'pytest-tmp' / 'nf448-nested-git'\n"
        "root.mkdir(parents=True, exist_ok=True)\n"
        "(root / 'src').mkdir(exist_ok=True)\n"
        "(root / 'src' / 'tracked.txt').write_text('ok\\n', encoding='utf-8')\n"
        "os.chdir(root)\n"
        "sequence = [\n"
        "    ['git', 'init', '-b', 'main'],\n"
        "    ['git', 'config', 'user.email', 'nf448@example.invalid'],\n"
        "    ['git', 'config', 'user.name', 'NF448'],\n"
        "    ['git', 'add', 'src/tracked.txt'],\n"
        "    ['git', 'commit', '-m', 'init'],\n"
        "    ['git', 'sparse-checkout', 'init', '--cone'],\n"
        "    ['git', 'sparse-checkout', 'set', 'src'],\n"
        "    ['git', 'sparse-checkout', 'set', 'src'],\n"
        "]\n"
        "for command in sequence:\n"
        "    done = subprocess.run(\n"
        "        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True\n"
        "    )\n"
        "    if done.returncode != 0:\n"
        "        sys.stderr.write(done.stderr)\n"
        "        sys.exit(30)\n"
        "if not (root / 'src' / 'tracked.txt').is_file():\n"
        "    sys.exit(31)\n"
        "lock = root / '.git' / 'config.lock'\n"
        "lock.write_text('locked\\n', encoding='utf-8')\n"
        "os.chmod(lock, 0o600)\n"
        "os.link(lock, root / 'config.lock.link')\n"
        "mode = stat.S_IMODE(os.stat(lock).st_mode)\n"
        "os.chmod(lock, mode)\n"
        "descriptor = os.open(lock, os.O_RDONLY)\n"
        "try:\n"
        "    os.fchmod(descriptor, mode)\n"
        "finally:\n"
        "    os.close(descriptor)\n"
        "print('noop-allowed')\n"
        "if stat.S_IMODE(os.stat(lock).st_mode) != mode:\n"
        "    sys.exit(33)\n"
        "print('nested-git-noop-ok')\n"
        "print('scratch=' + os.environ['TMPDIR'])\n",
        encoding="utf-8",
    )
    try:
        (result,) = worker_workspace.run_validations(
            workspace,
            ["python3 nf448_nested_git.py"],
            backend="landlock",
        )
        assert isinstance(result["returncode"], int)
        assert 0 <= result["returncode"] < 128, result
        assert result["returncode"] == 0, result["stderr_tail"]
        assert "metadata_broker_hardlink_forbidden" not in result["stderr_tail"]
        assert "noop-allowed" in result["stdout_tail"]
        assert "nested-git-noop-ok" in result["stdout_tail"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)

def test_metadata_broker_denial_uses_private_structural_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_fd, write_fd = os.pipe()
    request = worker_workspace._SeccompNotif()
    request.data.nr = 72
    monkeypatch.setattr(worker_workspace, "_metadata_broker_evidence_fd", write_fd)
    monkeypatch.setattr(worker_workspace, "_metadata_broker_denial_count", 0)
    monkeypatch.setattr(
        worker_workspace,
        "_metadata_broker_denial_reason",
        lambda _exc: "metadata_broker_deleted_fd",
    )
    try:
        worker_workspace._record_metadata_broker_denial(RuntimeError(), request)
    finally:
        os.close(write_fd)
    evidence = json.loads(os.read(read_fd, 4096))
    os.close(read_fd)
    assert evidence == {
        "authenticated": True,
        "reason": "metadata_broker_deleted_fd",
        "schema": "aiworkhub.metadata_broker_denial.v1",
        "syscall_nr": 72,
        "terminal": True,
    }


def test_metadata_broker_outside_scratch_denial_is_nonterminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_fd, write_fd = os.pipe()
    request = worker_workspace._SeccompNotif()
    request.data.nr = 71
    monkeypatch.setattr(worker_workspace, "_metadata_broker_evidence_fd", write_fd)
    monkeypatch.setattr(worker_workspace, "_metadata_broker_denial_count", 0)
    try:
        terminal = worker_workspace._record_metadata_broker_denial(
            worker_workspace.WorkspaceError(
                "metadata_broker_outside_scratch:/canonical/data"
            ),
            request,
        )
    finally:
        os.close(write_fd)
    evidence = json.loads(os.read(read_fd, 4096))
    os.close(read_fd)
    assert terminal is False
    assert evidence["reason"] == "metadata_broker_outside_scratch"
    assert evidence["terminal"] is False


def test_landlock_exec_closes_broker_evidence_fd_before_direct_exec(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    read_fd, write_fd = os.pipe()
    monkeypatch.setenv(worker_workspace._METADATA_BROKER_EVIDENCE_ENV, str(write_fd))
    monkeypatch.setattr(worker_workspace, "_apply_landlock", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker_workspace, "_seccomp_notify_supported", lambda: False)
    monkeypatch.setattr(
        worker_workspace, "_apply_metadata_seccomp", lambda **_kwargs: None
    )
    monkeypatch.setattr(os, "chdir", lambda _path: None)

    def execvpe(_file: str, _argv: list[str], env: dict[str, str]) -> None:
        with pytest.raises(OSError):
            os.fstat(write_fd)
        assert worker_workspace._METADATA_BROKER_EVIDENCE_ENV not in env
        raise RuntimeError("exec intercepted")

    monkeypatch.setattr(os, "execvpe", execvpe)
    # NF-2026-02672: the child exports TMPDIR/TMP/TEMP; keep it off this process.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    with pytest.raises(RuntimeError, match="exec intercepted"):
        worker_workspace._landlock_exec([
            "--landlock-exec", "--workspace", str(tmp_path),
            "--home", str(tmp_path), "--", "validator",
        ])
    os.close(read_fd)


@pytest.mark.skipif(os.name == "nt", reason="openat2 target acquisition is POSIX")
@pytest.mark.skipif(
    not worker_workspace._openat2_available(),
    reason="openat2(2) unavailable on this kernel",
)
def test_open_broker_scratch_root_rejects_symlinked_root(tmp_path: Path) -> None:
    """NF430: a symlinked authorized root fails closed rather than becoming
    authority for its target."""
    real = (tmp_path / "real").resolve()
    real.mkdir()
    link = tmp_path / "link"
    os.symlink(real, link)
    with pytest.raises(worker_workspace.WorkspaceError):
        worker_workspace._open_broker_scratch_root(link)


@_REQUIRES_HOST_PREFIX_LSTAT
def test_pytest_validation_seeds_transitive_local_test_import_closure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    """Request b58052793245430ea57f689fa516b4e4: pytest collection fails when a
    declared test file imports a sibling test helper that is absent from the
    sparse workspace. Extend seeding to include transitive imports for test
    files extracted from pytest validation commands, so helper modules are
    provisioned without broad copying."""
    _commit_validation_worker_package(repo)
    monkeypatch.setattr(
        worker_workspace, "_trusted_validation_runtime_roots", lambda repo=None: ()
    )
    tests_dir = repo / "tests"
    tests_dir.mkdir(exist_ok=True)
    (tests_dir / "_taskdb_compat.py").write_text(
        "SCHEMA_VERSION = 'v1'\n", encoding="utf-8"
    )
    (tests_dir / "test_learning_commit_store.py").write_text(
        "from _taskdb_compat import SCHEMA_VERSION\n\n"
        "def test_schema():\n"
        "    assert SCHEMA_VERSION == 'v1'\n",
        encoding="utf-8",
    )
    (tests_dir / "test_unused.py").write_text(
        "def test_unused():\n"
        "    pass\n",
        encoding="utf-8",
    )
    assert _git(repo, "add", "tests").returncode == 0
    assert _git(repo, "commit", "-qm", "test closure fixture").returncode == 0
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "pytest-closure-worktrees"),
    )
    workspace = worker_workspace.create_workspace(
        repo,
        "pytest-test-closure",
        {
            "allowed_writes": ["src/aiworkhub/new_candidate_module.py"],
            "read_first": ["src/aiworkhub/worker_workspace.py"],
            "validation": ["python3 -m pytest -q tests/test_learning_commit_store.py"],
        },
        "glm_vscode_lm",
    )
    try:
        assert (workspace.path / "tests/test_learning_commit_store.py").is_file()
        assert (workspace.path / "tests/_taskdb_compat.py").is_file()
        assert not (workspace.path / "tests/test_unused.py").exists()
        (workspace.path / "src/aiworkhub/new_candidate_module.py").write_text(
            "VALUE = 'candidate-new-module'\n", encoding="utf-8"
        )
        result, = worker_workspace.run_validations(
            workspace,
            ["python3 -m pytest -q tests/test_learning_commit_store.py"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )
        assert result["returncode"] == 0
        assert "1 passed" in result["stdout_head"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@_REQUIRES_HOST_PREFIX_LSTAT
def test_pytest_validation_with_direct_pytest_command_seeds_test_closure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    """Direct pytest invocation (without python -m) also seeds test import closure."""
    _commit_validation_worker_package(repo)
    monkeypatch.setattr(
        worker_workspace, "_trusted_validation_runtime_roots", lambda repo=None: ()
    )
    tests_dir = repo / "tests"
    tests_dir.mkdir(exist_ok=True)
    (tests_dir / "_helper.py").write_text("HELPER = True\n", encoding="utf-8")
    (tests_dir / "test_with_helper.py").write_text(
        "from _helper import HELPER\n\n"
        "def test_helper():\n"
        "    assert HELPER\n",
        encoding="utf-8",
    )
    assert _git(repo, "add", "tests").returncode == 0
    assert _git(repo, "commit", "-qm", "pytest direct test").returncode == 0
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "pytest-direct-worktrees"),
    )
    workspace = worker_workspace.create_workspace(
        repo,
        "pytest-direct-closure",
        {
            "allowed_writes": ["src/aiworkhub/new_candidate_module.py"],
            "read_first": ["src/aiworkhub/worker_workspace.py"],
            "validation": ["pytest tests/test_with_helper.py"],
        },
        "glm_vscode_lm",
    )
    try:
        assert (workspace.path / "tests/test_with_helper.py").is_file()
        assert (workspace.path / "tests/_helper.py").is_file()
        (workspace.path / "src/aiworkhub/new_candidate_module.py").write_text(
            "VALUE = 'ok'\n", encoding="utf-8"
        )
        result, = worker_workspace.run_validations(
            workspace,
            ["pytest tests/test_with_helper.py"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )
        assert result["returncode"] == 0
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


@_REQUIRES_HOST_PREFIX_LSTAT
def test_pytest_validation_seeds_closure_with_pytest_flags(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    """Test file closure seeding works with pytest flags and node selectors."""
    _commit_validation_worker_package(repo)
    monkeypatch.setattr(
        worker_workspace, "_trusted_validation_runtime_roots", lambda repo=None: ()
    )
    tests_dir = repo / "tests"
    tests_dir.mkdir(exist_ok=True)
    (tests_dir / "_support.py").write_text("VALUE = 'support'\n", encoding="utf-8")
    (tests_dir / "test_flags.py").write_text(
        "from _support import VALUE\n\n"
        "def test_one():\n"
        "    assert VALUE == 'support'\n"
        "def test_two():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    assert _git(repo, "add", "tests").returncode == 0
    assert _git(repo, "commit", "-qm", "pytest flags test").returncode == 0
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "pytest-flags-worktrees"),
    )
    workspace = worker_workspace.create_workspace(
        repo,
        "pytest-flags-closure",
        {
            "allowed_writes": ["src/aiworkhub/new_candidate_module.py"],
            "read_first": ["src/aiworkhub/worker_workspace.py"],
            "validation": ["python3 -m pytest -v tests/test_flags.py::test_one"],
        },
        "glm_vscode_lm",
    )
    try:
        assert (workspace.path / "tests/test_flags.py").is_file()
        assert (workspace.path / "tests/_support.py").is_file()
        (workspace.path / "src/aiworkhub/new_candidate_module.py").write_text(
            "VALUE = 'ok'\n", encoding="utf-8"
        )
        result, = worker_workspace.run_validations(
            workspace,
            ["python3 -m pytest -v tests/test_flags.py::test_one"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )
        assert result["returncode"] == 0
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_pytest_validation_rejects_test_paths_outside_repo(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    """Pytest validation must reject test paths that escape the repository."""
    _commit_validation_worker_package(repo)
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV,
        str(tmp_path / "pytest-escape-worktrees"),
    )
    with pytest.raises(
        worker_workspace.WorkspaceError, match="unsafe_repo_path"
    ):
        worker_workspace.create_workspace(
            repo,
            "pytest-escape",
            {
                "allowed_writes": ["src/aiworkhub/new_candidate_module.py"],
                "read_first": ["tests/test.py"],
                "validation": ["python3 -m pytest ../outside/test.py"],
            },
            "glm_vscode_lm",
        )


# ---------------------------------------------------------------------------
# Validation lane facts established at preflight (see the module comment above
# ``probe_sandbox_lane_capabilities``). These cover the two properties that
# matter: the lane's capability set is MEASURED rather than asserted, and a
# declared-command scan may report but must never refuse.
# ---------------------------------------------------------------------------


def _lane_repo(tmp_path: Path, body: str, name: str = "tests/test_target.py") -> Path:
    repo = tmp_path / "lane-repo"
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    return repo


def test_lane_probe_is_unestablished_for_unmeasured_backends() -> None:
    """Only Landlock has been measured; the others must not invent a set."""
    assert worker_workspace.probe_sandbox_lane_capabilities("bubblewrap") is None
    assert (
        worker_workspace.probe_sandbox_lane_capabilities(
            worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND
        )
        is None
    )


def test_lane_probe_hardlink_follows_the_landlock_abi_it_enforces() -> None:
    """``hardlink`` must track ``_LL_REFER``, not a hardcoded assumption.

    ``_landlock_supported_mutations`` grants ``_LL_REFER`` from ABI 2, so a
    static "Landlock cannot hardlink" claim is false on any modern kernel. The
    probe and the enforcement policy must agree or a preflight report would
    contradict what the sandbox actually does.
    """
    capabilities = worker_workspace.probe_sandbox_lane_capabilities("landlock")
    assert capabilities is not None
    abi = worker_workspace.landlock_abi_version()
    refer_granted = bool(
        abi and worker_workspace._landlock_supported_mutations(abi) & worker_workspace._LL_REFER
    )
    assert ("hardlink" in capabilities) is refer_granted


def test_lane_probe_agrees_with_validation_runner_replay_authority() -> None:
    """No drift between the preflight probe and the runtime replay planner."""
    from aiworkhub import validation_runner

    capabilities = worker_workspace.probe_sandbox_lane_capabilities("landlock")
    assert capabilities is not None
    # Exactly the pair ``plan_validation_capability_replay`` will replay for.
    assert {"nested_landlock", "git_metadata"} <= capabilities
    assert capabilities <= validation_runner._STRUCTURAL_CAPABILITIES


def test_lane_plan_refuses_when_no_secure_lane_can_be_provisioned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one certainty that must move ahead of the model's token spend."""

    def _no_backend() -> str:
        raise worker_workspace.WorkspaceError("secure_sandbox_unavailable:no_landlock")

    monkeypatch.setattr(worker_workspace, "select_sandbox_backend", _no_backend)
    repo = _lane_repo(tmp_path, "import os\n")
    plan = worker_workspace.plan_validation_lane(repo, {"validation": []})
    assert plan.available is False
    assert plan.reason == (
        f"{worker_workspace.VALIDATION_UNSUPPORTED_IN_SANDBOX}"
        ":secure_sandbox_unavailable:no_landlock"
    )
    # Never silently downgrade to a weaker lane to manufacture compatibility.
    assert plan.backend == ""
    assert plan.provided is None


@pytest.mark.skipif(
    os.name == "nt", reason="validation_lane refusal is Linux-only by design"
)
def test_preflight_reports_absent_lane_before_any_command_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Previously only ``run_validations`` discovered this, post-spend."""

    def _no_backend() -> str:
        raise worker_workspace.WorkspaceError("secure_sandbox_unavailable:no_landlock")

    monkeypatch.setattr(worker_workspace, "select_sandbox_backend", _no_backend)
    repo = _lane_repo(tmp_path, "import os\n")
    missing = worker_workspace.preflight_validation_capabilities(
        repo, {"validation": [], "allowed_writes": []}
    )
    assert any(
        entry.startswith(
            f"validation_lane:{worker_workspace.VALIDATION_UNSUPPORTED_IN_SANDBOX}:"
        )
        for entry in missing
    ), missing


def test_lane_scan_marks_denial_tolerant_call_sites_tolerated(tmp_path: Path) -> None:
    """A ``try/except OSError`` guard survives the denial, so it is not a demand."""
    repo = _lane_repo(
        tmp_path,
        "import os\n"
        "def test_guarded(tmp_path):\n"
        "    try:\n"
        "        os.link(tmp_path / 'a', tmp_path / 'b')\n"
        "    except OSError:\n"
        "        pass\n"
        "def test_unguarded(tmp_path):\n"
        "    os.link(tmp_path / 'c', tmp_path / 'd')\n",
    )
    requirements = worker_workspace.declared_validation_lane_requirements(
        repo, ["python -m pytest -q tests/test_target.py"]
    )
    by_line = {item.line: item for item in requirements}
    assert len(requirements) == 2
    assert by_line[4].tolerated is True
    assert by_line[8].tolerated is False
    assert {item.capability for item in requirements} == {"hardlink"}


def test_lane_scan_ignores_non_os_link_receivers(tmp_path: Path) -> None:
    """``obj.link(...)`` is an ordinary method name, not a hardlink."""
    repo = _lane_repo(
        tmp_path,
        "def test_link(client):\n"
        "    client.link('a', 'b')\n"
        "    client.symlink_to('c')\n",
    )
    assert (
        worker_workspace.declared_validation_lane_requirements(
            repo, ["python -m pytest -q tests/test_target.py"]
        )
        == ()
    )


def test_lane_scan_only_reads_explicitly_named_targets(tmp_path: Path) -> None:
    """A whole-suite or directory command has no knowable target set."""
    repo = _lane_repo(tmp_path, "import os\ndef test_x(p):\n    os.link(p, p)\n")
    assert worker_workspace._declared_validation_targets(
        repo, "python -m pytest -q tests/test_target.py"
    ) == ("tests/test_target.py",)
    # A pytest node id still names exactly one file.
    assert worker_workspace._declared_validation_targets(
        repo, "python -m pytest -q tests/test_target.py::test_x"
    ) == ("tests/test_target.py",)
    # A directory target and a bare runner name nothing.
    assert worker_workspace._declared_validation_targets(
        repo, "python -m pytest -q tests"
    ) == ()
    assert worker_workspace._declared_validation_targets(repo, "python -m pytest -q") == ()


def test_lane_plan_reports_but_never_refuses_a_capability_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path-dependent gap is reported for the operator, never enforced.

    Measured justification: a static refusal on the chmod/hardlink families
    rejected 49 of 382 test files here, including sites that skip cleanly. The
    verdict stays with ``validation_runner``, which sees real denials.
    """
    monkeypatch.setattr(
        worker_workspace,
        "probe_sandbox_lane_capabilities",
        lambda backend: frozenset({"nested_landlock", "git_metadata"}),
    )
    repo = _lane_repo(
        tmp_path, "import os\ndef test_x(p):\n    os.link(p / 'a', p / 'b')\n"
    )
    card = {
        "validation": ["python -m pytest -q tests/test_target.py"],
        "allowed_writes": [],
    }
    plan = worker_workspace.plan_validation_lane(repo, card, backend="landlock")
    assert plan.exercised == ("hardlink",)
    assert plan.unmet == ("hardlink",)
    # Reported, but the card is still launchable: no refusal entry is emitted.
    assert plan.available is True
    missing = worker_workspace.preflight_validation_capabilities(repo, card)
    assert not [entry for entry in missing if entry.startswith("validation_lane:")], missing


@pytest.mark.skipif(
    os.name == "nt", reason="Landlock ABI capability measurement is Linux-only"
)
def test_preflight_does_not_refuse_targets_this_lane_can_run(tmp_path: Path) -> None:
    """Regression: the over-refusal that would have blocked 12.8% of the suite."""
    repo = _lane_repo(
        tmp_path, "import os\ndef test_x(p):\n    os.chmod(p, 0o600)\n    os.link(p, p)\n"
    )
    card = {
        "validation": ["python -m pytest -q tests/test_target.py"],
        "allowed_writes": [],
    }
    plan = worker_workspace.plan_validation_lane(repo, card, backend="landlock")
    provided = worker_workspace.probe_sandbox_lane_capabilities("landlock")
    assert provided is not None
    assert set(plan.exercised) <= provided
    assert plan.unmet == ()
    assert not [
        entry
        for entry in worker_workspace.preflight_validation_capabilities(repo, card)
        if entry.startswith("validation_lane:")
    ]


# ---------------------------------------------------------------------------
# Worker pytest output shaping (audit 2026-09-07 section 5.3).
#
# A worker runs its card's declared pytest command inside its own agent
# session, so pytest's output enters the transcript and is re-sent on every
# later turn -- largest exactly on the test-failure rejections that dominate
# the reject population. ``_WORKER_PYTEST_ADDOPTS`` is the only place that
# shapes it. These cases pin the three properties that make that shaping safe:
# it reaches the worker env, it loses to a card's own ``--tb``, and it cannot
# reach the acceptance-evidence path.
# ---------------------------------------------------------------------------

_SHAPING_FIXTURE = '''\
def helper_c(v):
    assert v == 99, f"deep mismatch {v}"


def helper_b(v):
    return helper_c(v + 1)


def helper_a(v):
    return helper_b(v * 2)


def test_deep_failure():
    payload = {"alpha": 1, "beta": 2}
    helper_a(sum(payload.values()))


def test_shallow_assert():
    assert [1, 2, 9, 4] == [1, 2, 3, 4]


def test_passes():
    assert True
'''


def _worker_pytest_addopts(repo: Path) -> str:
    """The exact ``PYTEST_ADDOPTS`` one worker launch would be given."""
    env = worker_workspace.worker_validation_affordance_env(repo, str(repo / "tmp"))
    return env["PYTEST_ADDOPTS"]


def _run_shaping_fixture(tmp_path: Path, addopts: str, *argv: str) -> str:
    """Run the fixture under an exact ``PYTEST_ADDOPTS`` and return its output."""
    workdir = tmp_path / f"run-{abs(hash((addopts, argv)))}"
    workdir.mkdir()
    (workdir / "test_shaping_fixture.py").write_text(_SHAPING_FIXTURE, encoding="utf-8")
    # Pin rootdir/inifile to the fixture dir so the nested pytest never walks
    # up to an enclosing repo's pyproject.toml (which changes its output).
    (workdir / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "test_shaping_fixture.py", *argv],
        cwd=workdir,
        env={
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(workdir),
            # HOME is deliberately isolated, but this interpreter's pytest may
            # live in its user site. Project only that already-loaded package
            # root so the shaping fixture tests pytest rather than host setup.
            "PYTHONPATH": str(Path(pytest.__file__).resolve().parents[1]),
            "PYTEST_ADDOPTS": addopts,
            # Windows' socket/Winsock provider lookup (imported transitively
            # via anyio's `_overlapped`) needs SYSTEMROOT at interpreter
            # startup; without it the child crashes before pytest even runs
            # (WinError 10106), independent of anything under test here.
            **(
                {"SYSTEMROOT": os.environ["SYSTEMROOT"]}
                if os.name == "nt" and "SYSTEMROOT" in os.environ
                else {}
            ),
        },
        capture_output=True,
        text=True,
        timeout=300,
    )
    return completed.stdout + completed.stderr


def test_worker_env_carries_traceback_shaping_with_the_cache_disable(
    tmp_path: Path,
) -> None:
    """The worker launch env advertises both shaping flags, parseably."""
    addopts = _worker_pytest_addopts(tmp_path)
    assert shlex.split(addopts) == ["-p", "no:cacheprovider", "--tb=short"]
    # The pre-existing affordance is not regressed by the new one.
    assert "-p no:cacheprovider" in addopts
    assert "--tb=short" in addopts


def test_worker_shaping_never_truncates_a_run(tmp_path: Path) -> None:
    """Shaping may change how much is printed, never what is measured.

    This repository's doctrine is that speed and presentation may change while
    results stay identical, so no flag that ends a run early may appear here.
    """
    tokens = shlex.split(_worker_pytest_addopts(tmp_path))
    for forbidden in ("-x", "--exitfirst"):
        assert forbidden not in tokens
    assert not [token for token in tokens if token.startswith("--maxfail")]
    assert not [token for token in tokens if token.startswith("--deselect")]
    assert not [token for token in tokens if token.startswith("-k")]

    shaped = _run_shaping_fixture(tmp_path, _worker_pytest_addopts(tmp_path))
    unshaped = _run_shaping_fixture(tmp_path, "-p no:cacheprovider")
    # Identical verdict: same tests run, same tests fail.
    assert "2 failed, 1 passed" in shaped
    assert "2 failed, 1 passed" in unshaped
    # Both failures remain individually named and keep their assertion diff.
    for output in (shaped, unshaped):
        assert "test_deep_failure" in output
        assert "test_shallow_assert" in output
        assert "AssertionError: deep mismatch 7" in output
        assert "assert [1, 2, 9, 4] == [1, 2, 3, 4]" in output
    # ...and the shaping is the smaller of the two.
    assert len(shaped) < len(unshaped)


def test_worker_shaping_does_not_override_a_card_declared_tb(tmp_path: Path) -> None:
    """A card that spells its own ``--tb`` wins over the launch default.

    Pytest splices ``PYTEST_ADDOPTS`` in BEFORE the command line and ``--tb``
    is a store option, so the card's argv is last and therefore decisive.
    """
    addopts = _worker_pytest_addopts(tmp_path)

    # The long form prints the failing function's source block; the short form
    # prints only ``file:line: in name`` frames. That block is the discriminator.
    long_marker = '        payload = {"alpha": 1, "beta": 2}'

    default_shaped = _run_shaping_fixture(tmp_path, addopts)
    assert long_marker not in default_shaped
    # Every frame survives the short form -- the test frame and the frame that
    # actually raised -- so no diagnostic depth is lost, only source echo.
    assert ": in test_deep_failure" in default_shaped
    assert ": in helper_c" in default_shaped

    card_wants_long = _run_shaping_fixture(tmp_path, addopts, "--tb=long")
    assert long_marker in card_wants_long

    card_wants_none = _run_shaping_fixture(tmp_path, addopts, "--tb=no")
    assert "= FAILURES =" not in card_wants_none
    assert "2 failed, 1 passed" in card_wants_none


def test_worker_shaping_omits_flags_a_card_could_not_override(tmp_path: Path) -> None:
    """No count-action option may be imposed from the environment.

    ``-q``/``-v`` accumulate rather than replace, so a ``-q`` here would
    silently cancel a card's explicit ``-v`` instead of losing to it. Only
    options a later argv occurrence can overrule belong in this string.
    """
    tokens = shlex.split(_worker_pytest_addopts(tmp_path))
    for count_action in ("-q", "--quiet", "-v", "--verbose", "-vv", "-qq"):
        assert count_action not in tokens


def test_validation_failure_delta_packet_ignores_worker_output_shaping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The successor's failure evidence is built from receipts, not shaping.

    ``validation_failure_delta_packet`` normalizes the coordinator's own
    ``run_validations`` rows. Changing the worker launch environment must not
    move a single byte of it.
    """
    rows = [
        {
            "argv": ["python", "-m", "pytest", "-q", "tests/test_target.py"],
            "returncode": 1,
            "stderr_tail": "",
            "stdout_tail": "FAILED tests/test_target.py::test_x - AssertionError",
        }
    ]

    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    baseline = worker_workspace.validation_failure_delta_packet(rows)

    monkeypatch.setenv("PYTEST_ADDOPTS", worker_workspace._WORKER_PYTEST_ADDOPTS)
    shaped = worker_workspace.validation_failure_delta_packet(rows)

    assert shaped == baseline
    assert shaped["packet_sha256"] == baseline["packet_sha256"]
    assert shaped["packet_bytes"] <= 6 * 1024
    # The diagnostic comes from the row the coordinator recorded, verbatim.
    receipt = shaped["receipts"][0]
    assert receipt["diagnostic_tail"] == rows[0]["stdout_tail"]
    assert receipt["returncode"] == 1


def test_canonical_validation_keeps_its_own_unshaped_addopts() -> None:
    """``run_validations`` must not inherit the worker's presentation shaping.

    Its stdout/stderr tails become the failure receipts an accept or reject is
    decided on, so it carries an independent literal. Asserted structurally so
    the guard survives the file moving underneath it.
    """
    import ast

    source = Path(worker_workspace.__file__).read_text(encoding="utf-8")
    run_validations = next(
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef) and node.name == "run_validations"
    )
    assigned = [
        node.value
        for node in ast.walk(run_validations)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Subscript)
        and isinstance(target.slice, ast.Constant)
        and target.slice.value == "PYTEST_ADDOPTS"
    ]
    assert assigned, "run_validations no longer sets PYTEST_ADDOPTS"
    for value in assigned:
        # A literal or its own module constant (NF-2026-02466 shares it with the xdist
        # row key), never a reference to the worker constant.
        if isinstance(value, ast.Name):
            assert value.id != "_WORKER_PYTEST_ADDOPTS"
            text = getattr(worker_workspace, value.id)
        else:
            assert isinstance(value, ast.Constant)
            text = value.value
        assert isinstance(text, str)
        # NF-2026-02307: ``-rs`` feeds the environment-skip audit.
        assert text == "-p no:cacheprovider -rs"
        assert "--tb" not in text
    assert worker_workspace._WORKER_PYTEST_ADDOPTS != "-p no:cacheprovider"


def test_claude_projection_home_privacy_is_enforced_on_posix_and_recorded_when_unmeasured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Regression: ``claude_projection_home_not_private`` on every Windows host.

    ``_verify_owner_private_directory`` tested ``stat.S_IMODE(...) & 0o077``.
    Windows has no POSIX mode bits -- Python synthesizes ``st_mode`` there from
    the read-only attribute alone (0o777 writable, 0o555 read-only) -- and both
    are non-zero under that mask, so the check raised for EVERY directory and
    ``os.chmod`` could not clear it. Claude finalization could not run at all.

    The Windows branch is driven by injection, since this host is POSIX.
    """

    source_home = tmp_path / "source-home"
    (source_home / ".claude").mkdir(parents=True, mode=0o700)
    (source_home / ".claude" / ".credentials.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(source_home))

    world_readable = tmp_path / "leaky-home"
    world_readable.mkdir(mode=0o755)
    (world_readable / "tmp").mkdir(mode=0o700)

    # POSIX still refuses outright: a measured "not private" is a hard
    # failure. Only real on this host: os.mkdir(mode=0o755) cannot fabricate
    # actual world-readable NTFS ACLs on Windows (mode bits aren't real
    # permission bits there), so this directory stays private-by-default and
    # there is nothing to measure as "not private" -- the Windows side of this
    # regression is exercised below instead, by injection.
    if os.name == "posix":
        with pytest.raises(worker_workspace.WorkspaceError, match="_not_private:"):
            worker_workspace.refresh_claude_credential_projection(world_readable)

    # A host that answers privacy with an ACL this module does not read must
    # neither raise nor silently pass; it records the reduced guarantee.
    monkeypatch.setattr(
        worker_workspace,
        "directory_is_private_to_current_user",
        lambda _info: None,
    )
    worker_workspace.UNMEASURED_DIRECTORY_PRIVACY.clear()
    result = worker_workspace.refresh_claude_credential_projection(world_readable)

    assert result["refreshed"] is True
    recorded = list(worker_workspace.UNMEASURED_DIRECTORY_PRIVACY)
    assert any(
        item.startswith("claude_projection_home_privacy_unmeasured:") for item in recorded
    )
    worker_workspace.UNMEASURED_DIRECTORY_PRIVACY.clear()


def test_unmeasured_privacy_record_is_deduplicated_and_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        worker_workspace,
        "directory_is_private_to_current_user",
        lambda _info: None,
    )
    worker_workspace.UNMEASURED_DIRECTORY_PRIVACY.clear()
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    for _ in range(3):
        worker_workspace._verify_owner_private_directory(home, "probe")
    assert worker_workspace.UNMEASURED_DIRECTORY_PRIVACY == [
        f"probe_privacy_unmeasured:{home}"
    ]

    cap = worker_workspace._MAX_UNMEASURED_DIRECTORY_PRIVACY
    for index in range(cap + 5):
        target = tmp_path / f"home_{index}"
        target.mkdir(mode=0o700)
        worker_workspace._verify_owner_private_directory(target, "probe")
    assert len(worker_workspace.UNMEASURED_DIRECTORY_PRIVACY) <= cap
    worker_workspace.UNMEASURED_DIRECTORY_PRIVACY.clear()


# --- NF-2026-00841: deterministic runtime sibling dependency closure --------


def test_runtime_loaded_siblings_are_declared_once_not_inline() -> None:
    """No dynamic sibling load may name its own module/file inline.

    ``_resolve_local_python_imports`` walks ``ast.Import``/``ast.ImportFrom``
    only, so a sibling reached by file location or ``__import__`` is invisible
    to the sparse seed closure. NF-2026-00841 measured exactly that outcome:
    ``opencode_auth`` was a tracked file the closure never seeded, and the
    opencode_cli credential projection then failed inside the isolated
    worktree. Routing every dynamic load through
    ``RUNTIME_LOADED_PACKAGE_SIBLINGS`` is what keeps the loaders and the seed
    list from drifting, so a new inline literal has to fail here.
    """
    import ast

    tree = ast.parse(
        Path(worker_workspace.__file__).read_text(encoding="utf-8"),
        filename="worker_workspace.py",
    )
    inline: set[tuple[str, ...]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if called != "_require_regular_runtime_temp_support":
            continue
        literals = tuple(
            argument.value
            for argument in node.args
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str)
        )
        if literals:
            inline.add(literals)
    assert inline == set(), sorted(inline)

    declared = set(worker_workspace.RUNTIME_LOADED_PACKAGE_SIBLINGS)
    assert ("opencode_auth", "opencode_auth.py") in declared
    assert set(worker_workspace._RUNTIME_TEMP_SUPPORT_SIBLINGS) < declared
    package_root = Path(worker_workspace.__file__).resolve().parent
    for module_name, filename in declared:
        sibling = package_root / filename
        assert sibling.is_file(), module_name
        assert not sibling.is_symlink(), module_name


def test_validation_worker_package_support_carries_every_runtime_sibling() -> None:
    support = set(worker_workspace._VALIDATION_WORKER_PACKAGE_SUPPORT)
    for _module_name, filename in worker_workspace.RUNTIME_LOADED_PACKAGE_SIBLINGS:
        assert f"src/aiworkhub/{filename}" in support
    assert "src/aiworkhub/opencode_auth.py" in support


# --- NF-2026-01024: importlib.import_module dynamic edges follow siblings --
#
# A dynamic ``importlib.import_module`` call is not an ``ast.Import``/
# ``ast.ImportFrom`` node, but ``platform_io.py`` uses exactly this shape to
# load ``_platform_process`` -- and precedes it with an ``if TYPE_CHECKING:``
# guard, whose compound ``ast.If`` previously reset the sticky importlib trust
# before the call was ever reached. A sparse worktree that materializes
# ``platform_io.py`` without its dynamically-loaded sibling breaks every
# import of the package at validation time.


def _write_python_module(repo: Path, relative: str, source: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


_PLATFORM_IO_STYLE_DYNAMIC_IMPORT_MODULE = (
    "import importlib\n"
    "from typing import TYPE_CHECKING\n"
    "\n"
    "if TYPE_CHECKING:\n"
    "    from . import _typing_only_helper\n"
    "\n"
    "_sibling = importlib.import_module(\n"
    '    "._sibling" if __package__ else "_sibling",\n'
    "    __package__ or None,\n"
    ")\n"
)


def test_dynamic_import_module_ifexp_pulls_sibling_past_type_checking_guard(
    repo: Path,
) -> None:
    """The platform_io.py:60 shape: an ``if TYPE_CHECKING:`` guard precedes the
    dynamic import, and the closure must still follow it through to the
    dynamically-loaded sibling."""
    _write_python_module(repo, "src/pkgtest_platform_io/__init__.py", "")
    _write_python_module(
        repo,
        "src/pkgtest_platform_io/mod.py",
        _PLATFORM_IO_STYLE_DYNAMIC_IMPORT_MODULE,
    )
    _write_python_module(repo, "src/pkgtest_platform_io/_typing_only_helper.py", "")
    _write_python_module(repo, "src/pkgtest_platform_io/_sibling.py", "")

    result = worker_workspace._resolve_local_python_imports(
        repo, ("src/pkgtest_platform_io/mod.py",)
    )

    assert "src/pkgtest_platform_io/_sibling.py" in result


def test_dynamic_import_module_literal_pulls_sibling(repo: Path) -> None:
    """A plain literal dotted argument is followed like a relative import."""
    _write_python_module(repo, "src/pkgtest_direct_import/__init__.py", "")
    _write_python_module(
        repo,
        "src/pkgtest_direct_import/mod.py",
        "import importlib\n"
        "\n"
        '_sib = importlib.import_module("._sib", __package__)\n',
    )
    _write_python_module(repo, "src/pkgtest_direct_import/_sib.py", "")

    result = worker_workspace._resolve_local_python_imports(
        repo, ("src/pkgtest_direct_import/mod.py",)
    )

    assert "src/pkgtest_direct_import/_sib.py" in result


def test_dynamic_import_module_non_literal_argument_pulls_nothing(repo: Path) -> None:
    """A computed argument is never guessed at, and never raises."""
    _write_python_module(repo, "src/pkgtest_computed_import/__init__.py", "")
    _write_python_module(
        repo,
        "src/pkgtest_computed_import/mod.py",
        "import importlib\n"
        "\n"
        '_name = "." + "sibling_via_variable"\n'
        "_mod = importlib.import_module(_name, __package__)\n",
    )
    _write_python_module(
        repo, "src/pkgtest_computed_import/sibling_via_variable.py", ""
    )

    result = worker_workspace._resolve_local_python_imports(
        repo, ("src/pkgtest_computed_import/mod.py",)
    )

    assert "src/pkgtest_computed_import/sibling_via_variable.py" not in result


def test_declared_seed_closure_materializes_the_opencode_auth_sibling(
    repo: Path,
) -> None:
    _commit_validation_worker_package(repo)
    card = {
        "allowed_writes": ["src/aiworkhub/worker_workspace.py"],
        "read_first": ["src/aiworkhub/worker_workspace.py"],
        "validation": ["python3 -m pytest -q tests/test_new_candidate_module.py"],
    }
    _live, support_seeded, seeded = worker_workspace._declared_workspace_seed_closure(
        repo, card, ("src/aiworkhub/worker_workspace.py",)
    )
    assert "src/aiworkhub/opencode_auth.py" in support_seeded
    assert "src/aiworkhub/opencode_auth.py" in seeded


def test_sparse_worktree_runtime_load_of_opencode_auth_cannot_fail(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    """The measured NF-2026-00841 failure, proved absent end to end.

    A real sparse worktree is provisioned, then a child interpreter resolves
    the sibling exactly the way ``_credential_home`` does and imports it. Both
    the verified sibling path and the imported module must come from the
    worktree, never from the canonical checkout the worker cannot see.
    """
    _commit_validation_worker_package(repo)
    monkeypatch.setenv(
        worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "nf841-worktrees")
    )
    workspace = worker_workspace.create_workspace(
        repo,
        "nf841-opencode-sibling",
        {
            "allowed_writes": ["src/aiworkhub/worker_workspace.py"],
            "read_first": ["src/aiworkhub/worker_workspace.py"],
            "validation": ["python3 -m pytest -q tests/test_new_candidate_module.py"],
        },
        "glm_vscode_lm",
    )
    try:
        sibling = workspace.path / "src" / "aiworkhub" / "opencode_auth.py"
        assert sibling.is_file()
        assert not sibling.is_symlink()
        probe = (
            "import json\n"
            "from aiworkhub import worker_workspace as w\n"
            "name, filename = w._OPENCODE_AUTH_SIBLING\n"
            "verified = w._require_regular_runtime_temp_support(\n"
            "    w._runtime_temp_support_root(), name, filename\n"
            ")\n"
            "module = __import__(\n"
            "    'aiworkhub.' + name, fromlist=['project_opencode_auth']\n"
            ")\n"
            "print(json.dumps({\n"
            "    'verified': str(verified),\n"
            "    'loaded': module.__file__,\n"
            "    'callable': callable(module.project_opencode_auth),\n"
            "}))\n"
        )
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(workspace.path / "src")
        result = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=workspace.path,
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert payload["callable"] is True
        assert Path(payload["verified"]).resolve() == sibling.resolve()
        assert Path(payload["loaded"]).resolve() == sibling.resolve()
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


# --- NF-2026-00841: cleanup repairs the parent, never a shared inode -------


def _record_chmod(monkeypatch: pytest.MonkeyPatch, *, denied: bool = False) -> list:
    """Capture every ``os.chmod`` the cleanup repair attempts.

    The worker validation sandbox denies the whole chmod family outright, so
    the repair policy is asserted through the recorded calls rather than
    through resulting mode bits. ``denied=True`` replays that exact host: the
    repair must absorb the refusal instead of turning it into a cleanup error.
    """
    calls: list[tuple[str, int]] = []

    def fake_chmod(path, mode: int) -> None:
        calls.append((str(path), mode))
        if denied:
            raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(worker_workspace.os, "chmod", fake_chmod)
    return calls


def _shared_read_only_file(directory: Path, alias: Path) -> Path:
    """A 0o444 regular file with ``st_nlink == 2``, built without any chmod.

    This is the layout ``plant_outer_validation_authority`` creates on purpose:
    the nested Landlock authority locator is hardlinked to its workspace anchor
    so ``verify_nested_landlock_authority_locator`` can require ``st_nlink ==
    2``. The mode comes from the ``os.open`` creation argument because a
    create-then-chmod sequence could not run in a nested sandbox.
    """
    target = directory / "nested_landlock_locator.json"
    handle = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o444)
    try:
        os.write(handle, b"{}")
    finally:
        os.close(handle)
    os.link(target, alias)
    assert os.stat(target).st_nlink == 2
    return target


def test_removal_repair_never_chmods_a_shared_inode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The measured syscall-90 hardlink denial, removed at its source.

    Removal authority is the parent directory's write+search bits; the entry's
    own mode never authorizes its unlink. Chmod'ing the shared locator inode
    was therefore both unnecessary and exactly the authenticated
    ``metadata_broker_hardlink_forbidden`` denial NF-2026-00841 measured.
    """
    parent = tmp_path / "scratch"
    parent.mkdir(mode=0o700)
    target = _shared_read_only_file(parent, tmp_path / "anchor.json")
    before = os.stat(target)

    calls = _record_chmod(monkeypatch)
    worker_workspace._repair_removal_permissions(str(target))

    assert [path for path, _mode in calls] == [str(parent)]
    assert calls[0][1] == stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR
    after = os.stat(target)
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    assert stat.S_IMODE(after.st_mode) == stat.S_IMODE(before.st_mode)
    assert after.st_nlink == 2


def test_removal_repair_restores_an_unshared_regular_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    parent = tmp_path / "scratch"
    parent.mkdir(mode=0o700)
    target = parent / "unshared"
    handle = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o444)
    os.close(handle)

    calls = _record_chmod(monkeypatch)
    worker_workspace._repair_removal_permissions(str(target))

    # Provably unshared bytes stay repairable: the parent first, then the file.
    assert [path for path, _mode in calls] == [str(parent), str(target)]
    assert calls[1][1] == stat.S_IRUSR | stat.S_IWUSR


def test_removal_repair_restores_a_directory_on_its_own_terms(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A directory is never a hardlink alias of a file and the broker authorizes
    # owned directories on their own terms, so a directory still repairs its
    # own bits.  The fixture stays traversable because the chmod family is
    # denied in a nested sandbox and an 0o000 directory could not be cleaned up.
    target = tmp_path / "stubborn"
    target.mkdir(mode=0o700)

    calls = _record_chmod(monkeypatch)
    worker_workspace._repair_removal_permissions(str(target))

    assert calls == [(str(target), stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)]


def test_removal_repair_absorbs_a_denied_chmod_family(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    parent = tmp_path / "scratch"
    parent.mkdir(mode=0o700)
    target = parent / "entry"
    target.write_text("x", encoding="utf-8")

    calls = _record_chmod(monkeypatch, denied=True)
    worker_workspace._repair_removal_permissions(str(target))

    # Every attempt is made and every refusal absorbed: the retried removal,
    # not a failed repair, decides the cleanup outcome.
    assert [path for path, _mode in calls] == [str(parent), str(target)]


@pytest.mark.skipif(
    os.name == "nt",
    reason=(
        "relies on POSIX removal authority living in the parent directory "
        "alone (never the target's own mode) while os.chmod is mocked to a "
        "no-op recorder -- true enough to pass here only because POSIX CI/"
        "sandbox users can typically unlink a read-only file regardless of "
        "its own mode. Windows enforces the target's own read-only "
        "attribute for real, with no such bypass, so with chmod faked to a "
        "no-op the underlying removal genuinely cannot succeed there "
        "regardless of production code correctness -- confirmed the same "
        "chmod sequence removes the file fine on this host once chmod is "
        "NOT mocked out"
    ),
)
def test_workspace_rmtree_disposes_a_tree_holding_a_shared_inode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """End to end: the tree goes away and the shared inode is never mutated."""
    root = tmp_path / "workspace"
    nested = root / ".aiworkhub" / "validation"
    nested.mkdir(parents=True, mode=0o700)
    alias = tmp_path / "anchor.json"
    target = _shared_read_only_file(nested, alias)
    shared_identity = os.stat(target)
    shared_mode = stat.S_IMODE(shared_identity.st_mode)

    calls = _record_chmod(monkeypatch)
    worker_workspace._rmtree_workspace_owned(root)

    assert not root.exists()
    assert str(target) not in [path for path, _mode in calls]
    surviving = os.stat(alias)
    assert (surviving.st_dev, surviving.st_ino) == (
        shared_identity.st_dev,
        shared_identity.st_ino,
    )
    assert stat.S_IMODE(surviving.st_mode) == shared_mode
    assert surviving.st_nlink == 1


def _landlock_exec_fallback_probe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    measured: "frozenset[str]",
) -> dict[str, object]:
    """Drive ``_landlock_exec`` down its no-listener-of-our-own fallback."""
    seen: dict[str, object] = {}
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(
        worker_workspace, "_apply_landlock", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(worker_workspace, "_seccomp_notify_supported", lambda: False)

    def _probe(exec_scratch: Path) -> "frozenset[str]":
        seen.update(probed=exec_scratch)
        return measured

    monkeypatch.setattr(
        worker_workspace,
        "_outer_metadata_broker_brokered_chmod_syscalls",
        _probe,
    )
    monkeypatch.setattr(
        worker_workspace,
        "_apply_metadata_seccomp",
        lambda **kwargs: seen.update(kwargs),
    )
    monkeypatch.setattr(os, "chdir", lambda _path: None)

    def execvpe(_file: str, _argv: list[str], _env: dict[str, str]) -> None:
        raise RuntimeError("exec intercepted")

    monkeypatch.setattr(os, "execvpe", execvpe)
    # NF-2026-02672: the child exports TMPDIR/TMP/TEMP; keep it off this process.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    with pytest.raises(RuntimeError, match="exec intercepted"):
        worker_workspace._landlock_exec([
            "--landlock-exec", "--workspace", str(tmp_path),
            "--home", str(tmp_path), "--exec-scratch", str(scratch),
            "--", "validator",
        ])
    # The only thing consulted is this request's own exec scratch: the decision
    # is a measurement of whatever boundary already mediates it, never a
    # protocol that boundary has to understand and answer.
    assert seen["probed"] == scratch.resolve()
    return seen


def test_landlock_exec_fallback_yields_measured_variants_to_a_proven_broker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """NF-2026-00841: the nested child must stop shadowing an outer broker.

    Only one seccomp user-notification listener can exist per filter tree, so
    a nested validation beneath an already-brokered sandbox reaches this
    fallback. ``SECCOMP_RET_ERRNO`` outranks ``SECCOMP_RET_USER_NOTIF``, so
    denying the chmod family here overrode the outer broker's verified
    mediation and left unmodified Git unable to chmod its own request-owned
    ``.git/config.lock``. What bounds the yield is the measurement's negative
    half -- the same boundary refuses chmod outside the request-owned scratch,
    beside it, and through a symlink inside it -- and what is yielded is only
    the individual syscall variants that measurement actually issued.
    """
    measured = frozenset(worker_workspace._MEASURABLE_BROKERED_CHMOD_SYSCALLS)
    seen = _landlock_exec_fallback_probe(monkeypatch, tmp_path, measured=measured)
    assert seen["brokered_chmod_syscalls"] == measured


def test_landlock_exec_fallback_keeps_full_deny_without_a_proven_outer_broker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = _landlock_exec_fallback_probe(
        monkeypatch, tmp_path, measured=frozenset()
    )
    assert seen["brokered_chmod_syscalls"] == frozenset()
    # A validation child keeps the EPERM answer; only a worker gets the no-op.
    assert seen["noop_chmod"] is False


def _landlock_exec_worker_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, extra: "list[str]"
) -> dict[str, object]:
    seen: dict[str, object] = {}
    monkeypatch.setattr(
        worker_workspace, "_apply_landlock", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        worker_workspace,
        "_outer_metadata_broker_brokered_chmod_syscalls",
        lambda exec_scratch: seen.update(probed=exec_scratch) or frozenset(),
    )
    monkeypatch.setattr(
        worker_workspace,
        "_apply_metadata_seccomp",
        lambda **kwargs: seen.update(kwargs),
    )
    monkeypatch.setattr(os, "chdir", lambda _path: None)

    def execvpe(_file: str, _argv: list[str], _env: dict[str, str]) -> None:
        raise RuntimeError("exec intercepted")

    monkeypatch.setattr(os, "execvpe", execvpe)
    # NF-2026-02672: the child exports TMPDIR/TMP/TEMP; keep it off this process.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    with pytest.raises(RuntimeError, match="exec intercepted"):
        worker_workspace._landlock_exec([
            "--landlock-exec", "--workspace", str(tmp_path),
            "--home", str(tmp_path), *extra, "--", "worker-cli",
        ])
    assert seen["probed"] is None
    assert seen["brokered_chmod_syscalls"] == frozenset()
    return seen


def test_landlock_exec_opencode_worker_answers_chmod_family_with_a_noop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = _landlock_exec_worker_mode(monkeypatch, tmp_path, ["--noop-chmod"])
    assert seen["noop_chmod"] is True


def test_landlock_exec_other_workers_keep_eperm_for_chmod(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Kilo/Grok ran correctly on the EPERM answer; 0.12.43 broke it by widening the no-op.
    seen = _landlock_exec_worker_mode(monkeypatch, tmp_path, [])
    assert seen["noop_chmod"] is False


@pytest.mark.parametrize(
    ("adapter_id", "expected"),
    [("opencode_cli", True), ("grok_kilo_cli", False), ("claude_cli", False)],
)
def test_landlock_sandbox_argv_requests_noop_chmod_only_for_opencode(
    tmp_path: Path, adapter_id: str, expected: bool
) -> None:
    workspace = worker_workspace.WorkerWorkspace(
        request_id="noop-chmod-scope",
        repo=tmp_path,
        path=tmp_path / "worktree",
        home=tmp_path / "home",
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    argv = worker_workspace.sandbox_argv(
        workspace, adapter_id, ["worker-cli"], backend="landlock"
    )
    assert ("--noop-chmod" in argv[: argv.index("--")]) is expected
    validation = worker_workspace.sandbox_argv(
        workspace,
        adapter_id,
        ["validator"],
        backend="landlock",
        validation_exec_scratch=tmp_path / "scratch",
    )
    assert "--noop-chmod" not in validation


def test_noop_chmod_filter_answers_only_the_chmod_family_with_errno_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rules: dict[str, int] = {}
    names: dict[int, str] = {}

    class _Library:
        def seccomp_init(self, _action: int) -> int:
            return 1

        def seccomp_syscall_resolve_name(self, name: bytes) -> int:
            names[len(names) + 1] = name.decode("ascii")
            return len(names)

        def seccomp_rule_add(self, _ctx: int, action: int, number: int, _count: int) -> int:
            rules[names[number]] = action
            return 0

        def seccomp_load(self, _ctx: int) -> int:
            return 0

        def seccomp_release(self, _ctx: int) -> None:
            return None

    monkeypatch.setattr(worker_workspace, "_seccomp_library", lambda: _Library())
    worker_workspace._apply_metadata_seccomp(noop_chmod=True)

    eperm = worker_workspace._SCMP_ACT_ERRNO | errno.EPERM
    chmod_family = set(worker_workspace._METADATA_BROKER_CHMOD_SYSCALLS)
    assert set(rules) == set(worker_workspace._SECCOMP_DENIED_SYSCALLS)
    for name, action in rules.items():
        expected = worker_workspace._SCMP_ACT_ERRNO if name in chmod_family else eperm
        assert action == expected, name
    for retained in ("utimensat", "chown", "fchownat", "setxattr", "ptrace"):
        assert rules[retained] == eperm


@pytest.mark.skipif(os.name == "nt", reason="Linux Landlock+seccomp worker sandbox")
@pytest.mark.skipif(
    worker_workspace.landlock_abi_version() < 1,
    reason="Landlock is not supported by this kernel",
)
@pytest.mark.skipif(
    worker_workspace._seccomp_library() is None,
    reason="libseccomp is unavailable",
)
def test_real_worker_sandbox_chmod_succeeds_without_changing_the_mode(
    tmp_path: Path,
) -> None:
    """opencode 2.x chmods its own DB at startup and dies on EPERM."""
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir(mode=0o700)
    target = home / "opencode.db"
    target.write_bytes(b"")
    os.chmod(target, 0o640)
    probe = (
        "import os, stat, sys\n"
        "p = sys.argv[1]\n"
        "os.chmod(p, 0o600)\n"
        "fd = os.open(p, os.O_RDONLY)\n"
        "os.fchmod(fd, 0o600)\n"
        "os.close(fd)\n"
        "try:\n"
        "    os.chown(p, os.getuid(), os.getgid())\n"
        "    print('chown-allowed')\n"
        "except PermissionError:\n"
        "    print('chown-denied')\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            str(Path(worker_workspace.__file__).resolve()),
            "--landlock-exec",
            "--workspace", str(workspace),
            "--home", str(home),
            "--noop-chmod",
            "--",
            sys.executable, "-c", probe, str(target),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "chown-denied"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


def _install_modelled_boundary(
    monkeypatch: pytest.MonkeyPatch,
    scratch: Path,
    *,
    outside: "BaseException | None",
    root_only: bool = False,
    seen: "list[Path] | None" = None,
) -> None:
    """Install a modelled mediating boundary in place of ``os.chmod``.

    The mode an authorized call would have applied is remembered and served
    back through ``os.fstat`` instead of being written to the inode, because
    the worker sandbox denies the whole chmod family unconditionally and a
    model that really chmod'd could not run there at all. Every symlinked
    target is refused, which is the broker's own ``RESOLVE_NO_SYMLINKS`` rule.
    ``root_only`` models a path-scoped MAC that guards only ``/``.
    """
    applied: dict[tuple[int, int], int] = {}
    real_fstat = os.fstat
    real_stat = os.stat

    def chmod(path: object, mode: int, *_args: object, **_kwargs: object) -> None:
        target = Path(os.fspath(path))
        if seen is not None:
            seen.append(target)
        if target.is_relative_to(scratch):
            if target.is_symlink():
                raise OSError("symlinked target refused")
            identity = real_stat(target)
            applied[(identity.st_dev, identity.st_ino)] = mode
            return None
        if outside is not None and not (root_only and target.parent != Path("/")):
            raise outside
        raise FileNotFoundError(errno.ENOENT, "No such file or directory")

    def fchmod(fd: int, mode: int, *_args: object, **_kwargs: object) -> None:
        """The same modelled boundary, reached through a descriptor.

        ``fchmod`` is measured on targets the probe created, so an outside
        target exists and an unmediated boundary really applies the change
        there instead of reporting ``ENOENT``. The broker's own ``st_nlink``
        rule is modelled too: it is the refusal the measurement falls back to
        when creation is confined to the scratch.
        """
        info = real_fstat(fd)
        target = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if seen is not None:
            seen.append(target)
        if target.is_relative_to(scratch):
            if info.st_nlink != 1 and stat.S_IMODE(info.st_mode) != mode:
                raise PermissionError(1, "shared inode refused")
            applied[(info.st_dev, info.st_ino)] = mode
            return None
        if outside is not None and not (root_only and target.parent != Path("/")):
            raise outside
        applied[(info.st_dev, info.st_ino)] = mode
        return None

    def fstat(fd: int) -> os.stat_result:
        info = real_fstat(fd)
        # Consumed on read: each probe reads its own result exactly once, and
        # the throwaway file is unlinked straight after, so a later probe that
        # lands on the recycled inode number must not inherit this answer.
        mode = applied.pop((info.st_dev, info.st_ino), None)
        if mode is None:
            return info
        fields = list(info)
        fields[0] = stat.S_IFMT(info.st_mode) | mode
        return os.stat_result(fields)

    monkeypatch.setattr(os, "chmod", chmod)
    monkeypatch.setattr(os, "fchmod", fchmod)
    monkeypatch.setattr(os, "fstat", fstat)


@pytest.mark.skipif(os.name == "nt", reason="POSIX metadata broker semantics")
def test_outer_broker_probe_touches_only_its_own_scratch_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every target the measurement touches is one it just created itself.

    The positive half now asks for a *real* mode change rather than a no-op --
    a no-op succeeds even where the syscall never ran, which is what let an
    unmediated boundary look mediating -- so what bounds it instead is that the
    only inode it may change is a throwaway one it created beneath this
    request's own exec scratch, under the reserved probe basename, and removed
    again.
    """
    scratch = tmp_path / "region" / "scratch"
    scratch.mkdir(parents=True)
    neighbour = tmp_path / "region" / "neighbour.txt"
    os.close(os.open(neighbour, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    requested: list[Path] = []
    _install_modelled_boundary(
        monkeypatch,
        scratch,
        outside=PermissionError(1, "denied outside scratch"),
        seen=requested,
    )
    assert worker_workspace._outer_metadata_broker_brokered_chmod_syscalls(
        scratch
    ) == frozenset(worker_workspace._MEASURABLE_BROKERED_CHMOD_SYSCALLS)
    assert requested, "the measurement must actually issue a chmod"
    for target in requested:
        assert target.name.startswith(
            worker_workspace._METADATA_BROKER_PROBE_BASENAME_PREFIX
        ), target
    assert neighbour not in requested
    assert stat.S_IMODE(neighbour.stat().st_mode) == 0o600
    assert not list(scratch.iterdir()), "the measurement must clean up after itself"


@pytest.mark.skipif(os.name == "nt", reason="POSIX metadata broker semantics")
def test_outer_broker_probe_rejects_an_ambient_root_only_denial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """NF-2026-00841 rework: an ambient MAC must not disable the chmod deny.

    Treating any ``PermissionError`` on a ``/`` target as broker evidence let a
    path-scoped AppArmor/SELinux-like policy -- one that forbids the filesystem
    root while permitting the temporary-file region an exec scratch lives in --
    switch off the whole chmod-family deny with no canonical broker anywhere.
    The measurement therefore also probes directly beside the scratch, inside
    the region such a policy permits, and fails closed when it is allowed
    through: an ``ENOENT`` for a name that does not exist means the syscall
    really ran.
    """
    scratch = tmp_path / "region" / "scratch"
    scratch.mkdir(parents=True)
    seen: list[Path] = []
    _install_modelled_boundary(
        monkeypatch,
        scratch,
        outside=PermissionError(errno.EPERM, "Operation not permitted"),
        root_only=True,
        seen=seen,
    )
    assert (
        worker_workspace._outer_metadata_broker_brokered_chmod_syscalls(scratch)
        == frozenset()
    )
    beside = [target for target in seen if target.parent == scratch.parent]
    assert beside, "the beside-the-scratch target must actually be probed"
    assert not list(scratch.iterdir())


def test_nested_scope_declaration_protocol_is_gone() -> None:
    """The retired handshake must not come back as a second protocol.

    Declaring roots to the outer boundary and waiting for a reserved
    acknowledgement errno could never bootstrap: during a self-hosted canonical
    validation the boundary mediating a candidate's exec scratch is the
    *already loaded* canonical broker, which cannot answer a protocol that same
    candidate introduces. It therefore always reported ``boundary_allowed``,
    the nested child kept its full deny list, and unmodified Git still could
    not chmod its own request-owned ``.git/config.lock`` -- the NF-2026-00841
    false negative itself. The decision is now a measurement of the boundary
    instead, so nothing may reserve a filename, an errno or a registry.
    """
    for retired in (
        "_METADATA_BROKER_SCOPE_FILENAME",
        "_METADATA_BROKER_SCOPE_ACK_ERRNO",
        "_MetadataBrokerScopeRegistry",
        "_MetadataBrokerScopeRegistered",
        "_metadata_broker_register_scope",
        "_metadata_broker_enforce_scope",
        "_nested_metadata_scope_roots",
        "_register_nested_metadata_scope",
    ):
        assert not hasattr(worker_workspace, retired), retired


def _stub_landlock_syscalls(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[Path, int]]:
    """Exercise ``_apply_landlock``'s rule selection without confining pytest.

    ``_apply_landlock`` ends in ``prctl(NO_NEW_PRIVS)`` plus
    ``LANDLOCK_RESTRICT_SELF``, which would sandbox the test runner itself for
    the remainder of the session, so the libc entry points are replaced and the
    granted rules are recorded instead. Everything actually under test here --
    which allowed-write leaf gets a rule, which one raises, and which parent is
    authorized -- is ordinary Python and still runs for real, on real inodes.
    Stubbing the ABI probe as well keeps the expected rights host-independent.
    """

    import ctypes

    granted: list[tuple[Path, int]] = []

    class _FakeLibc:
        def syscall(self, number: int, *args: object) -> int:
            if number == worker_workspace._LANDLOCK_CREATE_RULESET:
                # A real descriptor: the production ``finally`` closes it.
                # os.O_CLOEXEC does not exist on Windows; these cases exercise
                # the platform-independent ruleset builder through a fake API,
                # so the flag is a no-op there rather than a reason the whole
                # case cannot run.
                return os.open(
                    os.devnull, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
                )
            return 0

        def prctl(self, *args: object) -> int:
            return 0

    monkeypatch.setattr(worker_workspace, "landlock_abi_version", lambda: 3)
    monkeypatch.setattr(ctypes, "CDLL", lambda *args, **kwargs: _FakeLibc())
    monkeypatch.setattr(
        worker_workspace,
        "_landlock_add_path_rule",
        lambda libc, fd, path, rights: granted.append((Path(path), rights)),
    )
    return granted


def _granted_rights(granted: list[tuple[Path, int]], path: Path) -> list[int]:
    return [rights for recorded, rights in granted if recorded == path]


def _landlock_fixture(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path.resolve()
    workspace = root / "worktree"
    home = root / "home"
    (workspace / "out").mkdir(parents=True)
    home.mkdir()
    return workspace, home


def test_landlock_lets_every_gate_run_when_an_allowed_write_leaf_was_deleted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NF-2026-00885 regression: deleting a declared output file is ordinary
    work, not tampering, yet the old ``not target.is_file()`` test could not
    tell ENOENT apart from a special file, so one deletion made all four
    declared validations exit 126 with ``landlock_target_not_regular`` before a
    single command ran.

    Setup must stay deletion-aware while granting strictly less: nothing at all
    for the absent leaf, which is never recreated, and only the one authorized
    parent it would be restored through -- exactly what a present file already
    receives, so no scope is widened.
    """

    workspace, home = _landlock_fixture(tmp_path)
    deleted = workspace / "out" / "result.txt"

    granted = _stub_landlock_syscalls(monkeypatch)
    worker_workspace._apply_landlock(workspace, home, ["out/result.txt"])

    assert not deleted.exists(), "the deleted leaf must never be recreated"
    assert _granted_rights(granted, deleted) == [], "no rule for an absent leaf"
    assert _granted_rights(granted, workspace / "out") == [
        worker_workspace._landlock_supported_mutations(3)
    ]
    assert _granted_rights(granted, workspace) == [], "root stays unwritable"


def test_landlock_never_grants_the_workspace_root_for_a_deleted_top_level_leaf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deleted leaf sitting directly in the worktree root must not promote
    the root itself to a writable directory. The root is deliberately never
    granted mutation rights -- that is what keeps the detached worktree's
    ``.git`` file intact -- so this leaf simply gets no rule at all and the
    gates still run."""

    workspace, home = _landlock_fixture(tmp_path)
    deleted = workspace / "gone.txt"

    granted = _stub_landlock_syscalls(monkeypatch)
    worker_workspace._apply_landlock(workspace, home, ["gone.txt"])

    assert not deleted.exists()
    assert _granted_rights(granted, deleted) == []
    assert _granted_rights(granted, workspace) == [], "root stays unwritable"


@pytest.mark.parametrize(
    ("kind", "marker"),
    [
        ("directory", "landlock_target_not_regular:"),
        ("symlink", "symlink_path_component_forbidden:"),
        ("dangling_symlink", "symlink_path_component_forbidden:"),
    ],
)
def test_landlock_still_fails_closed_on_non_regular_allowed_write_targets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_symlink: Callable[[Path, Path], None],
    kind: str,
    marker: str,
) -> None:
    """Deletion-awareness must not become "anything that is not a plain file is
    fine". A directory standing in for the leaf, a symlink pointing at a file
    outside the declared scope, and a dangling symlink -- the nearest miss to a
    genuine deletion, since it resolves to nothing -- all still refuse to set
    up the sandbox, and none of them hands out a rule."""

    workspace, home = _landlock_fixture(tmp_path)
    target = workspace / "out" / "result.txt"
    outside = tmp_path.resolve() / "sensitive.txt"
    outside.write_text("do-not-grant", encoding="utf-8")

    if kind == "directory":
        target.mkdir()
    elif kind == "symlink":
        make_symlink(outside, target)
    else:
        make_symlink(tmp_path.resolve() / "never_created.txt", target)

    granted = _stub_landlock_syscalls(monkeypatch)
    with pytest.raises(worker_workspace.WorkspaceError) as excinfo:
        worker_workspace._apply_landlock(workspace, home, ["out/result.txt"])

    assert str(excinfo.value).startswith(marker), str(excinfo.value)
    assert _granted_rights(granted, target) == []
    assert _granted_rights(granted, outside) == []
    assert outside.read_text(encoding="utf-8") == "do-not-grant"


def test_landlock_still_grants_a_present_allowed_write_file_and_its_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ordinary case is unchanged: a present regular leaf keeps its write
    and truncate rights, and its nested parent keeps the directory rights that
    atomic temp-file replacement needs."""

    workspace, home = _landlock_fixture(tmp_path)
    present = workspace / "out" / "result.txt"
    present.write_text("payload", encoding="utf-8")

    granted = _stub_landlock_syscalls(monkeypatch)
    worker_workspace._apply_landlock(workspace, home, ["out/result.txt"])

    assert _granted_rights(granted, present) == [
        worker_workspace._LL_WRITE_FILE | worker_workspace._LL_TRUNCATE
    ]
    assert _granted_rights(granted, workspace / "out") == [
        worker_workspace._landlock_supported_mutations(3)
    ]
    assert _granted_rights(granted, workspace) == [], "root stays unwritable"


# ---- NF-2026-00551 / NF919: literal repository assets named by a test --------
#
# A declared pytest module can depend on a repository-owned file without ever
# importing or requiring it: ``tests/test_opencode_workforce_integration.py``
# computes the path to ``vscode-extension/extension.js`` and runs Node against
# it. The card cannot list that asset as an allowed write -- the task never
# edits it -- so the Python and JS closures both looked straight past it and the
# sparse workspace shipped without the file the declared command needs.
#
# Recognizing a literal reads authority out of repository content, so the tests
# below pin both directions: extension.js is seeded, while a path naming the
# private ``.aiworkhub`` store or an untracked file beside a tracked one is
# refused. Only git-tracked, non-dot paths cross into a provider-visible tree.

_DECLARED_ASSET_MODULE = (
    "from pathlib import Path\n"
    "\n"
    "_EXTENSION_JS_PATH = (\n"
    "    Path(__file__).resolve().parents[1]\n"
    '    / "vscode-extension"\n'
    '    / "extension.js"\n'
    ")\n"
    "\n"
    "\n"
    "def test_extension_asset_is_readable() -> None:\n"
    "    assert _EXTENSION_JS_PATH.is_file()\n"
)

_COMPUTED_ASSET_MODULE = (
    "from pathlib import Path\n"
    "\n"
    'NAME = "extension.js"\n'
    "_ROOT = Path(__file__).resolve().parents[1]\n"
    '_VIA_ALIAS = _ROOT / "vscode-extension" / NAME\n'
    "_VIA_VARIABLE = (\n"
    "    Path(__file__).resolve().parents[1]\n"
    '    / "vscode-extension"\n'
    "    / NAME\n"
    ")\n"
    "_ABSENT = (\n"
    "    Path(__file__).resolve().parents[1]\n"
    '    / "vscode-extension"\n'
    '    / "absent.js"\n'
    ")\n"
    "\n"
    "\n"
    "def test_computed() -> None:\n"
    "    assert _VIA_ALIAS.name == _VIA_VARIABLE.name\n"
    "    assert not _ABSENT.exists()\n"
)

_TWO_ASSET_MODULE = (
    "from pathlib import Path\n"
    "\n"
    "_FIRST = (\n"
    "    Path(__file__).resolve().parents[1]\n"
    '    / "vscode-extension"\n'
    '    / "extension.js"\n'
    ")\n"
    "_SECOND = (\n"
    "    Path(__file__).resolve().parents[1]\n"
    '    / "vscode-extension"\n'
    '    / "package.json"\n'
    ")\n"
    "\n"
    "\n"
    "def test_two() -> None:\n"
    "    assert _FIRST.is_file() and _SECOND.is_file()\n"
)

_OUTSIDE_ROOT_ASSET_MODULE = (
    "from pathlib import Path\n"
    "\n"
    '_OUTSIDE = Path(__file__).resolve().parents[2] / "outside.js"\n'
    "\n"
    "\n"
    "def test_outside() -> None:\n"
    "    assert _OUTSIDE.is_file()\n"
)

_PRIVATE_STORE_ASSET_MODULE = (
    "from pathlib import Path\n"
    "\n"
    "_PROJECT = (\n"
    "    Path(__file__).resolve().parents[1]\n"
    '    / ".aiworkhub"\n'
    '    / "project.json"\n'
    ")\n"
    "\n"
    "\n"
    "def test_private() -> None:\n"
    "    assert _PROJECT.is_file()\n"
)

_UNTRACKED_ASSET_MODULE = (
    "from pathlib import Path\n"
    "\n"
    "_SECRET = (\n"
    "    Path(__file__).resolve().parents[1]\n"
    '    / "vscode-extension"\n'
    '    / "local-secret.js"\n'
    ")\n"
    "\n"
    "\n"
    "def test_secret() -> None:\n"
    "    assert _SECRET.is_file()\n"
)

_IMPOSSIBLE_CLIMB_ASSET_MODULE = (
    "from pathlib import Path\n"
    "\n"
    "_ABOVE_ROOT = (\n"
    "    Path(__file__).resolve().parents[1000000000000]\n"
    '    / "vscode-extension"\n'
    '    / "extension.js"\n'
    ")\n"
    "\n"
    "\n"
    "def test_above_root() -> None:\n"
    "    assert _ABOVE_ROOT.is_file()\n"
)

# Far past the anchor step cap and past the interpreter's recursion limit, so
# the chain separates a bounded walk from a recursive one.
_DEEP_PARENT_CHAIN_DEPTH = 2_000


def _deep_parent_chain_module() -> str:
    """A static anchor climbed one ``.parent`` at a time, thousands deep."""
    anchor = "Path(__file__)" + ".parent" * _DEEP_PARENT_CHAIN_DEPTH
    return (
        "from pathlib import Path\n"
        "\n"
        f'_DEEP = {anchor} / "extension.js"\n'
        "\n"
        "\n"
        "def test_deep() -> None:\n"
        "    assert _DEEP.name\n"
    )


def _track(repo: Path, *relatives: str) -> None:
    """Stage fixture paths so git reports them as repository-owned source."""
    assert _git(repo, "add", *relatives).returncode == 0


def _write_declared_asset_module(repo: Path, source: str) -> str:
    """Write the declared pytest module whose literal paths name assets."""
    module = repo / "tests" / "test_extension_bridge.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(source, encoding="utf-8")
    return "tests/test_extension_bridge.py"


def _write_extension_asset(repo: Path, name: str = "extension.js") -> Path:
    asset = repo / "vscode-extension" / name
    asset.parent.mkdir(parents=True, exist_ok=True)
    asset.write_text("module.exports = { activate() {} };\n", encoding="utf-8")
    # The closure seeds only what git tracks, so a fixture asset has to be
    # repository-owned the same way the real ``vscode-extension/extension.js``
    # is -- otherwise the positive case would pass for the wrong reason.
    _track(repo, f"vscode-extension/{name}")
    return asset


def _literal_asset_card() -> dict[str, object]:
    return {
        "allowed_writes": ["src/aiworkhub/worker_workspace.py"],
        "read_first": ["src/aiworkhub/worker_workspace.py"],
        "validation": ["python3 -m pytest -q tests/test_extension_bridge.py"],
    }


def test_pytest_validation_seeds_literal_repository_asset(repo: Path) -> None:
    """NF-2026-00551/NF919, reproduced at the provisioning boundary.

    The declared pytest module names an exact repository-owned asset and hands
    it to a child process, so neither the Python import closure nor the JS
    require closure can reach it, and the card cannot declare it as an allowed
    write. The literal path is recognized statically -- read out of the module's
    AST, never by executing it -- and seeded read-only before provider launch.
    """
    _commit_validation_worker_package(repo)
    _write_extension_asset(repo)
    _write_declared_asset_module(repo, _DECLARED_ASSET_MODULE)

    live_seeded, support_seeded, seeded = (
        worker_workspace._declared_workspace_seed_closure(
            repo, _literal_asset_card(), ("src/aiworkhub/worker_workspace.py",)
        )
    )

    assert "vscode-extension/extension.js" in support_seeded
    assert "vscode-extension/extension.js" in seeded
    # Read-only support, never a live writable seed: the card never declares it.
    assert "vscode-extension/extension.js" not in live_seeded


def test_pytest_validation_seeds_literal_repository_asset_refuses_a_symlink(
    repo: Path,
    make_symlink: Callable[[Path, Path], None],
) -> None:
    """A literal asset reached through a link is refused, never skipped.

    The seed copier rejects symlinks, so quietly dropping this case would
    provision a workspace whose declared command fails on an unexplained
    missing file instead of naming the link that caused it.
    """
    _write_extension_asset(repo, "real-extension.js")
    make_symlink(
        repo / "vscode-extension" / "real-extension.js",
        repo / "vscode-extension" / "extension.js",
    )
    module = _write_declared_asset_module(repo, _DECLARED_ASSET_MODULE)

    with pytest.raises(worker_workspace.WorkspaceError) as excinfo:
        worker_workspace._resolve_literal_repository_assets(repo, (module,))
    assert "symlink" in str(excinfo.value)


def test_pytest_validation_seeds_literal_repository_asset_refuses_outside_root(
    repo: Path,
) -> None:
    """A literal path that leaves the repository is refused.

    Such a file can never be provisioned into a sparse worktree, so failing
    closed names the mis-declared dependency rather than producing a workspace
    that cannot pass.
    """
    (repo.parent / "outside.js").write_text("module.exports = {};\n", encoding="utf-8")
    module = _write_declared_asset_module(repo, _OUTSIDE_ROOT_ASSET_MODULE)

    with pytest.raises(worker_workspace.WorkspaceError) as excinfo:
        worker_workspace._resolve_literal_repository_assets(repo, (module,))
    assert "path_escapes_workspace" in str(excinfo.value)


def test_pytest_validation_seeds_literal_repository_asset_never_guesses(
    repo: Path,
) -> None:
    """Only fully literal paths are recognized.

    A component that comes from a variable is left alone even though the file
    it would name exists, and a literal path with no regular file behind it is
    simply not seeded.
    """
    _write_extension_asset(repo)
    module = _write_declared_asset_module(repo, _COMPUTED_ASSET_MODULE)

    assert worker_workspace._resolve_literal_repository_assets(repo, (module,)) == ()


def test_pytest_validation_seeds_literal_repository_asset_respects_seed_limit(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
) -> None:
    """Asset recognition accumulates under ``MAX_SEED_FILES`` like every other
    closure, so a module naming many paths cannot widen the workspace without
    bound."""
    _write_extension_asset(repo)
    (repo / "vscode-extension" / "package.json").write_text(
        '{"name": "fixture"}\n', encoding="utf-8"
    )
    _track(repo, "vscode-extension/package.json")
    module = _write_declared_asset_module(repo, _TWO_ASSET_MODULE)

    assert worker_workspace._resolve_literal_repository_assets(repo, (module,)) == (
        "vscode-extension/extension.js",
        "vscode-extension/package.json",
    )

    monkeypatch.setattr(worker_workspace, "MAX_SEED_FILES", 1)
    with pytest.raises(worker_workspace.WorkspaceError) as excinfo:
        worker_workspace._resolve_literal_repository_assets(repo, (module,))
    assert "seed_file_limit_exceeded" in str(excinfo.value)


def test_pytest_validation_seeds_literal_repository_asset_refuses_private(
    repo: Path,
) -> None:
    """A literal ``.aiworkhub`` path never becomes a seed.

    The coordinator's private store lives inside the repository and holds task
    state, runtime credentials and the nested worktrees themselves.  A declared
    pytest module is repository content -- on a card that may write tests, the
    candidate's own content -- so resolving any literal it names would let that
    module nominate those bytes for copying into the provider-visible sparse
    worktree, widening workspace authority from declared inputs to arbitrary
    private files.
    """
    _commit_validation_worker_package(repo)
    private = repo / ".aiworkhub" / "project.json"
    private.parent.mkdir(parents=True, exist_ok=True)
    private.write_text('{"token": "do-not-disclose"}\n', encoding="utf-8")
    # Tracked deliberately: the refusal is categorical, not a side effect of
    # this path happening to be ignored in some particular checkout.
    _track(repo, ".aiworkhub/project.json")
    module = _write_declared_asset_module(repo, _PRIVATE_STORE_ASSET_MODULE)

    assert worker_workspace._resolve_literal_repository_assets(repo, (module,)) == ()

    _live, support_seeded, seeded = worker_workspace._declared_workspace_seed_closure(
        repo, _literal_asset_card(), ("src/aiworkhub/worker_workspace.py",)
    )

    # ``create_workspace`` copies every support seed out of the canonical repo,
    # so absence here is what keeps the bytes out of the worker's reach.
    assert ".aiworkhub/project.json" not in support_seeded
    assert ".aiworkhub/project.json" not in seeded


def test_pytest_validation_seeds_literal_repository_asset_refuses_untracked(
    repo: Path,
) -> None:
    """An untracked file beside a tracked asset is local state, not source.

    ``vscode-extension/`` is a legitimate source directory, so a path-shape rule
    alone would happily copy anything dropped inside it.  Git's index is what
    separates repository-owned source from a developer's scratch file, and only
    the tracked one is allowed across into the workspace.
    """
    _write_extension_asset(repo)
    secret = repo / "vscode-extension" / "local-secret.js"
    secret.write_text(
        "module.exports = { token: 'do-not-disclose' };\n", encoding="utf-8"
    )
    module = _write_declared_asset_module(repo, _UNTRACKED_ASSET_MODULE)

    # A regular file, inside a source directory, reachable and readable: the
    # only thing that disqualifies it is that the repository does not own it.
    assert secret.is_file()
    assert worker_workspace._resolve_literal_repository_assets(repo, (module,)) == ()


def test_pytest_validation_seeds_literal_repository_asset_refuses_impossible_climb(
    repo: Path,
) -> None:
    """An anchor climbing above the repository is refused on arithmetic.

    ``parents[1000000000000]`` is one static integer in the module's AST, and
    walking it a parent at a time to discover that it left the repository would
    hold coordinator provisioning for hours before the beneath-root guard could
    say so.  The declaring module is only two components deep, so a climb past
    that is impossible before any path is touched -- and the elapsed-time bound
    below is what makes the refusal cheap rather than merely correct.
    """
    _write_extension_asset(repo)
    module = _write_declared_asset_module(repo, _IMPOSSIBLE_CLIMB_ASSET_MODULE)

    started = time.monotonic()
    with pytest.raises(worker_workspace.WorkspaceError) as excinfo:
        worker_workspace._resolve_literal_repository_assets(repo, (module,))
    elapsed = time.monotonic() - started

    assert "path_escapes_workspace" in str(excinfo.value)
    # Slack enough that this measures the cap and not the machine, while still
    # separating an O(1) refusal from a trillion-step climb by a wide margin.
    assert elapsed < 10.0


def test_pytest_validation_seeds_literal_repository_asset_bounds_deep_parent_chain(
    repo: Path,
) -> None:
    """A deeply chained ``.parent`` anchor resolves nothing and never crashes.

    ``ast.parse`` builds this chain without recursing, so recognizing the anchor
    was the only step that could not survive it: one recursive call per
    ``.parent`` raised RecursionError straight out of provisioning, an untyped
    crash on a path that only reads repository content.  Past the step cap the
    expression is simply not an anchor, which is the same answer any other
    unrecognized expression gets.
    """
    _write_extension_asset(repo)
    module = _write_declared_asset_module(repo, _deep_parent_chain_module())

    started = time.monotonic()
    assert worker_workspace._resolve_literal_repository_assets(repo, (module,)) == ()
    assert time.monotonic() - started < 10.0


# --- NF-2026-01024: Path(<imported module>.__file__) sibling reads ----------
#
# tests/test_runtime_adapters.py:668-670 reads
# ``Path(runtime_adapters.__file__).with_name("worker_supervisor.py")`` as
# text.  ``worker_supervisor.py`` is never imported, so it stays skip-worktree
# and the test fails only in the sparse worktree unless this exact literal
# shape -- anchored on an imported module's own ``__file__``, not the
# declaring test's -- is also recognized.


def _write_pkgtest_sibling_asset_module(repo: Path) -> None:
    package = repo / "src" / "pkgtest_sibling_asset"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "mod.py").write_text("", encoding="utf-8")
    _track(
        repo,
        "src/pkgtest_sibling_asset/__init__.py",
        "src/pkgtest_sibling_asset/mod.py",
    )


_MODULE_FILE_WITH_NAME_ASSET_MODULE = (
    "from pathlib import Path\n"
    "from pkgtest_sibling_asset import mod\n"
    "\n"
    '_OTHER = Path(mod.__file__).with_name("other.py")\n'
    "\n"
    "\n"
    "def test_other_is_readable() -> None:\n"
    '    assert _OTHER.read_text(encoding="utf-8")\n'
)

_MODULE_FILE_PARENT_SLASH_ASSET_MODULE = (
    "from pathlib import Path\n"
    "from pkgtest_sibling_asset import mod\n"
    "\n"
    '_OTHER = Path(mod.__file__).parent / "other.py"\n'
    "\n"
    "\n"
    "def test_other_is_readable() -> None:\n"
    '    assert _OTHER.read_text(encoding="utf-8")\n'
)

_MODULE_FILE_DOT_PREFIXED_ASSET_MODULE = (
    "from pathlib import Path\n"
    "from pkgtest_sibling_asset import mod\n"
    "\n"
    '_HIDDEN = Path(mod.__file__).with_name(".hidden.py")\n'
    "\n"
    "\n"
    "def test_hidden_is_readable() -> None:\n"
    '    assert _HIDDEN.read_text(encoding="utf-8")\n'
)


def test_module_file_with_name_sibling_asset_is_seeded(repo: Path) -> None:
    """``Path(<imported module>.__file__).with_name(<literal>)`` seeds the sibling."""
    _write_pkgtest_sibling_asset_module(repo)
    (repo / "src" / "pkgtest_sibling_asset" / "other.py").write_text(
        "OTHER = True\n", encoding="utf-8"
    )
    _track(repo, "src/pkgtest_sibling_asset/other.py")
    module = _write_declared_asset_module(repo, _MODULE_FILE_WITH_NAME_ASSET_MODULE)

    result = worker_workspace._resolve_literal_repository_assets(repo, (module,))

    assert result == ("src/pkgtest_sibling_asset/other.py",)


def test_module_file_parent_slash_sibling_asset_is_seeded(repo: Path) -> None:
    """``Path(<imported module>.__file__).parent / <literal>`` seeds the sibling."""
    _write_pkgtest_sibling_asset_module(repo)
    (repo / "src" / "pkgtest_sibling_asset" / "other.py").write_text(
        "OTHER = True\n", encoding="utf-8"
    )
    _track(repo, "src/pkgtest_sibling_asset/other.py")
    module = _write_declared_asset_module(repo, _MODULE_FILE_PARENT_SLASH_ASSET_MODULE)

    result = worker_workspace._resolve_literal_repository_assets(repo, (module,))

    assert result == ("src/pkgtest_sibling_asset/other.py",)


def test_module_file_sibling_asset_refuses_untracked(repo: Path) -> None:
    """A sibling reached through ``<module>.__file__`` still needs git tracking.

    ``pkgtest_sibling_asset`` is a legitimate source package, so a path-shape
    rule alone would happily copy anything dropped inside it; only the
    git-tracked file is allowed across into the workspace.
    """
    _write_pkgtest_sibling_asset_module(repo)
    (repo / "src" / "pkgtest_sibling_asset" / "other.py").write_text(
        "OTHER = True\n", encoding="utf-8"
    )
    module = _write_declared_asset_module(repo, _MODULE_FILE_WITH_NAME_ASSET_MODULE)

    assert worker_workspace._resolve_literal_repository_assets(repo, (module,)) == ()


def test_module_file_sibling_asset_refuses_dot_prefixed(repo: Path) -> None:
    """A dot-prefixed sibling name is refused even though it is tracked."""
    _write_pkgtest_sibling_asset_module(repo)
    (repo / "src" / "pkgtest_sibling_asset" / ".hidden.py").write_text(
        "HIDDEN = True\n", encoding="utf-8"
    )
    _track(repo, "src/pkgtest_sibling_asset/.hidden.py")
    module = _write_declared_asset_module(repo, _MODULE_FILE_DOT_PREFIXED_ASSET_MODULE)

    assert worker_workspace._resolve_literal_repository_assets(repo, (module,)) == ()




# A literal asset was nominated by a declared test module, not by the card, so
# whatever its local requires reach was nominated by that same content and may
# cross only under the asset's own rules: tracked by git, no dot component. The
# card's own JS roots keep the ungated walk in ``_resolve_local_js_requires``.


def _write_requiring_extension(repo: Path, *targets: str) -> None:
    """Track an ``extension.js`` whose local requires name exactly ``targets``."""
    asset = repo / "vscode-extension" / "extension.js"
    asset.parent.mkdir(parents=True, exist_ok=True)
    asset.write_text(
        "".join(f"require('{target}');\n" for target in targets)
        + "module.exports = { activate() {} };\n",
        encoding="utf-8",
    )
    _track(repo, "vscode-extension/extension.js")


def _write_tracked_runtime(repo: Path, name: str, source: str) -> str:
    relative = f"vscode-extension/{name}"
    (repo / relative).write_text(source, encoding="utf-8")
    _track(repo, relative)
    return relative


def test_pytest_validation_seeds_literal_repository_asset_require_chain(
    repo: Path,
) -> None:
    """A literal asset still brings its tracked ``./runtime-*`` require chain.

    The gate on what a literal asset requires admits repository-owned source, so
    the measured shape -- ``extension.js`` -> ``./runtime-retention`` ->
    ``./runtime-provider-boundary`` -- still arrives whole, as read-only support.
    """
    _commit_validation_worker_package(repo)
    _write_requiring_extension(repo, "./runtime-retention")
    chain = (
        "vscode-extension/extension.js",
        _write_tracked_runtime(
            repo,
            "runtime-retention.js",
            "module.exports = require('./runtime-provider-boundary');\n",
        ),
        _write_tracked_runtime(
            repo, "runtime-provider-boundary.js", "module.exports = {};\n"
        ),
    )
    _write_declared_asset_module(repo, _DECLARED_ASSET_MODULE)

    live_seeded, support_seeded, _seeded = (
        worker_workspace._declared_workspace_seed_closure(
            repo, _literal_asset_card(), ("src/aiworkhub/worker_workspace.py",)
        )
    )

    assert set(chain) <= set(support_seeded)
    assert not set(chain) & set(live_seeded)


def test_pytest_validation_seeds_literal_repository_asset_requires_only_source(
    repo: Path,
) -> None:
    """A literal asset's requires never carry private or untracked bytes across.

    The asset itself passes both literal rules, but what its requires reach was
    nominated by the same declared module, so it has to pass them too: a tracked
    ``.aiworkhub/project.json`` and an untracked sibling are both refused, while
    the tracked sibling beside them still seeds -- the gate filters the walk, it
    does not stop it.
    """
    _commit_validation_worker_package(repo)
    _write_requiring_extension(
        repo, "./runtime-retention", "../.aiworkhub/project.json", "./local-secret.js"
    )
    _write_tracked_runtime(repo, "runtime-retention.js", "module.exports = {};\n")
    private = repo / ".aiworkhub" / "project.json"
    private.parent.mkdir(parents=True, exist_ok=True)
    private.write_text('{"token": "do-not-disclose"}\n', encoding="utf-8")
    # Tracked deliberately, as for the direct literal: the refusal is
    # categorical, not a side effect of an ignore rule in this checkout.
    _track(repo, ".aiworkhub/project.json")
    (repo / "vscode-extension" / "local-secret.js").write_text(
        "module.exports = { token: 'do-not-disclose' };\n", encoding="utf-8"
    )
    _write_declared_asset_module(repo, _DECLARED_ASSET_MODULE)

    _live, support_seeded, seeded = worker_workspace._declared_workspace_seed_closure(
        repo, _literal_asset_card(), ("src/aiworkhub/worker_workspace.py",)
    )

    assert "vscode-extension/runtime-retention.js" in support_seeded
    # ``create_workspace`` copies every seed out of the canonical repository, so
    # absence here is what keeps these bytes out of the provider's reach.
    assert ".aiworkhub/project.json" not in seeded
    assert "vscode-extension/local-secret.js" not in seeded


def test_pytest_validation_seeds_literal_repository_asset_require_skips_nul(
    repo: Path,
) -> None:
    """A NUL inside a literal asset's require target is skipped, never raised.

    The target comes out of the asset's own bytes, and ``os`` raises an untyped
    ValueError on a NUL rather than answering for it; it names no file, so
    nothing is seeded for it and provisioning carries on.
    """
    _write_requiring_extension(repo, "./runtime\x00.js")

    assert worker_workspace._resolve_literal_asset_requires(
        repo, ("vscode-extension/extension.js",), ()
    ) == ("vscode-extension/extension.js",)


# CPython refuses int-to-str conversion past this many digits; 0 disables it.
_INT_STR_DIGITS = sys.get_int_max_str_digits() or 4300


@pytest.mark.parametrize(
    "index",
    ["0x" + "f" * (_INT_STR_DIGITS + 1), "9" * _INT_STR_DIGITS],
    ids=["hex-past-the-limit", "decimal-at-the-limit"],
)
def test_pytest_validation_seeds_literal_repository_asset_bounds_huge_parents_index(
    repo: Path, index: str
) -> None:
    """A ``parents[...]`` literal too long to format still fails closed, typed.

    A hex literal parses at any length, and the parser accepts a decimal one of
    exactly the digit limit -- the climb then adds one level and passes it.
    Interpolating either total into the refusal raised CPython's untyped
    ValueError out of provisioning instead of the WorkspaceError every other
    impossible climb gets.
    """
    _write_extension_asset(repo)
    module = _write_declared_asset_module(
        repo,
        "from pathlib import Path\n"
        "\n"
        f'_HUGE = Path(__file__).resolve().parents[{index}] / "extension.js"\n',
    )

    with pytest.raises(worker_workspace.WorkspaceError) as excinfo:
        worker_workspace._resolve_literal_repository_assets(repo, (module,))
    assert "path_escapes_workspace" in str(excinfo.value)


@pytest.mark.parametrize(
    "components",
    [
        '"vscode-extension" / "extension.js\\x00"',
        '"vscode-extension\\x00" / "extension.js"',
    ],
    ids=["nul-in-file-name", "nul-in-directory"],
)
def test_pytest_validation_seeds_literal_repository_asset_skips_nul_component(
    repo: Path, components: str
) -> None:
    """A literal component carrying NUL names no file, so it seeds nothing.

    No POSIX path can hold a NUL, and ``os`` raises an untyped ValueError rather
    than answering for one, so the component is refused before any filesystem
    call instead of crashing provisioning. The real asset stays tracked and
    readable beside it, so only the NUL explains the empty result.
    """
    _write_extension_asset(repo)
    module = _write_declared_asset_module(
        repo,
        "from pathlib import Path\n"
        "\n"
        f"_NUL = Path(__file__).resolve().parents[1] / {components}\n",
    )

    assert worker_workspace._resolve_literal_repository_assets(repo, (module,)) == ()


@pytest.mark.parametrize(
    "components",
    [
        '"vscode-extension" / "extension.js\\ud800"',
        f'"vscode-extension" / "{"x" * 256}.js"',
        f'"{"x/" * 2048}vscode-extension" / "extension.js"',
    ],
    ids=["lone-surrogate", "component-past-name-max", "path-past-path-max"],
)
def test_pytest_validation_seeds_literal_repository_asset_skips_unrepresentable_path(
    repo: Path, components: str
) -> None:
    """A literal no OS path can hold seeds nothing, exactly as a NUL does.

    ``os`` cannot encode a lone surrogate, and the kernel refuses a component
    past NAME_MAX or a whole path past PATH_MAX before any lookup, so each one
    raised an untyped UnicodeEncodeError or ENAMETOOLONG out of provisioning.
    None of them names a file, so each is refused before any filesystem call.
    """
    _write_extension_asset(repo)
    module = _write_declared_asset_module(
        repo,
        "from pathlib import Path\n"
        "\n"
        f"_ASSET = Path(__file__).resolve().parents[1] / {components}\n",
    )

    assert worker_workspace._resolve_literal_repository_assets(repo, (module,)) == ()


def test_pytest_validation_seeds_literal_repository_asset_windows_components() -> None:
    """A deep Windows path is judged per component, never as one long name.

    Splitting the encoded bytes on ``/`` alone saw a nested ``PureWindowsPath``
    (stringified with ``\\``) as a single 285-byte component and refused a valid
    tracked asset; Linux PATH_MAX is not Windows semantics either.
    """
    from pathlib import PurePosixPath, PureWindowsPath

    deep = PureWindowsPath("C:/" + "/".join(["short"] * 45) + "/extension.js")
    assert len(str(deep)) > 255
    assert not worker_workspace._is_unrepresentable_path(deep)
    too_deep = PureWindowsPath("C:/" + "/".join(["short"] * 800) + "/extension.js")
    assert not worker_workspace._is_unrepresentable_path(too_deep)
    assert worker_workspace._is_unrepresentable_path(
        PureWindowsPath("C:/repo/" + "x" * 256 + "/extension.js")
    )
    assert worker_workspace._is_unrepresentable_path(PureWindowsPath("C:/a\x00b"))
    posix_deep = PurePosixPath("/" + "/".join(["short"] * 45) + "/extension.js")
    assert not worker_workspace._is_unrepresentable_path(posix_deep)
    assert worker_workspace._is_unrepresentable_path(
        PurePosixPath("/repo/" + "x" * 256 + "/extension.js")
    )


@pytest.mark.parametrize(
    "target",
    ["./" + "x" * 256, "./" + "x" * 252],
    ids=["target-past-name-max", "derived-name-past-name-max"],
)
def test_pytest_validation_seeds_literal_repository_asset_require_overlong_is_typed(
    repo: Path, target: str
) -> None:
    """A literal asset's require past NAME_MAX fails closed typed, not as OSError.

    The kernel refuses such a name before any lookup, whether it is the target
    itself or only the ``.json`` sibling derived from it, and that ENAMETOOLONG
    escaped provisioning untyped. A name no OS path can hold is never tried, so
    the require is unresolved like any other and gets the same typed refusal.
    """
    _write_requiring_extension(repo, target)

    with pytest.raises(worker_workspace.WorkspaceError) as excinfo:
        worker_workspace._resolve_literal_asset_requires(
            repo, ("vscode-extension/extension.js",), ()
        )
    assert "validation_js_require_unresolved" in str(excinfo.value)
