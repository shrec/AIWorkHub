"""Self-hosting fast path: publish a runtime generation from canonical HEAD.

NF-2026-02495: an accepted runtime fix otherwise goes live only after a release
cut plus an owner window reload. ``publish`` builds a NEW immutable generation
``<globalStorage>/runtime/generations/<version>-<shortsha>-dev`` whose
``runtime/aiworkhub`` tree is the raw blob bytes of canonical HEAD's tracked
``src/aiworkhub`` (``git ls-tree`` + ``git cat-file --batch``; the dirty
worktree is never read). Every other entry beside ``aiworkhub`` in the current
generation's ``runtime`` directory is copied unchanged, so the new runtime keeps
whatever the packaged one shipped next to the package.

The staged tree is import- and smoke-checked by the runtime's own python in a
subprocess; only on success is ``runtime/current.json`` atomically replaced
(temp file + ``os.replace``) with the exact record the extension writes
(``aiworkhub.stable_runtime.v1``). Any failure is fail-closed: current.json is
left byte-identical and the staging directory is removed. A dev checkout (no
installed generation) is refused by name.

Activation: the stable launcher adopts current.json on its next request, so new
launches/finalizations/retries run the new generation while in-flight processes
finish on theirs (task_reconciler's superseded handling). Nothing is pruned:
retention of generations referenced by running processes stays with
vscode-extension/runtime-retention.js.

Limitation, by design: the extension re-materializes its packaged generation
whenever current.json's fingerprint differs from the packaged one (extension
restart / window reload), so a dev publish lasts until then. The release cut
stays the publishing path; this is the self-hosting fast path only.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

from . import runtime_generation
from .platform_io import atomic_replace

RECEIPT_SCHEMA_ID = "aiworkhub.runtime_publish_receipt.v1"
PACKAGE_NAME = "aiworkhub"
SOURCE_PREFIX = "src/aiworkhub"
GENERATION_SUFFIX = "-dev"
SHORT_SHA_CHARS = 12
MAX_TREE_FILES = 10_000
MAX_TREE_BYTES = 256 * 1024 * 1024
MAX_DETAIL_CHARS = 2000
GIT_TIMEOUT_SECONDS = 120
SMOKE_TIMEOUT_SECONDS = 300
_SMOKE_PREFIX = "AIWORKHUB_RUNTIME_PUBLISH_SMOKE="
_SKIPPED_NAMES = frozenset({"__pycache__", ".pytest_cache"})
_SUPPORTED_BLOB_MODES = frozenset({b"100644", b"100755"})
_GIT_ENV_SCRUB = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
)
_COMMIT_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$")

# Runs in the runtime's python with the staged runtime first on sys.path. It
# prints one prefixed JSON line, then exits hard so a thread started by the
# server import can never keep the check alive.
_SMOKE_SCRIPT = r"""
import json
import os
import sys

runtime, prefix = sys.argv[1], sys.argv[2]
sys.path.insert(0, runtime)
import aiworkhub
import aiworkhub.server as server

report = {
    "package_file": str(getattr(aiworkhub, "__file__", "") or ""),
    "server_file": str(getattr(server, "__file__", "") or ""),
    "version": str(getattr(aiworkhub, "__version__", "") or ""),
    "main_callable": callable(getattr(server, "main", None)),
}
sys.stdout.write(prefix + json.dumps(report) + "\n")
sys.stdout.flush()
os._exit(0)
"""


class RuntimePublishError(Exception):
    """A named, fail-closed refusal; current.json was not replaced."""

    def __init__(self, error: str, detail: str = "") -> None:
        super().__init__(error)
        self.error = error
        self.detail = str(detail)[-MAX_DETAIL_CHARS:]

    def reply(self) -> dict[str, Any]:
        return {
            "schema_id": RECEIPT_SCHEMA_ID,
            "ok": False,
            "error": self.error,
            "detail": self.detail,
        }


def _now_iso() -> str:
    """UTC timestamp in the extension's ``Date.toISOString()`` shape."""

    stamp = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")
    return stamp.replace("+00:00", "Z")


def _tail(data: bytes | str | None) -> str:
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    return str(data or "").strip()[-MAX_DETAIL_CHARS:]


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in _GIT_ENV_SCRUB:
        env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(repo: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    argv = ["git", "-C", str(repo), *args]
    try:
        completed = subprocess.run(
            argv,
            # git resolves its own cwd before honouring -C; run it from the repo so an
            # unreadable inherited cwd (sandboxed hosts) cannot fail the publish.
            cwd=str(repo),
            input=input_bytes,
            stdin=None if input_bytes is not None else subprocess.DEVNULL,
            capture_output=True,
            env=_git_env(),
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimePublishError("runtime_publish_git_timeout", f"git {args[0]}") from exc
    except OSError as exc:
        raise RuntimePublishError("runtime_publish_git_unavailable", type(exc).__name__) from exc
    if completed.returncode != 0:
        raise RuntimePublishError(
            "runtime_publish_git_failed", f"git {args[0]}: {_tail(completed.stderr)}"
        )
    return completed.stdout


def _head_commit(repo: Path) -> str:
    commit = _git(repo, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii", "replace").strip()
    if not _COMMIT_RE.match(commit):
        raise RuntimePublishError("runtime_publish_head_unresolved", commit[:80])
    return commit


def _head_tree(repo: Path, commit: str) -> list[tuple[PurePosixPath, str]]:
    """(runtime-relative path, blob id) for every tracked file under src/aiworkhub at ``commit``."""

    raw = _git(repo, "ls-tree", "-r", "-z", "-l", "--full-tree", commit, "--", SOURCE_PREFIX)
    entries: list[tuple[PurePosixPath, str]] = []
    total = 0
    for record in raw.split(b"\0"):
        if not record:
            continue
        meta, _, raw_path = record.partition(b"\t")
        fields = meta.split()
        path_text = raw_path.decode("utf-8", errors="replace")
        if len(fields) != 4 or fields[1] != b"blob" or fields[0] not in _SUPPORTED_BLOB_MODES:
            raise RuntimePublishError("runtime_publish_unsupported_entry", path_text)
        path = PurePosixPath(path_text)
        parts = path.parts
        if (
            len(parts) < 3
            or parts[:2] != ("src", PACKAGE_NAME)
            or any(part in ("", ".", "..") for part in parts)
            # A Windows destination re-splits on "\" and honours drive/stream ":".
            or any("\\" in part or ":" in part for part in parts)
        ):
            raise RuntimePublishError("runtime_publish_unsupported_entry", path_text)
        if any(part in _SKIPPED_NAMES for part in parts):
            continue
        try:
            total += int(fields[3])
        except ValueError as exc:
            raise RuntimePublishError("runtime_publish_unsupported_entry", path_text) from exc
        entries.append((PurePosixPath(*parts[1:]), fields[2].decode("ascii")))
        if len(entries) > MAX_TREE_FILES or total > MAX_TREE_BYTES:
            raise RuntimePublishError(
                "runtime_publish_tree_too_large",
                f"limit {MAX_TREE_FILES} files / {MAX_TREE_BYTES} bytes",
            )
    names = {str(path) for path, _ in entries}
    if f"{PACKAGE_NAME}/__init__.py" not in names or f"{PACKAGE_NAME}/server.py" not in names:
        raise RuntimePublishError(
            "runtime_publish_head_package_missing",
            f"HEAD {commit[:SHORT_SHA_CHARS]} has no {SOURCE_PREFIX}/__init__.py and server.py",
        )
    return entries


def _write_blobs(repo: Path, entries: list[tuple[PurePosixPath, str]], destination: Path) -> None:
    """Write the raw blob bytes of ``entries`` beneath ``destination`` (no filters applied)."""

    request = b"".join(oid.encode("ascii") + b"\n" for _, oid in entries)
    out = _git(repo, "cat-file", "--batch", input_bytes=request)
    offset = 0
    for path, oid in entries:
        newline = out.find(b"\n", offset)
        if newline < 0:
            raise RuntimePublishError("runtime_publish_blob_unreadable", str(path))
        header = out[offset:newline].split()
        if len(header) != 3 or header[0].decode("ascii", "replace") != oid or header[1] != b"blob":
            raise RuntimePublishError("runtime_publish_blob_unreadable", str(path))
        size = int(header[2])
        start = newline + 1
        content = out[start:start + size]
        if len(content) != size:
            raise RuntimePublishError("runtime_publish_blob_unreadable", str(path))
        offset = start + size + 1
        target = destination.joinpath(*path.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "xb") as stream:
            stream.write(content)


def _copy_tree(source: Path, destination: Path) -> int:
    """Copy regular files and directories; refuse links. No stat/mode copy (copyfile only)."""

    copied = 0
    destination.mkdir(parents=True, exist_ok=True)
    with os.scandir(source) as listing:
        entries = sorted(listing, key=lambda entry: entry.name)
    for entry in entries:
        if entry.name in _SKIPPED_NAMES:
            continue
        target = destination / entry.name
        if entry.is_symlink():
            raise RuntimePublishError("runtime_publish_unsupported_entry", entry.path)
        if entry.is_dir(follow_symlinks=False):
            copied += _copy_tree(Path(entry.path), target)
        elif entry.is_file(follow_symlinks=False):
            shutil.copyfile(entry.path, target)
            copied += 1
        else:
            raise RuntimePublishError("runtime_publish_unsupported_entry", entry.path)
        if copied > MAX_TREE_FILES:
            raise RuntimePublishError("runtime_publish_tree_too_large", f"limit {MAX_TREE_FILES} files")
    return copied


def _copy_siblings(source_runtime: Path, destination_runtime: Path) -> list[str]:
    """Copy every entry of the current runtime dir except the package HEAD replaces."""

    names: list[str] = []
    with os.scandir(source_runtime) as listing:
        entries = sorted(listing, key=lambda entry: entry.name)
    for entry in entries:
        if entry.name == PACKAGE_NAME or entry.name in _SKIPPED_NAMES:
            continue
        target = destination_runtime / entry.name
        if entry.is_symlink():
            raise RuntimePublishError("runtime_publish_unsupported_entry", entry.path)
        if entry.is_dir(follow_symlinks=False):
            _copy_tree(Path(entry.path), target)
        elif entry.is_file(follow_symlinks=False):
            shutil.copyfile(entry.path, target)
        else:
            raise RuntimePublishError("runtime_publish_unsupported_entry", entry.path)
        names.append(entry.name)
    return names


def tree_fingerprint(root: Path) -> str:
    """sha256 over the sorted relative paths and bytes of ``root`` (cache dirs skipped)."""

    digest = hashlib.sha256()

    def visit(directory: Path, base: str) -> None:
        with os.scandir(directory) as listing:
            entries = sorted(listing, key=lambda entry: entry.name)
        for entry in entries:
            if entry.name in _SKIPPED_NAMES:
                continue
            rel = f"{base}/{entry.name}" if base else entry.name
            if entry.is_symlink():
                raise RuntimePublishError("runtime_publish_unsupported_entry", rel)
            if entry.is_file(follow_symlinks=False):
                digest.update(b"F\0" + rel.encode("utf-8") + b"\0")
                digest.update(Path(entry.path).read_bytes())
            else:
                digest.update(b"D\0" + rel.encode("utf-8") + b"\0")
                visit(Path(entry.path), rel)

    visit(root, "")
    return digest.hexdigest()


def _inside(path_text: str, root: Path) -> bool:
    if not path_text:
        return False
    try:
        Path(path_text).resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _smoke_check(python: str, runtime_dir: Path) -> dict[str, Any]:
    """Import the staged runtime's package and server in ``python``; refuse on any doubt."""

    env = dict(os.environ)
    env.pop("AIWORKHUB_MCP_SUPERVISED", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    inherited = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join([str(runtime_dir), *([inherited] if inherited else [])])
    argv = [python, "-B", "-c", _SMOKE_SCRIPT, str(runtime_dir), _SMOKE_PREFIX]
    try:
        completed = subprocess.run(
            argv,
            cwd=str(runtime_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=SMOKE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimePublishError(
            "runtime_publish_smoke_timeout", f"import check exceeded {SMOKE_TIMEOUT_SECONDS}s"
        ) from exc
    except OSError as exc:
        raise RuntimePublishError("runtime_publish_smoke_unavailable", f"{python}: {type(exc).__name__}") from exc
    report: dict[str, Any] | None = None
    for line in completed.stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith(_SMOKE_PREFIX):
            try:
                parsed = json.loads(line[len(_SMOKE_PREFIX):])
            except ValueError:
                parsed = None
            report = parsed if isinstance(parsed, dict) else None
    if completed.returncode != 0 or report is None:
        raise RuntimePublishError(
            "runtime_publish_smoke_failed",
            f"returncode {completed.returncode}: {_tail(completed.stderr) or _tail(completed.stdout)}",
        )
    if report.get("main_callable") is not True:
        raise RuntimePublishError("runtime_publish_smoke_failed", "aiworkhub.server.main is not callable")
    for key in ("package_file", "server_file"):
        if not _inside(str(report.get(key) or ""), runtime_dir):
            raise RuntimePublishError(
                "runtime_publish_smoke_failed",
                f"{key} {report.get(key)!r} was not imported from the new generation",
            )
    return {
        "python": python,
        "package_file": str(report["package_file"]),
        "version": str(report.get("version") or ""),
    }


def _current_runtime_dir(record: dict[str, object], generations_root: Path) -> Path:
    runtime_dir = record.get("runtime_dir")
    if not isinstance(runtime_dir, str) or not _inside(runtime_dir, generations_root):
        raise RuntimePublishError(
            "runtime_publish_current_runtime_dir_invalid",
            f"current.json runtime_dir {runtime_dir!r} is not under {generations_root}",
        )
    path = Path(runtime_dir)
    if not path.is_dir():
        raise RuntimePublishError("runtime_publish_current_runtime_dir_invalid", runtime_dir)
    return path


def _read_manifest(generation_root: Path) -> dict[str, Any] | None:
    try:
        value = json.loads((generation_root / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _replace_current(runtime_root: Path, expected_raw: bytes, record: dict[str, Any]) -> Path:
    """Atomically replace current.json, only if it still holds ``expected_raw``."""

    target = runtime_root / "current.json"
    now = runtime_generation.read_current_pointer(runtime_root)
    if now is None or now[0] != expected_raw:
        raise RuntimePublishError(
            "runtime_publish_current_changed",
            "runtime/current.json changed while publishing; nothing was replaced",
        )
    payload = (json.dumps(record, indent=2) + "\n").encode("utf-8")
    temp = runtime_root / f"current.json.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    try:
        with open(temp, "xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        atomic_replace(temp, target)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
    return target


def publish(
    repo: Path | str,
    *,
    own_path: Path | str | None = None,
    python: str | None = None,
) -> dict[str, Any]:
    """Publish canonical HEAD's src/aiworkhub as the current runtime generation.

    ``repo`` is the canonical repository; ``own_path`` locates the installed
    runtime (default: this module's file); ``python`` runs the smoke check
    (default: the running interpreter, i.e. the runtime's python). Returns an
    ``aiworkhub.runtime_publish_receipt.v1`` reply; a refusal carries a named
    ``error`` and leaves current.json untouched.
    """

    try:
        return _publish(Path(repo), own_path, str(python or sys.executable))
    except RuntimePublishError as exc:
        return exc.reply()
    except OSError as exc:
        return RuntimePublishError(
            f"runtime_publish_io_error:{type(exc).__name__}", str(exc)
        ).reply()


def _publish(repo: Path, own_path: Path | str | None, python: str) -> dict[str, Any]:
    runtime_root = runtime_generation.storage_runtime_root(
        own_path if own_path is not None else runtime_generation.__file__
    )
    if runtime_root is None:
        raise RuntimePublishError(
            "runtime_publish_refused_dev_checkout",
            "this server does not run from an installed runtime generation "
            "(<globalStorage>/runtime/generations/<generation>/runtime/aiworkhub); "
            "publish through the release cut",
        )
    pointer = runtime_generation.read_current_pointer(runtime_root)
    if pointer is None:
        raise RuntimePublishError(
            "runtime_publish_current_unreadable", str(runtime_root / "current.json")
        )
    raw_before, record = pointer
    previous = str(record["generation"])
    generations_root = runtime_root / "generations"
    source_runtime = _current_runtime_dir(record, generations_root)
    repo = repo.resolve()
    commit = _head_commit(repo)
    entries = _head_tree(repo, commit)

    staging = generations_root / f".{commit[:SHORT_SHA_CHARS]}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    reused = False
    try:
        staged_runtime = staging / "runtime"
        staged_runtime.mkdir(parents=True)
        copied = _copy_siblings(source_runtime, staged_runtime)
        _write_blobs(repo, entries, staged_runtime)
        smoke = _smoke_check(python, staged_runtime)
        version = str(smoke["version"])  # HEAD's own version; never borrow the previous one
        if not _VERSION_RE.match(version):
            raise RuntimePublishError("runtime_publish_version_unknown", repr(version)[:80])
        generation = f"{version}-{commit[:SHORT_SHA_CHARS]}{GENERATION_SUFFIX}"
        if not runtime_generation.valid_generation_name(generation):
            raise RuntimePublishError("runtime_publish_generation_name_invalid", generation[:160])
        fingerprint = tree_fingerprint(staged_runtime)
        manifest = {
            "schema_id": runtime_generation.CURRENT_SCHEMA_ID,
            "version": version,
            "fingerprint": fingerprint,
            "created_at": _now_iso(),
            "source": "runtime_publish",
            "head_commit": commit,
        }
        (staging / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        final = generations_root / generation
        try:
            os.rename(staging, final)
        except OSError as exc:
            # Never replace a complete generation another process may execute.
            existing = _read_manifest(final)
            if existing is None:
                # No complete generation there: report the real rename failure.
                raise RuntimePublishError(
                    "runtime_publish_rename_failed", f"{final}: {type(exc).__name__}: {exc}"
                ) from exc
            if existing.get("fingerprint") != fingerprint:
                raise RuntimePublishError(
                    "runtime_publish_generation_conflict",
                    f"{final} exists with different content ({type(exc).__name__})",
                ) from exc
            reused = True
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)

    runtime_dir = final / "runtime"
    if not (runtime_dir / PACKAGE_NAME / "server.py").is_file():
        raise RuntimePublishError("runtime_publish_generation_incomplete", str(runtime_dir))
    current_path = _replace_current(
        runtime_root,
        raw_before,
        {
            "schema_id": runtime_generation.CURRENT_SCHEMA_ID,
            "version": version,
            "fingerprint": fingerprint,
            "generation": generation,
            "runtime_dir": str(runtime_dir),
            "updated_at": _now_iso(),
        },
    )
    return {
        "schema_id": RECEIPT_SCHEMA_ID,
        "ok": True,
        "generation": generation,
        "previous_generation": previous,
        "head_commit": commit,
        "version": version,
        "fingerprint": fingerprint,
        "runtime_dir": str(runtime_dir),
        "current_path": str(current_path),
        "file_count": len(entries),
        "copied_runtime_entries": copied,
        "reused_generation": reused,
        "smoke": smoke,
        "activation": (
            "the stable launcher adopts runtime/current.json on its next request; in-flight "
            "processes finish on their own generation; an extension restart re-materializes "
            "the packaged generation, so the release cut stays the publishing path"
        ),
    }
