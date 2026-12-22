"""Per-test execution recorder for changed-lines test selection (NF-2026-02054, card A).

Opt in with ``python -m pytest -p aiworkhub.test_impact_recorder``. For every test id
the recorder keeps:

* ``code`` -- the repository code objects the test executed. A ``sys.monitoring``
  ``PY_START`` callback returns ``DISABLE`` after the first hit and every recording
  window re-arms it with ``restart_events``, so each code object costs one callback
  per test;
* ``reads`` -- the repository non-Python files the test opened for reading (an
  ``open`` audit hook, ``sys.addaudithook``);
* ``children`` -- for a test that launched a child Python interpreter running
  repository code (``subprocess.Popen`` audit event), the child's entry modules.
  What the child ran is opaque to this process, so the selector re-runs the test
  whenever the static import closure of those entries changed. A child that cannot
  be narrowed is ``*``, re-run for any change: a shell (``shell=True``), a console
  script or other launcher, ``os.spawn*``/``os.system``/``os.fork`` (their audit
  events), and a multiprocessing process of any start method (``BaseProcess.start``
  is watched: spawn and forkserver raise no audit event).

Module-level code is deliberately not recorded per test: it runs once per process,
inside whichever test or collection step imported the module first, so recording it
would make the map depend on test order and on how xdist split the run. The selector
derives "imported the module" from the static import closure of the test file and of
the files whose code the test executed, which is the same for every split. What runs
while a repository module body is on the stack is instead recorded process-wide: the
functions it called (``import_time``) and the data files it opened (``import_reads``),
so an edit of either selects the importers. The setup of a fixture wider than function
scope is recorded per fixture definition; a new parameter's setup replaces the previous
one and each test is credited with the setup live when it ran. Teardown is recorded for
function-scope fixtures only: a wider
fixture's finalizers run after whichever test a worker happened to run last, so they
are attributed to no test.

xdist workers each write a shard; the controller -- the only process under ``-n 0``
-- merges the shards into one map with sorted keys and no worker or time fields, so
``-n 0`` and ``-n 4`` produce byte-identical maps. The map is written only from a
session that ran the whole configured suite: a deselected, path-narrowed, stopped,
interrupted or collection-erroring session leaves the previous map untouched and the
terminal summary says why. Everything is written under
``.aiworkhub/runtime/test_impact/`` of the pytest rootdir, except the worker shards of a
run whose tree cannot hold them (a sandbox granting it read-only, NF-2026-02619): those go
to ``<HOME or temp>/aiworkhub-test-impact/<tree key>/shards``, and the controller's last output
line (``SHARD_REPORT_PREFIX``) names the directory and every process's write outcome.

Nothing under ``.git``, ``.aiworkhub``, ``.venv`` and the like is recorded, wherever they
sit in the path, nor anything under the top-level untracked ``.scratch/`` (a nested
``.scratch`` directory is tracked content: NF-2026-01154), nor anything under the
session's ``--basetemp`` when it lies in the repository: a test's ``tmp_path`` output has
no blob at any base, so as a recorded read, code file or child script it would select its
test in every selection (NF-2026-01148). A release cut's basetemp is
``.scratch/release/VERSION/b``; each xdist worker's is its ``popen-gwN`` directory there.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import sysconfig
import tempfile
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import CodeType
from typing import Any, NamedTuple

import pytest

from . import test_impact_select as _select
from .platform_io import is_windows, lock_fd, lock_file_open_flags, unlock_fd

SHARD_SCHEMA_ID = "aiworkhub.test_impact.shard.v3"
TOOL_NAME = "aiworkhub.test_impact_recorder"
_PLUGIN_NAME = "aiworkhub_test_impact_recorder"
# sys.monitoring reserves ids 0 (debugger), 1 (coverage), 2 (profiler) and
# 5 (optimizer) by convention; 3 and 4 are unassigned, so they are tried first.
_TOOL_IDS = (3, 4, 2, 5)
# Never recorded at any depth. The top-level ``.scratch/`` (a release cut's pytest basetemp,
# NF-2026-01148) is skipped by the selector's shared predicate ``is_scratch`` instead.
_NOT_RECORDED_PARTS = frozenset(
    {".git", ".aiworkhub", "__pycache__", "site-packages", ".venv", "venv", ".tox", "node_modules"}
)
# Opening these is importing, not reading data. A ``.py`` open is importing only while the
# import machinery loads the module (NF-2026-02561): any other read of a source file is data.
_NATIVE_CODE_SUFFIXES = frozenset({".pyc", ".pyo", ".pyd", ".so", ".dll", ".dylib", ".pth"})
_SOURCE_SUFFIX = ".py"
_PYTEST_REWRITE_HOOK = "/_pytest/assertion/rewrite.py"


def _is_import_machinery_open(frame: Any) -> bool:
    """Whether an open is the import system loading a module, judged from the opener's frames.

    Walks up from the open until the first module body: a ``<frozen importlib...>`` frame
    (SourceFileLoader.get_data) or pytest's assertion-rewrite hook between the open and that
    body means the loader is reading the source it is about to execute. A frame that is none
    of those is a plain read, so anything unrecognised is recorded rather than dropped.
    """
    while frame is not None:
        code = frame.f_code
        if code.co_name == "<module>":
            return False
        name = code.co_filename
        if name.startswith("<frozen importlib") or name.replace("\\", "/").endswith(_PYTEST_REWRITE_HOOK):
            return True
        frame = frame.f_back
    return False


_WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_TRUNC
_OPTIONS_WITH_VALUE = frozenset({"-W", "-X", "--check-hash-based-pycs"})
_EXITS_BEFORE_RUNNING = frozenset({"-V", "-VV", "--version", "-h", "-?", "--help"})
_UNSEEN = object()
# Children this process cannot narrow (NF-2026-02219): shells and script hosts run any
# command, and these audit events start a child without a subprocess.Popen event --
# os.spawn* forks on POSIX. _winapi.CreateProcess counts only outside subprocess.
_SHELLS = frozenset(
    {"sh", "bash", "dash", "zsh", "ksh", "csh", "tcsh", "fish", "ash", "busybox", "cmd", "powershell", "pwsh"}
)
_SCRIPT_SUFFIXES = frozenset({".bat", ".cmd", ".ps1", ".sh"})
# Native programs that run the program their argv names; one naming nothing resolvable is unseen.
_WRAPPERS = frozenset(
    {
        "env", "timeout", "nice", "nohup", "ionice", "stdbuf", "time", "taskset", "chrt", "setsid",
        "sudo", "doas", "xargs", "flock", "strace", "ltrace", "valgrind", "uv", "uvx", "pipx", "poetry",
        "pipenv", "pdm", "hatch", "rye", "pixi", "conda", "mamba", "micromamba", "tox", "nox", "start",
    }
)
_UNOBSERVED_CHILD_EVENTS = frozenset(
    {"os.fork", "os.forkpty", "os.spawn", "os.posix_spawn", "os.system", "os.startfile", "_winapi.CreateProcess"}
)
_CHILD_EVENTS = _UNOBSERVED_CHILD_EVENTS | {"subprocess.Popen"}
# Functions that start a child with no audit event at all, by co_qualname -> package
# directory: multiprocessing's spawn and forkserver launch through _posixsubprocess.
_UNAUDITED_LAUNCHERS = {"BaseProcess.start": "multiprocessing"}
# Windows console scripts are .exe launchers; POSIX ones are #! scripts, read instead.
_LAUNCHER_DIRECTORY_CHECK = is_windows()
# A session is complete only if every test ran: failures are recorded, an interrupted,
# erroring or empty session is not.
_COMPLETE_EXIT_STATUSES = frozenset({int(pytest.ExitCode.OK), int(pytest.ExitCode.TESTS_FAILED)})
# Command-line options that skip tests without a pytest_deselected call.
_NARROWING_OPTIONS = frozenset(
    {"--ignore", "--ignore-glob", "--lf", "--last-failed", "--sw", "--stepwise", "--sw-skip", "--stepwise-skip"}
)
# Option destinations under which pytest reports tests without running their bodies.
_NO_RUN_OPTIONS = (("collectonly", "collect_only"), ("setuponly", "setup_only"), ("setupplan", "setup_plan"))


class RecorderError(RuntimeError):
    """A shard the controller cannot merge; the map is left as it was."""


@dataclass
class _Sink:
    code: set[str] = field(default_factory=set)
    reads: set[str] = field(default_factory=set)
    children: set[str] = field(default_factory=set)
    errors: int = 0
    # NF-2026-02542: why ``errors`` counted, ``<phase or audit event>:<exception type>`` -> count.
    reasons: dict[str, int] = field(default_factory=dict)

    def fail(self, reason: str) -> None:
        """Count one error that makes the record incomplete, with its named reason."""
        self.errors += 1
        self.reasons[reason] = self.reasons.get(reason, 0) + 1

    def absorb(self, other: _Sink) -> None:
        self.code |= other.code
        self.reads |= other.reads
        self.children |= other.children
        self.errors += other.errors
        for reason, count in other.reasons.items():
            self.reasons[reason] = self.reasons.get(reason, 0) + count

    def row(self, test_file: str) -> dict[str, Any]:
        row: dict[str, Any] = {
            "file": test_file,
            "code": sorted(self.code),
            "reads": sorted(self.reads),
            "children": sorted(self.children),
            "incomplete": self.errors > 0,
        }
        if self.errors > 0 and self.reasons:
            row[_select.INCOMPLETE_REASONS_KEY] = {reason: self.reasons[reason] for reason in sorted(self.reasons)}
        return row


def incomplete_reasons(row: Mapping[str, Any]) -> dict[str, int]:
    """The well-formed ``INCOMPLETE_REASONS_KEY`` counts of a decoded row; {} without them."""
    found = row.get(_select.INCOMPLETE_REASONS_KEY)
    if not isinstance(found, Mapping):
        return {}
    return {
        reason: count
        for reason, count in found.items()
        if isinstance(reason, str) and isinstance(count, int) and not isinstance(count, bool) and count > 0
    }


def function_qualname(qualname: str) -> str:
    """The enclosing function of a lambda, comprehension or genexpr code object."""
    parts = qualname.split(".")
    while len(parts) > 1 and parts[-1].startswith("<"):
        parts.pop()
    return ".".join(parts)


def _within(directory: str, folded: str) -> bool:
    """Whether the normcased absolute path ``folded`` lies strictly under ``directory``."""
    return folded.startswith(os.path.normcase(directory) + os.sep)


def _under(roots: Iterable[str], absolute: str, skipped: Iterable[str] = ()) -> str | None:
    folded = os.path.normcase(absolute)
    if any(_within(place, folded) for place in skipped):
        return None
    for root in roots:
        if _within(root, folded):
            parts = absolute[len(root) + 1 :].split(os.sep)
            relative = "/".join(parts)
            skipped_part = not _NOT_RECORDED_PARTS.isdisjoint(parts)
            return None if skipped_part or _select.is_scratch(relative) else relative
    return None


def repo_relative(roots: Iterable[str], path: str, *, skipped: Iterable[str] = ()) -> str | None:
    """``path`` relative to the repository with "/" separators, or None outside it.

    A path under a ``skipped`` directory -- the session's basetemp, normcased
    (:meth:`ImpactRecorder.skip_basetemp`) -- is none either, unless it is a link whose
    real path is a repository path.
    """
    roots, skipped = tuple(roots), tuple(skipped)
    absolute = os.path.abspath(path)
    found = _under(roots, absolute, skipped)
    return found if found is not None else _under(roots, os.path.realpath(absolute), skipped)


def _writes(mode: object, flags: object) -> bool:
    if isinstance(mode, str):
        return any(letter in mode for letter in "wax")
    return isinstance(flags, int) and bool(flags & _WRITE_FLAGS)


def _is_python(program: str) -> bool:
    name = os.path.basename(program).lower()
    if name.startswith(("python", "pypy")):
        return True
    executable = os.path.normcase(os.path.abspath(sys.executable))
    return bool(program) and os.path.normcase(os.path.abspath(program)) == executable


def split_windows_command_line(text: str) -> list[str]:
    """Split ``text`` by the Microsoft C runtime rules, the inverse of ``list2cmdline``.

    Spaces and tabs outside quotes separate words. 2n backslashes before a quote give
    n backslashes and the quote toggles; 2n+1 give n backslashes and a literal quote;
    backslashes not before a quote are literal.
    """
    words: list[str] = []
    current: list[str] = []
    in_word = in_quotes = False
    index = 0
    while index < len(text):
        char = text[index]
        if char in " \t" and not in_quotes:
            if in_word:
                words.append("".join(current))
                current.clear()
                in_word = False
            index += 1
            continue
        in_word = True
        if char == "\\":
            end = index
            while end < len(text) and text[end] == "\\":
                end += 1
            count = end - index
            if end < len(text) and text[end] == '"':
                current.append("\\" * (count // 2))
                if count % 2:
                    current.append('"')
                    end += 1
            else:
                current.append("\\" * count)
            index = end
            continue
        if char == '"':
            in_quotes = not in_quotes
        else:
            current.append(char)
        index += 1
    if in_word:
        words.append("".join(current))
    return words


def _split_posix_command_line(text: str) -> list[str]:
    return shlex.split(text, posix=True)


_split_command_line: Callable[[str], list[str]] = (
    split_windows_command_line if is_windows() else _split_posix_command_line
)


def _launcher_directories() -> frozenset[str]:
    places = (os.path.dirname(sys.executable), sysconfig.get_path("scripts"))
    return frozenset(os.path.normcase(os.path.abspath(place)) for place in places if place)


def _locate(program: str, cwd: str, env: object) -> str | None:
    if os.path.dirname(program):
        candidate = os.path.join(cwd, program)
        return candidate if os.path.isfile(candidate) else None
    search = env.get("PATH") if isinstance(env, Mapping) else None
    return shutil.which(program, path=search) or shutil.which(program)


def _console_script(found: str | None, named: str | None = None) -> bool:
    """Whether a program launches the interpreter: a ``#!`` script on POSIX, an ``.exe``
    beside the interpreter or in its Scripts directory on Windows.

    ``found`` is the resolved file; ``named``, the path Popen was given, is judged by
    its directory when it does not resolve.
    """
    target = found or named
    if _LAUNCHER_DIRECTORY_CHECK and target:
        place = os.path.dirname(os.path.abspath(target))
        if os.path.normcase(place) in _launcher_directories():
            return True
    if found is None:
        return False
    with open(found, "rb") as handle:
        return handle.read(2) == b"#!"


def runs_unseen_code(program: str, args: list[str], cwd: str, env: object) -> bool:
    """Whether a non-Python program can start Python code this process cannot narrow.

    A shell (``shell=True``) or script host runs whatever its command line says, and a
    console script launches the interpreter. A native program can start either from its
    argv (``env``, ``timeout``, ``nice``, ``uv run``): an argv word that is an
    interpreter or a console script makes the child unseen, and a known wrapper whose
    argv names no program this process can resolve is unseen too, never dropped. A
    program that does not exist starts nothing: Popen raises first.
    """
    stem, suffix = os.path.splitext(os.path.basename(program).lower())
    if stem in _SHELLS or suffix in _SCRIPT_SUFFIXES or any(_is_python(word) for word in args):
        return True
    found = _locate(program, cwd, env)
    if _console_script(found, os.path.join(cwd, program)):
        return True
    if found is None:
        return False
    located = [_locate(word, cwd, env) for word in args if word and not word.startswith("-")]
    if any(_console_script(place) for place in located if place is not None):
        return True
    return stem in _WRAPPERS and all(place is None for place in located)


def _inside_subprocess() -> bool:
    """Whether subprocess.Popen is starting this child: its own audit event recorded it."""
    frame = sys._getframe(1)
    while frame is not None:
        code = frame.f_code
        if code.co_name == "_execute_child" and os.path.basename(code.co_filename) == "subprocess.py":
            return True
        frame = frame.f_back
    return False


def _is_unaudited_launcher(code: CodeType) -> bool:
    if code.co_qualname not in _UNAUDITED_LAUNCHERS:
        return False
    package = os.path.basename(os.path.dirname(code.co_filename))
    return package == _UNAUDITED_LAUNCHERS[code.co_qualname]


def _testpaths(config: pytest.Config) -> list[Path]:
    root = config.rootpath
    found: list[Path] = []
    for entry in config.getini("testpaths"):
        pattern = str(root / entry)
        magic = any(char in entry for char in "*?[")
        matches = glob.glob(pattern, recursive=True) if magic else [pattern]
        found += [Path(match).resolve() for match in sorted(matches) if os.path.exists(match)]
    return found or [root.resolve()]


def narrowed_invocation(config: pytest.Config) -> list[str]:
    """Why the command line selects less than the configured suite, if it does."""
    gaps = sorted(
        {
            f"option:{word.split('=', 1)[0]}"
            for word in config.invocation_params.args
            if word.split("=", 1)[0] in _NARROWING_OPTIONS
        }
    )
    if getattr(getattr(config, "args_source", None), "name", "") == "TESTPATHS":
        return gaps
    here = Path(config.invocation_params.dir)
    if any("::" in arg for arg in config.args):
        gaps.append("explicit_test_ids")
    targets = [(here / arg.split("::", 1)[0]).resolve() for arg in config.args]
    if not all(any(t == p or t in p.parents for t in targets) for p in _testpaths(config)):
        gaps.append("explicit_paths")
    return gaps


def _encode(payload: Any) -> bytes:
    return (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _write_json(path: Path, payload: Any) -> None:
    """Stage beside ``path``, then replace it atomically: readers see the old or the new bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        staged.write_bytes(_encode(payload))
        os.replace(staged, path)
    except BaseException:
        staged.unlink(missing_ok=True)  # the previous file is untouched
        raise


def shard_directory(root: Path) -> Path:
    return _select.map_directory(root) / _select.SHARD_DIRECTORY_NAME


# NF-2026-02619: xdist ``workerinput`` / ``workeroutput`` keys -- the controller's shard
# directory going to each worker, and each worker's write outcome coming back.
SHARD_DIRECTORY_INPUT = "aiworkhub_test_impact_shard_directory"
SHARD_OUTCOME_OUTPUT = "aiworkhub_test_impact_shard_outcome"
_MAX_REPORTED_SHARD_ERRORS = 8


def fallback_shard_directory(root: Path, base: str | os.PathLike[str] | None = None) -> Path:
    """``<base>/FALLBACK_SHARD_PARENT/<shard_root_key(root)>/shards``.

    ``base`` defaults to the run's ``HOME``, else ``USERPROFILE`` (Windows hosts that
    set no ``HOME``), else the system temp. Not ``TMP``: a
    validation runner hands each run a private temp it removes when the command exits,
    before the shards are harvested, while the request's HOME (granted writable to the
    sandboxed run) lives until the workspace is cleaned up.
    """
    if base is None:
        base = os.environ.get("HOME") or os.environ.get("USERPROFILE") or tempfile.gettempdir()
    return Path(base) / _select.FALLBACK_SHARD_PARENT / _select.shard_root_key(root) / _select.SHARD_DIRECTORY_NAME


def writable_shard_directory(root: Path) -> tuple[Path | None, tuple[str, ...]]:
    """The first of ``root``'s own and its fallback shard directory this process can write.

    Probed by creating the directory and one file in it, so a read-only tree (the
    Windows AppContainer grants the request directories read_execute) moves the run's
    shards to :func:`fallback_shard_directory` instead of failing each worker's write.
    Returns the directory, or None, and every refused place with its error type.
    """
    refused: list[str] = []
    for directory in (shard_directory(root), fallback_shard_directory(root)):
        probe = directory / f".probe.{os.getpid()}.tmp"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            probe.write_bytes(b"")
            probe.unlink()
        except OSError as exc:
            refused.append(f"{directory}:{type(exc).__name__}")
            continue
        return directory, tuple(refused)
    return None, tuple(refused)


def clear_shards(root: Path, *, directory: Path | None = None) -> None:
    directory = shard_directory(root) if directory is None else Path(directory)
    if directory.is_dir():
        for shard in directory.glob("*.json"):
            shard.unlink()


class MergeResult(NamedTuple):
    """The map written by :func:`merge_shards`, or why the previous map was kept."""

    map_path: Path | None
    reason: str | None


class _ShardRead(NamedTuple):
    rows: dict[str, _Sink]
    files: dict[str, str]
    import_time: set[str]
    import_reads: dict[str, set[str]]
    gaps: set[str]


def _read_shards(shards: Iterable[Path]) -> _ShardRead:
    """The worker shards' rows (one per test id, absorbed across shards) and process-wide records."""
    read = _ShardRead({}, {}, set(), {}, set())
    for shard in shards:
        payload = json.loads(shard.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("schema_id") != SHARD_SCHEMA_ID:
            raise RecorderError(f"shard_schema_mismatch:{shard.name}")
        read.gaps.update(payload["gaps"])
        for nodeid, row in payload["tests"].items():
            read.files[nodeid] = row["file"]
            sink = read.rows.setdefault(nodeid, _Sink())
            sink.absorb(
                _Sink(
                    set(row["code"]), set(row["reads"]), set(row["children"]), int(row["incomplete"]),
                    incomplete_reasons(row),
                )
            )
        read.import_time.update(payload["import_time"])
        for data_path, modules in payload["import_reads"].items():
            read.import_reads.setdefault(data_path, set()).update(modules)
    return read


def _references(row: Mapping[str, Any]) -> set[str]:
    """The repository paths one decoded test row depends on: file, code files, reads, children."""
    found = {str(row["file"])}
    found.update(str(item).split("::", 1)[0] for item in row["code"])
    found.update(str(path) for path in row["reads"])
    found.update(str(path) for path in row["children"] if path != _select.WHOLE_REPOSITORY)
    return found


def _path_digests(root: Path, paths: Iterable[str]) -> dict[str, str]:
    base = Path(root).resolve()
    digests = {}
    for path in sorted(paths):
        target = (base / path).resolve()
        # Shard paths are candidate-written; the recorder only stores repo-relative ones, so
        # a rooted, '..' or symlinked path escaping the root is refused, never read.
        if not target.is_relative_to(base):
            raise RecorderError(f"shard_path_outside_root:{path[:200]}")
        digests[path] = _select.content_digest(target.read_bytes() if target.is_file() else None)
    return digests


@contextmanager
def map_lock(root: Path) -> Iterator[None]:
    """Hold the map directory's exclusive advisory ``map.json.lock`` (NF-2026-02560).

    Both map writers -- the full-suite merge below and :func:`merge_request_shard` -- hold
    it around their write, so an incremental merge never interleaves with a full refresh.
    """
    directory = _select.map_directory(root)
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / MAP_LOCK_NAME, lock_file_open_flags())
    try:
        lock_fd(fd, blocking=True)
        try:
            yield
        finally:
            unlock_fd(fd)
    finally:
        os.close(fd)


def _consume_shards(shards: Iterable[Path]) -> None:
    """Delete exactly these session shard files (NF-2026-02979); one that will not go is skipped.

    Callers pass the paths they globbed and read, so per-request subdirectories are never
    touched. A leftover is bounded: the next controller session start clears it.
    """
    for shard in shards:
        try:
            shard.unlink()
        except OSError:
            pass


def merge_shards(
    root: Path, gaps: Iterable[str] = (), reported: Iterable[str] | None = None,
    *, directory: Path | None = None,
) -> MergeResult:
    """Merge every shard into the map, but only from a session that ran the whole suite.

    ``gaps`` are the controller's reasons the session was partial; each shard adds its
    worker's, and a ``reported`` test with no shard row (a crashed worker) is one too.
    A partial map would forget every test that did not run -- the selector would then
    see them as unmapped at best -- so the previous map is left untouched and the
    reason returned. A complete session overwrites the whole map (the periodic full
    refresh a release cut runs). ``directory`` is where the session wrote its shards
    (:func:`writable_shard_directory`); the map itself is always ``root``'s.
    """
    directory = shard_directory(root) if directory is None else Path(directory)
    shards = sorted(directory.glob("*.json")) if directory.is_dir() else []
    if not shards:
        return MergeResult(None, "no_shards")
    read = _read_shards(shards)
    rows, files = read.rows, read.files
    partial = set(gaps) | read.gaps
    unrecorded = set(reported or ()) - set(rows)
    if unrecorded:
        partial.add(f"unrecorded_tests:{len(unrecorded)}")
    if partial:
        return MergeResult(None, f"{_select.PARTIAL_SESSION_REASON}:" + ",".join(sorted(partial)))
    objects = sorted({item for sink in rows.values() for item in sink.code})
    index = {item: position for position, item in enumerate(objects)}
    referenced: set[str] = {item.split("::", 1)[0] for item in read.import_time} | set(read.import_reads)
    tests: dict[str, Any] = {}
    for nodeid in sorted(rows):
        row = rows[nodeid].row(files[nodeid])
        referenced.update(_references(row))
        row["code"] = [index[item] for item in row["code"]]
        tests[nodeid] = row
    digests = _path_digests(Path(root), referenced)
    map_path = _select.map_directory(root) / _select.MAP_FILE_NAME
    merged: dict[str, Any] = {
        "schema_id": _select.SCHEMA_ID,
        "objects": objects,
        "tests": tests,
        "digests": digests,
        "import_time": sorted(read.import_time),
        "import_reads": {path: sorted(read.import_reads[path]) for path in sorted(read.import_reads)},
    }
    # NF-2026-02559: where the selector finds the recorded content to classify drift since
    # this recording; outside a git checkout it is omitted and the selector walks history.
    commit = _select.head_commit(Path(root))
    if commit is not None:
        merged[_select.RECORDED_COMMIT_KEY] = commit
    # NF-2026-02542: the same commit, only when the recorded tree was exactly it, so the
    # accept lane can select from it: every change since recording is then in its diff.
    head = _select.verified_head(Path(root), commit, digests)
    if head is not None:
        merged[_select.RECORDED_HEAD_KEY] = head
    with map_lock(root):
        _write_json(map_path, merged)
    # NF-2026-02979: only a complete merge consumes the session's shards. A partial session
    # (every neighbour run) leaves them for the harvest (:func:`write_request_shard`), and
    # the controller clears leftovers once at the next session start.
    _consume_shards(shards)
    return MergeResult(map_path, None)


def stamp_recorded_head(root: Path, commit: str | None = None) -> str | None:
    """Write ``commit`` as the map's ``recorded_head`` when the recorded tree is it (NF-2026-02742).

    ``commit`` defaults to ``root``'s ``HEAD``. A release cut records before its release
    commit exists, so the merge's ``verified_head`` saw the bumped files differ from the
    commit it had checked out and wrote no ``recorded_head``; once the release commit
    exists the same check (:func:`test_impact_select.verified_head`) is run against it.
    When it holds, ``recorded_commit`` and ``recorded_head`` both become that commit (the
    recorded content is then at that commit); the map is otherwise left byte-identical.
    Returns the stamped commit, or None for a missing or foreign map, a tree that is not
    that commit, or any git error.
    """
    root = Path(root)
    target = _select.head_commit(root) if commit is None else commit
    if target is None:
        return None
    map_path = _select.map_directory(root) / _select.MAP_FILE_NAME
    if not map_path.is_file():
        return None
    with map_lock(root):
        payload, _problem = _select.load_map(map_path)
        digests = payload.get("digests") if payload is not None else None
        if payload is None or not isinstance(digests, Mapping):
            return None
        head = _select.verified_head(root, target, digests)
        if head is None:
            return None
        if (
            payload.get(_select.RECORDED_HEAD_KEY) != head
            or payload.get(_select.RECORDED_COMMIT_KEY) != head
        ):
            payload[_select.RECORDED_COMMIT_KEY] = head
            payload[_select.RECORDED_HEAD_KEY] = head
            _write_json(map_path, payload)
    return head


# -- NF-2026-02560: incremental refresh from finalization neighbour runs ------------------
#
# A finalization neighbour run loads this recorder on the candidate snapshot; its worker
# shards are harvested into ``shards/<request_id>/<tree digest>.json`` of the canonical
# checkout (:func:`write_request_shard`), and accept merges that one file into the map
# (:func:`merge_request_shard`). Overhead measured before wiring, on one real neighbour
# batch (tests/test_accept_neighbour_tests_nf01814.py, -n 0, best of two runs per arm on
# the shared Windows host): 5.63 s plain vs 6.79 s recorded, +20.6% -- under the card's 25%
# bar, so the neighbour stage records every test it runs, not only stale-row tests.

REQUEST_SHARD_SCHEMA_ID = "aiworkhub.test_impact.request_shard.v1"
MAP_LOCK_NAME = "map.json.lock"
# Beside the shard in a request directory: the task it belongs to, so a later request of
# the same task supersedes it.
REQUEST_TASK_FILE = "task"
# Request directories kept at once; on every write the oldest beyond it are evicted (a
# rejected or abandoned request whose task never runs again is removed only this way).
MAX_REQUEST_SHARDS = 64
# A larger request shard is neither written nor merged.
MAX_REQUEST_SHARD_BYTES = 64 * 1024 * 1024
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


class RefreshResult(NamedTuple):
    """The file one refresh step wrote (with its test count), or the reason it wrote none.

    ``dropped`` (NF-2026-02707): shard rows a merge left out because they touched a path
    the accepted tree moved; named in ``to_json`` only when there were any.
    """

    path: Path | None
    reason: str | None
    tests: int = 0
    dropped: int = 0

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "path": None if self.path is None else str(self.path),
            "reason": self.reason,
            "tests": self.tests,
        }
        if self.dropped:
            payload["dropped"] = self.dropped
        return payload


def request_shard_directory(root: Path, request_id: str) -> Path:
    """``<map dir>/shards/<request_id>``; a request id that is no plain name is refused."""
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        raise RecorderError(f"request_id_invalid:{str(request_id)[:64]!r}")
    return shard_directory(root) / request_id


def tree_digest(digests: Mapping[str, str]) -> str:
    """The tree as one shard recorded it: sha256 over its sorted ``path -> content digest``."""
    text = "".join(f"{path}\0{digests[path]}\n" for path in sorted(digests))
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def discard_request_shard(root: Path, request_id: str) -> bool:
    """Delete one request's shard directory (reject, supersede, or after its merge)."""
    directory = request_shard_directory(root, request_id)
    if not directory.exists():
        return False
    shutil.rmtree(directory)
    return True


def _request_directories(root: Path) -> list[Path]:
    parent = shard_directory(root)
    return sorted(entry for entry in parent.iterdir() if entry.is_dir()) if parent.is_dir() else []


def _supersede_task(root: Path, request_id: str, task_id: str) -> None:
    """Delete the shards of the task's earlier requests: only its newest candidate can land."""
    if not task_id:
        return
    for entry in _request_directories(root):
        if entry.name == request_id:
            continue
        try:
            owner = (entry / REQUEST_TASK_FILE).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if owner == task_id:
            shutil.rmtree(entry, ignore_errors=True)


def _evict_request_shards(root: Path, keep: str) -> None:
    entries = _request_directories(root)
    excess = len(entries) - MAX_REQUEST_SHARDS
    if excess <= 0:
        return

    def age(entry: Path) -> float:
        try:
            return entry.stat().st_mtime
        except OSError:
            return 0.0

    oldest = sorted((e for e in entries if e.name != keep), key=lambda e: (age(e), e.name))
    for entry in oldest[:excess]:
        shutil.rmtree(entry, ignore_errors=True)


def prune_decided_request_shards(root: Path, is_decided: Callable[[str], bool]) -> int:
    """Remove request shard directories whose task is decided; returns how many (NF-2026-02979).

    A directory is removed only when its ``REQUEST_TASK_FILE`` names a task and
    ``is_decided(task_id)`` is true. Fail closed: a missing, unreadable or empty task file,
    or a predicate that raises or answers anything but true, keeps the directory.
    """
    removed = 0
    for entry in _request_directories(root):
        try:
            owner = (entry / REQUEST_TASK_FILE).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            continue
        if not owner:
            continue
        try:
            decided = is_decided(owner) is True
        except Exception:  # noqa: BLE001 - an unanswerable lifecycle is never "decided"
            continue
        if decided:
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    return removed


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def harvest_directory(
    tree: Path, report: Mapping[str, Any] | None
) -> tuple[Path, bool, str | None]:
    """NF-2026-02619: where a recorded run in ``tree`` left its worker shards.

    ``report`` is the run's decoded ``SHARD_REPORT_PREFIX`` line. Without one it is the
    tree's own shard directory. A reported directory is taken only when it is that one or
    ``tree``'s :func:`fallback_shard_directory` under some temp root (absolute, the
    ``FALLBACK_SHARD_PARENT/<shard_root_key(tree)>/shards`` tail); anything else is the
    named reason. Returns ``(directory, is_fallback, reason)``.
    """
    own = shard_directory(tree)
    named = report.get("directory") if isinstance(report, Mapping) else None
    if not named:
        return own, False, None
    reported = Path(str(named))
    if _same_path(reported, own):
        return own, False, None
    if (
        reported.is_absolute()
        and reported.name == _select.SHARD_DIRECTORY_NAME
        and reported.parent.name == _select.shard_root_key(tree)
        and reported.parent.parent.name == _select.FALLBACK_SHARD_PARENT
    ):
        return reported, True, None
    return own, False, f"shard_directory_unverified:{str(named)[:200]}"


def _report_summary(report: Mapping[str, Any] | None) -> str:
    """Whether and where the recorder said it wrote, for a missing-shard reason."""
    if not isinstance(report, Mapping):
        return "no_report"
    errors = ";".join(str(error) for error in report.get("errors") or ())
    refused = ";".join(str(place) for place in report.get("refused") or ())
    return (
        f"written={report.get('written')}:failed={report.get('failed')}"
        f":errors={errors[:300]}:refused={refused[:300]}"
    )


def write_request_shard(
    tree: Path, root: Path, *, request_id: str, task_id: str = "",
    report: Mapping[str, Any] | None = None,
) -> RefreshResult:
    """Harvest a recorded neighbour run in ``tree`` into one request shard under ``root``.

    ``tree`` is the candidate snapshot the run executed in; its worker shards are where
    the run's ``report`` says (:func:`harvest_directory`, NF-2026-02619). ``root`` is the
    canonical checkout. Each recorded test's row is kept as recorded (code
    by name), with the content digest in ``tree`` of every path the rows reference; the
    file is named by :func:`tree_digest` of those digests. The run's session gaps are not
    consulted: a row records what its own test ran whatever else ran, and only the rows a
    shard holds are ever merged. The request's previous shard and its task's other
    requests' shards are deleted first, then the directory count is bounded. No shard
    names the directory searched and what the recorder reported; a temp fallback
    directory is removed once read.
    """
    directory = request_shard_directory(root, request_id)
    source, fallback, problem = harvest_directory(Path(tree), report)
    if problem:
        return RefreshResult(None, problem)
    try:
        return _write_request_shard(Path(tree), root, directory, source, report, request_id, task_id)
    finally:
        if fallback:
            shutil.rmtree(source.parent, ignore_errors=True)


def _write_request_shard(
    tree: Path, root: Path, directory: Path, source: Path,
    report: Mapping[str, Any] | None, request_id: str, task_id: str,
) -> RefreshResult:
    shards = sorted(source.glob("*.json")) if source.is_dir() else []
    if not shards:
        return RefreshResult(
            None, f"no_worker_shards:searched={source}:plugin={_report_summary(report)}"
        )
    read = _read_shards(shards)
    # NF-2026-02979: the harvest owns the worker shards it read; they go whether or not a
    # request shard is written below, so they never linger into a later run's harvest.
    _consume_shards(shards)
    if not read.rows:
        return RefreshResult(None, "no_recorded_tests")
    tests = {nodeid: read.rows[nodeid].row(read.files[nodeid]) for nodeid in sorted(read.rows)}
    digests = _path_digests(Path(tree), set().union(*(_references(row) for row in tests.values())))
    key = tree_digest(digests)
    data = _encode(
        {
            "schema_id": REQUEST_SHARD_SCHEMA_ID,
            "request_id": request_id,
            "task_id": task_id,
            "tree_digest": key,
            "tests": tests,
            "digests": digests,
        }
    )
    if len(data) > MAX_REQUEST_SHARD_BYTES:
        return RefreshResult(None, f"request_shard_too_large:{len(data)}")
    discard_request_shard(root, request_id)
    _supersede_task(root, request_id, task_id)
    directory.mkdir(parents=True)
    (directory / REQUEST_TASK_FILE).write_text(task_id, encoding="utf-8")
    target = directory / f"{key}.json"
    staged = directory / f"{key}.json.{os.getpid()}.tmp"
    staged.write_bytes(data)
    os.replace(staged, target)
    _evict_request_shards(root, keep=request_id)
    return RefreshResult(target, None, len(tests))


def _request_shard_body(
    payload: Any, key: str
) -> tuple[dict[str, Any], dict[str, str], str | None]:
    """The shard's tests and digests, or the named reason it cannot be merged."""
    if not isinstance(payload, dict) or payload.get("schema_id") != REQUEST_SHARD_SCHEMA_ID:
        return {}, {}, "request_shard_schema_mismatch"
    tests, digests = payload.get("tests"), payload.get("digests")
    if not isinstance(tests, dict) or not tests or not isinstance(digests, dict):
        return {}, {}, "request_shard_corrupt"
    if payload.get("tree_digest") != key or tree_digest(digests) != key:
        return {}, {}, "request_shard_digest_mismatch"
    try:
        needed = set().union(*(_references(row) for row in tests.values()))
    except (KeyError, TypeError, AttributeError):
        return {}, {}, "request_shard_corrupt"
    if not needed <= set(digests):
        return {}, {}, "request_shard_unverified_paths"
    return tests, digests, None


def merge_rows(
    current: Mapping[str, Any], recorded: Mapping[str, Mapping[str, Any]], digests: Mapping[str, str]
) -> dict[str, Any]:
    """``current`` with the rows of ``recorded`` replaced (code by name) and nothing else.

    Rows the shard did not record keep every field, and every shared ``digests`` entry
    another row or an import-time record still depends on keeps its value: advancing it
    would make that row look fresh for content it never ran. A recorded row's digest for
    such a shared path goes on the row itself (``ROW_DIGESTS_KEY``); a path only recorded
    rows reference is advanced in the shared table. ``objects`` is rebuilt from the rows.
    """
    objects = current["objects"]
    rows: dict[str, dict[str, Any]] = {}
    for nodeid, row in current["tests"].items():
        if nodeid not in recorded:
            rows[nodeid] = {**row, "code": [objects[index] for index in row["code"]]}
    held: set[str] = {item.split("::", 1)[0] for item in current["import_time"]}
    held.update(current["import_reads"])
    for row in rows.values():
        held.update(_references(row))
    shared = dict(current["digests"])
    shared.update({path: digest for path, digest in digests.items() if path not in held})
    for nodeid, row in recorded.items():
        entry: dict[str, Any] = {
            "file": str(row["file"]),
            "code": sorted(str(item) for item in row["code"]),
            "reads": sorted(str(path) for path in row["reads"]),
            "children": sorted(str(path) for path in row["children"]),
            "incomplete": bool(row["incomplete"]),
        }
        reasons = incomplete_reasons(row) if entry["incomplete"] else {}
        if reasons:  # NF-2026-02542: an incomplete row keeps why it is
            entry[_select.INCOMPLETE_REASONS_KEY] = {reason: reasons[reason] for reason in sorted(reasons)}
        own = {
            path: digests[path]
            for path in sorted(_references(entry))
            if shared.get(path) != digests[path]
        }
        if own:
            entry[_select.ROW_DIGESTS_KEY] = own
        rows[nodeid] = entry
    names = sorted({item for row in rows.values() for item in row["code"]})
    index = {item: position for position, item in enumerate(names)}
    tests = {
        nodeid: {**rows[nodeid], "code": [index[item] for item in rows[nodeid]["code"]]}
        for nodeid in sorted(rows)
    }
    ordered = {path: shared[path] for path in sorted(shared)}
    return {**current, "objects": names, "tests": tests, "digests": ordered}


def merge_request_shard(root: Path, request_id: str) -> RefreshResult:
    """Merge an accepted request's shard into ``root``'s map, then delete the shard.

    A shard row is merged only when every path it references still has, in ``root``'s
    working tree (the accepted tree), the digest it was recorded with; a row touching a
    moved path is dropped and counted (NF-2026-02707). Fail closed: when no row is clean,
    or the map does not load, the map stays byte-identical and the reason is returned.
    The read-modify-replace runs under :func:`map_lock`.
    """
    directory = request_shard_directory(root, request_id)
    try:
        return _merge_request_shard(Path(root), directory)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _merge_request_shard(root: Path, directory: Path) -> RefreshResult:
    shards = sorted(directory.glob("*.json")) if directory.is_dir() else []
    if not shards:
        return RefreshResult(None, "no_request_shard")
    if len(shards) != 1:
        return RefreshResult(None, f"request_shard_ambiguous:{len(shards)}")
    shard = shards[0]
    size = shard.stat().st_size
    if size > MAX_REQUEST_SHARD_BYTES:
        return RefreshResult(None, f"request_shard_too_large:{size}")
    try:
        payload = json.loads(shard.read_bytes())
    except ValueError:
        return RefreshResult(None, "request_shard_corrupt")
    tests, digests, problem = _request_shard_body(payload, shard.stem)
    if problem:
        return RefreshResult(None, problem)
    map_path = _select.map_directory(root) / _select.MAP_FILE_NAME
    with map_lock(root):
        accepted = _path_digests(root, digests)
        moved = sorted(path for path in digests if accepted[path] != digests[path])
        # NF-2026-02707: a row touching a moved path is dropped (it ran other content than
        # the accepted tree holds); the clean rows merge, with only the digests they reference.
        stale = set(moved)
        clean = {nodeid: row for nodeid, row in tests.items() if not (_references(row) & stale)}
        if not clean:
            return RefreshResult(
                None, f"tree_digest_mismatch:{tree_digest(accepted)[:16]}:{len(moved)}:{moved[0]}"
            )
        current, problem = _select.load_map(map_path)
        if current is None:
            return RefreshResult(None, f"map_unavailable:{problem}")
        held = set().union(*(_references(row) for row in clean.values()))
        kept = {path: digest for path, digest in digests.items() if path in held}
        _write_json(map_path, merge_rows(current, clean, kept))
    return RefreshResult(map_path, None, len(clean), len(tests) - len(clean))


class ImpactRecorder:
    """The plugin object: one per pytest process, registered by :func:`pytest_configure`."""

    def __init__(self, root: Path, worker_id: str | None) -> None:
        self.root = Path(root)
        self.worker_id = worker_id
        self._roots = tuple(dict.fromkeys((os.path.abspath(root), os.path.realpath(root))))
        own = (repo_relative(self._roots, path) for path in (__file__, _select.__file__))
        self._own = frozenset(path for path in own if path is not None)
        # Normcased directories under the repository whose files are no repository paths:
        # the session's basetemp, once pytest_configure named it (skip_basetemp).
        self._skipped: tuple[str, ...] = ()
        # co_filename -> repository path or None: one entry per distinct code file this
        # process executes, so it is bounded by the files the process loaded.
        self._code_paths: dict[str, str | None] = {}
        self._windows: list[_Sink] = []
        self._baseline: frozenset[int] = frozenset()
        self._open_tests: dict[str, _Sink] = {}
        self._fixtures: dict[tuple[str, str], _Sink] = {}
        self._tests: dict[str, dict[str, Any]] = {}
        # Process-wide: what ran while a repository module body was on the stack.
        self._import_code: set[str] = set()
        self._import_reads: dict[str, set[str]] = {}
        self._tool_id: int | None = None
        self._in_hook = False
        # Session completeness: the map is merged only from a run of the whole suite.
        self._deselected = 0
        self._collection_errors = 0
        self._reported: set[str] = set()
        self.merge_result: MergeResult | None = None
        # NF-2026-02619: the directory every shard of this run goes to (None: none writable),
        # the places refused before it, and each process's write outcome (controller).
        self.shard_dir: Path | None = None
        self._shard_refused: tuple[str, ...] = ()
        self._shard_outcomes: list[dict[str, Any]] = []

    # -- monitoring -------------------------------------------------------------------

    def start(self) -> None:
        monitoring = sys.monitoring
        for tool_id in _TOOL_IDS:
            if monitoring.get_tool(tool_id) is None:
                monitoring.use_tool_id(tool_id, TOOL_NAME)
                break
        else:
            raise pytest.UsageError(
                f"test_impact_recorder: every sys.monitoring tool id in {_TOOL_IDS} is taken"
            )
        self._tool_id = tool_id
        monitoring.register_callback(tool_id, monitoring.events.PY_START, self._on_start)
        monitoring.set_events(tool_id, monitoring.events.PY_START)
        sys.addaudithook(self._audit)

    def stop(self) -> None:
        """Release the monitoring tool id; the audit hook stays but records nothing."""
        self._windows.clear()
        if self._tool_id is None:
            return
        monitoring = sys.monitoring
        monitoring.set_events(self._tool_id, 0)
        monitoring.register_callback(self._tool_id, monitoring.events.PY_START, None)
        monitoring.free_tool_id(self._tool_id)
        self._tool_id = None

    def skip_basetemp(self, config: pytest.Config) -> None:
        """Record nothing under the session's ``--basetemp`` when it lies in the repository.

        What a test writes to ``tmp_path`` is untracked, so a read, code file or child script
        there has no blob at any base and would select the test for ever (NF-2026-01148).
        pytest makes ``--basetemp`` absolute against the working directory, as this does,
        and xdist hands each worker its ``popen-gwN`` directory under the controller's.
        Without the option the basetemp lies under the system temp directory, and
        ``getbasetemp()`` would create it now, so it is not asked. Only a basetemp strictly
        under a root is skipped: pytest refuses the working directory and its ancestors.
        """
        given = getattr(config.option, "basetemp", None)
        if not given or not isinstance(given, (str, os.PathLike)):
            return
        place = os.path.abspath(os.fsdecode(given))
        forms = dict.fromkeys(os.path.normcase(form) for form in (place, os.path.realpath(place)))
        self._skipped = tuple(
            form for form in forms if any(_within(root, form) for root in self._roots)
        )
        self._code_paths.clear()  # resolved before the basetemp was known

    def _relative(self, path: str) -> str | None:
        return repo_relative(self._roots, path, skipped=self._skipped)

    def _code_path(self, filename: str) -> str | None:
        known = self._code_paths.get(filename, _UNSEEN)
        if known is not _UNSEEN:
            return known  # type: ignore[return-value]
        found = None
        if filename and not filename.startswith("<"):
            try:
                found = self._relative(filename)
            except ValueError:
                found = None
            if found in self._own:
                found = None
        self._code_paths[filename] = found
        return found

    def _module_frames(self) -> frozenset[int]:
        frame = sys._getframe(1)
        found = set()
        while frame is not None:
            code = frame.f_code
            if code.co_name == "<module>" and self._code_path(code.co_filename) is not None:
                found.add(id(frame))
            frame = frame.f_back
        return frozenset(found)

    def _importing_module(self) -> str | None:
        """The innermost repository module body running above the window baseline, if any."""
        frame = sys._getframe(1)
        while frame is not None:
            code = frame.f_code
            if code.co_name == "<module>" and id(frame) not in self._baseline:
                path = self._code_path(code.co_filename)
                if path is not None:
                    return path
            frame = frame.f_back
        return None

    def _on_start(self, code: CodeType, offset: int) -> object:
        path = self._code_path(code.co_filename)
        if path is None:
            if self._windows and _is_unaudited_launcher(code):
                self._windows[-1].children.add(_select.WHOLE_REPOSITORY)
            return sys.monitoring.DISABLE
        if code.co_name == "<module>":
            if self._windows:  # a lazy import: its body may call what this window already disabled
                sys.monitoring.restart_events()
            return sys.monitoring.DISABLE
        name = f"{path}::{function_qualname(code.co_qualname)}"
        if self._importing_module() is not None:
            self._import_code.add(name)
            return None if self._windows else sys.monitoring.DISABLE
        if not self._windows:
            return sys.monitoring.DISABLE
        self._windows[-1].code.add(name)
        return sys.monitoring.DISABLE

    def _enter(self, sink: _Sink) -> None:
        self._baseline = self._module_frames()
        self._windows.append(sink)
        sys.monitoring.restart_events()

    def _leave(self) -> None:
        self._windows.pop()
        if not self._windows:
            self._baseline = frozenset()
        sys.monitoring.restart_events()

    # -- audit events -----------------------------------------------------------------

    def _audit(self, event: str, args: tuple[Any, ...]) -> None:
        if event != "open" and event not in _CHILD_EVENTS:
            return
        if self._in_hook or (event != "open" and not self._windows):
            return  # an open outside any window can still be an import-time read
        self._in_hook = True
        sink = self._windows[-1] if self._windows else None
        try:
            if event == "open":
                self._on_open(sink, args)
            elif sink is not None and event == "subprocess.Popen":
                self._on_popen(sink, args)
            elif sink is not None and not _inside_subprocess():
                sink.children.add(_select.WHOLE_REPOSITORY)  # os.spawn*, os.system, fork, ...
        except Exception as exc:  # noqa: BLE001 -- raising here would fail the audited call itself
            if sink is not None:  # the test is then recorded incomplete and always selected
                sink.fail(f"audit:{event}:{type(exc).__name__}")
        finally:
            self._in_hook = False

    def _on_open(self, sink: _Sink | None, args: tuple[Any, ...]) -> None:
        path, mode, flags = args
        if isinstance(path, int) or _writes(mode, flags):
            return
        text = os.fsdecode(path)
        suffix = os.path.splitext(text)[1].lower()
        if suffix in _NATIVE_CODE_SUFFIXES:
            return
        found = self._relative(text)
        if found is None or not os.path.isfile(text):
            return
        # NF-2026-02561: a .py open is a read unless the import system itself is loading the
        # module (that is already an import edge). When in doubt it is recorded: over-selecting
        # is safe, dropping a read is not.
        if suffix == _SOURCE_SUFFIX and _is_import_machinery_open(sys._getframe(1)):
            return
        module = self._importing_module()
        if module is not None:
            self._import_reads.setdefault(found, set()).add(module)
        elif sink is not None:
            sink.reads.add(found)

    def _on_popen(self, sink: _Sink, args: tuple[Any, ...]) -> None:
        executable, argv, cwd, env = args
        if isinstance(argv, (str, bytes)):
            words = _split_command_line(os.fsdecode(argv))
        else:
            words = [os.fsdecode(word) for word in argv]
        program = os.fsdecode(executable) if executable is not None else (words[0] if words else "")
        directory = os.fsdecode(cwd) if cwd is not None else os.getcwd()
        if _is_python(program):
            sink.children.update(self.child_entries(words[1:], directory))
        elif runs_unseen_code(program, words[1:], directory, env):
            sink.children.add(_select.WHOLE_REPOSITORY)

    def _exists(self, path: str) -> bool:
        return (self.root / path).is_file()

    def child_entries(self, args: list[str], cwd: str) -> set[str]:
        """The repository files a ``python <args>`` child starts from.

        A child that cannot be narrowed to repository files can still import repository
        code, so it is the whole repository. Only a child with no entry point at all
        (``python -V``) is empty.
        """
        index = 0
        while index < len(args):
            word = args[index]
            value = args[index + 1] if index + 1 < len(args) else ""
            if word in ("-m", "-c") or (word[:2] in ("-m", "-c") and not word.startswith("--")):
                payload = value if len(word) == 2 else word[2:]
                if word.startswith("-m"):
                    return set(_select.resolve_module(payload, self._exists)) or {_select.WHOLE_REPOSITORY}
                scan = _select.scan_imports(payload, self._exists)
                if scan is None or scan.dynamic or scan.opaque:  # it imports beyond its statements
                    return {_select.WHOLE_REPOSITORY}
                return set(scan.static) or {_select.WHOLE_REPOSITORY}
            if word in _OPTIONS_WITH_VALUE:
                index += 2
                continue
            if word == "-":
                return {_select.WHOLE_REPOSITORY}
            if word.startswith("-"):
                if word in _EXITS_BEFORE_RUNNING:
                    return set()
                index += 1
                continue
            script = self._relative(os.path.join(cwd, word))
            return {script} if script is not None and script.endswith(".py") else {_select.WHOLE_REPOSITORY}
        return {_select.WHOLE_REPOSITORY}  # no script and no -c/-m: the program comes from stdin

    # -- pytest hooks -----------------------------------------------------------------

    def _test_window(self, item: pytest.Item) -> Generator[None, object, object]:
        self._enter(self._open_tests.setdefault(item.nodeid, _Sink()))
        try:
            return (yield)
        finally:
            self._leave()

    pytest_runtest_setup = pytest.hookimpl(wrapper=True)(_test_window)
    pytest_runtest_call = pytest.hookimpl(wrapper=True)(_test_window)

    @pytest.hookimpl(wrapper=True)
    def pytest_fixture_setup(
        self, fixturedef: pytest.FixtureDef[Any], request: pytest.FixtureRequest
    ) -> Generator[None, object, object]:
        if fixturedef.scope == "function":
            return (yield)
        key = (fixturedef.baseid, fixturedef.argname)
        arm_shield = self._shield_finalizers(fixturedef)
        self._fixtures[key] = _Sink()
        self._enter(self._fixtures[key])
        try:
            result = yield
        finally:
            self._leave()
        arm_shield()
        return result

    def _shield_finalizers(self, fixturedef: pytest.FixtureDef[Any]) -> Callable[[], None]:
        """Keep a wider fixture's finalizers out of the test that happens to be running.

        Finalizers run last-in-first-out, so ``close`` is registered before the fixture
        body and the returned callable registers ``open_window`` after it. A wider
        fixture finishes after whichever test a worker ran last, or inside the setup of
        the next parameter, so what it runs is attributed to no test.
        """
        opened: list[bool] = []

        def close() -> None:
            if opened:
                opened.clear()
                self._leave()

        def open_window() -> None:
            opened.append(True)
            self._enter(_Sink())

        fixturedef.addfinalizer(close)
        return lambda: fixturedef.addfinalizer(open_window)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(
        self, item: pytest.Item, call: pytest.CallInfo[None]
    ) -> Generator[None, object, object]:
        if call.excinfo is not None and item.nodeid in self._open_tests:
            # it stopped before its tail ran; the phase and exception name why (NF-2026-02542)
            self._open_tests[item.nodeid].fail(f"{call.when}:{call.excinfo.typename}")
        return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(
        self, item: pytest.Item, nextitem: pytest.Item | None
    ) -> Generator[None, object, object]:
        sink = self._open_tests.setdefault(item.nodeid, _Sink())
        self._enter(sink)
        try:
            return (yield)
        except BaseException as exc:
            # makereport for this phase runs after the row is written
            sink.fail(f"teardown:{type(exc).__name__}")
            raise
        finally:
            self._leave()
            self._write_row(item, sink)

    def _write_row(self, item: pytest.Item, sink: _Sink) -> None:
        self._open_tests.pop(item.nodeid, None)
        names = set(getattr(item, "fixturenames", ()))
        request = getattr(item, "_request", None)
        if request:
            names.update(request.fixturenames)
        for (baseid, argname), fixture in self._fixtures.items():
            if argname in names and _fixture_applies(baseid, item.nodeid) and _resolves_to(item, argname, baseid):
                sink.absorb(fixture)
        self._tests[item.nodeid] = sink.row(item.nodeid.split("::", 1)[0])

    def pytest_deselected(self, items: Sequence[pytest.Item]) -> None:
        self._deselected += len(items)

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self._collection_errors += 1

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self._reported.add(report.nodeid)  # on the controller: every test, from any worker

    def _session_gaps(self, session: pytest.Session, exitstatus: int) -> list[str]:
        """Why this process ran less than the whole suite; empty for a complete run."""
        gaps = []
        if self._deselected:
            gaps.append(f"deselected:{self._deselected}")
        if self._collection_errors:
            gaps.append(f"collection_errors:{self._collection_errors}")
        if exitstatus not in _COMPLETE_EXIT_STATUSES:
            gaps.append(f"exit_status:{exitstatus}")
        if getattr(session, "shouldstop", False) or getattr(session, "shouldfail", False):
            gaps.append("stopped_early")
        option = session.config.option
        gaps.extend(gap for dest, gap in _NO_RUN_OPTIONS if getattr(option, dest, False))
        if self.worker_id is None:
            gaps.extend(narrowed_invocation(session.config))
        return gaps

    # -- NF-2026-02619: where this run's shards go, and whether each one got there ---------

    def choose_shard_directory(self) -> None:
        """Controller: the first writable shard directory (:func:`writable_shard_directory`), cleared."""
        self.shard_dir, self._shard_refused = writable_shard_directory(self.root)
        if self.shard_dir is not None:
            clear_shards(self.root, directory=self.shard_dir)

    def adopt_shard_directory(self, named: object) -> None:
        """xdist worker: the controller's directory; ``""`` means it found none writable."""
        if named is None:  # a controller that never handed one over: resolve it here
            self.shard_dir, self._shard_refused = writable_shard_directory(self.root)
        else:
            self.shard_dir = Path(str(named)) if named else None

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node: Any) -> None:
        """xdist controller: every worker writes into the directory this controller merges."""
        node.workerinput[SHARD_DIRECTORY_INPUT] = "" if self.shard_dir is None else str(self.shard_dir)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: object) -> None:
        """xdist controller: a worker's shard outcome; a worker that sent none is a failure."""
        output = getattr(node, "workeroutput", None)
        outcome = output.get(SHARD_OUTCOME_OUTPUT) if isinstance(output, Mapping) else None
        if not isinstance(outcome, Mapping):
            name = str(getattr(getattr(node, "gateway", None), "id", "") or "worker")
            outcome = {"shard": f"{name}.json", "written": False, "error": "no_worker_report"}
        self._shard_outcomes.append(dict(outcome))

    def _write_shard(self, gaps: list[str]) -> dict[str, Any]:
        """Write this process's shard; a failure is the returned outcome, never a raise."""
        name = f"{self.worker_id or 'controller'}.json"
        if self.shard_dir is None:
            return {"shard": name, "written": False, "error": "no_writable_shard_directory"}
        payload = {
            "schema_id": SHARD_SCHEMA_ID,
            "tests": self._tests,
            "gaps": gaps,
            "import_time": sorted(self._import_code),
            "import_reads": {k: sorted(v) for k, v in self._import_reads.items()},
        }
        try:
            _write_json(self.shard_dir / name, payload)
        except OSError as exc:
            return {"shard": name, "written": False, "error": f"{type(exc).__name__}:{str(exc)[:200]}"}
        return {"shard": name, "written": True, "tests": len(self._tests)}

    def shard_report(self) -> dict[str, Any]:
        """The controller's ``SHARD_REPORT_PREFIX`` payload: the directory and every outcome."""
        failed = [outcome for outcome in self._shard_outcomes if not outcome.get("written")]
        errors = sorted({f"{o.get('shard')}:{o.get('error')}" for o in failed})
        return {
            "directory": None if self.shard_dir is None else str(self.shard_dir),
            "refused": list(self._shard_refused),
            "written": len(self._shard_outcomes) - len(failed),
            "failed": len(failed),
            "errors": errors[:_MAX_REPORTED_SHARD_ERRORS],
        }

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        self.stop()
        gaps = self._session_gaps(session, int(exitstatus))
        if self._tests or self.worker_id is not None:  # a worker's gaps must reach the merge
            outcome = self._write_shard(gaps)
            # xdist sends ``workeroutput`` with ``workerfinished`` after this hook, so a
            # worker's failed write reaches the controller's report instead of vanishing.
            output = getattr(session.config, "workeroutput", None)
            if self.worker_id is not None and isinstance(output, dict):
                output[SHARD_OUTCOME_OUTPUT] = outcome
            else:
                self._shard_outcomes.append(outcome)
        if self.worker_id is None:
            self.merge_result = (
                merge_shards(self.root, gaps, self._reported, directory=self.shard_dir)
                if self.shard_dir is not None
                else MergeResult(None, "no_writable_shard_directory")
            )

    def pytest_terminal_summary(self, terminalreporter: Any) -> None:
        result = self.merge_result
        if result is not None and result.reason is not None:
            terminalreporter.write_line(
                f"{_select.MAP_NOT_WRITTEN_PREFIX}{result.reason}{_select.MAP_NOT_WRITTEN_SUFFIX}"
            )


def _resolves_to(item: pytest.Item, argname: str, baseid: str) -> bool:
    """Whether this test runs the definition of ``argname`` at ``baseid``, not one overriding it."""
    info = getattr(item, "_fixtureinfo", None)
    definitions = info.name2fixturedefs.get(argname) if info is not None else None
    if not definitions:  # requested only through getfixturevalue: nothing is bound statically
        return True
    for definition in reversed(definitions):  # most specific first
        if definition.baseid == baseid:
            return True
        if argname not in definition.argnames:  # it does not request the definition it overrides
            return False
    return False


def _fixture_applies(baseid: str, nodeid: str) -> bool:
    return not baseid or nodeid == baseid or nodeid.startswith((f"{baseid}/", f"{baseid}::"))


def _started_recorder(config: pytest.Config) -> ImpactRecorder:
    recorder = config.pluginmanager.get_plugin(_PLUGIN_NAME)
    if isinstance(recorder, ImpactRecorder):
        return recorder
    recorder = ImpactRecorder(config.rootpath, None)
    recorder.start()
    config.pluginmanager.register(recorder, _PLUGIN_NAME)
    return recorder


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    # The initial conftest.py files import repository modules before pytest_configure,
    # so import-time code would go unrecorded if recording started there. xdist sets
    # workerinput only later, so pytest_configure names the worker.
    _started_recorder(early_config)


def pytest_configure(config: pytest.Config) -> None:
    workerinput = getattr(config, "workerinput", None)
    worker_id = str(workerinput["workerid"]) if workerinput else None
    recorder = _started_recorder(config)
    recorder.worker_id = worker_id
    if worker_id is None:
        # NF-2026-02619: the controller picks the one directory every process of this run
        # writes (handed to xdist workers in pytest_configure_node) and clears it.
        recorder.choose_shard_directory()
    else:
        recorder.adopt_shard_directory(workerinput.get(SHARD_DIRECTORY_INPUT))
    recorder.skip_basetemp(config)


def pytest_unconfigure(config: pytest.Config) -> None:
    recorder = config.pluginmanager.get_plugin(_PLUGIN_NAME)
    if isinstance(recorder, ImpactRecorder):
        recorder.stop()
        # NF-2026-02619: the controller's last output line names where the shards went and
        # what every process wrote -- after the short summary, so a bounded tail keeps it.
        reporter = config.pluginmanager.get_plugin("terminalreporter")
        if recorder.worker_id is None and recorder.merge_result is not None and reporter is not None:
            report = json.dumps(recorder.shard_report(), sort_keys=True, separators=(",", ":"))
            reporter.write_line(_select.SHARD_REPORT_PREFIX + report)
