"""tests/conftest.py: a run that names files collects those files and nothing else.

pytest re-collects the parent directory once per named file; the conftest hook keeps
that from costing one full directory listing of test modules per argument.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import conftest

_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("args", "ignored"),
    [
        (["tests/test_a.py", "tests/test_b.py::test_x"], True),
        (["tests"], None),
        (["tests/test_a.py", "tests"], None),
        (["tests/missing.py"], None),
        ([], None),
    ],
)
def test_other_files_are_skipped_only_when_every_argument_names_a_file(
    tmp_path: Path, args: list[str], ignored: bool | None
) -> None:
    (tmp_path / "tests").mkdir()
    for name in ("test_a.py", "test_b.py", "test_other.py"):
        (tmp_path / "tests" / name).write_text("", encoding="utf-8")
    config = SimpleNamespace(
        args=args, invocation_params=SimpleNamespace(dir=tmp_path), stash=pytest.Stash()
    )
    for _ in range(2):  # computed once, then read from the stash
        assert conftest.pytest_ignore_collect(tmp_path / "tests/test_other.py", config) is ignored


def test_a_real_run_still_collects_every_named_file(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")  # its own rootdir
    (tests / "conftest.py").write_bytes((_ROOT / "tests" / "conftest.py").read_bytes())
    for name in ("a", "b", "other"):
        (tests / f"test_{name}.py").write_text(
            f"def test_{name}():\n    pass\n", encoding="utf-8"
        )
    env = {**os.environ, "PYTHONPATH": str(_ROOT / "src")}
    env.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
         "tests/test_b.py::test_b", "tests/test_a.py"],
        cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    collected = [line for line in result.stdout.splitlines() if "::" in line]
    assert collected == ["tests/test_b.py::test_b", "tests/test_a.py::test_a"], result.stderr
