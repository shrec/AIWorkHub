"""A read-only reader maps the database on Windows and still sees new commits."""

from __future__ import annotations

import sqlite3

import pytest

from aiworkhub import platform_io, sqlite_readonly


@pytest.mark.parametrize("journal_mode", ["WAL", "DELETE"])
def test_reader_is_mapped_on_windows_only_and_reads_current_rows(tmp_path, journal_mode):
    path = tmp_path / "store.sqlite"
    writer = sqlite3.connect(path)
    writer.execute(f"PRAGMA journal_mode={journal_mode}")
    writer.execute("CREATE TABLE t(x TEXT)")
    writer.executemany("INSERT INTO t VALUES (?)", [("a" * 5000,)] * 200)
    writer.commit()

    reader = sqlite_readonly.connect_readonly(path)
    row = reader.execute("PRAGMA mmap_size").fetchone()
    assert (int(row[0]) > 0) is platform_io.is_windows()
    count = "SELECT COUNT(*), SUM(LENGTH(x)) FROM t"
    assert reader.execute(count).fetchone() == (200, 1_000_000)

    # The file grows, then shrinks, behind the live mapping.
    writer.executemany("INSERT INTO t VALUES (?)", [("b" * 5000,)] * 200)
    writer.commit()
    assert reader.execute(count).fetchone() == (400, 2_000_000)
    writer.execute("DELETE FROM t WHERE x LIKE 'b%'")
    writer.commit()
    writer.execute("VACUUM")
    assert reader.execute(count).fetchone() == (200, 1_000_000)
    assert reader.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    with pytest.raises(sqlite3.OperationalError):
        reader.execute("DELETE FROM t")
    reader.close()
    assert writer.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    writer.close()
