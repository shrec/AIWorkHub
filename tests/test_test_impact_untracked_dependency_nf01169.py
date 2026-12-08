"""NF-2026-01169: a recorded dependency git does not track is judged by disk, not by a blob.

``src/aiworkhub.egg-info/entry_points.txt`` is a real dependency (importlib.metadata reads it)
that ``.gitignore`` keeps out of every commit, so no base has a blob of it. It was stale in
every selection for ever: on the 0.13.27 resume that selected 4864 of 6015 entries and forced
the whole suite (``impact_map_selection_too_wide``). Now an untracked dependency is stale only
when its disk content differs from the recorded digest or the file is gone; a tracked one keeps
the base-blob comparison.

The fixture repositories come from tests/test_test_impact_nf02054.py's helpers, in the style of
tests/test_test_impact_scratch_reads_nf01148.py.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _place in (_SRC, _TESTS):
    if str(_place) not in sys.path:
        sys.path.insert(0, str(_place))

import test_test_impact_nf02054 as nf02054  # noqa: E402 -- the owner of the fixture helpers

from aiworkhub import test_impact_select as tis  # noqa: E402

# An *.egg-info file is is_ignored (it derives from pyproject.toml, a global invalidator),
# so the untracked dependency here is another ignored, generated file.
ENTRY_POINTS = "src/app/_generated/entry_points.txt"
TABLE = "src/app/table.txt"
UNTRACKED_READER = "tests/test_entry.py::test_entry"
TRACKED_READER = "tests/test_table.py::test_table"
PLAIN = "tests/test_plain.py::test_plain"
ENTRY_TEXT = "[console_scripts]\napp = app.cli:main\n"
_TREE = {
    "pytest.ini": "[pytest]\npythonpath = src\ntestpaths = tests\n",
    ".gitignore": ".aiworkhub/\n__pycache__/\n*.egg-info/\n_generated/\n",
    "src/app/__init__.py": "",
    TABLE: "x\n",
    "tests/test_entry.py": "def test_entry():\n    assert True\n",
    "tests/test_table.py": "def test_table():\n    assert True\n",
    "tests/test_plain.py": "def test_plain():\n    assert True\n",
}


def _row(file: str, reads: list[str]) -> dict[str, Any]:
    return {"file": file, "code": [], "reads": reads, "children": [], "incomplete": False}


def _map(recorded_table: str = _TREE[TABLE]) -> dict[str, Any]:
    """What the recorder wrote: one test reads the egg-info file, one reads a tracked file."""
    recorded = {
        "tests/test_entry.py": _TREE["tests/test_entry.py"],
        "tests/test_table.py": _TREE["tests/test_table.py"],
        "tests/test_plain.py": _TREE["tests/test_plain.py"],
        TABLE: recorded_table,
        ENTRY_POINTS: ENTRY_TEXT,
    }
    return {
        "schema_id": tis.SCHEMA_ID,
        "objects": [],
        "tests": {
            UNTRACKED_READER: _row("tests/test_entry.py", [ENTRY_POINTS]),
            TRACKED_READER: _row("tests/test_table.py", [TABLE]),
            PLAIN: _row("tests/test_plain.py", []),
        },
        "digests": {path: tis.content_digest(text.encode()) for path, text in recorded.items()},
        "import_time": [],
        "import_reads": {},
    }


def _install(tmp_path: Path, payload: dict[str, Any]) -> Path:
    """_TREE committed with ``payload`` installed, and the ignored egg-info file on disk."""
    repo = nf02054._install_map(tmp_path / "repo", _TREE, json.dumps(payload).encode())
    target = repo / ENTRY_POINTS
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(ENTRY_TEXT.encode("utf-8"))
    return repo


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _install(tmp_path, _map())


def test_an_untracked_dependency_with_unchanged_content_is_not_stale(repo: Path) -> None:
    selection = tis.select_tests(repo, "HEAD")

    assert not selection.full_suite_required, selection.full_suite_reasons
    assert selection.changed_paths == ()
    assert selection.selected == {}


def test_an_untracked_dependency_with_changed_content_is_stale(repo: Path) -> None:
    (repo / ENTRY_POINTS).write_bytes(b"[console_scripts]\napp = app.cli:other\n")

    assert nf02054._selected(repo) == {UNTRACKED_READER: (f"stale:{ENTRY_POINTS}",)}


def test_a_deleted_untracked_dependency_is_stale(repo: Path) -> None:
    (repo / ENTRY_POINTS).unlink()

    assert nf02054._selected(repo) == {UNTRACKED_READER: (f"stale:{ENTRY_POINTS}",)}


def test_a_tracked_dependency_whose_base_blob_differs_from_the_record_is_still_stale(
    tmp_path: Path,
) -> None:
    # The map recorded a table the commit does not hold: the base blob decides, as before.
    repo = _install(tmp_path, _map(recorded_table="y\n"))

    assert nf02054._selected(repo) == {TRACKED_READER: (f"stale:{TABLE}",)}


def test_a_tracked_dependency_is_not_judged_by_disk(tmp_path: Path) -> None:
    # The recorded digest matches the working-tree edit but not the base blob: still stale.
    repo = _install(tmp_path, _map(recorded_table="z\n"))
    (repo / TABLE).write_bytes(b"z\n")

    # The edit makes it a working-tree change too, so only the stale reason proves the base blob decided.
    assert f"stale:{TABLE}" in tis.select_tests(repo, "HEAD").selected[TRACKED_READER]


def test_tracked_ness_is_resolved_with_one_git_call(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []
    real = tis._git_names

    def counting(root: Path, args: Any) -> list[str]:
        calls.append(tuple(args))
        return real(root, args)

    monkeypatch.setattr(tis, "_git_names", counting)

    tis.select_tests(repo, "HEAD")

    assert calls.count(("ls-files", "-z", "--cached")) == 1
