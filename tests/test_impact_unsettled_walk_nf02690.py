"""NF-2026-02690: one unsettled walk no longer refuses every test-impact selection.

A walk whose receiver bindings never settle reads an unknown subset of the repository. Before,
one such file under ``tests/`` returned ``contract_scan_unsettled:<path>:<rounds>`` from
:meth:`aiworkhub.test_impact_select._Selector._apply_contracts`, forcing every change onto the
full suite. It is now held as a walk of the repository root: its own test targets are selected
for any change, and it refuses only where a conftest fans that reach out past
``CONTRACT_MAX_TERM_TEST_FILES``, as every other contract rule does.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_SRC = _HERE.parent / "src"
for _entry in (str(_SRC), str(_HERE)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from aiworkhub import test_impact_select as tis  # noqa: E402

# The fixture tree, map and helpers have one owner: the NF-2026-02645 contract tests.
import test_impact_contract_neighbours_nf02645 as base  # noqa: E402

DEEP = "tests/test_deep_walk.py"
DEEP_TEXT = (
    "from pathlib import Path\n\n\n"
    "def test_deep_walk():\n"
    "    here = Path(__file__).parent\n"
    "    for _ in range(3):\n        here = here / 'deeper'\n"
    "    assert list(here.rglob('*.py')) is not None\n"
)
DEEP_HELPER = "tests/_deep_helper.py"
DEEP_HELPER_TEXT = (
    "from pathlib import Path\n\n\n"
    "def deep_walk():\n"
    "    here = Path(__file__).parent\n"
    "    for _ in range(3):\n        here = here / 'deeper'\n"
    "    return list(here.rglob('*.py'))\n"
)
USES_DEEP = "tests/test_uses_deep.py"
USES_DEEP_TEXT = "from _deep_helper import deep_walk\n\n\ndef test_uses_deep():\n    assert deep_walk() is not None\n"
CONFTEST = "tests/conftest.py"
CONFTEST_TEXT = "from _deep_helper import deep_walk\n\nDEEP = deep_walk\n"


def _rounds(path: str, text: str) -> int:
    rounds = tis.contract_facts(path, text.encode("utf-8"))[0].scan_round_cap
    assert rounds > 0, f"{path} must hold an unsettled walk"
    return rounds


def _reason(path: str, text: str) -> str:
    return f"contract_scan_unsettled:{path}:{_rounds(path, text)}"


# --- (a) reproduction: an unsettled test module plus an unrelated change -----------------


def test_an_unsettled_test_module_is_selected_without_forcing_the_full_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(base._ROWS, f"{DEEP}::test_deep_walk", [])
    repo = base._build(tmp_path / "repo", {**base._FILES, DEEP: DEEP_TEXT})
    (repo / base._EXTRA).write_bytes(base._EXTRA_TEXT.encode("utf-8"))
    selection = tis.select_tests(repo, "HEAD")
    # Before: full_suite_required with reason contract_scan_unsettled:<DEEP>:<rounds>.
    assert not selection.full_suite_required, selection.full_suite_reasons
    reason = _reason(DEEP, DEEP_TEXT)
    assert selection.selected == {base.RULES: base._RULE_SRC, DEEP: (reason,)}
    assert selection.contract_neighbours == selection.selected


def test_an_unsettled_test_module_ties_any_change_in_memory() -> None:
    files = {**base._FILES, DEEP: DEEP_TEXT, base._EXTRA: base._EXTRA_TEXT}
    added, _stats = base._direct(files, [tis.ChangedFile(base._EXTRA, "added")], {})
    assert added == {base.RULES: base._RULE_SRC, DEEP: (_reason(DEEP, DEEP_TEXT),)}
    # A change under tests/ only is still "any change": the root walk may read it. The settled
    # part of the walk (``Path(__file__).parent``) also ties it, as rule_scan:tests.
    new_test = "tests/test_new.py"
    files = {**base._FILES, DEEP: DEEP_TEXT, new_test: "def test_new():\n    assert True\n"}
    added, _stats = base._direct(files, [tis.ChangedFile(new_test, "added")], {})
    assert added == {DEEP: (_reason(DEEP, DEEP_TEXT), "rule_scan:tests")}


def test_a_changed_unsettled_test_module_is_never_its_own_contract() -> None:
    files = {**base._FILES, DEEP: DEEP_TEXT}
    added, _stats = base._direct(files, [tis.ChangedFile(DEEP, "added")], {})
    # The edge rules pick it whole (new_test); the contract rules add nothing for it.
    assert added == {}


# --- (b) an unsettled non-test helper under tests/ ----------------------------------------


def test_an_unsettled_tests_helper_selects_its_test_importers() -> None:
    files = {
        **base._FILES,
        DEEP_HELPER: DEEP_HELPER_TEXT,
        USES_DEEP: USES_DEEP_TEXT,
        base._EXTRA: base._EXTRA_TEXT,
    }
    added, _stats = base._direct(files, [tis.ChangedFile(base._EXTRA, "added")], {})
    reason = _reason(DEEP_HELPER, DEEP_HELPER_TEXT)
    assert added == {base.RULES: base._RULE_SRC, USES_DEEP: (f"{reason}:via:{DEEP_HELPER}",)}


# --- (c) a conftest fan-out past the cap still refuses -------------------------------------


def test_an_unsettled_helper_a_conftest_fans_out_past_the_cap_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    files = {
        **base._FILES,
        DEEP_HELPER: DEEP_HELPER_TEXT,
        CONFTEST: CONFTEST_TEXT,
        base._EXTRA: base._EXTRA_TEXT,
    }
    changes = [tis.ChangedFile(base._EXTRA, "added")]
    tests_under = sorted(path for path in files if tis.is_test_module(path))
    assert len(tests_under) > 1
    # Within the cap the fan-out is a bounded selection: every test under the conftest.
    monkeypatch.setattr(tis, "CONTRACT_MAX_TERM_TEST_FILES", len(tests_under))
    added, _stats = base._direct(files, changes, {})
    reason = _reason(DEEP_HELPER, DEEP_HELPER_TEXT)
    assert {test for test, reasons in added.items() if f"{reason}:via:{DEEP_HELPER}" in reasons} == set(tests_under)
    # Past the cap it names no bounded selection: fail closed, naming the walk and its rounds.
    monkeypatch.setattr(tis, "CONTRACT_MAX_TERM_TEST_FILES", len(tests_under) - 1)
    added, _stats, refusal = base._contracts(files, changes, {})
    assert (added, refusal) == ({}, reason)
