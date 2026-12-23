"""NF-2026-02249 -> NF-2026-03067: a Flutter/Dart validation row is refused by name.

NF-2026-02249 granted a Flutter SDK outside the repo read/execute to the
AppContainer and NF-2026-02268 added FLUTTER_ALREADY_LOCKED / PUB_CACHE.  Both
were measured not to help (2026-12-23, dart 3.10.4): inside an AppContainer
GetFinalPathNameByHandle and GetLongPathName fail with error 5 for every path,
which Dart's path canonicalisation needs, and ``bin\\internal\\shared.bat``
never consults FLUTTER_ALREADY_LOCKED, so ``flutter analyze`` spun on the
read-only SDK lockfile until the row backstop.  The validation lane now refuses
such a row before any grant or process, naming ``host_commands``.  These tests
drive :func:`launch_appcontainer` through the existing mocked Win32 boundary.
"""

from __future__ import annotations

import os
import sys

import pytest

import aiworkhub.toolchain_grants as tg
from aiworkhub.windows_appcontainer import (
    AppContainerError,
    AppContainerReason,
    AppContainerRequest,
    ContainerGrant,
    launch_appcontainer,
)
from test_windows_appcontainer import FakeWin32Api

_PYTHON = "C:\\Python312\\python.exe"
# worker_workspace._APPCONTAINER_TEMP_TRAMPOLINE: the validation lane's shape.
_TRAMPOLINE = "import subprocess,sys;c=subprocess.call(sys.argv[1:]);sys.exit(c-(c>>31<<32))"
_PATHEXT = ".COM;.EXE;.BAT;.CMD"
_windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows AppContainer only")


def _grant_events(fake):
    return [event for event in fake.events if event.startswith(("grant:", "revoke:"))]


def _request(tmp_path, argv, **overrides):
    params = dict(
        argv=argv,
        repo_id="repo_57de971f",
        worker_kind="validation",
        stdout_handle=101,
        stderr_handle=102,
        environment={"PATH": str(tmp_path), "PATHEXT": _PATHEXT},
        agent_shell=False,
    )
    params.update(overrides)
    return AppContainerRequest(**params)


# -- command heads (pure) ----------------------------------------------------


def test_command_heads_see_through_cmd_and_the_validation_trampoline():
    assert tg.command_heads(["flutter", "analyze"]) == ["flutter"]
    cmd = "C:\\Windows\\System32\\cmd.exe"
    assert tg.command_heads([cmd, "/d", "/c", "flutter analyze"]) == [cmd, "flutter"]
    assert tg.command_heads([cmd, "/C", '"C:\\tools\\flutter\\bin\\flutter.bat" analyze']) == [
        cmd,
        "C:\\tools\\flutter\\bin\\flutter.bat",
    ]
    assert tg.command_heads([_PYTHON, "-c", _TRAMPOLINE, "flutter", "analyze"]) == [
        _PYTHON,
        "flutter",
    ]
    assert tg.command_heads([_PYTHON, "-m", "pytest"]) == [_PYTHON]
    assert tg.command_heads([]) == []


def test_command_heads_cmd_outer_quotes_and_trampoline_over_cmd():
    tool = "C:\\tools\\flutter\\bin\\flutter.bat"
    heads = tg.command_heads(["cmd.exe", "/s", "/c", f'""{tool}" analyze"'])
    assert tool in heads
    heads = tg.command_heads(
        [_PYTHON, "-c", _TRAMPOLINE, "cmd.exe", "/c", "flutter analyze"]
    )
    assert heads == [_PYTHON, "cmd.exe", "flutter"]


# -- launch ------------------------------------------------------------------


@_windows
@pytest.mark.parametrize(
    "argv",
    [
        [_PYTHON, "-c", _TRAMPOLINE, "flutter", "analyze"],
        ["flutter", "analyze"],
        ["C:\\tools\\flutter\\bin\\flutter.bat", "test"],
        ["C:\\tools\\flutter\\bin\\cache\\dart-sdk\\bin\\dart.exe", "analyze"],
        ["C:\\Windows\\System32\\cmd.exe", "/d", "/c", "dart format ."],
    ],
)
def test_a_flutter_validation_row_is_refused_before_any_grant_or_process(tmp_path, argv):
    """Fails on base: the SDK root was granted and the row launched, then hung."""
    home = tmp_path / "home"
    home.mkdir()
    fake = FakeWin32Api()
    request = _request(
        tmp_path,
        argv,
        filesystem_grants=[ContainerGrant(os.path.realpath(home), "modify")],
    )
    with pytest.raises(AppContainerError) as excinfo:
        launch_appcontainer(request, api=fake)
    error = excinfo.value
    assert error.reason == AppContainerReason.FLUTTER_DART_APPCONTAINER_UNSUPPORTED
    message = str(error)
    assert message.startswith("flutter_dart_appcontainer_unsupported: ")
    assert "host_commands" in message
    assert fake.identity is None and fake.creation is None
    assert _grant_events(fake) == []


@_windows
def test_an_agent_shell_flutter_launch_plans_no_sdk_grant(tmp_path):
    fake = FakeWin32Api()
    launch_appcontainer(
        _request(tmp_path, ["flutter", "--version"], agent_shell=True), api=fake
    )
    assert _grant_events(fake) == []
    assert fake.resumed


@_windows
def test_a_non_toolchain_launch_is_unchanged(tmp_path):
    fake = FakeWin32Api()
    launch_appcontainer(
        _request(tmp_path, ["C:\\tools\\claude.exe", "--flag"], agent_shell=True), api=fake
    )
    assert _grant_events(fake) == []
    assert fake.resumed
