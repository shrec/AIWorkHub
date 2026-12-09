"""NF-2026-02576: a pure module-level addition does not select every importer.

A hunk that only adds complete top-level undecorated ``def`` blocks binding names the
base module never mentions selects nothing by itself (``added_function:<path>::<name>``
in the selection's notes); an added import of a module the same diff adds is
``added_import`` and leaves that module to the new-file rule. Every other module-level
change keeps selecting every importer: one test per fallback below. The fixture has no
conftest, so the importers of each module are exactly the tests that import it.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
for _entry in (_HERE.parent / "src", _HERE):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from aiworkhub import test_impact_select as tis  # noqa: E402
from test_test_impact_nf02054 import _edit, _git, _install_map, _make_repo, _record  # noqa: E402

_CORE = "def alpha():\n    return 1\n\n\ndef beta():\n    return 2\n"
_ALPHA = "def alpha():\n    return 1\n"


def _user(module: str, call: str) -> str:
    return f"from app import {module}\n\n\ndef test_{module}():\n    assert {call}\n"


_TREE = {
    "pytest.ini": "[pytest]\npythonpath = src\ntestpaths = tests\n",
    ".gitignore": ".aiworkhub/\n__pycache__/\n",
    "src/app/__init__.py": "",
    "src/app/core.py": _CORE,
    "src/app/helper.py": "def value():\n    return 7\n",
    "src/app/listed.py": "__all__ = ['alpha', 'later']\n\n\n" + _ALPHA,
    "src/app/lazy.py": _ALPHA + "\n\ndef __getattr__(name):\n    raise AttributeError(name)\n",
    "src/app/seen.py": _ALPHA,
    "tests/test_core.py": _user("core", "core.alpha() == 1"),
    "tests/test_beta.py": (
        "from app import core\n\n\ndef test_beta():\n    assert core.beta() == 2\n"
    ),
    "tests/test_helper.py": _user("helper", "helper.value() == 7"),
    "tests/test_listed.py": _user("listed", "listed.alpha() == 1"),
    "tests/test_lazy.py": _user("lazy", "lazy.alpha() == 1"),
    # Enumerates the namespace of the module it imports: a new name changes what it sees.
    "tests/test_seen.py": _user("seen", "'alpha' in dir(seen)"),
}
CORE = "tests/test_core.py::test_core"
BETA = "tests/test_beta.py::test_beta"
_ADDED_DEF = "\n\ndef delta():\n    return 4\n"
_FRESH = "src/app/fresh.py"


@pytest.fixture(scope="module")
def recording(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    return _record(_make_repo(tmp_path_factory.mktemp("impact_pure") / "repo", _TREE), "0")


@pytest.fixture
def repo(recording: bytes, tmp_path: Path) -> Path:
    return _install_map(tmp_path / "repo", _TREE, recording)


def _append(repo: Path, relative: str, text: str) -> None:
    target = repo / relative
    target.write_bytes(target.read_bytes() + text.encode("utf-8"))


def _select(repo: Path) -> tis.Selection:
    selection = tis.select_tests(repo, "HEAD")
    assert not selection.full_suite_required, selection.full_suite_reasons
    return selection


def _importers_of_core(reason: str) -> dict[str, tuple[str, ...]]:
    return {BETA: (reason,), CORE: (reason,)}


def test_classify_returns_a_one_line_added_def_as_an_addition_not_module_level() -> None:
    old = b"def a():\n    return 1\n"
    new = old + b"\n\ndef b(): return 2\n"
    change = tis.ChangedFile("m.py", "modified", [(2, 0)], [(3, 3)])
    result = tis.classify_python_change(old, new, change)
    assert result == tis.PythonChange(frozenset(), False, frozenset({("added_function", "b")}))


_BASE = b"def a():\n    return 1\n"
_DEF_B = "\n\ndef b():\n    return 2\n"


def _appended(base: bytes, added: str, **kwargs) -> tis.PythonChange:
    """Classify ``added`` appended to ``base`` as git's -U0 pure-addition hunk gives it."""
    lines = base.count(b"\n")
    change = tis.ChangedFile("pkg/m.py", "modified", [(lines, 0)], [(lines + 1, added.count("\n"))])
    return tis.classify_python_change(base, base + added.encode("utf-8"), change, **kwargs)


@pytest.mark.parametrize(
    ("base", "added", "module_level"),
    [
        (_BASE, _DEF_B, False),
        (_BASE, "\n\n@staticmethod\ndef b():\n    return 2\n", True),
        (_BASE, "\n\ndef a():\n    return 2\n", True),
        (_BASE, "\n\nclass B:\n    pass\n", True),
        (_BASE, "\n\nB = 2\n", True),
        (_BASE, "\n\ndef b(x=len('y')):\n    return x\n", True),
        (b"__all__ = ['b']\n\n\n" + _BASE, _DEF_B, True),
        (b"def __getattr__(name):\n    raise AttributeError(name)\n", _DEF_B, True),
        (_BASE + b"\n\nNAMES = dir()\n", _DEF_B, True),
        (_BASE, _DEF_B + "\n\ndef b():\n    return 3\n", True),
    ],
    ids=[
        "undecorated_def",
        "decorated_def",
        "rebinds_an_existing_name",
        "class_block",
        "module_level_assignment",
        "evaluated_default",
        "name_in_base_all",
        "base_getattr",
        "base_enumerates_its_namespace",
        "new_name_bound_twice",
    ],
)
def test_classify_keeps_every_non_pure_addition_module_level(
    base: bytes, added: str, module_level: bool
) -> None:
    result = _appended(base, added)
    assert result.module_level is module_level
    if not module_level:
        assert result.additions == frozenset({("added_function", "b")})


def test_classify_an_import_of_an_added_module_is_an_addition_only_when_the_diff_adds_it() -> None:
    new = b"from . import new\n" + _BASE
    change = tis.ChangedFile("pkg/m.py", "modified", [(0, 0)], [(1, 1)])
    exists = {"pkg/__init__.py", "pkg/m.py", "pkg/new.py"}.__contains__
    added = tis.classify_python_change(
        _BASE, new, change, added_paths=frozenset({"pkg/new.py"}), exists=exists
    )
    assert added == tis.PythonChange(frozenset(), False, frozenset({("added_import", "new")}))
    for kwargs in ({"added_paths": frozenset(), "exists": exists}, {"added_paths": frozenset({"pkg/new.py"})}):
        assert tis.classify_python_change(_BASE, new, change, **kwargs).module_level


def test_reflection_on_any_target_is_detected_fail_closed() -> None:
    assert tis._reflects_on_import(b"import m\nx = dir(m)\n")
    assert tis._reflects_on_import(b"from pkg import m\nx = m.__dict__\n")
    # An alias, an importlib result or a fixture parameter can hold the module.
    assert tis._reflects_on_import(b"def f(a):\n    return vars(a)\n")
    assert tis._reflects_on_import(b"import importlib\nm = importlib.import_module('app')\nx = dir(m)\n")
    assert not tis._reflects_on_import(b"import m\nx = m.value()\n")


def test_a_base_reading_frame_globals_keeps_an_added_def_module_level() -> None:
    for read in (b"inspect.currentframe().f_globals", b"sys._getframe().f_locals"):
        assert _appended(_BASE + b"\n\nNAMES = " + read + b"\n", _DEF_B).module_level


@pytest.mark.parametrize(
    "added",
    [
        _ADDED_DEF,
        "\n\nasync def delta():\n    return 4\n",
        "\n\ndef delta(value=-1, *, label='x', flag=None):\n    return value\n",
        "\n\ndef delta():\n    return 4\n\n\ndef epsilon():\n    return 5\n",
    ],
    ids=["def", "async_def", "constant_defaults", "two_defs"],
)
def test_a_pure_function_addition_selects_no_importer_and_records_its_reason(
    repo: Path, added: str
) -> None:
    _append(repo, "src/app/core.py", added)
    selection = _select(repo)
    assert selection.selected == {}
    names = [node.name for node in ast.parse(added).body]
    assert selection.notes == tuple(f"added_function:src/app/core.py::{name}" for name in sorted(names))
    assert "notes" in selection.to_json()


def test_an_added_function_called_from_an_edited_body_selects_only_that_bodys_tests(repo: Path) -> None:
    _edit(repo, "src/app/core.py", "    return 1\n", "    return delta() - 3\n")
    _append(repo, "src/app/core.py", _ADDED_DEF)
    selection = _select(repo)
    assert selection.selected == {CORE: ("executes:src/app/core.py::alpha",)}
    assert selection.notes == ("added_function:src/app/core.py::delta",)


@pytest.mark.parametrize("line", ["from . import fresh\n", "from app import fresh\n"], ids=["relative", "absolute"])
def test_an_import_of_a_module_the_diff_adds_leaves_it_to_the_new_file_rule(repo: Path, line: str) -> None:
    (repo / _FRESH).write_bytes(b"def made():\n    return 5\n")
    _edit(repo, "src/app/core.py", "def alpha():", f"{line}\n\ndef alpha():")
    selection = _select(repo)
    # core imports fresh at import time, so fresh's importers still reach both core tests,
    # but through the new-file rule only: no imports:src/app/core.py reason.
    assert selection.selected == _importers_of_core(f"imports:{_FRESH}")
    assert selection.notes == ("added_import:src/app/core.py::fresh",)


def _fallback(repo: Path, module: str) -> dict[str, tuple[str, ...]]:
    """Every selected test carries ``imports:<module>`` and no addition is recorded."""
    selection = _select(repo)
    reason = f"imports:src/app/{module}.py"
    assert selection.selected, "a fallback must select the importers"
    assert all(reason in reasons for reasons in selection.selected.values()), selection.selected
    assert selection.notes == ()
    return selection.selected


@pytest.mark.parametrize(
    "added",
    [
        "\n\n@staticmethod\ndef delta():\n    return 4\n",
        "\n\ndef beta():\n    return 3\n",
        "\n\nclass Delta:\n    pass\n",
        "\n\nDELTA = 4\n",
        "\n\ndef delta(value: int) -> int:\n    return value\n",
        "\n\ndef delta(value=len('x')):\n    return value\n",
    ],
    ids=[
        "decorated_def",
        "rebinds_an_existing_name",
        "class_block",
        "module_level_assignment",
        "evaluated_annotations",
        "evaluated_default",
    ],
)
def test_other_core_additions_still_select_every_importer(repo: Path, added: str) -> None:
    _append(repo, "src/app/core.py", added)
    # The rebound beta's body also names test_beta through executes:; imports: reaches both.
    assert set(_fallback(repo, "core")) == {CORE, BETA}


def test_an_import_of_an_existing_module_still_selects_every_importer(repo: Path) -> None:
    _edit(repo, "src/app/core.py", "def alpha():", "from app import helper\n\n\ndef alpha():")
    assert _select(repo).selected == _importers_of_core("imports:src/app/core.py")


def test_a_name_listed_in_the_base_all_still_selects_every_importer(repo: Path) -> None:
    _append(repo, "src/app/listed.py", "\n\ndef later():\n    return 2\n")
    assert _select(repo).selected == {"tests/test_listed.py::test_listed": ("imports:src/app/listed.py",)}


def test_a_base_module_defining_getattr_still_selects_every_importer(repo: Path) -> None:
    _append(repo, "src/app/lazy.py", _ADDED_DEF)
    assert _select(repo).selected == {"tests/test_lazy.py::test_lazy": ("imports:src/app/lazy.py",)}


def test_an_importer_enumerating_dir_of_the_module_still_selects_every_importer(repo: Path) -> None:
    _append(repo, "src/app/seen.py", _ADDED_DEF)
    assert _select(repo).selected == {"tests/test_seen.py::test_seen": ("imports:src/app/seen.py",)}


def test_an_unknown_never_selects_less_on_a_partial_or_mixed_hunk(repo: Path) -> None:
    # One hunk adds a qualifying def and an assignment: the assignment keeps it module-level.
    _append(repo, "src/app/core.py", _ADDED_DEF + "\n\nDELTA = delta()\n")
    _fallback(repo, "core")


def test_a_pure_function_addition_committed_after_recording_drifts_to_nothing(repo: Path) -> None:
    _append(repo, "src/app/core.py", _ADDED_DEF)
    _git(repo, "add", "--", "src/app/core.py")
    _git(repo, "commit", "-q", "-m", "after the recording")
    selection = _select(repo)
    assert selection.selected == {}
    assert selection.notes == ("drift:added_function:src/app/core.py::delta",)


def test_measured_selection_count_for_the_synthetic_core_change(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """core.py adds one undecorated function plus ``from . import fresh`` (fresh added).

    "before" disables the pure-addition rule, which restores the previous classification.
    The function alone drops from 2 to 0; with the import the count stays 2, because core
    imports fresh at import time and the new-file rule reaches every importer of core.
    """

    def counts(edit_import: bool) -> tuple[int, int]:
        if edit_import:
            (repo / _FRESH).write_bytes(b"def made():\n    return 5\n")
            _edit(repo, "src/app/core.py", "def alpha():", "from . import fresh\n\n\ndef alpha():")
        _append(repo, "src/app/core.py", _ADDED_DEF)
        after = len(_select(repo).selected)
        with monkeypatch.context() as patch:
            patch.setattr(tis, "_pure_additions", lambda *_args, **_kwargs: (set(), set()))
            before = len(_select(repo).selected)
        _git(repo, "checkout", "-q", "--", "src/app/core.py")
        (repo / _FRESH).unlink(missing_ok=True)
        return before, after

    assert counts(edit_import=False) == (2, 0)
    assert counts(edit_import=True) == (2, 2)
