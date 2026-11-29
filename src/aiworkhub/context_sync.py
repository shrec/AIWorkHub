"""Two-machine sync of project AI Memory and KB rows through a git-merged text journal.

The canonical KB and AI Memory stores are binary sqlite files that git cannot
merge, so they are never committed or rewritten by git.  Instead every
committed row version of a *project-scope* memory or a KB entry is appended to
a tracked, append-only text journal::

    .aiworkhub/shared/context/memory.jsonl
    .aiworkhub/shared/context/kb.jsonl

``.gitattributes`` marks those files ``merge=union``, so a ``git pull`` from
the other machine concatenates both machines' lines without conflicts.  Each
line is one canonical JSON object::

    {"kind", "key", "fields", "updated_at", "deleted", "origin", "sha256"}

``sha256`` covers the canonical body (kind, key, fields, updated_at, deleted)
and deliberately not ``origin``: the same row version exported by both
machines is one version.  ``deleted`` lines are tombstones whose only field is
the soft-delete ``status`` (``archived`` or ``superseded``); applying one takes
the row out of the active set exactly as the local write path does.

Import applies the journal by natural key (``key``) with a deterministic
winner: the newest ``updated_at``, ties broken by the larger ``sha256``.  The
local current version takes part in that comparison, so an unjournaled local
edit is never overwritten by an older line, and both machines converge on the
same rows regardless of line order or import order.  Malformed lines are
skipped and counted; they never crash an import and never delete anything.

Import is incremental: the journal's size/mtime and sha256 last imported are
kept under ``.aiworkhub/runtime/context_sync/``.  An unchanged journal is not
read at all; a journal whose bytes hash to the stored digest is not applied;
an unknown or missing state falls back to a full import.

Non-project memories never leave the machine: the repository is public.

CLI: ``python -m aiworkhub.context_sync status|import|export [--full]``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import context_writes, sqlite_readonly, storage_registry
# The atomic text writer is owned by repository_state (single_definition).
from .repository_state import HUB_DIRNAME, RepositoryStateError, inspect_repository
from .repository_state import _atomic_write_text


KINDS: tuple[str, ...] = ("memory", "kb")
PROJECT_SCOPE = "project"
SHARED_CONTEXT_REL = "shared/context"
RUNTIME_STATE_REL = "runtime/context_sync"
STATE_SCHEMA_ID = "aiworkhub.context_sync_state.v1"
MAX_JOURNAL_BYTES = 64 * 1024 * 1024
MAX_LINE_BYTES = 256 * 1024
MAX_UPDATED_AT_BYTES = 64
MAX_ORIGIN_BYTES = 64
MAX_REPORTED_MALFORMED = 20
APPLY_BATCH = 256

# Row fields journaled per kind; the natural key is ``key`` for both.
ROW_FIELDS: dict[str, tuple[str, ...]] = {
    "memory": ("value", "tags", "scope"),
    "kb": ("title", "body", "category", "tags", "source_refs"),
}
TOMBSTONE_STATUSES = frozenset({"archived", "superseded"})
_LINE_KEYS = frozenset({"kind", "key", "fields", "updated_at", "deleted", "origin", "sha256"})
_ORIGIN_RE = re.compile(r"^[0-9a-f]{16}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ContextSyncError(RuntimeError):
    pass


class _MalformedLine(ValueError):
    pass


_EXPECTED_ERRORS: tuple[type[BaseException], ...] = (
    ContextSyncError,
    context_writes.ContextWriteError,
    storage_registry.StorageRegistryError,
    RepositoryStateError,
    OSError,
    sqlite3.Error,
    ValueError,
)


@dataclass(frozen=True, slots=True)
class Version:
    """One row version of one natural key, as journaled."""

    kind: str
    key: str
    fields: Mapping[str, str]
    updated_at: str
    deleted: bool
    sha256: str

    @property
    def rank(self) -> tuple[str, str]:
        return (self.updated_at, self.sha256)


def _check_kind(kind: str) -> str:
    if kind not in KINDS:
        raise ContextSyncError(f"unknown_context_kind:{kind}")
    return kind


def _dumps(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _canonical_body(
    kind: str, key: str, fields: Mapping[str, str], updated_at: str, deleted: bool
) -> dict[str, Any]:
    return {
        "kind": kind,
        "key": key,
        "fields": dict(fields),
        "updated_at": updated_at,
        "deleted": bool(deleted),
    }


def make_version(
    kind: str, key: str, fields: Mapping[str, Any], updated_at: str, deleted: bool
) -> Version:
    """Build a version and its sha256 over the canonical body (origin excluded)."""
    _check_kind(kind)
    clean = {str(name): str(value) for name, value in fields.items()}
    digest = hashlib.sha256(
        _dumps(_canonical_body(kind, key, clean, updated_at, deleted)).encode("utf-8")
    ).hexdigest()
    return Version(kind, key, clean, updated_at, bool(deleted), digest)


def encode_line(version: Version, *, origin: str) -> str:
    payload = _canonical_body(
        version.kind, version.key, version.fields, version.updated_at, version.deleted
    )
    payload["origin"] = origin
    payload["sha256"] = version.sha256
    return _dumps(payload)


# --------------------------------------------------------------------------
# Paths and machine-local state
# --------------------------------------------------------------------------


def _hub_root(repo: Path) -> Path:
    return inspect_repository(repo).root / HUB_DIRNAME


def journal_rel(kind: str) -> str:
    return f"{HUB_DIRNAME}/{SHARED_CONTEXT_REL}/{_check_kind(kind)}.jsonl"


def journal_path(repo: Path, kind: str) -> Path:
    return storage_registry._ensure_relative_safe(
        _hub_root(repo), f"{SHARED_CONTEXT_REL}/{_check_kind(kind)}.jsonl", f"context_journal.{kind}"
    )


def _runtime_path(repo: Path, name: str) -> Path:
    return storage_registry._ensure_relative_safe(
        _hub_root(repo), f"{RUNTIME_STATE_REL}/{name}", f"context_sync_state.{name}"
    )


def _state_path(repo: Path, kind: str) -> Path:
    return _runtime_path(repo, f"{_check_kind(kind)}.state.json")


def machine_origin(repo: Path) -> str:
    """A random per-machine id kept in runtime state (never a hostname: the repo is public)."""
    path = _runtime_path(repo, "origin")
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        text = ""
    if _ORIGIN_RE.fullmatch(text):
        return text
    token = secrets.token_hex(8)
    _atomic_write_text(path, token)
    return token


def _load_state(repo: Path, kind: str) -> dict[str, Any] | None:
    """The last-import state, or None when missing or unknown (=> full import)."""
    try:
        payload = json.loads(_state_path(repo, kind).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("schema_id") != STATE_SCHEMA_ID
        or payload.get("kind") != kind
        or not isinstance(payload.get("size"), int)
        or not isinstance(payload.get("mtime_ns"), int)
        or not isinstance(payload.get("journal_sha256"), str)
        or not _SHA256_RE.fullmatch(payload["journal_sha256"])
    ):
        return None
    return payload


def _save_state(repo: Path, kind: str, *, stat: os.stat_result, digest: str, report: Mapping[str, Any]) -> None:
    _atomic_write_text(
        _state_path(repo, kind),
        _dumps({
            "schema_id": STATE_SCHEMA_ID,
            "kind": kind,
            "size": int(stat.st_size),
            "mtime_ns": int(stat.st_mtime_ns),
            "journal_sha256": digest,
            "imported_at": datetime.now(timezone.utc).isoformat(),
            "lines": int(report.get("lines", 0)),
            "malformed": int(report.get("malformed", 0)),
        }) + "\n",
    )


def _stat_matches(state: Mapping[str, Any] | None, stat: os.stat_result) -> bool:
    return (
        state is not None
        and state["size"] == stat.st_size
        and state["mtime_ns"] == stat.st_mtime_ns
    )


# --------------------------------------------------------------------------
# Journal I/O and parsing
# --------------------------------------------------------------------------


def _read_journal(path: Path) -> bytes:
    with open(path, "rb") as handle:
        data = handle.read(MAX_JOURNAL_BYTES + 1)
    if len(data) > MAX_JOURNAL_BYTES:
        raise ContextSyncError(f"journal_too_large:limit_bytes={MAX_JOURNAL_BYTES}")
    return data


def _append_lines(path: Path, lines: Sequence[str]) -> None:
    """Append whole lines in one write; repair a missing trailing newline first."""
    if not lines:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "".join(line + "\n" for line in lines).encode("utf-8")
    with open(path, "ab+") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() > 0:
            handle.seek(-1, os.SEEK_END)
            if handle.read(1) != b"\n":
                data = b"\n" + data
        handle.write(data)


def _bounded_text(value: Any, *, max_bytes: int, reason: str) -> str:
    if not isinstance(value, str) or "\x00" in value or len(value.encode("utf-8")) > max_bytes:
        raise _MalformedLine(reason)
    return value


def _parse_line(kind: str, raw: bytes) -> Version | None:
    """One validated version, None when out of scope; raises _MalformedLine."""
    if len(raw) > MAX_LINE_BYTES:
        raise _MalformedLine("line_too_long")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _MalformedLine("invalid_json") from None
    if not isinstance(payload, dict) or set(payload) != _LINE_KEYS:
        raise _MalformedLine("invalid_line_shape")
    if payload["kind"] != kind:
        raise _MalformedLine("kind_mismatch")
    key = _bounded_text(payload["key"], max_bytes=context_writes.MAX_KEY_BYTES, reason="invalid_key")
    if not key or key != key.strip():
        raise _MalformedLine("invalid_key")
    updated_at = _bounded_text(payload["updated_at"], max_bytes=MAX_UPDATED_AT_BYTES, reason="invalid_updated_at")
    # Winners compare updated_at as text, so only the writer's exact format
    # (context_writes: datetime.now(timezone.utc).isoformat()) is accepted;
    # "9999", "zzz", a non-UTC offset or a stamp more than a day in the
    # future would otherwise win forever. "" is a legacy row with no entity
    # state (local_version COALESCE): it sorts below every stamp, never wins.
    if updated_at:
        try:
            parsed_at = datetime.fromisoformat(updated_at)
        except ValueError:
            raise _MalformedLine("invalid_updated_at") from None
        if parsed_at.tzinfo != timezone.utc or parsed_at.isoformat() != updated_at:
            raise _MalformedLine("invalid_updated_at")
        if parsed_at > datetime.now(timezone.utc) + timedelta(days=1):
            raise _MalformedLine("invalid_updated_at")
    _bounded_text(payload["origin"], max_bytes=MAX_ORIGIN_BYTES, reason="invalid_origin")
    deleted = payload["deleted"]
    if not isinstance(deleted, bool):
        raise _MalformedLine("invalid_deleted")
    fields = payload["fields"]
    if not isinstance(fields, dict):
        raise _MalformedLine("invalid_fields")
    expected = {"status"} if deleted else set(ROW_FIELDS[kind])
    if set(fields) != expected:
        raise _MalformedLine("fields_mismatch")
    for value in fields.values():
        _bounded_text(value, max_bytes=context_writes.MAX_CONTENT_BYTES, reason="invalid_field_value")
    if deleted and fields["status"] not in TOMBSTONE_STATUSES:
        raise _MalformedLine("invalid_tombstone_status")
    version = make_version(kind, key, fields, updated_at, deleted)
    if payload["sha256"] != version.sha256:
        raise _MalformedLine("sha256_mismatch")
    if kind == "memory" and not deleted and fields["scope"] != PROJECT_SCOPE:
        return None
    return version


def parse_journal(kind: str, data: bytes) -> tuple[list[Version], dict[str, Any]]:
    """Every valid version in ``data`` plus a bounded report of what was skipped."""
    _check_kind(kind)
    versions: list[Version] = []
    report: dict[str, Any] = {"lines": 0, "malformed": 0, "out_of_scope": 0, "malformed_samples": []}
    for number, raw in enumerate(data.split(b"\n"), start=1):
        raw = raw.strip()
        if not raw:
            continue
        report["lines"] += 1
        try:
            version = _parse_line(kind, raw)
        except _MalformedLine as exc:
            report["malformed"] += 1
            if len(report["malformed_samples"]) < MAX_REPORTED_MALFORMED:
                report["malformed_samples"].append({"line": number, "reason": str(exc)})
            continue
        if version is None:
            report["out_of_scope"] += 1
            continue
        versions.append(version)
    return versions, report


def select_winners(versions: Iterable[Version]) -> dict[str, Version]:
    """Newest ``updated_at`` per key, ties broken by sha256: order independent."""
    winners: dict[str, Version] = {}
    for version in versions:
        current = winners.get(version.key)
        if current is None or version.rank > current.rank:
            winners[version.key] = version
    return winners


# --------------------------------------------------------------------------
# Local row versions
# --------------------------------------------------------------------------

_CURRENT_ROW_SQL = {
    "memory": (
        "SELECT m.id,m.key,m.value,m.tags,m.scope,COALESCE(s.status,'active') status,"
        "COALESCE(s.updated_at,'') state_updated_at FROM memories m "
        "LEFT JOIN context_entity_state s ON s.entity_type='memory' AND s.entity_id=m.id "
        "WHERE m.key=? ORDER BY m.id DESC LIMIT 1"
    ),
    "kb": (
        "SELECT e.id,e.key,e.title,e.body,e.category,e.tags,e.source_refs,"
        "COALESCE(s.status,'active') status,COALESCE(s.updated_at,'') state_updated_at "
        "FROM entries e LEFT JOIN context_entity_state s ON s.entity_type='kb' AND s.entity_id=e.id "
        "WHERE e.key=? ORDER BY e.id DESC LIMIT 1"
    ),
}
_KEYS_SQL = {
    "memory": "SELECT DISTINCT key FROM memories WHERE key IS NOT NULL AND key<>'' ORDER BY key",
    "kb": "SELECT DISTINCT key FROM entries WHERE key IS NOT NULL AND key<>'' ORDER BY key",
}


def _current_row(con: sqlite3.Connection, kind: str, key: str) -> sqlite3.Row | None:
    return con.execute(_CURRENT_ROW_SQL[kind], (key,)).fetchone()


def local_version(kind: str, row: sqlite3.Row | None) -> Version | None:
    """The journaled form of the current local row, None when it is not journaled.

    Non-project memories and rows in an unknown entity state are never
    journaled and never overwritten by an import.
    """
    if row is None:
        return None
    if kind == "memory" and str(row["scope"] or "") != PROJECT_SCOPE:
        return None
    status = str(row["status"])
    updated_at = str(row["state_updated_at"] or "")
    if status == "active":
        fields = {name: str(row[name] or "") for name in ROW_FIELDS[kind]}
        return make_version(kind, str(row["key"]), fields, updated_at, False)
    if status in TOMBSTONE_STATUSES:
        return make_version(kind, str(row["key"]), {"status": status}, updated_at, True)
    return None


def _db_path(repo: Path, kind: str) -> Path:
    return storage_registry.resolve_database_path(storage_registry.load_storage_registry(repo), kind)


def _connect_readonly(path: Path) -> sqlite3.Connection:
    con = sqlite_readonly.connect_readonly(path)
    con.row_factory = sqlite3.Row
    return con


def snapshot(repo: Path, kind: str) -> dict[str, dict[str, Any]]:
    """Active journaled rows by natural key: the state both machines must agree on."""
    _check_kind(kind)
    con = _connect_readonly(_db_path(repo, kind))
    try:
        result: dict[str, dict[str, Any]] = {}
        for (key,) in con.execute(_KEYS_SQL[kind]).fetchall():
            version = local_version(kind, _current_row(con, kind, str(key)))
            if version is not None and not version.deleted:
                result[version.key] = {"fields": dict(version.fields), "updated_at": version.updated_at}
        return result
    finally:
        con.close()


# --------------------------------------------------------------------------
# Export
# --------------------------------------------------------------------------


def export_committed(repo: Path, kind: str, keys: Iterable[str], *, con: sqlite3.Connection) -> dict[str, Any]:
    """Append the committed current version of each key (called after a write commits).

    Raises on an I/O failure; ``context_writes`` turns that into a receipt
    entry and never into a failed or undone canonical write.
    """
    _check_kind(kind)
    versions: list[Version] = []
    not_journaled = 0
    for key in dict.fromkeys(keys):
        version = local_version(kind, _current_row(con, kind, key))
        if version is None:
            not_journaled += 1
            continue
        versions.append(version)
    receipt: dict[str, Any] = {
        "ok": True, "journal": journal_rel(kind), "appended": len(versions),
        "not_journaled": not_journaled,
    }
    if versions:
        origin = machine_origin(repo)
        _append_lines(journal_path(repo, kind), [encode_line(v, origin=origin) for v in versions])
        receipt["sha256"] = [v.sha256 for v in versions]
    return receipt


def export_full(repo: Path, kind: str) -> dict[str, Any]:
    """Seed the journal with every current local version it does not already hold."""
    try:
        _check_kind(kind)
        con = context_writes._open(repo, kind)
        try:
            versions = [
                version
                for (key,) in con.execute(_KEYS_SQL[kind]).fetchall()
                if (version := local_version(kind, _current_row(con, kind, str(key)))) is not None
            ]
        finally:
            con.close()
        path = journal_path(repo, kind)
        known: set[str] = set()
        if path.is_file():
            parsed, _report = parse_journal(kind, _read_journal(path))
            known = {version.sha256 for version in parsed}
        new = [version for version in versions if version.sha256 not in known]
        if new:
            origin = machine_origin(repo)
            _append_lines(path, [encode_line(v, origin=origin) for v in new])
    except _EXPECTED_ERRORS as exc:
        return _error(kind, "export_failed", exc)
    return {
        "ok": True, "kind": kind, "journal": journal_rel(kind), "rows": len(versions),
        "appended": len(new), "already_journaled": len(versions) - len(new),
    }


# --------------------------------------------------------------------------
# Import
# --------------------------------------------------------------------------


def _error(kind: str, error: str, exc: BaseException) -> dict[str, Any]:
    return {
        "ok": False, "kind": kind, "error": error,
        "detail": f"{type(exc).__name__}:{str(exc)[:200]}",
    }


def _decide(kind: str, row: sqlite3.Row | None, winner: Version) -> str:
    if row is None:
        return "unchanged" if winner.deleted else "apply"
    local = local_version(kind, row)
    if local is None:
        return "protected"
    if local.sha256 == winner.sha256:
        return "unchanged"
    if local.rank > winner.rank:
        return "local_newer"
    return "apply"


def _set_entity_state(con: sqlite3.Connection, kind: str, entity_id: int, status: str, updated_at: str) -> None:
    con.execute(
        "INSERT INTO context_entity_state(entity_type,entity_id,status,superseded_by,updated_at) "
        "VALUES(?,?,?,NULL,?) ON CONFLICT(entity_type,entity_id) DO UPDATE SET "
        "status=excluded.status,superseded_by=CASE WHEN excluded.status='superseded' "
        "THEN context_entity_state.superseded_by ELSE NULL END,updated_at=excluded.updated_at",
        (kind, entity_id, status, updated_at),
    )


def _apply(con: sqlite3.Connection, kind: str, row: sqlite3.Row | None, winner: Version) -> int:
    """Make the local current row equal ``winner``; the caller owns the transaction."""
    fields = winner.fields
    if winner.deleted:
        if row is None:
            raise ContextSyncError("tombstone_without_local_row")
        entity_id = int(row["id"])
        _set_entity_state(con, kind, entity_id, fields["status"], winner.updated_at)
        return entity_id
    if kind == "memory":
        if row is not None and str(row["status"]) == "active":
            entity_id = int(row["id"])
            context_writes._memory_update_row(
                con, entity_id, key=winner.key, value=fields["value"], tags=fields["tags"],
                scope=fields["scope"], now=winner.updated_at,
            )
        else:
            entity_id = context_writes._memory_insert_row(
                con, key=winner.key, value=fields["value"], tags=fields["tags"],
                scope=fields["scope"], now=winner.updated_at,
            )
    else:
        kb_values = {name: fields[name] for name in ("title", "body", "category", "tags", "source_refs")}
        if row is not None:
            entity_id = int(row["id"])
            context_writes._kb_update_row(con, entity_id, key=winner.key, now=winner.updated_at, **kb_values)
        else:
            entity_id = context_writes._kb_insert_row(con, key=winner.key, now=winner.updated_at, **kb_values)
    _set_entity_state(con, kind, entity_id, "active", winner.updated_at)
    return entity_id


def _record_import(con: sqlite3.Connection, kind: str, entity_id: int, winner: Version) -> None:
    con.execute(
        "INSERT OR IGNORE INTO context_mutations(idempotency_key,component,action,entity_key,actor_role,"
        "actor_id,task_id,provider,session_id,provenance,payload_sha256,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            f"context-sync:{kind}:{winner.sha256}", kind,
            "sync_tombstone" if winner.deleted else "sync_import", f"{kind}:{entity_id}",
            "context_sync", "journal", None, "context_sync", "journal_import",
            f"journal:{journal_rel(kind)}", winner.sha256, datetime.now(timezone.utc).isoformat(),
        ),
    )


def _pending_keys(repo: Path, kind: str, winners: Mapping[str, Version], counts: dict[str, int]) -> list[str]:
    """Read-only pre-pass: keys whose winner differs from the local row.

    Keeps an up-to-date store free of write locks and schema normalization.
    A store this pass cannot read (no ``context_entity_state`` yet, absent
    file) is decided entirely under the write lock instead.
    """
    keys = sorted(winners)
    try:
        con = _connect_readonly(_db_path(repo, kind))
    except sqlite3.Error:
        return keys
    decided = {"unchanged": 0, "local_newer": 0, "protected": 0}
    pending: list[str] = []
    try:
        for key in keys:
            outcome = _decide(kind, _current_row(con, kind, key), winners[key])
            if outcome == "apply":
                pending.append(key)
            else:
                decided[outcome] += 1
    except sqlite3.Error:
        return keys
    finally:
        con.close()
    for name, value in decided.items():
        counts[name] += value
    return pending


def _apply_winners(repo: Path, kind: str, winners: Mapping[str, Version]) -> dict[str, int]:
    counts = {"applied": 0, "unchanged": 0, "local_newer": 0, "protected": 0}
    pending = _pending_keys(repo, kind, winners, counts)
    if not pending:
        return counts
    con = context_writes._open(repo, kind)
    try:
        for start in range(0, len(pending), APPLY_BATCH):
            batch = {"applied": 0, "unchanged": 0, "local_newer": 0, "protected": 0}
            con.execute("BEGIN IMMEDIATE")
            try:
                for key in pending[start:start + APPLY_BATCH]:
                    winner = winners[key]
                    row = _current_row(con, kind, key)
                    outcome = _decide(kind, row, winner)
                    if outcome == "apply":
                        _record_import(con, kind, _apply(con, kind, row, winner), winner)
                        outcome = "applied"
                    batch[outcome] += 1
                con.commit()
            except BaseException:
                con.rollback()
                raise
            for name, value in batch.items():
                counts[name] += value
    finally:
        con.close()
    return counts


def import_journal(repo: Path, kind: str, *, full: bool = False) -> dict[str, Any]:
    """Apply the shared journal to the local store; never raises for expected failures."""
    try:
        _check_kind(kind)
        path = journal_path(repo, kind)
        receipt: dict[str, Any] = {
            "ok": True, "kind": kind, "journal": journal_rel(kind), "bytes_read": 0,
            "applied": 0, "malformed": 0,
        }
        try:
            before = path.stat()
        except FileNotFoundError:
            return {**receipt, "status": "journal_absent"}
        state = None if full else _load_state(repo, kind)
        if _stat_matches(state, before):
            return {**receipt, "status": "unchanged"}
        data = _read_journal(path)
        after = path.stat()
        digest = hashlib.sha256(data).hexdigest()
        receipt["bytes_read"] = len(data)
        stable = before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns
        if state is not None and state["journal_sha256"] == digest:
            if stable:
                _save_state(repo, kind, stat=after, digest=digest, report=state)
            return {**receipt, "status": "digest_unchanged"}
        versions, report = parse_journal(kind, data)
        counts = _apply_winners(repo, kind, select_winners(versions))
        if stable:
            _save_state(repo, kind, stat=after, digest=digest, report=report)
        return {
            **receipt, **counts,
            "status": "imported" if stable else "imported_journal_changed_during_read",
            "lines": report["lines"], "malformed": report["malformed"],
            "out_of_scope": report["out_of_scope"], "malformed_samples": report["malformed_samples"],
            "keys": len({v.key for v in versions}), "full": full or state is None,
        }
    except _EXPECTED_ERRORS as exc:
        return _error(kind, "import_failed", exc)


def needs_attention(receipt: Mapping[str, Any]) -> bool:
    """True when an import receipt is worth surfacing next to a read or write result."""
    return not receipt.get("ok") or bool(receipt.get("applied")) or bool(receipt.get("malformed"))


def status(repo: Path, kind: str) -> dict[str, Any]:
    try:
        _check_kind(kind)
        path = journal_path(repo, kind)
        state = _load_state(repo, kind)
        last = None if state is None else {
            "journal_sha256": state["journal_sha256"], "imported_at": state.get("imported_at"),
            "lines": state.get("lines"), "malformed": state.get("malformed"),
        }
        try:
            stat = path.stat()
        except FileNotFoundError:
            return {"ok": True, "kind": kind, "journal": journal_rel(kind), "exists": False,
                    "pending": False, "last_import": last}
        return {"ok": True, "kind": kind, "journal": journal_rel(kind), "exists": True,
                "size": stat.st_size, "pending": not _stat_matches(state, stat), "last_import": last}
    except _EXPECTED_ERRORS as exc:
        return _error(kind, "status_failed", exc)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aiworkhub.context_sync",
        description="Sync project AI Memory and KB rows through the git-merged shared journal.",
    )
    parser.add_argument("command", choices=("status", "import", "export"))
    parser.add_argument("--full", action="store_true",
                        help="import: ignore the stored digest; export: seed the journal from the databases")
    parser.add_argument("--kind", choices=("all", *KINDS), default="all")
    parser.add_argument("--repo", default=None, help="repository root (default: current directory)")
    args = parser.parse_args(argv)
    repo = Path(args.repo) if args.repo else Path.cwd()
    kinds = KINDS if args.kind == "all" else (args.kind,)
    if args.command == "export" and not args.full:
        print(_dumps({"ok": False, "error": "export_requires_full",
                      "detail": "writes export automatically; pass --full to seed the journal once"}))
        return 2
    results: list[dict[str, Any]] = []
    for kind in kinds:
        if args.command == "status":
            results.append(status(repo, kind))
        elif args.command == "import":
            results.append(import_journal(repo, kind, full=args.full))
        else:
            results.append(export_full(repo, kind))
    ok = all(result.get("ok") for result in results)
    print(json.dumps({"ok": ok, "command": args.command, "results": results},
                     ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if ok else 1


__all__ = [
    "ContextSyncError", "KINDS", "Version", "encode_line", "export_committed", "export_full",
    "import_journal", "journal_path", "journal_rel", "local_version", "machine_origin",
    "make_version", "needs_attention", "parse_journal", "select_winners", "snapshot", "status",
]


if __name__ == "__main__":
    sys.exit(main())
