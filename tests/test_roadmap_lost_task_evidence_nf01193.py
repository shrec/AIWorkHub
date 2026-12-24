from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from aiworkhub import core, roadmap_store, task_store

_STAMP = "2025-01-01T00:00:00+00:00"


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True,
        text=True,
        check=False,
        cwd=repo,
    )
    assert done.returncode == 0, f"git {args!r} failed: {done.stderr.strip()}"
    return done.stdout.strip()


def _repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    _git(repo, "init", "-q")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    return repo, _git(repo, "rev-parse", "HEAD")


def _task(repo: Path, task_id: str, status: str) -> None:
    finished = status == "finished"
    connection = sqlite3.connect(task_store.canonical_db_path(repo))
    try:
        connection.execute(
            "INSERT INTO tasks(task_id,runner,topic,status,worker_status,card_json,"
            "created_at,updated_at,completed_at,origin_thread_id,archived_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_id, "runner", "topic", status, "done" if finished else "",
                json.dumps({"task_id": task_id}), _STAMP, _STAMP,
                _STAMP if finished else "", "thread", "",
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _item(repo: Path, *task_ids: str) -> dict:
    item = roadmap_store.add_item(
        repo,
        title="Outcome",
        outcome="Deliver Outcome",
        acceptance=["Outcome is verified"],
        evidence_refs=["docs/PRODUCT_ROADMAP.md"],
    )
    for task_id in task_ids:
        item = roadmap_store.link_task(repo, item["id"], task_id)
    return item


def _row(item_id: str) -> dict:
    return next(r for r in core.roadmap_snapshot()["items"] if r["id"] == item_id)


def _approve(item_id: str) -> None:
    for status in ("approved", "in_progress"):
        core.roadmap_transition(item_id, status, reason="start")


def test_lost_link_with_verified_commit_completes_and_shows_purged_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _repo(tmp_path, monkeypatch)
    item = _item(repo, "lost-1")
    _approve(item["id"])

    done = core.roadmap_transition(
        item["id"], "completed", reason="verified", lost_task_commits={"lost-1": head}
    )

    assert done["status"] == "completed"
    assert {"task_id": "lost-1", "status": "purged:finished", "outcome": "finished"} in _row(item["id"])["tasks"]
    assert roadmap_store.retired_task_statuses(repo, ["lost-1"]) == {"lost-1": "finished"}


def test_completion_without_lost_task_commits_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = _repo(tmp_path, monkeypatch)
    item = _item(repo, "lost-1")
    _approve(item["id"])

    with pytest.raises(roadmap_store.RoadmapConflictError) as raised:
        core.roadmap_transition(item["id"], "completed", reason="verified")

    assert "roadmap completion blocked by task authority" in str(raised.value)


def test_live_unfinished_card_is_never_overridden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _repo(tmp_path, monkeypatch)
    _task(repo, "live-1", "pending")
    item = _item(repo, "live-1")
    _approve(item["id"])

    with pytest.raises(roadmap_store.RoadmapConflictError, match="live-1"):
        core.roadmap_transition(
            item["id"], "completed", reason="v", lost_task_commits={"live-1": head}
        )

    assert roadmap_store.retired_task_statuses(repo, ["live-1"]) == {}


def test_unlinked_id_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, head = _repo(tmp_path, monkeypatch)
    item = _item(repo, "lost-1")
    _approve(item["id"])

    with pytest.raises(roadmap_store.RoadmapConflictError, match="other-9"):
        core.roadmap_transition(
            item["id"], "completed", reason="v",
            lost_task_commits={"lost-1": head, "other-9": head},
        )

    assert roadmap_store.retired_task_statuses(repo, ["lost-1", "other-9"]) == {}


def test_unverifiable_commit_is_refused_and_nothing_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _repo(tmp_path, monkeypatch)
    item = _item(repo, "lost-1", "lost-2")
    _approve(item["id"])

    with pytest.raises(roadmap_store.RoadmapConflictError, match="lost-2"):
        core.roadmap_transition(
            item["id"], "completed", reason="v",
            lost_task_commits={"lost-1": head, "lost-2": "deadbeef"},
        )

    assert roadmap_store.retired_task_statuses(repo, ["lost-1", "lost-2"]) == {}
    assert roadmap_store.get_item(repo, item["id"])["status"] == "in_progress"


def test_lost_task_commits_with_another_target_status_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _repo(tmp_path, monkeypatch)
    item = _item(repo, "lost-1")

    with pytest.raises(roadmap_store.RoadmapValidationError):
        core.roadmap_transition(
            item["id"], "approved", reason="v", lost_task_commits={"lost-1": head}
        )

    assert roadmap_store.retired_task_statuses(repo, ["lost-1"]) == {}
    assert roadmap_store.get_item(repo, item["id"])["status"] != "approved"


def test_recording_is_idempotent_and_validates_the_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _repo(tmp_path, monkeypatch)
    item = _item(repo, "lost-1")

    def args(commits: object) -> tuple:
        return (repo, item["id"], ["lost-1"], {}, commits, lambda c: head)

    assert roadmap_store.record_lost_task_evidence(*args({"lost-1": head})) == ["lost-1"]
    assert roadmap_store.record_lost_task_evidence(*args({"lost-1": head})) == []
    for bad in (["lost-1"], {"": head}, {"lost-1": ""}, {"lost-1": 5}):
        with pytest.raises(roadmap_store.RoadmapValidationError):
            roadmap_store.record_lost_task_evidence(*args(bad))
