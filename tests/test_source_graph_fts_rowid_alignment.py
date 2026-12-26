"""Rowid-aligned ``entities_fts`` deletes (SG_FTS_ROWID_DELETE_20261226).

Measured on a 9,600-file / 511,055-entity index: an incremental refresh was still
running after 49 min, 670 GB read in 4 KB reads.  ``entities_fts.entity_id`` is
UNINDEXED, so every ``DELETE ... WHERE entity_id IN (...)`` read the whole virtual
table once per changed or removed file.  On 219,919 entities and 1,500 removed files
that delete took 263 s by ``entity_id`` against 2.22 s by rowid, plus a one-time 5.1 s
alignment of a database written before the change.

Covers: every row written with rowid == entity id and every later delete a rowid
lookup (the executed DELETE's query plan is not the scan an ``entity_id`` delete
gets); a legacy database (SQLite-chosen rowids) aligned exactly once through the one
delete function, with search results and every other file's rows unchanged;
``index_file`` and ``remove_file`` on a legacy database removing exactly their own
file's rows; the alignment and its ``meta`` key undone together when the per-file
SAVEPOINT that ran them rolls back; a new database stamped aligned by ``connect``
without an alignment run; a delete that meets a row not at its entity id under a set key
(the version before the key writes the same database) aligning once more and removing
only its own file's rows; fts5 ``integrity-check`` after alignment and deletes; and the
writer connection's 256 MiB page cache against the read-only default.

Run: python3 -m pytest -q tests/test_source_graph_fts_rowid_alignment.py
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import source_graph as sg  # noqa: E402
from aiworkhub import source_graph_ast as sgast  # noqa: E402
from aiworkhub import source_graph_daemon as sgd  # noqa: E402

from test_source_graph_fts_delete_locking import _new_repo, _seed_synthetic_file  # noqa: E402


_KEY = sg._FTS_ROWID_ALIGNED_META_KEY
_TAGS = ("apple", "banana", "cherry", "damson", "elder", "fig")
# The search comparison: each tag, the function-name words every module shares, and the
# words of every module path.
_MATCH_QUERIES = (*_TAGS, "one", "two", "three", "mod", "py")

# Anchored on purpose: they match only the top-level statements the module under test
# issues, never an fts5 shadow-table statement (``entities_fts_content`` and so on).
_FTS_DELETE = re.compile(r"^\s*DELETE\s+FROM\s+entities_fts\b", re.IGNORECASE)
_FTS_CLEAR = re.compile(r"^\s*DELETE\s+FROM\s+entities_fts\s*;?\s*$", re.IGNORECASE)
_FTS_REWRITE = re.compile(
    r"^\s*INSERT\s+INTO\s+entities_fts\s*\([^)]*\)\s*SELECT\b", re.IGNORECASE
)
# A row insert names its columns; an fts5 command is ``INSERT INTO entities_fts(entities_fts)``.
_FTS_ROW_INSERT = re.compile(
    r"^\s*INSERT\s+INTO\s+entities_fts\s*\(\s*(?!entities_fts\b)", re.IGNORECASE
)
_FTS_ROWID_INSERT = re.compile(
    r"^\s*INSERT\s+INTO\s+entities_fts\s*\(\s*rowid\s*,\s*entity_id\s*,", re.IGNORECASE
)


@pytest.fixture(autouse=True)
def _stop_daemons():
    yield
    sgd.stop_all_daemons()


# ---------------------------------------------------------------------------
# helpers: repositories and real builds
# ---------------------------------------------------------------------------

def _module_text(tag: str, *, with_four: bool = False) -> str:
    words = ["one", "two", "three"] + (["four"] if with_four else [])
    return "\n\n".join(
        f"def {tag}_{word}():\n    return {number}\n"
        for number, word in enumerate(words, start=1)
    )


def _write_module(root: Path, tag: str, *, with_four: bool = False) -> str:
    """Write ``mod_<tag>.py`` and return its repository-relative path."""
    rel = f"mod_{tag}.py"
    # bytes, not write_text: the content, and so its hash, must not depend on the
    # platform newline.
    (root / rel).write_bytes(_module_text(tag, with_four=with_four).encode("utf-8"))
    return rel


def _tag_of(rel: str) -> str:
    return Path(rel).stem[len("mod_"):]


def _build_repo(tmp_path: Path, name: str, tags=_TAGS) -> tuple[Path, Path]:
    """A tmp_path repository with a real full build of one module per tag."""
    root = _new_repo(tmp_path, name)
    for tag in tags:
        _write_module(root, tag)
    report = sg.build_index(root, incremental=False)
    assert report.files_seen >= len(tags), report
    assert report.files_skipped == 0, report
    return root, sg.resolve_db_path(root)


# ---------------------------------------------------------------------------
# helpers: reading a database
# ---------------------------------------------------------------------------

def _rows(db_path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    """Rows of one read on a plain connection (``sg.connect`` could stamp the key)."""
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        return [tuple(row) for row in conn.execute(sql, params)]


def _fts_rows(db_path: Path) -> list[tuple]:
    return _rows(
        db_path,
        "SELECT rowid, entity_id, qualname, file_path FROM entities_fts ORDER BY rowid",
    )


def _entity_rows(db_path: Path) -> list[tuple]:
    return _rows(db_path, "SELECT id, id, qualname, file_path FROM entities ORDER BY id")


def _entity_names(db_path: Path, file_path: str) -> set[str]:
    rows = _rows(db_path, "SELECT name FROM entities WHERE file_path=?", (file_path,))
    return {str(row[0]) for row in rows}


def _rows_outside(db_path: Path, file_path: str) -> list[tuple]:
    """Every OTHER file's search rows, as ``(entity_id, qualname, file_path)``."""
    return _rows(
        db_path,
        "SELECT entity_id, qualname, file_path FROM entities_fts "
        "WHERE file_path != ? ORDER BY entity_id",
        (file_path,),
    )


def _match_snapshot(db_path: Path) -> dict[str, list[tuple]]:
    return {
        query: _rows(
            db_path,
            "SELECT entity_id, qualname, file_path FROM entities_fts "
            "WHERE entities_fts MATCH ? ORDER BY entity_id",
            (query,),
        )
        for query in _MATCH_QUERIES
    }


def _has_key(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM meta WHERE key=?", (_KEY,)).fetchone() is not None


def _misaligned(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM entities_fts WHERE rowid != entity_id"
    ).fetchone()[0]


def _snapshot(conn: sqlite3.Connection) -> list[tuple]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT rowid, entity_id, qualname, file_path FROM entities_fts ORDER BY rowid"
        )
    ]


def _assert_aligned(db_path: Path) -> None:
    """Key stamped, rowid == entity id on every row, and the FTS table mirrors ``entities``."""
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        assert _has_key(conn)
        assert _misaligned(conn) == 0
    fts_rows = _fts_rows(db_path)
    assert fts_rows
    assert fts_rows == _entity_rows(db_path)


def _fts_integrity_check(db_path: Path) -> None:
    """fts5's own check of the inverted index against the stored rows; raises on a mismatch."""
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("INSERT INTO entities_fts(entities_fts) VALUES('integrity-check')")
        conn.rollback()


# ---------------------------------------------------------------------------
# helpers: statements and query plans
# ---------------------------------------------------------------------------

def _trace_writers(monkeypatch) -> list[str]:
    """Record every statement run on a writer connection ``sg.connect`` hands out from now on."""
    statements: list[str] = []
    real_connect = sg.connect

    def traced_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        if not kwargs.get("read_only", False):
            conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sg, "connect", traced_connect)
    return statements


def _fts_deletes(statements: list[str]) -> list[str]:
    """The rowid deletes: every top-level DELETE on entities_fts except the unfiltered clear."""
    return [s for s in statements if _FTS_DELETE.match(s) and not _FTS_CLEAR.match(s)]


def _alignment_runs(statements: list[str]) -> tuple[int, int]:
    """``(clears, rewrites)``: the two statements one alignment issues."""
    return (
        sum(1 for s in statements if _FTS_CLEAR.match(s)),
        sum(1 for s in statements if _FTS_REWRITE.match(s)),
    )


def _plan(db_path: Path, statement: str) -> tuple[str, ...]:
    return tuple(str(row[3]) for row in _rows(db_path, "EXPLAIN QUERY PLAN " + statement))


def _assert_rowid_lookups(db_path: Path, deletes: list[str]) -> None:
    """No executed DELETE has the plan of the statement this change removed.

    That statement is a DELETE filtered on the UNINDEXED ``entity_id`` column, which fts5
    answers with a full scan of the virtual table.  The plan text of the DELETE that
    really ran is compared with it.
    """
    scan = _plan(db_path, "DELETE FROM entities_fts WHERE entity_id IN (1, 2, 3)")
    assert any("SCAN" in line for line in scan), scan
    assert deletes
    for statement in deletes:
        assert _plan(db_path, statement) != scan, statement


# ---------------------------------------------------------------------------
# helpers: a database written before the rowid change
# ---------------------------------------------------------------------------

def _insert_without_rowids(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    """Insert ``(entity_id, name, qualname, signature, file_path)`` rows with no rowid.

    That is how the version before the rowid change wrote every row: SQLite picks
    max(rowid) + 1, which is not the entity id.
    """
    conn.executemany(
        "INSERT INTO entities_fts(entity_id, name, qualname, signature, file_path) "
        "VALUES (?,?,?,?,?)",
        rows,
    )


def _make_legacy(db_path: Path) -> None:
    """Rewrite ``entities_fts`` the way a database written before this change holds it.

    Every row is re-inserted WITHOUT a rowid, in reverse entity-id order, so SQLite picks
    rowids 1..n and at most one row keeps rowid == entity id: a rowid delete on this table
    removes the wrong rows.  The ``meta`` key is dropped; its absence is how the delete
    function knows the table has not been aligned.
    """
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        rows = conn.execute(
            "SELECT entity_id, name, qualname, signature, file_path "
            "FROM entities_fts ORDER BY entity_id"
        ).fetchall()
        assert rows
        conn.execute("DELETE FROM entities_fts")
        _insert_without_rowids(conn, rows[::-1])
        conn.execute("DELETE FROM meta WHERE key=?", (_KEY,))
        conn.commit()
        assert not _has_key(conn)
        assert _misaligned(conn) >= len(rows) - 1


def _first_files(db_path: Path, count: int) -> tuple[str, ...]:
    """The ``count`` module files whose entities carry the smallest ids."""
    rows = _rows(
        db_path,
        "SELECT file_path FROM entities WHERE file_path GLOB 'mod_*.py' "
        "GROUP BY file_path ORDER BY MIN(id) LIMIT ?",
        (count,),
    )
    return tuple(str(row[0]) for row in rows)


def _naive_delete_victims(db_path: Path, file_paths: tuple[str, ...]) -> list[int]:
    """Entity ids of OTHER files' rows that a rowid delete of ``file_paths``' ids would remove.

    Non-empty on a legacy table: that is what lets the fixture catch a delete that runs
    before the table has been aligned.
    """
    marks = ",".join("?" * len(file_paths))
    ids = [
        row[0]
        for row in _rows(
            db_path, f"SELECT id FROM entities WHERE file_path IN ({marks})", file_paths
        )
    ]
    id_marks = ",".join("?" * len(ids))
    victims = _rows(
        db_path,
        f"SELECT entity_id FROM entities_fts WHERE rowid IN ({id_marks}) "
        f"AND file_path NOT IN ({marks})",
        (*ids, *file_paths),
    )
    return [int(row[0]) for row in victims]


def _seed_legacy_database(db_path: Path) -> None:
    """``a.py`` (4 entities) and ``b.py`` (3), as a database from before the key holds them."""
    conn = sg.connect(db_path)
    try:
        _seed_synthetic_file(conn, "a.py", 4)
        _seed_synthetic_file(conn, "b.py", 3)
        conn.commit()
    finally:
        conn.close()
    _make_legacy(db_path)


# ---------------------------------------------------------------------------
# 1. A refresh deletes by rowid: it never scans the UNINDEXED entity_id column
# ---------------------------------------------------------------------------

def test_incremental_refresh_deletes_by_rowid_and_keeps_every_other_row(
    tmp_path, monkeypatch,
):
    root, db = _build_repo(tmp_path, "rowid_delete")
    _assert_aligned(db)
    kept_files = ("mod_damson.py", "mod_elder.py", "mod_fig.py")
    kept_before = [row for row in _fts_rows(db) if row[3] in kept_files]
    assert kept_before

    (root / "mod_apple.py").unlink()
    (root / "mod_banana.py").unlink()
    _write_module(root, "cherry", with_four=True)
    statements = _trace_writers(monkeypatch)
    report = sg.build_index(root, incremental=True)

    assert report.files_removed == 2
    assert report.files_changed >= 1
    assert report.files_unchanged >= len(kept_files)
    assert report.files_skipped == 0
    deletes = _fts_deletes(statements)
    # apple and banana were removed, cherry was changed: one delete each at least.
    assert len(deletes) >= 3, statements
    assert _alignment_runs(statements) == (0, 0)
    _assert_rowid_lookups(db, deletes)

    after = _fts_rows(db)
    assert not [row for row in after if row[3] in ("mod_apple.py", "mod_banana.py")]
    assert not _entity_names(db, "mod_apple.py")
    assert not _entity_names(db, "mod_banana.py")
    assert [row for row in after if row[3] in kept_files] == kept_before
    assert {"cherry_one", "cherry_two", "cherry_three", "cherry_four"} <= _entity_names(
        db, "mod_cherry.py"
    )
    _assert_aligned(db)
    _fts_integrity_check(db)


# ---------------------------------------------------------------------------
# 2. A legacy database is aligned once, through the one delete function
# ---------------------------------------------------------------------------

def test_legacy_database_is_aligned_exactly_once_and_search_results_stay_exact(
    tmp_path, monkeypatch,
):
    root, db = _build_repo(tmp_path, "legacy_refresh")
    removed = _first_files(db, 2)
    assert len(removed) == 2
    _make_legacy(db)
    # The fixture can catch a missing alignment: a rowid delete of these files' ids, run
    # before the table is aligned, would remove other files' rows.
    assert _naive_delete_victims(db, removed)
    before = _match_snapshot(db)
    assert all(before[tag] for tag in _TAGS)

    for rel in removed:
        (root / rel).unlink()
    statements = _trace_writers(monkeypatch)
    first = sg.build_index(root, incremental=True)

    assert first.files_removed == 2
    assert first.files_skipped == 0
    assert _alignment_runs(statements) == (1, 1)
    _assert_rowid_lookups(db, _fts_deletes(statements))
    assert len(_fts_deletes(statements)) >= 2
    _assert_aligned(db)
    after = _match_snapshot(db)
    for query, rows in before.items():
        assert after[query] == [row for row in rows if row[2] not in removed], query
    for rel in removed:
        assert not _entity_names(db, rel)
    _fts_integrity_check(db)

    # The second refresh finds the key and rewrites nothing: it changes one file, removes
    # one and adds one, and every FTS statement it runs is a rowid lookup or a row insert.
    remaining = [tag for tag in _TAGS if f"mod_{tag}.py" not in removed]
    changed_tag, removed_tag = remaining[0], remaining[1]
    (root / f"mod_{removed_tag}.py").unlink()
    _write_module(root, changed_tag, with_four=True)
    _write_module(root, "grape")
    statements.clear()
    second = sg.build_index(root, incremental=True)

    assert second.files_removed == 1
    assert second.files_changed >= 2
    assert second.files_skipped == 0
    assert _alignment_runs(statements) == (0, 0)
    second_deletes = _fts_deletes(statements)
    assert len(second_deletes) >= 2
    _assert_rowid_lookups(db, second_deletes)
    assert f"{changed_tag}_four" in _entity_names(db, f"mod_{changed_tag}.py")
    assert not _entity_names(db, f"mod_{removed_tag}.py")
    assert {"grape_one", "grape_two", "grape_three"} <= _entity_names(db, "mod_grape.py")
    assert _rows(db, "SELECT entity_id FROM entities_fts WHERE entities_fts MATCH 'grape'")
    _assert_aligned(db)
    _fts_integrity_check(db)


# ---------------------------------------------------------------------------
# 3. index_file and remove_file on a legacy database
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("operation", ["index_file", "remove_file"])
def test_single_file_operations_on_a_legacy_database_touch_only_their_own_rows(
    tmp_path, monkeypatch, operation,
):
    root, db = _build_repo(tmp_path, f"legacy_{operation}", tags=_TAGS[:4])
    (target,) = _first_files(db, 1)
    tag = _tag_of(target)
    _make_legacy(db)
    assert _naive_delete_victims(db, (target,))
    others_before = _rows_outside(db, target)
    assert others_before
    statements = _trace_writers(monkeypatch)

    if operation == "index_file":
        rel = _write_module(root, tag, with_four=True)
        assert rel == target
        result = sg.index_file(root, rel, sgast.sha256_bytes((root / rel).read_bytes()))
    else:
        result = sg.remove_file(root, target)

    assert result["ok"] is True
    assert _alignment_runs(statements) == (1, 1)
    _assert_rowid_lookups(db, _fts_deletes(statements))
    assert _rows_outside(db, target) == others_before
    names = _entity_names(db, target)
    if operation == "index_file":
        assert {f"{tag}_one", f"{tag}_two", f"{tag}_three", f"{tag}_four"} <= names
    else:
        assert not names
        assert not [row for row in _fts_rows(db) if row[3] == target]
    _assert_aligned(db)
    _fts_integrity_check(db)


# ---------------------------------------------------------------------------
# 4. The alignment and its key live and die with the SAVEPOINT that ran them
# ---------------------------------------------------------------------------

def test_rolling_back_the_savepoint_that_aligned_undoes_the_key_and_the_rows_together(
    tmp_path,
):
    db = tmp_path / "savepoint.sqlite"
    _seed_legacy_database(db)
    conn = sg.connect(db)
    try:
        assert not _has_key(conn)
        assert _misaligned(conn) > 0
        pristine = _snapshot(conn)
        conn.execute("BEGIN")

        conn.execute("SAVEPOINT sg_test_first")
        sg._invalidate_file(conn, "a.py")
        assert _has_key(conn)
        assert _misaligned(conn) == 0
        assert {row[3] for row in _snapshot(conn)} == {"b.py"}
        conn.execute("ROLLBACK TO sg_test_first")
        conn.execute("RELEASE sg_test_first")
        # The key and the rows it describes went back together.
        assert not _has_key(conn)
        assert _snapshot(conn) == pristine

        # The next file therefore aligns again, and this time the result is kept.
        conn.execute("SAVEPOINT sg_test_second")
        sg._invalidate_file(conn, "b.py")
        assert _has_key(conn)
        assert _misaligned(conn) == 0
        assert {row[3] for row in _snapshot(conn)} == {"a.py"}
        conn.execute("RELEASE sg_test_second")
        conn.commit()
    finally:
        conn.close()

    _assert_aligned(db)
    assert {row[3] for row in _fts_rows(db)} == {"a.py"}
    _fts_integrity_check(db)


def test_an_empty_delete_never_aligns_a_legacy_database(tmp_path):
    db = tmp_path / "empty_delete.sqlite"
    _seed_legacy_database(db)
    conn = sg.connect(db)
    try:
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        sg._delete_entities_fts_rows(conn, [])
        conn.set_trace_callback(None)
        assert statements == []
        assert not _has_key(conn)
        # A file the index never held has no entity ids, so it does not align either.
        sg._invalidate_file(conn, "never_indexed.py")
        assert not _has_key(conn)
        conn.rollback()
    finally:
        conn.close()


def test_a_build_savepoint_rollback_reverts_the_alignment_and_the_next_file_aligns_again(
    tmp_path, monkeypatch,
):
    root, db = _build_repo(tmp_path, "build_rollback", tags=_TAGS[:4])
    _make_legacy(db)
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        legacy_misaligned = _misaligned(conn)
    assert legacy_misaligned > 0
    changed = [_write_module(root, tag, with_four=True) for tag in _TAGS[:3]]

    calls: list[str] = []
    real_write = sg._write_extraction

    def refuse_the_first_write(conn, extraction, **kwargs):
        calls.append(extraction.file_path)
        if len(calls) == 1:
            raise sqlite3.IntegrityError("injected: this one file's rows cannot be written")
        return real_write(conn, extraction, **kwargs)

    entries: list[tuple[bool, int]] = []
    real_delete = sg._delete_entities_fts_rows

    def record_alignment_state(conn, *args, **kwargs):
        entries.append((_has_key(conn), _misaligned(conn)))
        return real_delete(conn, *args, **kwargs)

    monkeypatch.setattr(sg, "_write_extraction", refuse_the_first_write)
    monkeypatch.setattr(sg, "_delete_entities_fts_rows", record_alignment_state)
    statements = _trace_writers(monkeypatch)
    report = sg.build_index(root, incremental=True)

    assert sorted(calls) == sorted(changed)
    assert (report.files_skipped, report.files_changed) == (1, 2)
    # The first file aligned the table inside its savepoint and the savepoint was rolled
    # back with the file: the key is gone and every row is misaligned again, so the second
    # file aligns once more, and the third finds that result.
    assert entries == [
        (False, legacy_misaligned),
        (False, legacy_misaligned),
        (True, 0),
    ]
    assert _alignment_runs(statements) == (2, 2)
    failed = calls[0]
    for rel in changed:
        tag = _tag_of(rel)
        names = _entity_names(db, rel)
        assert {f"{tag}_one", f"{tag}_two", f"{tag}_three"} <= names
        assert (f"{tag}_four" in names) is (rel != failed)
    _assert_aligned(db)
    _fts_integrity_check(db)


# ---------------------------------------------------------------------------
# 5. A new database starts aligned and every row is written aligned
# ---------------------------------------------------------------------------

def test_new_database_is_stamped_by_connect_and_every_row_is_written_aligned(
    tmp_path, monkeypatch,
):
    assert _KEY == "entities_fts_rowid_is_entity_id"
    fresh = tmp_path / "fresh.sqlite"
    conn = sg.connect(fresh)
    try:
        assert _has_key(conn)
        # Committed, with nothing left open: BEGIN EXCLUSIVE and backup() both need that.
        assert conn.in_transaction is False
        with contextlib.closing(sqlite3.connect(str(fresh))) as other:
            assert _has_key(other)
    finally:
        conn.close()

    statements = _trace_writers(monkeypatch)
    root = _new_repo(tmp_path, "fresh_build")
    for tag in _TAGS[:3]:
        _write_module(root, tag)
    report = sg.build_index(root, incremental=False)
    assert report.files_skipped == 0
    db = sg.resolve_db_path(root)
    assert _alignment_runs(statements) == (0, 0)
    row_inserts = [s for s in statements if _FTS_ROW_INSERT.match(s)]
    assert row_inserts
    assert all(_FTS_ROWID_INSERT.match(s) for s in row_inserts), row_inserts
    _assert_aligned(db)
    _fts_integrity_check(db)

    # index_file on a repository with no database yet: its staged generation is new and
    # connect() left it with no transaction open, so BEGIN EXCLUSIVE works.
    solo = _new_repo(tmp_path, "fresh_index_file")
    rel = _write_module(solo, "apple")
    statements.clear()
    result = sg.index_file(solo, rel, sgast.sha256_bytes((solo / rel).read_bytes()))
    assert result["ok"] is True
    assert _alignment_runs(statements) == (0, 0)
    assert any(_FTS_ROWID_INSERT.match(s) for s in statements)
    _assert_aligned(sg.resolve_db_path(solo))


def test_connect_stamps_only_a_database_that_holds_nothing_yet(tmp_path):
    db = tmp_path / "populated.sqlite"
    _seed_legacy_database(db)

    def stamped_by_connect() -> bool:
        conn = sg.connect(db)
        try:
            return _has_key(conn)
        finally:
            conn.close()

    # Entities and FTS rows from before the key existed: aligned on the first delete.
    assert stamped_by_connect() is False
    with contextlib.closing(sqlite3.connect(str(db))) as raw:
        raw.execute("DELETE FROM entities")
        raw.commit()
    # No entities left, but FTS rows with SQLite-chosen rowids still are.
    assert stamped_by_connect() is False
    with contextlib.closing(sqlite3.connect(str(db))) as raw:
        raw.execute("DELETE FROM entities_fts")
        raw.commit()
    assert stamped_by_connect() is True


# ---------------------------------------------------------------------------
# 6. Page cache: the writer is sized for its measured edge inserts, readers are not
# ---------------------------------------------------------------------------

def test_writer_connection_uses_the_measured_page_cache_and_reader_keeps_the_default(
    tmp_path,
):
    db = tmp_path / "cache.sqlite"
    writer = sg.connect(db)
    try:
        assert writer.execute("PRAGMA cache_size").fetchone()[0] == -262144
    finally:
        writer.close()
    with contextlib.closing(sqlite3.connect(str(db))) as bare:
        default = bare.execute("PRAGMA cache_size").fetchone()[0]
    assert default != -262144
    reader = sg.connect(db, read_only=True)
    try:
        assert reader.execute("PRAGMA cache_size").fetchone()[0] == default
    finally:
        reader.close()


# ---------------------------------------------------------------------------
# 7. A writer older than the key may share the database: a delete verifies its rows
# ---------------------------------------------------------------------------

def _delete_by_entity_id(conn: sqlite3.Connection, entity_ids: list[int]) -> None:
    """The delete of the version before the key: by ``entity_id``, the UNINDEXED column."""
    marks = ",".join("?" * len(entity_ids))
    conn.execute(f"DELETE FROM entities_fts WHERE entity_id IN ({marks})", entity_ids)


def _write_as_older_version(conn: sqlite3.Connection, file_path: str, count: int) -> list[int]:
    """Seed ``file_path`` and leave its search rows as the version before the key writes them.

    That version inserts without a rowid, so SQLite picks max(rowid) + 1, and it knows nothing
    of the ``meta`` key: the key stays set over rows that are not at their entity id.
    """
    ids = _seed_synthetic_file(conn, file_path, count)
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        "SELECT entity_id, name, qualname, signature, file_path FROM entities_fts "
        f"WHERE entity_id IN ({marks}) ORDER BY entity_id",
        ids,
    ).fetchall()
    _delete_by_entity_id(conn, ids)
    _insert_without_rowids(conn, rows)
    return ids


def test_an_older_writers_row_at_an_entity_rowid_is_not_deleted_in_place_of_that_entity(
    tmp_path, monkeypatch,
):
    """The previous version still runs in an editor window that has not reloaded.

    It deletes by ``entity_id`` and inserts with SQLite-chosen rowids into this database
    while the key stays set.  b.py removed and written again, then c.py added, leave
    ``(rowid, entity_id)`` = (3, 5) (4, 6) for b.py and (5, 7) (6, 8) for c.py: a rowid
    delete of b.py's ids 5 and 6 would remove c.py's rows and keep b.py's two.
    """
    db = tmp_path / "older_writer.sqlite"
    conn = sg.connect(db)
    try:
        a_ids = _seed_synthetic_file(conn, "a.py", 2)
        _seed_synthetic_file(conn, "b.py", 2)
        conn.commit()
        with monkeypatch.context() as patcher:
            patcher.setattr(sg, "_delete_entities_fts_rows", _delete_by_entity_id)
            sg._invalidate_file(conn, "b.py")
        b_ids = _write_as_older_version(conn, "b.py", 2)
        c_ids = _write_as_older_version(conn, "c.py", 2)
        conn.commit()
        assert _has_key(conn)
        # The trap: the rows at b.py's entity ids are c.py's.
        assert {row[3] for row in _snapshot(conn) if row[0] in b_ids} == {"c.py"}

        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        sg._invalidate_file(conn, "b.py")
        conn.set_trace_callback(None)
        conn.commit()
    finally:
        conn.close()

    # The delete found a row that was not where the key says, aligned once more, and
    # deleted again by rowid.
    assert _alignment_runs(statements) == (1, 1)
    _assert_rowid_lookups(db, _fts_deletes(statements))
    assert _rows(
        db, "SELECT rowid, entity_id, file_path FROM entities_fts ORDER BY rowid"
    ) == [(i, i, "a.py") for i in a_ids] + [(i, i, "c.py") for i in c_ids]
    assert not _entity_names(db, "b.py")
    # c.py is still searchable and b.py left no orphan row behind.
    assert _rows(
        db,
        "SELECT entity_id, file_path FROM entities_fts "
        "WHERE entities_fts MATCH 'sym_0' ORDER BY entity_id",
    ) == [(a_ids[0], "a.py"), (c_ids[0], "c.py")]
    _assert_aligned(db)
    _fts_integrity_check(db)


def test_a_delete_of_aligned_rows_verifies_them_without_aligning_again(tmp_path):
    db = tmp_path / "aligned_delete.sqlite"
    conn = sg.connect(db)
    try:
        a_ids = _seed_synthetic_file(conn, "a.py", 2)
        _seed_synthetic_file(conn, "b.py", 2)
        conn.commit()
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        sg._invalidate_file(conn, "b.py")
        conn.set_trace_callback(None)
        conn.commit()
    finally:
        conn.close()

    # Every row is where the key says, so the one delete removes all of b.py's rows: the
    # key stays, nothing is aligned, and the speed-up of the rowid delete is kept.
    assert _alignment_runs(statements) == (0, 0)
    deletes = _fts_deletes(statements)
    assert len(deletes) == 1
    _assert_rowid_lookups(db, deletes)
    assert _rows(
        db, "SELECT rowid, entity_id, file_path FROM entities_fts ORDER BY rowid"
    ) == [(i, i, "a.py") for i in a_ids]
    _assert_aligned(db)
