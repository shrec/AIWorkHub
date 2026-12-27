"""Cheaper refresh storage for the Source Graph (NF-2026-03244, NF-2026-03245).

* The recommendation self-check lives in one small JSON sidecar beside the
  database. Recording it used to copy the whole database, write one meta row
  and replace the live file a second time; now it is one atomic small write
  and the database file is never touched. A sidecar is believed only while its
  ``finished_at`` and ``build_revision`` equal the live generation's; any other
  sidecar, a missing or a corrupt one, falls back to the ``meta`` row an older
  generation still carries.
* ``optimize_fts_if_bloated`` merges the FTS5 index of the private staged
  candidate when it is far larger than the rows it indexes, at most once a day.

It never imports ``source_graph`` (that module imports this one): callers pass
their ``connect``.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from . import platform_io
from . import source_graph_verified as sgverified

# A self-check is a few hundred bytes; anything larger is not ours.
MAX_ROUNDTRIP_BYTES = 256 * 1024
FTS_OPTIMIZED_META_KEY = "fts_optimized_at"
FTS_OPTIMIZE_INTERVAL = timedelta(days=1)
# Optimize when the index blocks exceed this multiple of the indexed text
# (a healthy index measures well under 1x; the observed bloat was about 20x) ...
FTS_BLOAT_RATIO = 4
# ... and are at least this large, so a small index is never worth the merge.
FTS_BLOAT_FLOOR_BYTES = 8 * 1024 * 1024


def roundtrip_path(db_path: Path) -> Path:
    """``.<db name>.roundtrip.json`` beside the database (never a staging name)."""

    db_path = Path(db_path)
    return db_path.with_name(f".{db_path.name}.roundtrip.json")


def write_roundtrip(db_path: Path, payload: dict[str, Any]) -> None:
    """Atomically replace the self-check sidecar; the database is not touched.

    Raises ``OSError`` for an unwritable directory or an oversized payload and
    ``TypeError``/``ValueError`` for one that is not JSON.
    """

    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(raw) > MAX_ROUNDTRIP_BYTES:
        raise OSError(f"recommendation_roundtrip_too_large:{len(raw)}")
    target = roundtrip_path(db_path)
    temporary = target.with_name(f"{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    try:
        temporary.write_bytes(raw)
        platform_io.atomic_replace(temporary, target)
    finally:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)


def _read_sidecar(db_path: Path) -> dict[str, Any] | None:
    try:
        with open(roundtrip_path(db_path), "rb") as handle:
            raw = handle.read(MAX_ROUNDTRIP_BYTES + 1)
        if len(raw) > MAX_ROUNDTRIP_BYTES:
            return None
        return sgverified._json_dict(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None


def resolve_roundtrip(
    db_path: Path, last_build: Any, legacy_meta: Any
) -> dict[str, Any] | None:
    """The self-check for the generation ``last_build`` describes.

    The sidecar when it names exactly that generation, else the ``meta`` row
    (``legacy_meta``, a dict or its JSON) an older generation carries, else
    ``None``. Never raises.
    """

    live = sgverified._json_dict(last_build)
    sidecar = _read_sidecar(db_path) if live is not None else None
    finished_at = live.get("finished_at") if live is not None else None
    if (
        sidecar is not None
        and isinstance(finished_at, str)
        and finished_at
        and sidecar.get("finished_at") == finished_at
        and sidecar.get("build_revision") == live.get("build_revision")
    ):
        return sidecar
    return sgverified._json_dict(legacy_meta)


def with_roundtrip(db_path: Path, rows: dict[str, str]) -> dict[str, str]:
    """Overlay ``rows['recommendation_roundtrip']`` with the resolved self-check."""

    verdict = resolve_roundtrip(db_path, rows.get("last_build"), rows.get("recommendation_roundtrip"))
    if verdict is None:
        rows.pop("recommendation_roundtrip", None)
    else:
        rows["recommendation_roundtrip"] = json.dumps(verdict, ensure_ascii=False, sort_keys=True)
    return rows


def summary_roundtrip(conn: sqlite3.Connection, last_build: Any) -> dict[str, Any] | None:
    """``summary``'s self-check for the connection's own generation."""

    legacy = conn.execute(
        "SELECT value FROM meta WHERE key='recommendation_roundtrip'"
    ).fetchone()
    main = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
    legacy_meta = legacy[0] if legacy else None
    if not main:
        return sgverified._json_dict(legacy_meta)
    return resolve_roundtrip(Path(main), last_build, legacy_meta)


def _recently_optimized(conn: sqlite3.Connection, now: datetime) -> bool:
    row = conn.execute(
        "SELECT value FROM meta WHERE key=?", (FTS_OPTIMIZED_META_KEY,)
    ).fetchone()
    try:
        at = datetime.fromisoformat(str(row[0])) if row else None
    except ValueError:
        return False
    if at is None:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return timedelta(0) <= now - at < FTS_OPTIMIZE_INTERVAL


def fts_is_bloated(conn: sqlite3.Connection) -> bool:
    """Whether the FTS5 blocks are far larger than the text they index.

    Two cheap readings: the summed block lengths (``length`` of a blob does not
    read its overflow pages) against the summed length of the indexed columns.
    """

    data_bytes = int(
        conn.execute("SELECT COALESCE(SUM(LENGTH(block)), 0) FROM entities_fts_data").fetchone()[0]
    )
    if data_bytes < FTS_BLOAT_FLOOR_BYTES:
        return False
    columns = [
        str(row[1]) for row in conn.execute("PRAGMA table_info(entities_fts_content)")
        if str(row[1]).startswith("c")
    ]
    if not columns:
        return False
    text_bytes = int(
        conn.execute(
            "SELECT COALESCE(SUM("
            + " + ".join(f"COALESCE(LENGTH({name}), 0)" for name in columns)
            + "), 0) FROM entities_fts_content"
        ).fetchone()[0]
    )
    return data_bytes > FTS_BLOAT_RATIO * text_bytes


def optimize_fts_if_bloated(
    staging_path: Path,
    report: Any,
    *,
    connect: Callable[..., sqlite3.Connection],
    now: datetime | None = None,
) -> Any:
    """Merge a bloated FTS5 index in the private candidate, at most once a day.

    Returns ``report`` with ``fts_optimized`` set when it merged, or with
    ``fts_optimize_error`` named when it could not; the candidate stays
    publishable either way (the merge is one rolled-back transaction).
    """

    moment = now or datetime.now(timezone.utc)
    try:
        # Read first and read-only: a write open runs the schema script, which
        # would quietly recreate a missing FTS table the probe must still see.
        probe = connect(staging_path, read_only=True)
        try:
            if _recently_optimized(probe, moment) or not fts_is_bloated(probe):
                return report
        finally:
            probe.close()
        conn = connect(staging_path)
        try:
            with conn:
                conn.execute("INSERT INTO entities_fts(entities_fts) VALUES('optimize')")
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (FTS_OPTIMIZED_META_KEY, moment.isoformat()),
                )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 -- optimize is an optimisation, never a refresh failure
        return replace(
            report, fts_optimize_error=f"fts_optimize_failed:{type(exc).__name__}:{exc}"
        )
    return replace(report, fts_optimized=True)
