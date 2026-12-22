"""NF-2026-02805: a named serial red is isolated once before it holds auto-accept.

The union can pollute a node (shared state, ordering) so that it fails in the serial
rerun yet passes alone. These tests drive :func:`sweep.run_sweep` with a scripted
executor (no pytest subprocess):

* a red attempt 2 naming every red node gets one attempt 3 of just those nodes, and an
  explicit green there is ``order_dependent_isolated_green``: no hold, no blame, three
  attempts and the polluted node list kept in the evidence;
* a red, unnamed, unrunnable or unparsed attempt 3 keeps attempt 2's red and its hold;
* an attempt 2 whose names are not known to be complete is never isolated;
* there is never a fourth run;
* every non-green attempt carries ``failure_text`` taken from the full output.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import post_accept_neighbour_sweep as sweep
from aiworkhub.worker_workspace import WorkspaceError

_HEAD = "d" * 40
_ACC = "b" * 40
_A = "tests/test_a.py::test_one"
_B = "tests/test_b.py::test_two"
_FILES = ["tests/test_a.py", "tests/test_b.py"]
_GREEN = {"passed": True, "sweep_head": _HEAD}


@pytest.fixture()
def hub(tmp_path: Path) -> Path:
    root = tmp_path / "hub"
    root.mkdir()
    return root


@pytest.fixture(autouse=True)
def _canonical_head(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweep, "_head_oid", lambda _repo: _HEAD)


def _enqueue(hub: Path, request_id: str = "r1") -> None:
    sweep.enqueue(
        hub, request_id=request_id, task_id="t-" + request_id, canonical_head=_ACC,
        changed_paths=[f"src/{request_id}.py"], tests=_FILES, promoted_commit=_HEAD,
    )


def _refusal(*nodes: str, omitted: int = 0, output_tail: str = "") -> WorkspaceError:
    detail: dict[str, Any] = {
        "tests": [], "failed": list(nodes), "failed_count": len(nodes) + omitted,
        "failed_omitted": omitted,
    }
    if output_tail:
        detail["output_tail"] = output_tail
    return WorkspaceError(neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps(detail))


class _Scripted:
    """Answers each call from ``outcomes`` (the serial variant shares the script)."""

    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, ...]] = []
        self.serial_calls: list[tuple[str, ...]] = []

        def serial_variant(tests: tuple[str, ...]) -> Any:
            return self._answer(tests, self.serial_calls)

        setattr(serial_variant, sweep.SERIAL_STATE_ATTR, {"serial": True, "reason": ""})
        setattr(self, sweep.SERIAL_VARIANT_ATTR, serial_variant)

    def _answer(self, tests: tuple[str, ...], record: list[tuple[str, ...]]) -> Any:
        record.append(tests)
        if not self.outcomes:
            pytest.fail(f"unexpected extra run of {tests}")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def __call__(self, tests: tuple[str, ...]) -> Any:
        return self._answer(tests, self.calls)


def _record(hub: Path, result: dict[str, Any]) -> dict[str, Any]:
    return json.loads((hub / result["evidence_path"]).read_text(encoding="utf-8"))


# --- the isolated green ---------------------------------------------------------------


def test_named_red_that_passes_alone_is_order_dependent_green(hub: Path) -> None:
    _enqueue(hub)
    execute = _Scripted(_refusal(_A, _B), _refusal(_A, _B), _GREEN)
    result = sweep.run_sweep(hub, execute=execute)
    assert execute.calls == [tuple(_FILES)]
    # Attempt 2 reran the named nodes; attempt 3 ran exactly those again, alone.
    assert execute.serial_calls == [(_A, _B), (_A, _B)]
    assert result["status"] == sweep.STATUS_GREEN
    assert result["cause"] == sweep.CAUSE_ORDER_DEPENDENT_ISOLATED_GREEN
    assert sweep.CAUSE_ORDER_DEPENDENT_ISOLATED_GREEN == "order_dependent_isolated_green"
    assert result["attempt_count"] == 3 and result["failed_count"] == 0
    # No auto_accept_hold, no blame.
    assert result["hold"] is False and sweep.hold_state(hub) is None
    record = _record(hub, result)
    assert record["status"] == sweep.STATUS_GREEN and "needfix" not in record
    assert record[sweep.ORDER_DEPENDENT_NODES_KEY] == [_A, _B]
    one, two, three = record["attempts"]
    assert [row["status"] for row in record["attempts"]] == [
        sweep.STATUS_RED, sweep.STATUS_RED, sweep.STATUS_GREEN,
    ]
    assert (one["tests"], two["tests"], three["tests"]) == (_FILES, [_A, _B], [_A, _B])
    assert three["serial"] is True and "failure_text" not in three
    assert sweep.queued_entries(hub) == []


def test_a_plain_load_flake_green_has_no_polluted_list(hub: Path) -> None:
    _enqueue(hub)
    result = sweep.run_sweep(hub, execute=_Scripted(_refusal(_A), _GREEN))
    assert result["cause"] == sweep.CAUSE_LOAD_FLAKE_RERUN_GREEN
    assert sweep.ORDER_DEPENDENT_NODES_KEY not in _record(hub, result)


# --- fail closed ----------------------------------------------------------------------


def test_a_red_attempt_three_holds_only_the_nodes_still_red(hub: Path) -> None:
    # NF-2026-02995: attempt 3 is the hold's truth check on current HEAD; a complete red
    # there holds only what it names, and the node it found green clears.
    _enqueue(hub)
    execute = _Scripted(_refusal(_A, _B), _refusal(_A, _B), _refusal(_B))
    result = sweep.run_sweep(hub, execute=execute)
    assert result["status"] == sweep.STATUS_RED and result["hold"] is True
    assert result["cause"] == "neighbour_tests_failed" and result["attempt_count"] == 3
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["failing_tests"] == [_B]
    record = _record(hub, result)
    assert sweep.ORDER_DEPENDENT_NODES_KEY not in record
    assert record[sweep.CLEARED_ON_ISOLATED_RERUN_KEY] == [_A]
    [recheck] = sweep.queued_entries(hub)
    assert recheck["tests"] == [_B]


@pytest.mark.parametrize(
    "third",
    [
        _refusal(),
        RuntimeError("checkout vanished"),
        ["not", "a", "mapping"],
        {"passed": False, "sweep_head": _HEAD},
    ],
    ids=["unnamed", "unrunnable", "unparsed", "not_passed"],
)
def test_an_unknown_attempt_three_never_becomes_green(hub: Path, third: Any) -> None:
    _enqueue(hub)
    execute = _Scripted(_refusal(_A), _refusal(_A), third)
    result = sweep.run_sweep(hub, execute=execute)
    assert result["status"] == sweep.STATUS_RED and result["hold"] is True
    assert result["cause"] == "neighbour_tests_failed" and result["attempt_count"] == 3
    assert execute.serial_calls == [(_A,), (_A,)]
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["failing_tests"] == [_A]


def test_names_not_known_complete_are_never_isolated(hub: Path) -> None:
    _enqueue(hub)
    # Attempt 1 is capped: a green on the listed nodes would prove nothing about the
    # omitted ones, so they never get the isolated third run of the named path.
    # NF-2026-03013: every file runs alone instead (no serial rerun of the union).
    execute = _Scripted(_refusal(_A, omitted=2), _refusal(_A), _GREEN)
    result = sweep.run_sweep(hub, execute=execute)
    assert result["status"] == sweep.STATUS_RED and result["attempt_count"] == 3
    assert execute.serial_calls == [(_FILES[0],), (_FILES[1],)]
    assert sweep.hold_state(hub)["failing_tests"] == [_A]


def test_there_is_never_a_fourth_run(hub: Path) -> None:
    _enqueue(hub)
    # The script holds exactly three outcomes: a fourth run fails the test.
    execute = _Scripted(_refusal(_A), _refusal(_A), _refusal(_A))
    result = sweep.run_sweep(hub, execute=execute)
    assert result["attempt_count"] == 3 and execute.outcomes == []
    assert len(execute.calls) + len(execute.serial_calls) == 3


# --- failure_text ---------------------------------------------------------------------

_PYTEST_OUTPUT = "\n".join([
    "=================== FAILURES ===================",
    "_______________ test_one _______________",
    "tests/test_a.py:3: in test_one",
    "    assert f() == 2",
    "E   assert 1 == 2",
    "E    +  where 1 = f()",
    "_______________ test_two _______________",
    "tests/test_b.py:9: in test_two",
    "E   second failure",
])


def test_failure_text_is_the_first_nodes_header_and_e_lines() -> None:
    text = sweep._failure_text(_PYTEST_OUTPUT)
    assert text.splitlines() == [
        "_______________ test_one _______________",
        "E   assert 1 == 2",
        "E    +  where 1 = f()",
    ]
    assert "second failure" not in text


def test_failure_text_without_a_header_keeps_the_e_lines_and_empty_without_any() -> None:
    assert sweep._failure_text("noise\nE   boom\nmore") == "E   boom"
    assert sweep._failure_text("collected 3 items\nTimeout") == ""
    assert sweep._failure_text("") == ""
    assert sweep._failure_text("____ test_x ____\nno error lines") == ""


def test_failure_text_is_bounded() -> None:
    text = sweep._failure_text("____ t ____\nE " + "x" * (3 * sweep.MAX_OUTPUT_TAIL_CHARS))
    assert len(text) == sweep.MAX_OUTPUT_TAIL_CHARS


def test_every_non_green_attempt_carries_failure_text_from_the_full_output(hub: Path) -> None:
    # The failure block sits at the head of the output; the trailing noise pushes it out
    # of the bounded tail, yet failure_text still has it (and the tail is unchanged).
    noise = "\n".join(["ok line"] * (sweep.MAX_OUTPUT_TAIL_CHARS // 2))
    output = _PYTEST_OUTPUT + "\n" + noise
    _enqueue(hub)
    # NF-2026-03013: an incompletely named red runs each of the two files alone.
    execute = _Scripted(*[_refusal(output_tail=output) for _ in range(3)])
    result = sweep.run_sweep(hub, execute=execute)
    attempts = _record(hub, result)["attempts"]
    assert len(attempts) == 3
    for attempt in attempts:
        assert attempt["output_tail"] == output[-sweep.MAX_OUTPUT_TAIL_CHARS:]
        assert "E   assert 1 == 2" not in attempt["output_tail"]
        assert attempt["failure_text"] == sweep._failure_text(output)
        assert "E   assert 1 == 2" in attempt["failure_text"]
        assert len(attempt["failure_text"]) <= sweep.MAX_OUTPUT_TAIL_CHARS


def test_an_unrunnable_or_outputless_attempt_has_an_empty_failure_text(hub: Path) -> None:
    _enqueue(hub)
    result = sweep.run_sweep(hub, execute=_Scripted(RuntimeError("no checkout")))
    [attempt] = _record(hub, result)["attempts"]
    assert attempt["status"] == sweep.STATUS_UNRUNNABLE
    assert attempt["failure_text"] == "" and attempt["output_tail"] == ""
