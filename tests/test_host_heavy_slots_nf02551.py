"""NF-2026-02551: light batches skip the heavy slot, the slot wait is its own field,
and the neighbour stage holds one thread-local slot across run, rerun and base-red."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import host_heavy_slots, worker_workspace
from aiworkhub.host_heavy_slots import HELD_ENV, slotted


class _Slot:
    def __init__(self) -> None:
        self.released = 0

    def release(self) -> None:
        self.released += 1


class _WaitSpy:
    """Stands in for ``wait_acquire``; records the calling thread of every acquisition."""

    def __init__(self) -> None:
        self.waited = 0.0
        self.reason = "acquired"
        self.calls: list[tuple[int, float]] = []
        self.slots: list[_Slot] = []
        self._lock = threading.Lock()

    def __call__(self, max_wait_seconds: float, **_kwargs: Any) -> tuple[_Slot, float, str]:
        slot = _Slot()
        with self._lock:
            self.calls.append((threading.get_ident(), max_wait_seconds))
            self.slots.append(slot)
        return slot, self.waited, self.reason


@pytest.fixture(autouse=True)
def spy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _WaitSpy:
    wait = _WaitSpy()
    monkeypatch.delenv(HELD_ENV, raising=False)
    monkeypatch.setattr(host_heavy_slots, "default_slots_dir", lambda: tmp_path / "host-slots")
    monkeypatch.setattr(host_heavy_slots, "slot_count", lambda cpu_capacity=None: 1)
    monkeypatch.setattr(host_heavy_slots, "wait_acquire", wait)
    return wait


def _batch(seen: list[str]) -> Any:
    def run(_workspace: object, commands: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        rows = list(commands)
        seen.extend(rows)
        return [{"command": command, "returncode": 0, "duration_seconds": 1.0} for command in rows]

    return slotted(max_wait_seconds=30, commands_arg=(1, "commands"))(run)


@pytest.mark.parametrize(
    "command",
    [
        "git diff --check",
        "git diff --check HEAD",
        "ruff check src",
        ".venv/bin/python -m ruff check src tests",
        "PYTHONPATH=src ruff format --check src",
        "cd sub && git diff --check",
        "/usr/local/bin/ruff check src",
    ],
)
def test_light_commands_are_light(command: str) -> None:
    assert host_heavy_slots.is_light_command(command)


@pytest.mark.parametrize(
    "command",
    [
        "pytest -q tests/test_x.py",
        ".venv/bin/python -m pytest -q tests",
        "node --test",
        "git diff --check && pytest -q tests",
        "git diff",
        "git status",
        "python -m mypy src",
        "make check",
        "lane:cpp_build",
        "",
        "ruff check 'unterminated",
    ],
)
def test_unknown_or_heavy_commands_fail_closed_to_heavy(command: str) -> None:
    assert not host_heavy_slots.is_light_command(command)
    assert host_heavy_slots.batch_needs_slot(["git diff --check", command])


def test_light_only_batch_never_calls_wait_acquire(spy: _WaitSpy) -> None:
    seen: list[str] = []
    commands = ["git diff --check", "ruff check src"]
    rows = _batch(seen)(None, (command for command in commands))
    rows += _batch(seen)(None, commands=iter(commands))
    assert spy.calls == []
    assert seen == commands + commands  # the generator still reached the batch
    assert all(not key.startswith("host_slot_wait") for row in rows for key in row)


def test_light_batch_inside_a_hold_gets_no_wait_note(spy: _WaitSpy) -> None:
    spy.waited, spy.reason = 4.0, "acquired_after_wait"
    with host_heavy_slots.hold(30) as note:
        rows = _batch([])(None, ["git diff --check"])
    assert note is not None and note["waited_seconds"] == 4.0
    assert len(spy.calls) == 1  # the hold's own acquisition only
    assert all(not key.startswith("host_slot_wait") for key in rows[0])


def test_run_validations_skips_the_slot_for_a_light_batch(spy: _WaitSpy, tmp_path: Path) -> None:
    # NF-2026-02907: run_validations resolves recipe: rows against workspace.repo before the
    # backend check, so the workspace stand-in carries a repo instead of being None.
    workspace = SimpleNamespace(repo=tmp_path)
    # An unknown backend refuses inside the batch, after the slot decision.
    with pytest.raises(Exception, match="unsupported_sandbox_backend"):
        worker_workspace.run_validations(workspace, ["git diff --check"], backend="no-such-backend")
    assert spy.calls == []
    with pytest.raises(Exception, match="unsupported_sandbox_backend"):
        worker_workspace.run_validations(
            workspace, ["pytest -q tests/x.py"], backend="no-such-backend"
        )
    assert len(spy.calls) == 1


def test_heavy_batch_reports_slot_wait_outside_the_row_duration(spy: _WaitSpy) -> None:
    spy.waited, spy.reason = 5.0, "acquired_after_wait"
    rows = _batch([])(None, ["git diff --check", "pytest -q tests/x.py"], timeout_seconds=None)
    assert [max_wait for _ident, max_wait in spy.calls] == [30]  # None means the default
    assert spy.slots[0].released == 1
    for row in rows:
        assert row["duration_seconds"] == 1.0
        assert row["host_slot_wait_seconds"] == 5.0
        assert row["host_slot_wait"]["waited_seconds"] == 5.0


def test_heavy_batch_with_an_immediate_slot_leaves_rows_unchanged(spy: _WaitSpy) -> None:
    rows = _batch([])(None, ["pytest -q tests/x.py"])
    assert len(spy.calls) == 1
    assert rows == [{"command": "pytest -q tests/x.py", "returncode": 0, "duration_seconds": 1.0}]


def test_neighbour_stage_holds_one_slot_for_run_rerun_and_base_red(
    spy: _WaitSpy, monkeypatch: pytest.MonkeyPatch
) -> None:
    spy.waited, spy.reason = 7.0, "acquired_after_wait"
    batch = _batch([])
    per_batch: list[int] = []

    def fake_run_selection(selection: Any, card: Any, **_kwargs: Any) -> dict[str, Any]:
        for stage in ("main", "rerun", "base_red"):
            rows = batch(None, [f"pytest -q tests/test_x.py  # {stage}"])
            per_batch.append(len(spy.calls))
            # The rows time only their command; the stage's one wait is reported beside it.
            assert rows[0]["duration_seconds"] == 1.0
            assert rows[0]["host_slot_wait_seconds"] == 0.0
            assert rows[0]["host_slot_wait"]["waited_seconds"] == 7.0
        return {"duration_seconds": 1.0}

    monkeypatch.setattr(neighbours, "_run_selection", fake_run_selection)
    selection = neighbours.NeighbourSelection(tests=("tests/test_x.py",), reason="ranked", limit=5)
    neighbours.run_neighbour_tests(selection, {}, run=None)
    assert per_batch == [1, 1, 1]  # no second acquisition while the hold is held
    assert len(spy.calls) == 1
    assert spy.slots[0].released == 1


def test_neighbour_stage_with_an_immediate_slot_records_no_wait(
    spy: _WaitSpy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        neighbours, "_run_selection", lambda selection, card, **kw: {"duration_seconds": 1.0}
    )
    selection = neighbours.NeighbourSelection(tests=("tests/test_x.py",), reason="ranked", limit=5)
    assert neighbours.run_neighbour_tests(selection, {}, run=None) == {"duration_seconds": 1.0}
    assert len(spy.calls) == 1


def test_hold_is_thread_local_so_another_thread_acquires_its_own_slot(spy: _WaitSpy) -> None:
    batch = _batch([])
    out: list[list[dict[str, Any]]] = []
    errors: list[BaseException] = []

    def other() -> None:
        try:
            out.append(batch(None, ["pytest -q tests/x.py"]))
        except BaseException as exc:  # surfaced below, never swallowed
            errors.append(exc)

    with host_heavy_slots.hold(30):
        batch(None, ["pytest -q tests/x.py"])  # same thread: rides the hold
        assert len(spy.calls) == 1
        thread = threading.Thread(target=other)
        thread.start()
        thread.join(timeout=30)
        assert not thread.is_alive()
    assert errors == []
    assert len(out) == 1
    assert len(spy.calls) == 2
    assert spy.calls[0][0] == threading.get_ident()
    assert spy.calls[1][0] != threading.get_ident()
    assert [slot.released for slot in spy.slots] == [1, 1]
