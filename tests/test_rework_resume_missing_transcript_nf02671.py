"""NF-2026-02671: a rework resumes only when the provider transcript exists.

``claude --resume <id>`` exits "No conversation found" when the transcript was
pruned or lives under another config dir.  The resume decision therefore checks
the transcript and falls back to a fresh run with ``transcript_missing``; an
unknown location or a failing probe fails safe to fresh.  Existing decisions
and reasons are unchanged.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import rework_session_resume as rsr  # noqa: E402

_TASK_ID = "needfix-NF-2026-02671"
_PREDECESSOR = "be85b45e8de8432f9c35a37e7c1c0de7"
_REQUEST_ID = "01d0b3c3189b440e97c261037a161a49"
_SESSION_ID = "4a173191-d2d6-493f-a20a-2bac177589b6"
_MODEL = "claude-opus-5"


def _card() -> dict[str, Any]:
    return {
        "task_id": _TASK_ID,
        "rework_predecessor": {
            "schema_id": rsr.REWORK_PREDECESSOR_SCHEMA_ID,
            "request_id": _PREDECESSOR,
            "workspace": "w",
            "changed_path_hashes": {},
        },
        "review_feedback": {"instruction": "reject:candidate_code src/x.py:10-14"},
        "allowed_writes": ["src/x.py"],
    }


def _events(cwd: str) -> list[dict[str, Any]]:
    base = {
        "request_id": _PREDECESSOR,
        "task_id": _TASK_ID,
        "adapter_id": "claude_cli",
        "model": _MODEL,
    }
    return [
        {**base, "state": "starting", "worker_cwd": cwd},
        {**base, "state": "succeeded",
         "usage": {"init_summary": {"session_id": _SESSION_ID}}},
    ]


def _write_transcript(config_dir: Path, cwd: str) -> Path:
    project = re.sub(r"[^A-Za-z0-9]", "-", cwd)
    path = config_dir / "projects" / project / f"{_SESSION_ID}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("{}\n", encoding="utf-8")
    return path


def _plan(cwd: str, probe: Any):
    return rsr.plan_rework_launch(
        _card(), task_id=_TASK_ID, request_id=_REQUEST_ID, adapter_id="claude_cli",
        model=_MODEL, cwd=cwd,
        load_predecessor_events=lambda _rid: _events(cwd),
        transcript_exists=probe,
    )


def test_transcript_present_keeps_the_resume(tmp_path):
    cwd = str(tmp_path / "worktree")
    config = tmp_path / "home" / ".claude"
    _write_transcript(config, cwd)
    prompt, session_id, record = _plan(cwd, rsr.claude_transcript_probe(config, cwd))
    assert session_id == _SESSION_ID and prompt is not None
    assert record["resumed"] is True and "resume_fallback_reason" not in record


def test_transcript_missing_falls_back_fresh_with_a_named_reason(tmp_path):
    cwd = str(tmp_path / "worktree")
    config = tmp_path / "home" / ".claude"
    config.mkdir(parents=True)
    prompt, session_id, record = _plan(cwd, rsr.claude_transcript_probe(config, cwd))
    assert (prompt, session_id) == (None, None)
    assert record == {
        "schema_id": rsr.SCHEMA_ID,
        "resumed": False,
        "resume_fallback_reason": rsr.FALLBACK_TRANSCRIPT_MISSING,
    }
    assert rsr.FALLBACK_TRANSCRIPT_MISSING == "transcript_missing"
    assert rsr.FALLBACK_REASONS[-1] == rsr.FALLBACK_TRANSCRIPT_MISSING


def test_transcript_under_another_config_dir_is_missing(tmp_path):
    cwd = str(tmp_path / "worktree")
    _write_transcript(tmp_path / "other" / ".claude", cwd)
    probe = rsr.claude_transcript_probe(tmp_path / "home" / ".claude", cwd)
    assert probe(_SESSION_ID) is False


def test_transcript_for_another_cwd_is_missing(tmp_path):
    config = tmp_path / ".claude"
    _write_transcript(config, str(tmp_path / "old"))
    assert rsr.claude_transcript_probe(config, str(tmp_path / "new"))(_SESSION_ID) is False


def test_unknown_config_dir_fails_safe_to_fresh(tmp_path):
    cwd = str(tmp_path)
    assert rsr.claude_config_dir(None, {}) is None
    _prompt, session_id, record = _plan(cwd, rsr.claude_transcript_probe(None, cwd))
    assert session_id is None
    assert record["resume_fallback_reason"] == rsr.FALLBACK_TRANSCRIPT_MISSING


@pytest.mark.parametrize("bad", ["", "../x", "--resume", _SESSION_ID + "x"])
def test_probe_refuses_a_malformed_session_id(tmp_path, bad):
    assert rsr.claude_transcript_probe(tmp_path, str(tmp_path))(bad) is False


def test_a_raising_or_non_true_probe_is_transcript_missing(tmp_path):
    cwd = str(tmp_path)

    def boom(_session_id: str) -> bool:
        raise OSError("unreadable")

    for probe in (boom, lambda _s: None, lambda _s: 1):
        _prompt, session_id, record = _plan(cwd, probe)
        assert session_id is None
        assert record["resume_fallback_reason"] == rsr.FALLBACK_TRANSCRIPT_MISSING


def test_config_dir_prefers_an_explicit_env_then_request_home(tmp_path):
    assert rsr.claude_config_dir(tmp_path, {"CLAUDE_CONFIG_DIR": str(tmp_path / "c")}) == (
        tmp_path / "c"
    )
    assert rsr.claude_config_dir(tmp_path, {"CLAUDE_CONFIG_DIR": " "}) == tmp_path / ".claude"
    assert rsr.claude_config_dir(tmp_path, None) == tmp_path / ".claude"


def test_earlier_reasons_win_over_the_transcript_check(tmp_path):
    cwd = str(tmp_path)

    def must_not_run(_session_id: str) -> bool:
        raise AssertionError("an earlier fallback decides before the transcript probe")

    decision = rsr.resume_decision(
        _card(), rsr.predecessor_session_record(None, _events(cwd)),
        "claude_cli", _MODEL, str(tmp_path / "elsewhere"), transcript_exists=must_not_run,
    )
    assert decision == {"fallback_reason": rsr.FALLBACK_CWD_CHANGED}


def test_without_a_probe_the_decision_is_unchanged(tmp_path):
    cwd = str(tmp_path)
    decision = rsr.resume_decision(
        _card(), rsr.predecessor_session_record(None, _events(cwd)),
        "claude_cli", _MODEL, cwd,
    )
    assert decision == {"resume_session_id": _SESSION_ID}


# --- backstop: a resumed run that still exits "No conversation found" ---------

_MISS_LINE = "No conversation found with session ID: " + _SESSION_ID + "\n"


def test_strip_resume_args_removes_exactly_one_adjacent_pair():
    argv = ["claude", "-p", "--resume", _SESSION_ID, "--model", "m"]
    assert rsr.strip_resume_args(argv, _SESSION_ID) == ["claude", "-p", "--model", "m"]
    assert rsr.strip_resume_args(argv + ["--resume", _SESSION_ID], _SESSION_ID) is None
    assert rsr.strip_resume_args(["claude", "--resume", "other"], _SESSION_ID) is None
    assert rsr.strip_resume_args(["claude", "-p"], _SESSION_ID) is None
    assert rsr.strip_resume_args("claude --resume", _SESSION_ID) is None


def test_missing_transcript_signature_needs_small_readable_logs(tmp_path):
    miss = tmp_path / "miss.log"
    miss.write_text(_MISS_LINE, encoding="utf-8")
    quiet = tmp_path / "quiet.log"
    quiet.write_text("", encoding="utf-8")
    big = tmp_path / "big.log"
    big.write_text(
        _MISS_LINE + "x" * rsr.MAX_MISSING_TRANSCRIPT_OUTPUT_BYTES, encoding="utf-8"
    )
    assert rsr.output_signals_missing_transcript(quiet, miss) is True
    assert rsr.output_signals_missing_transcript(quiet) is False
    assert rsr.output_signals_missing_transcript(miss, big) is False
    assert rsr.output_signals_missing_transcript(miss, tmp_path / "absent.log") is False


class _FakeManager:
    def __init__(self, process_dir: Path) -> None:
        self.process_dir = process_dir
        self.repo = process_dir
        self._popen = None
        self.events: list[dict[str, Any]] = []
        self.registered: list[dict[str, Any]] = []

    def _append_event(self, event: dict[str, Any]) -> dict[str, Any]:
        self.events.append(event)
        return event


def _resumed_request(tmp_path: Path):
    import json

    from aiworkhub import process_launcher_launch_isolated as launch_isolated

    process_dir = tmp_path / "process"
    process_dir.mkdir()
    argv = ["claude", "-p", "--resume", _SESSION_ID, "--model", "m"]
    paths = {
        key: process_dir / f"{_REQUEST_ID}.{key}"
        for key in ("status", "stdout", "stderr", "cancel")
    }
    paths["stdout"].write_text("", encoding="utf-8")
    paths["stderr"].write_text(_MISS_LINE, encoding="utf-8")
    prompt_path, spec_path = launch_isolated.relaunch_input_paths(process_dir, _REQUEST_ID)
    prompt_path.write_bytes(b"findings only")
    spec_path.write_text(json.dumps({"argv": argv, "stdin_text_bytes": 13}), encoding="utf-8")
    full_prompt = b"FULL worker prompt with objective and acceptance"
    rsr.fresh_prompt_path(process_dir, _REQUEST_ID).write_bytes(full_prompt)
    metadata = {
        "task_id": _TASK_ID, "runner": "claude_sonnet-5", "topic": "t", "model": _MODEL,
        "adapter_id": "claude_cli", "worker_argv": argv, "worker_cwd": str(tmp_path),
        "supervisor_status_path": str(paths["status"]), "stdout_path": str(paths["stdout"]),
        "stderr_path": str(paths["stderr"]), "cancel_path": str(paths["cancel"]),
        "timeout_seconds": 30,
        "rework_session_resume": {
            "schema_id": rsr.SCHEMA_ID, "resumed": True, "resume_session_id": _SESSION_ID,
        },
    }
    metadata_path = process_dir / f"{_REQUEST_ID}.metadata.json"
    return _FakeManager(process_dir), metadata, metadata_path, full_prompt


def test_resumed_run_with_no_conversation_is_relaunched_fresh_once(tmp_path, monkeypatch):
    import json

    from aiworkhub import process_launcher_launch_isolated as launch_isolated

    manager, metadata, metadata_path, full_prompt = _resumed_request(tmp_path)
    spawns: list[dict[str, Any]] = []

    def fake_spawn(_manager: Any, **kwargs: Any):
        spawns.append(kwargs)
        return object(), 4242, ""

    monkeypatch.setattr(launch_isolated, "spawn_relaunched_supervisor", fake_spawn)

    def fake_register(_manager: Any, **kwargs: Any) -> dict[str, Any]:
        manager.registered.append(kwargs)
        return {"state": "running", "request_id": kwargs["request_id"]}

    monkeypatch.setattr(launch_isolated, "register_relaunched_worker", fake_register)

    def relaunch(meta: dict[str, Any]):
        return launch_isolated.relaunch_fresh_after_missing_transcript(
            manager, request_id=_REQUEST_ID, metadata_path=metadata_path,
            metadata=meta, workspace=object(),
        )

    event = relaunch(metadata)
    assert event == {"state": "running", "request_id": _REQUEST_ID}
    assert len(spawns) == 1
    assert "--resume" not in spawns[0]["worker_argv"]
    assert spawns[0]["worker_argv"] == ["claude", "-p", "--model", "m"]
    assert spawns[0]["stdin_payload"] == full_prompt
    persisted = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert persisted["fresh_relaunch_count"] == 1
    assert persisted["worker_argv"] == spawns[0]["worker_argv"]
    assert persisted["rework_session_resume"]["resumed"] is False
    assert persisted["rework_session_resume"]["resume_fallback_reason"] == (
        rsr.FALLBACK_TRANSCRIPT_MISSING
    )
    # The resumed attempt's own log is kept as evidence, never deleted.
    assert _MISS_LINE in (
        Path(persisted["fresh_relaunch"]["attempt1_paths"]["stderr"]).read_text(encoding="utf-8")
    )

    # A second miss is final: no second relaunch, today's worker_failed follows.
    Path(metadata["stderr_path"]).write_text(_MISS_LINE, encoding="utf-8")
    assert relaunch(persisted) is None
    assert len(spawns) == 1


def test_no_relaunch_without_the_signature_or_a_resumed_launch(tmp_path, monkeypatch):
    from aiworkhub import process_launcher_launch_isolated as launch_isolated

    manager, metadata, metadata_path, _full = _resumed_request(tmp_path)
    monkeypatch.setattr(
        launch_isolated, "spawn_relaunched_supervisor",
        lambda *_a, **_k: pytest.fail("must not spawn"),
    )

    def relaunch(meta: dict[str, Any]):
        return launch_isolated.relaunch_fresh_after_missing_transcript(
            manager, request_id=_REQUEST_ID, metadata_path=metadata_path,
            metadata=meta, workspace=object(),
        )

    not_resumed = {**metadata, "rework_session_resume": {"resumed": False}}
    assert relaunch(not_resumed) is None
    Path(metadata["stderr_path"]).write_text("some other failure\n", encoding="utf-8")
    assert relaunch(metadata) is None
