"""NF-2026-02881: neighbour selection follows attribute calls, source reads and structural pins.

0.13.41 let 26 regressions reach canonical, 0.13.42 two more: the shared selector mapped a
change by import graph and recorded reads only, so it missed (a) a test calling a changed
function as an attribute of the imported module (``context_graph.search(...)``), (b) a test
reading a module's source text through a path literal (``SRC / 'aiworkhub' / 'x.py'``), and
(c) structural pins that depend on ``server.py`` or the worker MCP as a whole. Each fixture is
a small tree with a hand-written map; the canonical cases run the real selector here.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO = Path(__file__).resolve().parents[1]
_SRC = _REPO / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import accept_neighbour_tests as neighbours  # noqa: E402
from aiworkhub import test_impact_select as tis  # noqa: E402

MODULE = "src/pkg/A.py"
CALLER = "tests/test_b.py"
READER = "tests/test_reads_a.py"
COVERED = "tests/test_covered.py"
PLAIN = "tests/test_plain.py"
NAMES = "tests/test_names_a.py"
_GIT_DATE = "2026-01-01 00:00:00 +0000"
_CALLERS = {
    "import_as": "import pkg.A as A\n\n\ndef test_b():\n    assert A.func()['results']\n",
    "from_import": "from pkg import A\n\n\ndef test_b():\n    assert A.func()['results']\n",
}
_READER_TEXT = (
    "from pathlib import Path\n\n"
    "SRC = Path(__file__).resolve().parents[1] / 'src'\n\n\n"
    "def test_reads_a():\n"
    "    assert 'def func' in (SRC / 'pkg' / 'A.py').read_text(encoding='utf-8')\n"
)


def _files(caller: str) -> dict[str, str]:
    return {
        ".gitignore": ".aiworkhub/\n__pycache__/\n",
        "src/pkg/__init__.py": "",
        MODULE: "def func():\n    return {'results': [1]}\n\n\ndef other():\n    return 0\n",
        # Recorded before it called func: its row executed nothing of the module.
        CALLER: _CALLERS[caller],
        READER: _READER_TEXT,
        # Its complete row executed func: the edge rule attributes it at node level.
        COVERED: "from pkg import A\n\n\ndef test_covered():\n    assert A.func()\n",
        # Reads another, unchanged name of the module.
        PLAIN: "from pkg import A\n\n\ndef test_plain():\n    assert A.other() == 0\n",
    }


_ROWS: dict[str, list[str]] = {
    f"{CALLER}::test_b": [],
    f"{READER}::test_reads_a": [],
    f"{COVERED}::test_covered": [f"{MODULE}::func"],
    f"{PLAIN}::test_plain": [f"{MODULE}::other"],
}


def _git(repo: Path, *args: str) -> str:
    argv = [
        "git", "-c", "user.name=impact", "-c", "user.email=impact@example.invalid",
        "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args,
    ]
    env = dict(os.environ, GIT_AUTHOR_DATE=_GIT_DATE, GIT_COMMITTER_DATE=_GIT_DATE)
    return subprocess.run(argv, cwd=repo, check=True, capture_output=True, text=True, env=env).stdout


def _map_payload(files: dict[str, str]) -> dict[str, Any]:
    objects = sorted({item for code in _ROWS.values() for item in code})
    index = {item: position for position, item in enumerate(objects)}
    return {
        "schema_id": tis.SCHEMA_ID,
        "objects": objects,
        "tests": {
            nodeid: {
                "file": nodeid.split("::", 1)[0],
                "code": [index[item] for item in code],
                "reads": [],
                "children": [],
                "incomplete": False,
            }
            for nodeid, code in _ROWS.items()
        },
        "digests": {
            path: tis.content_digest(text.encode("utf-8")) for path, text in files.items() if path.endswith(".py")
        },
        "import_time": [],
        "import_reads": {},
    }


def _repo(root: Path, caller: str) -> Path:
    files = _files(caller)
    root.mkdir(parents=True)
    for relative, text in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    _git(root, "init", "-q", "--template=")
    _git(root, "add", "--", *sorted(files))
    _git(root, "commit", "-q", "-m", "fixture")
    target = tis.map_directory(root) / tis.MAP_FILE_NAME
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(_map_payload(files)), encoding="utf-8")
    return root


def _change_func_keys(root: Path) -> None:
    target = root / MODULE
    text = target.read_text(encoding="utf-8")
    target.write_bytes(text.replace("{'results': [1]}", "{'items': [1]}", 1).encode("utf-8"))


# --- (a) a changed function called as an attribute of the imported module -----------------


@pytest.mark.parametrize("caller", sorted(_CALLERS))
def test_a_changed_function_selects_the_test_calling_it_through_the_module(tmp_path: Path, caller: str) -> None:
    root = _repo(tmp_path / "repo", caller)
    _change_func_keys(root)
    selection = tis.select_tests(root, "HEAD")
    assert not selection.full_suite_required, selection.full_suite_reasons
    # Before: only the recorded caller ran (executes:); the attribute call and the source
    # read had no edge, and ``func`` is too short for the names rule.
    assert selection.selected == {
        f"{COVERED}::test_covered": (f"executes:{MODULE}::func",),
        CALLER: (f"calls_attribute:{MODULE}::func",),
        READER: (f"names_path:{MODULE}",),
    }
    assert selection.contract_neighbours == {
        CALLER: (f"calls_attribute:{MODULE}::func",),
        READER: (f"names_path:{MODULE}",),
    }
    # Only the importers of the changed module no edge rule picked were parsed: CALLER, PLAIN.
    assert selection.contract_stats["contract_attribute_files"] == 2


def test_attribute_references_name_the_import_target_and_the_attribute() -> None:
    text = (
        b"import pkg.A as A\nimport pkg.B\nfrom pkg import C\nimport os\n\n\n"
        b"def test_x():\n    A.func()\n    pkg.B.run()\n    C.value\n    os.sep\n    local = 1\n    local.real\n"
    )
    found, _hit = tis.attribute_references("tests/test_x.py", text)
    assert found == frozenset(
        {("pkg.A", "func"), ("pkg", "B"), ("pkg.B", "run"), ("pkg.C", "value"), ("os", "sep")}
    )
    again, hit = tis.attribute_references("tests/test_x.py", text)
    assert hit and again is found
    assert tis.attribute_references("tests/test_bad.py", b"def broken(:\n")[0] == frozenset()
    stats = tis.contract_cache_stats()
    assert stats["size"] <= stats["limit"] == tis.CONTRACT_CACHE_LIMIT


# The contract rules alone, on in-memory trees (no git), as tests/test_impact_contract_neighbours_nf02645.py.
_CHANGE = tis.ChangedFile(MODULE, "modified", [(2, 1)], [(2, 1)])


def _contracts(
    files: dict[str, str], picked: tuple[str, ...] = ()
) -> tuple[dict[str, tuple[str, ...]], dict[str, int]]:
    """``_apply_contracts`` for the func-keys change of ``files``; ``picked`` an edge rule took."""
    selector = tis._Selector(Path("."), "HEAD", None, _map_payload(files))
    new = {**files, MODULE: files[MODULE].replace("{'results': [1]}", "{'items': [1]}", 1)}
    sources = {path: text.encode("utf-8") for path, text in new.items() if path.endswith(".py")}
    selector.new_sources = sources
    for test in picked:
        selector._pick(test, f"imports:{MODULE}")
    base = {MODULE: files[MODULE].encode("utf-8")}
    added, stats, refusal = selector._apply_contracts([_CHANGE], base, tis.ImportGraph(sources))
    assert refusal is None
    return added, stats


@pytest.mark.parametrize("caller", sorted(_CALLERS))
def test_direct_the_attribute_caller_and_the_segment_reader_are_tied(caller: str) -> None:
    added, stats = _contracts(_files(caller))
    # COVERED's complete row executed func (node level, never widened); PLAIN reads ``other``.
    assert added == {
        CALLER: (f"calls_attribute:{MODULE}::func",),
        READER: (f"names_path:{MODULE}",),
    }
    assert stats["contract_attribute_files"] == 3


def test_direct_a_conftest_calling_the_name_fans_nothing_out() -> None:
    conftest = (
        "import pytest\n\n\n@pytest.fixture\ndef value():\n"
        "    from pkg import A\n    return A.func()\n"
    )
    added, _stats = _contracts({**_files("from_import"), "tests/conftest.py": conftest})
    assert added == {
        CALLER: (f"calls_attribute:{MODULE}::func",),
        READER: (f"names_path:{MODULE}",),
    }


def test_direct_a_file_an_edge_rule_picked_is_never_widened() -> None:
    added, stats = _contracts(_files("import_as"), picked=(f"{CALLER}::test_b",))
    assert added == {READER: (f"names_path:{MODULE}",)}
    assert stats["contract_attribute_files"] == 2


# --- (b) a module's source read through a path literal ------------------------------------


def _write(root: Path, relative: str, text: str) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def test_the_structural_lane_pins_a_source_path_read_past_every_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, READER, _READER_TEXT)
    _write(tmp_path, NAMES, "def test_names():\n    assert 'A.py'\n")
    monkeypatch.setattr(neighbours, "MAX_REFERENCING_TESTS", 0)
    selection = neighbours._with_referencing(
        tmp_path, neighbours._empty("x", 12, production_paths=(MODULE,)), [MODULE], []
    )
    assert selection.structural_reference == (READER,)
    assert [dict(row) for row in selection.structural_reference_reasons] == [
        {"test": READER, "reason": neighbours.SOURCE_PATH_READ_REASON, "path": MODULE}
    ]
    # The bare file-name mention stays ranked: the zero cap drops it, never the pin.
    assert selection.tests == (READER,)
    assert selection.referencing == (READER,) and selection.referencing_omitted == 1


def test_only_a_quoted_segment_read_pins_never_a_bare_path_mention() -> None:
    patterns = neighbours._structural_pin_patterns([MODULE])
    assert neighbours._structural_pin(_READER_TEXT, patterns) == (neighbours.SOURCE_PATH_READ_REASON, MODULE)
    assert neighbours._structural_pin("SOURCE = ROOT / 'src/pkg/A.py'\n", patterns) is None
    assert neighbours._structural_pin("NAME = 'A.py'\n", patterns) is None
    # Loading the module by its segments without reading its text stays ranked and capped
    # (tests/test_accept_neighbour_referencing_nf01947.py).
    loader = "PATH = SRC / 'pkg' / 'A.py'\nspec = importlib.util.spec_from_file_location('a', PATH)\n"
    assert neighbours._structural_pin(loader, patterns) is None
    # A ratchet binding is still reported as such.
    ratchet = "A_MAX_LINES = 100\nSOURCE = SRC / 'pkg' / 'A.py'\n"
    assert neighbours._structural_pin(ratchet, patterns) == (neighbours.RATCHET_BINDING_REASON, MODULE)


# --- (c) structural pins of server.py, the worker MCP and the selector --------------------

_PINS = {
    "src/aiworkhub/server.py": (
        "tests/test_server_import_budget_nf01988.py",
        "tests/test_mcp_tool_description_refs_nf02138.py",
    ),
    "src/aiworkhub/worker_ai_tools_mcp.py": (
        "tests/test_worker_mcp_import_budget_nf02050.py",
        "tests/test_mcp_tool_description_refs_nf02138.py",
    ),
    "src/aiworkhub/test_impact_select.py": (
        "tests/test_accept_neighbour_non_python_nf02298.py",
        "tests/test_impact_contract_neighbours_nf02645.py",
        "tests/test_neighbour_select_split_nf02787.py",
        "tests/test_test_impact_recorded_head_nf02542.py",
    ),
}


@pytest.mark.parametrize("module", sorted(_PINS))
def test_a_declared_structural_pin_is_a_neighbour_of_its_module(
    tmp_path: Path, module: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for rule in neighbours.CONTRACT_TIER_RULES:
        for test in rule.tests:
            _write(tmp_path, test, "")
    selection = neighbours._contract_tier(tmp_path, neighbours._empty("", 12), [module], [], None)
    assert set(_PINS[module]) <= set(selection.contract_tier)
    reasons = {row["test"]: row["reason"] for row in selection.contract_tier_reasons}
    assert all(reasons[test].endswith(f":{module}") for test in _PINS[module])
    # The contract tier is pinned past the development budget, even a zero one.
    monkeypatch.setattr(neighbours, "DEV_NEIGHBOUR_BUDGET_FILES", 0)
    budgeted = neighbours._apply_dev_budget(selection, [module], [])
    assert set(_PINS[module]) <= set(budgeted.tests)
    assert not set(_PINS[module]) & set(budgeted.deferred_tests)


def test_an_unrelated_change_triggers_no_structural_pin(tmp_path: Path) -> None:
    for rule in neighbours.CONTRACT_TIER_RULES:
        # source_inventory is package-wide and fires on this src path by design; its own
        # test (test_source_inventory_tier_nf03371) pins it, so it is left out here.
        if rule.rule == "source_inventory":
            continue
        for test in rule.tests:
            _write(tmp_path, test, "")
    selection = neighbours._contract_tier(
        tmp_path, neighbours._empty("", 12), ["src/aiworkhub/unrelated_module.py"], [], None
    )
    assert selection.contract_tier == ()


# --- the two 0.13.42 misses, by the real selector on this tree ----------------------------


def _no_testmap(monkeypatch: pytest.MonkeyPatch) -> None:
    """The structural testmap lane relates no test: only the tiers decide."""
    monkeypatch.setattr(
        neighbours._advice, "_freshness_states", lambda _root, paths: {p: "fresh" for p in paths}
    )
    monkeypatch.setattr(neighbours._advice, "_related_tests", lambda *_a, **_k: ({}, [], False, True))


def test_canonical_a_selector_change_selects_the_non_python_neighbour_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_testmap(monkeypatch)
    selector = "src/aiworkhub/test_impact_select.py"
    selection = neighbours.select_neighbour_tests(_REPO, [selector], [])
    missed = "tests/test_accept_neighbour_non_python_nf02298.py"
    assert missed in selection.tests
    assert missed not in selection.deferred_tests
    reasons = {row["test"]: row["reason"] for row in selection.contract_tier_reasons}
    assert reasons[missed] == f"contract_tier:selector_contract:{selector}"


def test_canonical_a_dashboard_change_selects_the_sqlite_uri_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_testmap(monkeypatch)
    dashboard = "src/aiworkhub/dashboard_mcp_app.py"
    selection = neighbours.select_neighbour_tests(_REPO, [dashboard], [])
    missed = "tests/test_sqlite_uri_escaping.py"
    assert missed in selection.tests
    assert missed not in selection.deferred_tests
    assert {"test": missed, "reason": neighbours.SOURCE_PATH_READ_REASON, "path": dashboard} in [
        dict(row) for row in selection.structural_reference_reasons
    ]
