"""NF-2026-03198: an automatic return whose failing tests are all wall_clock_bound is rerun alone.

An automatic return reruns only when every failing node carries the marker. An unmarked
node, an unreadable or unparsable file, or any refusal leaves the automatic return exactly
as it is today, with no rerun.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import conftest
from test_load_flake_isolation_rerun_nf02718 import (  # noqa: F401 -- fixtures and owner helpers
    _FILE,
    _NODES,
    _REQ,
    _TASK,
    _evidence,
    _finalize,
    _record,
    _red_row,
    card,
    execution,
    history,
    launcher,
)
from aiworkhub import load_flake_rerun as flake, validation_auto_rework as auto  # noqa: E402
from aiworkhub.accept_neighbour_tests import MAX_FLAKY_RERUN_NODES  # noqa: E402

_MARKED = (
    "import pytest\n\n"
    "@pytest.mark.wall_clock_bound\ndef test_a():\n    pass\n\n\n"
    "@pytest.mark.wall_clock_bound\ndef test_b():\n    pass\n"
)
_ONE_UNMARKED = (
    "import pytest\n\n"
    "@pytest.mark.wall_clock_bound\ndef test_a():\n    pass\n\n\n"
    "def test_b():\n    pass\n"
)
_CLASS_NODES = [f"{_FILE}::Suite::test_a", f"{_FILE}::Suite::test_b[x-1]"]
_CLASS_MARKED = (
    "import pytest\n\n@pytest.mark.wall_clock_bound\nclass Suite:\n"
    "    def test_a(self):\n        pass\n\n    def test_b(self):\n        pass\n"
)
_CALLED = (
    "import pytest\n\n"
    "@pytest.mark.wall_clock_bound(reason='deadline')\ndef test_a():\n    pass\n\n\n"
    "@pytest.mark.wall_clock_bound(reason='deadline')\ndef test_b():\n    pass\n"
)
_MODULE_SINGLE = (
    "import pytest\n\npytestmark = pytest.mark.wall_clock_bound\n\n\n"
    "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n"
)
_MODULE_LIST = (
    "import pytest\n\npytestmark = [pytest.mark.slow, pytest.mark.wall_clock_bound]\n\n\n"
    "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n"
)
_BARE_NAME = (
    "from pytest import mark\n\n\n@mark.wall_clock_bound\ndef test_a():\n    pass\n\n\n"
    "@mark.wall_clock_bound\ndef test_b():\n    pass\n"
)
_OTHER_MARK = (
    "import pytest\n\n@pytest.mark.wall_clock\ndef test_a():\n    pass\n\n\n"
    "@pytest.mark.wall_clock\ndef test_b():\n    pass\n"
)
_UNPARSABLE = "import pytest\n\n@pytest.mark.wall_clock_bound\ndef test_a(:\n"


def _write_test(root: Path, text: str, rel: str = _FILE) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _auto_return(card: dict[str, Any]) -> None:
    """A card whose allowed writes include the failing test file, so the hold is an automatic return."""
    card["allowed_writes"] = ["src/x.py", _FILE]


def _reader(source: str | None):
    return lambda rel: source if rel == _FILE else None


@pytest.mark.parametrize(("source", "nodes", "marked"), [
    pytest.param(_MARKED, _NODES, True, id="function"),
    pytest.param(_CALLED, _NODES, True, id="called-form"),
    pytest.param(_CLASS_MARKED, _CLASS_NODES, True, id="class"),
    pytest.param(_MODULE_SINGLE, _NODES, True, id="module-single"),
    pytest.param(_MODULE_LIST, _NODES, True, id="module-list"),
    pytest.param(_ONE_UNMARKED, _NODES, False, id="one-unmarked"),
    pytest.param(_BARE_NAME, _NODES, False, id="bare-mark-name-not-pytest"),
    pytest.param(_OTHER_MARK, _NODES, False, id="other-marker"),
    pytest.param(_MARKED, [f"{_FILE}::test_missing"], False, id="unknown-test"),
    pytest.param(_UNPARSABLE, _NODES, False, id="unparsable"),
    pytest.param(None, _NODES, False, id="unreadable"),
])
def test_the_marker_is_read_by_ast_from_the_test_source(source, nodes, marked) -> None:
    assert flake.wall_clock_bound_verdict(nodes, _reader(source)) is marked


def test_the_marker_name_is_the_one_conftest_defines() -> None:
    assert flake.WALL_CLOCK_BOUND_MARKER == conftest.WALL_CLOCK_BOUND_MARKER


def test_a_changed_test_is_read_from_its_worktree_and_an_unchanged_one_from_the_repo(tmp_path: Path) -> None:
    _write_test(tmp_path, _ONE_UNMARKED)
    _write_test(tmp_path / "wt", _MARKED)
    evidence = _evidence(tmp_path)
    assert flake.candidate_test_source(evidence)(_FILE) == _ONE_UNMARKED
    evidence["changed_path_hashes"] = {_FILE: "b" * 64}
    assert flake.candidate_test_source(evidence)(_FILE) == _MARKED


def test_a_marked_automatic_return_that_is_green_alone_is_replayed_once(
    launcher: Any, card: dict[str, Any], history: list, execution: dict[str, Any], tmp_path: Path,
) -> None:
    _auto_return(card)
    _write_test(tmp_path, _MARKED)
    receipt = _finalize(card, tmp_path, _evidence(tmp_path))
    assert receipt["state"] == "load_flake_replay_started"
    assert receipt["classification"] == "load_sensitive_flake"
    assert len(launcher.runs) == 1
    assert execution["rejects"] == [(_TASK, _REQ, "validation_environment")]


def test_one_unmarked_failing_node_keeps_todays_automatic_return_with_no_rerun(
    monkeypatch: pytest.MonkeyPatch, launcher: Any, card: dict[str, Any], history: list, tmp_path: Path,
) -> None:
    _auto_return(card)
    _write_test(tmp_path, _ONE_UNMARKED)
    evidence = _evidence(tmp_path)
    record = _record(tmp_path, evidence)
    with monkeypatch.context() as patch:
        patch.setattr(auto, "_with_isolated_rerun", lambda repo, meta, ev, rec, events: rec)
        today = _record(tmp_path, evidence)
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert "isolated_rerun" not in record
    assert json.dumps(record) == json.dumps(today)
    assert launcher.runs == []


def test_a_missing_test_file_keeps_the_automatic_return_with_no_rerun(
    launcher: Any, card: dict[str, Any], history: list, tmp_path: Path,
) -> None:
    _auto_return(card)
    record = _record(tmp_path, _evidence(tmp_path))
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert "isolated_rerun" not in record
    assert launcher.runs == []


def test_a_marked_automatic_return_still_red_alone_keeps_the_return_and_records_the_rerun(
    launcher: Any, card: dict[str, Any], history: list, tmp_path: Path,
) -> None:
    _auto_return(card)
    _write_test(tmp_path, _MARKED)
    launcher.still_red = [_NODES[1]]
    record = _record(tmp_path, _evidence(tmp_path))
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert record["isolated_rerun"]["outcome"] == flake.ISOLATED_FAILED
    assert len(launcher.runs) == 1


def test_a_marked_automatic_return_without_a_verdict_keeps_the_return_and_records_why(
    launcher: Any, card: dict[str, Any], history: list, tmp_path: Path,
) -> None:
    _auto_return(card)
    _write_test(tmp_path, _MARKED)
    launcher.raises = OSError("sandbox died")
    record = _record(tmp_path, _evidence(tmp_path))
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert record["isolated_rerun"]["outcome"] == flake.NOT_RUN
    assert record["isolated_rerun"]["reason"] == "rerun_raised:OSError"
    assert launcher.cleanups == [tmp_path / "combined"]


def test_the_validation_only_replay_guard_still_applies(
    launcher: Any, card: dict[str, Any], history: list, tmp_path: Path,
) -> None:
    _auto_return(card)
    _write_test(tmp_path, _MARKED)
    record = _record(tmp_path, _evidence(tmp_path), execution_mode="validation_only_replay")
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert record["isolated_rerun"]["reason"] == "request_is_validation_only_replay"
    assert launcher.runs == []


def test_the_spent_replay_guard_still_applies(
    monkeypatch: pytest.MonkeyPatch, launcher: Any, card: dict[str, Any], history: list, tmp_path: Path,
) -> None:
    class _Spent:
        def __contains__(self, _: object) -> bool:
            return True

    _auto_return(card)
    _write_test(tmp_path, _MARKED)
    monkeypatch.setattr(auto, "load_flake_replays", lambda events: _Spent())
    record = _record(tmp_path, _evidence(tmp_path))
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert record["isolated_rerun"]["reason"] == "load_flake_replay_already_spent"
    assert launcher.runs == []


def test_the_node_maximum_still_applies_and_keeps_the_return(
    launcher: Any, card: dict[str, Any], history: list, tmp_path: Path,
) -> None:
    _auto_return(card)
    nodes = [f"{_FILE}::test_{index}" for index in range(MAX_FLAKY_RERUN_NODES + 1)]
    assert flake._node_refusal(nodes).startswith("over_max_nodes")
    record = _record(tmp_path, _evidence(tmp_path, _red_row(nodes)))
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert "isolated_rerun" not in record
    assert launcher.runs == []


def test_a_manager_hold_reruns_without_any_marker(
    launcher: Any, card: dict[str, Any], history: list, tmp_path: Path,
) -> None:
    record = _record(tmp_path, _evidence(tmp_path))
    assert record["decision"] == auto.DECISION_LOAD_FLAKE_REPLAY
    assert len(launcher.runs) == 1
