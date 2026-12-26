"""Sandbox launch extras for Linux workers: /dev/shm SemLock grant and CPU budget.

NF-2026-02239.  Inside the Linux landlock sandbox a worker's own
``multiprocessing`` build fell back to one process because POSIX semaphores
(``sem_open`` beneath ``/dev/shm``) were denied, while NF-2026-01740 had granted
the /dev/shm beneath-rule only to VALIDATION commands that need SemLock.  This
module owns the parent-side half of the fix so ``worker_workspace`` (at its line
ratchet ceiling) only forwards the result:

* :func:`landlock_semlock_dev_shm_flags` -- the landlock-exec flag pair.  The
  two lanes now agree (NF-2026-02355): a validation launch (one with an exec
  scratch) carries ``--semlock-dev-shm`` whenever the gate opens, whether or
  not the static SemLock detector requested it, so indirect SemLock use that
  works in the worker no longer goes red at hub validation; a provider/worker
  launch carries ``--worker-semlock-dev-shm``.  Requesting the validation rule
  without an exec scratch is still refused.  Both are decided by the ONE
  existing gate, :func:`validation_runner.landlock_semlock_dev_shm_root` (a
  real, non-symlink directory), and the child grants both through the same
  ``_landlock_semlock_dev_shm_rule`` with the same sem_open-only rights.
* :func:`cpu_budget_env` -- ``AIWORKHUB_CPU_BUDGET`` for the worker and
  validation environments, derived from the observed core count with the
  repository's own pool headroom (:func:`platform_io.sandbox_slot_count`).

* :func:`build_parallel_env` -- ``CMAKE_BUILD_PARALLEL_LEVEL`` for a validation
  row, on every backend.

The Windows AppContainer path never reaches the landlock branch and receives no
``AIWORKHUB_CPU_BUDGET``, so its launch arguments stay unchanged.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from . import host_heavy_slots, validation_runner
from .platform_io import sandbox_slot_count

CPU_BUDGET_ENV = "AIWORKHUB_CPU_BUDGET"
BUILD_PARALLEL_ENV = "CMAKE_BUILD_PARALLEL_LEVEL"
VALIDATION_SEMLOCK_DEV_SHM_FLAG = "--semlock-dev-shm"
WORKER_SEMLOCK_DEV_SHM_FLAG = "--worker-semlock-dev-shm"
# Backends whose launch contract this module must leave untouched.
_UNCHANGED_BACKENDS = frozenset({"windows_appcontainer"})
# An override longer than this is not a core count on any real host; refusing
# it before ``int()`` keeps the parse bounded.
_MAX_OVERRIDE_DIGITS = 6


def landlock_semlock_dev_shm_flags(
    requested: bool, validation_exec_scratch: Path | None
) -> list[str]:
    """Return the /dev/shm SemLock landlock-exec flag pair, or ``[]``.

    The worker and validation lanes agree (NF-2026-02355): a validation launch
    (one with an exec scratch) gains ``--semlock-dev-shm`` whenever the gate
    returns a root, regardless of ``requested`` -- the static SemLock detector
    cannot see indirect use (a library, conftest or helper), and that use
    already works in the worker sandbox.  A provider/worker launch (no exec
    scratch) gains ``--worker-semlock-dev-shm``.  Requesting the rule without an
    exec scratch still fails closed.  Either way the root comes from the single
    existing gate, so the rule exists exactly where the SemLock preflight would
    grant it, and ``[]`` for every lane when the gate is closed.
    """
    if validation_exec_scratch is None:
        if requested:
            from .worker_workspace import WorkspaceError

            raise WorkspaceError("landlock_semlock_dev_shm_requires_validation")
        flag = WORKER_SEMLOCK_DEV_SHM_FLAG
    else:
        flag = VALIDATION_SEMLOCK_DEV_SHM_FLAG
    root = validation_runner.landlock_semlock_dev_shm_root()
    return [flag, root] if root is not None else []


def observed_cpu_count(cpu_count: int | None = None) -> int:
    """The observed core count (``os.cpu_count()`` unless supplied), at least 1."""
    observed = os.cpu_count() if cpu_count is None else cpu_count
    return max(1, int(observed or 1))


def derived_cpu_budget(cpu_count: int | None = None) -> int:
    """``max(1, observed cores - headroom)`` with the repository's pool headroom.

    The headroom is the one ``platform_io.sandbox_slot_count`` already applies
    to sandbox slots: one core stays with the interactive MCP server.
    """
    return sandbox_slot_count(observed_cpu_count(cpu_count))


def parse_cpu_budget_override(raw: str | None, cpu_count: int | None = None) -> int | None:
    """Return a valid operator override, or ``None`` when absent or invalid.

    Valid means plain ASCII decimal digits naming a whole number of cores from
    1 up to the observed core count; anything else (empty, signed, zero, a
    float, more cores than the host has) is not a budget and is ignored so the
    derived value applies instead.
    """
    if raw is None:
        return None
    text = raw.strip()
    if not text or len(text) > _MAX_OVERRIDE_DIGITS:
        return None
    if not (text.isascii() and text.isdigit()):
        return None
    value = int(text)
    if value < 1 or value > observed_cpu_count(cpu_count):
        return None
    return value


def resolve_cpu_budget(
    environ: Mapping[str, str] | None = None, cpu_count: int | None = None
) -> int:
    """The operator's valid ``AIWORKHUB_CPU_BUDGET``, else the derived budget."""
    source = os.environ if environ is None else environ
    override = parse_cpu_budget_override(source.get(CPU_BUDGET_ENV), cpu_count)
    return override if override is not None else derived_cpu_budget(cpu_count)


def cpu_budget_env(
    backend: str | None,
    *,
    environ: Mapping[str, str] | None = None,
    cpu_count: int | None = None,
) -> dict[str, str]:
    """``{AIWORKHUB_CPU_BUDGET: <n>}`` for a worker or validation environment.

    Empty for the Windows AppContainer backend, whose launch contract is
    deliberately unchanged.  ``environ`` defaults to the coordinator's own
    environment, which is where an operator override is set.
    """
    if backend in _UNCHANGED_BACKENDS:
        return {}
    return {CPU_BUDGET_ENV: str(resolve_cpu_budget(environ, cpu_count))}


def build_parallel_env(tokens: Sequence[str], env: Mapping[str, str]) -> dict[str, str]:
    """``{CMAKE_BUILD_PARALLEL_LEVEL: <n>}`` for one validation row, on every backend.

    ``cmake --build`` with a Makefiles generator compiles one file at a time
    unless told otherwise, so a full build in a new worktree took 7-19 minutes on
    a 16-core host.  CMake reads this variable only when neither the command
    (``-j``/``--parallel``) nor the build preset (``jobs``) names a width; a value
    the row already carries is kept.  Test parallelism (``CTEST_PARALLEL_LEVEL``)
    is not set: a project's tests may share files, a compile step does not.

    A ``cmake --build`` row gets the cores measured idle now
    (``host_heavy_slots.elastic_run_cores``) within the memory bound of
    ``validation_runner.bounded_xdist_workers``.  Any other row (a script that
    may start CMake itself) gets one heavy slot's fixed share, so no row pays the
    one-second CPU sample for a build it may never start.
    """
    if any(name.upper() == BUILD_PARALLEL_ENV for name in env):
        return {}
    width = host_heavy_slots.per_run_cores()
    program = tokens[0].replace("\\", "/").rsplit("/", 1)[-1].lower() if tokens else ""
    if program in ("cmake", "cmake.exe") and "--build" in tokens:
        width = host_heavy_slots.elastic_run_cores()
    return {BUILD_PARALLEL_ENV: str(max(1, min(width, validation_runner.bounded_xdist_workers())))}
