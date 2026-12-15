"""NF-2026-02707: a moved recorded dependency joins the change set at accept.

Without ``recorded_head`` a recorded, non-changed path whose content moved since recording
no longer refuses the whole impact lane: every map test whose row references it is
selected whole and selection goes on for the changed paths. A moved global invalidator
(conftest.py) still hands the decision to the structural lane. At accept, a request
shard merges its clean rows and drops only the rows touching a path the accepted tree moved.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import test_impact_recorder as recorder
from aiworkhub import test_impact_select as tis

MOD = "src/pkg/mod.py"
HELPER = "src/pkg/helper.py"
CONFTEST = "tests/conftest.py"
TEST_MOD = "tests/test_mod.py"
TEST_HELPER = "tests/test_helper.py"
TEST_READS = "tests/test_reads.py"
TEST_PLAIN = "tests/test_plain.py"
NODE_F = f"{TEST_MOD}::test_f"
NODE_H = f"{TEST_HELPER}::test_h"
NODE_R = f"{TEST_READS}::test_r"
NODE_P = f"{TEST_PLAIN}::test_p"
_FILES = {
    ".gitignore": ".aiworkhub/\n__pycache__/\n",
    "src/pkg/__init__.py": "",
    MOD: "def f():\n    return 1\n",
    HELPER: "def h():\n    return 2\n",
    CONFTEST: "",
    TEST_MOD: "from pkg import mod\n\n\ndef test_f():\n    assert mod.f() == 1\n",
    TEST_HELPER: "from pkg import helper\n\n\ndef test_h():\n    assert helper.h() == 2\n",
    TEST_READS: "def test_r():\n    assert True\n",
    TEST_PLAIN: "def test_p():\n    assert True\n",
}
# Decoded rows (code by name): test_h executes the helper, test_r reads it as data.
_ROWS: dict[str, dict[str, Any]] = {
    NODE_F: {"file": TEST_MOD, "code": [f"{MOD}::f", NODE_F], "reads": []},
    NODE_H: {"file": TEST_HELPER, "code": [f"{HELPER}::h", NODE_H], "reads": []},
    NODE_R: {"file": TEST_READS, "code": [NODE_R], "reads": [HELPER]},
    NODE_P: {"file": TEST_PLAIN, "code": [NODE_P], "reads": []},
}
_MOVED_HELPER = b"def h():\n    return 1 + 1\n"


def _git(repo: Path, *args: str) -> str:
    argv = [
        "git", "-c", "user.name=impact", "-c", "user.email=impact@example.invalid",
        "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args,
    ]
    return subprocess.run(argv, cwd=repo, check=True, capture_output=True, text=True).stdout


def _map_payload(root: Path) -> dict[str, Any]:
    objects = sorted({item for row in _ROWS.values() for item in row["code"]})
    index = {item: position for position, item in enumerate(objects)}
    tests = {
        nodeid: {
            "file": row["file"], "code": [index[item] for item in row["code"]],
            "reads": list(row["reads"]), "children": [], "incomplete": False,
        }
        for nodeid, row in _ROWS.items()
    }
    recorded = sorted(path for path in _FILES if path.endswith(".py") and path != "src/pkg/__init__.py")
    return {
        "schema_id": tis.SCHEMA_ID,
        "objects": objects,
        "tests": tests,
        "digests": {path: tis.content_digest((root / path).read_bytes()) for path in recorded},
        "import_time": [],
        "import_reads": {},
    }


def _map_file(root: Path) -> Path:
    return tis.map_directory(root) / tis.MAP_FILE_NAME


def _write_map(root: Path, payload: Any) -> None:
    target = _map_file(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload), encoding="utf-8")


def _make_tree(path: Path, *, repository: bool) -> Path:
    path.mkdir()
    for relative, text in _FILES.items():
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    if repository:
        _git(path, "init", "-q", "--template=")
        _git(path, "add", "--", *sorted(_FILES))
        _git(path, "commit", "-q", "-m", "fixture")
    return path


@pytest.fixture
def trees(tmp_path: Path, native_git_cwd_or_skip: Any) -> tuple[Path, Path]:
    """Canonical with a map recorded without recorded_head, and a candidate editing ``f``."""
    root = _make_tree(tmp_path / "canonical", repository=False)
    _write_map(root, _map_payload(root))
    candidate = _make_tree(tmp_path / "candidate", repository=True)
    (candidate / MOD).write_bytes(b"def f():\n    return int('1')\n")
    return root, candidate


def _lane(root: Path, candidate: Path) -> tuple[Any, str]:
    return neighbours._impact_lane(root, [MOD], [], 10, candidate)


# --- the accept lane -------------------------------------------------------------------


def test_a_moved_dependency_selects_exactly_the_tests_referencing_it(trees: tuple[Path, Path]) -> None:
    root, candidate = trees
    baseline, why = _lane(root, candidate)
    assert why == "" and baseline is not None
    assert baseline.lane == neighbours.LANE_IMPACT_MAP
    assert baseline.lane_reason == "impact_map_fresh:1"
    assert TEST_HELPER not in baseline.tests and TEST_READS not in baseline.tests
    assert NODE_H not in baseline.tests and NODE_R not in baseline.tests

    (root / HELPER).write_bytes(_MOVED_HELPER)  # accepted on canonical after the recording
    selection, why = _lane(root, candidate)
    assert why == "", why
    assert selection is not None and selection.lane == neighbours.LANE_IMPACT_MAP
    assert selection.lane_reason == "impact_map_fresh:1:moved_dependencies:1"
    # The changed path's tests stay; the tests whose rows reference the moved helper
    # (executed or read) are added, whole; nothing else is.
    assert set(baseline.tests) <= set(selection.tests)
    assert set(selection.tests) - set(baseline.tests) == {TEST_HELPER, TEST_READS}
    assert TEST_PLAIN not in selection.tests and NODE_P not in selection.tests


@pytest.mark.parametrize("also_helper", [False, True], ids=["conftest_only", "conftest_and_helper"])
def test_a_moved_conftest_still_falls_back(trees: tuple[Path, Path], also_helper: bool) -> None:
    root, candidate = trees
    (root / CONFTEST).write_bytes(b"import os  # noqa: F401\n")
    if also_helper:
        (root / HELPER).write_bytes(_MOVED_HELPER)
    assert _lane(root, candidate) == (None, f"impact_map_stale_dependency:{CONFTEST}")


def test_the_selector_runs_a_moved_path_s_tests_whole_and_keeps_it_out_of_the_diff(
    trees: tuple[Path, Path],
) -> None:
    root, candidate = trees
    selection = tis.select_tests(
        candidate, "HEAD", paths=[MOD], map_path=_map_file(root), moved=(HELPER,)
    )
    assert not selection.full_suite_required, selection.full_suite_reasons
    assert selection.changed_paths == (MOD,)
    assert selection.selected[TEST_HELPER] == (f"moved:{HELPER}",)
    assert selection.selected[TEST_READS] == (f"moved:{HELPER}",)
    assert TEST_PLAIN not in selection.selected and NODE_P not in selection.selected
    invalidated = tis.select_tests(
        candidate, "HEAD", paths=[MOD], map_path=_map_file(root), moved=(CONFTEST,)
    )
    assert invalidated.full_suite_required
    assert invalidated.full_suite_reasons == (f"global_invalidator:{CONFTEST}",)


# --- the accept-time shard merge --------------------------------------------------------


def _write_shard(root: Path, request_id: str, sources: dict[str, bytes]) -> None:
    """A request shard re-recording test_f and test_h against ``sources`` (path -> bytes)."""
    rows = {
        nodeid: {**_ROWS[nodeid], "children": [], "incomplete": False}
        for nodeid in (NODE_F, NODE_H)
    }
    referenced = {path for row in rows.values() for path in recorder._references(row)}
    digests = {
        path: tis.content_digest(sources[path] if path in sources else (root / path).read_bytes())
        for path in sorted(referenced)
    }
    key = recorder.tree_digest(digests)
    directory = recorder.request_shard_directory(root, request_id)
    directory.mkdir(parents=True)
    payload = {
        "schema_id": recorder.REQUEST_SHARD_SCHEMA_ID, "request_id": request_id,
        "task_id": "T-1", "tree_digest": key, "tests": rows, "digests": digests,
    }
    (directory / f"{key}.json").write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture
def canonical(tmp_path: Path) -> Path:
    root = _make_tree(tmp_path / "canonical", repository=False)
    _write_map(root, _map_payload(root))
    return root


def _decoded_row(payload: dict[str, Any], nodeid: str) -> dict[str, Any]:
    row = payload["tests"][nodeid]
    return {**row, "code": [payload["objects"][index] for index in row["code"]]}


def test_a_shard_merges_its_clean_rows_and_drops_only_rows_touching_a_moved_path(
    canonical: Path,
) -> None:
    new_mod = b"def f():\n    return 3 - 2\n"
    # The candidate recorded both rows; canonical accepted its f but moved h differently.
    _write_shard(canonical, "req-1", {MOD: new_mod, HELPER: b"def h():\n    return 4 // 2\n"})
    (canonical / MOD).write_bytes(new_mod)
    (canonical / HELPER).write_bytes(_MOVED_HELPER)
    before = json.loads(_map_file(canonical).read_bytes())

    merged = recorder.merge_request_shard(canonical, "req-1")
    assert merged.reason is None and merged.path == _map_file(canonical)
    assert (merged.tests, merged.dropped) == (1, 1)
    assert merged.to_json()["dropped"] == 1
    assert not recorder.request_shard_directory(canonical, "req-1").exists()
    after = json.loads(_map_file(canonical).read_bytes())
    # The clean row merged: the map is fresh for the accepted f.
    assert after["digests"][MOD] == tis.content_digest(new_mod)
    # The dropped row and the moved path's shared digest are untouched.
    assert after["digests"][HELPER] == before["digests"][HELPER]
    assert _decoded_row(after, NODE_H) == _decoded_row(before, NODE_H)
    assert set(after["tests"]) == set(before["tests"])


def test_a_shard_whose_every_row_touches_a_moved_path_is_refused_byte_identical(
    canonical: Path,
) -> None:
    _write_shard(canonical, "req-2", {MOD: b"def f():\n    return 9\n", HELPER: b"def h():\n    return 9\n"})
    before = _map_file(canonical).read_bytes()
    merged = recorder.merge_request_shard(canonical, "req-2")
    assert merged.path is None and merged.reason is not None
    assert merged.reason.startswith("tree_digest_mismatch:") and merged.reason.endswith(f":2:{HELPER}")
    assert "dropped" not in merged.to_json()
    assert _map_file(canonical).read_bytes() == before


def test_a_shard_with_clean_rows_still_fails_closed_on_an_unreadable_map(canonical: Path) -> None:
    _write_shard(canonical, "req-3", {})
    _map_file(canonical).write_text("{not json", encoding="utf-8")
    merged = recorder.merge_request_shard(canonical, "req-3")
    assert merged.path is None and merged.reason is not None
    assert merged.reason.startswith("map_unavailable:")
    assert _map_file(canonical).read_text(encoding="utf-8") == "{not json"


def test_a_moved_import_time_dependency_selects_its_importers(trees: tuple[Path, Path]) -> None:
    root, candidate = trees
    payload = _map_payload(root)
    # No row names the helper: only importing test_helper.py executes it.
    payload["tests"][NODE_H]["code"] = [payload["objects"].index(NODE_H)]
    payload["tests"][NODE_R]["reads"] = []
    payload["import_time"] = [f"{HELPER}::h"]
    _write_map(root, payload)
    selection = tis.select_tests(
        candidate, "HEAD", paths=[MOD], map_path=_map_file(root), moved=(HELPER,)
    )
    assert not selection.full_suite_required, selection.full_suite_reasons
    picked = {key: why for key, why in selection.selected.items() if key in (NODE_H, TEST_HELPER)}
    assert picked and all(f"moved:{HELPER}" in why for why in picked.values()), selection.selected
    assert TEST_PLAIN not in selection.selected and NODE_P not in selection.selected
