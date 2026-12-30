"""Claude passive Context Graph capture through the Stop hook.

``tool_guard_hook --stop`` runs ``aiworkhub.claude_stop_capture`` as a bounded
child before its decision.  These tests pin the capture contract (exactly-once
replay, per-run bounds with a uuid cursor, repository isolation, exclusions and
redaction, the feature gate) and the hook's fail-open contract (byte-identical
stdout when the child cannot import, times out or exits nonzero).
"""

from __future__ import annotations

import ast
import io
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from aiworkhub import claude_stop_capture as capture
from aiworkhub import context_graph, feature_settings, task_store
from aiworkhub import tool_guard_hook as hook
from aiworkhub.vscode_lm_activity import redact_spans
from conftest import wall_clock_scale

SESSION = "0b7c1d2e-3f40-4a51-8b62-c7d8e9f0a1b2"
_REPO_ROOT = Path(__file__).resolve().parents[1]
_HOOK_COPY = _REPO_ROOT / ".claude" / "hooks" / "aiworkhub_tool_guard.py"
_HOOK_SOURCE = _REPO_ROOT / "src" / "aiworkhub" / "tool_guard_hook.py"


def _repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    return repo


def _set_context_graph(repo: Path, value: bool) -> None:
    if feature_settings.enabled(repo, "context_graph") is value:
        return
    result = feature_settings.update(
        repo,
        changes={"context_graph": value},
        expected_revision=feature_settings.load(repo)["revision"],
    )
    assert result["features"]["context_graph"] is value


def _message(uuid: str, role: str, text: str, cwd: Path, **extra: object) -> dict:
    content: object = text if role == "user" else [{"type": "text", "text": text}]
    return {
        "type": role,
        "uuid": uuid,
        "sessionId": SESSION,
        "cwd": str(cwd),
        "timestamp": "2026-12-12T00:00:00Z",
        "message": {"role": role, "content": content},
        **extra,
    }


def _mixed_records(cwd: Path) -> list[dict]:
    """Two capturable messages among every record kind that must never be captured."""

    base = {"sessionId": SESSION, "cwd": str(cwd), "timestamp": "2026-12-12T00:00:01Z"}
    return [
        {"type": "summary", "summary": "not a message", "leafUuid": "x"},
        _message("u1", "user", "useralpha please summarise the plan", cwd),
        {
            **base,
            "type": "assistant",
            "uuid": "t1",
            "message": {
                "role": "assistant",
                "content": [{"type": "thinking", "thinking": "thinkingalpha private"}],
            },
        },
        {
            **base,
            "type": "assistant",
            "uuid": "a1",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "assistantalpha decision recorded"},
                    {"type": "tool_use", "name": "Bash", "input": {"command": "toolusealpha"}},
                ],
            },
        },
        {
            **base,
            "type": "user",
            "uuid": "r1",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "x", "content": "toolresultalpha"}],
            },
        },
        _message("s1", "assistant", "sidechainalpha subagent", cwd, isSidechain=True),
        _message("m1", "user", "metaalpha caveat", cwd, isMeta=True),
    ]


def _write(path: Path, records: list[dict], *, trailing_newline: bool = True) -> Path:
    text = "\n".join(json.dumps(record) for record in records)
    path.write_text(text + ("\n" if trailing_newline else ""), encoding="utf-8")
    return path


def _events(repo: Path) -> int:
    return int(context_graph.status(repo)["events"])


def _capture_dir(repo: Path) -> Path:
    return repo / ".aiworkhub" / "runtime" / "context_capture" / "claude"


def _cursor(repo: Path) -> dict:
    return json.loads((_capture_dir(repo) / f"{SESSION}.json").read_text(encoding="utf-8"))


def _drain(repo: Path, transcript: Path) -> dict:
    """Run capture until it stops for a reason other than a per-run bound.

    On a slow host one run may stop at MAX_RUN_SECONDS; the summed counts are
    what the consecutive Stops of one session would capture.
    """

    totals = {"captured": 0, "idempotent": 0, "runs": 0}
    for _ in range(50):
        result = capture.capture_transcript(repo, str(transcript), SESSION)
        totals["captured"] += result["captured"]
        totals["idempotent"] += result["idempotent"]
        totals["runs"] += 1
        if result["reason"] not in ("time_bound", "message_bound"):
            return {**result, **totals}
    raise AssertionError("capture did not drain within 50 runs")


def test_replay_captures_each_completed_message_exactly_once(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _set_context_graph(repo, True)
    transcript = _write(tmp_path / "session.jsonl", _mixed_records(repo))

    first = _drain(repo, transcript)
    assert first["state"] == "captured" and first["complete"] is True
    assert first["captured"] == 2 and first["cursor"] == "a1"
    assert _events(repo) == 2

    second = capture.capture_transcript(repo, str(transcript), SESSION)
    assert second["captured"] == 0 and second["messages"] == 0
    assert _events(repo) == 2

    # The cursor sits at the last captured uuid and is the only file written.
    assert capture.cursor_path(repo, SESSION) == _capture_dir(repo) / f"{SESSION}.json"
    assert _cursor(repo)["uuid"] == "a1"
    assert sorted(path.name for path in _capture_dir(repo).iterdir()) == [f"{SESSION}.json"]


def test_missing_or_garbled_cursor_restarts_without_duplicates(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _set_context_graph(repo, True)
    transcript = _write(tmp_path / "session.jsonl", _mixed_records(repo))
    assert _drain(repo, transcript)["captured"] == 2

    cursor_file = _capture_dir(repo) / f"{SESSION}.json"
    cursor_file.write_bytes(b"\x00garbled{")
    replay = _drain(repo, transcript)
    assert replay["captured"] == 0 and replay["idempotent"] == 2
    assert _cursor(repo)["uuid"] == "a1"

    cursor_file.unlink()
    replay = _drain(repo, transcript)
    assert replay["captured"] == 0 and replay["idempotent"] == 2
    assert _events(repo) == 2


@pytest.mark.wall_clock_bound
# The frozen clock is the fast host: no run hits the time bound, so the second
# run stops at exactly message 200 and a third, empty run reports completion.
@pytest.mark.parametrize("clock", [time.monotonic, lambda: 0.0], ids=["real", "frozen"])
def test_two_hundred_messages_finish_inside_the_hook_budget(tmp_path: Path, clock) -> None:
    repo = _repo(tmp_path)
    _set_context_graph(repo, True)
    records = [
        _message(f"id-{index:03d}", "user" if index % 2 == 0 else "assistant", f"bulk message {index}", repo)
        for index in range(200)
    ]
    transcript = _write(tmp_path / "session.jsonl", records)

    total = 0
    runs = 0
    # Every run makes progress, so at most 200 runs can be needed.
    while runs < 200:
        started = time.monotonic()
        result = capture.capture_transcript(repo, str(transcript), SESSION, clock=clock)
        elapsed = time.monotonic() - started
        runs += 1
        # Either the run finished well inside the 10 s hook budget, or it
        # stopped at a named per-run bound and the next run resumes from it.
        bounded = result["reason"] in ("time_bound", "message_bound")
        assert elapsed < 10.0 * wall_clock_scale() or bounded, (elapsed, result)
        # Only the run that reports completion may find nothing left.
        assert result["captured"] >= 1 or result["complete"], result
        assert result["captured"] <= capture.MAX_MESSAGES_PER_RUN, result
        total += result["captured"]
        if result["captured"]:
            # Each bounded run leaves the cursor at its last captured uuid.
            assert _cursor(repo)["uuid"] == result["cursor"]
        if result["complete"]:
            break
    assert total == 200
    assert _events(repo) == 200
    assert _cursor(repo)["uuid"] == "id-199"
    assert capture.capture_transcript(repo, str(transcript), SESSION, clock=clock)["captured"] == 0


def test_wall_clock_bound_stops_between_batches_and_resumes(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _set_context_graph(repo, True)
    batch = capture.CAPTURE_BATCH_MESSAGES
    total = batch + 2
    records = [
        _message(f"w-{index}", "user", f"timed message {index}", repo) for index in range(total)
    ]
    transcript = _write(tmp_path / "session.jsonl", records)
    # Every clock read jumps past MAX_RUN_SECONDS: one batch (NF-2026-03393), then the bound.
    ticks = iter(range(0, 10_000, 100))

    first = capture.capture_transcript(
        repo, str(transcript), SESSION, clock=lambda: float(next(ticks))
    )
    assert first["reason"] == "time_bound" and first["complete"] is False
    assert first["captured"] == batch
    assert first["cursor"] == f"w-{batch - 1}" and _cursor(repo)["uuid"] == f"w-{batch - 1}"

    rest = _drain(repo, transcript)
    assert rest["captured"] == 2 and rest["complete"] is True
    assert _cursor(repo)["uuid"] == f"w-{total - 1}"
    assert _events(repo) == total


def test_partial_last_line_is_not_captured_until_complete(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _set_context_graph(repo, True)
    records = [_message("p1", "user", "first whole line", repo), _message("p2", "assistant", "still writing", repo)]
    transcript = _write(tmp_path / "session.jsonl", records, trailing_newline=False)

    assert capture.capture_transcript(repo, str(transcript), SESSION)["captured"] == 1
    assert _cursor(repo)["uuid"] == "p1"
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write("\n")
    assert capture.capture_transcript(repo, str(transcript), SESSION)["captured"] == 1
    assert _cursor(repo)["uuid"] == "p2"


def _only_refusal(repo: Path) -> dict:
    """The session's refusal row, asserting it is one line and the only capture file."""

    files = [path for path in _capture_dir(repo).rglob("*") if path.is_file()]
    assert files == [_capture_dir(repo) / "refusals" / f"{SESSION}.log"]
    (line,) = files[0].read_text(encoding="utf-8").splitlines()
    return json.loads(line)


def test_foreign_repository_transcript_is_refused_and_logged_once(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _set_context_graph(repo, True)
    other = tmp_path / "other-repo"
    other.mkdir()
    records = [_message("f1", "user", "ours", repo), _message("f2", "assistant", "theirs", other)]
    transcript = _write(tmp_path / "session.jsonl", records)

    for _ in range(2):
        result = capture.capture_transcript(repo, str(transcript), SESSION)
        assert result["state"] == "refused" and result["reason"] == "foreign_repository"
    assert _events(repo) == 0
    # No event and no cursor: the one refusal line names the reason and the record.
    refusal = _only_refusal(repo)
    assert refusal["reason"] == "foreign_repository" and refusal["session_id"] == SESSION
    assert refusal["offset"] == transcript.read_bytes().index(b"\n") + 1


def test_message_without_cwd_and_malformed_inputs_are_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _set_context_graph(repo, True)
    no_cwd = _message("n1", "user", "no cwd here", repo)
    del no_cwd["cwd"]
    transcript = _write(tmp_path / "session.jsonl", [no_cwd])
    assert capture.capture_transcript(repo, str(transcript), SESSION)["reason"] == "missing_cwd"

    good = _write(tmp_path / "good.jsonl", [_message("g1", "user", "fine", repo)])
    for session in ("../escape", "a b", "", ".."):
        assert capture.capture_transcript(repo, str(good), session)["reason"] == "malformed_session_id"
    assert capture.capture_transcript(repo, "relative.jsonl", SESSION)["state"] == "refused"
    assert capture.capture_transcript(repo, str(tmp_path / "missing.jsonl"), SESSION)["state"] == "refused"
    not_jsonl = tmp_path / "session.txt"
    not_jsonl.write_text("{}\n", encoding="utf-8")
    assert capture.capture_transcript(repo, str(not_jsonl), SESSION)["state"] == "refused"
    assert _events(repo) == 0
    refusal = _only_refusal(repo)
    assert refusal["reason"] == "missing_cwd" and refusal["offset"] == 0


def test_exclusions_and_secret_redaction(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _set_context_graph(repo, True)
    secret_line = "deployalpha with api_key=supersecretvalue123 and sk-abcdefghijklmnop0123"
    long_tail = "longalpha " + ("lorem ipsum dolor sit amet " * 400) + "password=hunter2zeta endmarkeromega"
    records = [
        *_mixed_records(repo),
        _message("x1", "user", secret_line, repo),
        _message("x2", "assistant", long_tail, repo),
    ]
    transcript = _write(tmp_path / "session.jsonl", records)

    result = _drain(repo, transcript)
    assert result["captured"] == 4
    for excluded in ("thinkingalpha", "toolusealpha", "toolresultalpha", "sidechainalpha", "metaalpha"):
        assert context_graph.search(repo, excluded)["count"] == 0, excluded

    deploy = context_graph.search(repo, "deployalpha", full=True)["results"][0]["content"]
    assert "supersecretvalue123" not in deploy and "sk-abcdefghijklmnop0123" not in deploy
    assert "[redacted]" in deploy

    # A message longer than the redactor's output cap is redacted, not truncated.
    long_text = context_graph.search(repo, "longalpha", full=True)["results"][0]["content"]
    assert "hunter2zeta" not in long_text
    assert long_text.endswith("endmarkeromega")
    assert len(long_text) > len(long_tail) - 64


@pytest.mark.wall_clock_bound
def test_redaction_covers_the_whole_message_in_linear_time() -> None:
    plain = "line one\nline two\n" * 500
    assert redact_spans(plain) == plain
    # A quoted value is one span wherever it falls, but a quote never swallows the next lines.
    assert redact_spans(f'{plain}password = "{"alpha " * 400}tail" done') == f"{plain}password = [redacted] done"
    body = "secretline alpha\n" * 400
    assert redact_spans(f'{plain}password = "{body}tail" done') == (
        f'{plain}password = [redacted] alpha\n{body[17:]}tail" done'
    )
    # A 64 KiB unbroken run took the quadratic patterns longer than the hook timeout.
    started = time.monotonic()
    for blob in ("x" * 65536, "token" * 13107):
        assert redact_spans(blob) == blob
    assert time.monotonic() - started < 5.0 * wall_clock_scale()


def test_scan_window_without_a_message_still_moves_the_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    _set_context_graph(repo, True)
    monkeypatch.setattr(capture, "_TRANSCRIPT_CHUNK_BYTES", 256)
    monkeypatch.setattr(capture, "MAX_SCAN_BYTES", 4096)
    tool_result = _mixed_records(repo)[4]
    records = [{**tool_result, "uuid": f"r-{index}"} for index in range(60)]
    transcript = _write(
        tmp_path / "session.jsonl", [*records, _message("late", "user", "latealpha message", repo)]
    )

    result = capture.capture_transcript(repo, str(transcript), SESSION)
    assert result["reason"] == "scan_bound" and result["captured"] == 0
    assert _cursor(repo)["uuid"] == result["cursor"] != ""
    for _ in range(60):
        if result["captured"]:
            break
        result = capture.capture_transcript(repo, str(transcript), SESSION)
    assert result["captured"] == 1 and _cursor(repo)["uuid"] == "late"


def test_lone_surrogate_is_replaced_and_captured(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _set_context_graph(repo, True)
    transcript = _write(tmp_path / "session.jsonl", [_message("e1", "user", "cutalpha \ud83d", repo)])
    assert capture.capture_transcript(repo, str(transcript), SESSION)["captured"] == 1
    assert context_graph.search(repo, "cutalpha", full=True)["results"][0]["content"] == "cutalpha ?"


def test_malformed_record_stops_capture_before_it_and_logs_once(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _set_context_graph(repo, True)
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        json.dumps(_message("b1", "user", "before the bad line", repo))
        + "\nnot json at all\n"
        + json.dumps(_message("b2", "user", "after the bad line", repo))
        + "\n",
        encoding="utf-8",
    )
    first = capture.capture_transcript(repo, str(transcript), SESSION)
    assert first["reason"] == "malformed_record" and first["captured"] == 1
    assert _cursor(repo)["uuid"] == "b1"
    log = _capture_dir(repo) / f"{SESSION}.log"
    assert "malformed_transcript_record" in log.read_text(encoding="utf-8")
    capture.capture_transcript(repo, str(transcript), SESSION)
    assert len(log.read_text(encoding="utf-8").splitlines()) == 1
    assert context_graph.search(repo, "after")["count"] == 0


def test_disabled_context_graph_writes_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _set_context_graph(repo, False)
    transcript = _write(tmp_path / "session.jsonl", _mixed_records(repo))

    result = capture.capture_transcript(repo, str(transcript), SESSION)
    assert result["state"] == "disabled" and result["captured"] == 0
    assert not _capture_dir(repo).exists()
    _set_context_graph(repo, True)
    assert _events(repo) == 0


# --- the Stop hook ------------------------------------------------------------


def _payload(transcript: Path, **extra: object) -> dict:
    return {
        "session_id": SESSION,
        "transcript_path": str(transcript),
        "stop_hook_active": False,
        "hook_event_name": "Stop",
        **extra,
    }


def _run_stop(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    root: Path,
    payload: dict,
) -> str:
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    data = json.dumps(payload).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))
    assert hook.main(["--stop"]) == 0
    return capsys.readouterr().out


def _child_can_read(repo: Path) -> tuple[bool, str]:
    """Capability probe: can a child started like the hook's capture child open ``repo``?

    Probed, not assumed: some worker sandboxes deny a child that carries the
    launcher's PYTHONPATH access to paths outside the worktree (WinError 5).
    """

    argv, env = hook.module_launcher(hook.CLAUDE_CAPTURE_MODULE, repo)
    code = f"import pathlib; pathlib.Path({str(repo)!r}).resolve(strict=True)"
    probe = subprocess.run(
        [argv[0], "-c", code],
        capture_output=True,
        env={**os.environ, **env},
        timeout=120,
        check=False,
    )
    return probe.returncode == 0, probe.stderr.decode("utf-8", "replace")[-300:]


def test_stop_hook_captures_through_the_child_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path)
    _set_context_graph(repo, True)
    transcript = _write(tmp_path / "session.jsonl", _mixed_records(repo))
    readable, detail = _child_can_read(repo)
    if not readable:
        pytest.skip(f"capture child cannot open the test repository on this host: {detail}")

    # This test pins the wiring, not host speed: the child bounds its own loop
    # at MAX_RUN_SECONDS, so only the interpreter start-up backstop is widened.
    monkeypatch.setattr(hook, "CLAUDE_CAPTURE_TIMEOUT_SECONDS", 120.0)
    # The child may stop at its wall-clock bound on a slow host; the next Stop
    # resumes from the cursor until both final messages are in.
    for _ in range(4):
        assert _run_stop(monkeypatch, capsys, repo, _payload(transcript)) == ""
        if _events(repo) == 2:
            break
    assert _events(repo) == 2
    assert _cursor(repo)["uuid"] == "a1"
    assert not (_capture_dir(repo) / f"{SESSION}.log").exists()


def _review_card_root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    path = root.joinpath(*hook.TASK_QUEUE_DB_PARTS)
    path.parent.mkdir(parents=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE tasks (task_id TEXT PRIMARY KEY, status TEXT NOT NULL, "
            "worker_status TEXT, card_json TEXT NOT NULL DEFAULT '{}', "
            "archived_at TEXT NOT NULL DEFAULT '', origin_thread_id TEXT)"
        )
        conn.execute(
            "INSERT INTO tasks (task_id, status, origin_thread_id) VALUES ('NF-1', 'review', ?)",
            (SESSION,),
        )
        conn.commit()
    finally:
        conn.close()
    return root


def _launcher(code: str | None) -> object:
    def launcher(module: str, root: object = None) -> tuple[list[str], dict[str, str]]:
        if code is None:
            return [sys.executable, "-m", module], {}
        return [sys.executable, "-c", code], {"PYTHONPATH": os.pathsep}

    return launcher


@pytest.mark.parametrize(
    ("mode", "cause"),
    [
        ("not_importable_module", "exit_1"),
        ("no_package", "package_not_importable"),
        ("timeout", "timeout"),
        ("nonzero", "exit_3"),
    ],
)
def test_stop_output_is_byte_identical_when_capture_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    cause: str,
) -> None:
    root = _review_card_root(tmp_path)
    transcript = _write(tmp_path / "session.jsonl", [_message("h1", "user", "hello", root)])
    payload = _payload(transcript)

    with monkeypatch.context() as patch:
        patch.setattr(hook, "run_claude_stop_capture", lambda payload, root: "skipped")
        baseline = _run_stop(patch, capsys, root, payload)
    assert json.loads(baseline)["decision"] == "block"

    if mode == "not_importable_module":
        monkeypatch.setattr(hook, "CLAUDE_CAPTURE_MODULE", "aiworkhub.no_such_capture_module")
    elif mode == "no_package":
        monkeypatch.setattr(hook, "module_launcher", _launcher(None))
    elif mode == "timeout":
        monkeypatch.setattr(hook, "module_launcher", _launcher("import time; time.sleep(30)"))
        monkeypatch.setattr(hook, "CLAUDE_CAPTURE_TIMEOUT_SECONDS", 0.5)
    else:
        monkeypatch.setattr(hook, "module_launcher", _launcher("import sys; sys.exit(3)"))

    assert _run_stop(monkeypatch, capsys, root, payload) == baseline
    log = root / ".aiworkhub" / "runtime" / "context_capture" / "claude" / f"{SESSION}.log"
    assert json.loads(log.read_text(encoding="utf-8"))["cause"] == cause
    # Logged once per session: a second failing Stop leaves the one line.
    assert _run_stop(monkeypatch, capsys, root, payload) == baseline
    assert len(log.read_text(encoding="utf-8").splitlines()) == 1


def test_capture_child_keeps_inherited_pythonpath_and_ignores_the_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".aiworkhub").mkdir()
    transcript = _write(tmp_path / "s.jsonl", [])
    seen: dict = {}

    def child(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen.update(kwargs, argv=argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setenv("PYTHONPATH", "host-site")
    monkeypatch.setattr(hook, "module_launcher", lambda module, root=None: (["py"], {"PYTHONPATH": "pkg"}))
    monkeypatch.setattr(hook, "_run_hook_child", child)
    assert hook.run_claude_stop_capture(_payload(transcript), tmp_path) == "ran"
    assert seen["env"]["PYTHONPATH"] == os.pathsep.join(("pkg", "host-site"))
    assert seen["env"]["PYTHONSAFEPATH"] == "1"
    assert seen["argv"] == [
        "py", f"--repo={tmp_path.as_posix()}", f"--transcript={transcript}", f"--session-id={SESSION}"
    ]


def test_stop_without_transcript_or_runtime_root_spawns_nothing(tmp_path: Path) -> None:
    def explode(*args: object, **kwargs: object) -> object:
        raise AssertionError("no capture child may be spawned")

    original = hook.subprocess.run
    hook.subprocess.run = explode  # type: ignore[assignment]
    try:
        transcript = _write(tmp_path / "s.jsonl", [])
        assert hook.run_claude_stop_capture({"session_id": SESSION}, tmp_path) == "skipped"
        assert hook.run_claude_stop_capture(_payload(transcript), tmp_path) == "skipped"
        assert hook.run_claude_stop_capture(_payload(transcript, session_id="../x"), tmp_path) == "skipped"
        assert hook.run_claude_stop_capture("not a dict", tmp_path) == "skipped"
    finally:
        hook.subprocess.run = original  # type: ignore[assignment]
    assert not (tmp_path / ".aiworkhub").exists()


def test_hook_copy_is_identical_and_imports_nothing_from_aiworkhub(tmp_path: Path) -> None:
    source = _HOOK_SOURCE.read_bytes()
    assert _HOOK_COPY.read_bytes() == source
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and not (node.module or "").startswith("aiworkhub"), node.module
        elif isinstance(node, ast.Import):
            assert all(not alias.name.startswith("aiworkhub") for alias in node.names)

    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env.pop("CLAUDE_PROJECT_DIR", None)
    completed = subprocess.run(
        [sys.executable, str(_HOOK_COPY), "--stop"],
        input=json.dumps({"session_id": SESSION, "hook_event_name": "Stop"}).encode(),
        capture_output=True,
        cwd=tmp_path,
        env=env,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0
    assert completed.stdout == b""
