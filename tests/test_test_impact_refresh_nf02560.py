"""NF-2026-02560: recorded neighbour runs refresh the test-impact map incrementally.

Against the NF-2026-02054 git fixture, recorded once in full by a real recorder child: a
candidate copy edits ``app.core.beta``'s body, a real neighbour command with the recorder
runs in that copy, its worker shards become a request shard under the canonical
checkout, and the merge folds it into the map. Recorder overhead was measured before
wiring (see ``test_impact_recorder``'s NF-2026-02560 section): +20.6% on one real
neighbour batch. NF-2026-02740: that run is no longer finalization's -- finalization
runs its neighbours plain; here the accepted selection is recorded on canonical HEAD by
the owner's recorded run, harvested and merged (``_record_in_tree``).
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_HERE = Path(__file__).resolve().parent
for _place in (_HERE.parent / "src", _HERE):
    if str(_place) not in sys.path:
        sys.path.insert(0, str(_place))

from aiworkhub import accept_neighbour_tests as neighbours  # noqa: E402
from aiworkhub import test_impact_recorder as recorder  # noqa: E402
from aiworkhub import test_impact_select as tis  # noqa: E402
from aiworkhub.toolchain_authority import RECEIPT_CARD_KEY  # noqa: E402
from test_test_impact_nf02054 import (  # noqa: E402
    ALPHA,
    BETA,
    _FILES,
    _MAP,
    _child_env,
    _edit,
    _git,
    _make_repo,
    _record,
)

CORE = "src/app/core.py"
BETA_BODY = ("def beta():\n    return 2\n", "def beta():\n    value = 2\n    return value\n")
_CARD = {
    "task_id": "T-1",
    "allowed_writes": [CORE],
    "validation": ["python -m pytest tests/test_alpha.py -q"],
    "validation_roles": ["generic"],
    "work_kind": "generic",
    RECEIPT_CARD_KEY: {"digest": "a"},
}


def _real_run(workspace: Any, authority: Any, route_metadata: Any) -> list[dict[str, Any]]:
    """The declared-validation runner's shape, executing the neighbour command for real."""
    [command] = authority["validation"]
    argv = shlex.split(command)
    assert argv[:3] == ["python", "-m", "pytest"], command
    argv = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *argv[3:]]
    done = subprocess.run(argv, cwd=workspace.path, env=_child_env(), capture_output=True, text=True)
    return [
        {"command": command, "returncode": done.returncode, "timed_out": False,
         "stdout_tail": (done.stdout + done.stderr)[-3000:]}
    ]


def _plain_tree(path: Path) -> Path:
    """The fixture files without a git checkout: recording, harvest and merge need none."""
    for relative, text in _FILES.items():
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    return path


def _candidate(path: Path, *edits: tuple[str, str]) -> Path:
    tree = _plain_tree(path)
    for old, new in edits:
        _edit(tree, CORE, old, new)
    return tree


def _recorded_run(tree: Path, *tests: str) -> list[dict[str, Any]]:
    command = neighbours.neighbour_command(tests, tree=tree, record_impact=True)
    assert neighbours.IMPACT_RECORDER_ARG in command
    rows = _real_run(SimpleNamespace(path=str(tree)), {"validation": [command]}, {})
    assert rows[0]["returncode"] == 0, rows[0]["stdout_tail"]
    return rows


def _accept(repo: Path, *edits: tuple[str, str]) -> None:
    """Promote the candidate's change into the canonical checkout (and commit it in git)."""
    for old, new in edits:
        _edit(repo, CORE, old, new)
    if (repo / ".git").exists():
        _git(repo, "add", "--", CORE)
        _git(repo, "commit", "-q", "-m", "accepted")


def _decoded(payload: bytes) -> dict[str, dict[str, Any]]:
    data = json.loads(payload)
    objects = data["objects"]
    return {
        nodeid: {**row, "code": sorted(objects[index] for index in row["code"])}
        for nodeid, row in data["tests"].items()
    }


@pytest.fixture(scope="module")
def full_map(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    return _record(_plain_tree(tmp_path_factory.mktemp("full") / "repo"), "0")


# Function scope: the harvest consumes the recorded worker shards (NF-2026-02979),
# so every test needs its own recorded tree.
@pytest.fixture
def beta_candidate(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A candidate copy with beta's body edited, after a recorded neighbour run of test_beta."""
    tree = _candidate(tmp_path_factory.mktemp("beta") / "candidate", BETA_BODY)
    _recorded_run(tree, "tests/test_beta.py")
    return tree


def _with_map(repo: Path, full_map: bytes) -> Path:
    (repo / _MAP).parent.mkdir(parents=True)
    (repo / _MAP).write_bytes(full_map)
    return repo


@pytest.fixture
def canonical(tmp_path: Path, full_map: bytes) -> Path:
    """The canonical checkout as files with the full map: what harvest and merge read."""
    return _with_map(_plain_tree(tmp_path / "canonical"), full_map)


@pytest.fixture
def git_canonical(tmp_path: Path, full_map: bytes) -> Path:
    """The canonical checkout as a git repository: the selector diffs against its HEAD."""
    return _with_map(_make_repo(tmp_path / "canonical"), full_map)


@pytest.fixture(autouse=True)
def _no_host_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIWORKHUB_HOST_HEAVY_SLOT_HELD", "1")


def _selection(*tests: str) -> neighbours.NeighbourSelection:
    return neighbours.NeighbourSelection(
        tests=tests, reason="", limit=12, production_paths=(CORE,), related_count=len(tests)
    )


def _finalize(
    monkeypatch: pytest.MonkeyPatch, canonical: Path, tree: Path, run: Any, *tests: str
) -> dict[str, Any] | None:
    monkeypatch.setattr(neighbours, "select_neighbour_tests", lambda *a, **k: _selection(*tests))
    monkeypatch.setattr(neighbours, "relay_missing_in_candidate", lambda root: "")
    return neighbours.run_finalization_neighbours(
        canonical, [CORE], _CARD, [], run=run, workspace=SimpleNamespace(path=str(tree)),
        route_metadata={}, candidate_root=tree, request_id="req-1",
    )


_SHARD = "accepted-impact-1"


def _at(tree: Path) -> SimpleNamespace:
    return SimpleNamespace(path=str(tree))


def _record_in_tree(canonical: Path, workspace: Any, run: Any, *tests: str) -> dict[str, Any]:
    """A recorded neighbour run in ``workspace``, harvested as ``_SHARD``, merged into ``canonical``.

    Composes the owner's steps -- ``run_neighbour_tests(record_impact=True)``, then
    ``record_impact_shard``, then ``merge_accepted_impact_shard`` -- and never raises:
    ``shard`` and ``merge`` name each step's outcome (``merge`` is ``None`` when untried).
    """
    selection = neighbours.NeighbourSelection(
        tests=tuple(tests), reason="impact_recording", limit=len(tests)
    )
    try:
        evidence = neighbours.run_neighbour_tests(
            selection, _CARD, run=run, workspace=workspace, route_metadata={},
            base_workspace=lambda _ws, _card: nullcontext(workspace), record_impact=True,
        )
    except Exception as exc:  # noqa: BLE001 -- a red recorded run leaves the map as it is
        return {"shard": neighbours._impact_failure("run", exc), "merge": None}
    if not evidence.get(neighbours.IMPACT_RECORDED_KEY):
        reason = evidence.get("impact_recording_discarded") or "recorded_run_env_skipped"
        return {"shard": neighbours._impact_result(None, f"not_recorded:{reason}"), "merge": None}
    shard = neighbours.record_impact_shard(
        neighbours._tree_root(workspace), canonical, request_id=_SHARD,
        rows=evidence.get("validation"),
    )
    if shard.get("reason") is not None:
        return {"shard": shard, "merge": None}
    return {"shard": shard, "merge": neighbours.merge_accepted_impact_shard(canonical, _SHARD)}


def _stale_reasons(selection: tis.Selection, test: str) -> list[str]:
    file = test.split("::", 1)[0]
    return [reason for key in (test, file) for reason in selection.selected.get(key, ())]


# --- finalization runs plain; a recorded run on canonical HEAD records and merges ---------


def test_a_shard_merged_after_accept_leaves_the_neighbours_fresh_on_the_new_head(
    monkeypatch: pytest.MonkeyPatch, canonical: Path, tmp_path: Path, full_map: bytes
) -> None:
    tree = _candidate(tmp_path / "candidate", BETA_BODY)
    evidence = _finalize(monkeypatch, canonical, tree, _real_run, "tests/test_beta.py")
    assert evidence is not None and evidence["passed"] is True
    # NF-2026-02740: finalization ran without the recorder and left no shard.
    assert neighbours.IMPACT_RECORDER_ARG not in evidence["command"]
    assert evidence[neighbours.IMPACT_SHARD_KEY]["reason"] == "not_recorded:post_accept_sweep"
    assert not recorder.request_shard_directory(canonical, "req-1").exists()
    assert (canonical / _MAP).read_bytes() == full_map  # finalization never writes the map

    _accept(canonical, BETA_BODY)
    seen: dict[str, Any] = {}
    real_merge = neighbours.merge_accepted_impact_shard

    def spy(repo: Path, shard_id: str) -> dict[str, Any]:
        [written] = sorted(recorder.request_shard_directory(repo, shard_id).glob("*.json"))
        seen.update(path=written, payload=json.loads(written.read_bytes()))
        assert (repo / _MAP).read_bytes() == full_map  # the harvest never writes the map
        return real_merge(repo, shard_id)

    monkeypatch.setattr(neighbours, "merge_accepted_impact_shard", spy)
    outcome = _record_in_tree(canonical, _at(tree), _real_run, "tests/test_beta.py")
    shard, merged = outcome["shard"], outcome["merge"]
    assert shard["reason"] is None and shard["tests"] == 1, outcome
    assert Path(shard["path"]) == seen["path"]
    payload = seen["payload"]
    assert payload["tree_digest"] == seen["path"].stem == recorder.tree_digest(payload["digests"])
    assert set(payload["tests"]) == {BETA}
    assert merged["reason"] is None and merged["tests"] == 1, merged
    assert not recorder.request_shard_directory(canonical, _SHARD).exists()
    after, before = _decoded((canonical / _MAP).read_bytes()), _decoded(full_map)
    assert set(after) == set(before)
    assert {k: v for k, v in after.items() if k != BETA} == {k: v for k, v in before.items() if k != BETA}
    # app.core is still held by test_alpha's untouched row: beta's new digest is its own.
    shared = json.loads((canonical / _MAP).read_bytes())["digests"]
    assert shared[CORE] == json.loads(full_map)["digests"][CORE]
    assert after[BETA][tis.ROW_DIGESTS_KEY] == {CORE: tis.content_digest((canonical / CORE).read_bytes())}


def test_after_the_merge_the_next_selection_reports_no_recorded_test_stale(
    git_canonical: Path, beta_candidate: Path
) -> None:
    assert recorder.write_request_shard(beta_candidate, git_canonical, request_id="req-1").reason is None
    _accept(git_canonical, BETA_BODY)
    # Control: before the merge the map's beta row predates the accepted body.
    assert any("beta" in reason for reason in _stale_reasons(tis.select_tests(git_canonical, "HEAD"), BETA))
    assert recorder.merge_request_shard(git_canonical, "req-1").reason is None
    selection = tis.select_tests(git_canonical, "HEAD")
    assert not selection.full_suite_required, selection.full_suite_reasons
    assert _stale_reasons(selection, BETA) == []
    assert _stale_reasons(selection, ALPHA) == []


def test_rows_the_shard_did_not_record_keep_their_old_digests_and_stay_selected(
    git_canonical: Path, tmp_path: Path
) -> None:
    tree = _candidate(tmp_path / "candidate", BETA_BODY)
    _recorded_run(tree, "tests/test_alpha.py")  # beta changed, but only alpha re-recorded
    written = recorder.write_request_shard(tree, git_canonical, request_id="req-a", task_id="T-a")
    assert written.reason is None and written.tests == 1
    _accept(git_canonical, BETA_BODY)
    assert recorder.merge_request_shard(git_canonical, "req-a").reason is None
    selection = tis.select_tests(git_canonical, "HEAD")
    assert any("beta" in reason for reason in _stale_reasons(selection, BETA)), selection.selected
    assert _stale_reasons(selection, ALPHA) == []


def test_a_shard_whose_tree_digest_differs_from_the_accepted_tree_is_not_merged(
    canonical: Path, beta_candidate: Path
) -> None:
    assert recorder.write_request_shard(beta_candidate, canonical, request_id="req-1").reason is None
    _accept(canonical, ("def beta():\n    return 2\n", "def beta():\n    return 1 + 1\n"))
    before = (canonical / _MAP).read_bytes()
    merged = neighbours.merge_accepted_impact_shard(canonical, "req-1")
    assert merged["path"] is None and merged["reason"].startswith("tree_digest_mismatch:")
    assert CORE in merged["reason"]
    assert (canonical / _MAP).read_bytes() == before
    assert not recorder.request_shard_directory(canonical, "req-1").exists()


def test_a_failed_merge_leaves_the_map_byte_identical(
    monkeypatch: pytest.MonkeyPatch, canonical: Path, beta_candidate: Path
) -> None:
    assert recorder.write_request_shard(beta_candidate, canonical, request_id="req-1").reason is None
    _accept(canonical, BETA_BODY)
    before = (canonical / _MAP).read_bytes()

    def denied(path: Path, payload: Any) -> None:
        raise PermissionError("map.json is held")

    monkeypatch.setattr(recorder, "_write_json", denied)
    merged = neighbours.merge_accepted_impact_shard(canonical, "req-1")
    assert merged["reason"].startswith("merge_failed:PermissionError")
    assert (canonical / _MAP).read_bytes() == before
    bad = neighbours.merge_accepted_impact_shard(canonical, "../escape")
    assert bad["reason"].startswith("merge_failed:RecorderError:request_id_invalid")


def test_reject_and_supersede_delete_the_request_shard(canonical: Path, beta_candidate: Path) -> None:
    shards = recorder.shard_directory(beta_candidate)
    recorded = {path.name: path.read_bytes() for path in shards.glob("*.json")}

    def write(request_id: str, task_id: str) -> None:
        shards.mkdir(parents=True, exist_ok=True)  # each harvest consumes them (NF-2026-02979)
        for name, data in recorded.items():
            (shards / name).write_bytes(data)
        result = recorder.write_request_shard(beta_candidate, canonical, request_id=request_id, task_id=task_id)
        assert result.reason is None

    write("req-1", "T-1")
    assert neighbours.discard_impact_shard(canonical, "req-1")["reason"] is None  # rejected
    assert not recorder.request_shard_directory(canonical, "req-1").exists()
    write("req-1", "T-1")
    write("req-2", "T-1")  # the same task's next candidate supersedes the first
    write("req-3", "T-2")
    assert not recorder.request_shard_directory(canonical, "req-1").exists()
    assert recorder.request_shard_directory(canonical, "req-2").is_dir()
    assert recorder.request_shard_directory(canonical, "req-3").is_dir()
    # The release cut's own worker shards sit beside the request directories, untouched.
    assert recorder.merge_shards(canonical).reason == "no_shards"


def test_a_blocked_candidate_leaves_no_shard(
    monkeypatch: pytest.MonkeyPatch, canonical: Path, beta_candidate: Path
) -> None:
    assert recorder.write_request_shard(beta_candidate, canonical, request_id="req-1").reason is None
    calls: list[str] = []

    def red(workspace: Any, authority: Any, route_metadata: Any) -> list[dict[str, Any]]:
        calls.append(authority["validation"][0])
        return [{"command": calls[-1], "returncode": 2, "timed_out": False}]

    evidence = _finalize(monkeypatch, canonical, beta_candidate, red, "tests/test_beta.py")
    assert evidence is not None and evidence["passed"] is False
    # NF-2026-02740: one plain attempt; no recorded run precedes it any more.
    assert [neighbours.IMPACT_RECORDER_ARG in command for command in calls] == [False]
    assert not recorder.request_shard_directory(canonical, "req-1").exists()


# --- a failed recorder never fails the recorded run or touches the map ---------------------


def test_a_recorder_that_breaks_the_recorded_run_is_retried_plain_and_records_nothing(
    canonical: Path, tmp_path: Path, full_map: bytes
) -> None:
    tree = _candidate(tmp_path / "candidate", BETA_BODY)
    # A directory where a stale worker shard would be: the controller's clear_shards cannot
    # unlink it, so the recorder crashes pytest_configure and the recorded run exits non-zero.
    (recorder.shard_directory(tree) / "gw9.json").mkdir(parents=True)
    calls: list[str] = []

    def run(workspace: Any, authority: Any, route_metadata: Any) -> list[dict[str, Any]]:
        calls.append(authority["validation"][0])
        return _real_run(workspace, authority, route_metadata)

    outcome = _record_in_tree(canonical, _at(tree), run, "tests/test_beta.py")
    assert [neighbours.IMPACT_RECORDER_ARG in command for command in calls] == [True, False]
    assert outcome["shard"]["reason"] == "not_recorded:recorded_run_not_green", outcome
    assert outcome["merge"] is None
    assert not recorder.shard_directory(canonical).exists()
    assert (canonical / _MAP).read_bytes() == full_map


def test_a_failed_harvest_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, canonical: Path, tmp_path: Path, full_map: bytes
) -> None:
    tree = _candidate(tmp_path / "candidate", BETA_BODY)

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(recorder, "write_request_shard", broken)
    outcome = _record_in_tree(canonical, _at(tree), _real_run, "tests/test_beta.py")
    assert outcome["shard"]["reason"].startswith("record_failed:OSError"), outcome
    assert outcome["merge"] is None
    assert not recorder.request_shard_directory(canonical, _SHARD).exists()
    assert (canonical / _MAP).read_bytes() == full_map


def test_only_the_recorded_runs_first_attempt_loads_the_recorder(tmp_path: Path) -> None:
    calls: list[str] = []

    def runner(workspace: Any, authority: Any, route_metadata: Any) -> list[dict[str, Any]]:
        calls.append(authority["validation"][0])
        return [{"command": calls[-1], "returncode": 0, "timed_out": False}]

    plain = neighbours.run_neighbour_tests(
        _selection("tests/test_beta.py"), _CARD, run=runner, workspace="w", route_metadata={}
    )
    recorded = _record_in_tree(
        tmp_path, "w", runner, "tests/test_beta.py",
    )
    assert neighbours.IMPACT_RECORDER_ARG not in calls[0] and neighbours.IMPACT_RECORDER_ARG in calls[1]
    assert neighbours.IMPACT_RECORDED_KEY not in plain
    # The green recorded run reached the harvest, which needs the run's tree.
    assert recorded["shard"]["reason"] == "no_candidate_tree" and recorded["merge"] is None
    assert calls[1].replace(f" {neighbours.IMPACT_RECORDER_ARG}", "") == calls[0]


def test_a_recorded_red_set_goes_straight_to_the_plain_node_rerun(tmp_path: Path) -> None:
    # NF-2026-02740: the serial node rerun never loads the recorder, so a red set it
    # re-decides is not first rerun in full without the recorder.
    node = "tests/test_beta.py::test_beta"
    red = {
        "returncode": 1, "timed_out": False, "stdout_tail": "",
        "pytest_failure_digest": {
            "failures": [{"test": node, "kind": "failed", "message": "x"}], "omitted": 0,
            "totals": "1 failed, 3 passed in 1.00s",
        },
    }
    answers = [red, {"returncode": 0, "timed_out": False}]
    calls: list[str] = []

    def runner(workspace: Any, authority: Any, route_metadata: Any) -> list[dict[str, Any]]:
        calls.append(authority["validation"][0])
        return [{"command": calls[-1], **answers.pop(0)}]

    outcome = _record_in_tree(
        tmp_path, "w", runner, "tests/test_beta.py",
    )
    assert [neighbours.IMPACT_RECORDER_ARG in command for command in calls] == [True, False]
    assert node in calls[1]
    assert outcome["shard"]["reason"] == "not_recorded:recorded_run_not_green", outcome
    assert outcome["merge"] is None


# --- release_cut's full recording stays the periodic full refresh -----------------------


def test_a_full_recording_still_overwrites_the_whole_map(canonical: Path, beta_candidate: Path) -> None:
    assert recorder.write_request_shard(beta_candidate, canonical, request_id="req-1").reason is None
    _accept(canonical, BETA_BODY)
    assert recorder.merge_request_shard(canonical, "req-1").reason is None
    assert tis.ROW_DIGESTS_KEY in _decoded((canonical / _MAP).read_bytes())[BETA]
    payload = _record(canonical, "0")
    rows = _decoded(payload)
    assert all(tis.ROW_DIGESTS_KEY not in row for row in rows.values())
    assert json.loads(payload)["digests"][CORE] == tis.content_digest((canonical / CORE).read_bytes())


def test_path_digests_refuses_a_path_outside_the_root(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "inside.txt").write_text("in", encoding="utf-8")
    secret = tmp_path / "secret.txt"
    secret.write_text("x", encoding="utf-8")
    digests = recorder._path_digests(root, ["inside.txt", "missing.txt"])
    assert set(digests) == {"inside.txt", "missing.txt"}
    for bad in ("../secret.txt", str(secret)):
        with pytest.raises(recorder.RecorderError, match="shard_path_outside_root"):
            recorder._path_digests(root, [bad])
