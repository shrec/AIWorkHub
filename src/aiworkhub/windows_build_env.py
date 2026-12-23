r"""NF-2026-01337 / NF-44: the Windows build environment, derived.

Measured inside an AppContainer -- the validation lane and the worker sandbox
both -- no C or C++ build ran at all, for three independent reasons.

``clang-cl`` reported ``'cstdio' file not found`` and every link failed,
because the container inherits no ``INCLUDE``, ``LIB`` or ``LIBPATH``.

``ninja`` aborted with ``ninja: fatal: CreateNamedPipe: Access is denied``: it
creates the global ``\\.\pipe\ninja_pid<pid>`` and an AppContainer may only
create ``\\.\pipe\LOCAL\*``.  No ACL fixes that, so :func:`ninja_pipe_denied`
names it rather than letting it read as a candidate's failing gate,
:func:`build_tool_env` defaults the generator away from it, and since
NF-2026-03064 :func:`appcontainer_ninja_lane` runs a Ninja row with a private
copy of its ninja.exe whose pipe name is a LOCAL one (:func:`local_pipe_ninja`).

``cl.exe`` then failed its very first compiler probe with ``fatal error C1902:
Program database manager mismatch``: CMake's Debug default ``/Zi`` hands debug
information to ``mspdbsrv.exe`` over RPC, which an AppContainer cannot reach,
and ``-DCMAKE_BUILD_TYPE=Release`` never reaches a ``try_compile`` at all.  So
:func:`build_tool_env` appends ``/Z7`` through ``_CL_`` instead, which every
cl.exe and clang-cl reads after its own command line.

And workers inherited VS Code's stale ``PATH``, so anything installed into the
user profile after that window opened was invisible (``WinError 5``).

The Visual Studio tree, the Windows Kits and Program Files are all granted
``ALL APPLICATION PACKAGES`` read+execute, so VS's own cmake, ctest, nmake and
clang-cl do execute inside the container -- once they are on ``PATH`` and the
include and library roots are set.  Everything here is derived by reading the
filesystem and the registry: never ``vcvars*.bat``, never ``cmd.exe``, never
any shell.  A shell is denied the container, and spawning one to print an
environment is the exact dependency this module exists to remove.

Two rules hold throughout.  The caller always wins: ``INCLUDE``, ``LIB``,
``LIBPATH``, ``CMAKE_GENERATOR`` and ``_CL_`` are contributed only where the
caller set none.  And :func:`build_tool_env` only ever appends to ``PATH``,
never prepends, so nothing it adds can silently restage which compiler a
declared command resolves to.  The one prepended entry is the Ninja lane's
directory holding nothing but the LOCAL-pipe ninja copy, and only for a row
that already builds with Ninja.

Off Windows every derivation answers ``{}`` or ``[]`` and none of them raises:
a toolchain this module could not derive is absent, never half applied.
"""

from __future__ import annotations

import hashlib
import ntpath
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from functools import lru_cache
from pathlib import Path, PureWindowsPath

# worker_supervisor runs as a direct script and reaches this module through
# windows_appcontainer's AppContainer grants (NF-2026-02680), so its imports
# need the same direct-script fallback as every other supervisor sibling.
try:
    from .platform_io import is_windows
    from .validation_toolchains import NATIVE_TOOLCHAIN_EXECUTABLES
    from .worker_workspace_appcontainer_node import (
        _APPCONTAINER_NODE_PRESERVE_SYMLINK_FLAGS,
        _appcontainer_node_version,
    )
except ImportError:  # direct-script entrypoint
    from platform_io import is_windows  # type: ignore[no-redef]
    from validation_toolchains import NATIVE_TOOLCHAIN_EXECUTABLES  # type: ignore[no-redef]
    from worker_workspace_appcontainer_node import (  # type: ignore[no-redef]
        _APPCONTAINER_NODE_PRESERVE_SYMLINK_FLAGS,
        _appcontainer_node_version,
    )

# vswhere.exe ships at this fixed location with every Visual Studio installer
# and is the documented way to locate an installation; the registry view of it
# is not.  ``-requires`` is what makes "latest" mean "latest that can actually
# compile x64", rather than a Build Tools install with no VC payload.
_VSWHERE_RELATIVE = ("Microsoft Visual Studio", "Installer", "vswhere.exe")
_VSWHERE_ARGV_TAIL = (
    "-latest",
    "-products",
    "*",
    "-requires",
    "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
    "-property",
    "installationPath",
)
_VSWHERE_TIMEOUT_SECONDS = 30

_INSTALLED_ROOTS_KEY = r"SOFTWARE\Microsoft\Windows Kits\Installed Roots"
_KITS_ROOT_VALUE = "KitsRoot10"
_USER_ENVIRONMENT_KEY = "Environment"
_MACHINE_ENVIRONMENT_KEY = (
    r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
)
_PATH_VALUE = "Path"

_CMAKE_RELATIVE = ("Common7", "IDE", "CommonExtensions", "Microsoft", "CMake")
_KIT_INCLUDE_LEAVES = ("ucrt", "shared", "um", "winrt", "cppwinrt")
_CONTRIBUTED_ROOT_VARIABLES = ("INCLUDE", "LIB", "LIBPATH")
_APPCONTAINER_CMAKE_GENERATOR = "NMake Makefiles"
_APPCONTAINER_MINGW_GENERATOR = "MinGW Makefiles"
_MINGW_MAKE = "mingw32-make"
# cl.exe and clang-cl both read ``_CL_`` as options APPENDED after the command
# line, so /Z7 there beats the /Zi CMake puts in front of it -- including inside
# a try_compile, which no -DCMAKE_BUILD_TYPE reaches.  /Zi hands debug info to
# mspdbsrv.exe over RPC and an AppContainer cannot reach it (measured: ``fatal
# error C1902: Program database manager mismatch`` on the first compiler probe);
# /Z7 writes the same information into the object file and needs no server.
_APPCONTAINER_CL_APPENDED_OPTIONS = "/Z7"
# NF-2026-02918: node resolves its entry script's realpath by lstat-ing every
# ancestor, and an AppContainer is denied the drive root (``EPERM lstat 'D:\'``).
# NF-2026-01009 puts the preserve-symlinks flags on a node argv0, but a node a
# python test spawns inherits only the environment, so NODE_OPTIONS carries them.
_NODE_OPTIONS = "NODE_OPTIONS"


def _appcontainer_node_options(existing: str) -> str | None:
    """``existing`` with each preserve-symlinks flag appended once, else ``None``.

    The caller's value is kept verbatim (quoted ``--require`` paths included)
    and the missing flags follow it in their declared order; ``None`` means
    both were already present, so there is nothing to change.
    """
    tokens = set(existing.split())
    missing = [flag for flag in _APPCONTAINER_NODE_PRESERVE_SYMLINK_FLAGS if flag not in tokens]
    if not missing:
        return None
    return " ".join(part for part in (existing.strip(), *missing) if part)

# The denial is ninja's own fatal line, so it must START a line (after strip),
# not merely appear somewhere in the text.  A test or pytest run that prints
# this text as fixture data or inside an assertion is quoting it, and quoted
# text is a different fact (NF-2026-02310).
_NINJA_FATAL_PREFIX = "ninja: fatal:"
_NINJA_PIPE_DENIAL_TOKENS = ("createnamedpipe", "access is denied")


def _path_key(entry: str) -> str:
    """One case- and separator-insensitive identity for a ``PATH`` entry.

    Windows compares paths case-insensitively, accepts either separator, and
    ignores a trailing one, so ``C:\\Tools\\`` and ``c:/tools`` name the same
    directory and must dedupe as one.  Spelled out here rather than taken from
    ``os.path.normcase``, which is the identity function off Windows and would
    make this module's answer depend on the host that happened to run it.
    """
    return entry.strip().strip('"').replace("/", "\\").rstrip("\\").casefold()


def _split_path(value: str) -> list[str]:
    """``value`` as ``PATH`` entries, blanks and surrounding quotes dropped."""
    return [
        entry
        for entry in (item.strip().strip('"') for item in value.split(os.pathsep))
        if entry
    ]


def _existing_directories(*candidates: Path) -> list[str]:
    """Those of ``candidates`` that are directories here, in the order given.

    "Missing piece -> omitted" is the contract: a kit whose headers were never
    installed contributes nothing, rather than an entry that would make the
    compiler fail later on a path it cannot read.
    """
    found: list[str] = []
    for candidate in candidates:
        try:
            if candidate.is_dir():
                found.append(str(candidate))
        except OSError:
            continue
    return found


def _child_directories(root: Path) -> list[Path]:
    """``root``'s subdirectories in a stable order, or none if unreadable.

    Unreadable is a real answer here rather than an error: the container is
    denied parts of this machine, and a directory it cannot list contributes
    nothing to the overlay.
    """
    try:
        return sorted(child for child in root.iterdir() if child.is_dir())
    except OSError:
        return []


def _highest_numeric_child(root: Path) -> Path | None:
    """The numerically greatest dotted-number subdirectory of ``root``.

    ``10.0.26100.0`` beats ``10.0.9999.0``, which string order gets backwards,
    and a name that is not a dotted number is not a version at all: ``MSVC``
    and ``Llvm`` sit beside the version directories in these very trees.
    """
    highest: Path | None = None
    highest_key: tuple[int, ...] = ()
    for child in _child_directories(root):
        fields = child.name.split(".")
        if not all(field.isdigit() for field in fields):
            continue
        key = tuple(int(field) for field in fields)
        if key > highest_key:
            highest, highest_key = child, key
    return highest


def _program_files_roots() -> list[Path]:
    """The Program Files roots, from the environment or the system anchor.

    ``ProgramFiles`` and ``ProgramFiles(x86)`` are BOTH absent from the
    sanitized worker and validation environment -- the same gap NF-2026-01366
    had to close for the dotnet CLI -- so deriving them from the anchor of
    ``SystemRoot`` is what keeps the installer and the install trees findable
    in the lane this module exists for.  ``SystemRoot`` is not a guess: every
    Windows process has it, because ``CreateProcess`` itself needs it.
    Deduped, and only roots that exist are returned.
    """
    system_root = os.environ.get("SystemRoot") or os.environ.get("windir") or ""
    anchor = Path(system_root).anchor if system_root else ""
    roots: list[Path] = []
    seen: set[str] = set()
    for name, leaf in (
        ("ProgramFiles", "Program Files"),
        ("ProgramFiles(x86)", "Program Files (x86)"),
    ):
        candidate = os.environ.get(name) or (anchor + leaf if anchor else "")
        key = _path_key(candidate)
        if not key or key in seen:
            continue
        seen.add(key)
        root = Path(candidate)
        if root.is_dir():
            roots.append(root)
    return roots


def _installation_rank(root: Path) -> tuple[int, int, tuple[int, ...]] | None:
    """How complete the x64 C++ toolchain under ``root`` is, or ``None``.

    The hard requirement is the one vswhere is asked for -- an x64 host
    ``cl.exe`` -- so a tree without it is not a candidate at all.  Beyond that
    the rank prefers an installation that demonstrably also carries
    ``clang-cl`` and VS's own cmake, and only then the highest MSVC version:
    this path has no installer metadata to ask, so what the tree provides is
    the only evidence there is, and a newer install missing clang-cl cannot
    satisfy a validation that compiles with it.
    """
    msvc = _highest_numeric_child(root / "VC" / "Tools" / "MSVC")
    if msvc is None or not (msvc / "bin" / "Hostx64" / "x64" / "cl.exe").is_file():
        return None
    return (
        int((root / "VC" / "Tools" / "Llvm" / "x64" / "bin" / "clang-cl.exe").is_file()),
        int(Path(root, *_CMAKE_RELATIVE, "CMake", "bin", "cmake.exe").is_file()),
        tuple(int(field) for field in msvc.name.split(".")),
    )


def _probed_installation_path(roots: Iterable[Path]) -> str:
    """The most complete VS install the filesystem itself shows, or ``""``.

    Needed because vswhere answers nothing at all inside an AppContainer.  It
    reads the installer state under
    ``%ProgramData%\\Microsoft\\VisualStudio\\Packages``, which is NOT granted
    to ALL APPLICATION PACKAGES: measured in this sandbox, listing
    ``...\\Packages\\_Instances`` fails ``WinError 5`` and vswhere then exits 0
    printing nothing, even for ``-all -products *``.  The install trees under
    Program Files ARE granted read+execute, so the documented
    ``<root>\\Microsoft Visual Studio\\<channel>\\<edition>`` layout is probed
    two levels deep rather than guessed at one hard-coded path.
    """
    best: tuple[tuple[int, int, tuple[int, ...]], str] | None = None
    for root in roots:
        for channel in _child_directories(root / "Microsoft Visual Studio"):
            for edition in _child_directories(channel):
                rank = _installation_rank(edition)
                if rank is not None and (best is None or rank > best[0]):
                    best = rank, str(edition)
    return best[1] if best is not None else ""


def _vswhere_installation_path(roots: Iterable[Path]) -> str:
    """The latest VS installation carrying the x64 VC tools, or ``""``.

    An argv list, no shell, a bounded timeout, and every failure -- no
    installer, a non-zero exit, a path that is no longer a directory -- answers
    the empty string rather than raising into a caller building an overlay.
    """
    for root in roots:
        vswhere = Path(root, *_VSWHERE_RELATIVE)
        if not vswhere.is_file():
            continue
        try:
            completed = subprocess.run(
                [str(vswhere), *_VSWHERE_ARGV_TAIL],
                capture_output=True,
                text=True,
                timeout=_VSWHERE_TIMEOUT_SECONDS,
                stdin=subprocess.DEVNULL,
                shell=False,
                check=False,
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
        if completed.returncode != 0:
            continue
        for line in (completed.stdout or "").splitlines():
            installation = line.strip()
            if installation and Path(installation).is_dir():
                return installation
    return ""


def _registry_text(hive_name: str, key: str, value_name: str) -> tuple[str, bool]:
    """One registry string and whether it is a ``REG_EXPAND_SZ``.

    Read-only by construction: ``OpenKey`` with no write access and one
    ``QueryValueEx``, nothing else.  ``winreg`` is imported here rather than at
    module scope so this module stays importable everywhere, and so a test can
    supply a fake one through ``sys.modules`` with no Windows host.
    """
    try:
        import winreg
    except ImportError:
        return "", False
    hive = getattr(winreg, hive_name, None)
    if hive is None:
        return "", False
    try:
        with winreg.OpenKey(hive, key) as handle:
            value, kind = winreg.QueryValueEx(handle, value_name)
    except OSError:
        return "", False
    if not isinstance(value, str):
        return "", False
    return value, kind == getattr(winreg, "REG_EXPAND_SZ", object())


def _kit_include_version() -> tuple[Path, Path] | None:
    """``(KitsRoot10, its highest numeric Include/<ver>)``, or nothing.

    The version is chosen by what ``Include`` actually holds, because a kit
    whose headers were not installed cannot contribute an include root
    whatever the neighbouring ``Lib`` and ``bin`` trees advertise.
    """
    raw, _expandable = _registry_text(
        "HKEY_LOCAL_MACHINE", _INSTALLED_ROOTS_KEY, _KITS_ROOT_VALUE
    )
    if not raw:
        return None
    root = Path(raw)
    version = _highest_numeric_child(root / "Include")
    if version is None:
        return None
    return root, version


@lru_cache(maxsize=1)
def msvc_toolchain_env() -> dict[str, str]:
    """The x64 MSVC build roots and tool directories this machine really has.

    ``INCLUDE``, ``LIB`` and ``LIBPATH`` carry the MSVC and Windows Kit roots.
    ``PATH`` carries only the tool directories -- the MSVC x64 host compilers,
    the kit's x64 binaries, LLVM's ``clang-cl``, and the cmake and ninja that
    Visual Studio ships -- so a caller can append them without this mapping
    deciding anything about the caller's own ``PATH``.  A variable whose roots
    all turned out to be missing is omitted rather than answered empty.

    vswhere is asked first, because the installer's own answer is authoritative
    where it can be had.  Inside an AppContainer it cannot: see
    :func:`_probed_installation_path`, which reads the install tree instead.

    Cached at one entry because the answer is a property of the installation:
    one vswhere launch and two registry reads per process rather than per
    command.  The cached mapping is shared, so callers read it and never
    mutate it; a test that changes the fake installation underneath calls
    ``msvc_toolchain_env.cache_clear()``.
    """
    if not is_windows():
        return {}
    roots = _program_files_roots()
    installation = _vswhere_installation_path(roots) or _probed_installation_path(roots)
    vs_root = Path(installation) if installation else None
    include: list[str] = []
    libraries: list[str] = []
    library_paths: list[str] = []
    tools: list[str] = []
    if vs_root is not None:
        msvc = _highest_numeric_child(vs_root / "VC" / "Tools" / "MSVC")
        if msvc is not None:
            include += _existing_directories(msvc / "include")
            libraries += _existing_directories(msvc / "lib" / "x64")
            library_paths += _existing_directories(msvc / "lib" / "x64")
            tools += _existing_directories(msvc / "bin" / "Hostx64" / "x64")
    kit = _kit_include_version()
    if kit is not None:
        kit_root, version = kit
        include += _existing_directories(
            *(version / leaf for leaf in _KIT_INCLUDE_LEAVES)
        )
        libraries += _existing_directories(
            kit_root / "Lib" / version.name / "ucrt" / "x64",
            kit_root / "Lib" / version.name / "um" / "x64",
        )
        library_paths += _existing_directories(
            kit_root / "UnionMetadata" / version.name,
            kit_root / "References" / version.name,
        )
        tools += _existing_directories(kit_root / "bin" / version.name / "x64")
    if vs_root is not None:
        tools += _existing_directories(
            vs_root / "VC" / "Tools" / "Llvm" / "x64" / "bin",
            Path(vs_root, *_CMAKE_RELATIVE, "CMake", "bin"),
            Path(vs_root, *_CMAKE_RELATIVE, "Ninja"),
        )
    derived = (
        ("INCLUDE", include),
        ("LIB", libraries),
        ("LIBPATH", library_paths),
        ("PATH", tools),
    )
    return {
        name: os.pathsep.join(entries) for name, entries in derived if entries
    }


def registry_path_entries() -> list[str]:
    """``Path`` as the registry holds it right now, user entries first.

    Deliberately uncached, and deliberately not ``os.environ["PATH"]``: VS
    Code captured its environment when the window opened, so every process it
    spawned inherits a ``PATH`` frozen at that moment and cannot see a tool
    installed since -- the measured symptom was ``WinError 5``.  Two read-only
    key reads per call are what make a fresh install usable without restarting
    the editor.  ``REG_EXPAND_SZ`` values are expanded through ``ntpath``,
    whose ``%VAR%`` syntax is the one the registry actually stores.
    """
    if not is_windows():
        return []
    entries: list[str] = []
    for hive_name, key in (
        ("HKEY_CURRENT_USER", _USER_ENVIRONMENT_KEY),
        ("HKEY_LOCAL_MACHINE", _MACHINE_ENVIRONMENT_KEY),
    ):
        raw, expandable = _registry_text(hive_name, key, _PATH_VALUE)
        entries += _split_path(ntpath.expandvars(raw) if expandable else raw)
    return entries


def _appended_path(current: str, additions: Iterable[str]) -> str | None:
    """``current`` plus every addition it does not already hold, or ``None``.

    ``None`` means nothing was missing, which is how :func:`build_tool_env`
    leaves a sufficient ``PATH`` byte-identical instead of rewriting it into
    this module's own normalised spelling.
    """
    kept = _split_path(current)
    declared = len(kept)
    seen = {_path_key(entry) for entry in kept}
    for candidate in additions:
        key = _path_key(candidate)
        if not key or key in seen:
            continue
        seen.add(key)
        kept.append(candidate)
    return os.pathsep.join(kept) if len(kept) > declared else None


def build_tool_env(env: Mapping[str, str], *, appcontainer: bool) -> dict[str, str]:
    """The overlay that makes a C/C++ build runnable here, caller values intact.

    Only the keys that change are returned, so a caller applies it with
    ``env.update(...)`` and the recorded environment shows exactly what the
    lane added.  ``INCLUDE``, ``LIB`` and ``LIBPATH`` appear only where the
    caller set none.  ``PATH`` keeps the caller's own entries in the caller's
    own order with the missing tool directories and then the missing registry
    entries appended behind them, deduped case-insensitively, and is omitted
    entirely when nothing was missing.  Two defaults belong to the AppContainer
    alone, and both yield to a caller that declared one: ``CMAKE_GENERATOR`` is
    NMake because a stock ninja cannot run there (see :func:`ninja_pipe_denied`;
    a row that declares Ninja goes through :func:`appcontainer_ninja_lane`),
    and ``_CL_`` carries ``/Z7`` because the PDB server ``/Zi`` needs cannot be
    reached there (see :data:`_APPCONTAINER_CL_APPENDED_OPTIONS`).  The
    AppContainer also gets ``NODE_OPTIONS`` with the preserve-symlinks flags
    merged into the caller's value, each once (see
    :func:`_appcontainer_node_options`); outside it ``NODE_OPTIONS`` is never
    touched.
    """
    if not is_windows():
        return {}
    toolchain = msvc_toolchain_env()
    overlay = {
        name: toolchain[name]
        for name in _CONTRIBUTED_ROOT_VARIABLES
        if toolchain.get(name) and not (env.get(name) or "").strip()
    }
    appended = _appended_path(
        env.get("PATH") or "",
        (*_split_path(toolchain.get("PATH") or ""), *registry_path_entries()),
    )
    if appended is not None:
        overlay["PATH"] = appended
    if appcontainer and not (env.get("CMAKE_GENERATOR") or "").strip():
        overlay["CMAKE_GENERATOR"] = _appcontainer_cmake_generator(
            overlay.get("PATH") or env.get("PATH") or ""
        )
    if appcontainer and not (env.get("_CL_") or "").strip():
        overlay["_CL_"] = _APPCONTAINER_CL_APPENDED_OPTIONS
    if appcontainer:
        node_options = _appcontainer_node_options(env.get(_NODE_OPTIONS) or "")
        if node_options is not None:
            overlay[_NODE_OPTIONS] = node_options
    return overlay


def _appcontainer_cmake_generator(path: str) -> str:
    """The container's default generator for a build that declared none.

    NMake wherever ``nmake`` resolves -- the Visual Studio toolchain this
    module derives.  On a MinGW-only host (NF-2026-02670: llvm-mingw gcc/g++,
    no cl, no nmake) NMake could never run, so ``MinGW Makefiles`` is the
    default where ``mingw32-make`` resolves on the row's own ``PATH``: GNU make
    without ``-j`` opens no jobserver and no global pipe.  Neither resolving
    keeps NMake, the long-standing default.
    """
    if path and shutil.which("nmake", path=path) is None and shutil.which(_MINGW_MAKE, path=path):
        return _APPCONTAINER_MINGW_GENERATOR
    return _APPCONTAINER_CMAKE_GENERATOR


def ninja_pipe_denied(stdout: str, stderr: str) -> bool:
    r"""True for ninja's AppContainer named-pipe refusal, and nothing else.

    ``ninja: fatal: CreateNamedPipe: Access is denied`` means ninja could not
    create its global ``\\.\pipe\ninja_pid<pid>``, which an AppContainer may
    never do.  No build step ran and no candidate code was judged, so the lane
    that sees this must report an environment restriction rather than a failed
    gate.  Not gated on Windows: this reads text, and the text is the evidence.
    """
    for stream in (stdout or "", stderr or ""):
        for line in stream.splitlines():
            folded = line.strip().casefold()
            if folded.startswith(_NINJA_FATAL_PREFIX) and all(
                token in folded for token in _NINJA_PIPE_DENIAL_TOKENS
            ):
                return True
    return False


# ---------------------------------------------------------------------------
# NF-2026-02670: refuse a Ninja build by name before it spawns, and say which
# native toolchain roots a build row executes from
# ---------------------------------------------------------------------------

NINJA_NAMED_PIPE_APPCONTAINER = "ninja_named_pipe_appcontainer"
NINJA_REFUSAL_HINT = (
    "a stock ninja creates a global named pipe (\\\\.\\pipe\\ninja_pid<pid>) and an "
    "AppContainer may only create \\\\.\\pipe\\LOCAL\\*; the validation lane runs a "
    "LOCAL-pipe copy of the row's PATH ninja instead, and where that copy cannot be "
    "used: run this build in the host lane (host_commands), or select a Makefiles "
    'generator (-G "MinGW Makefiles" with mingw32-make, or -G "NMake Makefiles") '
    "and build serially"
)
# What a cmake/ctest row executes besides its own head, by cache key.  When a
# configure names none, CMake resolves CC/CXX first and then its default names.
_NATIVE_TOOLS = (
    ("CMAKE_C_COMPILER", "CC", ("gcc", "cc", "clang")),
    ("CMAKE_CXX_COMPILER", "CXX", ("g++", "c++", "clang++")),
    ("CMAKE_MAKE_PROGRAM", "", (_MINGW_MAKE, "make")),
)
_CMAKE_FAMILY_STEMS = ("cmake", "ctest")


# ---------------------------------------------------------------------------
# NF-2026-03064: Ninja inside the container, through a LOCAL-pipe copy
# ---------------------------------------------------------------------------

# ninja.exe formats its subprocess pipe name from this one string.  The copy
# replaces it with a same-length, NUL-padded name an AppContainer may create
# (measured: ninja 1.12.1 bundled with Visual Studio and 1.13.2 from WinGet
# each hold it exactly once; with the copy, configure, build and a bare
# ``ninja`` all exit 0 inside the container).
NINJA_GLOBAL_PIPE_FORMAT = rb"\\.\pipe\ninja_pid%lu_sp%p"
NINJA_LOCAL_PIPE_FORMAT = rb"\\.\pipe\LOCAL\nj%lu_%p"
_NINJA_LOCAL_PIPE_PREFIX = NINJA_LOCAL_PIPE_FORMAT[: len(rb"\\.\pipe\LOCAL") + 1]
NINJA_PIPE_LOCAL = "local"
NINJA_PIPE_PATCHABLE = "patchable"
NINJA_PIPE_GLOBAL = "global"
NINJA_LOCAL_COPY_DIRNAME = "ninja-local-pipe"
_NINJA_COPY_NAME = "ninja.exe"
_MAX_NINJA_BYTES = 64 << 20
_CMAKE_MAKE_PROGRAM = "CMAKE_MAKE_PROGRAM"
_UNRESOLVED_PRESET = "<unresolved preset>"
# What to do when the effective CMAKE_MAKE_PROGRAM / ninja head is another ninja.
_NINJA_ORIGIN_REMEDY = {
    "define": "-DCMAKE_MAKE_PROGRAM names it: drop the -D so CMake finds the copy on PATH",
    "preset": (
        "the configure preset's cacheVariables.CMAKE_MAKE_PROGRAM names it: drop it "
        "from the preset so CMake finds the copy on PATH"
    ),
    "cmake_cache": (
        "the build tree's CMakeCache.txt caches it as CMAKE_MAKE_PROGRAM: delete the "
        "build directory and configure again so the copy is cached instead"
    ),
    "argv": "the row runs it by path: run bare 'ninja' so the copy on PATH is used",
}


def _local_copy_root(repo: str | Path, dirname: str) -> Path:
    """``<repo>/.aiworkhub/runtime/<dirname>``: host-written copies, one dir per source digest."""
    return Path(repo).resolve() / ".aiworkhub" / "runtime" / dirname


def ninja_local_copy_root(repo: str | Path) -> Path:
    """Where the LOCAL-pipe ninja copies of ``repo`` live, one dir per source digest.

    Beside ``runtime/worktrees`` (like the grammar mirror), never beneath a
    request-scoped grant path: only the host writes here; a row reads it.
    """
    return _local_copy_root(repo, NINJA_LOCAL_COPY_DIRNAME)


def _bounded_bytes(path: str | Path, limit: int | None = None) -> bytes | None:
    """``path``'s bytes, or ``None`` when unreadable or over ``limit`` (``_MAX_NINJA_BYTES``)."""
    bound = _MAX_NINJA_BYTES if limit is None else limit
    try:
        with open(path, "rb") as handle:
            data = handle.read(bound + 1)
    except OSError:
        return None
    return None if len(data) > bound else data


def _sha256_of(path: str | Path, limit: int | None = None) -> bytes | None:
    data = _bounded_bytes(path, limit)
    return None if data is None else hashlib.sha256(data).digest()


def _place_host_file(directory: Path, name: str, payload: bytes, limit: int) -> Path | None:
    """``directory/name`` holding exactly ``payload``, else ``None``.

    An existing file with those bytes is reused untouched; otherwise the bytes
    are written under a temporary name in ``directory`` and ``os.replace``-d
    into place.  A failed replace is accepted only when a concurrent row left
    the same bytes there.
    """
    expected = hashlib.sha256(payload).digest()
    target = directory / name
    if _sha256_of(target, limit) == expected:
        return target
    temp = directory / f".{name}.{os.getpid()}.{os.urandom(6).hex()}.partial"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o755
        )
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except OSError:
        pass  # a concurrent row may have placed -- and be running -- the same file
    finally:
        try:
            temp.unlink()
        except OSError:
            pass
    return target if _sha256_of(target, limit) == expected else None


def _local_pipe_copy(
    data: bytes, repo: str | Path, *, old: bytes, new: bytes, dirname: str, name: str, limit: int
) -> Path | None:
    """``data`` with ``old`` -> ``new`` at ``<runtime>/<dirname>/<sha256 of data>/<name>``.

    ``old`` must occur exactly once; ``new`` is NUL-padded to its length, so
    the copy keeps the source's size.  Anything else, or a copy that cannot be
    placed (:func:`_place_host_file`): ``None``.
    """
    if len(new) > len(old) or data.count(old) != 1:
        return None
    patched = data.replace(old, new.ljust(len(old), b"\0"))
    directory = _local_copy_root(repo, dirname) / hashlib.sha256(data).hexdigest()
    return _place_host_file(directory, name, patched, limit)


def ninja_pipe_state(data: bytes) -> tuple[str, int]:
    """``(state, occurrences of the global pipe format)`` for ninja.exe bytes.

    :data:`NINJA_PIPE_LOCAL` when the global format is absent and a
    ``\\\\.\\pipe\\LOCAL\\`` name is present (the copy, or a ninja built that
    way: accepted as is); :data:`NINJA_PIPE_PATCHABLE` when the global format
    occurs exactly once; :data:`NINJA_PIPE_GLOBAL` otherwise.
    """
    count = data.count(NINJA_GLOBAL_PIPE_FORMAT)
    if count == 0 and _NINJA_LOCAL_PIPE_PREFIX in data:
        return NINJA_PIPE_LOCAL, 0
    return (NINJA_PIPE_PATCHABLE if count == 1 else NINJA_PIPE_GLOBAL), count


def local_pipe_ninja(ninja: str | Path, repo: str | Path) -> Path | None:
    """The ninja an AppContainer row may run for ``ninja``, else ``None``.

    ``ninja`` is resolved first (a WinGet ``Links`` entry is a symlink).  A
    ninja that already uses a LOCAL pipe is returned as is.  One whose global
    pipe format occurs exactly once yields its patched copy at
    ``<repo>/.aiworkhub/runtime/ninja-local-pipe/<sha256 of the source>/ninja.exe``
    -- the same path for every row, so the ``CMAKE_MAKE_PROGRAM`` a configure
    caches stays valid for every later ``cmake --build``.  An existing copy
    with the expected bytes is reused untouched; otherwise the copy is written
    under a temporary name in that directory and ``os.replace``-d into place.
    The source is only ever read.  Unreadable, oversized, a format found zero
    or several times, or a copy that cannot be placed: ``None``.
    """
    source = Path(os.path.realpath(str(ninja)))
    data = _bounded_bytes(source, _MAX_NINJA_BYTES)
    if data is None:
        return None
    state, _count = ninja_pipe_state(data)
    if state == NINJA_PIPE_LOCAL:
        return source
    if state != NINJA_PIPE_PATCHABLE:
        return None
    return _local_pipe_copy(
        data, repo, old=NINJA_GLOBAL_PIPE_FORMAT, new=NINJA_LOCAL_PIPE_FORMAT,
        dirname=NINJA_LOCAL_COPY_DIRNAME, name=_NINJA_COPY_NAME, limit=_MAX_NINJA_BYTES,
    )


def _first_on_path(names: Sequence[str], path: str) -> str | None:
    """The first ``<dir>/<name>.exe`` or ``<dir>/<name>`` file in ``PATH`` order."""
    for directory in _split_path(path):
        for name in names:
            for candidate in (f"{name}.exe", name):
                full = os.path.join(directory, candidate)
                if os.path.isfile(full):
                    return full
    return None


def _path_ninja(env: Mapping[str, str]) -> str | None:
    """The real path of the first ``ninja`` on the row's own ``PATH``."""
    found = _first_on_path(("ninja",), _env_text(env, "PATH"))
    return os.path.realpath(found) if found else None


def _resolve_named_tool(value: str, path: str, cwd: str | Path) -> str | None:
    """The real file ``value`` names for the row, else ``None``.

    Never expanded, never a UNC/device path (no remote host is contacted), and
    never read: only its location is compared.
    """
    if not value or "$" in value or "\0" in value or value.startswith(("\\\\", "//")):
        return None
    anchored = _row_anchored(value, cwd)
    if os.path.isabs(anchored) or "/" in anchored or "\\" in anchored:
        for candidate in (anchored, f"{anchored}.exe"):
            if os.path.isfile(candidate):
                return os.path.realpath(candidate)
        return None
    found = _first_on_path((anchored,), path)
    return os.path.realpath(found) if found else None


def _preset_make_program(tokens: Sequence[str], cwd: str | Path) -> str | None:
    """The active configure preset's ``CMAKE_MAKE_PROGRAM``; ``None`` when it sets none.

    A preset row whose presets cannot be pinned down answers
    ``_UNRESOLVED_PRESET``: what it would name is unknown, never assumed absent.
    """
    try:
        from .worker_workspace_appcontainer_cmake import _configure_preset, _field, _Unresolved
    except ImportError:  # direct-script entrypoint
        from worker_workspace_appcontainer_cmake import (  # type: ignore[no-redef]
            _configure_preset,
            _field,
            _Unresolved,
        )

    try:
        chosen = _configure_preset(list(tokens[1:]), Path(os.path.abspath(str(cwd))))
    except _Unresolved:
        return _UNRESOLVED_PRESET
    if chosen is None:
        return None
    tables, configure, _source_dir = chosen
    presets = {
        name: _preset_cache_variable(preset, _CMAKE_MAKE_PROGRAM)
        for name, preset in tables["configurePresets"].items()
    }
    try:
        return str(_field(presets, configure, _CMAKE_MAKE_PROGRAM))
    except _Unresolved:  # not set, unset by null, or not a string
        return None


def _named_ninja(
    tokens: Sequence[str], env: Mapping[str, str], cwd: str | Path
) -> tuple[str, str, str | None] | None:
    """``(origin, value, real path or None)`` of the ninja a row names, else ``None``.

    In CMake's own precedence: ``-DCMAKE_MAKE_PROGRAM``, then the configure
    preset's (both only where a configure runs), then the build tree's
    ``CMakeCache.txt``; or a ``ninja`` head given by path.  ``None`` means the
    row runs the first ninja on its ``PATH``.
    """
    try:
        from .worker_workspace_appcontainer_cmake import cmake_cache_entries, row_build_dir
    except ImportError:  # direct-script entrypoint
        from worker_workspace_appcontainer_cmake import (  # type: ignore[no-redef]
            cmake_cache_entries,
            row_build_dir,
        )

    if not tokens:
        return None
    head, args, path = tokens[0], list(tokens[1:]), _env_text(env, "PATH")
    stem = PureWindowsPath(head).stem.casefold()
    if stem == "ninja":
        if "/" in head or "\\" in head:
            return "argv", head, _resolve_named_tool(head, path, cwd)
        return None
    if stem != "cmake":
        return None
    if args[:1] != ["--build"]:
        defined = _defined(args, _CMAKE_MAKE_PROGRAM)
        if defined:
            return "define", defined, _resolve_named_tool(defined, path, cwd)
        preset = _preset_make_program(tokens, cwd)
        if preset is not None:
            return "preset", preset, _resolve_named_tool(preset, path, cwd)
    cached = cmake_cache_entries(row_build_dir(tokens, cwd=cwd), (_CMAKE_MAKE_PROGRAM,))
    value = cached.get(_CMAKE_MAKE_PROGRAM, "")
    if value:
        return "cmake_cache", value, _resolve_named_tool(value, path, cwd)
    return None


def _ninja_selection(
    tokens: Sequence[str], env: Mapping[str, str], cwd: str | Path
) -> tuple[str, str] | None:
    """``(generator, selected_by)`` when the row builds with Ninja, else ``None``."""
    try:
        from .worker_workspace_appcontainer_cmake import selected_generator
    except ImportError:  # direct-script entrypoint
        from worker_workspace_appcontainer_cmake import (  # type: ignore[no-redef]
            selected_generator,
        )

    selected = selected_generator(list(tokens), cwd=cwd, env=env)
    if selected is None or not selected[0].strip().casefold().startswith("ninja"):
        return None
    return selected


def _under(path: str | Path, root: str | Path) -> bool:
    return _path_key(str(path)).startswith(_path_key(str(root)) + "\\")


def _with_path_first(env: Mapping[str, str], directory: str) -> Mapping[str, str]:
    """``env`` with ``directory`` first on its ``PATH`` (whatever the key's case)."""
    key = next((name for name in env if name.upper() == "PATH"), "PATH")
    current = str(env.get(key) or "")
    entries = _split_path(current)
    if entries and _path_key(entries[0]) == _path_key(directory):
        return env
    return {**env, key: os.pathsep.join(part for part in (directory, current) if part)}


def appcontainer_ninja_lane(
    argv: Sequence[str], env: Mapping[str, str], cwd: str | Path, *, repo: str | Path
) -> tuple[Mapping[str, str], str | None]:
    """``(row env, copy dir to grant read_execute)`` for one AppContainer row.

    For a row that builds with Ninja, the LOCAL-pipe copy of the ninja its
    ``PATH`` resolves (:func:`local_pipe_ninja`) goes first on that ``PATH``;
    argv is never edited.  Everything else gets ``env`` back as given and
    ``None``: a row that does not use Ninja, a ninja already LOCAL as
    installed, a ninja that cannot be patched, or a row whose ``-D``, preset,
    cache or head names another ninja -- no copy is made for a row that would
    not run it, and :func:`appcontainer_ninja_refusal` names that cause.
    """
    tokens = [str(arg) for arg in argv]
    if _ninja_selection(tokens, env, cwd) is None:
        return env, None
    root = ninja_local_copy_root(repo)
    named = _named_ninja(tokens, env, cwd)
    if named is not None and (named[2] is None or not _under(named[2], root)):
        return env, None
    source = _path_ninja(env)
    copy = local_pipe_ninja(source, repo) if source else None
    if copy is None or not _under(copy, root):
        return env, None
    directory = str(copy.parent)
    return _with_path_first(env, directory), directory


def path_first(env: Mapping[str, str], directory: str | None) -> Mapping[str, str]:
    """``env`` with ``directory`` first on its ``PATH``; ``env`` itself for ``None``."""
    return _with_path_first(env, directory) if directory else env


# ---------------------------------------------------------------------------
# NF-2026-03087: node, npm and npx inside the container, through a LOCAL-pipe copy
# ---------------------------------------------------------------------------

# libuv names every pipe it creates (piped child stdio, IPC, worker pools) from
# this one string in node.exe.  An AppContainer may only create
# ``\\.\pipe\LOCAL\*``; libuv reads the ACCESS_DENIED as a name collision and
# retries forever at 100% CPU.  Measured: six node builds v18-v24 each hold it
# exactly once, and with the copy jest, npm test, vitest's default pool and
# node --test with child processes all exit 0 in 1.5-3 s.
NODE_GLOBAL_PIPE_FORMAT = rb"\\?\pipe\uv\%llu-%lu"
NODE_LOCAL_PIPE_FORMAT = rb"\\.\pipe\LOCAL\%llx"
NODE_LOCAL_COPY_DIRNAME = "node-local-pipe"
NODE_REALPATH_PRELOAD_NAME = "realpath.cjs"
_NODE_COPY_NAME = "node.exe"
_MAX_NODE_BYTES = 256 << 20  # node.exe is ~90 MB
# The head names a row is run through the copy for, by the node it starts.
_NODE_LANE_HEADS = {
    "node": "node", "node.exe": "node",
    "npm": "npm", "npm.cmd": "npm",
    "npx": "npx", "npx.cmd": "npx",
}
# A placed copy, by (source, repo root, source size, source mtime_ns): the copy
# and its size and mtime_ns, or ``None`` for source bytes holding the format
# zero or several times.  Bounded FIFO; an unreadable source or a failed
# placement is never remembered.
_NODE_COPY_CACHE_MAX_ENTRIES = 16
_NODE_COPY_CACHE: dict[tuple[str, str, int, int], tuple[Path, int, int] | None] = {}
_NODE_COPY_CACHE_STATS = {"hits": 0, "misses": 0}
_NODE_COPY_CACHE_LOCK = threading.Lock()
# jest resolves every path through realpath, which a container refuses
# (GetFinalPathNameByHandle, the drive-root lstat).  ``--require``-d into every
# node of the row; plain ASCII, no backslash, so it is written as is.
_PRELOAD_TAIL = "require('module').syncBuiltinESMExports();\n"
_NODE_REALPATH_PRELOAD = """'use strict';
// NF-2026-03087, written by the AIWorkHub host: inside an AppContainer realpath
// answers EPERM or EACCES for a path that exists.  Such a path resolves to
// path.resolve(p).  A refused path that is absent reports that ENOENT; every
// other error passes through unchanged.
const fs = require('fs');
const path = require('path');
const { fileURLToPath } = require('url');
const accessSync = fs.accessSync;
const DENIED = new Set(['EPERM', 'EACCES']);
function settle(error, p, options) {
  if (!error || !DENIED.has(error.code)) return [error, undefined];
  let text;
  try {
    text = p instanceof URL ? fileURLToPath(p) : Buffer.isBuffer(p) ? p.toString() : String(p);
    accessSync(text);
  } catch (failure) {
    return [failure && failure.code === 'ENOENT' ? failure : error, undefined];
  }
  const resolved = path.resolve(text);
  const encoding = typeof options === 'string' ? options : options && options.encoding;
  return [null, encoding === 'buffer' ? Buffer.from(resolved) : resolved];
}
function wrapSync(original) {
  return function realpathSync(p, options) {
    try {
      return original.call(this, p, options);
    } catch (error) {
      const [failure, resolved] = settle(error, p, options);
      if (failure) throw failure;
      return resolved;
    }
  };
}
function wrapCallback(original) {
  return function realpath(p, options, callback) {
    if (typeof options === 'function') {
      callback = options;
      options = undefined;
    }
    return original.call(this, p, options, (error, resolved) => {
      if (!error) return callback(error, resolved);
      const [failure, answer] = settle(error, p, options);
      if (failure) return callback(failure);
      return callback(null, answer);
    });
  };
}
const promiseRealpath = fs.promises.realpath;
const realpathSync = wrapSync(fs.realpathSync);
realpathSync.native = wrapSync(fs.realpathSync.native);
const realpath = wrapCallback(fs.realpath);
realpath.native = wrapCallback(fs.realpath.native);
fs.realpathSync = realpathSync;
fs.realpath = realpath;
fs.promises.realpath = async function realpath(p, options) {
  try {
    return await promiseRealpath.call(this, p, options);
  } catch (error) {
    const [failure, resolved] = settle(error, p, options);
    if (failure) throw failure;
    return resolved;
  }
};
""" + _PRELOAD_TAIL
# NF-2026-03115: Bun (opencode, kilo) lstat-walks every ancestor of the cwd
# from the drive root, which a container refuses (EPERM lstat 'D:\\'); config
# discovery stops only at ENOENT.  Outside the cwd and the home a refusal is
# reported as the ENOENT the walk expects; inside either it stays EPERM or
# EACCES.  Only the error the process itself sees changes; nothing is granted.
_OPENCODE_ABSENT_BLOCK = """const os = require('os');
const ROOTS = [process.cwd(), os.homedir()].map((root) => path.resolve(root).toLowerCase() + path.sep);
function outside(p) {
  const text = (path.resolve(p instanceof URL ? fileURLToPath(p) : String(p)) + path.sep).toLowerCase();
  return !ROOTS.some((root) => text.startsWith(root));
}
function absent(error, name, p) {
  if (!error || !DENIED.has(error.code) || typeof p === 'number' || !outside(p)) return error;
  return Object.assign(new Error(`ENOENT: no such file or directory, ${name} '${p}'`), {
    code: 'ENOENT', errno: -4058, syscall: name, path: String(p),
  });
}
for (const name of ['access', 'lstat', 'stat', 'open', 'opendir', 'readdir', 'readFile', 'readlink']) {
  const sync = fs[name + 'Sync'];
  const callback = fs[name];
  const promise = fs.promises[name];
  if (sync) fs[name + 'Sync'] = function (p, ...rest) {
    try { return sync.call(this, p, ...rest); } catch (error) { throw absent(error, name, p); }
  };
  if (callback) fs[name] = function (p, ...rest) {
    const done = rest.pop();
    if (typeof done !== 'function') return callback.call(this, p, ...rest, done);
    return callback.call(this, p, ...rest, (error, ...value) => done(absent(error, name, p), ...value));
  };
  if (promise) fs.promises[name] = async function (p, ...rest) {
    try { return await promise.call(this, p, ...rest); } catch (error) { throw absent(error, name, p); }
  };
}
"""
assert _NODE_REALPATH_PRELOAD.endswith(_PRELOAD_TAIL)
OPENCODE_APPCONTAINER_PRELOAD = (
    _NODE_REALPATH_PRELOAD.removesuffix(_PRELOAD_TAIL) + _OPENCODE_ABSENT_BLOCK + _PRELOAD_TAIL
)
OPENCODE_APPCONTAINER_PRELOAD_NAME = "opencode-appcontainer-preload.cjs"
_MAX_OPENCODE_PRELOAD_BYTES = 1 << 16


def node_local_copy_root(repo: str | Path) -> Path:
    """Where the LOCAL-pipe node copies of ``repo`` live, one dir per source digest."""
    return _local_copy_root(repo, NODE_LOCAL_COPY_DIRNAME)


def node_local_copy_cache_info() -> dict[str, int]:
    """``hits``, ``misses`` and ``entries`` of the placed-copy cache (measured hit rate)."""
    with _NODE_COPY_CACHE_LOCK:
        return {**_NODE_COPY_CACHE_STATS, "entries": len(_NODE_COPY_CACHE)}


def _stat_key(path: str | Path) -> tuple[int, int] | None:
    try:
        status = os.stat(path)
    except OSError:
        return None
    return status.st_size, status.st_mtime_ns


def local_pipe_node(node: str | Path, repo: str | Path) -> Path | None:
    """The LOCAL-pipe copy of ``node``, else ``None``.

    ``<repo>/.aiworkhub/runtime/node-local-pipe/<sha256 of the source>/node.exe``,
    placed exactly as :func:`local_pipe_ninja` places its copy: same length,
    written once under a temporary name and ``os.replace``-d, a correct copy
    reused untouched, the source only ever read.  Unreadable, over
    ``_MAX_NODE_BYTES``, or the format found zero or several times: ``None``.
    A placed copy is remembered by the path, size and mtime_ns of the source
    and of the copy, so a repeated row does not read ~90 MB again; so is a
    format count other than one, a fact about those very source bytes.  An
    oversized source is refused from its size alone; an unreadable source or
    a copy that could not be placed is rechecked on every call.
    """
    source = Path(os.path.realpath(str(node)))
    source_stat = _stat_key(source)
    if source_stat is None or source_stat[0] > _MAX_NODE_BYTES:
        return None
    root = os.path.normcase(str(Path(repo).resolve()))
    key = (os.path.normcase(str(source)), root, *source_stat)
    with _NODE_COPY_CACHE_LOCK:
        known = key in _NODE_COPY_CACHE
        cached = _NODE_COPY_CACHE.get(key)
    if known and (cached is None or _stat_key(cached[0]) == cached[1:]):
        with _NODE_COPY_CACHE_LOCK:
            _NODE_COPY_CACHE_STATS["hits"] += 1
        return None if cached is None else cached[0]
    with _NODE_COPY_CACHE_LOCK:
        _NODE_COPY_CACHE_STATS["misses"] += 1
    data = _bounded_bytes(source, _MAX_NODE_BYTES)
    if data is None:
        return None
    entry: tuple[Path, int, int] | None = None
    if data.count(NODE_GLOBAL_PIPE_FORMAT) == 1:
        copy = _local_pipe_copy(
            data, repo, old=NODE_GLOBAL_PIPE_FORMAT, new=NODE_LOCAL_PIPE_FORMAT,
            dirname=NODE_LOCAL_COPY_DIRNAME, name=_NODE_COPY_NAME, limit=_MAX_NODE_BYTES,
        )
        copy_stat = _stat_key(copy) if copy is not None else None
        if copy is None or copy_stat is None:
            return None  # not placed: rechecked next time
        entry = (copy, *copy_stat)
    with _NODE_COPY_CACHE_LOCK:
        while len(_NODE_COPY_CACHE) >= _NODE_COPY_CACHE_MAX_ENTRIES:
            _NODE_COPY_CACHE.pop(next(iter(_NODE_COPY_CACHE)))
        _NODE_COPY_CACHE[key] = entry
    return None if entry is None else entry[0]


def _node_realpath_preload(directory: Path) -> Path | None:
    """The realpath preload beside the copy, placed like the copy itself."""
    payload = _NODE_REALPATH_PRELOAD.encode("utf-8")
    return _place_host_file(directory, NODE_REALPATH_PRELOAD_NAME, payload, _MAX_NODE_BYTES)


def opencode_appcontainer_preload(directory: Path) -> Path | None:
    """The opencode-family Bun preload in ``directory``, placed like the node one, else ``None``."""
    payload = OPENCODE_APPCONTAINER_PRELOAD.encode("utf-8")
    return _place_host_file(
        directory, OPENCODE_APPCONTAINER_PRELOAD_NAME, payload, _MAX_OPENCODE_PRELOAD_BYTES
    )


def _node_copy_answers(source: str | Path, copy: Path) -> bool:
    """Whether the copy prints the source's own non-empty ``--version`` on the host."""
    version = _appcontainer_node_version(str(source))
    return bool(version) and _appcontainer_node_version(str(copy)) == version


def _node_options_with_preload(existing: str, preload: Path) -> str:
    """``existing`` kept, plus ``--require "<preload>"`` once and the preserve-symlinks flags.

    Forward slashes inside double quotes: node's NODE_OPTIONS parser keeps a
    quoted path with spaces whole, and a backslash there is an escape.
    """
    require = f'--require "{preload.as_posix()}"'
    base = existing.strip()
    if require not in base:
        base = " ".join(part for part in (base, require) if part)
    return _appcontainer_node_options(base) or base


# NF-2026-03092: node resolves a ``--require`` preload through trySelf, which walks
# up from the working directory to the nearest package.json.  A tree without one
# lets that walk leave the granted tree and meet an ancestor's file the container
# may not read.  The request root (the tree's parent, which the lane grants
# read-only and which holds only ``worktree`` and ``home``) is the first
# directory above the tree, so a minimal package.json there ends the walk inside
# what the lane owns.  Nothing is written into the tree and nothing above the
# tree is ever stat-ed, opened, copied or granted.
NODE_SCOPE_MARKER_NAME = "package.json"
_NODE_SCOPE_MARKER = b"{}\n"


def is_node_scope_marker(directory: str | Path) -> bool:
    """Whether ``directory/package.json`` is exactly the lane's own scope marker."""
    return _sha256_of(
        Path(directory) / NODE_SCOPE_MARKER_NAME, len(_NODE_SCOPE_MARKER)
    ) == hashlib.sha256(_NODE_SCOPE_MARKER).digest()


def node_package_scope_marker(
    scratch: str | Path, worktree: str | Path, cwd: str | Path
) -> Path | None:
    """Place ``scratch/package.json`` when the walk from ``cwd`` would leave ``worktree``, else ``None``.

    Only when ``scratch`` is the parent of ``worktree``, ``cwd`` lies in
    ``worktree`` and no ``package.json`` exists from ``cwd`` up to the
    ``worktree`` root (a tree with its own root package.json is left exactly as
    it is).  Only directories inside the tree are looked at.  A different file
    already at the target is never replaced.
    """
    tree = Path(os.path.abspath(worktree))
    if os.path.normcase(str(tree.parent)) != os.path.normcase(os.path.abspath(scratch)):
        return None
    walk = []
    here = Path(os.path.abspath(cwd))
    while os.path.normcase(str(here)) != os.path.normcase(str(tree)):
        if here.parent == here:
            return None  # cwd is outside the tree: nothing to say about its walk
        walk.append(here)
        here = here.parent
    if any(os.path.lexists(directory / NODE_SCOPE_MARKER_NAME) for directory in (*walk, tree)):
        return None
    target = Path(os.path.abspath(scratch)) / NODE_SCOPE_MARKER_NAME
    if os.path.lexists(target) and not is_node_scope_marker(target.parent):
        return None
    return _place_host_file(target.parent, NODE_SCOPE_MARKER_NAME, _NODE_SCOPE_MARKER, 64)


def _npm_entrypoint(kind: str, head: str, path: str, cwd: str | Path) -> tuple[str, str] | None:
    """``(node.exe, <kind>-cli.js)`` of the standard npm install ``head`` names, else ``None``.

    The layout ``quality_evidence._windows_native_command_argv`` runs for
    ``npm.cmd`` -- the wrapper's adjacent node.exe and
    ``node_modules/npm/bin/npm-cli.js`` -- and its npx twin; a bare head is
    looked up as ``<kind>.cmd`` on the row's own ``PATH``.
    """
    if "$" in head or "\0" in head or head.startswith(("\\\\", "//")):
        return None
    anchored = _row_anchored(head, cwd)
    if os.path.isabs(anchored) or "/" in anchored or "\\" in anchored:
        candidates = [anchored, f"{anchored}.cmd"]
    else:
        candidates = [os.path.join(entry, f"{kind}.cmd") for entry in _split_path(path)]
    found = next((name for name in candidates if os.path.isfile(name)), None)
    wrapper = Path(os.path.realpath(found)) if found else None
    if wrapper is None or wrapper.name.casefold() != f"{kind}.cmd":
        return None
    node = wrapper.parent / _NODE_COPY_NAME
    cli = wrapper.parent / "node_modules" / "npm" / "bin" / f"{kind}-cli.js"
    if not (node.is_file() and cli.is_file()) or node.is_symlink() or cli.is_symlink():
        return None
    return str(node), str(cli)


def request_owned_path(path: str | Path, repo: str | Path, *roots: str | Path) -> bool:
    """Whether ``path`` really lies where a request can write: ``roots`` or ``<repo>/.aiworkhub``.

    A program there may be the candidate's own, so the host never runs it, not
    even for ``--version``.  Links and 8.3 names are resolved first.
    """
    real = os.path.realpath(str(path))
    return any(
        _under(real, os.path.realpath(str(root))) for root in (Path(repo) / ".aiworkhub", *roots)
    )


def appcontainer_node_lane(
    argv: Sequence[str], env: Mapping[str, str], cwd: str | Path, *, repo: str | Path,
    request_roots: Sequence[str | Path] = (),
) -> tuple[Mapping[str, str], list[str], str | None]:
    """``(row env, argv, copy dir to grant read_execute)`` for one AppContainer row.

    For a row whose head is node, npm or npx, the node it starts -- argv[0]
    itself, the node.exe beside a standard ``npm.cmd``/``npx.cmd`` (then run
    as ``<copy> <kind>-cli.js``), else the first node on the row's own
    ``PATH`` -- is replaced by its LOCAL-pipe copy (:func:`local_pipe_node`):
    the copy runs, its directory goes first on ``PATH`` and ``NODE_OPTIONS``
    gains ``--require`` of the realpath preload beside it, after whatever the
    row already set.  Everything else -- another head, no node, a node that
    cannot be patched, or a copy that does not answer ``--version`` with the
    source's version -- gets ``env`` back as given, argv unchanged and ``None``.
    """
    tokens = [str(arg) for arg in argv]
    kind = _NODE_LANE_HEADS.get(PureWindowsPath(tokens[0]).name.casefold()) if tokens else None
    if kind is None:
        return env, tokens, None
    path = _env_text(env, "PATH")
    entry = _npm_entrypoint(kind, tokens[0], path, cwd) if kind != "node" else None
    source = entry[0] if entry else _resolve_named_tool(
        tokens[0] if kind == "node" else "node", path, cwd
    )
    if source and _under(source, node_local_copy_root(repo)):
        copy: Path | None = Path(source)  # already the copy (a lane env first on PATH)
    elif source and request_owned_path(source, repo, *request_roots):
        return env, tokens, None  # maybe the candidate's own binary: container only
    else:
        copy = local_pipe_node(source, repo) if source else None
    if source is None or copy is None or not _node_copy_answers(source, copy):
        return env, tokens, None
    preload = _node_realpath_preload(copy.parent)
    if preload is None:
        return env, tokens, None
    directory = str(copy.parent)
    if kind == "node":
        tokens = [str(copy), *tokens[1:]]
    elif entry is not None:
        tokens = [str(copy), entry[1], *tokens[1:]]
    lane_env = dict(_with_path_first(env, directory))
    lane_env[_NODE_OPTIONS] = _node_options_with_preload(
        str(env.get(_NODE_OPTIONS) or ""), preload
    )
    return lane_env, tokens, directory


def _ninja_refusal_cause(
    tokens: Sequence[str], env: Mapping[str, str], cwd: str | Path
) -> str | None:
    """Why the ninja this row really runs is not a LOCAL-pipe one, else ``None``.

    A ``-D``, preset, cache or path head that names a ninja is the cause
    whenever it is not the LOCAL-pipe ninja first on ``PATH``: the lane makes
    no copy for such a row, so its PATH ninja says nothing about the remedy.
    """
    path_ninja = _path_ninja(env)
    data = _bounded_bytes(path_ninja) if path_ninja is not None else None
    state, count = ninja_pipe_state(data) if data is not None else ("unreadable", 0)
    named = _named_ninja(tokens, env, cwd)
    if named is None:
        if path_ninja is None:
            return "ninja_from=path ninja=None: no ninja resolves on the row's PATH"
        if state != NINJA_PIPE_LOCAL:
            return (
                f"ninja_from=path ninja={path_ninja!r}: the first ninja on PATH is not a "
                f"LOCAL-pipe ninja ({state}, global pipe format found {count} time(s)); "
                "the lane copies only a readable ninja.exe holding that format exactly "
                "once (ninja 1.12/1.13): put such a ninja first on PATH"
            )
        return None
    origin, value, resolved = named
    if (
        state == NINJA_PIPE_LOCAL
        and resolved is not None
        and path_ninja is not None
        and _path_key(resolved) == _path_key(path_ninja)
    ):
        return None
    return (
        f"ninja_from={origin} ninja={value!r}: not the LOCAL-pipe ninja first on PATH "
        f"({path_ninja!r}); {_NINJA_ORIGIN_REMEDY[origin]}"
    )


def appcontainer_ninja_refusal(
    argv: Sequence[str], env: Mapping[str, str], cwd: str | Path
) -> str | None:
    """``ninja_named_pipe_appcontainer: selected_by=... ninja_from=...`` or ``None``.

    ``argv`` is the command itself (a launcher's trampoline already peeled
    off).  The selection is read the way CMake reads it -- ``-G``, the build
    tree's cached generator, the configure preset, ``CMAKE_GENERATOR`` -- or a
    ``ninja`` head that runs a build.  Such a row passes only when the ninja it
    really runs uses a LOCAL pipe: the first ninja on its ``PATH`` is the
    lane's copy (or LOCAL as installed), and no ``-DCMAKE_MAKE_PROGRAM``,
    preset, existing ``CMakeCache.txt`` or path head names another.  Otherwise
    ninja would die on ``CreateNamedPipe`` (see :func:`ninja_pipe_denied`), so
    the refusal comes before spawn and names which source chose the other
    ninja (``ninja_from``) and the remedy.
    """
    tokens = [str(arg) for arg in argv]
    selected = _ninja_selection(tokens, env, cwd)
    if selected is None:
        return None
    cause = _ninja_refusal_cause(tokens, env, cwd)
    if cause is None:
        return None
    generator, source = selected
    return (
        f"{NINJA_NAMED_PIPE_APPCONTAINER}: selected_by={source} "
        f"generator={generator!r} {cause}; {NINJA_REFUSAL_HINT}"
    )


def _env_text(env: Mapping[str, str], name: str) -> str:
    return next((str(value) for key, value in env.items() if key.upper() == name), "").strip()


def _defined(args: Sequence[str], key: str) -> str:
    """The value of ``-D<key>[:TYPE]=value`` (or ``-D <key>=value``); last wins."""
    found = ""
    for index, token in enumerate(args):
        if token == "-D":
            body = args[index + 1] if index + 1 < len(args) else ""
        elif token.startswith("-D"):
            body = token[2:]
        else:
            continue
        name, separator, value = body.partition("=")
        if separator and name.split(":", 1)[0] == key:
            found = value
    return found.strip().strip('"')


def _row_anchored(value: str, cwd: str | Path) -> str:
    """A relative tool path (one with a separator) joined to the row's ``cwd``.

    NF-2026-02670 review: never resolved against the host process's cwd, so the
    file vetted is the file granted.  A bare name or absolute path is unchanged.
    """
    if value and not os.path.isabs(value) and ("\\" in value or "/" in value):
        return os.path.join(str(cwd), value)
    return value


def _cached_tool_on_path(value: str, path: str) -> str:
    """``value`` (a ``CMakeCache.txt`` tool entry) if ``PATH`` names that tool, else ``""``.

    NF-2026-02670 review (security): the build tree's cache is written by the
    container itself, and the tool it names gets a persistent ``read_execute``
    grant on its root.  A cached compiler or make program is therefore believed
    only when its bare file name resolves on the row's ``PATH`` to the same real
    file; anything else reads as uncached, so nothing is granted for it and the
    build itself names what it could not find.  Declared ``-D`` argv is trusted
    and never passes through here.
    """
    if not value:
        return ""
    by_value = shutil.which(value, path=path)
    by_name = shutil.which(PureWindowsPath(value).name, path=path)
    if not by_value or not by_name:
        return ""
    if _path_key(os.path.realpath(by_value)) != _path_key(os.path.realpath(by_name)):
        return ""
    return value


def _preset_cache_variable(preset: Mapping[str, object], key: str) -> dict[str, object]:
    """``preset`` reduced to ``inherits`` and its own ``key`` cache variable, if set.

    CMake inherits cache variables one by one, and an explicit ``null`` unsets
    an inherited one, so each is looked up as a field of its own.
    """
    view: dict[str, object] = {"inherits": preset.get("inherits", [])}
    variables = preset.get("cacheVariables")
    if isinstance(variables, Mapping) and key in variables:
        value = variables[key]
        view[key] = value.get("value") if isinstance(value, Mapping) else value
    return view


def _preset_tool_values(tokens: Sequence[str], cwd: str | Path) -> dict[str, str] | None:
    """``{cache key: raw value}`` the row's active CMake preset sets for each
    ``_NATIVE_TOOLS`` key, unexpanded and unresolved.

    ``{}`` when the row names no preset; ``None`` when it names one that cannot
    be pinned down (NF-2026-03066: then nobody can say the preset leaves the
    compiler to PATH, so the LLVM lane never edits that row's PATH).
    """
    try:
        from .worker_workspace_appcontainer_cmake import (
            _configure_preset,
            _field,
            _load_presets,
            _option_value,
            _Unresolved,
        )
    except ImportError:  # direct-script entrypoint
        from worker_workspace_appcontainer_cmake import (  # type: ignore[no-redef]
            _configure_preset,
            _field,
            _load_presets,
            _option_value,
            _Unresolved,
        )

    args = list(tokens[1:])
    base = Path(os.path.abspath(str(cwd)))
    try:
        if PureWindowsPath(tokens[0]).stem.casefold() == "ctest":
            preset = _option_value(args, "--preset")
            if not preset or _option_value(args, "--test-dir"):
                return {}
            tables = _load_presets(base)
            configure = _field(tables["testPresets"], preset, "configurePreset")
        else:
            chosen = _configure_preset(args, base)
            if chosen is None:
                return {}
            tables, configure, _source_dir = chosen
    except _Unresolved:
        return None
    values: dict[str, str] = {}
    for key, _variable, _defaults in _NATIVE_TOOLS:
        presets = {
            name: _preset_cache_variable(preset, key)
            for name, preset in tables["configurePresets"].items()
        }
        try:
            values[key] = _field(presets, configure, key)
        except _Unresolved:  # not set, unset by null, or not a string
            continue
    return values


def _preset_registered_tools(
    tokens: Sequence[str], path: str, cwd: str | Path
) -> dict[str, str]:
    """``{cache key: tool}`` the row's active CMake preset names under a registered root.

    NF-2026-02847.  The candidate writes ``CMakePresets.json`` and a tool named
    here gets a persistent ``read_execute`` grant on its root, so a tool counts
    only when its resolved path lies under a root the operator registered in the
    canonical ``toolchains.json``.  A preset that cannot be pinned down, a value
    holding a macro, and a registry that cannot be read all add nothing.  The
    values are :func:`_preset_tool_values`.
    """
    named: dict[str, str] = {}
    for key, value in (_preset_tool_values(tokens, cwd) or {}).items():
        if "$" in value or "\0" in value:
            continue  # $env{}, ${sourceDir}, ...: not expanded, not guessed
        if value.startswith(("\\\\", "//")):
            continue  # UNC/device path: never probed, so no remote host is contacted
        found = shutil.which(_row_anchored(value, cwd), path=path)
        if found:
            named[key] = found
    if not named:
        return {}
    try:
        from .toolchain_registry import _under, load_registry

        roots = [root for toolchain in load_registry().toolchains for root in toolchain.roots]
    except Exception:  # no readable registry vouches for a tool, so none is added
        return {}
    return {key: tool for key, tool in named.items() if _under(Path(tool), roots)}


# NF-2026-03066: where a native row's tool comes from.  Only TOOL_FROM_PATH --
# CMake's default names looked up on PATH -- is a choice the lane may change by
# editing PATH (:func:`appcontainer_llvm_path_lane`); every other one is explicit.
TOOL_FROM_ARGV = "argv"
TOOL_FROM_DEFINE = "define"
TOOL_FROM_PRESET = "preset"
TOOL_FROM_CACHE = "cmake_cache"
TOOL_FROM_ENV = "env"
TOOL_FROM_PATH = "path"


def _native_tool_names(
    tokens: Sequence[str], env: Mapping[str, str], cwd: str | Path
) -> list[tuple[str, str, str]]:
    """``(cache key, origin, name)`` for each tool a native-head row names.

    The head first (key ``""``, :data:`TOOL_FROM_ARGV`), then for cmake and
    ctest the selection :func:`native_toolchain_tools` documents, each with the
    ``TOOL_FROM_*`` source that chose it.  Names are not resolved here.
    """
    head = PureWindowsPath(tokens[0]).stem.casefold()
    names: list[tuple[str, str, str]] = [("", TOOL_FROM_ARGV, tokens[0])]
    if head not in _CMAKE_FAMILY_STEMS:
        return names
    try:
        from .worker_workspace_appcontainer_cmake import (
            cmake_cache_entries,
            is_build_output_row,
            row_build_dir,
        )
    except ImportError:  # direct-script entrypoint
        from worker_workspace_appcontainer_cmake import (  # type: ignore[no-redef]
            cmake_cache_entries,
            is_build_output_row,
            row_build_dir,
        )
    if not (head == "ctest" or is_build_output_row(tokens)):
        return names
    path = _env_text(env, "PATH")
    cached = cmake_cache_entries(
        row_build_dir(tokens, cwd=cwd), (key for key, _env, _names in _NATIVE_TOOLS)
    )
    configure = head == "cmake" and tokens[1:2] != ["--build"] and not cached
    preset_tools = _preset_registered_tools(tokens, path, cwd)
    for key, variable, defaults in _NATIVE_TOOLS:
        defined = _row_anchored(_defined(tokens[1:], key), cwd)
        preset_tool = "" if defined else preset_tools.get(key, "")  # -D wins in CMake
        if preset_tool:
            names.append((key, TOOL_FROM_PRESET, preset_tool))
        origin, chosen = TOOL_FROM_DEFINE, defined
        if not chosen:
            origin = TOOL_FROM_CACHE
            chosen = _cached_tool_on_path(_row_anchored(cached.get(key, ""), cwd), path)
        if not chosen and configure and not preset_tool:
            from_env = _env_text(env, variable) if variable else ""
            origin = TOOL_FROM_ENV if from_env else TOOL_FROM_PATH
            chosen = from_env or next(
                (name for name in defaults if shutil.which(name, path=path)), ""
            )
        chosen = _row_anchored(chosen, cwd)
        if chosen:
            names.append((key, origin, chosen if os.path.isfile(chosen) else chosen.split()[0]))
    return names


def native_toolchain_tools(
    argv: Sequence[str], env: Mapping[str, str], cwd: str | Path
) -> list[str]:
    """The native tools ``argv`` executes, resolved to real paths on its ``PATH``.

    Only for a native head (``NATIVE_TOOLCHAIN_EXECUTABLES``): the head
    itself, and for cmake and ctest the C and C++ compilers and the make
    program as well -- from ``-D``, else the build tree's ``CMakeCache.txt``
    (``cmake --build`` and ctest run what the configure cached, and ctest's
    test binaries load the compiler's runtime DLLs) plus whatever the active
    preset names under a registered root (:func:`_preset_registered_tools`),
    else, for a configure with no cache yet, ``CC``/``CXX`` or the first of
    CMake's default names on ``PATH``.  A name that resolves nowhere is
    skipped: the build itself then names what it could not find.  Off Windows
    nothing is planned.  The selection is :func:`_native_tool_names`.
    """
    tokens = [str(arg) for arg in argv]
    if not is_windows() or not tokens:
        return []
    if PureWindowsPath(tokens[0]).stem.casefold() not in NATIVE_TOOLCHAIN_EXECUTABLES:
        return []
    path = _env_text(env, "PATH")
    resolved: list[str] = []
    seen: set[str] = set()
    for _key, _origin, name in _native_tool_names(tokens, env, cwd):
        found = shutil.which(name, path=path)
        if not found:
            continue
        real = os.path.realpath(found)
        key = _path_key(real)
        if key not in seen:
            seen.add(key)
            resolved.append(real)
    return resolved


def native_toolchain_roots(
    argv: Sequence[str], env: Mapping[str, str], cwd: str | Path
) -> list[tuple[str, str]]:
    """``(install root, tool)`` for each tool of :func:`native_toolchain_tools`.

    The root is the parent of a ``bin`` directory -- where a MinGW, LLVM or
    MSYS2 toolchain keeps the headers, libraries and runtime DLLs its drivers
    load -- and otherwise the tool's own directory.  Deduped, first tool wins.
    """
    roots: list[tuple[str, str]] = []
    seen: set[str] = set()
    for tool in native_toolchain_tools(argv, env, cwd):
        directory = Path(tool).parent
        root = directory.parent if directory.name.casefold() == "bin" else directory
        key = _path_key(str(root))
        if key and key not in seen:
            seen.add(key)
            roots.append((str(root), tool))
    return roots


# ---------------------------------------------------------------------------
# NF-2026-02670: refuse an LLVM driver that cannot start inside the container
# ---------------------------------------------------------------------------

LLVM_LONG_PATH_APPCONTAINER = "llvm_long_path_appcontainer"
LLVM_REFUSAL_HINT = (
    "an LLVM driver expands its own executable path at startup (InitLLVM -> "
    "GetLongPathNameW), which looks each 8.3-shaped path component up in its "
    "parent directory; an AppContainer may not list that directory, so the "
    "driver prints '<path>: Permission denied' and exits 1 before compiling "
    "anything (measured inside the container: GetLongPathNameW fails with Win32 "
    "error 5).  The missing grant is list-directory on that parent -- a volume "
    "root or user-profile ancestor this lane never rewrites -- so run this build "
    "in the host lane (host_commands), or install the toolchain where every "
    "8.3-shaped component has a listable parent (under Program Files, or in a "
    "directory under the drive root whose own name is not 8.3-shaped)"
)
# LLVM's own drivers and tools: clang, clang++, clang-cl, clang-<N>,
# <triple>-clang, clang-tidy, ld.lld, lld-link, llvm-*.
_LLVM_TOOL_STEM = re.compile(
    r"(?:.+-)?clang(?:\+\+|-.+)?|ld\.lld|lld(?:-link)?|llvm-.+", re.IGNORECASE
)
# A GCC-named driver: GNU GCC itself, or an llvm-mingw clang-target-wrapper of
# the same name that runs the versioned clang driver beside it.
_GCC_DRIVER_STEM = re.compile(r"(?:.+-)?(?:gcc|g\+\+|cc|c\+\+|cpp)", re.IGNORECASE)
_LLVM_DRIVER_BESIDE = "clang-[0-9]*.exe"
# GNU GCC also installs its driver under a versioned name
# (``x86_64-w64-mingw32-gcc-14.2.0.exe``) and llvm-mingw installs none, so one
# marks a GNU driver even in a ``bin`` that also holds a clang.
_GNU_DRIVER_BESIDE = "*gcc-[0-9]*.exe"
# What GetLongPathNameW treats as a possible short name and so looks up in the
# parent (measured: ``Users``, ``Windows``, ``Dev`` fail where ``Program Files``
# passes): a base of 1-8 and an extension of 0-3 characters legal in 8.3.
_SHORT_NAME_CHAR = r'[^\s.+,;=\[\]"*?<>|/\\:]'
_SHORT_NAME_SHAPE = re.compile(rf"{_SHORT_NAME_CHAR}{{1,8}}(?:\.{_SHORT_NAME_CHAR}{{0,3}})?")


def is_llvm_driver(tool: str) -> bool:
    """Whether running ``tool`` starts an LLVM driver (and so InitLLVM).

    An LLVM tool by its stem, or a GCC-named driver whose directory holds the
    versioned ``clang-<N>.exe`` it wraps (llvm-mingw) and no versioned GNU
    driver.
    """
    path = PureWindowsPath(tool)
    if _LLVM_TOOL_STEM.fullmatch(path.stem):
        return True
    if not _GCC_DRIVER_STEM.fullmatch(path.stem):
        return False
    # Path(tool), not the PureWindowsPath: off Windows that one renders a POSIX
    # directory with backslashes and the glob below would see nothing.
    directory = Path(tool).parent
    return any(directory.glob(_LLVM_DRIVER_BESIDE)) and not any(
        directory.glob(_GNU_DRIVER_BESIDE)
    )


def llvm_unlistable_parent(tool: str, listable: Iterable[str]) -> tuple[str, str] | None:
    """``(parent, component)`` for the first 8.3-shaped component of ``tool``'s
    path whose parent is not inside a ``listable`` tree, else ``None``.

    ``listable`` holds the trees the container may list: the system trees ALL
    APPLICATION PACKAGES reads and the toolchain roots the launch grants.  A
    volume root is never among them.
    """
    keys = [_path_key(root) for root in listable if root and _path_key(root)]
    parts = PureWindowsPath(tool).parts
    for index in range(1, len(parts)):
        if not _SHORT_NAME_SHAPE.fullmatch(parts[index]):
            continue
        parent = str(PureWindowsPath(*parts[:index]))
        key = _path_key(parent)
        if not any(key == root or key.startswith(f"{root}\\") for root in keys):
            return parent, parts[index]
    return None


def appcontainer_llvm_refusal(
    argv: Sequence[str],
    env: Mapping[str, str],
    cwd: str | Path,
    *,
    listable: Callable[[], Iterable[str]],
) -> str | None:
    """``llvm_long_path_appcontainer: tool=... cannot list ...`` when ``argv``
    would start an LLVM driver that cannot start inside the container.

    The tools are a cmake/make/compiler row's :func:`native_toolchain_tools`
    plus an LLVM-named head; a ctest row only runs what was already built.
    ``listable`` is asked only once an LLVM driver is found.  Like
    :func:`appcontainer_ninja_refusal`, the point is a named refusal before
    spawn instead of the driver's bare ``Permission denied``.
    """
    tokens = [str(arg) for arg in argv]
    if not is_windows() or not tokens:
        return None
    stem = PureWindowsPath(tokens[0]).stem
    if stem.casefold() == "ctest":
        return None
    tools = native_toolchain_tools(tokens, env, cwd)
    if _LLVM_TOOL_STEM.fullmatch(stem):
        head = shutil.which(tokens[0], path=_env_text(env, "PATH"))
        if head:
            tools.append(os.path.realpath(head))
    drivers = [tool for tool in tools if is_llvm_driver(tool)]
    if not drivers:
        return None
    trees = list(listable())
    for tool in drivers:
        blocked = llvm_unlistable_parent(tool, trees)
        if blocked is not None:
            parent, component = blocked
            return (
                f"{LLVM_LONG_PATH_APPCONTAINER}: tool={tool!r} cannot list "
                f"{parent!r} to expand {component!r}; {LLVM_REFUSAL_HINT}"
            )
    return None


# ---------------------------------------------------------------------------
# NF-2026-03066: skip an unstartable compiler that only default PATH lookup reaches
# ---------------------------------------------------------------------------

# The row result field naming the PATH directories the lane removed.
LLVM_PATH_SKIPPED_FIELD = "llvm_path_skipped"
# What a cmake row also runs from PATH: a directory holding one of these is
# never removed, so the row is refused by name instead.
_LLVM_SKIP_KEPT_TOOLS = ("cmake", "ctest", "ninja")
_COMPILER_KEYS = ("CMAKE_C_COMPILER", "CMAKE_CXX_COMPILER")


def _path_default_compilers(
    tokens: Sequence[str], env: Mapping[str, str], cwd: str | Path
) -> dict[str, str]:
    """``{cache key: PATH hit}`` for each compiler a cmake configure reaches only
    through CMake's default names on ``PATH`` -- no ``-D``, preset, cache,
    ``CC``/``CXX`` or command head names it (:data:`TOOL_FROM_PATH`)."""
    if PureWindowsPath(tokens[0]).stem.casefold() != "cmake":
        return {}
    path = _env_text(env, "PATH")
    found: dict[str, str] = {}
    for key, origin, name in _native_tool_names(tokens, env, cwd):
        if key in _COMPILER_KEYS and origin == TOOL_FROM_PATH:
            hit = shutil.which(name, path=path)
            if hit:
                found[key] = hit
    return found


def _without_path_entry(env: Mapping[str, str], directory: str) -> Mapping[str, str]:
    """``env`` with every ``PATH`` entry naming ``directory`` removed (any key case)."""
    key = next((name for name in env if name.upper() == "PATH"), "PATH")
    target = _path_key(directory)
    kept = [entry for entry in _split_path(str(env.get(key) or "")) if _path_key(entry) != target]
    return {**env, key: os.pathsep.join(kept)}


def appcontainer_llvm_path_lane(
    argv: Sequence[str],
    env: Mapping[str, str],
    cwd: str | Path,
    *,
    listable: Callable[[Mapping[str, str]], Iterable[str]],
) -> tuple[Mapping[str, str], tuple[str, ...]]:
    """``(row env, PATH directories removed)`` for one AppContainer row.

    A cmake configure whose C or C++ compiler is only CMake's first default
    name on ``PATH`` (:data:`TOOL_FROM_PATH`) and is an LLVM driver the
    container cannot start (:func:`llvm_unlistable_parent` against
    ``listable(env)``, asked again for each candidate env) loses the ``PATH``
    entry ``shutil.which`` found it in, so CMake finds the next compiler; the
    loop is bounded by the ``PATH`` entry count.  ``env`` comes back unchanged,
    with nothing removed, so :func:`appcontainer_llvm_refusal` refuses the row
    by name, when the compiler was chosen explicitly (``-D``, ``CC``/``CXX``,
    a preset that sets a compiler or cannot be resolved, ``CMakeCache.txt``,
    command head: never skipped), when a compiler would be left with no
    startable one on ``PATH``, when the entry also holds cmake, ctest or ninja,
    or when the pruned env would move an explicitly named tool or still be
    refused.  Off Windows nothing changes.
    """
    tokens = [str(arg) for arg in argv]
    if not is_windows() or not tokens:
        return env, ()
    wanted = _path_default_compilers(tokens, env, cwd)
    if not wanted:
        return env, ()
    preset = _preset_tool_values(tokens, cwd)
    if preset is None or any(key in preset for key in _COMPILER_KEYS):
        return env, ()  # the preset chose (or may choose) the compiler: refused by name
    current = env
    removed: list[str] = []
    for _attempt in range(len(_split_path(_env_text(env, "PATH"))) + 1):
        compilers = _path_default_compilers(tokens, current, cwd)
        if compilers.keys() != wanted.keys():
            return env, ()  # no startable compiler left for a key: refused by name
        trees: list[str] | None = None
        blocked = None
        for hit in compilers.values():
            real = os.path.realpath(hit)
            if not is_llvm_driver(real):
                continue
            if trees is None:
                trees = list(listable(current))
            if llvm_unlistable_parent(real, trees) is not None:
                blocked = os.path.dirname(hit)
                break
        if blocked is None:
            return _verified_path_skip(tokens, env, current, cwd, removed, listable)
        if any(shutil.which(name, path=blocked) for name in _LLVM_SKIP_KEPT_TOOLS):
            return env, ()  # the row needs that directory: refused by name
        candidate = _without_path_entry(current, blocked)
        if _env_text(candidate, "PATH") == _env_text(current, "PATH"):
            return env, ()  # not reached through a PATH entry: refused by name
        current = candidate
        removed.append(blocked)
    return env, ()


def _explicit_tool_keys(
    tokens: Sequence[str], env: Mapping[str, str], cwd: str | Path
) -> dict[tuple[str, str, str], str]:
    """``{(key, origin, name): real path key}`` for every tool not chosen by default
    PATH lookup (``""`` where it resolves nowhere)."""
    path = _env_text(env, "PATH")
    resolved: dict[tuple[str, str, str], str] = {}
    for entry in _native_tool_names(tokens, env, cwd):
        if entry[1] != TOOL_FROM_PATH:
            hit = shutil.which(entry[2], path=path)
            resolved[entry] = _path_key(os.path.realpath(hit)) if hit else ""
    return resolved


def _verified_path_skip(
    tokens: Sequence[str],
    env: Mapping[str, str],
    current: Mapping[str, str],
    cwd: str | Path,
    removed: Sequence[str],
    listable: Callable[[Mapping[str, str]], Iterable[str]],
) -> tuple[Mapping[str, str], tuple[str, ...]]:
    """``(current, removed)`` only when the pruned env changes nothing but the
    default compilers and passes :func:`appcontainer_llvm_refusal`; otherwise
    ``(env, ())``, so the row is refused by name on the env it came with."""
    if not removed:
        return env, ()
    if _explicit_tool_keys(tokens, current, cwd) != _explicit_tool_keys(tokens, env, cwd):
        return env, ()  # an explicitly named tool would move or vanish
    if appcontainer_llvm_refusal(tokens, current, cwd, listable=lambda: listable(current)):
        return env, ()
    return current, tuple(removed)
