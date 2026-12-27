"""NF-2026-03279: a ``disk_space_low`` refusal acts, is visible and is diagnosable.

Before this change the refusal changed nothing: no cleanup ran, the refusal text
named no remedy and the doctor had no storage row, so a hosted project's
workers stood for 15 hours.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import (
    doctor,
    launch_admission,
    launch_preflight,
    storage_observability,
    storage_retention,
)

GIB = 1024**3


class Rejected(RuntimeError):
    pass


def _usage(total: int, free: int) -> Any:
    return lambda _path: SimpleNamespace(total=total, used=total - free, free=free)


@pytest.fixture
def real_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The real refusal and the real cleanup starter on a nearly full volume."""
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "wt"))
    monkeypatch.setattr(
        launch_preflight, "disk_space_refusal", launch_preflight.disk_space_refusal.__wrapped__
    )
    monkeypatch.setattr(
        launch_preflight,
        "_start_disk_space_cleanup",
        launch_preflight._start_disk_space_cleanup.__wrapped__,
    )
    monkeypatch.setattr(launch_preflight.shutil, "disk_usage", _usage(40 * GIB, 1 * GIB))
    return tmp_path


def _wait_idle(repo: Path) -> None:
    deadline = time.monotonic() + 10
    while storage_retention.repository_cleanup_status(repo)["running"]:
        assert time.monotonic() < deadline, "cleanup never finished"
        time.sleep(0.01)


def _refusal_text(repo: Path) -> str:
    with pytest.raises(Rejected) as caught:
        launch_preflight.refuse_unwinnable_launch(repo, {}, Rejected)
    return str(caught.value)


def test_refusal_starts_cleanup_exactly_once_while_one_is_running(
    real_refusal: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Path] = []
    release = threading.Event()

    def fake_cleanup(root: Path, **_kwargs: Any) -> dict[str, Any]:
        calls.append(root)
        release.wait(10)
        return {"ok": True, "next_deadline": None}

    monkeypatch.setattr(storage_retention, "run_repository_cleanup", fake_cleanup)
    repo = real_refusal
    try:
        first = _refusal_text(repo)
        second = _refusal_text(repo)
        third = _refusal_text(repo)
        assert first.endswith(",cleanup=started")
        assert second.endswith(",cleanup=already_running")
        assert third.endswith(",cleanup=already_running")
        release.set()
        _wait_idle(repo)
        assert len(calls) == 1
    finally:
        release.set()
        _wait_idle(repo)
        with storage_retention._AUTO_HYGIENE_GUARD:
            storage_retention._AUTO_HYGIENE_LAST.pop(str(repo.resolve()), None)


def test_refusal_names_free_bytes_floor_and_cleanup(
    real_refusal: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        storage_retention, "run_repository_cleanup", lambda *_a, **_k: {"ok": True}
    )
    repo = real_refusal
    try:
        text = _refusal_text(repo)
        floor = launch_preflight.disk_space_floor_bytes(40 * GIB)
        assert text.startswith(f"disk_space_low:free_bytes={1 * GIB},floor_bytes={floor},cleanup=")
        assert "cleanup=started" in text or "cleanup=already_running" in text
    finally:
        _wait_idle(repo)
        with storage_retention._AUTO_HYGIENE_GUARD:
            storage_retention._AUTO_HYGIENE_LAST.pop(str(repo.resolve()), None)


def test_cleanup_failure_never_changes_the_refusal(
    real_refusal: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("no thread")

    monkeypatch.setattr(storage_retention, "schedule_repository_cleanup", broken)
    text = _refusal_text(real_refusal)
    assert text.endswith(",cleanup=not_started:RuntimeError")
    assert text.startswith("disk_space_low:free_bytes=")


def test_refusal_text_is_a_blocker_not_a_silent_deferral(real_refusal: Path) -> None:
    """The launcher records a non-admission refusal as the card's launch blocker.

    ``ProcessManager._admission_deferral`` queues only admission refusals; this
    text must not be one, and its cause must sit inside the 500 characters the
    blocker keeps (``mark_launch_failed(reason=reason[:500])``).
    """
    text = _refusal_text(real_refusal)
    assert launch_admission.is_admission_refusal(text) is False
    assert len(text) < 200
    assert "free_bytes=" in text[:500] and "floor_bytes=" in text[:500]


def test_non_disk_refusals_start_no_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[Path] = []
    monkeypatch.setattr(
        launch_preflight, "_start_disk_space_cleanup", lambda repo: started.append(repo) or "x"
    )
    monkeypatch.setattr(launch_preflight, "launch_refusal", lambda *_a: "other_refusal:x")
    assert _refusal_text(tmp_path) == "other_refusal:x"
    assert started == []


# --- doctor storage row ---------------------------------------------------------


def _snapshot(total: int, free: int, **extra: Any) -> dict[str, Any]:
    return {
        "scan_status": "ready",
        "scanned_at": "2026-12-27T00:00:00+00:00",
        "disk_total_bytes": total,
        "disk_free_bytes": free,
        "worker_tree_bytes": 7 * GIB,
        "worker_tree_count": 9,
        "safe_reclaimable_bytes": 3 * GIB,
        "retention_preview": {"eligible_count": 4, "protected_count": 5},
        **extra,
    }


@pytest.mark.parametrize(
    ("free", "status"),
    [
        (4 * GIB, "failed"),  # below the 5 GiB floor
        (5 * GIB - 1, "failed"),
        (5 * GIB, "warning"),  # the launch refuses only strictly below the floor
        (10 * GIB - 1, "warning"),  # below twice the floor
        (10 * GIB, "ok"),
        (30 * GIB, "ok"),
    ],
)
def test_storage_row_thresholds(free: int, status: str) -> None:
    row = doctor.storage_row(_snapshot(40 * GIB, free))
    assert row["status"] == status
    assert row["free_bytes"] == free
    assert row["floor_bytes"] == launch_preflight.disk_space_floor_bytes(40 * GIB)
    assert row["worktree_bytes"] == 7 * GIB
    assert row["worktree_count"] == 9
    assert row["reclaimable_bytes"] == 3 * GIB
    assert row["worktrees_reclaimable_count"] == 4
    assert row["worktrees_protected_count"] == 5


def test_storage_row_floor_is_five_percent_on_a_large_volume() -> None:
    total = 1024 * GIB
    floor = launch_preflight.disk_space_floor_bytes(total)
    assert floor > 5 * GIB
    assert doctor.storage_row(_snapshot(total, floor - 1))["status"] == "failed"
    assert doctor.storage_row(_snapshot(total, 2 * floor - 1))["status"] == "warning"
    assert doctor.storage_row(_snapshot(total, 2 * floor))["status"] == "ok"


@pytest.mark.parametrize(
    "snapshot",
    [
        None,
        {},
        {"scan_status": "unavailable", "scanned_at": "", "disk_total_bytes": 40 * GIB, "disk_free_bytes": GIB},
        {"scan_status": "scanning", "scanned_at": "", "disk_total_bytes": 40 * GIB, "disk_free_bytes": GIB},
        _snapshot(40 * GIB, 30 * GIB, scan_status="error"),
        _snapshot(0, 0, disk_error="disk_usage_failed:OSError"),
    ],
)
def test_storage_row_without_a_measurement_is_not_measured(snapshot: Any) -> None:
    row = doctor.storage_row(snapshot)
    assert row["status"] == "not_measured"
    assert row["reason"]


def test_diagnose_carries_the_storage_row(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "_stored_storage_snapshot", lambda: _snapshot(40 * GIB, 2 * GIB))
    report = doctor.diagnose({"p": lambda: {"ok": True}})
    assert report["storage"]["status"] == "failed"
    assert report["storage"]["free_bytes"] == 2 * GIB


def test_diagnose_storage_row_is_not_measured_when_the_snapshot_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken() -> Any:
        raise OSError("no repo")

    monkeypatch.setattr(doctor, "_stored_storage_snapshot", broken)
    report = doctor.diagnose({"p": lambda: {"ok": True}})
    assert report["storage"]["status"] == "not_measured"
    assert report["storage"]["reason"] == "snapshot_failed:OSError"


def test_doctor_reads_the_stored_snapshot_and_never_starts_a_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import repository_state

    refreshes: list[str] = []
    monkeypatch.setattr(storage_observability, "_refresh", lambda key, root: refreshes.append(key))
    monkeypatch.setattr(
        repository_state, "inspect_repository", lambda *_a, **_k: SimpleNamespace(root=tmp_path)
    )
    storage_observability._reset_cache_for_tests()
    try:
        snap = doctor._stored_storage_snapshot()
        assert refreshes == []
        assert snap["scan_status"] == "unavailable"
        assert doctor.storage_row(snap)["status"] == "not_measured"
    finally:
        storage_observability._reset_cache_for_tests()
