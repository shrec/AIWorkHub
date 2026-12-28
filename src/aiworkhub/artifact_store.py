"""Content-addressed store for large untracked inputs (NF-2026-02906).

Model weights, build/refit caches and datasets live outside Git, so a worker
tree, a validation tree or a host-job tree cannot see them.  :func:`put` copies
one file into the repo-local, ignored ``.aiworkhub/runtime/artifacts/`` under
its sha256.  The manifest ``.aiworkhub/config/artifacts.json`` maps a
repo-relative ``mount_path`` to that digest::

    {"schema_id": "aiworkhub.artifacts.v1", "artifacts": {"models/w.bin": "<sha256>"}}

:func:`mount` places manifest entries read-only into a tree: a hardlink where
the filesystem allows it, else a verified copy.  Every blob is hashed before it
is used, and a missing blob, a digest mismatch or an unreadable manifest
refuses with a named :class:`ArtifactStoreError`.

A hardlinked mount shares its inode with the blob, so a process that clears the
read-only bit can damage the blob.  That is detected, not prevented: the next
:func:`mount` or :func:`verify` refuses the digest, and a new ``put`` of the
same file repairs the blob.

A mount path must be ignored by Git in the target tree.  An unignored mount
would enter every candidate delta as an undeclared change.

Command line: ``python -m aiworkhub.artifact_store put|verify|gc``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import platform_io, repository_state

SCHEMA_ID = "aiworkhub.artifacts.v1"
RECEIPT_SCHEMA_ID = "aiworkhub.artifact_mounts.v1"
STORE_REL = (".aiworkhub", "runtime", "artifacts")
MANIFEST_REL = (".aiworkhub", "config", "artifacts.json")
BLOB_DIR = "sha256"
TMP_DIR = "tmp"
RECEIPT_DIR = "receipts"
# ``pins/<owner_id>.json`` keeps digests alive for gc beyond the manifest.
PIN_DIR = "pins"
PIN_SCHEMA_ID = "aiworkhub.artifact_pin.v1"
LOCK_FILE = ".lock"
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_ENTRIES = 1024
MAX_RECEIPTS = 1000
MAX_PINS = 10000
# A temporary older than this belongs to a ``put`` that died.
STALE_TMP_SECONDS = 24 * 3600
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
# A plain file-name token: no separator, no dot, nothing Windows reinterprets.
_OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
_EXEC_BITS = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH

RunGit = Callable[..., Any]


class ArtifactStoreError(ValueError):
    """A refused store operation; ``str(exc)`` is a stable ``code:detail``."""

    @property
    def reason(self) -> str:
        return str(self).split(":", 1)[0]


# --- paths and manifest --------------------------------------------------------


def store_dir(repo: str | os.PathLike[str]) -> Path:
    return Path(repo).joinpath(*STORE_REL)


def manifest_path(repo: str | os.PathLike[str]) -> Path:
    return Path(repo).joinpath(*MANIFEST_REL)


def blob_path(repo: str | os.PathLike[str], digest: str) -> Path:
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise ArtifactStoreError(f"artifact_digest_invalid:{str(digest)[:80]}")
    return store_dir(repo) / BLOB_DIR / digest[:2] / digest


def _check_mount_path(value: object) -> str:
    """A repo-relative path under the same rules as a card's ``materialize``."""
    from . import worker_materialize

    try:
        relative = worker_materialize._check_glob("artifact_mount_path", value)
    except worker_materialize.CardCheckoutError as exc:
        raise ArtifactStoreError(str(exc)) from exc
    if ":" in relative:  # a Windows alternate data stream, not a file
        raise ArtifactStoreError(f"artifact_mount_path_invalid:colon:{relative[:200]}")
    return relative


def _check_entries(raw: object) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        raise ArtifactStoreError("artifact_manifest_invalid:artifacts_not_an_object")
    if len(raw) > MAX_ENTRIES:
        raise ArtifactStoreError(f"artifact_manifest_invalid:too_many:{len(raw)}>{MAX_ENTRIES}")
    entries: dict[str, str] = {}
    for mount_path, digest in raw.items():
        relative = _check_mount_path(mount_path)
        if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
            raise ArtifactStoreError(f"artifact_digest_invalid:{relative}:{str(digest)[:80]}")
        entries[relative] = digest
    return dict(sorted(entries.items()))


def load_manifest(repo: str | os.PathLike[str]) -> dict[str, str]:
    """``{mount_path: sha256}``; an absent manifest is ``{}``, a bad one refuses."""
    path = manifest_path(repo)
    try:
        with path.open("rb") as handle:
            payload = handle.read(MAX_MANIFEST_BYTES + 1)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ArtifactStoreError(f"artifact_manifest_unreadable:{type(exc).__name__}") from exc
    if len(payload) > MAX_MANIFEST_BYTES:
        raise ArtifactStoreError(f"artifact_manifest_invalid:too_large:>{MAX_MANIFEST_BYTES}")
    try:
        data = json.loads(payload.decode("utf-8"))
    except ValueError as exc:
        raise ArtifactStoreError(f"artifact_manifest_invalid:{type(exc).__name__}") from exc
    if not isinstance(data, dict) or data.get("schema_id") != SCHEMA_ID:
        raise ArtifactStoreError(f"artifact_manifest_invalid:schema_id_not:{SCHEMA_ID}")
    return _check_entries(data.get("artifacts"))


# --- blobs ----------------------------------------------------------------------


def _digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _remove(path: Path) -> None:
    """Unlink one name; never clears the read-only bit other hardlinks rely on."""
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        if not platform_io.delete_ignoring_readonly(str(path)):
            raise


def _blob_fault(repo: Path, digest: str) -> str:
    """The refusal code for one blob, or ``""`` when its bytes match ``digest``."""
    blob = blob_path(repo, digest)
    if blob.is_symlink() or not blob.is_file():
        return "artifact_blob_missing"
    try:
        return "" if _digest(blob) == digest else "artifact_digest_mismatch"
    except OSError:
        return "artifact_blob_unreadable"


def _blob_faults(
    repo: Path, digests: Iterable[str], progress: Callable[[], None] | None = None
) -> dict[str, str]:
    unique = sorted(set(digests))
    if not unique:
        return {}
    # Hashing releases the GIL; one core stays free, as in ``_worktree_manifest``.
    workers = min(len(unique), max(1, (os.cpu_count() or 2) - 1))
    faults: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for digest, fault in zip(unique, pool.map(lambda item: _blob_fault(repo, item), unique)):
            faults[digest] = fault
            if progress is not None:
                progress()
    return faults


@contextmanager
def _store_lock(repo: Path) -> Iterator[None]:
    """One publish or gc at a time, so gc never sees a blob before its manifest row."""
    lock = platform_io.open_lock_file(store_dir(repo) / LOCK_FILE)
    try:
        platform_io.lock_fd(lock, blocking=True)
        try:
            yield
        finally:
            platform_io.unlock_fd(lock)
    finally:
        os.close(lock)


def _prepare_store(repo: Path) -> Path:
    store = store_dir(repo)
    (store / TMP_DIR).mkdir(parents=True, exist_ok=True)
    ignore = store / ".gitignore"  # ignored whatever the repository's own rules say
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")
    return store


def put(
    path: str | os.PathLike[str],
    *,
    repo: str | os.PathLike[str] = ".",
    mount_path: str | None = None,
) -> str:
    """Store one file and return its sha256; ``mount_path`` also adds a manifest row.

    The digest is taken from the stored copy, so a source that changes during
    the copy never yields a blob under the wrong name.
    """
    root, source = Path(repo).resolve(), Path(path)
    relative = None if mount_path is None else _check_mount_path(mount_path)
    if not source.is_file():
        raise ArtifactStoreError(f"artifact_source_not_a_file:{source}"[:300])
    try:
        temporary = _prepare_store(root) / TMP_DIR / uuid.uuid4().hex
        try:
            shutil.copyfile(source, temporary)
            executable = source.stat().st_mode & _EXEC_BITS
            if executable:  # a cached native binary must stay runnable
                platform_io.chmod_path(temporary, 0o644 | executable)
            digest = _digest(temporary)
            blob = blob_path(root, digest)
            with _store_lock(root):
                if _blob_fault(root, digest):  # absent, or damaged: replace it
                    blob.parent.mkdir(parents=True, exist_ok=True)
                    _remove(blob)
                    platform_io.atomic_replace(temporary, blob)
                if relative is not None:
                    entries = _check_entries({**load_manifest(root), relative: digest})
                    repository_state._atomic_write_json(
                        manifest_path(root), {"schema_id": SCHEMA_ID, "artifacts": entries}
                    )
        finally:
            _remove(temporary)
    except OSError as exc:
        raise ArtifactStoreError(f"artifact_put_failed:{type(exc).__name__}:{exc}"[:300]) from exc
    return digest


def verify(repo: str | os.PathLike[str] = ".") -> dict[str, Any]:
    """Hash every blob the manifest names; ``ok`` only when all of them match."""
    root = Path(repo).resolve()
    entries = load_manifest(root)
    faults = _blob_faults(root, entries.values())
    return {
        "ok": not any(faults.values()),
        "entries": [
            {"mount_path": name, "sha256": digest, "state": faults[digest] or "ok"}
            for name, digest in entries.items()
        ],
    }


def _pin_file(repo: Path, owner_id: str) -> Path:
    if not isinstance(owner_id, str) or not _OWNER_RE.fullmatch(owner_id):
        raise ArtifactStoreError(f"artifact_pin_owner_invalid:{str(owner_id)[:80]}")
    return store_dir(repo) / PIN_DIR / f"{owner_id}.json"


def pin(repo: str | os.PathLike[str], owner_id: str, digests: Iterable[str]) -> Path:
    """Keep ``digests`` from :func:`gc` until ``unpin(repo, owner_id)``.

    A host job mounts the digests it pinned at start on every attempt and on a
    resume, long after the manifest may name newer blobs.  Pinning the same
    owner again replaces its digest list.
    """
    root = Path(repo).resolve()
    path = _pin_file(root, owner_id)
    unique = sorted(set(digests))
    if len(unique) > MAX_ENTRIES:
        raise ArtifactStoreError(f"artifact_pin_invalid:too_many:{len(unique)}>{MAX_ENTRIES}")
    for digest in unique:
        blob_path(root, digest)  # refuses a malformed digest
    try:
        _prepare_store(root)
        with _store_lock(root):
            repository_state._atomic_write_json(
                path, {"schema_id": PIN_SCHEMA_ID, "owner_id": owner_id, "digests": unique}
            )
    except OSError as exc:
        raise ArtifactStoreError(f"artifact_pin_failed:{type(exc).__name__}:{exc}"[:300]) from exc
    return path


def unpin(repo: str | os.PathLike[str], owner_id: str) -> bool:
    """Drop the pin of ``owner_id``; ``True`` when one existed."""
    root = Path(repo).resolve()
    path = _pin_file(root, owner_id)
    if not store_dir(root).is_dir():
        return False
    try:
        with _store_lock(root):
            existed = path.is_file()
            _remove(path)
    except OSError as exc:
        raise ArtifactStoreError(f"artifact_unpin_failed:{type(exc).__name__}:{exc}"[:300]) from exc
    return existed


def _pinned_digests(store: Path) -> set[str]:
    """Every digest any pin file holds; :func:`gc` calls it under the store lock.

    A pin file that cannot be read or parsed refuses: it may protect a blob.
    """
    files = sorted((store / PIN_DIR).glob("*.json"))
    if len(files) > MAX_PINS:
        raise ArtifactStoreError(f"artifact_pins_too_many:{len(files)}>{MAX_PINS}")
    pinned: set[str] = set()
    for path in files:
        digests: object = None
        try:
            with path.open("rb") as handle:
                payload = handle.read(MAX_MANIFEST_BYTES + 1)
            if len(payload) <= MAX_MANIFEST_BYTES:
                data = json.loads(payload.decode("utf-8"))
                if isinstance(data, dict) and data.get("schema_id") == PIN_SCHEMA_ID:
                    digests = data.get("digests")
        except (OSError, ValueError):
            digests = None
        if not isinstance(digests, list) or not all(
            isinstance(item, str) and _DIGEST_RE.fullmatch(item) for item in digests
        ):
            raise ArtifactStoreError(f"artifact_pin_unreadable:{path.name}"[:300])
        pinned.update(digests)
    return pinned


def gc(repo: str | os.PathLike[str] = ".") -> dict[str, Any]:
    """Remove every blob neither a manifest entry nor a pin references, and dead temporaries.

    An absent manifest next to existing blobs refuses: it says nothing about
    which blobs are in use.  So does an unreadable pin file.  Existing mounts
    survive; they are their own links.
    """
    root = Path(repo).resolve()
    store = store_dir(root)
    removed: list[str] = []
    if not store.is_dir():
        return {"ok": True, "removed": removed, "kept": 0}
    try:
        with _store_lock(root):
            blobs = [
                blob for blob in sorted((store / BLOB_DIR).glob("*/*"))
                if _DIGEST_RE.fullmatch(blob.name)
            ]
            if blobs and not manifest_path(root).exists():
                raise ArtifactStoreError(f"artifact_manifest_missing:{'/'.join(MANIFEST_REL)}")
            referenced = set(load_manifest(root).values()) | _pinned_digests(store)
            for blob in blobs:
                if blob.name not in referenced:
                    _remove(blob)
                    removed.append(blob.name)
            for temporary in (store / TMP_DIR).glob("*"):
                if time.time() - temporary.stat().st_mtime > STALE_TMP_SECONDS:
                    _remove(temporary)
    except OSError as exc:
        raise ArtifactStoreError(f"artifact_gc_failed:{type(exc).__name__}:{exc}"[:300]) from exc
    return {"ok": True, "removed": removed, "kept": len(blobs) - len(removed)}


# --- mounting --------------------------------------------------------------------


def require_present(repo: str | os.PathLike[str], entries: Mapping[str, str]) -> None:
    """Refuse at once when a blob is absent; the bytes are hashed by :func:`mount`."""
    for mount_path, digest in entries.items():
        if not blob_path(repo, digest).is_file():
            raise ArtifactStoreError(f"artifact_blob_missing:{mount_path}:{digest}")


def _require_ignored(tree: Path, paths: Sequence[str], run: RunGit, timeout: float) -> None:
    """Refuse a mount path Git would report; a tracked path is never "ignored"."""
    result = run(
        ["git", "check-ignore", "-z", "--stdin"],
        cwd=tree, timeout=timeout, phase="artifact_mount",
        input_text="".join(f"{path}\0" for path in paths),
    )
    if result.returncode not in (0, 1):  # 1: none of them is ignored
        raise ArtifactStoreError(f"artifact_ignore_probe_failed:{str(result.stderr or '')[-200:]}")
    ignored = set(str(result.stdout or "").split("\0"))
    for path in paths:
        if path not in ignored:
            raise ArtifactStoreError(f"artifact_mount_not_ignored:{path}")


def _make_read_only(target: Path, blob: Path) -> None:
    # ``os.chmod``, not ``platform_io.chmod_path``: that one does nothing on
    # Windows, where clearing the write bit is exactly the read-only attribute.
    mode = (stat.S_IMODE(blob.stat().st_mode) | 0o444) & ~_WRITE_BITS
    if stat.S_IMODE(target.stat().st_mode) != mode:
        os.chmod(target, mode)
    if target.stat().st_mode & _WRITE_BITS:
        raise ArtifactStoreError(f"artifact_mount_not_read_only:{target.name}")


def _mount_one(blob: Path, tree: Path, mount_path: str, digest: str) -> str:
    target = tree / mount_path
    if not target.parent.resolve().is_relative_to(tree):
        raise ArtifactStoreError(f"artifact_mount_escapes_tree:{mount_path}")
    if os.path.lexists(target):
        if target.is_symlink() or not target.is_file() or not (
            os.path.samefile(target, blob) or _digest(target) == digest
        ):
            raise ArtifactStoreError(f"artifact_mount_conflict:{mount_path}")
        method = "existing"
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(blob, target)
            method = "hardlink"
        except OSError:  # another volume, or no hardlink support: a verified copy
            temporary = target.with_name(f".{uuid.uuid4().hex}.artifact-tmp")
            try:
                shutil.copyfile(blob, temporary)
                if _digest(temporary) != digest:
                    raise ArtifactStoreError(f"artifact_digest_mismatch:{mount_path}:{digest}")
                platform_io.atomic_replace(temporary, target)
            finally:
                _remove(temporary)
            method = "copy"
    _make_read_only(target, blob)
    return method


def mount(
    repo: str | os.PathLike[str],
    tree: str | os.PathLike[str],
    entries: Mapping[str, str],
    *,
    run: RunGit,
    timeout: float,
    progress: Callable[[], None] | None = None,
) -> list[dict[str, str]]:
    """Mount ``entries`` read-only into ``tree``; one ``{mount_path, sha256, method}`` each.

    All blobs are verified before the first one is mounted.  Mounting again into
    the same tree is accepted when the file there still has the right digest.
    ``run`` is the caller's Git runner; no entries means no Git call at all.
    """
    entries = _check_entries(entries)
    if not entries:
        return []
    root, base = Path(repo).resolve(), Path(tree).resolve()
    _require_ignored(base, list(entries), run, timeout)
    faults = _blob_faults(root, entries.values(), progress)
    for mount_path, digest in entries.items():
        if faults[digest]:
            raise ArtifactStoreError(f"{faults[digest]}:{mount_path}:{digest}")
    rows: list[dict[str, str]] = []
    for mount_path, digest in entries.items():
        try:
            method = _mount_one(blob_path(root, digest), base, mount_path, digest)
        except OSError as exc:
            raise ArtifactStoreError(
                f"artifact_mount_failed:{mount_path}:{type(exc).__name__}:{exc}"[:300]
            ) from exc
        rows.append({"mount_path": mount_path, "sha256": digest, "method": method})
        if progress is not None:
            progress()
    return rows


def receipt_path(repo: str | os.PathLike[str], tree: str | os.PathLike[str]) -> Path:
    """The receipt of one tree, named by its request id (``<request_id>/worktree``)."""
    path = Path(tree)
    name = path.parent.name if path.name == "worktree" else path.name
    return store_dir(repo) / RECEIPT_DIR / f"{name}.json"


def write_receipt(
    repo: str | os.PathLike[str], tree: str | os.PathLike[str], mounts: Sequence[Mapping[str, str]]
) -> Path:
    """Record what was mounted; kept in the store so it outlives a discarded tree."""
    path = receipt_path(repo, tree)
    try:
        _prepare_store(Path(repo))
        repository_state._atomic_write_json(path, {
            "schema_id": RECEIPT_SCHEMA_ID,
            "tree": str(tree),
            "mounted_at": datetime.now(timezone.utc).isoformat(),
            "mounts": [dict(row) for row in mounts],
        })
        kept = [(item.stat().st_mtime, item) for item in path.parent.glob("*.json")]
        for _mtime, old in sorted(kept, reverse=True)[MAX_RECEIPTS:]:
            _remove(old)
    except OSError as exc:
        raise ArtifactStoreError(f"artifact_receipt_failed:{type(exc).__name__}:{exc}"[:300]) from exc
    return path


# --- command line ----------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aiworkhub.artifact_store")
    parser.add_argument("--repo", default=".", help="repository root (default: current directory)")
    commands = parser.add_subparsers(dest="command", required=True)
    put_parser = commands.add_parser("put", help="store one file by sha256")
    put_parser.add_argument("path")
    put_parser.add_argument("--mount-path", help="also map this repo-relative path in the manifest")
    commands.add_parser("verify", help="hash every blob the manifest names")
    commands.add_parser("gc", help="remove blobs no manifest entry or pin references")
    args = parser.parse_args(argv)
    reply: dict[str, Any]
    try:
        if args.command == "put":
            digest = put(args.path, repo=args.repo, mount_path=args.mount_path)
            reply = {"ok": True, "sha256": digest, "mount_path": args.mount_path}
        elif args.command == "verify":
            reply = verify(args.repo)
        else:
            reply = gc(args.repo)
    except ArtifactStoreError as exc:
        reply = {"ok": False, "reason_code": exc.reason, "error": str(exc)}
    print(json.dumps(reply, indent=2, sort_keys=True))
    return 0 if reply["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
