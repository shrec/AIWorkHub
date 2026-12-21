"""NF-2026-02898: every Claude transcript message reaches the Context Graph.

The Stop hook only captures the session that stopped.  These tests pin the
reconciler that visits the whole transcript directory: an uncaptured tail is
stored by one run, a replay changes no row, refusals are named, the coverage
report shows a gap, and no caller ever waits for the capture work.
"""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from aiworkhub import claude_capture_reconciler as reconciler
from aiworkhub import claude_stop_capture as capture
from aiworkhub import context_graph, core, feature_settings, task_store
from aiworkhub import tool_guard_hook as hook

SESSION = "0b7c1d2e-3f40-4a51-8b62-c7d8e9f0a1b2"
OTHER = "1c8d2e3f-4051-4b62-9c73-d8e9f0a1b2c3"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    if not feature_settings.enabled(root, "context_graph"):
        revision = feature_settings.load(root)["revision"]
        feature_settings.update(root, changes={"context_graph": True}, expected_revision=revision)
    return root


@pytest.fixture
def project(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The repository's Claude Code project directory beneath a private config dir."""

    config = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    slug = "".join(char if char.isascii() and char.isalnum() else "-" for char in str(repo))
    directory = config / "projects" / slug
    directory.mkdir(parents=True)
    return directory


@pytest.fixture(autouse=True)
def _fresh_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("_WORKERS", "_LAST_STARTS", "_LAST_RESULTS"):
        monkeypatch.setattr(reconciler, name, {})


def _message(uuid: str, cwd: Path | None, session: str = SESSION) -> dict:
    record = {
        "type": "user",
        "uuid": uuid,
        "sessionId": session,
        "timestamp": f"2026-12-12T00:00:{int(uuid[1:]):02d}Z",
        "message": {"role": "user", "content": f"message {uuid}"},
    }
    return record if cwd is None else {**record, "cwd": str(cwd)}


def _tool_result(uuid: str, cwd: Path) -> dict:
    content = [{"type": "tool_result", "tool_use_id": "x", "content": "output"}]
    return {**_message("m0", cwd), "uuid": uuid, "message": {"role": "user", "content": content}}


def _append(directory: Path, records: list[dict], session: str = SESSION) -> Path:
    path = directory / f"{session}.jsonl"
    with path.open("ab") as handle:
        for record in records:
            handle.write(json.dumps(record).encode() + b"\n")
    return path


def _rows(repo: Path) -> list[tuple]:
    con, _repo_id = context_graph._connect(repo, read_only=True)
    try:
        con.row_factory = None
        return con.execute(
            "SELECT event_id,event_uid,thread_id,role,content,source_ref,occurred_at,ingested_at "
            "FROM conversation_events ORDER BY event_id"
        ).fetchall()
    except sqlite3.OperationalError:
        return []  # no event was ever appended
    finally:
        con.close()


def _sources(repo: Path) -> list[str]:
    return [row[5].removeprefix("claude_transcript:") for row in _rows(repo)]


def _refusal(repo: Path, session: str = SESSION) -> dict:
    path = hook.claude_capture_refusal_path(repo, session)
    assert path is not None
    (line,) = path.read_text(encoding="utf-8").splitlines()
    return json.loads(line)


def _drain(repo: Path, **kwargs: object) -> dict:
    """Run until no bound stopped the run, so a slow host changes no outcome."""

    captured = 0
    for _ in range(50):
        result = reconciler.reconcile(repo, **kwargs)
        captured += result["captured"]
        if result["state"] != "time_bound" and not result["incomplete"]:
            return {**result, "captured": captured}
    raise AssertionError(result)


# --- capture ------------------------------------------------------------------


def test_one_run_captures_the_tail_and_the_session_no_stop_ever_saw(repo: Path, project: Path) -> None:
    transcript = _append(project, [_message("m1", repo), _message("m2", repo)])
    assert capture.capture_transcript(repo, str(transcript), SESSION)["captured"] == 2
    # The session ends without another Stop; another one never had a Stop at all.
    _append(project, [_message("m3", repo), _message("m4", repo)])
    _append(project, [_message("m5", repo, OTHER)], OTHER)

    # A frozen clock is the fast host: one run, no time bound.
    result = reconciler.reconcile(repo, clock=lambda: 0.0)
    assert result["ok"] and result["state"] == "completed" and result["complete"] == 2
    assert result["captured"] == 3 and result["sessions"] == []
    assert sorted(_sources(repo)) == ["m1", "m2", "m3", "m4", "m5"]


def test_replay_without_the_cursor_yields_identical_rows(repo: Path, project: Path) -> None:
    _append(project, [_message(f"m{index}", repo) for index in range(1, 6)])
    _drain(repo)
    before = _rows(repo)
    assert len(before) == 5

    cursor = capture.cursor_path(repo, SESSION)
    assert cursor is not None
    cursor.unlink()
    again = reconciler.reconcile(repo, clock=lambda: 0.0)
    assert again["captured"] == 0 and again["idempotent"] == 5
    assert _rows(repo) == before


def test_one_run_drains_past_the_per_call_message_bound(
    repo: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = capture.capture_transcript
    monkeypatch.setattr(
        capture, "capture_transcript", lambda *a, **k: original(*a, **{**k, "max_messages": 2})
    )
    _append(project, [_message(f"m{index}", repo) for index in range(1, 6)])
    assert reconciler.reconcile(repo, clock=lambda: 0.0)["captured"] == 5


def test_steady_state_reads_only_new_bytes(
    repo: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A message-free tail must not be rescanned by every later run either.
    _append(project, [_message("m1", repo), *(_tool_result(f"r{index}", repo) for index in range(20))])
    _drain(repo)
    starts: list[int] = []
    original = capture._collect

    def collect(handle, start, *args):
        starts.append(start)
        return original(handle, start, *args)

    monkeypatch.setattr(capture, "_collect", collect)
    size = (project / f"{SESSION}.jsonl").stat().st_size
    _append(project, [_message("m2", repo)])
    assert _drain(repo)["captured"] == 1
    assert starts[0] == size


def test_time_bound_stops_the_run_and_the_next_one_resumes(repo: Path, project: Path) -> None:
    for index, session in enumerate((SESSION, OTHER), start=1):
        _append(project, [_message(f"m{index}", repo, session)], session)
    ticks = iter(range(0, 1_000_000, 100))  # every clock read is past the deadline
    first = reconciler.reconcile(repo, clock=lambda: float(next(ticks)))
    assert first["state"] == "time_bound" and first["visited"] == 1 and first["captured"] == 1
    assert _drain(repo)["captured"] == 1
    assert sorted(_sources(repo)) == ["m1", "m2"]


def test_order_subagents_and_foreign_names(repo: Path, project: Path) -> None:
    _append(project, [_message("m1", repo)])
    nested = project / SESSION / "subagents"
    nested.mkdir(parents=True)
    _append(nested, [_message("m2", repo, OTHER)], OTHER)
    (project / "not a session.jsonl").write_bytes(b"{}\n")
    (project / "notes.txt").write_bytes(b"x")
    found, notes = reconciler._list_transcripts([project], "oldest")
    assert [item.session for item in found] == [SESSION] and notes["malformed_names"] == 1

    _append(project, [_message("m3", repo, OTHER)], OTHER)
    oldest, _ = reconciler._list_transcripts([project], "oldest")
    newest, _ = reconciler._list_transcripts([project], "newest")
    assert len(oldest) == 2 and newest == oldest[::-1]
    assert oldest[0].mtime_ns <= oldest[1].mtime_ns


# --- refusals -----------------------------------------------------------------


@pytest.mark.parametrize("reason", capture.REFUSAL_CAUSES)
def test_a_refusal_logs_its_reason_and_offset_once(
    repo: Path, project: Path, tmp_path: Path, reason: str
) -> None:
    transcript = _append(project, [_message("m1", repo)])
    offset = transcript.stat().st_size
    if reason == "malformed_record":
        with transcript.open("ab") as handle:
            handle.write(b"not json\n")
    else:
        _append(project, [_message("m2", tmp_path if reason == "foreign_repository" else None)])
    _append(project, [_message("m4", repo, OTHER)], OTHER)

    for _ in range(2):
        result = reconciler.reconcile(repo, clock=lambda: 0.0)
        assert result["refused"] == 1 and result["complete"] == 1
        (row,) = result["sessions"]
        assert (row["session_id"], row["reason"], row["offset"]) == (SESSION, reason, offset)
        logged = _refusal(repo)
        assert (logged["reason"], logged["offset"]) == (reason, offset)
    # One refused session never stops the others; a malformed record only ends its own.
    expected = ["m1", "m4"] if reason == "malformed_record" else ["m4"]
    assert sorted(_sources(repo)) == expected


def test_a_refused_session_is_rejudged_by_its_one_record(
    repo: Path, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _append(project, [_message("m1", repo), _message("m2", tmp_path)])
    assert reconciler.reconcile(repo)["refused"] == 1

    with monkeypatch.context() as patch:
        patch.setattr(capture, "_collect", lambda *a: pytest.fail("refused session was rescanned"))
        assert reconciler.reconcile(repo)["refused"] == 1

    # The log is evidence, not a verdict: a record that is accepted now is captured.
    (project / f"{SESSION}.jsonl").unlink()
    _append(project, [_message("m1", repo), _message("m2", repo)])
    assert _drain(repo)["refused"] == 0
    assert _sources(repo) == ["m1", "m2"]


def test_a_failing_session_is_logged_and_the_others_are_captured(
    repo: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _append(project, [_message("m1", repo)])
    _append(project, [_message("m2", repo, OTHER)], OTHER)
    original = capture.capture_transcript

    def flaky(root, path, session, **kwargs):
        if session == SESSION:
            raise RuntimeError("boom")
        return original(root, path, session, **kwargs)

    monkeypatch.setattr(capture, "capture_transcript", flaky)
    result = reconciler.reconcile(repo, clock=lambda: 0.0)
    assert result["ok"] is False and result["failed"] == 1 and result["captured"] == 1
    log = hook.claude_capture_dir(repo) / f"{SESSION}.log"
    assert json.loads(log.read_text(encoding="utf-8"))["cause"] == "reconcile_failed:RuntimeError"


def test_missing_directory_and_disabled_feature_are_named(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "absent"))
    for run in (reconciler.reconcile, reconciler.coverage_report):
        result = run(repo)
        assert not result["ok"] and result["reason"] == "transcript_directory_not_found"
    assert reconciler.schedule(repo)["state"] == "skipped"

    revision = feature_settings.load(repo)["revision"]
    feature_settings.update(repo, changes={"context_graph": False}, expected_revision=revision)
    assert reconciler.reconcile(repo)["state"] == "disabled"
    assert reconciler.schedule(repo)["state"] == "disabled"


# --- coverage -----------------------------------------------------------------


def test_coverage_shows_the_gap_per_session_and_writes_nothing(
    repo: Path, project: Path, tmp_path: Path
) -> None:
    transcript = _append(project, [_message("m1", repo), _message("m2", repo)])
    capture.capture_transcript(repo, str(transcript), SESSION, clock=lambda: 0.0)
    _append(project, [_message("m3", repo), _tool_result("r1", repo)])
    _append(project, [_message("m4", tmp_path, OTHER)], OTHER)

    def files() -> dict[str, bytes]:
        root = hook.claude_capture_dir(repo)
        return {str(path): path.read_bytes() for path in root.rglob("*") if path.is_file()}

    before = files()
    report = reconciler.coverage_report(repo)
    assert files() == before
    rows = {row["session_id"]: row for row in report["sessions"]}
    assert (report["capturable"], report["captured"], report["missing"]) == (4, 2, 2)
    partial = rows[SESSION]
    assert (partial["capturable"], partial["captured"], partial["missing"]) == (3, 2, 1)
    assert partial["last_captured_at"] == "2026-12-12T00:00:02Z"
    assert (rows[OTHER]["captured"], rows[OTHER]["last_captured_at"]) == (0, "")

    _drain(repo)
    rows = {row["session_id"]: row for row in reconciler.coverage_report(repo)["sessions"]}
    assert rows[SESSION]["missing"] == 0
    assert rows[OTHER]["missing"] == 1 and rows[OTHER]["refusal"] == "foreign_repository"


def test_coverage_counts_a_captured_compaction_summary(repo: Path, project: Path) -> None:
    _append(project, [_message("m1", repo), {**_message("m2", repo), "isCompactSummary": True}])
    _drain(repo)
    row = reconciler.coverage_report(repo)["sessions"][0]
    assert (row["capturable"], row["captured"], row["missing"]) == (2, 2, 0)


def test_coverage_marks_a_capped_count_and_batches_many_sessions(
    repo: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    total = reconciler.context_capture.MAX_COVERAGE_SESSIONS + 1
    for index in range(total):
        session = f"session-{index:03d}"
        _append(project, [_message("m1", repo, session)], session)
    report = reconciler.coverage_report(repo)
    assert report["ok"] and report["capturable"] == report["missing"] == total

    monkeypatch.setattr(capture, "MAX_SCAN_BYTES", 0)
    capped = reconciler.coverage_report(repo)
    assert capped["ok"] is False and capped["unmeasured"] == total
    assert capped["sessions"][0]["capturable_is_lower_bound"] is True


# --- entry points -------------------------------------------------------------


def test_command_line_matches_what_the_session_start_hook_spawns(
    repo: Path, project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    transcript = _append(project, [_message("m1", repo)])
    codes: list[int] = []

    def child(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert argv[1:3] == ["-m", "aiworkhub.claude_capture_reconciler"]
        codes.append(reconciler.main(argv[3:]))
        return subprocess.CompletedProcess(argv, codes[-1])

    monkeypatch.setattr(hook, "_run_hook_child", child)
    monkeypatch.setattr(hook, "rehydrate_brief", lambda root, session_id="": None)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo))

    def session_start(source: str) -> str:
        payload = {"source": source, "session_id": OTHER, "transcript_path": str(transcript)}
        data = io.BytesIO(json.dumps(payload).encode())
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(data, encoding="utf-8"))
        assert hook.main(["--reminder"]) == 0
        return capsys.readouterr().out

    assert session_start("startup").strip() == hook.reminder_text().strip()
    assert codes == [] and _rows(repo) == []
    for source in ("compact", "clear", "resume"):
        session_start(source)
    assert codes == [0, 0, 0] and _sources(repo) == ["m1"]


def test_coverage_flag_prints_the_report(
    repo: Path, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _append(project, [_message("m1", repo)])
    assert reconciler.main([f"--repo={repo}", "--coverage"]) == 0
    assert json.loads(capsys.readouterr().out)["missing"] == 1
    assert _rows(repo) == []
    with pytest.raises(SystemExit):
        reconciler.main([f"--repo={repo}", "--max-seconds=inf"])


def test_hygiene_tick_schedules_without_waiting_and_is_throttled(
    repo: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _append(project, [_message("m1", repo)])
    release = threading.Event()
    original = reconciler.reconcile

    def held(root: Path) -> dict:
        assert release.wait(60)
        return original(root, clock=lambda: 0.0)

    monkeypatch.setattr(reconciler, "reconcile", held)
    monkeypatch.setattr(core, "_prune_stale_callbacks", lambda root: {"state": "completed"})
    monkeypatch.setattr(core.task_retention, "run_automatic_hygiene", lambda root: {"ok": True})
    monkeypatch.delenv("AIWORKHUB_ALLOW_WRITES", raising=False)
    assert core._task_hygiene_pass(repo)["claude_capture"]["reason"] == "writes_disabled"

    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    # The pass returns while the capture work is still held back.
    assert core._task_hygiene_pass(repo)["claude_capture"]["state"] == "scheduled"
    assert core._schedule_claude_capture(repo)["state"] == "running"
    thread = reconciler.worker(repo)
    release.set()
    assert thread is not None
    thread.join(60)
    assert not thread.is_alive() and reconciler.worker(repo) is None
    assert _sources(repo) == ["m1"]
    after = core._schedule_claude_capture(repo)
    assert after["state"] == "throttled" and after["last"]["captured"] == 1


def test_manager_bootstrap_offers_the_reconcile_only_to_the_bootstrap_tool(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    offered: list[Path] = []

    def offer(root: Path) -> dict:
        offered.append(Path(root))
        return {"state": "scheduled"}

    monkeypatch.setattr(core, "repo_root", lambda: repo)
    monkeypatch.setattr(core, "_schedule_task_hygiene", lambda **kwargs: {"state": "throttled"})
    monkeypatch.setattr(core, "_bootstrap_task_health", lambda root, readiness: {})
    monkeypatch.setattr(core, "_bootstrap_dispatcher", lambda route, provider: {})
    monkeypatch.setattr(core, "_schedule_claude_capture", offer)
    assert "claude_capture" not in core.manager_bootstrap()
    assert offered == []
    assert core.manager_bootstrap(bootstrap_call=True)["claude_capture"] == {"state": "scheduled"}
    assert offered == [repo]


# --- review round fixes -----------------------------------------------------------


def test_a_run_over_the_transcript_limit_is_partial_not_ok(
    repo: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _append(project, [_message("m1", repo)])
    _append(project, [_message("m2", repo, OTHER)], OTHER)
    monkeypatch.setattr(reconciler, "MAX_TRANSCRIPTS", 1)
    result = reconciler.reconcile(repo, clock=lambda: 0.0)
    assert result["ok"] is False and result["state"] == "partial"
    assert result["over_limit"] == 1 and result["visited"] == 1
    assert result["reason"] == "transcript_limit:1"


def test_a_background_failure_records_only_the_exception_class(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(root: Path) -> dict:
        raise ValueError("secret/path")

    monkeypatch.setattr(reconciler, "reconcile", boom)
    reconciler._background_pass(repo)
    last = reconciler._LAST_RESULTS[str(repo)]
    assert last["ok"] is False and last["state"] == "failed"
    assert last["reason"] == "reconcile_failed:ValueError"
    assert "secret/path" not in json.dumps(last)


def test_an_explicit_transcript_dir_outside_the_project_is_refused(
    repo: Path, project: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    _append(outside, [_message("m1", repo)])
    for run in (reconciler.reconcile, reconciler.coverage_report):
        result = run(repo, transcript_dir=outside)
        assert result["ok"] is False and result["state"] == "refused"
        assert result["reason"] == "transcript_directory_not_found"
    assert _rows(repo) == []

    # The repository's own project directory stays accepted.
    _append(project, [_message("m2", repo)])
    accepted = reconciler.reconcile(repo, transcript_dir=project, clock=lambda: 0.0)
    assert accepted["ok"] and _sources(repo) == ["m2"]


def test_a_later_refusal_at_a_new_offset_replaces_the_logged_one(repo: Path) -> None:
    assert hook.record_claude_capture_refusal(repo, SESSION, "foreign_repository", 10, 100)
    assert _refusal(repo)["offset"] == 10
    # The same offset again is a no-op; a new offset replaces the single line.
    assert not hook.record_claude_capture_refusal(repo, SESSION, "foreign_repository", 10, 100)
    assert hook.record_claude_capture_refusal(repo, SESSION, "missing_cwd", 20, 200)
    logged = _refusal(repo)
    assert (logged["reason"], logged["offset"], logged["transcript_bytes"]) == ("missing_cwd", 20, 200)
    path = hook.claude_capture_refusal_path(repo, SESSION)
    assert path is not None and not path.with_suffix(".tmp").exists()
