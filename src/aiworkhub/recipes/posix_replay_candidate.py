"""Replay a sealed candidate and/or a patch on Linux (WSL) and locally.

``posix_replay`` tests one committed ref. A manager who reviews a candidate or
prepares a small correction needs the same suite on a tree that is NOT a
commit: HEAD, plus canonical's uncommitted delta, plus the candidate's sealed
files, plus a patch. This module builds that tree and runs the sides.

* ``candidate``: a ``review_ready`` request id. ``host_job._sealed_candidate``
  resolves and hash-checks it and ``host_job._compose_candidate`` lays
  canonical's uncommitted delta and the sealed files over the extracted
  archive (both are reused, not copied). The ref must be ``HEAD``.
* ``patch``: a repository-relative file under ``.scratch/`` or
  ``.aiworkhub/runtime/``, applied with ``git apply`` after the candidate.
* ``where``: ``posix`` (WSL on Windows, the tree itself on a POSIX host),
  ``local`` (this host's interpreter, ``PYTHONPATH=src``) or ``both``.

Everything is composed in the request's own temporary tree; the repository and
the candidate worktree are only read. The caller (``posix_replay.replay``)
removes the temporary directory on every outcome. Every subprocess is an argv
list; nothing here uses a shell.

This module imports ``posix_replay``; ``posix_replay`` imports it lazily, only
when a new parameter is used, so the default path stays stdlib-only.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator

from ..platform_io import is_windows
from . import _common
from . import posix_replay as pr

WHERE_POSIX = "posix"
WHERE_LOCAL = "local"
WHERE_BOTH = "both"
WHERE_VALUES = (WHERE_POSIX, WHERE_LOCAL, WHERE_BOTH)
HEAD_REF = "HEAD"
PATCH_ROOTS = (PurePosixPath(".scratch"), PurePosixPath(".aiworkhub/runtime"))
MAX_PATCH_BYTES = 8_000_000
MAX_PATCH_PATHS = 5000
_REPO_ENV = ("AIWORKHUB_REPO_ROOT", "AIWORKHUB_REPO")
_NUMSTAT = re.compile(rb"^(?:\d+|-)\t(?:\d+|-)\t(.*)$", re.DOTALL)
_IDENTITY_KEYS = ("request_id", "task_id", "candidate_sha256")


@dataclass(frozen=True)
class Plan:
    """What the caller asked for, validated and resolved before any tree exists."""

    where: str
    sealed: dict[str, Any] | None = None
    patch_file: Path | None = None
    patch_rel: str | None = None


# ---------------------------------------------------------------------------
# Validation and resolution (everything here runs before a temp tree exists)
# ---------------------------------------------------------------------------


def _parse_candidate(raw: str) -> str | None:
    if pr._is_blank(raw):
        return None
    value = raw.strip().lower()
    if not _common.is_request_id(value):
        raise pr.Refusal("error", "invalid_candidate", raw.strip()[:80])
    return value


def _refusal(exc: Exception) -> pr.Refusal:
    """A host_job error as a stable refusal: the cause is the reason."""
    text = str(exc)
    if text.startswith("host_job_"):
        text = text[len("host_job_") :]
    head, _, rest = text.partition(":")
    if head == "candidate_refused" and rest:
        return pr.Refusal("error", rest.split(":", 1)[0][:80], text[:400])
    return pr.Refusal("error", head[:80] or "candidate_refused", rest[:400])


@contextlib.contextmanager
def _repo_bound(root: Path) -> Iterator[None]:
    """Bind ``core.repo_root()`` to ``root`` for the resolver, then restore.

    Both variables are set: setting only one can disagree with an inherited
    value (``repo_root_env_mismatch``), and neither may be left to cwd or to
    implicit routing, which could name a different repository.
    """
    saved = {name: os.environ.get(name) for name in _REPO_ENV}
    for name in _REPO_ENV:
        os.environ[name] = str(root)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@contextlib.contextmanager
def _no_retention_sweep() -> Iterator[None]:
    """``default_manager()`` schedules a repository sweep; a read-only replay must not."""
    from .. import storage_retention

    flag = getattr(storage_retention, "_JANITOR_ACTIVE", None)
    if flag is None:
        yield
        return
    previous = getattr(flag, "active", False)
    flag.active = True
    try:
        yield
    finally:
        flag.active = previous


def _resolve_sealed(root: Path, request_id: str) -> dict[str, Any]:
    from .. import host_job

    try:
        with _repo_bound(root), _no_retention_sweep():
            return host_job._sealed_candidate(root, request_id)
    except host_job.HostJobError as exc:
        raise _refusal(exc) from exc
    except Exception as exc:  # noqa: BLE001 - a named refusal, never a pass
        detail = f"{type(exc).__name__}: {exc}"[:400]
        raise pr.Refusal("error", "candidate_resolver_failed", detail) from exc


def _resolve_patch(root: Path, raw: str) -> tuple[Path | None, str | None]:
    if pr._is_blank(raw):
        return None, None
    value = raw.strip()
    text = value.replace("\\", "/")
    pure = PurePosixPath(text)
    inside = any(
        len(pure.parts) > len(prefix.parts) and pure.parts[: len(prefix.parts)] == prefix.parts
        for prefix in PATCH_ROOTS
    )
    if pure.is_absolute() or ":" in text or ".." in pure.parts or not inside:
        raise pr.Refusal("error", "patch_path_not_allowed", value[:200])
    base = root.resolve()
    target = (base / pure).resolve()
    if not any((base / prefix).resolve() in target.parents for prefix in PATCH_ROOTS):
        raise pr.Refusal("error", "patch_path_not_allowed", value[:200])
    if not target.is_file():
        raise pr.Refusal("error", "patch_not_found", pure.as_posix()[:200])
    size = target.stat().st_size
    if size > MAX_PATCH_BYTES:
        raise pr.Refusal("error", "patch_too_large", f"{size}>{MAX_PATCH_BYTES}")
    return target, pure.as_posix()


def prepare(ref: str, candidate_raw: str, patch_raw: str, where_raw: str, root: Path) -> Plan:
    """Validate and resolve the new parameters; refuses by name, starts no test."""
    where = where_raw.strip()
    if where not in WHERE_VALUES:
        raise pr.Refusal("error", "invalid_where", where[:80])
    candidate = _parse_candidate(candidate_raw)
    if candidate is not None and ref.strip() != HEAD_REF:
        raise pr.Refusal("error", "candidate_requires_head_ref", ref[:80])
    patch_file, patch_rel = _resolve_patch(root, patch_raw)
    sealed = _resolve_sealed(root.resolve(), candidate) if candidate is not None else None
    return Plan(where, sealed, patch_file, patch_rel)


# ---------------------------------------------------------------------------
# Composition
# ---------------------------------------------------------------------------


def _safe_relative(name: str) -> str:
    pure = PurePosixPath(name.replace("\\", "/"))
    if not pure.parts or pure.is_absolute() or ".." in pure.parts or ":" in pure.parts[0]:
        raise pr.Refusal("error", "patch_path_unsafe", name[:200])
    return pure.as_posix()


def _patch_paths(tree: Path, patch_file: Path) -> set[str]:
    """Every path the patch adds, changes, removes or renames (``numstat -z``)."""
    argv = ["git", "-C", str(tree), "apply", "--numstat", "-z", str(patch_file)]
    try:
        done = subprocess.run(
            argv, capture_output=True, timeout=pr.GIT_TIMEOUT_SECONDS, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise pr.Refusal("error", "git_unavailable", str(exc)[:400]) from exc
    if done.returncode != 0:
        raise pr.Refusal("error", "patch_does_not_apply", pr._decode(done.stderr)[-400:])
    tokens = done.stdout.split(b"\0")
    found: set[str] = set()
    index = 0
    while index < len(tokens):
        match = _NUMSTAT.match(tokens[index])
        index += 1
        if match is None:
            continue
        name = match.group(1)
        if name:
            names = [name]
        else:  # a rename or copy lists old and new as the next two fields
            names = tokens[index : index + 2]
            index += 2
        for raw in names:
            found.add(_safe_relative(raw.decode("utf-8", "replace")))
        if len(found) > MAX_PATCH_PATHS:
            raise pr.Refusal("error", "patch_too_many_paths", f">{MAX_PATCH_PATHS}")
    if not found:
        raise pr.Refusal("error", "patch_empty", "the patch names no path")
    return found


def apply_patch(tree: Path, patch_file: Path) -> set[str]:
    """``git apply`` of ``patch_file`` in ``tree``; the paths it touched.

    The patch's own bytes are written: a host-level ``core.autocrlf`` or
    ``core.eol`` must not turn an added or changed file into CRLF, or the
    tree (and the archive built from it) would differ between hosts.
    """
    paths = _patch_paths(tree, patch_file)
    exact = ("-c", "core.autocrlf=false", "-c", "core.eol=lf", "-c", "core.safecrlf=false")
    for flags in (("--check",), ()):
        done = pr._git(tree, *exact, "apply", *flags, "--whitespace=nowarn", str(patch_file))
        if done.rc != 0:
            detail = (done.err or done.out)[-400:]
            raise pr.Refusal("error", "patch_does_not_apply", detail)
    return paths


def compose(root: Path, tree: Path, plan: Plan) -> list[str]:
    """Candidate first, patch after; the sorted paths that differ from the archive."""
    changed: set[str] = set()
    if plan.sealed is not None:
        from .. import host_job

        try:
            changed |= {str(path) for path in host_job._canonical_delta(root.resolve())}
            changed |= {str(path) for path in plan.sealed["files"]}
            host_job._compose_candidate(root.resolve(), tree, plan.sealed)
        except host_job.HostJobError as exc:
            raise _refusal(exc) from exc
    if plan.patch_file is not None:
        changed |= apply_patch(tree, plan.patch_file)
    return sorted({path.replace("\\", "/") for path in changed})


def _new_mode(path: Path) -> int:
    executable = not is_windows() and os.access(path, os.X_OK)
    return 0o755 if executable else 0o644


def build_archive(archive: Path, tree: Path, changed: list[str], out: Path) -> None:
    """``archive`` with the composed bytes of ``changed`` paths; deletions absent.

    A replaced member keeps its mode (the executable bit); a path that no longer
    exists in ``tree`` is left out, which a later tar member could not do.
    """
    names = set(changed)
    replaced: dict[str, tarfile.TarInfo] = {}
    with tarfile.open(archive) as source, tarfile.open(out, "w") as target:
        for member in source:
            if member.name in names:
                replaced[member.name] = member
                continue
            target.addfile(member, source.extractfile(member) if member.isfile() else None)
        for name in sorted(names):
            path = tree / name
            if path.is_symlink() or path.is_dir():
                raise pr.Refusal("error", "changed_path_not_regular", name[:200])
            if not path.exists():
                continue
            stat = path.stat()
            old = replaced.get(name)
            info = tarfile.TarInfo(name)
            info.size = stat.st_size
            info.mtime = int(stat.st_mtime)
            info.mode = old.mode if old is not None and old.isfile() else _new_mode(path)
            with path.open("rb") as handle:
                target.addfile(info, handle)


# ---------------------------------------------------------------------------
# Running the sides
# ---------------------------------------------------------------------------


def _with_exit_code(done: pr.Completed) -> dict[str, Any]:
    return {**pr._verdict(done), "exit_code": done.rc}


def _refused(refusal: pr.Refusal) -> dict[str, Any]:
    return {
        "state": refusal.state,
        "reason": refusal.reason,
        "passed": 0,
        "failed": 0,
        "skipped": 0,
        "errors": 0,
        "failing_tests": [],
        "tail": refusal.detail[-pr.TAIL_CHARS :],
        "exit_code": None,
    }


def _guarded(leg: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return leg()
    except pr.Refusal as refusal:
        return _refused(refusal)
    except (OSError, tarfile.TarError) as exc:
        return _refused(pr.Refusal("error", "replay_failed", str(exc)))


def _aggregate(sides: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """One verdict for ``both``: green only when every side passed."""
    states = [side["state"] for side in sides.values()]
    totals = {
        key: sum(int(side.get(key) or 0) for side in sides.values())
        for key in ("passed", "failed", "skipped", "errors")
    }
    if all(state == "passed" for state in states):
        return {**totals, "state": "passed"}
    unanswered = [side for side in sides.values() if side["state"] not in ("passed", "failed")]
    if unanswered:
        first = unanswered[0]
        return {**totals, "state": first["state"], "reason": first.get("reason", "side_not_run")}
    return {**totals, "state": "failed"}


def run(
    plan: Plan,
    root: Path,
    *,
    scratch: Path,
    archive: Path,
    tests: list[str],
    interpreter: str,
    user: str | None,
    windows: bool,
) -> dict[str, Any]:
    """Compose the tree in ``scratch`` and run the requested sides on it.

    The two sides of ``both`` run concurrently on disjoint trees (the recipe
    framework caps a run at 1800s and each side may take 1650s); a native POSIX
    host gets a copy of the tree for its second side.
    """
    tree = scratch / "tree"
    tree.mkdir()
    pr.safe_extract(archive, tree)
    changed = compose(root, tree, plan)
    wants_posix = plan.where in (WHERE_POSIX, WHERE_BOTH)
    wants_local = plan.where in (WHERE_LOCAL, WHERE_BOTH)

    wsl_archive = archive
    wsl_ready = windows and wants_posix and pr.shutil.which("wsl") is not None
    if wsl_ready and changed:
        # Built before any test runs: a running suite may write into the tree.
        wsl_archive = scratch / "composed.tar"
        build_archive(archive, tree, changed, wsl_archive)
    local_tree = tree
    if wants_local and wants_posix and not windows:
        local_tree = scratch / "tree-local"
        shutil.copytree(tree, local_tree, symlinks=True)

    def posix_leg() -> dict[str, Any]:
        if windows:
            if not wsl_ready:
                raise pr.Refusal("unavailable", "wsl_not_found")
            return pr._run_in_wsl(
                wsl_archive, scratch, user, interpreter, tests, report_exit_code=True
            )
        return _with_exit_code(pr._pytest_native(tree, interpreter, tests))

    def local_leg() -> dict[str, Any]:
        done = pr._pytest_native(local_tree, sys.executable, tests, scrub_repo_env=True)
        return _with_exit_code(done)

    report: dict[str, Any] = {"where": plan.where, "changed_path_count": len(changed)}
    if plan.sealed is not None:
        report["candidate"] = {k: plan.sealed[k] for k in _IDENTITY_KEYS if k in plan.sealed}
    if plan.patch_rel is not None:
        report["patch"] = plan.patch_rel
    if plan.where != WHERE_BOTH:
        report.update((posix_leg if wants_posix else local_leg)())
        return report
    legs = {"posix": posix_leg, "local": local_leg}
    with ThreadPoolExecutor(max_workers=len(legs)) as pool:
        futures = {name: pool.submit(_guarded, leg) for name, leg in legs.items()}
        sides = {name: future.result() for name, future in futures.items()}
    return {**report, **sides, **_aggregate(sides)}
