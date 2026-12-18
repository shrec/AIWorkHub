"""NF-2026-02815: the accept phase map names the post-promotion steps and its residual.

NF-2026-02425 timed the validation phases, which covered about a third of an
accept's wall clock. The rest -- the post-promotion block and the auto-commit --
is now timed phase by phase, and the map carries ``unattributed``: the total
accept seconds minus the seconds the named phases covered, never negative.
Every clock here is a fake one on the module's own ``time``, so the arithmetic
is exact and never flaky.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_commit
from aiworkhub import core
from aiworkhub import process_launcher
from aiworkhub import process_launcher_accept_review as accept_module
from aiworkhub import server
from aiworkhub import task_store

KEY = accept_module.ACCEPT_PHASE_SECONDS_KEY
UNATTRIBUTED = accept_module.ACCEPT_UNATTRIBUTED_KEY
CONTAINER = accept_module.ACCEPT_CONTAINER_PHASE
REQUEST_ID = "R-NF02815"
TASK_ID = "T-NF02815"
TOLERANCE = 0.05
OUTSIDE_SECONDS = 5.0
PHASE_SECONDS = 2.0
# The steps after promotion that ``accept_review`` now times, each in its own phase.
POST_PROMOTION_PHASES = (
    "accepted_outcome_receipt",
    "acceptance_evidence_record",
    "card_finalize",
    "allowed_writes_amendment",
    "finding_dispositions",
    "needfix_closure",
    "reviewer_finalization",
    "learning_commit_owed",
    "decision_evidence",
    "needfix_candidates",
    "decision_event",
    "neighbour_sweep",
    "test_impact_refresh",
    "workspace_cleanup",
    "retention_event",
)
COMMIT = {"state": "skipped", "reason": "auto_commit_disabled", "paths": ["src/x.py"]}


class _Clock:
    """A settable stand-in for the module's ``time``."""

    def __init__(self) -> None:
        self.now = 0.0

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(accept_module, "time", SimpleNamespace(monotonic=lambda: self.now))


class _Manager:
    """``default_manager()`` whose accept spends untimed seconds, then each phase's."""

    def __init__(self, clock: _Clock, phases: tuple[str, ...], reply: dict[str, Any]) -> None:
        self.clock = clock
        self.phases = phases
        self.reply = reply

    def accept_review(self, request_id: str, task_id: str, **_kwargs: Any) -> dict[str, Any]:
        self.clock.advance(OUTSIDE_SECONDS)
        for name in self.phases:
            with accept_module.accept_phase(name):
                self.clock.advance(PHASE_SECONDS)
        return dict(self.reply)


@pytest.fixture
def through_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clock = _Clock()
    clock.install(monkeypatch)

    def install(phases: tuple[str, ...], reply: dict[str, Any]) -> _Clock:
        monkeypatch.setattr(
            process_launcher, "default_manager", lambda: _Manager(clock, phases, reply)
        )
        monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
        monkeypatch.setattr(
            task_store, "get_task", lambda _root, task_id: {"task_id": task_id, "status": "done"}
        )
        monkeypatch.setattr(
            accept_commit, "snapshot_before_accept", lambda _root, auto_commit: object()
        )
        monkeypatch.setattr(
            accept_commit, "commit_promoted", lambda *_args, **_kwargs: dict(COMMIT)
        )
        return clock

    return install


def _named_seconds(phases: dict[str, float]) -> float:
    return sum(
        seconds for name, seconds in phases.items() if name not in (CONTAINER, UNATTRIBUTED)
    )


def test_a_successful_accept_reports_the_post_promotion_phases_and_a_residual(
    through_server,
) -> None:
    reply = {
        "ok": True, "request_id": REQUEST_ID, "task_id": TASK_ID, "promoted_paths": ["src/x.py"],
    }
    clock = through_server(POST_PROMOTION_PHASES, reply)

    receipt = server.aiworkhub_agent_accept_review(request_id=REQUEST_ID, task_id=TASK_ID)

    assert receipt["ok"] is True
    phases = receipt[KEY]
    assert set(POST_PROMOTION_PHASES) <= set(phases)
    assert UNATTRIBUTED in phases
    for seconds in phases.values():
        assert isinstance(seconds, float) and seconds >= 0.0
    assert phases[UNATTRIBUTED] == pytest.approx(OUTSIDE_SECONDS, abs=TOLERANCE)
    # named + unattributed is the measured total, the accept's whole fake-clock span.
    assert _named_seconds(phases) + phases[UNATTRIBUTED] == pytest.approx(
        clock.now, abs=TOLERANCE
    )
    assert _named_seconds(phases) == pytest.approx(
        PHASE_SECONDS * len(POST_PROMOTION_PHASES), abs=TOLERANCE
    )
    # Nothing but the phase map is new in the reply.
    assert receipt["promoted_paths"] == ["src/x.py"]
    assert receipt["commit"] == COMMIT


def test_a_refused_accept_reports_the_residual_of_what_it_reached(through_server) -> None:
    refusal = {
        "ok": False, "error": "revalidation_failed:x", "request_id": REQUEST_ID,
        "task_id": TASK_ID,
    }
    reached = POST_PROMOTION_PHASES[:3]
    clock = through_server(reached, refusal)

    reply = server.aiworkhub_agent_accept_review(request_id=REQUEST_ID, task_id=TASK_ID)

    phases = reply[KEY]
    assert set(phases) == {"snapshot_before_accept", CONTAINER, UNATTRIBUTED, *reached}
    assert phases[UNATTRIBUTED] == pytest.approx(OUTSIDE_SECONDS, abs=TOLERANCE)
    assert _named_seconds(phases) + phases[UNATTRIBUTED] == pytest.approx(
        clock.now, abs=TOLERANCE
    )
    assert {key: value for key, value in reply.items() if key != KEY} == refusal


def test_a_phase_nested_in_another_is_counted_once_in_the_residual(monkeypatch) -> None:
    clock = _Clock()
    clock.install(monkeypatch)

    with accept_module.accept_phases_recorded() as phases:
        started = accept_module.accept_total_started()
        with accept_module.accept_phase(CONTAINER):
            clock.advance(4.0)
            with accept_module.accept_phase("promotion_lock_wait"):
                clock.advance(2.0)
                with accept_module.accept_phase("snapshot_before_accept"):
                    clock.advance(1.0)
            clock.advance(1.0)
        recorded = accept_module.phases_with_unattributed(phases, started)

    # Phase seconds stay inclusive; the residual is total 8 - (2 + 1) exclusive named.
    assert recorded == {
        CONTAINER: 8.0, "promotion_lock_wait": 3.0, "snapshot_before_accept": 1.0,
        UNATTRIBUTED: 5.0,
    }
    # The recorder itself is untouched: the residual lives only in the copy.
    assert UNATTRIBUTED not in phases


def test_the_residual_is_never_negative(monkeypatch) -> None:
    clock = _Clock()
    clock.install(monkeypatch)

    with accept_module.accept_phases_recorded() as phases:
        with accept_module.accept_phase("promotion"):
            clock.advance(5.0)
        # A total measured from after the phase ran covers less than the named seconds.
        started = accept_module.accept_total_started()
        recorded = accept_module.phases_with_unattributed(phases, started)

    assert recorded[UNATTRIBUTED] == 0.0
    assert recorded["promotion"] == 5.0


def test_the_real_accept_body_times_every_post_promotion_phase() -> None:
    """Ties the phase names above to the ``with accept_phase(...)`` sites."""
    tree = ast.parse(Path(accept_module.__file__).read_text(encoding="utf-8"))
    body = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "accept_review"
    )
    timed = {
        call.args[0].value
        for call in ast.walk(body)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "accept_phase"
        and call.args
        and isinstance(call.args[0], ast.Constant)
    }
    assert set(POST_PROMOTION_PHASES) <= timed
