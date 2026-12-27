"""NF-2026-02766: a host stage another runtime wrote is adopted or refused by name.

A detached stage child started by runtime N can outlive an upgrade to N+1.
result.json, the running marker and launch.json carry the stage schema version
and the runtime version that wrote them; the current runtime adopts a record of
another runtime only on a compatible schema (a result: with the same tree
digests) and otherwise refuses it as ``host_stage_version_skew:<theirs>:<ours>``
and restarts the stage, never silently trusting or ignoring it.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import host_validation_stage as hvs
from aiworkhub import platform_io
from aiworkhub import process_launcher_launch_isolated as isolated

REQUEST = "req_nf02766"
TASK = "needfix-NF-2026-02766"
TEST_FILE = "tests/test_sample_nf02766.py"
ALLOWED = (TEST_FILE,)
CARD = {"host_sweep": {"tests": [TEST_FILE], "processes": 1}}
EVIDENCE = {"changed_path_hashes": {TEST_FILE: "0" * 64}}
OLDER = "0.0.1.dev0+older"
FOREIGN_PID = 424242
FOREIGN_TOKEN = "a" * 32


def _poll(predicate: Callable[[], bool], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class _FakeStage:
    """Stands in for ``run_host_stage``: records each (re)start, runs nothing."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"schema_id": hvs.RESULT_SCHEMA_ID, "request_id": REQUEST, "state": "pending"}


@pytest.fixture
def staged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    stage = _FakeStage()
    monkeypatch.setattr(hvs, "run_host_stage", stage)
    monkeypatch.setattr(hvs, "workspace_tree_ops", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        hvs.hub_resource_queue, "default_db_path", lambda _root: tmp_path / "runtime.sqlite"
    )
    test_file = tmp_path / TEST_FILE
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    workspace = SimpleNamespace(
        base_oid="b" * 40,
        path=candidate,
        allowed_writes=ALLOWED,
        repo=tmp_path,
        home=tmp_path / "home",
    )
    yield stage, workspace
    marker = hvs.stage_dir(tmp_path, REQUEST) / hvs.RUNNING_FILE
    assert _poll(lambda: not marker.exists())


def _accept(tmp_path: Path, workspace: SimpleNamespace) -> str:
    return hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE)


def _older_result(tmp_path: Path, **overrides: Any) -> tuple[Path, dict[str, Any], bytes]:
    """A result.json as a fake OLDER runtime on the current schema would have written it."""
    result: dict[str, Any] = {
        "schema_id": hvs.RESULT_SCHEMA_ID,
        "request_id": REQUEST,
        "task_id": TASK,
        "state": "passed",
        # The older runtime's implementation digest necessarily differs from ours.
        hvs.DIGEST_FIELD: "1" * 64,
        hvs.BASE_DIGEST_FIELD: hvs.card_canonical_base_digest(tmp_path, CARD),
        hvs.CORRECTION_DIGEST_FIELD: "",
        hvs.SCHEMA_VERSION_FIELD: hvs.STAGE_SCHEMA_VERSION,
        hvs.RUNTIME_VERSION_FIELD: OLDER,
        **overrides,
    }
    directory = hvs.stage_dir(tmp_path, REQUEST)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / hvs.RESULT_FILE
    path.write_text(json.dumps(result, sort_keys=True), encoding="utf-8")
    return directory, result, path.read_bytes()


def _superseded(directory: Path) -> list[Path]:
    return sorted(directory.glob("result.superseded.*.json"))


def _events(directory: Path) -> list[dict[str, Any]]:
    record = json.loads((directory / hvs.HANDOVER_FILE).read_text(encoding="utf-8"))
    assert record["schema_id"] == hvs.HANDOVER_SCHEMA_ID
    return list(record["events"])


def _alive_only(monkeypatch: pytest.MonkeyPatch, *pids: int) -> None:
    alive = {os.getpid(), *pids}
    monkeypatch.setattr(platform_io, "process_is_alive", lambda pid: pid in alive)


def _foreign_marker(directory: Path, schema: object) -> dict[str, Any]:
    payload = {
        "pid": FOREIGN_PID,
        "started_at": "2026-01-01T00:00:00+00:00",
        "token": FOREIGN_TOKEN,
        hvs.SCHEMA_VERSION_FIELD: schema,
        hvs.RUNTIME_VERSION_FIELD: OLDER,
    }
    directory.mkdir(parents=True, exist_ok=True)
    (directory / hvs.RUNNING_FILE).write_text(json.dumps(payload), encoding="utf-8")
    return payload


def test_the_fake_older_runtime_is_not_this_runtime() -> None:
    stamp = hvs.version_stamp()
    assert stamp[hvs.SCHEMA_VERSION_FIELD] == hvs.STAGE_SCHEMA_VERSION
    assert stamp[hvs.RUNTIME_VERSION_FIELD] not in ("", OLDER)
    assert hvs.STAGE_SCHEMA_VERSION in hvs.COMPATIBLE_STAGE_SCHEMA_VERSIONS


def test_a_compatible_older_runtime_result_with_the_same_digest_is_adopted(tmp_path, staged):
    stage, workspace = staged
    directory, result, raw = _older_result(tmp_path)
    assert result[hvs.BASE_DIGEST_FIELD]  # a real tree digest, not the fail-closed ""
    assert hvs._stamped_version(result) == hvs.STAMP_COMPATIBLE

    assert _accept(tmp_path, workspace) == ""
    assert stage.calls == []
    assert (directory / hvs.RESULT_FILE).read_bytes() == raw
    assert _superseded(directory) == []
    (event,) = _events(directory)
    assert event["decision"] == hvs.HANDOVER_RESULT_ADOPTED
    assert event["refusal"] == hvs.version_skew_refusal(result)
    assert event["refusal"].startswith(
        f"{hvs.VERSION_SKEW_REFUSAL}:{OLDER}@schema{hvs.STAGE_SCHEMA_VERSION}:"
    )
    # A later accept adopts the same result again without growing the record.
    assert _accept(tmp_path, workspace) == ""
    assert stage.calls == []
    assert len(_events(directory)) == 1


def test_a_compatible_older_runtime_result_on_another_tree_digest_is_restarted_by_name(
    tmp_path, staged
):
    stage, workspace = staged
    directory, result, raw = _older_result(tmp_path, **{hvs.BASE_DIGEST_FIELD: "2" * 64})

    refusal = _accept(tmp_path, workspace)

    assert refusal == hvs.version_skew_refusal(result) != ""
    assert _poll(lambda: len(stage.calls) == 1)
    assert not (directory / hvs.RESULT_FILE).exists()
    (kept,) = _superseded(directory)
    assert kept.read_bytes() == raw
    (event,) = _events(directory)
    assert event["decision"] == hvs.HANDOVER_RESULT_REFUSED
    assert event["refusal"] == refusal
    assert event["key"] == kept.name


@pytest.mark.parametrize(
    ("schema", "label"),
    [
        (hvs.STAGE_SCHEMA_VERSION + 1, f"schema{hvs.STAGE_SCHEMA_VERSION + 1}"),
        (str(hvs.STAGE_SCHEMA_VERSION), "schemainvalid"),
        (None, "schemainvalid"),
    ],
)
def test_an_incompatible_schema_is_refused_by_name_and_restarted_never_accepted(
    tmp_path, staged, schema, label
):
    stage, workspace = staged
    # Same tree digest and a passed state: only the schema stamp is incompatible.
    directory, result, raw = _older_result(tmp_path, **{hvs.SCHEMA_VERSION_FIELD: schema})
    assert hvs._stamped_version(result) == hvs.STAMP_INCOMPATIBLE

    refusal = _accept(tmp_path, workspace)

    assert refusal == hvs.version_skew_refusal(result)
    assert refusal.startswith(f"{hvs.VERSION_SKEW_REFUSAL}:{OLDER}@{label}:")
    assert refusal not in ("", hvs.PENDING_REFUSAL)
    # The stage was restarted: whoever accepts waits for it instead of giving up.
    assert hvs.host_pending({"ok": False, "error": refusal})
    assert _poll(lambda: len(stage.calls) == 1)
    assert not (directory / hvs.RESULT_FILE).exists()
    (kept,) = _superseded(directory)
    assert kept.read_bytes() == raw
    (event,) = _events(directory)
    assert event["decision"] == hvs.HANDOVER_RESULT_REFUSED
    assert event["refusal"] == refusal


def test_an_untrusted_version_text_never_reaches_the_refusal_verbatim() -> None:
    record = {hvs.SCHEMA_VERSION_FIELD: 99, hvs.RUNTIME_VERSION_FIELD: "1.0:evil " + "x" * 300}
    refusal = hvs.version_skew_refusal(record)
    assert refusal.startswith(f"{hvs.VERSION_SKEW_REFUSAL}:invalid@schema99:")
    assert len(refusal) <= 200 and "evil" not in refusal


def test_an_unversioned_result_is_final_only_while_its_digest_fields_match() -> None:
    base = "3" * 64
    legacy = {
        "request_id": REQUEST,
        "state": "passed",
        hvs.DIGEST_FIELD: hvs.implementation_digest(),
        hvs.BASE_DIGEST_FIELD: base,
    }
    assert hvs._stamped_version(legacy) == hvs.STAMP_UNVERSIONED
    assert hvs._result_handover(legacy, base) == (True, "")
    # Any other digest re-runs exactly as before this change, never adopted.
    assert hvs._result_handover({**legacy, hvs.DIGEST_FIELD: "1" * 64}, base) == (False, "")
    assert hvs._result_handover({**legacy, hvs.BASE_DIGEST_FIELD: "2" * 64}, base) == (False, "")


def test_a_stale_unversioned_result_still_answers_pending_but_its_restart_is_named(
    tmp_path, staged
):
    stage, workspace = staged
    directory = hvs.stage_dir(tmp_path, REQUEST)
    directory.mkdir(parents=True)
    legacy = {"request_id": REQUEST, "state": "failed", hvs.DIGEST_FIELD: "0" * 64}
    (directory / hvs.RESULT_FILE).write_text(json.dumps(legacy), encoding="utf-8")
    raw = (directory / hvs.RESULT_FILE).read_bytes()

    assert _accept(tmp_path, workspace) == hvs.PENDING_REFUSAL
    assert _poll(lambda: len(stage.calls) == 1)
    (kept,) = _superseded(directory)
    assert kept.read_bytes() == raw
    (event,) = _events(directory)
    assert event["decision"] == hvs.HANDOVER_RESULT_REFUSED
    assert event["refusal"] == hvs.version_skew_refusal(legacy)
    assert event["refusal"].startswith(f"{hvs.VERSION_SKEW_REFUSAL}:{hvs.STAMP_UNVERSIONED}:")
    assert event["key"] == kept.name


def test_this_runtimes_own_result_keeps_the_implementation_digest_rule() -> None:
    base = "3" * 64
    own = {
        "request_id": REQUEST,
        "state": "failed",
        hvs.DIGEST_FIELD: hvs.implementation_digest(),
        hvs.BASE_DIGEST_FIELD: base,
        **hvs.version_stamp(),
    }
    assert hvs._stamped_version(own) == hvs.STAMP_CURRENT
    assert hvs._result_handover(own, base) == (True, "")
    assert hvs._result_handover({**own, hvs.DIGEST_FIELD: "1" * 64}, base) == (False, "")


def test_a_compatible_older_runtime_error_is_never_adopted() -> None:
    base = "3" * 64
    older = {
        "request_id": REQUEST,
        "state": "error",
        hvs.BASE_DIGEST_FIELD: base,
        hvs.SCHEMA_VERSION_FIELD: hvs.STAGE_SCHEMA_VERSION,
        hvs.RUNTIME_VERSION_FIELD: OLDER,
    }
    assert hvs._result_handover(older, base) == (False, hvs.version_skew_refusal(older))


def test_a_written_result_carries_the_version_stamp(tmp_path, monkeypatch):
    def held(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("resource_queue_unavailable_in_this_test")

    def never() -> hvs.TreeHandle:
        raise AssertionError("no tree is built without the resource")

    monkeypatch.setattr(hvs.hub_resource_queue, "held", held)
    spec = hvs.parse_host_spec(CARD)
    assert spec is not None

    returned = hvs.run_host_stage(
        repo_root=tmp_path,
        request_id=REQUEST,
        task_id=TASK,
        spec=spec,
        tree_ops=hvs.TreeOps(build_candidate=never, build_base=never),
        base_oid="b" * 40,
        candidate_root=tmp_path / "candidate",
        allowed_writes=ALLOWED,
        db_path=tmp_path / "runtime.sqlite",
    )

    assert returned["state"] == "error"
    persisted = hvs.read_result(tmp_path, REQUEST)
    assert persisted is not None
    stamp = hvs.version_stamp()
    assert {key: persisted[key] for key in stamp} == stamp
    assert hvs._stamped_version(persisted) == hvs.STAMP_CURRENT
    assert not (hvs.stage_dir(tmp_path, REQUEST) / hvs.RUNNING_FILE).exists()


def test_the_running_marker_and_launch_file_carry_the_version_stamp(tmp_path, monkeypatch):
    stamp = hvs.version_stamp()
    directory = hvs.stage_dir(tmp_path, REQUEST)
    token = hvs.claim_running(directory)
    assert token
    marker = json.loads((directory / hvs.RUNNING_FILE).read_text(encoding="utf-8"))
    assert {key: marker[key] for key in stamp} == stamp

    spawned: list[list[str]] = []

    def spawn(_popen: Any, argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        spawned.append(list(argv))
        return SimpleNamespace(pid=os.getpid())

    monkeypatch.setattr(isolated, "spawn_with_stdin_payload", spawn)
    try:
        hvs._start_detached(directory, token, {"repo_root": str(tmp_path), "request_id": REQUEST})
        launch = json.loads((directory / hvs.LAUNCH_FILE).read_text(encoding="utf-8"))
        assert len(spawned) == 1
        assert {key: launch[key] for key in stamp} == stamp
        assert launch["schema_id"] == hvs.LAUNCH_SCHEMA_ID
        assert launch["token"] == token
        assert hvs._stamped_version(launch) == hvs.STAMP_CURRENT
    finally:
        hvs.release_running(directory, token)
    assert not (directory / hvs.RUNNING_FILE).exists()


def test_the_stage_child_refuses_an_incompatible_launch_by_name_and_releases_it(tmp_path):
    directory = hvs.stage_dir(tmp_path, REQUEST)
    token = hvs.claim_running(directory)
    assert token
    launch = {
        "repo_root": str(tmp_path),
        "request_id": REQUEST,
        "schema_id": hvs.LAUNCH_SCHEMA_ID,
        "token": token,
        hvs.SCHEMA_VERSION_FIELD: hvs.STAGE_SCHEMA_VERSION + 1,
        hvs.RUNTIME_VERSION_FIELD: OLDER,
    }
    path = directory / hvs.LAUNCH_FILE
    path.write_text(json.dumps(launch), encoding="utf-8")

    assert hvs.stage_child_main(["--run-stage", str(path)]) == 2

    skew = hvs.version_skew_refusal(launch)
    assert skew in hvs.stage_child_log(directory, token).read_text(encoding="utf-8")
    # Released, so the next accept restarts the stage instead of waiting on it.
    assert not (directory / hvs.RUNNING_FILE).exists()
    (event,) = _events(directory)
    assert event["decision"] == hvs.HANDOVER_LAUNCH_REFUSED
    assert event["refusal"] == skew
    assert event["key"] == token


def test_a_dead_marker_of_another_runtime_is_retired_by_name_not_counted(
    tmp_path, staged, monkeypatch
):
    stage, workspace = staged
    _alive_only(monkeypatch)
    directory = hvs.stage_dir(tmp_path, REQUEST)
    payload = _foreign_marker(directory, hvs.STAGE_SCHEMA_VERSION)

    refusal = _accept(tmp_path, workspace)

    assert refusal == hvs.version_skew_refusal(payload) != ""
    assert _poll(lambda: len(stage.calls) == 1)
    # Its death is no failed attempt of this runtime.
    assert not (directory / hvs.ATTEMPTS_FILE).exists()
    (event,) = _events(directory)
    assert event["decision"] == hvs.HANDOVER_MARKER_RETIRED
    assert event["key"] == FOREIGN_TOKEN


def test_a_live_marker_of_an_incompatible_schema_is_refused_by_name_and_never_run_beside(
    tmp_path, staged, monkeypatch
):
    stage, workspace = staged
    _alive_only(monkeypatch, FOREIGN_PID)
    directory = hvs.stage_dir(tmp_path, REQUEST)
    payload = _foreign_marker(directory, hvs.STAGE_SCHEMA_VERSION + 1)
    try:
        refusal = _accept(tmp_path, workspace)
        assert refusal == hvs.version_skew_refusal(payload)
        assert refusal.startswith(f"{hvs.VERSION_SKEW_REFUSAL}:{OLDER}@")
        assert stage.calls == []
        marker = json.loads((directory / hvs.RUNNING_FILE).read_text(encoding="utf-8"))
        assert marker["token"] == FOREIGN_TOKEN
    finally:
        (directory / hvs.RUNNING_FILE).unlink(missing_ok=True)


def test_a_live_marker_of_a_compatible_older_runtime_is_adopted_and_awaited(
    tmp_path, staged, monkeypatch
):
    stage, workspace = staged
    _alive_only(monkeypatch, FOREIGN_PID)
    directory = hvs.stage_dir(tmp_path, REQUEST)
    payload = _foreign_marker(directory, hvs.STAGE_SCHEMA_VERSION)
    try:
        assert _accept(tmp_path, workspace) == hvs.PENDING_REFUSAL
        assert _accept(tmp_path, workspace) == hvs.PENDING_REFUSAL
        assert stage.calls == []
        (event,) = _events(directory)
        assert event["decision"] == hvs.HANDOVER_MARKER_ADOPTED
        assert event["refusal"] == hvs.version_skew_refusal(payload)
        assert event["key"] == FOREIGN_TOKEN
    finally:
        (directory / hvs.RUNNING_FILE).unlink(missing_ok=True)
