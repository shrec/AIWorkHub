"""NF-2026-03187: a finalization that is taken over reuses the rows that already passed.

The workspace is a plain ``tmp_path`` tree and the combined-tree identity is
monkeypatched, so these tests never need native git.  The executor is a fake
that honours the optional ``on_row`` keyword exactly as ``run_validations`` does.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests
from aiworkhub import finalize_retry_dispatch
from aiworkhub import process_launcher
from aiworkhub import process_launcher_validation as validation
from aiworkhub.worker_workspace import ValidationRunError, WorkerWorkspace, WorkspaceError

# NF-2026-03383: self-contained rows (pytest/ruff/mypy), the only ones that may be reused in part.
_A = "python -m pytest -q tests/test_a.py"
_B = "python -m ruff check src/aiworkhub/b.py"
_C = "python -m mypy src/aiworkhub/c.py"
_COMMANDS = [_A, _B, _C]
_CARD = {
    "allowed_writes": ["pkg/feature.py"],
    "read_first": [],
    "immutable_inputs": [],
    "required_outputs": [],
    "validation": list(_COMMANDS),
}
_CANDIDATE = ["pkg/feature.py"]
_IDENTITY = "a" * 64
_SNAPSHOT_BASE = "1" * 40


@dataclass
class _Env:
    ws: WorkerWorkspace
    meta: dict[str, Any]
    key_path: Path
    root: Path


@pytest.fixture()
def env(tmp_path: Path, monkeypatch) -> _Env:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    path = tmp_path / "worktree"
    (path / "pkg").mkdir(parents=True)
    (path / "pkg" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    key_path = tmp_path / "server" / "audit.key"
    key_path.parent.mkdir()
    key_path.write_bytes(b"k" * 32)
    ws = WorkerWorkspace(
        request_id="finalize-request",
        repo=repo,
        path=path,
        home=tmp_path / "home",
        allowed_writes=("pkg/feature.py",),
        parent_baseline={},
        workspace_baseline={},
        base_oid="0" * 40,
    )
    monkeypatch.setattr(validation, "combined_tree_identity", lambda *_a, **_k: _IDENTITY)
    monkeypatch.setattr(accept_neighbour_tests, "run_finalization_neighbours", lambda *_a, **_k: None)
    meta = {"worker_mcp": {"audit_hmac_key_path": str(key_path)}}
    return _Env(ws=ws, meta=meta, key_path=key_path, root=tmp_path)


def _route(metadata):
    return {"backend": metadata.get("backend")}


def _no_baseline(*_args, **_kwargs):
    raise WorkspaceError("baseline_unavailable")


class _Runner:
    """A fake executor: the candidate tree reports rows through ``on_row``."""

    def __init__(self, base_path: Path) -> None:
        self.base_path = base_path
        self.batches: list[list[str]] = []
        self.base_calls: list[tuple[list[str], Any]] = []
        self.failing: set[str] = set()
        self.die_at: str | None = None

    @staticmethod
    def _row(command: str, red: bool) -> dict[str, Any]:
        return {"command": command, "returncode": 1 if red else 0, "timed_out": False}

    def run_validations(self, workspace, commands, on_row=None, **_route_kwargs):
        commands = list(commands)
        if Path(workspace.path) == self.base_path:
            self.base_calls.append((commands, on_row))
            return [self._row(command, False) for command in commands]
        self.batches.append(commands)
        rows: list[dict[str, Any]] = []
        for position, command in enumerate(commands):
            if command == self.die_at:
                raise RuntimeError("finalizer killed")
            rows.append(self._row(command, command in self.failing))
            if on_row is not None:
                on_row(position, rows[-1])
        if any(command in self.failing for command in commands):
            raise ValidationRunError("validation_failed:red", rows)
        return rows


def _finalize(env, runner, *, base_oid=_SNAPSHOT_BASE, route_resolver=_route, meta=None,
              comparer=_no_baseline):
    snapshot = SimpleNamespace(
        path=env.root / "snapshot", repo=env.ws.repo, home=env.root / "snaphome", base_oid=base_oid
    )
    snapshot.path.mkdir(exist_ok=True)
    return validation.run_full_snapshot_validations(
        env.ws, _CARD, env.meta if meta is None else meta, _CANDIDATE,
        create_snapshot=lambda *_a: (snapshot, {"merged_paths": {}}),
        cleanup_workspace=lambda *_a, **_k: None,
        run_validations=runner.run_validations,
        route_resolver=route_resolver,
        baseline_comparer=comparer,
    )


def _runner(env) -> _Runner:
    return _Runner(env.root / "base")


def _record_path(env) -> Path:
    location = validation.accept_validation_reuse_record_path(env.ws, env.meta)
    assert location is not None
    return location[0]


def _stored_commands(env) -> list[str]:
    record = json.loads(_record_path(env).read_text(encoding="utf-8"))["record"]
    return sorted(row["command"] for row in record["rows"].values())


def _killed_after_two_rows(env, runner) -> None:
    runner.die_at = _C
    with pytest.raises(RuntimeError, match="finalizer killed"):
        _finalize(env, runner)
    runner.die_at = None
    assert runner.batches == [_COMMANDS]


def test_interrupted_finalization_leaves_the_green_rows_and_the_next_runs_only_the_rest(env) -> None:
    runner = _runner(env)
    _killed_after_two_rows(env, runner)
    assert _stored_commands(env) == sorted([_A, _B])

    rows, record = _finalize(env, runner)

    assert runner.batches[-1] == [_C]
    assert [row["command"] for row in rows] == _COMMANDS
    assert [row.get("reused", False) for row in rows] == [True, True, False]
    assert all("behavioral_role" in row for row in rows)
    assert record["validations_all_passed"] is True
    # Everything is now green: a further finalization of the same bytes runs nothing.
    before = len(runner.batches)
    again, _record = _finalize(env, runner)
    assert len(runner.batches) == before and all(row["reused"] is True for row in again)


@pytest.mark.parametrize("change", ["bytes", "base_oid", "route", "tree_identity"])
def test_a_changed_input_runs_every_row_again(env, monkeypatch, change: str) -> None:
    runner = _runner(env)
    _killed_after_two_rows(env, runner)
    kwargs: dict[str, Any] = {}
    if change == "bytes":
        (env.ws.path / "pkg" / "feature.py").write_text("VALUE = 3\n", encoding="utf-8")
    elif change == "base_oid":
        kwargs["base_oid"] = "2" * 40
    elif change == "route":
        kwargs["route_resolver"] = lambda _m: {"backend": "other"}
    else:
        monkeypatch.setattr(validation, "combined_tree_identity", lambda *_a, **_k: "b" * 64)

    rows, _record = _finalize(env, runner, **kwargs)

    assert runner.batches[-1] == _COMMANDS
    assert not any(row.get("reused") for row in rows)


def test_a_changed_lane_changes_every_reuse_input(env) -> None:
    def inputs(meta):
        return validation._accept_reuse_inputs(
            env.ws, _CARD, meta, list(_CANDIDATE),
            identity=_IDENTITY, snapshot_base_oid=_SNAPSHOT_BASE, route_resolver=_route,
        )

    first, second = inputs(env.meta), inputs({**env.meta, "validation_lane": "other"})
    assert first is not None and second is not None
    assert validation._accept_row_digest(_A, first) != validation._accept_row_digest(_A, second)


@pytest.mark.parametrize("case", ["no_key", "empty_meta", "unknown_identity"])
def test_a_missing_key_or_unknown_identity_runs_every_row_and_stores_nothing(
    env, monkeypatch, case: str
) -> None:
    meta = None
    if case == "no_key":
        env.key_path.unlink()
    elif case == "empty_meta":
        meta = {}
    else:
        monkeypatch.setattr(validation, "combined_tree_identity", lambda *_a, **_k: None)
    runner = _runner(env)
    runner.die_at = _C
    with pytest.raises(RuntimeError):
        _finalize(env, runner, meta=meta)
    runner.die_at = None

    rows, _record = _finalize(env, runner, meta=meta)

    assert runner.batches[-1] == _COMMANDS
    assert not any(row.get("reused") for row in rows)
    assert not _record_path(env).exists()


def test_a_candidate_failure_that_is_green_on_the_base_tree_is_never_stored(env) -> None:
    runner = _runner(env)
    base_ws = SimpleNamespace(path=runner.base_path)

    def comparer(_workspace, _authority, _meta, rows):
        # The real comparer measures the same commands on the base tree.
        runner.run_validations(base_ws, [row["command"] for row in rows])
        raise ValidationRunError("validation_failed:candidate_regression", rows)

    runner.failing = {_B}
    with pytest.raises(ValidationRunError):
        _finalize(env, runner, comparer=comparer)

    # The base run was measured, got no row callback, and stored nothing.
    assert runner.base_calls and all(on_row is None for _cmds, on_row in runner.base_calls)
    assert _stored_commands(env) == sorted([_A, _C])

    # The retry of the red finalization runs the red row again, and only it.
    runner.failing = set()
    rows, _record = _finalize(env, runner, comparer=comparer)
    assert runner.batches[-1] == [_B]
    assert [row["command"] for row in rows] == _COMMANDS
    assert [row.get("reused", False) for row in rows] == [True, False, True]


def test_a_failing_store_write_never_fails_the_validation(env, monkeypatch) -> None:
    def refuse(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(validation, "_write_private", refuse)
    runner = _runner(env)

    rows, record = _finalize(env, runner)

    assert [row["command"] for row in rows] == _COMMANDS
    assert record["validations_all_passed"] is True


def _status_file(tmp_path: Path) -> Path:
    path = tmp_path / "status.json"
    path.write_text(json.dumps({"state": "running"}), encoding="utf-8")
    path.chmod(0o600)  # POSIX readers trust an owner-only status file alone
    return path


def test_the_finalizing_rows_name_the_finalizer_process(tmp_path) -> None:
    ticks = process_launcher._pid_start_ticks(os.getpid())
    if ticks is None:
        pytest.skip("no exact process identity on this host: a finalizer heartbeat is never published")
    heartbeat = process_launcher._FinalizerHeartbeat("req")
    assert finalize_retry_dispatch.finalizer_event_fields(heartbeat) == {
        "finalizer_pid": None,
        "finalizer_pid_start_ticks": None,
    }
    heartbeat.start(_status_file(tmp_path))
    try:
        assert finalize_retry_dispatch.finalizer_event_fields(heartbeat) == {
            "finalizer_pid": os.getpid(),
            "finalizer_pid_start_ticks": ticks,
        }
    finally:
        heartbeat.stop()


def test_a_reclaim_row_names_the_dead_finalizer_before_it_is_overwritten(tmp_path) -> None:
    status = _status_file(tmp_path)
    assert process_launcher.write_finalizer_heartbeat(status, {
        "pid": 424242,
        "pid_start_ticks": 7,
        "heartbeat_at_epoch": 1.0,
        "phase": "validating",
        "total": 3,
        "elapsed_seconds": 1.0,
    })
    latest = {"supervisor_status_path": str(status)}

    assert finalize_retry_dispatch.reclaimed_finalizer_fields(latest) == {
        "reclaimed_finalizer_pid": 424242,
        "reclaimed_finalizer_pid_start_ticks": 7,
    }
    # No section, no identity: nothing is invented.
    assert finalize_retry_dispatch.reclaimed_finalizer_fields(
        {"supervisor_status_path": str(tmp_path / "absent.json")}
    ) == {"reclaimed_finalizer_pid": None, "reclaimed_finalizer_pid_start_ticks": None}
