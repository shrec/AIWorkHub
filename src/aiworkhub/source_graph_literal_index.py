"""Persistent, digest-keyed literal index for repo-wide bodygrep (NF-2026-00863).

A repo-wide bodygrep walks every indexed file under a disk-file and byte cap,
so on a large tree one call stopped long before it reached the file that held
the literal (13160 files, 252 scanned, 0 hits). This index lets one call skip
every file that PROVABLY cannot hold the literal, so only real candidates are
read -- and verified line by line by the unchanged scan.

Shape: one sidecar SQLite file next to the Source Graph database, one row per
file: its stat key ``(mtime_ns, size)``, the sha256 ``digest`` of its bytes and
its ``vocabulary`` -- the sorted, newline-joined distinct word runs
(``[0-9a-z_\\x80-\\xff]+``) of the UTF-8 encoding of ``text.casefold()``.

Soundness. The scan matches ``needle in line.casefold()``. ``str.casefold``
folds code point by code point, so a matching line's fold is a substring of the
whole text's fold, and every word run of the needle lies inside one word run of
the text: it is a substring of the vocabulary. A row may therefore prove absence
only when some needle run is missing from it AND the file's current stat equals
the row's stat. An undecodable file holds no runs, exactly as the scan skips it.
Anything else -- no index, a corrupt or stale-schema index, a missing row, a
changed stat, a needle without word runs -- proves nothing, so the file is read
as before (fail closed: the index can only remove reads, never add a zero).

Refresh is incremental: an unchanged stat is skipped, a changed stat with an
unchanged digest only restamps the row, and only a changed digest is
re-indexed. Large refreshes fan out over a process pool sized from
``os.cpu_count()`` with headroom; results are consumed in input order, so the
written rows are identical to a sequential refresh.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat as stat_module
import time
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from pathlib import Path

from .sqlite_readonly import connect_readonly

# v3: v2 stored a legacy-encoded file (Windows-1251, Latin-1) without its words.
SCHEMA_ID = "aiworkhub.source_graph.literal_index.v3"
INDEX_FILE_SUFFIX = ".literal_index.sqlite"
# A larger file is never indexed: it stays unknown and the scan decides it.
MAX_INDEXED_FILE_BYTES = 8 * 1024 * 1024
WRITE_BATCH_ROWS = 256
# Below this many files to (re)index a process pool costs more than it saves.
PARALLEL_MIN_FILES = 512
PARALLEL_HEADROOM_FRACTION = 0.25
# A probe tests at most this many needle runs (longest first): a subset of the
# runs proves less, never more, so the bound cannot make a probe unsound.
MAX_PROBE_RUNS = 8
BUSY_TIMEOUT_SECONDS = 5.0

STATUS_USED = "used"
STATUS_MISSING = "missing"
STATUS_CORRUPT = "corrupt"
STATUS_STALE_SCHEMA = "stale_schema"
STATUS_UNAVAILABLE = "unavailable"
STATUS_NOT_APPLICABLE = "not_applicable"
STATUS_DISABLED = "disabled"

_WORD_RUN = re.compile(rb"[0-9a-z_\x80-\xff]+")
_CORRUPTION_MARKERS = ("file is not a database", "malformed", "not a database")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS literal_meta(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS literal_files(
    file_path TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    digest TEXT NOT NULL,
    vocabulary BLOB NOT NULL,
    recorded_ns INTEGER NOT NULL
);
"""

# NF-2026-02555: git's racy-stat rule. A stat key (mtime_ns, size) is trusted on
# its own only once the file's mtime lies more than this window before the moment
# the entry was recorded; a same-size rewrite inside the filesystem's mtime
# granularity (FAT's 2 s is the coarsest) can otherwise reproduce the very stat.
RACY_STAT_WINDOW_NS = 2_000_000_000


def stat_is_racy(mtime_ns: int, recorded_ns: int) -> bool:
    """True when an entry recorded at ``recorded_ns`` must not be trusted on stat alone.

    The single definition shared by every stat-keyed reuse site (the bodygrep file
    cache and this index). A future mtime (clock skew) is racy as well.
    """

    return recorded_ns - mtime_ns < RACY_STAT_WINDOW_NS


def index_db_path(graph_db: Path) -> Path:
    """The sidecar literal index beside the Source Graph database ``graph_db``."""

    return graph_db.with_name(graph_db.stem + INDEX_FILE_SUFFIX)


def decode_source_text(raw: bytes) -> str:
    """Decode source bytes: strict UTF-8, else UTF-8 with replacement characters.

    Newlines are ASCII in every encoding this accepts, so line numbers and the
    declaration structure stay exact for a Windows-1251 or Latin-1 file. The
    real encoding is never guessed. Bytes that are not text (a NUL byte in
    content that is not valid UTF-8, e.g. UTF-16) re-raise the strict error.

    The extractors, the bodygrep scan, its regex matchers and this index all read
    a file through this one function: an index that decodes less than the scan
    proves absent what the scan would find.
    """

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        if b"\0" in raw:
            raise
    return raw.decode("utf-8", errors="replace")


def vocabulary(raw: bytes) -> bytes:
    """Sorted, newline-joined distinct word runs of ``raw``'s casefolded text."""

    try:
        text = decode_source_text(raw)
    except UnicodeDecodeError:
        # The scan skips an undecodable file, so it can hold no literal hit.
        return b""
    words = set(_WORD_RUN.findall(text.casefold().encode("utf-8")))
    return b"\n".join(sorted(words))


def needle_runs(needle: str) -> tuple[bytes, ...]:
    """Word runs of the exact (already casefolded) needle the scan tests with.

    The caller passes the very string the scan matches with ``needle in
    line.casefold()``; it is never re-folded here.
    """

    runs = set(_WORD_RUN.findall(needle.encode("utf-8")))
    return tuple(sorted(runs, key=lambda run: (-len(run), run))[:MAX_PROBE_RUNS])


@dataclass(frozen=True, slots=True)
class LiteralProbe:
    """Files proven not to hold one needle, each bound to the stat it was proven at."""

    status: str
    absent: dict[str, tuple[int, int]] = field(default_factory=dict)

    def proves_absent(self, file_path: str, mtime_ns: int, size: int) -> bool:
        return self.absent.get(file_path) == (mtime_ns, size)


def _is_corruption(exc: BaseException) -> bool:
    message = str(exc).casefold()
    return any(marker in message for marker in _CORRUPTION_MARKERS)


def probe(index_db: Path, needle: str) -> LiteralProbe:
    """Return the files the index proves cannot hold ``needle``.

    Never raises for an index problem: a missing, corrupt, stale-schema or
    locked index is named in ``status`` and proves nothing.
    """

    runs = needle_runs(needle)
    if not runs:
        return LiteralProbe(STATUS_NOT_APPLICABLE)
    if not index_db.is_file():
        return LiteralProbe(STATUS_MISSING)
    try:
        conn = _open(index_db, read_only=True)
    except sqlite3.Error as exc:
        return LiteralProbe(STATUS_CORRUPT if _is_corruption(exc) else STATUS_UNAVAILABLE)
    try:
        conn.execute("PRAGMA query_only=1")
        schema = conn.execute(
            "SELECT value FROM literal_meta WHERE key='schema_id'"
        ).fetchone()
        if schema is None or schema[0] != SCHEMA_ID:
            return LiteralProbe(STATUS_STALE_SCHEMA)
        # instr() on two BLOBs is a byte search inside SQLite: no vocabulary
        # is ever copied into Python.
        missing_any = " OR ".join("instr(vocabulary, ?) = 0" for _ in runs)
        # A row recorded racily is not trusted on its stat alone: it proves
        # nothing, so the scan reads the file (NF-2026-02555).
        absent = {
            str(path): (int(mtime_ns), int(size))
            for path, mtime_ns, size, recorded_ns in conn.execute(
                "SELECT file_path, mtime_ns, size, recorded_ns FROM literal_files WHERE "
                + missing_any,
                runs,
            )
            if not stat_is_racy(int(mtime_ns), int(recorded_ns))
        }
    except sqlite3.Error as exc:
        return LiteralProbe(STATUS_CORRUPT if _is_corruption(exc) else STATUS_UNAVAILABLE)
    finally:
        conn.close()
    return LiteralProbe(STATUS_USED, absent)


@dataclass(frozen=True, slots=True)
class RefreshReport:
    """What one refresh did; ``reindexed`` names every file whose digest changed."""

    status: str
    reindexed: tuple[str, ...] = ()
    restamped: tuple[str, ...] = ()
    unchanged: int = 0
    removed: tuple[str, ...] = ()
    unindexed: tuple[str, ...] = ()
    parallelism: str = "sequential"


def worker_count() -> int:
    """Process-pool size: the CPU count less the required headroom, at least 1."""

    cpus = os.cpu_count() or 1
    return max(1, int(cpus * (1.0 - PARALLEL_HEADROOM_FRACTION)))


# NF-2026-02508: entry points of the killable bodygrep regex matcher processes
# driven by ``source_graph_bodygrep_regex._BodygrepRegexPool``. They live in this
# light module so a spawned matcher never pays the Source Graph import. State is
# set once per process by the pool initializer.
_REGEX_MATCHER: dict[str, object] = {}


def regex_matcher_init(
    pattern: str, required: bytes, limit: int, signature_chars: int, ready: object,
) -> None:
    """Matcher process start: compile once, then report ready to the parent."""

    _REGEX_MATCHER["search"] = re.compile(pattern).search
    _REGEX_MATCHER["required"] = required
    _REGEX_MATCHER["limit"] = limit
    _REGEX_MATCHER["signature_chars"] = signature_chars
    ready.put(os.getpid())  # type: ignore[attr-defined]


def regex_match_file(job: tuple[str, int]) -> list[tuple[int, str]]:
    """``(line, signature)`` of the lines of one file the pattern matches.

    Lines are ``str.splitlines()`` of the UTF-8 text -- the exact numbering of
    the literal scan's ``_iter_splitlines`` -- and only lines after
    ``start_after`` count; at most ``limit`` rows (a page never takes more from
    one file). An unreadable or undecodable file holds no lines, exactly as the
    literal scan skips it; a file lacking ``required`` (a literal every match
    holds verbatim) is rejected on its bytes.
    """

    path, start_after = job
    state = _REGEX_MATCHER
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return []
    required = state["required"]
    if required and required not in raw:  # type: ignore[operator]
        return []
    try:
        text = decode_source_text(raw)
    except UnicodeDecodeError:
        return []
    del raw
    search = state["search"]
    limit = int(state["limit"])  # type: ignore[call-overload]
    width = int(state["signature_chars"])  # type: ignore[call-overload]
    found: list[tuple[int, str]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if line_number <= start_after or search(line) is None:  # type: ignore[operator]
            continue
        found.append((line_number, line.strip()[:width]))
        if len(found) >= limit:
            break
    return found


def _index_one(item: tuple[str, str]) -> tuple[int, int, str, bytes | None, int] | None:
    """Index one file: ``(mtime_ns, size, digest, vocabulary or None, recorded_ns)``.

    ``recorded_ns`` is taken before the first stat, so a stat that is racy against
    it is racy against every later moment too (see :func:`stat_is_racy`).

    ``vocabulary`` is None when the digest equals ``old_digest`` (restamp only).
    None as a whole means the file could not be read consistently: it stays
    unindexed and the scan reads it.
    """

    absolute, old_digest = item
    path = Path(absolute)
    recorded_ns = time.time_ns()
    try:
        before = path.stat()
        raw = path.read_bytes()
        after = path.stat()
    except OSError:
        return None
    if (
        (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size)
        or len(raw) != after.st_size
    ):
        return None
    digest = hashlib.sha256(raw).hexdigest()
    if digest == old_digest:
        return after.st_mtime_ns, after.st_size, digest, None, recorded_ns
    return after.st_mtime_ns, after.st_size, digest, vocabulary(raw), recorded_ns


def _iter_indexed(
    items: Sequence[tuple[str, str]], parallelism: list[str],
) -> Iterator[tuple[int, int, str, bytes | None, int] | None]:
    """Yield ``_index_one`` results in input order, in parallel when it pays."""

    done = 0
    workers = worker_count()
    if len(items) >= PARALLEL_MIN_FILES and workers > 1:
        chunksize = max(1, len(items) // (workers * 8))
        # Recorded before the first result: a consumer that stops pulling once
        # it has every row never resumes this generator past its last yield.
        parallelism.append(f"process_pool:{workers}")
        try:
            with ProcessPoolExecutor(max_workers=workers) as pool:
                for result in pool.map(_index_one, items, chunksize=chunksize):
                    done += 1
                    yield result
            return
        except (OSError, BrokenProcessPool, RuntimeError) as exc:
            # Named, not silent: the rest is indexed sequentially, same rows.
            parallelism[-1] = f"sequential_fallback:{type(exc).__name__}"
    else:
        parallelism.append("sequential")
    for item in items[done:]:
        yield _index_one(item)


def _discard(index_db: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(str(index_db) + suffix).unlink(missing_ok=True)


def _open(index_db: Path, *, read_only: bool) -> sqlite3.Connection:
    """The one place this module opens its sidecar, via the sanctioned helpers.

    Reads go through :func:`sqlite_readonly.connect_readonly` (``mode=ro`` URI
    plus ``query_only``); writes through :func:`source_graph.connect` (busy
    timeout and the rollback journal the graph database uses, so a read-only
    worker sandbox never has to create a ``-shm`` to read the index). The
    writer import is lazy: ``source_graph`` imports this module at load time.
    """

    if read_only:
        return connect_readonly(index_db, timeout=BUSY_TIMEOUT_SECONDS)
    from . import source_graph as _sg

    return _sg.connect(index_db, read_only=False)


def _is_corrupt_file(index_db: Path) -> bool:
    """True when an existing index file is provably not a usable SQLite database."""

    if not index_db.is_file():
        return False
    try:
        conn = _open(index_db, read_only=True)
    except sqlite3.Error as exc:
        return _is_corruption(exc)
    try:
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.Error as exc:
        return _is_corruption(exc)
    finally:
        conn.close()
    return False


def _open_writer(index_db: Path) -> sqlite3.Connection:
    index_db.parent.mkdir(parents=True, exist_ok=True)
    conn = _open(index_db, read_only=False)
    try:
        conn.executescript(_SCHEMA)
        schema = conn.execute(
            "SELECT value FROM literal_meta WHERE key='schema_id'"
        ).fetchone()
        if schema is None or schema[0] != SCHEMA_ID:
            # A prior schema's table may lack a column: drop it, never reuse rows.
            conn.execute("DROP TABLE IF EXISTS literal_files")
            conn.executescript(_SCHEMA)
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO literal_meta(key, value) VALUES('schema_id', ?)",
                    (SCHEMA_ID,),
                )
    except BaseException:
        conn.close()
        raise
    return conn


def refresh(index_db: Path, repo_root: Path, paths: Iterable[str]) -> RefreshReport:
    """Bring the index in line with ``paths`` (repo-relative, POSIX).

    Rows of paths no longer listed are removed. A corrupt index file is
    discarded and rebuilt; when even that fails the report names the cause and
    the index simply stays unused (every query falls back to the full scan).
    """

    from .source_graph import SourceGraphError

    root = repo_root.resolve()
    wanted = sorted(set(paths))
    status = "refreshed"
    if _is_corrupt_file(index_db):
        # Detected through a reader that is closed again before the discard, so
        # no connection still holds the file open (Windows refuses the unlink).
        try:
            _discard(index_db)
        except OSError as exc:
            return RefreshReport(
                f"{STATUS_CORRUPT}:rebuild_failed:{type(exc).__name__}:{exc}"
            )
        status = "rebuilt_after_corruption"
    try:
        conn = _open_writer(index_db)
    except SourceGraphError as exc:
        return RefreshReport(f"{STATUS_UNAVAILABLE}:{type(exc).__name__}:{exc}")
    except sqlite3.Error as exc:
        if not _is_corruption(exc):
            return RefreshReport(f"{STATUS_UNAVAILABLE}:{type(exc).__name__}:{exc}")
        try:
            _discard(index_db)
            conn = _open_writer(index_db)
        except (OSError, sqlite3.Error, SourceGraphError) as rebuild_exc:
            return RefreshReport(
                f"{STATUS_CORRUPT}:rebuild_failed:{type(rebuild_exc).__name__}:{rebuild_exc}"
            )
        status = "rebuilt_after_corruption"
    try:
        return _refresh_rows(conn, root, wanted, status)
    except sqlite3.Error as exc:
        return RefreshReport(f"{STATUS_UNAVAILABLE}:{type(exc).__name__}:{exc}")
    finally:
        conn.close()


def _refresh_rows(
    conn: sqlite3.Connection, root: Path, wanted: list[str], status: str,
) -> RefreshReport:
    existing: dict[str, tuple[int, int, str, int]] = {
        str(path): (int(mtime_ns), int(size), str(digest), int(recorded_ns))
        for path, mtime_ns, size, digest, recorded_ns in conn.execute(
            "SELECT file_path, mtime_ns, size, digest, recorded_ns FROM literal_files"
        )
    }
    work_paths: list[str] = []
    work_items: list[tuple[str, str]] = []
    # Rows whose stat still matches but was recorded racily: re-read, not trusted.
    reverified: set[str] = set()
    unchanged = 0
    dropped: list[str] = []
    unindexed: list[str] = []
    for relative in wanted:
        old = existing.get(relative)
        try:
            file_stat = (root / relative).stat()
        except OSError:
            if old is not None:
                dropped.append(relative)
            continue
        if old is not None and (old[0], old[1]) == (file_stat.st_mtime_ns, file_stat.st_size):
            if not stat_is_racy(old[0], old[3]):
                unchanged += 1
                continue
            reverified.add(relative)
        if (
            not stat_module.S_ISREG(file_stat.st_mode)
            or file_stat.st_size > MAX_INDEXED_FILE_BYTES
        ):
            unindexed.append(relative)
            if old is not None:
                dropped.append(relative)
            continue
        candidate = (root / relative).resolve()
        if not candidate.is_relative_to(root):
            unindexed.append(relative)
            if old is not None:
                dropped.append(relative)
            continue
        work_paths.append(relative)
        work_items.append((str(candidate), old[2] if old is not None else ""))
    wanted_set = set(wanted)
    removed = sorted({*dropped, *(path for path in existing if path not in wanted_set)})

    reindexed: list[str] = []
    restamped: list[str] = []
    upserts: list[tuple[str, int, int, str, bytes, int]] = []
    stamps: list[tuple[int, int, int, str]] = []
    parallelism: list[str] = []

    def flush() -> None:
        if not upserts and not stamps:
            return
        with conn:
            if upserts:
                conn.executemany(
                    "INSERT OR REPLACE INTO literal_files"
                    "(file_path, mtime_ns, size, digest, vocabulary, recorded_ns)"
                    " VALUES(?,?,?,?,?,?)",
                    upserts,
                )
            if stamps:
                conn.executemany(
                    "UPDATE literal_files SET mtime_ns=?, size=?, recorded_ns=?"
                    " WHERE file_path=?",
                    stamps,
                )
        upserts.clear()
        stamps.clear()

    results = _iter_indexed(work_items, parallelism)
    try:
        for relative, result in zip(work_paths, results):
            if result is None:
                unindexed.append(relative)
                if relative in existing and relative not in removed:
                    removed.append(relative)
                continue
            mtime_ns, size, digest, words, recorded_ns = result
            if words is None:
                if relative in reverified:
                    # A racy row proven by content: same file, now only settled.
                    unchanged += 1
                else:
                    restamped.append(relative)
                stamps.append((mtime_ns, size, recorded_ns, relative))
            else:
                reindexed.append(relative)
                upserts.append((relative, mtime_ns, size, digest, words, recorded_ns))
            if len(upserts) + len(stamps) >= WRITE_BATCH_ROWS:
                flush()
    finally:
        # Shuts the process pool down now, not whenever the generator is collected.
        results.close()
    flush()
    if removed:
        with conn:
            conn.executemany(
                "DELETE FROM literal_files WHERE file_path=?",
                [(path,) for path in removed],
            )
    return RefreshReport(
        status,
        reindexed=tuple(reindexed),
        restamped=tuple(restamped),
        unchanged=unchanged,
        removed=tuple(sorted(removed)),
        unindexed=tuple(sorted(unindexed)),
        parallelism=parallelism[0] if parallelism else "sequential",
    )


def dump_rows(index_db: Path) -> list[tuple[str, str, bytes]]:
    """``(file_path, digest, vocabulary)`` rows in path order (diagnostics, tests)."""

    conn = _open(index_db, read_only=True)
    try:
        return [
            (str(path), str(digest), bytes(words))
            for path, digest, words in conn.execute(
                "SELECT file_path, digest, vocabulary FROM literal_files ORDER BY file_path"
            )
        ]
    finally:
        conn.close()
