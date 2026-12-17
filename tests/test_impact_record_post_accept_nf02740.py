"""NF-2026-02740: the test-impact recorder runs in the post-accept sweep, not finalization.

Finalization ran every card's neighbours under the recorder on the critical path (and a
non-green recorded run was run again plain). Now finalization runs them plain; the accept
queues its neighbour selection, and after promotion the background sweep records the
promoted selections ONCE on canonical HEAD, harvests one shard and merges it, so the map
stays fresh per accept (NF-2026-02619) without delaying the card.

Stand-in recorders drive the queue; the real recorded run, harvest and merge are driven
in ``test_test_impact_refresh_nf02560`` and ``test_impact_shard_recording_nf02619``. The
last test measures the recorder's wall-time overhead on one real neighbour selection.
"""

from __future__ import annotations

import json
import statistics
import sys
import time
import warnings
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
from test_test_impact_refresh_nf02560 import (  # noqa: E402
    BETA_BODY,
    CORE,
    _CARD,
    _candidate,
    _real_run,
    _selection,
)

_HEAD = "c" * 40
_TESTS = ("tests/test_beta.py", "tests/test_alpha.py")
_GREEN = {"returncode": 0, "timed_out": False, "stdout_tail": "1 passed"}
_MERGED = {
    "shard": {"path": "s", "reason": None, "tests": 2},
    "merge": {"path": "m", "reason": None, "tests": 2},
}


@pytest.fixture(autouse=True)
def _no_host_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIWORKHUB_HOST_HEAVY_SLOT_HELD", "1")


@pytest.fixture()
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A canonical checkout without git: its HEAD reads as ``_HEAD``."""
    monkeypatch.setattr(sweep, "_head_oid", lambda _repo: _HEAD)
    root = tmp_path / "hub"
    root.mkdir()
    return root


class _Execute:
    """A sweep executor stand-in carrying a stand-in impact recorder."""

    def __init__(self, outcome: Any = None, error: BaseException | None = None) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.recorded: list[tuple[tuple[str, ...], str]] = []
        self.outcome = _MERGED if outcome is None else outcome
        self.error = error
        setattr(self, sweep.IMPACT_RECORDER_ATTR, self._record)

    def __call__(self, tests: tuple[str, ...]) -> dict[str, Any]:
        self.calls.append(tests)
        return {"passed": True}

    def _record(self, tests: tuple[str, ...], shard_id: str) -> Any:
        self.recorded.append((tests, shard_id))
        if self.error is not None:
            raise self.error
        return self.outcome


def _stage(hub: Path, workspace: Path, calls: list[str]) -> dict[str, Any]:
    """The accept's neighbour stage on its inline path (an unknown tier never defers)."""

    def inline() -> dict[str, Any]:
        calls.append("inline")
        return {"selected": list(_TESTS), "passed": True}

    return sweep.accept_neighbour_stage(
        neighbours.NeighbourSelection(tests=_TESTS, reason="", limit=12), None, None,
        inline=inline, combined_tree=None, workspace=SimpleNamespace(path=str(workspace)),
        request_id="req-1", task_id="T-1", candidate_paths=(), risk_tier="", repo=hub,
    )


def _impact_files(hub: Path) -> list[Path]:
    return sorted((sweep.runtime_dir(hub) / sweep.IMPACT_QUEUE_DIRECTORY).glob("*.json"))


# --- finalization: no recorder on the critical path -------------------------------------


def test_finalization_runs_its_neighbours_once_without_the_recorder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    tree = _candidate(tmp_path / "candidate", BETA_BODY)
    monkeypatch.setattr(
        neighbours, "select_neighbour_tests", lambda *a, **k: _selection("tests/test_beta.py")
    )
    monkeypatch.setattr(neighbours, "relay_missing_in_candidate", lambda root: "")
    calls: list[str] = []

    def runner(workspace: Any, authority: Any, route_metadata: Any) -> list[dict[str, Any]]:
        calls.append(authority["validation"][0])
        return [{"command": calls[-1], **_GREEN}]

    evidence = neighbours.run_finalization_neighbours(
        canonical, [CORE], _CARD, [], run=runner, workspace=SimpleNamespace(path=str(tree)),
        route_metadata={}, candidate_root=tree, request_id="req-1",
    )
    assert evidence is not None and evidence["passed"] is True
    assert len(calls) == 1 and neighbours.IMPACT_RECORDER_ARG not in calls[0]
    assert neighbours.IMPACT_RECORDED_KEY not in evidence
    assert evidence[neighbours.IMPACT_SHARD_KEY] == {
        "path": None, "reason": "not_recorded:post_accept_sweep", "tests": 0,
    }
    assert not recorder.request_shard_directory(canonical, "req-1").exists()


# --- accept queues the selection; the sweep records it after promotion --------------------


def test_the_accept_queues_its_selection_and_the_sweep_records_it_once_promoted(
    hub: Path, tmp_path: Path
) -> None:
    calls: list[str] = []
    evidence = _stage(hub, tmp_path, calls)
    assert calls == ["inline"] and evidence[sweep.PATH_KEY] == sweep.PATH_INLINE
    assert sweep.IMPACT_QUEUE_FAILED_KEY not in evidence
    assert sweep.queued_entries(hub) == []  # nothing joins the drift queue
    [entry_file] = _impact_files(hub)
    entry = json.loads(entry_file.read_text(encoding="utf-8"))
    assert entry["request_id"] == "req-1" and entry["task_id"] == "T-1"
    assert entry["tests"] == list(_TESTS) and entry["promoted"] is False

    # Not promoted yet: the sweep neither records nor drains it.
    execute = _Execute()
    early = sweep.run_sweep(hub, execute=execute)
    assert early["reason"] == "queue_empty" and execute.calls == []
    assert early[sweep.IMPACT_RESULT_KEY]["reason"] == "nothing_promoted"
    assert execute.recorded == [] and len(_impact_files(hub)) == 1

    started: list[Any] = []
    reply = sweep.after_promotion(hub, "req-1", execute=execute, start=started.append)
    assert reply == {"impact_entry_promoted": True, "sweep_scheduled": True}
    [job] = started
    result = job()
    assert execute.calls == []  # the drift verdict is untouched by recording
    [(tests, shard_id)] = execute.recorded
    assert tests == tuple(sorted(_TESTS))
    assert shard_id.startswith(sweep.IMPACT_SHARD_PREFIX)
    recorder.request_shard_directory(hub, shard_id)  # a valid request-shard name
    impact = result[sweep.IMPACT_RESULT_KEY]
    assert impact["recorded"] is True and impact["reason"] is None, impact
    assert impact["drained"] == ["req-1"] and impact["test_count"] == 2
    assert impact["merge"] == _MERGED["merge"]
    assert _impact_files(hub) == []
    last = json.loads((sweep.runtime_dir(hub) / "impact_last.json").read_text(encoding="utf-8"))
    assert last["recorded"] is True and last["shard_id"] == shard_id
    # Nothing queued any more: a later sweep reports no recording at all.
    assert sweep.IMPACT_RESULT_KEY not in sweep.run_sweep(hub, execute=_Execute())


def test_the_production_executor_carries_the_recorder(hub: Path) -> None:
    execute = sweep.neighbour_executor(hub, _CARD, lambda *_a: [], {})
    assert callable(getattr(execute, sweep.IMPACT_RECORDER_ATTR))


def test_the_promoted_union_is_recorded_in_one_run(hub: Path) -> None:
    queued = (("req-a", ["tests/test_a.py"]), ("req-b", ["tests/test_a.py", "tests/test_b.py"]))
    for request, tests in queued:
        assert sweep.queue_impact_recording(hub, request_id=request, task_id="", tests=tests) == ""
        assert sweep.after_promotion(hub, request, execute=_Execute(), start=lambda _job: None)
    execute = _Execute()
    impact = sweep.record_queued_impact(hub, getattr(execute, sweep.IMPACT_RECORDER_ATTR))
    assert impact is not None and impact["recorded"] is True
    assert [tests for tests, _shard in execute.recorded] == [("tests/test_a.py", "tests/test_b.py")]
    assert impact["drained"] == ["req-a", "req-b"] and impact["entry_count"] == 2


# --- the recording is advisory and bounded ------------------------------------------------


def test_without_a_recorder_promoted_entries_stay_and_a_failed_recording_drains_them(
    hub: Path,
) -> None:
    assert sweep.queue_impact_recording(hub, request_id="req-1", task_id="T", tests=_TESTS) == ""
    sweep.after_promotion(hub, "req-1", execute=_Execute(), start=lambda _job: None)
    kept = sweep.record_queued_impact(hub, None)
    assert kept is not None and kept["reason"] == "recorder_unavailable" and kept["kept_count"] == 1
    assert len(_impact_files(hub)) == 1

    broken = _Execute(error=RuntimeError("boom"))
    failed = sweep.record_queued_impact(hub, getattr(broken, sweep.IMPACT_RECORDER_ATTR))
    assert failed is not None and failed["recorded"] is False
    assert failed["reason"].startswith("record_failed:RuntimeError:boom"), failed
    assert failed["drained"] == ["req-1"] and _impact_files(hub) == []
    assert sweep.record_queued_impact(hub, None) is None


def test_a_not_green_recording_names_why_and_never_holds(hub: Path) -> None:
    assert sweep.queue_impact_recording(hub, request_id="req-1", task_id="", tests=_TESTS) == ""
    sweep.after_promotion(hub, "req-1", execute=_Execute(), start=lambda _job: None)
    not_green = {"path": None, "reason": "not_recorded:recorded_run_not_green", "tests": 0}
    red = {"shard": not_green, "merge": None}
    result = sweep.run_sweep(hub, execute=_Execute(outcome=red))
    impact = result[sweep.IMPACT_RESULT_KEY]
    assert impact["recorded"] is False
    assert impact["reason"] == "not_recorded:recorded_run_not_green"
    assert sweep.hold_state(hub) is None


def test_a_refused_accept_is_never_recorded_and_unreadable_entries_are_dropped(
    hub: Path,
) -> None:
    assert sweep.queue_impact_recording(hub, request_id="req-1", task_id="", tests=_TESTS) == ""
    [entry_file] = _impact_files(hub)
    entry = json.loads(entry_file.read_text(encoding="utf-8"))
    entry["queued_at"] = time.time() - sweep.UNPROMOTED_GRACE_SECONDS - 60
    entry_file.write_text(json.dumps(entry), encoding="utf-8")
    (entry_file.parent / "torn.json").write_text("{not json", encoding="utf-8")
    execute = _Execute()
    impact = sweep.record_queued_impact(hub, getattr(execute, sweep.IMPACT_RECORDER_ATTR))
    assert impact is not None and impact["reason"] == "nothing_promoted"
    assert impact["dropped_unpromoted"] == ["req-1"]
    assert impact["dropped_unreadable"] == ["torn.json"]
    assert execute.recorded == [] and _impact_files(hub) == []


def test_a_queue_write_failure_is_named_and_never_refuses_the_accept(tmp_path: Path) -> None:
    blocked = tmp_path / "hub-is-a-file"
    blocked.write_text("x", encoding="utf-8")
    calls: list[str] = []
    evidence = _stage(blocked, tmp_path, calls)
    assert evidence["passed"] is True and calls == ["inline"]
    assert evidence[sweep.IMPACT_QUEUE_FAILED_KEY].startswith("impact_queue_write_failed:")
    # Nothing to key or record is no failure.
    assert sweep.queue_impact_recording(blocked, request_id=None, task_id="", tests=_TESTS) == ""
    assert sweep.queue_impact_recording(blocked, request_id="req-1", task_id="", tests=()) == ""
    over = ["t%d" % index for index in range(sweep.MAX_ENTRY_TESTS + 1)]
    assert sweep.queue_impact_recording(tmp_path, request_id="req-1", task_id="", tests=over) == (
        f"impact_entry_over_limit:{len(over)}>{sweep.MAX_ENTRY_TESTS}"
    )


# --- the measurement behind the move -------------------------------------------------------


def test_recorder_overhead_on_one_neighbour_selection_is_measured(tmp_path: Path) -> None:
    """Recorded vs plain wall time of the same real neighbour command (no timing asserted).

    The numbers are reported as a warning so the receipt's tail carries them.
    """
    tree = _candidate(tmp_path / "measure", BETA_BODY)
    workspace = SimpleNamespace(path=str(tree))
    tests = tuple(sorted(_TESTS))

    def timed(record: bool) -> float:
        command = neighbours.neighbour_command(tests, tree=tree, record_impact=record)
        assert (neighbours.IMPACT_RECORDER_ARG in command) is record
        started = time.perf_counter()
        [row] = _real_run(workspace, {"validation": [command]}, {})
        elapsed = time.perf_counter() - started
        assert row["returncode"] == 0, row["stdout_tail"]
        return elapsed

    timed(False)  # warm-up: byte-compile and import caches
    plain: list[float] = []
    recorded: list[float] = []
    for _round in range(3):
        plain.append(timed(False))
        recorded.append(timed(True))
    base, with_recorder = statistics.median(plain), statistics.median(recorded)
    warnings.warn(
        "NF-2026-02740 recorder overhead on one neighbour selection "
        f"({len(tests)} test files): plain median {base:.3f}s {[round(t, 3) for t in plain]}, "
        f"recorded median {with_recorder:.3f}s {[round(t, 3) for t in recorded]}, "
        f"overhead {with_recorder - base:+.3f}s ({(with_recorder / base - 1) * 100:+.1f}%)",
        UserWarning,
        stacklevel=1,
    )
