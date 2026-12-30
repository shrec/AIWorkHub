"""NF-2026-02827: a refused detached accept is restarted by its job id in one call.

Before this, only the digest of the parameters was stored with the job, so after
a stored refusal the manager re-sent the full call (about 9 KB) twice: once to
consume the refusal, once to start over. The call is now stored beside
``job.json`` and ``restart_accept_job_id`` starts it again by name.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import accept_job, core, platform_io, process_launcher, server  # noqa: E402
from aiworkhub import host_validation_stage as hvs  # noqa: E402
from test_accept_job_detached_nf02739 import (  # noqa: E402, F401
    JOIN_SECONDS,
    REQUEST_ID,
    TASK_ID,
    _Accept,
    _card_seams,
    _Manager,
    _never_started,
    threads,
    wakes,
)

JOB = accept_job.job_id(REQUEST_ID, TASK_ID)
TOOL = server.aiworkhub_agent_accept_review
REFUSED = {"ok": False, "error": "accept_blocked:reviewer"}
ACCEPTED = {"ok": True, "promoted_paths": ["a.py"]}
FULL_CALL: dict[str, Any] = {
    "confirm_high_risk": True,
    "manager_correction": {"patch": "--- a\n+++ b\n\u10d0\r\n", "finding_ids": ["manager:x@1"]},
    "reviewer_request_ids": ["rq-1"],
    "commit_message": "fix: \u201cquoted\u201d",
    "detail": "full",
}
# One value other than the default for every parameter a restart must refuse.
NON_DEFAULT: dict[str, Any] = {
    name: (not default) if isinstance(default, bool) else "set"
    for name, default in server._ACCEPT_REVIEW_DEFAULTS.items()
}


class _Runs:
    """The synchronous accept the job re-enters, recording what it received."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.accept = _Accept(REFUSED)

    def __call__(self, **call: Any) -> dict[str, Any]:
        self.calls.append(call)
        return self.accept()


@pytest.fixture
def runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Runs:
    recorded = _Runs()
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(process_launcher, "default_manager", _Manager)
    monkeypatch.setattr(server, "_accept_in_flight_refusal", lambda *_args: None)
    monkeypatch.setattr(server, "aiworkhub_agent_accept_review", recorded)
    return recorded


def _start() -> dict[str, Any]:
    return TOOL(request_id=REQUEST_ID, task_id=TASK_ID, detach=True, **FULL_CALL)


def _restart(**extra: Any) -> dict[str, Any]:
    arguments = {
        "request_id": REQUEST_ID, "task_id": TASK_ID, "restart_accept_job_id": JOB, **extra
    }
    return TOOL(**arguments)


def _directory(tmp_path: Path) -> Path:
    return accept_job.job_dir(tmp_path, REQUEST_ID, TASK_ID)


def _tree(root: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


def _store_result(directory: Path, outcome: dict[str, Any]) -> None:
    job = json.loads((directory / accept_job.JOB_FILE).read_text(encoding="utf-8"))
    hvs._write_json(
        directory / hvs.RESULT_FILE,
        {
            "schema_id": accept_job.RESULT_SCHEMA_ID,
            "parameters_digest": job["parameters_digest"],
            "outcome": outcome,
        },
    )


@pytest.fixture
def refused_job(tmp_path, runs, threads, wakes) -> Path:  # noqa: F811
    """A finished detached accept whose refusal nobody has read yet."""
    assert _start()["state"] == "validating"
    threads[0].join(JOIN_SECONDS)
    directory = _directory(tmp_path)
    assert (directory / hvs.RESULT_FILE).exists()
    assert not (directory / hvs.RUNNING_FILE).exists()
    return directory


def test_the_call_is_stored_as_the_canonical_json_of_its_digest(refused_job, runs):
    job = json.loads((refused_job / accept_job.JOB_FILE).read_text(encoding="utf-8"))
    raw = (refused_job / accept_job.PARAMS_FILE).read_bytes()

    assert hashlib.sha256(raw).hexdigest() == job["parameters_digest"]
    assert json.loads(raw) == runs.calls[0]
    assert accept_job.parameters_digest(json.loads(raw)) == job["parameters_digest"]


def test_one_call_restarts_a_stored_refusal_with_the_stored_call(
    tmp_path, refused_job, runs, threads  # noqa: F811
):
    runs.accept = _Accept(ACCEPTED, hold=True)

    reply = _restart()

    assert reply["ok"] is True and reply["state"] == "validating"
    assert reply["accept_job_id"] == JOB
    assert len(threads) == 2
    archived = list(refused_job.glob("result.superseded.*.json"))
    assert len(archived) == 1
    record = json.loads(archived[0].read_text(encoding="utf-8"))
    assert record["outcome"]["error"] == REFUSED["error"]

    runs.accept.release.set()
    threads[1].join(JOIN_SECONDS)
    assert len(runs.calls) == 2 and runs.calls[1] == runs.calls[0]
    assert {name: runs.calls[1][name] for name in FULL_CALL} == FULL_CALL
    assert _restart()["outcome"]["promoted_paths"] == ["a.py"]


def test_a_stored_success_is_returned_unchanged_and_never_re_run(
    tmp_path, runs, threads, wakes  # noqa: F811
):
    runs.accept = _Accept(ACCEPTED)
    _start()
    threads[0].join(JOIN_SECONDS)
    before = _tree(tmp_path)

    reply = _restart()

    assert reply == _start()
    assert reply["ok"] is True and reply["state"] == "done"
    assert len(threads) == 1 and len(runs.calls) == 1
    assert _tree(tmp_path) == before


def test_a_validating_job_is_reported_and_nothing_starts(
    tmp_path, runs, threads, wakes, monkeypatch  # noqa: F811
):
    # NF-2026-02994: the heartbeat rewrites job.json on its own clock (tested in
    # its own file); this test proves a restart writes nothing, so it is off here.
    off = contextlib.nullcontext(types.SimpleNamespace(sleeping=lambda fn: fn))
    monkeypatch.setattr(accept_job, "_Heartbeat", lambda *_args: off)
    runs.accept = _Accept(hold=True)
    _start()
    try:
        before = _tree(tmp_path)
        reply = _restart()
        assert reply["ok"] is True and reply["state"] == "validating"
        again = _start()
        # NF-2026-02994: the heartbeat age is live, so two replies milliseconds
        # apart differ only there; the job state itself must be identical.
        for live in ("heartbeat_age_seconds",):
            age = reply.pop(live, None)
            assert isinstance(age, (int, float)) and age >= 0
            again.pop(live, None)
        assert reply == again
        assert len(threads) == 1
        assert _tree(tmp_path) == before
    finally:
        runs.accept.release.set()


def test_a_refusal_stays_stored_while_its_job_still_holds_the_marker(
    tmp_path, refused_job, monkeypatch
):
    # run_job wakes the manager after storing the result, before the release.
    token = hvs.claim_running(refused_job)
    assert token is not None
    monkeypatch.setattr(accept_job, "_start_thread", _never_started)

    assert _restart()["state"] == "validating"
    assert (refused_job / hvs.RESULT_FILE).exists()
    hvs.release_running(refused_job, token)


def test_an_accept_in_flight_is_answered_and_the_refusal_kept(refused_job, monkeypatch):
    busy = {"ok": False, "error": "accept_in_progress", "request_id": REQUEST_ID}
    monkeypatch.setattr(server, "_accept_in_flight_refusal", lambda *_args: busy)
    monkeypatch.setattr(accept_job, "_start_thread", _never_started)

    assert _restart()["error"] == "accept_in_progress"
    assert (refused_job / hvs.RESULT_FILE).exists()


def test_a_success_stored_by_a_concurrent_restart_is_answered_not_archived(
    refused_job, monkeypatch
):
    real = hvs.claim_running

    def _claim_after_the_other_restart(directory: Path) -> str | None:
        _store_result(directory, dict(ACCEPTED))
        return real(directory)

    monkeypatch.setattr(hvs, "claim_running", _claim_after_the_other_restart)
    monkeypatch.setattr(accept_job, "_start_thread", _never_started)

    reply = _restart()

    assert reply["ok"] is True and reply["state"] == "done"
    assert (refused_job / hvs.RESULT_FILE).exists()
    assert not (refused_job / hvs.RUNNING_FILE).exists()


def test_the_never_completed_bound_holds_for_restarts(tmp_path, runs, wakes, monkeypatch):  # noqa: F811
    starts: list[tuple[Any, ...]] = []
    monkeypatch.setattr(accept_job, "_start_thread", lambda *args: starts.append(args))
    monkeypatch.setattr(platform_io, "process_is_alive", lambda _pid: False)

    _start()
    for _ in range(hvs.MAX_STAGE_ATTEMPTS - 1):
        assert _restart()["state"] == "validating"
    refused = _restart()

    assert refused["ok"] is False
    assert refused["error"].startswith(f"{accept_job.NEVER_COMPLETED_REFUSAL}:")
    assert len(starts) == hvs.MAX_STAGE_ATTEMPTS


def _untouched(_directory: Path) -> None:
    return None


def _drop_params(directory: Path) -> None:
    (directory / accept_job.PARAMS_FILE).unlink()


def _tamper_params(directory: Path) -> None:
    path = directory / accept_job.PARAMS_FILE
    path.write_bytes(path.read_bytes().replace(b'"detail":"full"', b'"detail":"summary"'))


@pytest.mark.parametrize(
    ("prepare", "extra", "error"),
    [
        (_untouched, {"restart_accept_job_id": "aj-unknown"}, accept_job.ID_UNKNOWN_REFUSAL),
        (
            _untouched,
            {"restart_accept_job_id": "../accept_jobs/" + JOB},
            accept_job.ID_UNKNOWN_REFUSAL,
        ),
        (_untouched, {"request_id": "R-OTHER"}, accept_job.RESTART_MISMATCH_REFUSAL),
        (_untouched, {"task_id": "T-OTHER"}, accept_job.RESTART_MISMATCH_REFUSAL),
        (_tamper_params, {}, accept_job.PARAMS_DIGEST_REFUSAL),
        (_drop_params, {}, accept_job.PARAMS_NOT_STORED_REFUSAL),
    ],
    ids=["unknown_id", "path_as_id", "other_request", "other_task", "digest", "legacy"],
)
def test_a_restart_refusal_is_named_and_has_no_side_effect(
    tmp_path: Path,
    refused_job: Path,
    runs: _Runs,
    monkeypatch: pytest.MonkeyPatch,
    prepare: Callable[[Path], None],
    extra: dict[str, Any],
    error: str,
) -> None:
    prepare(refused_job)
    _assert_refused_without_side_effect(tmp_path, runs, monkeypatch, extra, error)


@pytest.mark.parametrize("name", sorted(NON_DEFAULT))
def test_a_restart_with_any_other_parameter_is_refused(
    tmp_path, refused_job, runs, monkeypatch, name
):
    reply = _assert_refused_without_side_effect(
        tmp_path, runs, monkeypatch, {name: NON_DEFAULT[name]}, accept_job.RESTART_CONFLICT_REFUSAL
    )
    assert reply["conflicting_parameters"] == [name]


def _assert_refused_without_side_effect(
    tmp_path: Path,
    runs: _Runs,
    monkeypatch: pytest.MonkeyPatch,
    extra: dict[str, Any],
    error: str,
) -> dict[str, Any]:
    monkeypatch.setattr(accept_job, "_start_thread", _never_started)
    monkeypatch.setattr(process_launcher, "default_manager", _never_started)
    before = _tree(tmp_path)

    reply = _restart(**extra)

    assert reply["ok"] is False and reply["error"] == error
    assert _tree(tmp_path) == before
    assert len(runs.calls) == 1
    return reply


def test_an_unknown_id_without_any_job_creates_nothing(tmp_path, runs):
    assert _restart()["error"] == accept_job.ID_UNKNOWN_REFUSAL
    assert list(tmp_path.iterdir()) == []


def test_the_restart_id_is_documented_and_off_by_default():
    assert "restart_accept_job_id: " in (TOOL.__doc__ or "").split("Args:", 1)[1]
    assert "restart_accept_job_id" not in server._ACCEPT_REVIEW_DEFAULTS
    assert set(server._ACCEPT_REVIEW_DEFAULTS) >= {"detach", "detail", "auto_commit"}
