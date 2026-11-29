"""NF-2026-01044 live: native git's getcwd in a lane-shaped real directory.

Root cause (measured by the manager on the host): a regression from
NF-2026-01023 (0.13.18).  The validation lane no longer runs on the short
``Z:\\`` alias but on the real deep path
``<repo>\\.aiworkhub\\runtime\\worktrees\\union2_<h>_<s>\\home\\vx_<s>\\b\\
popen-gwN\\<test>0\\<x>``.  git's mingw getcwd calls GetLongPathNameW, which
lists the PARENT of every 8.3-shaped component; its fallback,
GetFinalPathNameByHandleW, does not work inside an AppContainer (the lane's
sitecustomize brokers it for Python only, git is native).  Exact failing
pattern: git's cwd is ``tmp_path/<name of 8 chars or fewer>``.

This test rebuilds that layout under the REAL sandbox root of this checkout,
grants exactly what a lane grants (``request_scoped_grants`` of its HOME and
temp; the directories below HOME only inherit), and runs ``git init -q``
inside a real AppContainer with cwd ``.../<test>0/repo``.  It needs real host
Win32 privileges, so it is skipped inside an AppContainer; the manager runs
it on the host.
"""

from __future__ import annotations

import os
import secrets
import shutil
import stat
from pathlib import Path

import pytest

import aiworkhub.windows_appcontainer as wac
from aiworkhub.windows_appcontainer import AppContainerRequest, request_scoped_grants
from test_windows_appcontainer import requires_host_win32_privileges

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SANDBOX_ROOT = _REPO_ROOT / ".aiworkhub" / "runtime" / "worktrees"


def _clear_readonly(function, path, _exc):
    # git writes its object files read-only; host-side cleanup only.
    os.chmod(path, stat.S_IWRITE)
    function(path)


@requires_host_win32_privileges
@pytest.mark.skipif(os.name != "nt", reason="real AppContainer and native git")
@pytest.mark.xfail(
    strict=True,
    reason=(
        "NF-2026-01044: native git cannot getcwd inside an AppContainer on this "
        "host (GetLongPathNameW needs the drive root listable; no in-repo grant "
        "fixes it). XPASS means the lane can run git: drop this mark and the "
        "native_git_cwd_or_skip skips."
    ),
)
def test_git_init_in_a_short_named_lane_directory_succeeds(tmp_path):
    import msvcrt

    git = shutil.which("git")
    if not git:
        pytest.skip("git is not installed on this host")
    if not _SANDBOX_ROOT.is_dir():
        pytest.skip(f"no real sandbox root at {_SANDBOX_ROOT}")
    probe = wac.probe()
    if not probe.available:
        pytest.skip(f"AppContainer unavailable: {probe.detail}")

    lane = _SANDBOX_ROOT / f"union2_{secrets.token_hex(16)}_{secrets.token_hex(8)}"
    home = lane / "home"
    basetemp = home / f"vx_{secrets.token_hex(6)}" / "b"
    repo = basetemp / "popen-gw0" / "test_git_init_in_a_short0" / "repo"
    assert len(repo.name) <= 8  # the 8.3-shaped leaf that triggers the lookup
    # A lane never inherits the host environment: pass only what native git
    # needs to start, so no host token or key crosses the container boundary.
    env = {
        key: os.environ[key]
        for key in ("SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC")
        if key in os.environ
    }
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        TMP=str(basetemp),
        TEMP=str(basetemp),
        TMPDIR=str(basetemp),
        GIT_CONFIG_NOSYSTEM="1",
    )
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    out, err = tmp_path / "git.out", tmp_path / "git.err"
    fds: list[int] = []
    launch = None
    try:
        # Everything that touches the real sandbox root or opens an fd sits
        # inside the try, so a failure still closes what was opened and
        # removes the lane tree.
        repo.mkdir(parents=True)
        for path, mode in ((os.devnull, os.O_RDONLY), (out, flags), (err, flags)):
            fds.append(os.open(path, mode))
            os.set_inheritable(fds[-1], True)
        launch = wac.launch_appcontainer(
            AppContainerRequest(
                argv=[git, "init", "-q"],
                repo_id="aiworkhub-probe",
                worker_kind="probe",
                working_directory=str(repo),
                environment=env,
                filesystem_grants=tuple(request_scoped_grants(env)),
                stdin_handle=msvcrt.get_osfhandle(fds[0]),
                stdout_handle=msvcrt.get_osfhandle(fds[1]),
                stderr_handle=msvcrt.get_osfhandle(fds[2]),
                agent_shell=False,
            )
        )
        result = launch.wait(60_000, terminate_on_timeout=True)
        assert result.exit_code == 0, err.read_text(errors="replace")
        assert (repo / ".git").is_dir()
    finally:
        if launch is not None:
            launch.wait(10_000, terminate_on_timeout=True)
            launch.close()
        for fd in fds:
            os.close(fd)
        shutil.rmtree(lane, onerror=_clear_readonly)