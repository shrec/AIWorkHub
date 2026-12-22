"""NF-2026-02954: abandoned validation trees are reclaimed without min_age_days.

A ``union2_``/``union_`` tree was kept only while its source attempt was the
live worker, and every other one waited ``min_age_days``; ``nbase_`` and
``hostbase_`` trees a killed process left (its ``finally`` skipped) had no
owner at all. The janitor's validation-tree reclaim (run by the ``orphan_trees``
step, its receipt nested as ``validation_trees``) now reclaims a union as
soon as its source attempt is terminal and no live signal holds it, and an
ownerless base tree once it is idle past a grace no shorter than the longest
bounded stage. A live worker's union, a review_ready source's union and the
recorded host candidate tree are kept; unknown or unreadable ownership keeps
the tree. Age is driven only through the injected ``now`` (utime is not used).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import (
    host_validation_stage,
    process_launcher,
    storage_retention,
    worker_workspace,
)

try:  # the NF-2026-02725 fixtures are imported, never copied
    from tests import test_storage_stranded_pins_nf02725 as nf02725
except ImportError:  # pragma: no cover - rootdir-relative test imports
    import test_storage_stranded_pins_nf02725 as nf02725  # type: ignore[no-redef]

repo = nf02725.repo
_base, _seed_tree, _rid, _wire = nf02725._base, nf02725._seed_tree, nf02725._rid, nf02725._wire


def test_states_used_here_are_classified_by_the_real_launcher_set() -> None:
    assert {"exited", "review_ready"} <= process_launcher.TERMINAL_PROCESS_STATES
    assert "running" not in process_launcher.TERMINAL_PROCESS_STATES


def _union(source_id: str, nonce: str = "1234567890abcdef") -> str:
    return f"union2_{hashlib.sha256(source_id.encode()).hexdigest()[:32]}_{nonce}"


def _event(state: str, number: int = 1) -> dict[str, Any]:
    return {"state": state, "task_id": f"T-{number}", "pid": 4242}


def _fresh(*request_dirs: Path) -> float:
    """A clock one second after the newest tree was touched: far under any age bound."""
    return max(nf02725._mtime(request_dir) for request_dir in request_dirs) + 1


def _sweep(repo: Path, now: float) -> dict[str, Any]:
    return storage_retention._janitor_validation_trees(repo, _base(repo), now)


def _kept(result: dict[str, Any]) -> dict[str, str]:
    return {row["id"]: row["reason"] for row in result["kept"]}


def _record_candidate(repo: Path, request_id: str, tree_dir: Path) -> Path:
    directory = host_validation_stage.stage_dir(repo, request_id)
    directory.mkdir(parents=True)
    record = directory / host_validation_stage.TREE_FILE
    record.write_text(json.dumps({
        "request_id": request_id, "state": "ready", "path": str(tree_dir / "worktree"),
    }), encoding="utf-8")
    return record


def test_union_of_terminal_source_is_reclaimed_regardless_of_age(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _rid(1)
    union = _seed_tree(repo, _union(source), pin=False)
    _wire(monkeypatch, tmp_path, {source: _event("exited")})

    result = _sweep(repo, _fresh(union))

    assert result["ok"] is True, result
    assert not union.exists()
    assert [row["id"] for row in result["removed"]] == [union.name]
    assert result["removed"][0]["reason"] == "validation_tree_reclaimable"
    assert result["removed_count"] == 1
    assert result["bytes"] > 0 and result["bytes"] == result["removed"][0]["bytes"]
    assert result["kept"] == []


def test_orphan_base_trees_wait_only_the_grace(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_nbase = _seed_tree(repo, "nbase_" + "a" * 16, pin=False)
    old_hostbase = _seed_tree(repo, "hostbase_" + "b" * 32, pin=False)
    young = _seed_tree(repo, "hostbase_" + "c" * 32, pin=False)
    _wire(monkeypatch, tmp_path, {})
    grace = storage_retention._validation_tree_grace_seconds()
    now = 10.0**9
    monkeypatch.setattr(
        storage_retention, "_stranded_home_mtime",
        lambda request_dir, _home: now - 60 if request_dir == young else now - grace - 1,
    )

    result = _sweep(repo, now)

    assert result["ok"] is True, result
    assert sorted(row["id"] for row in result["removed"]) == sorted(
        [old_nbase.name, old_hostbase.name]
    )
    assert result["removed_count"] == 2
    assert not old_nbase.exists() and not old_hostbase.exists()
    assert _kept(result) == {young.name: "under_grace"}
    assert young.is_dir()


def test_live_review_and_recorded_candidate_trees_are_kept(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, ready, running, finished, reviewing = (_rid(n) for n in range(11, 16))
    live_union = _seed_tree(repo, _union(live), pin=False)
    ready_union = _seed_tree(repo, _union(ready), pin=False)
    running_union = _seed_tree(repo, _union(running), pin=False)
    # A union of a terminal source, but recorded as the review_ready request's
    # host candidate tree: kept by the record, whatever its own source says.
    candidate = _seed_tree(repo, _union(finished), pin=False)
    stage_union = _seed_tree(repo, _union(reviewing, "fedcba0987654321"), pin=False)
    _record_candidate(repo, ready, candidate)
    marker_dir = host_validation_stage.stage_dir(repo, reviewing)
    marker_dir.mkdir(parents=True)
    (marker_dir / host_validation_stage.RUNNING_FILE).write_text("{}", encoding="utf-8")
    _wire(
        monkeypatch, tmp_path,
        {
            live: _event("exited"),
            ready: _event("review_ready"),
            running: _event("running"),
            finished: _event("exited"),
            reviewing: _event("exited"),
        },
        protected={live: "live_worker"},
    )
    dirs = (live_union, ready_union, running_union, candidate, stage_union)

    result = _sweep(repo, _fresh(*dirs) + 10**9)

    assert result["ok"] is True, result
    assert result["removed"] == [] and result["removed_count"] == 0
    assert _kept(result) == {
        live_union.name: "live_combined_validation",
        ready_union.name: "source_review_ready",
        running_union.name: "source_not_terminal:running",
        candidate.name: "review_candidate_tree",
        stage_union.name: "host_stage_running",
    }
    assert all(request_dir.is_dir() for request_dir in dirs)


def test_unknown_or_unreadable_ownership_keeps_the_tree(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    known = _rid(21)
    unknown = _seed_tree(repo, _union(_rid(22)), pin=False)
    terminal = _seed_tree(repo, _union(known), pin=False)
    _wire(monkeypatch, tmp_path, {known: _event("exited")})
    now = _fresh(unknown, terminal)

    # The name binds no source the ledger or the card lineage knows.
    # (NF-2026-02955: a fresh one waits the ownerless idle grace, then is reclaimed.)
    assert _kept(_sweep(repo, now)) == {unknown.name: "under_grace"}
    assert unknown.is_dir() and not terminal.exists()

    # Unreadable card lineage keeps every tree.
    terminal = _seed_tree(repo, _union(known), pin=False)
    monkeypatch.setattr(
        storage_retention, "_protected_attempt_ids",
        lambda _root: ({}, False, {}, set(), set()),
    )
    assert _kept(_sweep(repo, now)) == {
        unknown.name: "protection_unverified", terminal.name: "protection_unverified",
    }

    # An unreadable host candidate record may name any tree: keep them all.
    ready = _rid(23)
    _wire(monkeypatch, tmp_path, {known: _event("exited"), ready: _event("review_ready")})
    record = _record_candidate(repo, ready, terminal)
    record.write_text("{not json", encoding="utf-8")
    assert _kept(_sweep(repo, now)) == {
        unknown.name: "review_candidate_unreadable",
        terminal.name: "review_candidate_unreadable",
    }
    assert unknown.is_dir() and terminal.is_dir()


def test_sweep_reports_reclaimed_trees_and_keeps_a_live_union_from_unattributed(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, done = _rid(31), _rid(32)
    live_union = _seed_tree(repo, _union(live), pin=False)
    done_union = _seed_tree(repo, _union(done), pin=False)
    _wire(
        monkeypatch, tmp_path,
        {live: _event("exited"), done: _event("exited")},
        protected={live: "live_worker"},
    )
    for name in ("_janitor_worktrees", "_janitor_logs", "_janitor_records",
                 "_janitor_task_store", "_janitor_base_pins", "_janitor_orphan_trees"):
        monkeypatch.setattr(storage_retention, name, lambda root: {"ok": True})
    for name in ("_prune_decided_rework_deltas", "_janitor_registrations",
                 "_janitor_scratch", "_janitor_review_quarantine", "_purge_retention_batches"):
        monkeypatch.setattr(storage_retention, name, lambda *_a: {"ok": True})
    for name in ("_clear_janitor_step_needfix", "_file_worktree_failure_needfix",
                 "_file_janitor_needfix"):
        monkeypatch.setattr(storage_retention, name, lambda *_a, **_k: None)

    # Aged past every janitor bound: the unattributed step would take an
    # ownerless tree this old, so only its skip keeps the live union.
    now = _fresh(live_union, done_union) + storage_retention.JANITOR_MIN_AGE_SECONDS * 400
    result = storage_retention._run_repository_cleanup(repo, base=_base(repo), now=now)

    # The pinned step list is unchanged: the receipt nests in ``orphan_trees``.
    assert "validation_trees" not in result
    assert result["orphan_trees"]["ok"] is True, result["orphan_trees"]
    receipt = result["orphan_trees"]["validation_trees"]
    assert receipt["ok"] is True, receipt
    assert [row["id"] for row in receipt["removed"]] == [done_union.name]
    assert receipt["removed_count"] == 1 and receipt["bytes"] > 0
    assert _kept(receipt) == {live_union.name: "live_combined_validation"}
    assert live_union.is_dir()
    assert not done_union.exists()
    assert live_union.name not in result["unattributed"]["worktrees"]["removed"]


def test_direct_call_without_a_root_walks_nothing(repo: Path) -> None:
    result = storage_retention._janitor_validation_trees(repo)

    assert result["refused"] == "managed_root_unscoped"
    assert result["removed"] == []


def test_grace_is_no_shorter_than_any_bounded_stage() -> None:
    grace = storage_retention._validation_tree_grace_seconds()

    assert grace >= storage_retention.JANITOR_MIN_AGE_SECONDS
    assert grace >= (
        host_validation_stage.DEFAULT_RESOURCE_WAIT_SECONDS
        + host_validation_stage.MAX_HOST_COMMANDS
        * host_validation_stage.DEFAULT_COMMAND_TIMEOUT_SECONDS
    )
    assert grace >= worker_workspace.WORKTREE_CREATE_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    ("tree_id", "owned"),
    [
        (_union(_rid(41)), True),
        ("union_" + "a" * 70 + "_1234567890abcdef", True),
        ("nbase_" + "0" * 16, True),
        ("hostbase_" + "0" * 32, True),
        ("nbase_" + "0" * 15, False),
        ("hostbase_" + "G" * 32, False),
        (_rid(42), False),
    ],
)
def test_only_validation_names_are_owned_by_the_step(tree_id: str, owned: bool) -> None:
    assert storage_retention._is_validation_tree_id(tree_id) is owned


def test_live_union_binds_the_full_source_id_or_the_legacy_prefix() -> None:
    live = "a" * 70 + "still-live"
    finished = "a" * 70 + "finished"
    protected = {live: "live_worker", finished: "rework_predecessor_retained"}
    is_live = storage_retention._is_live_combined_validation

    assert is_live(_union(live), protected)
    # Only a live_worker source holds its union; a shared 70-char prefix does not.
    assert not is_live(_union(finished), protected)
    # The legacy name carries only the first 70 characters (conservative match).
    assert is_live("union_" + "a" * 70 + "_1234567890abcdef", protected)
    assert not is_live("union_" + "b" * 70 + "_1234567890abcdef", protected)
    # Malformed names bind nothing.
    assert not is_live(_union(live, "XYZ"), protected)
    assert not is_live("union2_" + "0" * 31 + "_1234567890abcdef", protected)


def _age(monkeypatch: pytest.MonkeyPatch, idle_seconds: dict[Path, float], now: float) -> None:
    """Drive tree idleness only through the injected ``now`` (no utime)."""
    monkeypatch.setattr(
        storage_retention, "_stranded_home_mtime",
        lambda request_dir, _home: now - idle_seconds[request_dir],
    )


def test_union_without_a_ledger_source_waits_the_grace_then_is_reclaimed(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = _seed_tree(repo, _union(_rid(51)), pin=False)
    _wire(monkeypatch, tmp_path, {})
    grace = storage_retention._validation_tree_grace_seconds()
    now = 10.0**9

    _age(monkeypatch, {unknown: grace - 1}, now)
    assert _kept(_sweep(repo, now)) == {unknown.name: "under_grace"}
    assert unknown.is_dir()

    _age(monkeypatch, {unknown: grace + 1}, now)
    result = _sweep(repo, now)
    assert result["ok"] is True, result
    assert [row["id"] for row in result["removed"]] == [unknown.name]
    assert result["kept"] == []
    assert not unknown.exists()


def test_malformed_union_name_waits_the_grace_then_is_reclaimed(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    malformed = _seed_tree(repo, "union2_" + "0" * 31 + "_1234567890abcdef", pin=False)
    assert storage_retention._combined_validation_key(malformed.name) is None
    _wire(monkeypatch, tmp_path, {})
    grace = storage_retention._validation_tree_grace_seconds()
    now = 10.0**9

    _age(monkeypatch, {malformed: grace - 1}, now)
    assert _kept(_sweep(repo, now)) == {malformed.name: "under_grace"}
    assert malformed.is_dir()

    _age(monkeypatch, {malformed: grace + 1}, now)
    result = _sweep(repo, now)
    assert result["ok"] is True, result
    assert [row["id"] for row in result["removed"]] == [malformed.name]
    assert not malformed.exists()


def test_union_with_a_known_live_source_is_kept_however_idle(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    running, ready = _rid(61), _rid(62)
    running_union = _seed_tree(repo, _union(running), pin=False)
    ready_union = _seed_tree(repo, _union(ready), pin=False)
    _wire(monkeypatch, tmp_path, {running: _event("running"), ready: _event("review_ready")})
    grace = storage_retention._validation_tree_grace_seconds()
    now = 10.0**9
    _age(monkeypatch, {running_union: grace * 1000, ready_union: grace * 1000}, now)

    result = _sweep(repo, now)

    assert result["ok"] is True, result
    assert result["removed"] == []
    assert _kept(result) == {
        running_union.name: "source_not_terminal:running",
        ready_union.name: "source_review_ready",
    }
    assert running_union.is_dir() and ready_union.is_dir()


# NF-2026-02977: a source whose latest ledger row is the post-decision
# ``accepted`` row (appended after the launcher's terminal row) is final.


def _accepted_event(number: int = 1) -> dict[str, Any]:
    """The row every accept path appends (``"state": "accepted", "accepted": True``)."""
    return {**_event("accepted", number), "accepted": True}


def test_post_decision_states_leave_the_launcher_vocabulary_untouched() -> None:
    from aiworkhub import task_fsm

    assert process_launcher.TERMINAL_PROCESS_STATES is task_fsm.LAUNCHER_TERMINAL_SUBSTATUSES
    assert "accepted" not in process_launcher.TERMINAL_PROCESS_STATES
    assert storage_retention._POST_DECISION_FINAL_STATES == frozenset({"accepted"})
    assert not (
        storage_retention._POST_DECISION_FINAL_STATES & process_launcher.TERMINAL_PROCESS_STATES
    )


def test_union_of_an_accepted_source_is_released(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _rid(71)
    union = _seed_tree(repo, _union(source), pin=False)
    _wire(monkeypatch, tmp_path, {source: _accepted_event()})

    result = _sweep(repo, _fresh(union))

    assert result["ok"] is True, result
    assert [row["id"] for row in result["removed"]] == [union.name]
    assert result["removed"][0]["reason"] == "validation_tree_reclaimable"
    assert result["kept"] == []
    assert not union.exists()


def test_accepted_source_with_a_live_host_stage_still_keeps_its_union(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _rid(72)
    union = _seed_tree(repo, _union(source), pin=False)
    marker_dir = host_validation_stage.stage_dir(repo, source)
    marker_dir.mkdir(parents=True)
    (marker_dir / host_validation_stage.RUNNING_FILE).write_text("{}", encoding="utf-8")
    _wire(monkeypatch, tmp_path, {source: _accepted_event()})

    result = _sweep(repo, _fresh(union) + 10**9)

    assert result["ok"] is True, result
    assert result["removed"] == []
    assert _kept(result) == {union.name: "host_stage_running"}
    assert union.is_dir()


def test_accepted_source_with_a_running_reviewer_still_keeps_its_union() -> None:
    source = _rid(73)
    ctx = {
        "active": set(), "protected": {}, "latest": {source: _accepted_event()},
        "reviewers_running": lambda _task, _request: True,
    }

    reason = storage_retention._combined_tree_keep_reason(
        Path("unused-root"), [source], ctx, process_launcher.TERMINAL_PROCESS_STATES
    )

    assert reason == "reviewer_running"


@pytest.mark.parametrize("state", ["processing", "claimed", "dispatching", "unexpected"])
def test_union_of_a_processing_or_unknown_state_source_is_kept(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    source = _rid(74)
    union = _seed_tree(repo, _union(source), pin=False)
    _wire(monkeypatch, tmp_path, {source: _event(state)})

    result = _sweep(repo, _fresh(union) + 10**9)

    assert result["ok"] is True, result
    assert result["removed"] == []
    assert _kept(result) == {union.name: f"source_not_terminal:{state}"}
    assert union.is_dir()


def test_mixed_sources_keep_the_union_until_every_source_is_final() -> None:
    accepted, processing = _rid(75), _rid(76)
    ctx = {
        "active": set(), "protected": {},
        "latest": {accepted: _accepted_event(1), processing: _event("processing", 2)},
        "reviewers_running": lambda _task, _request: False,
    }
    keep = storage_retention._combined_tree_keep_reason

    assert keep(
        Path("unused-root"), [accepted, processing], ctx, process_launcher.TERMINAL_PROCESS_STATES
    ) == "source_not_terminal:processing"
