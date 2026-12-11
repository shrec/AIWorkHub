"""NF-2026-02488: an unrunnable finalization-neighbour blocker keeps its cause.

Measured 2026-12-05: three candidates ended ``finalize_failed`` with a blocker whose
``first_failure`` was empty and whose ``command`` (every selected test file) alone
exceeded ``NEIGHBOUR_FAILURE_DETAIL_CHARS``; the attempt kept no neighbour rows. The
command is now shortened first, the unrunnable error carries the rows, and a raised
slotted batch records ``host_slot_wait`` on the rows its exception carries.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import host_heavy_slots
from aiworkhub.worker_workspace import ValidationRunError, WorkspaceError

_LIMIT = neighbours.NEIGHBOUR_FAILURE_DETAIL_CHARS
_PATHS = tuple(f"tests/test_a_rather_long_module_name_for_neighbour_{i:03d}_checks.py" for i in range(40))
_AUTHORITY = {"allowed_writes": ["src/aiworkhub/engine.py"], "validation": ["python -m pytest -q"]}
_CANDIDATE = ["src/aiworkhub/engine.py"]
_SELECTION = neighbours.NeighbourSelection(
    tests=_PATHS, reason="", limit=12,
    production_paths=("src/aiworkhub/engine.py",), related_count=40,
)
_TRACEBACK = "\n".join(f"File \"x{i}.py\", line {i}, in f" for i in range(60))[:2048]


def _long_command() -> str:
    return "python -m pytest -n 12 " + " ".join(_PATHS)


def test_long_command_is_shortened_and_cause_survives() -> None:
    detail = {
        "tests": list(_PATHS), "failed": [], "first_failure": "ModuleNotFoundError: x",
        "failure_kind": "unrunnable", "cause": "no_verdict", "exit_code": 4,
        "command": _long_command(), "output_tail": _TRACEBACK,
    }
    keys = list(detail)
    assert len(json.dumps(detail)) > _LIMIT

    text = neighbours._fit_detail(detail)

    assert len(text) <= _LIMIT
    parsed = json.loads(text)
    assert parsed["first_failure"] == "ModuleNotFoundError: x"
    assert parsed["output_tail"]
    assert parsed["command"].startswith("python -m pytest -n 12 ")
    assert " ...(+" in parsed["command"] and parsed["command"].endswith(" more)")
    assert len(parsed["command"]) < len(_long_command())
    assert list(parsed) == keys


def test_short_command_is_untouched() -> None:
    detail = {"tests": ["t.py"], "failed": [], "first_failure": "f", "command": "python -m pytest t.py"}
    assert json.loads(neighbours._fit_detail(dict(detail))) == detail


def _workspace(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        request_id="req-1", repo=tmp_path / "repo", base_oid="s" * 40,
        path=tmp_path / "snap", home=tmp_path / "snap-home",
    )


@contextlib.contextmanager
def _no_base(_workspace: Any, _card: Any) -> Iterator[Any]:
    raise WorkspaceError("neighbour_canonical_head_unavailable")
    yield  # pragma: no cover


def test_unrunnable_refusal_carries_stamped_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours, "select_neighbour_tests", lambda *a, **k: _SELECTION)
    monkeypatch.setattr(neighbours, "base_commit_workspace", _no_base)

    def run(ws: Any, authority: Any, meta: Any) -> list[dict[str, Any]]:
        raise ValidationRunError(
            "validation_failed:neighbour run produced no verdict",
            [{"command": _long_command(), "returncode": 4, "timed_out": False,
              "stdout_tail": _TRACEBACK, "stderr_tail": ""}],
        )

    record = neighbours.run_finalization_neighbours(
        tmp_path / "repo", _CANDIDATE, _AUTHORITY, ["python -m pytest -q"],
        run=run, workspace=_workspace(tmp_path), route_metadata={}, candidate_root=None,
    )
    assert record is not None
    declared = [{"command": "declared", "returncode": 0}]

    refusal = neighbours.finalization_neighbour_refusal(record, declared)

    assert type(refusal) is WorkspaceError
    text = str(refusal)
    assert text.startswith(neighbours.FINALIZATION_UNRUNNABLE_PREFIX)
    assert len(text) - len(neighbours.FINALIZATION_UNRUNNABLE_PREFIX) <= _LIMIT
    json.loads(text[len(neighbours.FINALIZATION_UNRUNNABLE_PREFIX):])
    rows = refusal.results  # type: ignore[attr-defined]
    assert rows[0] == declared[0]
    assert len(rows) > 1
    assert all(row.get("finalization_neighbour") is True for row in rows[1:])


def _starved(monkeypatch: pytest.MonkeyPatch, reason: str, slot: Any = None) -> None:
    monkeypatch.delenv(host_heavy_slots.HELD_ENV, raising=False)
    monkeypatch.setattr(host_heavy_slots, "slot_count", lambda: 3)
    monkeypatch.setattr(host_heavy_slots, "SHORT_BATCH_EXTRA_SLOTS", 0)
    monkeypatch.setattr(host_heavy_slots, "wait_acquire", lambda limit, count: (slot, 1.25, reason))


def test_slotted_raise_after_waiting_notes_rows_and_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _starved(monkeypatch, "timeout")
    rows = [{"command": "c"}, "not-a-dict"]

    @host_heavy_slots.slotted(5)
    def batch() -> None:
        raise ValidationRunError("validation_failed:x", [{"command": "c"}])

    with pytest.raises(ValidationRunError) as caught:
        batch()
    assert caught.value.results[0]["host_slot_wait"] == {
        "slots": 3, "waited_seconds": 1.25, "acquired": False, "reason": "timeout",
        "priority": "finalization",
    }

    class Plain(Exception):
        results = rows

    @host_heavy_slots.slotted(5)
    def plain() -> None:
        raise Plain()

    with pytest.raises(Plain):
        plain()
    assert rows[0]["host_slot_wait"]["reason"] == "timeout"
    assert rows[1] == "not-a-dict"


def test_slotted_raise_with_immediate_acquire_adds_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[bool] = []
    _starved(monkeypatch, "acquired", SimpleNamespace(release=lambda: released.append(True)))

    @host_heavy_slots.slotted(5)
    def batch() -> None:
        raise ValidationRunError("validation_failed:x", [{"command": "c"}])

    with pytest.raises(ValidationRunError) as caught:
        batch()
    assert "host_slot_wait" not in caught.value.results[0]
    assert released == [True]
