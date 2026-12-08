"""NF-2026-02557: a host-stage promotion_merge_conflict is a final, named failure.

A ``WorkspaceError`` coded ``promotion_merge_conflict`` raised while the stage
builds its candidate tree used to be recorded as a transient ``error`` that
every accept re-ran (and answered ``host_validation_pending``). It is now a
``failed`` result ``host_stage_merge_conflict:<path>``, stamped with a digest of
the canonical bytes of the candidate-changed paths: accept refuses with the
named conflict and re-runs only once one of those canonical files changes.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import host_validation_stage as hvs
from aiworkhub import worker_workspace as ww
from aiworkhub.promotion_conflict_detail import conflict_detail

REQUEST = "req_nf02557_0123456789"
TASK = "TASK_NF02557"
CHANGED = "src/mod.py"
CARD = {"task_id": TASK, "host_commands": [["git", "diff", "--check"]]}
EVIDENCE = {"changed_path_hashes": {CHANGED: "0" * 64}}
DETAIL = f"host_stage_merge_conflict:{CHANGED}"
REFUSAL = f"host_validation_stage_failed:{DETAIL}"
_REAL_RUN_HOST_STAGE = hvs.run_host_stage


def _conflict() -> ww.WorkspaceError:
    # Exactly the shape promotion_merge.plan_merges raises.
    return ww.WorkspaceError(
        f"promotion_merge_conflict:{CHANGED}:conflicts=1"
        + conflict_detail("a" * 64, "b" * 64, "c" * 64)
    )


def _poll(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    return bool(predicate())


def _superseded(directory: Path) -> list[Path]:
    return sorted(directory.glob("result.superseded.*.json"))


class _Stage:
    """The real stage whose candidate-tree build raises ``error`` every time."""

    def __init__(self, root: Path, error: BaseException) -> None:
        self.error = error
        self.calls = 0
        self.db = root / "hub.sqlite"

    def ops(self, workspace, card, paths, *, state_dir) -> hvs.TreeOps:
        def build_candidate() -> hvs.TreeHandle:
            self.calls += 1
            raise self.error

        def build_base() -> hvs.TreeHandle:
            raise AssertionError("the tree never builds, so no base tree")

        return hvs.TreeOps(
            build_candidate=build_candidate,
            build_base=build_base,
            candidate_paths=tuple(sorted(paths)),
        )

    def __call__(self, **kwargs):
        kwargs.update(
            cpu_capacity=8,
            resource_kwargs={"is_alive": lambda _pid: True, "poll_seconds": 0.01},
        )
        return _REAL_RUN_HOST_STAGE(**kwargs)


def _install(tmp_path: Path, monkeypatch, error: BaseException) -> tuple[_Stage, SimpleNamespace]:
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / CHANGED).write_bytes(b"VALUE = 1\n")
    candidate = tmp_path / "candidate"
    (candidate / "src").mkdir(parents=True, exist_ok=True)
    (candidate / CHANGED).write_bytes(b"VALUE = 2\n")
    stage = _Stage(tmp_path, error)
    monkeypatch.setattr(hvs, "run_host_stage", stage)
    monkeypatch.setattr(hvs, "workspace_tree_ops", stage.ops)
    monkeypatch.setattr(hvs.hub_resource_queue, "default_db_path", lambda _root: stage.db)
    workspace = SimpleNamespace(
        base_oid="b" * 40,
        path=candidate,
        allowed_writes=(CHANGED,),
        repo=tmp_path,
        home=tmp_path / "home",
    )
    return stage, workspace


def _accept(tmp_path: Path, workspace) -> str:
    return hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE)


def _finished(tmp_path: Path, calls: int, stage: _Stage) -> bool:
    directory = hvs.stage_dir(tmp_path, REQUEST)
    return _poll(
        lambda: stage.calls == calls
        and (directory / hvs.RESULT_FILE).exists()
        and not (directory / hvs.RUNNING_FILE).exists()
    )


def test_a_merge_conflict_runs_once_and_every_later_accept_names_it(tmp_path, monkeypatch):
    stage, workspace = _install(tmp_path, monkeypatch, _conflict())
    directory = hvs.stage_dir(tmp_path, REQUEST)

    assert _accept(tmp_path, workspace) == hvs.PENDING_REFUSAL
    assert _finished(tmp_path, 1, stage)
    result = hvs.read_result(tmp_path, REQUEST)
    assert result["state"] == "failed", result
    assert result["detail"] == DETAIL
    assert "error" not in result
    assert result["failed_step"]["step"] == "tree_build"
    assert result["failed_step"]["error_code"] == "promotion_merge_conflict"
    expected = hvs.canonical_changed_paths_digest(tmp_path, [CHANGED])
    assert expected and result[hvs.CHANGED_DIGEST_FIELD] == expected
    assert result[hvs.DIGEST_FIELD] == hvs.implementation_digest()

    kept = _superseded(directory)
    for _ in range(2):  # two consecutive accepts: named refusal, no new run
        refusal = _accept(tmp_path, workspace)
        assert refusal == REFUSAL
        assert "host_stage_merge_conflict" in refusal and CHANGED in refusal
    assert stage.calls == 1
    assert _superseded(directory) == kept
    assert not (directory / hvs.RUNNING_FILE).exists()


def test_a_canonical_change_of_a_changed_path_reruns_the_stage(tmp_path, monkeypatch):
    stage, workspace = _install(tmp_path, monkeypatch, _conflict())
    directory = hvs.stage_dir(tmp_path, REQUEST)
    assert _accept(tmp_path, workspace) == hvs.PENDING_REFUSAL
    assert _finished(tmp_path, 1, stage)
    first = hvs.read_result(tmp_path, REQUEST)

    # An unrelated canonical file is not a key: still final, no rerun.
    (tmp_path / "src" / "other.py").write_bytes(b"OTHER = 1\n")
    assert _accept(tmp_path, workspace) == REFUSAL
    assert stage.calls == 1

    (tmp_path / CHANGED).write_bytes(b"VALUE = 3\n")
    assert _accept(tmp_path, workspace) == hvs.PENDING_REFUSAL
    assert _finished(tmp_path, 2, stage)
    second = hvs.read_result(tmp_path, REQUEST)
    assert second["detail"] == DETAIL
    assert second[hvs.CHANGED_DIGEST_FIELD] != first[hvs.CHANGED_DIGEST_FIELD]
    assert len(_superseded(directory)) == 1
    # The new result is keyed on the new canonical bytes: final again.
    assert _accept(tmp_path, workspace) == REFUSAL
    assert stage.calls == 2


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ww.WorkspaceError(f"promotion_merge_parent_changed:{CHANGED}"), id="parent-changed"),
        pytest.param(ww.WorkspaceError("promotion_merge_conflict:"), id="conflict-without-path"),
        pytest.param(hvs.HostStageError("host_stage_candidate_workspace_prepare_unrecorded"), id="stage"),
        pytest.param(RuntimeError(f"promotion_merge_conflict:{CHANGED}:conflicts=1"), id="not-workspace"),
    ],
)
def test_every_other_tree_build_error_stays_transient(tmp_path, monkeypatch, error):
    stage, workspace = _install(tmp_path, monkeypatch, error)
    assert _accept(tmp_path, workspace) == hvs.PENDING_REFUSAL
    assert _finished(tmp_path, 1, stage)
    result = hvs.read_result(tmp_path, REQUEST)
    assert result["state"] == "error", result
    assert result["error"] == f"{type(error).__name__}:{error}"[:500]
    assert "detail" not in result and hvs.CHANGED_DIGEST_FIELD not in result
    assert result["failed_step"]["step"] == "tree_build"
    # Transient: the next accept re-runs it, exactly as before.
    assert _accept(tmp_path, workspace) == hvs.PENDING_REFUSAL
    assert _finished(tmp_path, 2, stage)


def test_a_merge_conflict_outside_the_tree_build_is_not_reclassified():
    assert hvs._merge_conflict_path("tree_build", _conflict()) == CHANGED
    for step in ("host_commands", "sweep", "manager_correction", "resource_wait"):
        assert hvs._merge_conflict_path(step, _conflict()) is None


def test_candidate_tree_and_review_packet_carry_the_failure_detail(tmp_path, monkeypatch):
    stage, workspace = _install(tmp_path, monkeypatch, _conflict())
    assert _accept(tmp_path, workspace) == hvs.PENDING_REFUSAL
    assert _finished(tmp_path, 1, stage)

    view = hvs.candidate_tree(tmp_path, REQUEST)
    assert view["state"] == "failed" and view["ready"] is False
    assert view["stage_state"] == "failed"
    assert view["detail"] == DETAIL
    assert view["failed_step"]["error_code"] == "promotion_merge_conflict"

    section = hvs.review_packet_section(tmp_path, REQUEST, CARD)
    assert section is not None
    assert section["state"] == "failed"
    assert section["error"] == DETAIL
    assert section["failed_step"]["step"] == "tree_build"
    assert section["candidate_tree"]["detail"] == DETAIL


@pytest.mark.parametrize("stamp", [None, "", "0" * 64], ids=["missing", "empty", "other"])
def test_a_merge_conflict_result_without_the_current_changed_stamp_reruns(
    tmp_path, monkeypatch, stamp
):
    stage, workspace = _install(tmp_path, monkeypatch, _conflict())
    directory = hvs.stage_dir(tmp_path, REQUEST)
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "request_id": REQUEST,
        "state": "failed",
        "detail": DETAIL,
        hvs.DIGEST_FIELD: hvs.implementation_digest(),
        hvs.BASE_DIGEST_FIELD: hvs.card_canonical_base_digest(tmp_path, CARD),
    }
    if stamp is not None:
        payload[hvs.CHANGED_DIGEST_FIELD] = stamp
    hvs._write_json(directory / hvs.RESULT_FILE, payload)
    assert _accept(tmp_path, workspace) == hvs.PENDING_REFUSAL  # fails closed to a rerun
    assert _finished(tmp_path, 1, stage)
    assert len(_superseded(directory)) == 1


def test_changed_paths_digest_is_keyed_on_canonical_bytes_and_fails_closed(tmp_path):
    (tmp_path / "src").mkdir()
    target = tmp_path / CHANGED
    target.write_bytes(b"one\n")
    first = hvs.canonical_changed_paths_digest(tmp_path, [CHANGED])
    assert len(first) == 64
    assert hvs.canonical_changed_paths_digest(tmp_path, [CHANGED, CHANGED]) == first
    target.write_bytes(b"two\n")
    assert hvs.canonical_changed_paths_digest(tmp_path, [CHANGED]) not in ("", first)
    target.unlink()
    absent = hvs.canonical_changed_paths_digest(tmp_path, [CHANGED])
    assert absent and absent == hvs.canonical_changed_paths_digest(tmp_path, [CHANGED])
    for bad in ([], ["../escape.py"], ["/abs.py"], [""]):
        assert hvs.canonical_changed_paths_digest(tmp_path, bad) == ""
    # A stage run without candidate paths stamps "", which is never final.
    result = {
        "state": "failed",
        "detail": DETAIL,
        hvs.CHANGED_DIGEST_FIELD: "",
        hvs.DIGEST_FIELD: hvs.implementation_digest(),
        hvs.BASE_DIGEST_FIELD: "x",
    }
    assert hvs._result_is_final(result, "x", "", "") is False
    assert hvs._result_is_final({**result, hvs.CHANGED_DIGEST_FIELD: "d"}, "x", "", "d") is True
