"""NF-2026-02831: accept jobs a server kill orphaned restart on the next bootstrap.

A detached accept runs on a thread of the MCP server, so a VS Code reload or a
power cut ends it without a result. The bootstrap recovery pass restarts each
such job once from its stored call, and first undoes a manager correction the
kill left half applied in the retained review worktree.

A kill is simulated by its only observable effect, the files it leaves: the job
never runs (or its directories are put back as they were mid-correction), and the
recorded owner is made a process that is gone.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _entry in (str(_SRC), str(_TESTS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import test_accept_correction_restore_nf02543 as nf02543  # noqa: E402
import test_accept_with_manager_correction_nf01436 as nf01436  # noqa: E402
from test_accept_job_detached_nf02739 import (  # noqa: E402, F401
    JOIN_SECONDS,
    REQUEST_ID,
    TASK_ID,
    _Accept,
    _Manager,
    _never_started,
    threads,
    wakes,
)
from test_accept_job_restart_by_id_nf02827 import (  # noqa: E402
    ACCEPTED,
    FULL_CALL,
    JOB,
    TOOL,
    _Runs,
    _tree,
)

from aiworkhub import (  # noqa: E402
    accept_job,
    core,
    process_identity,
    process_launcher,
    process_launcher_acceptance,
    process_launcher_ext4,
    server,
)
from aiworkhub import host_validation_stage as hvs  # noqa: E402

VERIFIED = {"ok": True, "manager_verified": True}
NOTHING = {"restarted": [], "skipped": []}


class _JobManager(_Manager):
    """The stub manager with the process dir the real one always has."""

    def __init__(self, process_dir: Path) -> None:
        super().__init__()
        self.process_dir = process_dir

    def _show_task(self, task_id: str) -> dict[str, Any]:
        card = {"task_id": task_id, "worker_status": "review", **self.card}
        return {"returncode": 0, "stdout": json.dumps(card)}


@pytest.fixture
def runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Runs:
    recorded = _Runs()
    manager = _JobManager(tmp_path / "process_dir")
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
    monkeypatch.setattr(server, "aiworkhub_agent_accept_review", recorded)
    return recorded


def _recover() -> dict[str, Any]:
    return server._with_recovered_accept_jobs(dict(VERIFIED))["accept_jobs_recovered"]


def _directory(tmp_path: Path) -> Path:
    return accept_job.job_dir(tmp_path, REQUEST_ID, TASK_ID)


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _edit(path: Path, **changes: Any) -> None:
    path.write_text(json.dumps({**_read(path), **changes}), encoding="utf-8")


def _reuse_owner_pid(directory: Path) -> None:
    """The owner's pid now belongs to another process: alive, other start ticks."""
    owner = _read(directory / accept_job.JOB_FILE)["owner"]
    _edit(
        directory / accept_job.JOB_FILE,
        owner={**owner, "pid_start_ticks": int(owner["pid_start_ticks"]) + 1},
    )


def _end_owner(directory: Path) -> None:
    """The owner is a process that has exited."""
    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
        child.wait(JOIN_SECONDS)
    _edit(directory / accept_job.JOB_FILE, owner={"pid": child.pid, "pid_start_ticks": 1})
    _edit(directory / hvs.RUNNING_FILE, pid=child.pid)


def _start_unrun(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A started job whose thread never ran: what a kill leaves, owner still alive."""
    with monkeypatch.context() as patched:
        patched.setattr(accept_job, "_start_thread", lambda *_args: None)
        reply = TOOL(request_id=REQUEST_ID, task_id=TASK_ID, detach=True, **FULL_CALL)
    assert reply["state"] == "validating"
    return _directory(tmp_path)


def test_the_job_record_names_its_owner_before_the_job_runs(tmp_path, runs, monkeypatch):
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(
        accept_job,
        "_start_thread",
        lambda directory, *_args: seen.append(_read(directory / accept_job.JOB_FILE)),
    )

    TOOL(request_id=REQUEST_ID, task_id=TASK_ID, detach=True, **FULL_CALL)

    ticks = process_identity._pid_start_ticks(os.getpid())
    assert ticks is not None
    assert [job["owner"] for job in seen] == [{"pid": os.getpid(), "pid_start_ticks": ticks}]


@pytest.mark.parametrize("kill", [_end_owner, _reuse_owner_pid], ids=["pid_gone", "pid_reused"])
def test_a_killed_job_restarts_once_with_its_stored_call(
    tmp_path, runs, threads, wakes, monkeypatch, kill  # noqa: F811
):
    directory = _start_unrun(tmp_path, monkeypatch)
    stored = _read(directory / accept_job.PARAMS_FILE)
    kill(directory)
    runs.accept = _Accept(ACCEPTED, hold=True)

    try:
        assert _recover() == {"restarted": [JOB], "skipped": []}
        # The second pass finds the restarted job owned by this live process.
        assert _recover() == {
            "restarted": [],
            "skipped": [{"job_id": JOB, "reason": accept_job.RECOVERY_OWNER_ALIVE}],
        }
    finally:
        runs.accept.release.set()
    assert len(threads) == 1
    threads[0].join(JOIN_SECONDS)

    assert runs.calls == [stored]
    assert {name: stored[name] for name in FULL_CALL} == FULL_CALL
    assert _read(directory / hvs.RESULT_FILE)["outcome"]["ok"] is True
    assert _recover() == NOTHING


def test_a_job_started_before_owners_were_recorded_is_recovered_by_its_marker(
    tmp_path, runs, threads, wakes, monkeypatch  # noqa: F811
):
    directory = _start_unrun(tmp_path, monkeypatch)
    _edit(directory / accept_job.JOB_FILE, owner=None)
    assert _recover()["skipped"][0]["reason"] == accept_job.RECOVERY_OWNER_ALIVE

    _end_owner(directory)
    _edit(directory / accept_job.JOB_FILE, owner=None)
    assert _recover()["restarted"] == [JOB]


def test_a_live_owner_is_never_touched(tmp_path, runs, monkeypatch):
    directory = _start_unrun(tmp_path, monkeypatch)
    monkeypatch.setattr(accept_job, "_start_thread", _never_started)
    before = _tree(directory)

    report = _recover()

    assert report["restarted"] == []
    assert report["skipped"] == [{"job_id": JOB, "reason": accept_job.RECOVERY_OWNER_ALIVE}]
    assert _tree(directory) == before


@pytest.mark.parametrize("read_refusal", [False, True], ids=["stored", "read_and_set_aside"])
def test_a_finished_job_is_never_touched(
    tmp_path, runs, threads, wakes, monkeypatch, read_refusal  # noqa: F811
):
    call = {"request_id": REQUEST_ID, "task_id": TASK_ID, "detach": True, **FULL_CALL}
    TOOL(**call)
    threads[0].join(JOIN_SECONDS)
    directory = _directory(tmp_path)
    monkeypatch.setattr(accept_job, "_start_thread", _never_started)
    if read_refusal:
        assert TOOL(**call)["consumed"] is True
        assert not (directory / hvs.RESULT_FILE).exists()
    _reuse_owner_pid(directory)
    before = _tree(directory)

    assert _recover() == NOTHING
    assert _tree(directory) == before


def test_a_job_whose_accept_already_landed_is_not_run_again(tmp_path, runs, monkeypatch):
    directory = _start_unrun(tmp_path, monkeypatch)
    _reuse_owner_pid(directory)
    monkeypatch.setattr(accept_job, "_start_thread", _never_started)
    process_launcher.default_manager().card = {"status": "finished", "worker_status": "done"}

    assert _recover()["skipped"] == [
        {"job_id": JOB, "reason": accept_job.RECOVERY_NOT_IN_REVIEW}
    ]
    assert runs.calls == []


def _raise(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("recovery exploded")


def test_a_raising_job_is_reported_by_id(tmp_path, runs, monkeypatch):
    _reuse_owner_pid(_start_unrun(tmp_path, monkeypatch))
    monkeypatch.setattr(process_launcher, "default_manager", _raise)

    assert _recover()["skipped"] == [
        {"job_id": JOB, "reason": f"{accept_job.RECOVERY_RAISED}:RuntimeError"}
    ]


@pytest.mark.parametrize("contract_delivered", [True, False])
def test_a_raising_pass_is_reported_and_never_fails_bootstrap(
    tmp_path, runs, monkeypatch, contract_delivered
):
    base = {**VERIFIED, "contract_delivered": contract_delivered}
    monkeypatch.setattr(core, "manager_bootstrap", lambda **_kwargs: dict(base))
    monkeypatch.setattr(server, "_bootstrap_repository_rules", lambda: {})
    monkeypatch.setattr(server, "_bootstrap_tool_profile", lambda: {})

    assert server.aiworkhub_manager_bootstrap()["accept_jobs_recovered"] == NOTHING

    monkeypatch.setattr(accept_job, "recover_orphaned_jobs", _raise)
    reply = server.aiworkhub_manager_bootstrap()
    assert reply["ok"] is True
    assert reply["accept_jobs_recovered"] == {
        **NOTHING, "error": "accept_job_recovery_failed:RuntimeError"
    }


def test_only_a_verified_manager_with_the_write_gate_open_recovers(tmp_path, runs, monkeypatch):
    monkeypatch.setattr(accept_job, "recover_orphaned_jobs", _never_started)
    unverified = {"ok": True, "manager_verified": False}
    assert server._with_recovered_accept_jobs(dict(unverified)) == unverified

    monkeypatch.setattr(core, "writes_allowed", lambda: False)
    assert _recover() == {**NOTHING, "reason": "write_gate_closed"}


# --------------------------------------------------- a kill during a correction

CORRECTION_CALL: dict[str, Any] = {
    "request_id": nf01436.REQUEST_ID,
    "task_id": nf01436.TASK_ID,
    "manager_correction": nf02543._correction(),
}
CORRECTION_JOB = accept_job.job_id(nf01436.REQUEST_ID, nf01436.TASK_ID)
SEALED = nf01436.CANDIDATE.encode("utf-8")
CORRECTED = nf01436.CORRECTED.encode("utf-8")


class _Correction:
    """The real accept with a correction, run by a detached job of a real env."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **env: Any) -> None:
        self.manager = nf02543._env(tmp_path, monkeypatch, **env)
        self.workspace: Path = self.manager.workspace_path
        self.directory = accept_job.job_dir(
            self.manager.repo, nf01436.REQUEST_ID, nf01436.TASK_ID
        )
        self.backups = [
            process_launcher_ext4.journal_path(root, nf01436.REQUEST_ID)
            for root in (self.directory, self.manager.process_dir)
        ]
        self.found_at_start: list[tuple[bytes, bool]] = []
        monkeypatch.setattr(core, "writes_allowed", lambda: True)
        monkeypatch.setattr(process_launcher, "default_manager", lambda: self.manager)
        monkeypatch.setattr(server, "aiworkhub_agent_accept_review", self.accept)

    def accept(self, **call: Any) -> dict[str, Any]:
        self.found_at_start.append(
            (
                (self.workspace / nf01436.TARGET).read_bytes(),
                (self.workspace / nf02543.NEIGHBOUR).exists(),
            )
        )
        return nf01436._accept(self.manager, manager_correction=call["manager_correction"])

    def start(self) -> None:
        reply = TOOL(**CORRECTION_CALL, detach=True)
        assert reply["state"] == "validating", reply

    def outcome(self) -> dict[str, Any]:
        return _read(self.directory / hvs.RESULT_FILE)["outcome"]


def _kill_mid_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, threads: list[Any]  # noqa: F811
) -> _Correction:
    """Leave exactly the files a kill right after the corrected write leaves."""
    env = _Correction(tmp_path, monkeypatch)
    kept = tmp_path / "at_kill"
    killed = {
        "workspace": env.workspace,
        "job": env.directory,
        "process": env.manager.process_dir,
    }
    real = process_launcher_acceptance.canonical_preimages

    def _snapshot_then_stop(*args: Any, **kwargs: Any) -> Any:
        if kept.exists():
            return real(*args, **kwargs)
        for name, source in killed.items():
            shutil.copytree(source, kept / name)
        raise RuntimeError("stopped here")

    monkeypatch.setattr(process_launcher_acceptance, "canonical_preimages", _snapshot_then_stop)
    env.start()
    threads[0].join(JOIN_SECONDS)
    assert kept.exists(), env.outcome()
    for name, target in killed.items():
        shutil.rmtree(target)
        shutil.copytree(kept / name, target)
    _reuse_owner_pid(env.directory)
    env.found_at_start.clear()
    assert (env.workspace / nf01436.TARGET).read_bytes() == CORRECTED
    assert (env.workspace / nf02543.NEIGHBOUR).read_bytes() == nf02543.NEW
    assert [path.is_file() for path in env.backups] == [True, True]
    return env


@pytest.mark.parametrize(
    "not_yet_written",
    [{}, {nf01436.TARGET: SEALED}, {nf02543.NEIGHBOUR: nf02543.OLD}],
    ids=["all_written", "sealed_path_unwritten", "seeded_path_unwritten"],
)
def test_a_kill_mid_correction_is_undone_before_the_job_restarts(
    tmp_path, monkeypatch, threads, wakes, not_yet_written  # noqa: F811
):
    env = _kill_mid_correction(tmp_path, monkeypatch, threads)
    for relative, data in not_yet_written.items():
        (env.workspace / relative).write_bytes(data)

    assert _recover() == {"restarted": [CORRECTION_JOB], "skipped": []}
    threads[1].join(JOIN_SECONDS)

    # The restarted accept found the sealed candidate and no seeded path.
    assert env.found_at_start == [(SEALED, False)]
    assert env.outcome()["ok"] is True, env.outcome()
    assert (env.manager.repo / nf01436.TARGET).read_bytes() == CORRECTED
    assert [path.exists() for path in env.backups] == [False, False]


@pytest.mark.parametrize("surviving", [0, 1], ids=["job_directory", "process_directory"])
def test_either_backup_alone_restores_the_worktree(
    tmp_path, monkeypatch, threads, wakes, surviving  # noqa: F811
):
    env = _kill_mid_correction(tmp_path, monkeypatch, threads)
    env.backups[1 - surviving].unlink()

    assert _recover()["restarted"] == [CORRECTION_JOB]
    threads[1].join(JOIN_SECONDS)
    assert env.found_at_start == [(SEALED, False)]


def test_bytes_that_are_not_the_corrections_own_are_kept_and_nothing_starts(
    tmp_path, monkeypatch, threads, wakes  # noqa: F811
):
    env = _kill_mid_correction(tmp_path, monkeypatch, threads)
    (env.workspace / nf01436.TARGET).write_bytes(b"edited by somebody else\n")
    monkeypatch.setattr(accept_job, "_start_thread", _never_started)

    report = _recover()

    assert report["restarted"] == []
    assert report["skipped"] == [
        {
            "job_id": CORRECTION_JOB,
            "reason": f"{accept_job.RECOVERY_RESTORE_REFUSED}:"
            f"{process_launcher_ext4.MISMATCH_REASON}",
        }
    ]
    assert (env.workspace / nf01436.TARGET).read_bytes() == b"edited by somebody else\n"
    assert [path.is_file() for path in env.backups] == [True, True]


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "refused"])
def test_no_backup_is_left_after_a_correction_accept_that_was_not_killed(
    tmp_path, monkeypatch, threads, wakes, accepted  # noqa: F811
):
    gate = {} if accepted else {"gate_passed": False, "gate_blocking_checks": ["forced-gate"]}
    env = _Correction(tmp_path, monkeypatch, **gate)
    written: list[Path] = []
    real = process_launcher_ext4.write_journal

    def _recording(*args: Any, **kwargs: Any) -> Path:
        # Persisted BEFORE the first corrected byte.
        assert (env.workspace / nf01436.TARGET).read_bytes() == SEALED
        written.append(real(*args, **kwargs))
        return written[-1]

    monkeypatch.setattr(process_launcher_ext4, "write_journal", _recording)
    env.start()
    threads[0].join(JOIN_SECONDS)

    assert env.outcome()["ok"] is accepted, env.outcome()
    assert sorted(written) == sorted(env.backups)
    assert [path.exists() for path in env.backups] == [False, False]
    if not accepted:
        assert (env.workspace / nf01436.TARGET).read_bytes() == SEALED
        assert not (env.workspace / nf02543.NEIGHBOUR).exists()
