"""Manager context pruning 3/4: the compacted Claude Code chat is rehydrated.

``tool_guard_hook --reminder`` (the SessionStart ``compact`` hook) runs
``python -m aiworkhub.compact_rehydrate`` as a bounded subprocess and prints one
SessionStart object carrying the reminder plus the manager brief; on any failure
it prints today's plain reminder byte-for-byte.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = _REPO_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import agent_tool_instructions as instr  # noqa: E402
from aiworkhub import compact_rehydrate, manager_loop, repository_state, task_store  # noqa: E402
from aiworkhub import tool_guard_hook  # noqa: E402

CARD_ID = "compact-card-0001"
HANDOFF = "done: wired the hook\nopen: compact-card-0001 in review\nnext: decide it"
COMPACT_LINE = (
    "- When compacting, keep active decisions with their event ids and open cards;"
    " drop reasoning, tool output and closed owner threads; list dropped topics as"
    " one-line archive refs."
)
CONTEXT_MAX_BYTES = 8192


def _plain_reminder() -> str:
    """Today's reminder bytes, spelled out here rather than taken from the hook."""

    return (
        tool_guard_hook.REMINDER
        + "\nThese everyday manager tools are deferred: load one only when about to call it,"
        " several in one ToolSearch.\n"
        + "ToolSearch select:"
        + ",".join(tool_guard_hook.MANAGER_TOOLSEARCH_SELECT_NAMES)
        + "\n"
    )


def _insert_open_card(repo: Path, task_id: str) -> None:
    _readiness, db_path = task_store._require_ready(repo)
    now = "2026-12-12T00:00:00+00:00"
    card = {"task_id": task_id, "runner": "codex_worker_b891", "topic": "task_mcp"}
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, claimed_by, claimed_at, started_at) "
            "VALUES (?, ?, 'task_mcp', 'pending', 'unclaimed', '', '', ?, ?, ?, '', '', '')",
            (task_id, "codex_worker_b891", json.dumps(card), now, now),
        )
        conn.commit()


def _session(repo_id: str, session_id: str, **fields: Any) -> manager_loop.ManagerSession:
    return manager_loop.ManagerSession(
        session_id=session_id,
        repo_id=repo_id,
        backend_id="",
        model="",
        **fields,
    )


def _seeded_repo(tmp_path: Path) -> Path:
    """An initialized task store with one open card and one stored manager handoff."""

    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"] is True
    _insert_open_card(repo, CARD_ID)
    state = repository_state.inspect_repository(repo)
    store = manager_loop.SessionStore.for_repository(state)
    repo_id = state.manifest.repo_id
    store.save(_session(
        repo_id, "closed-session-0001", status="closed",
        created_at="2026-12-01T00:00:00+00:00", closed_at="2026-12-02T00:00:00+00:00",
    ))
    store.save_handoff("closed-session-0001", HANDOFF)
    store.save(_session(
        repo_id, "active-session-0002", status="active",
        created_at="2026-12-02T00:00:00+00:00", previous_session_id="closed-session-0001",
    ))
    store.write_selection("active-session-0002")
    return repo


def _snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    return {
        path.relative_to(root).as_posix(): (
            path.stat().st_size,
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _run_reminder(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> str:
    # The SessionStart payload of the session that recorded the seeded handoff.
    payload = json.dumps({"session_id": "closed-session-0001"}).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo))
    monkeypatch.chdir(repo)
    assert tool_guard_hook.main(["--reminder"]) == 0
    return capsys.readouterr().out


# --- the seeded repository: one hook JSON object carrying the brief ---


def test_seeded_repo_reminder_is_one_session_start_object_with_the_brief(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _seeded_repo(tmp_path)
    # The content contract, not host latency: a cold interpreter on a loaded CI
    # box may exceed the production bound, which has its own fail-open test.
    monkeypatch.setattr(tool_guard_hook, "REHYDRATE_TIMEOUT_SECONDS", 120.0)

    out = _run_reminder(repo, monkeypatch, capsys)

    lines = out.splitlines()
    assert len(lines) == 1, out
    payload = json.loads(lines[0])
    assert set(payload) == {"hookSpecificOutput"}
    output = payload["hookSpecificOutput"]
    assert output["hookEventName"] == "SessionStart"
    context = output["additionalContext"]
    assert context.startswith(_plain_reminder() + "\n## handoff\n")
    assert "## open cards" in context
    assert "## handoff" in context
    assert f"- [pending] {CARD_ID} " in context
    assert HANDOFF in context
    # NF-2026-02822: the state section is the live state, not "not loaded".
    assert manager_loop.COMPACTION_STATE_NOTE not in context
    assert "## state\nin-flight accept jobs: 0\n" in context
    assert "review cards waiting: 0\n" in context
    assert "pending callbacks: 0\n" in context
    assert "aiworkhub_manager_session_current_state" in context
    assert manager_loop.COMPACTION_CONTEXT_NOTE in context
    assert len(context.encode("utf-8")) <= CONTEXT_MAX_BYTES


def test_rehydrate_entry_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _seeded_repo(tmp_path)
    monkeypatch.setattr(tool_guard_hook, "REHYDRATE_TIMEOUT_SECONDS", 120.0)
    before = _snapshot(repo)

    out = _run_reminder(repo, monkeypatch, capsys)

    assert json.loads(out)["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert _snapshot(repo) == before


def test_the_entry_prints_the_brief_within_its_budget(tmp_path: Path) -> None:
    repo = _seeded_repo(tmp_path)
    inherited = os.environ.get("PYTHONPATH", "")
    pythonpath = os.pathsep.join(part for part in (str(_SRC), inherited) if part)
    env = {**os.environ, "PYTHONPATH": pythonpath, "PYTHONDONTWRITEBYTECODE": "1"}
    argv = [sys.executable, "-m", "aiworkhub.compact_rehydrate", "--repo", str(repo)]
    proc = subprocess.run(
        [*argv, "--max-bytes", "600", "--origin-session", "closed-session-0001"],
        cwd=repo,
        env=env,
        capture_output=True,
        timeout=120,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    brief = proc.stdout.decode("utf-8")
    assert brief.startswith("## handoff\n" + HANDOFF)
    assert len(proc.stdout) <= 600


def test_the_entry_fails_without_a_task_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert compact_rehydrate.main(["--repo", str(tmp_path), "--max-bytes", "4096"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "task_database_missing" in captured.err


def test_latest_handoff_reads_only_the_origin_session(tmp_path: Path) -> None:
    repo = _seeded_repo(tmp_path)
    store = manager_loop.SessionStore.for_repository(repository_state.inspect_repository(repo))

    assert compact_rehydrate.latest_handoff(store, "closed-session-0001") == HANDOFF
    # The successor has recorded none: its predecessor's handoff is not borrowed.
    assert compact_rehydrate.latest_handoff(store, "active-session-0002") == ""
    store.save_handoff("active-session-0002", "own handoff")
    assert compact_rehydrate.latest_handoff(store, "active-session-0002") == "own handoff"


def test_latest_handoff_is_empty_without_sessions(tmp_path: Path) -> None:
    store = manager_loop.SessionStore(tmp_path / "loop", "repo-id")

    assert compact_rehydrate.latest_handoff(store, "unknown-session-0001") == ""
    assert not (tmp_path / "loop").exists()


# --- fail-open: today's plain reminder, byte-for-byte ---


def _repo_with_db(tmp_path: Path) -> Path:
    db = tmp_path.joinpath(*tool_guard_hook.TASK_QUEUE_DB_PARTS)
    db.parent.mkdir(parents=True)
    db.write_bytes(b"")
    return tmp_path


def _fake_run(result: Any, calls: list[dict[str, Any]]) -> Any:
    def run(argv: list[str], **kwargs: Any) -> Any:
        calls.append({"argv": argv, **kwargs})
        if isinstance(result, BaseException):
            raise result
        return result

    return run


def test_missing_task_database_prints_the_plain_reminder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(tool_guard_hook.subprocess, "run", _fake_run(AssertionError("ran"), calls))

    assert _run_reminder(tmp_path, monkeypatch, capsys) == _plain_reminder()
    assert calls == []


def test_unimportable_package_prints_the_plain_reminder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_db(tmp_path)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(tool_guard_hook, "_aiworkhub_package_parent", lambda root: "")
    monkeypatch.setattr(tool_guard_hook.subprocess, "run", _fake_run(AssertionError("ran"), calls))

    assert _run_reminder(repo, monkeypatch, capsys) == _plain_reminder()
    assert calls == []


@pytest.mark.parametrize(
    "result",
    [
        subprocess.TimeoutExpired(cmd="python", timeout=5.0),
        OSError("spawn failed"),
        subprocess.CompletedProcess(args=[], returncode=1, stdout=b"## handoff\nx\n", stderr=b""),
        subprocess.CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b""),
        subprocess.CompletedProcess(args=[], returncode=0, stdout=b"not a brief\n", stderr=b""),
        subprocess.CompletedProcess(args=[], returncode=0, stdout=b"## handoff\n\xff\xfe\n", stderr=b""),
        subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"## handoff\n" + b"x" * CONTEXT_MAX_BYTES, stderr=b""
        ),
    ],
    ids=["timeout", "spawn_error", "nonzero_exit", "empty", "invalid", "not_utf8", "oversized"],
)
def test_a_failed_rehydrate_prints_the_plain_reminder(
    result: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _repo_with_db(tmp_path)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(tool_guard_hook.subprocess, "run", _fake_run(result, calls))

    assert _run_reminder(repo, monkeypatch, capsys) == _plain_reminder()
    assert len(calls) == 1


def test_the_subprocess_is_bounded_and_launched_like_the_watcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_db(tmp_path)
    brief = "## handoff\nh\n## open cards\n(no open cards)\n"
    calls: list[dict[str, Any]] = []
    done = subprocess.CompletedProcess(args=[], returncode=0, stdout=brief.encode(), stderr=b"")
    monkeypatch.setattr(tool_guard_hook.subprocess, "run", _fake_run(done, calls))

    out = _run_reminder(repo, monkeypatch, capsys)

    context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert context == _plain_reminder() + "\n" + brief
    (call,) = calls
    watcher_argv, watcher_env = tool_guard_hook.watcher_launcher(str(repo))
    assert call["argv"][0] == watcher_argv[0]
    assert call["argv"][1:3] == ["-m", "aiworkhub.compact_rehydrate"]
    assert call["argv"][call["argv"].index("--max-bytes") + 1] == str(tool_guard_hook.rehydrate_budget())
    assert call["env"]["PYTHONPATH"].split(os.pathsep)[0] == watcher_env["PYTHONPATH"]
    assert call["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
    # The hosted project's cwd must not shadow the aiworkhub package under -m.
    assert call["env"]["PYTHONSAFEPATH"] == "1"
    assert call["stdin"] is subprocess.DEVNULL
    assert 0 < call["timeout"] < 10
    assert tool_guard_hook.rehydrate_budget() + len(_plain_reminder().encode()) + 1 == CONTEXT_MAX_BYTES


# --- the managed CLAUDE.md block carries the compaction instructions ---


def test_compact_instructions_are_in_the_claude_block_only() -> None:
    expected = "Compact instructions:\n" + COMPACT_LINE + "\n"
    assert expected in instr.CLAUDE_MANAGER_PREAMBLE
    assert expected in instr.render_projection("CLAUDE.md")
    assert expected in instr.render_projection("CLAUDE.md", manager_edit_script=False)
    for provider in ("AGENTS.md", ".github/copilot-instructions.md"):
        assert "Compact instructions:" not in instr.render_projection(provider)
    assert "Compact instructions:" not in instr.render_canonical()
    on_disk = (_REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert expected in on_disk
    # The checked-in CLAUDE.md is this repository's own render (overlay included
    # exactly when _REPO_ROOT is the AIWorkHub source repo).
    projection = instr.render_projection(
        "CLAUDE.md", self_hosting=instr.aiworkhub_source_repo(_REPO_ROOT),
    )
    assert projection in on_disk
    measured = len(projection.encode("utf-8"))
    assert measured <= instr.PROJECTION_MAX_BYTES
    digest = hashlib.sha256(projection.encode("utf-8")).hexdigest()
    for artifact in (
        "eval/aiworkhub_agent_tool_instruction_generator_b816_v2.json",
        "eval/aiworkhub_agent_tool_instruction_activation_b821_v1.json",
    ):
        recorded = json.loads((_REPO_ROOT / artifact).read_text(encoding="utf-8"))
        assert recorded["projections"]["CLAUDE.md"]["bytes"] == measured, artifact
        assert recorded["projections"]["CLAUDE.md"]["sha256"] == digest, artifact


# --- NF-2026-02902: the accept-job walk the brief and the truth gate share ---


def test_accept_jobs_block_renders_the_shared_pending_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import accept_job

    jobs = tmp_path / accept_job.JOB_ROOT
    for name, record in (
        ("job-a", {"accept_job_id": "job-a", "task_id": "t1", "request_id": "r1",
                   "started_at": "2026-12-18T08:35:00+00:00", "phase": "pytest"}),
        ("job-b", {"accept_job_id": "job-b", "task_id": "t2", "request_id": "r2",
                   "started_at": "2026-12-18T19:45:00+00:00"}),
        ("job-landed", {"accept_job_id": "job-landed"}),
    ):
        (jobs / name).mkdir(parents=True)
        (jobs / name / accept_job.JOB_FILE).write_text(json.dumps(record), encoding="utf-8")
    (jobs / "job-landed" / accept_job.hvs.RESULT_FILE).write_text("{}", encoding="utf-8")
    (jobs / "job-bad").mkdir()
    (jobs / "job-bad" / accept_job.JOB_FILE).write_text("[1]", encoding="utf-8")
    monkeypatch.setattr(accept_job.hvs, "running_marker_live", lambda d: Path(d).name == "job-a")

    pending = compact_rehydrate.pending_accept_jobs(tmp_path)

    assert [(d.name, live) for d, _record, live in pending] == [
        ("job-a", True), ("job-b", False), ("job-bad", False),
    ]
    assert isinstance(pending[2][1], ValueError)
    count, lines = compact_rehydrate._accept_jobs(tmp_path)
    assert count == "3"
    assert lines == [
        f"- job-a task=t1 request=r1 state={accept_job.STATE_VALIDATING} phase=pytest"
        " started=2026-12-18T08:35:00+00:00",
        "- job-b task=t2 request=r2 state=stale (no live runner) started=2026-12-18T19:45:00+00:00",
        "- job-bad unavailable: ValueError: job_record_not_object",
    ]
    assert compact_rehydrate._accept_jobs(tmp_path / "no-repo") == ("0", [])
