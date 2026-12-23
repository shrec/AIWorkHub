"""Which installed runtime generation this server runs from, and is it current.

NF-2026-01124: an installed server runs from
``<globalStorage>/runtime/generations/<generation>/runtime/aiworkhub/*.py``
and the extension points ``<globalStorage>/runtime/current.json`` at the
newest generation. A long-lived process started before an upgrade keeps
running the old code, so anything it owns exclusively (the reconciler lock)
must be able to notice that a newer generation is installed and yield.

Every answer fails closed to "not superseded": a dev checkout has no
generation, and an unreadable or invalid ``current.json`` names none.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import runpy
import stat
import sys
import threading
from pathlib import Path

CURRENT_SCHEMA_ID = "aiworkhub.stable_runtime.v1"
MAX_CURRENT_BYTES = 64 * 1024
_STABLE_LAUNCHER_NAME = "aiworkhub-mcp-server.py"
_GENERATION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _generation_root(own_path: Path | str | None) -> tuple[str, Path] | None:
    """(generation, <globalStorage>/runtime) for an installed module path."""

    path = Path(own_path if own_path is not None else __file__).resolve()
    parts = path.parts
    # .../runtime/generations/<generation>/runtime/aiworkhub/<module>.py
    if len(parts) < 7:
        return None
    if (
        parts[-2] != "aiworkhub"
        or parts[-3] != "runtime"
        or parts[-5] != "generations"
        or parts[-6] != "runtime"
    ):
        return None
    generation = parts[-4]
    if not _GENERATION_RE.match(generation):
        return None
    return generation, path.parents[4]


def own_generation(own_path: Path | str | None = None) -> str | None:
    """The generation this module was loaded from; None for a dev checkout."""

    root = _generation_root(own_path)
    return root[0] if root else None


def valid_generation_name(name: object) -> bool:
    """True when ``name`` is a generation directory name this module accepts."""

    return isinstance(name, str) and bool(_GENERATION_RE.match(name))


def storage_runtime_root(own_path: Path | str | None = None) -> Path | None:
    """``<globalStorage>/runtime`` for an installed module path; None for a dev checkout."""

    root = _generation_root(own_path)
    return root[1] if root else None


def read_current_pointer(runtime_root: Path | str) -> tuple[bytes, dict[str, object]] | None:
    """(raw bytes, record) of ``<runtime_root>/current.json``; None on any doubt.

    The one reader of the pointer (NF-2026-02495): a valid record is a regular
    file of at most MAX_CURRENT_BYTES whose JSON object carries CURRENT_SCHEMA_ID
    and a valid ``generation`` name.
    """

    target = Path(runtime_root) / "current.json"
    try:
        metadata = os.stat(target, follow_symlinks=False)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_CURRENT_BYTES:
            return None
        with open(target, "rb") as stream:
            raw = stream.read(MAX_CURRENT_BYTES + 1)
        if len(raw) > MAX_CURRENT_BYTES:
            return None
        record = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("schema_id") != CURRENT_SCHEMA_ID:
        return None
    if not valid_generation_name(record.get("generation")):
        return None
    return raw, record


def current_generation(own_path: Path | str | None = None) -> str | None:
    """The generation ``runtime/current.json`` names; None on any doubt."""

    root = _generation_root(own_path)
    if root is None:
        return None
    pointer = read_current_pointer(root[1])
    if pointer is None:
        return None
    return str(pointer[1]["generation"])


def generation_pair(own_path: Path | str | None = None) -> tuple[str | None, str | None]:
    """(own, current) generations; either may be None."""

    own = own_generation(own_path)
    return own, (current_generation(own_path) if own is not None else None)


def superseded(own_path: Path | str | None = None) -> bool:
    """True only when both generations are known and differ."""

    own, current = generation_pair(own_path)
    return own is not None and current is not None and own != current


def _stale_reason() -> str:
    """Why a stale server is stale, and so what the operator should do."""

    if os.environ.get("AIWORKHUB_MCP_SUPERVISED") == str(os.getpid()):
        return "hot_swap_pending"
    if Path(sys.argv[0]).name == _STABLE_LAUNCHER_NAME:
        return "restart_required"
    return "reregister_required"


SOURCE_LAG_MAX_PATHS = 5
SOURCE_LAG_MAX_FILES = 4096
SOURCE_LAG_MAX_FILE_BYTES = 8 * 1024 * 1024
_DIGEST_CACHE_MAX = 2 * SOURCE_LAG_MAX_FILES
_digest_cache: dict[tuple[str, int, int], str] = {}
_digest_lock = threading.Lock()


def _source_digest(path: Path) -> str | None:
    """sha256 of ``path`` with CRLF folded to LF; None when unreadable or oversized.

    Cached by (path, mtime_ns, size) so an unchanged file is never re-read; the
    cache is bounded and dropped whole when full (an entry is cheap to rebuild).
    """

    try:
        metadata = os.stat(path)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > SOURCE_LAG_MAX_FILE_BYTES:
            return None
        key = (str(path), metadata.st_mtime_ns, metadata.st_size)
        with _digest_lock:
            cached = _digest_cache.get(key)
        if cached is not None:
            return cached
        with open(path, "rb") as stream:
            raw = stream.read(SOURCE_LAG_MAX_FILE_BYTES + 1)
    except OSError:
        return None
    if len(raw) > SOURCE_LAG_MAX_FILE_BYTES:
        return None
    digest = hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()
    with _digest_lock:
        if len(_digest_cache) >= _DIGEST_CACHE_MAX:
            _digest_cache.clear()
        _digest_cache[key] = digest
    return digest


def _canonical_sources(package: Path) -> list[Path]:
    """Sorted ``*.py`` files under a canonical package, bounded, no bytecode caches."""

    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(package):
        dirnames[:] = sorted(name for name in dirnames if name != "__pycache__")
        found.extend(Path(dirpath, name) for name in sorted(filenames) if name.endswith(".py"))
        if len(found) > SOURCE_LAG_MAX_FILES:
            break
    return sorted(found)[:SOURCE_LAG_MAX_FILES]


def _served_repo_root(repo_root: Path | str | None) -> Path | None:
    if repo_root is not None:
        return Path(repo_root)
    try:  # imported lazily: core imports this module, and the entry copy has no package
        from . import core

        return Path(core.repo_root())
    except Exception:  # noqa: BLE001 -- an unresolved repository reports nothing
        return None


def source_lag(
    own_path: Path | str | None = None, repo_root: Path | str | None = None
) -> dict[str, object] | None:
    """Canonical sources the serving package lacks or differs on (NF-2026-03015).

    Only for the self-hosting repository (it has ``src/aiworkhub``) served from an
    installed generation; any other repository, a dev checkout, or no lag returns
    None.  Informational: it never blocks a launch.
    """

    located = _generation_root(own_path)
    if located is None:
        return None
    serving = Path(own_path if own_path is not None else __file__).resolve().parent
    root = _served_repo_root(repo_root)
    if root is None:
        return None
    canonical = root / "src" / "aiworkhub"
    if not (canonical / "__init__.py").is_file():
        return None
    try:
        if canonical.resolve() == serving:
            return None
    except OSError:
        return None
    lagging: list[str] = []
    for source in _canonical_sources(canonical):
        relative = source.relative_to(canonical)
        wanted = _source_digest(source)
        if wanted is None:
            continue
        if _source_digest(serving / relative) != wanted:
            lagging.append(relative.as_posix())
    if not lagging:
        return None
    shown = lagging[:SOURCE_LAG_MAX_PATHS]
    more = len(lagging) - len(shown)
    return {
        "count": len(lagging),
        "paths": shown,
        "warning": (
            f"runtime_source_lag: the installed runtime serves {len(lagging)} aiworkhub "
            f"source file(s) that differ from canonical src/aiworkhub "
            f"({', '.join(shown)}{f', +{more} more' if more else ''}); "
            f"tools added since the install may be missing, publish and restart the runtime"
        ),
    }


def status(
    own_path: Path | str | None = None, repo_root: Path | str | None = None
) -> dict[str, object]:
    """``{serving, current, stale}`` for bootstrap/repo_current (NF-2026-01357).

    A client entry pinned to one generation's path keeps serving that code
    after upgrades; ``stale`` names it, with the fix, instead of failing.
    When stale, ``reason`` is ``hot_swap_pending`` (the supervising launcher
    swaps on the next request), ``restart_required`` (a pre-supervisor
    launcher: restart the client once) or ``reregister_required``.
    ``source_lag`` (NF-2026-03015) is present only when the self-hosting
    repository's canonical sources differ from the serving package.
    """

    own, current = generation_pair(own_path)
    stale = own is not None and current is not None and own != current
    report: dict[str, object] = {"serving": own or "", "current": current or "", "stale": stale}
    if stale:
        launcher = _generation_root(own_path)[1].parent / "bin" / _STABLE_LAUNCHER_NAME
        reason = _stale_reason()
        report["reason"] = reason
        if reason == "hot_swap_pending":
            report["warning"] = (
                f"stale_runtime_generation: this MCP server runs generation {own} but "
                f"runtime/current.json names {current}; the stable launcher swaps to it "
                f"on the next request, no action needed"
            )
        elif reason == "restart_required":
            report["warning"] = (
                f"stale_runtime_generation: this MCP server runs generation {own} but "
                f"runtime/current.json names {current}; this launcher predates hot-swap, "
                f"restart the MCP client once and later installs swap without a restart"
            )
        else:
            report["warning"] = (
                f"stale_runtime_generation: this MCP server runs generation {own} but "
                f"runtime/current.json names {current}; re-register the MCP entry to the "
                f"stable launcher: python {launcher}"
            )
    lag = source_lag(own_path, repo_root)
    if lag:
        report["source_lag"] = lag
    return report


def generation_runtime_dir(runtime_root: Path | str, generation: str) -> Path | None:
    """``<runtime_root>/generations/<generation>/runtime`` when it holds the package; else None."""

    if not valid_generation_name(generation):
        return None
    candidate = Path(runtime_root) / "generations" / generation / "runtime"
    return candidate if (candidate / "aiworkhub" / "__init__.py").is_file() else None


def successor_runtime(own_path: Path | str | None = None) -> Path | None:
    """The runtime dir of the generation ``current.json`` names when it is not this one.

    NF-2026-02592: a long-lived ``--follow`` watcher re-execs into it.  None
    for a dev checkout, an unreadable pointer, the same generation, or a
    generation whose package is not on disk (fail closed: keep running).
    """

    located = _generation_root(own_path)
    if located is None:
        return None
    pointer = read_current_pointer(located[1])
    if pointer is None or str(pointer[1]["generation"]) == located[0]:
        return None
    return generation_runtime_dir(located[1], str(pointer[1]["generation"]))


STABLE_ENTRY_NAME = "aiworkhub-runtime-entry.py"
_ENTRY_MODULE_PREFIX = "aiworkhub."


def ensure_stable_entry(own_path: Path | str | None = None) -> Path | None:
    """``<runtime_root>/bin/aiworkhub-runtime-entry.py``: a byte copy of this module.

    NF-2026-02592: the copy sits outside every generation directory, so a
    command that names it survives a hot swap and the collection of the
    generation that published it.  Run as a script it resolves
    ``current.json`` with this module's own :func:`read_current_pointer` (see
    :func:`run_current`).  None for a dev checkout or when the copy cannot be
    written; the caller then keeps its generation-bound command.
    """

    located = _generation_root(own_path)
    if located is None:
        return None
    target = located[1] / "bin" / STABLE_ENTRY_NAME
    temporary = target.with_name(f".{STABLE_ENTRY_NAME}.{os.getpid()}.tmp")
    try:
        source = Path(__file__).resolve().read_bytes()
        if target.is_file() and target.read_bytes() == source:
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_bytes(source)
        os.replace(temporary, target)
    except OSError:
        return None
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
    return target


def run_current(module: str, argv: list[str], runtime_root: Path | str) -> int:
    """Run ``python -m <module> <argv>`` from the generation ``current.json`` names."""

    if not module.startswith(_ENTRY_MODULE_PREFIX):
        sys.stderr.write(f"runtime_entry_module_refused: {module!r} is not an aiworkhub module\n")
        return 2
    pointer = read_current_pointer(runtime_root)
    if pointer is None:
        sys.stderr.write(f"runtime_pointer_unreadable: no valid current.json under {runtime_root}\n")
        return 2
    runtime = generation_runtime_dir(runtime_root, str(pointer[1]["generation"]))
    if runtime is None:
        sys.stderr.write(
            f"runtime_generation_missing: generation {pointer[1]['generation']} has no aiworkhub package\n"
        )
        return 2
    sys.path.insert(0, str(runtime))
    previous = os.environ.get("PYTHONPATH", "")
    os.environ["PYTHONPATH"] = str(runtime) + (os.pathsep + previous if previous else "")
    sys.argv = [module, *argv]
    runpy.run_module(module, run_name="__main__", alter_sys=True)
    return 0


def _entry_main(argv: list[str]) -> int:
    if not argv:
        sys.stderr.write("usage: aiworkhub-runtime-entry.py <aiworkhub module> [args...]\n")
        return 2
    return run_current(argv[0], argv[1:], Path(__file__).resolve().parent.parent)


if __name__ == "__main__":
    raise SystemExit(_entry_main(sys.argv[1:]))
