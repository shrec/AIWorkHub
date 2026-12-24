"""NF-2026-03016: the owner's host switch turns neighbour tests off.

While ``.aiworkhub/config/neighbour_tests.off`` exists nothing is selected; the skip is
recorded by reason, never as a run, and the combined-tree merge gate still runs.
"""

from __future__ import annotations

import ast
from pathlib import Path

from aiworkhub import neighbour_select
from aiworkhub import process_launcher_accept_review as accept_review

_CHANGED = ["src/aiworkhub/alpha.py"]


def _touch(root: Path, relative: str, text: str = "") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_the_switch_empties_the_selection(tmp_path: Path) -> None:
    _touch(tmp_path, "tests/test_alpha.py")

    before = neighbour_select.select_neighbour_tests(tmp_path, _CHANGED, ())
    assert "tests/test_alpha.py" in before.tests

    _touch(tmp_path, neighbour_select.NEIGHBOUR_TESTS_OFF)

    selection = neighbour_select.select_neighbour_tests(tmp_path, _CHANGED, ())
    assert selection.tests == ()
    assert selection.deferred_tests == ()
    assert selection.reason == neighbour_select.NEIGHBOUR_TESTS_OFF_REASON


def test_the_switch_keeps_the_combined_tree_merge_gate() -> None:
    module = ast.parse(Path(accept_review.__file__).read_text(encoding="utf-8"))
    [gate] = [
        node for node in ast.walk(module)
        if isinstance(node, ast.FunctionDef) and node.name == "_combined_tree_required"
    ]
    assert (
        f"neighbour_selection.reason == {neighbour_select.NEIGHBOUR_TESTS_OFF_REASON!r}"
        in ast.unparse(gate)
    )
