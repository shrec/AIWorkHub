"""The execution surface for persisted tool recipes.

``tool_recipes`` describes and validates invocations and says of itself that it
"deliberately contains no execution engine ... it never runs anything";
``tool_recipes_store`` persists those descriptions. Nothing ever ran one, and
that had a measured consequence: the dashboard's Tool Recipes panel reports
``no_sample`` for invocation, cache and context whenever its payload carries no
``receipts`` key, and no code path could produce one. "No evidence" was not a
fact about this repository's activity -- it was a fact about the missing
module you are reading.

This module is that missing surface, and it is deliberately the ONLY one. It
adds execution without moving any policy:

* **Validation is not re-implemented.** :func:`tool_recipes.validate_invocation`
  gates platform and capabilities and renders the argv; this module calls it
  and refuses whatever it refuses, with the same stable ``reason``.
* **Capability policy is not re-implemented.** ``validate_invocation`` and
  ``discover`` apply one predicate -- every capability the manifest requires
  must be in the caller-granted set -- and this module reuses it rather than
  writing a second one. That is what makes the runner read-only by default: a
  recipe declaring :data:`~aiworkhub.tool_recipes.CAPABILITY_WRITE` or
  :data:`~aiworkhub.tool_recipes.CAPABILITY_NETWORK` simply does not validate
  unless the caller granted that capability.
* **The shell-safety posture is structural, and stays structural.** The argv is
  an execve vector built entirely from manifest literals and typed slots.
  Nothing here ever composes a command string, and :func:`subprocess.run` is
  called with a list and ``shell=False``; there is no code path that could pass
  a string. ``argv[0]`` is a manifest literal, so the program identity is fixed
  by the manifest and resolved here to an absolute path -- never chosen by a
  parameter.

What it returns is BOUNDED. A recipe's whole stdout can be megabytes (one
observed validation run wrote 713 KB), and a digest that inlined it would move
the cost from "the model wrote the script" to "the model read the output".
The full streams go to a request-private file under
``.aiworkhub/runtime/recipe_runs/`` and the caller gets tails capped at
:data:`MAX_TAIL_CHARS` with explicit truncation flags, plus the file's path,
byte count and SHA-256 so the full text is retrievable and verifiable without
being carried.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import re
import shlex
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import host_heavy_slots, platform_io, project_tools
from . import tool_recipes as tr
from . import tool_recipes_store as store

SCHEMA_ID = "aiworkhub.recipe_runner.v1"

# Where the full, unbounded output of one run lands. Under ``runtime/`` beside
# ``process_logs`` and ``worktrees``, which is where every other per-request
# runtime artifact in this repository already lives.
RECIPE_RUNS_REL = (".aiworkhub", "runtime", "recipe_runs")

# The digest's per-stream cap. Both tails are the LAST characters of the
# stream, because a failure's diagnosis is at the end.
MAX_TAIL_CHARS = 4096

# Timeout policy. A manifest's ``resource_bounds.max_runtime_seconds`` is the
# declared bound and wins whenever it is positive; the default applies only
# when a manifest declares none. The ceiling exists so a manifest cannot
# declare a bound that makes the run effectively unbounded.
DEFAULT_TIMEOUT_SECONDS = 120.0
MAX_TIMEOUT_SECONDS = 7200.0
MIN_TIMEOUT_SECONDS = 1.0

# Stable refusal reasons owned by this module. The validation/capability
# refusals reuse ``tool_recipes``' own reason codes verbatim rather than
# renaming them here, so a caller branches on one vocabulary.
REASON_EXECUTABLE_UNAVAILABLE = "executable_unavailable"
REASON_SPAWN_FAILED = "spawn_failed"
REASON_OUTPUT_UNWRITABLE = "output_unwritable"
REASON_NONDETERMINISTIC_ARGV = "nondeterministic_argv"
REASON_PROJECT_TOOL_CHANGED = "project_tool_changed"
REASON_INVALID_REPOSITORY = "invalid_repository"

# The canonical toolchain affordance variable NAMES, copied (not imported)
# from ``worker_workspace.py:6608-6610``. ``worker_workspace`` is a ~7000-line
# module that imports most of the launcher; importing it to read three string
# constants would pull the entire worker stack into every recipe run. The
# names are the contract -- a worker already reads them from its environment --
# and this comment is what keeps the two copies findable together.
CANONICAL_PYTHON_ENV = "AIWORKHUB_CANONICAL_PYTHON"
CANONICAL_RUFF_ENV = "AIWORKHUB_CANONICAL_RUFF"
CANONICAL_MYPY_ENV = "AIWORKHUB_CANONICAL_MYPY"

# The environment a validation run is allowed to inherit, matching the shape
# ``worker_workspace`` builds for a sandboxed child (``worker_workspace.py:
# 5786-5824``): locale, an unbuffered non-bytecode-writing Python, Git's
# lock-free read mode, and a temp directory. Nothing else is inherited, so a
# recipe run never sees a provider token, an API key or a session secret.
_INHERITED_ENV_NAMES = ("LANG", "LC_ALL", "HOME", "USER", "LOGNAME", "TMPDIR")
_WINDOWS_ENV_NAMES = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "USERNAME",
    # gh keeps its login pointer under APPDATA; without it gh answers 'not
    # logged into any GitHub hosts' (measured). A path, not a secret.
    "APPDATA",
    # Win32-OpenSSH exits 255 with empty stderr when PROGRAMDATA is absent;
    # without TEMP/TMP, GetTempPath falls back to USERPROFILE.
    "PROGRAMDATA",
    "SYSTEMDRIVE",
    "TEMP",
    "TMP",
)
_POSIX_PATH = "/usr/local/bin:/usr/bin:/bin"


class RecipeRunError(tr.RecipeErrorBase):
    """A fail-closed run failure carrying a stable ``reason`` string.

    A SIBLING of :class:`~aiworkhub.tool_recipes.RecipeError`, not a subclass.
    The ``(reason, message)`` construction is inherited from
    :class:`~aiworkhub.tool_recipes.RecipeErrorBase` so it exists once, but the
    two names stay independently catchable: ``manager_recipe_tools.run``
    catches the validation error first and this one second with a different
    reply shape, so a subclass relationship would route every run failure into
    the wrong branch.
    """


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_windows() -> bool:
    return os.name == "nt"


def _canonical_interpreter_relative() -> PurePosixPath:
    """The repository's declared interpreter path, per platform.

    The exact spelling ``worker_workspace`` verifies and advertises. Resolving
    the symlink would discard the virtualenv, so the DECLARED path is what runs
    -- ``.venv/bin/python`` points at the system interpreter here, and running
    the target instead of the path loses ``site-packages`` entirely.
    """
    return (
        PurePosixPath(".venv/Scripts/python.exe")
        if _is_windows()
        else PurePosixPath(".venv/bin/python")
    )


def _canonical_interpreter(repo_root: Path) -> Path | None:
    candidate = repo_root / Path(*_canonical_interpreter_relative().parts)
    try:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    except OSError:
        return None
    return None


def resolve_executable(repo_root: Path, program: str) -> Path:
    """Resolve a manifest's literal ``argv[0]`` to an absolute program path.

    The program identity comes from the manifest and only from the manifest;
    this turns that fixed name into something ``subprocess`` can spawn without
    a shell and without a PATH search at exec time.

    ``python`` resolves to the repository's own declared interpreter when it is
    present, because a recipe that runs repository code must run it under the
    repository's dependencies -- ``python`` is not even on PATH on this host.
    Every other program resolves through the restricted PATH the run will use,
    and an unresolvable one is refused rather than handed to the OS to fail
    with a bare ENOENT.
    """
    if program == "python":
        interpreter = _canonical_interpreter(repo_root)
        if interpreter is not None:
            return interpreter
        return Path(sys.executable)
    search_path = os.environ.get("PATH", "") if _is_windows() else _POSIX_PATH
    found = shutil.which(program, path=search_path or None)
    if found is None:
        found = shutil.which(program)
    if found is None:
        raise RecipeRunError(
            REASON_EXECUTABLE_UNAVAILABLE,
            f"executable {program!r} is not available on this host",
        )
    return Path(found)


def _is_aiworkhub_module_launch(argv: tuple[str, ...]) -> bool:
    """True for ``python -m aiworkhub`` and ``python -m aiworkhub.<module>``."""
    if len(argv) < 3 or argv[0] != "python" or argv[1] != "-m":
        return False
    return argv[2] == "aiworkhub" or argv[2].startswith("aiworkhub.")


def build_environment(repo_root: Path) -> dict[str, str]:
    """Return the restricted environment a recipe run executes under.

    An allowlist, never a filtered copy of ``os.environ``: a filter has to
    enumerate what is dangerous and is wrong the moment a new secret variable
    appears, while an allowlist is wrong only in the direction of a missing
    affordance -- which shows up as a failed run, not as a leaked credential.
    """
    env: dict[str, str] = {
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    for name in _INHERITED_ENV_NAMES:
        value = os.environ.get(name)
        if value:
            env[name] = value
    env.setdefault("LANG", "C.UTF-8")
    env.setdefault("LC_ALL", env["LANG"])
    if _is_windows():
        for name in _WINDOWS_ENV_NAMES:
            value = os.environ.get(name)
            if value:
                env[name] = value
        env.setdefault("PATH", str(Path(sys.executable).parent))
    else:
        env["PATH"] = _POSIX_PATH
    # TMPDIR keeps precedence over the host's TEMP/TMP (Windows inherits those
    # above); when it is unset the inherited host values stand.
    for name in ("TMP", "TEMP"):
        if "TMPDIR" in env:
            env[name] = env["TMPDIR"]
    interpreter = _canonical_interpreter(repo_root)
    if interpreter is not None:
        env[CANONICAL_PYTHON_ENV] = str(interpreter)
    venv_bin = repo_root / ".venv" / ("Scripts" if _is_windows() else "bin")
    suffix = ".exe" if _is_windows() else ""
    for tool, key in (("ruff", CANONICAL_RUFF_ENV), ("mypy", CANONICAL_MYPY_ENV)):
        candidate = venv_bin / f"{tool}{suffix}"
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                env[key] = str(candidate)
        except OSError:
            continue
    return env


def _timeout_for(recipe: tr.Recipe) -> tuple[float, str]:
    declared = recipe.resource_bounds.max_runtime_seconds
    if isinstance(declared, (int, float)) and not isinstance(declared, bool):
        value = float(declared)
        if value > 0:
            return (
                max(MIN_TIMEOUT_SECONDS, min(value, MAX_TIMEOUT_SECONDS)),
                "recipe_resource_bounds",
            )
    return DEFAULT_TIMEOUT_SECONDS, "runner_default"


def _tail(text: str) -> tuple[str, bool, int]:
    """Return the last ``MAX_TAIL_CHARS`` characters, plus whether it is a tail."""
    length = len(text)
    if length <= MAX_TAIL_CHARS:
        return text, False, length
    return text[-MAX_TAIL_CHARS:], True, length


def _runs_dir(repo_root: Path) -> Path:
    return repo_root.joinpath(*RECIPE_RUNS_REL)


def _write_output_file(
    repo_root: Path, run_id: str, payload: Mapping[str, Any]
) -> tuple[Path, str, int]:
    """Write one run's full output and return ``(path, sha256, byte_count)``.

    The digest is taken over the bytes actually written, so a caller can verify
    the file it later reads is the file this run produced.
    """
    directory = _runs_dir(repo_root)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        # Request-private where the platform supports it. A sandbox that
        # refuses chmod is a known, measured condition in this repository and
        # is not a reason to fail a run that already succeeded.
        try:
            os.chmod(directory, 0o700)
        except (OSError, NotImplementedError):
            pass
        path = directory / f"{run_id}.output.json"
        data = json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True).encode(
            "utf-8"
        )
        path.write_bytes(data)
        try:
            os.chmod(path, 0o600)
        except (OSError, NotImplementedError):
            pass
    except OSError as exc:
        raise RecipeRunError(
            REASON_OUTPUT_UNWRITABLE, f"cannot write recipe run output: {exc}"
        ) from exc
    return path, hashlib.sha256(data).hexdigest(), len(data)


def _decode(stream: bytes | str | None) -> str:
    if stream is None:
        return ""
    if isinstance(stream, bytes):
        return stream.decode("utf-8", errors="replace")
    return stream


def run_recipe(
    repo_root: str | Path,
    recipe: tr.Recipe,
    params: Mapping[str, Any] | None = None,
    *,
    grant_capabilities: Iterable[str] = (),
    platform: str | None = None,
    head: str | None = None,
    run_id: str | None = None,
    persist_receipt: bool = True,
    actor: tr.ActorIdentity | None = None,
    cwd: Path | None = None,
    memory_budget_bytes: int | None = None,
    _receipt_sink: list[tr.InvocationReceipt] | None = None,
) -> dict[str, Any]:
    """Validate, execute and receipt one recipe invocation.

    ``actor`` is the verified route this run is attributable to, and it comes
    from the SERVER -- ``manager_recipe_tools.run`` builds it from the manager
    route ``core.manager_bootstrap`` verified, and a launched worker would
    build it from its own card-bound identity. It is not a parameter any MCP
    caller can reach: no recipe tool exposes it, and
    :func:`tool_recipes.build_receipt` refuses anything that is not an
    :class:`~aiworkhub.tool_recipes.ActorIdentity`. Omitted, the run is
    recorded as ``unattributed``, which is the honest reading of a run whose
    route could not be verified.

    ``cwd`` is the subprocess working directory; ``None`` is the repository
    root. Only an accept-gate run passes it, to run on the combined candidate
    tree. Everything else (output file, environment, executable) stays rooted
    at ``repo_root``.

    Raises :class:`~aiworkhub.tool_recipes.RecipeError` (with its stable
    ``reason``) when the manifest refuses the invocation -- an unknown or
    out-of-range parameter, an unsupported platform, an ungranted capability --
    and :class:`RecipeRunError` when the run itself cannot be attempted.
    A non-zero exit is NOT an error: it is a measured result and comes back in
    the digest, because "the tool ran and said no" is exactly the evidence the
    caller asked for.
    """
    root = Path(repo_root)
    if not root.is_dir():
        raise RecipeRunError(
            REASON_INVALID_REPOSITORY, f"repository root {root} is not a directory"
        )
    root = root.resolve()
    if not isinstance(recipe, tr.Recipe):
        raise tr.RecipeError(tr.REASON_BAD_MANIFEST, "run_recipe requires a Recipe")
    supplied = dict(params or {})

    # (a)+(c) One gate, owned by tool_recipes: platform, capabilities and every
    # typed parameter. An ungranted ``write``/``network`` capability fails HERE
    # -- the runner has no second policy that could disagree with ``discover``.
    validated = tr.validate_invocation(
        recipe, supplied, platform=platform, capabilities=tuple(grant_capabilities)
    )

    # (b) The argv the manifest renders, cross-checked against the one-step
    # ``build_argv`` path. Two renderings of one manifest that disagree would
    # mean the vector executed is not the vector the receipt binds, so the
    # disagreement is fatal rather than resolved in favour of either.
    rendered = tuple(tr.build_argv(recipe, supplied))
    if rendered != validated.argv:
        raise RecipeRunError(
            REASON_NONDETERMINISTIC_ARGV,
            f"recipe {recipe.id} rendered two different argv vectors",
        )

    executable = resolve_executable(root, validated.argv[0])
    env = build_environment(root)
    # NF-2026-01693: ``python -m aiworkhub.*`` runs this package, not the target repo's code.
    if _is_aiworkhub_module_launch(validated.argv):
        executable = Path(sys.executable)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    timeout_seconds, timeout_source = _timeout_for(recipe)
    identifier = str(run_id or uuid.uuid4().hex)

    # (d) execve semantics: a list, never a string; ``shell=False`` is the
    # default and is passed explicitly so the posture is visible at the call.
    argv = [str(executable), *validated.argv[1:]]
    run_cwd = root if cwd is None else Path(cwd)
    # ponytail: hash-to-exec TOCTOU is the accepted ceiling -- the same sandbox
    # can run arbitrary code anyway; this makes the receipt's version truthful at spawn.
    if recipe.id.startswith(project_tools.RECIPE_ID_PREFIX) and not project_tools.verify_recipe_file(
        run_cwd, recipe
    ):
        raise RecipeRunError(
            REASON_PROJECT_TOOL_CHANGED,
            f"project tool file for {recipe.id} is missing or no longer matches version {recipe.version}",
        )
    started_at = _utcnow_iso()
    started = time.monotonic()
    timed_out = False
    spawn_error = ""
    returncode: int | None = None
    stdout_text = ""
    stderr_text = ""
    memory_budget_hit = False
    try:
        if memory_budget_bytes is None:
            completed = subprocess.run(  # noqa: S603 - execve vector, shell=False, fixed argv[0]
                argv,
                cwd=str(run_cwd),
                env=env,
                shell=False,
                capture_output=True,
                timeout=timeout_seconds,
                check=False,
            )
            returncode = int(completed.returncode)
            stdout_text = _decode(completed.stdout)
            stderr_text = _decode(completed.stderr)
        else:
            budgeted = platform_io.run_with_memory_limit(
                argv,
                cwd=run_cwd,
                env=env,
                memory_limit_bytes=memory_budget_bytes,
                timeout=timeout_seconds,
            )
            returncode = budgeted.returncode
            stdout_text = _decode(budgeted.stdout)
            stderr_text = _decode(budgeted.stderr)
            memory_budget_hit = budgeted.limit_hit
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout_text = _decode(exc.stdout)
        stderr_text = _decode(exc.stderr)
    except OSError as exc:
        spawn_error = f"{type(exc).__name__}: {exc}"
    duration = time.monotonic() - started
    finished_at = _utcnow_iso()

    if spawn_error:
        exit_status = tr.EXIT_STATUS_SPAWN_FAILED
    elif timed_out:
        exit_status = tr.EXIT_STATUS_TIMEOUT
    elif memory_budget_hit:
        exit_status = tr.EXIT_STATUS_MEMORY_BUDGET_EXCEEDED
    else:
        exit_status = tr.EXIT_STATUS_COMPLETED

    # (e) The full streams land on disk; only bounded tails travel back.
    stdout_tail, stdout_truncated, stdout_chars = _tail(stdout_text)
    stderr_tail, stderr_truncated, stderr_chars = _tail(stderr_text)
    output_path, output_sha256, output_bytes = _write_output_file(
        root,
        identifier,
        {
            "schema_id": SCHEMA_ID,
            "run_id": identifier,
            "recipe_id": recipe.id,
            "recipe_version": recipe.version,
            "recipe_digest": recipe.digest,
            "argv": list(validated.argv),
            "executed_argv": argv,
            "cwd": str(run_cwd),
            "environment_names": sorted(env),
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_seconds": duration,
            "timeout_seconds": timeout_seconds,
            "exit_status": exit_status,
            "returncode": returncode,
            "spawn_error": spawn_error,
            "stdout": stdout_text,
            "stderr": stderr_text,
        },
    )

    digest: dict[str, Any] = {
        "schema_id": SCHEMA_ID,
        "run_id": identifier,
        "recipe_id": recipe.id,
        "recipe_version": recipe.version,
        "recipe_digest": recipe.digest,
        "argv": list(validated.argv),
        "executable": str(executable),
        "cwd": str(run_cwd),
        "required_capabilities": list(recipe.capabilities),
        "granted_capabilities": list(validated.capabilities),
        "exit_status": exit_status,
        "returncode": returncode,
        "timed_out": timed_out,
        "spawn_error": spawn_error,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": round(duration, 6),
        "timeout_seconds": timeout_seconds,
        "timeout_source": timeout_source,
        "stdout_tail": stdout_tail,
        "stdout_truncated": stdout_truncated,
        "stdout_chars": stdout_chars,
        "stderr_tail": stderr_tail,
        "stderr_truncated": stderr_truncated,
        "stderr_chars": stderr_chars,
        "output_path": str(output_path),
        "output_sha256": output_sha256,
        "output_bytes": output_bytes,
    }

    # (f) What this run COST the caller, measured rather than estimated. The
    # usage surface reports it per recipe, because "22 recipes registered" says
    # nothing about whether using them is cheap or ruinous, and a recipe exists
    # to be cheaper than the ad-hoc heredoc it replaces.
    #
    # Measured here, before the three receipt-identity keys below are appended:
    # ``receipt_digest`` cannot be known until the receipt exists, and the
    # receipt binds this number, so measuring the complete dict would require
    # the digest of a receipt that binds the size of a dict containing that
    # digest. The excluded keys are two fixed-width fields and an error string
    # that is normally absent, and the field name says what it covers.
    returned_digest_bytes = len(
        json.dumps(digest, ensure_ascii=False, sort_keys=True).encode("utf-8")
    )

    # (g) The receipt tool_recipes already knows how to bind, now carrying what
    # was measured instead of the not-executed placeholders -- including WHO
    # ran it, which is the difference between "rows exist" and "this is used".
    receipt, receipt_persisted, receipt_error = record_receipt(
        root,
        validated,
        head=head,
        started_at=started_at,
        finished_at=finished_at,
        duration_seconds=duration,
        exit_status=exit_status,
        returncode=returncode,
        actor=actor,
        returned_digest_bytes=returned_digest_bytes,
        persist=persist_receipt,
    )
    if _receipt_sink is not None:
        _receipt_sink.append(receipt)

    digest["returned_digest_bytes"] = returned_digest_bytes
    digest["actor_kind"] = receipt.actor.kind
    digest["receipt_digest"] = receipt.digest
    digest["receipt_persisted"] = receipt_persisted
    if receipt_error:
        digest["receipt_error"] = receipt_error
    return digest


def record_receipt(
    repo_root: str | Path,
    validated: tr.ValidatedInvocation,
    *,
    exit_status: str,
    returncode: int | None,
    head: str | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    duration_seconds: float | None = None,
    actor: tr.ActorIdentity | None = None,
    returned_digest_bytes: int | None = None,
    persist: bool = True,
) -> tuple[tr.InvocationReceipt, bool, str]:
    """Bind one measured run's receipt and persist it: ``(receipt, persisted, error)``.

    The ONE receipt writer for every surface that runs a recipe -- this
    module's own runs, a ``recipe:`` validation row, a host-job recipe step and
    each pipeline step -- so usage accrues identically wherever it ran. Only
    what the caller measured is bound; an unmeasured timestamp stays ``None``.
    A store failure never loses the run: it comes back as ``error``.
    """
    receipt = tr.build_receipt(
        validated,
        repository=str(repo_root),
        head=head,
        timing=tr.TimingPlaceholder(
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=duration_seconds,
        ),
        exit_state=tr.ExitPlaceholder(status=exit_status, exit_code=returncode),
        actor=actor,
        returned_digest_bytes=returned_digest_bytes,
    )
    if not persist:
        return receipt, False, ""
    try:
        store.put_receipt(Path(repo_root), receipt)
    except Exception as exc:  # noqa: BLE001 - a store failure must not lose the run
        return receipt, False, f"{type(exc).__name__}: {exc}"[:240]
    return receipt, True, ""


def run_registered_recipe(
    repo_root: str | Path,
    recipe_id: str,
    *,
    version: str | None = None,
    params: Mapping[str, Any] | None = None,
    grant_capabilities: Iterable[str] = (),
    platform: str | None = None,
    head: str | None = None,
    run_id: str | None = None,
    actor: tr.ActorIdentity | None = None,
) -> dict[str, Any]:
    """Resolve one PERSISTED manifest and run it.

    The manifest comes from the store, so what runs is the immutable, digest-
    verified row -- not a mapping the caller typed at call time. An unknown id
    or version raises :class:`~aiworkhub.tool_recipes.RecipeError` with the
    registry's own stable reason.
    """
    root = Path(repo_root)
    registry = store.load_registry(root)
    recipe = registry.get(recipe_id, version)
    return run_recipe(
        root,
        recipe,
        params,
        grant_capabilities=grant_capabilities,
        platform=platform,
        head=head,
        run_id=run_id,
        actor=actor,
    )


# --- recipe references and pipelines (NF-2026-02907) ---------------------------
#
# A worker validation row and a host-job ``run`` step may name a stored recipe
# as ``recipe:<id>[@<version>][#<digest>] [name=value ...]`` instead of typing
# its argv again. The hub resolves it from the CANONICAL store at launch and
# renders the argv through ``tool_recipes.validate_invocation`` -- the one gate
# -- with NO granted capability unless the caller grants one, so a reference
# never widens what a row may run: a write/network recipe is refused, and the
# rendered argv still goes through the caller's own shell-free parser and
# sandbox. :meth:`ResolvedRecipeRef.pinned` spells the reference with its
# resolved version and digest; a pinned reference whose digest no longer
# matches the store is refused (``recipe_digest_changed``), never re-resolved.
# Every run writes its receipt through :func:`record_receipt`, so the recipe's
# usage accrues wherever it ran.

RECIPE_REF_PREFIX = "recipe:"
MAX_REF_CHARS = 8192
MAX_REF_PARAMS = 32
MAX_REF_PARAM_CHARS = 1024
REASON_REF_INVALID = "recipe_ref_invalid"
REASON_REF_AMBIGUOUS = "recipe_ref_ambiguous"
REASON_PIPELINE_NOT_SUPPORTED = "recipe_pipeline_not_supported_here"
REF_KIND_RECIPE = "recipe"
REF_KIND_PIPELINE = "pipeline"
PIPELINE_RUN_SCHEMA_ID = "aiworkhub.recipe_runner.pipeline_run.v1"
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class RecipeRef:
    """One parsed ``recipe:`` reference; ``params`` are the raw ``name=value`` strings."""

    recipe_id: str
    version: str | None = None
    digest: str | None = None
    params: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ResolvedRecipeRef:
    """A reference resolved against the store: its kind, pin and validated steps.

    ``resolved_digest`` is the recipe's own manifest digest for a recipe; for a
    pipeline it binds the pipeline digest AND every expanded step's recipe
    digest and argv, so a nested pipeline or step recipe that changed is drift.
    """

    kind: str
    recipe_id: str
    version: str
    entry_digest: str
    resolved_digest: str
    ref_params: tuple[tuple[str, str], ...]
    steps: tuple[tr.ValidatedInvocation, ...]

    def pinned(self) -> str:
        head = f"{RECIPE_REF_PREFIX}{self.recipe_id}@{self.version}#{self.resolved_digest}"
        # The head is built only from validated id/version/hex characters, so it
        # stays unquoted and keeps the ``recipe:`` prefix at position 0.
        params = (shlex.quote(f"{name}={value}") for name, value in self.ref_params)
        return " ".join([head, *params])


def is_recipe_ref(value: object) -> bool:
    return isinstance(value, str) and value.startswith(RECIPE_REF_PREFIX)


def _ref_error(message: str) -> tr.RecipeError:
    return tr.RecipeError(REASON_REF_INVALID, message[:300])


def parse_recipe_ref(text: object) -> RecipeRef:
    """Parse ``recipe:<id>[@<version>][#<sha256>] [name=value ...]``; bounded, fail-closed."""
    if (
        not is_recipe_ref(text)
        or len(str(text)) > MAX_REF_CHARS
        or any(char in str(text) for char in "\x00\r\n")
    ):
        raise _ref_error(
            "a recipe reference is 'recipe:<id>[@<version>][#<digest>] [name=value ...]' "
            f"on one line of at most {MAX_REF_CHARS} characters"
        )
    try:
        tokens = shlex.split(str(text))
    except ValueError as exc:
        raise _ref_error(f"recipe reference does not tokenize: {exc}") from exc
    body = tokens[0][len(RECIPE_REF_PREFIX):]
    body, has_digest, digest = body.partition("#")
    recipe_id, has_version, version = body.partition("@")
    if not tr._RECIPE_ID_RE.match(recipe_id):
        raise _ref_error(f"invalid recipe id {recipe_id!r}")
    if has_version and not tr._VERSION_RE.match(version):
        raise _ref_error(f"invalid recipe version {version!r}")
    if has_digest and not _DIGEST_RE.fullmatch(digest):
        raise _ref_error("a pinned digest is 64 lowercase hexadecimal characters")
    if len(tokens) - 1 > MAX_REF_PARAMS:
        raise _ref_error(f"at most {MAX_REF_PARAMS} parameters, got {len(tokens) - 1}")
    params: list[tuple[str, str]] = []
    for token in tokens[1:]:
        name, separator, value = token.partition("=")
        if not separator or not tr._IDENTIFIER_RE.match(name):
            raise _ref_error(f"parameter {token[:64]!r} is not name=value")
        if any(name == seen for seen, _ in params):
            raise _ref_error(f"parameter {name!r} given twice")
        if len(value) > MAX_REF_PARAM_CHARS:
            raise _ref_error(f"parameter {name!r} exceeds {MAX_REF_PARAM_CHARS} characters")
        params.append((name, value))
    return RecipeRef(recipe_id, version or None, digest or None, tuple(params))


def _coerce_scalar(kind: tr.ParamType | None, raw: str, name: str) -> Any:
    try:
        if kind is tr.ParamType.INT:
            return int(raw, 10)
        if kind is tr.ParamType.FLOAT:
            return float(raw)
    except ValueError as exc:
        raise tr.RecipeError(
            tr.REASON_INVALID_TYPE, f"parameter {name!r} must be {kind.value}"
        ) from exc
    if kind is tr.ParamType.BOOL:
        if raw not in ("true", "false"):
            raise tr.RecipeError(tr.REASON_INVALID_TYPE, f"parameter {name!r} must be true or false")
        return raw == "true"
    return raw


def coerce_ref_params(recipe: tr.Recipe, params: Iterable[tuple[str, str]]) -> dict[str, Any]:
    """Typed values for a reference's raw ``name=value`` strings, per the manifest.

    A LIST is comma-separated. An unknown name stays a string so
    ``tool_recipes.validate_parameters`` refuses it with its own reason.
    """
    specs = {spec.name: spec for spec in recipe.parameters}
    typed: dict[str, Any] = {}
    for name, raw in params:
        spec = specs.get(name)
        if spec is None:
            typed[name] = raw
        elif spec.type is tr.ParamType.LIST:
            items = [] if raw == "" else raw.split(",")
            typed[name] = [_coerce_scalar(spec.item_type, item, name) for item in items]
        else:
            typed[name] = _coerce_scalar(spec.type, raw, name)
    return typed


def _catalogue(root: Path) -> tuple[tr.RecipeRegistry, dict[str, list[dict[str, Any]]]]:
    pipelines: dict[str, list[dict[str, Any]]] = {}
    for pipeline in store.list_pipelines(root):
        pipelines.setdefault(str(pipeline["id"]), []).append(pipeline)
    return store.load_registry(root), pipelines


def _lookup(
    registry: tr.RecipeRegistry,
    pipelines: Mapping[str, list[dict[str, Any]]],
    recipe_id: str,
    version: str | None,
) -> tuple[str, Any]:
    if recipe_id in registry and recipe_id in pipelines:
        raise tr.RecipeError(
            REASON_REF_AMBIGUOUS, f"{recipe_id!r} names both a recipe and a pipeline"
        )
    if recipe_id in registry:
        return REF_KIND_RECIPE, registry.get(recipe_id, version)
    candidates = pipelines.get(recipe_id)
    if not candidates:
        raise tr.RecipeError(tr.REASON_UNKNOWN_RECIPE, f"unknown recipe {recipe_id!r}")
    if version is None:
        return REF_KIND_PIPELINE, max(candidates, key=lambda item: tr.version_key(item["version"]))
    for candidate in candidates:
        if candidate["version"] == version:
            return REF_KIND_PIPELINE, candidate
    raise tr.RecipeError(
        tr.REASON_UNKNOWN_VERSION, f"unknown version {version!r} for pipeline {recipe_id!r}"
    )


def _expand_pipeline(
    registry: tr.RecipeRegistry,
    pipelines: Mapping[str, list[dict[str, Any]]],
    pipeline: Mapping[str, Any],
    stack: tuple[str, ...],
    out: list[tr.ValidatedInvocation],
    *,
    capabilities: tuple[str, ...],
    platform: str | None,
) -> None:
    """Depth-first expansion into validated steps; a cycle or a bound breach is refused."""
    if len(stack) > store.MAX_PIPELINE_DEPTH:
        raise tr.RecipeError(
            store.REASON_PIPELINE_INVALID,
            f"pipeline nesting exceeds {store.MAX_PIPELINE_DEPTH}: {' -> '.join(stack)}",
        )
    for step in pipeline["steps"]:
        step_id = str(step["recipe_id"])
        if step_id in stack:
            raise tr.RecipeError(store.REASON_PIPELINE_CYCLE, " -> ".join([*stack, step_id]))
        kind, entry = _lookup(registry, pipelines, step_id, step.get("version"))
        if kind == REF_KIND_PIPELINE:
            _expand_pipeline(
                registry, pipelines, entry, (*stack, step_id), out,
                capabilities=capabilities, platform=platform,
            )
        else:
            out.append(
                tr.validate_invocation(
                    entry, step.get("params") or {}, platform=platform, capabilities=capabilities
                )
            )
        if len(out) > store.MAX_PIPELINE_STEPS:
            raise tr.RecipeError(
                store.REASON_PIPELINE_INVALID,
                f"pipeline expands to more than {store.MAX_PIPELINE_STEPS} steps",
            )


def resolve_recipe_ref(
    repo_root: str | Path,
    ref: str | RecipeRef,
    *,
    params: Mapping[str, Any] | None = None,
    capabilities: Iterable[str] = (),
    platform: str | None = None,
    allow_pipeline: bool = True,
) -> ResolvedRecipeRef:
    """Resolve one reference from the store at ``repo_root``; every refusal is named.

    ``params`` are already-typed values (a host-job step's JSON ``params``),
    merged with the reference's own ``name=value`` strings; a name given both
    ways is refused. Raises :class:`~aiworkhub.tool_recipes.RecipeError` with
    ``unknown_recipe``/``unknown_version``, ``recipe_digest_changed`` for a
    stale pin, ``recipe_pipeline_cycle`` for a cycle, or the manifest's own
    parameter/capability reason.
    """
    root = Path(repo_root)
    parsed = ref if isinstance(ref, RecipeRef) else parse_recipe_ref(ref)
    granted = tuple(capabilities)
    registry, pipelines = _catalogue(root)
    kind, entry = _lookup(registry, pipelines, parsed.recipe_id, parsed.version)
    if kind == REF_KIND_RECIPE:
        supplied = coerce_ref_params(entry, parsed.params)
        for name, value in dict(params or {}).items():
            if name in supplied:
                raise _ref_error(f"parameter {name!r} given twice")
            supplied[name] = value
        steps: tuple[tr.ValidatedInvocation, ...] = (
            tr.validate_invocation(entry, supplied, platform=platform, capabilities=granted),
        )
        version, entry_digest = entry.version, entry.digest
        resolved_digest = entry.digest
    else:
        if not allow_pipeline:
            raise tr.RecipeError(
                REASON_PIPELINE_NOT_SUPPORTED,
                f"{parsed.recipe_id!r} is a pipeline; this surface runs exactly one command",
            )
        if parsed.params or params:
            raise _ref_error("a pipeline reference takes no parameters; its steps declare theirs")
        expanded: list[tr.ValidatedInvocation] = []
        _expand_pipeline(
            registry, pipelines, entry, (str(entry["id"]),), expanded,
            capabilities=granted, platform=platform,
        )
        steps = tuple(expanded)
        version, entry_digest = str(entry["version"]), str(entry["digest"])
        resolved_digest = tr._sha256(tr.canonical_json({
            "pipeline": entry_digest,
            "steps": [[step.recipe.digest, list(step.argv)] for step in steps],
        }))
    if parsed.digest is not None and parsed.digest != resolved_digest:
        raise tr.RecipeError(
            REASON_RECIPE_DIGEST_CHANGED,
            f"recipe reference {parsed.recipe_id!r} is pinned to {parsed.digest[:16]} but the "
            f"store now resolves {resolved_digest[:16]}; re-pin it deliberately",
        )
    return ResolvedRecipeRef(
        kind=kind,
        recipe_id=parsed.recipe_id,
        version=version,
        entry_digest=entry_digest,
        resolved_digest=resolved_digest,
        ref_params=parsed.params,
        steps=steps,
    )


def pin_recipe_ref(repo_root: str | Path, ref: str, **kwargs: Any) -> str:
    """The reference spelled with its resolved version and digest (for a card at creation)."""
    return resolve_recipe_ref(repo_root, ref, **kwargs).pinned()


@dataclass(frozen=True)
class ValidationRecipeRow:
    """One ``recipe:`` validation row: the card's text and the command the lane runs."""

    index: int
    row: str
    command: str
    resolved: ResolvedRecipeRef


def resolve_validation_rows(
    repo_root: str | Path,
    rows: Sequence[str],
    *,
    error: type[Exception],
    parse: Callable[[str], list[str]],
) -> dict[int, ValidationRecipeRow]:
    """Resolve every ``recipe:`` row BEFORE any row runs; refuse the batch otherwise.

    ``repo_root`` is the canonical repository (never a candidate worktree, so a
    candidate cannot plant a store). Each row renders one argv with no granted
    capability; the command string must read back through ``parse`` (the
    lane's own shell-free validation parser) to exactly that argv, so a recipe
    can never smuggle an env assignment or ``cd`` prefix into a row. A pipeline
    is refused here: a validation row is one command and one result.
    """
    resolved_rows: dict[int, ValidationRecipeRow] = {}
    for index, row in enumerate(rows):
        if not is_recipe_ref(row):
            continue
        try:
            resolved = resolve_recipe_ref(repo_root, row, allow_pipeline=False)
        except Exception as exc:  # noqa: BLE001 - every refusal is named and fails the batch
            reason = getattr(exc, "reason", type(exc).__name__)
            raise error(f"validation_recipe_ref_refused:{index}:{reason}:{exc}"[:300]) from exc
        argv = list(resolved.steps[0].argv)
        command = shlex.join(argv)
        try:
            parsed = parse(command)
        except error as exc:
            raise error(f"validation_recipe_ref_refused:{index}:not_shell_free:{exc}"[:300]) from exc
        if parsed != argv:
            raise error(f"validation_recipe_ref_refused:{index}:not_shell_free")
        resolved_rows[index] = ValidationRecipeRow(index, str(row), command, resolved)
    return resolved_rows


def _measured_exit(result: Mapping[str, Any]) -> tuple[str, int | None] | None:
    """The receipt exit for one lane result row, or ``None`` when it never ran."""
    if result.get("skipped_after_timeout") is True:  # validation_runner's never-launched row
        return None
    if result.get("timed_out") is True:
        return tr.EXIT_STATUS_TIMEOUT, None
    if result.get("launch_error"):
        return tr.EXIT_STATUS_SPAWN_FAILED, None
    code = result.get("returncode")
    if isinstance(code, int) and not isinstance(code, bool):
        return tr.EXIT_STATUS_COMPLETED, code
    return None


def record_validation_receipts(
    repo_root: str | Path,
    recipe_rows: Mapping[int, ValidationRecipeRow],
    results: list[dict[str, Any]],
) -> None:
    """One receipt per ``recipe:`` row that ran -- passing, failing or timed out.

    Annotates the row's result in place with the pin and receipt identity; a
    row that never ran (skipped after a timeout) records no receipt and says so.
    """
    for index, item in recipe_rows.items():
        if index >= len(results) or results[index].get("command") != item.row:
            continue
        result = results[index]
        result.update(
            recipe_id=item.resolved.recipe_id,
            recipe_version=item.resolved.version,
            recipe_digest=item.resolved.resolved_digest,
            recipe_ref=item.resolved.pinned(),
        )
        measured = _measured_exit(result)
        if measured is None:
            result["recipe_receipt_skipped"] = "not_run"
            continue
        duration = result.get("duration_seconds")
        receipt, persisted, error = record_receipt(
            repo_root,
            item.resolved.steps[0],
            exit_status=measured[0],
            returncode=measured[1],
            duration_seconds=(
                float(duration)
                if isinstance(duration, (int, float)) and not isinstance(duration, bool)
                else None
            ),
        )
        result["recipe_receipt_digest"] = receipt.digest
        result["recipe_receipt_persisted"] = persisted
        if error:
            result["recipe_receipt_error"] = error


def _step_failed(receipt: tr.InvocationReceipt) -> bool:
    return receipt.exit.status != tr.EXIT_STATUS_COMPLETED or receipt.exit.exit_code != 0


def record_pipeline_receipt(
    repo_root: str | Path,
    resolved: ResolvedRecipeRef,
    step_receipts: Sequence[tr.InvocationReceipt | None],
    *,
    step_errors: Mapping[int, str] | None = None,
    persist: bool = True,
) -> tuple[dict[str, Any], bool, str]:
    """Bind one combined receipt that keeps every step's own receipt.

    A step without a receipt either was refused (``step_errors``) or was
    skipped because an earlier step failed (fail-fast). Returns
    ``(payload, persisted, error)``; a store failure never loses the run.
    """
    errors = dict(step_errors or {})
    steps: list[dict[str, Any]] = []
    failed_step: int | None = None
    for index, validated in enumerate(resolved.steps):
        receipt = step_receipts[index] if index < len(step_receipts) else None
        entry: dict[str, Any] = {
            "index": index,
            "recipe_id": validated.recipe.id,
            "recipe_version": validated.recipe.version,
            "recipe_digest": validated.recipe.digest,
        }
        if receipt is not None:
            entry.update(
                state="ran",
                exit_status=receipt.exit.status,
                exit_code=receipt.exit.exit_code,
                receipt_digest=receipt.digest,
                receipt=tr.receipt_payload(receipt),
            )
            if failed_step is None and _step_failed(receipt):
                failed_step = index
        elif index in errors:
            entry.update(state="refused", error=str(errors[index])[:240])
            if failed_step is None:
                failed_step = index
        else:
            entry["state"] = "skipped"
        steps.append(entry)
    completed = failed_step is None and all(entry["state"] == "ran" for entry in steps)
    payload: dict[str, Any] = {
        "schema_id": store.PIPELINE_RECEIPT_SCHEMA_ID,
        "pipeline_id": resolved.recipe_id,
        "pipeline_version": resolved.version,
        "pipeline_digest": resolved.entry_digest,
        "resolved_digest": resolved.resolved_digest,
        "repository": str(repo_root),
        "status": "completed" if completed else "failed",
        "failed_step": failed_step,
        "steps": steps,
    }
    payload["digest"] = store.pipeline_receipt_digest(payload)
    if not persist:
        return payload, False, ""
    try:
        store.put_pipeline_receipt(Path(repo_root), payload)
    except Exception as exc:  # noqa: BLE001 - a store failure must not lose the run
        return payload, False, f"{type(exc).__name__}: {exc}"[:240]
    return payload, True, ""


def run_pipeline(
    repo_root: str | Path,
    ref: str | RecipeRef,
    *,
    grant_capabilities: Iterable[str] = (),
    platform: str | None = None,
    head: str | None = None,
    actor: tr.ActorIdentity | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Resolve a reference and run its steps in order, stopping at the first failure.

    Each step runs through :func:`run_recipe` (so each persists its own
    receipt); a pipeline then binds ONE combined receipt keeping every step's
    receipt. A step refused at run time (an unavailable executable) fails the
    pipeline there; the steps after the failure are skipped, never run.
    """
    root = Path(repo_root)
    granted = tuple(grant_capabilities)
    resolved = resolve_recipe_ref(root, ref, capabilities=granted, platform=platform)
    receipts: list[tr.InvocationReceipt | None] = []
    step_errors: dict[int, str] = {}
    digests: list[dict[str, Any]] = []
    for index, validated in enumerate(resolved.steps):
        sink: list[tr.InvocationReceipt] = []
        try:
            digest = run_recipe(
                root, validated.recipe, dict(validated.normalized_parameters),
                grant_capabilities=granted, platform=platform, head=head, actor=actor,
                cwd=cwd, _receipt_sink=sink,
            )
        except tr.RecipeErrorBase as exc:
            step_errors[index] = f"{exc.reason}: {exc}"
            receipts.append(None)
            digests.append({"recipe_id": validated.recipe.id, "error": step_errors[index][:240]})
            break
        receipts.append(sink[0] if sink else None)
        digests.append(digest)
        if digest.get("exit_status") != tr.EXIT_STATUS_COMPLETED or digest.get("returncode") != 0:
            break
    reply: dict[str, Any] = {
        "schema_id": PIPELINE_RUN_SCHEMA_ID,
        "kind": resolved.kind,
        "recipe_id": resolved.recipe_id,
        "version": resolved.version,
        "resolved_digest": resolved.resolved_digest,
        "steps": digests,
        "skipped_steps": len(resolved.steps) - len(digests),
    }
    if resolved.kind != REF_KIND_PIPELINE:
        last = digests[-1]
        ok = last.get("exit_status") == tr.EXIT_STATUS_COMPLETED and last.get("returncode") == 0
        reply.update(status="completed" if ok else "failed", failed_step=None if ok else 0)
        return reply
    payload, persisted, error = record_pipeline_receipt(
        root, resolved, receipts, step_errors=step_errors
    )
    reply.update(
        status=payload["status"],
        failed_step=payload["failed_step"],
        receipt_digest=payload["digest"],
        receipt_persisted=persisted,
    )
    if error:
        reply["receipt_error"] = error
    return reply


DETACHED_SCHEMA_ID = "aiworkhub.recipe_runner.detached.v1"
# Copy of process_launcher's reserved memory headroom; do not import process_launcher.
DETACHED_MEMORY_HEADROOM_BYTES = 4 * 1024**3
DETACHED_ADMISSION_POLL_SECONDS = 5.0
DETACHED_ADMISSION_MAX_WAIT_SECONDS = 1800.0
MAX_STATUS_WAIT_SECONDS = 300.0
REASON_UNKNOWN_RUN = "unknown_run"
REASON_MEMORY_PROBE_UNAVAILABLE = "memory_probe_unavailable"
REASON_MEMORY_CAPACITY_INSUFFICIENT = "memory_capacity_insufficient"
REASON_RECIPE_DIGEST_CHANGED = "recipe_digest_changed"
REASON_ACCEPT_BINDING_INCOMPLETE = "accept_binding_incomplete"

DETACHED_STATE_QUEUED = "queued"
DETACHED_STATE_WAITING_MEMORY = "waiting_memory"
DETACHED_STATE_WAITING_HOST_SLOT = "waiting_host_slot"
DETACHED_STATE_RUNNING = "running"
DETACHED_STATE_COMPLETED = "completed"
DETACHED_STATE_FAILED = "failed"
DETACHED_STATE_REFUSED = "refused"
DETACHED_STATE_LOST = "lost"
DETACHED_TERMINAL_STATES = frozenset(
    {
        DETACHED_STATE_COMPLETED,
        DETACHED_STATE_FAILED,
        DETACHED_STATE_REFUSED,
        DETACHED_STATE_LOST,
    }
)

_RUN_ID_PATTERN = re.compile(r"[0-9a-f]{32}")
_HOST_RUN_LOCK_NAME = "host-run.lock"
_ACTOR_FIELDS = ("provider", "session_id", "request_id", "task_id", "runner")
_STATUS_READ_RETRIES = 5

# Test seams: the admission loop and the status wait go through these.
_sleep = time.sleep
_clock = time.monotonic


def _status_path(repo_root: str | Path, run_id: str) -> Path:
    if not isinstance(run_id, str) or not _RUN_ID_PATTERN.fullmatch(run_id):
        raise RecipeRunError(
            REASON_UNKNOWN_RUN, "run_id must be 32 lowercase hexadecimal characters"
        )
    return _runs_dir(Path(repo_root)) / f"{run_id}.status.json"


def _write_status(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(record, ensure_ascii=False, indent=1, sort_keys=True),
        encoding="utf-8",
    )
    for attempt in range(_STATUS_READ_RETRIES):
        try:
            platform_io.atomic_replace(temporary, path)
            return
        except PermissionError:
            if attempt == _STATUS_READ_RETRIES - 1:
                raise
            _sleep(0.05)


def _load_status(path: Path) -> dict[str, Any] | None:
    """The parsed record, ``None`` for a torn read, FileNotFoundError if absent."""
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError, PermissionError):
        return None
    return loaded if isinstance(loaded, dict) else None


def start_detached_run(
    repo_root: str | Path,
    recipe: tr.Recipe,
    params: Mapping[str, Any] | None = None,
    *,
    grant_capabilities: Iterable[str] = (),
    actor: tr.ActorIdentity | None = None,
    accept_binding: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Queue one recipe run as a detached host process and return at once.

    ``accept_binding`` (``task_id``, ``request_id``, ``candidate_sha256``) is
    stored in the status record and makes the child run the recipe on that
    candidate's combined tree (NF-2026-01835).
    """
    root = Path(repo_root)
    if not root.is_dir():
        raise RecipeRunError(
            REASON_INVALID_REPOSITORY, f"repository root {root} is not a directory"
        )
    root = root.resolve()
    if not isinstance(recipe, tr.Recipe):
        raise tr.RecipeError(tr.REASON_BAD_MANIFEST, "start_detached_run requires a Recipe")
    supplied = dict(params or {})
    granted = tuple(grant_capabilities)
    tr.validate_invocation(recipe, supplied, capabilities=granted)
    bound: dict[str, str] | None = None
    if accept_binding is not None:
        keys = ("task_id", "request_id", "candidate_sha256")
        if not isinstance(accept_binding, Mapping) or any(
            not isinstance(accept_binding.get(key), str) or not accept_binding.get(key)
            for key in keys
        ):
            raise RecipeRunError(
                REASON_ACCEPT_BINDING_INCOMPLETE,
                "accept_binding needs task_id, request_id and candidate_sha256",
            )
        bound = {key: accept_binding[key] for key in keys}

    run_id = uuid.uuid4().hex
    status_path = _status_path(root, run_id)
    child_log_path = status_path.with_name(f"{run_id}.child.log")
    record: dict[str, Any] = {
        "schema_id": DETACHED_SCHEMA_ID,
        "run_id": run_id,
        "state": DETACHED_STATE_QUEUED,
        "repository": str(root),
        "recipe_id": recipe.id,
        "recipe_version": recipe.version,
        "recipe_digest": recipe.digest,
        "params": supplied,
        "grant_capabilities": list(granted),
        "queued_at": _utcnow_iso(),
        "status_path": str(status_path),
        "child_log_path": str(child_log_path),
    }
    if bound is not None:
        record["accept_binding"] = bound
    if actor is not None:
        record["actor"] = {
            "kind": actor.kind,
            **{
                name: getattr(actor, name)
                for name in _ACTOR_FIELDS
                if getattr(actor, name) is not None
            },
        }
    try:
        _write_status(status_path, record)
    except OSError as exc:
        raise RecipeRunError(
            REASON_OUTPUT_UNWRITABLE, f"cannot write detached run status: {exc}"
        ) from exc

    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    # -P: cwd is the target repository; it must not shadow aiworkhub or stdlib.
    argv = [
        sys.executable, "-P", "-m", "aiworkhub.recipe_runner",
        "--detached-run", str(status_path),
    ]
    try:
        with open(child_log_path, "ab") as log_handle:
            process = subprocess.Popen(  # noqa: S603 - fixed argv, shell=False
                argv,
                cwd=str(root),
                env=env,
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log_handle,
                close_fds=True,
                **platform_io.background_process_launch_kwargs(),
            )
    except OSError as exc:
        failed = {
            **record,
            "state": DETACHED_STATE_FAILED,
            "error": f"{type(exc).__name__}: {exc}"[:240],
            "reason": REASON_SPAWN_FAILED,
            "finished_at": _utcnow_iso(),
        }
        try:
            _write_status(status_path, failed)
        except OSError:
            pass
        raise RecipeRunError(
            REASON_SPAWN_FAILED, f"cannot spawn detached recipe run: {exc}"
        ) from exc
    return {
        "schema_id": DETACHED_SCHEMA_ID,
        "run_id": run_id,
        "state": DETACHED_STATE_QUEUED,
        "status_path": str(status_path),
        "child_log_path": str(child_log_path),
        "pid": process.pid,
    }


def _admit_memory(status_path: Path, record: dict[str, Any], max_memory_mb: int | float) -> bool:
    """Wait until memory admits the run; False (record updated) when refused."""
    required = int(max_memory_mb * 1024 * 1024) + DETACHED_MEMORY_HEADROOM_BYTES
    began = _clock()
    while True:
        available = platform_io.available_memory_bytes()
        if available is None:
            record.update(
                state=DETACHED_STATE_REFUSED,
                reason=REASON_MEMORY_PROBE_UNAVAILABLE,
                error="available memory could not be measured",
                required_memory_bytes=required,
            )
            return False
        if available >= required:
            return True
        record.update(
            state=DETACHED_STATE_WAITING_MEMORY,
            available_memory_bytes=available,
            required_memory_bytes=required,
        )
        _write_status(status_path, record)
        if _clock() - began >= DETACHED_ADMISSION_MAX_WAIT_SECONDS:
            record.update(
                state=DETACHED_STATE_REFUSED,
                reason=REASON_MEMORY_CAPACITY_INSUFFICIENT,
                error="available memory stayed below the recipe requirement",
            )
            return False
        _sleep(DETACHED_ADMISSION_POLL_SECONDS)


def _detached_main(argv: list[str]) -> int:
    args = list(argv)
    if args and args[0] == "--detached-run":
        args = args[1:]
    if len(args) != 1:
        return 2
    status_path = Path(args[0])
    record = _load_status(status_path)
    if record is None:
        return 2
    lock_handle: int | None = None
    host_slot: host_heavy_slots.HostSlot | None = None
    try:
        record["pid"] = os.getpid()
        _write_status(status_path, record)
        root = Path(str(record["repository"]))
        lock_handle = platform_io.open_lock_file(_runs_dir(root) / _HOST_RUN_LOCK_NAME)
        while True:
            try:
                platform_io.lock_fd(lock_handle, blocking=True)
                break
            except platform_io.AdvisoryLockTimeout:
                continue
        recipe = store.load_registry(root).get(
            str(record["recipe_id"]), str(record["recipe_version"])
        )
        if recipe.digest != record.get("recipe_digest"):
            record.update(
                state=DETACHED_STATE_FAILED,
                reason=REASON_RECIPE_DIGEST_CHANGED,
                error="the stored recipe changed after the run was queued",
                finished_at=_utcnow_iso(),
            )
            _write_status(status_path, record)
            return 0
        host_slot_count = host_heavy_slots.slot_count()
        while True:
            host_slot = host_heavy_slots.try_acquire(count=host_slot_count)
            if host_slot is not None:
                break
            record.update(
                state=DETACHED_STATE_WAITING_HOST_SLOT, host_slots=host_slot_count
            )
            _write_status(status_path, record)
            _sleep(DETACHED_ADMISSION_POLL_SECONDS)
        max_memory_mb = recipe.resource_bounds.max_memory_mb
        if max_memory_mb is not None and not _admit_memory(
            status_path, record, max_memory_mb
        ):
            record["finished_at"] = _utcnow_iso()
            _write_status(status_path, record)
            return 0
        record.update(state=DETACHED_STATE_RUNNING, started_at=_utcnow_iso())
        _write_status(status_path, record)
        actor_fields = record.get("actor")
        actor = tr.ActorIdentity(**actor_fields) if actor_fields else None
        # ResourceBounds accepts max_memory_mb=0 ("not declared"); a zero
        # budget would refuse the spawn, so it takes the host share instead.
        if max_memory_mb:
            memory_budget_bytes: int | None = int(max_memory_mb * 1024 * 1024)
        else:
            total_memory = platform_io.total_memory_bytes()
            memory_budget_bytes = (
                total_memory // host_slot_count if total_memory else None
            )
        run_kwargs: dict[str, Any] = {
            "grant_capabilities": tuple(record.get("grant_capabilities") or ()),
            "run_id": str(record["run_id"]),
            "actor": actor,
            "memory_budget_bytes": memory_budget_bytes,
        }
        if "accept_binding" in record:
            from . import accept_gate

            digest = accept_gate.run_on_candidate_tree(
                root,
                record["accept_binding"],
                lambda tree: run_recipe(
                    root, recipe, record.get("params") or {}, cwd=tree, **run_kwargs
                ),
            )
        else:
            digest = run_recipe(
                root, recipe, record.get("params") or {}, **run_kwargs
            )
        record.update(
            state=DETACHED_STATE_COMPLETED, digest=digest, finished_at=_utcnow_iso()
        )
        _write_status(status_path, record)
        return 0
    except Exception as exc:  # noqa: BLE001 - any failure must reach the status record
        record.update(
            state=DETACHED_STATE_FAILED,
            error=f"{type(exc).__name__}: {exc}"[:240],
            finished_at=_utcnow_iso(),
        )
        if isinstance(exc, tr.RecipeErrorBase):
            record["reason"] = exc.reason
        try:
            _write_status(status_path, record)
        except OSError:
            pass
        return 1
    finally:
        if host_slot is not None:
            host_slot.release()
        if lock_handle is not None:
            try:
                platform_io.unlock_fd(lock_handle)
            except OSError:
                pass
            try:
                os.close(lock_handle)
            except OSError:
                pass


def read_detached_status(
    repo_root: str | Path, run_id: str, *, wait_seconds: float = 0.0
) -> dict[str, Any]:
    """The detached run's record, waiting up to ``wait_seconds`` for a terminal state."""
    path = _status_path(repo_root, run_id)
    try:
        wait = float(wait_seconds)
    except (TypeError, ValueError):
        wait = 0.0
    if wait != wait:
        wait = 0.0
    wait = max(0.0, min(wait, MAX_STATUS_WAIT_SECONDS))
    deadline = _clock() + wait
    torn = 0
    while True:
        try:
            record = _load_status(path)
        except FileNotFoundError as exc:
            raise RecipeRunError(
                REASON_UNKNOWN_RUN, f"no detached run {run_id}"
            ) from exc
        if record is None:
            torn += 1
            if torn >= _STATUS_READ_RETRIES and _clock() >= deadline:
                return {
                    "schema_id": DETACHED_SCHEMA_ID,
                    "run_id": run_id,
                    "state": "unreadable",
                    "status_path": str(path),
                }
            _sleep(0.05)
            continue
        if record.get("state") in DETACHED_TERMINAL_STATES:
            return record
        pid = record.get("pid")
        if (
            isinstance(pid, int)
            and not isinstance(pid, bool)
            and not platform_io.process_is_alive(pid)
        ):
            latest = _load_status(path)
            if latest is not None and latest.get("state") in DETACHED_TERMINAL_STATES:
                return latest
            return {**(latest or record), "state": DETACHED_STATE_LOST}
        remaining = deadline - _clock()
        if remaining <= 0:
            return record
        _sleep(min(1.0, remaining))


if __name__ == "__main__":
    raise SystemExit(_detached_main(sys.argv[1:]))


__all__ = [
    "CANONICAL_MYPY_ENV",
    "CANONICAL_PYTHON_ENV",
    "CANONICAL_RUFF_ENV",
    "DEFAULT_TIMEOUT_SECONDS",
    "DETACHED_ADMISSION_MAX_WAIT_SECONDS",
    "DETACHED_ADMISSION_POLL_SECONDS",
    "DETACHED_MEMORY_HEADROOM_BYTES",
    "DETACHED_SCHEMA_ID",
    "DETACHED_TERMINAL_STATES",
    "MAX_STATUS_WAIT_SECONDS",
    "MAX_TAIL_CHARS",
    "MAX_TIMEOUT_SECONDS",
    "REASON_EXECUTABLE_UNAVAILABLE",
    "REASON_INVALID_REPOSITORY",
    "REASON_MEMORY_CAPACITY_INSUFFICIENT",
    "REASON_MEMORY_PROBE_UNAVAILABLE",
    "REASON_NONDETERMINISTIC_ARGV",
    "REASON_OUTPUT_UNWRITABLE",
    "REASON_PIPELINE_NOT_SUPPORTED",
    "REASON_PROJECT_TOOL_CHANGED",
    "REASON_RECIPE_DIGEST_CHANGED",
    "REASON_REF_AMBIGUOUS",
    "REASON_REF_INVALID",
    "REASON_SPAWN_FAILED",
    "REASON_UNKNOWN_RUN",
    "RECIPE_REF_PREFIX",
    "RECIPE_RUNS_REL",
    "REF_KIND_PIPELINE",
    "REF_KIND_RECIPE",
    "SCHEMA_ID",
    "RecipeRef",
    "RecipeRunError",
    "ResolvedRecipeRef",
    "ValidationRecipeRow",
    "build_environment",
    "coerce_ref_params",
    "is_recipe_ref",
    "parse_recipe_ref",
    "pin_recipe_ref",
    "read_detached_status",
    "record_pipeline_receipt",
    "record_receipt",
    "record_validation_receipts",
    "resolve_executable",
    "resolve_recipe_ref",
    "resolve_validation_rows",
    "run_pipeline",
    "run_recipe",
    "run_registered_recipe",
    "start_detached_run",
]
