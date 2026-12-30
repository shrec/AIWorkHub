"""NF-2026-03402: a card continued by retry_terminal / blocked-rework recovery.

Such a card carries ``rework_predecessor`` and no reject event. Every recorded
terminal outcome of another request returned it; the request under review (the
one the card's current ``terminal_review`` names) never counts as a return.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import returned_test_guard as guard, task_store, validation_auto_rework  # noqa: E402

_FILE = "tests/test_reuse.py"
_BASE = """def test_forced():
    assert run() == 1


def test_other():
    assert run() == 2
"""
_FORCED = f"{_FILE}::test_forced"
_OTHER = f"{_FILE}::test_other"


def _outcome(request_id: str, *nodeids: str) -> dict[str, Any]:
    tail = "".join(f"FAILED {nodeid} - AssertionError\n" for nodeid in nodeids)
    row = {"command": "python -m pytest -q", "returncode": 1, "stdout_tail": tail}
    return {"request_id": request_id, "evidence": {"validation": [row]}}


def _store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[tuple[str, Any]]) -> Path:
    db = tmp_path / "state.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE task_events (event_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "task_id TEXT, event TEXT, payload_json TEXT)"
    )
    for event, payload in events:
        text = payload if isinstance(payload, str) else json.dumps(payload)
        conn.execute("INSERT INTO task_events (task_id, event, payload_json) VALUES ('T', ?, ?)", (event, text))
    conn.commit()
    conn.close()
    monkeypatch.setattr(task_store, "canonical_db_path", lambda repo: db)
    return db


def _no_rejects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(validation_auto_rework, "_reject_history", lambda repo, task_id: [])


def _readers(monkeypatch: pytest.MonkeyPatch, candidate: str) -> None:
    class _Fake:
        def __init__(self, repo: Any, card: Any) -> None:
            pass

        def base(self, rel: str) -> str | None:
            return _BASE

        def candidate(self, rel: str) -> str | None:
            return candidate

    monkeypatch.setattr(guard, "_Readers", _Fake)


def _card(**extra: Any) -> dict[str, Any]:
    return {
        "task_id": "T",
        "rework_predecessor": "r1",
        "terminal_review": {"request_id": "r2", "recorded_at": "2026-12-30T00:00:00"},
        **extra,
    }


def test_a_recovered_card_whose_candidate_leaves_the_failed_test_alone_is_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(tmp_path, monkeypatch, [("terminal_failure", _outcome("r1", _FORCED)), ("terminal_review", _outcome("r2"))])
    _no_rejects(monkeypatch)
    _readers(monkeypatch, _BASE.replace("def test_other", "def test_added():\n    assert 1\n\n\ndef test_other"))
    section = guard.returned_test_section(tmp_path, _card())
    assert section is not None and section["state"] == guard.STATE_CLEAR
    assert section["returned_test_count"] == 1


def test_a_recovered_card_that_weakened_the_failed_test_is_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(tmp_path, monkeypatch, [("terminal_failure", _outcome("r1", _FORCED)), ("terminal_review", _outcome("r2"))])
    _no_rejects(monkeypatch)
    _readers(monkeypatch, _BASE.replace("run() == 1", "run() == 0"))
    section = guard.returned_test_section(tmp_path, _card())
    assert section is not None and section["state"] == guard.STATE_CHANGED
    assert [row["test_id"] for row in section["findings"]] == [_FORCED]


def test_the_request_under_review_never_counts_as_a_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # r2 failed test_other in its own terminal outcome and in the card's terminal_failure.
    own = _outcome("r2", _OTHER)
    _store(tmp_path, monkeypatch, [("terminal_failure", _outcome("r1", _FORCED)), ("terminal_failure", own)])
    _no_rejects(monkeypatch)
    _readers(monkeypatch, _BASE.replace("run() == 2", "run() == 0"))
    section = guard.returned_test_section(tmp_path, _card(terminal_failure=own))
    assert section is not None and section["state"] == guard.STATE_CLEAR
    assert section["returned_test_count"] == 1
    assert [o["request_id"] for o in guard._returned_outcomes(tmp_path, "T", "r2")] == ["r1"]


def test_a_marker_with_no_earlier_outcome_is_unavailable_with_a_named_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(tmp_path, monkeypatch, [("terminal_review", _outcome("r2", _FORCED))])
    _no_rejects(monkeypatch)
    _readers(monkeypatch, _BASE)
    section = guard.returned_test_section(tmp_path, _card())
    assert section is not None and section["state"] == guard.STATE_UNAVAILABLE
    assert "no_earlier_outcome_for_a_returned_card" in section["reason"]


@pytest.mark.parametrize("payload", ["not json", "[1, 2]"], ids=["garbage", "not_an_object"])
def test_an_unparsable_payload_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    _store(tmp_path, monkeypatch, [("terminal_failure", payload), ("terminal_review", _outcome("r2"))])
    _no_rejects(monkeypatch)
    _readers(monkeypatch, _BASE)
    section = guard.returned_test_section(tmp_path, _card())
    assert section is not None and section["state"] == guard.STATE_UNAVAILABLE
    assert section["reason"].startswith("history_unreadable")


def test_an_unreadable_store_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task_store, "canonical_db_path", lambda repo: tmp_path / "missing" / "state.db")
    _no_rejects(monkeypatch)
    _readers(monkeypatch, _BASE)
    section = guard.returned_test_section(tmp_path, _card())
    assert section is not None and section["state"] == guard.STATE_UNAVAILABLE
    assert section["reason"].startswith("history_unreadable")


def test_a_rejected_card_still_reads_only_its_rejected_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(tmp_path, monkeypatch, [("terminal_failure", _outcome("r0", _OTHER)), ("terminal_failure", _outcome("r1", _FORCED))])
    monkeypatch.setattr(validation_auto_rework, "_reject_history", lambda repo, task_id: [{"request_id": "r1"}])
    assert [o["request_id"] for o in guard._returned_outcomes(tmp_path, "T")] == ["r1"]
    # No readable request under review: today's reject-only set and its raise.
    monkeypatch.setattr(validation_auto_rework, "_reject_history", lambda repo, task_id: [])
    with pytest.raises(ValueError, match="reject_history_empty_for_a_returned_card"):
        guard._returned_outcomes(tmp_path, "T")
    card = {"task_id": "T", "review_feedback": {"instruction": "fix"}}
    section = guard.returned_test_section(tmp_path, card)
    assert section is not None and section["state"] == guard.STATE_UNAVAILABLE
    assert "reject_history_empty_for_a_returned_card" in section["reason"]
