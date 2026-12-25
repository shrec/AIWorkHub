"""Persisted-card form of a worktree's baseline maps (NF-2026-02350, NF-2026-03151).

``WorkerWorkspace.as_metadata()`` carries ``tree_baseline``: the complete
worktree manifest (24,279 entries / 3.6 MB measured on a Linux checkout), and
``workspace_baseline``/``parent_baseline``/``parent_baseline_blob``: per-file
hash maps that reach 14,850 entries on a large tree.  Those maps are an
authority only while an attempt is active, and they already live in the
request's own on-disk metadata (``<process_dir>/<request_id>.request.json``),
which ``as_metadata`` writes and this module never changes.  Copying them into
``terminal_review.evidence``, ``terminal_failure.evidence``,
``rework_predecessor`` and the ``terminal_review``/``accept_review`` event
payloads only grew the task store (960 MB of a 1.0 GB database) and every card
read.

A card or task event therefore carries the stand-in
``{summarized: true, entry_count, sha256}`` -- the same canonical digest the
summary render (``core.summarize_card_baselines``) has always used, defined
once here -- and a reader that genuinely needs the full map resolves it from
the on-disk metadata and accepts it only when its digest equals the stand-in.
``tree_baseline`` folds at any size; ``workspace_baseline``, ``parent_baseline``
and ``parent_baseline_blob`` (and ``request_identity.parent_baseline``) fold
only above ``BASELINE_FOLD_MAX_ENTRIES`` entries and stay byte-exact below it.
A legacy card with an inline map keeps working unchanged.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

TREE_BASELINE_KEY = "tree_baseline"
PARENT_BASELINE_KEY = "parent_baseline"
# Maps that stay exact up to BASELINE_FOLD_MAX_ENTRIES entries; resolved in this order.
BASELINE_MAP_KEYS = ("workspace_baseline", PARENT_BASELINE_KEY, "parent_baseline_blob")
BASELINE_FOLD_MAX_ENTRIES = 64
IDENTITY_KEY = "request_identity"
STAND_IN_KEYS = frozenset({"summarized", "entry_count", "sha256"})
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")

# Where workspace metadata (and request identity) sits inside a stored card /
# task event payload.  A path ending in ``request_identity`` folds only its
# ``parent_baseline``.
CARD_WORKSPACE_PATHS: tuple[tuple[str, ...], ...] = (
    ("terminal_review", "evidence", "workspace"),
    ("terminal_failure", "evidence", "workspace"),
    ("rework_predecessor", "workspace"),
    ("terminal_review", "evidence", IDENTITY_KEY),
    ("terminal_failure", "evidence", IDENTITY_KEY),
)
EVENT_WORKSPACE_PATHS: tuple[tuple[str, ...], ...] = (
    ("evidence", "workspace"),
    ("terminal_review", "evidence", "workspace"),
    ("terminal_failure", "evidence", "workspace"),
    ("rework_predecessor", "workspace"),
    ("workspace",),
    ("evidence", IDENTITY_KEY),
    ("terminal_review", "evidence", IDENTITY_KEY),
    ("terminal_failure", "evidence", IDENTITY_KEY),
)


def baseline_map_digest(mapping: Mapping[str, Any]) -> str:
    """Canonical sha256 of one baseline hash map."""

    canonical = json.dumps(mapping, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def baseline_stand_in(mapping: Mapping[str, Any]) -> dict[str, Any]:
    """``mapping`` as its ``{summarized, entry_count, sha256}`` identity."""

    return {
        "summarized": True,
        "entry_count": len(mapping),
        "sha256": baseline_map_digest(mapping),
    }


def is_stand_in(value: Any) -> bool:
    """True only for an exact, well-formed baseline stand-in."""

    return (
        type(value) is dict
        and set(value) == STAND_IN_KEYS
        and value["summarized"] is True
        and type(value["entry_count"]) is int
        and value["entry_count"] >= 0
        and type(value["sha256"]) is str
        and _SHA256_HEX.fullmatch(value["sha256"]) is not None
    )


def _oversized_map(mapping: Any) -> bool:
    return (
        type(mapping) is dict
        and len(mapping) > BASELINE_FOLD_MAX_ENTRIES
        and not is_stand_in(mapping)
    )


def fold_baseline_map(mapping: Any) -> Any:
    """The one fold of a single baseline map (``workspace_baseline`` and kin).

    More than ``BASELINE_FOLD_MAX_ENTRIES`` entries become the stand-in;
    anything else -- a small map, a stand-in, a non-dict -- is returned as is
    (the same object), so a caller detects "unchanged" with ``is``.
    """

    return baseline_stand_in(mapping) if _oversized_map(mapping) else mapping


def _needs_fold(workspace: Any) -> bool:
    if not isinstance(workspace, dict):
        return False
    tree = workspace.get(TREE_BASELINE_KEY)
    if isinstance(tree, dict) and not is_stand_in(tree):
        return True
    return any(_oversized_map(workspace.get(key)) for key in BASELINE_MAP_KEYS)


def project_workspace_metadata(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """``metadata`` in its persisted-card form; the input is never mutated."""

    projected = dict(metadata)
    tree = projected.get(TREE_BASELINE_KEY)
    if isinstance(tree, dict) and not is_stand_in(tree):
        projected[TREE_BASELINE_KEY] = baseline_stand_in(tree)
    for key in BASELINE_MAP_KEYS:
        if key in projected:
            projected[key] = fold_baseline_map(projected[key])
    return projected


def card_workspace_metadata(workspace: Any) -> dict[str, Any]:
    """The ``workspace`` block a card or task event stores for ``workspace``."""

    return project_workspace_metadata(workspace.as_metadata())


def _fold_at(container: Mapping[str, Any], path: Sequence[str]) -> dict[str, Any] | None:
    """A copy of ``container[path[0]]`` with the baseline maps under ``path`` folded."""

    head = container.get(path[0])
    if not isinstance(head, dict):
        return None
    if len(path) == 1:
        if path[0] == IDENTITY_KEY:
            parent = head.get(PARENT_BASELINE_KEY)
            folded = fold_baseline_map(parent)
            return None if folded is parent else {**head, PARENT_BASELINE_KEY: folded}
        return project_workspace_metadata(head) if _needs_fold(head) else None
    inner = _fold_at(head, path[1:])
    return None if inner is None else {**head, path[1]: inner}


def fold_tree_baselines(doc: dict[str, Any], paths: Sequence[Sequence[str]]) -> bool:
    """Fold every oversized baseline map found at ``paths`` of ``doc``.

    Copy-on-write: only ``doc``'s own top-level keys are reassigned, so a
    nested block shared with a caller is never mutated.  A workspace block
    folds ``tree_baseline`` at any size and ``workspace_baseline``/
    ``parent_baseline``/``parent_baseline_blob`` above ``BASELINE_FOLD_MAX_ENTRIES``;
    a ``request_identity`` block folds its ``parent_baseline`` the same way.
    Every other key stays byte-exact, and a map of at most that many entries
    stays exact.  Idempotent.
    """

    changed = False
    for path in paths:
        folded = _fold_at(doc, path)
        if folded is not None:
            doc[path[0]] = folded
            changed = True
    return changed


# The coordinator's process directory, as ``ProcessManager.process_dir`` derives
# it.  Restated, not imported: this module sits in worker_workspace's import
# closure, and importing process_launcher (even lazily) would seed its whole
# closure into every sparse validation workspace.  The NF-2026-02350 test pins
# both values to process_launcher's.
PROCESS_DIR_ENV = "AIWORKHUB_PROCESS_DIR"
PROCESS_DIR_DEFAULT_REL = Path(".aiworkhub/runtime/process_logs/processes")


def default_process_dir(repo: Path) -> Path:
    """The process directory for ``repo``: env override, else the repo default."""

    return Path(os.environ.get(PROCESS_DIR_ENV) or str(Path(repo) / PROCESS_DIR_DEFAULT_REL))


def request_metadata_path(process_dir: Path, request_id: str) -> Path | None:
    """``<process_dir>/<request_id>.request.json``; None for an unnameable id."""

    if not request_id or request_id in {".", ".."} or Path(request_id).name != request_id:
        return None
    return Path(process_dir) / f"{request_id}.request.json"


def _on_disk_workspace(
    workspace: Mapping[str, Any], metadata_path: Path | None
) -> Mapping[str, Any] | None:
    """The request file's own ``workspace`` block for ``workspace``, or None.

    The one place the request file is opened: symlinked, missing, oversized or
    unparseable files, and a block naming another ``request_id``/``path``, are
    None.
    """

    if metadata_path is None:
        return None
    from .request_metadata_limits import REQUEST_METADATA_MAX_BYTES

    try:
        if (
            metadata_path.is_symlink()
            or not metadata_path.is_file()
            or metadata_path.stat().st_size > REQUEST_METADATA_MAX_BYTES
        ):
            return None
        payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    on_disk = payload.get("workspace") if isinstance(payload, dict) else None
    if not isinstance(on_disk, dict):
        return None
    for key in ("request_id", "path"):
        expected = workspace.get(key)
        if type(expected) is not str or not expected or on_disk.get(key) != expected:
            return None
    return on_disk


def _verified_map(
    on_disk: Mapping[str, Any], key: str, stand_in: Mapping[str, Any]
) -> dict[Any, Any] | None:
    """``on_disk[key]`` when its entry count and digest equal ``stand_in``'s."""

    full = on_disk.get(key)
    if type(full) is not dict or is_stand_in(full):
        return None
    if len(full) != stand_in["entry_count"] or baseline_map_digest(full) != stand_in["sha256"]:
        return None
    return full


def resolve_tree_baseline(
    workspace: Mapping[str, Any], *, metadata_path: Path | None
) -> dict[Any, Any] | None:
    """The full ``tree_baseline`` behind a stored ``workspace`` block, or None.

    A legacy inline map is returned as stored.  A stand-in resolves only from
    the request's own on-disk metadata whose workspace names the same
    ``request_id`` and ``path`` and whose map has exactly the stand-in's entry
    count and sha256.  Anything missing, unreadable, oversized or different is
    ``None``: the caller keeps its existing fail-closed refusal.
    """

    tree = workspace.get(TREE_BASELINE_KEY)
    if type(tree) is dict and not is_stand_in(tree):
        return tree
    if not is_stand_in(tree):
        return None
    on_disk = _on_disk_workspace(workspace, metadata_path)
    return None if on_disk is None else _verified_map(on_disk, TREE_BASELINE_KEY, tree)


def resolve_workspace_baselines(
    workspace: Mapping[str, Any], *, metadata_path: Path | None
) -> dict[str, Any]:
    """A copy of stored ``workspace`` with every baseline stand-in made full.

    The request file is read and parsed ONCE for all maps, with the checks of
    :func:`resolve_tree_baseline`.  Legacy inline maps are returned as stored
    and, with no stand-in present, no file is read.  An unresolvable
    ``tree_baseline`` becomes None ("no manifest": its consumers keep their
    ``baseline_missing`` refusal); an unresolvable ``workspace_baseline``,
    ``parent_baseline`` or ``parent_baseline_blob`` raises
    ``ValueError("workspace_baseline_unresolved:<key>")`` -- never an empty map
    and never the stand-in's three keys read as paths.
    """

    resolved = dict(workspace)
    keys = [
        key
        for key in (*BASELINE_MAP_KEYS, TREE_BASELINE_KEY)
        if is_stand_in(resolved.get(key))
    ]
    if not keys:
        return resolved
    on_disk = _on_disk_workspace(workspace, metadata_path)
    for key in keys:
        full = None if on_disk is None else _verified_map(on_disk, key, workspace[key])
        if full is None and key != TREE_BASELINE_KEY:
            raise ValueError(f"workspace_baseline_unresolved:{key}")
        resolved[key] = full
    return resolved


def resolved_workspace_metadata(payload: Any) -> Any:
    """``payload`` with its stand-ins resolved from ``<process_dir>/<request_id>.request.json``.

    The one decoder ``WorkerWorkspace.from_metadata`` and the card readers use.
    ``payload`` itself comes back (no copy, no path derivation, no read) when it
    holds no stand-in -- the on-disk request metadata, or a legacy card.  A
    resolved map is accepted only when its digest equals the stand-in, so a
    card-built workspace keeps the same ``as_metadata()`` as the launcher's (the
    reviewer-accept identity check).  Raises ``ValueError`` as
    :func:`resolve_workspace_baselines`.
    """

    if not isinstance(payload, Mapping) or not any(
        is_stand_in(payload.get(key)) for key in (*BASELINE_MAP_KEYS, TREE_BASELINE_KEY)
    ):
        return payload
    try:
        process_dir = default_process_dir(Path(payload["repo"]))
        metadata_path = request_metadata_path(process_dir, str(payload["request_id"]))
    except (KeyError, TypeError, ValueError):
        metadata_path = None
    return resolve_workspace_baselines(payload, metadata_path=metadata_path)


def resolved_baseline_map(workspace: Any, key: str) -> dict[Any, Any] | None:
    """The full ``key`` map of a stored ``workspace`` block; None when unresolvable."""

    try:
        value = resolved_workspace_metadata(workspace).get(key)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
