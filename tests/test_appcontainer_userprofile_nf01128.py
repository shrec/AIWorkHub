"""NF-2026-01128: an AppContainer child's USERPROFILE is the token's real profile.

Windows PowerShell 5.1 inside an AppContainer starts in ConstrainedLanguage
when the child's USERPROFILE names a non-profile directory, which is exactly
what the sanitized host validation stage and worker validation environments
hand over.  ``launch_appcontainer`` therefore sets the validation lane's
(``agent_shell=False``) USERPROFILE from the process token and leaves HOME,
LOCALAPPDATA, APPDATA and TEMP exactly as the caller set them.  The agent lane
keeps the request HOME the supervisor isolated USERPROFILE to.
"""

from __future__ import annotations

import base64
import os

import pytest

import aiworkhub.windows_appcontainer as wac
from aiworkhub.windows_appcontainer import AppContainerRequest, launch_appcontainer
from test_windows_appcontainer import (
    FakeWin32Api,
    make_request,
    requires_host_win32_privileges,
)

_REAL_PROFILE = r"D:\token-profile\real-user"


def _caller_environment(root: str) -> dict[str, str]:
    return {
        "userprofile": root + r"\lower-profile",
        "USERPROFILE": root + r"\profile",
        "HOME": root + r"\home",
        "LOCALAPPDATA": root + r"\local",
        "APPDATA": root + r"\roaming",
        "TEMP": root + r"\temp",
        "TMP": root + r"\temp",
    }


def test_validation_lane_child_gets_the_token_profile_and_keeps_the_rest(
    monkeypatch,
):
    monkeypatch.setattr(wac.os, "name", "nt")
    monkeypatch.setattr(wac, "_token_profile_directory", lambda: _REAL_PROFILE)
    environment = _caller_environment(r"C:\stage")
    fake = FakeWin32Api()

    launch_appcontainer(
        make_request(environment=dict(environment), agent_shell=False), api=fake
    )

    child = dict(fake.spec.environment)
    assert [key for key in child if key.upper() == "USERPROFILE"] == ["USERPROFILE"]
    assert child["USERPROFILE"] == _REAL_PROFILE
    for key in ("HOME", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP"):
        assert child[key] == environment[key]
    assert set(child) == (set(environment) - {"userprofile"})


def test_agent_lane_keeps_the_isolated_request_profile(monkeypatch):
    monkeypatch.setattr(wac.os, "name", "nt")
    monkeypatch.setattr(wac, "_token_profile_directory", lambda: _REAL_PROFILE)
    monkeypatch.setattr(wac, "resolve_local_appdata", lambda: r"C:\req\local")
    environment = {"USERPROFILE": r"C:\req\home", "HOME": r"C:\req\home"}
    fake = FakeWin32Api()

    launch_appcontainer(make_request(environment=dict(environment)), api=fake)

    assert fake.spec.environment["USERPROFILE"] == r"C:\req\home"
    assert fake.spec.environment["HOME"] == r"C:\req\home"


def test_profile_environment_is_unchanged_when_unresolvable_or_off_windows(
    monkeypatch,
):
    environment = {"USERPROFILE": r"C:\stage\profile"}
    monkeypatch.setattr(wac.os, "name", "nt")
    assert wac.appcontainer_profile_environment(environment, profile="") is environment
    assert wac.appcontainer_profile_environment(None, profile=_REAL_PROFILE) is None
    monkeypatch.setattr(wac.os, "name", "posix")
    assert (
        wac.appcontainer_profile_environment(environment, profile=_REAL_PROFILE)
        is environment
    )


@requires_host_win32_privileges
@pytest.mark.skipif(os.name != "nt", reason="real process token")
def test_real_token_profile_replaces_a_tmp_userprofile(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    real_profile = wac._token_profile_directory()
    assert real_profile
    assert os.path.normcase(real_profile) != os.path.normcase(str(tmp_path))
    environment = {"USERPROFILE": str(tmp_path), "HOME": str(tmp_path)}
    child = wac.appcontainer_profile_environment(environment)
    assert child == {"USERPROFILE": real_profile, "HOME": str(tmp_path)}


_LANGUAGE_PROBE = (
    "Write-Output (@([string]$ExecutionContext.SessionState.LanguageMode,"
    "$env:USERPROFILE,$env:HOME,$env:LOCALAPPDATA,$env:APPDATA,$env:TEMP) -join '|')"
)
_CALLER_KEYS = {"USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"}


@requires_host_win32_privileges
@pytest.mark.skipif(os.name != "nt", reason="real AppContainer and PowerShell")
def test_contained_powershell_runs_full_language_under_a_tmp_userprofile(tmp_path):
    import msvcrt

    from aiworkhub import worker_workspace

    probe = wac.probe()
    if not probe.available:
        pytest.skip(f"AppContainer unavailable: {probe.detail}")
    system32 = os.path.join(os.environ["SystemRoot"], "System32")
    powershell = os.path.join(system32, "WindowsPowerShell", "v1.0", "powershell.exe")
    if not os.path.isfile(powershell):
        pytest.skip(f"Windows PowerShell 5.1 not present: {powershell}")
    local_appdata = wac.resolve_local_appdata()
    assert local_appdata, "AppContainer process creation needs LOCALAPPDATA"
    env = {k: v for k, v in os.environ.items() if k.upper() not in _CALLER_KEYS}
    env.pop(worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV, None)
    caller = {
        "USERPROFILE": str(tmp_path / "profile"),
        "HOME": str(tmp_path / "home"),
        "LOCALAPPDATA": local_appdata,
        "APPDATA": str(tmp_path / "roaming"),
        "TEMP": str(tmp_path / "temp"),
        "TMP": str(tmp_path / "temp"),
    }
    env.update(caller)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    out, err = tmp_path / "probe.out", tmp_path / "probe.err"
    fds = [os.open(os.devnull, os.O_RDONLY), os.open(out, flags), os.open(err, flags)]
    for fd in fds:
        os.set_inheritable(fd, True)
    launch = None
    try:
        launch = wac.launch_appcontainer(
            AppContainerRequest(
                argv=[
                    powershell,
                    "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                    base64.b64encode(_LANGUAGE_PROBE.encode("utf-16-le")).decode("ascii"),
                ],
                repo_id="aiworkhub-probe",
                worker_kind="probe",
                working_directory=system32,
                environment=env,
                stdin_handle=msvcrt.get_osfhandle(fds[0]),
                stdout_handle=msvcrt.get_osfhandle(fds[1]),
                stderr_handle=msvcrt.get_osfhandle(fds[2]),
                agent_shell=False,
            )
        )
        result = launch.wait(60_000, terminate_on_timeout=True)
        assert result.exit_code == 0, err.read_text(errors="replace")
    finally:
        if launch is not None:
            launch.wait(10_000, terminate_on_timeout=True)
            launch.close()
        for fd in fds:
            os.close(fd)
    fields = out.read_text(errors="replace").strip().split("|")
    err_text = err.read_text(errors="replace")
    assert len(fields) == 6, err_text
    assert fields[:3] == ["FullLanguage", wac._token_profile_directory(), caller["HOME"]], err_text
    assert fields[4] == caller["APPDATA"], err_text
    # Windows itself rewrites LOCALAPPDATA and TEMP of an AppContainer child to
    # its package folder (<LocalAppData>\Packages\<moniker>\AC); measured on the
    # 0.13.25 release host. The launcher passes both through unchanged.
    container_root = os.path.join(local_appdata, "Packages").lower() + os.sep
    for seen, passed in ((fields[3], caller["LOCALAPPDATA"]), (fields[5], caller["TEMP"])):
        assert seen == passed or seen.lower().startswith(container_root), err_text
