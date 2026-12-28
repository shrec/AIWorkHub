"""Repo hook ``workspace_prepare`` (NF-2026-02238).

``.aiworkhub/config/project.json`` may declare::

    {"workspace_prepare": ["python", "tools/prepare.py", "--root", "{worktree}"]}

an argv list (never a shell string) that the coordinator runs once after a
worker worktree is created and before the worker launches:

* every ``{worktree}`` in every argument is replaced with the worktree path;
* ``cwd`` is the worktree; ``stdin`` is closed; stdout and stderr are merged
  into a request-scoped temporary file of which only a bounded tail
  (``TAIL_BYTES``) is kept;
* it runs outside the worker sandbox, in its own process group, with an
  allowlisted environment (``ENV_ALLOWLIST``) built from the coordinator's own
  environment -- never the worker's isolated HOME, provider env or
  credentials, and no ``*_API_KEY`` or token variable reaches it;
* it is bounded by ``TIMEOUT_SECONDS``; on timeout the whole process group is
  killed;
* its receipt (status, exit code, duration, output tail) is written next to
  the request's process logs, keyed by the worktree, so a second launch on the
  same worktree reuses a succeeded receipt instead of running it twice;
* any status other than ``succeeded`` blocks the launch with
  ``workspace_prepare_<status>:...`` carrying the exit code and the tail.

No hook configured is ``not_configured``; a configured hook that cannot be
read or parsed blocks the launch (``workspace_prepare_invalid:<reason>``)
rather than being skipped.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

from . import platform_io

CONFIG_RELATIVE_PATH = (".aiworkhub", "config", "project.json")
CONFIG_KEY = "workspace_prepare"
PLACEHOLDER = "{worktree}"
MAX_CONFIG_BYTES = 1024 * 1024
MAX_ARGV = 64
MAX_ARG_CHARS = 4096
TIMEOUT_SECONDS = 600.0
TAIL_BYTES = 4096
_ERROR_TAIL_CHARS = 200
RECEIPT_SCHEMA_ID = "aiworkhub.workspace_prepare.v1"
ENV_ALLOWLIST = frozenset({
    "PATH", "PATHEXT", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ", "HOME",
    "USER", "LOGNAME", "USERNAME", "USERPROFILE", "SYSTEMROOT", "SYSTEMDRIVE",
    "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR", "APPDATA", "LOCALAPPDATA",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
})


class WorkspacePrepareError(ValueError):
    """Typed refusal: ``workspace_prepare_<reason>:<detail>``."""

    def __init__(
        self, reason: str, detail: object = "", receipt: Mapping[str, Any] | None = None
    ) -> None:
        self.reason = reason
        self.receipt = dict(receipt) if receipt is not None else None
        super().__init__(f"workspace_prepare_{reason}:{str(detail)[:400]}")


def _invalid(reason: str, detail: object = "") -> WorkspacePrepareError:
    return WorkspacePrepareError(f"invalid:{reason}", detail)


def load_hook(repo: str | os.PathLike[str]) -> list[str] | None:
    """The declared argv, or ``None`` when no hook is configured."""
    path = Path(repo).joinpath(*CONFIG_RELATIVE_PATH)
    if not os.path.lexists(path):
        return None
    if path.is_symlink() or not path.is_file():
        raise _invalid("config_not_a_regular_file", path.name)
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        raise _invalid("config_unreadable", type(exc).__name__) from exc
    if len(raw) > MAX_CONFIG_BYTES:
        raise _invalid("config_too_large", f">{MAX_CONFIG_BYTES}")
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _invalid("config_not_json", type(exc).__name__) from exc
    if not isinstance(document, dict):
        raise _invalid("config_not_an_object", type(document).__name__)
    hook = document.get(CONFIG_KEY)
    if hook is None:
        return None
    return validate_hook(hook)


def validate_hook(hook: Any) -> list[str]:
    if not isinstance(hook, list):
        raise _invalid("not_an_argv_list", type(hook).__name__)
    if not hook or len(hook) > MAX_ARGV:
        raise _invalid("argv_length", f"{len(hook)} not in 1..{MAX_ARGV}")
    for arg in hook:
        if not isinstance(arg, str):
            raise _invalid("argument_not_a_string", type(arg).__name__)
        if "\x00" in arg:
            raise _invalid("nul_character", "")
        if len(arg) > MAX_ARG_CHARS:
            raise _invalid("argument_too_long", f">{MAX_ARG_CHARS}")
    if not hook[0].strip():
        raise _invalid("empty_executable", "")
    return list(hook)


def substitute(argv: Sequence[str], worktree: str | os.PathLike[str]) -> list[str]:
    root = os.fspath(worktree)
    return [arg.replace(PLACEHOLDER, root) for arg in argv]


def hook_env(
    base: Mapping[str, str] | None = None, *, worktree: str | os.PathLike[str]
) -> dict[str, str]:
    """The allowlisted coordinator environment plus ``AIWORKHUB_WORKTREE``."""
    source = os.environ if base is None else base
    env = {key: value for key, value in source.items() if key.upper() in ENV_ALLOWLIST}
    env["AIWORKHUB_WORKTREE"] = os.fspath(worktree)
    return env


def _group_kwargs() -> dict[str, Any]:
    if platform_io.is_windows():
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _kill_tree(process: Any) -> None:
    if platform_io.is_windows():
        taskkill = os.path.join(
            os.environ.get("SystemRoot") or r"C:\Windows", "System32", "taskkill.exe"
        )
        try:
            subprocess.run(
                [taskkill, "/T", "/F", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            process.kill()
        except OSError:
            pass
        return
    try:
        platform_io.signal_process_group(process.pid, graceful=False)
    except (ProcessLookupError, PermissionError):
        pass


def _tail(sink: Any) -> tuple[str, int]:
    sink.seek(0, os.SEEK_END)
    size = sink.tell()
    sink.seek(max(0, size - TAIL_BYTES))
    return sink.read(TAIL_BYTES).decode("utf-8", errors="replace"), size


def run_hook(
    argv: Sequence[str],
    worktree: str | os.PathLike[str],
    *,
    timeout: float = TIMEOUT_SECONDS,
    env: Mapping[str, str] | None = None,
    popen: Callable[..., Any] = subprocess.Popen,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Run the substituted argv once and return its receipt.

    Spawn failure, non-zero exit and timeout are receipts; only an ``OSError``
    from the temporary output sink propagates (``prepare_once`` types it).
    """
    started = clock()
    receipt: dict[str, Any] = {
        "schema_id": RECEIPT_SCHEMA_ID,
        "status": "spawn_failed",
        "returncode": None,
        "argv0": str(argv[0])[:240] if argv else "",
        "argc": len(argv),
        "timeout_seconds": timeout,
        "output_bytes": 0,
        "output_tail": "",
    }
    with tempfile.TemporaryFile() as sink:
        try:
            process = popen(
                list(argv),
                cwd=os.fspath(worktree),
                env=dict(env if env is not None else hook_env(worktree=worktree)),
                stdin=subprocess.DEVNULL,
                stdout=sink,
                stderr=subprocess.STDOUT,
                shell=False,
                **_group_kwargs(),
            )
        except (OSError, ValueError) as exc:
            receipt["output_tail"] = f"{type(exc).__name__}: {exc}"[:TAIL_BYTES]
            receipt["duration_ms"] = int((clock() - started) * 1000)
            return receipt
        try:
            returncode = process.wait(timeout=timeout)
            receipt["status"] = "succeeded" if returncode == 0 else "failed"
        except subprocess.TimeoutExpired:
            _kill_tree(process)
            returncode = process.wait()
            receipt["status"] = "timed_out"
        if not platform_io.is_windows():
            _kill_tree(process)  # reap anything the hook left in its group
        receipt["returncode"] = returncode
        receipt["output_tail"], receipt["output_bytes"] = _tail(sink)
    receipt["duration_ms"] = int((clock() - started) * 1000)
    return receipt


def receipt_path(state_dir: str | os.PathLike[str], worktree: str | os.PathLike[str]) -> Path:
    key = hashlib.sha256(os.path.realpath(os.fspath(worktree)).encode("utf-8")).hexdigest()
    return Path(state_dir) / f"workspace-prepare-{key[:32]}.json"


def _read_receipt(path: Path) -> dict[str, Any] | None:
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_CONFIG_BYTES + 1)
        document = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return document if isinstance(document, dict) else None


def _write_receipt(path: Path, receipt: Mapping[str, Any]) -> None:
    """Atomic 0600 write; ``OSError`` propagates after the temp is removed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(receipt, handle, sort_keys=True)
        platform_io.atomic_replace(temp, path)
    except OSError:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def prepare_once(
    repo: str | os.PathLike[str],
    worktree: str | os.PathLike[str],
    *,
    state_dir: str | os.PathLike[str],
    run: Callable[..., dict[str, Any]] = run_hook,
) -> dict[str, Any]:
    """Run the repo hook once for ``worktree``; raise unless it succeeded.

    An ``OSError`` from the hook's temporary output sink or from writing the
    receipt is a typed refusal too (``workspace_prepare_failed:<ErrName>``),
    never an untyped launch crash.
    """
    argv = load_hook(repo)
    if argv is None:
        return {"schema_id": RECEIPT_SCHEMA_ID, "status": "not_configured"}
    marker = receipt_path(state_dir, worktree)
    prior = _read_receipt(marker)
    if prior is not None and prior.get("status") == "succeeded":
        return {**prior, "reused": True}
    receipt: dict[str, Any] | None = None
    try:
        receipt = run(substitute(argv, worktree), worktree)
        _write_receipt(marker, receipt)
    except OSError as exc:
        raise WorkspacePrepareError("failed", type(exc).__name__, receipt) from exc
    status = str(receipt.get("status") or "unknown")
    if status != "succeeded":
        tail = str(receipt.get("output_tail") or "")[-_ERROR_TAIL_CHARS:]
        raise WorkspacePrepareError(
            status, f"exit={receipt.get('returncode')}:{tail}", receipt
        )
    return receipt


COMBINED_STATE_DIRNAME = ".aiworkhub-workspace-prepare"


def prepare_combined_tree(
    repo: str | os.PathLike[str],
    tree: Any,
    candidate: Iterable[str],
    *,
    changed: Callable[[Any], Iterable[str]],
    hash_path: Callable[[Path], str | None],
    failure: Callable[[str], Exception],
    run: Callable[..., dict[str, Any]] = run_hook,
    prefix: str = "combined_tree_",
) -> tuple[Any, dict[str, Any]]:
    """Run the hook once on a combined validation tree (NF-2026-02410).

    ``tree`` is the ``WorkerWorkspace`` dataclass of a tree whose candidate
    delta has already been checked.  The receipt lives under the tree's own
    ``home``, so it is removed with the tree and never reused by another one.
    Paths the hook adds or edits join ``workspace_baseline`` at their post-hook
    hash, so later ``changed_paths`` scope checks still observe only the
    candidate delta.  A hook that rewrites a candidate path is refused: the
    tree would no longer validate the candidate's bytes.  Every refusal is
    ``failure(prefix + "workspace_prepare_...")`` chained to the typed
    :class:`WorkspacePrepareError` (whose ``receipt`` keeps the exit code);
    ``prefix`` names the tree kind (NF-2026-02448).  The caller owns removing
    the tree.
    """
    root = Path(tree.path)
    paths = sorted(set(candidate))
    state_dir = Path(tree.home) / COMBINED_STATE_DIRNAME
    try:
        if load_hook(repo) is None:  # no hook: the tree stays exactly as built
            return tree, prepare_once(repo, root, state_dir=state_dir, run=run)
        before = {relative: hash_path(root / relative) for relative in paths}
        receipt = prepare_once(repo, root, state_dir=state_dir, run=run)
    except WorkspacePrepareError as exc:
        raise failure(prefix + str(exc)) from exc
    touched = [relative for relative in paths if hash_path(root / relative) != before[relative]]
    if touched:
        raise failure(
            prefix + "workspace_prepare_touched_candidate:" + ",".join(touched[:20])
        )
    created = sorted(set(changed(tree)) - set(paths))
    baseline = dict(tree.workspace_baseline)
    baseline.update({relative: hash_path(root / relative) for relative in created})
    return replace(tree, workspace_baseline=baseline), {**receipt, "baseline_paths": created}


# NF-2026-02501: kept here, out of worker_workspace (module size ratchet).
VALIDATION_TREE_COMMIT_MESSAGE = "aiworkhub: throwaway validation-tree commit (never promoted)"
_VALIDATION_TREE_COMMIT_CONFIG = (
    "-c", "user.name=aiworkhub", "-c", "user.email=aiworkhub@localhost",
    # Ambient config is unscrubbed: never prompt to sign, never auto-gc the shared store.
    "-c", "commit.gpgsign=false", "-c", "gc.auto=0",
    # --no-verify skips only pre-commit/commit-msg; a hooks path holding no hooks also
    # silences prepare-commit-msg, post-commit and reference-transaction.
    "-c", f"core.hooksPath={os.devnull}",
)

# NF-2026-03280: validation-tree objects leave the canonical object store with the tree.
# Mechanism chosen: STAGE, ADOPT, RECORD, DELETE.  Git has no per-worktree object store
# and ``_git_environment`` scrubs every GIT_* variable, so GIT_OBJECT_DIRECTORY cannot
# reach later git calls in the tree (status, diff, ``git show HEAD:F`` in tests) and a
# commit left only in a private directory would be a bad object there.  So the add and
# commit run with GIT_OBJECT_DIRECTORY (a directory beside ``worktree/``) plus
# GIT_ALTERNATE_OBJECT_DIRECTORIES (the canonical store), set only through
# ``validation_git_env`` which ``_git_environment`` merges -- the one place that builds
# the environment of these git calls.  Git then writes exactly the objects canonical
# lacks.  Those files are hard-linked into the canonical store (no overwrite) and
# recorded, with size and mtime, in a manifest beside the tree.  ``_rmtree_workspace_owned``
# calls ``remove_validation_objects`` before it deletes the tree directory: it deletes
# exactly the recorded files and the manifest last, so an interrupted removal is
# finished by the next ordinary cleanup of the tree directory.  An object that anything
# else wrote meanwhile (canonical accept commit of the same blob) is freshened by git,
# so its mtime no longer matches the record and it is kept, never deleted from under it.
VALIDATION_OBJECTS_MANIFEST = "validation-objects.json"
_STAGING_NAME = "validation-objects"
_MANIFEST_SCHEMA_ID = "aiworkhub.validation_objects.v1"
_MAX_MANIFEST_BYTES = 64 * 1024 * 1024
_OBJECT_ENTRY = re.compile(
    r"(?:[0-9a-f]{2}/[0-9a-f]{38,62}|pack/pack-[0-9a-f]{40,64}\.[a-z]{1,12})"
)
_OBJECT_ENV: ContextVar[Mapping[str, str]] = ContextVar(
    "aiworkhub_validation_tree_object_env", default=MappingProxyType({})
)


def validation_git_env() -> dict[str, str]:
    """Extra git environment of the call in progress; empty outside the tree commit."""
    return dict(_OBJECT_ENV.get())


def canonical_objects_dir(repo: str | os.PathLike[str]) -> Path:
    """The canonical repository's shared object store (no git process)."""
    from . import worker_workspace as ww

    return ww._common_git_dir(Path(repo)) / "objects"


def _fresh_staging_dir(tree_parent: Path) -> Path:
    staging = tree_parent / _STAGING_NAME
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    return staging


class ValidationObjectWindow:
    """Every object-writing git call of one validation tree writes into its own directory.

    Entering sets ``GIT_OBJECT_DIRECTORY`` (the staging directory beside the tree) plus
    ``GIT_ALTERNATE_OBJECT_DIRECTORIES`` (the canonical store) for the git calls made in
    the block, through ``validation_git_env``; leaving restores the scrubbed
    environment.  ``__enter__`` returns ``(canonical, staging)``.  Blocks nest: an
    inner one reuses the outer one's staging directory, so the intent-to-add empty blob
    that the index sync writes (``git add -N``) is staged with the commit's objects
    instead of leaking into the canonical store.  Adopting the staged objects is the
    caller's explicit last step (``_adopt_staged_objects``), after the last write.
    """

    def __init__(self, tree: Any) -> None:
        self._tree = tree
        self._token: Any = None

    def __enter__(self) -> tuple[Path, Path]:
        held = _OBJECT_ENV.get()
        if held:  # nested: the outermost window owns the staging directory
            return (
                Path(held["GIT_ALTERNATE_OBJECT_DIRECTORIES"]),
                Path(held["GIT_OBJECT_DIRECTORY"]),
            )
        canonical = canonical_objects_dir(self._tree.repo)
        staging = _fresh_staging_dir(Path(self._tree.path).parent)
        self._token = _OBJECT_ENV.set({
            "GIT_OBJECT_DIRECTORY": str(staging),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(canonical),
        })
        return canonical, staging

    def __exit__(self, *_exc: object) -> None:
        if self._token is not None:
            _OBJECT_ENV.reset(self._token)
            self._token = None


def _staged_entries(staging: Path) -> list[tuple[str, int, int]]:
    """``(relative, size, mtime_ns)`` of every finished object file under ``staging``."""
    found: list[tuple[str, int, int]] = []
    for fanout in sorted(os.listdir(staging)):
        directory = staging / fanout
        if directory.is_symlink() or not directory.is_dir():
            continue
        for name in sorted(os.listdir(directory)):
            relative = f"{fanout}/{name}"
            path = directory / name
            if _OBJECT_ENTRY.fullmatch(relative) and path.is_file() and not path.is_symlink():
                info = path.lstat()
                found.append((relative, info.st_size, info.st_mtime_ns))
    return found


def _adopt_staged_objects(
    tree_parent: Path, staging: Path, canonical: Path, *, prefix: str,
    failure: Callable[[str], Exception],
) -> None:
    """Record, then hard-link, the new objects into the canonical store."""
    entries = _staged_entries(staging)
    if not entries:
        return
    manifest = tree_parent / VALIDATION_OBJECTS_MANIFEST
    document = {
        "schema_id": _MANIFEST_SCHEMA_ID, "objects_dir": str(canonical),
        # Packs (blobs over core.bigFileThreshold) are never deleted: git freshens only the
        # .pack of a shared one, so its .idx would go and make the pack unreadable.
        "entries": [list(entry) for entry in entries if not entry[0].startswith("pack/")],
    }
    try:
        # Recorded first: a crash between link and record would leak, never corrupt.
        scratch = manifest.with_name(manifest.name + ".tmp")
        scratch.write_text(json.dumps(document), encoding="utf-8")
        platform_io.atomic_replace(scratch, manifest)
        for relative, _size, _mtime in entries:
            destination = canonical / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            source = staging / relative
            try:
                os.link(source, destination)
            except FileExistsError:
                continue  # not new: someone else's object, never ours to delete
            except OSError:  # another volume, or a filesystem without hard links
                # A plain copy has its own mtime, so it never matches the record: it stays
                # until ``git gc`` collects it, as every validation object did before.
                part = destination.with_name(f"tmp_obj_{destination.name}")
                shutil.copyfile(source, part)
                platform_io.atomic_replace(part, destination)
    except OSError as exc:
        raise failure(f"{prefix}validation_objects_failed:adopt:{type(exc).__name__}") from exc
    shutil.rmtree(staging, ignore_errors=True)  # leftovers go with the tree directory


def remove_validation_objects(
    tree_root: Path, *, error: Callable[[str], Exception]
) -> None:
    """Delete exactly the objects recorded for the tree at ``tree_root``, then the record.

    Absent manifest: nothing to do.  An unreadable or malformed manifest refuses
    (``error``) rather than guessing.  A file that is gone, or whose size or mtime no
    longer matches the record (rewritten or freshened by another writer), is kept.
    """
    manifest = tree_root / VALIDATION_OBJECTS_MANIFEST
    if not manifest.is_file():
        return
    from . import worker_workspace as ww

    try:
        if manifest.stat().st_size > _MAX_MANIFEST_BYTES:
            raise ValueError("too_large")
        document = json.loads(manifest.read_text(encoding="utf-8"))
        objects = Path(document["objects_dir"])
        entries = [(str(a), int(b), int(c)) for a, b, c in document["entries"]]
        if document["schema_id"] != _MANIFEST_SCHEMA_ID or not objects.is_absolute():
            raise ValueError("schema")
        if any(_OBJECT_ENTRY.fullmatch(relative) is None for relative, _s, _m in entries):
            raise ValueError("entry")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise error(f"validation_objects_manifest_invalid:{type(exc).__name__}") from exc
    for relative, size, mtime_ns in entries:
        target = objects / relative
        try:
            info = target.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or (info.st_size, info.st_mtime_ns) != (size, mtime_ns):
            continue
        # Taken aside before the delete: a freshen that came after the check above shows in
        # the moved file, and a git that needs the object later writes it again.
        aside = target.with_name(f"tmp_obj_{target.name}")  # ``git prune`` drops a leftover
        try:
            platform_io.atomic_replace(target, aside)
            if aside.lstat().st_mtime_ns != mtime_ns and not target.exists():
                platform_io.atomic_replace(aside, target)
                continue
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise error(
                f"validation_objects_remove_failed:{relative}:{type(exc).__name__}"
            ) from exc
        target = aside
        try:
            target.unlink()
        except PermissionError:
            ww._repair_removal_permissions(str(target))  # read-only object file (Windows)
            try:
                target.unlink(missing_ok=True)
            except PermissionError as exc:
                # The adopted object is a hard link (st_nlink == 2), so the permission
                # repair above rightly leaves its mode alone; git writes object files
                # read-only, which Windows refuses to unlink.  Clear the attribute and
                # delete instead; if that fails too the manifest stays and refuses.
                if not ww._windows_delete_ignoring_readonly(str(target)):
                    raise error(
                        f"validation_objects_remove_failed:{relative}:{type(exc).__name__}"
                    ) from exc
        except FileNotFoundError:
            continue
    manifest.unlink(missing_ok=True)


def commit_validation_tree(
    tree: Any,
    overlaid_paths: Iterable[str],
    *,
    prefix: str,
    failure: Callable[[str], Exception] | None = None,
) -> str:
    """One throwaway commit of a hub-owned validation tree's overlay (NF-2026-02501).

    Detached HEAD must equal ``tree.base_oid``; exactly ``overlaid_paths`` are
    staged; ``changed_paths`` keeps diffing against ``base_oid``.  Returns the oid.
    """
    # Lazy, like worker_workspace's own imports of this module; the git runner, HEAD
    # reader and index sync are reached through it, so tests fake them there.
    from . import worker_workspace as ww

    failure = failure or ww.WorkspaceError
    root = Path(tree.path)
    try:
        head = ww._isolated_worktree_base_oid(tree.repo, root)
    except ww.WorkspaceError as exc:
        raise failure(f"{prefix}validation_commit_refused:{exc}") from exc
    if not tree.base_oid or head != tree.base_oid:
        raise failure(f"{prefix}validation_commit_refused:head_not_base:{head}")
    paths = sorted({ww._relative_repo_path(value) for value in overlaid_paths})
    # NF-2026-03280: the caller may already hold the window (the intent-to-add empty blob
    # of its index sync is then staged too); otherwise this commit opens its own.
    with ValidationObjectWindow(tree) as (canonical, staging):
        # Overlaid deletions leave the index here (``git add -A`` cannot name them).
        ww.sync_candidate_index(tree, paths, prefix=prefix, failure=failure)
        present = [relative for relative in paths if os.path.lexists(root / relative)]

        def _git(argv: list[str], step: str, input_text: str | None = None) -> str:
            return ww._validation_tree_git(
                root, argv, step, phase="validation_tree_commit",
                label=f"{prefix}validation_commit_failed", failure=failure,
                input_text=input_text,
            )

        if present:
            # -f (NF-2026-02605): the overlay list is hub-authoritative, so ignore
            # rules (e.g. a candidate .gitignore over canonical untracked files) must
            # not drop a path from it -- same reason sync_candidate_index uses add -N -f.
            _git(
                ["git", "--literal-pathspecs", "add", "-A", "-f",
                 "--pathspec-from-file=-", "--pathspec-file-nul"],
                "add", input_text="\x00".join(present) + "\x00",
            )
        _git(
            ["git", *_VALIDATION_TREE_COMMIT_CONFIG, "commit", "--no-verify", "--allow-empty",
             "-q", "-m", VALIDATION_TREE_COMMIT_MESSAGE],
            "commit",
        )
    # NF-2026-03280: the tree's own later git calls need the new objects in the shared store.
    _adopt_staged_objects(root.parent, staging, canonical, prefix=prefix, failure=failure)
    try:
        committed = ww._isolated_worktree_base_oid(tree.repo, root)
    except ww.WorkspaceError as exc:
        raise failure(f"{prefix}validation_commit_failed:head:{exc}") from exc
    if committed == head:
        raise failure(f"{prefix}validation_commit_failed:head_unmoved:{head}")
    return committed
