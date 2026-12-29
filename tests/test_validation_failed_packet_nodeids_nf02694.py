"""NF-2026-02694: failing node ids come from the full-stream digest, not only the stdout tail."""

from __future__ import annotations

from typing import Any

import pytest

from aiworkhub import validation_auto_rework, validation_failed_packet


def _packet(row: dict[str, Any]) -> dict[str, Any]:
    base = {"command": "pytest -q tests/x.py -rs", "returncode": 1}
    evidence = {"validation": [{**base, **row}]}
    return validation_failed_packet.packet_from_evidence(
        task_id="T-1", request_id="req", evidence=evidence, roles=[]
    )


def _ids(row: dict[str, Any]) -> list[str]:
    return _packet(row)["failing"][0]["failing_nodeids"]


def test_digest_ids_survive_a_skipped_only_tail() -> None:
    failures = [{"test": f"tests/t.py::test_{n}", "message": "boom"} for n in range(16)]
    row = {
        "stdout_tail": "\n".join(f"SKIPPED [1] tests/t.py:{n}: no" for n in range(53)),
        "pytest_failure_digest": {"failures": failures, "totals": "16 failed", "omitted": 0},
    }
    ids = _ids(row)
    assert ids == [f"tests/t.py::test_{n}" for n in range(validation_failed_packet._NODEIDS_MAX)]


def test_digest_nodeids_list_follows_failures() -> None:
    row = {
        "pytest_failure_digest": {
            "failures": [{"test": "a.py::one"}],
            "nodeids": ["a.py::one", "a.py::two"],
        }
    }
    assert _ids(row) == ["a.py::one", "a.py::two"]


def test_host_stage_failed_tests_are_stripped() -> None:
    row = {"failed_tests": ["FAILED tests/a.py::t1 - boom", "ERROR tests/b.py::t2"]}
    assert _ids(row) == ["tests/a.py::t1", "tests/b.py::t2"]


def test_sources_are_ordered_and_deduplicated() -> None:
    row = {
        "pytest_failure_digest": {"failures": [{"test": "d.py::a"}]},
        "failed_tests": ["FAILED f.py::b - x", "FAILED d.py::a"],
        "stdout_tail": "FAILED t.py::c\nFAILED f.py::b",
    }
    assert _ids(row) == ["d.py::a", "f.py::b", "t.py::c"]


def test_tail_only_row_keeps_regex_result() -> None:
    row = {"stdout_tail": "FAILED t.py::x - m\nERROR t.py::y", "stderr_tail": "FAILED t.py::z"}
    assert _ids(row) == ["t.py::x", "t.py::y", "t.py::z"]


def test_empty_entries_are_skipped() -> None:
    row = {
        "pytest_failure_digest": {"failures": [{"test": "  "}, {"test": ""}, {}]},
        "failed_tests": ["FAILED ", "ERROR  - msg", ""],
    }
    assert _ids(row) == []


@pytest.mark.parametrize(
    "digest",
    [None, "FAILED x", ["a"], {}, {"failures": None}, {"failures": "x"}, {"failures": [1, None, "s"]},
     {"failures": [{"test": 5}], "nodeids": "n"}, {"nodeids": [None, 3]}],
)
@pytest.mark.parametrize("failed_tests", [None, "FAILED a.py::x", {"a": 1}, [None, 7, {}]])
def test_malformed_values_fall_back_to_tail(digest: Any, failed_tests: Any) -> None:
    row = {
        "pytest_failure_digest": digest,
        "failed_tests": failed_tests,
        "stdout_tail": "FAILED tail.py::only",
    }
    assert _ids(row) == ["tail.py::only"]


def test_ids_are_capped_and_bounded() -> None:
    long_id = "x" * (validation_failed_packet._NODEID_MAX_BYTES + 50)
    row = {"failed_tests": [f"FAILED {long_id}"] + [f"FAILED t.py::n{n}" for n in range(30)]}
    ids = _ids(row)
    assert len(ids) == validation_failed_packet._NODEIDS_MAX
    assert len(ids[0].encode()) == validation_failed_packet._NODEID_MAX_BYTES


def test_build_reason_names_digest_ids() -> None:
    row = {
        "stdout_tail": "SKIPPED [1] tests/t.py:3: no",
        "pytest_failure_digest": {"failures": [{"test": "tests/t.py::test_a"}, {"test": "tests/t.py::test_b"}]},
    }
    reason = validation_auto_rework.build_reason(_packet(row), "sig", 1)
    assert "failing tests: tests/t.py::test_a, tests/t.py::test_b" in reason


def test_failed_tests_keep_a_bracketed_parametrize_id_whole() -> None:
    row = {
        "failed_tests": [
            "FAILED tests/x.py::test_a[a - b] - boom",
            "  ERROR tests/x.py::test_c[x - y] - boom",
            "tests/x.py::test_plain - boom",
            "FAILED tests/x.py::test_cut[a - ",
        ]
    }
    assert validation_failed_packet._failed_tests_nodeids(row) == [
        "tests/x.py::test_a[a - b]",
        "tests/x.py::test_c[x - y]",
        "tests/x.py::test_plain",
        "tests/x.py::test_cut[a",
    ]
