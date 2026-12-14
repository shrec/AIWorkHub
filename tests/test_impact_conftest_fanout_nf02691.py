"""NF-2026-02691: conftest fan-out follows import-time edges.

Measured: a commit changing only ``src/aiworkhub/accept_neighbour_tests.py`` selected 1513
of ~1618 test files, every one as ``conftest:tests/conftest.py:...imports:...``, because the
conftest rule fanned out over the transitive closure of every static edge, and every
repository import of ``tests/conftest.py`` sits inside a fixture or helper. Now:

(a) a change behind a function-local conftest import selects no conftest fan-out;
(b) a change to the directly imported module fans out only when its hunks touch a top-level
    name the conftest reaches through the import;
(c) a module-level conftest import, or import-time code of a directly imported module,
    still fans out -- on the change path and on the drift path alike;
(d) a dynamic or star-importing conftest, a use of the binding that names no attribute, or a
    function-local import no recorded test window ran keeps the fan-out, with a note.

The recorder pin: a function-scope fixture's setup and teardown and a wider fixture's setup
land in the row of the test using it; a wider fixture's teardown lands in no row, so an
import there counts as an import-time edge.
"""

from __future__ import annotations

import difflib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_HERE = Path(__file__).resolve().parent
for _entry in (_HERE.parent / "src", _HERE):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from aiworkhub import test_impact_select as tis  # noqa: E402
from test_test_impact_nf02054 import _edit, _make_repo, _record  # noqa: E402

import test_impact_contract_neighbours_nf02645 as base  # noqa: E402

DEEP = "src/app/deep.py"
HUB = "src/app/hub.py"
EAGER = "src/app/eager.py"
CONFTEST = "tests/conftest.py"
ONE = "tests/test_one.py"
TWO = "tests/test_two.py"
USES_HUB = "tests/test_hub.py"
ONE_ID = f"{ONE}::test_one"
TWO_ID = f"{TWO}::test_two"
HUB_ID = f"{USES_HUB}::test_hub"

DEEP_TEXT = "VALUE = 1\n\n\ndef deep_value():\n    return VALUE\n"
HUB_TEXT = (
    "from app import deep\n\nLIMIT = 3\n\n\n"
    "def ensure_listener():\n    return deep.deep_value()\n\n\n"
    "def unrelated_helper():\n    return 0\n"
)
EAGER_TEXT = "EAGER = 1\n"
# The real conftest's shape: a module-level import of a leaf module, and the module it
# patches imported inside the fixture that uses it.
CONFTEST_TEXT = (
    "import pytest\n\nfrom app import eager  # noqa: F401\n\n\n"
    "@pytest.fixture(autouse=True)\n"
    "def hermetic_hub(monkeypatch):\n"
    "    from app import hub\n\n"
    "    monkeypatch.setattr(hub, 'ensure_listener', lambda: None)\n"
    "    return hub.LIMIT\n"
)
FILES = {
    "src/app/__init__.py": "",
    DEEP: DEEP_TEXT,
    HUB: HUB_TEXT,
    EAGER: EAGER_TEXT,
    CONFTEST: CONFTEST_TEXT,
    ONE: "def test_one():\n    assert True\n",
    TWO: "def test_two():\n    assert True\n",
    USES_HUB: "from app import hub\n\n\ndef test_hub():\n    assert hub.unrelated_helper() == 0\n",
}
# test_two's row holds no conftest code, so only a conftest fan-out can select it.
ROWS: dict[str, list[str]] = {
    ONE_ID: [f"{CONFTEST}::hermetic_hub"],
    TWO_ID: [],
    HUB_ID: [f"{CONFTEST}::hermetic_hub", f"{HUB}::unrelated_helper"],
}
_DEEP_IMPORT_TIME = DEEP_TEXT.replace("VALUE = 1\n", "VALUE = int('2')\n")
_FAN = f"conftest:{CONFTEST}:"


def _payload(rows: dict[str, list[str]], files: dict[str, str] = FILES) -> dict[str, Any]:
    """A fresh map of ``files`` with ``rows``, built by the NF-2026-02645 map owner."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(base, "_ROWS", rows)
        return base._map_payload(files)


def _hunks(path: str, old: str, new: str) -> tis.ChangedFile:
    """The ``-U0`` hunks ``git diff`` gives for ``old`` -> ``new``."""
    change = tis.ChangedFile(path, "modified")
    matcher = difflib.SequenceMatcher(a=old.splitlines(), b=new.splitlines(), autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            change.old_ranges.append((i1 + 1 if i2 > i1 else i1, i2 - i1))
            change.new_ranges.append((j1 + 1 if j2 > j1 else j1, j2 - j1))
    return change


def _apply(
    path: str,
    new_text: str,
    *,
    files: dict[str, str] = FILES,
    rows: dict[str, list[str]] = ROWS,
    prefix: str = "",
) -> tuple[dict[str, tuple[str, ...]], set[str]]:
    """Run the function-level rules for one change (or, with ``prefix="drift:"``, drift)
    in memory: the selection and its notes."""
    sources = {path_: text.encode("utf-8") for path_, text in files.items()}
    old = sources[path]
    new = new_text.encode("utf-8")
    selector = tis._Selector(Path("."), "HEAD", None, _payload(rows, files))
    selector.new_sources = {**sources, path: new}
    graph = tis.ImportGraph(selector.new_sources)
    selector._apply_python(_hunks(path, files[path], new_text), old, new, graph, prefix)
    return selector._collapsed(), set(selector.notes)


def _fanned(selected: dict[str, tuple[str, ...]]) -> set[str]:
    return {test for test, reasons in selected.items() if any(reason.startswith(_FAN) for reason in reasons)}


# --- fix shape 1: import-time edges are kept apart -------------------------------------


def test_scan_imports_keeps_the_import_time_edges_apart() -> None:
    exists = set(FILES).__contains__
    scan = tis.scan_imports(CONFTEST_TEXT, exists, origin=CONFTEST)
    assert scan is not None
    assert scan.static == {"src/app/__init__.py", EAGER, HUB}
    assert scan.import_time == {"src/app/__init__.py", EAGER}
    # A class body, a decorator argument and an ``if`` at module level run at import.
    eager = "import os\n\nif os:\n    from app import hub\n\n\nclass Box:\n    from app import deep\n"
    assert tis.scan_imports(eager, exists, origin=CONFTEST).import_time == {"src/app/__init__.py", HUB, DEEP}
    lazy = "def f():\n    from app import hub\n\n\ng = lambda: __import__('app.deep')\n"
    lazy_scan = tis.scan_imports(lazy, exists, origin=CONFTEST)
    assert lazy_scan.import_time == frozenset()
    assert lazy_scan.static | lazy_scan.dynamic == {"src/app/__init__.py", HUB, DEEP}


def test_import_time_importers_follow_import_time_edges_only() -> None:
    graph = tis.ImportGraph({path: text.encode("utf-8") for path, text in FILES.items()})
    assert CONFTEST in graph.importers([DEEP])  # every static edge, as before
    assert graph.import_time_importers([DEEP]) == {DEEP, HUB, USES_HUB}
    assert CONFTEST in graph.import_time_importers([EAGER])
    assert graph.local_imports(CONFTEST) == {HUB}


def test_the_real_conftest_imports_the_repository_only_inside_functions() -> None:
    """The measured shape: tests/conftest.py has no import-time repository edge, and every
    function-local import of it resolves to attribute references (no fail-closed note)."""
    source = (_HERE / "conftest.py").read_bytes()

    def exists(path: str) -> bool:  # every aiworkhub module, whatever the sparse checkout holds
        return path.startswith("src/aiworkhub/") and path.endswith(".py")

    scan = tis.scan_imports(source, exists, origin=CONFTEST)
    assert scan is not None and scan.static
    assert scan.import_time == frozenset(), "a module-level repository import restores the full conftest fan-out"
    local, refusal = tis.conftest_local_imports(source, CONFTEST, exists)
    assert refusal is None
    assert set(local) == set(scan.static)
    assert all(found.references() is not None for found in local.values()), local


# --- (a) a change behind a function-local import ---------------------------------------


@pytest.mark.parametrize("prefix", ["", "drift:"])
def test_a_a_change_behind_a_function_local_conftest_import_does_not_fan_out(prefix: str) -> None:
    selected, notes = _apply(DEEP, _DEEP_IMPORT_TIME, prefix=prefix)
    # Before: every test under tests/ as conftest:tests/conftest.py:imports:src/app/deep.py.
    reason = (f"{prefix}imports:{DEEP}",)
    # The rows that ran the conftest's importing fixture still select their tests.
    assert selected == {ONE_ID: reason, HUB_ID: reason}
    assert notes == set()


# --- (b) the directly imported module: referenced names only ---------------------------


@pytest.mark.parametrize("prefix", ["", "drift:"])
def test_b_a_body_edit_of_an_unreferenced_name_does_not_fan_out(prefix: str) -> None:
    new = HUB_TEXT.replace("    return 0\n", "    return 0 + 0\n")
    selected, _notes = _apply(HUB, new, prefix=prefix)
    assert selected == {HUB_ID: (f"{prefix}executes:{HUB}::unrelated_helper",)}


_ENSURE_EDIT = HUB_TEXT.replace("    return deep.deep_value()\n", "    return deep.deep_value() + 0\n")


@pytest.mark.parametrize("prefix", ["", "drift:"])
def test_b_a_body_edit_a_recorded_fixture_references_does_not_fan_out(prefix: str) -> None:
    # hermetic_hub (recorded in the rows) patches ensure_listener and never runs it; had it
    # run it, the rows would hold it and ``executes:`` would select those tests.
    selected, notes = _apply(HUB, _ENSURE_EDIT, prefix=prefix)
    assert (selected, notes) == ({}, set())


@pytest.mark.parametrize("prefix", ["", "drift:"])
def test_b_a_body_edit_an_unrecorded_hook_references_fans_out(prefix: str) -> None:
    hook = "\n\ndef pytest_unconfigure(config):\n    from app import hub\n\n    hub.ensure_listener()\n"
    selected, notes = _apply(HUB, _ENSURE_EDIT, files={**FILES, CONFTEST: CONFTEST_TEXT + hook}, prefix=prefix)
    reason = (f"{_FAN}{prefix}references:{HUB}",)
    assert selected == {ONE: reason, TWO: reason, USES_HUB: reason}
    assert notes == set()
    # An edit of a name the hook does not reach stays with the per-test rule.
    unrelated = HUB_TEXT.replace("    return 0\n", "    return 0 + 0\n")
    selected, _notes = _apply(HUB, unrelated, files={**FILES, CONFTEST: CONFTEST_TEXT + hook}, prefix=prefix)
    assert selected == {HUB_ID: (f"{prefix}executes:{HUB}::unrelated_helper",)}


# --- (c) import-time code and module-level conftest imports still fan out ----------------


@pytest.mark.parametrize("prefix", ["", "drift:"])
def test_c_import_time_code_of_the_directly_imported_module_fans_out(prefix: str) -> None:
    new = HUB_TEXT.replace("LIMIT = 3\n", "LIMIT = int('4')\n")
    selected, notes = _apply(HUB, new, prefix=prefix)
    imports, fan = f"{prefix}imports:{HUB}", f"{_FAN}{prefix}imports:{HUB}"
    assert selected == {ONE: (fan, imports), TWO: (fan,), USES_HUB: (fan, imports)}
    assert notes == set()


@pytest.mark.parametrize("prefix", ["", "drift:"])
def test_c_a_module_level_conftest_import_still_fans_out(prefix: str) -> None:
    selected, _notes = _apply(EAGER, "EAGER = int('2')\n", prefix=prefix)
    imports, fan = f"{prefix}imports:{EAGER}", f"{_FAN}{prefix}imports:{EAGER}"
    assert selected == {ONE: (fan, imports), TWO: (fan,), USES_HUB: (fan, imports)}


def test_c_a_stale_file_without_hunks_keeps_every_static_edge() -> None:
    sources = {path: text.encode("utf-8") for path, text in FILES.items()}
    selector = tis._Selector(Path("."), "HEAD", None, _payload(ROWS))
    selector.new_sources = sources
    selector._pick_importers(tis.ImportGraph(sources), [DEEP], f"stale:{DEEP}")
    assert _fanned(selector._collapsed()) == {ONE, TWO, USES_HUB}


# --- (d) fail closed ----------------------------------------------------------------------


_HOOK = "\n\ndef pytest_configure(config):\n    from app import hub\n\n    config.hub_limit = hub.LIMIT\n"
_WIDE = (
    "\n\n@pytest.fixture(scope='session')\ndef wide_hub():\n"
    "    from app import hub\n\n    yield\n    hub.ensure_listener()\n"
)
_DYNAMIC = (
    "import pytest\n\n\n@pytest.fixture(autouse=True)\ndef hermetic_hub():\n"
    "    import importlib\n\n    return importlib.import_module('app.hub').LIMIT\n"
)
_ESCAPES = "import pytest\n\n\n@pytest.fixture\ndef hub_module():\n    from app import hub\n\n    return hub\n"


@pytest.mark.parametrize(
    ("conftest", "rows", "cause"),
    [
        (CONFTEST_TEXT + "\nfrom app.eager import *  # noqa: F403,E402\n", ROWS, "star_import"),
        (_DYNAMIC, ROWS, "dynamic_import"),
        (_ESCAPES, {**ROWS, ONE_ID: [f"{CONFTEST}::hub_module"]}, f"unresolvable_reference:{HUB}"),
        (CONFTEST_TEXT + _HOOK, ROWS, f"unrecorded_import:{HUB}:pytest_configure"),
        (
            CONFTEST_TEXT + _WIDE,
            {**ROWS, ONE_ID: [f"{CONFTEST}::hermetic_hub", f"{CONFTEST}::wide_hub"]},
            f"unrecorded_import:{HUB}:wide_generator_fixture",
        ),
    ],
    ids=["star_import", "dynamic_import", "unresolvable_reference", "unrecorded_hook", "wide_generator_fixture"],
)
def test_d_an_opaque_conftest_keeps_the_full_fan_out_with_a_note(
    conftest: str, rows: dict[str, list[str]], cause: str
) -> None:
    selected, notes = _apply(DEEP, _DEEP_IMPORT_TIME, files={**FILES, CONFTEST: conftest}, rows=rows)
    assert _fanned(selected) == {ONE, TWO, USES_HUB}
    assert all(f"{_FAN}imports:{DEEP}" in selected[test] for test in (ONE, TWO, USES_HUB))
    assert notes == {f"conftest_fanout_kept:{CONFTEST}:{cause}"}


def test_d_an_escaping_binding_fans_out_a_body_edit_only_where_no_row_vouches() -> None:
    new = HUB_TEXT.replace("    return 0\n", "    return 0 + 0\n")
    executes = {HUB_ID: (f"executes:{HUB}::unrelated_helper",)}
    # A recorded fixture returning the module: what the tests then ran is in their rows.
    recorded = {**ROWS, ONE_ID: [f"{CONFTEST}::hub_module"]}
    selected, notes = _apply(HUB, new, files={**FILES, CONFTEST: _ESCAPES}, rows=recorded)
    assert (selected, notes) == (executes, set())
    # The same binding escaping from a hook no row records: unknown readers, fail closed.
    hook = "\n\ndef pytest_configure(config):\n    from app import hub\n\n    config.hub = hub\n"
    selected, notes = _apply(HUB, new, files={**FILES, CONFTEST: CONFTEST_TEXT + hook})
    assert _fanned(selected) == {ONE, TWO, USES_HUB}
    assert notes == {f"conftest_fanout_kept:{CONFTEST}:unresolvable_reference:{HUB}"}


def test_d_an_unparsable_conftest_refuses_the_narrowing() -> None:
    assert tis.conftest_local_imports(b"def broken(:\n", CONFTEST, set(FILES).__contains__) == ({}, "unparsable")


# --- the recorder: fixture setup and teardown in the test's row -------------------------

_RECORDED_TREE = {
    "pytest.ini": "[pytest]\npythonpath = src\ntestpaths = tests\n",
    ".gitignore": ".aiworkhub/\n__pycache__/\n",
    "src/app/__init__.py": "",
    HUB: (
        "def setup_value():\n    return 1\n\n\ndef teardown_value():\n    return 2\n\n\n"
        "def wide_setup():\n    return 3\n\n\ndef wide_teardown():\n    return 4\n"
    ),
    CONFTEST: (
        "import pytest\n\n\n"
        "@pytest.fixture\ndef per_test():\n    from app import hub\n\n"
        "    hub.setup_value()\n    yield\n    hub.teardown_value()\n\n\n"
        "@pytest.fixture(scope='session')\ndef wide():\n    from app import hub\n\n"
        "    hub.wide_setup()\n    yield\n    hub.wide_teardown()\n"
    ),
    "tests/test_uses.py": "def test_uses(per_test, wide):\n    assert True\n",
    "tests/test_plain.py": "def test_plain():\n    assert True\n",
}
USES = "tests/test_uses.py"
PLAIN = "tests/test_plain.py"


@pytest.fixture(scope="module")
def recorded(tmp_path_factory: pytest.TempPathFactory, native_git_cwd_blocked: bool) -> tuple[Path, bytes]:
    if native_git_cwd_blocked:
        pytest.skip("native git in a temp working directory is blocked in this sandbox")
    repo = _make_repo(tmp_path_factory.mktemp("conftest_fanout") / "repo", _RECORDED_TREE)
    return repo, _record(repo, "0")


def _rows(payload: bytes) -> dict[str, set[str]]:
    data = json.loads(payload)
    objects = data["objects"]
    return {nodeid: {objects[index] for index in row["code"]} for nodeid, row in data["tests"].items()}


def test_the_recorder_puts_fixture_setup_and_teardown_in_the_test_row(recorded: tuple[Path, bytes]) -> None:
    rows = _rows(recorded[1])
    uses = rows[f"{USES}::test_uses"]
    # Function scope: setup and teardown run in the test's own windows.
    assert {f"{CONFTEST}::per_test", f"{HUB}::setup_value", f"{HUB}::teardown_value"} <= uses
    # Wider scope: the setup is absorbed into the row of every test requesting the fixture...
    assert {f"{CONFTEST}::wide", f"{HUB}::wide_setup"} <= uses
    # ...but its teardown runs after whichever test ran last and lands in no row.
    assert all(f"{HUB}::wide_teardown" not in code for code in rows.values())
    assert not any(item.startswith(f"{CONFTEST}::") for item in rows[f"{PLAIN}::test_plain"])


def _select_after_edit(root: Path, payload: bytes, function: str, value: str) -> tis.Selection:
    repo = _make_repo(root, _RECORDED_TREE)
    target = repo / Path(*tis.MAP_DIRECTORY_PARTS, tis.MAP_FILE_NAME)
    target.parent.mkdir(parents=True)
    target.write_bytes(payload)
    _edit(repo, HUB, f"def {function}():\n    return {value}\n", f"def {function}():\n    return {value} + 0\n")
    selection = tis.select_tests(repo, "HEAD")
    assert not selection.full_suite_required, selection.full_suite_reasons
    return selection


def test_a_recorded_teardown_edit_selects_its_test(recorded: tuple[Path, bytes], tmp_path: Path) -> None:
    selection = _select_after_edit(tmp_path / "repo", recorded[1], "teardown_value", "2")
    # The teardown ran in test_uses's own window: the per-test rule selects it, and the
    # conftest does not fan out (only the wide fixture's teardown is unrecorded).
    assert _fanned(selection.selected) == set()
    reasons = selection.selected.get(USES) or selection.selected.get(f"{USES}::test_uses") or ()
    assert f"executes:{HUB}::teardown_value" in reasons


def test_an_edit_only_an_unrecorded_teardown_runs_fans_out_through_the_reference(
    recorded: tuple[Path, bytes], tmp_path: Path
) -> None:
    selection = _select_after_edit(tmp_path / "repo", recorded[1], "wide_teardown", "4")
    # No row ran it, so no executes reason; the conftest's reference to it fans out.
    assert not any("executes:" in reason for reasons in selection.selected.values() for reason in reasons)
    assert _fanned(selection.selected) == {USES, PLAIN}
    assert all(f"{_FAN}references:{HUB}" in selection.selected[test] for test in (USES, PLAIN))


def test_an_addfinalizer_wide_fixture_counts_as_unrecorded_teardown() -> None:
    """Review of NF-2026-02691: a wider-scope fixture whose teardown is a
    ``request.addfinalizer`` callback runs it outside every test window, like a ``yield``."""
    source = (
        b"import pytest\n\n\n"
        b"@pytest.fixture(scope='session')\n"
        b"def wide(request):\n"
        b"    def finish():\n"
        b"        from app import hub\n\n"
        b"        hub.ensure_listener()\n\n"
        b"    request.addfinalizer(finish)\n"
        b"    return 1\n"
    )
    local, refusal = tis.conftest_local_imports(source, CONFTEST, set(FILES).__contains__)
    assert refusal is None
    assert local[HUB].eager_owners == frozenset({"wide"})
