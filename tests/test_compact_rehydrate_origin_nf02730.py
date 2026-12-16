"""NF-2026-02730: a compaction brief carries only the compacted session's own fresh handoff."""

from __future__ import annotations

import io
import json
import math
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import compact_rehydrate, manager_loop, repository_state  # noqa: E402
from aiworkhub import runtime_generation, task_store, tool_guard_hook  # noqa: E402

SESSION_A = "mls-session-a-0000001"
SESSION_B = "6aae1ea7-5226-400c-b398-aa1e4ea491ed"
HANDOFF_A = "open: seat-a-card\nnext: Callback lane is owned by Manager Chat"


def _repo(tmp_path: Path) -> Path:
    """Session A is selected, newest and latest closed: every old fallback leads to it."""

    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"] is True
    state = repository_state.inspect_repository(repo)
    store = manager_loop.SessionStore.for_repository(state)
    store.save(manager_loop.ManagerSession(
        session_id=SESSION_A, repo_id=state.manifest.repo_id, backend_id="", model="",
        status="closed", created_at="2026-12-01T00:00:00+00:00",
        closed_at="2026-12-02T00:00:00+00:00",
    ))
    store.save_handoff(SESSION_A, HANDOFF_A)
    store.write_selection(SESSION_A)
    return repo


def _brief(repo: Path, origin_session: str) -> str:
    return compact_rehydrate.build_brief(repo, max_bytes=4096, origin_session=origin_session)


@pytest.mark.parametrize(
    "origin_session", [SESSION_B, "", "../x"], ids=["other_session", "no_session", "invalid_id"]
)
def test_a_handoff_of_session_a_never_reaches_another_brief(
    tmp_path: Path, origin_session: str
) -> None:
    brief = _brief(_repo(tmp_path), origin_session)

    assert brief.startswith("## handoff\n")
    assert "seat-a-card" not in brief
    assert "Callback lane" not in brief
    assert "## open cards" in brief


def test_the_origin_session_gets_its_own_fresh_handoff(tmp_path: Path) -> None:
    assert _brief(_repo(tmp_path), SESSION_A).startswith("## handoff\n" + HANDOFF_A)


@pytest.mark.parametrize(
    "boundary",
    [
        ("live_generation_since", lambda: time.time() + 3600),
        ("live_generation_since", lambda: math.inf),
        ("HANDOFF_MAX_AGE_SECONDS", -3600),
    ],
    ids=["older_generation", "unreadable_pointer", "over_max_age"],
)
def test_a_stale_handoff_is_not_injected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: tuple[str, Any]
) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(compact_rehydrate, *boundary)

    brief = _brief(repo, SESSION_A)

    assert brief.startswith("## handoff\n" + compact_rehydrate.NO_OWN_HANDOFF)
    assert "seat-a-card" not in brief


def test_live_generation_since_reads_the_installed_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_generation, "storage_runtime_root", lambda: None)
    assert compact_rehydrate.live_generation_since() == 0.0

    monkeypatch.setattr(runtime_generation, "storage_runtime_root", lambda: tmp_path)
    assert compact_rehydrate.live_generation_since() == math.inf

    pointer = tmp_path / "current.json"
    pointer.write_text(
        json.dumps({"schema_id": runtime_generation.CURRENT_SCHEMA_ID, "generation": "g1"}),
        encoding="utf-8",
    )
    assert compact_rehydrate.live_generation_since() == pointer.stat().st_mtime


@pytest.mark.parametrize(
    ("stdin", "expected"),
    [
        (json.dumps({"session_id": SESSION_B}).encode(), [f"--origin-session={SESSION_B}"]),
        (b"", []),
        (b"not json", []),
        (b"{}", []),
        (b'{"session_id": 7}', []),
    ],
    ids=["session_id", "empty", "not_json", "missing", "not_a_string"],
)
def test_the_hook_passes_the_payload_session_id_to_the_module(
    stdin: bytes,
    expected: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = tmp_path.joinpath(*tool_guard_hook.TASK_QUEUE_DB_PARTS)
    db.parent.mkdir(parents=True)
    db.write_bytes(b"")
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"## handoff\nh\n", b"")

    monkeypatch.setattr(tool_guard_hook.subprocess, "run", run)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))

    assert tool_guard_hook.main(["--reminder"]) == 0

    assert "## handoff" in capsys.readouterr().out
    (argv,) = calls
    assert [item for item in argv if item.startswith("--origin-session")] == expected
