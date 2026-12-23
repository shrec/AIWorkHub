"""Create-time task scope contract (NF-2026-02090, field reports NF-31/NF-19/NF-40).

Two refusals that launch used to discover one turn too late now happen when the
card is created (``core.create_task``, the allowed_writes amendment path and the
NeedFix preview/convert reason builder all call this module):

* A ``read_first``/``allowed_writes``/``required_outputs`` path inside a nested
  git repository is refused as ``task_path_in_nested_repository:<field>:<path>``.
  The boundary is decided by :func:`project_context._git_boundary_for_scope`, the
  same helper launch uses in ``resolve_task_repository_root``.
* ``forbidden`` and ``allowed_writes``/``required_outputs`` share ONE anchored
  grammar: a bare path names exactly that repo-root-relative path, and a glob
  segment never crosses ``/`` -- only an explicit ``**`` segment does. Text
  fields (objective, validation) are matched on whole path tokens, never on
  substrings, so forbidden ``CMakeLists.txt`` does not collide with a mention
  of ``third_party/CMakeLists.txt``.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

NESTED_REPOSITORY_FIELDS = ("read_first", "allowed_writes", "required_outputs")
PATH_CONFLICT_LIMIT = 32
_WILDCARDS = "*?["
# Characters that never belong to a repository path token in prose; ``:`` cuts
# a ``path:line`` reference, quotes/brackets cut markdown and code spans.
_TEXT_TOKEN_SPLIT_RE = re.compile(r"[\s`'\"(){}<>,;:|=]+")
_LEADING_DOT_SLASH_RE = re.compile(r"^(?:\./)+")


def _has_glob(value: str) -> bool:
    return any(ch in value for ch in _WILDCARDS)


def _literal_ends(segment: str) -> tuple[str, str]:
    """Literal text before the first and after the last wildcard of one segment."""
    first = min(segment.find(ch) for ch in _WILDCARDS if ch in segment)
    last = max((segment.rfind(ch) for ch in "*?]" if ch in segment), default=first)
    return segment[:first], segment[last + 1 :]


def _segments_may_overlap(left: str, right: str) -> bool:
    if left == right or fnmatch.fnmatchcase(left, right) or fnmatch.fnmatchcase(right, left):
        return True
    if not (_has_glob(left) and _has_glob(right)):
        return False
    left_head, left_tail = _literal_ends(left)
    right_head, right_tail = _literal_ends(right)
    return (left_head.startswith(right_head) or right_head.startswith(left_head)) and (
        left_tail.endswith(right_tail) or right_tail.endswith(left_tail)
    )


def anchored_paths_overlap(left: str, right: str) -> bool:
    """Whether two card path entries can name one repository path.

    A concrete side defers to ``core._paths_overlap`` (anchored via
    ``worker_workspace._matches``). Two ``**``-free globs overlap only segment
    by segment at the same depth, because a lone ``*`` never crosses ``/``. A
    ``**`` glob pair stays on the conservative ``core._paths_overlap`` answer.
    """
    from . import core

    if not (_has_glob(left) and _has_glob(right)):
        return core._paths_overlap(left, right, glob_aware=True)
    left_parts = left.rstrip("/").split("/")
    right_parts = right.rstrip("/").split("/")
    if "**" in left_parts or "**" in right_parts:
        return core._paths_overlap(left, right, glob_aware=True)
    return len(left_parts) == len(right_parts) and all(
        _segments_may_overlap(a, b) for a, b in zip(left_parts, right_parts, strict=True)
    )


def text_path_tokens(text: str) -> list[str]:
    """Whole path-like tokens of one prose field, URLs removed, in first-seen order."""
    from . import core

    stripped = core._OBJECTIVE_URL_RE.sub(" ", text.replace("\\", "/"))
    tokens: list[str] = []
    for raw in _TEXT_TOKEN_SPLIT_RE.split(stripped):
        token = _LEADING_DOT_SLASH_RE.sub("", raw.rstrip(".,!?"))
        if token and token not in tokens:
            tokens.append(token)
    return tokens


def _token_names(token: str, denied: str) -> bool:
    from . import worker_workspace

    if token == denied:
        return True
    if not _has_glob(denied):
        # A forbidden directory still covers the paths below it, by component.
        return token.startswith(denied.rstrip("/") + "/")
    try:
        return worker_workspace._matches(token, [denied])
    except worker_workspace.WorkspaceError:
        return False  # not a repository-relative path, so it names no repo path


def conflict_label(row: Mapping[str, str]) -> str:
    """``forbidden=<path>~<field>=<path>``: both colliding fields and both paths."""
    return f"forbidden={row['forbidden']}~{row['field']}={row['path']}"


def task_card_path_conflicts(card: Mapping[str, Any]) -> list[dict[str, str]]:
    """Bounded forbidden contradictions under the shared anchored grammar."""
    from . import core

    forbidden = [p for p in (core._task_contract_path(v) for v in card.get("forbidden") or []) if p]
    if not forbidden:
        return []
    conflicts: list[dict[str, str]] = []

    def add(row: dict[str, str]) -> bool:
        if row not in conflicts:
            conflicts.append(row)
        return len(conflicts) >= PATH_CONFLICT_LIMIT

    for field in ("allowed_writes", "required_outputs"):
        values = card.get(field) or []
        if not isinstance(values, list):
            continue
        for raw in values:
            declared = core._task_contract_path(raw)
            for denied in forbidden if declared else ():
                if anchored_paths_overlap(declared, denied) and add(
                    {"field": field, "path": declared, "forbidden": denied}
                ):
                    return conflicts
    # The objective is prose ("do not edit <path>"), so only commands are scanned.
    text_fields = [("validation", str(value)) for value in card.get("validation") or []]
    for field, text in text_fields:
        for token in text_path_tokens(text):
            for denied in forbidden:
                if _token_names(token, denied) and add(
                    {"field": field, "path": token, "forbidden": denied}
                ):
                    return conflicts
    return conflicts


def path_contract_refusal(card: Mapping[str, Any]) -> dict[str, Any] | None:
    """The ``contradictory_task_path_contract`` lifecycle error for ``card``, or None."""
    from . import core

    conflicts = task_card_path_conflicts(card)
    if not conflicts:
        return None
    result = core._lifecycle_error("contradictory_task_path_contract", 2)
    result["conflicts"] = conflicts
    result["conflict_detail"] = [conflict_label(row) for row in conflicts]
    return result


def nested_repository_conflict(repo: Path, card: Mapping[str, Any]) -> tuple[str, str, Path] | None:
    """First ``(field, path, nested_root)`` whose scope sits in a nested git repository."""
    from . import project_context, reject_review_amendments

    root = Path(repo).resolve()
    for field in NESTED_REPOSITORY_FIELDS:
        values = card.get(field) or []
        if not isinstance(values, list):
            continue
        for raw in values:
            value = raw.strip().replace("\\", "/") if isinstance(raw, str) else ""
            if field == "read_first" and value:
                match = reject_review_amendments.READ_FIRST_ENTRY.match(value)
                value = match.group("path") if match else ""
            if not value:
                continue
            boundary = project_context._git_boundary_for_scope(root, value)
            if boundary is not None and boundary.resolve() != root:
                return field, value, boundary.resolve()
    return None


def nested_repository_refusal(repo: Path, card: Mapping[str, Any]) -> dict[str, Any] | None:
    """``task_path_in_nested_repository:<field>:<path>`` lifecycle error, or None."""
    from . import core

    found = nested_repository_conflict(repo, card)
    if found is None:
        return None
    field, path, boundary = found
    result = core._lifecycle_error(f"task_path_in_nested_repository:{field}:{path[:240]}", 2)
    result.update(
        field=field,
        path=path[:240],
        nested_repository=boundary.relative_to(Path(repo).resolve()).as_posix(),
    )
    return result


VALIDATION_HEAD_PLACEHOLDER_REASON = "validation_head_placeholder_unresolved"
# A ``{name}`` placeholder at the very start of a command head. Card validation
# never expands placeholders (only quality gates expand ``{python}``), so such a
# head reaches launch preflight verbatim and fails as ``executable:{python}``.
_PLACEHOLDER_HEAD_RE = re.compile(r"^\{[^{}\s]*\}")


def validation_placeholder_head(card: Mapping[str, Any]) -> tuple[int, str] | None:
    """First ``(row_index, head)`` whose validation command starts with a ``{...}`` placeholder.

    NF-2026-01108: leading ``NAME=VALUE`` assignments are skipped with the
    shared row-env grammar, so the head checked is the real argv[0].
    """
    from .validation_row_env import strip_leading_assignments

    rows = card.get("validation") or []
    if not isinstance(rows, list):
        return None
    for index, row in enumerate(rows):
        tokens = strip_leading_assignments(row.split()) if isinstance(row, str) else []
        if tokens and _PLACEHOLDER_HEAD_RE.match(tokens[0]):
            return index, tokens[0][:240]
    return None


def _placeholder_head_hint(head: str) -> str:
    return (
        f"validation row starts with the placeholder `{head}`, which card validation never "
        "expands; write the concrete executable instead, e.g. `python -m pytest ...` "
        "rather than `{python} -m pytest ...`"
    )


def validation_head_placeholder_refusal(card: Mapping[str, Any]) -> dict[str, Any] | None:
    """``validation_head_placeholder_unresolved:<head>`` lifecycle error, or None."""
    from . import core

    found = validation_placeholder_head(card)
    if found is None:
        return None
    index, head = found
    result = core._lifecycle_error(f"{VALIDATION_HEAD_PLACEHOLDER_REASON}:{head}", 2)
    result.update(
        reason=VALIDATION_HEAD_PLACEHOLDER_REASON,
        field="validation",
        validation_index=index,
        head=head,
        hint=_placeholder_head_hint(head),
    )
    return result


VALIDATION_ROW_ENV_REASON = "validation_row_env_refused"


def validation_row_env_refusal_detail(card: Mapping[str, Any]) -> tuple[int, str, str] | None:
    """First ``(row_index, name, reason)`` whose leading assignments are refused (NF-2026-01108).

    The row goes through the lane's own parse path
    (``worker_workspace._parse_validation_command_with_env``, which calls the
    one shared ``validation_row_env`` parser) with
    ``CREATION_LEGACY_NAMES``, so a denied name such as PYTHONPATH or
    GITHUB_TOKEN, a non-allowlisted name, ``PATH=``, or a ``PATH+=`` directory
    outside the workspace and the card's ``read_roots`` is refused here by
    name. Any other parse failure is not this check's to report.
    """
    from . import validation_row_env, worker_workspace

    rows = card.get("validation") or []
    if not isinstance(rows, list):
        return None
    raw_roots = card.get("read_roots") or []
    read_roots = tuple(
        root for root in (raw_roots if isinstance(raw_roots, list) else []) if isinstance(root, str)
    )
    for index, row in enumerate(rows):
        if not isinstance(row, str) or row.startswith("lane:"):
            continue
        try:
            worker_workspace._parse_validation_command_with_env(
                row,
                read_roots=read_roots,
                legacy_names=validation_row_env.CREATION_LEGACY_NAMES,
            )
        except worker_workspace.WorkspaceError as exc:
            cause = exc.__cause__
            if isinstance(cause, validation_row_env.RowEnvError):
                return index, cause.name[:240], cause.reason[:240]
    return None


def validation_row_env_refusal(card: Mapping[str, Any]) -> dict[str, Any] | None:
    """``validation_row_env_refused:<reason>`` lifecycle error naming the variable, or None."""
    from . import core

    found = validation_row_env_refusal_detail(card)
    if found is None:
        return None
    index, name, reason = found
    result = core._lifecycle_error(f"{VALIDATION_ROW_ENV_REASON}:{reason}", 2)
    result.update(
        reason=VALIDATION_ROW_ENV_REASON,
        field="validation",
        validation_index=index,
        name=name,
        detail=reason,
        hint=(
            f"validation row {index} sets `{name}`, which a validation row may not set; "
            "only allowlisted names (QT_*, LANG, LC_*, TZ, NO_COLOR, FORCE_COLOR, CI, "
            "PYTHONHASHSEED, PYTHONUTF8, *_OFFSCREEN, ...) and `PATH+=<dir under the "
            "workspace or a read_root>` are accepted"
        ),
    )
    return result


def creation_scope_refusal(repo: Path, card: Mapping[str, Any]) -> dict[str, Any] | None:
    """The first create-time scope refusal: forbidden contradictions, unresolved
    validation head placeholders, refused row assignments, then nested repos."""
    return (
        path_contract_refusal(card)
        or validation_head_placeholder_refusal(card)
        or validation_row_env_refusal(card)
        or nested_repository_refusal(repo, card)
    )


def creation_scope_reason(repo: Path, card: Mapping[str, Any]) -> str | None:
    """The same refusal as one reason string, for NeedFix preview/convert parity."""
    rows = task_card_path_conflicts(card)
    if rows:
        return "contradictory_task_path_contract:" + ";".join(conflict_label(r) for r in rows[:4])
    placeholder = validation_placeholder_head(card)
    if placeholder is not None:
        return f"{VALIDATION_HEAD_PLACEHOLDER_REASON}:{placeholder[1]}"
    row_env = validation_row_env_refusal_detail(card)
    if row_env is not None:
        return f"{VALIDATION_ROW_ENV_REASON}:{row_env[2]}"
    found = nested_repository_conflict(repo, card)
    if found is not None:
        return f"task_path_in_nested_repository:{found[0]}:{found[1][:240]}"
    return None
