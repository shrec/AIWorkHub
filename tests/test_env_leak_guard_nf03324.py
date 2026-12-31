"""NF-2026-03324: a test that leaves a forced environment variable changed fails by its own name.

Each case runs pytest in a child process over a copy of tests/conftest.py, so the guard runs
exactly as the suite runs it, while this process's environment stays untouched.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import aiworkhub

CONFTEST = Path(__file__).with_name("conftest.py")
TOOLCHAINS = os.path.join(tempfile.gettempdir(), "aiworkhub-tests-no-machine-toolchains", "toolchains.json")

CHILD_TESTS = '''
import os
import tempfile
import threading
import time

TOOLCHAINS = os.path.join(tempfile.gettempdir(), "aiworkhub-tests-no-machine-toolchains", "toolchains.json")


def test_a_first_is_not_reported():
    assert os.environ["AIWORKHUB_TOOLCHAINS_FILE"] == TOOLCHAINS
    assert os.environ["AIWORKHUB_MAX_PROCESSES"] == "8"


def test_b_deletes_a_forced_variable():
    del os.environ["AIWORKHUB_TOOLCHAINS_FILE"]


def test_c_sees_the_forced_value_again():
    assert os.environ["AIWORKHUB_TOOLCHAINS_FILE"] == TOOLCHAINS


def test_d_monkeypatch_changes_are_undone_and_pass(monkeypatch):
    monkeypatch.setenv("AIWORKHUB_HOST_HEAVY_SLOT_HELD", "0")
    monkeypatch.delenv("AIWORKHUB_TOOLCHAINS_FILE")
    monkeypatch.setenv("AIWORKHUB_MAX_PROCESSES", "2")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", "/elsewhere")


def test_e_leaves_a_cleanup_thread():
    threading.Thread(target=time.sleep, args=(1,), name="aiworkhub-storage-retention", daemon=True).start()


def test_f_does_not_meet_that_thread():
    assert "aiworkhub-storage-retention" not in {thread.name for thread in threading.enumerate()}


def test_z_last_is_not_reported():
    assert os.environ["AIWORKHUB_MAX_PROCESSES"] == "8"
'''

CHILD_CASES = {
    "test_a_first_is_not_reported",
    "test_b_deletes_a_forced_variable",
    "test_c_sees_the_forced_value_again",
    "test_d_monkeypatch_changes_are_undone_and_pass",
    "test_e_leaves_a_cleanup_thread",
    "test_f_does_not_meet_that_thread",
    "test_z_last_is_not_reported",
}


def _run_child(tmp_path: Path, extra_args: list[str]) -> tuple[subprocess.CompletedProcess, dict]:
    (tmp_path / "conftest.py").write_text(CONFTEST.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_child.py").write_text(CHILD_TESTS, encoding="utf-8")
    junit = tmp_path / "junit.xml"
    # The child sets up its own session pins: inherited values of the pinned names would hide them.
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith("PYTEST_")
        and name not in {"AIWORKHUB_MAX_PROCESSES", "GIT_CEILING_DIRECTORIES"}
    }
    src = str(Path(aiworkhub.__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(p for p in (src, os.environ.get("PYTHONPATH", "")) if p)
    argv = [
        sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
        "--junitxml", str(junit), *extra_args, "test_child.py",
    ]
    done = subprocess.run(argv, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300)
    cases = {case.get("name"): case for case in ET.parse(junit).getroot().iter("testcase")}
    return done, cases


@pytest.mark.parametrize("extra_args", [[], ["-n", "1"]], ids=["without-xdist", "with-xdist"])
def test_a_leaked_forced_variable_fails_by_its_own_name_and_the_next_test_sees_it(tmp_path, extra_args):
    if extra_args and importlib.util.find_spec("xdist") is None:
        pytest.skip("pytest-xdist is not installed in this environment")
    done, cases = _run_child(tmp_path, extra_args)
    output = done.stdout + done.stderr

    assert set(cases) == CHILD_CASES, output
    assert done.returncode == 1, output
    # Only the leaking test is reported; the first and last test and the monkeypatch test pass.
    reported = {
        name
        for name, case in cases.items()
        if case.find("error") is not None or case.find("failure") is not None
    }
    assert reported == {"test_b_deletes_a_forced_variable"}, output
    leak = "".join(cases["test_b_deletes_a_forced_variable"].itertext())
    assert "AIWORKHUB_TOOLCHAINS_FILE" in leak, leak
    assert "is <unset> after" in leak, leak
    assert "was " + repr(TOOLCHAINS) in leak, leak
