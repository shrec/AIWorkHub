"""NF-2026-02598: the neighbour command asks pytest for skip reasons itself.

The lane requests skip reasons only through ``PYTEST_ADDOPTS=-rs``. A
command-line ``-r`` replaces that, so a neighbour command whose ``-r`` lacked
``s`` printed no ``SKIPPED`` lines. The env-skip audit then read every skip as
``skip_reasons_unreadable``, and the accept host route minted an empty argv
that ``parse_host_spec`` always refuses.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import validation_skip_audit

_TEST = """
import pytest


def test_ok():
    pass


@pytest.mark.skip(reason="requires host")
def test_env():
    pass


@pytest.mark.skip(reason="posix only")
def test_os():
    pass
"""


def test_minted_command_prints_every_skip_reason_under_the_lane_addopts(tmp_path: Path) -> None:
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_x.py").write_text(_TEST, encoding="utf-8")
    argv = neighbours.neighbour_command(["test_x.py"], serial=True, tree=tmp_path).split()
    assert argv[:3] == ["python", "-m", "pytest"]
    env = {**os.environ, "PYTEST_ADDOPTS": validation_skip_audit.with_skip_report("")}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *argv[3:]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    scan = validation_skip_audit.scan_environment_skips(result.stdout, 2)
    assert not scan.truncated, result.stdout
    assert [skip["reason"] for skip in scan.skips] == ["requires host"]
    assert scan.paths == ["test_x.py"]
