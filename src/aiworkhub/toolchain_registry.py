"""Operator-registered compilers usable inside the validation sandbox (NF-2026-01843).

``validation_toolchains`` decides which bare names may head a validation
command; this module adds the names an operator registered in the CANONICAL
``<repo_root>/.aiworkhub/config/toolchains.json`` -- never the workspace or
candidate, so a candidate cannot add or change a toolchain.  A registered name
is a trusted system executable that must resolve beneath its entry's roots, and
the Windows AppContainer launch gives that command (only) read/execute on those
roots plus the entry's environment.  A missing registry file is an empty
registry: every existing command behaves exactly as before.

NF-2026-03104: one machine file (``machine_registry_path``) registers an SDK for
every repository.  The coordinator merges it under the repository file (the
repository wins by id and by executable) and expands ``{home}``/``{env:NAME}``
before sealing; a launched worker process never reads it.

NF-2026-03105: every registered entry reaches every sandboxed row on every OS
(:func:`launch_row_toolchains`).  The head's own entry stays strict and first;
every other entry is best effort: ahead of the ambient PATH for a registered
head (NF-2026-02811), after it for an unregistered one.  Landlock
restricts only writes, so env and PATH suffice there; bubblewrap gets identity
read-only binds (``validation_interpreter_binds.registered_toolchain_binds``).
The reachability probe still runs only on Windows (``backend_not_probed``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field as dataclass_field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import platform_io
from .card_read_roots import _check_root, _contains, _real_key as _norm
from .validation_toolchains import (
    PYTHON_VALIDATION_EXECUTABLES,
    SYSTEM_VALIDATION_EXECUTABLES,
)

if TYPE_CHECKING:
    from .windows_appcontainer import ContainerGrant

REGISTRY_SCHEMA_ID = "aiworkhub.toolchains.v1"
REGISTRY_RELATIVE_PATH = Path(".aiworkhub") / "config" / "toolchains.json"
REQUEST_TEMP_TOKEN = "{request_temp}"
# NF-2026-03104: the machine-level registry, valid for every repository.  It sits in
# the directory of ``core.DEFAULT_COORDINATOR_TOKEN_FILE`` unless the variable names
# another file.  ``{home}`` and ``{env:NAME}`` are expanded by the coordinator.
MACHINE_REGISTRY_ENV = "AIWORKHUB_TOOLCHAINS_FILE"
MACHINE_REGISTRY_NAME = "toolchains.json"
MACHINE_REGISTRY_DISPLAY = f"~/.config/aiworkhub/{MACHINE_REGISTRY_NAME}"
# Every worker MCP binding (``worker_ai_tools_mcp.BOUND_ENV_VARS``) starts with this.
WORKER_BINDING_ENV_PREFIX = "AIWORKHUB_WORKER_MCP_"
_TOKEN_RE = re.compile(r"\{(?:home|env:([^{}]*))\}")
# NF-2026-02847: the worker contract packet key holding ``seal_registry_bundle``'s
# result, the digest of "no registry file", and the refusal for a registry that
# existed at launch but that the sandbox can neither verify nor read.
REGISTRY_BUNDLE_PACKET_KEY = "toolchain_registry"
REGISTRY_ABSENT_DIGEST = "absent"
REGISTRY_UNAVAILABLE_IN_SANDBOX = "toolchain_registry_unavailable_in_sandbox"
MAX_REGISTRY_BYTES = 64 * 1024
_MAX_BUNDLE_B64_CHARS = 4 * ((MAX_REGISTRY_BYTES + 2) // 3)
MAX_TOOLCHAINS = 64
MAX_LIST_ITEMS = 64
MAX_ENV_VALUE_CHARS = 4096
MAX_MEMOIZED_PROBES = 64
PROBE_TIMEOUT_SECONDS = 30
PROBE_TIMEOUT_REASON = "timeout"
# NF-2026-03114: long enough that one preflight pays a timeout once, however many
# rows use the tool; short enough that a busy moment is not remembered for good.
PROBE_TIMEOUT_TTL_SECONDS = 60

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_EXECUTABLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_RESERVED_ENV_NAMES = frozenset(
    {
        "PATH", "PYTHONPATH", "PYTHONHOME", "HOME", "USERPROFILE", "TEMP", "TMP",
        "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "COMSPEC", "PATHEXT",
    }
)
_ENTRY_KEYS = frozenset({"executables", "roots", "path_prepend", "env"})
_TOP_LEVEL_KEYS = frozenset({"schema_id", "toolchains"})


def _refusal(message: str) -> Exception:
    # Lazy: worker_workspace imports this module, so a module-level import cycles.
    from .worker_workspace import WorkspaceError

    return WorkspaceError(message)


def _invalid(detail: str) -> Exception:
    return _refusal(f"toolchain_registry_invalid:{detail}")


def _is_windows() -> bool:
    return platform_io.is_windows()


def _under(path: Path, directories: Sequence[str]) -> bool:
    key = _norm(path.resolve(strict=False))
    return any(_contains(_norm(Path(d).resolve(strict=False)), key) for d in directories)


@dataclass(frozen=True)
class Toolchain:
    id: str
    executables: tuple[str, ...]
    roots: tuple[str, ...]
    path_prepend: tuple[str, ...]
    env: tuple[tuple[str, str], ...]

    def directories(self) -> tuple[str, ...]:
        return (*self.roots, *self.path_prepend)

    def launch_env(self, env: Mapping[str, str]) -> dict[str, str]:
        """``env`` with this toolchain's variables and PATH prepend, for its command only."""
        out = dict(env)
        temp = env.get("TMPDIR") or env.get("TEMP") or env.get("TMP") or ""
        for name, value in self.env:
            if REQUEST_TEMP_TOKEN in value and not temp:
                raise _refusal(f"toolchain_request_temp_unavailable:{self.id}")
            out[name] = value.replace(REQUEST_TEMP_TOKEN, temp)
        if self.path_prepend:
            path_key = next((key for key in out if key.upper() == "PATH"), "PATH")
            existing = out.get(path_key)
            out[path_key] = os.pathsep.join(
                [*self.path_prepend, *([existing] if existing else [])]
            )
        return out

    def read_grants(self, *, covered: Sequence[str] = ()) -> list[ContainerGrant]:
        """Persistent read/execute on the roots and PATH prepend, like ``python_read_grants``.

        ``covered`` is what the request already grants (worktree, HOME, temp, all
        container-writable).  A toolchain directory inside it -- or one that
        contains it -- is refused: a worker could plant the former and the
        latter would hand the container a wider read than the request has.
        """
        from .windows_appcontainer import (
            AppContainerError,
            AppContainerReason,
            ContainerGrant,
            outside_system_trees,
        )

        writable = [_norm(path) for path in covered]
        keyed = [(directory, _norm(directory)) for directory in self.directories()]
        for directory, key in keyed:
            if any(_contains(w, key) or _contains(key, w) for w in writable):
                raise AppContainerError(
                    AppContainerReason.INVALID_REQUEST,
                    detail=f"a toolchain root the container can write is never granted: {directory!r}.",
                )
        skip: list[str] = []
        grants: list[ContainerGrant] = []
        for directory, key in keyed:
            if os.path.exists(directory) and not any(_contains(other, key) for other in skip):
                skip.append(key)
                grants.append(ContainerGrant(directory, "read_execute", persistent=True))
        return outside_system_trees(grants)


@dataclass(frozen=True)
class ToolchainRegistry:
    sha256: str
    toolchains: tuple[Toolchain, ...] = ()

    def get(self, toolchain_id: str) -> Toolchain | None:
        return next((tc for tc in self.toolchains if tc.id == toolchain_id), None)

    def for_executable(self, name: str) -> Toolchain | None:
        return next((tc for tc in self.toolchains if name in tc.executables), None)


_EMPTY_REGISTRY = ToolchainRegistry(sha256="")


def canonical_repo_root() -> Path | None:
    """The canonical repository root, without importing ``core`` into a sparse closure."""
    core = sys.modules.get(f"{__package__}.core")
    try:
        if core is not None:
            return Path(core.repo_root()).resolve()
        # Launched workers and supervisors carry AIWORKHUB_REPO only (NF-2026-03165).
        bound = os.environ.get("AIWORKHUB_REPO_ROOT", "").strip()
        named = os.environ.get("AIWORKHUB_REPO", "").strip()
        roots = {Path(raw).resolve() for raw in (bound, named) if raw}
        return roots.pop() if len(roots) == 1 else None
    except Exception:  # an unbound or unresolvable canonical root means no registry
        return None


def _directories(value: Any, field: str, repo: Path) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_LIST_ITEMS:
        raise _invalid(f"{field}_not_a_bounded_list")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item or "\x00" in item:
            raise _invalid(f"{field}_entry_not_a_path")
        if not os.path.isabs(item):
            raise _invalid(f"{field}_not_absolute:{item}")
        if _contains(_norm(repo), _norm(Path(item).resolve(strict=False))):
            raise _invalid(f"{field}_inside_repository:{item}")
        out.append(os.path.normpath(item))
    return tuple(out)


def _environment(value: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, dict) or len(value) > MAX_LIST_ITEMS:
        raise _invalid("env_not_a_bounded_object")
    out: list[tuple[str, str]] = []
    for name, text in value.items():
        if not isinstance(name, str) or not _ENV_NAME_RE.match(name):
            raise _invalid(f"env_name_invalid:{name!r}")
        if name.upper() in _RESERVED_ENV_NAMES:
            raise _invalid(f"env_name_reserved:{name}")
        if not isinstance(text, str) or "\x00" in text or len(text) > MAX_ENV_VALUE_CHARS:
            raise _invalid(f"env_value_invalid:{name}")
        out.append((name, text))
    return tuple(sorted(out))


def _toolchain(toolchain_id: Any, entry: Any, repo: Path) -> Toolchain:
    if not isinstance(toolchain_id, str) or not _ID_RE.match(toolchain_id):
        raise _invalid(f"id_invalid:{toolchain_id!r}")
    if not isinstance(entry, dict):
        raise _invalid(f"entry_not_an_object:{toolchain_id}")
    unknown = sorted(set(entry) - _ENTRY_KEYS)
    if unknown:
        raise _invalid(f"unknown_keys:{toolchain_id}:{','.join(map(str, unknown))}")
    executables = entry.get("executables")
    if not isinstance(executables, list) or not executables or len(executables) > MAX_LIST_ITEMS:
        raise _invalid(f"executables_not_a_bounded_list:{toolchain_id}")
    for name in executables:
        if not isinstance(name, str) or not _EXECUTABLE_RE.match(name):
            raise _invalid(f"executable_invalid:{toolchain_id}:{name!r}")
        if name in PYTHON_VALIDATION_EXECUTABLES:
            raise _invalid(f"executable_reserved:{toolchain_id}:{name}")
    roots = _directories(entry.get("roots"), "roots", repo)
    if not roots:
        raise _invalid(f"roots_empty:{toolchain_id}")
    return Toolchain(
        id=toolchain_id,
        executables=tuple(executables),
        roots=roots,
        path_prepend=_directories(entry.get("path_prepend", []), "path_prepend", repo),
        env=_environment(entry.get("env", {})),
    )


def parse_registry(raw: bytes, repo: Path) -> ToolchainRegistry:
    try:
        document = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise _invalid("not_json") from exc
    if not isinstance(document, dict):
        raise _invalid("not_an_object")
    unknown = sorted(set(document) - _TOP_LEVEL_KEYS)
    if unknown:
        raise _invalid(f"unknown_keys:{','.join(map(str, unknown))}")
    if document.get("schema_id") != REGISTRY_SCHEMA_ID:
        raise _invalid("schema_id_mismatch")
    entries = document.get("toolchains")
    if not isinstance(entries, dict) or len(entries) > MAX_TOOLCHAINS:
        raise _invalid("toolchains_not_a_bounded_object")
    toolchains = tuple(_toolchain(key, value, repo) for key, value in sorted(entries.items()))
    seen: dict[str, str] = {}
    for toolchain in toolchains:
        for name in toolchain.executables:
            if seen.setdefault(name, toolchain.id) != toolchain.id:
                raise _invalid(f"executable_in_two_toolchains:{name}")
    return ToolchainRegistry(hashlib.sha256(raw).hexdigest(), toolchains)


@dataclass(frozen=True)
class LaunchBoundRegistry:
    """The registry the coordinator read at launch, as a worker sees it (NF-2026-02847).

    A worker inside the AppContainer cannot read ``root``'s registry file, and
    the open can fail exactly like an absent file does.  So the coordinator
    seals the bytes it read with their digest (:func:`seal_registry_bundle`),
    and this value stands in for ``registry_root`` wherever one is accepted.
    The bytes are used only when they match ``digest``; a registry that was
    there at launch but is unavailable now is refused, never read as empty.
    """

    root: Path
    digest: str
    registry_b64: str | None = None

    def bundled_bytes(self) -> tuple[bytes | None, str]:
        """``(verified bytes, "")``, or ``(None, why the bundle is not usable)``."""
        if self.registry_b64 is None:
            return None, "bundle_missing"
        if len(self.registry_b64) > _MAX_BUNDLE_B64_CHARS:
            return None, "bundle_too_large"
        try:
            raw = base64.b64decode(self.registry_b64, validate=True)
        except ValueError:
            return None, "bundle_undecodable"
        if hashlib.sha256(raw).hexdigest() != self.digest:
            return None, "bundle_digest_mismatch"
        return raw, ""

    def registry_bytes(self) -> bytes | None:
        """Verified bundled bytes, else the canonical file, else a named refusal.

        ``None`` only when the coordinator itself saw no registry file.
        """
        if self.digest == REGISTRY_ABSENT_DIGEST and self.registry_b64 is None:
            return None
        raw, cause = self.bundled_bytes()
        if raw is not None:
            return raw
        try:  # in-sandbox fallback: the repository file only, never the machine file
            raw = _read_repository_bytes(Path(self.root).resolve())
        except Exception as exc:
            raise _refusal(f"{REGISTRY_UNAVAILABLE_IN_SANDBOX}:{cause}:{exc}") from exc
        if raw is None:
            raise _refusal(f"{REGISTRY_UNAVAILABLE_IN_SANDBOX}:{cause}:canonical_file_not_visible")
        return raw


def seal_registry_bundle(root: Path) -> dict[str, Any]:
    """Coordinator side: ``root``'s registry bytes and digest from ONE read; never raises."""
    try:
        raw = _read_registry_bytes(Path(root).resolve())
    except Exception:  # state unknown: the worker refuses instead of assuming empty
        return {"digest": "unreadable", "registry_b64": None}
    return {
        "digest": _content_digest(raw),
        "registry_b64": None if raw is None else base64.b64encode(raw).decode("ascii"),
    }


def workspace_registry(workspace: Any) -> Path | LaunchBoundRegistry | None:
    """The ``registry_root`` an in-sandbox worker passes for ``workspace``.

    The sealed bundle when the launch bound one; plain ``workspace.repo`` for a
    packet sealed before bundles existed; ``None`` without a repository.  A
    malformed bundle keeps its place and so refuses rather than disappearing.
    """
    repo = getattr(workspace, "repo", None)
    if repo is None:
        return None
    bundle = getattr(workspace, "toolchain_registry_bundle", None)
    if bundle is None:
        return Path(repo)
    fields = bundle if isinstance(bundle, Mapping) else {}
    digest, encoded = fields.get("digest"), fields.get("registry_b64")
    return LaunchBoundRegistry(
        root=Path(repo),
        digest=digest if isinstance(digest, str) else "malformed",
        registry_b64=encoded if isinstance(encoded, str) else None,
    )


def _registry_root(root: Path | LaunchBoundRegistry | None) -> Path | None:
    """``root`` when the caller bound one at launch, else :func:`canonical_repo_root`.

    NF-2026-02554: a worker's in-sandbox MCP process has no canonical-root env
    binding and runs from the worktree, so it passes the coordinator-bound
    canonical repo (``WorkerWorkspace.repo``) explicitly instead.
    """
    if isinstance(root, LaunchBoundRegistry):
        root = root.root
    return Path(root).resolve() if root is not None else canonical_repo_root()


def registry_consulted(root: Path | LaunchBoundRegistry | None = None) -> dict[str, Any]:
    """Which registry ``root`` (or the canonical default) reads, and whether it exists.

    For a launch-bound registry, ``launch_bundle`` also says whether the sealed
    bytes decided (``valid``), there was no registry at launch (``absent``), or
    why they were not usable.
    """
    resolved = _registry_root(root)
    if resolved is None:
        return {"path": None, "found": False}
    path = resolved / REGISTRY_RELATIVE_PATH
    row: dict[str, Any] = {"path": str(path), "found": False}
    try:
        row["found"] = path.is_file()
    except OSError as exc:  # unreadable is named, never reported as absent
        row["unreadable"] = type(exc).__name__
    if isinstance(root, LaunchBoundRegistry):
        if root.digest == REGISTRY_ABSENT_DIGEST and root.registry_b64 is None:
            row["launch_bundle"] = REGISTRY_ABSENT_DIGEST
        else:
            row["launch_bundle"] = root.bundled_bytes()[1] or "valid"
    if not _in_worker_sandbox():  # a worker never reads the machine file, so never names it
        try:
            machine = machine_registry_path()
            row["machine_path"] = str(machine)
            row["machine_found"] = machine.is_file()
        except Exception as exc:  # unreadable is named, never reported as absent
            row["machine_unreadable"] = type(exc).__name__
    return row


def _read_bounded(path: Path, suffix: str = "") -> bytes | None:
    """The bounded bytes of one registry file; ``None`` when absent, refusal otherwise.

    ``suffix`` is appended to a refusal so the machine file's own path is named.
    """
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_REGISTRY_BYTES + 1)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise _refusal(f"toolchain_registry_unreadable:{type(exc).__name__}{suffix}") from exc
    if len(raw) > MAX_REGISTRY_BYTES:
        raise _invalid(f"too_large{suffix}")
    return raw


def _read_repository_bytes(root: Path) -> bytes | None:
    """The repository file's bounded bytes under ``root``; ``None`` when absent."""
    return _read_bounded(root / REGISTRY_RELATIVE_PATH)


def machine_registry_path() -> Path:
    """The machine-level registry file: the override variable, else beside the coordinator token."""
    override = os.environ.get(MACHINE_REGISTRY_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    from . import core  # lazy: a sparse worker closure never reads the machine file

    return core.DEFAULT_COORDINATOR_TOKEN_FILE.parent / MACHINE_REGISTRY_NAME


def _in_worker_sandbox() -> bool:
    """True in a launched worker process: the worker MCP binding is in its environment.

    Every worker's MCP server is bound through ``worker_ai_tools_mcp.BOUND_ENV_VARS``
    (all start with :data:`WORKER_BINDING_ENV_PREFIX`); the coordinator never has them.
    Such a process has another HOME and may not read the developer's machine file.
    """
    return any(name.startswith(WORKER_BINDING_ENV_PREFIX) and value for name, value in os.environ.items())


def _has_token(raw: bytes) -> bool:
    return b"{home}" in raw or b"{env:" in raw


def _expand_tokens(text: str, path: Path) -> str:
    """``{home}`` and ``{env:NAME}`` in ``text``; an unset variable refuses naming it and ``path``."""

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name is None:
            return str(Path.home())
        if not _ENV_NAME_RE.match(name):
            raise _invalid(f"env_token_invalid:{name!r}:{path}")
        value = os.environ.get(name, "")
        if not value:
            raise _invalid(f"env_variable_unset:{name}:{path}")
        return value

    return _TOKEN_RE.sub(replace, text)


def _expand_registry(raw: bytes, path: Path) -> bytes:
    """``raw`` with tokens expanded in roots, path_prepend and env; ``raw`` itself when none.

    A document that is not well formed is returned unchanged: ``parse_registry``
    names what is wrong with it.  ``{request_temp}`` stays for ``launch_env``.
    """
    if not _has_token(raw):
        return raw
    try:
        document = json.loads(raw.decode("utf-8"))
    except ValueError:
        return raw
    entries = document.get("toolchains") if isinstance(document, dict) else None
    if not isinstance(entries, dict):
        return raw
    for entry in entries.values():
        if not isinstance(entry, dict):
            continue
        for field in ("roots", "path_prepend"):
            if isinstance(entry.get(field), list):
                entry[field] = [
                    _expand_tokens(item, path) if isinstance(item, str) else item
                    for item in entry[field]
                ]
        if isinstance(entry.get("env"), dict):
            entry["env"] = {
                name: _expand_tokens(value, path) if isinstance(value, str) else value
                for name, value in entry["env"].items()
            }
    return _canonical_json(document)


def _canonical_json(document: Mapping[str, Any]) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _parse_machine(raw: bytes, root: Path, path: Path) -> ToolchainRegistry:
    """:func:`parse_registry` whose refusal names the machine file ``path``."""
    from .worker_workspace import WorkspaceError

    try:
        return parse_registry(raw, root)
    except WorkspaceError as exc:
        raise _refusal(f"{exc}:{path}") from exc


def _merged_registry_bytes(
    root: Path, repo_raw: bytes | None, machine_raw: bytes | None, machine_path: Path
) -> bytes:
    """One canonical document: the repository's entries, then the machine's that do not clash.

    Each file is validated alone (so a duplicate executable inside one file still
    refuses).  A machine entry whose id the repository registers is dropped; an
    executable the repository registers is dropped from the machine entries and
    an entry left with none disappears.
    """
    repo_entries: dict[str, Any] = {}
    taken: set[str] = set()
    if repo_raw is not None:
        raw = _expand_registry(repo_raw, root / REGISTRY_RELATIVE_PATH)
        taken.update(n for tc in parse_registry(raw, root).toolchains for n in tc.executables)
        repo_entries = json.loads(raw)["toolchains"]
    machine_entries: dict[str, Any] = {}
    if machine_raw is not None:
        raw = _expand_registry(machine_raw, machine_path)
        _parse_machine(raw, root, machine_path)  # validated alone: a refusal names the file
        declared = json.loads(raw)["toolchains"]
        for toolchain_id, entry in declared.items():
            kept = [name for name in entry["executables"] if name not in taken]
            if toolchain_id not in repo_entries and kept:
                machine_entries[toolchain_id] = {**entry, "executables": kept}
    merged = {**machine_entries, **repo_entries}
    if len(merged) > MAX_TOOLCHAINS:
        raise _invalid("merged_toolchains_exceed_limit")
    out = _canonical_json({"schema_id": REGISTRY_SCHEMA_ID, "toolchains": merged})
    if len(out) > MAX_REGISTRY_BYTES:
        raise _invalid("merged_too_large")
    return out


def _read_registry_bytes(root: Path) -> bytes | None:
    """The registry bytes that decide for ``root``; ``None`` when no file exists, refusal otherwise.

    Without a machine file and without a token in the repository file these are
    the repository file's exact bytes.  A worker process reads the repository
    file only.  Otherwise one merged canonical document.
    """
    repo_raw = _read_repository_bytes(root)
    if _in_worker_sandbox():
        return repo_raw
    machine_path = machine_registry_path()
    machine_raw = _read_bounded(machine_path, f":{machine_path}")
    if machine_raw is None and (repo_raw is None or not _has_token(repo_raw)):
        return repo_raw
    return _merged_registry_bytes(root, repo_raw, machine_raw, machine_path)


def _registry_bytes(source: Path | LaunchBoundRegistry | None, resolved: Path) -> bytes | None:
    """The bytes that decide for ``source``, whose resolved root is ``resolved``."""
    if isinstance(source, LaunchBoundRegistry):
        return source.registry_bytes()
    return _read_registry_bytes(resolved)


def _content_digest(raw: bytes | None) -> str:
    return REGISTRY_ABSENT_DIGEST if raw is None else hashlib.sha256(raw).hexdigest()


def load_registry(root: Path | LaunchBoundRegistry | None = None) -> ToolchainRegistry:
    """Read ONLY the canonical registry; absent means empty, malformed refuses.

    ``root`` must be a coordinator-bound canonical repository, never a worktree
    or candidate; ``None`` keeps the process's canonical root.  A
    :class:`LaunchBoundRegistry` reads the bytes the coordinator sealed.
    """
    resolved = _registry_root(root)
    if resolved is None:
        return _EMPTY_REGISTRY
    raw = _registry_bytes(root, resolved)
    if raw is None:
        return _EMPTY_REGISTRY
    return parse_registry(raw, resolved)


def registry_digest(root: Path | LaunchBoundRegistry | None = None) -> str:
    """Content digest of the registry ``root`` reads, for keying memos (NF-2026-02781).

    ``absent`` for a missing file or unbound root, else the sha256 of the same
    bounded bytes :func:`load_registry` parses -- no parse, so an invalid
    registry still yields a digest and the launch path names the refusal.
    An unreadable or oversized file yields a never-repeating token, so an
    error state is re-checked on the next run and never served from a memo.
    """
    resolved = _registry_root(root)
    if resolved is None:
        return REGISTRY_ABSENT_DIGEST
    try:
        return _content_digest(_registry_bytes(root, resolved))
    except Exception:  # fail closed: unknown registry state never matches a memo
        return f"unreadable:{os.urandom(8).hex()}"


REGISTRY_DOC_RELPATH = "docs/GETTING_STARTED.md#toolchain-registry"
# Shown only while no registry exists, so the setup duty costs no permanent
# context.  It carries the format itself: a hosted repository has no copy of the
# AIWorkHub docs, and nothing here may assume which SDKs a project or host has.
REGISTRY_ABSENT_HINT = (
    "Project setup duty, before the first card: declare the SDKs this project needs in"
    f' {REGISTRY_RELATIVE_PATH.as_posix()}: {{"schema_id":"{REGISTRY_SCHEMA_ID}","toolchains":'
    '{"<id>":{"executables":["<name>"],"roots":["<absolute directory>"]}}}, or "toolchains":{}'
    f" for none. Machine-wide: {MACHINE_REGISTRY_DISPLAY}."
    f" AIWorkHub {REGISTRY_DOC_RELPATH.partition('#')[0]}."
)


def _toolchain_reachability(toolchain: Toolchain, root: Path) -> dict[str, Any]:
    """Stat/exec-bit probe only: never spawns a process.

    ``skipped_for_other_commands`` names a folder that only a command starting
    with one of the entry's own executables can use.
    """
    missing_roots = [root for root in toolchain.roots if not Path(root).is_dir()]
    if missing_roots:
        return {"reachable": False, "reason": f"root_missing:{missing_roots[0]}"}
    directories = (*toolchain.path_prepend, *toolchain.roots)
    # A directory part keeps shutil.which off PATH and, on Windows, off
    # os.curdir, which it searches even ahead of an explicit path=.
    missing = [
        name
        for name in toolchain.executables
        if not any(shutil.which(os.path.join(directory, name)) for directory in directories)
    ]
    if missing:
        return {"reachable": False, "reason": f"executable_not_found:{','.join(missing)}"}
    # The validation rows' own predicate: what it skips must not read as "ok" here.
    _usable, skipped = usable_directories([toolchain], repo=root)
    if skipped:
        detail = f"{skipped[0]['reason']}:{skipped[0]['path']}"
        return {"reachable": True, "reason": f"skipped_for_other_commands:{detail}"}
    return {"reachable": True, "reason": "ok"}


def _repository_ids(root: Path) -> frozenset[str]:
    """The toolchain ids the repository file itself registers; empty when unreadable."""
    try:
        raw = _read_repository_bytes(root)
        document = json.loads(raw.decode("utf-8")) if raw is not None else {}
        return frozenset(k for k in document.get("toolchains", {}) if isinstance(k, str))
    except Exception:  # only labels a source; the real refusal comes from the merged read
        return frozenset()


def registry_status(repo_root: Path) -> dict[str, Any]:
    """Discoverable state of the repository and machine toolchain registries; never raises.

    ``state`` is ``absent`` (with a hint naming both files, the schema and doc),
    ``valid`` (one row per toolchain with its ``source`` -- ``repository`` or
    ``machine`` -- and a stat-only reachability probe) or ``invalid`` (the
    :func:`parse_registry` refusal reason, or the error type).
    """
    status: dict[str, Any] = {
        "state": "invalid",
        "path": REGISTRY_RELATIVE_PATH.as_posix(),
        "schema": REGISTRY_SCHEMA_ID,
    }
    try:
        root = Path(repo_root)
        from .worker_workspace import WorkspaceError

        try:
            raw = _read_registry_bytes(root)
            if raw is None:
                status.update(state="absent", hint=REGISTRY_ABSENT_HINT)
                return status
            registry = parse_registry(raw, root)
        except WorkspaceError as exc:  # the same refusal text load_registry raises
            status["reason"] = str(exc)
            return status
        repository_ids = _repository_ids(root)
        status["state"] = "valid"
        status["toolchains"] = [
            {
                "name": toolchain.id,
                "source": "repository" if toolchain.id in repository_ids else "machine",
                **_toolchain_reachability(toolchain, root),
            }
            for toolchain in registry.toolchains
        ]
    except Exception as exc:  # never raises: an unknown failure is invalid, never valid
        status["state"] = "invalid"
        status.pop("toolchains", None)
        status["reason"] = f"toolchain_registry_status_failed:{type(exc).__name__}"
    return status


def registered_toolchain(
    name: str, registry_root: Path | LaunchBoundRegistry | None = None
) -> Toolchain | None:
    if not name or name in PYTHON_VALIDATION_EXECUTABLES:
        return None
    registry = load_registry() if registry_root is None else load_registry(registry_root)
    return registry.for_executable(name)


def toolchain_for_launch(
    executable: str, *, registry_root: Path | LaunchBoundRegistry | None = None
) -> Toolchain | None:
    """The entry an absolute launch ``executable`` resolves through, else ``None``.

    ``registry_root`` is the launch-bound canonical repo (NF-2026-02767): the
    worker's in-sandbox ``validation_run`` has no canonical-root binding, so it
    passes :func:`workspace_registry` and applies the SAME entry's
    :meth:`Toolchain.launch_env` the coordinator lane applies.
    """
    path = Path(executable)
    if not path.is_absolute() or path.name.lower().startswith("python"):
        return None
    names = {path.name.casefold(), path.stem.casefold()}
    resolved = path.resolve(strict=False)
    for toolchain in load_registry(registry_root).toolchains:
        if not _under(path, toolchain.directories()):
            continue
        if any(name.casefold() in names for name in toolchain.executables):
            return toolchain
        # ``executable`` arrives symlink-resolved, so a registered name that links
        # to a differently named binary matches only by what it resolves to.
        search = os.pathsep.join([*toolchain.path_prepend, os.environ.get("PATH", "")])
        for name in toolchain.executables:
            found = shutil.which(name, path=search)
            if found and Path(found).resolve(strict=False) == resolved:
                return toolchain
    return None


def _root_dir(root: str) -> str:
    """``<root>/bin`` when that is a directory, else ``root``: where a root's tools live."""
    candidate = os.path.join(root, "bin")
    return candidate if os.path.isdir(candidate) else root


def registered_root_dirs(registry: ToolchainRegistry) -> tuple[str, ...]:
    """The executable directory of every root ``registry`` registers (NF-2026-02811).

    ``<root>/bin`` when that is a directory, else the root itself; registry
    order (entries sorted by id, roots as declared), first occurrence wins.
    """
    out: list[str] = []
    seen: set[str] = set()
    for toolchain in registry.toolchains:
        for root in toolchain.roots:
            directory = _root_dir(root)
            key = _norm(directory)
            if key not in seen:
                seen.add(key)
                out.append(directory)
    return tuple(out)


# NF-2026-03105: the validation record field naming every registered directory or
# variable a row left out: ``{"toolchain", "path" | "variable" | "registry", "reason"}``.
TOOLCHAIN_SKIPPED_FIELD = "toolchain_skipped"
_TEMP_ENV_NAMES = ("TMPDIR", "TEMP", "TMP")
_OWNED_ENV_NAMES = (*_TEMP_ENV_NAMES, "HOME", "USERPROFILE")
_MAX_SKIP_DETAIL_CHARS = 240


def _env_key(name: str) -> str:
    return name.upper() if _is_windows() else name


def _env_lookup(env: Mapping[str, str], name: str) -> str:
    key = _env_key(name)
    return next((value for item, value in env.items() if _env_key(item) == key and value), "")


def _path_key(env: Mapping[str, str]) -> str:
    return next((key for key in env if key.upper() == "PATH"), "PATH")


def _lexical(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _skip(toolchain_id: str, kind: str, value: str, reason: str) -> dict[str, str]:
    return {"toolchain": toolchain_id, kind: value[:_MAX_SKIP_DETAIL_CHARS], "reason": reason}


def _root_refusal(directory: str, *, repo_key: str, home_key: str) -> str:
    """``""`` when ``directory`` may be read, else the ``card_read_roots._check_root`` reason.

    One predicate for card read roots and registered roots: a missing root, a
    reparse point, a volume root, one holding the repository or the home
    directory or a profile secret directory (``PROFILE_SECRET_RELATIVE_PATHS``) is
    named, never read.  Another git checkout is allowed here, unlike for a card read
    root: it was registered by name, and SDKs (Flutter, ESP-IDF, emsdk) are checkouts.
    """
    try:
        _check_root(directory, repo_key=repo_key, home_key=home_key)
    except ValueError as exc:  # read_root_invalid:<reason>:<path>
        reason = str(exc).split(":", 2)[1]
        return "" if reason == "foreign_git_repository" else reason  # _check_root's last test
    except OSError as exc:  # an unreadable directory is named, never read
        return f"unreadable:{type(exc).__name__}"
    return ""


def usable_directories(
    toolchains: Sequence[Toolchain],
    *,
    repo: Path | None,
    writable: Sequence[str] = (),
    exclude: Sequence[str] = (),
) -> tuple[list[tuple[str, str]], list[dict[str, str]]]:
    """``(toolchain id, directory)`` a sandboxed row may read, and a skip row for every other.

    Best effort (NF-2026-03105): each directory of ``toolchains`` (roots, then
    ``path_prepend``) passes :func:`_root_refusal` and must neither lie inside nor
    contain ``writable`` (``container_writable``).  ``exclude`` (already covered
    by the head's own entry) and repeats are dropped without a row.  Never raises.
    """
    repo_key = _norm(repo) if repo is not None else ""
    home_key = _norm(Path.home())
    writable_keys = [_norm(path) for path in writable if path]
    seen = {_norm(directory) for directory in exclude}
    usable: list[tuple[str, str]] = []
    skipped: list[dict[str, str]] = []
    for toolchain in toolchains:
        for directory in toolchain.directories():
            key = _norm(directory)
            if key in seen:
                continue
            seen.add(key)
            reason = _root_refusal(directory, repo_key=repo_key, home_key=home_key)
            if not reason and any(_contains(w, key) or _contains(key, w) for w in writable_keys):
                reason = "container_writable"
            if reason:
                skipped.append(_skip(toolchain.id, "path", directory, reason))
            else:
                usable.append((toolchain.id, directory))
    return usable, skipped


@dataclass
class RowToolchains:
    """One validation row's registered toolchain environment (NF-2026-03105).

    ``env`` is the row env.  ``head`` is the entry the row's head resolved
    through (strict, first, as before); ``directories`` are the other entries'
    usable directories, ``(toolchain id, directory)``, on PATH ahead of the
    ambient PATH when ``head`` is set and after it when not
    (:func:`row_toolchains`); ``skipped`` names every directory or variable left out.
    """

    env: dict[str, str]
    head: Toolchain | None = None
    directories: tuple[tuple[str, str], ...] = ()
    skipped: list[dict[str, str]] = dataclass_field(default_factory=list)

    def evidence(self) -> dict[str, Any]:
        """The record fields naming what this row left out; empty when nothing was."""
        return {TOOLCHAIN_SKIPPED_FIELD: [dict(row) for row in self.skipped]} if self.skipped else {}

    def read_grants(
        self,
        env: Mapping[str, str],
        *,
        covered: Sequence[str],
        granted: Sequence[ContainerGrant] = (),
    ) -> tuple[dict[str, str], list[ContainerGrant]]:
        """``env`` and the persistent read/execute grants this row adds (Windows).

        The head's entry keeps :meth:`Toolchain.read_grants` and its refusal.  A
        gap-filler directory inside or containing ``covered`` is left out of the
        grants and of PATH and named; one an earlier grant (``granted``, the
        head's) already covers is not granted again (grants persist, paid once).
        """
        grants = self.head.read_grants(covered=covered) if self.head is not None else []
        out = dict(env)
        if not self.directories:
            return out, grants
        from .windows_appcontainer import ContainerGrant, outside_system_trees

        writable = [_norm(path) for path in covered]
        held = [_norm(grant.path) for grant in (*granted, *grants) if grant.access != "traverse"]
        refused: list[str] = []
        extra: list[ContainerGrant] = []
        for toolchain_id, directory in self.directories:
            key = _norm(directory)
            if any(_contains(w, key) or _contains(key, w) for w in writable):
                refused.append(key)
                self.skipped.append(_skip(toolchain_id, "path", directory, "container_writable"))
            elif not any(_contains(other, key) for other in held):
                held.append(key)
                extra.append(ContainerGrant(directory, "read_execute", persistent=True))
        if refused:
            path_key = _path_key(out)
            out[path_key] = os.pathsep.join(
                part
                for part in out.get(path_key, "").split(os.pathsep)
                if not part or not any(_contains(key, _norm(part)) for key in refused)
            )
        return out, [*grants, *outside_system_trees(extra)]


def _head_env(toolchain: Toolchain, env: Mapping[str, str]) -> dict[str, str]:
    """:meth:`Toolchain.launch_env`, then the head entry's own root directories ahead of PATH."""
    out = toolchain.launch_env(env)
    leading = {_norm(directory) for directory in toolchain.path_prepend}
    own: list[str] = []
    for root in toolchain.roots:
        directory = _root_dir(root)
        if _norm(directory) not in leading:
            leading.add(_norm(directory))
            own.append(directory)
    if own:
        path_key = _path_key(out)
        existing = env.get(path_key)
        out[path_key] = os.pathsep.join(
            [*toolchain.path_prepend, *own, *([existing] if existing else [])]
        )
    return out


def _gap_filler_env(
    others: Sequence[Toolchain], out: dict[str, str], skipped: list[dict[str, str]]
) -> None:
    """Set each other entry's variable the row does not set yet; a disputed one is named."""
    values: dict[str, dict[str, list[str]]] = {}
    names: dict[str, str] = {}
    for toolchain in others:
        for name, value in toolchain.env:
            key = _env_key(name)
            names.setdefault(key, name)
            values.setdefault(key, {}).setdefault(value, []).append(toolchain.id)
    present = {_env_key(name) for name in out}
    temp = next((v for v in (_env_lookup(out, n) for n in _TEMP_ENV_NAMES) if v), "")
    for key in sorted(values):
        if key in present:
            continue
        by_value = values[key]
        if len(by_value) > 1:
            owners = ",".join(sorted({tc for ids in by_value.values() for tc in ids}))
            skipped.append(_skip(owners, "variable", names[key], "conflicting_values"))
            continue
        ((value, owners_list),) = by_value.items()
        if REQUEST_TEMP_TOKEN in value and not temp:
            skipped.append(
                _skip(",".join(owners_list), "variable", names[key], "request_temp_unavailable")
            )
            continue
        out[names[key]] = value.replace(REQUEST_TEMP_TOKEN, temp)


def row_toolchains(
    toolchain: Toolchain | None,
    env: Mapping[str, str],
    *,
    registry_root: Path | LaunchBoundRegistry | None = None,
) -> RowToolchains:
    """The registered toolchain environment of one row whose head resolved to ``toolchain``.

    NF-2026-03105, every row on every OS.  ``toolchain`` (the head's own entry)
    stays strict and first (:meth:`Toolchain.launch_env`, then its own roots).
    Every other entry is a best-effort extra whose usable directories go:

    * registered head: after the head's ``path_prepend`` and root dirs and AHEAD
      of the ambient PATH (NF-2026-02811: a compiler a CMake preset names by bare
      name comes from its registered root, never from a copy earlier on the
      ambient PATH -- even when that directory is on the ambient PATH too);
    * unregistered head (``None``: python, pytest, npm, a system tool): AFTER the
      ambient PATH, so a registered ``python``/``git`` never shadows the row's own.

    Either way an entry's variable is set only when unset, and one two entries
    disagree on is set by neither.  A missing, refused or container-writable
    directory (:func:`usable_directories`) is named in ``skipped`` and never
    fails the row.  An empty registry returns ``env`` unchanged.
    """
    try:
        registry = load_registry(registry_root)
    except Exception as exc:  # the head resolved, so only an unregistered head lands here
        if toolchain is not None:
            raise
        reason = f"registry_unavailable:{type(exc).__name__}"
        return RowToolchains(dict(env), skipped=[_skip("*", "registry", str(exc), reason)])
    if not registry.toolchains:
        return RowToolchains(dict(env), head=toolchain)
    out = dict(env) if toolchain is None else _head_env(toolchain, env)
    others = [tc for tc in registry.toolchains if toolchain is None or tc.id != toolchain.id]
    usable, skipped = usable_directories(
        others,
        repo=_registry_root(registry_root),
        writable=[_env_lookup(out, name) for name in _OWNED_ENV_NAMES],
        exclude=toolchain.directories() if toolchain is not None else (),
    )
    accepted = {_norm(directory) for _id, directory in usable}
    path_key = _path_key(out)
    ambient = env.get(path_key) or ""  # the row's own PATH, before the head's entry ran
    current = out.get(path_key) or ""
    parts = current.split(os.pathsep) if current else []
    # The head's leading directories: everything _head_env put ahead of the ambient PATH.
    lead = parts[: len(parts) - (len(ambient.split(os.pathsep)) if ambient else 0)]
    # Unregistered head: a directory the ambient PATH already has is not repeated.
    # Registered head: only the head's own leading directories are, so a usable
    # directory also on the ambient PATH is still placed ahead of it.
    have = {_lexical(part) for part in (lead if toolchain is not None else parts) if part}
    tail: list[str] = []
    for other in others:
        # A path_prepend directory that is itself usable; a root's tools dir when the root is.
        candidates = [d for d in other.path_prepend if _norm(d) in accepted]
        candidates += [_root_dir(root) for root in other.roots if _norm(root) in accepted]
        for directory in candidates:
            if _lexical(directory) not in have:
                have.add(_lexical(directory))
                tail.append(directory)
    if tail:
        ambient_part = [ambient] if ambient else []
        order = [*ambient_part, *tail] if toolchain is None else [*lead, *tail, *ambient_part]
        out[path_key] = os.pathsep.join(order)
    _gap_filler_env(others, out, skipped)
    return RowToolchains(out, head=toolchain, directories=tuple(usable), skipped=skipped)


def launch_row_toolchains(
    executable: str,
    env: Mapping[str, str],
    *,
    applies: bool = True,
    registry_root: Path | LaunchBoundRegistry | None = None,
) -> RowToolchains:
    """:func:`row_toolchains` for a row launched as ``executable`` -- the ONE call both lanes make.

    The coordinator's AppContainer and Linux lanes and the worker's own test
    lane all build a row's toolchain environment here (NF-2026-03105).
    ``applies=False`` (a row another lane owns) leaves ``env`` unchanged.
    """
    if not applies:
        return RowToolchains(dict(env))
    head = toolchain_for_launch(executable, registry_root=registry_root)
    return row_toolchains(head, env, registry_root=registry_root)


def registered_read_dirs(
    *, writable: Sequence[str] = (), registry_root: Path | LaunchBoundRegistry | None = None
) -> list[str]:
    """Every usable registered directory, head or not: the Linux identity binds (NF-2026-03105).

    An unreadable registry binds nothing: a registered head then refuses at resolution.
    """
    try:
        registry = load_registry(registry_root)
    except Exception:  # the head's resolution names the refusal; a bind list never does
        return []
    if not registry.toolchains:
        return []
    usable, _skipped = usable_directories(
        registry.toolchains, repo=_registry_root(registry_root), writable=writable
    )
    return [directory for _id, directory in usable]


def toolchain_row_env(
    toolchain: Toolchain | None,
    env: Mapping[str, str],
    *,
    registry_root: Path | LaunchBoundRegistry | None = None,
) -> dict[str, str]:
    """The row env of :func:`row_toolchains` (NF-2026-02811, NF-2026-03105)."""
    return row_toolchains(toolchain, env, registry_root=registry_root).env


# NF-2026-01090: the POSIX PATH the validation lane runs commands with
# (``worker_workspace.sanitized_env``). A bare system tool is resolved on THIS
# path first, so the executable that is resolved is the one the lane would find.
VALIDATION_POSIX_PATH = "/usr/local/bin:/usr/bin:/bin"
# Names resolved on the ambient PATH first (version-manager installs such as nvm).
AMBIENT_FIRST_EXECUTABLES = frozenset({"node", "npm", "npx"})


def _discover_unregistered_executable(name: str) -> str | None:
    """Where a bare approved system tool (no registered toolchain) lives.

    POSIX: the validation lane's PATH first, the ambient ``PATH`` only when it
    is not found there, so ``cmake`` is ``/usr/bin/cmake`` even when the hub's
    PATH lists ``~/.local/bin`` first. Node-family names and Windows keep the
    ambient-first lookup.
    """
    if platform_io.is_windows() or name in AMBIENT_FIRST_EXECUTABLES:
        return shutil.which(name)
    return shutil.which(name, path=VALIDATION_POSIX_PATH) or shutil.which(name)


VALIDATION_EXECUTABLE_REFUSAL_PREFIXES = (
    "validation_executable_not_approved:",
    "validation_executable_unavailable:",
    "validation_executable_not_executable:",
)


def validation_executable_refusal_code(message: str) -> str:
    """The exact head-resolution refusal code carried by ``message``, else ``""``."""
    text = str(message or "")
    # The diagnosis prefixes name a head; repository_owned and
    # outside_toolchain_roots name a resolved path but are refusals too.
    prefixes = (
        *VALIDATION_EXECUTABLE_REFUSAL_PREFIXES,
        "validation_executable_repository_owned:",
        "validation_executable_outside_toolchain_roots:",
        f"{REGISTRY_UNAVAILABLE_IN_SANDBOX}:",  # NF-2026-02847: no registry could decide
    )
    return text if text.startswith(prefixes) else ""


def _resolve_trusted_system_validation_executable(
    name: str,
    repo: Path | None = None,
    *,
    registry_root: Path | LaunchBoundRegistry | None = None,
) -> Path:
    """Resolve one explicitly approved host tool to an immutable absolute path.

    ``registry_root`` is the coordinator-bound canonical repo whose registry
    decides (NF-2026-02554); ``None`` keeps :func:`canonical_repo_root`.
    """
    toolchain = (
        registered_toolchain(name)
        if registry_root is None
        else registered_toolchain(name, registry_root)
    )
    if toolchain is None and name not in SYSTEM_VALIDATION_EXECUTABLES:
        raise _refusal(f"validation_executable_not_approved:{name}")
    if toolchain is None:
        discovered = _discover_unregistered_executable(name)
    else:
        # NF-2026-02554: a roots-only entry (the shape registry_entry_remedy
        # prints) resolves inside its own roots even when the sandbox PATH
        # lacks them; ``_under`` below still bounds the result to the entry.
        search = os.pathsep.join(
            [*toolchain.path_prepend, *toolchain.roots, os.environ.get("PATH", "")]
        )
        discovered = shutil.which(name, path=search)
    if not discovered:
        raise _refusal(f"validation_executable_unavailable:{name}")
    try:
        resolved = Path(discovered).resolve(strict=True)
    except OSError as exc:
        raise _refusal(f"validation_executable_unavailable:{name}") from exc
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise _refusal(f"validation_executable_not_executable:{resolved}")
    if repo is not None:
        try:
            resolved.relative_to(repo.resolve(strict=False))
        except ValueError:
            pass
        else:
            raise _refusal(f"validation_executable_repository_owned:{resolved}")
    if toolchain is not None and not _under(resolved, toolchain.directories()):
        raise _refusal(f"validation_executable_outside_toolchain_roots:{resolved}")
    return resolved


@dataclass(frozen=True)
class ToolchainProbe:
    status: str
    reason: str = ""


# (result, ``time.monotonic()`` until which it may be reused)
_PROBES: dict[tuple[str, str], tuple[ToolchainProbe, float]] = {}


def _launch_in_appcontainer(argv: list[str], repo: Path) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` through the same AppContainer validation launch a command uses."""
    from . import worker_workspace as ww

    with tempfile.TemporaryDirectory(prefix="toolchain-probe-", ignore_cleanup_errors=True) as raw:
        request_id = "toolchain-probe"
        root = Path(raw) / request_id
        worktree, home = root / "worktree", root / "home"
        worktree.mkdir(parents=True)
        home.mkdir()
        workspace = ww.WorkerWorkspace(
            request_id=request_id,
            repo=repo,
            path=worktree,
            home=home,
            allowed_writes=(),
            parent_baseline={},
            workspace_baseline={},
        )
        env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "COMSPEC", "PATHEXT") if key in os.environ}
        env.update(HOME=str(home), USERPROFILE=str(home), TMPDIR=str(home), TEMP=str(home), TMP=str(home))
        return ww._run_appcontainer_validation(
            argv,
            workspace=workspace,
            adapter_id="toolchain_probe",
            cwd=worktree,
            env=env,
            timeout_seconds=PROBE_TIMEOUT_SECONDS,
        )


def _probe(
    repo: Path,
    toolchain: Toolchain,
    launch: Callable[[list[str], Path], subprocess.CompletedProcess[str]],
) -> ToolchainProbe:
    try:
        executable = _resolve_trusted_system_validation_executable(toolchain.executables[0], repo)
        result = launch([str(executable), "--version"], repo)
    except subprocess.TimeoutExpired:
        return ToolchainProbe("unreachable", PROBE_TIMEOUT_REASON)
    except Exception as exc:  # a probe that cannot launch is unreachable, never a preflight crash
        return ToolchainProbe("unreachable", " ".join(str(exc).split())[:160] or type(exc).__name__)
    if result.returncode != 0:
        return ToolchainProbe("unreachable", f"exit_{result.returncode}")
    return ToolchainProbe("reachable")


def probe_toolchain(
    repo: Path,
    toolchain_id: str,
    *,
    launch: Callable[[list[str], Path], subprocess.CompletedProcess[str]] | None = None,
) -> ToolchainProbe:
    """Run ``<first executable> --version`` through the launch path; memoized per (id, registry sha256).

    A timeout says the machine was busy, not that the tool is missing, so it expires.
    """
    registry = load_registry()
    toolchain = registry.get(toolchain_id)
    if toolchain is None:
        return ToolchainProbe("unreachable", "not_registered")
    if launch is None:
        if not _is_windows():
            return ToolchainProbe("backend_not_probed")
        launch = _launch_in_appcontainer
    key = (toolchain_id, registry.sha256)
    cached = _PROBES.get(key)
    if cached is not None and time.monotonic() < cached[1]:
        return cached[0]
    probe = _probe(repo, toolchain, launch)
    if len(_PROBES) >= MAX_MEMOIZED_PROBES:
        _PROBES.pop(next(iter(_PROBES)))
    timed_out = probe.reason == PROBE_TIMEOUT_REASON
    _PROBES[key] = (probe, time.monotonic() + PROBE_TIMEOUT_TTL_SECONDS if timed_out else math.inf)
    return probe


def toolchain_unreachable_reason(repo: Path, head: str) -> str | None:
    """``toolchain_unreachable:<id>:<reason>`` when ``head`` is a registered but unreachable tool."""
    toolchain = registered_toolchain(head)
    if toolchain is None:
        return None
    probe = probe_toolchain(repo, toolchain.id)
    if probe.status != "unreachable":
        return None
    return f"toolchain_unreachable:{toolchain.id}:{probe.reason}"
