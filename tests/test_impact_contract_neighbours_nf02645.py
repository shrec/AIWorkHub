"""NF-2026-02645: accept's neighbour selection also picks the tests a change's contract ties to it.

The import/call-edge rules of :mod:`aiworkhub.test_impact_select` never picked a test that
contradicts a change by its text alone: a repository rule walking ``src/``, a test reading a
changed module's source or naming its path (a stale copy of a line cap), a changed name or
diagnostic string, or a test monkeypatching a changed function. Each fixture below is a small
git repository with a hand-written fresh map; every expected reason of a contract kind is one
the edge rules did not give, so the base selection missed that test.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import test_impact_select as tis  # noqa: E402

LAUNCHER = "src/app/process_launcher.py"
HELPERS = "src/app/helpers.py"
LAUNCH = "tests/test_launch.py"
PATCH = "tests/test_patch.py"
DIAGNOSTIC = "tests/test_diagnostic.py"
RATCHET = "tests/test_rework_ratchet.py"
SOURCE = "tests/test_source_ratchet.py"
SYMBOL = "tests/test_symbol.py"
RULES = "tests/test_rules.py"
TMP_WALK = "tests/test_tmp_walk.py"
HELPER = "tests/_contracts.py"
USES_HELPER = "tests/test_uses_helper.py"

_FILES = {
    ".gitignore": ".aiworkhub/\n__pycache__/\n",
    "src/app/__init__.py": "",
    LAUNCHER: (
        "def spawn(argv):\n    return list(argv)\n\n\n"
        "def describe():\n    return 'launcher_refused_oversized_argv'\n"
    ),
    HELPERS: "def compute_total(values):\n    return sum(values)\n\n\ndef quiet_value():\n    return 7\n",
    LAUNCH: "from app import process_launcher\n\n\ndef test_spawn():\n    assert process_launcher.spawn(['a']) == ['a']\n",
    # Shape 3: patches a changed function, so it never executes it.
    PATCH: (
        "from app import process_launcher\n\n\ndef test_patched(monkeypatch):\n"
        "    monkeypatch.setattr(process_launcher, 'spawn', lambda argv: [])\n"
        "    assert process_launcher.spawn(['x']) == []\n"
    ),
    # Shape 2: names a diagnostic string literal of the module, with no import edge.
    DIAGNOSTIC: (
        "def test_the_refusal_names_its_cause():\n"
        "    assert 'launcher_refused_oversized_argv'.startswith('launcher')\n"
    ),
    # Shape 2: the stale copy of a cap, naming the file path (NF-2026-02645's 0.13.34 miss).
    RATCHET: (
        "from pathlib import Path\n\n"
        "_LAUNCHER = Path(__file__).resolve().parents[1] / 'src' / 'app' / 'process_launcher.py'\n\n\n"
        "def test_process_launcher_stays_within_its_line_ratchet():\n"
        "    assert _LAUNCHER.read_text(encoding='utf-8').count('\\n') <= 6\n"
    ),
    # Shape 2: reads the imported module's own source, as the real ratchet does (pl.__file__).
    SOURCE: (
        "from pathlib import Path\n\nfrom app import process_launcher as pl\n\n\n"
        "def test_launcher_source_stays_small():\n"
        "    assert Path(pl.__file__).read_text(encoding='utf-8').count('\\n') <= 6\n"
    ),
    # Shape 2: names a changed top-level function in its text only.
    SYMBOL: (
        "_CONTRACT = ('compute_total',)\n\n\n"
        "def test_contract_names_compute_total():\n    assert 'compute_total' in _CONTRACT\n"
    ),
    # Shape 1: a repository-wide rule over every source file.
    RULES: (
        "from pathlib import Path\n\n_SRC = Path(__file__).resolve().parents[1] / 'src'\n\n\n"
        "def test_every_source_file_is_utf8():\n"
        "    for path in sorted(_SRC.rglob('*.py')):\n        path.read_text(encoding='utf-8')\n"
    ),
    # Walks its own tmp_path: no repository rule, never selected by one.
    TMP_WALK: (
        "def test_walks_its_own_tmp_path(tmp_path):\n    (tmp_path / 'src').mkdir()\n"
        "    assert list((tmp_path / 'src').rglob('*.py')) == []\n"
    ),
}
_HELPER_FILES = {
    HELPER: (
        "from pathlib import Path\n\n_SRC = Path(__file__).resolve().parents[1] / 'src'\n\n\n"
        "def source_files(root=_SRC):\n    return sorted(root.rglob('*.py'))\n"
    ),
    USES_HELPER: (
        "from _contracts import source_files\n\n\ndef test_sources_exist():\n    assert source_files() is not None\n"
    ),
}
_ROWS: dict[str, list[str]] = {
    f"{LAUNCH}::test_spawn": [f"{LAUNCHER}::spawn"],
    f"{PATCH}::test_patched": [],
    f"{DIAGNOSTIC}::test_the_refusal_names_its_cause": [],
    f"{RATCHET}::test_process_launcher_stays_within_its_line_ratchet": [],
    f"{SOURCE}::test_launcher_source_stays_small": [],
    f"{SYMBOL}::test_contract_names_compute_total": [],
    f"{RULES}::test_every_source_file_is_utf8": [],
    f"{TMP_WALK}::test_walks_its_own_tmp_path": [],
    f"{USES_HELPER}::test_sources_exist": [],
}
_GIT_DATE = "2026-01-01 00:00:00 +0000"
_RULE_SRC = ("rule_scan:src",)
_LAUNCHER_PATH = (f"names_path:{LAUNCHER}",)
_LAUNCHER_SOURCE = (f"reads_source:{LAUNCHER}",)


def _git(repo: Path, *args: str) -> str:
    argv = [
        "git", "-c", "user.name=impact", "-c", "user.email=impact@example.invalid",
        "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args,
    ]
    env = dict(os.environ, GIT_AUTHOR_DATE=_GIT_DATE, GIT_COMMITTER_DATE=_GIT_DATE)
    return subprocess.run(argv, cwd=repo, check=True, capture_output=True, text=True, env=env).stdout


def _map_payload(files: dict[str, str]) -> dict[str, Any]:
    """A fresh map of ``files``: each present test with the code ``_ROWS`` says it executed."""
    rows = {nodeid: code for nodeid, code in _ROWS.items() if nodeid.split("::", 1)[0] in files}
    objects = sorted({item for code in rows.values() for item in code})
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
            for nodeid, code in rows.items()
        },
        "digests": {
            path: tis.content_digest(text.encode("utf-8")) for path, text in files.items() if path.endswith(".py")
        },
        "import_time": [],
        "import_reads": {},
    }


def _build(root: Path, files: dict[str, str]) -> Path:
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


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _build(tmp_path / "repo", _FILES)


def _edit(repo: Path, relative: str, old: str, new: str) -> None:
    target = repo / relative
    text = target.read_text(encoding="utf-8")
    assert old in text
    target.write_bytes(text.replace(old, new, 1).encode("utf-8"))


def _select(repo: Path) -> tis.Selection:
    selection = tis.select_tests(repo, "HEAD")
    assert not selection.full_suite_required, selection.full_suite_reasons
    return selection


# --- shape 1: a repository rule ----------------------------------------------------------


def test_a_rule_walking_src_runs_when_a_source_file_is_added(repo: Path) -> None:
    (repo / "src/app/extra.py").write_bytes(b"def unrelated_helper():\n    return 0\n")
    selection = _select(repo)
    assert selection.selected == {RULES: _RULE_SRC}
    assert selection.contract_neighbours == {RULES: _RULE_SRC}
    assert selection.to_json()["contract_neighbour_count"] == 1


def test_a_rule_walking_src_does_not_run_for_a_change_under_tests_only(repo: Path) -> None:
    (repo / "tests/test_new.py").write_bytes(b"def test_new():\n    assert True\n")
    selection = _select(repo)
    assert selection.selected == {"tests/test_new.py": ("new_test",)}
    assert selection.contract_neighbours == {}


def test_a_tests_helper_walking_src_passes_the_rule_to_its_importers(tmp_path: Path) -> None:
    repo = _build(tmp_path / "repo", {**_FILES, **_HELPER_FILES})
    (repo / "src/app/extra.py").write_bytes(b"def unrelated_helper():\n    return 0\n")
    selection = _select(repo)
    assert selection.selected == {RULES: _RULE_SRC, USES_HELPER: (f"rule_scan:src:via:{HELPER}",)}


# --- shapes 2 and 3: a test naming, reading or patching the change -----------------------


def test_a_body_change_selects_the_path_source_and_monkeypatch_contracts(repo: Path) -> None:
    _edit(repo, LAUNCHER, "    return list(argv)\n", "    return [*argv]\n")
    selection = _select(repo)
    contracts = {
        PATCH: (f"monkeypatches:{LAUNCHER}::spawn",),
        RATCHET: _LAUNCHER_PATH,
        SOURCE: _LAUNCHER_SOURCE,
        RULES: _RULE_SRC,
    }
    # The edge rules pick only the test that executed spawn.
    assert selection.selected == {f"{LAUNCH}::test_spawn": (f"executes:{LAUNCHER}::spawn",), **contracts}
    assert selection.contract_neighbours == contracts
    # ``spawn`` is too short to tie a test by its mere mention: test_launch names it.
    assert selection.contract_stats["contract_names_too_short"] >= 1
    assert selection.contract_stats["contract_selected"] == len(contracts)


def test_a_changed_diagnostic_literal_selects_the_test_naming_it(repo: Path) -> None:
    _edit(repo, LAUNCHER, "'launcher_refused_oversized_argv'", "'launcher_refused_oversized_argv_list'")
    selection = _select(repo)
    assert selection.selected == {
        DIAGNOSTIC: (f"names_literal:{LAUNCHER}:launcher_refused_oversized_argv",),
        RATCHET: _LAUNCHER_PATH,
        SOURCE: _LAUNCHER_SOURCE,
        RULES: _RULE_SRC,
    }
    assert selection.contract_neighbours == selection.selected


def test_a_changed_function_selects_the_test_naming_it(repo: Path) -> None:
    _edit(repo, HELPERS, "    return sum(values)\n", "    return sum(values, 0)\n")
    selection = _select(repo)
    assert selection.selected == {SYMBOL: (f"names_symbol:{HELPERS}::compute_total",), RULES: _RULE_SRC}


def test_a_change_nothing_names_adds_no_contract_neighbour(tmp_path: Path) -> None:
    files = {path: text for path, text in _FILES.items() if path != RULES}
    repo = _build(tmp_path / "repo", files)
    _edit(repo, HELPERS, "    return 7\n", "    return 8\n")
    selection = _select(repo)
    assert selection.selected == {}
    assert selection.contract_neighbours == {}
    assert selection.contract_stats["contract_selected"] == 0
    assert selection.notes == ()


# --- bounds, reuse and fail-closed ---------------------------------------------------------


def test_a_term_more_test_files_name_than_the_cap_selects_nothing_and_is_counted(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tis, "CONTRACT_MAX_TERM_TEST_FILES", 0)
    _edit(repo, HELPERS, "    return sum(values)\n", "    return sum(values, 0)\n")
    selection = _select(repo)
    # A directory walk is never too common; the mentioned name is, under a zero cap.
    assert selection.selected == {RULES: _RULE_SRC}
    assert selection.contract_stats["contract_terms_too_common"] >= 1
    assert "contract_too_common:name:compute_total:1" in selection.notes


def test_unchanged_test_files_are_never_rescanned(repo: Path) -> None:
    _edit(repo, HELPERS, "    return sum(values)\n", "    return sum(values, 0)\n")
    _select(repo)
    again = _select(repo).contract_stats
    assert again["contract_files_scanned"] == len([path for path in _FILES if path.startswith("tests/")])
    assert again["contract_cache_misses"] == 0
    assert again["contract_cache_hits"] == again["contract_files_scanned"]
    _edit(repo, SYMBOL, "_CONTRACT = ", "# the names this contract lists\n_CONTRACT = ")
    edited = _select(repo).contract_stats
    assert edited["contract_cache_misses"] == 1
    stats = tis.contract_cache_stats()
    assert stats["size"] <= stats["limit"] == tis.CONTRACT_CACHE_LIMIT


def test_more_terms_than_the_bound_fail_closed_to_the_full_suite(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tis, "CONTRACT_MAX_TERMS", 1)
    _edit(repo, LAUNCHER, "'launcher_refused_oversized_argv'", "'launcher_refused_oversized_argv_list'")
    selection = tis.select_tests(repo, "HEAD")
    assert selection.full_suite_required
    assert selection.full_suite_reasons[0].startswith("contract_terms_over_limit:")
    assert selection.selected == {}


def test_an_unreadable_changed_file_fails_closed_to_the_full_suite(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "src/app/table.txt").write_bytes(b"'launcher_table_rows'\n")
    monkeypatch.setattr(tis._Selector, "_contract_new_content", lambda self, changes: {"src/app/table.txt": None})
    selection = tis.select_tests(repo, "HEAD")
    assert selection.full_suite_required
    assert selection.full_suite_reasons == ("contract_unreadable:src/app/table.txt",)


def test_change_terms_skip_comments_docstrings_and_short_pieces() -> None:
    old = b'def alpha():\n    """A docstring long enough to count."""\n    return "short"\n'
    new = b'def alpha():\n    """A docstring long enough to count, edited."""\n    return f"refused_{1}_oversized"\n'
    change = tis.ChangedFile("src/app/x.py", "modified", [(2, 2)], [(2, 2)])
    terms = tis.change_terms(change, old, new)
    assert terms.names == frozenset({"alpha"})
    # The f-string splits at its field; the docstrings and the 5-character "short" do not count.
    assert terms.literals == frozenset({"refused_", "_oversized"})
    comment = tis.ChangedFile("src/app/x.py", "modified", [(2, 1)], [(2, 1)])
    commented = b"def alpha():\n    # 'a long quoted comment text'\n    return 1\n"
    assert tis.change_terms(comment, commented, commented) == tis.ChangeTerms(frozenset(), frozenset())


# --- the contract rules alone, on in-memory trees (no git) -------------------------------


def _edited(files: dict[str, str], path: str, old: str, new: str) -> dict[str, str]:
    assert old in files[path]
    return {**files, path: files[path].replace(old, new, 1)}


def _contracts(
    files: dict[str, str], changes: list[tis.ChangedFile], base: Mapping[str, str | None]
) -> tuple[dict[str, tuple[str, ...]], dict[str, int], str | None]:
    """``_apply_contracts`` over ``files`` as the new tree and ``base`` as the old sides."""
    selector = tis._Selector(Path("."), "HEAD", None, _map_payload(files))
    sources = {path: text.encode("utf-8") for path, text in files.items() if path.endswith(".py")}
    selector.new_sources = sources
    blobs: dict[str, bytes | None] = {
        path: None if text is None else text.encode("utf-8") for path, text in base.items()
    }
    return selector._apply_contracts(changes, blobs, tis.ImportGraph(sources))


def _direct(
    files: dict[str, str], changes: list[tis.ChangedFile], base: dict[str, str]
) -> tuple[dict[str, tuple[str, ...]], dict[str, int]]:
    """:func:`_contracts`, which must not refuse."""
    added, stats, refusal = _contracts(files, changes, base)
    assert refusal is None
    return added, stats


def test_direct_a_rule_walking_src_ties_an_added_source_file() -> None:
    files = {**_FILES, "src/app/extra.py": "def unrelated_helper():\n    return 0\n"}
    added, _stats = _direct(files, [tis.ChangedFile("src/app/extra.py", "added")], {})
    assert added == {RULES: _RULE_SRC}
    added, _stats = _direct(
        {**_FILES, "tests/test_new.py": "def test_new():\n    assert True\n"},
        [tis.ChangedFile("tests/test_new.py", "added")],
        {},
    )
    # The new test is picked whole by the edge rules (new_test), never as its own contract.
    assert added == {}


def test_direct_a_tests_helper_passes_its_rule_to_its_importers() -> None:
    files = {**_FILES, **_HELPER_FILES, "src/app/extra.py": "def unrelated_helper():\n    return 0\n"}
    added, _stats = _direct(files, [tis.ChangedFile("src/app/extra.py", "added")], {})
    assert added == {RULES: _RULE_SRC, USES_HELPER: (f"rule_scan:src:via:{HELPER}",)}


def test_direct_a_body_change_ties_path_source_and_monkeypatch_contracts() -> None:
    files = _edited(_FILES, LAUNCHER, "    return list(argv)\n", "    return [*argv]\n")
    change = tis.ChangedFile(LAUNCHER, "modified", [(2, 1)], [(2, 1)])
    added, stats = _direct(files, [change], {LAUNCHER: _FILES[LAUNCHER]})
    assert added == {
        PATCH: (f"monkeypatches:{LAUNCHER}::spawn",),
        RATCHET: _LAUNCHER_PATH,
        SOURCE: _LAUNCHER_SOURCE,
        RULES: _RULE_SRC,
    }
    assert stats["contract_names_too_short"] == 1  # spawn: test_launch names it, executes it
    assert stats["contract_terms_too_common"] == 0


def test_direct_a_changed_literal_and_a_changed_name_tie_the_tests_naming_them() -> None:
    files = _edited(_FILES, LAUNCHER, "_oversized_argv'", "_oversized_argv_list'")
    change = tis.ChangedFile(LAUNCHER, "modified", [(6, 1)], [(6, 1)])
    added, _stats = _direct(files, [change], {LAUNCHER: _FILES[LAUNCHER]})
    assert added == {
        DIAGNOSTIC: (f"names_literal:{LAUNCHER}:launcher_refused_oversized_argv",),
        RATCHET: _LAUNCHER_PATH,
        SOURCE: _LAUNCHER_SOURCE,
        RULES: _RULE_SRC,
    }
    files = _edited(_FILES, HELPERS, "    return sum(values)\n", "    return sum(values, 0)\n")
    change = tis.ChangedFile(HELPERS, "modified", [(2, 1)], [(2, 1)])
    added, _stats = _direct(files, [change], {HELPERS: _FILES[HELPERS]})
    assert added == {SYMBOL: (f"names_symbol:{HELPERS}::compute_total",), RULES: _RULE_SRC}


def test_direct_a_change_nothing_names_ties_no_test() -> None:
    files = {path: text for path, text in _FILES.items() if path != RULES}
    edited = _edited(files, HELPERS, "    return 7\n", "    return 8\n")
    change = tis.ChangedFile(HELPERS, "modified", [(6, 1)], [(6, 1)])
    added, stats = _direct(edited, [change], {HELPERS: files[HELPERS]})
    assert added == {}
    assert stats["contract_terms"] >= 1 and stats["contract_terms_too_common"] == 0


def test_contract_facts_are_reused_by_digest_and_rescanned_on_a_change() -> None:
    data = _FILES[RULES].encode("utf-8")
    facts, _hit = tis.contract_facts(RULES, data)
    assert facts.scan_prefixes == frozenset({"src"})
    again, hit = tis.contract_facts(RULES, data)
    assert hit and again is facts
    changed, hit = tis.contract_facts(RULES, data + b"# edited\n")
    assert not hit and changed.scan_prefixes == facts.scan_prefixes
    assert tis.contract_facts(TMP_WALK, _FILES[TMP_WALK].encode("utf-8"))[0].scan_prefixes == frozenset()
    assert tis.contract_facts(RATCHET, _FILES[RATCHET].encode("utf-8"))[0].scan_prefixes == frozenset()
    source = tis.contract_facts(SOURCE, _FILES[SOURCE].encode("utf-8"))[0]
    assert source.source_modules == frozenset({"app.process_launcher"})
    assert tis.contract_facts(PATCH, _FILES[PATCH].encode("utf-8"))[0].patched == frozenset({"spawn"})
    stats = tis.contract_cache_stats()
    assert stats["hits"] >= 1 and stats["misses"] >= 1 and stats["size"] <= stats["limit"]


# --- review regressions: one per finding ---------------------------------------------------

_EXTRA = "src/app/extra.py"
_EXTRA_TEXT = "def unrelated_helper():\n    return 0\n"


def test_a_walk_of_a_root_relative_path_is_kept_as_a_rule_over_the_repository() -> None:
    root_rule = "tests/test_root_rule.py"
    text = (
        "import glob\nimport os\nfrom pathlib import Path\n\n\n"
        "def test_every_module_parses():\n"
        "    for path in Path('.').rglob('src/**/*.py'):\n        path.read_bytes()\n"
        "    assert os.walk('.') is not None\n"
        "    assert glob.glob('**/*.py', recursive=True) is not None\n"
    )
    # Before: ``"."`` and a leading glob normalised to the root ``""`` and were dropped.
    assert tis.contract_facts(root_rule, text.encode("utf-8"))[0].scan_prefixes == frozenset({"", "src"})
    files = {**_FILES, root_rule: text, _EXTRA: _EXTRA_TEXT}
    added, _stats = _direct(files, [tis.ChangedFile(_EXTRA, "added")], {})
    assert added == {RULES: _RULE_SRC, root_rule: ("rule_scan:.", "rule_scan:src")}


def test_a_changed_file_without_a_base_blob_fails_closed() -> None:
    files = _edited(_FILES, LAUNCHER, "    return list(argv)\n", "    return [*argv]\n")
    change = tis.ChangedFile(LAUNCHER, "modified", [(2, 1)], [(2, 1)])
    added, _stats, refusal = _contracts(files, [change], {LAUNCHER: None})
    assert (added, refusal) == ({}, f"contract_base_unreadable:{LAUNCHER}")
    # An added file has no base by definition: it counts whole and refuses nothing.
    added, _stats = _direct({**_FILES, _EXTRA: _EXTRA_TEXT}, [tis.ChangedFile(_EXTRA, "added")], {})
    assert added == {RULES: _RULE_SRC}


def test_a_changed_file_never_matches_its_own_terms(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tis, "CONTRACT_MAX_TERM_TEST_FILES", 1)
    also = "tests/test_also_names.py"
    files = _edited(
        {**_FILES, also: "# compute_total\ndef test_also_names_it():\n    pass\n"},
        HELPERS,
        "    return sum(values)\n",
        "    return sum(values, 0)\n",
    )
    changes = [tis.ChangedFile(HELPERS, "modified", [(2, 1)], [(2, 1)]), tis.ChangedFile(also, "added")]
    added, stats = _direct(files, changes, {HELPERS: _FILES[HELPERS]})
    # Before: the new test matched its own mention and itself, so compute_total named two
    # files past the cap of one and the unchanged SYMBOL test was lost.
    assert added == {SYMBOL: (f"names_symbol:{HELPERS}::compute_total",), RULES: _RULE_SRC}
    assert stats["contract_terms_too_common"] == 0


def test_a_walk_whose_bindings_never_settle_fails_closed() -> None:
    deep = "tests/test_deep_walk.py"
    text = (
        "from pathlib import Path\n\n\n"
        "def test_deep_walk():\n"
        "    here = Path(__file__).parent\n"
        "    for _ in range(3):\n        here = here / 'deeper'\n"
        "    assert list(here.rglob('*.py')) is not None\n"
    )
    # Three bindings (here twice, the loop target once); ``here`` grows one anchor a round
    # until it overflows CONTRACT_MAX_NAME_ANCHORS, so it never settles.
    rounds = 3 * (tis.CONTRACT_MAX_NAME_ANCHORS + 1) + 1
    # The bound is the round count the scan returns, never a load-dependent wall clock.
    assert tis.contract_facts(deep, text.encode("utf-8"))[0].scan_round_cap == rounds
    assert tis.contract_facts(RULES, _FILES[RULES].encode("utf-8"))[0].scan_round_cap == 0
    files = {**_FILES, deep: text, _EXTRA: _EXTRA_TEXT}
    added, _stats, refusal = _contracts(files, [tis.ChangedFile(_EXTRA, "added")], {})
    # NF-2026-02690: the unsettled walk reads an unknown subset of the repository, so it is
    # held as a walk of the root -- selected for any change -- and refuses nothing else.
    assert refusal is None
    assert added == {RULES: _RULE_SRC, deep: (f"contract_scan_unsettled:{deep}:{rounds}",)}


def test_an_upward_search_for_the_root_settles_and_walks_the_repository() -> None:
    nested = "tests/sub/test_upward.py"
    text = (
        "from pathlib import Path\n\n\n"
        "def test_finds_the_root():\n"
        "    root = Path(__file__).resolve()\n"
        "    while not (root / 'pyproject.toml').exists():\n        root = root.parent\n"
        "    assert list(root.rglob('*.toml')) is not None\n"
    )
    # Two bindings, but four ancestors to reach: a round per binding would not settle it.
    facts = tis.contract_facts(nested, text.encode("utf-8"))[0]
    assert facts.scan_round_cap == 0
    assert "" in facts.scan_prefixes


def test_a_changed_tests_helper_still_passes_its_rule_to_its_importers() -> None:
    helper = _HELPER_FILES[HELPER].replace("def source_files", "# every source file\ndef source_files")
    files = {**_FILES, **_HELPER_FILES, HELPER: helper, _EXTRA: _EXTRA_TEXT}
    changes = [tis.ChangedFile(HELPER, "modified", [(5, 0)], [(6, 1)]), tis.ChangedFile(_EXTRA, "added")]
    added, _stats = _direct(files, changes, {HELPER: _HELPER_FILES[HELPER]})
    # Only a changed *test* file is left out of the matches: a helper is never picked whole.
    assert added == {RULES: _RULE_SRC, USES_HELPER: (f"rule_scan:src:via:{HELPER}",)}


def test_quoted_strings_are_scanned_in_linear_time() -> None:
    assert tis._quoted_bodies("a \"first \\\" body\" b 'second'") == ["first \\\" body", "second"]
    # An unterminated apostrophe leaves the double-quoted diagnostic found.
    assert tis._quoted_bodies("it's \"launcher_refused_value\"") == ["launcher_refused_value"]
    # Each line is 20,000 characters of one unterminated quote; the old regex backtracked
    # exponentially on the first and quadratically on the second.
    for line in ('"' + "\\a" * 10_000, '"' + '\\"' * 10_000, "'" + "a" * 20_000):
        assert tis._text_literals(line.encode("utf-8"), [1]) == set()


def test_the_working_tree_reader_stays_inside_the_root_and_under_the_cap(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "table.txt").write_bytes(b"x" * 64)
    (tmp_path / "outside.txt").write_bytes(b"secret")
    assert tis._read_inside(root, "src/table.txt", 64) == (b"x" * 64, None)
    assert tis._read_inside(root, "src/table.txt", 63) == (None, "over_limit:63")
    assert tis._read_inside(root, "../outside.txt", 1024) == (None, "outside_root")
    assert tis._read_inside(root, "src/missing.txt", 1024) == (None, "unreadable")


def test_an_oversized_changed_file_fails_closed_naming_the_cap(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tis, "CONTRACT_MAX_READ_BYTES", 8)
    (repo / "src/app/table.txt").write_bytes(b"'launcher_table_rows'\n")
    selection = tis.select_tests(repo, "HEAD")
    assert selection.full_suite_required
    assert selection.full_suite_reasons == ("contract_unreadable:src/app/table.txt:over_limit:8",)


def test_a_symlink_out_of_the_root_is_never_read(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")
    try:
        (root / "link.txt").symlink_to(outside)
    except (OSError, NotImplementedError) as exc:  # capability probe: Windows without dev mode
        pytest.skip(f"symlinks unavailable here: {exc}")
    assert tis._read_inside(root, "link.txt", 1024) == (None, "outside_root")
