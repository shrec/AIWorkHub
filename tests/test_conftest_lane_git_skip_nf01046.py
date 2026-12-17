"""NF-2026-01046: a git CalledProcessError in the blocked lane becomes a skip."""

from __future__ import annotations

import subprocess

from conftest import NATIVE_GIT_CWD_BLOCKED_MARKER, is_lane_git_failure


def _git_error() -> subprocess.CalledProcessError:
    return subprocess.CalledProcessError(
        128, ["git", "init"], output="", stderr="fatal: something"
    )


def test_blocked_git_called_process_error_is_lane_failure() -> None:
    assert is_lane_git_failure(_git_error(), True) is True


def test_git_exe_path_argv0_is_lane_failure() -> None:
    exc = subprocess.CalledProcessError(1, ["C:/Program Files/Git/cmd/GIT.EXE", "commit"])
    assert is_lane_git_failure(exc, True) is True


def test_not_blocked_is_not_lane_failure() -> None:
    assert is_lane_git_failure(_git_error(), False) is False


def test_non_git_argv_is_not_lane_failure() -> None:
    exc = subprocess.CalledProcessError(1, ["python", "-c", "pass"], stderr="boom")
    assert is_lane_git_failure(exc, True) is False


def test_assertion_error_is_not_lane_failure() -> None:
    assert is_lane_git_failure(AssertionError("nope"), True) is False


_COMPLETED_GIT_CWD_ASSERT = (
    "assert 128 == 0\n +  where 128 = CompletedProcess(args=['git', 'init', '-q'], "
    "returncode=128, stdout='', stderr='fatal: unable to get current working "
    "directory: Permission denied\\n').returncode"
)


def test_completed_process_cwd_assertion_blocked_is_lane_failure() -> None:
    assert is_lane_git_failure(AssertionError(_COMPLETED_GIT_CWD_ASSERT), True) is True


def test_completed_process_cwd_assertion_not_blocked_is_not_lane_failure() -> None:
    assert is_lane_git_failure(AssertionError(_COMPLETED_GIT_CWD_ASSERT), False) is False


def test_completed_process_assertion_without_marker_is_not_lane_failure() -> None:
    exc = AssertionError(
        "assert 1 == 0\n +  where 1 = CompletedProcess(args=['git', 'status'], "
        "returncode=1, stdout='', stderr='fatal: not a git repository').returncode"
    )
    assert is_lane_git_failure(exc, True) is False


def test_marker_assertion_without_completed_process_is_not_lane_failure() -> None:
    exc = AssertionError(f"unable to get {NATIVE_GIT_CWD_BLOCKED_MARKER}: Permission denied")
    assert is_lane_git_failure(exc, True) is False


def test_git_error_wrapped_as_cause_is_lane_failure() -> None:
    try:
        try:
            raise _git_error()
        except subprocess.CalledProcessError as inner:
            raise RuntimeError("fixture failed") from inner
    except RuntimeError as outer:
        assert is_lane_git_failure(outer, True) is True


def test_git_error_as_context_is_lane_failure() -> None:
    try:
        try:
            raise _git_error()
        except subprocess.CalledProcessError:
            raise ValueError("while handling")  # noqa: B904
    except ValueError as outer:
        assert is_lane_git_failure(outer, True) is True


def test_marker_in_stderr_with_non_git_argv_is_lane_failure() -> None:
    exc = subprocess.CalledProcessError(
        128,
        ["wrapper", "run"],
        stderr=f"fatal: unable to get {NATIVE_GIT_CWD_BLOCKED_MARKER}: No such file",
    )
    assert is_lane_git_failure(exc, True) is True


def test_marker_in_bytes_output_with_non_git_argv_is_lane_failure() -> None:
    exc = subprocess.CalledProcessError(
        128, ["wrapper"], output=f"Unable to read {NATIVE_GIT_CWD_BLOCKED_MARKER}".encode()
    )
    assert is_lane_git_failure(exc, True) is True


def test_marker_case_insensitive_but_still_requires_blocked() -> None:
    exc = subprocess.CalledProcessError(
        128, ["wrapper"], stderr="Unable to get CURRENT WORKING DIRECTORY"
    )
    assert is_lane_git_failure(exc, True) is True
    assert is_lane_git_failure(exc, False) is False


def test_string_command_line_argv0_is_git() -> None:
    exc = subprocess.CalledProcessError(128, "git init", stderr="fatal: other")
    assert is_lane_git_failure(exc, True) is True
    quoted = subprocess.CalledProcessError(1, '"C:/Program Files/Git/cmd/git.exe" commit')
    assert is_lane_git_failure(quoted, True) is True
    other = subprocess.CalledProcessError(1, "python -c pass", stderr="boom")
    assert is_lane_git_failure(other, True) is False


_WRAPPED_GIT_CWD_MESSAGE = (
    "git init --bare failed (128): fatal: unable to get current working "
    "directory: Permission denied"
)


def test_wrapped_git_cwd_fatal_text_blocked_is_lane_failure() -> None:
    assert is_lane_git_failure(RuntimeError(_WRAPPED_GIT_CWD_MESSAGE), True) is True


def test_wrapped_git_cwd_fatal_text_not_blocked_is_not_lane_failure() -> None:
    assert is_lane_git_failure(RuntimeError(_WRAPPED_GIT_CWD_MESSAGE), False) is False


def test_unrelated_runtime_error_is_not_lane_failure() -> None:
    assert is_lane_git_failure(RuntimeError("fixture failed"), True) is False


def test_fatal_cwd_text_is_found_case_insensitively_in_the_chain() -> None:
    outer = ValueError("setup failed")
    outer.__cause__ = RuntimeError(_WRAPPED_GIT_CWD_MESSAGE.upper())
    assert is_lane_git_failure(outer, True) is True
    assert is_lane_git_failure(outer, False) is False


def test_lane_git_hook_keeps_symlink_skip_hook(pytestconfig) -> None:
    hook = pytestconfig.pluginmanager.hook.pytest_runtest_makereport
    names = {impl.function.__name__ for impl in hook.get_hookimpls()}
    assert {"pytest_runtest_makereport", "pytest_lane_git_failure_makereport"} <= names
