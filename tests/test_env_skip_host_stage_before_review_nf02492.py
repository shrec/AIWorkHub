"""NF-2026-02492: declared env-skipped tests run on the host stage BEFORE review_ready.

Measured on needfix-NF-2026-02477: the reproduction row reported ``1 passed, 2
skipped`` (both fix tests skip in the AppContainer lane) and two correctness
reviewers returned could_not_inspect because the packet never showed the fix
tests running -- the env-skip rows reached the host stage only at accept.

Now a green row whose tests the sandbox env-skipped gets a FINAL host-stage
result before the review_ready transition; accept reuses it while the base
digest holds; the reviewer packet and the review packet carry it; and a card
without env-skipped rows is untouched.
"""

from __future__ import annotations

import importlib
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import host_validation_stage as hvs
from aiworkhub import quality_reviewer
from aiworkhub import validation_failed_packet
from aiworkhub import validation_runner, validation_skip_audit as audit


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
from aiworkhub.worker_workspace import ValidationRunError, WorkspaceError  # noqa: E402

REQUEST = "req_nf02492_0123456789"
TASK = "TASK_NF02492"
LANE_TEST = "tests/test_sandbox_lane.py"
COMMAND = f"python -m pytest -q -n 0 -p no:cacheprovider {LANE_TEST}"
CARD: dict[str, Any] = {"task_id": TASK, "validation": [COMMAND]}
CHANGED = "src/aiworkhub/fixed.py"
FAILING_NODE = f"{LANE_TEST}::test_native_git"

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
_REAL_RUN_HOST_STAGE = hvs.run_host_stage


def _row(stdout: str) -> dict[str, Any]:
    return {
        "command": COMMAND,
        "declared_command": COMMAND,
        "returncode": 0,
        "sandbox_backend": "windows_appcontainer",
        "stdout_tail": stdout,
        **validation_runner.pytest_validation_evidence(stdout, 0),
    }


def _skip_row() -> dict[str, Any]:
    """A green row whose lane test the sandbox env-skipped, routed to the host stage."""
    row = audit.apply_env_skip_audit(_row(SANDBOX_SKIP), SANDBOX_SKIP, changed_paths=set)
    assert row[audit.HOST_STAGE_COMMAND] == COMMAND
    return row


def _evidence(*rows: dict[str, Any]) -> dict[str, Any]:
    return {"validation": list(rows), "changed_path_hashes": {CHANGED: "0" * 64}}


def _wait_marker_released(root: Path, timeout: float = 10.0) -> None:
    """Wait (bounded) for an accept-time background stage to release its marker."""
    marker = hvs.stage_dir(root, REQUEST) / hvs.RUNNING_FILE
    deadline = time.monotonic() + timeout
    while marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not marker.exists()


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

    def build_candidate(self) -> hvs.TreeHandle:
        if self.explode:
            raise RuntimeError("candidate_tree_unbuildable")
        (self.tree / "tests").mkdir(parents=True, exist_ok=True)
        return hvs.TreeHandle(path=self.tree, record={}, changed=lambda: [], cleanup=lambda: None)

    def ops(self) -> hvs.TreeOps:
        def build_base() -> hvs.TreeHandle:
            raise AssertionError("no sweep, so no base tree")

        return hvs.TreeOps(build_candidate=self.build_candidate, build_base=build_base)

    def runner(self, argv, cwd):  # noqa: ANN001
        self.argvs.append(list(argv))
        return {
            "argv": list(argv),
            "returncode": self.returncode,
            "timed_out": False,
            "stdout_tail": self.output,
            "stderr_tail": "",
        }

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(dict(kwargs))
        kwargs.update(
            tree_ops=self.ops(),
            runner=self.runner,
            python="python",
            db_path=self.db,
            cpu_capacity=8,
            resource_kwargs={"is_alive": lambda _pid: True, "poll_seconds": 0.01},
        )
        return _REAL_RUN_HOST_STAGE(**kwargs)


@pytest.fixture
def stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Stage:
    fake = _Stage(tmp_path)
    monkeypatch.setattr(hvs, "run_host_stage", fake)
    monkeypatch.setattr(hvs, "workspace_tree_ops", lambda *_a, **_kw: fake.ops())
    monkeypatch.setattr(hvs.hub_resource_queue, "default_db_path", lambda _root: fake.db)
    # NF-2026-03312: a live marker is polled for at most this bound before the claim.
    monkeypatch.setattr(hvs, "WORKER_TIME_STAGE_WAIT_SECONDS", 0.0)
    # The canonical lane test the base digest is computed over.
    (tmp_path / "tests").mkdir(parents=True, exist_ok=True)
    (tmp_path / LANE_TEST).write_text("def test_native_git():\n    pass\n", encoding="utf-8")
    return fake


def _workspace(root: Path) -> SimpleNamespace:
    candidate = root / "candidate"
    candidate.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        base_oid="b" * 40,
        path=candidate,
        allowed_writes=(CHANGED,),
        repo=root,
        home=root / "home",
    )


class _Heartbeat:
    def __init__(self) -> None:
        self.notes: list[tuple[str, int]] = []

    def note(self, phase: str = "", total: int = 0) -> None:
        self.notes.append((phase, total))


class _Launcher:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.shown: list[str] = []

    def _show_task(self, task_id: str) -> dict[str, Any]:
        self.shown.append(task_id)
        return {"card": dict(CARD)}


def _run_launcher(root: Path, monkeypatch: pytest.MonkeyPatch, evidence: dict[str, Any]):
    launcher = _Launcher(root)
    heartbeat = _Heartbeat()
    monkeypatch.setattr(process_launcher, "_parse_card", lambda result, _task_id: result["card"])
    record = hvs.env_skip_host_stage_before_review(
        launcher,
        {"task_id": TASK},
        REQUEST,
        _workspace(root),
        list(evidence["validation"]),
        evidence["changed_path_hashes"],
        heartbeat,
    )
    return record, launcher, heartbeat


# ------------------------------------------------------------- no env skip: untouched


def test_card_without_env_skipped_rows_never_reaches_the_stage(tmp_path, stage, monkeypatch):
    green = _evidence(_row(HOST_GREEN))
    assert not hvs.evidence_has_env_skip_routes(green)
    assert hvs.run_env_skip_stage_before_review(
        tmp_path, CARD, REQUEST, TASK, _workspace(tmp_path), green
    ) is None
    # An explicit host_commands card without env-skip rows still runs at accept only.
    opted_in = {**CARD, "host_commands": [COMMAND.split()]}
    assert hvs.run_env_skip_stage_before_review(
        tmp_path, opted_in, REQUEST, TASK, _workspace(tmp_path), green
    ) is None
    record, launcher, heartbeat = _run_launcher(tmp_path, monkeypatch, green)
    assert record is None
    assert launcher.shown == [] and heartbeat.notes == []  # no card load, no heartbeat note
    assert stage.calls == []
    assert not hvs.stage_dir(tmp_path, REQUEST).exists()


@pytest.mark.parametrize("validations", [[], [_row(HOST_GREEN)]])
def test_finalizer_gate_is_a_strict_noop_without_env_skip_rows(tmp_path, stage, validations):
    """The finalizer's one call: same gate object, zero wall time, no evidence entry."""
    launcher, heartbeat = _Launcher(tmp_path), _Heartbeat()
    gate: dict[str, Any] = {"ok": True}
    record, out_gate, host_ms = hvs.env_skip_gate_before_review(
        launcher, {"task_id": TASK}, REQUEST, _workspace(tmp_path), validations,
        {CHANGED: "0" * 64}, heartbeat, gate,
    )
    assert record is None and out_gate is gate and host_ms == 0.0
    assert hvs.env_skip_evidence(record) == {}
    assert launcher.shown == [] and heartbeat.notes == [] and stage.calls == []
    assert not hvs.stage_dir(tmp_path, REQUEST).exists()


def test_finalizer_gate_carries_the_record_into_quality_gate(tmp_path, stage, monkeypatch):
    monkeypatch.setattr(process_launcher, "_parse_card", lambda result, _task_id: result["card"])
    gate: dict[str, Any] = {"ok": True}
    record, out_gate, host_ms = hvs.env_skip_gate_before_review(
        _Launcher(tmp_path), {"task_id": TASK}, REQUEST, _workspace(tmp_path), [_skip_row()],
        {CHANGED: "0" * 64}, _Heartbeat(), gate,
    )
    assert record is not None and record["state"] == "passed" and host_ms >= 0.0
    assert out_gate == {"ok": True, hvs.ENV_SKIP_RUN_KEY: record} and gate == {"ok": True}
    assert hvs.env_skip_evidence(record) == {hvs.ENV_SKIP_RUN_KEY: record}


# ------------------------------------------------- green host run before review_ready


def test_env_skip_row_gets_a_final_host_result_before_review(tmp_path, stage, monkeypatch):
    evidence = _evidence(_skip_row())
    record, launcher, heartbeat = _run_launcher(tmp_path, monkeypatch, evidence)
    assert record is not None and len(stage.calls) == 1
    assert launcher.shown == [TASK]
    assert heartbeat.notes == [(hvs.FINALIZER_HOST_STAGE_PHASE, 1), ("", 0)]
    # Exactly the routed declared argv, asking pytest for skip reasons.
    assert stage.argvs == [[*COMMAND.split(), audit.SKIP_REPORT_FLAG]]
    assert record["schema_id"] == hvs.ENV_SKIP_RUN_SCHEMA_ID
    assert record["state"] == "passed"
    assert record["argv"] == [COMMAND.split()]
    assert record["paths"] == [LANE_TEST]
    assert record["passed"] == [LANE_TEST] and record["failed"] == []
    assert isinstance(record["finished_at"], str) and record["finished_at"]
    directory = hvs.stage_dir(tmp_path, REQUEST)
    assert not (directory / hvs.RUNNING_FILE).exists()  # the marker was released
    assert hvs.read_result(tmp_path, REQUEST)["state"] == "passed"


def test_accept_reuses_the_pre_review_result_without_a_second_run(tmp_path, stage):
    evidence = _evidence(_skip_row())
    workspace = _workspace(tmp_path)
    result = hvs.run_env_skip_stage_before_review(tmp_path, CARD, REQUEST, TASK, workspace, evidence)
    assert result is not None and result["state"] == "passed"
    for _ in range(2):
        assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, evidence) == ""
    assert len(stage.calls) == 1


def test_a_moved_canonical_base_reruns_at_accept(tmp_path, stage):
    evidence = _evidence(_skip_row())
    workspace = _workspace(tmp_path)
    hvs.run_env_skip_stage_before_review(tmp_path, CARD, REQUEST, TASK, workspace, evidence)
    routed = hvs.card_with_env_skip_host_commands(CARD, evidence["validation"])
    before = hvs.card_canonical_base_digest(tmp_path, routed)
    (tmp_path / LANE_TEST).write_text("def test_native_git():\n    assert 1\n", encoding="utf-8")
    assert hvs.card_canonical_base_digest(tmp_path, routed) != before
    assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, evidence) == hvs.PENDING_REFUSAL
    _wait_marker_released(tmp_path)
    assert len(stage.calls) == 2


# ------------------------------------------------------ red / broken host run: fail closed


def test_red_host_run_is_validation_failed_naming_the_node_ids(tmp_path, stage, monkeypatch):
    stage.output, stage.returncode = HOST_RED, 1
    declared = _skip_row()
    with pytest.raises(ValidationRunError) as caught:
        _run_launcher(tmp_path, monkeypatch, _evidence(declared))
    exc = caught.value
    assert str(exc).startswith(hvs.ENV_SKIP_RUN_FAILED + ":")
    assert FAILING_NODE in str(exc)
    assert process_launcher._terminal_state_for_workspace_error(exc) == "validation_failed"
    # The declared green row is kept as is; the host row sits beside it.
    assert exc.results[0] == declared
    host_row = exc.results[-1]
    assert host_row["lane"] == hvs.ENV_SKIP_RUN_KEY and host_row["returncode"] == 1
    # Named by the card's own declared validation text, never a re-joined argv.
    assert host_row["declared_command"] == COMMAND == host_row["command"]
    packet = validation_failed_packet.packet_from_evidence(
        task_id=TASK, request_id=REQUEST, evidence={"validation": exc.results}, roles=[]
    )
    assert [entry["failing_nodeids"] for entry in packet["failing"]] == [[FAILING_NODE]]


def test_host_run_that_still_env_skips_fails_with_the_routed_file(tmp_path, stage):
    stage.output = SANDBOX_SKIP  # exit 0, but the routed file skipped again on the host
    evidence = _evidence(_skip_row())
    result = hvs.run_env_skip_stage_before_review(
        tmp_path, CARD, REQUEST, TASK, _workspace(tmp_path), evidence
    )
    assert result is not None and result["state"] == "failed"
    record = hvs.env_skip_run_record(CARD, evidence, result)
    assert record["failed"] == [LANE_TEST] and record["passed"] == []
    (row,) = hvs.env_skip_failure_rows(CARD, evidence, result)
    assert row["returncode"] == 1 and row["host_returncode"] == 0


def test_stage_environment_error_is_host_validation_error_never_review_ready(
    tmp_path, stage, monkeypatch
):
    stage.explode = True
    with pytest.raises(WorkspaceError) as caught:
        _run_launcher(tmp_path, monkeypatch, _evidence(_skip_row()))
    exc = caught.value
    assert not isinstance(exc, ValidationRunError)
    assert str(exc).startswith(hvs.ERROR_REFUSAL + ":error:")
    assert process_launcher._terminal_state_for_workspace_error(exc) == "finalize_failed"


def test_marker_contention_fails_closed_by_name(tmp_path, stage, monkeypatch):
    directory = hvs.stage_dir(tmp_path, REQUEST)
    token = hvs.claim_running(directory)  # a live run (this process) holds the marker
    assert token is not None
    try:
        with pytest.raises(WorkspaceError) as caught:
            _run_launcher(tmp_path, monkeypatch, _evidence(_skip_row()))
    finally:
        hvs.release_running(directory, token)
    assert str(caught.value) == f"{hvs.ERROR_REFUSAL}:{hvs.PENDING_REFUSAL}"
    assert stage.calls == []


def test_unreadable_card_fails_closed_by_name(tmp_path, stage, monkeypatch):
    def _boom(_result, _task_id):
        raise ValueError("card_json_unreadable")

    monkeypatch.setattr(process_launcher, "_parse_card", _boom)
    evidence = _evidence(_skip_row())
    with pytest.raises(WorkspaceError, match=r"^host_validation_error:card_unreadable:ValueError:card_json_unreadable$"):
        hvs.env_skip_host_stage_before_review(
            _Launcher(tmp_path), {"task_id": TASK}, REQUEST, _workspace(tmp_path),
            evidence["validation"], evidence["changed_path_hashes"], _Heartbeat(),
        )
    assert stage.calls == []


# ---------------------------------------------------------------- packets carry the run


def test_review_packet_shows_the_host_section_for_an_env_skip_only_card(
    tmp_path, stage, monkeypatch
):
    evidence = _evidence(_skip_row())
    hvs.run_env_skip_stage_before_review(tmp_path, CARD, REQUEST, TASK, _workspace(tmp_path), evidence)
    # The STORED card declares no host fields: it alone shows no section.
    assert hvs.review_packet_section(tmp_path, REQUEST, CARD) is None
    stored = {
        **CARD,
        "terminal_review": {
            "evidence": {**evidence, "request_identity": {"request_id": REQUEST, "task_id": TASK}}
        },
    }
    from aiworkhub import task_store

    monkeypatch.setattr(task_store, "get_task", lambda _root, _task_id: dict(stored))
    card = hvs.review_packet_card(tmp_path, TASK, REQUEST)
    section = hvs.review_packet_section(tmp_path, REQUEST, card)
    assert section is not None and section["state"] == "passed"
    assert section[hvs.HOST_ENV_SKIP_PATHS] == [LANE_TEST]
    # Another request's evidence never routes this one.
    assert hvs.review_packet_card(tmp_path, TASK, "req_other_0123456789") == stored


def test_review_packet_section_unchanged_without_env_skip_rows(tmp_path, stage):
    opted_in = {**CARD, "host_commands": [COMMAND.split()]}
    workspace = _workspace(tmp_path)
    evidence = _evidence(_row(HOST_GREEN))
    assert hvs.accept_step(tmp_path, opted_in, REQUEST, TASK, workspace, evidence) == hvs.PENDING_REFUSAL
    _wait_marker_released(tmp_path)
    section = hvs.review_packet_section(tmp_path, REQUEST, opted_in)
    assert section is not None and hvs.HOST_ENV_SKIP_PATHS not in section


def _review_packet(**extra: Any) -> dict[str, Any]:
    return quality_reviewer.build_review_packet(
        request_id=REQUEST,
        task_id=TASK,
        claim_epoch=1,
        worker_provider="claude",
        changed_path_hashes={CHANGED: "a" * 64},
        objective="fix native git",
        validation=[COMMAND],
        **extra,
    )


def test_reviewer_packet_and_prompt_carry_the_host_result(tmp_path, stage):
    assert quality_reviewer.HOST_ENV_SKIP_RUN_SECTION == hvs.ENV_SKIP_RUN_KEY
    evidence = _evidence(_skip_row())
    result = hvs.run_env_skip_stage_before_review(
        tmp_path, CARD, REQUEST, TASK, _workspace(tmp_path), evidence
    )
    record = hvs.env_skip_run_record(CARD, evidence, result)
    packet = _review_packet(host_env_skip_run=record)
    section = packet[quality_reviewer.HOST_ENV_SKIP_RUN_SECTION]
    assert section["state"] == "passed" and section["passed"] == [LANE_TEST]
    assert section["argv"] == [COMMAND.split()] and section["failed"] == []
    lens = sorted(quality_reviewer.REVIEWER_LENSES)[0]
    lens_packet = quality_reviewer.build_lens_packet(packet, lens=lens)
    assert lens_packet[quality_reviewer.HOST_ENV_SKIP_RUN_SECTION] == section
    prompt = quality_reviewer.build_review_prompt(lens_packet, lens=lens)
    assert quality_reviewer.HOST_ENV_SKIP_RUN_PROMPT_LINE in prompt
    assert "process_limit" in quality_reviewer.HOST_ENV_SKIP_RUN_PROMPT_LINE


def test_reviewer_packet_and_prompt_unchanged_without_a_host_run():
    plain = _review_packet()
    assert _review_packet(host_env_skip_run=None) == plain
    assert quality_reviewer.HOST_ENV_SKIP_RUN_SECTION not in plain
    lens = sorted(quality_reviewer.REVIEWER_LENSES)[0]
    prompt = quality_reviewer.build_review_prompt(plain, lens=lens)
    assert quality_reviewer.HOST_ENV_SKIP_RUN_PROMPT_LINE not in prompt


def test_no_sealed_candidate_keeps_todays_path(tmp_path, stage, monkeypatch):
    """Read-only research / replay: no candidate tree, so nothing runs before review."""
    evidence = {"validation": [_skip_row()], "changed_path_hashes": {}}
    record, launcher, heartbeat = _run_launcher(tmp_path, monkeypatch, evidence)
    assert record is None
    assert launcher.shown == [] and heartbeat.notes == [] and stage.calls == []
