"""NF-2026-02756: accept_neighbour_tests stays the facade of the evidence/runner split.

The evidence (phase 2.1) and runner (phase 2.2) code moved to
``neighbour_evidence`` and ``neighbour_runner``. Every moved name must be the very
same object on the facade, a monkeypatch on the facade must still intercept the
moved code's calls (the rule both new module docstrings state), and the two new
modules must import in a fresh interpreter without an import cycle.
"""

from __future__ import annotations

import inspect
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import neighbour_evidence, neighbour_runner

EVIDENCE_NAMES = (
    "MAX_REPORTED_FAILURES",
    "_digest_entries",
    "_environment_cause",
    "_environment_suspects",
    "_failed_tests",
    "_failure_kind",
    "_fit_detail",
    "_node_reasons",
    "_output_tail",
    "_outside_tree",
    "_refusal",
    "finalization_neighbour_refusal",
    "red_neighbour_view",
)
RUNNER_NAMES = (
    "_attempt",
    "_base_red",
    "_digest_has_clipped_test",
    "_env_skipped_only",
    "_environment_only_failure",
    "_neighbour_config_args",
    "_rerun_nodes",
    "_rerun_plan",
    "_run_selection",
    "_stage_budget_spent",
    "neighbour_command",
    "neighbour_width",
    "run_neighbour_tests",
)
_SRC = Path(__file__).resolve().parents[1] / "src"
_IMPORT_TIMEOUT_SECONDS = 300


@pytest.mark.parametrize("name", EVIDENCE_NAMES)
def test_evidence_name_is_the_facade_name(name: str) -> None:
    assert getattr(neighbours, name) is getattr(neighbour_evidence, name)


@pytest.mark.parametrize("name", RUNNER_NAMES)
def test_runner_name_is_the_facade_name(name: str) -> None:
    assert getattr(neighbours, name) is getattr(neighbour_runner, name)


@pytest.mark.parametrize("module", [neighbour_evidence, neighbour_runner])
def test_every_split_definition_is_reexported_by_the_facade(module: Any) -> None:
    defined = sorted(
        name
        for name, value in vars(module).items()
        if (inspect.isfunction(value) or inspect.isclass(value))
        and value.__module__ == module.__name__
    )
    listed = EVIDENCE_NAMES if module is neighbour_evidence else RUNNER_NAMES
    assert set(defined) <= set(listed)
    for name in defined:
        assert getattr(neighbours, name, None) is getattr(module, name), name


def test_split_modules_stay_under_the_module_size_bound() -> None:
    for module in (neighbour_evidence, neighbour_runner):
        lines = Path(str(module.__file__)).read_text(encoding="utf-8").splitlines()
        assert len(lines) < 1000, module.__name__


def test_facade_patch_intercepts_a_runner_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(neighbours, "neighbour_width", lambda tests: 7)
    command = neighbour_runner.neighbour_command(["tests/test_x.py"])
    assert command.startswith("python -m pytest -n 7 -rfEs ")
    assert neighbours.neighbour_command(["tests/test_x.py"]) == command


def test_facade_patch_of_a_constant_intercepts_the_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(neighbours, "MAX_BASE_RED_NODES", 0)

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("over the base-red cap: nothing may run")

    assert neighbour_runner._base_red(
        ["tests/test_x.py::test_a"], {}, run=refuse, workspace=None, route_metadata={},
        clock=refuse, base_workspace=refuse,
    ) == (None, "over_max_base_red_nodes:1")


def test_facade_patch_intercepts_an_evidence_call(monkeypatch: pytest.MonkeyPatch) -> None:
    line = "FAILED tests/test_x.py::test_a - boom"
    monkeypatch.setattr(
        neighbours, "_digest_entries", lambda row: ([("tests/test_x.py::test_a", line)], 0)
    )
    assert neighbour_evidence._failed_tests([{}]) == (["tests/test_x.py::test_a"], line)
    assert neighbour_evidence._node_reasons([{}], ["tests/test_x.py::test_a"]) == {
        "tests/test_x.py::test_a": "boom"
    }


def test_split_modules_import_in_a_fresh_interpreter() -> None:
    code = (
        "import aiworkhub.neighbour_runner, aiworkhub.neighbour_evidence\n"
        "import aiworkhub\n"
        "print(aiworkhub.__file__)\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(_SRC), env.get("PYTHONPATH", "")) if part
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(_SRC.parent),
        env=env,
        capture_output=True,
        text=True,
        timeout=_IMPORT_TIMEOUT_SECONDS,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    loaded = Path(result.stdout.strip().splitlines()[-1]).resolve()
    assert loaded.is_relative_to(_SRC.resolve())
