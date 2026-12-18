"""NF-2026-02828: AppContainer home/temp reach, checked before spawn.

Under the Windows AppContainer sandbox a worker could start with HOME,
USERPROFILE, TMP, TEMP or CODEX_HOME naming a directory its container SID has
no modify grant on: ``request_scoped_grants`` silently omits an ambient path
outside a sandbox root, and the provider CLI then died late with an opaque
``Access is denied``.  The launcher now refuses such a launch by name
(``appcontainer_path_unreachable:<KEY>``) before anything is created, and the
terminal classifier files that token as the sandbox grant failure it is.

Separately, ``mkdir(mode=0o700)`` on Windows (CPython 3.13+) writes a
protected owner-only DACL, so a request directory created that way blocks the
container's inherited modify ACE.  One helper owns request-dir creation: no
mode on Windows, 0o700 on POSIX exactly as before.

The pure check and the classification run on every platform; only the
real-filesystem mode assertion is platform specific, and each side is skipped
on the other with a reason.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from aiworkhub import kilo_auth
from aiworkhub import opencode_auth
from aiworkhub import process_launcher
from aiworkhub import process_launcher_ext9
from aiworkhub import process_launcher_launch_isolated
from aiworkhub import terminal_failure_classification as tfc
from aiworkhub import windows_appcontainer
from aiworkhub import worker_ai_tools_mcp
from aiworkhub import worker_supervisor
from aiworkhub.windows_appcontainer import (
    AppContainerError,
    AppContainerReason,
    AppContainerRequest,
    ContainerGrant,
)

KEYS = ("HOME", "USERPROFILE", "TMP", "TEMP", "CODEX_HOME")
_CODE = "sandbox_filesystem_grant_failed"


def _home_env(root: Path) -> dict[str, str]:
    home = root / "home"
    return {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TMP": str(home / "tmp"),
        "TEMP": str(home / "tmp"),
        "CODEX_HOME": str(home / ".codex"),
    }


def _home_grants(root: Path) -> list[ContainerGrant]:
    return [ContainerGrant(str(root / "home"), "modify")]


# --------------------------------------------------------------------------- #
# (1) the pure pre-spawn check -- every platform
# --------------------------------------------------------------------------- #


def test_launcher_path_keys_are_the_five_named_by_the_contract() -> None:
    assert windows_appcontainer.LAUNCHER_PATH_ENV_KEYS == KEYS


@pytest.mark.parametrize("key", KEYS)
def test_ungranted_launcher_path_is_refused_by_name(tmp_path: Path, key: str) -> None:
    env = _home_env(tmp_path)
    env[key] = str(tmp_path / "elsewhere" / key.lower())
    with pytest.raises(AppContainerError) as info:
        windows_appcontainer.require_launcher_paths_reachable(
            env, _home_grants(tmp_path), KEYS
        )
    assert f"appcontainer_path_unreachable:{key}" in str(info.value)
    assert info.value.reason is AppContainerReason.PATH_UNREACHABLE


def test_every_launcher_path_under_a_modify_grant_passes(tmp_path: Path) -> None:
    windows_appcontainer.require_launcher_paths_reachable(
        _home_env(tmp_path), _home_grants(tmp_path), KEYS
    )


@pytest.mark.parametrize("access", ["read_execute", "traverse"])
def test_only_a_modify_grant_makes_a_path_reachable(tmp_path: Path, access: str) -> None:
    env = _home_env(tmp_path)
    grants = [ContainerGrant(str(tmp_path / "home"), access)]
    with pytest.raises(AppContainerError, match="appcontainer_path_unreachable:HOME"):
        windows_appcontainer.require_launcher_paths_reachable(env, grants, KEYS)


def test_a_sibling_sharing_a_name_prefix_is_not_covered(tmp_path: Path) -> None:
    env = _home_env(tmp_path)
    env["CODEX_HOME"] = str(tmp_path / "home2" / ".codex")
    with pytest.raises(AppContainerError, match="appcontainer_path_unreachable:CODEX_HOME"):
        windows_appcontainer.require_launcher_paths_reachable(
            env, _home_grants(tmp_path), KEYS
        )


def test_a_key_the_launcher_did_not_set_is_not_checked(tmp_path: Path) -> None:
    env = _home_env(tmp_path)
    env["CODEX_HOME"] = str(tmp_path / "elsewhere")
    windows_appcontainer.require_launcher_paths_reachable(
        env, _home_grants(tmp_path), ("HOME", "USERPROFILE", "TMP", "TEMP")
    )


def test_a_declared_key_with_no_value_fails_closed(tmp_path: Path) -> None:
    env = _home_env(tmp_path)
    del env["CODEX_HOME"]
    with pytest.raises(AppContainerError, match="appcontainer_path_unreachable:CODEX_HOME"):
        windows_appcontainer.require_launcher_paths_reachable(
            env, _home_grants(tmp_path), KEYS
        )


def test_an_unknown_declared_key_is_refused(tmp_path: Path) -> None:
    with pytest.raises(AppContainerError) as info:
        windows_appcontainer.require_launcher_paths_reachable(
            _home_env(tmp_path), _home_grants(tmp_path), ("PATH",)
        )
    assert info.value.reason is AppContainerReason.INVALID_REQUEST


def test_launcher_set_path_keys_names_only_present_keys_in_order() -> None:
    env = {"TEMP": "x", "HOME": "y", "CODEX_HOME": "", "PATH": "z"}
    assert windows_appcontainer.launcher_set_path_keys(env) == ("HOME", "TEMP")
    assert windows_appcontainer.launcher_set_path_keys(None) == ()


class _ReachedBoundary(BaseException):
    """Raised by the fake Win32 boundary: the launch got past every pre-check."""


class _TripwireApi:
    def __getattr__(self, name: str):
        raise _ReachedBoundary(name)


def _launch_request(root: Path, env: dict[str, str], keys) -> AppContainerRequest:
    return AppContainerRequest(
        argv=["worker.exe"],
        repo_id="repo_nf02828",
        worker_kind="claude_cli",
        environment=env,
        filesystem_grants=tuple(_home_grants(root)),
        launcher_path_keys=tuple(keys),
    )


def test_launch_refuses_an_unreachable_codex_home_before_any_win32_call(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    (root / "home").mkdir()
    env = _home_env(root)
    env["CODEX_HOME"] = str(root / "outside" / ".codex")
    request = _launch_request(root, env, KEYS)
    with pytest.raises(AppContainerError, match="appcontainer_path_unreachable:CODEX_HOME"):
        windows_appcontainer.launch_appcontainer(request, api=_TripwireApi())


def test_launch_without_declared_keys_is_unchanged(tmp_path: Path) -> None:
    """The validation lane declares no keys, so it is never refused by this check."""
    root = tmp_path.resolve()
    (root / "home").mkdir()
    env = _home_env(root)
    env["CODEX_HOME"] = str(root / "outside" / ".codex")
    request = _launch_request(root, env, ())
    with pytest.raises(_ReachedBoundary):
        windows_appcontainer.launch_appcontainer(request, api=_TripwireApi())


def test_launch_with_every_key_granted_reaches_the_win32_boundary(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    (root / "home").mkdir()
    request = _launch_request(root, _home_env(root), KEYS)
    with pytest.raises(_ReachedBoundary):
        windows_appcontainer.launch_appcontainer(request, api=_TripwireApi())


# --------------------------------------------------------------------------- #
# (2) whole-token classification -- every platform
# --------------------------------------------------------------------------- #


def _classify(error: str) -> str:
    return tfc.classify_terminal_failure(
        state="worker_failed", exit_code=126, error=error
    )["diagnostic"]


@pytest.mark.parametrize("key", KEYS)
def test_unreachable_token_is_the_sandbox_grant_failure(key: str) -> None:
    error = AppContainerError(
        AppContainerReason.PATH_UNREACHABLE,
        detail=f"appcontainer_path_unreachable:{key}: no modify grant covers it",
    )
    assert _classify(f"AppContainerError:{error}") == f"worker_failed:{_CODE}:exit_code=126"


@pytest.mark.parametrize(
    "text",
    [
        "AppContainerError:xappcontainer_path_unreachable:HOME",
        "AppContainerError:appcontainer_path_unreachable:HOMEX",
        "AppContainerError:appcontainer_path_unreachable:HOME_DIR",
        "AppContainerError:appcontainer_path_unreachable:TEMPDIR",
        "AppContainerError:appcontainer_path_unreachable_v2:HOME",
        "AppContainerError:appcontainer_path_unreachable",
    ],
)
def test_a_longer_token_containing_it_is_not_matched(text: str) -> None:
    assert _CODE not in _classify(text)


def test_classifier_keys_are_the_launcher_keys() -> None:
    assert tfc.APPCONTAINER_PATH_UNREACHABLE_KEYS == windows_appcontainer.LAUNCHER_PATH_ENV_KEYS
    assert tfc.APPCONTAINER_PATH_UNREACHABLE == AppContainerReason.PATH_UNREACHABLE.value


# --------------------------------------------------------------------------- #
# (3) one request-dir helper
# --------------------------------------------------------------------------- #


def _record_mkdir(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    def _mkdir(self, *args, **kwargs):
        calls.append({"path": self, "args": args, **kwargs})

    monkeypatch.setattr(Path, "mkdir", _mkdir)
    return calls


def test_windows_request_dir_is_created_without_a_mode(monkeypatch, tmp_path: Path) -> None:
    calls = _record_mkdir(monkeypatch)
    process_launcher_ext9.make_request_dir(
        tmp_path / "r", parents=True, exist_ok=True, platform_name="nt"
    )
    assert calls == [
        {"path": tmp_path / "r", "args": (), "parents": True, "exist_ok": True}
    ]


def test_posix_request_dir_is_created_with_0o700(monkeypatch, tmp_path: Path) -> None:
    calls = _record_mkdir(monkeypatch)
    process_launcher_ext9.make_request_dir(tmp_path / "r", platform_name="posix")
    assert calls == [
        {
            "path": tmp_path / "r",
            "args": (),
            "mode": 0o700,
            "parents": False,
            "exist_ok": False,
        }
    ]


def test_request_dir_keeps_mkdir_existence_semantics(tmp_path: Path) -> None:
    target = tmp_path / "a" / "b"
    with pytest.raises(FileNotFoundError):
        process_launcher_ext9.make_request_dir(target)
    process_launcher_ext9.make_request_dir(target, parents=True)
    with pytest.raises(FileExistsError):
        process_launcher_ext9.make_request_dir(target)
    process_launcher_ext9.make_request_dir(target, exist_ok=True)
    assert target.is_dir()


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not enforced on Windows")
def test_posix_request_dir_is_owner_only_on_disk(tmp_path: Path) -> None:
    target = tmp_path / "request"
    process_launcher_ext9.make_request_dir(target)
    assert stat.S_IMODE(target.stat().st_mode) == 0o700


@pytest.mark.parametrize(
    "module",
    [
        worker_supervisor,
        worker_ai_tools_mcp,
        process_launcher,
        opencode_auth,
        kilo_auth,
    ],
    ids=lambda module: module.__name__.rsplit(".", 1)[-1],
)
def test_every_call_site_imports_the_one_helper(module) -> None:
    assert module.make_request_dir is process_launcher_ext9.make_request_dir


def test_launch_isolated_rebinds_the_helper_from_process_launcher() -> None:
    assert "make_request_dir" in process_launcher_launch_isolated.LAUNCH_ISOLATED_SEAM_NAMES


def _recording_helper(monkeypatch, module) -> list[Path]:
    created: list[Path] = []
    real = process_launcher_ext9.make_request_dir

    def _helper(path, **kwargs):
        created.append(Path(path))
        return real(path, **kwargs)

    monkeypatch.setattr(module, "make_request_dir", _helper)
    return created


def test_supervisor_status_dir_goes_through_the_helper(monkeypatch, tmp_path: Path) -> None:
    created = _recording_helper(monkeypatch, worker_supervisor)
    worker_supervisor._write_json_0600(tmp_path / "proc" / "s.json", {"ok": True})
    assert tmp_path / "proc" in created


def test_opencode_private_directory_goes_through_the_helper(
    monkeypatch, tmp_path: Path
) -> None:
    created = _recording_helper(monkeypatch, opencode_auth)
    opencode_auth._private_directory(tmp_path / "oc", create_parents=True)
    assert created == [tmp_path / "oc"]


def test_kilo_isolated_home_goes_through_the_helper(monkeypatch, tmp_path: Path) -> None:
    created = _recording_helper(monkeypatch, kilo_auth)
    home = tmp_path / "kilo-home"
    kilo_auth._prepare_isolated_home(home)
    kilo_auth._prepare_kilo_data_dir(home)
    assert created[0] == home
    assert home / ".local" / "state" in created


def test_appcontainer_temp_goes_through_the_helper(monkeypatch, tmp_path: Path) -> None:
    created = _recording_helper(monkeypatch, process_launcher)
    repo = tmp_path / "repo"
    home = repo / ".aiworkhub" / "runtime" / "worktrees" / "req-nf02828" / "home"
    home.mkdir(parents=True)
    process_launcher.worker_launch_env(
        "claude_cli",
        repo=repo,
        request_id="req-nf02828",
        home=home,
        sandbox_backend="windows_appcontainer",
    )
    assert home.resolve() / "tmp" in created
