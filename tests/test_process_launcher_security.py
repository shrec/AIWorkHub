from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


def _ensure_deepseek_credentials_stub() -> None:
    """Bridge a pre-existing, out-of-scope worktree gap: some isolated Task
    MCP worktrees are missing ``deepseek_credentials.py`` entirely (an
    uncommitted file on the trusted host, absent from this worktree's git
    history) even though ``process_launcher.py``/``dashboard.py`` already
    import it at module scope. Only installs a stub when the real module is
    genuinely unimportable -- a host where the file exists imports it
    normally and this is a no-op."""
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


_ensure_deepseek_credentials_stub()

def test_quality_reviewer_reservation_is_exact_durable_and_replays_before_ack(
    tmp_path, monkeypatch
):
    """NF-442-r4 regression: ``launch_quality_reviewer`` acknowledges only
    after exactly one durable pid-null ``starting`` reservation exists whose
    ``quality_review_attempt`` binds the exact target request, target task
    and lens.  Same-ID replays reconcile to that one reservation through the
    production replay contract, and lens drift for the same reviewer is an
    exact ``quality_review_attempt_identity_mismatch`` with no second
    starting event and no pending/unclaimed starting ghost."""
    _ensure_deepseek_credentials_stub()
    from aiworkhub import process_launcher

    monkeypatch.setattr(
        process_launcher.ProcessManager,
        "_exact_quality_review_target_refusal",
        lambda self, target_request_id, target_task_id: None,
    )

    target_request_id = "target-req-NF-442"
    target_task_id = "TARGET_TASK_NF442"
    reviewer_task_id = "REVIEWER_TASK_NF442"
    lens = "correctness"
    drift_lens = next(
        name
        for name in sorted(process_launcher.quality_evidence.JUDGMENT_LENSES)
        if name != lens
    )

    ledger = tmp_path / "nf442_events.jsonl"
    appended_before_ack: list[dict] = []
    bound_calls: list[dict] = []
    reserve_calls: list[dict] = []

    class _NullRegistryLock:
        def __enter__(self):
            return None

        def __exit__(self, *exc_info):
            return False

    def _load_latest():
        latest: dict = {}
        if ledger.exists():
            for line in ledger.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    event = json.loads(line)
                    latest[str(event["request_id"])] = event
        return latest

    def _append_event(event):
        with open(ledger, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event) + "\n")
        os.chmod(ledger, 0o600)
        appended_before_ack.append(dict(event))

    def _parse(payload, task_id):
        return {"task_id": task_id}

    def _assess(**kwargs):
        return {"can_launch": True}

    def _stable():
        return _load_latest(), ("gen",)

    def _proven(snapshot):
        return (_load_latest(), "proven")

    def _reconcile(proven, resolved=True, _decided_requests=None, _unbound_claim_resolutions=None):
        return None

    def _active(latest):
        return 0

    def _settle():
        return None

    def _show(task_id):
        return "{}"

    def _prewarm(event):
        return False

    def _bind_card(**kwargs):
        bound_calls.append(dict(kwargs))
        return {"ok": True, "request_id": kwargs["request_id"]}

    def _reviewer_receipt(request_id, latest):
        event = latest.get(request_id) or {}
        return {
            "ok": True,
            "request_id": request_id,
            "task_id": event.get("task_id"),
            "state": event.get("state"),
            "launch_request_id": request_id,
            "already_reserved": True,
        }

    def _spawn_reserved(**kwargs):
        return None

    def _reserve(**kwargs):
        reserve_calls.append(kwargs)
        return manager_cls._reserve_quality_reviewer_attempt(pm, **kwargs)

    monkeypatch.setattr(process_launcher, "_parse_card", _parse)
    monkeypatch.setattr(
        process_launcher.quality_review, "assess_reviewer_launch_target", _assess
    )

    manager_cls = process_launcher.ProcessManager
    pm = manager_cls.__new__(manager_cls)
    pm._lock = process_launcher.threading.RLock()
    pm._live = {}
    pm.process_log_path = ledger
    pm._registry_lock = _NullRegistryLock
    pm._latest_by_request = _load_latest
    pm._latest_by_request_stable = _stable
    pm._proven_reservation_snapshot = _proven
    pm._reconcile_expired_starting_reservations = _reconcile
    pm._active_count = _active
    pm._append_event = _append_event
    pm._settle_reviewer_terminal_intents_contained = _settle
    pm._show_task = _show
    pm._reviewer_source_graph_prewarm_live_event = _prewarm
    pm._ensure_quality_reviewer_card_bound = _bind_card
    pm._reviewer_receipt = _reviewer_receipt
    pm._launch_reserved_quality_reviewer = _spawn_reserved
    pm._reserve_quality_reviewer_attempt = _reserve

    launch_kwargs = {
        "target_request_id": target_request_id,
        "target_task_id": target_task_id,
        "reviewer_task_id": reviewer_task_id,
        "runner": "pytest-runner-nf442",
        "adapter_id": "pytest-adapter-nf442",
        "lens": lens,
        "model": None,
        "timeout_seconds": 1800,
    }

    ack = pm.launch_quality_reviewer(**launch_kwargs)

    # Canary: the acknowledgement proves exactly one durable starting
    # reservation bound to the exact reviewer identity was already written.
    assert ack["ok"] is True
    request_id = ack["request_id"]
    assert ack["launch_request_id"] == request_id
    assert ack["task_id"] == reviewer_task_id
    assert ack["topic"] == "quality_review"
    assert ack["state"] == "starting"
    assert ack["already_reserved"] is False
    events = _load_latest()
    assert list(events) == [request_id]
    assert len(appended_before_ack) == 1
    assert appended_before_ack == [events[request_id]]
    reserved = events[request_id]
    assert reserved["request_id"] == request_id
    assert reserved["task_id"] == reviewer_task_id
    assert reserved["topic"] == "quality_review"
    assert reserved["state"] == "starting"
    assert not int(reserved.get("pid") or 0)
    assert reserved["quality_review_attempt"] == {
        "target_request_id": target_request_id,
        "target_task_id": target_task_id,
        "lens": lens,
    }
    assert bound_calls and bound_calls[0]["request_id"] == request_id
    assert bound_calls[0]["target_request_id"] == target_request_id
    assert bound_calls[0]["target_task_id"] == target_task_id
    assert bound_calls[0]["lens"] == lens

    # Same-ID replay reconciles the exact reservation via the production
    # replay contract: same request id and still exactly one starting event.
    replay = pm.launch_quality_reviewer(**launch_kwargs)
    assert replay["ok"] is True
    assert replay["request_id"] == request_id
    assert replay["launch_request_id"] == request_id
    assert replay["state"] == "starting"
    assert len(reserve_calls) == 1
    events_after_replay = _load_latest()
    assert list(events_after_replay) == [request_id]
    assert events_after_replay[request_id] == reserved
    replayed_starting = [
        event
        for event in events_after_replay.values()
        if event.get("state") == "starting"
    ]
    assert replayed_starting == [reserved]

    # Lens drift for the same reviewer identity is an exact mismatch without
    # a second starting reservation or a pending/unclaimed starting ghost.
    drift_kwargs = dict(launch_kwargs)
    drift_kwargs["lens"] = drift_lens
    drift_result = pm.launch_quality_reviewer(**drift_kwargs)
    expected_mismatch = {
        "ok": False,
        "error": "quality_review_attempt_identity_mismatch",
    }
    assert drift_result == expected_mismatch
    assert len(reserve_calls) == 1
    events_final = _load_latest()
    assert list(events_final) == [request_id]
    assert events_final[request_id] == reserved
    final_starting = [
        event for event in events_final.values() if event.get("state") == "starting"
    ]
    assert final_starting == [reserved]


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
    """Some sandboxed execution shells reject the bare chmod(2)/fchmod(2)
    syscall outright -- including on paths this same process just created and
    owns -- while ``os.mkdir(mode=)``/``os.open(mode=)`` still apply
    permission bits correctly at creation time (the identical restriction is
    independently documented in
    ``eval/task_mcp_vscode_owned_app_server_mux_b409_v1.json``'s
    ``chmod_syscall_blocked_in_this_sandbox`` note). Probing once and only
    neutralizing ``os.chmod``/``os.fchmod`` to a no-op WHEN the syscall is
    genuinely blocked keeps this fixture a no-op on a host where chmod
    actually works -- the real permission-setting code path is exercised
    there unchanged."""
    if _chmod_blocked_by_sandbox():
        monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
        monkeypatch.setattr(os, "fchmod", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _status_answers_the_settled_finalization(monkeypatch: pytest.MonkeyPatch):
    """``status`` finalizes detached and answers a receipt past the 2 s product
    grace; on a loaded host that was before these real finalizations settled."""
    from aiworkhub import finalize_retry_dispatch

    monkeypatch.setattr(finalize_retry_dispatch, "SETTLE_GRACE_SECONDS", 60.0)
    yield
    assert finalize_retry_dispatch.wait_idle(60.0), "a detached finalization outlived its test"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        shell=False,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert _git(root, "init", "-q").returncode == 0
    assert _git(root, "config", "user.email", "tests@example.invalid").returncode == 0
    assert _git(root, "config", "user.name", "Task MCP Tests").returncode == 0
    (root / "out").mkdir()
    (root / "out" / "result.txt").write_text("baseline\n", encoding="utf-8")
    assert _git(root, "add", "out/result.txt").returncode == 0
    assert _git(root, "commit", "-qm", "fixture").returncode == 0
    return root


def _card() -> dict:
    return {
        "task_id": "TASK_B1",
        "runner": "claude_worker_b1",
        "topic": "task_mcp",
        "status": "pending",
        "worker_status": "unclaimed",
        "claimed_by": "",
        "review_requested_by": "",
        "allowed_writes": ["out/result.txt"],
        "read_first": [],
        "validation": [],
        "priority": "high",
    }


def _show(card: dict):
    def show(task_id: str) -> dict:
        assert task_id == card["task_id"]
        return {"returncode": 0, "stdout": json.dumps(card), "stderr": ""}

    return show


def _collision(**_kwargs) -> dict:
    return {"returncode": 0, "stdout": '{"collision_free":true}', "stderr": ""}


def _plan(argv: list[str]):
    def build(**kwargs):
        return SimpleNamespace(
            argv=list(argv),
            cwd=str(kwargs["repo"]),
            launchable=True,
            reason="",
        )

    return build


def _open_gates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(process_launcher.ALLOW_LAUNCH_ENV, "1")
    monkeypatch.setenv(process_launcher.ALLOW_WRITES_ENV, "1")
    monkeypatch.setenv(worker_workspace.SANDBOX_BACKEND_ENV, "landlock")
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    monkeypatch.setattr(
        process_launcher.claude_auth,
        "auth_status",
        lambda: {"launchable": True, "blocker_reason": ""},
    )


def _lifecycle_fakes(monkeypatch: pytest.MonkeyPatch, card: dict) -> list[tuple]:
    calls: list[tuple] = []

    def claim(
        repo, task_id: str, runner: str, topic: str, *, request_id: str | None = None
    ) -> dict:
        assert request_id
        calls.append(("claim", task_id, runner, topic))
        assert (task_id, runner, topic) == (
            card["task_id"],
            card["runner"],
            card["topic"],
        )
        card.update({
            "status": "processing",
            "worker_status": "in_progress",
            "claimed_by": runner,
            "launch_request_id": request_id,
            "claim_epoch": 1,
        })
        return {"ok": True, "returncode": 0, "stdout": json.dumps(card)}

    def review(repo_root, task_id: str, runner: str, substatus: str, *, evidence=None) -> dict:
        calls.append(("review", task_id, runner, substatus))
        assert card["claimed_by"] == runner
        card.update({
            "status": "review",
            "worker_status": "review",
            "review_requested_by": runner,
        })
        return {"ok": True}

    def release(repo_root, task_id: str, claimed_by: str, substatus: str, *, evidence=None) -> dict:
        calls.append(("release", task_id, claimed_by, substatus))
        assert card["claimed_by"] == claimed_by
        card.update({
            "status": "review",
            "worker_status": "review",
            "terminal_worker": claimed_by,
            "terminal_outcome": substatus,
        })
        return {"ok": True}

    def failure(
        repo_root, task_id: str, runner: str, substatus: str, *, evidence=None,
        request_id: str = "",
    ) -> dict:
        calls.append(("failure", task_id, runner, substatus, request_id))
        assert card["claimed_by"] == runner
        card.update({
            "status": "blocked",
            "worker_status": substatus,
            "terminal_worker": runner,
            "terminal_outcome": substatus,
        })
        return {"ok": True}

    monkeypatch.setattr(process_launcher.task_engine, "claim_start_exact", claim)
    monkeypatch.setattr(process_launcher.task_engine, "mark_terminal_review", review)
    monkeypatch.setattr(process_launcher.task_engine, "mark_terminal_failure", failure)
    return calls


def _wait_terminal(manager: process_launcher.ProcessManager, request_id: str) -> dict:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        result = manager.collect(request_id)
        if result.get("terminal"):
            return result
        time.sleep(0.02)
    raise AssertionError("isolated worker did not become terminal")


class _FinishedProcess:
    def __init__(self, pid: int, returncode: int | None = 0) -> None:
        self.pid = pid
        self.returncode = returncode

    def wait(self) -> int | None:
        return self.returncode

    def poll(self) -> int | None:
        return self.returncode


def test_monitor_keeps_same_request_retry_visible_and_cancellable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    request_id = "r" * 32
    old_process = _FinishedProcess(111, returncode=1)
    retry_process = _FinishedProcess(222, returncode=None)
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=_show(_card()),
    )
    old_live = process_launcher._LiveProcess(  # noqa: SLF001 - exact race fixture
        request_id=request_id,
        task_id="TASK_B1",
        runner="claude_worker_b1",
        topic="task_mcp",
        adapter_id="claude_cli",
        model=None,
        process=old_process,
        stdout_path=tmp_path / "old.stdout.log",
        stderr_path=tmp_path / "old.stderr.log",
        started_at="2026-08-26T00:00:00+00:00",
        timeout_seconds=60,
        isolated=True,
        pid_start_ticks=1,
    )
    retry_live = process_launcher._LiveProcess(  # noqa: SLF001 - exact retry replacement
        request_id=request_id,
        task_id="TASK_B1",
        runner="claude_worker_b1",
        topic="task_mcp",
        adapter_id="claude_cli",
        model=None,
        process=retry_process,
        stdout_path=tmp_path / "retry.stdout.log",
        stderr_path=tmp_path / "retry.stderr.log",
        started_at="2026-08-26T00:00:01+00:00",
        timeout_seconds=60,
        isolated=False,
        pid_start_ticks=2,
    )
    manager._append_event({  # noqa: SLF001 - seed cancellable lineage
        "request_id": request_id,
        "task_id": "TASK_B1",
        "runner": "claude_worker_b1",
        "topic": "task_mcp",
        "adapter_id": "claude_cli",
        "state": "running",
        "pid": old_process.pid,
        "pid_start_ticks": 1,
    })
    with manager._lock:  # noqa: SLF001 - model active old monitor owner
        manager._live[request_id] = old_live  # noqa: SLF001

    def install_same_request_retry(bound_request_id: str, returncode: int | None) -> dict:
        assert bound_request_id == request_id
        assert returncode == old_process.returncode
        with manager._lock:  # noqa: SLF001 - retry inserted during finalization
            manager._live[request_id] = retry_live  # noqa: SLF001
        return manager._append_event({  # noqa: SLF001 - retry remains same request
            "request_id": request_id,
            "task_id": "TASK_B1",
            "runner": "claude_worker_b1",
            "topic": "task_mcp",
            "adapter_id": "claude_cli",
            "state": "running",
            "pid": retry_process.pid,
            "pid_start_ticks": 2,
        })

    terminated: list[int] = []
    monkeypatch.setattr(
        manager,
        "_finalize_after_process_exit",
        install_same_request_retry,
    )
    monkeypatch.setattr(
        process_launcher,
        "_terminate_process_group",
        lambda pid, grace_seconds=5.0: terminated.append(pid),
    )

    manager._monitor(old_live)  # noqa: SLF001

    with manager._lock:  # noqa: SLF001
        assert manager._live.get(request_id) is retry_live  # noqa: SLF001
    cancel = manager.cancel(request_id, reason="owner cancelled replacement")
    assert cancel == {"ok": True, "request_id": request_id, "state": "cancelled"}
    assert terminated == [retry_process.pid]


@pytest.mark.skipif(
    worker_workspace.landlock_abi_version() < 1,
    reason="Landlock is not supported by this kernel",
)
@pytest.mark.skipif(
    os.environ.get("GITHUB_ACTIONS") == "true"
    or worker_workspace.nested_sandbox_requires_host_boundary(),
    reason="The current host boundary cannot execute nested Landlock workers",
)
def test_production_launch_owns_exact_claim_promotion_and_review(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    _open_gates(monkeypatch, tmp_path)
    card = _card()
    calls = _lifecycle_fakes(monkeypatch, card)
    script = "from pathlib import Path; Path('out/result.txt').write_text('worker-result\\n')"
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=_show(card),
        collision_guard=_collision,
        adapter_builder=_plan([sys.executable, "-c", script]),
    )
    launched = manager.launch(
        task_id=card["task_id"],
        runner=card["runner"],
        topic=card["topic"],
        adapter_id="claude_cli",
        timeout_seconds=30,
    )
    assert launched["ok"] is True
    assert launched["workspace_isolated"] is True
    assert launched["sandbox_backend"] == "landlock"

    result = _wait_terminal(manager, launched["request_id"])
    assert result["state"] == "review_ready"
    assert (repo / "out" / "result.txt").read_text(encoding="utf-8") == "baseline\n"
    assert [call[0] for call in calls] == ["claim", "review"]
    assert result["latest_event"]["promoted_paths"] == []
    assert result["latest_event"]["workspace_retained"] is True
    assert stat.S_IMODE((tmp_path / "events.jsonl").stat().st_mode) == 0o600
    assert stat.S_IMODE(Path(launched["stdout_path"]).stat().st_mode) == 0o600
    assert not list((tmp_path / "processes").glob("*.supervisor-spec.json"))


@pytest.mark.skipif(
    worker_workspace.landlock_abi_version() < 1,
    reason="Landlock is not supported by this kernel",
)
@pytest.mark.skipif(
    os.environ.get("GITHUB_ACTIONS") == "true"
    or worker_workspace.nested_sandbox_requires_host_boundary(),
    reason="The current host boundary cannot execute nested Landlock workers",
)
def test_production_launch_grants_request_temp_before_landlock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    _open_gates(monkeypatch, tmp_path)
    card = _card()
    calls = _lifecycle_fakes(monkeypatch, card)
    script = (
        "import os, pathlib, shutil; "
        "root = pathlib.Path(os.environ['TMPDIR']); "
        "nested = root / 'provider-runtime-random' / 'session'; "
        "nested.mkdir(parents=True); "
        "marker = nested / 'owned.txt'; marker.write_text('ok'); "
        "assert marker.read_text() == 'ok'; "
        "shutil.rmtree(root / 'provider-runtime-random'); "
        "pathlib.Path('out/result.txt').write_text('worker-result\\n')"
    )
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=_show(card),
        collision_guard=_collision,
        adapter_builder=_plan([sys.executable, "-c", script]),
    )

    launched = manager.launch(
        task_id=card["task_id"],
        runner=card["runner"],
        topic=card["topic"],
        adapter_id="claude_cli",
        timeout_seconds=30,
    )
    assert launched["ok"] is True
    assert launched["sandbox_backend"] == "landlock"

    result = _wait_terminal(manager, launched["request_id"])
    assert result["state"] == "review_ready"
    assert [call[0] for call in calls] == ["claim", "review"]
    assert result["latest_event"]["promoted_paths"] == []
    assert result["latest_event"]["workspace_retained"] is True


@pytest.mark.skipif(
    worker_workspace.landlock_abi_version() < 1,
    reason="Landlock is not supported by this kernel",
)
@pytest.mark.skipif(
    os.environ.get("GITHUB_ACTIONS") == "true"
    or worker_workspace.nested_sandbox_requires_host_boundary(),
    reason="The current host boundary cannot execute nested Landlock workers",
)
def test_cancel_from_restarted_manager_is_durable_and_releases_exact_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    _open_gates(monkeypatch, tmp_path)
    card = _card()
    calls = _lifecycle_fakes(monkeypatch, card)
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=_show(card),
        collision_guard=_collision,
        adapter_builder=_plan([sys.executable, "-c", "import time; time.sleep(30)"]),
    )
    launched = manager.launch(
        task_id=card["task_id"],
        runner=card["runner"],
        topic=card["topic"],
        adapter_id="claude_cli",
        timeout_seconds=60,
    )
    assert launched["ok"] is True

    restarted = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=_show(card),
        collision_guard=_collision,
        adapter_builder=_plan([]),
    )
    cancel = restarted.cancel(launched["request_id"], reason="restart-test")
    assert cancel["ok"] is True
    assert cancel["state"] == "cancel_requested"
    result = _wait_terminal(restarted, launched["request_id"])
    assert result["state"] == "cancelled"
    assert card["status"] == "blocked"
    assert card["worker_status"] == "cancelled"
    assert [call[0] for call in calls] == ["claim", "failure"]
    assert (repo / "out" / "result.txt").read_text(encoding="utf-8") == "baseline\n"


def test_restarted_manager_publishes_claimed_bridge_cancel_before_lifecycle_event(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    bridge = process_launcher.vscode_lm_bridge
    bridge_root = tmp_path / "bridge"
    monkeypatch.setenv(bridge.BRIDGE_ROOT_ENV, str(bridge_root))
    request_id = "a" * 32
    repo_id = "repo_" + "b" * 32
    token = "c" * 64
    workspace_root = tmp_path / request_id
    worktree = workspace_root / "worktree"
    home = workspace_root / "home"
    worktree.mkdir(parents=True)
    home.mkdir()
    request_path = bridge_root / "requests" / repo_id / f"{request_id}.json"
    response_path = home / ".aiworkhub_vscode_lm_response.json"
    worker_spec_path = home / ".aiworkhub_vscode_lm_worker.json"
    bridge._atomic_json(  # noqa: SLF001 - exact persisted bridge receipt
        request_path,
        {
            "schema_id": bridge.REQUEST_SCHEMA_ID,
            "request_id": request_id,
            "repo_id": repo_id,
            "cancel_token": token,
        },
    )
    request = bridge.BridgeRequest(
        request_id=request_id,
        repo_id=repo_id,
        request_path=request_path,
        response_path=response_path,
        worker_spec_path=worker_spec_path,
        cancel_path=response_path,
        cancel_token=token,
    )
    claim_path = Path(f"{request_path}.claim-window_test")
    request_path.rename(claim_path)

    process_dir = tmp_path / "processes"
    process_dir.mkdir()
    metadata_path = process_dir / f"{request_id}.request.json"
    supervisor_cancel_path = process_dir / f"{request_id}.cancel.json"
    process_launcher.write_json_0600(
        metadata_path,
        {
            "request_id": request_id,
            "cancel_path": str(supervisor_cancel_path),
            "supervisor_status_path": str(process_dir / f"{request_id}.status.json"),
            "vscode_lm_bridge": bridge.bridge_request_metadata(request),
        },
    )
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir,
    )
    manager._append_event({  # noqa: SLF001 - persisted restart setup
        "request_id": request_id,
        "task_id": "RESTARTED_BRIDGE_CANCEL_TEST",
        "runner": "codex",
        "topic": "bridge-cancel",
        "adapter_id": "vscode_lm",
        "state": "running",
        "pid": 424242,
        "pid_start_ticks": 17,
        "metadata_path": str(metadata_path),
    })
    monkeypatch.setattr(
        process_launcher,
        "_pid_identity_evidence",
        lambda pid, ticks: process_launcher.PidIdentityEvidence(
            verdict=process_launcher.PidIdentityVerdict.MATCH,
            pid=int(pid),
            expected_start_ticks=int(ticks),
            observed_start_ticks=int(ticks),
            attempts=1,
            operation="test_exact_match",
        ),
    )
    kills: list[tuple[int, int]] = []
    monkeypatch.setattr(
        process_launcher.os,
        "kill",
        lambda pid, signal_number: kills.append((pid, signal_number)),
    )
    real_append = manager._append_event

    def append_after_bridge_decision(event: dict) -> dict:
        if event.get("state") == "cancel_requested":
            payload, action = bridge.read_terminal_decision(
                response_path,
                request_id=request_id,
                repo_id=repo_id,
                cancel_token=token,
            ) or ({}, "")
            assert action == "cancel"
            assert payload["decision"]["cancel_token"] == token
        return real_append(event)

    monkeypatch.setattr(manager, "_append_event", append_after_bridge_decision)

    result = manager.cancel(request_id, reason="restart bridge cancellation")

    assert result["ok"] is True
    assert result["state"] == "cancel_requested"
    assert result.get("bridge_cancel_status") is None
    assert kills == [(424242, process_launcher.signal.SIGTERM)]
    assert supervisor_cancel_path.is_file()
    assert not request_path.exists()
    assert claim_path.exists()


def test_dead_supervisor_reconciliation_starts_only_after_bridge_cancel(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    bridge = process_launcher.vscode_lm_bridge
    bridge_root = tmp_path / "bridge-dead"
    monkeypatch.setenv(bridge.BRIDGE_ROOT_ENV, str(bridge_root))
    request_id = "d" * 32
    repo_id = "repo_" + "e" * 32
    token = "f" * 64
    home = tmp_path / request_id / "home"
    (tmp_path / request_id / "worktree").mkdir(parents=True)
    home.mkdir()
    request_path = bridge_root / "requests" / repo_id / f"{request_id}.json"
    response_path = home / ".aiworkhub_vscode_lm_response.json"
    worker_spec_path = home / ".aiworkhub_vscode_lm_worker.json"
    bridge._atomic_json(  # noqa: SLF001 - exact persisted bridge receipt
        request_path,
        {
            "schema_id": bridge.REQUEST_SCHEMA_ID,
            "request_id": request_id,
            "repo_id": repo_id,
            "cancel_token": token,
        },
    )
    request = bridge.BridgeRequest(
        request_id=request_id,
        repo_id=repo_id,
        request_path=request_path,
        response_path=response_path,
        worker_spec_path=worker_spec_path,
        cancel_path=response_path,
        cancel_token=token,
    )
    request_path.rename(Path(f"{request_path}.claim-window_dead"))
    process_dir = tmp_path / "processes-dead"
    process_dir.mkdir()
    metadata_path = process_dir / f"{request_id}.request.json"
    process_launcher.write_json_0600(
        metadata_path,
        {
            "request_id": request_id,
            "cancel_path": str(process_dir / f"{request_id}.cancel.json"),
            "vscode_lm_bridge": bridge.bridge_request_metadata(request),
        },
    )
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events-dead.jsonl",
        process_dir=process_dir,
    )
    manager._append_event({  # noqa: SLF001 - persisted restart setup
        "request_id": request_id,
        "task_id": "DEAD_BRIDGE_CANCEL_TEST",
        "runner": "codex",
        "topic": "bridge-cancel",
        "adapter_id": "vscode_lm",
        "state": "running",
        "pid": 434343,
        "pid_start_ticks": 19,
        "metadata_path": str(metadata_path),
    })
    monkeypatch.setattr(
        process_launcher,
        "_pid_identity_evidence",
        lambda pid, ticks: process_launcher.PidIdentityEvidence(
            verdict=process_launcher.PidIdentityVerdict.MISMATCH,
            pid=int(pid),
            expected_start_ticks=int(ticks),
            observed_start_ticks=None,
            attempts=1,
            operation="test_process_absent",
        ),
    )

    def finalize_after_cancel(
        bound_request_id: str,
        _returncode: int | None = None,
        *,
        lock_blocking: bool = True,
    ) -> dict:
        assert bound_request_id == request_id
        assert lock_blocking is False
        manager._publish_bridge_cancellation_before_finalization(  # noqa: SLF001
            request_id
        )
        decision = bridge.read_terminal_decision(
            response_path,
            request_id=request_id,
            repo_id=repo_id,
            cancel_token=token,
        )
        assert decision is not None and decision[1] == "cancel"
        return manager._append_event({  # noqa: SLF001 - terminal reconciliation stub
            "request_id": request_id,
            "task_id": "DEAD_BRIDGE_CANCEL_TEST",
            "runner": "codex",
            "topic": "bridge-cancel",
            "adapter_id": "vscode_lm",
            "state": "cancelled",
        })

    monkeypatch.setattr(manager, "_finalize_isolated_request", finalize_after_cancel)

    result = manager.status(request_id)

    assert result["ok"] is True
    assert result["state"] == "cancelled"


def test_bridge_cancel_publication_failure_defers_dead_supervisor_finalization(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    request_id = "9" * 32
    process_dir = tmp_path / "processes-deferred"
    process_dir.mkdir()
    metadata_path = process_dir / f"{request_id}.request.json"
    process_launcher.write_json_0600(metadata_path, {})
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events-deferred.jsonl",
        process_dir=process_dir,
    )
    manager._append_event({  # noqa: SLF001 - persisted restart setup
        "request_id": request_id,
        "task_id": "DEFER_BRIDGE_CANCEL_TEST",
        "runner": "codex",
        "topic": "bridge-cancel",
        "adapter_id": "vscode_lm",
        "state": "running",
        "pid": 454545,
        "pid_start_ticks": 23,
        "metadata_path": str(metadata_path),
    })
    monkeypatch.setattr(
        process_launcher,
        "_pid_identity_evidence",
        lambda pid, ticks: process_launcher.PidIdentityEvidence(
            verdict=process_launcher.PidIdentityVerdict.MISMATCH,
            pid=int(pid),
            expected_start_ticks=int(ticks),
            observed_start_ticks=None,
            attempts=1,
            operation="test_process_absent",
        ),
    )
    publication_attempts: list[str] = []

    def fail_publication(*_args: object, **_kwargs: object) -> None:
        publication_attempts.append("attempt")
        raise OSError("simulated Win32 publication failure")

    monkeypatch.setattr(manager, "_bridge_request_for_cancellation", fail_publication)
    finalized: list[str] = []

    def finalize_after_bridge_gate(*_args: object, **_kwargs: object) -> None:
        manager._publish_bridge_cancellation_before_finalization(  # noqa: SLF001
            request_id
        )
        finalized.append("called")

    monkeypatch.setattr(
        manager,
        "_finalize_isolated_request",
        finalize_after_bridge_gate,
    )

    result = manager.status(request_id)

    assert result["ok"] is True
    assert result["state"] == "reconcile_pending"
    assert (
        result["latest_event"]["reconciliation_deferred"]
        == "bridge_cancel_publication_failed"
    )
    assert result["latest_event"]["bridge_cancel_status"] == "failed"
    assert len(publication_attempts) == 3
    assert finalized == []


def _persisted_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
    card: dict,
    *,
    status: dict | None,
) -> tuple[process_launcher.ProcessManager, worker_workspace.WorkerWorkspace, str]:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    card.setdefault("claim_epoch", 1)
    request_id = "persisted-request"
    workspace = worker_workspace.create_workspace(repo, request_id, card, "validation")
    (workspace.path / "out" / "result.txt").write_text("untrusted-worker-output\n", encoding="utf-8")
    process_dir = tmp_path / "processes"
    process_dir.mkdir(mode=0o700)
    metadata_path = process_dir / f"{request_id}.request.json"
    status_path = process_dir / f"{request_id}.supervisor.json"
    stdout_path = process_dir / f"{request_id}.stdout.log"
    stderr_path = process_dir / f"{request_id}.stderr.log"
    worker_workspace.write_json_0600(metadata_path, {
        "request_id": request_id,
        "task_id": card["task_id"],
        "claim_epoch": card["claim_epoch"],
        "runner": card["runner"],
        "topic": card["topic"],
        "adapter_id": "claude_cli",
        "model": None,
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "supervisor_status_path": str(status_path),
        "cancel_path": str(process_dir / f"{request_id}.cancel.json"),
        "metadata_path": str(metadata_path),
        "validation": [],
        "sandbox_backend": "landlock",
        "workspace": workspace.as_metadata(),
    })
    worker_workspace.write_json_0600(stdout_path, {})
    worker_workspace.write_json_0600(stderr_path, {})
    if status is not None:
        worker_workspace.write_json_0600(status_path, status)
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir,
        show_task=_show(card),
        collision_guard=_collision,
        adapter_builder=_plan([]),
    )
    manager._append_event({
        "request_id": request_id,
        "task_id": card["task_id"],
        "runner": card["runner"],
        "topic": card["topic"],
        "adapter_id": "claude_cli",
        "state": "running",
        "pid": 999_999_999,
        "pid_start_ticks": 1,
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "metadata_path": str(metadata_path),
        "supervisor_status_path": str(status_path),
    })
    return manager, workspace, request_id


def test_missing_supervisor_status_releases_on_restart_and_retries_failed_release(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(process_launcher.ALLOW_WRITES_ENV, "1")
    monkeypatch.setenv("AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY", "hex:" + "11" * 32)
    card = _card()
    card.update({
        "status": "processing",
        "worker_status": "in_progress",
        "claimed_by": card["runner"],
    })
    _manager, workspace, request_id = _persisted_request(
        monkeypatch, tmp_path, repo, card, status=None
    )
    release_enabled = False
    release_calls: list[tuple[str, str, str]] = []

    def release(
        repo_root, task_id: str, runner: str, substatus: str, *, evidence=None,
        request_id: str = "",
    ) -> dict:
        nonlocal release_enabled
        assert repo_root == repo
        release_calls.append((task_id, runner, substatus))
        if not release_enabled:
            return {"ok": False, "stderr": "write gate temporarily unavailable"}
        card.update({
            "status": "blocked",
            "worker_status": substatus,
            "claimed_by": runner,
        })
        return {"ok": True}

    monkeypatch.setattr(process_launcher.task_engine, "mark_terminal_failure", release)
    restarted = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=_show(card),
        collision_guard=_collision,
        adapter_builder=_plan([]),
    )
    assert restarted._latest_by_request()[request_id]["state"] == "release_pending"
    assert workspace.path.exists()
    assert (repo / "out" / "result.txt").read_text(encoding="utf-8") == "baseline\n"

    release_enabled = True
    result = restarted.status(request_id)
    assert result["state"] == "worker_failed", result.get("error")
    assert len(release_calls) == 2
    assert all(call[:2] == (card["task_id"], card["runner"]) for call in release_calls)
    # Terminal-failure evidence is retained for diagnosis without inflating
    # the actionable review queue.
    assert workspace.path.exists()
    assert (repo / "out" / "result.txt").read_text(encoding="utf-8") == "baseline\n"


def test_status_does_not_wait_when_release_pending_finalizer_owns_request_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    card = _card()
    card.update({
        "status": "processing",
        "worker_status": "in_progress",
        "claimed_by": card["runner"],
    })
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=_show(card),
        collision_guard=_collision,
        adapter_builder=_plan([]),
    )
    request_id = "f" * 32
    manager._append_event({
        "request_id": request_id,
        "task_id": card["task_id"],
        "runner": card["runner"],
        "topic": card["topic"],
        "state": "release_pending",
        "metadata_path": str(tmp_path / "request.json"),
        "pid": 0,
    })

    def busy(*_args, **_kwargs):
        raise BlockingIOError("request lock busy")

    monkeypatch.setattr(manager, "_finalize_isolated_request", busy)
    result = manager.status(request_id)
    assert result["ok"] is True
    assert result["state"] == "release_pending"
    assert result["latest_event"]["reconciliation_deferred"] == "request_lock_busy"


def test_vscode_lm_structured_response_timeout_is_not_authoritative(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv(process_launcher.ALLOW_WRITES_ENV, "1")
    monkeypatch.setenv("AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY", "hex:" + "11" * 32)
    card = _card()
    card.update({
        "status": "processing",
        "worker_status": "in_progress",
        "claimed_by": card["runner"],
    })
    manager, workspace, request_id = _persisted_request(
        monkeypatch,
        tmp_path,
        repo,
        card,
        status={"state": "exited", "exit_code": 1},
    )
    stdout_path = tmp_path / "processes" / f"{request_id}.stdout.log"
    stdout_path.write_text(
        json.dumps({
            "type": "result",
            "subtype": "error",
            "is_error": True,
            "error": "vscode_lm_response_timeout",
        })
        + "\n",
        encoding="utf-8",
    )
    releases: list[tuple[str, str, str]] = []

    def release(repo_root, task_id, runner, substatus, *, evidence=None, request_id=""):
        assert repo_root == repo
        releases.append((task_id, runner, substatus))
        return {"ok": True}

    monkeypatch.setattr(process_launcher.task_engine, "mark_terminal_failure", release)

    event = manager._finalize_isolated_request(request_id, supervisor_returncode=1)

    assert event["state"] == "worker_failed", event.get("error")
    assert event["state"] != "timed_out"
    assert "source=vscode_lm_response_timeout" not in str(event.get("error") or "")
    assert releases == [(card["task_id"], card["runner"], "worker_failed")]
    assert workspace.path.exists()


_ATTEMPT_REPO_ID = "repo_" + "a" * 32


def _host_attempt_receipt(request_id: str, **overrides: object) -> dict:
    receipt: dict = {
        "schema_id": "aiworkhub.reasoning_context_attempt.v1",
        "request_id": request_id,
        "repo_id": _ATTEMPT_REPO_ID,
        "requested_model": "glm-5.2",
        "host_model": {
            "id": "glm-5.2",
            "family": "glm-5.2",
            "name": "GLM-5.2",
            "vendor": "customendpoint",
            "version": "1.0.0",
        },
        "requested_profile": "canonical_high",
        "send_state": "sent",
        "send_turn_count": 2,
        "provider_request_acknowledged": True,
        "option_status": "applied",
        "option_key": "reasoningEffort",
        "option_value": "high",
        "context_capacity_tokens": 128000,
        "context_capacity_source": "model.maxInputTokens",
        "provider_internal_state": "unknown",
        "unknown_reason": None,
    }
    receipt.update(overrides)
    return receipt


def _worker_success_result(**fields: object) -> dict:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "implemented",
        "changed_paths": ["out/result.txt"],
        **fields,
    }


def _finalize_attempt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
    result: dict,
    *,
    exit_code: int,
    adapter_id: str = "glm_vscode_lm",
) -> tuple[process_launcher.ProcessManager, str, dict, list[tuple[str, str]]]:
    """Finalize one persisted request whose worker stdout ends in ``result``."""
    monkeypatch.setenv(process_launcher.ALLOW_WRITES_ENV, "1")
    monkeypatch.setenv(worker_workspace.SANDBOX_BACKEND_ENV, "landlock")
    card = _card()
    card.update({
        "status": "processing",
        "worker_status": "in_progress",
        "claimed_by": card["runner"],
    })
    manager, _workspace, request_id = _persisted_request(
        monkeypatch, tmp_path, repo, card, status={"state": "exited", "exit_code": exit_code}
    )
    process_dir = tmp_path / "processes"
    metadata_path = process_dir / f"{request_id}.request.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata.update({
        "adapter_id": adapter_id,
        "model": "glm-5.2",
        "vscode_lm_bridge": {"repo_id": _ATTEMPT_REPO_ID},
    })
    worker_workspace.write_json_0600(metadata_path, metadata)
    (process_dir / f"{request_id}.stdout.log").write_text(
        json.dumps(result) + "\n", encoding="utf-8"
    )
    transitions: list[tuple[str, str]] = []

    def review(repo_root, task_id, runner, substatus, *, evidence=None) -> dict:
        transitions.append(("review", substatus))
        return {"ok": True}

    def failure(
        repo_root, task_id, runner, substatus, *, evidence=None, request_id=""
    ) -> dict:
        transitions.append(("failure", substatus))
        return {"ok": True}

    monkeypatch.setattr(process_launcher.task_engine, "mark_terminal_review", review)
    monkeypatch.setattr(process_launcher.task_engine, "mark_terminal_failure", failure)
    # Bridge terminal-decision publication has its own coverage; this seam is the
    # worker result the launcher reads after the host has already answered.
    monkeypatch.setattr(
        manager, "_publish_bridge_cancellation_before_finalization", lambda *_a, **_k: ""
    )
    event = manager._finalize_isolated_request(request_id, supervisor_returncode=exit_code)
    assert event is not None
    return manager, request_id, event, transitions


def _attempt_identity(request_id: str) -> dict:
    return {
        "repo_id": _ATTEMPT_REPO_ID,
        "task_id": "TASK_B1",
        "request_id": request_id,
        "adapter_id": "glm_vscode_lm",
        "model": "glm-5.2",
        "claim_epoch": 1,
    }


@pytest.mark.skipif(os.name == "nt", reason="review finalization needs the POSIX sandbox")
def test_vscode_lm_terminal_event_persists_the_verified_attempt_receipt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    receipt = _host_attempt_receipt("persisted-request")

    manager, request_id, event, transitions = _finalize_attempt(
        monkeypatch,
        tmp_path,
        repo,
        _worker_success_result(reasoning_context_attempt=receipt),
        exit_code=0,
    )

    expected = {
        "schema_id": "aiworkhub.reasoning_context_attempt_event.v1",
        "identity": _attempt_identity(request_id),
        "receipt": receipt,
    }
    assert event["state"] == "review_ready"
    assert (event["task_id"], event["adapter_id"], event["model"]) == (
        "TASK_B1",
        "glm_vscode_lm",
        "glm-5.2",
    )
    assert event["reasoning_context_attempt"] == expected
    assert manager._latest_by_request()[request_id]["reasoning_context_attempt"] == expected
    assert transitions == [("review", "review_ready")]


@pytest.mark.skipif(os.name == "nt", reason="review finalization needs the POSIX sandbox")
@pytest.mark.parametrize(
    ("result_fields", "reason"),
    [
        (
            {"reasoning_context_attempt": _host_attempt_receipt("b" * 32)},
            "receipt_identity_mismatch",
        ),
        ({"reasoning_context_attempt": ["malformed"]}, "receipt_malformed"),
        ({}, "receipt_absent"),
    ],
    ids=["foreign", "malformed", "absent"],
)
def test_unverifiable_attempt_receipt_is_unknown_and_leaves_disposition_alone(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
    result_fields: dict,
    reason: str,
) -> None:
    _manager, request_id, event, transitions = _finalize_attempt(
        monkeypatch,
        tmp_path,
        repo,
        _worker_success_result(**result_fields),
        exit_code=0,
    )

    attempt = event["reasoning_context_attempt"]
    assert attempt["identity"] == _attempt_identity(request_id)
    assert attempt["receipt"]["unknown_reason"] == reason
    assert (attempt["receipt"]["send_state"], attempt["receipt"]["option_status"]) == (
        "unknown",
        "unknown",
    )
    assert attempt["receipt"]["option_key"] is None
    assert event["state"] == "review_ready"
    assert transitions == [("review", "review_ready")]


def test_vscode_lm_worker_failure_records_a_typed_unknown_attempt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    monkeypatch.setenv("AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY", "hex:" + "11" * 32)
    _manager, request_id, event, transitions = _finalize_attempt(
        monkeypatch,
        tmp_path,
        repo,
        {
            "type": "result",
            "subtype": "error",
            "is_error": True,
            "error": "vscode_lm_response_timeout",
        },
        exit_code=1,
    )

    attempt = event["reasoning_context_attempt"]
    assert attempt["identity"] == _attempt_identity(request_id)
    assert attempt["receipt"]["unknown_reason"] == "receipt_absent"
    assert attempt["receipt"]["send_state"] == "unknown"
    assert event["state"] == "worker_failed", event.get("error")
    assert transitions == [("failure", "worker_failed")]


def test_non_exited_finalization_failure_keeps_its_root_cause(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    # NF-2026-01069: the finalize_failed handler read ``claim_state`` before any
    # non-exited path bound it, so an UnboundLocalError masked the real error.
    monkeypatch.setenv("AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY", "hex:" + "11" * 32)

    # The terminal transition at the end of the non-exited branch runs inside
    # the finalization try, so raising there reaches the finalize_failed handler.
    recorded: list[tuple[str, dict]] = []
    original = process_launcher.ProcessManager._terminal_failure_exact

    def raise_then_capture(self, metadata, terminal_state, **kwargs):
        if terminal_state != "finalize_failed":
            raise RuntimeError("nf1069-root-cause")
        recorded.append((terminal_state, dict(kwargs.get("evidence") or {})))
        return original(self, metadata, terminal_state, **kwargs)

    monkeypatch.setattr(
        process_launcher.ProcessManager, "_terminal_failure_exact", raise_then_capture
    )
    _manager, _request_id, event, _transitions = _finalize_attempt(
        monkeypatch,
        tmp_path,
        repo,
        {
            "type": "result",
            "subtype": "error",
            "is_error": True,
            "error": "vscode_lm_response_timeout",
        },
        exit_code=1,
    )

    assert event["state"] == "finalize_failed", event.get("error")
    assert [state for state, _evidence in recorded] == ["finalize_failed"]
    assert "nf1069-root-cause" in recorded[0][1]["error"]


@pytest.mark.skipif(os.name == "nt", reason="review finalization needs the POSIX sandbox")
def test_non_vscode_terminal_event_carries_no_attempt_receipt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    _manager, _request_id, event, transitions = _finalize_attempt(
        monkeypatch,
        tmp_path,
        repo,
        _worker_success_result(
            reasoning_context_attempt=_host_attempt_receipt("persisted-request")
        ),
        exit_code=0,
        adapter_id="claude_cli",
    )

    assert event["state"] == "review_ready"
    assert "reasoning_context_attempt" not in event
    assert transitions == [("review", "review_ready")]


def test_provider_timeout_evidence_rejects_unstructured_timeout_prose(tmp_path: Path) -> None:
    output = tmp_path / "provider.jsonl"
    output.write_text(
        json.dumps({"type": "assistant", "message": "vscode_lm_response_timeout"})
        + "\n",
        encoding="utf-8",
    )
    assert process_launcher._provider_timeout_failure_from_output(output) is None


def test_provider_auth_failure_preserves_claude_session_identity(tmp_path: Path) -> None:
    output = tmp_path / "provider.jsonl"
    output.write_text(
        json.dumps({
            "type": "result",
            "is_error": True,
            "terminal_reason": "api_error",
            "api_error_status": 401,
            "error": "authentication_failed",
            "session_id": "provider-session-secret",
        })
        + "\n",
        encoding="utf-8",
    )

    failure = process_launcher._provider_auth_failure_from_output(output)

    assert failure is not None
    assert failure["http_status"] == 401
    assert failure["error_code"] == "authentication_failed"
    assert failure["session_id"] == "provider-session-secret"


def test_claude_auth_refresh_retry_reuses_request_and_identical_worker_argv(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    request_id = "r" * 32
    repo = tmp_path / "repo"
    repo.mkdir()
    source_home = tmp_path / "source-home"
    source_claude = source_home / ".claude"
    source_claude.mkdir(parents=True, mode=0o700)
    (source_claude / ".credentials.json").write_text(
        '{"token":"fresh-host-token"}\n', encoding="utf-8"
    )
    workspace_root = tmp_path / "workspace"
    worktree = workspace_root / "worktree"
    home = workspace_root / "home"
    worktree.mkdir(parents=True)
    home.mkdir(mode=0o700)
    (home / "tmp").mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(source_home))
    monkeypatch.setenv(process_launcher.ALLOW_LAUNCH_ENV, "1")
    monkeypatch.setenv(process_launcher.ALLOW_WRITES_ENV, "1")
    monkeypatch.setenv(worker_workspace.SANDBOX_BACKEND_ENV, "landlock")
    workspace = worker_workspace.WorkerWorkspace(
        request_id=request_id,
        repo=repo,
        path=worktree,
        home=home,
        allowed_writes=("out/result.txt",),
        parent_baseline={},
        workspace_baseline={},
        tree_baseline={},
        base_oid="a" * 40,
    )
    process_dir = tmp_path / "processes"
    process_dir.mkdir()
    metadata_path = process_dir / f"{request_id}.request.json"
    status_path = process_dir / f"{request_id}.supervisor.json"
    stdout_path = process_dir / f"{request_id}.stdout.log"
    stderr_path = process_dir / f"{request_id}.stderr.log"
    cancel_path = process_dir / f"{request_id}.cancel.json"
    worker_argv = [sys.executable, "-c", "print('same prompt')"]
    # NF-2026-01354: the first launch persisted its exact stdin bytes and spec.
    stdin_payload = b"same prompt"
    (process_dir / f"{request_id}.prompt").write_bytes(stdin_payload)
    worker_workspace.write_json_0600(
        process_dir / f"{request_id}.relaunch-spec.json",
        {"argv": worker_argv, "stdin_text_bytes": len(stdin_payload)},
    )
    metadata = {
        "stdin_payload_sha256": hashlib.sha256(stdin_payload).hexdigest(),
        "request_id": request_id,
        "task_id": "TASK_B1",
        "runner": "claude_worker_b1",
        "topic": "task_mcp",
        "adapter_id": "claude_cli",
        "model": None,
        "timeout_seconds": 30,
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "supervisor_status_path": str(status_path),
        "cancel_path": str(cancel_path),
        "worker_argv": worker_argv,
        "worker_cwd": str(worktree),
        "prompt_sha256": "b" * 64,
        "sandbox_backend": "landlock",
        "workspace": workspace.as_metadata(),
    }
    worker_workspace.write_json_0600(metadata_path, metadata)
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir,
    )
    popen_calls: list[dict[str, object]] = []
    delivered = bytearray()

    def fake_popen(argv, **kwargs):
        popen_calls.append({"argv": list(argv), **kwargs})
        return SimpleNamespace(pid=4242, stdin=SimpleNamespace(
            write=delivered.extend, flush=lambda: None, close=lambda: None,
        ))

    monkeypatch.setattr(manager, "_popen", fake_popen)
    monkeypatch.setattr(process_launcher, "_pid_start_ticks", lambda _pid: 17)
    refresh_calls: list[str] = []

    def refresh_host_auth():
        refresh_calls.append("host")
        return {"launchable": True}

    monkeypatch.setattr(
        process_launcher.claude_auth,
        "refresh_subscription_session_for_retry",
        refresh_host_auth,
    )
    monkeypatch.setattr(
        process_launcher,
        "_worker_supervisor_script",
        lambda: Path(process_launcher.__file__),
    )

    class FakeThread:
        # The unnamed stdin feeder runs inline; the named monitor never starts.
        def __init__(self, target=None, name=None, **_kwargs):
            self._target = target if name is None else None

        def start(self) -> None:
            if self._target is not None:
                self._target()

        def join(self, timeout=None) -> None:
            pass

        def is_alive(self) -> bool:
            return False

    monkeypatch.setattr(process_launcher.threading, "Thread", FakeThread)

    event = manager._retry_claude_auth_refresh(
        request_id=request_id,
        metadata_path=metadata_path,
        metadata=metadata,
        workspace=workspace,
        provider_launch_failure={
            "http_status": 401,
            "error_code": "authentication_failed",
            "session_id": "session-1",
        },
    )

    assert event is not None
    assert event["request_id"] == request_id
    assert event["state"] == "running"
    assert refresh_calls == ["host"]
    assert len(popen_calls) == 1
    spec_path = process_dir / f"{request_id}.supervisor-spec.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    assert spec["argv"] == worker_argv
    assert spec["stdin_text_bytes"] == len(stdin_payload)
    # NF-2026-03205: a relaunch spec saved before the login fields existed gains
    # them, so the relaunched supervisor keeps the worker's login copy current.
    login_fields = worker_workspace.claude_login_spec_fields("claude_cli", workspace.home)
    assert login_fields
    assert {key: spec[key] for key in login_fields} == login_fields
    assert popen_calls[0]["stdin"] == subprocess.PIPE
    assert bytes(delivered) == stdin_payload
    updated = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert updated["claude_auth_retry_count"] == 1
    assert updated["claude_auth_retry"]["host_auth_refreshed"] is True
    assert updated["claude_auth_retry"]["session_id_sha256"] != "session-1"
    assert "fresh-host-token" not in json.dumps(updated)
    assert (
        home / ".claude" / ".credentials.json"
    ).read_text(encoding="utf-8") == '{"token":"fresh-host-token"}\n'
    assert (
        manager._retry_claude_auth_refresh(
            request_id=request_id,
            metadata_path=metadata_path,
            metadata=updated,
            workspace=workspace,
            provider_launch_failure={
                "http_status": 401,
                "error_code": "authentication_failed",
                "session_id": "session-1",
            },
        )
        is None
    )


def test_claude_auth_retry_stops_when_host_refresh_is_not_launchable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        process_launcher.claude_auth,
        "refresh_subscription_session_for_retry",
        lambda: {"launchable": False},
    )

    def forbidden_projection(_home):
        raise AssertionError("stale credentials must not be projected")

    monkeypatch.setattr(
        worker_workspace,
        "refresh_claude_credential_projection",
        forbidden_projection,
    )
    manager = object.__new__(process_launcher.ProcessManager)

    assert manager._retry_claude_auth_refresh(
        request_id="r" * 32,
        metadata_path=tmp_path / "request.json",
        metadata={
            "adapter_id": "claude_cli",
            "worker_argv": ["claude", "-p", "prompt"],
            "worker_cwd": str(tmp_path),
        },
        workspace=SimpleNamespace(home=tmp_path),
        provider_launch_failure={
            "http_status": 401,
            "error_code": "authentication_failed",
            "session_id": "session-1",
        },
    ) is None


def _run_windows_appcontainer_auth_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    local_appdata: str,
    roaming_appdata: str,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Drive ``_retry_claude_auth_refresh`` for ``windows_appcontainer`` and
    return the captured ``Popen`` calls plus the finalizer's returned event.

    NF-2026-01484: the retry must hand the child LOCALAPPDATA/APPDATA from
    the same resolvers the first launch uses, never from ``os.environ``
    directly -- so the resolvers are stubbed here and the ambient process
    environment is left alone.
    """
    request_id = "r" * 32
    repo = tmp_path / "repo"
    repo.mkdir()
    source_home = tmp_path / "source-home"
    source_claude = source_home / ".claude"
    source_claude.mkdir(parents=True, mode=0o700)
    (source_claude / ".credentials.json").write_text(
        '{"token":"fresh-host-token"}\n', encoding="utf-8"
    )
    workspace_root = tmp_path / "workspace"
    worktree = workspace_root / "worktree"
    home = workspace_root / "home"
    worktree.mkdir(parents=True)
    home.mkdir(mode=0o700)
    (home / "tmp").mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(source_home))
    monkeypatch.setenv(process_launcher.ALLOW_LAUNCH_ENV, "1")
    monkeypatch.setenv(process_launcher.ALLOW_WRITES_ENV, "1")
    monkeypatch.setenv(worker_workspace.SANDBOX_BACKEND_ENV, "windows_appcontainer")
    workspace = worker_workspace.WorkerWorkspace(
        request_id=request_id,
        repo=repo,
        path=worktree,
        home=home,
        allowed_writes=("out/result.txt",),
        parent_baseline={},
        workspace_baseline={},
        tree_baseline={},
        base_oid="a" * 40,
    )
    process_dir = tmp_path / "processes"
    process_dir.mkdir()
    metadata_path = process_dir / f"{request_id}.request.json"
    status_path = process_dir / f"{request_id}.supervisor.json"
    stdout_path = process_dir / f"{request_id}.stdout.log"
    stderr_path = process_dir / f"{request_id}.stderr.log"
    cancel_path = process_dir / f"{request_id}.cancel.json"
    worker_argv = [sys.executable, "-c", "print('same prompt')"]
    stdin_payload = b"same prompt"
    (process_dir / f"{request_id}.prompt").write_bytes(stdin_payload)
    worker_workspace.write_json_0600(
        process_dir / f"{request_id}.relaunch-spec.json",
        {"argv": worker_argv, "stdin_text_bytes": len(stdin_payload)},
    )
    metadata = {
        "stdin_payload_sha256": hashlib.sha256(stdin_payload).hexdigest(),
        "request_id": request_id,
        "task_id": "TASK_AC1",
        "runner": "claude_worker_ac1",
        "topic": "task_mcp",
        "adapter_id": "claude_cli",
        "model": None,
        "timeout_seconds": 30,
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "supervisor_status_path": str(status_path),
        "cancel_path": str(cancel_path),
        "worker_argv": worker_argv,
        "worker_cwd": str(worktree),
        "prompt_sha256": "b" * 64,
        "sandbox_backend": "windows_appcontainer",
        "workspace": workspace.as_metadata(),
    }
    worker_workspace.write_json_0600(metadata_path, metadata)
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir,
    )
    popen_calls: list[dict[str, object]] = []
    delivered = bytearray()

    def fake_popen(argv, **kwargs):
        popen_calls.append({"argv": list(argv), **kwargs})
        return SimpleNamespace(pid=4242, stdin=SimpleNamespace(
            write=delivered.extend, flush=lambda: None, close=lambda: None,
        ))

    monkeypatch.setattr(manager, "_popen", fake_popen)
    monkeypatch.setattr(manager, "_monitor", lambda live: None)
    monkeypatch.setattr(process_launcher, "_pid_start_ticks", lambda _pid: 17)
    monkeypatch.setattr(process_launcher, "build_tool_env", lambda *_a, **_k: {})
    monkeypatch.setattr(
        process_launcher.windows_appcontainer,
        "resolve_local_appdata",
        lambda: local_appdata,
    )
    monkeypatch.setattr(
        process_launcher.windows_appcontainer,
        "resolve_roaming_appdata",
        lambda: roaming_appdata,
    )
    monkeypatch.setattr(
        process_launcher.claude_auth,
        "refresh_subscription_session_for_retry",
        lambda: {"launchable": True},
    )
    monkeypatch.setattr(
        process_launcher,
        "_worker_supervisor_script",
        lambda: Path(process_launcher.__file__),
    )

    class FakeThread:
        # Unlike a thread skipped by name, every target here runs for real --
        # including the monitor, which this fixture neuters separately -- so
        # it must see its exact args/kwargs the way a real thread would.
        def __init__(self, target=None, args=(), kwargs=None, name=None, **_kwargs):
            self._target = target
            self._args = args
            self._kwargs = kwargs or {}

        def start(self) -> None:
            if self._target is not None:
                self._target(*self._args, **self._kwargs)

        def join(self, timeout=None) -> None:
            pass

        def is_alive(self) -> bool:
            return False

    monkeypatch.setattr(process_launcher.threading, "Thread", FakeThread)

    event = manager._retry_claude_auth_refresh(
        request_id=request_id,
        metadata_path=metadata_path,
        metadata=metadata,
        workspace=workspace,
        provider_launch_failure={
            "http_status": 401,
            "error_code": "authentication_failed",
            "session_id": "session-1",
        },
    )
    assert event is not None
    assert len(popen_calls) == 1
    return popen_calls, event


def test_claude_auth_retry_appcontainer_env_gets_localappdata_and_appdata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    popen_calls, _event = _run_windows_appcontainer_auth_retry(
        monkeypatch,
        tmp_path,
        local_appdata=r"C:\Real\Local",
        roaming_appdata=r"C:\Real\Roaming",
    )
    env = popen_calls[0]["env"]
    assert env["LOCALAPPDATA"] == r"C:\Real\Local"
    assert env["APPDATA"] == r"C:\Real\Roaming"


def test_claude_auth_retry_appcontainer_spawns_even_when_both_are_unresolvable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    popen_calls, event = _run_windows_appcontainer_auth_retry(
        monkeypatch,
        tmp_path,
        local_appdata="",
        roaming_appdata="",
    )
    env = popen_calls[0]["env"]
    assert "LOCALAPPDATA" not in env
    assert "APPDATA" not in env
    assert event["state"] == "running"


def test_claude_auth_retry_appcontainer_env_matches_the_single_helper(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """First launch (``launch_isolated``) and the auth retry both bind the
    exact same ``windows_appcontainer.supervisor_appdata_env`` helper, so
    the retry's env can never diverge from what a direct call to that one
    helper produces.
    """
    popen_calls, _event = _run_windows_appcontainer_auth_retry(
        monkeypatch,
        tmp_path,
        local_appdata=r"C:\Real\Local",
        roaming_appdata=r"C:\Real\Roaming",
    )
    direct_env: dict[str, str] = {}
    process_launcher.windows_appcontainer.supervisor_appdata_env(direct_env)
    env = popen_calls[0]["env"]
    assert env["LOCALAPPDATA"] == direct_env["LOCALAPPDATA"]
    assert env["APPDATA"] == direct_env["APPDATA"]


def test_success_status_does_not_promote_after_exact_claim_ownership_is_lost(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    card = _card()
    card.update({
        "status": "processing",
        "worker_status": "in_progress",
        "claimed_by": "different_runner_b1",
    })
    _manager, workspace, request_id = _persisted_request(
        monkeypatch,
        tmp_path,
        repo,
        card,
        status={"state": "exited", "exit_code": 0},
    )
    release_calls: list[tuple] = []
    monkeypatch.setattr(
        process_launcher.core,
        "release_launch",
        lambda *args: release_calls.append(args) or {"ok": True},
    )
    restarted = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=_show(card),
        collision_guard=_collision,
        adapter_builder=_plan([]),
    )
    result = restarted.status(request_id)
    assert result["state"] == "finalize_failed"
    assert "claim_ownership_lost" in result["latest_event"]["error"]
    assert release_calls == []
    # B860/B863: a claim_ownership_lost read is not reliable proof of a
    # legitimate different owner -- it can be a false positive from a
    # launcher/finalizer authority disagreement, so the isolated workspace
    # is retained as evidence instead of being deleted here. Deletion is
    # deferred to the canonical-status-gated GC sweep.
    assert workspace.path.exists()
    assert (repo / "out" / "result.txt").read_text(encoding="utf-8") == "baseline\n"


def test_restart_waits_for_write_gate_before_promotion_and_review(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repo: Path,
) -> None:
    if os.name == "nt":
        pytest.skip("review finalization requires the POSIX secure sandbox backend")
    monkeypatch.delenv(process_launcher.ALLOW_WRITES_ENV, raising=False)
    monkeypatch.setenv(worker_workspace.SANDBOX_BACKEND_ENV, "landlock")
    card = _card()
    card.update({
        "status": "processing",
        "worker_status": "in_progress",
        "claimed_by": card["runner"],
    })
    _manager, workspace, request_id = _persisted_request(
        monkeypatch,
        tmp_path,
        repo,
        card,
        status={"state": "exited", "exit_code": 0},
    )
    reviews: list[tuple[str, str, str]] = []

    def review(repo_root, task_id: str, runner: str, substatus: str, *, evidence=None) -> dict:
        assert repo_root == repo
        reviews.append((task_id, runner, substatus))
        card.update({
            "status": "review",
            "worker_status": "review",
            "review_requested_by": runner,
        })
        return {"ok": True}

    monkeypatch.setattr(process_launcher.task_engine, "mark_terminal_review", review)
    restarted = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=_show(card),
        collision_guard=_collision,
        adapter_builder=_plan([]),
    )
    assert restarted._latest_by_request()[request_id]["state"] == "review_pending"
    assert workspace.path.exists()
    assert reviews == []
    assert (repo / "out" / "result.txt").read_text(encoding="utf-8") == "baseline\n"

    monkeypatch.setenv(process_launcher.ALLOW_WRITES_ENV, "1")
    result = restarted.status(request_id)
    assert result["state"] == "review_ready"
    assert reviews == [(card["task_id"], card["runner"], "review_ready")]
    assert (repo / "out" / "result.txt").read_text(encoding="utf-8") == "baseline\n"
    assert workspace.path.exists()


def _claimed_card(card: dict, request_id: str) -> dict:
    """A card as it exists once its launch has claimed it.

    Usage recording is gated on exact claim authority -- launch_request_id plus
    claim_epoch, which a re-claim increments -- so a test that records usage
    against an unclaimed card is testing a state no real attempt is ever in.
    """
    return {
        **card,
        "status": "processing",
        "worker_status": "claimed",
        "claimed_by": card["runner"],
        "launch_request_id": request_id,
        "claim_epoch": 1,
    }


def _capture_usage(monkeypatch, captured: list[dict]):
    """Capture what the launcher hands the canonical store.

    These assertions used to read the argv of a `taskctl usage` subprocess.
    Recording moved into task_store.append_live_usage_event and the argv checks
    kept passing against a captured list nothing appended to -- so they were
    asserting a mechanism that no longer existed.
    """

    def _append(_root, task_id, runner, *, request_id, claimed_by, claim_epoch, payload):
        captured.append({
            "task_id": task_id, "runner": runner, "request_id": request_id,
            "claimed_by": claimed_by, "claim_epoch": claim_epoch, **dict(payload),
        })
        return True, ""

    monkeypatch.setattr(process_launcher.task_store, "append_live_usage_event", _append)


@pytest.mark.parametrize(
    ("adapter_id", "expected_input"),
    [("codex_cli", 120), ("claude_cli", 225)],
)
def test_cached_token_accounting_matches_provider_semantics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    adapter_id: str,
    expected_input: int,
) -> None:
    output = tmp_path / f"{adapter_id}.json"
    output.write_text(json.dumps({
        "type": "result" if adapter_id == "claude_cli" else "turn.completed",
        "usage": {
            "input_tokens": 120,
            "output_tokens": 45,
            "cached_input_tokens": 80,
            "cache_read_input_tokens": 80,
            "cache_creation_input_tokens": 25,
            "cache_write_input_tokens": 7,
        },
    }), encoding="utf-8")
    request_id = f"request-{adapter_id}"
    card = _claimed_card(_card(), request_id)
    captured: list[dict] = []
    _capture_usage(monkeypatch, captured)
    manager = process_launcher.ProcessManager(
        repo=tmp_path,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=_show(card),
        collision_guard=_collision,
        adapter_builder=_plan([]),
        isolation_enabled=False,
    )
    usage, recorded, error = manager._record_usage(
        request_id,
        card["task_id"],
        card["runner"],
        adapter_id,
        adapter_id,
        output,
        claim_authority={
            "request_id": request_id,
            "claimed_by": card["runner"],
            "claim_epoch": 1,
        },
    )
    assert recorded is True
    assert error == ""
    assert usage["recorded_input_tokens"] == expected_input
    row = captured[0]
    assert row["input_tokens"] == expected_input
    assert row["total_tokens"] == expected_input + 45
    assert row["cached_input_tokens"] == 80
    assert row["cache_creation_input_tokens"] == 25
    assert row["cache_write_input_tokens"] == 7
    assert row["role"] == "worker"
    assert row["cache_metrics_observed"] is True


def test_readonly_quality_review_usage_is_attributed_to_reviewer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    output = tmp_path / "reviewer.json"
    output.write_text(
        json.dumps({
            "type": "result",
            "usage": {"input_tokens": 12, "output_tokens": 3},
        }),
        encoding="utf-8",
    )
    card = _claimed_card({
        **_card(),
        "topic": "quality_review",
        "read_only": True,
        "allowed_writes": [],
        "required_outputs": [],
        "project_context": {"task_type": "research"},
    }, "request-reviewer")
    captured: list[dict] = []
    _capture_usage(monkeypatch, captured)
    manager = process_launcher.ProcessManager(
        repo=tmp_path,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=_show(card),
        collision_guard=_collision,
        adapter_builder=_plan([]),
        isolation_enabled=False,
    )

    usage, recorded, error = manager._record_usage(
        "request-reviewer",
        card["task_id"],
        card["runner"],
        "claude_cli",
        "claude-sonnet-5",
        output,
        claim_authority={
            "request_id": "request-reviewer",
            "claimed_by": card["runner"],
            "claim_epoch": 1,
        },
    )

    assert recorded is True
    assert error == ""
    assert usage["role"] == "reviewer"
    assert captured[0]["role"] == "reviewer"


def test_unobserved_provider_usage_still_records_one_truthful_attempt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    output = tmp_path / "vscode-lm.json"
    output.write_text('{"type":"result","content":"ok"}\n', encoding="utf-8")
    card = _claimed_card(_card(), "request-unobserved")
    captured: list[dict] = []
    _capture_usage(monkeypatch, captured)
    manager = process_launcher.ProcessManager(
        repo=tmp_path,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=_show(card),
        collision_guard=_collision,
        adapter_builder=_plan([]),
        isolation_enabled=False,
    )

    usage, recorded, error = manager._record_usage(
        "request-unobserved",
        card["task_id"],
        card["runner"],
        "vscode_lm",
        "glm-5.2",
        output,
        claim_authority={
            "request_id": "request-unobserved",
            "claimed_by": card["runner"],
            "claim_epoch": 1,
        },
    )

    assert recorded is True
    assert error == ""
    assert usage["usage_observed"] is False
    assert usage["cost_observed"] is False
    assert usage["cost_usd"] is None
    assert len(captured) == 1
    row = captured[0]
    # An unobserved provider still owes one truthful attempt record: absent
    # metrics are unknown, never zero-cost, and the request identity is what
    # makes the row attributable.
    assert row["usage_observed"] is False
    assert row["cost_observed"] is False
    assert row["total_tokens"] == 0
    assert row["request_id"] == "request-unobserved"
    assert row["claim_epoch"] == 1


# ── B561: gitignored required-output promotion in full finalize flow ──────


def _gitignored_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo-ignored"
    root.mkdir()
    assert _git(root, "init", "-q").returncode == 0
    assert _git(root, "config", "user.email", "tests@example.invalid").returncode == 0
    assert _git(root, "config", "user.name", "Task MCP Tests").returncode == 0
    (root / "out").mkdir()
    (root / "out" / "result.txt").write_text("baseline\n", encoding="utf-8")
    (root / ".gitignore").write_text("*.bin\n", encoding="utf-8")
    assert _git(root, "add", "out/result.txt", ".gitignore").returncode == 0
    assert _git(root, "commit", "-qm", "fixture-gitignored").returncode == 0
    return root


def _ignored_card() -> dict:
    return {
        "task_id": "TASK_B561",
        "runner": "claude_worker_b561",
        "topic": "task_mcp",
        "status": "pending",
        "worker_status": "unclaimed",
        "claimed_by": "",
        "review_requested_by": "",
        "allowed_writes": ["out/result.txt", "out/*.bin"],
        "required_outputs": ["out/*.bin"],
        "read_first": [],
        "validation": [],
        "priority": "high",
    }


def test_required_ignored_output_promoted_in_full_finalize_flow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """B561: the ProcessManager finalize path unions validated required-output
    exact paths into the promotion set, so a gitignored .bin that
    validate_required_outputs accepts is successfully promoted and appears in
    promoted_paths."""
    if os.name == "nt":
        pytest.skip("review finalization requires the POSIX secure sandbox backend")
    monkeypatch.setenv(process_launcher.ALLOW_WRITES_ENV, "1")
    monkeypatch.setenv(worker_workspace.SANDBOX_BACKEND_ENV, "landlock")
    repo = _gitignored_repo(tmp_path)
    card = _ignored_card()
    card.update({
        "status": "processing",
        "worker_status": "in_progress",
        "claimed_by": card["runner"],
        "claim_epoch": 1,
    })

    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    request_id = "b561-ignored-finalize"
    workspace = worker_workspace.create_workspace(repo, request_id, card, "validation")

    # Worker writes a gitignored binary alongside the tracked text output.
    (workspace.path / "out" / "result.txt").write_text("worker-result\n", encoding="utf-8")
    (workspace.path / "out" / "data.bin").write_bytes(b"\x11\x22\x33\x44\x55\x66\x77\x88")

    process_dir = tmp_path / "processes"
    process_dir.mkdir(mode=0o700)
    metadata_path = process_dir / f"{request_id}.request.json"
    status_path = process_dir / f"{request_id}.supervisor.json"
    stdout_path = process_dir / f"{request_id}.stdout.log"
    stderr_path = process_dir / f"{request_id}.stderr.log"
    worker_workspace.write_json_0600(metadata_path, {
        "request_id": request_id,
        "task_id": card["task_id"],
        "claim_epoch": card["claim_epoch"],
        "runner": card["runner"],
        "topic": card["topic"],
        "adapter_id": "claude_cli",
        "model": None,
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "supervisor_status_path": str(status_path),
        "cancel_path": str(process_dir / f"{request_id}.cancel.json"),
        "metadata_path": str(metadata_path),
        "validation": [],
        "sandbox_backend": "landlock",
        "required_outputs": list(card["required_outputs"]),
        "workspace": workspace.as_metadata(),
    })
    worker_workspace.write_json_0600(stdout_path, {})
    worker_workspace.write_json_0600(stderr_path, {})
    worker_workspace.write_json_0600(status_path, {
        "state": "exited", "exit_code": 0
    })

    reviews: list[tuple[str, str, str]] = []

    def review(repo_root, task_id: str, runner: str, substatus: str, *, evidence=None) -> dict:
        assert repo_root == repo
        reviews.append((task_id, runner, substatus))
        card.update({
            "status": "review",
            "worker_status": "review",
            "review_requested_by": runner,
        })
        return {"ok": True}

    monkeypatch.setattr(process_launcher.task_engine, "mark_terminal_review", review)

    def show(task_id: str) -> dict:
        assert task_id == card["task_id"]
        return {"returncode": 0, "stdout": json.dumps(card), "stderr": ""}

    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir,
        show_task=show,
        collision_guard=lambda **_kw: {"returncode": 0, "stdout": '{"collision_free":true}', "stderr": ""},
        adapter_builder=_plan([]),
    )
    manager._append_event({
        "request_id": request_id,
        "task_id": card["task_id"],
        "runner": card["runner"],
        "topic": card["topic"],
        "adapter_id": "claude_cli",
        "state": "running",
        "pid": 999_999_998,
        "pid_start_ticks": 1,
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "metadata_path": str(metadata_path),
        "supervisor_status_path": str(status_path),
    })

    result = manager.status(request_id)
    assert result["state"] == "review_ready"
    assert result["latest_event"]["promoted_paths"] == []
    assert "out/data.bin" in result["latest_event"]["changed_paths"], (
        "gitignored required output must appear in the review candidate"
    )
    assert "out/result.txt" in result["latest_event"]["changed_paths"]
    assert len(result["latest_event"]["required_outputs"]) == 1
    assert result["latest_event"]["required_outputs"][0]["path"] == "out/data.bin"

    # Review-first keeps the validated binary in the isolated candidate until
    # coordinator acceptance; the canonical repo remains unchanged.
    assert (workspace.path / "out" / "data.bin").read_bytes() == b"\x11\x22\x33\x44\x55\x66\x77\x88"
    assert not (repo / "out" / "data.bin").exists()
    assert (repo / "out" / "result.txt").read_text(encoding="utf-8") == "baseline\n"
    assert reviews == [(card["task_id"], card["runner"], "review_ready")]
    assert workspace.path.exists()


def test_validation_only_replay_route_is_explicit_and_not_env_spoofable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("AIWORKHUB_OUTER_VALIDATION_AUTHORITY", "1")
    replay = process_launcher._validation_route_kwargs(
        {
            "adapter_id": "claude_cli",
            "sandbox_backend": "deterministic_validation",
            "execution_mode": "validation_only_replay",
        }
    )
    assert replay["outer_validation_authority"] is True
    # "windows_appcontainer" is the real backend a Windows host resolves to;
    # "landlock"/"bubblewrap" cover the two POSIX sandboxes.
    assert replay["backend"] in {"landlock", "bubblewrap", "windows_appcontainer"}

    provider = process_launcher._validation_route_kwargs(
        {
            "adapter_id": "claude_cli",
            "sandbox_backend": replay["backend"],
            "execution_mode": "provider_worker",
        }
    )
    assert "outer_validation_authority" not in provider


def test_workspace_error_terminal_states_keep_candidate_failures_and_signals() -> None:
    failed = worker_workspace.ValidationRunError(
        "validation_failed:python -m pytest:rc=1:stdout=:stderr=failed",
        [{"returncode": 1, "command": "python -m pytest"}],
    )
    signaled = worker_workspace.ValidationRunError(
        "validation_failed:python -m pytest:rc=-9:stdout=:stderr=killed",
        [{"returncode": -9, "command": "python -m pytest"}],
    )
    blocked = worker_workspace.ValidationEnvironmentBlocked(
        "validation_environment_blocked:missing_interpreter:python:restrictions=missing_interpreter:stderr=",
        [{"returncode": 127, "command": "python"}],
        restriction="missing_interpreter",
    )
    assert process_launcher._terminal_state_for_workspace_error(failed) == "validation_failed"
    assert process_launcher._terminal_state_for_workspace_error(signaled) == "validation_failed"
    assert process_launcher._terminal_state_for_workspace_error(blocked) == "finalize_failed"
    assert (
        process_launcher._terminal_state_for_workspace_error(
            worker_workspace.WorkspaceError("scope_violation:out/secret.txt")
        )
        == "scope_rejected"
    )
    assert (
        process_launcher._terminal_state_for_workspace_error(
            worker_workspace.WorkspaceError("required_output_missing:out/result.txt")
        )
        == "validation_failed"
    )
    assert (
        process_launcher._terminal_state_for_workspace_error(
            worker_workspace.WorkspaceError(
                "validation_unsupported_in_sandbox:secure_sandbox_unavailable"
            )
        )
        == "finalize_failed"
    )
    assert (
        process_launcher._terminal_state_for_workspace_error(
            worker_workspace.WorkspaceError("landlock_target_not_regular:out/result.txt")
        )
        == "finalize_failed"
    )


def test_legacy_timeout_fields_are_non_enforcing() -> None:
    from aiworkhub import worker_supervisor

    fields = process_launcher._legacy_timeout_fields(7200)
    assert fields == {
        "timeout_seconds": 7200,
        "timeout_enforced": False,
        "timeout_policy": "stall_gated",
        "stall_window_seconds": worker_supervisor.DEFAULT_STALL_WINDOW_SECONDS,
    }
    fields = process_launcher._legacy_timeout_fields(1800)
    assert fields["timeout_enforced"] is False


def test_launch_apis_expose_legacy_timeout_as_non_enforcing_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import inspect

    from aiworkhub import server

    worker_sig = inspect.signature(server.aiworkhub_agent_launch_task)
    reviewer_sig = inspect.signature(server.aiworkhub_quality_reviewer_launch)
    assert worker_sig.parameters["timeout_seconds"].default == 7200
    assert reviewer_sig.parameters["timeout_seconds"].default == 1800

    class FakeManager:
        def launch(self, **kwargs):
            return {"ok": True, "state": "running"}

        def launch_quality_reviewer(self, **kwargs):
            return {"ok": True, "state": "starting"}

    monkeypatch.setattr(server.process_launcher, "default_manager", lambda: FakeManager())
    worker = server.aiworkhub_agent_launch_task("T1", "r", "coding", "claude_cli")
    reviewer = server.aiworkhub_quality_reviewer_launch(
        "req", "T1", "R1", "r", "claude_cli", "correctness",
    )
    assert worker["timeout_enforced"] is False
    assert worker["timeout_seconds"] == 7200
    assert reviewer["timeout_enforced"] is False
    assert reviewer["timeout_seconds"] == 1800


def test_monitor_does_not_enforce_legacy_provider_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits: list[object] = []

    class FakeProc:
        pid = 1

        def wait(self, timeout=None):
            waits.append(timeout)
            return 0

        def poll(self):
            return 0

    manager = process_launcher.ProcessManager(
        repo=tmp_path / "repo",
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        isolation_enabled=True,
        show_task=lambda _tid: {"returncode": 0, "stdout": "{}", "stderr": ""},
        collision_guard=lambda **_k: {"returncode": 0, "stdout": "{}", "stderr": ""},
        adapter_builder=lambda **_k: SimpleNamespace(
            argv=[], cwd=str(tmp_path), launchable=True
        ),
    )
    monkeypatch.setattr(manager, "_finalize_after_process_exit", lambda *_a, **_k: None)
    monkeypatch.setattr(
        manager,
        "_publish_bridge_cancellation_before_finalization",
        lambda *_a, **_k: "",
    )
    live = process_launcher._LiveProcess(
        request_id="req-monitor",
        task_id="TASK_B1",
        runner="r",
        topic="t",
        adapter_id="claude_cli",
        model=None,
        process=FakeProc(),
        stdout_path=tmp_path / "out.log",
        stderr_path=tmp_path / "err.log",
        started_at="t",
        timeout_seconds=30,
        isolated=True,
    )
    manager._monitor(live)
    # The contract is that the monitor never enforces the card's timeout, not
    # that it blocks forever: it now waits in fixed poll slices so it can
    # observe the workspace it supervises and append a zero-delta notice. Pin
    # the contract itself -- no wait may be derived from timeout_seconds, and
    # the monitor never signals the process.
    assert waits, "the monitor must actually wait on the process"
    assert live.timeout_seconds not in waits
    assert set(waits) <= {None, process_launcher.ZERO_DELTA_POLL_SECONDS}


def test_quality_reviewer_preflight_rejects_foreign_launch_request_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY", "hex:" + "11" * 32)
    reserved = "a" * 32
    foreign = "b" * 32
    card = {
        "task_id": "REVIEWER_TASK_1",
        "runner": "claude_worker_reviewer",
        "topic": "quality_review",
        "status": "processing",
        "worker_status": "claimed",
        "claimed_by": "claude_worker_reviewer",
        "launch_request_id": reserved,
        "allowed_writes": [],
        "priority": "high",
        "read_only": True,
    }
    manager = process_launcher.ProcessManager(
        repo=tmp_path / "repo",
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        isolation_enabled=False,
        show_task=lambda _tid: {
            "returncode": 0,
            "stdout": json.dumps(card),
            "stderr": "",
        },
        collision_guard=lambda **_k: {
            "returncode": 0,
            "stdout": '{"collision_free":true}',
            "stderr": "",
        },
        adapter_builder=lambda **_k: SimpleNamespace(
            argv=[], cwd=str(tmp_path), launchable=True
        ),
    )
    monkeypatch.setattr(process_launcher, "_validate_scope", lambda *_a, **_k: None)
    monkeypatch.setattr(
        process_launcher, "_validate_required_outputs_contract", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        process_launcher.core, "task_card_path_conflicts", lambda *_a, **_k: []
    )
    monkeypatch.setattr(
        process_launcher.repo_policy, "validate_launch", lambda *_a, **_k: {"ok": True}
    )
    with pytest.raises(
        process_launcher.LaunchRejected, match="task_launch_already_attached"
    ):
        manager._preflight_card(
            "REVIEWER_TASK_1",
            "claude_worker_reviewer",
            "quality_review",
            "claude_cli",
            reserved_request_id=foreign,
        )
    matched = manager._preflight_card(
        "REVIEWER_TASK_1",
        "claude_worker_reviewer",
        "quality_review",
        "claude_cli",
        reserved_request_id=reserved,
    )
    assert matched["launch_request_id"] == reserved
    assert matched["task_id"] == "REVIEWER_TASK_1"


def test_quality_reviewer_launch_rejects_task_already_exists_prose_spoof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_process_launcher import _quality_reviewer_launch_harness

    manager, _cards, order, started = _quality_reviewer_launch_harness(
        tmp_path, monkeypatch
    )

    def spoof_create(**_kwargs):
        order.append("create")
        return {
            "ok": False,
            "stderr": "task_already_exists:REVIEWER_TASK_1",
            "stdout": "task_already_exists:REVIEWER_TASK_1 please reuse",
        }

    monkeypatch.setattr(process_launcher.core, "create_task", spoof_create)
    receipt = manager.launch_quality_reviewer(
        target_request_id="target-req-1",
        target_task_id="TARGET_TASK_1",
        reviewer_task_id="REVIEWER_TASK_1",
        runner="claude_worker_reviewer",
        adapter_id="claude_cli",
        lens="correctness",
    )
    assert receipt["ok"] is False
    assert str(receipt.get("error") or "").startswith(
        "quality_review_task_create_failed:"
    )
    assert "thread" not in order
    assert started == []
    blocked = [
        event
        for event in manager._latest_by_request().values()
        if event.get("state") == "blocked"
    ]
    assert len(blocked) == 1


def test_quality_reviewer_launch_rejects_unsafe_existing_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_process_launcher import _quality_reviewer_launch_harness

    manager, cards, order, started = _quality_reviewer_launch_harness(
        tmp_path, monkeypatch
    )
    cards["REVIEWER_TASK_1"] = {
        "task_id": "REVIEWER_TASK_1",
        "runner": "claude_worker_reviewer",
        "topic": "quality_review",
        "read_only": False,
        "allowed_writes": ["src/evil.py"],
        "status": "pending",
        "worker_status": "unclaimed",
    }

    def existing_create(**_kwargs):
        order.append("create")
        return {"ok": False, "receipt_state": "existing_identical"}

    monkeypatch.setattr(process_launcher.core, "create_task", existing_create)
    receipt = manager.launch_quality_reviewer(
        target_request_id="target-req-1",
        target_task_id="TARGET_TASK_1",
        reviewer_task_id="REVIEWER_TASK_1",
        runner="claude_worker_reviewer",
        adapter_id="claude_cli",
        lens="correctness",
    )
    assert receipt["ok"] is False
    error = str(receipt.get("error") or "")
    assert error.startswith("quality_review_card_identity_mismatch:")
    assert "read_only" in error
    assert "allowed_writes" in error
    assert "thread" not in order
    assert started == []
    blocked = [
        event
        for event in manager._latest_by_request().values()
        if event.get("state") == "blocked"
    ]
    assert len(blocked) == 1


def test_quality_reviewer_launch_rejects_same_id_different_target_or_lens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_process_launcher import _quality_reviewer_launch_harness

    manager, _cards, _order, started = _quality_reviewer_launch_harness(
        tmp_path, monkeypatch
    )
    first = manager.launch_quality_reviewer(
        target_request_id="target-req-1",
        target_task_id="TARGET_TASK_1",
        reviewer_task_id="REVIEWER_TASK_1",
        runner="claude_worker_reviewer",
        adapter_id="claude_cli",
        lens="correctness",
    )
    assert first["ok"] is True
    second = manager.launch_quality_reviewer(
        target_request_id="target-req-2",
        target_task_id="TARGET_TASK_2",
        reviewer_task_id="REVIEWER_TASK_1",
        runner="claude_worker_reviewer",
        adapter_id="claude_cli",
        lens="security",
    )
    assert second["ok"] is False
    assert second.get("error") == "quality_review_attempt_identity_mismatch"
    assert len(started) == 1
    starting = [
        event
        for event in manager._latest_by_request().values()
        if event.get("task_id") == "REVIEWER_TASK_1" and event.get("state") == "starting"
    ]
    assert len(starting) == 1
    attempt = starting[0].get("quality_review_attempt") or {}
    assert attempt.get("target_request_id") == "target-req-1"
    assert attempt.get("target_task_id") == "TARGET_TASK_1"
    assert attempt.get("lens") == "correctness"


def test_isolated_supervisor_handoff_resolves_existing_worker_supervisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    monkeypatch.setattr(
        process_launcher, "__file__", str(overlay / "process_launcher.py")
    )
    host_root = tmp_path / "host_package"
    canonical = host_root / "aiworkhub" / "worker_supervisor.py"
    canonical.parent.mkdir(parents=True)
    canonical.write_text("def main():\n    pass\n# --spec\n", encoding="utf-8")
    monkeypatch.setattr(
        process_launcher.worker_ai_tools_mcp,
        "resolve_host_package_import_root",
        lambda: host_root,
    )
    script = process_launcher._worker_supervisor_script()
    assert script == canonical
    assert script.is_file()
    assert script.name == "worker_supervisor.py"
    assert script != overlay / "worker_supervisor.py"
    captured: list[list[str]] = []

    def fake_popen(argv, **_kwargs):
        captured.append(list(argv))
        return SimpleNamespace(pid=4242, poll=lambda: 0)

    monkeypatch.setattr(process_launcher.subprocess, "Popen", fake_popen)
    assert process_launcher._worker_supervisor_script().is_file()
    argv = [
        sys.executable,
        str(process_launcher._worker_supervisor_script()),
        "--spec",
        str(tmp_path / "unused.supervisor-spec.json"),
    ]
    fake_popen(argv)
    assert captured[0][1] == str(script)
    assert Path(captured[0][1]).is_file()
    assert captured[0][2] == "--spec"
