"""READ-side private repository state (NF-2026-01120).

``worker_workspace._is_private_repository_path`` refuses every dot-prefixed
component; that broad rule still bounds what is *materialized* into a worker
worktree (seeding, ``validation_inputs.json`` hydration, gate seeding).  READ
authority is narrower in what it refuses: a worker or reviewer must be able to
read tracked project dot-paths (``.github/**``, ``.gitignore``,
``.editorconfig``, ``.pre-commit-config.yaml``, ``.vscode/**``) through Source
Graph, while genuine private state -- VCS metadata, the coordinator store,
scratch space, ``.env`` files, interpreter environments and credential stores
-- stays refused at any depth.
"""

from __future__ import annotations

from pathlib import PurePosixPath

#: Components naming private repository state wherever they appear: VCS
#: metadata, the coordinator store, scratch space, interpreter environments and
#: credential stores.  Compared casefolded (NTFS/APFS are case-insensitive).
_PRIVATE_REPOSITORY_COMPONENTS = frozenset({
    ".git",
    ".aiworkhub",
    ".scratch",
    ".tox",
    ".nox",
    ".conda",
    ".virtualenvs",
    ".ssh",
    ".gnupg",
    ".envrc",
    ".netrc",
    ".pypirc",
    ".git-credentials",
    ".credentials.json",
    ".npmrc",
    ".pgpass",
    ".htpasswd",
    ".dockercfg",
    ".docker",
    ".aws",
    ".kube",
})


def _is_private_component(part: str) -> bool:
    """True when one path component names private state (casefolded)."""
    if not part.startswith("."):
        return False  # every private component is dot-prefixed; skip the fold
    # NTFS alternate data streams (".env::$DATA", ".git:x") and Win32 trailing
    # dots/spaces (".git.", ".env ") open ".env" / ".git".
    folded = part.split(":", 1)[0].rstrip(". ").casefold()
    return (
        folded in _PRIVATE_REPOSITORY_COMPONENTS
        or folded == ".env"
        or folded.startswith(".env.")
        or folded.startswith(".venv")
    )


def is_private_read_path(relative: str) -> bool:
    """True when a repo-relative path must never be READ by a worker/reviewer.

    True when any ``PurePosixPath`` component is private state (see
    ``_PRIVATE_REPOSITORY_COMPONENTS``, ``.env``/``.env.*`` and ``.venv*``).
    Tracked project dot-paths are source and return False.  This is the READ
    gate only; materialization keeps
    ``worker_workspace._is_private_repository_path``.
    """
    return any(_is_private_component(part) for part in PurePosixPath(relative).parts)
