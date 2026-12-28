"""NF-2026-02932: a cancelled reserved (``starting``) request is never claimed.

Field case: ``aiworkhub_agent_cancel_task`` on a request still in its
reservation phase (ledger row ``starting``, pid 0) settled the row terminally,
but the in-flight launch later still ran ``claim_start_exact`` for the same
request and spawned the worker; until then a manager launch of the card was
refused ``duplicate_reserved_task``.

The race is driven with ``threading.Event`` handshakes and fake claim/spawn
hooks, never with fixed sleeps.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, process_launcher  # noqa: E402
from aiworkhub import process_launcher_ext8 as ext8  # noqa: E402
from aiworkhub import process_launcher_ext12 as gate  # noqa: E402
from aiworkhub import process_launcher_launch_isolated as launch_isolated  # noqa: E402
from aiworkhub import runtime_adapters, worker_workspace  # noqa: E402

RID = "5b1f3c0e9a2d4e7f8a6b1c2d3e4f5a60"
TID = "needfix-NF-2026-02932-fixture"
RUNNER = "claude_opus-5"
TOPIC = "cancel_reserved_launch"
ADAPTER = "claude_cli"
_JOIN_SECONDS = 30.0


def _manager(tmp_path: Path) -> process_launcher.ProcessManager:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "process_log.jsonl",
        process_dir=tmp_path / "proc",
        isolation_enabled=False,
    )


def _reserve(mgr: process_launcher.ProcessManager) -> None:
    """The ``starting`` row an admitted launch appends: no pid yet."""

    mgr._append_event({
        "request_id": RID,
        "task_id": TID,
        "runner": RUNNER,
        "topic": TOPIC,
        "adapter_id": ADAPTER,
        "state": "starting",
        "pid": 0,
        "reservation_expires_at_epoch": time.time() + 3600,
    })


@pytest.fixture(autouse=True)
def _writes_allowed(monkeypatch):
    monkeypatch.setattr(core, "writes_allowed", lambda: True)


@pytest.fixture()
def hooks(monkeypatch):
    """Fake claim and task-store transitions: every call is recorded."""

    calls: dict[str, list[tuple]] = {"claim": [], "spawn": [], "launch_failed": []}

    def fake_claim(repo, task_id, runner, topic, request_id=""):
        calls["claim"].append((task_id, request_id))
        return {"ok": True}

    def fake_launch_failed(repo, task_id, runner, *, reason="", request_id=""):
        calls["launch_failed"].append((task_id, reason, request_id))
        return {"ok": True}

    def fake_terminal(repo, task_id, runner, substatus, *, evidence=None, request_id=""):
        if not calls["claim"]:  # the real store moves no card nobody claimed
            return {"ok": False, "stderr": "not_processing"}
        return {"ok": True, "callback_enqueued": False}

    monkeypatch.setattr(process_launcher.task_engine, "claim_start_exact", fake_claim)
    monkeypatch.setattr(process_launcher.task_engine, "mark_launch_failed", fake_launch_failed)
    monkeypatch.setattr(process_launcher.task_engine, "mark_terminal_failure", fake_terminal)
    return calls


def _real_launch_manager(tmp_path: Path, monkeypatch, spawned: list) -> process_launcher.ProcessManager:
    """A real ``ProcessManager`` whose launch runs the real ``launch_isolated``.

    Its collaborators are faked the way tests/test_process_launcher_launch_isolated.py
    fakes them.  The reservation appends the ``starting`` row (pid 0) an
    admitted launch appends and holds the request in flight; any spawn is
    recorded in ``spawned`` and refused.
    """

    base = tmp_path.resolve()
    authority = base / "repo"
    root = base / "worktrees" / RID
    workspace = worker_workspace.WorkerWorkspace(
        request_id=RID,
        repo=authority,
        path=root / "worktree",
        home=root / "home",
        allowed_writes=("src/a.py",),
        parent_baseline={},
        workspace_baseline={},
    )
    for directory in (authority, workspace.path, workspace.home):
        directory.mkdir(parents=True, exist_ok=True)
    (workspace.home / "claude.json").write_text("{}", encoding="utf-8")
    plan = runtime_adapters.RuntimeAdapterPlan(
        adapter_id=ADAPTER,
        argv=[sys.executable, "-c", "pass"],
        cwd=str(workspace.path),
        executable=sys.executable,
        launchable=True,
        manual_only=False,
        validation_ok=True,
        validation_reason="",
        reasoning_decision=None,
        context_capacity=None,
        stdin_text="prompt-text",
    )
    runtime = SimpleNamespace(
        server_name="test-worker-mcp",
        tool_names=(),
        env={},
        audit_ledger_path=None,
        audit_hmac_key_path=None,
        claude_mcp_config_path=workspace.home / "claude.json",
        copilot_mcp_config_path=workspace.home / "copilot.json",
        codex_config_toml_path=workspace.home / "config.toml",
        kilo_config_path=workspace.home / "kilo.json",
        package_import_root=base,
    )

    class _Manager(process_launcher.ProcessManager):
        def _preflight_card(self, *_a, **_k):
            return {
                "request_id": RID,
                "allowed_writes": ["src/a.py"],
                "required_outputs": ["src/a.py"],
            }

        def _with_dependency_inputs(self, card):
            return dict(card)

        def _resolve_provider_env(self, _adapter_id, model):
            return None, model

        @contextlib.contextmanager
        def _launch_reservation(self, event):
            self._append_event({
                **event,
                "state": "starting",
                "pid": 0,
                "reservation_expires_at_epoch": time.time() + 3600,
            })
            with ext8.reservation_in_flight(str(event["request_id"])):
                yield

        def _terminal_authority_grant_path(self, request_id):
            return self.process_dir / f"{request_id}.authority.json"

        def _terminal_authority_key(self):
            return b"test-key"

        def _build_adapter(self, **_kwargs):
            return plan

        def _popen(self, argv, **_kwargs):
            spawned.append(("popen", list(argv)))
            raise AssertionError("a cancelled reservation must never spawn")

        def _monitor(self, _live):
            return None

    def _fake_spawn(*_a, **_k):
        spawned.append(("spawn_with_stdin_payload",))
        raise AssertionError("a cancelled reservation must never spawn")

    real_write_json = process_launcher.write_json_0600

    def _write_json(path, data):
        # Only cancel's own marker is written for real; launch artifacts are not.
        if str(path).endswith(gate.MARKER_SUFFIX):
            real_write_json(path, data)

    def _set(name, value):
        monkeypatch.setattr(process_launcher, name, value)

    monkeypatch.setattr(worker_workspace, "chmod_path", lambda *_a, **_k: None)
    monkeypatch.setattr(runtime_adapters, "probe_release", lambda _exe: {"ok": False})
    monkeypatch.setattr(launch_isolated, "spawn_with_stdin_payload", _fake_spawn)
    monkeypatch.setattr(process_launcher, "spawn_with_stdin_payload", _fake_spawn, raising=False)
    _set("launch_gates_open", lambda: True)
    _set("_validate_adapter_identity", lambda *_a: None)
    _set("validate_workforce_identity", lambda _r, _a, model, **_k: model)
    _set("_memory_launch_admission", lambda: {"admit": True})
    _set("_external_readonly_dirs", lambda *_a: [])
    _set("_task_authority_repo", lambda *_a: authority)
    _set("_launch_project_context", lambda *_a: None)
    _set("_launch_source_graph_request", lambda *_a: None)
    _set("_sandbox_backend_for_adapter", lambda _adapter_id: "landlock")
    _set("sandbox_argv", lambda _ws, _adapter, argv, **_k: list(argv))
    _set("create_workspace", lambda *_a: workspace)
    _set("build_residual_contract_manifest", lambda *_a: [])
    _set("_materialize_worker_rework_overlay", lambda *_a, **_k: (None, None))
    _set("_materialize_crash_retry_packet", lambda *_a, **_k: (None, None))
    _set("_provision_worker_mcp_runtime_for_authority", lambda *_a, **_k: runtime)
    _set("_worker_mcp_source_graph_targets", lambda _context: ("src/a.py",))
    _set("_worker_mcp_session_topic", lambda *_a: "topic")
    _set("build_worker_prompt", lambda **_k: "prompt-text")
    _set("worker_launch_env", lambda *_a, **_k: dict(os.environ))
    _set("worker_temp_environment", lambda _repo, _request_id: {})
    _set("worker_validation_affordance_env", lambda *_a, **_k: {})
    _set("_worker_launch_cwd", lambda path: str(path))
    _set("_worker_supervisor_script", lambda: base / "supervisor.py")
    _set("_touch_0600", lambda path: Path(path).write_text("", encoding="utf-8"))
    _set("chmod_path", lambda *_a: None)
    _set("write_json_0600", _write_json)
    _set("_write_terminal_authority_grant", lambda *_a, **_k: None)
    _set("_release_launch_request_resources", lambda **_k: [])
    _set("_pid_start_ticks", lambda _pid: 123)
    _set("process_group_launch_kwargs", lambda _name: {})
    _set("_terminate_process_group", lambda *_a, **_k: None)

    return _Manager(
        repo=authority,
        process_log_path=base / "process_log.jsonl",
        process_dir=base / "proc",
        isolation_enabled=False,
    )


def test_cancelled_reservation_is_never_claimed_or_spawned(tmp_path, monkeypatch, hooks):
    """The real launch, held at its pre-claim gate, is cancelled and then released."""

    spawned: list = []
    mgr = _real_launch_manager(tmp_path, monkeypatch, spawned)
    reached, release = threading.Event(), threading.Event()
    held: dict = {}
    original_gate = gate.raise_if_cancelled

    def _held_gate(manager, request_id, outcome):
        if outcome == gate.CANCELLED_BEFORE_CLAIM and "request_id" not in held:
            held["request_id"] = request_id
            reached.set()
            if not release.wait(_JOIN_SECONDS):
                held["error"] = "release_never_signalled"
        return original_gate(manager, request_id, outcome)

    # launch_isolated imports this module as ``_cancel_gate`` at call time, so
    # the patch lands on the very gate the real launch passes before its claim.
    monkeypatch.setattr(gate, "raise_if_cancelled", _held_gate)
    out: dict = {}

    def _run_launch():
        try:
            out["reply"] = process_launcher.ProcessManager._launch_isolated(
                mgr,
                task_id=TID,
                runner="claude",
                topic=TOPIC,
                adapter_id=ADAPTER,
                model=None,
                owner_prompt="",
                timeout_seconds=120,
            )
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertions
            out["raised"] = exc
        finally:
            # A launch that ended before the gate must not leave the test waiting.
            reached.set()

    launch = threading.Thread(target=_run_launch, daemon=True)
    launch.start()
    try:
        assert reached.wait(_JOIN_SECONDS)
        assert held.get("request_id") == RID, out
        # Precondition: the in-flight reservation does block a second launch.
        with pytest.raises(process_launcher.LaunchRejected, match="duplicate_reserved_task"):
            mgr._assert_no_duplicate_task(TID)

        reply = mgr.cancel(RID, reason="owner_cancelled")

        # NF-2026-03320: the ledger names the cancel, not a finalizer fault.
        assert reply["state"] == "cancelled", reply
        assert gate.reserved_launch_cancelled(mgr, RID)
        # The launch is still in flight, yet a fresh launch is not refused
        # as a duplicate of the cancelled reservation.
        assert ext8.request_in_flight(RID)
        mgr._assert_no_duplicate_task(TID)
    finally:
        release.set()
        launch.join(_JOIN_SECONDS)
    assert not launch.is_alive()
    assert "error" not in held, held
    assert "raised" not in out, out
    result = out["reply"]
    assert hooks["claim"] == []
    assert spawned == []
    assert hooks["launch_failed"] == []
    assert result["launch_outcome"] == gate.CANCELLED_BEFORE_CLAIM, result
    assert result["provider_spawned"] is False
    assert result["state"] == "cancelled"
    assert result["claimed_task_transition"] == "not_claimed"
    # The cancel settled the reservation once; the stopped launch adds no row.
    tail = process_launcher.split_lifecycle_tail(mgr._request_events(RID))[0]
    assert tail["state"] == reply["state"]
    assert "finalize" not in str([tail.get(k) for k in ("error", "diagnostic", "failure_kind")])


def test_fresh_launch_after_cancel_is_not_refused_duplicate(tmp_path, hooks):
    mgr = _manager(tmp_path)
    _reserve(mgr)
    with ext8.reservation_in_flight(RID):
        mgr.cancel(RID)
    mgr._assert_no_duplicate_task(TID)


def test_cancel_after_claim_stops_spawn_and_releases_the_card(tmp_path, hooks):
    mgr = _manager(tmp_path)
    _reserve(mgr)
    with ext8.reservation_in_flight(RID):
        gate.raise_if_cancelled(mgr, RID, gate.CANCELLED_BEFORE_CLAIM)
        process_launcher.task_engine.claim_start_exact(
            mgr.repo, TID, RUNNER, TOPIC, request_id=RID
        )
        mgr.cancel(RID)
        with pytest.raises(gate.LaunchCancelledBeforeClaim) as raised:
            gate.raise_if_cancelled(mgr, RID, gate.CANCELLED_BEFORE_SPAWN)
    reply = gate.abandon_cancelled_launch(
        mgr, raised.value, task_id=TID, runner=RUNNER, topic=TOPIC,
        adapter_id=ADAPTER, claimed=True, launch_implemented=True,
    )
    assert raised.value.outcome == gate.CANCELLED_BEFORE_SPAWN
    assert hooks["claim"] == [(TID, RID)]
    assert len(hooks["launch_failed"]) == 1
    task_id, reason, request_id = hooks["launch_failed"][0]
    assert (task_id, request_id) == (TID, RID)
    assert reason.startswith(gate.CANCELLED_BEFORE_SPAWN)
    assert reply["claimed_task_transition"] == "launch_failed"
    assert reply["state"] == "cancelled"


def test_uncancelled_reservation_passes_the_gate(tmp_path, hooks):
    mgr = _manager(tmp_path)
    _reserve(mgr)
    assert gate.cancel_cause(mgr, RID) == ""
    gate.raise_if_cancelled(mgr, RID, gate.CANCELLED_BEFORE_CLAIM)
    assert not gate.reserved_launch_cancelled(mgr, RID)


def test_marker_is_written_only_for_an_unspawned_reservation(tmp_path):
    mgr = _manager(tmp_path)
    row = {"state": "starting", "task_id": TID}
    assert gate.record_reserved_cancel(mgr, RID, {**row, "state": "running"}, 0, "r") is None
    assert gate.record_reserved_cancel(mgr, RID, row, 4242, "r") is None
    assert not gate.reserved_launch_cancelled(mgr, RID)
    assert gate.record_reserved_cancel(mgr, RID, row, 0, "r") is None
    assert gate.reserved_launch_cancelled(mgr, RID)


def test_cancelled_reservation_still_starting_does_not_block_a_fresh_launch(tmp_path):
    """Cancel recorded but its finalize deferred: the row is still ``starting``."""

    mgr = _manager(tmp_path)
    _reserve(mgr)
    with ext8.reservation_in_flight(RID):
        with pytest.raises(process_launcher.LaunchRejected, match="duplicate_reserved_task"):
            mgr._assert_no_duplicate_task(TID)
        latest = mgr._latest_by_request()[RID]
        assert gate.record_reserved_cancel(mgr, RID, latest, 0, "owner_cancelled") is None
        assert mgr._latest_by_request()[RID]["state"] == "starting"
        mgr._assert_no_duplicate_task(TID)
        with pytest.raises(gate.LaunchCancelledBeforeClaim, match="cancel_marker"):
            gate.raise_if_cancelled(mgr, RID, gate.CANCELLED_BEFORE_CLAIM)


def test_unreadable_marker_keeps_the_duplicate_guard_closed(tmp_path, monkeypatch):
    """A marker nobody can read is no proof of a cancel: the guard still refuses.

    The launch-side gate reads the same unreadable marker as cancelled, so the
    reservation is neither claimed nor silently treated as released.
    """

    mgr = _manager(tmp_path)
    _reserve(mgr)

    class _UnreadableMarker:
        def lstat(self):
            raise PermissionError("marker location denied")

    monkeypatch.setattr(gate, "marker_path", lambda *_a, **_k: _UnreadableMarker())
    with ext8.reservation_in_flight(RID):
        with pytest.raises(process_launcher.LaunchRejected, match="duplicate_reserved_task"):
            mgr._assert_no_duplicate_task(TID)
        assert not gate.reserved_launch_cancelled(mgr, RID)
        assert gate.cancel_cause(mgr, RID).startswith("cancel_marker_unreadable:")
