"""NF-2026-02519: a claude_cli rework resumes its predecessor session, slice 1.

Covers the four facts the card accepts on: the provider session id is kept
only when uuid-shaped; an eligible rework builds ``--resume <id>`` with a
findings-only prompt; an ineligible one records why and runs fresh; and only a
write-capable worker plan persists its session (reviewers and the manager loop
keep ``--no-session-persistence``).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import provider_usage  # noqa: E402
from aiworkhub import rework_session_resume as rsr  # noqa: E402
from aiworkhub import runtime_adapters as ra  # noqa: E402

_TASK_ID = "needfix-NF-2026-02519"
_PREDECESSOR = "be85b45e8de8432f9c35a37e7c1c0de7"
_REQUEST_ID = "01d0b3c3189b440e97c261037a161a49"
_SESSION_ID = "4a173191-d2d6-493f-a20a-2bac177589b6"
_MODEL = "claude-opus-5"


def _card(**extra: Any) -> dict[str, Any]:
    card: dict[str, Any] = {
        "task_id": _TASK_ID,
        "rework_predecessor": {
            "schema_id": rsr.REWORK_PREDECESSOR_SCHEMA_ID,
            "request_id": _PREDECESSOR,
            "workspace": "w",
            "changed_path_hashes": {},
        },
        "review_feedback": {
            "instruction": "reject:candidate_code src/x.py:10-14 drops the error path",
            "residual_identities": [
                {"path": "src/x.py", "start_line": 10, "end_line": 14, "rule": "fail_closed"},
            ],
        },
        "allowed_writes": ["src/x.py", "tests/test_x.py"],
        "validation": ["python -m pytest -q tests/test_x.py"],
        "scope_amendments": [{"added": ["tests/test_y.py"], "reason": "split test"}],
    }
    card.update(extra)
    return card


def _events(
    cwd: str,
    *,
    adapter_id: str = "claude_cli",
    model: str = _MODEL,
    session_id: Any = _SESSION_ID,
    task_id: str = _TASK_ID,
) -> list[dict[str, Any]]:
    return [
        {
            "request_id": _PREDECESSOR,
            "task_id": task_id,
            "adapter_id": adapter_id,
            "model": model,
            "state": "starting",
            "worker_cwd": cwd,
        },
        {
            "request_id": _PREDECESSOR,
            "task_id": task_id,
            "adapter_id": adapter_id,
            "model": model,
            "state": "succeeded",
            "usage": {"init_summary": {"tools": 3, "session_id": session_id}},
        },
    ]


def _fake_claude(tmp_path: Path) -> Path:
    """A real file at mode 0755 created without a chmod call (sandbox-safe)."""

    fake = tmp_path / "claude"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    handle = os.open(fake, flags, 0o755)
    with os.fdopen(handle, "wb") as stream:
        stream.write(b"#!/bin/sh\nexit 0\n")
    return fake


def _plan(tmp_path: Path, prompt: str = "build this", **kwargs: Any) -> ra.RuntimeAdapterPlan:
    kwargs.setdefault("executable_overrides", {"claude_cli": str(_fake_claude(tmp_path))})
    kwargs.setdefault(
        "outer_sandbox_backend",
        ra.WINDOWS_APPCONTAINER_SANDBOX_BACKEND if os.name == "nt" else None,
    )
    return ra.build_adapter_command("claude_cli", prompt, tmp_path, **kwargs)


# --- session id capture ----------------------------------------------------


def test_valid_session_id_accepts_only_one_uuid():
    assert rsr.valid_session_id(_SESSION_ID) == _SESSION_ID
    for bad in (None, 7, "", "not-a-uuid", _SESSION_ID + "x", " " + _SESSION_ID[1:],
                _SESSION_ID.replace("-", "_"), "../" + _SESSION_ID[3:]):
        assert rsr.valid_session_id(bad) is None


def test_init_summary_keeps_a_uuid_session_id_and_drops_a_malformed_one():
    init = {"type": "system", "subtype": "init", "tools": ["Read"], "session_id": _SESSION_ID}
    assert provider_usage._claude_init_summary(init)["session_id"] == _SESSION_ID
    malformed = {**init, "session_id": "--dangerous-flag"}
    summary = provider_usage._claude_init_summary(malformed)
    assert "session_id" not in summary
    assert summary["tools"] == 1


# --- resume decision ---------------------------------------------------------


def _decide(tmp_path: Path, card: Mapping[str, Any] | None = None, **event_kw: Any):
    cwd = str(tmp_path)
    record = rsr.predecessor_session_record(None, _events(cwd, **event_kw))
    return rsr.resume_decision(card if card is not None else _card(), record,
                               "claude_cli", _MODEL, cwd)


def test_eligible_rework_resumes_the_predecessor_session(tmp_path):
    assert _decide(tmp_path) == {"resume_session_id": _SESSION_ID}


@pytest.mark.parametrize(
    ("event_kw", "reason"),
    [
        ({"session_id": None}, rsr.FALLBACK_SESSION_MISSING),
        ({"session_id": "nope"}, rsr.FALLBACK_SESSION_MISSING),
        ({"task_id": "another-task"}, rsr.FALLBACK_SESSION_MISSING),
        ({"adapter_id": "codex_cli"}, rsr.FALLBACK_ADAPTER_CHANGED),
        ({"model": "claude-sonnet-5"}, rsr.FALLBACK_MODEL_CHANGED),
    ],
)
def test_ineligible_predecessor_falls_back_with_a_named_reason(tmp_path, event_kw, reason):
    assert _decide(tmp_path, **event_kw) == {"fallback_reason": reason}


def test_a_current_adapter_change_is_adapter_changed(tmp_path):
    cwd = str(tmp_path)
    record = rsr.predecessor_session_record(None, _events(cwd))
    decision = rsr.resume_decision(_card(), record, "opencode_cli", _MODEL, cwd)
    assert decision == {"fallback_reason": rsr.FALLBACK_ADAPTER_CHANGED}


def test_a_new_worktree_is_cwd_changed(tmp_path):
    record = rsr.predecessor_session_record(None, _events(str(tmp_path / "old")))
    decision = rsr.resume_decision(_card(), record, "claude_cli", _MODEL, str(tmp_path / "new"))
    assert decision == {"fallback_reason": rsr.FALLBACK_CWD_CHANGED}


def test_a_first_attempt_is_not_rework(tmp_path):
    card = {"task_id": _TASK_ID, "allowed_writes": ["src/x.py"]}
    assert _decide(tmp_path, card) == {"fallback_reason": rsr.FALLBACK_NOT_REWORK}


def test_a_read_only_card_never_resumes(tmp_path):
    # build_runtime_command refuses --resume for a read-only worker.
    decision = _decide(tmp_path, _card(read_only=True))
    assert decision == {"fallback_reason": rsr.FALLBACK_READ_ONLY}


def test_an_exception_while_deciding_falls_back_and_never_raises(tmp_path):
    class Exploding(dict):
        def get(self, *_args, **_kwargs):
            raise RuntimeError("boom")

    record = rsr.predecessor_session_record(None, _events(str(tmp_path)))
    decision = rsr.resume_decision(Exploding(_card()), record, "claude_cli", _MODEL,
                                   str(tmp_path))
    assert decision == {"fallback_reason": rsr.FALLBACK_SESSION_MISSING}

    def broken_loader(_request_id: str):
        raise OSError("ledger unreadable")

    prompt, session_id, record_out = rsr.plan_rework_launch(
        _card(), task_id=_TASK_ID, request_id=_REQUEST_ID, adapter_id="claude_cli",
        model=_MODEL, cwd=str(tmp_path), load_predecessor_events=broken_loader,
    )
    assert (prompt, session_id) == (None, None)
    assert record_out["resume_fallback_reason"] == rsr.FALLBACK_SESSION_MISSING


# --- launch plan: fake adapter -------------------------------------------------


def test_rework_launch_builds_resume_argv_and_findings_only_prompt(tmp_path):
    cwd = str(tmp_path)
    loaded: list[str] = []

    def loader(request_id: str):
        loaded.append(request_id)
        return _events(cwd)

    prompt, session_id, record = rsr.plan_rework_launch(
        _card(), task_id=_TASK_ID, request_id=_REQUEST_ID, adapter_id="claude_cli",
        model=_MODEL, cwd=cwd, load_predecessor_events=loader,
    )
    assert loaded == [_PREDECESSOR]
    assert session_id == _SESSION_ID
    assert record["resumed"] is True and record["resume_session_id"] == _SESSION_ID
    assert record["predecessor_request_id"] == _PREDECESSOR
    assert "resume_fallback_reason" not in record

    assert prompt is not None
    assert f"task_id: {_TASK_ID}" in prompt
    assert f"request_id: {_REQUEST_ID}" in prompt
    assert f"predecessor_request_id: {_PREDECESSOR}" in prompt
    assert "src/x.py:10-14 drops the error path" in prompt
    assert '"start_line":10' in prompt and '"end_line":14' in prompt
    assert "scope_amendments" in prompt and "tests/test_y.py" in prompt
    assert rsr.DO_NOT_REEXPLORE_LINE in prompt

    plan = _plan(tmp_path, prompt, resume_session_id=session_id)
    assert plan.launchable, plan.validation_reason
    index = plan.argv.index("--resume")
    assert plan.argv[index + 1] == _SESSION_ID
    assert "--no-session-persistence" not in plan.argv
    assert plan.stdin_text == prompt
    assert prompt not in plan.argv


@pytest.mark.parametrize(
    ("event_kw", "adapter_id", "reason"),
    [
        ({"session_id": None}, "claude_cli", rsr.FALLBACK_SESSION_MISSING),
        ({"adapter_id": "codex_cli"}, "claude_cli", rsr.FALLBACK_ADAPTER_CHANGED),
        ({}, "codex_cli", rsr.FALLBACK_ADAPTER_CHANGED),
    ],
)
def test_ineligible_rework_records_the_fallback_reason(tmp_path, event_kw, adapter_id, reason):
    cwd = str(tmp_path)
    prompt, session_id, record = rsr.plan_rework_launch(
        _card(), task_id=_TASK_ID, request_id=_REQUEST_ID, adapter_id=adapter_id,
        model=_MODEL, cwd=cwd, load_predecessor_events=lambda _rid: _events(cwd, **event_kw),
    )
    assert (prompt, session_id) == (None, None)
    assert record == {"schema_id": rsr.SCHEMA_ID, "resumed": False,
                      "resume_fallback_reason": reason}


def test_a_non_rework_launch_never_reads_the_ledger(tmp_path):
    def loader(_request_id: str):
        raise AssertionError("a first attempt has no predecessor to read")

    _prompt, session_id, record = rsr.plan_rework_launch(
        {"task_id": _TASK_ID}, task_id=_TASK_ID, request_id=_REQUEST_ID,
        adapter_id="claude_cli", model=_MODEL, cwd=str(tmp_path),
        load_predecessor_events=loader,
    )
    assert session_id is None
    assert record["resume_fallback_reason"] == rsr.FALLBACK_NOT_REWORK


def test_a_card_naming_another_task_never_resumes(tmp_path):
    cwd = str(tmp_path)
    _prompt, session_id, record = rsr.plan_rework_launch(
        _card(task_id="other-task"), task_id=_TASK_ID, request_id=_REQUEST_ID,
        adapter_id="claude_cli", model=_MODEL, cwd=cwd,
        load_predecessor_events=lambda _rid: _events(cwd),
    )
    assert session_id is None
    assert record["resume_fallback_reason"] == rsr.FALLBACK_SESSION_MISSING


# --- argv shape --------------------------------------------------------------


def test_write_worker_persists_its_session_and_read_only_does_not(tmp_path):
    worker = _plan(tmp_path)
    assert worker.argv, worker.validation_reason
    assert "--no-session-persistence" not in worker.argv
    assert "--resume" not in worker.argv
    reviewer = _plan(tmp_path, read_only=True)
    assert reviewer.argv, reviewer.validation_reason
    assert "--no-session-persistence" in reviewer.argv
    assert "--resume" not in reviewer.argv


def test_manager_host_plan_keeps_no_session_persistence(tmp_path):
    plan = ra.build_runtime_command(
        "claude_cli", "manage", tmp_path,
        executable_overrides={"claude_cli": str(_fake_claude(tmp_path))},
        _manager_host=True,
    )
    assert plan.argv, plan.validation_reason
    assert "--no-session-persistence" in plan.argv
    assert "--resume" not in plan.argv


@pytest.mark.parametrize(
    ("adapter_id", "kwargs", "reason"),
    [
        ("codex_cli", {}, "resume_session_id_unsupported_adapter"),
        ("opencode_cli", {}, "resume_session_id_unsupported_adapter"),
        ("claude_cli", {"read_only": True}, "resume_session_id_requires_write_worker"),
        ("claude_cli", {"_manager_host": True}, "resume_session_id_requires_write_worker"),
    ],
)
def test_resume_outside_a_claude_write_worker_is_an_invalid_plan(
    tmp_path, adapter_id, kwargs, reason
):
    plan = ra.build_runtime_command(
        adapter_id, "p", tmp_path, resume_session_id=_SESSION_ID, **kwargs
    )
    assert plan.launchable is False
    assert plan.argv == []
    assert plan.validation_reason == reason


@pytest.mark.parametrize("bad", ["", "nope", "--model", _SESSION_ID + " "])
def test_a_malformed_resume_id_is_an_invalid_plan(tmp_path, bad):
    plan = ra.build_runtime_command("claude_cli", "p", tmp_path, resume_session_id=bad)
    assert plan.launchable is False
    assert plan.validation_reason == "resume_session_id_malformed"


def test_no_worker_plan_sets_claude_config_dir(tmp_path):
    """The transcript stays the CLI's own file: AIWorkHub never relocates it."""

    plan = _plan(tmp_path, "fix it", resume_session_id=_SESSION_ID)
    assert not any("CLAUDE_CONFIG_DIR" in token for token in plan.argv)
    env = ra.claude_advisor_worker_env(plan)
    assert "CLAUDE_CONFIG_DIR" not in env


# --- production wiring ---------------------------------------------------------


def test_the_isolated_launch_path_owns_the_resume_wiring():
    """Every production worker launches through ``launch_isolated``; the
    test-only direct path in ``process_launcher`` stays untouched (ratchet)."""

    import inspect

    from aiworkhub import process_launcher, process_launcher_launch_isolated as pli

    # A function-local import: no module-level alias, so no new launch seam.
    assert not hasattr(pli, "_rework_session_resume")
    # The real manager owns the ledger loader the wiring hands over; without
    # it every production rework would silently record session_missing.
    assert callable(getattr(process_launcher.ProcessManager, "_request_events", None))
    assert 'getattr(self, "_request_events", None)' in inspect.getsource(pli.launch_isolated)
    source = inspect.getsource(pli.launch_isolated)
    assert "from . import rework_session_resume as _rework_session_resume" in source
    assert "_rework_session_resume.plan_rework_launch(" in source
    assert "cwd=_worker_launch_cwd(workspace.path)" in source
    assert "prompt = resume_prompt or build_worker_prompt(" in source
    assert '{"resume_session_id": resume_session_id}' in source
    assert source.count('"rework_session_resume": resume_record,') == 2
    assert source.count('"worker_cwd": launch_cwd,') == 2
    assert "rework_session_resume" not in inspect.getsource(process_launcher)
