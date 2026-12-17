from __future__ import annotations

import base64
import contextlib
import copy
import errno
import gc
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from aiworkhub import db_writer, promotion_merge, task_store, worker_workspace


def _symlink_or_skip(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("symlink privilege not held")
        raise


_TERMINAL_REVIEW_EVIDENCE = {
    "validation": [
        {"command": "pytest -q", "returncode": 1, "stdout": "1 failed", "stderr": ""}
    ],
    "required_outputs": [],
    "changed_path_hashes": {
        "src/aiworkhub/task_store.py": "abc123hash",
    },
}


def _retained_terminal_failure_fixture(
    tmp_path: Path, *, required_outputs: bool = False,
) -> tuple[Path, Path, dict[str, str]]:
    repo = _setup_repo(tmp_path)
    request_id = "a" * 32
    workspace = repo / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"
    baseline = repo / "src" / "aiworkhub" / "task_store.py"
    baseline.parent.mkdir(parents=True)
    baseline.write_bytes(b"baseline\n")
    baseline_digest = hashlib.sha256(baseline.read_bytes()).hexdigest()
    baseline_token = f"file:664:{baseline_digest}"
    candidate = workspace / "src" / "aiworkhub" / "task_store.py"
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"retained candidate\n")
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    authority = {
        "schema_id": "aiworkhub.python_candidate_authority.v1",
        "sources": [
            {
                "path": "src/aiworkhub/task_store.py",
                "state": "modified",
                "bytes_sha256": digest,
            }
        ],
    }
    workspace_metadata = {
        "request_id": request_id,
        "repo": str(repo),
        "path": str(workspace),
        "allowed_writes": ["src/aiworkhub/task_store.py"],
        "parent_baseline": {"src/aiworkhub/task_store.py": baseline_token},
        "base_oid": "b" * 40,
        "python_candidate_authority": authority,
    }
    evidence = {
        "required_outputs": [],
        "changed_paths": ["src/aiworkhub/task_store.py"],
        "changed_path_hashes": {"src/aiworkhub/task_store.py": digest},
        "request_identity": {
            "request_id": request_id,
            "task_id": "BLOCKED_RETAINED_EMPTY_OUTPUTS",
            "runner": "codex_worker_test",
            "topic": "aiworkhub_blocked_rework_recovery",
            "repo": str(repo),
            "claim_epoch": 1,
            "allowed_writes": ["src/aiworkhub/task_store.py"],
            "parent_baseline": {"src/aiworkhub/task_store.py": baseline_token},
            "base_oid": "b" * 40,
        },
        "workspace": workspace_metadata,
        "python_candidate_authority": authority,
    }
    if required_outputs:
        test_path = "tests/test_retained_candidate.py"
        test_baseline = repo / test_path
        test_baseline.parent.mkdir(parents=True)
        test_baseline.write_bytes(b"baseline test\n")
        test_candidate = workspace / test_path
        test_candidate.parent.mkdir(parents=True)
        test_candidate.write_bytes(b"retained test\n")
        test_digest = hashlib.sha256(test_candidate.read_bytes()).hexdigest()
        workspace_metadata["allowed_writes"].append(test_path)
        workspace_metadata["parent_baseline"][test_path] = (
            "file:664:" + hashlib.sha256(test_baseline.read_bytes()).hexdigest()
        )
        evidence["request_identity"]["allowed_writes"].append(test_path)
        evidence["request_identity"]["parent_baseline"].update(
            workspace_metadata["parent_baseline"]
        )
        evidence["changed_paths"].append(test_path)
        evidence["changed_path_hashes"][test_path] = test_digest
        evidence["required_outputs"] = [
            {"path": path, "sha256": "file:664:" + digest}
            for path, digest in evidence["changed_path_hashes"].items()
        ]
        authority["sources"].append({
            "path": test_path, "state": "modified", "bytes_sha256": test_digest,
        })
    _insert_processing_task(
        repo, "BLOCKED_RETAINED_EMPTY_OUTPUTS", request_id=request_id,
        allowed_writes=workspace_metadata["allowed_writes"],
        required_outputs=(workspace_metadata["allowed_writes"] if required_outputs else []),
    )
    assert task_store.mark_terminal_failure(
        repo,
        "BLOCKED_RETAINED_EMPTY_OUTPUTS",
        runner="codex_worker_test",
        substatus="finalize_failed",
        evidence=evidence,
        request_id=request_id,
        claim_epoch=1,
    ) == (True, "blocked")
    return repo, candidate, evidence["changed_path_hashes"]


def _no_candidate_terminal_failure_fixture(tmp_path: Path) -> tuple[Path, str, str]:
    repo = _setup_repo(tmp_path)
    task_id = "BLOCKED_NO_CANDIDATE_PROVIDER_FAILURE"
    request_id = "d" * 32
    _insert_processing_task(
        repo,
        task_id,
        request_id=request_id,
        required_outputs=["src/aiworkhub/task_store.py"],
    )
    evidence = {
        "adapter_id": "claude_cli",
        "error": "worker_failed:runtime_error:exit_code=1",
        "exit_code": 1,
        "failure_class": "unknown",
        "request_id": request_id,
        "required_outputs": [
            {
                "bytes": None,
                "missing": True,
                "path": "src/aiworkhub/task_store.py",
                "reason": "worker_terminal_before_output_validation",
                "sha256": "",
            }
        ],
    }
    assert task_store.mark_terminal_failure(
        repo,
        task_id,
        runner="codex_worker_test",
        substatus="worker_failed",
        evidence=evidence,
        request_id=request_id,
        claim_epoch=1,
    ) == (True, "blocked")
    return repo, task_id, request_id


def _rewrite_no_candidate_failure(
    repo: Path,
    task_id: str,
    mutate,
) -> None:
    card = _get_card(repo, task_id)
    failure = card["terminal_failure"]
    mutate(card, failure)
    _ready, db_path = task_store._require_ready(repo)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE tasks SET card_json=? WHERE task_id=?",
            (json.dumps(card), task_id),
        )
        conn.execute(
            "UPDATE task_events SET payload_json=? "
            "WHERE task_id=? AND event='terminal_failure'",
            (json.dumps(failure), task_id),
        )


def test_clean_root_recovers_authenticated_terminal_failure_without_candidate(
    tmp_path: Path,
) -> None:
    repo, task_id, request_id = _no_candidate_terminal_failure_fixture(tmp_path)

    assert task_store.recover_blocked_rework(
        repo,
        task_id,
        actor="coordinator",
        feedback_reason="Retry provider failure from the canonical root",
        clean_root_if_predecessor_missing=True,
    ) == (True, "recovered")

    card = _get_card(repo, task_id)
    assert card["status"] == "pending"
    assert "rework_predecessor" not in card
    assert card["recovery_mode"] == "clean_root_no_candidate_terminal_failure"
    authorization = card["clean_root_recovery_authorization"]
    assert authorization["schema_id"] == (
        "aiworkhub.clean_root_no_candidate_authority.v1"
    )
    assert authorization["predecessor_request_id"] == request_id
    assert authorization["changed_path_hashes"] == {}
    assert authorization["claim_epoch"] == 2
    assert card["recovery_predecessor"]["changed_path_hashes"] == {}
    assert task_store.recover_blocked_rework(
        repo,
        task_id,
        actor="coordinator",
        feedback_reason="Retry provider failure from the canonical root",
        clean_root_if_predecessor_missing=True,
    ) == (True, "already_recovered")


def test_no_candidate_terminal_failure_derives_clean_root_without_flag(
    tmp_path: Path,
) -> None:
    # NF-2026-02704: a predecessor that changed nothing recovers from a clean
    # root without the caller passing clean_root_if_predecessor_missing.
    repo, task_id, request_id = _no_candidate_terminal_failure_fixture(tmp_path)

    assert task_store.recover_blocked_rework(
        repo,
        task_id,
        actor="coordinator",
        feedback_reason="Retry provider failure from the canonical root",
    ) == (True, "recovered")

    card = _get_card(repo, task_id)
    assert card["status"] == "pending"
    assert "rework_predecessor" not in card
    assert card["recovery_mode"] == "clean_root_no_candidate_terminal_failure"
    authorization = card["clean_root_recovery_authorization"]
    assert authorization["predecessor_request_id"] == request_id
    assert authorization["clean_root_derivation"] == "derived:no_candidate"


_RETAINED_PATH = "src/aiworkhub/task_store.py"


@pytest.mark.parametrize(
    ("mutation", "check"),
    [
        ("authority_missing", "authority"),
        ("authority_hashes", "authority_hashes"),
        ("terminal_request_id", "terminal_request_id"),
        ("launch_request_id", "launch_request_id"),
        ("task_id", "task_id"),
        ("runner", "runner"),
        ("topic", "topic"),
        ("repo", "repo"),
        ("claim_epoch", "claim_epoch"),
        ("workspace_request_id", "workspace_request_id"),
        ("malformed_identity", "request_identity"),
        ("malformed_workspace", "workspace"),
    ],
)
def test_identity_refusal_names_failing_check(
    tmp_path: Path, mutation: str, check: str,
) -> None:
    """NF-2026-01181: the identity refusal names its first failing check only."""

    # NF-2026-02704: the no_candidate check is exercised in
    # test_recover_blocked_clean_root_derived_nf02704.py; a predecessor that
    # changed nothing now derives a clean root instead of refusing.
    repo, _candidate, _hashes = _retained_terminal_failure_fixture(tmp_path)
    task_id = "BLOCKED_RETAINED_EMPTY_OUTPUTS"

    def mutate(card: dict, failure: dict) -> None:
        evidence = failure["evidence"]
        if mutation == "authority_missing":
            del evidence["python_candidate_authority"]
        elif mutation == "authority_hashes":
            evidence["changed_path_hashes"][_RETAINED_PATH] = "f" * 64
        elif mutation == "terminal_request_id":
            failure["request_id"] = "b" * 32
        elif mutation == "launch_request_id":
            card["launch_request_id"] = "b" * 32
        elif mutation in {"task_id", "runner", "topic"}:
            evidence["request_identity"][mutation] = "OTHER"
        elif mutation == "repo":
            evidence["request_identity"]["repo"] = str(tmp_path)
        elif mutation == "claim_epoch":
            evidence["request_identity"]["claim_epoch"] = 2
        elif mutation == "workspace_request_id":
            evidence["workspace"]["request_id"] = "c" * 32
        elif mutation == "malformed_identity":
            evidence["request_identity"] = "not-a-dict"
        elif mutation == "malformed_workspace":
            evidence["workspace"] = ["not", "a", "dict"]

    _rewrite_no_candidate_failure(repo, task_id, mutate)

    ok, state = task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator", feedback_reason="Name the failing check",
    )

    assert (ok, state) == (
        False, f"retained_terminal_candidate_identity_invalid:{check}",
    )
    assert check in task_store.RETAINED_TERMINAL_IDENTITY_CHECKS
    assert _get_card(repo, task_id)["status"] == "blocked"


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ("claim_epoch", "retained_terminal_candidate_claim_epoch_invalid"),
        ("launch_request_id", "clean_root_no_candidate_identity_invalid"),
        ("live_pid", "retained_terminal_candidate_process_live"),
        ("completed_output", "clean_root_no_candidate_identity_invalid"),
        (
            "candidate_metadata",
            "retained_terminal_candidate_identity_invalid:request_identity",
        ),
        ("workspace_present", "clean_root_no_candidate_workspace_still_available"),
    ],
)
def test_clean_root_no_candidate_recovery_fails_closed(
    tmp_path: Path,
    mutation: str,
    expected: str,
) -> None:
    repo, task_id, request_id = _no_candidate_terminal_failure_fixture(tmp_path)

    if mutation == "claim_epoch":
        _rewrite_no_candidate_failure(
            repo, task_id, lambda card, _failure: card.update(claim_epoch=2)
        )
    elif mutation == "launch_request_id":
        _rewrite_no_candidate_failure(
            repo,
            task_id,
            lambda card, _failure: card.update(launch_request_id="e" * 32),
        )
    elif mutation == "live_pid":
        _rewrite_no_candidate_failure(
            repo,
            task_id,
            lambda _card, failure: failure["evidence"].update(
                stall_supervisor_pid=os.getpid()
            ),
        )
    elif mutation == "completed_output":
        _rewrite_no_candidate_failure(
            repo,
            task_id,
            lambda _card, failure: failure["evidence"]["required_outputs"][0].update(
                missing=False,
                bytes=1,
                sha256="f" * 64,
            ),
        )
    elif mutation == "candidate_metadata":
        _rewrite_no_candidate_failure(
            repo,
            task_id,
            lambda _card, failure: failure["evidence"].update(
                changed_paths=["src/aiworkhub/task_store.py"]
            ),
        )
    elif mutation == "workspace_present":
        (
            repo
            / ".aiworkhub"
            / "runtime"
            / "worktrees"
            / request_id
            / "worktree"
        ).mkdir(parents=True)

    assert task_store.recover_blocked_rework(
        repo,
        task_id,
        actor="coordinator",
        feedback_reason="Retry provider failure from the canonical root",
        clean_root_if_predecessor_missing=True,
    ) == (False, expected)
    assert _get_card(repo, task_id)["status"] == "blocked"


_EVIDENCE_PID_KEYS = ("pid", "provider_pid", "supervisor_pid", "stall_supervisor_pid")


def _exited_pid() -> int:
    """A pid whose process has exited and whose last handle is closed.

    Windows keeps a pid valid while any handle to the process is open, so the
    ``Popen`` handle is released before the pid is used.
    """

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    pid = child.pid
    del child
    gc.collect()
    return pid


@pytest.mark.parametrize(
    ("clean_root", "expected"),
    [
        (False, (True, "recovered")),
        (True, (True, "recovered")),
    ],
)
def test_nf00031_exited_worker_pids_never_break_recovery(
    tmp_path: Path, clean_root: bool, expected: tuple[bool, str],
) -> None:
    """NF-2026-00031: the measured Windows shape -- a worker_failed card whose
    worker wrote no output and left no worktree, with its exited pids recorded.

    ``os.kill(pid, 0)`` is ``GenerateConsoleCtrlEvent(CTRL_C_EVENT, pid)`` on
    Windows, which fails with ``[WinError 87]`` for a pid that no longer exists,
    so recovery raised instead of answering, with and without clean root.
    """

    repo, task_id, _request_id = _no_candidate_terminal_failure_fixture(tmp_path)
    gone = _exited_pid()
    _rewrite_no_candidate_failure(
        repo,
        task_id,
        lambda _card, failure: failure["evidence"].update(
            dict.fromkeys(_EVIDENCE_PID_KEYS, gone)
        ),
    )

    assert task_store.recover_blocked_rework(
        repo,
        task_id,
        actor="coordinator",
        feedback_reason="Retry with corrective feedback",
        clean_root_if_predecessor_missing=clean_root,
    ) == expected
    assert _get_card(repo, task_id)["status"] == ("pending" if expected[0] else "blocked")


def test_nf00031_live_worker_pid_refuses_recovery_without_signalling_it(
    tmp_path: Path,
) -> None:
    """A live recorded pid refuses recovery and is only observed, never signalled.

    On a console-less Windows server ``os.kill(pid, 0)`` falls through to
    ``TerminateProcess(handle, 0)`` and kills the process it meant to probe.
    """

    repo, task_id, _request_id = _no_candidate_terminal_failure_fixture(tmp_path)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        _rewrite_no_candidate_failure(
            repo,
            task_id,
            lambda _card, failure: failure["evidence"].update(pid=child.pid),
        )
        assert task_store.recover_blocked_rework(
            repo,
            task_id,
            actor="coordinator",
            feedback_reason="Retry with corrective feedback",
            clean_root_if_predecessor_missing=True,
        ) == (False, "retained_terminal_candidate_process_live")
        assert child.poll() is None
    finally:
        child.kill()
        child.wait()


def test_nf00031_os_failure_names_the_operation_and_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An OSError escaping recovery is a TaskStoreError naming what failed.

    A bare ``[WinError 87] The parameter is incorrect`` names no call and no
    path; the original error stays chained and the card stays blocked.
    """

    repo, task_id, _request_id = _no_candidate_terminal_failure_fixture(tmp_path)
    _rewrite_no_candidate_failure(
        repo, task_id, lambda _card, failure: failure["evidence"].update(pid=4242),
    )
    failure = OSError(errno.EINVAL, "The parameter is incorrect", "probe-target")

    def refuse(_pid: int) -> bool:
        raise failure

    monkeypatch.setattr(task_store, "process_is_alive", refuse)

    with pytest.raises(task_store.TaskStoreError) as raised:
        task_store.recover_blocked_rework(
            repo,
            task_id,
            actor="coordinator",
            feedback_reason="Retry with corrective feedback",
            clean_root_if_predecessor_missing=True,
        )

    message = str(raised.value)
    assert message.startswith("recover_blocked_rework_os_error:")
    assert "_clean_root_no_candidate_failure_authority" in message
    assert "process_is_alive(raw_pid)" in message
    assert "path='probe-target'" in message
    assert "The parameter is incorrect" in message
    assert raised.value.__cause__ is failure
    assert _get_card(repo, task_id)["status"] == "blocked"


@pytest.mark.parametrize("validation_only_replay", [False, True])
@pytest.mark.parametrize("required_outputs", [False, True])
def test_recover_blocked_terminal_failure_retained_delta_without_required_outputs(
    tmp_path: Path, validation_only_replay: bool, required_outputs: bool,
) -> None:
    repo, candidate, hashes = _retained_terminal_failure_fixture(
        tmp_path, required_outputs=required_outputs,
    )

    candidate.write_bytes(b"tampered retained candidate\n")
    assert task_store.recover_blocked_rework(
        repo,
        "BLOCKED_RETAINED_EMPTY_OUTPUTS",
        actor="coordinator",
        feedback_reason="NeedFix: replay retained candidate",
        validation_only_replay=validation_only_replay,
    ) == (False, "retained_terminal_candidate_hash_mismatch")
    blocked_card = _get_card(repo, "BLOCKED_RETAINED_EMPTY_OUTPUTS")
    assert blocked_card["status"] == "blocked"
    assert "rework_predecessor" not in blocked_card

    candidate.write_bytes(b"retained candidate\n")
    assert task_store.recover_blocked_rework(
        repo,
        "BLOCKED_RETAINED_EMPTY_OUTPUTS",
        actor="coordinator",
        feedback_reason="NeedFix: replay retained candidate",
        validation_only_replay=validation_only_replay,
    ) == (True, "recovered")
    card = _get_card(repo, "BLOCKED_RETAINED_EMPTY_OUTPUTS")
    assert card["rework_predecessor"]["request_id"] == "a" * 32
    assert card["rework_predecessor"]["changed_path_hashes"] == hashes
    assert card["recovery_feedback"] == "NeedFix: replay retained candidate"
    if validation_only_replay:
        assert card["validation_only_replay_authorization"]["next_claim_epoch"] == 2
    else:
        assert "validation_only_replay_authorization" not in card
        assert task_store.recover_blocked_rework(
            repo, "BLOCKED_RETAINED_EMPTY_OUTPUTS", actor="coordinator",
            feedback_reason="NeedFix: replay retained candidate",
        ) == (True, "already_recovered")


def test_retained_terminal_scope_amendment_widens_and_recovers(tmp_path: Path) -> None:
    repo, _candidate, _hashes = _retained_terminal_failure_fixture(tmp_path)
    task_id = "BLOCKED_RETAINED_EMPTY_OUTPUTS"
    new_path = "tests/test_retained_scope_amendment_nf02209.py"

    assert task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator",
        feedback_reason="NeedFix: widen scope for retained candidate",
        allowed_writes_amendment=[new_path],
    ) == (True, "recovered")

    card = _get_card(repo, task_id)
    assert card["status"] == "pending"
    assert new_path in card["allowed_writes"]
    assert "src/aiworkhub/task_store.py" in card["allowed_writes"]
    (entry,) = card["allowed_writes_amendments"]
    assert set(entry) == {"paths", "actor", "request_id", "at"}
    assert entry["paths"] == [new_path]
    assert entry["request_id"] == "a" * 32
    assert card["rework_predecessor"]["request_id"] == "a" * 32


def test_retained_terminal_scope_narrowed_card_stays_refused(tmp_path: Path) -> None:
    repo, _candidate, _hashes = _retained_terminal_failure_fixture(
        tmp_path, required_outputs=True,
    )
    task_id = "BLOCKED_RETAINED_EMPTY_OUTPUTS"
    card = _get_card(repo, task_id)
    card["allowed_writes"] = [
        path for path in card["allowed_writes"] if path != "tests/test_retained_candidate.py"
    ]
    _ready, db_path = task_store._require_ready(repo)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE tasks SET card_json=? WHERE task_id=?", (json.dumps(card), task_id),
        )

    assert task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator", feedback_reason="NeedFix: narrowed scope",
    ) == (False, "retained_terminal_candidate_identity_invalid:workspace_allowed_writes")
    assert _get_card(repo, task_id)["status"] == "blocked"


@pytest.mark.parametrize(("mutation", "expected"), [
    ("missing_event", "no_retained_predecessor_evidence"),
    ("event_mismatch", "retained_terminal_candidate_event_mismatch"),
    ("claim_epoch", "retained_terminal_candidate_claim_epoch_invalid"),
    ("boolean_claim_epoch", "retained_terminal_candidate_claim_epoch_invalid"),
    ("identity_epoch", "retained_terminal_candidate_identity_invalid:claim_epoch_type"),
    ("request_id", "retained_terminal_candidate_identity_invalid:terminal_request_id"),
    ("launch_request_id", "retained_terminal_candidate_identity_invalid:launch_request_id"),
    ("task_id", "retained_terminal_candidate_identity_invalid:task_id"),
    ("repo", "retained_terminal_candidate_identity_invalid:repo"),
    ("baseline", "retained_terminal_candidate_baseline_mismatch"),
    ("live_pid", "retained_terminal_candidate_process_live"),
    ("symlink", "retained_terminal_candidate_bytes_invalid"),
    ("hardlink", "retained_terminal_candidate_bytes_invalid"),
    ("pinned_predecessor", "no_retained_predecessor_evidence"),
    ("terminal_review", "hard_blocker:scope_rejected"),
])
def test_normal_rework_terminal_failure_fallback_fails_closed(
    tmp_path: Path, mutation: str, expected: str,
) -> None:
    repo, candidate, _hashes = _retained_terminal_failure_fixture(
        tmp_path, required_outputs=True,
    )
    task_id = "BLOCKED_RETAINED_EMPTY_OUTPUTS"
    card = _get_card(repo, task_id)
    failure = card["terminal_failure"]
    evidence = failure["evidence"]
    if mutation == "event_mismatch":
        failure["recorded_at"] = "not-the-recorded-event"
    elif mutation == "claim_epoch":
        card["claim_epoch"] = 2
    elif mutation == "boolean_claim_epoch":
        card["claim_epoch"] = True
    elif mutation == "identity_epoch":
        evidence["request_identity"]["claim_epoch"] = True
    elif mutation == "request_id":
        failure["request_id"] = "b" * 32
    elif mutation == "launch_request_id":
        card["launch_request_id"] = "b" * 32
    elif mutation == "task_id":
        evidence["request_identity"]["task_id"] = "OTHER_TASK"
    elif mutation == "repo":
        evidence["request_identity"]["repo"] = str(tmp_path)
    elif mutation == "baseline":
        evidence["request_identity"]["base_oid"] = "unknown"
        evidence["workspace"]["base_oid"] = "unknown"
        (repo / "src/aiworkhub/task_store.py").write_bytes(b"new baseline\n")
    elif mutation == "live_pid":
        evidence["pid"] = os.getpid()
    elif mutation == "symlink":
        target = candidate.with_suffix(".retained")
        candidate.rename(target)
        _symlink_or_skip(candidate, target)
    elif mutation == "hardlink":
        os.link(candidate, candidate.with_suffix(".retained"))
    elif mutation == "pinned_predecessor":
        card["rework_predecessor"] = {
            "request_id": "reviewer-pinned-request", "workspace": {},
        }

    _ready, db_path = task_store._require_ready(repo)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE tasks SET card_json=? WHERE task_id=?",
            (json.dumps(card), task_id),
        )
        if mutation == "missing_event":
            conn.execute("DELETE FROM task_events WHERE task_id=?", (task_id,))
        elif mutation == "terminal_review":
            conn.execute(
                "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) "
                "VALUES (?, 'terminal_review', ?, ?, ?)",
                (task_id, card["runner"], json.dumps({"substatus": "scope_rejected"}),
                 "2026-08-06T00:00:00+00:00"),
            )
        elif mutation != "event_mismatch":
            conn.execute(
                "UPDATE task_events SET payload_json=? "
                "WHERE task_id=? AND event='terminal_failure'",
                (json.dumps(failure), task_id),
            )
        before_card = conn.execute(
            "SELECT card_json FROM tasks WHERE task_id=?", (task_id,),
        ).fetchone()
        before_events = conn.execute(
            "SELECT * FROM task_events WHERE task_id=? ORDER BY rowid", (task_id,),
        ).fetchall()

    assert task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator", feedback_reason="Fix retained test",
    ) == (False, expected)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT card_json FROM tasks WHERE task_id=?", (task_id,),
        ).fetchone() == before_card
        assert conn.execute(
            "SELECT * FROM task_events WHERE task_id=? ORDER BY rowid", (task_id,),
        ).fetchall() == before_events


def _git_commit_fixture_baseline(repo: Path) -> str:
    for argv in (
        ["git", "init", "-q"],
        ["git", "config", "core.autocrlf", "false"],
        [
            "git",
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "add",
            "src/aiworkhub/task_store.py",
            "tests/test_retained_candidate.py",
        ],
        [
            "git",
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "baseline",
        ],
    ):
        subprocess.run(argv, cwd=repo, check=True, capture_output=True, text=True)
    base_oid = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    task_id = "BLOCKED_RETAINED_EMPTY_OUTPUTS"
    card = _get_card(repo, task_id)
    failure = card["terminal_failure"]
    evidence = failure["evidence"]
    evidence["workspace"]["base_oid"] = base_oid
    evidence["request_identity"]["base_oid"] = base_oid
    _ready, db_path = task_store._require_ready(repo)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE tasks SET card_json=? WHERE task_id=?",
            (json.dumps(card), task_id),
        )
        conn.execute(
            "UPDATE task_events SET payload_json=? "
            "WHERE task_id=? AND event='terminal_failure'",
            (json.dumps(failure), task_id),
        )
    return base_oid


def test_retained_candidate_committed_drift_recovers(tmp_path: Path) -> None:
    repo, _candidate, hashes = _retained_terminal_failure_fixture(
        tmp_path, required_outputs=True,
    )
    _git_commit_fixture_baseline(repo)
    (repo / "src/aiworkhub/task_store.py").write_bytes(b"new baseline\n")
    for argv in (
        ["git", "add", "src/aiworkhub/task_store.py"],
        [
            "git",
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "drift",
        ],
    ):
        subprocess.run(argv, cwd=repo, check=True, capture_output=True, text=True)
    assert task_store.recover_blocked_rework(
        repo,
        "BLOCKED_RETAINED_EMPTY_OUTPUTS",
        actor="coordinator",
        feedback_reason="NeedFix: recover retained candidate across canonical drift",
    ) == (True, "recovered")
    card = _get_card(repo, "BLOCKED_RETAINED_EMPTY_OUTPUTS")
    assert card["rework_predecessor"]["request_id"] == "a" * 32
    assert card["rework_predecessor"]["changed_path_hashes"] == hashes


def test_retained_candidate_uncommitted_drift_refuses(tmp_path: Path) -> None:
    repo, _candidate, _hashes = _retained_terminal_failure_fixture(
        tmp_path, required_outputs=True,
    )
    _git_commit_fixture_baseline(repo)
    (repo / "src/aiworkhub/task_store.py").write_bytes(b"new baseline\n")
    assert task_store.recover_blocked_rework(
        repo,
        "BLOCKED_RETAINED_EMPTY_OUTPUTS",
        actor="coordinator",
        feedback_reason="NeedFix: refuse uncommitted canonical drift",
    ) == (False, "retained_terminal_candidate_baseline_mismatch")


def test_retained_candidate_assume_unchanged_drift_refuses(tmp_path: Path) -> None:
    repo, _candidate, _hashes = _retained_terminal_failure_fixture(
        tmp_path, required_outputs=True,
    )
    _git_commit_fixture_baseline(repo)
    (repo / "src/aiworkhub/task_store.py").write_bytes(b"new baseline\n")
    for argv in (
        ["git", "add", "src/aiworkhub/task_store.py"],
        [
            "git",
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "drift",
        ],
        ["git", "update-index", "--assume-unchanged", "src/aiworkhub/task_store.py"],
    ):
        subprocess.run(argv, cwd=repo, check=True, capture_output=True, text=True)
    (repo / "src/aiworkhub/task_store.py").write_bytes(b"uncommitted local edit\n")
    assert task_store.recover_blocked_rework(
        repo,
        "BLOCKED_RETAINED_EMPTY_OUTPUTS",
        actor="coordinator",
        feedback_reason="NeedFix: refuse assume-unchanged canonical drift",
    ) == (False, "retained_terminal_candidate_baseline_mismatch")


def test_retained_candidate_untracked_recreation_refuses(tmp_path: Path) -> None:
    repo, _candidate, _hashes = _retained_terminal_failure_fixture(
        tmp_path, required_outputs=True,
    )
    _git_commit_fixture_baseline(repo)
    for argv in (
        ["git", "rm", "-q", "src/aiworkhub/task_store.py"],
        [
            "git",
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "delete",
        ],
    ):
        subprocess.run(argv, cwd=repo, check=True, capture_output=True, text=True)
    (repo / "src/aiworkhub").mkdir(parents=True, exist_ok=True)
    (repo / "src/aiworkhub/task_store.py").write_bytes(b"recreated\n")
    assert task_store.recover_blocked_rework(
        repo,
        "BLOCKED_RETAINED_EMPTY_OUTPUTS",
        actor="coordinator",
        feedback_reason="NeedFix: refuse untracked recreation after committed deletion",
    ) == (False, "retained_terminal_candidate_baseline_mismatch")


def _git_commit_canonical_drift(repo: Path, *paths: str, amend: bool = False) -> None:
    for path in paths:
        (repo / path).write_bytes(f"drifted {path}\n".encode())
    commit = [
        "git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false",
        "commit", "-q",
    ]
    if amend:
        commit.append("--amend")
    commit += ["-m", "drift"]
    for argv in (["git", "add", *paths], commit):
        subprocess.run(argv, cwd=repo, check=True, capture_output=True, text=True)


def test_retained_candidate_committed_drift_git_runs_outside_write_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _candidate, _hashes = _retained_terminal_failure_fixture(
        tmp_path, required_outputs=True,
    )
    _git_commit_fixture_baseline(repo)
    _git_commit_canonical_drift(
        repo, "src/aiworkhub/task_store.py", "tests/test_retained_candidate.py",
    )
    _ready, db_path = task_store._require_ready(repo)
    leases_open = 0
    git_runs: list[tuple[list[str], int]] = []
    real_write_lease = db_writer.write_lease
    real_run = worker_workspace._run

    @contextlib.contextmanager
    def counting_write_lease(*args, **kwargs):
        nonlocal leases_open
        with real_write_lease(*args, **kwargs) as receipt:
            leases_open += 1
            try:
                yield receipt
            finally:
                leases_open -= 1

    def recording_run(argv, **kwargs):
        git_runs.append((list(argv), leases_open))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(db_writer, "write_lease", counting_write_lease)
    monkeypatch.setattr(worker_workspace, "_run", recording_run)

    with task_store._write_connection(db_path):
        worker_workspace._run(["git", "--version"], cwd=repo, phase="lease_probe")
    _argv, open_during_probe = git_runs.pop()
    assert open_during_probe > 0

    assert task_store.recover_blocked_rework(
        repo,
        "BLOCKED_RETAINED_EMPTY_OUTPUTS",
        actor="coordinator",
        feedback_reason="NeedFix: prove committed drift before taking the write lease",
    ) == (True, "recovered")
    probes = [
        verb for argv, _open in git_runs for verb in ("merge-base", "cat-file") if verb in argv
    ]
    assert probes == ["merge-base", "cat-file", "cat-file"]
    assert [argv for argv, open_leases in git_runs if open_leases] == []


def test_retained_candidate_committed_drift_refuses_head_not_descending_from_base(
    tmp_path: Path,
) -> None:
    repo, _candidate, _hashes = _retained_terminal_failure_fixture(
        tmp_path, required_outputs=True,
    )
    base_oid = _git_commit_fixture_baseline(repo)
    _git_commit_canonical_drift(repo, "src/aiworkhub/task_store.py", amend=True)
    head_blob = subprocess.run(
        ["git", "cat-file", "blob", "HEAD:src/aiworkhub/task_store.py"],
        cwd=repo, check=True, capture_output=True,
    ).stdout
    assert head_blob == (repo / "src/aiworkhub/task_store.py").read_bytes()
    assert subprocess.run(
        ["git", "merge-base", "--is-ancestor", base_oid, "HEAD"],
        cwd=repo, capture_output=True,
    ).returncode == 1
    assert task_store.recover_blocked_rework(
        repo,
        "BLOCKED_RETAINED_EMPTY_OUTPUTS",
        actor="coordinator",
        feedback_reason="NeedFix: refuse committed drift when HEAD does not descend from base",
    ) == (False, "retained_terminal_candidate_baseline_mismatch")


def test_retained_candidate_committed_drift_refuses_canonical_change_after_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _candidate, _hashes = _retained_terminal_failure_fixture(
        tmp_path, required_outputs=True,
    )
    _git_commit_fixture_baseline(repo)
    _git_commit_canonical_drift(repo, "src/aiworkhub/task_store.py")
    real_probe = task_store._pre_lease_committed_drift_proof
    proofs: list[dict[tuple[str, str], str]] = []

    def probe_then_edit(*args, **kwargs):
        proofs.append(real_probe(*args, **kwargs))
        (repo / "src/aiworkhub/task_store.py").write_bytes(b"edited after the probe\n")
        return proofs[-1]

    monkeypatch.setattr(task_store, "_pre_lease_committed_drift_proof", probe_then_edit)
    refusal = task_store.recover_blocked_rework(
        repo,
        "BLOCKED_RETAINED_EMPTY_OUTPUTS",
        actor="coordinator",
        feedback_reason="NeedFix: refuse canonical change between the probe and the lease",
    )
    assert [bool(proof) for proof in proofs] == [True]
    assert refusal == (False, "retained_terminal_candidate_baseline_mismatch")


def test_committed_drift_proof_covers_a_launched_card_only_when_asked(
    tmp_path: Path,
) -> None:
    """NF-2026-02807: the cancel-for-amend pin proves drift on a card that is not blocked."""
    task_id = "BLOCKED_RETAINED_EMPTY_OUTPUTS"
    repo, _candidate, _hashes = _retained_terminal_failure_fixture(
        tmp_path, required_outputs=True,
    )
    base_oid = _git_commit_fixture_baseline(repo)
    _git_commit_canonical_drift(repo, "src/aiworkhub/task_store.py")
    _ready, db_path = task_store._require_ready(repo)
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE tasks SET status='processing', worker_status='claimed' WHERE task_id=?",
            (task_id,),
        )
        conn.commit()
    assert task_store._pre_lease_committed_drift_proof(repo, db_path, task_id) == {}
    proof = task_store._pre_lease_committed_drift_proof(repo, db_path, task_id, status=None)
    assert list(proof) == [(base_oid, "src/aiworkhub/task_store.py")]


def _setup_repo(tmp_path: Path) -> Path:
    """Create and initialize a minimal repo for task_store tests."""
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    return repo


def _insert_processing_task(
    repo: Path, task_id: str, *, request_id: str,
    allowed_writes: list[str] | None = None,
    required_outputs: list[str] | None = None,
) -> None:
    _readiness, db_path = task_store._require_ready(repo)
    now = "2026-08-06T00:00:00+00:00"
    card = {
        "task_id": task_id,
        "runner": "codex_worker_test",
        "topic": "aiworkhub_blocked_rework_recovery",
        "allowed_writes": allowed_writes or ["src/aiworkhub/task_store.py"],
        "required_outputs": required_outputs or [],
        "claim_epoch": 1,
        "launch_request_id": request_id,
    }
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, claimed_by, claimed_at, "
            "started_at) VALUES (?, ?, ?, 'processing', 'in_progress', '', '', ?, ?, ?, ?, ?, ?)",
            (task_id, "codex_worker_test", "aiworkhub_blocked_rework_recovery", json.dumps(card),
             now, now, "codex_worker_test", now, now),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_blocked_task(
    repo: Path,
    task_id: str,
    *,
    runner: str = "codex_worker_test",
    terminal_substatus: str = "validation_failed",
    terminal_evidence: dict | None = None,
    reject_review_reason: str = "",
    extra_card: dict | None = None,
    worker_status: str = "validation_failed",
    claimed_by: str = "",
    topic: str = "aiworkhub_blocked_rework_recovery",
) -> None:
    """Insert a blocked task with terminal-review predecessor evidence."""
    _readiness, db_path = task_store._require_ready(repo)
    now = "2026-08-06T00:00:00+00:00"

    evidence = dict(terminal_evidence or _TERMINAL_REVIEW_EVIDENCE)
    card = {
        "task_id": task_id,
        "runner": runner,
        "topic": topic,
        "mode": "",
        "allowed_writes": ["src/aiworkhub/task_store.py"],
        "objective": "Implement blocked rework recovery",
        "terminal_review": {
            "substatus": terminal_substatus,
            "evidence": evidence,
            "deterministic_verification": {
                "applicable": True,
                "pass": False,
                "substatus": terminal_substatus,
                "reason": "evidence_verdict_failed",
                "claim_epoch": 0,
                "evidence_verdict": {
                    "passed": False,
                    "validation_count": 1,
                    "failed_validation_count": 1,
                    "required_output_count": 0,
                    "missing_required_output_count": 0,
                },
            },
            "recorded_at": now,
            "runner": runner,
            "claim_epoch": 0,
        },
        "terminal_substatus": terminal_substatus,
        "deterministic_verification": {
            "applicable": True,
            "pass": False,
            "substatus": terminal_substatus,
            "reason": "evidence_verdict_failed",
            "claim_epoch": 0,
            "evidence_verdict": {"passed": False, "validation_count": 1, "failed_validation_count": 1},
        },
        "blocker_reason": f"{terminal_substatus}: tests failed",
        "blocked_at": now,
        "blocked_by": runner,
        "claim_epoch": 0,
    }
    if reject_review_reason:
        card["reject_review"] = {
            "to": "pending",
            "reason": reject_review_reason,
            "recorded_at": now,
        }
    if extra_card:
        card.update(extra_card)

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, claimed_by, claimed_at, started_at, "
            "completed_at) "
            "VALUES (?, ?, ?, 'blocked', ?, '', '', "
            "?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                runner,
                topic,
                worker_status,
                json.dumps(card),
                now,
                now,
                claimed_by,
                now if claimed_by else "",
                now if claimed_by else "",
                now,
            ),
        )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'terminal_review', ?, ?, ?)",
            (
                task_id,
                runner,
                json.dumps({"substatus": terminal_substatus, "evidence": evidence}),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _get_card(repo: Path, task_id: str) -> dict:
    task = task_store.get_task(repo, task_id)
    assert task is not None, f"task {task_id} not found"
    return task


# ---------------------------------------------------------------------------
# Successful recovery
# ---------------------------------------------------------------------------


def test_recover_blocked_validation_failed_with_feedback_requeues_to_pending(
    tmp_path: Path,
) -> None:
    """A blocked task with retained predecessor evidence and residual feedback
    is safely requeued to pending, preserving history."""
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "BLOCKED_NEEDFIX_01",
        terminal_substatus="validation_failed",
        reject_review_reason="NeedFix: handle edge case when input is empty",
    )

    ok, state = task_store.recover_blocked_rework(
        repo,
        "BLOCKED_NEEDFIX_01",
        actor="coordinator",
        feedback_reason="NeedFix: handle edge case when input is empty",
    )
    assert (ok, state) == (True, "recovered")

    task = _get_card(repo, "BLOCKED_NEEDFIX_01")
    assert task["status"] == "pending"
    assert task["worker_status"] == "unclaimed"
    assert task.get("claimed_by") in (None, "")
    assert task.get("claimed_at") in (None, "")
    assert task.get("claim_epoch") == 1
    assert task.get("recovery_epoch") == 1
    assert task.get("recovered_by") == "coordinator"
    assert task.get("recovery_feedback") == "NeedFix: handle edge case when input is empty"

    # Predecessor evidence is preserved.
    pred = task.get("recovery_predecessor")
    assert isinstance(pred, dict)
    assert pred["terminal_substatus"] == "validation_failed"
    assert pred["changed_path_hashes"] == {
        "src/aiworkhub/task_store.py": "abc123hash",
    }

    # Audit event is recorded.
    events = task_store.get_task_events(repo, "BLOCKED_NEEDFIX_01")
    event_names = [e["event"] for e in events]
    assert "blocked_rework_recovery" in event_names
    # Terminal review event is preserved.
    assert "terminal_review" in event_names


def test_recover_blocked_worker_failed_with_feedback_requeues_to_pending(
    tmp_path: Path,
) -> None:
    """A worker_failed blocked task with feedback is recoverable."""
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "BLOCKED_WORKER_FAIL",
        terminal_substatus="worker_failed",
        reject_review_reason="NeedFix: worker crashed due to OOM",
    )

    ok, state = task_store.recover_blocked_rework(
        repo,
        "BLOCKED_WORKER_FAIL",
        actor="coordinator",
        feedback_reason="NeedFix: worker crashed due to OOM",
    )
    assert (ok, state) == (True, "recovered")
    assert _get_card(repo, "BLOCKED_WORKER_FAIL")["status"] == "pending"


def test_quality_review_recovery_requires_packet_bound_relaunch(
    tmp_path: Path,
) -> None:
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "BLOCKED_REVIEWER",
        topic="quality_review",
        terminal_substatus="worker_failed",
        reject_review_reason="Retry exact reviewer packet",
        extra_card={
            "quality_review": {
                "target_request_id": "a" * 32,
                "target_task_id": "TARGET_TASK",
                "packet_sha256": "b" * 64,
            }
        },
    )

    ok, state = task_store.recover_blocked_rework(
        repo,
        "BLOCKED_REVIEWER",
        actor="coordinator",
        feedback_reason="Retry exact reviewer packet",
    )

    assert (ok, state) == (
        False,
        "quality_review_recovery_requires_bound_relaunch",
    )
    assert _get_card(repo, "BLOCKED_REVIEWER")["status"] == "blocked"
    events = task_store.get_task_events(repo, "BLOCKED_REVIEWER")
    assert "blocked_rework_recovery" not in {event["event"] for event in events}


def _missing_rework_predecessor(repo: Path, tmp_path: Path) -> dict:
    request_id = "a" * 32
    return {
        "request_id": request_id,
        "changed_path_hashes": {"src/aiworkhub/task_store.py": "b" * 64},
        "workspace": {
            "request_id": request_id,
            "repo": str(repo),
            "path": str((tmp_path / "removed-worktree").resolve()),
            "home": str((tmp_path / "removed-home").resolve()),
            "allowed_writes": ["src/aiworkhub/task_store.py"],
        },
    }


def test_recover_missing_predecessor_can_explicitly_use_clean_root(
    tmp_path: Path,
) -> None:
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "CLEAN_ROOT_MISSING_PREDECESSOR",
        terminal_substatus="validation_failed",
        reject_review_reason="Reconstruct the bounded candidate on current HEAD",
        extra_card={
            "rework_predecessor": _missing_rework_predecessor(repo, tmp_path),
        },
    )

    ok, state = task_store.recover_blocked_rework(
        repo,
        "CLEAN_ROOT_MISSING_PREDECESSOR",
        actor="coordinator",
        feedback_reason="Reconstruct the bounded candidate on current HEAD",
        clean_root_if_predecessor_missing=True,
    )

    assert (ok, state) == (True, "recovered")
    task = _get_card(repo, "CLEAN_ROOT_MISSING_PREDECESSOR")
    assert "rework_predecessor" not in task
    assert task["recovery_mode"] == "clean_root_missing_predecessor"
    authorization = task["clean_root_recovery_authorization"]
    assert authorization["predecessor_request_id"] == "a" * 32
    assert authorization["changed_path_hashes"] == {
        "src/aiworkhub/task_store.py": "b" * 64
    }
    events = task_store.get_task_events(repo, "CLEAN_ROOT_MISSING_PREDECESSOR")
    assert "blocked_rework_recovery" in {event["event"] for event in events}


def test_already_recovered_missing_predecessor_can_be_clean_root_authorized(
    tmp_path: Path,
) -> None:
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "CLEAN_ROOT_AFTER_RECOVERY",
        terminal_substatus="validation_failed",
        reject_review_reason="Reconstruct on current HEAD",
        extra_card={
            "rework_predecessor": _missing_rework_predecessor(repo, tmp_path),
        },
    )
    assert task_store.recover_blocked_rework(
        repo,
        "CLEAN_ROOT_AFTER_RECOVERY",
        actor="coordinator",
        feedback_reason="Reconstruct on current HEAD",
    ) == (True, "recovered")

    ok, state = task_store.recover_blocked_rework(
        repo,
        "CLEAN_ROOT_AFTER_RECOVERY",
        actor="coordinator",
        feedback_reason="Reconstruct on current HEAD",
        clean_root_if_predecessor_missing=True,
    )

    assert (ok, state) == (True, "recovered_clean_root")
    task = _get_card(repo, "CLEAN_ROOT_AFTER_RECOVERY")
    assert "rework_predecessor" not in task
    assert task["recovery_mode"] == "clean_root_missing_predecessor"
    events = task_store.get_task_events(repo, "CLEAN_ROOT_AFTER_RECOVERY")
    assert "blocked_rework_clean_root_authorized" in {
        event["event"] for event in events
    }


def _unusable_rework_predecessor(repo: Path) -> tuple[dict, Path]:
    request_id = "c" * 32
    workspace = (
        repo / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"
    )
    relative = "src/aiworkhub/storage_retention.py"
    candidate = workspace / relative
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"def broken(:\n")
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    return (
        {
            "request_id": request_id,
            "changed_path_hashes": {relative: digest},
            "workspace": {
                "request_id": request_id,
                "repo": str(repo),
                "path": str(workspace),
                "home": str(workspace.parent / "home"),
                "allowed_writes": [relative],
            },
        },
        candidate,
    )


def test_pending_parse_broken_predecessor_can_explicitly_use_clean_root(
    tmp_path: Path,
) -> None:
    repo = _setup_repo(tmp_path)
    predecessor, _candidate = _unusable_rework_predecessor(repo)
    task_id = "CLEAN_ROOT_UNUSABLE_PREDECESSOR"
    reason = (
        "vscode_lm_initial_source_graph_prefetch_failed:"
        "rework_overlay_extract_failed:"
        "src/aiworkhub/storage_retention.py:parse_error_fail_closed"
    )
    _insert_blocked_task(
        repo,
        task_id,
        reject_review_reason="Reconstruct the invalid retained candidate",
        extra_card={
            "rework_predecessor": predecessor,
            "operational_blocker": {"kind": "launch_blocked", "reason": reason},
        },
    )
    _readiness, db_path = task_store._require_ready(repo)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE tasks SET status='pending', worker_status='unclaimed' "
            "WHERE task_id=?",
            (task_id,),
        )

    ok, state = task_store.recover_blocked_rework(
        repo,
        task_id,
        actor="coordinator",
        feedback_reason="Reconstruct on the clean canonical root",
        clean_root_if_predecessor_missing=True,
    )

    assert (ok, state) == (True, "recovered_clean_root")
    task = _get_card(repo, task_id)
    assert "rework_predecessor" not in task
    assert task["recovery_mode"] == "clean_root_unusable_predecessor"
    authorization = task["clean_root_recovery_authorization"]
    assert authorization["unusable_path"] == "src/aiworkhub/storage_retention.py"
    assert authorization["unusable_reason"] == reason
    assert "operational_blocker" not in task


def test_pending_parse_broken_predecessor_clean_root_rejects_hash_mismatch(
    tmp_path: Path,
) -> None:
    repo = _setup_repo(tmp_path)
    predecessor, candidate = _unusable_rework_predecessor(repo)
    task_id = "CLEAN_ROOT_UNUSABLE_TAMPERED"
    _insert_blocked_task(
        repo,
        task_id,
        reject_review_reason="Reconstruct the invalid retained candidate",
        extra_card={
            "rework_predecessor": predecessor,
            "operational_blocker": {
                "kind": "launch_blocked",
                "reason": (
                    "vscode_lm_initial_source_graph_prefetch_failed:"
                    "rework_overlay_extract_failed:"
                    "src/aiworkhub/storage_retention.py:parse_error_fail_closed"
                ),
            },
        },
    )
    _readiness, db_path = task_store._require_ready(repo)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE tasks SET status='pending', worker_status='unclaimed' "
            "WHERE task_id=?",
            (task_id,),
        )
    candidate.write_bytes(b"def differently_broken(:\n")

    assert task_store.recover_blocked_rework(
        repo,
        task_id,
        actor="coordinator",
        feedback_reason="Reconstruct on the clean canonical root",
        clean_root_if_predecessor_missing=True,
    ) == (False, "clean_root_rework_candidate_hash_mismatch")
    assert "rework_predecessor" in _get_card(repo, task_id)


def test_clean_root_recovery_is_incompatible_with_validation_only_replay(
    tmp_path: Path,
) -> None:
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "CLEAN_ROOT_REPLAY_FORBIDDEN",
        terminal_substatus="validation_failed",
        reject_review_reason="Replay exact retained bytes",
        extra_card={
            "rework_predecessor": _missing_rework_predecessor(repo, tmp_path),
        },
    )

    ok, state = task_store.recover_blocked_rework(
        repo,
        "CLEAN_ROOT_REPLAY_FORBIDDEN",
        actor="coordinator",
        feedback_reason="Replay exact retained bytes",
        validation_only_replay=True,
        clean_root_if_predecessor_missing=True,
    )

    assert (ok, state) == (
        False,
        "clean_root_incompatible_with_validation_only_replay",
    )


# ---------------------------------------------------------------------------
# Idempotent retry
# ---------------------------------------------------------------------------


def test_recover_already_recovered_task_returns_idempotent_already_recovered(
    tmp_path: Path,
) -> None:
    """Calling recover on an already-recovered (pending) task returns
    already_recovered without duplicating audit history."""
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "IDEMPOTENT_01",
        terminal_substatus="validation_failed",
        reject_review_reason="NeedFix: rework needed",
    )

    # First recovery.
    ok, state = task_store.recover_blocked_rework(
        repo, "IDEMPOTENT_01", actor="coordinator",
        feedback_reason="NeedFix: rework needed",
    )
    assert (ok, state) == (True, "recovered")
    events_after_first = len(task_store.get_task_events(repo, "IDEMPOTENT_01"))

    # Second call -- idempotent.
    ok, state = task_store.recover_blocked_rework(
        repo, "IDEMPOTENT_01", actor="coordinator",
        feedback_reason="NeedFix: rework needed",
    )
    assert (ok, state) == (True, "already_recovered")

    # No duplicate audit event.
    events_after_second = len(task_store.get_task_events(repo, "IDEMPOTENT_01"))
    assert events_after_second == events_after_first

    # Task is still pending.
    assert _get_card(repo, "IDEMPOTENT_01")["status"] == "pending"


def test_recover_allows_second_cycle_after_reblock(
    tmp_path: Path,
) -> None:
    """A task that was recovered, re-claimed, and blocked again can be
    recovered a second time (new recovery cycle)."""
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "CYCLE_02",
        terminal_substatus="validation_failed",
        reject_review_reason="NeedFix: first attempt",
    )

    # First recovery.
    ok, _ = task_store.recover_blocked_rework(
        repo, "CYCLE_02", actor="coordinator",
        feedback_reason="NeedFix: first attempt",
    )
    assert ok

    # Simulate re-block (worker picked up, failed again).
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE tasks SET status='blocked', worker_status='validation_failed' "
            "WHERE task_id='CYCLE_02'"
        )
        conn.commit()
    finally:
        conn.close()

    # Second recovery should succeed (new cycle).
    ok, state = task_store.recover_blocked_rework(
        repo, "CYCLE_02", actor="coordinator",
        feedback_reason="NeedFix: second attempt",
    )
    assert (ok, state) == (True, "recovered")
    assert _get_card(repo, "CYCLE_02")["status"] == "pending"


# ---------------------------------------------------------------------------
# Fail closed: hard blockers
# ---------------------------------------------------------------------------


def test_recover_dependency_blocked_task_fails_closed(
    tmp_path: Path,
) -> None:
    """A dependency-blocked task must not be silently recovered."""
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "DEP_BLOCKED_01",
        terminal_substatus="dependency_blocked",
        reject_review_reason="waiting for prerequisite",
    )

    ok, state = task_store.recover_blocked_rework(
        repo, "DEP_BLOCKED_01", actor="coordinator",
        feedback_reason="waiting for prerequisite",
    )
    assert (ok, state) == (False, "hard_blocker:dependency_blocked")
    assert _get_card(repo, "DEP_BLOCKED_01")["status"] == "blocked"


def test_recover_scope_rejected_task_fails_closed(
    tmp_path: Path,
) -> None:
    """A scope-rejected task must not be silently recovered."""
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "SCOPE_REJECTED_01",
        terminal_substatus="scope_rejected",
        reject_review_reason="out of scope",
    )

    ok, state = task_store.recover_blocked_rework(
        repo, "SCOPE_REJECTED_01", actor="coordinator",
        feedback_reason="out of scope",
    )
    assert (ok, state) == (False, "hard_blocker:scope_rejected")
    assert _get_card(repo, "SCOPE_REJECTED_01")["status"] == "blocked"


def test_recover_generic_blocked_substatus_fails_closed(
    tmp_path: Path,
) -> None:
    """A task with the generic 'blocked' terminal substatus fails closed
    since its blocker nature is unknown."""
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "GENERIC_BLOCKED_01",
        terminal_substatus="blocked",
        reject_review_reason="unspecified blocker",
    )

    ok, state = task_store.recover_blocked_rework(
        repo, "GENERIC_BLOCKED_01", actor="coordinator",
        feedback_reason="unspecified blocker",
    )
    assert (ok, state) == (False, "hard_blocker:blocked")
    assert _get_card(repo, "GENERIC_BLOCKED_01")["status"] == "blocked"


# ---------------------------------------------------------------------------
# Fail closed: missing evidence
# ---------------------------------------------------------------------------


def test_recover_without_terminal_review_evidence_fails_closed(
    tmp_path: Path,
) -> None:
    """A blocked task without retained terminal_review predecessor fails."""
    repo = _setup_repo(tmp_path)
    _readiness, db_path = task_store._require_ready(repo)
    now = "2026-08-06T00:00:00+00:00"
    card = {"task_id": "NO_EVIDENCE_01", "runner": "test", "topic": "test"}
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, "
            "card_json, created_at, updated_at, completed_at) "
            "VALUES ('NO_EVIDENCE_01', 'test', 'test', 'blocked', 'blocked', "
            "?, ?, ?, ?)",
            (json.dumps(card), now, now, now),
        )
        conn.commit()
    finally:
        conn.close()

    ok, state = task_store.recover_blocked_rework(
        repo, "NO_EVIDENCE_01", actor="coordinator",
        feedback_reason="some feedback",
    )
    assert (ok, state) == (False, "no_retained_predecessor_evidence")
    assert _get_card(repo, "NO_EVIDENCE_01")["status"] == "blocked"


def test_recover_without_feedback_reason_fails_closed(
    tmp_path: Path,
) -> None:
    """A blocked task with predecessor evidence but no residual feedback fails."""
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "NO_FEEDBACK_01",
        terminal_substatus="validation_failed",
    )

    ok, state = task_store.recover_blocked_rework(
        repo, "NO_FEEDBACK_01", actor="coordinator",
        feedback_reason="",
    )
    assert (ok, state) == (False, "no_residual_feedback")
    assert _get_card(repo, "NO_FEEDBACK_01")["status"] == "blocked"


def test_recover_with_reject_review_feedback_from_card_succeeds(
    tmp_path: Path,
) -> None:
    """When feedback_reason is empty but card contains reject_review reason,
    recovery succeeds using the card-level feedback."""
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "CARD_FEEDBACK_01",
        terminal_substatus="validation_failed",
        reject_review_reason="NeedFix: card-level feedback present",
    )

    # feedback_reason param is empty, but card has reject_review.reason.
    ok, state = task_store.recover_blocked_rework(
        repo, "CARD_FEEDBACK_01", actor="coordinator",
        feedback_reason="",
    )
    assert (ok, state) == (True, "recovered")
    assert _get_card(repo, "CARD_FEEDBACK_01")["status"] == "pending"


# ---------------------------------------------------------------------------
# Fail closed: live claim
# ---------------------------------------------------------------------------


def test_recover_live_claimed_task_fails_closed(
    tmp_path: Path,
) -> None:
    """A task with an active claim must not be silently recovered."""
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "LIVE_CLAIM_01",
        terminal_substatus="validation_failed",
        reject_review_reason="NeedFix: rework",
        worker_status="claimed",
        claimed_by="some_worker",
    )

    ok, state = task_store.recover_blocked_rework(
        repo, "LIVE_CLAIM_01", actor="coordinator",
        feedback_reason="NeedFix: rework",
    )
    assert (ok, state) == (False, "live_claim_detected")


# ---------------------------------------------------------------------------
# Fail closed: non-blocked
# ---------------------------------------------------------------------------


def test_recover_pending_task_fails_closed(tmp_path: Path) -> None:
    """A pending (never-blocked) task must not be recovered."""
    repo = _setup_repo(tmp_path)
    _readiness, db_path = task_store._require_ready(repo)
    now = "2026-08-06T00:00:00+00:00"
    card = {"task_id": "FRESH_TASK", "runner": "test", "topic": "test"}
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, "
            "card_json, created_at, updated_at) "
            "VALUES ('FRESH_TASK', 'test', 'test', 'pending', 'unclaimed', ?, ?, ?)",
            (json.dumps(card), now, now),
        )
        conn.commit()
    finally:
        conn.close()

    ok, state = task_store.recover_blocked_rework(
        repo, "FRESH_TASK", actor="coordinator",
        feedback_reason="some feedback",
    )
    assert (ok, state) == (False, "not_blocked:current=pending")


def test_recover_processing_task_fails_closed(tmp_path: Path) -> None:
    """A processing task must not be recovered."""
    repo = _setup_repo(tmp_path)
    _readiness, db_path = task_store._require_ready(repo)
    now = "2026-08-06T00:00:00+00:00"
    card = {"task_id": "PROCESSING_TASK", "runner": "test", "topic": "test"}
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, "
            "card_json, created_at, updated_at, claimed_by, claimed_at) "
            "VALUES ('PROCESSING_TASK', 'test', 'test', 'processing', 'claimed', "
            "?, ?, ?, 'worker_1', ?)",
            (json.dumps(card), now, now, now),
        )
        conn.commit()
    finally:
        conn.close()

    ok, state = task_store.recover_blocked_rework(
        repo, "PROCESSING_TASK", actor="coordinator",
        feedback_reason="some feedback",
    )
    assert ok is False
    assert "not_blocked" in state


# ---------------------------------------------------------------------------
# Fail closed: task not found
# ---------------------------------------------------------------------------


def test_recover_unknown_task_fails_closed(tmp_path: Path) -> None:
    """Recovering a non-existent task returns task_not_found."""
    repo = _setup_repo(tmp_path)
    ok, state = task_store.recover_blocked_rework(
        repo, "NONEXISTENT_TASK", actor="coordinator",
        feedback_reason="some feedback",
    )
    assert (ok, state) == (False, "task_not_found")


# ---------------------------------------------------------------------------
# Regression: NeedFix foundation scenario
# ---------------------------------------------------------------------------


def test_regression_blocked_needfix_foundation_scenario_preserves_lineage(
    tmp_path: Path,
) -> None:
    """Models the blocked NeedFix foundation scenario: a task undergoes
    terminal_review -> reject_review with NeedFix disposition, then is
    recovered for rework without creating a replacement task."""
    repo = _setup_repo(tmp_path)
    task_id = "NEEDFIX_FOUNDATION"

    # Step 1: Insert a blocked task with full NeedFix evidence.
    _insert_blocked_task(
        repo,
        task_id,
        terminal_substatus="validation_failed",
        reject_review_reason="NeedFix: fix the edge case in validation logic",
        extra_card={
            "predecessor_task_id": task_id,  # same ID, rework cycle
            "predecessor_sha256": "deadbeefcafe",
            "residual_feedback": "The validation should handle empty string input",
            "terminal_outcome": "validation_failed",
        },
    )

    # Step 2: Recover.
    ok, state = task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator",
        feedback_reason="NeedFix: fix the edge case in validation logic",
    )
    assert (ok, state) == (True, "recovered")

    task = _get_card(repo, task_id)

    # Step 3: Task identity is preserved (no replacement).
    assert task["task_id"] == task_id
    assert task["runner"] == "codex_worker_test"
    assert task["topic"] == "aiworkhub_blocked_rework_recovery"

    # Step 4: Task is pending for rework.
    assert task["status"] == "pending"
    assert task["worker_status"] == "unclaimed"

    # Step 5: Lineage is preserved.
    assert task["claim_epoch"] == 1
    assert task["recovery_epoch"] == 1

    # Step 6: Predecessor evidence is pinned.
    pred = task["recovery_predecessor"]
    assert pred["terminal_substatus"] == "validation_failed"
    assert pred["changed_path_hashes"] == {
        "src/aiworkhub/task_store.py": "abc123hash",
    }

    # Step 7: Durable extra fields are preserved while current-episode truth
    # is cleared from card_json.
    assert task.get("predecessor_sha256") == "deadbeefcafe"
    assert task.get("residual_feedback") == "The validation should handle empty string input"
    assert task.get("terminal_outcome") in (None, "")

    # Step 8: Episode fields are cleared.
    assert task.get("terminal_substatus") in (None, "")
    assert task.get("blocker_reason") in (None, "")
    assert task.get("launch_error") in (None, "")
    assert task.get("launch_failed") in (None, "")

    # Step 9: Audit trail is intact.
    events = task_store.get_task_events(repo, task_id)
    event_names = [e["event"] for e in events]
    assert "terminal_review" in event_names
    assert "blocked_rework_recovery" in event_names

    # Step 10: Idempotent retry.
    ok2, state2 = task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator",
        feedback_reason="NeedFix: fix the edge case in validation logic",
    )
    assert (ok2, state2) == (True, "already_recovered")


# ---------------------------------------------------------------------------
# History / evidence preservation
# ---------------------------------------------------------------------------


def test_recovery_preserves_original_terminal_review_in_events(
    tmp_path: Path,
) -> None:
    """Terminal evidence remains durable without contaminating a new episode."""
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "PRESERVE_EVIDENCE",
        terminal_substatus="timed_out",
        reject_review_reason="NeedFix: increase timeout",
    )

    task_store.recover_blocked_rework(
        repo, "PRESERVE_EVIDENCE", actor="coordinator",
        feedback_reason="NeedFix: increase timeout",
    )

    task = _get_card(repo, "PRESERVE_EVIDENCE")
    assert task.get("terminal_review") is None
    assert task.get("deterministic_verification") is None
    assert task["recovery_predecessor"]["terminal_substatus"] == "timed_out"

    events = task_store.get_task_events(repo, "PRESERVE_EVIDENCE")
    terminal_events = [event for event in events if event["event"] == "terminal_review"]
    assert len(terminal_events) == 1


def test_recovery_bumps_claim_epoch_for_fresh_lineage(
    tmp_path: Path,
) -> None:
    """Each recovery cycle produces a strictly increasing claim_epoch."""
    repo = _setup_repo(tmp_path)
    _insert_blocked_task(
        repo,
        "EPOCH_BUMP",
        terminal_substatus="validation_failed",
        reject_review_reason="NeedFix: fix bug",
        extra_card={"claim_epoch": 2},
    )

    task_store.recover_blocked_rework(
        repo, "EPOCH_BUMP", actor="coordinator",
        feedback_reason="NeedFix: fix bug",
    )

    task = _get_card(repo, "EPOCH_BUMP")
    assert task["claim_epoch"] == 3
    assert task["recovery_epoch"] == 3


def test_validation_replay_binds_exact_reviewer_transport_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _setup_repo(tmp_path)
    task_id = "REVIEWER_TRANSPORT_EXACT"
    request_id = "1" * 32
    workspace = repo / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"
    candidate = workspace / "src" / "result.py"
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"retained\n")
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    predecessor = {
        "request_id": request_id,
        "task_id": task_id,
        "changed_path_hashes": {"src/result.py": digest},
        "workspace": {
            "request_id": request_id,
            "repo": str(repo),
            "path": str(workspace),
        },
    }
    _insert_blocked_task(
        repo,
        task_id,
        reject_review_reason="rerun retained validation",
        extra_card={"rework_predecessor": predecessor},
    )
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        for event_request_id in (request_id, "2" * 32):
            payload = {
                "substatus": "validation_failed",
                "evidence": {
                    "changed_path_hashes": {"src/result.py": digest},
                    "request_identity": {
                        "request_id": event_request_id,
                        "task_id": task_id,
                        "repo": str(repo),
                    },
                },
            }
            conn.execute(
                "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) "
                "VALUES (?, 'terminal_review', 'codex_worker_test', ?, ?)",
                (task_id, json.dumps(payload), "2026-08-06T00:00:01+00:00"),
            )
        conn.commit()
    finally:
        conn.close()

    # The retained candidate is hashed through one no-follow descriptor open
    # (_replay_candidate_sha256), so the read failure is injected there.
    original_os_open = os.open

    def fail_candidate_open(path, flags, *args, **kwargs):  # type: ignore[no-untyped-def]
        if os.fspath(path) == os.fspath(candidate):
            raise OSError("candidate became unreadable")
        return original_os_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(task_store.os, "open", fail_candidate_open)
        assert task_store.recover_blocked_rework(
            repo,
            task_id,
            feedback_reason="rerun retained validation",
            validation_only_replay=True,
        ) == (
            False,
            "validation_only_replay_candidate_invalid:read_failed:"
            "OSError:errno=None:src/result.py",
        )
        blocked_card = _get_card(repo, task_id)
        assert blocked_card["status"] == "blocked"
        assert "validation_only_replay_authorization" not in blocked_card

    assert task_store.recover_blocked_rework(
        repo,
        task_id,
        feedback_reason="rerun retained validation",
        validation_only_replay=True,
    ) == (True, "recovered")
    card = _get_card(repo, task_id)
    assert card["status"] == "pending"
    assert card["validation_only_replay_authorization"][
        "predecessor_request_id"
    ] == request_id


def test_recovery_accepts_launch_failed_and_timed_out_substatuses(
    tmp_path: Path,
) -> None:
    """Launch failures and timeouts are rework-eligible."""
    for substatus in ("launch_failed", "timed_out", "token_budget_exceeded"):
        parent = tmp_path / substatus
        parent.mkdir()
        repo = _setup_repo(parent)
        task_id = f"RECOVER_{substatus.upper()}"
        _insert_blocked_task(
            repo,
            task_id,
            terminal_substatus=substatus,
            reject_review_reason=f"NeedFix: {substatus} recovery",
        )
        ok, state = task_store.recover_blocked_rework(
            repo, task_id, actor="coordinator",
            feedback_reason=f"NeedFix: {substatus} recovery",
        )
        assert (ok, state) == (True, "recovered"), f"failed for {substatus}"
        assert _get_card(repo, task_id)["status"] == "pending"


def test_validation_only_replay_falls_back_to_authenticated_validation_failed_terminal_failure(
    tmp_path: Path,
) -> None:
    repo = _setup_repo(tmp_path)
    task_id = "C157_RETAINED_VALIDATION_FAILURE"
    request_id = "c" * 32
    claim_epoch = 2
    workspace = repo / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"
    candidate = workspace / "src" / "result.py"
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"retained candidate\n")
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    workspace_evidence = {
        "request_id": request_id,
        "repo": str(repo),
        "path": str(workspace),
    }
    predecessor = {
        "request_id": request_id,
        "task_id": task_id,
        "changed_path_hashes": {"src/result.py": digest},
        "workspace": workspace_evidence,
    }
    _insert_blocked_task(
        repo,
        task_id,
        reject_review_reason="rerun retained validation",
        extra_card={"claim_epoch": claim_epoch, "rework_predecessor": predecessor},
    )
    # mark_terminal_failure persists identity under evidence; it does not copy
    # request_id or task_id into the terminal event's top-level payload.
    failure = {
        "substatus": "validation_failed",
        "claim_epoch": claim_epoch,
        "evidence": {
            "request_id": request_id,
            "changed_path_hashes": {"src/result.py": digest},
            "request_identity": {
                "request_id": request_id,
                "task_id": task_id,
                "repo": str(repo),
                "claim_epoch": claim_epoch,
            },
            "workspace": workspace_evidence,
        },
    }
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "DELETE FROM task_events WHERE task_id=? AND event='terminal_review'",
            (task_id,),
        )
        conn.execute(
            "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) "
            "VALUES (?, 'terminal_failure', 'codex_worker_test', ?, ?)",
            (task_id, json.dumps(failure), "2026-08-06T00:00:01+00:00"),
        )
        conn.commit()
    finally:
        conn.close()

    before = candidate.read_bytes()
    assert task_store.recover_blocked_rework(
        repo,
        task_id,
        feedback_reason="rerun retained validation",
        validation_only_replay=True,
    ) == (True, "recovered")
    card = _get_card(repo, task_id)
    assert card["status"] == "pending"
    assert card["claim_epoch"] == claim_epoch + 1
    assert card["validation_only_replay_authorization"]["next_claim_epoch"] == claim_epoch + 1
    assert candidate.read_bytes() == before


@pytest.mark.parametrize(
    ("event_epoch", "identity_epoch", "predecessor_epoch", "identity_mutation"),
    [
        (8, 8, None, None),
        (7, 8, None, None),
        (7, 7, 8, None),
        (7, 7, None, "conflicting_nested_request_id"),
        (7, 7, None, "conflicting_nested_task_id"),
        (7, 7, None, "conflicting_top_level_request_id"),
        (7, 7, None, "conflicting_top_level_task_id"),
        (7, 7, None, "conflicting_evidence_request_id"),
        (7, 7, None, "conflicting_workspace_request_id"),
        (7, 7, None, "conflicting_workspace_task_id"),
        (7, 7, None, "missing_request_identity_claim_epoch"),
    ],
    ids=[
        "terminal-event-vs-card",
        "conflicting-event-identities",
        "optional-predecessor-mismatch",
        "conflicting-nested-request-id",
        "conflicting-nested-task-id",
        "conflicting-top-level-request-id",
        "conflicting-top-level-task-id",
        "conflicting-evidence-request-id",
        "conflicting-workspace-request-id",
        "conflicting-workspace-task-id",
        "missing-request-identity-claim-epoch",
    ],
)
def test_validation_only_replay_rejects_terminal_failure_claim_epoch_mismatch(
    tmp_path: Path,
    event_epoch: int,
    identity_epoch: int,
    predecessor_epoch: int | None,
    identity_mutation: str | None,
) -> None:
    repo = _setup_repo(tmp_path)
    task_id = "RETAINED_VALIDATION_FAILURE_EPOCH_MISMATCH"
    request_id = "d" * 32
    claim_epoch = 7
    workspace = repo / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"
    candidate = workspace / "src" / "result.py"
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"retained candidate\n")
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    workspace_evidence = {
        "request_id": request_id,
        "repo": str(repo),
        "path": str(workspace),
    }
    predecessor = {
        "request_id": request_id,
        "task_id": task_id,
        "changed_path_hashes": {"src/result.py": digest},
        "workspace": workspace_evidence,
    }
    if predecessor_epoch is not None:
        predecessor["claim_epoch"] = predecessor_epoch
    _insert_blocked_task(
        repo,
        task_id,
        reject_review_reason="rerun retained validation",
        extra_card={"claim_epoch": claim_epoch, "rework_predecessor": predecessor},
    )
    failure = {
        "task_id": task_id,
        "request_id": request_id,
        "substatus": "validation_failed",
        "claim_epoch": event_epoch,
        "evidence": {
            "request_id": request_id,
            "changed_path_hashes": {"src/result.py": digest},
            "request_identity": {
                "request_id": request_id,
                "task_id": task_id,
                "repo": str(repo),
                "claim_epoch": identity_epoch,
            },
            "workspace": workspace_evidence,
        },
    }
    request_identity = failure["evidence"]["request_identity"]
    if identity_mutation == "conflicting_nested_request_id":
        request_identity["request_id"] = "wrong-request"
    elif identity_mutation == "conflicting_nested_task_id":
        request_identity["task_id"] = "WRONG_TASK"
    elif identity_mutation == "conflicting_top_level_request_id":
        failure["request_id"] = "wrong-request"
    elif identity_mutation == "conflicting_top_level_task_id":
        failure["task_id"] = "WRONG_TASK"
    elif identity_mutation == "conflicting_evidence_request_id":
        failure["evidence"]["request_id"] = "wrong-request"
    elif identity_mutation == "conflicting_workspace_request_id":
        failure["evidence"]["workspace"]["request_id"] = "wrong-request"
    elif identity_mutation == "conflicting_workspace_task_id":
        failure["evidence"]["workspace"]["task_id"] = "WRONG_TASK"
    elif identity_mutation == "missing_request_identity_claim_epoch":
        request_identity.pop("claim_epoch")
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "DELETE FROM task_events WHERE task_id=? AND event='terminal_review'",
            (task_id,),
        )
        conn.execute(
            "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) "
            "VALUES (?, 'terminal_failure', 'codex_worker_test', ?, ?)",
            (task_id, json.dumps(failure), "2026-08-06T00:00:01+00:00"),
        )
        conn.commit()
    finally:
        conn.close()

    assert task_store.recover_blocked_rework(
        repo,
        task_id,
        feedback_reason="rerun retained validation",
        validation_only_replay=True,
    ) == (False, "validation_only_replay_terminal_review_mismatch")
    card = _get_card(repo, task_id)
    assert card["status"] == "blocked"
    assert "validation_only_replay_authorization" not in card


@pytest.mark.parametrize(
    ("hash_matches", "expected_state"),
    [
        (True, "validation_only_replay_predecessor_finalize_failed:{request_id}"),
        (False, "validation_only_replay_terminal_review_mismatch"),
    ],
    ids=["identity-matching-finalize-failed", "hash-mismatch-keeps-mismatch"],
)
def test_nf2597_replay_of_replay_finalize_failed_names_retry_finalization(
    nf1112_coord: Path,
    hash_matches: bool,
    expected_state: str,
) -> None:
    """NF-2026-02597: a replay that ended finalize_failed (an infra class) is not
    a replay predecessor, but the refusal names the remedy instead of reading
    like a hash/identity problem."""
    from aiworkhub import core

    repo = nf1112_coord
    task_id = "NF2597_REPLAY_FINALIZE_FAILED"
    request_id = "e" * 32
    claim_epoch = 7
    workspace = repo / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"
    candidate = workspace / "src" / "result.py"
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"retained candidate\n")
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    workspace_evidence = {
        "request_id": request_id,
        "repo": str(repo),
        "path": str(workspace),
    }
    predecessor = {
        "request_id": request_id,
        "task_id": task_id,
        "changed_path_hashes": {"src/result.py": digest},
        "workspace": workspace_evidence,
    }
    _insert_blocked_task(
        repo,
        task_id,
        reject_review_reason="rerun retained validation",
        extra_card={"claim_epoch": claim_epoch, "rework_predecessor": predecessor},
    )
    failure = {
        "task_id": task_id,
        "request_id": request_id,
        "substatus": "finalize_failed",
        "claim_epoch": claim_epoch,
        "evidence": {
            "request_id": request_id,
            "changed_path_hashes": {
                "src/result.py": digest if hash_matches else "0" * 64
            },
            "request_identity": {
                "request_id": request_id,
                "task_id": task_id,
                "repo": str(repo),
                "claim_epoch": claim_epoch,
            },
            "workspace": workspace_evidence,
        },
    }
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "DELETE FROM task_events WHERE task_id=? AND event='terminal_review'",
            (task_id,),
        )
        conn.execute(
            "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) "
            "VALUES (?, 'terminal_failure', 'codex_worker_test', ?, ?)",
            (task_id, json.dumps(failure), "2026-08-06T00:00:01+00:00"),
        )
        conn.commit()
    finally:
        conn.close()

    state = expected_state.format(request_id=request_id)
    result = core.recover_blocked_rework(
        task_id,
        feedback_reason="rerun retained validation",
        validation_only_replay=True,
    )

    assert result["ok"] is False, result
    assert result["stderr"] == f"recover_blocked_rework_failed:{state}"
    if hash_matches:
        assert result["next_action"] == {
            "tool": "aiworkhub_agent_retry_finalization",
            "request_id": request_id,
        }
    else:
        assert "next_action" not in result
    card = _get_card(repo, task_id)
    assert card["status"] == "blocked"
    assert "validation_only_replay_authorization" not in card


_NF780_TASK_ID = "NF780_RETAINED_REWORK_REROUTE_RECOVERY"
_NF780_PREDECESSOR_REQUEST = "a" * 32
_NF780_LATEST_REQUEST = "f" * 32
_NF780_HASHES = {"out/result.json": "c" * 64}


def _nf780_card(**overrides: object) -> dict:
    """Card shape copied from the live NF780 sequential recovery lineage.

    The sealed rejection and its retained predecessor sit at claim epoch 3, a
    LATER operational ``launch_failed`` of the latest launch request was
    recovered by the manager at epoch 5, and no ``terminal_failure`` projection
    is retained on the card.
    """
    instruction = "repair the rejected candidate through another provider"
    pinned_at = "2026-08-03T00:01:00+00:00"
    card = {
        "allowed_writes": ["out/result.json"],
        "claim_epoch": 5,
        "launch_request_id": _NF780_LATEST_REQUEST,
        "recovered_by": "codex",
        "recovered_from_blocked_at": "2026-08-03T00:02:00+00:00",
        "recovery_epoch": 5,
        "recovery_predecessor": {
            "task_id": _NF780_TASK_ID,
            "request_id": _NF780_PREDECESSOR_REQUEST,
            "terminal_claim_epoch": 3,
        },
        "rejection_disposition": {
            "schema_id": "aiworkhub.rejection_disposition.v1",
            "failure_category": "candidate_code",
            "request_id": _NF780_PREDECESSOR_REQUEST,
            "to": "pending",
            "pinned_at": pinned_at,
        },
        "review_feedback": {
            "schema_id": "aiworkhub.rework_feedback_delta.v1",
            "instruction": instruction,
            "reason_identity": {
                "bytes": len(instruction.encode("utf-8")),
                "sha256": hashlib.sha256(instruction.encode("utf-8")).hexdigest(),
                "truncated": False,
            },
            "predecessor_request_id": _NF780_PREDECESSOR_REQUEST,
            "predecessor_changed_paths": sorted(_NF780_HASHES),
            "residual_identities": [],
        },
        "rework_predecessor": {
            "schema_id": "aiworkhub.rework_predecessor.v1",
            "task_id": _NF780_TASK_ID,
            "request_id": _NF780_PREDECESSOR_REQUEST,
            "claim_epoch": 3,
            "pinned_at": pinned_at,
            "changed_path_hashes": dict(_NF780_HASHES),
        },
    }
    card.update(overrides)
    return card


def _nf780_launch_failed_event(
    *, task_id: str = _NF780_TASK_ID, request_id: str = _NF780_LATEST_REQUEST
) -> dict:
    """Exact live operational event: no substatus/claim_epoch/evidence fields."""
    return {
        "event": "launch_failed",
        "task_id": task_id,
        "payload": {
            "reason": "runner launch returned nonzero",
            "recorded_at": "2026-08-03T00:01:45+00:00",
            "request_id": request_id,
            "runner": "copilot_claude-opus-5",
            "transition": "in_progress->blocked",
            "worker_status": "blocked",
        },
    }


def _nf780_recovery_event(
    *,
    task_id: str = _NF780_TASK_ID,
    claim_epoch: int = 5,
    terminal_substatus: str = "launch_failed",
    predecessor_request_id: str = _NF780_PREDECESSOR_REQUEST,
    predecessor_epoch: int = 3,
) -> dict:
    """Exact live manager recovery event following the terminal episode."""
    return {
        "event": "blocked_rework_recovery",
        "task_id": task_id,
        "payload": {
            "claim_epoch": claim_epoch,
            "recorded_at": "2026-08-03T00:02:00+00:00",
            "prior_episode": {
                "terminal_substatus": terminal_substatus,
                "request_id": _NF780_LATEST_REQUEST,
            },
            "predecessor": {
                "request_id": predecessor_request_id,
                "terminal_claim_epoch": predecessor_epoch,
            },
        },
    }


def _nf780_events() -> list:
    # Match task_store.get_task_events: newest event first.
    return [_nf780_recovery_event(), _nf780_launch_failed_event()]


def _nf780_authorize(
    monkeypatch: pytest.MonkeyPatch, card: dict, events: list | None = None
) -> tuple:
    from aiworkhub import core

    monkeypatch.setattr(core, "_verified_manager_actor", lambda: "codex")
    monkeypatch.setattr(
        core,
        "_verified_retained_predecessor_receipt",
        lambda _card, *, task_id: (
            {
                "retained_candidate_preserved": True,
                "retained_predecessor_request_id": _NF780_PREDECESSOR_REQUEST,
                "retained_predecessor_sha256": "d" * 64,
                "retained_base_oid": "b" * 40,
                "retained_claim_epoch": 3,
                "retained_changed_path_count": len(_NF780_HASHES),
            },
            None,
        ),
    )
    resolved = _nf780_events() if events is None else events
    monkeypatch.setattr(
        core.task_store,
        "get_task_events",
        lambda _root, _task_id, limit=200: list(resolved),
    )
    return core._verified_manager_rejection_receipt(card, task_id=_NF780_TASK_ID)


def test_nf780_sequential_recovery_authorizes_retained_rework_reroute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    receipt, error = _nf780_authorize(monkeypatch, _nf780_card())

    assert error is None
    assert receipt is not None
    assert receipt["request_id"] == _NF780_PREDECESSOR_REQUEST
    assert receipt["claim_epoch"] == 3
    # Retained candidate delta identity is preserved across the reroute.
    assert receipt["retained_predecessor_sha256"] == "d" * 64
    rebind = receipt["recovery_rebind"]
    assert rebind["recovery_epoch"] == 5
    assert len(rebind["recovery_predecessor_sha256"]) == 64
    assert len(rebind["terminal_failure_sha256"]) == 64


@pytest.mark.parametrize(
    ("mutation", "expected_error"),
    [
        ("none", ""),
        ("recovery_missing", "reroute_manager_rejection_identity_mismatch"),
        ("event_request", "reroute_manager_rejection_identity_mismatch"),
        ("event_epoch", "reroute_manager_rejection_identity_mismatch"),
        ("event_predecessor", "reroute_manager_rejection_identity_mismatch"),
        ("event_actor", "reroute_manager_rejection_identity_mismatch"),
        ("transition_missing", "reroute_manager_rejection_identity_mismatch"),
        ("terminal_substatus_missing", "reroute_manager_rejection_identity_mismatch"),
        ("terminal_runner_missing", "reroute_manager_rejection_identity_mismatch"),
        ("terminal_created_at_missing", "reroute_manager_rejection_identity_mismatch"),
        ("recovery_runner_missing", "reroute_manager_rejection_identity_mismatch"),
        ("recovery_created_at_missing", "reroute_manager_rejection_identity_mismatch"),
        ("card_runner_changed", "reroute_manager_rejection_identity_mismatch"),
        ("malformed_later_terminal", "reroute_manager_rejection_identity_mismatch"),
        ("malformed_later_recovery", "reroute_manager_rejection_identity_mismatch"),
        ("malformed_interposed_terminal", "reroute_manager_rejection_identity_mismatch"),
        ("malformed_interposed_recovery", "reroute_manager_rejection_identity_mismatch"),
        ("substatus_malformed", "reroute_manager_rejection_identity_mismatch"),
        ("nondict_event", "reroute_manager_rejection_identity_mismatch"),
        ("empty_event_task_id", "reroute_manager_rejection_identity_mismatch"),
        ("empty_payload_task_id", "reroute_manager_rejection_identity_mismatch"),
        ("later_terminal_review", "reroute_manager_rejection_identity_mismatch"),
        ("evidence_request_missing", ""),
    ],
)
def test_nf824_recovered_rejection_uses_terminal_failure_without_live_request(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
    expected_error: str,
) -> None:
    """Recovery clears launch_request_id but retains the exact terminal event."""
    terminal = {
        "substatus": "worker_failed",
        "request_id": _NF780_LATEST_REQUEST,
        "claim_epoch": 4,
        "evidence": {"request_id": _NF780_LATEST_REQUEST},
        "runner": "deepseek_native-v4-pro",
        "recorded_at": "2026-08-03T00:01:45+00:00",
    }
    predecessor = {
        "request_id": _NF780_PREDECESSOR_REQUEST,
        "terminal_claim_epoch": 3,
        "terminal_substatus": "review_ready",
        "terminal_runner": "deepseek_native-v4-pro",
        "terminal_recorded_at": "2026-08-03T00:01:00+00:00",
        "changed_path_hashes": dict(_NF780_HASHES),
    }
    card = _nf780_card(
        runner="deepseek_native-v4-pro",
        terminal_failure=terminal,
        recovery_predecessor=predecessor,
    )
    card.pop("launch_request_id")
    recovery = {
        "event": "blocked_rework_recovery",
        "runner": "codex",
        "created_at": "2026-08-03T00:02:00+00:00",
        "payload": {
            "transition": "blocked->pending",
            "terminal_substatus": "review_ready",
            "claim_epoch": 5,
            "recorded_at": "2026-08-03T00:02:00+00:00",
            "actor": "codex",
            "prior_episode": {"terminal_substatus": "worker_failed"},
            "predecessor": predecessor,
        },
    }
    terminal_event = {
        "event": "terminal_failure",
        "runner": "deepseek_native-v4-pro",
        "created_at": "2026-08-03T00:01:45+00:00",
        "payload": copy.deepcopy(terminal),
    }
    # Real histories retain earlier launch failures and accepted review
    # terminals; neither may invalidate this newer, exact recovery pair.
    events = [
        recovery,
        terminal_event,
        {"event": "terminal_review", "payload": {"request_id": "b" * 32}},
        {"event": "launch_failed", "payload": {"request_id": "b" * 32}},
    ]
    if mutation == "recovery_missing":
        events.pop(0)
    elif mutation == "event_request":
        terminal_event["payload"]["request_id"] = "e" * 32
    elif mutation == "event_epoch":
        terminal_event["payload"]["claim_epoch"] = 3
    elif mutation == "event_predecessor":
        recovery["payload"]["predecessor"] = {
            **predecessor,
            "request_id": "e" * 32,
        }
    elif mutation == "event_actor":
        recovery["payload"]["actor"] = "not-codex"
    elif mutation == "transition_missing":
        recovery["payload"].pop("transition")
    elif mutation == "terminal_substatus_missing":
        recovery["payload"].pop("terminal_substatus")
    elif mutation == "terminal_runner_missing":
        terminal_event.pop("runner")
    elif mutation == "terminal_created_at_missing":
        terminal_event.pop("created_at")
    elif mutation == "recovery_runner_missing":
        recovery.pop("runner")
    elif mutation == "recovery_created_at_missing":
        recovery.pop("created_at")
    elif mutation == "card_runner_changed":
        card["runner"] = "copilot_claude-opus-5"
    elif mutation == "evidence_request_missing":
        terminal["evidence"].pop("request_id")
        terminal_event["payload"]["evidence"].pop("request_id", None)
    elif mutation == "substatus_malformed":
        terminal["substatus"] = []
    elif mutation == "empty_event_task_id":
        terminal_event["task_id"] = ""
    elif mutation == "empty_payload_task_id":
        terminal_event["payload"]["task_id"] = ""
    for event in events:
        event["payload"] = json.dumps(event["payload"])
    if mutation == "malformed_later_terminal":
        events.insert(0, {"event": "terminal_failure", "payload": "{broken"})
    elif mutation == "malformed_later_recovery":
        events.insert(0, {"event": "blocked_rework_recovery", "payload": "{broken"})
    elif mutation == "malformed_interposed_terminal":
        events.insert(1, {"event": "terminal_failure", "payload": "{broken"})
    elif mutation == "malformed_interposed_recovery":
        events.insert(1, {"event": "blocked_rework_recovery", "payload": "{broken"})
    elif mutation == "nondict_event":
        events.insert(1, "malformed_event_row")
    elif mutation == "later_terminal_review":
        events.insert(0, {"event": "terminal_review", "payload": "{}"})

    receipt, error = _nf780_authorize(monkeypatch, card, events)

    if expected_error:
        assert receipt is None
        assert error == expected_error
        return
    assert error is None
    assert receipt is not None
    assert receipt["recovery_rebind"]["recovery_epoch"] == 5


def test_nf780_json_encoded_event_payloads_are_authenticated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = []
    for event in _nf780_events():
        encoded = dict(event)
        encoded["payload"] = json.dumps(event["payload"])
        events.append(encoded)

    receipt, error = _nf780_authorize(monkeypatch, _nf780_card(), events)

    assert error is None
    assert receipt is not None


@pytest.mark.parametrize(
    "events",
    [
        pytest.param([], id="no_events"),
        pytest.param([_nf780_launch_failed_event()], id="recovery_missing"),
        pytest.param([_nf780_recovery_event()], id="terminal_missing"),
        pytest.param(
            [_nf780_launch_failed_event(), _nf780_recovery_event()],
            id="non_sequential_order",
        ),
        pytest.param(
            [_nf780_launch_failed_event()] + _nf780_events(),
            id="terminal_after_latest_recovery",
        ),
        pytest.param(
            [
                _nf780_recovery_event(task_id="other-task"),
                _nf780_launch_failed_event(task_id="other-task"),
            ],
            id="cross_task",
        ),
        pytest.param(
            [
                _nf780_recovery_event(),
                _nf780_launch_failed_event(request_id="a" * 32),
            ],
            id="cross_request",
        ),
        pytest.param(
            [
                _nf780_recovery_event(predecessor_request_id="c" * 32),
                _nf780_launch_failed_event(),
            ],
            id="tampered_predecessor_request",
        ),
        pytest.param(
            [
                _nf780_recovery_event(predecessor_epoch=4),
                _nf780_launch_failed_event(),
            ],
            id="tampered_predecessor_epoch",
        ),
        pytest.param(
            [_nf780_recovery_event(claim_epoch=6), _nf780_launch_failed_event()],
            id="stale_recovery_epoch",
        ),
        pytest.param(
            [
                _nf780_recovery_event(terminal_substatus="worker_failed"),
                _nf780_launch_failed_event(),
            ],
            id="terminal_substatus_mismatch",
        ),
    ],
)
def test_nf780_recovery_authorization_fails_closed(
    monkeypatch: pytest.MonkeyPatch, events: list
) -> None:
    receipt, error = _nf780_authorize(monkeypatch, _nf780_card(), events)

    assert receipt is None
    assert error == "reroute_manager_rejection_identity_mismatch"


def test_nf780_direct_recovery_rebind_authorizes_reroute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _nf780_card(
        claim_epoch=4,
        recovery_epoch=4,
        recovery_predecessor={
            "task_id": _NF780_TASK_ID,
            "request_id": _NF780_PREDECESSOR_REQUEST,
            "terminal_claim_epoch": 3,
            "changed_path_hashes": dict(_NF780_HASHES),
        },
        terminal_failure={
            "task_id": _NF780_TASK_ID,
            "request_id": _NF780_LATEST_REQUEST,
            "claim_epoch": 3,
            "substatus": "worker_failed",
            "evidence": {"request_id": _NF780_LATEST_REQUEST},
        },
    )

    receipt, error = _nf780_authorize(monkeypatch, card)

    assert error is None
    assert receipt is not None
    assert receipt["recovery_rebind"]["recovery_epoch"] == 4


def test_nf780_exact_epoch_rejection_without_recovery_authorizes_reroute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _nf780_card(claim_epoch=3)
    for key in (
        "recovery_epoch",
        "recovery_predecessor",
        "terminal_failure",
        "recovered_by",
        "recovered_from_blocked_at",
    ):
        card.pop(key, None)

    receipt, error = _nf780_authorize(monkeypatch, card)

    assert error is None
    assert receipt is not None
    assert "recovery_rebind" not in receipt


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"recovery_epoch": 4}, id="stale_recovery_epoch"),
        pytest.param(
            {
                "recovery_predecessor": {
                    "task_id": "OTHER_TASK",
                    "request_id": _NF780_LATEST_REQUEST,
                    "terminal_claim_epoch": 4,
                    "changed_path_hashes": dict(_NF780_HASHES),
                }
            },
            id="cross_task_recovery",
        ),
        pytest.param(
            {
                "recovery_predecessor": {
                    "task_id": _NF780_TASK_ID,
                    "request_id": "e" * 32,
                    "terminal_claim_epoch": 4,
                    "changed_path_hashes": dict(_NF780_HASHES),
                }
            },
            id="cross_request_recovery",
        ),
        pytest.param(
            {
                "terminal_failure": {
                    "task_id": _NF780_TASK_ID,
                    "request_id": _NF780_LATEST_REQUEST,
                    "claim_epoch": 2,
                    "substatus": "worker_failed",
                    "evidence": {"request_id": _NF780_LATEST_REQUEST},
                }
            },
            id="non_sequential_terminal_epoch",
        ),
        pytest.param(
            {
                "recovery_predecessor": {
                    "task_id": _NF780_TASK_ID,
                    "request_id": _NF780_LATEST_REQUEST,
                    "terminal_claim_epoch": 4,
                    "changed_path_hashes": {"out/result.json": "9" * 64},
                }
            },
            id="changed_path_hash_tamper",
        ),
        pytest.param({"recovered_by": "mallory"}, id="non_manager_recovered_by"),
        pytest.param({"recovered_from_blocked_at": ""}, id="missing_recovery_timestamp"),
        pytest.param(
            {
                "terminal_failure": {
                    "task_id": _NF780_TASK_ID,
                    "request_id": _NF780_LATEST_REQUEST,
                    "claim_epoch": 4,
                    "substatus": "worker_failed",
                }
            },
            id="missing_terminal_evidence",
        ),
        pytest.param(
            {
                "terminal_failure": {
                    "task_id": _NF780_TASK_ID,
                    "request_id": _NF780_LATEST_REQUEST,
                    "claim_epoch": 4,
                    "substatus": "worker_failed",
                    "evidence": {"request_id": "e" * 32},
                }
            },
            id="terminal_evidence_request_mismatch",
        ),
        pytest.param(
            {
                "terminal_failure": {
                    "task_id": _NF780_TASK_ID,
                    "request_id": _NF780_LATEST_REQUEST,
                    "claim_epoch": 4,
                    "substatus": "validation_failed",
                    "evidence": {"request_id": _NF780_LATEST_REQUEST},
                }
            },
            id="non_operational_terminal_substatus",
        ),
        pytest.param({"launch_request_id": "not-a-request-id"}, id="invalid_launch_request"),
    ],
)
def test_nf780_invalid_recovery_lineage_fails_closed(
    monkeypatch: pytest.MonkeyPatch, overrides: dict,
) -> None:
    receipt, error = _nf780_authorize(monkeypatch, _nf780_card(**overrides))

    assert receipt is None
    assert error == "reroute_manager_rejection_identity_mismatch"


def test_nf780_advanced_claim_epoch_without_recovery_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _nf780_card()
    card.pop("recovery_predecessor")
    card.pop("recovery_epoch")

    receipt, error = _nf780_authorize(monkeypatch, card)

    assert receipt is None
    assert error == "reroute_manager_rejection_identity_mismatch"


def test_timed_out_sealed_delta_supersedes_earlier_predecessor(
    tmp_path: Path,
) -> None:
    """NF-2026-00515: a later timed_out episode's sealed seven-path delta
    replaces the earlier three-path predecessor instead of failing with
    ``no_retained_predecessor_evidence``."""
    repo = _setup_repo(tmp_path)
    task_id = "NF2026_00515_TIMED_OUT_SUPERSEDES"
    runner = "codex_worker_test"
    topic = "aiworkhub_blocked_rework_recovery"
    now = "2026-08-06T00:00:00+00:00"

    early_paths = [
        "src/aiworkhub/a.py",
        "src/aiworkhub/b.py",
        "src/aiworkhub/c.py",
    ]
    late_paths = early_paths + [
        "src/aiworkhub/d.py",
        "src/aiworkhub/e.py",
        "src/aiworkhub/f.py",
        "src/aiworkhub/g.py",
    ]
    early_request_id = "e" * 32
    late_request_id = "f" * 32

    # The committed baseline is identical across episodes; only the worktree
    # candidate bytes differ between the two timed_out runs.
    baselines: dict[str, str] = {}
    for path in late_paths:
        baseline = repo / path
        baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.write_bytes(f"baseline {path}\n".encode())
        baselines[path] = (
            "file:664:" + hashlib.sha256(baseline.read_bytes()).hexdigest()
        )

    def seal(paths: list[str], request_id: str, claim_epoch: int) -> tuple[dict, dict]:
        workspace = (
            repo / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"
        )
        hashes: dict[str, str] = {}
        authority_sources: list[dict] = []
        for path in paths:
            candidate = workspace / path
            candidate.parent.mkdir(parents=True, exist_ok=True)
            candidate.write_bytes(f"{request_id} candidate {path}\n".encode())
            digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
            hashes[path] = digest
            authority_sources.append(
                {"path": path, "state": "modified", "bytes_sha256": digest}
            )
        authority = {
            "schema_id": "aiworkhub.python_candidate_authority.v1",
            "sources": authority_sources,
        }
        parent_baseline = {path: baselines[path] for path in paths}
        evidence = {
            "changed_paths": list(paths),
            "changed_path_hashes": dict(hashes),
            "request_identity": {
                "request_id": request_id,
                "task_id": task_id,
                "runner": runner,
                "topic": topic,
                "repo": str(repo),
                "claim_epoch": claim_epoch,
                "allowed_writes": list(paths),
                "parent_baseline": dict(parent_baseline),
                "base_oid": "b" * 40,
            },
            "workspace": {
                "request_id": request_id,
                "repo": str(repo),
                "path": str(workspace),
                "allowed_writes": list(paths),
                "parent_baseline": dict(parent_baseline),
                "base_oid": "b" * 40,
                "python_candidate_authority": authority,
            },
            "python_candidate_authority": authority,
        }
        return evidence, hashes

    early_evidence, early_hashes = seal(early_paths, early_request_id, 1)
    late_evidence, late_hashes = seal(late_paths, late_request_id, 2)

    # The earlier episode's delta was already pinned as the rework predecessor.
    early_predecessor = {
        "schema_id": "aiworkhub.rework_predecessor.v1",
        "request_id": early_request_id,
        "task_id": task_id,
        "repo": str(repo),
        "claim_epoch": 1,
        "allowed_writes": list(early_paths),
        "changed_paths": list(early_paths),
        "changed_path_hashes": dict(early_hashes),
    }

    late_terminal = {
        "substatus": "timed_out",
        "claim_epoch": 2,
        "request_id": late_request_id,
        "evidence": late_evidence,
    }
    card = {
        "task_id": task_id,
        "runner": runner,
        "topic": topic,
        "allowed_writes": list(late_paths),
        "required_outputs": [],
        "claim_epoch": 2,
        "launch_request_id": late_request_id,
        "status": "blocked",
        "worker_status": "timed_out",
        "terminal_substatus": "timed_out",
        "terminal_failure": late_terminal,
        "rework_predecessor": early_predecessor,
        "blocker_reason": "timed_out: worker timed out",
        "blocked_at": now,
        "blocked_by": runner,
    }

    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, "
            "priority, objective, card_json, created_at, updated_at, claimed_by, "
            "claimed_at, started_at, completed_at) "
            "VALUES (?, ?, ?, 'blocked', ?, '', '', ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                runner,
                topic,
                "timed_out",
                json.dumps(card),
                now,
                now,
                "",
                "",
                "",
                now,
            ),
        )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'terminal_failure', ?, ?, ?)",
            (
                task_id,
                runner,
                json.dumps(
                    {
                        "substatus": "timed_out",
                        "claim_epoch": 1,
                        "request_id": early_request_id,
                        "evidence": early_evidence,
                    }
                ),
                "2026-08-06T00:00:01+00:00",
            ),
        )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'terminal_failure', ?, ?, ?)",
            (
                task_id,
                runner,
                json.dumps(late_terminal),
                "2026-08-06T00:00:02+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    late_workspace = (
        repo / ".aiworkhub" / "runtime" / "worktrees" / late_request_id / "worktree"
    )
    before_bytes = {
        path: (late_workspace / path).read_bytes() for path in late_paths
    }

    assert task_store.recover_blocked_rework(
        repo,
        task_id,
        actor="coordinator",
        feedback_reason="NeedFix: retry timed out rework",
    ) == (True, "recovered")

    recovered = _get_card(repo, task_id)
    assert recovered["status"] == "pending"
    pred = recovered["rework_predecessor"]
    assert pred["request_id"] == late_request_id
    assert pred["claim_epoch"] == 2
    # The second sealed seven-path delta is inherited byte-identically, not the
    # stale three-path predecessor.
    assert pred["changed_path_hashes"] == late_hashes
    assert pred["changed_path_hashes"] != early_hashes
    assert len(pred["changed_path_hashes"]) == 7
    # No clean-root fallback; the sealed worktree bytes are untouched.
    assert "clean_root_recovery_authorization" not in recovered
    assert "recovery_mode" not in recovered
    for path, original in before_bytes.items():
        assert (late_workspace / path).read_bytes() == original


def test_cancelled_no_candidate_failure_keeps_sealed_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NF-2026-01516: a cancelled episode with no candidate evidence (a
    cancel before any output) never supersedes a sealed seven-path
    predecessor delta retained from an earlier, successfully recovered
    episode."""
    repo, task_id, sealed, descriptor = _nf919_timed_out_gc_fixture(
        tmp_path, monkeypatch,
    )

    assert task_store.recover_blocked_rework(
        repo,
        task_id,
        actor="coordinator",
        feedback_reason=_NF919_FEEDBACK,
    ) == (True, "recovered")

    sealed_card = _get_card(repo, task_id)

    cancelled_request_id = "7" * 32
    cancelled_terminal = {
        "substatus": "cancelled",
        "claim_epoch": 7,
        "request_id": cancelled_request_id,
        "evidence": {
            "adapter_id": "claude_cli",
            "error": "worker_cancelled:no_output",
            "request_id": cancelled_request_id,
            "changed_paths": None,
            "required_outputs": [
                {
                    "path": _NF919_PATHS[0],
                    "missing": True,
                    "bytes": None,
                    "sha256": "",
                    "reason": "worker_terminal_before_output_validation",
                }
            ],
        },
    }
    card = dict(sealed_card)
    card["status"] = "blocked"
    card["worker_status"] = "cancelled"
    card["terminal_substatus"] = "cancelled"
    card["terminal_failure"] = cancelled_terminal
    card["launch_request_id"] = cancelled_request_id
    card["blocker_reason"] = "cancelled: worker cancelled with no candidate"

    runner = "codex_worker_test"
    now = "2026-09-20T00:05:00+00:00"
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE tasks SET card_json = ?, status = 'blocked', "
            "worker_status = 'cancelled', updated_at = ? WHERE task_id = ?",
            (json.dumps(card), now, task_id),
        )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'terminal_failure', ?, ?, ?)",
            (task_id, runner, json.dumps(cancelled_terminal), now),
        )
        conn.commit()
    finally:
        conn.close()

    assert task_store.recover_blocked_rework(
        repo,
        task_id,
        actor="coordinator",
        feedback_reason="NeedFix: retry after cancelled no-candidate run",
    ) == (True, "recovered")

    recovered = _get_card(repo, task_id)
    pred = recovered["rework_predecessor"]
    # The cancelled no-candidate failure never supersedes the sealed
    # seven-path predecessor delta: same request, same claim epoch.
    assert pred["request_id"] == descriptor["request_id"]
    assert pred["claim_epoch"] == 6
    assert pred["rework_delta"] == descriptor
    assert pred["delta_artifact"] == {
        "path": descriptor["artifact_path"],
        "digest": descriptor["artifact_sha256"],
    }
    assert len(pred["changed_path_hashes"]) == 7
    # No clean-root fallback was taken for this retained, sealed predecessor.
    assert "clean_root_recovery_authorization" not in recovered

    # NF-2026-00515 unchanged: a later failure that DOES carry candidate
    # evidence still supersedes an earlier-epoch predecessor.
    assert task_store._terminal_failure_supersedes_predecessor(
        {"claim_epoch": 7, "evidence": {"changed_paths": [_NF919_PATHS[0]]}},
        {"claim_epoch": 6},
    )


def test_later_timed_out_delta_supersedes_predecessor_that_has_workspace(
    tmp_path: Path,
) -> None:
    """NF-2026-00930: a reviewer workspace must not hide a later sealed timeout."""
    repo = _setup_repo(tmp_path)
    task_id = "NF2026_00930_WORKSPACE_SUPERSEDES"
    runner = "codex_worker_test"
    topic = "aiworkhub_blocked_rework_recovery"
    now = "2026-08-06T00:00:00+00:00"
    path = "src/aiworkhub/a.py"
    early_request_id = "a" * 32
    late_request_id = "b" * 32
    baseline = repo / path
    baseline.parent.mkdir(parents=True, exist_ok=True)
    baseline.write_bytes(b"baseline\n")

    def seal(request_id: str, claim_epoch: int, body: bytes) -> tuple[dict, str]:
        workspace = repo / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"
        candidate = workspace / path
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_bytes(body)
        digest = hashlib.sha256(body).hexdigest()
        authority = {
            "schema_id": "aiworkhub.python_candidate_authority.v1",
            "sources": [{"path": path, "state": "modified", "bytes_sha256": digest}],
        }
        parent_baseline = {
            path: "file:664:" + hashlib.sha256(b"baseline\n").hexdigest()
        }
        evidence = {
            "changed_paths": [path],
            "changed_path_hashes": {path: digest},
            "request_identity": {
                "request_id": request_id,
                "task_id": task_id,
                "runner": runner,
                "topic": topic,
                "repo": str(repo),
                "claim_epoch": claim_epoch,
                "allowed_writes": [path],
                "parent_baseline": dict(parent_baseline),
                "base_oid": "b" * 40,
            },
            "workspace": {
                "request_id": request_id,
                "repo": str(repo),
                "path": str(workspace),
                "allowed_writes": [path],
                "parent_baseline": dict(parent_baseline),
                "base_oid": "b" * 40,
                "python_candidate_authority": authority,
            },
            "python_candidate_authority": authority,
        }
        return evidence, digest

    early_evidence, early_hash = seal(early_request_id, 1, b"early\n")
    late_evidence, late_hash = seal(late_request_id, 2, b"late\n")
    early_predecessor = {
        "schema_id": "aiworkhub.rework_predecessor.v1",
        "request_id": early_request_id,
        "task_id": task_id,
        "repo": str(repo),
        "claim_epoch": 1,
        "allowed_writes": [path],
        "changed_paths": [path],
        "changed_path_hashes": {path: early_hash},
        "workspace": early_evidence["workspace"],
    }
    late_terminal = {
        "substatus": "timed_out",
        "claim_epoch": 2,
        "request_id": late_request_id,
        "evidence": late_evidence,
    }
    card = {
        "task_id": task_id,
        "runner": runner,
        "topic": topic,
        "allowed_writes": [path],
        "required_outputs": [],
        "claim_epoch": 2,
        "launch_request_id": late_request_id,
        "status": "blocked",
        "worker_status": "timed_out",
        "terminal_substatus": "timed_out",
        "terminal_failure": late_terminal,
        "rework_predecessor": early_predecessor,
        "blocker_reason": "timed_out: worker timed out",
        "blocked_at": now,
        "blocked_by": runner,
    }
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, "
            "priority, objective, card_json, created_at, updated_at, claimed_by, "
            "claimed_at, started_at, completed_at) "
            "VALUES (?, ?, ?, 'blocked', 'timed_out', '', '', ?, ?, ?, '', '', '', ?)",
            (task_id, runner, topic, json.dumps(card), now, now, now),
        )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'terminal_review', ?, ?, ?)",
            (
                task_id,
                runner,
                json.dumps({
                    "substatus": "review_ready",
                    "claim_epoch": 1,
                    "request_id": early_request_id,
                    "evidence": early_evidence,
                }),
                "2026-08-06T00:00:01+00:00",
            ),
        )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'terminal_failure', ?, ?, ?)",
            (
                task_id,
                runner,
                json.dumps(late_terminal),
                "2026-08-06T00:00:02+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    assert task_store.recover_blocked_rework(
        repo,
        task_id,
        actor="coordinator",
        feedback_reason="NeedFix: keep the later timeout",
    ) == (True, "recovered")
    pred = _get_card(repo, task_id)["rework_predecessor"]
    assert pred["request_id"] == late_request_id
    assert pred["claim_epoch"] == 2
    assert pred["changed_path_hashes"] == {path: late_hash}

_NF919_PATHS = tuple(
    f"src/aiworkhub/nf919_{name}.py" for name in ("a", "b", "c", "d", "e", "f", "g")
)
_NF919_FEEDBACK = "NeedFix: finish NF919 from its sealed epoch-6 candidate"


def _seal_nf919_delta(
    repo: Path, task_id: str, request_id: str, entries: dict[str, bytes], artifact_dir: Path,
    claim_epoch: int = 6,
) -> dict[str, str]:
    """Write the byte-identical packet ``seal_rework_delta_artifact`` seals for
    this epoch-6 (or ``claim_epoch``) candidate, minus its 0700/0600 mode
    hardening, which is not under test and which chmod-denying validation
    sandboxes refuse."""
    payload = {
        "schema_id": worker_workspace.REWORK_DELTA_ARTIFACT_SCHEMA_ID,
        "authority_repo": str(repo.resolve(strict=False)),
        "task_id": task_id,
        "request_id": request_id,
        "claim_epoch": claim_epoch,
        "files": [
            {
                "path": path,
                "sha256": hashlib.sha256(data).hexdigest(),
                "content_base64": base64.b64encode(data).decode("ascii"),
            }
            for path, data in sorted(entries.items())
        ],
    }
    packet = {
        **payload,
        "canonical_digest": worker_workspace._rework_delta_canonical_digest(payload),
    }
    encoded = json.dumps(packet, indent=2, ensure_ascii=True).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    artifact_path = artifact_dir.resolve(strict=False) / f"{digest}.json"
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_bytes(encoded)
    return {"path": str(artifact_path), "digest": digest}


def _nf919_timed_out_gc_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, retain_worktree: bool = False,
) -> tuple[Path, str, dict[str, bytes], dict[str, object]]:
    """NF-2026-00594: NF919 timed out at claim epoch 6 after sealing its
    seven-path candidate over an epoch-5 predecessor, then retention collected
    the whole request directory; only the sealed delta still holds the bytes."""
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    repo = _setup_repo(tmp_path).resolve()
    task_id = "needfix-NF-2026-00919"
    runner = "codex_worker_test"
    topic = "aiworkhub_blocked_rework_recovery"
    request_id = "6" * 32
    request_root = repo / ".aiworkhub" / "runtime" / "worktrees" / request_id
    worktree = request_root / "worktree"
    parent_baseline: dict[str, str | None] = {}
    sealed: dict[str, bytes] = {}
    for path in _NF919_PATHS:
        if path.endswith("_g.py"):
            parent_baseline[path] = None  # the candidate adds this file
        else:
            baseline = repo / path
            baseline.parent.mkdir(parents=True, exist_ok=True)
            baseline.write_bytes(f"canonical {path}\n".encode())
            parent_baseline[path] = (
                "file:664:" + hashlib.sha256(baseline.read_bytes()).hexdigest()
            )
        sealed[path] = f"epoch 6 timed-out candidate {path}\n".encode()
        (worktree / path).parent.mkdir(parents=True, exist_ok=True)
        (worktree / path).write_bytes(sealed[path])
    hashes = {path: hashlib.sha256(data).hexdigest() for path, data in sealed.items()}
    authority = {
        "schema_id": "aiworkhub.python_candidate_authority.v1",
        "sources": [
            {
                "path": path,
                "state": "added" if parent_baseline[path] is None else "modified",
                "bytes_sha256": hashes[path],
            }
            for path in sorted(hashes)
        ],
    }
    workspace = worker_workspace.WorkerWorkspace(
        request_id=request_id,
        repo=repo,
        path=worktree,
        home=request_root / "home",
        allowed_writes=_NF919_PATHS,
        parent_baseline=dict(parent_baseline),
        workspace_baseline=dict(parent_baseline),
        base_oid="b" * 40,
    ).as_metadata()
    workspace["python_candidate_authority"] = dict(authority)
    artifact = _seal_nf919_delta(
        repo,
        task_id,
        request_id,
        sealed,
        worker_workspace.configured_runtime_root(repo) / "rework_deltas",
    )
    descriptor: dict[str, object] = {
        "schema_id": "aiworkhub.rework_delta_descriptor.v1",
        "sealed": True,
        "authority_repo": str(repo),
        "task_id": task_id,
        "request_id": request_id,
        "claim_epoch": 6,
        "artifact_path": artifact["path"],
        "artifact_sha256": artifact["digest"],
    }
    evidence = {
        "request_id": request_id,
        "adapter_id": "codex_cli",
        "failure_class": "timeout",
        "error": "timed_out: worker exceeded its hard deadline",
        "claim_state": "claimed",
        "changed_paths": list(_NF919_PATHS),
        "changed_path_hashes": hashes,
        "python_candidate_authority": authority,
        "workspace": workspace,
        "request_identity": {
            "request_id": request_id,
            "task_id": task_id,
            "runner": runner,
            "topic": topic,
            "repo": str(repo),
            "claim_epoch": 6,
            "allowed_writes": list(_NF919_PATHS),
            "base_oid": "b" * 40,
            "parent_baseline": dict(parent_baseline),
        },
        "rework_delta": descriptor,
    }
    stale_request_id = "5" * 32
    stale_hashes = {
        path: hashlib.sha256(f"epoch 5 {path}\n".encode()).hexdigest()
        for path in _NF919_PATHS[:3]
    }
    card = {
        "task_id": task_id,
        "runner": runner,
        "topic": topic,
        "allowed_writes": list(_NF919_PATHS),
        "required_outputs": [],
        "claim_epoch": 6,
        "launch_request_id": request_id,
        "rework_predecessor": {
            "schema_id": "aiworkhub.rework_predecessor.v1",
            "request_id": stale_request_id,
            "task_id": task_id,
            "repo": str(repo),
            "claim_epoch": 5,
            "allowed_writes": list(_NF919_PATHS),
            "changed_paths": sorted(stale_hashes),
            "changed_path_hashes": stale_hashes,
        },
    }
    now = "2026-09-20T00:00:00+00:00"
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, claimed_by, claimed_at, "
            "started_at) VALUES (?, ?, ?, 'processing', 'in_progress', '', '', ?, ?, ?, ?, ?, ?)",
            (task_id, runner, topic, json.dumps(card), now, now, runner, now, now),
        )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'terminal_failure', ?, ?, ?)",
            (
                task_id,
                runner,
                json.dumps(
                    {"substatus": "timed_out", "claim_epoch": 5, "request_id": stale_request_id}
                ),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    assert task_store.mark_terminal_failure(
        repo,
        task_id,
        runner=runner,
        substatus="timed_out",
        evidence=evidence,
        request_id=request_id,
        claim_epoch=6,
    ) == (True, "blocked")
    if not retain_worktree:
        shutil.rmtree(request_root)  # retention collected both worktree and home
    return repo, task_id, sealed, descriptor


def _nf919_state(repo: Path, task_id: str) -> tuple[object, ...]:
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT status, worker_status, claimed_by, card_json FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        events = conn.execute(
            "SELECT event, payload_json FROM task_events WHERE task_id=? ORDER BY rowid",
            (task_id,),
        ).fetchall()
    finally:
        conn.close()
    return tuple(row), tuple(events)


def _rewrite_nf919_delta(
    repo: Path, task_id: str, descriptor: dict[str, object] | None,
) -> None:
    """Replace the delta claim identically on the card and its exact event."""
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        card = json.loads(
            conn.execute(
                "SELECT card_json FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()[0]
        )
        failure = card["terminal_failure"]
        if descriptor is None:
            failure["evidence"].pop("rework_delta")
        else:
            failure["evidence"]["rework_delta"] = descriptor
        conn.execute(
            "UPDATE tasks SET card_json=? WHERE task_id=?", (json.dumps(card), task_id)
        )
        conn.execute(
            "UPDATE task_events SET payload_json=? WHERE rowid=(SELECT MAX(rowid) "
            "FROM task_events WHERE task_id=? AND event='terminal_failure')",
            (json.dumps(failure), task_id),
        )
        conn.commit()
    finally:
        conn.close()


def test_nf594_timed_out_gc_recovers_from_authenticated_sealed_delta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, task_id, sealed, descriptor = _nf919_timed_out_gc_fixture(tmp_path, monkeypatch)
    blocked = _get_card(repo, task_id)
    hashes = {path: hashlib.sha256(data).hexdigest() for path, data in sealed.items()}

    assert task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator", feedback_reason=_NF919_FEEDBACK,
    ) == (True, "recovered")

    recovered = _get_card(repo, task_id)
    assert recovered["status"] == "pending"
    assert recovered["claim_epoch"] == 7
    assert recovered["allowed_writes"] == list(_NF919_PATHS)
    # The sealed epoch-6 candidate supersedes the stale epoch-5 predecessor
    # with its exact task/request/claim/scope/baseline/hash identity.
    predecessor = recovered["rework_predecessor"]
    assert predecessor["request_id"] == descriptor["request_id"]
    assert predecessor["task_id"] == task_id
    assert predecessor["claim_epoch"] == 6
    assert predecessor["allowed_writes"] == list(_NF919_PATHS)
    assert predecessor["changed_path_hashes"] == hashes
    assert predecessor["workspace"] == blocked["terminal_failure"]["evidence"]["workspace"]
    assert predecessor["rework_delta"] == descriptor
    assert predecessor["delta_artifact"] == {
        "path": descriptor["artifact_path"],
        "digest": descriptor["artifact_sha256"],
    }
    assert recovered["recovery_predecessor"]["changed_path_hashes"] == hashes
    assert "clean_root_recovery_authorization" not in recovered
    assert "recovery_mode" not in recovered
    assert task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator", feedback_reason=_NF919_FEEDBACK,
    ) == (True, "already_recovered")

    # The successor inherits the exact sealed bytes through the existing delta
    # materializer: nothing is regenerated and the collected worktree stays gone.
    successor = tmp_path / "successor"
    successor.mkdir()
    # A plain successor dir is not an isolated worktree; pin its base to the
    # predecessor's so no base-drift rebase runs and only the delta is tested.
    # Patched where the rebase reads it: promotion_merge binds the name at its
    # import, so patching worker_workspace only held when this test happened to
    # be the first to import promotion_merge (order-dependent under xdist).
    predecessor_base = recovered["rework_predecessor"]["workspace"]["base_oid"]
    monkeypatch.setattr(
        promotion_merge, "_isolated_worktree_base_oid", lambda *_a, **_k: predecessor_base,
    )
    seeded, _source = worker_workspace._materialize_rework_predecessor(
        repo, successor, recovered, tuple(recovered["allowed_writes"])
    )
    assert seeded == sorted(_NF919_PATHS)
    for path, data in sealed.items():
        assert (successor / path).read_bytes() == data
    assert not (
        repo / ".aiworkhub" / "runtime" / "worktrees" / str(descriptor["request_id"])
    ).exists()


@pytest.mark.parametrize(
    ("tamper", "reason"),
    [
        ("artifact_bytes", "retained_terminal_candidate_delta_unverified"),
        ("artifact_missing", "retained_terminal_candidate_delta_unverified"),
        ("artifact_symlink", "retained_terminal_candidate_delta_unverified"),
        ("delta_dir_symlink", "retained_terminal_candidate_delta_unverified"),
        ("descriptor_repo", "retained_terminal_candidate_delta_unverified"),
        ("descriptor_request", "retained_terminal_candidate_delta_unverified"),
        ("descriptor_claim", "retained_terminal_candidate_delta_unverified"),
        ("descriptor_unsealed", "retained_terminal_candidate_delta_unverified"),
        ("packet_path", "retained_terminal_candidate_delta_mismatch"),
        ("packet_hash", "retained_terminal_candidate_delta_mismatch"),
        ("descriptor_missing", "retained_terminal_candidate_workspace_invalid"),
        ("worktree_symlink", "retained_terminal_candidate_workspace_invalid"),
    ],
)
def test_nf594_gc_sealed_delta_fails_closed_without_task_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str, reason: str,
) -> None:
    repo, task_id, sealed, descriptor = _nf919_timed_out_gc_fixture(tmp_path, monkeypatch)
    artifact = Path(str(descriptor["artifact_path"]))
    request_id = str(descriptor["request_id"])
    if tamper == "artifact_bytes":
        artifact.write_bytes(artifact.read_bytes() + b"\n")
    elif tamper == "artifact_missing":
        artifact.unlink()
    elif tamper == "artifact_symlink":
        moved = tmp_path / "outside-delta.json"
        artifact.rename(moved)
        _symlink_or_skip(artifact, moved)
    elif tamper == "delta_dir_symlink":
        moved = tmp_path / "outside-deltas"
        artifact.parent.rename(moved)
        _symlink_or_skip(artifact.parent, moved, directory=True)
    elif tamper.startswith("descriptor_"):
        changed: dict[str, object] | None = dict(descriptor)
        if tamper == "descriptor_repo":
            changed["authority_repo"] = str(tmp_path / "other-repo")
        elif tamper == "descriptor_request":
            changed["request_id"] = "0" * 32
        elif tamper == "descriptor_claim":
            changed["claim_epoch"] = 5
        elif tamper == "descriptor_unsealed":
            changed = {
                "schema_id": "aiworkhub.rework_delta_seal.v1",
                "sealed": False,
                "reason": "rework_delta_seal_failed:disk full",
            }
        else:
            changed = None
        _rewrite_nf919_delta(repo, task_id, changed)
    elif tamper.startswith("packet_"):
        # A well-formed, correctly addressed artifact that does not hold the
        # terminal's exact changed paths and hashes.
        entries = dict(sealed)
        if tamper == "packet_path":
            entries["src/aiworkhub/nf919_h.py"] = entries.pop(_NF919_PATHS[-1])
        else:
            entries[_NF919_PATHS[0]] = b"regenerated bytes\n"
        resealed = _seal_nf919_delta(repo, task_id, request_id, entries, artifact.parent)
        _rewrite_nf919_delta(repo, task_id, {
            **descriptor,
            "artifact_path": resealed["path"],
            "artifact_sha256": resealed["digest"],
        })
    else:
        # Identical bytes behind a symlinked worktree are still not retained.
        target = tmp_path / "outside-worktree"
        for path, data in sealed.items():
            (target / path).parent.mkdir(parents=True, exist_ok=True)
            (target / path).write_bytes(data)
        worktree = repo / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"
        worktree.parent.mkdir(parents=True)
        _symlink_or_skip(worktree, target, directory=True)
    before = _nf919_state(repo, task_id)

    assert task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator", feedback_reason=_NF919_FEEDBACK,
    ) == (False, reason)

    assert _nf919_state(repo, task_id) == before


def test_nf594_clean_root_never_discards_authenticated_sealed_delta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, task_id, _sealed, _descriptor = _nf919_timed_out_gc_fixture(tmp_path, monkeypatch)
    before = _nf919_state(repo, task_id)

    assert task_store.recover_blocked_rework(
        repo,
        task_id,
        actor="coordinator",
        feedback_reason=_NF919_FEEDBACK,
        clean_root_if_predecessor_missing=True,
    ) == (False, "clean_root_rework_sealed_delta_available")

    assert _nf919_state(repo, task_id) == before


def test_nf1530_retained_worktree_still_pins_authenticated_sealed_delta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, task_id, _sealed, descriptor = _nf919_timed_out_gc_fixture(
        tmp_path, monkeypatch, retain_worktree=True
    )
    assert task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator", feedback_reason=_NF919_FEEDBACK,
    ) == (True, "recovered")
    predecessor = _get_card(repo, task_id)["rework_predecessor"]
    assert predecessor["rework_delta"] == descriptor
    assert predecessor["delta_artifact"] == {
        "path": descriptor["artifact_path"],
        "digest": descriptor["artifact_sha256"],
    }
    worktree = (
        repo
        / ".aiworkhub"
        / "runtime"
        / "worktrees"
        / str(descriptor["request_id"])
        / "worktree"
    )
    assert worktree.is_dir()


def test_nf1530_retained_worktree_unverifiable_delta_recovers_without_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, task_id, _sealed, descriptor = _nf919_timed_out_gc_fixture(
        tmp_path, monkeypatch, retain_worktree=True
    )
    Path(str(descriptor["artifact_path"])).write_bytes(b"corrupted\n")
    assert task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator", feedback_reason=_NF919_FEEDBACK,
    ) == (True, "recovered")
    predecessor = _get_card(repo, task_id)["rework_predecessor"]
    assert "rework_delta" not in predecessor
    assert "delta_artifact" not in predecessor


_NF1519_REQUEST = "8" * 32
_NF1519_PINNED_AT = "2026-09-20T00:01:00+00:00"
_NF1519_REVIEWED_AT = "2026-09-20T00:05:00+00:00"
_NF1519_FEEDBACK = "NeedFix: finish NF1519 from its sealed reviewed candidate"


def _nf1519_blocked_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    review_epoch: int,
    worktree: str = "removed",
    delta: bool = True,
) -> tuple[Path, str, dict[str, object], dict[str, str], dict[str, object]]:
    """NF-2026-01519: NF919's sealed epoch-6 candidate is the rejection-pinned
    predecessor; a later request reached review_ready and sealed its delta at
    ``review_epoch``, its accept failed and retention blocked the card
    (review_workspace_hash_mismatch) with that worktree removed or emptied."""
    repo, task_id, _sealed, _descriptor = _nf919_timed_out_gc_fixture(tmp_path, monkeypatch)
    assert task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator", feedback_reason=_NF919_FEEDBACK,
    ) == (True, "recovered")
    request_root = repo / ".aiworkhub" / "runtime" / "worktrees" / _NF1519_REQUEST
    reviewed = {
        path: f"epoch {review_epoch} reviewed fix {path}\n".encode() for path in _NF919_PATHS
    }
    hashes = {path: hashlib.sha256(data).hexdigest() for path, data in reviewed.items()}
    artifact = _seal_nf919_delta(
        repo,
        task_id,
        _NF1519_REQUEST,
        reviewed,
        worker_workspace.configured_runtime_root(repo) / "rework_deltas",
        claim_epoch=review_epoch,
    )
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        card = json.loads(
            conn.execute(
                "SELECT card_json FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()[0]
        )
        pinned = {**card["rework_predecessor"], "pinned_at": _NF1519_PINNED_AT}
        authority = {
            **pinned["workspace"]["python_candidate_authority"],
            "sources": [
                {**source, "bytes_sha256": hashes[source["path"]]}
                for source in pinned["workspace"]["python_candidate_authority"]["sources"]
            ],
        }
        workspace = {
            **pinned["workspace"],
            "request_id": _NF1519_REQUEST,
            "path": str(request_root / "worktree"),
            "home": str(request_root / "home"),
            "python_candidate_authority": authority,
        }
        descriptor = {
            **pinned["rework_delta"],
            "request_id": _NF1519_REQUEST,
            "claim_epoch": review_epoch,
            "artifact_path": artifact["path"],
            "artifact_sha256": artifact["digest"],
        }
        evidence = {
            "request_id": _NF1519_REQUEST,
            "changed_paths": list(_NF919_PATHS),
            "changed_path_hashes": hashes,
            "python_candidate_authority": authority,
            "workspace": workspace,
            "request_identity": {
                "request_id": _NF1519_REQUEST,
                "task_id": task_id,
                "runner": card["runner"],
                "topic": card["topic"],
                "repo": str(repo),
                "claim_epoch": review_epoch,
                "allowed_writes": workspace["allowed_writes"],
                "base_oid": workspace["base_oid"],
                "parent_baseline": workspace["parent_baseline"],
            },
        }
        if delta:
            evidence["rework_delta"] = descriptor
        review = {
            "substatus": "review_ready",
            "claim_epoch": review_epoch,
            "request_id": _NF1519_REQUEST,
            "runner": card["runner"],
            "recorded_at": _NF1519_REVIEWED_AT,
            "evidence": evidence,
        }
        card.update(
            status="blocked",
            worker_status="finalize_failed",
            terminal_substatus="finalize_failed",
            blocker_reason="review_workspace_hash_mismatch",
            workspace_retention_failure={
                "request_id": _NF1519_REQUEST,
                "reason": "review_workspace_hash_mismatch",
                "detected_at": _NF1519_REVIEWED_AT,
            },
            claim_epoch=review_epoch,
            launch_request_id=_NF1519_REQUEST,
            terminal_review=review,
            rework_predecessor=pinned,
            rejection_disposition={
                "schema_id": "aiworkhub.rejection_disposition.v1",
                "request_id": pinned["request_id"],
                "pinned_at": _NF1519_PINNED_AT,
            },
        )
        conn.execute(
            "UPDATE tasks SET status='blocked', worker_status='finalize_failed', "
            "card_json=? WHERE task_id=?",
            (json.dumps(card), task_id),
        )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'terminal_review', ?, ?, ?)",
            (task_id, card["runner"], json.dumps(review), _NF1519_REVIEWED_AT),
        )
        conn.commit()
    finally:
        conn.close()
    if worktree == "emptied":
        # The failed accept left the directory skeleton but no candidate file.
        (request_root / "worktree" / "src" / "aiworkhub").mkdir(parents=True)
    elif worktree == "survivor":
        # One candidate path survived, so the retained-worktree checks still run.
        survivor = request_root / "worktree" / _NF919_PATHS[0]
        survivor.parent.mkdir(parents=True)
        survivor.write_bytes(b"unverified survivor bytes\n")
    return repo, task_id, pinned, hashes, descriptor


@pytest.mark.parametrize("worktree", ["removed", "emptied"])
def test_nf1519_later_sealed_review_supersedes_rejected_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worktree: str,
) -> None:
    """NF-2026-01519: recovery reseeds from the review_ready candidate sealed at
    epoch 7 rather than the older rejection-pinned epoch-6 delta, and every
    published predecessor field names that one request."""
    repo, task_id, pinned, hashes, descriptor = _nf1519_blocked_review(
        tmp_path, monkeypatch, review_epoch=7, worktree=worktree,
    )

    assert task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator", feedback_reason=_NF1519_FEEDBACK,
    ) == (True, "recovered")

    recovered = _get_card(repo, task_id)
    assert recovered["claim_epoch"] == 8
    predecessor = recovered["rework_predecessor"]
    assert pinned["request_id"] != _NF1519_REQUEST
    assert predecessor["request_id"] == _NF1519_REQUEST
    assert predecessor["claim_epoch"] == 7
    assert predecessor["changed_path_hashes"] == hashes
    assert predecessor["rework_delta"] == descriptor
    assert predecessor["delta_artifact"] == {
        "path": descriptor["artifact_path"],
        "digest": descriptor["artifact_sha256"],
    }
    published = recovered["recovery_predecessor"]
    assert {
        key: published[key]
        for key in (
            "request_id",
            "changed_path_hashes",
            "terminal_claim_epoch",
            "terminal_substatus",
            "terminal_recorded_at",
        )
    } == {
        "request_id": _NF1519_REQUEST,
        "changed_path_hashes": hashes,
        "terminal_claim_epoch": 7,
        "terminal_substatus": "review_ready",
        "terminal_recorded_at": _NF1519_REVIEWED_AT,
    }
    # The stale epoch-6 rejection no longer describes the pinned bytes.
    assert "blocked_recovery_rejection_rebind" not in recovered
    assert "clean_root_recovery_authorization" not in recovered


@pytest.mark.parametrize("worktree", ["removed", "emptied"])
@pytest.mark.parametrize(
    ("tamper", "reason"),
    [
        ("artifact_bytes", "retained_terminal_candidate_delta_unverified"),
        ("artifact_missing", "retained_terminal_candidate_delta_unverified"),
        ("descriptor_missing", "retained_terminal_candidate_workspace_invalid"),
    ],
)
def test_nf1519_unauthenticated_later_review_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tamper: str,
    reason: str,
    worktree: str,
) -> None:
    """NF-2026-01519: a later review whose sealed delta does not authenticate
    refuses recovery instead of republishing the epoch-6 predecessor under the
    epoch-7 review's claim epoch and substatus."""
    repo, task_id, _pinned, _hashes, descriptor = _nf1519_blocked_review(
        tmp_path,
        monkeypatch,
        review_epoch=7,
        worktree=worktree,
        delta=tamper != "descriptor_missing",
    )
    if worktree == "emptied" and tamper == "descriptor_missing":
        # Without a sealed delta the emptied directory is checked as retained.
        reason = "retained_terminal_candidate_bytes_invalid"
    artifact = Path(str(descriptor["artifact_path"]))
    if tamper == "artifact_bytes":
        artifact.write_bytes(artifact.read_bytes() + b"\n")
    elif tamper == "artifact_missing":
        artifact.unlink()
    before = _nf919_state(repo, task_id)

    assert task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator", feedback_reason=_NF1519_FEEDBACK,
    ) == (False, reason)

    assert _nf919_state(repo, task_id) == before


def test_nf1519_surviving_candidate_path_keeps_worktree_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NF-2026-01519: a worktree still holding one candidate path is not
    collected; the retained-worktree checks refuse its unverified bytes rather
    than letting the sealed delta stand in for them."""
    repo, task_id, _pinned, _hashes, _descriptor = _nf1519_blocked_review(
        tmp_path, monkeypatch, review_epoch=7, worktree="survivor",
    )
    before = _nf919_state(repo, task_id)

    assert task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator", feedback_reason=_NF1519_FEEDBACK,
    ) == (False, "retained_terminal_candidate_hash_mismatch")

    assert _nf919_state(repo, task_id) == before


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions are Windows-only")
@pytest.mark.parametrize(
    ("link_at", "reason"),
    [
        ("worktree", "retained_terminal_candidate_workspace_invalid"),
        ("worktree/src", "retained_terminal_candidate_bytes_invalid"),
    ],
    ids=["root", "intermediate"],
)
def test_nf1519_junction_backed_emptied_worktree_is_not_collected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link_at: str, reason: str,
) -> None:
    """NF-2026-01519: a junction on the worktree root or above a candidate path
    is not an emptied worktree; recovery keeps the retained-worktree checks and
    refuses instead of recording a foreign-backed workspace."""
    import _winapi

    repo, task_id, _pinned, _hashes, _descriptor = _nf1519_blocked_review(
        tmp_path, monkeypatch, review_epoch=7,
    )
    request_root = repo / ".aiworkhub" / "runtime" / "worktrees" / _NF1519_REQUEST
    link = request_root.joinpath(*link_at.split("/"))
    link.parent.mkdir(parents=True, exist_ok=True)
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    _winapi.CreateJunction(str(foreign), str(link))
    before = _nf919_state(repo, task_id)

    assert task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator", feedback_reason=_NF1519_FEEDBACK,
    ) == (False, reason)

    assert _nf919_state(repo, task_id) == before


def test_nf1519_same_epoch_review_keeps_pinned_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NF-2026-01519: only a strictly later review supersedes; one at the pinned
    predecessor's own claim epoch leaves that predecessor untouched."""
    repo, task_id, pinned, _hashes, _descriptor = _nf1519_blocked_review(
        tmp_path, monkeypatch, review_epoch=6,
    )
    assert pinned["claim_epoch"] == 6

    assert task_store.recover_blocked_rework(
        repo, task_id, actor="coordinator", feedback_reason=_NF1519_FEEDBACK,
    ) == (True, "recovered")

    assert _get_card(repo, task_id)["rework_predecessor"] == pinned


# ---------------------------------------------------------------------------
# NF-2026-01112: reject->blocked keeps the sealed rework_delta, and an
# unsatisfiable validation-only replay fails at recover time
# ---------------------------------------------------------------------------


_NF1112_REQUEST = "7" * 32
_NF1112_PATH = "src/aiworkhub/nf1112.py"


@pytest.fixture
def nf1112_coord(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from aiworkhub import process_launcher

    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.setenv(process_launcher.PROCESS_LOG_ENV, str(tmp_path / "processes.jsonl"))
    monkeypatch.setenv(process_launcher.PROCESS_DIR_ENV, str(tmp_path / "processes"))
    token = tmp_path / "coordinator.token"
    fd = os.open(token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("coord-token\n")
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN_FILE", str(token))
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN", "coord-token")
    return repo


def _nf1112_insert(repo: Path, task_id: str, *, status: str, card: dict) -> None:
    now = "2026-09-29T00:00:00+00:00"
    _readiness, db_path = task_store._require_ready(repo)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id,runner,topic,mode,status,worker_status,priority,"
            "objective,card_json,created_at,updated_at,claimed_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, "claude_coding", "coding", "solo", status, status, "normal",
             "obj", json.dumps(card), now, now, "claude_coding"),
        )


def _nf1112_sealed_review(repo: Path, task_id: str) -> dict[str, object]:
    """Insert one review card whose terminal evidence carries a sealed delta."""
    artifact_dir = worker_workspace.configured_runtime_root(repo) / "rework_deltas"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    encoded = b'{"sealed": "nf1112 candidate"}\n'
    digest = hashlib.sha256(encoded).hexdigest()
    artifact = artifact_dir / f"{digest}.json"
    artifact.write_bytes(encoded)
    descriptor: dict[str, object] = {
        "schema_id": "aiworkhub.rework_delta_descriptor.v1",
        "sealed": True,
        "authority_repo": str(repo.resolve(strict=False)),
        "task_id": task_id,
        "request_id": _NF1112_REQUEST,
        "claim_epoch": 1,
        "artifact_path": str(artifact),
        "artifact_sha256": digest,
    }
    candidate_hash = hashlib.sha256(b"candidate\n").hexdigest()
    evidence = {
        "request_identity": {"request_id": _NF1112_REQUEST, "task_id": task_id},
        "workspace": {
            "request_id": _NF1112_REQUEST,
            "repo": str(repo),
            "path": str(
                repo / ".aiworkhub" / "runtime" / "worktrees" / _NF1112_REQUEST / "worktree"
            ),
        },
        "changed_paths": [_NF1112_PATH],
        "changed_path_hashes": {_NF1112_PATH: candidate_hash},
        "rework_delta": descriptor,
    }
    _nf1112_insert(repo, task_id, status="review", card={
        "task_id": task_id,
        "topic": "coding",
        "claim_epoch": 1,
        "allowed_writes": [_NF1112_PATH],
        "terminal_review": {
            "substatus": "review_ready",
            "request_id": _NF1112_REQUEST,
            "claim_epoch": 1,
            "evidence": evidence,
        },
    })
    return descriptor


@pytest.mark.parametrize("disposition", ["blocked", "pending"])
def test_nf1112_reject_pins_sealed_rework_delta(
    nf1112_coord: Path, disposition: str,
) -> None:
    from aiworkhub import core

    task_id = f"NF1112_PIN_{disposition.upper()}"
    descriptor = _nf1112_sealed_review(nf1112_coord, task_id)

    result = core.reject_review(task_id, "replay the sealed candidate", to=disposition)

    assert result["ok"] is True, result
    assert "rework_delta_recovery" not in result
    card = _get_card(nf1112_coord, task_id)
    assert card["status"] == disposition
    predecessor = card["rework_predecessor"]
    assert predecessor["request_id"] == _NF1112_REQUEST
    assert predecessor["task_id"] == task_id
    assert predecessor["claim_epoch"] == 1
    assert predecessor["rework_delta"] == descriptor
    assert predecessor["delta_artifact"] == {
        "path": descriptor["artifact_path"],
        "digest": descriptor["artifact_sha256"],
    }


@pytest.mark.parametrize("disposition", ["blocked", "pending"])
def test_nf1112_reject_discards_tampered_rework_delta(
    nf1112_coord: Path, disposition: str,
) -> None:
    from aiworkhub import core

    task_id = f"NF1112_TAMPERED_{disposition.upper()}"
    descriptor = _nf1112_sealed_review(nf1112_coord, task_id)
    Path(str(descriptor["artifact_path"])).write_bytes(b"tampered\n")

    result = core.reject_review(task_id, "replay the sealed candidate", to=disposition)

    assert result["ok"] is True, result
    assert result["rework_delta_recovery"]["reason"] == (
        "rework_delta_descriptor_tampered"
    )
    card = _get_card(nf1112_coord, task_id)
    assert card["status"] == disposition
    assert "rework_predecessor" not in card


def test_nf1112_validation_only_replay_refused_without_predecessor_gate(
    nf1112_coord: Path,
) -> None:
    from aiworkhub import core

    task_id = "NF1112_REPLAY_NO_GATE"
    _nf1112_insert(nf1112_coord, task_id, status="blocked", card={
        "task_id": task_id,
        "topic": "coding",
        "status": "blocked",
        "worker_status": "blocked",
        "claim_epoch": 2,
        "project_context": {"task_type": "code", "required": True},
        "rework_predecessor": {
            "schema_id": "aiworkhub.rework_predecessor.v1",
            "request_id": _NF1112_REQUEST,
            "changed_path_hashes": {
                _NF1112_PATH: hashlib.sha256(b"candidate\n").hexdigest(),
            },
        },
    })
    before = _nf919_state(nf1112_coord, task_id)

    result = core.recover_blocked_rework(
        task_id, feedback_reason="replay validation", validation_only_replay=True,
    )

    assert result["ok"] is False, result
    assert result["reason"] == "validation_only_replay_predecessor_gate_missing"
    assert _nf919_state(nf1112_coord, task_id) == before
    assert _get_card(nf1112_coord, task_id)["status"] == "blocked"

    # Recovery without replay is not refused by the gate check.
    ordinary = core.recover_blocked_rework(task_id, feedback_reason="rework it")
    assert "validation_only_replay_predecessor_gate_missing" not in str(
        ordinary.get("stderr") or ""
    )
