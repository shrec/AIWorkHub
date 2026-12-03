"""The manager-correction unified-diff applier (NF-2026-01436, NF-2026-01104).

Moved out of ``process_launcher_accept_review`` so that module does not grow
past its size ratchet; it re-imports every name here, so callers keep reading
them from either module and see the one definition.

A correction is a unified diff applied ON TOP of the sealed candidate. It may
modify a candidate file (the original contract, unchanged), and since
NF-2026-01104 it may also:

* create a new file (``--- /dev/null``) inside the card's own
  ``allowed_writes`` that neither the candidate nor the canonical repo holds;
  its preimage is the empty byte string, so its candidate digest is
  ``sha256(b"")`` and the patch must add every line; and
* delete a candidate file (``+++ /dev/null``), whose hunks must remove every
  line of the sealed bytes; validation additionally requires
  ``confirm_destructive_change=true``. A confirmed deletion is promoted like
  any other path: promotion unlinks it in canonical and the receipt binds it
  to a ``None`` corrected digest (:func:`correction_identity`), which the
  ``task_engine`` receipt verifier reads as "canonical holds no file here".

Nothing here touches the filesystem except :func:`write_corrected_candidate`,
which the accept path calls only once every cheap refusal has cleared.
"""

from __future__ import annotations

import copy
import dataclasses
import fnmatch
import re
from pathlib import Path
from typing import Any, Callable, Mapping, MutableMapping, NamedTuple

__all__ = [
    "CREATED_PATHS_KEY",
    "DELETED_PATHS_KEY",
    "MAX_MANAGER_CORRECTION_FILES",
    "MAX_MANAGER_CORRECTION_HUNKS",
    "MAX_MANAGER_CORRECTION_PATCH_BYTES",
    "MAX_MANAGER_CORRECTION_TARGET_BYTES",
    "CorrectedCandidate",
    "ManagerCorrectionError",
    "check_create_target",
    "correction_identity",
    "corrected_candidate_changes",
    "corrected_candidate_texts",
    "in_allowed_writes",
    "receipt_with_correction",
    "unsealed_correction_paths",
    "widen_workspace_for_created",
    "write_corrected_candidate",
]

# Bounded inputs: a correction is a small repair of an already-reviewed
# candidate, never a second candidate. Each cap refuses by name instead of
# reading further.
MAX_MANAGER_CORRECTION_PATCH_BYTES = 256 * 1024
MAX_MANAGER_CORRECTION_FILES = 16
MAX_MANAGER_CORRECTION_HUNKS = 256
MAX_MANAGER_CORRECTION_TARGET_BYTES = 4 * 1024 * 1024

# The validated correction record's keys for the two non-modify operations.
CREATED_PATHS_KEY = "created_paths"
DELETED_PATHS_KEY = "deleted_paths"

_MANAGER_CORRECTION_HUNK = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@"
)

# The non-content header lines a ``git diff`` preamble may carry before the
# ``---``/``+++`` pair. Anything else outside a hunk is unparsable, not noise.
_MANAGER_CORRECTION_PREAMBLE = (
    "diff ",
    "index ",
    "old mode ",
    "new mode ",
    "similarity ",
    "dissimilarity ",
    "rename ",
    "copy ",
)
# Accepted only when create/delete is admitted, so the modify-only applier
# still refuses them ``patch_unparsable`` exactly as before NF-2026-01104.
_CREATE_DELETE_PREAMBLE = _MANAGER_CORRECTION_PREAMBLE + (
    "new file mode ",
    "deleted file mode ",
)

_DEV_NULL = "/dev/null"


class ManagerCorrectionError(Exception):
    """One named reason a manager correction is refused.

    Carries a reason token only -- never patch text, file content or a digest --
    so the message can be returned to the caller verbatim.
    """


class CorrectedCandidate(NamedTuple):
    """What one correction patch does: corrected texts, plus created/deleted paths.

    ``texts`` holds the full corrected text of every modified AND created path;
    a deleted path is never in it. ``created`` and ``deleted`` are sorted.
    """

    texts: dict[str, str]
    created: tuple[str, ...]
    deleted: tuple[str, ...]


def _manager_correction_path(raw: str, *, dev_null_ok: bool = False) -> str | None:
    """The repo-relative path one diff header names, or a named refusal.

    ``/dev/null`` is ``None`` only when ``dev_null_ok``; otherwise it refuses
    ``patch_file_create_or_delete_unsupported`` exactly as before NF-2026-01104.
    """
    candidate = raw.split("\t", 1)[0].strip()
    if candidate in ("", _DEV_NULL):
        if candidate == _DEV_NULL and dev_null_ok:
            return None
        raise ManagerCorrectionError("patch_file_create_or_delete_unsupported")
    for prefix in ("a/", "b/"):
        if candidate.startswith(prefix):
            candidate = candidate[len(prefix):]
            break
    normalized = candidate.replace("\\", "/")
    if (
        not normalized
        or normalized.startswith("/")
        or not {"", ".", ".."}.isdisjoint(normalized.split("/"))
        or "\x00" in normalized
        or any(char in normalized for char in "*?[")
        or ":" in normalized
    ):
        raise ManagerCorrectionError("patch_path_invalid")
    return normalized


def _apply(
    patch: str,
    read_text: Callable[[str], str],
    read_created: Callable[[str], str] | None,
) -> CorrectedCandidate:
    """The one strict applier; ``read_created is None`` refuses create/delete."""
    if not isinstance(patch, str) or not patch.strip():
        raise ManagerCorrectionError("patch_empty")
    if len(patch.encode("utf-8")) > MAX_MANAGER_CORRECTION_PATCH_BYTES:
        raise ManagerCorrectionError("patch_too_large")
    allow_create_delete = read_created is not None
    preamble = (
        _CREATE_DELETE_PREAMBLE if allow_create_delete else _MANAGER_CORRECTION_PREAMBLE
    )
    lines = patch.replace("\r\n", "\n").split("\n")
    corrected: dict[str, str] = {}
    created: list[str] = []
    deleted: list[str] = []
    hunks = 0
    index = 0
    while index < len(lines):
        header = lines[index]
        if not header.startswith("--- "):
            if header.strip() and not header.startswith(preamble):
                raise ManagerCorrectionError("patch_unparsable")
            index += 1
            continue
        if index + 1 >= len(lines) or not lines[index + 1].startswith("+++ "):
            raise ManagerCorrectionError("patch_unparsable")
        old_path = _manager_correction_path(header[4:], dev_null_ok=allow_create_delete)
        new_path = _manager_correction_path(
            lines[index + 1][4:], dev_null_ok=allow_create_delete
        )
        if old_path is None and new_path is None:
            raise ManagerCorrectionError("patch_path_invalid")
        if old_path is not None and new_path is not None and old_path != new_path:
            raise ManagerCorrectionError("patch_rename_unsupported")
        creating = old_path is None
        deleting = new_path is None
        path = str(new_path if new_path is not None else old_path)
        if path in corrected or path in deleted:
            raise ManagerCorrectionError("patch_duplicate_file")
        if len(corrected) + len(deleted) >= MAX_MANAGER_CORRECTION_FILES:
            raise ManagerCorrectionError("patch_too_many_files")
        index += 2
        if creating and read_created is not None:
            preimage = read_created(path)
        else:
            preimage = read_text(path)
        # Splitting on "\n" keeps a CRLF file's "\r" on each line, so the
        # unchanged lines are re-emitted byte-for-byte below.
        crlf = "\r\n" in preimage
        source = preimage.split("\n")
        trailing_newline = bool(source) and source[-1] == ""
        if trailing_newline:
            source = source[:-1]
        out: list[str] = []
        cursor = 0
        saw_hunk = False
        while index < len(lines):
            match = _MANAGER_CORRECTION_HUNK.match(lines[index])
            if match is None:
                break
            saw_hunk = True
            hunks += 1
            if hunks > MAX_MANAGER_CORRECTION_HUNKS:
                raise ManagerCorrectionError("patch_too_many_hunks")
            old_start = int(match.group(1))
            old_count = 1 if match.group(2) is None else int(match.group(2))
            new_count = 1 if match.group(4) is None else int(match.group(4))
            # An insertion-only hunk states the line BEFORE the insertion point;
            # every other hunk states its own first line, 1-indexed.
            start = old_start - 1 if old_count else old_start
            if start < cursor or start + old_count > len(source):
                raise ManagerCorrectionError("patch_hunk_out_of_range")
            out.extend(source[cursor:start])
            cursor = start
            index += 1
            taken_old = 0
            taken_new = 0
            while taken_old < old_count or taken_new < new_count:
                if index >= len(lines):
                    raise ManagerCorrectionError("patch_hunk_truncated")
                body = lines[index]
                index += 1
                if body.startswith("\\"):
                    raise ManagerCorrectionError(
                        "patch_no_newline_marker_unsupported"
                    )
                # A trimmed empty context line is the one accepted shorthand:
                # the declared counts, not the line shape, end the hunk.
                kind = body[:1] if body else " "
                text = body[1:] if body else ""
                if kind == "+":
                    taken_new += 1
                    # An added line takes the FILE's line-ending style, not
                    # the patch's: a CRLF file stays CRLF throughout.
                    out.append(text.removesuffix("\r") + ("\r" if crlf else ""))
                    continue
                if kind not in (" ", "-"):
                    raise ManagerCorrectionError("patch_unparsable")
                # Exactly one trailing "\r" is the only tolerated difference;
                # anything wider (whitespace, content) is still a mismatch.
                if taken_old >= old_count or (
                    source[cursor].removesuffix("\r") != text.removesuffix("\r")
                ):
                    raise ManagerCorrectionError("patch_context_mismatch")
                original = source[cursor]
                taken_old += 1
                cursor += 1
                if kind == " ":
                    taken_new += 1
                    out.append(original)
        if not saw_hunk:
            raise ManagerCorrectionError("patch_no_hunks")
        if deleting:
            # A deletion is stated line by line: every sealed line removed and
            # nothing kept or added, or it is not the file the reviewer read.
            if out or cursor != len(source):
                raise ManagerCorrectionError(f"patch_delete_incomplete:{path}"[:200])
            deleted.append(path)
            continue
        out.extend(source[cursor:])
        corrected[path] = "\n".join(out) + ("\n" if trailing_newline else "")
        if creating:
            created.append(path)
    if not corrected and not deleted:
        raise ManagerCorrectionError("patch_no_file_headers")
    return CorrectedCandidate(corrected, tuple(sorted(created)), tuple(sorted(deleted)))


def corrected_candidate_texts(patch: str, read_text: Any) -> dict[str, str]:
    """Apply one unified diff to the sealed candidate, strictly.

    ``read_text(relative)`` supplies the preimage for each path the patch names
    and may itself raise :class:`ManagerCorrectionError`. Every hunk must land
    at the line its own header states and its context and deleted lines must
    match the preimage exactly: there is no fuzz, no offset search and no
    partial application. A patch that does not parse, names a path twice,
    creates or deletes a file, renames one, or disagrees with a single byte of
    the candidate raises and NOTHING is written anywhere -- this function
    returns the corrected text and never touches the filesystem itself.

    Lines are split on ``\\n``; context and deleted lines match the preimage
    ignoring exactly one trailing ``\\r`` on either side, so a CRLF file takes
    an LF patch and vice versa (NF-2026-01116). The result keeps the file's own
    line-ending style: unchanged lines are re-emitted byte-for-byte and added
    lines take ``\\r\\n`` when the preimage uses it. Any other difference still
    refuses ``patch_context_mismatch``. A ``\\ No newline at end of file`` marker
    refuses by name rather than being guessed at.

    This is the modify-only contract; :func:`corrected_candidate_changes` is
    the same applier with file creation and deletion admitted.
    """
    return _apply(patch, read_text, None).texts


def corrected_candidate_changes(
    patch: str,
    read_text: Callable[[str], str],
    *,
    read_created: Callable[[str], str],
) -> CorrectedCandidate:
    """:func:`corrected_candidate_texts` with create and delete entries (NF-2026-01104).

    ``read_created(relative)`` is called for every ``--- /dev/null`` entry
    BEFORE its hunks are read; it decides whether that path may be created
    (raising :class:`ManagerCorrectionError` by name otherwise) and returns
    its preimage, the empty string. A ``+++ /dev/null`` entry reads its
    preimage through ``read_text`` and must remove every line of it, or it
    refuses ``patch_delete_incomplete:<path>``. Modify entries behave exactly
    as in :func:`corrected_candidate_texts`.
    """
    return _apply(patch, read_text, read_created)


def in_allowed_writes(relative: str, patterns: list[str]) -> bool:
    """The one correction-scope predicate: an exact path or an fnmatch pattern."""
    return any(
        relative == pattern or fnmatch.fnmatchcase(relative, pattern)
        for pattern in patterns
    )


def check_create_target(
    relative: str,
    *,
    allowed_writes: list[str],
    in_candidate: set[str],
    workspace_root: Path,
    repo_root: Path,
) -> None:
    """Refuse by name unless ``relative`` may be CREATED by a correction.

    The path must match the card's own ``allowed_writes`` (an
    ``allowed_writes_amendment`` admits existing canonical files only), must
    not be a candidate path, must be contained in both the accept worktree and
    the canonical repo with no link on the way, and must exist in neither:
    a "creation" over existing bytes would silently replace them.
    """
    if not in_allowed_writes(relative, allowed_writes):
        raise ManagerCorrectionError(f"path_outside_allowed_writes:{relative}"[:200])
    if relative in in_candidate:
        raise ManagerCorrectionError(f"patch_create_target_exists:{relative}"[:200])
    from . import manager_card_amend

    for root in (Path(workspace_root), Path(repo_root)):
        if manager_card_amend.amended_path_outside_workspace(relative, root):
            raise ManagerCorrectionError(
                f"patch_create_path_outside_workspace:{relative}"[:200]
            )
        target = root / relative
        if target.exists() or target.is_symlink():
            raise ManagerCorrectionError(f"patch_create_target_exists:{relative}"[:200])


def unsealed_correction_paths(record: Mapping[str, Any] | None) -> list[str]:
    """Corrected paths the sealed candidate never held: amended plus created.

    Both enter promotion scope and the receipt's ``amended_paths`` the same
    way; without a created path this is exactly ``paths_outside_candidate``.
    """
    record = record or {}
    paths = [str(value) for value in (record.get("paths_outside_candidate") or ())]
    for value in record.get(CREATED_PATHS_KEY) or ():
        if str(value) not in paths:
            paths.append(str(value))
    return paths


def write_corrected_candidate(
    root: Path,
    record: Mapping[str, Any],
    corrected_texts: Mapping[str, str],
    originals: MutableMapping[str, bytes],
) -> None:
    """Write one validated correction's created and deleted paths at ``root``.

    A modified path is NOT written here: ``accept_review`` keeps the original
    pre-NF-2026-01104 overwrite loop for it inline (byte-identical behaviour),
    so this helper skips every path not in ``created_paths``. A created path is
    written with an exclusive create, and every directory and file it makes is
    appended to ``originals.created`` so a non-promoting exit removes them
    (``CorrectionOriginals.remove_seeded``). A deleted path keeps its bytes in
    ``originals`` and is unlinked, so the same restore writes it back.
    """
    base = Path(root)
    created = set(record.get(CREATED_PATHS_KEY) or ())
    seeded = getattr(originals, "created", None)
    for relative in record["paths"]:
        target_path = base / relative
        if relative not in created:
            continue
        missing: list[Path] = []
        parent = target_path.parent
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        # The nearest existing ancestor must resolve inside root, so a link
        # planted on an intermediate directory after validation is refused.
        if not parent.resolve().is_relative_to(base.resolve()):
            raise ManagerCorrectionError("patch_path_invalid")
        for directory in reversed(missing):
            directory.mkdir()
            if seeded is not None:
                seeded.append(directory)
        # Exclusive create: the final component is never followed through a link.
        with target_path.open("xb") as handle:
            if seeded is not None:
                seeded.append(target_path)
            handle.write(corrected_texts[relative].encode("utf-8"))
    for relative in record.get(DELETED_PATHS_KEY) or ():
        target_path = base / relative
        # Same rule as a create: a link planted on an intermediate directory
        # after validation must not let the read and unlink leave root.
        if not target_path.parent.resolve().is_relative_to(base.resolve()):
            raise ManagerCorrectionError("patch_path_invalid")
        originals[relative] = target_path.read_bytes()
        target_path.unlink()


def widen_workspace_for_created(workspace: Any, record: Mapping[str, Any]) -> Any:
    """The accept workspace with every created path inside its promotion scope.

    A created path was validated against the card's own ``allowed_writes``, but
    the workspace scope was fixed at launch. Its parent baseline needs no entry:
    an absent key already reads as "absent in canonical", which is what
    promotion's concurrent-edit guard must see. Unchanged without a creation.
    """
    created = [str(path) for path in (record.get(CREATED_PATHS_KEY) or ())]
    if not created:
        return workspace
    writes = tuple(dict.fromkeys([*getattr(workspace, "allowed_writes", ()), *created]))
    if dataclasses.is_dataclass(workspace) and not isinstance(workspace, type):
        return dataclasses.replace(workspace, allowed_writes=writes)
    widened = copy.copy(workspace)
    widened.allowed_writes = writes
    return widened


# Stands in for a deleted path's ``None`` corrected digest while the owner
# identity check runs; never a hex digest, so it can match nothing else.
_DELETED_DIGEST_MARKER = "deleted"


def correction_identity(
    identity_fn: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
    record: Mapping[str, Any],
    landed: Mapping[str, Any],
) -> dict[str, Any]:
    """The owner receipt identity of a correction that may delete paths.

    ``identity_fn`` is ``process_launcher_acceptance._correction_identity``,
    which stringifies every digest and so cannot express a removed path. Each
    deleted path is projected through it with one marker standing in for its
    ``None`` corrected digest, and the landed side carries that marker only
    when the path is present in ``landed`` AND absent there (``None``): a
    deleted path whose bytes still landed fails the owner check exactly as a
    stale corrected path does. The identity then names ``None`` again.
    Without a deletion this is ``identity_fn(record, landed)`` unchanged.
    """
    deleted = [str(path) for path in (record.get(DELETED_PATHS_KEY) or ())]
    if not deleted:
        return identity_fn(dict(record), dict(landed))
    corrected = dict(record.get("corrected_path_hashes") or {})
    projected = dict(landed)
    for relative in deleted:
        corrected[relative] = _DELETED_DIGEST_MARKER
        if relative in projected and projected[relative] is None:
            projected[relative] = _DELETED_DIGEST_MARKER
    identity = identity_fn({**record, "corrected_path_hashes": corrected}, projected)
    identity["corrected_path_hashes"] = {
        **identity["corrected_path_hashes"],
        **{relative: None for relative in deleted},
    }
    return identity


def receipt_with_correction(
    receipt: Mapping[str, Any],
    record: Mapping[str, Any],
    identity_fn: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """``receipt`` (built without ``manager_correction``) carrying one, re-signed.

    For a correction that deletes a path: the identity is checked against the
    digests that actually landed (a merged path against the bytes its merge
    consumed, as the owner builder does) and ``receipt_id`` is re-derived.
    """
    from . import task_engine

    merge = receipt.get("promotion_merge")
    landed = {
        **dict(receipt.get("changed_path_hashes") or {}),
        **dict((merge or {}).get("candidate_path_hashes") or {}),
    }
    unsigned = {key: value for key, value in receipt.items() if key != "receipt_id"}
    unsigned["manager_correction"] = correction_identity(identity_fn, record, landed)
    return {
        **unsigned,
        "receipt_id": "sha256:" + task_engine._canonical_json_hash(unsigned),
    }
