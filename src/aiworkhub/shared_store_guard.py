"""Shared-store regression guard: a tracked store never silently loses rows again.

On 2026-11-26 the four skip-worktree tracked stores (needfix, roadmap, memory, kb)
were overwritten with their last committed blobs, two months old, and nothing noticed.
This module is the one definition of "a store went backwards":

* ``measure`` reads one store read-only: row count, highest id, newest update.
* ``snapshot`` copies every existing store through the sqlite backup API into
  ``.aiworkhub/runtime/store_snapshots/<UTC stamp>/`` beside a ``sentinel.json`` holding
  those measures, and keeps the newest ``KEEP_SNAPSHOTS`` such directories.
* ``check`` compares the live stores with the newest sentinel. A store whose row count
  dropped, whose highest id dropped, that vanished or that cannot be read is a
  regression; with no sentinel the state is ``no_sample``, never ``healthy``.
* ``restore`` copies a snapshot copy back over a regressed live store through the backup
  API. Nothing here checks a store out of git, and nothing deletes a live store.
* ``needfix_id_floor`` is the highest NeedFix number ever recorded (seeded once from the
  ``Resolves: NF-YYYY-NNNNN`` trailers of ``git log``), which the id allocator never
  returns at or below, so a store that went backwards cannot reuse a released id.

Stdlib only; the stores are opened ``mode=ro`` except by ``restore``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import sqlite_readonly
from .platform_io import atomic_replace

SCHEMA_ID = "aiworkhub.shared_store_guard.v1"

SHARED_STORES: tuple[str, ...] = (
    ".aiworkhub/tasking/needfix.sqlite",
    ".aiworkhub/tasking/roadmap.sqlite",
    ".aiworkhub/memory/memory.sqlite",
    ".aiworkhub/kb/knowledge.sqlite",
)
NEEDFIX_STORE = SHARED_STORES[0]
SNAPSHOT_ROOT_PARTS: tuple[str, ...] = (".aiworkhub", "runtime", "store_snapshots")
SENTINEL_NAME = "sentinel.json"
KEEP_SNAPSHOTS = 5
GIT_LOG_TIMEOUT_SECONDS = 120.0
SQLITE_TIMEOUT_SECONDS = 10.0

STATE_HEALTHY = "healthy"
STATE_REGRESSED = "regressed"
STATE_NO_SAMPLE = "no_sample"

REASON_ROWS = "rows_dropped"
REASON_MAX_ID = "max_id_dropped"
REASON_VANISHED = "vanished"
REASON_UNREADABLE = "unreadable"
# A transient lock or a corrupt file is not evidence of what the store held, so it is
# reported and fails the cut but is never overwritten from a snapshot on its own.
RESTORABLE_REASONS = frozenset({REASON_ROWS, REASON_MAX_ID, REASON_VANISHED})

# The primary table of each store by file name, in the order tried. The needfix and
# roadmap names are their stores' own; a store whose table is none of these measures its
# largest user table that has an ``id`` column (_fallback_table), and the sentinel records
# the table it measured so a later check measures the same one.
PRIMARY_TABLES: dict[str, tuple[str, ...]] = {
    "needfix.sqlite": ("needfix",),
    "roadmap.sqlite": ("roadmap_items",),
    "memory.sqlite": ("memories", "memory_items", "memory_entries", "memory"),
    "knowledge.sqlite": ("kb_entries", "kb_items", "knowledge_items", "knowledge", "documents"),
}
_AUXILIARY_TABLE = re.compile(r"(_fts|_events|_meta|_history|_audit)", re.IGNORECASE)

NF_ID = re.compile(r"NF-(\d{4})-(\d{5})")
_RESOLVES_LINE = re.compile(r"^\s*Resolves:\s*(.*)$", re.IGNORECASE | re.MULTILINE)
_SNAPSHOT_NAME = re.compile(r"^\d{8}T\d{12}Z$")

GitLogReader = Callable[[Path], "str | None"]


# -- measuring ---------------------------------------------------------------


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite_readonly.connect_readonly(path, timeout=SQLITE_TIMEOUT_SECONDS)


def id_key(value: object) -> tuple[tuple[int, ...], str]:
    """A total order over ids: their digit runs numerically (NF-2026-00986 is 2026, 986)."""

    text = str(value)
    return (tuple(int(run) for run in re.findall(r"\d+", text)), text)


def _tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name"
    ).fetchall()
    return [str(row[0]) for row in rows]


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in conn.execute(f"PRAGMA table_info({_quote(table)})")]


def _fallback_table(conn: sqlite3.Connection, tables: Sequence[str]) -> str | None:
    best: tuple[int, str] | None = None
    for name in tables:
        if _AUXILIARY_TABLE.search(name) or "id" not in _columns(conn, name):
            continue
        count = int(conn.execute(f"SELECT COUNT(*) FROM {_quote(name)}").fetchone()[0])
        if best is None or (count, name) > best:
            best = (count, name)
    return None if best is None else best[1]


def _absent() -> dict[str, Any]:
    return {"exists": False, "table": None, "row_count": 0, "max_id": None, "max_updated_at": None}


def measure(path: str | Path, table: str | None = None) -> dict[str, Any]:
    """``{exists, table, row_count, max_id, max_updated_at}`` of one store, read-only.

    ``table`` names the table to measure (a sentinel's); without it the primary table of
    the store's file name. A store that exists but cannot be read, or holds no primary
    table, answers ``error`` as well: an unreadable store is never reported as empty.
    """

    store = Path(path)
    if not store.is_file():
        return _absent()
    result: dict[str, Any] = {**_absent(), "exists": True}
    try:
        with contextlib.closing(_connect_ro(store)) as conn:
            tables = _tables(conn)
            chosen = table if table in tables else None
            if chosen is None and table is None:
                chosen = next((n for n in PRIMARY_TABLES.get(store.name, ()) if n in tables), None)
                chosen = chosen or _fallback_table(conn, tables)
            if chosen is None:
                result["error"] = "primary_table_missing"
                return result
            columns = _columns(conn, chosen)
            result["table"] = chosen
            result["row_count"] = int(
                conn.execute(f"SELECT COUNT(*) FROM {_quote(chosen)}").fetchone()[0]
            )
            if "id" in columns:
                ids = (row[0] for row in conn.execute(f"SELECT id FROM {_quote(chosen)}"))
                newest = max((id_key(value) for value in ids if value is not None), default=None)
                result["max_id"] = None if newest is None else newest[1]
            if "updated_at" in columns:
                newest_update = conn.execute(
                    f"SELECT MAX(updated_at) FROM {_quote(chosen)}"
                ).fetchone()[0]
                result["max_updated_at"] = None if newest_update is None else str(newest_update)
    except sqlite3.Error as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


# -- snapshot directories ----------------------------------------------------


def snapshot_root(repo_root: str | Path) -> Path:
    return Path(repo_root).joinpath(*SNAPSHOT_ROOT_PARTS)


def _snapshot_dirs(repo_root: str | Path) -> list[Path]:
    """Every snapshot directory, oldest first (the stamp sorts as time does)."""

    root = snapshot_root(repo_root)
    if not root.is_dir():
        return []
    return sorted(
        (entry for entry in root.iterdir() if entry.is_dir() and _SNAPSHOT_NAME.match(entry.name)),
        key=lambda entry: entry.name,
    )


def _read_sentinel(directory: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads((directory / SENTINEL_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict) or not isinstance(loaded.get("stores"), dict):
        return None
    return loaded


def latest_snapshot(repo_root: str | Path) -> tuple[Path, dict[str, Any]] | None:
    """The newest snapshot directory with a readable sentinel, and that sentinel."""

    for directory in reversed(_snapshot_dirs(repo_root)):
        sentinel = _read_sentinel(directory)
        if sentinel is not None:
            return directory, sentinel
    return None


def _backup(source: Path, destination: Path) -> None:
    """Copy one sqlite database through the backup API (a consistent copy of a live WAL store)."""

    destination.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(_connect_ro(source)) as src:
        with contextlib.closing(
            sqlite3.connect(str(destination), timeout=SQLITE_TIMEOUT_SECONDS)
        ) as dst:
            src.backup(dst)


def _copy_path(directory: Path, relative: str) -> Path:
    return directory / Path(relative).name


# -- the NeedFix id floor ----------------------------------------------------


def _git_log_bodies(repo_root: Path) -> str | None:
    """``git log --format=%B`` of the repository, or None when it cannot be read."""

    if not (repo_root / ".git").exists():
        return None
    try:
        done = subprocess.run(
            ["git", "log", "--format=%B"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_LOG_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _raise_floor(floors: dict[str, int], year: str, number: int) -> None:
    if number > floors.get(year, 0):
        floors[year] = number


def floors_from_log(text: str) -> dict[str, int]:
    """The highest NF number per year named by a ``Resolves:`` trailer line of ``text``."""

    floors: dict[str, int] = {}
    for line in _RESOLVES_LINE.findall(text):
        for year, number in NF_ID.findall(line):
            _raise_floor(floors, year, int(number))
    return floors


def _merge_floors(into: dict[str, int], other: Mapping[str, Any]) -> None:
    for year, number in other.items():
        if isinstance(number, int) and not isinstance(number, bool):
            _raise_floor(into, str(year), number)


def needfix_id_floor(repo_root: str | Path, year: int | str | None = None) -> int:
    """The highest NeedFix number recorded for ``year`` (default: this UTC year); 0 if none.

    Read from the retained sentinels only (at most KEEP_SNAPSHOTS small json files), so
    the id allocator can call it once per allocation.
    """

    wanted = str(year if year is not None else datetime.now(timezone.utc).year)
    floors: dict[str, int] = {}
    for directory in _snapshot_dirs(repo_root):
        sentinel = _read_sentinel(directory)
        if sentinel is not None and isinstance(sentinel.get("needfix_id_floors"), dict):
            _merge_floors(floors, sentinel["needfix_id_floors"])
    return floors.get(wanted, 0)


def _carried_floors(repo_root: Path) -> tuple[dict[str, int], bool]:
    floors: dict[str, int] = {}
    seeded = False
    for directory in _snapshot_dirs(repo_root):
        sentinel = _read_sentinel(directory)
        if sentinel is None:
            continue
        if isinstance(sentinel.get("needfix_id_floors"), dict):
            _merge_floors(floors, sentinel["needfix_id_floors"])
        seeded = seeded or sentinel.get("floor_seeded") is True
    return floors, seeded


# -- snapshot / check / restore ----------------------------------------------


def _prune(repo_root: Path) -> list[str]:
    """Delete the snapshot directories older than the newest KEEP_SNAPSHOTS; their names."""

    directories = _snapshot_dirs(repo_root)
    stale = directories[: max(0, len(directories) - KEEP_SNAPSHOTS)]
    for directory in stale:
        shutil.rmtree(directory, ignore_errors=True)
    return [directory.name for directory in stale]


def snapshot(
    repo_root: str | Path,
    *,
    now: datetime | None = None,
    git_log: GitLogReader | None = None,
    accept_regression: bool = False,
) -> dict[str, Any]:
    """Copy every existing shared store and write the sentinel; keep the newest five.

    A live store that already regressed against the newest sentinel is not blessed as the
    new baseline: the answer is ``state: refused`` with ``check``'s regressions and
    nothing is written, unless ``accept_regression`` says the drop is intended. ``git_log``
    reads the commit bodies the floor is seeded from, until a sentinel records one seeded.
    """

    root = Path(repo_root)
    prior = check(root)
    if prior["state"] == STATE_REGRESSED and not accept_regression:
        return {"state": "refused", "snapshot": None, "regressions": prior["regressions"]}
    moment = now or datetime.now(timezone.utc)
    directory = snapshot_root(root) / moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    directory.mkdir(parents=True, exist_ok=False)
    try:
        stores: dict[str, dict[str, Any]] = {}
        for relative in SHARED_STORES:
            live = root / relative
            if not live.is_file():
                stores[relative] = _absent()
                continue
            copy = _copy_path(directory, relative)
            _backup(live, copy)
            stores[relative] = measure(copy)
        floors, seeded = _carried_floors(root)
        source = "carried" if seeded else "unavailable"
        if not seeded:
            text = (git_log or _git_log_bodies)(root)
            if text is not None:
                _merge_floors(floors, floors_from_log(text))
                seeded, source = True, "git_log"
        newest = stores[NEEDFIX_STORE].get("max_id")
        found = NF_ID.fullmatch(str(newest)) if newest else None
        if found is not None:
            _raise_floor(floors, found.group(1), int(found.group(2)))
        sentinel = {
            "schema_id": SCHEMA_ID,
            "created_at": moment.astimezone(timezone.utc).isoformat(),
            "stores": stores,
            "needfix_id_floors": floors,
            "floor_seeded": seeded,
            "floor_source": source,
        }
        partial = directory / f"{SENTINEL_NAME}.tmp"
        partial.write_text(json.dumps(sentinel, indent=2, sort_keys=True), encoding="utf-8")
        atomic_replace(partial, directory / SENTINEL_NAME)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)  # only the directory this call just made
        raise
    return {
        "state": "ok",
        "snapshot": directory.name,
        "path": str(directory),
        "stores": stores,
        "needfix_id_floors": floors,
        "floor_source": source,
        "pruned": _prune(root),
        "regressions": [],
    }


def _reasons(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    if not before.get("exists"):
        return []
    if not after.get("exists"):
        return [REASON_VANISHED]
    if after.get("error"):
        return [REASON_UNREADABLE]
    reasons: list[str] = []
    if int(after.get("row_count") or 0) < int(before.get("row_count") or 0):
        reasons.append(REASON_ROWS)
    if before.get("max_id") is not None and (
        after.get("max_id") is None or id_key(after["max_id"]) < id_key(before["max_id"])
    ):
        reasons.append(REASON_MAX_ID)
    return reasons


def check(repo_root: str | Path) -> dict[str, Any]:
    """The live stores against the newest sentinel: ``state`` healthy, regressed or no_sample.

    ``stores`` has one row per shared store (before, after, reasons) and ``regressions``
    the rows with a reason; an empty list with state healthy means nothing went backwards.
    """

    root = Path(repo_root)
    newest = latest_snapshot(root)
    if newest is None:
        return {"state": STATE_NO_SAMPLE, "snapshot": None, "stores": [], "regressions": []}
    directory, sentinel = newest
    rows: list[dict[str, Any]] = []
    regressions: list[dict[str, Any]] = []
    for relative in SHARED_STORES:
        before = sentinel["stores"].get(relative)
        if not isinstance(before, dict):
            continue
        after = measure(root / relative, table=before.get("table"))
        reasons = _reasons(before, after)
        row = {"path": relative, "before": before, "after": after, "reasons": reasons}
        rows.append(row)
        if reasons:
            regressions.append(
                {
                    "path": relative,
                    "reasons": reasons,
                    "before_rows": before.get("row_count"),
                    "after_rows": after.get("row_count"),
                    "before_max_id": before.get("max_id"),
                    "after_max_id": after.get("max_id"),
                    "restorable": all(reason in RESTORABLE_REASONS for reason in reasons),
                    "snapshot": directory.name,
                }
            )
    state = STATE_REGRESSED if regressions else STATE_HEALTHY
    return {"state": state, "snapshot": directory.name, "stores": rows, "regressions": regressions}


def describe(regression: Mapping[str, Any]) -> str:
    """One line naming a regressed store with its before and after counts."""

    return (
        f"{regression['path']} ({'+'.join(regression['reasons'])}): "
        f"rows {regression['before_rows']} -> {regression['after_rows']}, "
        f"max id {regression['before_max_id']} -> {regression['after_max_id']}"
    )


def restore(
    repo_root: str | Path, snapshot_dir: str | Path, paths: Sequence[str]
) -> list[dict[str, Any]]:
    """Copy each named store's snapshot copy back over the live store (sqlite backup API).

    ``paths`` are SHARED_STORES entries. Each answer is ``{path, restored, after[, error]}``
    where ``after`` is the live store measured again; a failure is reported, not raised, so
    the other stores are still restored. Never a git checkout and never a delete.
    """

    root, directory = Path(repo_root), Path(snapshot_dir)
    results: list[dict[str, Any]] = []
    for relative in paths:
        if relative not in SHARED_STORES:
            raise ValueError(f"{relative!r} is not a shared store: {', '.join(SHARED_STORES)}")
        live, copy = root / relative, _copy_path(directory, relative)
        entry: dict[str, Any] = {"path": relative, "restored": False}
        try:
            if not copy.is_file():
                raise FileNotFoundError(f"the snapshot holds no copy of {relative}")
            _backup(copy, live)
            entry["restored"] = True
        except (OSError, sqlite3.Error) as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
        entry["after"] = measure(live)
        results.append(entry)
    return results
