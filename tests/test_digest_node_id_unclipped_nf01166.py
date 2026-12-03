"""NF-2026-01166: a failing node id is an identifier, never clipped like prose.

The pytest failure digest, the completion-inbox packet re-bound and the neighbour
``_rerun_nodes`` must carry a long parametrized node id byte-for-byte; a clipped id
must never reach a rerun argv.
"""

from __future__ import annotations

from typing import Any

from aiworkhub import accept_neighbour_tests, completion_inbox, validation_runner

TEST_FILE = "tests/test_param_nf01166.py"


def _long_node_id(length: int = 513) -> str:
    head = f"{TEST_FILE}::test_preview_rejects[1"
    return head + "0" * (length - len(head) - 1) + "]"


def _stdout(node_id: str, message: str = "AssertionError: boom") -> str:
    return (
        "=========================== short test summary info ============================\n"
        f"FAILED {node_id} - {message}\n"
        "========================= 1 failed, 3 passed in 0.12s =========================\n"
    )


def _digest(node_id: str, message: str = "AssertionError: boom") -> dict[str, Any]:
    digest = validation_runner._pytest_failure_digest(_stdout(node_id, message))
    assert digest is not None
    return digest


def _selection() -> accept_neighbour_tests.NeighbourSelection:
    return accept_neighbour_tests.NeighbourSelection(tests=(TEST_FILE,), reason="", limit=10)


def _rerun(digest: Any) -> list[str]:
    rows = [{"pytest_failure_digest": digest}]
    return accept_neighbour_tests._rerun_nodes(_selection(), rows, True)


def test_long_node_id_survives_the_digest() -> None:
    node_id = _long_node_id()
    assert len(node_id) == 513
    item = _digest(node_id)["failures"][0]
    assert item["test"] == node_id
    assert "test_clipped" not in item


def test_node_id_at_the_bound_is_intact_and_past_it_is_flagged() -> None:
    bound = validation_runner.PYTEST_DIGEST_TEST_MAX_CHARS
    exact = _long_node_id(bound)
    assert _digest(exact)["failures"][0]["test"] == exact
    item = _digest(_long_node_id(bound + 50))["failures"][0]
    assert item["test_clipped"] is True
    assert len(item["test"]) == bound
    assert item["test"].endswith("...")


def test_messages_keep_the_300_char_bound() -> None:
    item = _digest(_long_node_id(), "E" * 1000)["failures"][0]
    assert len(item["message"]) == 300
    assert item["message"].endswith("...")


def test_packet_rebound_keeps_the_node_id_and_the_clipped_flag() -> None:
    node_id = _long_node_id()
    packet = completion_inbox._packet_failure_digest(_digest(node_id))
    assert packet is not None
    assert packet["failures"][0]["test"] == node_id
    assert "test_clipped" not in packet["failures"][0]

    clipped = completion_inbox._packet_failure_digest(
        _digest(_long_node_id(validation_runner.PYTEST_DIGEST_TEST_MAX_CHARS + 50))
    )
    assert clipped is not None
    assert clipped["failures"][0]["test_clipped"] is True


def test_rerun_nodes_returns_the_full_id() -> None:
    node_id = _long_node_id()
    digest = _digest(node_id)
    assert _rerun(digest) == [node_id]
    assert _rerun(completion_inbox._packet_failure_digest(digest)) == [node_id]


def test_rerun_nodes_refuses_a_clipped_id() -> None:
    clipped = _digest(_long_node_id(validation_runner.PYTEST_DIGEST_TEST_MAX_CHARS + 50))
    assert _rerun(clipped) == []
    # A digest from before the flag existed: the trailing "..." alone refuses.
    legacy_id = f"{TEST_FILE}::test_x[{'1' * 290}..."
    legacy = {
        "schema": validation_runner.PYTEST_FAILURE_DIGEST_SCHEMA,
        "failures": [{"kind": "failed", "test": legacy_id, "message": ""}],
        "totals": None,
        "omitted": 0,
    }
    assert _rerun(legacy) == []
