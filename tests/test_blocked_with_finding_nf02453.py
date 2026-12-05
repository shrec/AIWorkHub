from __future__ import annotations

import ast
import json
import sqlite3
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import callback_store  # noqa: E402
from aiworkhub import process_launcher as pl  # noqa: E402
from aiworkhub import terminal_failure_classification as tfc  # noqa: E402

PREFIX = tfc.PROVIDER_NO_EFFECT
BLOCKED = f"{PREFIX}:blocked_with_finding"


def _finding(error: str, exit_code: object, stdout_path: object) -> tuple[str, str]:
    return tfc.provider_no_effect_finding(error, exit_code, stdout_path, pl._worker_result_line)


def _stdout(tmp_path: Path, result: object, *, trailing_chatter: bool = True) -> Path:
    """A claude_cli stream: chatter, then the terminal ``type: result`` row."""
    rows = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "thinking"}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": result},
    ]
    path = tmp_path / "stdout.log"
    lines = [json.dumps(row) for row in rows]
    if trailing_chatter:
        lines.append("not json")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_exit_zero_with_final_text_becomes_blocked_with_finding(tmp_path: Path) -> None:
    stdout = _stdout(tmp_path, "BLOCKED: X")

    error, text = _finding(PREFIX, 0, str(stdout))

    assert error == BLOCKED
    assert text == "BLOCKED: X"
    assert error.startswith(tfc.PROVIDER_NO_EFFECT)


def test_blocked_error_keeps_worker_failed_and_the_typed_reason() -> None:
    exc = pl.WorkspaceError(BLOCKED)

    assert pl._terminal_state_for_workspace_error(exc) == "worker_failed"
    assert tfc.workspace_error_reason(BLOCKED).render() == PREFIX
    disposition = tfc.failure_disposition_from_substatus(
        reason=BLOCKED, terminal_substatus="worker_failed"
    )
    assert disposition["cause"] == tfc.CAUSE_PROVIDER_RUNTIME_UNCLASSIFIED
    assert tfc.unclassified_reason_constants() == ()


@pytest.mark.parametrize("result", ["", "   \n", None, 7, ["BLOCKED"]])
def test_empty_or_non_text_final_result_stays_plain(tmp_path: Path, result: object) -> None:
    stdout = _stdout(tmp_path, result)

    assert _finding(PREFIX, 0, str(stdout)) == (PREFIX, "")


def test_missing_stdout_or_result_row_stays_plain(tmp_path: Path) -> None:
    no_result = tmp_path / "chatter.log"
    no_result.write_text('{"type": "assistant"}\n', encoding="utf-8")

    assert _finding(PREFIX, 0, None) == (PREFIX, "")
    assert _finding(PREFIX, 0, "") == (PREFIX, "")
    assert _finding(PREFIX, 0, str(tmp_path / "gone.log")) == (PREFIX, "")
    assert _finding(PREFIX, 0, str(no_result)) == (PREFIX, "")


@pytest.mark.parametrize("exit_code", [None, 1, 2, -9])
def test_non_zero_or_unknown_exit_never_upgrades(tmp_path: Path, exit_code: object) -> None:
    stdout = _stdout(tmp_path, "BLOCKED: X")

    assert _finding(PREFIX, exit_code, str(stdout)) == (PREFIX, "")


@pytest.mark.parametrize("error", ["no_effect", "required_output_mismatch:a", BLOCKED, ""])
def test_only_the_bare_prefix_is_upgraded(tmp_path: Path, error: str) -> None:
    stdout = _stdout(tmp_path, "BLOCKED: X")

    assert _finding(error, 0, str(stdout)) == (error, "")


def test_final_text_is_bounded_to_the_last_4kb_and_utf8_safe(tmp_path: Path) -> None:
    body = "é" * 5000  # 2 bytes each: a byte cut can land mid-character
    stdout = _stdout(tmp_path, "HEAD-" + body + "-TAIL")

    error, text = _finding(PREFIX, 0, str(stdout))

    assert error == BLOCKED
    assert len(text.encode("utf-8")) <= 4096
    assert text.endswith("-TAIL")
    assert "HEAD-" not in text
    assert "�" not in text
    text.encode("utf-8")


def test_handler_stamps_the_text_on_terminal_review_evidence() -> None:
    tree = ast.parse(Path(pl.__file__).read_text(encoding="utf-8"))
    finalizer = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_finalize_isolated_request"
    )
    source = ast.unparse(finalizer)

    assert "provider_no_effect_finding(str(exc), exit_code" in source
    assert "'worker_final_text': worker_final_text" in source
    # The raise itself is unchanged: prefix constant only, no new terminal state.
    assert "raise WorkspaceError(terminal_failure_classification.PROVIDER_NO_EFFECT)" in source


def _tasks_db(card: dict[str, object]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, card_json TEXT)")
    conn.execute("INSERT INTO tasks VALUES (?, ?)", ("T1", json.dumps(card)))
    return conn


def test_callback_member_carries_the_bounded_final_text() -> None:
    card = {"terminal_review": {"evidence": {"worker_final_text": "BLOCKED: X"}}}
    member = {"task_id": "T1", "transition": "worker_failed"}

    enriched = callback_store._member_with_worker_final_text(_tasks_db(card), member)

    assert enriched == {**member, "worker_final_text": "BLOCKED: X"}
    assert "worker_final_text" not in member


@pytest.mark.parametrize(
    "card",
    [
        {},
        {"terminal_review": None},
        {"terminal_review": {"evidence": {"error": BLOCKED}}},
        {"terminal_review": {"evidence": {"worker_final_text": "  "}}},
        {"terminal_review": {"evidence": {"worker_final_text": 5}}},
    ],
)
def test_callback_member_without_a_finding_is_unchanged(card: dict[str, object]) -> None:
    member = {"task_id": "T1", "transition": "worker_failed"}

    assert callback_store._member_with_worker_final_text(_tasks_db(card), member) == member
    assert callback_store._member_with_worker_final_text(_tasks_db(card), {"task_id": "nope"}) == {
        "task_id": "nope"
    }


def test_callback_member_survives_a_missing_tasks_table() -> None:
    conn = sqlite3.connect(":memory:")
    member = {"task_id": "T1"}

    assert callback_store._member_with_worker_final_text(conn, member) == member


def test_lone_surrogate_in_final_text_never_raises(tmp_path: Path) -> None:
    # json.dumps escapes the lone surrogate; json.loads in the reader restores it.
    stdout = _stdout(tmp_path, "BLOCKED: \ud83d X")

    error, text = _finding(PREFIX, 0, str(stdout))

    assert error == BLOCKED
    assert text.endswith(" X")
    text.encode("utf-8")
    card = {"terminal_review": {"evidence": {"worker_final_text": "BLOCKED: \ud83d X"}}}
    member = callback_store._member_with_worker_final_text(_tasks_db(card), {"task_id": "T1"})
    member["worker_final_text"].encode("utf-8")
