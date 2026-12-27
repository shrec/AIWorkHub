"""NF-2026-03278: the trees of finished requests are reclaimed by the orphan pass.

Cleanup at accept ran once and was refused while another card merely named the
request; a failed launch's tree and an older failed attempt of a card that has a
newer one were never reached at all (the workspace GC skips a row that is not
``workspace_retained`` or whose state is ``accepted``). The janitor's orphan
pass now plans: accepted trees (no age wait), terminal trees the GC skips, and
older failed attempts of an open card -- and keeps running requests, review
candidates, the newest attempt of an open card and every tree a live hold
names. The dry-run report lists exactly the trees the sweep removes.
Age is driven only through the injected ``now`` (utime is not used).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import storage_retention, workspace_cleanup_retry

try:  # the NF-2026-02725/02727 fixtures are imported, never copied
    from tests import test_storage_orphan_trees_nf02727 as nf02727
    from tests import test_storage_stranded_pins_nf02725 as nf02725
except ImportError:  # pragma: no cover - rootdir-relative test imports
    import test_storage_orphan_trees_nf02727 as nf02727  # type: ignore[no-redef]
    import test_storage_stranded_pins_nf02725 as nf02725  # type: ignore[no-redef]

repo = nf02725.repo
_base, _seed_tree, _aged, _rid = nf02725._base, nf02725._seed_tree, nf02725._aged, nf02725._rid
_write_metadata, _wire, _mtime = nf02725._write_metadata, nf02725._wire, nf02725._mtime
_cards, _sweep, _kept = nf02727._cards, nf02727._sweep, nf02727._kept

_BLOCKED = "blocked_terminal_candidate_retained"
_HOLD = "non_terminal_candidate:review:T-other"


def _row(
    tmp_path: Path, repo: Path, rid: str, task: str, *, record: bool = True, **event: Any
) -> dict[str, Any]:
    """A ledger row; ``record`` points its metadata path at an existing file."""
    meta = _write_metadata(tmp_path, repo, rid) if record else tmp_path / f"{rid}.gone.json"
    return {"task_id": task, "pid": 4242, "metadata_path": str(meta), **event}


def _hold(monkeypatch: pytest.MonkeyPatch, holds: dict[str, str]) -> None:
    """Make ``live_candidate_hold`` answer from ``holds`` (plan AND remover read it)."""
    monkeypatch.setattr(
        workspace_cleanup_retry, "live_candidate_hold",
        lambda _repo, request_id: holds.get(request_id, ""),
    )


def _audits(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(storage_retention, "_append_audit", lambda _root, row: rows.append(row))
    return rows


def test_accepted_tree_refused_once_is_reclaimed_once_the_hold_is_gone(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _rid(201)
    request_dir = _seed_tree(repo, rid)
    _wire(monkeypatch, tmp_path, {rid: _row(
        tmp_path, repo, rid, "T-201", state="accepted", workspace_retained=True,
    )})
    holds = {rid: _HOLD}
    _hold(monkeypatch, holds)
    audits = _audits(monkeypatch)
    now = _mtime(request_dir)  # young: an accepted tree waits for no age

    first = _sweep(repo, now)

    assert first["removed"] == [] and first["errors"] == []
    assert _kept(first)[rid].startswith("live_candidate_retained")
    assert (request_dir / "worktree").is_dir() and audits == []

    holds.clear()
    second = _sweep(repo, now)

    assert second["ok"] is True, second
    assert [row["id"] for row in second["removed"]] == [rid]
    assert not request_dir.exists()
    assert [row["action"] for row in audits] == ["orphan_trees_reclaimed"]
    assert audits[0]["removed"] == [rid]


def test_terminal_tree_without_retained_flag_or_metadata_path_is_reclaimed(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_flag, no_path = _rid(211), _rid(212)
    dirs = {rid: _seed_tree(repo, rid) for rid in (no_flag, no_path)}
    _wire(monkeypatch, tmp_path, {
        # The GC skips a row that is not workspace_retained, record or not.
        no_flag: _row(tmp_path, repo, no_flag, "T-211", state="finished"),
        no_path: {"state": "finished", "task_id": "T-212", "pid": 4242},
    })
    _hold(monkeypatch, {})
    audits = _audits(monkeypatch)

    result = _sweep(repo, _aged(*dirs.values()))

    assert result["ok"] is True, result
    assert sorted(row["id"] for row in result["removed"]) == sorted(dirs)
    assert all(not request_dir.exists() for request_dir in dirs.values())
    assert sorted(audits[0]["removed"]) == sorted(dirs)


def test_older_failed_attempts_go_and_the_newest_attempt_stays(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, middle, newest = _rid(221), _rid(222), _rid(223)
    dirs = {rid: _seed_tree(repo, rid) for rid in (old, middle, newest)}
    stamps = {old: "2026-12-01T00:00:00+00:00", middle: "2026-12-02T00:00:00+00:00",
              newest: "2026-12-03T00:00:00+00:00"}
    states = {old: "finalize_failed", middle: "finished", newest: "finalize_failed"}
    _wire(monkeypatch, tmp_path, {
        rid: _row(tmp_path, repo, rid, "T-open", record=False,
                  state=states[rid], timestamp=stamps[rid])
        for rid in dirs
    })
    # The card is blocked on its newest attempt (task_recover_blocked_rework's tree).
    _cards(monkeypatch, protected={newest: _BLOCKED}, unfinished={"T-open"})
    _hold(monkeypatch, {})

    result = _sweep(repo, _aged(*dirs.values()))

    assert sorted(row["id"] for row in result["removed"]) == sorted([old, middle])
    assert not dirs[old].exists() and not dirs[middle].exists()
    assert (dirs[newest] / "worktree").is_dir() and newest in _kept(result)


def test_latest_attempt_of_an_unprotected_open_card_is_kept(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, newest, ready = _rid(231), _rid(232), _rid(233)
    dirs = {rid: _seed_tree(repo, rid) for rid in (old, newest, ready)}
    _wire(monkeypatch, tmp_path, {
        old: _row(tmp_path, repo, old, "T-open", state="finished",
                  workspace_retained=True, timestamp="2026-12-01T00:00:00+00:00"),
        newest: _row(tmp_path, repo, newest, "T-open", state="finished",
                     workspace_retained=True, timestamp="2026-12-02T00:00:00+00:00"),
        # A reviewer row of the card is newer still and must not order worker attempts.
        ready: _row(tmp_path, repo, ready, "T-open", state="finished",
                    workspace_retained=True, timestamp="2026-12-09T00:00:00+00:00",
                    quality_review_attempt={"lens": "x"}),
    })
    _cards(monkeypatch, unfinished={"T-open"})
    _hold(monkeypatch, {})

    result = _sweep(repo, _aged(*dirs.values()))

    assert [row["id"] for row in result["removed"]] == [old]
    assert _kept(result) == {}  # the newest attempt and the reviewer row stay the GC's
    assert (dirs[newest] / "worktree").is_dir() and (dirs[ready] / "worktree").is_dir()


def test_attempts_without_a_provable_order_are_all_kept(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _rid(241), _rid(242)
    dirs = {rid: _seed_tree(repo, rid) for rid in (first, second)}
    _wire(monkeypatch, tmp_path, {
        first: _row(tmp_path, repo, first, "T-open", state="finished",
                    workspace_retained=True, timestamp="2026-12-01T00:00:00+00:00"),
        second: _row(tmp_path, repo, second, "T-open", state="finished",
                     workspace_retained=True),  # no timestamp
    })
    _cards(monkeypatch, unfinished={"T-open"})
    _hold(monkeypatch, {})

    result = _sweep(repo, _aged(*dirs.values()))

    assert result["removed"] == []
    assert all((request_dir / "worktree").is_dir() for request_dir in dirs.values())


def _mixed(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, Path], set[str], float]:
    """One fixture of every rule; returns (dirs, ids a sweep must remove, now)."""
    ids = {name: _rid(250 + n) for n, name in enumerate(
        ("accepted", "unretained", "old", "newest", "live", "ready", "held", "retained"))}
    dirs = {rid: _seed_tree(repo, rid) for rid in ids.values()}
    stamp = "2026-12-0{}T00:00:00+00:00".format
    latest = {
        ids["accepted"]: _row(tmp_path, repo, ids["accepted"], "T-a", state="accepted",
                              workspace_retained=True),
        ids["unretained"]: _row(tmp_path, repo, ids["unretained"], "T-u", state="finished"),
        ids["old"]: _row(tmp_path, repo, ids["old"], "T-open", state="finished",
                         workspace_retained=True, timestamp=stamp(1)),
        ids["newest"]: _row(tmp_path, repo, ids["newest"], "T-open", state="finished",
                            workspace_retained=True, timestamp=stamp(2)),
        ids["live"]: _row(tmp_path, repo, ids["live"], "T-l", record=False, state="running"),
        ids["ready"]: _row(tmp_path, repo, ids["ready"], "T-r", state="review_ready"),
        ids["held"]: _row(tmp_path, repo, ids["held"], "T-h", state="accepted",
                          workspace_retained=True),
        # Retained terminal row with its record: the workspace GC's, not ours.
        ids["retained"]: _row(tmp_path, repo, ids["retained"], "T-g", state="finished",
                              workspace_retained=True),
    }
    _wire(monkeypatch, tmp_path, latest, active={ids["live"]})
    _cards(monkeypatch, unfinished={"T-open"})
    _hold(monkeypatch, {ids["held"]: _HOLD})
    expected = {ids[name] for name in ("accepted", "unretained", "old")}
    return dirs, expected, _aged(*dirs.values())


def test_running_review_candidate_and_held_trees_are_never_planned(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dirs, expected, now = _mixed(repo, tmp_path, monkeypatch)

    result = _sweep(repo, now)

    assert {row["id"] for row in result["removed"]} == expected
    for rid, request_dir in dirs.items():
        assert request_dir.exists() is (rid not in expected), rid
    kept = _kept(result)
    assert kept[_rid(254)] == "process_alive"
    assert kept[_rid(255)] == "review_ready"
    assert kept[_rid(256)].startswith("live_candidate_retained")
    # The newest attempt and the retained terminal tree are the GC's, not judged here.
    assert _rid(253) not in kept and _rid(257) not in kept


def test_dry_run_lists_exactly_the_trees_the_sweep_removes(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dirs, expected, now = _mixed(repo, tmp_path, monkeypatch)

    report = storage_retention.orphan_tree_report(repo, base=_base(repo), now=now)
    listed = {row["id"] for row in report["trees"] if row["reclaimable"]}
    result = _sweep(repo, now)

    assert listed == expected
    assert {row["id"] for row in result["removed"]} == listed
    assert report["reclaimable_count"] == len(listed)
