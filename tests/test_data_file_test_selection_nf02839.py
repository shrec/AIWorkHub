"""NF-2026-02839: a changed data file selects the tests that open it by segments.

When only ``data/x.json`` changes, a test that opens it as ``ROOT / 'data' / 'x.json'``
or ``os.path.join(ROOT, 'data', 'x.json')`` never spells the full path, and the basename
``x.json`` is too short to name the file alone. The parent-directory literal followed by
the basename literal (:func:`aiworkhub.test_impact_select.path_segment_pattern`) now names
it in the static neighbour lane and in the contract lane; a bare ``'x.json'`` or another
directory's ``x.json`` still selects nothing.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import test_impact_select as tis

DATA = "data/x.json"
MOD = "src/pkg/mod.py"
SLASH = "tests/test_slash.py"
JOIN = "tests/test_join.py"
LITERAL = "tests/test_literal.py"
PARENT = "tests/test_parent.py"
BARE = "tests/test_bare.py"
OTHER = "tests/test_other.py"
POSITIVE = (JOIN, LITERAL, PARENT, SLASH)
NEGATIVE = (BARE, OTHER)
_FILES = {
    ".gitignore": ".aiworkhub/\n__pycache__/\n",
    DATA: '{"v": 1}\n',
    "other/x.json": '{"v": 0}\n',
    "src/pkg/__init__.py": "",
    MOD: "def f():\n    return 1\n",
    SLASH: (
        "from pathlib import Path\n\nROOT = Path(__file__).resolve().parents[1]\n\n\n"
        "def test_slash():\n    assert (ROOT / 'data' / 'x.json').read_text()\n"
    ),
    JOIN: (
        "import os\n\nROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n\n\n"
        "def test_join():\n    with open(os.path.join(ROOT, 'data', 'x.json')) as handle:\n"
        "        assert handle.read()\n"
    ),
    LITERAL: "def test_literal():\n    assert open('data/x.json').read()\n",
    PARENT: (
        "from pathlib import Path\n\n\ndef test_parent():\n"
        '    assert (Path(__file__).parent.parent / "data" / "x.json").read_text()\n'
    ),
    BARE: "def test_bare():\n    assert 'x.json'\n",
    OTHER: (
        "from pathlib import Path\n\nROOT = Path(__file__).resolve().parents[1]\n\n\n"
        "def test_other():\n    assert (ROOT / 'other' / 'x.json').read_text()\n"
    ),
}
_TESTS = {
    SLASH: "test_slash",
    JOIN: "test_join",
    LITERAL: "test_literal",
    PARENT: "test_parent",
    BARE: "test_bare",
    OTHER: "test_other",
}
_GIT_DATE = "2026-01-01 00:00:00 +0000"


def _git(repo: Path, *args: str) -> str:
    argv = [
        "git", "-c", "user.name=impact", "-c", "user.email=impact@example.invalid",
        "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args,
    ]
    env = dict(os.environ, GIT_AUTHOR_DATE=_GIT_DATE, GIT_COMMITTER_DATE=_GIT_DATE)
    return subprocess.run(argv, cwd=repo, check=True, capture_output=True, text=True, env=env).stdout


def _map_payload(root: Path, *, with_data: bool) -> dict[str, Any]:
    """A fresh map in which no test recorded reading the data file."""
    recorded = [MOD, *_TESTS] + ([DATA] if with_data else [])
    return {
        "schema_id": tis.SCHEMA_ID,
        "objects": [f"{MOD}::f"],
        "tests": {
            f"{path}::{name}": {"file": path, "code": [], "reads": [], "children": [], "incomplete": False}
            for path, name in _TESTS.items()
        },
        "digests": {path: tis.content_digest((root / path).read_bytes()) for path in recorded},
        "import_time": [],
        "import_reads": {},
    }


def _make_tree(path: Path, *, repository: bool, with_data: bool) -> Path:
    path.mkdir(parents=True)
    for relative, text in _FILES.items():
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    if repository:
        _git(path, "init", "-q", "--template=")
        _git(path, "add", "--", *sorted(_FILES))
        _git(path, "commit", "-q", "-m", "fixture")
    target = tis.map_directory(path) / tis.MAP_FILE_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(_map_payload(path, with_data=with_data)), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _no_testmap(monkeypatch: pytest.MonkeyPatch) -> None:
    """The structural testmap lane relates no test to any module here."""
    monkeypatch.setattr(
        neighbours._advice, "_freshness_states", lambda _root, paths: {p: "fresh" for p in paths}
    )
    monkeypatch.setattr(
        neighbours._advice, "_related_tests", lambda *_a, **_k: ({}, [], False, True)
    )


# --- the shared pattern -----------------------------------------------------------------


def test_the_structural_lane_reuses_the_contract_lane_pattern() -> None:
    assert neighbours._path_segment_pattern is tis.path_segment_pattern


@pytest.mark.parametrize(
    "text",
    [
        "ROOT / 'data' / 'x.json'",
        "os.path.join(ROOT, 'data', 'x.json')",
        'Path(__file__).parent.parent / "data" / "x.json"',
        "ROOT/'data'/'x.json'",
        "ROOT / 'pkg/data' / 'x.json'",
    ],
)
def test_a_segmented_spelling_matches(text: str) -> None:
    source = tis.path_segment_pattern("pkg/data/x.json")
    assert source is not None and re.search(source, text)


@pytest.mark.parametrize(
    "text",
    ["'x.json'", "ROOT / 'other' / 'x.json'", "ROOT / 'mydata' / 'x.json'", "'data' / 'x.jsonl'"],
)
def test_a_bare_or_foreign_spelling_does_not_match(text: str) -> None:
    source = tis.path_segment_pattern(DATA)
    assert source is not None and not re.search(source, text)


def test_a_root_level_path_has_no_segment_pattern() -> None:
    assert tis.path_segment_pattern("x.json") is None
    assert tis.path_segment_pattern("/x.json") is None


def test_the_bare_basename_rule_keeps_its_minimum() -> None:
    assert neighbours._MIN_BASENAME_CHARS == 8
    assert tis.CONTRACT_MIN_LITERAL_CHARS == 8
    assert neighbours._distinctive_basename(DATA) == ""


# --- the static neighbour lane ----------------------------------------------------------


def test_the_static_lane_selects_the_tests_that_open_the_data_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_tree(tmp_path / "canonical", repository=False, with_data=False)
    candidate = _make_tree(tmp_path / "candidate", repository=True, with_data=False)
    (candidate / DATA).write_bytes(b'{"v": 2}\n')
    monkeypatch.setattr(neighbours, "MAX_REFERENCING_TESTS", 50)
    selection = neighbours.select_neighbour_tests(root, [DATA], [], candidate_root=candidate)
    assert selection.lane == neighbours.LANE_STRUCTURAL
    # Every spelling ranks as a full-path hit: path order among them.
    assert selection.referencing == POSITIVE
    assert selection.tests == POSITIVE
    assert selection.referencing_omitted == 0
    assert selection.production_paths == (DATA,)


# --- the contract lane ------------------------------------------------------------------


def test_the_contract_lane_selects_the_tests_that_open_the_data_file(tmp_path: Path) -> None:
    repo = _make_tree(tmp_path / "repo", repository=True, with_data=True)
    (repo / DATA).write_bytes(b'{"v": 2}\n')
    selection = tis.select_tests(repo, "HEAD")
    assert not selection.full_suite_required, selection.full_suite_reasons
    for test in POSITIVE:
        assert f"names_path:{DATA}" in selection.contract_neighbours.get(test, ()), test
        assert f"names_path:{DATA}" in selection.selected.get(test, ()), test
    for test in NEGATIVE:
        assert test not in selection.selected
        assert not any(key.startswith(f"{test}::") for key in selection.selected)
