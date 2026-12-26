"""NF-2026-03175: the managed PreCompact hook keeps a manager's compaction summary short."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO = Path(__file__).resolve().parents[1]
_SRC = _REPO / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import provider_tool_guards, tool_guard_hook  # noqa: E402

_MANAGER_LINE = {
    "type": "assistant",
    "message": {
        "role": "assistant",
        "content": [{"type": "tool_use", "name": "mcp__AIWorkHub__aiworkhub_manager_bootstrap"}],
    },
}
_WORKER_LINE = {
    "type": "assistant",
    "message": {
        "role": "assistant",
        "content": [
            {"type": "tool_use", "name": "mcp__aiworkhub_worker_ai_tools__aiworkhub_worker_x"}
        ],
    },
}
_FOLDER_REL = ".aiworkhub/runtime/compact_summaries"
_REAL_WORKTREE_PARTS = tool_guard_hook._REQUEST_WORKTREE_PARTS


@pytest.fixture(autouse=True)
def _marker_outside_pytest_tmp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep pytest's own temp root from reading as a request worktree.

    A worker's validation run has its basetemp below ``.aiworkhub/runtime/worktrees``,
    which would make every ``tmp_path`` root a worker. The test that means a
    worktree puts ``_REAL_WORKTREE_PARTS`` back.
    """

    monkeypatch.setattr(
        tool_guard_hook, "_REQUEST_WORKTREE_PARTS", (".aiworkhub", "runtime", "worktrees-under-test")
    )


class _Stdin:
    def __init__(self, raw: bytes) -> None:
        self.buffer = io.BytesIO(raw)

    def isatty(self) -> bool:
        return False


def _summary(text: str) -> dict[str, Any]:
    return {
        "type": "user",
        "isCompactSummary": True,
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }


def _write_transcript(path: Path, records: list[Any]) -> Path:
    lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    root: Path,
    transcript: Path | None,
    session_id: Any = "sess-1",
) -> tuple[int, str]:
    payload: dict[str, Any] = {
        "session_id": session_id,
        "cwd": str(root),
        "trigger": "auto",
        "custom_instructions": "",
    }
    if transcript is not None:
        payload["transcript_path"] = str(transcript)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    monkeypatch.setattr(sys, "stdin", _Stdin(json.dumps(payload).encode("utf-8")))
    capsys.readouterr()
    code = tool_guard_hook.main(["--precompact"])
    return code, capsys.readouterr().out


def _files(root: Path, session_id: str = "sess-1") -> list[Path]:
    folder = root.joinpath(*_FOLDER_REL.split("/"), session_id)
    return sorted(folder.glob("*.md")) if folder.is_dir() else []


def test_precompact_row_is_installed_once_and_owner_row_is_kept(tmp_path: Path) -> None:
    command = provider_tool_guards.CLAUDE_TOOL_GUARD_PRECOMPACT_COMMAND
    assert "'--precompact'" in command
    assert "CLAUDE_TOOL_GUARD_PRECOMPACT_COMMAND" in provider_tool_guards.__all__
    settings_path = tmp_path / ".claude" / "settings.json"
    settings_path.parent.mkdir()
    owner = {"matcher": "", "hooks": [{"type": "command", "command": "echo owner"}]}
    settings_path.write_text(json.dumps({"hooks": {"PreCompact": [owner]}}), encoding="utf-8")

    provider_tool_guards.apply_repository_guards(tmp_path)
    text = settings_path.read_text(encoding="utf-8")
    second = provider_tool_guards.apply_repository_guards(tmp_path)

    assert second["changed"] == []
    assert settings_path.read_text(encoding="utf-8") == text
    rows = json.loads(text)["hooks"]["PreCompact"]
    assert [h["command"] for row in rows for h in row["hooks"]] == ["echo owner", command]
    assert rows[0] == owner


def test_tracked_settings_and_hook_copy_match_the_guard_output(tmp_path: Path) -> None:
    provider_tool_guards.apply_repository_guards(tmp_path)
    produced = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    tracked_path = _REPO / ".claude" / "settings.json"
    tracked = json.loads(tracked_path.read_text(encoding="utf-8"))
    assert tracked["hooks"] == produced["hooks"]
    assert (_REPO / ".claude" / "hooks" / "aiworkhub_tool_guard.py").read_bytes() == (
        _SRC / "aiworkhub" / "tool_guard_hook.py"
    ).read_bytes()


def test_newest_summary_is_written_in_full_and_the_hook_prints_a_short_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    older, newer = "OLD summary " + "a" * 5000, "NEW summary " + "b" * 30000
    transcript = _write_transcript(
        tmp_path / "t.jsonl", [_MANAGER_LINE, _summary(older), {"type": "user"}, _summary(newer)]
    )

    code, out = _run(monkeypatch, capsys, tmp_path, transcript)

    assert code == 0
    files = _files(tmp_path)
    assert len(files) == 1
    assert files[0].read_text(encoding="utf-8") == newer
    rel = f"{_FOLDER_REL}/sess-1/{files[0].name}"
    assert len(out) < 2000
    assert str(tool_guard_hook.PRECOMPACT_SUMMARY_MAX_CHARS) == "20000"
    assert "20000" in out and rel in out
    assert "OLD summary" not in out and "b" * 50 not in out

    # The same transcript again: the newest file has the same text, so no second file.
    code, out = _run(monkeypatch, capsys, tmp_path, transcript)
    assert code == 0
    assert _files(tmp_path) == files
    assert rel in out


def test_only_the_newest_three_summaries_stay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    records: list[Any] = [_MANAGER_LINE]
    texts = [f"summary number {i}" for i in range(5)]
    for text in texts:
        records.append(_summary(text))
        transcript = _write_transcript(tmp_path / "t.jsonl", records)
        code, _ = _run(monkeypatch, capsys, tmp_path, transcript)
        assert code == 0
    files = _files(tmp_path)
    assert [f.read_text(encoding="utf-8") for f in files] == texts[-3:]
    assert not list(files[0].parent.glob("*.tmp"))


def test_without_a_summary_the_instructions_carry_no_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    transcript = _write_transcript(tmp_path / "t.jsonl", [_MANAGER_LINE, {"type": "user"}])
    code, out = _run(monkeypatch, capsys, tmp_path, transcript)
    assert code == 0
    assert "20000" in out and len(out) < 2000
    assert ".aiworkhub" not in out
    assert not (tmp_path / ".aiworkhub").exists()


def test_other_seats_and_missing_transcripts_print_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = _write_transcript(tmp_path / "w.jsonl", [_WORKER_LINE, _MANAGER_LINE, _summary("s")])
    absent = _write_transcript(tmp_path / "a.jsonl", [{"type": "user"}, _summary("s")])
    for transcript in (worker, absent, tmp_path / "missing.jsonl", None):
        code, out = _run(monkeypatch, capsys, tmp_path, transcript)
        assert (code, out) == (0, "")
    assert not (tmp_path / ".aiworkhub").exists()


def test_a_manager_that_later_quotes_a_worker_name_gets_instructions_and_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    transcript = _write_transcript(
        tmp_path / "t.jsonl", [_MANAGER_LINE, _WORKER_LINE, _summary("kept summary")]
    )
    code, out = _run(monkeypatch, capsys, tmp_path, transcript)
    assert code == 0
    assert "20000" in out and "sess-1" in out
    assert [f.read_text(encoding="utf-8") for f in _files(tmp_path)] == ["kept summary"]


def test_a_worker_in_a_request_worktree_prints_and_stores_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The same transcript as above; only the worktree location makes it a worker.
    monkeypatch.setattr(tool_guard_hook, "_REQUEST_WORKTREE_PARTS", _REAL_WORKTREE_PARTS)
    root = tmp_path.joinpath(*_REAL_WORKTREE_PARTS, "abc", "worktree")
    root.mkdir(parents=True)
    transcript = _write_transcript(
        tmp_path / "t.jsonl", [_MANAGER_LINE, _WORKER_LINE, _summary("kept summary")]
    )
    assert _run(monkeypatch, capsys, root, transcript) == (0, "")
    assert not (root / ".aiworkhub").exists()


@pytest.mark.parametrize("session_id", ["../evil", "a/b", "a\\b", "", "x.y", None, 7, "s" * 129])
def test_a_session_id_that_is_not_a_plain_token_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    session_id: Any,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    transcript = _write_transcript(tmp_path / "t.jsonl", [_MANAGER_LINE, _summary("text")])
    code, out = _run(monkeypatch, capsys, root, transcript, session_id=session_id)
    assert code == 0
    assert "20000" in out and ".aiworkhub" not in out
    assert not any(p.is_file() for p in tmp_path.rglob("*.md"))


def test_a_summary_beyond_the_tail_window_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert tool_guard_hook._PRECOMPACT_TAIL_MAX_BYTES == 8 << 20
    monkeypatch.setattr(tool_guard_hook, "_PRECOMPACT_TAIL_MAX_BYTES", 4096)
    filler = [json.dumps({"type": "user", "text": "x" * 500}) for _ in range(20)]
    transcript = _write_transcript(
        tmp_path / "t.jsonl", [_MANAGER_LINE, _summary("too old"), *filler]
    )
    code, out = _run(monkeypatch, capsys, tmp_path, transcript)
    assert code == 0 and "20000" in out and ".aiworkhub" not in out
    assert _files(tmp_path) == []


def test_broken_json_lines_are_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [
            _MANAGER_LINE,
            _summary("good one"),
            '{"isCompactSummary": true, "message": ',
            "not json isCompactSummary",
            '["isCompactSummary"]',
            '{"isCompactSummary": true, "message": {"content": 5}}',
        ],
    )
    code, out = _run(monkeypatch, capsys, tmp_path, transcript)
    assert code == 0
    assert [f.read_text(encoding="utf-8") for f in _files(tmp_path)] == ["good one"]
    assert "sess-1" in out


def test_an_unwritable_folder_and_an_internal_error_still_exit_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    transcript = _write_transcript(tmp_path / "t.jsonl", [_MANAGER_LINE, _summary("text")])
    blocker = tmp_path / ".aiworkhub" / "runtime" / "compact_summaries"
    blocker.parent.mkdir(parents=True)
    blocker.write_text("a file where the folder should be", encoding="utf-8")
    code, out = _run(monkeypatch, capsys, tmp_path, transcript)
    assert code == 0
    assert "20000" in out and "sess-1" not in out

    def boom(*_args: object, **_kwargs: object) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(tool_guard_hook, "_precompact_last_summary", boom)
    code, out = _run(monkeypatch, capsys, tmp_path, transcript)
    assert code == 0 and "20000" in out
    monkeypatch.setattr(tool_guard_hook, "_session_mcp_seat", boom)
    assert _run(monkeypatch, capsys, tmp_path, transcript) == (0, "")
