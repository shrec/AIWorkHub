"""NF-2026-01148: pytest's in-repository basetemp is never a test-impact dependency.

A release cut hands pytest ``--basetemp=.scratch/release/VERSION/b``, so the recorder kept
what the 0.13.26 suite read back from its tmp_path as dependencies. No base has a blob under
the untracked ``.scratch/``, so each one was stale for ever: with no changed path at all the
selector picked all 1284 test files (``stale:`` through tests/conftest.py), and the cut fell
back to the whole suite (``impact_map_stale_dependency:.scratch/...``). The recorder now
records nothing under ``.scratch/`` nor under the session's in-repository basetemp, and the
selector and the cut ignore what an older map recorded there, so such a map narrows at once.

The fixture repositories and the recordings come from tests/test_test_impact_nf02054.py's
helpers. The cut's own checks are tested beside the other release cut progress tests, in
tests/test_release_cut_node_progress_resume_nf01131.py.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _place in (_SRC, _TESTS):
    if str(_place) not in sys.path:
        sys.path.insert(0, str(_place))

import test_test_impact_nf02054 as nf02054  # noqa: E402 -- the owner of the fixture helpers

from aiworkhub import test_impact_recorder as recorder  # noqa: E402
from aiworkhub import test_impact_select as tis  # noqa: E402

# The 0.13.26 cut's basetemp, and what its xdist workers' tests left there.
BASETEMP = ".scratch/release/0.13.26/b"
REPORT = f"{BASETEMP}/popen-gw0/nf011630/report.xml"
GENERATED = f"{BASETEMP}/popen-gw1/test_generated0/generated.py"
SCRIPT = f"{BASETEMP}/popen-gw2/test_script0/child.py"
LOCK = f"{BASETEMP}/popen-gw3/session0/lock.json"
SCRATCH_FILES = {
    REPORT: "<testsuite/>\n",
    GENERATED: "def helper():\n    return 1\n",
    SCRIPT: "print('child')\n",
    LOCK: "{}\n",
}

ALPHA = "tests/test_alpha.py::test_alpha"
BETA = "tests/test_beta.py::test_beta"
PLAIN = "tests/test_plain.py::test_plain"
# Not even .gitignore keeps .scratch/ out of this tree: the selector does.
_TREE = {
    "pytest.ini": "[pytest]\npythonpath = src\ntestpaths = tests\n",
    ".gitignore": ".aiworkhub/\n__pycache__/\n",
    "src/app/__init__.py": "",
    "src/app/core.py": "def alpha():\n    return 1\n\n\ndef beta():\n    return 2\n",
    "tests/conftest.py": "from app import core  # noqa: F401\n",
    "tests/test_alpha.py": "from app import core\n\n\ndef test_alpha():\n    assert core.alpha() == 1\n",
    "tests/test_beta.py": "from app import core\n\n\ndef test_beta():\n    assert core.beta() == 2\n",
    "tests/test_plain.py": "def test_plain():\n    assert True\n",
}


def _row(file: str, code: list[int], reads: list[str], children: list[str]) -> dict[str, Any]:
    return {"file": file, "code": code, "reads": reads, "children": children, "incomplete": False}


def _old_map() -> dict[str, Any]:
    """What a recorder before NF-2026-01148 wrote for _TREE run with ``--basetemp=BASETEMP``.

    test_alpha read back a report it wrote, test_beta ran a module it generated, test_plain
    launched a script it wrote, and a read at import time is credited to tests/conftest.py,
    which every test file under tests/ runs after.
    """
    tests = {
        ALPHA: _row("tests/test_alpha.py", [0], [REPORT], []),
        BETA: _row("tests/test_beta.py", [1, 2], [], []),
        PLAIN: _row("tests/test_plain.py", [], [], [SCRIPT]),
    }
    tracked = ("src/app/core.py", "tests/test_alpha.py", "tests/test_beta.py", "tests/test_plain.py")
    recorded = {**{path: _TREE[path] for path in tracked}, **SCRATCH_FILES}
    return {
        "schema_id": tis.SCHEMA_ID,
        "objects": ["src/app/core.py::alpha", "src/app/core.py::beta", f"{GENERATED}::helper"],
        "tests": tests,
        "digests": {path: tis.content_digest(text.encode()) for path, text in recorded.items()},
        "import_time": [],
        "import_reads": {LOCK: ["tests/conftest.py"]},
    }


@pytest.fixture
def old_map_repo(tmp_path: Path) -> Path:
    """_TREE committed with that map installed, and the scratch files as the cut left them."""
    repo = nf02054._install_map(tmp_path / "repo", _TREE, json.dumps(_old_map()).encode())
    for relative, text in SCRATCH_FILES.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    return repo


def test_a_map_whose_only_stale_entries_are_basetemp_reads_selects_nothing_unchanged(
    old_map_repo: Path,
) -> None:
    # Before NF-2026-01148 every test file was selected with nothing changed: stale:REPORT,
    # stale:GENERATED and stale:SCRIPT for the tests that recorded them, and
    # conftest:tests/conftest.py:stale:LOCK for every test file under tests/; the untracked
    # scratch files were changed paths as well.
    selection = tis.select_tests(old_map_repo, "HEAD")

    assert not selection.full_suite_required, selection.full_suite_reasons
    assert selection.changed_paths == ()
    assert selection.selected == {}


def test_a_map_whose_only_stale_entries_are_basetemp_reads_selects_what_a_change_reaches(
    old_map_repo: Path,
) -> None:
    nf02054._edit(old_map_repo, "src/app/core.py", "    return 1\n", "    return 1 + 0\n")

    assert nf02054._selected(old_map_repo) == {ALPHA: ("executes:src/app/core.py::alpha",)}


def test_the_recorder_and_the_selector_name_one_scratch_directory(tmp_path: Path) -> None:
    # NF-2026-01154: one top-level-only predicate, owned by the selector, used by both.
    assert all(tis.is_scratch(path) for path in SCRATCH_FILES)
    assert all(tis.is_ignored(path) for path in SCRATCH_FILES)
    assert not tis.is_ignored("src/app/core.py")
    root = str(tmp_path)
    for path in SCRATCH_FILES:
        assert recorder.repo_relative([root], os.path.join(root, *path.split("/"))) is None
    assert recorder.repo_relative([root], os.path.join(root, "src", "a.txt")) == "src/a.txt"


@pytest.mark.parametrize(
    ("place", "skipped"),
    [(("repo", "tmpbase"), True), (("repo",), False), (("elsewhere",), False)],
    ids=["inside_the_repository", "the_repository_itself", "outside_it"],
)
def test_only_a_basetemp_strictly_inside_the_repository_is_skipped(
    tmp_path: Path, place: tuple[str, ...], skipped: bool
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    plugin = recorder.ImpactRecorder(root, None)
    config = SimpleNamespace(option=SimpleNamespace(basetemp=str(tmp_path.joinpath(*place))))

    plugin.skip_basetemp(config)  # type: ignore[arg-type]

    under = str(root / "tmpbase" / "test_a0" / "report.xml")
    assert plugin._relative(under) == (None if skipped else "tmpbase/test_a0/report.xml")
    assert plugin._relative(str(root / "src" / "a.txt")) == "src/a.txt"


TMP = "tests/test_tmp.py::test_tmp"
# Reads back a file it wrote, runs a module it wrote and launches a script it wrote, all in
# its tmp_path; only the read of src/app/table.txt is a repository dependency.
_TMP_TEST = '''\
import subprocess
import sys
from pathlib import Path

TABLE = Path(__file__).resolve().parents[1] / "src" / "app" / "table.txt"


def test_tmp(tmp_path):
    report = tmp_path / "report.xml"
    report.write_text("<testsuite/>", encoding="utf-8")
    assert report.read_text(encoding="utf-8") == "<testsuite/>"
    (tmp_path / "made.py").write_text("def made():\\n    return 7\\n", encoding="utf-8")
    sys.path.insert(0, str(tmp_path))
    try:
        import made
    finally:
        sys.path.remove(str(tmp_path))
    assert made.made() == 7
    (tmp_path / "child.py").write_text("print('child')\\n", encoding="utf-8")
    subprocess.run([sys.executable, str(tmp_path / "child.py")], check=True, capture_output=True)
    assert TABLE.read_text(encoding="utf-8") == "x\\n"
'''
_RECORDED_TREE = {
    "pytest.ini": "[pytest]\npythonpath = src\ntestpaths = tests\n",
    ".gitignore": ".aiworkhub/\n__pycache__/\n",
    "src/app/__init__.py": "",
    "src/app/table.txt": "x\n",
    "tests/test_tmp.py": _TMP_TEST,
    "tests/test_plain.py": "def test_plain():\n    assert True\n",
}


@pytest.mark.parametrize(
    ("basetemp", "workers"),
    [("tmpbase", "0"), ("tmpbase", "2"), (BASETEMP, "2")],
    ids=["in_repository_serial", "in_repository_xdist", "release_cut_xdist"],
)
def test_the_recorder_drops_what_a_test_does_under_an_in_repository_basetemp(
    tmp_path: Path, basetemp: str, workers: str
) -> None:
    repo = nf02054._make_repo(tmp_path / "repo", _RECORDED_TREE)
    # pytest creates the basetemp, not its parents: the cut creates its scratch directory.
    (repo / basetemp).parent.mkdir(parents=True, exist_ok=True)

    text = nf02054._record(repo, workers, f"--basetemp={basetemp}").decode("utf-8")

    # Before NF-2026-01148 the map held report.xml as a read, made.py's made() as code and
    # child.py as the child's entry, each under the basetemp ("tmpbase" is no .scratch/
    # path: only the basetemp exclusion keeps it out), and recorded each one's digest.
    assert basetemp not in text
    payload = json.loads(text)
    assert sorted(payload["tests"]) == [PLAIN, TMP]
    row = payload["tests"][TMP]
    assert row["reads"] == ["src/app/table.txt"]
    # The child script imports only the standard library, so it reaches no repository file
    # (NF-2026-03192); its own path under the basetemp is not recorded either.
    assert row["children"] == []
    assert row["incomplete"] is False
