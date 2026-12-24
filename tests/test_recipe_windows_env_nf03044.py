"""NF-2026-03044: the recipe environment passes PROGRAMDATA/SYSTEMDRIVE/TEMP/TMP on Windows.

Win32-OpenSSH exits 255 with empty stderr when PROGRAMDATA is absent, so every
network recipe using ssh/scp failed on Windows. Without TEMP/TMP the temp
directory falls back to USERPROFILE.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from aiworkhub import recipe_runner as rr
from aiworkhub import tool_recipes as tr

_HOST_VARS = {
    "PROGRAMDATA": r"C:\ProgramData",
    "SYSTEMDRIVE": "C:",
    "TEMP": r"C:\Host\Temp",
    "TMP": r"C:\Host\Tmp",
}


@pytest.fixture
def windows_host(monkeypatch):
    monkeypatch.setattr(rr, "_is_windows", lambda: True)
    monkeypatch.delenv("TMPDIR", raising=False)
    for name, value in _HOST_VARS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AIWORKHUB_FAKE_API_KEY", "secret")
    return monkeypatch


def test_windows_env_passes_programdata_systemdrive_temp_tmp(windows_host, tmp_path):
    env = rr.build_environment(tmp_path)
    for name, value in _HOST_VARS.items():
        assert env[name] == value
    # Still an allowlist: nothing outside it is inherited.
    assert "AIWORKHUB_FAKE_API_KEY" not in env


def test_windows_env_tmpdir_takes_precedence_over_host_temp(windows_host, tmp_path):
    windows_host.setenv("TMPDIR", r"C:\Scratch")
    env = rr.build_environment(tmp_path)
    assert env["TMPDIR"] == r"C:\Scratch"
    assert env["TEMP"] == r"C:\Scratch"
    assert env["TMP"] == r"C:\Scratch"
    assert env["PROGRAMDATA"] == _HOST_VARS["PROGRAMDATA"]


def test_posix_env_unchanged(monkeypatch, tmp_path):
    monkeypatch.setattr(rr, "_is_windows", lambda: False)
    for name, value in _HOST_VARS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("TMPDIR", "/scratch")
    env = rr.build_environment(tmp_path)
    assert env["PATH"] == rr._POSIX_PATH
    assert env["TEMP"] == "/scratch"
    assert env["TMP"] == "/scratch"
    assert "PROGRAMDATA" not in env
    assert "SYSTEMDRIVE" not in env


def test_posix_env_without_tmpdir_has_no_temp(monkeypatch, tmp_path):
    monkeypatch.setattr(rr, "_is_windows", lambda: False)
    monkeypatch.delenv("TMPDIR", raising=False)
    for name, value in _HOST_VARS.items():
        monkeypatch.setenv(name, value)
    env = rr.build_environment(tmp_path)
    assert "TEMP" not in env
    assert "TMP" not in env


def test_ssh_version_runs_through_recipe_runner(tmp_path, monkeypatch):
    if os.name != "nt":
        pytest.skip("Win32-OpenSSH is Windows-only")
    if not os.environ.get("PROGRAMDATA"):
        pytest.skip("test process has no PROGRAMDATA (restricted validation lane)")
    openssh_dir = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "OpenSSH"
    if not (openssh_dir / "ssh.exe").is_file():
        pytest.skip("Win32-OpenSSH ssh.exe is not installed")
    monkeypatch.setenv("PATH", f"{openssh_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    recipe = tr.Recipe(
        id="fixture.ssh_version",
        version="1.0.0",
        purpose="Run ssh -V under the restricted recipe environment.",
        task_kind=tr.TaskKind.SCAN,
        argv=(tr.lit("ssh"), tr.lit("-V")),
        cache_policy=tr.CachePolicy.NEVER,
    )
    digest = rr.run_recipe(tmp_path, recipe, persist_receipt=False)
    assert Path(digest["executable"]).resolve() == (openssh_dir / "ssh.exe").resolve()
    assert digest["spawn_error"] == ""
    assert digest["returncode"] == 0, digest["stderr_tail"]


def test_windows_env_passes_appdata_for_gh_login_and_still_drops_the_rest(
    windows_host, tmp_path
):
    """NF-2026-03111: gh keeps its login pointer under APPDATA (a path, not a secret)."""
    windows_host.setenv("APPDATA", r"C:\Users\someone\AppData\Roaming")
    env = rr.build_environment(tmp_path)
    assert env["APPDATA"] == r"C:\Users\someone\AppData\Roaming"
    assert "AIWORKHUB_FAKE_API_KEY" not in env


def test_posix_env_does_not_pass_appdata(monkeypatch, tmp_path):
    monkeypatch.setattr(rr, "_is_windows", lambda: False)
    monkeypatch.setenv("APPDATA", "/ignored")
    assert "APPDATA" not in rr.build_environment(tmp_path)
