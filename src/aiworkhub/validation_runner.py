"""Terminal-state truth for worker-sandbox validation (NF-WAVE-SANDBOX-TRUTH).

A worker's own validation can be wrong in two directions that ``validation_failed``
alone cannot express:

* the candidate genuinely failed its gate (a real test/lint/type failure), or
* the command could not run *here at all* -- a forbidden spawn, a refused chmod,
  an absent interpreter, or a missing validator package.

``validation_failed`` is non-operational: ``accept_review``, ``mark_done`` and
``retry_terminal`` all refuse it, so a card that reaches it for an environmental
reason can only be closed by archiving and reissuing (a supersede). This module
separates the two cases so the second becomes a distinct, operationally
recoverable terminal state that *names* the restriction, while the first keeps
its exact, acceptance-blocking meaning.

It is deliberately dependency-light (stdlib only) and never imports
``worker_workspace``: the import edge runs one way (``worker_workspace`` imports
this), so classification stays reusable and unit-testable without a sandbox.
"""

from __future__ import annotations

import ast
import os
import re
import shlex
import stat
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

try:
    from .validation_output_distill import parse_summary_entry
except ImportError:  # loaded as a top-level module, as windows_appcontainer allows
    from validation_output_distill import parse_summary_entry

# ---- terminal states --------------------------------------------------------
# ``validation_failed`` is unchanged: the candidate failed its gate and must not
# be accepted. It is retained here as the single source of truth for the string
# so callers never drift from core.py's spelling.
VALIDATION_FAILED = "validation_failed"
# NF-2026-00271 / NF-2026-00298: a NEW, additional terminal state -- never a
# relabelling of a real failure. The command could not run in this sandbox. It
# still blocks acceptance (an unvalidated candidate is not acceptable) but is
# recoverable by re-running in a corrected environment, so it does NOT require a
# supersede the way ``validation_failed`` does.
VALIDATION_ENVIRONMENT_BLOCKED = "validation_environment_blocked"
VALIDATION_PASSED = "validation_passed"

# ---- restriction taxonomy (the names a blocked state must carry) ------------
RESTRICTION_FORBIDDEN_SPAWN = "forbidden_spawn"
RESTRICTION_REFUSED_CHMOD = "refused_chmod"
RESTRICTION_ABSENT_INTERPRETER = "absent_interpreter"
RESTRICTION_MISSING_PACKAGE = "missing_package"
RESTRICTION_METADATA_BROKER_DENIAL = "metadata_broker_denial"
VALIDATION_UNSUPPORTED_IN_SANDBOX = "validation_unsupported_in_sandbox"
SEMLOCK_PRIMITIVE = "multiprocessing.SemLock"
SEMLOCK_PROBE_SCHEMA = "aiworkhub.semlock_capability_probe.v1"
SEMLOCK_TRUSTED_EXIT_SUPPORTED_POSIX = 70
SEMLOCK_TRUSTED_EXIT_SUPPORTED_NAMED = 71
SEMLOCK_TRUSTED_EXIT_DENIED_POSIX = 80
SEMLOCK_TRUSTED_EXIT_DENIED_NAMED = 81
SEMLOCK_TRUSTED_PROBE_SOURCE = (
    "import multiprocessing as m,sys\n"
    "try:\n"
    " l=m.get_context().Lock()\n"
    " n=str(getattr(getattr(l,'_semlock',None),'name','') or '')\n"
    " t=n.replace('\\\\','/').lower()\n"
    " raise SystemExit(71 if ('shm' not in t and not t.startswith('/')) else 70)\n"
    "except PermissionError as e:\n"
    " f=str(getattr(e,'filename','') or '')\n"
    " t=f.replace('\\\\','/').lower()\n"
    " n=bool(f) or str(getattr(sys,'platform','')).startswith('win')\n"
    " raise SystemExit(81 if not ('shm' in t or '/mp-' in t or not n) else 80)\n"
)
# create-time-only restrictions (a card that declares such a command can never
# succeed inside a worker sandbox and is rejected before a worker spends tokens)
RESTRICTION_FULL_REPOSITORY_SUITE = "full_repository_suite"
RESTRICTION_SUBPROCESS_PYTEST = "subprocess_pytest"

# ``worker_workspace._validation_failure_class`` is deliberately NOT consulted
# here. That heuristic derives its label partly from the candidate's own
# stdout/stderr ("permission denied", "not found"), which the candidate
# controls and which a genuine gate failure can legitimately contain -- an
# ``assert 'x' not found in ...``, a ``KeyError`` message, a test that asserts
# ``FileNotFoundError``/``PermissionError``. Letting that text pick the terminal
# state would let a real gate failure downgrade itself to the recoverable
# environment-blocked state, which is exactly the weakening of
# ``validation_failed`` this card forbids. ``row_restriction`` keys on
# STRUCTURAL signals only (see its docstring).

# Only a *validator* package going missing is an environment restriction; a
# module the candidate itself was supposed to provide is a genuine failure.
#
# Explicit boundary (raised on review): ``missing_package`` is INTENTIONALLY
# restricted to the validator toolchain the runner itself invokes -- pytest,
# ruff, mypy, coverage. This is not an accident of a hardcoded list waiting to be
# widened: it is the trust boundary. A NON-validator module being absent (a
# module the candidate was supposed to ship, a dependency its own tests import)
# is by definition the candidate's OWN failure, so it must stay
# ``validation_failed`` and require a supersede -- widening this set to "any
# absent module" would relabel real gate failures as recoverable, the one thing
# this card forbids. An absent validator outside this set therefore stays
# ``validation_failed`` on purpose, not by oversight.
_KNOWN_VALIDATOR_MODULES = frozenset({"pytest", "ruff", "mypy", "coverage"})

_CHMOD_TOKENS = (
    "chmod",
    "fchmod",
    "fchmodat",
    "chown",
    "fchown",
    "lchown",
    "setuid",
    "setgid",
    "suid",
    "sgid",
    "setxattr",
    "utimensat",
)


@dataclass(frozen=True)
class TerminalState:
    """The terminal disposition of one validation batch.

    ``requires_supersede`` is the operational distinction between the two
    terminal states: ``validation_failed`` requires archiving+reissuing to
    clear, while the environment-blocked state clears by re-running in a
    corrected environment.
    """

    state: str
    recoverable: bool
    requires_supersede: bool
    blocks_acceptance: bool
    restriction: str | None = None
    restrictions: tuple[str, ...] = ()
    command: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class ValidationCapabilityProfile:
    """Mechanically derived requirements for one coordinator validation lane."""

    capabilities: tuple[str, ...]
    backend: str
    profile: str = "metadata_isolated_v1"


@dataclass(frozen=True)
class ValidationReplayDecision:
    replay: bool
    reason: str
    profile: ValidationCapabilityProfile | None = None


_STRUCTURAL_CAPABILITIES = frozenset(
    {"chmod", "hardlink", "deleted_fd", "git_metadata", "nested_landlock"}
)


def derive_validation_capability_profile(
    commands: Iterable[str], results: Iterable[Mapping[str, Any]], *, backend: str
) -> ValidationCapabilityProfile | None:
    """Derive replay needs only from declarations and authenticated broker facts."""

    declared = tuple(command for command in commands if isinstance(command, str))
    if not declared:
        return None
    capabilities: set[str] = set()
    for row in results:
        denials = row.get("metadata_broker_denials")
        if row.get("metadata_broker_denial_attributed") is not True or not isinstance(
            denials, (list, tuple)
        ):
            continue
        for denial in denials:
            if not isinstance(denial, Mapping) or not (
                denial.get("schema") == "aiworkhub.metadata_broker_denial.v1"
                and denial.get("authenticated") is True
                and denial.get("terminal") is True
                and isinstance(denial.get("syscall_nr"), int)
            ):
                continue
            reason = str(denial.get("reason") or "").lower()
            if "deleted" in reason or "unlinked" in reason:
                capabilities.add("deleted_fd")
            elif "link" in reason:
                capabilities.add("hardlink")
            elif "git" in reason or "config.lock" in reason:
                capabilities.add("git_metadata")
            elif "landlock" in reason or "nested" in reason:
                capabilities.add("nested_landlock")
            elif any(token in reason for token in _CHMOD_TOKENS):
                capabilities.add("chmod")
            elif reason == "oserror_eperm":
                # The broker intentionally emits a path-free errno for kernel
                # denials. Resolve that authenticated fact with authoritative
                # declared test metadata, never candidate stderr.
                declaration = " ".join(declared).lower()
                if "hardlink" in declaration or "hard_link" in declaration:
                    capabilities.add("hardlink")
                elif "deleted_fd" in declaration or "deleted-fd" in declaration:
                    capabilities.add("deleted_fd")
                elif "landlock" in declaration:
                    capabilities.add("nested_landlock")
                elif (
                    re.search(r"(?<![a-z0-9])git(?![a-z0-9])", declaration)
                    or "config.lock" in declaration
                ):
                    capabilities.add("git_metadata")
                elif any(token in declaration for token in _CHMOD_TOKENS):
                    capabilities.add("chmod")
    if not capabilities:
        return None
    return ValidationCapabilityProfile(tuple(sorted(capabilities)), backend)


def plan_validation_capability_replay(
    commands: Iterable[str],
    results: Iterable[Mapping[str, Any]],
    *,
    backend: str,
    already_replayed: bool = False,
) -> ValidationReplayDecision:
    """Authorize at most one least-privilege replay; fail closed otherwise."""

    if already_replayed:
        return ValidationReplayDecision(False, "validation_capability_replay_exhausted")
    rows = list(results)
    terminal = classify_validation_results(rows)
    if terminal.state != VALIDATION_ENVIRONMENT_BLOCKED or terminal.restrictions != (
        RESTRICTION_METADATA_BROKER_DENIAL,
    ):
        return ValidationReplayDecision(False, "failure_not_authenticated_structural_denial")
    profile = derive_validation_capability_profile(commands, rows, backend=backend)
    if profile is None:
        return ValidationReplayDecision(False, "authenticated_capability_unresolved")
    if backend != "landlock" or not set(profile.capabilities) <= _STRUCTURAL_CAPABILITIES:
        return ValidationReplayDecision(
            False, f"compatible_validation_lane_unavailable:backend={backend}", profile
        )
    # The implemented replay plants nested-workspace authority; it does not
    # change the broker or provide a different metadata isolation boundary.
    # Repeating hardlink/deleted-fd/chmod denials would therefore run the same
    # forbidden syscall again, not supply the advertised capability.
    unsupported = set(profile.capabilities) - {"nested_landlock", "git_metadata"}
    if unsupported:
        return ValidationReplayDecision(
            False,
            "compatible_validation_lane_unavailable:backend=landlock:capabilities="
            + ",".join(sorted(unsupported)),
            profile,
        )
    return ValidationReplayDecision(True, "authenticated_structural_denial", profile)


def construct_multiprocessing_semlock() -> str:
    import multiprocessing

    lock = multiprocessing.get_context().Lock()
    name = str(getattr(getattr(lock, "_semlock", None), "name", "") or "")
    normalized = name.replace("\\", "/").lower()
    if "shm" in normalized or normalized.startswith("/"):
        return "posix_shm"
    return "named_semaphore"


def _semlock_backend_from_exc(exc: BaseException) -> str:
    filename = str(getattr(exc, "filename", "") or "")
    text = filename.replace("\\", "/").lower()
    if "shm" in text or "/mp-" in text:
        return "posix_shm"
    if filename:
        return "named_semaphore"
    import sys

    if str(getattr(sys, "platform", "")).startswith("win"):
        return "named_semaphore"
    return "posix_shm"


def probe_multiprocessing_semlock(
    *, construct: Callable[[], str] | None = None
) -> dict[str, Any]:
    builder = construct or construct_multiprocessing_semlock
    try:
        backend = builder()
    except PermissionError as exc:
        return {
            "schema": SEMLOCK_PROBE_SCHEMA,
            "supported": False,
            "primitive": SEMLOCK_PRIMITIVE,
            "backend": _semlock_backend_from_exc(exc),
        }
    return {
        "schema": SEMLOCK_PROBE_SCHEMA,
        "supported": True,
        "primitive": SEMLOCK_PRIMITIVE,
        "backend": backend,
    }


def trusted_semlock_probe_argv(python_executable: str) -> list[str]:
    return [str(python_executable), "-c", str(SEMLOCK_TRUSTED_PROBE_SOURCE)]


def decode_trusted_semlock_exit(returncode: int) -> dict[str, Any] | None:
    decoded = {
        SEMLOCK_TRUSTED_EXIT_SUPPORTED_POSIX: (True, "posix_shm"),
        SEMLOCK_TRUSTED_EXIT_SUPPORTED_NAMED: (True, "named_semaphore"),
        SEMLOCK_TRUSTED_EXIT_DENIED_POSIX: (False, "posix_shm"),
        SEMLOCK_TRUSTED_EXIT_DENIED_NAMED: (False, "named_semaphore"),
    }.get(returncode)
    if decoded is None:
        return None
    supported, backend = decoded
    return {
        "schema": SEMLOCK_PROBE_SCHEMA,
        "supported": supported,
        "primitive": SEMLOCK_PRIMITIVE,
        "backend": backend,
    }


def attributed_semlock_capability_row(
    command: str, probe: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "command": command,
        "returncode": 1,
        "capability_probe_attributed": True,
        "capability_probe": dict(probe),
    }


def _source_needs_semlock(text: str) -> bool:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return False
    ctors = {
        "SemLock",
        "Lock",
        "RLock",
        "Semaphore",
        "BoundedSemaphore",
        "Condition",
        "Event",
        "Queue",
        "JoinableQueue",
        "SimpleQueue",
        # NF-2026-01740: a Pool builds SimpleQueue locks, i.e. SemLocks, at once.
        "Pool",
    }
    mp_names: set[str] = set()
    ctx_names: set[str] = set()
    ctor_names: set[str] = set()
    get_context_names: set[str] = set()

    def _mp_module(name: str | None) -> bool:
        return bool(name) and name.split(".", 1)[0] == "multiprocessing"

    def _bind(target: ast.AST, names: set[str]) -> None:
        if isinstance(target, ast.Name):
            names.add(target.id)

    def _root_name(node: ast.AST) -> str | None:
        while isinstance(node, ast.Attribute):
            node = node.value
        return node.id if isinstance(node, ast.Name) else None

    def _is_get_context(node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if isinstance(func, ast.Name):
            return func.id in get_context_names
        return (
            isinstance(func, ast.Attribute)
            and func.attr == "get_context"
            and _root_name(func.value) in mp_names
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _mp_module(alias.name):
                    mp_names.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and _mp_module(node.module):
            for alias in node.names:
                bound = alias.asname or alias.name
                if alias.name in ctors:
                    ctor_names.add(bound)
                elif alias.name == "get_context":
                    get_context_names.add(bound)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_get_context(node.value):
            for target in node.targets:
                _bind(target, ctx_names)
        elif (
            isinstance(node, ast.AnnAssign)
            and node.value is not None
            and _is_get_context(node.value)
        ):
            _bind(node.target, ctx_names)
        elif isinstance(node, ast.NamedExpr) and _is_get_context(node.value):
            _bind(node.target, ctx_names)
    owners = mp_names | ctx_names
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in ctor_names:
            return True
        if isinstance(func, ast.Attribute) and func.attr in ctors:
            owner = func.value
            if _is_get_context(owner) or _root_name(owner) in owners:
                return True
    return False


def command_needs_multiprocessing_semlock(
    command: str, *, source_text: Callable[[str], str | None] | None = None
) -> bool:
    for segment in _command_segments(str(command)):
        if segment and _PYTHON_INTERPRETER_RE.match(_program_basename(segment[0])):
            for index, token in enumerate(segment):
                if token == "-c" and index + 1 < len(segment):
                    if _source_needs_semlock(segment[index + 1]):
                        return True
                    break
        pytest_args = _pytest_args(segment)
        if pytest_args is None or source_text is None:
            continue
        for kind, name, _value in _iter_pytest_args(pytest_args):
            if kind != "positional":
                continue
            relative = name.split("::", 1)[0]
            if not relative.endswith(".py"):
                continue
            text = source_text(relative)
            if isinstance(text, str) and _source_needs_semlock(text):
                return True
    return False


# NF-2026-01740: the one POSIX shared-memory root a Linux ``_multiprocessing.SemLock``
# (glibc ``sem_open``) creates, links and unlinks its semaphore file beneath.
LANDLOCK_SEMLOCK_DEV_SHM = "/dev/shm"


def landlock_semlock_dev_shm_root(root: str = LANDLOCK_SEMLOCK_DEV_SHM) -> str | None:
    """Return ``root`` iff it exists as a real (non-symlink) directory.

    This is the single gate for the landlock VALIDATION ruleset's /dev/shm rule
    and for the preflight that grants SemLock because that rule is present, so
    the two can never disagree. Absent (Windows, macOS, a container without
    /dev/shm), a symlink, or any other file type yields ``None``: no rule.
    """
    try:
        status = os.lstat(root)
    except OSError:
        return None
    return root if stat.S_ISDIR(status.st_mode) else None


# NF-2026-01740: bound on one candidate source file the SemLock need predicate reads.
CANDIDATE_SOURCE_MAX_BYTES = 1024 * 1024


def read_candidate_source(root: Path, relative: str) -> str | None:
    """Return one candidate file's UTF-8 text beneath ``root``, or ``None``.

    The single reader behind both the batch SemLock preflight and the
    per-command landlock /dev/shm rule, so the grant and the rule judge
    identical bytes. ``None`` unless ``relative`` is a relative POSIX path
    without ``..`` that resolves beneath ``root`` and names a regular file --
    opened without following a final symlink or blocking on a FIFO -- of at most
    ``CANDIDATE_SOURCE_MAX_BYTES`` that decodes as UTF-8.
    """
    if not isinstance(relative, str) or not relative or "\\" in relative or "\x00" in relative:
        return None
    posix = PurePosixPath(relative)
    if posix.is_absolute() or ".." in posix.parts:
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        base = Path(root).resolve()
        candidate = base.joinpath(*posix.parts)
        if not candidate.resolve().is_relative_to(base):
            return None
        fd = os.open(candidate, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            chunks: list[bytes] = []
            remaining = CANDIDATE_SOURCE_MAX_BYTES + 1
            while remaining > 0:
                chunk = os.read(fd, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
        finally:
            os.close(fd)
        data = b"".join(chunks)
        if len(data) > CANDIDATE_SOURCE_MAX_BYTES:
            return None
        return data.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def sandbox_can_grant_semlock(
    backend: str, probe_backend: str, *, dev_shm_rule: bool = False
) -> bool:
    if backend == "landlock" and probe_backend == "posix_shm":
        return dev_shm_rule
    return True


@dataclass(frozen=True)
class SemlockPreflight:
    action: str
    evidence: str = ""
    primitive: str = SEMLOCK_PRIMITIVE
    backend: str = ""


def preflight_semlock_capability(
    commands: Iterable[str],
    *,
    backend: str,
    probe: Mapping[str, Any] | None = None,
    source_text: Callable[[str], str | None] | None = None,
    construct: Callable[[], str] | None = None,
    sandbox_measured: bool = False,
    dev_shm_rule: bool | None = None,
) -> SemlockPreflight:
    needed = any(
        command_needs_multiprocessing_semlock(command, source_text=source_text)
        for command in commands
        if isinstance(command, str)
    )
    if not needed:
        return SemlockPreflight("skip")
    measured = dict(probe) if probe is not None else probe_multiprocessing_semlock(
        construct=construct
    )
    primitive = str(measured.get("primitive") or SEMLOCK_PRIMITIVE)
    probe_backend = str(measured.get("backend") or "named_semaphore")
    if dev_shm_rule is None:
        # A SemLock-needing landlock validation gets the /dev/shm beneath-rule
        # exactly when this same root check passes (``run_validations``).
        dev_shm_rule = (
            backend == "landlock" and landlock_semlock_dev_shm_root() is not None
        )
    grantable = sandbox_can_grant_semlock(
        backend, probe_backend, dev_shm_rule=dev_shm_rule
    )
    # A landlock posix_shm grant is measured, never inferred: the probe runs
    # under the same /dev/shm-ruled validation ruleset, so only its measured
    # success grants and any denial measured with the rule still refuses.
    if measured.get("supported") is True and (sandbox_measured or grantable):
        return SemlockPreflight("grant", primitive=primitive, backend=probe_backend)
    return SemlockPreflight(
        "unsupported",
        f"{VALIDATION_UNSUPPORTED_IN_SANDBOX}:{primitive}:{probe_backend}",
        primitive,
        probe_backend,
    )


def _row_diagnostic(row: Mapping[str, Any]) -> str:
    return (
        str(row.get("stderr_tail") or "")
        + "\n"
        + str(row.get("stdout_tail") or "")
        + "\n"
        + str(row.get("stderr_head") or "")
        + "\n"
        + str(row.get("launch_error_message") or "")
    ).lower()


def _invoked_validator_modules(row: Mapping[str, Any]) -> set[str]:
    argv = row.get("executed_argv") or row.get("argv") or []
    if not isinstance(argv, (list, tuple)):
        argv = []
    joined = " ".join(str(token) for token in argv).lower()
    return {name for name in _KNOWN_VALIDATOR_MODULES if name in joined}


def _row_absent_validator_modules(row: Mapping[str, Any]) -> tuple[str, ...]:
    """Validator modules the RUNNER proved genuinely absent, from a structural
    field it authored -- never from the candidate's output text.

    ``run_validations`` writes ``absent_validator_modules`` only after importing
    each ``-m``-invoked validator module in the SAME interpreter it ran the
    command with (``worker_workspace._probe_absent_validator_modules``): a signal
    the candidate cannot forge, since it controls stdout/stderr/exit code but not
    the row's structural fields. Double-gated here on the invoked argv and the
    known-validator set so a candidate-owned or non-validator module can never
    reach ``missing_package`` even if the field were somehow populated.
    """
    raw = row.get("absent_validator_modules")
    if not isinstance(raw, (list, tuple, set)):
        return ()
    invoked = _invoked_validator_modules(row)
    return tuple(
        name
        for name in raw
        if isinstance(name, str)
        and name in _KNOWN_VALIDATOR_MODULES
        and name in invoked
    )


def row_restriction(row: Mapping[str, Any]) -> str | None:
    """Name the sandbox restriction a *failing* row reflects, else ``None``.

    ``None`` means "this is a genuine gate failure", which keeps
    ``validation_failed`` intact.  Never call this on a passing row.

    The determination keys on STRUCTURAL signals only -- never on text found in
    the candidate's own stdout/stderr. That text is candidate-controlled and a
    real gate failure can legitimately contain "not found" / "permission
    denied" (``assert 'x' not found in ...``, a ``KeyError``, a test asserting
    ``FileNotFoundError``). Deriving the terminal state from it would let a real
    failure downgrade itself to the recoverable environment-blocked state,
    weakening ``validation_failed`` -- the one thing this card forbids. The
    three structural signals, none of which the candidate can forge from test
    output:

    * ``launch_error`` -- the exception TYPE the runner captured while *starting*
      the command (``PermissionError`` / ``FileNotFoundError`` / any other
      ``OSError``). Recorded at spawn time, never parsed from output. This is the
      only spawn-time signal, and the only evidence that the command never
      reached its gate.
    * a known *validator* module the RUNNER proved genuinely absent by importing
      it in the same interpreter it invoked (``row["absent_validator_modules"]``,
      written by ``run_validations``' import probe). Absence is DECIDED by that
      probe, never by matching "No module named ..." in the candidate's output --
      a failing test whose captured text merely contains that phrase (an import
      test, a vendored fixture, a deliberately-raised error, a traceback in an
      assertion message) stays ``validation_failed``.

    A process *return code* is deliberately NOT a structural signal. Commands run
    shell-free (``run_validations`` spawns argv with ``shell=False``), so there is
    no shell/loader to emit the classic 126 / 127 "not executable" / "command not
    found" codes on the runner's behalf; a returncode of 126 or 127 here is simply
    the invoked process's own exit status, which the candidate controls -- a test
    body that calls ``os._exit(126)`` would otherwise forge an environment-blocked
    verdict for a real gate failure (the trust-boundary defect this keys around).
    A genuine spawn/exec failure never yields a returncode at all: it raises at
    spawn time and surfaces as ``launch_error`` above.

    The one text test below (the chmod-vs-spawn token scan) only ever REFINES an
    already-established structural signal (a ``PermissionError`` at spawn); it
    never establishes a restriction on its own.
    """

    # The validation launcher receives these records over a private inherited
    # pipe which is deliberately not inherited by the validator.  Require the
    # complete structural envelope; candidate-authored lookalikes in output or
    # arbitrary row fields have no authority.
    denials = row.get("metadata_broker_denials")
    if row.get("metadata_broker_denial_attributed") is True and isinstance(
        denials, (list, tuple)
    ) and denials and all(
        isinstance(item, Mapping)
        and item.get("schema") == "aiworkhub.metadata_broker_denial.v1"
        and item.get("authenticated") is True
        and item.get("terminal") is True
        and isinstance(item.get("reason"), str)
        and isinstance(item.get("syscall_nr"), int)
        for item in denials
    ):
        return RESTRICTION_METADATA_BROKER_DENIAL

    probe = row.get("capability_probe")
    if (
        row.get("capability_probe_attributed") is True
        and isinstance(probe, Mapping)
        and probe.get("schema") == SEMLOCK_PROBE_SCHEMA
        and probe.get("supported") is False
        and isinstance(probe.get("primitive"), str)
        and probe.get("primitive")
        and isinstance(probe.get("backend"), str)
        and probe.get("backend")
    ):
        return VALIDATION_UNSUPPORTED_IN_SANDBOX

    diagnostic = _row_diagnostic(row)
    launch_error = row.get("launch_error")

    # Structural: a real exception raised while *starting* the command.
    if launch_error == "PermissionError":
        # Distinguish a refused chmod (setuid/mode) from a forbidden spawn so
        # the recovered card names the exact restriction. The token scan only
        # refines an already-structural PermissionError.
        if any(token in diagnostic for token in _CHMOD_TOKENS):
            return RESTRICTION_REFUSED_CHMOD
        return RESTRICTION_FORBIDDEN_SPAWN
    if launch_error == "FileNotFoundError":
        return RESTRICTION_ABSENT_INTERPRETER
    if isinstance(launch_error, str) and launch_error:
        # Any other exception type captured at spawn time (a bare ``OSError``,
        # the old ``launch_failed`` case): the command never reached its gate.
        return RESTRICTION_FORBIDDEN_SPAWN

    # Structural: a missing *validator* package the runner proved genuinely
    # absent by importing it in the SAME interpreter it invoked. Decided from the
    # runner-authored ``absent_validator_modules`` field, NEVER from candidate
    # output text -- so "No module named 'pytest'" appearing in a failing test's
    # captured stdout cannot downgrade a real gate failure to the recoverable
    # state.
    if _row_absent_validator_modules(row):
        return RESTRICTION_MISSING_PACKAGE

    return None


# ---- exec-scratch provisioning restriction (NF-2026-00458) -----------------
# ``provision_validation_exec_scratch`` (worker_workspace.py) fails closed with
# one aggregate ``tried`` detail describing every candidate root's rejection
# reason. This is the single source of truth for reading that detail: when
# every candidate was rejected because the exact metadata syscalls git's own
# ``config.lock`` chmod/utime needs are themselves denied by the OUTER sandbox
# hosting the worker process -- ``no_metadata`` from
# ``_probe_metadata_capable_dir``, or an EPERM/"Permission denied" ``OSError``
# on the candidate directory's own ``mkdir`` -- this is infrastructure
# evidence, never a candidate gate failure. worker_workspace delegates to this
# function instead of re-deriving the same token list, so the two modules
# cannot drift on what counts as a refused chmod.
def exec_scratch_denied_restriction(detail: str) -> str | None:
    """Classify a scratch-provisioning rejection ``detail``, else ``None``.

    Returns ``None`` for any other rejection reason (a genuinely noexec-only
    root, a missing directory, ...) so the caller re-raises its original error
    unchanged rather than mis-classifying an unrelated provisioning failure.
    """
    prefix = "validation_exec_scratch_unavailable:"
    lowered = detail.strip().lower()
    if not lowered.startswith(prefix):
        return None
    candidates = [row.strip() for row in lowered[len(prefix) :].split(";") if row.strip()]
    if not candidates:
        return None

    def _metadata_denied(row: str) -> bool:
        if row.endswith(":no_metadata"):
            return True
        return ":mkdir_failed:" in row and (
            "eperm" in row or "permission denied" in row
        )

    denied = all(_metadata_denied(row) for row in candidates)
    return RESTRICTION_REFUSED_CHMOD if denied else None


def _is_failing_row(row: Mapping[str, Any]) -> bool:
    # Mirror ``run_validations``: a row failed if it timed out, exited nonzero
    # (launch/timeout rows carry returncode ``None``), or is a ctest row whose
    # own output reports "No tests were found" (NF-2026-01338: ctest exits 0
    # on an empty test set unless the preset sets noTestsAction=error).
    return (
        bool(row.get("timed_out"))
        or row.get("returncode") != 0
        or ctest_no_tests_found(row)
    )


def classify_validation_results(results: Iterable[Mapping[str, Any]]) -> TerminalState:
    """Map a validation batch to its terminal disposition.

    Environment-blocked is claimed ONLY when *every* failing row is an
    environment restriction. If any failing row is a genuine gate failure the
    batch is ``validation_failed`` -- a candidate that truly failed its gate is
    never let through as "merely blocked", so ``validation_failed`` keeps its
    exact meaning (NF forbidden: do not make it weaker).
    """

    rows = list(results)
    failing = [row for row in rows if _is_failing_row(row)]
    if not failing:
        return TerminalState(
            state=VALIDATION_PASSED,
            recoverable=True,
            requires_supersede=False,
            blocks_acceptance=False,
        )

    restrictions: list[str] = []
    all_environment = True
    for row in failing:
        restriction = row_restriction(row)
        if restriction is None:
            all_environment = False
        else:
            restrictions.append(restriction)

    first = failing[0]
    command = None
    raw_command = first.get("command")
    if isinstance(raw_command, str):
        command = raw_command

    if all_environment and restrictions:
        ordered_unique = tuple(dict.fromkeys(restrictions))
        primary = row_restriction(first) or ordered_unique[0]
        return TerminalState(
            state=VALIDATION_ENVIRONMENT_BLOCKED,
            recoverable=True,
            requires_supersede=False,
            blocks_acceptance=True,
            restriction=primary,
            restrictions=ordered_unique,
            command=command,
            detail=(
                "validation could not run in this sandbox: "
                + ", ".join(ordered_unique)
            ),
        )

    return TerminalState(
        state=VALIDATION_FAILED,
        recoverable=False,
        requires_supersede=True,
        blocks_acceptance=True,
        restriction=None,
        restrictions=(),
        command=command,
        detail="candidate failed its validation gate",
    )


# ---- one pytest argument model (NF-2026-00267 + rework) ---------------------
# ONE place decides what pytest's command line means, shared by the create-time
# preflight (``sandbox_unrunnable_reason``) AND the worker's ``-m`` validator-
# import probe (``worker_workspace._probe_absent_validator_modules``, via
# ``dash_m_validator_modules`` below). The two once disagreed about what ``-m``
# means (python's module selector vs pytest's marker flag) and about how short
# options attach their values (``-kfoo``, ``-mslow``, ``-n4``); both are now
# resolved here, once, so a full-suite run cannot escape and a bounded run
# cannot be misread as full-suite.

# python interpreter basenames: python / python3 / python3.11 / python.exe / ...
# NF-2026-00013: a Windows interpreter is ``python.exe``. Without the suffix this
# matched nothing there, so ``python -m <validator>`` was not recognised as a
# validator invocation at all -- not by capability preflight, not by execution
# classification. Anchored and case-insensitive, because Windows filenames are.
_PYTHON_INTERPRETER_RE = re.compile(r"python[0-9.]*(?:\.exe)?$", re.IGNORECASE)
# python interpreter options that consume the following token as their value, so
# a later ``-m`` is not mistaken for one hidden behind them.
_PYTHON_INTERP_VALUE_FLAGS = frozenset({"-W", "-X", "--check-hash-based-pycs"})

# pytest SHORT options that consume a value, spelled ``-k EXPR`` or attached
# ``-kEXPR``. ``-n`` is xdist's process count.
_PYTEST_SHORT_VALUE_OPTIONS = frozenset(
    {"-k", "-m", "-p", "-o", "-c", "-W", "-r", "-n"}
)
# pytest LONG options that consume the following token as a value (``--opt val``;
# the ``--opt=val`` form carries its own value). Kept deliberately broad: a value
# option NOT modelled here makes its value look like a positional test target,
# which lets a full-suite run escape the preflight -- the false-negative this set
# closes (an unknown-to-the-old-parser value option was exactly finding ONE).
_PYTEST_LONG_VALUE_OPTIONS = frozenset(
    {
        "--deselect",
        "--ignore",
        "--ignore-glob",
        "--rootdir",
        "--confcutdir",
        "--basetemp",
        "--maxfail",
        "--numprocesses",
        "--durations",
        "--durations-min",
        "--junitxml",
        "--junit-xml",
        "--junit-prefix",
        "--result-log",
        "--override-ini",
        "--assert",
        "--tb",
        "--capture",
        "--import-mode",
        "--color",
        "--code-highlight",
        "--log-level",
        "--log-file",
        "--log-file-level",
        "--log-cli-level",
        "--log-format",
        "--log-date-format",
        "--pdbcls",
        "--dist",
        "--tx",
        "--max-worker-restart",
    }
)
# Selection flags that BOUND the set of tests pytest runs, so a command carrying
# one is a bounded selection -- never the full repository suite -- even with no
# positional path. ``-k``/``-m``/``--deselect`` take a value; ``--lf``/``--ff``
# (and their long forms) take none. ``-m`` here is pytest's marker flag; python's
# ``-m pytest`` is peeled off by ``_pytest_args`` first, so the two never collide.
_PYTEST_SELECTION_SHORT = frozenset({"-k", "-m"})
_PYTEST_SELECTION_LONG = frozenset(
    {"--deselect", "--lf", "--last-failed", "--ff", "--failed-first"}
)
# pytest options that spawn worker subprocesses the sandbox forbids.
_PYTEST_SPAWN_FLAGS = frozenset({"--forked", "--boxed"})
_PYTEST_XDIST_SHORT = "-n"
_PYTEST_XDIST_LONG = frozenset({"--numprocesses"})


def _iter_pytest_args(args):
    """Yield ``(kind, name, value)`` for each of pytest's own args, resolving
    value consumption exactly ONCE so the selection check and the positional
    check can never disagree about what is an option value and what is a test
    target. ``kind`` is ``"option"`` or ``"positional"``; ``name`` is the
    canonical option (``-k``, ``--deselect``) or the positional token; ``value``
    is the consumed value when one applies.
    """

    index = 0
    total = len(args)
    while index < total:
        token = args[index]
        if token.startswith("--"):
            name, sep, attached = token.partition("=")
            if sep:
                yield ("option", name, attached)
                index += 1
            elif name in _PYTEST_LONG_VALUE_OPTIONS and index + 1 < total:
                yield ("option", name, args[index + 1])
                index += 2
            else:
                yield ("option", name, None)
                index += 1
        elif token.startswith("-") and token != "-":
            short = token[:2]
            if short in _PYTEST_SHORT_VALUE_OPTIONS:
                if len(token) > 2:  # attached: -kEXPR / -mslow / -n4
                    yield ("option", short, token[2:])
                    index += 1
                elif index + 1 < total:  # spaced: -k EXPR
                    yield ("option", short, args[index + 1])
                    index += 2
                else:
                    yield ("option", short, None)
                    index += 1
            else:  # value-less short flag, possibly bundled (-xvs)
                yield ("option", token, None)
                index += 1
        else:
            yield ("positional", token, None)
            index += 1


def _program_basename(token: str) -> str:
    """The program name from a path recorded on EITHER platform.

    NF-2026-00013: splitting only on ``/`` left a Windows interpreter path
    (``D:\\repo\\.venv\\Scripts\\python.exe``) whole, so ``_PYTHON_INTERPRETER_RE``
    never matched it and ``python -m <validator>`` silently stopped being a
    validator invocation there -- for launch-time capability preflight and for
    execution classification alike. A backslash is a path separator in this
    vocabulary on every host, because the path may have been resolved on Windows
    and written into a card that another host later reads.
    """

    return token.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]


def _module_basename(module: str) -> str:
    return _program_basename(module).split(".")[0]


def _python_module_selection(tokens: list[str]) -> tuple[str | None, list[str]]:
    """If ``tokens`` invoke a python interpreter's ``-m <module>`` selector,
    return ``(module, args-after-the-module)``; otherwise ``(None, [])``.

    ``-m`` is python's module selector ONLY as an argument to the interpreter --
    before the selected module begins running. Once the module runs, its own
    ``-m`` (pytest's marker flag) is NOT a python module. Discriminated by
    position: the first ``-m`` seen while still parsing the interpreter's own
    options. A command whose program is not a python interpreter (a bare
    ``pytest`` console script, ``ruff``, ``git``) has no python ``-m`` at all.
    """

    if not tokens:
        return None, []
    head = _program_basename(tokens[0])
    if not _PYTHON_INTERPRETER_RE.match(head):
        return None, []
    index = 1
    total = len(tokens)
    while index < total:
        token = tokens[index]
        if token == "-m" and index + 1 < total:
            return tokens[index + 1], tokens[index + 2 :]
        if token.startswith("-m") and not token.startswith("--") and len(token) > 2:
            return token[2:], tokens[index + 1 :]
        if token == "-c":
            return None, []  # runs a command string, never a module
        if token in _PYTHON_INTERP_VALUE_FLAGS and index + 1 < total:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return None, []  # a script path ends the interpreter-option phase
    return None, []


def dash_m_validator_modules(tokens: list[str]) -> tuple[str, ...]:
    """Known validator modules invoked via a python interpreter's ``-m <module>``.

    This is the single recognition authority shared by execution classification
    and launch-time capability preflight. pytest's own ``-m <marker>`` (including
    ``pytest -m coverage``) is not python's module selector and is therefore never
    probed as an importable validator module.
    """

    module, _ = _python_module_selection(list(tokens))
    if module is None:
        return ()
    top = _module_basename(module)
    return (top,) if top in _KNOWN_VALIDATOR_MODULES else ()


def _command_segments(command: str) -> list[list[str]]:
    """Lex ``command`` into shell-chain argv segments without executing it.

    ``punctuation_chars`` makes adjacent operators such as ``pytest;echo`` and
    ``cd x||pytest`` visible as standalone tokens. Quoted operator-like values
    remain ordinary arguments, so ``pytest -k 'a || b' tests/x.py`` is not
    split. Every operator run is only a boundary; this parser never invokes a
    shell or interprets the command.
    """

    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.commenters = ""
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return []
    segments: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token and set(token) <= {";", "&", "|"}:
            segments.append(current)
            current = []
            continue
        current.append(token)
    segments.append(current)
    # NF-2026-01108: the one shared assignment grammar (``NAME=``/``PATH+=``),
    # so a row-env prefix is never classified as the segment's program.
    from .validation_row_env import strip_leading_assignments

    return [strip_leading_assignments(segment) for segment in segments]


def _pytest_args(tokens: list[str]) -> list[str] | None:
    """Return the arguments passed to pytest, or ``None`` when ``tokens`` is not
    a pytest invocation.

    Two spellings: ``python -m pytest <args>`` (python's ``-m`` selects the
    pytest module -- see ``_python_module_selection``) and a direct
    ``pytest`` / ``.../pytest`` console script. Any other ``python -m <module>``
    is not pytest. Returning the args -- not just a bool -- lets the caller
    reason about pytest's own ``-m`` (marker) without confusing it with python's
    ``-m`` (module), because that split happened here.
    """

    module, rest = _python_module_selection(tokens)
    if module is not None:
        return rest if _module_basename(module) == "pytest" else None
    if tokens and _program_basename(tokens[0]) == "pytest":
        return list(tokens[1:])
    return None


def _pytest_has_selection(args: list[str]) -> bool:
    """True when pytest's own args carry a selection flag that bounds the run."""

    return any(
        kind == "option"
        and (name in _PYTEST_SELECTION_SHORT or name in _PYTEST_SELECTION_LONG)
        for kind, name, _value in _iter_pytest_args(args)
    )


def _pytest_has_test_target(args: list[str]) -> bool:
    """True when pytest's own args carry a positional test target.

    A pytest positional is a ``file_or_dir`` by definition, so *any* positional
    -- a nodeid, a ``.py`` file, or a bare directory such as ``tests`` -- bounds
    the run to that path. ``_iter_pytest_args`` already peeled off every option's
    value, so a value that merely LOOKS like a path (``--junitxml report.xml``,
    ``--durations 3``) is never mistaken for a target. Recognising this lexically
    keeps it filesystem-free: no probe of the repository is needed (and none is
    wanted -- probing would reintroduce the environment coupling this module
    exists to remove, and would be wrong at card-creation time when the tree may
    not be checked out yet).
    """

    return any(kind == "positional" for kind, _name, _value in _iter_pytest_args(args))


def _pytest_spawns_subprocess(args: list[str]) -> bool:
    for kind, name, value in _iter_pytest_args(args):
        if kind != "option":
            continue
        if name in _PYTEST_SPAWN_FLAGS:
            return True
        if name == _PYTEST_XDIST_SHORT or name in _PYTEST_XDIST_LONG:
            # ``-n``/``--numprocesses`` process count, in any spelling
            # (``-n 4``, ``-n4``, ``-nauto``, ``--numprocesses=4``). ``-n 0``
            # disables distribution, so it is not a spawn.
            if (value or "").strip() not in ("", "0"):
                return True
    return False


# NF-2026-02369: field 0.13.9 GeoAI Linux -- ``pytest -n 12`` through
# worker_validation_run spawned 14 xdist processes at ~1 GB RSS each and drove
# the host into swap (370 MB free at 04:25 UTC). NF-2026-02434: a 0.13.14 Linux
# host measured ~1.4 GB per worker (12 x 1.4 GB = 17 GB), so one xdist worker is
# budgeted at 1.5 GiB and a reserve of the available memory is never handed out.
XDIST_WORKER_MEMORY_BUDGET_BYTES = 3 << 29
# Overrides the per-worker budget; a positive integer, anything else is ignored.
XDIST_WORKER_MEMORY_ENV = "AIWORKHUB_XDIST_WORKER_MEMORY_BYTES"
# Fraction of the available memory kept out of the worker budget.
XDIST_MEMORY_RESERVE_FRACTION = 0.25
# Same value and semantics as ``host_validation_stage.HEADROOM_FRACTION`` (that
# module cannot be imported here or from worker_workspace without a cycle);
# ``tests/test_validation_xdist_cap_nf02369.py`` asserts the two stay equal.
XDIST_HEADROOM_FRACTION = 0.25
_XDIST_AUTO_VALUES = frozenset({"auto", "logical"})


def xdist_worker_memory_budget_bytes() -> int:
    """Per-worker memory budget: the env override when a positive int, else the default."""

    raw = os.environ.get(XDIST_WORKER_MEMORY_ENV)
    if raw is not None:
        try:
            value = int(raw.strip())
        except ValueError:
            return XDIST_WORKER_MEMORY_BUDGET_BYTES
        if value > 0:
            return value
    return XDIST_WORKER_MEMORY_BUDGET_BYTES


def bounded_xdist_workers(requested: int | None = None) -> int:
    """Return the xdist worker ceiling for this host, sampled at call time.

    ``bound = max(1, min(cores - headroom, usable_memory // budget))`` where
    cores come from ``parallelism.get_cpu_capacity()``, headroom is
    ``ceil(cores * XDIST_HEADROOM_FRACTION)``, ``usable_memory`` is
    ``platform_io.available_memory_bytes()`` minus an
    ``XDIST_MEMORY_RESERVE_FRACTION`` reserve and ``budget`` is
    ``xdist_worker_memory_budget_bytes()``. Unmeasured memory (``None``) falls
    back to the core bound alone. A positive ``requested`` is never raised.
    """

    import math

    from . import parallelism, platform_io

    cores = max(1, int(parallelism.get_cpu_capacity()))
    bound = cores - math.ceil(cores * XDIST_HEADROOM_FRACTION)
    available = platform_io.available_memory_bytes()
    if available is not None:
        usable = int(int(available) * (1.0 - XDIST_MEMORY_RESERVE_FRACTION))
        bound = min(bound, usable // xdist_worker_memory_budget_bytes())
    bound = max(1, bound)
    if requested is not None and requested > 0:
        return min(requested, bound)
    return bound


def _xdist_count(text: str) -> int | None:
    """Bounded worker count one ``-n`` value runs today; ``0`` disables, ``None`` is malformed."""

    if text.lower() in _XDIST_AUTO_VALUES:
        return bounded_xdist_workers()
    try:
        requested = int(text)
    except ValueError:
        return None  # pytest-xdist itself rejects a malformed count
    if requested <= 0:
        return 0
    return bounded_xdist_workers(requested)


def _file_capped_count(count: int, file_cap: int) -> int:
    """NF-2026-02466: ``min(count, file_cap)`` workers; one file runs ``-n 0``."""

    return 0 if file_cap == 1 else min(count, file_cap)


def _capped_xdist_value(value: str, file_cap: int | None = None) -> str | None:
    """Replacement text for one ``-n`` value, or ``None`` to keep it as-is."""

    text = value.strip()
    count = _xdist_count(text)
    if not count:
        return None  # malformed, or ``-n 0`` disables distribution: byte-identical
    if file_cap is not None:
        count = _file_capped_count(count, file_cap)
    if text.lower() not in _XDIST_AUTO_VALUES and count == int(text):
        return None
    return str(count)


XDIST_AUTO_NUM_WORKERS_ENV = "PYTEST_XDIST_AUTO_NUM_WORKERS"
# A short-option cluster of pytest's value-less flags ending in xdist ``n``
# (``-qn20``, ``-xn 20``, ``-vsn32``); group 1 is the attached value, if any.
_XDIST_BUNDLED_SHORT = re.compile(r"-[qvxsl]+n(.*)", re.DOTALL)


def xdist_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """``PYTEST_XDIST_AUTO_NUM_WORKERS`` bounded by ``bounded_xdist_workers()``.

    pytest-xdist resolves ``-n auto``/``logical`` (including one injected by
    ``addopts``, which no argv rewrite sees) through this variable first. The
    bound is sampled at call time; a value already present in ``base`` is never
    overridden, so the result is then empty.
    """

    if base is not None and XDIST_AUTO_NUM_WORKERS_ENV in base:
        return {}
    return {XDIST_AUTO_NUM_WORKERS_ENV: str(bounded_xdist_workers())}


def _cap_attached_xdist(head: str, raw: str, file_cap: int | None = None) -> str | None:
    """Capped ``head + value`` for an attached ``-n`` value, else ``None``."""

    if raw.startswith("="):
        head, raw = head + "=", raw[1:]
    replacement = _capped_xdist_value(raw, file_cap)
    return None if replacement is None else head + replacement


# ---- NF-2026-02466: cap xdist at the explicit test-file count under loadfile --
# Under ``--dist loadfile`` a worker beyond the number of test files never
# receives work, so a row naming F files gets ``min(bound, F)`` workers and one
# file runs ``-n 0``. Every input this cannot model is unknown, and unknown keeps
# today's argv byte-for-byte.
# Options whose presence makes the effective config or targets unmodelled.
_XDIST_FILE_CAP_UNKNOWN_OPTIONS = frozenset(
    {
        "--pyargs", "-c", "--config-file", "--inifile", "--rootdir",
        "-o", "--override-ini", "--tx", "-d",
    }
)
# pytest's rootdir config candidates per directory, in its lookup order. The
# ``.toml`` pair is pytest 9's native format, which is not modelled (unknown).
_PYTEST_CONFIG_FILE_NAMES = (
    "pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini",
    "pyproject.toml", "tox.ini", "setup.cfg",
)
_PYTEST_INI_SECTIONS = {
    "pytest.ini": "pytest", ".pytest.ini": "pytest",
    "tox.ini": "pytest", "setup.cfg": "tool:pytest",
}
# A config file larger than this is not read; the row is unknown instead.
PYTEST_CONFIG_MAX_BYTES = 1 << 20
_GLOB_CHARS = frozenset("*?[")


def _explicit_test_files(args: list[str]) -> frozenset[str] | None:
    """Deduplicated ``path.py`` targets, or ``None`` when any target is not one."""

    files: set[str] = set()
    for kind, token, _value in _iter_pytest_args(args):
        if kind != "positional":
            continue
        path = token.split("::", 1)[0].replace("\\", "/")
        if not path.endswith(".py") or _GLOB_CHARS & set(path):
            return None
        files.add(PurePosixPath(path).as_posix())
    return frozenset(files) or None


def _addopts_tokens(value: object) -> list[str] | None:
    """``addopts`` as argv tokens (string or list form), ``None`` when unreadable."""

    if value is None:
        return []
    if isinstance(value, str):
        try:
            return shlex.split(value)
        except ValueError:
            return None
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    return None


def _parse_pytest_config(name: str, text: str) -> tuple[bool, list[str] | None]:
    """``(selected, addopts)`` for one config candidate; addopts ``None`` = unknown."""

    if name.endswith(".toml"):
        if name != "pyproject.toml":
            return True, None
        try:
            import tomllib

            data = tomllib.loads(text)
        except (ImportError, ValueError):
            return True, None
        tool = data.get("tool")
        table = tool.get("pytest") if isinstance(tool, dict) else None
        if table is None:
            return False, []
        ini = table.get("ini_options") if isinstance(table, dict) else None
        if not isinstance(ini, dict) or set(table) != {"ini_options"}:
            return True, None
        return True, _addopts_tokens(ini.get("addopts"))
    import configparser

    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except configparser.Error:
        return True, None
    section = _PYTEST_INI_SECTIONS[name]
    if not parser.has_section(section):
        return name == "pytest.ini", []  # only pytest.ini is selected without a section
    return True, _addopts_tokens(parser.get(section, "addopts", fallback=None))


def pytest_config_addopts(
    cwd: str | os.PathLike[str], files: Iterable[str], root: str | os.PathLike[str] | None = None
) -> list[str] | None:
    """The rootdir config ``addopts`` pytest would read for ``files`` run in ``cwd``.

    Walks up from the targets' common ancestor (pytest's own start point) to
    ``root`` inclusive, else to the filesystem root. ``[]`` when no config
    exists and no ``root`` bounds the walk; ``None`` (unknown) for an unreadable,
    oversized or unparseable config, an unmodelled format, a target outside
    ``root``, or no config found beneath ``root``.
    """

    base = os.path.abspath(os.fspath(cwd))
    try:
        ancestor = os.path.commonpath(
            [os.path.dirname(os.path.normpath(os.path.join(base, f))) for f in files]
        )
        stop = None if root is None else os.path.normcase(os.path.abspath(os.fspath(root)))
        if stop is not None and os.path.commonpath([os.path.normcase(ancestor), stop]) != stop:
            return None
    except ValueError:
        return None
    directory = Path(ancestor)
    for _ in range(len(directory.parts) + 1):
        for name in _PYTEST_CONFIG_FILE_NAMES:
            candidate = directory / name
            try:
                if not candidate.is_file():
                    continue
                if candidate.stat().st_size > PYTEST_CONFIG_MAX_BYTES:
                    return None
                text = candidate.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                return None
            selected, addopts = _parse_pytest_config(name, text)
            if selected:
                return addopts
        if stop is not None and os.path.normcase(str(directory)) == stop:
            return None
        if directory.parent == directory:
            break
        directory = directory.parent
    return None if stop is not None else []


def _xdist_layer_settings(
    tokens: list[str], *, targets_allowed: bool
) -> tuple[str | None, str | None] | None:
    """Last ``(-n value, --dist value)`` one layer sets, or ``None`` when unmodelled."""

    numprocesses: str | None = None
    dist: str | None = None
    for kind, name, value in _iter_pytest_args(tokens):
        if kind != "option":
            if not targets_allowed:
                return None  # an addopts positional adds a target
            continue
        if name in _XDIST_FILE_CAP_UNKNOWN_OPTIONS:
            return None
        if name == "-p" and (value or "").strip() == "no:xdist":
            return None
        bundle = _XDIST_BUNDLED_SHORT.fullmatch(name) if value is None else None
        if name == _PYTEST_XDIST_SHORT or name in _PYTEST_XDIST_LONG or bundle is not None:
            raw = bundle.group(1) if bundle is not None else value
            if not raw:
                return None
            numprocesses = raw[1:] if raw.startswith("=") else raw
        elif name == "--dist":
            if value is None:
                return None
            dist = value.strip()
        elif value is None and not name.startswith("--") and "d" in name[1:]:
            return None  # bundled ``-d`` (``--dist=load``)
    return numprocesses, dist


def _xdist_file_cap_plan(
    args: list[str],
    *,
    cwd: str | os.PathLike[str] | None,
    root: str | os.PathLike[str] | None,
    env: Mapping[str, str] | None,
) -> tuple[int, str | None] | None:
    """``(file_count, inherited -n value)`` when the cap applies, else ``None``.

    The inherited value is set when the effective ``-n`` comes from
    ``PYTEST_ADDOPTS`` or config addopts (to append), ``None`` when argv itself
    carries it (to rewrite in place). Layers compose as pytest splices them:
    config addopts, then ``PYTEST_ADDOPTS``, then argv; the last value wins.
    """

    if cwd is None:
        return None
    files = _explicit_test_files(args)
    if files is None:
        return None
    config = pytest_config_addopts(cwd, files, root)
    if config is None:
        return None
    try:
        env_opts = shlex.split((env or {}).get("PYTEST_ADDOPTS", ""))
    except ValueError:
        return None
    numprocesses: str | None = None
    dist: str | None = None
    from_argv = False
    for tokens, is_argv in ((config, False), (env_opts, False), (args, True)):
        settings = _xdist_layer_settings(tokens, targets_allowed=is_argv)
        if settings is None:
            return None
        if settings[0] is not None:
            numprocesses, from_argv = settings[0], is_argv
        if settings[1] is not None:
            dist = settings[1]
    if dist != "loadfile" or numprocesses is None or not _xdist_count(numprocesses.strip()):
        return None
    return len(files), (None if from_argv else numprocesses.strip())


def cap_pytest_xdist_argv(
    argv: list[str],
    *,
    cwd: str | os.PathLike[str] | None = None,
    root: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Rewrite every xdist ``-n`` spelling in a pytest argv to the host bound.

    Handles ``-n N``, ``-nN``, ``-n=N``, ``--numprocesses N`` and
    ``--numprocesses=N`` including ``auto``/``logical``, and a bundled short
    cluster (``-qn20``, ``-xn 20``, ``-vsn32``). Non-pytest argv, an argv
    without ``-n``, ``-n 0`` and a count already within the bound are returned
    unchanged (as a new list); every other token stays byte-identical.

    NF-2026-02466: given the row's ``cwd`` (and the tree ``root`` bounding the
    config walk, and the row ``env`` whose ``PYTEST_ADDOPTS`` it runs with),
    a row whose targets are all explicit test files under an effective
    ``--dist loadfile`` with a nonzero ``-n`` runs ``min(count, F)`` workers,
    one file ``-n 0``: argv's own ``-n`` is rewritten in place, else ``-n K``
    is appended (the command line overrides addopts). Without ``cwd`` or for
    anything unmodelled the behaviour above is unchanged.
    """

    result = list(argv)
    args = _pytest_args(result)
    if not args:
        return result
    offset = len(result) - len(args)
    if offset < 0 or result[offset:] != args:
        return result
    plan = _xdist_file_cap_plan(args, cwd=cwd, root=root, env=env)
    file_cap = None if plan is None else plan[0]
    index = offset
    for kind, name, value in _iter_pytest_args(args):
        token = result[index]
        if kind != "option" or value is None:
            bundle = _XDIST_BUNDLED_SHORT.fullmatch(token) if kind == "option" else None
            if bundle is not None and bundle.group(1):
                capped = _cap_attached_xdist(
                    token[: bundle.start(1)], bundle.group(1), file_cap
                )
                if capped is not None:
                    result[index] = capped
            elif bundle is not None and index + 1 < len(result):
                # ``-xn 20``: the parser yields ``20`` next as a positional.
                replacement = _capped_xdist_value(result[index + 1])
                if replacement is not None:
                    result[index + 1] = replacement
            index += 1
            continue
        attached = token != name  # ``-n4`` / ``-n=4`` / ``--numprocesses=4``
        is_xdist = name == _PYTEST_XDIST_SHORT or name in _PYTEST_XDIST_LONG
        if is_xdist:
            if attached:
                capped = _cap_attached_xdist(
                    token[: len(token) - len(value)], value, file_cap
                )
                if capped is not None:
                    result[index] = capped
            else:
                replacement = _capped_xdist_value(value, file_cap)
                if replacement is not None:
                    result[index + 1] = replacement
        index += 1 if attached else 2
    if plan is not None and plan[1] is not None:
        count = _file_capped_count(_xdist_count(plan[1]) or 0, plan[0])
        result.extend([_PYTEST_XDIST_SHORT, str(count)])
    return result


def pytest_xdist_row_context(
    root: str | os.PathLike[str], cd_relative: str | None, pytest_addopts: str
) -> dict[str, Any]:
    """NF-2026-02466: the row cwd, config-walk root and ``PYTEST_ADDOPTS`` it runs with.

    Lexical only: the caller's own cwd resolution still decides (and refuses)
    the real cwd later, so its error order is unchanged.
    """

    base = Path(root)
    cwd = base.joinpath(*PurePosixPath(cd_relative).parts) if cd_relative else base
    return {"cwd": cwd, "root": base, "env": {"PYTEST_ADDOPTS": pytest_addopts}}


def cap_pytest_xdist_row_argv(
    argv: list[str],
    root: str | os.PathLike[str] | None = None,
    cd_relative: str | None = None,
    pytest_addopts: str = "",
) -> list[str]:
    """``cap_pytest_xdist_argv`` for one validation row (NF-2026-02369/02466).

    ``root`` is the tree the row runs in, ``cd_relative`` its declared ``cd``
    and ``pytest_addopts`` the ``PYTEST_ADDOPTS`` it runs with. Without a
    ``root`` only the host-bound cap applies (no file-count cap).
    """

    if root is None:
        return cap_pytest_xdist_argv(argv)
    context = pytest_xdist_row_context(root, cd_relative, pytest_addopts)
    return cap_pytest_xdist_argv(argv, **context)


def _segment_unrunnable_reason(args: list[str]) -> str | None:
    """Named reason one chained segment cannot run in the sandbox, else ``None``."""

    pytest_args = _pytest_args(args)
    if pytest_args is None:
        return None
    if _pytest_spawns_subprocess(pytest_args):
        return RESTRICTION_SUBPROCESS_PYTEST
    if _pytest_has_selection(pytest_args) or _pytest_has_test_target(pytest_args):
        return None
    return RESTRICTION_FULL_REPOSITORY_SUITE


def sandbox_unrunnable_reason(command: str) -> str | None:
    """Return a named reason a declared command can never run in a worker
    sandbox, or ``None`` when it can.

    Two provable cases, both about pytest because that is what cards declare:

    * ``full_repository_suite`` -- a pytest invocation with NO positional test
      target AND no bounding selection flag runs the entire repository, which
      the manager runs OUTSIDE the sandbox on purpose.
    * ``subprocess_pytest`` -- ``--forked`` / ``--boxed`` / xdist ``-n`` spawn
      pytest worker subprocesses the sandbox forbids.

    Every shell-chain segment is inspected, so a full-suite pytest call cannot
    hide beside ``&&``, ``||``, ``;``, or an adjacent operator spelling.
    Conservative by design: a command that bounds its run -- a concrete path, a
    bare directory, or a ``-k``/``-m``/``--deselect``/``--lf``/``--ff``
    selection -- is never flagged, so genuinely runnable cards are never
    rejected.
    """

    for segment in _command_segments(str(command)):
        restriction = _segment_unrunnable_reason(segment)
        if restriction is not None:
            return f"{restriction}:{str(command).strip()[:200]}"
    return None


def assert_card_validation_sandbox_runnable(
    card: Mapping[str, Any], *, error_type: type[Exception] = ValueError
) -> None:
    """Reject a card whose declared validation cannot run in a worker sandbox.

    Intended to be called at card *creation* (the earliest point), so the
    contract is explicit up front instead of surfacing as a terminal failure
    twenty minutes into a worker run. ``error_type`` lets the caller raise its
    own domain exception (core.py raises its card-validation error).
    """

    commands = card.get("validation") or []
    if not isinstance(commands, (list, tuple)):
        raise error_type("validation_declaration_invalid")
    for command in commands:
        reason = sandbox_unrunnable_reason(str(command))
        if reason is not None:
            raise error_type(f"validation_command_unrunnable_in_sandbox:{reason}")

# NF-2026-00980: CreateProcessW's lpCurrentDirectory limit, measured on this
# host (Windows 11, CPython 3.12). An existing directory of 258 characters is
# a valid subprocess cwd. 259 and above raise NotADirectoryError errno 20
# WinError 267 ("The directory name is invalid") even though the directory
# exists. The \\?\ prefix does not lift the limit. The same existing
# 299-character directory failed inside a live AppContainer with that exact
# WinError, while a 49-character cwd in that same container spawned. WinError
# 5 (access denied) was not observed: the container could stat the long
# directory. Nested Source Graph LSP helper cwd is
# <repo>/.aiworkhub/source_graph/lsp/<16 hex> under pytest's tmp_path.
CREATEPROCESS_CWD_MAX_CHARS = 258
LSP_PRIVATE_CWD_SUFFIX = "/.aiworkhub/source_graph/lsp/" + ("0" * 16)


def nested_lsp_helper_cwd_overhead(username: str) -> int:
    """Characters pytest and the private LSP workspace add under a temp root.

    pytest 9 places tmp_path at
    ``{temp}/pytest-of-{user}/pytest-{n}/{name[:30]}{n}/``. The transport
    then adds ``<fixture>/.aiworkhub/source_graph/lsp/<16 hex>``. Reserves
    cover a five-digit session number, the 30-character pytest node cap, and a
    48-character fixture leaf (the integration suite's longest is 35).
    """

    user = username or "unknown"
    session = "pytest-99999"
    test_dir = "n" * 30 + "9999"
    fixture = "f" * 48
    relative = (
        f"pytest-of-{user}/{session}/{test_dir}/{fixture}{LSP_PRIVATE_CWD_SUFFIX}"
    )
    return len(relative)


def projected_nested_lsp_cwd_length(temp_root: str, username: str) -> int:
    """Length of the nested LSP helper cwd if pytest uses ``temp_root``."""

    return len(temp_root.rstrip("\\/")) + 1 + nested_lsp_helper_cwd_overhead(username)


def temp_root_blocks_nested_lsp_helper(temp_root: str, username: str) -> bool:
    """True when a helper Popen cwd under ``temp_root`` would hit WinError 267."""

    return (
        projected_nested_lsp_cwd_length(temp_root, username)
        > CREATEPROCESS_CWD_MAX_CHARS
    )


# ---- pytest outcome surfacing (NF-2026-01155) --------------------------------
# Worker validation records only a returncode and a 4096-char head/tail per
# command, so a pytest run that skips most of its tests can read as a clean
# pass and a failing run can lose its traceback to the tail cut. This section
# is SURFACE ONLY: it never feeds ``classify_validation_results`` or
# ``row_restriction`` and never changes a verdict -- it only extracts counts
# and the first failure's text so a human reading the evidence can see them.
_PYTEST_SUMMARY_DURATION_RE = re.compile(r"^[\d.]+s(?: \(\d+:\d{2}:\d{2}\))?$")
_PYTEST_SUMMARY_COUNT_RE = re.compile(r"^(\d{1,9})\s+([A-Za-z]+)$")
_PYTEST_SUMMARY_KEY_ALIASES = {
    "passed": "passed",
    "failed": "failed",
    "skipped": "skipped",
    "error": "errors",
    "errors": "errors",
    "xfailed": "xfailed",
    "xpassed": "xpassed",
    "deselected": "deselected",
    "warning": "warnings",
    "warnings": "warnings",
}
_PYTEST_SECTION_HEADER_RE = re.compile(r"^=+\s*(?:FAILURES|ERRORS)\s*=+$")
_PYTEST_ANY_SECTION_LINE_RE = re.compile(r"^=+.*=+$")
_PYTEST_TEST_HEADER_RE = re.compile(r"^_{3,}.+_{3,}$")
_PYTEST_FIRST_FAILURE_MAX_CHARS = 4_000
_PYTEST_FIRST_FAILURE_HEAD_CHARS = 1_000
_PYTEST_FIRST_FAILURE_TAIL_CHARS = 3_000
_PYTEST_FIRST_FAILURE_TRUNCATION_MARKER = "\n...[truncated]...\n"
PYTEST_FAILURE_DIGEST_SCHEMA = "aiworkhub.pytest_failure_digest.v1"
_PYTEST_DIGEST_MAX_FAILURES = 40
_PYTEST_DIGEST_MAX_NODEIDS = 200  # accept_neighbour_tests.MAX_RERUN_NODES
_PYTEST_DIGEST_MESSAGE_MAX_CHARS = 300
# NF-2026-01166: node ids are identifiers; clipping one like prose breaks its rerun.
PYTEST_DIGEST_TEST_MAX_CHARS = 2048
_PYTEST_SHORT_SUMMARY_HEADER_RE = re.compile(r"^=+\s*short test summary info\s*=+$")
_PYTEST_SHORT_SUMMARY_ENTRY_RE = re.compile(r"^(FAILED|ERROR) (\S.*)$")


def _parse_pytest_summary_line(line: str) -> dict[str, int] | None:
    """One pytest final-summary line's outcomes; ``None`` when not one."""
    stripped = line.strip().strip("=").strip()
    if not stripped or " in " not in stripped:
        return None
    body, _, duration = stripped.rpartition(" in ")
    if not _PYTEST_SUMMARY_DURATION_RE.match(duration):
        return None
    body = body.strip()
    if body == "no tests ran":
        return {}
    if not body:
        return None
    outcomes: dict[str, int] = {}
    for part in body.split(","):
        part = part.strip()
        if not part:
            continue
        match = _PYTEST_SUMMARY_COUNT_RE.match(part)
        if match is None:
            return None
        key = _PYTEST_SUMMARY_KEY_ALIASES.get(match.group(2).lower())
        if key is None:
            continue
        outcomes[key] = outcomes.get(key, 0) + int(match.group(1))
    return outcomes


_CTEST_PROGRAM_BASENAMES = frozenset({"ctest", "ctest.exe"})
_CTEST_NO_TESTS_MARKER = "No tests were found"


def ctest_no_tests_found(row: Mapping[str, Any]) -> bool:
    """True when ``row`` invoked ctest and ctest's own output reports its
    exact "No tests were found!!!" summary (NF-2026-01338).

    ctest returns 0 in this case unless the preset sets
    ``execution.noTestsAction=error``, unlike pytest, which exits 5 when it
    collects zero tests -- so a returncode of 0 alone cannot be trusted for a
    ctest row the way it can for every other validator.
    """
    argv = row.get("executed_argv") or row.get("argv") or []
    if not isinstance(argv, (list, tuple)) or not argv:
        return False
    if _program_basename(str(argv[0])).lower() not in _CTEST_PROGRAM_BASENAMES:
        return False
    return any(
        _CTEST_NO_TESTS_MARKER in str(row.get(field) or "")
        for field in ("stdout_tail", "stdout_head", "stderr_tail", "stderr_head")
    )


def _pytest_outcomes_from_stdout(stdout: str) -> dict[str, int] | None:
    """The LAST pytest final-summary line's outcomes; ``None`` when none parsed."""
    outcomes: dict[str, int] | None = None
    for line in stdout.splitlines():
        parsed = _parse_pytest_summary_line(line)
        if parsed is not None:
            outcomes = parsed
    return outcomes


def _bounded_pytest_first_failure(block: str) -> str:
    if len(block) <= _PYTEST_FIRST_FAILURE_MAX_CHARS:
        return block
    return (
        block[:_PYTEST_FIRST_FAILURE_HEAD_CHARS]
        + _PYTEST_FIRST_FAILURE_TRUNCATION_MARKER
        + block[-_PYTEST_FIRST_FAILURE_TAIL_CHARS:]
    )


def _pytest_first_failure_block(stdout: str) -> str:
    """First FAILURES/ERRORS block: header up to the next header/section line."""
    lines = stdout.splitlines()
    in_section = False
    header_idx: int | None = None
    end_idx = len(lines)
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not in_section:
            if _PYTEST_SECTION_HEADER_RE.match(stripped):
                in_section = True
            continue
        if header_idx is None:
            if _PYTEST_TEST_HEADER_RE.match(stripped):
                header_idx = idx
            continue
        if _PYTEST_TEST_HEADER_RE.match(stripped) or _PYTEST_ANY_SECTION_LINE_RE.match(stripped):
            end_idx = idx
            break
    if header_idx is None:
        return ""
    return _bounded_pytest_first_failure("\n".join(lines[header_idx:end_idx]))


def _clip_digest_text(text: str) -> str:
    text = text.strip()
    if len(text) <= _PYTEST_DIGEST_MESSAGE_MAX_CHARS:
        return text
    return text[: _PYTEST_DIGEST_MESSAGE_MAX_CHARS - 3] + "..."


def _digest_failure(kind: str, test: str, message: str) -> dict[str, Any]:
    """One digest item. NF-2026-01166: a node id is an identifier, not prose.

    ``test`` is bounded by ``PYTEST_DIGEST_TEST_MAX_CHARS`` (not the 300-char
    message bound) so a long parametrized id survives byte-for-byte; only an id
    past that bound is clipped, and it is then flagged ``test_clipped`` so a
    mangled id never reaches a rerun argv.
    """
    test = test.strip()
    item: dict[str, Any] = {"kind": kind}
    if len(test) <= PYTEST_DIGEST_TEST_MAX_CHARS:
        item["test"] = test
    else:
        item["test"] = test[: PYTEST_DIGEST_TEST_MAX_CHARS - 3] + "..."
        item["test_clipped"] = True
    item["message"] = _clip_digest_text(message)
    return item


def _pytest_short_summary_failures(lines: list[str]) -> list[dict[str, str]]:
    """``FAILED``/``ERROR`` entries inside the ``short test summary info`` section."""
    failures: list[dict[str, str]] = []
    in_summary = False
    for line in lines:
        stripped = line.strip()
        if not in_summary:
            if _PYTEST_SHORT_SUMMARY_HEADER_RE.match(stripped):
                in_summary = True
            continue
        if _PYTEST_ANY_SECTION_LINE_RE.match(stripped):
            in_summary = False
            continue
        match = _PYTEST_SHORT_SUMMARY_ENTRY_RE.match(stripped)
        if match is None:
            continue
        entry = parse_summary_entry(stripped)
        if entry is not None:
            test, message = entry
        else:
            test, _, message = match.group(2).partition(" - ")
        failures.append(_digest_failure(match.group(1).lower(), test, message))
    return failures


def _pytest_header_failures(lines: list[str]) -> list[dict[str, str]]:
    """``____ name ____`` headers in FAILURES/ERRORS sections plus their first ``E`` line."""
    failures: list[dict[str, str]] = []
    kind = ""
    current: dict[str, str] | None = None
    for line in lines:
        stripped = line.strip()
        if _PYTEST_ANY_SECTION_LINE_RE.match(stripped):
            current = None
            section = _PYTEST_SECTION_HEADER_RE.match(stripped)
            if section is None:
                kind = ""
            else:
                kind = "error" if "ERRORS" in stripped else "failed"
            continue
        if not kind:
            continue
        if _PYTEST_TEST_HEADER_RE.match(stripped):
            name = stripped.strip("_").strip()
            current = _digest_failure(
                "error" if kind == "error" or name.startswith("ERROR ") else "failed", name, ""
            )
            failures.append(current)
            continue
        if current is not None and not current["message"] and line.startswith("E   "):
            current["message"] = _clip_digest_text(line[4:])
    return failures


def _pytest_totals_line(lines: list[str]) -> str | None:
    totals: str | None = None
    for line in lines:
        if _parse_pytest_summary_line(line) is not None:
            totals = line.strip().strip("=").strip()
    return _clip_digest_text(totals) if totals else None


def _pytest_failure_digest(stdout: str) -> dict[str, Any] | None:
    """Bounded list of WHICH tests failed, parsed from the FULL ``stdout``.

    Primary source is the ``short test summary info`` section; without one the
    ``____ name ____`` failure headers and their first ``E`` line are used.
    ``None`` when no failing test was parsed.
    """
    lines = stdout.splitlines()
    failures = _pytest_short_summary_failures(lines) or _pytest_header_failures(lines)
    totals = _pytest_totals_line(lines)
    if not failures:
        return None
    digest: dict[str, Any] = {
        "schema": PYTEST_FAILURE_DIGEST_SCHEMA,
        "failures": failures[:_PYTEST_DIGEST_MAX_FAILURES],
        "totals": totals,
        "omitted": max(0, len(failures) - _PYTEST_DIGEST_MAX_FAILURES),
    }
    if digest["omitted"]:
        # NF-2026-01037: names only past the message cap, so the neighbour rerun
        # can match a red set up to its node cap against the totals line.
        digest["nodeids"] = [item["test"] for item in failures[:_PYTEST_DIGEST_MAX_NODEIDS]]
    return digest


def pytest_validation_evidence(stdout: str, returncode: int | None) -> dict[str, Any]:
    """Pytest outcome counts, first-failure excerpt and failure digest from ``stdout``.

    SURFACE ONLY (NF-2026-01155, NF-2026-01848): never consulted by
    ``classify_validation_results``/``row_restriction`` and never changes a
    verdict -- it only makes a skip-heavy "clean" pass, a truncated traceback
    and the names of failing tests visible in the evidence/review packet.
    ``{}`` when ``stdout`` holds nothing parseable.
    """
    evidence: dict[str, Any] = {}
    outcomes = _pytest_outcomes_from_stdout(stdout)
    if outcomes is not None:
        evidence["pytest_outcomes"] = outcomes
    if isinstance(returncode, int) and returncode != 0:
        if outcomes is not None:
            first_failure = _pytest_first_failure_block(stdout)
            if first_failure:
                evidence["pytest_first_failure"] = first_failure
        digest = _pytest_failure_digest(stdout)
        if digest is not None:
            evidence["pytest_failure_digest"] = digest
    return evidence


# NF-2026-02084: a validation child writes UTF-8 and is read back as UTF-8 with
# replacement -- never the locale code page -- so non-ASCII output survives.
VALIDATION_CHILD_UTF8_ENV: dict[str, str] = {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}


def validation_child_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The child environment: ``base`` (default ``os.environ``) plus the UTF-8 pins
    and the NF-2026-02369 xdist ``-n auto`` bound (see ``xdist_env``)."""
    env = {**(os.environ if base is None else base), **VALIDATION_CHILD_UTF8_ENV}
    env.update(xdist_env(env))
    return env


# ---- validation-environment signatures (NF-2026-01671) -----------------------
# A declared command that RAN in the worker sandbox and failed only because the
# lane cannot do one measured thing still reads as a plain ``validation_failed``:
# ``row_restriction`` rightly refuses candidate output as terminal evidence. This
# section names those measured failures so the finalizer can attach a recovery
# plan for a MANAGER to execute. SURFACE ONLY, like the section above: it never
# feeds ``classify_validation_results``/``row_restriction``, never changes a
# verdict and never runs anything. Every literal is read from the candidate's
# own output, so a match is candidate-forgeable by construction and is labelled
# so wherever it travels.
VALIDATION_ENVIRONMENT_SIGNATURES_VERSION = "aiworkhub.validation_environment_signatures.v1"
VALIDATION_ENVIRONMENT_EVIDENCE_SOURCE = "candidate_validation_output"
# NF-2026-01971: the one signature NOT read from candidate output -- the
# contained build lane measured its own infrastructure failure and stamped the
# row's ``failure_class`` (``build_lane._row``).
LANE_INFRASTRUCTURE_SIGNATURE = "lane_infrastructure"
LANE_INFRASTRUCTURE_EVIDENCE_SOURCE = "validation_lane_measurement"
# NF-2026-02096: the runner itself killed a declared command at its deadline
# (``timed_out``) and reported every later declared step ``skipped_after_timeout``
# instead of running it on a half-built tree. Runner-measured, never candidate text.
VALIDATION_TIMEOUT_SIGNATURE = "validation_command_timed_out"
SKIPPED_AFTER_TIMEOUT_REASON_PREFIX = "previous_command_timed_out:"


@dataclass(frozen=True)
class ValidationEnvironmentSignature:
    """One closed, measured signature.

    Every pytest ``E   <Exc>:`` line and every untrimmed ``FAILED``/``ERROR``
    short-summary line of a row must carry one of ``literals`` (as the line's
    END when ``literal_ends_line``); every ``anchors`` entry must be in each
    failure's own block. The row must come from one of ``backends``, the lanes
    it was measured on: anywhere else the literal is only the candidate's print.
    A ``candidate_forgeable=False`` entry is never matched by that text scan.
    """

    name: str
    literals: tuple[str, ...]
    lane_change_reason: str
    backends: tuple[str, ...]
    anchors: tuple[str, ...] = ()
    literal_ends_line: bool = False
    evidence_source: str = VALIDATION_ENVIRONMENT_EVIDENCE_SOURCE
    candidate_forgeable: bool = True

    def carried_by(self, line: str) -> bool:
        text = line.rstrip()
        if self.literal_ends_line:
            return text.endswith(self.literals)
        return any(literal in text for literal in self.literals)


VALIDATION_ENVIRONMENT_SIGNATURES: tuple[ValidationEnvironmentSignature, ...] = (
    # NF-2026-01628: ``os.symlink`` in the Windows AppContainer validation lane
    # raises OSError winerror 1314 (ERROR_PRIVILEGE_NOT_HELD): the container
    # token holds no SeCreateSymbolicLinkPrivilege, while the same test passes
    # on the host. tests/conftest.py ``symlink_or_skip`` keys on the same code.
    ValidationEnvironmentSignature(
        name="windows_symlink_privilege_not_held",
        literals=("[WinError 1314]",),
        backends=("windows_appcontainer",),
        lane_change_reason=(
            "compatible_validation_lane_unavailable:backend=windows_appcontainer:"
            "privilege=SeCreateSymbolicLinkPrivilege"
        ),
    ),
    # NF690 / NF-2026-00720: creating a ``_multiprocessing.SemLock`` is denied in
    # the landlock lane (the /dev/shm authority denial that
    # ``sandbox_can_grant_semlock`` encodes; P2 request
    # 341b113456074ef8ac59b77b6677f6cd measured 146 passed + 2 such
    # PermissionError [Errno 13] failures, 148 passed on the host). That denial
    # is a FILENAME-LESS PermissionError, unlike a file-permission failure, so
    # the literal must end the line and the SemLock frame must be in view.
    ValidationEnvironmentSignature(
        name="multiprocessing_semlock_denied",
        literals=("PermissionError: [Errno 13] Permission denied",),
        backends=("landlock",),
        lane_change_reason=(
            "compatible_validation_lane_unavailable:primitive=multiprocessing.SemLock"
        ),
        anchors=("_multiprocessing.SemLock(",),
        literal_ends_line=True,
    ),
    # NF-2026-01971: a row the build lane itself classed ``validation_environment``
    # (``build_lane._row``: a measured infrastructure failure, never candidate
    # output). No literal and no backend, so the text scan never yields it; only
    # the lane-set ``failure_class`` does, in ``match_validation_environment_signature``.
    ValidationEnvironmentSignature(
        name=LANE_INFRASTRUCTURE_SIGNATURE,
        literals=(),
        backends=(),
        lane_change_reason="validation_lane_infrastructure_failure_measured",
        evidence_source=LANE_INFRASTRUCTURE_EVIDENCE_SOURCE,
        candidate_forgeable=False,
    ),
    # NF-2026-02096: a row the runner killed at its per-command deadline, or a
    # later declared step it therefore never launched. Like the lane entry it has
    # no literal and no backend: only the runner-set ``timed_out`` /
    # ``skipped_after_timeout`` fields yield it, in
    # ``match_validation_environment_signature``.
    ValidationEnvironmentSignature(
        name=VALIDATION_TIMEOUT_SIGNATURE,
        literals=(),
        backends=(),
        lane_change_reason="validation_command_deadline_exceeded_measured",
        evidence_source=LANE_INFRASTRUCTURE_EVIDENCE_SOURCE,
        candidate_forgeable=False,
    ),
    # An unresolved ``{python}`` is deliberately absent. As a declared argv[0]
    # it never reaches a test -- the spawn fails and ``row_restriction`` names
    # it from the structural ``launch_error`` -- and inside a test on Windows
    # the FileNotFoundError names no file, so no in-test literal is measured.
)

_SIGNATURE_SUMMARY_LINE_RE = re.compile(r"^(?:FAILED|ERROR) \S")
_SIGNATURE_EXCEPTION_LINE_RE = re.compile(r"^E\s+[A-Za-z_][\w.]*:")
# An assertion is the candidate's own gate speaking, whatever else it mentions.
_SIGNATURE_ASSERTION_LINE_RE = re.compile(
    r"^(?:E\s+|(?:FAILED|ERROR) .*? - )(?:assert\b|Failed:)"
)
_SIGNATURE_ASSERTION_MARKERS = ("AssertionError", "DID NOT RAISE")
_PYTEST_SHORT_SUMMARY_HEADER_RE = re.compile(r"^=+ short test summary info =+$")
_PYTEST_FAILURE_BLOCK_HEADER_RE = re.compile(r"^_+ (.+?) _+$")
_RECORD_DIGEST_RE = re.compile(r"[0-9a-f]{64}$")


def _stream_cut(row: Mapping[str, Any], stream: str) -> bool:
    """Whether a stream's head/tail windows are cuts of a longer output."""
    head = str(row.get(f"{stream}_head") or "")
    tail = str(row.get(f"{stream}_tail") or "")
    return bool(row.get(f"{stream}_truncated")) or (bool(head) and head != tail)


def _whole_lines(text: str, *, cut_start: bool, cut_end: bool) -> list[str]:
    lines = text.splitlines()
    if cut_start and lines:
        lines = lines[1:]
    if cut_end and lines and not text.endswith(("\n", "\r")):
        lines = lines[:-1]
    return lines


def _signature_scan(row: Mapping[str, Any]) -> tuple[str, list[str]]:
    """Every scanned window of one row, as one raw text and as whole lines.

    stdout/stderr tail and head plus ``pytest_first_failure``. A window cut out
    of a longer stream may begin or end mid-line; that fragment is no line, so
    it stays out of the line scan -- never out of the raw text. A failure lost
    to a cut is still counted: the closing summary block, which lists every
    failure, must be whole in the stdout tail.
    """
    texts: list[str] = []
    lines: list[str] = []
    for stream in ("stdout", "stderr"):
        head = str(row.get(f"{stream}_head") or "")
        tail = str(row.get(f"{stream}_tail") or "")
        cut = _stream_cut(row, stream)
        texts += [tail, head]
        lines += _whole_lines(tail, cut_start=cut, cut_end=False)
        if head != tail:
            lines += _whole_lines(head, cut_start=False, cut_end=cut)
    first, marker, rest = str(row.get("pytest_first_failure") or "").partition(
        _PYTEST_FIRST_FAILURE_TRUNCATION_MARKER
    )
    texts += [first, rest]
    lines += _whole_lines(first, cut_start=False, cut_end=bool(marker))
    lines += _whole_lines(rest, cut_start=True, cut_end=False)
    return "\n".join(texts), lines


def _short_summary_block_in_view(stdout_tail: str) -> bool:
    """True when the stdout tail -- the whole stdout when uncut -- holds
    pytest's whole closing block.

    The short-summary header, one ``FAILED``/``ERROR`` line per failure the
    final ``N failed`` line counts, and that final line -- so no failure of
    the run can hide in the unscanned middle or off a narrowed ``-r`` summary.
    """
    lines = stdout_tail.splitlines()
    headers = [
        index for index, line in enumerate(lines)
        if _PYTEST_SHORT_SUMMARY_HEADER_RE.match(line.strip())
    ]
    if not headers:
        return False
    block = lines[headers[-1] + 1:]
    finals = [
        index for index, line in enumerate(block)
        if _parse_pytest_summary_line(line) is not None
    ]
    if not finals:
        return False
    outcomes = _parse_pytest_summary_line(block[finals[-1]]) or {}
    listed = sum(
        1 for line in block[: finals[-1]] if _SIGNATURE_SUMMARY_LINE_RE.match(line)
    )
    counted = outcomes.get("failed", 0) + outcomes.get("errors", 0)
    return counted > 0 and listed == counted


def _failure_blocks_in_view(row: Mapping[str, Any]) -> list[list[str]] | None:
    """One line list per pytest FAILURES/ERRORS block, else ``None``.

    Read from the stdout tail alone -- the whole stdout when it is not cut --
    and returned only when the blocks number exactly the failures and errors
    the final summary line counts, so a block lost to the cut fails closed.
    """
    tail = str(row.get("stdout_tail") or "")
    blocks: list[list[str]] = []
    block: list[str] | None = None
    counted = 0
    for line in _whole_lines(tail, cut_start=_stream_cut(row, "stdout"), cut_end=False):
        header = _PYTEST_FAILURE_BLOCK_HEADER_RE.match(line)
        # ``_ _ _ _`` separates traceback entries inside one block.
        if header and set(header.group(1)) - {"_", " "}:
            block = []
            blocks.append(block)
        elif line.startswith("="):
            block = None
        elif block is not None:
            block.append(line)
        outcomes = _parse_pytest_summary_line(line)
        if outcomes is not None:
            counted = outcomes.get("failed", 0) + outcomes.get("errors", 0)
    return blocks if counted and len(blocks) == counted else None


def _summary_message_whole(line: str) -> bool:
    """A short-summary line that names its exception untrimmed.

    pytest trims the message to the terminal width with ``...`` and drops it
    altogether when the node id leaves no room.
    """
    return " - " in line and not line.rstrip().endswith("...")


def validation_environment_signature(row: Mapping[str, Any]) -> str | None:
    """The one measured signature a FAILED row carries, by name, else ``None``.

    Fails closed on everything else: a timed-out or never-started row, a row
    from a lane the signature was not measured on, an assertion marker
    anywhere in the scanned output, a row with no pytest short-summary line,
    a closing summary block that is not wholly in the stdout tail or lists
    fewer failures than its final line counts, or any ``E`` line or untrimmed
    summary line that does not carry the signature's literal (one row runs
    many tests, and one other failure must never be masked). A trimmed
    summary line, and every signature with anchors, also needs every
    failure's block in view, each raising the literal and holding every
    anchor itself: one failure's frame never vouches for another's.
    """
    returncode = row.get("returncode")
    if (
        isinstance(returncode, bool)
        or not isinstance(returncode, int)
        or returncode == 0
        or row.get("timed_out")
        or row.get("launch_error")
    ):
        return None
    text, lines = _signature_scan(row)
    if any(marker in text for marker in _SIGNATURE_ASSERTION_MARKERS) or any(
        _SIGNATURE_ASSERTION_LINE_RE.match(line) for line in text.splitlines()
    ):
        return None
    summary = [line for line in lines if _SIGNATURE_SUMMARY_LINE_RE.match(line)]
    if not summary:
        return None
    # pytest's ``-r`` selection can leave a failure off the summary, so the
    # listed lines must number what the final line counts on every row.
    if not _short_summary_block_in_view(str(row.get("stdout_tail") or "")):
        return None
    raised = [line for line in lines if _SIGNATURE_EXCEPTION_LINE_RE.match(line)]
    blocks = _failure_blocks_in_view(row)
    backend = str(row.get("sandbox_backend") or "")
    for signature in VALIDATION_ENVIRONMENT_SIGNATURES:
        unproven = [line for line in summary if not signature.carried_by(line)]
        if (
            not signature.candidate_forgeable
            or backend not in signature.backends
            or not all(signature.carried_by(line) for line in raised)
            or any(_summary_message_whole(line) for line in unproven)
        ):
            continue
        if (unproven or signature.anchors) and (
            blocks is None
            or not all(
                any(
                    _SIGNATURE_EXCEPTION_LINE_RE.match(line) and signature.carried_by(line)
                    for line in block
                )
                and all(anchor in "\n".join(block) for anchor in signature.anchors)
                for block in blocks
            )
        ):
            continue
        return signature.name
    return None


# ---- NF-2026-01794: xdist collection divergence on the worktree mount -------
# Measured three times on 2026-10-28: on the ``Z:\union2_*`` worktree mount one
# xdist worker failed to ``lstat`` a tracked, unchanged test file
# (``FileNotFoundError [WinError 3]``) and the run ended with pytest-xdist's
# ``Different tests were collected between gwN and gwM``; the same bytes pass
# in a scratch copy. That is a failure of the PARALLEL COLLECTION, not of the
# candidate, so the one remedy is a single sequential replay of exactly the
# affected command. These names are the only vocabulary for it.
XDIST_COLLECTION_DIVERGENCE = "xdist_collection_divergence"
XDIST_WORKER_FILE_NOT_FOUND = "xdist_worker_file_not_found"
# Appended, never substituted: pytest's command line overrides ``addopts``, so
# ``-n 0`` disables the repository's ``-n auto --dist loadfile`` for this run.
XDIST_SEQUENTIAL_REPLAY_ARGS: tuple[str, ...] = ("-n", "0")
_XDIST_COLLECTION_DIVERGENCE_LITERAL = "Different tests were collected between"
_XDIST_WORKER_ID_RE = re.compile(r"\bgw\d+\b")
# ``str(OSError)`` ends with the repr of the filename, so a Windows path is
# printed with doubled backslashes; the caller's lookup sees it un-doubled.
_XDIST_FILE_NOT_FOUND_RE = re.compile(
    r"FileNotFoundError: \[(?:WinError|Errno) \d+\][^\n]*?: ['\"]([^'\"\n]+)['\"]"
)


def _pytest_pins_xdist(args: list[str]) -> bool:
    """True when pytest's own args already decide xdist (``-n``/``-p no:xdist``)."""
    for kind, name, value in _iter_pytest_args(args):
        if kind != "option":
            continue
        if name == _PYTEST_XDIST_SHORT or name in _PYTEST_XDIST_LONG:
            return True
        if name == "-p" and (value or "").strip() == "no:xdist":
            return True
    return False


def xdist_collection_replay_signature(
    command: str,
    row: Mapping[str, Any],
    *,
    path_exists: Callable[[str], bool],
) -> str | None:
    """Name the xdist collection-divergence signature a FAILED row carries.

    Only a failed, started, not-timed-out row of a single-segment pytest
    command that does not already pin ``-n`` (or disable xdist) qualifies, and
    a row that already carries a replay is never named again. The scanned
    output must then hold pytest-xdist's own ``Different tests were collected
    between`` literal, or name an xdist worker (``gwN``) together with a
    ``FileNotFoundError`` whose path ``path_exists`` confirms -- a missing file
    that is really missing is a candidate failure, never a flake. Everything
    else, including a ``path_exists`` fault, is ``None``.
    """
    returncode = row.get("returncode")
    if (
        isinstance(returncode, bool)
        or not isinstance(returncode, int)
        or returncode == 0
        or row.get("timed_out")
        or row.get("launch_error")
        or row.get("xdist_collection_replay")
    ):
        return None
    segments = _command_segments(str(command))
    if len(segments) != 1:
        return None
    args = _pytest_args(segments[0])
    if args is None or _pytest_pins_xdist(args):
        return None
    text, _lines = _signature_scan(row)
    if _XDIST_COLLECTION_DIVERGENCE_LITERAL in text:
        return XDIST_COLLECTION_DIVERGENCE
    if not _XDIST_WORKER_ID_RE.search(text):
        return None
    for match in _XDIST_FILE_NOT_FOUND_RE.finditer(text):
        try:
            exists = bool(path_exists(match.group(1).replace("\\\\", "\\")))
        except (OSError, ValueError):
            exists = False
        if exists:
            return XDIST_WORKER_FILE_NOT_FOUND
    return None


# NF-2026-02952: a sparse validation tree missing one of its inputs.
MISSING_INPUT_PYTEST_FILE = "pytest_file_not_found"
MISSING_INPUT_MODULE = "module_not_found"
MISSING_INPUT_IMPORT = "import_error"
MISSING_INPUT_ENOENT = "enoent"
_PYTEST_NO_COLLECTION_EXIT = 4  # pytest's usage error: a missing file operand
_MISSING_FILE_OPERAND_RE = re.compile(r"file or directory not found: (\S{1,512})")
_NO_MODULE_NAMED_RE = re.compile(r"No module named ['\"]([A-Za-z_][\w.]{0,255})['\"]")
_CANNOT_IMPORT_NAME_RE = re.compile(
    r"cannot import name ['\"](\w{1,128})['\"] from ['\"]([A-Za-z_][\w.]{0,255})['\"]"
)
_ENOENT_PATH_RE = re.compile(
    r"(?:ENOENT|No such file or directory)[^'\"\n]{0,120}['\"]([^'\"\n]{1,512})['\"]"
)


def missing_input_signature(
    row: Mapping[str, Any], *, missing_tracked: Callable[[str], bool]
) -> str | None:
    """Name the missing-input signature a FAILED row carries, or ``None``.

    Only a failed, started, not-timed-out row qualifies, and only a name
    ``missing_tracked`` confirms (a tracked path absent from the tree; for a
    module, ``a/b.py`` or ``a/b/__init__.py`` as a path suffix): pytest exit 4
    ``file or directory not found``; ``ModuleNotFoundError``/``ImportError``
    ``No module named``; ``cannot import name X from M`` where ``M.X`` or ``M``
    is such a module; ``ENOENT``/``No such file or directory`` on a quoted
    path.  An untracked name, or a ``missing_tracked`` fault, names nothing:
    the failure is the candidate's, never retried.
    """
    returncode = row.get("returncode")
    if (
        isinstance(returncode, bool)
        or not isinstance(returncode, int)
        or returncode == 0
        or row.get("timed_out")
        or row.get("launch_error")
    ):
        return None

    def missing(name: str) -> bool:
        try:
            return bool(missing_tracked(name))
        except (OSError, ValueError):
            return False

    def module_missing(module: str) -> bool:
        base = module.replace(".", "/")
        return missing(f"{base}.py") or missing(f"{base}/__init__.py")

    text, _lines = _signature_scan(row)
    if returncode == _PYTEST_NO_COLLECTION_EXIT:
        for match in _MISSING_FILE_OPERAND_RE.finditer(text):
            target = match.group(1).split("::", 1)[0]
            if missing(target):
                return f"{MISSING_INPUT_PYTEST_FILE}:{target}"
    for match in _NO_MODULE_NAMED_RE.finditer(text):
        if module_missing(match.group(1)):
            return f"{MISSING_INPUT_MODULE}:{match.group(1)}"
    for match in _CANNOT_IMPORT_NAME_RE.finditer(text):
        name, module = match.group(1), match.group(2)
        if module_missing(f"{module}.{name}") or module_missing(module):
            return f"{MISSING_INPUT_IMPORT}:{module}.{name}"
    for match in _ENOENT_PATH_RE.finditer(text):
        if missing(match.group(1)):
            return f"{MISSING_INPUT_ENOENT}:{match.group(1)}"
    return None


def xdist_sequential_replay_command(command: str) -> str:
    """The declared command with xdist disabled for its one replay."""
    return " ".join((str(command).rstrip(), *XDIST_SEQUENTIAL_REPLAY_ARGS))


def validation_environment_signature_evidence(row: Mapping[str, Any]) -> dict[str, Any]:
    """The row's signature stamp, or ``{}`` -- SURFACE ONLY, never a verdict.

    Read from the candidate's own output, so the stamp names that source and
    says it is forgeable.
    """
    signature = validation_environment_signature(row)
    if signature is None:
        return {}
    return {
        "validation_environment_signature": {
            "schema_id": VALIDATION_ENVIRONMENT_SIGNATURES_VERSION,
            "signature": signature,
            "evidence_source": VALIDATION_ENVIRONMENT_EVIDENCE_SOURCE,
            "candidate_forgeable": True,
        }
    }


@dataclass(frozen=True)
class ValidationEnvironmentSignatureMatch:
    signature: str
    command: str
    sandbox_backend: str


def _posix_relative(value: str) -> str:
    text = value.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _required_outputs_recorded(required_outputs: Any, records: Any) -> bool:
    """Every declared required output is named by a hash-bearing record."""
    if isinstance(required_outputs, (str, bytes)) or isinstance(records, (str, bytes)):
        return False
    named: set[str] = set()
    for record in records or ():
        if not isinstance(record, Mapping):
            return False
        digest = record.get("sha256")
        if not (isinstance(digest, str) and _RECORD_DIGEST_RE.search(digest)):
            continue
        for key in ("pattern", "path"):
            value = record.get(key)
            if isinstance(value, str) and value:
                named.add(_posix_relative(value))
    return all(
        isinstance(declared, str) and _posix_relative(declared) in named
        for declared in required_outputs or ()
    )


def decode_timeout_stream(stream: Any) -> str:
    """A ``subprocess.TimeoutExpired`` partial stream (bytes, str or None) as text."""
    if isinstance(stream, bytes):
        return stream.decode("utf-8", errors="replace")
    return str(stream or "")


_CPYTHON_PATH_WARNING_PREFIX = "Failed to find real location of "


def drop_cpython_path_warning(text: str | None) -> str | None:
    """``text`` without the lines CPython start-up prints inside a Windows AppContainer.

    NF-2026-03386: the container cannot resolve the interpreter's real path, so the
    text compiled into python3XX.dll leads every row's stderr. Only a whole line that
    starts with the prefix goes; every other line stays byte-identical.
    """
    if not text or _CPYTHON_PATH_WARNING_PREFIX not in text:
        return text
    return "".join(
        line for line in text.splitlines(keepends=True)
        if not line.startswith(_CPYTHON_PATH_WARNING_PREFIX)
    )


# Per-run keys a ``run_validations`` row carries that a skipped row inherits from
# the timed-out row, so every consumer reading them of every row still finds them.
_SKIPPED_ROW_CARRIED_KEYS = ("sandbox_backend", "execution_boundary", "python_candidate_authority")


def skipped_after_timeout_rows(
    commands: Iterable[str],
    *,
    timed_out_command: str,
    carried: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """One never-launched, failing row per declared command after a timeout.

    NF-2026-02096: once a declared command is killed at its deadline the tree it
    leaves is half-built, so the later steps are reported here rather than run.
    ``returncode`` is ``None`` (never a pass) and ``timed_out`` stays ``False``:
    only :data:`VALIDATION_TIMEOUT_SIGNATURE` reads ``skipped_after_timeout``.
    """
    source = carried if isinstance(carried, Mapping) else {}
    return [
        {
            "command": command,
            "argv": [],
            "declared_command": command,
            "declared_argv": [],
            "executed_argv": [],
            "argv_rewritten": False,
            "cwd": None,
            "env_override": None,
            **{key: source.get(key) for key in _SKIPPED_ROW_CARRIED_KEYS},
            "interpreter_authority": None,
            "toolchain_authority_receipt": None,
            "returncode": None,
            "timed_out": False,
            "skipped_after_timeout": True,
            "skipped_reason": f"{SKIPPED_AFTER_TIMEOUT_REASON_PREFIX}{timed_out_command}",
            "timeout_seconds": 0,
            "duration_seconds": 0.0,
            "stdout_head": "",
            "stdout_tail": "",
            "stdout_truncated": False,
            "stderr_head": "",
            "stderr_tail": "",
            "stderr_truncated": False,
        }
        for command in commands
    ]


def match_validation_environment_signature(
    results: Iterable[Mapping[str, Any]],
    *,
    required_outputs: Any,
    required_output_records: Any,
) -> ValidationEnvironmentSignatureMatch | None:
    """The batch's one sandbox signature, or ``None``.

    Every failing row must carry the SAME signature -- a row that failed any
    other way keeps the whole batch a plain ``validation_failed`` -- and every
    declared required output must be named by a hash-bearing record, so a
    candidate that did not produce its declared work is never offered a replay.
    A row the build lane itself classed ``validation_environment`` carries
    :data:`LANE_INFRASTRUCTURE_SIGNATURE` (NF-2026-01971).
    """
    from .build_lane import VALIDATION_ENVIRONMENT_CLASS

    rows = list(results)
    if not all(isinstance(row, Mapping) for row in rows):
        return None
    failing = [row for row in rows if _is_failing_row(row)]
    if not failing or not _required_outputs_recorded(
        required_outputs, required_output_records
    ):
        return None
    names = {
        LANE_INFRASTRUCTURE_SIGNATURE
        if row.get("failure_class") == VALIDATION_ENVIRONMENT_CLASS
        # NF-2026-02096: runner-set deadline fields, never candidate text.
        else VALIDATION_TIMEOUT_SIGNATURE
        if row.get("timed_out") is True or row.get("skipped_after_timeout") is True
        else validation_environment_signature(row)
        for row in failing
    }
    if len(names) != 1 or None in names:
        return None
    first = failing[0]
    return ValidationEnvironmentSignatureMatch(
        signature=str(names.pop()),
        command=str(first.get("declared_command") or first.get("command") or ""),
        sandbox_backend=str(first.get("sandbox_backend") or ""),
    )


__all__ = [
    "CANDIDATE_SOURCE_MAX_BYTES",
    "CREATEPROCESS_CWD_MAX_CHARS",
    "LANDLOCK_SEMLOCK_DEV_SHM",
    "LANE_INFRASTRUCTURE_EVIDENCE_SOURCE",
    "LANE_INFRASTRUCTURE_SIGNATURE",
    "LSP_PRIVATE_CWD_SUFFIX",
    "RESTRICTION_ABSENT_INTERPRETER",
    "RESTRICTION_FORBIDDEN_SPAWN",
    "RESTRICTION_FULL_REPOSITORY_SUITE",
    "RESTRICTION_MISSING_PACKAGE",
    "RESTRICTION_REFUSED_CHMOD",
    "RESTRICTION_SUBPROCESS_PYTEST",
    "SEMLOCK_PRIMITIVE",
    "SEMLOCK_PROBE_SCHEMA",
    "SEMLOCK_TRUSTED_PROBE_SOURCE",
    "SKIPPED_AFTER_TIMEOUT_REASON_PREFIX",
    "SemlockPreflight",
    "TerminalState",
    "VALIDATION_CHILD_UTF8_ENV",
    "VALIDATION_ENVIRONMENT_BLOCKED",
    "VALIDATION_ENVIRONMENT_EVIDENCE_SOURCE",
    "VALIDATION_ENVIRONMENT_SIGNATURES",
    "VALIDATION_ENVIRONMENT_SIGNATURES_VERSION",
    "VALIDATION_FAILED",
    "VALIDATION_PASSED",
    "VALIDATION_TIMEOUT_SIGNATURE",
    "VALIDATION_UNSUPPORTED_IN_SANDBOX",
    "ValidationEnvironmentSignature",
    "ValidationEnvironmentSignatureMatch",
    "assert_card_validation_sandbox_runnable",
    "attributed_semlock_capability_row",
    "classify_validation_results",
    "command_needs_multiprocessing_semlock",
    "construct_multiprocessing_semlock",
    "ctest_no_tests_found",
    "dash_m_validator_modules",
    "decode_timeout_stream",
    "decode_trusted_semlock_exit",
    "exec_scratch_denied_restriction",
    "landlock_semlock_dev_shm_root",
    "match_validation_environment_signature",
    "nested_lsp_helper_cwd_overhead",
    "preflight_semlock_capability",
    "probe_multiprocessing_semlock",
    "projected_nested_lsp_cwd_length",
    "pytest_validation_evidence",
    "read_candidate_source",
    "row_restriction",
    "sandbox_can_grant_semlock",
    "sandbox_unrunnable_reason",
    "skipped_after_timeout_rows",
    "temp_root_blocks_nested_lsp_helper",
    "trusted_semlock_probe_argv",
    "validation_child_env",
    "validation_environment_signature",
    "validation_environment_signature_evidence",
]
