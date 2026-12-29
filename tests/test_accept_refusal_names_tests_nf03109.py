"""NF-2026-03109: a refused accept names the tests that failed.

In a skip-heavy run the stdout tail of a failed validation holds only SKIPPED
lines, so ``revalidation_failed:...:stdout=<tail>`` hid a test name the row's
``pytest_failure_digest`` already knew. The wrapper now adds ``failed_tests`` to
the reply and puts the first names before the error's stream part.
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import accept_failure_cause as cause  # noqa: E402
from aiworkhub import validation_failed_packet  # noqa: E402

_REQUEST = "d" * 32
_SKIPPED_TAIL = "\n".join(f"SKIPPED [1] tests/test_s.py:{n}: not here" for n in range(1, 9))
_ERROR = "revalidation_failed:validation_failed:pytest -q:rc=1"
_FULL_ERROR = f"{_ERROR}:stdout={_SKIPPED_TAIL[:80]}:stderr="
_PLAIN_REPLY = {"ok": False, "error": _FULL_ERROR, "request_id": _REQUEST, "task_id": "T"}


def _row(*tests: str, command: str = "pytest -q") -> dict:
    return {
        "command": command,
        "declared_command": command,
        "returncode": 1,
        "stdout_tail": _SKIPPED_TAIL,
        "pytest_failure_digest": {"failures": [{"test": name} for name in tests]},
    }


def _run(rows, monkeypatch, error: str = _FULL_ERROR, recorded: list | None = None) -> dict:
    def record(manager, request_id, task_id, error, results, *rest):
        if recorded is not None:
            recorded.append((error, results))

    monkeypatch.setattr(cause, "_record_failure", record)
    reply = {**_PLAIN_REPLY, "error": error, cause.PRIVATE_RESULTS_KEY: rows}
    accept = cause.record_accept_failures(lambda self, request_id, task_id, **_kw: dict(reply))
    return accept(SimpleNamespace(repo=Path(".")), _REQUEST, "T")


def test_the_failed_test_is_named_when_the_tail_holds_only_skips(monkeypatch):
    recorded: list = []
    reply = _run([_row("tests/test_a.py::test_x")], monkeypatch, recorded=recorded)

    assert reply["failed_tests"] == ["tests/test_a.py::test_x"]
    assert "failed_tests_omitted" not in reply
    assert cause.PRIVATE_RESULTS_KEY not in reply
    assert reply["error"] == f"{_ERROR}:failed_tests=tests/test_a.py::test_x:stdout={_SKIPPED_TAIL[:80]}:stderr="
    assert reply["error"].partition(":stdout=")[0].endswith("tests/test_a.py::test_x")
    # The durable row is written from the named text and the packet is built once.
    assert recorded[0][0] == reply["error"]
    assert recorded[0][1].commands == ["pytest -q"]
    assert recorded[0][1].facts_failed is False


def test_names_are_deduplicated_over_several_failing_rows(monkeypatch):
    first = _row("tests/t.py::a", "tests/t.py::b", command="cmd one")
    second = _row("tests/t.py::b", "tests/t.py::c", command="cmd two")

    reply = _run([first, second], monkeypatch)

    assert reply["failed_tests"] == ["tests/t.py::a", "tests/t.py::b", "tests/t.py::c"]
    named = reply["error"].partition(":failed_tests=")[2].partition(":stdout=")[0]
    assert named == "tests/t.py::a,tests/t.py::b,tests/t.py::c"


def test_the_list_is_capped_at_twenty_and_the_omitted_count_is_exact():
    result = {"ok": False, "error": _FULL_ERROR}
    packet = {"failing": [{"command": "c", "failing_nodeids": [f"t.py::t{n}" for n in range(25)]}]}

    cause._name_failed_tests(result, cause._packet_nodeids(packet))

    assert result["failed_tests"] == [f"t.py::t{n}" for n in range(20)]
    assert result["failed_tests_omitted"] == 5
    named = result["error"].partition(":failed_tests=")[2].partition(":stdout=")[0]
    assert named.split(",") == result["failed_tests"][:5]


def test_exactly_twenty_names_omit_nothing():
    result = {"ok": False, "error": _FULL_ERROR}

    cause._name_failed_tests(result, [f"t.py::t{n}" for n in range(20)])

    assert len(result["failed_tests"]) == 20
    assert "failed_tests_omitted" not in result


def test_error_names_are_bounded_in_count_and_length():
    long_ids = [f"tests/{'d' * 150}.py::test_{n}" for n in range(8)]

    error = cause._named_error(_FULL_ERROR, long_ids)

    named = error.partition(":failed_tests=")[2].partition(":stdout=")[0]
    assert 1 <= len(named.split(",")) <= 5
    assert len(named) <= 600
    assert error.startswith(_ERROR + ":failed_tests=")


def test_no_failing_test_leaves_the_reply_byte_identical(monkeypatch):
    reply = _run([{"command": "pytest -q", "returncode": 1}], monkeypatch)

    assert json.dumps(reply, sort_keys=True) == json.dumps(_PLAIN_REPLY, sort_keys=True)


@pytest.mark.parametrize(
    "error",
    [
        "promotion_merge_conflict:src/x.py:conflicts=1:stdout=zz",
        'revalidation_failed:neighbour_tests_failed:{"tests": []}:stdout=zz',
        "revalidation_failed:combined_tree_quality_failed:x:stdout=zz",
    ],
)
def test_other_refusal_texts_are_never_rewritten(error, monkeypatch):
    reply = _run([_row("tests/test_a.py::test_x")], monkeypatch, error=error)

    assert reply["error"] == error
    assert reply["failed_tests"] == ["tests/test_a.py::test_x"]


def test_an_error_without_a_stream_part_is_unchanged_but_still_lists_the_tests(monkeypatch):
    reply = _run([_row("tests/test_a.py::test_x")], monkeypatch, error=_ERROR)

    assert reply["error"] == _ERROR
    assert reply["failed_tests"] == ["tests/test_a.py::test_x"]


def test_a_raising_packet_builder_is_a_warning_and_leaves_the_reply(monkeypatch, caplog):
    def boom(*_a, **_k):
        raise RuntimeError("packet exploded")

    monkeypatch.setattr(validation_failed_packet, "packet_from_evidence", boom)
    recorded: list = []
    with caplog.at_level(logging.WARNING, logger="aiworkhub.accept_failure_cause"):
        reply = _run([_row("tests/test_a.py::test_x")], monkeypatch, recorded=recorded)

    assert reply == _PLAIN_REPLY
    assert "RuntimeError" in caplog.text
    assert recorded[0][1].commands is None
    assert recorded[0][1].facts_failed is True


def test_waiting_for_the_host_validation_is_not_recorded_as_a_failed_accept(monkeypatch):
    """NF-2026-03217: 762 of about 950 recorded failures were this wait."""
    recorded: list = []

    for wait in ("host_validation_pending", "host_stage_version_skew:0.1.1@schema1:0.1.2@schema1"):
        reply = _run(None, monkeypatch, error=wait, recorded=recorded)
        assert reply["error"] == wait
    assert recorded == []

    _run(None, monkeypatch, error="host_validation_stage_failed", recorded=recorded)
    assert [error for error, _results in recorded] == ["host_validation_stage_failed"]


def test_a_successful_accept_is_untouched():
    accept = cause.record_accept_failures(
        lambda self, request_id, task_id, **_kw: {"ok": True, cause.PRIVATE_RESULTS_KEY: [_row("a::b")]}
    )

    assert accept(SimpleNamespace(repo=Path(".")), _REQUEST, "T") == {"ok": True}


def test_node_reason_keeps_a_bracketed_parametrize_id_whole():
    from aiworkhub.neighbour_evidence import _node_reasons

    node = "tests/x.py::test_a[a - b]"
    row = {"pytest_failure_digest": {"failures": [{"test": node, "message": "boom"}]}}
    assert _node_reasons([row], [node]) == {node: "boom"}
