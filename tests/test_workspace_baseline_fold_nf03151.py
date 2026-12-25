"""NF-2026-03151: cards and task events carry digests for big baseline maps.

``workspace_baseline``, ``parent_baseline`` and ``parent_baseline_blob`` (and
``request_identity.parent_baseline``) above 64 entries are stored as
``{summarized, entry_count, sha256}``; the full maps stay in
``<process_dir>/<request_id>.request.json`` and are resolved from there.
"""

from __future__ import annotations

import copy
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import core, task_store, terminal_log_retention, worker_workspace
from aiworkhub import task_store_compaction as compaction
from aiworkhub import tree_baseline_projection as projection
from aiworkhub.worker_workspace import WorkerWorkspace

REQUEST_ID = "ab" * 16
PREDECESSOR_ID = "cd" * 16
TASK_ID = "NF-2026-03151-T"
NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)
OLD = "2026-10-01T00:00:00+00:00"
MAP_KEYS = ("workspace_baseline", "parent_baseline", "parent_baseline_blob")


def _map(count: int, tag: str = "f") -> dict[str, str]:
    return {f"src/pkg/{tag}{i}.py": f"file:644:{i:064x}" for i in range(count)}


def _metadata(root: Path, size: int) -> dict[str, Any]:
    return {
        "request_id": REQUEST_ID,
        "repo": str(root / "repo"),
        "path": str(root / "worktree"),
        "home": str(root / "home"),
        "allowed_writes": ["src/pkg/f0.py"],
        "parent_baseline": _map(size, "p"),
        "workspace_baseline": _map(size, "w"),
        "tree_baseline": _map(70, "t"),
        "provisioning_timings_ms": {"total": 1.0},
        "inherited_rework_paths": [],
        "base_oid": "c" * 40,
        "parent_baseline_blob": _map(size, "b"),
        "inherited_rebased_hashes": {},
        "dirty_at_seed": [],
    }


@pytest.fixture
def process_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "processes"
    directory.mkdir()
    monkeypatch.setenv(projection.PROCESS_DIR_ENV, str(directory))
    return directory


def _write_request(process_dir: Path, workspace: dict[str, Any]) -> Path:
    path = process_dir / f"{REQUEST_ID}.request.json"
    path.write_text(
        json.dumps({"request_id": REQUEST_ID, "task_id": TASK_ID, "workspace": workspace}),
        encoding="utf-8",
    )
    return path


# --------------------------------------------------------------------- FOLD


@pytest.mark.parametrize("key", MAP_KEYS)
def test_65_entries_fold_and_64_stay_byte_exact(tmp_path: Path, key: str) -> None:
    exact = _metadata(tmp_path, 64)
    big = _metadata(tmp_path, 64)
    big[key] = _map(65, "z")
    before = copy.deepcopy(big)

    assert projection.project_workspace_metadata(exact)[key] == exact[key]
    folded = projection.project_workspace_metadata(big)

    assert big == before  # the as_metadata() output is never mutated
    assert folded[key] == {
        "summarized": True,
        "entry_count": 65,
        "sha256": projection.baseline_map_digest(before[key]),
    }
    assert projection.is_stand_in(folded[key])
    for other in MAP_KEYS:
        if other != key:
            assert folded[other] == before[other]  # only the oversized map folds
    assert projection.is_stand_in(folded["tree_baseline"])  # tree folds at any size
    assert projection.project_workspace_metadata(folded) == folded  # idempotent


def test_fold_baseline_map_is_the_one_helper(tmp_path: Path) -> None:
    small, big = _map(64), _map(65)
    assert projection.fold_baseline_map(small) is small
    stand_in = projection.fold_baseline_map(big)
    assert stand_in == projection.baseline_stand_in(big)
    assert projection.fold_baseline_map(stand_in) is stand_in
    # request_identity.parent_baseline and workspace.parent_baseline stay equal.
    block = projection.project_workspace_metadata({"parent_baseline": big})
    assert projection.fold_baseline_map(dict(big)) == block["parent_baseline"]
    assert projection.fold_baseline_map(None) is None


def test_card_paths_fold_failure_review_predecessor_and_identity(tmp_path: Path) -> None:
    full = _metadata(tmp_path, 65)
    identity = {"request_id": REQUEST_ID, "parent_baseline": dict(full["parent_baseline"])}
    card: dict[str, Any] = {
        "task_id": TASK_ID,
        "terminal_review": {"evidence": {"workspace": full, "request_identity": identity}},
        "terminal_failure": {"evidence": {"workspace": full, "request_identity": identity}},
        "rework_predecessor": {"request_id": PREDECESSOR_ID, "workspace": full},
    }
    before = copy.deepcopy(card)

    assert projection.fold_tree_baselines(card, projection.CARD_WORKSPACE_PATHS) is True

    assert full == before["terminal_review"]["evidence"]["workspace"]  # copy-on-write
    stand_in = projection.baseline_stand_in(full["parent_baseline"])
    for block in (
        card["terminal_review"]["evidence"],
        card["terminal_failure"]["evidence"],
    ):
        assert block["request_identity"]["parent_baseline"] == stand_in
        assert block["workspace"]["parent_baseline"] == stand_in
        assert block["request_identity"]["request_id"] == REQUEST_ID
        for key in MAP_KEYS:
            assert projection.is_stand_in(block["workspace"][key])
    assert projection.is_stand_in(card["rework_predecessor"]["workspace"]["workspace_baseline"])
    assert card["rework_predecessor"]["request_id"] == PREDECESSOR_ID
    assert projection.fold_tree_baselines(card, projection.CARD_WORKSPACE_PATHS) is False


def test_event_payloads_fold_without_mutating_the_caller(tmp_path: Path) -> None:
    full = _metadata(tmp_path, 65)
    identity = {"request_id": REQUEST_ID, "parent_baseline": dict(full["parent_baseline"])}
    terminal = {
        "request_id": REQUEST_ID,
        "evidence": {"workspace": full, "request_identity": identity},
    }
    before = copy.deepcopy(terminal)

    bounded = compaction.bound_event_payload("terminal_review", terminal)
    accepted = compaction.bound_event_payload("accept_review", {"workspace": full})

    assert terminal == before
    for block in (bounded["evidence"]["workspace"], accepted["workspace"]):
        for key in MAP_KEYS:
            assert projection.is_stand_in(block[key])
    assert bounded["evidence"]["request_identity"]["parent_baseline"] == (
        bounded["evidence"]["workspace"]["parent_baseline"]
    )


# ------------------------------------------------------------------ RESOLVE


def test_from_metadata_round_trips_a_folded_block_opening_the_file_once(
    tmp_path: Path, process_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher_written = WorkerWorkspace.from_metadata(_metadata(tmp_path, 65)).as_metadata()
    _write_request(process_dir, launcher_written)
    folded = projection.project_workspace_metadata(launcher_written)
    assert all(projection.is_stand_in(folded[key]) for key in MAP_KEYS)

    opened: list[Path | None] = []
    real = projection._on_disk_workspace
    monkeypatch.setattr(
        projection,
        "_on_disk_workspace",
        lambda workspace, metadata_path: opened.append(metadata_path) or real(workspace, metadata_path),
    )
    decoded = WorkerWorkspace.from_metadata(folded)

    assert decoded.as_metadata() == launcher_written
    assert len(opened) == 1  # one open for the tree and all three maps
    # An inline (legacy or on-disk) block never touches the file.
    opened.clear()
    assert WorkerWorkspace.from_metadata(launcher_written).as_metadata() == launcher_written
    assert opened == []


def _unresolvable(tmp_path: Path, process_dir: Path) -> dict[str, Any]:
    full = WorkerWorkspace.from_metadata(_metadata(tmp_path, 65)).as_metadata()
    _write_request(process_dir, full)
    return projection.project_workspace_metadata(full)


def test_missing_request_file_raises_for_the_first_unresolved_key(
    tmp_path: Path, process_dir: Path
) -> None:
    folded = _unresolvable(tmp_path, process_dir)
    (process_dir / f"{REQUEST_ID}.request.json").unlink()
    with pytest.raises(ValueError, match=r"^workspace_baseline_unresolved:workspace_baseline$"):
        WorkerWorkspace.from_metadata(folded)
    only_blob = dict(_metadata(tmp_path, 3), parent_baseline_blob=_map(65, "b"))
    only_blob = projection.project_workspace_metadata(only_blob)
    with pytest.raises(ValueError, match=r"^workspace_baseline_unresolved:parent_baseline_blob$"):
        WorkerWorkspace.from_metadata(only_blob)


@pytest.mark.parametrize("key", MAP_KEYS)
def test_one_changed_entry_in_the_request_file_is_unresolved(
    tmp_path: Path, process_dir: Path, key: str
) -> None:
    folded = _unresolvable(tmp_path, process_dir)
    path = process_dir / f"{REQUEST_ID}.request.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    first = sorted(payload["workspace"][key])[0]
    payload["workspace"][key][first] = "file:644:" + "9" * 64
    path.write_text(json.dumps(payload), encoding="utf-8")
    # Earlier keys are intact, so the changed one is the one named.
    with pytest.raises(ValueError, match=f"^workspace_baseline_unresolved:{key}$"):
        WorkerWorkspace.from_metadata(folded)
    assert projection.resolved_baseline_map(folded, key) is None


def test_unresolvable_tree_alone_stays_no_manifest(tmp_path: Path, process_dir: Path) -> None:
    folded = projection.project_workspace_metadata(_metadata(tmp_path, 3))
    assert projection.is_stand_in(folded["tree_baseline"])
    assert WorkerWorkspace.from_metadata(folded).tree_baseline is None  # file missing
    assert folded["workspace_baseline"] == _metadata(tmp_path, 3)["workspace_baseline"]


def test_resolved_baseline_map_returns_the_on_disk_map(tmp_path: Path, process_dir: Path) -> None:
    folded = _unresolvable(tmp_path, process_dir)
    resolved = projection.resolved_baseline_map(folded, "parent_baseline")
    assert resolved == _metadata(tmp_path, 65)["parent_baseline"]
    assert projection.resolved_baseline_map({"parent_baseline": {"a": "b"}}, "parent_baseline") == {
        "a": "b"
    }


# --------------------------------------------------------- ZERO-DIFF PROOF


@pytest.fixture
def retained(tmp_path: Path, process_dir: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    authority = tmp_path / "authority"
    authority.mkdir()
    runtime = tmp_path / "runtime"
    root = runtime / "worktrees" / REQUEST_ID / "worktree"
    (root / "src").mkdir(parents=True)
    names = [f"src/f{i}.py" for i in range(65)]
    for name in names:
        (root / name).write_text(f"x = {name!r}\n", encoding="utf-8")
    monkeypatch.setattr(core, "_verify_coordinator_capability", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr(worker_workspace, "configured_runtime_root", lambda *_a, **_k: runtime)
    full = {
        "request_id": REQUEST_ID,
        "task_id": TASK_ID,
        "path": str(root),
        "allowed_writes": ["src/f0.py"],
        "workspace_baseline": {n: worker_workspace._hash_path(root / n) for n in names},
        "parent_baseline": {n: None for n in names},
        "tree_baseline": core._bounded_worktree_manifest(root.resolve()),
    }
    return {
        "authority": authority,
        "root": root,
        "full": full,
        "card": projection.project_workspace_metadata(full),
        "process_dir": process_dir,
    }


def _verify(env: dict[str, Any], workspace: dict[str, Any]) -> str:
    return core._verify_retained_zero_diff(
        request_id=REQUEST_ID,
        task_id=TASK_ID,
        authority_repo=env["authority"],
        retained=env["root"],
        workspace=workspace,
        card_claim_epoch=1,
        claim_epoch=1,
    )


def test_zero_diff_gives_the_same_result_for_a_folded_and_an_inline_card(
    retained: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    card = retained["card"]
    assert projection.is_stand_in(card["workspace_baseline"])
    assert projection.is_stand_in(card["parent_baseline"])
    # Unresolvable: never an empty map, never the stand-in keys as paths.
    assert _verify(retained, card) == core._ZERO_DIFF_UNSEALED_BASELINE
    _write_request(retained["process_dir"], retained["full"])
    assert _verify(retained, card) == _verify(retained, retained["full"]) == core._ZERO_DIFF_PROVEN
    # The size cap applies to the resolved map.
    monkeypatch.setattr(core, "_MAX_ZERO_DIFF_BASELINE_ENTRIES", 64)
    assert _verify(retained, card) == _verify(retained, retained["full"])
    assert _verify(retained, card) == core._ZERO_DIFF_BUDGET_EXCEEDED


def test_summary_render_does_not_fold_a_stand_in_again(tmp_path: Path) -> None:
    folded = projection.project_workspace_metadata(_metadata(tmp_path, 65))
    rendered = core.summarize_card_baselines({"workspace": folded})
    assert rendered["workspace"] == folded
    blob = core.summarize_card_baselines({"workspace": _metadata(tmp_path, 65)})["workspace"]
    assert blob["parent_baseline_blob"] == folded["parent_baseline_blob"]


# --------------------------------------------------------------- COMPACTION


def _finished_card(full: dict[str, Any]) -> dict[str, Any]:
    identity = {
        "request_id": REQUEST_ID,
        "task_id": TASK_ID,
        "parent_baseline": dict(full["parent_baseline"]),
    }
    return {
        "task_id": TASK_ID,
        "status": "finished",
        "accepted_at": OLD,
        "accepted_request_id": REQUEST_ID,
        "allowed_writes": ["src/pkg/f0.py"],
        "validation": ["python -m pytest -q tests/test_a.py"],
        "terminal_review": {
            "outcome": "review_ready",
            "evidence": {
                "request_identity": copy.deepcopy(identity),
                "claim_state": "review",
                "workspace": copy.deepcopy(full),
            },
        },
        "terminal_failure": {
            "evidence": {
                "request_identity": copy.deepcopy(identity),
                "workspace": copy.deepcopy(full),
            },
        },
        "rework_predecessor": {"request_id": PREDECESSOR_ID, "workspace": copy.deepcopy(full)},
    }


def test_compaction_folds_an_existing_finished_card_and_a_second_run_changes_nothing(
    tmp_path: Path, process_dir: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    full = _metadata(tmp_path, 65)
    card = _finished_card(full)
    terminal_payload = {
        "request_id": REQUEST_ID,
        "evidence": {
            "request_identity": {"request_id": REQUEST_ID, "parent_baseline": dict(full["parent_baseline"])},
            "workspace": copy.deepcopy(full),
        },
    }
    conn = sqlite3.connect(task_store.canonical_db_path(repo))
    try:
        conn.execute(
            "INSERT INTO tasks(task_id,runner,topic,status,worker_status,card_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (TASK_ID, "runner", "topic", "finished", "done", json.dumps(card, sort_keys=True), OLD, OLD),
        )
        conn.execute(
            "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) VALUES(?,?,?,?,?)",
            (TASK_ID, "terminal_review", "manager", json.dumps(terminal_payload, sort_keys=True), OLD),
        )
        conn.commit()
    finally:
        conn.close()

    report = compaction.compact_finished_cards(repo, dry_run=False, now=NOW)
    assert report["cards_compacted"] == 1 and report["events_compacted"] == 1

    conn = sqlite3.connect(task_store.canonical_db_path(repo))
    try:
        stored = json.loads(conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (TASK_ID,)).fetchone()[0])
        event = json.loads(
            conn.execute("SELECT payload_json FROM task_events WHERE task_id=?", (TASK_ID,)).fetchone()[0]
        )
    finally:
        conn.close()
    stand_in = projection.baseline_stand_in(full["parent_baseline"])
    for name in ("terminal_review", "terminal_failure"):
        evidence = stored[name]["evidence"]
        assert evidence["request_identity"]["parent_baseline"] == stand_in
        assert evidence["workspace"]["parent_baseline"] == stand_in
        assert all(projection.is_stand_in(evidence["workspace"][key]) for key in MAP_KEYS)
    assert all(projection.is_stand_in(stored["rework_predecessor"]["workspace"][key]) for key in MAP_KEYS)
    assert event["evidence"]["request_identity"]["parent_baseline"] == stand_in
    assert event["evidence"]["workspace"]["workspace_baseline"] == projection.baseline_stand_in(
        full["workspace_baseline"]
    )

    again = compaction.compact_finished_cards(repo, dry_run=False, now=NOW)
    assert again["cards_compacted"] == 0 and again["events_compacted"] == 0


# ---------------------------------------------------------------- RETENTION


@pytest.fixture(autouse=True)
def _freeze_retention_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        terminal_log_retention, "now_utc", lambda: datetime(2035, 1, 1, tzinfo=timezone.utc)
    )


def _insert_task(repo: Path, task_id: str, status: str, worker_status: str, card: dict[str, Any]) -> None:
    conn = sqlite3.connect(task_store.canonical_db_path(repo))
    try:
        conn.execute(
            "INSERT INTO tasks(task_id,runner,topic,status,worker_status,card_json,created_at,updated_at,origin_thread_id) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (task_id, "runner", "topic", status, worker_status, json.dumps(card), OLD, OLD, "thread"),
        )
        conn.commit()
    finally:
        conn.close()


def _run(repo: Path, request_id: str, task_id: str) -> None:
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    process_root.mkdir(parents=True, exist_ok=True)
    for suffix in terminal_log_retention._OWNED_SUFFIXES:
        (process_root / f"{request_id}{suffix}").write_text(f"{request_id}\n", encoding="utf-8")
    ledger = repo / terminal_log_retention.PROCESS_LOG_RELATIVE_PATH
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "request_id": request_id,
                    "task_id": task_id,
                    "runner": "runner",
                    "topic": "topic",
                    "adapter_id": "codex_cli",
                    "state": "exited",
                    "finished_at": "2026-01-01T00:00:00+00:00",
                }
            )
            + "\n"
        )
    ok, reason = task_store.append_usage_capture_event(
        repo,
        task_id,
        "runner",
        {
            "source": "task_mcp_launcher",
            "note": f"task_mcp_request:{request_id}",
            "usage_observed": False,
            "telemetry_reason": "provider_usage_report_not_observed",
        },
    )
    assert ok, reason


def test_superseded_predecessor_request_files_are_protected_until_the_successor_is_decided(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    _insert_task(repo, "TASK_OLD", "superseded", "superseded", {})
    _insert_task(
        repo,
        "TASK_REWORK",
        "pending",
        "",
        {"rework_predecessor": {"request_id": PREDECESSOR_ID, "workspace": {}}},
    )
    _run(repo, PREDECESSOR_ID, "TASK_OLD")

    preview = terminal_log_retention.preview(repo)
    assert preview["candidate_count"] == 0
    assert [(row["request_id"], row["reason"]) for row in preview["protected"]] == [
        (PREDECESSOR_ID, "rework_predecessor_of_undecided_task")
    ]

    conn = sqlite3.connect(task_store.canonical_db_path(repo))
    try:
        conn.execute("UPDATE tasks SET status='finished', worker_status='done' WHERE task_id='TASK_REWORK'")
        conn.commit()
    finally:
        conn.close()
    decided = terminal_log_retention.preview(repo)
    assert [row["request_id"] for row in decided["candidates"]] == [PREDECESSOR_ID]
    assert decided["protected_count"] == 0
