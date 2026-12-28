"""NF-2026-03192: fewer tests selected for every change, unknown still always selected.

1. a skipped test is a complete record for the platform that recorded it;
2. an opaque child is hit by a loadable change only, not by a document or a test module;
3. a ``-c`` payload or a script outside the repository that imports only the standard
   library has no child entry, and every other ``*`` carries its reason.

Two fixture repositories are recorded once by a real ``pytest -p
aiworkhub.test_impact_recorder`` run; each selection test installs the map and changes one
thing. The scan, the sink and the shard reader are also driven directly.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from test_test_impact_nf02054 import (
    _INI,
    _MAP,
    _edit,
    _install_map,
    _make_repo,
    _record,
    _selected,
    recorder,
    tis,
)

_WHOLE = tis.WHOLE_REPOSITORY

# -- the skip fixture ----------------------------------------------------------------------

_SKIP_TREE = {
    **_INI,
    "src/app/__init__.py": "",
    "src/app/core.py": "def alpha():\n    return 1\n",
    "src/app/unrelated.py": "VALUE = 1\n",
    "tests/test_plain.py": "from app import core\n\n\ndef test_plain():\n    assert core.alpha() == 1\n",
    "tests/test_marked_skip.py": (
        "import pytest\n\n\n@pytest.mark.skip(reason='not here')\ndef test_marked_skip():\n    assert True\n"
    ),
    "tests/test_call_skip.py": "import pytest\n\n\ndef test_call_skip():\n    pytest.skip('not here')\n",
    "tests/test_failing.py": "def test_failing():\n    raise RuntimeError('really broken')\n",
}
PLAIN = "tests/test_plain.py::test_plain"
MARKED = "tests/test_marked_skip.py::test_marked_skip"
CALL_SKIP = "tests/test_call_skip.py::test_call_skip"
FAILING = "tests/test_failing.py::test_failing"
SKIPS = (MARKED, CALL_SKIP)


@pytest.fixture(scope="module")
def skip_recording(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    repo = _make_repo(tmp_path_factory.mktemp("impact_skip") / "repo", _SKIP_TREE)
    return _record(repo, "0", check=False)  # test_failing fails: a failure is a complete session


def _skip_repo(recording: bytes, tmp_path: Path, mutate=None) -> Path:  # noqa: ANN001
    """A fresh tree holding the recorded map, optionally rewritten by ``mutate(payload)``."""
    if mutate is not None:
        payload = json.loads(recording)
        mutate(payload)
        recording = json.dumps(payload).encode("utf-8")
    return _install_map(tmp_path / "repo", _SKIP_TREE, recording)


def _touch_unrelated(repo: Path) -> None:
    _edit(repo, "src/app/unrelated.py", "VALUE = 1", "VALUE = 2")  # no recorded row depends on it


def test_a_skipped_row_is_marked_and_the_map_names_its_platform(skip_recording: bytes) -> None:
    payload = json.loads(skip_recording)
    assert payload[tis.PLATFORM_KEY] == tis.current_platform()
    tests = payload["tests"]
    for nodeid in SKIPS:
        assert tests[nodeid]["incomplete"] is True, nodeid
        assert tests[nodeid][tis.SKIPPED_KEY] is True, nodeid
    assert tis.SKIPPED_KEY not in tests[FAILING]  # a failure is no skip
    assert tests[FAILING]["incomplete"] is True
    assert tests[PLAIN]["incomplete"] is False
    assert tis.SKIPPED_KEY not in tests[PLAIN]


def test_a_skip_is_not_selected_for_an_unrelated_change_on_its_own_platform(
    skip_recording: bytes, tmp_path: Path
) -> None:
    repo = _skip_repo(skip_recording, tmp_path)
    _touch_unrelated(repo)
    selected = _selected(repo)
    assert set(selected) == {FAILING}  # the failure is still unknown
    assert selected[FAILING] == ("incomplete_record",)
    assert set(_selected(repo, platform=tis.current_platform())) == {FAILING}


def test_a_skip_is_selected_when_the_selection_is_for_another_platform(
    skip_recording: bytes, tmp_path: Path
) -> None:
    repo = _skip_repo(skip_recording, tmp_path)
    _touch_unrelated(repo)
    other = "plan9"  # no platform ``current_platform`` names
    selected = _selected(repo, platform=other)
    assert set(selected) == {FAILING, *SKIPS}
    assert all(selected[nodeid] == ("incomplete_record",) for nodeid in selected)


def test_a_skip_is_selected_when_the_map_has_no_platform(skip_recording: bytes, tmp_path: Path) -> None:
    repo = _skip_repo(skip_recording, tmp_path, lambda payload: payload.pop(tis.PLATFORM_KEY))
    _touch_unrelated(repo)
    assert set(_selected(repo)) == {FAILING, *SKIPS}


def test_a_map_recorded_on_another_platform_selects_its_skips(skip_recording: bytes, tmp_path: Path) -> None:
    def elsewhere(payload: dict) -> None:
        payload[tis.PLATFORM_KEY] = "plan9"

    repo = _skip_repo(skip_recording, tmp_path, elsewhere)
    _touch_unrelated(repo)
    assert set(_selected(repo)) == {FAILING, *SKIPS}


def test_an_old_row_without_the_skipped_mark_stays_selected(skip_recording: bytes, tmp_path: Path) -> None:
    def old_rows(payload: dict) -> None:
        for row in payload["tests"].values():
            row.pop(tis.SKIPPED_KEY, None)

    repo = _skip_repo(skip_recording, tmp_path, old_rows)
    _touch_unrelated(repo)
    assert set(_selected(repo)) == {FAILING, *SKIPS}


def test_a_skipped_mark_on_a_complete_row_changes_nothing(skip_recording: bytes, tmp_path: Path) -> None:
    def mark(payload: dict) -> None:
        payload["tests"][PLAIN][tis.SKIPPED_KEY] = True

    repo = _skip_repo(skip_recording, tmp_path, mark)
    _edit(repo, "src/app/core.py", "return 1", "return 1 + 0")
    assert PLAIN in _selected(repo)  # executed code still selects it


def test_a_failure_after_a_skip_is_not_a_complete_record() -> None:
    sink = recorder._Sink()
    sink.fail("setup:Skipped", skipped=True)
    assert sink.row("tests/test_a.py")[tis.SKIPPED_KEY] is True
    sink.fail("teardown:OSError")
    row = sink.row("tests/test_a.py")
    assert row["incomplete"] is True
    assert tis.SKIPPED_KEY not in row


def test_a_skip_survives_the_shard_round_trip_and_a_failure_in_another_shard_wins(tmp_path: Path) -> None:
    def shard(name: str, **row: object) -> Path:
        base = {"file": "tests/test_a.py", "code": [], "reads": [], "children": [], "incomplete": True}
        payload = {
            "schema_id": recorder.SHARD_SCHEMA_ID,
            "tests": {"tests/test_a.py::test_a": {**base, **row}},
            "gaps": [],
            "import_time": [],
            "import_reads": {},
        }
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    skipped = shard("one", **{tis.SKIPPED_KEY: True, tis.INCOMPLETE_REASONS_KEY: {"setup:Skipped": 1}})
    failed = shard("two", **{tis.INCOMPLETE_REASONS_KEY: {"call:RuntimeError": 1}})
    row = recorder._read_shards([skipped]).rows["tests/test_a.py::test_a"].row("tests/test_a.py")
    assert row[tis.SKIPPED_KEY] is True
    both = recorder._read_shards([skipped, failed]).rows["tests/test_a.py::test_a"].row("tests/test_a.py")
    assert both["incomplete"] is True
    assert tis.SKIPPED_KEY not in both


# -- the child fixture ---------------------------------------------------------------------

_RUN = "import subprocess\nimport sys\n\n\n"
_CHILD_TREE = {
    **_INI,
    "src/app/__init__.py": "",
    "src/app/core.py": "def alpha():\n    return 1\n",
    "src/app/dyn.py": "import importlib\n\n\ndef load(name):\n    return importlib.import_module(name)\n",
    "src/app/notes.txt": "x\n",
    "docs/guide.md": "guide\n",
    "tests/test_other.py": "def test_other():\n    assert True\n",
    "tests/test_std_child.py": (
        _RUN + "def test_std_child():\n"
        "    subprocess.run([sys.executable, '-c', 'import sys; sys.exit(0)'], capture_output=True)\n"
    ),
    "tests/test_repo_child.py": (
        _RUN + "def test_repo_child():\n"
        "    subprocess.run([sys.executable, '-c', 'import app.core'], capture_output=True)\n"
    ),
    "tests/test_dynamic_child.py": (
        _RUN + "def test_dynamic_child():\n"
        "    code = \"import importlib; importlib.import_module('app.core')\"\n"
        "    subprocess.run([sys.executable, '-c', code], capture_output=True)\n"
    ),
    "tests/test_exec_child.py": (
        _RUN + "def test_exec_child():\n    subprocess.run([sys.executable, '-c', \"exec('pass')\"], capture_output=True)\n"
    ),
    "tests/test_script_child.py": (
        _RUN + "def test_script_child(tmp_path):\n"
        "    script = tmp_path / 'outside.py'\n"
        "    script.write_text('import json\\nprint(json.dumps(1))\\n', encoding='utf-8')\n"
        "    subprocess.run([sys.executable, str(script)], capture_output=True)\n"
    ),
    "tests/test_opaque_child.py": (
        _RUN + "def test_opaque_child():\n"
        "    subprocess.run([sys.executable, '-m', 'app.dyn'], capture_output=True)\n"
    ),
}
STD = "tests/test_std_child.py::test_std_child"
REPO_CHILD = "tests/test_repo_child.py::test_repo_child"
DYNAMIC = "tests/test_dynamic_child.py::test_dynamic_child"
EXEC = "tests/test_exec_child.py::test_exec_child"
SCRIPT = "tests/test_script_child.py::test_script_child"
OPAQUE = "tests/test_opaque_child.py::test_opaque_child"
NARROWED = {STD, REPO_CHILD, SCRIPT}
UNNARROWED = {DYNAMIC, EXEC, OPAQUE}


@pytest.fixture(scope="module")
def child_recording(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    return _record(_make_repo(tmp_path_factory.mktemp("impact_child") / "repo", _CHILD_TREE), "0")


@pytest.fixture
def child_repo(child_recording: bytes, tmp_path: Path) -> Path:
    return _install_map(tmp_path / "repo", _CHILD_TREE, child_recording)


def test_a_standard_library_child_has_no_entry_and_the_rest_name_their_reason(child_recording: bytes) -> None:
    tests = json.loads(child_recording)["tests"]
    assert tests[STD]["children"] == []
    assert tests[SCRIPT]["children"] == []  # a script outside the repository, standard library only
    assert tests[REPO_CHILD]["children"] == ["src/app/__init__.py", "src/app/core.py"]
    for nodeid in (STD, SCRIPT, REPO_CHILD):
        assert tis.CHILD_REASONS_KEY not in tests[nodeid], nodeid
        assert tests[nodeid]["incomplete"] is False, nodeid
    assert tests[DYNAMIC]["children"] == [_WHOLE]
    assert tests[DYNAMIC][tis.CHILD_REASONS_KEY] == {"unseen_module:importlib": 1}
    assert tests[EXEC]["children"] == [_WHOLE]
    assert tests[EXEC][tis.CHILD_REASONS_KEY] == {"unseen_code:exec": 1}
    assert tests[OPAQUE]["children"] == ["src/app/__init__.py", "src/app/dyn.py"]


def test_a_changed_document_outside_the_package_selects_no_opaque_closure(child_repo: Path) -> None:
    _edit(child_repo, "docs/guide.md", "guide", "guide, revised")
    selected = _selected(child_repo)
    # a ``*`` child can run anything, so it still takes any change; an opaque closure cannot load it
    assert set(selected) == {DYNAMIC, EXEC}
    assert all(selected[nodeid] == ("subprocess:docs/guide.md",) for nodeid in selected)


def test_a_changed_test_module_selects_no_opaque_closure(child_repo: Path) -> None:
    _edit(child_repo, "tests/test_other.py", "assert True", "assert 1 == 1")
    selected = _selected(child_repo)
    assert set(selected) >= {DYNAMIC, EXEC}  # the ``*`` children still take any change
    assert all("subprocess:tests/test_other.py" in selected[nodeid] for nodeid in (DYNAMIC, EXEC))
    assert not set(selected) & (NARROWED | {OPAQUE})


def test_a_changed_data_file_in_the_package_selects_every_opaque_child(child_repo: Path) -> None:
    _edit(child_repo, "src/app/notes.txt", "x", "y")
    selected = _selected(child_repo)
    assert set(selected) >= UNNARROWED
    assert not set(selected) & {STD, SCRIPT}
    assert all("subprocess:src/app/notes.txt" in selected[nodeid] for nodeid in UNNARROWED)


def test_a_changed_product_module_still_selects_every_opaque_child(child_repo: Path) -> None:
    _edit(child_repo, "src/app/core.py", "return 1", "return 1 + 0")
    selected = _selected(child_repo)
    assert set(selected) >= UNNARROWED | {REPO_CHILD}
    assert not set(selected) & {STD, SCRIPT}
    assert all("subprocess:src/app/core.py" in selected[nodeid] for nodeid in UNNARROWED)


def test_a_map_without_the_child_reasons_is_read_as_before(child_recording: bytes, tmp_path: Path) -> None:
    payload = json.loads(child_recording)
    for row in payload["tests"].values():
        row.pop(tis.CHILD_REASONS_KEY, None)
    repo = _install_map(tmp_path / "repo", _CHILD_TREE, json.dumps(payload).encode("utf-8"))
    _edit(repo, "src/app/core.py", "return 1", "return 1 + 0")
    assert set(_selected(repo)) >= UNNARROWED | {REPO_CHILD}
    explained = tis.explain_children(payload)
    assert explained["whole_repository"] == len(UNNARROWED - {OPAQUE})  # OPAQUE is narrowed to its entries
    assert explained["reasons"] == {tis.UNEXPLAINED_INCOMPLETE: explained["whole_repository"]}


def test_explain_children_counts_each_reason(child_recording: bytes) -> None:
    explained = tis.explain_children(json.loads(child_recording))
    assert explained["reasons"]["unseen_module:importlib"] == 1
    assert explained["reasons"]["unseen_code:exec"] == 1
    assert explained["whole_repository"] == sum(explained["reasons"].values())


def test_child_can_load_is_a_python_file_that_is_no_test_module_or_a_package_data_file() -> None:
    prefixes = ("src/", "tools/pkg/")
    assert tis.child_can_load("src/app/core.py", prefixes)
    assert tis.child_can_load("tests/helpers.py", prefixes)  # a helper no pytest run collects
    assert tis.child_can_load("src/app/notes.txt", prefixes)
    assert tis.child_can_load("tools/pkg/data.json", prefixes)
    assert not tis.child_can_load("tests/test_x.py", prefixes)
    assert not tis.child_can_load("tests/sub/x_test.py", prefixes)
    assert not tis.child_can_load("docs/guide.md", prefixes)
    assert not tis.child_can_load("README.md", prefixes)


# -- the scan ------------------------------------------------------------------------------

_EXISTING = {"src/app/__init__.py", "src/app/core.py"}


def _scan(source: str | bytes) -> tuple[set[str], str | None]:
    scan = tis.scan_child_source(source, _EXISTING.__contains__)
    return set(scan.entries), scan.reason


@pytest.mark.parametrize(
    "source",
    ["pass", "import sys; sys.exit(0)", "import os, json\nprint(os.getcwd(), json.dumps(1))", "from os import path"],
)
def test_a_standard_library_only_source_has_no_entry(source: str) -> None:
    assert _scan(source) == (set(), None)


def test_a_repository_import_is_the_entry() -> None:
    assert _scan("import sys\nimport app.core") == ({"src/app/__init__.py", "src/app/core.py"}, None)
    assert _scan("from app import core") == ({"src/app/__init__.py", "src/app/core.py"}, None)


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("import importlib", "unseen_module:importlib"),
        ("import runpy; runpy.run_module('x')", "unseen_module:runpy"),
        ("__import__('app.core')", "unseen_code:dynamic_import"),
        ("exec('pass')", "unseen_code:exec"),
        ("eval('1')", "unseen_code:eval"),
        ("import subprocess", "unseen_module:subprocess"),
        ("import multiprocessing", "unseen_module:multiprocessing"),
        ("import os\nos.system('x')", "process_launch:system"),
        ("from os import execv", "process_launch:execv"),
        ("import os\nos.spawnv(0, 'x', [])", "process_launch:spawnv"),
        ("open('data.txt')", "file_access:open"),
        ("import io\nio.FileIO('data.txt')", "file_access:FileIO"),
        ("import os\nos.listdir('src')", "file_access:listdir"),
        ("import sqlite3; sqlite3.connect('data.sqlite')", "unseen_module:sqlite3"),
        ("import app.core, shutil; shutil.copyfile('a', 'b')", "unseen_module:shutil"),
        ("from logging import config", "unseen_module:logging"),
        ("import numpy", "non_stdlib_import:numpy"),
        ("from . import x", "relative_import"),
        ("def broken(:", "payload_unparsable"),
        pytest.param("x = 1\n" * tis.MAX_CHILD_SOURCE, "payload_oversized", id="oversized"),
    ],
)
def test_everything_else_keeps_the_whole_repository_with_its_reason(source: str, reason: str) -> None:
    entries, found = _scan(source)
    assert found == reason
    assert entries == set()


def test_an_executable_path_is_no_process_launch() -> None:
    assert _scan("import sys; print(sys.executable)") == (set(), None)


def test_a_standard_library_name_shadowed_by_a_local_module_is_not_the_standard_library() -> None:
    scan = tis.scan_child_source("import json", _EXISTING.__contains__, shadowed=lambda name: name == "json")
    assert scan.reason == "non_stdlib_import:json"


# -- the recorder's use of it --------------------------------------------------------------


@pytest.fixture
def impact(tmp_path: Path) -> recorder.ImpactRecorder:
    root = tmp_path / "repo"
    for relative in _EXISTING:
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text("", encoding="utf-8")
    return recorder.ImpactRecorder(root, None)


def _outside(impact: recorder.ImpactRecorder, name: str, content: str | bytes) -> Path:
    path = impact.root.parent / "outside" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return path


def test_a_payload_is_scanned_once_per_distinct_content(impact: recorder.ImpactRecorder) -> None:
    cwd = str(impact.root)
    assert impact._child_entries(["-c", "import sys"], cwd) == (set(), None)
    assert impact._child_entries(["-c", "import sys"], cwd) == (set(), None)
    assert impact.scan_stats == {"hits": 1, "misses": 1}
    assert impact.child_entries(["-c", "import app.core"], cwd) == {"src/app/__init__.py", "src/app/core.py"}


def test_the_scan_cache_is_bounded(impact: recorder.ImpactRecorder, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recorder, "_SCAN_CACHE_LIMIT", 3)
    for number in range(10):
        impact._child_entries(["-c", f"x = {number}"], str(impact.root))
    assert len(impact._scan_cache) == 3


def test_a_script_outside_the_repository_is_read_and_scanned(impact: recorder.ImpactRecorder) -> None:
    cwd = str(impact.root)
    quiet = _outside(impact, "quiet.py", "import json\nprint(json.dumps(1))\n")
    assert impact._child_entries([str(quiet)], cwd) == (set(), None)
    uses_repo = _outside(impact, "uses_repo.py", "import app.core\n")
    assert impact._child_entries([str(uses_repo)], cwd) == ({"src/app/__init__.py", "src/app/core.py"}, None)
    dynamic = _outside(impact, "dynamic.py", "import importlib\n")
    assert impact._child_entries([str(dynamic)], cwd) == ({_WHOLE}, "unseen_module:importlib")


def test_an_unreadable_or_oversized_script_keeps_the_whole_repository(impact: recorder.ImpactRecorder) -> None:
    cwd = str(impact.root)
    missing = impact.root.parent / "outside" / "missing.py"
    assert impact._child_entries([str(missing)], cwd) == ({_WHOLE}, "script_unreadable")
    assert impact._child_entries([str(missing.parent)], cwd) == ({_WHOLE}, "script_unreadable")
    large = _outside(impact, "large.py", "x = 1\n" * tis.MAX_CHILD_SOURCE)
    assert impact._child_entries([str(large)], cwd) == ({_WHOLE}, "payload_oversized")
    # only a regular file is opened: a directory (like a FIFO or ``CON``) is never read
    assert impact._child_entries([str(large.parent)], cwd) == ({_WHOLE}, "script_unreadable")
    assert impact._child_entries(["-c", "x = 1;" * tis.MAX_CHILD_SOURCE], cwd) == ({_WHOLE}, "payload_oversized")


def test_a_script_beside_a_module_of_a_standard_library_name_is_not_narrowed(
    impact: recorder.ImpactRecorder,
) -> None:
    script = _outside(impact, "shadowed.py", "import json\n")
    _outside(impact, "json.py", "")
    assert impact._child_entries([str(script)], str(impact.root)) == ({_WHOLE}, "non_stdlib_import:json")


def test_the_other_unnarrowed_children_name_their_reason(impact: recorder.ImpactRecorder) -> None:
    cwd = str(impact.root)
    assert impact._child_entries(["-"], cwd) == ({_WHOLE}, "stdin")
    assert impact._child_entries([], cwd) == ({_WHOLE}, "stdin")
    assert impact._child_entries(["-m", "no_such_module_here"], cwd) == ({_WHOLE}, "module_unresolved")
    assert impact._child_entries(["-V"], cwd) == (set(), None)
    assert impact._child_entries(["-m", "app.core"], cwd) == ({"src/app/__init__.py", "src/app/core.py"}, None)


def test_a_failing_scan_never_reaches_the_traced_program(
    impact: recorder.ImpactRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("scan blew up")

    monkeypatch.setattr(tis, "scan_child_source", broken)
    assert impact._child_entries(["-c", "import sys"], str(impact.root)) == ({_WHOLE}, "scan_error:RuntimeError")
    assert impact.child_entries(["-c", "import sys"], str(impact.root)) == {_WHOLE}
    assert not impact._scan_cache  # a failure is not remembered


def test_the_recorded_map_sits_where_the_selector_reads_it(skip_recording: bytes, tmp_path: Path) -> None:
    repo = _skip_repo(skip_recording, tmp_path)
    assert (repo / _MAP).read_bytes() == skip_recording
