"""NF-2026-03067: flutter/dart validation rows are refused by name, pre-spawn.

In the Windows AppContainer Dart cannot canonicalise any path
(GetFinalPathNameByHandle / GetLongPathName fail with error 5 because opening
``\\\\.\\MountPointManager`` is denied), and Flutter's ``shared.bat`` ignores
FLUTTER_ALREADY_LOCKED, so such a row hung until the row backstop.  The lane
now refuses it as ``flutter_dart_appcontainer_unsupported`` with a hint naming
``host_commands``; the SDK grants and env additions planned for it are gone.
The head predicate is pure, so its tests run on every platform.
"""

from __future__ import annotations

import sys

import pytest

import aiworkhub.toolchain_grants as tg
import aiworkhub.windows_appcontainer as wac
import aiworkhub.windows_restricted_token as rt
from aiworkhub.windows_appcontainer import (
    AppContainerError,
    AppContainerReason,
    AppContainerRequest,
)

_PYTHON = "C:\\Python312\\python.exe"
# worker_workspace._APPCONTAINER_TEMP_TRAMPOLINE: the validation lane's shape.
_TRAMPOLINE = "import subprocess,sys;c=subprocess.call(sys.argv[1:]);sys.exit(c-(c>>31<<32))"
_CMD = "C:\\Windows\\System32\\cmd.exe"


@pytest.mark.parametrize(
    "argv",
    [
        ["flutter", "analyze"],
        ["dart", "format", "."],
        ["FLUTTER.BAT", "analyze"],
        ["dart.cmd", "analyze"],
        ["Dart.EXE", "analyze"],
        ["flutter.exe", "test"],
        ["C:\\tools\\flutter\\bin\\flutter.bat", "analyze"],
        ["C:\\tools\\flutter\\bin\\flutter", "analyze"],
        ["C:\\tools\\flutter\\bin\\cache\\dart-sdk\\bin\\dart.exe", "analyze"],
        ["/opt/flutter/bin/flutter", "analyze"],
        [_PYTHON, "-c", _TRAMPOLINE, "flutter", "analyze"],
        [_PYTHON, "-c", _TRAMPOLINE, "C:\\tools\\flutter\\bin\\flutter.bat", "test"],
        [_PYTHON, "-c", _TRAMPOLINE, "cmd.exe", "/c", "dart analyze"],
        [_CMD, "/d", "/c", "flutter analyze"],
        ["cmd.exe", "/s", "/c", '""C:\\tools\\flutter\\bin\\flutter.bat" analyze"'],
    ],
)
def test_every_flutter_and_dart_head_form_is_named(argv):
    head = wac.flutter_dart_head(argv)
    assert head is not None
    stem = head.replace("/", "\\").rsplit("\\", 1)[-1].split(".", 1)[0].casefold()
    assert stem in tg.TOOLCHAIN_HEAD_STEMS


@pytest.mark.parametrize(
    "argv",
    [
        ["python", "tools/dart_check.py"],
        [_PYTHON, "tools\\dart_check.py"],
        [_PYTHON, "-c", _TRAMPOLINE, "python", "tools/dart_check.py"],
        [_PYTHON, "-c", _TRAMPOLINE, _PYTHON, "tools\\flutter_lint.py", "--dart"],
        [_PYTHON, "-m", "pytest", "tests/test_flutter.py", "-k", "dart"],
        ["C:\\tools\\flutter\\bin\\other.exe", "analyze"],
        ["flutter.py"],
        ["dart_sass", "in.scss"],
        ["flutterfire", "configure"],
        ["git", "log", "--grep", "flutter"],
        [_CMD, "/c", "python tools\\dart_check.py"],
        [],
    ],
)
def test_a_path_or_argument_merely_containing_the_word_is_not_named(argv):
    assert wac.flutter_dart_head(argv) is None


def test_the_reason_and_hint_are_stable_and_name_host_commands():
    reason = AppContainerReason.FLUTTER_DART_APPCONTAINER_UNSUPPORTED
    assert reason.value == "flutter_dart_appcontainer_unsupported"
    assert "host_commands" in wac.FLUTTER_DART_APPCONTAINER_HINT
    assert "GetFinalPathNameByHandle" in wac.FLUTTER_DART_APPCONTAINER_HINT


@pytest.mark.parametrize(
    "name",
    [
        "plan_toolchain_grants",
        "toolchain_launch_environment",
        "launch_toolchain_roots",
        "toolchain_root_for",
        "FLUTTER_LAUNCHER_NAMES",
        "DEFAULT_PATHEXT",
    ],
)
def test_the_flutter_sdk_grant_planner_is_gone(name):
    assert not hasattr(tg, name)


def test_what_the_native_toolchain_plan_uses_is_kept():
    for name in ("command_heads", "ToolchainRoot", "ToolchainGrant", "grant_failure_detail"):
        assert hasattr(tg, name), name
    root = tg.ToolchainRoot("native_toolchain", "C:\\llvm", "C:\\llvm\\bin\\clang.exe")
    assert tg.grant_failure_detail(root, "denied").startswith("toolchain_grant_failed: ")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows AppContainer only")
def test_a_flutter_request_gets_no_sdk_grant_and_no_flutter_environment(tmp_path):
    request = AppContainerRequest(
        argv=[_PYTHON, "-c", _TRAMPOLINE, "flutter", "analyze"],
        repo_id="repo_57de971f",
        worker_kind="validation",
        environment={"PATH": str(tmp_path), "TEMP": str(tmp_path)},
        agent_shell=True,
    )
    planned, toolchains = wac._with_toolchain_grants(request)
    assert toolchains == {}
    assert list(planned.filesystem_grants) == []
    assert "FLUTTER_ALREADY_LOCKED" not in (planned.environment or {})
    assert "PUB_CACHE" not in (planned.environment or {})


def test_the_restricted_token_rung_declines_the_refusal_by_its_reason():
    exc = AppContainerError(
        AppContainerReason.FLUTTER_DART_APPCONTAINER_UNSUPPORTED,
        detail=f"validation command head 'flutter' cannot run: {wac.FLUTTER_DART_APPCONTAINER_HINT}",
    )
    assert rt.native_build_fallback_reason(exc) is None

    def _never():
        raise AssertionError("a flutter/dart refusal never reaches the fallback rung")

    with pytest.raises(OSError) as excinfo:
        rt.restricted_token_validation_launch(
            exc,
            ["flutter", "analyze"],
            workspace=object(),
            repo_id="repo_57de971f",
            cwd=".",
            env={},
            stdout_handle=None,
            stderr_handle=None,
            toolchain_directories=_never,
        )
    message = str(excinfo.value)
    assert message.startswith(
        "windows_appcontainer_validation_launch_failed:flutter_dart_appcontainer_unsupported: "
    )
    assert "host_commands" in message
    assert excinfo.value.__cause__ is exc
