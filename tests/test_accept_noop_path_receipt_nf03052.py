"""NF-2026-03052: accept a candidate whose sealed paths include a no-op path.

A worker created a file and deleted it again: the sealed ``changed_path_hashes``
name it with hash ``None`` and the parent baseline records it absent.
``promotion_merge.promote_merged`` drops such a path (NF-2026-02452) so
``promoted_paths`` omits it, but the accepted-outcome receipt was built from the
unfiltered sealed hashes and ``accepted_outcome_receipt`` refused
``post_promotion_candidate_mismatch`` (``paths != sorted(changed_path_hashes)``).

The receipt now takes its hashes through the SAME predicate promotion uses
(``promotion_merge.drop_noop_candidate_hashes``); real paths are never dropped
and the post-promotion check itself is unchanged.
"""

from __future__ import annotations

import dataclasses
import hashlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    process_launcher,
    process_launcher_acceptance,
    promotion_merge,
    task_engine,
)

import test_accept_promotion_merge_receipt as _merge_receipt  # noqa: E402
import test_accept_with_manager_correction_nf01436 as _nf01436  # noqa: E402
import test_promotion_three_way_merge as _merge_suite  # noqa: E402

REAL = _merge_receipt.MERGE_TARGET
NOOP = "created_then_deleted.txt"


def _git_repo(path: Path) -> Path:
    """A real repository holding the three-way-merge suite's launch commit."""
    path.mkdir(parents=True, exist_ok=True)
    _merge_suite._git(path, "init", "-q")
    _merge_suite._git(path, "config", "user.email", "test@example.com")
    _merge_suite._git(path, "config", "user.name", "Test")
    (path / REAL).write_bytes(_merge_receipt.LAUNCH.encode("utf-8"))
    (path / "other.txt").write_bytes(_merge_suite.BASE_OTHER)
    _merge_suite._git(path, "add", REAL, "other.txt")
    _merge_suite._git(path, "commit", "-qm", "launch")
    return path


def _with_noop_baseline(workspace):
    """``workspace`` whose parent baseline records ``NOOP`` as absent (None)."""
    return dataclasses.replace(
        workspace, parent_baseline={**workspace.parent_baseline, NOOP: None}
    )


# ---------------------------------------------------------------------------
# The shared predicate.
# ---------------------------------------------------------------------------
def test_noop_hashes_use_the_predicate_promotion_uses(tmp_path: Path) -> None:
    # Candidate bytes for REAL differ from its baseline; NOOP is absent on both.
    workspace = SimpleNamespace(
        path=tmp_path,
        parent_baseline={
            REAL: hashlib.sha256(_merge_receipt.LAUNCH.encode("utf-8")).hexdigest(),
            NOOP: None,
        },
    )
    (workspace.path / REAL).write_bytes(_nf01436.CANDIDATE.encode("utf-8"))
    hashes = {REAL: _nf01436.CANDIDATE_DIGEST, NOOP: None}

    kept = promotion_merge.drop_noop_candidate_hashes(workspace, hashes)

    assert kept == {REAL: _nf01436.CANDIDATE_DIGEST}
    assert sorted(kept) == promotion_merge.drop_noop_candidate_paths(workspace, hashes)


def test_workspace_without_a_baseline_keeps_every_path() -> None:
    workspace = SimpleNamespace(path=Path("."), parent_baseline={})
    hashes = {REAL: "a" * 64, NOOP: None}

    assert promotion_merge.drop_noop_candidate_hashes(workspace, hashes) == hashes


def test_receipt_builder_still_refuses_a_real_path_missing_from_promotion(
    tmp_path: Path,
) -> None:
    """The post-promotion check is not weakened for real paths."""
    repo = _nf01436._promoted_repo(tmp_path, "real-missing", _nf01436.CANDIDATE)

    with pytest.raises(process_launcher_acceptance.WorkspaceError) as excinfo:
        process_launcher_acceptance.accepted_outcome_receipt(
            repo,
            task_id=_nf01436.TASK_ID,
            request_id=_nf01436.REQUEST_ID,
            claim_epoch=_nf01436.CLAIM_EPOCH,
            base_oid=_nf01436.BASE_OID,
            promoted_paths=[_nf01436.TARGET],
            changed_path_hashes={
                _nf01436.TARGET: _nf01436.CANDIDATE_DIGEST,
                "src/demo/other_real.py": "b" * 64,
            },
            attempt_artifact_manifest=_nf01436._manifest(),
        )

    assert str(excinfo.value) == "post_promotion_candidate_mismatch"


# ---------------------------------------------------------------------------
# End to end: the real accept over a candidate with a created-then-deleted path.
# ---------------------------------------------------------------------------
def test_accept_succeeds_and_omits_the_noop_path_from_the_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_target_card = _nf01436._target_card

    def _card_with_noop(**kwargs) -> dict:
        card = real_target_card(**kwargs)
        card["allowed_writes"] = [REAL, NOOP]
        evidence = card["terminal_review"]["evidence"]
        evidence["changed_paths"] = sorted([REAL, NOOP])
        evidence["changed_path_hashes"] = {
            REAL: _nf01436.CANDIDATE_DIGEST,
            NOOP: None,
        }
        # The sealed workspace metadata carries the parent baseline in
        # production (``WorkerWorkspace.as_metadata``); accept validation reads
        # the no-op fact from it.
        evidence["workspace"] = {
            **evidence["workspace"],
            "parent_baseline": {NOOP: None},
        }
        return card

    monkeypatch.setattr(_nf01436, "_target_card", _card_with_noop)
    monkeypatch.setattr(_nf01436, "TARGET", REAL)
    monkeypatch.setattr(_nf01436, "_StubManager", _merge_receipt._MergingStubManager)
    manager = _nf01436._accept_env(
        tmp_path, monkeypatch, findings=[], dispositions=[]
    )
    repo = _git_repo(manager.repo)
    workspace = _with_noop_baseline(
        _merge_suite._make_workspace(monkeypatch, tmp_path, repo, _nf01436.REQUEST_ID)
    )
    # The worker created ``NOOP`` and deleted it again: absent from the base and
    # from the candidate, yet named by the sealed evidence and the changed set.
    (workspace.path / REAL).write_bytes(_nf01436.CANDIDATE.encode("utf-8"))
    assert not (workspace.path / NOOP).exists()

    monkeypatch.setattr(
        process_launcher, "enforce_scope", lambda *a, **k: sorted([REAL, NOOP])
    )
    monkeypatch.setattr(
        process_launcher,
        "WorkerWorkspace",
        SimpleNamespace(from_metadata=lambda meta: workspace),
    )
    monkeypatch.setattr(
        process_launcher,
        "_run_full_snapshot_validations",
        lambda source, card, latest, changed: ([], {"combined_tree": {}}),
    )

    result = _nf01436._accept(manager)

    assert result["ok"] is True, result.get("error")
    assert result["promoted_paths"] == [REAL]
    receipt = result["accepted_outcome_receipt"]
    assert receipt["promoted_paths"] == [REAL]
    assert receipt["changed_path_hashes"] == {REAL: _nf01436.CANDIDATE_DIGEST}
    assert NOOP not in receipt["changed_path_hashes"]
    assert not (repo / NOOP).exists()


# ---------------------------------------------------------------------------
# Receipt validation (task_engine) over sealed evidence that names a no-op path.
# ---------------------------------------------------------------------------
def _sealed_card(repo: Path, *, baseline: dict, hashes: dict) -> dict:
    card = _nf01436._receipt_card(repo)
    evidence = card["terminal_review"]["evidence"]
    evidence["changed_paths"] = sorted(hashes)
    evidence["changed_path_hashes"] = dict(hashes)
    evidence["workspace"] = {"base_oid": _nf01436.BASE_OID, "parent_baseline": baseline}
    return card


def _receipt(repo: Path, hashes: dict) -> dict:
    return process_launcher_acceptance.accepted_outcome_receipt(
        repo,
        task_id=_nf01436.TASK_ID,
        request_id=_nf01436.REQUEST_ID,
        claim_epoch=_nf01436.CLAIM_EPOCH,
        base_oid=_nf01436.BASE_OID,
        promoted_paths=sorted(hashes),
        changed_path_hashes=hashes,
        attempt_artifact_manifest=_nf01436._manifest(),
    )


def test_validation_accepts_a_receipt_that_omits_a_sealed_noop_path(
    tmp_path: Path,
) -> None:
    repo = _nf01436._promoted_repo(tmp_path, "noop-valid", _nf01436.CANDIDATE)
    target = _nf01436.TARGET
    card = _sealed_card(
        repo,
        baseline={NOOP: None, target: "c" * 64},
        hashes={target: _nf01436.CANDIDATE_DIGEST, NOOP: None},
    )
    receipt = _receipt(repo, {target: _nf01436.CANDIDATE_DIGEST})

    validated, error = task_engine._validate_accepted_outcome_receipt(
        repo, card, _nf01436.TASK_ID, _nf01436.REQUEST_ID, receipt
    )

    assert error == ""
    assert validated == receipt
    assert NOOP not in validated["changed_path_hashes"]


def test_validation_still_refuses_a_real_path_omitted_from_the_receipt(
    tmp_path: Path,
) -> None:
    """Without a matching baseline entry a sealed path is real and must be promoted."""
    repo = _nf01436._promoted_repo(tmp_path, "real-omitted", _nf01436.CANDIDATE)
    target = _nf01436.TARGET
    card = _sealed_card(
        repo,
        baseline={target: "c" * 64},  # NOOP has no baseline entry: kept
        hashes={target: _nf01436.CANDIDATE_DIGEST, NOOP: None},
    )
    receipt = _receipt(repo, {target: _nf01436.CANDIDATE_DIGEST})

    validated, error = task_engine._validate_accepted_outcome_receipt(
        repo, card, _nf01436.TASK_ID, _nf01436.REQUEST_ID, receipt
    )

    assert validated is None
    assert error == "accepted_outcome_receipt_identity_mismatch"


def test_validation_does_not_drop_a_path_whose_bytes_differ_from_the_baseline(
    tmp_path: Path,
) -> None:
    """A sealed digest that differs from its baseline is real, even if baseline is None."""
    repo = _nf01436._promoted_repo(tmp_path, "created", _nf01436.CANDIDATE)
    target = _nf01436.TARGET
    card = _sealed_card(
        repo,
        baseline={target: None},  # newly created file: baseline absent, bytes present
        hashes={target: _nf01436.CANDIDATE_DIGEST},
    )

    validated, error = task_engine._validate_accepted_outcome_receipt(
        repo,
        card,
        _nf01436.TASK_ID,
        _nf01436.REQUEST_ID,
        _receipt(repo, {}),
    )

    assert validated is None
    assert error == "accepted_outcome_receipt_identity_mismatch"


def test_validation_accepts_a_correction_that_restores_a_path_to_its_baseline(
    tmp_path: Path,
) -> None:
    """Promotion drops the restored path, so validation judges the CORRECTED bytes."""
    repo = _nf01436._promoted_repo(tmp_path, "restored", _nf01436.CANDIDATE)
    target, restored = _nf01436.TARGET, "src/demo/restored.py"
    baseline = "c" * 64
    card = _sealed_card(
        repo,
        baseline={target: "e" * 64, restored: baseline},
        hashes={target: _nf01436.CANDIDATE_DIGEST, restored: "d" * 64},
    )
    receipt = _receipt(repo, {target: _nf01436.CANDIDATE_DIGEST})
    receipt["manager_correction"] = {
        "patch_sha256": "a" * 64,
        "finding_ids": ["reviewer:correctness:x"],
        "reason": "restore the file",
        "paths": [restored],
        "candidate_path_hashes": {restored: "d" * 64},
        "corrected_path_hashes": {restored: baseline},
    }

    validated, error = task_engine._validate_accepted_outcome_receipt(
        repo, card, _nf01436.TASK_ID, _nf01436.REQUEST_ID, _nf01436._resign(receipt)
    )

    assert error == ""
    assert validated is not None
