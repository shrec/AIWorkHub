"""NF-2026-02695: a changed module's primary test file always runs at accept.

Measured: eaec5f77 was accepted while tests/test_worker_workspace.py had 16 failures.
The structural lane's cap (``MAX_NEIGHBOUR_TESTS``) ranked the module's own test file
out and no later tier added it. ``select_neighbour_tests`` now appends each changed
module's ``tests/test_<stem>.py`` last, outside ``limit``, in either lane, unless a
declared run or an existing entry (file or node id) already covers it. The tier is
strictly additive, named in the record, and never raises.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import card_contract_advice
from aiworkhub import source_graph as sg

MOD = "src/pkg/widget.py"
TEST_A = "tests/test_a.py"
TEST_B = "tests/test_b.py"
TEST_WIDGET = "tests/test_widget.py"
NODE_W = f"{TEST_WIDGET}::test_w"
# No test body imports or names the module: only the testmap ranking relates them, so
# neither the direct nor the referencing tier can add the primary file by itself.
_FILES = {
    "src/pkg/__init__.py": "",
    MOD: "def w():\n    return 1\n",
    "src/pkg/gadget.py": "def g():\n    return 2\n",
    TEST_A: "def test_a():\n    assert True\n",
    TEST_B: "def test_b():\n    assert True\n",
    TEST_WIDGET: "def test_w():\n    assert True\n",
}
# The testmap ranks the primary file last, so a cap of 2 drops it.
_RANKED = [
    {"file_path": TEST_A, "score": 90, "reasons": []},
    {"file_path": TEST_B, "score": 80, "reasons": []},
    {"file_path": TEST_WIDGET, "score": 60, "reasons": []},
]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    tree = tmp_path / "canonical"
    for relative, text in _FILES.items():
        target = tree / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    return tree


@pytest.fixture(autouse=True)
def _structural_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_query(
        root: Path, mode: str, query: str, budget: int = 64, *,
        target: str | None = None, cursor: str | None = None,
    ) -> Any:
        rows = list(_RANKED) if target == MOD else []
        return {"scope": "query_matches", "related_tests": rows, "truncated": False}

    monkeypatch.setattr(
        card_contract_advice, "_freshness_states", lambda root, paths: dict.fromkeys(paths, "fresh")
    )
    monkeypatch.setattr(sg, "analytics_query", fake_query)


def _select(root: Path, *, changed: Any = (MOD,), declared: Any = (), limit: int = 2) -> Any:
    return neighbours.select_neighbour_tests(root, list(changed), list(declared), limit=limit)


def test_primary_test_path_is_tests_test_stem() -> None:
    assert neighbours._primary_test_path("src/aiworkhub/worker_workspace.py") == (
        "tests/test_worker_workspace.py"
    )
    assert neighbours._primary_test_path(MOD) == TEST_WIDGET


def test_a_cap_that_drops_the_primary_test_still_runs_it(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    selection = _select(root)
    assert selection.lane == neighbours.LANE_STRUCTURAL
    assert selection.tests == (TEST_A, TEST_B, TEST_WIDGET)
    assert selection.primary_test == (TEST_WIDGET,)
    assert selection.primary_test_reason == "primary_test:widget.py"
    evidence = selection.evidence()
    assert evidence["selected"] == [TEST_A, TEST_B, TEST_WIDGET]
    assert evidence["primary_test"] == [TEST_WIDGET]
    assert evidence["primary_test_reason"] == "primary_test:widget.py"
    # The tier sits outside the cap: the ranked part still omits the one it dropped.
    assert evidence["omitted"] == 1
    # Without the tier the cap drops the module's own test file -- the eaec5f77 hole.
    monkeypatch.setattr(neighbours, "_with_primary_tests", lambda _root, sel, *_a: sel)
    capped = _select(root)
    assert TEST_WIDGET not in capped.tests
    assert capped.tests == (TEST_A, TEST_B)


def test_an_entry_or_node_id_of_the_file_covers_it(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _select(root, limit=3).primary_test == ()  # the ranking already holds it
    held = lambda *a, **_k: neighbours.NeighbourSelection(  # noqa: E731
        tests=(NODE_W,), reason="", limit=a[3]
    )
    monkeypatch.setattr(neighbours, "_select", held)
    selection = _select(root)
    assert selection.tests == (NODE_W,)
    assert selection.primary_test == () and selection.primary_test_reason == ""
    assert "primary_test" not in selection.evidence()


@pytest.mark.parametrize(
    "command", ["python -m pytest -q tests/test_widget.py", "python -m pytest -n 4 tests -q"]
)
def test_a_declared_whole_file_or_directory_run_covers_it(root: Path, command: str) -> None:
    selection = _select(root, declared=[command])
    assert TEST_WIDGET not in selection.tests
    assert selection.primary_test == ()


@pytest.mark.parametrize(
    "command",
    [
        "python -m pytest -q tests/test_widget.py -k other",
        "python -m pytest -q tests/test_widget.py::test_w",
        "python -m ruff check tests/test_widget.py",
    ],
)
def test_a_declared_run_that_may_skip_it_does_not_excuse_it(root: Path, command: str) -> None:
    selection = _select(root, declared=[command])
    assert selection.primary_test == (TEST_WIDGET,)
    assert selection.tests[-1] == TEST_WIDGET


def test_the_impact_lane_gets_the_tier_too(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def impact(*args: Any, **_kwargs: Any) -> Any:
        return neighbours.NeighbourSelection(
            tests=(TEST_A,), reason="", limit=args[3],
            lane=neighbours.LANE_IMPACT_MAP, lane_reason="impact_map_fresh:1",
        ), ""

    monkeypatch.setattr(neighbours, "_impact_lane", impact)
    selection = _select(root)
    assert selection.lane == neighbours.LANE_IMPACT_MAP
    assert selection.tests == (TEST_A, TEST_WIDGET)
    assert selection.primary_test == (TEST_WIDGET,)

    def impact_holding(*args: Any, **_kwargs: Any) -> Any:
        return neighbours.NeighbourSelection(
            tests=(NODE_W,), reason="", limit=args[3], lane=neighbours.LANE_IMPACT_MAP,
        ), ""

    monkeypatch.setattr(neighbours, "_impact_lane", impact_holding)
    kept = _select(root)
    assert kept.tests == (NODE_W,) and kept.primary_test == ()


def test_no_primary_file_or_a_disabled_lane_appends_nothing(root: Path) -> None:
    gadget = _select(root, changed=("src/pkg/gadget.py",))
    assert gadget.primary_test == () and gadget.primary_test_reason == ""
    disabled = _select(root, limit=0)
    assert disabled.tests == () and disabled.primary_test == ()


def test_a_raising_tier_is_named_and_never_raises(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("tier broke")

    monkeypatch.setattr(neighbours, "_with_primary_tests", boom)
    selection = _select(root)
    assert selection.tests == (TEST_A, TEST_B)
    assert selection.primary_test == ()
    assert selection.primary_test_reason == "primary_test_failed:RuntimeError"
    assert selection.evidence()["primary_test_reason"] == "primary_test_failed:RuntimeError"
