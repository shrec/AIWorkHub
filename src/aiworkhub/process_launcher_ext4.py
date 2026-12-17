"""NF-2026-02799: the on-disk journal that makes a manager-correction accept crash-safe.

``accept_review`` writes a manager correction's bytes into the retained review
worktree before the declared validations run. The in-memory
``_CorrectionRestoreGuard`` (NF-2026-02543) puts the originals back on every
exit it sees, but a killed process (server restart mid-validation) sees no
exit: the worktree kept the CORRECTED bytes and retention GC later quarantined
the card as ``review_workspace_hash_mismatch``.

Before the first corrected byte is written, :func:`write_journal` persists,
atomically and keyed by request id under ``<process_dir>/correction-journals``:
each touched path's pre-correction bytes (base64 plus their sha256), the
sha256 of the corrected post-image (``None`` for a deletion), and every path the
correction created. The guard deletes it when the accept lands (``disarm``) and
after a successful in-memory restore.

:func:`recover_interrupted_correction` is the review-workspace verification's
only way past a hash mismatch: when a journal for THIS request exists and every
differing sealed path holds exactly the journal's post-image, it restores the
originals, removes the created paths, re-hashes, and only then reports
``review_workspace_restored_after_interrupted_correction``. A missing or
corrupt journal, a post-image mismatch, or any path holding bytes that are
neither the pre- nor the post-image stays ``review_workspace_hash_mismatch``
(fail closed).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

SCHEMA_ID = "aiworkhub.correction_journal.v1"
JOURNAL_DIRNAME = "correction-journals"
# Bound on the encoded journal, checked when written and again when read.
MAX_CORRECTION_JOURNAL_BYTES = 96 * 1024 * 1024
RESTORED_REASON = "review_workspace_restored_after_interrupted_correction"
MISMATCH_REASON = "review_workspace_hash_mismatch"
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class CorrectionJournalError(ValueError):
    """A named refusal to write or trust a correction journal."""


def journal_path(process_dir: Path | str, request_id: str) -> Path:
    """The one journal location for ``request_id``; an unsafe id is refused."""
    rid = str(request_id or "")
    if not _REQUEST_ID.fullmatch(rid) or ".." in rid:
        raise CorrectionJournalError("correction_journal_request_id_invalid")
    return Path(process_dir) / JOURNAL_DIRNAME / f"{rid}.json"


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _safe_relative(raw: object) -> str:
    """``raw`` as a worktree-relative path key, refusing anything that escapes."""
    text = str(raw or "")
    parts = text.replace("\\", "/").split("/")
    if not text or Path(text).is_absolute() or Path(text).drive or any(
        part in {"", ".", ".."} for part in parts
    ):
        raise CorrectionJournalError("correction_journal_path_invalid")
    return text


def _inside(root: Path, target: Path) -> bool:
    """True when the nearest existing ancestor of ``target`` resolves inside ``root``."""
    parent = target.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    return parent.resolve().is_relative_to(root.resolve())


def _hashes(root: Path, paths: list[str]) -> dict[str, str | None]:
    """The verification's own hash rule (``None`` for absent or a link)."""
    from .process_launcher_acceptance import changed_path_hashes

    return dict(changed_path_hashes(SimpleNamespace(path=root), paths))  # type: ignore[arg-type]


def _replace_file_whole(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` via a same-directory temp file and ``atomic_replace``.

    A killed process (the hazard this module exists for) never leaves a torn
    journal or a torn restored file: the destination is replaced whole.
    """
    from .platform_io import atomic_replace

    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_bytes(data)
        atomic_replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def write_journal(
    process_dir: Path | str,
    request_id: str,
    root: Path | str,
    *,
    paths: Iterable[str],
    created_paths: Iterable[str],
    deleted_paths: Iterable[str],
    corrected_texts: Mapping[str, str],
    originals: Mapping[str, bytes],
) -> Path:
    """Persist the correction journal for ``request_id`` and return its path.

    Must run before the first corrected byte is written. A path seeding
    created (``originals.is_seeded``) or one the correction creates has no
    pre-image (restore removes it); an amended outside path's pre-image is the
    canonical bytes already in ``originals``; any other path's pre-image is
    what the worktree holds now. Directories that seeding made, and the ones
    a created path will need, are listed in ``created`` in creation order.
    """
    base = Path(root)
    target_file = journal_path(process_dir, request_id)
    is_seeded = getattr(originals, "is_seeded", None)
    created_set = {str(path) for path in created_paths}
    deleted = [str(path) for path in deleted_paths]
    created: list[str] = []
    for seeded in list(getattr(originals, "created", ()) or ()):
        try:
            created.append(Path(seeded).relative_to(base).as_posix())
        except ValueError as exc:
            raise CorrectionJournalError("correction_journal_path_invalid") from exc
    entries: dict[str, dict[str, Any]] = {}
    for raw in dict.fromkeys([*(str(path) for path in paths), *deleted]):
        relative = _safe_relative(raw)
        target = base / relative
        if not _inside(base, target):
            raise CorrectionJournalError("correction_journal_path_invalid")
        pre: bytes | None
        if (is_seeded is not None and is_seeded(target)) or relative in created_set:
            pre = None
        elif relative in originals:
            pre = bytes(originals[relative])
        elif target.is_file() and not target.is_symlink():
            pre = target.read_bytes()
        else:
            pre = None
        if relative in deleted:
            post = None
        else:
            text = corrected_texts.get(relative)
            if text is None:
                raise CorrectionJournalError("correction_journal_post_image_missing")
            post = _sha(text.encode("utf-8"))
        if relative in created_set:
            missing: list[Path] = []
            parent = target.parent
            while not parent.exists() and parent != base:
                missing.append(parent)
                parent = parent.parent
            created.extend(path.relative_to(base).as_posix() for path in reversed(missing))
        entries[relative] = {
            "pre_b64": None if pre is None else base64.b64encode(pre).decode("ascii"),
            "pre_sha256": None if pre is None else _sha(pre),
            "post_sha256": post,
        }
    data = json.dumps(
        {
            "schema_id": SCHEMA_ID,
            "request_id": str(request_id),
            "workspace": str(base),
            "entries": entries,
            "created": list(dict.fromkeys(created)),
        },
        sort_keys=True,
    ).encode("utf-8")
    if len(data) > MAX_CORRECTION_JOURNAL_BYTES:
        raise CorrectionJournalError(
            f"correction_journal_too_large:{len(data)}>{MAX_CORRECTION_JOURNAL_BYTES}"
        )
    _replace_file_whole(target_file, data)
    return target_file


def discard_journal(path: Path | None) -> bool:
    """Delete one journal; a failure is named on stderr, never dropped silently."""
    if path is None:
        return True
    try:
        Path(path).unlink(missing_ok=True)
    except OSError as exc:
        print(
            f"aiworkhub correction_journal_discard_failed:{type(exc).__name__}:{path}",
            file=sys.stderr,
        )
        return False
    return True


def discard_request_journal(process_dir: Path | str, request_id: str) -> bool:
    """Best effort: drop ``request_id``'s journal once its retained worktree is released.

    Never raises, so retention GC cannot fail a pass on it. An unlink failure
    is named on stderr by :func:`discard_journal`; an id :func:`journal_path`
    refuses can never have had a journal written, so there is nothing to drop.
    """
    try:
        path = journal_path(process_dir, request_id)
    except CorrectionJournalError:
        return True
    return discard_journal(path)


def _optional_sha(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise CorrectionJournalError("correction_journal_corrupt")
    return value


def _load(
    path: Path, request_id: str, root: Path
) -> tuple[dict[str, tuple[bytes | None, str | None, str | None]], list[str]] | None:
    """The verified journal for ``request_id`` at ``root``, or ``None`` when absent."""
    if path.is_symlink() or not path.is_file():
        return None
    if path.stat().st_size > MAX_CORRECTION_JOURNAL_BYTES:
        raise CorrectionJournalError("correction_journal_too_large")
    payload = json.loads(path.read_bytes().decode("utf-8"))
    if (
        not isinstance(payload, dict)
        or payload.get("schema_id") != SCHEMA_ID
        or payload.get("request_id") != request_id
        or not isinstance(payload.get("entries"), dict)
        or not isinstance(payload.get("created"), list)
        or Path(str(payload.get("workspace") or "")).resolve() != root.resolve()
    ):
        raise CorrectionJournalError("correction_journal_corrupt")
    entries: dict[str, tuple[bytes | None, str | None, str | None]] = {}
    for raw, entry in payload["entries"].items():
        relative = _safe_relative(raw)
        if not isinstance(entry, dict) or not _inside(root, root / relative):
            raise CorrectionJournalError("correction_journal_corrupt")
        pre_sha = _optional_sha(entry.get("pre_sha256"))
        encoded = entry.get("pre_b64")
        pre = None if encoded is None else base64.b64decode(str(encoded), validate=True)
        if (pre is None) != (pre_sha is None) or (pre is not None and _sha(pre) != pre_sha):
            raise CorrectionJournalError("correction_journal_corrupt")
        entries[relative] = (pre, pre_sha, _optional_sha(entry.get("post_sha256")))
    created = [_safe_relative(raw) for raw in payload["created"]]
    # A created path is unlinked on restore: one whose parent resolves outside
    # the worktree (a junction or symlink) is refused like a corrupt entry.
    if any(not _inside(root, root / relative) for relative in created):
        raise CorrectionJournalError("correction_journal_corrupt")
    return entries, created


def _restore(
    path: Path,
    request_id: str,
    root: Path,
    stored: Mapping[str, Any],
    observed: Mapping[str, Any],
) -> bool:
    journal = _load(path, request_id, root)
    if journal is None:
        return False
    entries, created = journal
    differing = [key for key in stored if observed.get(key) != stored.get(key)]
    if not differing:
        return False
    for key in differing:
        entry = entries.get(str(key))
        # Only the interrupted correction's own post-image, over the sealed
        # pre-image, is restorable; anything else is tampering.
        if entry is None or observed.get(key) != entry[2] or stored.get(key) != entry[1]:
            return False
    current = _hashes(root, list(entries))
    if any(current.get(key) not in {pre_sha, post} for key, (_, pre_sha, post) in entries.items()):
        return False
    for key, (pre, pre_sha, _post) in entries.items():
        target = root / key
        if current.get(key) == pre_sha:
            continue
        if pre is None:
            target.unlink(missing_ok=True)
        else:
            _replace_file_whole(target, pre)
    from .manager_card_amend import remove_created_paths

    if remove_created_paths([root / relative for relative in created]):
        return False
    if _hashes(root, [str(key) for key in stored]) != dict(stored):
        return False
    discard_journal(path)
    return True


def recover_interrupted_correction(
    process_dir: Path | str,
    request_id: str,
    root: Path | str,
    stored: Mapping[str, Any],
    observed: Mapping[str, Any],
) -> tuple[bool, str]:
    """The review-workspace verdict once observed hashes differ from the sealed ones."""
    try:
        restored = _restore(
            journal_path(process_dir, request_id), str(request_id), Path(root), stored, observed
        )
    except (OSError, ValueError, TypeError, KeyError):
        return False, MISMATCH_REASON
    return (True, RESTORED_REASON) if restored else (False, MISMATCH_REASON)
