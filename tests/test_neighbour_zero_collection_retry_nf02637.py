"""NF-2026-02637: a zero-collection neighbour row is retried once, serially.

pytest exit 5 with zero collected items on a non-empty selection is an environment
glitch under xdist load, not a verdict. The same selection runs once more with
``-n 0`` in the slot the stage already holds. A green retry passes and records
``zero_collection_retried``; a retry that collects zero again or fails records the
failure as before. Other exit codes, timed-out rows and empty selections never retry.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub.worker_workspace import ValidationRunError, WorkspaceError

_PATHS = tuple(
    f"tests/test_a_rather_long_module_name_for_neighbour_{i:03d}_checks.py" for i in range(3)
)
_AUTHORITY = {"allowed_writes": ["src/aiworkhub/engine.py"], "validation": ["python -m pytest -q"]}
_CANDIDATE = ["src/aiworkhub/engine.py"]
_SELECTION = neighbours.NeighbourSelection(
    tests=_PATHS, reason="", limit=12,
    production_paths=("src/aiworkhub/engine.py",), related_count=3,
)
_DECLARED = [{"command": "declared", "returncode": 0}]
_ZERO = "no tests ran in 0.02s"
_GREEN = "3 passed in 0.10s"
_KEY = neighbours.ZERO_COLLECTION_RETRIED_KEY


def _row(code: int, tail: str = _ZERO, *, timed_out: bool = False) -> dict[str, Any]:
    return {
        "command": "python -m pytest -q", "returncode": code, "timed_out": timed_out,
        "stdout_tail": tail, "stderr_tail": "",
    }


def _zero_red(code: int = 5, *, tail: str = _ZERO) -> ValidationRunError:
    return ValidationRunError(
        "validation_failed:neighbour run produced no verdict", [_row(code, tail)]
    )


def _workspace(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        request_id="req-1", repo=tmp_path / "repo", base_oid="s" * 40,
        path=tmp_path / "snap", home=tmp_path / "snap-home",
    )


@contextlib.contextmanager
def _no_base(_workspace: Any, _card: Any) -> Iterator[Any]:
    raise WorkspaceError("neighbour_canonical_head_unavailable")
    yield  # pragma: no cover


def _run_with(outcomes: list[Any]) -> tuple[Any, list[str]]:
    """A runner whose n-th call returns outcomes[n] rows, or raises outcomes[n]."""
    commands: list[str] = []

    def run(ws: Any, authority: Any, meta: Any) -> list[dict[str, Any]]:
        commands.append(authority["validation"][0])
        outcome = outcomes[min(len(commands), len(outcomes)) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return run, commands


def _finalize(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: Any) -> dict[str, Any] | None:
    monkeypatch.setattr(neighbours, "select_neighbour_tests", lambda *a, **k: _SELECTION)
    monkeypatch.setattr(neighbours, "base_commit_workspace", _no_base)
    return neighbours.run_finalization_neighbours(
        tmp_path / "repo", _CANDIDATE, _AUTHORITY, ["python -m pytest -q"],
        run=run, workspace=_workspace(tmp_path), route_metadata={}, candidate_root=None,
    )


def test_green_serial_retry_passes_and_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, commands = _run_with([_zero_red(), [_row(0, _GREEN)]])

    record = _finalize(tmp_path, monkeypatch, run)

    assert record is not None
    assert record["passed"] is True
    assert len(commands) == 2
    assert commands[1].startswith("python -m pytest -n 0 ")
    assert record[_KEY]["first_exit_code"] == 5
    assert record[_KEY]["tests"] == len(_PATHS)


def test_returned_zero_collection_rows_are_retried_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The runner returns its red rows instead of raising them.
    run, commands = _run_with([[_row(5)], [_row(0, _GREEN)]])

    record = _finalize(tmp_path, monkeypatch, run)

    assert record is not None
    assert record["passed"] is True
    assert len(commands) == 2
    assert _KEY in record


def test_retry_collecting_zero_again_fails_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, commands = _run_with([_zero_red(), _zero_red(5, tail="no tests ran RETRY-TAIL")])

    record = _finalize(tmp_path, monkeypatch, run)

    assert record is not None
    assert record["passed"] is False
    assert record["failure_kind"] == neighbours.FAILURE_KIND_UNRUNNABLE
    assert record["exit_code"] == 5
    assert "RETRY-TAIL" in record["output_tail"]
    assert _KEY not in record
    assert len(commands) == 2
    refusal = neighbours.finalization_neighbour_refusal(record, _DECLARED)
    assert refusal is not None
    assert str(refusal).startswith(neighbours.FINALIZATION_UNRUNNABLE_PREFIX)


def test_retry_with_a_named_failure_is_a_test_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    red = (
        "FAILED tests/test_a_rather_long_module_name_for_neighbour_000_checks.py::test_one"
        " - AssertionError: boom\n1 failed in 0.20s"
    )
    run, _commands = _run_with([_zero_red(), ValidationRunError("validation_failed:x", [_row(1, red)])])

    record = _finalize(tmp_path, monkeypatch, run)

    assert record is not None
    assert record["passed"] is False
    assert record["failure_kind"] == neighbours.FAILURE_KIND_TEST
    assert _KEY not in record


@pytest.mark.parametrize("code", [1, 2, 4])
def test_other_exit_codes_are_never_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    run, commands = _run_with([_zero_red(code)])

    record = _finalize(tmp_path, monkeypatch, run)

    assert record is not None
    assert record["passed"] is False
    assert len(commands) == 1
    assert _KEY not in record


def test_timed_out_row_is_never_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    timed_out = ValidationRunError("validation_failed:timed out", [_row(5, timed_out=True)])
    run, commands = _run_with([timed_out])

    record = _finalize(tmp_path, monkeypatch, run)

    assert record is not None
    assert record["passed"] is False
    assert len(commands) == 1
    assert _KEY not in record


def test_empty_selection_is_never_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run, commands = _run_with([_zero_red()])
    empty = neighbours.NeighbourSelection(
        tests=(), reason="none", limit=12, production_paths=(), related_count=0,
    )
    monkeypatch.setattr(neighbours, "select_neighbour_tests", lambda *a, **k: empty)

    record = neighbours.run_finalization_neighbours(
        tmp_path / "repo", _CANDIDATE, _AUTHORITY, ["python -m pytest -q"],
        run=run, workspace=_workspace(tmp_path), route_metadata={}, candidate_root=None,
    )

    assert record is None
    assert commands == []
