"""NF-2026-03312: a contained worker's env-skipped rows run on the host stage while it lives.

Measured: a test the AppContainer lane env-skips ran on the host only in the
finalizer, after the worker stopped, so its failure always cost a paid rework
attempt. Now ``validation_run`` of a Windows AppContainer worker runs those
declared rows on the EXISTING pre-review host stage after a green contained run
of every row, and hands the worker the failing node ids in the same attempt.
The worker-time result is archived (never final), the finalizer's own stage
reuses its passed rows, every failure of the worker-time run itself is the
advisory ``unavailable`` state, and the card comes from the canonical store.
"""

from __future__ import annotations

import dataclasses
import importlib
import json
import os
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import host_validation_stage as hvs  # noqa: E402
from aiworkhub import task_store  # noqa: E402
from aiworkhub import validation_runner, validation_skip_audit as audit  # noqa: E402
from aiworkhub import worker_ai_tools_mcp as w  # noqa: E402
from aiworkhub import worker_host_env_skip as hes  # noqa: E402
from aiworkhub import worker_workspace as ww  # noqa: E402
from aiworkhub.successful_rework_recovery import (  # noqa: E402
    capture_candidate_paths,
    captured_path_hashes,
)


def _ensure_deepseek_credentials_stub() -> None:
    """Install a stub only when the real module is genuinely unimportable."""
    try:
        importlib.import_module("aiworkhub.deepseek_credentials")
        return
    except ImportError:
        pass
    stub = types.ModuleType("aiworkhub.deepseek_credentials")

    class CredentialError(Exception):
        pass

    def load_credential(repo=None):  # noqa: ANN001, ARG001
        raise CredentialError("deepseek_credential_stub_environment")

    def adapter_readiness(repo=None):  # noqa: ANN001, ARG001
        return {"ok": True, "readonly": True, "adapters": []}

    stub.CredentialError = CredentialError
    stub.load_credential = load_credential
    stub.adapter_readiness = adapter_readiness
    sys.modules["aiworkhub.deepseek_credentials"] = stub


_ensure_deepseek_credentials_stub()

from aiworkhub import process_launcher  # noqa: E402
from aiworkhub.worker_workspace import WorkspaceError  # noqa: E402

REQUEST = "req_nf03312_0123456789"
TASK = "TASK_NF03312"
RUNNER = "claude_opus-5"
LANE_TEST = "tests/test_sandbox_lane.py"
COMMAND = f"python -m pytest -q -n 0 -p no:cacheprovider {LANE_TEST}"
PACKET_ONLY = f"python -m pytest -q -n 0 {LANE_TEST}"
CHANGED = "src/aiworkhub/fixed.py"
FAILING_NODE = f"{LANE_TEST}::test_native_git"
CARD: dict[str, Any] = {
    "task_id": TASK,
    "validation": [COMMAND],
    "worker_status": "claimed",
    "claimed_by": RUNNER,
    "launch_request_id": REQUEST,
}

SANDBOX_SKIP = f"""\
.s
=========================== short test summary info ===========================
SKIPPED [1] {LANE_TEST}:41: AppContainer lane cannot nest the sandbox
1 passed, 1 skipped in 0.10s
"""
HOST_GREEN = "..\n2 passed in 0.10s\n"
HOST_RED = f"""\
.F
=========================== short test summary info ===========================
FAILED {FAILING_NODE} - assert 0
1 failed, 1 passed in 0.10s
"""
PLAIN_GREEN = "..\n2 passed in 0.10s\n"
_REAL_RUN_HOST_STAGE = hvs.run_host_stage


def _lane_row(stdout: str, command: str = COMMAND) -> dict[str, Any]:
    return {
        "command": command,
        "declared_command": command,
        "declared_argv": command.split(),
        "returncode": 0,
        "duration_seconds": 0.1,
        "sandbox_backend": ww.WINDOWS_APPCONTAINER_BACKEND,
        "stdout_tail": stdout,
        "stderr_tail": "",
        **validation_runner.pytest_validation_evidence(stdout, 0),
    }


def _skip_row(command: str = COMMAND) -> dict[str, Any]:
    """A green lane row whose test the sandbox env-skipped, routed to the host stage."""
    row = audit.apply_env_skip_audit(_lane_row(SANDBOX_SKIP, command), SANDBOX_SKIP, changed_paths=set)
    assert row[audit.HOST_STAGE_COMMAND] == command
    return row


class _Stage:
    """The real stage on a fake candidate tree whose host runner prints *output*."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.tree = root / "cand_tree"
        self.db = root / "runtime" / "hub.sqlite"
        self.calls: list[dict[str, Any]] = []
        self.argvs: list[list[str]] = []
        self.output = HOST_GREEN
        self.returncode = 0
        self.explode = False
        self.during: Any = None

    def ops(self, paths: Any = ()) -> hvs.TreeOps:
        def build_candidate() -> hvs.TreeHandle:
            if self.explode:
                raise RuntimeError("candidate_tree_unbuildable")
            (self.tree / "tests").mkdir(parents=True, exist_ok=True)
            return hvs.TreeHandle(path=self.tree, record={}, changed=lambda: [], cleanup=lambda: None)

        def build_base() -> hvs.TreeHandle:
            raise AssertionError("no sweep, so no base tree")

        return hvs.TreeOps(
            build_candidate=build_candidate,
            build_base=build_base,
            candidate_paths=tuple(sorted(paths)),
        )

    def runner(self, argv, cwd):  # noqa: ANN001, ARG002
        self.argvs.append(list(argv))
        if self.during is not None:
            self.during()
        return {
            "argv": list(argv),
            "returncode": self.returncode,
            "timed_out": False,
            "duration_seconds": 1.0,
            "stdout_tail": self.output,
            "stderr_tail": "",
        }

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(dict(kwargs))
        kwargs.update(
            runner=self.runner,
            python="python",
            db_path=self.db,
            cpu_capacity=8,
            resource_kwargs={"is_alive": lambda _pid: True, "poll_seconds": 0.01},
        )
        return _REAL_RUN_HOST_STAGE(**kwargs)


class _Env:
    """One contained worker: canonical repo, worktree, sealed packet and lane rows."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch, stage: _Stage) -> None:
        self.root = root
        self.stage = stage
        self.worktree = root / "wt"
        (self.worktree / "src" / "aiworkhub").mkdir(parents=True)
        (self.worktree / CHANGED).write_text("VALUE = 1\n", encoding="utf-8")
        (root / "tests").mkdir(parents=True, exist_ok=True)
        (root / LANE_TEST).write_text("def test_native_git():\n    pass\n", encoding="utf-8")
        self.home = root / "home"
        self.home.mkdir()
        self.card: dict[str, Any] = dict(CARD)
        self.card_reads: list[tuple[Path, str]] = []
        self.lane_rows: dict[str, dict[str, Any]] = {COMMAND: _skip_row()}
        self.lane_calls = 0
        self.packet_validation = [COMMAND]
        self.write_packet()
        monkeypatch.setattr(ww, "run_validations", self._run_validations)
        monkeypatch.setattr(ww, "changed_paths", lambda _ws, **_kw: [CHANGED])
        monkeypatch.setattr(task_store, "get_task", self._get_task)
        monkeypatch.setattr(w, "_auto_attach_exit_preflight", lambda _ctx: {"auto_attached": True})
        self.ctx = w.WorkerToolContext(
            task_id=TASK,
            runner=RUNNER,
            topic="worker_validation_run",
            request_id=REQUEST,
            repo=self.worktree,
            authority_repo=root,
            source_graph_targets=(),
            session_topic="s",
            audit_ledger_path=None,
            audit_hmac_key_path=None,
            contract_packet_path=self.home / "packet.json",
            contained_worker=ww.WINDOWS_APPCONTAINER_BACKEND,
            contained_worker_adapter="claude_cli",
        )

    def write_packet(self) -> None:
        payload = {
            "schema_id": ww.WORKER_CONTRACT_PACKET_SCHEMA,
            "request_id": REQUEST,
            "allowed_writes": [CHANGED],
            "required_outputs": [],
            "validation": list(self.packet_validation),
            "read_only": False,
            "parent_baseline": {},
            "workspace_baseline": {},
            "inherited_rework_paths": [],
            "base_oid": "b" * 40,
        }
        (self.home / "packet.json").write_text(json.dumps(payload), encoding="utf-8")

    def _get_task(self, root: Any, task_id: str, **_kw: Any) -> dict[str, Any] | None:
        self.card_reads.append((Path(root), task_id))
        return dict(self.card)

    def _run_validations(self, workspace, commands, **route):  # noqa: ANN001
        assert route["backend"] == ww.WINDOWS_APPCONTAINER_BACKEND
        self.lane_calls += 1
        return [dict(self.lane_rows.get(command) or _lane_row(PLAIN_GREEN, command)) for command in commands]

    def run(self) -> dict[str, Any]:
        return w.validation_run(self.ctx, index="all")

    def finalizer_workspace(self) -> SimpleNamespace:
        return SimpleNamespace(
            base_oid="b" * 40,
            path=self.worktree,
            allowed_writes=(CHANGED,),
            repo=self.root,
            home=self.root / "fhome",
        )

    def changed_path_hashes(self) -> dict[str, Any]:
        return captured_path_hashes(capture_candidate_paths(self.worktree, [CHANGED]))


@pytest.fixture(autouse=True)
def _isolated_memo() -> None:
    w._validation_memo_reset()
    hes.reset()
    yield
    w._validation_memo_reset()
    hes.reset()


@pytest.fixture(autouse=True)
def _mute_chmod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
    if hasattr(os, "fchmod"):
        monkeypatch.setattr(os, "fchmod", lambda *a, **k: None)


@pytest.fixture
def stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Stage:
    fake = _Stage(tmp_path)
    monkeypatch.setattr(hvs, "run_host_stage", fake)
    monkeypatch.setattr(hvs, "workspace_tree_ops", lambda _ws, _card, paths, **_kw: fake.ops(paths))
    monkeypatch.setattr(hvs.hub_resource_queue, "default_db_path", lambda _root: fake.db)
    return fake


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: _Stage) -> _Env:
    return _Env(tmp_path, monkeypatch, stage)


def _directory(env: _Env) -> Path:
    return hvs.stage_dir(env.root, REQUEST)


def _superseded(env: _Env) -> list[Path]:
    return sorted(_directory(env).glob("result.superseded.*.json"))


class _Heartbeat:
    def __init__(self) -> None:
        self.notes: list[tuple[str, int]] = []

    def note(self, phase: str = "", total: int = 0) -> None:
        self.notes.append((phase, total))


class _Launcher:
    def __init__(self, repo: Path, card: dict[str, Any]) -> None:
        self.repo = repo
        self.card = card

    def _show_task(self, _task_id: str) -> dict[str, Any]:
        return {"card": dict(self.card)}


def _finalize(env: _Env, monkeypatch: pytest.MonkeyPatch, heartbeat: _Heartbeat | None = None):
    monkeypatch.setattr(process_launcher, "_parse_card", lambda result, _task_id: result["card"])
    return hvs.env_skip_host_stage_before_review(
        _Launcher(env.root, env.card),
        {"task_id": TASK},
        REQUEST,
        env.finalizer_workspace(),
        [_skip_row()],
        env.changed_path_hashes(),
        heartbeat or _Heartbeat(),
    )


# ------------------------------------------------------------ red: same attempt


def test_red_host_run_hands_the_worker_the_failing_node_ids(env):
    env.stage.output, env.stage.returncode = HOST_RED, 1
    result = env.run()
    # The contained rows themselves were green; the host stage judged them red.
    assert [row["returncode"] for row in result["results"]] == [0]
    assert result["all_passed"] is False
    assert "exit_preflight" not in result
    record = result[hes.RESULT_KEY]
    assert record["schema_id"] == hvs.ENV_SKIP_RUN_SCHEMA_ID
    assert record["state"] == "failed" and FAILING_NODE in record["failed"]
    [failure] = record["failures"]
    assert failure["command"] == COMMAND
    assert failure["returncode"] == 1
    assert failure["failed_node_ids"] == [FAILING_NODE]
    assert FAILING_NODE in failure["stdout_tail"]
    assert len(failure["stdout_tail"]) <= hes.MAX_FAILURE_TAIL_CHARS
    # Only the canonical card's declared command ran, with the bounded CPU-slot wait.
    assert env.stage.argvs == [[*COMMAND.split(), audit.SKIP_REPORT_FLAG]]
    assert env.stage.calls[0]["resource_wait_seconds"] == hes.HOST_RESOURCE_WAIT_SECONDS
    assert env.card_reads == [(env.root, TASK)]


# ------------------------------------------------- green: recorded, then reused


def test_green_host_run_is_archived_and_reused_by_the_finalizer(env, monkeypatch):
    result = env.run()
    assert result["all_passed"] is True
    assert result["exit_preflight"] == {"auto_attached": True}
    record = result[hes.RESULT_KEY]
    assert record["state"] == "passed" and record["passed"] == [LANE_TEST]
    assert "failures" not in record
    # Never final: no result.json, only the archived copy row reuse reads.
    assert hvs.read_result(env.root, REQUEST) is None
    assert len(_superseded(env)) == 1
    assert not (_directory(env) / hvs.RUNNING_FILE).exists()
    # The finalizer's own stage reuses the passed row instead of running it again.
    final = _finalize(env, monkeypatch)
    assert final is not None and final["state"] == "passed"
    assert len(env.stage.argvs) == 1
    stored = hvs.read_result(env.root, REQUEST)
    assert stored[hvs.ROW_REUSE_KEY]["reused"] == 1 and stored[hvs.ROW_REUSE_KEY]["ran"] == 0


def test_unchanged_bytes_reuse_the_memo_and_the_run_limit_holds(env):
    first = env.run()
    second = env.run()
    assert second[hes.RESULT_KEY]["state"] == "passed"
    assert second[hes.RESULT_KEY]["unchanged_since_last_run"] is True
    assert len(env.stage.calls) == 1 and env.lane_calls == 1
    assert first[hes.RESULT_KEY]["state"] == "passed"
    for value in (2, 3, 4):
        (env.worktree / CHANGED).write_text(f"VALUE = {value}\n", encoding="utf-8")
        last = env.run()
    assert len(env.stage.calls) == hes.MAX_HOST_RUNS_PER_REQUEST
    assert last[hes.RESULT_KEY] == {"state": hes.UNAVAILABLE, "reason": hes.HOST_RUN_LIMIT}
    assert last["all_passed"] is True


# --------------------------------------------- unchanged when nothing routes


def test_no_routed_row_is_unchanged_and_never_reaches_the_stage(env, monkeypatch):
    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("no stage, no card read without a routed row")

    monkeypatch.setattr(hvs, "run_env_skip_stage_before_review", _boom)
    monkeypatch.setattr(hvs, "evidence_has_env_skip_routes", _boom)
    env.lane_rows = {}
    result = env.run()
    assert result["all_passed"] is True
    assert set(result) == {
        "ok", "tool", "schema_id", "declared_command_count", "candidate_bytes_sha256",
        "advisory_only", "acceptance_evidence", "results", "all_passed", "exit_preflight",
    }
    assert not set(hes.ROUTED_FIELDS) & set(result["results"][0])
    assert env.card_reads == [] and env.stage.calls == []
    assert not _directory(env).exists()


def test_routed_fields_are_kept_on_the_receipt_and_its_memo(env):
    first = env.run()["results"][0]
    for key in (audit.HOST_STAGE_COMMAND, audit.ENV_SKIP_CANONICAL):
        assert first[key] == _skip_row()[key]
    cached = env.run()["results"][0]
    assert cached["unchanged_since_last_run"] is True
    assert {key: cached[key] for key in hes.ROUTED_FIELDS if key in cached} == hes.routed_fields(
        _skip_row()
    )
    assert hes.routed_fields(_lane_row(PLAIN_GREEN)) == {}


def test_an_uncontained_worker_never_calls_the_host_hook(env, monkeypatch):
    from aiworkhub import worker_validation_reuse

    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("the host hook is for a contained worker only")

    monkeypatch.setattr(hes, "attach", _boom)
    monkeypatch.setattr(
        worker_validation_reuse, "run_for_worker_context",
        lambda *_a, **_kw: {"ok": False, "reason": "unavailable_here"},
    )
    monkeypatch.setattr(
        w, "_run_one_validation",
        lambda _ctx, **kw: {"index": kw["index"], "returncode": 0, **hes.routed_fields(_skip_row())},
    )
    ctx = dataclasses.replace(env.ctx, contained_worker="", contained_worker_adapter="")
    result = w.validation_run(ctx, index="all")
    assert result["all_passed"] is True and hes.RESULT_KEY not in result


# ------------------------------------------ advisory: never turns green red


def _unreadable(env: _Env, monkeypatch: pytest.MonkeyPatch) -> str:
    def _raise(*_a: Any, **_kw: Any) -> Any:
        raise task_store.TaskStoreError("store_locked")

    monkeypatch.setattr(task_store, "get_task", _raise)
    return "card_unreadable"


def _other_request(env: _Env, _monkeypatch: pytest.MonkeyPatch) -> str:
    env.card["launch_request_id"] = "req_someone_else"
    return "card_request_mismatch"


def _claim_gone(env: _Env, _monkeypatch: pytest.MonkeyPatch) -> str:
    env.card["worker_status"] = "review"
    return "card_claim_not_live"


def _other_task(env: _Env, _monkeypatch: pytest.MonkeyPatch) -> str:
    env.card["task_id"] = "TASK_OTHER"
    return "card_task_mismatch"


def _stage_error(env: _Env, _monkeypatch: pytest.MonkeyPatch) -> str:
    env.stage.explode = True
    return "HostStageError"


def _moved_bytes(env: _Env, _monkeypatch: pytest.MonkeyPatch) -> str:
    env.stage.during = lambda: (env.worktree / CHANGED).write_text("VALUE = 9\n", encoding="utf-8")
    return ""


def _exception(env: _Env, monkeypatch: pytest.MonkeyPatch) -> str:
    def _raise(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("git_unavailable")

    monkeypatch.setattr(ww, "changed_paths", _raise)
    return "RuntimeError:git_unavailable"


@pytest.mark.parametrize(
    "arrange",
    [_unreadable, _other_request, _claim_gone, _other_task, _stage_error, _moved_bytes, _exception],
)
def test_every_worker_time_failure_is_unavailable_and_stays_green(env, monkeypatch, arrange):
    env.stage.output, env.stage.returncode = HOST_RED, 1  # would be red if it were judged
    expected = arrange(env, monkeypatch)
    result = env.run()
    outcome = result[hes.RESULT_KEY]
    assert outcome["state"] == hes.UNAVAILABLE, outcome
    assert expected in outcome["reason"]
    assert result["all_passed"] is True
    assert result["exit_preflight"] == {"auto_attached": True}
    assert hvs.read_result(env.root, REQUEST) is None


def test_a_live_marker_of_the_request_is_unavailable(env):
    directory = _directory(env)
    token = hvs.claim_running(directory)
    assert token is not None
    try:
        result = env.run()
    finally:
        hvs.release_running(directory, token)
    assert result[hes.RESULT_KEY] == {"state": hes.UNAVAILABLE, "reason": "host_stage_marker_live"}
    assert result["all_passed"] is True and env.stage.calls == []


def test_a_changed_packet_cannot_add_or_change_a_host_command(env):
    """The packet declares a command the canonical card does not: it never runs on the host."""
    env.packet_validation = [PACKET_ONLY]
    env.write_packet()
    env.lane_rows = {PACKET_ONLY: _skip_row(PACKET_ONLY)}
    result = env.run()
    outcome = result[hes.RESULT_KEY]
    assert outcome["state"] == hes.UNAVAILABLE
    assert "host_validation_stage_spec_invalid" in outcome["reason"]
    assert env.stage.argvs == [] and result["all_passed"] is True


def test_attach_never_raises(monkeypatch):
    def _raise(*_a: Any, **_kw: Any) -> Any:
        raise KeyError("boom")

    monkeypatch.setattr(hes, "_outcome", _raise)
    result: dict[str, Any] = {"results": [hes.routed_fields(_skip_row())], "all_passed": True}
    assert hes.attach(SimpleNamespace(), result, SimpleNamespace(), "d" * 64) is True
    assert result[hes.RESULT_KEY]["state"] == hes.UNAVAILABLE
    assert result["all_passed"] is True


# --------------------------------------- finalizer: bounded wait, then claims


def test_finalizer_waits_for_a_live_marker_then_runs(env, monkeypatch):
    monkeypatch.setattr(hvs, "WORKER_TIME_STAGE_POLL_SECONDS", 0.01)
    directory = _directory(env)
    token = hvs.claim_running(directory)
    assert token is not None
    releaser = threading.Timer(0.2, hvs.release_running, args=(directory, token))
    releaser.start()
    heartbeat = _Heartbeat()
    try:
        record = _finalize(env, monkeypatch, heartbeat)
    finally:
        releaser.cancel()
        hvs.release_running(directory, token)
    assert record is not None and record["state"] == "passed"
    waits = [note for note in heartbeat.notes if note == (hvs.FINALIZER_HOST_STAGE_PHASE, 1)]
    assert len(waits) >= 2  # polled with the heartbeat kept, then the stage's own note
    assert heartbeat.notes[-1] == ("", 0)
    assert len(env.stage.calls) == 1


class _FakeClock:
    """``hvs.time`` stand-in: ``sleep`` advances ``monotonic``; the rest is real."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


def test_finalizer_wait_is_bounded_then_names_the_pending_marker(env, monkeypatch):
    monkeypatch.setattr(hvs, "WORKER_TIME_STAGE_POLL_SECONDS", 0.01)
    monkeypatch.setattr(hvs, "WORKER_TIME_STAGE_WAIT_SECONDS", 0.05)
    clock = _FakeClock()
    directory = _directory(env)
    token = hvs.claim_running(directory)
    monkeypatch.setattr(hvs, "time", clock)
    try:
        with pytest.raises(WorkspaceError) as caught:
            _finalize(env, monkeypatch)
    finally:
        monkeypatch.setattr(hvs, "time", time)
        hvs.release_running(directory, token)
    assert hvs.PENDING_REFUSAL in str(caught.value)
    # Bounded work, not elapsed time: wait / poll polls, then the claim names pending.
    polls = [seconds for seconds in clock.sleeps if seconds == 0.01]
    assert 5 <= len(polls) <= 6, clock.sleeps
    assert env.stage.calls == []


def test_finalizer_without_a_live_marker_adds_no_wait(env, monkeypatch):
    heartbeat = _Heartbeat()
    record = _finalize(env, monkeypatch, heartbeat)
    assert record is not None and record["state"] == "passed"
    assert heartbeat.notes == [(hvs.FINALIZER_HOST_STAGE_PHASE, 1), ("", 0)]
