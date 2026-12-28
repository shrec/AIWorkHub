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
which the accept path calls only once every cheap refusal has cleared, the
NF-2026-02819 dry run (:func:`dry_run_correction`), which writes only its
own copy under ``.aiworkhub/runtime/correction_dry_runs`` and removes it, and
the NF-2026-03221 editable copy (:func:`open_workspace`), which writes only
under ``.aiworkhub/runtime/corrections/<request_id>``.
"""

from __future__ import annotations

import copy
import dataclasses
import difflib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Mapping, MutableMapping, NamedTuple, Sequence

from .platform_io import atomic_replace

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
    "resolve_patch_path",
    "unsealed_correction_paths",
    "widen_workspace_for_created",
    "write_corrected_candidate",
]

# Bounded inputs: a correction is a small repair of an already-reviewed
# candidate, never a second candidate. Each cap refuses by name, with the cap,
# instead of reading further. A patch_path file never enters a model context,
# so its byte cap only bounds the parse (a hosted 266 KB repair was refused).
MAX_MANAGER_CORRECTION_PATCH_BYTES = 1024 * 1024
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
        raise ManagerCorrectionError(f"patch_too_large:max_bytes={MAX_MANAGER_CORRECTION_PATCH_BYTES}")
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
            raise ManagerCorrectionError(f"patch_too_many_files:max={MAX_MANAGER_CORRECTION_FILES}")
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
                raise ManagerCorrectionError(f"patch_too_many_hunks:max={MAX_MANAGER_CORRECTION_HUNKS}")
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


# ---- NF-2026-02819: aiworkhub_manager_correction_prepare -----------------------
#
# The manager builds a correction from line-range edits instead of a hand-made
# diff. Each range is read from the sealed candidate frame accept itself reads,
# all edits compose into ONE unified diff, and that diff is re-applied by this
# module's own strict applier before it is returned, so it is byte-exactly what
# ``accept_review(manager_correction=...)`` applies.

CORRECTION_PREPARE_SCHEMA_ID = "aiworkhub.manager_correction_prepare.v1"
CORRECTION_DRY_RUNS_RELATIVE = Path(".aiworkhub") / "runtime" / "correction_dry_runs"
# Bounds of the dry-run copy and of what one validation row reports back.
MAX_DRY_RUN_COPY_FILES = 200_000
_DRY_RUN_TAIL_CHARS = 2000
_DRY_RUN_FAILED_TESTS = 20
_DRY_RUN_GIT_TIMEOUT_SECONDS = 120
_RUNTIME_PREFIX = ".aiworkhub/runtime/"
_EDIT_FIELDS = frozenset(
    {"path", "start", "end", "replacement", "expected_first_line", "expected_last_line"}
)
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class SealedFrame(NamedTuple):
    """Where each correction preimage is read: accept's own frame.

    ``changed`` is the sealed candidate set (``sealed_correction_candidate``).
    A path in it is read from ``sealed_root`` (the retained worker worktree),
    any other path from ``repo_root`` (canonical), exactly as accept's
    ``validate_manager_correction`` reads it.
    """

    repo_root: Path
    sealed_root: Path
    changed: frozenset[str]


class _Edit(NamedTuple):
    index: int
    start: int
    end: int
    lines: list[str]
    first: str | None
    last: str | None


def _text_lines(text: str) -> list[str]:
    """``text`` split the way :func:`_apply` splits a preimage (no final ``""``)."""
    return text.removesuffix("\n").split("\n") if text else []


def _edit_path(index: int, raw: Any) -> str:
    if not isinstance(raw, str) or any(char in raw for char in "\t\r\n"):
        raise ManagerCorrectionError(f"edit_path_invalid:{index}")
    # ``b/`` is the one prefix the applier strips, so a path that itself starts
    # with ``a/`` or ``b/`` comes back unchanged; every other rule is the header's.
    return str(_manager_correction_path(f"b/{raw}"))


def _parse_edit(index: int, edit: Any) -> tuple[str, _Edit]:
    if not isinstance(edit, Mapping):
        raise ManagerCorrectionError(f"edit_invalid:{index}")
    unknown = sorted(set(edit) - _EDIT_FIELDS)
    if unknown:
        raise ManagerCorrectionError(f"edit_unknown_field:{index}:{unknown[0]}"[:200])
    relative = _edit_path(index, edit.get("path"))
    start, end = edit.get("start"), edit.get("end")
    if any(isinstance(value, bool) or not isinstance(value, int) for value in (start, end)):
        raise ManagerCorrectionError(f"edit_range_invalid:{index}")
    replacement = edit.get("replacement")
    if not isinstance(replacement, str):
        raise ManagerCorrectionError(f"edit_replacement_invalid:{index}")
    first, last = edit.get("expected_first_line"), edit.get("expected_last_line")
    if any(value is not None and not isinstance(value, str) for value in (first, last)):
        raise ManagerCorrectionError(f"edit_anchor_invalid:{index}")
    lines = _text_lines(replacement.replace("\r\n", "\n"))
    return relative, _Edit(index, int(str(start)), int(str(end)), lines, first, last)


def _frame_root(frame: SealedFrame, relative: str) -> Path:
    """Where accept reads ``relative``: the sealed worktree, else canonical."""
    return frame.sealed_root if relative in frame.changed else frame.repo_root


def _frame_text(frame: SealedFrame, relative: str) -> str | None:
    """The LF text accept anchors ``relative`` on; ``None`` when absent in its frame.

    Same refusals as accept's ``_read_candidate``: a link or non-file, a file
    over the target cap, undecodable bytes, mixed line endings. A uniform-CRLF
    file is matched LF-normalised, as accept matches it.
    """
    root = _frame_root(frame, relative)
    source = root / relative
    if not source.parent.resolve().is_relative_to(Path(root).resolve()):
        raise ManagerCorrectionError(f"patch_path_invalid:{relative}"[:200])
    if source.is_symlink():
        raise ManagerCorrectionError(f"patch_target_missing:{relative}"[:200])
    if not source.exists():
        return None
    if not source.is_file():
        raise ManagerCorrectionError(f"patch_target_missing:{relative}"[:200])
    if source.stat().st_size > MAX_MANAGER_CORRECTION_TARGET_BYTES:
        raise ManagerCorrectionError(f"patch_target_too_large:{relative}"[:200])
    try:
        text = source.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ManagerCorrectionError(f"patch_target_unreadable:{relative}"[:200]) from exc
    if "\r\n" in text:
        if text.count("\r\n") != text.count("\n"):
            raise ManagerCorrectionError(f"patch_target_line_endings_mixed:{relative}"[:200])
        text = text.replace("\r\n", "\n")
    return text


def _created_section(
    frame: SealedFrame, relative: str, group: list[_Edit], allowed_writes: Sequence[str]
) -> list[str]:
    """The ``/dev/null`` entry of a path absent in both frames: ``start = end = 0``."""
    edit = group[0]
    if len(group) != 1 or edit.start != 0 or edit.end != 0:
        raise ManagerCorrectionError(f"patch_target_missing:{relative}"[:200])
    if edit.first is not None or edit.last is not None:
        raise ManagerCorrectionError(f"edit_anchor_on_created_file:{relative}"[:200])
    if not edit.lines:
        raise ManagerCorrectionError(f"edit_create_empty:{relative}"[:200])
    check_create_target(
        relative,
        allowed_writes=list(allowed_writes),
        in_candidate=set(frame.changed),
        workspace_root=frame.sealed_root,
        repo_root=frame.repo_root,
    )
    return [
        f"--- {_DEV_NULL}",
        f"+++ b/{relative}",
        f"@@ -0,0 +1,{len(edit.lines)} @@",
        *(f"+{line}" for line in edit.lines),
    ]


def _modified_section(relative: str, text: str, group: list[_Edit]) -> tuple[list[str], str]:
    """One file's ``---``/``+++`` entry and its corrected LF text.

    Ranges are 1-based and inclusive and the anchors compare as
    ``scripts/manager_semantic_edit.py`` compares them (``semantic_edit``'s
    stripped line), but a range never moves: a mismatch refuses by name. Each
    edit is one zero-context hunk at the line it states; the applier places a
    hunk by its own ``-start``, so no context is needed.
    """
    from .semantic_edit import _anchor_text

    lines = _text_lines(text)
    section = [f"--- a/{relative}", f"+++ b/{relative}"]
    result: list[str] = []
    cursor = 0
    shift = 0
    previous: _Edit | None = None
    for edit in group:
        if not 1 <= edit.start <= edit.end <= len(lines):
            raise ManagerCorrectionError(
                f"edit_range_out_of_bounds:{relative}:{edit.start}-{edit.end}"
                f":lines={len(lines)}"[:200]
            )
        if previous is not None and edit.start <= previous.end:
            raise ManagerCorrectionError(
                f"edits_overlap:{relative}:{previous.start}-{previous.end}"
                f":{edit.start}-{edit.end}"[:200]
            )
        for anchor, number, side in ((edit.first, edit.start, "first"), (edit.last, edit.end, "last")):
            if anchor is not None and _anchor_text(lines[number - 1]) != _anchor_text(anchor):
                raise ManagerCorrectionError(
                    f"edit_expected_{side}_line_mismatch:{relative}:{number}"[:200]
                )
        old = lines[edit.start - 1:edit.end]
        new = edit.lines
        # A hunk that adds nothing states the new-side line BEFORE its position.
        new_start = edit.start + shift - (0 if new else 1)
        section.append(f"@@ -{edit.start},{len(old)} +{new_start},{len(new)} @@")
        section.extend(f"-{line}" for line in old)
        section.extend(f"+{line}" for line in new)
        result.extend(lines[cursor:edit.start - 1])
        result.extend(new)
        cursor = edit.end
        shift += len(new) - len(old)
        previous = edit
    result.extend(lines[cursor:])
    trailing = text == "" or text.endswith("\n")
    corrected = "\n".join(result) + ("\n" if trailing else "")
    if corrected == text:
        raise ManagerCorrectionError(f"patch_changes_nothing:{relative}"[:200])
    return section, corrected


def _self_checked(
    patch: str, preimages: Mapping[str, str], expected: Mapping[str, str], created: set[str]
) -> CorrectedCandidate:
    """Re-apply ``patch`` with the one strict applier; any difference refuses."""

    def _read(relative: str) -> str:
        if relative not in preimages:
            raise ManagerCorrectionError(f"patch_self_check_failed:{relative}"[:200])
        return preimages[relative]

    def _read_created(relative: str) -> str:
        if relative not in created:
            raise ManagerCorrectionError(f"patch_self_check_failed:{relative}"[:200])
        return ""

    changes = corrected_candidate_changes(patch, _read, read_created=_read_created)
    if changes.texts != dict(expected) or set(changes.created) != created or changes.deleted:
        raise ManagerCorrectionError("patch_self_check_failed")
    return changes


def build_correction_patch(
    frame: SealedFrame, edits: Any, *, allowed_writes: Sequence[str] = ()
) -> dict[str, Any]:
    """Compose line-range ``edits`` on the sealed frame into ONE verified patch.

    ``edits`` is a list of ``{path, start, end, replacement,
    expected_first_line?, expected_last_line?}``; ``replacement`` replaces the
    whole range (``""`` deletes it). A path absent in its frame is CREATED by
    one edit with ``start = end = 0``, under the card's own ``allowed_writes``
    (:func:`check_create_target`). Overlapping edits in one file, a range out
    of bounds or a mismatching anchor refuse by name; nothing is written. The
    diff is re-applied by :func:`corrected_candidate_changes` -- the
    :func:`corrected_candidate_texts` applier with creation admitted, which is
    what accept runs -- and must yield exactly the composed texts.
    """
    from .host_validation_stage import manager_correction_digest

    if not isinstance(edits, (list, tuple)) or not edits:
        raise ManagerCorrectionError("edits_empty")
    if len(edits) > MAX_MANAGER_CORRECTION_HUNKS:
        raise ManagerCorrectionError(f"patch_too_many_hunks:max={MAX_MANAGER_CORRECTION_HUNKS}")
    grouped: dict[str, list[_Edit]] = {}
    for index, raw in enumerate(edits):
        relative, edit = _parse_edit(index, raw)
        grouped.setdefault(relative, []).append(edit)
    if len(grouped) > MAX_MANAGER_CORRECTION_FILES:
        raise ManagerCorrectionError(f"patch_too_many_files:max={MAX_MANAGER_CORRECTION_FILES}")
    out: list[str] = []
    preimages: dict[str, str] = {}
    expected: dict[str, str] = {}
    created: set[str] = set()
    for relative in sorted(grouped):
        group = sorted(grouped[relative], key=lambda edit: (edit.start, edit.end))
        text = _frame_text(frame, relative)
        if text is None:
            out.extend(_created_section(frame, relative, group, allowed_writes))
            expected[relative] = "\n".join(group[0].lines) + "\n"
            created.add(relative)
            continue
        section, corrected = _modified_section(relative, text, group)
        out.extend(section)
        preimages[relative] = text
        expected[relative] = corrected
    patch = "\n".join(out) + "\n"
    if len(patch.encode("utf-8")) > MAX_MANAGER_CORRECTION_PATCH_BYTES:
        raise ManagerCorrectionError(f"patch_too_large:max_bytes={MAX_MANAGER_CORRECTION_PATCH_BYTES}")
    changes = _self_checked(patch, preimages, expected, created)
    paths = sorted(expected)
    return {
        "patch": patch,
        "patch_sha256": manager_correction_digest(patch),
        "paths": paths,
        "created": sorted(created),
        "deleted": list(changes.deleted),
        # Accept admits these only with an allowed_writes_amendment naming them.
        "paths_outside_candidate": [
            relative for relative in paths
            if relative not in frame.changed and relative not in created
        ],
    }


def sealed_frame(repo_root: Any, request_id: str, task_id: str) -> SealedFrame:
    """The retained worktree plus the sealed candidate set accept decides against."""
    from . import host_validation_stage, source_graph_diff
    from .process_launcher_accept_review import sealed_correction_candidate

    try:
        root, worktree, _head = source_graph_diff.registered_worktree(
            Path(repo_root), request_id
        )
    except (source_graph_diff.SourceGraphDiffError, OSError) as exc:
        raise ManagerCorrectionError(f"sealed_candidate_unavailable:{exc}"[:200]) from exc
    evidence = host_validation_stage._review_ready_evidence(root, task_id, request_id)
    if evidence is None:
        raise ManagerCorrectionError("sealed_candidate_evidence_missing")
    return SealedFrame(root, worktree, frozenset(sealed_correction_candidate(evidence)))


def _card_value(card: Mapping[str, Any], key: str) -> Any:
    if key in card:
        return card.get(key)
    nested = card.get("card")
    return nested.get(key) if isinstance(nested, Mapping) else None


def _card_strings(card: Mapping[str, Any], key: str) -> list[str]:
    raw = _card_value(card, key)
    return [value for value in raw if isinstance(value, str)] if isinstance(raw, (list, tuple)) else []


def prepare_manager_correction(
    repo_root: Any,
    request_id: str,
    edits: Any = None,
    *,
    run_validation: bool = False,
    task_id: str = "",
    runner: Callable[[Sequence[str], Path], Mapping[str, Any]] | None = None,
    workspace: str = "",
    include_patch: bool = False,
) -> dict[str, Any]:
    """``aiworkhub_manager_correction_prepare``: the patch, and optionally its dry run.

    ``workspace=""`` builds the patch from line ``edits`` and replies ``{ok,
    patch, patch_sha256, paths, created, deleted, paths_outside_candidate}``.
    ``open`` makes an editable copy, ``patch`` turns the edits made in it into
    ONE patch stored as a file (reply: ``patch_path`` and a ready
    ``manager_correction``; the text only with ``include_patch``), ``discard``
    deletes the copy. ``run_validation`` adds ``validation``
    (:func:`dry_run_correction`). A refusal is ``{ok: false, error: <reason>}``.
    """
    from . import host_validation_stage

    base: dict[str, Any] = {"schema_id": CORRECTION_PREPARE_SCHEMA_ID, "request_id": request_id}
    try:
        if workspace not in _WORKSPACE_MODES:
            raise ManagerCorrectionError("workspace_invalid")
        if workspace and edits:
            raise ManagerCorrectionError("edits_with_workspace")
        if workspace == "discard":
            return {**base, "ok": True, **discard_workspace(repo_root, request_id)}
        if not isinstance(task_id, str) or not task_id:
            raise ManagerCorrectionError("task_id_unknown")
        frame = sealed_frame(repo_root, request_id, task_id)
        card = host_validation_stage.task_card(frame.repo_root, task_id)
        if card is None:
            raise ManagerCorrectionError("task_card_unknown")
        allowed = _card_strings(card, "allowed_writes")
        if workspace == "open":
            return {**base, "ok": True, **open_workspace(frame, request_id)}
        if workspace == "patch":
            prepared = build_correction_patch(
                frame, workspace_edits(frame, request_id), allowed_writes=allowed
            )
            fields = _stored_patch_fields(frame, request_id, prepared, allowed, include_patch)
        else:
            prepared = build_correction_patch(frame, edits, allowed_writes=allowed)
            fields = prepared
    except ManagerCorrectionError as exc:
        return {**base, "ok": False, "error": str(exc)[:200]}
    except OSError as exc:
        if not workspace:
            raise
        return {**base, "ok": False, "error": f"workspace_io_failed:{type(exc).__name__}"}
    reply: dict[str, Any] = {**base, "ok": True, **fields}
    if run_validation:
        reply["validation"] = dry_run_correction(
            frame,
            request_id,
            prepared["patch"],
            prepared["patch_sha256"],
            commands=_card_value(card, "validation"),
            read_roots=_card_strings(card, "read_roots"),
            runner=runner,
        )
    return reply


_WALK_SKIPPED_DIRS = frozenset(
    {".git", ".aiworkhub", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
)


def _walked_files(root: Path) -> list[str]:
    """Every regular file under a tree that is not a git checkout, minus caches."""
    files: list[str] = []
    for current, dirs, names in os.walk(root):
        dirs[:] = sorted(name for name in dirs if name not in _WALK_SKIPPED_DIRS)
        base = Path(current)
        files.extend((base / name).relative_to(root).as_posix() for name in names)
        if len(files) > MAX_DRY_RUN_COPY_FILES:
            raise ManagerCorrectionError(
                f"dry_run_tree_too_large:limit={MAX_DRY_RUN_COPY_FILES}"
            )
    return sorted(files)


def _tree_listing(root: Path) -> tuple[list[str], str]:
    """``(files, listing)``: ``git ls-files`` for a checkout, else a named walk."""
    if (Path(root) / ".git").exists():
        return _listed_files(root), "git_ls_files"
    return _walked_files(root), "walk"


def _listed_files(root: Path) -> list[str]:
    """Tracked plus untracked-not-ignored files of ``root``, never runtime state."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others",
             "--exclude-standard"],
            capture_output=True,
            timeout=_DRY_RUN_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ManagerCorrectionError(f"dry_run_tree_unlistable:{type(exc).__name__}") from exc
    if completed.returncode != 0:
        raise ManagerCorrectionError("dry_run_tree_unlistable:git_ls_files_failed")
    files = sorted({
        name
        for name in completed.stdout.decode("utf-8", "surrogateescape").split("\0")
        if name and not name.startswith((_RUNTIME_PREFIX, ".git/"))
    })
    if len(files) > MAX_DRY_RUN_COPY_FILES:
        raise ManagerCorrectionError(f"dry_run_tree_too_large:limit={MAX_DRY_RUN_COPY_FILES}")
    return files


def _io_pool(count: int) -> ThreadPoolExecutor:
    """Threads for I/O-bound file work; the shared policy keeps a core free."""
    from .parallelism import compute_worker_count

    return ThreadPoolExecutor(max_workers=compute_worker_count(candidate_count=count)[0])


def _copy_files(source: Path, dest: Path, files: Sequence[str]) -> int:
    """Copy regular files (content only) in parallel; returns how many were copied."""

    def _one(relative: str) -> bool:
        origin = source / relative
        # A tracked path deleted from the working tree, or a link, is not copied.
        if origin.is_symlink() or not origin.is_file():
            return False
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origin, target)
        return True

    with _io_pool(len(files)) as pool:
        return sum(1 for copied in pool.map(_one, files) if copied)


def _overlay_sealed(frame: SealedFrame, tree: Path) -> None:
    """Lay the sealed candidate's changed paths over a canonical copy."""
    for relative in sorted(frame.changed):
        normalized = str(_manager_correction_path(f"b/{relative}"))
        origin, target = frame.sealed_root / normalized, tree / normalized
        if origin.is_file() and not origin.is_symlink():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(origin, target)
        elif target.is_file():
            # The candidate deleted it.
            target.unlink()


def _dry_run_row(index: int, command: str, row: Mapping[str, Any]) -> dict[str, Any]:
    from .host_validation_stage import _row_failed

    error = row.get("argv_error") or row.get("spawn_error") or row.get("stall_reason")
    return {
        "index": index,
        "command": command,
        "passed": not _row_failed(row),
        "returncode": row.get("returncode"),
        "timed_out": bool(row.get("timed_out")),
        "stalled": bool(row.get("stalled")),
        "error": str(error)[:300] if error else None,
        "failed_tests": [
            str(value)[:300] for value in list(row.get("failed_tests") or [])[:_DRY_RUN_FAILED_TESTS]
        ],
        "stdout_tail": str(row.get("stdout_tail") or "")[-_DRY_RUN_TAIL_CHARS:],
        "stderr_tail": str(row.get("stderr_tail") or "")[-_DRY_RUN_TAIL_CHARS:],
    }


def _copy_candidate_tree(frame: SealedFrame, request_id: str, tree: Path) -> tuple[str, str, int]:
    """Fill the empty ``tree`` with the candidate: ``(source, listing, copied_files)``.

    The one copier of the dry run and of the editable workspace: the ready
    host-stage candidate tree, else canonical plus the sealed overlay. Both
    sources are only read.
    """
    from . import host_validation_stage

    view = host_validation_stage.candidate_tree(frame.repo_root, request_id)
    host_path = view.get("path") if view.get("ready") is True else None
    if isinstance(host_path, str) and Path(host_path).is_dir():
        source, origin = "host_stage_tree", Path(host_path)
    else:
        source, origin = "canonical_plus_sealed_overlay", Path(frame.repo_root)
    files, listing = _tree_listing(origin)
    copied = _copy_files(origin, tree, files)
    if source == "canonical_plus_sealed_overlay":
        _overlay_sealed(frame, tree)
    return source, listing, copied


def _dry_run_claimed(
    frame: SealedFrame,
    request_id: str,
    patch: str,
    claim: Path,
    commands: Sequence[str],
    read_roots: Sequence[str],
    runner: Callable[[Sequence[str], Path], Mapping[str, Any]] | None,
) -> dict[str, Any]:
    from . import host_validation_stage, worker_workspace

    tree, scratch = claim / "tree", claim / "scratch"
    tree.mkdir()
    (scratch / "home").mkdir(parents=True)
    source, listing, copied = _copy_candidate_tree(frame, request_id, tree)
    host_validation_stage.apply_correction_to_tree(tree, patch, candidate_root=frame.sealed_root)
    workspace = worker_workspace.WorkerWorkspace(
        request_id=request_id, repo=frame.repo_root, path=tree, home=scratch / "home",
        allowed_writes=(), parent_baseline={}, workspace_baseline={},
    )
    run = runner if runner is not None else host_validation_stage.host_runner(workspace, scratch)
    if isinstance(run, host_validation_stage.HostRunner):
        run.read_roots = tuple(read_roots)
    rows: list[dict[str, Any]] = []
    # One row after another, as the card's validation lane runs them: each is
    # CPU-bound and all of them share the one copy.
    for index, command in enumerate(commands):
        try:
            argv = worker_workspace.validation_argv(command)
        except worker_workspace.WorkspaceError as exc:
            row: Mapping[str, Any] = {"returncode": None, "argv_error": str(exc)}
        else:
            row = run(argv, tree)
        rows.append(_dry_run_row(index, command, row))
    failed = sum(1 for row_result in rows if not row_result["passed"])
    return {
        "ok": failed == 0,
        "source": source,
        "listing": listing,
        "copied_files": copied,
        "rows": rows,
        "passed": len(rows) - failed,
        "failed": failed,
    }


def dry_run_correction(
    frame: SealedFrame,
    request_id: str,
    patch: str,
    patch_sha256: str,
    *,
    commands: Any,
    read_roots: Sequence[str] = (),
    runner: Callable[[Sequence[str], Path], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the card's declared validation rows on an isolated corrected copy.

    The copy is ``.aiworkhub/runtime/correction_dry_runs/<request_id>/
    <patch_sha256>/tree``: the ready host-stage candidate tree, else canonical
    plus the sealed overlay, with ``patch`` applied by
    ``host_validation_stage.apply_correction_to_tree`` anchored on the sealed
    worktree. Rows run through the host lane's own runner (canonical
    interpreter, ``PYTHONPATH`` pinned to the copy). The sealed worktree,
    canonical and the host-stage tree are only read; the copy is deleted in
    ``finally``. No declared row is a failure, never a vacuous pass.
    """
    from . import host_validation_stage, process_launcher_validation, worker_workspace

    try:
        declared = process_launcher_validation.declared_validation_commands(
            {"validation": commands}
        )
    except Exception as exc:  # noqa: BLE001 -- a malformed contract is a named failure
        return {"ok": False, "error": f"validation_commands_invalid:{exc}"[:200], "rows": []}
    if not declared:
        return {"ok": False, "error": "validation_rows_absent", "rows": []}
    if not (
        isinstance(request_id, str)
        and worker_workspace._REQUEST_ID_RE.fullmatch(request_id)
        and _SHA256_RE.fullmatch(patch_sha256)
    ):
        return {"ok": False, "error": "dry_run_identity_invalid", "rows": []}
    parent = Path(frame.repo_root) / CORRECTION_DRY_RUNS_RELATIVE / request_id
    claim = parent / patch_sha256
    result: dict[str, Any] = {
        "ok": False,
        "copy_path": (CORRECTION_DRY_RUNS_RELATIVE / request_id / patch_sha256).as_posix(),
        "rows": [],
    }
    try:
        # The atomic claim: one dry run per (request, patch) at a time. Another
        # dry run of this request may rmdir the shared parent (its finally
        # below) between the two mkdirs, so a vanished parent is recreated.
        # Bounded at 3 tries; a third consecutive race reads as copy_unavailable.
        for attempt in range(3):
            parent.mkdir(parents=True, exist_ok=True)
            try:
                claim.mkdir()
                break
            except FileNotFoundError:
                if attempt == 2:
                    raise
    except FileExistsError:
        return {**result, "error": "dry_run_in_progress"}
    except OSError as exc:
        return {**result, "error": f"dry_run_copy_unavailable:{type(exc).__name__}"}
    try:
        result.update(
            _dry_run_claimed(frame, request_id, patch, claim, declared, read_roots, runner)
        )
    except host_validation_stage.HostStageCorrectionError as exc:
        result["error"] = f"correction_not_applicable:{exc}"[:200]
    except (ManagerCorrectionError, host_validation_stage.HostStageError, OSError) as exc:
        result["error"] = f"dry_run_failed:{type(exc).__name__}:{exc}"[:200]
    finally:
        shutil.rmtree(claim, ignore_errors=True)
        try:
            parent.rmdir()
        except OSError:
            pass  # another dry run of this request still holds its own copy
        result["copy_removed"] = not claim.exists()
    if not result["copy_removed"]:
        result.update(ok=False, cleanup_error="dry_run_copy_not_removed")
    return result


# NF-2026-03221: a correction travels as a file, never retyped, and is made by
# editing a copy AIWorkHub opens. Everything below writes only under
# ``.aiworkhub/runtime/corrections/<request_id>`` and only reads the sealed
# worktree, canonical and the host-stage tree.
CORRECTIONS_RELATIVE = Path(".aiworkhub") / "runtime" / "corrections"
CORRECTION_WORKSPACE_MAX_AGE_SECONDS = 3 * 24 * 3600
_WORKSPACE_MODES = ("", "open", "patch", "discard")
_WORKSPACE_SCHEMA_ID = "aiworkhub.manager_correction_workspace.v1"
_BASELINE_NAME = "baseline.json"
_PATCH_PATH_ROOTS = (".scratch/", ".aiworkhub/runtime/")


def _patch_file_text(repo_root: Any, raw: Any) -> str:
    """The text of the ``patch_path`` file, byte-exact, or one named refusal."""
    normalized = raw.replace("\\", "/") if isinstance(raw, str) else ""
    if (
        not normalized.startswith(_PATCH_PATH_ROOTS)
        or "\x00" in normalized
        or ":" in normalized
        or not {"", ".", ".."}.isdisjoint(normalized.split("/"))
    ):
        raise ManagerCorrectionError("patch_path_not_allowed")
    root = Path(repo_root).resolve()
    full = root.joinpath(*normalized.split("/"))
    roots = [(root / ".scratch").resolve(), (root / ".aiworkhub" / "runtime").resolve()]
    if full.is_symlink() or not any(full.resolve().is_relative_to(each) for each in roots):
        raise ManagerCorrectionError("patch_path_not_allowed")
    if not full.is_file():
        raise ManagerCorrectionError("patch_path_not_found")
    try:
        with full.open("rb") as handle:
            data = handle.read(MAX_MANAGER_CORRECTION_PATCH_BYTES + 1)
    except OSError as exc:
        raise ManagerCorrectionError("patch_path_not_found") from exc
    if len(data) > MAX_MANAGER_CORRECTION_PATCH_BYTES:
        raise ManagerCorrectionError(f"patch_path_too_large:max_bytes={MAX_MANAGER_CORRECTION_PATCH_BYTES}")
    try:
        # No newline translation: the bytes decode as they are on every platform.
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ManagerCorrectionError("patch_path_not_utf8") from exc


def resolve_patch_path(repo_root: Any, manager_correction: Any) -> Any:
    """``manager_correction`` with ``patch_path`` replaced by the file's text.

    A correction without ``patch_path`` is returned as it is. Otherwise the
    result is a new mapping with ``patch`` = the text and no ``patch_path`` or
    ``patch_sha256``, so validation, digests and job identity see exactly what
    they see for a typed ``patch``. The path is repository-relative under
    ``.scratch/`` or ``.aiworkhub/runtime/``. Refusals (``ManagerCorrectionError``):
    ``patch_path_not_allowed``, ``patch_path_not_found``, ``patch_path_too_large``,
    ``patch_path_not_utf8``, ``patch_and_patch_path``, ``patch_path_changed``.
    """
    from .host_validation_stage import manager_correction_digest

    if not isinstance(manager_correction, Mapping) or manager_correction.get("patch_path") is None:
        return manager_correction
    if manager_correction.get("patch") not in (None, ""):
        raise ManagerCorrectionError("patch_and_patch_path")
    text = _patch_file_text(repo_root, manager_correction["patch_path"])
    digest = manager_correction.get("patch_sha256")
    if digest is not None and digest != manager_correction_digest(text):
        raise ManagerCorrectionError("patch_path_changed")
    rest = {
        key: value for key, value in manager_correction.items()
        if key not in ("patch", "patch_path", "patch_sha256")
    }
    return {"patch": text, **rest}


def _checked_request_id(request_id: Any) -> str:
    from . import worker_workspace

    if not isinstance(request_id, str) or not worker_workspace._REQUEST_ID_RE.fullmatch(request_id):
        raise ManagerCorrectionError("request_id_invalid")
    return request_id


def _tree_manifest(root: Path) -> dict[str, str]:
    """``relative path -> sha256`` of every file of a copy, caches skipped."""
    files = _walked_files(root)

    def _one(relative: str) -> str:
        path = root / relative
        if path.is_symlink() or not path.is_file():
            raise ManagerCorrectionError(f"workspace_link_not_supported:{relative}"[:200])
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    with _io_pool(len(files)) as pool:
        return dict(zip(files, pool.map(_one, files)))


def _read_baseline(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ManagerCorrectionError("workspace_baseline_unreadable") from exc
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in files.items()
    ):
        raise ManagerCorrectionError("workspace_baseline_unreadable")
    return data


def _expire_workspaces(root: Path, keep: str) -> int:
    """Delete sibling copies untouched for 3 days; only request-id folders."""
    from . import worker_workspace
    from .runtime_temp import _is_link_or_junction

    if not root.is_dir():
        return 0
    cutoff = time.time() - CORRECTION_WORKSPACE_MAX_AGE_SECONDS
    removed = 0
    for entry in sorted(root.iterdir()):
        if (
            entry.name == keep
            or not worker_workspace._REQUEST_ID_RE.fullmatch(entry.name)
            or _is_link_or_junction(entry)
            or not entry.is_dir()
        ):
            continue
        try:
            newest = max(
                each.stat().st_mtime
                for each in (entry, entry / "tree", entry / _BASELINE_NAME)
                if each.exists()
            )
        except OSError:
            continue
        if newest < cutoff:
            shutil.rmtree(entry, ignore_errors=True)
            removed += 0 if entry.exists() else 1
    return removed


def open_workspace(frame: SealedFrame, request_id: str) -> dict[str, Any]:
    """An editable copy of the candidate under ``corrections/<request_id>/tree``.

    The same copy the dry run makes (:func:`_copy_candidate_tree`), plus a
    baseline manifest beside it. An existing copy is returned with
    ``reused=true`` and never overwritten.
    """
    rid = _checked_request_id(request_id)
    root = Path(frame.repo_root) / CORRECTIONS_RELATIVE
    parent, tree, baseline = root / rid, root / rid / "tree", root / rid / _BASELINE_NAME
    expired = _expire_workspaces(root, rid)
    copy_path = (CORRECTIONS_RELATIVE / rid / "tree").as_posix()
    if tree.exists():
        if not baseline.is_file():
            # The baseline is written before the tree appears, so this is foreign.
            raise ManagerCorrectionError("workspace_incomplete:discard_and_open_again")
        record = _read_baseline(baseline)
        return {
            "copy_path": copy_path, "source": record.get("source"),
            "copied_files": record.get("copied_files"), "reused": True,
            "expired_removed": expired,
        }
    parent.mkdir(parents=True, exist_ok=True)
    stage = parent / f"tree.{uuid.uuid4().hex[:12]}.partial"
    try:
        stage.mkdir()
        source, listing, copied = _copy_candidate_tree(frame, rid, stage)
        record = {
            "schema_id": _WORKSPACE_SCHEMA_ID, "request_id": rid, "source": source,
            "listing": listing, "copied_files": copied, "files": _tree_manifest(stage),
        }
        scratch = parent / f".{_BASELINE_NAME}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            scratch.write_bytes(json.dumps(record, sort_keys=True).encode("utf-8"))
            atomic_replace(scratch, baseline)
        finally:
            scratch.unlink(missing_ok=True)
        atomic_replace(stage, tree)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return {
        "copy_path": copy_path, "source": source, "copied_files": copied, "reused": False,
        "expired_removed": expired,
    }


def discard_workspace(repo_root: Any, request_id: str) -> dict[str, Any]:
    """Delete the folder of this request id, and nothing else."""
    from .runtime_temp import _is_link_or_junction

    rid = _checked_request_id(request_id)
    parent = Path(repo_root) / CORRECTIONS_RELATIVE / rid
    if not (parent.exists() or parent.is_symlink()):
        return {"discarded": False}
    if _is_link_or_junction(parent) or not parent.is_dir():
        raise ManagerCorrectionError("workspace_not_a_directory")
    shutil.rmtree(parent)
    return {"discarded": True}


def _not_ignored(frame: SealedFrame, added: list[str]) -> list[str]:
    """``added`` minus what the canonical repository's ``.gitignore`` ignores."""
    if not added or not (Path(frame.repo_root) / ".git").exists():
        return added
    try:
        done = subprocess.run(
            ["git", "-C", str(frame.repo_root), "check-ignore", "-z", "--stdin", "--no-index"],
            input="\0".join(added).encode("utf-8") + b"\0",
            capture_output=True,
            timeout=_DRY_RUN_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ManagerCorrectionError(f"workspace_ignore_check_failed:{type(exc).__name__}") from exc
    if done.returncode not in (0, 1):  # 1 = nothing ignored
        raise ManagerCorrectionError("workspace_ignore_check_failed:git_check_ignore_failed")
    ignored = set(done.stdout.decode("utf-8", "surrogateescape").split("\0"))
    return [name for name in added if name not in ignored]


def _workspace_text(path: Path, relative: str) -> tuple[str, bool]:
    """``(LF text, was CRLF)`` of an edited file, with the frame's own refusals."""
    if path.stat().st_size > MAX_MANAGER_CORRECTION_TARGET_BYTES:
        raise ManagerCorrectionError(f"patch_target_too_large:{relative}"[:200])
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ManagerCorrectionError(f"workspace_file_not_utf8:{relative}"[:200]) from exc
    crlf = "\r\n" in text
    if crlf:
        if text.count("\r\n") != text.count("\n"):
            raise ManagerCorrectionError(f"patch_target_line_endings_mixed:{relative}"[:200])
        text = text.replace("\r\n", "\n")
    return text, crlf


def _line_edits(relative: str, old: list[str], new: list[str]) -> list[dict[str, Any]]:
    """Line-range edits turning ``old`` into ``new``; an insertion borrows a neighbour line."""
    if not old:
        raise ManagerCorrectionError(f"workspace_text_not_representable:{relative}"[:200])
    spans: list[list[int]] = []  # [old_lo, old_hi, new_lo, new_hi], 0-based, half-open
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if i1 != i2:
            span = [i1, i2, j1, j2]
        elif i1:
            span = [i1 - 1, i1, j1 - 1, j2]  # the line before the insertion point
        else:
            span = [0, 1, 0, j2 + 1]  # an insertion before line 1 takes line 1
        if spans and span[0] < spans[-1][1]:
            # Two edits share one neighbour line: one edit covers both.
            spans[-1][1] = max(spans[-1][1], span[1])
            spans[-1][3] = max(spans[-1][3], span[3])
        else:
            spans.append(span)
    return [
        {
            "path": relative, "start": lo + 1, "end": hi,
            "replacement": "".join(f"{line}\n" for line in new[new_lo:new_hi]),
        }
        for lo, hi, new_lo, new_hi in spans
    ]


def _modified_edits(
    frame: SealedFrame, tree: Path, relative: str, baseline_sha256: str
) -> list[dict[str, Any]]:
    """The edits one changed file stands for; ``[]`` when only line endings moved."""
    text = _frame_text(frame, relative)
    raw = (_frame_root(frame, relative) / relative).read_bytes() if text is not None else b""
    if text is None or hashlib.sha256(raw).hexdigest() != baseline_sha256:
        # The frame moved since the copy was opened: its line numbers would lie.
        raise ManagerCorrectionError(f"workspace_baseline_stale:{relative}"[:200])
    edited, crlf = _workspace_text(tree / relative, relative)
    if edited == text:
        return []
    if crlf != (b"\r\n" in raw):
        raise ManagerCorrectionError(f"workspace_line_endings_changed:{relative}"[:200])
    old, new = _text_lines(text), _text_lines(edited)
    if "\n".join(new) + ("\n" if text == "" or text.endswith("\n") else "") != edited:
        # The applier keeps the file's own final newline.
        raise ManagerCorrectionError(f"workspace_text_not_representable:{relative}"[:200])
    return _line_edits(relative, old, new)


def _added_edit(frame: SealedFrame, tree: Path, relative: str) -> dict[str, Any]:
    if _frame_text(frame, relative) is not None:
        raise ManagerCorrectionError(f"workspace_baseline_stale:{relative}"[:200])
    edited, crlf = _workspace_text(tree / relative, relative)
    if crlf or not edited.endswith("\n"):
        # A created file is LF with a final newline, as ``_created_section`` writes it.
        raise ManagerCorrectionError(f"workspace_text_not_representable:{relative}"[:200])
    return {"path": relative, "start": 0, "end": 0, "replacement": edited}


def workspace_edits(frame: SealedFrame, request_id: str) -> list[dict[str, Any]]:
    """What the edited copy changed, as the edits :func:`build_correction_patch` takes."""
    rid = _checked_request_id(request_id)
    parent = Path(frame.repo_root) / CORRECTIONS_RELATIVE / rid
    tree, baseline_file = parent / "tree", parent / _BASELINE_NAME
    if not tree.is_dir() or not baseline_file.is_file():
        raise ManagerCorrectionError("workspace_not_open")
    baseline = _read_baseline(baseline_file)["files"]
    current = _tree_manifest(tree)
    deleted = sorted(set(baseline) - set(current))
    if deleted:
        raise ManagerCorrectionError(f"deletion_not_supported:{deleted[0]}"[:200])
    edits: list[dict[str, Any]] = []
    for relative in sorted(path for path in baseline if current[path] != baseline[path]):
        edits.extend(_modified_edits(frame, tree, relative, baseline[relative]))
    for relative in _not_ignored(frame, sorted(set(current) - set(baseline))):
        edits.append(_added_edit(frame, tree, relative))
    if not edits:
        raise ManagerCorrectionError("workspace_unchanged")
    return edits


def _stored_patch_fields(
    frame: SealedFrame,
    request_id: str,
    prepared: Mapping[str, Any],
    allowed_writes: Sequence[str],
    include_patch: bool,
) -> dict[str, Any]:
    """Store the patch byte-exactly beside the copy; the reply names it, never retypes it."""
    patch, digest = prepared["patch"], prepared["patch_sha256"]
    parent = Path(frame.repo_root) / CORRECTIONS_RELATIVE / request_id
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / f"{digest}.patch"
    scratch = parent / f".{digest}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        scratch.write_bytes(patch.encode("utf-8"))
        atomic_replace(scratch, target)
    finally:
        scratch.unlink(missing_ok=True)
    patch_path = (CORRECTIONS_RELATIVE / request_id / target.name).as_posix()
    outside = [
        path for path in prepared["paths"] if not in_allowed_writes(path, list(allowed_writes))
    ]
    correction: dict[str, Any] = {
        "patch_path": patch_path, "patch_sha256": digest, "finding_ids": [], "reason": "",
    }
    if outside:
        correction["allowed_writes_amendment"] = outside
    fields: dict[str, Any] = {
        "patch_path": patch_path,
        "patch_sha256": digest,
        "patch_bytes": len(patch.encode("utf-8")),
        "hunks": sum(1 for line in patch.split("\n") if line.startswith("@@ ")),
        "paths": prepared["paths"],
        "created": prepared["created"],
        "paths_outside_candidate": prepared["paths_outside_candidate"],
        "manager_correction": correction,
    }
    if include_patch:
        fields["patch"] = patch
    return fields
