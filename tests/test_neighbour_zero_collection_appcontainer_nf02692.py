"""NF-2026-02692: the zero-collection retry fires for an AppContainer-lane row.

The lane reports a red pytest row's text under ``failure_receipt.diagnostic_tail``
(CRLF line ends, xdist ``bringing up nodes...`` lines) while ``stdout_tail`` and
``stderr_tail`` stay empty. :func:`_zero_collection_row` read only the latter two,
so an exit-5 row with ``no tests ran in 2.05s`` went straight to a refusal. The same
selection must get exactly one serial ``-n 0`` retry; every narrower case stays
un-retried (NF-2026-02637).
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub.worker_workspace import (
    ValidationEnvironmentBlocked,
    ValidationRunError,
    WorkspaceError,
)

_PATHS = tuple(
    f"tests/test_a_rather_long_module_name_for_neighbour_{i:03d}_checks.py" for i in range(3)
)
_AUTHORITY = {"allowed_writes": ["src/aiworkhub/engine.py"], "validation": ["python -m pytest -q"]}
_CANDIDATE = ["src/aiworkhub/engine.py"]
_SELECTION = neighbours.NeighbourSelection(
    tests=_PATHS, reason="", limit=12,
    production_paths=("src/aiworkhub/engine.py",), related_count=3,
)
_LANE_TAIL = "bringing up nodes...\r\nbringing up nodes...\r\n\r\n\r\nno tests ran in 2.05s\r\n"
_GREEN = "3 passed in 0.10s"
_KEY = neighbours.ZERO_COLLECTION_RETRIED_KEY


def _lane_row(
    code: int = 5, tail: str = _LANE_TAIL, *, timed_out: bool = False
) -> dict[str, Any]:
    """The row the AppContainer lane produces: the text lives in the failure receipt."""
    return {
        "command": "python -m pytest -q", "returncode": code, "timed_out": timed_out,
        "stdout_tail": "", "stderr_tail": "", "execution_boundary": "windows_appcontainer",
        "failure_receipt": {
            "schema_id": "aiworkhub.validation_failure_receipt.v1",
            "failure_class": "test_failure", "returncode": code, "timed_out": timed_out,
            "diagnostic_tail": tail,
        },
    }


def _green_row() -> dict[str, Any]:
    return {
        "command": "python -m pytest -q", "returncode": 0, "timed_out": False,
        "stdout_tail": _GREEN, "stderr_tail": "",
    }


def _red(row: dict[str, Any]) -> ValidationRunError:
    return ValidationRunError("validation_failed:neighbour run produced no verdict", [row])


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


def _finalize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: Any, request_id: str | None = None
) -> dict[str, Any] | None:
    monkeypatch.setattr(neighbours, "select_neighbour_tests", lambda *a, **k: _SELECTION)
    monkeypatch.setattr(neighbours, "base_commit_workspace", _no_base)
    monkeypatch.setattr(neighbours, "discard_impact_shard", lambda *a, **k: None)
    return neighbours.run_finalization_neighbours(
        tmp_path / "repo", _CANDIDATE, _AUTHORITY, ["python -m pytest -q"],
        run=run, workspace=_workspace(tmp_path), route_metadata={}, candidate_root=None,
        request_id=request_id,
    )


def test_zero_collection_row_reads_the_failure_receipt_tail() -> None:
    row = _lane_row()

    found = neighbours._zero_collection_row(_red(row), [row], _SELECTION)

    assert found is not None
    assert found["returncode"] == 5


@pytest.mark.parametrize("request_id", [None, "req-1"])
def test_lane_row_gets_exactly_one_serial_retry_and_a_green_retry_is_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request_id: str | None
) -> None:
    run, commands = _run_with([_red(_lane_row()), [_green_row()]])

    record = _finalize(tmp_path, monkeypatch, run, request_id)

    assert record is not None
    assert record["passed"] is True
    assert len(commands) == 2
    assert commands[1].startswith("python -m pytest -n 0 ")
    assert record[_KEY]["first_exit_code"] == 5
    assert record[_KEY]["tests"] == len(_PATHS)


def test_returned_lane_row_is_retried_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, commands = _run_with([[_lane_row()], [_green_row()]])

    record = _finalize(tmp_path, monkeypatch, run)

    assert record is not None
    assert record["passed"] is True
    assert len(commands) == 2


def test_the_retry_is_one_shot_when_it_collects_zero_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, commands = _run_with([_red(_lane_row()), _red(_lane_row())])

    record = _finalize(tmp_path, monkeypatch, run)

    assert record is not None
    assert record["passed"] is False
    assert record["failure_kind"] == neighbours.FAILURE_KIND_UNRUNNABLE
    assert len(commands) == 2
    assert _KEY not in record


@pytest.mark.parametrize("code", [1, 2, 4])
def test_other_exit_codes_are_never_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    run, commands = _run_with([_red(_lane_row(code))])

    record = _finalize(tmp_path, monkeypatch, run)

    assert record is not None
    assert record["passed"] is False
    assert len(commands) == 1
    assert _KEY not in record


def test_timed_out_lane_row_is_never_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, commands = _run_with([_red(_lane_row(timed_out=True))])

    record = _finalize(tmp_path, monkeypatch, run)

    assert record is not None
    assert record["passed"] is False
    assert len(commands) == 1


def test_environment_blocked_lane_row_is_never_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = ValidationEnvironmentBlocked(
        "validation_environment_blocked:x", [_lane_row()], restriction="x"
    )
    run, commands = _run_with([blocked])

    record = _finalize(tmp_path, monkeypatch, run)

    assert record is not None
    assert record["passed"] is False
    assert len(commands) == 1
    assert _KEY not in record


def test_a_receipt_tail_naming_a_failed_test_is_never_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tail = (
        "FAILED tests/test_a_rather_long_module_name_for_neighbour_000_checks.py::test_one"
        " - AssertionError: boom\r\nno tests ran in 2.05s\r\n"
    )
    run, commands = _run_with([_red(_lane_row(5, tail))])

    record = _finalize(tmp_path, monkeypatch, run)

    assert record is not None
    assert record["passed"] is False
    assert len(commands) == 1
    assert _KEY not in record


def test_a_receipt_without_a_zero_collection_summary_is_never_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, commands = _run_with([_red(_lane_row(5, "bringing up nodes...\r\n"))])

    record = _finalize(tmp_path, monkeypatch, run)

    assert record is not None
    assert record["passed"] is False
    assert len(commands) == 1
