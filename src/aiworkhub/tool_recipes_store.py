"""Durable, repository-native persistence for tool recipe manifests.

``tool_recipes`` owns a complete, tested description and validation layer --
typed manifests, fail-closed parameter validation, deterministic argv
rendering, discovery, cache eligibility and invocation receipts -- but it had
no way to keep a manifest between two calls. Nothing could register a recipe,
so the dashboard's Tool Recipes panel constructed ``RecipeRegistry(())`` on
every refresh and then reported that the registry was empty: the emptiness was
an artifact of the caller, not a fact about the repository.

This module is that missing durable layer. It follows the same
repository-native SQLite shape as ``skill_registry_store``, which closed
exactly this gap for skills, and deliberately does not invent a second storage
idiom:

* Canonical, additive schema: :func:`ensure_schema` only ever issues
  ``CREATE TABLE IF NOT EXISTS`` / ``CREATE ... INDEX IF NOT EXISTS``, so
  opening an older database never rewrites or drops an existing row.
* Exact-identity, immutable rows: ``(recipe_id, version)`` is the primary key,
  so a version once written can never be overwritten; two versions of one
  recipe both persist side by side.
* A digest that can never be rebound: the manifest digest carries a ``UNIQUE``
  index, so the same digest can never be bound to a second id/version.
* Fail-closed reads: a stored manifest whose recomputed digest does not match
  its persisted digest is rejected on read and never silently repaired.
* Bounded reads: a load can never materialize an unbounded registry.
* Reads route through :func:`sqlite_readonly.connect_readonly` (percent-encoded
  ``mode=ro`` URI plus ``PRAGMA query_only=ON``) and never create the database.

One digest, not two. ``skill_registry_store`` needs a second ``state_digest``
because a skill record carries runtime authorization state (evidence,
lifecycle, counters) that ``skill_digest`` does not cover, so a tamper confined
to that state would go unseen. A :class:`~aiworkhub.tool_recipes.Recipe` has no
runtime state at all -- it is entirely content, and ``recipe_digest`` hashes
every persisted field -- so one digest already spans the whole payload and a
second would hash the same bytes twice. As there, the digest lives in the SAME
row as the payload it covers and is unkeyed, so it is DETECTION, not
authentication: it catches accidental corruption, a truncated or partial write
and naive hand-editing of a single column, and it does NOT resist an adversary
who can already write the row -- such a writer recomputes the digest and both
checks pass. No keyed MAC is added, because the key would have to live in the
same repository as the data.

Manifests are persisted through the library's own canonical form
(``tool_recipes.recipe_payload`` / ``tool_recipes.recipe_from_mapping``), so a
manifest read off disk is validated exactly as strictly as one written in
Python, and round-trips with its digest unchanged.

This module persists manifests and the receipts of invocations something ELSE
ran; it never runs anything itself. ``tool_recipes`` deliberately contains no
execution engine, and neither durable storage nor a receipts table adds one:
nothing here spawns a subprocess, opens a socket, or renders an argv vector for
execution. ``recipe_runner`` is the one module that executes, and it hands the
receipt it measured to :func:`put_receipt`.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import tool_recipes
from .roadmap_store import connect_store_db, connect_store_readonly
from .sqlite_readonly import connect_readonly
from .tool_recipes import InvocationReceipt, Recipe, RecipeRegistry

SCHEMA_ID = "aiworkhub.tool_recipes_store.v1"
RECEIPT_SCHEMA_ID = "aiworkhub.tool_recipe_receipts.v1"
TOOL_RECIPES_DB_REL = (".aiworkhub", "tasking", "tool_recipes.sqlite")

# Bounded reads: never materialize an unbounded registry from disk.
MAX_LOAD_LIMIT = 1000
DEFAULT_LOAD_LIMIT = MAX_LOAD_LIMIT

# Receipts are runtime evidence, not content: many accumulate per manifest, so
# they carry their own tighter read bound.  Nothing prunes them here -- a read
# is bounded, the table is not truncated behind the caller's back.
MAX_RECEIPT_LOAD_LIMIT = 500
DEFAULT_RECEIPT_LOAD_LIMIT = 50

# Usage aggregation is grouped per manifest, so its bound is a number of
# RECIPES rather than a number of receipts: the whole point is to answer for
# every registered recipe at once, including the ones nobody has ever run.
#
# Deliberately the SAME ceiling as the manifest read. A lower one would silently
# understate ``used_count`` on a store whose used recipes outnumbered it -- the
# caller would compare a full registry against a truncated usage list and report
# recipes as unused because the aggregation stopped, not because nobody ran
# them. Two bounds on one join must agree, or the join reports the bound.
MAX_USAGE_LIMIT = MAX_LOAD_LIMIT
DEFAULT_USAGE_LIMIT = 200


class ToolRecipeStoreError(Exception):
    """Base error for the durable tool recipe store."""


class ToolRecipeStoreConflictError(ToolRecipeStoreError):
    """An immutable-identity or digest-rebinding write was rejected."""


class ToolRecipeStoreIntegrityError(ToolRecipeStoreError):
    """A stored manifest's digest does not match its recomputed digest."""


class ToolRecipeStoreUnsupportedError(ToolRecipeStoreError):
    """The engine cannot answer a query this store needs (missing JSON1)."""


class ToolRecipeStoreNotFoundError(ToolRecipeStoreError):
    """A retirement named a ``(recipe_id, version)`` that is not live in the store."""


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tool_recipes (
    recipe_id TEXT NOT NULL,
    version TEXT NOT NULL,
    digest TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (recipe_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_tool_recipes_digest
    ON tool_recipes(digest);
CREATE TABLE IF NOT EXISTS tool_recipe_receipts (
    receipt_digest TEXT NOT NULL PRIMARY KEY,
    recipe_id TEXT NOT NULL,
    version TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tool_recipe_receipts_created
    ON tool_recipe_receipts(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tool_recipe_receipts_recipe
    ON tool_recipe_receipts(recipe_id, version);
CREATE TABLE IF NOT EXISTS recipe_proposals (
    template_digest TEXT NOT NULL PRIMARY KEY,
    recipe_id TEXT NOT NULL,
    version TEXT NOT NULL,
    draft_json TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recipe_proposals_status
    ON recipe_proposals(status);
CREATE TABLE IF NOT EXISTS tool_recipe_retirements (
    recipe_id TEXT NOT NULL,
    version TEXT NOT NULL,
    digest TEXT NOT NULL,
    retired_at TEXT NOT NULL,
    actor TEXT NOT NULL,
    PRIMARY KEY (recipe_id, version)
);
CREATE TABLE IF NOT EXISTS tool_recipe_pipelines (
    pipeline_id TEXT NOT NULL,
    version TEXT NOT NULL,
    digest TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (pipeline_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_tool_recipe_pipelines_digest
    ON tool_recipe_pipelines(digest);
CREATE TABLE IF NOT EXISTS tool_recipe_pipeline_receipts (
    receipt_digest TEXT NOT NULL PRIMARY KEY,
    pipeline_id TEXT NOT NULL,
    version TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

# NF-2026-01016: a retired ``(recipe_id, version)`` keeps its ``tool_recipes``
# row (so the primary key still refuses re-registering it -- versions stay
# immutable) and its receipts; readers skip it. An older database that predates
# the retirements table is read with the unfiltered query, never as empty.
_RETIREMENTS_TABLE = "tool_recipe_retirements"
_NOT_RETIRED_SQL = (
    "NOT EXISTS (SELECT 1 FROM tool_recipe_retirements r "
    "WHERE r.recipe_id=tool_recipes.recipe_id AND r.version=tool_recipes.version)"
)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db_path(repo_root: str | Path) -> Path:
    return Path(repo_root).joinpath(*TOOL_RECIPES_DB_REL)


def _connect(repo_root: str | Path) -> sqlite3.Connection:
    """Open the canonical recipe database read-write, creating it if absent."""
    return connect_store_db(_db_path(repo_root))


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the tool_recipes table and digest index if they do not exist.

    Additive only: existing rows are never rewritten, so an older database is
    upgraded in place without data loss.
    """
    conn.executescript(_SCHEMA_SQL)


def initialize_repository(repo_root: str | Path) -> dict[str, Any]:
    """Idempotently ensure the canonical recipe store exists for ``repo_root``."""
    conn = _connect(repo_root)
    try:
        ensure_schema(conn)
        count = int(conn.execute("SELECT COUNT(*) FROM tool_recipes").fetchone()[0])
        return {
            "schema_id": SCHEMA_ID,
            "initialized": True,
            "db_path": str(_db_path(repo_root)),
            "existing_count": count,
        }
    finally:
        conn.close()


def _canonical_payload_json(recipe: Recipe) -> str:
    """Return the canonical, sorted JSON payload bytes for one manifest.

    This is the exact serialization :func:`tool_recipes.recipe_digest` hashes,
    so the stored bytes and the stored digest can never disagree about which
    canonical form they describe.
    """
    return tool_recipes.canonical_json(tool_recipes.recipe_payload(recipe))


def _serialize(recipe: Recipe) -> tuple[str, str, str, str]:
    """Return ``(recipe_id, version, digest, payload_json)``.

    The digest is computed from the manifest as it will be reconstructed from
    the persisted JSON, so the write-time digest and every later read-time
    digest derive from the exact same canonical bytes.
    """
    if not isinstance(recipe, Recipe):
        raise ToolRecipeStoreError("put_recipe requires a tool_recipes.Recipe")
    payload_json = _canonical_payload_json(recipe)
    reconstructed = tool_recipes.recipe_from_mapping(json.loads(payload_json))
    return (
        reconstructed.id,
        reconstructed.version,
        tool_recipes.recipe_digest(reconstructed),
        payload_json,
    )


def _row_to_recipe(row: sqlite3.Row) -> Recipe:
    """Reconstruct and verify one persisted row, failing closed on tampering.

    Reconstruction runs the ordinary manifest constructors, so a payload that
    would produce an unsafe literal, a non-literal executable or an unknown
    argv slot raises :class:`~aiworkhub.tool_recipes.RecipeError` rather than
    yielding a Recipe. The digest check then rejects a payload that was edited
    without also rewriting the digest that spans it.
    """
    recipe = tool_recipes.recipe_from_mapping(json.loads(row["payload_json"]))
    recomputed = tool_recipes.recipe_digest(recipe)
    if recomputed != row["digest"]:
        raise ToolRecipeStoreIntegrityError(
            f"stored digest for {row['recipe_id']!r}@{row['version']!r} does not "
            "match its recomputed manifest digest"
        )
    return recipe


def put_recipe(
    repo_root: str | Path,
    recipe: Recipe,
    *,
    _connection: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Persist one validated manifest with exact-identity immutability.

    Rejects a second write to the same ``(id, version)`` and rejects binding an
    already-stored manifest digest to a different id/version.
    """
    recipe_id, version, digest, payload_json = _serialize(recipe)
    conn = _connection or _connect(repo_root)
    try:
        ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM tool_recipes WHERE recipe_id=? AND version=?",
            (recipe_id, version),
        ).fetchone():
            raise ToolRecipeStoreConflictError(
                f"recipe {recipe_id!r}@{version!r} is already stored and immutable"
            )
        owner = conn.execute(
            "SELECT recipe_id,version FROM tool_recipes WHERE digest=?",
            (digest,),
        ).fetchone()
        if owner is not None:
            raise ToolRecipeStoreConflictError(
                f"digest {digest} is already bound to "
                f"{owner['recipe_id']!r}@{owner['version']!r} and cannot be rebound"
            )
        conn.execute(
            "INSERT INTO tool_recipes "
            "(recipe_id,version,digest,payload_json,created_at) "
            "VALUES (?,?,?,?,?)",
            (recipe_id, version, digest, payload_json, _utcnow()),
        )
        conn.commit()
        return {
            "schema_id": SCHEMA_ID,
            "recipe_id": recipe_id,
            "version": version,
            "digest": digest,
        }
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        if _connection is None:
            conn.close()


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    """Whether this (possibly older, read-only) database has table ``name``."""
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _has_retirements(conn: sqlite3.Connection) -> bool:
    """Whether this (possibly older, read-only) database has the retirements table.

    A read connection never runs :func:`ensure_schema`, so a store written
    before retirement existed has no such table. Querying it anyway would raise
    ``no such table`` and the readers' ``sqlite3.Error`` degradation would then
    report the whole registry as empty -- so the filter applies only when the
    table is really there.
    """
    return _has_table(conn, _RETIREMENTS_TABLE)


def retire_recipe(
    repo_root: str | Path, recipe_id: str, version: str, actor: str
) -> dict[str, Any]:
    """Retire one stored ``(recipe_id, version)`` so readers no longer see it.

    Additive: the ``tool_recipes`` row stays (so :func:`put_recipe` keeps
    refusing that identity -- a version is immutable, an update is a NEW
    version) and no receipt is touched. Refuses an identity that is not stored,
    or is already retired, with :class:`ToolRecipeStoreNotFoundError`; an
    absent database is refused without being created.
    """
    wanted_id = str(recipe_id or "").strip()
    wanted_version = str(version or "").strip()
    actor_key = str(actor or "").strip()
    if not wanted_id or not wanted_version:
        raise ToolRecipeStoreNotFoundError("retire_recipe requires recipe_id and version")
    if not actor_key:
        raise ToolRecipeStoreError("retire_recipe requires a verified actor")
    if not _db_path(repo_root).exists():
        raise ToolRecipeStoreNotFoundError(
            f"recipe {wanted_id!r}@{wanted_version!r} is not stored"
        )
    conn = _connect(repo_root)
    try:
        ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT digest FROM tool_recipes WHERE recipe_id=? AND version=?",
            (wanted_id, wanted_version),
        ).fetchone()
        if row is None:
            raise ToolRecipeStoreNotFoundError(
                f"recipe {wanted_id!r}@{wanted_version!r} is not stored"
            )
        if conn.execute(
            "SELECT 1 FROM tool_recipe_retirements WHERE recipe_id=? AND version=?",
            (wanted_id, wanted_version),
        ).fetchone():
            raise ToolRecipeStoreNotFoundError(
                f"recipe {wanted_id!r}@{wanted_version!r} is already retired"
            )
        retired_at = _utcnow()
        conn.execute(
            "INSERT INTO tool_recipe_retirements "
            "(recipe_id,version,digest,retired_at,actor) VALUES (?,?,?,?,?)",
            (wanted_id, wanted_version, str(row["digest"]), retired_at, actor_key),
        )
        conn.commit()
        return {
            "schema_id": SCHEMA_ID,
            "recipe_id": wanted_id,
            "version": wanted_version,
            "digest": str(row["digest"]),
            "retired_at": retired_at,
        }
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def get_recipe(
    repo_root: str | Path, recipe_id: str, version: str
) -> Recipe | None:
    """Return one persisted manifest, or ``None`` when it is absent.

    Fails closed with :class:`ToolRecipeStoreIntegrityError` if the stored
    digest does not match the recomputed manifest digest. Never creates the
    database.
    """
    path = _db_path(repo_root)
    if not path.exists():
        return None
    try:
        conn = connect_readonly(path)
    except (sqlite3.Error, OSError, ValueError):
        return None
    conn.row_factory = sqlite3.Row
    try:
        live = f" AND {_NOT_RETIRED_SQL}" if _has_retirements(conn) else ""
        row = conn.execute(
            f"SELECT * FROM tool_recipes WHERE recipe_id=? AND version=?{live}",
            (recipe_id, version),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if row is None:
        return None
    return _row_to_recipe(row)


def list_recipes(
    repo_root: str | Path, *, limit: int = DEFAULT_LOAD_LIMIT, offset: int = 0
) -> list[Recipe]:
    """Return persisted manifests, bounded and fail-closed. Never creates the DB.

    An absent database, a file that is not a database, or a query that the
    engine refuses yields ``[]`` -- a repository that has registered no recipes
    is a legitimate state, not an error. A row that IS present but whose digest
    does not cover its payload is a different thing entirely, and
    :func:`_row_to_recipe` raises rather than serving it.
    """
    path = _db_path(repo_root)
    if not path.exists():
        return []
    bounded = max(1, min(int(limit), MAX_LOAD_LIMIT))
    # ``connect_readonly`` issues ``PRAGMA query_only=ON`` on the new
    # connection, which touches the file, so a corrupt or non-database file can
    # fail here rather than at the first SELECT. Both are the same fact -- there
    # is nothing readable at this path -- so both degrade to an empty result.
    # NF-2026-00514: StorePathAuthenticationError (a link or a replaced store)
    # is deliberately NOT caught here -- an unauthenticated store is refused,
    # never reported as an empty registry.
    try:
        conn = connect_store_readonly(repo_root, path)
    except (sqlite3.Error, OSError, ValueError):
        return []
    conn.row_factory = sqlite3.Row
    try:
        live = f" WHERE {_NOT_RETIRED_SQL}" if _has_retirements(conn) else ""
        rows = conn.execute(
            f"SELECT * FROM tool_recipes{live} ORDER BY recipe_id ASC, version ASC "
            "LIMIT ? OFFSET ?",
            (bounded, max(0, int(offset))),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [_row_to_recipe(row) for row in rows]


def stored_digest(
    repo_root: str | Path, recipe_id: str, version: str
) -> str | None:
    """Return the digest persisted for one manifest, without verifying it.

    Read-only and non-verifying by design: this is the raw stored column, for
    an audit caller that needs to SEE a mismatch rather than be stopped by one.
    Runtime readers use :func:`get_recipe` or :func:`list_recipes`, which fail
    closed.
    """
    path = _db_path(repo_root)
    if not path.exists():
        return None
    try:
        conn = connect_readonly(path)
    except (sqlite3.Error, OSError, ValueError):
        return None
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT digest FROM tool_recipes WHERE recipe_id=? AND version=?",
            (recipe_id, version),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return None if row is None else str(row["digest"])


def load_registry(
    repo_root: str | Path, *, limit: int = DEFAULT_LOAD_LIMIT
) -> RecipeRegistry:
    """Load persisted manifests into a :class:`RecipeRegistry`.

    An absent or unreadable store yields an EMPTY registry rather than an
    error, so the dashboard never fails on a repository that has registered no
    recipes -- and, unlike a registry the caller constructs empty by hand, that
    emptiness is now a measured fact about the store.

    A stored manifest whose digest is tampered still fails closed (via
    :func:`list_recipes` -> :func:`_row_to_recipe`): it is not dropped from the
    registry, it aborts the whole load. Callers that must not fail -- the
    dashboard among them -- catch that and degrade explicitly, so a corrupt
    row is never silently served as if it were absent.
    """
    return RecipeRegistry(list_recipes(repo_root, limit=limit))


# ---------------------------------------------------------------------------
# Recipe proposals (mined, never registered).
#
# An ADDITIVE sibling table to ``tool_recipes``: a proposal is advisory
# evidence that a validation command recurs, never a registry entry, and
# nothing in this module (or anywhere else) promotes a row here into
# ``tool_recipes``. Keyed by the mined template's own digest -- carried in
# ``provenance["template_digest"]`` -- so re-mining a cluster that gained
# members produces the SAME key and updates provenance in place rather than
# minting a second row.
# ---------------------------------------------------------------------------


def put_proposal(
    repo_root: str | Path, draft: dict[str, Any], provenance: dict[str, Any]
) -> dict[str, Any]:
    """Idempotently record one mined recipe draft as ``proposed``.

    A second call for the same ``provenance["template_digest"]`` updates the
    stored provenance only (growing cluster membership, a later sample
    command) and reports ``already_proposed`` -- the draft itself, once
    proposed, never changes underneath its own digest-derived identity.
    """
    template_digest = str(provenance.get("template_digest") or "")
    recipe_id = str(draft.get("id") or "")
    version = str(draft.get("version") or "")
    if not template_digest or not recipe_id or not version:
        raise ToolRecipeStoreError(
            "put_proposal requires draft id/version and provenance template_digest"
        )
    draft_json = tool_recipes.canonical_json(draft)
    provenance_json = tool_recipes.canonical_json(provenance)
    now = _utcnow()
    conn = _connect(repo_root)
    try:
        ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT 1 FROM recipe_proposals WHERE template_digest=?",
            (template_digest,),
        ).fetchone()
        if existing is not None:
            conn.execute(
                "UPDATE recipe_proposals SET provenance_json=?, updated_at=? "
                "WHERE template_digest=?",
                (provenance_json, now, template_digest),
            )
            conn.commit()
            return {
                "schema_id": SCHEMA_ID,
                "status": "already_proposed",
                "recipe_id": recipe_id,
                "version": version,
                "template_digest": template_digest,
            }
        conn.execute(
            "INSERT INTO recipe_proposals "
            "(template_digest,recipe_id,version,draft_json,provenance_json,"
            "status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                template_digest, recipe_id, version, draft_json, provenance_json,
                "proposed", now, now,
            ),
        )
        conn.commit()
        return {
            "schema_id": SCHEMA_ID,
            "status": "proposed",
            "recipe_id": recipe_id,
            "version": version,
            "template_digest": template_digest,
        }
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def list_proposals(
    repo_root: str | Path, *, limit: int = DEFAULT_LOAD_LIMIT
) -> list[dict[str, Any]]:
    """Return mined recipe proposals, bounded and fail-closed. Never creates the DB."""
    path = _db_path(repo_root)
    if not path.exists():
        return []
    bounded = max(1, min(int(limit), MAX_LOAD_LIMIT))
    try:
        conn = connect_readonly(path)
    except (sqlite3.Error, OSError, ValueError):
        return []
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM recipe_proposals ORDER BY created_at DESC LIMIT ?",
            (bounded,),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    proposals: list[dict[str, Any]] = []
    for row in rows:
        try:
            draft = json.loads(row["draft_json"])
            provenance = json.loads(row["provenance_json"])
        except json.JSONDecodeError:
            continue
        proposals.append({
            "template_digest": row["template_digest"],
            "recipe_id": row["recipe_id"],
            "version": row["version"],
            "draft": draft,
            "provenance": provenance,
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        })
    return proposals


# ---------------------------------------------------------------------------
# Invocation receipts.
#
# A manifest describes an invocation; a receipt records that one actually ran.
# Until something could persist a receipt the dashboard's ``receipts`` key
# never existed, so the panel's invocation/cache/context sections read
# ``no_sample`` STRUCTURALLY -- not because nothing had run, but because there
# was nowhere for the evidence to land.
#
# The same posture as the manifest table above: exact-identity immutability
# (the receipt digest is the primary key, and a receipt is content that is
# never edited in place), fail-closed reads (a payload whose recomputed digest
# does not match its stored digest is refused, not repaired), bounded reads,
# and read-only connections that never create the database.  Persisting a
# receipt still runs nothing: the caller that ran the invocation hands over
# what it measured.
# ---------------------------------------------------------------------------


def _serialize_receipt(receipt: InvocationReceipt) -> tuple[str, str, str, str]:
    """Return ``(receipt_digest, recipe_id, version, payload_json)``.

    The digest is recomputed from the canonical payload that will be stored,
    so the written bytes and the written digest can never disagree, and a
    receipt whose own ``digest`` field does not cover its content is refused
    before any write rather than persisted as evidence.
    """
    if not isinstance(receipt, InvocationReceipt):
        raise ToolRecipeStoreError("put_receipt requires a tool_recipes.InvocationReceipt")
    payload = tool_recipes.receipt_payload(receipt)
    digest = tool_recipes.receipt_digest(payload)
    if digest != receipt.digest:
        raise ToolRecipeStoreIntegrityError(
            "receipt digest does not cover its own canonical payload"
        )
    return digest, receipt.recipe_id, receipt.recipe_version, tool_recipes.canonical_json(payload)


def put_receipt(
    repo_root: str | Path,
    receipt: InvocationReceipt,
    *,
    _connection: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Persist one invocation receipt, keyed by its own digest.

    Idempotent by identity rather than by a check: the digest spans every
    field, so re-persisting the same receipt is the same row and is reported
    as ``stored=False`` instead of failing. Two genuinely different runs carry
    different timing and therefore different digests, so neither can overwrite
    the other.
    """
    digest, recipe_id, version, payload_json = _serialize_receipt(receipt)
    conn = _connection or _connect(repo_root)
    try:
        ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT 1 FROM tool_recipe_receipts WHERE receipt_digest=?", (digest,)
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO tool_recipe_receipts "
                "(receipt_digest,recipe_id,version,payload_json,created_at) "
                "VALUES (?,?,?,?,?)",
                (digest, recipe_id, version, payload_json, _utcnow()),
            )
        conn.commit()
        return {
            "schema_id": RECEIPT_SCHEMA_ID,
            "receipt_digest": digest,
            "recipe_id": recipe_id,
            "version": version,
            "stored": existing is None,
        }
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        if _connection is None:
            conn.close()


def _row_to_receipt_payload(row: sqlite3.Row) -> dict[str, Any]:
    """Return one persisted receipt payload, failing closed on tampering."""
    payload = json.loads(row["payload_json"])
    if not isinstance(payload, dict):
        raise ToolRecipeStoreIntegrityError("stored receipt payload is not an object")
    recomputed = tool_recipes.receipt_digest(payload)
    if recomputed != row["receipt_digest"]:
        raise ToolRecipeStoreIntegrityError(
            f"stored digest for receipt {row['receipt_digest']!r} does not match "
            "its recomputed payload digest"
        )
    payload["digest"] = str(row["receipt_digest"])
    payload["created_at"] = str(row["created_at"])
    return payload


def list_receipts(
    repo_root: str | Path,
    *,
    limit: int = DEFAULT_RECEIPT_LOAD_LIMIT,
    offset: int = 0,
    recipe_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return persisted receipts newest-first, bounded and fail-closed.

    Receipts come back as canonical mappings rather than reconstructed
    dataclasses: every consumer (the dashboard projection, the manager read
    surface) wants JSON-safe evidence, and rebuilding a frozen dataclass only
    to project it back to a mapping would hash the same bytes twice.

    An absent, unreadable or not-yet-migrated database yields ``[]`` -- a
    repository that has run no recipe is a legitimate state. A row that IS
    present but whose digest does not cover its payload raises instead.
    """
    path = _db_path(repo_root)
    if not path.exists():
        return []
    bounded = max(1, min(int(limit), MAX_RECEIPT_LOAD_LIMIT))
    try:
        conn = connect_readonly(path)
    except (sqlite3.Error, OSError, ValueError):
        return []
    conn.row_factory = sqlite3.Row
    try:
        if recipe_id is None:
            rows = conn.execute(
                "SELECT * FROM tool_recipe_receipts "
                "ORDER BY created_at DESC, receipt_digest ASC LIMIT ? OFFSET ?",
                (bounded, max(0, int(offset))),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM tool_recipe_receipts WHERE recipe_id=? "
                "ORDER BY created_at DESC, receipt_digest ASC LIMIT ? OFFSET ?",
                (str(recipe_id), bounded, max(0, int(offset))),
            ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [_row_to_receipt_payload(row) for row in rows]


def receipt_count(repo_root: str | Path) -> int:
    """Return how many receipts are stored, or ``0`` when there is no store.

    Counting is separate from listing because the count is the whole answer
    for a caller that only needs to know whether evidence exists, and it must
    not be inferred from the length of a BOUNDED list -- that is exactly the
    "returned 8, therefore 8" mistake the dashboard's own count fields exist
    to avoid.
    """
    path = _db_path(repo_root)
    if not path.exists():
        return 0
    try:
        conn = connect_readonly(path)
    except (sqlite3.Error, OSError, ValueError):
        return 0
    try:
        row = conn.execute("SELECT COUNT(*) FROM tool_recipe_receipts").fetchone()
    except sqlite3.Error:
        return 0
    finally:
        conn.close()
    return 0 if row is None else int(row[0])


# ---------------------------------------------------------------------------
# Usage aggregation.
#
# ``receipt_count`` answers "how many runs exist". That is the question the
# panel could already answer, and it is not the question the owner asked: a
# registry of 22 recipes reporting "Measured" was reporting that ROWS existed,
# and every one of the 7 receipts behind that word had been produced by a
# verification agent proving the plumbing worked. Nothing had been USED.
#
# Answering "used" needs three things the count cannot supply: per recipe,
# WHO ran it and how many distinct actors that is; WHEN it was first and last
# run; and what it cost. All three already live inside ``payload_json`` -- the
# actor because ``tool_recipes.ActorIdentity`` is now part of the receipt -- so
# this reads them with SQLite's own JSON1 operators and aggregates IN THE
# ENGINE rather than materializing every receipt in Python to fold it. The
# alternative was an unbounded read of the whole receipts table on every
# dashboard refresh, which is the shape this module exists to avoid.
#
# Nothing here is denormalized into new columns, so an older database needs no
# migration and no backfill: a receipt written before the actor existed simply
# has no ``$.actor`` to extract, ``json_extract`` returns NULL, and it counts
# as an unattributed run -- which is exactly what it was.
# ---------------------------------------------------------------------------

# The actor key a distinct-actor count groups on. ``NULLIF(..., '')`` collapses
# the two ways a run can be unattributable -- a receipt predating the actor
# field (NULL) and one whose route could not be verified ('') -- into SQL NULL,
# which COUNT(DISTINCT) excludes. Without it, "unattributed" would itself count
# as an actor and every never-used recipe would report one user.
_ACTOR_KEY_SQL = "NULLIF(json_extract(payload_json,'$.actor.key'),'')"

# Grouped by ``(recipe_id, version)``, which is the store's own primary key for
# a manifest and the identity a receipt records. Grouping by ``recipe_id`` alone
# would fold two registered versions into one row, and a caller joining that
# row back onto the registry -- which lists one entry PER VERSION -- would count
# one used recipe twice. That is not hypothetical here: the operator recipes
# exist at 1.0.0 and 2.0.0 precisely because their argv changed, and the point
# of the split is to see that the old version stopped being used.
# NF-2026-02903: WHO ran a recipe, split by audience. The hub's own validation
# runs (``worker_workspace.run_validations``) bind this actor; ``ACTOR_KINDS`` has
# no hub kind, so it is the worker shape with runner ``hub`` and task
# ``validation``, whose derived key ``worker:hub:validation`` is exactly what
# ``internal_runs`` counts. ``manager_runs`` counts verified manager routes. An
# unattributed run is neither, never folded into either number.
HUB_VALIDATION_ACTOR = tool_recipes.ActorIdentity(
    kind=tool_recipes.ACTOR_KIND_WORKER, runner="hub", task_id="validation"
)
_MANAGER_RUN_SQL = (
    f"json_extract(payload_json,'$.actor.kind') = '{tool_recipes.ACTOR_KIND_MANAGER}'"
)
_INTERNAL_RUN_SQL = f"json_extract(payload_json,'$.actor.key') = '{HUB_VALIDATION_ACTOR.key}'"

_USAGE_SQL = f"""
SELECT recipe_id,
       version,
       COUNT(*) AS runs,
       COUNT(DISTINCT {_ACTOR_KEY_SQL}) AS distinct_actors,
       SUM(CASE WHEN {_ACTOR_KEY_SQL} IS NULL THEN 1 ELSE 0 END)
           AS unattributed_runs,
       SUM(CASE WHEN {_MANAGER_RUN_SQL} THEN 1 ELSE 0 END) AS manager_runs,
       SUM(CASE WHEN {_INTERNAL_RUN_SQL} THEN 1 ELSE 0 END) AS internal_runs,
       MIN(created_at) AS first_run,
       MAX(created_at) AS last_run,
       SUM(COALESCE(json_extract(payload_json,'$.returned_digest_bytes'),0))
           AS returned_digest_bytes
FROM tool_recipe_receipts
{{where}}
GROUP BY recipe_id, version
ORDER BY runs DESC, recipe_id ASC, version ASC
LIMIT ?
"""

_EXIT_SQL = """
SELECT recipe_id,
       version,
       COALESCE(json_extract(payload_json,'$.exit.status'),'') AS status,
       json_extract(payload_json,'$.exit.exit_code') AS exit_code,
       COUNT(*) AS runs
FROM tool_recipe_receipts
{where}
GROUP BY recipe_id, version, status, exit_code
ORDER BY recipe_id ASC, version ASC, runs DESC
"""


def _exit_label(status: str, exit_code: Any) -> str:
    """Name one cell of the exit distribution.

    ``completed:0`` and ``completed:1`` are different outcomes and must not
    fold together -- "the tool ran and said no" is the evidence a recipe exists
    to produce. A status with no code (a spawn failure, a timeout) has no
    second half to report, so it is named by its status alone rather than by a
    fabricated code.
    """
    label = status or "unknown"
    if exit_code is None:
        return label
    return f"{label}:{int(exit_code)}"


def usage_by_recipe(
    repo_root: str | Path,
    *,
    limit: int = DEFAULT_USAGE_LIMIT,
    since: str | None = None,
) -> list[dict[str, Any]]:
    """Return per-recipe run evidence, newest-activity-heaviest first.

    One row per ``(recipe_id, version)`` that has AT LEAST ONE receipt, which is
    the store's own manifest identity: a caller joining these rows back onto
    ``list_recipes`` -- which lists one entry per version -- gets an exact
    match. Versions with none are
    deliberately absent here rather than emitted as zero rows: this function
    reads the receipts table and knows nothing about what is registered, and
    inventing a row for a recipe it cannot see would be this module claiming a
    fact about a table it did not read. The caller that holds both -- the
    registry and this -- is the one that can honestly report "registered but
    never run", and :func:`aiworkhub.manager_recipe_tools.usage` does exactly
    that.

    ``since`` filters on ``created_at``, which is the stored ISO-8601 UTC
    timestamp, so a lexicographic comparison is a chronological one.

    An absent or unreadable database yields ``[]`` -- a repository that has run
    no recipe is a legitimate state. An engine that cannot run the query is
    NOT: it raises :class:`ToolRecipeStoreUnsupportedError`, so a missing JSON1
    surfaces as a broken surface rather than as a silent "nothing was used".
    """
    path = _db_path(repo_root)
    if not path.exists():
        return []
    bounded = max(1, min(int(limit), MAX_USAGE_LIMIT))
    try:
        conn = connect_readonly(path)
    except (sqlite3.Error, OSError, ValueError):
        return []
    conn.row_factory = sqlite3.Row
    where = ""
    params: list[Any] = []
    if since is not None and str(since).strip():
        where = "WHERE created_at >= ?"
        params.append(str(since).strip())
    try:
        rows = conn.execute(
            _USAGE_SQL.format(where=where), (*params, bounded)
        ).fetchall()
        exits = conn.execute(_EXIT_SQL.format(where=where), tuple(params)).fetchall()
    except sqlite3.Error as exc:
        raise ToolRecipeStoreUnsupportedError(
            f"recipe usage aggregation is unavailable: {exc}"
        ) from exc
    finally:
        conn.close()
    wanted = {(str(row["recipe_id"]), str(row["version"])) for row in rows}
    distribution: dict[tuple[str, str], dict[str, int]] = {}
    for row in exits:
        key = (str(row["recipe_id"]), str(row["version"]))
        if key not in wanted:
            continue
        label = _exit_label(str(row["status"]), row["exit_code"])
        bucket = distribution.setdefault(key, {})
        bucket[label] = bucket.get(label, 0) + int(row["runs"])
    usage: list[dict[str, Any]] = []
    for row in rows:
        recipe_id = str(row["recipe_id"])
        version = str(row["version"])
        runs = int(row["runs"])
        unattributed = int(row["unattributed_runs"] or 0)
        usage.append(
            {
                "recipe_id": recipe_id,
                "version": version,
                "runs": runs,
                "distinct_actors": int(row["distinct_actors"] or 0),
                "attributed_runs": runs - unattributed,
                "unattributed_runs": unattributed,
                "manager_runs": int(row["manager_runs"] or 0),
                "internal_runs": int(row["internal_runs"] or 0),
                "first_run": str(row["first_run"] or ""),
                "last_run": str(row["last_run"] or ""),
                "returned_digest_bytes": int(row["returned_digest_bytes"] or 0),
                "exit_distribution": dict(
                    sorted(distribution.get((recipe_id, version), {}).items())
                ),
            }
        )
    return usage


def actor_totals(
    repo_root: str | Path, *, since: str | None = None
) -> dict[str, Any]:
    """Return the repository-wide actor totals behind :func:`usage_by_recipe`.

    Separate from the per-recipe rows because it is a different denominator:
    two recipes each run by the same one manager session is ONE distinct actor
    overall and one apiece, and summing the per-recipe column would report two.
    A bounded per-recipe list also cannot be summed into a repository total
    without restating its own bound as a measurement.
    """
    path = _db_path(repo_root)
    empty = {"runs": 0, "distinct_actors": 0, "attributed_runs": 0, "unattributed_runs": 0}
    if not path.exists():
        return empty
    try:
        conn = connect_readonly(path)
    except (sqlite3.Error, OSError, ValueError):
        return empty
    where = ""
    params: tuple[Any, ...] = ()
    if since is not None and str(since).strip():
        where = "WHERE created_at >= ?"
        params = (str(since).strip(),)
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS runs, "
            f"COUNT(DISTINCT {_ACTOR_KEY_SQL}) AS distinct_actors, "
            f"SUM(CASE WHEN {_ACTOR_KEY_SQL} IS NULL THEN 1 ELSE 0 END) AS unattributed "
            f"FROM tool_recipe_receipts {where}",
            params,
        ).fetchone()
    except sqlite3.Error as exc:
        raise ToolRecipeStoreUnsupportedError(
            f"recipe actor totals are unavailable: {exc}"
        ) from exc
    finally:
        conn.close()
    if row is None:
        return empty
    runs = int(row[0] or 0)
    unattributed = int(row[2] or 0)
    return {
        "runs": runs,
        "distinct_actors": int(row[1] or 0),
        "attributed_runs": runs - unattributed,
        "unattributed_runs": unattributed,
    }


# ---------------------------------------------------------------------------
# Recipe pipelines (NF-2026-02907).
#
# A pipeline is an ordered list of steps, each naming another recipe -- or
# another pipeline -- by id (optionally version) with that step's own params.
# ``tool_recipes.Recipe`` has no step field and its digest spans every field,
# so a pipeline is an ADDITIVE sibling table with the manifest table's posture:
# exact-identity immutable rows, a UNIQUE digest, fail-closed reads. A step may
# name an id that is not registered yet (``recipe_runner`` refuses it when the
# pipeline resolves, never skips it); a step graph that closes a cycle is
# refused here at write time and again by ``recipe_runner`` at resolution.
#
# The combined receipt of one pipeline run is content, keyed by its own digest,
# and keeps every step's own receipt payload; each step's receipt is ALSO
# persisted through :func:`put_receipt`, so recipe usage accrues per step.
# ---------------------------------------------------------------------------

PIPELINE_SCHEMA_ID = "aiworkhub.tool_recipe_pipelines.v1"
PIPELINE_RECEIPT_SCHEMA_ID = "aiworkhub.tool_recipe_pipeline_receipts.v1"
MAX_PIPELINE_STEPS = 32
MAX_PIPELINE_DEPTH = 8
MAX_PIPELINE_STEP_PARAMS = 32
MAX_PIPELINE_PURPOSE_CHARS = 1000
REASON_PIPELINE_CYCLE = "recipe_pipeline_cycle"
REASON_PIPELINE_INVALID = "recipe_pipeline_invalid"
_PIPELINES_TABLE = "tool_recipe_pipelines"
_PIPELINE_RECEIPTS_TABLE = "tool_recipe_pipeline_receipts"


class ToolRecipePipelineError(ToolRecipeStoreError):
    """A refused pipeline write or payload; ``reason`` is a stable code."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"{reason}: {message}")
        self.reason = reason


def _identity(value: Any, label: str, *, version: bool = False) -> str:
    pattern = tool_recipes._VERSION_RE if version else tool_recipes._RECIPE_ID_RE
    if (
        not isinstance(value, str)
        or not pattern.match(value)
        or (version and not any(char.isdigit() for char in value))
    ):
        raise ToolRecipePipelineError(REASON_PIPELINE_INVALID, f"invalid {label} {value!r}")
    return value


def _pipeline_step(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ToolRecipePipelineError(REASON_PIPELINE_INVALID, f"step {index} is not an object")
    unknown = sorted(set(raw) - {"recipe_id", "version", "params"})
    if unknown:
        raise ToolRecipePipelineError(
            REASON_PIPELINE_INVALID, f"step {index} has unknown keys {unknown}"
        )
    step: dict[str, Any] = {"recipe_id": _identity(raw.get("recipe_id"), f"step {index} recipe_id")}
    if raw.get("version") is not None:
        step["version"] = _identity(raw["version"], f"step {index} version", version=True)
    params = raw.get("params") or {}
    if not isinstance(params, dict) or len(params) > MAX_PIPELINE_STEP_PARAMS:
        raise ToolRecipePipelineError(
            REASON_PIPELINE_INVALID,
            f"step {index} params must be an object of at most {MAX_PIPELINE_STEP_PARAMS} entries",
        )
    for name in params:
        if not isinstance(name, str) or not tool_recipes._IDENTIFIER_RE.match(name):
            raise ToolRecipePipelineError(
                REASON_PIPELINE_INVALID, f"step {index} param name {name!r} is invalid"
            )
    try:
        step["params"] = json.loads(tool_recipes.canonical_json(params))
    except (TypeError, ValueError) as exc:
        raise ToolRecipePipelineError(
            REASON_PIPELINE_INVALID, f"step {index} params are not JSON values: {exc}"
        ) from exc
    return step


def pipeline_payload(
    pipeline_id: str, version: str, steps: Any, *, purpose: str = ""
) -> dict[str, Any]:
    """The canonical, validated payload of one pipeline; every refusal names its cause."""
    _identity(pipeline_id, "pipeline id")
    _identity(version, "pipeline version", version=True)
    if not isinstance(purpose, str) or len(purpose) > MAX_PIPELINE_PURPOSE_CHARS:
        raise ToolRecipePipelineError(REASON_PIPELINE_INVALID, "purpose must be a short str")
    if not isinstance(steps, (list, tuple)) or not 1 <= len(steps) <= MAX_PIPELINE_STEPS:
        raise ToolRecipePipelineError(
            REASON_PIPELINE_INVALID, f"steps must be a list of 1..{MAX_PIPELINE_STEPS} entries"
        )
    normalized = [_pipeline_step(raw, index) for index, raw in enumerate(steps)]
    for step in normalized:
        if step["recipe_id"] == pipeline_id:
            raise ToolRecipePipelineError(
                REASON_PIPELINE_CYCLE, f"{pipeline_id} -> {pipeline_id}"
            )
    return {
        "schema_id": PIPELINE_SCHEMA_ID,
        "id": pipeline_id,
        "version": version,
        "purpose": purpose,
        "steps": normalized,
    }


def pipeline_digest(payload: Mapping[str, Any]) -> str:
    """SHA-256 over the canonical payload (any ``digest`` key excluded)."""
    body = {key: value for key, value in payload.items() if key != "digest"}
    return tool_recipes._sha256(tool_recipes.canonical_json(body))


def find_pipeline_cycle(graph: Mapping[str, Iterable[str]], start: str) -> list[str] | None:
    """The first id path that leads from ``start`` back to itself, or ``None``.

    ``graph`` maps a pipeline id to the ids its steps name (all versions
    folded: a cycle through any version is a cycle). Iterative and bounded by
    the graph it is handed.
    """
    path = [start]
    stack = [iter(sorted(graph.get(start, ())))]
    seen = {start}
    while stack:
        child = next(stack[-1], None)
        if child is None:
            stack.pop()
            path.pop()
            continue
        if child == start:
            return [*path, child]
        if child in seen or child not in graph:
            continue
        seen.add(child)
        path.append(child)
        stack.append(iter(sorted(graph[child])))
    return None


def _row_to_pipeline(row: sqlite3.Row) -> dict[str, Any]:
    """Reconstruct and verify one stored pipeline, failing closed on tampering."""
    stored = json.loads(row["payload_json"])
    if not isinstance(stored, dict):
        raise ToolRecipeStoreIntegrityError("stored pipeline payload is not an object")
    payload = pipeline_payload(
        stored.get("id"), stored.get("version"), stored.get("steps"),
        purpose=stored.get("purpose", ""),
    )
    digest = pipeline_digest(payload)
    if digest != row["digest"] or payload["id"] != row["pipeline_id"]:
        raise ToolRecipeStoreIntegrityError(
            f"stored digest for pipeline {row['pipeline_id']!r}@{row['version']!r} does not "
            "match its recomputed payload digest"
        )
    return {**payload, "digest": digest}


def _step_graph(pipelines: Iterable[Mapping[str, Any]]) -> dict[str, set[str]]:
    graph: dict[str, set[str]] = {}
    for pipeline in pipelines:
        graph.setdefault(str(pipeline["id"]), set()).update(
            str(step["recipe_id"]) for step in pipeline["steps"]
        )
    return graph


def put_pipeline(
    repo_root: str | Path,
    pipeline_id: str,
    version: str,
    steps: Any,
    *,
    purpose: str = "",
) -> dict[str, Any]:
    """Persist one pipeline with exact-identity immutability; a cycle is refused.

    Refuses an id that is already a registered recipe id (a ``recipe:<id>``
    reference must name exactly one thing), a second write to the same
    ``(id, version)``, a digest already bound elsewhere, and any step graph
    that, together with the stored pipelines, leads back to ``pipeline_id``.
    """
    payload = pipeline_payload(pipeline_id, version, steps, purpose=purpose)
    digest = pipeline_digest(payload)
    conn = _connect(repo_root)
    try:
        ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM tool_recipes WHERE recipe_id=? LIMIT 1", (pipeline_id,)
        ).fetchone():
            raise ToolRecipeStoreConflictError(
                f"{pipeline_id!r} is already a registered recipe id"
            )
        if conn.execute(
            "SELECT 1 FROM tool_recipe_pipelines WHERE pipeline_id=? AND version=?",
            (pipeline_id, version),
        ).fetchone():
            raise ToolRecipeStoreConflictError(
                f"pipeline {pipeline_id!r}@{version!r} is already stored and immutable"
            )
        if conn.execute(
            "SELECT 1 FROM tool_recipe_pipelines WHERE digest=?", (digest,)
        ).fetchone():
            raise ToolRecipeStoreConflictError(
                f"pipeline digest {digest} is already bound and cannot be rebound"
            )
        rows = conn.execute(
            "SELECT * FROM tool_recipe_pipelines ORDER BY pipeline_id, version LIMIT ?",
            (MAX_LOAD_LIMIT + 1,),
        ).fetchall()
        if len(rows) > MAX_LOAD_LIMIT:
            raise ToolRecipePipelineError(
                REASON_PIPELINE_INVALID,
                f"more than {MAX_LOAD_LIMIT} stored pipelines: the cycle check cannot be complete",
            )
        existing = [_row_to_pipeline(row) for row in rows]
        cycle = find_pipeline_cycle(_step_graph([*existing, payload]), pipeline_id)
        if cycle is not None:
            raise ToolRecipePipelineError(REASON_PIPELINE_CYCLE, " -> ".join(cycle))
        conn.execute(
            "INSERT INTO tool_recipe_pipelines "
            "(pipeline_id,version,digest,payload_json,created_at) VALUES (?,?,?,?,?)",
            (pipeline_id, version, digest, tool_recipes.canonical_json(payload), _utcnow()),
        )
        conn.commit()
        return {
            "schema_id": PIPELINE_SCHEMA_ID,
            "pipeline_id": pipeline_id,
            "version": version,
            "digest": digest,
        }
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def list_pipelines(
    repo_root: str | Path, *, limit: int = DEFAULT_LOAD_LIMIT
) -> list[dict[str, Any]]:
    """Stored pipelines, bounded and fail-closed. Never creates the database.

    An absent database or one that predates the pipelines table holds no
    pipelines; a stored row whose digest does not cover its payload raises.
    """
    path = _db_path(repo_root)
    if not path.exists():
        return []
    bounded = max(1, min(int(limit), MAX_LOAD_LIMIT))
    try:
        conn = connect_store_readonly(repo_root, path)
    except (sqlite3.Error, OSError, ValueError):
        return []
    conn.row_factory = sqlite3.Row
    try:
        if not _has_table(conn, _PIPELINES_TABLE):
            return []
        rows = conn.execute(
            "SELECT * FROM tool_recipe_pipelines ORDER BY pipeline_id, version LIMIT ?",
            (bounded,),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [_row_to_pipeline(row) for row in rows]


def pipeline_receipt_digest(payload: Mapping[str, Any]) -> str:
    """SHA-256 over a combined receipt (``digest``/``created_at`` excluded)."""
    body = {k: v for k, v in payload.items() if k not in ("digest", "created_at")}
    return tool_recipes._sha256(tool_recipes.canonical_json(body))


def put_pipeline_receipt(repo_root: str | Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Persist one combined pipeline receipt, keyed by its own digest.

    Every embedded step receipt must still match its own digest, so a combined
    receipt can never carry a step receipt that was edited after it was bound.
    """
    if not isinstance(payload, Mapping) or payload.get("schema_id") != PIPELINE_RECEIPT_SCHEMA_ID:
        raise ToolRecipeStoreError("put_pipeline_receipt requires a pipeline receipt payload")
    for step in payload.get("steps") or ():
        receipt = step.get("receipt") if isinstance(step, Mapping) else None
        if receipt is not None and tool_recipes.receipt_digest(receipt) != step.get("receipt_digest"):
            raise ToolRecipeStoreIntegrityError("a step receipt does not match its own digest")
    digest = pipeline_receipt_digest(payload)
    if payload.get("digest") not in (None, digest):
        raise ToolRecipeStoreIntegrityError("pipeline receipt digest does not cover its payload")
    body = {k: v for k, v in payload.items() if k not in ("digest", "created_at")}
    conn = _connect(repo_root)
    try:
        ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT 1 FROM tool_recipe_pipeline_receipts WHERE receipt_digest=?", (digest,)
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO tool_recipe_pipeline_receipts "
                "(receipt_digest,pipeline_id,version,payload_json,created_at) VALUES (?,?,?,?,?)",
                (
                    digest, str(payload.get("pipeline_id")), str(payload.get("pipeline_version")),
                    tool_recipes.canonical_json(body), _utcnow(),
                ),
            )
        conn.commit()
        return {
            "schema_id": PIPELINE_RECEIPT_SCHEMA_ID,
            "receipt_digest": digest,
            "pipeline_id": str(payload.get("pipeline_id")),
            "version": str(payload.get("pipeline_version")),
            "stored": existing is None,
        }
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def list_pipeline_receipts(
    repo_root: str | Path,
    *,
    limit: int = DEFAULT_RECEIPT_LOAD_LIMIT,
    pipeline_id: str | None = None,
) -> list[dict[str, Any]]:
    """Combined pipeline receipts newest-first, bounded and fail-closed."""
    path = _db_path(repo_root)
    if not path.exists():
        return []
    bounded = max(1, min(int(limit), MAX_RECEIPT_LOAD_LIMIT))
    try:
        conn = connect_readonly(path)
    except (sqlite3.Error, OSError, ValueError):
        return []
    conn.row_factory = sqlite3.Row
    try:
        if not _has_table(conn, _PIPELINE_RECEIPTS_TABLE):
            return []
        where, params = ("", ()) if pipeline_id is None else ("WHERE pipeline_id=? ", (str(pipeline_id),))
        rows = conn.execute(
            f"SELECT * FROM tool_recipe_pipeline_receipts {where}"
            "ORDER BY created_at DESC, receipt_digest ASC LIMIT ?",
            (*params, bounded),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    receipts: list[dict[str, Any]] = []
    for row in rows:
        payload = json.loads(row["payload_json"])
        if not isinstance(payload, dict) or pipeline_receipt_digest(payload) != row["receipt_digest"]:
            raise ToolRecipeStoreIntegrityError(
                f"stored pipeline receipt {row['receipt_digest']!r} does not match its digest"
            )
        receipts.append({**payload, "digest": str(row["receipt_digest"]),
                         "created_at": str(row["created_at"])})
    return receipts
