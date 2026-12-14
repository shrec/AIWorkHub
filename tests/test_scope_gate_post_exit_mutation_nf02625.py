"""NF-2026-02625: a tracked file zeroed after the worker exited is infrastructure.

Fixture of the measured incident: the worker edits only its allowed test file
and exits; afterwards a writer that is not the worker (the shape the sparse
toolchain fill leaves when its finalizer dies) zeroes four unrelated tracked
files. The scope gate must name ``workspace_mutated_after_worker_exit`` and the
writer class, not charge a candidate ``scope_violation``.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import finalization_scope_mutation as mutation_mod
from aiworkhub import launch_replay_guard, learning_commit, process_launcher
from aiworkhub.semantic_edit_evidence import semantic_edit_path_identifier
from aiworkhub.worker_workspace import WorkerWorkspace, WorkspaceError, enforce_scope

ALLOWED = "tests/test_mine.py"
ZEROED = (
    "tests/test_source_graph_partition.py",
    "tests/test_source_graph_query_diff_mode_rm00071.py",
    "tests/test_source_graph_query_normalization.py",
    "tests/test_source_graph_rust.py",
)


ORIGINAL = b"def test_x():\n    assert True\n"


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "core.autocrlf=false", *args],
        cwd=root, check=True, capture_output=True,
    )


def _workspace(tmp_path: Path, *, tree_has_zeroed: bool, git: bool = False) -> WorkerWorkspace:
    root = tmp_path / "wt"
    (root / "tests").mkdir(parents=True)
    for relative in (ALLOWED, *ZEROED):
        (root / relative).write_bytes(ORIGINAL)
    if git:
        _git(root, "init", "-q")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "base")
    tree = {ALLOWED: None}
    if tree_has_zeroed:
        tree.update({relative: None for relative in ZEROED})
    return WorkerWorkspace(
        request_id="req-nf02625", repo=root, path=root, home=root,
        allowed_writes=(ALLOWED,), parent_baseline={}, workspace_baseline={},
        tree_baseline=tree,
    )


def _measured(workspace: WorkerWorkspace) -> list[str]:
    """Git-free delta: every fixture path whose bytes left the base content."""
    rows = []
    for relative in (ALLOWED, *ZEROED):
        target = workspace.path / relative
        if not target.is_file() or target.read_bytes() != ORIGINAL:
            rows.append(relative)
    return sorted(rows)


def _scope_error(workspace: WorkerWorkspace) -> WorkspaceError:
    outside = [p for p in _measured(workspace) if p != ALLOWED]
    assert outside
    return WorkspaceError("scope_violation:" + ",".join(outside))


def _path_id(relative: str) -> str:
    return semantic_edit_path_identifier(relative)


def _classify(workspace, error, *, exit_epoch, touched=(), git=False):
    """``touched`` holds ledger path ids; the default is a verified ledger naming only ALLOWED."""
    ids = touched if touched else frozenset({_path_id(ALLOWED)})
    return mutation_mod.classify_scope_violation(
        workspace, error, worker_exit_epoch=exit_epoch,
        touched_path_ids=lambda: ids, git_phase="worker_finalization", git_timeout=60,
        measure=None if git else (lambda: _measured(workspace)),
    )


def _incident(tmp_path: Path, *, tree_has_zeroed: bool, git: bool = False):
    workspace = _workspace(tmp_path, tree_has_zeroed=tree_has_zeroed, git=git)
    (workspace.path / ALLOWED).write_bytes(b"def test_x():\n    assert 1\n")
    exit_epoch = time.time() - 30.0  # the worker exited before anything below
    for relative in ZEROED:
        (workspace.path / relative).write_bytes(b"")
    return workspace, exit_epoch


def _assert_incident_reclassified(workspace, error, found) -> None:
    assert isinstance(found, mutation_mod.PostExitWorkspaceMutation)
    assert isinstance(found, WorkspaceError)
    reason = str(found)
    assert reason.startswith(mutation_mod.WORKSPACE_MUTATED_AFTER_WORKER_EXIT + ":")
    assert f"writer={mutation_mod.WRITER_POST_EXIT_PROCESS}" in reason
    assert not reason.startswith("scope_violation")
    assert sorted(row["path"] for row in found.mutated) == sorted(ZEROED)
    assert all(row["bytes"] == 0 for row in found.mutated)
    # The worker's own in-scope delta survives as the rework predecessor.
    assert found.in_scope_paths == (ALLOWED,)
    # Terminal routing: infrastructure, never scope_rejected.
    assert process_launcher._terminal_state_for_workspace_error(found) == "finalize_failed"
    assert process_launcher._terminal_state_for_workspace_error(error) == "scope_rejected"


def test_post_exit_zeroing_is_not_a_candidate_scope_violation(tmp_path: Path) -> None:
    workspace, exit_epoch = _incident(tmp_path, tree_has_zeroed=True)
    error = _scope_error(workspace)
    _assert_incident_reclassified(workspace, error, _classify(workspace, error, exit_epoch=exit_epoch))


def test_incident_through_the_real_git_scope_gate(tmp_path: Path) -> None:
    """End to end with the real ``enforce_scope`` and its Git measurement."""
    workspace, exit_epoch = _incident(tmp_path, tree_has_zeroed=True, git=True)
    with pytest.raises(WorkspaceError) as caught:
        enforce_scope(workspace, git_phase="worker_finalization")
    assert str(caught.value).startswith("scope_violation:")
    found = _classify(workspace, caught.value, exit_epoch=exit_epoch, git=True)
    _assert_incident_reclassified(workspace, caught.value, found)


def test_writer_absent_from_creation_tree_is_named_sparse_fill_residue(tmp_path: Path) -> None:
    workspace, exit_epoch = _incident(tmp_path, tree_has_zeroed=False)
    found = _classify(workspace, _scope_error(workspace), exit_epoch=exit_epoch)
    assert found is not None
    assert found.writer_classes == (mutation_mod.WRITER_SPARSE_FILL_RESIDUE,)
    assert f"writer={mutation_mod.WRITER_SPARSE_FILL_RESIDUE}" in str(found)
    assert set(found.writer_classes) <= mutation_mod.WRITER_CLASSES


def test_real_worker_write_outside_scope_stays_scope_violation(tmp_path: Path) -> None:
    """Negative control: the worker wrote the outside file before it exited."""
    workspace = _workspace(tmp_path, tree_has_zeroed=True)
    (workspace.path / ZEROED[0]).write_bytes(b"x = 1\n")
    error = _scope_error(workspace)
    assert _classify(workspace, error, exit_epoch=time.time() + 60.0) is None
    assert process_launcher._terminal_state_for_workspace_error(error) == "scope_rejected"


def test_mixed_pre_and_post_exit_writes_stay_scope_violation(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, tree_has_zeroed=True)
    (workspace.path / ZEROED[0]).write_bytes(b"x = 1\n")  # the worker, before exit
    exit_epoch = time.time() + 0.1
    time.sleep(2.6)  # past the 2 s mtime-granularity slack after the exit
    (workspace.path / ZEROED[1]).write_bytes(b"")  # someone else, after exit
    assert _classify(workspace, _scope_error(workspace), exit_epoch=exit_epoch) is None


def test_receipt_touched_path_stays_scope_violation(tmp_path: Path) -> None:
    workspace, exit_epoch = _incident(tmp_path, tree_has_zeroed=True)
    error = _scope_error(workspace)
    gate = {"verification": {"ok": True, "semantic_edit_apply_receipts": [
        {"path_sha256": _path_id(ZEROED[2])},
    ]}}
    touched = mutation_mod.receipt_paths(gate)
    assert _classify(workspace, error, exit_epoch=exit_epoch, touched=touched) is None


@pytest.mark.parametrize(
    "case", ["no_exit", "receipts_unknown", "receipts_raise", "deleted", "measure_fails"]
)
def test_unknown_evidence_fails_closed(tmp_path: Path, case: str) -> None:
    workspace, exit_epoch = _incident(tmp_path, tree_has_zeroed=True)
    if case == "deleted":
        (workspace.path / ZEROED[1]).unlink()
    error = _scope_error(workspace)

    def _raise():
        raise RuntimeError("ledger unreadable")

    def _measure():
        if case == "measure_fails":
            raise WorkspaceError("worker_finalization_git_fallback_failed:x")
        return _measured(workspace)

    result = mutation_mod.classify_scope_violation(
        workspace, error,
        worker_exit_epoch=None if case == "no_exit" else exit_epoch,
        touched_path_ids=(
            _raise if case == "receipts_raise"
            else (lambda: None) if case == "receipts_unknown"
            else (lambda: ())
        ),
        git_phase="worker_finalization", git_timeout=60, measure=_measure,
    )
    assert result is None


def test_non_scope_error_is_never_reclassified(tmp_path: Path) -> None:
    workspace, exit_epoch = _incident(tmp_path, tree_has_zeroed=True)
    other = WorkspaceError("symlink_output_forbidden:tests/test_mine.py")
    assert _classify(workspace, other, exit_epoch=exit_epoch) is None


def test_exit_epoch_and_receipt_parsing() -> None:
    assert mutation_mod.worker_exit_epoch({"finished_at_epoch": 12.5}) == 12.5
    for bad in (None, {}, {"finished_at_epoch": True}, {"finished_at_epoch": "1"},
                {"finished_at_epoch": float("nan")}, {"finished_at_epoch": -1}):
        assert mutation_mod.worker_exit_epoch(bad) is None
    # An absent, malformed or unverified ledger is unknown, never "untouched".
    for unknown in (None, {}, {"verification": "x"}, {"verification": {"ok": False}},
                    {"verification": {"semantic_edit_apply_receipts": []}}):
        assert mutation_mod.receipt_paths(unknown) is None
    mine, other = _path_id(ALLOWED), _path_id("src/a.py")
    gate = {"verification": {"ok": True, "semantic_edit_apply_receipts": [
        {"path_sha256": mine, "range_count": 1}, "junk",
    ], "semantic_edit_exception_declarations": [{"path_sha256": other}]}}
    assert mutation_mod.receipt_paths(gate) == frozenset({mine, other})
    assert mutation_mod.receipt_paths(
        {"verification": {"ok": True, "semantic_edit_apply_receipts": []}}
    ) == frozenset()
    # An apply the ledger cannot join to a path makes every path unknown.
    unattributed = {"verification": {"ok": True, "semantic_edit_apply_receipts": [
        {"path_sha256": mine}, {"range_count": 1},
    ]}}
    assert mutation_mod.receipt_paths(unattributed) is None


def test_infrastructure_reject_does_not_charge_reject_depth() -> None:
    category = learning_commit.classify_failure_category(
        terminal_substatus=mutation_mod.TERMINAL_STATE
    ).value
    assert category != learning_commit.FailureCategory.CANDIDATE_CODE.value
    scope_category = learning_commit.classify_failure_category(
        terminal_substatus="scope_rejected"
    ).value

    def _event(cat: str, rid: str) -> dict:
        return {
            "to": launch_replay_guard.REJECT_DEPTH_COUNTED_DISPOSITION,
            "failure_category": cat, "failure_category_source": "terminal_evidence",
            "contract_identity": "contract-1", "request_id": rid, "actor": "manager",
            "reason": "rework",
        }

    counted = launch_replay_guard.counted_candidate_code_rejects(
        [_event(category, "infra"), _event("candidate_code", "code")], "contract-1"
    )
    assert counted == ["code"]
    assert scope_category != category


def _integrity_method():
    for value in vars(process_launcher).values():
        if isinstance(value, type) and "_retained_review_workspace_integrity" in vars(value):
            return vars(value)["_retained_review_workspace_integrity"]
    raise AssertionError("retained review workspace integrity check not found")


@pytest.mark.parametrize("substatus,expected", [
    ("scope_rejected", (True, "review_workspace_scope_rejected_unhashed")),
    ("validation_failed", (False, "review_workspace_hashes_missing")),
])
def test_scope_rejected_workspace_survives_until_disposed(
    tmp_path: Path, substatus: str, expected: tuple
) -> None:
    repo = (tmp_path / "repo")
    path = (tmp_path / "wt")
    home = (tmp_path / "home")
    for directory in (repo, path, home):
        directory.mkdir()
    workspace = WorkerWorkspace(
        request_id="req-keep", repo=repo.resolve(), path=path.resolve(), home=home.resolve(),
        allowed_writes=(ALLOWED,), parent_baseline={}, workspace_baseline={},
    )
    card = {"terminal_review": {"substatus": substatus, "evidence": {
        "request_identity": {"request_id": "req-keep"},
        "workspace": workspace.as_metadata(),
        "changed_paths": [] if substatus == "scope_rejected" else [ALLOWED],
    }}}
    owner = SimpleNamespace(repo=repo.resolve())
    assert _integrity_method()(owner, card, "req-keep", workspace) == expected


def test_launcher_imports_the_single_owner() -> None:
    assert process_launcher._scope_mutation is mutation_mod


# --- The writer: a dead finalizer's sparse toolchain fill -------------------


def _sparse_fill_incident(tmp_path: Path):
    """Sparse candidate: ZEROED were never materialized; a killed fill leaves 0-byte files."""
    workspace = _workspace(tmp_path, tree_has_zeroed=False)
    for relative in ZEROED:
        (workspace.path / relative).unlink()
    (workspace.path / ALLOWED).write_bytes(b"def test_x():\n    assert 1\n")
    exit_epoch = time.time() - 30.0
    for relative in ZEROED:  # open("xb") ran, the copy never did: the finalizer died
        (workspace.path / relative).open("xb").close()
    return workspace, exit_epoch


def _sparse_measured(workspace: WorkerWorkspace) -> list[str]:
    """A path outside the creation manifest is a change only while it exists."""
    baseline = workspace.tree_baseline or {}
    rows = []
    for relative in (ALLOWED, *ZEROED):
        target = workspace.path / relative
        if relative not in baseline:
            if target.exists():
                rows.append(relative)
        elif not target.is_file() or target.read_bytes() != ORIGINAL:
            rows.append(relative)
    return sorted(rows)


def _gate(workspace: WorkerWorkspace, exit_epoch: float, measure):
    def _enforce() -> list[str]:
        observed = measure()
        outside = [path for path in observed if path != ALLOWED]
        if outside:
            raise WorkspaceError("scope_violation:" + ",".join(outside))
        return observed

    def _classify_bound(error: BaseException):
        return mutation_mod.classify_scope_violation(
            workspace, error, worker_exit_epoch=exit_epoch,
            touched_path_ids=lambda: frozenset({_path_id(ALLOWED)}),
            git_phase="worker_finalization", git_timeout=60, measure=measure,
        )

    return mutation_mod.enforce_scope_after_worker_exit(
        workspace, enforce=_enforce, classify=_classify_bound
    )


def test_dead_fill_residue_is_reaped_and_the_worker_delta_passes(tmp_path: Path) -> None:
    workspace, exit_epoch = _sparse_fill_incident(tmp_path)
    assert _gate(workspace, exit_epoch, lambda: _sparse_measured(workspace)) == [ALLOWED]
    for relative in ZEROED:
        assert not (workspace.path / relative).exists()
    assert (workspace.path / ALLOWED).read_bytes() == b"def test_x():\n    assert 1\n"


def test_post_exit_change_to_a_materialized_file_is_not_reaped(tmp_path: Path) -> None:
    workspace, exit_epoch = _incident(tmp_path, tree_has_zeroed=True)
    with pytest.raises(mutation_mod.PostExitWorkspaceMutation) as caught:
        _gate(workspace, exit_epoch, lambda: _measured(workspace))
    assert caught.value.writer_classes == (mutation_mod.WRITER_POST_EXIT_PROCESS,)
    for relative in ZEROED:
        assert (workspace.path / relative).is_file()


def test_gate_keeps_a_real_worker_scope_violation_and_reaps_nothing(tmp_path: Path) -> None:
    """Negative control through the reaping gate: the worker wrote it before exit."""
    workspace, _exit = _sparse_fill_incident(tmp_path)
    with pytest.raises(WorkspaceError) as caught:
        _gate(workspace, time.time() + 60.0, lambda: _sparse_measured(workspace))
    assert not isinstance(caught.value, mutation_mod.PostExitWorkspaceMutation)
    assert str(caught.value).startswith("scope_violation:")
    for relative in ZEROED:
        assert (workspace.path / relative).is_file()


def test_residue_changed_since_classification_is_not_reaped(tmp_path: Path) -> None:
    workspace, exit_epoch = _sparse_fill_incident(tmp_path)
    found = _classify(workspace, WorkspaceError("scope_violation:x"), exit_epoch=exit_epoch,
                      touched=frozenset({_path_id(ALLOWED)}))
    assert found is not None
    assert found.writer_classes == (mutation_mod.WRITER_SPARSE_FILL_RESIDUE,)
    (workspace.path / ZEROED[0]).write_bytes(b"late writer\n")
    assert mutation_mod.reap_sparse_fill_residue(workspace, found) == ()
    for relative in ZEROED:
        assert (workspace.path / relative).is_file()


def test_fenced_finalizer_never_starts_the_sparse_fill() -> None:
    """Every gate that fills the candidate tree is preceded by the fence check."""
    import inspect

    lines = [
        line.strip()
        for line in inspect.getsource(
            process_launcher.ProcessManager._finalize_isolated_request
        ).splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    gates = [i for i, line in enumerate(lines)
             if "quality_evidence.run_review_ready_quality_gate(" in line]
    assert len(gates) == 2
    for index in gates:
        preceding = lines[index - 1]
        if preceding == "try:":  # the fence sits just outside the gate's fail-closed try
            preceding = lines[index - 2]
        assert preceding.startswith(
            "_worker_workspace._raise_if_finalization_cancelled()"
        )
