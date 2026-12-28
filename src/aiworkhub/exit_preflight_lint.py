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
The declared lint/typecheck step runs the repo's applicable lint and typecheck
commands through the same lane.
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

LINT_RUFF_CLASS = "lint_ruff"
LINT_DIFF_CHECK_CLASS = "lint_diff_check"
LINT_DECLARED_CLASS = "lint_declared_check"
LINT_FAILURE_CLASSES: tuple[str, ...] = (
    LINT_RUFF_CLASS,
    LINT_DIFF_CHECK_CLASS,
    LINT_DECLARED_CLASS,
)

MAX_LINT_FINDINGS = 20
MAX_LINT_MESSAGE_CHARS = 200
MAX_LINT_PATHS = 64
MAX_LINT_UNTRACKED_RUNS = 16
MAX_LINT_OUTPUT_BYTES = 1 << 20
LINT_TIMEOUT_SECONDS = 120
# Distinct receipt slots so a lint log never shares a file with a declared row.
_SLOT_RUFF, _SLOT_UNTRACKED, _SLOT_TRACKED, _SLOT_NO_INDEX = 9001, 9002, 9003, 9004
_SLOT_DECLARED = 9005

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
_DIFF_CHECK_LINE_RE = re.compile(r"^(?P<path>.+?):(?P<line>\d+): (?P<message>\S.*)$")


class _Unchecked(Exception):
    """A check that could not run; carries the reason for the meta dict."""


def _clip(text: Any) -> str:
    return " ".join(str(text).split())[:MAX_LINT_MESSAGE_CHARS]


def _run(
    ctx: Any,
    workspace: Any,
    command: str,
    slot: int,
    digest: str,
    timeout: int | None = None,
    force: bool = True,
) -> tuple[int, str]:
    """Run one command through the validation runner; return (returncode, output).

    ``timeout`` bounds this one command; ``None`` keeps LINT_TIMEOUT_SECONDS.
    """

    from . import worker_ai_tools_mcp as tools

    seconds = LINT_TIMEOUT_SECONDS if timeout is None else timeout
    run_dir = tools._validation_run_dir(ctx, getattr(workspace, "repo", None))
    if getattr(ctx, "contained_worker", None):
        # An AppContainer worker's server runs on the host and never executes
        # candidate code itself: the one command goes to the contained lane.
        with tools._contained_validation_workspace(ctx, workspace) as lane_workspace:
            blocker = tools._contained_validation_blocker(ctx, lane_workspace)
            if blocker:
                raise _Unchecked(_clip(blocker))
            [receipt] = tools._run_contained_validations(
                ctx,
                workspace=lane_workspace,
                commands=[command],
                selected=[0],
                candidate_digest=digest,
                run_dir=run_dir,
                force=force,
                timeout_seconds=seconds,
            )
    else:
        receipt = tools._run_one_validation(
            ctx,
            workspace=workspace,
            command=command,
            index=slot,
            candidate_digest=digest,
            run_dir=run_dir,
            force=force,
            timeout_seconds=seconds,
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


LINT_DECLARED_TIMEOUT_CAP_SECONDS = 300
MAX_DECLARED_FALLBACK_LINES = 5
_DECLARED_KINDS = ("lint", "typecheck")
_RUFF_HEAD = ("{python}", "-m", "ruff", "check")


def _declared(
    ctx: Any, workspace: Any, root: Path, changed_paths: Sequence[Any], digest: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run the repo's declared lint/typecheck checks that apply to the changed paths.

    The policy is the canonical repo's, unless the changed paths include the repo
    config itself (the rule ``run_review_ready_quality_gate`` uses).  Test and
    build kinds never run here, and a ``{python} -m ruff check`` entry is the ruff
    step's job.  Applicability sees every changed path, deleted ones included.
    Returns ``(findings, meta)``: a malformed config or a check that cannot run is
    ``checked: False`` with its reason and never a finding.
    """

    from . import quality_evidence as qe
    from .task_templates import COMMAND_PYTHON

    paths = sorted({str(path).strip().replace("\\", "/") for path in changed_paths} - {""})
    if not paths:
        return [], {"checked": True, "reason": "no_applicable_changed_files"}
    policy_root = (
        root
        if any(posixpath.normpath(path) == qe.CONFIG_RELATIVE_PATH for path in paths)
        else Path(workspace.repo)
    )
    try:
        config = qe.load_repo_config(policy_root)
    except qe.MalformedConfigError as exc:
        return [], {"checked": False, "reason": _clip(f"malformed_config:{exc}")}
    selected: list[dict[str, Any]] = []
    for entry in config.get("checks", []):
        command = tuple(str(part) for part in entry.get("command", ()))
        if entry.get("kind") not in _DECLARED_KINDS or command[:4] == _RUFF_HEAD:
            continue
        applies, _skip_reason = qe._declared_check_applicability(
            entry, changed_paths=tuple(paths), effective_risk_tier=qe.RISK_HIGH
        )
        if applies:
            selected.append(entry)
    if not selected:
        return [], {"checked": True, "reason": "no_applicable_declared_checks"}
    findings: list[dict[str, Any]] = []
    ran: list[str] = []
    unchecked: dict[str, str] = {}
    for entry in selected:
        check_id = str(entry.get("id"))
        argv = [COMMAND_PYTHON if part == "{python}" else part for part in entry["command"]]
        command_text = shlex.join(str(part) for part in argv)
        declared_timeout = entry.get("timeout_seconds")
        seconds = min(
            declared_timeout
            if isinstance(declared_timeout, int) and not isinstance(declared_timeout, bool)
            else LINT_TIMEOUT_SECONDS,
            LINT_DECLARED_TIMEOUT_CAP_SECONDS,
        )
        try:
            returncode, text = _run(
                ctx, workspace, command_text, _SLOT_DECLARED, digest,
                timeout=seconds, force=False,
            )
        except _Unchecked as exc:
            unchecked[check_id] = str(exc)
            continue
        ran.append(check_id)
        if returncode == 0:
            continue
        if "No module named" in text:  # the declared tool is not installed here
            unchecked[check_id] = "tool_unavailable"
            continue
        lines = qe._failure_violation_lines(f"stdout:\n{text}")
        if not lines:
            tail = [line for line in text.splitlines() if line.strip()]
            lines = tail[-MAX_DECLARED_FALLBACK_LINES:] or [f"exit {returncode}"]
        for line in lines:
            findings.append({
                "failure_class": LINT_DECLARED_CLASS,
                "check_id": check_id,
                "message": _clip(line),
                "action": _clip(
                    f"fix declared check {check_id} ({command_text}); the accept gate "
                    "runs that declared command on the whole candidate"
                ),
            })
    reason = "; ".join(f"{key}:{value}" for key, value in sorted(unchecked.items())) or "ok"
    return findings, {"checked": not unchecked, "reason": reason, "checks": ran}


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
        contained = getattr(ctx_like, "contained_worker", None)
        if contained:
            from . import worker_workspace as _backends

            # Only an AppContainer worker with a bound adapter has a lint lane.
            if contained != _backends.WINDOWS_APPCONTAINER_BACKEND or not getattr(
                ctx_like, "contained_worker_adapter", None
            ):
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
        declared_rows, declared_meta = _declared(ctx_like, workspace, root, changed_paths, digest)
        findings.extend(declared_rows)
        meta["declared"] = declared_meta
        if not declared_meta["checked"]:
            unchecked["declared"] = str(declared_meta["reason"])
        meta["findings_total"] = len(findings)
        meta["truncated"] = len(findings) > MAX_LINT_FINDINGS
        meta["checked"] = not unchecked
        meta["reason"] = "; ".join(f"{k}:{v}" for k, v in sorted(unchecked.items())) or "ok"
        return findings[:MAX_LINT_FINDINGS], meta
    except Exception as exc:  # noqa: BLE001 -- advisory rehearsal: never raise, never block
        return [], {"checked": False, "reason": f"lint_error:{type(exc).__name__}"}


OS_BOUNDARY_CLASS = "os_dependency_boundary"
MANIFEST_RELATIVE = ".aiworkhub/config/development_rules.json"
MAX_MANIFEST_BYTES = 4 << 20
MAX_OS_BOUNDARY_SOURCE_BYTES = 4 << 20


def _boundary_manifest(workspace: Any) -> tuple[Any, str | None]:
    """``(manifest_or_None, parse_error_or_None)``: the worktree's file, else the canonical one.

    A workspace manifest that exists but does not parse is reported, never
    replaced by the canonical copy: the worker's own edit is what broke it.
    """

    from .development_rules import parse_manifest_bytes

    repo = getattr(workspace, "repo", None)
    bases = [(Path(workspace.path), True)] + ([(Path(repo), False)] if repo else [])
    for base, is_workspace in bases:
        candidate = base / MANIFEST_RELATIVE
        if candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            with open(candidate, "rb") as handle:
                raw = handle.read(MAX_MANIFEST_BYTES + 1)
            if len(raw) > MAX_MANIFEST_BYTES:
                raise ValueError("manifest_too_large")
            return parse_manifest_bytes(raw), None
        except Exception as exc:  # noqa: BLE001 -- reported, not raised
            if is_workspace:
                return None, _clip(f"{type(exc).__name__}: {exc}")
            raise _Unchecked("canonical_manifest_unreadable") from exc
    raise _Unchecked("manifest_not_found")


def os_boundary_findings(
    ctx_like: Any, changed_paths: Sequence[Any] | None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Rehearse the OS-dependency boundary ratchet on the changed files (NF-2026-02689).

    Same counting as ``scripts/check_os_dependency_boundary.py`` (one shared
    ``os_dependency_scan.file_counts``), applied to the WORKSPACE bytes of each
    changed ``.py`` file under the declared scan root.  In-process, so it also
    runs for contained workers.  Never raises.
    """

    meta: dict[str, Any] = {"checked": False, "reason": "not_run"}
    try:
        from . import worker_ai_tools_mcp as tools
        from . import worker_workspace
        from .os_dependency_scan import file_counts

        packet = tools._contract_packet(ctx_like)
        workspace = tools._packet_workspace(ctx_like, packet)
        root = Path(workspace.path)
        try:
            manifest, parse_error = _boundary_manifest(workspace)
        except _Unchecked as exc:
            return [], {"checked": False, "reason": str(exc)}
        if manifest is None:
            return [{
                "failure_class": OS_BOUNDARY_CLASS,
                "path": MANIFEST_RELATIVE,
                "message": f"manifest does not parse: {parse_error}",
                "action": (
                    "fix the manifest; a baseline entry added without updating the "
                    "measurement totals does not parse and the accept gate rejects it"
                ),
            }], {"checked": True, "reason": "workspace_manifest_unparseable"}
        boundary = manifest.os_dependency_boundary
        if boundary is None:
            return [], {"checked": True, "reason": "no_boundary_declared"}
        if changed_paths is None:
            changed_paths = worker_workspace.changed_paths(workspace)
        prefix = boundary.scan_root.rstrip("/") + "/"
        sanctioned = set(boundary.sanctioned_modules)
        baseline = {(entry.path, entry.pattern): entry.count for entry in boundary.baseline}
        files = [
            path for path in _existing(root, changed_paths)
            if path.endswith(".py") and path.startswith(prefix) and path not in sanctioned
        ]
        facade = ", ".join(sorted(sanctioned))
        findings: list[dict[str, Any]] = []
        unchecked: dict[str, str] = {}
        for path in files[:MAX_LINT_PATHS]:
            try:
                target = root.joinpath(*path.split("/"))
                if target.is_symlink():
                    raise ValueError("symlink")
                with open(target, "rb") as handle:
                    raw = handle.read(MAX_OS_BOUNDARY_SOURCE_BYTES + 1)
                if len(raw) > MAX_OS_BOUNDARY_SOURCE_BYTES:
                    raise ValueError("source_too_large")
                # Universal newlines, as the ratchet's read_text decodes the same file.
                text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
                counts = file_counts(text, path)
            except (OSError, ValueError) as exc:  # UnicodeDecodeError is a ValueError
                unchecked[path] = _clip(exc)
                continue
            for identity, count in sorted(counts.items()):
                allowed = baseline.get((path, identity))
                if allowed is None:
                    message = f"new violation identity {path}:{identity}={count}"
                    action = (
                        f"route it through a sanctioned module ({facade}) "
                        "instead of adding a baseline entry"
                    )
                elif count > allowed:
                    message = f"violation growth {path}:{identity} {allowed}->{count}"
                    action = f"route the new call through a sanctioned module ({facade})"
                else:
                    continue
                findings.append({
                    "failure_class": OS_BOUNDARY_CLASS,
                    "path": path,
                    "identity": identity,
                    "message": _clip(message),
                    "action": action,
                })
        meta = {
            "checked": not unchecked,
            "reason": "ok" if not unchecked else "unreadable_paths",
            "changed_files": len(files),
            "findings_total": len(findings),
            "truncated": len(findings) > MAX_LINT_FINDINGS or len(files) > MAX_LINT_PATHS,
        }
        if unchecked:
            meta["unchecked_paths"] = unchecked
        return findings[:MAX_LINT_FINDINGS], meta
    except Exception as exc:  # noqa: BLE001 -- advisory rehearsal: never raise, never block
        return [], {"checked": False, "reason": f"os_boundary_error:{type(exc).__name__}"}
