"""NF-2026-02998: an accept that overlaps a running worker's allowed_writes steers it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from aiworkhub import accept_overlap_steer, worker_steering

MANAGER = {"provider": "test", "session_id": "session-1"}
SHA = "abc1234def5678"
CARDS = {
    "task-a": {"allowed_writes": ["src/shared.py", "src/a_only.py"]},
    "task-b": {"allowed_writes": ["src/shared.py", "src/pkg", "src/b_only.py"]},
    "task-c": {"allowed_writes": ["docs/other.md"]},
}
ROWS = [
    {"task_id": "task-b", "request_id": "req-b", "state": "running"},
    {"task_id": "task-c", "request_id": "req-c", "state": "running"},
    {"task_id": "task-a", "request_id": "req-a", "state": "running"},
]


def _live_status(_request_id: str) -> dict[str, Any]:
    return {"ok": True, "state": "running", "process_alive": True}


def _run(authority: Path, promoted: list[str], **hooks: Any) -> dict[str, Any]:
    def steer(request_id: str, message: str) -> dict[str, Any]:
        return worker_steering.steer(
            authority, request_id, message, manager=MANAGER, status_fn=_live_status
        )

    return accept_overlap_steer.steer_overlapping_workers(
        authority,
        accepted_task_id="task-a",
        accept_request_id="req-a",
        promoted_paths=promoted,
        commit_sha=SHA,
        manager=MANAGER,
        running_rows=lambda: ROWS,
        load_card=lambda task_id: CARDS.get(task_id),
        **({"steer": steer} | hooks),
    )


def _rows(authority: Path, request_id: str) -> list[dict[str, Any]]:
    path = (
        authority / worker_steering.STEERING_RELATIVE_DIR / f"{request_id}.jsonl"
    )
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_overlapping_running_card_gets_one_message_and_others_none(tmp_path: Path) -> None:
    receipt = _run(tmp_path, ["src/shared.py", "src/pkg/mod.py", "src/a_only.py"])

    assert receipt["state"] == "notified"
    assert [item["task_id"] for item in receipt["notified"]] == ["task-b"]
    assert receipt["notified"][0]["shared_paths"] == ["src/pkg/mod.py", "src/shared.py"]
    rows = _rows(tmp_path, "req-b")
    assert len(rows) == 1
    assert "src/shared.py" in rows[0]["message"]
    assert "src/pkg/mod.py" in rows[0]["message"]
    assert SHA in rows[0]["message"]
    # NF-2026-03077: a sandboxed worker cannot read canonical, so the message
    # must not ask for it (a worker that obeyed reported a blocker instead).
    assert "accept merges" in rows[0]["message"]
    assert "re-read" not in rows[0]["message"]
    assert "src/a_only.py" not in rows[0]["message"]
    assert _rows(tmp_path, "req-c") == []  # no overlap: nothing
    assert _rows(tmp_path, "req-a") == []  # the accepted card is never told


def test_steer_failure_is_reported_and_never_raises(tmp_path: Path) -> None:
    def boom(request_id: str, message: str) -> dict[str, Any]:
        raise RuntimeError("store unavailable")

    receipt = _run(tmp_path, ["src/shared.py"], steer=boom)

    assert receipt["state"] == "failed"
    assert receipt["notified"] == []
    assert receipt["failed"][0]["request_id"] == "req-b"
    assert receipt["failed"][0]["error"] == "steer_failed:RuntimeError"


def test_refused_steer_is_reported_not_notified(tmp_path: Path) -> None:
    def dead(request_id: str, message: str) -> dict[str, Any]:
        return worker_steering.steer(
            tmp_path, request_id, message, manager=MANAGER,
            status_fn=lambda _rid: {"ok": True, "state": "finished", "process_alive": False},
        )

    receipt = _run(tmp_path, ["src/shared.py"], steer=dead)

    assert receipt["state"] == "failed"
    assert receipt["failed"][0]["error"] == worker_steering.REFUSAL_REQUEST_NOT_LIVE
    assert _rows(tmp_path, "req-b") == []


def test_no_promoted_paths_or_no_overlap_steers_nobody(tmp_path: Path) -> None:
    assert _run(tmp_path, [])["state"] == "none"
    assert _run(tmp_path, ["unrelated/file.py"])["state"] == "none"
    assert _rows(tmp_path, "req-b") == []


def test_steer_after_accept_reads_paths_and_sha_from_the_receipt(tmp_path: Path) -> None:
    accept_receipt = {"promoted_paths": ["src/shared.py"], "commit": {"sha": SHA}}

    def steer(request_id: str, message: str) -> dict[str, Any]:
        return worker_steering.steer(
            tmp_path, request_id, message, manager=MANAGER, status_fn=_live_status
        )

    reply = accept_overlap_steer.steer_after_accept(
        tmp_path,
        accept_receipt,
        task_id="task-a",
        request_id="req-a",
        manager=MANAGER,
        running_rows=lambda: ROWS,
        load_card=lambda task_id: CARDS.get(task_id),
        steer=steer,
    )

    assert reply["state"] == "notified"
    assert reply["commit_sha"] == SHA
    assert len(_rows(tmp_path, "req-b")) == 1


def test_unreadable_process_listing_is_reported_not_raised(tmp_path: Path) -> None:
    def broken() -> list[dict[str, Any]]:
        raise OSError("ledger unreadable")

    reply = accept_overlap_steer.steer_overlapping_workers(
        tmp_path,
        accepted_task_id="task-a",
        accept_request_id="req-a",
        promoted_paths=["src/shared.py"],
        commit_sha=SHA,
        manager=MANAGER,
        running_rows=broken,
    )

    assert reply["state"] == "failed"
    assert reply["error"] == "overlap_steer_failed:OSError:ledger unreadable"
