"""NF-2026-02542: the test-impact lane is usable at accept (first slice).

(a) Every incomplete recorded test names why (``incomplete_reasons``: the phase or audit
event and the exception type), and ``--explain-incomplete`` counts the map's records per
reason. (b) A module-level change that only rebinds names -- an import line, a constant, a
``def`` header -- selects the tests that read the names plus the tests importing the module
directly, and no longer every test under a ``conftest.py`` that imports the module. (c) The
map names the commit it was recorded at (``recorded_head``) when the tree was that commit,
and the accept lane selects from it: a module that moved on canonical since recording is
part of the change set, not an ``impact_map_stale_dependency`` refusal. Unknowns keep the
previous behaviour, which never narrows.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_HERE = Path(__file__).resolve().parent
for _entry in (_HERE.parent / "src", _HERE):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from aiworkhub import accept_neighbour_tests as neighbours  # noqa: E402
from aiworkhub import test_impact_recorder as recorder  # noqa: E402
from aiworkhub import test_impact_select as tis  # noqa: E402
from test_test_impact_nf02054 import _child_env, _edit, _git, _make_repo, _record  # noqa: E402

_MAP = Path(*tis.MAP_DIRECTORY_PARTS, tis.MAP_FILE_NAME)
_INI = {
    "pytest.ini": "[pytest]\npythonpath = src\ntestpaths = tests\n",
    ".gitignore": ".aiworkhub/\n__pycache__/\n",
}
CORE = "src/app/core.py"
OTHER_MODULE = "src/app/other.py"
_TREE = {
    **_INI,
    "src/app/__init__.py": "",
    CORE: "import os\n\n\ndef alpha():\n    return 1\n\n\ndef beta():\n    return 2\n",
    OTHER_MODULE: "from app import core\n\n\ndef gamma():\n    return 3\n",
    # Imported only by the conftest: no test reads it, yet importing it can break them all.
    "src/app/marks.py": "MARK = 1\n",
    "tests/conftest.py": "from app import marks, other  # noqa: F401\n",
    "tests/test_alpha.py": "from app import core\n\n\ndef test_alpha():\n    assert core.alpha() == 1\n",
    "tests/test_beta.py": "from app import core\n\n\ndef test_beta():\n    assert core.beta() == 2\n",
    "tests/test_other.py": "from app import other\n\n\ndef test_other():\n    assert other.gamma() == 3\n",
    "tests/test_plain.py": "def test_plain():\n    assert True\n",
}
ALPHA = "tests/test_alpha.py::test_alpha"
BETA = "tests/test_beta.py::test_beta"
OTHER = "tests/test_other.py::test_other"
PLAIN = "tests/test_plain.py::test_plain"
_TEST_FILES = sorted(path for path in _TREE if path.startswith("tests/test_"))


def _skip_without_native_git(blocked: bool) -> None:
    """The fixture repositories need git in a temp directory: the suite's own probe
    (tests/conftest.py ``native_git_cwd_blocked``, once per session) decides, and a
    blocked sandbox skips the repository-backed tests by name, never passes them."""
    if blocked:
        pytest.skip("native git in a temp working directory is blocked in this sandbox")


@pytest.fixture(scope="module")
def recording(tmp_path_factory: pytest.TempPathFactory, native_git_cwd_blocked: bool) -> bytes:
    _skip_without_native_git(native_git_cwd_blocked)
    return _record(_make_repo(tmp_path_factory.mktemp("impact_head") / "repo", _TREE), "0")


def _install(path: Path, payload: bytes) -> Path:
    """A byte-identical rebuild of the recorded tree (same commit oid) with the map."""
    repo = _make_repo(path, _TREE)
    (repo / _MAP).parent.mkdir(parents=True)
    (repo / _MAP).write_bytes(payload)
    return repo


def _commit_canonical_move(repo: Path) -> None:
    """The unrelated change accepted on canonical after the recording."""
    _edit(repo, OTHER_MODULE, "    return 3\n", "    return 3 + 0\n")
    _git(repo, "add", "--", OTHER_MODULE)
    _git(repo, "commit", "-q", "-m", "accepted after the recording")


def _trees(tmp_path: Path, payload: bytes) -> tuple[Path, Path]:
    """Canonical (map installed, moved on since recording) and the candidate built on it.

    The candidate is its own repository with the same commits (a local clone is refused in
    the validation sandbox); fixed commit dates give both the same oids, so the map's
    recorded_head is an ancestor of the candidate's HEAD. The candidate changes alpha.
    """
    root = _install(tmp_path / "canonical", payload)
    _commit_canonical_move(root)
    candidate = _make_repo(tmp_path / "candidate", _TREE)
    _commit_canonical_move(candidate)
    _edit(candidate, CORE, "    return 1\n", "    return 1 + 0\n")
    return root, candidate


def _with_head(payload: bytes, value: Any) -> bytes:
    decoded = json.loads(payload)
    if value is None:
        decoded.pop(tis.RECORDED_HEAD_KEY, None)
    else:
        decoded[tis.RECORDED_HEAD_KEY] = value
    return json.dumps(decoded).encode("utf-8")


def _lane(root: Path, candidate: Path) -> tuple[Any, str]:
    return neighbours._impact_lane(root, [CORE], [], 10, candidate)


# -- (c) recorded_head: the map names the commit it describes -------------------------------


def test_the_map_records_the_head_commit_of_a_clean_recorded_tree(recording: bytes, tmp_path: Path) -> None:
    payload = json.loads(recording)
    repo = _make_repo(tmp_path / "repo", _TREE)
    head = tis.head_commit(repo)
    assert head is not None
    assert payload[tis.RECORDED_HEAD_KEY] == head == payload[tis.RECORDED_COMMIT_KEY]
    assert tis.recorded_head(payload) == head
    assert tis.verified_head(repo, head, payload["digests"]) == head


def test_a_recorded_path_changed_in_the_worktree_writes_no_recorded_head(
    recording: bytes, tmp_path: Path
) -> None:
    repo = _make_repo(tmp_path / "repo", _TREE)
    digests = json.loads(recording)["digests"]
    _edit(repo, CORE, "    return 2\n", "    return 2 + 0\n")
    changed = {**digests, CORE: tis.content_digest((repo / CORE).read_bytes())}
    head = tis.head_commit(repo)
    # The worktree no longer is HEAD for a recorded path, and an unknown commit is no head.
    assert tis.verified_head(repo, head, changed) is None
    assert tis.verified_head(repo, "1" * 40, digests) is None
    assert tis.verified_head(repo, None, digests) is None
    # A tracked recorded path the commit lacks (staged, never committed) is no match either.
    (repo / "src/app/staged.py").write_bytes(b"VALUE = 1\n")
    _git(repo, "add", "--", "src/app/staged.py")
    staged = {**digests, "src/app/staged.py": tis.content_digest(b"VALUE = 1\n")}
    assert tis.verified_head(repo, head, staged) is None


def _assert_moved_dependency_lane(root: Path, candidate: Path) -> None:
    """NF-2026-02707: without a usable recorded_head the module canonical moved joins the
    change set: the lane engages and runs whole every test whose row references it."""
    selection, why = _lane(root, candidate)
    assert why == "" and selection is not None
    assert selection.lane == neighbours.LANE_IMPACT_MAP
    assert selection.lane_reason == "impact_map_fresh:1:moved_dependencies:1"
    assert set(selection.tests) == {ALPHA, "tests/test_other.py"}


def test_the_lane_selects_from_recorded_head_with_both_changes_and_no_others(
    recording: bytes, tmp_path: Path
) -> None:
    root, candidate = _trees(tmp_path, recording)
    # Without recorded_head the moved module is a moved dependency: its tests run whole.
    (root / _MAP).write_bytes(_with_head(recording, None))
    _assert_moved_dependency_lane(root, candidate)
    (root / _MAP).write_bytes(recording)
    selection, why = _lane(root, candidate)
    assert why == "" and selection is not None
    assert selection.lane == neighbours.LANE_IMPACT_MAP
    assert selection.lane_reason == "impact_map_since_recorded_head:1:changes_since_recording:2"
    # alpha's body changed in the candidate, gamma's on canonical: their tests, and only them.
    assert set(selection.tests) == {ALPHA, OTHER}


def test_a_changed_path_that_moved_since_recording_is_in_the_change_set(
    recording: bytes, tmp_path: Path
) -> None:
    root, candidate = _trees(tmp_path, recording)
    # The candidate changes the module canonical moved too: stale in root, no refusal now.
    _edit(candidate, OTHER_MODULE, "def gamma():", "def gamma():\n    _ = 0")
    selection, why = neighbours._impact_lane(root, [OTHER_MODULE], [], 10, candidate)
    assert why == "" and selection.lane == neighbours.LANE_IMPACT_MAP
    assert set(selection.tests) == {ALPHA, OTHER}


@pytest.mark.parametrize(
    ("value", "case"),
    [(None, "no_key"), ("1" * 40, "unknown_commit"), ("HEAD", "not_a_commit_id"), (7, "not_text")],
)
def test_a_map_without_a_usable_recorded_head_selects_the_moved_dependency_whole(
    recording: bytes, tmp_path: Path, value: Any, case: str
) -> None:
    root, candidate = _trees(tmp_path, recording)
    (root / _MAP).write_bytes(_with_head(recording, value))
    _assert_moved_dependency_lane(root, candidate)


def test_a_recorded_head_that_is_no_ancestor_of_the_candidate_never_narrows(
    recording: bytes, tmp_path: Path
) -> None:
    root, candidate = _trees(tmp_path, recording)
    moved = tis.head_commit(candidate)
    recorded = json.loads(recording)[tis.RECORDED_HEAD_KEY]
    assert moved is not None and tis.is_ancestor(candidate, recorded)
    assert not tis.is_ancestor(candidate, moved, recorded)
    # A head the candidate's HEAD does not descend from (here: the candidate on an older commit).
    _git(candidate, "checkout", "-q", "--detach", recorded)
    (root / _MAP).write_bytes(_with_head(recording, moved))
    # The candidate's HEAD still holds the recorded gamma, so only the move in root names
    # test_other: it runs whole all the same (NF-2026-02707).
    _assert_moved_dependency_lane(root, candidate)


def test_a_global_invalidator_changed_since_recording_falls_back(recording: bytes, tmp_path: Path) -> None:
    root, candidate = _trees(tmp_path, recording)
    for repo in (root, candidate):
        (repo / "pytest.ini").write_bytes(b"[pytest]\npythonpath = src\ntestpaths = tests\n# moved\n")
        _git(repo, "add", "--", "pytest.ini")
        _git(repo, "commit", "-q", "-m", "configuration moved")
    assert _lane(root, candidate) == (None, "impact_map_full_suite:global_invalidator:pytest.ini")


# -- (b) a module-level change that only rebinds names --------------------------------------


@pytest.fixture
def repo(recording: bytes, tmp_path: Path) -> Path:
    return _install(tmp_path / "repo", recording)


def _selected(repo: Path) -> dict[str, tuple[str, ...]]:
    selection = tis.select_tests(repo, "HEAD")
    assert not selection.full_suite_required, selection.full_suite_reasons
    return selection.selected


def test_a_changed_import_line_under_a_conftest_selects_a_bounded_set(repo: Path) -> None:
    _edit(repo, CORE, "import os\n", "import os, re\n")
    selected = _selected(repo)
    # Before: tests/conftest.py imports app.other, which imports core -> every test file.
    imports = "imports:src/app/core.py"
    assert selected == {ALPHA: (imports,), BETA: (imports,)}
    assert len(selected) < len(_TEST_FILES)


def _offline_selection(
    path: str,
    old: str,
    new: str,
    change: tis.ChangedFile,
    extra_sources: dict[str, str] | None = None,
    extra_rows: dict[str, tuple[str, list[str]]] | None = None,
) -> dict[str, tuple[str, ...]]:
    """The selector's rules for one change of ``_TREE``, without git: the map holds the
    rows the recording gives (each test ran its own function and what it calls)."""
    rows = {
        ALPHA: ("tests/test_alpha.py", [f"{CORE}::alpha", ALPHA]),
        BETA: ("tests/test_beta.py", [f"{CORE}::beta", BETA]),
        OTHER: ("tests/test_other.py", [f"{OTHER_MODULE}::gamma", OTHER]),
        PLAIN: ("tests/test_plain.py", [PLAIN]),
        **(extra_rows or {}),
    }
    objects = sorted({item for _file, code in rows.values() for item in code})
    payload = {
        "objects": objects,
        "tests": {
            nodeid: {
                "file": file, "code": [objects.index(item) for item in code],
                "reads": [], "children": [], "incomplete": False,
            }
            for nodeid, (file, code) in rows.items()
        },
        "digests": {},
        "import_time": [],
        "import_reads": {},
    }
    tree = {**_TREE, **(extra_sources or {})}
    sources = {name: text.encode("utf-8") for name, text in tree.items() if name.endswith(".py")}
    sources[path] = new.encode("utf-8")
    selector = tis._Selector(Path("."), "HEAD", None, payload)
    selector.new_sources = sources
    selector._apply_python(change, old.encode("utf-8"), new.encode("utf-8"), tis.ImportGraph(sources), "")
    return selector._collapsed()


# The card's one performance metric: the baseline and the delta command each print one line.
_IMPORT_LINE_METRIC = "nf02542_tests_selected_for_an_import_line_change_under_conftest"


def _import_line_change() -> tuple[str, str, tis.ChangedFile]:
    """core.py's import line changes; conftest imports core through app.other."""
    old = _TREE[CORE]
    return old, old.replace("import os\n", "import os, re\n"), tis.ChangedFile(CORE, "modified", [(1, 1)], [(1, 1)])


def _print_metric(capsys: pytest.CaptureFixture[str], value: int) -> None:
    with capsys.disabled():  # the one performance receipt line of this command
        metric = {
            "metric": _IMPORT_LINE_METRIC,
            "unit": "tests",
            "value": value,
            "direction": "lower",
            "max_regression_percent": 0,
        }
        print("AIWORKHUB_METRIC: " + json.dumps(metric, sort_keys=True), flush=True)


def test_baseline_selection_for_an_import_line_change_under_conftest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The baseline: the binding rule disabled restores the importer rule (every test file)."""
    old, new, change = _import_line_change()
    monkeypatch.setattr(tis, "_binding_change", lambda *_args, **_kwargs: None)
    before = _offline_selection(CORE, old, new, change)
    _print_metric(capsys, len(before))
    via = "conftest:tests/conftest.py:imports:src/app/core.py"
    assert set(before) == set(_TEST_FILES)
    assert all(via in reasons for reasons in before.values())
    assert len(before) == 4


def test_measured_selection_for_an_import_line_change_under_conftest(capsys: pytest.CaptureFixture[str]) -> None:
    """The delta: the binding rule selects the direct test importers of core only."""
    old, new, change = _import_line_change()
    after = _offline_selection(CORE, old, new, change)
    _print_metric(capsys, len(after))
    imports = "imports:src/app/core.py"
    assert after == {ALPHA: (imports,), BETA: (imports,)}
    assert len(after) == 2


_CLASSES = "\n\nclass Base:\n    pass\n\n\nclass Mixin:\n    pass\n\n\nclass Shape(Base):\n    SIDES = 1\n"


def _line_of(source: str, text: str) -> int:
    return source.splitlines().index(text) + 1


def test_offline_a_changed_class_header_keeps_every_importer() -> None:
    # Class creation runs __init_subclass__, the metaclass and __set_name__ at import.
    old = _TREE[CORE] + _CLASSES
    new = old.replace("class Shape(Base):", "class Shape(Base, Mixin):")
    line = _line_of(old, "class Shape(Base):")
    change = tis.ChangedFile(CORE, "modified", [(line, 1)], [(line, 1)])
    exists = {CORE}.__contains__
    assert tis.classify_python_change(old.encode(), new.encode(), change, exists=exists).bindings is None
    selected = _offline_selection(CORE, old, new, change)
    via = "conftest:tests/conftest.py:imports:src/app/core.py"
    assert set(selected) == set(_TEST_FILES)
    assert all(via in reasons for reasons in selected.values())
    # A changed metaclass keyword is a header change as well.
    meta = old.replace("class Shape(Base):", "class Shape(Base, metaclass=type):")
    assert set(_offline_selection(CORE, old, meta, change)) == set(_TEST_FILES)


def test_offline_a_class_body_binding_change_still_narrows() -> None:
    old = _TREE[CORE] + _CLASSES
    new = old.replace("    SIDES = 1\n", "    SIDES = 2\n")
    line = _line_of(old, "    SIDES = 1")
    change = tis.ChangedFile(CORE, "modified", [(line, 1)], [(line, 1)])
    imports = "imports:src/app/core.py"
    assert _offline_selection(CORE, old, new, change) == {ALPHA: (imports,), BETA: (imports,)}


STAR = "tests/test_star.py::test_star"
_STAR_SOURCES = {
    # star.delta is shadowed by core.delta once core adds it: test_star then fails.
    "src/app/star.py": "def delta():\n    return 0\n\n\nfrom app.core import *  # noqa: E402,F401,F403\n",
    "tests/test_star.py": "from app import star\n\n\ndef test_star():\n    assert star.delta() == 0\n",
}
_STAR_ROWS = {STAR: ("tests/test_star.py", ["src/app/star.py::delta", STAR])}


def _binding_and_addition() -> tuple[str, str, tis.ChangedFile]:
    """One diff of core: a changed import line (a binding) plus an added top-level def."""
    old = _TREE[CORE]
    new = old.replace("import os\n", "import os, re\n") + "\n\ndef delta():\n    return 4\n"
    added = len(old.splitlines())
    change = tis.ChangedFile(CORE, "modified", [(1, 1), (added, 0)], [(1, 1), (added + 1, 4)])
    return old, new, change


def test_offline_a_binding_with_an_addition_a_star_importer_sees_keeps_every_importer() -> None:
    old, new, change = _binding_and_addition()
    selected = _offline_selection(CORE, old, new, change, _STAR_SOURCES, _STAR_ROWS)
    files = {key.split("::")[0] for key in selected}
    assert files == {*_TEST_FILES, "tests/test_star.py"}
    assert all(any(reason.endswith("imports:src/app/core.py") for reason in why) for why in selected.values())


def test_offline_a_binding_with_an_addition_no_importer_sees_still_narrows() -> None:
    old, new, change = _binding_and_addition()
    imports = "imports:src/app/core.py"
    assert _offline_selection(CORE, old, new, change) == {ALPHA: (imports,), BETA: (imports,)}


def test_offline_a_binding_with_no_reader_and_no_direct_test_importer_keeps_every_importer() -> None:
    # marks is imported by tests/conftest.py only: the narrowed set would be empty, so the
    # importer rule stands and the selection is never empty while the module has importers.
    change = tis.ChangedFile("src/app/marks.py", "modified", [(1, 1)], [(1, 1)])
    selected = _offline_selection("src/app/marks.py", "MARK = 1\n", "MARK = 2\n", change)
    via = "conftest:tests/conftest.py:imports:src/app/marks.py"
    assert selected == {path: (via,) for path in _TEST_FILES}


def test_offline_a_def_header_change_selects_its_callers_and_the_direct_importers() -> None:
    old = _TREE[CORE]
    new = old.replace("def beta():", "def beta(unused=None):")
    change = tis.ChangedFile(CORE, "modified", [(8, 1)], [(8, 1)])
    assert _offline_selection(CORE, old, new, change) == {
        ALPHA: ("imports:src/app/core.py",),
        BETA: ("binding:src/app/core.py", "imports:src/app/core.py"),
    }


def test_a_changed_def_header_selects_its_callers_and_the_direct_importers(repo: Path) -> None:
    _edit(repo, CORE, "def beta():", "def beta(unused=None):")
    assert _selected(repo) == {
        ALPHA: ("imports:src/app/core.py",),
        BETA: ("binding:src/app/core.py", "imports:src/app/core.py"),
    }


def test_a_binding_read_by_an_importer_selects_the_tests_running_that_reader(repo: Path) -> None:
    # other.gamma reads core.LIMIT: its tests run although they do not import core directly.
    _edit(repo, OTHER_MODULE, "    return 3\n", "    return 3 + core.LIMIT\n")
    _edit(repo, CORE, "import os\n", "import os\n\nLIMIT = 0\n")
    _git(repo, "add", "--", OTHER_MODULE)
    _git(repo, "commit", "-q", "-m", "gamma reads LIMIT")  # recorded content drifts: gamma
    _edit(repo, CORE, "LIMIT = 0\n", "LIMIT = 1\n")
    selected = _selected(repo)
    assert "binding:src/app/core.py" in selected[OTHER]
    assert set(selected) == {ALPHA, BETA, OTHER}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("import os\n", "import os\n\nVALUE = os.getcwd()\n"),  # a call runs at import
        ("import os\n", "import os\n\nprint('loaded')\n"),  # a statement with an effect
        ("import os\n", "import os\nfrom app import marks\n"),  # a new repository import
        ("def alpha():", "def alpha(:"),  # no longer parses
        ("def alpha():", "@staticmethod\ndef alpha():"),  # a decorator line
    ],
    ids=["call", "statement", "repository_import", "parse_error", "decorator"],
)
def test_any_other_module_level_change_still_selects_every_importer(
    repo: Path, old: str, new: str
) -> None:
    _edit(repo, CORE, old, new)
    selected = _selected(repo)
    via = "conftest:tests/conftest.py:imports:src/app/core.py"
    assert set(selected) == set(_TEST_FILES)
    assert all(via in reasons for reasons in selected.values())


def test_a_binding_only_the_conftest_imports_keeps_every_importer(repo: Path) -> None:
    # Nothing reads MARK and no test imports marks: an empty narrowed set never stands.
    _edit(repo, "src/app/marks.py", "MARK = 1", "MARK = 2")
    selected = _selected(repo)
    assert set(selected) == set(_TEST_FILES)


def test_a_narrowed_selection_still_fails_on_an_import_time_break(repo: Path) -> None:
    _edit(repo, CORE, "import os\n", "import os, no_such_module_nf02542\n")
    selected = _selected(repo)
    assert selected == {ALPHA: ("imports:src/app/core.py",), BETA: ("imports:src/app/core.py",)}
    argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", "0", *sorted(selected)]
    done = subprocess.run(argv, cwd=repo, env=_child_env(), capture_output=True, text=True)
    assert done.returncode != 0
    assert "no_such_module_nf02542" in done.stdout + done.stderr


def test_classify_returns_bindings_only_for_pure_binding_changes() -> None:
    old = b"import os\n\nLIMIT = 1\n\n\ndef f(x=1):\n    return x\n"
    change = tis.ChangedFile("pkg/m.py", "modified", [(3, 1)], [(3, 1)])
    exists = {"pkg/m.py"}.__contains__
    pure = tis.classify_python_change(old, old.replace(b"LIMIT = 1", b"LIMIT = 2"), change, exists=exists)
    assert pure.module_level and pure.bindings == tis.Bindings(frozenset({"LIMIT"}), frozenset())
    called = tis.classify_python_change(old, old.replace(b"LIMIT = 1", b"LIMIT = len('ab')"), change)
    assert called.module_level and called.bindings is None
    built = tis.classify_python_change(old, old.replace(b"LIMIT = 1", b"LIMIT = frozenset({1})"), change)
    assert built.bindings == tis.Bindings(frozenset({"LIMIT"}), frozenset())
    header = tis.ChangedFile("pkg/m.py", "modified", [(6, 1)], [(6, 1)])
    renamed = tis.classify_python_change(old, old.replace(b"def f(x=1)", b"def f(x=2)"), header)
    assert renamed.bindings == tis.Bindings(frozenset({"f"}), frozenset({"f"}))
    # A removed top-level name breaks the importers naming it: no narrowing.
    removed = tis.classify_python_change(old, old.replace(b"LIMIT = 1", b"OTHER = 1"), change)
    assert removed.bindings is None
    # Another module-level mention of the name, or a dunder, keeps the importer rule.
    used = old + b"\nDOUBLE = LIMIT * 2\n"
    assert tis.classify_python_change(used, used.replace(b"LIMIT = 1", b"LIMIT = 2"), change).bindings is None
    dunder = b"import os\n\n__all__ = ['a']\n"
    assert tis.classify_python_change(dunder, dunder.replace(b"'a'", b"'b'"), change).bindings is None


# -- (a) incomplete records name why ---------------------------------------------------------

_INCOMPLETE_TREE = {
    **_INI,
    "tests/test_ok.py": "def test_ok():\n    assert True\n",
    "tests/test_fails.py": "def test_fails():\n    assert False\n",
    "tests/test_skips.py": "import pytest\n\n\ndef test_skips():\n    pytest.skip('not here')\n",
}


@pytest.fixture(scope="module")
def incomplete_recording(tmp_path_factory: pytest.TempPathFactory, native_git_cwd_blocked: bool) -> bytes:
    _skip_without_native_git(native_git_cwd_blocked)
    repo = _make_repo(tmp_path_factory.mktemp("impact_incomplete") / "repo", _INCOMPLETE_TREE)
    return _record(repo, "0", check=False)  # test_fails fails on purpose


def test_each_incomplete_record_names_its_reasons(incomplete_recording: bytes) -> None:
    tests = json.loads(incomplete_recording)["tests"]
    assert tests["tests/test_fails.py::test_fails"][tis.INCOMPLETE_REASONS_KEY] == {"call:AssertionError": 1}
    assert tests["tests/test_skips.py::test_skips"][tis.INCOMPLETE_REASONS_KEY] == {"call:Skipped": 1}
    assert tests["tests/test_ok.py::test_ok"]["incomplete"] is False
    assert tis.INCOMPLETE_REASONS_KEY not in tests["tests/test_ok.py::test_ok"]


def test_explain_incomplete_counts_the_records_per_reason(
    incomplete_recording: bytes, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = json.loads(incomplete_recording)
    # A row recorded before NF-2026-02542 is incomplete without reasons: unexplained.
    payload["tests"]["tests/test_old.py::test_old"] = {
        "file": "tests/test_old.py", "code": [], "reads": [], "children": [], "incomplete": True,
    }
    map_path = tmp_path / "map.json"
    map_path.write_text(json.dumps(payload), encoding="utf-8")
    assert tis.main(["--explain-incomplete", "--map", str(map_path), "--json"]) == 0
    explained = json.loads(capsys.readouterr().out)
    assert explained == {
        "tests": 4,
        "incomplete": 3,
        "reasons": {"call:AssertionError": 1, "call:Skipped": 1, tis.UNEXPLAINED_INCOMPLETE: 1},
    }
    assert tis.main(["--explain-incomplete", "--map", str(map_path)]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "incomplete 3 of 4 recorded test(s)"
    assert tis.main(["--explain-incomplete", "--map", str(tmp_path / "missing.json")]) == 2


def test_reasons_survive_the_shard_merge_and_the_incremental_row_merge() -> None:
    sink = recorder._Sink()
    sink.fail("audit:open:OSError")
    sink.fail("audit:open:OSError")
    other = recorder._Sink()
    other.fail("teardown:RuntimeError")
    sink.absorb(other)
    row = sink.row("tests/test_a.py")
    assert row["incomplete"] is True
    assert row[tis.INCOMPLETE_REASONS_KEY] == {"audit:open:OSError": 2, "teardown:RuntimeError": 1}
    assert tis.INCOMPLETE_REASONS_KEY not in recorder._Sink().row("tests/test_a.py")
    current = {
        "schema_id": tis.SCHEMA_ID, "objects": [], "tests": {}, "digests": {},
        "import_time": [], "import_reads": {},
    }
    merged = recorder.merge_rows(current, {"tests/test_a.py::test_a": row}, {"tests/test_a.py": "d"})
    assert merged["tests"]["tests/test_a.py::test_a"][tis.INCOMPLETE_REASONS_KEY] == row[
        tis.INCOMPLETE_REASONS_KEY
    ]
