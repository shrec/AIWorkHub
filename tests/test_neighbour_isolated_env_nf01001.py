"""NF-2026-01001: neighbour runs pin the tree's pytest config; refusals name causes.

Measured (nf01044_r2): 22 neighbour tests failed only in the isolated union tree
under ``.aiworkhub/runtime/worktrees`` and passed on the canonical host. The
nested ``python -m pytest`` stated no rootdir or config, so pytest walked up out
of the tree and adopted the ENCLOSING checkout's pyproject; and a ``tmp_path``
under a ``.aiworkhub`` component was refused ``forbidden_component``. The
command now pins ``--rootdir=. --config-file=pyproject.toml`` (relative, so the
candidate, rerun and base commands stay identical), and a refusal marks such a
red node ``environment_suspect`` -- still blocking -- with ``failed_count`` and
``failed_omitted`` beside the real node ids it lists.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub.worker_workspace import WorkspaceError

PIN = "--rootdir=. --config-file=pyproject.toml"
TEST_FILE = "tests/test_neighbour_x.py"
NODE_A = f"{TEST_FILE}::test_a"
NODE_B = f"{TEST_FILE}::test_b"
CARD: dict[str, Any] = {"task_id": "nf01001", "validation": ["x"], "allowed_writes": []}
SELECTION = neighbours.NeighbourSelection(tests=(TEST_FILE,), reason="", limit=12)


# --- (a) the command pins the tree's own rootdir and config -------------------


@pytest.mark.parametrize("serial", [False, True])
def test_neighbour_command_pins_rootdir_and_config_relative_to_the_tree(serial: bool) -> None:
    command = neighbours.neighbour_command([TEST_FILE, NODE_A], serial=serial)
    assert neighbours.NEIGHBOUR_CONFIG_ARGS == PIN
    assert f" -rfEs {PIN} " in command
    assert command.count(" -n ") == 1 and command.endswith(" -q")
    # Relative only: no host path, so candidate and base commands are byte-identical.
    assert "\\" not in PIN and ":" not in PIN and " /" not in PIN


def _child_env() -> dict[str, str]:
    # The parent's addopts/plugins (a --basetemp among them) never reach the child.
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_child(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *argv[1:], "-p", "no:cacheprovider"],
        cwd=cwd, env=_child_env(), capture_output=True, text=True,
        check=False, shell=False, timeout=300,
    )


def test_enclosing_pyproject_is_not_adopted_by_the_nested_run(tmp_path: Path) -> None:
    # The isolated tree's pyproject has no pytest table, so an unpinned run walks
    # up and adopts the enclosing checkout's -- whose addopts break the run.
    outer = tmp_path / "outer"
    tree = outer / "tree"
    (tree / "tests").mkdir(parents=True)
    (outer / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = "--nf01001-enclosing-config-adopted"\n',
        encoding="utf-8",
    )
    (tree / "pyproject.toml").write_text('[project]\nname = "tree"\n', encoding="utf-8")
    (tree / "tests" / "test_probe.py").write_text("def test_ok():\n    pass\n", encoding="utf-8")

    pinned = neighbours.neighbour_command(["tests/test_probe.py"], serial=True).split()
    unpinned = [token for token in pinned if token not in PIN.split()]
    assert unpinned != pinned

    before = _run_child(unpinned, tree)
    assert before.returncode != 0
    assert "nf01001-enclosing-config-adopted" in before.stdout + before.stderr

    after = _run_child(pinned, tree)
    assert after.returncode == 0, after.stdout + after.stderr


# --- (b) environment causes are named, and still block -----------------------


def _red(*lines: str, totals: str = "") -> dict[str, Any]:
    text = "\n".join([*lines, totals] if totals else lines)
    return {"command": "c", "returncode": 1, "timed_out": False, "stdout_tail": text}


_GREEN = {"command": "c", "returncode": 0, "timed_out": False, "stdout_tail": "1 passed"}


def _detail(error: WorkspaceError | pytest.ExceptionInfo[WorkspaceError]) -> dict[str, Any]:
    text = str(error.value if isinstance(error, pytest.ExceptionInfo) else error)
    assert text.startswith(neighbours.NEIGHBOUR_FAILURE_PREFIX)
    return json.loads(text[len(neighbours.NEIGHBOUR_FAILURE_PREFIX) :])


FORBIDDEN = (
    f"FAILED {NODE_A} - ValueError: read_root_refused:forbidden_component:"
    "D:/hub/.aiworkhub/runtime/worktrees/w/home/b/test_a0"
)


def test_forbidden_component_marks_only_the_naming_node_suspect() -> None:
    rows = [_red(FORBIDDEN, f"FAILED {NODE_B} - AssertionError: real")]

    detail = _detail(neighbours._refusal([TEST_FILE], rows, ""))

    assert detail["environment_suspect"] is True
    assert detail["environment_cause"] == "forbidden_component"
    assert detail["environment_suspect_nodes"] == [NODE_A]
    assert detail["environment_suspect_scope"] == "node"
    assert detail["failed"] == [NODE_A, NODE_B]
    assert "forbidden_component" in detail["output_tail"]


def test_a_red_node_without_an_environment_cause_is_not_suspect() -> None:
    detail = _detail(neighbours._refusal([TEST_FILE], [_red(f"FAILED {NODE_B} - boom")], ""))
    assert "environment_suspect" not in detail
    assert "environment_suspect_nodes" not in detail


@pytest.mark.parametrize("key", ["rootdir", "configfile", "inifile"])
def test_a_config_outside_the_tree_marks_every_node_of_that_row(key: str) -> None:
    tree = "D:/hub/.aiworkhub/runtime/worktrees/r1/worktree"
    rows = [
        _red(
            f"FAILED {NODE_A} - boom",
            f"FAILED {NODE_B} - bang",
            f"  {key}: D:\\hub\\pyproject.toml",
        )
    ]

    detail = _detail(neighbours._refusal([TEST_FILE], rows, "", tree=tree))

    assert detail["environment_suspect"] is True
    assert detail["environment_cause"].startswith(f"{key}_outside_tree:")
    assert detail["environment_suspect_nodes"] == [NODE_A, NODE_B]
    assert f"{key}: D:\\hub\\pyproject.toml" in detail["output_tail"]


@pytest.mark.parametrize(
    ("tree", "line"),
    [
        ("D:/hub/wt/r1/worktree", "rootdir: D:\\hub\\wt\\r1\\worktree"),
        ("D:/hub/wt/r1/worktree", "configfile: pyproject.toml"),
        ("/srv/wt/r1/worktree", "rootdir: /srv/wt/r1/worktree/sub"),
        ("/srv/wt/r1/worktree", "rootdir: /srv/wt/r1/worktree-other"),
        (None, "rootdir: /elsewhere"),
    ],
    ids=["tree_itself", "relative_configfile", "beneath_tree", "sibling_prefix", "unknown"],
)
def test_only_a_config_outside_a_known_tree_is_suspect(tree: str | None, line: str) -> None:
    rows = [_red(f"FAILED {NODE_A} - boom", line)]
    detail = _detail(neighbours._refusal([TEST_FILE], rows, "", tree=tree))
    outside = line.endswith("-other")
    assert detail.get("environment_suspect", False) is outside


class _Runner:
    """Union rows in call order; the base workspace always gets ``base``."""

    def __init__(self, union: list[list[dict[str, Any]]], base: list[dict[str, Any]]) -> None:
        self.union, self.base = list(union), base
        self.commands: list[tuple[Any, str]] = []

    def __call__(
        self, workspace: Any, authority: Mapping[str, Any], route: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        self.commands.append((workspace, authority["validation"][0]))
        return self.base if workspace == "base" else self.union.pop(0)


@contextmanager
def _base(workspace: Any, card: Mapping[str, Any]) -> Iterator[str]:
    yield "base"


def test_a_suspect_node_green_on_the_base_still_refuses_and_says_so(tmp_path: Path) -> None:
    # A real tree with its own pyproject, so the tree-derived pin is the historical one.
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "tree"\n', encoding="utf-8")
    union = SimpleNamespace(path=str(tmp_path))
    runner = _Runner([[_red(FORBIDDEN)], [_red(FORBIDDEN)]], [_GREEN])

    with pytest.raises(WorkspaceError) as refused:
        neighbours.run_neighbour_tests(
            SELECTION, CARD, run=runner, workspace=union, route_metadata={}, base_workspace=_base
        )

    detail = _detail(refused)
    assert detail["environment_suspect"] is True
    assert detail["environment_suspect_nodes"] == [NODE_A]
    assert detail["failed"] == [NODE_A]
    assert detail["base_red_refused"] == f"base_green:{NODE_A}"
    # Candidate, rerun and base commands all carry the same relative pin.
    assert all(PIN in command for _workspace, command in runner.commands)
    assert runner.commands[1][1] == runner.commands[2][1]


def test_a_suspect_node_red_on_the_base_stays_base_red() -> None:
    runner = _Runner([[_red(FORBIDDEN)], [_red(FORBIDDEN)]], [_red(FORBIDDEN)])

    evidence = neighbours.run_neighbour_tests(
        SELECTION, CARD, run=runner, workspace="union", route_metadata={}, base_workspace=_base
    )

    assert evidence["base_red"]["nodes"] == [NODE_A]
    assert evidence["base_red"]["command"] == neighbours.neighbour_command([NODE_A], serial=True)


# --- (c) failed_count, omitted count and real node ids ------------------------


def test_refusal_counts_every_failure_and_lists_only_real_node_ids() -> None:
    count = neighbours.MAX_REPORTED_FAILURES + 5
    nodes = [f"{TEST_FILE}::test_{index:03d}" for index in range(count)]
    lines = [f"FAILED {node} - boom" for node in nodes]
    lines.append("FAILED not-a-node-id - garbage")
    rows = [_red(*lines, totals=f"==== {count + 1} failed in 1.00s ====")]

    detail = _detail(neighbours._refusal([TEST_FILE], rows, ""))

    assert detail["failed"] == nodes[: neighbours.MAX_REPORTED_FAILURES]
    assert detail["failed_count"] == count + 1
    assert detail["failed_omitted"] == count + 1 - neighbours.MAX_REPORTED_FAILURES
    assert all(neighbours._REPORTED_NODE.fullmatch(node) for node in detail["failed"])
    assert "not-a-node-id" not in detail["failed"]


def test_the_totals_line_raises_the_count_above_the_parsed_names() -> None:
    rows = [_red(f"FAILED {NODE_A} - boom", totals="==== 7 failed, 2 errors in 3.00s ====")]
    detail = _detail(neighbours._refusal([TEST_FILE], rows, ""))
    assert detail["failed"] == [NODE_A]
    assert (detail["failed_count"], detail["failed_omitted"]) == (9, 8)


def test_rerun_nodes_are_counted_when_the_rerun_names_none() -> None:
    detail = _detail(
        neighbours._refusal(
            [TEST_FILE], [], "validation_environment_blocked:x",
            default_failed=[NODE_A, NODE_B, "bogus"],
        )
    )
    assert detail["failed"] == [NODE_A, NODE_B]
    assert detail["failed_count"] == 3
    assert detail["failed_omitted"] == 1


def test_trimming_long_ids_keeps_the_omitted_count_and_suspects_consistent() -> None:
    long_nodes = [
        f"{TEST_FILE}::test_{index}_" + "x" * 400
        for index in range(neighbours.MAX_REPORTED_FAILURES)
    ]
    rows = [_red(*(f"FAILED {node} - forbidden_component" for node in long_nodes))]

    text = str(neighbours._refusal([TEST_FILE], rows, ""))
    detail = _detail(WorkspaceError(text))

    assert len(text) <= len(neighbours.NEIGHBOUR_FAILURE_PREFIX) + 4000
    assert 1 <= len(detail["failed"]) < len(long_nodes)
    assert detail["failed_count"] == len(long_nodes)
    assert detail["failed_omitted"] == len(long_nodes) - len(detail["failed"])
    # The suspect list is trimmed on its own, in step, and never emptied.
    suspects = detail["environment_suspect_nodes"]
    assert len(suspects) == len(detail["failed"])
    assert set(suspects) <= set(long_nodes)


# --- rework: the pin follows the tree's own config file -----------------------


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ((), "--rootdir=."),
        (("pytest.ini", "pyproject.toml"), "--rootdir=. --config-file=pytest.ini"),
        (("setup.cfg",), "--rootdir=. --config-file=setup.cfg"),
        (("pyproject.toml",), PIN),
    ],
    ids=["no_config", "pytest_ini_wins", "setup_cfg_only", "pyproject_only"],
)
def test_the_pin_names_the_first_config_file_the_tree_has(
    tmp_path: Path, files: tuple[str, ...], expected: str
) -> None:
    for name in files:
        (tmp_path / name).write_text("", encoding="utf-8")

    command = neighbours.neighbour_command([TEST_FILE], serial=True, tree=tmp_path)

    assert f" -rfEs {expected} {TEST_FILE} -q" in command
    if not files:
        assert "--config-file" not in command
    # Without a tree the historical pin stays byte-identical.
    assert neighbours.neighbour_command([TEST_FILE], serial=True) == command.replace(
        f" {expected} ", f" {PIN} "
    )


def test_a_suspect_beyond_the_reported_cap_is_still_listed() -> None:
    cap = neighbours.MAX_REPORTED_FAILURES
    plain = [f"{TEST_FILE}::test_{index:03d}" for index in range(cap)]
    suspect = f"{TEST_FILE}::test_zzz_suspect"
    rows = [
        _red(
            *(f"FAILED {node} - AssertionError: real" for node in plain),
            f"FAILED {suspect} - ValueError: forbidden_component:/x/.aiworkhub/t",
        )
    ]

    detail = _detail(neighbours._refusal([TEST_FILE], rows, ""))

    assert detail["failed"] == plain
    assert detail["failed_omitted"] == 1
    assert detail["environment_suspect"] is True
    assert detail["environment_suspect_nodes"] == [suspect]
    assert detail["environment_suspect_scope"] == "node"


def test_the_scope_is_row_when_only_the_row_text_names_the_cause() -> None:
    rows = [
        _red(
            f"FAILED {NODE_A} - boom",
            f"FAILED {NODE_B} - bang",
            "E   ValueError: read_root_refused:forbidden_component:/x/.aiworkhub/t",
        )
    ]

    detail = _detail(neighbours._refusal([TEST_FILE], rows, ""))

    assert detail["environment_suspect"] is True
    assert detail["environment_suspect_scope"] == "row"
    assert detail["environment_suspect_nodes"] == [NODE_A, NODE_B]
