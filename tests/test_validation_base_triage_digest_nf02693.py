"""NF-2026-02693: base triage reads failing ids from the full-stream digest when the tail is truncated."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
for _path in (str(_TESTS), str(_TESTS.parent / "src")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import test_validation_base_triage_nf01923 as nf01923  # noqa: E402
from aiworkhub import validation_base_triage as vbt  # noqa: E402
from aiworkhub import validation_runner  # noqa: E402
from test_validation_base_triage_nf01923 import launcher, needfixes, review  # noqa: E402,F401

_CMD = nf01923._CMD
_TOTALS = "16 failed, 307 passed in 41.2s"


def _ids(count: int = 16) -> list[str]:
    return [f"tests/test_worker_workspace.py::test_case_{index:02d}" for index in range(count)]


def _digest(ids: list[str], totals: str | None = _TOTALS, **extra: Any) -> dict[str, Any]:
    digest: dict[str, Any] = {
        "schema": validation_runner.PYTEST_FAILURE_DIGEST_SCHEMA,
        "failures": [{"kind": "failed", "test": name, "message": "AssertionError"} for name in ids],
        "totals": totals,
        "omitted": 0,
    }
    digest.update(extra)
    return digest


def _truncated_row(digest: Any, command: str = _CMD) -> dict[str, Any]:
    row: dict[str, Any] = {
        "declared_command": command,
        "returncode": 1,
        "stdout_tail": "...tail overflowed before the short summary...\n",
        "stderr_tail": "",
        "stdout_truncated": True,
    }
    if digest is not None:
        row["pytest_failure_digest"] = digest
    return row


@pytest.fixture
def truncated_base(launcher, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:  # noqa: F811
    """The base run returns truncated rows carrying ``state['digest']`` (never a real workspace)."""
    state: dict[str, Any] = {"digest": _digest(_ids())}
    original = launcher._run_validations_with_toolchain_receipt

    def run(workspace, commands, authority, **kwargs):
        rows = original(workspace, commands, authority, **kwargs)
        for row in rows:
            row["stdout_truncated"] = True
            row["stdout_tail"] = "...tail overflowed before the short summary...\n"
            if state["digest"] is not None:
                row["pytest_failure_digest"] = state["digest"]
        return rows

    monkeypatch.setattr(launcher, "_run_validations_with_toolchain_receipt", run)
    return state


def _triage(tmp_path: Path, candidate_row: dict[str, Any]) -> dict[str, Any]:
    return vbt.triage(tmp_path, card=nf01923._CARD, base_oid=nf01923._BASE_OID, adapter_id="claude_cli",
                      commands=[_CMD], candidate_rows={_CMD: candidate_row})


def test_truncated_rows_with_the_same_complete_digests_are_base_failed(truncated_base, launcher, tmp_path) -> None:  # noqa: F811
    result = _triage(tmp_path, _truncated_row(_digest(_ids())))
    assert result["outcome"] == "base_failed", result
    assert result["commands"][0]["base_returncode"] == 1
    assert vbt.failed_node_ids(_truncated_row(_digest(_ids()))) == frozenset(_ids())


def test_base_failed_truncated_rows_take_the_environment_blocked_path(  # noqa: F811
    truncated_base, launcher, needfixes, review, tmp_path
) -> None:
    [row] = review["card"]["terminal_review"]["evidence"]["validation"]
    row.update(_truncated_row(_digest(_ids())))
    manager = nf01923._Manager(tmp_path)
    receipt = nf01923.auto.after_finalize(manager, nf01923._EVENT)
    assert receipt is not None and receipt["state"] == "environment_blocked", receipt
    assert receipt["base_triage"]["outcome"] == "base_failed"
    assert manager.rejects == [] and manager.launches == []
    assert len(needfixes["calls"]) == 1 and review["wakes"] == [nf01923._REQ]


def test_a_candidate_id_missing_from_the_base_digest_is_candidate_new_failures(truncated_base, launcher, tmp_path) -> None:  # noqa: F811
    extra = _ids(17)
    result = _triage(tmp_path, _truncated_row(_digest(extra, totals="17 failed, 306 passed in 40s")))
    assert (result["outcome"], result["reason"]) == ("base_passed", "candidate_new_failures")
    assert result["commands"][0]["new_failures"] == [extra[-1]]


def test_a_candidate_subset_of_the_base_digest_is_base_failed(truncated_base, launcher, tmp_path) -> None:  # noqa: F811
    result = _triage(tmp_path, _truncated_row(_digest(_ids(3), totals="3 failed, 320 passed in 4s")))
    assert result["outcome"] == "base_failed", result


def test_nodeids_top_up_covers_omitted_failures() -> None:
    ids = _ids(4)
    digest = _digest(ids[:2], totals="4 failed, 1 passed", omitted=2, nodeids=ids)
    assert vbt.failed_node_ids(_truncated_row(digest)) == frozenset(ids)


def test_errors_count_towards_the_totals() -> None:
    ids = _ids(3)
    assert vbt.failed_node_ids(_truncated_row(_digest(ids, totals="2 failed, 1 error in 1s"))) == frozenset(ids)


_CLIPPED = _digest(_ids(2), totals="2 failed in 1s")
_CLIPPED["failures"][1]["test_clipped"] = True
_FAIL_CLOSED = {
    "omitted_not_covered": _digest(_ids(), omitted=3),
    "omitted_partly_covered": _digest(_ids(2), totals="4 failed", omitted=2, nodeids=_ids(3)),
    "test_clipped": _CLIPPED,
    "totals_differ_from_id_count": _digest(_ids(), totals="15 failed, 308 passed"),
    "totals_missing": _digest(_ids(), totals=None),
    "totals_without_counts": _digest(_ids(), totals="323 passed in 1s"),
    "wrong_schema": _digest(_ids(), schema="aiworkhub.other.v1"),
    "no_digest": None,
    "not_a_mapping": ["tests/x.py::a"],
    "no_failures": _digest([], totals="0 failed"),
}


@pytest.mark.parametrize("case", sorted(_FAIL_CLOSED))
def test_every_incomplete_digest_fails_closed(case, truncated_base, launcher, tmp_path) -> None:  # noqa: F811
    bad = _FAIL_CLOSED[case]
    assert vbt.failed_node_ids(_truncated_row(bad)) is None
    result = _triage(tmp_path, _truncated_row(bad))
    assert (result["outcome"], result["reason"]) == ("base_unrunnable", "failure_identity_unparsed")


def test_a_timed_out_row_never_falls_back_to_the_digest() -> None:
    row = {**_truncated_row(_digest(_ids())), "timed_out": True}
    assert vbt.failed_node_ids(row) is None
    assert vbt.failed_node_ids("not a row") is None


def test_an_untruncated_tail_still_parses_from_the_tail() -> None:
    row = nf01923._row(_CMD, nf01923._pytest_tail("tests/x.py::a", "tests/x.py::b"))
    row["pytest_failure_digest"] = _digest(["tests/other.py::z"], totals="1 failed")
    assert vbt.failed_node_ids(row) == frozenset({"tests/x.py::a", "tests/x.py::b"})
