"""Card ``read_roots``: host directories a provider worker may READ (NF-2026-01857).

A card declares up to ``MAX_READ_ROOTS`` absolute directories outside its
worktree (runtime data a worker must read).  ``validate_read_roots`` is the one
validator, run at create and again at launch; ``read_root_grants`` turns the
validated roots into persistent ``read_execute`` AppContainer grants.

This module has no package-level imports, so the direct-script worker
supervisor can import it.
"""

from __future__ import annotations

import os
import shutil
import string
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Imported lazily in read_root_grants: validation must work where the Windows
# AppContainer module cannot be imported, and the direct-script supervisor
# needs the try/except spelling there.

if TYPE_CHECKING:
    from .windows_appcontainer import ContainerGrant

MAX_READ_ROOTS = 16
_PATH_ECHO_CHARS = 240
_FORBIDDEN_COMPONENTS = frozenset({".git", ".aiworkhub"})
PROFILE_SECRET_RELATIVE_PATHS = (
    ".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker", ".claude", ".codex",
    os.path.join(".config", "gh"),
    os.path.join("AppData", "Roaming", "gh"),
    os.path.join("AppData", "Roaming", "Microsoft", "Credentials"),
    os.path.join("AppData", "Local", "Microsoft", "Credentials"),
    os.path.join("AppData", "Roaming", "Microsoft", "Protect"),
    os.path.join(".local", "share", "kilo"),  # kilo_auth.py provider credential
)


def _invalid(reason: str, detail: object) -> ValueError:
    return ValueError(f"read_root_invalid:{reason}:{str(detail)[:_PATH_ECHO_CHARS]}")


def _key(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.normpath(os.fspath(path)))


def _real_key(path: str | os.PathLike[str]) -> str:
    # realpath: a junction or symlink must not hide that a root lies in a writable tree.
    return os.path.normcase(os.path.realpath(path))


def _contains(parent: str, child: str) -> bool:
    return child == parent or child.startswith(parent.rstrip("\\/") + os.sep)


def _nearest_git_ancestor(key: str) -> str | None:
    current = key
    while True:
        if os.path.lexists(os.path.join(current, ".git")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def _check_syntax(item: Any) -> str:
    if not isinstance(item, str):
        raise _invalid("not_a_string", type(item).__name__)
    if not item.strip():
        raise _invalid("empty", "")
    if "\x00" in item:
        raise _invalid("nul_character", item.replace("\x00", "\\x00"))
    # Any mix of the two separators in the first two characters (``/\?\C:``,
    # ``\/server``) normalizes to a UNC or device path on Windows.
    if item[:2].replace("/", "\\") == "\\\\":
        raise _invalid("unc_or_device_path", item)
    drive, rest = os.path.splitdrive(item)
    if not os.path.isabs(item) or (os.name == "nt" and (not drive or rest[:1] not in ("\\", "/"))):
        raise _invalid("not_absolute", item)
    return os.path.normpath(item)


def _check_root(root: str, *, repo_key: str, home_key: str) -> str:
    if not os.path.isdir(root):
        raise _invalid("not_an_existing_directory", root)
    key = _key(root)
    if _real_key(root) != key:
        raise _invalid("reparse_point", root)
    if os.path.dirname(key) == key:
        raise _invalid("volume_root", root)
    if any(part.casefold() in _FORBIDDEN_COMPONENTS for part in Path(root).parts):
        raise _invalid("forbidden_component", root)
    if _contains(key, repo_key):
        raise _invalid("contains_repo_root", root)
    if _contains(key, home_key):
        raise _invalid("contains_home", root)
    for relative in PROFILE_SECRET_RELATIVE_PATHS:
        secret = _key(os.path.join(home_key, relative))
        # A root above a secret directory exposes it exactly as a root inside it.
        if _contains(secret, key) or _contains(key, secret):
            raise _invalid("profile_secret", root)
    git_root = _nearest_git_ancestor(key)
    if git_root is not None and git_root != repo_key:
        raise _invalid("foreign_git_repository", root)
    return root


def validate_read_roots(raw: Any, *, repo_root: str | os.PathLike[str]) -> list[str]:
    """Normalized, deduplicated roots with nested ones collapsed to the outer.

    Raises ``ValueError('read_root_invalid:<reason>:<path>')``.  ``None`` and an
    empty list are the no-roots case and return ``[]``.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _invalid("not_a_list", type(raw).__name__)
    if len(raw) > MAX_READ_ROOTS:
        raise _invalid("too_many", f"{len(raw)}>{MAX_READ_ROOTS}")
    repo_key = _real_key(repo_root)
    home_key = _real_key(Path.home())
    checked: dict[str, str] = {}
    for item in raw:
        root = _check_root(_check_syntax(item), repo_key=repo_key, home_key=home_key)
        checked.setdefault(_key(root), root)
    return [
        root
        for key, root in checked.items()
        if not any(other != key and _contains(other, key) for other in checked)
    ]


def read_root_grants(
    roots: Sequence[str], *, covered: Sequence[str] = ()
) -> list[ContainerGrant]:
    """Persistent read/execute on each root, like ``Toolchain.read_grants``.

    Not used on ``SEEDED_READ_ROOT_BACKEND`` (NF-2026-03178): there every root is
    a worktree copy and the launcher sends the supervisor no ``read_roots``, so
    no host ACE is created.  Kept for a backend that grants a host path.

    ``covered`` is what the request already lets the container write; a root
    inside it or containing it is refused.  Persistent because a revoke strips
    every ACE of the container SID on that path and would break a concurrent
    sibling worker; read_execute because it is the only access that may persist.
    """
    try:
        from . import windows_appcontainer
    except ImportError:  # direct-script entrypoint (worker_supervisor)
        import windows_appcontainer  # type: ignore[no-redef]

    writable = [_real_key(path) for path in covered]
    for root in roots:
        key = _real_key(root)
        if key != _key(root):
            raise windows_appcontainer.AppContainerError(
                windows_appcontainer.AppContainerReason.INVALID_REQUEST,
                detail=f"a read root became a reparse point before the grant: {root!r}.",
            )
        if any(_contains(w, key) or _contains(key, w) for w in writable):
            raise windows_appcontainer.AppContainerError(
                windows_appcontainer.AppContainerReason.INVALID_REQUEST,
                detail=f"a read root the container can write is never granted: {root!r}.",
            )
    return windows_appcontainer.outside_system_trees([
        windows_appcontainer.ContainerGrant(root, "read_execute", persistent=True)
        for root in roots
    ])


# NF-2026-03047: a Windows AppContainer provider cannot open a read root through
# its host path.  Its own path resolution stats every ancestor, and the
# directories between the repository root and the read root (for example a
# gitignored ``.scratch``) carry no ACE for the container SID; the canonical
# repository is also a private path for the worker tools.  Widening the grant
# to those ancestors is forbidden, so on that backend every in-repository root
# is seeded into the worktree as bounded copies (the read_first seed path) and
# the prompt names the worktree-relative directories; any root that cannot be
# seeded refuses the launch before a provider starts.  Other backends are
# untouched: :func:`plan_read_root_seed` returns ``([], owner_prompt)``.
#
# NF-2026-03164: a root OUTSIDE the repository is made an in-repository root
# first: its files are copied (after the same walk, refusals and shared caps)
# into ``<repo>/.scratch/read_roots/<request_id>/<n>-<basename>/`` and then take
# the seed path above.  ``.scratch/`` is git-excluded, so the copies are never a
# candidate change, and the launcher deletes the staging directory as soon as
# the workspace exists (or the launch is refused).  No host ACL is touched.
#
# NF-2026-03178: because every root is a worktree copy on this backend, the
# launcher leaves ``read_roots`` out of the supervisor spec there; the
# supervisor would otherwise add a persistent inheritable ACE for the shared
# worker SID on the host folder.  :func:`read_root_grants` is therefore not
# reached on this backend.
SEEDED_READ_ROOT_BACKEND = "windows_appcontainer"
READ_ROOT_SEED_KEY = "_read_root_seed_inputs"
MAX_SEEDED_READ_ROOT_FILES = 512
# NF-2026-03302: staging, seeding, diffing and deleting took 0.6 s for 32 MiB and
# 2.6 s for 256 MiB on a slow disk, so the cap bounds disk space, not time.
MAX_SEEDED_READ_ROOT_BYTES = 256 * 1024 * 1024
READ_ROOT_SEED_REFUSAL = "read_roots_windows_unreadable"
READ_ROOT_STAGE_DIR = ".scratch/read_roots"
_GLOB_CHARACTERS = frozenset("*?[")
_STAGE_NAME_CHARS = frozenset(string.ascii_letters + string.digits + "._-")
_STAGE_NAME_MAX = 64


def _seed_refused(cause: str, detail: object) -> ValueError:
    return ValueError(
        f"{READ_ROOT_SEED_REFUSAL}:{cause}:{str(detail)[:_PATH_ECHO_CHARS]}"
    )


def _raise_walk_error(exc: OSError) -> None:
    # os.walk skips an unreadable directory by default; an unread input blocks.
    raise exc


def _repo_relative(path: str, repo_real: str) -> str:
    return os.path.relpath(os.path.realpath(path), repo_real).replace(os.sep, "/")


def read_root_stage_token(value: object) -> bool:
    """True for a plain request-id token: ``[A-Za-z0-9._-]``, no edge dot, no ``..``."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= 128
        and ".." not in value
        and not value.startswith(".")
        and not value.endswith(".")
        and all(ch in _STAGE_NAME_CHARS for ch in value)
    )


def _stage_basename(root: str) -> str:
    base = os.path.basename(os.path.normpath(root))
    clean = "".join(ch if ch in _STAGE_NAME_CHARS else "_" for ch in base)
    # Never a leading dot; no trailing dot either (Windows would drop it).
    return clean.strip(".")[:_STAGE_NAME_MAX] or "root"


def _stage_parent(repo_real: str) -> str:
    return os.path.join(repo_real, *READ_ROOT_STAGE_DIR.split("/"))


def remove_read_root_stage(repo_root: str | os.PathLike[str], request_id: str) -> None:
    """Delete ``<repo>/.scratch/read_roots/<request_id>``, and nothing else.

    The one deletion helper for the staging directory.  A request id that is
    not a plain token (empty, a separator, ``..``) and a staging path that
    resolves elsewhere (a link) are refused; an absent directory is a no-op.
    """
    if not read_root_stage_token(request_id):
        raise ValueError(
            f"read_root_stage_invalid_request_id:{str(request_id)[:_PATH_ECHO_CHARS]}"
        )
    target = os.path.join(_stage_parent(os.path.realpath(repo_root)), request_id)
    if not os.path.lexists(target):
        return
    if os.path.islink(target) or _real_key(target) != _key(target):
        raise ValueError(f"read_root_stage_is_a_link:{target[:_PATH_ECHO_CHARS]}")
    shutil.rmtree(target)


def read_root_seed_is_staged(seeded: Sequence[str], request_id: str) -> bool:
    """True when ``seeded`` holds files staged for ``request_id``."""
    prefix = f"{READ_ROOT_STAGE_DIR}/{request_id}/"
    return any(path.startswith(prefix) for path in seeded)


def discard_read_root_stage(repo_root: str | os.PathLike[str], request_id: str) -> None:
    """:func:`remove_read_root_stage` for an error path: never raises.

    A delete that fails here is retried (and refused) by the strict call the
    launcher makes once the workspace exists, so it cannot be lost silently.
    """
    with suppress(OSError, ValueError):
        remove_read_root_stage(repo_root, request_id)


@contextmanager
def read_root_stage_guard(
    repo_root: str | os.PathLike[str], request_id: str, *, active: bool
) -> Iterator[None]:
    """Leave no staging directory when the guarded block exits, however it exits.

    The delete never lets a cleanup error replace the error already in flight.
    The launcher wraps both the span between planning and ``create_workspace``
    and ``create_workspace`` itself in it.
    """
    try:
        yield
    finally:
        if active:
            discard_read_root_stage(repo_root, request_id)


def _seed_directory(
    index: int,
    root: str,
    *,
    repo_real: str,
    repo_key: str,
    request_id: str | None,
) -> tuple[str, bool]:
    """``(worktree-relative directory, is_outside)`` of one read root."""
    key = _real_key(root)
    if key == repo_key or _contains(key, repo_key):
        raise _seed_refused("outside_repository", root)
    if _contains(repo_key, key):
        return _repo_relative(root, repo_real), False
    if request_id is None or not read_root_stage_token(request_id):
        raise _seed_refused("stage_request_id_invalid", request_id)
    return f"{READ_ROOT_STAGE_DIR}/{request_id}/{index}-{_stage_basename(root)}", True


def _root_files(root: str) -> Iterator[str]:
    """Every regular file beneath ``root``; raises the typed refusal otherwise."""
    for dirpath, dirnames, filenames in os.walk(
        root, followlinks=False, onerror=_raise_walk_error
    ):
        dirnames.sort()
        for name in (*dirnames, *filenames):
            path = os.path.join(dirpath, name)
            if name.casefold() in _FORBIDDEN_COMPONENTS:
                raise _seed_refused("forbidden_component", path)
            if os.path.islink(path) or _real_key(path) != _key(path):
                raise _seed_refused("link_beneath_root", path)
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            if not os.path.isfile(path):
                raise _seed_refused("not_a_regular_file", path)
            yield path


def _stage_copies(
    repo_root: str | os.PathLike[str],
    request_id: str,
    copies: Sequence[tuple[str, str, int]],
) -> None:
    """Copy ``(source, repo-relative destination, size)``; a failure leaves nothing."""
    repo_real = os.path.realpath(repo_root)
    source = ""
    try:
        remove_read_root_stage(repo_root, request_id)  # a stale stage of this id
        parent = _stage_parent(repo_real)
        os.makedirs(parent, exist_ok=True)
        if _real_key(parent) != _key(parent):
            raise OSError("stage parent is a link")
        for source, relative, size in copies:
            destination = os.path.join(repo_real, *relative.split("/"))
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            shutil.copyfile(source, destination)
            if os.path.getsize(destination) != size:
                raise OSError("read root file changed while it was copied")
    except OSError as exc:
        with suppress(OSError, ValueError):
            remove_read_root_stage(repo_root, request_id)
        raise _seed_refused("unreadable", f"{source}:{type(exc).__name__}") from exc
    except BaseException:
        with suppress(OSError, ValueError):
            remove_read_root_stage(repo_root, request_id)
        raise


def read_root_seed_paths(
    roots: Sequence[str],
    *,
    repo_root: str | os.PathLike[str],
    max_files: int = MAX_SEEDED_READ_ROOT_FILES,
    max_bytes: int = MAX_SEEDED_READ_ROOT_BYTES,
    request_id: str | None = None,
    stage: bool = True,
) -> list[str]:
    """Sorted repo-relative POSIX paths of every regular file beneath ``roots``.

    ``roots`` are already validated (:func:`validate_read_roots`).  A root
    outside the repository needs ``request_id``: its files are walked like any
    other root, then (``stage=True``) copied under
    ``.scratch/read_roots/<request_id>/<n>-<basename>/`` after every root and
    both caps were checked, and the returned paths name the copies.  With
    ``stage=False`` nothing is created.  Raises
    ``ValueError('read_roots_windows_unreadable:<cause>:<detail>')`` for the
    repository root itself, a link, special file or ``.git``/``.aiworkhub``
    entry beneath a root, a path the seed would expand as a glob, an
    unreadable entry, or past ``max_files`` / ``max_bytes`` over all roots
    together (checked while walking, so the work stops at the cap).
    """
    repo_key = _real_key(repo_root)
    repo_real = os.path.realpath(repo_root)
    seeded: set[str] = set()
    copies: list[tuple[str, str, int]] = []
    total_bytes = 0
    largest = (0, "", "")
    for index, root in enumerate(roots):
        directory, outside = _seed_directory(
            index, root, repo_real=repo_real, repo_key=repo_key, request_id=request_id
        )
        try:
            for path in _root_files(root):
                if outside:
                    below = os.path.relpath(path, root).replace(os.sep, "/")
                    relative = f"{directory}/{below}"
                else:
                    relative = _repo_relative(path, repo_real)
                if any(ch in _GLOB_CHARACTERS for ch in relative):
                    raise _seed_refused("glob_character_in_path", relative)
                if relative in seeded:
                    continue
                seeded.add(relative)
                if len(seeded) > max_files:
                    raise _seed_refused("file_limit", f"{len(seeded)}>{max_files}")
                size = os.stat(path).st_size
                total_bytes += size
                largest = max(largest, (size, path, root))
                if total_bytes > max_bytes:
                    size, path, root = largest
                    name = os.path.relpath(path, os.path.dirname(root)).replace(os.sep, "/")
                    raise _seed_refused(
                        "byte_limit", f"{total_bytes}>{max_bytes}:largest_file={size}:{name}"
                    )
                if outside:
                    copies.append((path, relative, size))
        except OSError as exc:
            raise _seed_refused("unreadable", f"{root}:{type(exc).__name__}") from exc
    if stage and copies:
        assert request_id is not None  # _seed_directory refused an outside root without it
        _stage_copies(repo_root, request_id, copies)
    return sorted(seeded)


READ_ROOTS_HINT = (
    "on Windows every file below a read root is copied into the worker's worktree; "
    f"name a folder of at most {MAX_SEEDED_READ_ROOT_BYTES >> 20} MiB and "
    f"{MAX_SEEDED_READ_ROOT_FILES} files that holds only what the worker itself reads, "
    "or leave the root out when only the manager uses it"
)


def refuse_unseedable_read_roots(
    roots: Sequence[str],
    *,
    repo_root: str | os.PathLike[str],
    windows: bool | None = None,
) -> None:
    """The launch's own seed check, run when the card is created (NF-2026-03302).

    Copies nothing.  A no-op off Windows, where a read root is granted in place.
    Raises the launch's ``read_roots_windows_unreadable`` refusal, plus a
    ``fields`` mapping that the create reply carries.
    """
    from .platform_io import is_windows  # lazy: a direct script has no package

    if not (is_windows() if windows is None else windows):
        return
    try:
        read_root_seed_paths(roots, repo_root=repo_root, request_id="create", stage=False)
    except ValueError as exc:
        exc.fields = {"read_roots_hint": READ_ROOTS_HINT}  # type: ignore[attr-defined]
        raise


def read_root_seed_note(
    roots: Sequence[str],
    seeded: Sequence[str],
    *,
    repo_root: str | os.PathLike[str],
    request_id: str | None = None,
) -> str:
    """Prompt lines mapping each host read root to its worktree-relative copy."""
    repo_real = os.path.realpath(repo_root)
    repo_key = _real_key(repo_root)
    lines = [
        "READ_ROOTS_ON_THIS_HOST (NF-2026-03047): this AppContainer worker cannot "
        "open the card read_roots through their host paths. Each one was copied "
        "into this worktree at launch; read these worktree-relative directories "
        "instead and never edit them:",
    ]
    for index, root in enumerate(roots):
        relative, _outside = _seed_directory(
            index, root, repo_real=repo_real, repo_key=repo_key, request_id=request_id
        )
        count = sum(
            1 for path in seeded if path == relative or path.startswith(relative + "/")
        )
        lines.append(
            f"- {root[:_PATH_ECHO_CHARS]} -> {relative[:_PATH_ECHO_CHARS]}/ ({count} files)"
        )
    return "\n".join(lines)


def plan_read_root_seed(
    backend: str,
    roots: Sequence[str],
    *,
    repo_root: str | os.PathLike[str],
    owner_prompt: str,
    owner_prompt_cap: int,
    max_files: int = MAX_SEEDED_READ_ROOT_FILES,
    max_bytes: int = MAX_SEEDED_READ_ROOT_BYTES,
    request_id: str | None = None,
    stage: bool = True,
) -> tuple[list[str], str]:
    """``(seed paths, owner prompt)`` for one launch; a no-op off AppContainer.

    The owner prompt gains :func:`read_root_seed_note`; a note that would push
    it past ``owner_prompt_cap`` bytes is refused as ``owner_prompt_limit``.
    ``request_id`` is required only when a root lies outside the repository;
    ``stage=False`` (a launch that will be refused anyway) copies nothing.  A
    refusal after the copies were made removes them again.  Planning creates no
    directory when every root is inside the repository.
    """
    if backend != SEEDED_READ_ROOT_BACKEND or not roots:
        return [], owner_prompt
    seeded = read_root_seed_paths(
        roots,
        repo_root=repo_root,
        max_files=max_files,
        max_bytes=max_bytes,
        request_id=request_id,
        stage=stage,
    )
    try:
        note = read_root_seed_note(
            roots, seeded, repo_root=repo_root, request_id=request_id
        )
        extra = owner_prompt.strip()
        combined = f"{extra}\n\n{note}" if extra else note
        size = len(combined.encode("utf-8"))
        if size > owner_prompt_cap:
            raise _seed_refused("owner_prompt_limit", f"{size}>{owner_prompt_cap}")
    except BaseException:
        if stage and request_id is not None and read_root_stage_token(request_id):
            with suppress(OSError, ValueError):
                remove_read_root_stage(repo_root, request_id)
        raise
    return seeded, combined
