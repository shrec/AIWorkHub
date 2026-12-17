"""NF-2026-02619: a green recorded neighbour run leaves a request shard, wherever it ran.

Measured: every finalization neighbour run since 2026-12-09 recorded
``{"reason": "no_worker_shards", "tests": 0}`` and the impact map froze. The validation
sandbox grants the request's tree ``read_execute`` only (``_run_appcontainer_validation``),
so each xdist worker's shard write under ``<tree>/.aiworkhub/runtime/test_impact/shards``
raised inside ``pytest_sessionfinish``; xdist had already queued ``workerfinished``, the
controller saw a clean run, and the harvest globbed an empty directory.

These tests drive the real recorded-run -> ``record_impact_shard`` path -- since
NF-2026-02740 the post-accept sweep's (``post_accept_neighbour_sweep.record_impact_in_tree``)
-- with a real recorded ``pytest -n <width>`` run whose cwd and ``--rootdir=.`` are the
tree, nested where a worktree sits
(``<canonical>/.aiworkhub/runtime/worktrees/<id>/worktree``). The tree's shard directory
is made uncreatable (a file in its place: chmod is denied in the sandbox), the same
``OSError`` the read-only grant raises. Before the fix the run was green with
``no_worker_shards``; now the recorder writes to the run's temp, reports where, and the
harvest reads that report from the run's output.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_HERE = Path(__file__).resolve().parent
for _place in (_HERE.parent / "src", _HERE):
    if str(_place) not in sys.path:
        sys.path.insert(0, str(_place))

from aiworkhub import accept_neighbour_tests as neighbours  # noqa: E402
from aiworkhub import post_accept_neighbour_sweep as sweep  # noqa: E402
from aiworkhub import test_impact_recorder as recorder  # noqa: E402
from aiworkhub import test_impact_select as tis  # noqa: E402
from test_test_impact_nf02054 import ALPHA, BETA, _MAP, _record  # noqa: E402
from test_test_impact_refresh_nf02560 import (  # noqa: E402
    BETA_BODY,
    CORE,
    _CARD,
    _accept,
    _candidate,
    _decoded,
    _plain_tree,
    _real_run,
    _selection,
    _with_map,
)

_TESTS = ("tests/test_alpha.py", "tests/test_beta.py")


def _block_tree_shards(tree: Path) -> Path:
    """A file where the tree's shard directory would go: creating it raises, like a read-only tree."""
    blocked = recorder.shard_directory(tree)
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.write_text("not a directory\n", encoding="utf-8")
    return blocked


def _fallback_root(tree: Path) -> Path:
    return recorder.fallback_shard_directory(tree).parent


def _folded(path: object) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


@pytest.fixture(autouse=True)
def _no_host_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIWORKHUB_HOST_HEAVY_SLOT_HELD", "1")


@pytest.fixture(scope="module")
def full_map(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    return _record(_plain_tree(tmp_path_factory.mktemp("full") / "repo"), "0")


@pytest.fixture
def layout(tmp_path: Path, full_map: bytes) -> Iterator[tuple[Path, Path]]:
    """The canonical checkout with its map, and the candidate snapshot nested in its runtime."""
    canonical = _with_map(_plain_tree(tmp_path / "canonical"), full_map)
    tree = _candidate(
        canonical / ".aiworkhub" / "runtime" / "worktrees" / "req-1" / "worktree", BETA_BODY
    )
    yield canonical, tree
    shutil.rmtree(_fallback_root(tree), ignore_errors=True)


_SHARD = "post-accept-sweep-1"


def _sweep(canonical: Path, tree: Path) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    """NF-2026-02740: the post-accept sweep's recorded run in ``tree``, its commands and rows."""
    calls: list[str] = []
    rows: list[dict[str, Any]] = []

    def run(workspace: Any, authority: Any, route_metadata: Any) -> list[dict[str, Any]]:
        calls.append(authority["validation"][0])
        ran = _real_run(workspace, authority, route_metadata)
        rows.extend(ran)
        return ran

    outcome = sweep.record_impact_in_tree(
        canonical, _TESTS, _SHARD, card=_CARD, run=run,
        workspace=SimpleNamespace(path=str(tree)), route_metadata={},
    )
    return outcome, calls, rows


# --- reproduction: the tree cannot hold the shards ---------------------------------------


def test_a_green_recorded_run_in_a_tree_without_writable_shards_yields_a_request_shard(
    layout: tuple[Path, Path], full_map: bytes
) -> None:
    canonical, tree = layout
    blocked = _block_tree_shards(tree)
    _accept(canonical, BETA_BODY)  # the sweep records canonical HEAD after the promotion
    outcome, calls, rows = _sweep(canonical, tree)
    [command] = calls
    assert neighbours.IMPACT_RECORDER_ARG in command
    assert " -n 0 " not in command  # production's xdist workers write the shards
    shard = outcome["shard"]
    # Before NF-2026-02619: {"path": None, "reason": "no_worker_shards", "tests": 0}.
    assert shard["reason"] is None, shard
    assert shard["tests"] == 2
    assert blocked.is_file()  # nothing was written into the tree
    assert not _fallback_root(tree).exists()  # the fallback shards are removed once harvested
    # Control: the pre-fix harvest -- the tree's own directory, no report -- finds nothing
    # for this same green run, which is the measured ``no_worker_shards``.
    control = recorder.write_request_shard(tree, canonical, request_id="ctl")
    assert control.path is None and control.reason.startswith("no_worker_shards:searched="), control
    report = neighbours.impact_shard_report(rows)
    assert report is not None and report["written"] >= 1 and report["failed"] == 0, report
    assert _folded(report["directory"]) == _folded(recorder.fallback_shard_directory(tree))
    assert any(_folded(blocked) in _folded(place) for place in report["refused"]), report

    # ...and the sweep merged it: the map moves on for both recorded rows.
    merged = outcome["merge"]
    assert merged["reason"] is None and merged["tests"] == 2, merged
    data = (canonical / _MAP).read_bytes()
    assert data != full_map
    assert {ALPHA, BETA} <= set(_decoded(data))
    accepted = tis.content_digest((canonical / CORE).read_bytes())
    shared = json.loads(data)["digests"]
    assert _decoded(data)[BETA].get(tis.ROW_DIGESTS_KEY, shared).get(CORE) == accepted


def test_a_writable_tree_keeps_its_own_shard_directory(layout: tuple[Path, Path]) -> None:
    canonical, tree = layout
    _accept(canonical, BETA_BODY)
    outcome, _calls, rows = _sweep(canonical, tree)
    shard = outcome["shard"]
    assert shard["reason"] is None and shard["tests"] == 2, shard
    assert outcome["merge"]["reason"] is None, outcome
    report = neighbours.impact_shard_report(rows)
    assert report is not None, rows
    assert _folded(report["directory"]) == _folded(recorder.shard_directory(tree))
    assert report["refused"] == [] and not _fallback_root(tree).exists()


# --- a missing shard names where it looked and what the recorder said --------------------


def test_missing_shards_name_the_directory_searched_and_the_recorder_report(tmp_path: Path) -> None:
    tree, canonical = tmp_path / "tree", tmp_path / "canonical"
    tree.mkdir()
    canonical.mkdir()
    silent = recorder.write_request_shard(tree, canonical, request_id="req-1")
    assert silent.path is None
    assert silent.reason == (
        f"no_worker_shards:searched={recorder.shard_directory(tree)}:plugin=no_report"
    )
    failed = {
        "directory": str(recorder.shard_directory(tree)), "refused": [], "written": 0,
        "failed": 1, "errors": ["gw0.json:PermissionError:denied"],
    }
    named = recorder.write_request_shard(tree, canonical, request_id="req-1", report=failed)
    assert named.reason == (
        f"no_worker_shards:searched={recorder.shard_directory(tree)}"
        ":plugin=written=0:failed=1:errors=gw0.json:PermissionError:denied:refused="
    )
    assert not recorder.request_shard_directory(canonical, "req-1").exists()


def test_a_reported_directory_outside_the_two_shard_places_is_refused(tmp_path: Path) -> None:
    tree, canonical = tmp_path / "tree", tmp_path / "canonical"
    tree.mkdir()
    canonical.mkdir()
    elsewhere = tmp_path / "elsewhere" / "shards"
    elsewhere.mkdir(parents=True)
    (elsewhere / "gw0.json").write_text("{}", encoding="utf-8")
    result = recorder.write_request_shard(
        tree, canonical, request_id="req-1", report={"directory": str(elsewhere)}
    )
    assert result.path is None
    assert result.reason == f"shard_directory_unverified:{str(elsewhere)[:200]}"
    assert (elsewhere / "gw0.json").is_file()  # an unverified place is neither read nor removed
    other = recorder.fallback_shard_directory(tmp_path / "other-tree")
    result = recorder.write_request_shard(
        tree, canonical, request_id="req-1", report={"directory": str(other)}
    )
    assert result.reason == f"shard_directory_unverified:{str(other)[:200]}"


def test_the_fallback_directory_uses_userprofile_without_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert recorder.fallback_shard_directory(tmp_path / "tree").is_relative_to(tmp_path)


def test_the_report_line_is_read_from_any_row_output_and_the_last_one_wins() -> None:
    first = {"directory": "a", "written": 1}
    last = {"directory": "b", "written": 2}
    rows = [
        {"stdout_tail": "noise\n" + tis.SHARD_REPORT_PREFIX + json.dumps(first)},
        {"stderr_tail": tis.SHARD_REPORT_PREFIX + "{not json"},
        {"stdout_tail": "1 passed\n" + tis.SHARD_REPORT_PREFIX + json.dumps(last) + "\n"},
    ]
    assert neighbours.impact_shard_report(rows) == last
    assert neighbours.impact_shard_report([{"stdout_tail": "2 passed"}]) is None
    assert neighbours.impact_shard_report(None) is None


# --- the release cut's complete session still rewrites the map -----------------------------


def test_a_complete_session_merge_rewrites_the_map_from_the_temp_shards(tmp_path: Path) -> None:
    tree = _plain_tree(tmp_path / "repo")
    _block_tree_shards(tree)
    try:
        payload = _record(tree, "2")
    finally:
        shutil.rmtree(_fallback_root(tree), ignore_errors=True)
    rows = _decoded(payload)
    assert {ALPHA, BETA} <= set(rows)
    assert json.loads(payload)["digests"][CORE] == tis.content_digest((tree / CORE).read_bytes())
