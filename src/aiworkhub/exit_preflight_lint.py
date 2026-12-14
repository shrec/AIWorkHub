"""Lint rehearsal for ``exit_preflight`` (NF-2026-02684).

Ruff findings and ``git diff --check`` findings sent most needfix cards back
after the worker had stopped: the card's own ruff row often lints only some
files, while the accept-time gate lints every changed file.  This module
re-computes both checks on the worker's changed files so ``exit_preflight`` can
name them while the worker can still repair them.

Everything runs through ``worker_ai_tools_mcp._run_one_validation`` -- the
runner ``validation_run`` uses -- so argv resolution, the sandbox environment
and the containment rules are identical.  No raw subprocess is spawned here.
The result is advisory: a missing tool, a timeout, a contained worker or an
unparseable output is reported as ``{checked: False, reason}`` and never
raises, never blocks and never marks anything satisfied.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

LINT_RUFF_CLASS = "lint_ruff"
LINT_DIFF_CHECK_CLASS = "lint_diff_check"
LINT_FAILURE_CLASSES: tuple[str, ...] = (LINT_RUFF_CLASS, LINT_DIFF_CHECK_CLASS)

MAX_LINT_FINDINGS = 20
MAX_LINT_MESSAGE_CHARS = 200
MAX_LINT_PATHS = 64
MAX_LINT_UNTRACKED_RUNS = 16
MAX_LINT_OUTPUT_BYTES = 1 << 20
LINT_TIMEOUT_SECONDS = 120
# Distinct receipt slots so a lint log never shares a file with a declared row.
_SLOT_RUFF, _SLOT_UNTRACKED, _SLOT_TRACKED, _SLOT_NO_INDEX = 9001, 9002, 9003, 9004

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
_DIFF_CHECK_LINE_RE = re.compile(r"^(?P<path>.+?):(?P<line>\d+): (?P<message>\S.*)$")


class _Unchecked(Exception):
    """A check that could not run; carries the reason for the meta dict."""


def _clip(text: Any) -> str:
    return " ".join(str(text).split())[:MAX_LINT_MESSAGE_CHARS]


def _run(ctx: Any, workspace: Any, command: str, slot: int, digest: str) -> tuple[int, str]:
    """Run one command through the validation runner; return (returncode, output)."""

    from . import worker_ai_tools_mcp as tools

    receipt = tools._run_one_validation(
        ctx,
        workspace=workspace,
        command=command,
        index=slot,
        candidate_digest=digest,
        run_dir=tools._validation_run_dir(ctx, getattr(workspace, "repo", None)),
        force=True,
        timeout_seconds=LINT_TIMEOUT_SECONDS,
    )
    if receipt.get("timed_out"):
        raise _Unchecked("timeout")
    returncode = receipt.get("returncode")
    if receipt.get("failure_class") == "tool_unavailable" or type(returncode) is not int:
        raise _Unchecked("tool_unavailable")
    try:
        with open(str(receipt["full_output_path"]), "rb") as handle:
            raw = handle.read(MAX_LINT_OUTPUT_BYTES + 1)
    except (KeyError, OSError) as exc:
        raise _Unchecked("output_unreadable") from exc
    if len(raw) > MAX_LINT_OUTPUT_BYTES:
        raise _Unchecked("output_too_large")
    return returncode, raw.decode("utf-8", errors="replace")


def _existing(root: Path, paths: Sequence[Any]) -> list[str]:
    """Sorted, de-duplicated repo-relative POSIX paths of changed files that exist."""

    found: set[str] = set()
    for item in paths:
        parts = PurePosixPath(str(item).replace("\\", "/")).parts
        if (
            not parts
            or ".." in parts
            or PurePosixPath(*parts).is_absolute()
            or any(":" in part for part in parts)  # a drive letter would escape the root
        ):
            continue
        try:
            if (root.joinpath(*parts)).is_file():
                found.add(PurePosixPath(*parts).as_posix())
        except OSError:
            continue
    return sorted(found)


def _relative(root: Path, filename: str) -> str:
    try:
        return Path(filename).resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return filename.replace("\\", "/")


def _ruff(ctx: Any, workspace: Any, root: Path, files: list[str], digest: str) -> list[dict[str, Any]]:
    from .task_templates import COMMAND_PYTHON

    command = " ".join([COMMAND_PYTHON, "-m", "ruff", "check", "--output-format=json", *files])
    returncode, text = _run(ctx, workspace, command, _SLOT_RUFF, digest)
    if returncode not in (0, 1):
        raise _Unchecked(f"ruff_exit_{returncode}")
    opening = re.search(r"(?m)^\[", text)  # ruff may print warnings before the JSON
    start, end = (opening.start() if opening else -1), text.rfind("]")
    try:
        rows = json.loads(text[start : end + 1]) if 0 <= start < end else []
        if not isinstance(rows, list) or (returncode == 1 and not rows):
            raise ValueError("no_diagnostics")
        found = []
        for row in rows:
            path = _relative(root, str(row["filename"]))
            line = int((row.get("location") or {}).get("row") or 0)
            code = str(row.get("code") or "syntax-error")
            found.append({
                "failure_class": LINT_RUFF_CLASS,
                "path": path,
                "line": line,
                "code": code,
                "message": _clip(row.get("message", "")),
                "action": (
                    f"fix ruff {code} at {path}:{line}; the accept gate lints every "
                    "changed .py file, not only the card's own ruff row"
                ),
            })
    except (KeyError, TypeError, ValueError) as exc:
        raise _Unchecked("ruff_output_unparseable") from exc
    return sorted(found, key=lambda item: (item["path"], item["line"], item["code"]))


def _diff_check_rows(text: str) -> list[dict[str, Any]]:
    found = []
    for raw in text.splitlines():
        match = _DIFF_CHECK_LINE_RE.match(raw)
        if match is None or raw.startswith("+"):
            continue  # ``+content`` echo lines follow each problem line
        path = match["path"].replace("\\", "/")
        message = _clip(match["message"])
        found.append({
            "failure_class": LINT_DIFF_CHECK_CLASS,
            "path": path,
            "line": int(match["line"]),
            "message": message,
            "action": (
                f"fix `git diff --check` at {path}:{match['line']} ({message}); "
                "the accept gate rejects whitespace errors"
            ),
        })
    return found


def _diff_check(
    ctx: Any, workspace: Any, root: Path, files: list[str], digest: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """``git diff --check`` against the launch base.

    A new (untracked) file is invisible to ``git diff <base>``; it is checked
    against the null device with ``--no-index`` instead, and past a bounded
    number of those the remainder is named in ``unchecked_paths``.
    """

    from .task_templates import DIFF_CHECK_COMMAND

    base = str(getattr(workspace, "base_oid", None) or "HEAD")
    if not _SAFE_TOKEN_RE.match(base):
        base = "HEAD"
    listing = " ".join(["git", "ls-files", "--others", "--exclude-standard", "--", *files])
    returncode, text = _run(ctx, workspace, listing, _SLOT_UNTRACKED, digest)
    if returncode != 0:
        raise _Unchecked(f"git_ls_files_exit_{returncode}")
    untracked = sorted({line.strip() for line in text.splitlines()} & set(files))
    tracked = [path for path in files if path not in untracked]
    found: list[dict[str, Any]] = []
    if tracked:
        command = " ".join([DIFF_CHECK_COMMAND, base, "--", *tracked])
        returncode, text = _run(ctx, workspace, command, _SLOT_TRACKED, digest)
        if returncode not in (0, 1, 2):
            raise _Unchecked(f"git_diff_exit_{returncode}")
        found.extend(_diff_check_rows(text))
    for path in untracked[:MAX_LINT_UNTRACKED_RUNS]:
        command = " ".join([DIFF_CHECK_COMMAND, "--no-index", "--", "/dev/null", path])
        returncode, text = _run(ctx, workspace, command, _SLOT_NO_INDEX, digest)
        # --no-index implies --exit-code: bit 1 = differs from /dev/null, bit 2 =
        # whitespace errors, so a new file with whitespace errors exits 3 (measured).
        if returncode not in (0, 1, 2, 3):
            raise _Unchecked(f"git_diff_no_index_exit_{returncode}")
        found.extend(_diff_check_rows(text))
    return found, {"base": base, "unchecked_paths": untracked[MAX_LINT_UNTRACKED_RUNS:]}


def lint_findings(
    ctx_like: Any, changed_paths: Sequence[Any] | None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return ``(findings, meta)`` for the ruff and ``git diff --check`` rehearsal.

    ``ctx_like`` is the worker tool context.  ``changed_paths`` is the changed
    file list; ``None`` asks ``worker_workspace.changed_paths`` (the one existing
    changed-path walk) for it.  At most ``MAX_LINT_FINDINGS`` findings come back,
    each message at most ``MAX_LINT_MESSAGE_CHARS`` characters.  Never raises.
    """

    meta: dict[str, Any] = {"checked": False, "reason": "not_run"}
    try:
        if getattr(ctx_like, "contained_worker", None):
            meta["reason"] = "contained_worker_has_no_lint_lane"
            return [], meta
        from . import worker_ai_tools_mcp as tools
        from . import worker_workspace

        packet = tools._contract_packet(ctx_like)
        workspace = tools._packet_workspace(ctx_like, packet)
        root = Path(workspace.path)
        if changed_paths is None:
            changed_paths = worker_workspace.changed_paths(workspace)
        files = _existing(root, changed_paths)
        meta["changed_files"] = len(files)
        meta["paths_truncated"] = len(files) > MAX_LINT_PATHS
        bounded = files[:MAX_LINT_PATHS]
        files = [path for path in bounded if _SAFE_TOKEN_RE.match(path)]
        # A name the command line cannot carry is not linted: name it, never skip silently.
        unsafe = [path for path in bounded if path not in files]
        digest = tools._candidate_bytes_digest(root, workspace.allowed_writes)
        findings: list[dict[str, Any]] = []
        unchecked: dict[str, str] = {}
        if unsafe:
            meta["unsafe_paths"] = unsafe
            unchecked["unsafe_paths"] = f"{len(unsafe)}_not_linted"
        py_files = [path for path in files if path.endswith(".py")]
        for name, run in (
            ("ruff", lambda: (_ruff(ctx_like, workspace, root, py_files, digest), {})),
            ("diff_check", lambda: _diff_check(ctx_like, workspace, root, files, digest)),
        ):
            if not (py_files if name == "ruff" else files):
                meta[name] = {"checked": True, "reason": "no_applicable_changed_files"}
                continue
            try:
                rows, detail = run()
            except _Unchecked as exc:
                unchecked[name] = str(exc)
                meta[name] = {"checked": False, "reason": str(exc)}
                continue
            findings.extend(rows)
            meta[name] = {"checked": True, "findings": len(rows), **detail}
        meta["findings_total"] = len(findings)
        meta["truncated"] = len(findings) > MAX_LINT_FINDINGS
        meta["checked"] = not unchecked
        meta["reason"] = "; ".join(f"{k}:{v}" for k, v in sorted(unchecked.items())) or "ok"
        return findings[:MAX_LINT_FINDINGS], meta
    except Exception as exc:  # noqa: BLE001 -- advisory rehearsal: never raise, never block
        return [], {"checked": False, "reason": f"lint_error:{type(exc).__name__}"}
