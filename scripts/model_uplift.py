#!/usr/bin/env python3
"""Model uplift: what AIWorkHub adds to each model, measured on real past fixes.

Arms are those of docs/TOOL_BENEFIT_BENCHMARK.md: A0 = the bare model (``claude -p`` with
the built-in file tools only), A3 = full AIWorkHub (scripts/first_contact_canary.py
launching a card). Both arms start from the same tree: a new repository with ONE commit
made from ``git archive <base>``, so the later fix cannot be read from history. Both are
scored the same way: the hidden tests of the fix are copied over the delivered tree and the
task's ``test_argv`` is run; solved = exit 0.

Commands (details in docs/TOOL_BENEFIT_BENCHMARK.md):
  qualify TASK...   no provider: hidden tests must FAIL on the base and PASS on the fix.
  run ...           one unit = task x model x repeat x arm, in a seeded order; resumable.
  report DIR        JSON (DIR/report.json) plus a short text table.

Exit codes: 0 done, 2 bad arguments or a refusal named on stderr (qualify: a refused task).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import fnmatch
import hashlib
import json
import os
import random
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
import types
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Any, Callable

# Importing the product must not write __pycache__ into this checkout.
sys.dont_write_bytecode = True

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

# The canary owns room_base, remove_tree, _git and the card shape; this script reuses them.
# Always reached through the module attribute (``canary.room_base()``) so a test can patch it.
import first_contact_canary as canary  # noqa: E402
from aiworkhub.reviewer_eval import wilson_interval  # noqa: E402

Refused = canary.Refused
EXIT_OK, EXIT_REFUSED = canary.EXIT_OK, canary.EXIT_REFUSED

UNIT_SCHEMA = "aiworkhub.model_uplift.unit.v1"
REPORT_SCHEMA = "aiworkhub.model_uplift.report.v1"
ARMS = ("A0", "A3")
STATUSES = ("delivered", "not_delivered", "timeout", "failed", "contaminated")
MIN_PAIRS = 10
ROOMS_DIRNAME = "model_uplift"
UNITS_DIRNAME = "units"
CANARY_SCRIPT = Path(canary.__file__).resolve()
TASK_MAX_BYTES = 64 * 1024
ARTIFACT_MAX_BYTES = 8 * 1024 * 1024
MAX_STREAM_LINE = 16 * 1024 * 1024
MAX_LISTED = 50
# Scoring and qualification run the project's own tests; a hung test is a recorded failure.
TEST_TIMEOUT_SECONDS = 1800
KILL_WAIT_SECONDS = 30
# The canary enforces --deadline-seconds itself; the outer stop only reaps a hung canary.
A3_OUTER_GRACE_SECONDS = 600
A0_TOOLS = ("Read", "Edit", "Write", "Glob", "Grep", "Bash")
A0_FILE_TOOLS = ("Read", "Edit", "Write", "Glob", "Grep")
TOOL_ARTIFACT_PARTS = ("__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache")
HEADROOM_FRACTION = 0.25  # qualify leaves a quarter of the cores free for the interactive host
TASK_REQUIRED = (
    "id", "source", "fix_commit", "objective", "acceptance", "allowed_writes", "hidden_tests", "test_argv", "validation",
)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_REV = re.compile(r"[0-9a-fA-F]{7,64}")
_RUN_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}")
GIT_IDENT = (
    "-c", "user.name=model-uplift", "-c", "user.email=model-uplift@example.invalid",
    "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false",
)
RAW_BYTES_CONFIG = ("-c", "core.autocrlf=false", "-c", "core.eol=lf", "-c", "core.safecrlf=false")


class NotStarted(Refused):
    """An arm refused before it spent anything: the unit records cost 0."""


def rooms_base() -> Path:
    """Parent of every unit and qualify room: a sibling of the canary's own room base."""
    return canary.room_base().parent / ROOMS_DIRNAME


def _cause(exc: BaseException) -> str:
    text = str(getattr(exc, "stderr", None) or exc)
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    return f"{type(exc).__name__}:{line[:200]}"


def _git_out(args: list[str], cwd: Path) -> str:
    try:
        return canary._git(args, cwd=cwd).stdout.strip()
    except (subprocess.CalledProcessError, OSError) as exc:
        raise Refused("git_failed", f"{args[0] if args else ''}:{_cause(exc)}") from None


def _git_try(args: list[str], cwd: Path) -> str | None:
    """stdout of a git call that may legitimately fail; None when it did."""
    try:
        proc = canary._git(args, cwd=cwd, check=False)
    except OSError as exc:
        raise Refused("git_unavailable", _cause(exc)) from None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _write_json(path: Path, payload: Any) -> None:
    """Write via a sibling temp file and os.replace: a partial file never counts as written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{secrets.token_hex(4)}")
    try:
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def _read_json(path: Path, limit: int) -> Any:
    try:
        if path.stat().st_size > limit:
            raise ValueError("too_large")
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise Refused("json_unreadable", f"{path.name}:{type(exc).__name__}") from None


# --------------------------------------------------------------------------
# Task file
# --------------------------------------------------------------------------


def _safe_rel(value: Any, key: str) -> str:
    """A repository-relative POSIX path that cannot leave the tree or touch .git."""
    if not isinstance(value, str) or not value.strip():
        raise Refused("task_field_invalid", key)
    path = PurePosixPath(value)
    first = path.parts[0] if path.parts else ""
    unsafe = path.is_absolute() or "\\" in value or "\0" in value or ":" in first
    if unsafe or ".." in path.parts or ".git" in path.parts or value in (".", ""):
        raise Refused("task_path_unsafe", f"{key}:{value[:80]}")
    return value


def _str_list(task: dict[str, Any], key: str, *, safe: bool = False, minimum: int = 1) -> list[str]:
    value = task[key]
    if not isinstance(value, list) or len(value) < minimum:
        raise Refused("task_field_invalid", key)
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise Refused("task_field_invalid", key)
    return [_safe_rel(item, key) for item in value] if safe else list(value)


def validate_task(raw: Any) -> dict[str, Any]:
    """One task object -> a checked copy; any other shape is refused by name."""
    if not isinstance(raw, dict):
        raise Refused("task_not_object")
    unknown = sorted(set(raw) - set(TASK_REQUIRED))
    if unknown:
        raise Refused("task_unknown_keys", ",".join(unknown))
    missing = [key for key in TASK_REQUIRED if key not in raw]
    if missing:
        raise Refused("task_missing_keys", ",".join(missing))
    task = dict(raw)
    if not isinstance(task["id"], str) or not _ID.fullmatch(task["id"]):
        raise Refused("task_field_invalid", "id")
    for key in ("source", "objective"):
        if not isinstance(task[key], str) or not task[key].strip():
            raise Refused("task_field_invalid", key)
    if not isinstance(task["fix_commit"], str) or not _REV.fullmatch(task["fix_commit"]):
        raise Refused("task_field_invalid", "fix_commit")
    task["acceptance"] = _str_list(task, "acceptance")
    task["allowed_writes"] = _str_list(task, "allowed_writes", safe=True)
    task["hidden_tests"] = _str_list(task, "hidden_tests", safe=True)
    task["test_argv"] = _str_list(task, "test_argv")
    if not isinstance(task["validation"], str) or not task["validation"].strip():
        raise Refused("task_field_invalid", "validation")
    if not required_outputs(task):
        raise Refused("task_field_invalid", "allowed_writes:only_hidden_tests")
    return task


def load_task(path: Path) -> dict[str, Any]:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise Refused("task_unreadable", type(exc).__name__) from None
    if size > TASK_MAX_BYTES:
        raise Refused("task_too_large", f"{size}>{TASK_MAX_BYTES}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise Refused("task_not_json", type(exc).__name__) from None
    return validate_task(raw)


def required_outputs(task: dict[str, Any]) -> list[str]:
    """The allowed files the change has to touch: every one that is not a hidden test."""
    return [path for path in task["allowed_writes"] if path not in task["hidden_tests"]]


def contract(task: dict[str, Any]) -> dict[str, Any]:
    """What both arms are told: the A0 prompt and the A3 card are derived from this one dict."""
    return {
        "id": task["id"],
        "objective": task["objective"],
        "acceptance": list(task["acceptance"]),
        "allowed_writes": list(task["allowed_writes"]),
        "required_outputs": required_outputs(task),
        "validation": task["validation"],
    }


def build_prompt(spec: dict[str, Any]) -> str:
    lines = [
        "Fix the following problem in the repository in the current directory.",
        "Work only inside this directory.",
        "",
        "Objective:",
        spec["objective"],
        "",
        "Acceptance:",
        *[f"- {item}" for item in spec["acceptance"]],
        "",
        "You may change only these files:",
        *[f"- {item}" for item in spec["allowed_writes"]],
        "",
        "Your change must include these files:",
        *[f"- {item}" for item in spec["required_outputs"]],
        "",
        f"Check your work with: {spec['validation']}",
    ]
    return "\n".join(lines) + "\n"


def build_card(spec: dict[str, Any]) -> dict[str, Any]:
    """The aiworkhub_task_create fields of the A3 card (first_contact_canary CARD_REQUIRED_KEYS).

    A card with its own validation command is only accepted with a required output and a role
    for each command, so an empty ``required_outputs`` would refuse the whole arm.
    """
    return {
        "title": f"model_uplift {spec['id']}",
        "objective": spec["objective"],
        "acceptance": list(spec["acceptance"]),
        "allowed_writes": list(spec["allowed_writes"]),
        "required_outputs": list(spec["required_outputs"]),
        "validation": [spec["validation"]],
        "validation_roles": ["generic"],
    }


# --------------------------------------------------------------------------
# Processes and trees
# --------------------------------------------------------------------------


def _clean_env() -> dict[str, str]:
    """The calling manager's AIWorkHub and session variables never reach a child."""
    drop = tuple(canary.DROPPED_ENV_PREFIXES)
    route = set(canary.MANAGER_ROUTE_ENV_VARS)
    env = {k: v for k, v in os.environ.items() if not k.startswith(drop) and k not in route}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_command(
    argv: list[str],
    *,
    cwd: Path,
    timeout: float,
    log_path: Path,
    stdin_path: Path | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run argv (no shell) with output in a file; on the timeout the whole process tree is stopped."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    extra: dict[str, Any] = {} if os.name == "nt" else {"start_new_session": True}
    timed_out = False
    code: int | None = None
    with contextlib.ExitStack() as stack:
        log = stack.enter_context(log_path.open("wb"))
        stdin: Any = stack.enter_context(stdin_path.open("rb")) if stdin_path is not None else subprocess.DEVNULL
        try:
            with subprocess.Popen(
                argv, cwd=str(cwd), env=env, stdin=stdin, stdout=log, stderr=subprocess.STDOUT, **extra
            ) as proc:
                try:
                    code = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                finally:
                    if proc.poll() is None:
                        canary.mcp_stdio_smoke._signal_tree(proc, force=True)
                        with contextlib.suppress(subprocess.TimeoutExpired):
                            proc.wait(timeout=KILL_WAIT_SECONDS)
        except OSError as exc:
            return {"returncode": None, "timed_out": False, "start_error": type(exc).__name__}
    return {"returncode": None if timed_out else code, "timed_out": timed_out, "start_error": ""}


def _resolve_argv(argv: list[str]) -> list[str]:
    """``python`` in a task's test_argv means the interpreter running this script."""
    return [sys.executable, *argv[1:]] if argv and argv[0] in ("python", "python3") else list(argv)


def run_tests(task: dict[str, Any], tree: Path, log_path: Path) -> dict[str, Any]:
    return run_command(
        _resolve_argv(task["test_argv"]), cwd=tree, timeout=TEST_TIMEOUT_SECONDS, log_path=log_path, env=_clean_env()
    )


def _extract_tar(archive: Path, dest: Path) -> list[str]:
    """Write the regular files of a git archive; only files and directories are accepted.

    Written by hand (no extractall) so no chmod/utime happens; the executable bit is returned
    and applied through git, which makes the tree identical on every platform.
    """
    executable: list[str] = []
    try:
        with tarfile.open(archive, "r:") as tar:
            for member in tar:
                rel = PurePosixPath(member.name)
                if rel.is_absolute() or ".." in rel.parts or ".git" in rel.parts or ":" in (rel.parts[:1] or ("",))[0]:
                    raise Refused("archive_member_unsafe", member.name[:80])
                target = dest.joinpath(*rel.parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isreg():
                    source = tar.extractfile(member)
                    if source is None:
                        raise Refused("archive_member_unsupported", member.name[:80])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with source, target.open("wb") as handle:
                        shutil.copyfileobj(source, handle)
                    if member.mode & 0o111:
                        executable.append(rel.as_posix())
                else:
                    raise Refused("archive_member_unsupported", f"{member.type!r}:{member.name[:80]}")
    except (tarfile.TarError, OSError) as exc:
        raise Refused("archive_unreadable", _cause(exc)) from None
    return executable


def export_tree(
    source: str | Path, rev: str, dest: Path, *, work: Path, paths: list[str] | None = None
) -> list[str]:
    """``git archive <rev> [-- paths]`` written over ``dest``; returns the executable paths."""
    work.mkdir(parents=True, exist_ok=True)
    dest.mkdir(parents=True, exist_ok=True)
    src = Path(source)
    commit = _git_out(["rev-parse", "--verify", f"{rev}^{{commit}}"], src)
    objects = _git_out(["rev-parse", "--path-format=absolute", "--git-path", "objects"], src)
    object_format = _git_out(["rev-parse", "--show-object-format"], src)
    with tempfile.TemporaryDirectory(dir=work, prefix="export-", ignore_cleanup_errors=True) as tmp:
        # The start tree is verified against the base tree, so no byte may change on the way out:
        # neither by the user's core.autocrlf / core.eol nor by the project's own .gitattributes
        # (eol=crlf, export-ignore, export-subst). Only info/attributes outranks that file, and the
        # source repository is never written, so an empty repository borrowing its objects holds it.
        bare = Path(tmp) / "bare"
        _git_out(["init", "-q", "--bare", f"--object-format={object_format}", str(bare)], work)
        try:
            (bare / "objects" / "info").mkdir(parents=True, exist_ok=True)
            (bare / "objects" / "info" / "alternates").write_bytes(f"{objects}\n".encode("utf-8"))
            (bare / "info").mkdir(exist_ok=True)
            (bare / "info" / "attributes").write_bytes(
                b"* -text -eol -filter -ident -working-tree-encoding -export-ignore -export-subst\n"
            )
        except OSError as exc:
            raise Refused("git_failed", f"attributes:{_cause(exc)}") from None
        archive = Path(tmp) / "tree.tar"
        args = [*RAW_BYTES_CONFIG, "archive", "--format=tar", "-o", str(archive), commit]
        if paths:
            args += ["--", *paths]
        _git_out(args, bare)
        return _extract_tar(archive, dest)


def resolve_revs(task: dict[str, Any]) -> tuple[str, str]:
    """(fix commit, base commit): the base is the single parent of the fix."""
    source = Path(task["source"])
    if not source.is_dir():
        raise Refused("source_not_found", source.name)
    if _git_try(["rev-parse", "--git-dir"], source) is None:
        raise Refused("source_not_git", source.name)
    fix = _git_try(["rev-parse", "--verify", "--quiet", f"{task['fix_commit']}^{{commit}}"], source)
    if not fix:
        raise Refused("fix_commit_unknown", task["fix_commit"])
    parents = _git_out(["rev-list", "--parents", "-n", "1", fix], source).split()[1:]
    if not parents:
        raise Refused("fix_commit_is_root", fix)
    if len(parents) > 1:
        raise Refused("fix_commit_is_merge", fix)
    hub = canary.repository_state.HUB_DIRNAME
    if _git_try(["cat-file", "-e", f"{parents[0]}:{hub}"], source) is not None:
        # The AIWorkHub arm sets AIWorkHub up in a clean project; the bare arm must not see its files.
        raise Refused("base_carries_aiworkhub", parents[0])
    return fix, parents[0]


def hidden_blobs(task: dict[str, Any], fix: str, base: str) -> dict[str, str]:
    """Blob id of each hidden test in the fix; a test the fix did not change is not hidden."""
    source = Path(task["source"])
    blobs: dict[str, str] = {}
    for path in task["hidden_tests"]:
        blob = _git_try(["rev-parse", "--verify", "--quiet", f"{fix}:{path}"], source)
        if not blob or _git_try(["cat-file", "-t", blob], source) != "blob":
            raise Refused("hidden_test_missing_in_fix", path)
        if _git_try(["rev-parse", "--verify", "--quiet", f"{base}:{path}"], source) == blob:
            raise Refused("hidden_test_unchanged_by_fix", path)
        blobs[path] = blob
    return blobs


# --------------------------------------------------------------------------
# qualify
# --------------------------------------------------------------------------


def qualify_task(task: dict[str, Any]) -> None:
    """Return normally when the hidden tests fail on the base and pass on the fix; else raise Refused."""
    fix, base = resolve_revs(task)
    hidden_blobs(task, fix, base)
    source = Path(task["source"])
    for path in required_outputs(task):
        if _git_try(["diff", "--quiet", base, fix, "--", path], source) is not None:
            # The card names every such file as one the worker must change.
            raise Refused("allowed_file_unchanged_by_fix", path)
    run_dir = rooms_base() / f"qualify-{task['id']}-{secrets.token_hex(4)}"
    try:
        for label, rev in (("base", base), ("fix", fix)):
            tree = run_dir / label
            export_tree(source, rev, tree, work=run_dir / "tmp")
            export_tree(source, fix, tree, work=run_dir / "tmp", paths=task["hidden_tests"])
            outcome = run_tests(task, tree, run_dir / f"{label}.log")
            if outcome["start_error"]:
                raise Refused("test_command_not_started", outcome["start_error"])
            if outcome["timed_out"]:
                raise Refused("test_timeout", label)
            if label == "base" and outcome["returncode"] == 0:
                raise Refused("hidden_tests_pass_on_base")
            if label == "fix" and outcome["returncode"] != 0:
                raise Refused("hidden_tests_fail_on_fix", f"exit {outcome['returncode']}")
    finally:
        cleanup_error = canary.remove_tree(run_dir)
    if cleanup_error:
        raise Refused("room_cleanup_failed", cleanup_error)


def _qualify_path(path: str) -> dict[str, Any]:
    row: dict[str, Any] = {"path": path, "id": "", "accepted": False, "reason": ""}
    try:
        task = load_task(Path(path))
        row["id"] = task["id"]
        qualify_task(task)
        row["accepted"] = True
    except Refused as exc:
        row["reason"] = str(exc)
    return row


def _workers(items: int) -> int:
    """Core-derived worker count that leaves HEADROOM_FRACTION of the cores free."""
    usable = int((os.cpu_count() or 1) * (1.0 - HEADROOM_FRACTION))
    return max(1, min(items, usable))


def qualify_many(paths: list[str]) -> list[dict[str, Any]]:
    """Tasks are independent git and test work (IO bound): threads; map keeps the input order."""
    if not paths:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=_workers(len(paths))) as pool:
        return list(pool.map(_qualify_path, paths))


# --------------------------------------------------------------------------
# Start repository and scoring
# --------------------------------------------------------------------------


def build_start_repo(task: dict[str, Any], dest: Path, work: Path) -> dict[str, str]:
    """A new repository: ONE commit whose tree equals the base tree; refused if that cannot be shown."""
    fix, base = resolve_revs(task)
    blobs = hidden_blobs(task, fix, base)
    source = Path(task["source"])
    executable = export_tree(source, base, dest, work=work)
    _git_out(["init", "-q"], dest)
    _git_out(["symbolic-ref", "HEAD", "refs/heads/main"], dest)
    # Highest-precedence attributes: no text/eol/filter conversion may alter the committed bytes.
    info = dest / ".git" / "info"
    try:
        info.mkdir(parents=True, exist_ok=True)
        (info / "attributes").write_bytes(b"* -text -filter -ident\n")
    except OSError as exc:
        raise Refused("git_failed", f"attributes:{_cause(exc)}") from None
    _git_out([*GIT_IDENT, "add", "-A", "-f"], dest)
    for index in range(0, len(executable), 100):
        _git_out(["update-index", "--chmod=+x", "--", *executable[index:index + 100]], dest)
    _git_out([*GIT_IDENT, "commit", "-q", "--no-verify", "-m", "start tree"], dest)
    tree = _git_out(["rev-parse", "HEAD^{tree}"], dest)
    if tree != _git_out(["rev-parse", f"{base}^{{tree}}"], source):
        raise Refused("start_tree_differs_from_base", base)
    if _git_out(["rev-list", "--all", "--count"], dest) != "1":
        raise Refused("start_repo_not_one_commit")
    if _git_try(["cat-file", "-e", f"{fix}^{{commit}}"], dest) is not None:
        raise Refused("start_repo_reaches_fix_commit", fix)
    for path, blob in blobs.items():
        if _git_try(["cat-file", "-e", blob], dest) is not None:
            raise Refused("start_repo_holds_fixed_test", path)
    return {"commit": _git_out(["rev-parse", "HEAD"], dest), "tree": tree, "base": base, "fix": fix}


def make_room(ctx: Any) -> Path:
    """The A0 room: a clone of the unit's start repository (one commit, no fix)."""
    room = ctx.unit_dir / "room"
    clone = ["clone", "--no-hardlinks", "--quiet"]
    if sys.platform == "win32":
        clone += ["--config", "core.longpaths=true"]
    _git_out([*clone, "--", str(ctx.start_repo), str(room)], ctx.unit_dir)
    return room


def _is_tool_artifact(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return any(part in TOOL_ARTIFACT_PARTS for part in parts) or path.endswith(".pyc") or path == ".coverage"


def changed_paths(tree: Path, start_commit: str, accepted_commit: str | None = None) -> list[str]:
    """Files the model changed, tool caches left out.

    An accepted commit is the model's change by itself; the rest of that tree is AIWorkHub's own setup.
    """
    _git_out(["add", "-A"], tree)
    revs = [f"{accepted_commit}^", accepted_commit] if accepted_commit else ["--cached", start_commit]
    raw = canary._git(["diff", "--name-only", "-z", *revs], cwd=tree).stdout
    return sorted(name for name in raw.split("\0") if name and not _is_tool_artifact(name))


def outside_allowed(paths: list[str], allowed: list[str]) -> list[str]:
    def permitted(path: str) -> bool:
        for pattern in allowed:
            base = pattern.rstrip("/")
            if path == base or path.startswith(base + "/") or fnmatch.fnmatchcase(path, pattern):
                return True
        return False

    return [path for path in paths if not permitted(path)]


def score_tree(task: dict[str, Any], tree: Path, work: Path) -> dict[str, Any]:
    """Copy the hidden tests of the fix over the delivered tree and run test_argv; solved = exit 0.

    ``ran`` is False when the hidden tests never started: that is no verdict on the tree.
    """
    try:
        export_tree(task["source"], task["fix_commit"], tree, work=work, paths=task["hidden_tests"])
    except Refused as exc:
        return {"ran": False, "solved": False, "returncode": None, "reason": str(exc)}
    outcome = run_tests(task, tree, work / "score.log")
    reason = outcome["start_error"] and f"test_command_not_started:{outcome['start_error']}"
    reason = reason or ("test_timeout" if outcome["timed_out"] else "")
    ran = not outcome["start_error"]
    return {"ran": ran, "solved": outcome["returncode"] == 0, "returncode": outcome["returncode"], "reason": reason}


# --------------------------------------------------------------------------
# Arm A0: the bare model
# --------------------------------------------------------------------------


def claude_command() -> list[str]:
    exe = shutil.which("claude")
    if exe is None:
        raise NotStarted("claude_cli_not_found")
    return [exe]


def a0_argv(command: list[str], task: dict[str, Any], model: str, unit_budget: float) -> list[str]:
    """Isolation flags only: no MCP, no session, no permission bypass; Bash only for the visible command."""
    visible = task["validation"]
    allowed = [*A0_FILE_TOOLS, *([f"Bash({visible})"] if visible else [])]
    return [
        *command,
        "-p",
        "--safe-mode",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "dontAsk",
        "--disable-slash-commands",
        "--tools",
        ",".join(A0_TOOLS),
        "--model",
        model,
        "--max-budget-usd",
        f"{unit_budget:g}",
        "--allowedTools",
        *allowed,
    ]


def _outside_room(room_real: Path, value: str) -> bool:
    try:
        if value.startswith(("~", "/", "\\")) or Path(value).is_absolute():
            resolved = Path(os.path.realpath(os.path.expanduser(value)))
        else:
            resolved = Path(os.path.realpath(room_real / value))
        resolved.relative_to(room_real)
    except (ValueError, OSError):
        return True
    return False


def _tool_reasons(name: str, tool_input: Any, room_real: Path) -> list[str]:
    if name.startswith("mcp__"):
        return [f"mcp_tool:{name}"]
    reasons: list[str] = []
    if isinstance(tool_input, dict):
        keys = ["file_path", "path", "notebook_path"] + (["pattern"] if name == "Glob" else [])
        for key in keys:
            value = tool_input.get(key)
            if isinstance(value, str) and value and _outside_room(room_real, value):
                reasons.append(f"path_outside_room:{name}:{value[:80]}")
    return reasons


def parse_stream(path: Path, room: Path) -> dict[str, Any]:
    """Cost, tokens, tool calls and contamination of a ``claude -p`` stream-json log."""
    room_real = Path(os.path.realpath(room))
    reasons: list[str] = []
    calls: Counter[str] = Counter()
    result: dict[str, Any] | None = None
    with path.open("rb") as handle:
        while True:
            raw = handle.readline(MAX_STREAM_LINE + 1)
            if not raw:
                break
            if len(raw) > MAX_STREAM_LINE:
                reasons.append("stream_line_oversize")
                while raw and not raw.endswith(b"\n"):
                    raw = handle.readline(MAX_STREAM_LINE + 1)
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "system" and event.get("subtype") == "init":
                if event.get("mcp_servers"):
                    reasons.append("mcp_server_present")
                reasons += [f"mcp_tool_listed:{t}" for t in event.get("tools") or [] if isinstance(t, str) and t.startswith("mcp__")]
            elif kind == "assistant":
                message = event.get("message")
                for block in (message.get("content") if isinstance(message, dict) else None) or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        name = str(block.get("name") or "")
                        calls[name] += 1
                        reasons += _tool_reasons(name, block.get("input"), room_real)
            elif kind == "result":
                result = event
    cost = result.get("total_cost_usd") if result else None
    usage = result.get("usage") if result else None
    tokens = None
    if isinstance(usage, dict):
        tokens = {k: usage[k] for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens") if isinstance(usage.get(k), int)}
    return {
        "contamination": list(dict.fromkeys(reasons))[:MAX_LISTED],
        "cost_usd": float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
        "tokens": tokens or None,
        "tool_calls": dict(calls),
        "result": None if result is None else {"is_error": bool(result.get("is_error")), "subtype": str(result.get("subtype") or "")},
    }


def run_a0(ctx: Any) -> dict[str, Any]:
    command = claude_command()
    room = make_room(ctx)
    prompt = ctx.unit_dir / "prompt.txt"
    prompt.write_text(build_prompt(ctx.contract), encoding="utf-8")
    stream = ctx.unit_dir / "stream.jsonl"
    argv = a0_argv(command, ctx.task, ctx.model, ctx.unit_budget)
    started = time.monotonic()
    # The contract of this benchmark names a deadline per unit; it is the measurement boundary
    # (a timeout is a recorded unit), not a policy about how long a model may work.
    run = run_command(argv, cwd=room, timeout=ctx.deadline, log_path=stream, stdin_path=prompt, env=_clean_env())
    seconds = time.monotonic() - started
    if run["start_error"]:
        raise NotStarted("claude_cli_not_started", run["start_error"])
    parsed = parse_stream(stream, room)
    base = {
        "seconds": seconds, "cost_usd": parsed["cost_usd"], "tokens": parsed["tokens"], "tree": None,
        "contamination": parsed["contamination"], "tool_calls": parsed["tool_calls"],
    }
    if parsed["contamination"]:
        return {**base, "status": "contaminated", "reason": parsed["contamination"][0]}
    if run["timed_out"]:
        return {**base, "status": "timeout", "reason": "deadline_reached"}
    result = parsed["result"]
    if run["returncode"] != 0 or result is None or result["is_error"]:
        detail = "no_result_event" if result is None else (result["subtype"] or "result_error")
        return {**base, "status": "failed", "reason": f"claude_exit_{run['returncode']}:{detail}"}
    return {**base, "status": "delivered", "reason": "", "tree": room}


# --------------------------------------------------------------------------
# Arm A3: full AIWorkHub through the canary
# --------------------------------------------------------------------------


def a3_argv(ctx: Any, card_path: Path, artifact_path: Path) -> list[str]:
    return [
        sys.executable, str(CANARY_SCRIPT),
        "--source", str(ctx.start_repo),
        "--launch-card", str(card_path),
        "--runner", ctx.runner,
        "--adapter-id", ctx.adapter_id,
        "--model", ctx.model,
        "--deadline-seconds", str(ctx.deadline),
        "--keep",
        "--out", str(artifact_path),
    ]


def run_a3(ctx: Any) -> dict[str, Any]:
    card_path = ctx.unit_dir / "card.json"
    artifact_path = ctx.unit_dir / "canary.json"
    _write_json(card_path, build_card(ctx.contract))
    started = time.monotonic()
    run = run_command(
        a3_argv(ctx, card_path, artifact_path),
        cwd=CANARY_SCRIPT.parent,
        timeout=ctx.deadline + canary.CANCEL_MARGIN_SECONDS + A3_OUTER_GRACE_SECONDS,
        log_path=ctx.unit_dir / "canary.log",
        env=_clean_env(),
    )
    wall = time.monotonic() - started
    if run["start_error"]:
        raise NotStarted("canary_not_started", run["start_error"])
    if not artifact_path.is_file():
        lines = [line.strip() for line in (ctx.unit_dir / "canary.log").read_text("utf-8", "replace").splitlines()]
        refusal = next((line for line in reversed(lines) if line.startswith("refused: ")), "")
        if refusal:  # every canary refusal comes before its first step that spends anything
            raise NotStarted("canary_refused", refusal.removeprefix("refused: ")[:200])
        status = "timeout" if run["timed_out"] else "failed"
        last = next((line for line in reversed(lines) if line), "")[:200]
        reason = f"canary_artifact_missing:exit_{run['returncode']}:{last}".rstrip(":")
        return {"status": status, "reason": reason, "seconds": wall, "tree": None}
    artifact = _read_json(artifact_path, ARTIFACT_MAX_BYTES)
    outcome = artifact.get("outcome") if isinstance(artifact, dict) else None
    if not isinstance(outcome, dict):
        return {"status": "failed", "reason": "canary_artifact_without_outcome", "seconds": wall, "tree": None}
    run_id = str(artifact.get("run_id") or "")
    cleanup = [canary.room_base() / run_id] if _RUN_ID.fullmatch(run_id) else []
    elapsed = outcome.get("elapsed_seconds")
    known = [v for v in (elapsed.values() if isinstance(elapsed, dict) else []) if isinstance(v, (int, float))]
    cost = outcome.get("cost_usd")
    result: dict[str, Any] = {
        "decision": outcome.get("decision"),
        "accepted_commit": outcome.get("accepted_commit"),
        "cost_usd": float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
        "tokens": outcome.get("tokens"),
        # The canary's phases are consecutive, so their sum is the card's time.
        "seconds": sum(known) if known else wall,
        "cleanup": cleanup,
        "tree": None,
    }
    decision, commit = result["decision"], result["accepted_commit"]
    if decision is None and not run["timed_out"]:
        # No decision at all: the canary stopped at a step; its reason is the finding.
        steps = [step for step in artifact.get("steps") or [] if isinstance(step, dict)]
        broken = next((step for step in steps if step.get("state") == "fail"), {})
        if outcome.get("request_ids") == []:
            result["cost_usd"] = 0.0  # no worker was ever launched
        reason = f"no_decision:{broken.get('name') or 'unknown_step'}:{str(broken.get('reason') or '')[:400]}"
        return {**result, "status": "failed", "reason": reason.rstrip(":")}
    if decision == "accepted" and commit and cleanup:
        room = cleanup[0] / "repo"
        try:
            _git_out(["checkout", "-q", "-f", "--detach", str(commit)], room)
        except Refused:
            return {**result, "status": "failed", "reason": "delivered_tree_unavailable"}
        return {**result, "status": "delivered", "reason": "", "tree": room}
    if run["timed_out"] or decision == "deadline":
        return {**result, "status": "timeout", "reason": "deadline_reached"}
    reasons = ",".join(str(r) for r in outcome.get("decline_reasons") or [])[:200]
    return {**result, "status": "not_delivered", "reason": f"{decision}:{reasons}".rstrip(":")}


ARM_RUNNERS: dict[str, Callable[[Any], dict[str, Any]]] = {"A0": run_a0, "A3": run_a3}


# --------------------------------------------------------------------------
# Units
# --------------------------------------------------------------------------


def _slug(model: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]+", "-", model).strip("-")[:40] + "-" + hashlib.sha256(model.encode()).hexdigest()[:6]


def unit_id_of(task_id: str, model: str, repeat: int, arm: str) -> str:
    return f"{task_id}__{_slug(model)}__r{repeat}__{arm}"


def parse_models(values: list[str], default_runner: str | None) -> list[dict[str, str]]:
    """``MODEL`` or ``MODEL=RUNNER`` (comma separated or repeated); the runner defaults to --runner."""
    specs: list[dict[str, str]] = []
    for value in values:
        for part in value.split(","):
            if not part.strip():
                continue
            model, _, runner = part.partition("=")
            model, runner = model.strip(), runner.strip() or (default_runner or "")
            if not model:
                raise Refused("model_invalid", part)
            if not runner:
                raise Refused("runner_missing", model)
            if any(spec["model"] == model for spec in specs):
                raise Refused("model_duplicate", model)
            specs.append({"model": model, "runner": runner})
    if not specs:
        raise Refused("models_missing")
    return specs


def plan_units(tasks: list[dict[str, Any]], models: list[dict[str, str]], repeats: int, seed: int) -> list[dict[str, Any]]:
    """Every task x model x repeat x arm, in an order fixed by the seed alone."""
    units = [
        {
            "unit_id": unit_id_of(task["id"], spec["model"], repeat, arm),
            "task_id": task["id"], "model": spec["model"], "runner": spec["runner"], "repeat": repeat, "arm": arm,
        }
        for task in tasks
        for spec in models
        for repeat in range(1, repeats + 1)
        for arm in ARMS
    ]
    units.sort(key=lambda unit: unit["unit_id"])
    random.Random(seed).shuffle(units)
    return units


def unit_digest(task: dict[str, Any], unit: dict[str, Any], settings: dict[str, Any]) -> str:
    """Everything that decides what a unit measures; a changed input never reuses a stored result."""
    payload = {
        "schema": UNIT_SCHEMA, "task": task, "model": unit["model"], "runner": unit["runner"], "repeat": unit["repeat"],
        "arm": unit["arm"], "adapter_id": settings["adapter_id"], "unit_budget": settings["unit_budget"],
        "deadline": settings["deadline"],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _unit_path(out: Path, unit_id: str) -> Path:
    return out / UNITS_DIRNAME / f"{unit_id}.json"


def _validate_unit(record: Any, name: str) -> dict[str, Any]:
    ok = (
        isinstance(record, dict)
        and record.get("schema_id") == UNIT_SCHEMA
        and record.get("arm") in ARMS
        and record.get("status") in STATUSES
        and isinstance(record.get("unit_id"), str)
        and all(isinstance(record.get(key), str) for key in ("task_id", "model"))
        and isinstance(record.get("repeat"), int)
        and all(isinstance(record.get(key), bool) for key in ("solved", "contaminated"))
    )
    if not ok:
        raise Refused("unit_file_invalid", name)
    return record


def read_unit(path: Path) -> dict[str, Any]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise Refused("unit_file_unreadable", f"{path.name}:{type(exc).__name__}") from None
    return _validate_unit(record, path.name)


def load_units(out: Path) -> list[dict[str, Any]]:
    directory = Path(out) / UNITS_DIRNAME
    if not directory.is_dir():
        return []
    return [read_unit(path) for path in sorted(directory.glob("*.json"))]


def recorded_cost(out: Path, unit_budget: float) -> float:
    """Cost already recorded in OUT; an unknown cost counts as the unit budget (fail closed)."""
    total = 0.0
    for record in load_units(out):
        cost = record.get("cost_usd")
        total += float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else unit_budget
    return total


def _new_record(task: dict[str, Any], unit: dict[str, Any], settings: dict[str, Any], digest: str) -> dict[str, Any]:
    return {
        "schema_id": UNIT_SCHEMA, "unit_id": unit["unit_id"], "task_id": task["id"], "model": unit["model"],
        "runner": unit["runner"], "repeat": unit["repeat"], "arm": unit["arm"], "digest": digest,
        "status": "failed", "reason": "", "contaminated": False, "contamination": [],
        "delivered": False, "scored": False, "solved": False, "score": None,
        "decision": None, "accepted": False, "accepted_commit": None, "false_accept": False,
        "cost_usd": None, "tokens": None, "seconds": None, "tool_calls": None,
        "changed_paths": [], "outside_allowed_writes": [], "start_commit": "",
        "unit_budget_usd": settings["unit_budget"], "deadline_seconds": settings["deadline"], "cleanup_error": "",
    }


def _apply_result(record: dict[str, Any], task: dict[str, Any], result: dict[str, Any], ctx: Any) -> None:
    status = result.get("status")
    if status not in STATUSES:
        raise Refused("runner_status_unknown", str(status))
    record.update(
        status=status, reason=str(result.get("reason") or ""), contaminated=status == "contaminated",
        contamination=list(result.get("contamination") or []), delivered=status == "delivered",
        decision=result.get("decision"), accepted=result.get("decision") == "accepted",
        accepted_commit=result.get("accepted_commit"), cost_usd=result.get("cost_usd"), tokens=result.get("tokens"),
        seconds=result.get("seconds"), tool_calls=result.get("tool_calls"),
    )
    if status != "delivered":
        return
    tree = result.get("tree")
    if tree is None or not Path(tree).is_dir():
        raise Refused("delivered_tree_unavailable")
    tree = Path(tree)
    changed = changed_paths(tree, ctx.start_commit, record["accepted_commit"])
    record["changed_paths"] = changed[:MAX_LISTED]
    record["outside_allowed_writes"] = outside_allowed(changed, task["allowed_writes"])[:MAX_LISTED]
    score = score_tree(task, tree, ctx.unit_dir / "score")
    record.update(score=score, scored=True, solved=bool(score["solved"]))
    record["false_accept"] = bool(record["accepted"] and score["ran"] and not record["solved"])


def execute_unit(
    task: dict[str, Any], unit: dict[str, Any], settings: dict[str, Any], runner: Callable[[Any], dict[str, Any]], digest: str
) -> dict[str, Any]:
    """One unit end to end. A raise or a timeout is a recorded unit, never a missing one."""
    record = _new_record(task, unit, settings, digest)
    unit_dir = rooms_base() / f"u{secrets.token_hex(4)}"
    cleanup: list[Path] = [unit_dir]
    started = time.monotonic()
    try:
        unit_dir.mkdir(parents=True)
        start = build_start_repo(task, unit_dir / "start", unit_dir / "tmp")
        record["start_commit"] = start["commit"]
        ctx = types.SimpleNamespace(
            task=task, unit=unit, model=unit["model"], runner=unit["runner"], adapter_id=settings["adapter_id"],
            unit_budget=settings["unit_budget"], deadline=settings["deadline"], unit_dir=unit_dir,
            start_repo=unit_dir / "start", start_commit=start["commit"], contract=contract(task),
        )
        result = runner(ctx)
        cleanup.extend(Path(p) for p in result.get("cleanup") or [])
        _apply_result(record, task, result, ctx)
    except NotStarted as exc:
        record.update(status="failed", reason=str(exc), cost_usd=0.0)
    except Refused as exc:
        record.update(status="failed", reason=str(exc))
    except Exception as exc:  # noqa: BLE001 - an arm failure is a recorded unit that stays in the denominator
        record.update(status="failed", reason=_cause(exc))
    finally:
        errors = [error for error in (canary.remove_tree(path) for path in reversed(cleanup)) if error]
        record["cleanup_error"] = "; ".join(errors)[:400]
    record["wall_seconds"] = round(time.monotonic() - started, 3)
    return record


def run_plan(
    tasks: dict[str, dict[str, Any]],
    plan: list[dict[str, Any]],
    out: Path,
    settings: dict[str, Any],
    *,
    max_cost: float,
    dry_run: bool,
    runners: dict[str, Callable[[Any], dict[str, Any]]],
    say: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Run the plan in order. Sequential on purpose: --max-cost needs the cost of every earlier unit
    recorded before the next one starts, and the provider, not the CPU, bounds the wall time."""
    summary: dict[str, Any] = {"planned": len(plan), "ran": 0, "skipped": 0, "stopped": None, "remaining": 0}
    for index, unit in enumerate(plan, start=1):
        task = tasks[unit["task_id"]]
        digest = unit_digest(task, unit, settings)
        path = _unit_path(out, unit["unit_id"])
        finished = path.is_file() and read_unit(path).get("digest") == digest
        if finished:
            summary["skipped"] += 1
            say(f"{index}: {unit['unit_id']} skip (finished)")
            continue
        if dry_run:
            summary["remaining"] += 1
            say(f"{index}: {unit['unit_id']} would run")
            continue
        if recorded_cost(out, settings["unit_budget"]) >= max_cost:
            summary["stopped"] = "max_cost"
            summary["remaining"] = sum(1 for later in plan[index - 1:] if not _is_finished(tasks, later, out, settings))
            say(f"stop: recorded cost reached --max-cost {max_cost:g}; {summary['remaining']} unit(s) not started")
            break
        record = execute_unit(task, unit, settings, runners[unit["arm"]], digest)
        _write_json(path, record)
        summary["ran"] += 1
        say(f"{index}: {unit['unit_id']} {record['status']} solved={record['solved']} cost={record['cost_usd']}")
    return summary


def _is_finished(tasks: dict[str, dict[str, Any]], unit: dict[str, Any], out: Path, settings: dict[str, Any]) -> bool:
    path = _unit_path(out, unit["unit_id"])
    return path.is_file() and read_unit(path).get("digest") == unit_digest(tasks[unit["task_id"]], unit, settings)


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 6) if values else None


def _num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _arm_stats(units: list[dict[str, Any]]) -> dict[str, Any]:
    started = len(units)
    solved = sum(1 for u in units if u["solved"])
    costs = [float(u["cost_usd"]) for u in units if _num(u.get("cost_usd"))]
    times = [float(u["seconds"]) for u in units if _num(u.get("seconds"))]
    interval = wilson_interval(solved, started)
    return {
        "started": started, "solved": solved, "rate": round(solved / started, 6) if started else None,
        "wilson95": list(interval) if interval else None,
        "cost_median_usd": _median(costs), "cost_known": len(costs), "cost_unknown": started - len(costs),
        "seconds_median": _median(times), "seconds_known": len(times),
        "statuses": dict(sorted(Counter(u["status"] for u in units).items())),
    }


def _pairs(units: list[dict[str, Any]]) -> list[dict[str, dict[str, Any]]]:
    by_key: dict[tuple[str, int], dict[str, dict[str, Any]]] = {}
    for unit in units:
        by_key.setdefault((unit["task_id"], unit["repeat"]), {})[unit["arm"]] = unit
    return [by_key[key] for key in sorted(by_key) if len(by_key[key]) == len(ARMS)]


def _false_accepts(units: list[dict[str, Any]]) -> dict[str, int]:
    """Accepted A3 units the hidden tests refuted; an accept they never judged is ``unscored``."""
    accepted = [u for u in units if u["arm"] == "A3" and u["accepted"]]
    judged = [u for u in accepted if (u.get("score") or {}).get("ran")]
    return {
        "count": sum(1 for u in judged if not u["solved"]), "accepted": len(accepted),
        "unscored": len(accepted) - len(judged),
    }


def _fmt_false_accepts(row: dict[str, int]) -> str:
    unscored = f", {row['unscored']} not scored" if row["unscored"] else ""
    return f"{row['count']}/{row['accepted']} accepted{unscored}"


def build_report(units: list[dict[str, Any]]) -> dict[str, Any]:
    counted = [u for u in units if not u["contaminated"]]
    models: dict[str, Any] = {}
    pair_rates: dict[str, tuple[float, float]] = {}
    pair_counts: dict[str, int] = {}
    for model in sorted({u["model"] for u in units}):
        mine = [u for u in counted if u["model"] == model]
        by_arm = {arm: [u for u in mine if u["arm"] == arm] for arm in ARMS}
        pairs = _pairs(mine)
        pair_counts[model] = len(pairs)
        row: dict[str, Any] = {
            "arms": {arm: _arm_stats(by_arm[arm]) for arm in ARMS},
            "pairs": len(pairs),
            "false_accept": _false_accepts(mine),
            "outside_allowed_writes": sum(1 for u in mine if u.get("outside_allowed_writes")),
            "contaminated": [
                {"unit_id": u["unit_id"], "reasons": u.get("contamination") or []}
                for u in units if u["contaminated"] and u["model"] == model
            ],
        }
        if len(pairs) < MIN_PAIRS:
            row["uplift"] = {"status": "INSUFFICIENT", "pairs": len(pairs), "needed": MIN_PAIRS}
        else:
            a0 = sum(1 for p in pairs if p["A0"]["solved"])
            a3 = sum(1 for p in pairs if p["A3"]["solved"])
            n = len(pairs)
            pair_rates[model] = (a0 / n, a3 / n)
            row["uplift"] = {
                "status": "OK", "pairs": n, "a0_rate": round(a0 / n, 6), "a3_rate": round(a3 / n, 6),
                "value": round((a3 - a0) / n, 6),
                "a3_only": sum(1 for p in pairs if p["A3"]["solved"] and not p["A0"]["solved"]),
                "a0_only": sum(1 for p in pairs if p["A0"]["solved"] and not p["A3"]["solved"]),
            }
        models[model] = row
    if len(models) < 2 or any(n < MIN_PAIRS for n in pair_counts.values()):
        across: dict[str, Any] = {"status": "INSUFFICIENT", "pairs": pair_counts, "needed": MIN_PAIRS, "models": len(models)}
    else:
        spread0 = max(r[0] for r in pair_rates.values()) - min(r[0] for r in pair_rates.values())
        spread3 = max(r[1] for r in pair_rates.values()) - min(r[1] for r in pair_rates.values())
        across = {
            "status": "OK", "pairs": pair_counts, "spread_a0": round(spread0, 6), "spread_a3": round(spread3, 6),
            "leveling": round(spread0 - spread3, 6),
        }
    return {
        "schema_id": REPORT_SCHEMA,
        "units": len(units),
        "counted": len(counted),
        # Zero units, or one unsolved unit, never reads as a ceiling.
        "ceiling": bool(counted) and all(u["solved"] for u in counted),
        "models": models,
        "across_models": across,
        "false_accept": _false_accepts(counted),
        "contaminated": [
            {"unit_id": u["unit_id"], "model": u["model"], "reasons": u.get("contamination") or []}
            for u in units if u["contaminated"]
        ],
    }


def _fmt(value: Any, digits: int = 3) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def render_report(report: dict[str, Any]) -> str:
    lines = [f"units {report['units']}  counted {report['counted']}  contaminated {len(report['contaminated'])}"]
    lines.append(f"{'model':<28} {'arm':<4} {'solved':>9} {'rate':>6} {'wilson95':>13} {'med$':>8} {'med s':>8}")
    for model, row in report["models"].items():
        for arm in ARMS:
            stats = row["arms"][arm]
            wilson = "-" if stats["wilson95"] is None else f"{stats['wilson95'][0]:.2f}-{stats['wilson95'][1]:.2f}"
            lines.append(
                f"{model[:28]:<28} {arm:<4} {stats['solved']:>4}/{stats['started']:<4} {_fmt(stats['rate'], 2):>6} "
                f"{wilson:>13} {_fmt(stats['cost_median_usd']):>8} {_fmt(stats['seconds_median'], 1):>8}"
            )
        uplift = row["uplift"]
        if uplift["status"] == "OK":
            lines.append(f"  uplift {uplift['value']:+.3f} over {uplift['pairs']} pairs (A3 only {uplift['a3_only']}, A0 only {uplift['a0_only']})")
        else:
            lines.append(f"  uplift INSUFFICIENT: {uplift['pairs']} complete pairs, {uplift['needed']} needed")
        lines.append(f"  false accept {_fmt_false_accepts(row['false_accept'])}")
    across = report["across_models"]
    if across["status"] == "OK":
        lines.append(f"spread A0 {across['spread_a0']:.3f}  spread A3 {across['spread_a3']:.3f}  leveling {across['leveling']:+.3f}")
    else:
        lines.append(f"spread/leveling INSUFFICIENT: pairs per model {across['pairs']}, {across['needed']} needed each, 2+ models")
    lines.append(f"false accept (all models) {_fmt_false_accepts(report['false_accept'])}")
    for item in report["contaminated"]:
        lines.append(f"contaminated {item['unit_id']}: {', '.join(item['reasons']) or 'unnamed'}")
    if report["ceiling"]:
        lines.append("ceiling: every counted unit is solved; the tasks cannot separate the arms")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def _positive(args: argparse.Namespace) -> None:
    for name, kind in (("max_cost", float), ("unit_budget", float), ("deadline_seconds", int), ("repeats", int)):
        value = getattr(args, name)
        if isinstance(value, bool) or not isinstance(value, kind) or not value > 0 or value != value:
            raise Refused(f"{name}_invalid", str(value))


def cmd_qualify(args: argparse.Namespace) -> int:
    rows = qualify_many(list(args.tasks))
    for row in rows:
        if row["accepted"]:
            print(f"accepted: {row['id']} ({row['path']})")
        else:
            print(f"refused: {row['path']}: {row['reason']}")
    return EXIT_REFUSED if any(not row["accepted"] for row in rows) else EXIT_OK


def cmd_run(args: argparse.Namespace) -> int:
    _positive(args)
    tasks: dict[str, dict[str, Any]] = {}
    for path in args.tasks:
        task = load_task(Path(path))
        if task["id"] in tasks:
            raise Refused("task_id_duplicate", task["id"])
        tasks[task["id"]] = task
    models = parse_models(list(args.models), args.runner)
    plan = plan_units(list(tasks.values()), models, args.repeats, args.seed)
    settings = {"adapter_id": args.adapter_id, "unit_budget": args.unit_budget, "deadline": args.deadline_seconds}
    out = Path(args.out)
    summary = run_plan(
        tasks, plan, out, settings, max_cost=args.max_cost, dry_run=args.dry_run, runners=ARM_RUNNERS
    )
    print(json.dumps(summary, sort_keys=True))
    return EXIT_OK


def cmd_report(args: argparse.Namespace) -> int:
    units = load_units(Path(args.dir))
    if not units:
        raise Refused("no_units_recorded", str(args.dir))
    report = build_report(units)
    _write_json(Path(args.dir) / "report.json", report)
    sys.stdout.write(render_report(report))
    return EXIT_OK


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="model_uplift", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    qualify = sub.add_parser("qualify", help="hidden tests must fail on the base and pass on the fix")
    qualify.add_argument("tasks", nargs="+", metavar="TASK")
    run = sub.add_parser("run", help="run units (spends provider tokens unless --dry-run)")
    run.add_argument("--tasks", nargs="+", required=True, metavar="TASK")
    run.add_argument("--models", nargs="+", required=True, metavar="MODEL[=RUNNER]")
    run.add_argument("--repeats", type=int, default=1)
    run.add_argument("--seed", type=int, default=0)
    run.add_argument("--max-cost", type=float, required=True, dest="max_cost", help="stop starting units at this recorded cost (USD)")
    run.add_argument("--unit-budget", type=float, required=True, dest="unit_budget", help="A0 --max-budget-usd; the cost of an unknown unit")
    run.add_argument("--deadline-seconds", type=int, required=True, dest="deadline_seconds")
    run.add_argument("--out", required=True)
    run.add_argument("--runner", help="A3 worker runner for models given without =RUNNER")
    run.add_argument("--adapter-id", default="claude_cli", dest="adapter_id")
    run.add_argument("--dry-run", action="store_true", dest="dry_run", help="print the plan and start nothing")
    report = sub.add_parser("report", help="JSON (DIR/report.json) plus a text table")
    report.add_argument("dir", metavar="DIR")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parse_args(argv)
    except SystemExit as exc:  # argparse: bad arguments are exit 2, --help is 0
        return exc.code if isinstance(exc.code, int) else EXIT_REFUSED
    try:
        return {"qualify": cmd_qualify, "run": cmd_run, "report": cmd_report}[args.command](args)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
