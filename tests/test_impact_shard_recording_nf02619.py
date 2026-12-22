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


# --- NF-2026-02979: session shards are consumed; decided requests are pruned ----------------
#
# Deletion ownership is split: a complete merge deletes the shards it merged; a partial
# session (every neighbour run) leaves them for the harvest, which deletes exactly what it
# read; the controller clears whatever is left once at the next session start.


def _fake_read(seen: list[list[str]], gaps: frozenset[str] = frozenset()) -> Any:
    def read(shards: list[Path]) -> SimpleNamespace:
        seen.append([shard.name for shard in shards])
        return SimpleNamespace(rows={}, files={}, gaps=set(gaps), import_time=set(), import_reads={})

    return read


def _session_shards(root: Path, *names: str) -> Path:
    directory = recorder.shard_directory(root)
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_text("{}", encoding="utf-8")
    return directory


def _shard_names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.glob("*.json"))


def test_a_complete_merge_deletes_the_session_shards_it_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shards = _session_shards(tmp_path, "gw0.json", "gw1.json")
    request = _request_with_task(tmp_path, "req-1", "T-1")
    seen: list[list[str]] = []
    monkeypatch.setattr(recorder, "_read_shards", _fake_read(seen))

    result = recorder.merge_shards(tmp_path)

    assert result.reason is None and result.map_path is not None, result
    assert result.map_path.is_file()
    assert seen == [["gw0.json", "gw1.json"]]
    assert _shard_names(shards) == []
    assert (request / "tree.json").is_file()  # per-request subdirectories are untouched


def test_a_partial_merge_leaves_the_shards_for_the_harvest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shards = _session_shards(tmp_path, "gw0.json", "gw1.json")
    seen: list[list[str]] = []
    monkeypatch.setattr(recorder, "_read_shards", _fake_read(seen, frozenset({"stopped"})))

    result = recorder.merge_shards(tmp_path)

    assert result.map_path is None and result.reason is not None, result
    assert _shard_names(shards) == ["gw0.json", "gw1.json"]
    assert recorder.merge_shards(tmp_path / "empty").reason == "no_shards"


def test_the_harvest_deletes_exactly_the_worker_shards_it_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree, canonical = tmp_path / "tree", tmp_path / "canonical"
    canonical.mkdir()
    source = _session_shards(tree, "gw0.json", "gw1.json")
    (source / "notes.txt").write_text("keep", encoding="utf-8")
    seen: list[list[str]] = []
    monkeypatch.setattr(recorder, "_read_shards", _fake_read(seen))  # no rows: nothing is written

    result = recorder.write_request_shard(tree, canonical, request_id="req-1")

    assert result.path is None and result.reason == "no_recorded_tests", result
    assert seen == [["gw0.json", "gw1.json"]]
    assert _shard_names(source) == []  # deleted although no request shard was written
    assert (source / "notes.txt").is_file()
    assert not recorder.request_shard_directory(canonical, "req-1").exists()


def test_a_stale_shard_of_an_earlier_session_is_never_merged_into_a_later_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shards = _session_shards(tmp_path, "gw3.json")
    seen: list[list[str]] = []
    monkeypatch.setattr(recorder, "_read_shards", _fake_read(seen, frozenset({"stopped"})))
    assert recorder.merge_shards(tmp_path).map_path is None  # the earlier session was partial
    assert _shard_names(shards) == ["gw3.json"]  # ...and left its shard

    def configure(worker_id: str | None) -> Any:
        plugin = recorder.ImpactRecorder(tmp_path, None)
        config = SimpleNamespace(
            pluginmanager=SimpleNamespace(get_plugin=lambda _name: plugin),
            option=SimpleNamespace(basetemp=None),
        )
        if worker_id is not None:
            config.workerinput = {
                "workerid": worker_id, recorder.SHARD_DIRECTORY_INPUT: str(shards),
            }
        recorder.pytest_configure(config)
        return plugin

    configure("gw0")  # an xdist worker joins the controller's session: nothing is cleared
    assert _shard_names(shards) == ["gw3.json"]
    configure(None)  # the controller starting a later session clears the leftover once
    assert _shard_names(shards) == []

    (shards / "gw0.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(recorder, "_read_shards", _fake_read(seen))
    recorder.merge_shards(tmp_path)

    assert seen == [["gw3.json"], ["gw0.json"]]


def _request_with_task(root: Path, request_id: str, task_id: str | None) -> Path:
    directory = recorder.request_shard_directory(root, request_id)
    directory.mkdir(parents=True)
    (directory / "tree.json").write_text("{}", encoding="utf-8")
    if task_id is not None:
        (directory / recorder.REQUEST_TASK_FILE).write_text(task_id + "\n", encoding="utf-8")
    return directory


def test_prune_decided_request_shards_removes_decided_and_keeps_the_rest(tmp_path: Path) -> None:
    decided = _request_with_task(tmp_path, "r-done", "T-done")
    undecided = _request_with_task(tmp_path, "r-live", "T-live")
    unknown = _request_with_task(tmp_path, "r-unknown", "T-unknown")
    untagged = _request_with_task(tmp_path, "r-untagged", None)
    asked: list[str] = []

    def is_decided(task_id: str) -> bool:
        asked.append(task_id)
        return task_id == "T-done"

    assert recorder.prune_decided_request_shards(tmp_path, is_decided) == 1
    assert not decided.exists()
    assert undecided.is_dir() and unknown.is_dir() and untagged.is_dir()
    assert "T-done" in asked and "" not in asked


def test_prune_decided_request_shards_fails_closed_when_the_predicate_fails(tmp_path: Path) -> None:
    kept = _request_with_task(tmp_path, "r-1", "T-1")
    truthy = _request_with_task(tmp_path, "r-2", "T-2")

    def is_decided(task_id: str) -> Any:
        if task_id == "T-1":
            raise RuntimeError("task store unreadable")
        return "yes"  # not exactly True: not a decision

    assert recorder.prune_decided_request_shards(tmp_path, is_decided) == 0
    assert kept.is_dir() and truthy.is_dir()
    assert recorder.prune_decided_request_shards(tmp_path / "absent", lambda task_id: True) == 0
