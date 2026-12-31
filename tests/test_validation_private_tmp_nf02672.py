"""NF-2026-02672: Linux validation lanes write temp files only to a private dir.

Measured on a hosted project: a validation command using the default temp dir
(Python tempfile, pytest basetemp, node os.tmpdir) failed only in the Landlock
lane with EACCES on ``/tmp/...``. Every lane now exports TMPDIR/TMP/TEMP at a
private per-run dir inside the repository's ``.aiworkhub`` state, Landlock
never grants ``/tmp``, and a failed row denied a write on ``/tmp`` carries the
``validation_tmp_unwritable`` hint. Pure unit tests: they run on any OS.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import runtime_adapters, runtime_temp, worker_workspace  # noqa: E402
from aiworkhub import validation_private_tmp as private_tmp  # noqa: E402

_TMP_KEYS = ("TMPDIR", "TMP", "TEMP")
_HOST_TMP_VALUES = {"/tmp", "/var/tmp", tempfile.gettempdir()}


class _Stop(Exception):
    pass


def _workspace(tmp_path: Path, request_id: str = "nf02672-run") -> worker_workspace.WorkerWorkspace:
    root = tmp_path / "ws"
    workspace = worker_workspace.WorkerWorkspace(
        request_id=request_id,
        repo=root / "repo",
        path=root / "worktree",
        home=root / "home",
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    for path in (workspace.repo, workspace.path, workspace.home):
        path.mkdir(parents=True)
    return workspace


def _assert_private(value: str, authority: Path) -> None:
    assert value not in _HOST_TMP_VALUES
    Path(value).resolve().relative_to(authority.resolve())  # raises when outside


def _patch_run_validations(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
) -> list[dict[str, Any]]:
    """Run ``run_validations`` for real up to the child launch, which is faked."""
    seen: list[dict[str, Any]] = []
    for name in (
        worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV,
        runtime_temp.TEMP_ROOT_ENV,
        worker_workspace.VALIDATION_SHORT_TMP_ROOT_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    # The exec/metadata probes compile and chmod; the scratch itself is real.
    monkeypatch.setattr(worker_workspace, "_probe_exec_capable_dir", lambda _d: True)
    monkeypatch.setattr(worker_workspace, "_probe_metadata_capable_dir", lambda _d: True)
    # Short enough that no batch short TMPDIR is minted (NF-01775 covers that).
    monkeypatch.setattr(worker_workspace, "_LANDLOCK_SUN_PATH_BUDGET", 1 << 16)
    monkeypatch.setattr(worker_workspace, "sanitized_env", lambda *_a, **_k: {})
    monkeypatch.setattr(
        worker_workspace, "python_candidate_authority", lambda _ws: {"digest": "", "sources": []}
    )
    monkeypatch.setattr(
        worker_workspace,
        "_normalize_validation_interpreter_argv",
        lambda _ws, tokens, **_k: (tokens, None),
    )
    monkeypatch.setattr(
        worker_workspace,
        "_normalize_trusted_validation_executable_argv_with_authority",
        lambda tokens, _repo: (tokens, (), None),
    )
    monkeypatch.setattr(worker_workspace, "_validation_needs_semlock_dev_shm", lambda *_a: False)
    monkeypatch.setattr(
        worker_workspace, "sandbox_argv", lambda _ws, _adapter, argv, **_kw: list(argv)
    )

    def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs["env"]
        seen.append(
            {
                **{name: env[name] for name in _TMP_KEYS},
                "is_dir": Path(env["TMPDIR"]).is_dir(),
            }
        )
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    monkeypatch.setattr(worker_workspace.subprocess, "run", _run)
    return seen


# --- vocabulary --------------------------------------------------------------


def test_tmp_env_vocabulary_is_the_runtime_adapters_one() -> None:
    assert private_tmp.TMP_ENV_KEYS == runtime_adapters.WORKER_TEMP_ENV_VARS
    assert private_tmp.WORKER_TEMP_TMP_SUBDIR == runtime_temp.TMP_SUBDIR
    assert worker_workspace._private_tmp is private_tmp


def test_tmp_env_refuses_a_host_temp_root_by_equality_only(tmp_path: Path) -> None:
    for root in ("/tmp", "/tmp/", "/var/tmp"):
        with pytest.raises(private_tmp.PrivateTmpRefused, match="host_temp_refused"):
            private_tmp.tmp_env(root)
    with pytest.raises(private_tmp.PrivateTmpRefused, match="empty"):
        private_tmp.tmp_env("")
    # A private dir merely beneath a temp root (pytest's tmp_path) is fine.
    assert private_tmp.tmp_env(tmp_path) == {key: str(tmp_path) for key in _TMP_KEYS}


def test_worker_temp_environment_uses_the_one_builder(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    env = worker_workspace.worker_temp_environment(repo, "nf02672-wt", provision=False)
    assert set(env) == set(_TMP_KEYS) and len(set(env.values())) == 1
    _assert_private(env["TMPDIR"], repo / ".aiworkhub")


# --- (a) reproduction: accept-time and no-exec-scratch envs -------------------


def test_accept_time_validation_env_is_a_private_dir_in_the_repo_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Accept-time combined-tree validation, worker-time rows and replays all
    # enter ``run_validations``; the Linux lane is Landlock.
    workspace = _workspace(tmp_path, "nf02672-accept")
    seen = _patch_run_validations(monkeypatch)

    rows = worker_workspace.run_validations(
        workspace, ["tool-a --go", "tool-b --go"], backend="landlock"
    )

    assert [row["returncode"] for row in rows] == [0, 0]
    assert len(seen) == 2
    for env in seen:
        assert env["TMPDIR"] == env["TMP"] == env["TEMP"]
        assert env["is_dir"] is True
        _assert_private(env["TMPDIR"], workspace.repo / ".aiworkhub")
        _assert_private(env["TMPDIR"], runtime_temp.temp_root(workspace.repo))
    # One private dir per run, removed when the run ends.
    assert seen[0]["TMPDIR"] == seen[1]["TMPDIR"]
    assert not Path(seen[0]["TMPDIR"]).exists()


def test_each_run_provisions_and_removes_its_own_private_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = _workspace(tmp_path, "nf02672-twice")
    seen = _patch_run_validations(monkeypatch)
    for _run in range(2):
        worker_workspace.run_validations(workspace, ["tool --go"], backend="landlock")
        assert seen[-1]["is_dir"] is True  # existed while the command ran
        assert not Path(seen[-1]["TMPDIR"]).exists()  # removed when the run ended
    assert len(seen) == 2


def _landlock_child(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    argv_tail: list[str],
    inherited: str | None,
) -> list[dict[str, Any]]:
    """Run ``_landlock_exec`` past the ruleset, stopping before any exec."""
    applied: list[dict[str, Any]] = []
    for name in _TMP_KEYS:
        # Set first, even to delete: monkeypatch records no undo for a name that is already
        # unset, and the child's own export would then outlive this test.
        monkeypatch.setenv(name, inherited or "")
        if inherited is None:
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)  # the child chdirs into the worktree; restored after

    def _apply(*args: Any, **kwargs: Any) -> None:
        applied.append({"args": args, **kwargs})

    def _stop(*_a: Any, **_k: Any) -> None:
        raise _Stop

    monkeypatch.setattr(worker_workspace, "_apply_landlock", _apply)
    monkeypatch.setattr(worker_workspace, "_metadata_broker_root", _stop)
    with pytest.raises(_Stop):
        worker_workspace._landlock_exec(["--landlock-exec", *argv_tail, "--", "tool"])
    return applied


def test_no_exec_scratch_lane_exports_the_worker_temp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = _workspace(tmp_path)
    worker_temp = workspace.repo / ".aiworkhub" / "temp" / "worker" / workspace.request_id
    (worker_temp / "tmp").mkdir(parents=True)

    applied = _landlock_child(
        monkeypatch,
        tmp_path,
        [
            "--workspace", str(workspace.path),
            "--home", str(workspace.home),
            "--worker-temp", str(worker_temp),
        ],
        inherited="/tmp",
    )

    assert applied and applied[0]["worker_temp"] == worker_temp.resolve()
    expected = str(worker_temp.resolve() / "tmp")
    for name in _TMP_KEYS:
        assert os.environ[name] == expected
        _assert_private(os.environ[name], workspace.repo / ".aiworkhub")


def test_no_exec_scratch_lane_without_worker_temp_uses_a_private_home_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = _workspace(tmp_path)

    tail = ["--workspace", str(workspace.path), "--home", str(workspace.home)]
    exported: list[str] = []
    for _run in range(2):
        _landlock_child(monkeypatch, tmp_path, tail, inherited=None)
        values = {os.environ[name] for name in _TMP_KEYS}
        assert len(values) == 1
        exported.append(values.pop())

    # A fresh private dir per run, beneath the (granted, request-scoped) HOME.
    assert exported[0] != exported[1]
    for value in exported:
        created = Path(value)
        assert created.parent == workspace.home.resolve()
        assert created.name.startswith(private_tmp.HOME_PRIVATE_TMP_PREFIX)
        assert created.is_dir() and not created.is_symlink()


def test_validation_lane_keeps_its_granted_tmpdir_and_replaces_a_host_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = _workspace(tmp_path)
    scratch = workspace.repo / ".aiworkhub" / "temp" / "validation" / "vx_scratch"
    (scratch / "nested").mkdir(parents=True)
    tail = [
        "--workspace", str(workspace.path),
        "--home", str(workspace.home),
        "--exec-scratch", str(scratch),
    ]

    nested = str(scratch / "nested")
    _landlock_child(monkeypatch, tmp_path, tail, inherited=nested)
    assert [os.environ[name] for name in _TMP_KEYS] == [nested] * 3

    _landlock_child(monkeypatch, tmp_path, tail, inherited="/tmp")
    assert [os.environ[name] for name in _TMP_KEYS] == [str(scratch.resolve())] * 3


def test_landlock_private_tmp_never_keeps_a_missing_or_ungranted_dir(tmp_path: Path) -> None:
    home = tmp_path / "home"
    scratch = tmp_path / "scratch"
    outside = tmp_path / "outside"
    for path in (home, scratch, outside):
        path.mkdir()
    pick = private_tmp.landlock_private_tmp
    granted_env = {name: str(scratch) for name in _TMP_KEYS}
    assert pick(granted_env, home=home, exec_scratch=scratch) is None
    missing_env = {name: str(scratch / "gone") for name in _TMP_KEYS}
    assert pick(missing_env, home=home, exec_scratch=scratch) == scratch
    outside_env = {name: str(outside) for name in _TMP_KEYS}
    assert pick(outside_env, home=home, exec_scratch=scratch) == scratch
    partial_env = {**granted_env, "TEMP": "/tmp"}
    assert pick(partial_env, home=home, exec_scratch=scratch) == scratch


def test_export_landlock_private_tmp_exports_or_keeps(tmp_path: Path) -> None:
    home = tmp_path / "home"
    scratch = tmp_path / "scratch"
    for path in (home, scratch):
        path.mkdir()
    environ = {name: "/tmp" for name in _TMP_KEYS}
    exported = private_tmp.export_landlock_private_tmp(
        environ, home=home, exec_scratch=scratch
    )
    assert exported == scratch
    assert environ == {name: str(scratch) for name in _TMP_KEYS}
    # Already a usable granted dir: kept, nothing re-exported.
    assert private_tmp.export_landlock_private_tmp(environ, home=home, exec_scratch=scratch) is None
    assert environ == {name: str(scratch) for name in _TMP_KEYS}
    # A symlinked candidate is refused unchanged (the child maps it to WorkspaceError).
    if hasattr(os, "symlink"):
        link = tmp_path / "link"
        try:
            link.symlink_to(scratch, target_is_directory=True)
        except OSError:
            return  # no symlink privilege on this host
        with pytest.raises(private_tmp.PrivateTmpRefused, match="not_directory"):
            private_tmp.export_landlock_private_tmp(
                {name: "/tmp" for name in _TMP_KEYS}, home=home, short_tmp=link
            )


def test_landlock_child_maps_a_refused_private_tmp_to_workspace_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = _workspace(tmp_path)
    calls: list[dict[str, Any]] = []

    def _refuse(environ: Any, **kwargs: Any) -> None:
        calls.append(kwargs)
        raise private_tmp.PrivateTmpRefused("validation_private_tmp_not_directory:x")

    # The real export helper runs; only its candidate lookup refuses.
    monkeypatch.setattr(private_tmp, "landlock_private_tmp", _refuse)
    monkeypatch.setattr(worker_workspace, "_apply_landlock", lambda *_a, **_k: None)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(worker_workspace.WorkspaceError, match="landlock_private_tmp_unusable"):
        worker_workspace._landlock_exec(
            ["--landlock-exec", "--workspace", str(workspace.path),
             "--home", str(workspace.home), "--", "tool"]
        )
    assert calls and calls[0]["home"] == workspace.home.resolve()
    # Without ``error`` the same refusal propagates unchanged.
    with pytest.raises(private_tmp.PrivateTmpRefused, match="not_directory"):
        private_tmp.export_landlock_private_tmp({}, home=workspace.home)


# --- (b) Landlock never grants /tmp -------------------------------------------


def test_landlock_rules_never_include_a_host_temp_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = _workspace(tmp_path)
    scratch = tmp_path / "scratch"
    worker_temp = tmp_path / "worker-temp"
    short_tmp = tmp_path / "short"
    for path in (scratch, worker_temp, short_tmp):
        path.mkdir()
    ruleset_fd = os.open(os.devnull, os.O_RDONLY)  # closed by _apply_landlock
    granted: list[Path] = []

    class _Libc:
        def syscall(self, number: int, *_args: Any) -> int:
            return ruleset_fd if number == worker_workspace._LANDLOCK_CREATE_RULESET else 0

        def prctl(self, *_args: Any) -> int:
            return 0

    monkeypatch.setattr(worker_workspace, "landlock_abi_version", lambda: 3)
    monkeypatch.setattr(worker_workspace.ctypes, "CDLL", lambda *_a, **_k: _Libc())
    monkeypatch.setattr(
        worker_workspace,
        "_landlock_add_path_rule",
        lambda _libc, _fd, path, _rights: granted.append(Path(path)),
    )

    worker_workspace._apply_landlock(
        workspace.path,
        workspace.home,
        (),
        scratch,
        worker_temp=worker_temp,
        short_tmp=short_tmp,
    )

    host_roots = {Path(value).resolve() for value in _HOST_TMP_VALUES}
    assert granted
    assert not any(path.resolve() in host_roots for path in granted)
    devices = {path for path in granted if str(path).startswith("/dev/")}
    assert set(granted) - devices == {
        workspace.home.resolve(), scratch.resolve(), worker_temp.resolve(), short_tmp
    }


def test_sandbox_argv_landlock_grants_no_host_temp_root(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    argv = worker_workspace.sandbox_argv(
        workspace, "validation", ["tool"], backend="landlock", validation_exec_scratch=scratch
    )
    head = argv[: argv.index("--")]
    for flag in ("--exec-scratch", "--worker-temp", "--short-tmp"):
        if flag in head:
            assert head[head.index(flag) + 1] not in _HOST_TMP_VALUES


# --- (c) the validation_tmp_unwritable hint -----------------------------------


@pytest.mark.parametrize(
    "output",
    [
        "PermissionError: [Errno 13] Permission denied: '/tmp/tmpk2l9x'",
        "Error: EACCES: permission denied, mkdtemp '/tmp/jest-XXXXXX'",
        "OSError: [Errno 30] Read-only file system: '/tmp/pytest-of-u'",
        "touch: cannot touch '/tmp/marker': Operation not permitted",
        "Error: EROFS: read-only file system, open '/tmp'",
    ],
)
def test_hint_detects_a_denied_write_on_tmp(output: str) -> None:
    assert private_tmp.tmp_unwritable_detected("", f"line one\n{output}\nline three")


@pytest.mark.parametrize(
    "output",
    [
        "AssertionError: assert 1 == 2",
        "PermissionError: [Errno 13] Permission denied: '/home/u/tmp/x'",
        "PermissionError: [Errno 13] Permission denied: './tmp/x'",
        "wrote /tmp/x fine\nunrelated: Permission denied: '/srv/data'",
        "",
    ],
)
def test_hint_absent_for_an_unrelated_failure(output: str) -> None:
    assert not private_tmp.tmp_unwritable_detected(output)


def test_failure_receipt_carries_the_hint_outside_its_identity() -> None:
    base = {
        "executed_argv": ["pytest", "-q"],
        "returncode": 1,
        "timed_out": False,
        "stderr_tail": "",
    }
    plain = worker_workspace._validation_failure_receipt(
        {**base, "stdout_tail": "E   AssertionError: assert 1 == 2"}
    )
    assert plain is not None and "failure_hints" not in plain

    # pytest prints the traceback to stdout while stderr carries other noise.
    denied = worker_workspace._validation_failure_receipt(
        {
            **base,
            "stderr_tail": "warning: something",
            "stdout_tail": "E   PermissionError: [Errno 13] Permission denied: '/tmp/x'",
        }
    )
    assert denied is not None
    assert [hint["id"] for hint in denied["failure_hints"]] == ["validation_tmp_unwritable"]
    assert "TMPDIR" in denied["failure_hints"][0]["message"]
    identity_keys = {"failure_class", "argv", "returncode", "timed_out", "diagnostic_sha256"}
    assert "failure_hints" not in identity_keys
    assert set(plain) == set(denied) - {"failure_hints"}


def test_failed_row_gets_the_hint_through_run_validations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = _workspace(tmp_path, "nf02672-hint")
    _patch_run_validations(
        monkeypatch,
        returncode=1,
        stderr="PermissionError: [Errno 13] Permission denied: '/tmp/hard-coded'\n",
    )
    with pytest.raises(worker_workspace.ValidationRunError) as raised:
        worker_workspace.run_validations(workspace, ["tool --go"], backend="landlock")
    receipt = raised.value.results[0]["failure_receipt"]
    assert receipt["failure_hints"][0]["id"] == private_tmp.VALIDATION_TMP_UNWRITABLE_HINT


# --- (d) real POSIX checks ----------------------------------------------------


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits")
def test_private_dir_is_0700_and_refuses_a_symlink(tmp_path: Path) -> None:
    created = private_tmp.ensure_private_dir(tmp_path / "p")
    assert created.stat().st_mode & 0o777 == 0o700
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(private_tmp.PrivateTmpRefused, match="not_directory"):
        private_tmp.ensure_private_dir(link)


def test_bare_script_landlock_wrapper_wires_the_private_tmp_export() -> None:
    """``--landlock-exec`` runs worker_workspace.py by file location with no
    package and no sibling on sys.path: the export must still be wired there."""
    import importlib.util

    ws_py = Path(worker_workspace.__file__).resolve()
    saved = {k: v for k, v in sys.modules.items() if k == "aiworkhub" or k.startswith("aiworkhub.")}
    spec = importlib.util.spec_from_file_location("_direct_ww_nf02672", ws_py)
    assert spec is not None and spec.loader is not None
    direct = importlib.util.module_from_spec(spec)
    sys.modules["_direct_ww_nf02672"] = direct
    try:
        spec.loader.exec_module(direct)
        assert direct._private_tmp is not None
        assert Path(direct._private_tmp.__file__).resolve() == ws_py.parent / "validation_private_tmp.py"
    finally:
        sys.modules.pop("_direct_ww_nf02672", None)
        for name in [k for k in sys.modules if (k == "aiworkhub" or k.startswith("aiworkhub.")) and k not in saved]:
            sys.modules.pop(name)
        sys.modules.update(saved)
