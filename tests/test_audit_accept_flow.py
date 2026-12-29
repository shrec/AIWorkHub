"""Audit of the accept's own run (process_launcher_accept_review.py 4538-8960).

Every ``xfail`` below is strict, names the exact exception, and has a plain
passing control with the same setup and a neighbouring input that already
works. The remaining tests pin the riskiest branches no existing test covers.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher  # noqa: E402
from aiworkhub import process_launcher_accept_review as par  # noqa: E402

import test_accept_review_in_flight_nf01626 as _flight  # noqa: E402
import test_accept_with_manager_correction_nf01436 as _nf  # noqa: E402

TARGET = _nf.TARGET


# --------------------------------------------------------------------------- #
# (b) accept-in-flight markers of ended processes are never swept.
# --------------------------------------------------------------------------- #


def _stale_marker_of_an_exited_process(process_dir: Path) -> Path:
    """Plant the marker ``accept_review`` wrote for (T-1, R-1) before its process ended."""
    pid, ticks = _flight._exited_process()
    path = par._accept_in_flight_path(
        SimpleNamespace(process_dir=process_dir), _flight.TASK_ID, _flight.REQUEST_ID
    )
    _flight._plant(
        path,
        _flight._marker(pid=pid, ticks=ticks, started_at="2026-12-01T09:00:00+00:00"),
    )
    return path


def test_control_a_claim_on_the_same_request_clears_its_stale_marker(tmp_path: Path) -> None:
    stale = _stale_marker_of_an_exited_process(tmp_path)
    manager = SimpleNamespace(process_dir=tmp_path)

    claim = par._accept_in_flight_marker(manager, _flight.TASK_ID, _flight.REQUEST_ID)
    with claim:
        assert claim.refusal is None

    assert not stale.exists()


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/process_launcher_accept_review.py:4344-4389 "
        "_create_accept_marker clears only the marker of its own (task, request) key; "
        "nothing else removes the marker of a killed accept, so process_dir/.accept-in-flight "
        "only grows (observed: four markers weeks old). Caller: ProcessManager.accept_review "
        "via aiworkhub_agent_accept_review."
    ),
)
def test_a_claim_sweeps_the_stale_markers_of_other_requests(tmp_path: Path) -> None:
    stale = _stale_marker_of_an_exited_process(tmp_path)
    manager = SimpleNamespace(process_dir=tmp_path)

    claim = par._accept_in_flight_marker(manager, "T-other", "R-other")
    with claim:
        assert claim.refusal is None

    assert not stale.exists()


# --------------------------------------------------------------------------- #
# The locked re-validation runs the declared rows again, in the retained
# worktree, and the candidate-hash check that guards the first run is not
# repeated for it.
# --------------------------------------------------------------------------- #


def _plain_accept_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _nf._StubManager:
    manager = _nf._accept_env(tmp_path, monkeypatch, findings=[], dispositions=[])
    # A peer's promotion moved canonical under the candidate while run 1 validated:
    # the verdict ``_canonical_drift_paths`` gives (the NF-2026-02026 test spies it the same way).
    monkeypatch.setattr(par, "_canonical_drift_paths", lambda *_a, **_k: {TARGET})
    return manager


def _install_rewriting_validation(
    manager: _nf._StubManager, monkeypatch: pytest.MonkeyPatch, *, rewrite_on_run: int
) -> list[int]:
    """Fake the declared run; the drift verdict above forces run 2 under the lock.

    Run ``rewrite_on_run`` rewrites the changed path inside the retained
    worktree, as a test or build step can (NF-2026-02409).
    """
    runs: list[int] = []

    def _full_snapshot(workspace, card, latest, changed, **_kwargs):
        runs.append(len(runs) + 1)
        if len(runs) == rewrite_on_run:
            (workspace.path / TARGET).write_text("rewritten by validation\n", encoding="utf-8")
        return [], {"combined_tree": {}}

    monkeypatch.setattr(process_launcher, "_run_full_snapshot_validations", _full_snapshot)
    return runs


def _assert_refused_before_any_promotion(manager: _nf._StubManager, result: dict) -> None:
    assert result["ok"] is False
    assert str(result["error"]).startswith("revalidation_failed:stored_hash_mismatch:"), result
    assert manager.promoted == []
    assert not (manager.repo / TARGET).exists()


def test_control_a_rewrite_by_the_first_validation_is_refused_before_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _plain_accept_env(tmp_path, monkeypatch)
    runs = _install_rewriting_validation(manager, monkeypatch, rewrite_on_run=1)

    result = _nf._accept(manager)

    assert runs == [1]
    _assert_refused_before_any_promotion(manager, result)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/process_launcher_accept_review.py:8176-8192 "
        "the re-validation under the promotion lock reruns the declared rows in the retained "
        "worktree but the changed-path hash check (8099-8108) is not repeated: bytes a "
        "validation rewrote are written into the main tree, undone only by the receipt check "
        "after the write, and refused under the wrong cause "
        "accepted_outcome_receipt_failed:post_promotion_candidate_mismatch. "
        "Caller: ProcessManager.accept_review via aiworkhub_agent_accept_review."
    ),
)
def test_a_rewrite_by_the_locked_revalidation_is_refused_before_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _plain_accept_env(tmp_path, monkeypatch)
    runs = _install_rewriting_validation(manager, monkeypatch, rewrite_on_run=2)

    result = _nf._accept(manager)

    if runs != [1, 2]:
        raise RuntimeError(f"the locked re-validation did not run: {runs} {result}")
    _assert_refused_before_any_promotion(manager, result)


# --------------------------------------------------------------------------- #
# Branches no existing test covers.
# --------------------------------------------------------------------------- #


def test_stored_hash_mismatch_exempts_only_a_path_absent_on_both_sides(tmp_path: Path) -> None:
    candidate, canonical = tmp_path / "candidate", tmp_path / "canonical"
    candidate.mkdir()
    canonical.mkdir()
    refusal = par._stored_hash_mismatch_refusal(
        {"gone.py": None},
        {},
        candidate_root=candidate,
        canonical_root=canonical,
    )
    assert refusal is None

    (canonical / "gone.py").write_text("x\n", encoding="utf-8")
    refusal = par._stored_hash_mismatch_refusal(
        {"gone.py": None}, {}, candidate_root=candidate, canonical_root=canonical
    )
    assert refusal is not None and '"only_stored":["gone.py"]' in refusal

    for key in ("../escape.py", "/abs.py", "C:/drive.py"):
        refusal = par._stored_hash_mismatch_refusal(
            {key: None}, {}, candidate_root=candidate, canonical_root=canonical
        )
        assert refusal is not None, key


def test_stored_hash_mismatch_names_what_validation_rewrote_and_bounds_the_lists(
    tmp_path: Path,
) -> None:
    accepted = {f"f{index:02d}.py": "a" * 64 for index in range(15)}
    current = {key: "b" * 64 for key in accepted}
    refusal = par._stored_hash_mismatch_refusal(
        accepted,
        current,
        candidate_root=tmp_path,
        canonical_root=tmp_path,
        before_validation=accepted,
    )
    assert refusal is not None
    detail = __import__("json").loads(refusal.partition(":")[2])
    assert len(detail["digest_changed"]) == par._STORED_HASH_MISMATCH_LIST_LIMIT
    assert detail["omitted"] == {
        "digest_changed": 15 - par._STORED_HASH_MISMATCH_LIST_LIMIT,
        "mutated_by_validation": 15 - par._STORED_HASH_MISMATCH_LIST_LIMIT,
    }
    assert detail["digest_changed"][0]["stored"] == "a" * par._STORED_HASH_DIGEST_CHARS


@pytest.mark.parametrize(
    ("drifted", "candidate", "touching"),
    [
        (["Src/Pkg"], ["src/pkg/mod.py"], True),
        (["src\\pkg"], ["src/pkg/mod.py"], True),
        (["src/pkg/*.py"], ["src/pkg/mod.py"], True),
        ([".", ], ["anything.py"], True),
        (["src/pkg"], ["src/pkgx/mod.py"], False),
        (["docs"], ["src/pkg/mod.py"], False),
    ],
)
def test_stale_inputs_touching_candidate_membership(
    drifted: list[str], candidate: list[str], touching: bool
) -> None:
    assert bool(par._stale_inputs_touching_candidate(drifted, candidate)) is touching


def test_nested_phase_seconds_are_attributed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    readings = iter([0.0, 0.0, 1.0, 4.0, 10.0, 12.0])
    monkeypatch.setattr(
        par, "time", SimpleNamespace(monotonic=lambda: next(readings), sleep=lambda _s: None)
    )
    with par.accept_phases_recorded() as phases:
        total = par.accept_total_started()
        with par.accept_phase("outer"):
            with par.accept_phase("inner"):
                pass
        report = par.phases_with_unattributed(phases, total)

    assert report["outer"] == 10.0
    assert report["inner"] == 3.0
    assert report[par.ACCEPT_UNATTRIBUTED_KEY] == 2.0
