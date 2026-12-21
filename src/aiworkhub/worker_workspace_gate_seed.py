"""Quality-gate input seeding for the sparse worker worktree (NF-2026-01045).

A declared ``.aiworkhub/quality.json`` check runs inside the sparse worker
worktree, which only holds the card's declared/closure paths.  A check whose
command reads further tracked files (``release-metadata`` opens CHANGELOG.md,
server.json, ...) then dies with ``No such file or directory``.  A check row may
therefore declare an optional ``inputs`` list of exact repo-relative tracked
files; whenever that check's ``paths`` selector matches a path the card touches,
``worker_workspace`` seeds those inputs as immutable support.

Config loading and the ``paths`` glob/negation matcher are owned by
``quality_evidence``; path safety is owned by ``worker_workspace``.  Both are
imported lazily (``worker_workspace`` imports this module).
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path, PureWindowsPath

INPUTS_FIELD = "inputs"


def quality_gate_input_support(
    source_root: Path, touched_paths: Iterable[str]
) -> set[str]:
    """Return the declared ``inputs`` of every quality check the card triggers.

    A check is triggered when its ``paths`` selector (same semantics as the
    completion gate, risk never narrowing it) matches any touched path.  An
    absent quality.json, no touched path, or a triggered row without ``inputs``
    adds nothing.  A malformed config or ``inputs`` field, and any input that is
    missing, a symlink, absolute, contains ``..`` or names private state,
    refuses provisioning (fail closed).
    """
    from . import quality_evidence as qe
    from . import worker_workspace as _ww

    touched = tuple(
        dict.fromkeys(str(path) for path in touched_paths if str(path).strip())
    )
    if not touched:
        return set()
    try:
        config = qe.load_repo_config(source_root)
    except qe.MalformedConfigError as exc:
        raise _ww.WorkspaceError(f"quality_gate_config_malformed:{exc}") from exc
    # The highest tier: risk decides whether a check runs at a given tier, but
    # the worktree must hold its inputs whenever the paths could select it.
    top_tier = max(qe._RISK_RANK, key=qe._RISK_RANK.__getitem__)
    rows: set[str] = set()
    added: dict[str, int] = {}
    for entry in config.get("checks") or ():
        declared = entry.get(INPUTS_FIELD)
        if declared is None:
            continue
        check_id = str(entry.get("id") or "")
        if not isinstance(declared, list) or len(declared) > _ww.MAX_SEED_FILES:
            raise _ww.WorkspaceError(f"quality_gate_inputs_invalid:{check_id}")
        applicable, _reason = qe._declared_check_applicability(
            entry, changed_paths=touched, effective_risk_tier=top_tier
        )
        if not applicable:
            continue
        before = len(rows)
        for raw in declared:
            rows.add(_validated_input(source_root, raw))
        added[check_id] = max(added.get(check_id, 0), len(rows) - before)
    if len(rows) > _ww.MAX_SEED_FILES:
        heaviest = max(added, key=lambda key: (added[key], key), default=".")
        raise _ww.seed_file_limit_error(
            len(rows),
            source="gate seed",
            entry=f"quality_gate_check:{heaviest}",
            files=rows,
        )
    return rows


def _validated_input(source_root: Path, raw: object) -> str:
    """Return one declared input as a safe repo-relative path, or refuse."""
    from . import worker_workspace as _ww

    if not isinstance(raw, str) or not raw.strip():
        raise _ww.WorkspaceError(f"quality_gate_input_missing:{raw!r}")
    if PureWindowsPath(raw).is_absolute() or PureWindowsPath(raw).drive:
        raise _ww.WorkspaceError(f"quality_gate_input_missing:{raw}")
    try:
        relative = _ww._relative_repo_path(raw)  # rejects absolute, empty and ``..``
    except _ww.WorkspaceError as exc:
        raise _ww.WorkspaceError(f"quality_gate_input_missing:{raw}") from exc
    if _ww._is_private_repository_path(relative):
        raise _ww.WorkspaceError(f"quality_gate_input_missing:{relative}")
    candidate = source_root / relative
    if candidate.is_symlink() or not candidate.is_file():
        raise _ww.WorkspaceError(f"quality_gate_input_missing:{relative}")
    try:
        _ww._require_beneath(source_root, candidate)
    except _ww.WorkspaceError as exc:
        raise _ww.WorkspaceError(f"quality_gate_input_missing:{relative}") from exc
    return relative
