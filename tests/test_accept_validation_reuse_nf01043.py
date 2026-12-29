"""NF-2026-01043: a retried accept reruns only failed or changed validation rows.

The workspace is a plain ``tmp_path`` tree and the combined-tree identity is
monkeypatched, so these tests never need native git and run in every lane.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import process_launcher_validation as validation
from aiworkhub import worker_validation_reuse as signed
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
_MARKERS = {"reused", "reused_from_digest"}
_IDENTITY = "a" * 64


@dataclass
class _Env:
    ws: WorkerWorkspace
    meta: dict[str, Any]
    key_path: Path


def _fake_identity(_ws, _authority, route_metadata, _candidate, *, route_resolver):
    try:
        route_resolver(route_metadata)
    except Exception:  # noqa: BLE001 -- mirrors the real identity's fail-closed None
        return None
    return _IDENTITY


@pytest.fixture()
def env(tmp_path: Path, monkeypatch) -> _Env:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    path = tmp_path / "worktree"
    (path / "pkg").mkdir(parents=True)
    (path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (path / "pkg" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    key_path = tmp_path / "server" / "audit.key"
    key_path.parent.mkdir()
    key_path.write_bytes(b"k" * 32)
    ws = WorkerWorkspace(
        request_id="reuse-request",
        repo=repo,
        path=path,
        home=tmp_path / "home",
        allowed_writes=("pkg/feature.py",),
        parent_baseline={},
        workspace_baseline={},
        base_oid="0" * 40,
    )
    monkeypatch.setattr(validation, "combined_tree_identity", _fake_identity)
    meta = {"worker_mcp": {"audit_hmac_key_path": str(key_path)}}
    return _Env(ws=ws, meta=meta, key_path=key_path)


def _route(metadata):
    return {"backend": metadata.get("backend")}


def _no_baseline(*_args, **_kwargs):
    raise WorkspaceError("baseline_unavailable")


class _Runner:
    """The real declared-run path over a fake executor that records each batch."""

    def __init__(self) -> None:
        self.batches: list[list[str]] = []
        self.failing: set[str] = set()

    def run_validations(self, _workspace, commands, **_route_kwargs):
        commands = list(commands)
        self.batches.append(commands)
        rows = [
            {
                "command": command,
                "returncode": 1 if command in self.failing else 0,
                "timed_out": False,
            }
            for command in commands
        ]
        if any(command in self.failing for command in commands):
            raise ValidationRunError("validation_failed:red", rows)
        return rows

    def run_declared(self, workspace):
        return validation.run_declared_validations(
            workspace, _CARD, {},
            run_validations=self.run_validations,
            route_resolver=_route,
            baseline_comparer=_no_baseline,
        )


def _accept(env, runner, *, base_oid=None, route_resolver=_route, candidate=None, meta=None):
    return validation.run_union_validations_once(
        env.ws, _CARD, env.meta if meta is None else meta,
        _CANDIDATE if candidate is None else candidate,
        combined_tree={"merged_paths": {}},
        snapshot_base_oid=base_oid or env.ws.base_oid,
        run_declared=lambda: runner.run_declared(env.ws),
        route_resolver=route_resolver,
        reuse=None,
    )


def _failed_first_accept(env, runner):
    runner.failing = {_B}
    with pytest.raises(ValidationRunError) as raised:
        _accept(env, runner)
    assert runner.batches == [_COMMANDS]
    assert [row["command"] for row in raised.value.results] == _COMMANDS
    runner.failing = set()


def _record_path(env) -> Path:
    location = validation.accept_validation_reuse_record_path(env.ws, env.meta)
    assert location is not None
    return location[0]


def _envelope(env) -> dict[str, Any]:
    return json.loads(_record_path(env).read_text(encoding="utf-8"))


def _resign(env, record: dict[str, Any], key: bytes | None = None) -> None:
    secret = env.key_path.read_bytes() if key is None else key
    _record_path(env).write_bytes(signed._canonical(signed.sign_record(record, secret)))


def test_record_is_hmac_signed_with_the_audit_key(env) -> None:
    runner = _Runner()
    _failed_first_accept(env, runner)
    envelope = _envelope(env)
    expected = hmac.new(
        env.key_path.read_bytes(), signed._canonical(envelope["record"]), hashlib.sha256
    ).hexdigest()
    assert envelope["hmac_sha256"] == expected
    assert len(envelope["record"]["rows"]) == 2


def test_retry_after_one_failed_command_runs_only_that_command(env) -> None:
    runner = _Runner()
    _failed_first_accept(env, runner)

    rows, handed_on = _accept(env, runner)
    assert runner.batches[-1] == [_B]
    assert [row["command"] for row in rows] == _COMMANDS
    for index in (0, 2):
        assert rows[index]["reused"] is True
        assert len(rows[index]["reused_from_digest"]) == 64
    assert not _MARKERS & set(rows[1])
    # Row shape matches a full run: same fields, plus only the reuse markers.
    assert set(rows[0]) - _MARKERS == set(rows[1])
    assert all("behavioral_role" in row for row in rows)
    assert handed_on is not None
    assert handed_on["validations"] == rows
    assert handed_on["full_validation_snapshot"]["validations_all_passed"] is True

    # A further retry on unchanged inputs executes nothing at all.
    before = len(runner.batches)
    rows_again, _ = _accept(env, runner)
    assert len(runner.batches) == before
    assert all(row["reused"] is True for row in rows_again)


def test_failed_rows_are_never_reused(env) -> None:
    runner = _Runner()
    _failed_first_accept(env, runner)
    runner.failing = {_B}
    with pytest.raises(ValidationRunError) as raised:
        _accept(env, runner)
    assert runner.batches[-1] == [_B]
    # The raised rows carry the full contract, failed row included.
    assert [row["command"] for row in raised.value.results] == _COMMANDS
    assert raised.value.results[1]["returncode"] == 1
    assert "reused" not in raised.value.results[1]
    runner.failing = set()
    _accept(env, runner)
    assert runner.batches[-1] == [_B]


def test_changed_candidate_bytes_rerun_every_command(env) -> None:
    runner = _Runner()
    _failed_first_accept(env, runner)
    (env.ws.path / "pkg" / "feature.py").write_text("VALUE = 3\n", encoding="utf-8")
    rows, _ = _accept(env, runner)
    assert runner.batches[-1] == _COMMANDS
    assert not any(_MARKERS & set(row) for row in rows)


def test_changed_base_reruns_every_command(env) -> None:
    runner = _Runner()
    _failed_first_accept(env, runner)
    _accept(env, runner, base_oid="f" * 40)
    assert runner.batches[-1] == _COMMANDS


def test_changed_environment_reruns_every_command(env) -> None:
    runner = _Runner()
    _failed_first_accept(env, runner)
    _accept(env, runner, route_resolver=lambda _m: {"backend": "other"})
    assert runner.batches[-1] == _COMMANDS


@pytest.mark.parametrize(
    "corrupt",
    [
        b"{not json",
        b"",
        json.dumps({"schema_id": "other", "key": "x", "rows": {}}).encode(),
        json.dumps({"record": {}, "hmac_sha256": "0" * 64}).encode(),
    ],
)
def test_corrupt_record_reruns_every_command(env, corrupt: bytes) -> None:
    runner = _Runner()
    _failed_first_accept(env, runner)
    _record_path(env).write_bytes(corrupt)
    _accept(env, runner)
    assert runner.batches[-1] == _COMMANDS


def test_forged_unsigned_record_reruns_every_command(env) -> None:
    runner = _Runner()
    _failed_first_accept(env, runner)
    # The bare record a forger could write: right digests, passing rows, no HMAC.
    _record_path(env).write_text(json.dumps(_envelope(env)["record"]), encoding="utf-8")
    _accept(env, runner)
    assert runner.batches[-1] == _COMMANDS


def test_record_signed_with_another_key_reruns_every_command(env) -> None:
    runner = _Runner()
    _failed_first_accept(env, runner)
    _resign(env, _envelope(env)["record"], key=b"x" * 32)
    _accept(env, runner)
    assert runner.batches[-1] == _COMMANDS


def test_tampered_row_breaks_the_signature_and_reruns_every_command(env) -> None:
    runner = _Runner()
    _failed_first_accept(env, runner)
    envelope = _envelope(env)
    digest = next(iter(envelope["record"]["rows"]))
    envelope["record"]["rows"][digest]["stdout"] = "tampered"
    _record_path(env).write_text(json.dumps(envelope), encoding="utf-8")
    _accept(env, runner)
    assert runner.batches[-1] == _COMMANDS


def test_signed_record_holding_a_failed_row_reruns_every_command(env) -> None:
    runner = _Runner()
    _failed_first_accept(env, runner)
    record = _envelope(env)["record"]
    digest = next(iter(record["rows"]))
    record["rows"][digest]["returncode"] = 1
    _resign(env, record)
    _accept(env, runner)
    assert runner.batches[-1] == _COMMANDS


def test_missing_record_reruns_every_command(env) -> None:
    runner = _Runner()
    _failed_first_accept(env, runner)
    _record_path(env).unlink()
    _accept(env, runner)
    assert runner.batches[-1] == _COMMANDS


@pytest.mark.parametrize("meta", [{}, {"worker_mcp": {}}, "missing_file"])
def test_missing_key_runs_every_command_and_records_nothing(env, meta) -> None:
    if meta == "missing_file":
        env.key_path.unlink()
        meta = env.meta
    runner = _Runner()
    runner.failing = {_B}
    with pytest.raises(ValidationRunError):
        _accept(env, runner, meta=meta)
    runner.failing = set()
    _accept(env, runner, meta=meta)
    assert runner.batches == [_COMMANDS, _COMMANDS]
    assert not _record_path(env).exists()


def test_unknown_identity_runs_every_command_and_records_nothing(env) -> None:
    def broken(_metadata):
        raise RuntimeError("route unavailable")

    runner = _Runner()
    rows, handed_on = _accept(env, runner, route_resolver=broken)
    assert runner.batches == [_COMMANDS] and handed_on is None and len(rows) == 3
    assert not _record_path(env).exists()


@pytest.mark.parametrize(
    "bad",
    ["../outside.py", "pkg/../../outside.py", "/etc/passwd", "C:/Windows/win.ini",
     "C:outside.py", "\\\\server\\share\\x.py"],
)
def test_unconfined_candidate_path_voids_reuse(env, bad: str) -> None:
    assert validation._accept_reuse_inputs(
        env.ws, _CARD, env.meta, [bad],
        identity=_IDENTITY, snapshot_base_oid=env.ws.base_oid, route_resolver=_route,
    ) is None
    runner = _Runner()
    _accept(env, runner, candidate=[bad])
    _accept(env, runner, candidate=[bad])
    # No reuse input: every accept runs everything and nothing is recorded.
    assert runner.batches == [_COMMANDS, _COMMANDS]
    assert not _record_path(env).exists()


def test_confined_candidate_path_keeps_reuse_inputs(env) -> None:
    inputs = validation._accept_reuse_inputs(
        env.ws, _CARD, env.meta, list(_CANDIDATE),
        identity=_IDENTITY, snapshot_base_oid=env.ws.base_oid, route_resolver=_route,
    )
    assert inputs is not None and list(inputs["candidate"]) == _CANDIDATE


def _link_directory(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    import _winapi  # Windows without symlink privilege: a junction instead

    _winapi.CreateJunction(str(target), str(link))


def test_linked_store_directory_is_never_written(env, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    record = _record_path(env)
    record.parent.parent.mkdir(parents=True)
    _link_directory(record.parent, outside)
    runner = _Runner()
    _failed_first_accept(env, runner)
    _accept(env, runner)
    # Store refused: nothing written through the link, and no reuse happened.
    assert list(outside.iterdir()) == []
    assert runner.batches[-1] == _COMMANDS


def test_record_directory_ignores_its_own_contents(env) -> None:
    runner = _Runner()
    _failed_first_accept(env, runner)
    assert _record_path(env).is_file()
    ignore = _record_path(env).parent / ".gitignore"
    assert ignore.read_text(encoding="utf-8") == "*\n"
