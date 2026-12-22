"""NF-2026-02995: the auto-accept hold keeps only failures that are real on current HEAD.

Hosted, a sweep ending in GitCommandTimeout left the hold set, and a hold measured 46
commits behind canonical listed 135 failures of which 111 passed on canonical HEAD.
These tests drive :func:`sweep.run_sweep` / :func:`sweep.after_promotion` with scripted
executors (no git, no pytest subprocess):

* an infrastructure ending (git timeout or error, runner rows that only timed out) is
  ``inconclusive``: no hold written or kept, nothing drained, a retry scheduled with
  bounded backoff;
* the NF-2026-02805 isolated run on current HEAD decides the hold: nodes green there
  clear, only nodes still red hold, with their evidence and blame;
* a hold whose swept HEAD is behind canonical is re-swept instead of kept.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import post_accept_neighbour_sweep as sweep
from aiworkhub.worker_workspace import GitCommandTimeout, WorkspaceError

_OLD = "a" * 40
_NEW = "e" * 40
_A = "tests/test_a.py::test_one"
_B = "tests/test_b.py::test_two"
_FILES = ["tests/test_a.py", "tests/test_b.py"]


@pytest.fixture()
def hub(tmp_path: Path) -> Path:
    root = tmp_path / "hub"
    root.mkdir()
    return root


@pytest.fixture()
def head(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Canonical HEAD, movable by the test; ancestry is ``_OLD`` -> ``_NEW`` only."""
    current = {"oid": _NEW}
    monkeypatch.setattr(sweep, "_head_oid", lambda _repo: current["oid"])
    monkeypatch.setattr(
        sweep, "commit_contains",
        lambda _repo, ancestor, tip: ancestor == tip or (ancestor, tip) == (_OLD, _NEW),
    )
    return current


def _enqueue(hub: Path, request_id: str = "r1", commit: str = _NEW) -> None:
    sweep.enqueue(
        hub, request_id=request_id, task_id="t-" + request_id, canonical_head=commit,
        changed_paths=[f"src/{request_id}.py"], tests=_FILES, promoted_commit=commit,
    )


def _refusal(*nodes: str) -> WorkspaceError:
    detail = {"tests": [], "failed": list(nodes), "failed_count": len(nodes), "failed_omitted": 0}
    return WorkspaceError(neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps(detail))


def _git_timeout() -> GitCommandTimeout:
    return GitCommandTimeout(
        phase="post_accept_neighbour_sweep", argv=["git", "worktree", "add"],
        cwd=Path("C:/private/someone/checkout"), timeout=60.0, pid=4242, tree_terminated=True,
    )


def _timed_out_rows() -> WorkspaceError:
    error = WorkspaceError("neighbour validation timed out")
    error.results = [{  # type: ignore[attr-defined]
        "command": "python -m pytest tests/test_a.py", "returncode": None, "timed_out": True,
        "stdout_tail": "collected 3 items", "stderr_tail": "",
    }]
    return error


def _green(oid: str = _NEW) -> dict[str, Any]:
    return {"passed": True, "sweep_head": oid}


class _Scripted:
    """Answers each call from ``outcomes``; its serial variant shares the script."""

    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, ...]] = []

        def serial_variant(tests: tuple[str, ...]) -> Any:
            return self(tests)

        setattr(serial_variant, sweep.SERIAL_STATE_ATTR, {"serial": True, "reason": ""})
        setattr(self, sweep.SERIAL_VARIANT_ATTR, serial_variant)

    def __call__(self, tests: tuple[str, ...]) -> Any:
        self.calls.append(tests)
        if not self.outcomes:
            pytest.fail(f"unexpected extra run of {tests}")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _record(hub: Path, result: dict[str, Any]) -> dict[str, Any]:
    return json.loads((hub / result["evidence_path"]).read_text(encoding="utf-8"))


def _queue_ids(hub: Path) -> list[str]:
    return [entry["request_id"] for entry in sweep.queued_entries(hub)]


# --- (1) an infrastructure ending is inconclusive and retried -------------------------


def test_a_git_timeout_is_inconclusive_holds_nothing_and_schedules_a_retry(
    hub: Path, head: dict[str, str]
) -> None:
    _enqueue(hub)
    execute = _Scripted(_git_timeout(), _git_timeout())
    scheduled: list[tuple[float, Any]] = []

    def schedule(delay: float, job: Any) -> None:
        scheduled.append((delay, job))

    result = sweep.run_sweep(hub, execute=execute, schedule_retry=schedule)
    assert result["status"] == sweep.STATUS_INCONCLUSIVE
    assert result["cause"] == f"{sweep.CAUSE_INFRASTRUCTURE}:GitCommandTimeout"
    # Never rerun, never held, never drained.
    assert result["attempt_count"] == 1 and len(execute.calls) == 1
    assert result["hold"] is False and sweep.hold_state(hub) is None
    assert _queue_ids(hub) == ["r1"]
    retry = result[sweep.RETRY_RESULT_KEY]
    assert retry["scheduled"] is True and retry["reason"] is None
    assert retry["attempt"] == 1 and retry["delay_seconds"] == sweep.RETRY_BASE_SECONDS
    [(delay, job)] = scheduled
    assert delay == sweep.RETRY_BASE_SECONDS
    text = (hub / result["evidence_path"]).read_text(encoding="utf-8")
    record = json.loads(text)
    assert record["status"] == sweep.STATUS_INCONCLUSIVE and "needfix" not in record
    assert record["attempts"][0][sweep.INFRASTRUCTURE_KEY] == "GitCommandTimeout"
    assert "someone" not in text  # the exception text names the host's cwd
    # The scheduled retry is the same sweep; a second timeout doubles the backoff.
    again = job()
    assert again["status"] == sweep.STATUS_INCONCLUSIVE
    assert again[sweep.RETRY_RESULT_KEY]["attempt"] == 2
    assert scheduled[1][0] == 2 * sweep.RETRY_BASE_SECONDS
    # A conclusive sweep drains and resets the retry budget.
    green = sweep.run_sweep(hub, execute=_Scripted(_green()), schedule_retry=schedule)
    assert green["status"] == sweep.STATUS_GREEN and _queue_ids(hub) == []
    assert not (sweep.runtime_dir(hub) / sweep.RETRY_STATE_FILE).exists()
    assert len(scheduled) == 2


def test_the_retry_backoff_and_count_are_bounded(
    hub: Path, head: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sweep, "MAX_INCONCLUSIVE_RETRIES", 3)
    monkeypatch.setattr(sweep, "RETRY_MAX_SECONDS", 2.5 * sweep.RETRY_BASE_SECONDS)
    _enqueue(hub)
    delays: list[float] = []
    for _ in range(4):
        result = sweep.run_sweep(
            hub, execute=_Scripted(_git_timeout()),
            schedule_retry=lambda delay, _job: delays.append(delay),
        )
        assert result["status"] == sweep.STATUS_INCONCLUSIVE and result["hold"] is False
    base = sweep.RETRY_BASE_SECONDS
    assert delays == [base, 2 * base, 2.5 * base]
    retry = result[sweep.RETRY_RESULT_KEY]
    assert retry["scheduled"] is False and retry["reason"] == "retry_budget_exhausted"
    assert sweep.hold_state(hub) is None and _queue_ids(hub) == ["r1"]


def test_without_a_scheduler_the_retry_is_recorded_not_started(
    hub: Path, head: dict[str, str]
) -> None:
    _enqueue(hub)
    result = sweep.run_sweep(hub, execute=_Scripted(_git_timeout()))
    retry = result[sweep.RETRY_RESULT_KEY]
    assert retry["scheduled"] is False and retry["reason"] == "no_retry_scheduler"
    state = json.loads((sweep.runtime_dir(hub) / sweep.RETRY_STATE_FILE).read_text("utf-8"))
    assert state["attempt"] == 1 and state["due_at"] > 0


def test_a_git_error_on_the_rerun_of_a_named_red_is_inconclusive(
    hub: Path, head: dict[str, str]
) -> None:
    _enqueue(hub)
    git_error = subprocess.CalledProcessError(128, ["git", "checkout", "--detach"])
    result = sweep.run_sweep(hub, execute=_Scripted(_refusal(_A), git_error))
    assert result["status"] == sweep.STATUS_INCONCLUSIVE and result["attempt_count"] == 2
    assert result["cause"] == f"{sweep.CAUSE_INFRASTRUCTURE}:CalledProcessError"
    assert result["hold"] is False and sweep.hold_state(hub) is None
    assert _queue_ids(hub) == ["r1"]


def test_runner_rows_that_only_timed_out_are_inconclusive(
    hub: Path, head: dict[str, str]
) -> None:
    sweep.enqueue(
        hub, request_id="r1", task_id="t", canonical_head=_NEW, changed_paths=(),
        tests=["tests/test_a.py"], promoted_commit=_NEW,
    )
    result = sweep.run_sweep(hub, execute=_Scripted(_timed_out_rows(), _timed_out_rows()))
    assert result["status"] == sweep.STATUS_INCONCLUSIVE
    assert result["cause"] == f"{sweep.CAUSE_INFRASTRUCTURE}:runner_timed_out"
    assert result["hold"] is False and sweep.hold_state(hub) is None
    attempts = _record(hub, result)["attempts"]
    assert [row["status"] for row in attempts] == [sweep.STATUS_RED, sweep.STATUS_RED]
    assert _queue_ids(hub) == ["r1"]


def test_an_inconclusive_sweep_never_keeps_an_infrastructure_hold(
    hub: Path, head: dict[str, str]
) -> None:
    _enqueue(hub)
    # The hosted shape before this fix: a git timeout ended unrunnable and held.
    legacy = {
        "schema_id": sweep.HOLD_SCHEMA_ID, "held": True, "status": sweep.STATUS_UNRUNNABLE,
        "cause": "sweep_unrunnable:GitCommandTimeout", "failing_tests": [],
        "clear_requires": ["r1"], "sweep_head": _NEW,
    }
    sweep.hold_path(hub).write_text(json.dumps(legacy), encoding="utf-8")
    result = sweep.run_sweep(hub, execute=_Scripted(_git_timeout()))
    assert result["status"] == sweep.STATUS_INCONCLUSIVE
    assert result["hold"] is False and sweep.hold_state(hub) is None


def test_an_inconclusive_sweep_keeps_a_red_hold_it_did_not_write(
    hub: Path, head: dict[str, str]
) -> None:
    _enqueue(hub)
    red = {
        "schema_id": sweep.HOLD_SCHEMA_ID, "held": True, "status": sweep.STATUS_RED,
        "cause": "neighbour_tests_failed", "failing_tests": [_A],
        "clear_requires": ["r1"], "sweep_head": _NEW,
    }
    sweep.hold_path(hub).write_text(json.dumps(red), encoding="utf-8")
    result = sweep.run_sweep(hub, execute=_Scripted(_git_timeout()))
    assert result["status"] == sweep.STATUS_INCONCLUSIVE and result["hold"] is True
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["failing_tests"] == [_A]
    assert hold["clear_requires"] == ["r1"]  # never extended by the inconclusive sweep


# --- (2) the isolated rerun on current HEAD decides the hold -------------------------


def test_failures_that_pass_alone_on_current_head_clear_the_hold(
    hub: Path, head: dict[str, str]
) -> None:
    _enqueue(hub)
    first = sweep.run_sweep(
        hub, execute=_Scripted(_refusal(_A, _B), _refusal(_A, _B), _refusal(_A, _B))
    )
    assert first["status"] == sweep.STATUS_RED and sweep.hold_state(hub) is not None
    # The re-check: red in the union and on the rerun, green alone on current HEAD.
    execute = _Scripted(_refusal(_A, _B), _refusal(_A, _B), _green())
    result = sweep.run_sweep(hub, execute=execute)
    assert execute.calls[-1] == (_A, _B)
    assert result["status"] == sweep.STATUS_GREEN and result["hold"] is False
    assert sweep.hold_state(hub) is None and _queue_ids(hub) == []


def test_a_red_that_passes_alone_never_writes_a_hold(hub: Path, head: dict[str, str]) -> None:
    _enqueue(hub)
    result = sweep.run_sweep(
        hub, execute=_Scripted(_refusal(_A, _B), _refusal(_A, _B), _green())
    )
    assert result["status"] == sweep.STATUS_GREEN and result["hold"] is False
    assert sweep.hold_state(hub) is None


def test_a_capped_refusal_whose_names_reach_its_count_still_gets_the_truth_check(
    hub: Path, head: dict[str, str]
) -> None:
    def capped() -> WorkspaceError:
        # The refusal lists one of two failures; pytest's lastfailed names both.
        detail = {"tests": [], "failed": [_A], "failed_count": 2, "failed_omitted": 1}
        error = WorkspaceError(neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps(detail))
        setattr(error, sweep.LASTFAILED_ATTR, [_A, _B])
        return error

    _enqueue(hub)
    execute = _Scripted(capped(), capped(), _refusal(_B))
    result = sweep.run_sweep(hub, execute=execute)
    assert execute.calls == [tuple(_FILES), (_A, _B), (_A, _B)]
    assert result["status"] == sweep.STATUS_RED and result["attempt_count"] == 3
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["failing_tests"] == [_B]


def test_an_item_still_red_on_current_head_keeps_the_hold_with_its_evidence(
    hub: Path, head: dict[str, str]
) -> None:
    _enqueue(hub)
    execute = _Scripted(_refusal(_A, _B), _refusal(_A, _B), _refusal(_B))
    result = sweep.run_sweep(hub, execute=execute)
    assert result["status"] == sweep.STATUS_RED and result["hold"] is True
    assert result["failed_count"] == 1 and result["cleared_count"] == 1
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["failing_tests"] == [_B]
    assert hold["sweep_head"] == _NEW and hold["caused_by_request_ids"] == ["r1"]
    assert hold["evidence_path"] == result["evidence_path"]
    assert _B in hold["reason"] and result["evidence_path"] in hold["reason"]
    record = _record(hub, result)
    assert record["needfix"]["failing_tests"] == [_B]
    assert [row["request_id"] for row in record["needfix"]["caused_by"]] == ["r1"]
    assert record[sweep.CLEARED_ON_ISOLATED_RERUN_KEY] == [_A]
    [recheck] = sweep.queued_entries(hub)
    assert recheck["tests"] == [_B]


# --- (3) a hold behind canonical is re-swept, not kept -------------------------------


def _stale_red_hold(hub: Path, head: dict[str, str]) -> dict[str, Any]:
    """A red hold measured on ``_OLD`` whose queue entries are gone; HEAD then moves on."""
    head["oid"] = _OLD
    _enqueue(hub, commit=_OLD)
    sweep.run_sweep(hub, execute=_Scripted(_refusal(_A), _refusal(_A), _refusal(_A)))
    for path in (sweep.runtime_dir(hub) / "queue").glob("*.json"):
        path.unlink()
    head["oid"] = _NEW
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["sweep_head"] == _OLD and hold["failing_tests"] == [_A]
    return hold


def test_a_stale_hold_queues_a_resweep_and_is_gone_after_it(
    hub: Path, head: dict[str, str]
) -> None:
    _stale_red_hold(hub, head)
    started: list[Any] = []
    execute = _Scripted(_green())
    # Nothing is queued, yet the next promotion still schedules the re-sweep.
    reply = sweep.after_promotion(hub, "r-manual", execute=execute, start=started.append)
    assert reply == {sweep.STALE_HOLD_SCHEDULED_KEY: True, "sweep_scheduled": True}
    [job] = started
    result = job()
    resweep = result[sweep.STALE_HOLD_KEY]
    assert resweep["queued"] is True and resweep["hold_sweep_head"] == _OLD
    assert resweep["sweep_head"] == _NEW
    assert resweep["request_id"].startswith(sweep.RESWEEP_REQUEST_ID)
    assert execute.calls == [(_A,)]
    assert result["status"] == sweep.STATUS_GREEN and result["hold"] is False
    assert sweep.hold_state(hub) is None and _queue_ids(hub) == []


def test_a_stale_hold_still_red_is_replaced_by_one_on_current_head(
    hub: Path, head: dict[str, str]
) -> None:
    _stale_red_hold(hub, head)
    result = sweep.run_sweep(
        hub, execute=_Scripted(_refusal(_A), _refusal(_A), _refusal(_A))
    )
    assert result[sweep.STALE_HOLD_KEY]["queued"] is True
    assert result["status"] == sweep.STATUS_RED and result["hold"] is True
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["sweep_head"] == _NEW and hold["failing_tests"] == [_A]
    # The re-sweep entry drained; only the new re-check (on current HEAD) stays queued.
    [recheck] = sweep.queued_entries(hub)
    assert recheck["promoted_commit"] == _NEW and recheck["tests"] == [_A]


def test_a_legacy_hold_without_its_head_reads_it_from_its_evidence(
    hub: Path, head: dict[str, str]
) -> None:
    _stale_red_hold(hub, head)
    data = json.loads(sweep.hold_path(hub).read_text(encoding="utf-8"))
    del data["sweep_head"]
    sweep.hold_path(hub).write_text(json.dumps(data), encoding="utf-8")
    result = sweep.run_sweep(hub, execute=_Scripted(_green()))
    assert result[sweep.STALE_HOLD_KEY]["hold_sweep_head"] == _OLD
    assert result["status"] == sweep.STATUS_GREEN and sweep.hold_state(hub) is None


def test_a_hold_whose_ancestry_is_unproven_is_kept(
    hub: Path, head: dict[str, str]
) -> None:
    _stale_red_hold(hub, head)
    result = sweep.run_sweep(
        hub, execute=_Scripted(), contains=lambda _repo, _ancestor, _tip: False
    )
    assert result["ran"] is False and result["reason"] == "queue_empty"
    assert result[sweep.STALE_HOLD_KEY]["reason"] == "ancestry_unproven"
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["failing_tests"] == [_A]


def test_a_current_hold_schedules_nothing_on_promotion(
    hub: Path, head: dict[str, str]
) -> None:
    _enqueue(hub)
    sweep.run_sweep(hub, execute=_Scripted(_refusal(_A), _refusal(_A), _refusal(_A)))
    for path in (sweep.runtime_dir(hub) / "queue").glob("*.json"):
        path.unlink()
    assert sweep.after_promotion(hub, "r2", execute=_Scripted(), start=pytest.fail) is None
