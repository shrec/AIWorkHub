"""NF-2026-02951: the selection never names a test file the run tree lacks.

``run_finalization_neighbours`` runs the selection inside ``candidate_root`` (the sealed
snapshot) while presence was only checked under ``repo_root``. A test canonical gained
after the snapshot was sealed made pytest exit 4. With ``candidate_root`` the selector's
last step drops those entries and names them under ``absent_in_tree``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import neighbour_select


def _touch(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_x() -> None:\n    pass\n", encoding="utf-8")


def _impact(tests: tuple[str, ...]) -> Any:
    return neighbour_select.NeighbourSelection(
        tests=tests, reason="", limit=neighbour_select.DEFAULT_NEIGHBOUR_LIMIT,
        related_count=len(tests), lane=neighbour_select.LANE_IMPACT_MAP,
        lane_reason="impact_map_fresh:1",
    )


@pytest.fixture()
def trees(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    canonical, snapshot = tmp_path / "canonical", tmp_path / "snapshot"
    _touch(canonical, "tests/test_a.py", "tests/test_b.py", "tests/test_c.py")
    _touch(snapshot, "tests/test_a.py", "tests/test_c.py")  # test_b arrived later
    tests = ("tests/test_a.py", "tests/test_b.py", "tests/test_c.py::test_x")
    monkeypatch.setattr(neighbours, "_impact_lane", lambda *_a, **_k: (_impact(tests), ""))
    monkeypatch.setattr(neighbours, "DEV_NEIGHBOUR_BUDGET_FILES", 50)
    return canonical, snapshot


def _select(canonical: Path, candidate_root: Any) -> Any:
    return neighbour_select.select_neighbour_tests(
        canonical, (), (), candidate_root=candidate_root
    )


def test_file_missing_under_candidate_root_is_dropped_and_named(
    trees: tuple[Path, Path],
) -> None:
    canonical, snapshot = trees
    selection = _select(canonical, snapshot)
    assert "tests/test_b.py" not in selection.tests
    assert "tests/test_b.py" in selection.absent_in_tree
    evidence = selection.evidence()
    assert "tests/test_b.py" in evidence["absent_in_tree"]
    assert "tests/test_b.py" not in evidence["selected"]


def test_node_id_whose_file_is_missing_is_dropped(
    monkeypatch: pytest.MonkeyPatch, trees: tuple[Path, Path]
) -> None:
    canonical, snapshot = trees
    tests = ("tests/test_a.py::test_x", "tests/test_b.py::test_x")
    monkeypatch.setattr(neighbours, "_impact_lane", lambda *_a, **_k: (_impact(tests), ""))
    selection = _select(canonical, snapshot)
    assert "tests/test_b.py::test_x" not in selection.tests
    assert "tests/test_b.py::test_x" in selection.absent_in_tree
    assert "tests/test_a.py::test_x" in selection.tests


def test_files_present_in_both_trees_stay(trees: tuple[Path, Path]) -> None:
    canonical, snapshot = trees
    selection = _select(canonical, snapshot)
    assert "tests/test_a.py" in selection.tests
    assert "tests/test_c.py::test_x" in selection.tests
    assert not set(selection.tests) & set(selection.absent_in_tree)
    for entry in selection.tests:
        assert (snapshot / entry.split("::", 1)[0]).exists(), entry


def test_no_candidate_root_leaves_the_selection_unchanged(trees: tuple[Path, Path]) -> None:
    canonical, _snapshot = trees
    selection = _select(canonical, None)
    assert selection.absent_in_tree == ()
    assert "tests/test_b.py" in selection.tests
    assert "absent_in_tree" not in selection.evidence()


def test_identical_trees_drop_nothing(trees: tuple[Path, Path]) -> None:
    canonical, _snapshot = trees
    assert _select(canonical, canonical).tests == _select(canonical, None).tests
    assert _select(canonical, canonical).absent_in_tree == ()


def test_filter_failure_is_named_and_never_raises(trees: tuple[Path, Path]) -> None:
    canonical, _snapshot = trees
    selection = _select(canonical, 7)  # not a path: the filter cannot read the tree
    assert selection.absent_in_tree_reason.startswith("absent_in_tree_failed:")
    assert selection.evidence()["absent_in_tree_reason"] == selection.absent_in_tree_reason
