"""Expose a repository's installed dependency directories in card trees (NF-2026-03088).

A card tree holds only tracked files, so ``node_modules`` and ``vendor`` are
absent and a repository with npm or Composer dependencies cannot run its own
tests.  :func:`link` points each tree's missing dependency directory at the
canonical, git-ignored, installed one -- a junction on Windows, a symlink
elsewhere.  Nothing is copied or downloaded.

The links made are recorded in one small file in the tree's ``home`` (written
*before* any link exists), so :func:`unlink` -- called first by every deletion
of such a tree -- removes exactly them, one entry at a time and never
recursively.  When a link cannot be removed the deletion is refused with a
named reason, so nothing below the canonical directory is ever removed.

Sandboxes grant the canonical directory, never the link, read-only
(:func:`grant_targets`), so a write through the link fails there.  Host lane
commands run without a sandbox, so :func:`link` makes nothing when any command
of the card (:func:`card_commands`, host lane included) runs a package manager
with a verb that may rewrite the installed tree.

A repository may name more directories to link (NF-2026-03106) in the
canonical ``project.json`` (:func:`configured_dirs`); they follow the same
rules and are always read from the canonical repository, never from a tree.
"""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import shlex
import shutil
import stat
import subprocess
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from .platform_io import atomic_replace, is_windows

RECORD_NAME = ".aiworkhub-dependency-links.json"
RECORD_SCHEMA_ID = "aiworkhub.dependency_links.v1"
# Tracked manifest name -> the installed directory next to it.
DEPENDENCY_DIRS: Mapping[str, str] = {"package.json": "node_modules", "composer.json": "vendor"}
NPM_LOCKFILES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml")
_NPM_INSTALLERS = {"package-lock.json": "npm ci", "yarn.lock": "yarn install", "pnpm-lock.yaml": "pnpm install"}
# Files a package manager rewrites on every install; their digest is the install identity.
INSTALL_MARKERS: Mapping[str, tuple[str, ...]] = {
    "node_modules": (".package-lock.json", ".yarn-integrity", ".modules.yaml", ".yarn-state.yml"),
    "vendor": ("composer/installed.json",),
}
PACKAGE_MANAGERS = frozenset({"npm", "pnpm", "yarn", "composer"})
READ_ONLY_VERBS = frozenset({"test", "t", "run", "run-script", "exec"})
_VALUE_OPTIONS = frozenset(
    {"--prefix", "-C", "--dir", "--cwd", "--working-dir", "-d", "--filter", "-F", "--workspace", "-w"}
)
_SHELL_PUNCTUATION = ";&|()`"
_EXECUTABLE_SUFFIXES = (".cmd", ".exe", ".bat", ".ps1", ".phar")
_JUNCTION_TAG = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT
MAX_MANIFESTS = 512
MAX_LINKS = 4096
# NF-2026-03106: ``"linked_dirs": [...]`` in the canonical .aiworkhub/config/project.json.
LINKED_DIRS_KEY = "linked_dirs"
MAX_LINKED_DIRS = 32
GIT_TIMEOUT_SECONDS = 60.0


class DependencyTreeError(OSError):
    """A recorded dependency link could not be removed; its tree must stay."""


# ---------------------------------------------------------------- filesystem


def _is_junction(path: str | os.PathLike[str]) -> bool:
    probe = getattr(os.path, "isjunction", None)  # Python >= 3.12
    if probe is not None:
        return bool(probe(path))
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return getattr(info, "st_reparse_tag", 0) == _JUNCTION_TAG


def is_link(path: str | os.PathLike[str]) -> bool:
    """A symlink or a Windows junction (``os.path.islink`` misses the latter)."""
    return os.path.islink(path) or _is_junction(path)


def _is_real_dir(path: str | os.PathLike[str]) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not is_link(path)


def _is_regular_file(path: str | os.PathLike[str]) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _key(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(path))


def _within(path: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    child, base = _key(path), _key(root)
    try:
        return os.path.commonpath([child, base]) == base
    except ValueError:  # different drives
        return False


def _same_target(link_path: Path, target: str) -> bool:
    return os.path.normcase(os.path.realpath(link_path)) == os.path.normcase(
        os.path.realpath(target)
    )


def _safe_relative(value: object) -> str:
    text = str(value or "")
    parts = PurePosixPath(text).parts
    if not parts or text.startswith("/") or ".." in parts or ntpath.splitdrive(text)[0]:
        return ""
    if is_windows() and "\\" in text:  # one POSIX part, but Windows walks it
        return ""
    return text


def _make_link(target: str, link_path: Path, tree: Path | None = None) -> None:
    if is_windows():
        import _winapi

        _winapi.CreateJunction(str(target), str(link_path))
        return
    if tree is not None and _within(target, tree):
        # A workspace entry stays relative: a sandbox mounts the tree elsewhere.
        target = os.path.relpath(target, link_path.parent)
    os.symlink(str(target), str(link_path), target_is_directory=True)


def _remove_link(path: Path) -> None:
    """Remove the link itself: ``os.rmdir`` for a junction, ``os.unlink`` for a symlink."""
    if _is_junction(path) or (is_windows() and os.path.isdir(path)):
        os.rmdir(path)
    else:
        os.unlink(path)


def record_path(tree: str | os.PathLike[str]) -> Path:
    """The record of ``tree``'s links: in its ``home``, never inside the tree."""
    return Path(tree).parent / "home" / RECORD_NAME


def _read_record(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("schema_id") != RECORD_SCHEMA_ID:
        return None
    return payload


def _tree_record(tree: str | os.PathLike[str]) -> dict[str, Any] | None:
    path = record_path(tree)
    if not _is_regular_file(path):
        return None
    payload = _read_record(path)
    if payload is None or _key(str(payload.get("tree") or "")) != _key(Path(tree).resolve()):
        return None
    return payload


def _write_record(path: Path, payload: Mapping[str, Any]) -> None:
    scratch = path.with_name(path.name + ".tmp")
    scratch.unlink(missing_ok=True)  # the home is writable: never write through a planted link
    with open(scratch, "x", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, indent=2, sort_keys=True))
    atomic_replace(scratch, path)


# ------------------------------------------------------------ command guard


def _manager(token: str) -> str:
    name = ntpath.basename(token).lower()
    for suffix in _EXECUTABLE_SUFFIXES:
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name if name in PACKAGE_MANAGERS else ""


def card_commands(card: Mapping[str, Any]) -> list[str]:
    """Every command ``card`` runs in its trees: ``validation`` rows and ``host_commands`` argv lists."""
    return [
        *(str(row) for row in card.get("validation") or ()),
        *(shlex.join(str(part) for part in argv) for argv in card.get("host_commands") or ()),
    ]


def _shell_string(token: str) -> bool:
    """A quoted argument that is itself shell text naming a manager (``sh -c "npm ci"``).

    The path of the manager itself (``"C:/Program Files/nodejs/npm.cmd"``) is not.
    """
    text = token.lower()
    if _manager(token):
        text = text[: -len(ntpath.basename(text))]
    return any(char.isspace() or char in _SHELL_PUNCTUATION for char in text) and any(
        name in text for name in PACKAGE_MANAGERS
    )


def mutating_command(commands: Iterable[Any]) -> str:
    """Return the first command that may rewrite an installed tree, else ``""``.

    A command naming npm, pnpm, yarn or composer anywhere (``cd web;npm ci`` and
    a quoted ``sh -c "npm ci"`` included) is read-only only when its verb is one
    of :data:`READ_ONLY_VERBS`; a missing verb (bare ``yarn`` installs) or an
    unparseable command is not.
    """
    for command in commands:
        text = str(command)
        # Backslashes only separate path components here; POSIX shlex would eat them.
        lexer = shlex.shlex(
            text.replace("\\", "/").replace("\n", ";"), posix=True, punctuation_chars=_SHELL_PUNCTUATION
        )
        lexer.whitespace_split = True
        lexer.commenters = ""
        try:
            tokens = list(lexer)
        except ValueError:
            return text
        index = 0
        while index < len(tokens):
            if _shell_string(tokens[index]):
                if mutating_command([tokens[index]]):
                    return text
                index += 1
                continue
            if not _manager(tokens[index]):
                index += 1
                continue
            verb = ""
            cursor = index + 1
            while cursor < len(tokens) and tokens[cursor].strip(_SHELL_PUNCTUATION):
                if tokens[cursor].startswith("-"):
                    cursor += 2 if tokens[cursor] in _VALUE_OPTIONS else 1
                    continue
                verb = tokens[cursor]
                break
            if verb.lower() not in READ_ONLY_VERBS:
                return text
            index = cursor + 1
    return ""


# ------------------------------------------------------------------- linking


def _git(repo: Path, args: list[str], stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    if stdin is None:
        return subprocess.run(
            ["git", *args], cwd=repo, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS, check=False,
        )
    return subprocess.run(
        ["git", *args], cwd=repo, input=stdin, capture_output=True,
        timeout=GIT_TIMEOUT_SECONDS, check=False,
    )


def _tracked_manifests(repo: Path) -> list[str]:
    """Tracked ``package.json``/``composer.json`` paths: one ``git ls-files``, no disk walk."""
    result = _git(repo, ["ls-files", "-z", "--", *(f"*{name}" for name in DEPENDENCY_DIRS)])
    if result.returncode != 0:
        raise DependencyTreeError(f"dependency_tree_git_ls_files_failed:{result.returncode}")
    rows: list[str] = []
    for raw in result.stdout.split(b"\0"):
        relative = _safe_relative(raw.decode("utf-8", "surrogateescape"))
        parts = PurePosixPath(relative).parts
        if not parts or parts[-1] not in DEPENDENCY_DIRS:
            continue
        if any(part in ("node_modules", "vendor") for part in parts[:-1]):
            continue
        rows.append(relative)
    if len(rows) > MAX_MANIFESTS:
        raise DependencyTreeError(f"dependency_tree_manifest_limit_exceeded:{len(rows)}")
    return sorted(rows)


def _ignored(repo: Path, relatives: list[str]) -> set[str]:
    """The subset of ``relatives`` the repository ignores: one ``git check-ignore``."""
    payload = "".join(f"{relative}\0" for relative in relatives).encode("utf-8")
    result = _git(repo, ["check-ignore", "-z", "--stdin"], stdin=payload)
    if result.returncode not in (0, 1):  # 1: nothing ignored
        raise DependencyTreeError(f"dependency_tree_git_check_ignore_failed:{result.returncode}")
    return {raw.decode("utf-8", "surrogateescape") for raw in result.stdout.split(b"\0") if raw}


def _workspace_package(repo: Path, entry: str) -> str | None:
    """Repo-relative path of the in-repository package ``entry`` links to, if any."""
    if not is_link(entry):
        return None
    try:
        inside = os.path.relpath(os.path.realpath(entry), os.path.realpath(repo))
    except ValueError:  # another drive
        return None
    parts = PurePosixPath(inside.replace(os.sep, "/")).parts
    if not parts or parts[0] in ("..", ".") or "node_modules" in parts:
        return None
    return "/".join(parts)


def _per_entry_links(
    repo: Path, tree: Path, relative: str, canonical: Path
) -> tuple[list[dict[str, str]], list[str]] | None:
    """One link per entry when a workspace package is linked in, else ``None``.

    A whole-directory link would make ``node_modules/@scope/pkg`` resolve to the
    canonical ``packages/pkg``, testing canonical bytes instead of the card's.
    So the tree gets a real directory whose workspace entries point at the same
    relative path in the tree and whose other entries point at the canonical
    ones.  Plain files are skipped.
    """
    links: list[dict[str, str]] = []
    dirs = [relative]
    found = False

    def add(entry_relative: str, entry: str) -> None:
        nonlocal found
        package = _workspace_package(repo, entry)
        if package is not None:
            found = True
            if _is_real_dir(tree / package):
                links.append({"path": entry_relative, "target": str(tree / package)})
            return
        if os.path.isdir(entry):
            links.append({"path": entry_relative, "target": os.path.realpath(entry)})

    for name in sorted(os.listdir(canonical)):
        entry = os.path.join(canonical, name)
        if name.startswith("@") and _is_real_dir(entry):
            scoped = [(f"{relative}/{name}/{inner}", os.path.join(entry, inner)) for inner in sorted(os.listdir(entry))]
            if any(_workspace_package(repo, path) is not None for _rel, path in scoped):
                dirs.append(f"{relative}/{name}")
                for scoped_relative, path in scoped:
                    add(scoped_relative, path)
                continue
        add(f"{relative}/{name}", entry)
    return (links, dirs) if found else None


def configured_dirs(repo: str | os.PathLike[str]) -> list[str]:
    """``linked_dirs`` of the canonical repository's ``project.json``; absent is ``[]``.

    At most :data:`MAX_LINKED_DIRS` repo-relative POSIX directories: no absolute
    path, no ``..``, no ``.git``, no ``.aiworkhub``, no glob.  An invalid
    setting raises ``ValueError("<reason>:<detail>")``; callers that only
    remove or grant treat it as :func:`_configured_or_empty` does.
    """
    from .worker_materialize import CardCheckoutError, _check_glob, _project_config

    key = LINKED_DIRS_KEY
    try:
        raw = _project_config(repo, key).get(key)
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise CardCheckoutError(key, "not_a_list", type(raw).__name__)
        if len(raw) > MAX_LINKED_DIRS:
            raise CardCheckoutError(key, "too_many", f"{len(raw)}>{MAX_LINKED_DIRS}")
        rows: list[str] = []
        for item in raw:
            value = _check_glob(key, item)  # string, no control character, backslash, absolute, '..', .git
            if any(char in value for char in "*?[]{}"):
                raise CardCheckoutError(key, "glob", value)
            if any(part.casefold() == ".aiworkhub" for part in value.split("/")):
                raise CardCheckoutError(key, "aiworkhub_metadata", value)
            if not _safe_relative(value):
                raise CardCheckoutError(key, "unsafe_path", value)
            rows.append(value)
    except CardCheckoutError as exc:
        raise ValueError(f"{exc.reason}:{exc.detail}") from exc
    return list(dict.fromkeys(rows))


def _configured_or_empty(repo: str | os.PathLike[str]) -> list[str]:
    """:func:`configured_dirs`, with an invalid setting naming no directory."""
    try:
        return configured_dirs(repo)
    except ValueError:
        return []


def _missing_parents(tree: Path, relative: str) -> list[str] | None:
    """Parents of ``relative`` the tree lacks (top-down), or ``None`` when one is not a real directory."""
    parts = PurePosixPath(relative).parts[:-1]
    missing: list[str] = []
    for index in range(len(parts)):
        current = tree.joinpath(*parts[: index + 1])
        if missing or not os.path.lexists(current):
            missing.append("/".join(parts[: index + 1]))
        elif not _is_real_dir(current) or not _within(os.path.realpath(current), os.path.realpath(tree)):
            return None
    return missing


def _configured_candidates(repo: Path, tree: Path, configured: list[str]) -> list[tuple[str, Path, list[str]]]:
    """Configured directories to link: installed for real in ``repo``, absent from ``tree``, none tracked."""
    rows: list[tuple[str, Path, list[str]]] = []
    for relative in sorted(configured, key=lambda item: (item.count("/"), item)):
        canonical = repo / relative
        # No link on the way: the grant and the target are exactly <repo>/<relative>.
        if not _is_real_dir(canonical) or _key(os.path.realpath(canonical)) != _key(canonical):
            continue
        parents = None if os.path.lexists(tree / relative) else _missing_parents(tree, relative)
        if parents is not None:
            rows.append((relative, canonical, parents))
    if not rows:
        return rows
    result = _git(repo, ["ls-files", "-z", "--", *(relative for relative, _canonical, _parents in rows)])
    if result.returncode != 0:
        raise DependencyTreeError(f"dependency_tree_git_ls_files_failed:{result.returncode}")
    tracked = [raw.decode("utf-8", "surrogateescape") for raw in result.stdout.split(b"\0") if raw]
    return [
        row for row in rows
        if not any(path == row[0] or path.startswith(row[0] + "/") for path in tracked)
    ]


def _plan(
    repo: Path, tree: Path, manifests: list[str], configured: list[str] | None = None
) -> tuple[list[dict[str, str]], list[str], list[str]]:
    candidates: list[tuple[str, Path]] = []
    for manifest in manifests:
        manifest_path = PurePosixPath(manifest)
        relative = (manifest_path.parent / DEPENDENCY_DIRS[manifest_path.name]).as_posix()
        canonical = repo / relative
        tree_parent = tree / manifest_path.parent.as_posix()
        # The canonical directory must be installed for real; the tree must
        # have nothing there (a hook that installed its own directory wins).
        if not _is_real_dir(canonical) or os.path.lexists(tree / relative):
            continue
        if not _is_real_dir(tree_parent) or not _within(os.path.realpath(tree_parent), os.path.realpath(tree)):
            continue
        candidates.append((relative, canonical))
    extra = _configured_candidates(repo, tree, configured) if configured else []
    if not candidates and not extra:
        return [], [], []
    ignored = _ignored(repo, [relative for relative, _canonical in candidates] + [row[0] for row in extra])
    links: list[dict[str, str]] = []
    dirs: list[str] = []
    grants: list[str] = []
    claimed: set[str] = set()
    for relative, canonical in candidates:
        if relative not in ignored:
            continue  # a tracked or unignored directory is candidate content, never linked
        claimed.add(relative)
        per_entry = (
            _per_entry_links(repo, tree, relative, canonical)
            if relative.rsplit("/", 1)[-1] == "node_modules"
            else None
        )
        if per_entry is None:
            links.append({"path": relative, "target": str(canonical)})
        else:
            links.extend(per_entry[0])
            dirs.extend(per_entry[1])
        grants.append(str(canonical))
    for relative, canonical, parents in extra:
        inside_link = any(parent.as_posix() in claimed for parent in PurePosixPath(relative).parents)
        if relative not in ignored or relative in claimed or inside_link:
            continue
        claimed.add(relative)
        dirs.extend(parent for parent in parents if parent not in dirs)  # unlink's rmdir removes them again
        links.append({"path": relative, "target": str(canonical)})
        grants.append(str(canonical))
    if len(links) > MAX_LINKS:
        raise DependencyTreeError(f"dependency_tree_link_limit_exceeded:{len(links)}")
    return links, dirs, grants


def link(
    repo: str | os.PathLike[str],
    tree: str | os.PathLike[str],
    commands: Iterable[Any] | None,
) -> dict[str, Any]:
    """Link ``tree``'s missing dependency directories to the canonical installed ones.

    ``commands`` are all commands the tree will run (:func:`card_commands`); ``None``
    (unknown) and any command that may rewrite an installed tree make no link.
    Never raises for an unlinkable tree: the result names why nothing was made.
    Creation is sequential: each step is one metadata syscall, bounded by
    :data:`MAX_LINKS`, and a pool would cost more than the work.
    """
    if commands is None:
        return {"status": "skipped", "reason": "commands_unknown"}
    blocked = mutating_command(commands)
    if blocked:
        return {"status": "skipped", "reason": "package_manager_mutation", "command": blocked[:200]}
    repo_path = Path(repo).resolve()
    tree_path = Path(tree).resolve()
    try:
        configured = configured_dirs(repo_path)
    except ValueError as exc:
        return {"status": "skipped", "reason": f"dependency_tree_config_invalid:{exc}"[:300]}
    try:
        manifests = _tracked_manifests(repo_path)
        if not manifests and not configured:
            return {"status": "none"}
        links, dirs, grants = _plan(repo_path, tree_path, manifests, configured)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "skipped", "reason": f"dependency_tree_plan_failed:{type(exc).__name__}:{exc}"[:300]}
    if not links:
        return {"status": "none"}
    record = record_path(tree_path)
    if not _is_real_dir(record.parent):
        return {"status": "skipped", "reason": "dependency_tree_record_home_missing"}
    prior = _tree_record(tree_path) if _is_regular_file(record) else None
    payload = {
        "schema_id": RECORD_SCHEMA_ID,
        "repo": str(repo_path),
        "tree": str(tree_path),
        "links": [*(prior or {}).get("links", []), *links],
        "dirs": [*(prior or {}).get("dirs", []), *dirs],
        "grants": sorted({*(prior or {}).get("grants", []), *grants}),
    }
    try:
        _write_record(record, payload)  # before any link exists: unlink always knows them
    except OSError as exc:
        return {"status": "failed", "reason": f"dependency_tree_record_failed:{type(exc).__name__}"}
    try:
        for relative in dirs:
            os.mkdir(tree_path / relative)
        for row in links:
            _make_link(row["target"], tree_path / row["path"], tree_path)
    except OSError as exc:
        reason = f"dependency_tree_link_failed:{type(exc).__name__}"
        try:
            unlink(tree_path)  # roll back what was made
        except OSError as undo:  # the record stays, so deleting the tree still meets these links
            reason = f"{reason}:{undo}"[:300]
        return {"status": "failed", "reason": reason}
    return {"status": "linked", "links": len(links), "grants": grants}


# ------------------------------------------------------------------ removal


def _dependency_path(value: object) -> str:
    """``value`` if it names a dependency link path (inside ``node_modules`` or a ``vendor`` dir)."""
    relative = _safe_relative(value)
    parts = PurePosixPath(relative).parts
    if relative and ("node_modules" in parts or parts[-1] == "vendor"):
        return relative
    return ""


def _inside(tree: Path, relative: str) -> Path | None:
    """``tree/relative`` while its parent really lies in ``tree``; a row may be tampered."""
    path = tree / relative
    if not relative or not _within(os.path.realpath(path.parent), os.path.realpath(tree)):
        return None
    return path


def _records_for(root: Path) -> list[Path]:
    """Records ``root``'s deletion would reach: as the tree, its request dir, its home,
    or a directory holding request dirs (a quarantine batch); one listing, no walk."""
    candidates = [root.parent / "home" / RECORD_NAME, root / "home" / RECORD_NAME, root / RECORD_NAME]
    try:
        with os.scandir(root) as entries:
            candidates += [
                Path(entry.path) / "home" / RECORD_NAME
                for entry in entries
                if entry.is_dir(follow_symlinks=False) and entry.name != "home"
            ]
    except OSError:
        pass  # not a directory: only the fixed candidates apply
    found: list[Path] = []
    for candidate in candidates:
        if _is_regular_file(candidate) and all(_key(candidate) != _key(seen) for seen in found):
            found.append(candidate)
    return found


def unlink(
    root: str | os.PathLike[str], *, error: Callable[[str], Exception] = DependencyTreeError
) -> int:
    """Remove the recorded links a deletion of ``root`` would reach; call it first.

    ``root`` may be the tree, its request directory, its home or a directory
    of request directories.  Each link is removed by itself (``os.rmdir`` for a
    junction, ``os.unlink`` for a symlink), never recursively; a recorded path
    that is no longer a link is ordinary tree content and left to the caller.
    The record sits in a writable home, so the tree is always the record's own
    sibling (whatever the payload claims) and a row is acted on only when it is
    a safe relative path inside the tree and a link there.  The current
    ``linked_dirs`` setting is never consulted: every recorded link goes, also
    after the setting was changed or removed, so no recursive delete of the tree
    can reach the canonical directory.  A link that cannot be removed, or a
    record that cannot be read, raises ``error(<named reason>)`` so the caller
    keeps the tree.  Returns the number of links removed.
    """
    base = Path(os.path.abspath(root))
    removed = 0
    for record in _records_for(base):
        payload = _read_record(record)
        if payload is None:
            raise error(f"dependency_tree_record_unreadable:{record}")
        name = Path(str(payload.get("tree") or "")).name
        tree = record.parent.parent / name
        if name in ("", ".", "..", "home") or is_link(tree) or not (_within(tree, base) or _within(record, base)):
            continue
        for row in reversed(list(payload.get("links") or [])):
            relative = _safe_relative(row.get("path") if isinstance(row, Mapping) else "")
            path = _inside(tree, relative)
            if path is None or not is_link(path):
                continue
            try:
                _remove_link(path)
            except OSError as exc:
                raise error(f"dependency_tree_unlink_failed:{relative}:{type(exc).__name__}") from exc
            removed += 1
        for value in reversed(list(payload.get("dirs") or [])):
            path = _inside(tree, _safe_relative(value))
            if path is not None and _is_real_dir(path):
                try:
                    os.rmdir(path)
                except OSError:
                    pass  # it holds other tree content; it is a real directory, not a link
        try:
            os.unlink(record)
        except OSError:
            pass  # links are gone; the record dies with its home
    return removed


def rmtree_after_unlink(path: str | os.PathLike[str]) -> None:
    """``shutil.rmtree`` that first removes recorded links and never raises.

    A link that cannot be removed keeps the whole tree, as ``ignore_errors``
    would keep an undeletable file.  An entry that cannot be removed gets its
    read-only bit cleared and one retry (``runtime_temp``'s repair handler, so
    git's read-only object files on Windows go too); what still fails is left.
    """
    try:
        unlink(path)
    except OSError:
        return
    from .runtime_temp import _rmtree_repair_and_retry  # local import: cycle-safe

    def repair_once(function: Callable[[str], Any], target: str, exc: Any) -> None:
        try:
            _rmtree_repair_and_retry(function, target, exc)
        except OSError:
            pass  # still undeletable: kept, as ignore_errors always did

    try:
        shutil.rmtree(path, onexc=repair_once)
    except TypeError:  # pragma: no cover - Python <3.12 compatibility
        try:
            shutil.rmtree(path, onerror=repair_once)
        except OSError:
            pass
    except OSError:
        pass


# ------------------------------------------------- observation and sandboxes


def _configured_link(root: Path, relative: str) -> bool:
    """Is ``root/relative`` a link to ``<base>/<relative>``, ``<base>`` outside the request
    directory and naming ``relative`` in its own ``project.json``?

    Nothing here comes from the record but the path: ``<base>`` is read off the
    link itself, and the worker cannot write the setting it is checked against.
    """
    path = _inside(root, relative)
    if path is None or not is_link(path):
        return False
    names = [os.path.normcase(part) for part in PurePosixPath(relative).parts]
    resolved = Path(os.path.realpath(path)).parts
    if len(resolved) <= len(names) or [os.path.normcase(part) for part in resolved[-len(names):]] != names:
        return False
    base = Path(*resolved[: -len(names)])
    return not _within(base, root.parent) and relative in _configured_or_empty(base)


def live_links(tree: str | os.PathLike[str]) -> frozenset[str]:
    """Recorded link paths that are still links to their recorded target.

    The record sits in a writable home, so a row counts only at a dependency
    path (:func:`_dependency_path`) and only while it resolves into a
    dependency directory or into the tree itself (a workspace entry), or as a
    configured directory proven without the record (:func:`_configured_link`);
    a tampered row naming ordinary tree content is never dropped.
    """
    payload = _tree_record(tree)
    if payload is None:
        return frozenset()
    root = Path(tree).resolve()
    live: set[str] = set()
    for row in payload.get("links") or []:
        if not isinstance(row, Mapping):
            continue
        relative = _dependency_path(row.get("path"))
        if not relative:
            configured = _safe_relative(row.get("path"))
            if configured and _configured_link(root, configured):
                live.add(configured)
            continue
        target = str(row.get("target") or "")
        path = root / relative
        if not target or not is_link(path) or not _same_target(path, target):
            continue
        resolved = os.path.realpath(target)
        if _within(resolved, root) or set(Path(resolved).parts) & set(DEPENDENCY_DIRS.values()):
            live.add(relative)
    return frozenset(live)


def drop_links(tree: str | os.PathLike[str], rows: Iterable[str]) -> set[str]:
    """``rows`` without the live recorded links and anything observed beneath them.

    A POSIX symlink is not matched by the ignore pattern ``node_modules/`` and a
    walk may descend a junction, so changed-path observation drops exactly these.
    """
    kept = set(rows)
    if not kept:
        return kept
    live = live_links(tree)
    if not live:
        return kept
    return {
        row for row in kept
        if row not in live and not any(parent.as_posix() in live for parent in PurePosixPath(row).parents)
    }


def grant_targets(repo: str | os.PathLike[str], tree: str | os.PathLike[str]) -> list[str]:
    """Canonical dependency directories ``tree`` links to, for read-only sandbox grants.

    The record lives in a writable home, so each target is re-checked: a real
    directory beneath ``repo`` that is named ``node_modules`` or ``vendor`` or
    whose path relative to ``repo`` the canonical setting names
    (:func:`configured_dirs`, read from ``repo``, never from the record).
    """
    payload = _tree_record(tree)
    if payload is None:
        return []
    repo_path = Path(repo).resolve()
    configured = set(_configured_or_empty(repo_path))
    targets: list[str] = []
    for value in payload.get("grants") or []:
        target = Path(str(value))
        if not (target.is_absolute() and _is_real_dir(target) and _within(target, repo_path)):
            continue
        relative = os.path.relpath(target, repo_path).replace(os.sep, "/")
        if target.name in DEPENDENCY_DIRS.values() or (
            relative in configured and _key(os.path.realpath(target)) == _key(target)
        ):
            targets.append(str(target))
    return sorted(set(targets))


def appcontainer_grants(
    repo: str | os.PathLike[str], tree: str | os.PathLike[str], grant: Callable[..., Any]
) -> list[Any]:
    """``grant(target, "read_execute", persistent=True)`` per canonical target, never the link."""
    return [grant(target, "read_execute", persistent=True) for target in grant_targets(repo, tree)]


# ------------------------------------------------------ npm validation support


def install_marker(installed: Path) -> str:
    """``<marker>:<sha256>`` of the first install marker, so a reinstall is a new input."""
    for name in INSTALL_MARKERS.get(installed.name, ()):
        marker = installed / name
        if _is_regular_file(marker):
            return f"{name}:{hashlib.sha256(marker.read_bytes()).hexdigest()}"
    return f"mtime:{os.lstat(installed).st_mtime_ns}"  # no marker: any reinstall still changes it


def install_identity(repo: str | os.PathLike[str]) -> list[str]:
    """Install marker of every canonical dependency directory a card tree may link.

    Part of the combined tree's identity, so a result measured against one
    install is never reused after a reinstall.  A directory the repository
    configures (:func:`configured_dirs`) counts too, by its mtime marker.
    """
    root = Path(repo)
    relatives: list[str] = []
    for manifest in _tracked_manifests(root):
        path = PurePosixPath(manifest)
        relatives.append((path.parent / DEPENDENCY_DIRS[path.name]).as_posix())
    relatives.extend(_configured_or_empty(root))
    return [
        f"{relative}:{install_marker(root / relative)}"
        for relative in dict.fromkeys(relatives)
        if _is_real_dir(root / relative)
    ]


def npm_package_support(
    repo: Path, prefix: str, *, error: Callable[[str], Exception]
) -> dict[str, Any]:
    """Check one ``npm --prefix`` package and return its manifest.

    Any of :data:`NPM_LOCKFILES` is accepted.  A package with dependencies needs
    its canonical ``node_modules`` installed, which card trees link read-only;
    without it the refusal names the remedy.
    """
    root = prefix in ("", ".")
    base = repo if root else repo / prefix

    def shown(name: str) -> str:
        return name if root else f"{prefix}/{name}"

    package_path = base / "package.json"
    if not _is_regular_file(package_path):
        raise error(f"validation_npm_support_missing:{shown('package.json')}")
    lockfile = next((name for name in NPM_LOCKFILES if _is_regular_file(base / name)), "")
    if not lockfile:
        raise error(f"validation_npm_support_missing:{shown('package-lock.json')}")
    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
        lock = (
            json.loads((base / lockfile).read_text(encoding="utf-8"))
            if lockfile == "package-lock.json"
            else None
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise error(f"validation_npm_manifest_invalid:{prefix}") from exc
    if not isinstance(package, dict):
        raise error(f"validation_npm_manifest_invalid:{prefix}")
    if lockfile == "package-lock.json":
        packages = lock.get("packages") if isinstance(lock, dict) else None
        if not isinstance(packages, dict):
            raise error(f"validation_npm_manifest_invalid:{prefix}")
        count = sum(1 for key in packages if str(key).startswith("node_modules/"))
    else:  # yarn.lock / pnpm-lock.yaml are not JSON: count the declared dependencies
        count = sum(
            len(value)
            for key in ("dependencies", "devDependencies", "optionalDependencies")
            if isinstance(value := package.get(key), dict)
        )
    if count and not _is_real_dir(base / "node_modules"):
        raise error(
            f"validation_npm_dependency_tree_unbound:{prefix}:{count}:"
            f"install the dependencies in the repository ({_NPM_INSTALLERS[lockfile]} in {prefix or '.'})"
        )
    return package
