"""Manager-bound driver and canonical catalogue for the tool recipe registry.

``tool_recipes`` owns a complete, tested description and validation layer for
tool invocations, and ``tool_recipes_store`` (landed alongside it) owns durable
persistence for that layer -- but nothing ever put a manifest into the store.
The dashboard therefore loaded a store that had never been written and reported
``no_sample``: a true statement about an empty repository, and a useless one.

This module closes that gap from both ends:

* a manager-gated registration surface (:func:`register`) that takes a manifest
  mapping from the CALLER and persists it through the store's public API, plus
  two read surfaces (:func:`list_registered`, :func:`show`); and
* :data:`CANONICAL_RECIPES`, a catalogue describing the tool invocations this
  repository's own machinery actually performs, each entry annotated with the
  exact call site it describes, installable through :func:`seed_canonical`.

**No execution, at all.** ``tool_recipes`` states that it "deliberately contains
no execution engine ... it never runs anything", and giving it a registration
surface and real content does not add one. No recipe is run here (the one
subprocess is the bounded ``git ls-files`` that lists a project's files for
language markers during seeding), nothing opens a socket, and no argv vector is
rendered for execution: a manifest DESCRIBES an
invocation the launcher independently performs elsewhere. Every ``argv[0]``
below is a literal token, every literal is shell-safe by the module's own
construction-time check, and every fail-closed reason code is surfaced verbatim.

Simpler than the skills driver it follows. ``manager_skill_tools`` needs a
compare-and-swap token because a skill record carries runtime state that is
advanced in place. A :class:`~aiworkhub.tool_recipes.Recipe` is immutable
content: the store's primary key is ``(recipe_id, version)`` and a stored
version can never be rewritten, so registration is a pure insert -- there is no
load-modify-write to lose, and no token to carry.

Nothing in a manifest is inferred. :func:`register` passes the caller's mapping
straight to :func:`tool_recipes.recipe_from_mapping`, so every manifest -- one
typed by a manager and one in the catalogue below alike -- is built by the
ordinary constructors and refused with the module's own stable ``reason`` when
it is invalid.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import sqlite3
import subprocess
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import accept_gate
from . import core
from . import project_tools
from . import recipe_runner
from . import repository_state
from . import task_templates
from . import tool_recipes as tr
from . import tool_recipes_store as store
from .manager_operator_recipes import (
    CI_FAILURES_RECIPE_ID,
    HAND_COMMAND_RECIPES,
    OPERATOR_RECIPE_IDS,
    TEST_IMPACT_REFRESH_RECIPE_ID,
)
from .tool_guard_hook import RECIPE_GATE_HAND_COMMANDS_PARTS

# Bound every read surface so a caller can never receive an unbounded result.
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = store.MAX_LOAD_LIMIT


def _manager_context() -> tuple[Path | None, dict[str, Any]]:
    """Resolve the verified manager identity and repository, or an error payload.

    Returns ``(root, manager)``. On failure ``root`` is ``None`` and ``manager``
    is the fail-closed error result to return verbatim. Unlike the skills
    driver this returns no gate token: recipe registration is an insert of
    immutable content and the registry it writes through has no authority
    object of its own, so the manager session id is used only to prove the
    route is verified and is never persisted.
    """
    route = core.manager_bootstrap()
    identity = route.get("manager_route") if isinstance(route, dict) else None
    if (
        not isinstance(route, dict)
        or route.get("role") != "manager"
        or not isinstance(identity, dict)
    ):
        return None, {
            "ok": False,
            "error": "verified_manager_identity_required",
            "surface": "manager_mcp",
        }
    session_id = str(identity.get("thread_id") or identity.get("session_id") or "").strip()
    if not session_id:
        return None, {
            "ok": False,
            "error": "manager_session_identity_missing",
            "surface": "manager_mcp",
        }
    provider = str(identity.get("provider") or route.get("provider") or "manager").strip()
    root = Path(str(route.get("repo") or core.repo_root())).resolve()
    return root, {
        "provider": provider,
        "session_id": session_id,
        "repo": str(root),
    }


def _write_gate(manager: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": False,
        "error": "write_gate_closed",
        "surface": "manager_mcp",
        "manager": manager,
    }


def _actor(manager: dict[str, Any]) -> tr.ActorIdentity:
    """Bind the receipt's actor from the route this module already verified.

    ``_manager_context`` has already refused an unverified route and a missing
    session identity, so by here ``provider``/``session_id`` are the verified
    manager route's own fields -- not a name a caller typed. There is no MCP
    parameter that reaches this: ``aiworkhub_manager_recipe_run`` exposes
    ``recipe_id``, ``version``, ``params`` and ``grant_capabilities``, and none
    of them can name an actor.

    :class:`tool_recipes.ActorIdentity` may still refuse the pair -- a provider
    or session id containing a space or a ``:`` would make the derived key
    ambiguous. That is raised, not swallowed: recording such a run as
    ``unattributed`` would quietly hide a route this surface DID verify, and
    the usage numbers would then under-count a real user.
    """
    return tr.ActorIdentity(
        kind=tr.ACTOR_KIND_MANAGER,
        provider=str(manager["provider"]),
        session_id=str(manager["session_id"]),
    )


def _build(manifest: Mapping[str, Any]) -> tr.Recipe:
    """Build one Recipe from a caller mapping, never inferring a field.

    ``recipe_from_mapping`` runs the ordinary dataclass constructors, so an
    unsafe literal, a non-literal executable, an unknown argv slot, a duplicate
    parameter or an invalid schema raises :class:`tool_recipes.RecipeError`
    with its stable ``reason`` rather than yielding a manifest.
    """
    if not isinstance(manifest, Mapping):
        raise tr.RecipeError(tr.REASON_BAD_MANIFEST, "manifest must be a mapping")
    return tr.recipe_from_mapping(manifest)


# NF-2026-01016: where a stored manifest came from. ``builtin`` is exactly a
# CANONICAL_RECIPES entry (id, version AND digest); every other stored row --
# a manager registration or a project tools/ library entry -- is ``project``.
RECIPE_ORIGIN_BUILTIN = "builtin"
RECIPE_ORIGIN_PROJECT = "project"
REASON_BUILTIN_RECIPE = "builtin_recipe"


def recipe_origin(recipe: tr.Recipe) -> str:
    """``builtin`` when ``recipe`` equals a catalogue entry by id+version+digest."""
    identity = (recipe.id, recipe.version, recipe.digest)
    for entry in CANONICAL_RECIPES:
        if (entry.id, entry.version, entry.digest) == identity:
            return RECIPE_ORIGIN_BUILTIN
    return RECIPE_ORIGIN_PROJECT


def required_grants(recipe: tr.Recipe) -> list[str]:
    """The privileged capabilities a run of ``recipe`` must be granted (and write-gated)."""
    return sorted({tr.CAPABILITY_WRITE, tr.CAPABILITY_NETWORK} & set(recipe.capabilities))


def _summary(recipe: tr.Recipe) -> dict[str, Any]:
    """Bounded, JSON-safe identity/contract projection of one stored manifest.

    Mirrors :class:`tool_recipes.RecipeManifest`: identity and contract
    metadata, never the argv template. A caller that needs the body asks for
    one exact recipe through :func:`show`.
    """
    return {
        "recipe_id": recipe.id,
        "version": recipe.version,
        "digest": recipe.digest,
        "origin": recipe_origin(recipe),
        "purpose": recipe.purpose,
        "task_kind": recipe.task_kind.value,
        "risk_class": recipe.risk_class.value,
        "cache_policy": recipe.cache_policy.value,
        "platforms": list(recipe.platforms),
        "capabilities": list(recipe.capabilities),
        "parameters": [
            {"name": p.name, "type": p.type.value, "required": p.required}
            for p in recipe.parameters
        ],
    }


def _store_error(exc: Exception) -> dict[str, Any]:
    """The manager-free store-failure reply, shared by every recipe write path."""
    return {
        "ok": False,
        "error": f"tool_recipe_store_failed:{type(exc).__name__}",
        "detail": str(exc)[:240],
    }


def _store_failure(exc: Exception, manager: dict[str, Any]) -> dict[str, Any]:
    return {**_store_error(exc), "manager": manager, "surface": "manager_mcp"}


def _put(
    root: Path, recipe: tr.Recipe, *, connection: sqlite3.Connection | None = None
) -> dict[str, Any]:
    """Insert one manifest, mapping the store's refusals onto stable reasons.

    The manager-free core of :func:`_persist`, shared with :func:`seed_repository`.
    The store refuses a second write to the same ``(id, version)`` and refuses
    binding a stored digest to a different identity. Both are the same fact for
    a caller -- this exact manifest identity is already taken and immutable --
    so both surface ``tool_recipes.REASON_DUPLICATE``, the module's own stable
    string for a duplicate definition, with the store's message alongside it.
    """
    try:
        if connection is None:
            receipt = store.put_recipe(root, recipe)
        else:
            receipt = store.put_recipe(root, recipe, _connection=connection)
    except store.ToolRecipeStoreConflictError as exc:
        return {
            "ok": False,
            "error": str(exc)[:240],
            "reason_code": tr.REASON_DUPLICATE,
            "recipe_id": recipe.id,
            "version": recipe.version,
        }
    except (store.ToolRecipeStoreError, OSError, sqlite3.Error) as exc:
        return _store_error(exc)
    return {
        "ok": True,
        "schema_id": receipt["schema_id"],
        "recipe_id": receipt["recipe_id"],
        "version": receipt["version"],
        "digest": receipt["digest"],
    }


def _persist(root: Path, recipe: tr.Recipe, manager: dict[str, Any]) -> dict[str, Any]:
    """:func:`_put` bound to the verified manager route that asked for it."""
    return {**_put(root, recipe), "manager": manager, "surface": "manager_mcp"}


def register(*, manifest: Mapping[str, Any]) -> dict[str, Any]:
    """MANAGER WRITE: persist one caller-defined tool recipe manifest.

    Every field of the manifest is the caller's; nothing is inferred, defaulted
    into plausibility or generated here. The manifest is reconstructed through
    :func:`tool_recipes.recipe_from_mapping`, so an invalid one is refused with
    its stable ``reason`` before any write, and a manifest whose ``(id,
    version)`` is already stored is refused without touching the stored row --
    a version, once written, is immutable.

    This registers a DESCRIPTION. It never runs the invocation it describes.
    """
    root, manager = _manager_context()
    if root is None:
        return manager
    if not core.writes_allowed():
        return _write_gate(manager)
    try:
        recipe = _build(manifest)
    except tr.RecipeError as exc:
        return {
            "ok": False,
            "error": exc.message[:240],
            "reason_code": exc.reason,
            "manager": manager,
            "surface": "manager_mcp",
        }
    except Exception as exc:  # noqa: BLE001 -- an unmodelled payload is a bad manifest
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}"[:240],
            "reason_code": tr.REASON_BAD_MANIFEST,
            "manager": manager,
            "surface": "manager_mcp",
        }
    result = _persist(root, recipe, manager)
    if result.get("ok"):
        # What run will demand: the same privileged-capability rule run
        # applies, stated at registration so the caller is not surprised later.
        result["requires_grant"] = required_grants(recipe)
        result["origin"] = recipe_origin(recipe)
    return result


def unregister(*, recipe_id: str, version: str) -> dict[str, Any]:
    """MANAGER WRITE: retire one project recipe version from this repository.

    The repository comes only from the verified manager route and the actor
    only from :func:`_actor`; neither is a parameter. A builtin (a stored row
    equal to a :data:`CANONICAL_RECIPES` entry by id, version and digest) is
    refused with :data:`REASON_BUILTIN_RECIPE`, an unknown or already retired
    ``(id, version)`` with ``tool_recipes.REASON_UNKNOWN_RECIPE``. Retirement
    is additive: the stored row and every run receipt stay, so the identity can
    never be re-registered (versions are immutable -- an update is a new
    version plus unregister of the old one) and ``recipe_usage`` keeps its
    evidence.
    """
    root, manager = _manager_context()
    if root is None:
        return manager
    if not core.writes_allowed():
        refused = _write_gate(manager)
        refused["reason_code"] = "write_gate_closed"
        return refused
    wanted_id = str(recipe_id or "").strip()
    wanted_version = str(version or "").strip()
    if not wanted_id or not wanted_version:
        return {
            "ok": False,
            "error": "recipe_id and version must be non-empty strings",
            "reason_code": tr.REASON_UNKNOWN_RECIPE,
            "manager": manager,
            "surface": "manager_mcp",
        }
    try:
        stored = store.get_recipe(root, wanted_id, wanted_version)
    except (store.ToolRecipeStoreError, tr.RecipeError, OSError, sqlite3.Error) as exc:
        return _store_failure(exc, manager)
    if stored is None:
        return {
            "ok": False,
            "error": f"recipe {wanted_id!r}@{wanted_version!r} is not registered",
            "reason_code": tr.REASON_UNKNOWN_RECIPE,
            "recipe_id": wanted_id,
            "version": wanted_version,
            "manager": manager,
            "surface": "manager_mcp",
        }
    if recipe_origin(stored) == RECIPE_ORIGIN_BUILTIN:
        return {
            "ok": False,
            "error": "builtin catalogue recipes cannot be unregistered",
            "reason_code": REASON_BUILTIN_RECIPE,
            "recipe_id": wanted_id,
            "version": wanted_version,
            "manager": manager,
            "surface": "manager_mcp",
        }
    try:
        actor = _actor(manager)
        receipt = store.retire_recipe(root, wanted_id, wanted_version, actor.key)
    except store.ToolRecipeStoreNotFoundError as exc:
        return {
            "ok": False,
            "error": str(exc)[:240],
            "reason_code": tr.REASON_UNKNOWN_RECIPE,
            "recipe_id": wanted_id,
            "version": wanted_version,
            "manager": manager,
            "surface": "manager_mcp",
        }
    except tr.RecipeError as exc:
        return {
            "ok": False,
            "error": exc.message[:240],
            "reason_code": exc.reason,
            "manager": manager,
            "surface": "manager_mcp",
        }
    except (store.ToolRecipeStoreError, OSError, sqlite3.Error) as exc:
        return _store_failure(exc, manager)
    return {
        "ok": True,
        **receipt,
        "origin": RECIPE_ORIGIN_PROJECT,
        "manager": manager,
        "surface": "manager_mcp",
    }


def seed_canonical() -> dict[str, Any]:
    """MANAGER WRITE: install :data:`CANONICAL_RECIPES` into this repository.

    Idempotent by the store's own immutability rather than by a check here: a
    catalogue entry whose ``(id, version)`` is already stored is reported as
    ``already_registered`` and its stored row is left untouched, so running this
    twice converges instead of failing.

    Every entry describes an invocation this repository genuinely performs; the
    call site is named in the manifest's ``purpose`` and in the comment above
    its definition. This function persists those descriptions and runs none of
    them.

    **Per-project, not a fixed list.** The 18 universal entries -- the git
    workspace/finalization/diff probes and the packaged operator modules -- are
    true of any repository AIWorkHub manages and are always installed. The four
    that depend on a toolchain or on paths that must exist in the TARGET project
    are installed only when :func:`seeding_plan` measures them present, so a
    project without Node never receives ``validation.node_test`` and a project
    that does not have this repository's package gate tests never receives
    ``validation.package_gate_pytest``. ``withheld`` reports every entry that
    was skipped and the measured reason, so a thin seed is legible rather than
    mysterious.
    """
    root, manager = _manager_context()
    if root is None:
        return manager
    if not core.writes_allowed():
        return _write_gate(manager)
    return {**seed_repository(root), "manager": manager, "surface": "manager_mcp"}


# NF-2026-02873: why the init-time seed withholds the conditional entries. It
# never runs the toolchain probe (measured 16.9 s cold), so their verdict is
# not measured there; the bootstrap-scheduled full seed measures them.
REASON_CONDITIONAL_NOT_EVALUATED = "not_evaluated:include_conditional_false"


def seed_repository(root: str | Path, *, include_conditional: bool = True) -> dict[str, Any]:
    """Install the seeding plan into ``root``; no manager identity, no write gate.

    The shared persist loop behind :func:`seed_canonical` (which adds its own
    manager and write gates), repository initialization and the bootstrap
    seed. ``include_conditional=False`` selects only :data:`UNIVERSAL_RECIPES`
    plus the project's ``tools/`` library and never calls
    :func:`_project_evidence` or lists the tree; every conditional entry is then
    reported ``withheld`` with :data:`REASON_CONDITIONAL_NOT_EVALUATED`.

    One store connection carries the whole batch. ``synchronous=NORMAL`` on
    that connection (WAL mode) drops the per-commit fsync, which is what each
    ``put_recipe`` commit otherwise pays; every row is immutable content that a
    reseed reproduces exactly, so a lost tail after a power cut is re-inserted
    by the next seed rather than lost.
    """
    target = Path(root).resolve()
    if include_conditional:
        plan = seeding_plan(target)
        selected: Sequence[tr.Recipe] = plan["selected"]
        withheld: list[dict[str, Any]] = plan["withheld"]
        toolchain: dict[str, Any] = plan["toolchain"]
    else:
        selected, _eligible, _library, _refused = _universal_and_library(target)
        by_id = {recipe.id: recipe for recipe in CANONICAL_RECIPES}
        withheld = [
            {
                "recipe_id": requirement.recipe_id,
                "version": by_id[requirement.recipe_id].version,
                "reasons": [REASON_CONDITIONAL_NOT_EVALUATED],
            }
            for requirement in CONDITIONAL_REQUIREMENTS
        ]
        toolchain = {"measured": False, "error": REASON_CONDITIONAL_NOT_EVALUATED}
    registered: list[dict[str, str]] = []
    already: list[dict[str, str]] = []
    failed: list[dict[str, Any]] = []
    connection: sqlite3.Connection | None = None
    try:
        connection = store._connect(target)
        connection.execute("PRAGMA synchronous=NORMAL")
    except (store.ToolRecipeStoreError, OSError, sqlite3.Error) as exc:
        if connection is not None:
            connection.close()  # the PRAGMA failed on an open handle: release the file
            connection = None
        failure = _store_error(exc)["error"]
        failed = [
            {"recipe_id": recipe.id, "version": recipe.version, "error": failure}
            for recipe in selected
        ]
    if connection is not None:
        try:
            for recipe in selected:
                result = _put(target, recipe, connection=connection)
                entry = {"recipe_id": recipe.id, "version": recipe.version}
                if result.get("ok"):
                    registered.append({**entry, "digest": str(result["digest"])})
                elif result.get("reason_code") == tr.REASON_DUPLICATE:
                    already.append(entry)
                else:
                    failed.append({**entry, "error": result.get("error")})
        finally:
            connection.close()
    return {
        "ok": not failed,
        "catalogue_size": len(CANONICAL_RECIPES),
        "selected_count": len(selected),
        "registered": registered,
        "already_registered": already,
        "failed": failed,
        "withheld": withheld,
        "toolchain": toolchain,
    }


# ---------------------------------------------------------------------------
# NF-2026-02873: the bootstrap-scheduled full seed
# ---------------------------------------------------------------------------

SEED_MARKER_REL = (
    Path(repository_state.HUB_DIRNAME) / repository_state.RUNTIME_DIRNAME / "recipe_seed.json"
)
SEED_MARKER_SCHEMA_ID = "aiworkhub.recipe_seed_marker.v1"
_SEED_LOCK = threading.RLock()  # reentrant: a synchronous worker seam may finish under it
# At most one seed worker per repository, and at most this many repositories
# with a live worker per process: the thread count is bounded by both.
_SEED_WORKERS: dict[str, threading.Thread] = {}
_SEED_WORKER_LIMIT = 8


def seed_digest(root: str | Path) -> str:
    """Content digest of what a full seed would install, minus the toolchain verdict.

    ``(id, version)`` of every catalogue entry plus ``(id, version, digest)``
    of every accepted ``tools/`` recipe. A catalogue release or a tool edit
    changes it; an unchanged repository keeps it, so its bootstrap seeds nothing.
    """
    library, _refused = project_tools.scan(Path(root))
    identity = {
        "catalogue": sorted([recipe.id, recipe.version] for recipe in CANONICAL_RECIPES),
        "library": sorted([recipe.id, recipe.version, recipe.digest] for recipe in library),
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _recorded_seed_digest(target: Path) -> str:
    """The digest of the last successful full seed; ``""`` when absent or unreadable.

    Unreadable reads as "never seeded", so the worst case is one idempotent reseed.
    """
    try:
        payload = json.loads((target / SEED_MARKER_REL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(payload, dict) or payload.get("schema_id") != SEED_MARKER_SCHEMA_ID:
        return ""
    return str(payload.get("digest") or "")


def _seed_pass(target: Path, digest: str) -> dict[str, Any]:
    """One full seed of ``target``; records ``digest`` only when nothing failed.

    ``digest`` is the one computed when the pass was scheduled, so a tools/
    edit made while it ran is seen as a change by the next bootstrap. A host
    whose toolchain could not be measured withheld every conditional recipe on
    an unknown, so no digest is recorded and the next bootstrap retries.
    """
    from . import task_store  # local import: task_store lazily imports this module

    try:
        result = seed_repository(target, include_conditional=True)
        if result["ok"] and result["toolchain"].get("measured"):
            task_store._atomic_write_json(
                target / SEED_MARKER_REL,
                {
                    "schema_id": SEED_MARKER_SCHEMA_ID,
                    "digest": digest,
                    "registered": len(result["registered"]),
                    "already_registered": len(result["already_registered"]),
                    "withheld": len(result["withheld"]),
                },
            )
        return result
    except Exception as exc:  # noqa: BLE001 - a background seed fault never escapes its thread
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:240]}
    finally:
        with _SEED_LOCK:
            if _SEED_WORKERS.get(str(target)) is threading.current_thread():
                del _SEED_WORKERS[str(target)]


def _start_seed_worker(target: Path, digest: str) -> threading.Thread:
    """Start the full seed on its own thread; the seam tests join or replace.

    Unlike task hygiene (``core._run_off_request_path``, caller's thread) this
    must leave the request thread: the full plan runs the toolchain probe,
    measured 16.9 s cold. ``core._run_off_request_path`` records why a thread
    per bootstrap was a fork hazard; this one is digest-gated, so it starts
    once per catalogue release or tools/ edit, and ends when the seed does.
    """
    worker = threading.Thread(
        target=_seed_pass,
        args=(target, digest),
        name=f"aiworkhub-recipe-seed:{target.name}",
        daemon=True,
    )
    worker.start()
    return worker


def seed_worker(root: str | Path) -> threading.Thread | None:
    """The live seed worker for ``root``, if one is running."""
    with _SEED_LOCK:
        return _SEED_WORKERS.get(str(Path(root).resolve()))


def schedule_seed(root: str | Path) -> dict[str, Any]:
    """Bootstrap hook: schedule a full seed of ``root`` when its digest changed.

    Returns the small ``recipe_seed`` block: ``state`` is
    ``skipped_read_only`` (write gate closed), ``current`` (the recorded
    digest matches; no seeding work), ``running`` (a worker is already
    seeding), ``deferred`` (the per-process worker bound is reached) or
    ``scheduled``. Only :func:`project_tools.scan` and one marker read run on
    the caller's thread.
    """
    if not core.writes_allowed():
        return {"state": "skipped_read_only"}
    target = Path(root).resolve()
    digest = seed_digest(target)
    if _recorded_seed_digest(target) == digest:
        return {"state": "current", "digest": digest[:16]}
    key = str(target)
    with _SEED_LOCK:
        running = _SEED_WORKERS.get(key)
        if running is not None and running.is_alive():
            return {"state": "running", "digest": digest[:16]}
        for stale in [name for name, worker in _SEED_WORKERS.items() if not worker.is_alive()]:
            del _SEED_WORKERS[stale]
        if len(_SEED_WORKERS) >= _SEED_WORKER_LIMIT:
            return {"state": "deferred", "reason": f"seed_worker_limit:{_SEED_WORKER_LIMIT}"}
        _SEED_WORKERS[key] = _start_seed_worker(target, digest)
    return {"state": "scheduled", "digest": digest[:16]}


def run(
    *,
    recipe_id: str,
    version: str | None = None,
    params: Mapping[str, Any] | None = None,
    grant_capabilities: Any = (),
    detach: bool = False,
    accept_task_id: str | None = None,
    accept_request_id: str | None = None,
) -> dict[str, Any]:
    """MANAGER EXECUTE: run one PERSISTED recipe and return a bounded digest.

    Read-only by default, and that is not a second policy invented here:
    ``tool_recipes.validate_invocation`` refuses any recipe whose declared
    capabilities the caller has not granted, exactly as ``discover`` does, so a
    recipe declaring ``write`` or ``network`` simply does not validate unless
    ``grant_capabilities`` names it. The repository write gate is applied on
    top of that for the same recipes -- a read-only recipe needs neither.

    What runs is the immutable stored manifest, not a mapping typed at call
    time. A non-zero exit is a RESULT, not an error: the digest carries the
    return code, the bounded tails and the path of the full output.

    ``accept_task_id`` + ``accept_request_id`` (both or neither) bind the run
    to that review_ready request's exact candidate for the accept gate
    (NF-2026-01835): detach is implied, the recipe, version and params must
    equal ``.aiworkhub/config/accept_gate.json``, and a receipt naming the run
    is written under ``.aiworkhub/runtime/accept_gate/``.
    """
    root, manager = _manager_context()
    if root is None:
        return manager
    accept_task = str(accept_task_id or "").strip()
    accept_request = str(accept_request_id or "").strip()
    if bool(accept_task) != bool(accept_request):
        return {
            "ok": False,
            "error": "accept_binding_incomplete: pass accept_task_id and accept_request_id together",
            "reason_code": recipe_runner.REASON_ACCEPT_BINDING_INCOMPLETE,
            "manager": manager,
            "surface": "manager_mcp",
        }
    bound = bool(accept_task)
    detach = detach or bound
    wanted = str(recipe_id or "").strip()
    if not wanted:
        return {
            "ok": False,
            "error": "recipe_id must be a non-empty string",
            "reason_code": tr.REASON_UNKNOWN_RECIPE,
            "manager": manager,
            "surface": "manager_mcp",
        }
    if isinstance(grant_capabilities, (str, bytes)):
        return {
            "ok": False,
            "error": "grant_capabilities must be a list of strings, not a string",
            "reason_code": tr.REASON_INVALID_TYPE,
            "manager": manager,
            "surface": "manager_mcp",
        }
    granted = tuple(str(cap) for cap in (grant_capabilities or ()))

    try:
        registry = store.load_registry(root)
        recipe = registry.get(wanted, version)
    except tr.RecipeError as exc:
        return {
            "ok": False,
            "error": exc.message[:240],
            "reason_code": exc.reason,
            "manager": manager,
            "surface": "manager_mcp",
        }
    except (store.ToolRecipeStoreError, OSError, sqlite3.Error) as exc:
        return _store_failure(exc, manager)

    privileged = required_grants(recipe)
    if privileged and not core.writes_allowed():
        gate = _write_gate(manager)
        gate["recipe_id"] = recipe.id
        gate["required_capabilities"] = sorted(privileged)
        return gate

    if bound and not core.writes_allowed():
        return _write_gate(manager)

    try:
        if bound:
            started = accept_gate.start_accept_run(
                root,
                recipe,
                task_id=accept_task,
                request_id=accept_request,
                params=params or {},
                grant_capabilities=granted,
                actor=_actor(manager),
                manager=manager,
            )
            if not started.get("ok"):
                return {
                    **started,
                    "recipe_id": recipe.id,
                    "version": recipe.version,
                    "manager": manager,
                    "surface": "manager_mcp",
                }
        elif detach:
            started = recipe_runner.start_detached_run(
                root,
                recipe,
                params or {},
                grant_capabilities=granted,
                actor=_actor(manager),
            )
        else:
            digest = recipe_runner.run_recipe(
                root,
                recipe,
                params or {},
                grant_capabilities=granted,
                actor=_actor(manager),
            )
    except tr.RecipeError as exc:
        return {
            "ok": False,
            "error": exc.message[:240],
            "reason_code": exc.reason,
            "recipe_id": recipe.id,
            "version": recipe.version,
            "required_capabilities": list(recipe.capabilities),
            "granted_capabilities": list(granted),
            "manager": manager,
            "surface": "manager_mcp",
        }
    except recipe_runner.RecipeRunError as exc:
        return {
            "ok": False,
            "error": exc.message[:240],
            "reason_code": exc.reason,
            "recipe_id": recipe.id,
            "version": recipe.version,
            "manager": manager,
            "surface": "manager_mcp",
        }
    if detach:
        return {"ok": True, **started, "manager": manager, "surface": "manager_mcp"}
    if recipe.id == TEST_IMPACT_REFRESH_RECIPE_ID and (params or {}).get("action") == "start":
        # NF-2026-02742: the recipe process only enqueued and exited at once; the hub runs
        # the queued whole-suite refresh on a thread it owns, below every slot holder.
        from . import test_impact_refresh

        digest = {**digest, **test_impact_refresh.schedule_drain(root)}
    return {"ok": True, **digest, "manager": manager, "surface": "manager_mcp"}


def run_status(*, run_id: str, wait_seconds: float = 0.0) -> dict[str, Any]:
    """MANAGER READ: the record of one detached recipe run, optionally awaited."""
    root, manager = _manager_context()
    if root is None:
        return manager
    try:
        record = recipe_runner.read_detached_status(
            root, str(run_id or ""), wait_seconds=wait_seconds
        )
    except recipe_runner.RecipeRunError as exc:
        return {
            "ok": False,
            "error": exc.message[:240],
            "reason_code": exc.reason,
            "manager": manager,
            "surface": "manager_mcp",
        }
    return {"ok": True, **record, "manager": manager, "surface": "manager_mcp"}


def list_registered(*, limit: int = DEFAULT_LIST_LIMIT, offset: int = 0) -> dict[str, Any]:
    """MANAGER READ: bounded identity/contract listing of persisted manifests.

    An absent or empty store is a legitimate repository state and returns an
    empty list with ``registry_count`` zero. A stored row whose digest does not
    cover its payload is a different fact entirely, and the store raises rather
    than serving it; that surfaces here as an explicit store failure.
    """
    root, manager = _manager_context()
    if root is None:
        return manager
    bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
    try:
        recipes = store.list_recipes(root, limit=bounded, offset=max(0, int(offset)))
    except (store.ToolRecipeStoreError, tr.RecipeError, OSError, sqlite3.Error) as exc:
        return _store_failure(exc, manager)
    return {
        "ok": True,
        "schema_id": store.SCHEMA_ID,
        "registry_count": len(recipes),
        "limit": bounded,
        "offset": max(0, int(offset)),
        "recipes": [
            {**_summary(recipe), "consumer": recipe_consumer(recipe.id)}
            for recipe in recipes
        ],
        "manager": manager,
        "surface": "manager_mcp",
    }


def usage(
    *, limit: int = DEFAULT_LIST_LIMIT, since: str | None = None
) -> dict[str, Any]:
    """MANAGER READ: which registered recipes are actually being used, by whom.

    The registry could always say how many recipes existed, and once receipts
    landed the panel said ``measured`` -- of ROWS. It could not say whether
    anything USED them. Measured on this repository when that gap was found:
    22 recipes registered, 7 with any receipt at all, and every one of those
    receipts produced by verification agents exercising the plumbing within
    minutes of each other -- none by a model doing real work, and none
    attributable to anyone, because a receipt bound no actor.

    This joins the two halves that answer the real question. Every REGISTERED
    recipe appears, whether or not it has ever run, because "registered and
    never run" is the actionable state and is invisible in a list built from
    receipts alone. Per recipe: runs, how many DISTINCT verified actors ran it,
    first and last run, the exit-code distribution, and the bytes those runs
    returned to their callers.

    ``since`` is compared against the stored ISO-8601 UTC ``created_at``, so it
    bounds the window without a second time vocabulary. Note the asymmetry it
    creates and does not hide: ``registered_count`` is every stored manifest,
    while the run evidence is only the window -- a recipe last used before
    ``since`` reads as unused WITHIN THAT WINDOW, and ``window_only`` says so.
    """
    root, manager = _manager_context()
    if root is None:
        return manager
    bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
    window = str(since).strip() if since is not None and str(since).strip() else None
    try:
        recipes = store.list_recipes(root, limit=MAX_LIST_LIMIT)
        measured = store.usage_by_recipe(
            root, limit=store.MAX_USAGE_LIMIT, since=window
        )
        totals = store.actor_totals(root, since=window)
        hand_matches = hand_command_matches(root, since=window)
        hand_counts = hand_matches["by_recipe"]
    except (store.ToolRecipeStoreError, tr.RecipeError, OSError, sqlite3.Error) as exc:
        return _store_failure(exc, manager)

    # Keyed on (id, version), the store's own manifest identity. Keying on the
    # id alone would attach one usage row to every registered version of that
    # recipe and count a single used recipe as many times as it has versions --
    # and the operator recipes exist at two versions precisely because their
    # argv changed, so this case is live rather than theoretical.
    by_key = {(row["recipe_id"], row["version"]): row for row in measured}
    rows: list[dict[str, Any]] = []
    for recipe in recipes:
        row = by_key.get((recipe.id, recipe.version))
        rows.append(
            {
                "recipe_id": recipe.id,
                "consumer": recipe_consumer(recipe.id),
                "version": recipe.version,
                "task_kind": recipe.task_kind.value,
                "risk_class": recipe.risk_class.value,
                # The distinction the panel exists to make. A registered recipe
                # nobody has run is not a degraded reading or a missing sample:
                # it is a measured, actionable fact, and folding it into a
                # green "measured" is the same defect as the "no sample" one.
                "used": row is not None,
                "runs": int(row["runs"]) if row else 0,
                "distinct_actors": int(row["distinct_actors"]) if row else 0,
                "attributed_runs": int(row["attributed_runs"]) if row else 0,
                "unattributed_runs": int(row["unattributed_runs"]) if row else 0,
                # NF-2026-02458: manager routes vs the hub's own validation.
                "manager_runs": int(row.get("manager_runs") or 0) if row else 0,
                "internal_runs": int(row.get("internal_runs") or 0) if row else 0,
                # NF-2026-02903: allowed hand commands this recipe covers, per id
                # (None when the gate log is unreadable -- never a silent 0).
                "hand_command_matches": (
                    None if hand_counts is None else int(hand_counts.get(recipe.id, 0))
                ),
                "first_run": row["first_run"] if row else "",
                "last_run": row["last_run"] if row else "",
                "returned_digest_bytes": (
                    int(row["returned_digest_bytes"]) if row else 0
                ),
                "exit_distribution": dict(row["exit_distribution"]) if row else {},
            }
        )
    # Receipts can outlive the manifest they name -- a version is immutable, but
    # nothing forces a store to keep a manifest a receipt refers to. Those runs
    # are real evidence and are reported rather than dropped, under an
    # explicitly separate key so they can never be mistaken for a registration.
    known = {(recipe.id, recipe.version) for recipe in recipes}
    unregistered = [
        row for row in measured if (row["recipe_id"], row["version"]) not in known
    ]

    used = sum(1 for row in rows if row["used"])
    unused_manager = sum(
        1
        for row in rows
        if not row["used"] and row["consumer"] == RECIPE_CONSUMER_MANAGER
    )
    unused_hub_internal = sum(
        1
        for row in rows
        if not row["used"] and row["consumer"] == RECIPE_CONSUMER_HUB_INTERNAL
    )
    rows.sort(key=lambda row: (-row["runs"], row["recipe_id"], row["version"]))
    return {
        "ok": True,
        "schema_id": store.RECEIPT_SCHEMA_ID,
        "registered_count": len(recipes),
        "used_count": used,
        "unused_count": len(recipes) - used,
        "unused_manager_count": unused_manager,
        "unused_hub_internal_count": unused_hub_internal,
        "run_count": int(totals["runs"]),
        "distinct_actor_count": int(totals["distinct_actors"]),
        "attributed_run_count": int(totals["attributed_runs"]),
        "unattributed_run_count": int(totals["unattributed_runs"]),
        # NF-2026-02458: who ran recipes, by audience, over every measured row.
        "manager_run_count": sum(int(row.get("manager_runs") or 0) for row in measured),
        "internal_run_count": sum(int(row.get("internal_runs") or 0) for row in measured),
        "hand_command_matches": hand_matches,
        "since": window or "",
        "window_only": window is not None,
        "limit": bounded,
        "returned_count": min(len(rows), bounded),
        "truncated": len(rows) > bounded,
        "recipes": rows[:bounded],
        "unregistered_usage": unregistered,
        "manager": manager,
        "surface": "manager_mcp",
    }


def show(*, recipe_id: str, version: str | None = None) -> dict[str, Any]:
    """MANAGER READ: one persisted manifest in its exact canonical form.

    With ``version`` omitted the highest stored version of ``recipe_id`` wins,
    resolved by the registry's own :func:`tool_recipes.version_key` ordering
    rather than by string comparison. The returned ``manifest`` is exactly the
    payload :func:`tool_recipes.recipe_digest` hashes, so a caller can verify
    the reported digest without trusting this surface.
    """
    root, manager = _manager_context()
    if root is None:
        return manager
    wanted = str(recipe_id or "").strip()
    if not wanted:
        return {
            "ok": False,
            "error": "recipe_id must be a non-empty string",
            "reason_code": tr.REASON_UNKNOWN_RECIPE,
            "manager": manager,
            "surface": "manager_mcp",
        }
    try:
        registry = store.load_registry(root)
        recipe = registry.get(wanted, version)
    except tr.RecipeError as exc:
        return {
            "ok": False,
            "error": exc.message[:240],
            "reason_code": exc.reason,
            "manager": manager,
            "surface": "manager_mcp",
        }
    except (store.ToolRecipeStoreError, OSError, sqlite3.Error) as exc:
        return _store_failure(exc, manager)
    return {
        "ok": True,
        "schema_id": store.SCHEMA_ID,
        **_summary(recipe),
        "manifest": tr.recipe_payload(recipe),
        "manager": manager,
        "surface": "manager_mcp",
    }


# ---------------------------------------------------------------------------
# The canonical catalogue.
#
# Every entry below describes an argv vector this repository's own machinery
# actually builds and hands to ``subprocess`` elsewhere.  The call site is named
# in each ``purpose`` string so the claim is checkable, and a reader who cannot
# find the named line should treat the entry as wrong rather than as documented
# intent: a recipe that does not match a real invocation makes the panel lie.
#
# Declaring these does not execute them.  Each is built here by the ordinary
# ``Recipe`` constructor, which enforces the module's shell-safety policy at
# import time -- an unsafe literal or a non-literal ``argv[0]`` in this file
# fails the import rather than reaching the store.
#
# ``capabilities`` is declared where the invocation genuinely mutates the
# repository or executes repository code.  That is load-bearing, not decorative:
# ``tool_recipes.discover`` refuses a recipe whose required capabilities the
# caller has not granted, so the read-only entries are the ones a zero-capability
# discovery returns.
#
# ``resource_bounds`` carries the timeout the calling code actually applies:
# ``worker_workspace.WORKTREE_CREATE_TIMEOUT_SECONDS`` (600s) for provisioning
# and ``worker_workspace.DEFAULT_FINALIZATION_GIT_TIMEOUT_SECONDS`` (5s) for the
# finalization probes.  The validation commands are run under a caller-supplied
# budget, so those entries declare no runtime bound rather than inventing one.
# ---------------------------------------------------------------------------

_WORKTREE_TIMEOUT_SECONDS = 600  # worker_workspace.WORKTREE_CREATE_TIMEOUT_SECONDS
_FINALIZATION_GIT_TIMEOUT_SECONDS = 5.0  # DEFAULT_FINALIZATION_GIT_TIMEOUT_SECONDS

_STDOUT_REPORT = tr.OutputSpec(
    name="report",
    type=tr.OutputType.STDOUT,
    description="Captured stdout/stderr of the invocation.",
)
_STDOUT_PATHS = tr.OutputSpec(
    name="paths",
    type=tr.OutputType.STDOUT,
    description="NUL-separated repository-relative paths on stdout.",
)
_EXIT_STATUS = tr.OutputSpec(
    name="exit_status",
    type=tr.OutputType.STDOUT,
    description="Process exit status; the invocation reports through it alone.",
)

_STDOUT_JSON = tr.OutputSpec(
    name="report",
    type=tr.OutputType.STDOUT,
    description="One bounded JSON object on stdout; exit 2 when unanswerable.",
)

_PATH_LIST = tr.ParamType.LIST


def _path_list(name: str, *, required: bool = True) -> tr.ParamSpec:
    return tr.ParamSpec(
        name=name,
        type=_PATH_LIST,
        required=required,
        item_type=tr.ParamType.PATH,
    )


def _limit(name: str = "limit", *, default: int, maximum: int) -> tr.ParamSpec:
    return tr.ParamSpec(
        name=name,
        type=tr.ParamType.INT,
        default=default,
        minimum=1,
        maximum=maximum,
    )


def _optional_filter(name: str) -> tr.ParamSpec:
    """An optional filter, spelled as a value rather than as an absent flag.

    ``render_argv`` expands an omitted LIST slot to zero arguments but REFUSES
    an omitted scalar slot, so an optional scalar filter needs a default or its
    flag would have no value to render. Every script here reads the literal
    ``all`` as "no filter", which keeps the argv shape fixed: the same token
    count every time, with the filter visible in the vector rather than
    inferred from its absence.
    """
    return tr.ParamSpec(name=name, type=tr.ParamType.STR, default="all")


CANONICAL_RECIPES: tuple[tr.Recipe, ...] = (
    # ---- Card validation commands -------------------------------------
    # task_templates._validation_commands_for builds each of these as a
    # space-joined string that the launcher later splits and runs.
    #
    # `" ".join([COMMAND_PYTHON, "-m", "pytest", "-q", *py_tests])`
    #   -- src/aiworkhub/task_templates.py:619-621 (COMMAND_PYTHON = "python",
    #   task_templates.py:93).
    tr.Recipe(
        id="aiworkhub.validation.pytest",
        version="1.0.0",
        purpose=(
            "Run a card's declared Python test paths. Emitted by "
            "task_templates._validation_commands_for (src/aiworkhub/"
            "task_templates.py:619-621) and executed by the launcher's "
            "validation runner."
        ),
        task_kind=tr.TaskKind.TEST,
        parameters=(_path_list("test_paths"),),
        outputs=(_STDOUT_REPORT,),
        capabilities=(tr.CAPABILITY_WRITE,),
        risk_class=tr.RiskClass.MEDIUM,
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("pytest"),
            tr.lit("-q"),
            tr.slot("test_paths"),
        ),
    ),
    # `" ".join([COMMAND_PYTHON, "-m", "ruff", "check", *py_production, *py_tests])`
    #   -- src/aiworkhub/task_templates.py:623-627.  ``check`` without ``--fix``
    #   reads and reports only, so no capability is required.
    tr.Recipe(
        id="aiworkhub.validation.ruff_check",
        version="1.0.0",
        purpose=(
            "Lint a card's declared Python production and test paths. Emitted "
            "by task_templates._validation_commands_for (src/aiworkhub/"
            "task_templates.py:623-627). Read-only: no --fix is ever passed."
        ),
        task_kind=tr.TaskKind.LINT,
        parameters=(_path_list("check_paths"),),
        outputs=(_STDOUT_REPORT,),
        risk_class=tr.RiskClass.LOW,
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("ruff"),
            tr.lit("check"),
            tr.slot("check_paths"),
        ),
    ),
    # `" ".join([COMMAND_NODE, "--test", *node_tests])`
    #   -- src/aiworkhub/task_templates.py:629 (COMMAND_NODE = "node",
    #   task_templates.py:94).
    tr.Recipe(
        id="aiworkhub.validation.node_test",
        version="1.0.0",
        purpose=(
            "Run a card's declared Node test paths with the Node built-in test "
            "runner. Emitted by task_templates._validation_commands_for "
            "(src/aiworkhub/task_templates.py:629)."
        ),
        task_kind=tr.TaskKind.TEST,
        parameters=(_path_list("test_paths"),),
        outputs=(_STDOUT_REPORT,),
        capabilities=(tr.CAPABILITY_WRITE,),
        risk_class=tr.RiskClass.MEDIUM,
        cache_policy=tr.CachePolicy.NEVER,
        argv=(tr.lit("node"), tr.lit("--test"), tr.slot("test_paths")),
    ),
    # `ctest --preset <preset>` -- the CMake counterpart of the two entries
    #   above, for a project that carries CMakePresets.json. Seeded only when
    #   the repository has CMakeLists.txt AND a presets file and ``ctest``
    #   resolves (see CONDITIONAL_REQUIREMENTS).
    tr.Recipe(
        id="aiworkhub.validation.ctest",
        version="1.0.0",
        purpose=(
            "Run a CMake project's tests through a named CMake preset with "
            "ctest. Seeded only for repositories that carry CMakeLists.txt "
            "and CMakePresets.json (or CMakeUserPresets.json); gated by "
            "CONDITIONAL_REQUIREMENTS in src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.TEST,
        parameters=(
            tr.ParamSpec(name="preset", type=tr.ParamType.STR, required=True),
        ),
        outputs=(_STDOUT_REPORT,),
        capabilities=(tr.CAPABILITY_WRITE,),
        risk_class=tr.RiskClass.MEDIUM,
        cache_policy=tr.CachePolicy.NEVER,
        argv=(tr.lit("ctest"), tr.lit("--preset"), tr.slot("preset")),
    ),
    # `DIFF_CHECK_COMMAND = "git diff --check"`
    #   -- src/aiworkhub/task_templates.py:95, appended by
    #   _validation_commands_for (task_templates.py:631) for every template
    #   that declares generates_diff_check.
    tr.Recipe(
        id="aiworkhub.validation.git_diff_check",
        version="1.0.0",
        purpose=(
            "Reject whitespace errors and conflict markers in a card's diff. "
            "task_templates.DIFF_CHECK_COMMAND (src/aiworkhub/"
            "task_templates.py:95), appended at task_templates.py:631."
        ),
        task_kind=tr.TaskKind.LINT,
        outputs=(_EXIT_STATUS,),
        risk_class=tr.RiskClass.NONE,
        cache_policy=tr.CachePolicy.NEVER,
        argv=(tr.lit("git"), tr.lit("diff"), tr.lit("--check")),
    ),
    # `" ".join([COMMAND_PYTHON, "-m", "pytest", "-q", *gate])` for
    #   gate = PACKAGE_GATE_TESTS -- task_templates._package_gate_commands.  The
    #   targets are read from that tuple, so this recipe cannot drift from the
    #   gate; it has no parameters and its argv is entirely literal tokens.
    #   2.0.0: the gate gained the launch-denial classification node.
    tr.Recipe(
        id="aiworkhub.validation.package_gate_pytest",
        version="2.0.0",
        purpose=(
            "Run the repository gates any src/aiworkhub/ change trips. "
            "task_templates._package_gate_commands over "
            "task_templates.PACKAGE_GATE_TESTS."
        ),
        task_kind=tr.TaskKind.TEST,
        outputs=(_STDOUT_REPORT,),
        capabilities=(tr.CAPABILITY_WRITE,),
        risk_class=tr.RiskClass.MEDIUM,
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("pytest"),
            tr.lit("-q"),
            *(tr.lit(target) for target in task_templates.PACKAGE_GATE_TESTS),
        ),
    ),
    # ---- Worker workspace provisioning --------------------------------
    # `worktree_argv = ["git", "worktree", "add", "--detach"]`, then
    # `worktree_argv.append("--no-checkout")` when no base OID is pinned, then
    # `worktree_argv.extend((str(path), pinned_base_oid or "HEAD"))`
    #   -- src/aiworkhub/worker_workspace.py:4355-4358.  The two branches are two
    #   different argv vectors, so they are two recipes rather than one recipe
    #   with a conditional literal.
    tr.Recipe(
        id="aiworkhub.workspace.git_worktree_add_sparse",
        version="1.0.0",
        purpose=(
            "Register a detached, unchecked-out worktree at HEAD for a worker, "
            "before the sparse definition is applied. The pinned_base_oid-is-"
            "None branch of src/aiworkhub/worker_workspace.py:4355-4358."
        ),
        task_kind=tr.TaskKind.GENERATE,
        parameters=(
            tr.ParamSpec(name="worktree_path", type=tr.ParamType.PATH, required=True),
        ),
        outputs=(_EXIT_STATUS,),
        capabilities=(tr.CAPABILITY_WRITE,),
        risk_class=tr.RiskClass.MEDIUM,
        resource_bounds=tr.ResourceBounds(
            max_runtime_seconds=_WORKTREE_TIMEOUT_SECONDS
        ),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("git"),
            tr.lit("worktree"),
            tr.lit("add"),
            tr.lit("--detach"),
            tr.lit("--no-checkout"),
            tr.slot("worktree_path"),
            tr.lit("HEAD"),
        ),
    ),
    tr.Recipe(
        id="aiworkhub.workspace.git_worktree_add_pinned",
        version="1.0.0",
        purpose=(
            "Register a detached worktree checked out at an exact pinned commit "
            "for a comparator tree. The pinned_base_oid-is-not-None branch of "
            "src/aiworkhub/worker_workspace.py:4355-4358."
        ),
        task_kind=tr.TaskKind.GENERATE,
        parameters=(
            tr.ParamSpec(name="worktree_path", type=tr.ParamType.PATH, required=True),
            tr.ParamSpec(name="base_oid", type=tr.ParamType.STR, required=True),
        ),
        outputs=(_EXIT_STATUS,),
        capabilities=(tr.CAPABILITY_WRITE,),
        risk_class=tr.RiskClass.MEDIUM,
        resource_bounds=tr.ResourceBounds(
            max_runtime_seconds=_WORKTREE_TIMEOUT_SECONDS
        ),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("git"),
            tr.lit("worktree"),
            tr.lit("add"),
            tr.lit("--detach"),
            tr.slot("worktree_path"),
            tr.slot("base_oid"),
        ),
    ),
    # The three-command sparse preparation sequence, in order:
    #   (["git", "sparse-checkout", "init", "--no-cone"], None)
    #   (["git", "sparse-checkout", "set", "--no-cone", "--stdin"], patterns)
    #   (["git", "read-tree", "-mu", "HEAD"], None)
    #   -- src/aiworkhub/worker_workspace.py:697-703, run by
    #   _prepare_sparse_worktree.
    tr.Recipe(
        id="aiworkhub.workspace.git_sparse_checkout_init",
        version="1.0.0",
        purpose=(
            "Initialise a non-cone sparse definition in a fresh worker "
            "worktree. First command of the sequence at "
            "src/aiworkhub/worker_workspace.py:698."
        ),
        task_kind=tr.TaskKind.GENERATE,
        outputs=(_EXIT_STATUS,),
        capabilities=(tr.CAPABILITY_WRITE,),
        risk_class=tr.RiskClass.LOW,
        resource_bounds=tr.ResourceBounds(
            max_runtime_seconds=_WORKTREE_TIMEOUT_SECONDS
        ),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("git"),
            tr.lit("sparse-checkout"),
            tr.lit("init"),
            tr.lit("--no-cone"),
        ),
    ),
    tr.Recipe(
        id="aiworkhub.workspace.git_sparse_checkout_set",
        version="1.0.0",
        purpose=(
            "Write the worker's exact sparse pattern set. Second command of the "
            "sequence at src/aiworkhub/worker_workspace.py:699-702; the patterns "
            "arrive on stdin (--stdin), never as argv, so this manifest declares "
            "no path parameter."
        ),
        task_kind=tr.TaskKind.GENERATE,
        outputs=(_EXIT_STATUS,),
        capabilities=(tr.CAPABILITY_WRITE,),
        risk_class=tr.RiskClass.MEDIUM,
        resource_bounds=tr.ResourceBounds(
            max_runtime_seconds=_WORKTREE_TIMEOUT_SECONDS
        ),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("git"),
            tr.lit("sparse-checkout"),
            tr.lit("set"),
            tr.lit("--no-cone"),
            tr.lit("--stdin"),
        ),
    ),
    tr.Recipe(
        id="aiworkhub.workspace.git_read_tree",
        version="1.0.0",
        purpose=(
            "Materialise the sparse working tree at HEAD. Third command of the "
            "sequence at src/aiworkhub/worker_workspace.py:701."
        ),
        task_kind=tr.TaskKind.GENERATE,
        outputs=(_EXIT_STATUS,),
        capabilities=(tr.CAPABILITY_WRITE,),
        risk_class=tr.RiskClass.MEDIUM,
        resource_bounds=tr.ResourceBounds(
            max_runtime_seconds=_WORKTREE_TIMEOUT_SECONDS
        ),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("git"),
            tr.lit("read-tree"),
            tr.lit("-mu"),
            tr.lit("HEAD"),
        ),
    ),
    # `["git", "sparse-checkout", "disable"]`
    #   -- src/aiworkhub/worker_workspace.py:4980, expanding the combined
    #   review tree to the full union before the overlays are applied.
    tr.Recipe(
        id="aiworkhub.workspace.git_sparse_checkout_disable",
        version="1.0.0",
        purpose=(
            "Expand a combined review tree from its sparse definition to the "
            "full HEAD union before candidate overlays are applied. "
            "src/aiworkhub/worker_workspace.py:4979-4984."
        ),
        task_kind=tr.TaskKind.GENERATE,
        outputs=(_EXIT_STATUS,),
        capabilities=(tr.CAPABILITY_WRITE,),
        risk_class=tr.RiskClass.MEDIUM,
        resource_bounds=tr.ResourceBounds(
            max_runtime_seconds=_WORKTREE_TIMEOUT_SECONDS
        ),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(tr.lit("git"), tr.lit("sparse-checkout"), tr.lit("disable")),
    ),
    # ---- Finalization probes (read-only) ------------------------------
    # `_run(["git", "diff", "--name-only", "-z", "HEAD"], cwd=repo)`
    #   -- src/aiworkhub/worker_workspace.py:4895, in
    #   _canonical_worktree_delta_paths.
    tr.Recipe(
        id="aiworkhub.finalization.git_diff_name_only",
        version="1.0.0",
        purpose=(
            "Read the tracked delta of the live canonical tree against HEAD. "
            "src/aiworkhub/worker_workspace.py:4895 "
            "(_canonical_worktree_delta_paths)."
        ),
        task_kind=tr.TaskKind.SCAN,
        outputs=(_STDOUT_PATHS,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(
            max_runtime_seconds=_FINALIZATION_GIT_TIMEOUT_SECONDS
        ),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("git"),
            tr.lit("diff"),
            tr.lit("--name-only"),
            tr.lit("-z"),
            tr.lit("HEAD"),
        ),
    ),
    # `_run(["git", "diff", "--name-only", "--no-renames", "-z", diff_ref], ...)`
    #   -- src/aiworkhub/worker_workspace.py:5257.  ``--no-renames`` is
    #   load-bearing: without it a staged rename hides its deleted source from
    #   the write-scope check (comment at worker_workspace.py:5251-5256).
    tr.Recipe(
        id="aiworkhub.finalization.git_diff_name_only_no_renames",
        version="1.0.0",
        purpose=(
            "Read a candidate worktree's tracked delta against its base ref "
            "with rename detection off, so a staged rename reports both sides. "
            "src/aiworkhub/worker_workspace.py:5256-5261."
        ),
        task_kind=tr.TaskKind.SCAN,
        parameters=(
            tr.ParamSpec(name="diff_ref", type=tr.ParamType.STR, required=True),
        ),
        outputs=(_STDOUT_PATHS,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(
            max_runtime_seconds=_FINALIZATION_GIT_TIMEOUT_SECONDS
        ),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("git"),
            tr.lit("diff"),
            tr.lit("--name-only"),
            tr.lit("--no-renames"),
            tr.lit("-z"),
            tr.slot("diff_ref"),
        ),
    ),
    # `_run(["git", "ls-files", "--others", "--exclude-standard", "-z"], ...)`
    #   -- src/aiworkhub/worker_workspace.py:4899 and 5265.
    tr.Recipe(
        id="aiworkhub.finalization.git_ls_files_untracked",
        version="1.0.0",
        purpose=(
            "Read the untracked, non-ignored files of a tree as the other half "
            "of its delta. src/aiworkhub/worker_workspace.py:4899 and "
            "worker_workspace.py:5265."
        ),
        task_kind=tr.TaskKind.SCAN,
        outputs=(_STDOUT_PATHS,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(
            max_runtime_seconds=_FINALIZATION_GIT_TIMEOUT_SECONDS
        ),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("git"),
            tr.lit("ls-files"),
            tr.lit("--others"),
            tr.lit("--exclude-standard"),
            tr.lit("-z"),
        ),
    ),
    # `_run(["git", "merge-base", "--is-ancestor", workspace.base_oid, "HEAD"], ...)`
    #   -- src/aiworkhub/worker_workspace.py:5240.  Reached only when the
    #   worktree's administrative HEAD no longer equals its recorded base OID.
    tr.Recipe(
        id="aiworkhub.finalization.git_merge_base_is_ancestor",
        version="1.0.0",
        purpose=(
            "Explain a moved worktree HEAD by proving the recorded base OID is "
            "still an ancestor of it; a non-zero status is an unexplained move. "
            "src/aiworkhub/worker_workspace.py:5239-5244."
        ),
        task_kind=tr.TaskKind.SCAN,
        parameters=(
            tr.ParamSpec(name="base_oid", type=tr.ParamType.STR, required=True),
        ),
        outputs=(_EXIT_STATUS,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(
            max_runtime_seconds=_FINALIZATION_GIT_TIMEOUT_SECONDS
        ),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("git"),
            tr.lit("merge-base"),
            tr.lit("--is-ancestor"),
            tr.slot("base_oid"),
            tr.lit("HEAD"),
        ),
    ),
    # ---- Packaged operator modules -------------------------------------
    #
    # The entries above describe invocations AIWorkHub performs on its own.
    # These describe invocations a MODEL performs, and until now performed by
    # typing a fresh Python heredoc every single time. Measured over 27 manager
    # transcripts: 4,962 Bash calls, of which 2,404 (48%) were ad-hoc Python
    # (1,646 heredocs plus 758 ``python -c``) and only 164 (3%) reused any
    # checked-in script. The targets of those ad-hoc scripts were, in order:
    # runtime logs (589), the task queue database (517), repository files
    # (388), importing aiworkhub modules (195), running tests (139) and
    # parsing spilled MCP JSON (42).
    #
    # Each recipe below runs a module of the ``aiworkhub.recipes`` package that
    # does one of those jobs once, correctly, with explicit typed arguments and
    # bounded JSON output. Every module was verified against this repository's
    # REAL on-disk schema and layout before it was registered -- the task queue
    # opened read-only and its columns read, one process-log directory listed,
    # one attempt-artifacts tree opened -- because a recipe that does not match
    # reality makes the panel lie, which is the exact failure this catalogue
    # exists to end.
    #
    # ``python -m aiworkhub.recipes.<name>``, at version 2.0.0, because 1.0.0
    # rendered ``python scripts/recipes/<name>.py`` -- a path relative to
    # AIWORKHUB'S OWN checkout. In a repository AIWorkHub merely MANAGES that
    # file does not exist, so every one of these recipes registered, validated,
    # rendered a correct-looking argv and could only fail at run time, while
    # the per-project data the module reads (``.aiworkhub/tasking/
    # task_queue.sqlite``, ``.aiworkhub/runtime/``) was sitting there correct.
    # A module path travels with the installed package, so the same manifest is
    # valid everywhere. The version bump is not cosmetic: a stored ``(id,
    # version)`` is immutable, so re-registering 1.0.0 with a different argv
    # would be REFUSED and every store seeded before this change would keep
    # serving the unrunnable vector forever.
    #
    # ``argv[0]`` is the literal ``python``; ``recipe_runner.resolve_executable``
    # binds that name to the repository's own ``.venv`` interpreter, because
    # ``python`` is not on PATH on this host and ``python3`` would run outside
    # the virtualenv.
    #
    # All are read-only and declare no capability EXCEPT
    # ``aiworkhub.operator.repo_test_subset``, which executes repository code.
    tr.Recipe(
        id="aiworkhub.operator.task_events",
        version="2.0.0",
        purpose=(
            "Bounded task_events rows for one card. Replaces the hand-typed "
            "sqlite heredoc against .aiworkhub/tasking/task_queue.sqlite (517 "
            "of 4,962 measured manager Bash calls). Runs "
            "src/aiworkhub/recipes/task_events.py as a package module, so it is "
            "valid in any managed repository; read-only via an immutable=1 "
            "connection. See src/aiworkhub/manager_recipe_tools.py for the "
            "catalogue this belongs to."
        ),
        task_kind=tr.TaskKind.SCAN,
        parameters=(
            tr.ParamSpec(name="task_id", type=tr.ParamType.STR, required=True),
            _optional_filter("event"),
            _limit(default=50, maximum=500),
        ),
        outputs=(_STDOUT_JSON,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(max_runtime_seconds=60),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.recipes.task_events"),
            tr.lit("--task-id"),
            tr.slot("task_id"),
            tr.lit("--event"),
            tr.slot("event"),
            tr.lit("--limit"),
            tr.slot("limit"),
        ),
    ),
    tr.Recipe(
        id="aiworkhub.operator.usage_rollup",
        version="2.0.0",
        purpose=(
            "Aggregate usage_record rows by task, runner, topic, model, role or "
            "day. Replaces the hand-typed cost roll-up, which repeatedly guesses "
            "a usage_record TABLE: it is an EVENT KIND in task_events (6,660 "
            "rows measured). Runs src/aiworkhub/recipes/usage_rollup.py as a "
            "package module; read-only. "
            "Catalogue: src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.SCAN,
        parameters=(
            _optional_filter("task_id"),
            _optional_filter("since"),
            tr.ParamSpec(
                name="group_by",
                type=tr.ParamType.ENUM,
                default="runner",
                values=("task", "runner", "topic", "model", "role", "day"),
            ),
            _limit(default=25, maximum=200),
        ),
        outputs=(_STDOUT_JSON,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(max_runtime_seconds=120),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.recipes.usage_rollup"),
            tr.lit("--task-id"),
            tr.slot("task_id"),
            tr.lit("--since"),
            tr.slot("since"),
            tr.lit("--group-by"),
            tr.slot("group_by"),
            tr.lit("--limit"),
            tr.slot("limit"),
        ),
    ),
    tr.Recipe(
        id="aiworkhub.operator.request_log_tail",
        version="2.0.0",
        purpose=(
            "Bounded tail of one request's captured stream plus its supervisor "
            "summary. Replaces the hand-typed tail of "
            ".aiworkhub/runtime/process_logs/processes/<id>.<stream>.log (589 "
            "of 4,962 measured manager Bash calls targeted runtime logs). Runs "
            "src/aiworkhub/recipes/request_log_tail.py as a package module; "
            "read-only. Catalogue: src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.SCAN,
        parameters=(
            tr.ParamSpec(name="request_id", type=tr.ParamType.STR, required=True),
            tr.ParamSpec(
                name="stream",
                type=tr.ParamType.ENUM,
                default="stdout",
                values=("stdout", "stderr"),
            ),
            _limit("tail_bytes", default=8192, maximum=131072),
        ),
        outputs=(_STDOUT_JSON,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(max_runtime_seconds=60),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.recipes.request_log_tail"),
            tr.lit("--request-id"),
            tr.slot("request_id"),
            tr.lit("--stream"),
            tr.slot("stream"),
            tr.lit("--bytes"),
            tr.slot("tail_bytes"),
        ),
    ),
    tr.Recipe(
        id="aiworkhub.operator.attempt_validation",
        version="2.0.0",
        purpose=(
            "One request's validation payload folded to per-check argv, "
            "returncode, failure_class and diagnostic_tail. Replaces reading a "
            "405 KB attempt-artifacts/<id>/validation.json by hand; "
            "failure_class lives inside each check's failure_receipt and is "
            "absent on a passing check. Runs "
            "src/aiworkhub/recipes/attempt_validation.py as a package module; "
            "read-only. Catalogue: src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.SCAN,
        parameters=(
            tr.ParamSpec(name="request_id", type=tr.ParamType.STR, required=True),
            _limit("tail_chars", default=2000, maximum=20000),
        ),
        outputs=(_STDOUT_JSON,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(max_runtime_seconds=60),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.recipes.attempt_validation"),
            tr.lit("--request-id"),
            tr.slot("request_id"),
            tr.lit("--tail-chars"),
            tr.slot("tail_chars"),
        ),
    ),
    tr.Recipe(
        id="aiworkhub.operator.worktree_diff",
        version="2.0.0",
        purpose=(
            "Bounded unified diff of a retained candidate worktree against the "
            "canonical tree, from the launcher's own changed_paths. Replaces "
            "reading candidate files by hand (388 of 4,962 measured manager "
            "Bash calls read repository files) and never edits the worktree, "
            "whose hashes are the review evidence. Runs "
            "src/aiworkhub/recipes/worktree_diff.py as a package module; "
            "read-only. Catalogue: src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.SCAN,
        parameters=(
            tr.ParamSpec(name="request_id", type=tr.ParamType.STR, required=True),
            _optional_filter("path"),
            _limit("max_bytes", default=60000, maximum=400000),
        ),
        outputs=(_STDOUT_JSON,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(max_runtime_seconds=120),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.recipes.worktree_diff"),
            tr.lit("--request-id"),
            tr.slot("request_id"),
            tr.lit("--path"),
            tr.slot("path"),
            tr.lit("--max-bytes"),
            tr.slot("max_bytes"),
        ),
    ),
    tr.Recipe(
        id="aiworkhub.operator.posix_replay",
        version="1.0.0",
        purpose=(
            "Replay the test suite on Linux against one COMMITTED ref before a "
            "release tag: git archive of the resolved commit is extracted into "
            "a temporary directory outside the repository (inside WSL on a "
            "Windows host) and pytest runs there with PYTHONPATH=src, because "
            "Windows skips the POSIX-only tests and CI runs with -x. Reports "
            "state, counts, failing node ids and a bounded tail; "
            "state=unavailable when a Windows host has no working wsl. Runs "
            "src/aiworkhub/recipes/posix_replay.py as a package module; it "
            "never touches the working tree, but declares CAPABILITY_WRITE "
            "because it executes repository test code. Parameter 'tests' is "
            "space-separated repo-relative test paths ('all' = whole tests/ "
            "suite); 'wsl_user' 'all' = the default WSL user. Catalogue: "
            "src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.TEST,
        parameters=(
            tr.ParamSpec(name="ref", type=tr.ParamType.STR, default="HEAD"),
            tr.ParamSpec(name="tests", type=tr.ParamType.STR, default="all"),
            tr.ParamSpec(name="interpreter", type=tr.ParamType.STR, default="python3"),
            tr.ParamSpec(name="wsl_user", type=tr.ParamType.STR, default="all"),
        ),
        outputs=(_STDOUT_JSON,),
        capabilities=(tr.CAPABILITY_WRITE,),
        risk_class=tr.RiskClass.MEDIUM,
        resource_bounds=tr.ResourceBounds(max_runtime_seconds=1800),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.recipes.posix_replay"),
            tr.lit("--ref"),
            tr.slot("ref"),
            tr.lit("--tests"),
            tr.slot("tests"),
            tr.lit("--interpreter"),
            tr.slot("interpreter"),
            tr.lit("--wsl-user"),
            tr.slot("wsl_user"),
        ),
    ),
    tr.Recipe(
        id="aiworkhub.operator.process_liveness",
        version="2.0.0",
        purpose=(
            "Measured pid liveness for launched requests plus the reconciler "
            "heartbeat age from .aiworkhub/runtime/task_reconciler_status.json. "
            "Replaces the hand-typed check that a 'processing' card has a "
            "running process; a claimed state is not a measurement. Runs "
            "src/aiworkhub/recipes/process_liveness.py as a package module; "
            "read-only. Catalogue: src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.SCAN,
        parameters=(
            _optional_filter("request_id"),
            _limit("scan", default=200, maximum=2000),
        ),
        outputs=(_STDOUT_JSON,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(max_runtime_seconds=120),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.recipes.process_liveness"),
            tr.lit("--request-id"),
            tr.slot("request_id"),
            tr.lit("--scan"),
            tr.slot("scan"),
        ),
    ),
    # ---- Read-only pre-checks over the task queue ----------------------
    #
    # Added after the module-path migration above, so they begin at 1.0.0: no
    # ``scripts/recipes/<name>.py`` vector ever existed for them. Each answers
    # from the queue (the accept bundle also from the attempt artifacts)
    # through ``mode=ro&immutable=1`` and declares no capability.
    tr.Recipe(
        id="aiworkhub.operator.preflight_card_winnability",
        version="1.0.0",
        purpose=(
            "Whether one pending card can be won before a worker is spent on "
            "it: required_outputs outside allowed_writes, validation inputs "
            "that are neither on disk nor writable, a behavioural work_kind "
            "without its validation roles, and allowed_writes overlap with "
            "every processing or review card. Reports winnable plus the "
            "concrete blockers. Runs "
            "src/aiworkhub/recipes/preflight_card_winnability.py as a package "
            "module; read-only. Catalogue: src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.SCAN,
        parameters=(tr.ParamSpec(name="task_id", type=tr.ParamType.STR, required=True),),
        outputs=(_STDOUT_JSON,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(max_runtime_seconds=120),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.recipes.preflight_card_winnability"),
            tr.lit("--task-id"),
            tr.slot("task_id"),
        ),
    ),
    tr.Recipe(
        id="aiworkhub.operator.accept_readiness_bundle",
        version="1.0.0",
        purpose=(
            "Whether one review card has the evidence an accept needs: its "
            "latest attempt's validation receipts (command and exit code), the "
            "quality_review lens reviewers bound to that attempt with their "
            "status, and the changed paths against allowed_writes. Reports "
            "ready plus every blocker; absent evidence is never a pass. Runs "
            "src/aiworkhub/recipes/accept_readiness_bundle.py as a package "
            "module; read-only. Catalogue: src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.SCAN,
        parameters=(tr.ParamSpec(name="task_id", type=tr.ParamType.STR, required=True),),
        outputs=(_STDOUT_JSON,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(max_runtime_seconds=120),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.recipes.accept_readiness_bundle"),
            tr.lit("--task-id"),
            tr.slot("task_id"),
        ),
    ),
    tr.Recipe(
        id="aiworkhub.operator.blocked_queue_triage",
        version="1.0.0",
        purpose=(
            "Every blocked card with its last failure or blocked reason "
            "classified as route_unavailable, validation_failed, "
            "scope_violation, quota, sandbox or unknown, and one recommended "
            "next action per class. Replaces reading blocked reasons off the "
            "queue by hand. Runs src/aiworkhub/recipes/blocked_queue_triage.py "
            "as a package module; read-only. "
            "Catalogue: src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.SCAN,
        parameters=(
            _limit(default=50, maximum=200),
            _optional_filter("topic"),
        ),
        outputs=(_STDOUT_JSON,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(max_runtime_seconds=120),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.recipes.blocked_queue_triage"),
            tr.lit("--limit"),
            tr.slot("limit"),
            tr.lit("--topic"),
            tr.slot("topic"),
        ),
    ),
    tr.Recipe(
        id="aiworkhub.operator.request_forensics",
        version="1.0.0",
        purpose=(
            "What happened to one launched request, or the recurring rows across "
            "requests. With --request-id: the supervisor state, phase and last "
            "heartbeat, the failure classes and validation checks, the changed "
            "paths and the worker stderr tail, each section read through its "
            "owner recipe. Repository-wide with --state, --failure-class, --since "
            "and --limit: bounded rows. Unknown ids and unanswerable questions "
            "exit 2. Runs src/aiworkhub/recipes/request_forensics.py as a package "
            "module; read-only. Catalogue: src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.SCAN,
        parameters=(
            _optional_filter("request_id"),
            _optional_filter("state"),
            _optional_filter("failure_class"),
            _optional_filter("since"),
            _limit(default=20, maximum=200),
        ),
        outputs=(_STDOUT_JSON,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(max_runtime_seconds=120),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.recipes.request_forensics"),
            tr.lit("--request-id"),
            tr.slot("request_id"),
            tr.lit("--state"),
            tr.slot("state"),
            tr.lit("--failure-class"),
            tr.slot("failure_class"),
            tr.lit("--since"),
            tr.slot("since"),
            tr.lit("--limit"),
            tr.slot("limit"),
        ),
    ),
    tr.Recipe(
        id="aiworkhub.operator.repo_test_subset",
        version="2.0.0",
        purpose=(
            "Run the canonical .venv interpreter's pytest on exactly the given "
            "paths with -q --tb=short. Replaces the hand-typed pytest command "
            "(139 of 4,962 measured manager Bash calls ran tests), whose "
            "recurring failure is the interpreter: 'python' is not on PATH here "
            "and 'python3' runs outside the repository .venv. Runs "
            "src/aiworkhub/recipes/repo_test_subset.py as a package module; "
            "declares CAPABILITY_WRITE because it executes repository code. "
            "Catalogue: src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.TEST,
        parameters=(_path_list("paths"),),
        outputs=(_STDOUT_JSON,),
        capabilities=(tr.CAPABILITY_WRITE,),
        risk_class=tr.RiskClass.MEDIUM,
        resource_bounds=tr.ResourceBounds(max_runtime_seconds=900),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.recipes.repo_test_subset"),
            tr.lit("--paths"),
            tr.slot("paths"),
        ),
    ),
    # ---- Reviewer evaluation, phase 2 (NF-2026-02715) ---------------------
    #
    # The one operator recipe whose module lives beside its owner rather than
    # under aiworkhub.recipes: the replay IS the package module
    # aiworkhub.reviewer_eval_replay, and a thin recipes/ wrapper would be a
    # second definition of its CLI. It launches reviewers through the injected
    # runner, so it declares CAPABILITY_WRITE and no elapsed-time bound (model
    # work is never killed on wall time; --max-cost bounds the spend instead).
    tr.Recipe(
        id="aiworkhub.operator.reviewer_eval_replay",
        version="1.0.0",
        purpose=(
            "Rerun reviewer lenses on the historic bug cases and healthy "
            "controls phase-1 reviewer_eval scored, to test ONE changed lens "
            "instruction or development-rule text. mode=plan shows the "
            "case-id-hash sample, held-out split and the lowest cost estimate "
            "from the task cost ledger without launching anything; "
            "mode=baseline/tune start a run (refused before any launch when "
            "--max-cost is below the lowest estimate, or when a tuning run "
            "changes more than one text); resume=yes continues a partial run "
            "with its unfinished cases only; mode=compare gives keep / not_yet "
            "/ take_back against a baseline and its unchanged replicate (the "
            "chance margin). Parameter 'none' = unset, lenses 'all' = every "
            "lens, sample 0 = every case, workers 0 = from cpu count. Runs "
            "src/aiworkhub/reviewer_eval_replay.py as a package module; run "
            "state and caches stay under the git-ignored runtime root. "
            "Catalogue: src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.SCAN,
        parameters=(
            tr.ParamSpec(
                name="mode",
                type=tr.ParamType.ENUM,
                values=("plan", "baseline", "tune", "compare"),
                default="plan",
            ),
            tr.ParamSpec(name="run_id", type=tr.ParamType.STR, default="none"),
            tr.ParamSpec(name="against", type=tr.ParamType.STR, default="none"),
            tr.ParamSpec(name="replicate_run", type=tr.ParamType.STR, default="none"),
            tr.ParamSpec(
                name="replicate", type=tr.ParamType.INT, default=0, minimum=0, maximum=1000
            ),
            tr.ParamSpec(
                name="sample", type=tr.ParamType.INT, default=0, minimum=0, maximum=100000
            ),
            tr.ParamSpec(name="max_cost", type=tr.ParamType.STR, default="none"),
            tr.ParamSpec(name="lenses", type=tr.ParamType.STR, default="all"),
            tr.ParamSpec(name="texts", type=tr.ParamType.STR, default="none"),
            tr.ParamSpec(name="runner", type=tr.ParamType.STR, default="none"),
            tr.ParamSpec(name="judge", type=tr.ParamType.STR, default="none"),
            tr.ParamSpec(
                name="resume", type=tr.ParamType.ENUM, values=("no", "yes"), default="no"
            ),
            tr.ParamSpec(
                name="workers", type=tr.ParamType.INT, default=0, minimum=0, maximum=1024
            ),
        ),
        outputs=(_STDOUT_JSON,),
        capabilities=(tr.CAPABILITY_WRITE,),
        risk_class=tr.RiskClass.MEDIUM,
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.reviewer_eval_replay"),
            tr.lit("--mode"),
            tr.slot("mode"),
            tr.lit("--run-id"),
            tr.slot("run_id"),
            tr.lit("--against"),
            tr.slot("against"),
            tr.lit("--replicate-run"),
            tr.slot("replicate_run"),
            tr.lit("--replicate"),
            tr.slot("replicate"),
            tr.lit("--sample"),
            tr.slot("sample"),
            tr.lit("--max-cost"),
            tr.slot("max_cost"),
            tr.lit("--lenses"),
            tr.slot("lenses"),
            tr.lit("--texts"),
            tr.slot("texts"),
            tr.lit("--runner"),
            tr.slot("runner"),
            tr.lit("--judge"),
            tr.slot("judge"),
            tr.lit("--resume"),
            tr.slot("resume"),
            tr.lit("--workers"),
            tr.slot("workers"),
        ),
    ),
    # ---- Test-impact map refresh (NF-2026-02742) ----------------------------
    #
    # Like the reviewer-eval entry, the module is its owner, aiworkhub.test_impact_refresh.
    # The recipe process never runs the suite: action=start enqueues the current
    # (global invalidators, HEAD) key and exits; ``run`` above then starts the hub's own
    # drain thread, which runs the whole suite only while no heavy slot is held or awaited.
    tr.Recipe(
        id=TEST_IMPACT_REFRESH_RECIPE_ID,
        version="1.0.0",
        purpose=(
            "Rebuild the test-impact map (.aiworkhub/runtime/test_impact/map.json) "
            "with one whole-suite recorded run, the release cut's 'pytest -p "
            "aiworkhub.test_impact_recorder' command, so a manager never types it. "
            "action=start enqueues it (one per global-invalidator digest and HEAD) "
            "and returns the status at once; the hub runs it below every heavy-slot "
            "holder, with workers from the core count less headroom, and a partial "
            "or failed run leaves the map untouched. action=status reads the "
            "pending keys and the last receipt. Runs "
            "src/aiworkhub/test_impact_refresh.py as a package module; declares "
            "CAPABILITY_WRITE because it queues a run of repository code. "
            "Catalogue: src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.TEST,
        parameters=(
            tr.ParamSpec(
                name="action",
                type=tr.ParamType.ENUM,
                values=("start", "status"),
                default="status",
            ),
        ),
        outputs=(_STDOUT_JSON,),
        capabilities=(tr.CAPABILITY_WRITE,),
        risk_class=tr.RiskClass.MEDIUM,
        resource_bounds=tr.ResourceBounds(max_runtime_seconds=120),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.test_impact_refresh"),
            tr.lit("--action"),
            tr.slot("action"),
        ),
    ),
    # ---- CI of the pushed commit (NF-2026-03111) ------------------------------
    #
    # Read-only: it only runs ``gh run list`` (through ci_status) and ``gh run
    # view`` reads. No recipe declares CAPABILITY_NETWORK -- a declared network
    # capability makes a recipe unrunnable unless the caller grants it -- so
    # this declares none, like every other read in the catalogue.
    tr.Recipe(
        id=CI_FAILURES_RECIPE_ID,
        version="1.0.0",
        purpose=(
            "Is the CI of the PUSHED commit red, which workflow/job/step failed, "
            "what does the failing log excerpt say, and which NeedFix would "
            "record it. ref 'none' = @{upstream}, the commit the remote has (the "
            "local base commit has no runs while canonical is ahead of its "
            "upstream); any other git ref or sha is read as given. Exit 0 for "
            "green, red, pending and no_runs; exit 2 with a reason when the "
            "commit or gh is unavailable. needfix_drafts are argument objects "
            "for aiworkhub_needfix_add; nothing is written. Runs "
            "src/aiworkhub/recipes/ci_failures.py as a package module. "
            "Catalogue: src/aiworkhub/manager_recipe_tools.py."
        ),
        task_kind=tr.TaskKind.SCAN,
        parameters=(
            tr.ParamSpec(name="ref", type=tr.ParamType.STR, default="none"),
            tr.ParamSpec(
                name="max_lines",
                type=tr.ParamType.INT,
                default=60,
                minimum=5,
                maximum=200,
            ),
        ),
        outputs=(_STDOUT_JSON,),
        risk_class=tr.RiskClass.NONE,
        resource_bounds=tr.ResourceBounds(max_runtime_seconds=300),
        cache_policy=tr.CachePolicy.NEVER,
        argv=(
            tr.lit("python"),
            tr.lit("-m"),
            tr.lit("aiworkhub.recipes.ci_failures"),
            tr.lit("--ref"),
            tr.slot("ref"),
            tr.lit("--max-lines"),
            tr.slot("max_lines"),
        ),
    ),
)

# The operator recipes whose module is a package module outside
# OPERATOR_MODULE_PREFIX, mapped to that module (see the reviewer-eval entry).
OPERATOR_PACKAGE_MODULES: tuple[tuple[str, str], ...] = (
    ("aiworkhub.operator.reviewer_eval_replay", "aiworkhub.reviewer_eval_replay"),
    (TEST_IMPACT_REFRESH_RECIPE_ID, "aiworkhub.test_impact_refresh"),
)

# The module path prefix every packaged operator recipe runs through. A recipe
# is "operator" exactly when its argv is ``python -m <this>.<name>``; nothing
# else in the catalogue uses ``-m``.
OPERATOR_MODULE_PREFIX = "aiworkhub.recipes."

# Every recipe whose argv names a packaged operator module, mapped to that
# module's dotted name. A test walks this to prove each module both exists and
# IMPORTS: a manifest naming a module nobody wrote would register, validate,
# render a perfectly shaped argv and then fail only at run time -- which is
# precisely what the ``scripts/recipes/<name>.py`` argv this replaced did in
# every repository except AIWorkHub's own.
OPERATOR_SCRIPT_PATHS: tuple[tuple[str, str], ...] = tuple(
    (recipe.id, token.text)
    for recipe in CANONICAL_RECIPES
    for token in recipe.argv[2:3]
    if isinstance(token, tr.ArgvLiteral)
    and token.text.startswith(OPERATOR_MODULE_PREFIX)
)

# ---------------------------------------------------------------------------
# Who consumes a recipe (NF-2026-01153).
#
# The catalogue mixes two audiences. ``aiworkhub.operator.*`` recipes are the
# manager's own tools; ``finalization`` / ``validation`` / ``workspace`` recipes
# DESCRIBE invocations the hub performs internally and no manager ever runs
# through ``aiworkhub_manager_recipe_run``. Reporting both as one "unused"
# population made 15 hub-internal manifests read as dead code. ``consumer``
# names the audience so ``unused_manager_count`` is the actionable number.
# ---------------------------------------------------------------------------
OPERATOR_RECIPE_ID_PREFIX = "aiworkhub.operator."
HUB_INTERNAL_RECIPE_ID_PREFIXES: tuple[str, ...] = (
    "aiworkhub.finalization.",
    "aiworkhub.validation.",
    "aiworkhub.workspace.",
)
RECIPE_CONSUMER_MANAGER = "manager"
RECIPE_CONSUMER_HUB_INTERNAL = "hub_internal"
RECIPE_CONSUMER_PROJECT = "project"


def recipe_consumer(recipe_id: str) -> str:
    """The audience of one recipe id: manager, hub_internal or project."""
    text = str(recipe_id or "")
    if text.startswith(OPERATOR_RECIPE_ID_PREFIX):
        return RECIPE_CONSUMER_MANAGER
    if text.startswith(HUB_INTERNAL_RECIPE_ID_PREFIXES):
        return RECIPE_CONSUMER_HUB_INTERNAL
    return RECIPE_CONSUMER_PROJECT


# ---------------------------------------------------------------------------
# Recipe gate (NF-2026-02903).
#
# The hub's own validation ran every pytest / ruff / node --test row directly,
# so the hub-internal recipes describing those invocations read as never run.
# ``record_hub_validation_receipt`` binds one ``HUB_VALIDATION_ACTOR`` receipt
# per such row; ``hand_command_matches`` reads back the count-only rows the
# tool guard hook appends when a manager types a job a recipe covers.
# ---------------------------------------------------------------------------
# Options whose next token is a value, not a path operand.
_VALIDATION_VALUE_OPTIONS = frozenset({
    "-k", "-m", "-p", "-o", "-c", "-W", "-n", "--deselect", "--ignore",
    "--ignore-glob", "--rootdir", "--basetemp", "--maxfail", "--select",
    "--config", "--test-name-pattern", "--test-reporter",
    # pytest and its xdist / timeout / cov plugins
    "--tb", "--durations", "--durations-min", "--junitxml", "--junit-xml",
    "--timeout", "--confcutdir", "--import-mode", "--log-level",
    "--log-cli-level", "-r", "--dist", "--numprocesses", "--cov",
    "--cov-report", "--cov-config",
    # ruff
    "--output-format", "--exclude", "--extend-exclude", "--extend-select",
    "--target-version", "--line-length",
    # node
    "--test-concurrency", "--test-timeout", "--import", "--require",
})
# Interpreter flags whose value may be the next token.
_INTERPRETER_VALUE_FLAGS = frozenset({"-W", "-X"})
# Largest prefix of each hand-command log file one usage read decodes; the hook
# rotates at 4 MiB, so this only bounds a file something else grew.
HAND_COMMAND_MATCHES_MAX_BYTES = 8 * 1024 * 1024


def _path_operands(
    tokens: Sequence[str], value_options: frozenset[str] = _VALIDATION_VALUE_OPTIONS
) -> tuple[str, ...]:
    """The distinct path operands; a node id ``path::test`` counts as its path.

    ``value_options`` names the options whose next token is a value for this
    tool; ruff and node drop the short flags that are valueless for them.
    """
    operands: list[str] = []
    takes_value = False
    for token in tokens:
        if takes_value:
            takes_value = False
            continue
        if token in value_options:
            takes_value = True
            continue
        if not token.startswith("-"):
            operands.append(token.split("::", 1)[0])
    return tuple(dict.fromkeys(operands))


def hub_validation_recipe(argv: Sequence[object]) -> tuple[str, str, tuple[str, ...]] | None:
    """``(recipe_id, parameter, path operands)`` of the hub-internal recipe an argv runs.

    Recognises pytest, ``ruff check`` and ``node --test``, directly or as
    ``<python> [-flags] -m <module>``. Anything else runs no hub-internal recipe.
    """
    tokens = [str(token) for token in argv]
    if not tokens:
        return None
    head = Path(tokens[0].replace("\\", "/")).name.lower().removesuffix(".exe")
    if head.startswith("python") or head == "py":
        index = 1
        while index < len(tokens) and tokens[index].startswith("-") and tokens[index] != "-m":
            index += 2 if tokens[index] in _INTERPRETER_VALUE_FLAGS else 1
        if index + 1 >= len(tokens) or tokens[index] != "-m":
            return None
        tokens = tokens[index + 1:]
        head = tokens[0]
    if head in ("pytest", "py.test"):
        return "aiworkhub.validation.pytest", "test_paths", _path_operands(tokens[1:])
    if head == "ruff" and tokens[1:2] == ["check"]:
        # ruff's -n is the valueless --no-cache.
        return (
            "aiworkhub.validation.ruff_check",
            "check_paths",
            _path_operands(tokens[2:], _VALIDATION_VALUE_OPTIONS - {"-n"}),
        )
    if head == "node" and "--test" in tokens[1:]:
        # node's -c is the valueless --check.
        return (
            "aiworkhub.validation.node_test",
            "test_paths",
            _path_operands(tokens[1:], _VALIDATION_VALUE_OPTIONS - {"-c"}),
        )
    return None


def _validation_row_exit(row: Mapping[str, Any]) -> tr.ExitPlaceholder | None:
    if row.get("timed_out") is True:
        return tr.ExitPlaceholder(status=tr.EXIT_STATUS_TIMEOUT)
    if row.get("launch_error"):
        return tr.ExitPlaceholder(status=tr.EXIT_STATUS_SPAWN_FAILED)
    code = row.get("returncode")
    if isinstance(code, int) and not isinstance(code, bool):
        return tr.ExitPlaceholder(status=tr.EXIT_STATUS_COMPLETED, exit_code=code)
    return None


def record_hub_validation_receipt(
    repo_root: str | Path, row: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Persist one ``HUB_VALIDATION_ACTOR`` receipt for one validation row; never raises.

    ``None`` when the row's declared argv runs no hub-internal recipe (lane rows,
    rows skipped after a timeout, any other validator). Otherwise the returned
    mapping is the row's ``recipe_receipt``: ``stored``, ``skipped`` with a named
    reason (no recipe store in this repository, no exit evidence), or ``error``.
    It is evidence only and never decides the row's verdict.
    """
    argv = row.get("declared_argv")
    if not isinstance(argv, (list, tuple)) or row.get("skipped_after_timeout"):
        return None
    matched = hub_validation_recipe(argv)
    if matched is None:
        return None
    recipe_id, parameter, operands = matched
    result: dict[str, Any] = {"recipe_id": recipe_id, "actor": store.HUB_VALIDATION_ACTOR.key}
    try:
        root = Path(repo_root)
        if not root.joinpath(*store.TOOL_RECIPES_DB_REL).is_file():
            return {**result, "status": "skipped", "reason": "recipe_store_absent"}
        exit_state = _validation_row_exit(row)
        if exit_state is None:
            return {**result, "status": "skipped", "reason": "no_exit_evidence"}
        recipe = next(entry for entry in reversed(CANONICAL_RECIPES) if entry.id == recipe_id)
        try:
            validated = tr.validate_invocation(
                recipe, {parameter: list(operands)}, capabilities=recipe.capabilities
            )
        except tr.RecipeError:
            # The row is fine; the recipe just cannot describe its operands.
            reason = "operand_not_a_path" if operands else "no_path_operand"
            return {**result, "status": "skipped", "reason": reason}
        duration = row.get("duration_seconds")
        timing = tr.TimingPlaceholder(
            finished_at=datetime.now(timezone.utc).isoformat(),
            duration_seconds=(
                float(duration)
                if isinstance(duration, (int, float)) and not isinstance(duration, bool)
                else None
            ),
        )
        receipt = tr.build_receipt(
            validated,
            repository=str(root),
            timing=timing,
            exit_state=exit_state,
            actor=store.HUB_VALIDATION_ACTOR,
        )
        persisted = store.put_receipt(root, receipt)
    except Exception as exc:  # noqa: BLE001 - a receipt failure never changes a verdict
        return {**result, "status": "error", "error": f"{type(exc).__name__}: {exc}"[:240]}
    return {
        **result,
        "status": "stored",
        "version": persisted["version"],
        "receipt_digest": persisted["receipt_digest"],
        "stored": bool(persisted["stored"]),
    }


def annotate_hub_validation_receipts(
    repo_root: str | Path, rows: Sequence[dict[str, Any]]
) -> None:
    """Set ``recipe_receipt`` on every validation row that runs a hub-internal recipe."""
    for row in rows:
        if not isinstance(row, dict):
            continue
        receipt = record_hub_validation_receipt(repo_root, row)
        if receipt is not None:
            row["recipe_receipt"] = receipt


def hand_command_matches(root: str | Path, *, since: str | None = None) -> dict[str, Any]:
    """Count the recipe gate's ``{ts, class, recipe_id}`` rows per recipe id.

    The hook rotates the log to ``.1``, so that file is read first and then the
    live one; ``rotated`` says a ``.1`` exists (older rotations are gone).
    Absent log: ``absent`` with zero counts (no hand command matched yet).
    Either file unreadable: ``unreadable`` with ``None`` counts and the error --
    never 0. At most ``HAND_COMMAND_MATCHES_MAX_BYTES`` of each file is read;
    ``truncated`` says when that cut either one.
    """
    live = Path(root).joinpath(*RECIPE_GATE_HAND_COMMANDS_PARTS)
    older = live.with_name(live.name + ".1")
    report: dict[str, Any] = {
        "source": "/".join(RECIPE_GATE_HAND_COMMANDS_PARTS),
        "status": "absent",
        "total": 0,
        "by_recipe": {},
        "malformed_lines": 0,
        "truncated": False,
        "rotated": older.is_file(),
    }
    paths = [path for path in (older, live) if path.is_file()]
    if not paths:
        return report
    counts: dict[str, int] = {}
    malformed = 0
    truncated = False
    for path in paths:
        try:
            with path.open("rb") as handle:
                data = handle.read(HAND_COMMAND_MATCHES_MAX_BYTES + 1)
        except OSError as exc:
            return {
                **report,
                "status": "unreadable",
                "total": None,
                "by_recipe": None,
                "error": f"{type(exc).__name__}: {exc}"[:240],
            }
        if len(data) > HAND_COMMAND_MATCHES_MAX_BYTES:
            truncated = True
            data = data[: data.rfind(b"\n", 0, HAND_COMMAND_MATCHES_MAX_BYTES) + 1]
        for raw in data.splitlines():
            try:
                item = json.loads(raw)
            except ValueError:
                malformed += 1
                continue
            recipe_id = item.get("recipe_id") if isinstance(item, dict) else None
            if not isinstance(recipe_id, str) or not recipe_id:
                malformed += 1
                continue
            if since and str(item.get("ts") or "") < since:
                continue
            counts[recipe_id] = counts.get(recipe_id, 0) + 1
    return {
        **report,
        "status": "measured",
        "total": sum(counts.values()),
        "by_recipe": dict(sorted(counts.items())),
        "malformed_lines": malformed,
        "truncated": truncated,
    }


# ``OPERATOR_RECIPE_IDS`` / ``HAND_COMMAND_RECIPES`` are re-exported from the
# leaf module ``manager_operator_recipes`` (imported above): ``core`` reads them
# at import time and this module imports ``core``. Drift against the catalogue
# is asserted by tests/test_manager_recipe_contract_nf01153.py.


# ---------------------------------------------------------------------------
# Per-project seeding.
#
# ``seed_canonical`` used to install this whole catalogue into whatever
# repository it was pointed at. That is right for the 18 entries whose
# invocation is true of any git repository AIWorkHub manages, and wrong for the
# four that are not:
#
#   * ``validation.pytest`` / ``validation.ruff_check`` describe commands whose
#     TOOLCHAIN the target project may not have. Seeding them into a project
#     without pytest registers a manifest that can only fail.
#   * ``validation.node_test`` describes a Node command. A Python-only project
#     that never emits it gets a permanently unused recipe -- and an unused
#     recipe is exactly what the usage surface above exists to expose, so
#     manufacturing one at seed time would be poisoning the measurement.
#   * ``validation.package_gate_pytest`` names THIS repository's own package
#     gate tests (``task_templates.PACKAGE_GATE_TESTS``, the targets
#     ``task_templates._package_gate_commands`` emits) as argv literals. In
#     any other project those paths do not exist.
#
# The question "does this project have that" is already answered by
# ``toolchain_authority``, which resolves a card's declared validation commands
# against the target repository, reports which validator MODULES the resolved
# interpreter actually supplies, and reports repository-relative inputs that are
# absent. It is asked here rather than re-implemented: a second detector would
# be a second opinion, and the launcher's opinion is the one that decides
# whether a validation command can run at all.
#
# The project's toolchain registry (``aiworkhub.toolchain.json``, the same file
# ``toolchain_authority`` reads) is treated as the project's DECLARATION. A tool
# that merely happens to be on the host PATH is not enough: node is installed on
# this developer machine, so a Python-only project probed here resolves ``node``
# and would still be wrong to receive ``validation.node_test``. Declared AND
# resolvable, or the recipe is not seeded.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecipeRequirement:
    """What one catalogue entry needs from a project before it may be seeded.

    ``probe_command`` is the validation command handed to
    ``toolchain_authority`` -- the head of the exact argv the recipe renders,
    without the caller-supplied paths, so the probe measures the toolchain and
    never a parameter nobody has supplied yet.

    ``markers`` is the language condition: file-name patterns (``fnmatch``,
    matched against a file's own name anywhere in the tracked tree) of which at
    least one must exist, else the recipe is withheld as
    ``language_absent:<language>`` before any host fact is consulted.
    ``and_markers`` is a second any-of group that must ALSO match. Empty
    ``markers`` means the recipe is not language-gated.
    """

    recipe_id: str
    probe_command: str
    modules: tuple[str, ...] = ()
    executables: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    language: str = ""
    markers: tuple[str, ...] = ()
    and_markers: tuple[str, ...] = ()


# The files the package gate's pytest targets live in: a node id
# ``path::test`` needs only its file to exist.
_PACKAGE_GATE_PATHS: tuple[str, ...] = tuple(
    dict.fromkeys(
        target.split("::", 1)[0] for target in task_templates.PACKAGE_GATE_TESTS
    )
)

# Explicit project markers only: a bare ``*.py`` would count a C++ project's own
# ``tools/`` library as Python and seed pytest, ruff and the package gate.
_PYTHON_MARKERS: tuple[str, ...] = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements*.txt",
)
_NODE_MARKERS: tuple[str, ...] = ("package.json",)
_CMAKE_MARKERS: tuple[str, ...] = ("CMakeLists.txt",)
_CMAKE_PRESET_MARKERS: tuple[str, ...] = ("CMakePresets.json", "CMakeUserPresets.json")

CONDITIONAL_REQUIREMENTS: tuple[RecipeRequirement, ...] = (
    RecipeRequirement(
        recipe_id="aiworkhub.validation.pytest",
        probe_command="python -m pytest -q",
        modules=("pytest",),
        language="python",
        markers=_PYTHON_MARKERS,
    ),
    RecipeRequirement(
        recipe_id="aiworkhub.validation.ruff_check",
        probe_command="python -m ruff check",
        modules=("ruff",),
        language="python",
        markers=_PYTHON_MARKERS,
    ),
    RecipeRequirement(
        recipe_id="aiworkhub.validation.node_test",
        probe_command="node --test",
        executables=("node",),
        language="node",
        markers=_NODE_MARKERS,
    ),
    # CMake presets drive ctest: without both files ``ctest --preset`` has no
    # preset to resolve and could only fail.
    RecipeRequirement(
        recipe_id="aiworkhub.validation.ctest",
        probe_command="ctest --preset",
        executables=("ctest",),
        language="cmake",
        markers=_CMAKE_MARKERS,
        and_markers=_CMAKE_PRESET_MARKERS,
    ),
    # The one entry whose argv names files rather than a toolchain. Its
    # literals are this repository's own gates; a project that does not have
    # them would register a manifest guaranteed to fail on its first run.
    RecipeRequirement(
        recipe_id="aiworkhub.validation.package_gate_pytest",
        probe_command=" ".join(
            ["python", "-m", "pytest", "-q", *task_templates.PACKAGE_GATE_TESTS]
        ),
        modules=("pytest",),
        paths=_PACKAGE_GATE_PATHS,
        language="python",
        markers=_PYTHON_MARKERS,
    ),
)

CONDITIONAL_RECIPE_IDS: frozenset[str] = frozenset(
    requirement.recipe_id for requirement in CONDITIONAL_REQUIREMENTS
)

# Valid in any git repository AIWorkHub manages: the git workspace,
# finalization and diff probes, plus the operator modules, which travel with the
# installed package and read per-project ``.aiworkhub/`` data.
UNIVERSAL_RECIPES: tuple[tr.Recipe, ...] = tuple(
    recipe for recipe in CANONICAL_RECIPES if recipe.id not in CONDITIONAL_RECIPE_IDS
)
CONDITIONAL_RECIPES: tuple[tr.Recipe, ...] = tuple(
    recipe for recipe in CANONICAL_RECIPES if recipe.id in CONDITIONAL_RECIPE_IDS
)

_MISSING_PATH_MARKER = ":path="


def _project_evidence(root: Path) -> dict[str, Any]:
    """Measure the target project's toolchain once, through the authority.

    One evaluation for every conditional probe command together, because
    ``ToolchainAuthority.evaluate`` caches per (registry, command-set) identity
    and four separate evaluations would be four cache misses measuring the same
    host.

    Never raises: a project whose toolchain cannot be evaluated at all is
    reported with ``available`` false and every conditional recipe is then
    withheld, which is the fail-closed direction -- an unseeded recipe is a
    missing affordance, a wrongly seeded one is a manifest that lies.
    """
    from . import toolchain_authority

    evidence: dict[str, Any] = {
        "available": False,
        "declared": (),
        "declares_toolchain": False,
        "modules": frozenset(),
        "resolved": frozenset(),
        "missing_modules": frozenset(),
        "missing_executables": frozenset(),
        "absent_paths": frozenset(),
        "error": "",
    }
    try:
        registry = toolchain_authority._load_project_registry(root)
        snapshot = toolchain_authority.ToolchainAuthority(root).evaluate(
            {"validation": [r.probe_command for r in CONDITIONAL_REQUIREMENTS]}
        )
    except Exception as exc:  # noqa: BLE001 - an unmeasurable host withholds, never guesses
        evidence["error"] = f"{type(exc).__name__}: {exc}"[:240]
        return evidence
    missing_modules: set[str] = set()
    missing_executables: set[str] = set()
    absent_paths: set[str] = set()
    for entry in snapshot.missing:
        value = str(entry.value)
        if entry.kind == "module":
            missing_modules.add(value.rsplit(":", 1)[-1])
        elif entry.kind in ("executable", "version"):
            missing_executables.add(value.split(">=", 1)[0].rsplit(":", 1)[-1])
        elif entry.kind == "repository_input" and _MISSING_PATH_MARKER in value:
            absent_paths.add(value.split(_MISSING_PATH_MARKER, 1)[1])
    evidence.update(
        available=True,
        declared=tuple(sorted(item.name for item in registry.requirements)),
        declares_toolchain=bool(registry.fingerprint),
        modules=frozenset(snapshot.modules),
        resolved=frozenset(fact.requested for fact in snapshot.executables),
        missing_modules=frozenset(missing_modules),
        missing_executables=frozenset(missing_executables),
        absent_paths=frozenset(absent_paths),
    )
    return evidence


# A listing is bounded so a pathological tree can only withhold a recipe (the
# fail-closed direction), never stall seeding.
_REPOSITORY_FILE_LIMIT = 200_000
_GIT_LISTING_TIMEOUT_SECONDS = 15.0
# Why a listing is not the whole tree. Reported in place of ``language_absent``
# when no marker was found, because a marker missing from a partial listing is
# not evidence that the language is absent.
LISTING_TRUNCATED = "listing_truncated"
LISTING_UNAVAILABLE = "listing_unavailable"
# Directories whose contents are never the project's own source: dependency and
# build output. Only the non-git fallback walk needs them; ``git ls-files``
# already honours the repository's ignore rules.
_WALK_PRUNED_DIRECTORIES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".aiworkhub",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        "build",
        "dist",
        "out",
        "target",
        "vendor",
    }
)


@dataclass(frozen=True)
class _Listing:
    """A bounded file listing and, when it is partial, the reason it is."""

    files: tuple[str, ...] = ()
    problem: str = ""


def _git_listing(root: Path) -> _Listing | None:
    """Tracked plus untracked-not-ignored paths, or ``None`` when git cannot say."""
    try:
        completed = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=str(root),
            capture_output=True,
            check=False,
            timeout=_GIT_LISTING_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    names = [name for name in completed.stdout.decode("utf-8", "replace").split("\0") if name]
    if len(names) > _REPOSITORY_FILE_LIMIT:
        return _Listing(tuple(names[:_REPOSITORY_FILE_LIMIT]), LISTING_TRUNCATED)
    return _Listing(tuple(names))


def _walk_listing(root: Path) -> _Listing:
    """Bounded top-down walk of a tree that is not a git repository root."""
    found: list[str] = []
    unreadable: list[OSError] = []
    for current, directories, names in os.walk(root, onerror=unreadable.append):
        directories[:] = sorted(
            name for name in directories if name not in _WALK_PRUNED_DIRECTORIES
        )
        relative = Path(os.path.relpath(current, root)).as_posix()
        prefix = "" if relative == "." else f"{relative}/"
        for name in sorted(names):
            if len(found) >= _REPOSITORY_FILE_LIMIT:
                return _Listing(tuple(found), LISTING_TRUNCATED)
            found.append(f"{prefix}{name}")
    return _Listing(tuple(found), LISTING_UNAVAILABLE if unreadable else "")


def _repository_files(root: Path) -> _Listing:
    """Repo-relative POSIX paths of the project's files, bounded.

    ``git ls-files`` when ``root`` is a git repository root (no Source Graph, so
    seeding works without the graph); a bounded directory walk otherwise.
    Never raises: a truncated or unreadable tree carries its own ``problem`` so
    the caller can name that cause instead of claiming a language is absent.
    """
    if (root / ".git").exists():
        listed = _git_listing(root)
        if listed is not None:
            return listed
    try:
        return _walk_listing(root)
    except OSError:
        return _Listing((), LISTING_UNAVAILABLE)


def _has_marker(files: Sequence[str], patterns: tuple[str, ...]) -> bool:
    return any(
        fnmatch.fnmatchcase(path.rsplit("/", 1)[-1], pattern)
        for path in files
        for pattern in patterns
    )


def _language_absent(requirement: RecipeRequirement, files: Sequence[str]) -> bool:
    """True when the requirement names markers and the tree shows them not all met.

    Markers match a file's own name at any depth: a repository whose only
    ``package.json`` is in a subdirectory still has Node.
    """
    groups = tuple(group for group in (requirement.markers, requirement.and_markers) if group)
    return bool(groups) and not all(_has_marker(files, group) for group in groups)


def _requirement_verdict(
    root: Path,
    requirement: RecipeRequirement,
    evidence: Mapping[str, Any],
    files: Sequence[str] | None = None,
    listing_problem: str = "",
) -> tuple[bool, list[str]]:
    """Decide one conditional recipe, returning ``(seed, reasons_not_to)``.

    ``listing_problem`` is the reason the supplied ``files`` is not the whole
    tree (``listing_truncated`` / ``listing_unavailable``). Markers that ARE
    found in a partial listing still count; a marker missing from one is not
    evidence the language is absent, so the listing's own reason is reported
    instead of ``language_absent``.
    """
    if files is None:
        listing = _repository_files(root)
        files, listing_problem = listing.files, listing.problem
    # Language first, before any host-availability fact: python, pytest and node
    # resolving on the operator's machine says nothing about this repository.
    if _language_absent(requirement, files):
        return False, [listing_problem or f"language_absent:{requirement.language}"]
    if not evidence["available"]:
        return False, [f"toolchain_unmeasurable:{evidence['error'] or 'unknown'}"]
    reasons: list[str] = []
    for module in requirement.modules:
        if module in evidence["missing_modules"]:
            reasons.append(f"module_absent:{module}")
        elif module not in evidence["modules"]:
            reasons.append(f"module_unresolved:{module}")
    for program in requirement.executables:
        # Declaration first, availability second. A tool on the host PATH that
        # the project never declared is a fact about this machine, not about
        # the project, and seeding from it is how a Python-only repository ends
        # up owning a Node recipe it will never run.
        if evidence["declares_toolchain"] and program not in evidence["declared"]:
            reasons.append(f"toolchain_not_declared:{program}")
        elif program in evidence["missing_executables"]:
            reasons.append(f"executable_missing:{program}")
        elif program not in evidence["resolved"]:
            reasons.append(f"executable_unresolved:{program}")
    for relative in requirement.paths:
        if relative in evidence["absent_paths"] or not (root / relative).is_file():
            reasons.append(f"path_absent:{relative}")
    return not reasons, reasons


def _universal_and_library(
    target: Path,
) -> tuple[list[tr.Recipe], list[dict[str, Any]], list[tr.Recipe], dict[str, str]]:
    """The unconditional part of the plan: universal entries plus the tools/ library.

    Returns ``(selected, eligible, library, library_refused)``. Measures no
    toolchain and lists no tree, so repository initialization can afford it.
    """
    selected: list[tr.Recipe] = list(UNIVERSAL_RECIPES)
    eligible: list[dict[str, Any]] = [
        {"recipe_id": recipe.id, "version": recipe.version, "reason": "universal"}
        for recipe in UNIVERSAL_RECIPES
    ]
    # The project's own tools/ library: registered per project, so a changed
    # tool file yields a new (id, version) and an unchanged one is a no-op.
    library, library_refused = project_tools.scan(target)
    for recipe in library:
        selected.append(recipe)
        eligible.append(
            {"recipe_id": recipe.id, "version": recipe.version, "reason": "project_tool"}
        )
    return selected, eligible, library, library_refused


def seeding_plan(root: str | Path) -> dict[str, Any]:
    """What ``seed_canonical`` would install into ``root``, and why not the rest.

    Pure measurement: reads the target project's toolchain and paths and writes
    nothing. Exposed separately from :func:`seed_canonical` so "what would a new
    project receive" is answerable without seeding it -- and so the decision can
    be tested for a project with and without each toolchain.
    """
    target = Path(root).resolve()
    evidence = _project_evidence(target)
    selected, eligible, library, library_refused = _universal_and_library(target)
    withheld: list[dict[str, Any]] = []
    by_id = {recipe.id: recipe for recipe in CANONICAL_RECIPES}
    # One bounded listing of the tree for every language-marker check.
    listing = _repository_files(target)
    for requirement in CONDITIONAL_REQUIREMENTS:
        recipe = by_id[requirement.recipe_id]
        seed, reasons = _requirement_verdict(
            target,
            requirement,
            evidence,
            files=listing.files,
            listing_problem=listing.problem,
        )
        entry = {"recipe_id": recipe.id, "version": recipe.version}
        if seed:
            selected.append(recipe)
            eligible.append({**entry, "reason": "toolchain_present"})
        else:
            withheld.append({**entry, "reasons": reasons})
    return {
        "repo": str(target),
        "catalogue_size": len(CANONICAL_RECIPES),
        "universal_count": len(UNIVERSAL_RECIPES),
        "conditional_count": len(CONDITIONAL_REQUIREMENTS),
        "selected": tuple(selected),
        "eligible": eligible,
        "withheld": withheld,
        "library": {
            "count": len(library),
            "refused": dict(sorted(library_refused.items())),
        },
        "toolchain": {
            "measured": bool(evidence["available"]),
            "declares_toolchain": bool(evidence["declares_toolchain"]),
            "declared": list(evidence["declared"]),
            "modules": sorted(evidence["modules"]),
            "missing_modules": sorted(evidence["missing_modules"]),
            "missing_executables": sorted(evidence["missing_executables"]),
            "error": evidence["error"],
        },
    }


def seed_plan() -> dict[str, Any]:
    """MANAGER READ: which catalogue entries this repository would receive.

    The same decision :func:`seed_canonical` makes, without making it. A
    manager onboarding a new project can see exactly what that project gets and
    the measured reason for every entry it does not, before anything is written.
    """
    root, manager = _manager_context()
    if root is None:
        return manager
    plan = seeding_plan(root)
    plan.pop("selected", None)
    return {"ok": True, **plan, "manager": manager, "surface": "manager_mcp"}


__all__ = [
    "CANONICAL_RECIPES",
    "CONDITIONAL_RECIPES",
    "CONDITIONAL_REQUIREMENTS",
    "DEFAULT_LIST_LIMIT",
    "MAX_LIST_LIMIT",
    "HAND_COMMAND_MATCHES_MAX_BYTES",
    "HAND_COMMAND_RECIPES",
    "annotate_hub_validation_receipts",
    "hand_command_matches",
    "hub_validation_recipe",
    "record_hub_validation_receipt",
    "OPERATOR_MODULE_PREFIX",
    "OPERATOR_PACKAGE_MODULES",
    "OPERATOR_RECIPE_IDS",
    "OPERATOR_SCRIPT_PATHS",
    "RECIPE_CONSUMER_HUB_INTERNAL",
    "RECIPE_CONSUMER_MANAGER",
    "RECIPE_CONSUMER_PROJECT",
    "RECIPE_ORIGIN_BUILTIN",
    "RECIPE_ORIGIN_PROJECT",
    "REASON_BUILTIN_RECIPE",
    "recipe_consumer",
    "recipe_origin",
    "required_grants",
    "UNIVERSAL_RECIPES",
    "RecipeRequirement",
    "list_registered",
    "register",
    "run",
    "seed_canonical",
    "seed_plan",
    "seeding_plan",
    "show",
    "unregister",
    "usage",
]
