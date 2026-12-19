"""NF-2026-02621: accept reuses the finalizer's green neighbour record; drift is swept later.

No native git: ``worker_workspace._run`` answers the two git shapes partial reuse
issues from canned data (as in NF-2026-02582's tests), the accept tree is plain
files under ``tmp_path`` and the neighbour runner is a stand-in.
"""

from __future__ import annotations

import contextlib
import json
import statistics
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import post_accept_neighbour_sweep as sweep
from aiworkhub.worker_workspace import WorkspaceError

_ALPHA = "tests/test_alpha.py"
_BETA = "tests/test_beta.py"
_TESTS = (_ALPHA, _BETA)
_SELECTION = neighbours.NeighbourSelection(tests=_TESTS, reason="", limit=12)
_CARD = {"allowed_writes": [], "validation": ["python -m pytest tests/test_declared.py -q"]}
_GREEN = {"returncode": 0, "timed_out": False, "stdout_tail": "1 passed"}
_REQUEST = "req-1"
_TASK = "task-1"
_CANDIDATE = ("src/pkg/cand.py",)
_FIN = "a" * 40
_ACC = "b" * 40
# Canonical HEAD after the promotions, and a later HEAD a sweep did not run on.
_HEAD = "c" * 40
_LATER = "d" * 40
# Simulated wall time of one inline neighbour command on the drifted-HEAD fixture.
_RUN_SECONDS = 0.3

_FILES = {
    "pyproject.toml": "",
    "docs/readme.md": "docs\n",
    "src/pkg/__init__.py": "",
    "src/pkg/helper.py": "H = 1\n",
    "src/pkg/alpha.py": "from pkg import helper\n\nA = helper.H\n",
    "src/pkg/beta.py": "B = 1\n",
    "src/pkg/cand.py": "C = 1\n",
    _ALPHA: "from pkg import alpha\n\n\ndef test_a():\n    assert alpha.A\n",
    _BETA: "from pkg import beta\n\n\ndef test_b():\n    assert beta.B\n",
}


@pytest.fixture()
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    for relative, text in _FILES.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return root


@pytest.fixture()
def hub(tmp_path: Path) -> Path:
    root = tmp_path / "hub"
    root.mkdir()
    return root


class _Git:
    """``worker_workspace._run``: HEAD moved from ``_FIN`` to ``_ACC`` touching ``diff``."""

    def __init__(self) -> None:
        self.diff: list[tuple[str, str]] = [("M", "src/pkg/helper.py")]

    def __call__(self, argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        argv = list(argv)
        if argv[:4] == ["git", "rev-parse", "--verify", "--quiet"] and len(argv) == 5:
            oid = argv[4].removesuffix("^{commit}")
            known = oid in {_FIN, _ACC}
            return SimpleNamespace(returncode=0 if known else 1, stdout=oid + "\n", stderr="")
        if argv[:5] == ["git", "diff", "--name-status", "-z", "--no-renames"] and len(argv) == 7:
            out = "".join(f"{status}\x00{path}\x00" for status, path in self.diff)
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        raise AssertionError(f"unexpected git argv: {argv}")


@pytest.fixture(autouse=True)
def _no_host_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stand-in runner needs no host slot; holding one would stall parallel workers."""

    @contextlib.contextmanager
    def hold(*_args: Any, **_kwargs: Any) -> Iterator[None]:
        yield None

    monkeypatch.setattr(neighbours.host_heavy_slots, "hold", hold)


@pytest.fixture(autouse=True)
def _canonical_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hub is no git repository; its canonical HEAD reads as ``_HEAD``."""
    monkeypatch.setattr(sweep, "_head_oid", lambda _repo: _HEAD)


@pytest.fixture()
def git(monkeypatch: pytest.MonkeyPatch) -> _Git:
    fake = _Git()
    monkeypatch.setattr(neighbours._workspace, "_run", fake)
    return fake


def _reuse(tree: Path, *, passed: Any = True, request_id: str = _REQUEST) -> dict[str, Any]:
    """A finalizer receipt whose candidate digests are taken from ``tree`` as it is now."""
    record = {
        "selected": list(_TESTS), "command": "c", "passed": passed,
        neighbours.CANDIDATE_DIGESTS_KEY: neighbours.candidate_digests(tree, _CANDIDATE),
    }
    return {
        "full_validation_snapshot": {
            "request_id": request_id,
            "snapshot_base_oid": _FIN,
            "combined_tree": {"canonical_delta_paths": []},
            "tree_identity_sha256": "id-1",
            "neighbour_tests": record,
        },
        "validations": [{"command": "x", "returncode": 0, "timed_out": False}],
    }


class _Runner:
    def __init__(self, seconds: float = 0.0) -> None:
        self.seconds = seconds
        self.commands: list[str] = []

    def __call__(self, _ws: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
        [command] = authority["validation"]
        self.commands.append(command)
        if self.seconds:
            time.sleep(self.seconds)
        return [{"command": command, **_GREEN}]


def _workspace(tree: Path) -> SimpleNamespace:
    return SimpleNamespace(repo=tree, path=tree, base_oid=_ACC)


def _today_inline(tree: Path, reuse: Any, runner: _Runner) -> dict[str, Any]:
    """Today's accept neighbour stage: exact reuse, else the (partial) inline run."""
    return neighbours.reused_finalization_neighbours(reuse, None, _SELECTION) or (
        neighbours.run_neighbour_tests(
            _SELECTION, _CARD, run=runner, workspace=_workspace(tree), route_metadata={},
            finalization_reuse=reuse, combined_tree={"canonical_delta_paths": []},
            request_id=_REQUEST, candidate_paths=_CANDIDATE,
        )
    )


def _stage(
    tree: Path, hub: Path, reuse: Any, runner: _Runner, *, tier: str = "medium",
    phases: dict[str, float] | None = None,
) -> dict[str, Any]:
    return sweep.accept_neighbour_stage(
        _SELECTION, reuse, None,
        inline=lambda: _today_inline(tree, reuse, runner),
        combined_tree={"canonical_delta_paths": []}, workspace=_workspace(tree),
        request_id=_REQUEST, task_id=_TASK, candidate_paths=_CANDIDATE,
        risk_tier=tier, repo=hub, phases=phases,
    )


def _queue(hub: Path) -> list[dict[str, Any]]:
    return sweep.queued_entries(hub)


# --- accept: reuse the green record, queue the drift remainder -----------------------


def test_green_record_across_moved_head_is_reused_and_remainder_queued(
    tree: Path, hub: Path, git: _Git
) -> None:
    runner = _Runner()
    phases: dict[str, float] = {}
    evidence = _stage(tree, hub, _reuse(tree), runner, phases=phases)
    assert runner.commands == []  # nothing ran inline
    assert evidence[sweep.PATH_KEY] == sweep.PATH_DEFERRED
    assert evidence[sweep.QUEUED_COUNT_KEY] == 1
    assert evidence[sweep.QUEUED_TESTS_KEY] == [_ALPHA]
    assert evidence["passed"] is True and evidence["reused_tests"] == [_BETA]
    assert set(phases) == {sweep.PHASE_PREFIX + sweep.PATH_DEFERRED}
    [entry] = _queue(hub)
    assert entry["request_id"] == _REQUEST and entry["task_id"] == _TASK
    assert entry["tests"] == [_ALPHA] and entry["changed_paths"] == list(_CANDIDATE)
    assert entry["canonical_head"] == _ACC and entry["promoted"] is False


def test_unnarrowable_drift_queues_the_whole_selection(
    tree: Path, hub: Path, git: _Git
) -> None:
    git.diff = [("M", "docs/readme.md")]  # not import-mapped: the plan declines
    runner = _Runner()
    evidence = _stage(tree, hub, _reuse(tree), runner)
    assert runner.commands == []
    assert evidence[sweep.PATH_KEY] == sweep.PATH_DEFERRED
    assert evidence[neighbours.PARTIAL_REUSE_DECLINED_KEY].startswith("unmapped_path")
    [entry] = _queue(hub)
    assert entry["tests"] == list(_TESTS)


def test_requeue_of_the_same_request_rewrites_one_entry(
    tree: Path, hub: Path, git: _Git
) -> None:
    _stage(tree, hub, _reuse(tree), _Runner())
    _stage(tree, hub, _reuse(tree), _Runner())  # the re-validation under the lock
    assert len(_queue(hub)) == 1


def _no_record(tree: Path, hub: Path) -> Any:
    return None


def _red_record(tree: Path, hub: Path) -> Any:
    return _reuse(tree, passed=False)


def _unparsed_record(tree: Path, hub: Path) -> Any:
    return _reuse(tree, passed="yes")


def _other_request(tree: Path, hub: Path) -> Any:
    return _reuse(tree, request_id="req-other")


def _changed_candidate(tree: Path, hub: Path) -> Any:
    reuse = _reuse(tree)
    (tree / _CANDIDATE[0]).write_text("C = 2\n", encoding="utf-8")
    return reuse


def _queue_unwritable(tree: Path, hub: Path) -> Any:
    blocker = hub / sweep.RUNTIME_RELATIVE
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("not a directory", encoding="utf-8")
    return _reuse(tree)


def _unreadable_unproven(tree: Path, hub: Path) -> Any:
    reuse = _reuse(tree)
    reuse["full_validation_snapshot"]["neighbour_tests"]["unexecuted"] = "not-a-list"
    return reuse


@pytest.mark.parametrize("tier", ["high", "critical"])
def test_high_and_critical_tiers_reuse_the_green_record(
    tree: Path, hub: Path, git: _Git, tier: str
) -> None:
    # NF-2026-02734: every known risk tier reuses a green record of these candidate bytes.
    runner = _Runner()
    evidence = _stage(tree, hub, _reuse(tree), runner, tier=tier)
    assert runner.commands == []
    assert evidence[sweep.PATH_KEY] == sweep.PATH_DEFERRED
    [entry] = _queue(hub)
    assert entry["tests"] == [_ALPHA]


@pytest.mark.parametrize(
    ("make", "tier", "cause"),
    [
        (_no_record, "low", "no_green_finalization_record"),
        (_red_record, "low", "no_green_finalization_record"),
        (_unparsed_record, "low", "no_green_finalization_record"),
        (_unreadable_unproven, "low", "finalization_record_unreadable:unexecuted"),
        (_other_request, "low", "finalization_record_of_another_request"),
        (_changed_candidate, "low", "candidate_delta_changed"),
        (_no_record, "high", "no_green_finalization_record"),
        (_changed_candidate, "critical", "candidate_delta_changed"),
        (lambda tree, hub: _reuse(tree), "", "risk_tier:unknown"),
        (_queue_unwritable, "low", "queue_write_failed"),
    ],
    ids=[
        "no_record", "red_record", "unparsed_record", "unreadable_unproven", "other_request",
        "digest_mismatch", "high_tier_no_record", "critical_tier_digest_mismatch",
        "unknown_tier", "queue_write_failure",
    ],
)
def test_fail_closed_runs_inline_exactly_as_today(
    tree: Path, hub: Path, git: _Git, make: Any, tier: str, cause: str
) -> None:
    reuse = make(tree, hub)
    runner = _Runner()
    today = _today_inline(tree, reuse, _Runner())
    evidence = _stage(tree, hub, reuse, runner, tier=tier)
    assert len(runner.commands) == 1  # the inline run happened
    assert evidence[sweep.PATH_KEY] == sweep.PATH_INLINE
    assert evidence[sweep.QUEUED_COUNT_KEY] == 0
    assert evidence[sweep.DEFERRAL_DECLINED_KEY].startswith(cause)
    extra = {sweep.PATH_KEY, sweep.QUEUED_COUNT_KEY, sweep.DEFERRAL_DECLINED_KEY}
    # NF-2026-02740: an unwritable runtime directory also fails the impact queue, by name.
    if make is _queue_unwritable:
        assert evidence[sweep.IMPACT_QUEUE_FAILED_KEY].startswith("impact_queue_write_failed:")
        extra.add(sweep.IMPACT_QUEUE_FAILED_KEY)
    # Today's evidence, unchanged, plus only the path/queued/declined stamps.
    assert set(evidence) - extra == set(today)
    for key in ("selected", "passed", "command", neighbours.PARTIAL_REUSE_DECLINED_KEY):
        assert evidence.get(key) == today.get(key)
    assert _queue(hub) == []


def test_exact_reuse_is_unchanged_and_queues_nothing(tree: Path, hub: Path) -> None:
    reuse = _reuse(tree)
    union = {**reuse, "reused_from": reuse.get("reused_from")}
    runner = _Runner()
    evidence = sweep.accept_neighbour_stage(
        _SELECTION, reuse, union, inline=lambda: pytest.fail("inline ran"),
        combined_tree={}, workspace=_workspace(tree), request_id=_REQUEST, task_id=_TASK,
        candidate_paths=_CANDIDATE, risk_tier="low", repo=hub,
    )
    assert runner.commands == []
    assert evidence[sweep.PATH_KEY] == sweep.PATH_EXACT
    assert evidence["reused_from"] == neighbours.FINALIZATION_REUSE_SOURCE
    assert _queue(hub) == []


# --- the sweep -----------------------------------------------------------------------


def _enqueue(hub: Path, request_id: str, tests: list[str], *, commit: str = _HEAD) -> None:
    """A queued entry as :func:`sweep.after_promotion` leaves it: promoted onto ``commit``."""
    sweep.enqueue(
        hub, request_id=request_id, task_id="t-" + request_id, canonical_head=_ACC,
        changed_paths=[f"src/{request_id}.py"], tests=tests, promoted_commit=commit,
    )


class _Execute:
    """The neighbour runner on a checkout of canonical HEAD (``_HEAD`` unless told)."""

    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self.result = {"passed": True, "sweep_head": _HEAD} if result is None else result
        self.error = error
        self.calls: list[tuple[str, ...]] = []
        self.during: Any = None

    def __call__(self, tests: tuple[str, ...]) -> Any:
        self.calls.append(tests)
        if self.during is not None:
            self.during()
        if self.error is not None:
            raise self.error
        return self.result


def test_one_sweep_runs_the_deduped_union_once_and_drains(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_b.py", "tests/test_a.py"])
    _enqueue(hub, "r2", ["tests/test_a.py", "tests/test_c.py"])
    _enqueue(hub, "r3", ["tests/test_c.py"])
    execute = _Execute()
    result = sweep.run_sweep(hub, execute=execute)
    assert execute.calls == [("tests/test_a.py", "tests/test_b.py", "tests/test_c.py")]
    assert result["ran"] is True and result["status"] == sweep.STATUS_GREEN
    assert result["entry_count"] == 3 and result["test_count"] == 3
    assert _queue(hub) == [] and sweep.hold_state(hub) is None
    assert sweep.run_sweep(hub, execute=execute) == {"ran": False, "reason": "queue_empty"}
    assert len(execute.calls) == 1


def test_sweep_is_single_flight_and_keeps_late_entries(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_a.py"])
    execute = _Execute()
    nested: list[dict[str, Any]] = []

    def during() -> None:
        _enqueue(hub, "late", ["tests/test_late.py"])
        nested.append(sweep.run_sweep(hub, execute=_Execute()))

    execute.during = during
    sweep.run_sweep(hub, execute=execute)
    assert nested == [{"ran": False, "reason": "already_running"}]
    assert [entry["request_id"] for entry in _queue(hub)] == ["late"]
    second = _Execute()
    sweep.run_sweep(hub, execute=second)
    assert second.calls == [("tests/test_late.py",)]


def test_foreign_lock_leaves_every_entry_queued(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enqueue(hub, "r1", ["tests/test_a.py"])
    lock = sweep.runtime_dir(hub) / "sweep.lock"
    lock.write_text(json.dumps({"pid": 1, "token": "other"}), encoding="utf-8")
    # pid 1 is dead on Windows: the owner must read as live for this half (NF-2026-02788).
    monkeypatch.setattr(sweep.platform_io, "process_is_alive", lambda _pid: True)
    execute = _Execute()
    assert sweep.run_sweep(hub, execute=execute) == {"ran": False, "reason": "already_running"}
    assert execute.calls == [] and len(_queue(hub)) == 1
    assert lock.read_text(encoding="utf-8")  # a foreign lock is never released by us
    # A lock older than the lease belongs to a sweep that cannot still be running.
    monkeypatch.setattr(sweep, "LOCK_LEASE_SECONDS", -1.0)
    assert sweep.run_sweep(hub, execute=execute)["ran"] is True
    assert not lock.exists()


def test_red_sweep_writes_needfix_evidence_and_holds_until_green(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_a.py"])
    _enqueue(hub, "r2", ["tests/test_b.py"])
    failure = WorkspaceError(
        neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps({"failed": ["tests/test_b.py::test_x"]})
    )
    result = sweep.run_sweep(hub, execute=_Execute(error=failure))
    assert result["status"] == sweep.STATUS_RED and result["hold"] is True
    record = json.loads((hub / result["evidence_path"]).read_text(encoding="utf-8"))
    needfix = record["needfix"]
    assert needfix["failing_tests"] == ["tests/test_b.py::test_x"]
    assert sorted(row["request_id"] for row in needfix["caused_by"]) == ["r1", "r2"]
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["held"] is True
    assert hold["failing_tests"] == ["tests/test_b.py::test_x"]
    # The failing tests are re-queued, still naming their candidates.
    [recheck] = _queue(hub)
    assert recheck["request_id"].startswith(sweep.RECHECK_REQUEST_ID)
    assert recheck["tests"] == ["tests/test_b.py::test_x"]
    assert sorted(row["request_id"] for row in recheck["caused_by"]) == ["r1", "r2"]
    green = sweep.run_sweep(hub, execute=_Execute())
    assert green["status"] == sweep.STATUS_GREEN and green["hold"] is False
    assert sweep.hold_state(hub) is None and _queue(hub) == []


def test_red_on_canonical_head_counts_as_red(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_a.py"])
    execute = _Execute({
        "passed": True, "sweep_head": _HEAD,
        "base_red": {"nodes": ["tests/test_a.py::test_y"]},
    })
    result = sweep.run_sweep(hub, execute=execute)
    assert result["status"] == sweep.STATUS_RED
    assert sweep.hold_state(hub)["failing_tests"] == ["tests/test_a.py::test_y"]


def test_unrunnable_sweep_holds_and_keeps_entries(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_a.py"])
    result = sweep.run_sweep(hub, execute=_Execute(error=RuntimeError("no checkout")))
    assert result["status"] == sweep.STATUS_UNRUNNABLE and result["hold"] is True
    assert [entry["request_id"] for entry in _queue(hub)] == ["r1"]
    unparsed = sweep.run_sweep(hub, execute=_Execute(result=["not", "a", "mapping"]))
    assert unparsed["status"] == sweep.STATUS_UNRUNNABLE


def test_unreadable_hold_is_held(hub: Path) -> None:
    path = sweep.hold_path(hub)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert sweep.hold_state(hub) == {"held": True, "reason": "hold_unparsed"}


def test_after_promotion_stamps_and_schedules_one_sweep(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sweep.after_promotion(hub, "r1", execute=_Execute(), start=pytest.fail) is None
    sweep.enqueue(  # as the accept writes it: before the promotion
        hub, request_id="r1", task_id="t", canonical_head=_ACC, changed_paths=(),
        tests=["tests/test_a.py"],
    )
    # Not yet promoted: a sweep neither runs nor drains it.
    execute = _Execute()
    assert sweep.run_sweep(hub, execute=execute)["reason"] == "nothing_promoted"
    assert execute.calls == [] and len(_queue(hub)) == 1
    monkeypatch.setattr(sweep, "_head_oid", lambda _repo: _HEAD)
    started: list[Any] = []
    reply = sweep.after_promotion(hub, "r1", execute=execute, start=started.append)
    assert reply == {"queued_entry_promoted": True, "sweep_scheduled": True}
    [entry] = _queue(hub)
    # NF-2026-02854: the stamp runs before the accept's commit, so HEAD is only its parent.
    assert entry["promoted"] is True and entry["promoted_commit"] is None
    assert entry["canonical_head_before"] == _HEAD and entry["accept_commit_state"] == "pending"
    [job] = started
    assert job()["status"] == sweep.STATUS_GREEN and execute.calls == [("tests/test_a.py",)]
    assert _queue(hub) == []


def test_entry_for_a_head_the_sweep_did_not_run_on_stays_queued(hub: Path) -> None:
    _enqueue(hub, "landed", ["tests/test_a.py"])
    _enqueue(hub, "later", ["tests/test_b.py"], commit=_LATER)
    result = sweep.run_sweep(
        hub, execute=_Execute(), contains=lambda _repo, commit, head: commit == head
    )
    assert result["status"] == sweep.STATUS_GREEN and result["drained_count"] == 1
    assert [entry["request_id"] for entry in _queue(hub)] == ["later"]


def test_commit_contains_asks_git_for_ancestry_and_refuses_non_oids(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        seen.append(list(argv))
        assert argv[:4] == ["git", "merge-base", "--is-ancestor", argv[3]]
        # ``_HEAD`` descends from ``_ACC``; nothing descends from ``_LATER`` here.
        return SimpleNamespace(returncode=0 if argv[3:] == [_ACC, _HEAD] else 1)

    monkeypatch.setattr(sweep._workspace, "_run", fake_run)
    assert sweep.commit_contains(hub, _ACC, _HEAD) is True
    assert sweep.commit_contains(hub, _LATER, _HEAD) is False
    assert seen == [
        ["git", "merge-base", "--is-ancestor", _ACC, _HEAD],
        ["git", "merge-base", "--is-ancestor", _LATER, _HEAD],
    ]
    # Equal ids need no git; a flag or ref name never reaches the argv.
    assert sweep.commit_contains(hub, _HEAD, _HEAD) is True
    assert sweep.commit_contains(hub, "--all", _HEAD) is False
    assert sweep.commit_contains(hub, _HEAD, "HEAD") is False
    assert len(seen) == 2

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("git missing")

    monkeypatch.setattr(sweep._workspace, "_run", broken)
    assert sweep.commit_contains(hub, _ACC, _HEAD) is False  # unprovable is not contained


def _red_failure() -> WorkspaceError:
    return WorkspaceError(
        neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps({"failed": ["tests/test_b.py::test_x"]})
    )


def test_recheck_enqueue_failure_keeps_entries_and_hold(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enqueue(hub, "r1", ["tests/test_b.py"])
    real_enqueue = sweep.enqueue

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(sweep, "enqueue", refuse)
    result = sweep.run_sweep(hub, execute=_Execute(error=_red_failure()))
    assert result["status"] == sweep.STATUS_UNRUNNABLE and result["hold"] is True
    assert [entry["request_id"] for entry in _queue(hub)] == ["r1"]  # nothing drained
    assert sweep.hold_state(hub)["held"] is True
    monkeypatch.setattr(sweep, "enqueue", real_enqueue)
    # A green sweep that re-ran the kept entry clears the hold.
    green = sweep.run_sweep(hub, execute=_Execute())
    assert green["status"] == sweep.STATUS_GREEN and green["hold"] is False
    assert sweep.hold_state(hub) is None and _queue(hub) == []


def test_hold_write_failure_drains_nothing(hub: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _enqueue(hub, "r1", ["tests/test_b.py"])
    monkeypatch.setattr(sweep, "_write_hold", lambda *_a, **_k: "PermissionError")
    result = sweep.run_sweep(hub, execute=_Execute(error=_red_failure()))
    assert result["status"] == sweep.STATUS_UNRUNNABLE and result["hold"] is False
    assert result["hold_write_failed"] == "PermissionError"
    assert [entry["request_id"] for entry in _queue(hub)] == ["r1"]


def test_green_without_recheck_coverage_keeps_the_hold(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_b.py"])
    sweep.run_sweep(hub, execute=_Execute(error=_red_failure()))
    [recheck] = _queue(hub)
    assert recheck["promoted_commit"] == _HEAD
    # A green sweep of an unrelated entry on a HEAD that does not contain the recheck.
    _enqueue(hub, "other", ["tests/test_c.py"], commit=_LATER)
    other = sweep.run_sweep(
        hub, execute=_Execute({"passed": True, "sweep_head": _LATER}),
        contains=lambda _repo, commit, head: commit == head,
    )
    assert other["status"] == sweep.STATUS_GREEN and other["hold"] is True
    assert sweep.hold_state(hub)["held"] is True
    assert [entry["request_id"] for entry in _queue(hub)] == [recheck["request_id"]]
    green = sweep.run_sweep(hub, execute=_Execute())
    assert green["hold"] is False and sweep.hold_state(hub) is None


def test_single_flight_is_per_repository(tmp_path: Path) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    _enqueue(first, "r1", ["tests/test_a.py"])
    _enqueue(second, "r2", ["tests/test_b.py"])
    nested: list[dict[str, Any]] = []
    execute = _Execute()
    execute.during = lambda: nested.append(sweep.run_sweep(second, execute=_Execute()))
    sweep.run_sweep(first, execute=execute)
    assert nested[0]["ran"] is True and nested[0]["status"] == sweep.STATUS_GREEN


def test_unrunnable_cause_never_carries_exception_text(hub: Path) -> None:
    _enqueue(hub, "r1", ["tests/test_a.py"])
    secret = RuntimeError("C:/repo/someone/private/checkout failed")
    result = sweep.run_sweep(hub, execute=_Execute(error=secret))
    text = (hub / result["evidence_path"]).read_text(encoding="utf-8")
    assert "someone" not in text and "private" not in text
    assert json.loads(text)["cause"] == "sweep_unrunnable:RuntimeError"


# --- the measured stage (AIWORKHUB_METRIC) ------------------------------------------


def _metric(value: float, direction: str | None) -> None:
    payload: dict[str, Any] = {
        "metric": "accept_neighbour_stage_seconds", "unit": "seconds", "value": round(value, 6),
    }
    if direction is not None:
        payload["direction"] = direction
    print("AIWORKHUB_METRIC: " + json.dumps(payload, sort_keys=True))


_REPEATS = 5


def _median_seconds(stage: Any) -> float:
    """One untimed warm-up pass, then the median of :data:`_REPEATS` timed passes."""
    stage()
    samples = []
    for _ in range(_REPEATS):
        started = time.perf_counter()
        stage()
        samples.append(time.perf_counter() - started)
    return statistics.median(samples)


def test_metric_accept_neighbour_stage_baseline(tree: Path, git: _Git) -> None:
    runner = _Runner(seconds=_RUN_SECONDS)
    results: list[dict[str, Any]] = []
    elapsed = _median_seconds(lambda: results.append(_today_inline(tree, _reuse(tree), runner)))
    # Today: every accept runs the drift remainder inline.
    assert len(runner.commands) == _REPEATS + 1
    assert all(evidence["passed"] is True for evidence in results)
    assert elapsed >= _RUN_SECONDS
    _metric(elapsed, "lower")


def test_metric_accept_neighbour_stage_delta(tree: Path, hub: Path, git: _Git) -> None:
    runner = _Runner(seconds=_RUN_SECONDS)
    results: list[dict[str, Any]] = []
    elapsed = _median_seconds(lambda: results.append(_stage(tree, hub, _reuse(tree), runner)))
    # No inline neighbour command: the drift remainder is queued for the sweep.
    assert runner.commands == []
    assert all(evidence[sweep.PATH_KEY] == sweep.PATH_DEFERRED for evidence in results)
    assert all(evidence[sweep.QUEUED_COUNT_KEY] == 1 for evidence in results)
    assert len(_queue(hub)) == 1
    _metric(elapsed, "lower")
