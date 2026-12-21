"""NF-2026-02930: native-build rows the AppContainer refuses run on the restricted-token rung.

Everything except the last test is hermetic and makes no Win32 call: the grant
plan is pure, and the launch is driven through a fake ACL boundary, a fake
``prepare_slot_root`` and a fake launcher.  The last test is the live canary: it
builds and runs ``hello.c`` with an operator-registered clang under the user
profile and skips, by name, off Windows or when no such toolchain is registered.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import aiworkhub.windows_appcontainer as wac
import aiworkhub.windows_restricted_token as wrt
from aiworkhub.windows_appcontainer import (
    AppContainerError,
    AppContainerLifecycleState,
    AppContainerReason,
)
from aiworkhub.windows_restricted_token import (
    NativeBuildFallbackLaunch,
    NativeBuildGrant,
    RestrictedTokenUnsupported,
    launch_native_build_fallback,
    native_build_fallback_reason,
    native_build_grant_plan,
    restricted_token_validation_launch,
    sandbox_rung_fields,
)

FALLBACK = {
    AppContainerReason.NINJA_NAMED_PIPE_APPCONTAINER,
    AppContainerReason.LLVM_LONG_PATH_APPCONTAINER,
}
LOW_SID = "S-1-16-4096"
MEDIUM_SID = "S-1-16-8192"
SLOT_RELATIVE = (".aiworkhub", "runtime", "sandboxes", "slots")


def _never_omitted(_path: str) -> bool:
    return False


def _key(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def _inside(path: str | Path, root: str | Path) -> bool:
    key, root_key = _key(path), _key(root)
    return key == root_key or key.startswith(root_key.rstrip("\\/") + os.sep)


@pytest.fixture()
def layout(tmp_path: Path) -> SimpleNamespace:
    """A repository with a candidate worktree, and a user profile holding toolchains."""

    repo = tmp_path / "repo"
    worktree = repo / ".aiworkhub" / "runtime" / "worktrees" / "req-1" / "worktree"
    worktree.mkdir(parents=True)
    profile = tmp_path / "profile"
    local = profile / "AppData" / "Local"
    llvm = local / "llvm-mingw"
    (llvm / "bin").mkdir(parents=True)
    unregistered = local / "other-tools"
    unregistered.mkdir(parents=True)
    outside = tmp_path / "opt" / "llvm"
    outside.mkdir(parents=True)
    return SimpleNamespace(
        tmp=tmp_path, repo=repo, worktree=worktree, profile=profile, local=local,
        llvm=llvm, unregistered=unregistered, outside=outside,
    )


# --------------------------------------------------------------------------- #
# the fallback decision
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("reason", sorted(FALLBACK, key=lambda r: r.value))
def test_exactly_the_two_native_build_refusals_select_the_fallback(reason):
    assert native_build_fallback_reason(AppContainerError(reason, detail="x")) == reason.value


@pytest.mark.parametrize(
    "reason", [r for r in AppContainerReason if r not in FALLBACK], ids=lambda r: r.value
)
def test_every_other_appcontainer_refusal_never_selects_it(reason):
    assert native_build_fallback_reason(AppContainerError(reason)) is None


def test_a_non_appcontainer_error_never_selects_it():
    assert native_build_fallback_reason(OSError("llvm_long_path_appcontainer")) is None
    assert native_build_fallback_reason(RuntimeError("ninja_named_pipe_appcontainer")) is None


@pytest.mark.parametrize(
    "reason", [r for r in AppContainerReason if r not in FALLBACK], ids=lambda r: r.value
)
def test_any_other_refusal_still_raises_the_unchanged_launch_failure(reason, monkeypatch):
    def _never(**_kwargs: Any) -> Any:
        raise AssertionError("the restricted-token rung must not run")

    monkeypatch.setattr(wrt, "launch_native_build_fallback", _never)
    exc = AppContainerError(reason, detail="refused")
    with pytest.raises(OSError) as raised:
        restricted_token_validation_launch(
            exc, ["clang"], workspace=SimpleNamespace(repo="r", path="w"), repo_id="id",
            cwd="w", env={}, stdout_handle=1, stderr_handle=2,
            toolchain_directories=lambda: (),
        )
    assert str(raised.value) == f"windows_appcontainer_validation_launch_failed:{exc}"
    assert raised.value.__cause__ is exc


def test_a_native_build_refusal_reruns_the_same_argv_on_the_fallback(layout, monkeypatch):
    seen: dict[str, Any] = {}

    def _fallback(**kwargs: Any) -> str:
        seen.update(kwargs)
        return "launched"

    monkeypatch.setattr(wrt, "launch_native_build_fallback", _fallback)
    workspace = SimpleNamespace(repo=layout.repo, path=layout.worktree, request_id="req-1")
    exc = AppContainerError(AppContainerReason.LLVM_LONG_PATH_APPCONTAINER, detail="d")
    result = restricted_token_validation_launch(
        exc, ["cmake", "--build", "build"], workspace=workspace, repo_id="repo-id",
        cwd=layout.worktree, env={"PATH": "p"}, stdout_handle=7, stderr_handle=8,
        toolchain_directories=lambda: [str(layout.llvm)],
    )
    assert result == "launched"
    assert seen["trigger"] == "llvm_long_path_appcontainer"
    assert list(seen["argv"]) == ["cmake", "--build", "build"]
    assert seen["writable"] == [str(layout.worktree)]
    assert seen["toolchain_roots"] == [str(layout.llvm)]
    assert seen["repo_root"] == str(layout.repo)
    assert seen["slot_id"] == "req-1"
    assert (seen["stdout_handle"], seen["stderr_handle"]) == (7, 8)


def test_a_failing_fallback_fails_closed_with_the_rung_and_trigger_named(monkeypatch):
    def _refuse(**_kwargs: Any) -> Any:
        raise RestrictedTokenUnsupported("native_build_writable_outside_repo", "w")

    monkeypatch.setattr(wrt, "launch_native_build_fallback", _refuse)
    exc = AppContainerError(AppContainerReason.NINJA_NAMED_PIPE_APPCONTAINER)
    with pytest.raises(OSError) as raised:
        restricted_token_validation_launch(
            exc, ["ninja"], workspace=SimpleNamespace(repo="r", path="w"), repo_id="id",
            cwd="w", env={}, stdout_handle=1, stderr_handle=2,
            toolchain_directories=lambda: (),
        )
    assert str(raised.value).startswith(
        "windows_restricted_token_validation_launch_failed:ninja_named_pipe_appcontainer:"
        "native_build_writable_outside_repo"
    )


def test_the_validation_lane_routes_its_launch_refusal_through_the_fallback():
    """The except AppContainerError of the launch hands the error to the rung helper."""

    import aiworkhub.worker_workspace as ww

    tree = ast.parse(Path(ww.__file__).read_text(encoding="utf-8"))
    function = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_run_appcontainer_validation"
    )
    handlers = [
        handler for node in ast.walk(function) if isinstance(node, ast.Try)
        for handler in node.handlers
        if any(
            isinstance(inner, ast.Call) and getattr(inner.func, "id", "") == "launch_appcontainer"
            for statement in node.body for inner in ast.walk(statement)
        )
    ]
    assert len(handlers) == 1
    calls = {
        getattr(inner.func, "id", "") for inner in ast.walk(handlers[0])
        if isinstance(inner, ast.Call)
    }
    assert "restricted_token_validation_launch" in calls
    source = ast.unparse(function)
    assert "sandbox_rung_fields(launch)" in source


# --------------------------------------------------------------------------- #
# the grant set
# --------------------------------------------------------------------------- #


def test_registered_profile_roots_get_read_execute_and_ancestors_list_only(layout):
    plan = native_build_grant_plan(
        writable=[str(layout.worktree)],
        toolchain_roots=[str(layout.llvm), str(layout.outside)],
        repo_root=str(layout.repo), profile=str(layout.profile), omits=_never_omitted,
    )
    assert [(_key(g.path), g.access, g.inheritable) for g in plan] == [
        (_key(layout.worktree), "modify", True),
        (_key(layout.llvm), "read_execute", True),
        (_key(layout.local), "list", False),
        (_key(layout.local.parent), "list", False),
        (_key(layout.profile), "list", False),
    ]


def test_the_grant_set_never_leaves_the_profile_or_the_repository(layout):
    plan = native_build_grant_plan(
        writable=[str(layout.worktree)],
        toolchain_roots=[str(layout.llvm), str(layout.outside)],
        repo_root=str(layout.repo), profile=str(layout.profile), omits=_never_omitted,
    )
    for grant in plan:
        assert os.path.dirname(grant.path) != grant.path  # never a volume root
        assert _inside(grant.path, layout.profile) or _inside(grant.path, layout.repo)
        assert not _key(grant.path) == _key(layout.repo)
        assert not _key(grant.path) == _key(layout.tmp)
    writes = [grant for grant in plan if grant.access == "modify"]
    assert [_key(grant.path) for grant in writes] == [_key(layout.worktree)]
    # The one root outside the profile is world-readable already: no ACE at all.
    assert all(not _inside(grant.path, layout.outside) for grant in plan)


def test_unregistered_profile_paths_get_nothing(layout):
    plan = native_build_grant_plan(
        writable=[str(layout.worktree)], toolchain_roots=[str(layout.llvm)],
        repo_root=str(layout.repo), profile=str(layout.profile), omits=_never_omitted,
    )
    assert all(not _inside(grant.path, layout.unregistered) for grant in plan)
    read = {_key(g.path) for g in plan if g.access in {"read_execute", "modify"}}
    assert _key(layout.local) not in read and _key(layout.profile) not in read


def test_no_registered_root_means_no_profile_ace(layout):
    plan = native_build_grant_plan(
        writable=[str(layout.worktree)], toolchain_roots=[],
        repo_root=str(layout.repo), profile=str(layout.profile), omits=_never_omitted,
    )
    assert [(g.access, _key(g.path)) for g in plan] == [("modify", _key(layout.worktree))]


def test_a_writable_path_outside_the_repository_is_refused(layout):
    with pytest.raises(RestrictedTokenUnsupported) as raised:
        native_build_grant_plan(
            writable=[str(layout.unregistered)], toolchain_roots=[],
            repo_root=str(layout.repo), profile=str(layout.profile), omits=_never_omitted,
        )
    assert raised.value.reason == "native_build_writable_outside_repo"


def test_a_toolchain_root_overlapping_the_writable_tree_is_refused(layout):
    with pytest.raises(RestrictedTokenUnsupported) as raised:
        native_build_grant_plan(
            writable=[str(layout.worktree)], toolchain_roots=[str(layout.worktree.parent)],
            repo_root=str(layout.repo), profile=str(layout.profile), omits=_never_omitted,
        )
    assert raised.value.reason == "native_build_toolchain_root_overlaps_writable"


def test_a_protected_ancestor_is_refused_before_anything_is_planned(layout):
    with pytest.raises(RestrictedTokenUnsupported) as raised:
        native_build_grant_plan(
            writable=[str(layout.worktree)], toolchain_roots=[str(layout.llvm)],
            repo_root=str(layout.repo), profile=str(layout.profile),
            omits=lambda path: _key(path) == _key(layout.local),
        )
    assert raised.value.reason == "native_build_grant_protected_path"


def test_a_profile_at_a_volume_root_never_plans_an_ace_on_that_root(layout):
    anchor = Path(layout.tmp.anchor)
    with pytest.raises(RestrictedTokenUnsupported) as raised:
        native_build_grant_plan(
            writable=[str(layout.worktree)], toolchain_roots=[str(layout.llvm)],
            repo_root=str(layout.repo), profile=str(anchor), omits=_never_omitted,
        )
    assert raised.value.reason == "native_build_grant_protected_path"


def test_the_default_protected_path_predicate_is_the_appcontainer_owner(layout, monkeypatch):
    asked: list[str] = []

    def _record(path: str) -> bool:
        asked.append(_key(path))
        return False

    monkeypatch.setattr(wac, "_boundary_omits_dacl_write", _record)
    native_build_grant_plan(
        writable=[str(layout.worktree)], toolchain_roots=[str(layout.llvm)],
        repo_root=str(layout.repo), profile=str(layout.profile),
    )
    assert _key(layout.profile) in asked and _key(layout.worktree) in asked


# --------------------------------------------------------------------------- #
# the launch, through fakes
# --------------------------------------------------------------------------- #


class FakeAcl:
    def __init__(self, *, fail_grant_at: str | None = None) -> None:
        self.events: list[tuple[Any, ...]] = []
        self.fail_grant_at = fail_grant_at

    def grant(self, sid: str, grant: NativeBuildGrant) -> None:
        if self.fail_grant_at is not None and _key(grant.path) == _key(self.fail_grant_at):
            raise RestrictedTokenUnsupported("native_build_grant_failed", grant.path)
        self.events.append(("grant", sid, grant))

    def revoke(self, sid: str, grant: NativeBuildGrant) -> None:
        self.events.append(("revoke", sid, grant))

    def read_label(self, path: str) -> Any:
        self.events.append(("read_label", _key(path)))
        return None

    def write_label(self, path: str, label: Any) -> None:
        self.events.append(("write_label", _key(path), label.sid))


class FakeProcess:
    pid = 4242

    def __init__(self, outcome: Any = 0) -> None:
        self.outcome = outcome
        self.closed = 0
        self.terminated = 0
        self.waits: list[float | None] = []

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    def terminate(self) -> None:
        self.terminated += 1

    def close(self) -> None:
        self.closed += 1


@pytest.fixture()
def fakes(layout, monkeypatch) -> SimpleNamespace:
    prepared: list[tuple[str, str, str]] = []

    def _prepare(slot_root: str, sid: str, *, repo_root: str, api: Any = None) -> Any:
        prepared.append((slot_root, sid, repo_root))
        return wrt.SlotRootReceipt(slot_root, sid, True)

    monkeypatch.setattr(wrt, "prepare_slot_root", _prepare)
    monkeypatch.setattr(wac, "_boundary_omits_dacl_write", _never_omitted)
    requests: list[Any] = []
    process = FakeProcess()

    def _launcher(request: Any, *, api: Any = None) -> FakeProcess:
        requests.append(request)
        return process

    return SimpleNamespace(
        prepared=prepared, requests=requests, process=process, launcher=_launcher, acl=FakeAcl()
    )


def _launch(layout, fakes, **overrides: Any) -> NativeBuildFallbackLaunch:
    clang = layout.llvm / "bin" / ("clang.exe" if os.name == "nt" else "clang")
    kwargs: dict[str, Any] = dict(
        trigger="llvm_long_path_appcontainer",
        argv=[str(clang), "hello.c", "-o", "hello.exe"],
        repo_root=str(layout.repo), repo_id="repo-id", slot_id="req-1",
        writable=[str(layout.worktree)], toolchain_roots=[str(layout.llvm)],
        working_directory=str(layout.worktree),
        environment={"PATH": "p", "Temp": "C:/elsewhere", "TMPDIR": "x", "KEEP": "1"},
        stdout_handle=11, stderr_handle=12, profile=str(layout.profile),
        acl=fakes.acl, launcher=fakes.launcher,
    )
    kwargs.update(overrides)
    return launch_native_build_fallback(**kwargs)


def test_the_fallback_launch_writes_only_inside_the_worktree_and_its_slot(layout, fakes):
    launch = _launch(layout, fakes)
    (slot_root, sid, repo_root), = fakes.prepared
    assert Path(slot_root).parent == layout.repo.joinpath(*SLOT_RELATIVE)
    assert Path(slot_root).is_dir() and _key(repo_root) == _key(os.path.realpath(layout.repo))
    request, = fakes.requests
    assert request.slot_sid == sid
    assert list(request.argv)[1:] == ["hello.c", "-o", "hello.exe"]
    temp = os.path.join(slot_root, "temp")
    assert request.environment["TEMP"] == request.environment["TMP"] == temp
    assert request.environment["TMPDIR"] == temp
    assert "Temp" not in request.environment and request.environment["KEEP"] == "1"
    assert (request.stdout_handle, request.stderr_handle) == (11, 12)
    labels = [event for event in fakes.acl.events if event[0] == "write_label"]
    assert labels == [("write_label", _key(layout.worktree), LOW_SID)]
    granted = [event[2] for event in fakes.acl.events if event[0] == "grant"]
    assert all(event[1] == sid for event in fakes.acl.events if event[0] == "grant")
    assert [g.access for g in granted] == ["modify", "read_execute", "list", "list", "list"]
    for grant in granted:
        if grant.access == "modify":
            assert _inside(grant.path, layout.worktree)
        else:
            assert _inside(grant.path, layout.profile)

    evidence = sandbox_rung_fields(launch)
    assert evidence["sandbox_rung"] == "restricted_token"
    assert evidence["sandbox_rung_trigger"] == "llvm_long_path_appcontainer"
    assert evidence["restricted_token"]["slot_sid"] == sid
    assert evidence["restricted_token"]["network_capability_sids"] == []
    assert len(evidence["restricted_token"]["grants"]) == len(granted)

    launch.close()
    launch.close()  # idempotent
    assert fakes.process.closed == 1
    revoked = [event[2] for event in fakes.acl.events if event[0] == "revoke"]
    assert revoked == list(reversed(granted))
    assert fakes.acl.events[-1] == ("write_label", _key(layout.worktree), MEDIUM_SID)
    assert not Path(slot_root).exists()
    assert launch.cleanup_failures == []


def test_a_failed_grant_undoes_every_step_and_never_launches(layout, fakes):
    fakes.acl.fail_grant_at = str(layout.local)
    with pytest.raises(RestrictedTokenUnsupported) as raised:
        _launch(layout, fakes)
    assert raised.value.reason == "native_build_grant_failed"
    assert fakes.requests == []
    granted = [event[2] for event in fakes.acl.events if event[0] == "grant"]
    revoked = [event[2] for event in fakes.acl.events if event[0] == "revoke"]
    assert granted and revoked == list(reversed(granted))
    assert fakes.acl.events[-1] == ("write_label", _key(layout.worktree), MEDIUM_SID)
    (slot_root, _sid, _repo), = fakes.prepared
    assert not Path(slot_root).exists()


def test_a_failed_launch_undoes_every_step(layout, fakes):
    def _boom(request: Any, *, api: Any = None) -> Any:
        raise RestrictedTokenUnsupported("create_process_failed", "CreateProcessAsUserW:5")

    with pytest.raises(RestrictedTokenUnsupported):
        _launch(layout, fakes, launcher=_boom)
    granted = [event[2] for event in fakes.acl.events if event[0] == "grant"]
    revoked = [event[2] for event in fakes.acl.events if event[0] == "revoke"]
    assert revoked == list(reversed(granted))


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"trigger": "sandbox_shell_unavailable"}, "native_build_fallback_reason_not_allowed"),
        ({"slot_id": ""}, "native_build_fallback_request_incomplete"),
        ({"writable": ["/definitely/elsewhere"]}, "native_build_writable_outside_repo"),
        ({"argv": ["no-such-tool-nf02930"], "environment": {"PATH": os.devnull}},
         "native_build_executable_not_found"),
    ],
)
def test_refusals_fire_before_anything_is_written(layout, fakes, overrides, reason):
    with pytest.raises(RestrictedTokenUnsupported) as raised:
        _launch(layout, fakes, **overrides)
    assert raised.value.reason == reason
    assert fakes.prepared == [] and fakes.acl.events == [] and fakes.requests == []
    assert not layout.repo.joinpath(*SLOT_RELATIVE).exists()


def test_the_launch_answers_like_an_appcontainer_launch(layout, fakes):
    launch = _launch(layout, fakes)
    fakes.process.outcome = 3
    result = launch.wait(1500)
    assert result.state is AppContainerLifecycleState.EXITED and result.exit_code == 3
    assert fakes.process.waits == [1.5]
    fakes.process.outcome = subprocess.TimeoutExpired("x", 1.5)
    assert launch.wait(1500).state is AppContainerLifecycleState.TIMEOUT
    fakes.process.outcome = RestrictedTokenUnsupported("wait_failed", "WaitForSingleObject:6")
    with pytest.raises(AppContainerError) as raised:
        launch.wait(10)
    assert "restricted_token:wait_failed" in str(raised.value)
    launch.terminate()
    assert fakes.process.terminated == 1
    assert launch.pid == FakeProcess.pid
    launch.close()


def test_an_appcontainer_row_records_its_rung():
    assert sandbox_rung_fields(object()) == {"sandbox_rung": "appcontainer"}
    assert sandbox_rung_fields(SimpleNamespace(rung_evidence={})) == {
        "sandbox_rung": "appcontainer"
    }


def test_the_rung_writes_acl_entries_only_through_the_merging_owner():
    """The replacing ``write_dacl`` is never reachable from the fallback rung."""

    source = Path(wrt.__file__).read_text(encoding="utf-8")
    section = source[
        source.index("# NF-2026-02930: the validation lane"):
        source.index("# the real ctypes boundary")
    ]
    assert "write_dacl(" not in section and ".write_dacl" not in section
    assert "_set_sid_entry" in section


# --------------------------------------------------------------------------- #
# live canary
# --------------------------------------------------------------------------- #


def _registered_profile_clang() -> tuple[Path, list[str], str] | str:
    """``(repo, registered_dirs, clang)`` or the named reason the canary skips."""

    if sys.platform != "win32":
        return "nf02930_live_canary_skipped:not_windows"
    from aiworkhub.toolchain_registry import canonical_repo_root, load_registry

    repo = canonical_repo_root()
    if repo is None:
        return "nf02930_live_canary_skipped:no_canonical_repo_root"
    profile = wrt._native_build_profile()
    if not profile:
        return "nf02930_live_canary_skipped:no_user_profile"
    directories = [d for tc in load_registry(repo).toolchains for d in tc.directories()]
    for directory in directories:
        if not _inside(directory, profile) or _key(directory) == _key(profile):
            continue
        for candidate in (Path(directory) / "bin" / "clang.exe", Path(directory) / "clang.exe"):
            if candidate.is_file():
                return repo, directories, str(candidate)
    return "nf02930_live_canary_skipped:no_registered_profile_clang"


def _run_on_fallback(repo: Path, directories: list[str], worktree: Path, argv: list[str]) -> Any:
    stdout_read, stdout_write = os.pipe()
    stderr_read, stderr_write = os.pipe()
    captured: dict[str, bytes] = {}

    def _drain(fd: int, key: str) -> None:
        chunks = []
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
        captured[key] = b"".join(chunks)

    launch = None
    try:
        os.set_inheritable(stdout_write, True)
        os.set_inheritable(stderr_write, True)
        env = dict(os.environ)
        env["PATH"] = os.pathsep.join([str(Path(argv[0]).parent), env.get("PATH", "")])
        launch = launch_native_build_fallback(
            trigger="llvm_long_path_appcontainer", argv=argv, repo_root=str(repo),
            repo_id="nf02930-live-canary", slot_id=uuid.uuid4().hex,
            writable=[str(worktree)], toolchain_roots=directories,
            working_directory=str(worktree), environment=env,
            stdout_handle=wac.native_handle(stdout_write),
            stderr_handle=wac.native_handle(stderr_write),
        )
        os.close(stdout_write)
        os.close(stderr_write)
        stdout_write = stderr_write = -1
        drains = [
            threading.Thread(target=_drain, args=(stdout_read, "stdout"), daemon=True),
            threading.Thread(target=_drain, args=(stderr_read, "stderr"), daemon=True),
        ]
        for thread in drains:
            thread.start()
        outcome = launch.wait(180_000)
        for thread in drains:
            thread.join(30)
        return outcome, captured.get("stdout", b""), captured.get("stderr", b"")
    finally:
        for fd in (stdout_write, stderr_write, stdout_read, stderr_read):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if launch is not None:
            launch.close()


def test_live_canary_builds_and_runs_hello_c_with_a_registered_profile_clang():
    found = _registered_profile_clang()
    if isinstance(found, str):
        pytest.skip(found)
    repo, directories, clang = found
    request_dir = repo / ".aiworkhub" / "runtime" / "worktrees" / f"nf02930-canary-{uuid.uuid4().hex}"
    worktree = request_dir / "worktree"
    worktree.mkdir(parents=True)
    try:
        (worktree / "hello.c").write_text(
            '#include <stdio.h>\nint main(void){puts("hello-nf02930");return 0;}\n',
            encoding="utf-8",
        )
        built, out, err = _run_on_fallback(
            repo, directories, worktree, [clang, "hello.c", "-o", "hello.exe"]
        )
        assert built.state is AppContainerLifecycleState.EXITED, (built, out, err)
        assert built.exit_code == 0, (out, err)
        assert (worktree / "hello.exe").is_file()
        ran, out, err = _run_on_fallback(
            repo, directories, worktree, [str(worktree / "hello.exe")]
        )
        assert ran.exit_code == 0, (out, err)
        assert b"hello-nf02930" in out
    finally:
        shutil.rmtree(request_dir, ignore_errors=True)
