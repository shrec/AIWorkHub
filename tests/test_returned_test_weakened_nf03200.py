"""NF-2026-03200: a returned card whose rework weakened the test that returned it.

Measured case: commit 384d7bbc flipped an assertion on a rerun counter after the
card was returned by that very test; the suite was green and the clean lane
would have accepted it. Reproduced here as a pure guard check plus the lane's
eligibility, which must refuse and name the test file.
"""

from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    auto_accept_lane as lane,
    completion_inbox,
    returned_test_guard as guard,
    task_store,
    validation_auto_rework,
)

_FILE = "tests/test_reuse.py"
_BASE = """import pytest


def test_forced_snapshot_reruns():
    result = run(force=True)
    assert result.reruns == 1
    assert result.commands == ["a"]


def test_other():
    assert 1 == 1


class TestSuite:
    def test_method(self):
        self.assertEqual(run(), 2)

    def test_second(self):
        with pytest.raises(ValueError):
            run()
"""
# The measured case: the counter assertion replaced by its opposite.
_WEAKENED = _BASE.replace("assert result.reruns == 1", "assert result.reruns == 0")
_CARD: dict[str, Any] = {"task_id": "T", "review_feedback": {"instruction": "fix"}}


def _returns(*nodeids: str) -> list[dict[str, Any]]:
    tail = "".join(f"FAILED {nodeid} - AssertionError\n" for nodeid in nodeids)
    row = {"command": "python -m pytest -q", "returncode": 1, "stdout_tail": tail}
    return [{"request_id": "r1", "evidence": {"validation": [row]}}]


def _check(candidate: Any, *nodeids: str, base: Any = _BASE, card: Any = _CARD) -> dict[str, Any]:
    return guard.changed_returned_tests(
        card, {_FILE: base}, {_FILE: candidate}, returns=_returns(*(nodeids or (f"{_FILE}::test_forced_snapshot_reruns",)))
    )


def _packet(**extra: Any) -> dict[str, Any]:
    return {
        "ok": True,
        "gates": {"quality_gate_passed": True, "worker_mcp_gate": {"present": True, "satisfied": True}},
        "review": {"lenses": [{"lens": "correctness", "selected": True, "usable": True, "finding_count": 0}],
                   "findings": []},
        "accept_preview": {"evaluated": True, "blocked": False, "blockers": []},
        "risk": {"effective_tier": "low"},
        "diff": {"changed_paths": [_FILE], "changed_path_count": 1},
        lane.PACKET_AUTO_SCOPE_TESTS: [],
        **extra,
    }


# --- the measured case -------------------------------------------------------


def test_the_measured_case_is_red_without_the_guard_and_refused_with_it() -> None:
    section = _check(_WEAKENED)
    assert section["state"] == guard.STATE_CHANGED
    (finding,) = section["findings"]
    assert finding["test_id"] == f"{_FILE}::test_forced_snapshot_reruns"
    assert finding["change"] == guard.CHANGE_CHANGED
    assert finding["base_line"] == "L6: assert result.reruns == 1"
    assert finding["candidate_line"] == "L6: assert result.reruns == 0"
    # Without the guard the packet is clean; with it the lane refuses and names the file.
    assert lane.eligibility(_packet()) == (True, [])
    eligible, reasons = lane.eligibility(_packet(**{lane.PACKET_RETURNED_TEST_GUARD: section}))
    assert eligible is False
    assert reasons == [f"{lane.REASON_RETURNED_TEST_CHANGED}:{finding['test_id']}"]
    assert _FILE in reasons[0]
    assert lane.REASON_RETURNED_TEST_CHANGED in lane.ELIGIBILITY_REASONS


def test_a_removed_assertion_pairs_with_an_empty_candidate_line() -> None:
    section = _check(_BASE.replace('    assert result.commands == ["a"]\n', ""))
    (finding,) = section["findings"]
    assert finding["change"] == guard.CHANGE_REMOVED
    assert finding["candidate_line"] == "" and "commands" in finding["base_line"]


# --- what stays eligible ------------------------------------------------------


@pytest.mark.parametrize("candidate", [
    _BASE,  # product code only: the test file is untouched
    _BASE.replace("    assert result.reruns == 1\n", "    assert result.reruns == 1\n    assert result.extra\n"),
    _BASE.replace("assert result.reruns == 1", "assert    result.reruns   ==   1"),  # formatting only
], ids=["unchanged", "added_assertion", "formatting_only"])
def test_additions_and_unchanged_assertions_are_clean(candidate: str) -> None:
    assert _check(candidate)["state"] == guard.STATE_CLEAR


def test_reordering_assertions_is_not_a_change() -> None:
    swapped = _BASE.replace(
        '    assert result.reruns == 1\n    assert result.commands == ["a"]\n',
        '    assert result.commands == ["a"]\n    assert result.reruns == 1\n',
    )
    assert _check(swapped)["state"] == guard.STATE_CLEAR


def test_only_the_named_tests_are_compared() -> None:
    edited = _BASE.replace("assert 1 == 1", "assert True")
    assert _check(edited)["state"] == guard.STATE_CLEAR
    assert _check(edited, f"{_FILE}::test_other")["state"] == guard.STATE_CHANGED


def test_a_test_file_the_card_created_is_free() -> None:
    section = guard.changed_returned_tests(
        _CARD, {}, {_FILE: _WEAKENED}, returns=_returns(f"{_FILE}::test_forced_snapshot_reruns")
    )
    assert section["state"] == guard.STATE_CLEAR


def test_a_test_the_card_added_to_an_existing_file_is_free() -> None:
    candidate = _BASE + "\n\ndef test_new():\n    assert 1\n"
    assert _check(candidate, f"{_FILE}::test_new")["state"] == guard.STATE_CLEAR


def test_a_card_whose_returns_name_no_test_has_nothing_to_compare() -> None:
    section = guard.changed_returned_tests(_CARD, {}, {}, returns=[{"request_id": "r", "evidence": {}}])
    assert section["state"] == guard.STATE_CLEAR and section["returned_test_count"] == 0


# --- which tests an id names --------------------------------------------------


def test_a_file_level_id_covers_every_test_of_the_file() -> None:
    edited = _BASE.replace("assert 1 == 1", "assert True").replace("run(), 2", "run(), 3")
    section = _check(edited, _FILE)
    assert sorted(row["test_id"] for row in section["findings"]) == [
        f"{_FILE}::TestSuite::test_method", f"{_FILE}::test_other",
    ]


def test_class_and_method_ids_and_parameter_suffixes() -> None:
    edited = _BASE.replace("run(), 2", "run(), 3")
    assert _check(edited, f"{_FILE}::TestSuite::test_method[a-b]")["state"] == guard.STATE_CHANGED
    assert _check(edited, f"{_FILE}::TestSuite")["state"] == guard.STATE_CHANGED
    assert _check(edited, f"{_FILE}::TestSuite::test_second")["state"] == guard.STATE_CLEAR


def test_a_raises_context_counts_as_an_assertion() -> None:
    section = _check(_BASE.replace("pytest.raises(ValueError)", "pytest.raises(Exception)"),
                     f"{_FILE}::TestSuite::test_second")
    assert section["state"] == guard.STATE_CHANGED
    assert "pytest.raises(ValueError)" in section["findings"][0]["base_line"]


def test_the_card_may_also_name_ids_in_its_own_terminal_failure() -> None:
    card = {**_CARD, "terminal_failure": {"evidence": _returns(f"{_FILE}::test_other")[0]["evidence"]}}
    section = guard.changed_returned_tests(card, {_FILE: _BASE}, {_FILE: _BASE.replace("1 == 1", "True")})
    assert section["state"] == guard.STATE_CHANGED


def test_ids_of_neighbour_failures_are_read_too() -> None:
    returns = [{"request_id": "r", "evidence": {"quality_gate": {"full_validation_snapshot": {
        "neighbour_tests": {"failed": [f"{_FILE}::test_other"]}}}}}]
    section = guard.changed_returned_tests(
        _CARD, {_FILE: _BASE}, {_FILE: _BASE.replace("1 == 1", "True")}, returns=returns
    )
    assert section["state"] == guard.STATE_CHANGED


# --- parametrize values -------------------------------------------------------

_PARAM = "import pytest\n\n\n@pytest.mark.parametrize('n', [1, 2])\ndef test_p(n):\n    assert n\n"


def test_parametrize_values_feed_the_assertions() -> None:
    ids = (f"{_FILE}::test_p",)
    grown = _PARAM.replace("[1, 2]", "[1, 2, 3]")
    shrunk = _PARAM.replace("[1, 2]", "[1]")
    assert _check(grown, *ids, base=_PARAM)["state"] == guard.STATE_CLEAR
    section = _check(shrunk, *ids, base=_PARAM)
    assert section["state"] == guard.STATE_CHANGED
    assert "param" in section["findings"][0]["base_line"] and section["findings"][0]["candidate_line"] == ""


# --- removed tests and skips --------------------------------------------------


def test_a_removed_or_renamed_test_is_changed() -> None:
    renamed = _BASE.replace("def test_forced_snapshot_reruns", "def test_forced_snapshot_reruns_v2")
    (finding,) = _check(renamed)["findings"]
    assert finding["change"] == guard.CHANGE_TEST_REMOVED
    assert finding["candidate_line"] == "" and "def test_forced_snapshot_reruns" in finding["base_line"]
    assert _check(None)["state"] == guard.STATE_CHANGED  # the whole file deleted


@pytest.mark.parametrize("edit", [
    lambda text: text.replace("def test_forced", '@pytest.mark.skip(reason="x")\ndef test_forced'),
    lambda text: text.replace("def test_forced", "@pytest.mark.xfail\ndef test_forced"),
    lambda text: text.replace("    result = run(force=True)", '    pytest.skip("later")\n    result = run(force=True)'),
    lambda text: text + "\npytestmark = [pytest.mark.skipif(True, reason='x')]\n",
], ids=["skip", "xfail", "body_skip", "module_pytestmark"])
def test_a_newly_added_skip_is_changed(edit: Any) -> None:
    section = _check(edit(_BASE))
    assert section["state"] == guard.STATE_CHANGED
    assert {row["change"] for row in section["findings"]} == {guard.CHANGE_SKIP_ADDED}


def test_an_existing_skip_is_not_new() -> None:
    skipped = _BASE.replace("def test_forced", '@pytest.mark.skip(reason="x")\ndef test_forced')
    assert _check(skipped, base=skipped)["state"] == guard.STATE_CLEAR


# --- unknown is never clean ---------------------------------------------------


def _raising(path: str) -> str:
    raise OSError("unreadable")


@pytest.mark.parametrize("base,candidate,reason", [
    (_raising, _BASE, "base_unreadable"),
    (_BASE, _raising, "candidate_unreadable"),
    (_BASE, "def test_x(:\n", "candidate_unparsable"),
    ("def test_x(:\n", _BASE, "base_unparsable"),
    (_BASE, b"bytes", "candidate_unreadable"),
])
def test_unreadable_or_unparsable_input_is_unavailable_and_refused(base: Any, candidate: Any, reason: str) -> None:
    section = guard.changed_returned_tests(
        _CARD, base if callable(base) else {_FILE: base},
        candidate if callable(candidate) else {_FILE: candidate},
        returns=_returns(f"{_FILE}::test_forced_snapshot_reruns"),
    )
    assert section["state"] == guard.STATE_UNAVAILABLE
    assert section["reason"].startswith(reason)
    eligible, reasons = lane.eligibility(_packet(**{lane.PACKET_RETURNED_TEST_GUARD: section}))
    assert eligible is False and reasons[0].startswith(f"{lane.REASON_RETURNED_TEST_CHANGED}:unavailable:")


def test_an_unsafe_test_path_is_unavailable() -> None:
    section = guard.changed_returned_tests(
        _CARD, {}, {}, returns=_returns("../outside/test_x.py::test_a", "C:/x/test_y.py::test_a")
    )
    assert section["state"] == guard.STATE_UNAVAILABLE and section["reason"].startswith("unsafe_test_path")


def test_a_malformed_section_refuses_and_a_clear_one_does_not() -> None:
    for section in ("garbage", {"state": "mystery"}, {"state": guard.STATE_UNAVAILABLE}):
        eligible, reasons = lane.eligibility(_packet(**{lane.PACKET_RETURNED_TEST_GUARD: section}))
        assert eligible is False and reasons[0].startswith(lane.REASON_RETURNED_TEST_CHANGED + ":unavailable:")
    clear = {"state": guard.STATE_CLEAR}
    assert lane.eligibility(_packet(**{lane.PACKET_RETURNED_TEST_GUARD: clear})) == (True, [])


# --- gathering ------------------------------------------------------------------


def _boom(*_a: Any, **_k: Any) -> Any:
    raise AssertionError("a card that was never returned must read nothing")


def test_a_card_that_was_never_returned_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guard, "_returned_outcomes", _boom)
    monkeypatch.setattr(guard, "_Readers", _boom)
    assert guard.returned_test_section(Path("."), {"task_id": "T"}) is None
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: {"task_id": "T"})
    assert lane.returned_test_packet_facts(types.SimpleNamespace(repo=Path(".")), "T") == {}


@pytest.mark.parametrize("history", [OSError("db"), []])
def test_an_unreadable_or_empty_reject_history_refuses(monkeypatch: pytest.MonkeyPatch, history: Any) -> None:
    def reject_history(repo: Any, task_id: str) -> Any:
        if isinstance(history, Exception):
            raise history
        return history

    monkeypatch.setattr(validation_auto_rework, "_reject_history", reject_history)
    section = guard.returned_test_section(Path("."), _CARD)
    assert section is not None and section["state"] == guard.STATE_UNAVAILABLE
    assert section["reason"].startswith("history_unreadable")


class _FakeReaders:
    def __init__(self, repo: Any, card: Any) -> None:
        pass

    def base(self, rel: str) -> str | None:
        return _BASE

    def candidate(self, rel: str) -> str | None:
        return _WEAKENED


def test_the_lane_fact_carries_the_section_for_a_returned_card(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guard, "_returned_outcomes", lambda repo, task_id, *_a: _returns(f"{_FILE}::test_forced_snapshot_reruns"))
    monkeypatch.setattr(guard, "_Readers", _FakeReaders)
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: dict(_CARD))
    facts = lane.returned_test_packet_facts(types.SimpleNamespace(repo=Path(".")), "T")
    assert facts[lane.PACKET_RETURNED_TEST_GUARD]["state"] == guard.STATE_CHANGED
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: (_ for _ in ()).throw(OSError("db")))
    assert lane.returned_test_packet_facts(types.SimpleNamespace(repo=Path(".")), "T") == {}


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return done.stdout.strip()


def test_the_readers_read_the_base_blob_and_the_contained_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / _FILE).write_text(_BASE, encoding="utf-8", newline="\n")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "base")
    oid = _git(repo, "rev-parse", "HEAD")
    worktree = tmp_path / "wt"
    (worktree / "tests").mkdir(parents=True)
    (worktree / _FILE).write_text(_WEAKENED, encoding="utf-8", newline="\n")
    (worktree / "tests" / "test_new.py").write_text("def test_n():\n    assert 1\n", encoding="utf-8")
    from aiworkhub import worker_workspace

    def _from_metadata(cls: object, meta: object) -> types.SimpleNamespace:
        if not meta:  # a card that records no workspace has nothing to read
            raise ValueError("workspace_unrecorded")
        return types.SimpleNamespace(base_oid=oid, path=str(worktree))

    monkeypatch.setattr(worker_workspace.WorkerWorkspace, "from_metadata", classmethod(_from_metadata))
    card = {**_CARD, "terminal_review": {"evidence": {"workspace": {"any": "thing"}}}}
    readers = guard._Readers(repo, card)
    assert readers.base(_FILE) == _BASE
    assert readers.base("tests/test_new.py") is None  # created by the card
    assert readers.candidate(_FILE) == _WEAKENED
    assert readers.candidate("tests/test_gone.py") is None
    with pytest.raises(OSError):
        readers.candidate("../escape.py")
    monkeypatch.setattr(guard, "_returned_outcomes", lambda r, t, *_a: _returns(f"{_FILE}::test_forced_snapshot_reruns"))
    section = guard.returned_test_section(repo, card)
    assert section is not None and section["state"] == guard.STATE_CHANGED
    # A workspace the card does not record is unavailable, never clean.
    broken = guard.returned_test_section(repo, _CARD)
    assert broken is not None and broken["state"] == guard.STATE_UNAVAILABLE


# --- the manager's packet -------------------------------------------------------


def test_the_manager_packet_section_shows_both_lines_and_only_when_non_empty() -> None:
    section = _check(_WEAKENED)
    shown = completion_inbox._packet_returned_test_guard(section)
    assert shown is not None
    (row,) = shown["findings"]
    assert row["test_id"] == f"{_FILE}::test_forced_snapshot_reruns"
    assert row["base_line"] == "L6: assert result.reruns == 1"
    assert row["candidate_line"] == "L6: assert result.reruns == 0"
    assert shown["state"] == guard.STATE_CHANGED and shown["finding_count"] == 1
    assert completion_inbox._packet_returned_test_guard(_check(_BASE)) is None
    assert completion_inbox._packet_returned_test_guard(None) is None
    unavailable = completion_inbox._packet_returned_test_guard(guard.unavailable_section("x" * 900))
    assert unavailable is not None and len(unavailable["reason"]) <= 200


def test_the_managers_own_packet_call_carries_the_section(monkeypatch: pytest.MonkeyPatch) -> None:
    from aiworkhub import process_launcher, server

    seen: dict[str, Any] = {}
    manager = types.SimpleNamespace(repo=Path("."), accept_preview=lambda *_a, **_k: {})
    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
    monkeypatch.setattr(guard, "_returned_outcomes", lambda repo, task_id, *_a: _returns(f"{_FILE}::test_forced_snapshot_reruns"))
    monkeypatch.setattr(guard, "_Readers", _FakeReaders)
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: dict(_CARD))
    monkeypatch.setattr(completion_inbox, "review_packet", lambda _rid, **facts: seen.update(facts))
    server._review_packet_one("r", "T", 90_000)
    assert seen[lane.PACKET_RETURNED_TEST_GUARD]["state"] == guard.STATE_CHANGED


def test_the_section_is_bounded() -> None:
    many = "".join(f"def test_{i}():\n    assert {i} == {i}\n\n\n" for i in range(40))
    weakened = many.replace(" == ", " != ")
    section = _check(weakened, _FILE, base=many)
    assert section["finding_count"] == 40
    assert len(section["findings"]) == guard.MAX_FINDINGS
    assert len(completion_inbox._packet_returned_test_guard(section)["findings"]) == 10
