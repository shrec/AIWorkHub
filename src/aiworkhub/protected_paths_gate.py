"""Protected paths: the files that define the mechanical layer itself.

NF-2026-02474: an ``allowed_writes`` glob (``src/aiworkhub/**``, ``**/*.md``)
let a card change the quality gate, the sandbox, the accept flow, the agent
instructions or a dependency manifest without anyone naming the file -- the
candidate passed because the glob matched. A changed path on the protected
list must therefore be named LITERALLY in ``allowed_writes``; a glob match
alone is refused at accept, and every protected change floors the card high.

The list is the built-in :data:`DEFAULT_PROTECTED_PATTERNS` plus the top-level
``protected_paths`` array of the CANONICAL repository's
``.aiworkhub/quality.json``. The caller passes the canonical root, never a
candidate worktree, so a candidate cannot shrink the list it is judged by.

Only stdlib imports at module level: ``quality_evidence`` imports this module,
and both collaborators below (``worker_workspace`` glob matching and the
``quality_evidence`` config loader) are bound inside the functions that use
them, so no import cycle can form.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_PROTECTED_PATTERNS",
    "MAX_REPO_PROTECTED_PATTERNS",
    "REPO_CONFIG_KEY",
    "glob_only_protected",
    "load_protected_patterns",
    "protected_changed_paths",
]

# Repo-agnostic. Instruction files and dependency manifests are matched at any
# depth (``**/`` also matches the repository root), because a nested CLAUDE.md
# is loaded as agent instructions and a nested package.json is still a
# dependency manifest; the tool-configuration directories and workflow files
# only take effect at the root, so they are anchored there.
DEFAULT_PROTECTED_PATTERNS: tuple[str, ...] = (
    "**/CLAUDE.md",
    "**/AGENTS.md",
    ".claude/**",
    ".mcp.json",
    ".github/workflows/**",
    ".aiworkhub/quality.json",
    "**/pyproject.toml",
    "**/package.json",
    "**/package-lock.json",
    "**/requirements*.txt",
    "**/*.lock",
)

REPO_CONFIG_KEY = "protected_paths"
# A bound on the repository-declared list (bounded_inputs): a list longer than
# this is refused as unreadable rather than matched against every changed path.
MAX_REPO_PROTECTED_PATTERNS = 512


def _normalized(path: str) -> str | None:
    """The forward-slash repo-relative form, or ``None`` when ``path`` has none."""

    from .worker_workspace import WorkspaceError, _relative_repo_path

    try:
        return _relative_repo_path(path)
    except WorkspaceError:
        return None


def load_protected_patterns(repo_root: Path | str) -> tuple[str, ...]:
    """Built-in defaults plus the canonical repository's ``protected_paths``.

    Fails closed: a malformed ``.aiworkhub/quality.json`` (raised by
    ``quality_evidence.load_repo_config``) or a ``protected_paths`` value that
    is not a list of non-empty, repo-relative strings raises
    ``quality_evidence.MalformedConfigError``. A missing file or a missing key
    means the built-in defaults only.
    """

    from .quality_evidence import MalformedConfigError, load_repo_config

    config = load_repo_config(repo_root)
    if REPO_CONFIG_KEY not in config:
        return DEFAULT_PROTECTED_PATTERNS
    declared = config[REPO_CONFIG_KEY]
    if not isinstance(declared, list):
        raise MalformedConfigError(
            f"'{REPO_CONFIG_KEY}' must be a JSON array of non-empty strings,"
            f" got {type(declared).__name__}"
        )
    if len(declared) > MAX_REPO_PROTECTED_PATTERNS:
        raise MalformedConfigError(
            f"'{REPO_CONFIG_KEY}' declares {len(declared)} entries;"
            f" limit {MAX_REPO_PROTECTED_PATTERNS}"
        )
    patterns: list[str] = []
    for index, entry in enumerate(declared):
        if not isinstance(entry, str) or not entry.strip():
            raise MalformedConfigError(
                f"'{REPO_CONFIG_KEY}'[{index}] must be a non-empty string"
            )
        normalized = _normalized(entry)
        if normalized is None:
            raise MalformedConfigError(
                f"'{REPO_CONFIG_KEY}'[{index}] is not a repo-relative path: {entry!r}"[:300]
            )
        patterns.append(normalized)
    return tuple(dict.fromkeys((*DEFAULT_PROTECTED_PATTERNS, *patterns)))


def protected_changed_paths(
    changed_paths: Iterable[str],
    patterns: Iterable[str],
) -> list[str]:
    """The changed paths that match ``patterns``, sorted and deduplicated.

    Matching reuses ``worker_workspace._matches`` (the allowed_writes glob
    semantics) case-insensitively, so ``claude.md`` on a case-insensitive
    filesystem is still protected. A path with no repo-relative form is
    reported as protected rather than skipped: an unreadable path never
    passes this check by default.
    """

    from .worker_workspace import _matches

    lowered = tuple(str(pattern).replace("\\", "/").lower() for pattern in patterns)
    hits: list[str] = []
    for raw in changed_paths:
        normalized = _normalized(str(raw))
        if normalized is None:
            hits.append(str(raw))
        elif _matches(normalized.lower(), lowered):
            hits.append(normalized)
    return sorted(dict.fromkeys(hits))


def glob_only_protected(
    card: Mapping[str, Any],
    changed_paths: Iterable[str],
    patterns: Iterable[str],
) -> list[str]:
    """Protected changed paths NOT named literally in ``card['allowed_writes']``.

    Literal means the normalized (forward-slash) changed path is exactly equal
    to a normalized ``allowed_writes`` entry; a glob that merely matches it
    does not count. Sorted, so the first entry is deterministic.
    """

    literal: set[str] = set()
    for entry in card.get("allowed_writes") or ():
        if isinstance(entry, str):
            normalized = _normalized(entry)
            if normalized is not None:
                literal.add(normalized)
    return [
        path
        for path in protected_changed_paths(changed_paths, patterns)
        if path not in literal
    ]
