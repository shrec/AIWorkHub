"""NF-2026-02662: a selected test must be a file in the tree its argv runs in.

The accept lane's sparse-candidate presence check (skip-worktree paths, the candidate's
index) left with the accept test-impact lane. What remains is
``accept_neighbour_tests._impact_tests`` as the release cut calls it,
``_impact_tests(root, entries, ())``: a selected test that is not a file in the tree is a
named reason, never dropped, and a present one is kept.
"""

from __future__ import annotations

from pathlib import Path

from aiworkhub import accept_neighbour_tests as neighbours

TEST_SPARSE = "tests/test_sparse.py"
NODE_S = f"{TEST_SPARSE}::test_s"


def test_a_selected_test_absent_from_the_tree_is_unrunnable(tmp_path: Path) -> None:
    selected = {NODE_S: ("a",)}
    assert neighbours._impact_tests(tmp_path, selected, ())[1] == (
        f"impact_map_unrunnable:{NODE_S}"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / TEST_SPARSE).write_text("def test_s():\n    assert True\n", encoding="utf-8")
    assert neighbours._impact_tests(tmp_path, selected, ()) == ((NODE_S,), "")
    gone = {"tests/test_gone.py": ("b",)}
    assert neighbours._impact_tests(tmp_path, gone, ())[1] == (
        "impact_map_unrunnable:tests/test_gone.py"
    )
