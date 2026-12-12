"""NF-2026-02604: a PROCESSING card says which finalizer sub-stage it is in.

Measured 2026-12-10/11: six cards finalized at once, three silently queued for
one of the three neighbour host slots, and every surface read "validating N
command(s)" (or, on the dashboard, nothing at all). The finalizer heartbeat now
carries an optional ``stage`` -- neighbours_waiting_slot |
neighbours_running | base_red_rerun -- with ``stage_total``,
``slot_wait_seconds`` and ``slots_held`` as SEPARATE fields. ``phase`` keeps its
two values, so the hung/stall judgment keyed on it is unchanged.
"""

from __future__ import annotations

import math
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    accept_neighbour_tests as ant,
    core,
    finalize_retry_dispatch as frd,
    host_heavy_slots,
    process_launcher,
)
from aiworkhub.worker_workspace import MAX_VALIDATION_SECONDS  # noqa: E402

WAITING = frd.FINALIZER_STAGE_NEIGHBOURS_WAITING_SLOT
RUNNING = frd.FINALIZER_STAGE_NEIGHBOURS_RUNNING
BASE_RED = frd.FINALIZER_STAGE_BASE_RED_RERUN
BASE = {"phase": "validating", "total": 3, "elapsed_seconds": 540.0}


def test_the_stage_vocabulary_is_one_fixed_set_owned_once():
    assert frd.FINALIZER_STAGES == frozenset(
        {"neighbours_waiting_slot", "neighbours_running", "base_red_rerun"}
    )
    # A stage is never a phase: the judgment keys on phase only.
    assert process_launcher.FINALIZER_VALIDATING_PHASE not in frd.FINALIZER_STAGES
    assert frd.FINALIZER_MATERIALIZING_PHASE not in frd.FINALIZER_STAGES


# --- the bounded read and its rendering ---


@pytest.mark.parametrize(
    "extra, expected",
    [
        (
            {"stage": WAITING, "stage_total": 3, "slots_held": 3, "slot_wait_seconds": 540.0},
            "validating 3 command(s), 540.0s · neighbours waiting for host slot (3/3 held) 9m",
        ),
        (
            {"stage": WAITING, "slot_wait_seconds": 12.4},
            "validating 3 command(s), 540.0s · neighbours waiting for host slot 12s",
        ),
        (
            {"stage": RUNNING, "stage_total": 140, "slot_wait_seconds": 0.0},
            "validating 3 command(s), 540.0s · neighbours running 140 tests",
        ),
        (
            {"stage": RUNNING, "stage_total": 140, "slot_wait_seconds": 360.0},
            "validating 3 command(s), 540.0s · neighbours running 140 tests (waited 6m for host slot)",
        ),
        (
            {"stage": BASE_RED, "stage_total": 2},
            "validating 3 command(s), 540.0s · base-red rerun of 2 tests",
        ),
        # An unknown stage is dropped, never echoed; the rest renders as today.
        ({"stage": "evil\nstage", "stage_total": 3}, "validating 3 command(s), 540.0s"),
        ({"stage": "validating"}, "validating 3 command(s), 540.0s"),
        ({"stage": 7}, "validating 3 command(s), 540.0s"),
        ({"stage_total": 3, "slots_held": 3, "slot_wait_seconds": 9.0}, "validating 3 command(s), 540.0s"),
        ({}, "validating 3 command(s), 540.0s"),
    ],
)
def test_format_renders_the_stage_and_an_unstaged_record_exactly_as_before(extra, expected):
    assert process_launcher.format_finalization_progress({**BASE, **extra}) == expected


@pytest.mark.parametrize(
    "field, bad",
    [
        ("stage_total", True),
        ("stage_total", -1),
        ("stage_total", 3.0),
        ("stage_total", "3"),
        ("stage_total", process_launcher.FINALIZER_PROGRESS_MAX_TOTAL + 1),
        ("slots_held", False),
        ("slots_held", -2),
        ("slots_held", None),
        ("slot_wait_seconds", True),
        ("slot_wait_seconds", -0.5),
        ("slot_wait_seconds", "9"),
        ("slot_wait_seconds", math.nan),
        ("slot_wait_seconds", math.inf),
        ("slot_wait_seconds", process_launcher.FINALIZER_PROGRESS_MAX_SECONDS * 2),
    ],
)
def test_each_stage_field_is_type_and_range_bounded_alone(field, bad):
    good = {"stage": WAITING, "stage_total": 3, "slots_held": 3, "slot_wait_seconds": 4.0}
    bounded = process_launcher._bounded_finalization_progress({**BASE, **good, field: bad})
    assert field not in bounded
    assert bounded["stage"] == WAITING
    assert {k: v for k, v in bounded.items() if k != field} == {
        **BASE, **{k: v for k, v in good.items() if k != field}
    }


def test_an_unstaged_record_keeps_exactly_its_three_fields():
    assert process_launcher._bounded_finalization_progress(dict(BASE)) == BASE
    # A stage never rescues an invalid base record.
    assert process_launcher._bounded_finalization_progress({"stage": RUNNING, "stage_total": 3}) == {}


# --- the producer: the heartbeat publishes the stage next to the phase ---


@pytest.fixture()
def heartbeat_writes(monkeypatch):
    writes: list[dict] = []

    def record(path, section):
        writes.append(section)
        return True

    monkeypatch.setattr(process_launcher, "write_finalizer_heartbeat", record)
    monkeypatch.setattr(process_launcher, "_pid_start_ticks", lambda pid: 4242)
    monkeypatch.setattr(process_launcher, "FINALIZER_HEARTBEAT_INTERVAL_SECONDS", 3600.0)
    return writes


def test_heartbeat_publishes_the_stage_as_separate_fields_and_keeps_the_phase(tmp_path, heartbeat_writes):
    with process_launcher._FinalizerHeartbeat() as heartbeat:
        heartbeat.start(tmp_path / "supervisor.json")
        frd.note_validating(3)
        assert "stage" not in heartbeat_writes[-1], "no stage is published until one is set"
        heartbeat._phase_started -= 100.0  # the phase has run 100 s

        frd.note_stage(WAITING)
        waiting = heartbeat_writes[-1]
        assert waiting["phase"] == process_launcher.FINALIZER_VALIDATING_PHASE
        assert waiting["total"] == 3
        assert waiting["elapsed_seconds"] >= 100.0, "a stage must never restart the phase clock"
        assert (waiting["stage"], waiting["stage_total"]) == (WAITING, 0)
        assert "slots_held" not in waiting, "unknown until a slot try has failed"

        # The wait callback hold() fires once every slot was found held.
        on_wait = frd.slot_wait_stage_callback()
        assert on_wait is not None
        on_wait(3)
        heartbeat._stage.started -= 30.0  # blocked in the wait for 30 s
        heartbeat.beat()  # the heartbeat thread's beat: the wait advances by itself
        held = heartbeat_writes[-1]
        assert (held["stage"], held["stage_total"], held["slots_held"]) == (WAITING, 3, 3)
        assert held["slot_wait_seconds"] >= 30.0
        assert held["elapsed_seconds"] >= 100.0

        frd.note_stage(RUNNING, 140, slot_wait_seconds=31.24)
        running = heartbeat_writes[-1]
        assert (running["stage"], running["stage_total"], running["slot_wait_seconds"]) == (RUNNING, 140, 31.2)
        assert running["phase"] == process_launcher.FINALIZER_VALIDATING_PHASE
        assert running["elapsed_seconds"] >= 100.0
        assert process_launcher.format_finalization_progress(running).endswith(
            " · neighbours running 140 tests (waited 31s for host slot)"
        )

        frd.note_stage("")
        assert "stage" not in heartbeat_writes[-1]

        frd.note_stage(BASE_RED, 2)
        frd.note_validating(1)  # a new phase starts without a sub-stage
        assert "stage" not in heartbeat_writes[-1]

        with pytest.raises(ValueError, match="unknown finalizer stage"):
            heartbeat.note_stage("not_a_stage")


def test_stage_helpers_are_no_ops_without_a_heartbeat(heartbeat_writes):
    assert frd._active_heartbeat() is None
    frd.note_stage(WAITING, 3, slots_held=3)
    frd.note_stage("")
    assert frd.slot_wait_stage_callback() is None
    assert heartbeat_writes == []


# --- the judgment: a staged validating finalizer is judged exactly as before ---

SUPERVISOR = (4601, 61)
CHILD = (4602, 62)
FINALIZER = (4603, 63)
RID, TID, RUNNER = "a3c1f0e2d4b54e6f8a7b9c0d1e2f3a4b", "finalizer-stage-parity", "claude_a"


@pytest.fixture(autouse=True)
def _writes_allowed(monkeypatch):
    monkeypatch.setattr(core, "writes_allowed", lambda: True)


def _manager(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    return process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "process_log.jsonl",
        process_dir=tmp_path / "proc",
        isolation_enabled=False,
    )


def _seed(tmp_path: Path, section: dict) -> dict:
    mgr = _manager(tmp_path)
    status_path = tmp_path / "supervisor_status.json"
    process_launcher.write_json_0600(status_path, {
        "state": "exited",
        "exit_code": 0,
        "child_pid": CHILD[0],
        "child_pid_start_ticks": CHILD[1],
        "heartbeat_at_epoch": time.time() - 2000,
        process_launcher.FINALIZER_STATUS_SECTION: section,
    })
    mgr._append_event({
        "request_id": RID, "task_id": TID, "runner": RUNNER, "topic": "finalization",
        "state": "running", "pid": SUPERVISOR[0], "pid_start_ticks": SUPERVISOR[1],
        "supervisor_status_path": str(status_path),
    })
    mgr._append_event({"request_id": RID, "task_id": TID, "runner": RUNNER, "state": "finalizing"})
    return frd._pending_latest(mgr, RID)


@pytest.mark.parametrize("hung", [True, False])
@pytest.mark.parametrize("stage", [WAITING, RUNNING, BASE_RED])
def test_a_validating_finalizer_in_a_stage_is_judged_exactly_as_before(tmp_path, monkeypatch, hung, stage):
    monkeypatch.setattr(
        process_launcher, "_pid_matches", lambda pid, ticks: (pid, ticks) == FINALIZER
    )
    total = 2
    elapsed = (
        total * MAX_VALIDATION_SECONDS + frd.VALIDATION_DEADLINE_GRACE_SECONDS + 5 if hung else 10.0
    )
    now = time.time()
    section = {
        "pid": FINALIZER[0], "pid_start_ticks": FINALIZER[1], "heartbeat_at_epoch": now,
        "phase": process_launcher.FINALIZER_VALIDATING_PHASE, "total": total,
        "elapsed_seconds": float(elapsed),
    }
    staged = {**section, "stage": stage, "stage_total": 3, "slots_held": 3, "slot_wait_seconds": 9000.0}

    plain = frd.dead_finalizer_reason(_seed(tmp_path / "plain", section), now_epoch=now)
    with_stage = frd.dead_finalizer_reason(_seed(tmp_path / "staged", staged), now_epoch=now)

    assert with_stage == plain
    assert plain == ("validation_failed:validation_hung" if hung else "")


# --- the call sites in accept_neighbour_tests ---


def _selection(*tests: str):
    return SimpleNamespace(tests=tuple(tests), evidence=lambda: {})


def test_neighbour_run_is_waiting_before_the_slot_and_running_after_it(monkeypatch, heartbeat_writes):
    seen: list[tuple] = []

    @contextmanager
    def fake_hold(seconds, *, on_wait=None):
        hb = frd._active_heartbeat()
        seen.append(("hold_entry", hb._stage.stage, hb._stage.slots_held))
        assert on_wait is not None, "a finalizer passes the wait callback"
        on_wait(3)  # every slot is held: the wait begins
        seen.append(("waiting", hb._stage.stage, hb._stage.total, hb._stage.slots_held))
        yield {"slots": 3, "waited_seconds": 42.0, "acquired": True, "reason": "acquired_after_wait"}

    def fake_run(selection, card, **kwargs):
        hb = frd._active_heartbeat()
        seen.append(("running", hb._stage.stage, hb._stage.total, hb._stage.slot_wait_seconds))
        return {"duration_seconds": 1.0}

    monkeypatch.setattr(host_heavy_slots, "hold", fake_hold)
    monkeypatch.setattr(ant, "_run_selection", fake_run)

    with process_launcher._FinalizerHeartbeat() as heartbeat:
        frd.note_validating(3)
        evidence = ant.run_neighbour_tests(_selection("tests/a.py", "tests/b.py"), {})
        assert heartbeat._stage.stage == "", "the stage clears when the neighbour run ends"
        assert heartbeat._phase == process_launcher.FINALIZER_VALIDATING_PHASE

    assert seen == [
        ("hold_entry", WAITING, None),
        ("waiting", WAITING, 3, 3),
        ("running", RUNNING, 2, 42.0),
    ]
    assert evidence["duration_seconds"] == 43.0


def test_neighbour_run_without_a_heartbeat_passes_hold_nothing_new(monkeypatch):
    calls: list[tuple] = []

    @contextmanager
    def stand_in_hold(seconds):  # the one-argument stand-in older tests install
        calls.append((seconds,))
        yield None

    monkeypatch.setattr(host_heavy_slots, "hold", stand_in_hold)
    monkeypatch.setattr(ant, "_run_selection", lambda selection, card, **kwargs: {"duration_seconds": 1.0})

    assert frd._active_heartbeat() is None
    assert ant.run_neighbour_tests(_selection("tests/a.py"), {}) == {"duration_seconds": 1.0}
    assert calls == [(MAX_VALIDATION_SECONDS,)]


def test_base_red_rerun_sets_its_stage_with_the_node_count(monkeypatch):
    monkeypatch.setattr(ant, "neighbour_command", lambda nodes, **kwargs: ["pytest", *nodes])
    monkeypatch.setattr(ant, "_tree_root", lambda workspace: None)
    seen: list[tuple] = []

    @contextmanager
    def unbuildable_base(workspace, card):
        hb = frd._active_heartbeat()
        seen.append((hb._stage.stage, hb._stage.total))
        raise RuntimeError("no base here")
        yield  # pragma: no cover

    with process_launcher._FinalizerHeartbeat():
        frd.note_validating(3)
        result, reason = ant._base_red(
            ["tests/a.py::t1", "tests/b.py::t2"], {}, run=lambda *a: [], workspace=object(),
            route_metadata={}, clock=time.monotonic, base_workspace=unbuildable_base,
        )
        # The rerun is over: its stage is cleared, never left on the heartbeat.
        assert not frd._active_heartbeat()._stage.stage

    assert seen == [(BASE_RED, 2)]
    assert result is None and reason.startswith("base_unavailable:RuntimeError")
