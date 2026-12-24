"""NF-2026-02162: a changed MCP tool-surface module pins the schema-freeze contract gates.

``tests/test_mcp_contract_gates.py`` drives the standalone ``tests/mcp_*.py`` freeze
scripts as subprocesses, so no call-graph lane links ``server.py`` to them: dfa2ea6d
changed two tool input schemas and was accepted green while that gate went red. The
neighbour selector therefore appends the gate file whenever a tool-surface module is
among the changed paths -- outside the neighbour cap, with a ``contract_gate:`` reason.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours

SERVER = "src/aiworkhub/server.py"
METADATA = "src/aiworkhub/mcp_tool_metadata.py"
ENGINE = "src/tinypkg/engine.py"
GATE = "tests/test_mcp_contract_gates.py"


def _tests_on_disk(root: Path, *paths: str, text: str = "") -> None:
    for relative in paths:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text + "def test_ok():\n    assert True\n", encoding="utf-8")


def _server_importers(root: Path, *paths: str) -> None:
    _tests_on_disk(root, *paths, text="from aiworkhub import server\n\n\n")


def test_changed_server_pins_the_contract_gate_with_a_reason(tmp_path: Path) -> None:
    _tests_on_disk(tmp_path, GATE)
    _server_importers(tmp_path, "tests/test_a.py")
    selection = neighbours.select_neighbour_tests(tmp_path, [SERVER], [])
    assert selection.tests == (GATE, "tests/test_a.py")
    assert selection.contract_gate == (GATE,)
    assert selection.contract_gate_reason == "contract_gate:server.py"
    evidence = selection.evidence()
    assert evidence["contract_gate"] == [GATE]
    assert evidence["contract_gate_reason"] == "contract_gate:server.py"
    assert evidence["omitted"] == 0


def test_every_tool_surface_module_is_a_trigger_and_all_are_named(tmp_path: Path) -> None:
    assert set(neighbours.CONTRACT_GATE_MODULES) == {SERVER, METADATA}
    _tests_on_disk(tmp_path, GATE)
    only_metadata = neighbours.select_neighbour_tests(tmp_path, [METADATA], [])
    assert only_metadata.contract_gate_reason == "contract_gate:mcp_tool_metadata.py"
    both = neighbours.select_neighbour_tests(tmp_path, [SERVER, METADATA], [])
    assert both.contract_gate_reason == "contract_gate:mcp_tool_metadata.py,server.py"
    assert both.tests.count(GATE) == 1


def test_unrelated_change_leaves_the_selection_identical(tmp_path: Path) -> None:
    _tests_on_disk(tmp_path, GATE)
    _tests_on_disk(
        tmp_path, "tests/test_a.py", "tests/test_b.py", text="import tinypkg.engine\n\n\n"
    )
    selection = neighbours.select_neighbour_tests(tmp_path, [ENGINE, "docs/a.md"], [])
    assert selection.tests == ("tests/test_a.py", "tests/test_b.py")
    assert selection.contract_gate == () and selection.contract_gate_reason == ""
    evidence = selection.evidence()
    assert "contract_gate" not in evidence and "contract_gate_reason" not in evidence
    # A test file named server.py is not a tool-surface module either.
    other = neighbours.select_neighbour_tests(tmp_path, ["tests/server.py"], [])
    assert other.contract_gate == ()


def test_pinned_gate_sits_outside_the_neighbour_limit(tmp_path: Path) -> None:
    importers = [f"tests/test_n{index:02d}.py" for index in range(5)]
    _tests_on_disk(tmp_path, GATE)
    _server_importers(tmp_path, *importers)
    small = neighbours.select_neighbour_tests(tmp_path, [SERVER], [], limit=3)
    assert small.tests == (GATE, *importers)
    assert small.evidence()["omitted"] == 0


def test_gate_is_pinned_when_no_other_test_relates(tmp_path: Path) -> None:
    _tests_on_disk(tmp_path, GATE)
    selection = neighbours.select_neighbour_tests(tmp_path, [SERVER], [])
    assert selection.reason == ""
    assert selection.tests == (GATE,)
    assert selection.contract_gate_reason == "contract_gate:server.py"


def test_gate_the_declared_validation_names_or_a_disabled_lane_adds_nothing(
    tmp_path: Path,
) -> None:
    _tests_on_disk(tmp_path, GATE)
    named = neighbours.select_neighbour_tests(
        tmp_path, [SERVER], [f"python -m pytest {GATE} -q"]
    )
    assert GATE not in named.tests and named.contract_gate_reason == ""
    disabled = neighbours.select_neighbour_tests(tmp_path, [SERVER], [], limit=0)
    assert disabled.tests == () and disabled.contract_gate == ()


def test_a_missing_gate_file_is_named_not_silently_skipped(tmp_path: Path) -> None:
    selection = neighbours.select_neighbour_tests(tmp_path, [SERVER], [])
    assert GATE not in selection.tests
    assert selection.contract_gate_reason == f"contract_gate_missing:{GATE}"
    assert selection.evidence()["contract_gate_reason"] == selection.contract_gate_reason


def test_a_failing_pin_is_recorded_and_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tests_on_disk(tmp_path, GATE)

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("denied")

    monkeypatch.setattr(neighbours, "_with_contract_gates", boom)
    selection = neighbours.select_neighbour_tests(tmp_path, [SERVER], [])
    assert selection.contract_gate_reason == "contract_gate_failed:OSError"
