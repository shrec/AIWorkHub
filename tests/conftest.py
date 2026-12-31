"""Shared test helpers (NF-2026-00299).

A test that spawns ``sys.executable`` inside a worker's worktree gets a child
with no worktree path on ``sys.path``: the child imports ``aiworkhub`` through
the editable install -- the CANONICAL tree -- so the assertion is made against
code the candidate was supposed to change. That breaks the evidence chain in
both directions (a correct candidate can fail, and a broken candidate can pass
when the canonical tree happens to satisfy the assertion, silently).

These helpers make a spawned child import the tree under test by putting the
worktree's ``src`` ahead of everything else on ``PYTHONPATH``, plus a probe that
reports which ``aiworkhub`` a child actually loaded and an assertion that it is
beneath the worktree root.
"""

from __future__ import annotations

import errno
import functools
import math
import multiprocessing.connection
import os
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

# NF-2026-01904: a test process never takes a real host heavy-run slot;
# tests/test_validation_host_slot_nf01904.py deletes this to exercise slots.
os.environ.setdefault("AIWORKHUB_HOST_HEAVY_SLOT_HELD", "1")

# NF-2026-03104: the machine-level toolchain registry is read from this variable's
# path.  Forced (never setdefault) to a path that does not exist, so a developer's
# real ~/.config/aiworkhub/toolchains.json never changes a test result; a test that
# needs a machine file points the variable at its own tmp_path file.
os.environ["AIWORKHUB_TOOLCHAINS_FILE"] = os.path.join(
    tempfile.gettempdir(), "aiworkhub-tests-no-machine-toolchains", "toolchains.json"
)


def _never_wait_for_the_disk() -> None:
    """Test files are throwaway, so no test waits for the disk to confirm a write.

    Measured on a stalling SATA disk (14 test files, 421 tests, -n 8): 104 s and
    114 s with the forced writes, 58 s and 36 s without. Only the wait goes: the
    bytes, locks and transactions are the same. A test that needs the real
    ``os.fsync`` patches it on its module, as before; child processes a test
    starts keep the real one. A connection that sets ``synchronous`` itself wins.
    """
    real_connect = sqlite3.connect

    @functools.wraps(real_connect)
    def connect(database, *args, **kwargs):  # type: ignore[no-untyped-def]
        connection = real_connect(database, *args, **kwargs)
        if not kwargs.get("uri"):  # a URI is how this repository opens read-only
            try:
                connection.execute("PRAGMA synchronous=OFF")
            except sqlite3.Error:
                pass  # locked or not a database: the test's own statement reports it
        return connection

    os.fsync = lambda fd: None
    sqlite3.connect = sqlite3.dbapi2.connect = connect


_never_wait_for_the_disk()


def _scrub_inherited_git_env() -> None:
    """NF-2026-02744: bisect run/hooks/rebase --exec export GIT_DIR; a fixture's
    `git init` then sets core.bare=true there. The import stays in the function:
    a module-level repository import restores the full conftest fan-out (NF-2026-02691)."""
    from aiworkhub import sdlc_attribution

    for name in sdlc_attribution.GIT_ENV_BLOCKLIST:
        os.environ.pop(name, None)


_scrub_inherited_git_env()

# A minimal child that imports aiworkhub and reports the file it resolved to,
# so the caller can prove WHICH tree the child loaded.
_CHILD_PROBE = "import aiworkhub, sys; sys.stdout.write(getattr(aiworkhub, '__file__', '') or '')"


def observed_cores() -> int:
    """Cores this process may actually run on, never a hardcoded constant.

    ``sched_getaffinity`` is the honest number under a cpuset or a container;
    ``os.cpu_count()`` is the fallback where the platform has no affinity mask.
    """

    getaffinity = getattr(os, "sched_getaffinity", None)
    if getaffinity is not None:
        try:
            return max(1, len(getaffinity(0)))
        except OSError:
            pass
    return max(1, os.cpu_count() or 1)


def pytest_xdist_auto_num_workers(config: pytest.Config) -> int | None:
    """Worker count for ``-n auto`` (NF-2026-00639).

    The count is derived from the observed core count and leaves headroom, so
    a full-suite run cannot starve the interactive MCP server sharing this
    host. Below four cores the reservation would cost more throughput than the
    headroom is worth -- and a single-worker xdist run is slower than a plain
    serial one -- so every core is used there instead.

    Returning ``None`` defers to xdist's own resolution, which is what honours
    an explicit ``PYTEST_XDIST_AUTO_NUM_WORKERS`` operator override.
    """

    if os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS"):
        return None
    cores = observed_cores()
    if cores < 4:
        return cores
    return cores - max(1, cores // 8)


_ONLY_NAMED_FILES_KEY = pytest.StashKey[bool]()


@pytest.hookimpl(tryfirst=True)
def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Skip a directory's other files when every argument names a file.

    pytest re-collects the parent directory once per named file, and pays for every
    entry of it each time: measured about 1 s per named file with ~1900 files in
    ``tests/`` (41 files: 38 s of collection before this hook, 6.5 s after). pytest
    never asks this hook about a path that is itself an argument, so no named file
    can be dropped.
    """

    only_named = config.stash.get(_ONLY_NAMED_FILES_KEY, None)
    if only_named is None:
        base = config.invocation_params.dir
        only_named = bool(config.args) and all(
            (base / arg.split("::", 1)[0]).is_file() for arg in config.args
        )
        config.stash[_ONLY_NAMED_FILES_KEY] = only_named
    return True if only_named else None


# NF-2026-02548: a raw constant wall-clock bound measures host load as much as
# the property it names -- measured, such bounds failed under 12-16 xdist
# workers or concurrent accepts and passed alone. A test whose property IS real
# time (a deadline) multiplies its idle-serial bound by ``wall_clock_scale()``
# and carries ``@pytest.mark.wall_clock_bound``;
# tests/test_wall_clock_bounds_nf02548.py inventories the raw bounds left.
WALL_CLOCK_BOUND_MARKER = "wall_clock_bound"
WALL_CLOCK_SCALE_ENV = "AIWORKHUB_TEST_TIME_SCALE"
XDIST_WORKER_COUNT_ENV = "PYTEST_XDIST_WORKER_COUNT"


def wall_clock_scale() -> float:
    """Factor (>= 1.0) by which a test scales a real-time deadline for host load.

    ``AIWORKHUB_TEST_TIME_SCALE`` overrides it: a finite number above 0, and a
    value below 1.0 counts as 1.0. Anything else raises ``ValueError`` naming
    the variable instead of guessing a bound; empty counts as unset. Without
    the override the factor is ``1 + workers / cores`` for an xdist run of
    ``workers`` processes on ``observed_cores()`` -- every busy worker competes
    with this test for the same cores -- so a serial run (no xdist) is exactly
    1.0 and an idle serial run keeps its unscaled bound.
    """

    override = os.environ.get(WALL_CLOCK_SCALE_ENV, "").strip()
    if override:
        try:
            scale = float(override)
        except ValueError:
            scale = math.nan
        if not math.isfinite(scale) or scale <= 0:
            raise ValueError(
                f"{WALL_CLOCK_SCALE_ENV}={override!r}: expected a finite number "
                "above 0 (a value below 1.0 counts as 1.0)"
            )
        return max(1.0, scale)
    workers_text = os.environ.get(XDIST_WORKER_COUNT_ENV, "").strip()
    if not workers_text:
        return 1.0
    workers = int(workers_text) if workers_text.isdecimal() else -1
    if workers < 0:
        raise ValueError(
            f"{XDIST_WORKER_COUNT_ENV}={workers_text!r}: expected a worker count >= 0"
        )
    return 1.0 + workers / observed_cores()


@pytest.fixture(autouse=True)
def deterministic_process_launch_capacity(monkeypatch):
    """Keep launcher tests independent of the CI host's instantaneous free RAM."""

    module = sys.modules.get("aiworkhub.process_launcher")
    if module is not None and hasattr(module, "_available_memory_bytes"):
        monkeypatch.setattr(
            module,
            "_available_memory_bytes",
            lambda: module.MEMORY_LAUNCH_REQUIRED_BYTES,
        )


@pytest.fixture(autouse=True)
def launch_early_exit_probe_disabled(monkeypatch):
    """Disable the NF-2026-01184 launch probe unless a test opts back in.

    Launcher tests drive ``launch_isolated`` with fake processes whose ``poll``
    never settles (or real children that exit at once) and fake monitor
    threads; the probe would block each for the full window or rewrite the
    'running' reply they assert.  tests/test_launch_early_exit_nf01184.py
    re-enables it per test with its own monkeypatch.
    """

    from aiworkhub import process_launcher_launch_isolated

    monkeypatch.setattr(
        process_launcher_launch_isolated, "LAUNCH_EARLY_EXIT_PROBE_SECONDS", 0.0
    )


# NF-2026-02991: ``launch_preflight.disk_space_refusal`` reads the real free space
# of the host's worktree volume, so a launch-path test failed with
# ``disk_space_low`` whenever the developer's disk happened to be nearly full.
# Every test stubs it to "not refused" except the module that tests the real
# refusal (NF-2026-02726), which is exempt by module name.
REAL_DISK_REFUSAL_MODULES = frozenset({"test_quarantine_ttl_disk_guard_nf02726"})


def install_disk_floor_stub(monkeypatch: pytest.MonkeyPatch, module_name: str) -> bool:
    """Stub ``disk_space_refusal`` to ``None`` unless ``module_name`` is exempt.

    Returns whether the stub was installed. The stub carries the real function
    as ``__wrapped__`` so a test can prove the exemption still sees real code.
    """

    from aiworkhub import launch_preflight

    if module_name.rsplit(".", 1)[-1] in REAL_DISK_REFUSAL_MODULES:
        return False
    real = launch_preflight.disk_space_refusal

    def _disk_floor_not_refused(repo):
        return None

    _disk_floor_not_refused.__wrapped__ = real  # type: ignore[attr-defined]
    monkeypatch.setattr(launch_preflight, "disk_space_refusal", _disk_floor_not_refused)
    return True


@pytest.fixture(autouse=True)
def hermetic_launch_disk_floor(request: pytest.FixtureRequest, monkeypatch):
    install_disk_floor_stub(monkeypatch, getattr(request.module, "__name__", ""))


@pytest.fixture
def disk_floor_stub_control():
    """The stub installer and its exempt-module set, for the NF-2026-02991 proof."""

    return install_disk_floor_stub, REAL_DISK_REFUSAL_MODULES


@pytest.fixture(autouse=True)
def hermetic_disk_floor_cleanup(monkeypatch):
    """NF-2026-03279: a ``disk_space_low`` refusal starts a real repository cleanup.

    No test may start a janitor sweep over its tmp tree as a side effect, so the
    starter is stubbed for every test; the real one stays reachable as
    ``__wrapped__`` for tests/test_disk_space_floor_visible_nf03279.py.
    """

    from aiworkhub import launch_preflight

    real = launch_preflight._start_disk_space_cleanup

    def _cleanup_not_started(repo):
        return "cleanup=started"

    _cleanup_not_started.__wrapped__ = real  # type: ignore[attr-defined]
    monkeypatch.setattr(launch_preflight, "_start_disk_space_cleanup", _cleanup_not_started)


@pytest.fixture(autouse=True)
def pinned_toolchain_authority_secret(monkeypatch):
    """A contained validation lane cannot create the on-disk authority key, so pin it."""

    monkeypatch.setenv("AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY", "hex:" + "11" * 32)


@pytest.fixture(autouse=True)
def hermetic_gh_cli(monkeypatch, request):
    """Keep unit tests off the live ``gh`` CLI (NF-2026-02656).

    ``ci_status._run_gh`` is the only real ``gh run list`` (10 s timeout); a test
    that built a packet or accepted waited on the network and saw order-dependent
    sections. A test's own ``monkeypatch.setattr`` of ``_run_gh`` runs later and wins.
    """

    # NF-2026-02656: a module sets AIWORKHUB_LIVE_RUN_GH = True to drive the real _run_gh.
    if getattr(getattr(request.node, "module", None), "AIWORKHUB_LIVE_RUN_GH", False):
        return

    from aiworkhub import ci_status

    monkeypatch.setattr(
        ci_status, "_run_gh", lambda repo_root, sha: (-1, "", "gh_not_found")
    )


@pytest.fixture(autouse=True)
def hermetic_worktree_root_env():
    """Restore the worktree root after each test, however a test set it.

    The b863 ``_metadata_and_events`` helper writes it into ``os.environ`` raw;
    leaked, it put a later lifecycle canary's worktree in another test's tmp
    dir, outside the canary's AppContainer boundary (spawn_failed, exit 126).
    """

    saved = os.environ.get("AIWORKHUB_WORKTREE_ROOT")
    yield
    if saved is None:
        os.environ.pop("AIWORKHUB_WORKTREE_ROOT", None)
    else:
        os.environ["AIWORKHUB_WORKTREE_ROOT"] = saved


@pytest.fixture(autouse=True)
def hermetic_launch_job_switch():
    """Withdraw the detached launch owner after each test.

    An in-process ``server.main()`` enables it for the whole process; leaked, it
    turned every later launch test of that xdist worker into a detached launch.
    """

    yield
    module = sys.modules.get("aiworkhub.launch_job")
    if module is not None:
        module.enable(False)


@pytest.fixture(autouse=True, scope="session")
def canonical_ledger_is_not_watched():
    """A test process never adopts the live requests of the repository under test.

    ``ProcessManager`` starts a watcher thread per live request it finds, and the
    default manager finds the developer's real ledger. A later test that patches
    ``_pid_identity_evidence`` to MISMATCH then made such a watcher finalize a
    running worker as dead. Tests reconcile their own tmp repositories as before.
    """

    from aiworkhub import process_launcher

    real = process_launcher.ProcessManager._reconcile_persisted_requests
    canonical = {Path(__file__).resolve().parents[1]}
    for name in ("AIWORKHUB_REPO_ROOT", "AIWORKHUB_REPO"):
        if os.environ.get(name, "").strip():
            canonical.add(Path(os.environ[name].strip()).resolve())

    def reconcile(self):
        if getattr(self, "repo", None) in canonical:
            return {"watched": 0, "finalized": 0}
        return real(self)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(process_launcher.ProcessManager, "_reconcile_persisted_requests", reconcile)
        yield


@pytest.fixture(autouse=True, scope="session")
def pinned_workforce_cap():
    # Core-derived cap made tests host-dependent (3-core CI: concurrency_limit_reached).
    # Session scope: a test's monkeypatch.undo() restores this pin instead of dropping it.
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("AIWORKHUB_MAX_PROCESSES", "8")
        _SESSION_PINS["AIWORKHUB_MAX_PROCESSES"] = "8"
        yield
    _SESSION_PINS.pop("AIWORKHUB_MAX_PROCESSES", None)


@pytest.fixture(autouse=True, scope="session")
def git_ceiling_at_basetemp(tmp_path_factory: pytest.TempPathFactory):
    # NF-2026-02309: a fixture directory that is not itself a git repo makes git
    # discovery walk up into the canonical .git, so `git worktree add` registers
    # there and the registration goes stale once pytest deletes the basetemp.
    # Ceiling the basetemp so discovery stops inside it. Runs per xdist worker.
    basetemp = str(tmp_path_factory.getbasetemp().resolve())
    previous = os.environ.get("GIT_CEILING_DIRECTORIES")
    if previous:
        os.environ["GIT_CEILING_DIRECTORIES"] = basetemp + os.pathsep + previous
    else:
        os.environ["GIT_CEILING_DIRECTORIES"] = basetemp
    _SESSION_PINS["GIT_CEILING_DIRECTORIES"] = os.environ["GIT_CEILING_DIRECTORIES"]
    try:
        yield
    finally:
        _SESSION_PINS.pop("GIT_CEILING_DIRECTORIES", None)
        if previous is None:
            os.environ.pop("GIT_CEILING_DIRECTORIES", None)
        else:
            os.environ["GIT_CEILING_DIRECTORIES"] = previous


# NF-2026-03324: a test that leaves one of these changed would break every later test of
# its xdist worker. Checked after each test's complete teardown, so every function fixture
# (monkeypatch included) is already undone. While the session lives, the session pins above
# are the expected values; the last test's teardown undoes the session fixtures themselves,
# so the session-owned names are not checked there.
_GUARDED_ENV = (
    "AIWORKHUB_HOST_HEAVY_SLOT_HELD",
    "AIWORKHUB_TOOLCHAINS_FILE",
    "AIWORKHUB_MAX_PROCESSES",
    "GIT_CEILING_DIRECTORIES",
    "TMPDIR",
    "TMP",
    "TEMP",
)
_SESSION_OWNED_ENV = frozenset({"AIWORKHUB_MAX_PROCESSES", "GIT_CEILING_DIRECTORIES"})
_SESSION_PINS: dict[str, str] = {}
_ENV_BEFORE_KEY = pytest.StashKey[dict]()


def _env_snapshot() -> dict:
    return {name: os.environ.get(name) for name in _GUARDED_ENV}


def _env_leaks(before: dict, nextitem: pytest.Item | None) -> list:
    leaks = []
    for name in _GUARDED_ENV:
        if name in _SESSION_OWNED_ENV and name not in _SESSION_PINS and nextitem is None:
            continue  # the last teardown undoes the session fixtures; that is not a test's leak
        expected = _SESSION_PINS.get(name, before[name])
        current = os.environ.get(name)
        if current != expected:
            leaks.append((name, expected, current))
    return leaks


def _env_restore(leaks: list) -> None:
    for name, expected, _current in leaks:
        if expected is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = expected


def _env_text(value: str | None) -> str:
    return "<unset>" if value is None else repr(value)


# Background jobs the product starts and never waits for. Each ends by itself; loops and idle
# pool workers are left out, a wait for them would only cost the bound.
_ONE_SHOT_THREADS = (
    "aiworkhub-storage-", "aiworkhub-retention-preview", "aiworkhub-quick-check-refresh",
    "aiworkhub-learning-mining", "aiworkhub-truth-gate", "aiworkhub-recipe-seed:",
    "workspace-background-delete",
)


def _finish_one_shot_threads(seconds: float = 10.0) -> None:
    """Let the background jobs a test started end before the next test begins.

    A cleanup sweep left by one test ran git, deleted files and opened stores while a later
    test counted or replaced exactly those calls: two red CI runs of 0.13.62. Runs after the
    complete teardown, so a job meets the real functions again; a job still busy at the bound
    is left as before.
    """
    deadline = time.monotonic() + seconds
    for thread in threading.enumerate():
        if thread.name.startswith(_ONE_SHOT_THREADS):
            thread.join(max(0.0, deadline - time.monotonic()))
    retention = sys.modules.get("aiworkhub.storage_retention")
    if retention is not None:
        with retention._AUTO_HYGIENE_GUARD:
            timers = list(retention._AUTO_HYGIENE_TIMERS.values())
            retention._AUTO_HYGIENE_TIMERS.clear()
        for timer in timers:
            timer.cancel()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item):
    item.stash[_ENV_BEFORE_KEY] = _env_snapshot()
    return (yield)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None):
    before = item.stash.get(_ENV_BEFORE_KEY, None)
    try:
        try:
            result = yield
        finally:
            _finish_one_shot_threads()
    except BaseException:
        # The teardown error is the report; restore silently so later tests see the forced values.
        if before is not None:
            _env_restore(_env_leaks(before, nextitem))
        raise
    if before is None:
        pytest.fail("environment guard: no setup snapshot exists for this test", pytrace=False)
    leaks = _env_leaks(before, nextitem)
    if not leaks:
        return result
    _env_restore(leaks)
    detail = "; ".join(
        f"{name} was {_env_text(expected)} before and is {_env_text(current)} after"
        for name, expected, current in leaks
    )
    pytest.fail(f"test left a forced environment variable changed (restored): {detail}", pytrace=False)


def is_beneath(path: os.PathLike[str] | str, root: os.PathLike[str] | str) -> bool:
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
    except ValueError:
        return False
    return True


def worktree_pythonpath_env(
    worktree_root: os.PathLike[str] | str,
    *,
    base_env: dict[str, str] | None = None,
    extra_src: list[os.PathLike[str] | str] | None = None,
) -> dict[str, str]:
    """Env whose ``PYTHONPATH`` makes a spawned child import the ``aiworkhub``
    tree checked out under ``worktree_root`` (its ``src`` dir), ahead of any
    editable/canonical install already importable in the parent interpreter.
    """
    src = Path(worktree_root).resolve() / "src"
    env = dict(os.environ if base_env is None else base_env)
    components = [str(src)]
    for extra in extra_src or ():
        components.append(str(Path(extra).resolve()))
    existing = env.get("PYTHONPATH", "")
    if existing:
        components.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(components)
    return env


def child_aiworkhub_file(
    env: dict[str, str], *, code: str = _CHILD_PROBE
) -> Path | None:
    """Run a fresh interpreter that imports ``aiworkhub`` under ``env`` and
    return the resolved path the CHILD actually loaded, or ``None`` if it could
    not import it. Not run under ``-I``/``-E`` on purpose: those ignore
    ``PYTHONPATH`` and would defeat the point of the helper.
    """
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    printed = (result.stdout or "").strip()
    if result.returncode != 0 or not printed:
        return None
    return Path(printed).resolve()


def assert_child_imports_worktree(
    env: dict[str, str], worktree_root: os.PathLike[str] | str
) -> Path:
    """Assert a spawned child resolves ``aiworkhub`` to a file beneath
    ``worktree_root``. Returns the child's ``aiworkhub.__file__``.

    This is the regression's teeth: it fails if the child resolves the package
    outside the worktree (the NF-2026-00299 failure mode).
    """
    child_file = child_aiworkhub_file(env)
    assert child_file is not None, "child could not import aiworkhub at all"
    assert is_beneath(child_file, worktree_root), (
        f"child imported aiworkhub from {child_file}, which is NOT beneath the "
        f"worktree root {Path(worktree_root).resolve()}"
    )
    return child_file


def make_aiworkhub_tree(root: os.PathLike[str] | str, sentinel: str) -> Path:
    """Create ``<root>/src/aiworkhub/__init__.py`` carrying a sentinel, standing
    in for one checked-out ``aiworkhub`` tree (a worktree copy or a canonical
    install copy). Returns the package ``__init__.py`` path.
    """
    package = Path(root) / "src" / "aiworkhub"
    package.mkdir(parents=True, exist_ok=True)
    init = package / "__init__.py"
    init.write_text(f"WORKTREE_SENTINEL = {sentinel!r}\n", encoding="utf-8")
    return init


@pytest.fixture
def worktree_import_env():
    return worktree_pythonpath_env


@pytest.fixture
def spawn_child_aiworkhub_file():
    return child_aiworkhub_file


@pytest.fixture
def assert_imports_from_worktree():
    return assert_child_imports_worktree


@pytest.fixture
def make_aiworkhub_worktree():
    return make_aiworkhub_tree


# ``ERROR_PRIVILEGE_NOT_HELD``: the token lacks SeCreateSymbolicLinkPrivilege,
# which is what a Windows AppContainer validation token looks like (NF-2026-01042).
_WINERROR_PRIVILEGE_NOT_HELD = 1314


def symlink_or_skip(
    src: os.PathLike[str] | str, dst: os.PathLike[str] | str
) -> None:
    """``os.symlink`` or skip when -- and only when -- the privilege is missing.

    Every other ``OSError`` propagates: a skip must name a missing capability,
    never hide a broken fixture.
    """
    try:
        os.symlink(src, dst)
    except OSError as exc:
        if getattr(exc, "winerror", None) == _WINERROR_PRIVILEGE_NOT_HELD:
            pytest.skip(
                "symlink privilege not held (WinError 1314, "
                "SeCreateSymbolicLinkPrivilege missing from this token)"
            )
        if sys.platform != "win32" and exc.errno == errno.EPERM:
            pytest.skip("symlink creation not permitted here (EPERM)")
        raise


@pytest.fixture
def make_symlink():
    return symlink_or_skip


# The AppContainer validation lane cannot open the drive root of its temp tree
# (measured: exactly winerror=5 in all 20 V1 lane failures, NF-2026-01071).
# The open failure matches by equality so winerror=50/53/500 still propagate.
# The lane fails at the drive-root open first, so a final-path failure is never
# a lane-capability skip: if one appears it fails loudly, and its measured
# winerror is to be named here before any skip is considered.
# A message alone cannot tell a missing capability from a regression, so the
# skip is also gated on the process actually running in an AppContainer; that
# check fails closed to False, so the host never skips (the same pattern as
# NF-2026-00964 in tests/test_windows_appcontainer.py).
_DIRECTORY_AUTHORITY_OPEN_DENIED = "windows directory handle open failed: winerror=5"


def directory_authority_or_skip(path: os.PathLike[str] | str) -> None:
    """Open the anchored directory authority for ``path`` or skip when -- and
    only when -- an AppContainer token lacks the capability (NF-2026-01071).

    Enters the drive-root authority and the directory authority the way
    production does. Every other error propagates, and outside an
    AppContainer every error propagates.
    """
    from aiworkhub import platform_io, runtime_temp

    if not platform_io.is_windows():
        return
    from aiworkhub import windows_appcontainer

    target = Path(path)
    try:
        with runtime_temp.WindowsDirectoryAuthority(Path(target.anchor)):
            pass
        with runtime_temp.WindowsDirectoryAuthority(target):
            pass
    except runtime_temp.RuntimeTempError as exc:
        message = str(exc)
        if (
            message == _DIRECTORY_AUTHORITY_OPEN_DENIED
            and windows_appcontainer.current_process_is_appcontainer()
        ):
            pytest.skip(
                "windows directory authority unavailable to this token "
                f"({message}; NF-2026-01071)"
            )
        raise


@pytest.fixture
def require_directory_authority():
    return directory_authority_or_skip


# NF-2026-01138: the windows_appcontainer worker sandbox denies the OS
# capabilities probed below (named pipes via multiprocessing, os.symlink /
# Path.symlink_to). Tests that need one carry @pytest.mark.requires_named_pipe
# or @pytest.mark.requires_symlink and skip with an explicit reason where the
# sandbox denies it, so card validation is never failed by the environment
# instead of the code under test. A capable host runs every marked test.


@functools.cache
def can_create_named_pipe() -> bool:
    """Whether this process may open multiprocessing's IPC connection primitive."""
    try:
        parent_conn, child_conn = multiprocessing.connection.Pipe()
    except OSError:
        return False
    parent_conn.close()
    child_conn.close()
    return True


@functools.cache
def can_create_symlink() -> bool:
    """Whether this process may create a filesystem symlink."""
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir:
            target = Path(tmp_dir) / "target"
            target.write_text("probe", encoding="utf-8")
            link = Path(tmp_dir) / "link"
            link.symlink_to(target)
    except OSError:
        return False
    return True


def _skip_unless_capable(
    items: list[pytest.Item], marker_name: str, capable: bool, capability: str
) -> None:
    if capable:
        return
    skip_marker = pytest.mark.skip(reason=f"sandbox_capability_denied:{capability}")
    for item in items:
        if item.get_closest_marker(marker_name) is not None:
            item.add_marker(skip_marker)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    _skip_unless_capable(items, "requires_named_pipe", can_create_named_pipe(), "named_pipe")
    _skip_unless_capable(items, "requires_symlink", can_create_symlink(), "symlink")


# NF-2026-01150: an unmarked test that calls ``Path.symlink_to``/``os.symlink``
# directly (rather than going through a ``@pytest.mark.requires_symlink`` item)
# still hits the sandbox's raw ``OSError`` as a hard failure. Wrap both
# primitives so a denial becomes the same explicit skip instead; a capable
# host leaves both primitives untouched.
#
# NF-2026-01163: the wrappers must never raise a ``BaseException``.
# ``pytest.skip`` raises ``Skipped``, which is one, and pytest itself calls
# ``Path.symlink_to`` while building every ``tmp_path``
# (``_pytest.pathlib._force_symlink`` guards it with ``except Exception``), so
# the skip escaped that handler and EVERY test that merely requested
# ``tmp_path`` was reported ``sandbox_capability_denied:symlink`` while the
# session still exited 0. The wrappers raise ``SymlinkCapabilityDenied``
# instead -- a plain ``OSError`` -- so pytest's own handler, and every
# production ``except OSError``, behaves exactly as it does without the guard.
# The conversion to a skip happens in ``pytest_runtest_makereport`` below,
# which sees only the denials that actually escaped a test.

# The reason ``_skip_unless_capable`` builds for the marker path, reused so
# both routes name the denied capability identically.
SYMLINK_CAPABILITY_DENIED_REASON = "sandbox_capability_denied:symlink"


class SymlinkCapabilityDenied(OSError):
    """A symlink primitive the sandbox denied, raised as a plain ``OSError``."""


def _as_symlink_capability_denial(exc: OSError) -> SymlinkCapabilityDenied:
    """Rebuild ``exc`` as a ``SymlinkCapabilityDenied``, keeping everything a
    caller inspecting the error would read: ``errno``, ``strerror``,
    ``filename``, ``filename2`` and, where the platform has one, ``winerror``.
    """

    denied = SymlinkCapabilityDenied(exc.errno, exc.strerror, exc.filename)
    denied.filename2 = exc.filename2
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        denied.winerror = winerror
    return denied


def _install_symlink_skip_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    if can_create_symlink():
        return

    original_symlink_to = Path.symlink_to
    original_os_symlink = os.symlink

    def _is_symlink_capability_denial(exc: OSError) -> bool:
        return getattr(exc, "winerror", None) == 1314 or exc.errno in {
            errno.EPERM,
            errno.EACCES,
            errno.ENOSYS,
        }

    # ``Path.symlink_to`` reaches ``os.symlink``, so a denial the other wrapper
    # already converted propagates unchanged instead of being wrapped twice.
    def _symlink_to(self, *args, **kwargs):
        try:
            return original_symlink_to(self, *args, **kwargs)
        except SymlinkCapabilityDenied:
            raise
        except OSError as exc:
            if not _is_symlink_capability_denial(exc):
                raise
            raise _as_symlink_capability_denial(exc) from exc

    def _os_symlink(*args, **kwargs):
        try:
            return original_os_symlink(*args, **kwargs)
        except SymlinkCapabilityDenied:
            raise
        except OSError as exc:
            if not _is_symlink_capability_denial(exc):
                raise
            raise _as_symlink_capability_denial(exc) from exc

    monkeypatch.setattr(Path, "symlink_to", _symlink_to)
    monkeypatch.setattr(os, "symlink", _os_symlink)


@pytest.fixture(autouse=True)
def _skip_on_symlink_capability_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_symlink_skip_guard(monkeypatch)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    """Report a symlink capability denial that ESCAPED a test as the skip.

    The wrappers raise an ``OSError`` so pytest's own ``tmp_path`` symlink and
    every production ``except OSError`` keep working (NF-2026-01163); a denial
    that survived to the report is one the test itself needed the capability
    for, which is exactly the case NF-2026-01150 skips.
    """

    report = yield
    if report.when not in {"setup", "call"} or not report.failed:
        return report
    if call.excinfo is None or not isinstance(
        call.excinfo.value, SymlinkCapabilityDenied
    ):
        return report
    path, line = item.reportinfo()[:2]
    report.outcome = "skipped"
    # The 3-tuple ``longrepr`` pytest itself builds for a skip, so the reason
    # reaches ``-rs``, the JUnit report and every other report consumer.
    report.longrepr = (
        os.fspath(path),
        (line or 0) + 1,
        f"Skipped: {SYMLINK_CAPABILITY_DENIED_REASON}",
    )
    return report


# NF-2026-01813: ``core._active_manager_chat_record`` reads the Manager Chat seat
# from ``repo_root()/.aiworkhub/runtime/manager_loop``. A test that does not bind
# AIWORKHUB_REPO to a tmp repo would see the developer's live seat and stamp
# actor ``manager_chat``. Stub it to "no seat" unless the test opts in with
# ``@pytest.mark.live_manager_chat_seat``; a test that patches it itself still wins.
LIVE_MANAGER_CHAT_SEAT_MARKER = "live_manager_chat_seat"


def pytest_configure(config: pytest.Config) -> None:
    _METRIC_CONFIG["config"] = config
    config.addinivalue_line(
        "markers",
        f"{LIVE_MANAGER_CHAT_SEAT_MARKER}: exercise the real "
        "core._active_manager_chat_record instead of the hermetic no-seat stub",
    )
    config.addinivalue_line(
        "markers",
        "real_hub_mail_listener: exercise the real hub_mail_net.ensure_listener "
        "(binds 127.0.0.1 and must stop its listener) instead of the no-spawn stub",
    )
    config.addinivalue_line(
        "markers",
        f"{WALL_CLOCK_BOUND_MARKER}: asserts a real-time deadline scaled by "
        "wall_clock_scale(); tests/test_wall_clock_bounds_nf02548.py inventories "
        "the raw elapsed-time bounds left (NF-2026-02548)",
    )


# A test that drops or replaces ``aiworkhub`` modules in ``sys.modules`` left a second
# package behind: every later test in the process then patched modules nobody used, or
# failed with "module 'aiworkhub' has no attribute ...", depending on the order.
@pytest.fixture(autouse=True)
def stable_aiworkhub_modules():
    before = {name: module for name, module in sys.modules.items() if name.partition(".")[0] == "aiworkhub"}
    package = before.get("aiworkhub")
    yield
    if package is not None and sys.modules.get("aiworkhub") is not package:
        # Submodules first imported under the replaced package belong to that package.
        for name in [n for n in sys.modules if n.startswith("aiworkhub.") and n not in before]:
            del sys.modules[name]
    sys.modules.update(before)


@pytest.fixture(autouse=True)
def hermetic_manager_chat_seat(request: pytest.FixtureRequest, monkeypatch):
    if request.node.get_closest_marker(LIVE_MANAGER_CHAT_SEAT_MARKER) is not None:
        return
    from aiworkhub import core

    monkeypatch.setattr(core, "_active_manager_chat_record", lambda: None)


# NF-2026-03016: the owner's host switch (.aiworkhub/config/neighbour_tests.off) must not
# reach tests that select against this checkout.
@pytest.fixture(autouse=True)
def hermetic_neighbour_tests_switch(monkeypatch):
    from aiworkhub import neighbour_select

    monkeypatch.setattr(neighbour_select, "NEIGHBOUR_TESTS_OFF", ".aiworkhub/config/neighbour_tests.off.hermetic")


# NF-2026-01890: the first Hub Mail use in a fresh tmp home writes enabled=true and
# ``hub_mail_net.ensure_listener`` then Popen-spawned a detached listener on
# 0.0.0.0:47731 that nothing stopped, leaving orphans after the run. Stub
# ``ensure_listener`` to "nothing started" unless the test opts in with
# ``@pytest.mark.real_hub_mail_listener`` (which must bind 127.0.0.1 and stop it).
REAL_HUB_MAIL_LISTENER_MARKER = "real_hub_mail_listener"


@pytest.fixture(autouse=True)
def hermetic_hub_mail_listener(request: pytest.FixtureRequest, monkeypatch):
    from aiworkhub import hub_mail_net

    if request.node.get_closest_marker(REAL_HUB_MAIL_LISTENER_MARKER) is not None:
        # NF-2026-01913: the release kill switch is lifted only for a test that opts in.
        monkeypatch.setattr(hub_mail_net, "LISTENER_DISABLED_IN_RELEASE", False)
        return
    monkeypatch.setattr(hub_mail_net, "ensure_listener", lambda home=None: None)


def _is_link_or_junction(entry: os.DirEntry[str]) -> bool:
    """Whether ``entry`` is a symlink, a Windows junction or another reparse point.

    NF-2026-03043: ``DirEntry.is_symlink`` is ``False`` for a junction, which
    ``Path.rglob`` and ``os.walk`` therefore follow; the reparse-point
    attribute names both.  An entry whose own attributes are unreadable counts
    as a link, so it is never followed.
    """

    try:
        if entry.is_symlink():
            return True
        attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    except OSError:
        return True
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _hub_mail_listener_homes(basetemp: Path) -> Iterator[tuple[Path, Path]]:
    """``(home, pidfile)`` for each listener pidfile reached through real directories.

    NF-2026-03043: ``basetemp.rglob`` followed Windows junctions, so a junction
    loop left under basetemp walked without end in session teardown, and a
    junction elsewhere led the walk outside basetemp.  This walk lists each
    real directory once and never descends into a symlink or junction; a
    pidfile counts only as a regular file whose every part below the walk's
    root is real.  Where the pidfile sits in a home is hub_mail_net's own rule.
    """

    from aiworkhub import hub_mail_net

    anchor = Path("home")
    *folders, name = hub_mail_net.pidfile_path(anchor).relative_to(anchor).parts
    stack = [basetemp]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as listing:
                entries = list(listing)
        except OSError:
            continue
        in_mail_root = directory.parts[len(directory.parts) - len(folders):] == tuple(folders)
        for entry in entries:
            if _is_link_or_junction(entry):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif in_mail_root and entry.name == name and entry.is_file(follow_symlinks=False):
                    pidfile = Path(entry.path)
                    yield pidfile.parents[len(folders)], pidfile
            except OSError:
                continue


def stop_leftover_hub_mail_listeners(basetemp: Path) -> None:
    """Stop listeners whose pidfile lies under ``basetemp`` and reap spawned children.

    Only homes beneath ``basetemp`` are touched; a pidfile elsewhere is never read,
    and the walk never follows a directory symlink or junction (NF-2026-03043).
    """

    from aiworkhub import hub_mail_net

    for home, pidfile in _hub_mail_listener_homes(basetemp):
        if not (is_beneath(home, basetemp) and is_beneath(pidfile, basetemp)):
            continue
        try:
            hub_mail_net.stop_listener(home, wait_seconds=3.0)
        except Exception:  # noqa: BLE001 - best-effort teardown, one bad home must not hide the rest
            pass
    for process in list(hub_mail_net._SPAWNED):
        if process.poll() is not None:
            continue
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@pytest.fixture(autouse=True, scope="session")
def hub_mail_listener_session_finalizer(tmp_path_factory: pytest.TempPathFactory):
    yield
    stop_leftover_hub_mail_listeners(tmp_path_factory.getbasetemp())


# NF-2026-01823: a print inside ``capsys.disabled()`` in an xdist worker never
# reaches the controller's stdout. A metric line is therefore recorded as a test
# user property, which xdist ships to the controller, and printed once there.
AIWORKHUB_METRIC_PROPERTY = "aiworkhub_metric"
_METRIC_LINES_KEY = pytest.StashKey[dict]()


@pytest.fixture
def aiworkhub_metric(request: pytest.FixtureRequest):
    def record(line: str) -> None:
        request.node.user_properties.append((AIWORKHUB_METRIC_PROPERTY, str(line)))

    return record


def _in_xdist_worker(config: pytest.Config) -> bool:
    return hasattr(config, "workerinput")


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    config = _METRIC_CONFIG.get("config")
    if config is None or _in_xdist_worker(config):
        return
    lines = [
        value
        for name, value in getattr(report, "user_properties", ())
        if name == AIWORKHUB_METRIC_PROPERTY
    ]
    if not lines:
        return
    collected = config.stash.setdefault(_METRIC_LINES_KEY, {})
    # Every phase report of one test carries the properties so far; keep the longest.
    if len(lines) >= len(collected.get(report.nodeid, ())):
        collected[report.nodeid] = lines


_METRIC_CONFIG: dict = {}

_REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def short_tmp(tmp_path_factory: pytest.TempPathFactory):
    """NF-2026-02004: a shallow directory for union-named git worktree tests.

    pytest's own temp root is so deep that tmp_path-derived union worktree
    paths exceed git's path limit ("$GIT_DIR too big").  This one is
    ``<repo>/.aiworkhub/temp/s/<8 hex>`` -- the repository-owned temp root,
    never ``tempfile.gettempdir()`` -- owner-stamped so the retention janitor
    reclaims it by age if this process dies, and removed at teardown.  A
    worktree whose ``.aiworkhub`` the sandbox will not let it write falls back
    to this run's own pytest temp, itself the request's in-repo scratch.
    """
    from aiworkhub import runtime_temp

    try:
        path = runtime_temp.short_temp_dir(_REPO_ROOT)
        owned = True
    except (OSError, runtime_temp.RuntimeTempError):
        path, owned = tmp_path_factory.mktemp("lu"), False
    yield path
    if owned:
        try:
            runtime_temp.dispose_request_temp(path, repo=_REPO_ROOT)
        except (OSError, runtime_temp.RuntimeTempError):
            pass


# NF-2026-01044: inside the AppContainer validation lane native git cannot read
# its own cwd (measured by the manager on the host): git's mingw getcwd falls
# back from GetFinalPathNameByHandleW (no mount-manager access in a container)
# to GetLongPathNameW, which needs the parent of every 8.3-shaped component
# listable -- including the drive root, which is outside the repository and
# must never get an ACL.  No grant inside the repo can fix it, so tests that
# need native git skip there, keyed on this ONE measured probe only.
NATIVE_GIT_CWD_BLOCKED_MARKER = "current working directory"
NATIVE_GIT_CWD_SKIP_REASON = (
    "NF-2026-01044: native git cannot read its cwd inside the AppContainer "
    "validation lane; host/CI run it"
)


def native_git_cwd_blocked_by(stderr: str) -> bool:
    """Whether git's stderr names exactly the measured cwd failure."""

    return NATIVE_GIT_CWD_BLOCKED_MARKER in (stderr or "").casefold()


# NF-2026-02609: pytest names a test's ``tmp_path`` ``<test name cut to 30
# chars><n>`` under the basetemp, and most git fixtures work in a ``repo``
# directory below it. The condition is path-shaped (git's getcwd fallback chokes
# on certain components), so the probe must run in the SAME shape: a short
# ``gcwd0`` directory answered "not blocked" while the tests' own git calls
# failed with the fatal cwd text in the same lane.
NATIVE_GIT_CWD_PROBE_DIR_NAME = "test_native_git_cwd_probe_dir_"  # 30 chars, as tmp_path's
NATIVE_GIT_CWD_PROBE_NESTED = "repo"


def _git_cwd_blocked_in(git: str, cwd: Path) -> bool:
    """Whether ``git rev-parse --git-dir`` in ``cwd`` names the measured cwd failure.

    Any other outcome (launch error, timeout, "not a git repository") is False.
    """

    try:
        result = subprocess.run(
            [git, "rev-parse", "--git-dir"],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return native_git_cwd_blocked_by(result.stderr)


def probe_native_git_cwd_blocked(tmp_path_factory: pytest.TempPathFactory) -> bool:
    """Run ``git rev-parse --git-dir`` in the directory shapes the tests use.

    The probe directories sit under the same basetemp and carry the same name
    shape as a test's ``tmp_path`` (a 30-character name plus a number), one at
    that level and one in a nested ``repo`` directory.  Blocked when stderr
    carries the measured cwd error for ANY of them.  Every other outcome --
    git missing, a launch error, a timeout, "not a git repository" -- is NOT
    blocked: the probe fails open to running the test, so an unknown result
    never turns into a skip.
    """

    import shutil

    git = shutil.which("git")
    if not git:
        return False
    try:
        top = tmp_path_factory.mktemp(NATIVE_GIT_CWD_PROBE_DIR_NAME, numbered=True)
        nested = top / NATIVE_GIT_CWD_PROBE_NESTED
        nested.mkdir()
    except OSError:
        return False
    return any(_git_cwd_blocked_in(git, cwd) for cwd in (top, nested))


_NATIVE_GIT_CWD_BLOCKED_KEY = pytest.StashKey[bool]()


def _session_native_git_cwd_blocked(
    config: pytest.Config, tmp_path_factory: pytest.TempPathFactory | None
) -> bool:
    """The probe result, computed at most once per session (config.stash)."""

    cached = config.stash.get(_NATIVE_GIT_CWD_BLOCKED_KEY, None)
    if cached is not None:
        return cached
    if tmp_path_factory is None:
        # No temp factory to probe in: fail open, never cache an unknown.
        return False
    blocked = probe_native_git_cwd_blocked(tmp_path_factory)
    config.stash[_NATIVE_GIT_CWD_BLOCKED_KEY] = blocked
    return blocked


@pytest.fixture(scope="session")
def native_git_cwd_blocked(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> bool:
    """Run ``git rev-parse --git-dir`` ONCE per session; see the probe."""

    return _session_native_git_cwd_blocked(request.config, tmp_path_factory)


@pytest.fixture
def native_git_cwd_or_skip(native_git_cwd_blocked: bool) -> None:
    if native_git_cwd_blocked:
        pytest.skip(NATIVE_GIT_CWD_SKIP_REASON)


def _is_git_argv0(cmd: object) -> bool:
    if isinstance(cmd, (str, bytes, os.PathLike)):
        first: object = cmd
    else:
        try:
            first = next(iter(cmd))  # type: ignore[call-overload]
        except (TypeError, StopIteration):
            return False
    try:
        name = os.fsdecode(first)  # type: ignore[arg-type]
    except TypeError:
        return False
    if isinstance(cmd, (str, bytes)):
        # A command-line string: argv[0] is its first token, not the whole line.
        try:
            parts = shlex.split(name, posix=os.name != "nt")
        except ValueError:
            return False
        name = parts[0].strip("\"") if parts else ""
    base = name.replace("\\", "/").rsplit("/", 1)[-1].casefold()
    return base in ("git", "git.exe")


def _text_of(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else ""


# Git's die() text: it survives a helper re-raising stderr as its own type.
_NATIVE_GIT_CWD_FATAL_TEXT = "fatal: unable to get " + NATIVE_GIT_CWD_BLOCKED_MARKER


def _exception_message(exc: BaseException) -> str:
    try:
        return str(exc)
    except Exception:
        # A broken __str__ is no evidence: the failure stays red.
        return ""


def _is_git_called_process_error(exc: BaseException) -> bool:
    message = _exception_message(exc)
    if _NATIVE_GIT_CWD_FATAL_TEXT in message.casefold():
        return True
    if isinstance(exc, AssertionError):
        # `assert _git(...).returncode == 0`: pytest renders the CompletedProcess.
        return "CompletedProcess(" in message and native_git_cwd_blocked_by(message)
    if not isinstance(exc, subprocess.CalledProcessError):
        return False
    if _is_git_argv0(exc.cmd):
        return True
    return native_git_cwd_blocked_by(_text_of(exc.stderr)) or native_git_cwd_blocked_by(
        _text_of(exc.output)
    )


def _git_called_process_error_in_chain(exc: BaseException | None) -> bool:
    seen: set[int] = set()
    pending: list[BaseException] = [exc] if exc is not None else []
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if _is_git_called_process_error(current):
            return True
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)
    return False


def is_lane_git_failure(exc: BaseException, blocked: bool) -> bool:
    """NF-2026-01046: a failure that is the lane's native-git cwd block.

    True only when the probe says blocked AND ``exc`` or any exception in its
    __cause__/__context__ chain is a CalledProcessError whose argv[0] is git
    or whose stderr/output carries NATIVE_GIT_CWD_BLOCKED_MARKER, or an
    AssertionError rendering a CompletedProcess that carries that marker, or
    any exception whose message carries git's fatal cwd text.
    """

    return bool(blocked) and _git_called_process_error_in_chain(exc)


# NF-2026-01046: a distinct name, or this would rebind (and silently drop) the
# symlink-denial makereport wrapper above; ``specname`` keeps the hook.
@pytest.hookimpl(hookwrapper=True, specname="pytest_runtest_makereport")
def pytest_lane_git_failure_makereport(item: pytest.Item, call: pytest.CallInfo):
    outcome = yield
    report = outcome.get_result()
    if report.when not in ("setup", "call") or not report.failed:
        return
    if call.excinfo is None:
        return
    exc = call.excinfo.value
    # Shape first: a host run with no git-shaped failure never probes.
    if not _git_called_process_error_in_chain(exc):
        return
    factory = getattr(item.config, "_tmp_path_factory", None)
    blocked = _session_native_git_cwd_blocked(item.config, factory)
    if not is_lane_git_failure(exc, blocked):
        return
    _path, lineno, _name = item.location
    report.outcome = "skipped"
    report.longrepr = (
        str(item.path),
        (lineno or 0) + 1,
        "Skipped: " + NATIVE_GIT_CWD_SKIP_REASON,
    )


def pytest_terminal_summary(terminalreporter, config: pytest.Config) -> None:
    if _in_xdist_worker(config):
        return
    for lines in config.stash.get(_METRIC_LINES_KEY, {}).values():
        for line in lines:
            terminalreporter.write_line(line)
