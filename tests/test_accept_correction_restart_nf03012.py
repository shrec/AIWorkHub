"""NF-2026-03012: every start of a killed correction job first restores its correction.

``restore_orphaned_correction`` ran only in the bootstrap recovery pass. A detached
correction accept killed mid-validation left the amended path corrected in the
candidate worktree -- outside the sealed hashes, so the review-workspace
verification restored nothing -- and the manager's re-sent identical call (or a
restart by job id) started the accept on those bytes: refused in about a second
with ``revalidation_failed:scope_violation:<amended path>``, every time. Now the
one start path, ``accept_job.detached_accept``, restores from the job's
correction journal before anything starts.

A kill is simulated by the files it leaves: a started job whose thread never ran,
an owner that is gone (its pid wears other start ticks), the correction journal
and the corrected bytes written, no validation reached.
"""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import accept_job, process_launcher_ext4  # noqa: E402
from aiworkhub import host_validation_stage as hvs  # noqa: E402
from aiworkhub import process_launcher_accept_review as par  # noqa: E402
from test_accept_job_detached_nf02739 import (  # noqa: E402, F401
    JOIN_SECONDS,
    _card_seams,
    _never_started,
    threads,
    wakes,
)

REQUEST_ID = "R-3012"
TASK_ID = "T-3012"
JOB = accept_job.job_id(REQUEST_ID, TASK_ID)
SEALED_PATH = "a.py"
AMENDED_PATH = "b.py"
SEALED = b"sealed candidate\n"
POST = {SEALED_PATH: b"corrected by the manager\n", AMENDED_PATH: b"amended outside the seal\n"}
TAMPERED = b"edited by somebody else\n"
CALL: dict[str, Any] = {
    "request_id": REQUEST_ID,
    "task_id": TASK_ID,
    "confirm_high_risk": True,
    "manager_correction": {"patch": "--- a\n+++ b\n", "finding_ids": ["manager:x@1"]},
}
SCOPE_VIOLATION = f"revalidation_failed:scope_violation:{AMENDED_PATH}"


class _JournalManager:
    """The reads the start path and the restore make, over a real candidate worktree."""

    def __init__(self, repo: Path, workspace: Path, sealed: dict[str, Any]) -> None:
        self.repo = repo
        self.process_dir = repo / "process_dir"
        meta = {
            "request_id": REQUEST_ID,
            "repo": str(repo),
            "path": str(workspace),
            "home": str(workspace),
            "allowed_writes": [SEALED_PATH],
            "parent_baseline": {},
            "tree_baseline": {},
        }
        self.card = {
            "status": "review",
            "terminal_review": {
                "substatus": "review_ready",
                "request_id": REQUEST_ID,
                "evidence": {"changed_path_hashes": dict(sealed), "workspace": meta},
            },
        }

    def _request_events(self, _request_id: str) -> list[dict[str, Any]]:
        return [{"task_id": TASK_ID}]

    def _show_task(self, _task_id: str) -> dict[str, Any]:
        return self.card

    def _request_lock(self, _request_id: str) -> contextlib.AbstractContextManager[None]:
        return contextlib.nullcontext()


class _Accept:
    """The synchronous accept the job runs: what it finds, and the refusal it gave."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.found_at_start: list[tuple[bytes, bool]] = []

    def __call__(self) -> dict[str, Any]:
        amended = (self.workspace / AMENDED_PATH).exists()
        self.found_at_start.append(((self.workspace / SEALED_PATH).read_bytes(), amended))
        if amended:
            return {"ok": False, "error": SCOPE_VIOLATION}
        return {"ok": True, "promoted_paths": [SEALED_PATH]}


class _Env:
    def __init__(self, tmp_path: Path) -> None:
        self.repo = tmp_path.resolve()
        self.workspace = self.repo / "candidate"
        self.workspace.mkdir()
        (self.workspace / SEALED_PATH).write_bytes(SEALED)
        sealed = process_launcher_ext4._hashes(self.workspace, [SEALED_PATH])
        self.manager = _JournalManager(self.repo, self.workspace, sealed)
        self.directory = accept_job.job_dir(self.repo, REQUEST_ID, TASK_ID)
        self.backups = [
            process_launcher_ext4.journal_path(root, REQUEST_ID)
            for root in (self.directory, self.manager.process_dir)
        ]
        self.accept = _Accept(self.workspace)

    def resend(self) -> dict[str, Any]:
        return accept_job.detached_accept(
            self.repo, self.manager, dict(CALL), run=self.accept, in_flight=lambda: None
        )

    def restart_by_id(self, job: str = JOB, request_id: str = REQUEST_ID,
                      task_id: str = TASK_ID) -> dict[str, Any]:
        return accept_job.restart_accept(
            self.repo, job, request_id, task_id,
            conflicts=[],
            manager=lambda: self.manager,
            run=lambda _stored: self.accept(),
            in_flight=lambda _live: None,
        )

    def recover(self) -> dict[str, Any]:
        return accept_job.recover_orphaned_jobs(
            self.repo, manager=lambda: self.manager, restart=self.restart_by_id
        )

    def outcome(self) -> dict[str, Any]:
        record = json.loads((self.directory / hvs.RESULT_FILE).read_text(encoding="utf-8"))
        return dict(record["outcome"])

    def job_token(self) -> str:
        record = json.loads((self.directory / accept_job.JOB_FILE).read_text(encoding="utf-8"))
        return str(record["token"])


def _kill_mid_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: dict[str, bytes]
) -> _Env:
    """A correction job killed between its journal write and its validation."""
    env = _Env(tmp_path)
    with monkeypatch.context() as patched:
        patched.setattr(accept_job, "_start_thread", lambda *_args: None)
        assert env.resend()["state"] == "validating"
    job_file = env.directory / accept_job.JOB_FILE
    record = json.loads(job_file.read_text(encoding="utf-8"))
    owner = record["owner"]
    # The owner's pid now belongs to another process: the job's runner is gone.
    record["owner"] = {**owner, "pid_start_ticks": int(owner["pid_start_ticks"]) + 1}
    job_file.write_text(json.dumps(record), encoding="utf-8")
    for root in (env.directory, env.manager.process_dir):
        process_launcher_ext4.write_journal(
            root, REQUEST_ID, env.workspace,
            paths=[SEALED_PATH, AMENDED_PATH],
            created_paths=[AMENDED_PATH],
            deleted_paths=[],
            corrected_texts={key: data.decode("utf-8") for key, data in POST.items()},
            originals={SEALED_PATH: SEALED},
        )
    for relative, data in written.items():
        (env.workspace / relative).write_bytes(data)
    assert [path.is_file() for path in env.backups] == [True, True]
    return env


def _start(env: _Env, trigger: str) -> None:
    if trigger == "recovery":
        assert env.recover() == {"restarted": [JOB], "skipped": []}
        return
    reply = env.resend() if trigger == "resend" else env.restart_by_id()
    assert reply["ok"] is True and reply["state"] == "validating", reply


WRITTEN = {
    # NF-2026-03012's observed case: only the amended path was corrected, so the
    # sealed hashes hold and the review-workspace verification restores nothing.
    "amended_only": {AMENDED_PATH: POST[AMENDED_PATH]},
    "all_written": dict(POST),
}


@pytest.mark.parametrize("trigger", ["resend", "restart_by_id", "recovery"])
@pytest.mark.parametrize("written", sorted(WRITTEN))
def test_every_start_of_a_killed_correction_job_restores_it_first(
    tmp_path, monkeypatch, threads, wakes, trigger, written  # noqa: F811
):
    env = _kill_mid_correction(tmp_path, monkeypatch, WRITTEN[written])

    _start(env, trigger)
    assert len(threads) == 1
    threads[0].join(JOIN_SECONDS)

    # The restarted accept found the sealed candidate and no amended path.
    assert env.accept.found_at_start == [(SEALED, False)]
    assert env.outcome()["ok"] is True, env.outcome()
    assert [path.exists() for path in env.backups] == [False, False]


@pytest.mark.parametrize("surviving", [0, 1], ids=["job_directory", "process_directory"])
def test_either_journal_alone_restores_before_a_re_sent_call(
    tmp_path, monkeypatch, threads, wakes, surviving  # noqa: F811
):
    env = _kill_mid_correction(tmp_path, monkeypatch, WRITTEN["amended_only"])
    env.backups[1 - surviving].unlink()

    _start(env, "resend")
    threads[0].join(JOIN_SECONDS)

    assert env.accept.found_at_start == [(SEALED, False)]
    assert env.outcome()["ok"] is True, env.outcome()


def test_bytes_that_are_not_the_corrections_own_refuse_by_name_and_start_nothing(
    tmp_path, monkeypatch, wakes  # noqa: F811
):
    env = _kill_mid_correction(
        tmp_path, monkeypatch, {SEALED_PATH: TAMPERED, AMENDED_PATH: POST[AMENDED_PATH]}
    )
    monkeypatch.setattr(accept_job, "_start_thread", _never_started)
    token = env.job_token()
    refused = f"{accept_job.RECOVERY_RESTORE_REFUSED}:{process_launcher_ext4.MISMATCH_REASON}"

    for start in (env.resend, env.restart_by_id):
        reply = start()
        assert reply["ok"] is False and reply["error"] == refused, reply
        assert reply["accept_job_id"] == JOB and reply["state"] == accept_job.STATE_FAILED

    assert env.accept.found_at_start == []
    assert (env.workspace / SEALED_PATH).read_bytes() == TAMPERED
    assert [path.is_file() for path in env.backups] == [True, True]
    # Nothing was claimed: the dead job keeps its record and marker, so the
    # bootstrap recovery pass still names it with the same reason.
    assert env.job_token() == token
    assert env.recover() == {"restarted": [], "skipped": [{"job_id": JOB, "reason": refused}]}


def test_a_start_without_a_correction_journal_never_calls_the_restore(
    tmp_path, monkeypatch, threads, wakes  # noqa: F811
):
    env = _Env(tmp_path)

    def _no_restore(*_args: Any) -> str:
        raise AssertionError("no journal exists: nothing may be restored")

    monkeypatch.setattr(par, "restore_orphaned_correction", _no_restore)

    _start(env, "resend")
    threads[0].join(JOIN_SECONDS)

    assert env.accept.found_at_start == [(SEALED, False)]
    assert env.outcome()["ok"] is True, env.outcome()
