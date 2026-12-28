"""Coordinator-owned authority for ordinary validation toolchains.

The authority intentionally delegates parsing and executable normalization to
``worker_workspace``.  It records what that trusted boundary resolved; it does
not introduce a second PATH resolver or a task-card capability vocabulary.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import platform
import re
import shlex
import shutil
import site
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from . import platform_io, terminal_authority

SCHEMA_ID = "aiworkhub.toolchain_authority.v1"
RECEIPT_SCHEMA_ID = "aiworkhub.toolchain_authority.receipt.v1"
RECEIPT_CARD_KEY = "toolchain_authority_receipt"
REGISTRY_SCHEMA_ID = "aiworkhub.toolchain_registry.v1"
_FINGERPRINT_LIMIT = 1024 * 1024
_REGISTRY_RELATIVE = "aiworkhub.toolchain.json"
_SUPPORTED_SANDBOX_CAPABILITIES = frozenset({"validation_subprocess"})
_REPOSITORY_METADATA = (
    _REGISTRY_RELATIVE,
    "pyproject.toml",
    "requirements.txt",
    "requirements-dev.txt",
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
)
_VERSION_RE = re.compile(r"\d+(?:\.\d+)*")

_SECRET_ENV_VARS = (
    "AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY",
    "AIWORKHUB_TOOLCHAIN_AUTHORITY_SECRET",
)
_SECRET_RELATIVE = ".aiworkhub/toolchain-authority/receipt-hmac.key"
_RECEIPT_MAC_KEY = "receipt_mac"


# NF-2026-00625: a declared validation command is resolved by the coordinator
# against the CANONICAL repository, but it is executed by a worker inside an
# isolated git worktree. A git worktree materializes tracked content, so a
# repository-relative path that git does not track is present for the
# coordinator and absent for the worker -- the command passes preflight and
# then cannot possibly run.
#
# Measured on this repository's canonical ledger: of 1,053 validation_failed
# records carrying a declared command, 196 attempts across 138 distinct tasks
# named a repository-local virtualenv binary, and a filesystem census of the
# 18 live worker worktrees found 0 of them containing a virtualenv directory.
#
# Deliberately narrow, and the boundary is stated rather than guessed: this
# resolves only repository-relative paths, where "present for the coordinator,
# untracked, therefore absent for the worker" is a provable fact from the git
# index. It says NOTHING about bare PATH executables such as node/npm/npx --
# whether a given adapter's sandbox grants those is adapter policy this module
# cannot observe, and inventing a verdict there would be an unmeasured bound.
WORKER_WORKTREE_ABSENT = "repository_path_untracked_so_absent_from_worker_worktree"


def repository_tracked_paths(repo: Path) -> frozenset[str]:
    """Every path git tracks for ``repo``, as repo-relative POSIX strings.

    Returns an empty set when git is unavailable or the directory is not a
    work tree. An empty set makes ``worker_workspace_unresolvable_paths``
    report nothing, which is the fail-open direction on purpose: this check
    may only ever ADD a refusal it can prove, never manufacture one from a
    missing git.
    """
    import subprocess

    try:
        completed = subprocess.run(
            ["git", "-C", str(repo), "ls-files", "-z"],
            capture_output=True,
            check=False,
            timeout=120,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return frozenset()
    if completed.returncode != 0:
        return frozenset()
    return frozenset(
        chunk.decode("utf-8", "surrogateescape")
        for chunk in completed.stdout.split(b"\0")
        if chunk
    )


def worker_workspace_unresolvable_paths(
    repo: Path,
    command: str,
    *,
    tracked: frozenset[str],
    generated_paths: frozenset[str] = frozenset(),
    externally_supplied_paths: frozenset[str] = frozenset(),
) -> tuple[tuple[str, str], ...]:
    """Repository-relative tokens a worker's worktree cannot supply.

    Pure apart from stat-ing the coordinator's own repository: no network, no
    mutation, no subprocess. Returns ``(token, reason)`` pairs, empty when
    every repository-relative token in ``command`` is tracked and therefore
    materialized in the worker's worktree, or was already resolved to an
    authenticated external toolchain executable by ``ToolchainAuthority``.
    """
    if not tracked:
        return ()
    try:
        tokens = shlex.split(command)
    except ValueError:
        return ()

    findings: list[tuple[str, str]] = []
    seen: set[str] = set()
    for token in tokens:
        if not token or token.startswith("-"):
            continue
        if "/" not in token or token.startswith("/") or ":" in token:
            continue
        candidate = os.path.normpath(token)
        if candidate.startswith("..") or candidate in seen:
            continue
        seen.add(candidate)
        posix = Path(candidate).as_posix()
        if path_is_generated(posix, generated_paths) or posix in externally_supplied_paths:
            continue
        if posix in tracked:
            continue
        prefix = posix + "/"
        if any(entry.startswith(prefix) for entry in tracked):
            continue
        # Untracked. It only matters when it exists for the coordinator:
        # a path missing on both sides is already reported by the existing
        # executable/repository_input checks, and reporting it twice would
        # just duplicate an existing refusal.
        if (repo / candidate).exists():
            findings.append((posix, WORKER_WORKTREE_ABSENT))
    return tuple(findings)


CARD_CONTRACT_INPUT_MISSING = "workspace_required_input_missing"


def card_contract_missing_inputs(
    repo: Path, card: Mapping[str, Any]
) -> tuple[tuple[str, str], ...]:
    """Card-pure inputs a validation command needs and nothing can supply.

    ``(token, reason)`` pairs, empty when every repository-relative input a
    declared validation command reads either exists in the canonical repository
    or is a declared output this card authorizes the worker to create.

    This is the CHEAP half of what ``ToolchainAuthority.evaluate`` proves, split
    out so it can run at card CREATION. The measurement that forced the split:
    ``evaluate`` costs 15.0s on this repository for one card, essentially all of
    it inside ``worker_workspace._declared_workspace_seed_closure`` (13.5s), which
    resolves the whole sparse import closure. Paying 15s on every
    ``aiworkhub_task_create`` to learn a fact that four filesystem stats decide is
    not a trade a creation path may make. The closure keeps its authority at
    launch; this only ever ADDS the same refusal earlier, and only for the two
    conditions it can prove:

    * ``workspace_required_input_missing`` -- the path is not in the repository
      and is not a declared output, so no worker can produce it;
    * ``repository_path_untracked_so_absent_from_worker_worktree`` -- the path
      exists for the coordinator but git does not track it, so the worker's
      worktree cannot materialize it.

    Deliberately silent about host capability (a missing ruff, an absent module,
    a sandbox lane): those are repairable, the launcher repairs them, and the
    machine composing a card is not necessarily the machine that runs it.

    Operand classification has exact parity with what ``worker_workspace``
    applies at launch rather than a second, hand-rolled notion of "looks like a
    path": commands are parsed with ``worker_workspace._parse_validation_command_detailed``
    (so a ``cd`` target is honored the same way launch honors it),
    option-with-value flags are skipped with ``worker_workspace._VALIDATION_OPTIONS_WITH_VALUE``,
    and a command head is recognized as a trusted ``<python> -m <validator>``
    invocation with ``worker_workspace._is_module_validator_invocation`` -- the
    exact predicate launch itself calls before running the command, imported
    rather than restated so the two checks cannot silently diverge.
    """
    commands = tuple(
        value
        for value in (card.get("validation") or [])
        if isinstance(value, str) and value.strip()
    )
    if not commands:
        return ()
    from . import worker_workspace

    # A declared output is a capability the worker HAS: the card authorizes it
    # to create the file, so its absence today is the point of the card, not a
    # defect. Mirrors ``_exact_required_card_inputs``'s ``exempt`` set exactly.
    exempt: set[str] = set()
    for field in ("allowed_writes", "required_outputs"):
        for value in card.get(field) or []:
            try:
                exempt.add(Path(os.path.normpath(str(value))).as_posix())
            except (OSError, ValueError):
                continue
    generated: set[str] = set()
    tracked = repository_tracked_paths(repo)
    findings: list[tuple[str, str]] = []
    seen: set[str] = set()
    for command in commands:
        generated.update(declared_compiler_outputs(command))
        try:
            tokens, _components, _tmpdir, cd_relative = (
                worker_workspace._parse_validation_command_detailed(command)
            )
        except worker_workspace.WorkspaceError as exc:
            # NF-2026-00850: a shell-builtin head (``test ! -e <path>``) can never
            # run -- validation spawns no shell -- so name it here rather than
            # skipping it silently and leaving launch to refuse ``executable:test``.
            if str(exc).startswith(worker_workspace.VALIDATION_SHELL_BUILTIN_UNSUPPORTED):
                findings.append(
                    (command[:240], worker_workspace.VALIDATION_SHELL_BUILTIN_UNSUPPORTED)
                )
            continue
        except ValueError:
            continue
        skip_next = False
        for token_index, raw in enumerate(tokens):
            if skip_next:
                skip_next = False
                continue
            if raw in worker_workspace._VALIDATION_OPTIONS_WITH_VALUE:
                skip_next = True
                continue
            if token_index == 0:
                name = PurePosixPath(raw.replace("\\", "/")).name
                stem = name[:-4] if name.lower().endswith(".exe") else name
                if (
                    stem in worker_workspace._TRUSTED_VALIDATION_BARE_EXECUTABLES
                    or worker_workspace._is_module_validator_invocation(list(tokens))
                ):
                    continue
            # A pytest node id authenticates only its file component; the
            # ``::class::test`` tail is selection metadata, not a path.
            token = raw.split("::", 1)[0]
            if not token or token.startswith("-") or token.startswith("/"):
                continue
            if any(char in token for char in "*?["):
                continue
            if "/" not in token or ":" in token or "=" in token:
                continue
            candidate = token
            if cd_relative:
                candidate = os.path.normpath(str(PurePosixPath(cd_relative) / candidate))
            else:
                candidate = os.path.normpath(candidate)
            if candidate.startswith("..") or candidate in seen:
                continue
            seen.add(candidate)
            posix = Path(candidate).as_posix()
            if posix in exempt or path_is_generated(posix, generated):
                continue
            path = repo / candidate
            if not path.exists():
                findings.append((posix, CARD_CONTRACT_INPUT_MISSING))
                continue
            if path.is_dir() and not path.is_symlink():
                continue
            if tracked and posix not in tracked:
                prefix = posix + "/"
                if not any(entry.startswith(prefix) for entry in tracked):
                    findings.append((posix, WORKER_WORKTREE_ABSENT))
    return tuple(findings)


def read_first_missing_entries(
    repo: Path,
    entries: Iterable[Any],
    allowed_writes: Iterable[Any] = (),
    dependency_writes: Iterable[Any] = (),
) -> tuple[str, ...]:
    """The ``read_first`` entries whose path does not exist in ``repo`` (NF-2026-02999).

    One owner for the existence rule creation refuses on, so task_create, the
    template path and needfix conversion cannot diverge. An entry is a
    repository-relative path with an optional ``:N`` / ``:N-M`` suffix (the
    suffix grammar is ``reject_review_amendments.READ_FIRST_ENTRY``, imported
    rather than restated). A path that is absolute, climbs out with ``..`` or
    resolves outside ``repo`` is not in the repository and is reported missing.
    An absent path the card's own ``allowed_writes`` covers is not missing: the
    card creates it (templates derive read_first from the card's production and
    test paths). Coverage is the worker scope gate's own matcher
    (``worker_workspace._matches``: exact or segment-wise glob), imported rather
    than restated.
    ``dependency_writes`` (NF-2026-03252) are the required_outputs and
    allowed_writes of the cards named in the card's ``depends_on``: a path one
    of them covers is created before this card launches, so it is not missing
    either.  The same matcher decides; any other absent path stays missing.
    Returns the offending entries as declared, in order, deduplicated.
    """
    from . import worker_workspace
    from .reject_review_amendments import READ_FIRST_ENTRY

    writes = [
        str(item)
        for item in (*allowed_writes, *dependency_writes)
        if isinstance(item, str) and item.strip()
    ]

    def _written_by_card(rel: str) -> bool:
        if not writes or not rel:
            return False
        try:
            return worker_workspace._matches(rel, writes)
        except (worker_workspace.WorkspaceError, ValueError):
            return False

    try:
        base = repo.resolve()
    except OSError:
        return tuple(dict.fromkeys(str(entry) for entry in entries))
    missing: list[str] = []
    for entry in entries:
        text = str(entry)
        if text in missing:
            continue
        match = READ_FIRST_ENTRY.match(text.strip())
        rel = match.group("path") if match else text.strip()
        try:
            target = (base / rel).resolve()
            target.relative_to(base)
            present = bool(rel) and "\x00" not in rel and target.exists()
        except (OSError, ValueError):
            present = False
        if not present and not _written_by_card(rel):
            missing.append(text)
    return tuple(missing)


def path_is_generated(posix: str, generated: Iterable[str]) -> bool:
    """True when ``posix`` is a generated output or lies under one."""
    return any(posix == output or posix.startswith(output + "/") for output in generated)


def _relative_output(raw: str) -> str:
    if not raw or raw.startswith(("/", "\\")) or ":" in raw:
        return ""
    candidate = os.path.normpath(raw)
    if candidate.startswith("..") or candidate == ".":
        return ""
    return Path(candidate).as_posix()


def declared_compiler_outputs(command: str) -> frozenset[str]:
    """Return repository-relative outputs an earlier validation step creates.

    A later validation command may execute a binary created by an earlier
    compile command, or read under a directory created by ``cmake -B``,
    ``mkdir``, ``meson setup`` or ``--out-dir``.  Such a path is intentionally
    untracked but is still available in the worker workspace, so it must not be
    classified as an impossible coordinator-only dependency.
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        return frozenset()
    if not tokens:
        return frozenset()
    head = PurePosixPath(tokens[0].replace("\\", "/")).name
    head = head[:-4] if head.lower().endswith(".exe") else head
    raws: list[str] = []
    for index, token in enumerate(tokens):
        following = tokens[index + 1] if index + 1 < len(tokens) else ""
        if token in ("-o", "--out-dir", "--outdir") or (token == "-B" and head == "cmake"):
            raws.append(following)
        elif token.startswith("--out-dir=") or token.startswith("--outdir="):
            raws.append(token.partition("=")[2])
        elif token.startswith("-o") and len(token) > 2:
            raws.append(token[2:])
        elif token.startswith("-B") and len(token) > 2 and head == "cmake":
            raws.append(token[2:])
    if head == "mkdir":
        # -m/--mode take a value: a permission mode, not a directory.
        raws.extend(
            token for previous, token in zip(tokens, tokens[1:])
            if not token.startswith("-") and previous not in ("-m", "--mode")
        )
    elif head == "meson" and len(tokens) > 2 and tokens[1] == "setup":
        # The builddir is the first positional; a bare "--option" or "-D" before
        # it takes the next token as its value unless it is a known switch.
        switches = {"--reconfigure", "--wipe", "--clearcache", "--werror", "--strip",
                    "--fatal-meson-warnings", "--vsenv"}
        index = 2
        while index < len(tokens):
            token = tokens[index]
            if not token.startswith("-"):
                raws.append(token)
                break
            takes_value = "=" not in token and (
                token == "-D" or (token.startswith("--") and token not in switches)
            )
            index += 2 if takes_value else 1
    return frozenset(filter(None, (_relative_output(raw) for raw in raws)))


class ProvisioningDomain(str, Enum):
    """Typed boundary for capabilities deliberately outside ordinary tools."""

    REPOSITORY_OVERLAY = "repository_overlay"
    KERNEL_BACKEND = "kernel_backend"


class ProvisioningExtension(Protocol):
    """Future coordinator provisioners must remain explicit and separately typed."""

    domain: ProvisioningDomain

    def provision(self, repo: Path, request: Mapping[str, object]) -> object: ...


@dataclass(frozen=True, slots=True)
class MissingRequirement:
    kind: str
    value: str
    command: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "value": self.value, "command": self.command}


@dataclass(frozen=True, slots=True)
class ExecutableFact:
    requested: str
    canonical_path: str
    device: int
    inode: int
    size: int
    mode: int
    mtime_ns: int
    fingerprint: str
    version_fact: str

    def as_dict(self) -> dict[str, object]:
        return {
            "requested": self.requested,
            "canonical_path": self.canonical_path,
            "device": self.device,
            "inode": self.inode,
            "size": self.size,
            "mode": self.mode,
            "mtime_ns": self.mtime_ns,
            "fingerprint": self.fingerprint,
            "version_fact": self.version_fact,
        }


@dataclass(frozen=True, slots=True)
class ProjectToolRequirement:
    name: str
    commands: tuple[str, ...]
    minimum_version: str = ""


@dataclass(frozen=True, slots=True)
class ProjectToolchainRegistry:
    fingerprint: str
    requirements: tuple[ProjectToolRequirement, ...]
    sandbox_capabilities: tuple[str, ...]
    missing: tuple[MissingRequirement, ...] = ()


@dataclass(frozen=True, slots=True)
class AuthoritySnapshot:
    schema_id: str
    repository: str
    path: str
    executables: tuple[ExecutableFact, ...]
    modules: tuple[str, ...]
    repository_fingerprint: str
    missing: tuple[MissingRequirement, ...]
    digest: str
    registry_fingerprint: str = ""
    cache_identity: str = ""

    @property
    def available(self) -> bool:
        return not self.missing

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_id": self.schema_id,
            "repository": self.repository,
            "path": self.path,
            "executables": [fact.as_dict() for fact in self.executables],
            "modules": list(self.modules),
            "repository_fingerprint": self.repository_fingerprint,
            "missing": [fact.as_dict() for fact in self.missing],
            "digest": self.digest,
            "registry_fingerprint": self.registry_fingerprint,
            "cache_identity": self.cache_identity,
        }


UNWINNABLE_REFUSAL_PREFIX = "task_contract_unwinnable:"
_MAX_UNWINNABLE_REMEDIES = 4


def unwinnable_refusal(missing: Iterable[MissingRequirement]) -> str:
    """The launch refusal text for unmet toolchain requirements (NF-2026-02166).

    The ``task_contract_unwinnable:<json list>`` prefix is classified on by the
    dependency autolauncher and is unchanged.  When a missing ``executable`` is
    a bare name that resolves on PATH it is an unregistered toolchain, so the
    same ``toolchains.json`` remedy the validation lane gives is appended, with
    the install root of the symlink-resolved target.  A bare name that is not on
    PATH, or an absolute path, keeps the plain text.
    """
    facts = tuple(missing)
    detail = json.dumps(
        [f"{fact.kind}:{fact.value}" for fact in facts],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    remedies: list[str] = []
    for fact in facts:
        name = fact.value
        if fact.kind != "executable" or fact.command or not name:
            continue
        if os.path.isabs(name) or "/" in name or "\\" in name:
            continue
        found = shutil.which(name)
        if not found:
            continue
        from .validation_spawn_diagnosis import _install_root, registry_entry_remedy

        root = _install_root(Path(found).resolve(strict=False))
        remedies.append(registry_entry_remedy(name, str(root)))
        if len(remedies) >= _MAX_UNWINNABLE_REMEDIES:
            break
    if not remedies:
        return f"{UNWINNABLE_REFUSAL_PREFIX}{detail}"
    return f"{UNWINNABLE_REFUSAL_PREFIX}{detail}; " + "; ".join(remedies)


def _decode_secret(value: str) -> bytes:
    raw = value.strip()
    if not raw:
        return b""
    if raw.startswith("hex:"):
        try:
            return bytes.fromhex(raw[4:])
        except ValueError:
            return b""
    if re.fullmatch(r"[0-9a-fA-F]{64,}", raw) and len(raw) % 2 == 0:
        try:
            return bytes.fromhex(raw)
        except ValueError:
            return b""
    return raw.encode("utf-8", errors="surrogateescape")


def _authority_secret_with_reason(
    repo: Path, *, create: bool
) -> tuple[bytes, str]:
    for name in _SECRET_ENV_VARS:
        secret = _decode_secret(os.environ.get(name, ""))
        if len(secret) >= 16:
            return secret, ""
    key_path = repo / _SECRET_RELATIVE
    if not create and not key_path.exists():
        return b"", "key_absent"
    try:
        return terminal_authority.load_or_create_key(key_path), ""
    except RuntimeError as exc:
        return b"", str(exc)
    except OSError as exc:
        return (
            b"",
            f"{type(exc).__name__}:errno={exc.errno}:winerror={getattr(exc, 'winerror', None)}",
        )


def _authority_secret(repo: Path, *, create: bool) -> bytes:
    return _authority_secret_with_reason(repo, create=create)[0]


def _receipt_validation_commands(card: Mapping[str, Any]) -> list[str]:
    """The card's validation commands exactly as the receipt identity binds them."""
    return [
        command.strip()
        for command in card.get("validation") or ()
        if isinstance(command, str) and command.strip()
    ]


def _receipt_card_identity(card: Mapping[str, Any]) -> str:
    payload = {
        "task_id": str(card.get("task_id") or ""),
        "request_id": str(
            card.get("request_id")
            or card.get("claimed_request_id")
            or card.get("accepted_request_id")
            or ""
        ),
        "validation": _receipt_validation_commands(card),
        "immutable_inputs": [
            str(item) for item in card.get("immutable_inputs") or ()
        ],
        "rework_predecessor": card.get("rework_predecessor"),
        "allowed_writes": [str(item) for item in card.get("allowed_writes") or ()],
        "required_outputs": [str(item) for item in card.get("required_outputs") or ()],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def _receipt_mac_payload(receipt: Mapping[str, object], card_identity: str) -> bytes:
    payload = {
        "schema_id": RECEIPT_SCHEMA_ID,
        "card_identity": card_identity,
        "receipt": {
            str(key): value
            for key, value in receipt.items()
            if key != _RECEIPT_MAC_KEY
        },
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _receipt_mac(secret: bytes, receipt: Mapping[str, object], card_identity: str) -> str:
    return hmac.new(secret, _receipt_mac_payload(receipt, card_identity), hashlib.sha256).hexdigest()


def _hash_file(path: Path, *, limit: int = _FINGERPRINT_LIMIT) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        remaining = limit
        while remaining:
            block = stream.read(min(65536, remaining))
            if not block:
                break
            digest.update(block)
            remaining -= len(block)
    return digest.hexdigest()


def bounded_file_fingerprint(path: Path) -> str:
    """Return the canonical bounded fingerprint used by authority receipts."""

    return _hash_file(path)


def _metadata_fingerprint(repo: Path) -> str:
    rows: list[tuple[str, str, int]] = []
    for relative in _REPOSITORY_METADATA:
        path = repo / relative
        if path.is_file() and not path.is_symlink():
            rows.append((relative, _hash_file(path), path.stat().st_size))
    encoded = json.dumps(rows, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def _normalized_path_entries(raw: str) -> list[str]:
    """PATH as the executable resolver reads it, minus lexical noise.

    NF-2026-01047: the launcher, the finalizer/supervisor and the MCP server
    each hash their own ``os.environ["PATH"]``; byte-different spellings of the
    same search order (a trailing separator, a repeated directory, a quoted or
    case-folded Windows entry) failed finalization with ``path_mismatch``
    although every lookup resolves identically. Order is kept, because it
    decides resolution; only a later duplicate of an earlier entry is dropped.
    An empty entry is the current directory on POSIX and ignored on Windows,
    matching each platform's resolver. An added, removed or reordered
    directory still changes the result, so a real PATH change stays refused.
    """
    windows = platform_io.is_windows()
    entries: list[str] = []
    seen: set[str] = set()
    for entry in raw.split(os.pathsep):
        text = entry.strip()
        if windows:
            text = text.strip('"').strip()
        if not text:
            if windows:
                continue
            text = "."
        # normpath collapses "..", which a symlink may resolve elsewhere.
        if ".." not in text.replace("\\", "/").split("/"):
            text = os.path.normpath(text)
        text = os.path.normcase(text)
        if text not in seen:
            seen.add(text)
            entries.append(text)
    return entries


def _path_fingerprint() -> str:
    encoded = json.dumps(
        _normalized_path_entries(os.environ.get("PATH", "")),
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _platform_fingerprint() -> str:
    payload = {
        "machine": platform.machine(),
        "platform": sys_platform(),
        "python": platform.python_implementation(),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def sys_platform() -> str:
    return platform.system().lower() or os.name


def _logical_name(value: object) -> str:
    text = str(value or "").strip()
    if not text or text.startswith(("/", "~")) or "\\" in text:
        return ""
    if ".." in Path(text).parts:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", text):
        return ""
    return text


def _version_tuple(value: str) -> tuple[int, ...] | None:
    match = _VERSION_RE.search(value)
    if match is None:
        return None
    return tuple(int(part) for part in match.group(0).split("."))


def _version_meets(actual: str, minimum: str) -> bool:
    if not minimum:
        return True
    found = _version_tuple(actual)
    needed = _version_tuple(minimum)
    if found is None or needed is None:
        return False
    width = max(len(found), len(needed))
    return found + (0,) * (width - len(found)) >= needed + (0,) * (width - len(needed))


def _registry_fingerprint(registry_path: Path) -> str:
    if not registry_path.exists():
        return ""
    if not registry_path.is_file() or registry_path.is_symlink():
        return "malformed"
    return _hash_file(registry_path)


def _candidate_command(candidate: Mapping[str, object], name: str) -> str:
    command = candidate.get("command")
    if isinstance(command, str) and command.strip():
        try:
            parts = shlex.split(command)
        except ValueError:
            return ""
        if not parts or not _logical_name(parts[0]):
            return ""
        if any(part in {";", "&&", "||", "|", "`"} for part in parts):
            return ""
        if any(part.startswith(("/", "~")) for part in parts[1:]):
            return ""
        return shlex.join(parts)
    executable = _logical_name(candidate.get("executable") or name)
    if not executable:
        return ""
    args = candidate.get("args")
    if args is None:
        return executable
    if not isinstance(args, list) or any(not isinstance(item, str) for item in args):
        return ""
    if any(item in {";", "&&", "||", "|", "`"} for item in args):
        return ""
    if any(item.startswith(("/", "~")) for item in args):
        return ""
    return shlex.join([executable, *args])


def _platform_selected(selector: object) -> bool:
    if selector is None:
        return True
    if isinstance(selector, str):
        values = [selector]
    elif isinstance(selector, list) and all(isinstance(item, str) for item in selector):
        values = selector
    else:
        return False
    normalized = {item.strip().lower() for item in values if item.strip()}
    return bool(normalized) and sys_platform() in normalized


def _load_project_registry(repo: Path) -> ProjectToolchainRegistry:
    registry_path = repo / _REGISTRY_RELATIVE
    fingerprint = _registry_fingerprint(registry_path)
    if not fingerprint:
        return ProjectToolchainRegistry("", (), ())
    if fingerprint == "malformed":
        return ProjectToolchainRegistry(
            fingerprint,
            (),
            (),
            (MissingRequirement("registry", "not_regular", _REGISTRY_RELATIVE),),
        )
    try:
        raw = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return ProjectToolchainRegistry(
            fingerprint,
            (),
            (),
            (MissingRequirement("registry", "malformed_json", _REGISTRY_RELATIVE),),
        )
    missing: list[MissingRequirement] = []
    if not isinstance(raw, dict) or raw.get("schema_id") != REGISTRY_SCHEMA_ID:
        return ProjectToolchainRegistry(
            fingerprint,
            (),
            (),
            (MissingRequirement("registry", "schema_id", _REGISTRY_RELATIVE),),
        )
    version = raw.get("version")
    tools = raw.get("tools")
    if version != 1 or not isinstance(tools, dict):
        return ProjectToolchainRegistry(
            fingerprint,
            (),
            (),
            (MissingRequirement("registry", "underspecified", _REGISTRY_RELATIVE),),
        )
    baseline = raw.get("baseline", [])
    if not isinstance(baseline, list) or any(not isinstance(item, str) for item in baseline):
        missing.append(MissingRequirement("registry", "baseline", _REGISTRY_RELATIVE))
        baseline = []
    requirements: list[ProjectToolRequirement] = []
    for raw_name in baseline:
        name = _logical_name(raw_name)
        spec = tools.get(raw_name)
        if not name or not isinstance(spec, dict):
            missing.append(MissingRequirement("registry", f"tool:{raw_name}", _REGISTRY_RELATIVE))
            continue
        candidates = spec.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            missing.append(MissingRequirement("registry", f"candidates:{name}", _REGISTRY_RELATIVE))
            continue
        selected: list[str] = []
        for candidate in candidates:
            if not isinstance(candidate, dict):
                missing.append(MissingRequirement("registry", f"candidate:{name}", _REGISTRY_RELATIVE))
                continue
            if not _platform_selected(candidate.get("platforms")):
                continue
            command = _candidate_command(candidate, name)
            if command:
                selected.append(command)
        if not selected:
            missing.append(MissingRequirement("registry", f"candidate_unavailable:{name}", _REGISTRY_RELATIVE))
            continue
        minimum = spec.get("minimum_version", "")
        if not isinstance(minimum, str):
            missing.append(MissingRequirement("registry", f"minimum_version:{name}", _REGISTRY_RELATIVE))
            continue
        requirements.append(ProjectToolRequirement(name, tuple(selected), minimum.strip()))
    sandbox = raw.get("sandbox_capabilities", [])
    if not isinstance(sandbox, list) or any(not isinstance(item, str) for item in sandbox):
        missing.append(MissingRequirement("registry", "sandbox_capabilities", _REGISTRY_RELATIVE))
        sandbox = []
    capabilities = tuple(sorted({item.strip() for item in sandbox if item.strip()}))
    for capability in capabilities:
        if capability not in _SUPPORTED_SANDBOX_CAPABILITIES:
            missing.append(MissingRequirement("sandbox_capability", capability, _REGISTRY_RELATIVE))
    return ProjectToolchainRegistry(
        fingerprint,
        tuple(sorted(requirements, key=lambda item: item.name)),
        capabilities,
        tuple(missing),
    )


def _declared_dash_m_module(normalized: Sequence[str]) -> str:
    """The module a ``-m`` command runs, or "" when it runs none.

    Read from the NORMALIZED argv the trusted boundary already produced, so this
    introduces no second parser. Only the first ``-m`` counts: it consumes the
    next token, and everything after it is the module's own argument vector.
    """
    for index, token in enumerate(normalized[1:], start=1):
        if token == "-m":
            candidate = normalized[index + 1] if index + 1 < len(normalized) else ""
            return candidate if candidate and not candidate.startswith("-") else ""
        if not token.startswith("-"):
            return ""
    return ""


def _read_executable_version(resolved: str) -> str:
    from . import worker_workspace

    return worker_workspace.trusted_validation_executable_version(resolved)


def _executable_fact(
    requested: str, resolved: str, *, version_fact: str | None = None
) -> ExecutableFact | None:
    path = Path(resolved)
    try:
        canonical = path.resolve(strict=True)
        status = canonical.stat()
    except OSError:
        return None
    if not stat.S_ISREG(status.st_mode) or not os.access(canonical, os.X_OK):
        return None
    fingerprint = _hash_file(canonical)
    if version_fact is None:
        version_fact = _read_executable_version(str(canonical))
    return ExecutableFact(
        requested=requested[:512],
        canonical_path=str(canonical),
        device=status.st_dev,
        inode=status.st_ino,
        size=status.st_size,
        mode=stat.S_IMODE(status.st_mode),
        mtime_ns=status.st_mtime_ns,
        fingerprint=fingerprint,
        version_fact=version_fact,
    )


def _git_index_identity(repo: Path) -> str:
    """Index mtime and size, so intent-to-add cannot reuse a tracked-path decision.

    NF-2026-01002: ``git add -N`` changes which paths ``git ls-files`` returns,
    but the authority cache previously ignored the index. A worktree's ``.git``
    file is followed to that worktree's own index. Missing git is an empty
    identity, not a refusal.
    """

    git_path = repo / ".git"
    try:
        if git_path.is_file():
            line = git_path.read_text(encoding="utf-8").splitlines()[0].strip()
            if not line.lower().startswith("gitdir:"):
                return ""
            git_dir = Path(line.split(":", 1)[1].strip())
            if not git_dir.is_absolute():
                git_dir = repo / git_dir
            index = git_dir / "index"
        else:
            index = git_path / "index"
        info = index.stat()
    except (OSError, IndexError, ValueError):
        return ""
    return f"{info.st_mtime_ns}:{info.st_size}"


# NF-2026-02603: launch pre-claim paid ``evaluate`` in full on every launch
# (0.13.46: ~4.5 s wall / ~4.4 s thread CPU, the dominant pre-claim phase). The
# CPU is the capability probe's sparse dependency closure (measured above at
# 13.5 of 15.0 s), which lives in ``worker_workspace_validation_authority``.
# Two accidental costs lived here: a repository without a project registry
# consulted no cache at all, and a snapshot loaded from disk had every
# executable re-hashed twice. ``evaluate`` now memoises an AVAILABLE verdict in
# ``launch_phase_timing.TOOLCHAIN_AUTHORITY_CACHE`` (bounded LRU, hits/misses
# counted per launch) keyed by the sha256 of every input the derivation reads:
# the existing cache identity (registry, lockfiles, git index, PATH, platform,
# validation contract), the whole card minus the bookkeeping fields below, the
# interpreter, the delegated callables, where every command head resolves now
# (with the mtime of each site-packages under its unresolved prefix, so an
# installed or uninstalled ``-m`` module misses), the stat state of every path
# the card declares, and every ``git status`` entry with its stat state (the
# probe follows imports through undeclared files, so an uncommitted edit or a
# new untracked file misses). A refusal is never memoised, and an input the
# digest cannot describe -- including a non-git directory or a failed status
# probe -- is never cached.
_MEMO_SCHEMA_ID = "aiworkhub.toolchain_authority_memo_inputs.v2"
_MEMO_MAX_DECLARED_PATHS = 256
_MEMO_STATUS_TIMEOUT_SECONDS = 60
_MEMO_MAX_STATUS_ENTRIES = 20_000
_MEMO_MAX_STATUS_BYTES = 8 * 1024 * 1024
# Environment that would point the status probe at another index or tree.
_MEMO_GIT_REDIRECT_ENV = frozenset(
    {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
)
# Launch bookkeeping that changes between two launches of an unchanged
# contract and that the derivation never reads. Any other key -- including one
# added later -- is part of the digest, so an unknown field misses, never hits.
_MEMO_VOLATILE_CARD_KEYS = frozenset(
    {
        "request_id",
        "claimed_request_id",
        "accepted_request_id",
        "launch_request_id",
        "reserved_request_id",
        "claimed_by",
        "claimed_at",
        "updated_at",
        "launch_phase_timings",
    }
)


def _memo_card_digest(card: Mapping[str, Any]) -> str | None:
    volatile = _MEMO_VOLATILE_CARD_KEYS | {RECEIPT_CARD_KEY, RECEIPT_REFRESH_FACT_KEY}
    projection = {str(key): value for key, value in card.items() if str(key) not in volatile}
    try:
        encoded = json.dumps(
            projection,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode()
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(encoded).hexdigest()


def _memo_declared_paths(card: Mapping[str, Any]) -> list[str] | None:
    """Every concrete path the card's contract names, or ``None`` if unbounded."""
    from .reject_review_amendments import READ_FIRST_ENTRY

    paths: list[str] = []
    for field in ("read_first", "immutable_inputs", "allowed_writes", "required_outputs"):
        values = card.get(field) or ()
        if not isinstance(values, (list, tuple)):
            return None
        for value in values:
            text = str(value).strip()
            if field == "read_first":
                match = READ_FIRST_ENTRY.match(text)
                text = match.group("path") if match else text
            paths.append(text)
    for command in _receipt_validation_commands(card):
        try:
            tokens = shlex.split(command)
        except ValueError:
            return None
        for token in tokens:
            head = token.split("::", 1)[0]
            if not head.startswith("-") and ("/" in head or "\\" in head):
                paths.append(head)
    unique = sorted({item for item in paths if item and not any(ch in item for ch in "*?[")})
    if len(unique) > _MEMO_MAX_DECLARED_PATHS:
        return None
    return unique


def _memo_path_state(repo: Path, relative: str) -> list[object]:
    try:
        candidate = Path(relative)
        info = (candidate if candidate.is_absolute() else repo / relative).stat()
    except (OSError, ValueError):
        return [relative, None]
    return [relative, stat.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns]


def _memo_worktree_state(repo: Path) -> list[list[object]] | None:
    """Every uncommitted or untracked path with its stat state, else ``None``.

    The capability probe follows imports through repository files the card
    never declares, so each ``git status`` entry is a memo input as
    ``[XY, path, size, mtime_ns]`` (``None`` size/mtime for a deleted path).
    ``--no-optional-locks`` keeps the probe from rewriting the index that
    ``_cache_identity`` stats. Not a work-tree root, a failed or timed-out
    probe, or output beyond the bound is unknown, never clean: ``None``.
    """
    if not (repo / ".git").exists():
        return None
    env = {key: value for key, value in os.environ.items() if key.upper() not in _MEMO_GIT_REDIRECT_ENV}
    env["GIT_CEILING_DIRECTORIES"] = str(repo.parent)
    try:
        completed = subprocess.run(
            [
                "git", "-C", str(repo), "--no-optional-locks", "status",
                "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all",
            ],
            capture_output=True,
            check=False,
            env=env,
            stdin=subprocess.DEVNULL,
            timeout=_MEMO_STATUS_TIMEOUT_SECONDS,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0 or len(completed.stdout) > _MEMO_MAX_STATUS_BYTES:
        return None
    rows: list[list[object]] = []
    for entry in completed.stdout.split(b"\0"):
        if not entry:
            continue
        if len(entry) < 4 or entry[2:3] != b" " or len(rows) >= _MEMO_MAX_STATUS_ENTRIES:
            return None
        code = entry[:2].decode("ascii", "replace")
        relative = entry[3:].decode("utf-8", "surrogateescape")
        try:
            info = (repo / relative).lstat()
        except FileNotFoundError:
            rows.append([code, relative, None, None])
            continue
        except (OSError, ValueError):
            return None
        rows.append([code, relative, info.st_size, info.st_mtime_ns])
    return rows


def _memo_site_packages_state(executable: str) -> list[list[object]] | None:
    """``[dir, mtime_ns]`` of each site-packages under the interpreter prefix.

    The prefix is the UNRESOLVED head's ``parent.parent`` (a venv or POSIX
    layout) and ``parent`` (a Windows system install): a POSIX venv python
    symlinks to the system interpreter, so resolving would read the wrong
    tree. Installing or uninstalling a ``-m`` module changes the directory's
    entry list and so its mtime. An existing but unreadable candidate is
    unknown: ``None``.
    """
    head = Path(executable)
    rows: list[list[object]] = []
    seen: set[str] = set()
    for prefix in (head.parent.parent, head.parent):
        try:
            candidates = [prefix / "Lib" / "site-packages", *sorted(prefix.glob("lib/python*/site-packages"))]
        except (OSError, ValueError):
            return None
        for directory in candidates:
            key = str(directory)
            if key in seen:
                continue
            seen.add(key)
            try:
                info = directory.stat()
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                return None
            rows.append([key, info.st_mtime_ns])
    return rows


def _interpreter_identity() -> list[object]:
    try:
        executable = str(Path(sys.executable).resolve(strict=True))
    except OSError:
        executable = sys.executable
    return [executable, sys.version, sys.hexversion, sys.prefix]


class ToolchainAuthority:
    """Build and cache immutable snapshots for one canonical repository."""

    def __init__(
        self,
        repo: Path,
        *,
        manifest_path: Path | None = None,
        capability_probe: Callable[[Path, Mapping[str, Any]], Sequence[str]] | None = None,
    ) -> None:
        self.repo = repo.resolve()
        self.manifest_path = manifest_path or (
            self.repo / ".aiworkhub" / "toolchain-authority" / "snapshot-v1.json"
        )
        self._capability_probe = capability_probe
        self._lock = threading.RLock()
        self._cache_key = ""
        self._cached: AuthoritySnapshot | None = None

    @staticmethod
    def _dynamic_requirements_digest(card: Mapping[str, Any]) -> str:
        def _ordered(field: str) -> tuple[str, ...]:
            return tuple(
                value.strip()
                for value in (card.get(field) or ())
                if isinstance(value, str) and value.strip()
            )

        def _unordered(field: str) -> tuple[str, ...]:
            return tuple(sorted(set(_ordered(field))))

        contract = {
            "validation": _ordered("validation"),
            "read_first": _unordered("read_first"),
            "immutable_inputs": _unordered("immutable_inputs"),
            "rework_predecessor": card.get("rework_predecessor"),
            "allowed_writes": _unordered("allowed_writes"),
            "required_outputs": _unordered("required_outputs"),
        }
        encoded = json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    def _cache_identity(
        self, registry: ProjectToolchainRegistry, card: Mapping[str, Any]
    ) -> tuple[str, str, str]:
        metadata = _metadata_fingerprint(self.repo)
        identity_payload = {
            "schema_id": SCHEMA_ID,
            "dynamic_requirements": self._dynamic_requirements_digest(card),
            "git_index": _git_index_identity(self.repo),
            "metadata": metadata,
            "path": _path_fingerprint(),
            "platform": _platform_fingerprint(),
            "registry": registry.fingerprint,
        }
        encoded = json.dumps(identity_payload, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest(), metadata, str(identity_payload["path"])

    @staticmethod
    def _snapshot_from_dict(raw: object) -> AuthoritySnapshot | None:
        if not isinstance(raw, dict) or raw.get("schema_id") != SCHEMA_ID:
            return None
        try:
            facts = tuple(
                ExecutableFact(
                    requested=str(item["requested"]),
                    canonical_path=str(item["canonical_path"]),
                    device=int(item["device"]),
                    inode=int(item["inode"]),
                    size=int(item["size"]),
                    mode=int(item["mode"]),
                    mtime_ns=int(item["mtime_ns"]),
                    fingerprint=str(item["fingerprint"]),
                    version_fact=str(item["version_fact"]),
                )
                for item in raw.get("executables", [])
                if isinstance(item, dict)
            )
            missing = tuple(
                MissingRequirement(
                    kind=str(item["kind"]),
                    value=str(item["value"]),
                    command=str(item.get("command") or ""),
                )
                for item in raw.get("missing", [])
                if isinstance(item, dict)
            )
            modules = tuple(str(item) for item in raw.get("modules", []))
            digest = str(raw["digest"])
        except (KeyError, TypeError, ValueError):
            return None
        return AuthoritySnapshot(
            schema_id=SCHEMA_ID,
            repository=str(raw.get("repository") or ""),
            path=str(raw.get("path") or ""),
            executables=facts,
            modules=modules,
            repository_fingerprint=str(raw.get("repository_fingerprint") or ""),
            missing=missing,
            digest=digest,
            registry_fingerprint=str(raw.get("registry_fingerprint") or ""),
            cache_identity=str(raw.get("cache_identity") or ""),
        )

    @staticmethod
    def _payload_for_digest(snapshot: AuthoritySnapshot) -> dict[str, object]:
        return {
            "schema_id": snapshot.schema_id,
            "repository": snapshot.repository,
            "path": snapshot.path,
            "executables": [fact.as_dict() for fact in snapshot.executables],
            "modules": list(snapshot.modules),
            "repository_fingerprint": snapshot.repository_fingerprint,
            "registry_fingerprint": snapshot.registry_fingerprint,
            "cache_identity": snapshot.cache_identity,
            "missing": [fact.as_dict() for fact in snapshot.missing],
        }

    @classmethod
    def _payload_digest(cls, snapshot: AuthoritySnapshot) -> str:
        encoded = json.dumps(
            cls._payload_for_digest(snapshot),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
        return hashlib.sha256(encoded).hexdigest()

    def _load_snapshot(self, cache_identity: str) -> AuthoritySnapshot | None:
        try:
            snapshot = self._snapshot_from_dict(
                json.loads(self.manifest_path.read_text(encoding="utf-8"))
            )
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        if snapshot is None or snapshot.cache_identity != cache_identity:
            return None
        if snapshot.digest != self._payload_digest(snapshot):
            return None
        if not self._executable_identities_match(snapshot):
            return None
        return snapshot

    @staticmethod
    def _executable_identities_match(snapshot: AuthoritySnapshot) -> bool:
        for fact in snapshot.executables:
            current = _executable_fact(
                fact.requested, fact.canonical_path, version_fact=fact.version_fact
            )
            if current is None:
                return False
            if (
                current.device,
                current.inode,
                current.size,
                current.mode,
                current.mtime_ns,
                current.fingerprint,
            ) != (
                fact.device,
                fact.inode,
                fact.size,
                fact.mode,
                fact.mtime_ns,
                fact.fingerprint,
            ):
                return False
        return True

    def _commands(
        self, card: Mapping[str, Any], registry: ProjectToolchainRegistry
    ) -> tuple[tuple[str, tuple[str, ...], str, str], ...]:
        commands: list[tuple[str, tuple[str, ...], str, str]] = [
            (requirement.name, requirement.commands, requirement.minimum_version, "registry")
            for requirement in registry.requirements
        ]
        for command in card.get("validation") or ():
            if isinstance(command, str) and command.strip():
                commands.append(("", (command.strip(),), "", "card"))
        return tuple(commands)

    def _derive(
        self, card: Mapping[str, Any], registry: ProjectToolchainRegistry
    ) -> tuple[list[ExecutableFact], set[str], set[MissingRequirement]]:
        # Lazy import avoids making the bare-script worker wrapper package-bound.
        from . import validation_runner
        from . import worker_workspace

        facts: dict[str, ExecutableFact] = {}
        modules: set[str] = set()
        missing: set[MissingRequirement] = set()
        externally_supplied_by_command: dict[str, frozenset[str]] = {}
        for name, commands, minimum_version, source in self._commands(card, registry):
            fact: ExecutableFact | None = None
            normalized: list[str] = []
            argv: list[str] = []
            command = commands[0]
            version_mismatch = False
            for candidate in commands:
                command = candidate
                try:
                    argv, _parts, _tmpdir, _cwd = worker_workspace._parse_validation_command_detailed(candidate)
                    normalized, _roots = worker_workspace._normalize_trusted_validation_executable_argv_with_roots(argv, self.repo)
                except (ValueError, worker_workspace.WorkspaceError):
                    continue
                # NF-2026-00010: ``python -m ruff`` is a RUFF requirement. Taking
                # the fact from ``argv[0]`` recorded the interpreter's version and
                # compared "Python 3.12.4" against Ruff's ``>=0.12``, which both
                # hid a genuinely outdated Ruff and refused a current one. Probe
                # the module itself, and only when the declared module IS the
                # requirement being resolved, so ``python -m pytest`` keeps
                # answering for the tool the registry actually named.
                version_fact: str | None = None
                if normalized and _declared_dash_m_module(normalized) == name:
                    version_fact = worker_workspace.trusted_validation_module_version(
                        normalized[0], name
                    )
                fact = (
                    _executable_fact(argv[0], normalized[0], version_fact=version_fact)
                    if normalized
                    else None
                )
                if fact is None:
                    continue
                if minimum_version and not _version_meets(fact.version_fact, minimum_version):
                    version_mismatch = True
                    fact = None
                    continue
                declared_head = argv[0] if argv else ""
                if (
                    declared_head
                    and not Path(declared_head).is_absolute()
                    and ("/" in declared_head or "\\" in declared_head)
                    and normalized
                    and Path(normalized[0]).is_absolute()
                ):
                    supplied = Path(os.path.normpath(declared_head)).as_posix()
                    externally_supplied_by_command[command] = frozenset({supplied})
                break
            if fact is None:
                if source == "registry":
                    if version_mismatch:
                        missing.add(
                            MissingRequirement(
                                "version",
                                f"{name}>={minimum_version}",
                                command,
                            )
                        )
                    else:
                        missing.add(MissingRequirement("executable", name, command))
                continue
            facts[fact.canonical_path] = fact
            for module in validation_runner.dash_m_validator_modules(normalized):
                modules.add(module)
        missing.update(registry.missing)
        probe = self._capability_probe or worker_workspace.preflight_validation_capabilities
        for value in probe(self.repo, card):
            kind, separator, detail = str(value).partition(":")
            missing.add(
                MissingRequirement(
                    kind if separator else "capability",
                    (detail if separator else kind)[:1024],
                )
            )
        # NF-2026-00625: the probe above resolves against the coordinator's own
        # repository, where an untracked path like a repo-local virtualenv is
        # present. The worker gets a git worktree, where it is not. Refuse here,
        # before a token is spent, instead of at finalization.
        tracked = repository_tracked_paths(self.repo)
        if tracked:
            commands = tuple(
                value
                for value in (card.get("validation") or [])
                if isinstance(value, str) and value.strip()
            )
            created: set[str] = set()
            for command in commands:
                created.update(declared_compiler_outputs(command))
                for token, reason in worker_workspace_unresolvable_paths(
                    self.repo,
                    command,
                    tracked=tracked,
                    generated_paths=frozenset(created),
                    externally_supplied_paths=externally_supplied_by_command.get(
                        command, frozenset()
                    ),
                ):
                    missing.add(
                        MissingRequirement(
                            "worker_workspace",
                            f"{reason}:{token}"[:1024],
                            command[:1024],
                        )
                    )
        return sorted(facts.values(), key=lambda fact: fact.canonical_path), modules, missing

    def _memo_code_identity(self) -> list[str]:
        """Identity of every callable the derivation delegates to (NF-2026-02603).

        A substituted probe, resolver or derivation is a different input, so it
        misses rather than reusing a verdict another implementation produced.
        """
        from . import worker_workspace
        from .launch_phase_timing import _code_identity

        probe = self._capability_probe or worker_workspace.preflight_validation_capabilities
        return [
            _code_identity(fn)
            for fn in (
                probe,
                type(self)._derive,
                type(self)._commands,
                repository_tracked_paths,
                worker_workspace_unresolvable_paths,
                _executable_fact,
                worker_workspace._parse_validation_command_detailed,
                worker_workspace._normalize_trusted_validation_executable_argv_with_roots,
                worker_workspace.trusted_validation_module_version,
                worker_workspace.trusted_validation_executable_version,
            )
        ]

    def _memo_resolution_vector(
        self, card: Mapping[str, Any], registry: ProjectToolchainRegistry
    ) -> list[list[object]]:
        """Where every candidate command head resolves now, in derivation order.

        This is the cheap half of ``_derive`` (parse + normalize + stat, no
        version probe, no closure): a symlink swap, a new executable earlier on
        a search path, or an in-place upgrade of any candidate changes a row.
        """
        from . import worker_workspace

        rows: list[list[object]] = []
        for _name, commands, _minimum, _source in self._commands(card, registry):
            for candidate in commands:
                try:
                    argv, _parts, _tmpdir, _cwd = worker_workspace._parse_validation_command_detailed(candidate)
                    normalized, _roots = worker_workspace._normalize_trusted_validation_executable_argv_with_roots(argv, self.repo)
                except (ValueError, worker_workspace.WorkspaceError) as exc:
                    rows.append([candidate, "unresolved", type(exc).__name__, str(exc)[:512]])
                    continue
                if not normalized:
                    rows.append([candidate, "empty", list(argv)])
                    continue
                try:
                    canonical = Path(normalized[0]).resolve(strict=True)
                    info = canonical.stat()
                except OSError:
                    rows.append([candidate, "absent", list(argv), list(normalized)])
                    continue
                rows.append([
                    candidate, "resolved", list(argv), list(normalized), str(canonical),
                    info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                    stat.S_IMODE(info.st_mode), os.access(canonical, os.X_OK),
                    _memo_site_packages_state(normalized[0]),
                ])
        return rows

    def _memo_key(
        self,
        registry: ProjectToolchainRegistry,
        card: Mapping[str, Any],
        cache_identity: str,
    ) -> str | None:
        """sha256 of every input ``_derive`` reads, or ``None`` when undescribable."""
        card_digest = _memo_card_digest(card)
        declared = _memo_declared_paths(card)
        if card_digest is None or declared is None:
            return None
        # The probe's closure follows imports through undeclared repo files:
        # an uncommitted edit or new untracked file anywhere is an input.
        worktree = _memo_worktree_state(self.repo)
        if worktree is None:
            return None
        executables = self._memo_resolution_vector(card, registry)
        # An unreadable site-packages is an unknown input, never a clean one.
        if any(row[1] == "resolved" and row[-1] is None for row in executables):
            return None
        payload = {
            "schema_id": _MEMO_SCHEMA_ID,
            "repository": str(self.repo),
            "cache_identity": cache_identity,
            "card": card_digest,
            "interpreter": _interpreter_identity(),
            "code": self._memo_code_identity(),
            "executables": executables,
            "declared_paths": [_memo_path_state(self.repo, item) for item in declared],
            "worktree": worktree,
        }
        try:
            encoded = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
            ).encode()
        except (TypeError, ValueError):
            return None
        return hashlib.sha256(encoded).hexdigest()

    def _memo_recall(self, memo: Any, memo_key: str | None) -> AuthoritySnapshot | None:
        """The verified memoised snapshot for ``memo_key``, else ``None``."""
        from .launch_phase_timing import note_toolchain_authority_cache

        if memo_key is None:
            note_toolchain_authority_cache("uncacheable")
            return None
        raw = memo.get(memo_key)
        remembered = self._snapshot_from_dict(raw.get("snapshot")) if raw else None
        if (
            remembered is None
            or not remembered.available
            or remembered.digest != self._payload_digest(remembered)
            or not self._executable_identities_match(remembered)
        ):
            note_toolchain_authority_cache("misses")
            return None
        note_toolchain_authority_cache("hits")
        if self._cached is not None and self._cached.digest == remembered.digest:
            return self._cached
        return remembered

    def evaluate(self, card: Mapping[str, Any]) -> AuthoritySnapshot:
        from .launch_phase_timing import TOOLCHAIN_AUTHORITY_CACHE as memo

        with self._lock:
            registry = _load_project_registry(self.repo)
            cache_identity, metadata, path_fingerprint = self._cache_identity(registry, card)
            if registry.fingerprint:
                if cache_identity == self._cache_key and self._cached is not None:
                    if self._executable_identities_match(self._cached):
                        return self._cached
                # NF-2026-02603: ``_load_snapshot`` already re-hashed every
                # executable; checking the same snapshot again hashed each twice.
                loaded = self._load_snapshot(cache_identity)
                if loaded is not None:
                    self._cache_key, self._cached = cache_identity, loaded
                    return loaded
            # NF-2026-02603: every project, registry or not, reuses a verdict
            # whose full input digest is unchanged. A miss, an undescribable
            # input or a negative verdict runs the full derivation below.
            memo_key = self._memo_key(registry, card, cache_identity) if memo.enabled else None
            if memo.enabled:
                remembered = self._memo_recall(memo, memo_key)
                if remembered is not None:
                    self._cache_key = cache_identity if registry.fingerprint else remembered.digest
                    self._cached = remembered
                    return remembered
            facts, modules, missing = self._derive(card, registry)
            payload: dict[str, object] = {
                "schema_id": SCHEMA_ID,
                "repository": str(self.repo),
                "path": path_fingerprint,
                "executables": [fact.as_dict() for fact in facts],
                "modules": sorted(modules),
                "repository_fingerprint": metadata,
                "registry_fingerprint": registry.fingerprint,
                "cache_identity": cache_identity,
                "missing": [fact.as_dict() for fact in sorted(missing, key=lambda item: (item.kind, item.value, item.command))],
            }
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
            digest = hashlib.sha256(encoded).hexdigest()
            if digest == self._cache_key and self._cached is not None:
                snapshot = self._cached
            else:
                snapshot = AuthoritySnapshot(
                    schema_id=SCHEMA_ID,
                    repository=str(self.repo),
                    path=str(payload["path"]),
                    executables=tuple(facts),
                    modules=tuple(sorted(modules)),
                    repository_fingerprint=metadata,
                    missing=tuple(sorted(missing, key=lambda item: (item.kind, item.value, item.command))),
                    digest=digest,
                    registry_fingerprint=registry.fingerprint,
                    cache_identity=cache_identity,
                )
                self._cache_key = cache_identity if registry.fingerprint else digest
                self._cached = snapshot
            # Fail closed: a refusal is re-derived on every launch, never reused.
            if memo_key is not None and snapshot.available:
                memo.put(memo_key, {"snapshot": snapshot.as_dict()})
            return snapshot

    def repair(self, snapshot: AuthoritySnapshot) -> bool:
        """Atomically persist only AIWorkHub-owned authority metadata.

        This is the concrete bounded repair operation.  It is idempotent and
        refuses paths outside the repository's ``.aiworkhub`` directory.  It
        cannot invoke a package manager, alter dependency locks, or grant a
        permission; unresolved external requirements remain unresolved.
        """
        owned = (self.repo / ".aiworkhub").resolve()
        target = self.manifest_path.resolve()
        try:
            target.relative_to(owned)
        except ValueError:
            return False
        data = json.dumps(snapshot.as_dict(), sort_keys=True, separators=(",", ":")) + "\n"
        try:
            if target.is_file() and target.read_text(encoding="utf-8") == data:
                return False
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".snapshot-", dir=target.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                platform_io.atomic_replace(temporary, target)
            finally:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
        except OSError:
            return False
        return True


def build_authority_snapshot(repo: Path, card: Mapping[str, Any]) -> AuthoritySnapshot:
    return ToolchainAuthority(repo).evaluate(card)


def authority_receipt(
    snapshot: AuthoritySnapshot, card: Mapping[str, Any] | None = None
) -> dict[str, object]:
    card_mapping = card or {}
    receipt: dict[str, object] = {
        "schema_id": RECEIPT_SCHEMA_ID,
        "snapshot_digest": snapshot.digest,
        "repository": snapshot.repository,
        "cache_identity": snapshot.cache_identity,
        "path": snapshot.path,
        "registry_fingerprint": snapshot.registry_fingerprint,
        "repository_fingerprint": snapshot.repository_fingerprint,
        "request_id": str(
            card_mapping.get("request_id")
            or card_mapping.get("claimed_request_id")
            or card_mapping.get("accepted_request_id")
            or ""
        ),
        "card_identity": _receipt_card_identity(card_mapping),
        "modules": list(snapshot.modules),
        "missing": [fact.as_dict() for fact in snapshot.missing],
        "executables": [fact.as_dict() for fact in snapshot.executables],
    }
    secret, why = _authority_secret_with_reason(Path(snapshot.repository), create=True)
    if not secret:
        raise ValueError(f"validation_toolchain_authority_secret_unavailable:{why}")
    receipt[_RECEIPT_MAC_KEY] = _receipt_mac(
        secret, receipt, str(receipt["card_identity"])
    )
    return receipt


def verify_authority_receipt(
    receipt: Mapping[str, Any] | None, repo: Path, card: Mapping[str, Any]
) -> dict[str, object] | None:
    """Verify a launch receipt against current repository/cache identity."""
    if receipt is None:
        return None
    _verified_receipt_snapshot(receipt, repo, card)
    return dict(receipt)


def rebind_authority_receipt(
    receipt: Mapping[str, Any],
    repo: Path,
    verified_card: Mapping[str, Any],
    card: Mapping[str, Any],
) -> dict[str, object]:
    """Re-mint ``receipt``, verified for ``verified_card``, for ``card``.

    NF-2026-01346: a validation-only replay verifies its preflight receipt
    against the claim card, but its finalizer verifies against the request
    metadata, whose ``immutable_inputs`` ``_with_dependency_inputs`` widened.
    Every check (scalars, MAC, digest, executable identity) must pass for
    ``verified_card`` first; only the card-bound ``cache_identity`` and the
    digest, ``card_identity`` and MAC over it are then recomputed for ``card``,
    so the finalizer still runs the full verification. Not re-evaluated:
    that would re-probe dependency paths not yet produced, which
    ``_with_dependency_inputs`` documents as harmless.
    """
    snapshot = _verified_receipt_snapshot(receipt, repo, verified_card)
    authority = ToolchainAuthority(repo)
    cache_identity, _metadata, _path = authority._cache_identity(
        _load_project_registry(authority.repo), card
    )
    rebound = replace(snapshot, cache_identity=cache_identity)
    return authority_receipt(
        replace(rebound, digest=authority._payload_digest(rebound)), card
    )


# NF-2026-01349: the failures a receipt can acquire honestly after launch --
# the request identity it binds was widened (a pre-0.12.26 replay), or the host
# PATH, registry, metadata or an executable moved under a restarted server.
RECEIPT_DRIFT_CODES = frozenset({
    "validation_toolchain_authority_receipt_card_identity_mismatch",
    "validation_toolchain_authority_receipt_path_mismatch",
    "validation_toolchain_authority_receipt_cache_identity_mismatch",
    "validation_toolchain_authority_receipt_registry_fingerprint_mismatch",
    "validation_toolchain_authority_receipt_repository_fingerprint_mismatch",
    "validation_toolchain_authority_executable_identity_drift",
})


def _receipt_tamper_code(receipt: Mapping[str, Any], repo: Path, card: Mapping[str, Any]) -> str:
    """The first identity/integrity failure, judged on the receipt's OWN fields.

    ``_verified_receipt_snapshot`` checks the drift scalars before the MAC, so a
    forged receipt that also drifted reports drift first. The MAC here is
    recomputed over the stored ``card_identity``, which only the minting key
    can have produced, so a forgery is refused whatever else drifted.
    """
    if receipt.get("schema_id") != RECEIPT_SCHEMA_ID:
        return "validation_toolchain_authority_receipt_schema"
    if str(receipt.get("repository") or "") != str(repo.resolve()):
        return "validation_toolchain_authority_receipt_repository_mismatch"
    request_id = str(
        card.get("request_id") or card.get("claimed_request_id") or card.get("accepted_request_id") or ""
    )
    if str(receipt.get("request_id") or "") != request_id:
        return "validation_toolchain_authority_receipt_request_id_mismatch"
    secret, why = _authority_secret_with_reason(repo.resolve(), create=False)
    if not secret:
        return f"validation_toolchain_authority_secret_unavailable:{why}"
    expected = _receipt_mac(secret, receipt, str(receipt.get("card_identity") or ""))
    if not hmac.compare_digest(str(receipt.get(_RECEIPT_MAC_KEY) or ""), expected):
        return "validation_toolchain_authority_receipt_mac_mismatch"
    return ""


def refresh_drifted_receipt(
    receipt: object,
    repo: Path,
    card: Mapping[str, Any],
    authority: ToolchainAuthority,
    *,
    require_drift: bool = False,
) -> tuple[dict[str, object] | None, str]:
    """Re-mint a launch receipt that fails ONLY with a drift code.

    NF-2026-01349: only ``retry_finalization`` -- an explicit, audited manager
    action -- may call this. The first finalization keeps the receipt as the
    TOCTOU binding between launch preflight and validation, with one narrow
    exception (NF-2026-02546): ``reverify_cache_identity_drift`` lets the
    first finalization re-mint a receipt whose ONLY failure is
    ``cache_identity``. That hash folds in the canonical repository's
    ``.git/index`` mtime/size, which any parallel accept/commit moves between
    launch and finalization, while every executable, PATH, registry,
    metadata, card-identity and MAC fact is still verified before the
    re-mint. Every other drift still needs this function. A missing or
    cleanly verifying receipt returns ``(None, "")``; a drifted one is replaced
    by the host preflight ``_preflight_card`` runs, returning the fresh receipt
    and the drift code. Raises ``ValueError`` before anything is written:
    ``finalization_retry_toolchain_receipt_invalid:<code>`` for a tamper or
    corruption failure, ``finalization_retry_toolchain_unavailable:<missing>``
    when the fresh preflight is not available. NF-2026-02615:
    ``require_drift`` (the automatic re-entry) also refuses a missing or
    verifying receipt with ``toolchain_receipt_auto_refresh_refused:receipt_not_drifted``.
    """
    code = ""
    if isinstance(receipt, Mapping):
        try:
            _verified_receipt_snapshot(receipt, repo, card)
        except ValueError as exc:
            code = str(exc) or "receipt_verification_failed"
    if not code or not isinstance(receipt, Mapping):
        if require_drift:
            raise ValueError(f"{AUTO_REFRESH_REFUSED_PREFIX}:receipt_not_drifted")
        return None, ""
    tamper = _receipt_tamper_code(receipt, repo, card)
    if tamper or code not in RECEIPT_DRIFT_CODES:
        raise ValueError(f"finalization_retry_toolchain_receipt_invalid:{tamper or code}")
    snapshot = authority.evaluate(card)
    authority.repair(snapshot)
    if not snapshot.available:
        detail = json.dumps(
            [f"{fact.kind}:{fact.value}" for fact in snapshot.missing],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        raise ValueError(f"finalization_retry_toolchain_unavailable:{detail}")
    return authority_receipt(snapshot, card), code


# NF-2026-02546: the one drift the FIRST finalization may re-mint itself.
# NF-2026-02970: the validation-only replay launch re-mints it the same way.
RECEIPT_CACHE_IDENTITY_DRIFT_CODE = "validation_toolchain_authority_receipt_cache_identity_mismatch"
# The single key under which a ``reverify_cache_identity_drift`` re-mint fact
# is recorded (finalization evidence and replay launch metadata alike).
RECEIPT_REFRESH_FACT_KEY = "toolchain_authority_receipt_refresh"
# Drift codes that still refuse at first finalization but are recoverable by
# ``retry_finalization`` (``refresh_drifted_receipt``); raised with this prefix
# so the terminal classification reads them as a receipt refresh, not as a
# candidate failure. ``executable_identity_drift`` keeps its bare literal: a
# changed interpreter is a toolchain fact, never a bookkeeping refresh.
RECEIPT_REFRESH_REQUIRED_PREFIX = "receipt_refresh_required"
RECEIPT_REFRESH_REQUIRED_CODES = RECEIPT_DRIFT_CODES - {
    RECEIPT_CACHE_IDENTITY_DRIFT_CODE,
    "validation_toolchain_authority_executable_identity_drift",
}


def reverify_cache_identity_drift(
    receipt: Mapping[str, Any] | None, repo: Path, card: Mapping[str, Any]
) -> tuple[dict[str, object] | None, dict[str, str]]:
    """Verify ``receipt``; re-mint it when ONLY ``cache_identity`` drifted.

    NF-2026-02546: ``cache_identity`` hashes the canonical ``.git/index``
    mtime/size, which parallel accepts move between launch preflight and
    finalization although nothing the receipt attests changed. The scalars are
    checked in order (repository, path, registry, metadata, request_id,
    card_identity, cache_identity), so a receipt failing ONLY there already
    matched every earlier fact. It is then held to the tamper check on its own
    fields, and to the full MAC/digest/executable verification with its stored
    ``cache_identity`` accepted, before being re-minted like
    ``rebind_authority_receipt``. Returns ``(receipt, {})`` when it verifies,
    ``(fresh, fact)`` after a re-mint. Fail closed: a tamper code or an
    executable drift is raised unchanged; another refreshable drift is raised
    as ``receipt_refresh_required:<code>``; anything else unchanged.
    """
    if receipt is None:
        return None, {}
    try:
        _verified_receipt_snapshot(receipt, repo, card)
        return dict(receipt), {}
    except ValueError as exc:
        code = str(exc)
    if code != RECEIPT_CACHE_IDENTITY_DRIFT_CODE:
        if code in RECEIPT_REFRESH_REQUIRED_CODES and not _receipt_tamper_code(
            receipt, repo, card
        ):
            raise ValueError(f"{RECEIPT_REFRESH_REQUIRED_PREFIX}:{code}")
        raise ValueError(code)
    tamper = _receipt_tamper_code(receipt, repo, card)
    if tamper:
        raise ValueError(tamper)
    snapshot = _verified_receipt_snapshot(
        receipt, repo, card, _accept_stored_cache_identity=True
    )
    authority = ToolchainAuthority(repo)
    cache_identity, _metadata, _path = authority._cache_identity(
        _load_project_registry(authority.repo), card
    )
    rebound = replace(snapshot, cache_identity=cache_identity)
    fresh = authority_receipt(
        replace(rebound, digest=authority._payload_digest(rebound)), card
    )
    return fresh, {
        "refreshed_code": code,
        "previous_cache_identity": str(receipt.get("cache_identity") or ""),
        "cache_identity": cache_identity,
    }


# NF-2026-01047: the drift a validation-only replay launch re-binds when the
# committed claim card no longer hashes to the card its receipt was minted for.
RECEIPT_CARD_IDENTITY_DRIFT_CODE = "validation_toolchain_authority_receipt_card_identity_mismatch"


def reverify_replay_launch_receipt(
    receipt: Mapping[str, Any] | None,
    repo: Path,
    card: Mapping[str, Any],
    minted_card: Mapping[str, Any] | None = None,
) -> tuple[dict[str, object] | None, dict[str, str]]:
    """Verify a replay launch receipt against the committed claim ``card``.

    NF-2026-01047: the launch preflight mints the receipt over the card it
    read, then ``claim_start_exact`` commits the card the replay actually runs.
    After ``recover_blocked_rework(validation_only_replay=true)`` the two can
    hash differently, so the first replay launch was refused with
    ``receipt_card_identity_mismatch`` (provider_launched=false) and only a
    second recover+launch, whose preflight read the already-committed card,
    succeeded. ``reverify_cache_identity_drift`` decides first; when it fails
    ONLY with a tamper-free card-identity drift, the receipt is held to the
    full verification against ``minted_card`` (the card it was minted for,
    cache-identity drift tolerated as there) and then re-minted for ``card``
    exactly like ``rebind_authority_receipt``. Fail closed: no ``minted_card``,
    a different task, or different validation commands (whose executables the
    receipt never attested) re-raise the original code; any tamper, executable
    or other drift raises unchanged.
    """
    try:
        return reverify_cache_identity_drift(receipt, repo, card)
    except ValueError as exc:
        code = str(exc)
    wrapped = f"{RECEIPT_REFRESH_REQUIRED_PREFIX}:{RECEIPT_CARD_IDENTITY_DRIFT_CODE}"
    if (
        receipt is None
        or minted_card is None
        or code != wrapped
        or str(minted_card.get("task_id") or "") != str(card.get("task_id") or "")
        or _receipt_validation_commands(minted_card) != _receipt_validation_commands(card)
    ):
        raise ValueError(code)
    verified, cache_fact = reverify_cache_identity_drift(receipt, repo, minted_card)
    if verified is None:
        raise ValueError(code)
    rebound = rebind_authority_receipt(verified, repo, minted_card, card)
    return rebound, {
        **cache_fact,
        "refreshed_code": RECEIPT_CARD_IDENTITY_DRIFT_CODE,
        "previous_card_identity": str(receipt.get("card_identity") or ""),
        "card_identity": str(rebound.get("card_identity") or ""),
    }


# NF-2026-02615: an honest drift at finalization re-enters it through
# ``retry_finalization`` once per request, attributed to this system actor.
AUTO_RECEIPT_REFRESH_ACTOR = "aiworkhub_toolchain_receipt_auto_refresh"
AUTO_REFRESH_LIMIT = 1
AUTO_REFRESH_REFUSED_PREFIX = "toolchain_receipt_auto_refresh_refused"
AUTO_REFRESH_RESULT_KEY = "toolchain_authority_receipt_auto_refresh_result"
AUTO_REFRESH_ERROR_KEY = "toolchain_authority_receipt_auto_refresh_error"
RECEIPT_REFRESH_EVENT_KEY = "toolchain_authority_receipt_refresh_audit"
# The bare code, or the classifier's ``finalize_failed:<code>:exit_code=<n>``,
# optionally wrapped as ``receipt_refresh_required:<code>``; nothing chained.
_TERMINAL_DIAGNOSTIC_RE = re.compile(
    r"(?:finalize_failed:)?(?:" + re.escape(RECEIPT_REFRESH_REQUIRED_PREFIX) + r":)?"
    r"(?P<code>[a-z0-9_]+)(?::exit_code=-?\d+)?"
)


def finalization_receipt_drift_code(event: object) -> str:
    """The drift code a ``finalize_failed`` event failed with ONLY, else ``""``.

    A ``receipt_refresh_required:`` wrapper is stripped before the membership
    check; the classifier's diagnostic, which keeps only that prefix, returns
    the prefix itself (``reverify_cache_identity_drift`` mints it only for a
    tamper-free drift). Tamper, corruption and chained errors never match.
    """
    if not isinstance(event, Mapping) or event.get("state") != "finalize_failed":
        return ""
    match = _TERMINAL_DIAGNOSTIC_RE.fullmatch(str(event.get("error") or ""))
    code = match.group("code") if match else ""
    if code in RECEIPT_DRIFT_CODES or code == RECEIPT_REFRESH_REQUIRED_PREFIX:
        return code
    return ""


def receipt_digest(receipt: object) -> str:
    """Canonical sha256 of a receipt mapping; ``""`` when there is none."""
    if not isinstance(receipt, Mapping):
        return ""
    canonical = json.dumps(
        receipt, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def adopt_refreshed_receipt(
    metadata: dict[str, Any],
    drift_code: str,
    refreshed_receipt: Mapping[str, Any] | None,
    automatic: bool,
    at: str,
) -> dict[str, Any]:
    """Swap in a re-minted receipt; return the audit fields for the event."""
    if refreshed_receipt is None:
        return {}
    previous = receipt_digest(metadata.get(RECEIPT_CARD_KEY))
    metadata[RECEIPT_CARD_KEY] = refreshed_receipt
    if not drift_code:
        return {}
    return {
        RECEIPT_REFRESH_EVENT_KEY: {
            "drift_code": drift_code,
            "previous_receipt_sha256": previous,
            "refreshed_receipt_sha256": receipt_digest(refreshed_receipt),
            "automatic": bool(automatic),
            "at": at,
        }
    }


def automatic_receipt_refreshes(events: Iterable[Mapping[str, Any]]) -> int:
    """How many automatic receipt refreshes the request's events record."""
    return sum(
        1
        for event in events
        if isinstance(record := event.get(RECEIPT_REFRESH_EVENT_KEY), Mapping)
        and record.get("automatic") is True
    )


def auto_refresh_refusal(latest: Mapping[str, Any], events: Iterable[Mapping[str, Any]]) -> str:
    """Why the automatic re-entry may not run for ``latest``; ``""`` when it may."""
    if not finalization_receipt_drift_code(latest):
        return f"{AUTO_REFRESH_REFUSED_PREFIX}:not_receipt_drift"
    if automatic_receipt_refreshes(events) >= AUTO_REFRESH_LIMIT:
        return f"{AUTO_REFRESH_REFUSED_PREFIX}:limit_reached"
    return ""


def auto_refresh_drifted_receipt(manager: Any, event: Any) -> Any:
    """Re-enter a drift-only ``finalize_failed`` once via ``retry_finalization``.

    The first finalization already verified the launch receipt (the TOCTOU
    binding); only its drift outcome is retried, and ``retry_finalization``
    re-judges the refusal under the request lock and re-mints through
    ``refresh_drifted_receipt``, which still refuses any tamper code. Any other
    event, or one past ``AUTO_REFRESH_LIMIT``, is returned unchanged; else the
    retry's answer is attached under ``AUTO_REFRESH_RESULT_KEY``. A raising
    attempt is reported under AUTO_REFRESH_ERROR_KEY, never re-raised.
    """
    if not finalization_receipt_drift_code(event):
        return event
    request_id = str(event.get("request_id") or "")
    try:
        if auto_refresh_refusal(event, manager._request_events(request_id)):
            return event
        result = manager.retry_finalization(
            request_id, str(event.get("task_id") or ""), auto_receipt_refresh=True
        )
    except Exception as exc:  # noqa: BLE001 - the finalization already ended
        return {**event, AUTO_REFRESH_ERROR_KEY: f"{type(exc).__name__}:{exc}"[:500]}
    return {**event, AUTO_REFRESH_RESULT_KEY: result}


def finalize_validation_replay(manager: Any, request_id: str, supervisor_returncode: int) -> Any:
    """The validation-only replay finalizer thread, with the one automatic refresh."""
    event = manager._finalize_isolated_request(request_id, supervisor_returncode)
    return auto_refresh_drifted_receipt(manager, event)


def _verified_receipt_snapshot(
    receipt: Mapping[str, Any],
    repo: Path,
    card: Mapping[str, Any],
    *,
    _accept_stored_cache_identity: bool = False,
) -> AuthoritySnapshot:
    """Full receipt verification; raises ``ValueError(<code>)`` on any failure.

    ``_accept_stored_cache_identity`` (NF-2026-02546, used only by
    ``reverify_cache_identity_drift``) skips ONLY the ``cache_identity``
    scalar compare and rebuilds the snapshot with the receipt's own stored
    value; every other scalar, the MAC, the digest and the executable
    identities are still verified.
    """
    if receipt.get("schema_id") != RECEIPT_SCHEMA_ID:
        raise ValueError("validation_toolchain_authority_receipt_schema")
    authority = ToolchainAuthority(repo)
    registry = _load_project_registry(authority.repo)
    cache_identity, metadata, path_fingerprint = authority._cache_identity(registry, card)
    if _accept_stored_cache_identity:
        cache_identity = str(receipt.get("cache_identity") or "")
    expected_scalars = {
        "repository": str(authority.repo),
        "path": path_fingerprint,
        "registry_fingerprint": registry.fingerprint,
        "repository_fingerprint": metadata,
        "request_id": str(
            card.get("request_id")
            or card.get("claimed_request_id")
            or card.get("accepted_request_id")
            or ""
        ),
        "card_identity": _receipt_card_identity(card),
        "cache_identity": cache_identity,
    }
    for key, expected in expected_scalars.items():
        if str(receipt.get(key) or "") != expected:
            raise ValueError(f"validation_toolchain_authority_receipt_{key}_mismatch")
    secret, why = _authority_secret_with_reason(authority.repo, create=False)
    if not secret:
        raise ValueError(f"validation_toolchain_authority_secret_unavailable:{why}")
    expected_mac = _receipt_mac(secret, receipt, str(expected_scalars["card_identity"]))
    if not hmac.compare_digest(str(receipt.get(_RECEIPT_MAC_KEY) or ""), expected_mac):
        raise ValueError("validation_toolchain_authority_receipt_mac_mismatch")
    try:
        snapshot = AuthoritySnapshot(
            schema_id=SCHEMA_ID,
            repository=expected_scalars["repository"],
            path=expected_scalars["path"],
            executables=tuple(
                ExecutableFact(
                    requested=str(item["requested"]),
                    canonical_path=str(item["canonical_path"]),
                    device=int(item["device"]),
                    inode=int(item["inode"]),
                    size=int(item["size"]),
                    mode=int(item["mode"]),
                    mtime_ns=int(item["mtime_ns"]),
                    fingerprint=str(item["fingerprint"]),
                    version_fact=str(item["version_fact"]),
                )
                for item in receipt.get("executables", [])
                if isinstance(item, Mapping)
            ),
            modules=tuple(str(item) for item in receipt.get("modules", [])),
            repository_fingerprint=metadata,
            missing=tuple(
                MissingRequirement(
                    kind=str(item["kind"]),
                    value=str(item["value"]),
                    command=str(item.get("command") or ""),
                )
                for item in receipt.get("missing", [])
                if isinstance(item, Mapping)
            ),
            digest=str(receipt["snapshot_digest"]),
            registry_fingerprint=registry.fingerprint,
            cache_identity=cache_identity,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("validation_toolchain_authority_receipt_malformed") from exc
    if not hmac.compare_digest(snapshot.digest, authority._payload_digest(snapshot)):
        raise ValueError("validation_toolchain_authority_receipt_digest_mismatch")
    if not authority._executable_identities_match(snapshot):
        raise ValueError("validation_toolchain_authority_executable_identity_drift")
    return snapshot


# NF-2026-01969: a ``pip install --user`` console-script shim imports its
# package from the user site Python derives from PYTHONUSERBASE, else HOME. The
# validation lane replaces HOME, so the caller's user base is forwarded to the
# validation adapter only -- never to an agent adapter -- and bound read-only
# where the backend has a mount namespace. A rewritten argv head is probed with
# ``--version`` before it is trusted, once per resolved path per run.
VALIDATION_ADAPTER_ID = "validation"
VERSION_PROBE_TIMEOUT_SECONDS = 10.0
_PROBE_STDERR_HEAD_BYTES = 512


def caller_python_user_base() -> Path | None:
    """The coordinator's own Python user base, when it is an existing directory.

    Read from the coordinator's real environment (PYTHONUSERBASE, else
    ``site.getuserbase()`` from its real HOME); the sanitized child env never
    feeds it. Windows keeps its native profile layout, so this is POSIX-only.
    """
    if platform_io.is_windows():
        return None
    raw = os.environ.get("PYTHONUSERBASE") or site.getuserbase()
    if not raw or not Path(raw).is_absolute():
        return None
    try:
        resolved = Path(raw).resolve(strict=True)
    except OSError:
        return None
    if resolved == Path(resolved.anchor):
        return None
    return resolved if resolved.is_dir() else None


def validation_user_base_env(adapter_id: str) -> dict[str, str]:
    """``PYTHONUSERBASE`` for the validation lane; empty for every agent adapter."""
    base = caller_python_user_base() if adapter_id == VALIDATION_ADAPTER_ID else None
    return {} if base is None else {"PYTHONUSERBASE": str(base)}


def validation_user_base_bwrap_binds(adapter_id: str) -> tuple[str, ...]:
    """Read-only bubblewrap binds of the user site-packages, validation only.

    Never the user base itself (it may be ``$HOME`` or carry ``share/`` and
    ``state/``): only each existing ``<base>/lib/python*/site-packages``,
    sorted so the argv is deterministic.
    """
    base = caller_python_user_base() if adapter_id == VALIDATION_ADAPTER_ID else None
    if base is None:
        return ()
    binds: list[str] = []
    for site_packages in sorted((base / "lib").glob("python*/site-packages")):
        if site_packages.is_dir() and not site_packages.is_symlink():
            binds.extend(("--ro-bind", str(site_packages), str(site_packages)))
    return tuple(binds)


def _kill_probe(process: subprocess.Popen[bytes]) -> None:
    try:
        if platform_io.is_windows():
            process.kill()
        else:
            platform_io.signal_process_group(process.pid, graceful=False)
    except OSError:
        pass


class ProbeTempRootUnavailable(RuntimeError):
    """No repository-owned temp root exists for a version probe's cwd."""


def _probe_temp_root(repo: Path | None) -> Path:
    """The repository-owned temp root a version probe's cwd lives under.

    NF-2026-02044: reuses ``worker_workspace.configured_temp_root`` (the
    ``.aiworkhub/temp`` authority, or the operator's ``AIWORKHUB_TEMP_ROOT``
    pin) and creates it when missing. With no repository known and no pin it
    raises :class:`ProbeTempRootUnavailable` rather than falling back to the
    system temp directory.
    """
    from . import worker_workspace

    # The same runtime_temp module object configured_temp_root itself uses.
    runtime_temp = worker_workspace.runtime_temp
    try:
        root = worker_workspace.configured_temp_root(runtime_temp.known_repository(repo))
        root.mkdir(parents=True, exist_ok=True)
        if root.is_symlink() or not root.is_dir():
            raise ProbeTempRootUnavailable(f"probe_temp_root_not_a_directory:{root}")
    except (OSError, runtime_temp.RuntimeTempError, worker_workspace.WorkspaceError) as exc:
        raise ProbeTempRootUnavailable(f"{type(exc).__name__}: {exc}") from exc
    return root


def probe_executable_version(
    executable: str,
    env: Mapping[str, str],
    *,
    timeout_seconds: float = VERSION_PROBE_TIMEOUT_SECONDS,
    repo: Path | None = None,
) -> dict[str, Any]:
    """Run ``<executable> --version`` once, shell-free, under the lane env.

    The probe cwd is a fresh directory, removed afterwards. With a known
    repository it lives under the repository temp root (NF-2026-02044). When an
    explicit ``repo`` is given but its temp root cannot be resolved, nothing is
    launched: the probe fails closed with
    ``launch_error="probe_temp_root_unavailable"`` and the cause in
    ``stderr_head``. With ``repo=None`` and no repository resolvable from the
    environment, the probe keeps its pre-change behaviour (default temp dir).
    """
    bounded = max(0.1, min(float(timeout_seconds), VERSION_PROBE_TIMEOUT_SECONDS))
    started = time.monotonic()
    exit_code: int | None = None
    timed_out = False
    launch_error = ""
    stderr: bytes = b""
    try:
        probe_root: Path | None
        try:
            probe_root = _probe_temp_root(repo)
        except ProbeTempRootUnavailable:
            if repo is not None:
                raise
            # No repository requested and none known: the pre-change default.
            probe_root = None
        # A fresh empty cwd, never the coordinator's own working directory. With a
        # known repository it lives under the repository temp root (NF-2026-02044),
        # so upward config discovery can reach the repository, as for validation lanes.
        with tempfile.TemporaryDirectory(
            prefix="aiworkhub-probe-", dir=probe_root, ignore_cleanup_errors=True
        ) as probe_cwd, subprocess.Popen(
            [executable, "--version"],
            cwd=probe_cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            shell=False,
            start_new_session=not platform_io.is_windows(),
        ) as process:
            try:
                _, stderr = process.communicate(timeout=bounded)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_probe(process)
                try:
                    _, stderr = process.communicate(timeout=1.0)
                except subprocess.TimeoutExpired:
                    stderr = b""
            exit_code = None if timed_out else process.returncode
    except ProbeTempRootUnavailable as exc:
        # Fail closed for an explicit repo: nothing launched, no system-temp fallback.
        launch_error = "probe_temp_root_unavailable"
        stderr = str(exc).encode("utf-8", "replace")
    except (OSError, ValueError) as exc:
        launch_error = type(exc).__name__
        stderr = str(exc).encode("utf-8", "replace")
    probe: dict[str, Any] = {
        "argv": [executable, "--version"],
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_seconds": round(time.monotonic() - started, 6),
        "stderr_head": (stderr or b"")[:_PROBE_STDERR_HEAD_BYTES].decode("utf-8", "replace"),
    }
    if launch_error:
        probe["launch_error"] = launch_error
    return probe


def probe_succeeded(probe: Mapping[str, Any] | None) -> bool:
    return bool(
        probe
        and probe.get("exit_code") == 0
        and not probe.get("timed_out")
        and not probe.get("launch_error")
    )


class ExecutableProbeCache:
    """At most one ``--version`` probe per resolved path per validation run.

    One instance lives for one ``run_validations`` call, so it is bounded by
    that run's command count (at most two probed paths per command).
    """

    def __init__(
        self, runner: Callable[[str, Mapping[str, str]], dict[str, Any]] | None = None
    ) -> None:
        self._runner = runner
        self._results: dict[str, dict[str, Any]] = {}

    def probe(self, executable: str, env: Mapping[str, str]) -> dict[str, Any]:
        if executable not in self._results:
            runner = self._runner or probe_executable_version
            self._results[executable] = runner(executable, env)
        return dict(self._results[executable])

    @property
    def probed_paths(self) -> tuple[str, ...]:
        return tuple(self._results)


def select_validation_executable(
    declared_argv: Sequence[str],
    tokens: Sequence[str],
    env: Mapping[str, str],
    probes: ExecutableProbeCache,
    *,
    fact: Mapping[str, Any] | None = None,
    probe: bool = True,
) -> tuple[list[str], dict[str, Any]]:
    """Choose the argv head to execute and record the choice as a receipt.

    A declared head rewritten to a resolved toolchain path is probed under the
    lane env. The authority-pinned rewrite is always the one executed: a failed
    probe keeps it and the receipt carries the failed probe; nothing else is
    resolved, probed or run. ``probe=False`` marks a rewrite whose trusted
    runtime root is bound by other authority and is recorded without a probe.
    """
    chosen = list(tokens)
    head = str(declared_argv[0]) if declared_argv else ""
    receipt: dict[str, Any] = {
        **dict(fact or {}),
        "declared_argv": [str(token) for token in declared_argv],
        "resolved_path": chosen[0] if chosen else "",
        "probe": None,
        "choice_reason": "",
    }
    if not chosen or chosen[0] == head:
        receipt["choice_reason"] = "declared_argv_not_rewritten"
        return chosen, receipt
    if not probe:
        receipt["choice_reason"] = "trusted_runtime_root_rewrite_not_probed"
        return chosen, receipt
    if chosen[0] == sys.executable:
        receipt["choice_reason"] = "coordinator_interpreter_not_probed"
        return chosen, receipt
    receipt["probe"] = probes.probe(chosen[0], env)
    receipt["choice_reason"] = (
        "rewritten_probe_succeeded"
        if probe_succeeded(receipt["probe"])
        else "rewritten_probe_failed"
    )
    return chosen, receipt


def docker_lane_receipt(
    declared_argv: Sequence[str], executed_argv: Sequence[str], lane_id: str
) -> dict[str, Any]:
    """The docker build lane's receipt: the lane runs the argv, nothing is probed."""
    return {
        "declared_argv": [str(token) for token in declared_argv],
        "resolved_path": str(executed_argv[0]) if executed_argv else "",
        "probe": None,
        "choice_reason": "docker_build_lane",
        "build_lane": lane_id,
    }
