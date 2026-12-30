"""Accepted-outcome identity and finished-card retry reconciliation."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable

from . import evidence_levels, task_engine, task_store
from .worker_workspace import WorkerWorkspace, WorkspaceError

MANAGER_CORRECTION_RECEIPT_MISMATCH = "manager_correction_receipt_mismatch"


def changed_path_hashes(
    workspace: WorkerWorkspace, changed: list[str]
) -> dict[str, str | None]:
    """Hash each declared-changed path in the isolated workspace."""
    hashes: dict[str, str | None] = {}
    for relative in changed:
        source = workspace.path / relative
        if source.is_symlink() or not source.is_file():
            hashes[relative] = None
            continue
        hashes[relative] = hashlib.sha256(source.read_bytes()).hexdigest()
    return hashes


def accepted_outcome_receipt(
    repo: Path,
    *,
    task_id: str,
    request_id: str,
    claim_epoch: int,
    base_oid: str,
    promoted_paths: list[str],
    changed_path_hashes: dict[str, str | None],
    attempt_artifact_manifest: dict[str, Any],
    manager_correction: dict[str, Any] | None = None,
    promotion_merge: dict[str, Any] | None = None,
    hand_promotion: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the sole canonical, post-promotion acceptance identity.

    ``manager_correction`` -- ``None`` unless a manager correction was validated
    and applied on top of the sealed candidate (NF-2026-01436) -- adds one
    optional object naming the patch digest, the findings it repairs, the paths
    it touched and those paths' candidate and corrected digests.
    ``changed_path_hashes`` are then the CORRECTED hashes, which is what the
    canonical tree holds and what ``repository_revision`` is derived from, so a
    reader can recover both the bytes a reviewer judged and the bytes that
    landed. The optional object is covered by ``receipt_id``.

    ``promotion_merge`` -- ``None`` unless promotion three-way merged a changed
    path whose canonical parent changed after launch (NF-2026-01518) -- adds a
    second optional object naming those paths, the candidate digest each merge
    consumed (its ``changed_path_hashes`` entry) and the merged digest it
    wrote. Canonical then holds the MERGED bytes, so those are what the
    post-promotion check expects and what the receipt's
    ``changed_path_hashes`` carry for those paths; ``receipt_id`` covers it too.

    ``hand_promotion`` -- ``None`` unless the manager landed the candidate by
    hand (NF-2026-02524) -- adds a third optional object
    ``{commit_sha, reason, actor, commit_paths}``. ``promoted_paths`` are then
    the commit's paths and ``changed_path_hashes`` the canonical bytes the
    caller verified equal ``HEAD``; it never combines with the other two.
    """
    if not base_oid or not isinstance(attempt_artifact_manifest, dict):
        raise WorkspaceError("accepted_outcome_identity_incomplete")
    if hand_promotion is not None and (
        manager_correction is not None or promotion_merge is not None
    ):
        raise WorkspaceError("hand_promotion_exclusive")
    paths = sorted(promoted_paths)
    canonical_hashes: dict[str, str | None] = {}
    for relative in paths:
        path = repo / relative
        canonical_hashes[relative] = (
            hashlib.sha256(path.read_bytes()).hexdigest()
            if path.is_file() and not path.is_symlink()
            else None
        )
    merge = (
        None
        if promotion_merge is None
        else _merge_identity(promotion_merge, paths, changed_path_hashes)
    )
    # A merged path landed as MERGED bytes. Without a merge this IS
    # ``changed_path_hashes``, so the check is exactly the one it always was.
    landed = (
        changed_path_hashes
        if merge is None
        else {**changed_path_hashes, **merge["merged_path_hashes"]}
    )
    if paths != sorted(changed_path_hashes) or canonical_hashes != landed:
        raise WorkspaceError("post_promotion_candidate_mismatch")
    digest = lambda value: hashlib.sha256(  # noqa: E731
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    receipt: dict[str, Any] = {
        "schema_id": task_engine.ACCEPTED_OUTCOME_RECEIPT_SCHEMA,
        "task_id": task_id,
        "request_id": request_id,
        "claim_epoch": int(claim_epoch),
        "base_oid": base_oid,
        "promoted_paths": paths,
        "changed_path_hashes": canonical_hashes,
        "attempt_artifact_manifest_id": digest(attempt_artifact_manifest),
        "repository_revision": "sha256:"
        + digest({"base_oid": base_oid, "changed_path_hashes": canonical_hashes}),
    }
    if manager_correction is not None:
        receipt["manager_correction"] = _correction_identity(
            manager_correction,
            canonical_hashes,
            None if merge is None else merge["candidate_path_hashes"],
        )
    if merge is not None:
        receipt["promotion_merge"] = merge
    if hand_promotion is not None:
        receipt["hand_promotion"] = _hand_promotion_identity(hand_promotion, paths)
    receipt["receipt_id"] = "sha256:" + digest(receipt)
    return receipt


def _hand_promotion_identity(
    hand_promotion: dict[str, Any], paths: list[str]
) -> dict[str, Any]:
    """The receipt's ``hand_promotion`` object (NF-2026-02524).

    The caller verified the commit is on canonical, inside ``allowed_writes``
    and that canonical bytes equal ``HEAD`` for every path it touched; here
    only the identity is pinned: the promoted set IS the commit's path set.
    """
    if not isinstance(hand_promotion, dict):
        raise WorkspaceError("hand_promotion_identity_incomplete")
    commit_paths = sorted(str(path) for path in hand_promotion.get("commit_paths") or [])
    identity = {
        "commit_sha": str(hand_promotion.get("commit_sha") or ""),
        "reason": str(hand_promotion.get("reason") or ""),
        "actor": str(hand_promotion.get("actor") or ""),
        "commit_paths": commit_paths,
    }
    if (
        not identity["commit_sha"]
        or not identity["reason"].strip()
        or not identity["actor"].strip()
        or not commit_paths
        or commit_paths != paths
    ):
        raise WorkspaceError("hand_promotion_identity_incomplete")
    return identity


def _correction_identity(
    manager_correction: dict[str, Any],
    canonical_hashes: dict[str, str | None],
    merge_candidates: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The six receipt fields of one applied manager correction.

    Projected from the accept path's own validated record, so the receipt never
    carries an internal field and never invents one. The correction is checked
    against the bytes that ACTUALLY landed: every corrected path must be a
    promoted path whose canonical digest is the corrected digest, and must
    differ from the candidate digest it replaced. A wiring mistake fails closed
    here, before the card is finalized, rather than sealing a receipt that
    describes bytes nobody promoted.

    A corrected path that promotion also three-way merged holds MERGED bytes,
    so its corrected digest is compared with ``merge_candidates`` -- the digest
    that merge consumed -- instead of canonical (NF-2026-01518).
    """
    paths = sorted({str(value) for value in (manager_correction.get("paths") or ())})
    candidate = {
        str(key): str(value)
        for key, value in (manager_correction.get("candidate_path_hashes") or {}).items()
    }
    corrected = {
        str(key): str(value)
        for key, value in (manager_correction.get("corrected_path_hashes") or {}).items()
    }
    finding_ids = sorted(
        {str(value) for value in (manager_correction.get("finding_ids") or ())}
    )
    patch_sha256 = str(manager_correction.get("patch_sha256") or "")
    # NF-2026-01103: the validated record's digest of the manager's own measured
    # failure (NF-2026-02304). ``None`` when the correction carried none.
    measured_sha256 = manager_correction.get("manager_measured_sha256")
    landed = {**canonical_hashes, **(merge_candidates or {})}
    field = _correction_mismatch_field(
        paths, finding_ids, patch_sha256, candidate, corrected, landed, measured_sha256
    )
    if field:
        # NF-2026-01008: the refusal names the field that did not match.
        raise WorkspaceError(f"{MANAGER_CORRECTION_RECEIPT_MISMATCH}:{field}")
    identity = {
        "patch_sha256": patch_sha256,
        "finding_ids": finding_ids,
        "paths": paths,
        "candidate_path_hashes": candidate,
        "corrected_path_hashes": corrected,
        "reason": str(manager_correction.get("reason") or ""),
    }
    if measured_sha256 is not None:
        identity["manager_measured_sha256"] = str(measured_sha256)
    origin = manager_correction.get("correction_origin")
    if origin in {"validation_failed", "manager_gate_evidence"}:
        identity["correction_origin"] = origin
    # NF-2026-01935: the manager-measured evidence files the correction cites.
    manager_evidence = manager_correction.get("manager_evidence")
    if manager_evidence:
        identity["manager_evidence"] = sorted(
            (
                {"path": str(entry["path"]), "sha256": str(entry["sha256"])}
                for entry in manager_evidence
            ),
            key=lambda entry: (entry["path"], entry["sha256"]),
        )
    return identity


def _correction_mismatch_field(
    paths: list[str],
    finding_ids: list[str],
    patch_sha256: str,
    candidate: dict[str, str],
    corrected: dict[str, str],
    landed: dict[str, str | None],
    measured_sha256: object = None,
) -> str:
    """The first correction field that does not match, or ``""`` (NF-2026-01008).

    NF-2026-01103: an empty ``finding_ids`` is accepted iff the validated record
    carries a bare 64-hex ``manager_measured_sha256`` (NF-2026-02304); a present
    but malformed digest is refused by name, never silently ignored.
    """
    if not paths:
        return "paths"
    measured = measured_sha256 is not None
    if measured and not (
        task_engine._is_hex_digest(measured_sha256)
        and not str(measured_sha256).startswith("sha256:")
    ):
        return "manager_measured_sha256"
    if not finding_ids and not measured:
        return "finding_ids"
    if len(patch_sha256) != 64:
        return "patch_sha256"
    if paths != sorted(candidate):
        return "candidate_path_hashes"
    if paths != sorted(corrected):
        return "corrected_path_hashes"
    for relative in paths:
        if corrected[relative] != landed.get(relative):
            return f"corrected_path_hashes:{relative}"
        if candidate[relative] == corrected[relative]:
            return f"candidate_path_hashes:{relative}"
    return ""


def verify_manager_correction_candidate(
    manager_correction: dict[str, Any],
    candidate_hashes: dict[str, str | None],
) -> None:
    """Check a correction receipt against the CORRECTED candidate, pre-promotion.

    NF-2026-01008: ``accepted_outcome_receipt`` runs this same check only after
    promotion, so a mismatch there left canonical holding corrected bytes on a
    card that was never accepted. ``candidate_hashes`` are the digests of the
    corrected candidate about to be promoted -- exactly the bytes canonical
    holds after promotion for an unmerged path, and the bytes a three-way merge
    consumes for a merged one -- so the identical predicate decides here,
    before any canonical write. Raises ``manager_correction_receipt_mismatch:
    <field>`` on mismatch.
    """
    _correction_identity(manager_correction, dict(candidate_hashes))


def _contained_canonical_path(repo: Path, relative: str) -> Path:
    """``repo / relative`` after proving it cannot escape the canonical tree.

    The single containment check shared by snapshot and restore: an absolute,
    drive-qualified or ``..``-bearing path is refused outright, and the target
    with its parents resolved (symlinked parents included; the leaf itself is
    not followed, restore replaces a leaf link) must lie inside the resolved
    repo root. Raises ``WorkspaceError`` on any violation.
    """
    text = str(relative)
    if not text or any(
        flavour.is_absolute() or flavour.drive or flavour.root or ".." in flavour.parts
        for flavour in (PurePosixPath(text), PureWindowsPath(text))
    ):
        raise WorkspaceError(f"canonical_preimage_path_escape:{text[:200]}")
    target = repo / text
    root = repo.resolve()
    resolved = target.parent.resolve() / target.name
    if resolved == root or not resolved.is_relative_to(root):
        raise WorkspaceError(f"canonical_preimage_path_escape:{text[:200]}")
    return target


def canonical_preimages(repo: Path, paths: list[str]) -> dict[str, bytes | None]:
    """Snapshot each canonical path before promotion; ``None`` means absent.

    A path that exists but is not a regular file cannot be restored
    byte-for-byte, so it refuses before anything is written (fail closed).
    """
    preimages: dict[str, bytes | None] = {}
    for relative in sorted(set(paths)):
        path = _contained_canonical_path(repo, relative)
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise WorkspaceError(f"canonical_preimage_unrestorable:{relative}")
        preimages[relative] = path.read_bytes() if path.is_file() else None
    return preimages


def _remove_empty_parents(repo: Path, path: Path) -> None:
    """rmdir each now-empty parent of ``path`` up to, never including, ``repo``."""
    root = repo.resolve()
    parent = path.parent
    while parent.resolve() != root and parent.resolve().is_relative_to(root):
        if parent.is_symlink() or not parent.is_dir() or any(parent.iterdir()):
            return
        parent.rmdir()
        parent = parent.parent


def restore_canonical_preimages(
    repo: Path, preimages: dict[str, bytes | None]
) -> list[str]:
    """Put every snapshotted canonical path back; return the ones that failed.

    Every path is contained first, so an escaping entry raises
    ``WorkspaceError`` before anything is written. Every path is then attempted
    even when an earlier one fails. A path that was absent before promotion is
    removed again (a link is unlinked, never its target), together with any
    parent directory left empty by that removal. A leaf that became a symlink
    is unlinked and rewritten as a regular file, so restore never writes
    through a link.
    """
    targets = {
        relative: _contained_canonical_path(repo, relative) for relative in preimages
    }
    failed: list[str] = []
    for relative, original in sorted(preimages.items()):
        path = targets[relative]
        try:
            if original is None:
                if path.is_symlink() or path.is_file():
                    path.unlink()
                    _remove_empty_parents(repo, path)
                elif path.exists():
                    failed.append(relative)
                continue
            if path.is_symlink():
                path.unlink()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(original)
        except OSError:
            failed.append(relative)
    return failed


def _merge_identity(
    promotion_merge: dict[str, Any],
    promoted_paths: list[str],
    changed_path_hashes: dict[str, str | None],
) -> dict[str, Any]:
    """The three receipt fields of one three-way promotion merge.

    Projected from the combined tree's ``merged_paths`` (NF-2026-01518): the
    merged paths, the candidate digest each merge consumed and the merged
    digest it wrote. Every merged path must be a promoted path whose candidate
    digest is its ``changed_path_hashes`` entry -- the sealed digest, or the
    corrected one after a manager correction -- so a wiring mistake fails
    closed here, before the card is finalized, exactly like a correction.
    """
    paths = sorted({str(value) for value in (promotion_merge.get("paths") or ())})
    candidate = {
        str(key): str(value)
        for key, value in (promotion_merge.get("candidate_path_hashes") or {}).items()
    }
    merged = {
        str(key): str(value)
        for key, value in (promotion_merge.get("merged_path_hashes") or {}).items()
    }
    if (
        not paths
        or paths != sorted(candidate)
        or paths != sorted(merged)
        or any(
            relative not in promoted_paths
            or candidate[relative] != changed_path_hashes.get(relative)
            for relative in paths
        )
    ):
        raise WorkspaceError("promotion_merge_receipt_mismatch")
    return {
        "paths": paths,
        "candidate_path_hashes": candidate,
        "merged_path_hashes": merged,
    }


def finished_acceptance_result(
    repo: Path,
    card: dict[str, Any],
    *,
    task_id: str,
    request_id: str,
    canonical_status: Callable[[dict[str, Any]], str],
    close_needfix: Callable[[str, str], dict[str, Any]],
) -> dict[str, Any] | None:
    """Return the idempotent response when the durable task is finished."""
    canonical = canonical_status(card)
    if canonical != "finished":
        try:
            stored_card = task_store.get_task(repo, task_id)
        except (task_store.TaskStoreError, OSError, TypeError, ValueError):
            stored_card = None
        if isinstance(stored_card, dict) and canonical_status(stored_card) == "finished":
            card = stored_card
            canonical = "finished"
    if canonical != "finished":
        return None

    already = str(card.get("accepted_request_id") or "") == request_id
    closure = (
        close_needfix(task_id, request_id)
        if already
        else {"state": "not_attempted"}
    )
    return {
        "ok": already,
        "already_accepted": already,
        "request_id": request_id,
        "task_id": task_id,
        "error": "" if already else "task_already_finished_by_other_request",
        "accepted_outcome_receipt": (
            (card.get("accept_evidence") or {}).get("accepted_outcome_receipt")
            if already
            else None
        ),
        "needfix_closure": closure,
    }


# NF-2026-02524: a review-first card whose candidate the manager landed by hand
# is finished through ``aiworkhub_agent_accept_review(hand_promotion=...)``.
# Every refusal below is named and leaves card, request and canonical untouched.
HAND_PROMOTION_KEYS = frozenset(
    {"commit_sha", "reason", "finding_ids", "allowed_writes_amendment"}
)
HAND_PROMOTION_REASON_MAX_CHARS = 2000
# NF-2026-03275: the optional lists of one payload are bounded like every payload.
HAND_PROMOTION_LIST_ENTRIES_MAX = 50
HAND_PROMOTION_ENTRY_MAX_CHARS = 300
HAND_PROMOTION_FINDING_PATH_NOT_TOUCHED = "hand_promotion_finding_path_not_touched"
# NF-2026-03389: one finding named twice with different paths; an amended path
# the commit did not change; the bound of every list one refusal carries.
HAND_PROMOTION_FINDING_PATH_CONFLICT = "hand_promotion_finding_path_conflict"
HAND_PROMOTION_AMENDMENT_UNTOUCHED = "allowed_writes_amendment_path_untouched"
HAND_PROMOTION_LIST_MAX = 32
HAND_PROMOTION_INVALID = "hand_promotion_invalid"
HAND_PROMOTION_REASON_REQUIRED = "hand_promotion_reason_required"
HAND_PROMOTION_WITH_MANAGER_CORRECTION = "hand_promotion_with_manager_correction"
HAND_PROMOTION_NOT_ON_CANONICAL = "hand_promotion_commit_not_on_canonical"
HAND_PROMOTION_PATHS_UNREADABLE = "hand_promotion_commit_paths_unreadable"
HAND_PROMOTION_COMMIT_EMPTY = "hand_promotion_commit_empty"
HAND_PROMOTION_PATH_OUTSIDE = "hand_promotion_path_outside_allowed_writes"
HAND_PROMOTION_CANONICAL_DIRTY = "hand_promotion_canonical_dirty"
HAND_PROMOTION_HEAD_UNREADABLE = "hand_promotion_canonical_head_unreadable"
HAND_PROMOTION_NOT_AFTER_BASE = "hand_promotion_commit_not_after_base"
HAND_PROMOTION_BASE_UNREADABLE = "hand_promotion_base_oid_unreadable"
HAND_PROMOTION_MANAGER_UNVERIFIED = "hand_promotion_manager_unverified"


def hand_promotion_bounded(name: str, values: Any) -> dict[str, Any]:
    """``{name: first 32 values}``, plus ``{name}_omitted`` when more were cut."""
    rows = list(values)
    kept = rows[:HAND_PROMOTION_LIST_MAX]
    omitted = len(rows) - len(kept)
    return {name: kept, **({f"{name}_omitted": omitted} if omitted else {})}


def hand_promotion_path_refusal_detail(detail: dict[str, Any]) -> dict[str, Any]:
    """The reply fields of a path refusal: what the commit touched, what is outside, what to send.

    ``detail`` is what :func:`verify_hand_promotion` filled; empty when it
    refused before it knew the commit's paths. Every list is bounded.
    """
    if not detail:
        return {}
    outside = list(detail.get("outside_paths") or ())
    untouched = list(detail.get("untouched_amendment_paths") or ())
    reply = hand_promotion_bounded("touched_paths", detail.get("touched_paths") or ())
    reply.update(hand_promotion_bounded("outside_paths", outside))
    if untouched:
        reply.update(hand_promotion_bounded("untouched_amendment_paths", untouched))
    if outside or untouched:
        # The whole amendment to send back: what was sent and the commit changed,
        # plus every outside path; ``<path>`` when nothing is left to name.
        kept = [path for path in detail.get("amended_paths") or () if path not in untouched]
        resend = sorted({*kept, *outside}) or ["<path>"]
        reply["next_call"] = hand_promotion_bounded("allowed_writes_amendment", resend)
    return reply


def hand_promotion_payload_refusal(
    hand_promotion: Any, manager_correction: Any
) -> str:
    """The state-free refusal of one ``hand_promotion`` payload, or ``""``.

    Checked before any lock, marker or read, so a refused call changes nothing.
    """
    if hand_promotion is None:
        return ""
    if manager_correction is not None:
        return HAND_PROMOTION_WITH_MANAGER_CORRECTION
    if not isinstance(hand_promotion, dict) or not set(hand_promotion) <= HAND_PROMOTION_KEYS:
        return HAND_PROMOTION_INVALID + ":keys"
    reason = hand_promotion.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return HAND_PROMOTION_REASON_REQUIRED
    if len(reason) > HAND_PROMOTION_REASON_MAX_CHARS:
        return f"{HAND_PROMOTION_INVALID}:reason_over_{HAND_PROMOTION_REASON_MAX_CHARS}_chars"
    # Both optional lists share one shape and one bound; absent behaves exactly as
    # before. Later the ids are judged against the sealed reviewer findings
    # (NF-2026-03275) and the paths by the card's path rules (NF-2026-03389).
    for key in ("finding_ids", "allowed_writes_amendment"):
        if key not in hand_promotion:
            continue
        entries = hand_promotion[key]
        if (
            not isinstance(entries, list)
            or not entries
            or len(entries) > HAND_PROMOTION_LIST_ENTRIES_MAX
            or any(
                not isinstance(value, str)
                or not value.strip()
                or len(value) > HAND_PROMOTION_ENTRY_MAX_CHARS
                for value in entries
            )
        ):
            return f"{HAND_PROMOTION_INVALID}:{key}"
    return ""


def verify_hand_promotion(
    repo: Path,
    commit_sha: Any,
    allowed_writes: Any,
    base_oid: Any = "",
    *,
    amendment: Any = (),
    detail: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Prove one hand commit landed the candidate on canonical, fail closed.

    Returns ``({commit_sha, parent_sha, commit_paths, changed_path_hashes}, "")``
    only when the (full) commit is an ancestor of ``HEAD`` and is NOT the
    request's ``base_oid`` nor one of its ancestors (a missing or unreadable
    base refuses), every path it changed against its first parent is inside
    ``allowed_writes``, and every such path is clean against ``HEAD`` by git's
    own clean filter -- ``git diff --quiet HEAD -- <path>``, so a CRLF checkout
    of an LF blob is clean -- or absent in both for a deletion.
    ``changed_path_hashes`` records each path's on-disk sha256. Every git call
    is an argument list through ``sdlc_attribution.git_run``. NF-2026-03389:
    ``amendment`` (exact paths, already judged) widens ``allowed_writes`` for
    this judgement only and each of its paths must be in the commit; ``detail``
    receives ``touched_paths``, ``outside_paths`` and ``untouched_amendment_paths``
    so one refusal can name every path, not the first.
    """
    from . import sdlc_attribution as attribution
    from .semantic_edit import path_is_allowed

    raw = commit_sha.strip() if isinstance(commit_sha, str) else ""
    if not attribution.safe_git_oid(raw):
        return None, HAND_PROMOTION_NOT_ON_CANONICAL
    rc, out = attribution.git_run(repo, "rev-parse", "--verify", "--quiet", f"{raw}^{{commit}}")
    full = out.decode("ascii", "replace").strip() if rc == 0 else ""
    if not attribution.safe_git_oid(full) or not attribution.commit_is_ancestor_of_head(repo, full):
        return None, HAND_PROMOTION_NOT_ON_CANONICAL
    # A commit the request was seeded from (or older) cannot carry its candidate.
    base_raw = base_oid.strip() if isinstance(base_oid, str) else ""
    if not attribution.safe_git_oid(base_raw):
        return None, HAND_PROMOTION_BASE_UNREADABLE
    rc, out = attribution.git_run(
        repo, "rev-parse", "--verify", "--quiet", f"{base_raw}^{{commit}}"
    )
    base_full = out.decode("ascii", "replace").strip() if rc == 0 else ""
    if not attribution.safe_git_oid(base_full):
        return None, HAND_PROMOTION_BASE_UNREADABLE
    # Decided on output, never on rc 1 alone (``git_run`` reports a launch
    # failure as rc 1): a commit reachable from base lists nothing.
    rc, out = attribution.git_run(repo, "rev-list", "-n", "1", full, f"^{base_full}", "--")
    if rc != 0:
        return None, HAND_PROMOTION_BASE_UNREADABLE
    if not out.strip():
        return None, HAND_PROMOTION_NOT_AFTER_BASE
    rc, out = attribution.git_run(repo, "rev-list", "--parents", "-n", "1", full)
    lineage = out.decode("ascii", "replace").split() if rc == 0 else []
    if len(lineage) < 2 or lineage[0] != full or not attribution.safe_git_oid(lineage[1]):
        return None, HAND_PROMOTION_PATHS_UNREADABLE
    rc, out = attribution.git_run(
        repo, "diff-tree", "-r", "--no-commit-id", "--name-only", "-z", lineage[1], full
    )
    if rc != 0:
        return None, HAND_PROMOTION_PATHS_UNREADABLE
    try:
        paths = sorted({entry.decode("utf-8") for entry in out.split(b"\0") if entry})
    except UnicodeDecodeError:
        return None, HAND_PROMOTION_PATHS_UNREADABLE
    if not paths:
        return None, HAND_PROMOTION_COMMIT_EMPTY
    scope = allowed_writes
    if amendment:
        held = list(allowed_writes) if isinstance(allowed_writes, (list, tuple)) else []
        scope = [*held, *amendment]
    outside = [
        relative
        for relative in paths
        if not (attribution.safe_repo_relative_path(relative) and path_is_allowed(relative, scope))
    ]
    untouched = [path for path in amendment if path not in paths]
    if detail is not None:
        detail.update(
            touched_paths=list(paths),
            outside_paths=outside,
            untouched_amendment_paths=untouched,
            amended_paths=list(amendment),
        )
    if outside:
        return None, f"{HAND_PROMOTION_PATH_OUTSIDE}:{outside[0]}"
    if untouched:
        return None, f"{HAND_PROMOTION_AMENDMENT_UNTOUCHED}:{untouched[0]}"[:200]
    rc, out = attribution.git_run(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    head = out.decode("ascii", "replace").strip() if rc == 0 else ""
    if not attribution.safe_git_oid(head):
        return None, HAND_PROMOTION_HEAD_UNREADABLE
    landed: dict[str, str | None] = {}
    for relative in paths:
        dirty = f"{HAND_PROMOTION_CANONICAL_DIRTY}:{relative}"
        committed = attribution.commit_path_sha256(repo, head, relative)
        target = repo / relative
        try:
            present = target.exists() or target.is_symlink()
            regular = target.is_file() and not target.is_symlink()
            on_disk = hashlib.sha256(target.read_bytes()).hexdigest() if regular else None
        except OSError:
            return None, dirty
        if committed is None:
            if present:
                return None, dirty
        elif on_disk is None:
            return None, dirty
        else:
            # git's clean filter (autocrlf / eol attributes) decides; anything
            # but "no difference" -- a difference or a git failure -- is dirty.
            rc, _out = attribution.git_run(
                repo, "--literal-pathspecs", "diff", "--quiet", "HEAD", "--", relative
            )
            if rc != 0:
                return None, dirty
        landed[relative] = on_disk
    return {
        "commit_sha": full,
        "parent_sha": lineage[1],
        "commit_paths": paths,
        "changed_path_hashes": landed,
    }, ""


# NF-2026-03285: a promotion_conflict card finishes through ``hand_promotion`` only
# when its candidate landed and its declared commands pass on HEAD.
HAND_PROMOTION_CANDIDATE_PATH_NOT_LANDED = "hand_promotion_candidate_path_not_landed"
HAND_PROMOTION_VALIDATION_FAILED = "hand_promotion_validation_failed"
HAND_PROMOTION_VALIDATION_UNAVAILABLE = "hand_promotion_validation_unavailable"
HAND_PROMOTION_REVIEW_BASIS = "manager_hand_merge"
HAND_PROMOTION_VALIDATION_TAIL_CHARS = 1000
HAND_PROMOTION_VALIDATION_ROWS_MAX = 50


def hand_promotion_coverage_refusal(
    repo: Path, evidence: dict[str, Any], verified: dict[str, Any]
) -> str:
    """The refusal naming a candidate path the manager's merge never landed, or ``""``.

    Every path in the sealed ``changed_path_hashes`` must be changed by the hand
    commit or already hold the candidate's sealed bytes (``None`` = absent) at
    ``HEAD``. An unreadable ``HEAD`` or unsafe path refuses; nothing is assumed landed.
    """
    from . import sdlc_attribution as attribution

    stored = evidence.get("changed_path_hashes")
    if not isinstance(stored, dict) or not stored:
        return "evidence_changed_hashes_missing"
    rc, out = attribution.git_run(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    head = out.decode("ascii", "replace").strip() if rc == 0 else ""
    if not attribution.safe_git_oid(head):
        return HAND_PROMOTION_HEAD_UNREADABLE
    in_commit = set(verified.get("commit_paths") or ())
    for relative in sorted(str(path) for path in stored):
        if relative in in_commit:
            continue
        not_landed = f"{HAND_PROMOTION_CANDIDATE_PATH_NOT_LANDED}:{relative}"[:300]
        if not attribution.safe_repo_relative_path(relative):
            return not_landed
        if attribution.commit_path_sha256(repo, head, relative) != stored.get(relative):
            return not_landed
    return ""


def _hand_promotion_validation_refusal(exc: Exception) -> dict[str, Any]:
    """``hand_promotion_validation_failed:<command>`` with the red row's output tail."""
    rows = [dict(row) for row in getattr(exc, "results", None) or () if isinstance(row, dict)]
    red = next((row for row in rows if row.get("returncode") not in (0, None)), None)
    command = str((red or {}).get("command") or str(exc) or "unknown")[:300]
    tail = (
        str((red or {}).get("stdout_tail") or "") + str((red or {}).get("stderr_tail") or "")
    )[-HAND_PROMOTION_VALIDATION_TAIL_CHARS:]
    return {
        "error": f"{HAND_PROMOTION_VALIDATION_FAILED}:{command}",
        "validation_output_tail": tail,
        "validation": rows[:HAND_PROMOTION_VALIDATION_ROWS_MAX],
    }


def hand_promotion_validation_proof(
    repo: Path,
    *,
    request_id: str,
    card: dict[str, Any],
    latest: dict[str, Any],
    seams: Any,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, str]:
    """Run the card's declared commands on a detached worktree of ``HEAD``.

    ``(rows, None, cleanup_error)`` when every command is green (no declared
    command passes, vacuously); ``([], refusal, cleanup_error)`` when one is red or
    the proof tree cannot be built or run -- never a pass. HEAD already contains
    the change, so there is no baseline comparison. The worktree is removed on
    every exit (``seams.cleanup_workspace``).
    """
    from . import worker_materialize, worker_workspace
    from .process_launcher_validation import declared_validation_commands

    def unavailable(detail: str) -> dict[str, Any]:
        return {"error": f"{HAND_PROMOTION_VALIDATION_UNAVAILABLE}:{detail}"[:500]}

    try:
        commands = declared_validation_commands(card)
    except WorkspaceError as exc:
        return [], unavailable(str(exc)), ""
    if not commands:
        return [], None, ""
    # The combined-tree id shape, so retention recognises (and sweeps) a leftover.
    digest = hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:32]
    proof_request_id = f"union2_{digest}_{uuid.uuid4().hex[:16]}"
    workspace = None
    refusal: dict[str, Any] | None = None
    rows: list[dict[str, Any]] = []
    try:
        workspace = worker_workspace.create_workspace(repo, proof_request_id, card, "validation")
        worker_materialize.expand_full_tree(
            workspace.path, card, repo,
            run=worker_workspace._run,
            timeout=worker_workspace.WORKTREE_CREATE_TIMEOUT_SECONDS,
            failure=lambda detail: WorkspaceError("hand_promotion_full_tree_failed:" + detail),
        )
        rows = [dict(row) for row in seams.run_declared_validations(workspace, card, latest)]
    except worker_workspace.ValidationRunError as exc:
        refusal = _hand_promotion_validation_refusal(exc)
    except (WorkspaceError, OSError, ValueError, TypeError) as exc:
        refusal = unavailable(f"{type(exc).__name__}:{exc}")
    cleanup_error = ""
    if workspace is not None:
        try:
            seams.cleanup_workspace(workspace.repo, workspace.path, workspace.home)
        except (WorkspaceError, OSError) as exc:
            cleanup_error = (str(exc)[:500] or type(exc).__name__)
    return ([] if refusal else rows), refusal, cleanup_error


def accept_hand_promotion(
    manager: Any,
    *,
    request_id: str,
    task_id: str,
    card: dict[str, Any],
    evidence: dict[str, Any],
    latest: dict[str, Any],
    runner: str,
    topic: str,
    hand_promotion: dict[str, Any],
    actor: str,
    started_at: str,
    seams: Any,
) -> dict[str, Any]:
    """Finish one review-first card whose candidate the manager committed by hand.

    Modelled on the no-repository-change accept: verify, build the receipt,
    ``task_engine.accept_review``, close the NeedFix, clean the retained
    workspace and record the ``accepted`` retention event -- with no promotion
    and no commit, because the bytes are already on canonical. ``seams`` carries
    the caller's re-bound ``process_launcher`` collaborators (``task_engine``,
    ``cleanup_workspace``, ``WorkerWorkspace``, ``assert_gc_safe_workspace_shape``,
    ``utcnow``), ``enter_promotion_lock`` and ``review_gate`` -- the accept's own
    reviewer/risk decision over the verified commit, ``None`` when nothing blocks.
    """

    def refuse(error: str) -> dict[str, Any]:
        return {"ok": False, "error": error, "request_id": request_id, "task_id": task_id}

    # Imported here, as the siblings do, to avoid an import cycle. Timing only.
    from . import manager_card_amend
    from .process_launcher_accept_review import accept_phase

    # NF-2026-03389: the optional amendment is judged by the ONE rule
    # ``manager_correction`` applies (exact paths, reserved roots, the card's
    # forbidden list), before anything is locked or read.
    amended: list[str] = []
    if hand_promotion.get("allowed_writes_amendment") is not None:
        amended, amendment_refusal = manager_card_amend.correction_allowed_writes_amendment(
            hand_promotion["allowed_writes_amendment"], card=card, root=manager.repo
        )
        if amendment_refusal:
            return refuse(amendment_refusal)
    with accept_phase("promotion_lock_wait"):
        busy = seams.enter_promotion_lock()
    if busy is not None:
        return busy
    # The request's claim-time base from its sealed workspace; a missing one is refused.
    workspace_meta = evidence.get("workspace")
    base_oid = str(workspace_meta.get("base_oid") or "") if isinstance(workspace_meta, dict) else ""
    path_detail: dict[str, Any] = {}
    with accept_phase("hand_promotion_verify"):
        verified, error = verify_hand_promotion(
            manager.repo, hand_promotion.get("commit_sha"), card.get("allowed_writes"),
            base_oid, amendment=amended, detail=path_detail,
        )
    if verified is None:
        return {**refuse(error), **hand_promotion_path_refusal_detail(path_detail)}
    # NF-2026-03285: the one predicate (``task_engine``) that admits a
    # promotion_conflict card -- whose declared validations never ran.
    terminal_review = card.get("terminal_review")
    conflict = task_engine.hand_promotion_admits_substatus(
        terminal_review.get("substatus") if isinstance(terminal_review, dict) else "",
        hand_promotion,
    )
    if conflict:
        # Condition 1: the hand commit (or HEAD already) holds every candidate path.
        with accept_phase("hand_promotion_verify"):
            not_landed = hand_promotion_coverage_refusal(manager.repo, evidence, verified)
        if not_landed:
            return refuse(not_landed)
    # The SAME reviewer/risk decision the writable accept makes for this
    # request, judged on the verified commit; a refusal leaves everything as is.
    with accept_phase("review_gate"):
        gate_refusal = seams.review_gate(verified=verified)
    if gate_refusal is not None:
        return gate_refusal
    proof: dict[str, Any] = {}
    if conflict:
        # Condition 2: the card's declared commands, run on a detached HEAD tree.
        with accept_phase("declared_validation"):
            proof_rows, proof_refusal, proof_cleanup_error = hand_promotion_validation_proof(
                manager.repo, request_id=request_id, card=card, latest=latest, seams=seams
            )
        if proof_refusal:
            return {**refuse(proof_refusal["error"]), **proof_refusal}
        # Condition 3: no reviewer can be bound here; the basis is the manager's merge.
        proof = {
            "review_basis": HAND_PROMOTION_REVIEW_BASIS,
            "validation": proof_rows,
            **({"validation_workspace_cleanup_error": proof_cleanup_error} if proof_cleanup_error else {}),
        }
    # NF-2026-03389: the gate reports the plain finding ids and the file each
    # named entry said fixed it; without a gate outcome the payload's own ids stand.
    gate_outcome = getattr(seams, "hand_outcome", None) or {}
    named_ids = gate_outcome.get("finding_ids") or hand_promotion.get("finding_ids")
    fix_paths = dict(gate_outcome.get("finding_fix_paths") or {})
    record = {
        "commit_sha": verified["commit_sha"],
        "reason": str(hand_promotion.get("reason") or "").strip(),
        "actor": actor,
        "commit_paths": verified["commit_paths"],
        # NF-2026-03275: the findings the review gate confirmed this commit
        # fixed. The receipt's own ``hand_promotion`` identity stays the four
        # fields ``task_engine.HAND_PROMOTION_FIELDS`` pins; the ids are recorded
        # here, in the accept evidence and the reply, and only when named.
        **({"finding_ids": sorted({str(value) for value in named_ids})} if named_ids else {}),
        **({"finding_fix_paths": fix_paths} if fix_paths else {}),
        **({"allowed_writes_amendment": list(amended)} if amended else {}),
    }
    manifest = evidence.get("attempt_artifact_manifest")
    # NF-2026-03327: the acceptance evidence record a lesson for this card is
    # later validated against, built as the no-repository-change accept builds
    # it. A card whose manifest cannot carry one is still accepted, record left
    # out, exactly as before.
    acceptance_record: dict[str, Any] = {}
    if isinstance(manifest, dict):
        with accept_phase("acceptance_evidence_record"):
            try:
                acceptance_record = {
                    "acceptance_evidence_record": manager._canonical_outcome_evidence(
                        request_id,
                        manifest,
                        level=evidence_levels.EvidenceLevel.FIXED_AND_VERIFIED,
                        verified_by=str(actor or "").strip()[:60] or "manager_unverified",
                        message=(
                            "The manager committed this candidate by hand and the "
                            "commit was verified."
                        ),
                    )
                }
            except (AttributeError, TypeError, ValueError, evidence_levels.EvidenceValidationError):
                acceptance_record = {}
    try:
        with accept_phase("accepted_outcome_receipt"):
            receipt = accepted_outcome_receipt(
                manager.repo,
                task_id=task_id,
                request_id=request_id,
                claim_epoch=int(card.get("claim_epoch") or 0),
                base_oid=base_oid,
                promoted_paths=verified["commit_paths"],
                changed_path_hashes=verified["changed_path_hashes"],
                attempt_artifact_manifest=manifest,
                hand_promotion={
                    key: record[key] for key in ("commit_sha", "reason", "actor", "commit_paths")
                },
            )
    except (OSError, TypeError, ValueError, WorkspaceError) as exc:
        return {**refuse(f"accepted_outcome_receipt_failed:{exc}"), "promoted_paths": []}
    with accept_phase("card_finalize"):
        accept_result = seams.task_engine.accept_review(
            manager.repo,
            task_id,
            runner=runner,
            topic=topic,
            request_id=request_id,
            evidence={
                "started_at": started_at,
                "promoted_paths": verified["commit_paths"],
                "hand_promotion": record,
                "attempt_artifact_manifest": manifest,
                **acceptance_record,
                **proof,  # NF-2026-03285: review_basis + validation rows, promotion_conflict only
            },
            accepted_outcome_receipt=receipt,
            # NF-2026-03389: widened in the finalize's own transaction, so a
            # refused finalize leaves the card's allowed_writes as they were.
            **({"allowed_writes_amendment": amended, "amendment_actor": actor} if amended else {}),
        )
    if not accept_result.get("ok"):
        detail = str(accept_result.get("stderr") or accept_result.get("stdout") or "")
        return {**refuse(("hand_promotion_finalize_failed:" + detail)[:500]), "promoted_paths": []}
    with accept_phase("needfix_closure"):
        needfix_closure = manager._close_accepted_task_needfix(task_id, request_id)
    cleanup_error = ""
    with accept_phase("workspace_cleanup"):
        try:
            workspace = seams.WorkerWorkspace.from_metadata(dict(workspace_meta or {}))
            if workspace.repo != manager.repo or workspace.request_id != request_id:
                raise WorkspaceError("workspace_identity_mismatch")
            seams.assert_gc_safe_workspace_shape(
                request_id, workspace.path, workspace.home, repo=manager.repo
            )
            # A workspace already gone has nothing left to clean.
            if workspace.path.is_dir() and not workspace.path.is_symlink():
                seams.cleanup_workspace(workspace.repo, workspace.path, workspace.home)
        except (KeyError, TypeError, ValueError, WorkspaceError, OSError) as exc:
            # The card is already finished: a cleanup that fails (a locked worktree
            # on Windows raises OSError) is recorded, never allowed to skip the
            # ``accepted`` retention event below.
            cleanup_error = str(exc)[:500] or type(exc).__name__
    outcome = {
        "promoted_paths": verified["commit_paths"],
        "cleanup_error": cleanup_error,
        "hand_promotion": record,
        "accepted_outcome_receipt": receipt,
        "reviewer_finalization": [],
        "needfix_closure": needfix_closure,
    }
    with accept_phase("retention_event"):
        manager._retention_event({
            "request_id": request_id,
            "task_id": task_id,
            "runner": runner,
            "topic": topic,
            "adapter_id": latest.get("adapter_id"),
            "state": "accepted",
            "accepted": True,
            **outcome,
            "finished_at": seams.utcnow(),
        }, disposition="retained_in_place" if cleanup_error else "removed")
    return {"ok": True, "request_id": request_id, "task_id": task_id, **outcome}
