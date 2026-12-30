"""NF-2026-03401: the gap between two host-stage polls of a detached accept is visible.

While ``wait_out_host_pending`` sleeps between two polls the inner accept's
``.accept-in-flight`` marker is absent, but ``running.lock`` and ``job.json`` stand.
The Stop hook counts such a live job as an accept in flight, and the job record
names the wait (``waiting_host_stage``) instead of ``finishing``.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import accept_job  # noqa: E402
from aiworkhub import host_validation_stage as hvs  # noqa: E402
from aiworkhub import tool_guard_hook as hook  # noqa: E402

import test_accept_job_heartbeat_nf02994 as _hb  # noqa: E402
from test_accept_job_heartbeat_nf02994 import _card_seams  # noqa: E402,F401 -- autouse fixture
from test_manager_stop_guard_nf02110 import _db, _dead_pid, _payload  # noqa: E402

SESSION = "claude-session-A"
TASK = "NF-1"
PHASE = "combined_tree_gate"
MARKER = {"ok": False, "error": "accept_in_progress", "phase": PHASE, "updated_at": "2026-01-01T00:00:00+00:00"}


def _job(
    root: Path,
    name: str = "job-a",
    *,
    task_id: Any = TASK,
    pid: Any = None,
    age: timedelta = timedelta(0),
    running: bool = True,
    text: str | None = None,
) -> Path:
    directory = root.joinpath(*hook.ACCEPT_JOB_ROOT_PARTS) / name
    directory.mkdir(parents=True, exist_ok=True)
    if running:
        (directory / hook.ACCEPT_JOB_RUNNING_FILE).write_text("{}", encoding="utf-8")
    record = {
        "task_id": task_id,
        "owner": {"pid": os.getpid() if pid is None else pid},
        "updated_at": (datetime.now(timezone.utc) - age).isoformat(),
    }
    (directory / hook.ACCEPT_JOB_FILE).write_text(
        json.dumps(record) if text is None else text, encoding="utf-8"
    )
    return directory


def test_hook_constants_are_pinned_to_the_accept_job_owner() -> None:
    assert tuple(accept_job.JOB_ROOT.parts) == hook.ACCEPT_JOB_ROOT_PARTS
    assert accept_job.JOB_FILE == hook.ACCEPT_JOB_FILE
    assert hvs.RUNNING_FILE == hook.ACCEPT_JOB_RUNNING_FILE
    assert accept_job.ACCEPT_JOB_STALL_S == hook.ACCEPT_JOB_STALL_SECONDS
    assert accept_job.STAGE_WAITING_HOST == "waiting_host_stage"
    assert accept_job.STAGE_WAITING_HOST not in (accept_job.STAGE_FINISHING, accept_job.STAGE_UNREPORTED)


def test_a_review_card_whose_detached_job_is_live_allows_the_stop(tmp_path: Path) -> None:
    _db(tmp_path, [(TASK, "review", SESSION, None)])
    _job(tmp_path)
    assert hook.stop_decision(_payload(), tmp_path) is None


def test_a_live_job_hides_only_its_own_card(tmp_path: Path) -> None:
    _db(tmp_path, [(TASK, "review", SESSION, None), ("NF-2", "review", SESSION, None)])
    _job(tmp_path)
    reason = hook.stop_decision(_payload(), tmp_path)
    assert reason is not None and "NF-2" in reason and TASK not in reason


@pytest.mark.parametrize(
    "kwargs",
    [
        {"pid": "dead"},
        {"age": timedelta(seconds=accept_job.ACCEPT_JOB_STALL_S + 5)},
        {"running": False},
        {"text": "not json"},
        {"text": "[1]"},
        {"text": json.dumps({"task_id": TASK, "pad": "x" * 5000})},
        {"task_id": ""},
        {"task_id": 7},
        {"pid": True},
        {"text": json.dumps({"task_id": TASK, "owner": {"pid": 1}, "updated_at": "2026-01-01T00:00:00"})},
    ],
    ids=["dead-pid", "stale", "no-lock", "not-json", "list", "oversized", "empty-id", "int-id", "bool-pid", "naive"],
)
def test_a_job_that_is_not_live_still_blocks(tmp_path: Path, kwargs: dict[str, Any]) -> None:
    _db(tmp_path, [(TASK, "review", SESSION, None)])
    if kwargs.get("pid") == "dead":
        kwargs = {**kwargs, "pid": _dead_pid()}
    _job(tmp_path, **kwargs)
    reason = hook.stop_decision(_payload(), tmp_path)
    assert reason is not None and TASK in reason


def test_a_missing_job_directory_still_blocks(tmp_path: Path) -> None:
    _db(tmp_path, [(TASK, "review", SESSION, None)])
    reason = hook.stop_decision(_payload(), tmp_path)
    assert reason is not None and TASK in reason


def test_a_directory_without_a_lock_is_never_opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for index in range(20):
        _job(tmp_path, f"done-{index}", running=False)
    opened: list[str] = []
    real_open = open

    def _recording(path: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", _recording)
    assert hook._accept_in_flight_task_ids(tmp_path, datetime.now(timezone.utc)) == set()
    assert not [path for path in opened if path.endswith(hook.ACCEPT_JOB_FILE)]


def test_a_live_job_sorting_last_is_found_past_the_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook, "_ACCEPT_MARKERS_MAX", 3)
    for index in range(10):
        _job(tmp_path, f"a-done-{index}", running=False)
    _job(tmp_path, "z-live")
    assert hook._accept_in_flight_task_ids(tmp_path, datetime.now(timezone.utc)) == {TASK}


def _record_stage(directory: Path) -> str:
    return _hb._record(directory)["progress"]["stage"]


def test_the_sleep_between_two_polls_names_the_wait(tmp_path, monkeypatch):
    directory = _hb._start_unrun(tmp_path, monkeypatch)
    token = _hb._record(directory)["token"]
    answers = [{"ok": False, "error": hvs.PENDING_REFUSAL}, {"ok": True}]
    seen: list[dict[str, Any]] = []

    def _run() -> dict[str, Any]:
        return answers.pop(0)

    def _sleep(_seconds: float) -> None:
        reply = accept_job.peek(tmp_path, _hb.REQUEST_ID, _hb.TASK_ID, lambda: None)
        assert reply is not None
        seen.append({"stage": _record_stage(directory), "reply": reply})

    accept_job.run_job(
        directory, token, "aj-x", _hb.REQUEST_ID, _hb.TASK_ID, "d", _run, sleep_fn=_sleep,
        in_flight=lambda: None,
    )

    assert len(seen) == 1
    assert seen[0]["stage"] == accept_job.STAGE_WAITING_HOST
    assert seen[0]["reply"]["state"] == accept_job.STATE_VALIDATING
    assert seen[0]["reply"]["phase"] == accept_job.STAGE_WAITING_HOST
    assert seen[0]["reply"]["hint"] != accept_job.FINISHING_HINT
    assert seen[0]["reply"]["progress"]["stage"] == accept_job.STAGE_WAITING_HOST


def test_after_the_last_poll_the_stage_reads_finishing_again(tmp_path, monkeypatch):
    directory = _hb._start_unrun(tmp_path, monkeypatch)
    probes = iter([MARKER])
    beat = accept_job._Heartbeat(
        directory, _hb._record(directory)["token"], lambda: next(probes, None)
    )
    assert beat.beat() is True
    assert _record_stage(directory) == PHASE

    stages: list[str] = []
    beat.sleeping(lambda _s: stages.append(_record_stage(directory)))(15.0)
    assert stages == [accept_job.STAGE_WAITING_HOST]

    assert beat.beat() is True
    assert _record_stage(directory) == accept_job.STAGE_FINISHING
    reply = accept_job.peek(tmp_path, _hb.REQUEST_ID, _hb.TASK_ID, lambda: None)
    assert reply is not None
    assert reply["phase"] == accept_job.STAGE_FINISHING
    assert reply["hint"] == accept_job.FINISHING_HINT


def test_a_sleep_that_raises_still_clears_the_wait(tmp_path, monkeypatch):
    directory = _hb._start_unrun(tmp_path, monkeypatch)
    beat = accept_job._Heartbeat(directory, _hb._record(directory)["token"], lambda: None)

    def _boom(_seconds: float) -> None:
        raise OSError("sleep interrupted")

    with pytest.raises(OSError):
        beat.sleeping(_boom)(1.0)
    assert not beat.waiting.is_set()
