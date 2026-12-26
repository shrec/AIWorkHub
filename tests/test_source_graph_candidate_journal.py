"""A private index candidate is written without a journal file or a flush per commit.

The candidate is removed on any failure, and publication flushes it whole
before the rename, so only that one flush protects the live generation.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from aiworkhub import platform_io
from aiworkhub import source_graph as sg
from aiworkhub.repository_state import bootstrap_repository

SYNC_OFF, SYNC_NORMAL = 0, 1


def _mode(conn: sqlite3.Connection) -> tuple[str, int]:
    return (
        conn.execute("PRAGMA journal_mode").fetchone()[0],
        conn.execute("PRAGMA synchronous").fetchone()[0],
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    bootstrap_repository(root, repo_name="repo")
    (root / "module.py").write_text("def first():\n    return 1\n", encoding="utf-8")
    return root


def test_only_a_staging_candidate_drops_the_journal_file(repo: Path) -> None:
    canonical = sg.resolve_db_path(repo)
    with closing(sg.connect(canonical)) as live:
        assert _mode(live) == ("delete", SYNC_NORMAL)
    with sg._staged_generation(canonical, copy_existing=False) as staging:
        with closing(sg.connect(staging)) as candidate:
            assert _mode(candidate) == ("memory", SYNC_OFF)


def test_candidate_savepoint_still_rolls_back(repo: Path) -> None:
    canonical = sg.resolve_db_path(repo)
    with sg._staged_generation(canonical, copy_existing=False) as staging:
        with closing(sg.connect(staging)) as conn:
            conn.execute("INSERT INTO meta(key, value) VALUES('kept', '1')")
            conn.execute("SAVEPOINT step")
            conn.execute("UPDATE meta SET value='2' WHERE key='kept'")
            conn.execute("ROLLBACK TO step")
            conn.commit()
            assert not Path(f"{staging}-journal").exists()
            row = conn.execute("SELECT value FROM meta WHERE key='kept'").fetchone()
            assert row[0] == "1"


def test_published_generation_is_flushed_and_keeps_the_rollback_journal(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flushed: list[int] = []
    renamed: list[int] = []
    real_fsync, real_replace = os.fsync, sg.atomic_replace

    def fsync(descriptor: int) -> None:
        flushed.append(os.fstat(descriptor).st_ino)
        real_fsync(descriptor)

    def replace(source: Path, destination: Path) -> None:
        renamed.append(os.stat(source).st_ino)
        real_replace(source, destination)

    monkeypatch.setattr(platform_io.os, "fsync", fsync)
    monkeypatch.setattr(sg, "atomic_replace", replace)
    sg.build_index(repo, incremental=False)

    assert renamed and set(renamed) <= set(flushed)
    canonical = sg.resolve_db_path(repo)
    with closing(sqlite3.connect(canonical)) as live:
        assert live.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert live.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
