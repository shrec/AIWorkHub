"""NF-2026-02833: the post-worker chain no longer runs strictly in sequence.

Measured: 33 min host tests, then the reviewer, then accept, which re-ran the
same host commands for 9 more minutes on unchanged bytes.

* A host stage re-run of the same request reuses every stored row whose input
  digest (the command, that command's own canonical base inputs, the sealed
  candidate hashes, the canonical bytes under the candidate paths, the manager
  correction and the stage implementation) is unchanged, and runs only the
  rest; an unknown input, a failed row or a source that generated files runs
  the command (fail closed). The verdict is the one a full run gives.
* The accept-time stage starts as the required reviewers launch, through
  ``accept_step`` itself, and the first answer is recorded.
* The result carries per-phase wall seconds and the row-reuse record, and the
  review packet section shows both.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import host_validation_stage as hvs

REQUEST = "req_nf02833_0123456789"
TASK = "TASK_NF02833"
CHANGED = "src/aiworkhub/changed.py"
TEST_A = "tests/test_alpha.py"
TEST_B = "tests/test_beta.py"
ARGV_A = ("python", "-m", "pytest", "-q", TEST_A)
ARGV_B = ("python", "-m", "pytest", "-q", TEST_B)
SPEC = hvs.HostStageSpec(commands=(ARGV_A, ARGV_B), sweep_tests=(), sweep_processes=1)
GREEN = "..\n2 passed in 0.10s\n"
RED = "F\n1 failed in 0.10s\n"


class _Harness:
    """The real stage on a fake candidate tree; the runner counts what really ran."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.tree = root / "cand_tree"
        self.candidate = root / "candidate"
        self.db = root / "runtime" / "hub.sqlite"
        self.ran: list[str] = []
        self.failing: set[str] = set()
        (root / "tests").mkdir(parents=True, exist_ok=True)
        for test in (TEST_A, TEST_B):
            (root / test).write_text("def test_ok():\n    pass\n", encoding="utf-8")
        (self.candidate / "src" / "aiworkhub").mkdir(parents=True, exist_ok=True)
        (self.candidate / CHANGED).write_text("VALUE = 1\n", encoding="utf-8")

    def build_candidate(self) -> hvs.TreeHandle:
        self.tree.mkdir(parents=True, exist_ok=True)
        return hvs.TreeHandle(path=self.tree, record={}, changed=lambda: [], cleanup=lambda: None)

    def ops(self, candidate_paths: tuple[str, ...] = (CHANGED,)) -> hvs.TreeOps:
        def build_base() -> hvs.TreeHandle:
            raise AssertionError("no sweep, so no base tree")

        return hvs.TreeOps(
            build_candidate=self.build_candidate,
            build_base=build_base,
            candidate_paths=candidate_paths,
        )

    def runner(self, argv, cwd):  # noqa: ANN001, ARG002
        test = next(token for token in argv if token in (TEST_A, TEST_B))
        self.ran.append(test)
        red = test in self.failing
        return {
            "argv": list(argv),
            "returncode": 1 if red else 0,
            "timed_out": False,
            "duration_seconds": 60.0,
            "stdout_tail": RED if red else GREEN,
            "stderr_tail": "",
        }

    def run(self, *, candidate_paths: tuple[str, ...] = (CHANGED,), correction: str = "") -> dict[str, Any]:
        self.ran = []
        return hvs.run_host_stage(
            repo_root=self.root,
            request_id=REQUEST,
            task_id=TASK,
            spec=SPEC,
            tree_ops=self.ops(candidate_paths),
            base_oid="b" * 40,
            candidate_root=self.candidate,
            allowed_writes=(CHANGED,),
            db_path=self.db,
            runner=self.runner,
            python="python",
            cpu_capacity=8,
            resource_kwargs={"is_alive": lambda _pid: True, "poll_seconds": 0.01},
            **({"correction_patch": "", "correction_digest": correction} if correction else {}),
        )


@pytest.fixture
def harness(tmp_path: Path) -> _Harness:
    return _Harness(tmp_path)


def _reused(result: dict[str, Any]) -> list[bool]:
    return [hvs.ROW_REUSED_FIELD in row for row in result["host_commands"]]


# ------------------------------------------------------------------ per-row reuse


def test_unchanged_inputs_reuse_every_row_with_the_same_verdict(harness):
    first = harness.run()
    assert first["state"] == "passed" and harness.ran == [TEST_A, TEST_B]
    digests = [row[hvs.ROW_DIGEST_FIELD] for row in first["host_commands"]]
    assert all(digests) and digests[0] != digests[1]
    assert first[hvs.ROW_REUSE_KEY]["reused"] == 0 and first[hvs.ROW_REUSE_KEY]["ran"] == 2

    second = harness.run()
    assert harness.ran == []  # nothing re-ran on unchanged bytes
    assert second["state"] == "passed"
    assert _reused(second) == [True, True]
    assert [row[hvs.ROW_DIGEST_FIELD] for row in second["host_commands"]] == digests
    record = second[hvs.ROW_REUSE_KEY]
    assert record["reused"] == 2 and record["ran"] == 0 and record["reused_seconds"] == 120.0
    # The accept-side verdict over the stored result is the one a full run gives.
    card = {"host_commands": [list(ARGV_A), list(ARGV_B)]}
    assert hvs.accept_gate(harness.root, card, REQUEST) == ""


def test_a_changed_base_input_reruns_only_its_own_row(harness):
    harness.run()
    (harness.root / TEST_B).write_text("def test_ok():\n    assert 1\n", encoding="utf-8")
    result = harness.run()
    assert harness.ran == [TEST_B]
    assert _reused(result) == [True, False]
    assert result[hvs.ROW_REUSE_KEY]["reused"] == 1 and result[hvs.ROW_REUSE_KEY]["ran"] == 1


def test_a_changed_candidate_byte_reruns_every_row(harness):
    harness.run()
    (harness.candidate / CHANGED).write_text("VALUE = 2\n", encoding="utf-8")
    result = harness.run()
    assert harness.ran == [TEST_A, TEST_B] and _reused(result) == [False, False]


def test_another_correction_reruns_every_row(harness):
    harness.run()
    result = harness.run(correction="c" * 64)
    assert harness.ran == [TEST_A, TEST_B] and _reused(result) == [False, False]


def test_a_failed_row_is_never_reused(harness):
    harness.failing = {TEST_B}
    first = harness.run()
    assert first["state"] == "failed"
    harness.failing = set()
    second = harness.run()
    assert harness.ran == [TEST_B]  # the green row is reused, the red one re-runs
    assert second["state"] == "passed" and _reused(second) == [True, False]


def test_an_unknown_input_fails_closed_to_a_full_run(harness):
    """No candidate paths: the canonical changed-path digest is unknown, so no row digest."""
    first = harness.run(candidate_paths=())
    assert [row[hvs.ROW_DIGEST_FIELD] for row in first["host_commands"]] == ["", ""]
    second = harness.run(candidate_paths=())
    assert harness.ran == [TEST_A, TEST_B] and _reused(second) == [False, False]
    assert second[hvs.ROW_REUSE_KEY]["reason"] == hvs.ROW_REUSE_UNAVAILABLE


def test_a_superseded_result_is_a_reuse_source(harness):
    """Accept renames the stale result aside before it restarts the stage."""
    harness.run()
    archived = hvs._archive_superseded_result(hvs.stage_dir(harness.root, REQUEST))
    assert archived is not None and not (hvs.stage_dir(harness.root, REQUEST) / hvs.RESULT_FILE).exists()
    result = harness.run()
    assert harness.ran == [] and _reused(result) == [True, True]
    assert result["host_commands"][0][hvs.ROW_REUSED_FIELD]["source"] == archived.name


def test_a_source_that_generated_files_or_another_request_is_never_read(harness):
    harness.run()
    directory = hvs.stage_dir(harness.root, REQUEST)
    stored = hvs.read_result(harness.root, REQUEST)
    hvs._write_json(directory / hvs.RESULT_FILE, {**stored, "generated": {"joined": {CHANGED: "x"}}})
    harness.run()
    assert harness.ran == [TEST_A, TEST_B]
    hvs._write_json(directory / hvs.RESULT_FILE, {**stored, "request_id": "req_other_0123456789"})
    harness.run()
    assert harness.ran == [TEST_A, TEST_B]
    assert not hvs._generated_empty({"state": "error"})  # no generated section: never a source


def test_a_transient_error_result_is_rerun_whole(harness):
    """A host-killed/environment ``error`` lends no rows: the next run is a full one, as before."""
    harness.run()
    directory = hvs.stage_dir(harness.root, REQUEST)
    stored = hvs.read_result(harness.root, REQUEST)
    hvs._write_json(directory / hvs.RESULT_FILE, {**stored, "state": "error"})
    result = harness.run()
    assert harness.ran == [TEST_A, TEST_B] and _reused(result) == [False, False]
    assert result[hvs.ROW_REUSE_KEY]["sources_read"] == 0


def test_row_digest_is_empty_without_any_one_input(harness):
    sealed = {CHANGED: "a" * 64}
    full = hvs.row_input_digest(
        SPEC, ARGV_A, base_root=harness.root, sealed_hashes=sealed, changed_digest="d" * 64
    )
    assert full
    assert hvs.row_input_digest(SPEC, ARGV_A, base_root=None, sealed_hashes=sealed, changed_digest="d" * 64) == ""
    assert hvs.row_input_digest(SPEC, ARGV_A, base_root=harness.root, sealed_hashes={}, changed_digest="d" * 64) == ""
    assert hvs.row_input_digest(SPEC, ARGV_A, base_root=harness.root, sealed_hashes=sealed, changed_digest="") == ""
    # Adding another command to the spec leaves this row's digest unchanged.
    wider = hvs.HostStageSpec(
        commands=(*SPEC.commands, ("python", "-m", "pytest", "-q", "tests/test_gamma.py")),
        sweep_tests=(),
        sweep_processes=1,
    )
    assert hvs.row_input_digest(
        wider, ARGV_A, base_root=harness.root, sealed_hashes=sealed, changed_digest="d" * 64
    ) == full


# ------------------------------------------------------------------ phase wall time


def test_result_and_review_section_carry_phase_wall_time_and_reuse(harness):
    harness.run()
    result = harness.run()
    phases = result[hvs.PHASE_WALL_KEY]
    assert {"resource_wait", "tree_build", "host_commands", "sealed_verify"} <= set(phases)
    assert all(isinstance(value, float) and value >= 0.0 for value in phases.values())
    card = {"task_id": TASK, "host_commands": [list(ARGV_A), list(ARGV_B)]}
    section = hvs.review_packet_section(harness.root, REQUEST, card)
    assert section is not None
    assert section[hvs.ROW_REUSE_KEY]["reused"] == 2
    assert section[hvs.PHASE_WALL_KEY] == phases
    assert hvs.PRESTART_KEY not in section  # nothing started it beside the reviewers


# ------------------------------------------------------- prestart beside reviewers


def _workspace(root: Path) -> SimpleNamespace:
    path = root / "candidate"
    path.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        repo=root, request_id=REQUEST, path=path, home=root / "home", base_oid="b" * 40,
        allowed_writes=(CHANGED,),
    )


def _evidence() -> dict[str, Any]:
    return {"validation": [], "changed_path_hashes": {CHANGED: "0" * 64}, "workspace": {}}


@pytest.fixture
def started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    def _accept_step(root, card, request_id, task_id, workspace, evidence):  # noqa: ANN001
        calls.append((root, request_id, task_id, workspace.path))
        return hvs.PENDING_REFUSAL

    monkeypatch.setattr(hvs, "accept_step", _accept_step)
    monkeypatch.setattr(hvs, "_prestart_workspace", lambda root, _rid, _ev: (_workspace(root), ""))
    return calls


def test_reviewer_launch_starts_the_accept_time_stage_through_accept_step(tmp_path, started):
    card = {"task_id": TASK, "host_commands": [list(ARGV_A)]}
    answer = hvs.prestart_with_reviewers(tmp_path, card, REQUEST, TASK, evidence=_evidence())
    assert answer == hvs.PENDING_REFUSAL
    assert started == [(tmp_path, REQUEST, TASK, tmp_path / "candidate")]
    record = hvs.prestart_record(tmp_path, REQUEST)
    assert record is not None and record["trigger"] == hvs.PRESTART_TRIGGER
    assert record["answer"] == hvs.PENDING_REFUSAL and record["started_at"]
    # A second lens reaches accept_step again (which starts nothing while the
    # marker is live); the first record is kept.
    hvs.prestart_with_reviewers(tmp_path, card, REQUEST, TASK, evidence=_evidence())
    assert len(started) == 2 and hvs.prestart_record(tmp_path, REQUEST) == record


def test_a_card_routing_no_host_command_starts_nothing(tmp_path, started):
    card = {"task_id": TASK, "validation": ["python -m pytest -q tests/test_alpha.py"]}
    answer = hvs.prestart_with_reviewers(tmp_path, card, REQUEST, TASK, evidence=_evidence())
    assert answer == hvs.PRESTART_NOT_OPTED_IN
    assert started == [] and hvs.prestart_record(tmp_path, REQUEST) is None


def test_missing_evidence_or_card_starts_nothing(tmp_path, started, monkeypatch):
    monkeypatch.setattr(hvs, "_review_ready_evidence", lambda *_a: None)
    card = {"task_id": TASK, "host_commands": [list(ARGV_A)]}
    assert hvs.prestart_with_reviewers(tmp_path, card, REQUEST, TASK) == hvs.PRESTART_EVIDENCE_MISSING
    assert hvs.prestart_with_reviewers(tmp_path, None, REQUEST, TASK, evidence=_evidence()) == (
        hvs.PRESTART_EVIDENCE_MISSING
    )
    assert started == [] and not hvs.stage_dir(tmp_path, REQUEST).exists()


def test_an_invalid_workspace_is_refused_by_name(tmp_path, monkeypatch):
    monkeypatch.setattr(hvs, "accept_step", lambda *_a, **_kw: pytest.fail("must not start"))
    card = {"task_id": TASK, "host_commands": [list(ARGV_A)]}
    answer = hvs.prestart_with_reviewers(tmp_path, card, REQUEST, TASK, evidence=_evidence())
    assert answer.startswith(hvs.PRESTART_WORKSPACE_INVALID)
    answer = hvs.prestart_with_reviewers(
        tmp_path, card, REQUEST, TASK, evidence={**_evidence(), "workspace": None}
    )
    assert answer == hvs.PRESTART_EVIDENCE_MISSING


def test_prestart_never_raises(tmp_path, monkeypatch, started):
    def _boom(*_a, **_kw):
        raise RuntimeError("stage_start_exploded")

    monkeypatch.setattr(hvs, "accept_step", _boom)
    card = {"task_id": TASK, "host_commands": [list(ARGV_A)]}
    answer = hvs.prestart_with_reviewers(tmp_path, card, REQUEST, TASK, evidence=_evidence())
    assert answer == f"{hvs.PRESTART_RAISED}:RuntimeError"
    assert hvs.prestart_with_reviewers(object(), card, REQUEST, TASK).startswith(hvs.PRESTART_RAISED)


def test_review_section_shows_when_the_stage_started_beside_the_reviewers(harness, started):
    card = {"task_id": TASK, "host_commands": [list(ARGV_A), list(ARGV_B)]}
    hvs.prestart_with_reviewers(harness.root, card, REQUEST, TASK, evidence=_evidence())
    harness.run()
    section = hvs.review_packet_section(harness.root, REQUEST, card)
    assert section is not None
    assert section[hvs.PRESTART_KEY]["trigger"] == hvs.PRESTART_TRIGGER
    assert isinstance(section["started_at"], str) and section["started_at"]


def test_reviewer_launch_calls_the_prestart_after_the_reviewer_owner_started():
    """The one launch path of a required lens reaches the prestart, gated off validation_failed.

    It runs after the reviewer's owner thread started, so the reviewer never
    waits on the host stage's start.
    """
    import inspect

    from aiworkhub import process_launcher_quality_reviewer as qr

    source = inspect.getsource(qr.launch_quality_reviewer)
    assert "prestart_with_reviewers(" in source
    owner_started = source.index(
        "target=_qr.run_reviewer_owner_with_lane_fallback",
        source.index("start_work_thread(threading.Thread("),
    )
    assert source.index("prestart_with_reviewers(") > owner_started
    assert '!= "validation_failed"' in source[owner_started:]
