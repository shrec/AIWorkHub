"""B512: fail-closed GC for retained-for-review isolated worker workspaces
that outlive coordinator finalization.

Regression this closes: ``ProcessManager._finalize_isolated_request`` sets
``cleanup=False`` on purpose for every non-success terminal state (see
``process_launcher.py``'s "Coordinator review-first" comment) so a human/
Codex reviewer can inspect exactly what a failed worker did before its git
worktree + isolated HOME are deleted. Nothing ever revisited those retained
directories afterward: once Codex ran ``taskctl done``/``archive`` on the
task, the workspace stayed on disk forever -- a disk leak, one retained
worktree per validation_failed/cancelled/scope_rejected/worker_failed/
timed_out/promotion_conflict/finalize_failed run.

This file exercises ``ProcessManager._gc_finalized_workspace(s)`` (wired into
``ProcessManager.reconcile()``, which ``task_reconciler.py``'s scan loop
already drives on every interval) and
``worker_workspace.assert_gc_safe_workspace_shape``: GC fires only once ALL
of (a) the process event is a genuine terminal, non-blocked state with
``workspace_retained`` still true, (b) the exact PID/start-tick identity is
PROVEN dead (never inferred from "alive with unknown ticks"), (c) the
canonical task is finished, archived or superseded, or a review card names a
newer request id (never the current review request, and never a pending,
blocked or processing card: its worktree lives until the card closes; the one
exception is a pinned rework predecessor whose delta is sealed or whose card
can no longer recover it), and (d) the workspace path/home are exactly
``<configured_root>/<request_id>/{worktree,home}``. Every other case is
skipped and reported, never deleted.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


def _ensure_deepseek_credentials_stub() -> None:
    """See test_process_launcher_security.py's identical helper: some
    isolated Task MCP worktrees are missing ``deepseek_credentials.py``
    entirely (an uncommitted file on the trusted host). Only installs a
    stub when the real module is genuinely unimportable."""
    import importlib
    import types

    try:
        importlib.import_module("aiworkhub.deepseek_credentials")
        return
    except ImportError:
        pass

    stub = types.ModuleType("aiworkhub.deepseek_credentials")

    class CredentialError(Exception):
        def __init__(self, reason: str = "deepseek_credential_stub_environment") -> None:
            super().__init__(reason)
            self.reason = reason

    def load_credential(repo=None):  # noqa: ANN001, ARG001
        raise CredentialError("deepseek_credential_stub_environment")

    def adapter_readiness(repo=None):  # noqa: ANN001, ARG001
        return {"ok": True, "readonly": True, "adapters": []}

    stub.CredentialError = CredentialError
    stub.load_credential = load_credential
    stub.adapter_readiness = adapter_readiness
    sys.modules["aiworkhub.deepseek_credentials"] = stub


def _ensure_project_context_stub() -> None:
    """Some isolated Task MCP worktrees lack ``project_context.py`` entirely
    -- it is an uncommitted sibling file in the parent repo that this task's
    ``read_first``/``allowed_writes`` never declared, so worktree seeding
    never copies it in. ``process_launcher.py`` imports it unconditionally
    at module scope; only install a stub when the real module is genuinely
    unimportable, and only enough surface for that import to succeed (these
    GC tests never exercise project-context collection)."""
    import importlib
    import types

    try:
        importlib.import_module("aiworkhub.project_context")
        return
    except ImportError:
        pass

    stub = types.ModuleType("aiworkhub.project_context")

    class ProjectContextError(Exception):
        pass

    class ProjectContextResult:
        def __init__(self, metadata=None, prompt_bundle: str = "") -> None:
            self.metadata = metadata or {}
            self.prompt_bundle = prompt_bundle

    def collect_project_context(repo, card):  # noqa: ANN001, ARG001
        return None

    stub.ProjectContextError = ProjectContextError
    stub.ProjectContextResult = ProjectContextResult
    stub.collect_project_context = collect_project_context
    stub.RECEIPT_SCHEMA_ID = "aiworkhub.task_mcp.project_context_receipt.v1"
    sys.modules["aiworkhub.project_context"] = stub


_ensure_deepseek_credentials_stub()
_ensure_project_context_stub()

from aiworkhub import process_launcher, worker_workspace  # noqa: E402


def _chmod_blocked_by_sandbox() -> bool:
    import tempfile

    with tempfile.TemporaryDirectory() as name:
        try:
            os.chmod(name, 0o700)
        except PermissionError:
            return True
    return False


@pytest.fixture(autouse=True)
def _bridge_chmod_sandbox_restriction(monkeypatch: pytest.MonkeyPatch) -> None:
    """See test_process_launcher_security.py's identical fixture docstring:
    neutralizes ``os.chmod``/``os.fchmod`` ONLY when this exact sandbox
    genuinely rejects the bare syscall (probed once); a no-op elsewhere."""
    if _chmod_blocked_by_sandbox():
        monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
        monkeypatch.setattr(os, "fchmod", lambda *a, **k: None)


def _spawn_sleeper(seconds: float = 30.0) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _kill_if_alive(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            if os.name == "nt":
                proc.kill()
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)


def _card(task_id: str = "TASK_B512", runner: str = "claude_worker_b512") -> dict:
    return {
        "task_id": task_id,
        "runner": runner,
        "topic": "task_mcp",
        "status": "processing",
        "worker_status": "in_progress",
        "claimed_by": runner,
        "archived_at": "",
        "allowed_writes": ["out/result.txt"],
    }


def _show(card: dict):
    def show(task_id: str) -> dict:
        return {"returncode": 0, "stdout": json.dumps(card), "stderr": ""}

    return show


def _collision(**_kwargs) -> dict:
    return {"returncode": 0, "stdout": '{"collision_free":true}', "stderr": ""}


def _build_manager(tmp_path: Path, card: dict) -> process_launcher.ProcessManager:
    return process_launcher.ProcessManager(
        repo=tmp_path / "repo",
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=_show(card),
        collision_guard=_collision,
        adapter_builder=lambda **_k: SimpleNamespace(argv=[], cwd=str(tmp_path), launchable=True, reason=""),
        isolation_enabled=True,
    )


def _seed_gc_candidate(
    manager: process_launcher.ProcessManager,
    tmp_path: Path,
    card: dict,
    *,
    request_id: str,
    pid: int,
    pid_start_ticks,
    state: str,
    workspace_retained: bool = True,
    create_dirs: bool = True,
    root: Path | None = None,
    error: str = "",
) -> tuple[Path, Path, Path]:
    """Seed one persisted request whose retained workspace physically exists
    at the exact ``<root>/<request_id>/{worktree,home}`` shape GC expects."""
    root = root or (tmp_path / "wtroot")
    path = root / request_id / "worktree"
    home = root / request_id / "home"
    if create_dirs:
        path.mkdir(parents=True, exist_ok=True)
        (path / "evidence.txt").write_text("retained worker output")
        home.mkdir(parents=True, exist_ok=True)
        (home / "evidence.txt").write_text("retained home artifact")

    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)

    process_dir = tmp_path / "processes"
    process_dir.mkdir(parents=True, exist_ok=True)
    metadata_path = process_dir / f"{request_id}.request.json"
    worker_workspace.write_json_0600(metadata_path, {
        "request_id": request_id,
        "task_id": card["task_id"],
        "runner": card["runner"],
        "topic": card["topic"],
        "adapter_id": "claude_cli",
        "model": None,
        "stdout_path": str(process_dir / f"{request_id}.stdout.log"),
        "stderr_path": str(process_dir / f"{request_id}.stderr.log"),
        "supervisor_status_path": str(process_dir / f"{request_id}.supervisor.json"),
        "cancel_path": str(process_dir / f"{request_id}.cancel.json"),
        "metadata_path": str(metadata_path),
        "validation": [],
        "sandbox_backend": "landlock",
        "workspace": {
            "request_id": request_id,
            "repo": str(repo),
            "path": str(path),
            "home": str(home),
            "allowed_writes": list(card["allowed_writes"]),
            "parent_baseline": {},
            "workspace_baseline": {},
        },
    })
    manager._append_event({
        "request_id": request_id,
        "task_id": card["task_id"],
        "runner": card["runner"],
        "topic": card["topic"],
        "adapter_id": "claude_cli",
        "state": state,
        "pid": pid,
        "pid_start_ticks": pid_start_ticks,
        "metadata_path": str(metadata_path),
        "workspace_retained": workspace_retained,
        "error": error,
    })
    return path, home, metadata_path


# --- finalized cleanup -------------------------------------------------------


def test_finalized_task_with_dead_process_is_gc_cleaned(tmp_path, monkeypatch):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id="req-finalized-dead",
        pid=2_147_483_050, pid_start_ticks=999_999_900,
        state="validation_failed",
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 1, "gc_skipped": 0}
    assert not path.exists()
    assert not home.exists()
    events = manager._request_events("req-finalized-dead")
    latest = events[-1]
    assert latest["state"] == "validation_failed", "terminal outcome must stay unchanged"
    assert latest["workspace_gc"] is True
    assert latest["workspace_retained"] is False

    # A second scan must be a total no-op: the request no longer looks like
    # a retained candidate (workspace_retained is now False).
    result2 = manager._gc_finalized_workspaces()
    assert result2 == {"gc_scanned": 0, "gc_cleaned": 0, "gc_skipped": 0}
    assert len(manager._request_events("req-finalized-dead")) == len(events)


def test_archived_task_with_dead_process_is_gc_cleaned(tmp_path, monkeypatch):
    """``core._lifecycle_state`` never checks ``archived_at`` -- the GC must
    use the fixed local ``_canonical_task_status`` helper instead, or an
    archived task's retained workspace would never become eligible."""
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({
        "status": "finished", "worker_status": "done", "claimed_by": "",
        "archived_at": "2026-07-16T00:00:00Z",
    })
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id="req-archived-dead",
        pid=2_147_483_051, pid_start_ticks=999_999_901,
        state="cancelled",
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 1, "gc_skipped": 0}
    assert not path.exists() and not home.exists()
    assert manager._request_events("req-archived-dead")[-1]["workspace_gc_reason"] == (
        "disposed_task_status:archived"
    )


# ``finalize_failed`` is deliberately absent: unlike the other retained
# terminal states, its workspace stays recoverable through
# ``retry_finalization`` and must survive the sweep whatever the card says
# (see test_finalize_failed_last_state_survives_sweep_and_retry_finds_it and
# test_finalize_failed_retention_ends_when_the_card_is_already_finished).
@pytest.mark.parametrize(
    "state", ["worker_failed", "scope_rejected", "promotion_conflict", "timed_out"]
)
def test_every_retained_terminal_state_is_gc_eligible_once_finished(tmp_path, monkeypatch, state):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id=f"req-{state}",
        pid=2_147_483_060, pid_start_ticks=999_999_910,
        state=state,
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 1, "gc_skipped": 0}
    assert not path.exists() and not home.exists()


@pytest.mark.parametrize("refused", [False, True])
def test_a_reclaimed_request_still_names_why_it_failed(tmp_path, monkeypatch, refused):
    # NF-2026-03238: the launcher's view replaces the row per request.
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    _seed_gc_candidate(
        manager, tmp_path, card,
        request_id="req-why",
        pid=2_147_483_060, pid_start_ticks=999_999_910,
        state="worker_failed",
        error="boom",
    )
    if refused:
        def refuse(*_args, **_kwargs):
            raise worker_workspace.WorkspaceError("held")

        monkeypatch.setattr(process_launcher, "cleanup_workspace", refuse)

    manager._gc_finalized_workspaces()

    row = manager._latest_by_request()["req-why"]
    assert row["workspace_gc"] is not refused
    assert row["terminal_reason"]["message"] == "boom"


# --- review / blocked / active preservation ---------------------------------


@pytest.mark.parametrize(
    "status,worker_status",
    [("processing", "in_progress")],
)
def test_active_task_status_preserves_the_workspace(tmp_path, monkeypatch, status, worker_status):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": status, "worker_status": worker_status})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id=f"req-preserve-{status}",
        pid=2_147_483_061, pid_start_ticks=999_999_911,
        state="worker_failed",
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1}
    assert path.exists() and home.exists()
    # No audit event is appended for a routine "not yet eligible" skip -- only
    # a genuine GC action gets a persisted event (see module docstring).
    latest = manager._request_events(f"req-preserve-{status}")[-1]
    assert "workspace_gc" not in latest


@pytest.mark.parametrize(
    "status,worker_status",
    [("pending", "unclaimed"), ("blocked", "blocked")],
)
def test_unfinished_card_attempt_survives_gc_until_the_card_is_closed(
    tmp_path, monkeypatch, status, worker_status
):
    """A worker that died leaves its card pending or blocked; the worktree must live.

    A worktree is deleted only once its card is finished, archived or superseded,
    and the same attempt is collected the moment the card closes.
    """
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    request_id = f"req-unfinished-{status}"
    card = _card()
    card.update({"status": status, "worker_status": worker_status})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id=request_id,
        pid=2_147_483_071, pid_start_ticks=999_999_921,
        state="worker_failed",
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1}
    assert path.exists() and home.exists()
    assert "workspace_gc" not in manager._request_events(request_id)[-1]

    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 1, "gc_skipped": 0}
    assert not path.exists() and not home.exists()
    assert manager._request_events(request_id)[-1]["workspace_gc_reason"] == (
        "disposed_task_status:finished"
    )


# --- B512+: finalize_failed is retryable, its workspace outlives the card ------
#
# Measured race: a finalization failed (quality_review_submission_count:0), the
# card moved to blocked, and nine seconds later the sweep purged the retained
# workspace with reason disposed_task_status:blocked.  retry_finalization then
# refused with finalization_retry_workspace_missing even though the reviewer's
# report was on disk and parseable.  ``blocked`` was a disposed canonical status
# then; a worktree now lives until its card is finished, archived or superseded,
# so the card state and the ``finalize_failed`` rule each retain that workspace.


def test_finalize_failed_last_state_survives_sweep_and_retry_finds_it(tmp_path, monkeypatch):
    """Reproduction: a blocked card whose LAST process state is finalize_failed
    must survive a full sweep, and retry_finalization must still find its
    workspace.  On the pre-fix code the sweep collects it (blocked was then a
    disposed status) and retry_finalization then fails with workspace_missing."""
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    # retry_finalization refuses up front when the write gate is closed; open it
    # so the reproduction reaches the workspace-existence check it is about.
    monkeypatch.setattr(process_launcher.core, "writes_allowed", lambda *a, **k: True)
    request_id = "req-finalize-failed-blocked"
    card = _card()
    card.update({"status": "blocked", "worker_status": "finalize_failed", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id=request_id,
        pid=2_147_483_081, pid_start_ticks=999_999_931,
        state="finalize_failed",
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1}
    assert path.exists() and home.exists()
    # A routine "not yet eligible" skip appends no audit event.
    assert "workspace_gc" not in manager._request_events(request_id)[-1]

    # retry_finalization now gets PAST the workspace check (the workspace is
    # still on disk) and fails at a later gate -- never workspace_missing.
    retry = manager.retry_finalization(request_id, card["task_id"])
    assert retry["ok"] is False
    assert retry["error"] != "finalization_retry_workspace_missing"


def test_finalize_failed_retention_ends_when_the_card_is_already_finished(
    tmp_path, monkeypatch
):
    """``finalize_failed`` is retained for retry_finalization -- and only for it.

    The measured race this rule exists for is a BLOCKED card whose retained
    workspace was swept nine seconds after its finalization failed, leaving
    retry_finalization with finalization_retry_workspace_missing. A blocked or
    pending card still has a review to recover; a finished or archived one
    completed by another route, so there is nothing left for a retry to
    produce and holding the workspace is a leak, not a recovery path.

    The first version of this rule ignored the card entirely and kept every
    finalize_failed workspace forever. That contradicted
    test_gc_still_waits_for_confirmed_canonical_terminal_status_after_retain,
    which had asserted since B863 that a confirmed-finished card's retained
    workspace is collected -- two rules each correct alone, and CI caught the
    pair on the v0.10.79 tag. Retention is now bounded by whether a retry can
    still do anything.
    """

    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    request_id = "req-finalize-failed-finished"
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id=request_id,
        pid=2_147_483_082, pid_start_ticks=999_999_932,
        state="finalize_failed",
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 1, "gc_skipped": 0}
    assert not path.exists() and not home.exists()
    assert (
        manager._request_events(request_id)[-1]["workspace_gc_reason"]
        == "disposed_task_status:finished"
    )


def test_finalize_failed_retention_survives_a_pending_card(tmp_path, monkeypatch):
    """``pending`` is not a disposed status, and a retry can still recover it.

    A worktree lives until its card is finished, archived or superseded, so a
    pending card keeps the workspace whatever the last process state was. This
    pins the ``finalize_failed`` case a retry actually serves: ``pending`` is
    not in GC_DISPOSED_CANONICAL_STATUSES, so the sweep never reaches it.
    """

    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    request_id = "req-finalize-failed-pending"
    card = _card()
    card.update({"status": "pending", "worker_status": "unclaimed", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id=request_id,
        pid=2_147_483_083, pid_start_ticks=999_999_933,
        state="finalize_failed",
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1}
    assert path.exists() and home.exists()


def test_blocked_card_with_successful_terminal_last_state_keeps_its_worktree_until_archived(
    tmp_path, monkeypatch
):
    """A blocked card keeps its worktree whatever the last process state was.

    ``finalize_failed`` is not special here: ``review_ready`` is a successful
    terminal state, yet the card is blocked, not closed, so its next attempt
    may still need the worktree. Archiving the card is what releases it.
    """
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    request_id = "req-blocked-success-terminal"
    card = _card()
    card.update({"status": "blocked", "worker_status": "blocked", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id=request_id,
        pid=2_147_483_083, pid_start_ticks=999_999_933,
        state="review_ready",
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1}
    assert path.exists() and home.exists()
    assert "workspace_gc" not in manager._request_events(request_id)[-1]

    card["archived_at"] = "2026-07-16T00:00:00Z"
    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 1, "gc_skipped": 0}
    assert not path.exists() and not home.exists()
    assert manager._request_events(request_id)[-1]["workspace_gc_reason"] == (
        "disposed_task_status:archived"
    )


def test_pending_rework_predecessor_is_pinned_until_successor_claim(tmp_path, monkeypatch):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    request_id = "req-pinned-rework"
    card = _card()
    card.update({
        "status": "pending",
        "worker_status": "unclaimed",
        "rework_predecessor": {
            "schema_id": "aiworkhub.rework_predecessor.v1",
            "request_id": request_id,
        },
    })
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id=request_id,
        pid=2_147_483_075, pid_start_ticks=999_999_925,
        state="validation_failed",
    )

    result = manager._gc_finalized_workspaces()

    # S1 janitor C1: a pinned predecessor is sealed before release; one with no
    # hash-pinned bytes cannot be sealed, so it stays and is reported.
    assert result == {
        "gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1,
        "failures": [{
            "request_id": request_id,
            "task_id": card["task_id"],
            "reason": "rework_seal_failed:rework_predecessor_hashes_missing",
        }],
    }
    assert path.exists() and home.exists()
    assert "workspace_gc" not in manager._request_events(request_id)[-1]


def test_blocked_rework_predecessor_survives_failed_successor(tmp_path, monkeypatch):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    request_id = "req-pinned-rework-after-successor-failure"
    card = _card()
    card.update({
        "status": "blocked",
        "worker_status": "timed_out",
        "rework_predecessor": {
            "schema_id": "aiworkhub.rework_predecessor.v1",
            "request_id": request_id,
        },
    })
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id=request_id,
        pid=2_147_483_076, pid_start_ticks=999_999_926,
        state="validation_failed",
    )

    result = manager._gc_finalized_workspaces()

    assert result == {
        "gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1,
        "failures": [{
            "request_id": request_id,
            "task_id": card["task_id"],
            "reason": "rework_seal_failed:rework_predecessor_hashes_missing",
        }],
    }
    assert path.exists() and home.exists()
    assert "workspace_gc" not in manager._request_events(request_id)[-1]


def test_blocked_rework_predecessor_survives_overlay_failed_successor_cleanup_and_gc(
    tmp_path, monkeypatch
):
    """NF-2026-02384: a successor launch that fails inside rework-overlay
    materialization, followed by the successor cleanup and the finalized-
    workspace GC passes, leaves the blocked predecessor's workspace and its
    hash-pinned bytes intact, so recovery never needs
    ``clean_root_if_predecessor_missing``."""
    import shutil

    from aiworkhub import rework_overlay_packet, workspace_cleanup_retry
    from aiworkhub.successful_rework_recovery import candidate_entries

    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    predecessor_id = "req-nf02384-predecessor"
    successor_id = "req-nf02384-successor"
    inherited = b"predecessor work\n" * 64
    hashes = {"out/result.txt": hashlib.sha256(inherited).hexdigest()}
    card = _card()
    card.update({
        "status": "blocked",
        "worker_status": "worker_failed",
        "rework_predecessor": {
            "schema_id": "aiworkhub.rework_predecessor.v1",
            "request_id": predecessor_id,
            "task_id": card["task_id"],
            "claim_epoch": 1,
            "changed_path_hashes": hashes,
        },
    })
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id=predecessor_id,
        pid=2_147_483_090, pid_start_ticks=999_999_940,
        state="validation_failed",
    )
    (path / "out").mkdir()
    (path / "out" / "result.txt").write_bytes(inherited)

    # The successor launch fails inside overlay materialization (hash mismatch;
    # size no longer fails it).
    successor_path = tmp_path / "wtroot" / successor_id / "worktree"
    successor_home = successor_path.parent / "home"
    (successor_path / "out").mkdir(parents=True)
    successor_home.mkdir()
    (successor_path / "out" / "result.txt").write_bytes(b"drifted\n")
    successor = SimpleNamespace(
        request_id=successor_id,
        repo=tmp_path / "repo",
        path=successor_path,
        home=successor_home,
        inherited_rework_paths=("out/result.txt",),
        workspace_baseline={},
    )

    def no_packet(*_args):
        raise AssertionError("a failed overlay must not write a packet")

    with pytest.raises(
        worker_workspace.WorkspaceError, match="rework_overlay_hash_mismatch:out/result.txt"
    ):
        rework_overlay_packet.materialize_worker_rework_overlay(
            successor, card["task_id"], card,
            worker_workspace.materialize_rework_overlay, no_packet,
            worker_workspace.WorkspaceError,
            lambda _card, task_id, **_kwargs: task_id,
        )

    # The failed launch's cleanup removes only the successor's own tree.
    workspace_cleanup_retry.remove_request_workspace(
        tmp_path / "repo", successor_path, successor_home,
        admin_dir=lambda: None, remove=shutil.rmtree,
        error=worker_workspace.WorkspaceError,
    )
    assert not successor_path.parent.exists()
    assert path.exists() and home.exists()

    # The finalized-workspace GC passes that follow keep the pinned predecessor.
    for _ in range(2):
        result = manager._gc_finalized_workspaces()
        assert result["gc_cleaned"] == 0, result
        assert all(
            failure["reason"].startswith("rework_seal_failed:")
            for failure in result.get("failures", [])
        ), result
    assert path.exists() and home.exists()
    assert (path / "out" / "result.txt").read_bytes() == inherited
    assert "workspace_gc" not in manager._request_events(predecessor_id)[-1]
    # recover_blocked_rework re-reads exactly these hash-pinned bytes.
    assert [relative for relative, _ in candidate_entries(path, hashes)] == [
        "out/result.txt"
    ]


def test_current_review_request_is_preserved_but_older_attempt_is_gc_cleaned(tmp_path, monkeypatch):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    current_request = "req-current-review"
    older_request = "req-older-review"
    card = _card()
    card.update({
        "status": "review",
        "worker_status": "review",
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {"request_identity": {"request_id": current_request}},
        },
    })
    manager = _build_manager(tmp_path, card)
    current_path, current_home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id=current_request,
        pid=2_147_483_072, pid_start_ticks=999_999_922,
        state="review_ready",
    )
    older_path, older_home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id=older_request,
        pid=2_147_483_073, pid_start_ticks=999_999_923,
        state="validation_failed",
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 2, "gc_cleaned": 1, "gc_skipped": 1}
    assert current_path.exists() and current_home.exists()
    assert not older_path.exists() and not older_home.exists()
    assert manager._request_events(older_request)[-1]["workspace_gc_reason"] == (
        f"superseded_review_request:{current_request}"
    )


def test_readonly_validation_failure_without_hashes_keeps_primary_failure(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    request_id = "req-readonly-validation-failed"
    card = _card()
    card.update({
        "status": "review",
        "worker_status": "review",
        "allowed_writes": [],
    })
    primary_error = (
        "validation_required_aiworkhub_mcp_call_missing:"
        "worker_mcp_required_tools_missing:session_current_state,ai_memory,kb"
    )
    manager = _build_manager(tmp_path, card)
    path, home, metadata_path = _seed_gc_candidate(
        manager,
        tmp_path,
        card,
        request_id=request_id,
        pid=2_147_483_079,
        pid_start_ticks=999_999_929,
        state="validation_failed",
        error=primary_error,
    )
    # A real read-only worktree has no worker-created repository bytes.  The
    # isolated HOME may still contain runtime evidence.
    (path / "evidence.txt").unlink()
    workspace_payload = json.loads(metadata_path.read_text(encoding="utf-8"))["workspace"]
    card["terminal_review"] = {
        "substatus": "validation_failed",
        "evidence": {
            "request_identity": {
                "request_id": request_id,
                "task_id": card["task_id"],
                "runner": card["runner"],
            },
            "workspace": workspace_payload,
            "changed_paths": [],
            "error": primary_error,
        },
    }
    monkeypatch.setattr(
        process_launcher.task_engine,
        "mark_review_workspace_missing",
        lambda *_args, **_kwargs: pytest.fail(
            "read-only zero-diff validation failure must not be reclassified"
        ),
    )
    monkeypatch.setattr(
        process_launcher,
        "quarantine_review_workspace",
        lambda *_args, **_kwargs: pytest.fail(
            "read-only zero-diff validation failure must not be quarantined"
        ),
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1}
    assert path.exists() and home.exists()
    latest = manager._request_events(request_id)[-1]
    assert latest["state"] == "validation_failed"
    assert latest["error"] == primary_error
    assert "workspace_gc" not in latest


def test_writable_validation_failure_without_hashes_still_fails_closed(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    request_id = "req-writable-validation-failed"
    card = _card()
    card.update({"status": "review", "worker_status": "review"})
    manager = _build_manager(tmp_path, card)
    _, _, metadata_path = _seed_gc_candidate(
        manager,
        tmp_path,
        card,
        request_id=request_id,
        pid=2_147_483_080,
        pid_start_ticks=999_999_930,
        state="validation_failed",
    )
    workspace_payload = json.loads(metadata_path.read_text(encoding="utf-8"))["workspace"]
    card["terminal_review"] = {
        "substatus": "validation_failed",
        "evidence": {
            "request_identity": {"request_id": request_id},
            "workspace": workspace_payload,
            "changed_paths": [],
        },
    }
    workspace = worker_workspace.WorkerWorkspace.from_metadata(workspace_payload)

    assert manager._retained_review_workspace_integrity(
        card, request_id, workspace
    ) == (False, "review_workspace_hashes_missing")


def test_review_without_exact_request_identity_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "review", "worker_status": "review", "terminal_review": {}})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id="req-review-missing-identity",
        pid=2_147_483_074, pid_start_ticks=999_999_924,
        state="validation_failed",
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1}
    assert path.exists() and home.exists()


def test_retained_blocked_process_event_is_collected_once_task_finished(tmp_path, monkeypatch):
    """S1 janitor C1: every terminal process state is a GC candidate.

    ``blocked`` used to be excluded outright, so a blocked attempt that DID
    retain a workspace was kept forever. ``workspace_retained`` is the filter
    now: a launch rejection that retained nothing is still never scanned, and
    one that retained a workspace is collected under the ordinary guards."""
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id="req-blocked-never",
        pid=2_147_483_062, pid_start_ticks=999_999_912,
        state="blocked",
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 1, "gc_skipped": 0}
    assert not path.exists() and not home.exists()


@pytest.mark.parametrize("state", ["review_pending", "release_pending", "reconcile_pending"])
def test_finalization_pending_states_are_never_gc_candidates(tmp_path, monkeypatch, state):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id=f"req-{state}",
        pid=2_147_483_063, pid_start_ticks=999_999_913,
        state=state,
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 0, "gc_cleaned": 0, "gc_skipped": 0}
    assert path.exists() and home.exists()


def test_request_still_tracked_live_in_memory_is_preserved(tmp_path, monkeypatch):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id="req-live-in-memory",
        pid=2_147_483_064, pid_start_ticks=999_999_914,
        state="worker_failed",
    )
    fake_process = SimpleNamespace(poll=lambda: None)
    manager._live["req-live-in-memory"] = process_launcher._LiveProcess(
        request_id="req-live-in-memory",
        task_id=card["task_id"], runner=card["runner"], topic=card["topic"],
        adapter_id="claude_cli", model=None,
        process=fake_process,
        stdout_path=tmp_path / "o.log", stderr_path=tmp_path / "e.log",
        started_at="now", timeout_seconds=10, isolated=True,
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 0, "gc_cleaned": 0, "gc_skipped": 0}
    assert path.exists() and home.exists()


# --- PID reuse / start-tick protection ---------------------------------------


def test_live_process_with_matching_start_ticks_is_preserved(tmp_path, monkeypatch):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    proc = _spawn_sleeper()
    try:
        ticks = process_launcher._pid_start_ticks(proc.pid)
        path, home, _ = _seed_gc_candidate(
            manager, tmp_path, card,
            request_id="req-live-pid",
            pid=proc.pid, pid_start_ticks=ticks,
            state="worker_failed",
        )

        result = manager._gc_finalized_workspaces()

        assert result == {"gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1}
        assert path.exists() and home.exists()
    finally:
        _kill_if_alive(proc)


def test_live_process_with_unknown_start_ticks_is_not_proven_dead(tmp_path, monkeypatch):
    """Unlike ``_pid_matches`` (used for cancel/liveness, biased toward
    "still the same process"), GC uses the opposite fail-closed bias: an
    alive PID with NO recorded start ticks is not proof of death either."""
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    proc = _spawn_sleeper()
    try:
        path, home, _ = _seed_gc_candidate(
            manager, tmp_path, card,
            request_id="req-live-pid-no-ticks",
            pid=proc.pid, pid_start_ticks=None,
            state="worker_failed",
        )

        result = manager._gc_finalized_workspaces()

        assert result == {"gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1}
        assert path.exists() and home.exists()
    finally:
        _kill_if_alive(proc)


def test_pid_reused_with_mismatched_start_ticks_is_proven_dead_and_gc_cleaned(tmp_path, monkeypatch):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    proc = _spawn_sleeper()
    try:
        real_ticks = process_launcher._pid_start_ticks(proc.pid)
        path, home, _ = _seed_gc_candidate(
            manager, tmp_path, card,
            request_id="req-pid-reused",
            pid=proc.pid, pid_start_ticks=real_ticks + 1,
            state="worker_failed",
        )

        result = manager._gc_finalized_workspaces()

        assert result == {"gc_scanned": 1, "gc_cleaned": 1, "gc_skipped": 0}
        assert not path.exists() and not home.exists()
    finally:
        _kill_if_alive(proc)


# --- unsafe path rejection ----------------------------------------------------


def test_workspace_outside_configured_root_is_rejected_and_untouched(tmp_path, monkeypatch):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    _, _, metadata_path = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id="req-unsafe-path",
        pid=2_147_483_054, pid_start_ticks=999_999_915,
        state="validation_failed",
    )

    # Tamper the metadata to point outside the configured worktree root --
    # e.g. a stale/edited record, or an attempt to smuggle an arbitrary path
    # through the request.json.
    rogue_root = tmp_path / "definitely_not_the_worktree_root" / "req-unsafe-path"
    rogue_path = rogue_root / "worktree"
    rogue_home = rogue_root / "home"
    rogue_path.mkdir(parents=True)
    rogue_home.mkdir(parents=True)
    (rogue_path / "sensitive.txt").write_text("must-survive")
    payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    payload["workspace"]["path"] = str(rogue_path)
    payload["workspace"]["home"] = str(rogue_home)
    worker_workspace.write_json_0600(metadata_path, payload)

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1}
    assert rogue_path.exists() and rogue_home.exists()
    assert (rogue_path / "sensitive.txt").exists()


def test_assert_gc_safe_workspace_shape_rejects_a_home_worktree_swap(tmp_path, monkeypatch):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    root = worker_workspace.configured_worktree_root()
    request_id = "req-swap-shape"
    path = root / request_id / "worktree"
    home = root / request_id / "home"
    with pytest.raises(worker_workspace.WorkspaceError):
        # home/worktree swapped -- an exact-shape mismatch even though both
        # paths are under the correct root and request_id.
        worker_workspace.assert_gc_safe_workspace_shape(request_id, home, path)


def test_assert_gc_safe_workspace_shape_accepts_legacy_temp_root_for_upgrade_gc(
    tmp_path, monkeypatch
):
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    monkeypatch.setattr(worker_workspace.tempfile, "gettempdir", lambda: str(tmp_path))
    request_id = "req-legacy-upgrade"
    legacy_root = tmp_path / "aiworkhub-worktrees"
    path = legacy_root / request_id / "worktree"
    home = legacy_root / request_id / "home"

    assert (
        worker_workspace.assert_gc_safe_workspace_shape(request_id, path, home)
        == legacy_root.resolve()
    )


def test_assert_gc_safe_workspace_shape_accepts_legacy_namespaced_root_for_upgrade_gc(
    tmp_path, monkeypatch
):
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    monkeypatch.setattr(worker_workspace.tempfile, "gettempdir", lambda: str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    digest = hashlib.sha256(
        os.path.normcase(str(repo.resolve())).encode("utf-8")
    ).hexdigest()[:16]
    namespaced_root = tmp_path / "aiworkhub-worktrees" / digest
    request_id = "req-legacy-namespaced"
    path = namespaced_root / request_id / "worktree"
    home = namespaced_root / request_id / "home"

    assert (
        worker_workspace.assert_gc_safe_workspace_shape(
            request_id, path, home, repo=repo
        )
        == namespaced_root.resolve()
    )


def test_assert_gc_safe_workspace_shape_rejects_legacy_namespaced_root_for_another_repo(
    tmp_path, monkeypatch
):
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    monkeypatch.setattr(worker_workspace.tempfile, "gettempdir", lambda: str(tmp_path))
    repo = tmp_path / "repo"
    other_repo = tmp_path / "other-repo"
    repo.mkdir()
    other_repo.mkdir()
    other_digest = hashlib.sha256(
        os.path.normcase(str(other_repo.resolve())).encode("utf-8")
    ).hexdigest()[:16]
    other_namespaced_root = tmp_path / "aiworkhub-worktrees" / other_digest
    request_id = "req-legacy-foreign-namespace"
    path = other_namespaced_root / request_id / "worktree"
    home = other_namespaced_root / request_id / "home"

    with pytest.raises(
        worker_workspace.WorkspaceError, match="gc_workspace_shape_mismatch"
    ):
        worker_workspace.assert_gc_safe_workspace_shape(
            request_id, path, home, repo=repo
        )


def test_assert_gc_safe_workspace_shape_accepts_repo_owned_root_despite_runtime_env(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(worker_workspace.RUNTIME_ROOT_ENV, str(tmp_path / "elsewhere-runtime"))
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    root = repo / ".aiworkhub" / "runtime" / "worktrees"
    request_id = "req-repo-owned-root"
    path = root / request_id / "worktree"
    home = root / request_id / "home"

    accepted = worker_workspace.assert_gc_safe_workspace_shape(
        request_id, path, home, repo=repo
    )
    assert accepted == root.resolve(strict=False)


def test_assert_gc_safe_workspace_shape_repo_owned_root_still_requires_repo(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(worker_workspace.RUNTIME_ROOT_ENV, str(tmp_path / "elsewhere-runtime"))
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.setattr(worker_workspace.tempfile, "gettempdir", lambda: str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    root = repo / ".aiworkhub" / "runtime" / "worktrees"
    request_id = "req-repo-owned-root"
    path = root / request_id / "worktree"
    home = root / request_id / "home"

    with pytest.raises(
        worker_workspace.WorkspaceError, match="gc_workspace_shape_mismatch"
    ):
        worker_workspace.assert_gc_safe_workspace_shape(request_id, path, home)


def test_assert_gc_safe_workspace_shape_repo_owned_root_rejects_swap_and_foreign_request(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(worker_workspace.RUNTIME_ROOT_ENV, str(tmp_path / "elsewhere-runtime"))
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    root = repo / ".aiworkhub" / "runtime" / "worktrees"
    request_id = "req-repo-owned-root"
    path = root / request_id / "worktree"
    home = root / request_id / "home"

    with pytest.raises(
        worker_workspace.WorkspaceError, match="gc_workspace_shape_mismatch"
    ):
        # home/worktree swapped -- exact-shape mismatch under the repo root too.
        worker_workspace.assert_gc_safe_workspace_shape(
            request_id, home, path, repo=repo
        )
    with pytest.raises(
        worker_workspace.WorkspaceError, match="gc_workspace_shape_mismatch"
    ):
        # a foreign request id under the repo-owned root is still rejected.
        worker_workspace.assert_gc_safe_workspace_shape(
            request_id,
            root / "some-other-request" / "worktree",
            root / "some-other-request" / "home",
            repo=repo,
        )


def test_assert_gc_safe_workspace_shape_rejects_legacy_namespaced_root_request_id_mismatch(
    tmp_path, monkeypatch
):
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    monkeypatch.setattr(worker_workspace.tempfile, "gettempdir", lambda: str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    digest = hashlib.sha256(
        os.path.normcase(str(repo.resolve())).encode("utf-8")
    ).hexdigest()[:16]
    namespaced_root = tmp_path / "aiworkhub-worktrees" / digest
    request_id = "req-legacy-namespaced-mismatch"
    path = namespaced_root / "some-other-request" / "worktree"
    home = namespaced_root / "some-other-request" / "home"

    with pytest.raises(
        worker_workspace.WorkspaceError, match="gc_workspace_shape_mismatch"
    ):
        worker_workspace.assert_gc_safe_workspace_shape(
            request_id, path, home, repo=repo
        )


def test_assert_gc_safe_workspace_shape_rejects_legacy_namespaced_root_without_repo(
    tmp_path, monkeypatch
):
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    monkeypatch.setattr(worker_workspace.tempfile, "gettempdir", lambda: str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    digest = hashlib.sha256(
        os.path.normcase(str(repo.resolve())).encode("utf-8")
    ).hexdigest()[:16]
    namespaced_root = tmp_path / "aiworkhub-worktrees" / digest
    request_id = "req-legacy-namespaced-no-repo"
    path = namespaced_root / request_id / "worktree"
    home = namespaced_root / request_id / "home"

    with pytest.raises(
        worker_workspace.WorkspaceError, match="gc_workspace_shape_mismatch"
    ):
        worker_workspace.assert_gc_safe_workspace_shape(request_id, path, home)


def test_assert_gc_safe_workspace_shape_uses_explicit_repo_not_foreign_cwd(
    tmp_path, monkeypatch
):
    monkeypatch.delenv(worker_workspace.WORKTREE_ROOT_ENV, raising=False)
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    monkeypatch.delenv("AIWORKHUB_REPO_ROOT", raising=False)
    monkeypatch.delenv("AIWORKHUB_REPO", raising=False)
    repo = tmp_path / "current-repo"
    foreign = tmp_path / "foreign-repo"
    (repo / ".aiworkhub").mkdir(parents=True)
    foreign.mkdir()
    monkeypatch.chdir(foreign)
    request_id = "req-explicit-repo"
    root = worker_workspace.configured_worktree_root(repo)
    path = root / request_id / "worktree"
    home = root / request_id / "home"

    assert (
        worker_workspace.assert_gc_safe_workspace_shape(
            request_id, path, home, repo=repo
        )
        == root
    )


# --- missing directory idempotence -------------------------------------------


def test_missing_workspace_directories_are_idempotent_gc_success(tmp_path, monkeypatch):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id="req-already-gone",
        pid=2_147_483_055, pid_start_ticks=999_999_916,
        state="scope_rejected",
        create_dirs=False,
    )
    assert not path.exists() and not home.exists()

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 1, "gc_skipped": 0}
    latest = manager._request_events("req-already-gone")[-1]
    assert latest["workspace_gc"] is True

    # Calling it again must remain a pure no-op (workspace_retained is False now).
    result2 = manager._gc_finalized_workspaces()
    assert result2 == {"gc_scanned": 0, "gc_cleaned": 0, "gc_skipped": 0}


def test_missing_current_review_workspace_is_blocked_and_no_longer_claimed_retained(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    request_id = "req-current-review-gone"
    card = _card()
    card.update({"status": "review", "worker_status": "review"})
    manager = _build_manager(tmp_path, card)
    path, home, metadata_path = _seed_gc_candidate(
        manager,
        tmp_path,
        card,
        request_id=request_id,
        pid=2_147_483_077,
        pid_start_ticks=999_999_927,
        state="review_ready",
        create_dirs=False,
    )
    workspace_payload = json.loads(metadata_path.read_text(encoding="utf-8"))["workspace"]
    card["terminal_review"] = {
        "substatus": "review_ready",
        "evidence": {
            "request_identity": {
                "request_id": request_id,
                "task_id": card["task_id"],
                "runner": card["runner"],
            },
            "workspace": workspace_payload,
            "changed_paths": [],
            "changed_path_hashes": {},
        },
    }
    transitions: list[dict] = []

    def mark_missing(repo, task_id, runner, exact_request_id, *, reason):
        transitions.append({
            "repo": repo,
            "task_id": task_id,
            "runner": runner,
            "request_id": exact_request_id,
            "reason": reason,
        })
        card.update(status="blocked", worker_status="finalize_failed", claimed_by=None)
        return {"ok": True, "callback_enqueued": True}

    monkeypatch.setattr(
        process_launcher.task_engine, "mark_review_workspace_missing", mark_missing
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 1, "gc_skipped": 0}
    assert transitions == [{
        "repo": (tmp_path / "repo").resolve(),
        "task_id": card["task_id"],
        "runner": card["runner"],
        "request_id": request_id,
        "reason": "review_workspace_missing",
    }]
    latest = manager._request_events(request_id)[-1]
    assert latest["state"] == "finalize_failed"
    assert latest["workspace_retained"] is False
    assert latest["workspace_gc_reason"] == "review_workspace_missing"
    assert not path.exists() and not home.exists()


def test_missing_current_review_cleanup_failure_stays_truthfully_retained_for_retry(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    request_id = "req-current-review-cleanup-retry"
    card = _card()
    card.update({"status": "review", "worker_status": "review"})
    manager = _build_manager(tmp_path, card)
    _, _, metadata_path = _seed_gc_candidate(
        manager,
        tmp_path,
        card,
        request_id=request_id,
        pid=2_147_483_078,
        pid_start_ticks=999_999_928,
        state="review_ready",
        create_dirs=False,
    )
    workspace_payload = json.loads(metadata_path.read_text(encoding="utf-8"))["workspace"]
    card["terminal_review"] = {
        "substatus": "review_ready",
        "evidence": {
            "request_identity": {"request_id": request_id},
            "workspace": workspace_payload,
            "changed_paths": [],
            "changed_path_hashes": {},
        },
    }

    def mark_missing(*_args, **_kwargs):
        card.update(status="blocked", worker_status="finalize_failed", claimed_by=None)
        return {"ok": True, "callback_enqueued": True}

    monkeypatch.setattr(
        process_launcher.task_engine, "mark_review_workspace_missing", mark_missing
    )
    monkeypatch.setattr(
        process_launcher,
        "cleanup_workspace",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            worker_workspace.WorkspaceError("busy")
        ),
    )

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1}
    latest = manager._request_events(request_id)[-1]
    assert latest["state"] == "finalize_failed"
    assert latest["workspace_retained"] is True
    assert latest["workspace_gc"] is False
    assert latest["error"] == "retained_workspace_cleanup_failed:busy"


# --- fail-closed on ambiguity -------------------------------------------------


@pytest.mark.parametrize(
    "status,worker_status,claimed_by,reclaimed",
    [
        # NF-2026-02063: a disposed card's dead workspace is reclaimed even
        # when its metadata file is gone ...
        ("finished", "done", "", True),
        # ... while an undisposed card still fails closed.
        ("processing", "in_progress", "claude_worker_b512", False),
    ],
)
def test_missing_metadata_file_reclaims_only_a_disposed_card(
    tmp_path, monkeypatch, status, worker_status, claimed_by, reclaimed
):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": status, "worker_status": worker_status, "claimed_by": claimed_by})
    manager = _build_manager(tmp_path, card)
    path, home, metadata_path = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id="req-no-metadata",
        pid=2_147_483_065, pid_start_ticks=999_999_917,
        state="worker_failed",
    )
    metadata_path.unlink()

    result = manager._gc_finalized_workspaces()

    if reclaimed:
        assert result == {"gc_scanned": 1, "gc_cleaned": 1, "gc_skipped": 0}
        assert not path.exists() and not home.exists()
    else:
        assert result == {"gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1}
        assert path.exists() and home.exists()


def test_task_lookup_failure_fails_closed_and_preserves_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id="req-lookup-fails",
        pid=2_147_483_066, pid_start_ticks=999_999_918,
        state="worker_failed",
    )
    manager._show_task = lambda task_id: {"returncode": 1, "stdout": "", "stderr": "boom"}

    result = manager._gc_finalized_workspaces()

    assert result == {"gc_scanned": 1, "gc_cleaned": 0, "gc_skipped": 1}
    assert path.exists() and home.exists()


# --- unchanged callback / review lifecycle -----------------------------------


def test_gc_never_invokes_review_or_release_callbacks_and_leaves_task_card_untouched(tmp_path, monkeypatch):
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    calls: list[tuple] = []
    monkeypatch.setattr(
        process_launcher.core, "mark_review",
        lambda *a, **k: calls.append(("mark_review", a, k)),
    )
    monkeypatch.setattr(
        process_launcher.core, "release_launch",
        lambda *a, **k: calls.append(("release_launch", a, k)),
    )
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id="req-no-callback",
        pid=2_147_483_056, pid_start_ticks=999_999_919,
        state="promotion_conflict",
    )
    before = dict(card)

    result = manager._gc_finalized_workspaces()

    assert result["gc_cleaned"] == 1
    assert not path.exists() and not home.exists()
    assert calls == []
    assert card == before


def test_reconcile_wires_gc_into_the_existing_reconciliation_entry_point(tmp_path, monkeypatch):
    """The one required integration point: ``task_reconciler.py``'s scan
    loop calls ``ProcessManager.reconcile()`` on an interval -- GC must ride
    that SAME call, not a separate cron/daemon."""
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    manager = _build_manager(tmp_path, card)
    path, home, _ = _seed_gc_candidate(
        manager, tmp_path, card,
        request_id="req-via-reconcile",
        pid=2_147_483_057, pid_start_ticks=999_999_920,
        state="timed_out",
    )

    result = manager.reconcile()

    assert result["ok"] is True
    assert result["gc_cleaned"] == 1
    assert not path.exists() and not home.exists()
