"""NF-2026-03270: the recipe gate judges commands, not heredoc text or script text.

(a) Words inside a heredoc body are data fed to a program, not a hand command.
(b) A python/node script under ``.scratch/`` run on an indexed file or glob gets
    one advisory hint (Source Graph ``lines`` / ``bodygrep``), logged under its
    own class; never a denial, and silent without a readable index database.
"""

from __future__ import annotations

import io
import json
import sqlite3
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import source_graph, tool_guard_hook  # noqa: E402

GATE_REL = Path(*tool_guard_hook.RECIPE_GATE_HAND_COMMANDS_PARTS)
_MARKER = "CREATE TABLE IF NOT EXISTS entities"
_DDL = source_graph.SCHEMA.split(_MARKER)[0]
_INDEXED = "src/aiworkhub/core.py"
_SCRIPT = ".scratch/s/lines.py"


@pytest.fixture(autouse=True)
def _marker_outside_pytest_tmp(monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker's pytest basetemp sits below the worktrees folder; keep it from reading as one."""

    monkeypatch.setattr(
        tool_guard_hook, "_REQUEST_WORKTREE_PARTS", (".aiworkhub", "runtime", "worktrees-under-test")
    )


def _publish(root: Path, rows: dict[str, str]) -> Path:
    db = root.joinpath(*tool_guard_hook.SOURCE_GRAPH_DB_PARTS)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript(_DDL)
        build = {"build_revision": "test", "finished_at": "2026-11-05T00:00:00Z", "files_seen": len(rows)}
        conn.execute("INSERT INTO meta(key, value) VALUES ('last_build', ?)", (json.dumps(build),))
        conn.executemany(
            "INSERT INTO files(file_path, language, status, source_hash, indexed_at, build_revision)"
            " VALUES (?, 'python', ?, 'h', '2026-11-05T00:00:00Z', 'test')",
            sorted(rows.items()),
        )
        conn.commit()
    finally:
        conn.close()
    return db


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for rel in (
        _INDEXED,
        "src/aiworkhub/other.py",
        _SCRIPT,
        ".scratch/s/report.py",
        ".scratch/s/read.js",
        "scripts/manager_semantic_edit.py",
        "tools/lines.py",
        "notes.txt",
    ):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n", encoding="utf-8")
    (root / ".aiworkhub").mkdir(exist_ok=True)
    root = root.resolve()
    _publish(root, {_INDEXED: "ok", "src/aiworkhub/other.py": "unindexed", "tools/lines.py": "ok"})
    return root


def _run_hook(root: Path, monkeypatch: pytest.MonkeyPatch, command: str, tool: str = "Bash") -> None:
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    payload = {
        "session_id": "session-gate",
        "transcript_path": str(root.parent / "transcript.jsonl"),
        "cwd": str(root),
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": {"command": command},
    }
    raw = json.dumps(payload).encode("utf-8")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8"))
    assert tool_guard_hook.main([]) == 0


def _rows(root: Path) -> list[dict[str, str]]:
    path = root / GATE_REL
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _scratch(root: Path, command: str, tool: str = "Bash") -> tuple[str, str] | None:
    return tool_guard_hook.scratch_reader_match(tool, {"command": command}, root, root)


# --- (a) heredoc bodies -------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "cat <<EOF\npytest -q\nEOF",
        "python - <<'PY'\nprint('task_queue.sqlite task_events')\nPY",
        "cat <<-EOF\n\tcost_usd validation.json\n\tEOF\n",
        "cat > notes.md <<EOF\nps aux\nkill -0 42\nEOF",
        "cat <<EOF\npytest -q",  # no delimiter: the body runs to the end
        "cat <<A <<B\npytest\nA\nps aux\nB",
    ],
    ids=["pytest", "python_stdin", "tab_strip", "redirected", "unterminated", "two_heredocs"],
)
def test_words_only_in_a_heredoc_body_are_no_hand_command(command: str) -> None:
    assert tool_guard_hook.hand_command_match("Bash", {"command": command}) is None


@pytest.mark.parametrize(
    ("command", "class_id"),
    [
        ("cat <<EOF\nx\nEOF\npytest -q", "adhoc_pytest"),
        ("cat <<'EOF'\nx\nEOF\n\nps aux", "process_liveness"),
        ("sqlite3 .aiworkhub/tasking/task_queue.sqlite <<SQL\nselect 1;\nSQL", "task_queue_read"),
        ("pytest -q <<EOF\nx\nEOF", "adhoc_pytest"),
        ("cat <<A <<B\nx\nA\ny\nB\nps aux", "process_liveness"),
        ("cat <<EOF\npytest\nEOF\ncat validation.json", "attempt_validation_read"),
    ],
)
def test_a_hand_command_outside_the_heredoc_body_still_matches(command: str, class_id: str) -> None:
    match = tool_guard_hook.hand_command_match("Bash", {"command": command})
    assert match is not None and match[0] == class_id


def test_a_heredoc_only_mention_gives_no_hint_and_no_row(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _run_hook(repo, monkeypatch, "python - <<'PY'\nprint('select * from task_events')\nPY")

    assert capsys.readouterr().out == ""
    assert _rows(repo) == []


# --- (b) the scratch reader hint ----------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        f"python {_SCRIPT} {_INDEXED} 1-20",
        f"python3 -u {_SCRIPT} 1-20 {_INDEXED}",
        f"python -W ignore {_SCRIPT} {_INDEXED}",
        f"python {_SCRIPT} 'def foo' 'src/**/*.py'",
        f"python {_SCRIPT} --pattern x src/aiworkhub/*.py",
        f"node .scratch/s/read.js {_INDEXED}",
        f"cd . && python {_SCRIPT} {_INDEXED}",
        f"FOO=1 python {_SCRIPT} {_INDEXED}",
    ],
    ids=["lines", "flag", "value_flag", "glob", "glob_flag", "node", "chained", "assigned"],
)
def test_a_scratch_script_run_on_an_indexed_path_gets_one_hint_and_one_row(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    _run_hook(repo, monkeypatch, command)

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1, lines
    output = json.loads(lines[0])["hookSpecificOutput"]
    match = (tool_guard_hook.SCRATCH_READER_CLASS, tool_guard_hook.SCRATCH_READER_RECIPE_ID)
    assert output == {
        "hookEventName": "PreToolUse",
        "additionalContext": tool_guard_hook.recipe_gate_hint(match),
    }
    assert 'mode="lines"' in output["additionalContext"]
    assert 'mode="bodygrep"' in output["additionalContext"]
    rows = _rows(repo)
    assert [(row["class"], row["recipe_id"]) for row in rows] == [match]
    assert set(rows[0]) == {"ts", "class", "recipe_id"}
    assert command not in (repo / GATE_REL).read_text(encoding="utf-8")


def test_the_scratch_class_is_its_own_and_outside_the_registered_recipes() -> None:
    classes = [class_id for class_id, _, _ in tool_guard_hook.HAND_COMMAND_CLASSES]
    recipes = [recipe_id for _, recipe_id, _ in tool_guard_hook.HAND_COMMAND_CLASSES]
    assert tool_guard_hook.SCRATCH_READER_CLASS not in classes
    assert tool_guard_hook.SCRATCH_READER_RECIPE_ID not in recipes


def test_the_scratch_hint_is_never_a_denial(repo: Path) -> None:
    command = f"python {_SCRIPT} {_INDEXED} 1-20"

    assert _scratch(repo, command) is not None
    assert tool_guard_hook.decide("Bash", {"command": command}, repo) is None
    assert tool_guard_hook.decide("PowerShell", {"command": command}, repo) is None


def test_a_powershell_scratch_script_gets_the_hint(repo: Path) -> None:
    assert _scratch(repo, f"python {_SCRIPT} {_INDEXED}", "PowerShell") is not None
    assert _scratch(repo, f"python .scratch\\s\\lines.py {_INDEXED}", "PowerShell") is not None
    assert _scratch(repo, f"& python {_SCRIPT} {_INDEXED}", "PowerShell") is not None


@pytest.mark.parametrize(
    "command",
    [
        "python .scratch/s/report.py needfix-1 5",
        "python scripts/manager_semantic_edit.py --path src/aiworkhub/core.py",
        f"python -m pytest {_INDEXED}",
        f"python tools/lines.py {_INDEXED}",  # the script is not under .scratch/
        f"python {_SCRIPT} src/aiworkhub/other.py",  # exists, but the index lists it unindexed
        f"python {_SCRIPT} src/aiworkhub/missing.py",
        f"python {_SCRIPT} notes.txt",
        f"python {_SCRIPT}",
        f"python {_SCRIPT} {_SCRIPT}",  # the script itself is no other argument
        f"python {_SCRIPT} 'def.*foo' 5",  # a bare pattern is no glob path
        f"python .scratch/s/missing.py {_INDEXED}",
        f"python -c 'print(1)' {_SCRIPT} {_INDEXED}",
        f"python - {_INDEXED} < {_SCRIPT}",
        f"echo {_SCRIPT} {_INDEXED}",
        f"cat {_SCRIPT} {_INDEXED}",
        f"python {_SCRIPT} ../outside.py",
        f"python {_SCRIPT} {_INDEXED[:-3]}",  # not a file
    ],
)
def test_a_command_that_names_no_scratch_script_on_an_indexed_path_is_silent(
    repo: Path, command: str
) -> None:
    assert _scratch(repo, command) is None


def test_a_scratch_heredoc_body_is_not_a_scratch_script_call(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _run_hook(repo, monkeypatch, f"cat <<EOF\npython {_SCRIPT} {_INDEXED}\nEOF")

    assert capsys.readouterr().out == ""
    assert _rows(repo) == []


def test_without_an_index_database_the_hint_is_absent_and_nothing_raises(repo: Path) -> None:
    command = f"python {_SCRIPT} {_INDEXED} 1-20"
    repo.joinpath(*tool_guard_hook.SOURCE_GRAPH_DB_PARTS).unlink()

    assert _scratch(repo, command) is None
    assert tool_guard_hook.decide("Bash", {"command": command}, repo) is None


@pytest.mark.parametrize("content", [b"not a database", b""], ids=["garbage", "empty"])
def test_an_unreadable_index_database_keeps_the_hint_silent(repo: Path, content: bytes) -> None:
    repo.joinpath(*tool_guard_hook.SOURCE_GRAPH_DB_PARTS).write_bytes(content)

    assert _scratch(repo, f"python {_SCRIPT} {_INDEXED} 1-20") is None


def test_a_database_without_a_finished_build_keeps_the_hint_silent(repo: Path) -> None:
    db = repo.joinpath(*tool_guard_hook.SOURCE_GRAPH_DB_PARTS)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("DELETE FROM meta WHERE key = 'last_build'")
        conn.commit()
    finally:
        conn.close()

    assert _scratch(repo, f"python {_SCRIPT} {_INDEXED} 1-20") is None


def test_a_missing_database_gives_no_hint_and_no_row_through_the_hook(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.joinpath(*tool_guard_hook.SOURCE_GRAPH_DB_PARTS).unlink()

    _run_hook(repo, monkeypatch, f"python {_SCRIPT} {_INDEXED} 1-20")

    assert capsys.readouterr().out == ""
    assert _rows(repo) == []


def test_a_registered_hand_command_keeps_its_own_hint_over_the_scratch_one(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _run_hook(repo, monkeypatch, f"python {_SCRIPT} {_INDEXED} && pytest -q")

    capsys.readouterr()
    assert [row["class"] for row in _rows(repo)] == ["adhoc_pytest"]


def test_a_worker_seat_gets_no_scratch_hint(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo.parent / "transcript.jsonl").write_bytes(
        b'{"name":"mcp__aiworkhub_worker_ai_tools__aiworkhub_worker_exit_preflight"}\n'
    )

    _run_hook(repo, monkeypatch, f"python {_SCRIPT} {_INDEXED} 1-20")

    assert capsys.readouterr().out == ""
    assert _rows(repo) == []
