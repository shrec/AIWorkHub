"""NF-2026-02535: reason fields for an on-disk bodygrep target Source Graph cannot search.

Moved out of :mod:`aiworkhub.source_graph` verbatim (module size ratchet).
``_canonical_read_fallback`` is pure; the other helpers import the policy
helpers from ``source_graph`` lazily because that module imports this one.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def _canonical_read_fallback(relative: str, reason: str, *, directory: bool = False) -> str:
    """Name the sanctioned next step when Source Graph cannot serve ``relative``.

    A canonical (non-candidate) caller may take one bounded Read of that exact
    file path; the Source Graph reason is what the caller must record beside it.
    A directory names no file, so the hint asks for an exact file beneath it.
    """

    subject = (
        f"a bounded Read of one exact file path under '{relative}'"
        if directory else f"a bounded Read of exactly '{relative}'"
    )
    return (
        f"{subject} is sanctioned for this canonical path; "
        f"record the Source Graph reason '{reason}' when you use it"
    )


# NF-2026-02535: a directory target is judged on at most this many entries
# (directories and files) beneath it, so a file-free tree is bounded too; the
# verdict stays unsupported_target either way (never a complete zero).
_BODYGREP_DIRECTORY_MISS_SAMPLE = 512


def _directory_miss_fields(repo_root: Path, relative: str) -> dict[str, Any]:
    """Why an on-disk directory target has no indexed rows beneath it.

    The same ``_policy_exclusion`` verdict file mode gives, applied to the files
    beneath the directory: all excluded -> excluded_by_policy with the first
    rule; any indexable file -> not_yet_indexed; no file at all -> its own name.
    """

    from .source_graph import SourceGraphError, _policy_exclusion, load_ignore_policy

    root = repo_root.resolve()
    directory = (root / relative).resolve(strict=False)
    try:
        policy = load_ignore_policy(root)
    except SourceGraphError:
        return {
            "reason": "policy_unreadable", "exists_on_disk": True,
            "fallback": _canonical_read_fallback(relative, "policy_unreadable", directory=True),
        }
    first_rule: tuple[str, str] | None = None
    sampled = visited = 0
    indexable_unindexed = False
    for dirpath, dirnames, filenames in os.walk(directory):
        dirnames.sort()
        visited += 1
        for name in sorted(filenames):
            visited += 1
            sampled += 1
            rel = (Path(dirpath) / name).relative_to(root).as_posix()
            exclusion = _policy_exclusion(policy, rel, root)
            if exclusion is None:
                indexable_unindexed = True
                break
            if first_rule is None:
                first_rule = exclusion
            if visited >= _BODYGREP_DIRECTORY_MISS_SAMPLE:
                break
        if indexable_unindexed or visited >= _BODYGREP_DIRECTORY_MISS_SAMPLE:
            break
    fields: dict[str, Any] = {"exists_on_disk": True, "files_sampled": sampled}
    if indexable_unindexed:
        fields.update({"reason": "not_yet_indexed", "freshness": "unindexed"})
    elif first_rule is not None:
        fields.update({
            "reason": "excluded_by_policy",
            "rule_kind": first_rule[0], "rule": first_rule[1],
        })
    else:
        fields["reason"] = "no_indexed_files_under_target"
    fields["fallback"] = _canonical_read_fallback(
        relative, str(fields["reason"]), directory=True,
    )
    return fields


def _unsupported_target_fields(repo_root: Path, relative: str) -> dict[str, Any]:
    """Reason fields for an on-disk bodygrep target that holds no indexed file."""

    from .source_graph import _file_miss_fields

    root = repo_root.resolve()
    target = (root / relative).resolve(strict=False)
    if not target.is_relative_to(root):
        # A link leaving the repository is never listed, walked or read.
        return {
            "reason": "target_outside_repository", "exists_on_disk": True,
            "fallback": "the target resolves outside this repository; "
            "name an exact path inside the repository",
        }
    if target.is_file():
        fields = _file_miss_fields(root, relative, None)
        fields.pop("found", None)
        return fields
    if target.is_dir():
        return _directory_miss_fields(root, relative)
    # Fail closed: an on-disk path that is neither a file nor a directory is
    # still never answered as a searched, empty scope.
    return {
        "reason": "unsupported_target_kind", "exists_on_disk": True,
        "fallback": _canonical_read_fallback(relative, "unsupported_target_kind"),
    }
