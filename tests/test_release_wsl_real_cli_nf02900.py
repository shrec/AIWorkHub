"""NF-2026-02900: the release cut's WSL suite never starts a real provider CLI.

In WSL a CLI name can resolve to the Windows one through interop, and a test that
reached the OpenCode models probe started a real Claude Code session with the prompt
"models". Every WSL pytest command of the cut therefore finds failing shims of those
names first on PATH. Checked on the generated command, so no WSL is needed; the one
test that runs the wrapper needs a POSIX ``sh`` and skips elsewhere.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

from aiworkhub import runtime_adapters
from test_release_cut import (
    PASSED_ALONE,
    VERSION,
    FakeRunner,
    WSL_FAILURE,
    WSL_NODE,
    _cut,
    _full_then_alone,
    _guarded,
    _repo,
    release_cut,
)

SHIM_DIR = f"/tmp/aiworkhub-release-{VERSION}-shims"


def _wrapper(command: list[str]) -> tuple[str, str, list[str]]:
    """The wrapper's script and shim directory, and the command it execs."""

    assert command[:2] == ["sh", "-c"] and command[3] == "sh", command
    return command[2], command[4], command[5:]


def _shim_names(script: str) -> list[str]:
    found = re.search(r"for n in ([^;]+); do ", script)
    assert found is not None, script
    return shlex.split(found.group(1))


def _shim_lines(script: str) -> list[str]:
    """What the script's printf writes into each shim."""

    _, _, rest = script.partition("printf '%s\\n' ")
    lines, separator, _ = rest.partition(' > "$d/$n"')
    assert separator, script
    return shlex.split(lines)


def test_the_full_wsl_run_and_its_serial_rerun_both_start_behind_the_shims(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    runner = FakeRunner(root, {"wsl pytest": _full_then_alone(WSL_FAILURE, PASSED_ALONE)})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 0, summary["reason"]
    full, rerun = (_guarded(argv)[1] for argv in runner.argv_of("wsl pytest"))
    for command, selected in ((full, "tests"), (rerun, WSL_NODE)):
        script, directory, inner = _wrapper(command)
        assert directory == SHIM_DIR
        assert script.endswith('PATH="$d:$PATH"; export PATH; exec "$@"')
        # The suite itself is what it was: interpreter, selection, one basetemp.
        assert inner[:5] == ["env", "PYTHONPATH=src", "python3", "-m", "pytest"]
        assert inner[-1] == selected
        assert f"--basetemp=/tmp/aiworkhub-release-{VERSION}" in inner
    assert _wrapper(full)[0] == _wrapper(rerun)[0]
    # The stall watcher still reads pytest's own tokens out of the guarded script.
    argv = runner.argv_of("wsl pytest")[0]
    assert release_cut._pytest_basetemp(argv) == f"/tmp/aiworkhub-release-{VERSION}"
    # Both clears remove the shims with the tree, before and after the run.
    clears = [
        _guarded(call.argv)[1]
        for call in runner.calls
        if call.argv[:4] == ("wsl", "-e", "sh", "-c") and _guarded(call.argv)[1][0] == "rm"
    ]
    assert len(clears) == 2 and all(SHIM_DIR in clear for clear in clears)
    # Only the WSL suite is shimmed: the host suite and every other command are not.
    assert runner.argv_of("pytest")[0][:3] == ("python", "-m", "pytest")
    assert sum(SHIM_DIR in " ".join(call.argv) for call in runner.calls) == 4


def test_every_cli_name_the_code_resolves_is_shimmed_and_no_interpreter_is() -> None:
    names = list(release_cut._wsl_shim_names())
    resolved = {
        value for value in runtime_adapters.ADAPTER_EXECUTABLES.values() if value != sys.executable
    }

    assert resolved <= set(names)
    assert {"claude", "codex", "copilot", "kilo", "opencode", "glm", "kimi"} <= set(names)
    assert names == sorted(set(names))
    assert not any(os.sep in name or "/" in name or name.startswith("python") for name in names)


def test_each_shim_names_the_cli_on_stderr_and_exits_non_zero() -> None:
    command = release_cut._wsl_shimmed(PurePosixPath(SHIM_DIR), ("claude", "codex"), ["true"])
    script, directory, inner = _wrapper(command)

    assert (directory, inner) == (SHIM_DIR, ["true"])
    assert _shim_names(script) == ["claude", "codex"]
    shebang, report, stop = _shim_lines(script)
    assert shebang == "#!/bin/sh"
    assert "${0##*/}" in report and "$*" in report and report.endswith(">&2")
    assert stop.startswith("exit ") and int(stop.split()[1]) != 0
    # A shim that cannot be written stops the run with a code pytest never gives a verdict.
    assert script.count(f"|| exit {release_cut.WSL_SHIM_FAILED}") == 2
    assert release_cut.WSL_SHIM_FAILED not in (
        0,
        *release_cut.PYTEST_VERDICT_EXITS,
        *release_cut.STALE_NODE_EXITS,
    )


def test_the_dry_run_plan_shows_the_shims(tmp_path: Path) -> None:
    code, summary, lines, _ = _cut(_repo(tmp_path), "--dry-run")

    assert code == 0, summary["reason"]
    (plan,) = [line for line in lines if line.split()[:2] == ["plan", "wsl_tests:"]]
    assert SHIM_DIR in plan and "opencode" in plan and "exec" in plan


def test_a_shim_that_cannot_be_written_fails_the_step_by_name_without_a_rerun(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    refused = release_cut.Completed(release_cut.WSL_SHIM_FAILED, "", "mkdir: cannot create\n")
    runner = FakeRunner(root, {"wsl pytest": refused})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 1 and summary["failed_step"] == "wsl_tests"
    assert f"could not be written to {SHIM_DIR}" in summary["reason"]
    assert "mkdir: cannot create" in summary["reason"]
    assert len(runner.argv_of("wsl pytest")) == 1


@pytest.mark.skipif(
    os.name != "posix" or shutil.which("sh") is None, reason="needs a POSIX sh"
)
def test_a_cli_started_behind_the_wrapper_is_the_failing_shim(tmp_path: Path) -> None:
    directory = tmp_path / "shims"
    command = release_cut._wsl_shimmed(
        PurePosixPath(directory.as_posix()),
        release_cut._wsl_shim_names(),
        ["sh", "-c", "command -v claude; claude models"],
    )

    done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)

    assert done.returncode != 0
    assert done.stdout.strip() == f"{directory.as_posix()}/claude"
    assert "tried to start the real CLI claude models" in done.stderr
