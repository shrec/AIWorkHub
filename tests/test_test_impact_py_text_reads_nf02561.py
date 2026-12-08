"""NF-2026-02561: a test's non-import read of a repository ``.py`` file is a ``reads`` edge.

One fixture repository is recorded once by a real ``pytest -p aiworkhub.test_impact_recorder``
child run: ``test_reader`` reads ``src/app/mod.py`` as text without importing it,
``test_import`` imports and runs it, ``test_other`` runs ``src/app/other.py``. The import
system's own read of a module's source stays out of ``reads``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from aiworkhub import test_impact_recorder as recorder
from test_test_impact_drift_nf02559 import _drift
from test_test_impact_nf02054 import (
    _INI,
    _edit,
    _install_map,
    _make_repo,
    _record,
    _selected,
)

_MOD = "src/app/mod.py"
_OTHER = "src/app/other.py"
_TREE = {
    **_INI,
    "src/app/__init__.py": "",
    _MOD: "def used():\n    return 1\n\n\ndef unused():\n    return 2\n",
    _OTHER: "def side():\n    return 4\n",
    "tests/test_reader.py": (
        "from pathlib import Path\n\n"
        "SOURCE = Path(__file__).resolve().parents[1] / 'src' / 'app' / 'mod.py'\n\n\n"
        "def test_reader():\n    assert 'def used' in SOURCE.read_text(encoding='utf-8')\n"
    ),
    "tests/test_import.py": "from app import mod\n\n\ndef test_import():\n    assert mod.used() == 1\n",
    "tests/test_other.py": "from app import other\n\n\ndef test_other():\n    assert other.side() == 4\n",
}
READER = "tests/test_reader.py::test_reader"
IMPORT = "tests/test_import.py::test_import"
OTHER = "tests/test_other.py::test_other"


@pytest.fixture(scope="module")
def py_recording(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    return _record(_make_repo(tmp_path_factory.mktemp("impact_py_reads") / "repo", _TREE), "0")


@pytest.fixture
def py_repo(py_recording: bytes, tmp_path: Path) -> Path:
    return _install_map(tmp_path / "repo", _TREE, py_recording)


def test_a_text_read_of_a_python_file_is_recorded_and_an_import_is_not(py_recording: bytes) -> None:
    payload = json.loads(py_recording)
    tests = payload["tests"]
    assert tests[READER]["reads"] == [_MOD]
    # Importing mod.py (or other.py) is an import edge, not a read of its source.
    assert tests[IMPORT]["reads"] == []
    assert tests[OTHER]["reads"] == []
    assert not any(path.endswith(".py") for path in payload["import_reads"])


def test_a_change_to_the_read_python_file_selects_the_reader_on_any_hunk(py_repo: Path) -> None:
    _edit(py_repo, _MOD, "    return 2\n", "    return 2 + 0\n")  # a function no test executes
    assert _selected(py_repo) == {READER: (f"reads:{_MOD}",)}


def test_a_change_to_an_unrelated_module_does_not_select_the_reader(py_repo: Path) -> None:
    _edit(py_repo, _OTHER, "    return 4\n", "    return 4 + 0\n")
    selected = _selected(py_repo)
    assert READER not in selected
    assert selected == {OTHER: (f"executes:{_OTHER}::side",)}


def test_a_drift_of_the_read_python_file_selects_the_reader_on_any_hunk(py_repo: Path) -> None:
    _drift(py_repo, "    return 2\n", "    return 2 + 0\n", _MOD)
    assert _selected(py_repo) == {READER: (f"drift:reads:{_MOD}",)}


def test_no_change_and_no_drift_selects_nothing(py_repo: Path) -> None:
    assert _selected(py_repo) == {}


def test_a_plain_frame_is_not_the_import_system() -> None:
    # Anything the recorder cannot recognise as the loader is recorded, never dropped.
    assert recorder._is_import_machinery_open(sys._getframe()) is False
    assert recorder._is_import_machinery_open(None) is False
