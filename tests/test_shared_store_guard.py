"""aiworkhub.shared_store_guard: snapshot, check, restore and the NeedFix id floor.

Every store here is a small real sqlite file under tmp_path; nothing runs git (the
floor's commit bodies are handed in) and nothing touches the repository's own stores.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aiworkhub import shared_store_guard as guard

NEEDFIX, ROADMAP, MEMORY, KB = guard.SHARED_STORES
START = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)


def _make(root: Path, relative: str, table: str, ids: list[str]) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, updated_at TEXT)")
        conn.execute(f"DELETE FROM {table}")
        conn.executemany(
            f"INSERT INTO {table} VALUES (?, ?)",
            [(value, f"2026-11-{n + 1:02d}T00:00:00Z") for n, value in enumerate(ids)],
        )
        conn.commit()


def _nf(*numbers: int) -> list[str]:
    return [f"NF-2026-{number:05d}" for number in numbers]


def _stores(root: Path, needfix: list[str] | None = None) -> None:
    _make(root, NEEDFIX, "needfix", needfix if needfix is not None else _nf(1, 2, 9, 10))
    _make(root, ROADMAP, "roadmap_items", ["R-1", "R-2"])
    _make(root, MEMORY, "memories", ["m1", "m2", "m3"])
    _make(root, KB, "kb_entries", ["k1"])


def _at(minutes: int) -> datetime:
    return START + timedelta(minutes=minutes)


def _no_git(_root: Path) -> None:
    return None


def test_measure_reads_rows_max_id_numerically_and_updated_at(tmp_path: Path) -> None:
    _stores(tmp_path)

    got = guard.measure(tmp_path / NEEDFIX)

    # NF-2026-00010 is above NF-2026-00009 by number, not by accident of text.
    assert got == {
        "exists": True,
        "table": "needfix",
        "row_count": 4,
        "max_id": "NF-2026-00010",
        "max_updated_at": "2026-11-04T00:00:00Z",
    }
    assert guard.measure(tmp_path / "absent.sqlite")["exists"] is False


def test_snapshot_writes_copies_and_sentinel_and_keeps_the_newest_five(tmp_path: Path) -> None:
    _stores(tmp_path)
    names = []
    for minute in range(7):
        done = guard.snapshot(tmp_path, now=_at(minute), git_log=_no_git)
        assert done["state"] == "ok"
        names.append(done["snapshot"])

    kept = sorted(path.name for path in guard.snapshot_root(tmp_path).iterdir())
    assert kept == sorted(names)[-5:]
    newest = guard.snapshot_root(tmp_path) / names[-1]
    for relative in guard.SHARED_STORES:
        copy = newest / Path(relative).name
        assert guard.measure(copy)["row_count"] == guard.measure(tmp_path / relative)["row_count"]
    sentinel = json.loads((newest / "sentinel.json").read_text(encoding="utf-8"))
    assert sentinel["stores"][NEEDFIX]["row_count"] == 4
    assert sentinel["stores"][NEEDFIX]["max_id"] == "NF-2026-00010"
    assert set(sentinel["stores"]) == set(guard.SHARED_STORES)


def test_check_is_no_sample_without_a_sentinel_and_healthy_after_one(tmp_path: Path) -> None:
    _stores(tmp_path)
    assert guard.check(tmp_path)["state"] == "no_sample"
    assert guard.check(tmp_path)["regressions"] == []

    guard.snapshot(tmp_path, now=_at(0), git_log=_no_git)

    done = guard.check(tmp_path)
    assert done["state"] == "healthy" and done["regressions"] == []
    assert [row["path"] for row in done["stores"]] == list(guard.SHARED_STORES)


def test_check_reports_a_store_that_lost_rows(tmp_path: Path) -> None:
    _stores(tmp_path)
    guard.snapshot(tmp_path, now=_at(0), git_log=_no_git)
    _make(tmp_path, MEMORY, "memories", ["m1"])

    done = guard.check(tmp_path)

    assert done["state"] == "regressed"
    (regression,) = done["regressions"]
    # m1 is also below the old highest id m3, so both measures name the loss.
    assert regression["path"] == MEMORY
    assert regression["reasons"] == ["rows_dropped", "max_id_dropped"]
    assert (regression["before_rows"], regression["after_rows"]) == (3, 1)
    assert regression["restorable"] is True
    assert "rows 3 -> 1" in guard.describe(regression)


def test_check_reports_a_max_id_drop_even_when_the_row_count_holds(tmp_path: Path) -> None:
    _stores(tmp_path)
    guard.snapshot(tmp_path, now=_at(0), git_log=_no_git)
    _make(tmp_path, NEEDFIX, "needfix", _nf(1, 2, 3, 4))  # same four rows, older ids

    (regression,) = guard.check(tmp_path)["regressions"]

    assert regression["reasons"] == ["max_id_dropped"]
    assert (regression["before_max_id"], regression["after_max_id"]) == (
        "NF-2026-00010",
        "NF-2026-00004",
    )


def test_check_reports_a_vanished_store_and_an_unreadable_one(tmp_path: Path) -> None:
    _stores(tmp_path)
    guard.snapshot(tmp_path, now=_at(0), git_log=_no_git)
    (tmp_path / ROADMAP).unlink()
    (tmp_path / KB).write_bytes(b"this is not a sqlite database" * 50)

    by_path = {item["path"]: item for item in guard.check(tmp_path)["regressions"]}

    assert by_path[ROADMAP]["reasons"] == ["vanished"] and by_path[ROADMAP]["restorable"]
    # A file that cannot be read is reported, never read as empty, and never overwritten.
    assert by_path[KB]["reasons"] == ["unreadable"] and not by_path[KB]["restorable"]


def test_growth_is_not_a_regression(tmp_path: Path) -> None:
    _stores(tmp_path)
    guard.snapshot(tmp_path, now=_at(0), git_log=_no_git)
    _make(tmp_path, NEEDFIX, "needfix", _nf(1, 2, 9, 10, 11))

    assert guard.check(tmp_path)["state"] == "healthy"


def test_restore_brings_the_regressed_rows_back_through_the_backup_api(tmp_path: Path) -> None:
    _stores(tmp_path)
    done = guard.snapshot(tmp_path, now=_at(0), git_log=_no_git)
    _make(tmp_path, NEEDFIX, "needfix", _nf(1))
    _make(tmp_path, KB, "kb_entries", ["k1", "k2"])  # grew: not regressed, left alone

    (regression,) = guard.check(tmp_path)["regressions"]
    (restored,) = guard.restore(tmp_path, done["path"], [regression["path"]])

    assert restored["restored"] is True
    assert restored["after"]["row_count"] == 4
    assert restored["after"]["max_id"] == "NF-2026-00010"
    assert guard.check(tmp_path)["state"] == "healthy"
    assert guard.measure(tmp_path / KB)["row_count"] == 2


def test_restore_reports_a_missing_copy_and_refuses_a_path_that_is_no_store(tmp_path: Path) -> None:
    _stores(tmp_path)
    done = guard.snapshot(tmp_path, now=_at(0), git_log=_no_git)
    (Path(done["path"]) / "needfix.sqlite").unlink()

    (result,) = guard.restore(tmp_path, done["path"], [NEEDFIX])

    assert result["restored"] is False and "no copy" in result["error"]
    with pytest.raises(ValueError):
        guard.restore(tmp_path, done["path"], ["src/aiworkhub/server.py"])


def test_snapshot_refuses_to_bless_a_store_that_already_regressed(tmp_path: Path) -> None:
    _stores(tmp_path)
    guard.snapshot(tmp_path, now=_at(0), git_log=_no_git)
    _make(tmp_path, MEMORY, "memories", ["m1"])

    refused = guard.snapshot(tmp_path, now=_at(1), git_log=_no_git)

    assert refused["state"] == "refused" and refused["snapshot"] is None
    assert [item["path"] for item in refused["regressions"]] == [MEMORY]
    assert len(list(guard.snapshot_root(tmp_path).iterdir())) == 1
    accepted = guard.snapshot(tmp_path, now=_at(1), git_log=_no_git, accept_regression=True)
    assert accepted["state"] == "ok" and guard.check(tmp_path)["state"] == "healthy"


def test_the_guard_never_deletes_a_live_store(tmp_path: Path) -> None:
    _stores(tmp_path)
    for minute in range(8):
        guard.snapshot(tmp_path, now=_at(minute), git_log=_no_git)
    (tmp_path / MEMORY).unlink()
    guard.restore(tmp_path, guard.latest_snapshot(tmp_path)[0], [MEMORY])

    assert all((tmp_path / relative).is_file() for relative in guard.SHARED_STORES)


# -- the NeedFix id floor ------------------------------------------------------


LOG = (
    "release: 0.13.15\n\nResolves: NF-2026-00984\n\n"
    "fix a thing\n\nResolves: NF-2026-01203, NF-2026-00100\nResolves: NF-2025-04000\n\n"
    "Mentions NF-2026-09999 outside a trailer\n"
)


def test_floors_come_from_resolves_trailers_only() -> None:
    assert guard.floors_from_log(LOG) == {"2026": 1203, "2025": 4000}


def test_needfix_id_floor_reads_the_seeded_floor_and_keeps_it_across_snapshots(
    tmp_path: Path,
) -> None:
    _stores(tmp_path)
    assert guard.needfix_id_floor(tmp_path, 2026) == 0  # no sentinel, no floor

    first = guard.snapshot(tmp_path, now=_at(0), git_log=lambda _root: LOG)
    assert first["floor_source"] == "git_log"
    assert guard.needfix_id_floor(tmp_path, 2026) == 1203
    assert guard.needfix_id_floor(tmp_path, "2025") == 4000
    assert guard.needfix_id_floor(tmp_path, 2030) == 0

    # Seeded once: the log is not asked again, and the floor survives every prune.
    def never(_root: Path) -> str:
        raise AssertionError("the floor was seeded once; git log is not read again")

    for minute in range(1, 9):
        again = guard.snapshot(tmp_path, now=_at(minute), git_log=never)
        assert again["floor_source"] == "carried"
    assert guard.needfix_id_floor(tmp_path, 2026) == 1203


def test_the_floor_follows_the_store_when_the_store_is_ahead_of_the_log(tmp_path: Path) -> None:
    _stores(tmp_path, needfix=_nf(1, 5000))

    guard.snapshot(tmp_path, now=_at(0), git_log=lambda _root: LOG)

    assert guard.needfix_id_floor(tmp_path, 2026) == 5000


def test_a_log_that_cannot_be_read_leaves_the_floor_unseeded_for_the_next_snapshot(
    tmp_path: Path,
) -> None:
    _stores(tmp_path)
    first = guard.snapshot(tmp_path, now=_at(0), git_log=_no_git)
    assert first["floor_source"] == "unavailable"

    second = guard.snapshot(tmp_path, now=_at(1), git_log=lambda _root: LOG)

    assert second["floor_source"] == "git_log"
    assert guard.needfix_id_floor(tmp_path, 2026) == 1203
