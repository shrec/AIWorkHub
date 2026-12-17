"""NF-2026-02787: accept_neighbour_tests stays the facade of the selection split.

The selection code (phase 1) moved to ``neighbour_select``. Every moved name must be
the very same object on the facade, a monkeypatch on the facade must still intercept
the calls the moved code makes (the rule the module docstring states), both import
orders must load without an import cycle, and the facade must have shrunk.
"""

from __future__ import annotations

import inspect
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import neighbour_select

# The names the contract moves, plus the constants and helpers only selection reads.
MOVED_NAMES = (
    "NeighbourSelection",
    "select_neighbour_tests",
    "_select",
    "_apply_dev_budget",
    "_impact_lane",
    "_with_referencing",
    "_with_reach",
    "_direct_importers",
    "_with_primary_tests",
    "_with_contract_gates",
    "CONTRACT_TIER_RULES",
    "ContractTierRule",
    "_tier_trigger",
    "TierRuleError",
    "validate_declared_tier_rules",
    "declared_tier_rules",
    "glob_matches",
    "_segment_matches",
    "_under_any_root",
    "_valid_root_glob",
    "_valid_declared_test",
    "MAX_REFERENCING_TESTS",
    "REFERENCING_SCAN_MAX_BYTES",
    "DEV_NEIGHBOUR_BUDGET_FILES",
    "MAX_IMPACT_COMMAND_CHARS",
    "MAX_NEIGHBOUR_TESTS",
    "DEFAULT_NEIGHBOUR_LIMIT",
    "DEV_BUDGET_PREFIX",
    "INVARIANT_TESTS",
    "CONTRACT_GATE_TEST",
    "CONTRACT_GATE_MODULES",
    "CONTRACT_TIER_PREFIX",
    "TIER_TRIGGER_CHANGED",
    "TIER_TRIGGER_NEW_RELATIVE_IMPORT",
    "TIER_TRIGGER_ADDED_TEST",
    "TIER_TRIGGER_TREE_INVENTORY",
    "REFERENCING_SCAN_FAILED",
    "LANE_IMPACT_MAP",
    "LANE_STRUCTURAL",
    "MAP_DECIDES_REASON",
    "PRIMARY_TEST_PREFIX",
    "MAX_DECLARED_TIER_RULES",
    "MAX_DECLARED_ROOTS",
    "MAX_DECLARED_TESTS",
    "MAX_ROOT_GLOB_CHARS",
    "_UNMAPPED_MARK",
    "_UNMAPPED_FALLBACK_ANSWERED",
    "_BUDGET_TIER_CHANGED",
    "_BUDGET_TIER_REACH",
    "_BUDGET_TIER_INVARIANT",
    "_BUDGET_TIER_RANKED",
    "_TIER_RULE_NAME",
    "_TIER_RULE_KEYS",
    "_GLOB_SEGMENT",
)
# accept_neighbour_tests.py's line count before the extraction.
FACADE_LINES_BEFORE = 3937
_SRC = Path(__file__).resolve().parents[1] / "src"
_IMPORT_TIMEOUT_SECONDS = 300


@pytest.mark.parametrize("name", MOVED_NAMES)
def test_moved_name_is_the_facade_name(name: str) -> None:
    assert name in vars(neighbour_select), name
    assert getattr(neighbours, name) is getattr(neighbour_select, name)


def test_every_select_definition_is_reexported_by_the_facade() -> None:
    defined = sorted(
        name
        for name, value in vars(neighbour_select).items()
        if (inspect.isfunction(value) or inspect.isclass(value))
        and value.__module__ == neighbour_select.__name__
    )
    assert set(defined) <= set(MOVED_NAMES)
    for name in defined:
        assert getattr(neighbours, name, None) is getattr(neighbour_select, name), name


def _impact(tests: tuple[str, ...]) -> Any:
    return neighbour_select.NeighbourSelection(
        tests=tests, reason="", limit=neighbour_select.DEFAULT_NEIGHBOUR_LIMIT,
        related_count=len(tests), lane=neighbour_select.LANE_IMPACT_MAP,
        lane_reason="impact_map_fresh:1",
    )


def test_facade_patches_intercept_the_moved_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tests = ("tests/test_a.py", "tests/test_b.py", "tests/test_c.py")
    monkeypatch.setattr(neighbours, "_impact_lane", lambda *_a, **_k: (_impact(tests), ""))
    monkeypatch.setattr(
        neighbours,
        "_with_contract_gates",
        lambda _root, selection, *_a, **_k: replace(selection, contract_gate_reason="patched"),
    )
    monkeypatch.setattr(neighbours, "DEV_NEIGHBOUR_BUDGET_FILES", 1)

    selection = neighbour_select.select_neighbour_tests(tmp_path, (), ())

    assert selection.lane == neighbour_select.LANE_IMPACT_MAP
    assert selection.contract_gate_reason == "patched"
    assert selection.budget_files == 1
    assert selection.tests == ("tests/test_a.py",)
    assert selection.deferred_tests == ("tests/test_b.py", "tests/test_c.py")


def test_facade_patch_of_select_intercepts_the_structural_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(neighbours, "_impact_lane", lambda *_a, **_k: (None, "stubbed"))
    monkeypatch.setattr(
        neighbours,
        "_select",
        lambda *_a, **_k: neighbour_select.NeighbourSelection(
            tests=("tests/test_a.py",), reason="", limit=1
        ),
    )

    selection = neighbour_select.select_neighbour_tests(tmp_path, (), ())

    assert selection.lane == neighbour_select.LANE_STRUCTURAL
    assert selection.lane_reason == "stubbed"
    assert selection.tests == ("tests/test_a.py",)


@pytest.mark.parametrize(
    "first, second",
    [
        ("aiworkhub.neighbour_select", "aiworkhub.accept_neighbour_tests"),
        ("aiworkhub.accept_neighbour_tests", "aiworkhub.neighbour_select"),
    ],
)
def test_both_import_orders_load_in_a_fresh_interpreter(first: str, second: str) -> None:
    code = (
        f"import {first}\n"
        f"import {second}\n"
        "import aiworkhub.accept_neighbour_tests as facade\n"
        "import aiworkhub.neighbour_select as select\n"
        "assert facade.select_neighbour_tests is select.select_neighbour_tests\n"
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


def test_facade_line_count_dropped() -> None:
    lines = Path(str(neighbours.__file__)).read_text(encoding="utf-8").splitlines()
    assert len(lines) < FACADE_LINES_BEFORE
