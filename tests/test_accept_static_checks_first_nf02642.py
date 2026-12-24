"""NF-2026-02642: the accept's combined tree runs its static checks first.

A merged tree with a module over the line ceiling is refused with the unchanged
``neighbour_tests_failed:`` code before the host stage or the neighbour tests start;
a clean tree runs the stages in the new order and no static check runs twice.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from aiworkhub import accept_neighbour_tests, process_launcher_accept_review
from aiworkhub import process_launcher_accept_static_first as static_first
from aiworkhub.worker_workspace import WorkspaceError

CEILING = 20
RATCHET = static_first.RATCHET_TEST


def _tree(tmp_path: Path, module_lines: int) -> Path:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_module_size_ratchet.py").write_text(
        f"MAX_AIWORKHUB_MODULE_LINES = {CEILING}\n", encoding="utf-8"
    )
    module = tmp_path / "src" / "aiworkhub" / "grown.py"
    module.parent.mkdir(parents=True)
    module.write_text("x = 1\n" * module_lines, encoding="utf-8")
    return tmp_path


def _selection(*tests: str) -> accept_neighbour_tests.NeighbourSelection:
    return accept_neighbour_tests.NeighbourSelection(
        tests=tuple(tests), reason="", limit=10, invariant=tuple(tests[:1])
    )


CHANGED = ["src/aiworkhub/grown.py"]


def test_oversized_module_is_refused_with_the_neighbour_failure_code(tmp_path: Path) -> None:
    tree = _tree(tmp_path, CEILING + 5)

    with pytest.raises(WorkspaceError) as refused:
        static_first.refuse_oversized_modules(
            tree, CHANGED, _selection("tests/test_other.py", RATCHET)
        )

    message = str(refused.value)
    assert message.startswith(accept_neighbour_tests.NEIGHBOUR_FAILURE_PREFIX)
    detail = json.loads(message[len(accept_neighbour_tests.NEIGHBOUR_FAILURE_PREFIX):])
    assert detail["tests"] == [RATCHET]
    assert f"grown.py:{CEILING + 5}>{CEILING}" in detail["first_failure"]




def test_ratchet_not_selected_is_not_checked(tmp_path: Path) -> None:
    tree = _tree(tmp_path, CEILING + 5)  # over the ceiling, but no neighbour runs the ratchet

    assert static_first.refuse_oversized_modules(tree, CHANGED, _selection("tests/test_other.py")) is None


def test_clean_tree_passes_without_claiming_coverage(tmp_path: Path) -> None:
    tree = _tree(tmp_path, CEILING - 1)
    selection = _selection("tests/test_other.py", RATCHET)

    assert static_first.refuse_oversized_modules(tree, CHANGED, selection) is None
    assert selection.tests == ("tests/test_other.py", RATCHET)


def test_accept_review_orders_static_checks_before_the_slow_stages() -> None:
    tree = ast.parse(Path(process_launcher_accept_review.__file__).read_text(encoding="utf-8"))
    fn = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "accept_review"
    )

    def first_line(suffix: str, within: str = "") -> int:
        lines = [
            node.lineno for node in ast.walk(fn)
            if isinstance(node, ast.Call)
            and ast.unparse(node.func).endswith(suffix)
            and within in ast.unparse(node)
        ]
        assert lines, suffix
        return min(lines)

    order = [
        first_line("run_completion_quality_gate", "combined_tree_scope"),
        first_line("refuse_oversized_modules"),
        first_line("_union_validations_once"),
        first_line("refuse_recorded_red_neighbours"),
        first_line("reused_finalization_neighbours"),
        first_line("run_neighbour_tests"),
    ]
    assert order == sorted(order) and len(set(order)) == len(order)
