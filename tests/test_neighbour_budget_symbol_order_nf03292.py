"""NF-2026-03292: the reach tier of the development budget keeps the tests that name a changed function first."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import neighbour_symbol_order as order_mod

BUDGET = neighbours.DEV_NEIGHBOUR_BUDGET_FILES
_MOD = "src/aiworkhub/budget_mod.py"
_MOD_TEST = "tests/test_budget_mod.py"
_CHANGED_TEST = "tests/test_changed_budget.py"
_PIN = "tests/test_contract_pin.py"


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _trees(tmp_path: Path, base: str, candidate: str) -> tuple[Path, Path]:
    repo, cand = tmp_path / "repo", tmp_path / "cand"
    _write(repo, _MOD, base)
    _write(cand, _MOD, candidate)
    return repo, cand


def _direct_selection(direct: tuple[str, ...], **extra: Any) -> neighbours.NeighbourSelection:
    return neighbours.NeighbourSelection(
        tests=direct, reason="", limit=12, related_count=len(direct),
        direct=direct, direct_added=len(direct), **extra,
    )


def _noise(count: int) -> tuple[str, ...]:
    return tuple(f"tests/test_a_noise_{index:02d}.py" for index in range(count))


def _ids(selection: neighbours.NeighbourSelection) -> tuple[tuple[str, ...], tuple[str, ...]]:
    return selection.tests, selection.deferred_tests


BASE = "def target():\n    return 0\n\n\ndef shared_fn():\n    return 0\n\n\ndef rare_fn():\n    return 0\n"
CAND = BASE.replace("return 0", "return 1")
CALLER = "from aiworkhub.budget_mod import target\n\n\ndef test_it():\n    target()\n"
NOISE = "def test_noise():\n    assert True\n"


def test_budget_is_twelve_files() -> None:
    assert BUDGET == 12


def test_test_naming_a_changed_function_is_kept_and_a_noise_file_is_deferred(
    tmp_path: Path,
) -> None:
    repo, cand = _trees(tmp_path, BASE, CAND)
    direct = (*_noise(12), "tests/test_z_caller.py")
    for entry in direct:
        _write(repo, entry, CALLER if entry.endswith("z_caller.py") else NOISE)
    selection = _direct_selection(direct)
    budgeted = neighbours._with_dev_budget(
        selection, (_MOD,), (), repo_root=repo, candidate_root=cand
    )
    assert "tests/test_z_caller.py" in budgeted.tests
    assert "tests/test_z_caller.py" not in budgeted.deferred_tests
    assert budgeted.deferred_tests == ("tests/test_a_noise_11.py",)
    assert budgeted.budget_files == BUDGET
    assert budgeted.budget_order == "changed_symbols:3"


def test_a_name_in_few_files_outranks_a_name_in_many(tmp_path: Path) -> None:
    repo, cand = _trees(tmp_path, BASE, CAND)
    common = tuple(f"tests/test_a_{index:02d}.py" for index in range(12))
    rare = "tests/test_z_rare.py"
    for entry in common:
        _write(repo, entry, "def test_x():\n    shared_fn()\n")
    _write(repo, rare, "def test_y():\n    rare_fn()\n")
    selection = _direct_selection((*common, rare))
    budgeted = neighbours._with_dev_budget(
        selection, (_MOD,), (), repo_root=repo, candidate_root=cand
    )
    assert rare in budgeted.tests
    assert budgeted.deferred_tests == ("tests/test_a_11.py",)


@pytest.mark.parametrize(
    "candidate_text",
    [CAND, BASE, "def (:\n"],
    ids=["changed", "identical", "unparseable"],
)
def test_without_a_changed_symbol_the_order_is_the_present_order(
    tmp_path: Path, candidate_text: str
) -> None:
    repo, cand = _trees(tmp_path, BASE, candidate_text)
    direct = (*_noise(12), "tests/test_z_caller.py")
    for entry in direct:
        _write(repo, entry, CALLER if entry.endswith("z_caller.py") else NOISE)
    selection = _direct_selection(direct)
    plain = neighbours._with_dev_budget(selection, (_MOD,), ())
    rooted = neighbours._with_dev_budget(
        selection, (_MOD,), (), repo_root=repo, candidate_root=cand
    )
    if candidate_text == CAND:
        assert rooted.budget_order == "changed_symbols:3"
        assert "tests/test_z_caller.py" in rooted.tests
    else:
        assert _ids(rooted) == _ids(plain)
        assert rooted.budget_order.startswith("selection_order:")


def test_no_candidate_root_is_the_present_order(tmp_path: Path) -> None:
    repo, _cand = _trees(tmp_path, BASE, CAND)
    direct = (*_noise(12), "tests/test_z_caller.py")
    for entry in direct:
        _write(repo, entry, CALLER if entry.endswith("z_caller.py") else NOISE)
    selection = _direct_selection(direct)
    plain = neighbours._with_dev_budget(selection, (_MOD,), ())
    rooted = neighbours._with_dev_budget(selection, (_MOD,), (), repo_root=repo)
    assert _ids(rooted) == _ids(plain)
    assert rooted.budget_order == "selection_order:no_candidate_root"


def test_a_changed_method_names_the_file_that_calls_it(tmp_path: Path) -> None:
    base = "class Box:\n    def open_box(self):\n        return 0\n"
    cand = base.replace("return 0", "return 1")
    repo, root = _trees(tmp_path, base, cand)
    direct = (*_noise(12), "tests/test_z_method.py")
    for entry in direct:
        text = "def test_m():\n    Box().open_box()\n" if entry.endswith("z_method.py") else NOISE
        _write(repo, entry, text)
    selection = _direct_selection(direct)
    budgeted = neighbours._with_dev_budget(
        selection, (_MOD,), (), repo_root=repo, candidate_root=root
    )
    assert "tests/test_z_method.py" in budgeted.tests
    assert budgeted.budget_order == "changed_symbols:1"


def test_pins_changed_test_and_primary_test_are_kept(tmp_path: Path) -> None:
    repo, cand = _trees(tmp_path, BASE, CAND)
    direct = (*_noise(12), "tests/test_z_caller.py")
    for entry in (*direct, _CHANGED_TEST, _MOD_TEST, _PIN):
        _write(repo, entry, CALLER if entry.endswith("z_caller.py") else NOISE)
    selection = _direct_selection(
        (*direct, _CHANGED_TEST, _MOD_TEST, _PIN),
        contract_tier=(_PIN,),
        primary_test=(_MOD_TEST,),
    )
    budgeted = neighbours._with_dev_budget(
        selection, (_MOD, _CHANGED_TEST), (), repo_root=repo, candidate_root=cand
    )
    for kept in (_CHANGED_TEST, _MOD_TEST, _PIN, "tests/test_z_caller.py"):
        assert kept in budgeted.tests
    assert budgeted.budget_files == BUDGET


def test_under_budget_reads_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, cand = _trees(tmp_path, BASE, CAND)

    def boom(_path: Path) -> str:
        raise AssertionError("an under-budget selection must read no test file")

    monkeypatch.setattr(neighbours, "_read_test", boom)
    selection = _direct_selection(("tests/test_a.py", "tests/test_b.py"))
    budgeted = neighbours._with_dev_budget(
        selection, (_MOD,), (), repo_root=repo, candidate_root=cand
    )
    assert budgeted.tests == selection.tests and budgeted.deferred_tests == ()


def test_a_failing_read_keeps_the_present_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, cand = _trees(tmp_path, BASE, CAND)
    direct = (*_noise(12), "tests/test_z_caller.py")
    for entry in direct:
        _write(repo, entry, CALLER if entry.endswith("z_caller.py") else NOISE)

    def broken(_path: Path) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(neighbours, "_read_test", broken)
    selection = _direct_selection(direct)
    plain = neighbours._with_dev_budget(selection, (_MOD,), ())
    rooted = neighbours._with_dev_budget(
        selection, (_MOD,), (), repo_root=repo, candidate_root=cand
    )
    assert _ids(rooted) == _ids(plain)
    assert rooted.budget_order == "selection_order:failed:RuntimeError"


def test_reach_symbol_scores_without_roots_names_why() -> None:
    scores, why = order_mod.reach_symbol_scores(None, None, (), ())
    assert scores == {} and why == "selection_order:no_candidate_root"
