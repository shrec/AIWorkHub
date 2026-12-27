"""NF-2026-03282: the repository-wide stackdump walk runs at most once per 24 hours."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aiworkhub import task_store, terminal_log_retention

_NAME = "stackdumps"


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    monkeypatch.setattr(terminal_log_retention, "_logs_days", lambda _root: 7)
    monkeypatch.setattr(
        terminal_log_retention, "_request_worktree_root", lambda _root: repo.resolve() / "wt"
    )
    return repo


@pytest.fixture()
def walks(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    real = terminal_log_retention._plan_stackdump_candidates

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(terminal_log_retention, "_plan_stackdump_candidates", counting)
    return calls


def _clock(monkeypatch: pytest.MonkeyPatch, *, hours: float) -> None:
    moment = datetime.now(timezone.utc) + timedelta(hours=hours)
    monkeypatch.setattr(terminal_log_retention, "now_utc", lambda: moment)


def _stamp(repo: Path) -> Path:
    return repo / ".aiworkhub" / "runtime" / "storage" / f"last-{_NAME}.stamp"


def test_second_enforce_within_24h_does_not_walk(repo: Path, walks: list[int]) -> None:
    assert terminal_log_retention.enforce(repo)["status"] == "completed"
    assert terminal_log_retention.enforce(repo)["status"] == "completed"
    assert len(walks) == 1
    assert _stamp(repo).is_file()


def test_skipped_pass_keeps_the_result_shape(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal_log_retention.mark_daily_pass(repo, _NAME)
    monkeypatch.setattr(
        terminal_log_retention,
        "_enforce_stackdump_retention",
        lambda _root: pytest.fail("the walk must be skipped"),
    )
    result = terminal_log_retention.enforce(repo)
    assert result["stackdumps_deleted"] == 0
    assert result["stackdump_errors"] == []


def test_walks_again_after_24h(
    repo: Path, walks: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal_log_retention.enforce(repo)
    _clock(monkeypatch, hours=23)
    terminal_log_retention.enforce(repo)
    assert len(walks) == 1
    _clock(monkeypatch, hours=25)
    terminal_log_retention.enforce(repo)
    assert len(walks) == 2


def test_walks_when_stamp_is_missing_or_in_the_future(
    repo: Path, walks: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert terminal_log_retention.daily_pass_due(repo, _NAME)
    terminal_log_retention.enforce(repo)
    _stamp(repo).unlink()
    terminal_log_retention.enforce(repo)
    assert len(walks) == 2
    _clock(monkeypatch, hours=-2)  # stamp is now dated in the future
    assert terminal_log_retention.daily_pass_due(repo, _NAME)
    terminal_log_retention.enforce(repo)
    assert len(walks) == 3


def test_capped_pass_writes_no_stamp(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        terminal_log_retention, "_plan_stackdump_candidates", lambda *_a: ([], True)
    )
    terminal_log_retention.enforce(repo)
    assert not _stamp(repo).exists()
    assert terminal_log_retention.daily_pass_due(repo, _NAME)


def test_unresolved_workspace_root_writes_no_stamp(
    repo: Path, walks: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(terminal_log_retention, "_request_worktree_root", lambda _root: None)
    terminal_log_retention.enforce(repo)
    terminal_log_retention.enforce(repo)
    assert not _stamp(repo).exists()
    assert terminal_log_retention.daily_pass_due(repo, _NAME)


def test_stamp_is_shared_through_the_repository_storage(repo: Path) -> None:
    terminal_log_retention.mark_daily_pass(repo, _NAME)
    assert _stamp(repo).is_file()
    assert _stamp(repo).stat().st_size == 0
    # Another process (a fresh call with only the path) sees the same stamp.
    assert not terminal_log_retention.daily_pass_due(str(repo), _NAME)
    assert terminal_log_retention.daily_pass_due(str(repo), "other-pass")


def test_unwritable_stamp_never_fails_enforce(tmp_path: Path, repo: Path) -> None:
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    (blocked / ".aiworkhub").write_text("a file, not a directory", encoding="utf-8")
    terminal_log_retention.mark_daily_pass(blocked, _NAME)  # must not raise
    assert terminal_log_retention.daily_pass_due(blocked, _NAME)
    terminal_log_retention.mark_daily_pass(repo, "bad/name")  # unsafe name is a no-op
    assert terminal_log_retention.daily_pass_due(repo, "bad/name")


def test_stamp_directory_symlinked_out_of_the_repository_is_refused(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    (repo / ".aiworkhub" / "runtime").mkdir(parents=True)
    outside.mkdir()
    try:
        (repo / ".aiworkhub" / "runtime" / "storage").symlink_to(
            outside, target_is_directory=True
        )
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    terminal_log_retention.mark_daily_pass(repo, _NAME)
    assert list(outside.iterdir()) == []
    assert terminal_log_retention.daily_pass_due(repo, _NAME)
