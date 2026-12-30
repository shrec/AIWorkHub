"""Manager-bound access to AIWorkHub's canonical project intelligence.

The task-scoped worker MCP and the manager MCP deliberately expose separate
tool names, but both call the same bounded in-process implementations and the
same repository-local canonical databases.  A caller cannot select another
repository or manufacture a manager identity.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from . import core
from . import context_writes
from . import context_sync
from . import context_importer
from . import context_graph
from . import feature_settings
from . import learning_commit_store
from . import needfix_ingest
from . import manager_config_edit
from . import repository_state
from . import manager_operator_recipes
from . import semantic_edit
from . import storage_registry
from . import workforce_catalog
from . import workforce_router
from . import worker_ai_tools_mcp as worker_tools
from .platform_io import atomic_replace


def _manager_context(
    *, topic: str = "management", target: str | None = None,
    route: dict[str, Any] | None = None,
) -> tuple[worker_tools.WorkerToolContext | None, dict[str, Any]]:
    # ``route`` lets a caller that already resolved the verified route reuse it.
    route = core.manager_bootstrap() if route is None else route
    identity = route.get("manager_route") if isinstance(route, dict) else None
    if route.get("role") != "manager" or not isinstance(identity, dict):
        return None, {"ok": False, "error": "verified_manager_identity_required"}
    session_id = str(identity.get("thread_id") or identity.get("session_id") or "").strip()
    provider = str(identity.get("provider") or route.get("provider") or "manager").strip()
    if not session_id:
        return None, {"ok": False, "error": "manager_session_identity_missing"}
    root = Path(str(route.get("repo") or core.repo_root())).resolve()
    context = worker_tools.WorkerToolContext(
        task_id=f"manager:{session_id}",
        runner=f"{provider}_manager",
        topic=str(topic or "management")[:128],
        request_id=session_id,
        repo=root,
        authority_repo=root,
        # A manager query's ``target`` is a QUERY SCOPE, not a security
        # allowlist, and the two must not be conflated.  Passing it through as
        # ``source_graph_targets`` made the manager's own selector its only
        # permitted path: a ``body``/``function`` target is a QUALNAME, the
        # resolved symbol's FILE never equals it, and the selector enforcement
        # then refused the manager's primary discovery surface with
        # ``symbol_out_of_scope`` -- the same qualname-as-path confusion
        # NF-2026-00348 removed one level down.  The scope still reaches the
        # engine through ``source_graph_query(target=...)``; what it must not do
        # is narrow the authority of a role that has repository-wide authority
        # by definition.  Task-scoped allowlists belong to WORKERS, which is
        # where they are still enforced.
        source_graph_targets=(),
        session_topic=str(topic or "management")[:128],
        audit_ledger_path=None,
        audit_hmac_key_path=None,
        repository_read_authority=True,
    )
    return context, {"provider": provider, "session_id": session_id, "repo": str(root)}


def _invoke(call: Callable[[worker_tools.WorkerToolContext], dict[str, Any]], *, topic: str = "management", target: str | None = None) -> dict[str, Any]:
    context, manager = _manager_context(topic=topic, target=target)
    if context is None:
        return manager
    result = dict(call(context))
    result["manager"] = manager
    result["surface"] = "manager_mcp"
    return result


def _write_invoke(
    call: Callable[[Path, dict[str, str]], dict[str, Any]], *, topic: str = "management",
    task_id: str = "",
) -> dict[str, Any]:
    context, manager = _manager_context(topic=topic)
    if context is None:
        return manager
    if not core.writes_allowed():
        return {"ok": False, "error": "write_gate_closed", "surface": "manager_mcp", "manager": manager}
    actor = {
        "role": "manager",
        "actor_id": manager["session_id"],
        "task_id": str(task_id or "")[:256],
        "provider": manager["provider"],
        "session_id": manager["session_id"],
    }
    try:
        result = dict(call(context.authority_repo, actor))
    except (
        context_writes.ContextWriteError,
        learning_commit_store.LearningCommitStoreError,
        needfix_ingest.NeedFixIngestError,
        workforce_catalog.WorkforceCatalogError,
    ) as exc:
        result = {"ok": False, "error": str(exc)[:240]}
    except sqlite3.IntegrityError as exc:
        result = {
            "ok": False,
            "error": "context_write_integrity_error",
            "sqlite_errorname": str(getattr(exc, "sqlite_errorname", "SQLITE_CONSTRAINT")),
            "constraint": str(exc).split(":", 1)[0][:120],
            "recovery_action": "retry_with_same_idempotency_key_or_use_update",
        }
    except (OSError, sqlite3.Error, storage_registry.StorageRegistryError) as exc:
        result = {"ok": False, "error": f"context_write_failed:{type(exc).__name__}"}
    result["manager"] = manager
    result["surface"] = "manager_mcp"
    return result


class _CandidateOverlayError(Exception):
    def __init__(self, reason: str, *, message: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        # The underlying (e.g. sqlite) message, bounded; never the reason.
        self.message = str(message)[:240]


@dataclasses.dataclass(frozen=True)
class _ReviewCandidate:
    request_id: str
    task_id: str
    path: Path
    hashes: dict[str, str | None]


_CANDIDATE_OVERLAY_DIR = (
    Path(repository_state.HUB_DIRNAME) / "runtime" / "manager_candidate_overlay"
)
_CANDIDATE_OVERLAY_SCHEMA = "aiworkhub.manager_candidate_overlay.v1"


_READABLE_CANDIDATE_STATES = ("review_ready", "validation_failed")


def _resolve_review_candidate(request_id: str) -> _ReviewCandidate:
    """Resolve a review_ready or validation_failed request to its sealed candidate worktree.

    Read-only: nothing is written, staged or touched in the worktree, and any
    identity, state, shape or hash discrepancy raises instead of degrading.
    """

    from . import process_launcher
    from .launch_zero_delta import split_lifecycle_tail

    manager = process_launcher.default_manager()
    events = manager._request_events(request_id)
    if not events:
        raise _CandidateOverlayError("candidate_request_not_found")
    task_id = str(split_lifecycle_tail(events)[0].get("task_id") or "")
    if not task_id:
        raise _CandidateOverlayError("candidate_task_missing")
    # NF-2026-02773: same two-state rule as the quality-review target
    # (NF-2026-01845); a validation_failed candidate is readable for rework
    # diagnosis, every later identity/hash check is unchanged.
    if not any(
        str(event.get("task_id") or "") == task_id
        and str(event.get("state") or "") in _READABLE_CANDIDATE_STATES
        for event in events
    ):
        raise _CandidateOverlayError("candidate_not_review_ready")
    try:
        card = process_launcher._parse_card(manager._show_task(task_id), task_id)
    except (process_launcher.LaunchRejected, sqlite3.Error) as exc:
        raise _CandidateOverlayError("candidate_task_lookup_failed") from exc
    if not (
        str(card.get("status") or "") == "review"
        and str(card.get("worker_status") or "") == "review"
        and str(card.get("terminal_substatus") or "") in _READABLE_CANDIDATE_STATES
    ):
        raise _CandidateOverlayError("candidate_not_review_ready")
    evidence = (card.get("terminal_review") or {}).get("evidence") or {}
    try:
        workspace = process_launcher.WorkerWorkspace.from_metadata(
            dict(evidence["workspace"])
        )
        if (
            workspace.repo != Path(manager.repo).resolve()
            or workspace.request_id != request_id
        ):
            raise process_launcher.WorkspaceError("identity_mismatch")
        process_launcher.assert_gc_safe_workspace_shape(
            request_id, workspace.path, workspace.home, repo=manager.repo
        )
    except (KeyError, TypeError, ValueError, process_launcher.WorkspaceError) as exc:
        raise _CandidateOverlayError("candidate_workspace_identity_mismatch") from exc
    if workspace.path.is_symlink() or not workspace.path.is_dir():
        raise _CandidateOverlayError("candidate_workspace_missing")
    sealed = evidence.get("changed_path_hashes")
    if not isinstance(sealed, dict) or not sealed:
        raise _CandidateOverlayError("candidate_hashes_missing")
    for relative in sealed:
        text = str(relative).replace("\\", "/")
        pure = PurePosixPath(text)
        if (
            not pure.parts
            or pure.is_absolute()
            or Path(text).is_absolute()
            or ".." in pure.parts
        ):
            raise _CandidateOverlayError("candidate_path_unsafe")
        current = workspace.path
        for part in pure.parts:
            current = current / part
            if current.is_symlink():
                raise _CandidateOverlayError("candidate_path_symlink")
    if process_launcher._changed_path_hashes(workspace, list(sealed)) != sealed:
        raise _CandidateOverlayError("candidate_hashes_drifted")
    return _ReviewCandidate(
        request_id=request_id,
        task_id=task_id,
        path=workspace.path,
        hashes={str(path): digest for path, digest in sealed.items()},
    )


def _candidate_request_finished(manager: Any, request_id: str) -> bool:
    """True only when the request is definitively not review_ready any more."""

    from . import process_launcher
    from .launch_zero_delta import split_lifecycle_tail

    events = manager._request_events(request_id)
    if not events:
        return True
    task_id = str(split_lifecycle_tail(events)[0].get("task_id") or "")
    if not task_id:
        return False
    card = process_launcher._parse_card(manager._show_task(task_id), task_id)
    return not (
        str(card.get("status") or "") == "review"
        and str(card.get("terminal_substatus") or "") == "review_ready"
    )


# Identified cause of the manager's ``unable to open database file`` (NF-2026-02363,
# traced through the code paths; pinned by the regression tests):
# the sweep below ran from one query's build (any manager process -- each MCP
# server has its own in-process build lock) while another query had already
# resolved its candidate and was building, or about to open, that request's
# overlay.  A request that left review_ready in between (accepted/reworked right
# after the review) was "finished", so its dir -- overlay, pin and in-flight
# ``.tmp`` -- was removed underneath the other query's sqlite open/connect.  A
# query now holds a lease file in its request dir from before the build until
# its reply, and the sweep never removes a leased dir.  A lease older than the
# stale bound (a crashed holder) no longer protects the dir.
_CANDIDATE_OVERLAY_LEASE_PREFIX = ".lease."
_CANDIDATE_OVERLAY_LEASE_STALE_SECONDS = 3600.0
# sqlite's own open/IO failure texts, matched case-insensitively at the start of
# a reply reason so a bare engine message is never handed back as the reason.
_SQLITE_OPEN_FAILURE_MESSAGES = (
    "unable to open database file",
    "database is locked",
    "disk i/o error",
    "file is not a database",
    "database disk image is malformed",
)


def _overlay_dir_leased(path: str) -> bool:
    """True while a live query holds a lease in this request dir.

    Fail closed for deletion: an unreadable dir or lease counts as leased.
    """

    now = time.time()
    try:
        with os.scandir(path) as scan:
            for entry in scan:
                if not entry.name.startswith(_CANDIDATE_OVERLAY_LEASE_PREFIX):
                    continue
                try:
                    age = now - entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    return True
                if age < _CANDIDATE_OVERLAY_LEASE_STALE_SECONDS:
                    return True
    except OSError:
        return True
    return False


def _sweep_candidate_overlays(
    overlay_root: Path, keep_request_id: str, *, manager: Any = None
) -> int:
    """Remove request dirs of finished requests; return how many were removed.

    Best effort and never raises: a failed lookup keeps the dir, a leased dir
    (a query building or reading it right now) is kept, symlinks are never
    followed, and an OSError during removal is retried on the next sweep.
    ``manager`` defaults to ``process_launcher.default_manager()``.
    """

    import shutil

    removed = 0
    try:
        from . import process_launcher

        if manager is None:
            manager = process_launcher.default_manager()
        with os.scandir(overlay_root) as scan:
            entries = list(scan)
    except Exception:
        return 0
    for entry in entries:
        try:
            if entry.name == keep_request_id:
                continue
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            if _overlay_dir_leased(entry.path):
                continue
            if not _candidate_request_finished(manager, entry.name):
                continue
            shutil.rmtree(entry.path)
            removed += 1
        except Exception:
            continue
    return removed


def _candidate_overlay_unavailable(
    exc: _CandidateOverlayError, request_id: str,
) -> dict[str, Any]:
    reply: dict[str, Any] = {
        "ok": False,
        "error": "candidate_overlay_unavailable",
        "reason": exc.reason,
        "request_id": request_id,
    }
    if exc.message:
        reply["message"] = exc.message
    return reply


_CANDIDATE_OVERLAY_PARTIAL_LIMIT = 20


def _overlay_partial_path(db_path: Path) -> Path:
    return db_path.with_name(db_path.stem + ".partial.json")


def _build_failed_reason(step: str, exc: BaseException) -> str:
    """``candidate_overlay_build_failed:<step>:<path-or-dash>:<ExceptionClass>``."""

    from . import source_graph_partition

    path = "-"
    if isinstance(exc, source_graph_partition.PartitionError):
        # PartitionError messages are ``<code>`` or ``<code>:<relative path>``.
        path = str(exc).partition(":")[2].strip()[:160] or "-"
    return f"candidate_overlay_build_failed:{step}:{path}:{type(exc).__name__}"


def _read_overlay_partial(db_path: Path) -> dict[str, Any] | None:
    """The bounded failed-file record stored beside a built overlay, if any."""

    path = _overlay_partial_path(db_path)
    if not path.is_file() or path.is_symlink():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        files = [
            {str(k): str(v) for k, v in item.items()}
            for item in raw
            if isinstance(item, dict)
        ]
    except (OSError, ValueError, AttributeError, TypeError):
        return {"failed_files": [], "error": "partial_record_unreadable"}
    return {
        "failed_files": files[:_CANDIDATE_OVERLAY_PARTIAL_LIMIT],
        "failed_count": len(files),
    }


def _prune_superseded_overlays(cache_dir: Path, db_path: Path) -> None:
    """Drop older overlay partitions and the base pins only they referenced."""

    from . import source_graph_partition

    try:
        with os.scandir(cache_dir) as scan:
            entries = list(scan)
        for entry in entries:
            if (
                entry.name.startswith("overlay_")
                and entry.name.endswith((".sqlite", ".partial.json"))
                and entry.name not in (db_path.name, _overlay_partial_path(db_path).name)
                and not entry.is_symlink()
                and entry.is_file(follow_symlinks=False)
            ):
                try:
                    os.unlink(entry.path)
                except OSError:
                    continue
        marker = source_graph_partition.read_composed_marker(db_path)
        base = (marker or {}).get("base")
        pin = base.get("pin") if isinstance(base, dict) else None
        name = pin.get("name") if isinstance(pin, dict) else None
        if isinstance(name, str) and name:
            source_graph_partition._prune_base_pins(cache_dir, keep=name)
    except OSError:
        return


class _CandidateOverlayBuildStepError(Exception):
    """A build failure tagged with the step that raised it (cause chained)."""

    def __init__(self, step: str) -> None:
        super().__init__(step)
        self.step = step


def _build_candidate_overlay(
    root: Path,
    cache_dir: Path,
    candidate: _ReviewCandidate,
    changed_paths: list[dict[str, str]],
    db_path: Path,
    snapshot_digest: str,
    base_db_path: Path,
) -> None:
    """Build, seal and atomically publish one candidate overlay partition.

    Runs under ``_SOURCE_GRAPH_DB_OVERRIDE_LOCK`` with the caller's lease held
    in ``cache_dir``; a failure is re-raised as
    :class:`_CandidateOverlayBuildStepError` naming the step.
    """

    from . import source_graph
    from . import source_graph_partition

    _sweep_candidate_overlays(root / _CANDIDATE_OVERLAY_DIR, candidate.request_id)
    temporary = cache_dir / f".{db_path.name}.{secrets.token_hex(8)}.tmp"
    partial_path = _overlay_partial_path(db_path)
    partial_tmp = temporary.with_name(temporary.name + ".partial")
    step = "build_partition"
    try:
        report = source_graph_partition.build_partition(
            candidate.path,
            changed_paths,
            temporary,
            base_db_path=base_db_path,
        )
        step = "write_snapshot_digest"
        worker_tools._write_rework_overlay_snapshot_digest(temporary, snapshot_digest)
        step = "publish"
        if report.failed_files:
            partial_tmp.write_text(
                json.dumps(list(report.failed_files), ensure_ascii=True, sort_keys=True),
                encoding="utf-8",
            )
            atomic_replace(partial_tmp, partial_path)
        else:
            partial_path.unlink(missing_ok=True)
        atomic_replace(temporary, db_path)
    except (
        source_graph_partition.PartitionError,
        source_graph.SourceGraphError,
        OSError,
        sqlite3.Error,
    ) as exc:
        raise _CandidateOverlayBuildStepError(step) from exc
    finally:
        temporary.unlink(missing_ok=True)
        partial_tmp.unlink(missing_ok=True)
    _prune_superseded_overlays(cache_dir, db_path)


def _verify_overlay_opens(db_path: Path) -> None:
    """Open the published overlay read-only exactly as a query will.

    ``source_graph.connect`` attaches the pinned base for a composed overlay, so
    a missing database, a removed pin or a torn file surfaces here, under the
    build lock and with a step name, instead of as a bare sqlite error from
    inside the later query.
    """

    from . import source_graph

    conn = source_graph.connect(db_path, read_only=True)
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
    finally:
        conn.close()


def _candidate_overlay_binding(
    ctx: worker_tools.WorkerToolContext,
    request_id: str,
    *,
    leases: list[Path] | None = None,
) -> worker_tools.AuthorityBinding:
    """Composed read-only Source Graph view of a review_ready candidate.

    A partition over the candidate's changed paths alone is composed with the
    canonical index opened read-only (never copied or written), cached beside
    the manager runtime state, and rebuilt only when the sealed candidate
    snapshot changes.

    ``leases``, when given, receives a lease file created in the request dir
    under the build lock; the caller removes it once its query is done, and
    ``_sweep_candidate_overlays`` never removes a leased dir.  The overlay is
    then opened read-only under the lock (step ``open``): a cached overlay that
    no longer opens is rebuilt once, a fresh one that does not open is refused
    as ``candidate_overlay_build_failed:open:...`` with the sqlite message.
    """

    from . import source_graph
    from . import source_graph_partition

    candidate = _resolve_review_candidate(request_id)
    try:
        canonical = worker_tools._canonical_source_graph_binding(ctx)
    except worker_tools.WorkerToolError as exc:
        raise _CandidateOverlayError("candidate_canonical_index_unavailable") from exc
    changed_paths = [
        {"path": path, "sha256": digest or ""}
        for path, digest in sorted(candidate.hashes.items())
    ]
    snapshot_digest = hashlib.sha256(
        json.dumps(
            {
                "schema": _CANDIDATE_OVERLAY_SCHEMA,
                "request_id": candidate.request_id,
                "task_id": candidate.task_id,
                "files": changed_paths,
            },
            ensure_ascii=True,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    root = Path(ctx.authority_repo)
    cache_dir = root / _CANDIDATE_OVERLAY_DIR / candidate.request_id
    probe = root
    for part in cache_dir.relative_to(root).parts:
        probe = probe / part
        if probe.is_symlink():
            raise _CandidateOverlayError("candidate_overlay_cache_symlink")
    db_path = cache_dir / f"overlay_{snapshot_digest[:16]}.sqlite"
    step = "prepare"
    try:
        with worker_tools._SOURCE_GRAPH_DB_OVERRIDE_LOCK:
            cache_dir.mkdir(parents=True, exist_ok=True)
            if leases is not None:
                step = "lease"
                lease = cache_dir / (
                    f"{_CANDIDATE_OVERLAY_LEASE_PREFIX}{os.getpid()}."
                    f"{secrets.token_hex(8)}"
                )
                try:
                    lease.write_bytes(b"")
                except FileNotFoundError:
                    # Swept between mkdir and the lease: recreate it once.
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    lease.write_bytes(b"")
                leases.append(lease)
            if db_path.is_symlink():
                raise _CandidateOverlayError("candidate_overlay_cache_symlink")
            for attempt in range(2):
                step = "prepare"
                ready = (
                    db_path.is_file()
                    and db_path.stat().st_size > 0
                    and worker_tools._rework_overlay_snapshot_digest(db_path)
                    == snapshot_digest
                )
                if not ready:
                    _build_candidate_overlay(
                        root, cache_dir, candidate, changed_paths, db_path,
                        snapshot_digest, canonical.db_path,
                    )
                step = "open"
                try:
                    _verify_overlay_opens(db_path)
                    break
                except (
                    source_graph_partition.PartitionError,
                    source_graph.SourceGraphError,
                    OSError,
                    sqlite3.Error,
                ):
                    if not ready or attempt:
                        raise
                    # A cached overlay that no longer opens (its pin or bytes
                    # removed underneath it) is rebuilt once, never served.
                    db_path.unlink(missing_ok=True)
    except _CandidateOverlayBuildStepError as exc:
        cause = exc.__cause__ if exc.__cause__ is not None else exc
        raise _CandidateOverlayError(
            _build_failed_reason(exc.step, cause), message=str(cause),
        ) from cause
    except (
        source_graph_partition.PartitionError,
        source_graph.SourceGraphError,
        OSError,
        sqlite3.Error,
    ) as exc:
        raise _CandidateOverlayError(
            _build_failed_reason(step, exc), message=str(exc),
        ) from exc
    return worker_tools.AuthorityBinding(
        db_path=db_path,
        authority_source="candidate_overlay",
        authority_state="manager_review_readonly",
        authority_repo=candidate.path,
        target_request_id=candidate.request_id,
        target_task_id=candidate.task_id,
        packet_sha256=snapshot_digest,
    )


# NF-2026-02535: the candidate worktree is not the canonical tree, so a canonical
# bounded Read cannot reach it. The recipe ids come from manager_operator_recipes
# (the hand command they replace is the lookup key); only the MCP tool name of
# the candidate tree reader, defined by its server function, is named here.
_CANDIDATE_READ_HAND_COMMAND = "reading candidate worktree files"
_CANDIDATE_TREE_TOOL = "aiworkhub_manager_candidate_tree"
_CANDIDATE_FALLBACK_REASONS = frozenset(
    {"excluded_by_policy", "not_yet_indexed", "policy_unreadable"}
)


def _candidate_unsupported_fallback(reply: Any) -> Any:
    """Point an unsupported/excluded candidate reply at the candidate-tree readers.

    Only a reply that already carries the engine's canonical ``fallback`` (bodygrep
    ``unsupported_target`` or a file-mode policy/index miss) is rewritten; every
    other reply, and any deny refusal, is returned untouched.
    """

    from . import source_graph

    if not isinstance(reply, dict):
        return reply
    content = reply.get("content")
    if not isinstance(content, dict) or "fallback" not in content:
        return reply
    if (
        content.get("result_state") != source_graph.BODYGREP_UNSUPPORTED_TARGET_STATE
        and content.get("reason") not in _CANDIDATE_FALLBACK_REASONS
    ):
        return reply
    recipe_id = dict(manager_operator_recipes.HAND_COMMAND_RECIPES)[
        _CANDIDATE_READ_HAND_COMMAND
    ]
    fallback = (
        f"read the candidate file with {manager_operator_recipes.RECIPE_RUN_TOOL} "
        f"(recipe {recipe_id}) or {_CANDIDATE_TREE_TOOL}(request_id); a canonical "
        "Read does not see the candidate tree; "
        f"record the Source Graph reason '{content.get('reason')}'"
    )
    return {**reply, "fallback": fallback, "content": {**content, "fallback": fallback}}


# NF-2026-03271: the modes whose manager reply drops the fields that only repeat their expected value.
_CONSTANT_FIELD_MODES = frozenset({"bodygrep", "body", "lines", "function"})
_CONSTANT_FIELD_FLAGS = ("truncated", "internal_truncated", "outer_truncated")


def _same_path(left: Any, right: Any) -> bool:
    return (
        isinstance(left, str) and isinstance(right, str) and bool(left) and bool(right)
        and os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))
    )


def _trim_constant_fields(reply: Any, mode: str) -> Any:
    """The manager's view of a Source Graph reply: a field that only repeats its expected
    value is dropped, any other value (candidate overlay, truncated, cache hit, other
    repository, declared stage, a page of a paged reply) stays.

    This is the one reply boundary.  Every internal reader sees the full record first:
    the cache store/replay, the continuation store and the HMAC audit row live inside
    ``worker_tools.source_graph_query``, ``_candidate_unsupported_fallback`` runs inside
    ``call``, and the retrieval eval asks with ``compact_replay=False``.  Nothing is
    mutated in place: the cached result shares its nested ``content`` with this reply.
    """

    if mode not in _CONSTANT_FIELD_MODES or not isinstance(reply, dict) or reply.get("ok") is not True:
        return reply
    from . import source_graph
    from . import source_graph_lean_bodygrep as lean_bodygrep

    trimmed = dict(reply)
    paged = "page_index" in trimmed
    # A cache hit, a truncated result or a page of a paged reply keeps its size and hash fields.
    plain = (
        trimmed.get("cache_hit") is not True and not paged and trimmed.get("truncated") is not True
    )
    for key, expected in (
        ("tool", "source_graph"), ("result_state", "complete"), ("authority_source", "canonical"),
        ("index_revision", source_graph.BUILD_REVISION), ("surface", "manager_mcp"),
    ):
        if trimmed.get(key) == expected:
            del trimmed[key]
    for key in ("cache_hit", *_CONSTANT_FIELD_FLAGS):
        if trimmed.get(key) is False and (key == "cache_hit" or not paged):
            del trimmed[key]
    if plain:
        trimmed.pop("bytes", None)
        trimmed.pop("content_sha256", None)
    if trimmed.get("workflow_stage_source") == "inferred":
        del trimmed["workflow_stage_source"]
        trimmed.pop("workflow_stage", None)
    manager = trimmed.get("manager")
    if isinstance(manager, dict):
        # The route identity goes with the authority repo, unless the answer came from another repository.
        if "authority_repo" not in trimmed or _same_path(trimmed["authority_repo"], manager.get("repo")):
            trimmed.pop("authority_repo", None)
            del trimmed["manager"]
    content = trimmed.get("content")
    if mode == "bodygrep" and isinstance(content, dict) and content.get("files_only") is True:
        query, target = lean_bodygrep.envelope_pair(trimmed)
        trimmed["content"] = lean_bodygrep.without_constant_fields(content, query, target)
    return trimmed


def source_graph_query(
    *,
    mode: worker_tools.SourceGraphMode,
    query: str,
    budget: int = 64,
    target: str | None = None,
    cursor: str | None = None,
    continuation_cursor: str | None = None,
    bundle_type: worker_tools.SourceGraphBundleType = "explore",
    workflow_stage: worker_tools.WorkflowStage = "unspecified",
    compact_replay: bool = True,
    files_only: bool = False,
    request_id: str | None = None,
) -> dict[str, Any]:
    if mode == "diff" and request_id is not None:
        # ``diff`` reads the registered worktree itself, never a sealed
        # overlay: ``request_id`` only names it when ``target`` does not.
        wanted = str(request_id).strip()
        if target is not None and str(target).strip() != wanted:
            return _invoke(lambda _ctx: {
                "ok": False, "error": "diff_target_request_id_mismatch",
                "request_id": wanted, "target": target,
            }, target=target)
        target, request_id = wanted, None

    def call(ctx: worker_tools.WorkerToolContext) -> dict[str, Any]:
        if request_id is None:
            return worker_tools.source_graph_query(
                ctx, mode=mode, query=query, budget=budget,
                target=target, cursor=cursor,
                continuation_cursor=continuation_cursor,
                bundle_type=bundle_type, workflow_stage=workflow_stage,
                compact_replay=compact_replay, files_only=files_only,
            )
        from . import source_graph_partition

        wanted = str(request_id).strip()
        # The lease keeps a concurrent sweep (another manager process building
        # another candidate) from removing this request dir while it is being
        # built, verified or read -- the measured ``unable to open database
        # file`` cause (NF-2026-02363).  Released however the query ends.
        leases: list[Path] = []
        try:
            try:
                if not wanted:
                    raise _CandidateOverlayError("request_id_required")
                binding = _candidate_overlay_binding(ctx, wanted, leases=leases)
            except _CandidateOverlayError as exc:
                return _candidate_overlay_unavailable(exc, wanted)
            ctx = dataclasses.replace(ctx, source_graph_binding_override=binding)
            partial = _read_overlay_partial(binding.db_path)
            try:
                reply = worker_tools.source_graph_query(
                    ctx, mode=mode, query=query, budget=budget,
                    target=target, cursor=cursor,
                    continuation_cursor=continuation_cursor,
                    bundle_type=bundle_type, workflow_stage=workflow_stage,
                    compact_replay=compact_replay, files_only=files_only,
                )
            except (
                source_graph_partition.PartitionError, OSError, sqlite3.Error,
            ) as exc:
                return _candidate_overlay_unavailable(_CandidateOverlayError(
                    _build_failed_reason("query", exc), message=str(exc),
                ), wanted)
            reason = str(reply.get("reason") or "") if isinstance(reply, dict) else ""
            if reason and reply.get("ok") is False and reason.casefold().startswith(
                _SQLITE_OPEN_FAILURE_MESSAGES
            ):
                # A bare sqlite message from the engine names neither the step
                # nor the class; never hand it to the caller as the reason.
                return _candidate_overlay_unavailable(_CandidateOverlayError(
                    "candidate_overlay_build_failed:query:-:OperationalError",
                    message=reason,
                ), wanted)
            reply = _candidate_unsupported_fallback(reply)
            if partial is not None and isinstance(reply, dict):
                reply = {**reply, "candidate_overlay_partial": partial}
            return reply
        finally:
            for lease in leases:
                lease.unlink(missing_ok=True)

    reply = _invoke(call, target=target)
    # compact_replay=False is the internal-reader switch (retrieval eval): it keeps the full record.
    return _trim_constant_fields(reply, mode) if compact_replay else reply


def _own_decision_source_ids(route: dict[str, Any]) -> tuple[str, ...]:
    """Every ``source_id`` this verified route's review decisions are stored under.

    The decision writer names a session ``session_id or thread_id`` while
    ``_manager_context`` prefers ``thread_id``, and an open Manager Chat seat
    moves the Codex identity to ``codex_route``.  All of them are this caller.
    """
    source_ids: list[str] = []
    for identity in (route.get("manager_route"), route.get("codex_route")):
        if not isinstance(identity, dict):
            continue
        provider = str(identity.get("provider") or route.get("provider") or "").strip()[:64]
        for key in ("session_id", "thread_id"):
            session_id = str(identity.get(key) or "").strip()[:256]
            if provider and session_id:
                source_ids.append(
                    f"manager:{provider}:{session_id}:{learning_commit_store.DECISION_EVENT_TOPIC}"
                )
    return tuple(dict.fromkeys(source_ids))


def session_current_state(*, topic: str = "management", limit: int = 12) -> dict[str, Any]:
    route = core.manager_bootstrap()
    context, manager = _manager_context(topic=topic, route=route)
    if context is None:
        return manager
    result = dict(worker_tools.session_current_state(
        context, limit=limit, decision_source_ids=_own_decision_source_ids(route),
    ))
    result["session_id"] = manager["session_id"]
    result["manager"] = manager
    result["surface"] = "manager_mcp"
    return result


def _repair_memory_fts(repo: Path) -> dict[str, Any]:
    """Repair a missing ``memories_fts`` on the canonical memory DB; never raise.

    The repair is DDL on the canonical store, so it passes the same manager
    write gate as ``_write_invoke``: with the gate closed the store is not
    opened at all and the search reports its own result.
    ``context_writes.ensure_memories_fts`` is a bounded no-op once the index
    exists.  Any failure comes back as a bounded outcome for the caller to
    attach: the repair is best-effort and must not crash the search it serves.
    """
    try:
        if not feature_settings.enabled(repo, "ai_memory"):
            return {"ok": True, "created": False, "reason": "ai_memory_disabled"}
        if not core.writes_allowed():
            return {"ok": True, "created": False, "reason": "write_gate_closed"}
        outcome = context_writes.ensure_memories_fts(repo)
    except Exception as exc:
        return {"ok": False, "error": "fts_repair_raised", "detail": f"{type(exc).__name__}: {exc}"[:160]}
    if not isinstance(outcome, dict):
        return {"ok": False, "error": "fts_repair_invalid_outcome"}
    return outcome


_SYNC_FEATURE = {"memory": "ai_memory", "kb": "knowledge_base"}


def _sync_before_read(repo: Path, kind: str) -> dict[str, Any] | None:
    """Import the git-merged shared journal before a manager KB/AI-memory read.

    Returns a receipt worth attaching to the read result (rows applied,
    malformed lines, a failure, or an import the closed write gate deferred),
    else None.  A failed import never fails the read: the read answers from
    the local store and names the import failure beside it.
    """
    if not feature_settings.enabled(repo, _SYNC_FEATURE[kind]):
        return None
    if not core.writes_allowed():
        pending = context_sync.status(repo, kind)
        if pending.get("pending"):
            return {"ok": False, "kind": kind, "error": "write_gate_closed_import_deferred"}
        return None
    receipt = context_sync.import_journal(repo, kind)
    return receipt if context_sync.needs_attention(receipt) else None


def _synced_read(
    kind: str, call: Callable[[worker_tools.WorkerToolContext], dict[str, Any]],
) -> Callable[[worker_tools.WorkerToolContext], dict[str, Any]]:
    def read(ctx: worker_tools.WorkerToolContext) -> dict[str, Any]:
        sync = _sync_before_read(ctx.authority_repo, kind)
        result = dict(call(ctx))
        if sync is not None:
            result["context_sync"] = sync
        return result

    return read


def ai_memory_search(*, query: str, limit: int = 8) -> dict[str, Any]:
    def _search(ctx: worker_tools.WorkerToolContext) -> dict[str, Any]:
        # The worker-facing tool only reads the canonical store.  The manager
        # holds its authority, so a legacy or stranded store is repaired here,
        # once, before the query.  A failed repair leaves the search's own
        # ``fts_unavailable`` result in place, with the repair error attached.
        repair = _repair_memory_fts(ctx.authority_repo)
        result = _synced_read(
            "memory", lambda inner: worker_tools.ai_memory_search(inner, query=query, limit=limit)
        )(ctx)
        if not repair.get("ok"):
            result["fts_repair"] = repair
        return result

    return _invoke(_search)


def ai_memory_get(*, key: str) -> dict[str, Any]:
    return _invoke(_synced_read("memory", lambda ctx: worker_tools.ai_memory_get(ctx, key=key)))


def ai_memory_related(*, key: str) -> dict[str, Any]:
    return _invoke(_synced_read("memory", lambda ctx: worker_tools.ai_memory_related(ctx, key=key)))


MEMORY_REVIEW_SCHEMA_ID = "aiworkhub.memory_review.v1"
_MEMORY_REVIEW_SCAN_CAP = 5000
_MEMORY_REVIEW_MAX_BYTES = 16 * 1024
_MEMORY_REVIEW_VALUE_CHARS = 200
_MEMORY_REVIEW_UNKNOWN_EXAMPLES = 5
_MEMORY_REVIEW_JACCARD = 0.8
_MEMORY_REVIEW_COMPARISON_CAP = 200_000
_MEMORY_REVIEW_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def _clamp_int(raw: Any, *, default: int, low: int, high: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _review_text(raw: Any) -> tuple[str, bool]:
    text = str(raw or "")
    if len(text) > _MEMORY_REVIEW_VALUE_CHARS:
        return text[:_MEMORY_REVIEW_VALUE_CHARS], True
    return text, False


def _parse_memory_timestamp(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def memory_review_from_connection(
    con: sqlite3.Connection, *, limit: int = 20, stale_days: int = 90,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Propose supersede candidates from active memories; never writes."""
    limit = _clamp_int(limit, default=20, low=1, high=50)
    stale_days = _clamp_int(stale_days, default=90, low=1, high=36500)
    now = now or datetime.now(timezone.utc)
    report: dict[str, Any] = {
        "ok": True, "schema_id": MEMORY_REVIEW_SCHEMA_ID, "limit": limit,
        "stale_days": stale_days, "timestamps_available": False, "scanned": 0,
        "scan_cap": _MEMORY_REVIEW_SCAN_CAP, "scan_truncated": False,
        "unknown_age": {"count": 0, "example_keys": []},
        "unparseable_timestamps": 0,
        "candidate_counts": {"stale": 0, "key_collision": 0, "near_duplicate": 0},
        "candidates": [], "candidates_omitted": 0, "truncated": False,
    }
    tables = {
        str(row[0]) for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "memories" not in tables:
        return report
    columns = {str(row[1]) for row in con.execute("PRAGMA table_info(memories)")}
    ts_columns = [c for c in ("updated_at", "created_at") if c in columns]
    report["timestamps_available"] = bool(ts_columns)
    updated_sql = "m.updated_at" if "updated_at" in columns else "NULL"
    created_sql = "m.created_at" if "created_at" in columns else "NULL"
    if "context_entity_state" in tables:
        state_join = (
            "LEFT JOIN context_entity_state s ON s.entity_type='memory' AND s.entity_id=m.id "
            "WHERE COALESCE(s.status,'active')='active' "
        )
    else:
        state_join = ""
    rows = con.execute(
        f"SELECT m.id,m.key,m.value,m.tags,{updated_sql},{created_sql} FROM memories m "
        f"{state_join}ORDER BY m.id DESC LIMIT ?",
        (_MEMORY_REVIEW_SCAN_CAP + 1,),
    ).fetchall()
    if len(rows) > _MEMORY_REVIEW_SCAN_CAP:
        rows = rows[:_MEMORY_REVIEW_SCAN_CAP]
        report["scan_truncated"] = True
    report["scanned"] = len(rows)
    value_truncated = False

    def clip(raw: Any) -> str:
        nonlocal value_truncated
        text, cut = _review_text(raw)
        value_truncated = value_truncated or cut
        return text

    stale: list[tuple[float, dict[str, Any]]] = []
    unknown_keys: list[str] = []
    unknown_count = 0
    unparseable = 0
    by_key: dict[str, list[Any]] = {}
    by_tag: dict[str, list[tuple[Any, frozenset[str]]]] = {}
    cutoff_days = float(stale_days)
    for row in rows:
        memory_id, key, value, tags, updated_at, created_at = row
        key = str(key or "")
        by_key.setdefault(key, []).append(row)
        tokens = frozenset(_MEMORY_REVIEW_TOKEN_RE.findall(str(value or "").lower()))
        if tokens:
            for tag in {t.strip().lower() for t in str(tags or "").split(",") if t.strip()}:
                by_tag.setdefault(tag, []).append((row, tokens))
        stamp_column, stamp = next(
            ((name, raw) for name, raw in (("updated_at", updated_at), ("created_at", created_at)) if raw),
            ("", None),
        )
        if stamp is None:
            unknown_count += 1
            if len(unknown_keys) < _MEMORY_REVIEW_UNKNOWN_EXAMPLES and key not in unknown_keys:
                unknown_keys.append(key)
            continue
        parsed = _parse_memory_timestamp(stamp)
        if parsed is None:
            unparseable += 1
            continue
        age_days = (now - parsed).total_seconds() / 86400.0
        if age_days > cutoff_days:
            stale.append((age_days, {
                "reason": "stale", "keys": [key],
                "evidence": {
                    "memory_id": int(memory_id), "timestamp_column": stamp_column,
                    "timestamp": str(stamp), "age_days": round(age_days, 1),
                    "stale_days": stale_days, "value": clip(value),
                },
            }))
    report["unknown_age"] = {
        "count": unknown_count, "example_keys": [clip(k) for k in unknown_keys],
    }
    report["unparseable_timestamps"] = unparseable

    candidates: list[dict[str, Any]] = [
        item for _age, item in sorted(stale, key=lambda pair: (-pair[0], pair[1]["keys"][0]))
    ]
    counts = report["candidate_counts"]
    counts["stale"] = len(candidates)

    collisions = []
    for key in sorted(k for k, group in by_key.items() if len(group) > 1):
        group = by_key[key]
        collisions.append({
            "reason": "key_collision", "keys": [clip(key)],
            "evidence": {
                "active_rows": len(group),
                "memories": [
                    {"memory_id": int(r[0]), "value": clip(r[2])} for r in group[:5]
                ],
            },
        })
    counts["key_collision"] = len(collisions)
    candidates.extend(collisions)

    duplicates: dict[tuple[int, int], dict[str, Any]] = {}
    comparisons = 0
    for tag in sorted(by_tag):
        group = by_tag[tag]
        for i, (row_a, tokens_a) in enumerate(group):
            for row_b, tokens_b in group[i + 1:]:
                if comparisons >= _MEMORY_REVIEW_COMPARISON_CAP:
                    report["truncated"] = True
                    break
                comparisons += 1
                if str(row_a[1]) == str(row_b[1]):
                    continue
                smaller, larger = sorted((len(tokens_a), len(tokens_b)))
                if smaller / larger < _MEMORY_REVIEW_JACCARD:
                    continue
                jaccard = len(tokens_a & tokens_b) / len(tokens_a | tokens_b)
                if jaccard < _MEMORY_REVIEW_JACCARD:
                    continue
                pair = tuple(sorted((int(row_a[0]), int(row_b[0]))))
                entry = duplicates.get(pair)
                if entry is None:
                    first, second = (row_a, row_b) if int(row_a[0]) < int(row_b[0]) else (row_b, row_a)
                    duplicates[pair] = {
                        "reason": "near_duplicate", "keys": [clip(first[1]), clip(second[1])],
                        "evidence": {
                            "jaccard": round(jaccard, 3), "shared_tags": [tag],
                            "memory_ids": [int(first[0]), int(second[0])],
                            "values": [clip(first[2]), clip(second[2])],
                        },
                    }
                else:
                    entry["evidence"]["shared_tags"].append(tag)
    ordered_duplicates = [duplicates[pair] for pair in sorted(duplicates)]
    counts["near_duplicate"] = len(ordered_duplicates)
    candidates.extend(ordered_duplicates)

    budget = context_graph.ReplyBudget(
        {**report, "candidates": [], "candidates_omitted": len(candidates), "truncated": False},
        _MEMORY_REVIEW_MAX_BYTES,
    )
    kept: list[dict[str, Any]] = []
    for candidate in candidates[:limit]:
        if not budget.take(candidate):
            report["truncated"] = True
            break
        kept.append(candidate)
    report["candidates"] = kept
    report["candidates_omitted"] = len(candidates) - len(kept)
    report["truncated"] = report["truncated"] or value_truncated
    return report


def memory_review_report(*, limit: int = 20, stale_days: int = 90) -> dict[str, Any]:
    def _review(ctx: worker_tools.WorkerToolContext) -> dict[str, Any]:
        if not feature_settings.enabled(ctx.authority_repo, "ai_memory"):
            return feature_settings.disabled_result("ai_memory")
        try:
            binding = worker_tools._resolve_authority_db(ctx, component="memory", db_id="memory")
            con = worker_tools._open_readonly_db(binding.db_path, tool="ai_memory_review")
        except worker_tools.WorkerToolError as exc:
            return {"ok": False, "error": str(exc)[:160]}
        try:
            return memory_review_from_connection(con, limit=limit, stale_days=stale_days)
        except sqlite3.Error as exc:
            return {"ok": False, "error": f"memory_review_query_failed:{exc}"[:160]}
        finally:
            con.close()

    return _invoke(_review)


def kb_search(*, query: str, limit: int = 8) -> dict[str, Any]:
    return _invoke(_synced_read("kb", lambda ctx: worker_tools.kb_search(ctx, query=query, limit=limit)))


def kb_get(*, key: str) -> dict[str, Any]:
    return _invoke(_synced_read("kb", lambda ctx: worker_tools.kb_get(ctx, key=key)))


def kb_related(*, key: str) -> dict[str, Any]:
    return _invoke(_synced_read("kb", lambda ctx: worker_tools.kb_related(ctx, key=key)))


def _context_graph_reply_bytes(manager: dict[str, Any]) -> int:
    """The Context Graph reply cap less the manager identity this surface adds to the reply."""
    return context_graph.REPLY_MAX_BYTES - context_graph.json_bytes(
        {"manager": manager, "surface": "manager_mcp"}
    )


def context_graph_search(
    *, query: str, limit: int = 12,
    roles: list[str] | None = None, event_types: list[str] | None = None,
    exclude_event_types: list[str] | None = None, since: str = "", thread_id: str = "",
    cursor: str = "", full: bool = False,
) -> dict[str, Any]:
    context, manager = _manager_context()
    if context is None:
        return manager
    try:
        result = context_graph.search(
            context.authority_repo, query, limit=limit, roles=roles, event_types=event_types,
            exclude_event_types=exclude_event_types, since=since, thread_id=thread_id,
            cursor=cursor, full=full, max_bytes=_context_graph_reply_bytes(manager),
        )
        context_graph.record_query_telemetry(
            context.authority_repo, operation="search", result=result, continued=bool(cursor)
        )
    except (context_graph.ContextGraphError, OSError, sqlite3.Error) as exc:
        result = {"ok": False, "error": str(exc)[:240]}
    return {**result, "manager": manager, "surface": "manager_mcp"}


def context_graph_range(
    *, thread_id: str, around_event_id: int, before: int = 5, after: int = 5,
    roles: list[str] | None = None, event_types: list[str] | None = None,
    exclude_event_types: list[str] | None = None, since: str = "",
    cursor: str = "", full: bool = False,
) -> dict[str, Any]:
    context, manager = _manager_context()
    if context is None:
        return manager
    try:
        result = context_graph.get_range(
            context.authority_repo,
            thread_id=thread_id,
            around_event_id=around_event_id,
            before=before,
            after=after,
            roles=roles,
            event_types=event_types,
            exclude_event_types=exclude_event_types,
            since=since,
            cursor=cursor,
            full=full,
            max_bytes=_context_graph_reply_bytes(manager),
        )
        context_graph.record_query_telemetry(
            context.authority_repo, operation="range", result=result
        )
        # A later page continues a read that was already counted as a follow-up.
        if result.get("ok") and not cursor:
            context_graph.record_followup(context.authority_repo, event_id=around_event_id)
    except (context_graph.ContextGraphError, OSError, sqlite3.Error) as exc:
        result = {"ok": False, "error": str(exc)[:240]}
    return {**result, "manager": manager, "surface": "manager_mcp"}


def context_graph_related(
    *, node_id: str, limit: int = 20,
    roles: list[str] | None = None, event_types: list[str] | None = None,
    exclude_event_types: list[str] | None = None, since: str = "", thread_id: str = "",
    cursor: str = "",
) -> dict[str, Any]:
    context, manager = _manager_context()
    if context is None:
        return manager
    node_id = str(node_id).strip()
    try:
        result = context_graph.related(
            context.authority_repo, node_id=node_id, limit=limit, roles=roles,
            event_types=event_types, exclude_event_types=exclude_event_types, since=since,
            thread_id=thread_id, cursor=cursor, max_bytes=_context_graph_reply_bytes(manager),
        )
        context_graph.record_query_telemetry(
            context.authority_repo, operation="related", result=result
        )
        if result.get("ok") and not cursor:
            context_graph.record_followup(context.authority_repo, node_id=node_id)
    except (context_graph.ContextGraphError, OSError, sqlite3.Error) as exc:
        result = {"ok": False, "error": str(exc)[:240]}
    return {**result, "manager": manager, "surface": "manager_mcp"}


def context_graph_event_write(
    *, role: str, event_type: str, content: str, source_ref: str,
    idempotency_key: str, task_id: str = "", metadata: dict[str, Any] | None = None,
    thread_id: str = "", session_id: str = "", provider: str = "",
) -> dict[str, Any]:
    context, manager = _manager_context()
    if context is None:
        return manager
    if not core.writes_allowed():
        return {"ok": False, "error": "write_gate_closed", "manager": manager, "surface": "manager_mcp"}
    bound_thread = thread_id.strip() or str(manager["session_id"])
    bound_session = session_id.strip() or bound_thread
    bound_provider = provider.strip() or str(manager["provider"])
    # NF-2026-02822: this tool always writes to the canonical authority ledger; a fake,
    # test, mock or stub provider belongs to no real session and leaves no row there.
    if context_graph.is_test_provider(bound_provider):
        return {
            "ok": False,
            "error": f"context_graph_test_provider_refused:{bound_provider}"[:240],
            "manager": manager,
            "surface": "manager_mcp",
        }
    try:
        result = context_graph.append_event(
            context.authority_repo,
            thread_id=bound_thread,
            session_id=bound_session,
            provider=bound_provider,
            role=role,
            event_type=event_type,
            content=content,
            source_ref=source_ref,
            idempotency_key=idempotency_key,
            task_id=task_id,
            metadata=metadata,
        )
    except (context_graph.ContextGraphError, OSError, sqlite3.Error) as exc:
        result = {"ok": False, "error": str(exc)[:240]}
    return {**result, "manager": manager, "surface": "manager_mcp"}


TOPIC_CLOSE_EVENT_TYPE = "topic_closed"
TOPIC_CLOSE_TOPIC_LIMIT = 200
TOPIC_CLOSE_OUTCOME_LIMIT = 500


def topic_close(*, topic: str, outcome: str) -> dict[str, Any]:
    """Mark one owner thread closed: one ``topic_closed`` Context Graph event per (session, topic).

    The idempotency key is derived from the verified manager session and the
    normalized topic, so a repeat returns the stored event and writes nothing.
    Refused, with nothing written, without a verified manager, with the write
    gate closed, or with the Context Graph disabled (the writer's own refusals).
    """
    context, manager = _manager_context()
    if context is None:
        return manager
    bounded_topic = " ".join(str(topic or "").split())[:TOPIC_CLOSE_TOPIC_LIMIT]
    if not bounded_topic:
        return {"ok": False, "error": "topic_required", "manager": manager, "surface": "manager_mcp"}
    bounded_outcome = " ".join(str(outcome or "").split())[:TOPIC_CLOSE_OUTCOME_LIMIT]
    digest = hashlib.sha256(
        f"{manager['session_id']}\0{bounded_topic}".encode("utf-8")
    ).hexdigest()[:48]
    return context_graph_event_write(
        role="manager",
        event_type=TOPIC_CLOSE_EVENT_TYPE,
        content=bounded_outcome,
        source_ref="aiworkhub_manager_topic_close",
        idempotency_key=f"{TOPIC_CLOSE_EVENT_TYPE}:{digest}",
        metadata={"topic": bounded_topic},
    )


def context_graph_rebuild() -> dict[str, Any]:
    context, manager = _manager_context()
    if context is None:
        return manager
    if not core.writes_allowed():
        return {"ok": False, "error": "write_gate_closed", "manager": manager, "surface": "manager_mcp"}
    try:
        result = context_graph.rebuild_projection(context.authority_repo)
    except (context_graph.ContextGraphError, OSError, sqlite3.Error) as exc:
        result = {"ok": False, "error": str(exc)[:240]}
    return {**result, "manager": manager, "surface": "manager_mcp"}


def workforce_catalog_read() -> dict[str, Any]:
    def call(ctx: worker_tools.WorkerToolContext) -> dict[str, Any]:
        return workforce_catalog.build_routing_catalog(ctx.authority_repo)

    return _invoke(
        call
    )


def workforce_rank(
    *,
    task_id: str,
    kinds: list[str],
    risk: str = "medium",
    context_tokens: int = 0,
    tool_needs: list[str] | None = None,
    quality_floor: float = 0.0,
) -> dict[str, Any]:
    def call(ctx: worker_tools.WorkerToolContext) -> dict[str, Any]:
        task = workforce_router.TaskRequirements.build(
            task_id=task_id,
            repo_id=core.repository_current().get("repo_id") or "unknown",
            kinds=kinds,
            risk=risk,
            context_tokens=context_tokens,
            tool_needs=tool_needs or [],
            quality_floor=quality_floor,
        )
        snapshot = workforce_catalog.build_routing_catalog(ctx.authority_repo)
        # NF-2026-02830: the manager rank offers only routes it can prove serve the card.
        return workforce_catalog.rank_task(
            ctx.authority_repo, task, catalog=snapshot, require_capability_evidence=True
        )

    return _invoke(call)


def workforce_upsert(*, worker: dict[str, Any]) -> dict[str, Any]:
    """Create or update one worker and report whether the repository lets it launch.

    The reply carries ``launchable``, ``blocked_by``, ``policy_identity`` and
    ``blocked_policy_keys``.  ``blocked_by="repository_model_policy"`` means
    ``.aiworkhub/config/models.json`` keeps the route off; pass
    ``worker["policy_enabled"]`` (true/false) to switch this worker's model leaf
    through the audited model-settings path.  A provider-level switch that is
    off stays off and keeps being reported.  ``launchable`` covers repository
    configuration of the declared adapter only, not host readiness or failure
    circuits; ``policy_open_fallbacks`` names the adapters a blocked worker can
    still launch through.
    """
    return _write_invoke(
        lambda repo, actor: workforce_catalog.upsert_worker(repo, worker, actor=actor),
        topic="workforce",
    )


def session_write(
    *, action: context_writes.SessionAction, topic: str, content: str,
    idempotency_key: str, provenance: str, document_id: int | None = None,
) -> dict[str, Any]:
    context, manager = _manager_context(topic=topic)
    if context is not None and not feature_settings.enabled(context.authority_repo, "session_manager"):
        return {**feature_settings.disabled_result("session_manager"), "manager": manager, "surface": "manager_mcp"}
    return _write_invoke(
        lambda repo, actor: context_writes.session_write(
            repo, actor=actor, action=action, topic=topic, content=content,
            idempotency_key=idempotency_key, provenance=provenance,
            document_id=document_id,
        ),
        topic=topic,
    )


def ai_memory_write(
    *, action: context_writes.MemoryAction, key: str, value: str = "",
    tags: str = "", scope: str = "project", idempotency_key: str,
    provenance: str,
) -> dict[str, Any]:
    context, manager = _manager_context()
    if context is not None and not feature_settings.enabled(context.authority_repo, "ai_memory"):
        return {**feature_settings.disabled_result("ai_memory"), "manager": manager, "surface": "manager_mcp"}
    return _write_invoke(
        lambda repo, actor: context_writes.memory_write(
            repo, actor=actor, action=action, key=key, value=value, tags=tags,
            scope=scope, idempotency_key=idempotency_key, provenance=provenance,
        )
    )


def kb_write(
    *, action: context_writes.KbAction, key: str, title: str = "", body: str = "",
    category: str = "", tags: str = "", source_refs: str = "",
    replacement_key: str = "", idempotency_key: str, provenance: str,
) -> dict[str, Any]:
    context, manager = _manager_context()
    if context is not None and not feature_settings.enabled(context.authority_repo, "knowledge_base"):
        return {**feature_settings.disabled_result("knowledge_base"), "manager": manager, "surface": "manager_mcp"}
    return _write_invoke(
        lambda repo, actor: context_writes.kb_write(
            repo, actor=actor, action=action, key=key, title=title, body=body,
            category=category, tags=tags, source_refs=source_refs,
            replacement_key=replacement_key, idempotency_key=idempotency_key,
            provenance=provenance,
        )
    )


# ---------------------------------------------------------------------------
# NF-2026-02366: learning mining runs OFF the accept reply path.
#
# Field 0.13.9 measured mining at 11-120 s inside every accepted
# ``learning_commit``, with an identical result each time.
# ``learning_commit`` now only schedules: one single-flight daemon thread per
# repository runs the recipe miner; an accept arriving while a run is in
# flight coalesces into exactly one follow-up run. Before mining, the miner's
# input digest (what ``mine`` reads) and state digest (the registry/proposals
# it is compared against) are checked against the last COMPLETED run persisted
# under ``.aiworkhub/runtime``; unchanged -> ``skipped_unchanged`` with the
# last result, and the mine is not called. A digest that cannot be computed
# never skips (unknown is never "unchanged"), and a failed mine is never
# persisted, so it is retried on the next accept. Every outcome stays
# advisory: nothing here can touch the commit's own ``ok``/``failures``.
#
# NF-2026-03099: the automatic skill lane is gone (manual skill mining stays
# available as ``aiworkhub_manager_skill_mine``). A state file written by an
# older version may still hold a ``skill_mining`` entry; only kinds returned
# by ``_mining_kinds`` are ever read from it, so that entry is ignored.
# ---------------------------------------------------------------------------

_MINING_STATE_RELATIVE = Path(".aiworkhub") / "runtime" / "learning_mining_state.json"
_MINING_STATE_SCHEMA_ID = "aiworkhub.learning_mining_state.v1"
_MINING_STATE_MAX_BYTES = 1 << 20
# Bound on remembered idle repositories; a manager process serves one.
_MINING_MAX_SLOTS = 64


@dataclasses.dataclass
class _MiningSlot:
    running: bool = False
    pending: bool = False
    runs: int = 0
    last: dict[str, Any] = dataclasses.field(default_factory=dict)


_MINING_COND = threading.Condition()
_MINING_SLOTS: dict[str, _MiningSlot] = {}


def _mining_kinds() -> tuple[tuple[str, Any, Callable[[Path], dict[str, Any]]], ...]:
    from . import recipe_miner

    # Resolved per run, never bound at import, so the advisory wrapper stays
    # the single owner of mining+proposing.
    return (
        ("recipe_mining", recipe_miner, recipe_miner.auto_mine_and_propose),
    )


def _mining_state_path(repo: Path) -> Path:
    return Path(repo) / _MINING_STATE_RELATIVE


def _load_mining_state(repo: Path) -> dict[str, Any]:
    """Persisted per-kind state; absent, oversized or malformed is empty."""
    try:
        with _mining_state_path(repo).open("rb") as handle:
            raw = handle.read(_MINING_STATE_MAX_BYTES + 1)
    except OSError:
        return {}
    if len(raw) > _MINING_STATE_MAX_BYTES:
        return {}
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(document, dict) or document.get("schema_id") != _MINING_STATE_SCHEMA_ID:
        return {}
    kinds = document.get("kinds")
    return dict(kinds) if isinstance(kinds, dict) else {}


def _save_mining_state(repo: Path, kinds: dict[str, Any]) -> None:
    path = _mining_state_path(repo)
    payload = json.dumps(
        {"schema_id": _MINING_STATE_SCHEMA_ID, "kinds": kinds},
        sort_keys=True, default=str,
    ).encode("utf-8")
    if len(payload) > _MINING_STATE_MAX_BYTES:
        raise ValueError("learning_mining_state_too_large")
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temp.write_bytes(payload)
        atomic_replace(temp, path)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _mining_failure_result(kind: str, exc: BaseException) -> dict[str, Any]:
    return {
        "candidates": 0, "proposed": [], "already_proposed": [],
        "refused_by_reason": {"mining": f"{kind}_failed:{type(exc).__name__}"},
        "elapsed_ms": 0.0,
    }


def _run_one_mining(
    repo: Path, kind: str, miner: Any, mine_and_propose: Callable[[Path], dict[str, Any]]
) -> dict[str, Any]:
    started = time.monotonic()
    digest_error = ""
    try:
        input_digest = str(miner.mining_input_digest(repo))
        state_digest = str(miner.mining_state_digest(repo))
    except Exception as exc:  # noqa: BLE001 - an unknown digest only forces a mine
        input_digest = state_digest = ""
        digest_error = f"digest_failed:{type(exc).__name__}"
    stored = _load_mining_state(repo).get(kind)
    if (
        input_digest
        and isinstance(stored, dict)
        and stored.get("input_digest") == input_digest
        and stored.get("state_digest") == state_digest
        and isinstance(stored.get("result"), dict)
    ):
        return {
            "state": "skipped_unchanged",
            "input_digest": input_digest,
            "last_completed_at": stored.get("completed_at"),
            "result": stored["result"],
            "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
        }
    try:
        result = mine_and_propose(repo)
    except Exception as exc:  # noqa: BLE001 - mining is advisory, never fatal
        result = _mining_failure_result(kind, exc)
    if not isinstance(result, dict):
        result = _mining_failure_result(kind, TypeError("mining_result_not_a_mapping"))
    failed = "mining" in (result.get("refused_by_reason") or {})
    outcome: dict[str, Any] = {
        "state": "failed" if failed else "completed",
        "input_digest": input_digest,
        "result": result,
    }
    if digest_error:
        outcome["digest_error"] = digest_error
    if not failed and input_digest:
        try:
            # The state digest is re-read AFTER this run's own proposals, so the
            # next unchanged run compares against what it would actually see;
            # the input digest stays the one this run mined.
            post_state = str(miner.mining_state_digest(repo))
            kinds = _load_mining_state(repo)
            kinds[kind] = {
                "input_digest": input_digest,
                "state_digest": post_state,
                "result": result,
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }
            _save_mining_state(repo, kinds)
        except Exception as exc:  # noqa: BLE001 - unpersisted means "mine next time"
            outcome["persist_error"] = f"persist_failed:{type(exc).__name__}"
    outcome["elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)
    return outcome


def _run_learning_mining(repo: Path) -> dict[str, Any]:
    outcomes: dict[str, Any] = {}
    for kind, miner, mine_and_propose in _mining_kinds():
        try:
            outcomes[kind] = _run_one_mining(repo, kind, miner, mine_and_propose)
        except Exception as exc:  # noqa: BLE001 - one kind never blocks the other
            outcomes[kind] = {"state": "failed", "result": _mining_failure_result(kind, exc)}
    return outcomes


def _mining_worker(key: str, repo: Path) -> None:
    clean = False
    try:
        while True:
            outcomes = _run_learning_mining(repo)
            with _MINING_COND:
                slot = _MINING_SLOTS[key]
                slot.runs += 1
                slot.last = outcomes
                if slot.pending:
                    # Every accept that arrived during this run coalesces here.
                    slot.pending = False
                    continue
                slot.running = False
                clean = True
                _MINING_COND.notify_all()
                return
    finally:
        if not clean:
            with _MINING_COND:
                slot = _MINING_SLOTS[key]
                slot.running = False
                slot.pending = False
                slot.last = {"state": "failed", "error": "mining_worker_aborted"}
                _MINING_COND.notify_all()


def _prune_idle_mining_slots_locked(keep: str) -> None:
    if len(_MINING_SLOTS) < _MINING_MAX_SLOTS:
        return
    for key in [k for k, s in _MINING_SLOTS.items() if k != keep and not s.running]:
        del _MINING_SLOTS[key]
        if len(_MINING_SLOTS) < _MINING_MAX_SLOTS:
            return


def schedule_learning_mining(repo: Path | str) -> dict[str, Any]:
    """Schedule recipe mining for ``repo`` and return immediately.

    Single-flight per repository: when a run is already in flight this only
    marks one follow-up run (``coalesced: True``). The reply never waits for a
    mine; the decision to skip an unchanged digest is made by the run itself
    and is visible through :func:`wait_for_learning_mining` and in the next
    reply's ``previous_state``.
    """
    repo_path = Path(repo)
    key = str(repo_path.resolve())
    with _MINING_COND:
        _prune_idle_mining_slots_locked(key)
        slot = _MINING_SLOTS.setdefault(key, _MiningSlot())
        previous = dict(slot.last)
        coalesced = slot.running
        error = ""
        if coalesced:
            slot.pending = True
        else:
            slot.running = True
            thread = threading.Thread(
                target=_mining_worker, args=(key, repo_path),
                name="aiworkhub-learning-mining", daemon=True,
            )
            try:
                thread.start()
            except RuntimeError as exc:
                slot.running = False
                error = f"mining_schedule_failed:{type(exc).__name__}"
    replies: dict[str, Any] = {}
    for kind in ("recipe_mining",):
        last = previous.get(kind)
        reply: dict[str, Any] = {
            "state": "failed" if error else "scheduled",
            "coalesced": coalesced,
            "previous_state": last.get("state") if isinstance(last, dict) else None,
        }
        if error:
            reply["error"] = error
        replies[kind] = reply
    return replies


def wait_for_learning_mining(
    repo: Path | str | None = None, *, timeout: float | None = 60.0
) -> dict[str, Any]:
    """Block until mining for ``repo`` (or every repository) is idle.

    For deterministic tests and diagnostics only; the accept path never calls
    it. Returns ``idle`` (False when ``timeout`` elapsed first), the number of
    completed runs and the last per-kind outcomes.
    """
    key = str(Path(repo).resolve()) if repo is not None else None

    def _idle() -> bool:
        if key is not None:
            slot = _MINING_SLOTS.get(key)
            return slot is None or not slot.running
        return not any(slot.running for slot in _MINING_SLOTS.values())

    with _MINING_COND:
        idle = _MINING_COND.wait_for(_idle, timeout=timeout)
        slot = _MINING_SLOTS.get(key) if key is not None else None
        return {
            "idle": bool(idle),
            "runs": slot.runs if slot is not None else 0,
            **(dict(slot.last) if slot is not None else {}),
        }


def learning_commit(
    *,
    task_id: str,
    request_id: str,
    repo_area: str,
    outcome: str,
    evidence_ids: list[str],
    idempotency_key: str,
    provenance: str,
    root_cause_candidate: str = "",
    invariant_candidate: str = "",
    lesson_candidate: str = "",
    edge_candidates: list[dict[str, str]] | None = None,
    promote_ai_memory: bool = False,
    promote_context_graph: bool = False,
    promote_kb: bool = False,
) -> dict[str, Any]:
    """Commit one explicit manager learning decision after adjudication."""
    data = {
        "task_id": task_id,
        "repo_area": repo_area,
        "outcome": outcome,
        "evidence_ids": evidence_ids,
        "root_cause_candidate": root_cause_candidate or None,
        "invariant_candidate": invariant_candidate or None,
        "lesson_candidate": lesson_candidate or None,
        "edge_candidates": edge_candidates or [],
        "promotion_eligible_ai_memory": bool(promote_ai_memory),
        "promotion_eligible_context_graph": bool(promote_context_graph),
        "promotion_eligible_kb": bool(promote_kb),
    }
    result = _write_invoke(
        lambda repo, actor: learning_commit_store.commit_learning(
            repo,
            actor=actor,
            request_id=request_id,
            data=data,
            idempotency_key=idempotency_key,
            provenance=provenance,
        ),
        topic="learning_commit",
        task_id=task_id,
    )
    if result.get("commit_id") and result.get("outcome") == "accepted":
        from . import manager_skill_tools

        # Applicability evidence, never a claim that the procedure was invoked.
        # Retry even an idempotent learning commit: the optional projection may
        # have failed after its durable decision was committed.
        try:
            evidence = manager_skill_tools.add_learning_commit_evidence(
                task_id=result["task_id"], request_id=result["request_id"]
            )
        except Exception as exc:  # noqa: BLE001 - durable learning survives projection failure
            evidence = {"ok": False, "reason": f"skill_evidence_failed:{type(exc).__name__}",
                        "recorded": []}
        reason = evidence.get("reason")
        failed = (
            evidence.get("ok") is not True
            or bool(evidence.get("unlinked"))
            or bool(reason and reason != "card_declares_no_selection_vocabulary")
        )
        result["skill_evidence"] = {**evidence, "state": "failed" if failed else "completed"}
        if failed:
            result["ok"] = False
            result["failures"] = {
                **result.get("failures", {}),
                "skill_evidence": evidence.get("reason") or "skill_evidence_unlinked",
            }
        context, _manager_info = _manager_context()
        # NF-2026-02366: scheduled off the reply path; never awaited here, and
        # never able to touch ``ok``/``failures`` above.
        try:
            mining = schedule_learning_mining(
                context.authority_repo if context is not None else core.repo_root()
            )
        except Exception as exc:  # noqa: BLE001 - mining is advisory, never fatal
            error = f"mining_schedule_failed:{type(exc).__name__}"
            mining = {
                "recipe_mining": {"state": "failed", "coalesced": False,
                                  "previous_state": None, "error": error},
            }
        result["recipe_mining"] = mining["recipe_mining"]
    return result


def needfix_markdown_preview(
    *, source_paths: list[str] | None = None, follow_links: bool = True,
) -> dict[str, Any]:
    def call(context: worker_tools.WorkerToolContext) -> dict[str, Any]:
        try:
            return needfix_ingest.preview(
                context.authority_repo,
                source_paths=source_paths,
                follow_links=follow_links,
            )
        except needfix_ingest.NeedFixIngestError as exc:
            return {"ok": False, "error": str(exc)[:240]}

    return _invoke(call, topic="needfix_markdown_intake")


def needfix_markdown_commit(
    *, source_paths: list[str] | None, preview_id: str, follow_links: bool = True,
) -> dict[str, Any]:
    return _write_invoke(
        lambda repo, _actor: needfix_ingest.commit(
            repo,
            source_paths=source_paths,
            preview_id=preview_id,
            follow_links=follow_links,
        ),
        topic="needfix_markdown_intake",
    )


def context_import(
    *, component: context_importer.Component, operation: context_importer.Operation,
    source_path: str = "", idempotency_key: str = "", import_id: str = "",
    provenance: str = "", limit: int = 10_000,
) -> dict[str, Any]:
    context, manager = _manager_context(topic="context_import")
    if context is None:
        return manager
    if operation != "dry_run" and not core.writes_allowed():
        return {
            "ok": False, "error": "write_gate_closed",
            "surface": "manager_mcp", "manager": manager,
        }
    try:
        result = context_importer.import_context(
            context.authority_repo,
            component=component,
            operation=operation,
            source_path=source_path,
            idempotency_key=idempotency_key,
            import_id=import_id,
            limit=limit,
            actor_id=manager["session_id"],
            provider=manager["provider"],
            provenance=provenance,
        )
    except context_importer.ContextImportError as exc:
        result = {"ok": False, "error": str(exc)[:240]}
    except (OSError, sqlite3.Error, storage_registry.StorageRegistryError) as exc:
        result = {"ok": False, "error": f"context_import_failed:{type(exc).__name__}"}
    result["manager"] = manager
    result["surface"] = "manager_mcp"
    return result


# ---------------------------------------------------------------------------
# Manager-seat semantic editing.
#
# The worker MCP has had ``semantic_edit_prepare``/``_apply`` from the start;
# the manager MCP had no semantic-edit tool at all, so the one seat whose
# charter is "small precise corrections" made them by whole-string rewrite and
# left no ``semantic_edit_apply_receipt`` in any authenticated ledger.  The
# coverage measurement that counts changed paths against apply receipts was
# therefore structurally blind to every edit the manager made: not "0%", but
# unmeasurable.
#
# Nothing here is a second implementation.  ``semantic_edit`` holds the
# hash-bound prepare, ``semantic_edit_applier`` holds the whole-file-preimage
# applier, and ``worker_ai_tools_mcp.WorkerSemanticEditSession`` holds the
# session, idempotency, receipt and ledger contract.  The manager seat gets a
# ``WorkerToolContext`` built from its VERIFIED route with an audit ledger
# bound, and drives that same session.  One definition, two seats, identical
# guarantees.
# ---------------------------------------------------------------------------

MANAGER_SEMANTIC_EDIT_TOPIC = "semantic_edit"

# The manager seat's scope answer.  A worker writes into a sandboxed worktree
# under a card's ``allowed_writes``; the manager writes into the CANONICAL tree
# and has no card, so a copy of the worker's rule would authorize nothing.
#
# The boundary implemented here is: every existing UTF-8 file in the verified
# repository working tree, EXCEPT AIWorkHub's own ``.aiworkhub`` STATE.  Three
# of the four refusals are already enforced by the shared primitives and are
# inherited rather than restated -- ``normalize_relative_path`` refuses an
# absolute path, a ``..`` escape and ``.git``; ``resolve_existing_file``
# refuses a symlink at any path component and any target that does not resolve
# under the root; ``read_utf8_file`` refuses a non-UTF-8 or oversized file.
#
# The one refusal this seat adds is ``.aiworkhub`` state.  That subtree is
# mostly not source the manager corrects: it is the storage registry, the
# canonical databases, the credential and worktree runtime state, and the audit
# ledgers -- including THIS surface's own ledger -- that the manager's review
# reads as evidence.  A line-range edit there is never a correction; it is a
# rewrite of the evidence a decision is measured against.  It also makes
# "never edit a candidate worktree in place" mechanical, because candidate
# worktrees live under ``.aiworkhub/runtime/worktrees``.
#
# The exception is project CONFIG (NF-2026-02534): ``.aiworkhub/quality.json``
# and the direct children ``.aiworkhub/config/*.json``
# (``manager_config_edit.is_editable_config``).  Those are inside the scope,
# but an edit to one is kept only if that file's own loader still accepts the
# result; otherwise the preimage bytes are restored and the edit is refused
# with ``manager_semantic_edit_config_invalid``.  Everything else under
# ``.aiworkhub`` (``runtime/**``, ``config/routing/**``, ledgers, databases)
# stays refused with ``manager_semantic_edit_path_is_aiworkhub_state``.
#
# No narrower rule than that is implemented, deliberately.  The manager already
# writes to the canonical tree through ``scripts/manager_semantic_edit.py`` and
# through ordinary file tools, both of which accept any path in the repository;
# a narrower rule here would not remove that authority, it would only push the
# seat back to the unrecorded raw edit this surface exists to replace.  So this
# is strictly NARROWER than what the seat can already do, and widens nothing.
MANAGER_SEMANTIC_EDIT_SCOPE = (
    "canonical_repository_working_tree_excluding_aiworkhub_state"
)

# The three exceptions the repository's semantic-edit rule allows, taken from
# the finalizer's own tuple rather than restated here: the manager's declared
# code and the coverage record's vocabulary must be the same list or a manager
# declaration would read back as ``unknown_exception_code``.
_MANAGER_EDIT_SESSIONS: dict[
    tuple[str, str, str], worker_tools.WorkerSemanticEditSession
] = {}
_MANAGER_EDIT_LOCK = threading.Lock()
# NF-2026-02534: serialises read-preimage / apply / validate / restore of one
# config edit.  Separate from ``_MANAGER_EDIT_LOCK`` because the rollback cache
# is written under that one while this one is still being released.
_MANAGER_CONFIG_APPLY_LOCK = threading.Lock()
_MAX_MANAGER_EDIT_SESSIONS = 16
# NF-2026-02534: prepared targets that name project config (target_id ->
# repo-relative path), and the refusals of edits rolled back because the
# config's own loader rejected them (idempotency_key -> refusal).  Both are
# guarded by ``_MANAGER_EDIT_LOCK`` and bounded, oldest first.
_MANAGER_CONFIG_TARGETS: dict[str, str] = {}
_MANAGER_CONFIG_ROLLBACKS: dict[str, dict[str, Any]] = {}
_MAX_MANAGER_CONFIG_TARGETS = 256
_MANAGER_SEMANTIC_EDIT_RUNTIME_REL = (
    Path(repository_state.HUB_DIRNAME) / "runtime" / "manager_semantic_edit"
)


def semantic_edit_policy_exceptions() -> tuple[str, ...]:
    """The closed vocabulary a fallback record may name.

    Imported lazily from ``process_launcher`` so this module keeps its light
    import graph, and read from there rather than copied so the declaring side
    and the reading side can never drift apart.  If that module cannot be
    imported the vocabulary is reported as empty, which makes every declared
    code read as unknown -- unmeasured with a named reason, never silently
    accepted.
    """

    try:
        from . import process_launcher
    except Exception:  # pragma: no cover - import-time environment failure
        return ()
    return tuple(
        str(code) for code in getattr(
            process_launcher, "SEMANTIC_EDIT_POLICY_EXCEPTIONS", ()
        )
    )


def _manager_edit_scope_refusal(relative: str) -> str:
    """``""`` when ``relative`` is inside the manager seat's scope.

    Project config (``.aiworkhub/quality.json`` and direct children
    ``.aiworkhub/config/*.json``) is inside the scope; every other path under
    ``.aiworkhub`` is state and stays refused.
    """

    parts = PurePosixPath(relative).parts
    if (
        parts and parts[0] == repository_state.HUB_DIRNAME
        and not manager_config_edit.is_editable_config(relative)
    ):
        return f"manager_semantic_edit_path_is_aiworkhub_state:{relative}"
    return ""


def _provision_manager_edit_ledger(root: Path) -> tuple[Path, Path]:
    """This repository's manager-seat HMAC ledger and key (0700 dir, 0600 files).

    Same shape and same appender as the per-request worker ledger, so
    ``verify_audit_ledger`` reads a manager apply receipt with no special case;
    the ledger row's ``runner`` already ends in ``_manager``, which the ledger
    stage inference has always understood.
    """

    runtime_dir = (root / _MANAGER_SEMANTIC_EDIT_RUNTIME_REL).resolve()
    key_path = runtime_dir / "audit_hmac.key"
    ledger_path = runtime_dir / "audit_ledger.jsonl"
    if not key_path.exists() or key_path.stat().st_size < 32:
        worker_tools._touch_0600(key_path)
        os.truncate(key_path, 0)
        with open(key_path, "wb") as handle:
            handle.write(secrets.token_bytes(32))
        os.chmod(key_path, 0o600)
    worker_tools._touch_0600(ledger_path)
    return ledger_path, key_path


def _manager_edit_session() -> tuple[
    worker_tools.WorkerSemanticEditSession | None, dict[str, Any]
]:
    """The verified manager seat's semantic-edit session, or a refusal dict.

    The session is cached per ``(provider, session_id, repo)`` because a
    prepared ``target_id`` must survive until the matching apply, and every
    component of that key comes from the verified route -- never from a caller
    argument.
    """

    context, manager = _manager_context(topic=MANAGER_SEMANTIC_EDIT_TOPIC)
    if context is None:
        return None, manager
    try:
        ledger_path, key_path = _provision_manager_edit_ledger(
            context.authority_repo
        )
    except OSError as exc:
        return None, {
            "ok": False,
            "error": f"manager_semantic_edit_ledger_unavailable:{type(exc).__name__}",
            "surface": "manager_mcp",
            "manager": manager,
        }
    key = (manager["provider"], manager["session_id"], manager["repo"])
    with _MANAGER_EDIT_LOCK:
        session = _MANAGER_EDIT_SESSIONS.get(key)
        if session is None:
            bound = dataclasses.replace(
                context,
                # ``path_is_allowed`` is a pure allowlist and an empty one
                # authorizes nothing, so the seat's scope is expressed as
                # "every repository-relative path" here and the one refusal
                # this seat adds is applied by ``prepare`` below, before any
                # target is ever minted.  ``apply`` can only act on a target
                # ``prepare`` minted, so no unchecked path can reach it.
                allowed_writes=("*",),
                audit_ledger_path=ledger_path,
                audit_hmac_key_path=key_path,
            )
            session = worker_tools.WorkerSemanticEditSession(bound)
            _MANAGER_EDIT_SESSIONS[key] = session
            while len(_MANAGER_EDIT_SESSIONS) > _MAX_MANAGER_EDIT_SESSIONS:
                _MANAGER_EDIT_SESSIONS.pop(next(iter(_MANAGER_EDIT_SESSIONS)))
    return session, manager


def _manager_edit_actor(manager: dict[str, Any]) -> dict[str, str]:
    """The receipt's actor, derived from the verified route and nothing else.

    Identical in shape and in origin to ``_write_invoke``'s actor: every field
    comes from ``core.manager_bootstrap()``'s verified identity, and no tool
    argument can reach it.
    """

    return {
        "role": "manager",
        "actor_id": str(manager["session_id"]),
        "provider": str(manager["provider"]),
        "session_id": str(manager["session_id"]),
        "repo": str(manager["repo"]),
    }


def _manager_edit_result(
    result: dict[str, Any], manager: dict[str, Any]
) -> dict[str, Any]:
    payload = dict(result)
    payload["manager"] = manager
    payload["surface"] = "manager_mcp"
    payload["actor"] = _manager_edit_actor(manager)
    payload["scope"] = MANAGER_SEMANTIC_EDIT_SCOPE
    payload["token_savings_claimed"] = False
    return payload


def _manager_edit_path(
    file_path: str, *, tool: str, manager: dict[str, Any]
) -> tuple[str, dict[str, Any] | None]:
    """Normalize ``file_path`` and apply this seat's edit scope.

    Returns ``(relative, None)``, or ``("", refusal)`` ready to hand back; the
    one place prepare and apply both answer to, before any target is minted.
    """

    try:
        relative = semantic_edit.normalize_relative_path(file_path)
    except semantic_edit.SemanticEditError as exc:
        reason = str(exc)[:240]
    else:
        reason = _manager_edit_scope_refusal(relative)
        if not reason:
            return relative, None
    return "", _manager_edit_result({"ok": False, "tool": tool, "reason": reason}, manager)


def semantic_edit_prepare(
    *, file_path: str, start_line: int, end_line: int,
    include_fragment: bool = False,
    expected_first_line: str | None = None,
    expected_last_line: str | None = None,
) -> dict[str, Any]:
    """MANAGER: bind one line range's whole-file and fragment sha256."""

    session, manager = _manager_edit_session()
    if session is None:
        return manager
    relative, refused = _manager_edit_path(
        file_path, tool="semantic_edit_prepare", manager=manager
    )
    if refused is not None:
        return refused
    prepared = session.prepare(
        file_path=relative,
        start_line=start_line,
        end_line=end_line,
        include_fragment=include_fragment,
        expected_first_line=expected_first_line,
        expected_last_line=expected_last_line,
    )
    if (
        prepared.get("ok") is True
        and prepared.get("target_id")
        and manager_config_edit.is_editable_config(relative)
    ):
        # Remembered here, in the manager layer, so apply knows to validate the
        # result with the config's own loader without reading session state.
        with _MANAGER_EDIT_LOCK:
            _MANAGER_CONFIG_TARGETS[str(prepared["target_id"])] = relative
            while len(_MANAGER_CONFIG_TARGETS) > _MAX_MANAGER_CONFIG_TARGETS:
                _MANAGER_CONFIG_TARGETS.pop(next(iter(_MANAGER_CONFIG_TARGETS)))
    return _manager_edit_result(prepared, manager)


def _config_apply_refusal(
    *, relative: str, target_id: str, reason: str, rolled_back: bool,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "ok": False,
        "tool": "semantic_edit_apply",
        "reason": reason,
        "path": relative,
        "target_id": target_id,
        "rolled_back": rolled_back,
        **extra,
    }


def _record_config_rollback(
    session: worker_tools.WorkerSemanticEditSession,
    *, relative: str, target_id: str, idempotency_key: str, reason: str,
    applied: dict[str, Any], preimage: bytes,
) -> bool:
    """Compensate the apply's ``ok=True`` ledger record after a rollback.

    ``session.apply`` appended an authenticated record claiming the edit;
    ``process_launcher`` counts that record as semantic-edit runtime evidence,
    so a config put back to its preimage must not leave the ledger asserting an
    edit the file no longer contains.  Returns ``False`` only when a ledger is
    bound and the record could not be written (fail closed); a ctx with no
    ledger has audit intentionally disabled and is not a durability failure.
    """

    payload = {
        "target_id": target_id,
        "path": relative,
        "idempotency_key": idempotency_key,
        "rolled_back": True,
        "reason": reason,
        "before_sha256": str(applied.get("after_sha256") or ""),
        "after_sha256": hashlib.sha256(preimage).hexdigest(),
    }
    ctx = session.ctx
    audit_configured = (
        ctx.audit_ledger_path is not None and ctx.audit_hmac_key_path is not None
    )
    appended = worker_tools._append_audit(
        ctx,
        tool="semantic_edit_apply",
        ok=False,
        cache_hit=False,
        hit_count=1,
        bytes_returned=len(json.dumps(payload, sort_keys=True).encode("utf-8")),
        authority_source="worker_workspace",
        authority_state="config_rollback",
        payload=payload,
    )
    return bool(appended) or not audit_configured


def _apply_config_target(
    session: worker_tools.WorkerSemanticEditSession,
    *, relative: str, target_id: str, new: str, idempotency_key: str,
    allow_escape_level_change: bool,
) -> dict[str, Any]:
    """Apply an edit to project config, keeping it only if its loader accepts it.

    The preimage bytes are held across the apply; a config its own loader
    rejects is put back byte-for-byte (atomically) and the edit is refused with
    the loader's error.  The session already recorded the apply receipt, so a
    replay of the same idempotency key is answered from ``_MANAGER_CONFIG_ROLLBACKS``
    rather than by the session's cached success, and a compensating
    ``config_rollback`` ledger record withdraws the apply's claim.  The whole
    read-preimage / apply / validate / restore sequence runs under
    ``_MANAGER_CONFIG_APPLY_LOCK`` so a concurrent apply to the same config can
    never be overwritten by a stale restore.
    """

    new_sha256 = hashlib.sha256(new.encode("utf-8")).hexdigest()
    root = session.ctx.repo
    with _MANAGER_CONFIG_APPLY_LOCK:
        with _MANAGER_EDIT_LOCK:
            previous = _MANAGER_CONFIG_ROLLBACKS.get(idempotency_key)
        if (
            previous is not None
            and previous["target_id"] == target_id
            and previous["new_sha256"] == new_sha256
        ):
            return {**previous["result"], "idempotent_replay": True}
        try:
            preimage = semantic_edit.resolve_existing_file(root, relative).read_bytes()
        except (OSError, semantic_edit.SemanticEditError) as exc:
            return _config_apply_refusal(
                relative=relative, target_id=target_id, rolled_back=False,
                reason=f"manager_semantic_edit_config_preimage_unreadable:{relative}:"
                f"{str(exc)[:160]}",
            )
        applied = session.apply(
            target_id=target_id, new=new, idempotency_key=idempotency_key,
            allow_escape_level_change=allow_escape_level_change,
        )
        if applied.get("ok") is not True or applied.get("idempotent_replay"):
            return applied
        error = manager_config_edit.validate_config(root, relative)
        if not error:
            return applied
        reason = manager_config_edit.refusal_reason(relative, error)
        try:
            manager_config_edit.restore_preimage(root, relative, preimage)
        except (OSError, semantic_edit.SemanticEditError) as exc:
            result = _config_apply_refusal(
                relative=relative, target_id=target_id, rolled_back=False,
                reason=reason, restore_error=str(exc)[:160],
            )
        else:
            if not _record_config_rollback(
                session, relative=relative, target_id=target_id,
                idempotency_key=idempotency_key, reason=reason,
                applied=applied, preimage=preimage,
            ):
                reason = f"manager_semantic_edit_config_rollback_not_durable:{relative}"
            result = _config_apply_refusal(
                relative=relative, target_id=target_id, rolled_back=True, reason=reason,
            )
        # The session already holds this key's apply receipt, so every refusal
        # past the apply is cached: a same-key retry must replay the refusal,
        # never the session's cached success.
        with _MANAGER_EDIT_LOCK:
            _MANAGER_CONFIG_ROLLBACKS[idempotency_key] = {
                "target_id": target_id, "new_sha256": new_sha256, "result": result,
            }
            while len(_MANAGER_CONFIG_ROLLBACKS) > _MAX_MANAGER_CONFIG_TARGETS:
                _MANAGER_CONFIG_ROLLBACKS.pop(next(iter(_MANAGER_CONFIG_ROLLBACKS)))
        return result


# One-call edits of a project config, by idempotency_key: the request each bound
# and the target it minted.  A repeat replays through that target; preparing
# again would hold it to anchors its own edit has since changed.  Bounded like
# the rollback cache beside it.
_MANAGER_ONE_CALL_CONFIG_EDITS: dict[str, dict[str, Any]] = {}


def _one_call_config_apply(
    session: worker_tools.WorkerSemanticEditSession,
    *, relative: str, start_line: int, end_line: int,
    expected_first_line: str, expected_last_line: str, new: str,
    idempotency_key: str, allow_escape_level_change: bool,
) -> dict[str, Any]:
    """Bind a config range through this module's prepare, write it through
    ``_apply_config_target`` so the loader check and rollback still hold."""

    request = (
        relative, start_line, end_line, expected_first_line, expected_last_line,
        hashlib.sha256(new.encode("utf-8")).hexdigest(),
    )
    with _MANAGER_EDIT_LOCK:
        recorded = _MANAGER_ONE_CALL_CONFIG_EDITS.get(idempotency_key)
    if recorded is not None and recorded["request"] == request:
        target_id = recorded["target_id"]
    else:
        prepared = semantic_edit_prepare(
            file_path=relative, start_line=start_line, end_line=end_line,
            expected_first_line=expected_first_line,
            expected_last_line=expected_last_line,
        )
        if prepared.get("ok") is not True or not prepared.get("target_id"):
            return prepared
        target_id = str(prepared["target_id"])
    result = _apply_config_target(
        session, relative=relative, target_id=target_id, new=new,
        idempotency_key=idempotency_key,
        allow_escape_level_change=allow_escape_level_change,
    )
    if recorded is None and (result.get("ok") is True or result.get("rolled_back") is True):
        with _MANAGER_EDIT_LOCK:
            _MANAGER_ONE_CALL_CONFIG_EDITS[idempotency_key] = {
                "request": request, "target_id": target_id,
            }
            while len(_MANAGER_ONE_CALL_CONFIG_EDITS) > _MAX_MANAGER_CONFIG_TARGETS:
                _MANAGER_ONE_CALL_CONFIG_EDITS.pop(next(iter(_MANAGER_ONE_CALL_CONFIG_EDITS)))
    return {**result, "mode": "one_shot"}


def semantic_edit_apply(
    *, new: str, idempotency_key: str, target_id: str = "",
    allow_escape_level_change: bool = False,
    file_path: str | None = None, start_line: int | None = None,
    end_line: int | None = None, expected_first_line: str | None = None,
    expected_last_line: str | None = None,
) -> dict[str, Any]:
    """MANAGER: replace one range, in one call (file_path + range + both anchors)
    or through a prepared ``target_id``, refusing a moved file."""

    session, manager = _manager_edit_session()
    if session is None:
        return manager
    if not core.writes_allowed():
        # The same gate every other manager write answers to.  It is a
        # narrowing, not a widening: the seat can already edit this tree by
        # other means with no gate at all.
        return {
            "ok": False,
            "error": "write_gate_closed",
            "tool": "semantic_edit_apply",
            "surface": "manager_mcp",
            "manager": manager,
        }
    with _MANAGER_EDIT_LOCK:
        config_path = _MANAGER_CONFIG_TARGETS.get(target_id)
    if config_path is not None:
        return _manager_edit_result(
            _apply_config_target(
                session, relative=config_path, target_id=target_id, new=new,
                idempotency_key=idempotency_key,
                allow_escape_level_change=allow_escape_level_change,
            ),
            manager,
        )
    if not target_id and not worker_tools._input_left_out(file_path):
        # Before anything else, exactly as prepare does: no scope-refused path
        # reaches the session or a config's own check.
        relative, refused = _manager_edit_path(
            file_path, tool="semantic_edit_apply", manager=manager
        )
        if refused is not None:
            return refused
        file_path = relative
        if (
            manager_config_edit.is_editable_config(relative)
            and not any(
                worker_tools._input_left_out(value)
                for value in (start_line, end_line, expected_first_line, expected_last_line)
            )
            and not worker_tools._invalid_apply_text_fields(new, idempotency_key)
        ):
            with semantic_edit.edge_drop_allowed(True):
                config_result = _one_call_config_apply(
                    session, relative=relative, start_line=start_line,
                    end_line=end_line, expected_first_line=expected_first_line,
                    expected_last_line=expected_last_line, new=new,
                    idempotency_key=idempotency_key,
                    allow_escape_level_change=allow_escape_level_change,
                )
            return _manager_edit_result(config_result, manager)
    # One call carries both anchors, so the caller has named the lines it leaves out.
    with semantic_edit.edge_drop_allowed(not target_id):
        result = session.apply_or_one_shot(
            target_id=target_id, new=new, idempotency_key=idempotency_key,
            allow_escape_level_change=allow_escape_level_change,
            file_path=file_path, start_line=start_line, end_line=end_line,
            expected_first_line=expected_first_line,
            expected_last_line=expected_last_line,
        )
    return _manager_edit_result(result, manager)


def _manager_edit_file_lines(root: Path, relative: str) -> int | None:
    """Line count of ``relative``, or ``None`` when it cannot be measured."""

    try:
        target = semantic_edit.resolve_existing_file(root, relative)
        _data, text = semantic_edit.read_utf8_file(target, relative)
    except (OSError, semantic_edit.SemanticEditError):
        return None
    return len(text.splitlines())


def semantic_edit_fallback_record(
    *, path: str, reason: str, exception: str = "",
    start_line: int = 0, end_line: int = 0,
) -> dict[str, Any]:
    """MANAGER RECORD: "I did not use semantic edit here, for this reason".

    A RECORD, never a gate.  It refuses no edit, it is written after the fact,
    and nothing in acceptance consults it -- its only consumer is the coverage
    evidence, where a raw edit with no record shows up as exactly that.  So it
    returns ``ok: True`` even for an out-of-vocabulary code or an unusable
    path: a record that can be refused is a record that hides edits.

    What can be derived is derived, from this seat's own evidence, and only the
    genuinely judgemental case needs the caller's word:

    * ``new_file`` -- derived when the path is absent from the canonical tree.
    * ``adapter_without_tools`` -- derived when this seat's own semantic-edit
      surface is unusable (no verified route, or no ledger).
    * ``spans_most_of_file`` -- derived when a supplied ``start_line``/
      ``end_line`` span covers a strict majority of the file's lines.  "Most"
      is taken at its literal meaning; the threshold is the definition of the
      word, not a tuned constant, and it is reported with the counts it was
      computed from.

    A declared code is recorded either way and marked ``corroborated`` or not,
    with the basis named.  Absence of corroboration reads as unmeasured with a
    reason, never as a refutation.
    """

    session, manager = _manager_edit_session()
    tool = "semantic_edit_exception_declare"
    vocabulary = semantic_edit_policy_exceptions()
    declared = str(exception or "").strip()[:64]
    reason_text = str(reason or "").strip()[:200]
    record: dict[str, Any] = {
        "ok": True,
        "tool": tool,
        "schema_id": "aiworkhub.manager_semantic_edit_fallback_record.v1",
        "is_gate": False,
        "allowed_exceptions": list(vocabulary),
        "token_savings_claimed": False,
    }
    if session is None:
        # No verified route or no ledger: the surface itself is unavailable, so
        # the record has nowhere authenticated to go.  Say so, and derive the
        # exception that the unavailability itself justifies.
        record.update({
            "recorded": False,
            "unrecorded_reason": str(manager.get("error") or "manager_route_unverified")[:120],
            "path": str(path or "")[:512],
            "reason": reason_text,
            "exception": declared or "adapter_without_tools",
            "derived": [{
                "path": str(path or "")[:512],
                "exception": "adapter_without_tools",
                "basis": "manager_semantic_edit_surface_unavailable",
                "source": "runtime_derivation",
            }],
            "declared": [],
            "manager": manager,
            "surface": "manager_mcp",
        })
        return record

    root = session.ctx.authority_repo
    try:
        relative = semantic_edit.normalize_relative_path(path)
    except semantic_edit.SemanticEditError as exc:
        record.update({
            "recorded": False,
            "unrecorded_reason": str(exc)[:120],
            "path": str(path or "")[:512],
            "reason": reason_text,
            "exception": declared,
            "derived": [],
            "declared": [],
        })
        return _manager_edit_result(record, manager)

    file_lines = _manager_edit_file_lines(root, relative)
    path_exists = file_lines is not None
    span_lines = 0
    if isinstance(start_line, int) and isinstance(end_line, int):
        if not isinstance(start_line, bool) and not isinstance(end_line, bool):
            if start_line >= 1 and end_line >= start_line:
                span_lines = end_line - start_line + 1

    derived: list[dict[str, Any]] = []
    if not path_exists:
        derived.append({
            "path": relative,
            "exception": "new_file",
            "basis": "path_absent_from_canonical_tree",
            "source": "runtime_derivation",
        })
    elif span_lines and file_lines and span_lines * 2 > file_lines:
        derived.append({
            "path": relative,
            "exception": "spans_most_of_file",
            "basis": f"span_covers_a_strict_majority_of_file_lines:{span_lines}/{file_lines}",
            "source": "runtime_derivation",
        })

    declared_rows: list[dict[str, Any]] = []
    if declared:
        if declared not in vocabulary:
            corroborated, corroboration = False, "unknown_exception_code"
        elif declared == "new_file":
            corroborated = not path_exists
            corroboration = "path_presence_in_canonical_tree"
        elif declared == "adapter_without_tools":
            # The seat answered, so the surface is usable and the code is not
            # corroborated -- stated, not silently dropped.
            corroborated = False
            corroboration = "manager_semantic_edit_surface_is_available"
        elif not span_lines or not file_lines:
            corroborated = False
            corroboration = "no_span_supplied_for_a_span_claim"
        else:
            corroborated = span_lines * 2 > file_lines
            corroboration = f"span_lines_vs_file_lines:{span_lines}/{file_lines}"
        declared_rows.append({
            "path": relative,
            "exception": declared,
            "reason": reason_text,
            "source": "manager_declaration",
            "corroborated": bool(corroborated),
            "corroboration": corroboration,
        })

    effective = declared or (derived[0]["exception"] if derived else "")
    record.update({
        "path": relative,
        "reason": reason_text,
        "exception": effective,
        "declared_exception_valid": bool(declared) and declared in vocabulary,
        "path_exists": path_exists,
        "file_lines": file_lines,
        "span_lines": span_lines,
        "derived": derived,
        "declared": declared_rows,
    })
    # The ledger payload is the shape ``verify_audit_ledger`` already reads for
    # a worker declaration: path, exception, reason.  Nothing else crosses.
    recorded = worker_tools._append_audit(
        session.ctx,
        tool=tool,
        ok=True,
        cache_hit=False,
        hit_count=1,
        bytes_returned=0,
        authority_source="canonical",
        authority_state="manager_declared_exception",
        payload={
            "path": relative,
            "exception": effective,
            "reason": reason_text,
        },
    )
    record["recorded"] = bool(recorded)
    if not recorded:
        record["unrecorded_reason"] = "manager_audit_ledger_append_failed"
    return _manager_edit_result(record, manager)


__all__ = [
    "MANAGER_SEMANTIC_EDIT_SCOPE",
    "ai_memory_get",
    "ai_memory_related",
    "ai_memory_search",
    "ai_memory_write",
    "context_graph_event_write",
    "context_graph_range",
    "context_graph_rebuild",
    "context_graph_related",
    "context_graph_search",
    "context_import",
    "kb_get",
    "kb_related",
    "kb_search",
    "kb_write",
    "learning_commit",
    "needfix_markdown_commit",
    "needfix_markdown_preview",
    "semantic_edit_apply",
    "semantic_edit_fallback_record",
    "semantic_edit_policy_exceptions",
    "semantic_edit_prepare",
    "session_current_state",
    "session_write",
    "source_graph_query",
]
