"""NF-2026-03034: the janitor keeps a union tree whose source went live after the plan.

``_janitor_validation_trees`` classified every union from the liveness snapshot
``_orphan_tree_plan`` took before it listed directories; immediately before a
delete it re-checked only the host stage marker. A source that flipped
``finalize_failed`` -> ``finalizing`` and built a union lost it 14 s later, and
finalization failed with ``non_file_promotion_target``. The delete now re-runs
``_combined_tree_keep_reason`` against a fresh ``_janitor_liveness`` snapshot and
keeps the tree (``touched_since_scan``) when any source is live; a union whose
sources stay idle is still reclaimed. The flip is driven between the plan and
the delete by wrapping the real ``_orphan_tree_plan``.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import process_launcher, storage_retention

try:  # the NF-2026-02725 / NF-2026-02954 fixtures are imported, never copied
    from tests import test_storage_stranded_pins_nf02725 as nf02725
    from tests import test_validation_tree_retention_nf02954 as nf02954
except ImportError:  # pragma: no cover - rootdir-relative test imports
    import test_storage_stranded_pins_nf02725 as nf02725  # type: ignore[no-redef]
    import test_validation_tree_retention_nf02954 as nf02954  # type: ignore[no-redef]

repo = nf02725.repo
_seed_tree, _rid, _wire = nf02725._seed_tree, nf02725._rid, nf02725._wire
_union, _event, _fresh, _sweep, _kept, _age = (
    nf02954._union, nf02954._event, nf02954._fresh, nf02954._sweep, nf02954._kept, nf02954._age,
)


def test_states_used_here_are_classified_by_the_real_launcher_set() -> None:
    assert "finalize_failed" in process_launcher.TERMINAL_PROCESS_STATES
    assert "finalizing" not in process_launcher.TERMINAL_PROCESS_STATES
    assert "finalizing" not in storage_retention._POST_DECISION_FINAL_STATES


def _after_plan(monkeypatch: pytest.MonkeyPatch, action: Any) -> list[dict[str, Any]]:
    """Run ``action`` after the real plan is taken and before any delete."""
    original = storage_retention._orphan_tree_plan
    plans: list[dict[str, Any]] = []
    caller = threading.get_ident()

    def plan_then_act(*args: Any, **kwargs: Any) -> dict[str, Any]:
        plan = original(*args, **kwargs)
        # A janitor thread another test left behind sweeps its own repo through here.
        if threading.get_ident() == caller:
            plans.append(plan)
            action()
        return plan

    monkeypatch.setattr(storage_retention, "_orphan_tree_plan", plan_then_act)
    return plans


def _planned(plans: list[dict[str, Any]]) -> dict[str, bool]:
    assert len(plans) == 1
    return {row["id"]: row["reclaimable"] for row in plans[0]["trees"]}


def test_union_whose_source_starts_finalizing_after_the_plan_is_kept(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flipped, idle = _rid(1), _rid(2)
    flipped_union = _seed_tree(repo, _union(flipped), pin=False)
    idle_union = _seed_tree(repo, _union(idle), pin=False)
    latest = {flipped: _event("finalize_failed", 1), idle: _event("finalize_failed", 2)}
    _wire(monkeypatch, tmp_path, latest)
    plans = _after_plan(
        monkeypatch, lambda: latest.update({flipped: _event("finalizing", 1)})
    )

    result = _sweep(repo, _fresh(flipped_union, idle_union))

    # Both unions were reclaimable on the plan-time snapshot: the race is real.
    assert _planned(plans) == {flipped_union.name: True, idle_union.name: True}
    assert result["ok"] is True, result
    assert flipped_union.is_dir()
    assert _kept(result) == {flipped_union.name: "touched_since_scan"}
    assert [row["id"] for row in result["removed"]] == [idle_union.name]
    assert result["removed_count"] == 1
    assert not idle_union.exists()


def test_union_whose_sources_stay_idle_is_still_reclaimed(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _rid(11)
    union = _seed_tree(repo, _union(source), pin=False)
    _wire(monkeypatch, tmp_path, {source: _event("finalize_failed")})
    plans = _after_plan(monkeypatch, lambda: None)

    result = _sweep(repo, _fresh(union))

    assert _planned(plans) == {union.name: True}
    assert result["ok"] is True, result
    assert [row["id"] for row in result["removed"]] == [union.name]
    assert result["removed"][0]["reason"] == "validation_tree_reclaimable"
    assert result["kept"] == []
    assert not union.exists()


def test_ownerless_union_claimed_by_a_live_source_after_the_plan_is_kept(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _rid(21)
    union = _seed_tree(repo, _union(source), pin=False)
    latest: dict[str, dict[str, Any]] = {}
    _wire(monkeypatch, tmp_path, latest)
    now = 10.0**9
    _age(monkeypatch, {union: storage_retention._validation_tree_grace_seconds() + 1}, now)
    plans = _after_plan(monkeypatch, lambda: latest.update({source: _event("finalizing")}))

    result = _sweep(repo, now)

    # No ledger source vouched for it at plan time: idle past the grace, released.
    assert _planned(plans) == {union.name: True}
    assert result["ok"] is True, result
    assert _kept(result) == {union.name: "touched_since_scan"}
    assert result["removed"] == []
    assert union.is_dir()


def test_union_whose_ledger_vanishes_after_the_plan_is_kept(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _rid(31)
    union = _seed_tree(repo, _union(source), pin=False)
    _wire(monkeypatch, tmp_path, {source: _event("finalize_failed")})
    plans = _after_plan(monkeypatch, (tmp_path / "process.jsonl").unlink)

    result = _sweep(repo, _fresh(union))

    # Without a ledger nothing re-proves the source idle: keep, never guess.
    assert _planned(plans) == {union.name: True}
    assert _kept(result) == {union.name: "touched_since_scan"}
    assert union.is_dir()
