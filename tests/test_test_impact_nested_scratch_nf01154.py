"""NF-2026-01154: the recorder and the selector agree on ``.scratch``: top-level only.

The recorder used to drop a path with a ``.scratch`` segment at any depth while the selector
ignored only a top-level ``.scratch/``, so a tracked ``fixtures/.scratch/x.json`` read by a
test was never a dependency and its change selected no test. Both now call the selector's
one predicate, ``is_scratch``.

The fixture repositories and the recordings come from tests/test_test_impact_nf02054.py's
helpers.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _place in (_SRC, _TESTS):
    if str(_place) not in sys.path:
        sys.path.insert(0, str(_place))

import test_test_impact_nf02054 as nf02054  # noqa: E402 -- the owner of the fixture helpers

from aiworkhub import test_impact_recorder as recorder  # noqa: E402
from aiworkhub import test_impact_select as tis  # noqa: E402

NESTED = "fixtures/.scratch/x.json"
TOP_LEVEL = ".scratch/y.json"
READER = "tests/test_reader.py::test_reader"
_READER_TEST = '''\
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_reader():
    assert (ROOT / "fixtures" / ".scratch" / "x.json").read_text(encoding="utf-8") == "{}\\n"
    top = ROOT / ".scratch"
    top.mkdir(exist_ok=True)
    (top / "y.json").write_text("[]\\n", encoding="utf-8")
    assert (top / "y.json").read_text(encoding="utf-8") == "[]\\n"
'''
_TREE = {
    "pytest.ini": "[pytest]\npythonpath = src\ntestpaths = tests\n",
    ".gitignore": ".aiworkhub/\n__pycache__/\n/.scratch/\n",
    "src/app/__init__.py": "",
    NESTED: "{}\n",
    "tests/test_reader.py": _READER_TEST,
}


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (".scratch/a/b.json", True),
        (".scratch/y.json", True),
        ("fixtures/.scratch/x.json", False),
        ("src/app/core.py", False),
        ("tests/.scratch/a/b.json", False),
    ],
)
def test_the_scratch_predicate_is_top_level_only(path: str, expected: bool) -> None:
    assert tis.is_scratch(path) is expected
    # The selector's ignore rule is built on it: a nested .scratch is not ignored.
    assert tis.is_ignored(path) is expected


def test_the_recorder_keeps_a_nested_scratch_read_and_drops_a_top_level_one(tmp_path: Path) -> None:
    root = str(tmp_path)
    nested = recorder.repo_relative([root], os.path.join(root, *NESTED.split("/")))
    assert nested == NESTED
    assert recorder.repo_relative([root], os.path.join(root, *TOP_LEVEL.split("/"))) is None


def test_a_recorded_nested_scratch_read_is_a_dependency_and_its_change_selects_the_test(
    tmp_path: Path,
) -> None:
    recorded = nf02054._make_repo(tmp_path / "recorded", _TREE)

    payload = json.loads(nf02054._record(recorded, "0").decode("utf-8"))

    row = payload["tests"][READER]
    assert row["reads"] == [NESTED]
    assert TOP_LEVEL not in json.dumps(payload)

    repo = nf02054._install_map(tmp_path / "repo", _TREE, json.dumps(payload).encode("utf-8"))
    assert nf02054._selected(repo) == {}
    nf02054._edit(repo, NESTED, "{}", '{"a": 1}')

    assert nf02054._selected(repo) == {READER: (f"reads:{NESTED}",)}
