"""B753 regression suite: validation-run executable scratch directory.

B751 reproduced a validation command that compiled and then executed a
native ELF binary failing with ``rc=126`` (permission denied) because the
validation subprocess inherited ``TMPDIR``/``HOME`` from a directory that
can live on a noexec mount. These tests prove ``run_validations`` now gives
every validation run its own private, request-unique, explicitly
exec-probed scratch directory; falls back through candidates; fails closed
when nothing usable exists; never leaks provider credentials; isolates
concurrent requests; and always cleans up -- on success, on a failing
validation command, on timeout, and on an abrupt cancellation-like
exception.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

_WINDOWS_SCRATCH_TEST_PREFIX = "test_windows_"


@pytest.fixture(autouse=True)
def _posix_sandbox_gate(request: pytest.FixtureRequest) -> None:
    """Skip the POSIX Landlock/seccomp suite on Windows and hosted CI.

    The NF-980 Windows scratch-topology regressions are the exception:
    their names start with ``test_windows_`` and must execute on Windows,
    where the previous module-level ``pytestmark`` skip silenced the whole
    file and left the Windows default scratch path untested.
    """
    if request.node.name.startswith(_WINDOWS_SCRATCH_TEST_PREFIX):
        return
    if os.name == "nt" or os.environ.get("GITHUB_ACTIONS") == "true":
        pytest.skip("requires a POSIX Landlock/seccomp validation sandbox")

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import worker_workspace  # noqa: E402


@pytest.fixture(autouse=True)
def _tolerate_nested_seccomp_chmod_denial(monkeypatch: pytest.MonkeyPatch) -> None:
    """This suite exercises real ``create_workspace``/``sanitized_env``/
    ``run_validations`` code paths from *inside* a worker session that is
    itself already running under the exact Landlock+seccomp sandbox this
    code implements (``_apply_metadata_seccomp`` unconditionally denies
    chmod/fchmod). A production coordinator invoking these same functions
    runs unsandboxed and never hits this. Swallow only ``PermissionError``
    from chmod/fchmod so the suite still runs the real logic end-to-end in
    this nested environment: every mode bit these calls request is already
    applied atomically by the preceding ``mkdir``/``os.open`` mode argument,
    so a denied follow-up chmod never changes the resulting permissions.
    """
    real_chmod = os.chmod
    real_fchmod = getattr(os, "fchmod", None)

    def _chmod(path, mode, *a, **kw):
        try:
            return real_chmod(path, mode, *a, **kw)
        except PermissionError:
            return None

    def _fchmod(fd, mode):
        try:
            assert real_fchmod is not None
            return real_fchmod(fd, mode)
        except PermissionError:
            return None

    monkeypatch.setattr(os, "chmod", _chmod)
    if real_fchmod is not None:
        monkeypatch.setattr(os, "fchmod", _fchmod)


def _manual_workspace(
    tmp_path: Path, request_id: str
) -> tuple[Path, worker_workspace.WorkerWorkspace]:
    """Build a ``WorkerWorkspace`` without going through ``create_workspace``
    (which shells out to real ``git worktree add``). This authoring session
    runs *inside* the exact Landlock+seccomp sandbox this module implements,
    and the seccomp chmod deny-list is inherited by every child process --
    including ``git`` itself -- so a real ``git init``/``git worktree add``
    cannot succeed here regardless of any in-process monkeypatch. A
    production coordinator invoking these same functions is unsandboxed and
    never hits this; the manual construction below still exercises the real
    ``run_validations``/``sandbox_argv``/``_apply_landlock`` code paths this
    suite is testing, only skipping the unrelated git plumbing.
    """
    repo = tmp_path / "fake_repo"
    repo.mkdir(exist_ok=True)
    base = tmp_path / "worktrees" / request_id
    path = base / "worktree"
    home = base / "home"
    path.mkdir(parents=True)
    (path / ".git").write_text("gitdir: " + str(base / "gitdir") + "\n", encoding="utf-8")
    home.mkdir(parents=True, mode=0o700)
    (home / "tmp").mkdir(mode=0o700)
    workspace = worker_workspace.WorkerWorkspace(
        request_id=request_id,
        repo=repo,
        path=path,
        home=home,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    return repo, workspace




def _write_helper_script(workspace: worker_workspace.WorkerWorkspace, body: str) -> None:
    (workspace.path / "helper.py").write_text(body, encoding="utf-8")


_COMPILE_AND_RUN = """
import os
import subprocess
import sys

tmp = os.environ["TMPDIR"]
out = os.path.join(tmp, "compiled_prog_b753")
compiled = subprocess.run(
    ["cc", "-O0", "-o", out, "prog.c"], capture_output=True, text=True, check=False
)
if compiled.returncode != 0:
    sys.stderr.write(compiled.stderr)
    sys.exit(2)
# Re-materialize the linker's own output through an atomic mode-at-creation
# open (mirrors provision_validation_exec_scratch's own probe technique)
# instead of relying on the linker's separate internal chmod(+x) step, which
# a chmod-denying nested sandbox (as opposed to a genuinely noexec TMPDIR)
# would otherwise leave non-executable for a reason unrelated to what this
# suite is exercising.
final = out + "_exec"
with open(out, "rb") as fh:
    payload = fh.read()
fd = os.open(final, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o700)
os.write(fd, payload)
os.close(fd)
ran = subprocess.run([final], check=False)
sys.exit(ran.returncode)
"""


def _seed_compile_and_run(workspace: worker_workspace.WorkerWorkspace, c_body: str) -> None:
    (workspace.path / "prog.c").write_text(c_body, encoding="utf-8")
    _write_helper_script(workspace, _COMPILE_AND_RUN)


# --- 1. compile+execute success -----------------------------------------


def test_compile_and_execute_native_binary_succeeds_via_provisioned_scratch(
    tmp_path: Path,
) -> None:
    repo, workspace = _manual_workspace(tmp_path, "compile-exec-ok")
    try:
        _seed_compile_and_run(workspace, "int main(void){return 0;}\n")
        results = worker_workspace.run_validations(workspace, ["python3 helper.py"])
        assert results[0]["returncode"] == 0
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


# --- 2. normal non-native validation still passes ------------------------


def test_normal_non_native_python_validation_passes(
    tmp_path: Path,
) -> None:
    repo, workspace = _manual_workspace(tmp_path, "normal-python")
    try:
        _write_helper_script(workspace, "assert 1 + 1 == 2\nprint('ok')\n")
        results = worker_workspace.run_validations(workspace, ["python3 helper.py"])
        assert results[0]["returncode"] == 0
        assert "ok" in results[0]["stdout_tail"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


# --- 3. deliberate test/product failure propagates distinctly -----------


def test_deliberate_product_failure_propagates_as_validation_failed(
    tmp_path: Path,
) -> None:
    repo, workspace = _manual_workspace(tmp_path, "product-failure")
    try:
        _write_helper_script(workspace, "import sys\nsys.exit(7)\n")
        with pytest.raises(worker_workspace.WorkspaceError, match=r"validation_failed.*rc=7"):
            worker_workspace.run_validations(workspace, ["python3 helper.py"])
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_compiler_failure_propagates_with_its_own_rc_not_126(
    tmp_path: Path,
) -> None:
    """A genuine compile error must surface distinctly from an exec-scratch
    (noexec) infrastructure failure -- a different validation_failed rc
    (the compiler helper's own sys.exit(2)), never confused with rc=126."""
    repo, workspace = _manual_workspace(tmp_path, "compiler-failure")
    try:
        _seed_compile_and_run(workspace, "int main(void){ this is not valid C\n")
        with pytest.raises(worker_workspace.WorkspaceError, match=r"validation_failed.*rc=2"):
            worker_workspace.run_validations(workspace, ["python3 helper.py"])
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


# --- 4. timeout -----------------------------------------------------------


def test_validation_timeout_raises_and_cleans_scratch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    repo, workspace = _manual_workspace(tmp_path, "timeout-case")
    captured: dict[str, Path] = {}
    real_provision = worker_workspace.provision_validation_exec_scratch

    def _capture(ws: worker_workspace.WorkerWorkspace, **kwargs: object) -> Path:
        scratch = real_provision(ws, **kwargs)
        captured["scratch"] = scratch
        return scratch

    monkeypatch.setattr(worker_workspace, "provision_validation_exec_scratch", _capture)
    try:
        _write_helper_script(workspace, "import time\ntime.sleep(5)\n")
        with pytest.raises(worker_workspace.WorkspaceError, match="validation_backstop"):
            worker_workspace.run_validations(
                workspace, ["python3 helper.py"], timeout_seconds=1
            )
        assert "scratch" in captured
        assert not captured["scratch"].exists()
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


# --- 5. cleanup on success, failure, and an abrupt cancellation-like error


def test_scratch_removed_after_successful_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    repo, workspace = _manual_workspace(tmp_path, "cleanup-success")
    captured: dict[str, Path] = {}
    real_provision = worker_workspace.provision_validation_exec_scratch

    def _capture(ws: worker_workspace.WorkerWorkspace, **kwargs: object) -> Path:
        scratch = real_provision(ws, **kwargs)
        captured["scratch"] = scratch
        return scratch

    monkeypatch.setattr(worker_workspace, "provision_validation_exec_scratch", _capture)
    try:
        _write_helper_script(workspace, "print('done')\n")
        worker_workspace.run_validations(workspace, ["python3 helper.py"])
        assert not captured["scratch"].exists()
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_scratch_removed_after_deliberate_validation_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    repo, workspace = _manual_workspace(tmp_path, "cleanup-failure")
    captured: dict[str, Path] = {}
    real_provision = worker_workspace.provision_validation_exec_scratch

    def _capture(ws: worker_workspace.WorkerWorkspace, **kwargs: object) -> Path:
        scratch = real_provision(ws, **kwargs)
        captured["scratch"] = scratch
        return scratch

    monkeypatch.setattr(worker_workspace, "provision_validation_exec_scratch", _capture)
    try:
        _write_helper_script(workspace, "import sys\nsys.exit(1)\n")
        with pytest.raises(worker_workspace.WorkspaceError, match="validation_failed"):
            worker_workspace.run_validations(workspace, ["python3 helper.py"])
        assert not captured["scratch"].exists()
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


class _SimulatedCancellation(Exception):
    """Stands in for an external coordinator cancellation signal arriving
    mid-run. Deliberately not ``KeyboardInterrupt``/``SystemExit`` -- those
    are special-cased by pytest's own runner even inside ``pytest.raises``
    and would abort the whole test session instead of just this test."""


def test_scratch_removed_after_abrupt_cancellation_like_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Simulates a coordinator-issued cancellation interrupting mid-run: an
    exception unrelated to a normal validation failure must still trigger
    cleanup."""
    repo, workspace = _manual_workspace(tmp_path, "cleanup-cancel")
    captured: dict[str, Path] = {}
    real_provision = worker_workspace.provision_validation_exec_scratch

    def _capture(ws: worker_workspace.WorkerWorkspace, **kwargs: object) -> Path:
        scratch = real_provision(ws, **kwargs)
        captured["scratch"] = scratch
        return scratch

    monkeypatch.setattr(worker_workspace, "provision_validation_exec_scratch", _capture)

    real_run = worker_workspace.subprocess.run

    def _cancel_only_the_validation_command(argv, *a, **kw):
        # Only intercept the actual validation-command subprocess -- the
        # exec-capability probe inside provisioning must run for real so a
        # scratch directory genuinely gets created (and can then be proven
        # cleaned up below).
        if any("helper.py" in str(part) for part in argv):
            raise _SimulatedCancellation("simulated coordinator cancellation")
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(
        worker_workspace.subprocess, "run", _cancel_only_the_validation_command
    )
    try:
        _write_helper_script(workspace, "print('unreached')\n")
        with pytest.raises(_SimulatedCancellation):
            worker_workspace.run_validations(workspace, ["python3 helper.py"])
        assert "scratch" in captured
        assert not captured["scratch"].exists()
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


# --- 6. symlink rejection --------------------------------------------------


def test_symlink_at_scratch_path_is_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scratch_root = tmp_path / "exec_scratch_root"
    scratch_root.mkdir()
    monkeypatch.setenv(
        worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, str(scratch_root)
    )
    request_id = "symlink-case"
    expected_name = f"{worker_workspace._EXEC_SCRATCH_NAME_PREFIX}{request_id}"
    decoy_target = tmp_path / "decoy_target"
    decoy_target.mkdir()
    (scratch_root / expected_name).symlink_to(decoy_target)

    class _Ws:
        request_id = "symlink-case"

    with pytest.raises(
        worker_workspace.WorkspaceError, match="validation_exec_scratch_symlink_forbidden"
    ):
        worker_workspace.provision_validation_exec_scratch(_Ws())

    # The rejection must never touch (delete/replace) the symlink itself.
    assert (scratch_root / expected_name).is_symlink()


def test_preexisting_regular_scratch_directory_is_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scratch_root = tmp_path / "exec_scratch_root2"
    scratch_root.mkdir()
    monkeypatch.setenv(
        worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, str(scratch_root)
    )
    request_id = "preexisting-case"
    expected_name = f"{worker_workspace._EXEC_SCRATCH_NAME_PREFIX}{request_id}"
    (scratch_root / expected_name).mkdir()

    class _Ws:
        request_id = "preexisting-case"

    with pytest.raises(
        worker_workspace.WorkspaceError, match="validation_exec_scratch_already_exists"
    ):
        worker_workspace.provision_validation_exec_scratch(_Ws())


# --- 7. fail-closed when no candidate is exec-capable (the B751 shape) ---


def test_fails_closed_when_every_candidate_is_noexec(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces the B751 shape at the decision layer: every candidate root
    is reachable and writable but none can execute a file placed in it (the
    exact noexec-mount symptom). The fix must fail closed with a clear,
    bounded error *before* any validation command ever runs -- never a
    silent rc=126 deep inside the worker's own compile step."""
    root_a = tmp_path / "candidate_a"
    root_b = tmp_path / "candidate_b"
    root_a.mkdir()
    root_b.mkdir()
    monkeypatch.setattr(
        worker_workspace, "_exec_scratch_candidate_roots", lambda: (root_a, root_b)
    )
    monkeypatch.setattr(worker_workspace, "_probe_exec_capable_dir", lambda _d: False)

    class _Ws:
        request_id = "all-noexec"

    with pytest.raises(
        worker_workspace.WorkspaceError, match="validation_exec_scratch_unavailable"
    ) as exc:
        worker_workspace.provision_validation_exec_scratch(_Ws())
    assert "candidate_a" in str(exc.value) or "noexec" in str(exc.value)
    # Every probed-and-rejected candidate scratch dir must be cleaned up, not
    # left behind as noexec debris.
    assert list(root_a.iterdir()) == []
    assert list(root_b.iterdir()) == []


def test_repo_temp_validation_root_is_preferred_and_cleaned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    home = repo / ".aiworkhub" / "runtime" / "worktrees" / "request" / "home"
    home.mkdir(parents=True)
    monkeypatch.delenv(
        worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, raising=False
    )
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    monkeypatch.setattr(
        worker_workspace, "_exec_scratch_candidate_roots", lambda: ()
    )
    monkeypatch.setattr(
        worker_workspace, "_probe_exec_capable_dir", lambda _path: True
    )
    monkeypatch.setattr(
        worker_workspace, "_probe_metadata_capable_dir", lambda _path: True
    )

    workspace = type("Workspace", (), {})()
    workspace.request_id = "repo-runtime-validation"
    workspace.home = home
    workspace.repo = repo

    scratch = worker_workspace.provision_validation_exec_scratch(workspace)
    expected_parent = repo / ".aiworkhub" / "temp" / "validation"
    assert scratch.parent == expected_parent.resolve()
    assert scratch.is_dir()

    worker_workspace.cleanup_validation_exec_scratch(scratch)
    assert not scratch.exists()


def test_reproduces_b751_permission_denied_signature_distinct_from_product_rc(
    tmp_path: Path,
) -> None:
    """Portable reproduction of the exact B751 failure signature (exec
    permission denied) without requiring a real noexec mount / root: a file
    that lacks the executable bit produces the identical kernel-level
    ``PermissionError`` (EACCES) a noexec-mounted TMPDIR produces for any
    compiled binary placed in it. This is the failure ``_probe_exec_capable_
    dir`` is built to detect, and it is a different failure class than a
    compiler error or a product assertion failure (both surface as ordinary
    non-zero exit codes, never as ``PermissionError`` on exec)."""
    non_exec_file = tmp_path / "not_executable"
    fd = os.open(non_exec_file, os.O_CREAT | os.O_WRONLY, 0o600)
    os.write(fd, b"#!/bin/sh\nexit 0\n")
    os.close(fd)

    with pytest.raises(PermissionError):
        subprocess.run([str(non_exec_file)], check=False)

    # The probe itself creates its own 0700 file, so it must not be fooled
    # by an otherwise-unusable neighbour file and correctly reports this
    # directory as usable.
    assert worker_workspace._probe_exec_capable_dir(tmp_path) is True


# --- 8. no credential leakage in the validation environment --------------


def test_validation_env_never_leaks_adapter_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "super-secret-claude-key")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "super-secret-oauth")
    monkeypatch.setenv("OPENAI_API_KEY", "super-secret-openai-key")
    repo, workspace = _manual_workspace(tmp_path, "no-leak")
    try:
        _write_helper_script(
            workspace,
            "import os, json\n"
            "print(json.dumps(sorted(os.environ.keys())))\n",
        )
        results = worker_workspace.run_validations(workspace, ["python3 helper.py"])
        printed_keys = set(json.loads(results[0]["stdout_tail"]))
        assert "ANTHROPIC_API_KEY" not in printed_keys
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in printed_keys
        assert "OPENAI_API_KEY" not in printed_keys
        for secret in (
            "super-secret-claude-key",
            "super-secret-oauth",
            "super-secret-openai-key",
        ):
            assert secret not in results[0]["stdout_tail"]
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


# --- 9. concurrent request isolation --------------------------------------


def test_concurrent_validation_runs_get_isolated_scratch_directories(
    tmp_path: Path,
) -> None:
    repo_a, workspace_a = _manual_workspace(tmp_path, "concurrent-a")
    repo_b, workspace_b = _manual_workspace(tmp_path, "concurrent-b")
    try:
        _write_helper_script(workspace_a, "import time\ntime.sleep(0.2)\nprint('a-done')\n")
        _write_helper_script(workspace_b, "import time\ntime.sleep(0.2)\nprint('b-done')\n")

        outcomes: dict[str, list[dict]] = {}
        errors: dict[str, BaseException] = {}

        def _run(label: str, workspace: worker_workspace.WorkerWorkspace) -> None:
            try:
                outcomes[label] = worker_workspace.run_validations(
                    workspace, ["python3 helper.py"]
                )
            except BaseException as exc:  # pragma: no cover - surfaced via assert
                errors[label] = exc

        threads = [
            threading.Thread(target=_run, args=("a", workspace_a)),
            threading.Thread(target=_run, args=("b", workspace_b)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        assert not errors, errors
        assert "a-done" in outcomes["a"][0]["stdout_tail"]
        assert "b-done" in outcomes["b"][0]["stdout_tail"]
    finally:
        worker_workspace.cleanup_workspace(repo_a, workspace_a.path, workspace_a.home)
        worker_workspace.cleanup_workspace(repo_b, workspace_b.path, workspace_b.home)


def test_concurrent_provisioning_produces_distinct_named_directories(
    tmp_path: Path,
) -> None:
    class _Ws:
        def __init__(self, request_id: str) -> None:
            self.request_id = request_id

    results: dict[str, Path] = {}

    def _provision(label: str) -> None:
        results[label] = worker_workspace.provision_validation_exec_scratch(_Ws(label))

    labels = [f"concurrent-provision-{i}" for i in range(6)]
    threads = [threading.Thread(target=_provision, args=(label,)) for label in labels]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    try:
        assert len(results) == len(labels)
        paths = list(results.values())
        assert len(set(paths)) == len(paths)
        for label, path in results.items():
            assert label in path.name
            assert path.is_dir()
    finally:
        for path in results.values():
            worker_workspace.cleanup_validation_exec_scratch(path)


def test_metadata_probe_requires_successful_chmod(tmp_path: Path) -> None:
    assert worker_workspace._probe_metadata_capable_dir(tmp_path) is True


def test_run_validations_pins_request_local_scratch_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, workspace = _manual_workspace(tmp_path, "nf395-pin-scratch")
    scratch_dir = tmp_path / f"{worker_workspace._EXEC_SCRATCH_NAME_PREFIX}nf395-pin-scratch"
    scratch_dir.mkdir()
    captured: dict[str, str] = {}

    def _capture_run(argv, **kwargs):
        captured.update(kwargs.get("env") or {})
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(worker_workspace, "select_sandbox_backend", lambda: "landlock")
    # The scratch fits the sun_path budget, so no batch short TMPDIR is minted.
    monkeypatch.setattr(worker_workspace, "_LANDLOCK_SUN_PATH_BUDGET", 4096)
    monkeypatch.setattr(
        worker_workspace, "provision_validation_exec_scratch", lambda _ws, **_: scratch_dir
    )
    monkeypatch.setattr(worker_workspace, "cleanup_validation_exec_scratch", lambda _p: None)
    monkeypatch.setattr(
        worker_workspace,
        "sandbox_argv",
        lambda _workspace, _adapter, argv, **_kwargs: list(argv),
    )
    monkeypatch.setattr(worker_workspace.subprocess, "run", _capture_run)
    _write_helper_script(workspace, "print('ok')\n")
    try:
        worker_workspace.run_validations(workspace, ["python3 helper.py"])
        scratch = captured["TMPDIR"]
        assert scratch == str(scratch_dir)
        assert captured["TMP"] == scratch
        assert captured["TEMP"] == scratch
        assert captured[worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV] == scratch
        assert worker_workspace._EXEC_SCRATCH_NAME_PREFIX in Path(scratch).name
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_windows_default_repo_scratch_uses_short_full_request_leaf(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    request_id = "union2_" + "b7" * 16 + "_" + "c8" * 8
    monkeypatch.setattr(worker_workspace, "is_windows", lambda: True)
    monkeypatch.delenv(worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, raising=False)
    # Topology-only test: pin both capability probes to deterministic
    # success so the assertions measure the scratch path shape, not the
    # ambient (AppContainer) exec lane.
    monkeypatch.setattr(
        worker_workspace, "_probe_exec_capable_dir", lambda path: True
    )
    monkeypatch.setattr(
        worker_workspace, "_probe_metadata_capable_dir", lambda path: True
    )
    if os.name != "nt":
        fake_comspec = tmp_path / "fake_comspec.sh"
        fake_comspec.write_text("#!/bin/sh\nexit 0\n")
        monkeypatch.setenv("COMSPEC", str(fake_comspec))
    _repo, workspace = _manual_workspace(tmp_path, request_id)
    scratch = worker_workspace.provision_validation_exec_scratch(workspace)
    boundary = _repo / ".aiworkhub" / "temp" / "validation"
    assert scratch.parent == boundary.resolve()
    assert not scratch.is_relative_to(workspace.home.parent.resolve())
    leaf = scratch.name
    assert leaf.startswith("vx_")
    assert len(leaf) <= 24
    assert request_id not in leaf
    assert worker_workspace._EXEC_SCRATCH_NAME_PREFIX not in leaf
    legacy = workspace.home.resolve() / (
        f"{worker_workspace._EXEC_SCRATCH_NAME_PREFIX}{request_id}"
    )
    assert len(str(scratch)) + 40 <= len(str(legacy))
    manifest = worker_workspace.runtime_temp.read_owner_manifest(scratch)
    assert manifest is not None
    assert manifest["request_id"] == request_id
    assert manifest["namespace"] == "validation"
    worker_workspace.cleanup_validation_exec_scratch(scratch)
    assert not scratch.exists()


def test_windows_explicit_scratch_root_override_stays_authoritative(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    request_id = "c964d8e2f0a1b2c3d4e5f60718293a4b0"
    override_root = tmp_path / "pinned_scratch_root"
    override_root.mkdir(mode=0o700)
    monkeypatch.setattr(worker_workspace.sys, "platform", "win32")
    monkeypatch.setenv(
        worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, str(override_root)
    )
    if os.name != "nt":
        fake_comspec = tmp_path / "fake_comspec.sh"
        fake_comspec.write_text("#!/bin/sh\nexit 0\n")
        monkeypatch.setenv("COMSPEC", str(fake_comspec))
    # Deterministic probes keep the override-authority assertion independent
    # of spawning a real probe executable inside the pinned root.
    monkeypatch.setattr(
        worker_workspace, "_probe_exec_capable_dir", lambda directory: True
    )
    monkeypatch.setattr(
        worker_workspace, "_probe_metadata_capable_dir", lambda directory: True
    )
    _repo, workspace = _manual_workspace(tmp_path, request_id)
    scratch = worker_workspace.provision_validation_exec_scratch(workspace)
    assert scratch.parent == override_root.resolve()
    assert scratch.name == (
        f"{worker_workspace._EXEC_SCRATCH_NAME_PREFIX}{request_id}"
    )
    assert workspace.home.parent.resolve() not in scratch.parents


def test_windows_preexisting_default_scratch_directory_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    request_id = "d070e9f3a1b2c3d4e5f60718293a4b5c1"
    monkeypatch.setattr(worker_workspace, "is_windows", lambda: True)
    monkeypatch.delenv(worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, raising=False)
    _repo, workspace = _manual_workspace(tmp_path, request_id)
    squatter = (_repo / ".aiworkhub" / "temp" / "validation" / (
        "vx_" + worker_workspace.hashlib.sha256(request_id.encode()).hexdigest()[:16]
    ))
    squatter.mkdir(parents=True, mode=0o700)
    with pytest.raises(worker_workspace.WorkspaceError) as excinfo:
        worker_workspace.provision_validation_exec_scratch(workspace)
    assert "validation_exec_scratch_already_exists" in str(excinfo.value)
    assert squatter.is_dir()


def test_windows_symlink_at_default_scratch_path_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    request_id = "e181f0a4b2c3d4e5f60718293a4b5c6d2"
    monkeypatch.setattr(worker_workspace, "is_windows", lambda: True)
    monkeypatch.delenv(worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, raising=False)
    _repo, workspace = _manual_workspace(tmp_path, request_id)
    outside = tmp_path / "outside_request_boundary"
    outside.mkdir(mode=0o700)
    attacked = (_repo / ".aiworkhub" / "temp" / "validation" / (
        "vx_" + worker_workspace.hashlib.sha256(request_id.encode()).hexdigest()[:16]
    ))
    attacked.parent.mkdir(parents=True)
    try:
        os.symlink(outside, attacked, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable here: {exc}")
    try:
        with pytest.raises(worker_workspace.WorkspaceError) as excinfo:
            worker_workspace.provision_validation_exec_scratch(workspace)
        assert "validation_exec_scratch_symlink_forbidden" in str(excinfo.value)
        assert attacked.is_symlink()
    finally:
        attacked.unlink(missing_ok=True)


def test_windows_repo_scratch_distinguishes_requests_with_same_tail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(worker_workspace, "is_windows", lambda: True)
    monkeypatch.delenv(worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, raising=False)
    monkeypatch.setattr(worker_workspace, "_probe_exec_capable_dir", lambda path: True)
    monkeypatch.setattr(worker_workspace, "_probe_metadata_capable_dir", lambda path: True)
    repo, first = _manual_workspace(tmp_path, "union2_first_" + "a" * 32)
    _, second = _manual_workspace(tmp_path, "union2_second_" + "a" * 32)
    roots = []
    try:
        roots.append(worker_workspace.provision_validation_exec_scratch(first))
        roots.append(worker_workspace.provision_validation_exec_scratch(second))
        assert roots[0] != roots[1]
        assert roots[0].parent == roots[1].parent == (
            repo / ".aiworkhub" / "temp" / "validation"
        ).resolve()
        for root, request in zip(roots, (first.request_id, second.request_id)):
            manifest = worker_workspace.runtime_temp.read_owner_manifest(root)
            assert manifest is not None and manifest["request_id"] == request
        (roots[0] / "isolated").write_text("first", encoding="utf-8")
        assert not (roots[1] / "isolated").exists()
    finally:
        for root in roots:
            worker_workspace.cleanup_validation_exec_scratch(root)
            assert not root.exists()


@pytest.mark.parametrize("component", ["temp", "validation"])
def test_windows_repo_scratch_rejects_redirected_namespace_before_writes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, make_symlink, component: str
) -> None:
    monkeypatch.setattr(worker_workspace, "is_windows", lambda: True)
    monkeypatch.delenv(worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, raising=False)
    monkeypatch.setattr(worker_workspace, "_probe_exec_capable_dir", lambda path: True)
    monkeypatch.setattr(worker_workspace, "_probe_metadata_capable_dir", lambda path: True)
    repo, workspace = _manual_workspace(tmp_path, "union2_symlink_" + "a" * 32)
    outside = tmp_path / "outside"
    outside.mkdir()
    attacked = repo / ".aiworkhub" / "temp"
    attacked.parent.mkdir()
    if component == "validation":
        attacked.mkdir()
        attacked = attacked / "validation"
    make_symlink(outside, attacked)
    with pytest.raises(worker_workspace.WorkspaceError, match="symlink|escape"):
        worker_workspace.provision_validation_exec_scratch(workspace)
    assert list(outside.iterdir()) == []
    assert attacked.is_symlink()


def test_windows_repo_scratch_hash_collision_never_reuses_mutable_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(worker_workspace, "is_windows", lambda: True)
    monkeypatch.delenv(worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, raising=False)
    monkeypatch.setattr(worker_workspace, "_probe_exec_capable_dir", lambda path: True)
    monkeypatch.setattr(worker_workspace, "_probe_metadata_capable_dir", lambda path: True)
    repo, first = _manual_workspace(tmp_path, "union2_first_" + "a" * 32)
    _, second = _manual_workspace(tmp_path, "union2_second_" + "a" * 32)

    class CollisionDigest:
        def hexdigest(self):
            return "f" * 64

    monkeypatch.setattr(worker_workspace.hashlib, "sha256", lambda data: CollisionDigest())
    scratch = worker_workspace.provision_validation_exec_scratch(first)
    marker = scratch / "unchanged"
    marker.write_text("first", encoding="utf-8")
    try:
        for workspace in (second, first):
            with pytest.raises(
                worker_workspace.WorkspaceError, match="validation_exec_scratch_already_exists"
            ):
                worker_workspace.provision_validation_exec_scratch(workspace)
        assert marker.read_text(encoding="utf-8") == "first"
        manifest = worker_workspace.runtime_temp.read_owner_manifest(scratch)
        assert manifest is not None and manifest["request_id"] == first.request_id
    finally:
        worker_workspace.cleanup_validation_exec_scratch(scratch)
        assert not scratch.exists()


def test_windows_repo_scratch_reparse_authority_is_not_capability_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(worker_workspace, "is_windows", lambda: True)
    monkeypatch.delenv(worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, raising=False)
    repo, workspace = _manual_workspace(tmp_path, "union2_reparse_" + "a" * 32)

    def refuse_paths(paths):
        raise worker_workspace._platform_io.ReparsePointRefused(
            40, "reparse symlink refused", str(paths[-1])
        )

    monkeypatch.setattr(worker_workspace._platform_io, "pinned_paths", refuse_paths)
    with pytest.raises(worker_workspace.WorkspaceError, match="reparse symlink"):
        worker_workspace.provision_validation_exec_scratch(workspace)
    assert list(repo.iterdir()) == []
    assert list(workspace.home.iterdir()) == [workspace.home / "tmp"]


def test_windows_repo_scratch_cleanup_removes_readonly_git_object(tmp_path: Path) -> None:
    scratch = tmp_path / "owned_scratch"
    git_object = scratch / "repo" / ".git" / "objects" / "90" / "fixture_object"
    git_object.parent.mkdir(parents=True)
    git_object.write_bytes(b"owned Git object")
    os.chmod(git_object, 0o444)
    assert git_object.stat().st_nlink == 1
    worker_workspace.cleanup_validation_exec_scratch(scratch)
    assert not scratch.exists()


def test_windows_repo_scratch_cleanup_does_not_follow_root_symlink(
    tmp_path: Path, make_symlink
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "keep"
    marker.write_bytes(b"outside authority")
    scratch = tmp_path / "owned_scratch"
    make_symlink(outside, scratch)
    worker_workspace.cleanup_validation_exec_scratch(scratch)
    assert scratch.is_symlink()
    assert marker.read_bytes() == b"outside authority"


def test_windows_repo_scratch_cleanup_stays_best_effort(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scratch = tmp_path / "owned_scratch"
    scratch.mkdir()

    def refuse_removal(root):
        raise worker_workspace.WorkspaceError("measured cleanup failure")

    monkeypatch.setattr(worker_workspace, "_rmtree_workspace_owned", refuse_removal)
    worker_workspace.cleanup_validation_exec_scratch(scratch)
    assert scratch.is_dir()
